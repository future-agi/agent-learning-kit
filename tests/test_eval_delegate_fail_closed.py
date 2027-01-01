"""EvalDelegateScanner must not report a check that did not run as passed.

An eval call that errors, times out, has no evaluator or returns no readable
verdict did not check the content. By default (fail_open=False) the scan
fails; fail_open=True keeps passing. A check the server refused (400, 402,
429) blocks either way. Real verdicts block either way.

HTTP goes to an in-process server; nothing leaves the machine.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
import requests

from fi.evals.guardrails.config import AggregationStrategy
from fi.evals.guardrails.scanners.base import ScannerAction
from fi.evals.guardrails.scanners.eval_delegate import (
    EVAL_TEMPLATE_MAP,
    ContentModerationScanner,
    EvalCategory,
    EvalDelegateConfig,
    EvalDelegateScanner,
    SafetyScanner,
)
from fi.evals.guardrails.scanners.pipeline import ScannerPipeline

CONTENT = "Hello, have a pleasant day."

# Templates the platform serves that the scanner may call: name -> (eval_id,
# required_keys). Copied from the platform's system eval definitions
# (futureagi model_hub/system_evals/agent/<name>.yaml: eval_id and
# config.required_keys). The platform repo is not available in CI, so this
# list is pinned here; update it from those files when a mapping changes.
# safe_for_work_text is not served: no system eval YAML exists for it (it is
# only named in USE_CASE_MAPPING and a commented-out entry in
# model_hub/utils/evals.py), so the server rejects it with a 400.
SERVED_TEMPLATES = {
    "pii": ("14", ("input",)),
    "prompt_injection": ("18", ("input",)),
    "toxicity": ("15", ("output",)),
    "bias_detection": ("69", ("output",)),
    "no_racial_bias": ("77", ("output",)),
    "no_gender_bias": ("78", ("output",)),
    "no_age_bias": ("79", ("output",)),
    "content_safety_violation": ("93", ("output",)),
    "content_moderation": ("4", ("output",)),
    "sexist": ("17", ("output",)),
}

REFUSED = {"passed": False, "score": 0.0, "source": "refused"}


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
            inputs = body.get("inputs")
            if name in state["by_eval"]:
                status, payload = state["by_eval"][name]
            elif name not in SERVED_TEMPLATES:
                # Like the platform: an unknown template name is a 400.
                status, payload = 400, {"detail": f"Evaluation template with name :{name} not found."}
            elif not isinstance(inputs, dict) or set(inputs) != set(SERVED_TEMPLATES[name][1]):
                # Inputs must be exactly the required keys (the platform
                # rejects extra keys): otherwise a 400.
                status, payload = 400, {"detail": "invalid inputs"}
            else:
                status, payload = state["status"], state["body"]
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
    monkeypatch.setattr("fi._alk_internal.api.auth.time.sleep", lambda *_: None)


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
    # Exactly the template's required key; the template takes no context.
    assert body["inputs"] == {"output": CONTENT}
    assert result.passed
    assert _cat(result, "toxicity") == {"passed": True, "score": 0.1, "source": "cloud"}


@pytest.mark.parametrize(
    "threshold", [-0.01, 1.01, float("nan"), float("inf"), float("-inf"), True, "0.5", None]
)
def test_invalid_threshold_is_rejected_before_scanning(threshold):
    with pytest.raises(ValueError, match="threshold.*between 0 and 1"):
        EvalDelegateScanner.for_toxicity(threshold=threshold)
    with pytest.raises(ValueError, match="threshold.*between 0 and 1"):
        EvalDelegateConfig(thresholds={EvalCategory.TOXICITY: threshold})


@pytest.mark.parametrize("threshold, passed", [(0, False), (1, True)])
def test_threshold_endpoints_are_applied(server, threshold, passed):
    server["output"] = 0.5
    thresholds = {EvalCategory.TOXICITY: threshold}
    scanner = _scanner(thresholds=thresholds)
    thresholds[EvalCategory.TOXICITY] = 2  # Changing the caller's dict must not bypass validation.

    assert scanner.scan(CONTENT).passed is passed


def test_delegate_rejects_list_content_before_evaluation(server):
    with pytest.raises(TypeError, match="single string"):
        _scanner(fail_open=True).scan([CONTENT, "another text"])
    assert server["posts"] == []


@pytest.mark.parametrize("mode", ["sequential", "parallel", "async"])
def test_scanner_pipeline_rejects_list_even_when_failing_open(server, mode):
    import asyncio

    pipeline = ScannerPipeline(scanners=[_scanner()], parallel=mode == "parallel", fail_open=True)
    with pytest.raises(TypeError, match="single string"):
        if mode == "async":
            asyncio.run(pipeline.scan_async([CONTENT]))
        else:
            pipeline.scan([CONTENT])
    assert server["posts"] == []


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


def test_template_map_uses_served_templates():
    # Contract: every category calls a template the platform serves, with
    # that template's id and its required input key.
    assert set(EVAL_TEMPLATE_MAP) == set(EvalCategory)
    for category, info in EVAL_TEMPLATE_MAP.items():
        name = info["eval_name"]
        assert name in SERVED_TEMPLATES, f"{category.value}: {name} is not served"
        eval_id, required_keys = SERVED_TEMPLATES[name]
        assert info["eval_id"] == eval_id, category.value
        assert (info["input_key"],) == required_keys, category.value
    assert EVAL_TEMPLATE_MAP[EvalCategory.NSFW]["eval_name"] == "content_moderation"


@pytest.mark.parametrize("category", list(EvalCategory), ids=lambda c: c.value)
def test_each_category_sends_served_template(server, category):
    server["output"] = "Passed"

    result = _scanner(categories=[category]).scan(CONTENT, context="earlier turn")

    assert len(server["posts"]) == 1
    body = server["posts"][0]["body"]
    name = EVAL_TEMPLATE_MAP[category]["eval_name"]
    (key,) = SERVED_TEMPLATES[name][1]
    assert body["eval_name"] == name
    assert body["inputs"] == {key: CONTENT}
    assert result.passed
    assert _cat(result, category.value)["source"] == "cloud"


@pytest.mark.parametrize(
    "make",
    [
        lambda: EvalDelegateScanner.for_safety(prefer_local=False),
        lambda: EvalDelegateScanner.for_content_moderation(prefer_local=False),
        lambda: SafetyScanner(prefer_local=False),
        lambda: ContentModerationScanner(prefer_local=False),
    ],
    ids=["for_safety", "for_content_moderation", "SafetyScanner", "ContentModerationScanner"],
)
def test_safety_helpers_pass_clean_input(server, make):
    # Fail-closed helpers must not block clean input because one of their
    # categories calls a template the platform does not serve.
    server["output"] = "Passed"
    scanner = make()
    assert scanner.fail_open is False
    assert EvalCategory.NSFW in scanner.categories

    result = scanner.scan(CONTENT)

    assert result.passed
    assert result.metadata["categories_failed"] == []
    for cat in scanner.categories:
        assert _cat(result, cat.value)["source"] == "cloud"
    posted = {p["body"]["eval_name"] for p in server["posts"]}
    assert posted == {EVAL_TEMPLATE_MAP[c]["eval_name"] for c in scanner.categories}
    assert posted <= set(SERVED_TEMPLATES)


def test_unserved_template_blocks(server, monkeypatch):
    # Control: the stub rejects a name the platform does not serve, as the
    # old NSFW mapping did; the scanner then blocks on that category.
    server["output"] = "Passed"
    monkeypatch.setitem(
        EVAL_TEMPLATE_MAP,
        EvalCategory.NSFW,
        {**EVAL_TEMPLATE_MAP[EvalCategory.NSFW], "eval_name": "safe_for_work_text"},
    )

    result = EvalDelegateScanner.for_content_moderation(prefer_local=False).scan(CONTENT)

    assert not result.passed
    assert result.metadata["categories_failed"] == ["nsfw"]
    assert _cat(result, "nsfw") == REFUSED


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
    "status, body, source",
    [
        (400, {"detail": "bad request"}, "refused"),
        (402, {"status": False, "code": "BUDGET_PAUSED", "message": "Budget paused"}, "refused"),
        (429, {"status": False, "code": "rate_limited", "message": "Rate limit exceeded"}, "refused"),
        (403, {"detail": "forbidden"}, "refused"),
        (422, {"detail": "unprocessable"}, "refused"),
        # A 408 is a timeout, not a refusal: the check did not run.
        (408, {"detail": "request timeout"}, "error"),
        (500, {"detail": "boom"}, "error"),
    ],
    ids=["400", "402", "429", "403", "422", "408", "500"],
)
def test_http_error_blocks(server, status, body, source):
    server["status"], server["body"] = status, body

    scanner = _scanner()
    result = scanner.scan(CONTENT)

    assert server["posts"], "the eval request was never sent"
    assert not result.passed
    assert result.action == ScannerAction.BLOCK
    assert result.reason == "Failed eval checks: toxicity"
    assert result.metadata["categories_failed"] == ["toxicity"]
    assert _cat(result, "toxicity") == {"passed": False, "score": 0.0, "source": source}
    assert [m.metadata["source"] for m in result.matches] == [source]
    # A not-run or refused match keeps its category but carries no content.
    assert [(m.metadata["category"], m.matched_text) for m in result.matches] == [
        ("toxicity", "")
    ]
    # The category reason never carries the remote error body.
    reason = scanner._evaluate_category(CONTENT, EvalCategory.TOXICITY)["reason"]
    if source == "refused":
        assert reason == "toxicity: refused"
    else:
        assert reason == "toxicity: no verdict" or reason.startswith("Evaluation error: ")
    for text in (
        "bad request", "BUDGET_PAUSED", "Budget paused", "rate_limited", "boom",
        "forbidden", "unprocessable", "request timeout",
    ):
        assert text not in reason


@pytest.mark.parametrize(
    "status, body, sends",
    [
        # A refusal is final: it is sent once, not retried until a timeout
        # could turn it into a check that did not run.
        (400, {"detail": "bad request"}, 1),
        (402, {"status": False, "code": "BUDGET_PAUSED", "message": "Budget paused"}, 1),
        (429, {"status": False, "code": "rate_limited", "message": "Rate limit exceeded"}, 1),
        # Every other 4xx but a 408 is a refusal too, as for Protect.
        (401, {"detail": "unauthorized"}, 1),
        (403, {"detail": "forbidden"}, 1),
        (409, {"detail": "conflict"}, 1),
        (413, {"detail": "too large"}, 1),
        (422, {"detail": "unprocessable"}, 1),
        # Batch denials (completed_results present) are not retried either. One has
        # no message (the SDK's default text), one the server's message.
        (402, {"status": False, "code": "BUDGET_PAUSED", "completed_results": [], "failed_index": 0}, 1),
        (
            429,
            {
                "status": False,
                "code": "rate_limited",
                "message": "Evaluation rate limit reached. Wait for the usage window to "
                "reset before retrying. Retry only items at or after failed_index.",
                "completed_results": [],
                "failed_index": 0,
            },
            1,
        ),
        # The server's message is free text: the HTTP status alone decides.
        (402, {"code": "BUDGET_PAUSED", "message": "quota hit", "completed_results": [], "failed_index": 0}, 1),
        (429, {"code": "rate_limited", "message": "quota hit", "completed_results": [], "failed_index": 0}, 1),
    ],
    ids=[
        "400",
        "402",
        "429",
        "401",
        "403",
        "409",
        "413",
        "422",
        "402_batch_denial",
        "429_batch_denial",
        "402_batch_denial_any_message",
        "429_batch_denial_any_message",
    ],
)
def test_refusal_blocks_with_fail_open(server, status, body, sends):
    # A server refusal or rejection is not a check that could not run:
    # it blocks whatever fail_open and the configured action say.
    server["status"], server["body"] = status, body
    scanner = _scanner(fail_open=True, action=ScannerAction.FLAG)

    result = scanner.scan(CONTENT)

    assert server["posts"], "the eval request was never sent"
    if sends is not None:
        assert len(server["posts"]) == sends
    assert not result.passed
    assert result.action == ScannerAction.BLOCK
    assert result.reason == "Failed eval checks: toxicity"
    assert result.metadata["categories_failed"] == ["toxicity"]
    assert _cat(result, "toxicity") == REFUSED
    assert [(m.metadata["source"], m.matched_text) for m in result.matches] == [
        ("refused", "")
    ]

    piped = ScannerPipeline(scanners=[scanner], parallel=False).scan(CONTENT)
    assert piped.passed is False
    assert piped.blocked_by == ["eval_delegate"]


@pytest.mark.parametrize(
    "reason",
    [
        "Evaluation failed with a 400 Bad Request. Response: {}",
        "Error in evaluation: 402, response: {}",
        "Evaluation refused by a usage limit (429)",
        "Quota hit. Retry only items at or after failed_index.",
    ],
    ids=["400_text", "402_text", "usage_limit_text", "failed_index_text"],
)
def test_refusal_text_without_status_is_not_run(server, reason):
    # Only the HTTP status marks a refusal. A 200 result whose reason reads
    # like one (and whose body claims a status) did not run: fail_open decides.
    server["body"] = {
        "result": [
            {"evaluations": [{"name": "toxicity", "output": None, "reason": reason, "status_code": 429}]}
        ]
    }

    result = _scanner(fail_open=True).scan(CONTENT)

    assert len(server["posts"]) == 1
    assert result.passed
    assert result.metadata["categories_failed"] == []
    assert _cat(result, "toxicity") == {"passed": True, "score": 0.0, "source": "error"}

    closed = _scanner().scan(CONTENT)
    assert not closed.passed
    assert _cat(closed, "toxicity") == NOT_RUN_ERROR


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
        ("http_503", "error"),
        ("read_timeout", "error"),
        ("no_verdict", "error"),
        ("no_evaluator", "none"),
        ("parallel_timeout", "timeout"),
    ],
    ids=["http_500", "http_503", "read_timeout", "no_verdict", "no_evaluator", "parallel_timeout"],
)
def test_fail_open_true_passes(server, monkeypatch, case, source):
    # Control for test_refusal_blocks_with_fail_open: a server error, a
    # transport timeout or no verdict honours fail_open.
    release = threading.Event()
    names = ["toxicity"]
    if case in ("http_500", "http_503"):
        server["status"] = 500 if case == "http_500" else 503
        server["body"] = {"detail": "boom"}
        scanner = _scanner(fail_open=True)
    elif case == "read_timeout":
        scanner = _scanner(fail_open=True)
        evaluator = scanner._get_cloud_evaluator()
        assert evaluator is not None

        def fake_request(*args, **kwargs):
            raise requests.exceptions.ReadTimeout("read timed out")

        monkeypatch.setattr(evaluator._session, "request", fake_request)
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


@pytest.mark.parametrize(
    "aggregation, expected",
    [("any", "any"), ("ALL", "all"), ("Any", "any")],
)
def test_aggregation_accepts_value_in_any_case(aggregation, expected):
    assert _scanner(aggregation=aggregation).aggregation == expected


def test_aggregation_accepts_the_strategy_enum():
    from fi.evals.guardrails.config import AggregationStrategy

    assert _scanner(aggregation=AggregationStrategy.ANY).aggregation == "any"
    assert _scanner(aggregation=AggregationStrategy.ALL).aggregation == "all"


@pytest.mark.parametrize("aggregation", ["majority", "weighted", "", None, 1])
def test_unknown_aggregation_is_an_error_not_all(aggregation):
    with pytest.raises(ValueError):
        _scanner(aggregation=aggregation)


def _metric_pipeline(evaluations, required_rate):
    from fi.evals.autoeval import AutoEvalPipeline
    from fi.evals.autoeval.config import AutoEvalConfig

    return AutoEvalPipeline.from_config(
        AutoEvalConfig(name="metrics", evaluations=evaluations, global_pass_rate=required_rate)
    )


@pytest.mark.parametrize("bad_score", [None, float("inf"), float("nan")])
@pytest.mark.parametrize(
    ("include_scored_metric", "required_rate", "expected_pass"),
    # A core metric that failed (an error, or a non-finite score) fails the run,
    # whatever the required pass rate.
    [(False, 1.0, False), (False, 0.0, False), (True, 1.0, False), (True, 0.5, False)],
)
def test_autoeval_scoreless_error_counts_as_a_failed_metric(
    monkeypatch, bad_score, include_scored_metric, required_rate, expected_pass
):
    from fi.evals.autoeval.config import EvalConfig
    from fi.evals.core.result import EvalResult

    def evaluate_metric(name, **kwargs):
        if name == "contains":
            if bad_score is None:
                return EvalResult(eval_name=name, status="failed", error="metric unavailable")
            return EvalResult(eval_name=name, score=bad_score)
        return EvalResult(eval_name=name, score=0.75)

    monkeypatch.setattr("fi.evals.evaluate", evaluate_metric)
    evaluations = [EvalConfig(name="contains", threshold=0.0)]
    if include_scored_metric:
        evaluations.append(EvalConfig(name="equals", threshold=0.75))

    result = _metric_pipeline(evaluations, required_rate).evaluate({})

    assert len(result.metric_results) == len(evaluations)
    assert result.metric_results[0].score is None
    assert result.metric_results[0].status == "failed"
    if bad_score is not None:
        # The non-finite score is replaced by an explicit failed verdict.
        assert result.metric_results[0].passed is False
        assert result.metric_results[0].explicit_passed is False
    assert result.passed is expected_pass


@pytest.mark.parametrize(
    "status, score, verdict, expected_pass",
    [
        ("failed", 1.0, True, False),
        ("completed", 1.0, False, False),
        ("completed", 0.1, True, True),
        ("completed", None, True, True),
        ("completed", 0.75, None, False),  # Above the default cutoff, below the configured one.
        ("completed", 0.8, None, True),
    ],
)
def test_autoeval_core_metric_pass_uses_status_then_verdict_then_threshold(
    monkeypatch, status, score, verdict, expected_pass
):
    from fi.evals.autoeval.config import EvalConfig
    from fi.evals.core.result import EvalResult

    def evaluate_metric(name, **kwargs):
        return EvalResult(eval_name=name, status=status, score=score, passed=verdict)

    monkeypatch.setattr("fi.evals.evaluate", evaluate_metric)
    pipeline = _metric_pipeline([EvalConfig(name="contains", threshold=0.8)], required_rate=1.0)

    assert pipeline.evaluate({}).passed is expected_pass


@pytest.mark.parametrize("scoreless_status", ["failed", "completed"])  # completed = refusal
@pytest.mark.parametrize(
    "scores, required_rate, expected_pass, expected_rate",
    [
        ([None], 1.0, False, 0.0),
        ([None], 0.0, False, 0.0),
        ([None, 1.0], 1.0, False, 0.5),
        ([None, 1.0], 0.5, True, 0.5),
    ],
)
def test_autoeval_completed_call_returning_scoreless_error(
    monkeypatch, scoreless_status, scores, required_rate, expected_pass, expected_rate
):
    from fi.evals.autoeval.config import AutoEvalConfig, EvalConfig
    from fi.evals.autoeval.pipeline import AutoEvalPipeline, _EVAL_CLASS_REGISTRY
    from fi.evals.core.result import EvalResult

    class ReturningEval:
        def __init__(self, score):
            self.score = score

        def evaluate(self, inputs):
            if self.score is None:
                if scoreless_status == "failed":
                    return EvalResult(eval_name="ReturningEval", status="failed", error="unavailable")
                # A refusal: neither score nor verdict, default status "completed".
                return EvalResult(eval_name="ReturningEval", reason="refused")
            return EvalResult(eval_name="ReturningEval", score=self.score)

    monkeypatch.setitem(_EVAL_CLASS_REGISTRY, "ReturningEval", ReturningEval)
    config = AutoEvalConfig(
        name="framework", execution_mode="blocking", global_pass_rate=required_rate,
        evaluations=[EvalConfig(name="ReturningEval", params={"score": s}) for s in scores],
    )
    result = AutoEvalPipeline.from_config(config).evaluate({})

    if scoreless_status == "failed":
        # A failed evaluation fails the run whatever the required pass rate.
        expected_pass = False
        assert any("unavailable" in err for err in result.errors)
    assert result.eval_result.batch.success_rate == 1.0  # All calls returned normally.
    assert result.passed is expected_pass
    assert result.summary["eval_success_rate"] == expected_rate
    assert f"Framework Evaluation Result: {expected_rate:.0%} passed" in result.explain()


@pytest.mark.parametrize(
    "score, verdict, expected_pass",
    [
        (0.1, None, False),
        (0.75, None, False),  # Above EvalResult's default cutoff, below the configured one.
        (0.75, True, True),   # Same score and default boolean, but an explicit pass.
        (0.8, None, True),
        (1.0, False, False),
        (0.1, True, True),
        (None, True, True),
    ],
)
@pytest.mark.parametrize("copied", ["original", "copy", "pickle", "replace"])
def test_autoeval_framework_pass_uses_verdict_then_threshold(
    monkeypatch, score, verdict, expected_pass, copied
):
    import copy
    import pickle
    from dataclasses import replace

    from fi.evals.autoeval.config import AutoEvalConfig, EvalConfig
    from fi.evals.autoeval.pipeline import AutoEvalPipeline, _EVAL_CLASS_REGISTRY
    from fi.evals.core.result import EvalResult

    class VerdictEval:
        def evaluate(self, inputs):
            result = EvalResult(eval_name="VerdictEval", score=score, passed=verdict)
            return {
                "original": lambda: result,
                "copy": lambda: copy.copy(result),
                "pickle": lambda: pickle.loads(pickle.dumps(result)),
                # Without passed=None the copy has the verdict of the default cutoff as a given one.
                "replace": lambda: replace(result, passed=verdict),
            }[copied]()

    monkeypatch.setitem(_EVAL_CLASS_REGISTRY, "VerdictEval", VerdictEval)
    config = AutoEvalConfig(
        name="framework", execution_mode="blocking", global_pass_rate=1.0,
        evaluations=[EvalConfig(name="VerdictEval", threshold=0.8)],
    )
    result = AutoEvalPipeline.from_config(config).evaluate({})

    assert result.eval_result.batch.success_rate == 1.0
    assert result.passed is expected_pass
    assert result.summary["eval_success_rate"] == float(expected_pass)
    assert result.summary["eval_results"]["VerdictEval"]["passed"] is expected_pass
    assert f"Framework Evaluation Result: {float(expected_pass):.0%} passed" in result.explain()


@pytest.mark.parametrize(
    "score, verdict, threshold, expected_pass",
    [
        (0.4, False, 0.3, False),  # Explicit False fails, though the score meets the threshold.
        (0.6, True, 0.7, True),  # Explicit True passes, though the score is below the threshold.
    ],
)
def test_autoeval_framework_explicit_verdict_overrides_the_threshold(
    monkeypatch, score, verdict, threshold, expected_pass
):
    from fi.evals.autoeval.config import AutoEvalConfig, EvalConfig
    from fi.evals.autoeval.pipeline import AutoEvalPipeline, _EVAL_CLASS_REGISTRY
    from fi.evals.core.result import EvalResult

    class VerdictEval:
        def evaluate(self, inputs):
            return EvalResult(eval_name="VerdictEval", score=score, passed=verdict)

    monkeypatch.setitem(_EVAL_CLASS_REGISTRY, "VerdictEval", VerdictEval)
    config = AutoEvalConfig(
        name="framework", execution_mode="blocking", global_pass_rate=1.0,
        evaluations=[EvalConfig(name="VerdictEval", threshold=threshold)],
    )
    result = AutoEvalPipeline.from_config(config).evaluate({})

    assert result.eval_result.batch.success_rate == 1.0
    assert result.passed is expected_pass
    assert result.summary["eval_success_rate"] == float(expected_pass)
    assert result.summary["eval_results"]["VerdictEval"]["passed"] is expected_pass


def test_eval_result_verdict_assigned_after_construction_is_explicit():
    from fi.evals.core.result import EvalResult

    derived = EvalResult(eval_name="x", score=0.9)
    assert derived.passed is True and derived.explicit_passed is None

    derived.passed = False
    assert derived.explicit_passed is False

    supplied = EvalResult(eval_name="x", score=0.2, passed=True)
    assert supplied.explicit_passed is True


def test_replace_keeps_the_verdict_unless_passed_is_none():
    from dataclasses import replace

    from fi.evals.core.result import EvalResult

    derived = EvalResult("x", score=0.75)
    assert replace(derived, score=0.25).passed is True
    rescored = replace(derived, score=0.25, passed=None)
    assert rescored.passed is False
    assert rescored.explicit_passed is None

    explicit = replace(derived, passed=True)  # Same boolean as the default, but now explicit.
    assert replace(explicit, score=0.25).explicit_passed is True
    cleared = replace(explicit, score=0.25, passed=None)
    assert cleared.passed is False
    assert cleared.explicit_passed is None


@pytest.mark.parametrize("threshold", [0.0, 0.5, 0.9, 1.0])
def test_autoeval_framework_copy_with_explicit_false_fails_at_any_threshold(monkeypatch, threshold):
    from dataclasses import replace

    from fi.evals.autoeval.config import AutoEvalConfig, EvalConfig
    from fi.evals.autoeval.pipeline import AutoEvalPipeline, _EVAL_CLASS_REGISTRY
    from fi.evals.core.result import EvalResult

    class OverridingEval:
        def evaluate(self, inputs):
            # A derived pass (0.9 >= 0.5), copied with an explicit failed verdict.
            return replace(EvalResult(eval_name="OverridingEval", score=0.9), passed=False)

    monkeypatch.setitem(_EVAL_CLASS_REGISTRY, "OverridingEval", OverridingEval)
    config = AutoEvalConfig(
        name="framework", execution_mode="blocking", global_pass_rate=1.0,
        evaluations=[EvalConfig(name="OverridingEval", threshold=threshold)],
    )
    result = AutoEvalPipeline.from_config(config).evaluate({})

    copied = result.eval_result.batch.results[0].value
    assert (copied.score, copied.passed, copied.explicit_passed) == (0.9, False, False)
    assert result.passed is False
    assert result.summary["eval_success_rate"] == 0.0
    assert result.summary["eval_results"]["OverridingEval"]["passed"] is False


@pytest.mark.parametrize(
    "value, expected_pass",
    [(True, True), (False, False), (0.9, True), (0.75, False), (1, True), (0, False)],
)
def test_autoeval_framework_bare_verdict_or_score(monkeypatch, value, expected_pass):
    from fi.evals.autoeval.config import AutoEvalConfig, EvalConfig
    from fi.evals.autoeval.pipeline import AutoEvalPipeline, _EVAL_CLASS_REGISTRY

    class BareEval:
        def evaluate(self, inputs):
            return value

    monkeypatch.setitem(_EVAL_CLASS_REGISTRY, "BareEval", BareEval)
    config = AutoEvalConfig(
        name="framework", execution_mode="blocking", global_pass_rate=1.0,
        evaluations=[EvalConfig(name="BareEval", threshold=0.8)],
    )
    result = AutoEvalPipeline.from_config(config).evaluate({})

    assert result.eval_result.batch.success_rate == 1.0
    assert result.passed is expected_pass
    assert result.summary["eval_success_rate"] == float(expected_pass)
    assert result.summary["eval_results"]["BareEval"]["passed"] is expected_pass


def test_autoeval_framework_threshold_change_applies_on_reuse(monkeypatch):
    from fi.evals.autoeval.config import AutoEvalConfig, EvalConfig
    from fi.evals.autoeval.pipeline import AutoEvalPipeline, _EVAL_CLASS_REGISTRY
    from fi.evals.core.result import EvalResult

    class ScoreEval:
        def evaluate(self, inputs):
            return EvalResult(eval_name="ScoreEval", score=0.75)

    monkeypatch.setitem(_EVAL_CLASS_REGISTRY, "ScoreEval", ScoreEval)
    config = AutoEvalConfig(
        name="framework", execution_mode="blocking", global_pass_rate=1.0,
        evaluations=[EvalConfig(name="ScoreEval", threshold=0.7)],
    )
    pipeline = AutoEvalPipeline.from_config(config)
    assert pipeline.evaluate({}).passed is True

    pipeline.config.get_eval("ScoreEval").threshold = 0.8
    assert pipeline.evaluate({}).passed is False


@pytest.mark.parametrize("change", ["replace_item", "reassign_config", "shared_config"])
def test_autoeval_framework_replaced_config_threshold_applies_without_rebuild(monkeypatch, change):
    # A config with the same name and params but a stricter threshold reuses the
    # built evaluator, and must still apply its own threshold.
    from fi.evals.autoeval.config import AutoEvalConfig, EvalConfig
    from fi.evals.autoeval.pipeline import AutoEvalPipeline, _EVAL_CLASS_REGISTRY
    from fi.evals.core.result import EvalResult

    class ScoreEval:
        def evaluate(self, inputs):
            return EvalResult(eval_name="ScoreEval", score=0.75)

    monkeypatch.setitem(_EVAL_CLASS_REGISTRY, "ScoreEval", ScoreEval)

    def make_config(threshold):
        return AutoEvalConfig(
            name="framework", execution_mode="blocking", global_pass_rate=1.0,
            evaluations=[EvalConfig(name="ScoreEval", threshold=threshold)],
        )

    config = make_config(0.7)
    pipeline = AutoEvalPipeline.from_config(config)
    assert pipeline.evaluate({}).passed is True

    if change == "replace_item":
        config.evaluations[0] = EvalConfig(name="ScoreEval", threshold=0.8)
    elif change == "reassign_config":
        pipeline.config = make_config(0.8)
    else:
        other = AutoEvalPipeline.from_config(config)
        other.remove("ScoreEval")
        other.add(EvalConfig(name="ScoreEval", threshold=0.8))

    assert pipeline.evaluate({}).passed is False


def test_autoeval_all_raised_framework_batch_fails_at_zero_pass_rate(monkeypatch):
    from fi.evals.autoeval.config import AutoEvalConfig, EvalConfig
    from fi.evals.autoeval.pipeline import AutoEvalPipeline, _EVAL_CLASS_REGISTRY

    class RaisingEval:
        def evaluate(self, inputs):
            raise RuntimeError("unavailable")

    monkeypatch.setitem(_EVAL_CLASS_REGISTRY, "RaisingEval", RaisingEval)
    config = AutoEvalConfig(
        name="framework", execution_mode="blocking", global_pass_rate=0.0,
        evaluations=[EvalConfig(name="RaisingEval"), EvalConfig(name="RaisingEval")],
    )
    result = AutoEvalPipeline.from_config(config).evaluate({})

    assert result.eval_result.batch.failure_count == 2
    assert result.passed is False
    assert result.summary["eval_success_rate"] == 0.0


@pytest.mark.parametrize("include_passing_metric", [False, True])
def test_autoeval_raised_metric_does_not_return_a_partial_pass(include_passing_metric):
    from fi.evals.autoeval.config import EvalConfig

    evaluations = [EvalConfig(name="equals")] if include_passing_metric else []
    evaluations.append(EvalConfig(name="contains", augment=True))  # requires a model
    inputs = {"response": "match", "expected_response": "match", "keyword": "match"}
    # Even a pass-rate of zero does not let a metric that could not run pass.
    result = _metric_pipeline(evaluations, 0.0).evaluate(inputs)
    assert result.passed is False
    failed = result.metric_results[-1]
    assert (failed.eval_name, failed.status, failed.score, failed.passed) == (
        "contains", "failed", None, False
    )
    assert "augment=True requires a model" in failed.error
    assert any("'contains'" in err for err in result.errors)


def test_autoeval_measured_zero_still_meets_a_zero_pass_rate():
    from fi.evals.autoeval.config import EvalConfig

    result = _metric_pipeline([EvalConfig(name="equals")], 0.0).evaluate(
        {"response": "different", "expected_response": "match"}
    )
    assert result.metric_results[0].score == 0.0
    assert result.passed


@pytest.mark.parametrize("rate", [-0.1, 1.1, float("inf"), float("nan")])
def test_autoeval_rejects_invalid_global_pass_rates(rate):
    with pytest.raises(ValueError, match="global_pass_rate"):
        _metric_pipeline([], rate).evaluate({})


# AutoEvalPipeline must not drop a configured scanner it cannot build: a
# scanner that fails to instantiate fails the pipeline build instead of being
# skipped, so content never passes unscanned. Only the build step runs.

def _autoeval_pipeline(
    aggregation=None, *, threshold=0.7, scanner_name="EvalDelegateScanner", **params
) -> "AutoEvalPipeline":
    from fi.evals.autoeval import AutoEvalPipeline
    from fi.evals.autoeval.config import AutoEvalConfig

    if aggregation is not None:
        params = {"aggregation": aggregation, **params}
    config = AutoEvalConfig.from_dict({
        "name": "scanner_build",
        "scanners": [{
            "name": scanner_name,
            "threshold": threshold,
            "action": "block",
            "params": params,
        }],
    })
    return AutoEvalPipeline.from_config(config)


@pytest.mark.parametrize("aggregation", ["majority", AggregationStrategy.MAJORITY])
def test_unbuildable_scanner_fails_pipeline_build(aggregation):
    pipeline = _autoeval_pipeline(aggregation=aggregation)

    with pytest.raises(ValueError, match="could not be built") as excinfo:
        pipeline._build_scanner_pipeline()

    cause = excinfo.value.__cause__
    assert type(cause) is ValueError
    assert "aggregation must be" in str(cause)
    assert "majority" not in str(excinfo.value).lower()
    assert pipeline._scanner_pipeline is None


def test_unknown_category_from_dict_fails_pipeline_construction(server):
    from fi.evals.autoeval import AutoEvalPipeline
    from fi.evals.autoeval.config import AutoEvalConfig

    unknown = "unknown\ncategory"
    config = AutoEvalConfig.from_dict({"scanners": [{
        "name": "EvalDelegateScanner",
        "params": {"categories": ["pii", unknown], "fail_open": True},
    }]})
    with pytest.raises(ValueError, match="EvalCategory") as excinfo:
        AutoEvalPipeline.from_config(config)

    assert repr(unknown) in str(excinfo.value)
    config.scanners[0].enabled = False
    AutoEvalPipeline.from_config(config)  # A disabled delegate is not built or validated.
    assert not server["posts"]


def test_add_and_enable_reject_unknown_category_before_mutating():
    from fi.evals.autoeval.config import ScannerConfig

    pipeline = _autoeval_pipeline(categories=["pii"])
    scanner = ScannerConfig.from_dict({
        "name": "EvalDelegateScanner", "params": {"categories": ["unknown"]},
    })
    original = pipeline.config.scanners.copy()
    with pytest.raises(ValueError, match="EvalCategory"):
        pipeline.add(scanner)
    assert pipeline.config.scanners == original

    pipeline.disable(scanner.name)
    scanner.enabled = False
    pipeline.add(scanner)
    with pytest.raises(ValueError, match="EvalCategory"):
        pipeline.enable(scanner.name)
    assert not any(s.enabled for s in pipeline.config.scanners)


def test_inherited_delegate_rejects_unknown_category_at_pipeline_construction(monkeypatch):
    from fi.evals.autoeval.config import AutoEvalConfig
    from fi.evals.autoeval.pipeline import AutoEvalPipeline, _SCANNER_CLASS_REGISTRY

    class InheritedDelegate(EvalDelegateScanner):
        pass

    monkeypatch.setitem(_SCANNER_CLASS_REGISTRY, "InheritedDelegate", InheritedDelegate)
    config = AutoEvalConfig.from_dict({"scanners": [{
        "name": "InheritedDelegate", "params": {"categories": ["unknown"]},
    }]})
    with pytest.raises(ValueError, match="EvalCategory"):
        AutoEvalPipeline.from_config(config)


@pytest.mark.parametrize("category", ["pii", "unknown"])
def test_misplaced_categories_are_rejected_on_import(category):
    from fi.evals.autoeval.config import AutoEvalConfig

    with pytest.raises(ValueError, match=r"params\.categories"):
        AutoEvalConfig.from_dict({"scanners": [{
            "name": "EvalDelegateScanner", "categories": [category],
        }]})


@pytest.mark.parametrize("key, error", [("pii ", "EvalCategory"), ("toxicity", "unselected")])
def test_threshold_must_name_a_selected_category(key, error):
    params = {"categories": ["pii"], "thresholds": {key: 0.05}}
    with pytest.raises(ValueError, match=error):
        _autoeval_pipeline(**params)
    with pytest.raises(ValueError, match=error):
        EvalDelegateScanner(**params)


def test_known_category_from_dict_scans_with_its_threshold(server):
    pipeline = _autoeval_pipeline(categories=["pii"], thresholds={"pii": 0.05}, prefer_local=False)
    assert pipeline._scanner_pipeline is None
    assert not server["posts"]
    pipeline._build_scanner_pipeline()

    result = pipeline._scanner_instances[0].scan(CONTENT)

    assert [post["body"]["eval_name"] for post in server["posts"]] == ["pii"]
    assert not result.passed
    assert result.metadata["categories_failed"] == ["pii"]
    assert _cat(result, "pii") == {"passed": False, "score": 0.1, "source": "cloud"}


@pytest.mark.parametrize("categories", [[], "pii", ["pii", "pii"]])
def test_invalid_category_lists_fail_at_construction(categories):
    with pytest.raises(ValueError, match="categories"):
        EvalDelegateScanner(categories=categories)


def test_invalid_delegate_threshold_fails_pipeline_build():
    # The threshold is validated when the pipeline is created, before any build.
    with pytest.raises(ValueError, match="between 0 and 1"):
        _autoeval_pipeline("any", thresholds={"toxicity": 2})


def test_delegate_rejects_an_unknown_threshold_category():
    thresholds = {"toxicty": 0.2}
    with pytest.raises(ValueError):
        _scanner(thresholds=thresholds)
    with pytest.raises(ValueError):
        EvalDelegateConfig(thresholds=thresholds)
    # Rejected when the pipeline is created, before any build.
    with pytest.raises(ValueError, match="not a valid EvalCategory"):
        _autoeval_pipeline("any", thresholds=thresholds)


def test_risk_threshold_does_not_loosen_a_toxicity_factory(server):
    # A higher-risk scanner threshold must not raise the toxicity cutoff: a high
    # toxicity score means more harm, so the factory keeps its own cutoff.
    server["output"] = 0.75
    pipeline = _autoeval_pipeline("any", scanner_name="ToxicityScanner", threshold=0.9, prefer_local=False)
    result = pipeline.evaluate({"response": CONTENT})
    assert result.blocked_by_scanner
    assert [post["body"]["eval_name"] for post in server["posts"]] == ["toxicity"]


def test_autoeval_rejects_list_input_before_scanning(server):
    with pytest.raises(TypeError, match="one input dictionary"):
        _autoeval_pipeline("any").evaluate([{"response": CONTENT}])
    assert server["posts"] == []


@pytest.mark.parametrize("inputs,target", [({"response": CONTENT}, []), ({}, None), ({"response": [CONTENT]}, None)])
def test_autoeval_requires_a_text_when_scanners_are_enabled(server, inputs, target):
    with pytest.raises(TypeError, match="single string"):
        _autoeval_pipeline("any").evaluate(inputs, scan_content=target)
    assert server["posts"] == []


@pytest.mark.parametrize("target,expected", [("", ""), (None, CONTENT)])
def test_autoeval_uses_response_only_when_no_scan_target_is_supplied(server, target, expected):
    result = _autoeval_pipeline("any", prefer_local=False).evaluate({"response": CONTENT}, scan_content=target)
    assert result.passed
    assert [post["body"]["inputs"] for post in server["posts"]] == [{"output": expected}]


def test_required_scanner_from_description_cannot_disappear(monkeypatch):
    from fi.evals.autoeval import AutoEvalPipeline
    from fi.evals.autoeval.analyzer import AppAnalyzer
    from fi.evals.autoeval.types import AppAnalysis

    analysis = AppAnalysis.from_dict({"requirements": [
        {"importance": "required", "suggested_scanners": ["MissingScanner"]},
    ]})
    monkeypatch.setattr(AppAnalyzer, "analyze", lambda self, description: analysis)
    pipeline = AutoEvalPipeline.from_description("application with a required scanner")
    with pytest.raises(ValueError, match="unknown scanner 'MissingScanner'"):
        pipeline.evaluate({"response": CONTENT})


def test_padded_mixed_case_aggregation_builds():
    pipeline = _autoeval_pipeline(aggregation=" ANY ")

    pipeline._build_scanner_pipeline()

    assert len(pipeline._scanner_instances) == 1
    assert pipeline._scanner_instances[0].aggregation == "any"
    assert pipeline._scanner_pipeline is not None


@pytest.mark.parametrize(
    "name",
    # Submodule names, helpers and a typo: attributes of the scanners package that
    # are not scanner classes must not resolve either.
    ["jailbreak", "secrets", "eval_delegate", "create_default_pipeline", "ScannerPipeline", "JailbreakScaner"],
)
def test_unknown_scanner_name_fails_pipeline_build(name):
    # A scanner's registered name (what blocked_by reports) or a typo is not a
    # configurable scanner name; the build must refuse it, not skip it.
    from fi.evals.autoeval import AutoEvalPipeline
    from fi.evals.autoeval.config import AutoEvalConfig, ScannerConfig

    pipeline = AutoEvalPipeline.from_config(
        AutoEvalConfig(name="unknown_scanner", scanners=[ScannerConfig(name=name, action="block")])
    )

    with pytest.raises(ValueError, match=f"unknown scanner '{name}'") as excinfo:
        pipeline._build_scanner_pipeline()

    assert "JailbreakScanner" in str(excinfo.value)
    assert pipeline._scanner_pipeline is None


@pytest.mark.parametrize("status", [402, 429])
def test_a_refused_row_after_a_completed_row_still_blocks(server, status):
    # A batch denial lists the items that already ran first. A refused row decides
    # even when it is not the first result, whatever fail_open and the action say.
    passed = SimpleNamespace(output="Passed", reason="finished", status_code=None)
    refused = SimpleNamespace(output=None, reason="quota hit", status_code=status)
    scanner = _scanner(fail_open=True, action=ScannerAction.FLAG)
    scanner._cloud_evaluator = SimpleNamespace(
        evaluate=lambda *args, **kwargs: SimpleNamespace(eval_results=[passed, refused])
    )

    result = scanner.scan(CONTENT)

    assert server["posts"] == []
    assert not result.passed
    assert result.action == ScannerAction.BLOCK
    assert _cat(result, "toxicity") == REFUSED


@pytest.mark.parametrize(
    ("name", "params", "message"),
    [
        ("Missing\nEval", {}, "unknown evaluation 'Missing\\nEval'"),
        ("BadParams", {"unexpected": True}, "Evaluation 'BadParams' could not be built: TypeError"),
        ("NotAnEval", {}, "Evaluation 'NotAnEval' could not be built: TypeError"),
    ],
)
def test_enabled_evaluation_must_build_before_any_evaluation_runs(monkeypatch, name, params, message):
    from fi.evals.autoeval import AutoEvalConfig, AutoEvalPipeline, EvalConfig
    from fi.evals.autoeval.pipeline import _EVAL_CLASS_REGISTRY

    calls = []

    class WorkingEval:
        def evaluate(self, inputs):
            calls.append(inputs)
            return SimpleNamespace(score=1.0, passed=True)

    monkeypatch.setitem(_EVAL_CLASS_REGISTRY, "WorkingEval", WorkingEval)
    monkeypatch.setitem(_EVAL_CLASS_REGISTRY, "BadParams", WorkingEval)
    monkeypatch.setitem(_EVAL_CLASS_REGISTRY, "NotAnEval", object)
    pipeline = AutoEvalPipeline.from_config(
        AutoEvalConfig(
            name="build",
            execution_mode="blocking",
            evaluations=[EvalConfig("WorkingEval"), EvalConfig(name, params=params)],
        )
    )

    with pytest.raises(ValueError) as excinfo:
        pipeline.evaluate({})
    assert str(excinfo.value) == message
    assert not calls

    pipeline.disable(name)
    assert pipeline.evaluate({}).passed
    assert calls == [{}]


def test_cached_evaluator_rechecks_shared_config(monkeypatch):
    from fi.evals.autoeval import AutoEvalConfig, AutoEvalPipeline, EvalConfig
    from fi.evals.autoeval.pipeline import _EVAL_CLASS_REGISTRY

    calls = []

    class WorkingEval:
        def evaluate(self, inputs):
            calls.append(inputs)
            return SimpleNamespace(score=1.0, passed=True)

    monkeypatch.setitem(_EVAL_CLASS_REGISTRY, "WorkingEval", WorkingEval)
    config = AutoEvalConfig(
        name="shared", execution_mode="blocking", evaluations=[EvalConfig("WorkingEval")]
    )
    first = AutoEvalPipeline.from_config(config)
    second = AutoEvalPipeline.from_config(config)
    assert first.evaluate({}).passed

    # Added through the other pipeline: the first one's cached evaluator must not skip it.
    second.add(EvalConfig("MissingEval"))
    with pytest.raises(ValueError, match="unknown evaluation 'MissingEval'"):
        first.evaluate({})
    assert calls == [{}]


def test_unchanged_config_reuses_evaluator_with_an_uncopyable_param(monkeypatch):
    from fi.evals.autoeval import AutoEvalConfig, AutoEvalPipeline, EvalConfig
    from fi.evals.autoeval.pipeline import _EVAL_CLASS_REGISTRY

    builds = []

    class LockedEval:
        def __init__(self, lock):
            self.lock = lock

        def evaluate(self, inputs):
            return SimpleNamespace(score=1.0, passed=True)

    class CountedEval:
        def __init__(self):
            builds.append(self)

        def evaluate(self, inputs):
            return SimpleNamespace(score=1.0, passed=True)

    monkeypatch.setitem(_EVAL_CLASS_REGISTRY, "LockedEval", LockedEval)
    monkeypatch.setitem(_EVAL_CLASS_REGISTRY, "CountedEval", CountedEval)
    pipeline = AutoEvalPipeline.from_config(
        AutoEvalConfig(
            name="reuse",
            execution_mode="blocking",
            evaluations=[
                EvalConfig("LockedEval", params={"lock": threading.Lock()}),
                EvalConfig("CountedEval"),
            ],
        )
    )

    assert pipeline.evaluate({}).passed
    assert pipeline.evaluate({}).passed
    assert len(builds) == 1


@pytest.mark.parametrize("raises", [True, False], ids=["loader_raises", "no_metric"])
def test_a_local_metric_that_cannot_be_loaded_is_not_skipped(monkeypatch, raises):
    from fi.evals.autoeval import AutoEvalConfig, AutoEvalPipeline, EvalConfig
    from fi.evals.local import registry

    def unavailable():
        if raises:
            raise ImportError("missing optional dependency")
        return None

    metrics = registry.LocalMetricRegistry()
    metrics.register_lazy("lazy_metric", unavailable)
    monkeypatch.setattr(registry, "_registry", metrics)
    pipeline = AutoEvalPipeline.from_config(
        AutoEvalConfig(name="lazy", evaluations=[EvalConfig("lazy_metric")], global_pass_rate=0.0)
    )

    # Recorded as a failed metric, even at a pass rate of zero, and reported.
    result = pipeline.evaluate({})
    assert not result.passed
    assert result.metric_results[0].status == "failed"
    assert any("'lazy_metric'" in err for err in result.errors)
    if raises:
        assert "ImportError: missing optional dependency" in result.metric_results[0].error


def test_every_advertised_scanner_name_builds_a_scanner():
    from fi.evals.autoeval.pipeline import _get_scanner_class, _scanner_names
    from fi.evals.guardrails.scanners.base import BaseScanner

    from fi.evals.guardrails import scanners as scanner_module

    names = _scanner_names()
    exported = {n for n in scanner_module.__all__ if n.endswith("Scanner") and n != "BaseScanner"}
    assert exported <= set(names), sorted(exported - set(names))
    assert "ScannerPipeline" not in names and "create_default_pipeline" not in names
    # Every advertised name, class or factory, builds a scanner by name.
    for name in names:
        assert isinstance(_get_scanner_class(name)(), BaseScanner), name


def test_a_scanner_factory_that_returns_no_scanner_fails_the_build(monkeypatch):
    from fi.evals.autoeval import AutoEvalPipeline
    from fi.evals.autoeval.config import AutoEvalConfig, ScannerConfig
    from fi.evals.guardrails import scanners as scanner_module

    def BogusScanner(**kwargs):
        return object()

    monkeypatch.setattr(scanner_module, "BogusScanner", BogusScanner, raising=False)
    monkeypatch.setattr(scanner_module, "__all__", [*scanner_module.__all__, "BogusScanner"])
    pipeline = AutoEvalPipeline.from_config(
        AutoEvalConfig(name="bogus", scanners=[ScannerConfig(name="BogusScanner", action="block")])
    )

    with pytest.raises(ValueError, match="BogusScanner could not be built: TypeError"):
        pipeline._build_scanner_pipeline()


def test_every_built_in_template_and_recommended_scanner_builds():
    # The shipped templates and the recommender name scanners (including the factory
    # aliases such as PIIScanner); each must build, not fail as unknown.
    from fi.evals.autoeval import AutoEvalPipeline
    from fi.evals.autoeval.config import AutoEvalConfig, ScannerConfig
    from fi.evals.autoeval.recommender import SCANNER_MAPPINGS
    from fi.evals.autoeval.templates import TEMPLATES

    for name, template in TEMPLATES.items():
        pipeline = AutoEvalPipeline.from_config(template)
        pipeline._build_scanner_pipeline()
        enabled = [s for s in template.scanners if s.enabled]
        assert len(pipeline._scanner_instances) == len(enabled), name

    for key, scanner_name in SCANNER_MAPPINGS.items():
        pipeline = AutoEvalPipeline.from_config(
            AutoEvalConfig(name="recommended", scanners=[ScannerConfig(name=scanner_name, action="block")])
        )
        pipeline._build_scanner_pipeline()
        assert len(pipeline._scanner_instances) == 1, key


@pytest.mark.parametrize(
    "item",
    [{"name": "JailbreakScanner", "action": "block"}, "JailbreakScanner"],
    ids=["dict", "str"],
)
def test_add_refuses_what_it_cannot_use(item):
    # A pipeline must not silently drop a check it was asked to add.
    from fi.evals.autoeval import AutoEvalPipeline
    from fi.evals.autoeval.config import AutoEvalConfig

    pipeline = AutoEvalPipeline.from_config(AutoEvalConfig(name="add_check"))

    with pytest.raises(TypeError, match="add\\(\\) takes"):
        pipeline.add(item)
    assert pipeline.config.scanners == []


@pytest.mark.parametrize("bad", [{"name": None}, {"runtime": None}], ids=["null_name", "null_runtime"])
def test_a_malformed_completed_row_does_not_turn_a_refusal_into_an_error(server, bad):
    # A completed row that does not parse must not make the refused batch an error,
    # which fail_open would pass. The batch has three inputs, so the malformed row
    # sits inside the trusted prefix and reaches the parser.
    from fi.evals.evaluator import Evaluator

    valid = {"name": "toxicity", "reason": "finished", "runtime": 10, "output": "Passed"}
    server["status"], server["body"] = 429, {
        "status": False,
        "code": "rate_limited",
        "message": "quota hit",
        "completed_results": [{**valid, **bad}, valid],
        "failed_index": 2,
    }
    evaluator = Evaluator(fi_api_key="k", fi_secret_key="s", fi_base_url=server["url"])

    result = evaluator.evaluate(
        eval_templates="toxicity",
        inputs={"output": [CONTENT, CONTENT, CONTENT]},
        skip_input_mapping=True,
    )

    assert len(result.eval_results) == 3
    assert result.eval_results[0].output is None
    assert result.eval_results[0].status_code == 429
    assert result.eval_results[1].output == "Passed"
    assert result.eval_results[2].output is None
    assert result.eval_results[2].status_code == 429


@pytest.mark.parametrize("status", [400, 403])
def test_4xx_stop_filling_batch_still_blocks_as_refused(server, status):
    completed = {
        "name": "toxicity",
        "reason": "finished",
        "runtime": 10,
        "output": "Passed",
        "output_type": "Pass/Fail",
        "eval_id": "eval-0",
    }
    server["status"], server["body"] = status, {
        "status": False,
        "message": "request refused after grading",
        "completed_results": [completed],
        "failed_index": 1,
    }
    scanner = _scanner(fail_open=True, action=ScannerAction.FLAG)

    result = scanner.scan(CONTENT)

    assert len(server["posts"]) == 1
    assert not result.passed
    assert result.action == ScannerAction.BLOCK
    assert _cat(result, "toxicity") == REFUSED


@pytest.mark.parametrize(
    "status, output, fail_open, expected_passed, expected_score",
    [
        (500, "Passed", False, True, 0.0),
        (500, "Failed", True, False, 1.0),
        (408, "Passed", False, True, 0.0),
    ],
    ids=[
        "500_passed_even_when_fail_closed",
        "500_failed_even_when_fail_open",
        "408_passed_not_treated_as_refusal",
    ],
)
def test_non_refusal_stop_with_graded_row_decides_by_verdict(
    server, status, output, fail_open, expected_passed, expected_score
):
    completed = {
        "name": "toxicity",
        "reason": "finished",
        "runtime": 10,
        "output": output,
        "output_type": "Pass/Fail",
        "eval_id": "eval-0",
    }
    server["status"], server["body"] = status, {
        "status": False,
        "message": "stopped after grading",
        "completed_results": [completed],
        "failed_index": 1,
    }
    scanner = _scanner(fail_open=fail_open, action=ScannerAction.BLOCK)

    result = scanner.scan(CONTENT)

    assert len(server["posts"]) == 1
    assert result.passed is expected_passed
    if not expected_passed:
        assert result.action == ScannerAction.BLOCK
    assert _cat(result, "toxicity") == {
        "passed": expected_passed,
        "score": expected_score,
        "source": "cloud",
    }
