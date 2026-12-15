"""TH-10041: a batch refused partway must keep its finished results and not be resent.

The backend (future-agi/future-agi#3798) answers a batch that hits a usage limit
partway with 429 (rate limit) or 402 (usage limit) and a body carrying
``completed_results`` (items that already ran and may be charged) and
``failed_index`` (the first item that did not run). These tests drive the real
``Evaluator.evaluate`` through ``requests`` against a local fake server.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from requests import Response

from fi.evals.errors import EvaluationBatchDenied, InvalidAuthError
from fi.evals.evaluator import EvalResponseHandler, Evaluator
import socket
import requests
from urllib3.exceptions import ConnectTimeoutError, MaxRetryError, NewConnectionError
from fi._alk_internal.api.auth import HttpClient, ResponseHandler
from fi._alk_internal.api.types import HttpMethod, RequestConfig
from fi._alk_internal.utils.errors import DatasetNotFoundError
from fi.evals.streaming import (
    EarlyStopPolicy,
    EarlyStopReason,
    StreamingConfig,
    StreamingEvaluator,
)
from fi._alk_internal.utils.errors import DatasetNotFoundError, EvaluationBatchDenied, MissingAuthError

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
    """Serves a scripted reply per POST to the eval route; repeats the last one."""

    def __init__(self, replies: list[tuple]) -> None:
        self.replies = replies
        self.posts: list[dict] = []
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

            def _send(self, status: int, payload: dict, headers: dict | None = None) -> None:
                data = json.dumps(payload).encode()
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


def _evaluate(backend: _FakeBackend, texts: list[str]):
    evaluator = Evaluator(
        fi_api_key="synthetic-api-key",
        fi_secret_key="synthetic-secret-key",
        fi_base_url=backend.url,
        timeout=10,
    )
    return evaluator.evaluate(
        eval_templates=EVAL_NAME,
        inputs={"text": texts},
        skip_input_mapping=True,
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
    assert result.eval_results[0].status_code == 429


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


def test_a_400_is_sent_once():
    reply = (400, {"status": False, "message": "bad input"})
    with _FakeBackend([reply]) as backend:
        result = _evaluate(backend, ["a"])

    assert len(backend.posts) == 1
    assert len(result.eval_results) == 1
    assert result.eval_results[0].output is None
    assert "400 Bad Request" in result.eval_results[0].reason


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


def test_a_500_with_an_empty_list_is_not_resent():
    reply = (
        500,
        {
            "status": False,
            "code": "server_error",
            "message": "Failed to run standalone eval",
            "completed_results": [],
            "failed_index": 0,
        },
    )
    with _FakeBackend([reply]) as backend:
        result = _evaluate(backend, ["a", "b"])

    assert len(backend.posts) == 1
    assert len(result.eval_results) == 1
    assert result.eval_results[0].output is None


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
        result = _evaluate(backend, ["a"])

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
        result = _evaluate(backend, ["a"])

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
        ok_result = _evaluate(backend, ["a"])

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


# Streaming evaluator: a pass needs scoring evidence.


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
    evaluator.add_eval("quality", lambda chunk, _: 0.5 if chunk == "low" else 1.0, threshold=0.7)
    result = evaluator.evaluate_stream(iter(["high", "low", "unread"]))

    assert result.stop_reason == EarlyStopReason.MAX_TOKENS
    assert result.final_scores["quality"] == 0.75
    assert result.passed is True


# A list of test cases is sent as one batch of per-input columns, with the same key
# mapping and value conversion as a dict; a list that cannot be batched is refused
# before anything is posted.


def _success(count: int) -> tuple[int, dict]:
    return 200, {
        "status": True,
        "result": [{"evaluations": [_completed(i) for i in range(count)]}],
    }


def _evaluator(backend: _FakeBackend) -> Evaluator:
    return Evaluator(
        fi_api_key="synthetic-api-key",
        fi_secret_key="synthetic-secret-key",
        fi_base_url=backend.url,
        timeout=10,
    )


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
    with _FakeBackend([_success(len(cases))]) as backend:
        result = _evaluator(backend).evaluate(
            eval_templates=EVAL_NAME, inputs=cases, skip_input_mapping=True
        )

    assert len(backend.posts) == 1
    assert backend.posts[0]["inputs"] == columns
    assert len(result.eval_results) == len(cases)


def test_list_case_values_are_serialized_per_case():
    messages = [{"role": "user", "content": "hi"}]
    cases = [{"messages": messages}, {"messages": {"role": "user"}}]
    with _FakeBackend([_success(2)]) as backend:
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
    with _FakeBackend([_success(2)]) as backend:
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
    cases = [{"text": "a"}, {"text": "b"}]
    with _FakeBackend([_success(len(cases))]) as backend:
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
    assert failure not in result.stdout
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
    # stdout carries only the (empty) report; the error panel is on stderr, once.
    assert json.loads(result.stdout) == []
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
    assert failure not in streams.out
    assert backend.posts == []
