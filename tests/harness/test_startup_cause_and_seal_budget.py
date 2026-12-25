"""Regression tests for startup failure causes and cancel-seal delivery budget."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from fi.alk.harness import hosted_scheduler as hs
from fi.alk.harness.job import FailureCause, FailureDomain, HarnessFailure, HarnessStage
from fi.alk.harness.outbound import TerminalEventFailure
from fi.alk.harness.process_runtime import (
    EnvironmentRuntime,
    RuntimeState,
    _poll_runtime_health,
)


def _dummy_manifest(readiness: tuple[object, ...] = ()) -> SimpleNamespace:
    return SimpleNamespace(
        readiness=readiness,
        capabilities={},
        processes=(),
        runtime=SimpleNamespace(control_service="agent"),
    )


def _dummy_runtime() -> EnvironmentRuntime:
    return EnvironmentRuntime(
        runtime_id="rt-1",
        world_index=0,
        bundle_digest="abc1234",
        state=RuntimeState.PREPARING,
    )


def test_poll_runtime_health_sets_agent_exited_before_ready_immediately_without_waiting() -> None:
    runtime = _dummy_runtime()
    probe = SimpleNamespace(
        capability="chat",
        timeout_seconds=120.0,
        interval_seconds=5.0,
        path="/health",
    )
    manifest = _dummy_manifest(readiness=(probe,))
    dead_handle = MagicMock()
    dead_handle.is_running.return_value = False
    slept: list[float] = []

    healthy = _poll_runtime_health(
        manifest,  # type: ignore[arg-type]
        runtime,
        prober=lambda **_: False,
        control_handle=dead_handle,
        clock=lambda: 0.0,
        sleep=slept.append,
    )

    assert healthy is False
    assert slept == []
    assert runtime.unhealthy_cause is FailureCause.AGENT_EXITED_BEFORE_READY
    assert "unhealthy_cause" not in runtime.model_dump()


def test_poll_runtime_health_stops_early_when_control_service_exits_mid_poll() -> None:
    runtime = _dummy_runtime()
    probe = SimpleNamespace(
        capability="chat",
        timeout_seconds=120.0,
        interval_seconds=1.0,
        path="/health",
    )
    manifest = _dummy_manifest(readiness=(probe,))
    alive = [True]
    handle = MagicMock()
    handle.is_running.side_effect = lambda: alive[0]
    now = [0.0]
    slept: list[float] = []

    def fake_sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds
        alive[0] = False

    healthy = _poll_runtime_health(
        manifest,  # type: ignore[arg-type]
        runtime,
        prober=lambda **_: False,
        control_handle=handle,
        clock=lambda: now[0],
        sleep=fake_sleep,
    )

    assert healthy is False
    assert slept == [1.0]
    assert runtime.unhealthy_cause is FailureCause.AGENT_EXITED_BEFORE_READY


def test_poll_runtime_health_clears_unhealthy_cause_when_healthy() -> None:
    runtime = _dummy_runtime()
    runtime.unhealthy_cause = FailureCause.AGENT_EXITED_BEFORE_READY
    manifest = _dummy_manifest(readiness=())
    live_handle = MagicMock()
    live_handle.is_running.return_value = True

    healthy = _poll_runtime_health(
        manifest,  # type: ignore[arg-type]
        runtime,
        prober=lambda **_: True,
        control_handle=live_handle,
        clock=lambda: 0.0,
        sleep=lambda _: None,
    )

    assert healthy is True
    assert runtime.unhealthy_cause is None


@pytest.mark.parametrize(
    "cause",
    [
        FailureCause.AGENT_NOT_READY_IN_TIME,
        FailureCause.DEPENDENCY_NOT_READY_IN_TIME,
        FailureCause.AGENT_EXITED_BEFORE_READY,
        None,
    ],
)
def test_harness_failure_and_terminal_event_failure_carry_optional_closed_cause(
    cause: FailureCause | None,
) -> None:
    failure = HarnessFailure(
        domain=FailureDomain.ENVIRONMENT,
        stage=HarnessStage.BUILDING_ENVIRONMENT,
        code="depends_on_timeout",
        message="timed out waiting for readiness",
        cause=cause,
    )
    assert failure.cause is cause
    dumped = failure.model_dump(mode="json")
    if cause is None:
        assert "cause" not in dumped
    else:
        assert dumped["cause"] == cause.value

    wire: dict[str, object] = {
        "domain": failure.domain.value,
        "stage": failure.stage.value,
        "code": failure.code,
        "message": failure.message,
    }
    if cause is not None:
        wire["cause"] = cause.value
    parsed = TerminalEventFailure.model_validate(wire)
    assert parsed.cause is cause


def test_sealed_delivery_and_cancel_seal_fit_within_45s_platform_cap() -> None:
    assert hs._CANCEL_SEAL_DEFAULT_SECONDS + hs._SEALED_DELIVERY_SECONDS <= 45.0
    assert hs._SEALED_DELIVERY_SECONDS > 0
