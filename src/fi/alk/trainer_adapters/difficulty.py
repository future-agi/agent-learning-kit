"""Per-task difficulty from attempt records: which tasks teach a policy anything at its current skill.

A GRPO group whose samples all pass or all fail has zero spread and gives no gradient, so a task the policy almost never
or almost always solves wastes rollouts. ``difficulty_report`` gives each task's pass rate over its graded attempts and
flags those outside the useful band (by default 3% to 70%). Ungraded attempts are counted but never scored as fails.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from ..trainer import EpisodeResult

TOO_HARD_BELOW = 0.03
TOO_EASY_ABOVE = 0.70


@dataclass(frozen=True)
class TaskDifficulty:
    task: str
    attempts: int
    graded: int
    passed: int
    pass_rate: float | None
    flag: (
        str | None
    )  # "too_hard", "too_easy", "no_graded_attempts" or None when in band


def difficulty_report(
    attempts: Iterable[tuple[str, EpisodeResult]],
    *,
    too_hard_below: float = TOO_HARD_BELOW,
    too_easy_above: float = TOO_EASY_ABOVE,
    pass_threshold: float = 1.0,
) -> list[TaskDifficulty]:
    """One row per task, hardest first. An attempt passes when its reward is at least ``pass_threshold``."""
    counts: dict[str, list[int]] = {}
    for task, result in attempts:
        row = counts.setdefault(task, [0, 0, 0])
        row[0] += 1
        if result.usable:
            row[1] += 1
            row[2] += int(float(result.reward or 0.0) >= pass_threshold)
    report = []
    for task, (n, graded, passed) in counts.items():
        rate = passed / graded if graded else None
        if rate is None:
            flag = "no_graded_attempts"
        elif rate < too_hard_below:
            flag = "too_hard"
        elif rate > too_easy_above:
            flag = "too_easy"
        else:
            flag = None
        report.append(TaskDifficulty(task, n, graded, passed, rate, flag))
    return sorted(
        report,
        key=lambda r: (
            r.pass_rate is None,
            r.pass_rate if r.pass_rate is not None else 0.0,
            r.task,
        ),
    )
