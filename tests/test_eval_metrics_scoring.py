"""Local eval metrics must not give full marks to output they should penalise.

These tests drive the metric classes directly through ``evaluate`` with no
network. Each penalised case asserts the exact expected score (above 0.0), so
an input that fails validation (scored 0.0) cannot pass by accident.
"""

from __future__ import annotations

import pytest

from fi.evals.metrics.function_calling import FunctionCallAccuracy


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
