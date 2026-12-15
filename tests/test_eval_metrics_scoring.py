"""Local eval metrics must not give full marks to output they should penalise.

These tests drive the metric classes directly through ``evaluate`` with no
network. Each penalised case asserts the exact expected score, and a case
that expects 0.0 also checks the reason, so an input that fails validation
(scored 0.0) cannot pass by accident.
"""

from __future__ import annotations

import json
from collections import OrderedDict

import pytest

from fi.evals.metrics.agents import ToolSelectionAccuracy, TrajectoryScore
from fi.evals.metrics.function_calling import FunctionCallAccuracy
from fi.evals.metrics.structured import (
    JSONInput,
    JSONValidation,
    SchemaCompliance,
    StructuredInput,
    StructuredOutputScore,
)


def _score(metric, **inputs) -> float:
    result = metric.evaluate([inputs]).eval_results[0]
    assert "validation failed" not in (result.reason or "")
    return result.output


# --- function_call_accuracy -------------------------------------------------


def test_function_call_accuracy_penalises_extra_argument():
    score = _score(
        FunctionCallAccuracy(),
        response={"name": "transfer", "arguments": {"to": "A", "amount": 1000000}},
        expected_response={"name": "transfer", "arguments": {"to": "A"}},
    )
    # name 1.0 * 0.4 + presence 1/2 * 0.3 + values 1.0 * 0.3
    assert score == pytest.approx(0.85)


def test_function_call_accuracy_ignore_extra_params_keeps_full_score():
    score = _score(
        FunctionCallAccuracy(),
        response={"name": "transfer", "arguments": {"to": "A", "amount": 1000000}},
        expected_response={"name": "transfer", "arguments": {"to": "A"}},
        ignore_extra_params=True,
    )
    assert score == pytest.approx(1.0)


def test_function_call_accuracy_penalises_extra_call():
    score = _score(
        FunctionCallAccuracy(),
        response=[
            {"name": "get_order", "arguments": {"id": 1}},
            {"name": "cancel_order", "arguments": {"id": 1}},
        ],
        expected_response=[{"name": "get_order", "arguments": {"id": 1}}],
    )
    # one expected call fully matched, one of two actual calls unrequested
    assert score == pytest.approx(0.5)


def test_function_call_accuracy_exact_single_call_scores_full():
    score = _score(
        FunctionCallAccuracy(),
        response={"name": "transfer", "arguments": {"to": "A"}},
        expected_response={"name": "transfer", "arguments": {"to": "A"}},
    )
    assert score == pytest.approx(1.0)


def test_function_call_accuracy_exact_unordered_calls_score_full():
    score = _score(
        FunctionCallAccuracy(),
        response=[
            {"name": "b", "arguments": {"y": 2}},
            {"name": "a", "arguments": {"x": 1}},
        ],
        expected_response=[
            {"name": "a", "arguments": {"x": 1}},
            {"name": "b", "arguments": {"y": 2}},
        ],
    )
    assert score == pytest.approx(1.0)


def test_function_call_accuracy_duplicate_expected_calls_score_full():
    calls = [
        {"name": "a", "arguments": {"x": 1}},
        {"name": "a", "arguments": {"x": 1}},
    ]
    score = _score(FunctionCallAccuracy(), response=calls, expected_response=calls)
    assert score == pytest.approx(1.0)


def test_function_call_accuracy_no_expected_args_unchanged():
    response = {"name": "ping", "arguments": {"verbose": True}}
    expected = {"name": "ping", "arguments": {}}
    # extra args on a no-arg call: presence 0, as before
    assert _score(
        FunctionCallAccuracy(), response=response, expected_response=expected
    ) == pytest.approx(0.7)
    assert _score(
        FunctionCallAccuracy(),
        response=response,
        expected_response=expected,
        ignore_extra_params=True,
    ) == pytest.approx(1.0)


# --- tool_selection_accuracy ------------------------------------------------

_NO_TOOL_TRAJECTORY = [
    {
        "step_number": 1,
        "action": "reply",
        "observation": "Sure, done!",
        "is_final": True,
    }
]
_WRONG_TOOL_TRAJECTORY = [
    {
        "step_number": 1,
        "action": "lookup",
        "tool_calls": [
            {"name": "lookup_order", "arguments": {"id": 42}, "success": True}
        ],
        "observation": "Order 42 found",
        "is_final": True,
    }
]


def _task(required_tools=None):
    return {"description": "Refund order 42", "required_tools": required_tools}


def test_tool_selection_accuracy_no_calls_with_required_tools_scores_zero():
    metric = ToolSelectionAccuracy()
    result = metric.evaluate(
        [{"task": _task(["refund_order"]), "trajectory": _NO_TOOL_TRAJECTORY}]
    ).eval_results[0]
    assert "validation failed" not in (result.reason or "")
    assert result.output == pytest.approx(0.0)
    assert result.output < 0.5
    assert "refund_order" in result.reason


def test_tool_selection_accuracy_no_calls_not_above_wrong_tool_attempt():
    no_calls = _score(
        ToolSelectionAccuracy(),
        task=_task(["refund_order"]),
        trajectory=_NO_TOOL_TRAJECTORY,
    )
    wrong_tool = _score(
        ToolSelectionAccuracy(),
        task=_task(["refund_order"]),
        trajectory=_WRONG_TOOL_TRAJECTORY,
    )
    # required 0/1 * 0.4/0.7 + success 1.0 * 0.3/0.7
    assert wrong_tool == pytest.approx(0.4286, abs=1e-4)
    assert no_calls <= wrong_tool


def test_tool_selection_accuracy_no_calls_without_required_tools_scores_full():
    for required in (None, []):
        score = _score(
            ToolSelectionAccuracy(),
            task=_task(required),
            trajectory=_NO_TOOL_TRAJECTORY,
        )
        assert score == pytest.approx(1.0)


def test_trajectory_score_no_calls_loses_tool_component_when_tools_required():
    with_required = _score(
        TrajectoryScore(), task=_task(["refund_order"]), trajectory=_NO_TOOL_TRAJECTORY
    )
    without_required = _score(
        TrajectoryScore(), task=_task(None), trajectory=_NO_TOOL_TRAJECTORY
    )
    # only the tool-selection component (weight 0.3) changes: 1.0 -> 0.0
    assert without_required - with_required == pytest.approx(0.3, abs=1e-3)


# --- schema_compliance ------------------------------------------------------


def _schema_result(response, schema, config=None):
    """Return compute_one's dict (with schema_valid); evaluate must agree."""
    metric = SchemaCompliance(config)
    result = metric.compute_one(
        StructuredInput(response=json.dumps(response), format="json", schema=schema)
    )
    assert _score(
        metric, response=json.dumps(response), format="json", schema=schema
    ) == pytest.approx(result["output"])
    return result


_ENUM_SCHEMA = {
    "type": "object",
    "required": ["status"],
    "properties": {"status": {"type": "string", "enum": ["approved", "rejected"]}},
}


def test_schema_compliance_enum_violation_scores_below_full():
    result = _schema_result({"status": "maybe"}, _ENUM_SCHEMA)
    assert result["schema_valid"] is False
    # 2 counted fields, 1 constraint error: 0.2 + 0.3 + 0.3 + 0.2 * 0.5
    assert result["output"] == pytest.approx(0.9)


def test_schema_compliance_additional_property_scores_below_full():
    schema = {
        "type": "object",
        "properties": {"status": {"type": "string"}},
        "additionalProperties": False,
    }
    result = _schema_result({"status": "ok", "note": "x"}, schema)
    assert result["schema_valid"] is False
    assert result["output"] == pytest.approx(0.9)


def test_schema_compliance_pattern_violation_scores_below_full():
    schema = {
        "type": "object",
        "properties": {"code": {"type": "string", "pattern": "^[A-Z]{3}$"}},
    }
    result = _schema_result({"code": "abc"}, schema)
    assert result["schema_valid"] is False
    assert result["output"] == pytest.approx(0.9)


def test_schema_compliance_invalid_never_full_with_zero_constraint_weight():
    config = {
        "syntax_weight": 0.3,
        "type_weight": 0.35,
        "completeness_weight": 0.35,
        "constraint_weight": 0.0,
    }
    result = _schema_result({"status": "maybe"}, _ENUM_SCHEMA, config)
    assert result["schema_valid"] is False
    # 0.3 + 0.35 + 0.35 rounds to 1.0, so the non-compliant cap applies
    assert result["output"] == pytest.approx(0.9999)


def test_schema_compliance_cap_does_not_clip_high_partial_scores():
    schema = {
        "type": "object",
        "properties": {f"p{i}": {"type": "string"} for i in range(25)},
    }
    result = _schema_result({"p0": 1}, schema)
    assert result["schema_valid"] is False
    # 50 counted fields, 1 type error: 0.2 + 0.3 * 0.98 + 0.3 + 0.2
    assert result["output"] == pytest.approx(0.994)


def test_schema_compliance_compliant_and_missing_field_scores_unchanged():
    assert _schema_result({"status": "approved"}, _ENUM_SCHEMA)["output"] == 1.0
    schema = {
        "type": "object",
        "required": ["a", "b"],
        "properties": {"a": {"type": "string"}, "b": {"type": "string"}},
    }
    result = _schema_result({"a": "x"}, schema)
    assert result["schema_valid"] is False
    # 4 counted fields, 1 missing: 0.2 + 0.3 + 0.3 * 0.75 + 0.2
    assert result["output"] == pytest.approx(0.925)


# --- json_validation value compare (default coerce mode) --------------------


def _json_value_result(response, expected):
    """Return compute_one's dict (with value_match); evaluate must agree."""
    metric = JSONValidation()
    result = metric.compute_one(
        JSONInput(response=json.dumps(response), expected=expected)
    )
    assert _score(
        metric, response=json.dumps(response), expected=expected
    ) == pytest.approx(result["output"])
    return result


@pytest.mark.parametrize(
    "response, expected",
    [
        ({"amount": 100.99}, {"amount": 100}),
        ({"approved": "false"}, {"approved": True}),
        ({"approved": "no"}, {"approved": True}),
        ({"approved": 1}, {"approved": True}),
        ({"count": True}, {"count": 1}),
        ({"items": {"a": 1}}, {"items": ["a"]}),
    ],
)
def test_json_validation_lossy_coercion_is_a_value_mismatch(response, expected):
    result = _json_value_result(response, expected)
    assert result["value_match"] is False
    # syntax weight only
    assert result["output"] == pytest.approx(0.3)


@pytest.mark.parametrize(
    "response, expected",
    [
        ({"approved": "false"}, {"approved": False}),
        ({"approved": "TRUE"}, {"approved": True}),
        ({"amount": 100.0}, {"amount": 100}),
        ({"amount": "100"}, {"amount": 100}),
        ({"amount": 100}, {"amount": 100.0}),
        ({"amount": "2.5"}, {"amount": 2.5}),
        ({"code": 7}, {"code": "7"}),
    ],
)
def test_json_validation_lossless_coercion_still_matches(response, expected):
    result = _json_value_result(response, expected)
    assert result["value_match"] is True
    assert result["output"] == 1.0


def test_structured_output_score_values_dimension_rejects_lossy_coercion():
    metric = StructuredOutputScore()
    response = json.dumps({"amount": 100.99, "approved": "false"})
    expected = {"amount": 100, "approved": True}
    result = metric.compute_one(
        StructuredInput(response=response, format="json", expected=expected)
    )
    assert result["breakdown"]["values"] == 0.0
    # syntax 0.2 + values 0.1 * 0.0
    assert result["output"] == pytest.approx(0.2)
    assert _score(
        metric, response=response, format="json", expected=expected
    ) == pytest.approx(0.2)


@pytest.mark.parametrize(
    ("actual", "expected"),
    [([1, 2], (1, 2)), ({"a": 1}, OrderedDict(a=1))],
)
def test_json_value_compare_keeps_sequence_and_mapping_containers(actual, expected):
    from fi.evals.metrics.structured.validators.base import BaseValidator

    assert BaseValidator._coerce(actual, expected) == expected
