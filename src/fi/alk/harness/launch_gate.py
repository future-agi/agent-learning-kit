"""Post-run CUA launch gate auditing certification and T1–T10 runtime invariants.

Produces schema ``alk.launch-gate.v1`` reports over either:

1. **Hosted spool layout**:
   - ``<run_dir>/outbound-spool/receipts/*.json``
   - ``<run_dir>/artifacts/runs/w*/<scenario_key>/visual/{cua_guards,timeline}.json``
2. **LocalCertifiedSink layout**:
   - ``<run_dir>/runs/run-*/<scenario_key>/result.json`` (or ``<run_dir>/<scenario_key>/result.json``)
   - ``<scenario_dir>/cua_guards-*.bin`` / ``visual_timeline-*.bin`` / ``transcript-*.bin`` / ``tool_trace-*.bin``

Both layouts are normalized identically before enforcing certification, 100% zero-action
coverage, and T1–T9 fail-closed checks (plus T10 warning).
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .run.grade import _PASSIVE_STEP_ACTIONS

LAUNCH_GATE_SCHEMA_VERSION = "alk.launch-gate.v1"

_PASSIVE_TIMELINE_ACTIONS = _PASSIVE_STEP_ACTIONS | frozenset(
    {
        "desktop_sample",
        "observe",
        "screenshot",
        "wait",
        "noop",
        "final",
        "initial",
    }
)
_KEY_BURST_ACTIONS = frozenset(
    {
        "input.dispatchkeyevent",
        "dispatchkeyevent",
        "input.inserttext",
        "inserttext",
    }
)
_SCROLL_BURST_ACTIONS = frozenset(
    {
        "scroll",
        "mouse_wheel",
        "mousewheel",
        "browser_scroll",
    }
)
_RUNTIME_BURST_ACTIONS = frozenset(
    {
        "runtime.evaluate",
        "runtime.callfunctionon",
    }
)
# Recorded in `_ACTION_CDP_METHODS` for audit/guard visibility, but never captured by
# `_VISUAL_CAPTURE_CDP_METHODS` (so requiring a per-step frame on them causes false T8 failures).
_NON_CAPTURED_CDP_ACTIONS = frozenset(
    {
        "target.createtarget",
        "target.closetarget",
        "target.activatetarget",
        "target.attachtotarget",
        "dom.setattributevalue",
        "dom.setouterhtml",
        "page.setdocumentcontent",
    }
)
_TRUSTED_CLICK_ACTIONS = frozenset(
    {
        "click",
        "left_click",
        "right_click",
        "middle_click",
        "double_click",
        "triple_click",
        "mouse_down",
        "left_mouse_down",
        "right_mouse_down",
        "middle_mouse_down",
        "mousepressed",
        "input.dispatchmouseevent",
        "dispatchmouseevent",
        "browser_click",
    }
)
_ENTER_KEYS = frozenset({"enter", "return", "\r", "\n"})
_WRITE_HTTP_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
# CdpProxy captures before+after screenshots around trusted clicks (~1.5-3.0s on VMs)
# before the form submit HTTP POST and DB commit complete; 5.0s avoids false positives
# while still catching UI-bypassing direct API calls with no preceding click/Enter.
_T7_WINDOW_SECONDS = 5.0


class LaunchGateMissingInputsError(FileNotFoundError):
    """Raised when required run or certification inputs are missing (CLI exit code 2)."""


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _read_jsonl_or_json(path: Path) -> list[dict[str, Any]]:
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return [r for r in parsed if isinstance(r, dict)]
        if isinstance(parsed, dict):
            return [parsed]
    except json.JSONDecodeError:
        pass
    rows: list[dict[str, Any]] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
            if isinstance(item, dict):
                rows.append(item)
        except json.JSONDecodeError:
            continue
    return rows


def _unwrap_receipt(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        return {}
    for wrapper in ("receipt", "payload", "body"):
        nested = raw.get(wrapper)
        if isinstance(nested, Mapping) and "scenario_key" in nested:
            return dict(nested)
    return dict(raw)


def _find_certification_path(
    run_dir: Path, bundle_dir: Path | None
) -> Path | None:
    candidates: list[Path] = []
    if bundle_dir is not None:
        candidates.extend(
            [
                bundle_dir / "cua-certification.json",
                bundle_dir / "generic-harness" / "certified-bundle" / "cua-certification.json",
            ]
        )
    candidates.extend(
        [
            run_dir / "cua-certification.json",
            run_dir / "bundle" / "cua-certification.json",
        ]
    )
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _load_cua_scenario_keys(bundle_dir: Path | None) -> list[str]:
    if bundle_dir is None:
        return []
    from . import scenario_tools

    loaded: list[Any] = []
    for candidate in (bundle_dir, bundle_dir / "scenarios"):
        if not candidate.is_dir():
            continue
        try:
            items = scenario_tools.load_scenarios(candidate)
            if items:
                loaded = list(items)
                break
        except Exception:  # noqa: BLE001
            continue

    if not loaded:
        scenarios_json = bundle_dir / "scenarios.json"
        if scenarios_json.is_file():
            try:
                raw = _read_json(scenarios_json)
                if isinstance(raw, list):
                    loaded = raw
                elif isinstance(raw, Mapping) and isinstance(
                    raw.get("scenarios"), list
                ):
                    loaded = list(raw["scenarios"])
            except Exception:  # noqa: BLE001
                loaded = []

    cua_keys: list[str] = []
    all_keys: list[str] = []
    for item in loaded:
        if isinstance(item, Mapping):
            key = str(item.get("scenario_key") or item.get("name") or "").strip()
            has_st = item.get("surface_task") is not None
        else:
            key = str(
                getattr(item, "scenario_key", "") or getattr(item, "name", "")
            ).strip()
            has_st = getattr(item, "surface_task", None) is not None
        if not key:
            continue
        all_keys.append(key)
        if has_st:
            cua_keys.append(key)
    return sorted(set(cua_keys or all_keys))


def _index_hosted_visuals(
    run_dir: Path,
) -> dict[str, dict[str, Path]]:
    """Index ``artifacts/runs/w*/<key>/visual/{cua_guards,timeline}.json`` by scenario key."""
    index: dict[str, dict[str, Path]] = {}
    runs_root = run_dir / "artifacts" / "runs"
    if not runs_root.is_dir():
        return index
    for worker_dir in sorted(runs_root.glob("w*")):
        if not worker_dir.is_dir():
            continue
        for scenario_dir in sorted(worker_dir.iterdir()):
            if not scenario_dir.is_dir():
                continue
            visual_dir = scenario_dir / "visual"
            if not visual_dir.is_dir():
                continue
            entry = index.setdefault(scenario_dir.name, {})
            guards_path = visual_dir / "cua_guards.json"
            if guards_path.is_file():
                entry["guards"] = guards_path
            timeline_path = visual_dir / "timeline.json"
            if timeline_path.is_file():
                entry["timeline"] = timeline_path
    return index


def _discover_trials(run_dir: Path) -> tuple[str, list[dict[str, Any]]]:
    """Discover normalized trial records from either hosted-spool or LocalCertifiedSink layouts."""
    trials: list[dict[str, Any]] = []
    has_hosted = False
    has_local = False

    # Layout 1: Hosted outbound-spool receipts + artifacts/runs/w*/<key>/visual/*.json
    spool_dir = run_dir / "outbound-spool" / "receipts"
    if spool_dir.is_dir():
        visual_index = _index_hosted_visuals(run_dir)
        for receipt_path in sorted(spool_dir.glob("*.json")):
            raw = _read_json(receipt_path)
            receipt = _unwrap_receipt(raw)
            if not receipt:
                continue
            has_hosted = True
            key = str(receipt.get("scenario_key") or receipt_path.stem)
            safe_key = key.replace("/", "_")
            vis = visual_index.get(key) or visual_index.get(safe_key) or {}
            guards = (
                _read_json(vis["guards"])
                if "guards" in vis
                else (
                    dict(receipt["cua_guards"])
                    if isinstance(receipt.get("cua_guards"), Mapping)
                    else None
                )
            )
            timeline = _read_json(vis["timeline"]) if "timeline" in vis else None
            trials.append(
                {
                    "scenario_key": key,
                    "source": str(receipt_path),
                    "receipt": receipt,
                    "guards": guards if isinstance(guards, Mapping) else None,
                    "timeline": timeline if isinstance(timeline, Mapping) else None,
                    "transcript": None,
                    "tool_trace": [],
                }
            )

    # Layout 2: LocalCertifiedSink (runs/run-*/<scenario>/result.json OR <scenario>/result.json)
    local_result_paths: list[Path] = []
    runs_dir = run_dir / "runs"
    if runs_dir.is_dir():
        for run_sub in sorted(runs_dir.glob("run-*")):
            if run_sub.is_dir():
                local_result_paths.extend(sorted(run_sub.glob("*/result.json")))
    if not local_result_paths:
        local_result_paths.extend(sorted(run_dir.glob("*/result.json")))

    for result_path in sorted(local_result_paths):
        raw = _read_json(result_path)
        receipt = _unwrap_receipt(raw)
        if not receipt:
            continue
        has_local = True
        scenario_dir = result_path.parent
        key = str(receipt.get("scenario_key") or scenario_dir.name)

        guards_candidates = sorted(scenario_dir.glob("cua_guards-*.bin"))
        if not guards_candidates and (scenario_dir / "cua_guards.json").is_file():
            guards_candidates = [scenario_dir / "cua_guards.json"]
        guards = (
            _read_json(guards_candidates[-1])
            if guards_candidates
            else (
                dict(receipt["cua_guards"])
                if isinstance(receipt.get("cua_guards"), Mapping)
                else None
            )
        )

        timeline_candidates = sorted(scenario_dir.glob("visual_timeline-*.bin"))
        if not timeline_candidates and (scenario_dir / "timeline.json").is_file():
            timeline_candidates = [scenario_dir / "timeline.json"]
        timeline = (
            _read_json(timeline_candidates[-1]) if timeline_candidates else None
        )

        transcript_candidates = sorted(scenario_dir.glob("transcript-*.bin"))
        if not transcript_candidates and (scenario_dir / "transcript.json").is_file():
            transcript_candidates = [scenario_dir / "transcript.json"]
        transcript = None
        if transcript_candidates:
            try:
                parsed_t = _read_json(transcript_candidates[-1])
                if isinstance(parsed_t, Mapping):
                    transcript = dict(parsed_t)
            except Exception:  # noqa: BLE001
                transcript = None

        trace_candidates = sorted(scenario_dir.glob("tool_trace-*.bin"))
        tool_trace: list[dict[str, Any]] = []
        if trace_candidates:
            tool_trace = _read_jsonl_or_json(trace_candidates[-1])

        trials.append(
            {
                "scenario_key": key,
                "source": str(result_path),
                "receipt": receipt,
                "guards": guards if isinstance(guards, Mapping) else None,
                "timeline": timeline if isinstance(timeline, Mapping) else None,
                "transcript": transcript,
                "tool_trace": tool_trace,
            }
        )

    trials.sort(key=lambda t: (t["scenario_key"], t["source"]))
    if has_hosted and has_local:
        layout = "mixed"
    elif has_local:
        layout = "local_certified"
    else:
        layout = "hosted_spool"
    return layout, trials


def _as_float(val: Any) -> float | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return float(val)
    if isinstance(val, str):
        try:
            return float(val)
        except ValueError:
            return None
    return None


def _is_trusted_ui_trigger(item: Mapping[str, Any]) -> bool:
    if item.get("blocked") is True or item.get("refusal_code"):
        return False
    if item.get("trusted") is False or item.get("isTrusted") is False:
        return False
    action = str(
        item.get("action") or item.get("method") or item.get("kind") or ""
    ).strip().lower()
    params = (
        item.get("params")
        if isinstance(item.get("params"), Mapping)
        else (
            item.get("detail")
            if isinstance(item.get("detail"), Mapping)
            else (
                item.get("arguments")
                if isinstance(item.get("arguments"), Mapping)
                else {}
            )
        )
    )
    if action in _TRUSTED_CLICK_ACTIONS:
        if action in ("input.dispatchmouseevent", "dispatchmouseevent"):
            ev_type = str(params.get("type") or item.get("type") or "").strip().lower()
            return ev_type == "mousepressed"
        return True
    if action in (
        "input.dispatchkeyevent",
        "dispatchkeyevent",
        "key",
        "keypress",
        "hotkey",
        "browser_key",
    ):
        ev_type = str(params.get("type") or item.get("type") or "").strip().lower()
        if ev_type == "keyup":
            return False
        key_val = str(
            params.get("key")
            or params.get("text")
            or params.get("code")
            or item.get("key")
            or ""
        ).strip().lower()
        keys_list = params.get("keys")
        if key_val in _ENTER_KEYS:
            return True
        if isinstance(keys_list, (list, tuple)) and any(
            str(k).strip().lower() in _ENTER_KEYS for k in keys_list
        ):
            return True
    return False


def _extract_t7_timestamps(
    guards: Mapping[str, Any] | None,
    timeline: Mapping[str, Any] | None,
    tool_trace: Sequence[Mapping[str, Any]],
) -> tuple[list[float], list[float]]:
    """Return ``(write_timestamps, ui_trigger_timestamps)`` for T7 API-bypass verification."""
    writes: list[float] = []
    ui_triggers: list[float] = []

    if isinstance(guards, Mapping):
        for key in ("committed_writes", "write_events"):
            raw = guards.get(key)
            if isinstance(raw, list):
                for row in raw:
                    if isinstance(row, Mapping):
                        ts = _as_float(
                            row.get("at")
                            or row.get("ts")
                            or row.get("timestamp")
                            or row.get("t")
                        )
                        if ts is not None:
                            writes.append(ts)
        for key in ("ui_events", "actions"):
            raw = guards.get(key)
            if isinstance(raw, list):
                for row in raw:
                    if isinstance(row, Mapping) and _is_trusted_ui_trigger(row):
                        ts = _as_float(
                            row.get("at")
                            or row.get("ts")
                            or row.get("timestamp")
                            or row.get("t")
                        )
                        if ts is not None:
                            ui_triggers.append(ts)

    if isinstance(timeline, Mapping):
        steps = timeline.get("steps") or ()
        if isinstance(steps, list):
            for step in steps:
                if not isinstance(step, Mapping):
                    continue
                ts = _as_float(
                    step.get("at")
                    or step.get("ts")
                    or step.get("timestamp")
                    or step.get("t")
                )
                if ts is None:
                    continue
                if _is_trusted_ui_trigger(step):
                    ui_triggers.append(ts)

    for row in tool_trace:
        if not isinstance(row, Mapping):
            continue
        ts = _as_float(
            row.get("at") or row.get("ts") or row.get("timestamp") or row.get("t")
        )
        if ts is None:
            continue
        is_write = (
            row.get("effect") == "write"
            or row.get("is_write") is True
            or str(row.get("method") or "").upper() in _WRITE_HTTP_METHODS
        )
        committed = (
            row.get("outcome") == "committed"
            or (row.get("ok") is True and not row.get("refused"))
        )
        if is_write and committed:
            writes.append(ts)

    writes.sort()
    ui_triggers.sort()
    return writes, ui_triggers


def _step_after_frame(step: Mapping[str, Any]) -> str | None:
    for key in ("after_frame", "frame_after", "after_sha256", "frame_ref"):
        val = step.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _step_any_frame(step: Mapping[str, Any]) -> str | None:
    for key in (
        "after_frame",
        "frame_after",
        "after_sha256",
        "frame_ref",
        "before_frame",
        "frame_before",
        "before_sha256",
        "frame_sha256",
    ):
        val = step.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _is_non_captured_action(step: Mapping[str, Any]) -> bool:
    action = str(step.get("action") or "").strip().lower()
    if action in _NON_CAPTURED_CDP_ACTIONS:
        return True
    if action in ("input.dispatchmouseevent", "dispatchmouseevent"):
        detail = step.get("detail") if isinstance(step.get("detail"), Mapping) else {}
        params = step.get("params") if isinstance(step.get("params"), Mapping) else detail
        ev_type = str(params.get("type") or step.get("type") or "").strip().lower()
        if ev_type in ("mousemoved", "mousereleased"):
            return True
    return False


def _step_burst_kind(step: Mapping[str, Any]) -> str | None:
    action = str(step.get("action") or "").strip().lower()
    detail = step.get("detail") if isinstance(step.get("detail"), Mapping) else {}
    params = step.get("params") if isinstance(step.get("params"), Mapping) else detail
    if action in _KEY_BURST_ACTIONS:
        return "key"
    if action in _SCROLL_BURST_ACTIONS:
        return "scroll"
    if action in _RUNTIME_BURST_ACTIONS:
        return "runtime"
    if action in ("input.dispatchmouseevent", "dispatchmouseevent"):
        ev_type = str(params.get("type") or step.get("type") or "").strip().lower()
        if ev_type == "mousewheel":
            return "scroll"
        if ev_type == "mousepressed":
            return "click"
    return None


def _check_t8_timeline(timeline: Mapping[str, Any] | None) -> str | None:
    """Check T8 recording completeness over logical actions (coalescing typing/scroll bursts)."""
    if not isinstance(timeline, Mapping):
        return None
    raw_steps = timeline.get("steps")
    if not isinstance(raw_steps, list):
        return None

    unique_frames: set[str] = set()
    active_entries: list[tuple[int, Mapping[str, Any], str | None]] = []
    for idx, step in enumerate(raw_steps):
        if not isinstance(step, Mapping):
            continue
        for key in (
            "before_frame",
            "after_frame",
            "frame_before",
            "frame_after",
            "frame_ref",
            "frame_sha256",
            "after_sha256",
            "before_sha256",
        ):
            val = step.get(key)
            if isinstance(val, str) and val.strip():
                unique_frames.add(val.strip())
        action_name = str(step.get("action") or "").strip().lower()
        if (
            action_name not in _PASSIVE_TIMELINE_ACTIONS
            and not _is_non_captured_action(step)
        ):
            active_entries.append((idx, step, _step_burst_kind(step)))

    if not active_entries:
        return None

    groups: list[dict[str, Any]] = []
    for idx, step, burst_kind in active_entries:
        step_at = _as_float(
            step.get("at") or step.get("ts") or step.get("timestamp") or step.get("t")
        )
        start_new = True
        if groups and burst_kind is not None and groups[-1]["burst_kind"] == burst_kind:
            prev_idx = groups[-1]["end_idx"]
            prev_at = groups[-1]["last_at"]
            has_intervening_passive_frame = any(
                isinstance(raw_steps[p], Mapping) and _step_any_frame(raw_steps[p]) is not None
                for p in range(prev_idx + 1, idx)
            )
            max_gap = 0.5 if burst_kind == "click" else 2.0
            time_close = (
                prev_at is None
                or step_at is None
                or (step_at - prev_at) <= max_gap
            )
            if not has_intervening_passive_frame and time_close:
                start_new = False
        if start_new:
            groups.append(
                {
                    "start_idx": idx,
                    "end_idx": idx,
                    "burst_kind": burst_kind,
                    "last_at": step_at,
                    "steps": [step],
                }
            )
        else:
            groups[-1]["end_idx"] = idx
            groups[-1]["last_at"] = step_at
            groups[-1]["steps"].append(step)

    n = len(groups)
    missing_after = 0
    for g_idx, group in enumerate(groups):
        if any(_step_after_frame(s) is not None for s in group["steps"]):
            continue
        next_start = (
            groups[g_idx + 1]["start_idx"]
            if g_idx + 1 < n
            else len(raw_steps)
        )
        has_passive_cover = any(
            isinstance(raw_steps[p], Mapping) and _step_any_frame(raw_steps[p]) is not None
            for p in range(group["end_idx"] + 1, next_start)
        )
        if has_passive_cover:
            continue
        if (
            group["burst_kind"] == "runtime"
            and g_idx + 1 < n
            and any(_step_after_frame(s) is not None for s in groups[g_idx + 1]["steps"])
        ):
            continue
        if group["burst_kind"] == "scroll" and any(
            isinstance(raw_steps[q], Mapping) and _step_any_frame(raw_steps[q]) is not None
            for q in range(group["end_idx"] + 1, len(raw_steps))
        ):
            continue
        missing_after += 1

    min_unique = max(3, math.ceil(0.3 * n))
    reasons: list[str] = []
    if missing_after > 0:
        reasons.append(f"{missing_after}/{n} action(s) missing after_frame")
    if len(unique_frames) < min_unique:
        reasons.append(
            f"unique frames {len(unique_frames)} < required {min_unique} for {n} action(s)"
        )
    return "; ".join(reasons) if reasons else None


def _has_simulator_failed_notice(
    receipt: Mapping[str, Any],
    transcript: Mapping[str, Any] | None,
) -> bool:
    if str((receipt.get("call") or {}).get("stop_reason") or "") == "simulator-failed":
        return True
    if str(receipt.get("ended") or "") == "simulator-failed":
        return True
    for container in (receipt, transcript or {}):
        if str(container.get("ended") or "") == "simulator-failed":
            return True
        notices = container.get("notices") or ()
        if isinstance(notices, list):
            for notice in notices:
                if isinstance(notice, Mapping) and notice.get("code") == "simulator_failed":
                    return True
    return False


def audit_run(
    run_dir: Path | str,
    bundle_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Audit a CUA run directory (and optional bundle) against certification and T1–T10 invariants."""
    run_path = Path(run_dir).expanduser().resolve()
    bundle_path = (
        Path(bundle_dir).expanduser().resolve() if bundle_dir is not None else None
    )

    if not run_path.is_dir():
        raise LaunchGateMissingInputsError(f"run_dir does not exist: {run_path}")
    if bundle_path is not None and not bundle_path.is_dir():
        raise LaunchGateMissingInputsError(f"bundle_dir does not exist: {bundle_path}")

    layout, trials = _discover_trials(run_path)
    if not trials:
        raise LaunchGateMissingInputsError(
            f"no receipts found in {run_path} (checked outbound-spool/receipts and LocalCertifiedSink layouts)"
        )

    cert_path = _find_certification_path(run_path, bundle_path)
    if cert_path is None:
        raise LaunchGateMissingInputsError(
            f"cua-certification.json not found in {bundle_path or run_path}"
        )
    cert = _read_json(cert_path)
    if not isinstance(cert, Mapping):
        raise LaunchGateMissingInputsError(
            f"cua-certification.json is not a JSON object: {cert_path}"
        )

    violations: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    def _add_violation(
        code: str,
        check: str,
        detail: str,
        *,
        scenario_key: str | None = None,
    ) -> None:
        entry: dict[str, Any] = {
            "code": code,
            "check": check,
            "detail": detail,
        }
        if scenario_key is not None:
            entry["scenario_key"] = scenario_key
        violations.append(entry)

    def _add_warning(
        code: str,
        check: str,
        detail: str,
        *,
        scenario_key: str | None = None,
    ) -> None:
        entry: dict[str, Any] = {
            "code": code,
            "check": check,
            "detail": detail,
        }
        if scenario_key is not None:
            entry["scenario_key"] = scenario_key
        warnings.append(entry)

    # --- Launch Check 1: certified == True ---
    certified = cert.get("certified") is True
    if not certified:
        _add_violation(
            "not_certified",
            "launch:certified",
            f"cua-certification.json has certified={cert.get('certified')!r}",
        )

    # --- Launch Check 2: 100% zero-action baseline coverage ---
    cert_checks = [
        c for c in (cert.get("checks") or ()) if isinstance(c, Mapping)
    ]
    zero_check = next(
        (c for c in cert_checks if c.get("name") == "zero_action_baseline"), None
    )
    zero_evidence = (
        zero_check.get("evidence")
        if isinstance(zero_check, Mapping)
        and isinstance(zero_check.get("evidence"), Mapping)
        else {}
    )
    zero_scenarios = (
        zero_evidence.get("scenarios")
        if isinstance(zero_evidence.get("scenarios"), Mapping)
        else {}
    )
    covered_keys = sorted(str(k) for k in zero_scenarios.keys())
    if bundle_path is not None:
        expected_keys = _load_cua_scenario_keys(bundle_path)
        if not expected_keys:
            raise LaunchGateMissingInputsError(
                f"no scenario keys could be loaded from bundle_dir: {bundle_path}"
            )
    else:
        _add_violation(
            "coverage_unverifiable",
            "launch:zero_action",
            "bundle_dir was omitted; cannot verify 100% zero-action baseline scenario coverage",
        )
        expected_keys = sorted({t["scenario_key"] for t in trials})
    missing_zero_keys = sorted(set(expected_keys) - set(covered_keys))
    if zero_check is None or str(zero_check.get("status") or "").lower() != "passed":
        _add_violation(
            "zero_action_not_passed",
            "launch:zero_action",
            f"zero_action_baseline check status is {(zero_check or {}).get('status')!r}",
        )
    if missing_zero_keys:
        _add_violation(
            "zero_action_incomplete_coverage",
            "launch:zero_action",
            (
                f"zero_action_baseline covered {len(covered_keys)}/{len(expected_keys)} "
                f"CUA scenario(s); missing: {', '.join(missing_zero_keys)}"
            ),
        )

    # --- Per-trial checks (T1–T10) ---
    trial_reports: list[dict[str, Any]] = []
    for trial in trials:
        key = trial["scenario_key"]
        receipt = trial["receipt"]
        guards = trial["guards"]
        timeline = trial["timeline"]
        transcript = trial["transcript"]
        tool_trace = trial["tool_trace"]
        status = str(receipt.get("status") or "").strip().lower()
        trial_violations: list[str] = []
        trial_warnings: list[str] = []

        if status == "passed":
            # T1: simulator_failed notice must never pass
            if _has_simulator_failed_notice(receipt, transcript):
                _add_violation(
                    "simulator_failed",
                    "T1",
                    "passed trial carries a simulator_failed notice or simulator-failed ending",
                    scenario_key=key,
                )
                trial_violations.append("T1:simulator_failed")

            # Invariants present (fail-closed)
            if not isinstance(guards, Mapping) or not isinstance(
                guards.get("invariants"), Mapping
            ):
                _add_violation(
                    "invariants_missing",
                    "invariants",
                    "passed trial is missing cua_guards.invariants report",
                    scenario_key=key,
                )
                trial_violations.append("invariants_missing")
            else:
                # T2: no vacuous goal verifier in guards["verifiers"]
                raw_verifiers = guards.get("verifiers")
                if isinstance(raw_verifiers, list):
                    for ver in raw_verifiers:
                        if (
                            isinstance(ver, Mapping)
                            and str(ver.get("kind") or "").lower() != "guard"
                            and ver.get("vacuous") is True
                        ):
                            _add_violation(
                                "vacuous_verifier",
                                "T2",
                                f"passed trial had vacuous verifier {ver.get('name')!r}",
                                scenario_key=key,
                            )
                            trial_violations.append(
                                f"T2:vacuous_verifier:{ver.get('name')}"
                            )

                # T3–T6 & T9: invariants must all be ok
                inv = guards["invariants"]
                inv_checks = [
                    c for c in (inv.get("checks") or ()) if isinstance(c, Mapping)
                ]
                non_ok_checks = [
                    c for c in inv_checks if c.get("status") != "passed"
                ]
                if inv.get("ok") is not True or non_ok_checks:
                    if non_ok_checks:
                        for chk in non_ok_checks:
                            chk_code = str(chk.get("code") or "invariant_failed")
                            chk_inv = str(chk.get("invariant") or "invariants")
                            _add_violation(
                                chk_code,
                                chk_inv,
                                str(chk.get("reason") or chk_code),
                                scenario_key=key,
                            )
                            trial_violations.append(f"{chk_inv}:{chk_code}")
                    else:
                        _add_violation(
                            "invariants_not_ok",
                            "invariants",
                            "cua_guards.invariants.ok is not True",
                            scenario_key=key,
                        )
                        trial_violations.append("invariants_not_ok")

            # T7: every committed write must have a trusted mousePressed/Enter within 2s prior
            has_db_verifier = isinstance(guards, Mapping) and any(
                isinstance(v, Mapping) and str(v.get("kind") or "").strip().lower() == "db"
                for v in (guards.get("verifiers") or ())
            )
            world_has_database = (
                isinstance(guards, Mapping)
                and (guards.get("has_database") is True or has_db_verifier)
            )
            has_explicit_write_evidence = isinstance(guards, Mapping) and (
                isinstance(guards.get("committed_writes"), list)
                or isinstance(guards.get("write_events"), list)
            )
            write_ts, ui_ts = _extract_t7_timestamps(guards, timeline, tool_trace)
            if world_has_database and not has_explicit_write_evidence and not write_ts:
                _add_violation(
                    "t7_write_evidence_missing",
                    "T7",
                    "world has a database but cua_guards is missing committed_writes evidence (unmeasured)",
                    scenario_key=key,
                )
                trial_violations.append("T7:t7_write_evidence_missing")
            elif write_ts:
                unbacked = 0
                for tw in write_ts:
                    has_prior_ui = any(
                        0.0 <= (tw - tu) <= _T7_WINDOW_SECONDS for tu in ui_ts
                    )
                    if not has_prior_ui:
                        unbacked += 1
                if unbacked > 0:
                    _add_violation(
                        "api_bypass",
                        "T7",
                        (
                            f"{unbacked}/{len(write_ts)} committed write(s) had no trusted "
                            f"mousePressed or Enter within {_T7_WINDOW_SECONDS:.1f}s prior"
                        ),
                        scenario_key=key,
                    )
                    trial_violations.append(f"T7:api_bypass({unbacked})")

            # T8: recording completeness
            t8_err = _check_t8_timeline(timeline)
            if t8_err:
                _add_violation(
                    "recording_incomplete",
                    "T8",
                    t8_err,
                    scenario_key=key,
                )
                trial_violations.append("T8:recording_incomplete")

            # T10: judged sub-goals without frame/timeline citation -> warning only
            sub_goals = receipt.get("sub_goals") or ()
            if isinstance(sub_goals, list):
                for sg in sub_goals:
                    if not isinstance(sg, Mapping) or sg.get("judged") is not True:
                        continue
                    evidence = sg.get("evidence")
                    has_visual_citation = False
                    if isinstance(evidence, Mapping):
                        has_visual_citation = bool(
                            evidence.get("frames")
                            or evidence.get("frame_refs")
                            or evidence.get("timeline_steps")
                        )
                    elif isinstance(evidence, list):
                        has_visual_citation = any(
                            isinstance(e, str)
                            and any(tok in e.lower() for tok in ("frame", "step", ".png"))
                            for e in evidence
                        )
                    if not has_visual_citation:
                        _add_warning(
                            "judged_without_frame_evidence",
                            "T10",
                            f"judged sub-goal {sg.get('name')!r} passed without frame/timeline citation",
                            scenario_key=key,
                        )
                        trial_warnings.append(
                            f"T10:judged_without_frame_evidence:{sg.get('name')}"
                        )

        trial_reports.append(
            {
                "scenario_key": key,
                "status": status,
                "violations": trial_violations,
                "warnings": trial_warnings,
            }
        )

    return {
        "schema_version": LAUNCH_GATE_SCHEMA_VERSION,
        "passed": len(violations) == 0,
        "run_dir": str(run_path),
        "bundle_dir": str(bundle_path) if bundle_path is not None else None,
        "layout": layout,
        "trials_checked": len(trials),
        "passed_trials": sum(
            1 for t in trial_reports if t["status"] == "passed"
        ),
        "certification": {
            "path": str(cert_path),
            "certified": certified,
            "zero_action_covered": len(covered_keys),
            "zero_action_expected": len(expected_keys),
            "zero_action_missing": missing_zero_keys,
        },
        "violations": violations,
        "warnings": warnings,
        "trials": trial_reports,
    }
