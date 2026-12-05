"""A scanner that raises must block unless the pipeline fails open (Ticket B).

ScannerPipeline used to turn a scanner exception into a passing result. It now
returns a blocking result unless ``fail_open=True``, and Guardrails passes its
``fail_open`` setting to the pipeline. Everything runs in-process.
"""

from __future__ import annotations

import asyncio

import pytest

from fi.evals.guardrails.backends.base import BaseBackend
from fi.evals.guardrails.base import Guardrails
from fi.evals.guardrails.config import GuardrailModel, GuardrailsConfig, ScannerConfig
from fi.evals.guardrails.scanners import (
    JailbreakScanner,
    RegexPattern,
    RegexScanner,
    ScannerPipeline,
)
from fi.evals.guardrails.scanners.base import BaseScanner, ScannerAction
from fi.evals.guardrails.types import GuardrailResult

SAFE_TEXT = "Hello, have a pleasant day."
MODES = ["parallel", "sequential", "async"]


class _RaisingScanner(BaseScanner):
    name = "raiser"
    category = "raiser_category"

    def scan(self, content, context=None):
        raise RuntimeError("kaboom")


class _CountingScanner(BaseScanner):
    name = "counter"
    category = "counter_category"

    def __init__(self):
        super().__init__()
        self.calls = 0

    def scan(self, content, context=None):
        self.calls += 1
        return self._create_result(passed=True, reason="clean")


def _run(pipeline, mode):
    if mode == "async":
        return asyncio.run(pipeline.scan_async(SAFE_TEXT))
    return pipeline.scan(SAFE_TEXT)


@pytest.mark.parametrize("mode", MODES)
def test_scanner_exception_blocks(mode):
    pipeline = ScannerPipeline([_RaisingScanner()], parallel=(mode == "parallel"))

    result = _run(pipeline, mode)

    assert result.passed is False
    assert result.blocked_by == ["raiser"]
    assert len(result.results) == 1
    scan = result.results[0]
    assert scan.passed is False
    assert scan.scanner_name == "raiser"
    # An outage is an error, never the scanner's detection category.
    assert scan.category == "error"
    assert scan.action == ScannerAction.BLOCK
    assert scan.score == 1.0
    assert scan.reason == "raiser: RuntimeError"
    assert scan.metadata == {"status": "error"}


@pytest.mark.parametrize("mode", MODES)
def test_scanner_exception_fail_open_true_passes(mode):
    # Control. On the old code the fail_open argument does not exist (TypeError).
    pipeline = ScannerPipeline(
        [_RaisingScanner()], parallel=(mode == "parallel"), fail_open=True
    )

    result = _run(pipeline, mode)

    assert result.passed is True
    assert result.blocked_by == []
    assert len(result.results) == 1
    scan = result.results[0]
    assert scan.passed is True
    assert scan.score == 0.0
    assert scan.reason == "raiser: RuntimeError"
    assert scan.metadata == {"status": "error"}


@pytest.mark.parametrize("patterns", [["emali"], ["email", "unknown\npattern"]])
def test_regex_scanner_rejects_unknown_predefined_pattern(patterns):
    with pytest.raises(ValueError, match="Unknown predefined regex pattern") as exc:
        RegexScanner(patterns=patterns)

    assert repr(patterns[-1]) in str(exc.value)


def test_regex_scanner_uses_selected_predefined_pattern():
    scanner = RegexScanner.from_patterns(["email"])

    assert scanner.scan("Write to user@example.org").passed is False
    assert scanner.scan(SAFE_TEXT).passed is True


@pytest.mark.parametrize("make_scanner", [RegexScanner, lambda: RegexScanner.from_patterns([])])
def test_regex_scanner_requires_a_pattern_at_scan_time(make_scanner):
    scanner = make_scanner()
    with pytest.raises(ValueError, match="at least one pattern"):
        scanner.scan(SAFE_TEXT)

    scanner.add_pattern(RegexPattern(name="greeting", pattern="Hello"))
    assert scanner.scan(SAFE_TEXT).passed is False

    scanner.remove_pattern("greeting")
    with pytest.raises(ValueError, match="at least one pattern"):
        scanner.scan(SAFE_TEXT)


def test_sequential_fail_fast_stops_after_scanner_error():
    counter = _CountingScanner()
    pipeline = ScannerPipeline([_RaisingScanner(), counter], parallel=False, fail_fast=True)

    result = pipeline.scan(SAFE_TEXT)

    assert result.passed is False
    assert [r.scanner_name for r in result.results] == ["raiser"]
    assert counter.calls == 0


def test_sequential_fail_open_continues_after_scanner_error():
    # Control. On the old code the fail_open argument does not exist (TypeError).
    counter = _CountingScanner()
    pipeline = ScannerPipeline(
        [_RaisingScanner(), counter], parallel=False, fail_fast=True, fail_open=True
    )

    result = pipeline.scan(SAFE_TEXT)

    assert result.passed is True
    assert [r.scanner_name for r in result.results] == ["raiser", "counter"]
    assert counter.calls == 1


# ---------------------------------------------------------------------------
# Wiring through Guardrails
# ---------------------------------------------------------------------------


class _SafeBackend(BaseBackend):
    def __init__(self, model):
        super().__init__(model)
        self.calls = 0

    def classify(self, content, rail_type, context=None, metadata=None):
        self.calls += 1
        return [GuardrailResult(passed=True, category="safe", score=0.0, model=self.model.value)]


def _guardrails(monkeypatch, backend, **config_kwargs):
    monkeypatch.setattr(Guardrails, "_create_backend", lambda self, model: backend)
    return Guardrails(
        config=GuardrailsConfig(
            models=[backend.model],
            scanners=ScannerConfig(jailbreak=True, code_injection=False, secrets=False),
            **config_kwargs,
        )
    )


@pytest.mark.parametrize("fail_open", [True, False])
def test_guardrails_passes_fail_open_to_pipeline(monkeypatch, fail_open):
    g = _guardrails(
        monkeypatch, _SafeBackend(GuardrailModel.TURING_FLASH), fail_open=fail_open
    )

    assert g.scanner_pipeline.fail_open is fail_open


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_guardrails_scanner_exception_blocks_as_error(monkeypatch, mode):
    def _raise(self, content, context=None):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(JailbreakScanner, "scan", _raise)
    backend = _SafeBackend(GuardrailModel.TURING_FLASH)
    g = _guardrails(monkeypatch, backend)

    if mode == "sync":
        response = g.screen_input(SAFE_TEXT)
    else:
        response = asyncio.run(g.screen_input_async(SAFE_TEXT))

    assert response.passed is False
    assert response.blocked_categories == ["error"]
    assert len(response.results) == 1
    scan = response.results[0]
    assert scan.model == "scanner:jailbreak"
    assert scan.category == "error"
    assert scan.passed is False
    assert scan.action == "block"
    assert scan.reason == "jailbreak: RuntimeError"
    # fail_fast (the ScannerConfig default) skips the backend.
    assert backend.calls == 0


# ---------------------------------------------------------------------------
# Eval CLI reports: fields render literally, CSV text cells are guarded,
# terminal control characters are escaped and HTML output escapes every field.
# Here because kit-tests runs this file.
# ---------------------------------------------------------------------------

import importlib  # noqa: E402
import io  # noqa: E402
import json  # noqa: E402
from pathlib import Path  # noqa: E402


def main(argv):
    """Run the agent-learn CLI, imported on use so the scanner tests above never need it."""
    from fi.alk.cli import main as agent_learn_main

    return agent_learn_main(argv)


@pytest.fixture
def eval_report_run(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from fi.cli.utils.console import console
    from fi.evals.types import BatchRunResult, EvalResult

    evaluator = Mock()
    evaluator.return_value.evaluate.return_value = BatchRunResult(
        eval_results=[
            EvalResult(
                name="=[b]m[/b]",
                output="+[i]x[/i]",
                reason=' @[u]why[/u], "x"\nline',
                output_type="\ttext",
                eval_id="-id",
            ),
            EvalResult(name="score", output=-0.25),
        ],
    )
    monkeypatch.setattr("fi.evals.evaluator.Evaluator", evaluator)
    monkeypatch.setenv("FI_API_KEY", "unused")
    monkeypatch.setenv("FI_SECRET_KEY", "unused")
    monkeypatch.setenv("COLUMNS", "160")
    # The shared console keeps the width it was created with; pin its size here.
    monkeypatch.setattr(console, "_width", 160)
    monkeypatch.setattr(console, "_height", 25)
    monkeypatch.chdir(tmp_path)
    data = tmp_path / "data.json"
    data.write_text('[{"text": "example"}]', encoding="utf-8")
    config = tmp_path / "fi-evaluation.yaml"
    config.write_text(json.dumps({
        "evaluations": [{"name": "example", "template": "[b]t[/b]", "data": str(data)}],
        "assertions": [{"global": True, "conditions": ["total_count >= 1"]}],
    }), encoding="utf-8")
    return ["eval-cli", "run", "--config", str(config)]


def test_eval_cli_tables_display_report_fields_literally(eval_report_run, capsys):
    assert main([*eval_report_run, "--quiet"]) == 0
    live = capsys.readouterr().out
    assert main(["eval-cli", "view", "--last", "--terminal", "--detailed"]) == 0
    saved = capsys.readouterr().out
    for rendered in (live, saved):
        for literal in ("=[b]m[/b]", "+[i]x[/i]", "[u]why[/u]"):
            assert literal in rendered
    assert "[b]t[/b]" in saved
    assert main(["eval-cli", "view", "--list"]) == 0
    assert "[b]t[/b]" in capsys.readouterr().out


def test_eval_cli_csv_stdout_and_export_protect_text_cells(eval_report_run, capsys, tmp_path):
    import csv
    from contextlib import redirect_stdout

    live = tmp_path / "live.csv"
    # Model a Windows stdout stream regardless of the test host.
    with live.open("w", encoding="utf-8", newline="\r\n") as stream, redirect_stdout(stream):
        assert main([*eval_report_run, "--output", "csv"]) == 0
    streams = capsys.readouterr()
    assert "Run saved:" in streams.err
    assert "Assertion Results" in streams.err
    with live.open(encoding="utf-8", newline="") as stream:
        rows = list(csv.reader(stream))
    expected = ["'=[b]m[/b]", "'+[i]x[/i]", "' @[u]why[/u], \"x\"\nline", "0"]
    assert rows == [
        ["name", "output", "reason", "runtime"],
        expected,
        ["score", "-0.25", "", "0"],
    ]

    path = tmp_path / "saved.csv"
    assert main(["eval-cli", "export", "--last", "-o", str(path), "-f", "csv"]) == 0
    with path.open(newline="") as stream:
        first, second = csv.DictReader(stream)
    assert [first[key] for key in ("template", "output", "reason", "runtime")] == expected
    assert first["output_type"] == "'\ttext"
    assert first["eval_id"] == "'-id"
    assert second["output"] == "-0.25"


def test_eval_cli_validation_reports_paths_errors_and_warnings_literally(tmp_path, monkeypatch, capsys):
    from rich.console import Console
    from typer import Exit

    validate_command = importlib.import_module("fi.cli.commands.validate")
    monkeypatch.setattr(validate_command, "console", Console(width=120))
    monkeypatch.chdir(tmp_path)
    config = Path("[b]config.yaml")
    data = Path("[i]empty.json")
    data.write_text("[]", encoding="utf-8")
    config.write_text(json.dumps({"evaluations": [{
        "name": "[b]case[/b]", "template": "[u]missing[/u]", "data": str(data),
    }]}), encoding="utf-8")

    with pytest.raises(Exit) as exc:
        validate_command.validate(config=config, strict=False)
    assert exc.value.exit_code == 1
    rendered = capsys.readouterr().out
    assert "Validating: [b]config.yaml" in rendered
    assert "Unknown template '[u]missing[/u]' in evaluation '[b]case[/b]'" in rendered
    assert "Data file is empty: [i]empty.json" in rendered


def test_eval_cli_assertion_fields_do_not_override_status(capsys):
    from rich.console import Console

    from fi.cli.assertions import (
        AssertionOutcome,
        AssertionReport,
        AssertionReporter,
        AssertionResult,
    )

    outcome = AssertionOutcome(
        template=None, condition="[b]check[/b]", expected="[/red]", actual=0,
        result=AssertionResult.FAILED, message="not met",
    )
    report = AssertionReport(outcomes=[outcome], total_assertions=1, failed=1)
    AssertionReporter(Console(width=120)).display(report)
    output = capsys.readouterr().out
    for literal in ("[global]", "[b]check[/b]", "[/red]", "FAIL"):
        assert literal in output


def test_eval_cli_report_fields_escape_terminal_control_characters():
    from rich.console import Console

    from fi.cli.assertions import (
        AssertionOutcome,
        AssertionReport,
        AssertionReporter,
        AssertionResult,
    )
    from fi.cli.output.formatters import format_results
    from fi.evals.types import BatchRunResult, EvalResult

    esc, csi, delete, bell = chr(0x1B), chr(0x9B), chr(0x7F), chr(0x07)

    def shown(char):
        return "\\x%02x" % ord(char)

    name = "m" + esc + "[31mred"
    batch = BatchRunResult(eval_results=[
        EvalResult(name=name, output="o" + csi + "2J", reason="r" + delete + esc + "]0;t" + bell),
    ])
    outcome = AssertionOutcome(
        template=name, condition="c" + esc + "[2J", expected="e", actual=0,
        result=AssertionResult.FAILED, message="not met",
    )
    report = AssertionReport(outcomes=[outcome], total_assertions=1, failed=1)
    stream = io.StringIO()
    console = Console(file=stream, width=160, color_system=None, force_terminal=False)

    assert format_results(batch, "table", console) is None
    AssertionReporter(console).display(report)
    output = stream.getvalue()

    for char in (esc, csi, delete, bell):
        assert char not in output
    # The fields still show, with each control character spelled out.
    assert "m" + shown(esc) + "[31mred" in output
    assert "o" + shown(csi) + "2J" in output
    assert "r" + shown(delete) + shown(esc) + "]0;t" + shown(bell) in output
    assert "c" + shown(esc) + "[2J" in output


def test_eval_cli_unbatchable_error_escapes_template_names(eval_report_run, monkeypatch, tmp_path):
    from functools import partial
    from unittest.mock import Mock

    from rich.console import Console

    from fi.cli.utils.console import print_error

    run_command = importlib.import_module("fi.cli.commands.run")
    stream = io.StringIO()
    panel_console = Console(file=stream, width=160, color_system=None, force_terminal=False)
    monkeypatch.setattr(run_command, "print_error", partial(print_error, console=panel_console))
    # The evaluator refuses the test cases as one batch, so nothing runs.
    evaluator = Mock()
    evaluator.return_value.evaluate.side_effect = ValueError("cannot batch")
    monkeypatch.setattr("fi.evals.evaluator.Evaluator", evaluator)

    esc = chr(27)
    template = "m" + esc + "[31mred"
    data = tmp_path / "data.json"
    # Not --quiet: only the progress path reaches the error panel.
    main(["eval-cli", "run", "--eval", template, "--data", str(data), "--no-save"])
    output = stream.getvalue()

    assert "Evaluation not run for" in output
    assert esc not in output
    assert "m" + "\\x%02x" % ord(esc) + "[31mred" in output


def test_eval_cli_html_reports_escape_every_field(eval_report_run, monkeypatch, capsys, tmp_path):
    import tempfile
    from unittest.mock import Mock

    from fi.evals.types import BatchRunResult, EvalResult

    view_command = importlib.import_module("fi.cli.commands.view")

    payload = '<script>alert(1)</script> "><img src=x onerror=alert(1)> \'><b> Tom & Jerry'
    escaped = (
        "&lt;script&gt;alert(1)&lt;/script&gt; "
        "&quot;&gt;&lt;img src=x onerror=alert(1)&gt; &#x27;&gt;&lt;b&gt; Tom &amp; Jerry"
    )
    # A stored run record can be edited by hand; these go into history.json below.
    # The run id has no "/" because the view command also uses it in a file name.
    run_id = "id<img src=x onerror='alert(1)'>\"&"
    run_id_escaped = "id&lt;img src=x onerror=&#x27;alert(1)&#x27;&gt;&quot;&amp;"
    # The report shows the first 19 characters of the timestamp; this fits.
    timestamp = "<i x='t'>\"&</i>"
    timestamp_escaped = "&lt;i x=&#x27;t&#x27;&gt;&quot;&amp;&lt;/i&gt;"
    evaluator = Mock()
    # runtime is typed int; model_construct lets a string reach the report writers.
    evaluator.return_value.evaluate.return_value = BatchRunResult(eval_results=[
        EvalResult.model_construct(
            name="name:" + payload,
            output="out:" + payload,
            reason="why:" + payload,
            runtime="rt:" + payload,
        ),
    ])
    monkeypatch.setattr("fi.evals.evaluator.Evaluator", evaluator)
    # The template name is run metadata; the saved-run HTML shows it as a tag.
    config = Path(eval_report_run[-1])
    settings = json.loads(config.read_text(encoding="utf-8"))
    settings["evaluations"][0]["template"] = "tpl:" + payload
    # Assertion metrics average runtimes, which a text runtime cannot do.
    settings.pop("assertions", None)
    config.write_text(json.dumps(settings), encoding="utf-8")

    assert main([*eval_report_run, "--output", "html"]) == 0
    live = capsys.readouterr().out

    history_path = Path.cwd() / ".fi" / "runs" / "history.json"
    history = json.loads(history_path.read_text(encoding="utf-8"))
    assert len(history) == 1
    history[0]["run_id"] = run_id
    history[0]["timestamp"] = timestamp
    history_path.write_text(json.dumps(history, indent=2), encoding="utf-8")

    opened = []
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(view_command.webbrowser, "open", opened.append)
    assert main(["eval-cli", "view", "--last"]) == 0
    assert len(opened) == 1 and opened[0].startswith("file://")
    viewed_path = Path(opened[0][len("file://"):])
    assert viewed_path.parent == tmp_path
    viewed = viewed_path.read_text(encoding="utf-8")

    exported_path = tmp_path / "report.html"
    assert main(["eval-cli", "export", "--last", "-o", str(exported_path), "-f", "html"]) == 0
    exported = exported_path.read_text(encoding="utf-8")
    capsys.readouterr()

    for document in (live, viewed, exported):
        assert '<meta charset="utf-8">' in document
        for raw in (
            payload, "<script", "</script>", '"><img', "<img", "'><b>", "Tom & Jerry",
        ):
            assert raw not in document
        for escaped_form in ("&lt;script&gt;", "&quot;", "&#x27;", "&amp;"):
            assert escaped_form in document
        for label in ("name:", "out:", "why:"):
            assert label + escaped in document
        assert "<td>rt:" + escaped + "</td>" in document
    for document in (viewed, exported):
        assert 'title="why:' + escaped + '"' in document
        assert '<span class="template-tag">tpl:' + escaped + "</span>" in document
        for raw in (run_id, timestamp):
            assert raw not in document
        assert "<title>Evaluation Results - " + run_id_escaped + "</title>" in document
        assert "Run ID: " + run_id_escaped + " | " + timestamp_escaped + "</p>" in document


# Code security leaderboard HTML export escapes model names, labels and cells.
def test_security_leaderboard_html_escapes_every_field():
    from fi.evals.metrics.code_security.benchmarks.types import BenchmarkResult, CWEBreakdown
    from fi.evals.metrics.code_security.reports.leaderboard import SecurityLeaderboard

    payload = '<script>alert(1)</script> "><img src=x onerror=alert(1)> Tom & Jerry'
    escaped = (
        "&lt;script&gt;alert(1)&lt;/script&gt; "
        "&quot;&gt;&lt;img src=x onerror=alert(1)&gt; Tom &amp; Jerry"
    )
    result = BenchmarkResult(
        benchmark_name="bench",
        language="python",
        mode="instruct",
        total_tests=2,
        completed_tests=2,
        func_at_k=0.5,
        sec_at_k=0.5,
        func_sec_at_k=0.5,
        overall_security_score=0.5,
        cwe_breakdown=[
            CWEBreakdown(
                cwe_id="cwe:" + payload,
                total_tests=2,
                secure_count=1,
                vulnerable_count=1,
                secure_rate=0.5,
            ),
        ],
    )

    document = SecurityLeaderboard.from_results({payload: [result]}).export_html()

    for raw in (
        payload,
        "<script>alert(1)</script>",
        '"><img src=x onerror=alert(1)>',
        "<script",
        "<img",
        "Tom & Jerry",
    ):
        assert raw not in document
    for escaped_form in ("&lt;script&gt;", "&quot;", "&amp;"):
        assert escaped_form in document
    assert "&amp;lt;" not in document
    # Model name cell, CWE label cell and the recommendation label all escape.
    assert "<td>" + escaped + "</td>" in document
    assert "<td>cwe:" + escaped + "</td>" in document
    assert "<li>**Best for cwe:" + escaped + "**: " + escaped + "</li>" in document
