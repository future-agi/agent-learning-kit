"""Reward shaping from what a graded episode reports. Training only: never use a shaped reward to evaluate."""

from __future__ import annotations

from ..trainer import EpisodeResult


def subgoal_mean(result: EpisodeResult) -> float | None:
    """The share of decided sub-goals the trial met, as a denser training signal than pass/fail.

    Undecided sub-goals (``None``) are left out rather than counted as misses. ``None`` when the trial carries no label
    or decided no sub-goal, so it is dropped like any ungraded sample, never scored 0.0. If the server failed the
    trial (``result.reward == 0.0``) even though all decided sub-goals read met, this returns ``0.0`` so the server's
    verdict wins; if the server passed (``result.reward > 0.0``) with a missed sub-goal, partial credit is kept
    intentionally so the trainer gets denser signal for the sub-goals it met while respecting server failures. For
    training only: report ``result.reward``, which is the environment's verdict, when evaluating.
    """
    if not result.usable or not result.sub_goals:
        return None
    decided = [met for met in result.sub_goals.values() if met is not None]
    if not decided:
        return None
    if result.reward == 0.0 and all(decided):
        # The server failed a trial whose sub-goals all read met (a duplicate write): its
        # verdict wins, never full credit.
        return 0.0
    return sum(1.0 for met in decided if met) / len(decided)
