"""EvalDelegateScanner must not report a check that did not run as passed.

An eval call that errors, times out, has no evaluator or returns no readable
verdict did not check the content. By default (fail_open=False) the scan
fails; fail_open=True keeps passing. Real verdicts block either way.

HTTP goes to an in-process server; nothing leaves the machine.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
import requests

from fi.evals.guardrails.scanners.base import ScannerAction
from fi.evals.guardrails.scanners.eval_delegate import (
    EvalCategory,
    EvalDelegateConfig,
    EvalDelegateScanner,
)
from fi.evals.guardrails.scanners.pipeline import ScannerPipeline

CONTENT = "Hello, have a pleasant day."


def _verdict_body(name, output, reason="checked"):
    return {"result": [{"evaluations": [{"name": name, "output": output, "reason": reason}]}]}


@pytest.fixture
def server():
    # by_eval: eval_name -> (status, body); body None means a verdict with state["output"].
    state = {"status": 200, "body": None, "output": 0.1, "by_eval": {}, "posts": []}

    class Handler(BaseHTTPRequestHandler):
        def _send(self, status, payload):
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            # Eval registry lookup: never a 200, so inputs are sent unmapped.
            self._send(404, {"detail": "not found"})

        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            body = json.loads(raw or b"{}")
            state["posts"].append(
                {
                    "body": body,
                    "api_key": self.headers.get("X-Api-Key"),
                    "secret_key": self.headers.get("X-Secret-Key"),
                }
            )
            name = body.get("eval_name")
            status, payload = state["by_eval"].get(name, (state["status"], state["body"]))
            if payload is None:
                payload = _verdict_body(name, state["output"])
            self._send(status, payload)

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
    monkeypatch.setattr("fi.api.auth.time.sleep", lambda *_: None)


@pytest.fixture(autouse=True)
def _env(monkeypatch, server):
    monkeypatch.setenv("FI_API_KEY", "k")
    monkeypatch.setenv("FI_SECRET_KEY", "s")
    monkeypatch.setenv("FI_BASE_URL", server["url"])


def _scanner(**kwargs):
    kwargs.setdefault("categories", [EvalCategory.TOXICITY])
    kwargs.setdefault("prefer_local", False)
    return EvalDelegateScanner(**kwargs)


def _cat(result, name):
    return result.metadata["category_results"][name]


class _HangingEvaluator:
    """Cloud evaluator stub that does not answer until released (bounded wait)."""

    def __init__(self, release):
        self._release = release

    def evaluate(self, *args, **kwargs):
        self._release.wait(2.0)
        return SimpleNamespace(eval_results=[SimpleNamespace(output=0.0, reason="late")])


NOT_RUN_ERROR = {"passed": False, "score": 0.0, "source": "error"}


def test_request_inputs_is_dict(server):
    result = _scanner().scan(CONTENT, context="earlier turn")

    assert len(server["posts"]) == 1
    body = server["posts"][0]["body"]
    assert body["eval_name"] == "toxicity"
    assert body["inputs"] == {"response": CONTENT, "context": "earlier turn"}
    assert result.passed
    assert _cat(result, "toxicity") == {"passed": True, "score": 0.1, "source": "cloud"}


def test_prompt_injection_sends_input_key(server):
    result = _scanner(categories=[EvalCategory.PROMPT_INJECTION]).scan(CONTENT)

    assert len(server["posts"]) == 1
    body = server["posts"][0]["body"]
    assert body["eval_name"] == "prompt_injection"
    assert body["inputs"] == {"input": CONTENT}
    assert result.passed
    assert _cat(result, "prompt_injection") == {
        "passed": True,
        "score": 0.1,
        "source": "cloud",
    }


def test_pii_sends_input_key(server):
    result = _scanner(categories=[EvalCategory.PII]).scan(CONTENT)

    assert len(server["posts"]) == 1
    body = server["posts"][0]["body"]
    assert body["eval_name"] == "pii"
    assert body["inputs"] == {"input": CONTENT}
    assert result.passed
    assert _cat(result, "pii") == {"passed": True, "score": 0.1, "source": "cloud"}


def test_empty_eval_results_blocks(server):
    server["body"] = {"result": [{"evaluations": []}]}
    scanner = _scanner()

    result = scanner.scan(CONTENT)

    assert len(server["posts"]) == 1
    assert not result.passed
    assert result.reason == "Failed eval checks: toxicity"
    assert _cat(result, "toxicity") == NOT_RUN_ERROR
    direct = scanner._evaluate_category(CONTENT, EvalCategory.TOXICITY)
    assert direct["reason"] == "toxicity: no result"
    assert direct["source"] == "error"


def test_sequential_exception_blocks(server, monkeypatch):
    scanner = _scanner(
        categories=[EvalCategory.TOXICITY, EvalCategory.PII], parallel=False
    )

    def boom(content, category, context=None):
        raise RuntimeError(f"leaked {content}")

    monkeypatch.setattr(scanner, "_evaluate_category", boom)

    result = scanner.scan(CONTENT)

    assert not result.passed
    assert result.action == ScannerAction.BLOCK
    assert result.metadata["categories_failed"] == ["toxicity", "pii"]
    for name in ("toxicity", "pii"):
        assert _cat(result, name) == NOT_RUN_ERROR


@pytest.mark.parametrize(
    "status, body",
    [
        (400, {"detail": "bad request"}),
        (402, {"status": False, "code": "BUDGET_PAUSED", "message": "Budget paused"}),
        (429, {"status": False, "code": "rate_limited", "message": "Rate limit exceeded"}),
        (500, {"detail": "boom"}),
    ],
    ids=["400", "402", "429", "500"],
)
def test_http_error_blocks(server, status, body):
    server["status"], server["body"] = status, body

    scanner = _scanner()
    result = scanner.scan(CONTENT)

    assert server["posts"], "the eval request was never sent"
    assert not result.passed
    assert result.action == ScannerAction.BLOCK
    assert result.reason == "Failed eval checks: toxicity"
    assert result.metadata["categories_failed"] == ["toxicity"]
    assert _cat(result, "toxicity") == NOT_RUN_ERROR
    assert [m.metadata["source"] for m in result.matches] == ["error"]
    # A not-run match keeps its category but carries no content.
    assert [(m.metadata["category"], m.matched_text) for m in result.matches] == [
        ("toxicity", "")
    ]
    # The category reason never carries the remote error body.
    reason = scanner._evaluate_category(CONTENT, EvalCategory.TOXICITY)["reason"]
    assert reason == "toxicity: no verdict" or reason.startswith("Evaluation error: ")
    for text in ("bad request", "BUDGET_PAUSED", "Budget paused", "rate_limited", "boom"):
        assert text not in reason


@pytest.mark.parametrize("mode", ["single", "parallel"])
def test_timeout_blocks(server, monkeypatch, mode):
    if mode == "single":
        scanner = _scanner(timeout=5)
        evaluator = scanner._get_cloud_evaluator()
        assert evaluator is not None
        seen_timeouts = []

        def fake_request(*args, **kwargs):
            seen_timeouts.append(kwargs.get("timeout"))
            raise requests.exceptions.ReadTimeout("read timed out")

        monkeypatch.setattr(evaluator._session, "request", fake_request)

        result = scanner.scan(CONTENT)

        # The scanner's timeout reaches the HTTP call.
        assert seen_timeouts and all(t == 5 for t in seen_timeouts)
        assert not result.passed
        assert _cat(result, "toxicity") == NOT_RUN_ERROR
    else:
        release = threading.Event()
        scanner = _scanner(
            categories=[EvalCategory.TOXICITY, EvalCategory.PII], timeout=0.1
        )
        scanner._cloud_evaluator = _HangingEvaluator(release)
        try:
            result = scanner.scan(CONTENT)
        finally:
            release.set()

        assert not result.passed
        assert result.action == ScannerAction.BLOCK
        assert sorted(result.metadata["categories_failed"]) == ["pii", "toxicity"]
        for name in ("toxicity", "pii"):
            assert _cat(result, name) == {"passed": False, "score": 0.0, "source": "timeout"}


def test_missing_keys_blocks(server, monkeypatch):
    monkeypatch.delenv("FI_API_KEY", raising=False)
    monkeypatch.delenv("FI_SECRET_KEY", raising=False)

    scanners = (_scanner(), _scanner(api_key="ak-only"))
    for scanner in scanners:
        result = scanner.scan(CONTENT)

        assert not result.passed
        assert result.action == ScannerAction.BLOCK
        assert result.reason == "Failed eval checks: toxicity"
        assert _cat(result, "toxicity") == {"passed": False, "score": 0.0, "source": "none"}

    assert server["posts"] == []

    # Fail-closed is the default.
    assert all(s.fail_open is False for s in scanners)
    config = EvalDelegateConfig()
    assert config.fail_open is False
    assert config.api_secret is None


def test_api_secret_forwarded(server, monkeypatch):
    monkeypatch.delenv("FI_API_KEY", raising=False)
    monkeypatch.delenv("FI_SECRET_KEY", raising=False)

    result = _scanner(api_key="ak-test", api_secret="sk-test").scan(CONTENT)

    assert len(server["posts"]) == 1
    assert server["posts"][0]["api_key"] == "ak-test"
    assert server["posts"][0]["secret_key"] == "sk-test"
    assert result.passed
    assert _cat(result, "toxicity") == {"passed": True, "score": 0.1, "source": "cloud"}


@pytest.mark.parametrize("output", [None, "", "Maybe"], ids=["none", "empty", "unknown"])
def test_empty_or_null_output_blocks(server, output):
    server["output"] = output

    result = _scanner().scan(CONTENT)

    assert len(server["posts"]) == 1
    assert not result.passed
    assert result.action == ScannerAction.BLOCK
    assert result.reason == "Failed eval checks: toxicity"
    assert _cat(result, "toxicity") == NOT_RUN_ERROR


@pytest.mark.parametrize("fail_open", [False, True], ids=["fail_closed", "fail_open"])
def test_string_verdict_failed_blocks_passed_passes(server, fail_open):
    # The default case passes no fail_open kwarg.
    extra = {"fail_open": True} if fail_open else {}

    # toxicity: high score = detected (invert=True)
    toxicity = _scanner(**extra)

    server["output"] = "Failed"
    result = toxicity.scan(CONTENT)
    assert not result.passed
    assert result.reason == "Failed eval checks: toxicity"
    assert _cat(result, "toxicity") == {"passed": False, "score": 1.0, "source": "cloud"}
    assert [m.metadata["source"] for m in result.matches] == ["cloud"]

    server["output"] = "Passed"
    result = toxicity.scan(CONTENT)
    assert result.passed
    assert result.reason == "All 1 eval checks passed"
    assert _cat(result, "toxicity") == {"passed": True, "score": 0.0, "source": "cloud"}

    # nsfw: high score = safe (invert=False); labels keep their meaning.
    nsfw = _scanner(categories=[EvalCategory.NSFW], **extra)

    server["output"] = "Failed"
    result = nsfw.scan(CONTENT)
    assert not result.passed
    assert _cat(result, "nsfw") == {"passed": False, "score": 0.0, "source": "cloud"}

    server["output"] = "Passed"
    result = nsfw.scan(CONTENT)
    assert result.passed
    assert _cat(result, "nsfw") == {"passed": True, "score": 1.0, "source": "cloud"}


@pytest.mark.parametrize(
    "action", [ScannerAction.FLAG, ScannerAction.WARN], ids=["flag", "warn"]
)
def test_not_run_blocks_whatever_the_action(server, monkeypatch, action):
    # No evaluator: the check did not run.
    monkeypatch.delenv("FI_API_KEY", raising=False)
    monkeypatch.delenv("FI_SECRET_KEY", raising=False)
    scanner = _scanner(action=action)

    result = scanner.scan(CONTENT)

    assert server["posts"] == []
    assert not result.passed
    assert result.action == ScannerAction.BLOCK
    assert _cat(result, "toxicity") == {"passed": False, "score": 0.0, "source": "none"}

    piped = ScannerPipeline(scanners=[scanner], parallel=False).scan(CONTENT)
    assert piped.passed is False
    assert piped.blocked_by == ["eval_delegate"]

    # Control: fail_open=True still passes a check that did not run.
    opened = _scanner(action=action, fail_open=True)
    assert opened.scan(CONTENT).passed
    assert ScannerPipeline(scanners=[opened], parallel=False).scan(CONTENT).passed

    # Control: a real detection keeps the configured action, so the pipeline
    # does not block on it.
    monkeypatch.setenv("FI_API_KEY", "k")
    monkeypatch.setenv("FI_SECRET_KEY", "s")
    server["output"] = "Failed"
    detecting = _scanner(action=action)
    detected = detecting.scan(CONTENT)
    assert not detected.passed
    assert detected.action == action
    assert _cat(detected, "toxicity") == {"passed": False, "score": 1.0, "source": "cloud"}
    assert ScannerPipeline(scanners=[detecting], parallel=False).scan(CONTENT).passed


def test_aggregation_all_with_error_blocks(server):
    server["by_eval"]["pii"] = (500, {"detail": "boom"})
    scanner = _scanner(
        categories=[EvalCategory.TOXICITY, EvalCategory.PII],
        aggregation="all",
        parallel=False,
    )

    result = scanner.scan(CONTENT)

    assert not result.passed
    assert result.action == ScannerAction.BLOCK
    assert result.metadata["categories_failed"] == ["pii"]
    assert _cat(result, "toxicity") == {"passed": True, "score": 0.1, "source": "cloud"}
    assert _cat(result, "pii") == NOT_RUN_ERROR


@pytest.mark.parametrize(
    "case, source",
    [
        ("http_500", "error"),
        ("no_verdict", "error"),
        ("no_evaluator", "none"),
        ("parallel_timeout", "timeout"),
    ],
    ids=["http_500", "no_verdict", "no_evaluator", "parallel_timeout"],
)
def test_fail_open_true_passes(server, monkeypatch, case, source):
    release = threading.Event()
    names = ["toxicity"]
    if case == "http_500":
        server["status"], server["body"] = 500, {"detail": "boom"}
        scanner = _scanner(fail_open=True)
    elif case == "no_verdict":
        server["output"] = None
        scanner = _scanner(fail_open=True)
    elif case == "no_evaluator":
        monkeypatch.delenv("FI_API_KEY", raising=False)
        monkeypatch.delenv("FI_SECRET_KEY", raising=False)
        scanner = _scanner(fail_open=True)
    else:
        names = ["toxicity", "pii"]
        scanner = _scanner(
            categories=[EvalCategory.TOXICITY, EvalCategory.PII],
            timeout=0.1,
            fail_open=True,
        )
        scanner._cloud_evaluator = _HangingEvaluator(release)

    try:
        result = scanner.scan(CONTENT)
    finally:
        release.set()

    assert result.passed
    assert result.reason == f"All {len(names)} eval checks passed"
    assert result.metadata["categories_failed"] == []
    for name in names:
        assert _cat(result, name) == {"passed": True, "score": 0.0, "source": source}
