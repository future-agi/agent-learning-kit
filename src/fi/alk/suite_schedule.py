"""Recurring schedule registry, run history, regression alerts, and CI workflow recipes for suites."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Union

AGENT_LEARNING_SUITE_SCHEDULE_KIND = "agent-learning.suite-schedule.v1"

CADENCE_CRON_MAP: Dict[str, str] = {
    "hourly": "0 * * * *",
    "daily": "0 6 * * *",
    "weekly": "0 6 * * 1",
}


def _now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _default_store_path(store_path: Optional[Union[str, Path]] = None) -> Path:
    if store_path is not None:
        return Path(store_path).expanduser().resolve()
    return (Path.cwd() / ".agent-learn" / "suite-schedules.json").resolve()


def _load_store(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {"version": 1, "schedules": {}}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("schedules"), dict):
        raise ValueError(f"Invalid schedule store format: {path}")
    return data


def _save_store(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def create_schedule(
    suite_path: Union[str, Path],
    *,
    name: Optional[str] = None,
    cadence: str = "daily",
    cron: Optional[str] = None,
    fail_under: Optional[float] = None,
    regression_drop_threshold: float = 0.05,
    store_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Create and persist a recurring suite schedule."""
    resolved_suite = str(Path(suite_path).expanduser().resolve())
    cadence_key = cadence.strip().lower()
    if cron is None:
        if cadence_key not in CADENCE_CRON_MAP:
            raise ValueError(
                f"Unsupported cadence {cadence!r}; expected one of {sorted(CADENCE_CRON_MAP)} or pass --cron."
            )
        cron_expr = CADENCE_CRON_MAP[cadence_key]
    else:
        parts = cron.strip().split()
        if len(parts) != 5:
            raise ValueError(
                f"Cron expression must have 5 space-separated fields, got {cron!r}."
            )
        cron_expr = " ".join(parts)

    if fail_under is not None and not (0.0 <= fail_under <= 1.0):
        raise ValueError(f"fail_under must be between 0.0 and 1.0, got {fail_under!r}.")
    if regression_drop_threshold < 0.0 or regression_drop_threshold > 1.0:
        raise ValueError(
            f"regression_drop_threshold must be between 0.0 and 1.0, got {regression_drop_threshold!r}."
        )

    store_file = _default_store_path(store_path)
    store = _load_store(store_file)
    schedule_id = f"sched-{uuid.uuid4().hex[:10]}"
    now = _now_iso()
    record: Dict[str, Any] = {
        "id": schedule_id,
        "name": name or Path(resolved_suite).stem,
        "suite_path": resolved_suite,
        "cadence": cadence_key if cron is None else "custom",
        "cron": cron_expr,
        "status": "active",
        "fail_under": fail_under,
        "regression_drop_threshold": regression_drop_threshold,
        "created_at": now,
        "updated_at": now,
        "history": [],
    }
    store["schedules"][schedule_id] = record
    _save_store(store_file, store)
    return record


def list_schedules(
    store_path: Optional[Union[str, Path]] = None,
) -> List[Dict[str, Any]]:
    """Return all schedules ordered by creation timestamp."""
    store = _load_store(_default_store_path(store_path))
    items = list(store["schedules"].values())
    items.sort(key=lambda r: (r.get("created_at", ""), r.get("id", "")))
    return items


def get_schedule(
    schedule_id: str, store_path: Optional[Union[str, Path]] = None
) -> Dict[str, Any]:
    store = _load_store(_default_store_path(store_path))
    record = store["schedules"].get(schedule_id)
    if record is None:
        raise KeyError(f"Schedule not found: {schedule_id}")
    return record


def set_schedule_status(
    schedule_id: str,
    status: str,
    store_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    if status not in {"active", "paused"}:
        raise ValueError(f"Invalid schedule status: {status!r}")
    store_file = _default_store_path(store_path)
    store = _load_store(store_file)
    record = store["schedules"].get(schedule_id)
    if record is None:
        raise KeyError(f"Schedule not found: {schedule_id}")
    record["status"] = status
    record["updated_at"] = _now_iso()
    _save_store(store_file, store)
    return record


def delete_schedule(
    schedule_id: str, store_path: Optional[Union[str, Path]] = None
) -> Dict[str, Any]:
    store_file = _default_store_path(store_path)
    store = _load_store(store_file)
    record = store["schedules"].pop(schedule_id, None)
    if record is None:
        raise KeyError(f"Schedule not found: {schedule_id}")
    _save_store(store_file, store)
    return {"deleted": True, "id": schedule_id, "name": record.get("name")}


def record_schedule_run(
    schedule_id: str,
    *,
    pass_rate: float,
    exit_code: int,
    artifact_path: Optional[str] = None,
    summary: Optional[Mapping[str, Any]] = None,
    store_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Append a run result to a schedule's history and compute regression alerts."""
    store_file = _default_store_path(store_path)
    store = _load_store(store_file)
    record = store["schedules"].get(schedule_id)
    if record is None:
        raise KeyError(f"Schedule not found: {schedule_id}")

    history: List[Dict[str, Any]] = list(record.get("history") or [])
    previous_pass_rate: Optional[float] = None
    for prev in reversed(history):
        if isinstance(prev.get("pass_rate"), (int, float)):
            previous_pass_rate = float(prev["pass_rate"])
            break

    reasons: List[str] = []
    fail_under = record.get("fail_under")
    if fail_under is not None and pass_rate < float(fail_under):
        reasons.append(
            f"pass_rate {pass_rate:.4f} below fail_under {float(fail_under):.4f}"
        )
    drop_limit = float(record.get("regression_drop_threshold", 0.05))
    if (
        previous_pass_rate is not None
        and (previous_pass_rate - pass_rate) > drop_limit + 1e-9
    ):
        reasons.append(
            f"pass_rate dropped by {previous_pass_rate - pass_rate:.4f} "
            f"(from {previous_pass_rate:.4f} to {pass_rate:.4f}, limit {drop_limit:.4f})"
        )
    if exit_code != 0 and not reasons:
        reasons.append(f"suite exited with status {exit_code}")

    run_entry: Dict[str, Any] = {
        "run_id": f"srun-{uuid.uuid4().hex[:10]}",
        "executed_at": _now_iso(),
        "pass_rate": round(float(pass_rate), 4),
        "previous_pass_rate": round(previous_pass_rate, 4)
        if previous_pass_rate is not None
        else None,
        "exit_code": int(exit_code),
        "artifact_path": artifact_path,
        "regression_alert": bool(reasons),
        "alert_reasons": reasons,
        "summary": dict(summary) if isinstance(summary, Mapping) else {},
    }
    history.append(run_entry)
    record["history"] = history
    record["last_run_at"] = run_entry["executed_at"]
    record["last_regression_alert"] = run_entry["regression_alert"]
    record["updated_at"] = run_entry["executed_at"]
    _save_store(store_file, store)
    return run_entry


def list_schedule_history(
    schedule_id: str,
    store_path: Optional[Union[str, Path]] = None,
) -> List[Dict[str, Any]]:
    return list(get_schedule(schedule_id, store_path=store_path).get("history") or [])


def render_scheduled_ci_workflow(
    *,
    mode: str = "fagi-sim",
    cron: str = "0 6 * * *",
    cli_version: str = "0.3.1",
    suite_path: str = "manifests/suite.json",
    fail_under: float = 0.9,
    trials: int = 3,
    wait_timeout: str = "45m",
) -> str:
    """Render a version-pinned GitHub Actions scheduled workflow with failure reporting and limits."""
    parts = cron.strip().split()
    if len(parts) != 5:
        raise ValueError(f"Cron expression must have 5 fields, got {cron!r}.")
    cron_clean = " ".join(parts)

    if mode == "alk-suite":
        return f"""name: Scheduled Agent Learning Suite

on:
  schedule:
    - cron: "{cron_clean}"
  workflow_dispatch:

permissions:
  contents: read

concurrency:
  group: scheduled-alk-suite-${{{{ github.ref }}}}
  cancel-in-progress: false

jobs:
  suite:
    runs-on: ubuntu-latest
    timeout-minutes: 60
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - name: Install pinned Agent Learning Kit
        run: python -m pip install "agent-learning-kit==0.3.8"
      - name: Run scheduled suite with pass-rate gate
        id: suite
        run: |
          set -euo pipefail
          agent-learn suite "{suite_path}" \\
            --threshold {fail_under} \\
            --output suite-result.json \\
            --junit suite-result.junit.xml \\
            --markdown suite-result.md
      - name: Publish failure summary and artifacts
        if: always()
        uses: actions/upload-artifact@v4
        with:
          name: scheduled-suite-report-${{{{ github.run_id }}}}
          path: |
            suite-result.json
            suite-result.junit.xml
            suite-result.md
"""

    return f"""name: Scheduled Environment Simulation Suite

on:
  schedule:
    - cron: "{cron_clean}"
  workflow_dispatch:

permissions:
  contents: read

concurrency:
  group: scheduled-environment-suite-${{{{ github.ref }}}}
  cancel-in-progress: false

jobs:
  scheduled-sim:
    runs-on: ubuntu-latest
    timeout-minutes: 60
    env:
      FI_API_KEY: ${{{{ secrets.FI_API_KEY }}}}
      FI_SECRET_KEY: ${{{{ secrets.FI_SECRET_KEY }}}}
      FI_WORKSPACE_ID: ${{{{ vars.FI_WORKSPACE_ID }}}}
      FI_ENVIRONMENT_ID: ${{{{ vars.FI_ENVIRONMENT_ID }}}}
      FI_BASELINE_RUN_ID: ${{{{ vars.FI_BASELINE_RUN_ID }}}}
      FI_OUTPUT: json
      FI_NO_INPUT: "1"
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-node@v4
        with:
          node-version: "22"
      - name: Install pinned fagi CLI
        run: npm install -g "@future-agi/cli@{cli_version}"
      - name: Resolve default suite and agent version
        id: plan
        run: |
          set -euo pipefail
          SUITE_ID=$(fagi sim suites list --env "$FI_ENVIRONMENT_ID" -o jsonl | jq -r 'select(.is_default == true) | .id')
          AV_ID=$(fagi sim env versions list "$FI_ENVIRONMENT_ID" --json | jq -r '.agent[] | select(.is_default == true and .pickable == true) | .id')
          echo "suite_id=$SUITE_ID" >> "$GITHUB_OUTPUT"
          echo "agent_version_id=$AV_ID" >> "$GITHUB_OUTPUT"
      - name: Run scheduled environment suite with gate and limits
        id: run
        run: |
          set -euo pipefail
          status=0
          fagi sim run \\
            --env "$FI_ENVIRONMENT_ID" \\
            --suite "${{{{ steps.plan.outputs.suite_id }}}}" \\
            --agent-version "${{{{ steps.plan.outputs.agent_version_id }}}}" \\
            --trials {trials} \\
            --idempotency-key "sched-${{{{ github.run_id }}}}-${{{{ github.run_attempt }}}}" \\
            --yes \\
            --wait \\
            --wait-timeout "{wait_timeout}" \\
            --fail-under "{fail_under}" \\
            --no-input \\
            --json > run.json 2> run.err || status=$?
          RUN_ID=$(jq -r '.job_id // empty' run.json || true)
          echo "run_id=$RUN_ID" >> "$GITHUB_OUTPUT"
          echo "exit_code=$status" >> "$GITHUB_OUTPUT"
          exit "$status"
      - name: Collect failure report on regression
        if: always() && steps.run.outputs.run_id != ''
        run: |
          fagi sim runs results "${{{{ steps.run.outputs.run_id }}}}" --no-input --json > results.json || true
          echo "### Scheduled Simulation Summary" >> "$GITHUB_STEP_SUMMARY"
          echo "- Run ID: `${{{{ steps.run.outputs.run_id }}}}`" >> "$GITHUB_STEP_SUMMARY"
          echo "- Exit code: `${{{{ steps.run.outputs.exit_code }}}}`" >> "$GITHUB_STEP_SUMMARY"
      - name: Upload run artifacts
        if: always()
        uses: actions/upload-artifact@v4
        with:
          name: scheduled-sim-${{{{ github.run_id }}}}
          path: |
            run.json
            run.err
            results.json
"""
