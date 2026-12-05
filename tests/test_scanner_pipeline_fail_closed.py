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


# ESC, CSI (0x9B), DEL and BEL: each must reach the terminal spelled out as \xNN.
_CONTROL_CHARS = (chr(0x1B), chr(0x9B), chr(0x7F), chr(0x07))
_ESC, _CSI, _DEL, _BEL = _CONTROL_CHARS


def _spelled(text):
    """``text`` with each of the four control characters written as ``\\xNN``."""
    return "".join("\\x%02x" % ord(ch) if ch in _CONTROL_CHARS else ch for ch in text)


def _assert_controls_escaped(output, *fields):
    """No raw control character in ``output``, and every field shows in spelled-out form."""
    for char in _CONTROL_CHARS:
        assert char not in output
    for field in fields:
        assert any(char in field for char in _CONTROL_CHARS)
        assert _spelled(field) in output


def _take(stream):
    text = stream.getvalue()
    stream.seek(0)
    stream.truncate(0)
    return text


@pytest.fixture
def plain_cli_console(monkeypatch):
    """Send the shared CLI console to a plain, uncoloured buffer and return the buffer.

    The commands and the message panels all print through this one console object (the
    panels bind it as a default argument), so it is pinned rather than replaced.
    """
    from fi.cli.utils.console import console

    stream = io.StringIO()
    monkeypatch.setattr(console, "_file", stream)
    monkeypatch.setattr(console, "_color_system", None)
    monkeypatch.setattr(console, "_force_terminal", False)
    monkeypatch.setattr(console, "_width", 160)
    monkeypatch.setattr(console, "_height", 25)
    return stream


def test_eval_cli_view_escapes_terminal_control_characters(tmp_path, monkeypatch, plain_cli_console):
    monkeypatch.chdir(tmp_path)
    runs = tmp_path / ".fi" / "runs"
    runs.mkdir(parents=True)
    # A stored run can be edited by hand; json.dumps writes the characters as \u escapes.
    run_id = "id" + _ESC + "[2J"
    timestamp = "ts" + _CSI + "1m" + _BEL  # under the 19 characters the views show
    template = "tpl" + _DEL + _ESC + "]0;x" + _BEL
    name, output, reason, runtime = (
        "n" + _ESC + "[31m", "o" + _CSI + "2J", "r" + _DEL + _BEL, "rt" + _ESC + "c",
    )
    results_file = runs / "results.json"
    results_file.write_text(json.dumps({
        "run_id": run_id,
        "timestamp": timestamp,
        "eval_results": [{
            "name": name, "output": output, "reason": reason, "runtime": runtime,
            "output_type": None, "eval_id": None,
        }],
    }), encoding="utf-8")
    (runs / "history.json").write_text(json.dumps([{
        "run_id": run_id,
        "timestamp": timestamp,
        "config_file": None,
        "templates": [template],
        "total_evaluations": 1,
        "successful": 1,
        "failed": 0,
        "pass_rate": None,
        "avg_score": None,
        "results_file": str(results_file),
    }]), encoding="utf-8")

    assert main(["eval-cli", "view", "--list"]) == 0
    _assert_controls_escaped(_take(plain_cli_console), run_id, timestamp, template)

    assert main(["eval-cli", "view", "--last", "--terminal", "--detailed"]) == 0
    _assert_controls_escaped(
        _take(plain_cli_console),
        "Run ID: " + run_id,
        "Timestamp: " + timestamp,
        "Templates: " + template,
        name, output, reason, runtime,
    )

    # The error panel for a run whose results file is gone shows the stored run id.
    results_file.unlink()
    main(["eval-cli", "view", "--last", "--terminal"])
    _assert_controls_escaped(
        _take(plain_cli_console), "Results file not found for run: " + run_id,
    )


def test_eval_cli_run_progress_and_error_lines_escape_terminal_control_characters(
    eval_report_run, plain_cli_console, monkeypatch,
):
    from unittest.mock import Mock

    from rich.console import Console
    from rich.progress import Progress

    from fi.evals.types import BatchRunResult, EvalResult

    run_command = importlib.import_module("fi.cli.commands.run")

    good = "ok" + _ESC + "[1m"
    bad = "t" + _ESC + "[31m" + _CSI + "2J" + _DEL + _BEL
    message = "boom" + _ESC + "]0;x" + _BEL + _CSI
    failure = [RuntimeError]

    def evaluate(eval_templates, **kwargs):
        if eval_templates == bad:
            raise failure[0](message)
        return BatchRunResult(eval_results=[EvalResult(name="ok", output=1.0)])

    evaluator = Mock()
    evaluator.return_value.evaluate.side_effect = evaluate
    monkeypatch.setattr("fi.evals.evaluator.Evaluator", evaluator)
    # json.dumps writes the characters as \u escapes, which YAML reads back.
    config = Path(eval_report_run[-1])
    settings = json.loads(config.read_text(encoding="utf-8"))
    data = settings["evaluations"][0]["data"]
    settings["evaluations"] = [
        {"name": "good", "template": good, "data": data},
        {"name": "bad", "template": bad, "data": data},
    ]
    settings.pop("assertions", None)
    config.write_text(json.dumps(settings), encoding="utf-8")

    # A non-terminal stream never shows the live progress lines, so record them.
    descriptions = []

    class _RecordingProgress(Progress):
        def add_task(self, description, *args, **kwargs):
            descriptions.append(description)
            return super().add_task(description, *args, **kwargs)

        def update(self, task_id, **kwargs):
            if kwargs.get("description") is not None:
                descriptions.append(kwargs["description"])
            return super().update(task_id, **kwargs)

    monkeypatch.setattr(run_command, "Progress", _RecordingProgress)

    main(eval_report_run)
    live = _take(plain_cli_console)
    _assert_controls_escaped(live, "Error running " + bad + ": " + message)
    assert "Run saved:" in live
    _assert_controls_escaped(
        "\n".join(descriptions),
        "Running " + good + "...",
        "✓ " + good,
        "Running " + bad + "...",
        "✗ " + bad + ": " + message,
    )

    # Under -q each evaluation error goes to a separate stderr console.
    errors = io.StringIO()
    monkeypatch.setattr(
        run_command,
        "Console",
        lambda *args, **kwargs: Console(
            file=errors, width=160, color_system=None, force_terminal=False
        ),
    )
    descriptions.clear()
    main([*eval_report_run, "--quiet"])
    _assert_controls_escaped(errors.getvalue(), "Error running " + bad + ": " + message)
    _assert_controls_escaped(_take(plain_cli_console))
    assert descriptions == []

    # Test cases that cannot be batched end the run with an error panel naming the template.
    failure[0] = ValueError
    main(eval_report_run)
    _assert_controls_escaped(_take(plain_cli_console), "Evaluation not run for " + bad)


def test_eval_cli_validate_escapes_terminal_control_characters(
    tmp_path, monkeypatch, plain_cli_console,
):
    from typer import Exit

    validate_command = importlib.import_module("fi.cli.commands.validate")
    monkeypatch.chdir(tmp_path)

    # A missing config file: the path shows in the header and in the error line.
    missing = Path("missing" + _ESC + _CSI + _DEL + _BEL + ".yaml")
    with pytest.raises(Exit) as exc:
        validate_command.validate(config=missing, strict=False)
    assert exc.value.exit_code == 1
    _assert_controls_escaped(
        _take(plain_cli_console),
        "Validating: " + str(missing),
        "not found: " + str(missing),
    )

    name = "case" + _ESC + "[1m"
    template = "tpl" + _CSI + "2J"
    data = "data" + _DEL + _BEL + ".json"
    output_dir = "out" + _ESC + "]0;x" + _BEL
    config = Path("config.yaml")
    # json.dumps writes the characters as \u escapes, which YAML reads back.
    config.write_text(json.dumps({
        "evaluations": [{"name": name, "template": template, "data": data}],
        "output": {"path": output_dir},
    }), encoding="utf-8")
    with pytest.raises(Exit) as exc:
        validate_command.validate(config=config, strict=False)
    assert exc.value.exit_code == 1
    _assert_controls_escaped(
        _take(plain_cli_console),
        "Unknown template '" + template + "' in evaluation '" + name + "'",
        "Data file not found: " + data,
        "Output directory does not exist (will be created): " + output_dir,
    )


def test_eval_cli_message_panels_escape_terminal_control_characters(plain_cli_console):
    from fi.cli.utils.console import print_error, print_info, print_success, print_warning

    for helper in (print_error, print_success, print_warning, print_info):
        message = helper.__name__ + _ESC + "[2J" + _CSI + "1m" + _DEL + _BEL
        helper(message)
        _assert_controls_escaped(_take(plain_cli_console), message)


# The Arabic letter mark, zero-width space/non-joiner/joiner, LRM/RLM, the line and
# paragraph separators, the bidi embeddings and overrides, the word joiner, the bidi
# isolates and the zero-width no-break space. Listed here rather than imported, so a
# code point dropped from the CLI's own set still fails.
_FORMAT_CODES = (
    0x061C, 0x200B, 0x200C, 0x200D, 0x200E, 0x200F, 0x2028, 0x2029, 0x202A, 0x202B,
    0x202C, 0x202D, 0x202E, 0x2060, 0x2066, 0x2067, 0x2068, 0x2069, 0xFEFF,
)
_FORMAT_CHARS = tuple(chr(code) for code in _FORMAT_CODES)


def _spelled_format(text):
    """``text`` with each character of ``_FORMAT_CHARS`` written as ``\\uXXXX``."""
    return "".join("\\u%04x" % ord(ch) if ch in _FORMAT_CHARS else ch for ch in text)


def _assert_format_chars_escaped(output, *fields):
    """No raw format character in ``output``, and every field shows in spelled-out form."""
    for char in _FORMAT_CHARS:
        assert char not in output, "U+%04X" % ord(char)
    for field in fields:
        assert _spelled_format(field) in output


def test_eval_cli_escapes_bidi_separator_and_zero_width_characters(
    tmp_path, monkeypatch, plain_cli_console,
):
    from fi.cli.utils.console import (
        print_error,
        print_info,
        print_success,
        print_warning,
        terminal_safe,
    )

    assert len(set(_FORMAT_CHARS)) == 19
    # Lowercase hex, always four digits.
    assert terminal_safe(chr(0x202E)) == "\\u202e"
    assert terminal_safe(chr(0x2028)) == "\\u2028"
    assert terminal_safe(chr(0x061C)) == "\\u061c"
    assert terminal_safe(chr(0xFEFF)) == "\\ufeff"
    for char in _FORMAT_CHARS:
        for multiline in (True, False):
            shown = terminal_safe("a" + char + "b", multiline=multiline)
            assert char not in shown, "U+%04X" % ord(char)
            assert shown == "a\\u%04xb" % ord(char)
    # Only a newline breaks a line under multiline=True; the separators are escaped.
    line_sep, para_sep = chr(0x2028), chr(0x2029)
    assert terminal_safe("a\n" + line_sep + "b" + para_sep) == "a\n\\u2028b\\u2029"
    assert terminal_safe("a\r\n" + para_sep) == "a\n\\u2029"
    assert terminal_safe("a\n" + line_sep, multiline=False) == "a\\x0a\\u2028"
    # The \xNN escapes are unchanged beside them.
    assert terminal_safe(_ESC + chr(0x202E) + "\r", multiline=False) == "\\x1b\\u202e\\x0d"

    # Three short chunks, so no asserted line comes near the console width and wraps.
    chunks = (
        "".join(_FORMAT_CHARS[:6]), "".join(_FORMAT_CHARS[6:12]), "".join(_FORMAT_CHARS[12:]),
    )

    for helper in (print_error, print_success, print_warning, print_info):
        for chunk in chunks:
            message = helper.__name__ + chunk
            helper(message)
            _assert_format_chars_escaped(_take(plain_cli_console), message)

    # A hand-edited run history: json.dumps writes the characters as \u escapes.
    monkeypatch.chdir(tmp_path)
    runs = tmp_path / ".fi" / "runs"
    runs.mkdir(parents=True)
    run_id = "id" + chunks[0]
    timestamp = "ts" + chunks[1]
    template = "tpl" + chunks[2]
    results_file = runs / "results.json"
    results_file.write_text(json.dumps({
        "run_id": run_id, "timestamp": timestamp, "eval_results": [],
    }), encoding="utf-8")
    (runs / "history.json").write_text(json.dumps([{
        "run_id": run_id,
        "timestamp": timestamp,
        "config_file": None,
        "templates": [template],
        "total_evaluations": 0,
        "successful": 0,
        "failed": 0,
        "pass_rate": None,
        "avg_score": None,
        "results_file": str(results_file),
    }]), encoding="utf-8")

    assert main(["eval-cli", "view", "--last", "--terminal"]) == 0
    output = _take(plain_cli_console)
    _assert_format_chars_escaped(
        output,
        "Run ID: " + run_id,
        "Timestamp: " + timestamp,
        "Templates: " + template,
    )
    for code in _FORMAT_CODES:
        assert "\\u%04x" % code in output

    # The error panel for a run whose results file is gone shows the stored run id.
    results_file.unlink()
    main(["eval-cli", "view", "--last", "--terminal"])
    _assert_format_chars_escaped(
        _take(plain_cli_console), "Results file not found for run: " + run_id,
    )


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
    run_id = "id/../<img src=x onerror='alert(1)'>\"&"
    run_id_escaped = "id/../&lt;img src=x onerror=&#x27;alert(1)&#x27;&gt;&quot;&amp;"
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


def test_eval_cli_view_temp_file_ignores_tampered_run_id(
    eval_report_run, monkeypatch, capsys, tmp_path,
):
    import tempfile

    view_command = importlib.import_module("fi.cli.commands.view")

    assert main([*eval_report_run, "--quiet"]) == 0
    capsys.readouterr()

    # A hand-edited run id with path separators must not leave the temp directory.
    run_id = "../../escape/<b>x</b>/../evil'\"&"
    run_id_escaped = "../../escape/&lt;b&gt;x&lt;/b&gt;/../evil&#x27;&quot;&amp;"
    history_path = Path.cwd() / ".fi" / "runs" / "history.json"
    history = json.loads(history_path.read_text(encoding="utf-8"))
    assert len(history) == 1
    history[0]["run_id"] = run_id
    history_path.write_text(json.dumps(history, indent=2), encoding="utf-8")

    temp_dir = tmp_path / "tmp" / "inner"
    temp_dir.mkdir(parents=True)
    opened = []
    monkeypatch.setattr(tempfile, "tempdir", str(temp_dir))
    monkeypatch.setattr(view_command.webbrowser, "open", opened.append)
    assert main(["eval-cli", "view", "--last"]) == 0
    capsys.readouterr()

    assert len(opened) == 1 and opened[0].startswith("file://")
    viewed_path = Path(opened[0][len("file://"):])
    assert viewed_path.parent == temp_dir
    assert viewed_path.resolve().parent == temp_dir.resolve()
    assert viewed_path.name.startswith("fi-eval-") and viewed_path.name.endswith(".html")
    assert "escape" not in viewed_path.name and "evil" not in viewed_path.name
    assert [p.name for p in temp_dir.iterdir()] == [viewed_path.name]
    assert not (tmp_path / "escape").exists() and not (tmp_path / "tmp" / "escape").exists()

    viewed = viewed_path.read_text(encoding="utf-8")
    assert run_id not in viewed and "<b>x</b>" not in viewed
    assert "<title>Evaluation Results - " + run_id_escaped + "</title>" in viewed
    assert "Run ID: " + run_id_escaped + " | " in viewed


# Eval CLI reports are UTF-8 whatever the locale or stdout encoding. 'é' is in cp1252;
# the CJK characters and the arrow are in neither ASCII nor cp1252.
_NON_ASCII = "café 漢字 →"


@pytest.fixture
def non_ascii_eval_run(eval_report_run, monkeypatch):
    """``eval_report_run`` with non-ASCII text in every result field and the template."""
    from unittest.mock import Mock

    from fi.evals.types import BatchRunResult, EvalResult

    evaluator = Mock()
    evaluator.return_value.evaluate.return_value = BatchRunResult(eval_results=[
        EvalResult(name="name " + _NON_ASCII, output="out " + _NON_ASCII, reason="why " + _NON_ASCII),
        # A score under 0.5 is a JUnit failure, so the reason reaches a <failure> element.
        EvalResult(name="score " + _NON_ASCII, output=0.25, reason="low " + _NON_ASCII),
    ])
    monkeypatch.setattr("fi.evals.evaluator.Evaluator", evaluator)
    config = Path(eval_report_run[-1])
    settings = json.loads(config.read_text(encoding="utf-8"))
    # json.dumps writes the characters as \u escapes, which YAML reads back.
    settings["evaluations"][0]["template"] = "tpl " + _NON_ASCII
    config.write_text(json.dumps(settings), encoding="utf-8")
    return eval_report_run


_NON_ASCII_CSV_ROWS = [
    ["name", "output", "reason", "runtime"],
    ["name " + _NON_ASCII, "out " + _NON_ASCII, "why " + _NON_ASCII, "0"],
    ["score " + _NON_ASCII, "0.25", "low " + _NON_ASCII, "0"],
]


def _non_utf8_locale_open(monkeypatch, *modules):
    """Make ``open`` in ``modules`` behave as under a non-UTF-8 Windows locale.

    A text-mode write that names no encoding gets ASCII, and one that names no
    newline gets CRLF translation. Calls that pass both are unchanged. ``locale``
    is not patched: which hook ``open`` consults differs between Python versions.
    """
    import builtins

    def locale_open(file, mode="r", *args, **kwargs):
        if not args and "b" not in mode and any(flag in mode for flag in "wax"):
            kwargs.setdefault("encoding", "ascii")
            kwargs.setdefault("newline", "\r\n")
        return builtins.open(file, mode, *args, **kwargs)

    for module in modules:
        monkeypatch.setattr(module, "open", locale_open, raising=False)


@pytest.mark.parametrize("encoding", ["ascii", "cp1252"])
@pytest.mark.parametrize("fmt", ["html", "csv"])
def test_eval_cli_stdout_reports_are_utf8_on_non_utf8_stdout(
    non_ascii_eval_run, capsys, encoding, fmt,
):
    import csv
    from contextlib import redirect_stdout

    # A redirected Windows console or a C-locale terminal: stdout is not UTF-8.
    raw = io.BytesIO()
    stdout = io.TextIOWrapper(raw, encoding=encoding, errors="strict")
    with redirect_stdout(stdout):
        assert main([*non_ascii_eval_run, "--output", fmt]) == 0
    stdout.flush()
    data = raw.getvalue()
    assert "agent-learn eval-cli:" not in capsys.readouterr().err

    text = data.decode("utf-8")  # strict: cp1252 bytes for 'é' would raise here
    if fmt == "html":
        assert '<meta charset="utf-8">' in text
        for field in ("name ", "out ", "why ", "score ", "low "):
            assert field + _NON_ASCII in text
    else:
        assert b"\r\r\n" not in data
        assert list(csv.reader(io.StringIO(text, newline=""))) == _NON_ASCII_CSV_ROWS


def test_eval_cli_run_output_files_are_utf8_under_non_utf8_locale(
    non_ascii_eval_run, monkeypatch, capsys, tmp_path,
):
    import csv

    _non_utf8_locale_open(monkeypatch, importlib.import_module("fi.cli.output.formatters"))

    live_csv = tmp_path / "live.csv"
    assert main([*non_ascii_eval_run, "--output", "csv", "-O", str(live_csv), "--no-save"]) == 0
    data = live_csv.read_bytes()
    # The CSV writer's own CRLF must not be translated again.
    assert b"\r\r\n" not in data
    assert list(csv.reader(io.StringIO(data.decode("utf-8"), newline=""))) == _NON_ASCII_CSV_ROWS

    live_html = tmp_path / "live.html"
    assert main([*non_ascii_eval_run, "--output", "html", "-O", str(live_html), "--no-save"]) == 0
    document = live_html.read_bytes().decode("utf-8")
    assert '<meta charset="utf-8">' in document
    for field in ("name ", "out ", "why ", "score ", "low "):
        assert field + _NON_ASCII in document
    capsys.readouterr()


def test_eval_cli_export_and_view_files_are_utf8_under_non_utf8_locale(
    non_ascii_eval_run, monkeypatch, capsys, tmp_path,
):
    import csv
    import tempfile
    import xml.etree.ElementTree as ET

    view_command = importlib.import_module("fi.cli.commands.view")
    assert main([*non_ascii_eval_run, "--quiet"]) == 0
    _non_utf8_locale_open(monkeypatch, importlib.import_module("fi.cli.commands.export"))

    exported = {}
    for fmt, suffix in (("csv", "csv"), ("junit", "xml"), ("json", "json"), ("html", "html")):
        path = tmp_path / ("saved." + suffix)
        assert main(["eval-cli", "export", "--last", "-o", str(path), "-f", fmt]) == 0
        exported[fmt] = path.read_bytes()

    with io.StringIO(exported["csv"].decode("utf-8"), newline="") as stream:
        first, second = csv.DictReader(stream)
    assert [first[key] for key in ("template", "output", "reason")] == [
        "name " + _NON_ASCII, "out " + _NON_ASCII, "why " + _NON_ASCII,
    ]
    assert [second["template"], second["reason"]] == ["score " + _NON_ASCII, "low " + _NON_ASCII]

    junit = exported["junit"]
    assert b'encoding="UTF-8"' in junit.splitlines()[0]
    root = ET.fromstring(junit)
    cases = {case.get("name"): case for case in root.iter("testcase")}
    assert set(cases) == {"name " + _NON_ASCII, "score " + _NON_ASCII}
    failure = cases["score " + _NON_ASCII].find("failure")
    assert failure is not None and failure.text == "low " + _NON_ASCII

    saved = json.loads(exported["json"].decode("utf-8"))
    assert [r["reason"] for r in saved["eval_results"]] == ["why " + _NON_ASCII, "low " + _NON_ASCII]
    assert saved["templates"] == ["tpl " + _NON_ASCII]

    opened = []
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(view_command.webbrowser, "open", opened.append)
    assert main(["eval-cli", "view", "--last"]) == 0
    assert len(opened) == 1 and opened[0].startswith("file://")
    viewed = Path(opened[0][len("file://"):]).read_bytes().decode("utf-8")

    for document in (exported["html"].decode("utf-8"), viewed):
        assert '<meta charset="utf-8">' in document
        for field in ("name ", "out ", "why ", "score ", "low ", "tpl "):
            assert field + _NON_ASCII in document
    capsys.readouterr()


def _leaderboard_with_labels(model_name, cwe_id="cwe-79"):
    from fi.evals.metrics.code_security.benchmarks.types import BenchmarkResult, CWEBreakdown
    from fi.evals.metrics.code_security.reports.leaderboard import SecurityLeaderboard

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
                cwe_id=cwe_id,
                total_tests=2,
                secure_count=1,
                vulnerable_count=1,
                secure_rate=0.5,
            ),
        ],
    )

    return SecurityLeaderboard.from_results({model_name: [result]})


def test_code_leaderboard_markdown_keeps_labels_in_their_cells():
    board = _leaderboard_with_labels(r"M\|A&B", "CWE---A|B")
    lines = board.export_markdown().splitlines()
    assert r"| 1 | M\\\|A&B | 50.0% | 50.0% | 50.0% |" in lines
    assert r"| CWE---A\|B | M\\\|A&B | 50.0% |" in lines


def test_code_leaderboard_html_keeps_labels_in_their_cells():
    import re

    board = _leaderboard_with_labels(r"M\|A&B", "CWE---A|B")
    document = board.export_html()
    rows = [re.findall(r"<td>([^<]*)</td>", row) for row in document.split("</tr>")]
    assert ["1", r"M\|A&amp;B", "50.0%", "50.0%", "50.0%"] in rows
    assert ["CWE---A|B", r"M\|A&amp;B", "50.0%"] in rows
    assert "|------|-------|--------|-------|------------|" not in document
    assert "|-----|------------|-----------|" not in document


# Code leaderboard HTML export escapes model names, labels and cells.
def test_code_leaderboard_html_escapes_every_field(tmp_path):
    non_ascii = "— 漢"  # em dash, CJK character
    payload = (
        '<script>alert(1)</script> "><img src=x onerror=alert(1)> Tom & Jerry '
        + non_ascii
    )
    escaped = (
        "&lt;script&gt;alert(1)&lt;/script&gt; "
        "&quot;&gt;&lt;img src=x onerror=alert(1)&gt; Tom &amp; Jerry "
        + non_ascii
    )
    document = _leaderboard_with_labels(payload, "cwe:" + payload).export_html()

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

    # Non-ASCII survives a UTF-8 file round-trip unescaped. export_html returns
    # a str; the leaderboard has no file writer, so the test writes it here.
    written = tmp_path / "leaderboard.html"
    written.write_text(document, encoding="utf-8")
    decoded = written.read_bytes().decode("utf-8", errors="strict")
    assert decoded == document
    for char in ("—", "漢"):
        assert char in decoded
        assert "&#%d;" % ord(char) not in decoded
        assert "&#x%x;" % ord(char) not in decoded
    assert "<td>" + escaped + "</td>" in decoded
    assert '<meta charset="utf-8">' in decoded

    # A line break in a model name or CWE id must not start a new Markdown
    # line, so it can never forge a heading or split a table row.
    def render(model_name, cwe_id="cwe-79"):
        board = _leaderboard_with_labels(model_name, cwe_id)
        return board.export_html(), board.export_markdown()

    clean_document, clean_markdown = render("m")
    assert clean_document.count("<h1>") == 1
    newline_document, _ = render("m\n# <b>x</b>")
    assert newline_document.count("<h1>") == clean_document.count("<h1>")
    assert "<td>m # &lt;b&gt;x&lt;/b&gt;</td>" in newline_document
    assert '<meta charset="utf-8">' in newline_document
    assert "<b>" not in newline_document
    assert "</b>" not in newline_document
    assert "&lt;b&gt;x&lt;/b&gt;" in newline_document
    assert newline_document.count("<title>") == 1
    assert "<title>AI Code Security Leaderboard</title>" in newline_document
    heading_lines = [
        line for line in newline_document.split("\n")
        if "<h1>" in line or "</h1>" in line
    ]
    assert heading_lines[0] == "<h1>AI Code Security Leaderboard</h1>"
    for line in heading_lines:
        assert line.startswith("<h1>") and line.endswith("</h1>")
        inner = line[len("<h1>"):-len("</h1>")]
        assert "<" not in inner and ">" not in inner

    # Every boundary str.splitlines() honours collapses to one space.
    line_breaks = (
        "\n", "\r", "\r\n", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85",
        chr(0x2028), chr(0x2029),
    )
    for line_break in line_breaks:
        broken_document, broken_markdown = render(
            "m" + line_break + "# <b>x</b>", cwe_id="cwe" + line_break + "# 79",
        )
        assert broken_document.count("<h1>") == 1, repr(line_break)
        assert "<td>m # &lt;b&gt;x&lt;/b&gt;</td>" in broken_document, repr(line_break)
        assert "<td>cwe # 79</td>" in broken_document, repr(line_break)
        assert len(broken_markdown.splitlines()) == len(clean_markdown.splitlines()), (
            repr(line_break)
        )
