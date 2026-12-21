"""The certificate's judge check asks again after a transient failure, and only then.

A single slow or refused answer must not record ``judge_reachable: failed`` for a whole certificate: a
timeout, a dropped connection, a 429 or a 5xx is asked again after a pause (the server's ``Retry-After``
when it sent one); a refusal that will not change, or an answer with nothing in it, fails at once.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
import requests

from fi.alk.harness import judge


def _gateway(monkeypatch: pytest.MonkeyPatch, answers: list) -> list:
    sent: list = []

    def post(url, *, headers, json, timeout):
        sent.append(timeout)
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(
        judge,
        "provider_env",
        lambda model: {
            "ANTHROPIC_BASE_URL": "http://gateway",
            "ANTHROPIC_AUTH_TOKEN": "k",
            "ANTHROPIC_MODEL": "m",
        },
    )
    monkeypatch.setattr(judge.requests, "post", post)
    monkeypatch.setattr(
        judge, "_sleep", lambda seconds: sent.append(("slept", seconds))
    )
    return sent


def _asked(sent: list) -> list:
    return [item for item in sent if not isinstance(item, tuple)]


def _pauses(sent: list) -> list:
    return [item[1] for item in sent if isinstance(item, tuple)]


def _ok():
    return SimpleNamespace(
        raise_for_status=lambda: None,
        json=lambda: {"choices": [{"message": {"content": "ready"}}]},
    )


def _status(code: int, headers: dict | None = None):
    response = SimpleNamespace(status_code=code, headers=headers or {})

    def fail():
        raise requests.HTTPError(f"{code}", response=response)

    return SimpleNamespace(raise_for_status=fail, json=lambda: {})


@pytest.mark.parametrize(
    "first",
    [
        requests.ReadTimeout("slow"),
        requests.ConnectionError("reset"),
        _status(429),
        _status(503),
    ],
    ids=["read_timeout", "connection_error", "429", "503"],
)
def test_one_transient_failure_then_an_answer_passes(
    monkeypatch: pytest.MonkeyPatch, first
) -> None:
    sent = _gateway(monkeypatch, [first, _ok()])

    assert judge.judge_reachable(timeout=1) == "passed"
    assert _asked(sent) == [1, 1]
    assert (
        len(_pauses(sent)) == 1
        and 0 <= _pauses(sent)[0] <= judge._REACHABLE_MAX_BACKOFF_SECONDS
    )


def test_a_judge_that_times_out_every_time_fails_after_the_attempts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = _gateway(monkeypatch, [requests.ReadTimeout("slow")] * 3)

    assert judge.judge_reachable(timeout=1, attempts=3) == "failed"
    assert len(_asked(sent)) == 3
    assert len(_pauses(sent)) == 2  # a pause between attempts, none after the last


@pytest.mark.parametrize("code", [400, 401, 403, 404])
def test_a_refusal_that_will_not_change_fails_at_once(
    monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    sent = _gateway(monkeypatch, [_status(code), _ok()])

    assert judge.judge_reachable(timeout=1) == "failed"
    assert len(_asked(sent)) == 1
    assert _pauses(sent) == []


def test_no_gateway_fails_without_asking(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(judge, "provider_env", lambda model: {})
    monkeypatch.setattr(
        judge.requests, "post", lambda *a, **k: pytest.fail("asked with no gateway")
    )

    assert judge.judge_reachable(timeout=1) == "failed"


@pytest.mark.parametrize(
    ("retry_after", "paused"), [("2", 2.0), ("600", 8.0)], ids=["honoured", "capped"]
)
def test_a_429_waits_for_the_servers_retry_after(
    monkeypatch: pytest.MonkeyPatch, retry_after: str, paused: float
) -> None:
    sent = _gateway(monkeypatch, [_status(429, {"retry-after": retry_after}), _ok()])

    assert judge.judge_reachable(timeout=1) == "passed"
    assert _pauses(sent) == [paused]


def test_an_answer_with_no_choices_fails_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    empty = SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"choices": []})
    sent = _gateway(monkeypatch, [empty, _ok()])

    assert judge.judge_reachable(timeout=1) == "failed"
    assert len(_asked(sent)) == 1


def test_default_reachability_check_uses_60s_timeout_for_three_attempts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert judge._REACHABLE_TIMEOUT_SECONDS == 60
    assert judge._REACHABLE_ATTEMPTS == 3

    sent = _gateway(monkeypatch, [requests.ReadTimeout("slow")] * 3)

    assert judge.judge_reachable() == "failed"
    assert _asked(sent) == [60, 60, 60]
    assert len(_pauses(sent)) == 2
