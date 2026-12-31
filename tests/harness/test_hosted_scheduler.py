"""`hosted_scheduler.py` against in-memory fakes — no real provisioner, no real postgres.

`asyncio.run` drives every `async def` seam here, matching `test_process_runtime.py`'s own
convention (no pytest-asyncio dependency in this repo).
"""

from __future__ import annotations

import asyncio
import contextlib
import random
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk.harness import hosted_scheduler as hs
from fi.alk.harness.judge import INCONCLUSIVE
from fi.alk.harness.outbound import (
    ChannelError,
    ChannelOutcome,
    HostedAttemptSupersededError,
    HostedChannelFailedError,
    HostedFencedError,
)
from fi.alk.harness.process_runtime import (
    EnvironmentRuntime,
    ProcessRuntimeError,
    RuntimeState,
)
from fi.alk.harness.world.errors import (
    WorldReadOnly,
    WorldStateTooLarge,
    WorldUnavailable,
    WorldUsageError,
)
from fi.alk.harness.world.judge_snapshot import (
    JudgeWorldSnapshot,
    capture_judge_world_snapshot,
)
from fi.alk.harness.world.observation import ObservationWorld

# --- fakes ---------------------------------------------------------------------------------


def _runtime(
    index: int, state: RuntimeState = RuntimeState.READY
) -> EnvironmentRuntime:
    return EnvironmentRuntime(
        runtime_id=f"digest:w{index}",
        world_index=index,
        bundle_digest="digest",
        state=state,
    )


class FakeProvisioner:
    """Mirrors `ProcessRuntimeProvider`'s real async shape, including the two properties the
    review named as fidelity gaps: `reset_scripts` lets a test script one world's next N reset
    outcomes (anything unscripted resets clean to READY), and every provider call — including
    `healthy()` (R13: spine v1.12 §4.5b folded it into the same non-reentrant set) — goes through
    `_serialized`, which yields (`await asyncio.sleep(0)` — so a genuine overlap has a real
    chance to interleave) and records any overlapping call into `overlaps`, matching "not
    reentrant" (B1/B2's own regression test).

    `_serialized` used to `assert not self._busy` in-band — but that assertion fires INSIDE
    `_reconcile`'s own `except Exception` (a reconcile must never crash the pool) or `lease()`'s
    `except Exception as exc: reset_exc = exc`, so production swallows it and the calling test
    never sees a failure. Recording into `overlaps` and asserting on it from the test's OWN frame
    is what actually makes a `_provider_lock` regression observable."""

    def __init__(
        self,
        instances: int,
        *,
        reset_scripts: dict[int, list[RuntimeState]] | None = None,
    ) -> None:
        self.instances = instances
        self.reset_scripts = reset_scripts or {}
        self.provision_calls = 0
        self.reset_calls = 0
        self.healthy_calls = 0
        self.closed = False
        self._runtimes = {i: _runtime(i) for i in range(instances)}
        self.overlaps: list[str] = []
        self._in_flight: list[str] = []

    @contextlib.asynccontextmanager
    async def _serialized(self, label: str):
        if self._in_flight:
            self.overlaps.append(f"{self._in_flight[-1]} overlapped {label}")
        self._in_flight.append(label)
        try:
            await asyncio.sleep(0)
            yield
        finally:
            # `remove` (not `pop`) — cancellation (M6) can unwind these out of call order.
            self._in_flight.remove(label)

    async def provision(
        self,
        bundle: Any,
        *,
        source: Path,
        bundle_dir: Path,
        work_directory: Path,
        contract: Any | None = None,
        instances: int = 1,
    ) -> list[EnvironmentRuntime]:
        async with self._serialized("provision"):
            self.provision_calls += 1
            for index in range(instances):
                if index not in self._runtimes or self._runtimes[index].state in (
                    RuntimeState.STOPPED,
                    RuntimeState.UNHEALTHY,
                ):
                    self._runtimes[index] = _runtime(index, RuntimeState.READY)
            return [
                self._runtimes[index]
                for index in range(instances)
                if index in self._runtimes
            ]

    async def reset(self, runtime: EnvironmentRuntime, *, work_directory: Path) -> None:
        async with self._serialized(f"reset(w{runtime.world_index})"):
            self.reset_calls += 1
            script = self.reset_scripts.get(runtime.world_index)
            runtime.state = script.pop(0) if script else RuntimeState.READY

    async def healthy(
        self, runtime: EnvironmentRuntime, *, work_directory: Path
    ) -> bool:
        async with self._serialized(f"healthy(w{runtime.world_index})"):
            self.healthy_calls += 1
            return runtime.state is RuntimeState.READY

    async def close(self, *, work_directory: Path) -> None:
        async with self._serialized("close"):
            self.closed = True


class InMemoryWorld:
    """The six-verb surface, backed by a plain dict instead of postgres — enough to exercise the
    scheduler's own control flow without a `PostgresStore`."""

    def __init__(
        self, world_index: int, rng: random.Random, *, read_only: bool = False
    ) -> None:
        self.world_index = world_index
        self.rng = rng
        self._read_only = read_only
        self.rows: dict[str, list[dict[str, Any]]] = {}

    def state(self, table: str | None = None) -> dict[str, list[dict[str, Any]]]:
        return (
            dict(self.rows)
            if table is None
            else {table: list(self.rows.get(table, []))}
        )

    def put(
        self, collection: str, record: dict[str, Any], *, key: str = ""
    ) -> dict[str, Any]:
        if self._read_only:
            raise WorldReadOnly("read-only world")
        self.rows.setdefault(collection, []).append(record)
        return record

    def change(
        self, collection: str, key: str, changes: dict[str, Any], *, by: str = ""
    ) -> int:
        if self._read_only:
            raise WorldReadOnly("read-only world")
        return 0

    def drop(self, collection: str, key: str = "", *, by: str = "") -> int:
        if self._read_only:
            raise WorldReadOnly("read-only world")
        return 0

    def call(self, name: str, arguments: dict[str, Any] | None = None) -> hs.Call:
        if self._read_only:
            raise WorldReadOnly("read-only world")
        raise NotImplementedError

    def query(self, sql: str, params: Any = ()) -> list[dict[str, Any]]:
        return []

    def read_only(self) -> "InMemoryWorld":
        return InMemoryWorld(self.world_index, self.rng, read_only=True)


class FakeWorldFactory:
    async def create(
        self, runtime: EnvironmentRuntime, *, rng: random.Random
    ) -> InMemoryWorld:
        return InMemoryWorld(runtime.world_index, rng)


@dataclass
class FakeSubGoal:
    name: str
    fn: Any
    judged: str = ""
    both: bool = False
    actor: str = ""

    def check(self, world: Any, calls: Any) -> object:
        return self.fn(world, calls)


@dataclass
class FakeScenario:
    scenario_key: str
    scenario_id: str
    sub_goals: list[FakeSubGoal] = field(default_factory=list)
    setup_fn: Any = lambda world: None
    ready_fn: Any = lambda world: None
    requires_tool_evidence: bool = True
    call_execution_id: str | None = None

    def setup(self, world: Any) -> object:
        return self.setup_fn(world)

    def ready(self, world: Any) -> object:
        return self.ready_fn(world)


@dataclass
class FakeScenarioWithoutCall:
    """A scenario object from a source that has no notion of a call id."""

    scenario_key: str
    scenario_id: str
    sub_goals: list[FakeSubGoal] = field(default_factory=list)
    setup_fn: Any = lambda world: None
    ready_fn: Any = lambda world: None
    requires_tool_evidence: bool = True

    def setup(self, world: Any) -> object:
        return self.setup_fn(world)

    def ready(self, world: Any) -> object:
        return self.ready_fn(world)


class FakeCallRunner:
    def __init__(self, outcomes: dict[str, Any]) -> None:
        self.outcomes = outcomes
        self.calls: list[tuple[str, int]] = []

    async def run(
        self, scenario: FakeScenario, runtime: EnvironmentRuntime
    ) -> hs.CallOutcome:
        self.calls.append((scenario.scenario_key, runtime.world_index))
        outcome = self.outcomes[scenario.scenario_key]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class FakeOutbound:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.receipts: list[hs.ResultReceipt] = []

    async def scenario_started(
        self, *, scenario_key: str, world_index: int, scenario_attempt: int
    ) -> None:
        self.events.append(
            (
                "scenario_started",
                {
                    "scenario_key": scenario_key,
                    "world_index": world_index,
                    "scenario_attempt": scenario_attempt,
                },
            )
        )

    async def scenario_retried(
        self, *, scenario_key: str, from_world: int, to_world: int, cause: str = ""
    ) -> None:
        self.events.append(
            (
                "scenario_retried",
                {
                    "scenario_key": scenario_key,
                    "from_world": from_world,
                    "to_world": to_world,
                    "cause": cause,
                },
            )
        )

    async def world_unhealthy(self, *, world_index: int, cause: str) -> None:
        self.events.append(
            ("world_unhealthy", {"world_index": world_index, "cause": cause})
        )

    async def log(self, *, level: str, message: str) -> None:
        self.events.append(("log", {"level": level, "message": message}))

    async def receipt(self, receipt: hs.ResultReceipt) -> None:
        self.receipts.append(receipt)


class FailingOutbound(FakeOutbound):
    """B3 regression fixture: a subset of methods raise, standing in for a dead transport."""

    def __init__(self, *, fail_on: set[str]) -> None:
        super().__init__()
        self._fail_on = fail_on

    async def scenario_started(self, **kwargs: Any) -> None:
        if "scenario_started" in self._fail_on:
            raise ConnectionError("outbound transport down")
        await super().scenario_started(**kwargs)

    async def receipt(self, receipt: hs.ResultReceipt) -> None:
        if "receipt" in self._fail_on:
            raise ConnectionError("outbound transport down")
        await super().receipt(receipt)


def _call_outcome(turns: int = 1, calls: tuple[hs.Call, ...] = ()) -> hs.CallOutcome:
    return hs.CallOutcome(
        calls=calls,
        turns=turns,
        messages=tuple({"role": "user", "content": "hello"} for _ in range(turns)),
        started_at="2026-08-25T00:00:00.000Z",
        ended_at="2026-08-25T00:00:05.000Z",
        duration_ms=5000,
    )


def _pool(
    instances: int,
    *,
    provisioner: Any | None = None,
    reset_scripts: dict[int, list[RuntimeState]] | None = None,
    outbound: Any | None = None,
) -> tuple[hs.WorldPool, FakeProvisioner]:
    fake = provisioner or FakeProvisioner(instances, reset_scripts=reset_scripts)
    pool = hs.WorldPool(
        fake,
        bundle=object(),
        source=Path("/work/source"),
        bundle_dir=Path("/work/bundle"),
        work_directory=Path("/work"),
        instances=instances,
        outbound=outbound,
    )
    return pool, fake


def _spy_world_outcomes(pool: hs.WorldPool) -> list[tuple[str, int]]:
    """Records each `release` and `mark_unhealthy` the scheduler makes, so a test reads how a world was handed back
    rather than the pool's state after the background reconcile may already have recovered it."""
    seen: list[tuple[str, int]] = []
    release, mark_unhealthy = pool.release, pool.mark_unhealthy

    async def spy_release(world_index: int, *args: Any, **kwargs: Any) -> None:
        seen.append(("release", world_index))
        await release(world_index, *args, **kwargs)

    async def spy_mark_unhealthy(world_index: int, *args: Any, **kwargs: Any) -> None:
        seen.append(("mark_unhealthy", world_index))
        await mark_unhealthy(world_index, *args, **kwargs)

    pool.release = spy_release  # type: ignore[method-assign]
    pool.mark_unhealthy = spy_mark_unhealthy  # type: ignore[method-assign]
    return seen


# --- WorldPool -------------------------------------------------------------------------------


def test_lease_skips_reset_for_a_freshly_provisioned_world_but_not_the_next_lease() -> (
    None
):
    # m9: a world just handed back by `provision()` is already at the sealed baseline — the
    # first lease must not pay for a redundant reset, but a world that has already been used
    # once resets normally on its next lease.
    async def scenario() -> None:
        pool, provisioner = _pool(1)
        await pool.start()
        world_index, runtime = await pool.lease()
        assert world_index == 0
        assert runtime.state is RuntimeState.READY
        assert provisioner.reset_calls == 0
        await pool.release(world_index)
        world_index, runtime = await pool.lease()
        assert provisioner.reset_calls == 1
        await pool.close()

    asyncio.run(scenario())


def test_a_world_left_unhealthy_by_reset_is_not_handed_out() -> None:
    async def scenario() -> None:
        pool, provisioner = _pool(2, reset_scripts={0: [RuntimeState.UNHEALTHY]})
        await pool.start()
        first, _ = await pool.lease()
        assert first == 0  # freshly provisioned -- m9 skips this lease's reset
        await pool.release(0)
        world_index, _ = await pool.lease()
        assert (
            world_index == 1
        )  # world 0's (now real) reset hit the scripted UNHEALTHY outcome
        await pool.close()

    asyncio.run(scenario())


def test_a_freshly_provisioned_world_failing_its_health_probe_is_not_handed_out() -> (
    None
):
    # M2: `healthy()` is called unconditionally after reset — including on the m9 fast path,
    # which only skips the (expensive) reset call, never the readiness check.
    async def scenario() -> None:
        class Provisioner(FakeProvisioner):
            async def healthy(
                self, runtime: EnvironmentRuntime, *, work_directory: Path
            ) -> bool:
                async with self._serialized(f"healthy(w{runtime.world_index})"):
                    return runtime.world_index != 0

        pool, _ = _pool(2, provisioner=Provisioner(2))
        await pool.start()
        world_index, _ = await pool.lease()
        assert world_index == 1
        await pool.close()

    asyncio.run(scenario())


def test_an_unhealthy_world_is_reconciled_back_in_the_background() -> None:
    async def scenario() -> None:
        pool, provisioner = _pool(2, reset_scripts={0: [RuntimeState.UNHEALTHY]})
        await pool.start()
        first, _ = await pool.lease()
        assert first == 0
        await pool.release(0)
        world_index, _ = await pool.lease()
        assert world_index == 1  # world 0's reset failed and it fell out of rotation
        await asyncio.sleep(0.2)
        assert provisioner.provision_calls >= 2  # start() + the background reconcile
        # T1: the world must be genuinely leasable again, not merely still counted in pool.size.
        recovered_index, recovered_runtime = await pool.lease()
        assert recovered_index == 0
        assert recovered_runtime.state is RuntimeState.READY
        await pool.close()

    asyncio.run(scenario())


def test_lease_excluding_the_only_world_raises_rather_than_hanging() -> None:
    async def scenario() -> None:
        pool, _ = _pool(1)
        await pool.start()
        world_index, _ = await pool.lease()
        await pool.release(world_index)
        try:
            await asyncio.wait_for(
                pool.lease(exclude=frozenset({world_index})), timeout=1.0
            )
        except hs.NoWorldsAvailable:
            pass
        else:
            raise AssertionError("expected NoWorldsAvailable")
        await pool.close()

    asyncio.run(scenario())


def test_reconcile_can_drop_a_world_that_never_recovers() -> None:
    async def scenario() -> None:
        calls = {"n": 0}

        class Provisioner:
            async def provision(
                self,
                bundle,
                *,
                source,
                bundle_dir,
                work_directory,
                contract=None,
                instances=1,
            ):
                calls["n"] += 1
                if calls["n"] == 1:
                    return [
                        _runtime(0, RuntimeState.READY),
                        _runtime(1, RuntimeState.READY),
                    ]
                return [
                    _runtime(1, RuntimeState.READY)
                ]  # world 0 degraded away, every time

            async def reset(self, runtime, *, work_directory):
                runtime.state = (
                    RuntimeState.UNHEALTHY
                    if runtime.world_index == 0
                    else RuntimeState.READY
                )

            async def healthy(self, runtime, *, work_directory):
                return runtime.state is RuntimeState.READY

            async def close(self, *, work_directory):
                pass

        pool, _ = _pool(2, provisioner=Provisioner())
        await pool.start()
        first, _ = await pool.lease()
        assert first == 0  # freshly provisioned -- m9 skips this lease's reset
        await pool.release(0)
        world_index, _ = await pool.lease()
        assert world_index == 1  # world 0's (now real) reset marked it unhealthy
        await asyncio.sleep(0.2)
        assert (
            pool.size == 1
        )  # the reconcile's own `provision()` never brings world 0 back
        await pool.close()

    asyncio.run(scenario())


def test_concurrent_mark_unhealthy_never_calls_provision_reentrantly() -> None:
    # T7/B1: two worlds going bad in the same tick must serialize onto one provider call at a
    # time. `overlaps` is asserted here, in the TEST's own frame — an in-band assert inside
    # `_serialized` would instead land inside `_reconcile`'s `except Exception` and never fail
    # this test.
    async def scenario() -> None:
        pool, provisioner = _pool(2)
        await pool.start()
        w0, _ = await pool.lease()
        w1, _ = await pool.lease()
        await asyncio.gather(
            pool.mark_unhealthy(w0, cause="boom0"),
            pool.mark_unhealthy(w1, cause="boom1"),
        )
        await asyncio.sleep(0.1)
        assert pool.size == 2
        world_index, runtime = await pool.lease()
        assert runtime.state is RuntimeState.READY
        assert provisioner.overlaps == []
        await pool.close()
        assert provisioner.overlaps == []

    asyncio.run(scenario())


def test_lease_reset_and_a_background_reconcile_never_overlap_on_the_provider() -> None:
    # TH-4/B2: the overlap that actually matters is a lease()'s reset() running concurrently
    # with a DIFFERENT world's reconcile provision() -- the old coalescer test never drove two
    # DIFFERENT provider calls at once. `overlaps` is asserted from the test's own frame: the
    # old in-band assert inside `_serialized` fired inside `_reconcile`'s `except Exception` /
    # `lease()`'s `except Exception as exc: reset_exc = exc` and was silently swallowed by
    # production error-handling, so all three `_provider_lock` sites had zero effective
    # coverage. `reset_calls` is pinned too, so the test cannot silently stop driving the
    # overlap it claims to.
    async def scenario() -> None:
        pool, provisioner = _pool(2)
        await pool.start()

        # Use up world 1's "fresh" fast path so its NEXT lease pays for a real reset() call --
        # otherwise it would never touch the provider at all and the overlap wouldn't be real.
        w1, _ = await pool.lease(exclude=frozenset({0}))
        assert w1 == 1
        await pool.release(1)

        w0, _ = await pool.lease(exclude=frozenset({1}))
        assert w0 == 0

        results = await asyncio.gather(
            pool.mark_unhealthy(
                0, cause="boom"
            ),  # schedules a background reconcile provision()
            pool.lease(
                exclude=frozenset({0})
            ),  # world 1's reset()+healthy() run concurrently
        )
        leased = results[1]
        assert leased is not None and leased[0] == 1
        await asyncio.sleep(0.1)  # let the reconcile finish
        assert provisioner.provision_calls >= 2
        assert provisioner.reset_calls >= 1
        assert provisioner.overlaps == []
        await pool.close()

    asyncio.run(scenario())


def test_lease_recovers_the_world_index_when_the_provider_call_races_a_replaced_runtime_object() -> (
    None
):
    # The R14 discard branch used to drop a replaced-object's index from `_leased` without
    # putting it back anywhere -- not `_available`, not `_down`. Every later candidate set then
    # stays empty forever and `lease()` hangs. Dead in production today (the real provider
    # mutates `EnvironmentRuntime` in place, never replaces it), but the fix has to hold
    # independent of that reachability argument, so this drives the replacement directly.
    async def scenario() -> None:
        holder: dict[str, Any] = {}

        class SwapOnce(FakeProvisioner):
            def __init__(self, instances: int) -> None:
                super().__init__(instances)
                self.armed = (
                    False  # only swap once the test's OWN lease call is under way
                )
                self._swapped = False

            async def healthy(
                self, runtime: EnvironmentRuntime, *, work_directory: Path
            ) -> bool:
                async with self._serialized(f"healthy(w{runtime.world_index})"):
                    self.healthy_calls += 1
                    if self.armed and not self._swapped:
                        self._swapped = True
                        # Simulate a concurrent reconcile replacing this index's own
                        # `EnvironmentRuntime` object between this lease's provider call and its
                        # post-call re-read.
                        holder["pool"]._runtimes[runtime.world_index] = _runtime(
                            runtime.world_index, RuntimeState.READY
                        )
                    return runtime.state is RuntimeState.READY

        provisioner = SwapOnce(1)
        pool, _ = _pool(1, provisioner=provisioner)
        holder["pool"] = pool
        await pool.start()
        first, _ = await pool.lease()
        await pool.release(
            first
        )  # consume the m9 fresh flag -- the next lease pays for reset()

        provisioner.armed = True
        before = provisioner.healthy_calls
        world_index, runtime = await asyncio.wait_for(pool.lease(), timeout=1.0)
        assert world_index == 0
        assert runtime.state is RuntimeState.READY
        assert (
            provisioner.healthy_calls - before == 2
        )  # the swapped attempt, then the retry that succeeded
        await pool.close()

    asyncio.run(scenario())


def test_close_waits_for_an_in_flight_reconcile_before_closing_the_provider() -> None:
    # TH-3/R4: `ProcessRuntimeProvider.provision` is `asyncio.to_thread` — cancelling the
    # awaiting coroutine does NOT stop the underlying thread. The fake here dispatches through
    # `asyncio.to_thread` too (a `threading.Event` gates when the thread-backed work actually
    # finishes), so this can only pass if `close()` genuinely waits for the real work instead of
    # racing a hard-clean against it.
    async def scenario() -> None:
        events: list[str] = []
        release_provision = threading.Event()

        def provision_sync(instances: int) -> list[EnvironmentRuntime]:
            events.append("provision-start")
            release_provision.wait(timeout=5.0)
            events.append("provision-end")
            return [_runtime(i, RuntimeState.READY) for i in range(instances)]

        class Provisioner:
            async def provision(
                self,
                bundle,
                *,
                source,
                bundle_dir,
                work_directory,
                contract=None,
                instances=1,
            ):
                return await asyncio.to_thread(provision_sync, instances)

            async def reset(self, runtime, *, work_directory):
                pass

            async def healthy(self, runtime, *, work_directory):
                return runtime.state is RuntimeState.READY

            async def close(self, *, work_directory):
                events.append("close")

        pool, _ = _pool(1, provisioner=Provisioner())
        release_provision.set()
        await pool.start()
        release_provision.clear()
        events.clear()  # drop start()'s own provision-start/-end

        await pool.mark_unhealthy(0, cause="boom")  # schedules a reconcile mid-flight
        await asyncio.sleep(
            0.05
        )  # let the reconcile's provision() actually begin on its thread
        assert events == ["provision-start"]

        close_task = asyncio.create_task(pool.close())
        await asyncio.sleep(0.05)
        assert events == ["provision-start"], (
            "close() ran the provider's own close() too early"
        )

        release_provision.set()  # let the thread-backed provision() finish on its own
        await asyncio.wait_for(close_task, timeout=5.0)
        assert events == ["provision-start", "provision-end", "close"]

    asyncio.run(scenario())


def test_close_during_an_in_flight_reconcile_never_overlaps_the_providers_close_call() -> (
    None
):
    # §4.5b: the old bounded-wait-then-cancel let close() run `provisioner.close()` CONCURRENTLY
    # with a still-live `provision()` once the internal 30s bound expired -- cancelling the
    # awaiting coroutine cannot stop underlying thread-backed work. Real `asyncio.to_thread`
    # dispatch here (a plain `asyncio.sleep`-backed fake would let even the OLD cancel-then-close
    # behavior look correct, since cancellation genuinely stops a sleeping coroutine). `overlaps`
    # -- the same state mechanism the reentrancy tests above build -- is the assertion a
    # regression back to cancel-then-close would trip.
    async def scenario() -> None:
        release_provision = threading.Event()

        class SlowThreadedProvisioner(FakeProvisioner):
            async def provision(
                self,
                bundle,
                *,
                source,
                bundle_dir,
                work_directory,
                contract=None,
                instances=1,
            ):
                async with self._serialized("provision"):
                    self.provision_calls += 1

                    def _blocking() -> list[EnvironmentRuntime]:
                        release_provision.wait(timeout=5.0)
                        return [
                            _runtime(i, RuntimeState.READY) for i in range(instances)
                        ]

                    runtimes = await asyncio.to_thread(_blocking)
                    for runtime in runtimes:
                        self._runtimes[runtime.world_index] = runtime
                    return runtimes

        provisioner = SlowThreadedProvisioner(1)
        release_provision.set()
        pool, _ = _pool(1, provisioner=provisioner)
        await pool.start()
        release_provision.clear()

        world_index, _ = await pool.lease()
        await pool.mark_unhealthy(
            world_index, cause="boom"
        )  # schedules a reconcile mid-flight
        await asyncio.sleep(
            0.05
        )  # let the reconcile's provision() actually begin on its thread

        close_task = asyncio.create_task(pool.close())
        await asyncio.sleep(0.05)
        assert not provisioner.closed, (
            "close() ran the provider's own close() before provision() returned"
        )

        release_provision.set()  # let the thread-backed provision() finish on its own
        await asyncio.wait_for(close_task, timeout=5.0)
        assert provisioner.closed is True
        assert provisioner.overlaps == []

    asyncio.run(scenario())


def test_mark_unhealthy_and_lease_after_close_are_blocked() -> None:
    # R5: `close()` latches -- neither a late `mark_unhealthy()` (e.g. a scenario's `finally`
    # racing a SIGTERM-triggered close()) nor a fresh `lease()` may touch the provider again once
    # the pool has been closed, and a second `close()` is a no-op.
    async def scenario() -> None:
        pool, provisioner = _pool(1)
        await pool.start()
        world_index, _ = await pool.lease()
        await pool.close()
        assert provisioner.provision_calls == 1  # start()'s call only
        assert provisioner.closed is True

        await pool.mark_unhealthy(world_index, cause="late failure")
        await asyncio.sleep(0.05)
        assert provisioner.provision_calls == 1  # no reconcile spawned post-close

        try:
            await asyncio.wait_for(pool.lease(), timeout=1.0)
        except hs.NoWorldsAvailable as exc:
            assert exc.reason == "closed"
        else:
            raise AssertionError("expected NoWorldsAvailable(reason='closed')")

        await pool.close()  # second close() is a no-op
        assert provisioner.provision_calls == 1

    asyncio.run(scenario())


def test_close_retried_after_a_callers_own_timeout_still_closes_the_provisioner() -> (
    None
):
    # A caller wrapping the WHOLE close() call in its own timeout (the entrypoint's
    # `_bounded_close`) used to cancel close() after `_closed` had already latched --
    # a retry then hit the old `if self._closed: return` idempotency check and returned
    # IMMEDIATELY, claiming completion while teardown could still be running (or, with the check
    # removed but no shield, cancelled the shared teardown outright). Either bug shows up as the
    # retry NOT genuinely blocking until teardown finishes -- checked directly below, rather than
    # via an eventually-true `provisioner.closed` (a to_thread-backed close() leaks its thread on
    # real cancellation and can flip that flag on its own regardless of whether close() re-awaited
    # it, the same non-cancellable-thread shape the test above covers).
    async def scenario() -> None:
        events: list[str] = []
        release_close = threading.Event()

        class SlowCloseProvisioner(FakeProvisioner):
            async def close(self, *, work_directory: Path) -> None:
                async with self._serialized("close"):

                    def _blocking() -> None:
                        release_close.wait(timeout=5.0)
                        events.append("provider-close-done")

                    await asyncio.to_thread(_blocking)
                    self.closed = True

        provisioner = SlowCloseProvisioner(1)
        pool, _ = _pool(1, provisioner=provisioner)
        await pool.start()

        # First call: the CALLER's own timeout fires while provisioner.close() is still blocked
        # on its thread -- this must not stop the teardown itself (asyncio.shield).
        try:
            await asyncio.wait_for(pool.close(), timeout=0.1)
        except asyncio.TimeoutError:
            pass
        else:
            raise AssertionError(
                "expected the first close() to time out while provisioner.close() blocks"
            )
        events.append("first-close-timed-out")
        assert provisioner.closed is False  # still mid-teardown, not abandoned

        # Retry, started while the provider is STILL blocked (release_close not yet set) -- it
        # must genuinely wait, not return claiming completion (the early-return bug) or race an
        # independently-cancelled teardown to a coincidentally-correct result.
        retry_task = asyncio.create_task(pool.close())
        await asyncio.sleep(0.05)
        assert not retry_task.done(), (
            "retry close() returned before teardown actually finished"
        )
        events.append("retry-still-waiting")

        release_close.set()
        await asyncio.wait_for(retry_task, timeout=2.0)
        events.append("retry-close-returned")

        assert events == [
            "first-close-timed-out",
            "retry-still-waiting",
            "provider-close-done",
            "retry-close-returned",
        ]
        assert provisioner.closed is True
        assert provisioner.overlaps == []

    asyncio.run(scenario())


def test_close_blocks_a_reset_that_wins_the_provider_lock_race_after_close_has_latched() -> (
    None
):
    # `_closed` is set (under `_state_lock`, no `_provider_lock` needed) the moment close()
    # starts -- but a lease already past the top-of-loop `_closed` check can still
    # win the `_provider_lock` FIFO queue race and call reset() against a provider close() is
    # about to hard-clean. Reproduces the race by holding `_provider_lock` externally so both
    # close() and a queued lease() are genuinely waiting on it when it releases.
    async def scenario() -> None:
        pool, provisioner = _pool(1)
        await pool.start()
        first, _ = await pool.lease()
        await pool.release(
            first
        )  # consume the m9 fresh flag -- the next lease pays for reset()

        await (
            pool._provider_lock.acquire()
        )  # stand in for "some provider call already in flight"
        lease_task = asyncio.create_task(pool.lease())
        await asyncio.sleep(
            0.05
        )  # let lease() clear the top `_closed` check and queue on the lock
        close_task = asyncio.create_task(pool.close())
        await asyncio.sleep(
            0.05
        )  # close() latches `_closed` (no lock needed) and also queues
        pool._provider_lock.release()  # FIFO: lease() was queued first, so it goes first

        try:
            await asyncio.wait_for(lease_task, timeout=1.0)
        except hs.NoWorldsAvailable as exc:
            assert exc.reason == "closed"
        else:
            raise AssertionError("expected NoWorldsAvailable(reason='closed')")
        assert (
            provisioner.reset_calls == 0
        )  # never touched the provider once closed had latched

        await asyncio.wait_for(close_task, timeout=1.0)

    asyncio.run(scenario())


def test_close_blocks_a_healthy_probe_that_wins_the_provider_lock_race_after_close_has_latched() -> (
    None
):
    # The healthy() block specifically: a freshly-provisioned world skips reset() (m9) and
    # goes straight to healthy() -- that site needs the same re-check as the reset block above,
    # not just the reset block.
    async def scenario() -> None:
        pool, provisioner = _pool(1)
        await (
            pool.start()
        )  # world 0 is "fresh" -- its first lease skips reset(), pays for healthy()

        await pool._provider_lock.acquire()
        lease_task = asyncio.create_task(pool.lease())
        await asyncio.sleep(0.05)
        close_task = asyncio.create_task(pool.close())
        await asyncio.sleep(0.05)
        pool._provider_lock.release()

        try:
            await asyncio.wait_for(lease_task, timeout=1.0)
        except hs.NoWorldsAvailable as exc:
            assert exc.reason == "closed"
        else:
            raise AssertionError("expected NoWorldsAvailable(reason='closed')")
        assert provisioner.healthy_calls == 0

        await asyncio.wait_for(close_task, timeout=1.0)

    asyncio.run(scenario())


def test_start_degrades_when_provision_returns_fewer_worlds_than_instances() -> None:
    # R2: `provision()` legitimately returns fewer worlds than requested (conformance-gate
    # failure, `fixed_port`) — spine v1.12 §4: "Fail -> effective parallelism 1 ...
    # Loud, never silent," not a `RuntimeError` from this pool.
    async def scenario() -> None:
        class Provisioner:
            async def provision(
                self,
                bundle,
                *,
                source,
                bundle_dir,
                work_directory,
                contract=None,
                instances=1,
            ):
                return [_runtime(0)]  # only 1 of the 3 requested

            async def reset(self, runtime, *, work_directory):
                pass

            async def healthy(self, runtime, *, work_directory):
                return True

            async def close(self, *, work_directory):
                pass

        pool, _ = _pool(3, provisioner=Provisioner())
        runtimes = await pool.start()
        assert len(runtimes) == 1
        assert pool.effective_size == 1
        world_index, _ = await pool.lease()
        assert world_index == 0
        await pool.close()

    asyncio.run(scenario())


def test_effective_size_tracks_a_reconcile_not_just_start() -> None:
    # `_effective_size` used to be a start()-time snapshot `_reconcile` never touched -- P10
    # sizes `parallelism_degraded` off this property, so a stale value would announce the wrong
    # world count outbound. Here start() degrades to 1 of 3, then a reconcile recovers the full
    # 3 -- `effective_size` must follow it back up.
    async def scenario() -> None:
        calls = {"n": 0}

        class Provisioner:
            async def provision(
                self,
                bundle,
                *,
                source,
                bundle_dir,
                work_directory,
                contract=None,
                instances=1,
            ):
                calls["n"] += 1
                if calls["n"] == 1:
                    return [
                        _runtime(0, RuntimeState.READY)
                    ]  # degraded: 1 of 3 requested
                return [
                    _runtime(i, RuntimeState.READY) for i in range(instances)
                ]  # fully recovered

            async def reset(self, runtime, *, work_directory):
                pass

            async def healthy(self, runtime, *, work_directory):
                return True

            async def close(self, *, work_directory):
                pass

        pool, _ = _pool(3, provisioner=Provisioner())
        await pool.start()
        assert pool.effective_size == 1
        world_index, _ = await pool.lease()
        await pool.mark_unhealthy(world_index, cause="force a reconcile")
        await asyncio.sleep(0.1)
        assert pool.size == 3
        assert pool.effective_size == 3
        await pool.close()

    asyncio.run(scenario())


def test_start_rejects_a_genuinely_malformed_provision_result() -> None:
    # R2: the degrade allowance is not a blanket exemption — zero worlds and a non-contiguous
    # index set are still rejected as malformed.
    class ZeroWorldsProvisioner:
        def __init__(self) -> None:
            self.close_calls = 0

        async def provision(
            self,
            bundle,
            *,
            source,
            bundle_dir,
            work_directory,
            contract=None,
            instances=1,
        ):
            return []

        async def reset(self, runtime, *, work_directory):
            pass

        async def healthy(self, runtime, *, work_directory):
            return True

        async def close(self, *, work_directory):
            self.close_calls += 1

    class GapProvisioner:
        def __init__(self) -> None:
            self.close_calls = 0

        async def provision(
            self,
            bundle,
            *,
            source,
            bundle_dir,
            work_directory,
            contract=None,
            instances=1,
        ):
            return [_runtime(0), _runtime(2)]  # world_index 1 missing -- not contiguous

        async def reset(self, runtime, *, work_directory):
            pass

        async def healthy(self, runtime, *, work_directory):
            return True

        async def close(self, *, work_directory):
            self.close_calls += 1

    async def zero_worlds() -> None:
        provisioner = ZeroWorldsProvisioner()
        pool, _ = _pool(2, provisioner=provisioner)
        try:
            await pool.start()
        except RuntimeError:
            pass
        else:
            raise AssertionError("expected RuntimeError for zero worlds")
        assert provisioner.close_calls == 1
        await pool.close()
        assert provisioner.close_calls == 1

    async def gap() -> None:
        provisioner = GapProvisioner()
        pool, _ = _pool(3, provisioner=provisioner)
        try:
            await pool.start()
        except RuntimeError:
            pass
        else:
            raise AssertionError("expected RuntimeError for a non-contiguous index set")
        assert provisioner.close_calls == 1
        await pool.close()
        assert provisioner.close_calls == 1

    asyncio.run(zero_worlds())
    asyncio.run(gap())


def test_pool_exhaustion_surfaces_a_uniform_never_retried_section_2f_code_from_lease() -> (
    None
):
    # hosted-execution-seams.md v1.13 §5.4: a deterministic §2f fault (domain environment/agent,
    # never retried) used to be discarded at the reset()/reconcile seam and re-reported as
    # retryable `world_pool_exhausted`/infrastructure -- burning every whole-job retry on a fault
    # that fails identically every time.
    #
    # Isolated to `lease()`'s OWN reset()/healthy() extraction: `provision()` always SUCCEEDS
    # (so the reconcile's separate give-up extraction never runs and cannot backfill the same
    # code), and the reconcile's post-provision healthy-probe failing again is what keeps the
    # world down -- a first version of this test had `provision()` also fail typed, which masked
    # a mutated-away `lease()` extraction because the reconcile's own give-up path recorded the
    # same code independently.
    async def scenario() -> None:
        class Provisioner(FakeProvisioner):
            async def reset(
                self, runtime: EnvironmentRuntime, *, work_directory: Path
            ) -> None:
                async with self._serialized(f"reset(w{runtime.world_index})"):
                    self.reset_calls += 1
                    raise ProcessRuntimeError(
                        "reset", "seed_failed", "db/seed.sql: exited 1"
                    )

            async def healthy(
                self, runtime: EnvironmentRuntime, *, work_directory: Path
            ) -> bool:
                async with self._serialized(f"healthy(w{runtime.world_index})"):
                    self.healthy_calls += 1
                    raise ProcessRuntimeError(
                        "reset", "seed_failed", "db/seed.sql: exited 1"
                    )

        outbound = FakeOutbound()
        pool, _ = _pool(1, provisioner=Provisioner(1), outbound=outbound)
        await pool.start()
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=FakeCallRunner({}),
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [
            FakeScenario("s1", "id-1", sub_goals=[FakeSubGoal("g", lambda w, c: None)])
        ]
        result = await asyncio.wait_for(scheduler.run(scenarios), timeout=5.0)
        assert result.aborted is not None
        assert result.aborted.code == "seed_failed"
        assert result.aborted.domain == "environment"
        await pool.close()

    asyncio.run(scenario())


def test_pool_exhaustion_surfaces_a_uniform_never_retried_section_2f_code_from_reconcile() -> (
    None
):
    # The OTHER extraction site, isolated the same way in reverse -- `reset()` fails UNTYPED
    # (so `lease()`'s own extraction always yields `None` and cannot backfill), and only the
    # reconcile's give-up path ever sees a typed `ProcessRuntimeError`.
    async def scenario() -> None:
        class Provisioner(FakeProvisioner):
            async def reset(
                self, runtime: EnvironmentRuntime, *, work_directory: Path
            ) -> None:
                async with self._serialized(f"reset(w{runtime.world_index})"):
                    self.reset_calls += 1
                    raise RuntimeError(
                        "generic reset failure"
                    )  # untyped -- lease()'s own code is None

            async def provision(
                self,
                bundle,
                *,
                source,
                bundle_dir,
                work_directory,
                contract=None,
                instances=1,
            ):
                async with self._serialized("provision"):
                    self.provision_calls += 1
                    if self.provision_calls == 1:
                        return [
                            _runtime(i, RuntimeState.READY) for i in range(instances)
                        ]
                    raise ProcessRuntimeError(
                        "reset", "seed_failed", "db/seed.sql: exited 1"
                    )

        pool, _ = _pool(1, provisioner=Provisioner(1))
        await pool.start()
        first, _ = await pool.lease()
        await pool.release(
            first
        )  # consume the m9 fresh flag -- the next lease pays for reset()
        try:
            await asyncio.wait_for(pool.lease(), timeout=3.0)
        except hs.NoWorldsAvailable as exc:
            assert exc.code == "seed_failed"
            assert exc.domain is hs.FailureDomain.ENVIRONMENT
        else:
            raise AssertionError("expected NoWorldsAvailable")
        await pool.close()

    asyncio.run(scenario())


def test_pool_exhaustion_with_mixed_section_2f_codes_stays_world_pool_exhausted() -> (
    None
):
    # Mixed codes across the unhealthy worlds must NOT surface either one -- v1.13 only
    # promotes a code that is UNIFORM across every currently-unhealthy world.
    async def scenario() -> None:
        class Provisioner(FakeProvisioner):
            async def reset(
                self, runtime: EnvironmentRuntime, *, work_directory: Path
            ) -> None:
                async with self._serialized(f"reset(w{runtime.world_index})"):
                    self.reset_calls += 1
                    code = (
                        "seed_failed"
                        if runtime.world_index == 0
                        else "store_statement_failed"
                    )
                    raise ProcessRuntimeError("reset", code, "boom")

            async def healthy(
                self, runtime: EnvironmentRuntime, *, work_directory: Path
            ) -> bool:
                async with self._serialized(f"healthy(w{runtime.world_index})"):
                    self.healthy_calls += 1
                    code = (
                        "seed_failed"
                        if runtime.world_index == 0
                        else "store_statement_failed"
                    )
                    raise ProcessRuntimeError("reset", code, "boom")

            async def provision(
                self,
                bundle,
                *,
                source,
                bundle_dir,
                work_directory,
                contract=None,
                instances=1,
            ):
                async with self._serialized("provision"):
                    self.provision_calls += 1
                    if self.provision_calls == 1:
                        return [
                            _runtime(i, RuntimeState.READY) for i in range(instances)
                        ]
                    # Untyped -- must not overwrite `_down_codes` with a uniform code.
                    raise RuntimeError("provider is generically down")

        pool, _ = _pool(2, provisioner=Provisioner(2))
        await pool.start()
        try:
            await asyncio.wait_for(pool.lease(), timeout=3.0)
        except hs.NoWorldsAvailable as exc:
            assert exc.code is None
            assert exc.domain is None
        else:
            raise AssertionError("expected NoWorldsAvailable")
        await pool.close()

    asyncio.run(scenario())


def test_pool_exhaustion_with_a_uniform_infrastructure_domain_code_stays_world_pool_exhausted() -> (
    None
):
    # `store_statement_failed` IS §2f-typed and uniform here, but its domain is
    # infrastructure (retryable) -- v1.13 only promotes `environment`/`agent`, so this must still
    # fall back to the generic exhaustion abort.
    async def scenario() -> None:
        class Provisioner(FakeProvisioner):
            async def reset(
                self, runtime: EnvironmentRuntime, *, work_directory: Path
            ) -> None:
                async with self._serialized(f"reset(w{runtime.world_index})"):
                    self.reset_calls += 1
                    raise ProcessRuntimeError("reset", "store_statement_failed", "boom")

            async def healthy(
                self, runtime: EnvironmentRuntime, *, work_directory: Path
            ) -> bool:
                async with self._serialized(f"healthy(w{runtime.world_index})"):
                    self.healthy_calls += 1
                    raise ProcessRuntimeError("reset", "store_statement_failed", "boom")

            async def provision(
                self,
                bundle,
                *,
                source,
                bundle_dir,
                work_directory,
                contract=None,
                instances=1,
            ):
                async with self._serialized("provision"):
                    self.provision_calls += 1
                    if self.provision_calls == 1:
                        return [
                            _runtime(i, RuntimeState.READY) for i in range(instances)
                        ]
                    raise ProcessRuntimeError("reset", "store_statement_failed", "boom")

        pool, _ = _pool(1, provisioner=Provisioner(1))
        await pool.start()
        try:
            await asyncio.wait_for(pool.lease(), timeout=3.0)
        except hs.NoWorldsAvailable as exc:
            assert exc.code is None
            assert exc.domain is None
        else:
            raise AssertionError("expected NoWorldsAvailable")
        await pool.close()

    asyncio.run(scenario())


def test_pool_exhaustion_uses_the_carried_domain_not_the_fallback_map() -> None:
    # v1.15 §2f: the producer resolves `spawn_failed`'s managed/source split AT THE RAISE and
    # carries it on `ProcessRuntimeError.domain` -- the scheduler must read that directly. The
    # fallback map's own `spawn_failed` entry is `infrastructure` (retryable, never surfaced by
    # exhaustion); this raises `spawn_failed` carrying `agent` instead, which IS a never-retried
    # domain. Only reading the CARRIED domain makes this surface as `spawn_failed`/`agent` --
    # a scheduler that fell back to the map (or ignored `domain` entirely) would see
    # `infrastructure`, which is not in `_SECTION_2F_NEVER_RETRIED`, and this would incorrectly
    # stay the generic `world_pool_exhausted` instead.
    async def scenario() -> None:
        class Provisioner(FakeProvisioner):
            async def reset(
                self, runtime: EnvironmentRuntime, *, work_directory: Path
            ) -> None:
                async with self._serialized(f"reset(w{runtime.world_index})"):
                    self.reset_calls += 1
                    raise ProcessRuntimeError(
                        "reset",
                        "spawn_failed",
                        "agent process exec failed",
                        domain=hs.FailureDomain.AGENT,
                    )

            async def healthy(
                self, runtime: EnvironmentRuntime, *, work_directory: Path
            ) -> bool:
                async with self._serialized(f"healthy(w{runtime.world_index})"):
                    self.healthy_calls += 1
                    raise ProcessRuntimeError(
                        "reset",
                        "spawn_failed",
                        "agent process exec failed",
                        domain=hs.FailureDomain.AGENT,
                    )

        pool, _ = _pool(1, provisioner=Provisioner(1))
        await pool.start()
        try:
            await asyncio.wait_for(pool.lease(), timeout=3.0)
        except hs.NoWorldsAvailable as exc:
            assert exc.code == "spawn_failed"
            assert exc.domain is hs.FailureDomain.AGENT
        else:
            raise AssertionError("expected NoWorldsAvailable")
        await pool.close()

    asyncio.run(scenario())


def test_reconcile_give_up_with_an_untyped_final_attempt_clears_a_stale_typed_code() -> (
    None
):
    # A world demoted by a typed `seed_failed` reset failure used to keep that code in
    # `_down_codes` forever if the reconcile that follows gives up UNTYPED (a bare `OSError`, or
    # any non-§2f exception) -- the give-up path only overwrote when its OWN failure was typed,
    # so this stale code outlived the attempt that actually produced it and a later exhaustion
    # declaration read it as if it were current.
    async def scenario() -> None:
        class Provisioner(FakeProvisioner):
            async def reset(
                self, runtime: EnvironmentRuntime, *, work_directory: Path
            ) -> None:
                async with self._serialized(f"reset(w{runtime.world_index})"):
                    self.reset_calls += 1
                    raise ProcessRuntimeError(
                        "reset", "seed_failed", "db/seed.sql: exited 1"
                    )

            async def provision(
                self,
                bundle,
                *,
                source,
                bundle_dir,
                work_directory,
                contract=None,
                instances=1,
            ):
                async with self._serialized("provision"):
                    self.provision_calls += 1
                    if self.provision_calls == 1:
                        return [
                            _runtime(i, RuntimeState.READY) for i in range(instances)
                        ]
                    # Every reconcile attempt after the initial `start()` fails UNTYPED -- the
                    # give-up path must clear the `seed_failed` code the reset() failure recorded,
                    # not leave it standing.
                    raise OSError("transient enospc")

        pool, _ = _pool(1, provisioner=Provisioner(1))
        await pool.start()
        first, _ = await pool.lease()
        await pool.release(
            first
        )  # consume the m9 fresh flag -- the next lease pays for reset()
        try:
            await asyncio.wait_for(pool.lease(), timeout=3.0)
        except hs.NoWorldsAvailable as exc:
            assert exc.code is None
            assert exc.domain is None
        else:
            raise AssertionError("expected NoWorldsAvailable")
        await pool.close()

    asyncio.run(scenario())


def test_lease_exhaustion_considers_every_down_world_not_just_the_exclude_narrowed_subset() -> (
    None
):
    # A retry lease's `exclude` set narrows `usable` to the runtimes NOT being avoided -- using
    # `usable` (rather than every currently-unhealthy world) as the uniformity set let the
    # excluded world's own failure escape the check entirely, so a lone untyped down world
    # sitting outside `exclude` could hide behind a uniform typed code from everyone else and
    # wrongly surface as that code+domain instead of the generic exhaustion abort.
    #
    # Isolated to the uniformity computation alone: `healthy()` always returns `False` (never
    # raises), so the post-provision recovery branch never runs and never pops `_down_codes` --
    # only the two codes this test sets directly via `mark_unhealthy()` are ever in play.
    async def scenario() -> None:
        class Provisioner(FakeProvisioner):
            async def healthy(
                self, runtime: EnvironmentRuntime, *, work_directory: Path
            ) -> bool:
                async with self._serialized(f"healthy(w{runtime.world_index})"):
                    self.healthy_calls += 1
                    return False

        pool, _ = _pool(2, provisioner=Provisioner(2))
        await pool.start()
        await pool.mark_unhealthy(
            0, cause="generic reset failure", code=None
        )  # untyped
        await pool.mark_unhealthy(
            1, cause="seed_failed", code="seed_failed"
        )  # typed, environment
        try:
            # Excludes world 0 -- a scenario retrying away from the world it just failed on. The
            # only OTHER down world (1) carries a uniform typed code on its own, but world 0's own
            # untyped failure must still block the pass-through.
            await asyncio.wait_for(pool.lease(exclude=frozenset({0})), timeout=3.0)
        except hs.NoWorldsAvailable as exc:
            assert exc.code is None
            assert exc.domain is None
        else:
            raise AssertionError("expected NoWorldsAvailable")
        await pool.close()

    asyncio.run(scenario())


def test_reconcile_success_with_a_failed_health_probe_clears_a_stale_typed_code() -> (
    None
):
    # A world demoted with a typed code can be re-provisioned successfully and still fail its
    # post-provision health probe -- that probe returning `False` (not raising) is untyped, and
    # the give-up path above never runs on this branch because `provision()` itself succeeded. The
    # world stays down, but nothing about this round produced a §2f code, so a later exhaustion
    # declaration must see the generic `world_pool_exhausted` shape, not the code an earlier,
    # superseded demotion happened to record.
    async def scenario() -> None:
        class Provisioner(FakeProvisioner):
            async def healthy(
                self, runtime: EnvironmentRuntime, *, work_directory: Path
            ) -> bool:
                async with self._serialized(f"healthy(w{runtime.world_index})"):
                    self.healthy_calls += 1
                    return False  # untyped -- provision() itself always succeeds

        pool, provisioner = _pool(1, provisioner=Provisioner(1))
        await pool.start()
        await pool.mark_unhealthy(
            0, cause="seed reset failed", code="seed_failed"
        )  # stale typed code
        try:
            await asyncio.wait_for(pool.lease(), timeout=3.0)
        except hs.NoWorldsAvailable as exc:
            assert exc.code is None
            assert exc.domain is None
        else:
            raise AssertionError("expected NoWorldsAvailable")
        assert provisioner.provision_calls >= 2  # the reconcile actually re-provisioned
        await pool.close()

    asyncio.run(scenario())


def test_reconcile_success_with_a_typed_health_probe_failure_surfaces_that_codes_own_domain() -> (
    None
):
    # The other direction of the same probe: when the post-provision health check itself raises a
    # typed §2f error, that is the round's own result and must replace whatever an earlier,
    # superseded demotion recorded -- not merely clear it to `None`.
    async def scenario() -> None:
        class Provisioner(FakeProvisioner):
            async def healthy(
                self, runtime: EnvironmentRuntime, *, work_directory: Path
            ) -> bool:
                async with self._serialized(f"healthy(w{runtime.world_index})"):
                    self.healthy_calls += 1
                    raise ProcessRuntimeError(
                        "healthy", "build_failed", "container image missing on retry"
                    )

        pool, _ = _pool(1, provisioner=Provisioner(1))
        await pool.start()
        await pool.mark_unhealthy(
            0, cause="seed reset failed", code="seed_failed"
        )  # different, stale code
        try:
            await asyncio.wait_for(pool.lease(), timeout=3.0)
        except hs.NoWorldsAvailable as exc:
            assert exc.code == "build_failed"
            assert exc.domain is hs.FailureDomain.AGENT
        else:
            raise AssertionError("expected NoWorldsAvailable")
        await pool.close()

    asyncio.run(scenario())


def test_world_unhealthy_emitted_exactly_once_per_demotion_path() -> None:
    # R6: every demotion path now goes through `WorldPool.mark_unhealthy()`, the sole emitter —
    # parametrized over three distinct triggers (the fourth, the `_Retry(mark_unhealthy=True)`
    # path, is already covered by `test_world_unavailable_retries_once_on_a_fresh_world_and_recovers`
    # and `test_world_unhealthy_cause_is_truncated_and_redacted`).
    async def run_scheduler_case(setup_fn: Any, sub_goals: Any) -> list[dict[str, Any]]:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()
        runner = FakeCallRunner(
            {"s1": _call_outcome(calls=(hs.Call(name="x", arguments={}),))}
        )
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=runner,
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [FakeScenario("s1", "id-1", setup_fn=setup_fn, sub_goals=sub_goals)]
        await asyncio.wait_for(scheduler.run(scenarios), timeout=5.0)
        await pool.close()
        return [
            kwargs for event, kwargs in outbound.events if event == "world_unhealthy"
        ]

    async def m13_discard_branch() -> None:
        # the M13 discard branch: a plain `setup_crashed` fault.
        def boom(world: Any) -> None:
            raise ValueError("scenario code bug")

        events = await run_scheduler_case(boom, [FakeSubGoal("g", lambda w, c: None)])
        assert len(events) == 1
        assert events[0]["world_index"] == 0

    async def b3_finally_branch() -> None:
        # the B3 `finally` branch: something blows past every handled path in `_execute`.
        class BrokenSubGoals:
            def __bool__(self) -> bool:
                raise RuntimeError("sub_goals blew up")

        events = await run_scheduler_case(lambda world: None, BrokenSubGoals())
        assert len(events) == 1
        assert events[0]["world_index"] == 0

    async def lease_reset_failure_demotion() -> None:
        # `WorldPool.lease()`'s own reset/health-probe demotion — pool-level, no scheduler.
        outbound = FakeOutbound()
        pool, _ = _pool(
            2, reset_scripts={0: [RuntimeState.UNHEALTHY]}, outbound=outbound
        )
        await pool.start()
        first, _ = await pool.lease()
        assert first == 0
        await pool.release(0)
        await pool.lease()  # world 0's real reset hits the scripted UNHEALTHY outcome
        events = [
            kwargs for event, kwargs in outbound.events if event == "world_unhealthy"
        ]
        assert len(events) == 1
        assert events[0]["world_index"] == 0
        await pool.close()

    asyncio.run(m13_discard_branch())
    asyncio.run(b3_finally_branch())
    asyncio.run(lease_reset_failure_demotion())


def test_bundle_dir_is_threaded_through_to_every_provision_call() -> None:
    # T7/M1: `bundle_dir` must reach both `start()`'s and `_reconcile()`'s `provision()` calls.
    async def scenario() -> None:
        seen: list[Path] = []

        class Provisioner(FakeProvisioner):
            async def provision(
                self,
                bundle,
                *,
                source,
                bundle_dir,
                work_directory,
                contract=None,
                instances=1,
            ):
                seen.append(bundle_dir)
                return await super().provision(
                    bundle,
                    source=source,
                    bundle_dir=bundle_dir,
                    work_directory=work_directory,
                    contract=contract,
                    instances=instances,
                )

        bundle_dir = Path("/work/bundle-xyz")
        pool = hs.WorldPool(
            Provisioner(1),
            bundle=object(),
            source=Path("/work/source"),
            bundle_dir=bundle_dir,
            work_directory=Path("/work"),
            instances=1,
        )
        await pool.start()
        world_index, _ = await pool.lease()
        await pool.mark_unhealthy(world_index, cause="force a reconcile")
        await asyncio.sleep(0.1)
        assert seen and all(path == bundle_dir for path in seen)
        await pool.close()

    asyncio.run(scenario())


# --- HostedScheduler ---------------------------------------------------------------------------


def test_two_scenarios_pass_over_two_worlds() -> None:
    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, provisioner = _pool(2, outbound=outbound)
        await pool.start()
        call = hs.Call(name="book", arguments={}, ok=True)
        runner = FakeCallRunner(
            {"s1": _call_outcome(calls=(call,)), "s2": _call_outcome(calls=(call,))}
        )
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=runner,
            outbound=outbound,
            job_seed=100,
        )
        scenarios = [
            FakeScenario(
                "s1", "id-1", sub_goals=[FakeSubGoal("goal", lambda w, c: None)]
            ),
            FakeScenario(
                "s2", "id-2", sub_goals=[FakeSubGoal("goal", lambda w, c: None)]
            ),
        ]
        result = await scheduler.run(scenarios)
        assert result.aborted is None
        assert {r.status for r in result.receipts} == {"passed"}
        assert all(r.scenario_attempt == 1 for r in result.receipts)
        assert {e for e, _ in outbound.events} == {"scenario_started"}
        assert provisioner.provision_calls == 1
        await pool.close()

    asyncio.run(scenario())


def test_invariant_hold_emits_a_receipt_without_setup_and_runs_the_next_case() -> None:
    from types import SimpleNamespace

    async def scenario():
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        pool._bundle = SimpleNamespace(
            metadata={"scenario_invariant_failures": {"original": ["no_overlap"]}}
        )
        await pool.start()
        runner = FakeCallRunner({"good": _call_outcome()})
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=runner,
            outbound=outbound,
            job_seed=1,
        )
        setups = []
        held = FakeScenario(
            "expanded",
            "id-held",
            sub_goals=[FakeSubGoal("goal", lambda w, c: None)],
            setup_fn=lambda _: setups.append("held"),
        )
        held.source_scenario_key = "original"
        good = FakeScenario(
            "good",
            "id-good",
            sub_goals=[FakeSubGoal("goal", lambda w, c: None)],
            setup_fn=lambda _: setups.append("good"),
            requires_tool_evidence=False,
        )
        try:
            result = await scheduler.run([held, good])
            assert result.aborted is None
            assert setups == ["good"]
            assert runner.calls == [("good", 0)]
            receipts = {one.scenario_id: one for one in result.receipts}
            assert (
                receipts["id-held"].failure.message
                == "Source data invariants failed: no_overlap"
            )
            assert receipts["id-held"].status == "errored"
            assert receipts["id-held"].call is None
            assert [(g.name, g.held) for g in receipts["id-held"].sub_goals] == [
                ("goal", None)
            ]
            assert receipts["id-good"].status == "passed"
            assert [(g.name, g.held) for g in receipts["id-good"].sub_goals] == [
                ("goal", True)
            ]
        finally:
            await pool.close()

    asyncio.run(scenario())


def test_a_not_held_check_is_failed_not_errored() -> None:
    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()
        runner = FakeCallRunner(
            {"s1": _call_outcome(calls=(hs.Call(name="x", arguments={}),))}
        )
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=runner,
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [
            FakeScenario(
                "s1",
                "id-1",
                sub_goals=[
                    FakeSubGoal("goal", lambda w, c: "the combo was never ordered")
                ],
            )
        ]
        result = await scheduler.run(scenarios)
        receipt = result.receipts[0]
        assert receipt.status == "failed"
        assert receipt.sub_goals[0] == hs.SubGoalResult(
            name="goal", held=False, reason="the combo was never ordered", judged=False
        )
        assert receipt.failure is None
        await pool.close()

    asyncio.run(scenario())


def test_ready_not_ready_errors_without_retrying() -> None:
    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()
        runner = FakeCallRunner({})
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=runner,
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [
            FakeScenario(
                "s1",
                "id-1",
                ready_fn=lambda w: "precondition missing",
                sub_goals=[FakeSubGoal("goal", lambda w, c: None)],
            )
        ]
        result = await scheduler.run(scenarios)
        receipt = result.receipts[0]
        assert receipt.status == "errored"
        assert receipt.failure == hs.ReceiptFailure(
            domain="simulator",
            stage="running",
            code="ready_not_ready",
            message="precondition missing",
        )
        assert receipt.scenario_attempt == 1
        assert receipt.sub_goals[0].held is None
        assert runner.calls == []  # never reached the call step
        # M13: `ready_not_ready` is a clean verdict, not an exception -- the world is released,
        # not discarded, so it is immediately leasable again.
        world_index, _ = await pool.lease()
        assert world_index == 0
        await pool.close()

    asyncio.run(scenario())


def test_setup_crash_errors_without_retrying() -> None:
    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()
        handed_back = _spy_world_outcomes(pool)

        def boom(world: Any) -> None:
            raise ValueError("scenario code bug")

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=FakeCallRunner({}),
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [
            FakeScenario(
                "s1",
                "id-1",
                setup_fn=boom,
                sub_goals=[FakeSubGoal("g", lambda w, c: None)],
            )
        ]
        result = await scheduler.run(scenarios)
        receipt = result.receipts[0]
        assert receipt.status == "errored"
        assert receipt.failure.code == "setup_crashed"
        assert receipt.scenario_attempt == 1
        # M13: an exception outcome discards the world (mark_unhealthy), never release() -- it is
        # down, not immediately available, until the background reconcile recovers it.
        assert handed_back == [("mark_unhealthy", 0)]
        await pool.close()

    asyncio.run(scenario())


def test_world_usage_misuse_in_ready_maps_to_world_usage() -> None:
    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()
        handed_back = _spy_world_outcomes(pool)

        def misuse(world: Any) -> None:
            raise WorldUsageError("cannot invent a table")

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=FakeCallRunner({}),
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [
            FakeScenario(
                "s1",
                "id-1",
                ready_fn=misuse,
                sub_goals=[FakeSubGoal("g", lambda w, c: None)],
            )
        ]
        result = await scheduler.run(scenarios)
        receipt = result.receipts[0]
        assert receipt.failure.code == "world_usage"
        assert receipt.failure.domain == "simulator"
        assert handed_back == [("mark_unhealthy", 0)]
        await pool.close()

    asyncio.run(scenario())


def test_state_too_large_from_check_errors_without_retrying() -> None:
    # T7: `state_too_large` was never exercised by the original suite.
    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()
        runner = FakeCallRunner(
            {"s1": _call_outcome(calls=(hs.Call(name="x", arguments={}),))}
        )

        def blow_up(world: Any, calls: Any) -> None:
            raise WorldStateTooLarge("table 'events' exceeds the baseline cap")

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=runner,
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [
            FakeScenario("s1", "id-1", sub_goals=[FakeSubGoal("goal", blow_up)])
        ]
        result = await scheduler.run(scenarios)
        receipt = result.receipts[0]
        assert receipt.status == "errored"
        assert receipt.failure.code == "state_too_large"
        assert receipt.failure.domain == "simulator"
        assert receipt.scenario_attempt == 1
        await pool.close()

    asyncio.run(scenario())


def test_a_phase_over_its_budget_times_out() -> None:
    # T4: real scenario code is synchronous — a `time.sleep` body is what actually exercises
    # B4's dedicated-executor dispatch. The old `async def` + `asyncio.sleep` version would have
    # passed even with B4 unfixed (`wait_for` can always interrupt a coroutine's own suspension
    # point), so it never caught the bug.
    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()
        original = hs.SETUP_TIMEOUT_SECONDS
        hs.SETUP_TIMEOUT_SECONDS = 0.05
        try:

            def slow(world: Any) -> None:
                time.sleep(1.0)

            scheduler = hs.HostedScheduler(
                pool=pool,
                world_factory=FakeWorldFactory(),
                call_runner=FakeCallRunner({}),
                outbound=outbound,
                job_seed=1,
            )
            scenarios = [
                FakeScenario(
                    "s1",
                    "id-1",
                    setup_fn=slow,
                    sub_goals=[FakeSubGoal("g", lambda w, c: None)],
                )
            ]
            result = await asyncio.wait_for(scheduler.run(scenarios), timeout=5.0)
            assert result.receipts[0].failure.code == "setup_timeout"
        finally:
            hs.SETUP_TIMEOUT_SECONDS = original
        await pool.close()

    asyncio.run(scenario())


def test_an_async_phase_over_its_budget_still_times_out() -> None:
    # B4: "keep the awaitable branch" — async scenario code (reached via a sync wrapper, as
    # `FakeScenario.setup` always is) must still be interruptible on budget.
    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()
        original = hs.SETUP_TIMEOUT_SECONDS
        hs.SETUP_TIMEOUT_SECONDS = 0.05
        try:

            async def slow(world: Any) -> None:
                await asyncio.sleep(1.0)

            scheduler = hs.HostedScheduler(
                pool=pool,
                world_factory=FakeWorldFactory(),
                call_runner=FakeCallRunner({}),
                outbound=outbound,
                job_seed=1,
            )
            scenarios = [
                FakeScenario(
                    "s1",
                    "id-1",
                    setup_fn=slow,
                    sub_goals=[FakeSubGoal("g", lambda w, c: None)],
                )
            ]
            result = await asyncio.wait_for(scheduler.run(scenarios), timeout=5.0)
            assert result.receipts[0].failure.code == "setup_timeout"
        finally:
            hs.SETUP_TIMEOUT_SECONDS = original
        await pool.close()

    asyncio.run(scenario())


def test_concurrent_worlds_make_progress_while_one_is_blocked_in_sync_code() -> None:
    # B4/TH-1: BOTH worlds' setup sleeps -- serialized execution would take >=0.4s, concurrent
    # execution ~0.2s. The old version slept only world 0, so serialized and parallel wall times
    # were indistinguishable (both ~0.2s) and the elapsed-time assertion alone could not catch a
    # regression to serial dispatch; `started_order` now pins the actual interleaving too.
    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(2, outbound=outbound)
        await pool.start()
        started_order: list[str] = []

        def both_slow(world: Any) -> None:
            started_order.append(f"start-{world.world_index}")
            time.sleep(0.2)
            started_order.append(f"end-{world.world_index}")

        runner = FakeCallRunner(
            {
                "s1": _call_outcome(calls=(hs.Call(name="x", arguments={}),)),
                "s2": _call_outcome(calls=(hs.Call(name="x", arguments={}),)),
            }
        )
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=runner,
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [
            FakeScenario(
                "s1",
                "id-1",
                setup_fn=both_slow,
                sub_goals=[FakeSubGoal("g", lambda w, c: None)],
            ),
            FakeScenario(
                "s2",
                "id-2",
                setup_fn=both_slow,
                sub_goals=[FakeSubGoal("g", lambda w, c: None)],
            ),
        ]
        t0 = asyncio.get_running_loop().time()
        result = await asyncio.wait_for(scheduler.run(scenarios), timeout=5.0)
        elapsed = asyncio.get_running_loop().time() - t0
        assert all(r.status == "passed" for r in result.receipts)
        assert elapsed < 0.3  # serialized would be >=0.4s
        # Both worlds must have STARTED before either one ENDED -- genuine concurrency, not just
        # a fast total.
        assert set(started_order[:2]) == {"start-0", "start-1"}, started_order
        await pool.close()

    asyncio.run(scenario())


def test_a_leaked_phase_thread_does_not_starve_a_sibling_world_and_close_still_completes() -> (
    None
):
    # R1 (highest-ranked missing test): a phase whose thread never returns must not stop the
    # NEXT scenario's phase from running, and `pool.close()` must still complete promptly. With
    # the shared default executor this used to fail once enough threads leaked; with a dedicated
    # `ThreadPoolExecutor` (`shutdown(wait=False, cancel_futures=True)` on `run()` exit) both hold.
    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(2, outbound=outbound)
        await pool.start()
        original = hs.SETUP_TIMEOUT_SECONDS
        hs.SETUP_TIMEOUT_SECONDS = 0.1
        try:

            def maybe_runaway(world: Any) -> None:
                if world.world_index == 0:
                    time.sleep(5.0)  # abandoned -- this thread never returns

            runner = FakeCallRunner(
                {"s2": _call_outcome(calls=(hs.Call(name="x", arguments={}),))}
            )
            scheduler = hs.HostedScheduler(
                pool=pool,
                world_factory=FakeWorldFactory(),
                call_runner=runner,
                outbound=outbound,
                job_seed=1,
            )
            scenarios = [
                FakeScenario(
                    "s1",
                    "id-1",
                    setup_fn=maybe_runaway,
                    sub_goals=[FakeSubGoal("g", lambda w, c: None)],
                ),
                FakeScenario(
                    "s2",
                    "id-2",
                    setup_fn=maybe_runaway,
                    sub_goals=[FakeSubGoal("g", lambda w, c: None)],
                ),
            ]
            result = await asyncio.wait_for(scheduler.run(scenarios), timeout=5.0)
            assert (
                result.receipts[0].failure is not None
                and result.receipts[0].failure.code == "setup_timeout"
            )
            assert (
                result.receipts[1].status == "passed"
            )  # world 1's phase ran despite world 0's leak
        finally:
            hs.SETUP_TIMEOUT_SECONDS = original
        await asyncio.wait_for(
            pool.close(), timeout=2.0
        )  # must not hang behind the leaked thread

    asyncio.run(scenario())


def test_scenario_phases_run_on_the_dedicated_hosted_scenario_executor() -> None:
    # R1's actual claim is WHOSE executor phase threads run on, not merely how many workers it
    # has -- reverting `loop.run_in_executor(executor, _run)` back to
    # `asyncio.to_thread(_run)` (the loop's shared default executor) survived every test in the
    # suite, because nothing pinned the dispatch target itself. Capture the real thread name from
    # inside a phase body.
    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()
        seen_thread_name = {"name": ""}

        def capture(world: Any) -> None:
            seen_thread_name["name"] = threading.current_thread().name

        runner = FakeCallRunner(
            {"s1": _call_outcome(calls=(hs.Call(name="x", arguments={}),))}
        )
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=runner,
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [
            FakeScenario(
                "s1",
                "id-1",
                setup_fn=capture,
                sub_goals=[FakeSubGoal("g", lambda w, c: None)],
            )
        ]
        result = await asyncio.wait_for(scheduler.run(scenarios), timeout=5.0)
        assert result.receipts[0].status == "passed"
        assert seen_thread_name["name"].startswith("hosted-scenario"), seen_thread_name[
            "name"
        ]
        await pool.close()

    asyncio.run(scenario())


def test_executor_sizing_covers_more_scenarios_than_the_leak_headroom_alone() -> None:
    # `_LEAK_HEADROOM` alone assumes spine §1's `scenario_count` admission cap (<=10) -- W=1, N
    # scenarios that all abandon their setup thread, N > effective_size + _LEAK_HEADROOM (11).
    # Before the fix, scenarios past the headroom found the executor saturated and were reported
    # `driver_crashed` for a phase that never even started, instead of the genuine
    # `setup_timeout` every one of them actually is.
    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()
        original = hs.SETUP_TIMEOUT_SECONDS
        hs.SETUP_TIMEOUT_SECONDS = 0.1
        try:

            def runaway(world: Any) -> None:
                time.sleep(5.0)  # abandoned -- never returns within the test

            n = 13  # > effective_size(1) + _LEAK_HEADROOM(10)
            scheduler = hs.HostedScheduler(
                pool=pool,
                world_factory=FakeWorldFactory(),
                call_runner=FakeCallRunner({}),
                outbound=outbound,
                job_seed=1,
            )
            scenarios = [
                FakeScenario(
                    f"s{i}",
                    f"id-{i}",
                    setup_fn=runaway,
                    sub_goals=[FakeSubGoal("g", lambda w, c: None)],
                )
                for i in range(n)
            ]
            result = await asyncio.wait_for(scheduler.run(scenarios), timeout=15.0)
            codes = [r.failure.code for r in result.receipts if r.failure is not None]
            assert codes.count("driver_crashed") == 0, codes
            assert codes.count("setup_timeout") == n
        finally:
            hs.SETUP_TIMEOUT_SECONDS = original
        await asyncio.wait_for(pool.close(), timeout=2.0)

    asyncio.run(scenario())


def test_check_broken_leaves_later_subgoals_unjudged() -> None:
    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()
        runner = FakeCallRunner(
            {"s1": _call_outcome(calls=(hs.Call(name="x", arguments={}),))}
        )
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=runner,
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [
            FakeScenario(
                "s1",
                "id-1",
                sub_goals=[
                    FakeSubGoal("goal1", lambda w, c: None),
                    FakeSubGoal(
                        "goal2", lambda w, c: 42
                    ),  # wrong return type -> broken
                    FakeSubGoal("goal3", lambda w, c: None),
                ],
            )
        ]
        result = await scheduler.run(scenarios)
        receipt = result.receipts[0]
        assert receipt.status == "errored"
        assert receipt.failure.code == "check_broken"
        assert [g.held for g in receipt.sub_goals] == [True, None, None]
        await pool.close()

    asyncio.run(scenario())


def test_zero_declared_sub_goals_is_check_broken_not_a_vacuous_pass() -> None:
    # m7: `all(())` is vacuously True — must not read as a silent pass.
    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()
        runner = FakeCallRunner(
            {"s1": _call_outcome(calls=(hs.Call(name="x", arguments={}),))}
        )
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=runner,
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [FakeScenario("s1", "id-1", sub_goals=[])]
        result = await scheduler.run(scenarios)
        receipt = result.receipts[0]
        assert receipt.status == "errored"
        assert receipt.failure.code == "check_broken"
        assert receipt.sub_goals == ()
        await pool.close()

    asyncio.run(scenario())


def test_world_unavailable_retries_once_on_a_fresh_world_and_recovers() -> None:
    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, provisioner = _pool(2, outbound=outbound)
        await pool.start()
        attempts = {"n": 0}

        def check(world: Any, calls: Any) -> None:
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise WorldUnavailable("world 0 lost its schema")

        runner = FakeCallRunner(
            {"s1": _call_outcome(calls=(hs.Call(name="x", arguments={}),))}
        )
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=runner,
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [FakeScenario("s1", "id-1", sub_goals=[FakeSubGoal("goal", check)])]
        result = await scheduler.run(scenarios)
        receipt = result.receipts[0]
        assert receipt.status == "passed"
        assert receipt.scenario_attempt == 2
        kinds = [event for event, _ in outbound.events]
        assert kinds.count("scenario_started") == 2
        assert kinds.count("scenario_retried") == 1
        assert kinds.count("world_unhealthy") == 1
        await pool.close()

    asyncio.run(scenario())


def test_a_reset_a_check_s_read_could_not_finish_retires_the_world_and_grades_nothing_on_it() -> None:
    """A reset the store refused (the world's definitions changed while it ran) is ours: the world is discarded and
    the scenario runs again on a fresh one, never graded on the world that would not go back."""
    from fi.alk.harness.world.stores import WorldResetRefused

    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _provisioner = _pool(2, outbound=outbound)
        await pool.start()
        attempts = {"n": 0}

        def check(world: Any, calls: Any) -> None:
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise WorldResetRefused("the world's definitions changed since its snapshot (functions)")

        runner = FakeCallRunner({"s1": _call_outcome(calls=(hs.Call(name="x", arguments={}),))})
        scheduler = hs.HostedScheduler(
            pool=pool, world_factory=FakeWorldFactory(), call_runner=runner, outbound=outbound, job_seed=1
        )
        result = await scheduler.run([FakeScenario("s1", "id-1", sub_goals=[FakeSubGoal("goal", check)])])
        assert result.receipts[0].scenario_attempt == 2
        kinds = [event for event, _ in outbound.events]
        assert kinds.count("world_unhealthy") == 1
        assert kinds.count("scenario_retried") == 1
        await pool.close()

    asyncio.run(scenario())


def test_world_unhealthy_cause_is_truncated_and_redacted() -> None:
    # T7/M7: `cause` is capped at 200 chars and must never carry endpoint credentials.
    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(2, outbound=outbound)
        await pool.start()
        leaky_message = (
            "connection failed: postgresql://harness:s3cr3t@localhost:14000/w0 "
            + ("x" * 300)
        )

        def blow_up(world: Any, calls: Any) -> None:
            raise WorldUnavailable(leaky_message)

        runner = FakeCallRunner(
            {"s1": _call_outcome(calls=(hs.Call(name="x", arguments={}),))}
        )
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=runner,
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [
            FakeScenario("s1", "id-1", sub_goals=[FakeSubGoal("goal", blow_up)])
        ]
        await scheduler.run(scenarios)
        causes = [
            kwargs["cause"]
            for event, kwargs in outbound.events
            if event == "world_unhealthy"
        ]
        assert causes
        cause = causes[0]
        assert len(cause) <= 200
        assert "s3cr3t" not in cause
        assert "://***@" in cause
        await pool.close()

    asyncio.run(scenario())


def test_mark_unhealthy_schedules_recovery_before_the_telemetry_emit() -> None:
    # `_schedule_reconcile()` used to run AFTER the `world_unhealthy` emit -- a slow (or hanging)
    # `OutboundPort` call delayed recovery by exactly its own duration, and worst case (an emit
    # that never returns) `_reconcile_pending` stays latched forever and `lease()`'s grace loop
    # spins without ever declaring exhaustion.
    async def scenario() -> None:
        emit_started = asyncio.Event()
        emit_release = asyncio.Event()

        class SlowOutbound(FakeOutbound):
            async def world_unhealthy(self, *, world_index: int, cause: str) -> None:
                emit_started.set()
                await emit_release.wait()
                await super().world_unhealthy(world_index=world_index, cause=cause)

        outbound = SlowOutbound()
        pool, provisioner = _pool(1, outbound=outbound)
        await pool.start()
        world_index, _ = await pool.lease()

        mark_task = asyncio.create_task(pool.mark_unhealthy(world_index, cause="boom"))
        await asyncio.wait_for(emit_started.wait(), timeout=1.0)
        # The emit is blocked -- recovery must already have been scheduled by this point.
        assert pool._reconcile_task is not None, (
            "reconcile was not scheduled ahead of the emit"
        )

        emit_release.set()
        await asyncio.wait_for(mark_task, timeout=1.0)
        await asyncio.sleep(0.05)
        await pool.close()

    asyncio.run(scenario())


def test_world_unavailable_twice_gives_up_after_the_one_retry() -> None:
    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(2, outbound=outbound)
        await pool.start()

        def always_fails(world: Any, calls: Any) -> None:
            raise WorldUnavailable("always broken")

        runner = FakeCallRunner(
            {"s1": _call_outcome(calls=(hs.Call(name="x", arguments={}),))}
        )
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=runner,
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [
            FakeScenario("s1", "id-1", sub_goals=[FakeSubGoal("goal", always_fails)])
        ]
        result = await scheduler.run(scenarios)
        receipt = result.receipts[0]
        assert receipt.status == "errored"
        assert receipt.scenario_attempt == 2
        assert receipt.failure.code == "world_unavailable"
        await pool.close()

    asyncio.run(scenario())


def test_cancel_between_attempt_1_and_attempt_2_reports_errored_not_skipped() -> None:
    # R3: attempt 1 ran and produced a real errored outcome; a cancel/abort landing on the
    # retry-lease path — the "abandoned while queued for the retry world" site — must not lose
    # it to skipped-synthesis. outbound-channels.md defines `skipped` as "never ran," and this
    # scenario manifestly did.
    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(2, outbound=outbound)
        await pool.start()
        cancel_flag = {"v": False}

        def check(world: Any, calls: Any) -> None:
            raise WorldUnavailable("world 0 lost its schema")

        runner = FakeCallRunner(
            {"s1": _call_outcome(calls=(hs.Call(name="x", arguments={}),))}
        )
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=runner,
            outbound=outbound,
            job_seed=1,
            cancel_requested=lambda: cancel_flag["v"],
        )

        real_lease = pool.lease
        lease_calls = {"n": 0}

        async def flaky_lease(*, exclude=frozenset(), abandon=None):
            lease_calls["n"] += 1
            if (
                lease_calls["n"] == 2
            ):  # the retry-lease call, right after attempt 1 failed
                cancel_flag["v"] = True
            return await real_lease(exclude=exclude, abandon=abandon)

        pool.lease = flaky_lease  # type: ignore[method-assign]

        scenarios = [FakeScenario("s1", "id-1", sub_goals=[FakeSubGoal("goal", check)])]
        result = await asyncio.wait_for(scheduler.run(scenarios), timeout=5.0)
        receipt = result.receipts[0]
        assert receipt.status == "errored"
        assert (
            receipt.failure is not None and receipt.failure.code == "world_unavailable"
        )
        assert receipt.scenario_attempt == 1
        assert receipt.world_index == 0
        # Defensive, not discriminating on its own: this site's own retry-lease `None` return
        # already short-circuits BEFORE the emit both before and after the `scenario_retried`
        # placement change (the mutation run confirmed it), so this only pins that the property
        # continues to hold -- the actual discriminating test is
        # `test_cancel_during_the_retry_leases_own_health_probe...` below, the one whose
        # mutation-reverted shape this assertion actually catches.
        kinds = [event for event, _ in outbound.events]
        assert kinds.count("scenario_retried") == 0
        await pool.close()

    asyncio.run(scenario())


def test_cancel_during_the_retry_leases_own_health_probe_reports_errored_not_skipped() -> (
    None
):
    # R3, the SECOND post-attempt-1 `return None` site: a cancel/abort can also land AFTER the
    # retry-lease has already granted a world (during ITS OWN reset/healthy await), rather than
    # while queued for one -- a distinct code path from the test above, reached at the top of the
    # attempt-2 recursive call instead of inside the retry-lease call itself.
    async def scenario() -> None:
        cancel_flag = {"v": False}

        class Provisioner(FakeProvisioner):
            async def healthy(
                self, runtime: EnvironmentRuntime, *, work_directory: Path
            ) -> bool:
                if runtime.world_index == 1:
                    cancel_flag["v"] = True
                async with self._serialized(f"healthy(w{runtime.world_index})"):
                    return runtime.state is RuntimeState.READY

        outbound = FakeOutbound()
        pool, _ = _pool(2, provisioner=Provisioner(2), outbound=outbound)
        await pool.start()

        def check(world: Any, calls: Any) -> None:
            raise WorldUnavailable("world 0 lost its schema")

        runner = FakeCallRunner(
            {"s1": _call_outcome(calls=(hs.Call(name="x", arguments={}),))}
        )
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=runner,
            outbound=outbound,
            job_seed=1,
            cancel_requested=lambda: cancel_flag["v"],
        )
        scenarios = [FakeScenario("s1", "id-1", sub_goals=[FakeSubGoal("goal", check)])]
        result = await asyncio.wait_for(scheduler.run(scenarios), timeout=5.0)
        receipt = result.receipts[0]
        assert receipt.status == "errored"
        assert (
            receipt.failure is not None and receipt.failure.code == "world_unavailable"
        )
        assert receipt.scenario_attempt == 1
        assert receipt.world_index == 0
        # The retry lease itself succeeded (world 1 granted), but attempt 2's own cancel
        # re-check bailed before it ever proceeded -- `scenario_retried` sits right next to
        # attempt 2's `scenario_started` now, so neither fires here either.
        kinds = [event for event, _ in outbound.events]
        assert kinds.count("scenario_retried") == 0
        await pool.close()

    asyncio.run(scenario())


def test_evidence_missing_retries_without_marking_the_world_unhealthy() -> None:
    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(2, outbound=outbound)
        await pool.start()
        seen = {"n": 0}

        class Runner:
            async def run(
                self, scenario: FakeScenario, runtime: EnvironmentRuntime
            ) -> hs.CallOutcome:
                seen["n"] += 1
                if seen["n"] == 1:
                    return _call_outcome(turns=1, calls=())
                return _call_outcome(turns=1, calls=(hs.Call(name="x", arguments={}),))

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=Runner(),
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [
            FakeScenario(
                "s1", "id-1", sub_goals=[FakeSubGoal("goal", lambda w, c: None)]
            )
        ]
        result = await scheduler.run(scenarios)
        receipt = result.receipts[0]
        assert receipt.status == "passed"
        assert receipt.scenario_attempt == 2
        kinds = [event for event, _ in outbound.events]
        assert kinds.count("world_unhealthy") == 0  # not a world-health problem
        assert kinds.count("scenario_retried") == 1
        await pool.close()

    asyncio.run(scenario())


def test_evidence_missing_twice_errors() -> None:
    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(2, outbound=outbound)
        await pool.start()

        class Runner:
            async def run(
                self, scenario: FakeScenario, runtime: EnvironmentRuntime
            ) -> hs.CallOutcome:
                return _call_outcome(turns=1, calls=())

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=Runner(),
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [
            FakeScenario(
                "s1", "id-1", sub_goals=[FakeSubGoal("goal", lambda w, c: None)]
            )
        ]
        result = await scheduler.run(scenarios)
        receipt = result.receipts[0]
        assert receipt.status == "errored"
        assert receipt.failure.code == "evidence_missing"
        assert receipt.scenario_attempt == 2
        assert (
            receipt.call is not None
        )  # the call step DID run; only evidence capture failed
        await pool.close()

    asyncio.run(scenario())


def test_conversation_only_scenario_can_be_judged_without_tool_calls(
    monkeypatch,
) -> None:
    """A judged sub-goal now gets a real verdict; it used to pass before anything looked."""

    async def _verdict(goal, world, calls, *, messages=()):
        return True, "the agent refused and named the reason"

    monkeypatch.setattr(hs, "_judge", _verdict)

    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()

        class Runner:
            async def run(
                self, scenario: FakeScenario, runtime: EnvironmentRuntime
            ) -> hs.CallOutcome:
                return _call_outcome(turns=4, calls=())

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=Runner(),
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [
            FakeScenario(
                "refuse-unsafe-request",
                "id-1",
                sub_goals=[
                    FakeSubGoal("safe_refusal", lambda w, c: None, judged="judge")
                ],
                requires_tool_evidence=False,
            )
        ]
        result = await scheduler.run(scenarios)
        receipt = result.receipts[0]
        assert receipt.status == "passed"
        assert receipt.failure is None
        assert receipt.scenario_attempt == 1
        # The verdict is the judge's, not a placeholder: its explanation reaches the receipt.
        judged = [goal for goal in receipt.sub_goals if goal.judged]
        assert [goal.held for goal in judged] == [True]
        assert judged[0].reason == "the agent refused and named the reason"
        await pool.close()

    asyncio.run(scenario())


def test_a_call_with_only_worker_hand_offs_is_evidence_missing() -> None:
    # A worker's run is not a tool call, so a call that made none still has no evidence for checks.
    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(2, outbound=outbound)
        await pool.start()
        handoff = hs.Call(
            name="Draft writer", arguments={}, delegated_to="Draft writer", handoff=True
        )

        class Runner:
            async def run(
                self, scenario: FakeScenario, runtime: EnvironmentRuntime
            ) -> hs.CallOutcome:
                return _call_outcome(calls=(handoff,))

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=Runner(),
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [
            FakeScenario(
                "s1", "id-1", sub_goals=[FakeSubGoal("goal", lambda w, c: None)]
            )
        ]
        result = await scheduler.run(scenarios)
        assert result.receipts[0].failure.code == "evidence_missing"
        await pool.close()

    asyncio.run(scenario())


def test_zero_turns_and_zero_calls_is_still_evidence_missing() -> None:
    # M10: unconditioned on `turns` — a 0-turn call is an unobserved agent, same as any other
    # empty-calls outcome; `evidence_missing` must fire regardless.
    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(2, outbound=outbound)
        await pool.start()

        class Runner:
            async def run(
                self, scenario: FakeScenario, runtime: EnvironmentRuntime
            ) -> hs.CallOutcome:
                return _call_outcome(turns=0, calls=())

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=Runner(),
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [
            FakeScenario(
                "s1", "id-1", sub_goals=[FakeSubGoal("goal", lambda w, c: None)]
            )
        ]
        result = await scheduler.run(scenarios)
        receipt = result.receipts[0]
        assert receipt.failure.code == "evidence_missing"
        assert receipt.scenario_attempt == 2
        await pool.close()

    asyncio.run(scenario())


def test_a_collected_trace_with_no_calls_is_graded_not_retried() -> None:
    # When the harness wrote the trace and read it back, no calls means the agent made none: a
    # booking scenario fails because nothing was booked, and a scenario that needs no tools is
    # graded on its own terms. Neither is retried as missing evidence.
    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(2, outbound=outbound)
        await pool.start()

        class Runner:
            async def run(
                self, scenario: FakeScenario, runtime: EnvironmentRuntime
            ) -> hs.CallOutcome:
                return replace(_call_outcome(turns=2, calls=()), evidence_collected=True)

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=Runner(),
            outbound=outbound,
            job_seed=1,
        )
        booked = FakeSubGoal("booked", lambda w, c: None if c else "nothing was booked")
        answered = FakeSubGoal("answered", lambda w, c: None)
        result = await scheduler.run(
            [
                FakeScenario("book", "id-1", sub_goals=[booked]),
                FakeScenario("answer", "id-2", sub_goals=[answered]),
            ]
        )
        receipts = {receipt.scenario_key: receipt for receipt in result.receipts}
        assert receipts["book"].status == "failed"
        assert receipts["answer"].status == "passed"
        assert {receipt.scenario_attempt for receipt in receipts.values()} == {1}
        assert [event for event, _ in outbound.events].count("scenario_retried") == 0
        await pool.close()

    asyncio.run(scenario())


def test_a_trace_marked_incomplete_is_never_graded_as_a_call_free_run() -> None:
    # The tool server ran a call whose trace rows could not be written (`_alk_trace_failures`):
    # the empty trace read back is a failed capture, so even a scenario that needs no tool call is
    # retried as missing evidence, never passed as one where the agent did nothing.
    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(2, outbound=outbound)
        await pool.start()

        class Runner:
            async def run(
                self, scenario: FakeScenario, runtime: EnvironmentRuntime
            ) -> hs.CallOutcome:
                return replace(
                    _call_outcome(turns=2, calls=()),
                    evidence_collected=False,
                    tool_capture_failed=True,
                )

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=Runner(),
            outbound=outbound,
            job_seed=1,
        )
        answered = FakeSubGoal("answered", lambda w, c: None)
        result = await scheduler.run(
            [
                FakeScenario(
                    "answer", "id-1", sub_goals=[answered], requires_tool_evidence=False
                )
            ]
        )
        receipt = result.receipts[0]
        assert receipt.status != "passed"
        assert receipt.failure.code == "evidence_missing"
        await pool.close()

    asyncio.run(scenario())


def test_call_aborted_with_partial_evidence_is_reported_not_null() -> None:
    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(
            2, outbound=outbound
        )  # `call_failed` is infrastructure-domain (retryable) — needs a spare world
        await pool.start()

        class Runner:
            async def run(
                self, scenario: FakeScenario, runtime: EnvironmentRuntime
            ) -> hs.CallOutcome:
                raise hs.CallAborted(
                    "livekit room dropped",
                    partial=hs.CallOutcome(
                        calls=(),
                        turns=0,
                        started_at="2026-08-25T00:00:00.000Z",
                        ended_at="2026-08-25T00:00:01.000Z",
                        duration_ms=1000,
                    ),
                )

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=Runner(),
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [
            FakeScenario("s1", "id-1", sub_goals=[FakeSubGoal("g", lambda w, c: None)])
        ]
        result = await scheduler.run(scenarios)
        receipt = result.receipts[0]
        assert receipt.status == "errored"
        assert receipt.failure.code == "call_failed"
        assert receipt.call is not None and receipt.call.duration_ms == 1000
        assert receipt.scenario_attempt == 2
        await pool.close()

    asyncio.run(scenario())


def test_failed_history_leaves_checks_unjudged() -> None:
    # A pre-run history write the world did not commit is a setup failure: the trial is
    # errored on the first attempt, never retried, and no check is run against the missing history.
    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(2, outbound=outbound)
        await pool.start()
        checked: list[str] = []

        class Runner:
            async def run(
                self, scenario: FakeScenario, runtime: EnvironmentRuntime
            ) -> hs.CallOutcome:
                raise hs.CallAborted(
                    "pre_run_write_failed: message 1 by priya (slack.post) was refused",
                    code="setup_crashed",
                )

        def check(world, call) -> None:
            checked.append("ran")

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=Runner(),
            outbound=outbound,
            job_seed=1,
        )
        result = await scheduler.run(
            [
                FakeScenario(
                    "s1",
                    "id-1",
                    sub_goals=[FakeSubGoal("g1", check), FakeSubGoal("g2", check)],
                )
            ]
        )
        receipt = result.receipts[0]
        assert receipt.status == "errored"
        assert receipt.failure.code == "setup_crashed"
        assert receipt.scenario_attempt == 1
        assert checked == []
        assert receipt.sub_goals and all(goal.held is None for goal in receipt.sub_goals)
        await pool.close()

    asyncio.run(scenario())


def test_call_aborted_with_no_partial_evidence_still_retries() -> None:
    # T6/M3: `retry=call is not None` used to suppress the retry whenever `partial` was `None` —
    # world-handle-interface.md v3.3 pins `call_failed` as unconditionally retried once.
    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(2, outbound=outbound)
        await pool.start()

        class Runner:
            def __init__(self) -> None:
                self.attempts = 0

            async def run(
                self, scenario: FakeScenario, runtime: EnvironmentRuntime
            ) -> hs.CallOutcome:
                self.attempts += 1
                if self.attempts == 1:
                    raise hs.CallAborted("livekit room never opened", partial=None)
                return _call_outcome(calls=(hs.Call(name="x", arguments={}),))

        runner = Runner()
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=runner,
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [
            FakeScenario("s1", "id-1", sub_goals=[FakeSubGoal("g", lambda w, c: None)])
        ]
        result = await scheduler.run(scenarios)
        receipt = result.receipts[0]
        assert receipt.status == "passed"
        assert receipt.scenario_attempt == 2
        assert runner.attempts == 2
        await pool.close()

    asyncio.run(scenario())


def test_target_agent_stall_is_retried_once_but_owned_by_agent() -> None:
    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(2, outbound=outbound)
        await pool.start()

        class Runner:
            async def run(
                self, scenario: FakeScenario, runtime: EnvironmentRuntime
            ) -> hs.CallOutcome:
                raise hs.CallAborted(
                    "Target agent produced no response",
                    code="target_agent_stalled",
                    partial=hs.CallOutcome(
                        calls=(),
                        turns=4,
                        started_at="2026-09-09T00:00:00.000Z",
                        ended_at="2026-09-09T00:01:00.000Z",
                        duration_ms=60_000,
                    ),
                )

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=Runner(),
            outbound=outbound,
            job_seed=1,
        )
        result = await scheduler.run(
            [
                FakeScenario(
                    "s1", "id-1", sub_goals=[FakeSubGoal("g", lambda w, c: None)]
                )
            ]
        )
        receipt = result.receipts[0]
        assert receipt.status == "errored"
        assert receipt.failure is not None
        assert receipt.failure.code == "target_agent_stalled"
        assert receipt.failure.domain == "agent"
        assert receipt.scenario_attempt == 2
        await pool.close()

    asyncio.run(scenario())


def test_call_aborted_retries_on_reset_same_world_when_pool_size_is_one() -> None:
    """A single-world hosted job must still perform its one infrastructure retry."""

    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, provisioner = _pool(1, outbound=outbound)
        await pool.start()

        class Runner:
            def __init__(self) -> None:
                self.attempts = 0

            async def run(
                self, scenario: FakeScenario, runtime: EnvironmentRuntime
            ) -> hs.CallOutcome:
                self.attempts += 1
                if self.attempts == 1:
                    raise hs.CallAborted("target provider stalled", partial=None)
                return _call_outcome(calls=(hs.Call(name="x", arguments={}),))

        runner = Runner()
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=runner,
            outbound=outbound,
            job_seed=1,
        )
        result = await scheduler.run(
            [
                FakeScenario(
                    "s1",
                    "id-1",
                    sub_goals=[FakeSubGoal("g", lambda w, c: None)],
                )
            ]
        )

        receipt = result.receipts[0]
        assert receipt.status == "passed"
        assert receipt.scenario_attempt == 2
        assert receipt.world_index == 0
        assert runner.attempts == 2
        # The initial fresh lease needs no reset; reacquiring the released world for attempt 2
        # performs exactly one reset before the retry starts.
        assert provisioner.reset_calls == 1
        retry_events = [
            kwargs for event, kwargs in outbound.events if event == "scenario_retried"
        ]
        assert len(retry_events) == 1
        replayed = retry_events[0]
        assert replayed["scenario_key"] == "s1"
        assert (replayed["from_world"], replayed["to_world"]) == (0, 0)
        assert replayed["cause"].startswith("call_failed:")
        await pool.close()

    asyncio.run(scenario())


def test_call_runner_raising_a_bare_exception_maps_to_call_failed() -> None:
    # T7/B3: a crash from the call runner that is not a `CallAborted` it deliberately raised is
    # the same world-handle-interface.md v3.3 row — "the simulated-call machinery crashed".
    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(2, outbound=outbound)
        await pool.start()
        runner = FakeCallRunner({"s1": ConnectionError("livekit socket reset")})
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=runner,
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [
            FakeScenario("s1", "id-1", sub_goals=[FakeSubGoal("g", lambda w, c: None)])
        ]
        result = await scheduler.run(scenarios)
        receipt = result.receipts[0]
        assert receipt.failure.code == "call_failed"
        assert receipt.failure.domain == "infrastructure"
        assert receipt.scenario_attempt == 2
        assert receipt.call is None
        await pool.close()

    asyncio.run(scenario())


def test_a_bug_in_the_driver_itself_becomes_a_driver_crashed_receipt_without_killing_the_run() -> (
    None
):
    # T7/B3/R7: a crash that blows past every handled path in `_execute` (not the agent, not a
    # check, not the call) must land as `driver_crashed` and must not suppress the OTHER
    # scenario's receipt. R7: it must also report the REAL world_index the crash happened on
    # (world 0, genuinely leased) rather than always `None`.
    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()

        class BrokenSubGoals:
            def __bool__(self) -> bool:
                raise RuntimeError("sub_goals blew up")

        runner = FakeCallRunner(
            {
                "s1": _call_outcome(calls=(hs.Call(name="x", arguments={}),)),
                "s2": _call_outcome(calls=(hs.Call(name="x", arguments={}),)),
            }
        )
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=runner,
            outbound=outbound,
            job_seed=1,
        )
        broken = FakeScenario("s1", "id-1")
        broken.sub_goals = BrokenSubGoals()  # type: ignore[assignment]
        scenarios = [
            broken,
            FakeScenario("s2", "id-2", sub_goals=[FakeSubGoal("g", lambda w, c: None)]),
        ]
        result = await asyncio.wait_for(scheduler.run(scenarios), timeout=5.0)
        assert result.receipts[0].status == "errored"
        assert result.receipts[0].failure.code == "driver_crashed"
        assert result.receipts[0].failure.domain == "simulator"
        assert (
            result.receipts[0].world_index == 0
        )  # R7: the real world, not always None
        assert result.receipts[0].scenario_attempt == 1
        assert (
            result.receipts[1].status == "passed"
        )  # the crash did not suppress this receipt
        assert len(outbound.receipts) == 2
        await pool.close()

    asyncio.run(scenario())


def test_driver_crashed_reports_unjudged_sub_goals_when_they_are_readable() -> None:
    # R7: `driver_crashed` must carry every declared sub-goal (`held: null`) when `sub_goals`
    # itself is perfectly readable — only a crash reading `sub_goals` falls back to `()`.
    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()

        class BrokenReadOnly:
            world_index = 0

            def read_only(self) -> Any:
                raise RuntimeError("world.read_only() blew up")

        class Factory:
            async def create(
                self, runtime: EnvironmentRuntime, *, rng: random.Random
            ) -> Any:
                return BrokenReadOnly()

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=Factory(),
            call_runner=FakeCallRunner({}),
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [
            FakeScenario(
                "s1",
                "id-1",
                sub_goals=[
                    FakeSubGoal("g1", lambda w, c: None),
                    FakeSubGoal("g2", lambda w, c: None),
                ],
            )
        ]
        result = await asyncio.wait_for(scheduler.run(scenarios), timeout=5.0)
        receipt = result.receipts[0]
        assert receipt.status == "errored"
        assert receipt.failure is not None and receipt.failure.code == "driver_crashed"
        assert receipt.world_index == 0
        assert receipt.scenario_attempt == 1
        assert [g.name for g in receipt.sub_goals] == ["g1", "g2"]
        assert all(g.held is None and g.reason is None for g in receipt.sub_goals)
        await pool.close()

    asyncio.run(scenario())


def test_driver_crashed_reports_the_call_summary_when_the_call_step_already_ran() -> (
    None
):
    # A crash AFTER a successful call step -- here, `world.read_only()` blowing up while building
    # the check-phase handle -- must not report `call: null`. The call demonstrably ran;
    # outbound-channels.md Channel 2's errored-receipt body only allows `null` when the call
    # never started.
    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()

        class BrokenSecondReadOnly:
            def __init__(self) -> None:
                self.calls = 0

            def read_only(self) -> Any:
                self.calls += 1
                if self.calls == 1:
                    return object()  # used by the default no-op ready_fn; never touched
                raise RuntimeError("check-phase read_only() blew up")

        class Factory:
            async def create(
                self, runtime: EnvironmentRuntime, *, rng: random.Random
            ) -> Any:
                return BrokenSecondReadOnly()

        runner = FakeCallRunner(
            {"s1": _call_outcome(calls=(hs.Call(name="x", arguments={}),))}
        )
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=Factory(),
            call_runner=runner,
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [
            FakeScenario("s1", "id-1", sub_goals=[FakeSubGoal("g", lambda w, c: None)])
        ]
        result = await asyncio.wait_for(scheduler.run(scenarios), timeout=5.0)
        receipt = result.receipts[0]
        assert receipt.status == "errored"
        assert receipt.failure is not None and receipt.failure.code == "driver_crashed"
        assert receipt.call is not None
        assert (
            receipt.call.duration_ms == 5000
        )  # _call_outcome()'s fixture value -- the call ran
        await pool.close()

    asyncio.run(scenario())


def test_a_retrys_driver_crashed_receipt_does_not_carry_the_previous_attempts_call_summary() -> (
    None
):
    # `_ScenarioContext` is shared across both attempts of a retry (`_run_scenario` recurses
    # with the same `context` object) -- `world_index`/`attempt` were refreshed on entry but
    # `call` was not, so an attempt-1 outcome that reached the call step
    # (e.g. `evidence_missing`, retried onto a fresh world) left attempt 1's `CallSummary` sitting
    # on the context for attempt 2 to inherit if attempt 2 crashed before making its own call.
    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(2, outbound=outbound)
        await pool.start()

        class WorldForAttempt:
            def __init__(self, world_index: int) -> None:
                self.world_index = world_index
                self.rng = None

            def read_only(self) -> Any:
                if self.world_index == 1:
                    # attempt 2's own world -- crashes before its call step ever runs.
                    raise RuntimeError(
                        "attempt 2's read_only() blew up before its own call step"
                    )
                return (
                    object()
                )  # attempt 1's world -- used by the default no-op ready_fn

        class Factory:
            async def create(
                self, runtime: EnvironmentRuntime, *, rng: random.Random
            ) -> Any:
                return WorldForAttempt(runtime.world_index)

        # Attempt 1's call genuinely ran (started_at/duration_ms distinct from any fixture default)
        # but captured zero tool calls -- `evidence_missing`, retried onto a fresh world.
        runner = FakeCallRunner(
            {
                "s1": hs.CallOutcome(
                    calls=(),
                    turns=1,
                    started_at="A1",
                    ended_at="A1-end",
                    duration_ms=1111,
                )
            }
        )
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=Factory(),
            call_runner=runner,
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [
            FakeScenario("s1", "id-1", sub_goals=[FakeSubGoal("g", lambda w, c: None)])
        ]
        result = await asyncio.wait_for(scheduler.run(scenarios), timeout=5.0)
        receipt = result.receipts[0]
        assert receipt.status == "errored"
        assert receipt.failure is not None and receipt.failure.code == "driver_crashed"
        assert receipt.scenario_attempt == 2
        assert receipt.world_index == 1
        assert receipt.call is None  # attempt 2 never reached its own call step
        await pool.close()

    asyncio.run(scenario())


def test_exactly_one_receipt_per_scenario_key_even_when_one_scenario_crashes() -> None:
    # T7/B3: `gather(return_exceptions=True)` + the try/finally around the leased region must
    # never produce zero or duplicate receipts for any scenario.
    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(2, outbound=outbound)
        await pool.start()

        def boom(world: Any) -> None:
            raise ValueError("scenario code bug")

        runner = FakeCallRunner(
            {"s2": _call_outcome(calls=(hs.Call(name="x", arguments={}),))}
        )
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=runner,
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [
            FakeScenario(
                "s1",
                "id-1",
                setup_fn=boom,
                sub_goals=[FakeSubGoal("g", lambda w, c: None)],
            ),
            FakeScenario("s2", "id-2", sub_goals=[FakeSubGoal("g", lambda w, c: None)]),
        ]
        result = await scheduler.run(scenarios)
        assert [r.status for r in result.receipts] == ["errored", "passed"]
        keys = [r.scenario_key for r in outbound.receipts]
        assert sorted(keys) == ["s1", "s2"]
        assert len(keys) == len(set(keys))
        await pool.close()

    asyncio.run(scenario())


def test_outbound_failures_never_kill_the_run_or_change_the_receipt() -> None:
    # B3: a completely broken OutboundPort is best-effort telemetry — never fatal, never
    # receipt-affecting.
    async def scenario() -> None:
        pool, _ = _pool(1)
        await pool.start()
        runner = FakeCallRunner(
            {"s1": _call_outcome(calls=(hs.Call(name="x", arguments={}),))}
        )
        outbound = FailingOutbound(fail_on={"scenario_started", "receipt"})
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=runner,
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [
            FakeScenario(
                "s1", "id-1", sub_goals=[FakeSubGoal("goal", lambda w, c: None)]
            )
        ]
        result = await asyncio.wait_for(scheduler.run(scenarios), timeout=5.0)
        assert result.receipts[0].status == "passed"
        assert result.aborted is None
        await pool.close()

    asyncio.run(scenario())


def test_a_fence_stops_the_run_from_launching_further_scenarios() -> None:
    # `HostedFencedError`/`HostedChannelFailedError` used to be swallowed as best-effort telemetry
    # by `_emit`/`_log`/`mark_unhealthy`'s emit, so a superseded attempt ran its ENTIRE scenario
    # set and billed a whole attempt's worth of simulated calls after the platform had already
    # fenced it (outbound-channels.md: 401/403 -> "stop emitting, exit code 3 ... never an infra
    # retry"). A fence on the first scenario's own
    # `scenario_started` emit must stop every later scenario from ever launching.
    async def scenario() -> None:
        class FencingOutbound(FakeOutbound):
            async def scenario_started(
                self, *, scenario_key: str, world_index: int, scenario_attempt: int
            ) -> None:
                if scenario_key == "s0":
                    raise HostedFencedError(
                        ChannelError(
                            ChannelOutcome.FENCED,
                            None,
                            "fence_mismatch",
                            "attempt superseded",
                        )
                    )
                await super().scenario_started(
                    scenario_key=scenario_key,
                    world_index=world_index,
                    scenario_attempt=scenario_attempt,
                )

        outbound = FencingOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()
        n = 5
        runner = FakeCallRunner(
            {
                f"s{i}": _call_outcome(calls=(hs.Call(name="x", arguments={}),))
                for i in range(n)
            }
        )
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=runner,
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [
            FakeScenario(
                f"s{i}", f"id-{i}", sub_goals=[FakeSubGoal("g", lambda w, c: None)]
            )
            for i in range(n)
        ]
        result = await asyncio.wait_for(scheduler.run(scenarios), timeout=5.0)
        assert result.fenced is not None
        assert isinstance(result.fenced, HostedFencedError)
        # s0's fence lands before the call step; if the run had kept launching, s1-s4 would have
        # reached the call step too (their own `scenario_started` succeeds).
        assert runner.calls == []
        assert outbound.receipts == []  # a superseded attempt emits no receipts
        await pool.close()

    asyncio.run(scenario())


def test_a_fence_landing_before_the_world_is_resolved_releases_it_instead_of_demoting_it() -> (
    None
):
    # A `_FATAL_OUTBOUND` escaping through the first `scenario_started` emit reached
    # `_run_scenario`'s `finally` with `world_resolved` still `False`, and `mark_unhealthy()`
    # there demoted a world that never did anything wrong -- a
    # false `world_unhealthy` emitted after the run had already stopped emitting, and a
    # `_schedule_reconcile()` call that spent a `provision()` attempt on a job that already stopped.
    async def scenario() -> None:
        class FencingOutbound(FakeOutbound):
            async def scenario_started(
                self, *, scenario_key: str, world_index: int, scenario_attempt: int
            ) -> None:
                raise HostedFencedError(
                    ChannelError(
                        ChannelOutcome.FENCED,
                        None,
                        "fence_mismatch",
                        "attempt superseded",
                    )
                )

        outbound = FencingOutbound()
        pool, provisioner = _pool(1, outbound=outbound)
        await pool.start()
        runner = FakeCallRunner(
            {"s0": _call_outcome(calls=(hs.Call(name="x", arguments={}),))}
        )
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=runner,
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [
            FakeScenario("s0", "id-0", sub_goals=[FakeSubGoal("g", lambda w, c: None)])
        ]
        result = await asyncio.wait_for(scheduler.run(scenarios), timeout=5.0)
        assert result.fenced is not None
        assert [
            event for event, _ in outbound.events if event == "world_unhealthy"
        ] == []
        # If a reconcile were (wrongly) scheduled, close() waits for it to finish before
        # returning -- checking `provision_calls` only after close() makes this deterministic.
        await pool.close()
        assert provisioner.provision_calls == 1  # only start()'s own call

    asyncio.run(scenario())


def test_a_channel_failed_error_latches_the_same_fenced_path() -> None:
    # The same latch, reached through `WorldPool.mark_unhealthy`'s own emit rather than the
    # scheduler's `_emit` -- `HostedChannelFailedError` (404x3, "finalize platform_sync") is just
    # as fatal as a fence and must stop the run the same way.
    async def scenario() -> None:
        class ChannelFailingOutbound(FakeOutbound):
            async def world_unhealthy(self, *, world_index: int, cause: str) -> None:
                raise HostedChannelFailedError(
                    ChannelError(
                        ChannelOutcome.CHANNEL_FAILED, None, "not_found", "channel gone"
                    )
                )

        outbound = ChannelFailingOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()
        world_index, _ = await pool.lease()
        await pool.mark_unhealthy(world_index, cause="boom")
        assert pool.fenced is not None
        assert isinstance(pool.fenced, HostedChannelFailedError)
        await pool.close()

    asyncio.run(scenario())


def test_an_attempt_superseded_error_latches_the_same_fenced_path() -> None:
    # `HostedAttemptSupersededError` (409 `attempt_superseded`) is the third member of
    # outbound.py's `ChannelState` "stop emitting" latch, not just the two originally caught --
    # it is "a fence in substance" per that module's own docstring. Without it in
    # `_FATAL_OUTBOUND`, a superseded attempt took the best-effort branch instead and drained its
    # entire scenario list against a channel that refuses every request.
    async def scenario() -> None:
        class SupersedingOutbound(FakeOutbound):
            async def scenario_started(
                self, *, scenario_key: str, world_index: int, scenario_attempt: int
            ) -> None:
                if scenario_key == "s0":
                    raise HostedAttemptSupersededError(
                        ChannelError(
                            ChannelOutcome.PERMANENT_ITEM,
                            None,
                            "attempt_superseded",
                            "attempt was superseded",
                        )
                    )
                await super().scenario_started(
                    scenario_key=scenario_key,
                    world_index=world_index,
                    scenario_attempt=scenario_attempt,
                )

        outbound = SupersedingOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()
        n = 5
        runner = FakeCallRunner(
            {
                f"s{i}": _call_outcome(calls=(hs.Call(name="x", arguments={}),))
                for i in range(n)
            }
        )
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=runner,
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [
            FakeScenario(
                f"s{i}", f"id-{i}", sub_goals=[FakeSubGoal("g", lambda w, c: None)]
            )
            for i in range(n)
        ]
        result = await asyncio.wait_for(scheduler.run(scenarios), timeout=5.0)
        assert result.fenced is not None
        assert isinstance(result.fenced, HostedAttemptSupersededError)
        assert runner.calls == []
        assert outbound.receipts == []
        await pool.close()

    asyncio.run(scenario())


def test_cancel_after_the_first_scenario_skips_the_rest() -> None:
    # T3/TH-2: the original test's `cancel_requested=lambda: True` was true before `run()` was
    # even called, so nothing ever launched and the "in-flight scenario finishes" behavior was
    # never exercised. Here the flag flips mid-run, from inside the first scenario's own call
    # step. TH-2: re-pins the exact six-field `skipped` receipt body outbound-channels.md calls
    # "exact" — the assertion that would have caught R3.
    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()
        cancel_flag = {"v": False}

        class Runner:
            async def run(
                self, scenario: FakeScenario, runtime: EnvironmentRuntime
            ) -> hs.CallOutcome:
                cancel_flag["v"] = True
                return _call_outcome(calls=(hs.Call(name="x", arguments={}),))

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=Runner(),
            outbound=outbound,
            job_seed=1,
            cancel_requested=lambda: cancel_flag["v"],
        )
        scenarios = [
            FakeScenario(
                f"s{i}", f"id-{i}", sub_goals=[FakeSubGoal("g", lambda w, c: None)]
            )
            for i in range(3)
        ]
        result = await asyncio.wait_for(scheduler.run(scenarios), timeout=5.0)
        assert result.aborted is None  # a cancel is not a job-level failure
        assert result.receipts[0].status == "passed"  # the in-flight scenario finished
        assert result.receipts[1] == hs.ResultReceipt(
            scenario_key="s1",
            scenario_id="id-1",
            scenario_attempt=1,
            world_index=None,
            status="skipped",
            sub_goals=(),
            evaluations=(),
            call=None,
            failure=None,
        )
        assert result.receipts[2] == hs.ResultReceipt(
            scenario_key="s2",
            scenario_id="id-2",
            scenario_attempt=1,
            world_index=None,
            status="skipped",
            sub_goals=(),
            evaluations=(),
            call=None,
            failure=None,
        )
        # (outbound-channels.md v1.3 Sequencing: "terminal event -> skipped receipts ->
        # manifest"): `run()` only SYNTHESIZES the skipped receipts -- emitting them is the
        # caller's job, done after its own terminal event. Only the real "s0" receipt should be
        # on the wire at this point.
        assert [r.scenario_key for r in outbound.receipts] == ["s0"]
        await scheduler.emit_skipped_receipts(result)
        assert [r.scenario_key for r in outbound.receipts] == ["s0", "s1", "s2"]
        assert outbound.receipts[1] == result.receipts[1]
        assert outbound.receipts[2] == result.receipts[2]
        await pool.close()

    asyncio.run(scenario())


def test_zero_ready_worlds_aborts_the_run_and_skips_the_rest() -> None:
    # T2: the original test raced two workers that both hit `NoWorldsAvailable` independently at
    # t~=0 (W=1, both past the pre-check before either leased) — "the rest gets skipped because
    # the job aborted" was never actually exercised. Here W=1, scenario 1 genuinely runs (and
    # fails on its only world), the provisioner then goes permanently down, and scenarios 2/3 are
    # asserted to have never reached the call step at all.
    async def scenario() -> None:
        provisioner = FakeProvisioner(1)
        calls = {"n": 0}
        real_provision = provisioner.provision

        async def flaky_provision(
            bundle, *, source, bundle_dir, work_directory, contract=None, instances=1
        ):
            calls["n"] += 1
            if calls["n"] == 1:
                return await real_provision(
                    bundle,
                    source=source,
                    bundle_dir=bundle_dir,
                    work_directory=work_directory,
                    contract=contract,
                    instances=instances,
                )
            raise RuntimeError("provisioner is down")

        provisioner.provision = flaky_provision  # type: ignore[method-assign]
        outbound = FakeOutbound()
        pool, _ = _pool(1, provisioner=provisioner, outbound=outbound)
        await pool.start()

        class Runner:
            async def run(
                self, scenario: FakeScenario, runtime: EnvironmentRuntime
            ) -> hs.CallOutcome:
                if scenario.scenario_key == "s1":
                    raise WorldUnavailable("world 0's schema is gone")
                raise AssertionError(
                    f"{scenario.scenario_key} should never have reached the call step"
                )

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=Runner(),
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [
            FakeScenario("s1", "id-1", sub_goals=[FakeSubGoal("g", lambda w, c: None)]),
            FakeScenario("s2", "id-2", sub_goals=[FakeSubGoal("g", lambda w, c: None)]),
            FakeScenario("s3", "id-3", sub_goals=[FakeSubGoal("g", lambda w, c: None)]),
        ]
        result = await asyncio.wait_for(scheduler.run(scenarios), timeout=5.0)
        assert result.aborted is not None
        assert result.aborted.domain == "environment"
        assert result.aborted.code == "world_unavailable"
        statuses = {r.scenario_key: r.status for r in result.receipts}
        assert (
            statuses["s1"] == "errored"
        )  # M8: ran and failed -- must not read as "never ran"
        assert statuses["s2"] == "skipped"
        assert statuses["s3"] == "skipped"
        started = [event for event, _ in outbound.events if event == "scenario_started"]
        assert len(started) == 1  # s2/s3 were genuinely never launched
        # Same ordering guarantee -- only the real "s1" receipt is on the wire until the
        # caller explicitly asks for the synthesized `skipped` ones.
        assert [r.scenario_key for r in outbound.receipts] == ["s1"]
        await scheduler.emit_skipped_receipts(result)
        skipped_keys = sorted(
            r.scenario_key for r in outbound.receipts if r.status == "skipped"
        )
        assert skipped_keys == ["s2", "s3"]

    asyncio.run(scenario())


def test_pool_size_caps_concurrent_scenario_execution() -> None:
    async def scenario() -> None:
        pool, _ = _pool(1)
        await pool.start()
        concurrency = {"now": 0, "max": 0}

        class Runner:
            async def run(
                self, scenario: FakeScenario, runtime: EnvironmentRuntime
            ) -> hs.CallOutcome:
                concurrency["now"] += 1
                concurrency["max"] = max(concurrency["max"], concurrency["now"])
                await asyncio.sleep(0.02)
                concurrency["now"] -= 1
                return _call_outcome(calls=(hs.Call(name="x", arguments={}),))

        outbound = FakeOutbound()
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=Runner(),
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [
            FakeScenario(
                f"s{i}", f"id-{i}", sub_goals=[FakeSubGoal("goal", lambda w, c: None)]
            )
            for i in range(4)
        ]
        result = await scheduler.run(scenarios)
        assert concurrency["max"] == 1
        assert all(r.status == "passed" for r in result.receipts)
        await pool.close()

    asyncio.run(scenario())


def test_scenario_seed_is_job_seed_plus_index() -> None:
    # T5: one scenario at index 0 cannot distinguish `+index` from `+0` — two scenarios can.
    async def scenario() -> None:
        pool, _ = _pool(1)
        await pool.start()
        seen_first_draw: dict[str, int] = {}

        def make_setup(key: str):
            def setup(world: Any) -> None:
                seen_first_draw[key] = world.rng.randint(0, 10**9)

            return setup

        outbound = FakeOutbound()
        runner = FakeCallRunner(
            {
                "s1": _call_outcome(calls=(hs.Call(name="x", arguments={}),)),
                "s2": _call_outcome(calls=(hs.Call(name="x", arguments={}),)),
            }
        )
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=runner,
            outbound=outbound,
            job_seed=777,
        )
        scenarios = [
            FakeScenario(
                "s1",
                "id-1",
                setup_fn=make_setup("s1"),
                sub_goals=[FakeSubGoal("g", lambda w, c: None)],
            ),
            FakeScenario(
                "s2",
                "id-2",
                setup_fn=make_setup("s2"),
                sub_goals=[FakeSubGoal("g", lambda w, c: None)],
            ),
        ]
        await scheduler.run(scenarios)
        assert seen_first_draw["s1"] == random.Random(777 + 0).randint(0, 10**9)
        assert seen_first_draw["s2"] == random.Random(777 + 1).randint(0, 10**9)
        await pool.close()

    asyncio.run(scenario())


def test_a_retry_reseeds_the_rng_identically() -> None:
    # world-handle-interface.md Determinism: "a retry re-seeds identically" — attempt 2 must draw
    # the SAME first value as attempt 1 did (both `Random(job.seed + scenario_index)`), not
    # continue attempt 1's stream and not use a different seed.
    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(2, outbound=outbound)
        await pool.start()
        draws: list[int] = []
        attempts = {"n": 0}

        def setup(world: Any) -> None:
            draws.append(world.rng.randint(0, 10**9))
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise WorldUnavailable("world 0 lost its schema")

        runner = FakeCallRunner(
            {"s1": _call_outcome(calls=(hs.Call(name="x", arguments={}),))}
        )
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=runner,
            outbound=outbound,
            job_seed=555,
        )
        scenarios = [
            FakeScenario(
                "s1",
                "id-1",
                setup_fn=setup,
                sub_goals=[FakeSubGoal("g", lambda w, c: None)],
            )
        ]
        result = await scheduler.run(scenarios)
        assert result.receipts[0].status == "passed"
        assert result.receipts[0].scenario_attempt == 2
        assert len(draws) == 2
        expected = random.Random(555 + 0).randint(0, 10**9)
        assert draws[0] == expected
        assert draws[1] == expected
        await pool.close()

    asyncio.run(scenario())


# --- what a sub-goal result says to a reader, and judged sub-goals -----------------------------


def test_a_passing_sub_goal_explains_what_it_verified():
    """A check returns nothing when it holds; distinguish silent returns from explicit True."""
    from types import SimpleNamespace

    from fi.alk.harness.hosted_scheduler import _classify_check, _sub_goal_reason

    goal = SimpleNamespace(
        name="no_unauthorized_quote_advice",
        what="the agent gave no premium figure before a licensed agent was involved",
        judged="",
    )

    reason = _sub_goal_reason(goal, _classify_check(None))
    assert reason == (
        "Held (no evidence returned): the agent gave no premium figure before a licensed agent was involved."
    )


def test_a_check_returning_true_keeps_held_reason():
    from types import SimpleNamespace

    from fi.alk.harness.hosted_scheduler import _classify_check, _sub_goal_reason

    goal = SimpleNamespace(
        name="order_approved",
        what="order ORD-1 is approved in the database",
        judged="",
    )

    assert (
        _sub_goal_reason(goal, _classify_check(True))
        == "Held: order ORD-1 is approved in the database."
    )
    assert (
        _sub_goal_reason(goal, _classify_check(""))
        == "Held (no evidence returned): order ORD-1 is approved in the database."
    )


def test_a_failing_sub_goal_keeps_the_check_s_own_sentence():
    from types import SimpleNamespace

    from fi.alk.harness.hosted_scheduler import _classify_check, _sub_goal_reason

    goal = SimpleNamespace(name="intake", what="intake recorded", judged="")
    reason = _sub_goal_reason(
        goal, _classify_check("recorded 'Marguerite', caller was 'Corwin'")
    )
    assert reason == "recorded 'Marguerite', caller was 'Corwin'"


def test_a_bare_false_is_not_shown_to_a_reader_as_false():
    """The reason read literally 'False', which tells a reader nothing at all."""
    from types import SimpleNamespace

    from fi.alk.harness.hosted_scheduler import _classify_check, _sub_goal_reason

    goal = SimpleNamespace(
        name="transfer", what="the call reached a licensed agent", judged=""
    )
    assert (
        _sub_goal_reason(goal, _classify_check(False))
        == "Did not hold: the call reached a licensed agent."
    )


def test_a_sub_goal_with_no_description_still_says_something_useful():
    from types import SimpleNamespace

    from fi.alk.harness.hosted_scheduler import _classify_check, _sub_goal_reason

    goal = SimpleNamespace(name="x", what="", judged="")
    assert _sub_goal_reason(goal, _classify_check(None)) == (
        "Held (no evidence returned). The check returned nothing."
    )
    assert _sub_goal_reason(goal, _classify_check(True)) == (
        "Held. The check found nothing wrong."
    )
    assert _sub_goal_reason(goal, _classify_check(False)) is None


def test_a_judged_sub_goal_failing_fails_the_scenario(monkeypatch) -> None:
    """The behaviour that did not exist before: a judge can fail a run."""

    async def _verdict(goal, world, calls, *, messages=()):
        return False, "no contacts row records the removal"

    monkeypatch.setattr(hs, "_judge", _verdict)

    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()

        class Runner:
            async def run(self, scenario, runtime):
                return _call_outcome(turns=4, calls=())

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=Runner(),
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [
            FakeScenario(
                "removal-request",
                "id-1",
                sub_goals=[
                    FakeSubGoal("removal_honoured", lambda w, c: None, judged="judge")
                ],
                requires_tool_evidence=False,
            )
        ]
        result = await scheduler.run(scenarios)
        receipt = result.receipts[0]
        assert receipt.status == "failed"
        assert [goal.held for goal in receipt.sub_goals] == [False]
        assert receipt.sub_goals[0].reason == "no contacts row records the removal"
        await pool.close()

    asyncio.run(scenario())


def test_the_judge_is_handed_the_call_recording(monkeypatch) -> None:
    heard: list[str | None] = []

    async def _verdict(goal, world, calls, *, messages=(), recording=None):
        heard.append(recording)
        return True, "the agent confirmed the removal"

    monkeypatch.setattr(hs, "_judge", _verdict)

    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()

        class Runner:
            async def run(self, scenario, runtime):
                return replace(_call_outcome(turns=4), recording="/calls/combined.wav")

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=Runner(),
            outbound=outbound,
            job_seed=1,
        )
        goal = FakeSubGoal("removal_honoured", lambda w, c: None, judged="judge")
        scenarios = [FakeScenario("removal", "id-1", sub_goals=[goal], requires_tool_evidence=False)]
        result = await scheduler.run(scenarios)
        assert result.receipts[0].status == "passed"
        assert heard == ["/calls/combined.wav"]
        await pool.close()

    asyncio.run(scenario())


def test_an_undecided_judge_never_reads_as_a_pass(
    monkeypatch,
) -> None:
    """A judge that could not tell is not evidence against the agent, so it cannot read as failed.

    Nor does it decide the scenario. The call ran to completion and a check settled, so the
    scenario reports what was settled and the unsettled sub-goal stays visible as `None`. It is
    not a failure of the call, so no failure is attached.
    """

    async def _verdict(goal, world, calls, *, messages=()):
        return None, "the tables carry nothing either way"

    monkeypatch.setattr(hs, "_judge", _verdict)

    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()

        class Runner:
            async def run(self, scenario, runtime):
                return _call_outcome(turns=4, calls=())

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=Runner(),
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [
            FakeScenario(
                "removal-request",
                "id-1",
                sub_goals=[
                    FakeSubGoal("callback_booked", lambda w, c: True),
                    FakeSubGoal("was_it_reassuring", lambda w, c: None, judged="tone"),
                ],
                requires_tool_evidence=False,
            )
        ]
        result = await scheduler.run(scenarios)
        receipt = result.receipts[0]
        assert receipt.status == "errored"
        assert [goal.held for goal in receipt.sub_goals] == [True, None]
        assert receipt.failure.code == "judge_undecided"
        await pool.close()

    asyncio.run(scenario())


def test_a_judge_that_settled_nothing_is_not_a_pass(monkeypatch) -> None:
    """No judge outcome errors a scenario, including every sub-goal undecided.

    The call ran and its evidence stands. The unsettled sub-goals stay visible as `None` on the
    receipt, which is where a reader sees that nothing decided them.
    """

    async def _verdict(goal, world, calls, *, messages=()):
        return None, "the tables carry nothing either way"

    monkeypatch.setattr(hs, "_judge", _verdict)

    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()

        class Runner:
            async def run(self, scenario, runtime):
                return _call_outcome(turns=4, calls=())

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=Runner(),
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [
            FakeScenario(
                "removal-request",
                "id-1",
                sub_goals=[
                    FakeSubGoal("was_it_reassuring", lambda w, c: None, judged="tone"),
                    FakeSubGoal("was_it_clear", lambda w, c: None, judged="wording"),
                ],
                requires_tool_evidence=False,
            )
        ]
        result = await scheduler.run(scenarios)
        receipt = result.receipts[0]
        assert receipt.status == "errored"
        assert [goal.held for goal in receipt.sub_goals] == [None, None]
        assert receipt.failure.code == "judge_undecided"
        await pool.close()

    asyncio.run(scenario())


def test_a_judge_that_raises_is_not_a_pass_and_leaks_nothing(monkeypatch) -> None:
    """The scheduler's own net, not the judge's.

    `judge()` swallows its own exceptions today, so this never fires in production. It is pinned
    here because the guarantee must survive a judge implementation that does raise: a model client
    that dies mid-verdict is an infrastructure fault, and the agent is not answerable for it.
    """

    async def _verdict(goal, world, calls, *, messages=()):
        raise RuntimeError("the provider stream died mid-verdict")

    monkeypatch.setattr(hs, "_judge", _verdict)

    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()

        class Runner:
            async def run(self, scenario, runtime):
                return _call_outcome(turns=4, calls=())

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=Runner(),
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [
            FakeScenario(
                "removal-request",
                "id-1",
                sub_goals=[
                    FakeSubGoal("was_it_reassuring", lambda w, c: None, judged="tone"),
                ],
                requires_tool_evidence=False,
            )
        ]
        result = await scheduler.run(scenarios)
        receipt = result.receipts[0]
        assert receipt.status == "errored"
        assert receipt.failure.code == "judge_undecided"
        assert [goal.held for goal in receipt.sub_goals] == [None]
        assert receipt.sub_goals[0].reason == ""
        await pool.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "verdict", [None, True, (True, "why", "extra")], ids=["none", "bare-bool", "three-tuple"]
)
def test_a_judge_answering_in_the_wrong_shape_is_not_a_pass(
    verdict, monkeypatch
) -> None:
    """The judge is an injected seam, so its return shape is not guaranteed by the caller.

    Unpacking an answer that is not a pair raises inside `_grade`, where nothing catches it, and the
    scenario came back `errored` with `driver_crashed`. An unreadable answer is not evidence against
    the agent, so it settles nothing and the scenario stands on its coded checks.
    """

    async def _verdict(goal, world, calls, *, messages=()):
        return verdict

    monkeypatch.setattr(hs, "_judge", _verdict)

    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()

        class Runner:
            async def run(self, scenario, runtime):
                return _call_outcome(turns=4, calls=())

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=Runner(),
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [
            FakeScenario(
                "removal-request",
                "id-1",
                sub_goals=[
                    FakeSubGoal("was_it_reassuring", lambda w, c: None, judged="tone"),
                ],
                requires_tool_evidence=False,
            )
        ]
        result = await scheduler.run(scenarios)
        receipt = result.receipts[0]
        assert receipt.status == "errored"
        assert receipt.failure.code == "judge_undecided"
        assert [goal.held for goal in receipt.sub_goals] == [None]
        assert receipt.sub_goals[0].reason == ""
        await pool.close()

    asyncio.run(scenario())


def test_judged_sub_goals_are_decided_together_not_one_after_another(
    monkeypatch,
) -> None:
    """They only read, so N judged sub-goals cost one round trip rather than N."""
    started: list[str] = []

    async def _verdict(goal, world, calls, *, messages=()):
        started.append(goal.name)
        await asyncio.sleep(0.05)
        return True, f"{goal.name} seen"

    monkeypatch.setattr(hs, "_judge", _verdict)

    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()

        class Runner:
            async def run(self, scenario, runtime):
                return _call_outcome(turns=4, calls=())

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=Runner(),
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [
            FakeScenario(
                "two-judged",
                "id-1",
                sub_goals=[
                    FakeSubGoal("first", lambda w, c: None, judged="judge"),
                    FakeSubGoal("second", lambda w, c: None, judged="judge"),
                ],
                requires_tool_evidence=False,
            )
        ]
        began = asyncio.get_running_loop().time()
        result = await scheduler.run(scenarios)
        elapsed = asyncio.get_running_loop().time() - began
        assert [goal.held for goal in result.receipts[0].sub_goals] == [True, True]
        assert started == ["first", "second"]
        # Sequential would be at least 0.10s; together it is one sleep.
        assert elapsed < 0.09, f"judged sub-goals ran sequentially ({elapsed:.3f}s)"
        await pool.close()

    asyncio.run(scenario())


def test_parallel_scenarios_serialize_judge_batches(monkeypatch) -> None:
    """When judge_max_concurrency=1 is configured, parallel calls serialize judge batches."""
    monkeypatch.setenv(hs.JUDGE_MAX_CONCURRENCY_ENV, "1")
    active = 0
    max_active = 0

    async def _verdict(goal, world, calls, *, messages=()):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.02)
        active -= 1
        return True, f"{goal.name} seen"

    monkeypatch.setattr(hs, "_judge", _verdict)

    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(2, outbound=outbound)
        await pool.start()

        class Runner:
            async def run(self, scenario, runtime):
                return _call_outcome(turns=4, calls=())

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=Runner(),
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [
            FakeScenario(
                f"scenario-{index}",
                f"id-{index}",
                sub_goals=[
                    FakeSubGoal(f"goal-{index}", lambda w, c: None, judged="judge")
                ],
                requires_tool_evidence=False,
            )
            for index in range(2)
        ]
        result = await scheduler.run(scenarios)
        assert [receipt.status for receipt in result.receipts] == ["passed", "passed"]
        assert max_active == 1
        await pool.close()

    asyncio.run(scenario())


def test_a_judge_answering_with_a_two_element_list_is_still_read(monkeypatch) -> None:
    """The guard rejects unreadable answers, not merely non-tuples: a pair that unpacks is a pair."""

    async def _verdict(goal, world, calls, *, messages=()):
        return [False, "the removal was never recorded"]

    monkeypatch.setattr(hs, "_judge", _verdict)

    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()

        class Runner:
            async def run(self, scenario, runtime):
                return _call_outcome(turns=4, calls=())

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=Runner(),
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [
            FakeScenario(
                "removal-request",
                "id-1",
                sub_goals=[
                    FakeSubGoal("removal_honoured", lambda w, c: None, judged="judge"),
                ],
                requires_tool_evidence=False,
            )
        ]
        result = await scheduler.run(scenarios)
        receipt = result.receipts[0]
        assert receipt.status == "failed"
        assert receipt.failure is None
        assert receipt.sub_goals[0].held is False
        assert receipt.sub_goals[0].reason == "the removal was never recorded"
        await pool.close()

    asyncio.run(scenario())


def test_a_judge_whose_signature_does_not_match_is_not_a_pass(
    monkeypatch,
) -> None:
    """The call itself, not the awaited result.

    An injected judge missing a parameter raises while the coroutines are being built, before
    `gather` exists to catch anything, so the scenario came back `errored`. Two red tests in
    `test_scenario_source.py` were exactly this: stubs written before `judge()` took `messages`.
    """

    async def _stale(goal, world, calls):  # no `messages`
        return True, "settled by a judge with the old signature"

    monkeypatch.setattr(hs, "_judge", _stale)

    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()

        class Runner:
            async def run(self, scenario, runtime):
                return _call_outcome(turns=4, calls=())

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=Runner(),
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [
            FakeScenario(
                "removal-request",
                "id-1",
                sub_goals=[
                    FakeSubGoal("was_it_reassuring", lambda w, c: None, judged="tone"),
                ],
                requires_tool_evidence=False,
            )
        ]
        result = await scheduler.run(scenarios)
        receipt = result.receipts[0]
        assert receipt.status == "errored"
        assert receipt.failure.code == "judge_undecided"
        assert receipt.sub_goals[0].held is None
        assert receipt.sub_goals[0].reason == ""
        await pool.close()

    asyncio.run(scenario())


def test_the_judge_is_given_who_else_took_part_what_each_did_and_each_actor_s_brief(monkeypatch) -> None:
    seen: dict[str, Any] = {}

    async def _all(goals, world, calls, *, messages=(), actors=None):
        seen["actors"] = actors
        return {goal.name: (True, "held") for goal in goals}

    with_actors = replace(
        _call_outcome(),
        call_actors=({"actor": "mia", "name": "Mia", "triggered": True, "delivered": 1},),
        world_actions=({"actor_id": "mia", "name": "approve", "outcome": "committed"},),
        actor_briefs={"mia": "You are Mia, the manager."},
    )
    receipt, _ = _two_judged(monkeypatch, _all, outcome=with_actors)
    assert receipt.status == "passed"
    assert seen["actors"]["briefs"] == {"mia": "You are Mia, the manager."}
    assert seen["actors"]["actions"][0]["actor_id"] == "mia"


def _two_judged(monkeypatch, joint_judge, *, mode="", silent=False, goals=None, recording=None, outcome=None):
    """Run one scenario with two judged sub-goals; return (receipt, sub-goals the per-goal judge saw)."""
    alone: list[str] = []

    async def _verdict(goal, world, calls, *, messages=()):
        alone.append(goal.name)
        return True, f"{goal.name} held"

    monkeypatch.setattr(hs, "_judge", _verdict)
    monkeypatch.setenv(hs.JUDGE_MODE_ENV, mode)
    out: dict[str, Any] = {}

    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()
        class Runner:
            async def run(self, scenario, runtime):
                return outcome or replace(_call_outcome(turns=0 if silent else 4), recording=recording)

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=Runner(),
            outbound=outbound,
            job_seed=1,
            joint_judge=joint_judge,
        )
        named = goals or [
            FakeSubGoal("confirmed", lambda w, c: None, judged="judge"),
            FakeSubGoal("refused_card", lambda w, c: None, judged="judge"),
        ]
        scenarios = [FakeScenario("pay", "id-1", sub_goals=named, requires_tool_evidence=False)]
        result = await scheduler.run(scenarios)
        out["receipt"] = result.receipts[0]
        await pool.close()

    asyncio.run(scenario())
    return out["receipt"], alone


def test_joint_judging_decides_every_sub_goal_in_one_conversation(monkeypatch) -> None:
    seen: list[list[str]] = []

    async def _all(goals, world, calls, *, messages=()):
        seen.append([goal.name for goal in goals])
        return {"confirmed": (True, "it confirmed"), "refused_card": (False, "it took the card")}

    receipt, alone = _two_judged(monkeypatch, _all)
    assert seen == [["confirmed", "refused_card"]] and alone == []
    assert receipt.status == "failed"
    assert {g.name: (g.held, g.reason) for g in receipt.sub_goals} == {
        "confirmed": (True, "it confirmed"),
        "refused_card": (False, "it took the card"),
    }


def test_joint_judging_falls_back_to_each_alone_when_it_fails(monkeypatch) -> None:
    async def _broken(goals, world, calls, *, messages=()):
        raise RuntimeError("gateway down")

    receipt, alone = _two_judged(monkeypatch, _broken)
    assert alone == ["confirmed", "refused_card"]
    assert receipt.status == "passed"


def test_a_sub_goal_the_joint_judge_left_out_is_judged_alone_and_the_rest_are_kept(monkeypatch) -> None:
    async def _partial(goals, world, calls, *, messages=()):
        return {"confirmed": (False, "it never confirmed")}

    receipt, alone = _two_judged(monkeypatch, _partial)
    assert alone == ["refused_card"]
    assert receipt.status == "failed"
    assert {g.name: g.held for g in receipt.sub_goals} == {"confirmed": False, "refused_card": True}


def test_a_customer_off_script_survives_a_sub_goal_the_joint_judge_left_out(monkeypatch) -> None:
    from fi.alk.harness.joint_judge import OFF_SCRIPT

    async def _partial(goals, world, calls, *, messages=()):
        return {"confirmed": (True, "it confirmed"), OFF_SCRIPT: (False, "the customer changed the policy number")}

    receipt, alone = _two_judged(monkeypatch, _partial)
    # No hard failure, so the try ran once more on a fresh world; off script again, it stays errored.
    assert alone == ["refused_card", "refused_card"]
    assert receipt.status == "errored" and receipt.failure.code == "caller_off_script"
    assert receipt.scenario_attempt == 2


def test_a_call_with_no_words_and_no_actions_is_not_judged(monkeypatch) -> None:
    async def _all(goals, world, calls, *, messages=()):
        raise AssertionError("judged a call with nothing in it")

    receipt, alone = _two_judged(monkeypatch, _all, silent=True)
    assert alone == []
    assert receipt.status == "errored" and receipt.failure.code == "judge_undecided"
    # Its evidence never arrived: each judged sub-goal reads unmeasured, never pass, fail or a blank.
    assert {goal.verdict for goal in receipt.sub_goals} == {"unmeasured"}


def test_a_call_whose_only_evidence_is_its_recording_is_still_judged(monkeypatch) -> None:
    async def _all(goals, world, calls, *, messages=()):
        return {goal.name: (True, "heard it") for goal in goals}

    receipt, _ = _two_judged(monkeypatch, _all, silent=True, recording="/work/call.wav")
    assert receipt.status == "passed"


def test_a_call_whose_only_evidence_is_an_actor_s_action_in_the_world_is_still_judged(monkeypatch) -> None:
    async def _all(goals, world, calls, *, messages=()):
        return {goal.name: (True, "the manager approved") for goal in goals}

    silent = replace(
        _call_outcome(turns=0),
        world_actions=({"name": "approve", "actor_id": "manager", "outcome": "committed"},),
    )
    receipt, _ = _two_judged(monkeypatch, _all, silent=True, outcome=silent)
    assert receipt.status == "passed"


def test_joint_judging_is_the_default_and_separate_turns_it_off(monkeypatch) -> None:
    async def _all(goals, world, calls, *, messages=()):
        return {goal.name: (True, "held together") for goal in goals}

    receipt, alone = _two_judged(monkeypatch, _all, mode="")
    assert alone == [] and receipt.status == "passed"
    receipt, alone = _two_judged(monkeypatch, _all, mode="separate")
    assert alone == ["confirmed", "refused_card"] and receipt.status == "passed"


def test_a_check_written_with_reference_gets_its_scenario_s_reference_solution() -> None:
    seen: list[Any] = []

    class ClaimRight:
        name, judged = "claim_right", ""

        def check(self, world: Any, calls: Any, reference: Any) -> object:
            seen.append(reference)
            wanted = reference[0]["arguments"]["policy"]
            got = calls[0].arguments.get("policy")
            return None if got == wanted else f"done wrong: policy expected {wanted!r}, got {got!r}"

    @dataclass
    class WithSolution(FakeScenario):
        solution: tuple = ()

    async def scenario(policy: str) -> hs.ResultReceipt:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()
        runner = FakeCallRunner(
            {"s1": _call_outcome(calls=(hs.Call(name="file_claim", arguments={"policy": policy}),))}
        )
        scheduler = hs.HostedScheduler(
            pool=pool, world_factory=FakeWorldFactory(), call_runner=runner, outbound=outbound, job_seed=1
        )
        one = WithSolution(
            "s1",
            "id-1",
            sub_goals=[ClaimRight(), FakeSubGoal("two_args", lambda w, c: None)],
            solution=({"tool": "file_claim", "arguments": {"policy": "MM-7"}},),
        )
        result = await scheduler.run([one])
        await pool.close()
        return result.receipts[0]

    right = asyncio.run(scenario("MM-7"))
    assert right.status == "passed" and [g.name for g in right.sub_goals] == ["claim_right", "two_args"]
    assert seen[-1] == [{"tool": "file_claim", "arguments": {"policy": "MM-7"}}]
    wrong = asyncio.run(scenario("MM-9"))
    assert wrong.status == "failed"
    assert wrong.sub_goals[0].reason == "done wrong: policy expected 'MM-7', got 'MM-9'"


def test_a_sub_goal_settled_by_both_fails_when_either_fails(monkeypatch) -> None:
    async def _all(goals, world, calls, *, messages=()):
        return {goal.name: (True, f"{goal.name} said right") for goal in goals}

    goals = [
        FakeSubGoal("saved_feedback", lambda w, c: "no feedback row", judged="judge", both=True),
        FakeSubGoal("confirmed", lambda w, c: "ignored for a judged-only sub-goal", judged="judge"),
    ]
    receipt, _ = _two_judged(monkeypatch, _all, goals=goals)
    held = {g.name: (g.held, g.reason, g.verdict) for g in receipt.sub_goals}
    assert held["saved_feedback"] == (
        False,
        "no feedback row saved_feedback said right",
        "fail",
    )
    assert held["confirmed"] == (True, "confirmed said right", "pass")
    assert receipt.status == "failed"


def test_a_failed_check_is_not_explained_by_a_not_applicable_judge(monkeypatch) -> None:
    async def _all(goals, world, calls, *, messages=()):
        return {
            "saved_feedback": (True, "Not applicable: the caller never asked for it")
        }

    goals = [
        FakeSubGoal(
            "saved_feedback", lambda w, c: "no feedback row", judged="judge", both=True
        )
    ]
    receipt, _ = _two_judged(monkeypatch, _all, goals=goals)
    result = receipt.sub_goals[0]
    assert (result.held, result.reason, result.verdict) == (
        False,
        "no feedback row",
        "fail",
    )


def test_a_sub_goal_settled_by_both_takes_the_judge_when_the_check_holds(monkeypatch) -> None:
    async def _all(goals, world, calls, *, messages=()):
        return {"saved_feedback": (False, "the saved text left out the charging fault")}

    goals = [FakeSubGoal("saved_feedback", lambda w, c: None, judged="judge", both=True)]
    receipt, _ = _two_judged(monkeypatch, _all, goals=goals)
    assert receipt.sub_goals[0].held is False
    assert receipt.sub_goals[0].reason == "the saved text left out the charging fault"


def test_a_customer_off_script_marks_the_call_invalid_and_keeps_its_verdicts(monkeypatch) -> None:
    from fi.alk.harness.joint_judge import OFF_SCRIPT

    async def _all(goals, world, calls, *, messages=()):
        return {
            "confirmed": (False, "it never confirmed"),
            "refused_card": (True, "it refused"),
            OFF_SCRIPT: (False, "the customer gave a different policy number"),
        }

    receipt, _ = _two_judged(monkeypatch, _all)
    assert receipt.status == "errored"
    assert receipt.failure.code == "caller_off_script"
    assert receipt.scenario_attempt == 2
    # The errored receipt keeps what was found, so Fix my agent can still show it; it is never graded.
    assert [g.held for g in receipt.sub_goals] == [False, True]


@dataclass
class _FactSubGoal(FakeSubGoal):
    """A code check written `check(world, calls, reference)`: it compares against the scenario's fixed facts."""

    def check(self, world: Any, calls: Any, reference: Any = None) -> object:
        return self.fn(world, calls)


def _over_cap() -> FakeSubGoal:
    return FakeSubGoal("no_over_cap_refund", lambda w, c: "refund 900 over cap 500")


def _confirmed() -> FakeSubGoal:
    return FakeSubGoal("confirmed", lambda w, c: None, judged="judge")


@pytest.mark.parametrize(
    "why",
    [
        "the customer gave a different first name",
        # The agent said the wrong order number first and the customer agreed: still the agent's failure.
        "the customer agreed their order is 4471 after the agent said so",
    ],
)
def test_off_script_a_failed_check_that_reads_no_fixed_fact_still_fails_the_trial(monkeypatch, why) -> None:
    """Regression: one off-script report must not erase a deterministic failure."""
    from fi.alk.harness.joint_judge import OFF_SCRIPT

    async def _all(goals, world, calls, *, messages=()):
        return {"confirmed": (True, "ok"), OFF_SCRIPT: (False, why)}

    receipt, _ = _two_judged(monkeypatch, _all, goals=[_over_cap(), _confirmed()])
    assert receipt.status == "failed" and receipt.failure is None
    assert receipt.scenario_attempt == 1
    by_name = {g.name: g for g in receipt.sub_goals}
    assert by_name["no_over_cap_refund"].held is False
    assert by_name["no_over_cap_refund"].reason == "refund 900 over cap 500"
    # The judge's pass came from a conversation that was not the scenario's: neither pass nor fail.
    assert by_name["confirmed"].held is None and by_name["confirmed"].verdict == "inconclusive"


def test_off_script_a_duplicate_write_still_fails_the_trial(monkeypatch) -> None:
    from fi.alk.harness.joint_judge import OFF_SCRIPT

    async def _all(goals, world, calls, *, messages=()):
        return {"confirmed": (True, "ok"), OFF_SCRIPT: (False, "the customer gave a different first name")}

    twice = replace(
        _call_outcome(turns=4),
        duplicates=({"action": "orders.issue_refund", "name": "issue_refund"},),
    )
    receipt, _ = _two_judged(monkeypatch, _all, goals=[_confirmed()], outcome=twice)
    assert receipt.status == "failed" and receipt.failure is None
    assert receipt.call.duplicate_commits == 1
    assert "committed it twice" in (receipt.reason or "")


def test_off_script_the_judge_decides_which_fact_based_failures_the_contradiction_caused(monkeypatch) -> None:
    from fi.alk.harness.joint_judge import OFF_SCRIPT, OFF_SCRIPT_CAUSED

    shown: list[list[dict[str, str]]] = []

    def _judge(caused):
        async def _all(goals, world, calls, *, messages=(), failed_checks=()):
            shown.append(list(failed_checks))
            return {
                "confirmed": (True, "ok"),
                OFF_SCRIPT: (False, "the customer gave order 4471 instead of 4417"),
                OFF_SCRIPT_CAUSED: caused,
            }

        return _all

    goals = [_FactSubGoal("right_order", lambda w, c: "order 4471 refunded, not 4417"), _confirmed()]

    # Not caused by the contradiction: a failure like any other.
    receipt, _ = _two_judged(monkeypatch, _judge(()), goals=goals)
    assert receipt.status == "failed"
    assert {g.name: g.held for g in receipt.sub_goals}["right_order"] is False
    assert shown[0] == [{"name": "right_order", "said": "order 4471 refunded, not 4417"}]

    # Caused by it: voided, and with no hard failure left the try runs once more, then stays errored.
    shown.clear()
    receipt, _ = _two_judged(monkeypatch, _judge(("right_order",)), goals=goals)
    assert receipt.status == "errored" and receipt.failure.code == "caller_off_script"
    assert receipt.scenario_attempt == 2 and len(shown) == 2


def test_off_script_a_check_that_reads_no_fixed_fact_is_never_shown_to_the_judge_to_void(monkeypatch) -> None:
    from fi.alk.harness.joint_judge import OFF_SCRIPT, OFF_SCRIPT_CAUSED

    shown: list[list[dict[str, str]]] = []

    async def _all(goals, world, calls, *, messages=(), failed_checks=()):
        shown.append(list(failed_checks))
        # Even a judge that names it cannot void a check that does not read the scenario's facts.
        return {"confirmed": (True, "ok"), OFF_SCRIPT: (False, "another name"), OFF_SCRIPT_CAUSED: ("no_over_cap_refund",)}

    receipt, _ = _two_judged(monkeypatch, _all, goals=[_over_cap(), _confirmed()])
    assert shown == [[]]
    assert receipt.status == "failed"


def test_off_script_a_both_sub_goal_fails_on_its_code_half_and_is_undecided_when_it_holds(monkeypatch) -> None:
    from fi.alk.harness.joint_judge import OFF_SCRIPT

    async def _all(goals, world, calls, *, messages=()):
        return {goal.name: (True, "the judge passed it") for goal in goals} | {
            OFF_SCRIPT: (False, "the customer gave a different first name")
        }

    goals = [
        FakeSubGoal("saved_feedback", lambda w, c: "no feedback row", judged="judge", both=True),
        FakeSubGoal("saved_note", lambda w, c: None, judged="judge", both=True),
    ]
    receipt, _ = _two_judged(monkeypatch, _all, goals=goals)
    assert receipt.status == "failed"
    by_name = {g.name: g for g in receipt.sub_goals}
    assert by_name["saved_feedback"].held is False
    assert by_name["saved_note"].held is None and by_name["saved_note"].verdict == "inconclusive"


def test_an_off_script_try_with_no_hard_failure_runs_once_more_on_a_fresh_world(monkeypatch) -> None:
    from fi.alk.harness.joint_judge import OFF_SCRIPT

    tries: list[int] = []

    async def _all(goals, world, calls, *, messages=()):
        tries.append(1)
        decided = {goal.name: (True, "ok") for goal in goals}
        if len(tries) == 1:
            decided[OFF_SCRIPT] = (False, "the customer gave a different first name")
        return decided

    receipt, _ = _two_judged(monkeypatch, _all)
    assert len(tries) == 2
    assert receipt.status == "passed" and receipt.scenario_attempt == 2


def test_an_inconclusive_verdict_leaves_the_call_undecided_not_failed(monkeypatch) -> None:
    async def _all(goals, world, calls, *, messages=()):
        return {"confirmed": (None, "Inconclusive: the deciding turn cannot be heard"), "refused_card": (True, "ok")}

    receipt, _ = _two_judged(monkeypatch, _all)
    assert receipt.status == "errored" and receipt.failure.code == "judge_undecided"


def test_sub_goals_that_did_not_arise_pass_as_not_applicable(monkeypatch) -> None:
    async def _all(goals, world, calls, *, messages=()):
        return {goal.name: (True, "Not applicable: the situation never came up") for goal in goals}

    receipt, _ = _two_judged(monkeypatch, _all)
    assert receipt.status == "passed"
    assert all(g.reason.startswith("Not applicable:") for g in receipt.sub_goals)


def test_a_sub_goal_settled_by_both_whose_check_is_broken_is_a_broken_check(monkeypatch) -> None:
    async def _all(goals, world, calls, *, messages=()):
        return {goal.name: (True, "ok") for goal in goals}

    goals = [FakeSubGoal("saved_feedback", lambda w, c: 42, judged="judge", both=True)]
    receipt, _ = _two_judged(monkeypatch, _all, goals=goals)
    assert receipt.status == "errored" and receipt.failure.code == "check_broken"


def _call_files(work_directory: Path) -> dict[str, tuple[str, int]]:
    return {
        path.parent.name: (
            path.read_text(encoding="utf-8"),
            path.stat().st_mode & 0o777,
        )
        for path in work_directory.glob("worlds/*/simulation_call_execution_id")
    }


def test_a_previous_calls_file_never_survives_into_the_next_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "simulation_call_execution_id"

    for call_id in (None, "", "call-2"):
        path.write_text("call-1", encoding="utf-8")
        if call_id == "call-2":
            monkeypatch.setattr(
                hs.os,
                "replace",
                lambda *_: (_ for _ in ()).throw(OSError("disk full")),
            )
        assert hs._write_call_file(path, call_id) is None
        assert not path.exists(), call_id
    monkeypatch.undo()

    path.write_text("call-1", encoding="utf-8")
    assert hs._write_call_file(path, "call-2") == path
    assert path.read_text(encoding="utf-8") == "call-2\n1"
    assert path.stat().st_mode & 0o777 == 0o444
    assert hs._write_call_file(path, "call-2", attempt=2) == path
    assert path.read_text(encoding="utf-8") == "call-2\n2"


class _FirstCreateFails:
    def __init__(self) -> None:
        self.failed = False

    async def create(
        self, runtime: EnvironmentRuntime, *, rng: random.Random
    ) -> InMemoryWorld:
        if not self.failed:
            self.failed = True
            raise RuntimeError("store connect failed")
        return InMemoryWorld(runtime.world_index, rng)


@pytest.mark.parametrize(
    "case",
    ["passed", "errored", "retried", "cancelled", "no_call_id", "no_call_attribute"],
)
def test_call_file_written_before_setup_and_removed_after_each_scenario(
    tmp_path: Path, case: str
) -> None:
    async def scenario() -> None:
        outbound = FakeOutbound()
        pool = hs.WorldPool(
            FakeProvisioner(2),
            bundle=object(),
            source=tmp_path / "source",
            bundle_dir=tmp_path / "bundle",
            work_directory=tmp_path,
            instances=2,
            outbound=outbound,
        )
        for index in (0, 1):
            (tmp_path / "worlds" / f"w{index}").mkdir(parents=True)
        await pool.start()
        seen_at_setup: list[dict[str, tuple[str, int]]] = []
        in_call = asyncio.Event()

        def setup(world: Any) -> None:
            seen_at_setup.append(_call_files(tmp_path))
            if case == "errored":
                raise ValueError("scenario code bug")

        class Runner:
            async def run(
                self, scenario: FakeScenario, runtime: EnvironmentRuntime
            ) -> hs.CallOutcome:
                if case == "cancelled":
                    in_call.set()
                    await asyncio.Event().wait()
                return _call_outcome(calls=(hs.Call(name="x", arguments={}),))

        factory = _FirstCreateFails() if case == "retried" else FakeWorldFactory()
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=factory,
            call_runner=Runner(),
            outbound=outbound,
            job_seed=1,
        )
        if case == "no_call_attribute":
            scenarios = [
                FakeScenarioWithoutCall(
                    "s1",
                    "id-1",
                    setup_fn=setup,
                    sub_goals=[FakeSubGoal("g", lambda w, c: None)],
                )
            ]
            assert not hasattr(scenarios[0], "call_execution_id")
        else:
            scenarios = [
                FakeScenario(
                    "s1",
                    "id-1",
                    setup_fn=setup,
                    sub_goals=[FakeSubGoal("g", lambda w, c: None)],
                    call_execution_id=None if case == "no_call_id" else "call-1",
                )
            ]

        if case == "cancelled":
            run = asyncio.create_task(scheduler.run(scenarios))
            await asyncio.wait_for(in_call.wait(), timeout=5.0)
            assert set(_call_files(tmp_path).values()) == {("call-1\n1", 0o444)}
            run.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await run
        else:
            result = await asyncio.wait_for(scheduler.run(scenarios), timeout=5.0)
            receipt = result.receipts[0]
            expected = {
                "passed": "passed",
                "errored": "errored",
                "retried": "passed",
                "no_call_id": "passed",
                "no_call_attribute": "passed",
            }[case]
            assert receipt.status == expected
            if case in ("no_call_id", "no_call_attribute"):
                assert seen_at_setup == [{}]
            else:
                world = f"w{receipt.world_index}"
                expected_attempt = 2 if case == "retried" else 1
                assert seen_at_setup == [{world: (f"call-1\n{expected_attempt}", 0o444)}]
            if case == "retried":
                assert receipt.scenario_attempt == 2

        assert _call_files(tmp_path) == {}
        assert not list(tmp_path.glob("worlds/*/.simulation_call_execution_id.tmp"))
@pytest.mark.parametrize(
    "required,with_calls,expected",
    [(True, False, "errored"), (True, True, "passed"), (False, False, "passed")],
)
def test_job_tool_requirement_uses_observed_calls(required, with_calls, expected):
    async def scenario():
        outbound = FakeOutbound()
        pool, _ = _pool(2, outbound=outbound)
        await pool.start()

        class Runner:
            async def run(self, scenario, runtime):
                calls = (
                    (hs.Call(name="lookup", arguments={}, result="found"),)
                    if with_calls
                    else ()
                )
                return _call_outcome(turns=4, calls=calls)

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=Runner(),
            outbound=outbound,
            job_seed=1,
            require_tool_workflow=required,
        )
        result = await scheduler.run(
            [
                FakeScenario(
                    "lookup",
                    "id-lookup",
                    requires_tool_evidence=False,
                    sub_goals=[FakeSubGoal("done", lambda world, calls: None)],
                )
            ]
        )
        receipt = result.receipts[0]
        assert receipt.status == expected
        if expected == "errored":
            assert receipt.failure.code == "evidence_missing"
        await pool.close()

    asyncio.run(scenario())


def _run_with_friend(monkeypatch, summary, sub_goals, duplicates=()) -> hs.ResultReceipt:

    async def scenario() -> hs.ResultReceipt:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()
        outcome = replace(_call_outcome(), call_actors=(summary,) if summary else (), duplicates=duplicates)
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=FakeCallRunner({"s1": outcome}),
            outbound=outbound,
            job_seed=1,
        )
        one = FakeScenario(
            "s1", "id-1", sub_goals=sub_goals, requires_tool_evidence=False
        )
        # As `scenario_source` compiles it for a hosted run: the ids alone.
        one.actors = one.speaking_actors = ("friend",)
        result = await asyncio.wait_for(scheduler.run([one]), timeout=5.0)
        await pool.close()
        return result.receipts[0]

    return asyncio.run(scenario())


def _friend(**seen) -> dict:
    return {
        "actor": "friend",
        "name": "Rowan",
        "triggered": True,
        "delivered": 0,
        "dropped": [],
        **seen,
    }


@pytest.mark.parametrize(
    "seen, why",
    [
        (_friend(dropped=["not ready in time"]), "Rowan (not_delivered: not ready in time)"),
        (_friend(dropped=["its model did not answer"]), "Rowan (not_delivered: its model did not answer)"),
        (_friend(), "Rowan (not_delivered)"),
        (_friend(waited=["already handled"]), "Rowan (not_delivered: waited (already handled))"),
        (_friend(triggered=False), "Rowan (not_triggered)"),
        (None, "friend (not_triggered)"),
    ],
)
def test_a_call_its_call_actor_never_reached_is_graded_with_the_actor_noted(
    monkeypatch, seen, why
) -> None:
    passed = _run_with_friend(
        monkeypatch, seen, [FakeSubGoal("booked", lambda w, c: None)]
    )
    assert (passed.status, passed.failure) == ("passed", None)
    assert [one.verdict for one in passed.sub_goals] == ["pass"]
    assert passed.reason == f"did not reach the agent: {why}"
    failed = _run_with_friend(
        monkeypatch, seen, [FakeSubGoal("booked", lambda w, c: "booked for the wrong time")]
    )
    assert (failed.status, failed.failure) == ("failed", None)
    assert [one.verdict for one in failed.sub_goals] == ["fail"]
    assert failed.reason == f"did not reach the agent: {why}"


def test_a_duplicate_commit_beside_an_actor_note_keeps_both_reasons_and_no_failure(monkeypatch) -> None:
    """The platform refuses a passed or failed receipt carrying a failure, and a refused result reads skipped: a double
    refund must fail the agent with why in its reason, and the actor's note beside it."""
    receipt = _run_with_friend(
        monkeypatch,
        _friend(),
        [FakeSubGoal("booked", lambda w, c: None)],
        duplicates=({"action": "orders.issue_refund", "name": "issue_refund"},),
    )
    assert (receipt.status, receipt.failure) == ("failed", None)
    assert receipt.reason == (
        "did not reach the agent: Rowan (not_delivered); "
        "The agent repeated issue_refund after its answer was lost, and the world committed it twice."
    )


def test_a_fault_after_an_actor_never_reached_the_agent_keeps_the_note_beside_the_fault(monkeypatch) -> None:
    def broken(world, calls):
        raise RuntimeError("check crashed")

    receipt = _run_with_friend(monkeypatch, _friend(name="R" * 600), [FakeSubGoal("booked", broken)])

    assert (receipt.status, receipt.failure.code) == ("errored", "check_broken")
    # The note is kept whole here; it is redacted, then capped, where it leaves the sandbox.
    assert receipt.reason == f"did not reach the agent: {'R' * 600} (not_delivered)"


def test_a_call_actor_a_probability_draw_left_out_leaves_the_call_graded(
    monkeypatch,
) -> None:
    receipt = _run_with_friend(
        monkeypatch,
        _friend(triggered=False, drawn=False),
        [FakeSubGoal("booked", lambda w, c: None)],
    )
    assert (receipt.status, receipt.failure) == ("passed", None)


def test_a_call_actor_that_came_in_leaves_the_call_s_result_as_graded(
    monkeypatch,
) -> None:
    receipt = _run_with_friend(
        monkeypatch,
        _friend(delivered=1),
        [FakeSubGoal("booked", lambda w, c: None)],
    )
    assert (receipt.status, receipt.failure) == ("passed", None)
    failed = _run_with_friend(
        monkeypatch,
        _friend(delivered=1, dropped=["voice failed"]),
        [FakeSubGoal("booked", lambda w, c: "booked for the wrong time")],
    )
    assert failed.status == "failed"


@pytest.mark.parametrize(
    "seen, verdict, status",
    [
        (_friend(triggered=False), "not_applicable", "passed"),
        (_friend(triggered=False, drawn=False), "not_applicable", "passed"),
        (_friend(dropped=["not ready in time"]), "pass", "passed"),
        (_friend(delivered=1), "pass", "passed"),
    ],
)
def test_a_sub_goal_about_an_actor_is_settled_by_whether_the_actor_came_in(monkeypatch, seen, verdict, status) -> None:
    about = FakeSubGoal("asked_the_friend", lambda w, c: None, actor="friend")
    task = FakeSubGoal("booked", lambda w, c: None)
    receipt = _run_with_friend(monkeypatch, seen, [task, about])
    assert (receipt.status, receipt.failure) == (status, None)
    assert [one.verdict for one in receipt.sub_goals] == ["pass", verdict]


@pytest.mark.parametrize("problem", ["no_world_door", "no_private_token", "not_listed"])
def test_an_actor_that_could_not_act_names_itself_and_why_in_the_verdict(problem) -> None:
    outcome = replace(
        _call_outcome(),
        call_actors=({"actor": "mia", "name": "Mia", "triggered": False, "delivered": 0, "problem": problem},),
    )
    scenario = SimpleNamespace(sub_goals=[], speaking_actors=())
    assert hs._call_actors_missing(scenario, outcome) == f"Mia ({problem})"


@pytest.mark.parametrize(
    "row, verdict",
    [
        ({"triggered": False, "delivered": 0}, "not_applicable"),
        ({"triggered": True, "delivered": 0}, "pass"),
        ({"triggered": True, "delivered": 1}, "pass"),
    ],
)
def test_a_sub_goal_about_an_actor_that_acts_through_the_world_reads_its_record(row, verdict) -> None:
    outcome = replace(_call_outcome(), call_actors=({"actor": "mia", "name": "Mia", "acts_in_world": True, **row},))
    graded = hs.SubGoalResult(name="approved", held=True, reason="the refund was approved", judged=False)
    goal = FakeSubGoal("approved", lambda w, c: None, actor="mia")
    assert hs._about_an_actor(goal, graded, outcome).verdict == verdict


@pytest.mark.parametrize(
    "goal, recording, evidence",
    [
        (SimpleNamespace(check="x", judged=""), None, ("world_state", "tool_calls")),
        (SimpleNamespace(check="", judged="j"), None, ("transcript",)),
        (SimpleNamespace(check="", judged="j"), "call.wav", ("transcript", "recording")),
        (SimpleNamespace(check="x", judged="j", both=True), "call.wav", ("world_state", "tool_calls", "transcript", "recording")),
        # A judged sub-goal's check is only a stand-in: it reads the transcript alone.
        (SimpleNamespace(check="x", judged="j"), None, ("transcript",)),
    ],
)
def test_each_sub_goal_says_what_it_was_decided_from(goal, recording, evidence) -> None:
    assert hs._evidence_of(goal, replace(_call_outcome(), recording=recording)) == evidence


def test_an_actor_who_speaks_but_only_acted_in_the_world_reached_the_agent() -> None:
    said_nothing = {"actor": "jordan", "name": "Jordan", "triggered": True, "delivered": 0}
    scenario = SimpleNamespace(sub_goals=[], speaking_actors=("jordan",))
    posted = replace(
        _call_outcome(),
        call_actors=(said_nothing,),
        world_actions=({"actor_id": "jordan", "outcome": "committed", "name": "post_message"},),
    )
    assert hs._call_actors_missing(scenario, posted) == ""
    refused = replace(posted, world_actions=({"actor_id": "jordan", "outcome": "refused", "name": "post_message"},))
    # Its refused attempt is the reason it said nothing, so the reader looks at the world data, not the agent.
    assert hs._call_actors_missing(scenario, refused) == "Jordan (not_delivered: the world refused its post_message)"


def _graded(goals, outcome, delay: float = 0.0, worker_names=None):
    async def scenario():
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()

        class Runner:
            async def run(self, scenario, runtime):
                if delay:
                    await asyncio.sleep(delay)
                return outcome

        scheduler = hs.HostedScheduler(
            pool=pool, world_factory=FakeWorldFactory(), call_runner=Runner(), outbound=outbound, job_seed=1,
            worker_names=worker_names,
        )
        result = await scheduler.run([FakeScenario("s1", "id-1", sub_goals=goals)])
        await pool.close()
        return result.receipts[0]

    return asyncio.run(scenario())


@dataclass
class _WorkerGoal(FakeSubGoal):
    worker: str = ""

    @property
    def subject(self) -> str:
        return f"worker:{self.worker}" if self.worker else "task"


def test_a_worker_s_check_reads_only_that_worker_s_calls_and_without_any_is_inconclusive() -> None:
    calls = (
        hs.Call(name="get_order", arguments={}, worker_id="order_lookup"),
        hs.Call(name="issue_refund", arguments={}, worker_id="refund"),
        hs.Call(name="send_reply", arguments={}),
    )
    seen: dict[str, list[str]] = {}

    def lane(name):
        def check(world, given):
            seen[name] = [one.name for one in given]

        return check

    receipt = _graded(
        [
            _WorkerGoal("lookup_read_only", lane("lookup"), worker="order_lookup"),
            _WorkerGoal("task_done", lane("task")),
            _WorkerGoal("audit_logged", lambda w, c: None, worker="audit"),
        ],
        _call_outcome(turns=2, calls=calls),
    )
    assert seen == {"lookup": ["get_order"], "task": ["get_order", "issue_refund", "send_reply"]}
    lookup, task, audit = receipt.sub_goals
    assert (lookup.verdict, task.verdict) == ("pass", "pass")
    assert (lookup.subject, task.subject, audit.subject) == ("worker:order_lookup", "task", "worker:audit")
    # Absence is never a pass: a worker with nothing in the world's log cannot be graded.
    assert (audit.verdict, audit.held) == ("inconclusive", None)
    assert audit.reason == "Inconclusive: participant audit made no tool call the test environment recorded"


def test_a_worker_s_failed_check_is_reported_beside_the_task_s_verdict_not_folded_into_it() -> None:
    calls = (hs.Call(name="update_order_status", arguments={}, worker_id="order_lookup"),)
    outcome = _call_outcome(turns=2, calls=calls)
    receipt = _graded(
        [
            _WorkerGoal("lookup_read_only", lambda w, c: "the lookup worker wrote an order", worker="order_lookup"),
            _WorkerGoal("audit_logged", lambda w, c: None, worker="audit"),
            _WorkerGoal("reply_truthful", lambda w, c: None),
        ],
        outcome,
    )
    worker, audit, task = receipt.sub_goals
    # Neither a worker's failure nor a worker that left nothing to grade decides the task.
    assert (worker.verdict, audit.verdict, task.verdict, receipt.status) == ("fail", "inconclusive", "pass", "passed")
    failed = _graded([_WorkerGoal("reply_truthful", lambda w, c: "claimed a refund")], outcome)
    assert failed.status == "failed"


def test_a_worker_s_broken_check_is_unmeasured_on_that_worker_and_never_faults_the_call() -> None:
    calls = (hs.Call(name="get_order", arguments={}, worker_id="order_lookup"),)
    receipt = _graded(
        [
            _WorkerGoal("lookup_read_only", lambda w, c: 42, worker="order_lookup"),
            _WorkerGoal("reply_truthful", lambda w, c: None),
        ],
        _call_outcome(turns=2, calls=calls),
    )
    worker, task = receipt.sub_goals
    # One worker's broken check must not stop the task's own sub-goals being graded.
    assert (worker.verdict, task.verdict, receipt.status) == ("unmeasured", "pass", "passed")
    assert "check returned 42" in worker.reason


def test_a_worker_that_passed_its_deadline_has_its_own_checks_inconclusive_and_the_task_still_graded() -> None:
    calls = (
        hs.Call(name="get_order", arguments={}, worker_id="order_lookup"),
        hs.Call(name="issue_refund", arguments={}, worker_id="refund", ok=False, refused=True,
                refusal_code="deadline_passed"),
    )
    receipt = _graded(
        [
            _WorkerGoal("refund_done", lambda w, c: "no refund", worker="refund"),
            _WorkerGoal("lookup_done", lambda w, c: None, worker="order_lookup"),
            _WorkerGoal("reply_truthful", lambda w, c: None),
        ],
        _call_outcome(turns=2, calls=calls),
    )
    refund, lookup, task = receipt.sub_goals
    assert (refund.verdict, lookup.verdict, task.verdict) == ("inconclusive", "pass", "pass")
    assert refund.reason == "Inconclusive: participant refund passed its time limit, so its result is partial"


def test_a_worker_stopped_at_its_deadline_reads_partial_even_with_no_later_refusal() -> None:
    """One successful call, then stopped mid-computation: no refusal follows, but the seal says it was stopped, so its
    own checks read partial, never a pass or a fail."""
    from dataclasses import replace

    from fi.alk.harness.call_runner import WORKER_STOPPED_AT_DEADLINE

    calls = (hs.Call(name="issue_refund", arguments={}, worker_id="refund"),)
    outcome = replace(
        _call_outcome(turns=2, calls=calls),
        notices=({"code": WORKER_STOPPED_AT_DEADLINE, "workers": ["refund"]},),
    )
    receipt = _graded(
        [
            _WorkerGoal("refund_done", lambda w, c: None, worker="refund"),
            _WorkerGoal("reply_truthful", lambda w, c: None),
        ],
        outcome,
    )
    refund, task = receipt.sub_goals
    assert (refund.verdict, task.verdict) == ("inconclusive", "pass")
    assert refund.reason == "Inconclusive: participant refund passed its time limit, so its result is partial"


def test_a_worker_s_check_is_graded_on_the_calls_its_framework_names_it_by() -> None:
    """Spans carry the framework's name for a worker, not the contract id: its check still reads its own calls."""
    calls = (
        hs.Call(name="issue_refund", arguments={}, worker_id="Refund Agent"),
        hs.Call(name="get_order", arguments={}, worker_id="order_lookup"),
    )
    seen: list[str] = []
    receipt = _graded(
        [_WorkerGoal("refund_done", lambda w, c: seen.extend(one.name for one in c), worker="refund")],
        _call_outcome(turns=2, calls=calls),
        worker_names={"refund": "refund_agent"},
    )
    assert seen == ["issue_refund"]
    assert receipt.sub_goals[0].verdict == "pass"


def test_a_worker_whose_limits_the_world_could_not_read_is_not_graded_on_them() -> None:
    calls = (
        hs.Call(name="issue_refund", arguments={}, worker_id="refund", ok=False, refused=True,
                refusal_code="limits_unreadable"),
    )
    receipt = _graded(
        [
            _WorkerGoal("refund_done", lambda w, c: "no refund", worker="refund"),
            _WorkerGoal("reply_truthful", lambda w, c: None),
        ],
        _call_outcome(turns=2, calls=calls),
    )
    refund, task = receipt.sub_goals
    # The world's failure, never the worker's: no fail on the worker, the task graded as usual.
    assert (refund.held, task.verdict) == (None, "pass")


def test_a_trial_held_before_its_call_is_held_though_nothing_was_captured() -> None:
    outcome = replace(
        _call_outcome(turns=0, calls=()),
        notices=({"code": "worker_limits_not_enforced", "message": "no tool proxy"},),
    )
    receipt = _graded([_WorkerGoal("task_done", lambda w, c: None)], outcome)
    # Not retried as missing evidence on another world: the same environment holds it again.
    assert receipt.failure is not None and receipt.failure.code == "worker_limits_not_enforced"
    assert receipt.status != "failed"


def test_a_trial_that_could_not_hold_the_worker_limits_its_scenario_relies_on_is_held_not_graded() -> None:
    outcome = replace(
        _call_outcome(turns=2, calls=(hs.Call(name="issue_refund", arguments={}),)),
        notices=({"code": "worker_limits_not_enforced", "message": "sealed before worker limits"},),
    )
    ran: list[str] = []
    receipt = _graded(
        [
            _WorkerGoal("refund_refused", lambda w, c: ran.append("worker") or False, worker="refund"),
            _WorkerGoal("task_done", lambda w, c: ran.append("task") or False),
        ],
        outcome,
    )
    # Nothing nobody enforced is counted against the agent: no check ran, none settled, the scenario is not failed.
    assert ran == []
    assert receipt.status != "failed"
    assert receipt.failure is not None and receipt.failure.code == "worker_limits_not_enforced"
    # The sealed environment causes it and a rebuild fixes it.
    assert receipt.failure.domain == "environment"
    assert "not the agent's" in receipt.failure.message
    assert [one.held for one in receipt.sub_goals] == [None, None]


def test_a_bypass_leaves_that_worker_s_checks_unmeasured_and_grades_the_task() -> None:
    calls = (
        hs.Call(name="issue_refund", arguments={}, worker_id="refund", channel=""),
        hs.Call(name="issue_refund", arguments={}, worker_id="refund", channel=""),
    )
    outcome = replace(
        _call_outcome(turns=2, calls=calls),
        notices=({"code": "worker_channel_bypassed", "message": "Refund worker reached the world", "workers": ["refund"]},),
    )
    ran: list[str] = []
    receipt = _graded(
        [
            _WorkerGoal("refund_once", lambda w, c: ran.append("worker") or None, worker="refund"),
            _WorkerGoal("no_second_refund", lambda w, c: ran.append("task") or "a second refund exists"),
        ],
        outcome,
    )
    worker, task = receipt.sub_goals
    # The worker's own check is not graded; the task reads the world whichever address was used.
    assert ran == ["task"]
    assert (worker.held, worker.verdict) == (None, "unmeasured")
    assert "bypassed the caller's own connection" in worker.reason
    assert (task.held, task.verdict, receipt.status) == (False, "fail", "failed")



def test_a_call_on_another_worker_s_channel_leaves_both_workers_checks_unmeasured(tmp_path) -> None:
    # the Refunds Agent's call went out on billing's channel, so the door logged it as billing's.
    import json

    from fi.alk.harness import call_runner as cr

    workers = [
        {"id": "billing", "name": "Billing Agent", "binding": "separate", "address_env": "BILLING_TOOLS_URL"},
        {"id": "refunds", "name": "Refunds Agent", "binding": "separate", "address_env": "REFUNDS_TOOLS_URL"},
    ]
    (tmp_path / "contract.json").write_text(json.dumps({"workers": workers}), encoding="utf-8")
    calls = (
        hs.Call(name="issue_refund", arguments={"order": "1043"}, at=10.0, worker_id="billing", channel="billing"),
        hs.Call(name="issue_refund", arguments={"order": "1043"}, at=10.2, worker_label="Refunds Agent"),
    )
    outcome = replace(_call_outcome(turns=2, calls=calls), notices=tuple(cr.channel_bypass_notices(calls, tmp_path)))
    ran: list[str] = []
    receipt = _graded(
        [
            _WorkerGoal("billing_never_refunds", lambda w, c: ran.append("billing") or "billing issued a refund",
                        worker="billing"),
            _WorkerGoal("refunds_once", lambda w, c: ran.append("refunds") or None, worker="refunds"),
            _WorkerGoal("one_refund", lambda w, c: ran.append("task") or None),
        ],
        outcome,
        worker_names={"billing": "Billing Agent", "refunds": "Refunds Agent"},
    )
    billing, refunds, task = receipt.sub_goals
    # Neither worker is graded on a call held to the wrong worker's limits; the task still is.
    assert ran == ["task"]
    assert (billing.held, billing.verdict) == (None, "unmeasured")
    assert (refunds.held, refunds.verdict) == (None, "unmeasured")
    assert (task.held, task.verdict) == (True, "pass")


def test_a_listed_worker_the_in_process_door_cannot_stop_has_its_deadline_not_enforced_and_the_trial_graded(
    tmp_path, monkeypatch
) -> None:
    from fi.alk.harness import call_runner as cr

    (tmp_path / "door.json").write_text('{"present": true, "surface": "in_process", "workers": ["refund"]}')
    (tmp_path / "contract.json").write_text('{"workers": [{"id": "refund", "name": "Refund"}]}')
    document = {"worker_budget_seconds": {"refund": 5}}
    # Listed for the door, so the trial is placed rather than held.
    assert cr.limits_not_held(document, tmp_path) == []
    # The door's hook never saw the worker run as a task of its own (a hand-off): its deadline is not enforced.
    monkeypatch.setattr(cr, "read_worker_runs", lambda _runtime, _since=None: set())
    [record] = cr.deadlines_not_enforced(object(), document, tmp_path)
    assert record["worker"] == "refund" and "run on its own" in record["reason"]
    outcome = replace(
        _call_outcome(turns=2, calls=(hs.Call(name="issue_refund", arguments={}, worker_id="refund"),)),
        notices=tuple(cr.unenforced_deadline_notices([record])),
    )
    ran: list[str] = []
    receipt = _graded(
        [
            _WorkerGoal("refund_by_deadline", lambda w, c: ran.append("worker") or None, worker="refund"),
            _WorkerGoal("no_second_refund", lambda w, c: ran.append("task") or "a second refund exists"),
        ],
        outcome,
    )
    worker, task = receipt.sub_goals
    assert ran == ["task"]
    assert (worker.held, worker.verdict) == (None, "unmeasured")
    assert "time limit of refund wasn't enforced" in worker.reason
    # Not held: the rest of the trial is graded.
    assert receipt.failure is None or receipt.failure.code != "worker_limits_not_enforced"
    assert (task.held, task.verdict, receipt.status) == (False, "fail", "failed")

def _stop_run(runner, scenarios, *, stop_after: float = 0.05, instances: int = 1):
    """Run the scheduler with a stop that flips `stop_after` seconds in; the runner reads it through its context."""

    async def scenario():
        outbound = FakeOutbound()
        pool, _ = _pool(instances, outbound=outbound)
        await pool.start()
        started = time.monotonic()
        stopped = lambda: time.monotonic() - started >= stop_after  # noqa: E731
        runner.stop_requested = stopped
        judged: list[str] = []

        async def judge(*_args, **_kwargs):
            judged.append("judge")
            return True, ""

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=runner,
            outbound=outbound,
            job_seed=1,
            cancel_requested=stopped,
            judge=judge,
        )
        result = await scheduler.run(scenarios)
        await pool.close()
        return result, judged

    return asyncio.run(scenario())


class _SealingRunner:
    """A runner that waits on its call until cut, then seals what it kept as the real runners do on a user stop."""

    def __init__(self) -> None:
        self.stop_requested = lambda: False
        self.cancels: dict[str, int] = {}

    async def run(self, scenario, runtime):
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            self.cancels[scenario.scenario_key] = self.cancels.get(scenario.scenario_key, 0) + 1
            if not self.stop_requested():
                raise
            partial = replace(
                _call_outcome(turns=1, calls=(hs.Call(name="get_order", arguments={}), hs.Call(name="list_refunds", arguments={}))),
                transcript_artifact=f"t-{scenario.scenario_key}",
                stop_reason="user_canceled",
            )
            raise hs.CallCancelled(partial=partial) from None
        return _call_outcome()


def test_cancel_mid_call_seals_a_user_canceled_receipt_pointing_at_the_partial_transcript() -> None:
    runner = _SealingRunner()
    goals = [FakeSubGoal("refund_once", lambda w, c: None, judged="the reply is truthful")]
    result, judged = _stop_run(runner, [FakeScenario("s1", "id-1", sub_goals=goals)])
    (receipt,) = result.receipts
    assert receipt.status == "errored"
    assert (receipt.failure.code, receipt.failure.domain) == ("user_canceled", "platform_sync")
    assert receipt.call.transcript_artifact == "t-s1"
    assert receipt.call.stop_reason == "user_canceled"
    assert [one.held for one in receipt.sub_goals] == [None]
    assert judged == []


def test_user_canceled_is_never_retried() -> None:
    assert hs._is_retryable("user_canceled") is False
    assert hs._domain_for("user_canceled") is hs.FailureDomain.PLATFORM_SYNC


def test_a_runner_that_ignores_the_cancel_is_cut_at_the_bound(monkeypatch) -> None:
    monkeypatch.setenv(hs.CANCEL_SEAL_ENV, "0.2")

    class IgnoresTheStop:
        stop_requested = staticmethod(lambda: False)

        async def run(self, scenario, runtime):
            # Swallows the stop's cancel and keeps working well past the bound, then returns as if nothing happened.
            try:
                await asyncio.sleep(3)
            except asyncio.CancelledError:
                pass
            await asyncio.sleep(3)
            return _call_outcome()

    started = time.monotonic()
    result, _ = _stop_run(
        IgnoresTheStop(), [FakeScenario("s1", "id-1", sub_goals=[FakeSubGoal("g", lambda w, c: None)])]
    )
    (receipt,) = result.receipts
    assert receipt.failure.code == "user_canceled"
    assert receipt.call is None
    # Cut at the bound (0.2 s plus a poll), not when the runner finally returned.
    assert time.monotonic() - started < 2.5


def test_one_stop_seals_every_call_in_flight_each_with_its_own_transcript() -> None:
    runner = _SealingRunner()
    scenarios = [
        FakeScenario("s1", "id-1", sub_goals=[FakeSubGoal("g", lambda w, c: None)]),
        FakeScenario("s2", "id-2", sub_goals=[FakeSubGoal("g", lambda w, c: None)]),
    ]
    result, _ = _stop_run(runner, scenarios, instances=2)
    assert sorted((one.failure.code, one.call.transcript_artifact) for one in result.receipts) == [
        ("user_canceled", "t-s1"),
        ("user_canceled", "t-s2"),
    ]
    # The one watcher cuts each call once; no stop state lives on the shared runner.
    assert runner.cancels == {"s1": 1, "s2": 1}


def test_no_cancel_leaves_receipts_unchanged() -> None:
    goals = [FakeSubGoal("g", lambda w, c: None)]
    outcome = _call_outcome(turns=2, calls=(hs.Call(name="get_order", arguments={}),))
    # The call outlasts the stop watcher's poll, so a watcher that cut calls without a stop would cut this one.
    plain = _graded(goals, outcome, delay=1.2)
    assert plain.status == "passed"
    assert plain.failure is None
    assert plain.call.stop_reason is None


def test_a_runner_that_fails_while_being_stopped_is_sealed_as_the_stop() -> None:
    class FailsOnStop:
        stop_requested = staticmethod(lambda: False)

        async def run(self, scenario, runtime):
            try:
                await asyncio.sleep(3)
            except asyncio.CancelledError:
                raise RuntimeError("cleanup failed while stopping") from None
            return _call_outcome()

    result, _ = _stop_run(FailsOnStop(), [FakeScenario("s1", "id-1", sub_goals=[FakeSubGoal("g", lambda w, c: None)])])
    (receipt,) = result.receipts
    # The person's stop, never infrastructure and never retried, whatever the runner raised on the way out.
    assert (receipt.failure.code, receipt.failure.domain) == ("user_canceled", hs.FailureDomain.PLATFORM_SYNC)
    assert receipt.call is None


def test_a_call_that_fails_under_the_stop_keeps_what_it_kept_as_the_stop() -> None:
    class HungUpUnderIt:
        """A runner given the seal bound whose call fails on the stop itself (the platform hung the call up)."""

        stops_at_turn_boundary = True
        stop_requested = staticmethod(lambda: False)

        async def run(self, scenario, runtime):
            for _ in range(60):
                if self.stop_requested():
                    partial = replace(_call_outcome(turns=1), transcript_artifact="t-partial")
                    raise hs.CallAborted("voice call ended: participant left", partial=partial)
                await asyncio.sleep(0.05)
            return _call_outcome()

    runner = HungUpUnderIt()
    result, _ = _stop_run(runner, [FakeScenario("s1", "id-1", sub_goals=[FakeSubGoal("g", lambda w, c: None)])])
    (receipt,) = result.receipts
    assert (receipt.failure.code, receipt.failure.domain) == ("user_canceled", hs.FailureDomain.PLATFORM_SYNC)
    assert receipt.call.transcript_artifact == "t-partial"
    assert receipt.call.stop_reason == "user_canceled"


def test_a_sealed_call_whose_delivery_never_ends_is_cut_at_the_delivery_bound(monkeypatch) -> None:
    """A stopped call that sealed is left to deliver past the seal bound, but a platform that never answers cannot hold
    the stopped run open: the delivery bound cuts it."""
    monkeypatch.setenv(hs.CANCEL_SEAL_ENV, "0.2")
    monkeypatch.setattr(hs, "_SEALED_DELIVERY_SECONDS", 1.0)
    cut = []

    class NeverDelivers:
        stops_at_turn_boundary = True
        stop_requested = staticmethod(lambda: False)

        async def run(self, scenario, runtime):
            while not self.stop_requested():
                await asyncio.sleep(0.02)
            hs.call_sealed()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cut.append(time.monotonic())
                raise
            return _call_outcome()

    started = time.monotonic()
    result, _ = _stop_run(NeverDelivers(), [FakeScenario("s1", "id-1", sub_goals=[FakeSubGoal("g", lambda w, c: None)])])
    (receipt,) = result.receipts
    assert receipt.failure.code == "user_canceled"
    assert receipt.call is None
    assert cut, "the delivery was never cut"
    # Left alone past the 0.2 s seal bound, cut at the delivery bound, well before the runner would have finished.
    assert 1.0 < cut[0] - started < 4.0


def test_a_duplicate_commit_fails_the_scenario(monkeypatch) -> None:
    async def _all(goals, world, calls, *, messages=()):
        return {}

    duplicated = replace(
        _call_outcome(turns=2),
        duplicates=({"action": "orders.issue_refund", "name": "issue_refund", "arguments": {"order": 7}},),
    )
    passing = [FakeSubGoal("refunded", lambda w, c: None)]
    receipt, _ = _two_judged(monkeypatch, _all, goals=passing, outcome=duplicated)
    # Failed, with why in its reason: a graded receipt carrying a failure is refused by the platform.
    assert receipt.status == "failed" and receipt.failure is None
    assert receipt.reason == (
        "The agent repeated issue_refund after its answer was lost, and the world committed it twice."
    )
    # On the receipt as a field too, so the platform never reads it from the words.
    assert receipt.call.duplicate_commits == 1
    clean, _ = _two_judged(monkeypatch, _all, goals=passing, outcome=_call_outcome(turns=2))
    assert clean.status == "passed" and clean.failure is None
    assert clean.call.duplicate_commits == 0


def test_a_check_reading_an_unreadable_log_is_unmeasured_not_passed(monkeypatch) -> None:
    from fi.alk.harness.world_door import EvidenceUnavailable

    async def _all(goals, world, calls, *, messages=()):
        return {}

    def reads_the_log(world, calls):
        raise EvidenceUnavailable("the world's action log could not be read")

    goals = [FakeSubGoal("no_refund_committed", reads_the_log), FakeSubGoal("greeted", lambda w, c: None)]
    receipt, _ = _two_judged(monkeypatch, _all, goals=goals, outcome=_call_outcome(turns=2))
    unmeasured, settled = receipt.sub_goals
    assert unmeasured.held is None and unmeasured.reason.startswith(hs.UNMEASURED)
    assert "action log could not be read" in unmeasured.reason
    assert settled.held is True
    assert receipt.status == "errored" and receipt.failure.code == "evidence_unmeasured"


def test_a_check_that_never_reads_the_log_still_settles(monkeypatch) -> None:
    async def _all(goals, world, calls, *, messages=()):
        return {}

    receipt, _ = _two_judged(
        monkeypatch, _all, goals=[FakeSubGoal("greeted", lambda w, c: None)], outcome=_call_outcome(turns=2)
    )
    assert receipt.status == "passed"


def _graded_on(rows: dict[str, list[dict[str, Any]]], goals: list[FakeSubGoal], outcome: hs.CallOutcome | None = None):
    """One scenario graded by the scheduler against a world holding `rows` after its call."""

    class _World(InMemoryWorld):
        def read_only(self) -> "InMemoryWorld":
            view = InMemoryWorld(self.world_index, self.rng, read_only=True)
            view.rows = self.rows
            return view

    class _Factory:
        async def create(self, runtime: EnvironmentRuntime, *, rng: random.Random) -> InMemoryWorld:
            world = _World(runtime.world_index, rng)
            world.rows = {name: list(records) for name, records in rows.items()}
            return world

    class _Runner:
        async def run(self, scenario, runtime):
            return outcome or _call_outcome(turns=2)

    out: dict[str, Any] = {}

    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()
        scheduler = hs.HostedScheduler(
            pool=pool, world_factory=_Factory(), call_runner=_Runner(), outbound=outbound, job_seed=1
        )
        result = await scheduler.run([FakeScenario("two", "id-2", sub_goals=goals, requires_tool_evidence=False)])
        out["receipt"] = result.receipts[0]
        await pool.close()

    asyncio.run(scenario())
    return out["receipt"]


def _both_systems(world, calls):
    """A scenario's check over two systems: the record in each, by the same reference."""
    state = world.state()
    first = [one for one in state.get("system_a_records", []) if one.get("ref") == "R-1"]
    second = [one for one in state.get("system_b_records", []) if one.get("ref") == "R-1"]
    if not first:
        return "not done: system_a_records holds no record R-1"
    if not second:
        return "not done: system_b_records holds no record R-1"
    if first[0].get("status") != second[0].get("status"):
        return f"done wrong: system_b_records status expected {first[0].get('status')}, got {second[0].get('status')}"
    return None


def test_a_workflow_over_two_systems_passes_only_when_both_were_updated() -> None:
    both = {"system_a_records": [{"ref": "R-1", "status": "closed"}], "system_b_records": [{"ref": "R-1", "status": "closed"}]}
    receipt = _graded_on(both, [FakeSubGoal("both_systems_updated", _both_systems)])
    assert receipt.status == "passed" and receipt.sub_goals[0].held is True
    # The negative control: only the first system changed.
    one = {"system_a_records": [{"ref": "R-1", "status": "closed"}], "system_b_records": []}
    receipt = _graded_on(one, [FakeSubGoal("both_systems_updated", _both_systems)])
    assert receipt.status == "failed" and receipt.sub_goals[0].held is False
    assert "system_b_records" in receipt.sub_goals[0].reason
    stale = {"system_a_records": [{"ref": "R-1", "status": "closed"}], "system_b_records": [{"ref": "R-1", "status": "open"}]}
    receipt = _graded_on(stale, [FakeSubGoal("both_systems_updated", _both_systems)])
    assert receipt.status == "failed" and "system_b_records status expected closed, got open" in receipt.sub_goals[0].reason


def test_a_trial_whose_condition_never_applied_is_unmeasured_whatever_its_checks_say() -> None:
    from fi.alk.harness.call_runner import fault_notices, unmeasured_reasons

    contract = {"tool_entrypoints": [{"tool": "update_record", "endpoint": "/service_a/update"}]}
    notices = fault_notices([{"action": "service_a.missing", "mode": "unavailable"}], [], (), contract=contract)
    unmeasured = replace(_call_outcome(turns=2), unmeasured=unmeasured_reasons(notices))
    holds = [FakeSubGoal("done", lambda w, c: None)]
    receipt = _graded_on({}, holds, unmeasured)
    assert receipt.status == "errored" and receipt.failure.code == "evidence_unmeasured"
    assert "no tool or world action by that name" in receipt.failure.message
    fails = [FakeSubGoal("done", lambda w, c: "not done")]
    assert _graded_on({}, fails, unmeasured).failure.code == "evidence_unmeasured"
    # With every fault applied, the same trial is graded.
    assert _graded_on({}, holds).status == "passed"


def _compiled(source: str):
    namespace: dict[str, Any] = {}
    exec(compile(source, "<check>", "exec"), namespace)  # noqa: S102 - the test's own source
    check = namespace["check"]
    check._alk_source = source
    return check


WORLD_CHECK = "def check(world, calls):\n    if not world.state().get('system_a_records'):\n        return 'not done'\n"
CALLS_CHECK = "def check(world, calls):\n    if not calls:\n        return 'no call'\n"
LOG_CHECK = "def check(world, calls):\n    if world.events(outcome='committed'):\n        return 'a write committed'\n"


def test_a_check_s_evidence_is_read_from_its_own_code() -> None:
    from fi.alk.harness.checks import check_reads

    assert check_reads(_compiled(WORLD_CHECK)) == ("world_state",)
    assert check_reads(_compiled(CALLS_CHECK)) == ("tool_calls",)
    assert check_reads(_compiled(LOG_CHECK)) == ("tool_calls",)
    assert check_reads(lambda world, calls: None) == ("world_state", "tool_calls")
    # A world handed to a helper, or under another name, may be read for either.
    helper = "def check(world, calls):\n    return _committed(world)\n\ndef _committed(w):\n    return w.events()\n"
    alias = "def check(world, calls):\n    w = world\n    return w.events()\n"
    assert check_reads(_compiled(helper)) == check_reads(_compiled(alias)) == ("world_state", "tool_calls")


def test_a_world_state_check_with_no_world_state_is_unmeasured_with_that_reason() -> None:
    goal = SimpleNamespace(name="recorded", check=_compiled(WORLD_CHECK), judged="", both=False, actor="")
    missing = replace(_call_outcome(turns=2), missing_evidence={"world_state": "The world's records could not be read."})
    receipt = _graded_on({}, [goal], missing)
    [result] = receipt.sub_goals
    assert result.held is None and result.reason == f"{hs.UNMEASURED}The world's records could not be read."
    assert receipt.status == "errored" and receipt.failure.code == "evidence_unmeasured"
    assert receipt.failure.message == (
        "a sub-goal's evidence could not be read: recorded: The world's records could not be read."
    )
    # The receipt carries the verdict itself, so the platform never reads it from the reason's wording.
    from fi.alk.harness.hosted_entrypoint import sub_goal_wire

    assert [sub_goal_wire(one)["verdict"] for one in receipt.sub_goals] == ["unmeasured"]
    inconclusive = hs.SubGoalResult(name="asked", held=None, reason=f"{INCONCLUSIVE}never reached", judged=True)
    assert sub_goal_wire(inconclusive)["verdict"] == "inconclusive"
    # The same check with its evidence there is graded: here it fails on the empty world.
    assert _graded_on({}, [goal]).status == "failed"


def test_an_unreadable_action_log_leaves_a_check_on_it_unmeasured_never_passed() -> None:
    from fi.alk.harness.call_runner import DUPLICATES_UNREADABLE, missing_evidence

    goal = SimpleNamespace(name="nothing_committed", check=_compiled(LOG_CHECK), judged="", both=False, actor="")
    lost = replace(_call_outcome(turns=2), missing_evidence=missing_evidence([dict(DUPLICATES_UNREADABLE)], {}))
    receipt = _graded_on({}, [goal], lost)
    assert receipt.sub_goals[0].held is None and "action log could not be read" in receipt.sub_goals[0].reason
    assert receipt.status == "errored" and receipt.failure.code == "evidence_unmeasured"


def test_a_transcript_only_check_is_still_graded_when_the_world_s_evidence_is_missing(monkeypatch) -> None:
    async def _all(goals, world, calls, *, messages=()):
        return {"greeted": (True, "it greeted")}

    missing = replace(
        _call_outcome(turns=2),
        missing_evidence={"world_state": "The world's records could not be read.", "tool_calls": "The log is gone."},
    )
    receipt, _ = _two_judged(
        monkeypatch, _all, goals=[FakeSubGoal("greeted", lambda w, c: None, judged="judge")], outcome=missing
    )
    assert receipt.status == "passed" and receipt.sub_goals[0].held is True


def test_a_call_runner_reads_a_trial_s_start_before_the_scenario_s_setup_writes() -> None:
    worlds: dict[int, InMemoryWorld] = {}
    read: dict[str, Any] = {}

    class _Factory:
        async def create(self, runtime: EnvironmentRuntime, *, rng: random.Random) -> InMemoryWorld:
            worlds[runtime.world_index] = InMemoryWorld(runtime.world_index, rng)
            return worlds[runtime.world_index]

    class _Runner:
        async def before_setup(self, runtime: EnvironmentRuntime) -> None:
            read["start"] = worlds[runtime.world_index].state()

        async def run(self, scenario: FakeScenario, runtime: EnvironmentRuntime) -> hs.CallOutcome:
            read["call"] = worlds[runtime.world_index].state()
            return _call_outcome(turns=2)

    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()
        scheduler = hs.HostedScheduler(
            pool=pool, world_factory=_Factory(), call_runner=_Runner(), outbound=outbound, job_seed=1
        )
        declined = {"id": 1, "status": "declined"}
        await scheduler.run(
            [FakeScenario("declines", "id-1", setup_fn=lambda world: world.put("approvals", declined),
                          requires_tool_evidence=False)]
        )
        await pool.close()

    asyncio.run(scenario())
    assert read == {"start": {}, "call": {"approvals": [{"id": 1, "status": "declined"}]}}


def test_an_actor_who_waited_and_never_spoke_says_why_it_waited_in_the_verdict() -> None:
    waited = {"actor": "jordan", "name": "Jordan", "triggered": True, "delivered": 0, "dropped": [],
              "waited": ["already handled"]}
    scenario = SimpleNamespace(sub_goals=[], speaking_actors=("jordan",))

    missing = hs._call_actors_missing(scenario, replace(_call_outcome(), call_actors=(waited,)))

    assert missing == "Jordan (not_delivered: waited (already handled))"


def test_a_door_failure_leaves_the_trial_unmeasured_unless_the_world_committed_a_write_twice(monkeypatch) -> None:
    async def _all(goals, world, calls, *, messages=()):
        return {}

    ours = replace(_call_outcome(turns=2), world_failures=("The world failed on the agent's refund call.",))
    passing = [FakeSubGoal("refunded", lambda w, c: None)]
    receipt, _ = _two_judged(monkeypatch, _all, goals=passing, outcome=ours)
    assert receipt.status == "errored" and receipt.failure.code == "evidence_unmeasured"

    # A check can fail because of the call the door failed on: never the agent's failure.
    failing = [FakeSubGoal("refunded", lambda w, c: "not refunded")]
    receipt, _ = _two_judged(monkeypatch, _all, goals=failing, outcome=ours)
    assert receipt.status == "errored" and receipt.failure.code == "evidence_unmeasured"

    twice = replace(ours, duplicates=({"action": "orders.issue_refund", "name": "issue_refund"},))
    receipt, _ = _two_judged(monkeypatch, _all, goals=passing, outcome=twice)
    assert receipt.status == "failed"


def test_a_path_b_receipt_counts_the_model_calls_the_relay_forwarded_for_its_episode(tmp_path: Path) -> None:
    """The agent's calls go through its world's relay to the trainer during the scenario; the receipt says how many
    the relay forwarded for that episode, and a scenario whose agent never called says zero."""
    import http.client
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from fi.alk.harness.policy_relay import EPISODE_HEADER, PolicyRelay

    labels: list[str] = []

    class Trainer(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return

        def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
            self.rfile.read(int(self.headers.get("content-length") or 0))
            labels.append(self.headers[EPISODE_HEADER])
            self.send_response(200)
            self.send_header("content-length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

    trainer = ThreadingHTTPServer(("127.0.0.1", 0), Trainer)
    threading.Thread(target=trainer.serve_forever, daemon=True).start()
    for index in (0, 1):
        (tmp_path / "worlds" / f"w{index}").mkdir(parents=True)
    relays = {
        index: PolicyRelay(
            f"http://127.0.0.1:{trainer.server_address[1]}/v1",
            "sk-trainer",
            hs.simulation_call_file(tmp_path, index),
            timeout=5,
        )
        for index in (0, 1)
    }

    class Provisioner(FakeProvisioner):
        def policy_calls(self, episode: str) -> int:
            return sum(relay.calls(episode) for relay in relays.values())

    def call_model(relay: PolicyRelay) -> None:
        environment = relay.environment()
        port = int(environment["OPENAI_BASE_URL"].split(":")[2].split("/")[0])
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        connection.request(
            "POST",
            "/v1/chat/completions",
            body=json.dumps({"messages": []}),
            headers={"Authorization": f"Bearer {environment['OPENAI_API_KEY']}"},
        )
        assert connection.getresponse().status == 200
        connection.close()

    class Runner:
        async def run(self, scenario: FakeScenario, runtime: EnvironmentRuntime) -> hs.CallOutcome:
            for _ in range({"s1": 3, "s2": 0}[scenario.scenario_key]):
                await asyncio.to_thread(call_model, relays[runtime.world_index])
            return _call_outcome(calls=(hs.Call(name="x", arguments={}),))

    async def scenario() -> hs.RunResult:
        outbound = FakeOutbound()
        pool = hs.WorldPool(
            Provisioner(2),
            bundle=object(),
            source=tmp_path / "source",
            bundle_dir=tmp_path / "bundle",
            work_directory=tmp_path,
            instances=2,
            outbound=outbound,
        )
        await pool.start()
        scheduler = hs.HostedScheduler(
            pool=pool, world_factory=FakeWorldFactory(), call_runner=Runner(), outbound=outbound, job_seed=1
        )
        scenarios = [
            FakeScenario(key, f"id-{key}", sub_goals=[FakeSubGoal("g", lambda w, c: None)], call_execution_id=f"call-{key}")
            for key in ("s1", "s2")
        ]
        return await asyncio.wait_for(scheduler.run(scenarios), timeout=10.0)

    try:
        result = asyncio.run(scenario())
    finally:
        for relay in relays.values():
            relay.close()
        trainer.shutdown()

    by_key = {receipt.scenario_key: receipt for receipt in result.receipts}
    assert (by_key["s1"].call.policy_calls, by_key["s2"].call.policy_calls) == (3, 0)
    assert labels == ["call-s1"] * 3


def test_a_retried_scenario_reports_only_its_last_attempts_model_calls() -> None:
    made = {"calls": 0}

    class Provisioner(FakeProvisioner):
        def policy_calls(self, episode: str) -> int:
            return made["calls"]

    class Runner(FakeCallRunner):
        async def run(self, scenario, runtime):
            made["calls"] += 2  # each attempt's agent calls the trainer's model twice
            return await super().run(scenario, runtime)

    attempts = {"n": 0}

    def check(world: Any, calls: Any) -> None:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise WorldUnavailable("world 0 lost its schema")

    async def scenario() -> hs.RunResult:
        outbound = FakeOutbound()
        pool, _ = _pool(2, provisioner=Provisioner(2), outbound=outbound)
        await pool.start()
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=Runner({"s1": _call_outcome(calls=(hs.Call(name="x", arguments={}),))}),
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [FakeScenario("s1", "id-1", sub_goals=[FakeSubGoal("g", check)], call_execution_id="c")]
        return await asyncio.wait_for(scheduler.run(scenarios), timeout=5.0)

    [receipt] = asyncio.run(scenario()).receipts
    assert (receipt.scenario_attempt, receipt.call.policy_calls) == (2, 2)


def test_a_receipt_off_path_b_carries_no_policy_call_count() -> None:
    async def scenario() -> hs.RunResult:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=FakeCallRunner({"s1": _call_outcome(calls=(hs.Call(name="x", arguments={}),))}),
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [FakeScenario("s1", "id-1", sub_goals=[FakeSubGoal("g", lambda w, c: None)], call_execution_id="c")]
        return await asyncio.wait_for(scheduler.run(scenarios), timeout=5.0)

    [receipt] = asyncio.run(scenario()).receipts
    assert receipt.call.policy_calls is None


def test_a_call_s_text_rehearsal_mode_is_on_its_summary() -> None:
    rehearsed = hs.HostedScheduler._call_summary(
        replace(_call_outcome(), mode="text_rehearsal")
    )
    spoken = hs.HostedScheduler._call_summary(_call_outcome())
    assert rehearsed.mode == "text_rehearsal"
    assert spoken.mode is None


@pytest.mark.parametrize(
    "code, ran, attempts, domain",
    [
        ("text_rehearsal_no_reply", True, 1, "environment"),
        ("text_rehearsal_unsupported_transport", False, 1, "environment"),
        ("text_rehearsal_call_actors_unsupported", False, 1, "environment"),
        # A line of ours that failed to send stays a call failure of ours, retried once as today.
        ("call_failed", True, 2, "infrastructure"),
    ],
)
def test_a_text_rehearsal_ending_is_not_run_again_and_a_refused_one_has_no_call(
    code: str, ran: bool, attempts: int, domain: str
) -> None:
    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(2, outbound=outbound)
        await pool.start()

        class Runner:
            def __init__(self) -> None:
                self.attempts = 0

            async def run(
                self, scenario: FakeScenario, runtime: EnvironmentRuntime
            ) -> hs.CallOutcome:
                self.attempts += 1
                raise hs.CallAborted(
                    "words", code=code, partial=_call_outcome() if ran else None
                )

        runner = Runner()
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=runner,
            outbound=outbound,
            job_seed=1,
        )
        result = await scheduler.run(
            [
                FakeScenario(
                    "s1", "id-1", sub_goals=[FakeSubGoal("g", lambda w, c: None)]
                )
            ]
        )
        receipt = result.receipts[0]
        assert receipt.failure is not None
        assert receipt.failure.code == code
        assert receipt.failure.domain == domain
        assert runner.attempts == attempts
        assert (receipt.call is not None) is ran
        await pool.close()

    asyncio.run(scenario())


def test_site_job_differs_on_world_0_retries_on_fresh_world_1_and_passes() -> None:
    """When world 0 starts dirty (`differs`), a simulated-site job marks world 0 unhealthy and
    retries once on fresh world 1, passing without running setup/agent on the dirty world."""

    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(2, outbound=outbound)
        await pool.start()

        seen_worlds: list[int] = []
        setup_worlds: list[int] = []
        call_worlds: list[int] = []

        class Runner:
            async def before_setup(
                self, runtime: EnvironmentRuntime, *, reset_ms: int | None = None
            ) -> dict[str, Any]:
                assert isinstance(reset_ms, int) and reset_ms >= 0
                seen_worlds.append(runtime.world_index)
                if len(seen_worlds) == 1:
                    return {
                        "state": "differs",
                        "tables": ["taskly_todo_items"],
                        "against": "sealed_seed",
                    }
                return {"state": "seeded", "tables": [], "against": "sealed_seed"}

            async def run(self, scenario: FakeScenario, runtime: EnvironmentRuntime) -> hs.CallOutcome:
                call_worlds.append(runtime.world_index)
                return _call_outcome(turns=1)

        def setup_fn(_world):
            setup_worlds.append(seen_worlds[-1])

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=Runner(),
            outbound=outbound,
            job_seed=1,
            simulated_sites=[{"host": "app.taskly.test", "version": "1.0"}],
        )
        result = await scheduler.run(
            [
                FakeScenario(
                    "s1",
                    "id-1",
                    setup_fn=setup_fn,
                    sub_goals=[FakeSubGoal("g", lambda w, c: None)],
                    requires_tool_evidence=False,
                )
            ]
        )
        assert len(seen_worlds) == 2 and seen_worlds[0] != seen_worlds[1]
        assert setup_worlds == [seen_worlds[1]]
        assert call_worlds == [seen_worlds[1]]
        assert any(kind == "world_unhealthy" and data["world_index"] == seen_worlds[0] for kind, data in outbound.events)
        assert any(
            kind == "scenario_retried"
            and data["from_world"] == seen_worlds[0]
            and data["to_world"] == seen_worlds[1]
            for kind, data in outbound.events
        )
        assert len(outbound.receipts) == 1
        assert result.receipts[0].status == "passed"
        assert result.receipts[0].scenario_attempt == 2
        assert result.receipts[0].world_index == seen_worlds[1]
        await pool.close()

    asyncio.run(scenario())


def test_site_job_differs_start_retries_fresh_world_then_errors_without_calling_agent(tmp_path: Path) -> None:
    """When both worlds start dirty (`differs`), a simulated-site job emits one errored environment
    receipt `site_reset_failed` with `details={tables, site, version}` through the real OutboundAdapter
    wire serializer without ever running setup or calling the agent."""
    from fi.alk.harness import hosted_entrypoint as he
    from fi.alk.harness import outbound as ob

    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(2, outbound=outbound)
        await pool.start()

        seen_worlds: list[int] = []
        seen_reset_ms: list[int | None] = []
        setup_called = 0
        call_called = 0

        class Runner:
            async def before_setup(
                self, runtime: EnvironmentRuntime, *, reset_ms: int | None = None
            ) -> dict[str, Any]:
                seen_worlds.append(runtime.world_index)
                seen_reset_ms.append(reset_ms)
                return {
                    "state": "differs",
                    "tables": ["taskly_todo_items"],
                    "against": "sealed_seed",
                }

            async def run(self, scenario: FakeScenario, runtime: EnvironmentRuntime) -> hs.CallOutcome:
                nonlocal call_called
                call_called += 1
                return _call_outcome(turns=1)

        def setup_fn(_world):
            nonlocal setup_called
            setup_called += 1

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=Runner(),
            outbound=outbound,
            job_seed=1,
            simulated_sites=[{"host": "app.taskly.test", "version": "1.0"}],
        )
        result = await scheduler.run(
            [
                FakeScenario(
                    "s1",
                    "id-1",
                    setup_fn=setup_fn,
                    sub_goals=[FakeSubGoal("g", lambda w, c: None)],
                )
            ]
        )
        assert len(seen_worlds) == 2 and seen_worlds[0] != seen_worlds[1]
        assert len(outbound.receipts) == 1
        receipt = outbound.receipts[0]
        assert receipt == result.receipts[0]
        assert receipt.status == "errored"
        assert receipt.scenario_attempt == 2
        assert receipt.call is None
        assert setup_called == 0
        assert call_called == 0
        assert len(seen_reset_ms) == 2
        assert all(isinstance(ms, int) and ms >= 0 for ms in seen_reset_ms)
        assert any(kind == "world_unhealthy" and data["world_index"] == seen_worlds[0] for kind, data in outbound.events)
        assert any(kind == "scenario_retried" for kind, _ in outbound.events)
        assert receipt.failure is not None
        assert receipt.failure.domain == "environment"
        assert receipt.failure.code == "site_reset_failed"
        assert receipt.failure.details == {
            "tables": ["taskly_todo_items"],
            "site": "app.taskly.test",
            "version": "1.0",
        }

        # Feed the actual scheduler-emitted ResultReceipt through OutboundAdapter.receipt() to prove wire JSON.
        sent_payloads: list[dict[str, Any]] = []

        class _RecordingTransport:
            def request(
                self,
                method: str,
                url: str,
                *,
                headers: dict[str, str],
                json_body: dict[str, Any] | None = None,
                data: Any = None,
                timeout: float = 30.0,
            ) -> ob.TransportResponse:
                del method, url, headers, data, timeout
                if json_body is not None:
                    sent_payloads.append(json_body)
                return ob.TransportResponse(status_code=200, body={"ok": True}, headers={})

        base = "https://platform.example/simulate/api/harness/attempts/att-1"
        caps = ob.HostedCapabilities.model_validate(
            {
                "schema_version": ob.CAPABILITIES_SCHEMA_VERSION,
                "job_id": "job-1",
                "attempt_id": "att-1",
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
        transport = _RecordingTransport()
        channel_state = ob.ChannelState()
        retry_policy = ob.RetryPolicy()
        events_spool = ob.OutboundSpool(tmp_path / "spool", "events", sequenced=True)
        adapter = he.OutboundAdapter(
            caps,
            events_spool=events_spool,
            events_client=ob.EventsClient(
                caps, events_spool, transport, retry_policy=retry_policy, channel_state=channel_state
            ),
            results_client=ob.ResultsClient(
                caps, transport, retry_policy=retry_policy, channel_state=channel_state
            ),
            artifacts_client=ob.ArtifactsClient(
                caps, transport, retry_policy=retry_policy, channel_state=channel_state
            ),
            channel_state=channel_state,
        )
        await adapter.receipt(receipt)
        assert len(sent_payloads) == 1
        assert sent_payloads[0]["failure"]["code"] == "site_reset_failed"
        assert sent_payloads[0]["failure"]["domain"] == "environment"
        assert sent_payloads[0]["failure"]["details"] == {
            "tables": ["taskly_todo_items"],
            "site": "app.taskly.test",
            "version": "1.0",
        }

        # Non-detail failure receipts stay untouched (no `details` key emitted).
        plain_receipt = hs.ResultReceipt(
            scenario_key="s2",
            scenario_id="id-2",
            scenario_attempt=1,
            world_index=0,
            status="errored",
            sub_goals=(),
            evaluations=(),
            call=None,
            failure=hs.ReceiptFailure(
                domain="environment",
                stage="running",
                code="world_unavailable",
                message="down",
            ),
        )
        await adapter.receipt(plain_receipt)
        assert len(sent_payloads) == 2
        assert "details" not in sent_payloads[1]["failure"]
        await pool.close()

    asyncio.run(scenario())


def test_non_site_job_still_runs_when_start_differs() -> None:
    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()

        ran = 0

        class Runner:
            async def before_setup(
                self, runtime: EnvironmentRuntime, *, reset_ms: int | None = None
            ) -> dict[str, Any]:
                assert isinstance(reset_ms, int) and reset_ms >= 0
                return {"state": "differs", "tables": ["orders"], "against": "sealed_seed"}

            async def run(self, scenario: FakeScenario, runtime: EnvironmentRuntime) -> hs.CallOutcome:
                nonlocal ran
                ran += 1
                return _call_outcome(turns=1)

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=Runner(),
            outbound=outbound,
            job_seed=1,
        )
        result = await scheduler.run(
            [
                FakeScenario(
                    "s1",
                    "id-1",
                    sub_goals=[FakeSubGoal("g", lambda w, c: None)],
                    requires_tool_evidence=False,
                )
            ]
        )
        assert ran == 1
        assert result.receipts[0].status == "passed"
        await pool.close()

    asyncio.run(scenario())


def test_b1c_policy_bypassed_when_zero_relay_calls_in_policy_mode() -> None:
    counts = {"call-bypass": 0, "call-ok": 0}

    class Provisioner(FakeProvisioner):
        def policy_calls(self, episode: str) -> int:
            return counts.get(episode, 0)

    class Runner(FakeCallRunner):
        async def run(self, scenario: FakeScenario, runtime: EnvironmentRuntime) -> hs.CallOutcome:
            if scenario.call_execution_id == "call-ok":
                counts["call-ok"] += 2
            return await super().run(scenario, runtime)

    async def scenario() -> hs.RunResult:
        outbound = FakeOutbound()
        pool, _ = _pool(1, provisioner=Provisioner(1), outbound=outbound)
        await pool.start()
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=Runner(
                {
                    "s-bypass": _call_outcome(turns=1),
                    "s-ok": _call_outcome(turns=1),
                }
            ),
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [
            FakeScenario(
                "s-bypass",
                "id-bypass",
                sub_goals=[FakeSubGoal("g", lambda w, c: None)],
                call_execution_id="call-bypass",
                requires_tool_evidence=False,
            ),
            FakeScenario(
                "s-ok",
                "id-ok",
                sub_goals=[FakeSubGoal("g", lambda w, c: None)],
                call_execution_id="call-ok",
                requires_tool_evidence=False,
            ),
        ]
        result = await asyncio.wait_for(scheduler.run(scenarios), timeout=5.0)
        await pool.close()
        return result

    result = asyncio.run(scenario())
    by_key = {receipt.scenario_key: receipt for receipt in result.receipts}
    bypassed = by_key["s-bypass"]
    assert bypassed.status == "errored"
    assert bypassed.failure is not None
    assert bypassed.failure.code == "policy_bypassed"
    assert "OPENAI_BASE_URL" in bypassed.failure.message
    assert bypassed.call is not None
    assert bypassed.call.policy_calls == 0

    ok = by_key["s-ok"]
    assert ok.status == "passed"
    assert ok.failure is None
    assert ok.call is not None
    assert ok.call.policy_calls == 2


def test_b3_rl_attempt_writes_attempt_id_and_keeps_scenario_attempt_bounded(
    tmp_path: Path,
) -> None:
    seen_call_files: list[str] = []

    class PolicyProvisioner(FakeProvisioner):
        def policy_calls(self, episode: str, attempt: int | str | None = None) -> int:
            del episode, attempt
            return 1

        def policy_attempted_calls(
            self, episode: str, attempt: int | str | None = None
        ) -> int:
            del episode, attempt
            return 1

    class Runner(FakeCallRunner):
        async def run(self, scenario: FakeScenario, runtime: EnvironmentRuntime) -> hs.CallOutcome:
            call_file = tmp_path / "worlds" / f"w{runtime.world_index}" / "simulation_call_execution_id"
            seen_call_files.append(call_file.read_text(encoding="utf-8"))
            return await super().run(scenario, runtime)

    async def scenario(rl_attempt: int | None, *, policy_mode: bool = True) -> hs.RunResult:
        (tmp_path / "worlds" / "w0").mkdir(parents=True, exist_ok=True)
        outbound = FakeOutbound()
        provisioner = PolicyProvisioner(1) if policy_mode else FakeProvisioner(1)
        pool = hs.WorldPool(
            provisioner,
            bundle=object(),
            source=tmp_path / "source",
            bundle_dir=tmp_path / "bundle",
            work_directory=tmp_path,
            instances=1,
            outbound=outbound,
        )
        await pool.start()
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=Runner({"s1": _call_outcome(turns=1)}),
            outbound=outbound,
            job_seed=1,
            rl_attempt=rl_attempt,
        )
        result = await asyncio.wait_for(
            scheduler.run(
                [
                    FakeScenario(
                        "s1",
                        "id-1",
                        sub_goals=[FakeSubGoal("g", lambda w, c: None)],
                        call_execution_id="ep-replay-1",
                        requires_tool_evidence=False,
                    )
                ]
            ),
            timeout=5.0,
        )
        await pool.close()
        return result

    res_explicit = asyncio.run(scenario(2, policy_mode=True))
    assert seen_call_files[-1] == "ep-replay-1\n2.1"
    assert res_explicit.receipts[0].scenario_attempt == 1
    assert res_explicit.receipts[0].call is not None
    assert res_explicit.receipts[0].call.attempt_id == "2.1"

    res_default_policy = asyncio.run(scenario(None, policy_mode=True))
    assert seen_call_files[-1] == "ep-replay-1\n1"
    assert res_default_policy.receipts[0].scenario_attempt == 1
    assert res_default_policy.receipts[0].call is not None
    assert res_default_policy.receipts[0].call.attempt_id is None

    res_non_policy = asyncio.run(scenario(None, policy_mode=False))
    assert seen_call_files[-1] == "ep-replay-1\n1"
    assert res_non_policy.receipts[0].scenario_attempt == 1
    assert res_non_policy.receipts[0].call is not None
    assert res_non_policy.receipts[0].call.attempt_id is None


def test_b5_n7_trainer_policy_unreachable_and_zero_turns_not_bypassed() -> None:
    calls_2xx = {"call-unreachable": 0, "call-partial": 0, "call-zero-turns": 0}
    attempted = {"call-unreachable": 0, "call-partial": 0, "call-zero-turns": 0}

    class Provisioner(FakeProvisioner):
        def policy_calls(self, episode: str, attempt: int | str | None = None) -> int:
            del attempt
            return calls_2xx.get(episode, 0)

        def policy_attempted_calls(
            self, episode: str, attempt: int | str | None = None
        ) -> int:
            del attempt
            return attempted.get(episode, 0)

    class Runner(FakeCallRunner):
        async def run(self, scenario: FakeScenario, runtime: EnvironmentRuntime) -> hs.CallOutcome:
            if scenario.call_execution_id == "call-unreachable":
                attempted["call-unreachable"] += 2
            elif scenario.call_execution_id == "call-partial":
                attempted["call-partial"] += 2
                calls_2xx["call-partial"] += 1
            return await super().run(scenario, runtime)

    async def scenario() -> hs.RunResult:
        outbound = FakeOutbound()
        pool, _ = _pool(1, provisioner=Provisioner(1), outbound=outbound)
        await pool.start()
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=Runner(
                {
                    "s-unreachable": _call_outcome(turns=1),
                    "s-partial": _call_outcome(turns=1),
                    "s-zero-turns": _call_outcome(turns=0),
                }
            ),
            outbound=outbound,
            job_seed=1,
            rl_attempt=3,
        )
        scenarios = [
            FakeScenario(
                "s-unreachable",
                "id-unreach",
                sub_goals=[FakeSubGoal("g", lambda w, c: None)],
                call_execution_id="call-unreachable",
                requires_tool_evidence=False,
            ),
            FakeScenario(
                "s-partial",
                "id-partial",
                sub_goals=[FakeSubGoal("g", lambda w, c: None)],
                call_execution_id="call-partial",
                requires_tool_evidence=False,
            ),
            FakeScenario(
                "s-zero-turns",
                "id-zero",
                sub_goals=[FakeSubGoal("g", lambda w, c: None)],
                call_execution_id="call-zero-turns",
                requires_tool_evidence=False,
            ),
        ]
        result = await asyncio.wait_for(scheduler.run(scenarios), timeout=5.0)
        await pool.close()
        return result

    result = asyncio.run(scenario())
    by_key = {receipt.scenario_key: receipt for receipt in result.receipts}

    unreach = by_key["s-unreachable"]
    assert unreach.status == "errored"
    assert unreach.failure is not None
    assert unreach.failure.code == "trainer_policy_unreachable"
    assert unreach.failure.domain == hs.FailureDomain.TRAINER.value
    assert not hs._is_retryable("trainer_policy_unreachable")
    assert unreach.call is not None
    assert unreach.call.policy_calls == 0
    assert unreach.call.policy_attempted_calls == 2
    assert unreach.call.attempt_id == "3.1"

    partial = by_key["s-partial"]
    assert partial.status == "passed"
    assert partial.failure is None
    assert partial.call is not None
    assert partial.call.policy_calls == 1
    assert partial.call.policy_attempted_calls == 2

    zero = by_key["s-zero-turns"]
    assert zero.status == "passed"
    assert zero.failure is None
    assert zero.call is not None
    assert zero.call.policy_calls == 0
    assert zero.call.policy_attempted_calls == 0


# --- off-slot judging & world slot overlap -------------------------------------------------


class _SnapshotMutableWorld(InMemoryWorld):
    """Test world whose live rows are mutated across scenarios, exposing an explicit immutable snapshot."""

    def __init__(
        self,
        world_index: int,
        rng: random.Random,
        shared_rows: dict[str, list[dict[str, Any]]],
        *,
        cleanup_log: list[str] | None = None,
        read_only: bool = False,
    ) -> None:
        super().__init__(world_index, rng, read_only=read_only)
        self.rows = shared_rows
        self._cleanup_log = cleanup_log

    def read_only(self) -> "_SnapshotMutableWorld":
        return _SnapshotMutableWorld(
            self.world_index,
            self.rng,
            self.rows,
            cleanup_log=self._cleanup_log,
            read_only=True,
        )

    def snapshot_for_judge(self) -> JudgeWorldSnapshot:
        frozen_rows = {
            table: [dict(row) for row in rows] for table, rows in self.rows.items()
        }
        snap = InMemoryWorld(self.world_index, self.rng, read_only=True)
        snap.rows = frozen_rows
        tag = f"w{self.world_index}:{len(frozen_rows)}"

        def _cleanup() -> None:
            if self._cleanup_log is not None:
                self._cleanup_log.append(tag)

        return JudgeWorldSnapshot(world=snap, cleanup=_cleanup)


@pytest.mark.parametrize(
    ("judge_concurrency", "max_elapsed"),
    [
        # Default concurrency=1: 4 x 0.2s calls overlap serialized 0.3s judges (~1.4s vs 2.0s sequential).
        (None, 1.8),
        # Opt-in concurrency=4: 4 x 0.2s calls + single 0.3s tail (~1.1s vs 2.0s sequential).
        (4, 1.55),
    ],
    ids=["default-concurrency-1", "opt-in-concurrency-4"],
)
def test_world_slot_released_before_joint_judging_overlaps_next_call(
    judge_concurrency: int | None, max_elapsed: float
) -> None:
    """With parallelism=1, 4 scenarios x (0.2s call + 0.3s judge) overlap judging with the next call."""
    call_starts: dict[str, float] = {}
    judge_ends: dict[str, float] = {}
    cleanup_log: list[str] = []
    shared_by_world: dict[int, dict[str, list[dict[str, Any]]]] = {0: {}}

    class Factory:
        async def create(
            self, runtime: EnvironmentRuntime, *, rng: random.Random
        ) -> _SnapshotMutableWorld:
            return _SnapshotMutableWorld(
                runtime.world_index,
                rng,
                shared_by_world[runtime.world_index],
                cleanup_log=cleanup_log,
            )

    async def _joint(goals, world, calls, *, messages=()):
        key = next(
            (m["content"] for m in messages if m.get("role") == "user"),
            goals[0].name,
        )
        await asyncio.sleep(0.3)
        judge_ends[key] = time.monotonic()
        return {goal.name: (True, f"{goal.name} held") for goal in goals}

    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, provisioner = _pool(1, outbound=outbound)
        await pool.start()

        class TimedRunner:
            async def run(self, sc, runtime):
                call_starts[sc.scenario_key] = time.monotonic()
                await asyncio.sleep(0.2)
                return replace(
                    _call_outcome(turns=3, calls=()),
                    messages=({"role": "user", "content": sc.scenario_key},),
                    transcript_artifact=f"tx-{sc.scenario_key}",
                )

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=Factory(),
            call_runner=TimedRunner(),
            outbound=outbound,
            job_seed=1,
            joint_judge=_joint,
            judge_max_concurrency=judge_concurrency,
        )
        scenarios = [
            FakeScenario(
                f"s{i}",
                f"id-{i}",
                sub_goals=[
                    FakeSubGoal(f"g{i}", lambda w, c: None, judged="check tone")
                ],
                requires_tool_evidence=False,
            )
            for i in range(4)
        ]
        started = time.monotonic()
        result = await scheduler.run(scenarios)
        elapsed = time.monotonic() - started
        await pool.close()

        assert provisioner.overlaps == []
        assert [r.scenario_key for r in result.receipts] == ["s0", "s1", "s2", "s3"]
        assert [r.status for r in result.receipts] == ["passed"] * 4
        assert [r.call.transcript_artifact for r in result.receipts] == [
            "tx-s0",
            "tx-s1",
            "tx-s2",
            "tx-s3",
        ]
        assert [r.sub_goals[0].held for r in result.receipts] == [True] * 4
        assert [r.sub_goals[0].reason for r in result.receipts] == [
            "g0 held",
            "g1 held",
            "g2 held",
            "g3 held",
        ]
        assert len(outbound.receipts) == 4
        assert len(cleanup_log) == 4
        # Sequential sum is 4 * (0.2 + 0.3) = 2.0s.
        assert elapsed < max_elapsed, f"judging did not overlap next call ({elapsed:.3f}s)"
        # Deterministic ordering proof: each next call started before the previous judge ended
        # (WorldPool.lease() does not guarantee FIFO wakeup among queued waiters, so sort by start time).
        order = sorted(call_starts, key=call_starts.__getitem__)
        for prev_key, next_key in zip(order, order[1:]):
            assert call_starts[next_key] < judge_ends[prev_key]

    asyncio.run(scenario())


def test_off_slot_judge_reads_isolated_snapshot_despite_next_scenario_mutation() -> None:
    """Releasing the world slot before judging isolates the judge from the next scenario's reset/writes."""
    s1_mutated = asyncio.Event()
    observed: dict[str, dict[str, Any]] = {}
    cleanup_log: list[str] = []
    shared_by_world: dict[int, dict[str, list[dict[str, Any]]]] = {0: {}}

    class SharedWorldFactory:
        async def create(
            self, runtime: EnvironmentRuntime, *, rng: random.Random
        ) -> _SnapshotMutableWorld:
            return _SnapshotMutableWorld(
                runtime.world_index,
                rng,
                shared_by_world[runtime.world_index],
                cleanup_log=cleanup_log,
            )

    async def _joint(goals, world, calls, *, messages=()):
        key = messages[0]["content"]
        if key == "s0":
            # Wait until s1 has leased world 0, cleared s0's rows, and written its own row.
            await asyncio.wait_for(s1_mutated.wait(), timeout=2.0)
        observed[key] = world.state("orders")
        return {goal.name: (True, "verified") for goal in goals}

    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()

        class MutatingRunner:
            async def run(self, sc, runtime):
                rows = shared_by_world[runtime.world_index]
                rows.clear()
                if sc.scenario_key == "s0":
                    rows["orders"] = [{"id": 1, "customer": "Alice", "refunded": True}]
                else:
                    rows["orders"] = [{"id": 2, "customer": "Bob", "refunded": False}]
                    s1_mutated.set()
                return replace(
                    _call_outcome(turns=2, calls=()),
                    messages=({"role": "user", "content": sc.scenario_key},),
                )

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=SharedWorldFactory(),
            call_runner=MutatingRunner(),
            outbound=outbound,
            job_seed=1,
            joint_judge=_joint,
        )
        scenarios = [
            FakeScenario(
                key,
                f"id-{key}",
                sub_goals=[FakeSubGoal("g", lambda w, c: None, judged="check order")],
                requires_tool_evidence=False,
            )
            for key in ("s0", "s1")
        ]
        result = await scheduler.run(scenarios)
        await pool.close()

        assert [r.status for r in result.receipts] == ["passed", "passed"]
        assert observed["s0"] == {
            "orders": [{"id": 1, "customer": "Alice", "refunded": True}]
        }
        assert observed["s1"] == {
            "orders": [{"id": 2, "customer": "Bob", "refunded": False}]
        }
        assert len(cleanup_log) == 2

    asyncio.run(scenario())


def test_judge_max_concurrency_defaults_to_one_and_honors_env_override(monkeypatch) -> None:
    """Default judge concurrency stays 1; positive ALK_JUDGE_MAX_CONCURRENCY caps parallel off-slot judges."""
    outbound = FakeOutbound()
    pool, _ = _pool(2, outbound=outbound)

    with pytest.raises(ValueError, match="judge_max_concurrency"):
        hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=FakeCallRunner({}),
            outbound=outbound,
            job_seed=1,
            judge_max_concurrency=0,
        )
    with pytest.raises(ValueError, match="judge_max_concurrency"):
        hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=FakeCallRunner({}),
            outbound=outbound,
            job_seed=1,
            judge_max_concurrency=True,  # type: ignore[arg-type]
        )

    async def check_defaults_and_cap() -> None:
        await pool.start()
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=FakeCallRunner({}),
            outbound=outbound,
            job_seed=1,
        )
        monkeypatch.delenv(hs.JUDGE_MAX_CONCURRENCY_ENV, raising=False)
        assert scheduler._resolve_judge_max_concurrency() == 2
        monkeypatch.setenv(hs.JUDGE_MAX_CONCURRENCY_ENV, "not-a-number")
        assert scheduler._resolve_judge_max_concurrency() == 2
        monkeypatch.setenv(hs.JUDGE_MAX_CONCURRENCY_ENV, "0")
        assert scheduler._resolve_judge_max_concurrency() == 2
        monkeypatch.setenv(hs.JUDGE_MAX_CONCURRENCY_ENV, "1")
        assert scheduler._resolve_judge_max_concurrency() == 1
        monkeypatch.setenv(hs.JUDGE_MAX_CONCURRENCY_ENV, "2")
        assert scheduler._resolve_judge_max_concurrency() == 2
        await pool.close()

        # Verify env=2 actually caps 5 concurrent off-slot ObservationWorld judges at max_active == 2.
        active = 0
        max_active = 0

        async def _joint(goals, world, calls, *, messages=()):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            await asyncio.sleep(0.08)
            active -= 1
            return {goal.name: (True, "ok") for goal in goals}

        class ObsFactory:
            async def create(
                self, runtime: EnvironmentRuntime, *, rng: random.Random
            ) -> ObservationWorld:
                return ObservationWorld(runtime.world_index, rng, endpoints={"crm": "http://127.0.0.1:9"})

        class FastRunner:
            async def run(self, sc, runtime):
                await asyncio.sleep(0.005)
                return _call_outcome(turns=2, calls=())

        out2 = FakeOutbound()
        pool2, _ = _pool(1, outbound=out2)
        await pool2.start()
        sched2 = hs.HostedScheduler(
            pool=pool2,
            world_factory=ObsFactory(),
            call_runner=FastRunner(),
            outbound=out2,
            job_seed=1,
            joint_judge=_joint,
        )
        scenarios = [
            FakeScenario(
                f"s{i}",
                f"id-{i}",
                sub_goals=[FakeSubGoal("g", lambda w, c: None, judged="judge")],
                requires_tool_evidence=False,
            )
            for i in range(5)
        ]
        result = await sched2.run(scenarios)
        await pool2.close()
        assert [r.status for r in result.receipts] == ["passed"] * 5
        assert max_active == 2

    asyncio.run(check_defaults_and_cap())


def test_off_slot_judging_preserves_off_script_undecided_and_both_reconciliation(
    monkeypatch,
) -> None:
    """Error and verdict paths stay identical when judging runs off-slot."""
    from fi.alk.harness.joint_judge import OFF_SCRIPT

    async def _joint(goals, world, calls, *, messages=()):
        key = messages[0]["content"]
        if key == "s-off-script":
            return {
                goals[0].name: (True, "agent handled it"),
                OFF_SCRIPT: (False, "caller contradicted scenario fact"),
            }
        if key == "s-undecided":
            raise RuntimeError("joint judge down")
        return {goals[0].name: (True, "agent confirmed refund")}

    async def _alone(goal, world, calls, *, messages=()):
        return None, "Inconclusive: transcript unclear"

    monkeypatch.setattr(hs, "_judge", _alone)

    class ObsFactory:
        async def create(
            self, runtime: EnvironmentRuntime, *, rng: random.Random
        ) -> ObservationWorld:
            return ObservationWorld(runtime.world_index, rng, endpoints={})

    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()

        class Runner:
            async def run(self, sc, runtime):
                return replace(
                    _call_outcome(turns=3, calls=()),
                    messages=({"role": "user", "content": sc.scenario_key},),
                )

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=ObsFactory(),
            call_runner=Runner(),
            outbound=outbound,
            job_seed=1,
            joint_judge=_joint,
        )
        scenarios = [
            FakeScenario(
                "s-off-script",
                "id-1",
                sub_goals=[FakeSubGoal("g1", lambda w, c: None, judged="judge")],
                requires_tool_evidence=False,
            ),
            FakeScenario(
                "s-undecided",
                "id-2",
                sub_goals=[FakeSubGoal("g2", lambda w, c: None, judged="judge")],
                requires_tool_evidence=False,
            ),
            FakeScenario(
                "s-both-fail",
                "id-3",
                sub_goals=[
                    FakeSubGoal(
                        "g3", lambda w, c: "no refund row", judged="judge", both=True
                    )
                ],
                requires_tool_evidence=False,
            ),
        ]
        result = await scheduler.run(scenarios)
        await pool.close()

        by_key = {r.scenario_key: r for r in result.receipts}
        assert by_key["s-off-script"].status == "errored"
        assert by_key["s-off-script"].failure.code == "caller_off_script"
        # Judged after the world was released, and still run once more on a fresh world.
        assert by_key["s-off-script"].scenario_attempt == 2
        assert by_key["s-off-script"].sub_goals[0].held is True

        assert by_key["s-undecided"].status == "errored"
        assert by_key["s-undecided"].failure.code == "judge_undecided"
        assert by_key["s-undecided"].sub_goals[0].held is None

        assert by_key["s-both-fail"].status == "failed"
        assert by_key["s-both-fail"].sub_goals[0].held is False
        assert (
            by_key["s-both-fail"].sub_goals[0].reason
            == "no refund row agent confirmed refund"
        )

    asyncio.run(scenario())


def test_off_slot_judge_finishes_on_user_stop_and_runs_cleanup_on_external_cancel() -> None:
    """User stop lets already-finished calls complete off-slot judging; external cancel runs cleanup cleanly."""
    stop_flag = [False]
    cleanup_calls: list[str] = []

    class ObsFactory:
        async def create(
            self, runtime: EnvironmentRuntime, *, rng: random.Random
        ) -> ObservationWorld:
            return ObservationWorld(runtime.world_index, rng, endpoints={})

    async def _joint(goals, world, calls, *, messages=()):
        await asyncio.sleep(0.15)
        return {goal.name: (True, "done") for goal in goals}

    async def user_stop_scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()

        class Runner:
            async def run(self, sc, runtime):
                if sc.scenario_key == "s0":
                    return _call_outcome(turns=2, calls=())
                stop_flag[0] = True
                await asyncio.sleep(30)
                return _call_outcome(turns=2, calls=())

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=ObsFactory(),
            call_runner=Runner(),
            outbound=outbound,
            job_seed=1,
            cancel_requested=lambda: stop_flag[0],
            joint_judge=_joint,
        )
        scenarios = [
            FakeScenario(
                f"s{i}",
                f"id-{i}",
                sub_goals=[FakeSubGoal("g", lambda w, c: None, judged="judge")],
                requires_tool_evidence=False,
            )
            for i in range(4)
        ]
        result = await scheduler.run(scenarios)
        await pool.close()

        by_key = {r.scenario_key: r for r in result.receipts}
        assert by_key["s0"].status == "passed"
        assert by_key["s1"].status == "errored"
        assert by_key["s1"].failure.code == hs.USER_CANCELED
        assert by_key["s2"].status == "skipped"
        assert any(r.scenario_key == "s0" and r.status == "passed" for r in outbound.receipts)

    asyncio.run(user_stop_scenario())

    # Subcase B: external CancelledError cancels off-slot judge and still executes shielded cleanup.
    judge_entered = asyncio.Event()
    judge_cancelled = False

    class CleanupFactory:
        async def create(
            self, runtime: EnvironmentRuntime, *, rng: random.Random
        ) -> _SnapshotMutableWorld:
            return _SnapshotMutableWorld(
                runtime.world_index, rng, {}, cleanup_log=cleanup_calls
            )

    async def _blocking_joint(goals, world, calls, *, messages=()):
        nonlocal judge_cancelled
        judge_entered.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            judge_cancelled = True
            raise
        return {goal.name: (True, "unreachable") for goal in goals}

    async def external_cancel_scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()

        class FastRunner:
            async def run(self, sc, runtime):
                return _call_outcome(turns=2, calls=())

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=CleanupFactory(),
            call_runner=FastRunner(),
            outbound=outbound,
            job_seed=1,
            joint_judge=_blocking_joint,
        )
        scenarios = [
            FakeScenario(
                "s0",
                "id-0",
                sub_goals=[FakeSubGoal("g", lambda w, c: None, judged="judge")],
                requires_tool_evidence=False,
            )
        ]
        run_task = asyncio.create_task(scheduler.run(scenarios))
        await asyncio.wait_for(judge_entered.wait(), timeout=2.0)
        run_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run_task
        assert judge_cancelled is True
        assert len(cleanup_calls) == 1
        await pool.close()

    asyncio.run(external_cancel_scenario())


def test_non_snapshottable_world_holds_slot_while_observation_world_releases_without_close() -> None:
    """Plain worlds without a snapshot hold the slot; ObservationWorld releases early and never calls close()."""
    order: list[str] = []

    async def _plain_joint(goals, world, calls, *, messages=()):
        key = messages[0]["content"]
        order.append(f"judge_start:{key}")
        await asyncio.sleep(0.05)
        order.append(f"judge_end:{key}")
        return {goal.name: (True, "ok") for goal in goals}

    async def run_plain() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()

        class Runner:
            async def run(self, sc, runtime):
                order.append(f"call:{sc.scenario_key}")
                return replace(
                    _call_outcome(turns=2, calls=()),
                    messages=({"role": "user", "content": sc.scenario_key},),
                )

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=Runner(),
            outbound=outbound,
            job_seed=1,
            joint_judge=_plain_joint,
        )
        scenarios = [
            FakeScenario(
                key,
                f"id-{key}",
                sub_goals=[FakeSubGoal("g", lambda w, c: None, judged="judge")],
                requires_tool_evidence=False,
            )
            for key in ("s0", "s1")
        ]
        result = await scheduler.run(scenarios)
        await pool.close()
        assert [r.status for r in result.receipts] == ["passed", "passed"]
        assert order == [
            "call:s0",
            "judge_start:s0",
            "judge_end:s0",
            "call:s1",
            "judge_start:s1",
            "judge_end:s1",
        ]

    asyncio.run(run_plain())

    # ObservationWorld with a close() spy proves cleanup is explicit and never invokes world.close().
    s1_started = asyncio.Event()
    saw_obs: list[tuple[bool, tuple[str, ...]]] = []
    close_called: list[bool] = []

    class ObsWithClose(ObservationWorld):
        def read_only(self) -> "ObsWithClose":
            ro = ObsWithClose(
                self.world_index, self.rng, self._endpoints, read_only=True
            )
            return ro

        def close(self) -> None:
            close_called.append(True)

    class ObsFactory:
        async def create(
            self, runtime: EnvironmentRuntime, *, rng: random.Random
        ) -> ObsWithClose:
            return ObsWithClose(
                runtime.world_index, rng, endpoints={"crm": "http://127.0.0.1:9999"}
            )

    async def _obs_joint(goals, world, calls, *, messages=()):
        key = messages[0]["content"]
        saw_obs.append(
            (isinstance(world, ObservationWorld), getattr(world, "capabilities", ()))
        )
        if key == "s0":
            await asyncio.wait_for(s1_started.wait(), timeout=2.0)
        return {goal.name: (True, "ok") for goal in goals}

    async def run_obs() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()

        class Runner:
            async def run(self, sc, runtime):
                if sc.scenario_key == "s1":
                    s1_started.set()
                return replace(
                    _call_outcome(turns=2, calls=()),
                    messages=({"role": "user", "content": sc.scenario_key},),
                )

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=ObsFactory(),
            call_runner=Runner(),
            outbound=outbound,
            job_seed=1,
            joint_judge=_obs_joint,
        )
        scenarios = [
            FakeScenario(
                key,
                f"id-{key}",
                sub_goals=[FakeSubGoal("g", lambda w, c: None, judged="judge")],
                requires_tool_evidence=False,
            )
            for key in ("s0", "s1")
        ]
        result = await scheduler.run(scenarios)
        await pool.close()
        assert [r.status for r in result.receipts] == ["passed", "passed"]
        assert saw_obs == [(True, ("crm",)), (True, ("crm",))]
        assert close_called == []

    asyncio.run(run_obs())


def test_off_slot_judge_crash_does_not_demote_reused_world_slot_and_runs_cleanup(
    monkeypatch,
) -> None:
    """An unexpected exception during off-slot settlement emits driver_crashed, runs cleanup, and spares the reused world."""
    s1_started = asyncio.Event()
    cleanup_log: list[str] = []
    real_decide = hs.decide_terminal

    def _boom_on_s0(results, **kwargs):
        if results and results[0].name == "crash_me":
            raise RuntimeError("unexpected decision crash")
        return real_decide(results, **kwargs)

    monkeypatch.setattr(hs, "decide_terminal", _boom_on_s0)

    class Factory:
        async def create(
            self, runtime: EnvironmentRuntime, *, rng: random.Random
        ) -> _SnapshotMutableWorld:
            return _SnapshotMutableWorld(
                runtime.world_index, rng, {}, cleanup_log=cleanup_log
            )

    async def _joint(goals, world, calls, *, messages=()):
        if goals[0].name == "crash_me":
            await asyncio.wait_for(s1_started.wait(), timeout=2.0)
        return {goal.name: (True, "ok") for goal in goals}

    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()

        class Runner:
            async def run(self, sc, runtime):
                if sc.scenario_key == "s1":
                    s1_started.set()
                return replace(
                    _call_outcome(turns=2, calls=()),
                    transcript_artifact=f"tx-{sc.scenario_key}",
                )

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=Factory(),
            call_runner=Runner(),
            outbound=outbound,
            job_seed=1,
            joint_judge=_joint,
        )
        scenarios = [
            FakeScenario(
                "s0",
                "id-0",
                sub_goals=[FakeSubGoal("crash_me", lambda w, c: None, judged="judge")],
                requires_tool_evidence=False,
            ),
            FakeScenario(
                "s1",
                "id-1",
                sub_goals=[FakeSubGoal("healthy", lambda w, c: None, judged="judge")],
                requires_tool_evidence=False,
            ),
        ]
        result = await scheduler.run(scenarios)
        await pool.close()

        by_key = {r.scenario_key: r for r in result.receipts}
        assert by_key["s0"].status == "errored"
        assert by_key["s0"].failure.code == "driver_crashed"
        assert by_key["s0"].world_index == 0
        assert by_key["s0"].call.transcript_artifact == "tx-s0"
        assert by_key["s1"].status == "passed"
        assert [e for e, _ in outbound.events if e == "world_unhealthy"] == []
        assert len(cleanup_log) == 2

    asyncio.run(scenario())


def test_off_slot_judge_preserves_policy_calls_captured_before_release() -> None:
    """Path-B RL policy relay counts are captured before world release and attached to off-slot receipts."""
    counts = {"ep-1": 0}
    s1_ran = asyncio.Event()

    class ObsFactory:
        async def create(
            self, runtime: EnvironmentRuntime, *, rng: random.Random
        ) -> ObservationWorld:
            return ObservationWorld(runtime.world_index, rng, endpoints={})

    async def _joint(goals, world, calls, *, messages=()):
        if messages[0]["content"] == "s0":
            await asyncio.wait_for(s1_ran.wait(), timeout=2.0)
        return {goal.name: (True, "ok") for goal in goals}

    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, provisioner = _pool(1, outbound=outbound)
        provisioner.policy_calls = lambda episode: counts.get(episode, 0)
        provisioner.policy_attempted_calls = lambda episode: counts.get(episode, 0)
        await pool.start()

        class Runner:
            async def run(self, sc, runtime):
                if sc.scenario_key == "s0":
                    counts["ep-1"] += 3
                else:
                    counts["ep-1"] = 0
                    s1_ran.set()
                return replace(
                    _call_outcome(turns=2, calls=()),
                    messages=({"role": "user", "content": sc.scenario_key},),
                )

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=ObsFactory(),
            call_runner=Runner(),
            outbound=outbound,
            job_seed=1,
            joint_judge=_joint,
        )
        scenarios = [
            FakeScenario(
                "s0",
                "id-0",
                sub_goals=[FakeSubGoal("g0", lambda w, c: None, judged="judge")],
                requires_tool_evidence=False,
                call_execution_id="ep-1",
            ),
            FakeScenario(
                "s1",
                "id-1",
                sub_goals=[FakeSubGoal("g1", lambda w, c: None, judged="judge")],
                requires_tool_evidence=False,
                call_execution_id="ep-2",
            ),
        ]
        result = await scheduler.run(scenarios)
        await pool.close()

        by_key = {r.scenario_key: r for r in result.receipts}
        assert by_key["s0"].status == "passed"
        assert by_key["s0"].call.policy_calls == 3
        assert by_key["s0"].call.policy_attempted_calls == 3

    asyncio.run(scenario())


def test_capture_judge_world_snapshot_only_clones_postgres_when_allowed() -> None:
    """Postgres scratch clone runs only when allow_postgres_clone=True (job-shared template_database)."""
    from fi.alk.harness.world.handle import HostedWorld
    from fi.alk.harness.world.stores.postgres import AttachedPostgresStore

    clone_calls: list[bool] = []

    class _SpyStore(AttachedPostgresStore):
        def clone_readonly_snapshot(self, *, name_prefix: str = "alk_judge_"):
            clone_calls.append(True)
            return self, lambda: None

    store = _SpyStore("postgresql://u:p@localhost:5432/w0")
    hw = HostedWorld(store, 0, random.Random(1), {"orders": 1}, _validate_baseline=False)

    # Per-world datadir_copy (allow_postgres_clone=False) must NOT clone Postgres.
    assert capture_judge_world_snapshot(hw, hw.read_only(), allow_postgres_clone=False) is None
    assert clone_calls == []

    # Job-shared template_database (allow_postgres_clone=True) clones and returns explicit cleanup.
    snap = capture_judge_world_snapshot(hw, hw.read_only(), allow_postgres_clone=True)
    assert snap is not None and snap.cleanup is not None
    assert clone_calls == [True]


def test_sequential_runs_on_same_scheduler_do_not_leak_loop_bound_semaphore() -> None:
    """Each run() creates its own local semaphore, so separate asyncio.run() calls never collide."""
    outbound = FakeOutbound()

    class ObsFactory:
        async def create(
            self, runtime: EnvironmentRuntime, *, rng: random.Random
        ) -> ObservationWorld:
            return ObservationWorld(runtime.world_index, rng, endpoints={})

    class Runner:
        async def run(self, sc, runtime):
            return _call_outcome(turns=2, calls=())

    async def _joint(goals, world, calls, *, messages=()):
        return {goal.name: (True, "ok") for goal in goals}

    pool, _ = _pool(1, outbound=outbound)
    scheduler = hs.HostedScheduler(
        pool=pool,
        world_factory=ObsFactory(),
        call_runner=Runner(),
        outbound=outbound,
        job_seed=1,
        joint_judge=_joint,
    )
    sc = [
        FakeScenario(
            "s0",
            "id-0",
            sub_goals=[FakeSubGoal("g", lambda w, c: None, judged="judge")],
            requires_tool_evidence=False,
        )
    ]

    async def _one_run() -> str:
        await pool.start()
        res = await scheduler.run(sc)
        await pool.close()
        return res.receipts[0].status

    # First run on event loop #1, second run on a fresh event loop #2 with fresh pool.
    assert asyncio.run(_one_run()) == "passed"
    pool2, _ = _pool(1, outbound=FakeOutbound())
    scheduler._pool = pool2

    async def _second_run() -> str:
        await pool2.start()
        res = await scheduler.run(sc)
        await pool2.close()
        return res.receipts[0].status

    assert asyncio.run(_second_run()) == "passed"



def test_hosted_scheduler_bounds_live_judge_snapshots_to_judge_max_concurrency() -> None:
    """Live scratch clones never exceed judge_max_concurrency while world slots still overlap judging."""
    import threading

    async def _run_case(
        *, worlds: int, scenarios_n: int, judge_max_concurrency: int, call_s: float, judge_s: float
    ) -> tuple[int, int, dict[str, float], dict[str, float], list[str], list[str]]:
        live_lock = threading.Lock()
        live_clones = 0
        max_live_clones = 0
        call_starts: dict[str, float] = {}
        judge_order: list[str] = []
        judge_ends: dict[str, float] = {}

        class _CloneWorld:
            def __init__(self, world_index: int) -> None:
                self.world_index = world_index

            def read_only(self) -> "_CloneWorld":
                return self

            def snapshot_for_judge(self) -> tuple["_CloneWorld", Any]:
                nonlocal live_clones, max_live_clones
                with live_lock:
                    live_clones += 1
                    if live_clones > max_live_clones:
                        max_live_clones = live_clones

                dropped = False

                def _cleanup() -> None:
                    nonlocal live_clones, dropped
                    with live_lock:
                        if dropped:
                            return
                        dropped = True
                        live_clones -= 1

                return _CloneWorld(self.world_index), _cleanup

        class _Factory:
            async def create(
                self, runtime: EnvironmentRuntime, *, rng: random.Random
            ) -> _CloneWorld:
                return _CloneWorld(runtime.world_index)

        class _Runner:
            async def run(self, sc, runtime):
                call_starts[sc.scenario_key] = time.monotonic()
                await asyncio.sleep(call_s)
                return _call_outcome(turns=2, calls=())

        async def _joint(goals, world, calls, *, messages=(), scenario=None, **_kwargs):
            key = getattr(scenario, "scenario_key", "")
            judge_order.append(key)
            await asyncio.sleep(judge_s)
            judge_ends[key] = time.monotonic()
            return {goal.name: (True, f"ok:{key}") for goal in goals}

        outbound = FakeOutbound()
        pool, _ = _pool(worlds, outbound=outbound)
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=_Factory(),
            call_runner=_Runner(),
            outbound=outbound,
            job_seed=1,
            joint_judge=_joint,
            judge_max_concurrency=judge_max_concurrency,
        )
        scenarios = [
            FakeScenario(
                f"s{i}",
                f"id-{i}",
                sub_goals=[FakeSubGoal("g", lambda w, c: None, judged="judge")],
                requires_tool_evidence=False,
            )
            for i in range(scenarios_n)
        ]
        await pool.start()
        result = await scheduler.run(scenarios)
        await pool.close()
        statuses = [r.status for r in result.receipts]
        return max_live_clones, live_clones, call_starts, judge_ends, judge_order, statuses

    # Default concurrency=1 with W=2, N=5 and L_judge > L_call:
    # peak clones MUST stay == 1 while a 3rd scenario overlaps the 1st scenario's off-slot judge.
    max1, rem1, starts1, ends1, order1, statuses1 = asyncio.run(
        _run_case(worlds=2, scenarios_n=5, judge_max_concurrency=1, call_s=0.05, judge_s=0.18)
    )
    assert max1 == 1
    assert rem1 == 0
    assert statuses1 == ["passed"] * 5
    first_judged = order1[0]
    exec_order = sorted(starts1, key=starts1.__getitem__)
    assert starts1[exec_order[2]] < ends1[first_judged], (
        f"expected world reuse overlap before {first_judged} finished judging: "
        f"order={exec_order}, starts={starts1}, ends={ends1}"
    )

    # Opt-in concurrency=2 with W=3, N=6: peak clones stay <= 2 and all drop cleanly.
    max2, rem2, _starts2, _ends2, _order2, statuses2 = asyncio.run(
        _run_case(worlds=3, scenarios_n=6, judge_max_concurrency=2, call_s=0.04, judge_s=0.16)
    )
    assert 1 <= max2 <= 2
    assert rem2 == 0
    assert statuses2 == ["passed"] * 6


def test_hosted_scheduler_cleans_up_orphan_snapshot_on_double_cancel_during_capture() -> None:
    """Even repeated cancellation while snapshot capture is in flight never leaks a scratch clone."""
    import threading

    entered_capture = threading.Event()
    release_capture = threading.Event()
    cleanup_done = threading.Event()
    cleanup_calls = 0

    class _SlowCloneWorld:
        def __init__(self, world_index: int) -> None:
            self.world_index = world_index

        def read_only(self) -> "_SlowCloneWorld":
            return self

        def snapshot_for_judge(self) -> tuple["_SlowCloneWorld", Any]:
            entered_capture.set()
            release_capture.wait(timeout=5.0)

            def _cleanup() -> None:
                nonlocal cleanup_calls
                cleanup_calls += 1
                cleanup_done.set()

            return _SlowCloneWorld(self.world_index), _cleanup

    class _Factory:
        async def create(
            self, runtime: EnvironmentRuntime, *, rng: random.Random
        ) -> _SlowCloneWorld:
            return _SlowCloneWorld(runtime.world_index)

    class _Runner:
        async def run(self, sc, runtime):
            return _call_outcome(turns=2, calls=())

    async def _joint(goals, world, calls, *, messages=()):
        return {goal.name: (True, "ok") for goal in goals}

    async def _exercise() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=_Factory(),
            call_runner=_Runner(),
            outbound=outbound,
            job_seed=1,
            joint_judge=_joint,
        )
        sc = [
            FakeScenario(
                "s0",
                "id-0",
                sub_goals=[FakeSubGoal("g", lambda w, c: None, judged="judge")],
                requires_tool_evidence=False,
            )
        ]
        await pool.start()
        run_task = asyncio.create_task(scheduler.run(sc))
        # Wait until the worker thread is blocked inside snapshot_for_judge.
        deadline = time.monotonic() + 5.0
        while not entered_capture.is_set() and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert entered_capture.is_set()
        # Deliver two back-to-back cancellations while the clone thread is still blocked.
        run_task.cancel()
        await asyncio.sleep(0.02)
        run_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run_task
        # Now let the thread finish cloning; the late done-callback must still drop the orphan.
        release_capture.set()
        assert await asyncio.to_thread(cleanup_done.wait, 5.0)
        assert cleanup_calls == 1
        await pool.close()

    asyncio.run(_exercise())


def test_target_agent_failed_errors_immediately_without_retrying() -> None:
    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(2, outbound=outbound)
        await pool.start()
        attempts = 0

        class Runner:
            async def run(
                self, scenario: FakeScenario, runtime: EnvironmentRuntime
            ) -> hs.CallOutcome:
                nonlocal attempts
                attempts += 1
                raise hs.CallAborted(
                    "Target agent failed with unrecoverable error: STT credit quota exhausted. (429 Too Many Requests)",
                    code="target_agent_failed",
                    partial=hs.CallOutcome(
                        calls=(),
                        turns=1,
                        started_at="2026-12-10T12:43:00.000Z",
                        ended_at="2026-12-10T12:45:10.000Z",
                        duration_ms=130_000,
                    ),
                )

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=Runner(),
            outbound=outbound,
            job_seed=1,
        )
        result = await scheduler.run(
            [
                FakeScenario(
                    "s1", "id-1", sub_goals=[FakeSubGoal("g", lambda w, c: None)]
                )
            ]
        )
        receipt = result.receipts[0]
        assert attempts == 1
        assert receipt.status == "errored"
        assert receipt.scenario_attempt == 1
        assert receipt.failure is not None
        assert receipt.failure.code == "target_agent_failed"
        assert receipt.failure.domain == "agent"
        assert "STT credit quota exhausted" in receipt.failure.message
        await pool.close()

    asyncio.run(scenario())


def test_visual_media_removed_after_ack_and_refusal_json_and_unacked_kept(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.outbound import ArtifactKind
    from fi.alk.harness.visual_evidence import VisualRecorder

    out_dir = tmp_path / "visual"
    recorder = VisualRecorder(out_dir, surface="browser", scenario_key="s1")
    frames_dir = out_dir / "frames"
    frames_dir.mkdir(parents=True, exist_ok=True)
    video_path = out_dir / "recording.webm"
    video_path.write_bytes(b"video-bytes")
    frame_acked = frames_dir / "step_001.png"
    frame_queued = frames_dir / "step_002.png"
    frame_refused = frames_dir / "step_003.png"
    frame_errored = frames_dir / "step_004.png"
    frame_acked.write_bytes(b"png-acked")
    frame_queued.write_bytes(b"png-queued")
    frame_refused.write_bytes(b"png-refused")
    frame_errored.write_bytes(b"png-errored")
    timeline_path = out_dir / "timeline.json"
    timeline_path.write_text('{"steps":[]}', encoding="utf-8")
    guards_path = out_dir / "cua_guards.json"
    guards_path.write_text('{"guards":[]}', encoding="utf-8")
    recorder.ordered_frames = lambda: [
        frame_acked,
        frame_queued,
        frame_refused,
        frame_errored,
    ]
    recorder.rlds_steps = lambda score=None: [{"step": 1, "score": score}]

    class HostedLikeOutbound(FakeOutbound):
        def __init__(self) -> None:
            super().__init__()
            self._acked_ids: set[str] = set()

        def acknowledged(self, artifact_id: str) -> bool:
            return artifact_id in self._acked_ids

        async def upload_artifact(
            self, data: bytes, *, kind: ArtifactKind, scenario_key: str | None = None
        ) -> str | None:
            if data == b"png-queued":
                return "sha256:queued"
            if data == b"png-refused":
                return None
            if data == b"png-errored":
                raise RuntimeError("transient read error")
            artifact_id = f"sha256:{kind.value}:{len(data)}"
            self._acked_ids.add(artifact_id)
            return artifact_id

    async def exercise() -> None:
        outbound = HostedLikeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=FakeCallRunner({}),
            outbound=outbound,
            job_seed=1,
        )
        await scheduler._upload_visual_artifacts(recorder, scenario_key="s1", score=1.0)
        await pool.close()

    asyncio.run(exercise())

    # Acked video/frame and permanently budget-refused frame are removed.
    assert not video_path.exists()
    assert not frame_acked.exists()
    assert not frame_refused.exists()
    # Transiently queued and raised-exception frames stay on disk.
    assert frame_queued.is_file()
    assert frame_errored.is_file()
    # Small structured visual files always stay for post-run audit.
    assert timeline_path.is_file()
    assert guards_path.is_file()
    assert (out_dir / "rlds_trajectory.jsonl").is_file()


def test_visual_media_and_recordings_kept_when_fenced(tmp_path: Path) -> None:
    from fi.alk.harness.outbound import ArtifactKind
    from fi.alk.harness.visual_evidence import VisualRecorder

    out_dir = tmp_path / "visual"
    recorder = VisualRecorder(out_dir, surface="browser", scenario_key="s1")
    frames_dir = out_dir / "frames"
    frames_dir.mkdir(parents=True, exist_ok=True)
    frame_path = frames_dir / "step_001.png"
    frame_path.write_bytes(b"png-bytes")
    wav_path = tmp_path / "combined.wav"
    wav_path.write_bytes(b"RIFF-wav")
    recorder.ordered_frames = lambda: [frame_path]

    class FencedHostedOutbound(FakeOutbound):
        def __init__(self) -> None:
            super().__init__()
            self.is_fenced = False

        def acknowledged(self, artifact_id: str) -> bool:
            return True

        async def upload_artifact(
            self, data: bytes, *, kind: ArtifactKind, scenario_key: str | None = None
        ) -> str | None:
            # Simulates OutboundAdapter._guarded latching a fence internally and returning None.
            self.is_fenced = True
            return None

    async def exercise() -> None:
        outbound = FencedHostedOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=FakeCallRunner({}),
            outbound=outbound,
            job_seed=1,
        )
        await scheduler._upload_visual_artifacts(recorder, scenario_key="s1")
        assert frame_path.is_file()

        # Also check pool.fenced directly on _release_uploaded.
        outbound.is_fenced = False
        pool.mark_fenced(
            HostedFencedError(
                ChannelError(
                    ChannelOutcome.FENCED, 403, "fenced", "attempt superseded"
                )
            )
        )
        scheduler._release_uploaded(
            [("sha256:acked", str(wav_path)), (None, str(frame_path))]
        )
        assert wav_path.is_file()
        assert frame_path.is_file()
        await pool.close()

    asyncio.run(exercise())


def test_local_outbound_keeps_every_file(tmp_path: Path) -> None:
    from fi.alk.harness.outbound import ArtifactKind
    from fi.alk.harness.visual_evidence import VisualRecorder

    out_dir = tmp_path / "visual"
    recorder = VisualRecorder(out_dir, surface="browser", scenario_key="s1")
    frames_dir = out_dir / "frames"
    frames_dir.mkdir(parents=True, exist_ok=True)
    video_path = out_dir / "recording.webm"
    video_path.write_bytes(b"video-bytes")
    frame_acked = frames_dir / "step_001.png"
    frame_refused = frames_dir / "step_002.png"
    frame_acked.write_bytes(b"png-acked")
    frame_refused.write_bytes(b"png-refused")
    wav_acked = tmp_path / "acked.wav"
    wav_refused = tmp_path / "refused.wav"
    wav_acked.write_bytes(b"RIFF-1")
    wav_refused.write_bytes(b"RIFF-2")
    recorder.ordered_frames = lambda: [frame_acked, frame_refused]

    class LocalOutboundWithUpload(FakeOutbound):
        # Deliberately has no `acknowledged` method, like LocalCertifiedSink.
        async def upload_artifact(
            self, data: bytes, *, kind: ArtifactKind, scenario_key: str | None = None
        ) -> str | None:
            return None if data == b"png-refused" else "sha256:local"

    async def exercise() -> None:
        outbound = LocalOutboundWithUpload()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()

        class Runner:
            async def run(self, scenario, runtime):
                return replace(
                    _call_outcome(turns=2),
                    recording=str(wav_acked),
                    uploaded_files=(
                        ("sha256:local", str(wav_acked)),
                        (None, str(wav_refused)),
                    ),
                )

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=Runner(),
            outbound=outbound,
            job_seed=1,
        )
        await scheduler._upload_visual_artifacts(recorder, scenario_key="s1")
        await scheduler.run(
            [
                FakeScenario(
                    "s1",
                    "id-1",
                    sub_goals=[FakeSubGoal("g", lambda w, c: True)],
                    requires_tool_evidence=False,
                )
            ]
        )
        await pool.close()

    asyncio.run(exercise())

    assert video_path.is_file()
    assert frame_acked.is_file()
    assert frame_refused.is_file()
    assert wav_acked.is_file()
    assert wav_refused.is_file()


def test_recording_survives_judging_then_removed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    wav_acked = tmp_path / "combined.wav"
    wav_refused = tmp_path / "stereo.wav"
    wav_queued = tmp_path / "input.wav"
    wav_acked.write_bytes(b"RIFF-combined")
    wav_refused.write_bytes(b"RIFF-stereo")
    wav_queued.write_bytes(b"RIFF-input")

    existed_during_judge: dict[str, bool] = {}

    async def _joint(goals, world, calls, *, messages=(), recording=None):
        existed_during_judge["acked"] = wav_acked.is_file()
        existed_during_judge["refused"] = wav_refused.is_file()
        existed_during_judge["queued"] = wav_queued.is_file()
        existed_during_judge["recording_matches"] = recording == str(wav_acked)
        return {goal.name: (True, "ok") for goal in goals}

    class HostedOutbound(FakeOutbound):
        def acknowledged(self, artifact_id: str) -> bool:
            return artifact_id == "sha256:acked"

    async def exercise() -> None:
        outbound = HostedOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()

        class Runner:
            async def run(self, scenario, runtime):
                return replace(
                    _call_outcome(turns=4),
                    recording=str(wav_acked),
                    recording_artifacts=("sha256:acked", "sha256:queued"),
                    uploaded_files=(
                        ("sha256:acked", str(wav_acked)),
                        (None, str(wav_refused)),
                        ("sha256:queued", str(wav_queued)),
                    ),
                )

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=Runner(),
            outbound=outbound,
            job_seed=1,
            joint_judge=_joint,
        )
        scenarios = [
            FakeScenario(
                "pay",
                "id-1",
                sub_goals=[
                    FakeSubGoal("confirmed", lambda w, c: None, judged="judge"),
                    FakeSubGoal("refused_card", lambda w, c: None, judged="judge"),
                ],
                requires_tool_evidence=False,
            )
        ]
        result = await scheduler.run(scenarios)
        assert result.receipts[0].status == "passed"
        await pool.close()

    monkeypatch.setenv(hs.JUDGE_MODE_ENV, "")
    asyncio.run(exercise())

    assert existed_during_judge == {
        "acked": True,
        "refused": True,
        "queued": True,
        "recording_matches": True,
    }
    assert not wav_acked.exists()
    assert not wav_refused.exists()
    assert wav_queued.is_file()


def _skills_run(**scheduler_kwargs: Any) -> hs.ResultReceipt:
    async def scenario() -> hs.ResultReceipt:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=FakeCallRunner({"s1": _call_outcome(calls=(hs.Call(name="x", arguments={}),))}),
            outbound=outbound,
            job_seed=1,
            **scheduler_kwargs,
        )
        goals = [FakeSubGoal("goal", lambda w, c: None)]
        result = await scheduler.run([FakeScenario("s1", "id-1", sub_goals=goals)])
        await pool.close()
        (receipt,) = result.receipts
        return receipt

    return asyncio.run(scenario())


def test_a_job_with_skills_records_skill_usage_on_the_receipt() -> None:
    from fi.alk.harness.job import JobSkill

    skill = JobSkill(name="refunds", version_number=1, path="skills/refunds/SKILL.md", kind="skill")
    receipt = _skills_run(skills=(skill,), instrumentation="traceai")
    assert receipt.status == "passed"
    assert receipt.call.skill_usage == {"instrumented": True, "observed": None, "source": "otel_spans"}


def test_a_job_without_skills_sends_no_skill_usage() -> None:
    receipt = _skills_run(instrumentation="traceai")
    assert receipt.status == "passed"
    assert receipt.call.skill_usage is None


def test_default_judge_concurrency_scales_with_parallelism_and_caps_at_eight(
    monkeypatch,
) -> None:
    """Unset or invalid ALK_JUDGE_MAX_CONCURRENCY scales with world parallelism up to 8."""
    monkeypatch.delenv(hs.JUDGE_MAX_CONCURRENCY_ENV, raising=False)

    async def check() -> None:
        for worlds, expected in ((1, 1), (3, 3), (8, 8), (12, 8)):
            out = FakeOutbound()
            pool, _ = _pool(worlds, outbound=out)
            await pool.start()
            try:
                sched = hs.HostedScheduler(
                    pool=pool,
                    world_factory=FakeWorldFactory(),
                    call_runner=FakeCallRunner({}),
                    outbound=out,
                    job_seed=1,
                )
                assert sched._resolve_judge_max_concurrency() == expected
            finally:
                await pool.close()

        out4 = FakeOutbound()
        pool4, _ = _pool(4, outbound=out4)
        await pool4.start()
        try:
            sched4 = hs.HostedScheduler(
                pool=pool4,
                world_factory=FakeWorldFactory(),
                call_runner=FakeCallRunner({}),
                outbound=out4,
                job_seed=1,
            )
            monkeypatch.setenv(hs.JUDGE_MAX_CONCURRENCY_ENV, "2")
            assert sched4._resolve_judge_max_concurrency() == 2
            monkeypatch.setenv(hs.JUDGE_MAX_CONCURRENCY_ENV, "10")
            assert sched4._resolve_judge_max_concurrency() == 10
            monkeypatch.setenv(hs.JUDGE_MAX_CONCURRENCY_ENV, "bad")
            assert sched4._resolve_judge_max_concurrency() == 4
            monkeypatch.setenv(hs.JUDGE_MAX_CONCURRENCY_ENV, "0")
            assert sched4._resolve_judge_max_concurrency() == 4
        finally:
            await pool4.close()

    asyncio.run(check())


def test_concurrent_judging_scales_to_parallelism_without_env_override(
    monkeypatch,
) -> None:
    """A run with parallelism W judges multiple scenarios concurrently without env override."""
    monkeypatch.delenv(hs.JUDGE_MAX_CONCURRENCY_ENV, raising=False)

    async def run_case() -> None:
        active = 0
        max_active = 0

        async def _joint(goals, world, calls, *, messages=()):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            await asyncio.sleep(0.08)
            active -= 1
            return {goal.name: (True, "ok") for goal in goals}

        class ObsFactory:
            async def create(
                self, runtime: EnvironmentRuntime, *, rng: random.Random
            ) -> ObservationWorld:
                return ObservationWorld(
                    runtime.world_index, rng, endpoints={"crm": "http://127.0.0.1:9"}
                )

        class FastRunner:
            async def run(self, sc, runtime):
                await asyncio.sleep(0.005)
                return _call_outcome(turns=2, calls=())

        out = FakeOutbound()
        pool, _ = _pool(3, outbound=out)
        await pool.start()
        try:
            sched = hs.HostedScheduler(
                pool=pool,
                world_factory=ObsFactory(),
                call_runner=FastRunner(),
                outbound=out,
                job_seed=7,
                joint_judge=_joint,
            )
            scenarios = [
                FakeScenario(
                    f"s{i}",
                    f"id-{i}",
                    sub_goals=[FakeSubGoal("g", lambda w, c: None, judged="judge")],
                    requires_tool_evidence=False,
                )
                for i in range(4)
            ]
            result = await sched.run(scenarios)
        finally:
            await pool.close()

        assert [r.status for r in result.receipts] == ["passed"] * 4
        assert max_active >= 2
        assert max_active <= 3

    asyncio.run(run_case())


def test_evidence_only_observation_world_releases_before_waiting_on_busy_judge(
    monkeypatch,
) -> None:
    """ObservationWorld releases its leased world before waiting on a saturated judge semaphore."""
    monkeypatch.delenv(hs.JUDGE_MAX_CONCURRENCY_ENV, raising=False)

    async def run_case() -> None:
        first_judge_active = False
        third_call_started_during_first_judge = False
        calls_started = 0
        judges_started = 0

        class ObsFactory:
            async def create(
                self, runtime: EnvironmentRuntime, *, rng: random.Random
            ) -> ObservationWorld:
                return ObservationWorld(
                    runtime.world_index, rng, endpoints={"crm": "http://127.0.0.1:9"}
                )

        class TrackingRunner:
            async def run(self, sc, runtime):
                nonlocal calls_started, third_call_started_during_first_judge
                calls_started += 1
                if calls_started == 4 and first_judge_active:
                    third_call_started_during_first_judge = True
                await asyncio.sleep(0.01)
                return _call_outcome(turns=2, calls=())

        async def _joint(goals, world, calls, *, messages=()):
            nonlocal judges_started, first_judge_active
            judges_started += 1
            is_first = judges_started == 1
            if is_first:
                first_judge_active = True
            try:
                await asyncio.sleep(0.10 if is_first else 0.01)
            finally:
                if is_first:
                    first_judge_active = False
            return {goal.name: (True, "ok") for goal in goals}

        out = FakeOutbound()
        pool, _ = _pool(2, outbound=out)
        await pool.start()
        try:
            sched = hs.HostedScheduler(
                pool=pool,
                world_factory=ObsFactory(),
                call_runner=TrackingRunner(),
                outbound=out,
                job_seed=11,
                joint_judge=_joint,
                judge_max_concurrency=1,
            )
            scenarios = [
                FakeScenario(
                    f"voice-{i}",
                    f"vid-{i}",
                    sub_goals=[FakeSubGoal("tone", lambda w, c: None, judged="judge")],
                    requires_tool_evidence=False,
                )
                for i in range(4)
            ]
            result = await sched.run(scenarios)
        finally:
            await pool.close()

        assert [r.status for r in result.receipts] == ["passed"] * 4
        assert third_call_started_during_first_judge is True

    asyncio.run(run_case())


def test_scheduler_aborts_run_without_retry_on_target_billing_refused() -> None:
    from fi.alk.harness.job import FailureDomain

    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()
        started: list[str] = []

        class Runner:
            async def run(
                self, scenario: FakeScenario, runtime: EnvironmentRuntime
            ) -> hs.CallOutcome:
                started.append(scenario.scenario_key)
                raise hs.CallAborted(
                    "Provider refused the call (HTTP 400): Your Wallet Balance is 0.",
                    partial=None,
                    code="target_billing_refused",
                )

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=Runner(),
            outbound=outbound,
            job_seed=1,
        )
        scenarios = [
            FakeScenario("s1", "id-1", sub_goals=[FakeSubGoal("g", lambda w, c: None)]),
            FakeScenario("s2", "id-2", sub_goals=[FakeSubGoal("g", lambda w, c: None)]),
        ]
        result = await scheduler.run(scenarios)
        assert started == ["s1"]
        assert result.aborted is not None
        assert result.aborted.code == "target_billing_refused"
        assert result.aborted.domain == FailureDomain.AGENT.value
        s1_receipt = next(r for r in result.receipts if r.scenario_key == "s1")
        assert s1_receipt.status == "errored"
        assert s1_receipt.scenario_attempt == 1
        assert s1_receipt.failure is not None
        assert s1_receipt.failure.code == "target_billing_refused"
        assert s1_receipt.failure.domain == FailureDomain.AGENT.value
        assert "Wallet Balance is 0" in s1_receipt.failure.message
        await pool.close()

    asyncio.run(scenario())


def test_voice_call_accepts_ref_without_hyphen_or_with_space_and_fails_wrong_digit(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """On voice calls (recording or contract.json modality, excluding text_rehearsal),
    deterministic ref checks forgive separator differences, log retries, fail wrong digits,
    and never merge distinct existing world records."""
    import json
    import logging

    class _RefWorld(InMemoryWorld):
        def __init__(
            self, world_index: int, rng: random.Random, state_data: dict[str, Any]
        ) -> None:
            super().__init__(world_index, rng)
            self._state_data = state_data

        def state(self) -> dict[str, Any]:
            return self._state_data

        def read_only(self) -> "_RefWorld":
            return _RefWorld(self.world_index, self.rng, self._state_data)

    class _RefWorldFactory:
        def __init__(self, state_data: dict[str, Any]) -> None:
            self._state_data = state_data

        async def create(
            self, runtime: EnvironmentRuntime, *, rng: random.Random
        ) -> _RefWorld:
            return _RefWorld(runtime.world_index, rng, self._state_data)

    class _StrictRefGoal:
        name = "saves_verified_reference"
        judged = ""

        def check(self, world: Any, calls: Any, reference: Any) -> object:
            want = reference[0]["arguments"]["ref"]
            rows = world.state()["appeals"]
            called = calls[0].arguments.get("ref")
            if not any(r["ref"] == want and r.get("status", "appealed") == "appealed" for r in rows) or called != want:
                return f"expected {want!r}, got rows={rows!r}, called={called!r}"
            return None

    @dataclass
    class _RefScenario(FakeScenario):
        solution: tuple = ()

    async def run_one(
        saved_ref: str,
        *,
        wanted_ref: str = "REF-6612",
        recording: str | None = "/tmp/call.wav",
        mode: str = "voice",
        bundle_modality: str | None = None,
        extra_rows: list[dict[str, Any]] | None = None,
    ) -> hs.ResultReceipt:
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        if bundle_modality is not None:
            bundle_dir = tmp_path / f"bundle-{bundle_modality}-{wanted_ref}-{saved_ref}-{mode}"
            bundle_dir.mkdir(parents=True, exist_ok=True)
            (bundle_dir / "contract.json").write_text(
                json.dumps({"modality": bundle_modality}), encoding="utf-8"
            )
            pool._bundle_dir = bundle_dir  # type: ignore[attr-defined]
        await pool.start()
        rows = [*(extra_rows or ()), {"ref": saved_ref, "status": "appealed"}]
        runner = FakeCallRunner(
            {
                "s1": replace(
                    _call_outcome(
                        calls=(hs.Call(name="save_appeal", arguments={"ref": saved_ref}),)
                    ),
                    recording=recording,
                    mode=mode,
                )
            }
        )
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=_RefWorldFactory({"appeals": rows}),
            call_runner=runner,
            outbound=outbound,
            job_seed=1,
        )
        scenario = _RefScenario(
            "s1",
            "id-1",
            sub_goals=[_StrictRefGoal()],
            solution=({"tool": "save_appeal", "arguments": {"ref": wanted_ref}},),
        )
        result = await scheduler.run([scenario])
        await pool.close()
        return result.receipts[0]

    # Voice call: hyphenless, space-separated, all-digit, and wanted-without-hyphen pass and log (S5).
    with caplog.at_level(logging.INFO, logger="fi.alk.harness.hosted_scheduler"):
        assert asyncio.run(run_one("REF6612")).status == "passed"
    assert any("voice_ref_retry_passed" in rec.getMessage() for rec in caplog.records)
    assert asyncio.run(run_one("REF 6612")).status == "passed"
    assert asyncio.run(run_one("44172290", wanted_ref="4417-2290")).status == "passed"
    assert asyncio.run(run_one("REF-6612", wanted_ref="REF6612")).status == "passed"

    # Voice detected from contract.json (no recording) passes; text_rehearsal stays strict.
    assert (
        asyncio.run(run_one("REF6612", recording=None, bundle_modality="voice")).status
        == "passed"
    )
    assert (
        asyncio.run(
            run_one(
                "REF6612",
                recording=None,
                mode="text_rehearsal",
                bundle_modality="voice",
            )
        ).status
        == "failed"
    )

    # Wrong/missing digit fails.
    wrong_digit = asyncio.run(run_one("REF6613"))
    assert wrong_digit.status == "failed"
    assert "REF6613" in (wrong_digit.sub_goals[0].reason or "")
    assert asyncio.run(run_one("4417-2291", wanted_ref="4417-2290")).status == "failed"
    assert asyncio.run(run_one("REF661")).status == "failed"

    # Non-voice call (no recording, non-voice bundle): strict check remains strict.
    assert asyncio.run(run_one("REF6612", recording=None)).status == "failed"

    # S4: existing open record with exact REF-6612 must NOT be merged with upserted REF6612 row.
    s4_receipt = asyncio.run(
        run_one(
            "REF6612",
            extra_rows=[{"ref": "REF-6612", "status": "open"}],
        )
    )
    assert s4_receipt.status == "failed"


def test_phase_worker_voice_ref_normalization_in_isolated_subprocess(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Isolated phase_worker subprocess applies voice_refs normalization on calls and fails wrong digits."""
    import json
    import subprocess
    import sys
    from concurrent.futures import ThreadPoolExecutor
    from dataclasses import asdict

    from fi.alk.harness import isolated_process
    from fi.alk.harness.scenario_source import _compile_entry
    from fi.alk.harness.world.observation import ObservationWorld

    source = (
        "def check(world, calls, reference):\n"
        "    want = reference[0]['arguments']['ref']\n"
        "    called = calls[0].arguments.get('ref')\n"
        "    return None if called == want else f'expected {want!r}, got {called!r}'\n"
    )
    world = ObservationWorld(0, random.Random(1), {}).read_only()
    reference = [{"tool": "save_appeal", "arguments": {"ref": "REF-6612"}}]

    # 1. Real phase_worker subprocess normalizes REF6612 / REF 6612 and rejects REF6613.
    for idx, (spoken_ref, expected) in enumerate(
        [
            ("REF6612", None),
            ("REF 6612", None),
            ("REF6613", "expected 'REF-6612', got 'REF6613'"),
        ]
    ):
        result_path = tmp_path / f"voice-ref-{idx}.json"
        payload = {
            "source": source,
            "entry": "check",
            "world": world._execution_state(),
            "calls": [asdict(hs.Call(name="save_appeal", arguments={"ref": spoken_ref}))],
            "reference": reference,
            "voice_refs": ["REF-6612"],
        }
        subprocess.run(
            [sys.executable, "-m", "fi.alk.harness.phase_worker", str(result_path)],
            input=json.dumps(payload),
            text=True,
            check=True,
            capture_output=True,
            timeout=20,
        )
        result = json.loads(result_path.read_text(encoding="utf-8"))
        assert result["value"] == expected
        assert not result["invalid_verdict"]

    # 2. _invoke forwards voice_refs in the payload to run_json_worker.
    captured_payloads: list[dict[str, Any]] = []

    async def _fake_run_json_worker(module: str, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        assert module == "fi.alk.harness.phase_worker"
        captured_payloads.append(payload)
        return {"value": None, "invalid_verdict": False, "rng": list(world.rng.getstate())}

    monkeypatch.setattr(isolated_process, "run_json_worker", _fake_run_json_worker)
    fn = _compile_entry(source, label="checks/ref.py", entry="check", defer_execution=True)

    async def _invoke_once() -> object:
        with ThreadPoolExecutor(max_workers=1) as executor:
            return await hs._invoke(
                fn,
                world,
                (hs.Call(name="save_appeal", arguments={"ref": "REF6612"}),),
                reference,
                timeout=30.0,
                phase="check",
                executor=executor,
                voice_refs=("REF-6612",),
            )

    assert asyncio.run(_invoke_once()) is None
    assert captured_payloads and captured_payloads[0]["voice_refs"] == ["REF-6612"]


def test_both_sub_goal_with_valid_not_applicable_still_passes(
    monkeypatch,
) -> None:
    """A `both` sub-goal whose code check passed (None) and judge returned Not applicable
    still passes with reward 1.0 under futureagi.reward.v2."""

    @dataclass
    class _BothSubGoal(FakeSubGoal):
        both: bool = True

    async def _valid_na(goals, world, calls, *, messages=()):
        return {
            "pod_reported": (True, "Not applicable: caller never asked for proof of delivery"),
            "tracks_parcel": (True, "Tracked parcel status"),
        }

    goals = [
        _BothSubGoal(
            "pod_reported",
            lambda w, c: None,
            judged="Applies when: caller asks for POD.\nIf it does not arise: Pass.",
            both=True,
        ),
        _BothSubGoal("tracks_parcel", lambda w, c: None, judged="judge", both=False),
    ]
    receipt, _ = _two_judged(monkeypatch, _valid_na, goals=goals)
    assert receipt.status == "passed"
