"""Tests ensuring metrics with missing or non-finite scores route to unmeasured_of."""

from __future__ import annotations

import math
from types import SimpleNamespace

from fi.alk.harness import platform


def _result(metrics: list[dict], *, conduct: list | None = None):
    return SimpleNamespace(
        checkpoints=[],
        measured={"metrics": metrics},
        conduct=conduct or [],
    )


def test_none_and_non_finite_metric_scores_route_to_unmeasured_not_zero():
    result = _result(
        [
            {
                "name": "missing_score",
                "score": None,
                "reason": "No audio track",
                "applicable": True,
            },
            {
                "name": "nan_score",
                "score": float("nan"),
                "reason": "Division by zero",
                "applicable": True,
            },
            {
                "name": "inf_score",
                "score": float("inf"),
                "reason": "Overflow",
                "applicable": True,
            },
            {
                "name": "neg_inf_score",
                "score": float("-inf"),
                "reason": "Underflow",
                "applicable": True,
            },
            {
                "name": "bool_score",
                "score": True,
                "reason": "Boolean value",
                "applicable": True,
            },
            {
                "name": "bad_str_score",
                "score": "n/a",
                "reason": "Not numeric",
                "applicable": True,
            },
            {
                "name": "valid_zero",
                "score": 0.0,
                "reason": "Measured zero",
                "applicable": True,
            },
            {
                "name": "valid_positive",
                "score": 0.85,
                "reason": "Measured pass",
                "applicable": True,
            },
        ]
    )

    evals = platform.evaluations_of(result)
    assert [(e["name"], e["score"]) for e in evals] == [
        ("valid_zero", 0.0),
        ("valid_positive", 0.85),
    ]
    assert all(math.isfinite(e["score"]) for e in evals)

    unmeasured = platform.unmeasured_of(result)
    assert [u["name"] for u in unmeasured] == [
        "missing_score",
        "nan_score",
        "inf_score",
        "neg_inf_score",
        "bool_score",
        "bad_str_score",
    ]
    assert all(u["cause"] == "missing_score" for u in unmeasured)
    assert unmeasured[0]["reason"] == "No audio track"


def test_inapplicable_metrics_with_none_score_are_omitted_from_both():
    result = _result(
        [
            {
                "name": "browser_safety",
                "score": None,
                "reason": "Not a browser run",
                "applicable": False,
            },
            {
                "name": "latency_quality",
                "score": 0.9,
                "reason": "Within budget",
                "applicable": True,
            },
        ]
    )

    assert [e["name"] for e in platform.evaluations_of(result)] == ["latency_quality"]
    assert platform.unmeasured_of(result) == []


def test_unmeasured_metric_preserves_custom_cause_and_truncates_reason():
    long_reason = "r" * 2500
    result = _result(
        [
            {
                "name": "voice_clarity",
                "score": None,
                "cause": "audio_unavailable",
                "reason": long_reason,
                "applicable": True,
            }
        ]
    )

    assert platform.evaluations_of(result) == []
    [entry] = platform.unmeasured_of(result)
    assert entry == {
        "name": "voice_clarity",
        "cause": "audio_unavailable",
        "reason": long_reason[:2000],
    }
