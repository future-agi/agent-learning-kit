"""Unit tests for serialized coalescing event flushes and non-blocking world leases."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fi.alk.harness import hosted_entrypoint as he
from fi.alk.harness import outbound as ob
from fi.alk.harness.hosted_scheduler import (
    HostedScheduler,
    ResultReceipt,
    _ScenarioContext,
)


def _make_capabilities() -> ob.HostedCapabilities:
    base = "https://platform.example/simulate/api/harness/attempts/attempt-1"
    return ob.HostedCapabilities.model_validate(
        {
            "schema_version": ob.CAPABILITIES_SCHEMA_VERSION,
            "job_id": "job-1",
            "attempt_id": "attempt-1",
            "attempt_number": 1,
            "fence": "fence-1",
            "expires_at": "2999-01-01T00:00:00.000Z",
            "token": "bearer-token",
            "endpoints": {
                "events": f"{base}/events/",
                "results": f"{base}/results/",
                "artifacts": f"{base}/artifacts/",
                "scenarios": f"{base}/scenarios/",
            },
        }
    )


def _make_adapter(tmp_path: Path, *, transport: Any) -> he.OutboundAdapter:
    caps = _make_capabilities()
    spool = ob.OutboundSpool(tmp_path / "spool", "events", sequenced=True)
    state = ob.ChannelState()
    retry_policy = ob.RetryPolicy()
    events_client = ob.EventsClient(
        caps, spool, transport, retry_policy=retry_policy, channel_state=state
    )
    results_client = ob.ResultsClient(
        caps, transport, retry_policy=retry_policy, channel_state=state
    )
    artifacts_client = ob.ArtifactsClient(
        caps, transport, retry_policy=retry_policy, channel_state=state
    )
    return he.OutboundAdapter(
        caps,
        events_spool=spool,
        events_client=events_client,
        results_client=results_client,
        artifacts_client=artifacts_client,
        channel_state=state,
    )


class _SlowTrackingTransport:
    """Fake HTTP transport tracking concurrent event flushes and delivered records."""

    def __init__(self, *, event_delay: float = 0.06) -> None:
        self._event_delay = event_delay
        self._lock = threading.Lock()
        self.in_flight = 0
        self.peak_concurrent = 0
        self.flush_calls = 0
        self.delivered_sequences: list[int] = []
        self.delivered_types: list[str] = []

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        json_body: dict[str, Any] | None = None,
        data: bytes | Any | None = None,
        timeout: float = 30.0,
    ) -> ob.TransportResponse:
        del headers, json_body, timeout
        if "/events/" in url and method == "POST":
            with self._lock:
                self.in_flight += 1
                self.flush_calls += 1
                self.peak_concurrent = max(self.peak_concurrent, self.in_flight)
            try:
                time.sleep(self._event_delay)
                body_bytes = data if isinstance(data, (bytes, bytearray)) else b""
                body = (
                    json.loads(body_bytes.decode("utf-8"))
                    if body_bytes
                    else {"events": []}
                )
                events = body.get("events", [])
                with self._lock:
                    for ev in events:
                        self.delivered_sequences.append(int(ev["sequence"]))
                        self.delivered_types.append(str(ev["type"]))
                watermark = max((int(ev["sequence"]) for ev in events), default=0)
                return ob.TransportResponse(
                    200, {"acked_through_sequence": watermark, "rejected": []}, {}
                )
            finally:
                with self._lock:
                    self.in_flight -= 1
        return ob.TransportResponse(200, {}, {})


def test_concurrent_aflush_events_serialize_and_coalesce(tmp_path: Path) -> None:
    """8 concurrent aflush_events() calls serialize (peak=1), coalesce, and drop zero events."""
    transport = _SlowTrackingTransport(event_delay=0.06)
    adapter = _make_adapter(tmp_path, transport=transport)

    async def _run() -> None:
        for i in range(8):
            await adapter.log(level="info", message=f"msg-{i}")
        await asyncio.gather(*(adapter.aflush_events() for _ in range(8)))

    asyncio.run(_run())
    assert transport.peak_concurrent == 1, (
        f"expected peak=1, got {transport.peak_concurrent}"
    )
    assert transport.flush_calls <= 2, (
        f"expected coalesced flushes <=2, got {transport.flush_calls}"
    )
    assert len(transport.delivered_sequences) == 8
    assert len(set(transport.delivered_sequences)) == 8


def test_scenario_started_does_not_stall_on_slow_flush_while_terminal_awaits_delivery(
    tmp_path: Path,
) -> None:
    """scenario_started / call_connected do not stall leased slots on slow POSTs; flush_terminal awaits all."""
    transport = _SlowTrackingTransport(event_delay=0.35)
    adapter = _make_adapter(tmp_path, transport=transport)

    async def _run() -> float:
        t0 = time.monotonic()
        await adapter.scenario_started(
            scenario_key="s1", world_index=0, scenario_attempt=1
        )
        await adapter.call_connected(scenario_key="s1", provider_call_id="call-1")
        elapsed = time.monotonic() - t0
        await adapter.emit_terminal(stage=he.HarnessStage.COMPLETED)
        await adapter.flush_terminal()
        return elapsed

    elapsed = asyncio.run(_run())
    assert elapsed < 0.25, (
        f"non-terminal flushes stalled leased slot for {elapsed:.3f}s"
    )
    assert "scenario_started" in transport.delivered_types
    assert "call_connected" in transport.delivered_types
    assert "terminal" in transport.delivered_types


def test_benchmark_receipt_releases_world_before_emitting_receipt(
    tmp_path: Path,
) -> None:
    """Benchmark world receipt path releases the leased world slot before emitting the receipt."""
    order: list[str] = []

    class _FakePool:
        def __init__(self) -> None:
            self.fenced = None
            self.effective_size = 1
            self._bundle = SimpleNamespace(processes=[object()])

        async def lease(
            self, *, exclude: frozenset[int] = frozenset(), wait: bool = True
        ):
            del exclude, wait
            order.append("lease")
            return 0, object()

        async def release(self, world_index: int) -> None:
            order.append(f"release:{world_index}")

    class _FakeOutbound:
        async def scenario_started(self, **_kwargs: Any) -> None:
            order.append("scenario_started")

        async def receipt(self, _receipt: ResultReceipt) -> None:
            order.append("receipt")

    scheduler = HostedScheduler.__new__(HostedScheduler)
    scheduler._pool = _FakePool()
    scheduler._outbound = _FakeOutbound()
    scheduler._benchmark_release_path = tmp_path
    scheduler._benchmark_agent_driver = None
    scheduler._benchmark_suite_path = None
    scheduler._benchmark_expected_suite_digest = None
    scheduler._benchmark_user_simulator_driver = None
    scheduler._cancel_requested = lambda: False

    async def _emit(coro: Any, *, what: str) -> None:
        del what
        await coro

    async def _lease_or_abandon(**_kwargs: Any) -> tuple[int, Any]:
        order.append("lease")
        return 0, object()

    scheduler._emit = _emit
    scheduler._lease_or_abandon = _lease_or_abandon

    scenario = SimpleNamespace(scenario_key="bench-1", scenario_id="id-1")
    ctx = _ScenarioContext()
    asyncio.run(
        scheduler._run_benchmark_world_scenario(
            scenario,
            attempt=1,
            abort_holder=[None],
            context=ctx,
        )
    )
    assert "release:0" in order and "receipt" in order, order
    assert order.index("release:0") < order.index("receipt"), order
    assert order.count("release:0") == 1, order
