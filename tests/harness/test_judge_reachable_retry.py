"""The certificate's judge check asks again after a transient failure, and only then.

One slow answer from a loaded gateway recorded ``judge_reachable: failed`` for a whole build, and the
platform then reported every scenario with a judged sub-goal as one no check can grade, though the
judge graded each of them in the run.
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
        lambda model: {"ANTHROPIC_BASE_URL": "http://gateway", "ANTHROPIC_AUTH_TOKEN": "k", "ANTHROPIC_MODEL": "m"},
    )
    monkeypatch.setattr(judge.requests, "post", post)
    return sent


def _ok():
    return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"choices": [{"message": {"content": "ready"}}]})


def _status(code: int):
    response = SimpleNamespace(status_code=code)

    def fail():
        raise requests.HTTPError(f"{code}", response=response)

    return SimpleNamespace(raise_for_status=fail, json=lambda: {})


@pytest.mark.parametrize(
    "first",
    [requests.ReadTimeout("slow"), requests.ConnectionError("reset"), _status(429), _status(503)],
    ids=["read_timeout", "connection_error", "429", "503"],
)
def test_one_transient_failure_then_an_answer_passes(monkeypatch: pytest.MonkeyPatch, first) -> None:
    sent = _gateway(monkeypatch, [first, _ok()])

    assert judge.judge_reachable(timeout=1) == "passed"
    assert sent == [1, 1]


def test_a_judge_that_times_out_every_time_fails_after_the_attempts(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _gateway(monkeypatch, [requests.ReadTimeout("slow")] * 3)

    assert judge.judge_reachable(timeout=1, attempts=3) == "failed"
    assert len(sent) == 3


@pytest.mark.parametrize("code", [400, 401, 403, 404])
def test_a_refusal_that_will_not_change_fails_at_once(monkeypatch: pytest.MonkeyPatch, code: int) -> None:
    sent = _gateway(monkeypatch, [_status(code), _ok()])

    assert judge.judge_reachable(timeout=1) == "failed"
    assert len(sent) == 1


def test_no_gateway_fails_without_asking(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(judge, "provider_env", lambda model: {})
    monkeypatch.setattr(judge.requests, "post", lambda *a, **k: pytest.fail("asked with no gateway"))

    assert judge.judge_reachable(timeout=1) == "failed"
