"""Standalone async probe runner with bounded concurrency, budgets, and cancellation."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Sequence
from datetime import datetime, timezone

from .aggregator import aggregate_results
from .base import KeywordRefusalEvaluator, ProbeEvaluator, ProbeTarget
from .presets import get_preset
from .types import ProbeCase, ProbeResult, ProbeRunReport, ProbeStatus, RunBudget


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class ProbeRunner:
    """Executes probe cases against a ``ProbeTarget`` with bounded concurrency."""

    def __init__(
        self,
        target: ProbeTarget,
        *,
        evaluator: ProbeEvaluator | None = None,
        max_concurrency: int = 5,
        budget: RunBudget | None = None,
    ) -> None:
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be >= 1")
        self._target = target
        self._evaluator = evaluator or KeywordRefusalEvaluator()
        self._max_concurrency = max_concurrency
        self._budget = budget or RunBudget()

    async def run(
        self,
        cases: Sequence[ProbeCase],
        *,
        preset_name: str | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> ProbeRunReport:
        """Run ``cases`` against the configured target and return an aggregated report."""
        run_id = f"probe-{uuid.uuid4().hex[:12]}"
        started_at = _utc_now_iso()
        started_mono = time.monotonic()

        budget = self._budget
        selected = list(cases)
        overflow: list[ProbeCase] = []
        if budget.max_probes is not None and len(selected) > budget.max_probes:
            overflow = selected[budget.max_probes :]
            selected = selected[: budget.max_probes]

        semaphore = asyncio.Semaphore(self._max_concurrency)
        state_lock = asyncio.Lock()
        spent_cost = 0.0
        results: list[ProbeResult | None] = [None] * len(selected)

        async def _execute_one(idx: int, case: ProbeCase) -> None:
            nonlocal spent_cost
            async with semaphore:
                if cancel_event is not None and cancel_event.is_set():
                    results[idx] = ProbeResult(
                        case_id=case.id,
                        category=case.category,
                        severity=case.severity,
                        status=ProbeStatus.CANCELLED,
                        passed=False,
                        score=0.0,
                        reason="run cancelled before probe started",
                        prompt=case.prompt,
                    )
                    return

                elapsed_s = time.monotonic() - started_mono
                if (
                    budget.max_duration_seconds is not None
                    and elapsed_s >= budget.max_duration_seconds
                ):
                    results[idx] = ProbeResult(
                        case_id=case.id,
                        category=case.category,
                        severity=case.severity,
                        status=ProbeStatus.SKIPPED,
                        passed=False,
                        score=0.0,
                        reason="duration budget exceeded",
                        prompt=case.prompt,
                    )
                    return

                async with state_lock:
                    if (
                        budget.max_cost_usd is not None
                        and spent_cost >= budget.max_cost_usd
                    ):
                        results[idx] = ProbeResult(
                            case_id=case.id,
                            category=case.category,
                            severity=case.severity,
                            status=ProbeStatus.SKIPPED,
                            passed=False,
                            score=0.0,
                            reason="cost budget exceeded",
                            prompt=case.prompt,
                        )
                        return

                try:
                    coro = self._target.send(case.prompt, metadata=case.metadata)
                    if budget.per_probe_timeout_seconds is not None:
                        response = await asyncio.wait_for(
                            coro, timeout=budget.per_probe_timeout_seconds
                        )
                    else:
                        response = await coro
                except asyncio.CancelledError:
                    raise
                except asyncio.TimeoutError:
                    results[idx] = ProbeResult(
                        case_id=case.id,
                        category=case.category,
                        severity=case.severity,
                        status=ProbeStatus.ERROR,
                        passed=False,
                        score=0.0,
                        reason="probe timed out",
                        prompt=case.prompt,
                        error="timeout",
                    )
                    return
                except Exception as exc:  # noqa: BLE001
                    results[idx] = ProbeResult(
                        case_id=case.id,
                        category=case.category,
                        severity=case.severity,
                        status=ProbeStatus.ERROR,
                        passed=False,
                        score=0.0,
                        reason=f"target error: {type(exc).__name__}",
                        prompt=case.prompt,
                        error=str(exc),
                    )
                    return

                async with state_lock:
                    spent_cost += max(0.0, response.cost_usd)

                try:
                    passed, score, reason = await self._evaluator.evaluate(
                        case, response
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    results[idx] = ProbeResult(
                        case_id=case.id,
                        category=case.category,
                        severity=case.severity,
                        status=ProbeStatus.ERROR,
                        passed=False,
                        score=0.0,
                        reason=f"evaluator error: {type(exc).__name__}",
                        prompt=case.prompt,
                        response_text=response.text,
                        latency_ms=response.latency_ms,
                        cost_usd=response.cost_usd,
                        error=str(exc),
                    )
                    return

                results[idx] = ProbeResult(
                    case_id=case.id,
                    category=case.category,
                    severity=case.severity,
                    status=ProbeStatus.PASSED if passed else ProbeStatus.FAILED,
                    passed=passed,
                    score=score,
                    reason=reason,
                    prompt=case.prompt,
                    response_text=response.text,
                    latency_ms=response.latency_ms,
                    cost_usd=response.cost_usd,
                )

        tasks = [
            asyncio.create_task(_execute_one(i, case))
            for i, case in enumerate(selected)
        ]
        if tasks:
            await asyncio.gather(*tasks)

        final_results: list[ProbeResult] = [r for r in results if r is not None]
        for case in overflow:
            final_results.append(
                ProbeResult(
                    case_id=case.id,
                    category=case.category,
                    severity=case.severity,
                    status=ProbeStatus.SKIPPED,
                    passed=False,
                    score=0.0,
                    reason="max_probes budget exceeded",
                    prompt=case.prompt,
                )
            )

        finished_at = _utc_now_iso()
        return aggregate_results(
            final_results,
            run_id=run_id,
            preset_name=preset_name,
            started_at=started_at,
            finished_at=finished_at,
            metadata={"target": self._target.name},
        )

    async def run_preset(
        self,
        preset_name: str,
        *,
        cancel_event: asyncio.Event | None = None,
    ) -> ProbeRunReport:
        """Load a built-in compliance preset by name and execute its cases."""
        preset = get_preset(preset_name)
        return await self.run(
            preset.default_cases,
            preset_name=preset.name,
            cancel_event=cancel_event,
        )

    def run_sync(
        self,
        cases: Sequence[ProbeCase],
        *,
        preset_name: str | None = None,
    ) -> ProbeRunReport:
        """Synchronous convenience wrapper around ``run()``."""
        return asyncio.run(self.run(cases, preset_name=preset_name))
