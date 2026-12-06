"""TH-10041: a batch refused partway must keep its finished results and not be resent.

The backend (future-agi/future-agi#3798) answers a batch that hits a usage limit
partway with 429 (rate limit) or 402 (usage limit) and a body carrying
``completed_results`` (items that already ran and may be charged) and
``failed_index`` (the first item that did not run). These tests drive the real
``Evaluator.evaluate`` through ``requests`` against a local fake server.

The same server, and a scripted session for ``HttpClient.request``, also check
that an eval POST is never sent twice once it may have reached the server: the
server finishes (and bills) an eval even when the client stops waiting. Only a
connect failure on the first hop, with no response received, is sent again.

With ``is_async`` omitted, a batch of more than one row is sent once with
``is_async=True`` and each row is then polled with GET until it finishes or one
batch deadline passes; the fake server scripts those GETs per eval_id and the
evaluator's clock and sleep are replaced so no test waits in real time.
"""

from __future__ import annotations

import json
import socket
import threading
from concurrent.futures import TimeoutError as FutureTimeout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
from urllib3.exceptions import ConnectTimeoutError, MaxRetryError, NewConnectionError

from fi.api.auth import HttpClient, ResponseHandler
from fi.api.types import HttpMethod, RequestConfig
from fi.evals.core.engines import _extract_result
from fi.evals.evaluator import EvalResponseHandler, Evaluator
from fi.evals.types import BatchRunResult, EvalResult
from fi.utils.errors import DatasetNotFoundError, EvaluationBatchDenied

EVAL_NAME = "synthetic_eval"
EVAL_ROUTE = "/sdk/api/v1/new-eval/"


def _completed(index: int) -> dict:
    return {
        "name": EVAL_NAME,
        "reason": f"finished item {index}",
        "runtime": 10 + index,
        "output": "Passed",
        "output_type": "Pass/Fail",
        "eval_id": f"eval-{index}",
    }


def _denial(status: int, completed: int) -> tuple[int, dict]:
    code = "rate_limited" if status == 429 else "FREE_TIER_LIMIT"
    message = (
        "Evaluation rate limit reached."
        if status == 429
        else "Free tier limit reached."
    )
    message += " Retry only items at or after failed_index."
    return status, {
        "status": False,
        "type": "rate_limit_error" if status == 429 else "billing_error",
        "code": code,
        "detail": message,
        "message": message,
        "error": message,
        "result": message,
        "completed_results": [_completed(i) for i in range(completed)],
        "failed_index": completed,
    }


class _FakeBackend:
    """Serves a scripted reply per POST to the eval route; repeats the last one.

    A GET to the eval route reads ``eval_id`` from the query and plays that id's
    scripted replies in turn (repeating the last); an unknown id gets the 400
    the backend sends.
    """

    def __init__(self, replies: list[tuple], polls: dict[str, list[tuple | None]] | None = None) -> None:
        self.replies = replies
        self.polls = polls or {}
        self.posts: list[dict] = []
        self.gets: list[str] = []
        backend = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                if self.path != EVAL_ROUTE:
                    self._send(404, {"status": False, "message": "not found"})
                    return
                backend.posts.append(body)
                index = min(len(backend.posts), len(backend.replies)) - 1
                self._send(*backend.replies[index])

            def do_GET(self):
                # The client may send a body even on a GET; read it all.
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                url = urlsplit(self.path)
                if url.path != EVAL_ROUTE:
                    backend.gets.append(url.path)
                    self._send(404, {"status": False, "message": "not found"})
                    return
                eval_id = parse_qs(url.query).get("eval_id", [""])[0]
                backend.gets.append(eval_id)
                script = backend.polls.get(eval_id)
                if not script:
                    self._send(400, {"status": False, "result": "Evaluation not found."})
                    return
                seen = backend.gets.count(eval_id)
                reply = script[min(seen, len(script)) - 1]
                if reply is None:  # drop the connection before sending a response
                    self.close_connection = True
                    return
                self._send(*reply)

            def _send(self, status: int, payload: dict | bytes, headers: dict | None = None) -> None:
                data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                for name, value in (headers or {}).items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):  # keep test output quiet
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.server.shutdown()
        self.server.server_close()


API_KEY = "synthetic-api-key"


class _FakeClock:
    """Monotonic clock that moves only when the evaluator sleeps."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _evaluate(backend: _FakeBackend, inputs: list[str] | dict, clock: _FakeClock | None = None, **options):
    evaluator = Evaluator(
        fi_api_key=API_KEY,
        fi_secret_key="synthetic-secret-key",
        fi_base_url=backend.url,
        timeout=10,
    )
    # A polled batch never waits in real time.
    clock = clock or _FakeClock()
    evaluator._clock = clock.monotonic
    evaluator._sleep = clock.sleep
    options.setdefault("skip_input_mapping", True)
    return evaluator.evaluate(
        eval_templates=EVAL_NAME,
        inputs=inputs if isinstance(inputs, dict) else {"text": inputs},
        **options,
    )


@pytest.mark.parametrize("status", [429, 402])
def test_partial_batch_denial_keeps_finished_results_and_is_not_resent(status):
    # First reply: 2 of 3 items ran. Any resend is refused at item 0 (as in the ticket).
    replies = [_denial(status, completed=2), _denial(status, completed=0)]
    with _FakeBackend(replies) as backend:
        result = _evaluate(backend, ["a", "b", "c"])

    assert len(backend.posts) == 1, "a partially-executed batch must not be resent"
    assert len(result.eval_results) == 3

    finished = result.eval_results[:2]
    assert [r.output for r in finished] == ["Passed", "Passed"]
    assert [r.reason for r in finished] == ["finished item 0", "finished item 1"]
    assert [r.eval_id for r in finished] == ["eval-0", "eval-1"]
    assert [r.runtime for r in finished] == [10, 11]

    refused = result.eval_results[2]
    assert refused.name == EVAL_NAME
    assert refused.output is None
    assert "Retry only items at or after failed_index" in refused.reason


@pytest.mark.parametrize("malformed", [{"runtime": "not an integer"}, None])
def test_blocking_batch_denial_keeps_invalid_and_refused_slots(malformed):
    status, body = _denial(402, completed=2)
    body["completed_results"][0] = malformed
    body["completed_results"][1]["output"] = None  # valid completed verdict without a score
    with _FakeBackend([(status, body)]) as backend:
        batch = _evaluate(backend, ["a", "b", "c"], is_async=False)

    invalid, completed, refused = batch.eval_results
    assert [post["is_async"] for post in backend.posts] == [False]
    for row, marker in [(invalid, "invalid"), (refused, "request_error")]:
        result = _extract_result(EVAL_NAME, BatchRunResult(eval_results=[row]), 1.0)
        assert result.status == "failed" and result.score is None
        assert result.reason == result.error == row.reason == body["message"]
        assert row.poll_failure == marker and row.status_code == status
    result = _extract_result(EVAL_NAME, BatchRunResult(eval_results=[completed]), 1.0)
    assert result.status == "completed" and result.error is None and result.score is None
    assert completed.poll_failure is None and completed.eval_id == "eval-1"


def test_batch_denied_at_first_item_marks_every_item_refused_without_resending():
    with _FakeBackend([_denial(429, completed=0)]) as backend:
        result = _evaluate(backend, ["a", "b", "c"])

    assert len(backend.posts) == 1
    assert len(result.eval_results) == 3
    assert all(r.output is None for r in result.eval_results)
    assert all("rate limit" in r.reason for r in result.eval_results)


def test_unparseable_blocking_reply_reaches_the_engine():
    with _FakeBackend([(200, b"{")]) as backend:
        batch = _evaluate(backend, ["a"])

    result = _extract_result(EVAL_NAME, batch, 1.0)
    assert result.status == "failed" and result.score is None
    assert result.error and result.error == result.reason == batch.eval_results[0].reason
    assert batch.eval_results[0].poll_failure == "invalid"


def test_server_error_is_not_resent():
    # The server may have finished (and billed) the eval before answering 5xx,
    # so an answered eval POST is never sent again.
    with _FakeBackend([(500, {"status": False, "message": "boom"})]) as backend:
        result = _evaluate(backend, ["a"])

    assert len(backend.posts) == 1
    assert len(result.eval_results) == 1
    assert result.eval_results[0].output is None


@pytest.mark.parametrize("status, reason", [
    (402, "quota exhausted"), (429, "slow down"), (403, "Invalid FI Client Authentication"),
])
def test_blocking_refusal_is_sent_once_and_reaches_the_engine(status, reason):
    with _FakeBackend([(status, {"status": False, "message": reason})]) as backend:
        batch = _evaluate(backend, ["a"])

    assert [post["is_async"] for post in backend.posts] == [False]
    row, = batch.eval_results
    assert row.output is None and row.status_code == status
    result = _extract_result(EVAL_NAME, batch, 1.0)
    assert result.status == "failed" and result.score is None
    assert result.error == result.reason == row.reason
    assert reason in result.error
    assert row.poll_failure == "request_error"


@pytest.mark.parametrize("failed_index, refused", [(-1_000_000_000, 2), (1_000_000_000, 1)])
def test_an_out_of_range_failed_index_refuses_at_most_the_batch(failed_index, refused):
    # The server's index is clamped to the batch, so it cannot ask for more rows.
    status, body = _denial(429, 0)
    body["failed_index"] = failed_index
    with _FakeBackend([(status, body)]) as backend:
        result = _evaluate(backend, ["a", "b"])

    assert len(backend.posts) == 1
    # Clamped to the batch: a negative index refuses every item, a huge one refuses one.
    assert len(result.eval_results) == refused
    assert all(r.output is None and r.status_code == 429 for r in result.eval_results)


def _closed_port() -> int:
    """A loopback port with nothing listening on it."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def test_connect_failure_after_a_redirect_is_not_resent():
    # The first hop reached the server (it answered 307); the redirect target
    # refuses the connection. The eval may already be running, so no resend.
    target = f"http://127.0.0.1:{_closed_port()}{EVAL_ROUTE}"
    reply = (307, {"status": False, "message": "moved"}, {"Location": target})
    with _FakeBackend([reply]) as backend:
        result = _evaluate(backend, ["a"])

    assert len(backend.posts) == 1
    assert len(result.eval_results) == 1
    assert result.eval_results[0].output is None


# is_async omitted: only batches of more than one row are submitted async and polled.


def _accepted(*eval_ids: str) -> tuple[int, dict]:
    """The async POST answer: one eval_id per row, in input order."""
    return 200, {
        "status": True,
        "result": [
            {
                "evaluations": [
                    {"name": EVAL_NAME, "output_type": "Pass/Fail", "eval_id": eval_id}
                    for eval_id in eval_ids
                ]
            }
        ],
    }


def _ran(count: int) -> tuple[int, dict]:
    """The blocking POST answer for ``count`` rows."""
    return 200, {"status": True, "result": [{"evaluations": [_completed(i) for i in range(count)]}]}


def _running() -> tuple[int, dict]:
    return 200, {
        "status": True,
        "result": {"eval_status": "processing", "result": "Evaluation is being processed."},
    }


def _row(eval_id: str, status: str, value, **extra) -> tuple[int, dict]:
    record = {
        "eval_id": eval_id,
        "name": EVAL_NAME,
        "input_data": {"text": "x"},
        "reason": f"checked {eval_id}",
        "runtime": 7,
        "model": "turing_flash",
        "output_type": "Pass/Fail",
        "value": value,
        "error_localizer_enabled": False,
        **extra,
    }
    return 200, {"status": True, "result": {"eval_status": status, "result": record}}


def test_batch_with_is_async_omitted_is_sent_once_as_async_and_polled_in_input_order():
    # row-1 finishes first and row-2 last: results still follow the input order.
    polls = {
        "row-0": [_running(), _row("row-0", "completed", "Passed")],
        "row-1": [_row("row-1", "completed", "Failed")],
        "row-2": [_running(), _running(), _row("row-2", "completed", "Passed")],
    }
    clock = _FakeClock()
    with _FakeBackend([_accepted("row-0", "row-1", "row-2")], polls) as backend:
        result = _evaluate(backend, ["a", "b", "c"], clock)

    assert len(backend.posts) == 1
    assert backend.posts[0]["is_async"] is True
    assert backend.posts[0]["inputs"] == {"text": ["a", "b", "c"]}
    # A finished row is not read again.
    assert backend.gets == ["row-0", "row-1", "row-2", "row-0", "row-2", "row-2"]
    assert clock.sleeps == [2.0, 4.0, 8.0]
    assert [r.eval_id for r in result.eval_results] == ["row-0", "row-1", "row-2"]
    assert [r.output for r in result.eval_results] == ["Passed", "Failed", "Passed"]
    assert [r.reason for r in result.eval_results] == [
        "checked row-0", "checked row-1", "checked row-2"
    ]
    assert all(r.status_code is None and r.runtime == 7 for r in result.eval_results)


def test_rows_unfinished_at_the_deadline_name_their_eval_id_and_are_not_resent(monkeypatch):
    sent: list[RequestConfig] = []
    send = HttpClient.request

    def recording_send(self, config, response_handler=None):
        sent.append(config)
        return send(self, config, response_handler=response_handler)

    monkeypatch.setattr(HttpClient, "request", recording_send)
    polls = {
        "row-0": [_row("row-0", "completed", None)],  # finished without a score
        "row-1": [_running()],  # never finishes
    }
    clock = _FakeClock()
    with _FakeBackend([_accepted("row-0", "row-1")], polls) as backend:
        result = _evaluate(backend, ["a", "b"], clock)

    assert len(backend.posts) == 1
    # One deadline for the whole batch; the backoff stops growing at 10 s.
    assert clock.now <= 600
    assert clock.sleeps[:5] == [2.0, 4.0, 8.0, 10.0, 10.0]
    assert max(clock.sleeps) == 10.0
    # Each GET is sent once (the poll loop is the retry) and waits no longer
    # than the request timeout (10 s here) or the time left: 6 s on the last one.
    polled = [config for config in sent if config.method is HttpMethod.GET]
    assert len(polled) == len(backend.gets)
    assert all(config.retry_attempts == 1 for config in polled)
    for config in polled:
        connect, read = config.timeout
        assert min(connect, read) >= 1 and connect + read <= 10
    assert polled[0].timeout == (5, 5)
    assert polled[-1].timeout == (3, 3)
    assert backend.gets.count("row-0") == 1
    assert backend.gets.count("row-1") > 1

    finished, unfinished = result.eval_results
    assert finished.output is None and finished.poll_failure is None
    assert unfinished.output is None
    assert unfinished.eval_id == "row-1"
    assert "row-1" in unfinished.reason
    assert "processing" in unfinished.reason
    assert unfinished.status_code is None
    assert unfinished.poll_failure == "unfinished"


def test_no_get_starts_with_less_than_two_seconds_left(monkeypatch):
    monkeypatch.setattr("fi.evals.evaluator._ASYNC_POLL_DEADLINE", 3.5)
    with _FakeBackend([_accepted("row-0", "row-1")]) as backend:
        result = _evaluate(backend, ["a", "b"])

    assert not backend.gets  # the initial sleep left only 1.5 s for both phases
    assert [row.eval_id for row in result.eval_results] == ["row-0", "row-1"]
    assert all(row.output is None and "did not finish" in row.reason for row in result.eval_results)


@pytest.mark.parametrize(
    "denial, status_code, record_output",
    [({"code": "RATE_LIMITED"}, 429, {"output": "Passed"}),
     ({"code": "FREE_TIER_LIMIT"}, 402, {"value": "Passed"}), (None, None, {})],
)
def test_a_failed_row_keeps_the_failure_shape(denial, status_code, record_output):
    extra = {"value": None, "error_message": "Evaluation rate limit reached.", **record_output}
    if denial is not None:
        extra["denial"] = denial
    polls = {
        "row-0": [_row("row-0", "failed", **extra)],
        "row-1": [_row("row-1", "completed", "Passed")],
    }
    with _FakeBackend([_accepted("row-0", "row-1")], polls) as backend:
        result = _evaluate(backend, ["a", "b"])

    assert len(backend.posts) == 1
    failed, passed = result.eval_results
    assert failed.name == EVAL_NAME
    assert failed.output is None
    assert failed.reason == "Evaluation rate limit reached."
    assert failed.eval_id == "row-0"
    assert failed.status_code == status_code
    assert failed.poll_failure == "failed"
    assert passed.output == "Passed"


@pytest.mark.parametrize("inner, fields, reason, code", [
    (None, {"error_message": "Too many evaluations", "denial": {"code": "rate_limited"}},
     "Too many evaluations", 429),
    ("No verdict", {"reason": "Quota exhausted", "denial": {"code": "FREE_TIER_LIMIT"}},
     "Quota exhausted", 402),
    ("Worker stopped", {}, "Worker stopped", None),
])
def test_failed_row_without_a_record_is_final(inner, fields, reason, code):
    payload = {"eval_status": "failed", "result": inner, **fields}
    polls = {
        "row-0": [(200, {"status": True, "result": payload})],
        "row-1": [_row("row-1", "completed", "Passed")],
    }
    with _FakeBackend([_accepted("row-0", "row-1")], polls) as backend:
        result = _evaluate(backend, ["a", "b"])

    assert backend.gets == ["row-0", "row-1"]
    failed, passed = result.eval_results
    assert (failed.eval_id, failed.output, failed.reason, failed.status_code) == ("row-0", None, reason, code)
    assert passed.output == "Passed"


@pytest.mark.parametrize("reply", [
    _row("row-0", "mystery", "Passed"),
    (200, {"status": False, "result": {"eval_status": "completed", "result": {"output": "Passed"}}}),
    (200, {"status": True, "result": {"eval_status": "completed", "result": "not a record"}}),
], ids=["unknown-status", "status-false", "completed-without-record"])
def test_invalid_poll_result_is_final(reply):
    polls = {
        "row-0": [reply],
        "row-1": [_row("row-1", "completed", "Passed")],
    }
    with _FakeBackend([_accepted("row-0", "row-1")], polls) as backend:
        result = _evaluate(backend, ["a", "b"])

    assert backend.gets == ["row-0", "row-1"]
    invalid, completed = result.eval_results
    assert invalid.eval_id == "row-0" and invalid.output is None
    assert "EVALUATION_RESULT_INVALID" in invalid.reason and "row-0" in invalid.reason
    assert invalid.poll_failure == "invalid"
    assert (completed.eval_id, completed.output) == ("row-1", "Passed")


@pytest.mark.parametrize(
    "first", [(404, {}), (408, {}), (429, {}), (503, {}), None, (200, b"{")],
    ids=["lag", "timeout", "throttled", "unavailable", "dropped", "unreadable"],
)
def test_transient_get_failure_then_completion(first):
    polls = {
        "row-0": [first, _row("row-0", "completed", "Passed")],
        "row-1": [_row("row-1", "completed", "Passed")],
    }
    with _FakeBackend([_accepted("row-0", "row-1")], polls) as backend:
        result = _evaluate(backend, ["a", "b"])

    assert len(backend.posts) == 1
    assert backend.gets == ["row-0", "row-1", "row-0"]
    assert [(row.eval_id, row.output) for row in result.eval_results] == [("row-0", "Passed"), ("row-1", "Passed")]


@pytest.mark.parametrize("code", [400, 401, 403])
def test_a_row_whose_result_cannot_be_read_names_its_eval_id(code):
    polls = {"row-0": [_row("row-0", "completed", "Passed")], "row-1": [(code, {})]}
    with _FakeBackend([_accepted("row-0", "row-1")], polls) as backend:
        result = _evaluate(backend, ["a", "b"])

    assert len(backend.posts) == 1
    assert backend.gets.count("row-1") == 1
    unread = result.eval_results[1]
    assert unread.output is None
    assert unread.eval_id == "row-1"
    assert "row-1" in unread.reason and f"HTTP {code}" in unread.reason
    assert unread.poll_failure == "request_error"


@pytest.mark.parametrize("ids", [[], ["row-0"], ["row-0", "row-1", "extra"]])
def test_acknowledgement_count_does_not_change_batch_size(ids):
    polls = {i: [_row(i, "completed", "Passed")] for i in ids[:2]}
    with _FakeBackend([_accepted(*ids)], polls) as backend:
        result = _evaluate(backend, ["a", "b"])

    assert len(backend.posts) == 1 and backend.gets == ids[:2]
    assert len(result.eval_results) == 2
    for i, row in enumerate(result.eval_results):
        if i < len(ids):
            assert (row.eval_id, row.output) == (ids[i], "Passed")
        else:
            assert row.eval_id is None and row.output is None
            assert "EVALUATION_RESULT_INVALID" in row.reason


def test_missing_acknowledgement_slot_does_not_shift_later_ids():
    status, body = _accepted("row-1")
    body["result"][0]["evaluations"].insert(0, None)
    polls = {"row-1": [_row("row-1", "completed", "Passed")]}
    with _FakeBackend([(status, body)], polls) as backend:
        result = _evaluate(backend, ["a", "b"])

    invalid, completed = result.eval_results
    assert invalid.output is None and "EVALUATION_RESULT_INVALID" in invalid.reason
    assert (completed.eval_id, completed.output) == ("row-1", "Passed")
    assert backend.gets == ["row-1"]


@pytest.mark.parametrize("inputs", [
    {"text": ["a"]}, {"text": "string"}, {"text": {"a": 1, "b": 2}},
    {"text": None}, {"text": []}, {"text": "scalar", "other": ["a", "b"]},
])
def test_single_row_with_is_async_omitted_stays_one_blocking_request(inputs):
    with _FakeBackend([_ran(1)]) as backend:
        result = _evaluate(backend, inputs)

    assert len(backend.posts) == 1
    assert backend.posts[0]["is_async"] is False
    assert backend.gets == []
    assert [r.output for r in result.eval_results] == ["Passed"]
    assert result.eval_results[0].poll_failure is None


def test_explicit_is_async_true_returns_only_the_acknowledgement():
    with _FakeBackend([_accepted("row-0", "row-1")]) as backend:
        result = _evaluate(backend, ["a", "b"], is_async=True)

    assert len(backend.posts) == 1
    assert backend.posts[0]["is_async"] is True
    assert backend.gets == []
    assert [r.eval_id for r in result.eval_results] == ["row-0", "row-1"]
    assert all(r.output is None for r in result.eval_results)


def test_explicit_is_async_false_blocks_on_a_batch():
    with _FakeBackend([_ran(2)]) as backend:
        result = _evaluate(backend, ["a", "b"], is_async=False)

    assert len(backend.posts) == 1
    assert backend.posts[0]["is_async"] is False
    assert backend.gets == []
    assert [r.eval_id for r in result.eval_results] == ["eval-0", "eval-1"]


def test_single_agent_row_with_cached_metadata_stays_one_blocking_request(monkeypatch):
    from fi.evals.core import cloud_registry

    with _FakeBackend([_ran(1)]) as backend:
        monkeypatch.setitem(
            cloud_registry._CACHE,
            cloud_registry._cache_key(backend.url, API_KEY),
            {EVAL_NAME: {
                "name": EVAL_NAME,
                "config": {"eval_type_id": "AgentEvaluator", "required_keys": ["text"]},
            }},
        )
        result = _evaluate(backend, ["a"], skip_input_mapping=False)

    assert len(backend.posts) == 1
    assert backend.posts[0]["is_async"] is False
    assert backend.gets == []
    assert [r.output for r in result.eval_results] == ["Passed"]


def test_unsupported_local_metric_reaches_the_engine():
    from fi.evals.local import LocalEvaluator, LocalMetricRegistry

    evaluator = LocalEvaluator(registry=LocalMetricRegistry())
    batch = evaluator.evaluate(EVAL_NAME, [{"text": "a"}]).results
    result = _extract_result(EVAL_NAME, batch, 1.0)
    assert result.status == "failed" and result.score is None
    assert result.error == result.reason == f"Metric '{EVAL_NAME}' cannot run locally"
    assert batch.eval_results[0].poll_failure == "request_error"


def _assert_no_verdict(batch, marker, reason):
    row, = batch.eval_results
    assert row.poll_failure == marker
    result = _extract_result(row.name, batch, 1.0)
    assert result.status == "failed" and result.score is None
    assert result.error == result.reason == row.reason == reason


@pytest.mark.parametrize("exception, marker", [
    (ValueError("metric stopped"), "request_error"), (TimeoutError("metric stopped"), "unfinished"),
])
def test_raised_local_metric_has_no_verdict(exception, marker):
    from fi.evals.local import LocalEvaluator, LocalMetricRegistry

    registry = Mock(spec=LocalMetricRegistry)
    registry.is_registered.return_value = True
    registry.create.return_value.evaluate.side_effect = exception
    batch = LocalEvaluator(registry=registry).evaluate("contains", [{"response": "a"}]).results
    _assert_no_verdict(batch, marker, "Error: metric stopped")


def test_missing_local_llm_has_no_verdict():
    from fi.evals.local import HybridEvaluator

    batch = HybridEvaluator()._evaluate_with_local_llm([
        {"metric_name": "groundedness", "inputs": [{"response": "a"}]},
    ]).results
    _assert_no_verdict(batch, "request_error", "No local LLM configured")


@pytest.mark.parametrize("reply, marker, reason", [
    ({"error": True, "reason": "judge unavailable"}, "request_error", "judge unavailable"),
    (RuntimeError("judge stopped"), "request_error", "Local LLM error: judge stopped"),
    (TimeoutError("judge stopped"), "unfinished", "Local LLM error: judge stopped"),
], ids=["judge-error", "judge-raised", "judge-timed-out"])
def test_local_judge_error_keeps_zero_output_but_not_a_score(reply, marker, reason):
    from fi.evals.local import HybridEvaluator

    llm = Mock()
    llm.is_available.return_value = True
    llm.judge.side_effect = [reply]
    batch = HybridEvaluator(local_llm=llm).evaluate("groundedness", [{"response": "a"}]).results
    output = batch.eval_results[0].output
    assert isinstance(output, float) and output == 0.0
    _assert_no_verdict(batch, marker, reason)


def test_local_judge_parse_error_is_not_a_passing_score():
    from fi.evals.local import HybridEvaluator

    llm = Mock()
    llm.is_available.return_value = True
    llm.judge.return_value = {"parse_error": True, "score": 0.8, "reason": "not JSON"}
    batch = HybridEvaluator(local_llm=llm).evaluate("groundedness", [{"response": "a"}]).results
    _assert_no_verdict(batch, "invalid", "not JSON")


@pytest.mark.parametrize("offline, reason", [
    (True, "Offline mode - cloud execution disabled"), (False, "No cloud evaluator configured"),
])
def test_unavailable_hybrid_cloud_has_no_verdict(offline, reason):
    from fi.evals.local import HybridEvaluator

    batch = HybridEvaluator(offline_mode=offline).evaluate_batch([
        {"metric_name": EVAL_NAME, "inputs": [{"response": "a"}]},
    ]).results
    _assert_no_verdict(batch, "request_error", reason)


def test_failed_hybrid_cloud_status_keeps_the_cloud_error(monkeypatch):
    from fi.evals.core.result import EvalResult as EngineResult
    from fi.evals.local import HybridEvaluator

    failed = EngineResult(eval_name=EVAL_NAME, status="failed", error="worker stopped")
    monkeypatch.setattr("fi.evals.evaluate", Mock(return_value=failed))
    batch = HybridEvaluator(cloud_evaluator=object()).evaluate(EVAL_NAME, [{"response": "a"}]).results
    _assert_no_verdict(batch, "request_error", "worker stopped")


@pytest.mark.parametrize("exception, marker", [
    (RuntimeError("cloud stopped"), "request_error"), (TimeoutError("cloud stopped"), "unfinished"),
])
def test_raised_hybrid_cloud_has_no_verdict(monkeypatch, exception, marker):
    from fi.evals.local import HybridEvaluator

    monkeypatch.setattr("fi.evals.evaluate", Mock(side_effect=exception))
    batch = HybridEvaluator(cloud_evaluator=object()).evaluate(EVAL_NAME, [{"response": "a"}]).results
    _assert_no_verdict(batch, marker, "Cloud evaluation error: cloud stopped")


def test_failed_execution_handle_keeps_the_execution_error(monkeypatch):
    evaluator = Evaluator(
        fi_api_key=API_KEY, fi_secret_key="synthetic-secret-key", fi_base_url="http://127.0.0.1:9",
    )
    _, body = _row("row-0", "failed", "Passed", reason=None, error_message="worker stopped")
    response = Mock()
    response.json.return_value = body
    monkeypatch.setattr(evaluator, "request", Mock(return_value=response))
    handle = evaluator.get_execution("row-0")
    assert handle.status == "failed"
    _assert_no_verdict(BatchRunResult(eval_results=[handle.result]), "failed", "worker stopped")


# Engine result extraction: failures versus completed rows without a score.


@pytest.mark.parametrize("failure, reason", [
    ("unfinished", "Evaluation row-0 did not finish within 600s (last status: processing)."),
    ("failed", "Worker stopped"),
    ("invalid", "EVALUATION_RESULT_INVALID: invalid result for evaluation row-0."),
    ("request_error", "Could not read the result of evaluation row-0: HTTP 403."),
])
def test_extract_result_preserves_poll_failure(failure, reason):
    row = EvalResult(name=EVAL_NAME, output=None, eval_id="row-0", reason=reason, poll_failure=failure)
    result = _extract_result(EVAL_NAME, BatchRunResult(eval_results=[row]), 1.0)

    assert result.status == "failed" and result.score is None
    assert result.error == result.reason == reason
    assert result.metadata == {"eval_id": "row-0", "reason": reason}


@pytest.mark.parametrize("output, score", [(None, None), (0, 0.0), (False, 0.0), ("", None)])
def test_extract_result_preserves_completed_output(output, score):
    row = EvalResult(name=EVAL_NAME, output=output, eval_id="row-0", reason="checked row-0")
    result = _extract_result(EVAL_NAME, BatchRunResult(eval_results=[row]), 1.0)

    assert result.status == "completed" and result.score == score
    assert result.error is None and result.reason == row.reason
    assert result.metadata == {"eval_id": "row-0"}


def test_poll_failure_does_not_change_public_row_shape_or_equality():
    row = EvalResult(name=EVAL_NAME, eval_id="row-0", reason="Worker stopped")
    failed = EvalResult(**row.model_dump(), poll_failure="failed")

    assert row.poll_failure is None
    assert "poll_failure" not in failed.model_dump() and failed.model_dump() == row.model_dump()
    assert "poll_failure" not in repr(failed) and repr(failed) == repr(row)
    assert failed == row and row == failed
    assert failed != EvalResult(name=EVAL_NAME, eval_id="row-1", reason=row.reason)


def test_cli_result_hides_only_marked_outputs_without_changing_sdk_rows():
    from fi.cli.commands.run import _cli_result

    marked = EvalResult(name=EVAL_NAME, output=0.0, reason="judge stopped", poll_failure="failed")
    shown = _cli_result(marked)
    assert shown.output is None and shown.reason == "judge stopped" and shown.poll_failure == "failed"
    assert marked.output == 0.0
    for output in (None, 0.0):
        verdict = _cli_result(EvalResult(name=EVAL_NAME, output=output))
        assert verdict.output == output and verdict.poll_failure is None


def test_cli_scores_only_verdicts_and_saves_marked_rows_as_errors(monkeypatch, tmp_path):
    from typer.testing import CliRunner

    from fi.cli import app
    from fi.cli.assertions import ExitCode
    from fi.cli.storage import RunHistory
    from fi.evals.local import HybridEvaluator, LocalEvaluationResult

    batch = BatchRunResult(eval_results=[
        EvalResult(name=EVAL_NAME, output=0.0),
        EvalResult(name=EVAL_NAME, output=1.0, reason="bad reply", poll_failure="invalid"),
    ])
    monkeypatch.setattr(HybridEvaluator, "evaluate", Mock(return_value=LocalEvaluationResult(results=batch)))
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data.json").write_text("[{}, {}]")
    (tmp_path / "config.yaml").write_text(json.dumps({
        "evaluations": [{"name": "sample", "template": EVAL_NAME, "data": "data.json"}],
        "assertions": [{"global": True, "conditions": ["total_count == 1", "passed_count == 0", "avg_score == 0"]}],
    }))
    run = CliRunner().invoke(app, ["run", "--mode", "local", "-c", "config.yaml"], catch_exceptions=False)

    assert run.exit_code == ExitCode.EVALUATION_ERROR
    assert "Evaluation errors" in run.output and "All 3 assertion(s) passed" in run.output
    history = RunHistory()
    record = history.get_latest_run()
    assert (record.total_evaluations, record.successful, record.failed, record.avg_score) == (2, 1, 1, 0.0)
    verdict, error = history.load_results(record.run_id)["eval_results"]
    assert verdict["output"] == 0.0 and error["output"] is None and error["reason"] == "bad reply"


@pytest.mark.parametrize("mode, reason", [
    ("hybrid", "Cloud unavailable - cannot run this metric locally"),
    ("local", "requires cloud execution but offline_mode is enabled"),
], ids=["unavailable-row", "raised-evaluation"])
@pytest.mark.parametrize("quiet", [True, False], ids=["quiet", "progress"])
def test_cli_execution_error_exit_does_not_require_assertions(monkeypatch, tmp_path, mode, reason, quiet):
    from typer.testing import CliRunner

    from fi.cli import app
    from fi.cli.assertions import ExitCode

    monkeypatch.delenv("FI_API_KEY", raising=False)
    monkeypatch.delenv("FI_SECRET_KEY", raising=False)
    data = tmp_path / "data.json"
    data.write_text("[{}]")
    # Both the quiet path and the progress-display path must reach the same exit.
    args = ["run", "--mode", mode, "-e", EVAL_NAME, "-d", str(data), "-o", "json", "--no-check", "--no-save"]
    if quiet:
        args.append("--quiet")
    run = CliRunner().invoke(app, args, catch_exceptions=False)
    assert run.exit_code == ExitCode.EVALUATION_ERROR
    # The console wraps long lines at the terminal width; compare with whitespace collapsed.
    assert reason in " ".join(run.output.split())


# HttpClient.request directly, through a scripted session: no server, no network.


class _Done:
    def __init__(self, outcome) -> None:
        self._outcome = outcome

    def result(self):
        if isinstance(self._outcome, BaseException):
            raise self._outcome
        return self._outcome


class _ScriptedSession:
    """Plays one scripted outcome per send and records every send.

    An outcome is a Response to return, an exception to raise, or a callable
    taking the send's keyword arguments and returning either.
    """

    def __init__(self, *outcomes) -> None:
        self.outcomes = list(outcomes)
        self.sends: list[dict] = []

    def request(self, **kwargs):
        self.sends.append(kwargs)
        outcome = self.outcomes[min(len(self.sends), len(self.outcomes)) - 1]
        if callable(outcome) and not isinstance(outcome, (BaseException, requests.Response)):
            outcome = outcome(kwargs)
        return _Done(outcome)

    def close(self) -> None:
        pass


@pytest.fixture
def no_sleep(monkeypatch):
    monkeypatch.setattr("fi.api.auth.time.sleep", lambda *_: None)


def _ok() -> requests.Response:
    response = requests.Response()
    response.status_code = 200
    return response


def _first_hop(kwargs: dict) -> requests.PreparedRequest:
    return requests.Request(
        method=kwargs["method"], url=kwargs["url"], params=kwargs["params"]
    ).prepare()


def _refused(kwargs: dict, url: str | None = None) -> requests.ConnectionError:
    hop = _first_hop(kwargs)
    if url is not None:
        hop.url = url
    reason = NewConnectionError(None, "Connection refused")
    return requests.ConnectionError(MaxRetryError(None, hop.url, reason), request=hop)


def _connect_timeout(kwargs: dict) -> requests.ConnectTimeout:
    hop = _first_hop(kwargs)
    reason = ConnectTimeoutError("connect timed out")
    return requests.ConnectTimeout(MaxRetryError(None, hop.url, reason), request=hop)


def _client(session: _ScriptedSession) -> HttpClient:
    return HttpClient(base_url="http://127.0.0.1:9", session=session)


def _config(method: HttpMethod) -> RequestConfig:
    return RequestConfig(
        method=method,
        url=f"http://127.0.0.1:9{EVAL_ROUTE}",
        params={"q": "1"},
        json={"eval_name": EVAL_NAME},
    )


@pytest.mark.parametrize("timeout_error, reason", [
    (FutureTimeout(), "Evaluation timed out after 1s"),
    (requests.ReadTimeout("read timed out"), "read timed out"),
])
def test_blocking_timeout_reaches_the_engine(monkeypatch, timeout_error, reason):
    evaluator = Evaluator(
        fi_api_key=API_KEY, fi_secret_key="synthetic-secret-key", fi_base_url="http://127.0.0.1:9"
    )
    session = _ScriptedSession(timeout_error)
    monkeypatch.setattr(evaluator, "_session", session)
    batch = evaluator.evaluate(EVAL_NAME, {"text": "a"}, timeout=1, skip_input_mapping=True)

    assert [send["json"]["is_async"] for send in session.sends] == [False]
    result = _extract_result(EVAL_NAME, batch, 1.0)
    assert result.status == "failed" and result.score is None
    assert result.error == result.reason == reason
    assert batch.eval_results[0].poll_failure == "unfinished"


def test_post_read_timeout_is_sent_once(no_sleep):
    session = _ScriptedSession(requests.ReadTimeout("read timed out"), _ok())
    with pytest.raises(requests.ReadTimeout):
        _client(session).request(_config(HttpMethod.POST))
    assert len(session.sends) == 1


def test_post_answered_with_a_handler_error_is_sent_once(no_sleep):
    failed = requests.Response()
    failed.status_code = 503
    failed._content = b'{"status": false, "message": "unavailable"}'
    session = _ScriptedSession(failed, _ok())
    with pytest.raises(Exception, match="503"):
        _client(session).request(
            _config(HttpMethod.POST), response_handler=EvalResponseHandler
        )
    assert len(session.sends) == 1


@pytest.mark.parametrize("failure", [_connect_timeout, _refused])
def test_post_first_hop_connect_failure_is_sent_again(no_sleep, failure):
    session = _ScriptedSession(failure, _ok())
    response = _client(session).request(_config(HttpMethod.POST))
    assert response.status_code == 200
    assert len(session.sends) == 2


def test_post_connect_failure_on_a_redirect_hop_is_sent_once(no_sleep):
    def redirected_then_refused(kwargs):
        moved = requests.Response()
        moved.status_code = 307
        kwargs["hooks"]["response"](moved)
        return _refused(kwargs, url=f"http://127.0.0.1:10{EVAL_ROUTE}")

    session = _ScriptedSession(redirected_then_refused, _ok())
    with pytest.raises(requests.ConnectionError):
        _client(session).request(_config(HttpMethod.POST))
    assert len(session.sends) == 1


def test_post_connect_failure_after_a_redirect_to_the_same_url_is_sent_once(no_sleep):
    # The failing hop looks like the first one, but a response already came back.
    def redirected_then_refused(kwargs):
        moved = requests.Response()
        moved.status_code = 307
        kwargs["hooks"]["response"](moved)
        return _refused(kwargs)

    session = _ScriptedSession(redirected_then_refused, _ok())
    with pytest.raises(requests.ConnectionError):
        _client(session).request(_config(HttpMethod.POST))
    assert len(session.sends) == 1


def test_post_connect_failure_on_another_url_is_sent_once(no_sleep):
    # No response was recorded, but the failing hop is not the request that was
    # made, so an earlier hop may have reached a server.
    session = _ScriptedSession(
        lambda kwargs: _refused(kwargs, url=f"http://127.0.0.1:10{EVAL_ROUTE}"), _ok()
    )
    with pytest.raises(requests.ConnectionError):
        _client(session).request(_config(HttpMethod.POST))
    assert len(session.sends) == 1


def test_post_connection_reset_is_sent_once(no_sleep):
    session = _ScriptedSession(
        requests.ConnectionError(ConnectionResetError("reset by peer")), _ok()
    )
    with pytest.raises(requests.ConnectionError):
        _client(session).request(_config(HttpMethod.POST))
    assert len(session.sends) == 1


class _StatusHandler(ResponseHandler):
    """Raises for any non-200 answer; returns "parsed" for a 200."""

    @classmethod
    def _parse_success(cls, response):
        return "parsed"

    @classmethod
    def _handle_error(cls, response):
        raise RuntimeError(f"status {response.status_code}")


def _unavailable() -> requests.Response:
    response = requests.Response()
    response.status_code = 503
    return response


def test_get_answered_with_a_handler_error_is_retried(no_sleep):
    session = _ScriptedSession(_unavailable(), _ok())
    result = _client(session).request(
        _config(HttpMethod.GET), response_handler=_StatusHandler
    )
    assert result == "parsed"
    assert len(session.sends) == 2


def test_get_handler_error_on_the_last_attempt_is_raised(no_sleep):
    session = _ScriptedSession(_unavailable())
    config = _config(HttpMethod.GET)
    with pytest.raises(RuntimeError, match="503"):
        _client(session).request(config, response_handler=_StatusHandler)
    assert len(session.sends) == config.retry_attempts


def test_get_read_timeout_is_still_retried(no_sleep):
    session = _ScriptedSession(
        requests.ReadTimeout("read timed out"),
        requests.ReadTimeout("read timed out"),
        _ok(),
    )
    response = _client(session).request(_config(HttpMethod.GET))
    assert response.status_code == 200
    assert len(session.sends) == 3


IDEMPOTENT_METHODS = [HttpMethod.GET, HttpMethod.PUT, HttpMethod.DELETE]


class _DatasetNotFoundHandler(_StatusHandler):
    """Raises DatasetNotFoundError for any non-200 answer."""

    @classmethod
    def _handle_error(cls, response):
        raise DatasetNotFoundError()


class _BatchDeniedHandler(_StatusHandler):
    """Raises EvaluationBatchDenied (2 of 3 items ran) for any non-200 answer."""

    @classmethod
    def _handle_error(cls, response):
        status, body = _denial(429, completed=2)
        raise EvaluationBatchDenied(
            message=body["message"],
            status_code=status,
            code=body["code"],
            completed_results=body["completed_results"],
            failed_index=body["failed_index"],
        )


@pytest.mark.parametrize("method", IDEMPOTENT_METHODS)
def test_idempotent_answered_with_a_handler_error_is_retried(no_sleep, method):
    session = _ScriptedSession(_unavailable(), _ok())
    result = _client(session).request(_config(method), response_handler=_StatusHandler)
    assert result == "parsed"
    assert len(session.sends) == 2


@pytest.mark.parametrize("method", IDEMPOTENT_METHODS)
def test_idempotent_dataset_not_found_is_sent_once(no_sleep, method):
    # A retry would get the 200 and return "parsed" instead of raising.
    session = _ScriptedSession(_unavailable(), _ok())
    with pytest.raises(DatasetNotFoundError):
        _client(session).request(
            _config(method), response_handler=_DatasetNotFoundHandler
        )
    assert len(session.sends) == 1


@pytest.mark.parametrize("method", IDEMPOTENT_METHODS)
def test_idempotent_batch_denied_is_sent_once(no_sleep, method):
    # A retry would get the 200 and return "parsed" instead of raising.
    session = _ScriptedSession(_unavailable(), _ok())
    with pytest.raises(EvaluationBatchDenied):
        _client(session).request(_config(method), response_handler=_BatchDeniedHandler)
    assert len(session.sends) == 1


# A local metric item that fails input validation has no verdict


def test_local_metric_input_that_fails_validation_reaches_the_engine_as_failed(monkeypatch):
    from fi.evals.core.engines import LocalEngine
    from fi.evals.local import registry as local_registry
    from fi.evals.metrics.base_metric import BaseMetric
    from fi.evals.types import TextMetricInput

    class _NeedsResponse(BaseMetric[TextMetricInput]):
        @property
        def metric_name(self) -> str:
            return "needs_response"

        def compute_one(self, inputs):
            return {"output": 1.0, "reason": "computed"}

    reg = local_registry.get_registry()
    monkeypatch.setattr(reg, "get", lambda name: _NeedsResponse if name == "needs_response" else None)

    # No 'response' (or a field the engine maps to it): validation fails.
    failed = LocalEngine().run("needs_response", {"unrelated": "x"})
    assert failed.status == "failed"
    assert failed.score is None
    assert "Input validation failed" in (failed.reason or failed.error or "")

    # A valid item is computed and stays completed with its score.
    ok = LocalEngine().run("needs_response", {"response": "hello"})
    assert ok.status == "completed"
    assert ok.score == 1.0
