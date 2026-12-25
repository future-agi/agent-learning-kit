from __future__ import annotations

import asyncio
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from fi.alk.harness import hosted_scheduler as hs

_HARNESS_TESTS = str(Path(__file__).resolve().parent)
if _HARNESS_TESTS not in sys.path:
    sys.path.insert(0, _HARNESS_TESTS)

from test_hosted_scheduler import (
    FakeCallRunner,
    FakeOutbound,
    FakeScenario,
    FakeSubGoal,
    FakeWorldFactory,
    _call_outcome,
    _pool,
)


def test_executor_max_workers_bounded_for_large_scenario_suite(monkeypatch) -> None:
    recorded_max_workers: list[int] = []
    real_tpe = hs.ThreadPoolExecutor

    def spy_tpe(*args: Any, **kwargs: Any) -> ThreadPoolExecutor:
        if "max_workers" in kwargs:
            recorded_max_workers.append(kwargs["max_workers"])
        elif args:
            recorded_max_workers.append(args[0])
        return real_tpe(*args, **kwargs)

    monkeypatch.setattr(hs, "ThreadPoolExecutor", spy_tpe)

    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(4, outbound=outbound)
        await pool.start()
        try:
            n = 1000
            scenarios = [
                FakeScenario(
                    f"s{i}",
                    f"id-{i}",
                    sub_goals=[FakeSubGoal("g", lambda w, c: True)],
                )
                for i in range(n)
            ]
            runner = FakeCallRunner({f"s{i}": _call_outcome() for i in range(n)})
            scheduler = hs.HostedScheduler(
                pool=pool,
                world_factory=FakeWorldFactory(),
                call_runner=runner,
                outbound=outbound,
                job_seed=1,
            )
            result = await asyncio.wait_for(scheduler.run(scenarios), timeout=30.0)
            assert len(result.receipts) == n
            assert recorded_max_workers == [pool.effective_size + hs._LEAK_HEADROOM]
            assert recorded_max_workers[0] < n
        finally:
            await asyncio.wait_for(pool.close(), timeout=5.0)

    asyncio.run(scenario())


def test_task_creation_bounded_by_parallelism_for_large_suite(monkeypatch) -> None:
    created_consumer_tasks = 0
    real_create_task = asyncio.create_task

    def spy_create_task(coro: Any, *args: Any, **kwargs: Any) -> asyncio.Task[Any]:
        nonlocal created_consumer_tasks
        qualname = getattr(coro, "__qualname__", "")
        if "HostedScheduler.run.<locals>." in qualname and (
            qualname.endswith((".worker", ".consumer"))
        ):
            created_consumer_tasks += 1
        return real_create_task(coro, *args, **kwargs)

    monkeypatch.setattr(hs.asyncio, "create_task", spy_create_task)

    async def scenario() -> None:
        outbound = FakeOutbound()
        pool, _ = _pool(4, outbound=outbound)
        await pool.start()
        try:
            n = 500
            scenarios = [
                FakeScenario(
                    f"s{i}",
                    f"id-{i}",
                    sub_goals=[FakeSubGoal("g", lambda w, c: True)],
                )
                for i in range(n)
            ]
            runner = FakeCallRunner({f"s{i}": _call_outcome() for i in range(n)})
            scheduler = hs.HostedScheduler(
                pool=pool,
                world_factory=FakeWorldFactory(),
                call_runner=runner,
                outbound=outbound,
                job_seed=1,
            )
            result = await asyncio.wait_for(scheduler.run(scenarios), timeout=30.0)
            assert len(result.receipts) == n
            assert (
                created_consumer_tasks
                == pool.effective_size + scheduler._resolve_judge_max_concurrency() + 1
            )
            assert created_consumer_tasks < n
        finally:
            await asyncio.wait_for(pool.close(), timeout=5.0)

    asyncio.run(scenario())
