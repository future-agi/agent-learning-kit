"""Integration tests verifying unified manager registry, types, templates, and exports."""

from __future__ import annotations

import fi.evals as fi_evals
from fi.evals import manager, templates, types
from fi.evals.llm.tiers import AGENT_TIER_EVAL_CLASSES
from fi.evals.metrics.tiers import TIER_EVAL_CLASSES


def test_all_registered_code_and_agent_tier_evals_importable_from_manager() -> None:
    from fi.evals.local.voice.hybrid import VOICE_HYBRID_EVALS

    expected_slugs = (
        set(TIER_EVAL_CLASSES) | set(AGENT_TIER_EVAL_CLASSES) | set(VOICE_HYBRID_EVALS)
    )
    assert len(expected_slugs) == 173
    assert expected_slugs <= set(manager._EVAL_REGISTRY)
    assert set(manager.list_registered_evals()) == set(manager._EVAL_REGISTRY)

    for slug in sorted(expected_slugs):
        cls = manager.get(slug)
        assert cls is not None, f"manager.get({slug!r}) returned None"
        assert hasattr(cls, "evaluate")
        if slug not in VOICE_HYBRID_EVALS:
            assert hasattr(fi_evals, cls.__name__), f"{cls.__name__} missing from fi.evals"
            assert cls.__name__ in fi_evals.__all__


def test_manager_split_helpers_and_unknown_lookup() -> None:
    assert set(manager.list_agent_tier_evals()) == set(AGENT_TIER_EVAL_CLASSES)
    assert set(manager.list_code_tier_evals()) == set(TIER_EVAL_CLASSES)
    assert manager.get("voice_agent_quality") is fi_evals.VoiceAgentQualityEval
    assert manager.get("task_success_rate") is fi_evals.TaskSuccessRateEval
    assert manager.get("nonexistent_eval_slug") is None
    assert manager.get_code_tier_eval("task_success_rate") is fi_evals.TaskSuccessRateEval
    assert manager.get_agent_tier_eval("voice_agent_quality") is fi_evals.VoiceAgentQualityEval


def test_types_tier01_kwargs_and_customizable_templates_exposed() -> None:
    assert types.Tier01Kwargs.VoiceAgentQuality is types.VoiceAgentQualityKwargs
    assert types.Tier01Kwargs.McpToolCorrectness is types.McpToolCorrectnessKwargs
    assert templates.VoiceAgentQuality.eval_name == "voice_agent_quality"
    assert templates.McpToolCorrectness.eval_name == "mcp_tool_correctness"
    assert templates.GoalAchievementUnderSimulation.eval_name == "goal_achievement_under_simulation"
    assert templates.PhiDetection.eval_name == "phi_detection"
    assert templates.LlmRubric.eval_name == "llm_rubric"
    assert templates.RbacScopeEnforcement.eval_name == "rbac_scope_enforcement"
