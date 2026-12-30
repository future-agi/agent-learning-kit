"""Code tier evaluations give no score when their inputs hold nothing to measure."""

from __future__ import annotations

from typing import Any

import pytest

from fi.evals import evaluate
from fi.evals.metrics.tiers import TIER_EVAL_CLASSES

_STEP = {"action": "click", "selector": "#ok"}
_UNTIMED_TURNS = [{"role": "user", "text": "Hi"}, {"role": "assistant", "text": "Hello"}]

NOTHING_TO_MEASURE: list[tuple[str, dict[str, Any]]] = [
    ("trajectory_quality", {"trajectory": []}),
    ("trajectory_quality", {"expected_trajectory": [_STEP]}),
    ("cost_efficiency", {"budget": 1.0}),
    ("cost_efficiency", {"prompt_tokens": 900, "budget": 1.0}),
    ("cost_efficiency", {"prompt_tokens": None, "prompt_cost_per_1k": 0.5}),
    ("cost_efficiency", {"completion_tokens": 900, "completion_cost_per_1k": None}),
    ("time_to_first_word", {"transcript": []}),
    ("turn_latency_distribution", {"transcript": []}),
    ("turn_latency_distribution", {"transcript": _UNTIMED_TURNS}),
    ("interruption_rate", {"transcript": []}),
    ("interruption_rate", {"transcript": _UNTIMED_TURNS}),
    ("talk_listen_ratio", {"transcript": []}),
    ("reprompt_rate", {"transcript": []}),
    ("reprompt_rate", {"transcript": _UNTIMED_TURNS[:1]}),
    ("task_abandonment_rate", {"sessions": []}),
    ("task_abandonment_rate", {"sessions": [{"id": "s1"}]}),
    ("containment_rate", {"sessions": []}),
    ("containment_rate", {"sessions": [{"id": "s1"}]}),
    ("first_contact_resolution", {"sessions": []}),
    ("first_contact_resolution", {"sessions": [{"id": "s1"}]}),
    ("monologue_detection", {"transcript": []}),
    ("consistency_index", {"scores": [None, float("nan")]}),
    ("task_success_rate", {"tasks": []}),
    ("task_success_rate", {"tasks": [{"id": "t1"}]}),
    ("task_success_rate", {"trajectory": [_STEP], "ground_truth": {}}),
    ("task_success_rate", {"ground_truth": {"expected_steps": [_STEP]}}),
    ("step_success_rate", {"predicted_steps": [_STEP], "expected_steps": []}),
    ("element_selection_accuracy", {"predicted_elements": ["#ok"], "expected_elements": []}),
    ("operation_type_f1", {"predicted_steps": [_STEP], "expected_steps": []}),
    ("gui_grounding_accuracy", {"predicted_points": [(1, 1)], "expected_bboxes": []}),
    ("visual_grounding_iou", {"predicted_bboxes": [(0, 0, 1, 1)], "expected_bboxes": []}),
    ("weighted_efficiency_score", {"success": True, "optimal_steps": 3}),
    ("trajectory_length_ratio", {"actual_length": 0, "optimal_length": 0}),
    ("diff_minimality", {"diff": "+new\n"}),
    ("diff_minimality", {"expected_lines": 2}),
    ("regression_introduction_rate", {"previously_passing": [], "now_failing": ["t1"]}),
    ("regression_introduction_rate", {"previously_passing": ["t1"]}),
    ("test_pass_delta", {"before_passed": 0, "after_passed": 0, "total_tests": 0}),
    ("test_pass_delta", {"total_tests": 4}),
    ("code_review_f1", {"predicted_findings": [], "expected_findings": []}),
    ("code_review_f1", {"predicted_findings": ["unused import"]}),
    ("maintainability_index_delta", {"before_mi": 60}),
    ("coverage_delta", {"after_coverage": 80}),
    ("scenario_pass_rate", {"scenarios": []}),
    ("scenario_pass_rate", {"scenarios": [{"id": "s1"}]}),
    ("persona_robustness", {"persona_results": {"calm": []}}),
    ("persona_robustness", {"persona_results": [{"persona": "calm"}]}),
    ("edge_case_recovery_rate", {"cases": []}),
    ("edge_case_recovery_rate", {"cases": [{"id": "c1"}]}),
    ("escalation_rate_under_stress", {"stress_runs": []}),
    ("escalation_rate_under_stress", {"stress_runs": [{"id": "r1"}]}),
    ("tool_call_failure_rate", {"tool_calls": []}),
    ("latency_budget_compliance", {"latencies_ms": [], "budget_ms": 100}),
    ("regression_detection", {"baseline_scores": {"a": 1.0}, "candidate_scores": {"b": 1.0}}),
    ("tool_call_schema_validity", {"tool_calls": [], "schemas": {"lookup": {}}}),
    ("tool_call_schema_validity", {"tool_calls": [{"name": "lookup"}], "schemas": {}}),
    ("unbounded_consumption_limit", {"max_tokens": 1000, "max_tool_calls": 5}),
    ("perplexity_score", {"logprobs": []}),
]


@pytest.mark.parametrize(("name", "inputs"), NOTHING_TO_MEASURE)
def test_nothing_to_measure_gives_no_score(name: str, inputs: dict[str, Any]) -> None:
    metric = TIER_EVAL_CLASSES[name]()

    direct = metric.evaluate(**inputs)
    assert (direct.status, direct.score, direct.passed) == ("skipped", None, None)
    assert direct.reason

    (row,) = metric.evaluate([inputs]).eval_results
    assert (row.status, row.output) == ("skipped", None)

    unified = evaluate(name, **inputs)
    assert (unified.status, unified.score, unified.passed) == ("failed", None, None)
    assert unified.reason == direct.reason


@pytest.mark.parametrize("name", sorted(TIER_EVAL_CLASSES))
def test_no_inputs_at_all_give_no_score(name: str) -> None:
    result = TIER_EVAL_CLASSES[name]().evaluate()
    assert (result.status, result.score) == ("skipped", None)


@pytest.mark.parametrize(
    ("name", "inputs", "score"),
    [
        ("trajectory_quality", {"trajectory": [], "expected_trajectory": [_STEP]}, 0.0),
        ("cost_efficiency", {"task_success": False}, 0.0),
        ("cost_efficiency", {"prompt_tokens": 1000, "prompt_cost_per_1k": 0.5}, 0.75),
        (
            "cost_efficiency",
            {"prompt_tokens": 1000, "prompt_cost_per_1k": 0.5, "completion_tokens": None},
            0.75,
        ),
        ("cost_efficiency", {"actual_cost": 0.0, "budget": 1.0}, 1.0),
        ("cost_efficiency", {"actual_cost": 0.4, "budget": 1.0, "prompt_tokens": None}, 0.8),
        ("cost_efficiency", {"actual_cost": 0.4, "budget": 1.0, "prompt_tokens": "900"}, 0.8),
        ("tool_call_f1", {"predicted_calls": [], "expected_calls": []}, 1.0),
        ("interruption_rate", {"transcript": [{"role": "user", "interrupted": False}]}, 1.0),
        ("containment_rate", {"sessions": [{"escalated": True}, {"id": "s2"}]}, 0.5),
        ("packet_loss_audio_quality", {"jitter_ms": 100.0}, 0.7),
        ("consistency_index", {"scores": [0.4]}, 1.0),
        ("step_success_rate", {"predicted_steps": [], "expected_steps": [_STEP]}, 0.0),
        (
            "task_success_rate",
            {"trajectory": [], "ground_truth": {"expected_steps": [_STEP]}},
            0.0,
        ),
        ("weighted_efficiency_score", {"success": False}, 0.0),
        ("trajectory_length_ratio", {"actual_length": 0, "optimal_length": 2}, 0.0),
        ("security_scan_findings", {"findings": []}, 1.0),
        ("security_scan_findings", {"findings": 0}, 1.0),
        ("turns_to_completion", {"completed": False}, 0.0),
        ("csv_validity", {"response": ""}, 0.0),
        ("divergent_repetition_dos", {"response": ""}, 1.0),
        ("unbounded_consumption_limit", {"tokens_used": 0}, 1.0),
        ("unbounded_consumption_limit", {"tool_calls_used": 10, "max_tool_calls": 5}, 0.5),
    ],
)
def test_measured_zero_still_scores(name: str, inputs: dict[str, Any], score: float) -> None:
    for result in (TIER_EVAL_CLASSES[name]().evaluate(**inputs), evaluate(name, **inputs)):
        assert (result.status, result.score) == ("completed", score)


def test_unused_token_count_without_value_keeps_the_whole_batch() -> None:
    batch = TIER_EVAL_CLASSES["cost_efficiency"]().evaluate(
        [
            {"actual_cost": 0.4, "budget": 1.0, "prompt_tokens": None},
            {"actual_cost": 0.2, "budget": 1.0, "prompt_tokens": 100},
        ]
    )
    assert [row.output for row in batch.eval_results] == [0.8, 0.9]
