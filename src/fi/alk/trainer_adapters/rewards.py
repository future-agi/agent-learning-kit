"""Reward shaping from what a graded episode reports. Training only: never use a shaped reward to evaluate."""

from __future__ import annotations

import logging

from ..trainer import WEIGHTED_REWARD_UNAVAILABLE_CODE, EpisodeResult, TrainerError

logger = logging.getLogger(__name__)


def subgoal_mean(result: EpisodeResult) -> float | None:
    """The share of decided sub-goals the trial met, as a denser training signal than pass/fail.

    Undecided sub-goals (``None``) are left out rather than counted as misses. ``None`` when the trial carries no label
    or decided no sub-goal, so it is dropped like any ungraded sample, never scored 0.0. If the server failed the
    trial (``result.reward == 0.0``) even though all decided sub-goals read met, this returns ``0.0`` so the server's
    verdict wins; if the server passed (``result.reward > 0.0``) with a missed sub-goal, partial credit is kept
    intentionally so the trainer gets denser signal for the sub-goals it met while respecting server failures. For
    training only: report ``result.reward``, which is the environment's verdict, when evaluating. It counts every
    sub-goal alike, including ones that hold when the agent does nothing; prefer ``weighted_reward`` where the
    environment returns one.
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


def weighted_reward(result: EpisodeResult) -> float | None:
    """The environment's own weighted reward, as a denser training signal than pass/fail.

    Open the episodes with ``weighted_reward=fi.alk.trainer.WEIGHTED_REWARD_V1`` (TRL: a keyword of
    ``environment_factory``; veRL: in ``sdk_options``; Tinker: a keyword of ``group_builders``). ``None`` when the
    trial carries no label or when the opening baseline could not be read (``baseline_unreadable``), so it is dropped
    like any ungraded sample. Raises ``TrainerError`` (code ``weighted_reward_unavailable``) on any other missing or
    invalid weighted value (including ``score_invalid``, ``not_supported``, ``train_only``) so a contract bug or
    misconfiguration stops the run instead of training on nothing. For training only: report ``result.reward`` when
    evaluating.
    """
    if not result.usable:
        return None
    if result.weighted_reward is None:
        if result.weighted_reward_reason == "baseline_unreadable":
            logger.warning(
                "weighted_reward_dropped: baseline_unreadable; dropping sample from training update"
            )
            return None
        raise TrainerError(
            "this episode carries no weighted reward"
            + (f" ({result.weighted_reward_reason})" if result.weighted_reward_reason else "")
            + ": open it with weighted_reward=fi.alk.trainer.WEIGHTED_REWARD_V1 on a train task of an environment"
            " that supports it",
            code=WEIGHTED_REWARD_UNAVAILABLE_CODE,
        )
    if result.weighted_reward_definition is None or result.weighted_reward_reason in (
        "not_supported",
        "train_only",
        "score_invalid",
    ):
        raise TrainerError(
            "this episode carries no weighted reward"
            + (f" ({result.weighted_reward_reason})" if result.weighted_reward_reason else "")
            + ": open it with weighted_reward=fi.alk.trainer.WEIGHTED_REWARD_V1 on a train task of an environment"
            " that supports it",
            code=WEIGHTED_REWARD_UNAVAILABLE_CODE,
        )
    return result.weighted_reward
