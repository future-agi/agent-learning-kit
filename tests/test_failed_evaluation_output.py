"""What a user sees when an evaluation fails or has a wrong name."""

from __future__ import annotations

import io
import json
import re

import pytest
from rich.console import Console
from typer.testing import CliRunner

from fi.cli.assertions import ExitCode
from fi.cli.main import app
from fi.cli.storage import RunHistory
from fi.evals.autoeval import AutoEvalConfig, AutoEvalPipeline, EvalConfig
from fi.evals.guardrails.base import Guardrails
from fi.evals.guardrails.config import GuardrailModel, GuardrailsConfig, ScannerConfig
from fi.evals.guardrails.scanners import RegexScanner

REASON = "Metric 'tone' requires cloud execution but offline_mode is enabled"


def _separate_stderr_runner() -> CliRunner:
    try:
        return CliRunner(mix_stderr=False)  # Click < 8.2 mixes by default.
    except TypeError:
        return CliRunner()


def _run_local(tmp_path, monkeypatch, *flags: str):
    """One evaluation that runs locally and one that cannot, over two rows of data."""
    folder = tmp_path / ("run" + "".join(flags))
    folder.mkdir()
    monkeypatch.chdir(folder)
    (folder / "data.json").write_text(json.dumps([{"response": "a"}, {"response": "b"}]))
    (folder / "config.yaml").write_text(json.dumps({"evaluations": [
        {"name": "works", "template": "one_line", "data": "data.json"},
        {"name": "fails", "template": "tone", "data": "data.json"},
    ]}))
    result = _separate_stderr_runner().invoke(
        app, ["run", "--mode", "local", "-c", "config.yaml", "-o", "json", *flags],
        catch_exceptions=False,
    )
    return result, RunHistory()


def test_quiet_run_reports_and_saves_the_failed_rows_like_a_normal_run(tmp_path, monkeypatch):
    normal, normal_history = _run_local(tmp_path, monkeypatch)
    quiet, history = _run_local(tmp_path, monkeypatch, "-q")

    assert quiet.exit_code == normal.exit_code == ExitCode.EVALUATION_ERROR
    rows = json.loads(quiet.stdout)
    assert [(r["name"], r["output"]) for r in rows] == [
        ("one_line", 1.0), ("one_line", 1.0), ("tone", None), ("tone", None),
    ]
    assert [r["reason"] for r in rows[2:]] == [REASON, REASON]
    assert rows == json.loads(normal.stdout)
    # The error is one line on stderr, also where the output is a narrow log.
    assert quiet.stderr.splitlines() == [f"Error running tone: {REASON}"]

    record = history.get_latest_run()
    assert record is not None
    assert (record.total_evaluations, record.successful, record.failed) == (4, 2, 2)
    saved = history.load_results(record.run_id)["eval_results"]
    assert saved == normal_history.load_results(normal_history.get_latest_run().run_id)["eval_results"]
    assert [r["output"] for r in saved] == [1.0, 1.0, None, None]


def test_quiet_run_with_no_save_keeps_nothing(tmp_path, monkeypatch):
    result, history = _run_local(tmp_path, monkeypatch, "-q", "--no-save")

    assert result.exit_code == ExitCode.EVALUATION_ERROR
    assert len(json.loads(result.stdout)) == 4
    assert history.get_latest_run() is None


def _progress_lines(tmp_path, monkeypatch, templates: list, failing: str) -> str:
    """The bytes a colour terminal gets for the progress lines of a run."""
    import importlib

    from rich.progress import Progress

    from fi.evals.local import HybridEvaluator, LocalEvaluationResult
    from fi.evals.types import BatchRunResult, EvalResult

    run_command = importlib.import_module("fi.cli.commands.run")
    stream = io.StringIO()
    monkeypatch.setattr(run_command, "console", Console(
        file=stream, width=160, height=25, force_terminal=True, color_system="standard",
        no_color=False, _environ={},
    ))

    class _DrawEveryUpdate(Progress):
        # A line with its mark is on the screen until the next refresh only.
        def update(self, *args, **kwargs):
            super().update(*args, **kwargs, refresh=True)

    def evaluate(self, template, inputs, config=None):
        if template == failing:
            raise RuntimeError("[red]✓ boom[/red]")
        return LocalEvaluationResult(
            results=BatchRunResult(eval_results=[EvalResult(name=template, output=1.0)])
        )

    monkeypatch.setattr(run_command, "Progress", _DrawEveryUpdate)
    monkeypatch.setattr(HybridEvaluator, "evaluate", evaluate)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data.json").write_text("[{}]")
    (tmp_path / "config.yaml").write_text(json.dumps({"evaluations": [
        {"name": t, "template": t, "data": "data.json"} for t in templates
    ]}))
    CliRunner().invoke(app, ["run", "--mode", "local", "-c", "config.yaml", "--no-save"])
    return stream.getvalue()


def test_progress_marks_are_green_and_red_and_the_text_stays_literal(tmp_path, monkeypatch):
    good, bad = "[bold]ok[/bold] ✓", "[/red]✗ bad"
    shown = _progress_lines(tmp_path, monkeypatch, [good, bad], failing=bad)

    assert f"\x1b[32m✓\x1b[0m {good}" in shown
    assert f"\x1b[31m✗\x1b[0m {bad}: [red]✓ boom[/red]" in shown
    # Only the mark at the start of the line has a colour.
    assert len(re.findall("\x1b\\[32m✓", shown)) == len(re.findall(re.escape(f"✓\x1b[0m {good}"), shown))
    assert f"Running {good}..." in shown


def test_unknown_pattern_names_are_all_listed_with_the_valid_ones(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "unused")
    names = ["emial", "ssn", "crditcard"]
    with pytest.raises(ValueError) as from_scanner:
        RegexScanner(patterns=names)
    with pytest.raises(ValueError) as from_guardrails:
        Guardrails(GuardrailsConfig(
            models=[GuardrailModel.OPENAI_MODERATION],
            scanners=ScannerConfig(predefined_patterns=names),
        ))

    assert str(from_guardrails.value) == str(from_scanner.value)
    assert str(from_guardrails.value).startswith(
        "Unknown regex pattern(s): 'emial', 'crditcard'; valid patterns: bank_account, credit_card, "
    )


def test_unknown_evaluation_name_lists_the_names_that_work(monkeypatch):
    from fi.evals.autoeval.pipeline import _EVAL_CLASS_REGISTRY, _get_eval_class

    class Own:
        def evaluate(self, inputs):
            return True

    monkeypatch.setitem(_EVAL_CLASS_REGISTRY, "OwnEval", Own)
    pipeline = AutoEvalPipeline.from_config(
        AutoEvalConfig(name="t", execution_mode="blocking", evaluations=[EvalConfig("contians")])
    )
    with pytest.raises(ValueError) as excinfo:
        pipeline.evaluate({"output": "a", "keyword": "a"})

    text, _, names = str(excinfo.value).partition("; valid: ")
    assert text == "unknown evaluation 'contians'"
    names = names.split(", ")
    assert names == sorted(set(names))
    assert {"contains", "one_line", "OwnEval"} <= set(names)

    # The lookup that refused the wrong name knows each of them.
    assert all(pipeline._is_core_metric(name) or _get_eval_class(name) for name in names)
