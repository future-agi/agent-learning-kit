"""Regression tests for CLI evaluation error reporting, assertions, history, and JUnit export."""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from typer.testing import CliRunner

from fi.cli.assertions.evaluator import AssertionEvaluator, AssertionResult
from fi.cli.assertions.exit_codes import ExitCode
from fi.cli.commands.export import _export_junit
from fi.cli.main import app
from fi.cli.storage.run_history import RunHistory
from fi.evals.types import BatchRunResult, EvalResult


def test_assertions_fail_instead_of_skip_when_errored_rows_omit_score_and_runtime() -> None:
    results = {
        "eval_results": [
            {
                "name": "groundedness",
                "output": None,
                "reason": "HTTP 500",
                "runtime": 0,
                "status_code": 500,
            }
        ]
    }
    config = {
        "assertions": [
            {
                "template": "groundedness",
                "conditions": ["avg_score >= 0.7", "runtime_p95 <= 500"],
                "on_fail": "error",
            }
        ],
        "thresholds": {},
    }

    report = AssertionEvaluator(results, config).evaluate_all()

    assert report.total_assertions == 2
    assert report.failed == 2
    assert report.skipped == 0
    assert report.all_passed is False
    assert all(o.result == AssertionResult.FAILED for o in report.outcomes)


def test_assertions_respect_warn_and_skip_on_fail_when_metric_missing() -> None:
    results = {"eval_results": [{"name": "groundedness", "output": None, "runtime": 0}]}
    config = {
        "assertions": [
            {
                "template": "groundedness",
                "conditions": ["avg_score >= 0.7"],
                "on_fail": "warn",
            },
            {
                "template": "groundedness",
                "conditions": ["runtime_p95 <= 500"],
                "on_fail": "skip",
            },
        ],
        "thresholds": {},
    }

    report = AssertionEvaluator(results, config).evaluate_all()

    assert report.warnings == 1
    assert report.skipped == 1
    assert report.failed == 0


def test_default_pass_rate_fails_for_templates_that_never_ran() -> None:
    results = {
        "eval_results": [],
        "expected_templates": ["toxicity"],
    }
    config = {
        "assertions": [],
        "thresholds": {"default_pass_rate": 0.9},
    }

    report = AssertionEvaluator(results, config).evaluate_all()

    assert report.total_assertions == 1
    assert report.failed == 1
    assert report.skipped == 0
    assert report.outcomes[0].template == "toxicity"


def test_errored_rows_with_status_or_error_do_not_count_as_passes() -> None:
    errored = {
        "name": "toxicity",
        "output": 0.95,
        "runtime": 50,
        "status_code": 502,
        "error": "upstream gateway error",
    }
    report = AssertionEvaluator(
        {"eval_results": [errored]},
        {"assertions": [{"template": "toxicity", "conditions": ["pass_rate >= 0.5", "avg_score >= 0.5"]}]},
    ).evaluate_all()

    assert report.failed == 2
    assert report.passed == 0


def test_run_history_counts_errored_and_null_rows_as_failed(tmp_path: Path) -> None:
    history = RunHistory(storage_dir=tmp_path)
    batch = BatchRunResult(
        eval_results=[
            EvalResult(name="toxicity", output=0.9, reason="ok", runtime=45),
            EvalResult(
                name="toxicity",
                output=None,
                reason="Request timed out",
                runtime=0,
                status_code=504,
                error="timeout",
            ),
            EvalResult(name="content_moderation", output=True, reason="safe", runtime=20),
        ]
    )

    record = history.save_run(batch, templates=["toxicity", "content_moderation"])

    assert record.total_evaluations == 3
    assert record.successful == 2
    assert record.failed == 1
    assert record.avg_score == 0.9
    saved = json.loads(Path(record.results_file).read_text())
    assert saved["eval_results"][1]["status_code"] == 504
    assert saved["eval_results"][1]["error"] == "timeout"


def test_junit_export_marks_errored_and_null_rows_as_failures(tmp_path: Path) -> None:
    history = RunHistory(storage_dir=tmp_path)
    batch = BatchRunResult(
        eval_results=[
            EvalResult(name="groundedness", output=0.85, reason="ok", runtime=120),
            EvalResult(
                name="groundedness",
                output=None,
                reason="Cloud unavailable - cannot run this metric locally",
                runtime=0,
                error="Cloud unavailable",
            ),
            EvalResult(
                name="toxicity",
                output=None,
                reason="HTTP 500 internal error",
                runtime=0,
                status_code=500,
            ),
        ]
    )
    record = history.save_run(batch)
    loaded_results = history.load_results(record.run_id)
    assert loaded_results is not None

    junit_path = tmp_path / "results.xml"
    _export_junit(record, loaded_results, junit_path)

    root = ET.parse(junit_path).getroot()
    assert root.attrib["tests"] == "3"
    assert root.attrib["failures"] == "2"
    testsuite = root.find("testsuite")
    assert testsuite is not None
    assert testsuite.attrib["failures"] == "2"

    testcases = testsuite.findall("testcase")
    assert len(testcases) == 3
    assert testcases[0].find("failure") is None
    assert testcases[1].find("failure") is not None
    assert "Evaluation error" in testcases[1].find("failure").attrib["message"]
    assert testcases[2].find("failure") is not None


def _write_cli_run_files(tmp_path: Path, *, with_assertions: bool = True) -> Path:
    data_path = tmp_path / "data.json"
    data_path.write_text(json.dumps([{"response": "Paris is the capital of France."}]))

    config_lines = [
        "version: '1.0'",
        "evaluations:",
        "  - name: groundedness_check",
        "    template: groundedness",
        f"    data: {data_path}",
    ]
    if with_assertions:
        config_lines.extend(
            [
                "assertions:",
                "  - template: groundedness",
                "    conditions:",
                "      - 'avg_score >= 0.7'",
                "      - 'runtime_p95 <= 500'",
                "    on_fail: error",
            ]
        )
    config_path = tmp_path / "fi-evaluation.yaml"
    config_path.write_text("\n".join(config_lines) + "\n")
    return config_path


def test_fi_run_exits_nonzero_when_evaluation_raises_exception(tmp_path: Path) -> None:
    config_path = _write_cli_run_files(tmp_path, with_assertions=False)
    mock_evaluator = MagicMock()
    mock_evaluator.evaluate.side_effect = RuntimeError("service unreachable")

    runner = CliRunner()
    with patch("fi.evals.evaluator.Evaluator", return_value=mock_evaluator):
        result = runner.invoke(
            app,
            ["run", "--config", str(config_path), "--mode", "cloud", "--no-save"],
            env={"FI_API_KEY": "test-key", "FI_SECRET_KEY": "test-secret"},
        )
        quiet_result = runner.invoke(
            app,
            ["run", "--config", str(config_path), "--mode", "cloud", "--no-save", "--quiet"],
            env={"FI_API_KEY": "test-key", "FI_SECRET_KEY": "test-secret"},
        )

    assert result.exit_code == ExitCode.EVALUATION_ERROR
    assert isinstance(result.exception, SystemExit)
    assert quiet_result.exit_code == ExitCode.EVALUATION_ERROR
    assert isinstance(quiet_result.exception, SystemExit)


def test_fi_run_exits_nonzero_when_cloud_returns_errored_null_row_with_assertions(
    tmp_path: Path,
) -> None:
    config_path = _write_cli_run_files(tmp_path, with_assertions=True)
    mock_evaluator = MagicMock()
    mock_evaluator.evaluate.return_value = BatchRunResult(
        eval_results=[
            EvalResult(
                name="groundedness",
                output=None,
                reason="Evaluation timed out after 30s",
                runtime=0,
                status_code=504,
            )
        ]
    )

    runner = CliRunner()
    with patch("fi.evals.evaluator.Evaluator", return_value=mock_evaluator):
        result = runner.invoke(
            app,
            ["run", "--config", str(config_path), "--mode", "cloud", "--no-save", "--quiet"],
            env={"FI_API_KEY": "test-key", "FI_SECRET_KEY": "test-secret"},
        )

    assert result.exit_code == ExitCode.ASSERTION_FAILED


def test_fi_run_exits_zero_for_valid_passing_evaluation(tmp_path: Path) -> None:
    config_path = _write_cli_run_files(tmp_path, with_assertions=True)
    mock_evaluator = MagicMock()
    mock_evaluator.evaluate.return_value = BatchRunResult(
        eval_results=[
            EvalResult(
                name="groundedness",
                output=0.92,
                reason="well grounded",
                runtime=85,
            )
        ]
    )

    runner = CliRunner()
    with patch("fi.evals.evaluator.Evaluator", return_value=mock_evaluator):
        result = runner.invoke(
            app,
            ["run", "--config", str(config_path), "--mode", "cloud", "--no-save", "--quiet"],
            env={"FI_API_KEY": "test-key", "FI_SECRET_KEY": "test-secret"},
        )

    assert result.exit_code == ExitCode.SUCCESS


def test_fi_run_hybrid_no_cloud_exits_nonzero(tmp_path: Path) -> None:
    config_path = _write_cli_run_files(tmp_path, with_assertions=False)
    mock_hybrid = SimpleNamespace(can_use_local_llm=lambda _template: False)

    runner = CliRunner()
    with (
        patch("fi.evals.evaluator.Evaluator", side_effect=ValueError("missing API key")),
        patch("fi.evals.local.HybridEvaluator", return_value=mock_hybrid),
        patch("fi.evals.local.can_run_locally", return_value=False),
    ):
        result = runner.invoke(
            app,
            ["run", "--config", str(config_path), "--mode", "hybrid", "--no-save", "--quiet"],
            env={"FI_API_KEY": "", "FI_SECRET_KEY": ""},
        )

    assert result.exit_code == ExitCode.EVALUATION_ERROR
