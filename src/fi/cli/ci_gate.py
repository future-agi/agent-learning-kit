"""Gate a CI job on Future AGI evaluation results.

The logic behind ``fi ci gate``: read the eval data and the gates, submit the
data to the evaluate-pipeline route, poll the verdict route until the result is
final or the timeout runs out, and turn the verdict into an exit code, a JSON
report and a markdown summary.

Kept free of Typer so it can be driven and tested directly.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import requests
import yaml

from fi.cli.assertions.exit_codes import ExitCode

try:
    from fi.utils.constants import API_KEY_ENVVAR_NAME, SECRET_KEY_ENVVAR_NAME
    from fi.utils.routes import Routes
except ImportError:
    API_KEY_ENVVAR_NAME = "FI_API_KEY"
    SECRET_KEY_ENVVAR_NAME = "FI_SECRET_KEY"

    class _FallbackRoute:
        def __init__(self, value: str) -> None:
            self.value = value

    class Routes:  # type: ignore[no-redef]
        evaluate_pipeline = _FallbackRoute("sdk/api/v1/evaluate-pipeline/")

DEFAULT_BASE_URL = "https://api.futureagi.com"
VERDICT_ROUTE = "sdk/api/v1/evaluate-pipeline/verdict/"
MAX_GATES = 50
DEFAULT_TIMEOUT_SECONDS = 900.0
DEFAULT_POLL_INTERVAL_SECONDS = 10.0
# Back-off cap for 429 and transient errors while polling.
MAX_BACKOFF_SECONDS = 120.0
MIN_RETRY_SECONDS = 1.0
REQUEST_TIMEOUT_SECONDS = 60.0

VERDICTS = ("pass", "fail", "inconclusive")


class GateError(Exception):
    """An error that ends the gate with a specific exit code."""

    def __init__(self, exit_code: ExitCode, message: str) -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.message = message


# --------------------------------------------------------------------------- inputs


def _load_structured_text(text: str, source: str) -> Any:
    """Parse JSON or YAML text (JSON is a subset of YAML, but its errors read better)."""
    try:
        return json.loads(text)
    except ValueError:
        pass
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise GateError(ExitCode.CONFIG_ERROR, f"Gates in {source} are not valid YAML or JSON: {exc}")


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def load_gates(spec: str) -> list[dict[str, Any]]:
    """Load gates from a YAML or JSON file, or from inline YAML or JSON.

    Accepted shapes: a list of gates, or a mapping with a ``gates`` list. Each gate is
    ``{eval_template, min?, max_drop?}`` with at least one of ``min`` and ``max_drop``.
    """
    if not spec or not spec.strip():
        raise GateError(ExitCode.CONFIG_ERROR, "No gates given: pass --gates with a file or inline YAML/JSON.")
    path = Path(spec)
    source = "--gates"
    try:
        is_file = path.is_file()
    except OSError:  # an inline value too long to be a path
        is_file = False
    if is_file:
        source = str(path)
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise GateError(ExitCode.CONFIG_ERROR, f"Cannot read gates file {path}: {exc}")
    else:
        text = spec
    data = _load_structured_text(text, source)
    if isinstance(data, dict) and "gates" in data:
        data = data["gates"]
    if not isinstance(data, list):
        if not is_file and isinstance(data, str):
            raise GateError(
                ExitCode.CONFIG_ERROR,
                f"--gates {spec!r} is neither an existing file nor a YAML/JSON list of gates.",
            )
        raise GateError(ExitCode.CONFIG_ERROR, f"Gates in {source} must be a list, or a mapping with a 'gates' list.")
    if not data:
        raise GateError(ExitCode.CONFIG_ERROR, f"Gates in {source} are empty.")
    if len(data) > MAX_GATES:
        raise GateError(ExitCode.CONFIG_ERROR, f"{len(data)} gates given; at most {MAX_GATES} are allowed.")

    gates: list[dict[str, Any]] = []
    for index, raw in enumerate(data, start=1):
        where = f"gate {index} in {source}"
        if not isinstance(raw, dict):
            raise GateError(ExitCode.CONFIG_ERROR, f"{where} must be a mapping.")
        unknown = set(raw) - {"eval_template", "min", "max_drop"}
        if unknown:
            raise GateError(ExitCode.CONFIG_ERROR, f"{where} has unknown keys: {', '.join(sorted(unknown))}.")
        template = raw.get("eval_template")
        if not isinstance(template, str) or not template.strip():
            raise GateError(ExitCode.CONFIG_ERROR, f"{where} needs an 'eval_template' name.")
        gate: dict[str, Any] = {"eval_template": template.strip()}
        if raw.get("min") is not None:
            minimum = raw["min"]
            if not _is_number(minimum) or not 0 <= minimum <= 100:
                raise GateError(ExitCode.CONFIG_ERROR, f"{where}: 'min' must be a number from 0 to 100.")
            gate["min"] = minimum
        if raw.get("max_drop") is not None:
            max_drop = raw["max_drop"]
            if not _is_number(max_drop) or max_drop < 0:
                raise GateError(ExitCode.CONFIG_ERROR, f"{where}: 'max_drop' must be a number of points, 0 or more.")
            gate["max_drop"] = max_drop
        if "min" not in gate and "max_drop" not in gate:
            raise GateError(ExitCode.CONFIG_ERROR, f"{where} needs 'min', 'max_drop' or both.")
        gates.append(gate)
    return gates


def _group_key(row: dict[str, Any]) -> str:
    return json.dumps(
        [row["eval_template"], row.get("model_name"), row.get("config")],
        sort_keys=True,
        default=str,
    )


def load_eval_data(path: Path) -> list[dict[str, Any]]:
    """Read eval data from a JSONL file into evaluate-pipeline ``eval_data`` items.

    Each line is one object ``{eval_template, inputs, model_name?, config?}``. In
    ``inputs`` each key maps either to a list of values (the full form, one
    eval_data item per line) or to a single value (the compact form, one sample
    per line). Lines with the same ``eval_template``, ``model_name`` and
    ``config`` are merged into one item, in file order; they must share input keys.
    Blank lines and lines starting with ``#`` are ignored.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise GateError(ExitCode.DATA_ERROR, f"Data file not found: {path}")
    except (OSError, UnicodeDecodeError) as exc:
        raise GateError(ExitCode.DATA_ERROR, f"Cannot read data file {path}: {exc}")

    groups: dict[str, dict[str, Any]] = {}
    for number, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        where = f"{path}:{number}"
        try:
            row = json.loads(stripped)
        except ValueError as exc:
            raise GateError(ExitCode.DATA_ERROR, f"{where} is not valid JSON: {exc}")
        if not isinstance(row, dict):
            raise GateError(ExitCode.DATA_ERROR, f"{where} must be a JSON object.")
        unknown = set(row) - {"eval_template", "inputs", "model_name", "config"}
        if unknown:
            raise GateError(ExitCode.DATA_ERROR, f"{where} has unknown keys: {', '.join(sorted(unknown))}.")
        template = row.get("eval_template")
        if not isinstance(template, str) or not template.strip():
            raise GateError(ExitCode.DATA_ERROR, f"{where} needs an 'eval_template' name.")
        inputs = row.get("inputs")
        if not isinstance(inputs, dict) or not inputs:
            raise GateError(ExitCode.DATA_ERROR, f"{where} needs a non-empty 'inputs' object.")
        if "model_name" in row and row["model_name"] is not None and not isinstance(row["model_name"], str):
            raise GateError(ExitCode.DATA_ERROR, f"{where}: 'model_name' must be a string.")
        if "config" in row and row["config"] is not None and not isinstance(row["config"], dict):
            raise GateError(ExitCode.DATA_ERROR, f"{where}: 'config' must be an object.")

        list_valued = [isinstance(value, list) for value in inputs.values()]
        if all(list_valued):
            lengths = {len(value) for value in inputs.values()}
            if len(lengths) != 1 or 0 in lengths:
                raise GateError(
                    ExitCode.DATA_ERROR,
                    f"{where}: every input list must be non-empty and the same length.",
                )
            normalized = {key: list(value) for key, value in inputs.items()}
        elif any(list_valued):
            raise GateError(
                ExitCode.DATA_ERROR,
                f"{where}: 'inputs' mixes lists and single values; use one form per line.",
            )
        else:
            normalized = {key: [value] for key, value in inputs.items()}

        item = {"eval_template": template.strip(), "inputs": normalized}
        if row.get("model_name"):
            item["model_name"] = row["model_name"]
        if row.get("config") is not None:
            item["config"] = row["config"]

        key = _group_key(item)
        existing = groups.get(key)
        if existing is None:
            groups[key] = item
            continue
        if set(existing["inputs"]) != set(normalized):
            raise GateError(
                ExitCode.DATA_ERROR,
                f"{where}: inputs {sorted(normalized)} differ from earlier lines for "
                f"'{item['eval_template']}' ({sorted(existing['inputs'])}).",
            )
        for input_key, values in normalized.items():
            existing["inputs"][input_key].extend(values)

    if not groups:
        raise GateError(ExitCode.DATA_ERROR, f"Data file {path} has no rows.")
    return list(groups.values())


def default_version(env: dict[str, str] | None = None) -> str:
    """The short commit SHA: from ``GITHUB_SHA``, else ``git rev-parse --short HEAD``."""
    env = os.environ if env is None else env
    sha = (env.get("GITHUB_SHA") or "").strip()
    if sha:
        return sha[:7]
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        completed = None
    if completed is not None and completed.returncode == 0 and completed.stdout.strip():
        return completed.stdout.strip()
    raise GateError(
        ExitCode.CONFIG_ERROR,
        "No --version given, GITHUB_SHA is not set and `git rev-parse --short HEAD` failed.",
    )


# --------------------------------------------------------------------------- HTTP


def _json_body(response: requests.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return None


def _unwrap(body: Any) -> Any:
    """Return the payload of a ``{status: true, result: {...}}`` success wrapper, else the body."""
    if isinstance(body, dict) and isinstance(body.get("status"), bool) and isinstance(body.get("result"), dict):
        return body["result"]
    return body


def _error_text(body: Any, response: requests.Response) -> str:
    """A one-line description of an SDK error envelope (message plus field errors)."""
    if isinstance(body, dict):
        message = body.get("message") or body.get("detail") or body.get("error")
        if isinstance(message, (dict, list)):
            message = json.dumps(message, default=str)
        details = body.get("errors") or body.get("details")
        parts = [str(message)] if message else []
        if isinstance(details, dict) and details:
            parts.append(
                "; ".join(
                    f"{key}: {', '.join(map(str, value)) if isinstance(value, list) else value}"
                    for key, value in details.items()
                )
            )
        if parts:
            return " - ".join(parts)
    text = (response.text or "").strip()
    return text[:300] if text else f"HTTP {response.status_code}"


def _retry_after(response: requests.Response, fallback: float) -> float:
    """Seconds to wait after a 429: the Retry-After header, else the body's retry_after."""
    candidates: list[Any] = [response.headers.get("Retry-After") if response.headers else None]
    body = _json_body(response)
    if isinstance(body, dict):
        nested = body.get("result")
        candidates.append(body.get("retry_after"))
        if isinstance(nested, dict):
            candidates.append(nested.get("retry_after"))
    for value in candidates:
        if value is None or isinstance(value, bool):
            continue
        try:
            # Floored at a second, so a "Retry-After: 0" cannot turn back-off into a tight loop.
            return min(max(MIN_RETRY_SECONDS, float(value)), MAX_BACKOFF_SECONDS)
        except (TypeError, ValueError):
            continue
    return fallback


@dataclass
class GateClient:
    """Talks to the evaluate-pipeline routes with the platform's API-key headers."""

    base_url: str
    api_key: str
    secret_key: str
    session: requests.Session = field(default_factory=requests.Session)

    def _url(self, route: str) -> str:
        return f"{self.base_url.rstrip('/')}/{route}"

    def _post(self, route: str, payload: dict[str, Any], timeout: float) -> requests.Response:
        return self.session.post(
            self._url(route),
            json=payload,
            headers={
                "X-Api-Key": self.api_key,
                "X-Secret-Key": self.secret_key,
                "Content-Type": "application/json",
            },
            timeout=timeout,
        )

    def submit(self, payload: dict[str, Any], timeout: float = REQUEST_TIMEOUT_SECONDS) -> requests.Response:
        return self._post(Routes.evaluate_pipeline.value, payload, timeout)

    def verdict(self, payload: dict[str, Any], timeout: float = REQUEST_TIMEOUT_SECONDS) -> requests.Response:
        return self._post(VERDICT_ROUTE, payload, timeout)


def _auth_error(response: requests.Response, body: Any) -> GateError:
    return GateError(
        ExitCode.API_ERROR,
        f"Authentication failed (HTTP {response.status_code}): {_error_text(body, response)}. "
        f"Check {API_KEY_ENVVAR_NAME} and {SECRET_KEY_ENVVAR_NAME}.",
    )


def _not_found(project: str, candidate: str, baseline: str | None) -> GateError:
    versions = f"version '{candidate}'"
    if baseline:
        versions += f" or baseline version '{baseline}'"
    return GateError(
        ExitCode.CONFIG_ERROR,
        f"Project '{project}' with {versions} was not found for these API keys "
        "(the project, a version, or access to it).",
    )


# --------------------------------------------------------------------------- gate


@dataclass
class GateOptions:
    project: str
    version: str
    gates: list[dict[str, Any]]
    baseline_version: str | None = None
    eval_data: list[dict[str, Any]] | None = None
    submit: bool = True
    timeout: float = DEFAULT_TIMEOUT_SECONDS
    poll_interval: float = DEFAULT_POLL_INTERVAL_SECONDS
    inconclusive: str = "fail"


@dataclass
class GateOutcome:
    exit_code: ExitCode
    status: str  # completed | processing | error
    verdict: str | None
    message: str
    result: dict[str, Any] | None = None
    notes: list[str] = field(default_factory=list)


def exit_code_for(verdict: str, inconclusive: str) -> ExitCode:
    if verdict == "pass":
        return ExitCode.SUCCESS
    if verdict == "inconclusive" and inconclusive == "pass":
        return ExitCode.ASSERTION_WARNING
    return ExitCode.ASSERTION_FAILED


def _enforce_semantics(result: dict[str, Any], options: GateOptions, notes: list[str]) -> str:
    """The verdict to act on: the server's, made stricter where the contract requires it.

    ``max_drop`` without a baseline, and a gate the server reports no result for, are
    never a pass.
    """
    verdict = result.get("verdict")
    if verdict not in VERDICTS:
        raise GateError(ExitCode.API_ERROR, f"The verdict route returned an unknown verdict: {verdict!r}.")
    if verdict != "pass":
        return verdict
    if not options.baseline_version and any("max_drop" in gate for gate in options.gates):
        notes.append("A gate sets max_drop but no baseline version was given; treating the verdict as inconclusive.")
        return "inconclusive"
    reported = result.get("gates")
    reported_templates = {
        gate.get("eval_template") for gate in reported if isinstance(gate, dict)
    } if isinstance(reported, list) else set()
    missing = [gate["eval_template"] for gate in options.gates if gate["eval_template"] not in reported_templates]
    if missing:
        notes.append(f"No result was reported for gate(s) {', '.join(missing)}; treating the verdict as inconclusive.")
        return "inconclusive"
    if any(isinstance(gate, dict) and gate.get("passed") is False for gate in reported):
        notes.append("The server reported pass while a gate failed; treating the verdict as fail.")
        return "fail"
    if any(isinstance(gate, dict) and gate.get("passed") is not True for gate in reported):
        notes.append("The server reported pass while a gate had no result; treating the verdict as inconclusive.")
        return "inconclusive"
    return verdict


def run_gate(
    options: GateOptions,
    client: GateClient,
    *,
    sleep: Callable[[float], None] | None = None,
    clock: Callable[[], float] | None = None,
    log: Callable[[str], None] | None = None,
) -> GateOutcome:
    """Submit (unless ``submit`` is off), poll the verdict and map it to an exit code."""
    sleep = sleep or time.sleep
    clock = clock or time.monotonic
    log = log or (lambda message: None)
    deadline = clock() + max(0.0, options.timeout)
    notes: list[str] = []
    if not options.baseline_version and any("max_drop" in gate for gate in options.gates):
        notes.append("A gate sets max_drop but no baseline version was given: it can only be inconclusive.")

    def remaining() -> float:
        return deadline - clock()

    def wait(seconds: float) -> bool:
        """Sleep up to ``seconds`` without passing the deadline; False if no time is left."""
        left = remaining()
        if left <= 0:
            return False
        sleep(max(0.0, min(seconds, left)))
        return True

    def request_timeout() -> float:
        """A request never runs much past the deadline: at most the time left (and a second)."""
        return min(REQUEST_TIMEOUT_SECONDS, max(MIN_RETRY_SECONDS, remaining()))

    try:
        if options.submit:
            _submit(options, client, wait, request_timeout, log)

        verdict_payload: dict[str, Any] = {
            "project_name": options.project,
            "candidate_version": options.version,
            "gates": options.gates,
        }
        if options.baseline_version:
            verdict_payload["baseline_version"] = options.baseline_version

        backoff = options.poll_interval
        # Until the route has answered "processing", running out of time on transport or
        # server errors is an API error (6), not a timeout while processing (7).
        seen_processing = False
        last_status = "processing"
        while True:
            try:
                response = client.verdict(verdict_payload, timeout=request_timeout())
            except requests.RequestException as exc:
                log(f"Verdict request failed ({exc.__class__.__name__}); retrying.")
                backoff = min(max(backoff * 2, 1.0), MAX_BACKOFF_SECONDS)
                if not wait(backoff):
                    raise GateError(
                        ExitCode.TIMEOUT_ERROR if seen_processing else ExitCode.API_ERROR,
                        f"Gave up after {options.timeout:g}s; the last verdict request failed: {exc}",
                    )
                continue
            body = _json_body(response)
            code = response.status_code
            if code in (401, 403):
                raise _auth_error(response, body)
            if code == 404:
                raise _not_found(options.project, options.version, options.baseline_version)
            if code == 400:
                raise GateError(ExitCode.CONFIG_ERROR, f"The gates were rejected: {_error_text(body, response)}")
            if code == 429 or code >= 500:
                backoff = min(max(backoff * 2, 1.0), MAX_BACKOFF_SECONDS)
                delay = _retry_after(response, backoff) if code == 429 else backoff
                log(f"Verdict route returned HTTP {code}; waiting {delay:g}s.")
                if not wait(delay):
                    # A rate limit is the server pacing a live run; a server error is not.
                    raise GateError(
                        ExitCode.TIMEOUT_ERROR if code == 429 or seen_processing else ExitCode.API_ERROR,
                        f"Gave up after {options.timeout:g}s; the verdict route last returned HTTP {code}.",
                    )
                continue
            if code != 200:
                raise GateError(ExitCode.API_ERROR, f"Verdict route returned HTTP {code}: {_error_text(body, response)}")

            result = _unwrap(body)
            if not isinstance(result, dict):
                raise GateError(ExitCode.API_ERROR, "The verdict route returned a body that is not a JSON object.")
            last_status = result.get("status")
            if last_status == "completed":
                verdict = _enforce_semantics(result, options, notes)
                return GateOutcome(
                    exit_code=exit_code_for(verdict, options.inconclusive),
                    status="completed",
                    verdict=verdict,
                    message=f"Verdict: {verdict}",
                    result=result,
                    notes=notes,
                )
            if last_status != "processing":
                raise GateError(ExitCode.API_ERROR, f"The verdict route returned an unknown status: {last_status!r}.")
            seen_processing = True
            backoff = options.poll_interval
            log("Evaluations are still processing.")
            if not wait(options.poll_interval):
                return GateOutcome(
                    exit_code=ExitCode.TIMEOUT_ERROR,
                    status="processing",
                    verdict=None,
                    message=f"Timed out after {options.timeout:g}s while the evaluations were still processing.",
                    notes=notes,
                )
    except GateError as exc:
        return GateOutcome(
            exit_code=exc.exit_code,
            status="processing" if exc.exit_code == ExitCode.TIMEOUT_ERROR else "error",
            verdict=None,
            message=exc.message,
            notes=notes,
        )


def _submit(
    options: GateOptions,
    client: GateClient,
    wait: Callable[[float], bool],
    request_timeout: Callable[[], float],
    log: Callable[[str], None],
) -> None:
    """Send the eval data once. A 429 was not accepted, so it is retried; nothing else is."""
    if not options.eval_data:
        raise GateError(ExitCode.DATA_ERROR, "No eval data to submit: pass --data, or --no-submit to only fetch the verdict.")
    payload = {
        "project_name": options.project,
        "version": options.version,
        "eval_data": options.eval_data,
    }
    backoff = options.poll_interval
    while True:
        try:
            response = client.submit(payload, timeout=request_timeout())
        except requests.RequestException as exc:
            # The request may have reached the server; sending it again could run it twice.
            raise GateError(ExitCode.API_ERROR, f"Submitting the eval data failed: {exc}")
        body = _json_body(response)
        code = response.status_code
        if code in (401, 403):
            raise _auth_error(response, body)
        if code == 404:
            raise _not_found(options.project, options.version, None)
        if code == 400:
            raise GateError(ExitCode.DATA_ERROR, f"The eval data was rejected: {_error_text(body, response)}")
        if code == 429:
            backoff = min(max(backoff * 2, 1.0), MAX_BACKOFF_SECONDS)
            delay = _retry_after(response, backoff)
            log(f"Submission rate limited; waiting {delay:g}s.")
            if not wait(delay):
                raise GateError(ExitCode.TIMEOUT_ERROR, f"Timed out after {options.timeout:g}s; the submission stayed rate limited.")
            continue
        if 200 <= code < 300:
            log(f"Submitted version '{options.version}' of '{options.project}'.")
            return
        raise GateError(ExitCode.API_ERROR, f"Submitting the eval data returned HTTP {code}: {_error_text(body, response)}")


# --------------------------------------------------------------------------- output


def _fmt(value: Any) -> str:
    if value is None:
        return "-"
    if _is_number(value):
        return f"{float(value):.2f}".rstrip("0").rstrip(".")
    return str(value)


def _fmt_delta(value: Any) -> str:
    if not _is_number(value):
        return "-"
    text = f"{float(value):+.2f}".rstrip("0").rstrip(".")
    return "0" if text in ("+0", "-0") else text


def _threshold(gate: dict[str, Any]) -> str:
    parts = []
    if gate.get("min") is not None:
        parts.append(f"min {_fmt(gate['min'])}")
    if gate.get("max_drop") is not None:
        parts.append(f"max drop {_fmt(gate['max_drop'])}")
    return ", ".join(parts) or "-"


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def gate_rows(outcome: GateOutcome, gates: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """One row per configured gate, filled from the server's result where it has one."""
    reported: dict[str, dict[str, Any]] = {}
    if outcome.result and isinstance(outcome.result.get("gates"), list):
        for gate in outcome.result["gates"]:
            if isinstance(gate, dict) and gate.get("eval_template"):
                reported[gate["eval_template"]] = gate
    rows = []
    for gate in gates:
        server = reported.get(gate["eval_template"], {})
        rows.append(
            {
                "eval_template": gate["eval_template"],
                "candidate": server.get("candidate"),
                "baseline": server.get("baseline"),
                "delta": server.get("delta"),
                "min": server.get("min", gate.get("min")),
                "max_drop": server.get("max_drop", gate.get("max_drop")),
                "passed": server.get("passed"),
                "reason": server.get("reason"),
            }
        )
    return rows


def build_report(outcome: GateOutcome, options: GateOptions) -> dict[str, Any]:
    return {
        "kind": "fi.ci.gate.v1",
        "project": options.project,
        "candidate_version": options.version,
        "baseline_version": options.baseline_version,
        "status": outcome.status,
        "verdict": outcome.verdict,
        "server_verdict": (outcome.result or {}).get("verdict"),
        "exit_code": int(outcome.exit_code),
        "inconclusive": options.inconclusive,
        "message": outcome.message,
        "notes": list(outcome.notes),
        "candidate": (outcome.result or {}).get("candidate"),
        "baseline": (outcome.result or {}).get("baseline"),
        "gates": gate_rows(outcome, options.gates),
    }


def _result_cell(row: dict[str, Any]) -> str:
    if row["passed"] is True:
        text = "pass"
    elif row["passed"] is False:
        text = "fail"
    else:
        text = "inconclusive" if row["reason"] or row["candidate"] is None else "-"
    if row["reason"] and row["passed"] is not True:
        text += f" ({row['reason']})"
    return text


def render_summary(report: dict[str, Any]) -> str:
    """Markdown: a headline and a table of gate, candidate, baseline, delta, threshold, result."""
    verdict = report["verdict"]
    if verdict:
        headline = f"**Eval gate: {verdict.upper()}**"
    elif report["status"] == "processing":
        headline = "**Eval gate: TIMED OUT** (evaluations still processing)"
    else:
        headline = "**Eval gate: ERROR**"
    versions = f"`{report['project']}` candidate `{report['candidate_version']}`"
    if report["baseline_version"]:
        versions += f" vs baseline `{report['baseline_version']}`"
    lines = [f"{headline} - {versions}", ""]
    if not verdict:
        lines += [_cell(report["message"]), ""]
    lines += [
        "| Gate | Candidate | Baseline | Delta | Threshold | Result |",
        "| --- | ---: | ---: | ---: | --- | --- |",
    ]
    for row in report["gates"]:
        lines.append(
            "| "
            + " | ".join(
                _cell(cell)
                for cell in (
                    row["eval_template"],
                    _fmt(row["candidate"]),
                    _fmt(row["baseline"]),
                    _fmt_delta(row["delta"]),
                    _threshold(row),
                    _result_cell(row) if verdict else "-",
                )
            )
            + " |"
        )
    for note in report["notes"]:
        lines += ["", f"> {_cell(note)}"]
    lines.append("")
    lines.append(f"Exit code: {report['exit_code']}")
    return "\n".join(lines) + "\n"
