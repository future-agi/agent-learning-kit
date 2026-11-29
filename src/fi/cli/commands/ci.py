"""``fi ci``: commands for CI/CD pipelines."""
# ruff: noqa: B008 - Typer declares options as argument defaults.

from __future__ import annotations

import json
import os
from pathlib import Path

import typer
from typer.core import TyperCommand

from fi.cli.assertions.exit_codes import ExitCode
from fi.cli.ci_gate import (
    DEFAULT_BASE_URL,
    DEFAULT_POLL_INTERVAL_SECONDS,
    DEFAULT_TIMEOUT_SECONDS,
    GateClient,
    GateError,
    GateOptions,
    GateOutcome,
    build_report,
    default_version,
    load_eval_data,
    load_gates,
    render_summary,
    run_gate,
)
from fi.utils.constants import API_KEY_ENVVAR_NAME, SECRET_KEY_ENVVAR_NAME

ci_app = typer.Typer(
    name="ci",
    help="CI/CD commands: gate a pipeline on evaluation results.",
    no_args_is_help=True,
)


def _log(message: str) -> None:
    typer.echo(message, err=True)


def _write(path: Path | None, text: str, what: str) -> None:
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    except OSError as exc:
        _log(f"Could not write the {what} to {path}: {exc}")


class GateCommand(TyperCommand):
    """A missing or malformed option is a config error (exit 4), not a failed gate (exit 2)."""

    def make_context(self, info_name, args, parent=None, **extra):  # type: ignore[no-untyped-def]
        try:
            return super().make_context(info_name, args, parent=parent, **extra)
        except Exception as exc:
            # Matched by name: Typer may ship its own copy of Click's exception classes.
            if any(cls.__name__ == "UsageError" for cls in type(exc).__mro__):
                exc.exit_code = int(ExitCode.CONFIG_ERROR)  # type: ignore[attr-defined]
            raise


@ci_app.command("gate", cls=GateCommand)
def gate(
    project: str = typer.Option(..., "--project", help="Project name on Future AGI."),
    version: str | None = typer.Option(
        None,
        "--version",
        help="Candidate version. Default: the short commit SHA from GITHUB_SHA, else `git rev-parse --short HEAD`.",
    ),
    baseline_version: str | None = typer.Option(
        None, "--baseline-version", help="Version to compare against; required by max_drop gates."
    ),
    data: Path | None = typer.Option(
        None,
        "--data",
        help="JSONL eval data: one {eval_template, inputs, model_name?, config?} object per line.",
    ),
    gates: str = typer.Option(
        ...,
        "--gates",
        help="Gates as a YAML/JSON file, or inline YAML/JSON: [{eval_template, min?, max_drop?}].",
    ),
    timeout: float = typer.Option(
        DEFAULT_TIMEOUT_SECONDS, "--timeout", min=0, help="Seconds to wait for the verdict."
    ),
    poll_interval: float = typer.Option(
        DEFAULT_POLL_INTERVAL_SECONDS, "--poll-interval", min=0.1, help="Seconds between verdict polls."
    ),
    inconclusive: str = typer.Option(
        "fail",
        "--inconclusive",
        help="How an inconclusive verdict exits: fail (exit 2) or pass (exit 3).",
    ),
    report: Path | None = typer.Option(None, "--report", help="Write a JSON report here."),
    summary: Path | None = typer.Option(None, "--summary", help="Write a markdown summary here."),
    no_submit: bool = typer.Option(
        False, "--no-submit", help="Do not submit data; only fetch the verdict for an existing version."
    ),
    base_url: str | None = typer.Option(
        None, "--base-url", help=f"Platform URL. Default: FI_BASE_URL, else {DEFAULT_BASE_URL}."
    ),
) -> None:
    """
    Submit eval data for a version and gate on the verdict.

    Exit codes: 0 pass, 2 gate failed (or inconclusive with --inconclusive fail),
    3 inconclusive with --inconclusive pass, 4 config error, 5 data error,
    6 API or authentication error, 7 timed out while still processing.

    Examples:
        fi ci gate --project my-agent --data evals.jsonl --gates gates.yaml
        fi ci gate --project my-agent --no-submit --version abc1234 \\
            --baseline-version 9f8e7d6 --gates '[{eval_template: toxicity, max_drop: 2}]'
    """
    options: GateOptions | None = None
    resolved_version = version or ""
    try:
        if inconclusive not in ("fail", "pass"):
            raise GateError(ExitCode.CONFIG_ERROR, "--inconclusive must be 'fail' or 'pass'.")
        if not project.strip():
            raise GateError(ExitCode.CONFIG_ERROR, "--project must not be empty.")
        gate_list = load_gates(gates)
        resolved_version = (version or "").strip() or default_version()
        eval_data = None
        if not no_submit:
            if data is None:
                raise GateError(
                    ExitCode.CONFIG_ERROR,
                    "Pass --data with the eval data to submit, or --no-submit to only fetch the verdict.",
                )
            eval_data = load_eval_data(data)
        options = GateOptions(
            project=project.strip(),
            version=resolved_version,
            gates=gate_list,
            baseline_version=(baseline_version or "").strip() or None,
            eval_data=eval_data,
            submit=not no_submit,
            timeout=timeout,
            poll_interval=poll_interval,
            inconclusive=inconclusive,
        )
        api_key = os.environ.get(API_KEY_ENVVAR_NAME)
        secret_key = os.environ.get(SECRET_KEY_ENVVAR_NAME)
        if not api_key or not secret_key:
            raise GateError(
                ExitCode.API_ERROR,
                f"Set {API_KEY_ENVVAR_NAME} and {SECRET_KEY_ENVVAR_NAME} to authenticate.",
            )
        client = GateClient(
            base_url=(base_url or os.environ.get("FI_BASE_URL") or DEFAULT_BASE_URL),
            api_key=api_key,
            secret_key=secret_key,
        )
        outcome = run_gate(options, client, log=_log)
    except GateError as exc:
        outcome = GateOutcome(exit_code=exc.exit_code, status="error", verdict=None, message=exc.message)

    if options is None:
        options = GateOptions(
            project=project,
            version=resolved_version,
            gates=[],
            baseline_version=baseline_version,
            inconclusive=inconclusive,
        )
    payload = build_report(outcome, options)
    markdown = render_summary(payload)
    _write(report, json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n", "report")
    _write(summary, markdown, "summary")
    for note in outcome.notes:
        _log(note)
    if outcome.verdict is None:
        _log(f"Error: {outcome.message}")
    typer.echo(markdown)
    raise typer.Exit(int(outcome.exit_code))
