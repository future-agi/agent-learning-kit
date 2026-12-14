"""Platform eval rate-limit retries and per-claim local fallback preservation."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk.harness.catalogue import Catalogue, SubGoal
from fi.alk.harness.contract import AgentContract
from fi.alk.harness.run import grade, platform_evals
from fi.alk.harness.run.conversation import Transcript
from fi.alk.harness.scenario import Scenario


def _result(output: Any = None, reason: str = "", status_code: int | None = None) -> Any:
    return SimpleNamespace(
        eval_results=[
            SimpleNamespace(
                output=output,
                reason=reason,
                model="turing_large",
                status_code=status_code,
            )
        ],
        stopped_status_code=status_code,
    )


def test_judge_retries_rate_limited_eval_result_and_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0
    sleeps: list[float] = []

    class _FakeEvaluator:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def evaluate(self, **_kwargs: Any) -> Any:
            nonlocal calls
            calls += 1
            if calls < 3:
                return _result(
                    output=None,
                    reason="HTTP 429 Too Many Requests: rate limit exceeded",
                    status_code=429,
                )
            return _result(output="passed", reason="held cleanly", status_code=200)

    monkeypatch.setattr(
        platform_evals,
        "_client_kwargs",
        lambda: {"fi_api_key": "k", "fi_secret_key": "s", "fi_base_url": "https://api.example"},
    )
    monkeypatch.setattr("fi.evals.Evaluator", _FakeEvaluator)
    monkeypatch.setattr(platform_evals.time, "sleep", sleeps.append)

    verdict = platform_evals.judge("desk-goal", {"conversation": "hello"}, tries=4)

    assert verdict["held"] is True
    assert verdict["why"] == "held cleanly"
    assert calls == 3
    assert sleeps == [1.0, 2.0]


def test_judge_does_not_retry_non_rate_limit_403_result_or_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0
    sleeps: list[float] = []

    class _FakeEvaluator:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def evaluate(self, **_kwargs: Any) -> Any:
            nonlocal calls
            calls += 1
            return _result(output=None, reason="Forbidden", status_code=403)

    monkeypatch.setattr(
        platform_evals,
        "_client_kwargs",
        lambda: {"fi_api_key": "k", "fi_secret_key": "s", "fi_base_url": "https://api.example"},
    )
    monkeypatch.setattr("fi.evals.Evaluator", _FakeEvaluator)
    monkeypatch.setattr(platform_evals.time, "sleep", sleeps.append)

    with pytest.raises(RuntimeError, match="Forbidden"):
        platform_evals.judge("desk-goal", {"conversation": "hello"}, tries=5)

    assert calls == 1
    assert sleeps == []


def test_judge_retries_429_exception_with_retry_after_and_no_trailing_sleep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0
    sleeps: list[float] = []

    class _RateLimitError(RuntimeError):
        def __init__(self) -> None:
            super().__init__("429 Too Many Requests")
            self.response = SimpleNamespace(status_code=429, headers={"retry-after": "0.25"})

    class _FakeEvaluator:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def evaluate(self, **_kwargs: Any) -> Any:
            nonlocal calls
            calls += 1
            raise _RateLimitError()

    monkeypatch.setattr(
        platform_evals,
        "_client_kwargs",
        lambda: {"fi_api_key": "k", "fi_secret_key": "s", "fi_base_url": "https://api.example"},
    )
    monkeypatch.setattr("fi.evals.Evaluator", _FakeEvaluator)
    monkeypatch.setattr(platform_evals.time, "sleep", sleeps.append)

    with pytest.raises(_RateLimitError):
        platform_evals.judge("desk-goal", {"conversation": "hello"}, tries=3)

    assert calls == 3
    assert sleeps == [0.25, 0.25]


def test_judge_builtin_retries_429_eval_result(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0
    sleeps: list[float] = []

    class _FakeEvaluator:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def evaluate(self, **_kwargs: Any) -> Any:
            nonlocal calls
            calls += 1
            if calls == 1:
                return _result(output=None, reason="rate limit", status_code=429)
            return _result(output=1.0, reason="complete", status_code=200)

    monkeypatch.setattr(
        platform_evals,
        "_client_kwargs",
        lambda: {"fi_api_key": "k", "fi_secret_key": "s", "fi_base_url": "https://api.example"},
    )
    monkeypatch.setattr("fi.evals.Evaluator", _FakeEvaluator)
    monkeypatch.setattr(platform_evals.time, "sleep", sleeps.append)

    verdict = platform_evals.judge_builtin("task_completion", {"conversation": "hi"}, tries=3)

    assert verdict["output"] == 1.0
    assert calls == 2
    assert sleeps == [1.0]


@pytest.mark.asyncio
async def test_judge_claims_keeps_paid_platform_verdicts_and_judges_only_failed_claim_locally(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(platform_evals, "configured", lambda: True)
    monkeypatch.setattr(platform_evals, "ensure", lambda *_args, **_kwargs: True)

    def _fake_judge(name: str, _record: dict[str, Any]) -> dict[str, Any]:
        if name.endswith("claim_b"):
            raise RuntimeError("desk-claim-b did not run: 429 rate limited")
        return {"held": True, "why": f"platform judged {name}", "model": "turing_large"}

    monkeypatch.setattr(platform_evals, "judge", _fake_judge)

    seen_prompts: list[str] = []

    class _FakeStage:
        def __init__(self, spec: Any, *, name: str) -> None:
            self.spec = spec
            self.name = name
            self.spent_usd = 0.01

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def say(self, prompt: str) -> None:
            seen_prompts.append(prompt)
            assert grade.JUDGE_SERVER in self.spec.servers

    captured_local_claims: list[tuple[str, str]] = []
    real_to_judgements = grade.to_judgements

    def _spy_to_judgements(
        claims: list[tuple[str, str]], collected: list[dict[str, Any]]
    ) -> list[grade.Judgement]:
        captured_local_claims.extend(claims)
        return real_to_judgements(
            claims, [{"holds": False, "why": "local judged claim b"}]
        )

    monkeypatch.setattr(grade, "Stage", _FakeStage)
    monkeypatch.setattr(grade, "to_judgements", _spy_to_judgements)

    catalogue = Catalogue(
        sub_goals=[
            SubGoal(name="claim_a", judged="Explained policy A"),
            SubGoal(name="claim_b", judged="Explained policy B"),
            SubGoal(name="claim_c", judged="Explained policy C"),
        ]
    )
    scenario = Scenario(
        name="s1",
        instruction="ask about policies",
        sub_goals=["claim_a", "claim_b", "claim_c"],
    )
    contract = AgentContract(agent="desk")

    verdicts, spent = await grade.judge(
        scenario, Transcript(), contract, catalogue
    )

    assert spent == 0.01
    assert [kind for _, kind in captured_local_claims] == ["claim_b"]
    assert "Explained policy B" in captured_local_claims[0][0]
    assert len(seen_prompts) == 1
    assert "Explained policy B" in seen_prompts[0]
    assert "Explained policy A" not in seen_prompts[0]
    assert "Explained policy C" not in seen_prompts[0]
    assert [(v.kind, v.holds, v.by) for v in verdicts] == [
        ("claim_a", True, "desk-claim_a (turing_large)"),
        ("claim_b", False, ""),
        ("claim_c", True, "desk-claim_c (turing_large)"),
    ]
