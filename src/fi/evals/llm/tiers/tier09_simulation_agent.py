"""Tier 09: Simulation agent LLM evaluation (1 class)."""

from __future__ import annotations

from typing import Any, TypedDict

from .base import BaseAgentTierEval


class GoalAchievementUnderSimulationKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``GoalAchievementUnderSimulationEval``."""

    transcript: Any
    goal: Any


class GoalAchievementUnderSimulationEval(BaseAgentTierEval):
    """Judge whether the simulated agent achieved the scenario goal.

    Example:
        >>> from fi.evals import GoalAchievementUnderSimulationEval
        >>> result = GoalAchievementUnderSimulationEval().evaluate(transcript=..., goal=...)
    """

    name = "goal_achievement_under_simulation"
    backend_id = "goal_achievement_under_simulation"
    required_keys = ["transcript", "goal"]
    output_type = "pass_fail"
    tier = "tier09"


__all__ = [
    "GoalAchievementUnderSimulationKwargs",
    "GoalAchievementUnderSimulationEval",
]
