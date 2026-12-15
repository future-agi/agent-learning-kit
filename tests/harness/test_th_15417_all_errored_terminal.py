from __future__ import annotations

import asyncio
import dataclasses
from typing import Any

from test_hosted_entrypoint import FakeScenario, FakeSubGoal, _build_harness

from fi.alk.harness import hosted_entrypoint as he
from fi.alk.harness.hosted_scheduler import CallAborted


class _ErroredCallRunner:
    async def run(self, *args: Any, **kwargs: Any) -> Any:
        del args, kwargs
        raise CallAborted(
            "vapi_target_id_unavailable: missing assistant_id",
            code="vapi_target_id_unavailable",
        )


def test_run_job_fails_when_only_trial_receipt_errored() -> None:
    harness = _build_harness(
        scenarios=[FakeScenario("s1", "id-1", [])],
    )
    deps = dataclasses.replace(
        harness.deps,
        build_call_runner=lambda *args, **kwargs: _ErroredCallRunner(),
    )
    asyncio.run(
        he.run_job(harness.job_path, harness.source, harness.output, deps=deps)
    )
    terminals = harness.transport.terminal_events()
    assert len(terminals) == 1
    payload = terminals[0]["payload"]
    assert payload["stage"] == he.HarnessStage.FAILED.value
    assert payload["failure"]["code"] == "vapi_target_id_unavailable"


class _MixedCallRunner:
    def __init__(self, delegate: Any, *, errored_key: str) -> None:
        self._delegate = delegate
        self._errored_key = errored_key

    async def run(self, scenario: Any, runtime: Any) -> Any:
        if scenario.scenario_key == self._errored_key:
            raise CallAborted(
                "vapi_target_id_unavailable: missing assistant_id",
                code="vapi_target_id_unavailable",
            )
        return await self._delegate.run(scenario, runtime)


def test_run_job_completes_when_one_trial_passed_and_one_errored() -> None:
    harness = _build_harness(
        scenarios=[
            FakeScenario("s1", "id-1", [FakeSubGoal("holds", True)]),
            FakeScenario("s2", "id-2", [FakeSubGoal("holds", True)]),
        ],
    )
    default_builder = harness.deps.build_call_runner
    deps = dataclasses.replace(
        harness.deps,
        build_call_runner=lambda *args, **kwargs: _MixedCallRunner(
            default_builder(*args, **kwargs), errored_key="s2"
        ),
    )
    asyncio.run(
        he.run_job(harness.job_path, harness.source, harness.output, deps=deps)
    )
    terminals = harness.transport.terminal_events()
    assert len(terminals) == 1
    payload = terminals[0]["payload"]
    assert payload["stage"] == he.HarnessStage.COMPLETED.value
    assert payload["scenario_counts"]["passed"] == 1
    assert payload["scenario_counts"]["errored"] == 1
