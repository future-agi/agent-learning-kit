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

With ``is_async`` omitted, every evaluation (a single row or a batch) is sent
once with ``is_async=True`` and each row is then polled with GET until it
finishes or one deadline for the call passes; the fake server scripts those
GETs per eval_id and the evaluator's clock and sleep are replaced so no test
waits in real time. ``is_async=False`` stays one blocking request.
"""

from __future__ import annotations

import json
import pickle
import socket
import threading
import traceback
import uuid
from concurrent.futures import TimeoutError as FutureTimeout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
from requests import Response
from urllib3.exceptions import ConnectTimeoutError, MaxRetryError, NewConnectionError

from fi._alk_internal.api.auth import HttpClient, ResponseHandler, _declares_no_progress
from fi._alk_internal.api.types import HttpMethod, RequestConfig
from fi.evals.core.engines import _extract_result
from fi.evals.evaluator import EvalResponseHandler, Evaluator
from fi.evals.streaming import (
    EarlyStopPolicy,
    EarlyStopReason,
    StreamingConfig,
    StreamingEvaluator,
)
from fi.evals.types import BatchRunResult, EvalResult
from fi._alk_internal.utils.errors import (
    DatasetNotFoundError,
    EvaluationBadRequestError,
    EvaluationBatchDenied,
    EvaluationHTTPError,
    EvaluationRefused,
    InvalidAuthError,
    InvalidValueType,
    MissingAuthError,
)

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
        # The Idempotency-Key header of each eval POST and each GET (None when absent).
        self.post_keys: list[str | None] = []
        self.get_keys: list[str | None] = []
        # The Content-Type of each eval POST.
        self.post_types: list[str | None] = []
        # (Content-Type, Content-Length, body) as each GET arrived.
        self.get_sent: list[tuple[str | None, str | None, bytes]] = []
        backend = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                if self.path != EVAL_ROUTE:
                    self._send(404, {"status": False, "message": "not found"})
                    return
                backend.posts.append(body)
                backend.post_keys.append(self.headers.get("Idempotency-Key"))
                backend.post_types.append(self.headers.get("Content-Type"))
                index =min(len(backend.posts), len(backend.replies)) - 1
                self._send(*backend.replies[index])

            def do_GET(self):
                # Read and record any body, so a GET that carries one is seen.
                length = self.headers.get("Content-Length")
                body = self.rfile.read(int(length or 0))
                backend.get_sent.append((self.headers.get("Content-Type"), length, body))
                backend.get_keys.append(self.headers.get("Idempotency-Key"))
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
                if "Content-Type" not in (headers or {}):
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


def _evaluator(backend: _FakeBackend, clock: _FakeClock | None = None) -> Evaluator:
    evaluator = Evaluator(
        fi_api_key=API_KEY,
        fi_secret_key="synthetic-secret-key",
        fi_base_url=backend.url,
        timeout=10,
    )
    # A polled evaluation never waits in real time.
    clock = clock or _FakeClock()
    evaluator._clock = clock.monotonic
    evaluator._sleep = clock.sleep
    return evaluator


def _evaluate(
    backend: _FakeBackend,
    inputs: list[str] | dict,
    clock: _FakeClock | None = None,
    *,
    evaluator: Evaluator | None = None,
    **options,
):
    if evaluator is None:
        evaluator = _evaluator(backend, clock)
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


@pytest.mark.parametrize("status", [429, 402])
def test_non_object_completed_row_is_refused_in_place(status):
    _, body = _denial(status, completed=3)
    body["completed_results"][1] = None
    with _FakeBackend([(status, body)]) as backend:
        result = _evaluate(backend, ["a", "b", "c", "d"])

    assert len(backend.posts) == 1
    first, malformed, third, unrun = result.eval_results
    assert (first.eval_id, first.output) == ("eval-0", "Passed")
    assert (third.eval_id, third.output) == ("eval-2", "Passed")
    for refused in (malformed, unrun):
        assert refused.name == EVAL_NAME
        assert refused.output is None
        assert refused.status_code == status
        assert body["message"] in refused.reason


def test_batch_denied_at_first_item_marks_every_item_refused_without_resending():
    with _FakeBackend([_denial(429, completed=0)]) as backend:
        result = _evaluate(backend, ["a", "b", "c"])

    assert len(backend.posts) == 1
    assert len(result.eval_results) == 3
    assert all(r.output is None for r in result.eval_results)
    assert all("rate limit" in r.reason for r in result.eval_results)


@pytest.mark.parametrize("is_async, sent", [(None, True), (False, False)], ids=["default", "sync"])
def test_unparseable_post_reply_reaches_the_engine(is_async, sent):
    with _FakeBackend([(200, b"{")]) as backend:
        batch = _evaluate(backend, ["a"], is_async=is_async)

    assert [post["is_async"] for post in backend.posts] == [sent]
    assert backend.gets == []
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


def test_rate_limit_without_batch_progress_is_a_refusal_sent_once():
    # A 429 is the server refusing the request: it is final, so it is sent once and
    # recorded with its status for callers that block on refusals.
    reply = (429, {"status": False, "code": "rate_limited", "message": "slow down"})
    with _FakeBackend([reply]) as backend:
        result = _evaluate(backend, ["a"])


    assert len(backend.posts) == 1
    assert len(result.eval_results) == 1
    assert result.eval_results[0].output is None


@pytest.mark.parametrize("is_async, sent", [(None, True), (False, False)], ids=["default", "sync"])
@pytest.mark.parametrize("status, reason", [
    (402, "quota exhausted"), (429, "slow down"), (403, "Invalid FI Client Authentication"),
])
def test_single_row_refusal_is_sent_once_and_reaches_the_engine(status, reason, is_async, sent):
    with _FakeBackend([(status, {"status": False, "message": reason})]) as backend:
        batch = _evaluate(backend, ["a"], is_async=is_async)

    assert [post["is_async"] for post in backend.posts] == [sent]
    assert backend.gets == []
    row, = batch.eval_results
    assert row.output is None and row.status_code == status
    result = _extract_result(EVAL_NAME, batch, 1.0)
    assert result.status == "failed" and result.score is None
    assert result.error == result.reason == row.reason
    assert reason in result.error
    assert row.poll_failure == "request_error"


@pytest.mark.parametrize(
    "completed, failed_index, trusted",
    [(2, 1, 1), (1, 2, 1), (0, 1_000_000_000, 0), (3, 3, 3)],
)
def test_inconsistent_batch_progress_refuses_ambiguous_positions(completed, failed_index, trusted):
    status, body = _denial(429, completed)
    body["failed_index"] = failed_index
    with _FakeBackend([(status, body)]) as backend:
        result = _evaluate(backend, ["a", "b", "c"])

    assert len(backend.posts) == 1
    assert len(result.eval_results) == 3
    for i, row in enumerate(result.eval_results):
        if i < trusted:
            assert (row.eval_id, row.output) == (f"eval-{i}", "Passed")
        else:
            assert row.output is None and row.status_code == status
            assert body["message"] in row.reason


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


def test_a_400_is_sent_once():
    reply = (400, {"status": False, "message": "bad input"})
    with _FakeBackend([reply]) as backend:
        result = _evaluate(backend, ["a"])

    assert len(backend.posts) == 1
    assert len(result.eval_results) == 1
    assert result.eval_results[0].output is None
    assert "400 Bad Request" in result.eval_results[0].reason


# is_async omitted: every evaluation, a single row included, is submitted async and polled.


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


def _not_found() -> tuple[int, dict]:
    """The backend's JSON error for a poll of an unknown eval_id."""
    message = "Evaluation not found."
    return 400, {
        "status": False,
        "type": "validation_error",
        "code": "invalid",
        "detail": message,
        "message": message,
        "error": message,
        "result": message,
    }


# HTTP errors whose body is not the backend's JSON error for an unknown eval_id.
_HTML_400 = (400, b"\n<html><body>Bad Request</body></html>", {"Content-Type": "text/html"})
_OTHER_JSON_400 = (400, {"status": False, "message": "Bad request."})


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


def test_no_get_starts_with_less_than_two_seconds_left():
    with _FakeBackend([_accepted("row-0", "row-1")]) as backend:
        result = _evaluate(backend, ["a", "b"], poll_timeout=3.5)

    assert not backend.gets  # the initial sleep left only 1.5 s for both phases
    assert [row.eval_id for row in result.eval_results] == ["row-0", "row-1"]
    assert all(row.output is None and "did not finish" in row.reason for row in result.eval_results)
    assert all("timed out after 3.5 seconds" in row.reason for row in result.eval_results)


@pytest.mark.parametrize("client, per_call", [(30, None), (600, 30), (5, 30)],
                         ids=["client", "per-call", "per-call-over-client"])
def test_custom_poll_timeout_times_out_at_that_deadline_and_names_it(client, per_call):
    clock = _FakeClock()
    with _FakeBackend([_accepted("row-0")], {"row-0": [_running()]}) as backend:
        evaluator = Evaluator(
            fi_api_key=API_KEY, fi_secret_key="synthetic-secret-key",
            fi_base_url=backend.url, timeout=10, poll_timeout=client,
        )
        evaluator._clock = clock.monotonic
        evaluator._sleep = clock.sleep
        options = {} if per_call is None else {"poll_timeout": per_call}
        result = _evaluate(backend, ["a"], evaluator=evaluator, **options)

    # Polled for 30 s, not 600 (or 5): the last sleep is cut to the 6 s left.
    assert [post["is_async"] for post in backend.posts] == [True]
    assert clock.sleeps == [2.0, 4.0, 8.0, 10.0, 6.0] and clock.now == 30
    assert backend.gets == ["row-0"] * 4
    row, = result.eval_results
    assert row.output is None and row.eval_id == "row-0" and row.poll_failure == "unfinished"
    assert "Evaluation row-0 timed out after 30 seconds" in row.reason
    assert "get_eval_result('row-0')" in row.reason
    assert "600" not in row.reason


@pytest.mark.parametrize("value", [0, -1, 0.0, float("nan"), float("inf"), "30", True, None])
def test_invalid_poll_timeout_is_rejected(value):
    with _FakeBackend([_accepted("row-0")], {"row-0": [_row("row-0", "completed", "Passed")]}) as backend:
        with pytest.raises(InvalidValueType, match="poll_timeout"):
            Evaluator(
                fi_api_key=API_KEY, fi_secret_key="synthetic-secret-key",
                fi_base_url=backend.url, poll_timeout=value,
            )
        if value is not None:  # None per call means "use the client's"
            with pytest.raises(InvalidValueType, match="poll_timeout"):
                _evaluate(backend, ["a"], poll_timeout=value)

    assert backend.posts == [] and backend.gets == []  # nothing is sent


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
    "first",
    [(404, {}), (408, {}), (429, {}), (503, {}), None, (200, b"{"), _HTML_400, _OTHER_JSON_400],
    ids=["lag", "timeout", "throttled", "unavailable", "dropped", "unreadable", "html-400", "other-400"],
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
    assert all(row.poll_failure is None for row in result.eval_results)
    # Every poll is a GET without a body or a Content-Type.
    assert backend.get_sent == [(None, None, b"")] * 3


@pytest.mark.parametrize("reply, content_type", [
    (_HTML_400, "text/html"),
    (_OTHER_JSON_400, "application/json"),
], ids=["html-400", "other-400"])
def test_http_error_until_the_deadline_is_a_request_error_naming_status_and_content_type(
    reply, content_type
):
    polls = {"row-0": [reply], "row-1": [_row("row-1", "completed", "Passed")]}
    clock = _FakeClock()
    with _FakeBackend([_accepted("row-0", "row-1")], polls) as backend:
        result = _evaluate(backend, ["a", "b"], clock, poll_timeout=30)

    # Not final: polled again under the same backoff until the deadline.
    assert len(backend.posts) == 1
    assert clock.sleeps == [2.0, 4.0, 8.0, 10.0, 6.0]
    assert backend.gets.count("row-0") == 4 and backend.gets.count("row-1") == 1
    unread, completed = result.eval_results
    assert unread.output is None and unread.eval_id == "row-0"
    assert unread.poll_failure == "request_error"
    assert unread.reason == (
        f"Could not read the result of evaluation row-0: HTTP 400 (content-type {content_type}) "
        "until the deadline. It was not sent again; fetch it later with get_eval_result('row-0')."
    )
    engine = _extract_result(EVAL_NAME, BatchRunResult(eval_results=[unread]), 1.0)
    assert engine.status == "failed" and engine.score is None
    assert engine.error == engine.reason == unread.reason
    assert (completed.eval_id, completed.output) == ("row-1", "Passed")


def test_a_dropped_connection_does_not_clear_an_earlier_http_error():
    # An HTTP error, then dropped connections until the deadline.
    polls = {"row-0": [_HTML_400, None], "row-1": [_row("row-1", "completed", "Passed")]}
    clock = _FakeClock()
    with _FakeBackend([_accepted("row-0", "row-1")], polls) as backend:
        result = _evaluate(backend, ["a", "b"], clock, poll_timeout=30)

    assert len(backend.posts) == 1
    assert backend.gets.count("row-0") == 4
    unread = result.eval_results[0]
    assert unread.output is None and unread.eval_id == "row-0"
    assert unread.poll_failure == "request_error"
    assert "HTTP 400 (content-type text/html) until the deadline" in unread.reason


def test_a_processing_answer_after_an_http_error_ends_unfinished():
    # An HTTP error, then the backend answers that the row is still processing.
    polls = {"row-0": [(503, {}), _running()], "row-1": [_row("row-1", "completed", "Passed")]}
    clock = _FakeClock()
    with _FakeBackend([_accepted("row-0", "row-1")], polls) as backend:
        result = _evaluate(backend, ["a", "b"], clock, poll_timeout=30)

    assert len(backend.posts) == 1
    assert backend.gets.count("row-0") == 4
    unread = result.eval_results[0]
    assert unread.output is None and unread.eval_id == "row-0"
    assert unread.poll_failure == "unfinished"
    assert "processing" in unread.reason
    assert "HTTP 503" not in unread.reason


@pytest.mark.parametrize("reply", [
    _not_found(),
    (400, {"status": False, "result": "Evaluation not found."}),
    (401, {}),
    (403, {}),
], ids=["not-found", "not-found-result-only", "401", "403"])
def test_a_row_whose_result_cannot_be_read_names_its_eval_id(reply):
    code = reply[0]
    polls = {"row-0": [_row("row-0", "completed", "Passed")], "row-1": [reply]}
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
    {"text": None}, {"text": "scalar", "other": ["a", "b"]},
])
def test_single_row_with_is_async_omitted_is_sent_once_as_async_and_polled(inputs):
    polls = {"row-0": [_running(), _row("row-0", "completed", "Passed")]}
    clock = _FakeClock()
    with _FakeBackend([_accepted("row-0")], polls) as backend:
        result = _evaluate(backend, inputs, clock)

    assert len(backend.posts) == 1
    assert backend.posts[0]["is_async"] is True
    assert backend.gets == ["row-0", "row-0"]
    assert clock.sleeps == [2.0, 4.0]
    assert [(r.eval_id, r.output) for r in result.eval_results] == [("row-0", "Passed")]
    assert result.eval_results[0].poll_failure is None


def test_single_row_polled_by_default_has_the_blocking_result_shape():
    record = _row("row-0", "completed", "Passed")[1]["result"]["result"]
    blocking_reply = (200, {"status": True, "result": [{"evaluations": [record]}]})
    with _FakeBackend([blocking_reply]) as backend:
        blocking = _evaluate(backend, ["a"], is_async=False)
    assert [post["is_async"] for post in backend.posts] == [False]

    polls = {"row-0": [_running(), _row("row-0", "completed", "Passed")]}
    with _FakeBackend([_accepted("row-0")], polls) as backend:
        polled = _evaluate(backend, ["a"])
    assert [post["is_async"] for post in backend.posts] == [True]
    assert backend.gets == ["row-0", "row-0"]

    assert type(polled) is type(blocking) is BatchRunResult
    assert len(polled.eval_results) == len(blocking.eval_results) == 1
    polled_row, = (row.model_dump() for row in polled.eval_results)
    blocking_row, = (row.model_dump() for row in blocking.eval_results)
    assert list(polled_row) == list(blocking_row)
    assert polled_row == blocking_row
    assert {k: type(v) for k, v in polled_row.items()} == {k: type(v) for k, v in blocking_row.items()}
    assert polled.eval_results[0].poll_failure is blocking.eval_results[0].poll_failure is None


@pytest.mark.parametrize("with_eval_id", [True, False], ids=["eval-id", "no-eval-id"])
def test_polled_row_maps_a_sparse_record_like_the_blocking_parser(with_eval_id):
    # No name, reason or output_type; runtime as a numeric string; no model.
    record = {
        "input_data": {"text": "x"},
        "runtime": "7",
        "value": "Passed",
        "error_localizer_enabled": False,
    }
    if with_eval_id:
        record["eval_id"] = "row-0"
    with _FakeBackend([(200, {"status": True, "result": [{"evaluations": [record]}]})]) as backend:
        blocking, = _evaluate(backend, ["a"], is_async=False).eval_results

    polled_reply = (200, {"status": True, "result": {"eval_status": "COMPLETED", "result": record}})
    polls = {"row-0": [(200, {"status": True, "result": {
        "eval_status": "PROCESSING", "result": "Evaluation is being processed."}}), polled_reply]}
    with _FakeBackend([_accepted("row-0")], polls) as backend:
        polled, = _evaluate(backend, ["a"]).eval_results
    assert backend.gets == ["row-0", "row-0"]

    assert (blocking.name, blocking.reason, blocking.output_type, blocking.model) == ("", "", "", None)
    assert blocking.runtime == 7 and blocking.output == "Passed"
    assert polled.poll_failure is blocking.poll_failure is None
    # The caller needs the id, so the polled one fills a missing eval_id.
    assert blocking.eval_id == ("row-0" if with_eval_id else "")
    assert polled.eval_id == "row-0"
    polled_row = polled.model_dump(exclude={"eval_id"})
    blocking_row = blocking.model_dump(exclude={"eval_id"})
    assert polled_row == blocking_row
    assert {k: type(v) for k, v in polled_row.items()} == {k: type(v) for k, v in blocking_row.items()}


def test_single_row_with_explicit_is_async_false_is_one_blocking_request():
    clock = _FakeClock()
    with _FakeBackend([_ran(1)]) as backend:
        result = _evaluate(backend, ["a"], clock, is_async=False)

    assert [post["is_async"] for post in backend.posts] == [False]
    assert backend.gets == []
    assert clock.sleeps == []
    assert [(r.eval_id, r.output) for r in result.eval_results] == [("eval-0", "Passed")]


def test_single_row_unfinished_at_the_deadline_times_out_with_its_eval_id():
    clock = _FakeClock()
    with _FakeBackend([_accepted("row-0")], {"row-0": [_running()]}) as backend:
        result = _evaluate(backend, ["a"], clock)

    # Sent once, never again after the timeout; polled until the deadline.
    assert [post["is_async"] for post in backend.posts] == [True]
    assert len(backend.gets) > 1 and set(backend.gets) == {"row-0"}
    assert clock.now <= 600
    row, = result.eval_results
    assert row.output is None and row.eval_id == "row-0"
    assert row.poll_failure == "unfinished" and row.status_code is None
    assert "timed out after 600 seconds" in row.reason
    assert "get_eval_result('row-0')" in row.reason
    engine = _extract_result(EVAL_NAME, result, 1.0)
    assert engine.status == "failed" and engine.error == row.reason


@pytest.mark.parametrize("ids", [[], ["row-0"]], ids=["no-ack", "one-ack"])
def test_empty_batch_with_is_async_omitted_is_sent_once_as_async(ids):
    # No rows by the backend's count: whatever it acknowledges is polled, nothing is dropped.
    polls = {i: [_row(i, "completed", "Passed")] for i in ids}
    with _FakeBackend([_accepted(*ids)], polls) as backend:
        result = _evaluate(backend, {"text": []})

    assert [post["is_async"] for post in backend.posts] == [True]
    assert backend.gets == ids
    assert [(r.eval_id, r.output) for r in result.eval_results] == [(i, "Passed") for i in ids]


def test_idempotency_key_is_a_new_uuid_per_call_on_the_post_only():
    replies = [_accepted("row-0"), _accepted("row-1"), _ran(1), _accepted("row-2"), _accepted("row-3")]
    polls = {
        "row-0": [_running(), _row("row-0", "completed", "Passed")],
        "row-1": [_row("row-1", "completed", "Passed")],
    }
    with _FakeBackend(replies, polls) as backend:
        evaluator = _evaluator(backend)  # one client for every call
        _evaluate(backend, ["a"], evaluator=evaluator)
        _evaluate(backend, ["a"], evaluator=evaluator)
        _evaluate(backend, ["a"], evaluator=evaluator, is_async=False)
        _evaluate(backend, ["a"], evaluator=evaluator, is_async=True)
        _evaluate(backend, ["a"], evaluator=evaluator, is_async=True)

    assert [post["is_async"] for post in backend.posts] == [True, True, False, True, True]
    keys = backend.post_keys
    assert len(keys) == 5
    # Every evaluation POST carries a key, an explicit is_async=True one included.
    assert all(k is not None and str(uuid.UUID(k)) == k and uuid.UUID(k).version == 4 for k in keys)
    assert len(set(keys)) == 5  # never reused across calls
    assert backend.gets == ["row-0", "row-0", "row-1"]
    assert backend.get_keys == [None, None, None]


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


def test_guardrail_scanner_sends_one_blocking_request_and_never_polls(monkeypatch):
    # A guardrail answers within its own timeout, so its eval is sent with
    # is_async=False: one blocking POST, no poll GET and no poll sleep.
    from fi.evals.core import cloud_registry
    from fi.evals.guardrails.scanners.eval_delegate import EvalCategory, EvalDelegateScanner

    clock = _FakeClock()
    with _FakeBackend([_ran(1)]) as backend:
        # Cached registry entry: no registry GET, so any GET here would be a poll.
        monkeypatch.setitem(
            cloud_registry._CACHE,
            cloud_registry._cache_key(backend.url, API_KEY, "synthetic-secret-key"),
            {"toxicity": {"name": "toxicity", "config": {"required_keys": ["output"]}}},
        )
        scanner = EvalDelegateScanner(categories=[EvalCategory.TOXICITY], prefer_local=False)
        scanner._cloud_evaluator = _evaluator(backend, clock)
        result = scanner.scan("Hello, have a pleasant day.")

    assert len(backend.posts) == 1
    assert backend.posts[0]["is_async"] is False
    assert backend.posts[0]["eval_name"] == "toxicity"
    assert backend.posts[0]["inputs"] == {"output": "Hello, have a pleasant day."}
    assert backend.gets == []
    assert clock.sleeps == []
    # The blocking answer reached the scanner as a real verdict.
    assert result.passed
    assert result.metadata["category_results"]["toxicity"]["source"] == "cloud"


def test_single_agent_row_with_cached_metadata_is_sent_once_as_async_and_polled(monkeypatch):
    from fi.evals.core import cloud_registry

    polls = {"row-0": [_row("row-0", "completed", "Passed")]}
    with _FakeBackend([_accepted("row-0")], polls) as backend:
        monkeypatch.setitem(
            cloud_registry._CACHE,
            cloud_registry._cache_key(backend.url, API_KEY, "synthetic-secret-key"),
            {EVAL_NAME: {
                "name": EVAL_NAME,
                "config": {"eval_type_id": "AgentEvaluator", "required_keys": ["text"]},
            }},
        )
        result = _evaluate(backend, ["a"], skip_input_mapping=False)

    assert len(backend.posts) == 1
    assert backend.posts[0]["is_async"] is True
    assert backend.gets == ["row-0"]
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
    assert output is None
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
    response = Mock(status_code=200)
    response.json.return_value = body
    monkeypatch.setattr(evaluator, "request", Mock(return_value=response))
    handle = evaluator.get_execution("row-0")
    assert handle.status == "failed"
    _assert_no_verdict(BatchRunResult(eval_results=[handle.result]), "failed", "worker stopped")


# Engine result extraction: failures versus completed rows without a score.


@pytest.mark.parametrize("failure, reason", [
    ("unfinished", "Evaluation row-0 timed out after 600 seconds and did not finish (last status: processing)."),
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


# HttpClient.request against the fake server: what a GET and a POST carry.


def test_get_sends_no_body_and_post_still_sends_its_json():
    polls = {"row-0": [_row("row-0", "completed", "Passed")]}
    with _FakeBackend([_ran(1)], polls) as backend:
        client = HttpClient(base_url=backend.url)
        url = f"{backend.url}{EVAL_ROUTE}"
        try:
            got = client.request(
                RequestConfig(method=HttpMethod.GET, url=url, params={"eval_id": "row-0"})
            )
            explicit = client.request(
                RequestConfig(
                    method=HttpMethod.GET, url=url, params={"eval_id": "row-0"}, json={"q": "1"}
                )
            )
            posted = client.request(
                RequestConfig(method=HttpMethod.POST, url=url, json={"eval_name": EVAL_NAME})
            )
        finally:
            client.close()

    assert got.status_code == explicit.status_code == posted.status_code == 200
    # A GET with nothing to send has no body, no Content-Length and no Content-Type.
    assert backend.get_sent[0] == (None, None, b"")
    # A body the caller passes is still sent.
    content_type, length, body = backend.get_sent[1]
    assert content_type == "application/json" and json.loads(body) == {"q": "1"}
    assert length == str(len(body))
    assert backend.gets == ["row-0", "row-0"]
    # A POST still sends its JSON body.
    assert backend.posts == [{"eval_name": EVAL_NAME}]
    assert backend.post_types == ["application/json"]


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
    monkeypatch.setattr("fi._alk_internal.api.auth.time.sleep", lambda *_: None)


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


@pytest.mark.parametrize("is_async, sent", [(None, True), (False, False)], ids=["default", "sync"])
@pytest.mark.parametrize("timeout_error, reason", [
    (FutureTimeout(), "Evaluation timed out after 1s"),
    (requests.ReadTimeout("read timed out"), "read timed out"),
])
def test_post_timeout_reaches_the_engine(monkeypatch, timeout_error, reason, is_async, sent):
    evaluator = Evaluator(
        fi_api_key=API_KEY, fi_secret_key="synthetic-secret-key", fi_base_url="http://127.0.0.1:9"
    )
    session = _ScriptedSession(timeout_error)
    monkeypatch.setattr(evaluator, "_session", session)
    batch = evaluator.evaluate(
        EVAL_NAME, {"text": "a"}, timeout=1, is_async=is_async, skip_input_mapping=True
    )

    # Sent once, with no poll: a POST that timed out is never sent again.
    assert [(send["method"], send["json"]["is_async"]) for send in session.sends] == [("POST", sent)]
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


def test_evaluate_post_resent_after_a_first_hop_connect_failure_keeps_its_idempotency_key(
    no_sleep, monkeypatch
):
    # The first POST attempt is refused before anything is sent; the retry goes
    # to the fake server. Both attempts must carry the one key evaluate() minted.
    first_attempt_keys: list[str | None] = []

    def refused(kwargs):
        # Copied now: the client may reuse (or change) the same headers dict.
        first_attempt_keys.append(kwargs["headers"].get("Idempotency-Key"))
        return _refused(kwargs)

    def forwarded(kwargs):
        return requests.request(**kwargs)

    polls = {"row-0": [_row("row-0", "completed", "Passed")]}
    with _FakeBackend([_accepted("row-0")], polls) as backend:
        evaluator = _evaluator(backend)
        session = _ScriptedSession(refused, forwarded)
        monkeypatch.setattr(evaluator, "_session", session)
        result = _evaluate(backend, ["a"], evaluator=evaluator)

    # The refused POST, its retry, then the one poll.
    assert [send["method"] for send in session.sends] == ["POST", "POST", "GET"]
    assert len(backend.posts) == 1  # only the retry reached the server
    key, = first_attempt_keys
    assert key is not None and str(uuid.UUID(key)) == key and uuid.UUID(key).version == 4
    assert backend.post_keys == [key]
    assert backend.gets == ["row-0"] and backend.get_keys == [None]
    assert [(r.eval_id, r.output) for r in result.eval_results] == [("row-0", "Passed")]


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


# Stopped batches: completed_results kept, unrun items marked, exact batch size.


def test_a_400_with_empty_completed_results_is_sent_once():
    reply = (
        400,
        {
            "status": False,
            "message": "bad first item",
            "completed_results": [],
            "failed_index": 0,
        },
    )
    with _FakeBackend([reply]) as backend:
        result = _evaluate(backend, ["a", "b"])

    assert len(backend.posts) == 1
    assert len(result.eval_results) == 1
    assert result.eval_results[0].output is None
    assert "400 Bad Request" in result.eval_results[0].reason


def test_a_400_with_completed_results_keeps_them_and_is_sent_once():
    reply = (
        400,
        {
            "status": False,
            "code": "invalid_request",
            "message": "item 2 failed to grade",
            "completed_results": [_completed(0), _completed(1)],
            "failed_index": 2,
        },
    )
    with _FakeBackend([reply]) as backend:
        result = _evaluate(backend, ["a", "b", "c"])

    assert len(backend.posts) == 1
    assert len(result.eval_results) == 3
    assert [r.output for r in result.eval_results[:2]] == ["Passed", "Passed"]
    assert [r.eval_id for r in result.eval_results[:2]] == ["eval-0", "eval-1"]
    refused = result.eval_results[2]
    assert refused.name == EVAL_NAME
    assert refused.output is None
    assert "item 2 failed to grade" in refused.reason


def test_a_500_with_completed_results_keeps_them_and_is_sent_once():
    reply = (
        500,
        {
            "status": False,
            "code": "server_error",
            "message": "Failed to run standalone eval",
            "completed_results": [_completed(0), _completed(1)],
            "failed_index": 2,
        },
    )
    with _FakeBackend([reply]) as backend:
        result = _evaluate(backend, ["a", "b", "c"])

    assert len(backend.posts) == 1
    assert len(result.eval_results) == 3
    assert [r.output for r in result.eval_results[:2]] == ["Passed", "Passed"]
    assert [r.eval_id for r in result.eval_results[:2]] == ["eval-0", "eval-1"]
    refused = result.eval_results[2]
    assert refused.name == EVAL_NAME
    assert refused.output is None
    assert "Failed to run standalone eval" in refused.reason


_NO_PROGRESS = {"completed_results": [], "failed_index": 0}


@pytest.mark.parametrize("reply", [
    (500, {"completed_results": [_completed(0)], "failed_index": 1}),
    (500, {"completed_results": [], "failed_index": 1}),
    (500, {"completed_results": [], "failed_index": False}),
    (500, {"completed_results": [], "failed_index": "0"}),
    (500, {"completed_results": [], "failed_index": 0.0}),
    (500, {"completed_results": {}, "failed_index": 0}),
    (500, {"completed_results": "", "failed_index": 0}),
    (500, {"completed_results": []}),
    (500, {"failed_index": 0}),
    (500, b"\n<html><body>Internal Server Error</body></html>\n"),
    (500, [_NO_PROGRESS]),
    (502, dict(_NO_PROGRESS)),
    (503, dict(_NO_PROGRESS)),
], ids=[
    "some-completed", "failed-index-1", "failed-index-false", "failed-index-str",
    "failed-index-float", "completed-a-dict", "completed-a-string", "no-failed-index",
    "no-completed-results", "not-json", "list-body", "502-no-progress", "503-no-progress",
])
def test_only_a_500_declaring_no_progress_is_sent_again(reply):
    # Any other answered POST may have run, and been charged, so it is sent once.
    with _FakeBackend([reply]) as backend:
        _evaluate(backend, ["a", "b"])

    assert len(backend.posts) == 1


def _answer(status: int, body) -> Response:
    response = Response()
    response.status_code = status
    response._content = body if isinstance(body, bytes) else json.dumps(body).encode()
    response.headers["Content-Type"] = "application/json"
    return response


@pytest.mark.parametrize("status, body, expected", [
    (500, {"completed_results": [], "failed_index": 0}, True),
    (500, {"status": False, "message": "x", "completed_results": [], "failed_index": 0}, True),
    (500, {"completed_results": [_completed(0)], "failed_index": 0}, False),
    (500, {"completed_results": [], "failed_index": 1}, False),
    (500, {"completed_results": [], "failed_index": False}, False),
    (500, {"completed_results": [], "failed_index": "0"}, False),
    (500, {"completed_results": [], "failed_index": 0.0}, False),
    (500, {"completed_results": [], "failed_index": None}, False),
    (500, {"completed_results": {}, "failed_index": 0}, False),
    (500, {"completed_results": "", "failed_index": 0}, False),
    (500, {"completed_results": []}, False),
    (500, {"failed_index": 0}, False),
    (500, b"\n<html><body>Internal Server Error</body></html>\n", False),
    (500, [{"completed_results": [], "failed_index": 0}], False),
    (502, {"completed_results": [], "failed_index": 0}, False),
    (503, {"completed_results": [], "failed_index": 0}, False),
    (400, {"completed_results": [], "failed_index": 0}, False),
    (200, {"completed_results": [], "failed_index": 0}, False),
])
def test_declares_no_progress_only_for_a_500_that_ran_nothing(status, body, expected):
    assert _declares_no_progress(_answer(status, body)) is expected


def test_an_entry_marked_not_stored_shows_its_marker():
    reply = (
        200,
        {
            "status": True,
            "result": [
                {
                    "evaluations": [
                        {
                            "name": EVAL_NAME,
                            "reason": "graded item 0",
                            "runtime": 12,
                            "output": "Passed",
                            "output_type": "Pass/Fail",
                            "eval_id": None,
                            "skipped_step": "not_stored",
                        }
                    ]
                }
            ],
        },
    )
    with _FakeBackend([reply]) as backend:
        result = _evaluate(backend, ["a"], is_async=False)

    assert len(backend.posts) == 1
    assert len(result.eval_results) == 1
    entry = result.eval_results[0]
    assert entry.output == "Passed"
    assert entry.eval_id is None
    assert entry.skipped_step == "not_stored"
    assert entry.refusal_code is None


def test_a_size_refused_entry_shows_its_code():
    reply = (
        200,
        {
            "status": True,
            "result": [
                {
                    "evaluations": [
                        {
                            "status": "not_graded",
                            "name": EVAL_NAME,
                            "reason": "Input exceeds maximum size.",
                            "runtime": 0,
                            "output": None,
                            "output_type": "score",
                            "eval_id": None,
                            "error_code": "input_too_large_not_sent",
                        }
                    ]
                }
            ],
        },
    )
    with _FakeBackend([reply]) as backend:
        result = _evaluate(backend, ["a"], is_async=False)

    assert len(backend.posts) == 1
    assert len(result.eval_results) == 1
    entry = result.eval_results[0]
    assert entry.output is None
    assert entry.eval_id is None
    assert entry.refusal_code == "input_too_large_not_sent"
    assert entry.skipped_step is None


def _json_response(status: int, payload: dict) -> Response:
    response = Response()
    response.status_code = status
    response._content = json.dumps(payload).encode()
    response.headers["Content-Type"] = "application/json"
    return response


def test_a_403_with_completed_results_keeps_them_and_is_sent_once():
    reply = (
        403,
        {
            "status": False,
            "message": "forbidden after item 1",
            "completed_results": [_completed(0), _completed(1)],
            "failed_index": 2,
        },
    )
    with _FakeBackend([reply]) as backend:
        result = _evaluate(backend, ["a", "b", "c"])

    assert len(backend.posts) == 1
    assert len(result.eval_results) == 3
    assert [r.output for r in result.eval_results[:2]] == ["Passed", "Passed"]
    assert [r.eval_id for r in result.eval_results[:2]] == ["eval-0", "eval-1"]
    refused = result.eval_results[2]
    assert refused.output is None
    assert "did not run" in refused.reason.lower()
    assert "index 2" in refused.reason


@pytest.mark.parametrize(
    "payload",
    [
        {"status": False, "message": "forbidden"},
        {"status": False, "message": "forbidden", "completed_results": []},
    ],
)
def test_a_403_without_completed_results_raises_invalid_auth(payload):
    with pytest.raises(InvalidAuthError):
        EvalResponseHandler._handle_error(_json_response(403, payload))


def test_mismatched_failed_index_below_completed_count_matches_batch_size():
    reply = (
        500,
        {
            "status": False,
            "message": "server fault",
            "completed_results": [_completed(0), _completed(1)],
            "failed_index": 0,
        },
    )
    with _FakeBackend([reply]) as backend:
        result = _evaluate(backend, ["a", "b", "c"])

    assert len(backend.posts) == 1
    assert len(result.eval_results) == 3
    assert all(r.output is None and r.status_code == 500 for r in result.eval_results)
    assert "index 0" in result.eval_results[0].reason


def test_mismatched_failed_index_above_completed_count_matches_batch_size():
    reply = (
        500,
        {
            "status": False,
            "message": "server fault",
            "completed_results": [_completed(0)],
            "failed_index": 2,
        },
    )
    with _FakeBackend([reply]) as backend:
        result = _evaluate(backend, ["a", "b", "c"])

    assert len(backend.posts) == 1
    assert len(result.eval_results) == 3
    assert result.eval_results[0].eval_id == "eval-0"
    assert all(r.output is None for r in result.eval_results[1:])
    assert all("index 1" in r.reason for r in result.eval_results[1:])


def test_a_500_stop_replaces_try_again_guidance_with_partial_retry_note():
    reply = (
        500,
        {
            "status": False,
            "code": "server_error",
            "message": "Unable to run standalone evaluation. Please try again.",
            "completed_results": [_completed(0)],
            "failed_index": 1,
        },
    )
    with _FakeBackend([reply]) as backend:
        result = _evaluate(backend, ["a", "b", "c"])

    assert len(backend.posts) == 1
    assert len(result.eval_results) == 3
    assert result.eval_results[0].eval_id == "eval-0"
    for unrun in result.eval_results[1:]:
        assert unrun.output is None
        assert "try again" not in unrun.reason.lower()
        assert "did not run" in unrun.reason.lower()
        assert "retry only" in unrun.reason.lower()
        assert "index 1" in unrun.reason


@pytest.mark.parametrize("bad_index", [True, False, -1])
def test_bool_and_negative_failed_index_are_ignored(bad_index):
    response = _json_response(
        500,
        {
            "status": False,
            "message": "server fault",
            "completed_results": [_completed(0)],
            "failed_index": bad_index,
        },
    )
    with pytest.raises(EvaluationBatchDenied) as exc_info:
        EvalResponseHandler._handle_error(response)

    assert exc_info.value.failed_index is None


@pytest.mark.parametrize(
    "status, extra_fields, expected_text",
    [
        (500, {"detail": "detail fallback text"}, "detail fallback text"),
        (500, {"result": "result fallback text"}, "result fallback text"),
        (500, {}, "Evaluation stopped partway (500)"),
        (429, {}, "Evaluation refused by a usage limit (429)"),
    ],
)
def test_stopped_batch_message_fallbacks(status, extra_fields, expected_text):
    payload = {
        "status": False,
        "completed_results": [_completed(0)],
        "failed_index": 1,
        **extra_fields,
    }
    with pytest.raises(EvaluationBatchDenied) as exc_info:
        EvalResponseHandler._handle_error(_json_response(status, payload))

    assert expected_text in str(exc_info.value)


def test_stopped_batch_preserves_skipped_step_and_refusal_code_in_completed_results():
    reply = (
        500,
        {
            "status": False,
            "code": "server_error",
            "message": "Unable to run standalone evaluation. Please try again.",
            "completed_results": [
                {
                    "name": EVAL_NAME,
                    "reason": "graded item 0",
                    "runtime": 10,
                    "output": "Passed",
                    "output_type": "Pass/Fail",
                    "eval_id": None,
                    "skipped_step": "not_stored",
                },
                {
                    "status": "not_graded",
                    "name": EVAL_NAME,
                    "reason": "Input exceeds maximum size.",
                    "runtime": 0,
                    "output": None,
                    "output_type": "score",
                    "eval_id": None,
                    "error_code": "input_too_large_not_sent",
                },
            ],
            "failed_index": 2,
        },
    )
    with _FakeBackend([reply]) as backend:
        result = _evaluate(backend, ["a", "b", "c"])

    assert len(backend.posts) == 1
    assert len(result.eval_results) == 3
    first, second, third = result.eval_results
    assert first.output == "Passed"
    assert first.eval_id is None
    assert first.skipped_step == "not_stored"
    assert first.refusal_code is None
    assert second.output is None
    assert second.eval_id is None
    assert second.refusal_code == "input_too_large_not_sent"
    assert second.skipped_step is None
    assert third.output is None
    assert "try again" not in third.reason.lower()
    assert "index 2" in third.reason


@pytest.mark.parametrize(
    "server_message",
    [
        "Rate limit reached. Please try again in 30 seconds.",
        "Usage limit reached; try again later; failed_index 1",
    ],
)
def test_mid_string_try_again_message_stays_whole_in_stopped_batch_reason(
    server_message,
):
    reply = (
        500,
        {
            "status": False,
            "message": server_message,
            "completed_results": [_completed(0)],
            "failed_index": 1,
        },
    )
    with _FakeBackend([reply]) as backend:
        result = _evaluate(backend, ["a", "b"])

    assert len(backend.posts) == 1
    assert len(result.eval_results) == 2
    assert result.eval_results[0].eval_id == "eval-0"
    unrun = result.eval_results[1]
    assert unrun.output is None
    assert server_message in unrun.reason


@pytest.mark.parametrize("status", [402, 429])
@pytest.mark.parametrize("size", [1, 3])
def test_refusal_stop_filling_batch_returns_exact_size_and_stopped_status(status, size):
    texts = [f"item-{i}" for i in range(size)]
    with _FakeBackend([_denial(status, completed=size)]) as backend:
        result = _evaluate(backend, texts)

    assert len(backend.posts) == 1
    assert len(result.eval_results) == size
    assert [r.eval_id for r in result.eval_results] == [f"eval-{i}" for i in range(size)]
    assert all(r.output == "Passed" for r in result.eval_results)
    assert result.stopped_status_code == status


@pytest.mark.parametrize("size", [1, 3])
def test_500_stop_filling_batch_returns_exact_size_and_stopped_status(size):
    reply = (
        500,
        {
            "status": False,
            "code": "server_error",
            "message": "stopped after grading",
            "completed_results": [_completed(i) for i in range(size)],
            "failed_index": size,
        },
    )
    texts = [f"item-{i}" for i in range(size)]
    with _FakeBackend([reply]) as backend:
        result = _evaluate(backend, texts)

    assert len(backend.posts) == 1
    assert len(result.eval_results) == size
    assert [r.eval_id for r in result.eval_results] == [f"eval-{i}" for i in range(size)]
    assert all(r.output == "Passed" for r in result.eval_results)
    assert result.stopped_status_code == 500


@pytest.mark.parametrize("status", [400, 402, 429, 500])
def test_partial_stop_sets_stopped_status_and_keeps_unrun_row_status(status):
    reply = (
        status,
        {
            "status": False,
            "message": f"stopped with {status}",
            "completed_results": [_completed(0), _completed(1)],
            "failed_index": 2,
        },
    )
    with _FakeBackend([reply]) as backend:
        result = _evaluate(backend, ["a", "b", "c"])

    assert len(backend.posts) == 1
    assert len(result.eval_results) == 3
    assert [r.eval_id for r in result.eval_results[:2]] == ["eval-0", "eval-1"]
    assert result.eval_results[2].output is None
    assert result.eval_results[2].status_code == status
    assert result.stopped_status_code == status


def test_200_and_generic_failure_leave_stopped_status_code_none():
    ok_reply = (
        200,
        {"status": True, "result": [{"evaluations": [_completed(0)]}]},
    )
    with _FakeBackend([ok_reply]) as backend:
        ok_result = _evaluate(backend, ["a"], is_async=False)

    assert len(backend.posts) == 1
    assert len(ok_result.eval_results) == 1
    assert ok_result.eval_results[0].output == "Passed"
    assert ok_result.stopped_status_code is None

    bad_request_reply = (400, {"status": False, "message": "bad input"})
    with _FakeBackend([bad_request_reply]) as backend:
        err_result = _evaluate(backend, ["a"])

    assert len(backend.posts) == 1
    assert len(err_result.eval_results) == 1
    assert err_result.eval_results[0].output is None
    assert err_result.eval_results[0].status_code == 400
    assert err_result.stopped_status_code is None

def test_stream_without_evaluations_does_not_pass():
    result = StreamingEvaluator().evaluate_stream(iter(["answer"]))

    assert not result.passed
    assert result.final_scores == {}


@pytest.mark.parametrize("tokens", [[], [""]], ids=["no_tokens", "empty_token"])
def test_empty_stream_does_not_pass(tokens):
    evaluator = StreamingEvaluator(StreamingConfig(min_chunk_size=0, eval_interval_ms=0))
    evaluator.add_eval("quality", lambda chunk, cumulative: 0.7, threshold=0.7)
    # The same evaluator passes when it has text to score.
    assert evaluator.evaluate_stream(iter(["answer"])).passed

    result = evaluator.evaluate_stream(iter(tokens))

    assert not result.passed
    assert result.chunk_results == []
    assert result.final_scores == {}


@pytest.mark.parametrize("failure", ["exception", "nan"])
def test_a_check_without_a_score_cannot_pass(failure):
    def risk(chunk, cumulative):
        if chunk == "first":
            return 0.0
        if failure == "exception":
            raise RuntimeError("no result")
        return float("nan")

    evaluator = StreamingEvaluator(StreamingConfig(max_chunk_size=1))
    evaluator.add_eval("risk", risk, threshold=0.0, pass_above=False)
    evaluator.add_eval("quality", lambda chunk, cumulative: 1.0)
    result = evaluator.evaluate_stream(iter(["first", "second"]))

    first, second = result.chunk_results
    assert first.all_passed
    assert not second.flags["risk"]
    assert not result.passed

    # The next run starts clean and can pass on genuine scores.
    assert evaluator.evaluate_stream(iter(["first"])).passed


def test_a_raising_safety_check_still_stops_the_default_policy():
    def safety(chunk, cumulative):
        raise RuntimeError("no result")

    evaluator = StreamingEvaluator(StreamingConfig(max_chunk_size=1))
    evaluator.add_eval("safety", safety)
    result = evaluator.evaluate_stream(iter(["first", "second"]))

    assert result.early_stopped
    assert result.stop_reason == EarlyStopReason.SAFETY
    assert result.final_text == "first"
    assert not result.passed


@pytest.mark.parametrize("reason", [EarlyStopReason.THRESHOLD, EarlyStopReason.CUSTOM])
@pytest.mark.parametrize("max_tokens", [None, 2], ids=["no_limit", "at_token_limit"])
def test_stream_policy_stop_fails_despite_passing_average(reason, max_tokens):
    config = StreamingConfig(
        max_chunk_size=1,
        max_tokens=max_tokens,
        stop_on_first_failure=reason == EarlyStopReason.THRESHOLD,
    )
    policy = EarlyStopPolicy()
    if reason == EarlyStopReason.CUSTOM:
        policy.add_custom_check(lambda chunk: None if chunk.all_passed else EarlyStopReason.CUSTOM)
    evaluator = StreamingEvaluator(config, policy)
    evaluator.add_eval("quality", lambda chunk, _: 0.5 if chunk == "low" else 1.0, threshold=0.7)

    result = evaluator.evaluate_stream(iter(["high", "low", "unread"]))

    assert result.score_by_eval["quality"] == [1.0, 0.5]
    assert result.final_scores["quality"] == 0.75
    assert result.early_stopped
    assert result.stop_reason == reason
    assert result.passed is False


def test_token_limit_without_a_policy_stop_can_still_pass():
    evaluator = StreamingEvaluator(StreamingConfig(max_chunk_size=1, max_tokens=2))
    evaluator.add_eval("quality", lambda chunk, _: 0.7 if chunk == "low" else 1.0, threshold=0.7)
    result = evaluator.evaluate_stream(iter(["high", "low", "unread"]))

    assert result.stop_reason == EarlyStopReason.MAX_TOKENS
    assert result.final_scores["quality"] == 0.85
    assert result.passed is True


# A list of test cases is sent as one batch of per-input columns, with the same key
# mapping and value conversion as a dict; a list that cannot be batched is refused
# before anything is posted.


def _success(count: int) -> tuple[int, dict]:
    return 200, {
        "status": True,
        "result": [{"evaluations": [_completed(i) for i in range(count)]}],
    }


def _success_polls(count: int) -> dict[str, list[tuple]]:
    return {
        f"eval-{i}": [_row(f"eval-{i}", "completed", "Passed")]
        for i in range(count)
    }


@pytest.mark.parametrize(
    "cases, columns",
    [
        ([{"text": "a"}], {"text": ["a"]}),
        (
            [{"text": "a", "context": ["x", "y"]}, {"text": "b", "context": ["z"]}],
            {"text": ["a", "b"], "context": [["x", "y"], ["z"]]},
        ),
    ],
)
def test_a_list_of_test_cases_is_posted_once_as_columns(cases, columns):
    with _FakeBackend([_success(len(cases))], polls=_success_polls(len(cases))) as backend:
        result = _evaluator(backend).evaluate(
            eval_templates=EVAL_NAME, inputs=cases, skip_input_mapping=True
        )

    assert len(backend.posts) == 1
    assert backend.posts[0]["inputs"] == columns
    assert len(result.eval_results) == len(cases)


def test_list_case_values_are_serialized_per_case():
    messages = [{"role": "user", "content": "hi"}]
    cases = [{"messages": messages}, {"messages": {"role": "user"}}]
    with _FakeBackend([_success(2)], polls=_success_polls(2)) as backend:
        _evaluator(backend).evaluate(
            eval_templates=EVAL_NAME, inputs=cases, skip_input_mapping=True
        )

    assert backend.posts[0]["inputs"] == {
        "messages": [json.dumps(messages), json.dumps({"role": "user"})]
    }


def test_a_list_of_test_cases_gets_registry_key_mapping(monkeypatch):
    import fi.evals.core.cloud_registry as cloud_registry

    seen = []

    def fake_map(name, user_inputs, **_kwargs):
        seen.append((name, user_inputs))
        return {"response": user_inputs["output"]}

    monkeypatch.setattr(cloud_registry, "map_inputs_to_backend", fake_map)
    cases = [{"output": "a", "extra": "x"}, {"output": "b", "extra": "y"}]
    with _FakeBackend([_success(2)], polls=_success_polls(2)) as backend:
        _evaluator(backend).evaluate(eval_templates=EVAL_NAME, inputs=cases)

    assert seen == [(EVAL_NAME, {"output": ["a", "b"], "extra": ["x", "y"]})]
    assert backend.posts[0]["inputs"] == {"response": ["a", "b"]}


@pytest.mark.parametrize(
    "cases, error",
    [
        ([], ValueError),
        ([{}], ValueError),
        ([{"text": "a"}, "b"], TypeError),
        ([{"text": "a"}, {"output": "b"}], ValueError),
        ([{"text": "a"}, {"text": ["b"]}], TypeError),
        ([{"text": "a"}, {"text": None}], TypeError),
    ],
)
def test_a_list_that_cannot_be_batched_is_refused_before_posting(cases, error):
    with _FakeBackend([_success(1)]) as backend:
        with pytest.raises(error):
            _evaluator(backend).evaluate(
                eval_templates=EVAL_NAME, inputs=cases, skip_input_mapping=True
            )

    assert backend.posts == []


def test_a_partial_denial_of_a_list_keeps_one_row_per_case():
    cases = [{"text": "a"}, {"text": "b"}, {"text": "c"}]
    with _FakeBackend([_denial(429, completed=2)]) as backend:
        result = _evaluator(backend).evaluate(
            eval_templates=EVAL_NAME, inputs=cases, skip_input_mapping=True
        )

    assert len(backend.posts) == 1
    assert len(result.eval_results) == 3
    assert [r.output for r in result.eval_results[:2]] == ["Passed", "Passed"]
    assert result.eval_results[2].output is None
    assert result.eval_results[2].status_code == 429


# `fi run` sends a data file's test cases as one list. A case set the evaluator
# refuses to batch produced no rows, so the run must fail rather than exit 0.

CASE_SENTINEL = "case-value-sentinel-7f3a"


def _run_cli(monkeypatch, tmp_path, backend: _FakeBackend, cases: list, *flags: str, runner=None):
    import fi.evals.core.cloud_registry as cloud_registry
    import typer
    from typer.testing import CliRunner

    from fi.cli.commands.run import run

    monkeypatch.setenv("FI_API_KEY", "synthetic-api-key")
    monkeypatch.setenv("FI_SECRET_KEY", "synthetic-secret-key")
    monkeypatch.setenv("FI_BASE_URL", backend.url)
    monkeypatch.setattr(
        cloud_registry, "map_inputs_to_backend", lambda name, user_inputs, **_: user_inputs
    )
    data = tmp_path / "cases.json"
    data.write_text(json.dumps(cases))
    app = typer.Typer()
    app.command()(run)
    return (runner or CliRunner()).invoke(
        app,
        ["-e", EVAL_NAME, "-d", str(data), "--no-save", *flags],
        catch_exceptions=False,
    )


@pytest.mark.parametrize("flags", [()], ids=["default"])
@pytest.mark.parametrize(
    "cases",
    [
        [{"text": CASE_SENTINEL}, {"output": "b"}],
        [{"text": CASE_SENTINEL}, {"text": ["b"]}],
        [{"text": CASE_SENTINEL}, "b"],
    ],
    ids=["different_inputs", "mixed_value_types", "not_a_dict"],
)
def test_cli_run_fails_on_a_case_set_that_cannot_be_batched(monkeypatch, tmp_path, cases, flags):
    from fi.cli.assertions import ExitCode

    with _FakeBackend([_success(len(cases))]) as backend:
        result = _run_cli(monkeypatch, tmp_path, backend, cases, *flags)

    assert backend.posts == []
    assert result.exit_code == ExitCode.EVALUATION_ERROR
    assert EVAL_NAME in result.output
    assert "batch" in result.output
    assert CASE_SENTINEL not in result.output
    assert "synthetic-api-key" not in result.output
    assert "synthetic-secret-key" not in result.output


def test_cli_run_posts_a_batchable_case_set_once_and_exits_zero(monkeypatch, tmp_path):
    # Control: the same CLI path with a case set that can be batched.
    monkeypatch.setattr("fi.evals.evaluator.time.sleep", lambda *_: None)
    cases = [{"text": "a"}, {"text": "b"}]
    with _FakeBackend([_success(len(cases))], polls=_success_polls(len(cases))) as backend:
        result = _run_cli(monkeypatch, tmp_path, backend, cases, "-q")

    assert result.exit_code == 0
    assert len(backend.posts) == 1
    assert backend.posts[0]["inputs"] == {"text": ["a", "b"]}


def _separate_stderr_runner():
    """A CliRunner that keeps stderr apart from stdout on every Click version."""
    from typer.testing import CliRunner

    try:
        return CliRunner(mix_stderr=False)  # Click < 8.2 mixes by default.
    except TypeError:
        return CliRunner()  # Click >= 8.2 always keeps them apart.


def test_cli_run_quiet_reports_an_evaluation_error_on_stderr_and_fails(monkeypatch, tmp_path):
    from fi.cli.assertions import ExitCode

    failure = "synthetic-evaluation-failure-5c1e"  # One token: Rich wraps on spaces.

    def raising_evaluate(self, *args, **kwargs):
        raise RuntimeError(failure)

    monkeypatch.setattr(Evaluator, "evaluate", raising_evaluate)
    cases = [{"text": "a"}, {"text": "b"}]
    with _FakeBackend([_success(len(cases))]) as backend:
        result = _run_cli(
            monkeypatch, tmp_path, backend, cases, "-q", runner=_separate_stderr_runner()
        )

    assert result.exit_code == ExitCode.EVALUATION_ERROR
    assert failure in result.stderr
    assert EVAL_NAME in result.stderr
    assert result.stdout.count(failure) == len(cases)  # One failed row per case in the report.
    assert "Traceback" not in result.stdout
    assert "Traceback" not in result.stderr
    assert backend.posts == []


def test_cli_run_quiet_json_reports_an_unbatchable_case_set_once_on_stderr(monkeypatch, tmp_path):
    from fi.cli.assertions import ExitCode

    cases = [{"text": CASE_SENTINEL}, {"output": "b"}]
    with _FakeBackend([_success(len(cases))]) as backend:
        result = _run_cli(
            monkeypatch, tmp_path, backend, cases, "-q", "-o", "json",
            runner=_separate_stderr_runner(),
        )

    assert backend.posts == []
    assert result.exit_code == ExitCode.EVALUATION_ERROR
    # stdout carries only the report, with a failed row per case; the error panel is on
    # stderr, once.
    assert [(row["name"], row["output"]) for row in json.loads(result.stdout)] == [
        (EVAL_NAME, None), (EVAL_NAME, None),
    ]
    assert "Evaluation" in result.stderr
    assert "batch" in result.stderr
    assert result.stderr.count(EVAL_NAME) == 1
    assert CASE_SENTINEL not in result.stdout + result.stderr


def test_agent_learn_eval_cli_run_quiet_exits_one_when_an_evaluation_raises(
    monkeypatch, tmp_path, capsys
):
    # Through the agent-learn console script's main(), not only the Typer command.
    import fi.evals.core.cloud_registry as cloud_registry
    from fi.alk.cli import main

    failure = "synthetic-evaluation-failure-9d2b"  # One token: Rich wraps on spaces.

    def raising_evaluate(self, *args, **kwargs):
        raise RuntimeError(failure)

    monkeypatch.setattr(Evaluator, "evaluate", raising_evaluate)
    monkeypatch.setattr(
        cloud_registry, "map_inputs_to_backend", lambda name, user_inputs, **_: user_inputs
    )
    monkeypatch.setenv("FI_API_KEY", "synthetic-api-key")
    monkeypatch.setenv("FI_SECRET_KEY", "synthetic-secret-key")
    data = tmp_path / "cases.json"
    data.write_text(json.dumps([{"text": "a"}, {"text": "b"}]))
    with _FakeBackend([_success(2)]) as backend:
        monkeypatch.setenv("FI_BASE_URL", backend.url)
        exit_code = main(
            ["eval-cli", "run", "-e", EVAL_NAME, "-d", str(data), "--no-save", "--quiet"]
        )

    assert exit_code == 1
    streams = capsys.readouterr()
    assert failure in streams.err
    assert streams.out.count(failure) == 2  # One failed row per case in the report.
    assert backend.posts == []


# ---------------------------------------------------------------------------
# get_eval_result typed HTTP errors, pickle round-trip, and 500 single-decode
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("reply, error, content_type, code", [
    (_not_found(), EvaluationBadRequestError, "application/json", "invalid"),
    (_HTML_400, EvaluationBadRequestError, "text/html", None),
    (
        (404, b"<html><body>Not Found</body></html>", {"Content-Type": "text/html"}),
        EvaluationRefused, "text/html", None,
    ),
    (
        (502, b"<html><body>Bad Gateway</body></html>", {"Content-Type": "text/html"}),
        EvaluationHTTPError, "text/html", None,
    ),
    (
        (500, {"status": False, "code": "server_error", "message": "Server error."}),
        EvaluationHTTPError, "application/json", "server_error",
    ),
], ids=["json-400-not-found", "html-400", "html-404", "html-502", "json-500"])
def test_get_eval_result_raises_the_typed_error_for_an_http_error(
    reply, error, content_type, code
):
    with _FakeBackend([], {"row-0": [reply]}) as backend:
        with pytest.raises(error) as raised:
            _evaluator(backend).get_eval_result("row-0")

    # The submit path's mapping, not a parsed error body.
    assert type(raised.value) is error
    assert isinstance(raised.value, EvaluationHTTPError)
    assert raised.value.status_code == reply[0]
    assert raised.value.content_type == content_type
    assert raised.value.code == code
    assert backend.gets == ["row-0"]


def test_get_eval_result_returns_the_payload_of_a_2xx():
    reply = _row("row-0", "completed", "Passed")
    with _FakeBackend([], {"row-0": [reply]}) as backend:
        payload = _evaluator(backend).get_eval_result("row-0")

    assert payload == reply[1]
    assert backend.gets == ["row-0"]


_BODY_MARKER = "BODY-MARKER-5c1e9a"


@pytest.mark.parametrize("reply", [
    (
        502,
        f"<html><body>{_BODY_MARKER}</body></html>".encode(),
        {"Content-Type": "text/html"},
    ),
    (400, {"status": False, "code": "invalid", "message": _BODY_MARKER, "detail": _BODY_MARKER}),
    (404, {"status": False, "message": _BODY_MARKER, "result": _BODY_MARKER}),
], ids=["html-502", "json-400", "json-404"])
def test_get_eval_result_error_text_never_includes_the_response_body(reply):
    with _FakeBackend([], {"row-0": [reply]}) as backend:
        with pytest.raises(EvaluationHTTPError) as raised:
            _evaluator(backend).get_eval_result("row-0")

    error = raised.value
    assert str(error) == "Could not read the evaluation result"
    assert error.status_code == reply[0]
    assert error.__cause__ is None and error.__context__ is None
    formatted = "".join(
        traceback.format_exception(type(error), error, error.__traceback__)
    )
    for text in (str(error), repr(error), formatted):
        assert _BODY_MARKER not in text
    assert backend.gets == ["row-0"]


@pytest.mark.parametrize("payload", [
    {},
    {
        "status": False,
        "message": "forbidden",
        "completed_results": [_completed(0)],
        "failed_index": 1,
    },
], ids=["plain", "with-completed-results"])
def test_get_eval_result_raises_invalid_auth_for_a_403(payload):
    with _FakeBackend([], {"row-0": [(403, payload)]}) as backend:
        with pytest.raises(InvalidAuthError) as raised:
            _evaluator(backend).get_eval_result("row-0")

    assert type(raised.value) is InvalidAuthError
    assert backend.gets == ["row-0"]


def test_get_eval_result_raises_the_base_http_error_for_a_408():
    reply = (408, {"status": False, "code": "timeout", "message": "Request timed out."})
    with _FakeBackend([], {"row-0": [reply]}) as backend:
        with pytest.raises(EvaluationHTTPError) as raised:
            _evaluator(backend).get_eval_result("row-0")

    assert type(raised.value) is EvaluationHTTPError
    assert raised.value.status_code == 408
    assert raised.value.content_type == "application/json"
    assert raised.value.code == "timeout"
    assert backend.gets == ["row-0"]


@pytest.mark.parametrize("completed", [0, 1], ids=["empty", "one"])
def test_get_eval_result_429_with_completed_results_raises_the_http_error(completed):
    reply = (
        429,
        {
            "status": False,
            "code": "rate_limited",
            "message": "Evaluation rate limit reached.",
            "completed_results": [_completed(i) for i in range(completed)],
            "failed_index": completed,
        },
    )
    with _FakeBackend([], {"row-0": [reply]}) as backend:
        with pytest.raises(EvaluationHTTPError) as raised:
            _evaluator(backend).get_eval_result("row-0")

    assert type(raised.value) is EvaluationRefused
    assert not isinstance(raised.value, EvaluationBatchDenied)
    assert raised.value.status_code == 429
    assert raised.value.content_type == "application/json"
    assert raised.value.code == "rate_limited"
    assert backend.gets == ["row-0"]


def test_get_eval_result_error_body_too_deep_to_decode_still_raises_the_http_error():
    depth = 100_000
    reply = (502, b"[" * depth + b"]" * depth, {"Content-Type": "application/json"})
    with _FakeBackend([], {"row-0": [reply]}) as backend:
        with pytest.raises(EvaluationHTTPError) as raised:
            _evaluator(backend).get_eval_result("row-0")

    assert type(raised.value) is EvaluationHTTPError
    assert raised.value.status_code == 502
    assert raised.value.content_type == "application/json"
    assert raised.value.code is None


def test_500_submission_decodes_json_once_and_handles_deep_body_without_resubmitting(monkeypatch):
    # Case 1: ordinary 500 JSON that does not qualify for no-progress retry is decoded once.
    decode_calls = 0
    real_json = Response.json

    def counting_json(self, *args, **kwargs):
        nonlocal decode_calls
        decode_calls += 1
        return real_json(self, *args, **kwargs)

    monkeypatch.setattr(Response, "json", counting_json)
    reply_500 = (500, {"status": False, "code": "server_error", "message": "Internal error."})
    with _FakeBackend([reply_500]) as backend:
        batch = _evaluate(backend, ["a"], is_async=False)

    assert len(backend.posts) == 1
    assert decode_calls == 1
    row, = batch.eval_results
    assert row.output is None and row.poll_failure == "request_error"

    # Case 2: deeply nested 500 body does not raise RecursionError and is not resubmitted.
    decode_calls = 0
    depth = 100_000
    deep_500 = (500, b"[" * depth + b"]" * depth, {"Content-Type": "application/json"})
    with _FakeBackend([deep_500]) as backend:
        batch = _evaluate(backend, ["a"], is_async=False)

    assert len(backend.posts) == 1
    assert decode_calls == 1
    row, = batch.eval_results
    assert row.output is None and row.poll_failure == "request_error"


@pytest.mark.parametrize("error", [
    EvaluationHTTPError(
        "Could not read the evaluation result",
        status_code=502,
        content_type="text/html",
        code=None,
    ),
    EvaluationRefused(
        "Could not read the evaluation result",
        status_code=429,
        content_type="application/json",
        code="rate_limited",
        server_error_code="RATE_LIMITED",
    ),
    EvaluationBadRequestError(
        "Could not read the evaluation result",
        content_type="application/json",
        code="invalid",
        server_error_code="BAD_REQUEST",
    ),
], ids=["http-error", "refused", "bad-request"])
def test_http_errors_survive_a_pickle_round_trip(error):
    copy = pickle.loads(pickle.dumps(error))

    assert type(copy) is type(error)
    assert str(copy) == str(error)
    assert copy.args == error.args
    assert copy.status_code == error.status_code
    assert copy.content_type == error.content_type
    assert copy.code == error.code
    assert getattr(copy, "server_error_code", None) == getattr(error, "server_error_code", None)
    assert copy.get_error_code() == error.get_error_code()


# ---------------------------------------------------------------------------
# The optional typed failure code (error_code) the server may send for a failed row.
# ---------------------------------------------------------------------------

# The public row fields as serialised before error_code existed, in order.
PUBLIC_ROW_FIELDS = [
    "name", "output", "reason", "runtime", "output_type", "eval_id", "model",
    "error_localizer_enabled", "error_localizer", "skipped_step", "refusal_code",
    "status_code", "status", "error", "usage",
]

# Values that are not a non-empty string: each is ignored (error_code stays None).
UNUSABLE_ERROR_CODES = ["", 123, True, ["JUDGE_TIMEOUT"], {"code": "JUDGE_TIMEOUT"}]


@pytest.mark.parametrize("with_record", [True, False], ids=["record", "no-record"])
def test_failed_polled_row_carries_the_server_error_code(with_record):
    if with_record:
        failed_reply = _row(
            "row-0", "failed", None,
            error_message="Judge model timed out.", error_code="JUDGE_TIMEOUT",
        )
    else:
        failed_reply = (200, {"status": True, "result": {
            "eval_status": "failed", "result": "Judge model timed out.",
            "error_code": "JUDGE_TIMEOUT",
        }})
    polls = {"row-0": [failed_reply], "row-1": [_row("row-1", "completed", "Passed")]}
    with _FakeBackend([_accepted("row-0", "row-1")], polls) as backend:
        result = _evaluate(backend, ["a", "b"])

    assert len(backend.posts) == 1 and backend.gets == ["row-0", "row-1"]
    failed, passed = result.eval_results
    assert (failed.eval_id, failed.output, failed.reason) == ("row-0", None, "Judge model timed out.")
    assert failed.poll_failure == "failed"
    if not with_record:
        # A code on the poll result around a row is not the row's: no record, no code.
        assert failed.error_code is None
        assert list(failed.model_dump()) == PUBLIC_ROW_FIELDS
        return
    assert failed.error_code == "JUDGE_TIMEOUT"
    assert failed.model_dump()["error_code"] == "JUDGE_TIMEOUT"
    assert list(failed.model_dump()) == PUBLIC_ROW_FIELDS + ["error_code"]
    assert "error_code='JUDGE_TIMEOUT'" in repr(failed)
    # The completed row in the same batch has no code.
    assert passed.output == "Passed" and passed.error_code is None
    assert "error_code" not in passed.model_dump()


def test_row_without_an_error_code_serialises_and_compares_as_before():
    polls = {
        "row-0": [_row("row-0", "failed", None, error_message="Worker stopped")],
        "row-1": [_row("row-1", "completed", "Passed")],
    }
    with _FakeBackend([_accepted("row-0", "row-1")], polls) as backend:
        result = _evaluate(backend, ["a", "b"])

    failed, passed = result.eval_results
    assert failed.poll_failure == "failed" and passed.output == "Passed"
    for row in (failed, passed):
        assert row.error_code is None
        assert list(row.model_dump()) == PUBLIC_ROW_FIELDS
        assert "error_code" not in row.model_dump_json()
        assert "error_code" not in repr(row)
    assert [list(row) for row in result.model_dump()["eval_results"]] == [PUBLIC_ROW_FIELDS] * 2
    assert failed == EvalResult(
        name=EVAL_NAME, output=None, reason="Worker stopped", runtime=7,
        output_type="Pass/Fail", eval_id="row-0", model="turing_flash",
    )

    # Built directly: no code means the earlier shape; a code is part of equality.
    bare = EvalResult(name=EVAL_NAME, eval_id="row-0", reason="Worker stopped")
    assert list(bare.model_dump()) == PUBLIC_ROW_FIELDS
    assert bare == EvalResult(**bare.model_dump())
    coded = EvalResult(**bare.model_dump(), error_code="JUDGE_TIMEOUT")
    assert coded.model_dump() == {**bare.model_dump(), "error_code": "JUDGE_TIMEOUT"}
    assert coded != bare and bare != coded


@pytest.mark.parametrize("is_async, sent", [(None, True), (False, False)], ids=["default", "sync"])
@pytest.mark.parametrize("status", [400, 402, 429, 422])
def test_refusal_carries_the_server_error_code(status, is_async, sent):
    body = {"status": False, "message": "quota exhausted", "error_code": "QUOTA_EXHAUSTED"}
    with _FakeBackend([(status, body)]) as backend:
        batch = _evaluate(backend, ["a"], is_async=is_async)

    assert [post["is_async"] for post in backend.posts] == [sent]
    assert backend.gets == []
    row, = batch.eval_results
    assert row.output is None and row.status_code == status
    assert row.poll_failure == "request_error"
    assert row.error_code == "QUOTA_EXHAUSTED"
    assert row.model_dump()["error_code"] == "QUOTA_EXHAUSTED"


def test_blocking_batch_denial_refused_rows_carry_the_server_error_code():
    status, body = _denial(402, completed=1)
    body["error_code"] = "FREE_TIER_LIMIT_REACHED"
    with _FakeBackend([(status, body)]) as backend:
        batch = _evaluate(backend, ["a", "b", "c"], is_async=False)

    assert len(backend.posts) == 1
    completed, *refused = batch.eval_results
    # The item that ran keeps its own (absent) code; the refused items get the denial's.
    assert completed.output == "Passed" and completed.error_code is None
    assert len(refused) == 2
    assert all(row.status_code == 402 and row.poll_failure == "request_error" for row in refused)
    assert [row.error_code for row in refused] == ["FREE_TIER_LIMIT_REACHED"] * 2


@pytest.mark.parametrize("sent, kept", [("ROW_CODE", "ROW_CODE")] + [(v, None) for v in UNUSABLE_ERROR_CODES])
def test_blocking_row_keeps_only_a_non_empty_string_error_code(sent, kept):
    # One blocking reply: a row marked failed (as in the shared fixture) with the
    # code under test, and a passed row that also sends a usable code.
    failed_record = {**_completed(0), "output": "Failed", "failure": True, "error_code": sent}
    passed_record = {**_completed(1), "error_code": "ROW_CODE"}
    reply = (200, {"status": True, "result": [{"evaluations": [failed_record, passed_record]}]})
    with _FakeBackend([reply]) as backend:
        failed, passed = _evaluate(backend, ["a", "b"], is_async=False).eval_results

    assert [post["is_async"] for post in backend.posts] == [False]
    # Both rows are still the server's verdicts.
    assert (failed.eval_id, failed.output, failed.reason) == ("eval-0", "Failed", "finished item 0")
    assert (passed.eval_id, passed.output, passed.reason) == ("eval-1", "Passed", "finished item 1")
    assert failed.poll_failure is passed.poll_failure is None
    # A failed row keeps only a non-empty string code; a passed row never has one.
    assert failed.error_code == kept
    assert passed.error_code is None
    assert "error_code" not in passed.model_dump()


@pytest.mark.parametrize("value", UNUSABLE_ERROR_CODES)
def test_unusable_error_code_is_ignored_on_a_failed_polled_row(value):
    polls = {
        "row-0": [_row("row-0", "failed", None, error_message="Worker stopped", error_code=value)],
        "row-1": [_row("row-1", "completed", "Passed")],
    }
    with _FakeBackend([_accepted("row-0", "row-1")], polls) as backend:
        result = _evaluate(backend, ["a", "b"])

    failed, passed = result.eval_results
    # Still the failed row with its reason, not an "invalid" one.
    assert failed.poll_failure == "failed" and failed.reason == "Worker stopped"
    assert failed.error_code is None
    assert list(failed.model_dump()) == PUBLIC_ROW_FIELDS
    assert passed.output == "Passed"


# The error_code contract shared with the TypeScript SDK (an identical copy of the
# fixture lives in its __tests__/fixtures). Every case runs through evaluate().
CONTRACT_CASES = json.loads(
    (Path(__file__).parent / "fixtures" / "eval_error_code_contract.json").read_text(encoding="utf-8")
)


def test_error_code_contract_fixture_copies_are_byte_identical():
    project_root = Path(__file__).parents[1]
    # An unpacked sdist has PKG-INFO at its root and ships no typescript/ tree; a
    # checkout has typescript/, so a missing TypeScript copy there still fails.
    if (project_root / "PKG-INFO").is_file() and not (project_root / "typescript").exists():
        pytest.skip("an unpacked Python sdist does not include the TypeScript SDK")
    python_copy = Path(__file__).parent / "fixtures" / "eval_error_code_contract.json"
    typescript_copy = (
        project_root / "typescript" / "agent-learning-kit" / "src" / "__tests__"
        / "fixtures" / "eval_error_code_contract.json"
    )
    # Both SDK suites read their own copy; the two hold the same bytes.
    assert python_copy.read_bytes() == typescript_copy.read_bytes()


def _failed_record(**extra) -> dict:
    return {"eval_id": "row-0", "name": EVAL_NAME, "output": None, "error_message": "Worker stopped.", **extra}


def _denied_batch(status: int, **extra) -> dict:
    return {"status": False, "code": "rate_limited" if status == 429 else "FREE_TIER_LIMIT",
            "message": "Evaluation refused by a usage limit.",
            "completed_results": [_completed(0)], "failed_index": 1, **extra}


# Python-only cases in the same shape: further bodies a code is or is not read from.
EXTRA_CONTRACT_CASES = [
    {"name": "refusal_402_empty_code_ignored", "kind": "refusal", "status": 402,
     "body": {"status": False, "message": "refused", "error_code": ""}, "expected_error_code": None},
    {"name": "polled_failed_code_nested_in_denial_ignored", "kind": "polled_failed",
     "body": {"status": True, "result": {"eval_status": "FAILED", "result": _failed_record(
         denial={"code": "FREE_TIER_LIMIT", "error_code": "NESTED_IN_DENIAL"})}},
     "expected_error_code": None},
    {"name": "polled_failed_code_on_the_poll_result_around_the_record_ignored", "kind": "polled_failed",
     "body": {"status": True, "result": {"eval_status": "failed", "error_code": "OUTER_RESULT_CODE",
                                         "result": _failed_record()}},
     "expected_error_code": None},
    {"name": "polled_failed_without_a_record_has_no_code", "kind": "polled_failed",
     "body": {"status": True, "result": {"eval_status": "failed", "result": "Worker stopped.",
                                         "error_code": "OUTER_RESULT_CODE"}},
     "expected_error_code": None},
    {"name": "blocking_failed_row_ignores_its_parent_group_code", "kind": "blocking_row", "status": 200,
     "body": {"status": True, "result": [{"status": "failed", "error_code": "PARENT_GROUP_CODE",
                                          "evaluations": [{**_failed_record(), "status": "failed"}]}]},
     "expected_error_code": None},
    {"name": "batch_denial_429_with_completed_rows_top_level_code_kept", "kind": "batch_denial",
     "status": 429, "body": _denied_batch(429, error_code="RATE_LIMITED"), "expected_error_code": "RATE_LIMITED"},
    {"name": "batch_denial_402_code_nested_in_denial_ignored", "kind": "batch_denial", "status": 402,
     "body": _denied_batch(402, denial={"code": "FREE_TIER_LIMIT", "error_code": "NESTED_IN_DENIAL"}),
     "expected_error_code": None},
]

# A refusal or denial answers the POST, so it is checked with is_async unset and
# False; a polled row needs is_async unset, a blocking row is_async=False.
CONTRACT_MODES = {
    "refusal": [None, False], "batch_denial": [None, False],
    "polled_failed": [None], "blocking_row": [False],
    # An HTTP 200 with status:false answers the POST in either mode; an async
    # acknowledgement only answers the default async submission.
    "refusal_200": [None, False], "ack_refused": [None],
}


@pytest.mark.parametrize("case, is_async", [
    pytest.param(case, is_async, id=f"{source}-{case['name']}-{'default' if is_async is None else 'sync'}")
    for source, cases in (("shared", CONTRACT_CASES), ("python", EXTRA_CONTRACT_CASES))
    for case in cases for is_async in CONTRACT_MODES[case["kind"]]
])
def test_error_code_contract(case, is_async):
    reply = (case.get("status", 200), case["body"])
    expected = case["expected_error_code"]
    if case["kind"] == "polled_failed":
        with _FakeBackend([_accepted("row-0")], {"row-0": [reply]}) as backend:
            row, = _evaluate(backend, ["a"]).eval_results
        assert backend.gets == ["row-0"]
        assert row.poll_failure == "failed" and row.eval_id == "row-0"
        assert row.error_code == expected
        return
    if case["kind"] == "refusal_200":
        # A 200 is not a refusal status: whatever rows come back (none, or one
        # error row), none carries a code.
        with _FakeBackend([reply]) as backend:
            rows = _evaluate(backend, ["a"], is_async=is_async).eval_results
        assert len(backend.posts) == 1 and backend.gets == []
        assert expected is None
        assert [row.error_code for row in rows] == [None] * len(rows)
        return
    if case["kind"] == "ack_refused":
        # The acknowledgement's one entry has no usable eval_id (absent or
        # blank): it is never polled and keeps its own record's code.
        with _FakeBackend([reply]) as backend:
            row, = _evaluate(backend, ["a"]).eval_results
        assert [post["is_async"] for post in backend.posts] == [True] and backend.gets == []
        assert row.eval_id is None and row.output is None and row.poll_failure == "invalid"
        assert row.error_code == expected
        return

    # A batch denial is sent two rows more than it reports completed.
    completed_results = case["body"].get("completed_results")
    completed = len(completed_results) if isinstance(completed_results, list) else 0
    inputs = ["a"] * (completed + 2 if case["kind"] == "batch_denial" else 1)
    with _FakeBackend([reply]) as backend:
        rows = _evaluate(backend, inputs, is_async=is_async).eval_results

    assert len(backend.posts) == 1 and backend.gets == []
    if case["kind"] == "blocking_row":
        row, = rows
        assert row.error_code == expected
        return
    if isinstance(completed_results, list):
        # A partial denial: completed rows keep their own (absent) code, the
        # refused rows get the reply's top-level one.
        assert len(rows) == completed + 2
        assert [row.error_code for row in rows[:completed]] == [None] * completed
        rows = rows[completed:]
    else:
        # A refusal without completed_results refuses the request as one row.
        assert len(rows) == 1
    for row in rows:
        assert row.output is None and row.poll_failure == "request_error"
        assert row.error_code == expected


@pytest.mark.parametrize("value", UNUSABLE_ERROR_CODES)
def test_unusable_error_code_is_ignored_on_a_refusal(value):
    body = {"status": False, "message": "quota exhausted", "error_code": value}
    with _FakeBackend([(402, body)]) as backend:
        row, = _evaluate(backend, ["a"], is_async=False).eval_results

    assert row.status_code == 402 and row.poll_failure == "request_error"
    assert "quota exhausted" in row.reason
    assert row.error_code is None
