"""No-gradient parity check and completion-length headroom helpers for TRL."""

from __future__ import annotations

import warnings
from contextlib import nullcontext
from typing import TYPE_CHECKING, Any, Sequence

if TYPE_CHECKING:
    from .trl import FutureAgiEnvironment


def check_completion_length_headroom(
    completion_ids: Sequence[Sequence[int]],
    max_completion_length: int | None,
) -> int:
    """Return the longest completion length and warn if it hits ``max_completion_length``."""
    longest = max((len(seq) for seq in completion_ids), default=0)
    if max_completion_length is not None and longest >= max_completion_length:
        warnings.warn(
            f"longest episode ({longest} tokens) reached max_completion_length={max_completion_length}; "
            "increase max_completion_length so episodes are not clipped",
            stacklevel=2,
        )
    return longest


def run_nograd_parity_check(
    environment_factory: type[FutureAgiEnvironment],
    trainer: Any,
    dataset: Any,
    *,
    num_tasks: int = 30,
    batch_size: int | None = None,
    pass_threshold: float = 0.6,
    baseline_pass_rate: float | None = None,
    max_rate_diff: float | None = None,
    min_graded: int | None = None,
    max_completion_length: int | None = None,
) -> dict[str, Any]:
    """Run ``num_tasks`` training tasks through ``rollout_func`` with no gradient to verify eval parity."""
    total = len(dataset)
    n = min(max(0, int(num_tasks)), total)
    if n == 0:
        raise ValueError("dataset has no tasks for parity check")
    rows = (
        [dataset.select(range(n))[i] for i in range(n)]
        if hasattr(dataset, "select")
        else [dataset[i] for i in range(n)]
    )
    chunk = batch_size or min(environment_factory.gate.limit, n)
    chunk = max(1, int(chunk))

    try:
        import torch

        no_grad_ctx: Any = torch.no_grad()
    except ImportError:  # pragma: no cover - optional extra
        no_grad_ctx = nullcontext()

    rewards: list[float | None] = []
    comp_ids: list[list[int]] = []
    prev_inputs = getattr(trainer, "_alk_batch_inputs", None)
    with no_grad_ctx:
        for start in range(0, n, chunk):
            batch_rows = rows[start : start + chunk]
            trainer._alk_batch_inputs = batch_rows
            try:
                out = environment_factory.rollout_func(
                    [r["prompt"] for r in batch_rows], trainer
                )
            finally:
                trainer._alk_batch_inputs = prev_inputs
            rewards.extend(out["rewards"])
            comp_ids.extend(out["completion_ids"])

    usable = [float(r) for r in rewards if r is not None]
    passed = sum(1 for r in usable if r >= pass_threshold)
    graded = len(usable)
    pass_rate = passed / graded if graded else 0.0

    cap = (
        max_completion_length
        if max_completion_length is not None
        else getattr(trainer, "max_completion_length", None)
    )
    longest_completion = check_completion_length_headroom(comp_ids, cap)
    completion_length_ok = cap is None or longest_completion < cap

    rate_diff: float | None = None
    parity_ok: bool | None = None
    required_graded = (
        max(1, int(min_graded)) if min_graded is not None else max(1, n // 2)
    )
    if baseline_pass_rate is not None:
        baseline = float(baseline_pass_rate)
        rate_diff = abs(pass_rate - baseline)
        if graded < required_graded:
            parity_ok = False
        else:
            tol = (
                float(max_rate_diff)
                if max_rate_diff is not None
                else min(0.15, max(0.02, 0.5 * baseline))
            )
            parity_ok = rate_diff <= tol

    return {
        "num_tasks": n,
        "graded": graded,
        "dropped": len(rewards) - graded,
        "passed": passed,
        "pass_rate": pass_rate,
        "baseline_pass_rate": baseline_pass_rate,
        "rate_diff": rate_diff,
        "parity_ok": parity_ok,
        "max_completion_length_seen": longest_completion,
        "completion_length_ok": completion_length_ok,
        "rewards": rewards,
    }
