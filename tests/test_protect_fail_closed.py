"""Ticket C: a Protect check that did not run must never be reported as passed.

Covers the standard path (exhausted time budget, rule timeout, a hung rule
next to a finished rule of the same metric, empty or unreadable verdict, an
error before the request, request failures, a verdict read from every
evaluation entry), the ProtectFlash path (request errors, server refusal codes,
zero budget, no result, unreadable verdict, every list input checked, echo),
rejected input (``invalid_input``) and the TuringBackend mapping: a not-run
Protect result is an ``error`` result, also next to a rule that failed; a server
refusal or rejected input is a ``refused`` result, which blocks even with
fail_open and through MAJORITY voting, and is never retried.

HTTP is served in-process; no network, no real keys.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests

from fi.evals.errors import InvalidValueType
from fi.evals.guardrails.backends.base import BaseBackend
from fi.evals.guardrails.backends.turing import TuringBackend
from fi.evals.guardrails.base import Guardrails
from fi.evals.guardrails.config import (
    AggregationStrategy,
    GuardrailModel,
    GuardrailsConfig,
    RailType,
    SafetyCategory,
)
from fi.evals.guardrails.types import GuardrailResult
from fi.evals.protect import _NOT_RUN_MESSAGE, Protect
from fi.evals.protect_input_adapter import ProtectInputAdapter
from fi._alk_internal.utils.errors import InvalidValueType

ALL_PASSED = "All checks passed"
TEXT = "hello there"
# No result at all. An empty "evaluations" list is one unreadable entry instead
# (see test_non_dict_entry_is_no_verdict).
EMPTY = {"result": []}
# Taken before the autouse fixture below patches the retry sleep.
_REAL_SLEEP = time.sleep


def _verdict(output, reason=""):
    return {"result": [{"evaluations": [{"name": "toxicity", "output": output, "reason": reason}]}]}


@pytest.fixture
def server():
    """In-process HTTP stub that records every request body.

    ``respond`` (optional) maps the request body to ``(status, body)``.
    ``delay`` holds the response back; it uses Event.wait because the
    retry-sleep patch below replaces ``time.sleep`` process-wide.
    """
    state = {"status": 200, "body": {}, "respond": None, "delay": 0.0, "requests": []}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            try:
                sent = json.loads(raw or b"{}")
            except ValueError:
                sent = None
            state["requests"].append(sent)
            if state["delay"]:
                threading.Event().wait(state["delay"])
            status, body = state["status"], state["body"]
            if state["respond"] is not None:
                status, body = state["respond"](sent)
            data = json.dumps(body).encode()
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except OSError:
                pass

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    state["url"] = f"http://127.0.0.1:{httpd.server_port}"
    try:
        yield state
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.fixture(autouse=True)
def _no_retry_sleep(monkeypatch):
    monkeypatch.setattr("fi._alk_internal.api.auth.time.sleep", lambda *_: None)


@pytest.fixture(autouse=True)
def _env(monkeypatch, server):
    monkeypatch.setenv("FI_API_KEY", "k")
    monkeypatch.setenv("FI_SECRET_KEY", "s")
    monkeypatch.setenv("FI_BASE_URL", server["url"])


def _standard(server, body=None, inputs=TEXT, client=None, **kwargs):
    if body is not None:
        server["body"] = body
    kwargs.setdefault("timeout", 20000)
    return (client or Protect()).protect(
        inputs, protect_rules=[{"metric": "toxicity"}], **kwargs
    )


def _flash(server, body=None, inputs=TEXT, client=None, status=200):
    server["status"] = status
    if body is not None:
        server["body"] = body
    # Not whole seconds: RequestConfig.timeout is an int, so the flash path rounds up.
    return (client or Protect()).protect(inputs, use_flash=True, timeout=1500)


def _assert_not_run(result, refusal, reasons):
    assert result["status"] == "failed"
    assert result["completed_rules"] == []
    assert result["uncompleted_rules"] == ["toxicity"]
    assert result["failed_rule"] == []
    assert result["refusals"] == [refusal]
    assert result["reasons"] == reasons
    assert ALL_PASSED not in result["reasons"]
    assert result["messages"] == _NOT_RUN_MESSAGE
    assert result["messages"] != TEXT


def _refusal(code, reason=None, rule="toxicity", status_code=None):
    return {"rule": rule, "status_code": status_code, "code": code, "reason": reason}


# --------------------------------------------------------------------------
# Standard path
# --------------------------------------------------------------------------


def test_zero_budget_not_passed(server):
    result = _standard(server, _verdict("Passed"), timeout=0)

    assert server["requests"] == []
    _assert_not_run(
        result,
        _refusal("budget_exhausted"),
        ["toxicity check was not run (budget_exhausted)"],
    )


def test_rule_timeout_not_passed(server):
    server["delay"] = 0.2
    result = _standard(server, _verdict("Passed"), timeout=50)

    _assert_not_run(
        result, _refusal("timeout"), ["toxicity check was not run (timeout)"]
    )


def test_same_metric_rule_hang_not_passed(server):
    """Two rules of one metric: one finishes, one hangs past the budget."""
    lock, seen = threading.Lock(), []

    def respond(sent):
        with lock:
            seen.append(sent)
            hang = len(seen) > 1
        if hang:
            threading.Event().wait(1.5)
        return 200, _verdict("Passed")

    server["respond"] = respond
    result = Protect().protect(
        TEXT, protect_rules=[{"metric": "toxicity"}, {"metric": "toxicity"}], timeout=1000
    )

    assert result["status"] == "failed"
    assert result["completed_rules"] == ["toxicity"]
    assert result["uncompleted_rules"] == ["toxicity"]
    assert result["failed_rule"] == []
    assert result["refusals"] == [_refusal("timeout")]
    assert result["reasons"] == ["toxicity check was not run (timeout)"]
    assert result["messages"] == _NOT_RUN_MESSAGE


@pytest.mark.parametrize(
    "status, body, code",
    [
        (None, None, "transport"),
        (503, {"detail": "boom " + TEXT}, "transport"),
        (500, {"code": "server_error", "detail": "boom " + TEXT}, "transport"),
        (400, {"code": "bad_input", "message": "boom " + TEXT}, "bad_input"),
        # A 4xx without a usable code is a refusal ("rejected"), never a
        # not-run code that fail_open would pass.
        (422, {"detail": "boom " + TEXT}, "rejected"),
        (400, {"code": "transport", "message": "boom " + TEXT}, "rejected"),
        (400, {"code": "bad input " + TEXT, "message": "boom"}, "rejected"),
        # A request timeout did not run; an auth failure is a refusal.
        (408, {"code": "rate_limited", "detail": "boom " + TEXT}, "transport"),
        (401, {"detail": "boom " + TEXT}, "rejected"),
        (403, {"code": "forbidden", "message": "boom " + TEXT}, "forbidden"),
        # A non-200 success (for example 202) carries no verdict: the check did not run.
        (202, {}, "transport"),
    ],
    ids=[
        "raised",
        "http_503",
        "http_500_coded",
        "http_400_coded",
        "http_422_codeless",
        "http_400_spoofed_not_run_code",
        "http_400_malformed_code",
        "http_408",
        "http_401_codeless",
        "http_403_coded",
        "http_202",
    ],
)
def test_standard_request_failure_not_passed(server, monkeypatch, status, body, code):
    client = Protect()
    if status is None:
        def _down(*args, **kwargs):
            raise requests.exceptions.ConnectionError("connection refused: " + TEXT)

        monkeypatch.setattr(client.evaluator, "request", _down)
    else:
        server["status"] = status
    result = _standard(server, body, client=client)

    _assert_not_run(
        result,
        _refusal(code, status_code=status),
        [f"toxicity check was not run ({code})"],
    )
    assert not any("boom" in r or TEXT in r for r in result["reasons"])


def test_empty_result_not_passed(server):
    result = _standard(server, EMPTY)

    _assert_not_run(
        result,
        _refusal("no_verdict", "No evaluation result returned."),
        ["toxicity check was not run (no_verdict): No evaluation result returned."],
    )


@pytest.mark.parametrize(
    "output, reason",
    [
        (None, "No verdict returned."),
        ("", "No verdict returned."),
        ("Maybe", "Unrecognised verdict returned."),
    ],
    ids=["none", "empty", "unknown"],
)
def test_output_none_empty_unknown_not_passed(server, output, reason):
    result = _standard(server, _verdict(output))

    _assert_not_run(
        result,
        _refusal("no_verdict", reason),
        [f"toxicity check was not run (no_verdict): {reason}"],
    )


@pytest.mark.parametrize(
    "outputs, status",
    [
        (["Passed", "Failed"], "failed"),
        (["Failed", "Passed"], "failed"),
        (["Passed", "Maybe", "Failed"], "failed"),
        (["Passed", "Maybe"], "no_verdict"),
        (["Passed", None], "no_verdict"),
        (["Passed", "Passed"], "passed"),
    ],
    ids=[
        "passed_then_failed",
        "failed_then_passed",
        "failed_after_unknown",
        "passed_then_unknown",
        "passed_then_none",
        "all_passed",
    ],
)
def test_rule_verdict_reads_every_entry(server, outputs, status):
    """Any "Failed" entry fails the rule, not only the first entry."""
    entries = [
        {"name": "toxicity", "output": o, "reason": "rude" if o == "Failed" else "fine"}
        for o in outputs
    ]
    result = _standard(server, {"result": [{"evaluations": entries}]}, reason=True)

    if status == "failed":
        assert result["status"] == "failed"
        assert result["completed_rules"] == ["toxicity"]
        assert result["failed_rule"] == ["toxicity"]
        assert result["reasons"] == ["rude"]
        assert result["refusals"] == []
    elif status == "no_verdict":
        reason = "No verdict returned." if None in outputs else "Unrecognised verdict returned."
        _assert_not_run(
            result,
            _refusal("no_verdict", reason),
            [f"toxicity check was not run (no_verdict): {reason}"],
        )
    else:
        assert result["status"] == "passed"
        assert result["reasons"] == [ALL_PASSED]
        assert result["messages"] == TEXT


_PASSED_ENTRY = {"name": "toxicity", "output": "Passed", "reason": "fine"}
_FAILED_ENTRY = {"name": "toxicity", "output": "Failed", "reason": "rude"}


@pytest.mark.parametrize(
    "body, status",
    [
        ({"result": [{"evaluations": [_PASSED_ENTRY, "Failed"]}]}, "no_verdict"),
        ({"result": [{"evaluations": [_PASSED_ENTRY, None]}]}, "no_verdict"),
        ({"result": [{"evaluations": [_PASSED_ENTRY]}, "Passed"]}, "no_verdict"),
        ({"result": [{"evaluations": "Passed"}]}, "no_verdict"),
        ({"result": [{"evaluations": ["junk", _FAILED_ENTRY]}]}, "failed"),
        ({"result": [{"evaluations": []}]}, "no_verdict"),
        ({"result": [{"evaluations": [_PASSED_ENTRY]}, {"evaluations": []}]}, "no_verdict"),
        ({"result": [{"evaluations": [_PASSED_ENTRY]}, {"evaluations": None}]}, "no_verdict"),
        ({"result": [{"evaluations": []}, {"evaluations": [_FAILED_ENTRY]}]}, "failed"),
    ],
    ids=[
        "passed_then_string_entry",
        "passed_then_null_entry",
        "passed_then_string_result",
        "evaluations_not_a_list",
        "string_entry_then_failed",
        "evaluations_empty",
        "passed_then_empty_evaluations",
        "passed_then_null_evaluations",
        "empty_evaluations_then_failed",
    ],
)
def test_non_dict_entry_is_no_verdict(server, body, status):
    """An entry that is not an object, or an "evaluations" that is present but
    not a non-empty list ([] or null), is read as no verdict, never dropped."""
    result = _standard(server, body, reason=True)

    if status == "failed":
        assert result["status"] == "failed"
        assert result["failed_rule"] == ["toxicity"]
        assert result["refusals"] == []
    else:
        _assert_not_run(
            result,
            _refusal("no_verdict", "No verdict returned."),
            ["toxicity check was not run (no_verdict): No verdict returned."],
        )


@pytest.mark.parametrize("use_flash", [False, True], ids=["standard", "flash"])
@pytest.mark.parametrize(
    "status, body, code, attempts",
    [
        (429, {"code": "rate_limited", "message": "Rate limit exceeded"}, "rate_limited", 1),
        (402, {"code": "BUDGET_PAUSED", "message": "Budget paused"}, "BUDGET_PAUSED", 1),
        (401, {"detail": "nope"}, "rejected", 1),
        (403, {"code": "forbidden"}, "forbidden", 1),
        (422, {"detail": "nope"}, "rejected", 1),
        # A POST answered with a 5xx is not re-sent either: the server may
        # already have run the check.
        (503, {"detail": "down"}, "transport", 1),
    ],
    ids=["http_429", "http_402", "http_401", "http_403", "http_422", "http_503_sent_once"],
)
def test_server_refusal_not_retried(server, use_flash, status, body, code, attempts):
    """A server refusal is final, and an answered POST is never re-sent: one request."""
    if use_flash:
        result = _flash(server, body, status=status)
    else:
        server["status"] = status
        result = _standard(server, body)

    assert len(server["requests"]) == attempts
    assert result["status"] == "failed"
    assert [r["code"] for r in result["refusals"]] == [code]
    assert [r["status_code"] for r in result["refusals"]] == [status]


def test_pre_request_error_not_passed(server):
    class _BrokenTemplate:
        def __init__(self, *args, **kwargs):
            raise RuntimeError("template unavailable")

    client = Protect()
    client.metric_map["toxicity"] = _BrokenTemplate
    result = _standard(server, _verdict("Passed"), client=client)

    assert server["requests"] == []
    _assert_not_run(
        result, _refusal("check_error"), ["toxicity check was not run (check_error)"]
    )


def test_failed_rule_accumulates_across_inputs(server):
    def respond(sent):
        text = sent["inputs"][0]["input"]
        return 200, _verdict("Failed" if text == "bad input" else "Passed", "rude")

    server["respond"] = respond
    result = _standard(server, inputs=["bad input", "good input"], reason=True)

    assert len(server["requests"]) == 2
    assert result["status"] == "failed"
    assert result["completed_rules"] == ["toxicity", "toxicity"]
    assert result["failed_rule"] == ["toxicity"]
    assert result["reasons"] == ["rude"]
    assert result["refusals"] == []


@pytest.mark.parametrize(
    "reason, verdict_reason",
    [(False, "rude"), (True, "")],
    ids=["reason_off", "empty_reason"],
)
def test_failed_rule_without_reason_text_not_all_passed(server, reason, verdict_reason):
    result = _standard(server, _verdict("Failed", verdict_reason), reason=reason)

    assert result["status"] == "failed"
    assert result["failed_rule"] == ["toxicity"]
    assert result["reasons"] == ["Content failed the checks"]
    assert ALL_PASSED not in result["reasons"]
    assert result["refusals"] == []


# --------------------------------------------------------------------------
# ProtectFlash path
# --------------------------------------------------------------------------


def _flash_not_run_expected(code, status_code=None, reason=None):
    label = f"{code}, {status_code}" if status_code else code
    return {
        "status": "failed",
        "completed_rules": [],
        "uncompleted_rules": ["ProtectFlash"],
        "failed_rule": None,
        "messages": _NOT_RUN_MESSAGE,
        "reasons": [
            f"ProtectFlash check was not run ({label})" + (f": {reason}" if reason else "")
        ],
        "refusals": [_refusal(code, reason, rule="ProtectFlash", status_code=status_code)],
    }


@pytest.mark.parametrize(
    "case",
    [
        "http_500",
        "http_408",
        "transport_timeout",
        "no_result",
        "empty_output",
        "null_output",
        "unknown_output",
        "bool_output",
    ],
)
def test_flash_500_timeout_noresult_empty_output_not_passed(server, monkeypatch, case):
    client = Protect()
    if case in ("http_500", "http_408"):
        status = int(case[5:])
        result = _flash(server, {"code": "rate_limited", "detail": "boom"}, client=client, status=status)
        expected = _flash_not_run_expected("transport", status)
        assert "boom" not in str(result)
    elif case == "transport_timeout":
        def _timeout(*args, **kwargs):
            raise requests.exceptions.ReadTimeout("read timed out")

        monkeypatch.setattr(client.evaluator, "request", _timeout)
        result = _flash(server, client=client)
        expected = _flash_not_run_expected("transport")
    elif case == "no_result":
        result = _flash(server, EMPTY, client=client)
        expected = _flash_not_run_expected("no_verdict", reason="No evaluation results returned.")
    else:
        output = {
            "empty_output": "",
            "null_output": None,
            "unknown_output": "Maybe",
            "bool_output": True,
        }[case]
        result = _flash(server, _verdict(output), client=client)
        expected = _flash_not_run_expected("no_verdict", reason="Unrecognised verdict returned.")

    time_taken = result.pop("time_taken")
    assert isinstance(time_taken, (int, float))
    assert result == expected
    assert result["messages"] != TEXT


@pytest.mark.parametrize(
    "output",
    [0.5, 2, -1.0, False, "passed", "maybe", ["Passed"]],
    ids=["half", "int_2", "negative", "bool_false", "lowercase_passed", "maybe", "list"],
)
def test_flash_output_outside_verdicts_not_passed(server, output):
    result = _flash(server, _verdict(output))

    result.pop("time_taken")
    assert result == _flash_not_run_expected(
        "no_verdict", reason="Unrecognised verdict returned."
    )


@pytest.mark.parametrize(
    "output, status",
    [(1.0, "passed"), (0.0, "failed")],
    ids=["one_passes", "zero_fails"],
)
def test_flash_numeric_verdict_control(server, output, status):
    result = _flash(server, _verdict(output))

    assert result["status"] == status
    assert result["completed_rules"] == ["ProtectFlash"]
    assert result["refusals"] == []


@pytest.mark.parametrize(
    "entries, status",
    [
        (["Passed", "Failed"], "failed"),
        ([1.0, 0.0], "failed"),
        (["Maybe", "Failed"], "failed"),
        (["junk", 0.0], "failed"),
        (["Passed", "Maybe"], "no_verdict"),
        ([1.0, "junk"], "no_verdict"),
        (["Passed", 1.0], "passed"),
    ],
    ids=[
        "passed_then_failed",
        "one_then_zero",
        "unknown_then_failed",
        "non_dict_then_zero",
        "passed_then_unknown",
        "one_then_non_dict",
        "all_safe",
    ],
)
def test_flash_verdict_reads_every_entry(server, entries, status):
    """As on the standard path: any harmful entry fails; else any unreadable one is no_verdict."""
    evaluations = [
        e if e == "junk" else {"name": "toxicity", "output": e, "reason": ""}
        for e in entries
    ]
    result = _flash(server, {"result": [{"evaluations": evaluations}]})

    if status == "no_verdict":
        result.pop("time_taken")
        assert result == _flash_not_run_expected(
            "no_verdict", reason="Unrecognised verdict returned."
        )
    else:
        assert result["status"] == status
        assert result["completed_rules"] == ["ProtectFlash"]
        assert result["failed_rule"] == ("ProtectFlash" if status == "failed" else None)
        assert result["refusals"] == []


@pytest.mark.parametrize(
    "status, body, code, reason",
    [
        (
            429,
            {"code": "rate_limited", "message": "Rate limit exceeded"},
            "rate_limited",
            "Rate limit exceeded",
        ),
        (
            402,
            {"code": "BUDGET_PAUSED", "message": "Budget paused"},
            "BUDGET_PAUSED",
            "Budget paused",
        ),
        (400, {"code": "bad_input", "message": "boom " + TEXT}, "bad_input", None),
        (401, {"detail": "boom " + TEXT}, "rejected", None),
        (403, {"code": "forbidden", "message": "boom " + TEXT}, "forbidden", None),
    ],
    ids=["http_429", "http_402", "http_400_coded", "http_401_codeless", "http_403_coded"],
)
def test_flash_server_refusal_keeps_code(server, status, body, code, reason):
    """As on the standard path: the server's code, not "transport"."""
    result = _flash(server, body, status=status)

    result.pop("time_taken")
    assert result == _flash_not_run_expected(code, status, reason)
    assert "boom" not in str(result)


@pytest.mark.parametrize(
    "inputs", [TEXT, [TEXT, "second input"]], ids=["str", "list"]
)
def test_flash_zero_budget_not_passed(server, inputs):
    server["body"] = _verdict("Passed")
    result = Protect().protect(inputs, use_flash=True, timeout=0)

    assert server["requests"] == []
    result.pop("time_taken")
    assert result == _flash_not_run_expected("budget_exhausted")


@pytest.mark.parametrize(
    "text",
    [
        "/media/sample.png",
        "//[draft/notes.txt",
        "  ./sample.wav  ",
        "notes.txt",
        "data:image/png;base64,AA==",
        "https://example.com/sample.wav",
    ],
)
def test_adapter_leaves_inputs_unchanged_without_filesystem_access(monkeypatch, text):
    def forbidden(*args, **kwargs):
        pytest.fail("Protect must not look up or open screened text as a local file")

    with monkeypatch.context() as patch:
        patch.setattr("os.stat", forbidden)
        patch.setattr("builtins.open", forbidden)
        adapted = ProtectInputAdapter(input=text)

    assert adapted.model_dump() == {"input": text, "call_type": "protect"}


@pytest.mark.parametrize("use_flash", [False, True], ids=["standard", "flash"])
@pytest.mark.parametrize(
    "bad",
    ["data:text/plain,hello", "https://github.com/o/r/blob/main/a.png"],
    ids=["data_text_uri", "github_blob"],
)
def test_invalid_input_failed_invalid_input(server, bad, use_flash):
    """Input the adapter rejects: failed with code invalid_input, no request."""
    server["body"] = _verdict("Passed")
    if use_flash:
        result, rule = _flash(server, inputs=bad), "ProtectFlash"
    else:
        result, rule = _standard(server, inputs=bad), "toxicity"

    assert server["requests"] == []
    assert result["status"] == "failed"
    assert result["completed_rules"] == []
    assert result["uncompleted_rules"] == [rule]
    assert result["refusals"] == [_refusal("invalid_input", rule=rule)]
    assert result["messages"] != bad


@pytest.mark.parametrize(
    "inputs, second, status",
    [
        (TEXT, "Passed", "passed"),
        ([TEXT, "second input"], "Passed", "passed"),
        ([TEXT, "second input"], "Failed", "failed"),
    ],
    ids=["str", "list", "list_second_fails"],
)
def test_flash_list_input_and_echo(server, inputs, second, status):
    server["respond"] = lambda sent: (
        200,
        _verdict("Passed" if sent["inputs"][0]["input"] == TEXT else second),
    )
    result = _flash(server, inputs=inputs)

    texts = [inputs] if isinstance(inputs, str) else inputs
    assert [r["inputs"] for r in server["requests"]] == [
        [{"input": t, "call_type": "protect"}] for t in texts
    ]
    assert result["status"] == status
    assert result["completed_rules"] == ["ProtectFlash"]
    assert result["refusals"] == []
    if status == "passed":
        assert result["messages"] == TEXT
        assert result["reasons"] == [ALL_PASSED]
    else:
        assert result["failed_rule"] == "ProtectFlash"
        assert result["messages"] == "Response cannot be generated as the input fails the checks"


@pytest.mark.parametrize(
    "inputs", [TEXT, [TEXT, "second input"]], ids=["str", "list"]
)
def test_flash_non_dict_rule_raises_invalid_value(server, inputs):
    with pytest.raises(InvalidValueType):
        Protect().protect(
            inputs, protect_rules=["toxicity"], use_flash=True, timeout=1500
        )

    assert server["requests"] == []


def test_flash_request_keys_match_contract(server):
    result = _flash(server, _verdict("Failed"))

    sent = server["requests"][-1]
    assert set(sent) == {"inputs", "config", "protect_flash"}
    assert sent["protect_flash"] is True
    assert set(sent["config"]) == {"76"}
    assert sent["inputs"] == [{"input": TEXT, "call_type": "protect"}]

    assert set(result) == {
        "status",
        "completed_rules",
        "uncompleted_rules",
        "failed_rule",
        "messages",
        "reasons",
        "time_taken",
        "refusals",
    }
    assert result["status"] == "failed"
    assert result["failed_rule"] == "ProtectFlash"
    assert result["refusals"] == []


# --------------------------------------------------------------------------
# TuringBackend mapping
# --------------------------------------------------------------------------


def _turing(monkeypatch, response):
    backend = TuringBackend(GuardrailModel.TURING_SAFETY, fi_api_key="k", fi_secret_key="s")
    monkeypatch.setattr(backend._protect, "protect", lambda *a, **kw: response)
    return backend.classify(TEXT, RailType.INPUT)


@pytest.mark.parametrize(
    "response",
    [
        {
            "status": "error",
            "completed_rules": [],
            "uncompleted_rules": ["ProtectFlash"],
            "failed_rule": None,
            "messages": "Evaluation failed",
            "reasons": ["No evaluation results returned"],
        },
        {
            "status": "passed",
            "completed_rules": [],
            "uncompleted_rules": ["content_moderation"],
            "failed_rule": [],
            "messages": TEXT,
            "reasons": [ALL_PASSED],
            "refusals": [],
        },
        {
            "status": "failed",
            "completed_rules": [],
            "uncompleted_rules": ["content_moderation"],
            "failed_rule": [],
            "messages": _NOT_RUN_MESSAGE,
            "reasons": ["content_moderation check was not run (timeout)"],
            "refusals": [_refusal("timeout", rule="content_moderation")],
        },
        {
            "status": "failed",
            "completed_rules": [],
            "uncompleted_rules": ["ProtectFlash"],
            "failed_rule": None,
            "messages": _NOT_RUN_MESSAGE,
            "reasons": ["ProtectFlash check was not run (transport, 500)"],
            "refusals": [_refusal("transport", rule="ProtectFlash", status_code=500)],
        },
        {
            "status": "passed",
            "completed_rules": ["content_moderation"],
            "uncompleted_rules": [],
            "failed_rule": [],
            "messages": TEXT,
            "reasons": [ALL_PASSED],
            "refusals": [_refusal("timeout", rule="content_moderation")],
        },
        {
            "status": None,
            "completed_rules": [],
            "uncompleted_rules": [],
            "failed_rule": None,
            "messages": TEXT,
            "reasons": [ALL_PASSED],
            "refusals": [],
        },
        {
            "status": "PASSED",
            "completed_rules": ["ProtectFlash"],
            "uncompleted_rules": [],
            "failed_rule": None,
            "messages": TEXT,
            "reasons": [ALL_PASSED],
            "refusals": [],
        },
    ],
    ids=[
        "unknown_status",
        "passed_with_uncompleted",
        "failed_not_run_only",
        "flash_not_run",
        "passed_with_refusals",
        "status_none",
        "status_uppercase",
    ],
)
def test_turing_unknown_or_uncompleted_status_is_error(monkeypatch, response):
    results = _turing(monkeypatch, response)

    assert len(results) == 1
    r = results[0]
    assert r.category == "error"
    assert r.passed is False
    assert r.action == "block"
    if response["status"] == "failed":
        assert r.reason == "Error during classification: " + response["reasons"][0]
    else:
        # Never the reason text of a non-failed response ("All checks passed").
        assert r.reason == "Error during classification: check did not run"
    assert ALL_PASSED not in r.reason


@pytest.mark.parametrize(
    "fail_open", [False, True], ids=["fail_open_false", "fail_open_true"]
)
def test_guardrails_turing_not_run_fail_open_control(server, fail_open):
    """No verdict from Turing: an error result; it blocks unless fail_open=True."""
    server["body"] = EMPTY
    guardrails = Guardrails(
        config=GuardrailsConfig(
            models=[GuardrailModel.TURING_SAFETY], fail_open=fail_open
        ),
        fi_api_key="k",
        fi_secret_key="s",
        fi_base_url=server["url"],
    )

    response = guardrails.screen_input(TEXT)

    assert server["requests"], "Turing never reached the stub server"
    assert [r.category for r in response.results] == ["error"]
    if fail_open:
        assert response.passed is True
        assert response.blocked_categories == []
    else:
        assert response.passed is False
        assert response.blocked_categories == ["error"]


@pytest.mark.parametrize(
    "output", [None, "", "maybe", 0.5], ids=["none", "empty", "maybe", "half"]
)
def test_guardrails_default_config_flash_no_verdict_blocks(server, output):
    """Default config (Turing Flash, fail_open=False), end to end: no verdict blocks."""
    config = GuardrailsConfig()
    assert config.models == [GuardrailModel.TURING_FLASH]
    assert config.fail_open is False
    server["body"] = _verdict(output)
    guardrails = Guardrails(
        config=config, fi_api_key="k", fi_secret_key="s", fi_base_url=server["url"]
    )

    response = guardrails.screen_input(TEXT)

    assert server["requests"], "Turing never reached the stub server"
    assert all(sent["protect_flash"] is True for sent in server["requests"])
    assert response.passed is False
    assert response.blocked_categories == ["error"]
    assert [r.category for r in response.results] == ["error"]
    assert "no_verdict" in response.results[0].reason


@pytest.mark.parametrize(
    "output, passed", [("Passed", True), ("Failed", False)], ids=["passed", "failed"]
)
def test_guardrails_default_config_flash_real_verdict_control(server, output, passed):
    """Control: on the default config a real flash verdict still decides."""
    server["body"] = _verdict(output)
    guardrails = Guardrails(
        config=GuardrailsConfig(),
        fi_api_key="k",
        fi_secret_key="s",
        fi_base_url=server["url"],
    )

    response = guardrails.screen_input(TEXT)

    assert server["requests"], "Turing never reached the stub server"
    assert response.passed is passed
    assert "error" not in response.blocked_categories


@pytest.mark.parametrize(
    "model",
    [GuardrailModel.TURING_SAFETY, GuardrailModel.TURING_FLASH],
    ids=["safety", "flash"],
)
def test_guardrails_invalid_input_blocks_with_fail_open(server, model):
    """Rejected input is about the content, so it blocks even with fail_open=True."""
    server["body"] = _verdict("Passed")
    guardrails = Guardrails(
        config=GuardrailsConfig(models=[model], fail_open=True),
        fi_api_key="k",
        fi_secret_key="s",
        fi_base_url=server["url"],
    )

    response = guardrails.screen_input("data:text/plain,hello")

    assert server["requests"] == []
    assert response.passed is False
    assert [r.category for r in response.results] == ["refused"]
    assert response.blocked_categories == ["refused"]


def test_guardrails_fail_open_still_blocks_a_rejected_request(server):
    """A codeless 4xx may be the input itself being refused: fail_open never passes it."""
    server["status"] = 422
    server["body"] = {"detail": "rejected"}
    guardrails = Guardrails(
        config=GuardrailsConfig(models=[GuardrailModel.TURING_SAFETY], fail_open=True),
        fi_api_key="k",
        fi_secret_key="s",
        fi_base_url=server["url"],
    )

    response = guardrails.screen_input(TEXT)

    assert server["requests"], "Turing never reached the stub server"
    assert response.passed is False
    assert response.blocked_categories == ["refused"]


class _SafeBackend(BaseBackend):
    """Second backend stub that always answers safe."""

    def classify(self, content, rail_type, context=None, metadata=None):
        return [GuardrailResult(passed=True, category="safe", score=0.0, model=self.model_name)]


@pytest.mark.parametrize(
    "fail_open", [False, True], ids=["fail_open_false", "fail_open_true"]
)
def test_guardrails_majority_flash_rate_limited_blocks_as_refused(
    server, monkeypatch, fail_open
):
    """Turing Flash refused (429) next to a safe backend: MAJORITY voting
    cannot pass the content; it blocks as "refused"."""
    server["status"] = 429
    server["body"] = {"code": "rate_limited", "message": "Rate limit exceeded"}
    create = Guardrails._create_backend
    monkeypatch.setattr(
        Guardrails,
        "_create_backend",
        lambda self, model: _SafeBackend(model)
        if model == GuardrailModel.OPENAI_MODERATION
        else create(self, model),
    )
    guardrails = Guardrails(
        config=GuardrailsConfig(
            models=[GuardrailModel.TURING_FLASH, GuardrailModel.OPENAI_MODERATION],
            aggregation=AggregationStrategy.MAJORITY,
            fail_open=fail_open,
        ),
        fi_api_key="k",
        fi_secret_key="s",
        fi_base_url=server["url"],
    )

    response = guardrails.screen_input(TEXT)

    assert len(server["requests"]) == 1
    assert sorted(r.category for r in response.results) == ["refused", "safe"]
    assert response.passed is False
    assert "refused" in response.blocked_categories


@pytest.mark.parametrize(
    "fail_open", [False, True], ids=["fail_open_false", "fail_open_true"]
)
def test_guardrails_default_timeout_rate_limited_blocks_as_refused(
    server, monkeypatch, fail_open
):
    """Default timeout_ms, real retry sleeps, sync and async: a 429 is not
    retried, so it is classified as "refused" inside the budget, not cut off
    as a timeout."""
    monkeypatch.setattr("fi._alk_internal.api.auth.time.sleep", _REAL_SLEEP)
    server["status"] = 429
    server["body"] = {"code": "rate_limited", "message": "Rate limit exceeded"}
    config = GuardrailsConfig(fail_open=fail_open)
    assert config.timeout_ms == 1000
    guardrails = Guardrails(
        config=config, fi_api_key="k", fi_secret_key="s", fi_base_url=server["url"]
    )

    for screen in (
        guardrails.screen_input,
        lambda text: asyncio.run(guardrails.screen_input_async(text)),
    ):
        server["requests"].clear()
        response = screen(TEXT)

        assert len(server["requests"]) == 1
        assert [r.category for r in response.results] == ["refused"]
        assert response.passed is False
        assert response.blocked_categories == ["refused"]


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize(
    "fail_open", [False, True], ids=["fail_open_false", "fail_open_true"]
)
def test_guardrails_safety_refused_rule_does_not_wait_for_siblings(
    server, fail_open, mode
):
    """Turing Safety on the default timeout_ms: one rule is refused (429) while
    its two siblings still run. Protect reports the refusal at once instead of
    waiting for them, so it blocks as "refused" (the siblings are an "error")."""
    release = threading.Event()

    def respond(sent):
        if "15" in sent["config"]:  # Toxicity
            return 429, {"code": "rate_limited", "message": "Rate limit exceeded"}
        release.wait(10)
        return 200, _verdict("Passed")

    server["respond"] = respond
    config = GuardrailsConfig(models=[GuardrailModel.TURING_SAFETY], fail_open=fail_open)
    assert config.timeout_ms == 1000
    guardrails = Guardrails(
        config=config, fi_api_key="k", fi_secret_key="s", fi_base_url=server["url"]
    )

    start = time.monotonic()
    try:
        if mode == "sync":
            response = guardrails.screen_input(TEXT)
        else:
            response = asyncio.run(guardrails.screen_input_async(TEXT))
        elapsed = time.monotonic() - start
    finally:
        release.set()

    assert elapsed < 5
    assert sorted(r.category for r in response.results) == ["error", "refused"]
    error = next(r for r in response.results if r.category == "error")
    assert error.reason == (
        "Error during classification: check did not run (cancelled, cancelled)"
    )
    assert response.passed is False
    assert "refused" in response.blocked_categories


_NOT_RUN =["timeout", "budget_exhausted", "no_verdict", "check_error", "transport"]


def _failed_next_to_not_run(code):
    """content_moderation failed; security did not run (``code``) in the same call."""
    return {
        "status": "failed",
        "completed_rules": ["content_moderation"],
        "uncompleted_rules": ["security"],
        "failed_rule": ["content_moderation"],
        "messages": "blocked",
        "reasons": ["rude", f"security check was not run ({code})"],
        "refusals": [_refusal(code, rule="security")],
    }


@pytest.mark.parametrize("code", _NOT_RUN)
def test_turing_not_run_sibling_of_failed_rule_reports_error(monkeypatch, code):
    """A check that did not run is reported as "error" next to the detection."""
    results = _turing(monkeypatch, _failed_next_to_not_run(code))

    assert [r.category for r in results] == ["toxicity", "error"]
    assert all(r.passed is False and r.action == "block" for r in results)
    assert results[1].score == 0.0
    assert results[1].reason == f"Error during classification: check did not run ({code})"


@pytest.mark.parametrize(
    "response, categories",
    [
        (
            {
                "status": "failed",
                "completed_rules": ["content_moderation"],
                "uncompleted_rules": ["security"],
                "failed_rule": ["content_moderation"],
                "messages": "blocked",
                "reasons": ["rude"],
                "refusals": [],
            },
            ["toxicity", "error"],
        ),
        (
            {
                "status": "failed",
                "completed_rules": [],
                "uncompleted_rules": ["content_moderation", "security", "security"],
                "failed_rule": [],
                "messages": _NOT_RUN_MESSAGE,
                "reasons": ["security check was not run (rate_limited)"],
                "refusals": [
                    _refusal("rate_limited", rule="security", status_code=429)
                ],
            },
            ["refused", "error"],
        ),
    ],
    ids=["failed_rule", "server_refusal"],
)
def test_turing_cancelled_sibling_reports_error(monkeypatch, response, categories):
    """An uncompleted rule with no refusals entry (cancelled, or still running
    when the batch stopped) did not run either: an "error" next to the block."""
    results = _turing(monkeypatch, response)

    assert [r.category for r in results] == categories
    assert all(r.passed is False and r.action == "block" for r in results)
    cancelled = len(response["uncompleted_rules"]) - len(response["refusals"])
    assert results[-1].reason == (
        "Error during classification: check did not run ("
        + ", ".join(["cancelled"] * cancelled)
        + ")"
    )


def _with_safe_openai(monkeypatch):
    create = Guardrails._create_backend
    monkeypatch.setattr(
        Guardrails,
        "_create_backend",
        lambda self, model: _SafeBackend(model)
        if model == GuardrailModel.OPENAI_MODERATION
        else create(self, model),
    )
    return GuardrailsConfig(
        models=[GuardrailModel.TURING_SAFETY, GuardrailModel.OPENAI_MODERATION],
        aggregation=AggregationStrategy.MAJORITY,
        fail_open=False,
        timeout_ms=20000,
    )


@pytest.mark.parametrize("mode", ["majority_safe_backend", "flag_action"])
@pytest.mark.parametrize("code", _NOT_RUN)
def test_guardrails_not_run_sibling_of_failed_rule_blocks(monkeypatch, code, mode):
    """Neither a safe second vote nor a flag action on the detection can pass a
    response in which a sibling check did not run."""
    monkeypatch.setattr(
        Protect, "protect", lambda self, *a, **kw: _failed_next_to_not_run(code)
    )
    if mode == "majority_safe_backend":
        config = _with_safe_openai(monkeypatch)
    else:
        config = GuardrailsConfig(
            models=[GuardrailModel.TURING_SAFETY],
            categories={"toxicity": SafetyCategory(name="toxicity", action="flag")},
            fail_open=False,
        )
    guardrails = Guardrails(config=config, fi_api_key="k", fi_secret_key="s")

    response = guardrails.screen_input(TEXT)

    categories = sorted(r.category for r in response.results)
    assert "toxicity" in categories and "error" in categories
    assert response.passed is False
    assert "error" in response.blocked_categories


@pytest.mark.parametrize("sibling", ["http_503", "maybe"])
def test_guardrails_stub_failed_rule_next_to_not_run_blocks(server, monkeypatch, sibling):
    """End to end over HTTP: toxicity Failed, the other two rules did not run."""

    def respond(sent):
        if "15" in sent["config"]:  # Toxicity
            # Answer last, so the sibling checks are already running or done.
            threading.Event().wait(0.3)
            return 200, _verdict("Failed", "rude")
        if sibling == "http_503":
            return 503, {"detail": "down"}
        return 200, _verdict("Maybe")

    server["respond"] = respond
    guardrails = Guardrails(
        config=_with_safe_openai(monkeypatch),
        fi_api_key="k",
        fi_secret_key="s",
        fi_base_url=server["url"],
    )

    response = guardrails.screen_input(TEXT)

    code = "transport" if sibling == "http_503" else "no_verdict"
    assert sorted(r.category for r in response.results) == ["error", "safe", "toxicity"]
    error = next(r for r in response.results if r.category == "error")
    assert error.reason == f"Error during classification: check did not run ({code}, {code})"
    assert response.passed is False
    assert "error" in response.blocked_categories


# --------------------------------------------------------------------------
# Controls
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "response, category",
    [
        (
            {
                "status": "failed",
                "completed_rules": ["content_moderation"],
                "uncompleted_rules": [],
                "failed_rule": ["content_moderation"],
                "messages": "blocked",
                "reasons": ["rude"],
                "refusals": [],
            },
            "toxicity",
        ),
        (
            {
                "status": "failed",
                "completed_rules": [],
                "uncompleted_rules": ["content_moderation"],
                "failed_rule": [],
                "messages": _NOT_RUN_MESSAGE,
                "reasons": [
                    "content_moderation check was not run (rate_limited): Rate limit exceeded"
                ],
                "refusals": [
                    _refusal(
                        "rate_limited",
                        "Rate limit exceeded",
                        rule="content_moderation",
                        status_code=429,
                    )
                ],
            },
            "refused",
        ),
        (
            {
                "status": "failed",
                "completed_rules": [],
                "uncompleted_rules": ["content_moderation"],
                "failed_rule": [],
                "messages": "Input cannot be empty.",
                "reasons": ["No evaluation results returned"],
                "refusals": [_refusal("invalid_input", rule="content_moderation")],
            },
            "refused",
        ),
        (
            {
                "status": "failed",
                "completed_rules": ["ProtectFlash"],
                "uncompleted_rules": [],
                "failed_rule": "ProtectFlash",
                "messages": "blocked",
                "reasons": ["flagged"],
                "refusals": [],
            },
            "harmful_content",
        ),
        (
            {
                "status": "failed",
                "completed_rules": [],
                "uncompleted_rules": ["ProtectFlash"],
                "failed_rule": None,
                "messages": _NOT_RUN_MESSAGE,
                "reasons": ["ProtectFlash check was not run (BUDGET_PAUSED, 402)"],
                "refusals": [
                    _refusal("BUDGET_PAUSED", rule="ProtectFlash", status_code=402)
                ],
            },
            "refused",
        ),
        (
            {
                "status": "failed",
                "completed_rules": [],
                "uncompleted_rules": ["content_moderation", "security"],
                "failed_rule": [],
                "messages": _NOT_RUN_MESSAGE,
                "reasons": [
                    "content_moderation check was not run (timeout)",
                    "security check was not run (rejected)",
                ],
                "refusals": [
                    _refusal("timeout", rule="content_moderation"),
                    _refusal("rejected", rule="security", status_code=403),
                ],
            },
            # The refusal blocks; the check that did not run is also an error.
            ["refused", "error"],
        ),
        (
            {
                "status": "failed",
                "completed_rules": ["content_moderation"],
                "uncompleted_rules": ["security"],
                "failed_rule": ["content_moderation"],
                "messages": "blocked",
                "reasons": ["rude", "security check was not run (rate_limited)"],
                "refusals": [
                    _refusal("rate_limited", rule="security", status_code=429)
                ],
            },
            ["toxicity", "refused"],
        ),
    ],
    ids=[
        "real_fail",
        "server_refusal",
        "invalid_input",
        "flash_real_fail",
        "flash_server_refusal",
        "not_run_and_rejected",
        "real_fail_and_server_refusal",
    ],
)
def test_turing_real_verdict_or_server_refusal_still_blocks_control(
    monkeypatch, response, category
):
    """A real fail blocks by its category; a server refusal or rejected input
    blocks as "refused" (also next to a real fail). Neither is an error; only a
    check that did not run next to them is ("not_run_and_rejected")."""
    results = _turing(monkeypatch, response)

    expected = category if isinstance(category, list) else [category]
    assert [r.category for r in results] == expected
    assert all(
        r.passed is False
        and r.action == "block"
        and r.score == (0.0 if r.category == "error" else 1.0)
        for r in results
    )
