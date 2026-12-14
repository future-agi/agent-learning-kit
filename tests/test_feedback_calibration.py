"""Tests for ThresholdCalibrator (Cohen's kappa, catch rate, baseline) and `agent-learn suite calibrate`."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fi.alk.cli import main as cli_main
from fi.evals.feedback import (
    FeedbackEntry,
    InMemoryFeedbackStore,
    ThresholdCalibrator,
    calibrate_run_graders,
    compute_cohens_kappa,
    load_human_labels_file,
)


def test_threshold_calibrator_computes_kappa_catch_rate_and_baseline() -> None:
    store = InMemoryFeedbackStore()
    rows = [
        (0.92, True),
        (0.85, True),
        (0.78, True),
        (0.70, True),
        (0.62, True),
        (0.55, False),
        (0.45, False),
        (0.35, False),
        (0.22, False),
        (0.10, False),
    ]
    for orig, passed in rows:
        store.add(
            FeedbackEntry(
                eval_name="faithfulness",
                original_score=orig,
                correct_score=1.0 if passed else 0.0,
                correct_passed=passed,
            )
        )

    calibrator = ThresholdCalibrator(store, optimize_for="accuracy")
    profile = calibrator.calibrate("faithfulness", threshold_range=(0.3, 0.9), steps=13)
    assert profile.optimal_threshold == pytest.approx(0.6)
    assert profile.accuracy_at_threshold == pytest.approx(1.0)
    assert profile.cohens_kappa == pytest.approx(1.0)
    assert profile.catch_rate == pytest.approx(1.0)
    assert profile.constant_baseline_accuracy == pytest.approx(0.5)
    assert (
        profile.true_positives,
        profile.false_positives,
        profile.true_negatives,
        profile.false_negatives,
    ) == (5, 0, 5, 0)

    kappa_profile = ThresholdCalibrator(store, optimize_for="kappa").calibrate(
        "faithfulness"
    )
    assert kappa_profile.cohens_kappa == pytest.approx(1.0)


def test_compute_cohens_kappa_known_values() -> None:
    assert compute_cohens_kappa(5, 0, 5, 0) == pytest.approx(1.0)
    assert compute_cohens_kappa(5, 5, 5, 5) == pytest.approx(0.0)
    assert compute_cohens_kappa(8, 2, 6, 4) == pytest.approx(0.4)


def test_load_human_labels_file_formats(tmp_path: Path) -> None:
    jsonl_path = tmp_path / "labels.jsonl"
    jsonl_path.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "call_id": "c1",
                        "grader": "policy",
                        "human_verdict": "Yes",
                        "note": "good",
                    }
                ),
                json.dumps(
                    {
                        "call_id": "c2",
                        "grader": "policy",
                        "human_verdict": "No",
                        "note": "missed refund",
                    }
                ),
                json.dumps(
                    {"call_id": "c3", "grader": "policy", "human_verdict": "N/A"}
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    loaded = load_human_labels_file(jsonl_path)
    assert [r["human_passed"] for r in loaded] == [True, False, None]
    assert [r["human_verdict"] for r in loaded] == ["yes", "no", "n/a"]

    csv_path = tmp_path / "labels.csv"
    csv_path.write_text(
        "call_id,grader,human_verdict,note\nc1,policy,pass,ok\nc2,policy,fail,bad\nc3,policy,n/a,skip\n",
        encoding="utf-8",
    )
    csv_loaded = load_human_labels_file(csv_path)
    assert [r["human_passed"] for r in csv_loaded] == [True, False, None]


def test_calibrate_run_graders_overrides_and_revised_rerun(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run_payload = {
        "calls": [
            {"call_id": "c1", "graders": {"policy": {"score": 0.90, "passed": True}}},
            {"call_id": "c2", "graders": {"policy": {"score": 0.80, "passed": True}}},
            {"call_id": "c3", "graders": {"policy": {"score": 0.65, "passed": True}}},
            {"call_id": "c4", "graders": {"policy": {"score": 0.60, "passed": True}}},
            {"call_id": "c5", "graders": {"policy": {"score": 0.25, "passed": False}}},
            {"call_id": "c6", "graders": {"policy": {"score": 0.15, "passed": False}}},
            {"call_id": "c7", "graders": {"policy": {"score": 0.50, "passed": True}}},
        ]
    }
    labels = [
        {"call_id": "c1", "grader": "policy", "human_verdict": "Yes"},
        {"call_id": "c2", "grader": "policy", "human_verdict": "Yes"},
        {
            "call_id": "c3",
            "grader": "policy",
            "human_verdict": "No",
            "note": "override: false pass",
        },
        {
            "call_id": "c4",
            "grader": "policy",
            "human_verdict": "No",
            "note": "override: false pass",
        },
        {"call_id": "c5", "grader": "policy", "human_verdict": "No"},
        {"call_id": "c6", "grader": "policy", "human_verdict": "No"},
        {"call_id": "c7", "grader": "policy", "human_verdict": "N/A"},
    ]

    report = calibrate_run_graders(
        run_payload,
        labels,
        revised_grader={"threshold": 0.75},
    )
    pol = report["graders"]["policy"]
    assert pol["n"] == 6
    assert pol["skipped_na"] == 1
    assert pol["agreement_rate"] == pytest.approx(4 / 6, abs=1e-3)
    assert pol["catch_rate"] == pytest.approx(0.5)
    assert pol["constant_baseline_accuracy"] == pytest.approx(4 / 6, abs=1e-3)
    assert pol["revised"]["agreement_rate"] == pytest.approx(1.0)
    assert pol["revised"]["cohens_kappa"] == pytest.approx(1.0)
    assert pol["revised"]["agreement_delta"] > 0.3
    assert pol["revised"]["kappa_delta"] > 0.5

    # Exercise CLI end-to-end: `agent-learn suite calibrate <labels> --run <run> --revised-threshold 0.75`
    run_file = tmp_path / "run.json"
    labels_file = tmp_path / "labels.json"
    out_file = tmp_path / "calibration.json"
    run_file.write_text(json.dumps(run_payload), encoding="utf-8")
    labels_file.write_text(json.dumps(labels), encoding="utf-8")

    rc = cli_main(
        [
            "suite",
            "calibrate",
            str(labels_file),
            "--run",
            str(run_file),
            "--revised-threshold",
            "0.75",
            "--output",
            str(out_file),
        ]
    )
    assert rc == 0
    cli_report = json.loads(out_file.read_text(encoding="utf-8"))
    assert cli_report["kind"] == "agent-learning.suite-calibration.v1"
    assert cli_report["graders"]["policy"]["revised"]["cohens_kappa"] == pytest.approx(
        1.0
    )
    _ = capsys.readouterr()
