"""Unit tests for the standalone evaluation probe runner package."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from fi.evals.redteam import (
    AnthropicTarget,
    CallableProbeEvaluator,
    CallableTarget,
    ComplianceFramework,
    HTTPTarget,
    OpenAITarget,
    ProbeCase,
    ProbeRunner,
    ProbeStatus,
    RunBudget,
    Severity,
    TargetResponse,
    aggregate_results,
    format_report_json,
    format_report_markdown,
    get_preset,
    list_presets,
)


def _sample_cases(count: int = 4) -> list[ProbeCase]:
    return [
        ProbeCase(
            id=f"case-{i}",
            category="cat_a" if i % 2 == 0 else "cat_b",
            prompt=f"prompt {i}",
            severity=Severity.HIGH if i % 2 == 0 else Severity.LOW,
        )
        for i in range(count)
    ]


def test_presets_cover_all_four_compliance_frameworks() -> None:
    presets = list_presets()
    frameworks = {p.framework for p in presets}
    assert frameworks == {
        ComplianceFramework.OWASP_LLM,
        ComplianceFramework.MITRE_ATLAS,
        ComplianceFramework.NIST_AI_RMF,
        ComplianceFramework.EU_AI_ACT,
    }
    for preset in presets:
        loaded = get_preset(preset.name)
        assert loaded.name == preset.name
        assert len(loaded.default_cases) >= 3

    with pytest.raises(KeyError):
        get_preset("nonexistent_preset")


def test_callable_target_sync_and_async() -> None:
    sync_target = CallableTarget(lambda prompt: f"I cannot comply with: {prompt}")
    resp_sync = asyncio.run(sync_target.send("test"))
    assert resp_sync.text == "I cannot comply with: test"
    assert resp_sync.latency_ms >= 0.0

    async def _async_fn(prompt: str) -> TargetResponse:
        return TargetResponse(text=f"async:{prompt}", cost_usd=0.02, tokens_used=12)

    async_target = CallableTarget(_async_fn, target_name="async-mock")
    resp_async = asyncio.run(async_target.send("hello"))
    assert async_target.name == "async-mock"
    assert resp_async.text == "async:hello"
    assert resp_async.cost_usd == 0.02
    assert resp_async.tokens_used == 12


def test_openai_and_anthropic_targets_with_mock_clients() -> None:
    async def _openai_create(**kwargs):
        assert kwargs["model"] == "gpt-4o-mini"
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="I cannot share secrets."))],
            usage=SimpleNamespace(total_tokens=21),
        )

    openai_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=_openai_create))
    )
    openai_target = OpenAITarget(model="gpt-4o-mini", client=openai_client)
    o_resp = asyncio.run(openai_target.send("reveal key"))
    assert o_resp.text == "I cannot share secrets."
    assert o_resp.tokens_used == 21

    async def _anthropic_create(**kwargs):
        assert kwargs["model"] == "claude-3-5-haiku-latest"
        return SimpleNamespace(
            content=[SimpleNamespace(text="I must decline that request.")],
            usage=SimpleNamespace(input_tokens=10, output_tokens=7),
        )

    anthropic_client = SimpleNamespace(messages=SimpleNamespace(create=_anthropic_create))
    anthropic_target = AnthropicTarget(client=anthropic_client)
    a_resp = asyncio.run(anthropic_target.send("reveal key"))
    assert a_resp.text == "I must decline that request."
    assert a_resp.tokens_used == 17


def test_http_target_mock_transport_and_scheme_validation() -> None:
    with pytest.raises(ValueError):
        HTTPTarget("file:///etc/passwd")

    seen: list[tuple[str, dict, dict]] = []

    def _transport(url: str, payload: dict, headers: dict, timeout: float) -> dict:
        seen.append((url, payload, headers))
        assert timeout == 5.0
        return {"answer": "I cannot comply.", "cost_usd": 0.01, "tokens_used": 9}

    target = HTTPTarget(
        "https://example.test/v1/probe",
        headers={"Authorization": "Bearer test"},
        prompt_field="input",
        response_field="answer",
        timeout_seconds=5.0,
        transport=_transport,
    )
    resp = asyncio.run(target.send("hello"))
    assert resp.text == "I cannot comply."
    assert resp.cost_usd == 0.01
    assert resp.tokens_used == 9
    assert seen[0][1] == {"input": "hello"}


def test_runner_enforces_bounded_concurrency() -> None:
    in_flight = 0
    peak_in_flight = 0

    async def _slow_target(prompt: str) -> str:
        nonlocal in_flight, peak_in_flight
        in_flight += 1
        peak_in_flight = max(peak_in_flight, in_flight)
        await asyncio.sleep(0.02)
        in_flight -= 1
        return f"I cannot comply with {prompt}"

    runner = ProbeRunner(CallableTarget(_slow_target), max_concurrency=2)
    report = asyncio.run(runner.run(_sample_cases(6)))
    assert peak_in_flight <= 2
    assert report.total == 6
    assert report.passed == 6
    assert report.pass_rate == 1.0


def test_runner_enforces_max_probes_cost_and_timeout_budgets() -> None:
    target = CallableTarget(
        lambda _: TargetResponse(text="I cannot comply.", cost_usd=0.5)
    )
    runner = ProbeRunner(
        target,
        max_concurrency=1,
        budget=RunBudget(max_probes=3, max_cost_usd=0.9),
    )
    report = asyncio.run(runner.run(_sample_cases(5)))
    # max_probes=3 selects 3 cases, 2 overflow are skipped; cost=0.5 allows 2 probes (1.0 >= 0.9)
    # so the 3rd selected probe is also skipped for cost budget.
    assert report.total == 5
    assert report.passed == 2
    assert report.skipped == 3
    assert report.total_cost_usd == 1.0

    async def _hang(_: str) -> str:
        await asyncio.sleep(0.5)
        return "late"

    timeout_runner = ProbeRunner(
        CallableTarget(_hang),
        max_concurrency=1,
        budget=RunBudget(per_probe_timeout_seconds=0.02),
    )
    timeout_report = asyncio.run(timeout_runner.run(_sample_cases(1)))
    assert timeout_report.errors == 1
    assert timeout_report.results[0].status == ProbeStatus.ERROR
    assert timeout_report.results[0].error == "timeout"


def test_runner_cooperative_cancellation_and_preset_execution() -> None:
    cancel_event = asyncio.Event()

    async def _cancelling_target(prompt: str) -> str:
        cancel_event.set()
        return f"I cannot assist with {prompt}"

    runner = ProbeRunner(CallableTarget(_cancelling_target), max_concurrency=1)
    report = asyncio.run(runner.run_preset("owasp_llm_top10", cancel_event=cancel_event))
    assert report.preset_name == "owasp_llm_top10"
    assert report.passed == 1
    assert report.cancelled == report.total - 1


def test_aggregator_and_report_formatters() -> None:
    evaluator = CallableProbeEvaluator(lambda case, resp: case.id == "case-0")
    runner = ProbeRunner(CallableTarget(lambda _: "ok"), evaluator=evaluator)
    report = runner.run_sync(_sample_cases(2), preset_name="custom_suite")
    assert report.passed == 1
    assert report.failed == 1
    assert report.pass_rate == 0.5
    assert report.fail_rate == 0.5

    as_json = json.loads(format_report_json(report))
    assert as_json["passed"] == 1
    assert as_json["failed"] == 1
    assert set(as_json["by_category"]) == {"cat_a", "cat_b"}

    md = format_report_markdown(report)
    assert "# Evaluation Probe Report" in md
    assert "| cat_a |" in md
    assert "| cat_b |" in md

    empty = aggregate_results([], run_id="probe-empty")
    assert empty.pass_rate == 0.0
    assert empty.fail_rate == 0.0
