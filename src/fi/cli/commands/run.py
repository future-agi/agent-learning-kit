"""Run command for executing evaluations."""

import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Optional
from enum import Enum

import typer
from rich.console import Console
from rich.highlighter import RegexHighlighter
from rich.progress import Progress, SpinnerColumn, TextColumn
from rich.text import Text

from fi.cli.config.loader import load_config, load_test_data
from fi.cli.output.formatters import format_results
from fi.cli.output.reporters import ResultReporter
from fi.cli.utils.console import (
    console,
    print_error,
    print_success,
    print_warning,
    terminal_safe,
)
from fi.cli.assertions import (
    AssertionEvaluator,
    AssertionReporter,
    ExitCode,
)


if TYPE_CHECKING:
    from fi.evals.types import EvalResult


def _cli_result(row: Optional["EvalResult"]) -> Optional["EvalResult"]:
    """Keep the reason, but don't display or persist a placeholder as a verdict."""
    if row is not None and row.poll_failure is not None:
        return row.model_copy(update={"output": None})
    return row


class _MarkColours(RegexHighlighter):
    """Colour the mark that starts a progress line; the text after it stays as it is."""

    highlights = [r"^(?P<green>✓)|^(?P<red>✗)"]


class ExecutionModeOption(str, Enum):
    """Execution mode options for CLI."""
    local = "local"
    cloud = "cloud"
    hybrid = "hybrid"


def run(
    config: Optional[Path] = typer.Option(
        None,
        "--config", "-c",
        help="Path to configuration file",
    ),
    eval_template: Optional[str] = typer.Option(
        None,
        "--eval", "-e",
        help="Evaluation template to run (overrides config)",
    ),
    data: Optional[Path] = typer.Option(
        None,
        "--data", "-d",
        help="Path to test data file (overrides config)",
    ),
    output: str = typer.Option(
        "table",
        "--output", "-o",
        help="Output format: table, json, csv, html",
    ),
    parallel: int = typer.Option(
        8,
        "--parallel", "-p",
        help="Number of parallel workers",
    ),
    timeout: int = typer.Option(
        200,
        "--timeout", "-T",
        help="Timeout per evaluation in seconds",
    ),
    model: Optional[str] = typer.Option(
        None,
        "--model", "-m",
        help="Model for LLM-as-judge evaluations",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Validate config without running evaluations",
    ),
    output_file: Optional[Path] = typer.Option(
        None,
        "--output-file", "-O",
        help="Path to save output file",
    ),
    quiet: bool = typer.Option(
        False,
        "--quiet", "-q",
        help="Suppress progress output",
    ),
    no_save: bool = typer.Option(
        False,
        "--no-save",
        help="Don't save run to history (for 'fi view' command)",
    ),
    check_assertions: bool = typer.Option(
        True,
        "--check/--no-check",
        help="Check assertions after evaluation (if configured)",
    ),
    fail_fast: bool = typer.Option(
        False,
        "--fail-fast",
        help="Stop on first assertion failure",
    ),
    strict: bool = typer.Option(
        False,
        "--strict",
        help="Exit with error code on assertion warnings",
    ),
    mode: ExecutionModeOption = typer.Option(
        ExecutionModeOption.cloud,
        "--mode",
        help="Execution mode: local (no API), cloud (API only), or hybrid (auto-route)",
    ),
    local_llm: Optional[str] = typer.Option(
        None,
        "--local-llm",
        help="Local LLM for LLM-based evals (e.g., 'ollama/llama3.2')",
    ),
    offline: bool = typer.Option(
        False,
        "--offline",
        help="Run in offline mode (no cloud API calls)",
    ),
) -> None:
    """
    Run evaluations from config file or CLI arguments.

    Examples:
        fi run                              # Use default config (cloud mode)
        fi run -c custom.yaml               # Use custom config
        fi run -e groundedness -d data.json # Run single evaluation
        fi run -o json > results.json       # Output as JSON
        fi run --mode local                 # Run only local heuristic metrics
        fi run --mode hybrid                # Auto-route between local and cloud
        fi run --local-llm ollama/llama3.2  # Use local LLM for LLM-based evals
        fi run --offline                    # No cloud API calls (implies local mode)
    """
    from fi.evals.evaluator import Evaluator
    from fi.evals.local import HybridEvaluator

    # Keep serialized reports on stdout; progress and diagnostics belong on stderr.
    diagnostics = console if output == "table" else Console(stderr=True)

    # Handle offline mode implications
    effective_mode = mode
    if offline:
        if mode == ExecutionModeOption.cloud:
            effective_mode = ExecutionModeOption.local
            print_warning("Offline mode enabled - switching from cloud to local mode", console=diagnostics)

    # Check for API keys (only required for cloud/hybrid modes)
    api_key = os.environ.get("FI_API_KEY")
    secret_key = os.environ.get("FI_SECRET_KEY")

    if effective_mode != ExecutionModeOption.local and (not api_key or not secret_key):
        if effective_mode == ExecutionModeOption.cloud:
            print_warning(
                "API keys not found in environment.\n"
                "Set FI_API_KEY and FI_SECRET_KEY environment variables.",
                console=diagnostics,
            )
            if not dry_run:
                raise typer.Exit(1)
        elif effective_mode == ExecutionModeOption.hybrid:
            print_warning(
                "API keys not found - hybrid mode will only run local metrics.",
                console=diagnostics,
            )

    # Load configuration or use CLI arguments
    if eval_template and data:
        # CLI-only mode
        test_data = load_test_data(data)
        evaluations = [{"template": eval_template, "data": test_data}]
        defaults = {"timeout": timeout, "parallel_workers": parallel}
    else:
        # Config file mode
        try:
            eval_config = load_config(config)
        except FileNotFoundError as e:
            print_error(str(e), console=diagnostics)
            raise typer.Exit(1)
        except ValueError as e:
            print_error(f"Configuration error: {e}", console=diagnostics)
            raise typer.Exit(1)

        defaults = {
            "timeout": eval_config.get_defaults().timeout,
            "parallel_workers": eval_config.get_defaults().parallel_workers,
            "model": eval_config.get_defaults().model,
        }

        # Override with CLI arguments
        if timeout != 200:
            defaults["timeout"] = timeout
        if parallel != 8:
            defaults["parallel_workers"] = parallel
        if model:
            defaults["model"] = model

        # Build evaluations list
        evaluations = []
        for eval_def in eval_config.evaluations:
            try:
                test_data = load_test_data(eval_def.data)
            except FileNotFoundError:
                print_error(f"Data file not found: {eval_def.data}", console=diagnostics)
                raise typer.Exit(1)

            templates = eval_def.templates or [eval_def.template]
            for template in templates:
                if template:
                    evaluations.append({
                        "name": eval_def.name,
                        "template": template,
                        "data": test_data,
                        "config": eval_def.config,
                    })

    if dry_run:
        print_success(
            f"Configuration valid!\n"
            f"Would run {len(evaluations)} evaluation(s) in {effective_mode.value} mode.",
            console=diagnostics,
        )
        return

    # Initialize local LLM if specified
    llm_instance = None
    if local_llm:
        try:
            from fi.evals.local import LocalLLMFactory
            llm_instance = LocalLLMFactory.from_string(local_llm)
            if not llm_instance.is_available():
                print_warning(
                    f"Local LLM '{local_llm}' is not available. "
                    "Make sure Ollama is running: `ollama serve`",
                    console=diagnostics,
                )
                llm_instance = None
            elif not quiet:
                print_success(f"Local LLM initialized: {local_llm}", console=diagnostics)
        except Exception as e:
            print_warning(f"Failed to initialize local LLM: {e}", console=diagnostics)
            llm_instance = None

    # Initialize evaluator(s) based on mode
    cloud_evaluator = None
    hybrid_evaluator = None

    if effective_mode == ExecutionModeOption.cloud:
        # Pure cloud mode - use standard evaluator
        cloud_evaluator = Evaluator(
            fi_api_key=api_key,
            fi_secret_key=secret_key,
            max_workers=defaults["parallel_workers"],
        )
    elif effective_mode == ExecutionModeOption.local:
        # Pure local mode - use hybrid evaluator in offline mode
        hybrid_evaluator = HybridEvaluator(
            local_llm=llm_instance,
            prefer_local=True,
            fallback_to_cloud=False,
            offline_mode=True,
        )
        if not quiet:
            print_success("Running in local mode (no cloud API calls)", console=diagnostics)
    else:
        # Hybrid mode - use hybrid evaluator with cloud fallback
        if api_key and secret_key:
            cloud_evaluator = Evaluator(
                fi_api_key=api_key,
                fi_secret_key=secret_key,
                max_workers=defaults["parallel_workers"],
            )
        hybrid_evaluator = HybridEvaluator(
            local_llm=llm_instance,
            cloud_evaluator=cloud_evaluator,
            prefer_local=True,
            fallback_to_cloud=not offline,
            offline_mode=offline,
        )
        if not quiet:
            print_success("Running in hybrid mode (auto-routing local/cloud)", console=diagnostics)

    all_results = []
    evaluation_errors: list[str] = []
    local_metrics_run = 0
    cloud_metrics_run = 0
    # Templates whose test cases the evaluator refused to send as one batch.
    # Nothing ran for them, so the run fails instead of passing with no rows.
    unbatchable_templates = []

    def evaluate_in_cloud(template: str, data: Any):
        try:
            return cloud_evaluator.evaluate(
                eval_templates=template,
                inputs=data,
                timeout=defaults["timeout"],
                model_name=defaults.get("model"),
            )
        except (TypeError, ValueError):
            if isinstance(data, list):
                unbatchable_templates.append(template)
            raise

    def _record_failed_evaluation(eval_def: Dict[str, Any], error_msg: str) -> None:
        from fi.evals.types import EvalResult

        evaluation_errors.append(f"{eval_def['template']}: {error_msg}")
        row_count = max(len(eval_def.get("data") or []), 1)
        for _ in range(row_count):
            all_results.append(
                EvalResult(
                    name=eval_def["template"],
                    output=None,
                    reason=error_msg,
                    poll_failure="request_error",
                    runtime=0,
                    error=error_msg,
                )
            )

    # Helper function to run single evaluation
    def run_evaluation(eval_def: Dict[str, Any]) -> None:
        nonlocal local_metrics_run, cloud_metrics_run

        template = eval_def["template"]
        data = eval_def["data"]

        if effective_mode == ExecutionModeOption.cloud:
            # Pure cloud mode
            results = evaluate_in_cloud(template, data)
            all_results.extend(results.eval_results)
            cloud_metrics_run += 1

        elif effective_mode == ExecutionModeOption.local:
            # Pure local mode
            result = hybrid_evaluator.evaluate(
                template=template,
                inputs=data,
                config=eval_def.get("config", {}),
            )
            all_results.extend(result.results.eval_results)
            local_metrics_run += len(result.executed_locally)

        else:
            # Hybrid mode - route based on metric type
            from fi.evals.local import can_run_locally

            if can_run_locally(template) or hybrid_evaluator.can_use_local_llm(template):
                # Run locally
                result = hybrid_evaluator.evaluate(
                    template=template,
                    inputs=data,
                    config=eval_def.get("config", {}),
                )
                all_results.extend(result.results.eval_results)
                local_metrics_run += len(result.executed_locally)
            elif cloud_evaluator:
                # Run in cloud
                results = evaluate_in_cloud(template, data)
                all_results.extend(results.eval_results)
                cloud_metrics_run += 1
            else:
                # No cloud available
                _record_failed_evaluation(
                    eval_def,
                    "Cloud unavailable - cannot run this metric locally",
                )

    # Run every template even if an earlier one failed.
    had_evaluation_error = False
    if not quiet:
        with Progress(
            SpinnerColumn(),
            TextColumn(
                "{task.description}",
                style="progress.description",
                markup=False,
                highlighter=_MarkColours(),
            ),
            console=diagnostics,
        ) as progress:
            for eval_def in evaluations:
                shown_template = terminal_safe(eval_def['template'], multiline=False)
                task = progress.add_task(
                    f"Running {shown_template}...",
                    total=None
                )

                try:
                    run_evaluation(eval_def)
                    progress.update(task, description=f"✓ {shown_template}")
                except Exception as e:
                    had_evaluation_error = True
                    _record_failed_evaluation(eval_def, str(e))
                    shown_error = terminal_safe(e)
                    progress.update(task, description=f"✗ {shown_template}: {shown_error}")
                    diagnostics.print(
                        Text(f"Error running {shown_template}: {shown_error}", style="red")
                    )

                progress.remove_task(task)
    else:
        # No progress display under -q: print each evaluation error to stderr
        # (stdout may carry the report). The report and the saved run get the same
        # failed rows as without -q, and the run fails once all have been tried.
        errors = Console(stderr=True)
        for eval_def in evaluations:
            refused = len(unbatchable_templates)
            try:
                run_evaluation(eval_def)
            except Exception as e:
                had_evaluation_error = True
                _record_failed_evaluation(eval_def, str(e))
                if len(unbatchable_templates) > refused:
                    continue  # Reported once, in the error panel below.
                shown_template = terminal_safe(eval_def["template"], multiline=False)
                errors.print(
                    Text(f"Error running {shown_template}: {terminal_safe(e)}", style="red"),
                    soft_wrap=True,  # One line per error, whatever the width of a log.
                )

    # Show execution summary in hybrid mode
    if not quiet and effective_mode == ExecutionModeOption.hybrid:
        diagnostics.print(
            f"\n[dim]Executed: {local_metrics_run} local, {cloud_metrics_run} cloud[/dim]"
        )

    # Create combined results
    from fi.evals.types import BatchRunResult
    combined_results = BatchRunResult(eval_results=[_cli_result(r) for r in all_results])
    completed = [r for r in all_results if r is not None and r.poll_failure is None]
    had_evaluation_error = had_evaluation_error or len(completed) != len(all_results)

    # Format and display results
    output_path = str(output_file) if output_file else None
    result_str = format_results(combined_results, output, console, output_path)

    # For non-table formats, print the result
    if output != "table" and result_str:
        if output_file:
            print_success(f"Results saved to: {output_file}", console=diagnostics)
        else:
            _write_report_to_stdout(result_str)

    # Print summary for table output
    if output == "table" and not quiet:
        reporter = ResultReporter(console)
        reporter.report_summary(combined_results)

    # A case set that could not be batched produced no rows; fail the run so it
    # is not saved or checked as a pass.
    if unbatchable_templates:
        message = (
            "Evaluation not run for "
            + ", ".join(terminal_safe(t, multiline=False) for t in unbatchable_templates)
            + ": the test cases cannot be sent as one batch. Every test case "
            "needs the same inputs, and each input must be a string in every "
            "case or a list of strings in every case."
        )
        if diagnostics is console:
            print_error(message)  # The shared console is print_error's default.
        else:
            print_error(message, console=diagnostics)  # Keep stdout for the report.
        raise typer.Exit(ExitCode.EVALUATION_ERROR)

    # Save run to history
    if not no_save and all_results:
        from fi.cli.storage import RunHistory

        history = RunHistory()
        templates_used = list(set(e["template"] for e in evaluations))
        config_path_str = str(config) if config else None

        record = history.save_run(
            results=combined_results,
            config_file=config_path_str,
            templates=templates_used,
        )

        if not quiet:
            shown_run_id = terminal_safe(record.run_id, multiline=False)
            diagnostics.print(Text(f"\nRun saved: {shown_run_id}", style="dim"))
            diagnostics.print("[dim]View with: fi view --last[/dim]")

    from fi.cli.assertions.evaluator import is_error_result

    has_evaluation_errors = bool(evaluation_errors) or any(
        is_error_result(r) for r in all_results
    )

    # Check assertions on the verdicts, independently of execution errors.
    assertion_exit = ExitCode.SUCCESS
    if check_assertions and 'eval_config' in dir() and eval_config is not None:
        assertion_config = _build_assertion_config(eval_config, fail_fast)

        if assertion_config.get('assertions') or assertion_config.get('thresholds', {}).get('default_pass_rate'):
            # Convert results to dict format for evaluator
            results_dict = {
                "eval_results": [
                    {
                        "name": r.name,
                        "output": r.output,
                        "reason": r.reason,
                        "runtime": r.runtime,
                        "output_type": r.output_type,
                        "eval_id": r.eval_id,
                        "error": r.error,
                        "status_code": r.status_code,
                        "refusal_code": r.refusal_code,
                        "status": r.status,
                    }
                    for r in completed
                ],
                "expected_templates": [e["template"] for e in evaluations],
            }

            evaluator = AssertionEvaluator(results_dict, assertion_config)
            report = evaluator.evaluate_all()

            # Display assertion report
            if not quiet and report.total_assertions > 0:
                reporter = AssertionReporter(diagnostics)
                diagnostics.print()  # Blank line before assertions
                reporter.display(report)
                reporter.display_summary_line(report)

            # Determine exit code based on assertion results and execution errors
            if report.failed > 0:
                assertion_exit = ExitCode.ASSERTION_FAILED
            elif report.warnings > 0 and strict:
                assertion_exit = ExitCode.ASSERTION_WARNING

    if had_evaluation_error or has_evaluation_errors:
        raise typer.Exit(ExitCode.EVALUATION_ERROR)
    if assertion_exit != ExitCode.SUCCESS:
        raise typer.Exit(assertion_exit)

    if has_evaluation_errors:
        raise typer.Exit(ExitCode.EVALUATION_ERROR)


def _write_report_to_stdout(text: str) -> None:
    """Write a serialized report to stdout as UTF-8, whatever stdout's own encoding is.

    The HTML report declares charset utf-8 and the CSV and JSON reports are read
    as UTF-8, so the bytes go straight to the binary buffer: a cp1252 or ASCII
    stdout (Windows redirect, C locale) neither garbles non-ASCII text nor raises.
    This also skips newline translation, so the CSV writer's CRLF reaches the
    stream unchanged. Streams without a binary buffer only take text.
    """
    if not text.endswith("\n"):
        text += "\n"
    stream = sys.stdout
    binary = getattr(stream, "buffer", None)
    if binary is None:
        stream.write(text)
        stream.flush()
        return
    stream.flush()  # Anything already written through the text layer goes first.
    binary.write(text.encode("utf-8"))
    binary.flush()


def _build_assertion_config(
    eval_config,
    fail_fast: bool = False
) -> Dict[str, Any]:
    """Build assertion config dictionary from FIEvaluationConfig.

    Args:
        eval_config: The loaded FIEvaluationConfig object.
        fail_fast: Whether to enable fail-fast mode.

    Returns:
        Dictionary with 'assertions' and 'thresholds' keys.
    """
    assertion_config: Dict[str, Any] = {
        "assertions": [],
        "thresholds": {}
    }

    # Convert assertion configs
    if eval_config.assertions:
        for assertion in eval_config.assertions:
            assertion_dict = {
                "template": assertion.template,
                "global": assertion.is_global,
                "conditions": assertion.conditions,
                "on_fail": assertion.on_fail,
            }
            assertion_config["assertions"].append(assertion_dict)

    # Convert thresholds config
    if eval_config.thresholds:
        assertion_config["thresholds"] = {
            "default_pass_rate": eval_config.thresholds.default_pass_rate,
            "fail_fast": fail_fast or eval_config.thresholds.fail_fast,
            "overrides": eval_config.thresholds.overrides or {},
        }

    return assertion_config
