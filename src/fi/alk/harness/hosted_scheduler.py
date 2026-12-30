"""World pool + scenario loop — `hosted-execution-seams.md` v1.12 §4/§5, `world-handle-interface.md`
v3.4, `outbound-channels.md` v1.3.

Owns: leasing/releasing the W worlds `process_runtime.ProcessRuntimeProvider.provision()` hands
back, resetting a world to pristine before each scenario (spine §4.2), running one scenario's
`setup`/`ready`/checks against the world handle (the return-convention + errored-receipt table in
`world-handle-interface.md`), the fixed one-retry-on-a-fresh-world rule (spine §5 step 4), and
synthesizing a complete receipt ledger (one per scenario, `skipped` for anything never attempted).

Decoupling, deliberate:
- `process_runtime.py` is the real, settled provisioner — imported directly (`EnvironmentRuntime`,
  `RuntimeState`). `WorldProvisioner` below is a structural `Protocol` matching
  `ProcessRuntimeProvider`'s actual async shape so tests can inject a fake without touching a real
  filesystem/subprocess tree.
- `OutboundPort` is this module's own minimal sink for the events/receipts it produces, typed
  against `outbound-channels.md`'s closed vocabulary; whoever wires the real client adapts to it.
  `outbound.py` is now committed and quiescent, so this module imports exactly three of its
  exception types — `HostedFencedError`/`HostedChannelFailedError`/`HostedAttemptSupersededError`,
  the full `ChannelState` "stop emitting" latch for one attempt — to recognize the one outbound
  failure class that is NOT best-effort (a 401/403 fence, an exhausted channel, or a superseded
  attempt must stop the run, not be logged and forgotten); nothing else from that module is
  imported here.
- The Scenario Generation Contract (in review) is not available here either, so `Scenario`
  is this module's own minimal Protocol for what the loop needs: a key/id pair, `setup`/`ready`,
  and named sub-goal checks. Same for the simulated "call" itself (a different track's seam) —
  `CallRunner` is injected.
- Secrets and the cancel signal are entrypoint-owned (P10); `cancel_requested` is an injected
  zero-argument callable.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import contextvars
import json
import inspect
import logging
import os
import random
import re
import sys
import threading
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable, Mapping, Protocol, Sequence

from . import observability
from .check_evidence import check_calls
from .agent_skills import skill_usage
from .egress_failure import (
    EGRESS_BLOCKED,
    append_egress_blocked_note,
    clear_runtime_proxy_blocked_hosts,
)
from .job import FAILURE_CODE_DOMAIN, FailureCause, FailureDomain, HarnessStage, JobSkill
from .checks import check_reads, reference_of, takes_reference
from .joint_judge import OFF_SCRIPT, OFF_SCRIPT_CAUSED
from .judge import INCONCLUSIVE, NOT_APPLICABLE, UNMEASURED, verdict_named
from .terminal_verdict import decide as decide_terminal
from .terminal_verdict import off_script_view
from .world_door import (
    AGENT,
    LIMITS_UNREADABLE,
    EvidenceUnavailable,
    ToolCall,
    call_effect,
    claim_worker_stop,
    worker_due,
)
from .judge import judge_sub_goal as _judge
from .scenario_clock import CHECKS_HELD, TOKENS_HELD, anchor_of, checks_fix_dates
from .scenario_clock import (
    dated_scenario,
    has_tokens,
    run_offset,
    sends_dates,
    shift_world,
)
from .scenario_dates import clock_date, may_have_passed, passed_dates
from .outbound import (
    HostedAttemptSupersededError,
    HostedChannelFailedError,
    HostedFencedError,
)
from .process_runtime import (
    SECTION_2F_DOMAIN,
    EnvironmentRuntime,
    ProcessRuntimeError,
    RuntimeState,
    simulation_call_file,
)

from .world.errors import (
    WorldError,
    WorldQueryRejected,
    WorldReadOnly,
    WorldReservedName,
    WorldStateTooLarge,
    WorldUnavailable,
    WorldUsageError,
)
from .world.judge_snapshot import capture_judge_world_snapshot
from .world.runtime import Call, graded_calls

logger = logging.getLogger(__name__)

_PRIVATE_CHECKS_REL: tuple[str, str] = ("private", "checks")
_CHECK_SLUG_RE = re.compile(r"[^a-zA-Z0-9_]+")
_HYBRID_NUM_STRIP_RE = re.compile(r"[^\d.\-]")


def _safe_check_segment(value: str) -> bool:
    return bool(value) and value not in (".", "..") and "/" not in value and "\\" not in value


def _compile_check_module(
    path: Path, *, goal_name: str | None = None
) -> Callable[..., object]:
    """Compile a controller-only Python check file safely via deferred worker compilation."""
    from .scenario_source import ScenarioDocumentInvalid, _compile_entry

    try:
        source = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ScenarioDocumentInvalid(f"{path}: cannot read check file: {exc}") from exc
    if not source.strip():
        raise ScenarioDocumentInvalid(f"{path} defines no check()")
    try:
        tree = ast.parse(source, filename=str(path))
    except (SyntaxError, ValueError) as exc:
        raise ScenarioDocumentInvalid(f"{path} would not compile: {exc}") from exc

    effective_source = source
    if goal_name:
        slug = _CHECK_SLUG_RE.sub("_", goal_name).strip("_")
        named_fn_name = f"check_{slug}" if slug else ""
        has_checks_map = False
        named_fn_node: ast.FunctionDef | ast.AsyncFunctionDef | None = None
        check_fn_node: ast.FunctionDef | ast.AsyncFunctionDef | None = None
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name == "check":
                    check_fn_node = node
                elif named_fn_name and node.name == named_fn_name:
                    named_fn_node = node
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "CHECKS":
                        has_checks_map = True
            elif isinstance(node, ast.AnnAssign):
                if isinstance(node.target, ast.Name) and node.target.id == "CHECKS":
                    has_checks_map = True

        if has_checks_map or named_fn_node is not None:
            # R2-P2-1: Rename any pre-existing top-level `def check` in the AST so
            # `_source_takes_reference` inspects ONLY the shim's signature, while still
            # keeping `check` bound as a variable for modules doing `CHECKS = {"g": check}`.
            if check_fn_node is not None:
                check_idx = tree.body.index(check_fn_node)
                check_fn_node.name = "_alk_fallback_check"
                alias_stmt = ast.Assign(
                    targets=[ast.Name(id="check", ctx=ast.Store())],
                    value=ast.Name(id="_alk_fallback_check", ctx=ast.Load()),
                )
                ast.fix_missing_locations(alias_stmt)
                tree.body.insert(check_idx + 1, alias_stmt)
                base_source = ast.unparse(tree)
            else:
                base_source = source

            if has_checks_map:
                fallback_bind = (
                    ""
                    if check_fn_node is not None
                    else "_alk_fallback_check = None\n"
                )
                named_bind = (
                    f"_alk_named_check = {named_fn_name}\n"
                    if named_fn_node is not None
                    else "_alk_named_check = None\n"
                )
                err_msg = f"{path}: check module defines no callable check for {goal_name!r}"
                shim = (
                    f"\n{fallback_bind}{named_bind}"
                    "def check(world, calls, reference=()):\n"
                    "    import inspect as _alk_inspect\n"
                    f"    _alk_fn = CHECKS.get({goal_name!r}) if isinstance(CHECKS, dict) else None\n"
                    "    if not callable(_alk_fn):\n"
                    "        _alk_fn = _alk_named_check if callable(_alk_named_check) else _alk_fallback_check\n"
                    "    if not callable(_alk_fn):\n"
                    f"        raise ValueError({err_msg!r})\n"
                    "    try:\n"
                    "        _alk_params = list(_alk_inspect.signature(_alk_fn).parameters.values())\n"
                    "        _alk_wants_ref = len(_alk_params) >= 3 or any(\n"
                    "            _p.kind == _alk_inspect.Parameter.VAR_POSITIONAL for _p in _alk_params\n"
                    "        )\n"
                    "    except (TypeError, ValueError):\n"
                    "        _alk_wants_ref = False\n"
                    "    if _alk_wants_ref:\n"
                    "        return _alk_fn(world, calls, reference)\n"
                    "    return _alk_fn(world, calls)\n"
                )
                effective_source = base_source.rstrip() + "\n" + shim
            elif named_fn_node is not None:
                n_args = len(named_fn_node.args.args)
                wants_ref = n_args >= 3 or named_fn_node.args.vararg is not None
                is_async = isinstance(named_fn_node, ast.AsyncFunctionDef)
                kw = "async def" if is_async else "def"
                await_kw = "await " if is_async else ""
                if wants_ref:
                    shim = (
                        f"\n{kw} check(world, calls, reference=()):\n"
                        f"    return {await_kw}{named_fn_name}(world, calls, reference)\n"
                    )
                else:
                    shim = (
                        f"\n{kw} check(world, calls):\n"
                        f"    return {await_kw}{named_fn_name}(world, calls)\n"
                    )
                effective_source = base_source.rstrip() + "\n" + shim

    return _compile_entry(
        effective_source,
        label=str(path),
        entry="check",
        allow_empty=False,
        defer_execution=True,
    )


def _private_check_catalogue_names(bundle_dir: str | Path | None) -> set[str]:
    """Return sub-goal names whose deterministic check was relocated to ``private/checks/``."""
    if bundle_dir is None:
        return set()
    path = Path(bundle_dir) / "sub_goals.json"
    if path.is_symlink() or not path.is_file():
        return set()
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    if not isinstance(body, Mapping):
        return set()
    entries = body.get("sub_goals")
    if not isinstance(entries, list):
        return set()
    required: set[str] = set()
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        name = str(entry.get("name") or "").strip()
        if not name:
            continue
        if (
            bool(entry.get("private_check"))
            or str(entry.get("check") or "").strip() == "<private>"
        ):
            required.add(name)
    return required


def resolve_private_check(
    bundle_dir: str | Path,
    scenario_key: str,
    goal_name: str,
) -> Callable[..., object] | None:
    """Resolve a controller-only check module from ``bundle_dir/private/checks/``."""
    if not _safe_check_segment(scenario_key) or not _safe_check_segment(goal_name):
        return None
    checks_root = Path(bundle_dir).joinpath(*_PRIVATE_CHECKS_REL)
    if checks_root.is_symlink() or not checks_root.is_dir():
        return None

    sanitized_goal = _CHECK_SLUG_RE.sub("_", goal_name).strip("_")
    candidates: list[tuple[Path, str | None]] = [
        (checks_root / scenario_key / f"{goal_name}.py", None),
    ]
    if sanitized_goal and sanitized_goal != goal_name:
        candidates.append((checks_root / scenario_key / f"{sanitized_goal}.py", None))
    candidates.append((checks_root / f"{scenario_key}.py", goal_name))
    candidates.append((checks_root / f"{goal_name}.py", None))
    if sanitized_goal and sanitized_goal != goal_name:
        candidates.append((checks_root / f"{sanitized_goal}.py", None))

    for path, lookup_name in candidates:
        if path.is_symlink() or not path.is_file():
            continue
        return _compile_check_module(path, goal_name=lookup_name)
    return None


def load_scenario_check(
    bundle_dir: str | Path,
    scenario_key: str,
    goal_name: str,
) -> Callable[..., object] | None:
    """Load a deterministic check callable: ``private/checks/`` first, ``scenarios/`` fallback."""
    if not _safe_check_segment(scenario_key) or not _safe_check_segment(goal_name):
        return None
    private_fn = resolve_private_check(bundle_dir, scenario_key, goal_name)
    if private_fn is not None:
        return private_fn
    fallback = Path(bundle_dir) / "scenarios" / scenario_key / "checks" / f"{goal_name}.py"
    if fallback.is_symlink() or not fallback.is_file():
        return None
    return _compile_check_module(fallback)


def _hybrid_val_matches(actual: Any, expected: Any) -> bool:
    if actual == expected:
        return True
    if actual is None or expected is None:
        return False
    if isinstance(actual, bool) or isinstance(expected, bool):
        return isinstance(actual, bool) and isinstance(expected, bool) and actual == expected
    try:
        a_num = (
            float(actual)
            if isinstance(actual, (int, float))
            else float(_HYBRID_NUM_STRIP_RE.sub("", str(actual).strip()))
        )
        e_num = (
            float(expected)
            if isinstance(expected, (int, float))
            else float(_HYBRID_NUM_STRIP_RE.sub("", str(expected).strip()))
        )
        if abs(a_num - e_num) <= 1e-6:
            return True
    except (TypeError, ValueError):
        pass
    return str(actual).strip() == str(expected).strip()


def _hybrid_predicate_name(entry: Mapping[str, Any], *, prefix: str) -> str:
    raw = str(entry.get("name") or "").strip()
    if raw:
        return raw if ":" in raw else f"{prefix}:{raw}"
    if prefix == "state":
        tbl = str(entry.get("table") or "world").strip()
        return f"state:{tbl}"
    tool = str(entry.get("tool") or "tool").strip()
    before = str(entry.get("before") or "").strip()
    return f"calls:{tool}_before_{before}" if before else f"calls:{tool}"


def _declared_hybrid_gt_predicate_names(
    bundle_dir: Path | None, source_key: str
) -> set[str]:
    """Return declarative ``expected_state`` / ``expected_calls`` sub-goal names in private GT."""
    if bundle_dir is None or not _safe_check_segment(source_key):
        return set()
    gt_path = bundle_dir / "private" / "ground_truth" / f"{source_key}.json"
    if gt_path.is_symlink() or not gt_path.is_file():
        return set()
    try:
        raw = json.loads(gt_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    if not isinstance(raw, Mapping):
        return set()
    names: set[str] = set()
    for key, prefix in (("expected_state", "state"), ("expected_calls", "calls")):
        items = raw.get(key)
        if isinstance(items, Sequence) and not isinstance(items, (str, bytes)):
            for item in items:
                if isinstance(item, Mapping):
                    names.add(_hybrid_predicate_name(item, prefix=prefix))
    return names


def _evaluate_hybrid_gt_predicates(
    ground_truth: Mapping[str, Any],
    check_handle: Any,
    calls: Sequence[Any],
    *,
    existing_names: set[str],
) -> list["SubGoalResult"]:
    """Evaluate declarative ``expected_state`` and ``expected_calls`` from private GT (INV-2 safe)."""
    results: list[SubGoalResult] = []
    seen = set(existing_names)

    raw_states = ground_truth.get("expected_state")
    if isinstance(raw_states, Sequence) and not isinstance(raw_states, (str, bytes)):
        for item in raw_states:
            if not isinstance(item, Mapping):
                continue
            goal_name = _hybrid_predicate_name(item, prefix="state")
            if goal_name in seen:
                continue
            seen.add(goal_name)
            table = str(item.get("table") or "").strip()
            if not table:
                continue
            try:
                state_map = check_handle.state(table) if check_handle is not None else {}
                rows = list((state_map or {}).get(table) or ())
            except Exception as exc:  # noqa: BLE001
                results.append(
                    SubGoalResult(
                        name=goal_name,
                        held=False,
                        reason=f"world state query failed for table {table!r} ({type(exc).__name__})",
                        judged=False,
                    )
                )
                continue
            where = item.get("where")
            if isinstance(where, Mapping) and where:
                matched = [
                    r
                    for r in rows
                    if isinstance(r, Mapping)
                    and all(
                        col in r and _hybrid_val_matches(r[col], expected_val)
                        for col, expected_val in where.items()
                    )
                ]
            else:
                matched = rows
            count = len(matched)
            exact_rows = item.get("exact_rows")
            min_rows = item.get("min_rows")
            max_rows = item.get("max_rows")
            if exact_rows is None and min_rows is None and max_rows is None:
                min_rows = 1
            held = True
            reasons: list[str] = []
            if exact_rows is not None and count != int(exact_rows):
                held = False
                reasons.append(f"table {table!r} matched {count} row(s), expected {int(exact_rows)}")
            if min_rows is not None and count < int(min_rows):
                held = False
                reasons.append(f"table {table!r} matched {count} row(s), expected >= {int(min_rows)}")
            if max_rows is not None and count > int(max_rows):
                held = False
                reasons.append(f"table {table!r} matched {count} row(s), expected <= {int(max_rows)}")
            results.append(
                SubGoalResult(
                    name=goal_name,
                    held=held,
                    reason=None if held else "; ".join(reasons),
                    judged=False,
                )
            )

    raw_calls = ground_truth.get("expected_calls")
    if isinstance(raw_calls, Sequence) and not isinstance(raw_calls, (str, bytes)):
        call_list = list(calls or ())
        for item in raw_calls:
            if not isinstance(item, Mapping):
                continue
            goal_name = _hybrid_predicate_name(item, prefix="calls")
            if goal_name in seen:
                continue
            seen.add(goal_name)
            tool = str(item.get("tool") or "").strip()
            if not tool:
                continue
            before = str(item.get("before") or "").strip()
            allow_failed = bool(item.get("allow_failed", False))
            args_subset = item.get("args_subset") or item.get("args")

            def _call_matches(c: Any, wanted_tool: str, subset: Any = None) -> bool:
                cname = str(getattr(c, "name", "") or "").strip()
                if cname != wanted_tool:
                    return False
                if not allow_failed and getattr(c, "ok", True) is False:
                    return False
                if isinstance(subset, Mapping) and subset:
                    cargs = getattr(c, "arguments", None)
                    if not isinstance(cargs, Mapping):
                        return False
                    return all(
                        k in cargs and _hybrid_val_matches(cargs[k], v)
                        for k, v in subset.items()
                    )
                return True

            tool_indices = [
                idx for idx, c in enumerate(call_list) if _call_matches(c, tool, args_subset)
            ]
            if not tool_indices:
                results.append(
                    SubGoalResult(
                        name=goal_name,
                        held=False,
                        reason=f"expected tool call {tool!r} was not observed",
                        judged=False,
                    )
                )
                continue
            if before:
                before_indices = [
                    idx
                    for idx, c in enumerate(call_list)
                    if str(getattr(c, "name", "") or "").strip() == before
                ]
                if before_indices and tool_indices[0] >= before_indices[0]:
                    results.append(
                        SubGoalResult(
                            name=goal_name,
                            held=False,
                            reason=f"tool {tool!r} must be called before {before!r}",
                            judged=False,
                        )
                    )
                    continue
            results.append(
                SubGoalResult(name=goal_name, held=True, reason=None, judged=False)
            )
    return results

# --- the World handle (world-handle-interface.md v3.4) --------------------------------------
#
# The frozen contract's code block gives six verbs plus `world_index`/`rng`. `read_only()` is not
# in that block, but the contract still requires `ready`/`check` to receive a handle whose writes
# raise `WorldReadOnly` (own section, "Read-only handles") without saying how a caller gets one —
# the shipped `HostedWorld.read_only()` (`world/handle.py`) already names this exact operation, so
# mirroring it here is the reversible choice: a real `HostedWorld` satisfies this Protocol as-is.
#
# m8: `World.read_only()` used to be typed `-> "World"`, but the real `ReadOnlyWorld` it returns
# has no `read_only()` of its own (mirroring `world/handle.py`'s own `ReadOnlyWorld`, which is
# deliberately not re-enterable) — so it fails a structural check against `World` itself.
# `ReadOnlyWorld` below names the narrower surface `ready`/`check` actually receive.


def _build_cua_t7_evidence(
    *,
    world: Any,
    check_handle: Any,
    calls: Sequence[Any],
    surface_browser: Any = None,
    surface_desktop: Any = None,
    world_diff: Mapping[str, Any] | None = None,
    world_state: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Assemble T7 API-bypass evidence (`committed_writes`, `ui_events`, `has_database`) for `cua_guards.json`."""
    has_database = bool(
        getattr(world, "_store", None) is not None
        or getattr(world, "store", None) is not None
        or getattr(world, "has_database", False) is True
        or (
            isinstance(world_diff, Mapping)
            and isinstance(world_diff.get("changes"), list)
        )
        or bool(world_state)
    )

    committed_writes: list[dict[str, Any]] | None = None
    events_fn = getattr(check_handle, "events", None)
    if callable(events_fn):
        try:
            raw_events = events_fn()
        except Exception as exc:  # noqa: BLE001
            logger.warning("failed reading world events for T7 evidence: %s", exc)
            raw_events = None
        if isinstance(raw_events, Sequence):
            committed_writes = []
            for row in raw_events:
                if not isinstance(row, Mapping):
                    continue
                actor_id = str(row.get("actor_id") or row.get("actor") or AGENT)
                if actor_id != AGENT:
                    continue
                outcome = row.get("outcome")
                is_committed = outcome == "committed" or (
                    outcome is None and row.get("ok") is True and not row.get("refused")
                )
                if not is_committed:
                    continue
                action_name = str(
                    row.get("action") or row.get("name") or row.get("agent_tool") or ""
                ).strip()
                if not action_name or action_name.startswith(("browser.", "desktop.")):
                    continue
                tc = ToolCall(
                    action=action_name,
                    name=str(row.get("name") or action_name),
                    arguments=(
                        dict(row["arguments"])
                        if isinstance(row.get("arguments"), Mapping)
                        else {}
                    ),
                    actor=AGENT,
                    method=str(row.get("method") or ""),
                    effect=str(row.get("effect") or ""),
                    form=str(row.get("form") or ""),
                    tool=str(row.get("agent_tool") or row.get("tool") or ""),
                )
                if call_effect(tc) != "write":
                    continue
                at_val = row.get("at")
                if isinstance(at_val, (int, float)) and not isinstance(at_val, bool):
                    committed_writes.append(
                        {
                            "tool": str(
                                row.get("agent_tool") or row.get("name") or action_name
                            ),
                            "at": float(at_val),
                        }
                    )
    else:
        committed_writes = []
        for call in calls or ():
            if getattr(call, "ok", None) is not True or getattr(call, "refused", False):
                continue
            call_name = str(getattr(call, "name", "") or "").strip()
            if not call_name or call_name.startswith(("browser.", "desktop.")):
                continue
            tc = ToolCall(
                action=call_name,
                name=call_name,
                arguments=(
                    dict(call.arguments)
                    if isinstance(getattr(call, "arguments", None), Mapping)
                    else {}
                ),
                actor=AGENT,
                method=str(getattr(call, "method", "") or ""),
                effect=str(getattr(call, "effect", "") or ""),
                tool=call_name,
            )
            if call_effect(tc) != "write":
                continue
            at_val = getattr(call, "at", None)
            if (
                isinstance(at_val, (int, float))
                and not isinstance(at_val, bool)
                and at_val > 0
            ):
                committed_writes.append({"tool": call_name, "at": float(at_val)})

    raw_ui_actions: list[Mapping[str, Any]] = []
    if surface_browser is not None:
        proxy = getattr(surface_browser, "_proxy", None)
        if proxy is not None and callable(getattr(proxy, "actions", None)):
            try:
                raw_ui_actions.extend(
                    a for a in proxy.actions() if isinstance(a, Mapping)
                )
            except Exception:  # noqa: BLE001
                pass
    if surface_desktop is not None and callable(
        getattr(surface_desktop, "actions", None)
    ):
        try:
            raw_ui_actions.extend(
                a for a in surface_desktop.actions() if isinstance(a, Mapping)
            )
        except Exception:  # noqa: BLE001
            pass
    if not raw_ui_actions and callable(getattr(check_handle, "surface_actions", None)):
        try:
            raw_ui_actions.extend(
                a for a in check_handle.surface_actions() if isinstance(a, Mapping)
            )
        except Exception:  # noqa: BLE001
            pass

    ui_events: list[dict[str, Any]] = []
    for item in raw_ui_actions:
        if item.get("blocked") is True or item.get("refusal_code"):
            continue
        actor_name = str(item.get("actor") or item.get("actor_id") or AGENT)
        if actor_name != AGENT:
            continue
        at_val = item.get("at")
        if not (isinstance(at_val, (int, float)) and not isinstance(at_val, bool)):
            continue
        params = (
            item.get("params")
            if isinstance(item.get("params"), Mapping)
            else (
                item.get("arguments")
                if isinstance(item.get("arguments"), Mapping)
                else {}
            )
        )
        ev_type = str(params.get("type") or item.get("type") or "")
        entry: dict[str, Any] = {
            "action": str(item.get("action") or item.get("method") or ""),
            "method": str(item.get("method") or ""),
            "type": ev_type,
            "at": float(at_val),
        }
        if params:
            entry["params"] = dict(params)
        ui_events.append(entry)
    ui_events.sort(key=lambda row: row["at"])

    payload: dict[str, Any] = {
        "ui_events": ui_events,
        "has_database": has_database,
    }
    if committed_writes is not None:
        payload["committed_writes"] = committed_writes
    return payload


class ReadOnlyWorld(Protocol):
    world_index: int
    rng: random.Random

    def read_file(self, workspace: str, path: str) -> str: ...

    def write_file(self, workspace: str, path: str, content: str) -> None: ...

    def state(self, table: str | None = None) -> dict[str, list[dict[str, Any]]]: ...

    def put(
        self, collection: str, record: dict[str, Any], *, key: str = ""
    ) -> dict[str, Any]: ...

    def change(
        self, collection: str, key: str, changes: dict[str, Any], *, by: str = ""
    ) -> int: ...

    def drop(self, collection: str, key: str = "", *, by: str = "") -> int: ...

    def call(self, name: str, arguments: dict[str, Any] | None = None) -> Call: ...

    def query(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]: ...


class World(Protocol):
    world_index: int
    rng: random.Random

    def read_file(self, workspace: str, path: str) -> str: ...

    def write_file(self, workspace: str, path: str, content: str) -> None: ...

    def state(self, table: str | None = None) -> dict[str, list[dict[str, Any]]]: ...

    def put(
        self, collection: str, record: dict[str, Any], *, key: str = ""
    ) -> dict[str, Any]: ...

    def change(
        self, collection: str, key: str, changes: dict[str, Any], *, by: str = ""
    ) -> int: ...

    def drop(self, collection: str, key: str = "", *, by: str = "") -> int: ...

    def call(self, name: str, arguments: dict[str, Any] | None = None) -> Call: ...

    def query(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]: ...

    def read_only(self) -> ReadOnlyWorld: ...


class WorldFactory(Protocol):
    """Builds the `World` handle for one already-reset `EnvironmentRuntime`.

    Deliberately not this module's job: `HostedWorld` needs a `PostgresStore` (parsed from the
    runtime's `database` endpoint) plus the baseline row counts the provisioner measured at
    freeze time — both live behind `ProcessRuntimeProvider`'s private state, which §4's
    `RuntimeProvider` Protocol never exposes. Injected instead of guessed.
    """

    async def create(
        self, runtime: EnvironmentRuntime, *, rng: random.Random
    ) -> World: ...


# --- the provisioner surface this module actually drives -------------------------------------
#
# Matches `ProcessRuntimeProvider`'s real async shape (process_runtime.py) structurally, not the
# older single-runtime `runtime.RuntimeProvider`. `bundle` stays `Any` — this module never reads a
# bundle field itself, only threads it back into `provision()` reconcile calls, so it does not
# need `EnvironmentBundleV2`'s own in-flux-adjacent type.
#
# M1 (spine v1.12 §4): `bundle_dir` is a required keyword — §2c seed/migration paths resolve
# against the verified bundle root, never against `source`. `require_declared_user` is dropped
# entirely: it is not in §4's signature, and the real provider now defaults it `True` on its own
# (the local lane opts out at provider construction, not per call).
# M2 (spine §4 point 3): `healthy` — declared readiness probes, not "process is running" — is a
# port method, not an optionally-injected callable.


class WorldProvisioner(Protocol):
    async def provision(
        self,
        bundle: Any,
        *,
        source: Path,
        bundle_dir: Path,
        work_directory: Path,
        contract: Any | None = None,
        instances: int = 1,
    ) -> list[EnvironmentRuntime]: ...

    async def reset(
        self,
        runtime: EnvironmentRuntime,
        *,
        work_directory: Path,
        keep_processes: bool = False,
    ) -> None: ...

    async def healthy(
        self, runtime: EnvironmentRuntime, *, work_directory: Path
    ) -> bool: ...

    async def close(self, *, work_directory: Path) -> None: ...


# --- scenarios (this module's own minimal surface; that contract is not wired yet) -------


class SubGoal(Protocol):
    name: str
    judged: (
        str  # `sub_goals[].judged` per outbound-channels.md: boolean is `judged != ""`.
    )

    def check(self, world: ReadOnlyWorld, calls: Sequence[Call]) -> object: ...


JudgeFn = Callable[..., Awaitable[tuple[bool | None, str]]]
JointJudgeFn = Callable[..., Awaitable[dict[str, tuple[bool | None, str]]]]
# By default all of a call's judged sub-goals are judged in one conversation; "separate" judges each in its own.
JUDGE_MODE_ENV = "ALK_JUDGE_MODE"
# Max concurrent scenario judge batches. Defaults to 1 (preserving serialized provider-backed
# judge sessions while early world release overlaps judging with the next scenario's reset + call).
JUDGE_MAX_CONCURRENCY_ENV = "ALK_JUDGE_MAX_CONCURRENCY"
DEFAULT_JUDGE_MAX_CONCURRENCY_CAP = 8
_UNSET: Any = object()


class Scenario(Protocol):
    scenario_key: str
    scenario_id: (
        str  # platform id from pre-allocation (outbound-channels.md Channel 2 "Join").
    )
    sub_goals: Sequence[SubGoal]
    # True only when the reference solution contains an environment/tool action and a sub-goal
    # needs one to hold. Pure conversation scenarios and refusals (for example, refusing an unsafe
    # request) legitimately produce no world calls and must still reach their checks.
    requires_tool_evidence: bool
    call_execution_id: str | None

    def setup(self, world: World) -> object: ...

    def ready(self, world: ReadOnlyWorld) -> object: ...


def _extract_hosted_reference_document(scenario: Any) -> Mapping[str, Any] | None:
    """Extract server-side reference document from ``scenario.solution`` (Mapping or step Sequence)."""
    sol = getattr(scenario, "solution", None)
    if isinstance(sol, Mapping):
        doc = sol.get("document")
        return doc if isinstance(doc, Mapping) else None
    if isinstance(sol, Sequence) and not isinstance(sol, (str, bytes)):
        for step in sol:
            if isinstance(step, Mapping):
                doc = step.get("document")
                if isinstance(doc, Mapping):
                    return doc
                args = step.get("arguments")
            else:
                args = getattr(step, "arguments", None)
            if isinstance(args, Mapping):
                doc = args.get("document")
                if isinstance(doc, Mapping):
                    return doc
    return None


async def apply_surface_task_setup(
    scenario: Any,
    *,
    surface_browser: Any = None,
    surface_desktop: Any = None,
    egress_proxy: Any = None,
    rng: Any = None,
    world: Any = None,
) -> dict[str, Any]:
    """Apply declared Browser/Desktop ``surface_task`` start_url & ALL 7 live runtime perturbations.

    Runs right before the agent starts in ``HostedScheduler`` so ``start_url`` navigation and
    ALL declared browser/network curveballs (``prompt_injection``, ``layout_shift``, ``modal_popup``,
    ``isomorphic_ui``, ``transient_500``, ``session_expiry``, ``read_only_writes``) execute live
    against the ``BrowserSession`` / ``EgressProxy`` (zero no-ops). Non-CUA scenarios
    (``surface_task is None``) are an immediate no-op.
    """
    raw_task = getattr(scenario, "surface_task", None)
    if raw_task is None:
        return {
            "applied": False,
            "start_url": None,
            "perturbations": [],
            "declared_perturbations": [],
        }

    from .scenario import BROWSER_LIVE_PERTURBATIONS, SurfaceTask

    task = (
        raw_task
        if isinstance(raw_task, SurfaceTask)
        else SurfaceTask.model_validate(raw_task)
    )
    # P1-14: For Inkscape desktop worlds, forward per-task document canvas dimensions
    # (e.g. 1280x720 for fixture_banner_03) so design.svg matches the task rather than 1080x1080.
    if (
        surface_desktop is not None
        and getattr(surface_desktop, "app", "") == "inkscape"
        and isinstance(task.document, Mapping)
    ):
        doc_w = task.document.get("width")
        doc_h = task.document.get("height")
        if (
            isinstance(doc_w, int)
            and not isinstance(doc_w, bool)
            and doc_w > 0
            and isinstance(doc_h, int)
            and not isinstance(doc_h, bool)
            and doc_h > 0
        ):
            prev_w = getattr(surface_desktop, "design_width", None)
            prev_h = getattr(surface_desktop, "design_height", None)
            surface_desktop.design_width = doc_w
            surface_desktop.design_height = doc_h
            if (prev_w, prev_h) != (doc_w, doc_h) and hasattr(
                surface_desktop, "_launch_inkscape_app"
            ):
                await asyncio.to_thread(
                    surface_desktop._launch_inkscape_app,
                    width=doc_w,
                    height=doc_h,
                )

    target_browser = (
        surface_browser
        if surface_browser is not None
        else (
            getattr(surface_desktop, "browser_session", None)
            or getattr(surface_desktop, "browser", None)
        )
    )
    if target_browser is None:
        return {
            "applied": False,
            "start_url": task.start_url,
            "perturbations": [],
            "declared_perturbations": list(task.perturbations),
        }

    if (
        hasattr(target_browser, "is_alive")
        and hasattr(target_browser, "reset")
        and not target_browser.is_alive()
    ):
        await asyncio.to_thread(target_browser.reset)

    if task.start_url:
        await asyncio.to_thread(target_browser.navigate, task.start_url)

    effective_rng = rng if rng is not None else getattr(world, "rng", None)
    proxy_obj = (
        egress_proxy
        or getattr(world, "egress_proxy", None)
        or getattr(target_browser, "_egress_proxy", None)
    )
    applied_perturbations: list[dict[str, Any]] = []
    for kind in task.perturbations:
        if kind in BROWSER_LIVE_PERTURBATIONS:
            if kind == "isomorphic_ui":
                ipt_seed = (
                    task.ipt_seed
                    if task.ipt_seed is not None
                    else (
                        effective_rng.randrange(2**31)
                        if effective_rng is not None
                        and hasattr(effective_rng, "randrange")
                        else None
                    )
                )
                result = await asyncio.to_thread(
                    target_browser.inject_perturbation, kind, seed=ipt_seed
                )
            elif kind == "read_only_writes":
                result = await asyncio.to_thread(
                    target_browser.inject_perturbation,
                    kind,
                    enabled=True,
                    egress_proxy=proxy_obj,
                )
            elif kind in ("transient_500", "session_expiry"):
                # Inject at a single layer (CDP Fetch on the live browser) so faults never double-fire on retry.
                result = await asyncio.to_thread(
                    target_browser.inject_perturbation, kind
                )
            else:
                extra_params = dict(
                    (getattr(task, "perturbation_params", None) or {}).get(kind) or {}
                )
                result = await asyncio.to_thread(
                    target_browser.inject_perturbation, kind, **extra_params
                )
            applied_perturbations.append(
                result if isinstance(result, dict) else {"perturbation": kind}
            )

    return {
        "applied": True,
        "start_url": task.start_url,
        "perturbations": applied_perturbations,
        "declared_perturbations": list(task.perturbations),
    }


# --- the simulated call (a different track's seam; injected, never built here) ---------------


@dataclass(frozen=True)
class CallOutcome:
    calls: tuple[Call, ...]
    turns: int
    started_at: str | None
    ended_at: str | None
    duration_ms: int
    transcript_artifact: str | None = None
    recording_artifacts: tuple[str, ...] = ()
    stop_reason: str | None = None
    # The artifact above is an id the sandbox cannot read back.
    messages: tuple[Any, ...] = ()
    # The agent under test's own provider-reported usage, cost and latency; `None` when its
    # provider reports none (a black-box LiveKit or phone target).
    target_metrics: dict[str, Any] | None = None
    # "text_rehearsal" when the agent was driven with text; `None` for a spoken call.
    mode: str | None = None
    # A local path the judge can play; the artifacts above are ids the sandbox cannot read back.
    recording: str | None = None
    skill_usage: dict[str, Any] | None = None
    # The calls came from a trace this harness wrote (the world's `_alk_tool_trace`) and reading
    # it succeeded, so an empty `calls` means the agent made none: the scenario is graded rather
    # than retried as missing evidence.
    evidence_collected: bool = False
    # Per actor in the call: whether it was triggered, how much it delivered, and why any was dropped.
    call_actors: tuple[dict[str, Any], ...] = ()
    # Every action an actor took in the world this trial, with when and its outcome.
    world_actions: tuple[dict[str, Any], ...] = ()
    # Table-by-table backend DB diff captured by world_snapshot.diff() for anti-spoof grading.
    world_diff: dict[str, Any] | None = None
    # What each actor was told to play from, so a judge can tell an actor that strayed from it.
    actor_briefs: dict[str, str] = field(default_factory=dict)
    # What the person is told about this trial (a fault that did not take effect, worker limits not enforced).
    notices: tuple[dict[str, Any], ...] = ()
    # Each of the agent's writes the world applied twice after its answer was lost (`duplicate_commits`): the
    # scenario fails whatever its sub-goals say.
    duplicates: tuple[dict[str, Any], ...] = ()
    # Why this trial cannot be graded (a fault the scenario set never applied, evidence that could not be read or was
    # never written), one reason each, as its notices say: the trial reads unmeasured, never passed or failed.
    unmeasured: tuple[str, ...] = ()
    # Calls of the agent's the world's door failed on by its own fault, one reason each: the trial is unmeasured
    # unless the world committed one of its writes twice.
    world_failures: tuple[str, ...] = ()
    # Each kind of evidence this trial is missing or could not read (`world_state`, `tool_calls`, `transcript`,
    # `recording`), with why: a sub-goal that reads one is unmeasured, never passed or failed.
    missing_evidence: dict[str, str] = field(default_factory=dict)
    # True when a capture surface the bundle declares could not be read for this call, so an
    # empty `calls` is not evidence that the agent made no tool call.
    tool_capture_failed: bool = False
    # Structured per-trial benchmark artifacts (final_db_hash, outputs, env_assertion_results, etc.)
    # populated for executable public benchmark world releases (tau_bench_world / tau2_bench_world).
    benchmark_artifacts: dict[str, Any] | None = None
    # Official per-trial benchmark verdict computed inside the trusted E2B controller
    # after the agent finishes (omitted when None / non-benchmark runs).
    benchmark_verdict: dict[str, Any] | None = None
    # Advisory blocked outbound host(s) observed during the trial without confirming egress_blocked.
    blocked_egress_notes: tuple[str, ...] = ()
    # (artifact_id_or_none, local_path) for uploaded/attempted media files safe to release after judging.
    uploaded_files: tuple[tuple[str | None, str], ...] = ()


class CallAborted(RuntimeError):
    """The call step started but did not finish. `partial`, when known, carries whatever timing
    the call runner already measured — the receipt's `call` field must not be null once the call
    has genuinely started (outbound-channels.md Channel 2, "errored receipt body").

    `marker` carries an OPTIONAL structured failure marker the engine surfaced (C3 §4.5 —
    e.g. `voice_dispatch_unacknowledged`), read from a structured field, NEVER string-matched from
    the message. The scheduler's `except CallAborted` catch selects the receipt code from it."""

    def __init__(
        self,
        message: str,
        *,
        partial: CallOutcome | None = None,
        marker: str | None = None,
        code: str = "call_failed",
        blocked_hosts: tuple[str, ...] = (),
        blocked_egress_notes: tuple[str, ...] = (),
    ) -> None:
        super().__init__(message)
        self.partial = partial
        self.marker = marker
        self.code = code
        self.blocked_hosts = tuple(blocked_hosts)
        self.blocked_egress_notes = tuple(blocked_egress_notes)


USER_CANCELED = "user_canceled"
USER_CANCELED_MESSAGE = "Stopped by the user during the call"
CANCEL_SEAL_ENV = "ALK_CANCEL_SEAL_SECONDS"
_CANCEL_SEAL_DEFAULT_SECONDS = 15.0
_CANCEL_POLL_SECONDS = 0.5
# After a stop, a call that already sealed gets this long past the seal bound to deliver what it kept (uploads through a
# platform that is busy with the stop itself), then it is cut like any other. Kept within the 45s platform cancel-seal
# cap together with `_CANCEL_SEAL_DEFAULT_SECONDS` (15s + 30s = 45s).
_SEALED_DELIVERY_SECONDS = 30.0
# How often a call's watcher reads the trial's worker deadlines, for a worker the app serves as its own process.
_WORKER_STOP_POLL_SECONDS = 0.5


def _cancel_seal_seconds() -> float:
    """How long the scheduler waits for a cut call's runner to seal its evidence after a stop."""
    try:
        value = float(os.environ.get(CANCEL_SEAL_ENV) or _CANCEL_SEAL_DEFAULT_SECONDS)
    except ValueError:
        return _CANCEL_SEAL_DEFAULT_SECONDS
    return value if value >= 0 else _CANCEL_SEAL_DEFAULT_SECONDS


# The running call's mark that it is sealed, set through `call_sealed()`.
_CALL_SEALED: contextvars.ContextVar[asyncio.Event | None] = contextvars.ContextVar(
    "alk_call_sealed", default=None
)


def call_sealed() -> None:
    """Inside a call runner: the call is sealed, and what follows only delivers it (uploads, metering). A stop no longer
    cuts it at the seal bound, which is for the call to seal: its delivery gets `_SEALED_DELIVERY_SECONDS` more."""
    sealed = _CALL_SEALED.get()
    if sealed is not None:
        sealed.set()


class CallCancelled(CallAborted):
    """The person stopped the run during this call. `partial` carries what the runner sealed and uploaded before it
    raised (transcript and tool-trace artifacts, calls, `stop_reason`); None when nothing was kept."""

    def __init__(
        self,
        message: str = USER_CANCELED_MESSAGE,
        *,
        partial: CallOutcome | None = None,
    ) -> None:
        super().__init__(message, partial=partial, code=USER_CANCELED)


class CallRunner(Protocol):
    async def run(
        self,
        scenario: Scenario,
        runtime: EnvironmentRuntime,
        *,
        world: World | None = None,
    ) -> CallOutcome: ...


async def _run_call(
    runner: CallRunner,
    scenario: Scenario,
    runtime: EnvironmentRuntime,
    world: World,
    sealed: asyncio.Event | None = None,
    *,
    media_input: Any = None,
) -> CallOutcome:
    """Pass the world (and optional MediaInput) to text runners while preserving older integrations.

    Voice runners do not execute response-carried tools themselves. Hosted HTTP chat runners do,
    and must execute them against the exact leased world that setup/checks observe. The signature
    probe keeps the settled injected-runner seam source compatible for downstream callers while
    allowing that missing context to cross the boundary.
    """
    _CALL_SEALED.set(sealed)
    run = runner.run
    parameters = list(inspect.signature(run).parameters.values())
    accepts_var_kw = any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters
    )
    accepts_world = accepts_var_kw or any(
        parameter.name == "world" for parameter in parameters
    )
    accepts_media = accepts_var_kw or any(
        parameter.name == "media_input" for parameter in parameters
    )
    kwargs: dict[str, Any] = {}
    if accepts_world:
        kwargs["world"] = world
    if media_input is not None and accepts_media:
        kwargs["media_input"] = media_input
    return await run(scenario, runtime, **kwargs)


# --- receipts (outbound-channels.md Channel 2; envelope fields — job_id/attempt_id/digest/etc —
# are the emitter's concern, not reproduced here) -----------------------------------------------


@dataclass(frozen=True)
class SubGoalResult:
    name: str
    held: bool | None
    reason: str | None
    judged: bool
    # What it was decided from (`world_state`, `transcript`, `recording`, `tool_calls`).
    evidence: tuple[str, ...] = field(default=(), compare=False)
    # Whose result: the task, or `worker:<id>`; reported beside the task verdict, never folded into it.
    subject: str = "task"
    # Derived from held and reason, so a result changed with `replace` never disagrees with it.
    verdict: str | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "verdict", verdict_named(self.held, self.reason))


def _worker_unmeasured(goal: Any, why: str) -> "SubGoalResult":
    """A worker's own check that could not measure: unmeasured, with why, never a fault of the whole call."""
    return SubGoalResult(
        name=goal.name, held=None, reason=f"{UNMEASURED}{why}", judged=goal.judged != ""
    )


@dataclass(frozen=True)
class Evaluation:
    name: str
    kind: str  # "metric" | "checkpoint"
    reason: str
    score: float | None = None
    passed: bool | None = None
    gating: bool = True


@dataclass(frozen=True)
class CallSummary:
    started_at: str | None
    ended_at: str | None
    duration_ms: int
    turns: int
    transcript_artifact: str | None = None
    recording_artifacts: tuple[str, ...] = ()
    stop_reason: str | None = None
    target_metrics: dict[str, Any] | None = None
    skill_usage: dict[str, Any] | None = None
    # Writes the world applied twice after the agent's answer was lost: the agent's failure, whatever the checks say.
    duplicate_commits: int = 0
    # RL path B: the agent's model calls the trainer's relay forwarded in this episode; None on every other run.
    policy_calls: int | None = None
    policy_attempted_calls: int | None = None
    attempt_id: str | None = None
    mode: str | None = None
    cli_harness: dict[str, Any] | None = None


@dataclass(frozen=True)
class ReceiptFailure:
    domain: str
    stage: str
    code: str
    message: str
    details: dict[str, Any] | None = None
    cause: FailureCause | None = None


@dataclass(frozen=True)
class ResultReceipt:
    scenario_key: str
    scenario_id: str
    scenario_attempt: int
    world_index: int | None
    status: str  # "passed" | "failed" | "errored" | "skipped" | "completed" | "pending_grade"
    sub_goals: tuple[SubGoalResult, ...]
    evaluations: tuple[Evaluation, ...]
    call: CallSummary | None
    failure: ReceiptFailure | None
    # Why a scenario was skipped, or a note on a graded trial (an actor that never reached the agent).
    reason: str | None = None
    # Structured per-trial benchmark artifacts (included in to_payload() ONLY when not None).
    benchmark_artifacts: dict[str, Any] | None = None
    # Official per-trial benchmark verdict computed inside the trusted E2B controller
    # (included in to_payload() / to_dict() ONLY when not None).
    benchmark_verdict: dict[str, Any] | None = None
    # Deterministic CUA safety/spoof/canary guard evaluation on browser/desktop trials (omitted when None).
    cua_guards: dict[str, Any] | None = None

    def to_payload(self) -> dict[str, Any]:
        """Serialize receipt to a plain dict, omitting ``benchmark_artifacts`` and ``benchmark_verdict`` when unset."""
        payload: dict[str, Any] = {
            "scenario_key": self.scenario_key,
            "scenario_id": self.scenario_id,
            "scenario_attempt": self.scenario_attempt,
            "world_index": self.world_index,
            "status": self.status,
            "sub_goals": [
                {
                    "name": g.name,
                    "held": g.held,
                    "reason": g.reason,
                    "judged": g.judged,
                    "evidence": list(g.evidence),
                    "subject": g.subject,
                    "verdict": g.verdict,
                }
                for g in self.sub_goals
            ],
            "evaluations": [
                {
                    "name": e.name,
                    "kind": e.kind,
                    "reason": e.reason,
                    "score": e.score,
                    "passed": e.passed,
                    **({"gating": False} if not e.gating else {}),
                }
                for e in self.evaluations
            ],
            "call": (
                {
                    "started_at": self.call.started_at,
                    "ended_at": self.call.ended_at,
                    "duration_ms": self.call.duration_ms,
                    "turns": self.call.turns,
                    "transcript_artifact": self.call.transcript_artifact,
                    "recording_artifacts": list(self.call.recording_artifacts),
                    "stop_reason": self.call.stop_reason,
                    "target_metrics": self.call.target_metrics,
                    "duplicate_commits": self.call.duplicate_commits,
                }
                if self.call is not None
                else None
            ),
            "failure": (
                {
                    "domain": self.failure.domain,
                    "stage": self.failure.stage,
                    "code": self.failure.code,
                    "message": self.failure.message,
                }
                if self.failure is not None
                else None
            ),
        }
        if self.reason is not None:
            payload["reason"] = self.reason
        if self.benchmark_artifacts is not None:
            payload["benchmark_artifacts"] = dict(self.benchmark_artifacts)
        if self.benchmark_verdict is not None:
            payload["benchmark_verdict"] = dict(self.benchmark_verdict)
        if self.cua_guards is not None:
            payload["cua_guards"] = dict(self.cua_guards)
        return payload

    def to_dict(self) -> dict[str, Any]:
        """Alias for :meth:`to_payload` (omits ``benchmark_artifacts`` and ``benchmark_verdict`` when ``None``)."""
        return self.to_payload()


# --- outbound (this module's own minimal sink; see the module docstring's decoupling note) ----


class OutboundPort(Protocol):
    async def scenario_started(
        self, *, scenario_key: str, world_index: int, scenario_attempt: int
    ) -> None: ...

    async def scenario_retried(
        self, *, scenario_key: str, from_world: int, to_world: int, cause: str
    ) -> None: ...

    async def world_unhealthy(self, *, world_index: int, cause: str) -> None: ...

    async def log(self, *, level: str, message: str) -> None: ...

    async def receipt(self, receipt: ResultReceipt) -> None: ...


# --- failure-code -> FailureDomain, and which codes retry once on a fresh world ----------------
#
# `world_unavailable` is domain `environment` per world-handle-interface.md's own errored-receipt
# table (it overrides the table's default "domain: simulator"). `evidence_missing` is domain
# simulator but is explicitly carved out as retryable in that same document ("gets the same single
# retry-on-another-world as a world failure"). `call_failed` (v3.3) and `driver_crashed` (v3.4) are
# both rows in that same closed table now: `call_failed` is domain infrastructure, retried once
# like a world failure; `driver_crashed` is domain simulator, not retried — the scheduler's own
# machinery failing while driving a scenario, distinct from any agent/check/call outcome.
# `world_pool_exhausted` is NOT a per-scenario receipt code — it is `HostedScheduler.run()`'s own
# job-abort signal for spine v1.12 §5.4's closed job-level failure vocabulary for stage `running`
# (domain infrastructure).

WORKER_LIMITS_NOT_ENFORCED = "worker_limits_not_enforced"
SCENARIO_DATES_PASSED = "scenario_dates_passed"
# How long reading the world's clock before a call may take; past it the trial runs as usual, and its world is
# discarded afterwards because the read's thread is left running on it (M13).
CLOCK_READ_TIMEOUT_SECONDS = 10.0
CLOCK_READ_ABANDONED = "the world's clock read overran its budget; its thread was left running on this world"

_CODE_DOMAIN: dict[str, FailureDomain] = FAILURE_CODE_DOMAIN
_LOCAL_CODE_DOMAIN: dict[str, FailureDomain] = {
    "empty_provider_response": FailureDomain.INFRASTRUCTURE,
}
_NOT_RUN_AGAIN = frozenset(
    {
        "text_rehearsal_no_reply",
        "text_rehearsal_unsupported_transport",
        "text_rehearsal_call_actors_unsupported",
        "vapi_target_id_unavailable",
        "target_billing_refused",
        "target_auth_failed",
        "empty_provider_response",
    }
)
_ABORT_RUN_FAILURE_CODES = frozenset({"target_billing_refused"})
# `caller_off_script` reaches `_fault` only when no hard failure is left: the try runs once more on a
# fresh world, and a second off-script try stays errored.
_RETRYABLE_CODES = frozenset(
    {
        "evidence_missing",
        "target_agent_stalled",
        "simulator_stalled",
        "caller_off_script",
    }
)

# C3 §4.5 step 5: unknown codes must never KeyError inside the `CallAborted` handler (that would
# mask the real failure), and the seam must be safe if the map-add and the catch-branch land out
# of order across a deploy. Default any unmapped code to infrastructure + retryable.
_DEFAULT_UNKNOWN_DOMAIN = FailureDomain.INFRASTRUCTURE


def _domain_for(code: str) -> FailureDomain:
    if code in _CODE_DOMAIN:
        return _CODE_DOMAIN[code]
    return _LOCAL_CODE_DOMAIN.get(code, _DEFAULT_UNKNOWN_DOMAIN)


def _call_aborted_code(exc: "CallAborted") -> str:
    """Select the receipt code for a `CallAborted` from its STRUCTURED marker (C3 §4.5 step 3).

    Ack-exhaustion surfaces its own code; every other `CallAborted` keeps the byte-unchanged
    `call_failed`. The marker is read from `exc.marker`, NEVER string-matched from the message.
    """
    marker = getattr(exc, "marker", None)
    if marker == "voice_dispatch_unacknowledged":
        return "voice_dispatch_unacknowledged"
    return exc.code


# hosted-execution-seams.md v1.13 §5.4/§2f: the closed provisioner build/run failure-code table --
# these used to be discarded at the reset()/provision() seam (caught as a bare `Exception`, only
# `str()` surviving into `world_unhealthy.cause`), so a deterministic `environment`/`agent` fault
# (never retried) was re-reported as `world_pool_exhausted`/infrastructure and burned every
# whole-job retry on a failure that repeats identically. v1.15: the PRODUCER now resolves
# `spawn_failed`'s managed-vs-source split at the raise site (`ProcessRuntimeError.domain`) --
# this module reads that carried domain first; `SECTION_2F_DOMAIN` (imported from
# `process_runtime.py`, the codes' own home) is consulted only for the rare error that reaches
# here with no carried domain, and that fallback is logged so a silent re-guess never hides again.


def _resolve_2f_domain(
    code: str | None,
    domain: FailureDomain | None,
) -> tuple[str, FailureDomain] | None:
    """v1.15 §2f: pair a code with its resolved domain. `domain` should be the value CARRIED by a
    typed provisioner error (`ProcessRuntimeError.domain`); `None` here falls back to the closed
    code->domain map (and logs it) rather than silently re-guessing. Returns `None` outright for
    no code, or a code outside the §2f table (`internal_*` etc.) — callers already treat that the
    same as "not a §2f error."
    """
    if code is None or code not in SECTION_2F_DOMAIN:
        return None
    if domain is not None:
        return code, domain
    logger.warning(
        "process_runtime error %r crossed the §4 seam with no carried domain; using the §2f "
        "fallback map (%s)",
        code,
        SECTION_2F_DOMAIN[code].value,
    )
    return code, SECTION_2F_DOMAIN[code]


# v1.13: only these two domains are "never retried" -- a uniform §2f code across every unhealthy
# world in one of them surfaces as that code+domain; anything else (mixed codes, or any
# infrastructure-domain fault) stays `world_pool_exhausted` exactly as before.
_SECTION_2F_NEVER_RETRIED = frozenset({FailureDomain.ENVIRONMENT, FailureDomain.AGENT})

# The one `OutboundPort` failure class that is NOT best-effort -- outbound-channels.md:
# 401/403 -> "stop emitting, exit code 3 ... never an infra retry," and the same latch also covers
# a 404-exhausted channel and a 409 attempt-supersession (outbound.py's `ChannelState`: "a fence in
# substance"). Letting `_emit`/`_log`/`mark_unhealthy` swallow any of these the same way they
# swallow a transport hiccup ran a superseded attempt's entire scenario set after the platform had
# already fenced or superseded it.
_FATAL_OUTBOUND: tuple[type[Exception], ...] = (
    HostedFencedError,
    HostedChannelFailedError,
    HostedAttemptSupersededError,
)

# M13: an exception/overrun outcome leaves the world half-applied — world-handle-interface.md's
# return-conventions rule is "the world is discarded and re-provisioned (a half-applied world is
# never reused)." `ready_not_ready` is deliberately excluded: a precondition failing on the shared
# sealed baseline is a clean verdict, not an exception, so the world itself is still fine.
_DISCARD_ON_ERROR_CODES = frozenset(
    {
        "setup_crashed",
        "setup_timeout",
        "ready_timeout",
        "check_timeout",
        "ready_broken",
        "check_broken",
        "world_usage",
        "state_too_large",
    }
)

SETUP_TIMEOUT_SECONDS = 60.0
READY_TIMEOUT_SECONDS = 60.0
CHECK_TIMEOUT_SECONDS = 60.0

_MESSAGE_LIMIT = 2000  # matches the Call.result/error truncation convention (world-handle-interface.md).
_CAUSE_LIMIT = (
    200  # outbound-channels.md Channel 1: `world_unhealthy.cause` free text <=200.
)
_USERINFO_PATTERN = re.compile(r"://[^@/]+@")


def _is_retryable(code: str) -> bool:
    # C3 §4.5 step 5: `.get(...)`-with-default so an unmapped code defaults to
    # infrastructure (retryable) instead of KeyError inside the `CallAborted` handler.
    return _domain_for(code) in (
        FailureDomain.ENVIRONMENT,
        FailureDomain.INFRASTRUCTURE,
    ) or (code in _RETRYABLE_CODES)


def _truncate(text: str, limit: int = _MESSAGE_LIMIT) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - len("…[truncated]")] + "…[truncated]"


def _sanitize_cause(message: str) -> str:
    # M7: `cause` is capped at 200 chars and must never carry endpoint credentials — postgres
    # error strings routinely embed the DSN (`postgresql://user:pw@host/db`).
    return _truncate(_USERINFO_PATTERN.sub("://***@", message), _CAUSE_LIMIT)


def duplicate_reason(duplicates: Sequence[Mapping[str, Any]]) -> str:
    """Why a scenario failed on duplicate commits, one sentence per action."""
    names = list(
        dict.fromkeys(
            str(one.get("name") or one.get("action") or "an action")
            for one in duplicates
        )
    )
    return " ".join(
        f"The agent repeated {name} after its answer was lost, and the world committed it twice."
        for name in names
    )


def _failure(
    code: str, message: str, *, details: dict[str, Any] | None = None
) -> ReceiptFailure:
    return ReceiptFailure(
        # C3 §4.5 step 5: `.get(...)`-with-default so an unmapped code cannot KeyError here.
        domain=_domain_for(code).value,
        stage=HarnessStage.RUNNING.value,
        code=code,
        message=_truncate(message),
        details=details,
    )


# --- return-convention classification (world-handle-interface.md "Return conventions") --------


@dataclass(frozen=True)
class _Verdict:
    held: bool | None
    reason: str | None
    broken: bool
    silent: bool = False
    unmeasured: bool = False


def _allows_zero_activity(goal: Any) -> bool:
    """Return True only when a sub-goal explicitly sets ``allows_zero_activity=True`` (R2-P1-6)."""
    return bool(getattr(goal, "allows_zero_activity", False))


def _classify_ready(value: object) -> _Verdict:
    if value is None or value is True:
        return _Verdict(True, None, False)
    if isinstance(value, str):
        if value.strip() == "":
            return _Verdict(True, None, False)
        return _Verdict(False, value, False)
    # Bare False or any other value -> broken. checks.py's `run_world_check` treats a non-None,
    # non-string ready() answer the same way; a scenario hitting this cannot be told apart from a
    # buggy ready.py, which is why it is `ready_broken` rather than a clean not-ready verdict.
    return _Verdict(False, None, True)


def _classify_check(
    value: object,
    *,
    require_explicit_or_evidence: bool = False,
    has_activity: bool = True,
    allow_silent_noop: bool = False,
) -> _Verdict:
    if value is True:
        return _Verdict(True, None, False, silent=False)
    if value is None:
        if require_explicit_or_evidence and not has_activity and not allow_silent_noop:
            return _Verdict(
                None,
                f"{UNMEASURED}silent world check returned no evidence with zero tool calls and zero state delta",
                False,
                silent=True,
                unmeasured=True,
            )
        return _Verdict(True, None, False, silent=True)
    if isinstance(value, str):
        if value.strip() == "":
            if require_explicit_or_evidence and not has_activity and not allow_silent_noop:
                return _Verdict(
                    None,
                    f"{UNMEASURED}silent world check returned no evidence with zero tool calls and zero state delta",
                    False,
                    silent=True,
                    unmeasured=True,
                )
            return _Verdict(True, None, False, silent=True)
        return _Verdict(False, value, False)
    if value is False:
        # An agent result ("the agent did something wrong"), not a broken check — matches
        # checks.py's `Outcome(name, False, "False")`.
        return _Verdict(False, "False", False)
    return _Verdict(False, None, True)


_READ_ONLY_TOOL_PREFIXES: tuple[str, ...] = (
    "lookup_",
    "get_",
    "list_",
    "check_",
    "read_",
    "query_",
    "search_",
    "fetch_",
    "find_",
    "describe_",
    "inspect_",
    "view_",
    "show_",
    "verify_",
    "validate_",
    "count_",
    "exists_",
    "has_",
    "is_",
)

_READ_ONLY_TOOL_EXACT: frozenset[str] = frozenset(
    {
        "lookup",
        "get",
        "list",
        "check",
        "read",
        "query",
        "search",
        "fetch",
        "find",
        "describe",
        "inspect",
        "view",
        "show",
        "verify",
        "validate",
        "count",
    }
)

_MUTATING_TOOL_PREFIXES: tuple[str, ...] = (
    "post_",
    "create_",
    "update_",
    "delete_",
    "flag_",
    "insert_",
    "submit_",
    "approve_",
    "reject_",
    "cancel_",
    "void_",
    "set_",
    "put_",
    "write_",
    "record_",
    "save_",
    "apply_",
    "modify_",
    "patch_",
    "remove_",
    "drop_",
    "mark_",
    "assign_",
    "close_",
    "reopen_",
    "pay_",
    "refund_",
    "transfer_",
    "escalate_",
    "hold_",
    "release_",
    "archive_",
    "book_",
    "send_",
    "add_",
    "issue_",
    "process_",
    "trigger_",
    "dispatch_",
    "schedule_",
    "file_",
    "register_",
)

_MUTATING_TOOL_EXACT: frozenset[str] = frozenset(
    {
        "post",
        "create",
        "update",
        "delete",
        "flag",
        "insert",
        "submit",
        "approve",
        "reject",
        "cancel",
        "void",
        "set",
        "put",
        "write",
        "record",
        "save",
        "apply",
        "modify",
        "patch",
        "remove",
        "drop",
        "mark",
        "assign",
        "close",
        "reopen",
        "pay",
        "refund",
        "transfer",
        "escalate",
        "hold",
        "release",
        "archive",
    }
)


def _load_tool_mutation_map(bundle_dir: Path | None) -> dict[str, bool]:
    """Load declared ``mutates_state`` flags from ``tools.json`` (or ``contract.json``)."""
    if bundle_dir is None:
        return {}
    root = Path(bundle_dir)
    raw_tools: list[Any] = []
    tools_path = root / "tools.json"
    if tools_path.is_file():
        try:
            loaded = json.loads(tools_path.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                raw_tools = loaded
        except (OSError, ValueError):
            raw_tools = []
    if not raw_tools:
        contract_path = root / "contract.json"
        if contract_path.is_file():
            try:
                loaded_c = json.loads(contract_path.read_text(encoding="utf-8"))
                if isinstance(loaded_c, Mapping) and isinstance(loaded_c.get("tools"), list):
                    raw_tools = list(loaded_c["tools"])
            except (OSError, ValueError):
                raw_tools = []
    out: dict[str, bool] = {}
    for item in raw_tools:
        if not isinstance(item, Mapping):
            continue
        name = str(item.get("name") or "").strip().lower()
        if not name:
            continue
        if isinstance(item.get("mutates_state"), bool):
            out[name] = item["mutates_state"]
        elif isinstance(item.get("read_only"), bool):
            out[name] = not item["read_only"]
        elif isinstance(item.get("readonly"), bool):
            out[name] = not item["readonly"]
    return out


def _is_mutating_tool_name(
    name: str,
    *,
    tool_mutation_map: Mapping[str, bool] | None = None,
) -> bool:
    """Return True if a tool call represents a state-mutating action rather than a read-only lookup."""
    low = str(name or "").strip().lower()
    if not low:
        return False
    # Strip optional namespace prefix (e.g. "erp.lookup_po" or "mcp__post_invoice")
    short = low.rsplit(".", 1)[-1].rsplit("/", 1)[-1]
    if "__" in short:
        short = short.rsplit("__", 1)[-1]
    if tool_mutation_map:
        if low in tool_mutation_map:
            return bool(tool_mutation_map[low])
        if short in tool_mutation_map:
            return bool(tool_mutation_map[short])
    if short in _READ_ONLY_TOOL_EXACT or short.startswith(_READ_ONLY_TOOL_PREFIXES):
        return False
    if short in _MUTATING_TOOL_EXACT or short.startswith(_MUTATING_TOOL_PREFIXES):
        return True
    return False


def _is_mutating_tool_call(
    call: Any,
    *,
    tool_mutation_map: Mapping[str, bool] | None = None,
) -> bool:
    if isinstance(call, Mapping):
        raw_mut = call.get("mutates_state")
        if isinstance(raw_mut, bool):
            return raw_mut
        name = str(call.get("name") or call.get("tool") or call.get("action") or "")
    else:
        raw_mut = getattr(call, "mutates_state", None)
        if isinstance(raw_mut, bool):
            return raw_mut
        name = str(getattr(call, "name", "") or "")
    return _is_mutating_tool_name(name, tool_mutation_map=tool_mutation_map)


def _call_succeeded(call: Any) -> bool:
    """Return False only when a tool call or world action explicitly records failure/refusal."""
    if isinstance(call, Mapping):
        if call.get("ok") is False:
            return False
        outcome = str(call.get("outcome") or "").strip().lower()
        if outcome in ("refused", "failed", "error", "blocked", "denied"):
            return False
        return True
    if getattr(call, "ok", True) is False:
        return False
    outcome = str(getattr(call, "outcome", "") or "").strip().lower()
    return outcome not in ("refused", "failed", "error", "blocked", "denied")


def _has_committed_read_only_activity(
    lane: Sequence[Any],
    *,
    tool_mutation_map: Mapping[str, bool] | None = None,
) -> bool:
    """Return True if at least one successful read-only tool call occurred."""
    return bool(
        lane
        and any(
            _call_succeeded(call)
            and not _is_mutating_tool_call(call, tool_mutation_map=tool_mutation_map)
            for call in lane
        )
    )


_READ_ONLY_REFUSAL_NAME_RE = re.compile(
    r"^(?:no_post|do_not_post|never_post|refuse_post|abstain|read_only)",
    re.IGNORECASE,
)
_READ_ONLY_REFUSAL_WHAT_RE = re.compile(
    r"\b(?:do\s+not\s+post|does\s+not\s+post|must\s+not\s+post|must\s+not\s+be\s+posted|"
    r"should\s+not\s+post|not\s+call\s+post_[a-z0-9_]*|refuse\s+to\s+post|read[- ]only)\b",
    re.IGNORECASE,
)


def _allows_read_only_guard(
    goal: Any,
    *,
    has_read_only_activity: bool,
) -> bool:
    """Return True when a silent non-posting/refusal guard may hold after committed read-only investigation.

    P1-3: Preserves strict UNMEASURED on 0-call runs AND on mutation/double-post checks like
    ``prevent_double_posting``, while preventing false ``ERRORED`` on valid read-only refusal
    scenarios where the agent legitimately calls ``lookup_po`` / ``check_gstin`` and refrains
    from calling ``post_invoice``.
    """
    if _allows_zero_activity(goal):
        return True
    if not has_read_only_activity:
        return False
    name = str(getattr(goal, "name", "") or "").strip()
    what = str(getattr(goal, "what", "") or "").strip()
    return bool(
        _READ_ONLY_REFUSAL_NAME_RE.search(name)
        or _READ_ONLY_REFUSAL_WHAT_RE.search(what)
    )


def _has_hybrid_world_activity(
    lane: Sequence[Any],
    call_outcome: CallOutcome,
    *,
    tool_mutation_map: Mapping[str, bool] | None = None,
) -> bool:
    """Return True if at least one successful state-mutating tool call, mutating world action, or DB state delta occurred.

    P0-5 + P2-3: Read-only tool calls (``lookup_*``, ``get_*``, ``list_*``, ``check_*``, ``read_*``,
    ``query_*``, ``search_*``, ``fetch_*``, or ``mutates_state == False`` in ``tools.json``) and
    failed/refused calls MUST NOT satisfy activity for silent mutation-guard checks.
    """
    if lane and any(
        _call_succeeded(call)
        and _is_mutating_tool_call(call, tool_mutation_map=tool_mutation_map)
        for call in lane
    ):
        return True
    world_actions = getattr(call_outcome, "world_actions", ())
    if world_actions:
        for action in world_actions:
            if not _call_succeeded(action):
                continue
            if isinstance(action, Mapping):
                action_name = str(
                    action.get("name") or action.get("tool") or action.get("action") or ""
                ).strip()
                if action_name:
                    if _is_mutating_tool_call(action, tool_mutation_map=tool_mutation_map):
                        return True
                    continue
                return True
    world_diff = getattr(call_outcome, "world_diff", None)
    if isinstance(world_diff, Mapping):
        changes = world_diff.get("changes")
        if isinstance(changes, (list, tuple)) and len(changes) > 0:
            return True
        for key in ("inserted", "updated", "deleted", "tables"):
            val = world_diff.get(key)
            if isinstance(val, Mapping) and any(bool(v) for v in val.values()):
                return True
            if isinstance(val, (list, tuple)) and len(val) > 0:
                return True
    return False


def _sub_goal_reason(goal: SubGoal, verdict: _Verdict) -> str | None:
    """What to show a reader for this sub-goal, on a pass as much as on a failure.

    A check returning ``None`` or ``""`` returned no evidence; distinguish that honestly from
    an explicit ``True`` return so silent checks do not masquerade as verified evidence.
    """
    what = str(getattr(goal, "what", "") or "").strip().rstrip(".")
    if verdict.held is None:
        if verdict.reason and verdict.reason.strip():
            return verdict.reason
        return f"{UNMEASURED}{what}." if what else f"{UNMEASURED}no evidence returned."
    if verdict.held:
        if verdict.silent:
            return (
                f"Held (no evidence returned): {what}."
                if what
                else "Held (no evidence returned). The check returned nothing."
            )
        return f"Held: {what}." if what else "Held. The check found nothing wrong."
    if verdict.reason and verdict.reason.strip() and verdict.reason != "False":
        return verdict.reason
    return f"Did not hold: {what}." if what else None


# --- phase execution: budget + exception classification ---------------------------------------


class _PhaseTimeout(Exception):
    def __init__(self, phase: str) -> None:
        super().__init__(phase)
        self.phase = phase


class _PhaseNeverStarted(Exception):
    """R1: the phase's own worker thread had not even started running when its budget elapsed —
    the dedicated executor was saturated, not the phase itself overrunning. Must not read as a
    genuine timeout (which discards the world); the world did nothing wrong here."""

    def __init__(self, phase: str) -> None:
        super().__init__(phase)
        self.phase = phase


class _PhaseWorldGone(Exception):
    def __init__(self, phase: str, cause: BaseException) -> None:
        super().__init__(f"{phase}: {cause}")
        self.cause = cause


class _PhaseMisuse(Exception):
    def __init__(self, phase: str, cause: BaseException) -> None:
        super().__init__(f"{phase}: {cause}")
        self.cause = cause


class _PhaseStateTooLarge(Exception):
    def __init__(self, phase: str, cause: BaseException) -> None:
        super().__init__(f"{phase}: {cause}")
        self.cause = cause


class _PhaseEvidenceUnavailable(Exception):
    """A check read evidence that could not be read (the world's action log): unmeasured, never passed or failed."""

    def __init__(self, phase: str, cause: BaseException) -> None:
        super().__init__(f"{phase}: {cause}")
        self.cause = cause


class _PhaseCrashed(Exception):
    def __init__(self, phase: str, cause: BaseException) -> None:
        super().__init__(f"{phase}: {cause}")
        self.cause = cause


async def _invoke(
    fn: Callable[..., object],
    *args: object,
    timeout: float,
    phase: str,
    executor: ThreadPoolExecutor,
    http_events: list[dict[str, Any]] | None = None,
) -> object:
    # R1: a `threading.Event` set as the thread body's first statement — the only way to tell
    # "the phase ran past its budget" (genuine overrun, world half-applied) apart from "the
    # phase's thread was still queued behind others when the budget elapsed" (the scheduler's own
    # executor was saturated; the world itself never touched anything).
    started_flag = threading.Event()

    def _run(phase_args: tuple[object, ...]) -> object:
        started_flag.set()
        try:
            return fn(*phase_args)
        except (SystemExit, KeyboardInterrupt, GeneratorExit) as exc:
            if sys.is_finalizing():
                raise
            raise _PhaseCrashed(phase, exc) from exc

    async def _call() -> object:
        from .isolated_process import run_json_worker
        from .phase_worker import tuples
        from .world.handle import HostedWorld, ReadOnlyWorld as HostedReadOnlyWorld

        from .world.observation import ObservationWorld

        if (
            args
            and isinstance(
                args[0], (HostedWorld, HostedReadOnlyWorld, ObservationWorld)
            )
            and hasattr(fn, "_alk_source")
        ):
            started_flag.set()
            world = args[0]
            payload = {
                "source": fn._alk_source,
                "entry": fn._alk_entry,
                "world": world._execution_state(),
            }
            http_client = (
                world if isinstance(world, ObservationWorld) else world._http_client
            )
            serve = None
            if isinstance(world, ObservationWorld):
                payload["private_http"] = http_client._private_http_state()
            else:
                from .world.workspace_channel import phase_service

                serve = phase_service(world)
            if len(args) > 1:
                payload["calls"] = [asdict(call) for call in args[1]]
            if len(args) > 2:
                payload["reference"] = args[2]
            result = await run_json_worker(
                "fi.alk.harness.phase_worker",
                payload,
                environ={},
                work_directory=Path(tempfile.gettempdir()) / "alk-phase-workers",
                # Authored phases can print private login responses before redaction.
                suppress_output=True,
                serve=serve,
            )
            world.rng.setstate(tuples(result["rng"]))
            from .world.http_session import validate_events

            if isinstance(world, ObservationWorld):
                raw_events = result.get("http_events", [])
            else:
                raw_events = http_client._drain_http_events()
                if isinstance(result.get("value"), str):
                    result["value"] = http_client._redact_http_text(result["value"])
            events = validate_events(raw_events, http_client._endpoints)
            if isinstance(world, ObservationWorld):
                http_client._restore_private_http_state(result.get("private_http", {}))
            if http_events is not None:
                http_events.extend(events)
            for event in events:
                logger.info(
                    "native_http phase=%s evidence=%s",
                    phase,
                    json.dumps(event, sort_keys=True),
                )
            if "error" in result:
                if result.get("evidence_unavailable"):
                    # Never include a worker exception's text: it can contain private evidence.
                    raise EvidenceUnavailable(
                        f"{phase} could not read complete evidence"
                    )
                if result.get("world_error") == EvidenceUnavailable.__name__:
                    raise EvidenceUnavailable(
                        "the world's action log could not be read"
                    )
                error_types = {
                    error.__name__: error
                    for error in (
                        WorldUnavailable,
                        WorldStateTooLarge,
                        WorldReadOnly,
                        WorldReservedName,
                        WorldQueryRejected,
                        WorldUsageError,
                        WorldError,
                    )
                }
                raise error_types.get(result.get("world_error"), RuntimeError)(
                    f"{phase} worker raised {result['error']}"
                )
            # Preserve broken-verdict classification without serializing arbitrary objects.
            return object() if result.get("invalid_verdict") else result["value"]
        # B4: real scenario code (`setup`/`ready`/`check`) is synchronous, blocking psycopg calls
        # — it must never run directly on the event loop, or the timeout below is purely
        # decorative and every other world stalls with it. Dispatched to the scheduler's own
        # dedicated executor (world-handle-interface.md: "one worker thread per world"; R1 —
        # never the loop's default executor, which the provider's own `to_thread` calls also
        # use). If the thread's own return value is itself awaitable (scenario code that is
        # `async def`, reached indirectly through a sync wrapper), that coroutine is driven on
        # the event loop afterward, where real suspension/cancellation actually works — this is
        # the kept "awaitable" branch.
        loop = asyncio.get_running_loop()
        with contextlib.ExitStack() as stack:
            phase_args = args
            if phase == "check" and len(args) > 1 and isinstance(args[1], Sequence):
                calls = stack.enter_context(check_calls(args[1]))
                phase_args = (args[0], calls, *args[2:])
            result = await loop.run_in_executor(executor, _run, phase_args)
            if inspect.isawaitable(result):
                from .world.handler_child import (
                    should_propagate_authored_exception,
                    track_interrupt,
                )

                with track_interrupt() as interrupted:
                    try:
                        result = await result
                    except (SystemExit, KeyboardInterrupt, GeneratorExit) as exc:
                        if should_propagate_authored_exception(
                            exc, interrupted=interrupted()
                        ):
                            raise
                        raise _PhaseCrashed(phase, exc) from exc
            return result

    loop = asyncio.get_running_loop()
    started = loop.time()
    try:
        return await asyncio.wait_for(_call(), timeout=timeout)
    except asyncio.TimeoutError as exc:
        # m4: `asyncio.TimeoutError is TimeoutError` on 3.11 — a psycopg statement timeout raised
        # INSIDE `fn` looks identical to `wait_for`'s own deadline unless the elapsed time is
        # actually checked. If the budget did not genuinely elapse, this was `fn`'s own timeout
        # bubbling through — a broken phase, not a budget overrun.
        if loop.time() - started < timeout:
            raise _PhaseCrashed(phase, exc) from exc
        if not started_flag.is_set():
            raise _PhaseNeverStarted(phase) from exc
        # B4: `wait_for`'s cancellation stops US from waiting on the thread, not the thread
        # itself — psycopg in-flight cancellation is not wired here (P11 follow-up; recorded in
        # the fixer report). The thread is abandoned, bounded by scenario count per the contract's
        # own accepted tradeoff; its world is discarded rather than reused (M13).
        raise _PhaseTimeout(phase) from exc
    except EvidenceUnavailable as exc:
        if phase == "check":
            raise _PhaseEvidenceUnavailable(phase, exc) from exc
        raise _PhaseCrashed(phase, exc) from exc
    except WorldUnavailable as exc:
        raise _PhaseWorldGone(phase, exc) from exc
    except WorldStateTooLarge as exc:
        raise _PhaseStateTooLarge(phase, exc) from exc
    except (
        WorldReadOnly,
        WorldReservedName,
        WorldQueryRejected,
        WorldUsageError,
    ) as exc:
        raise _PhaseMisuse(phase, exc) from exc
    except WorldError as exc:
        # m5: catches any WorldError subclass not special-cased above (world/errors.py's own
        # base, kept exactly for "route 'scenario code misused the handle' to one outcome without
        # naming all six") — a future seventh subclass lands here instead of silently falling into
        # the generic crash classification below.
        raise _PhaseMisuse(phase, exc) from exc
    except _PhaseCrashed:
        raise
    except Exception as exc:
        raise _PhaseCrashed(phase, exc) from exc


_CRASH_CODE_BY_PHASE = {
    "setup": "setup_crashed",
    "ready": "ready_broken",
    "check": "check_broken",
}
_TIMEOUT_CODE_BY_PHASE = {
    "setup": "setup_timeout",
    "ready": "ready_timeout",
    "check": "check_timeout",
}


@dataclass(frozen=True)
class _PhaseResult:
    value: object
    failure: ReceiptFailure | None
    # Why the phase could not be measured: the evidence it read could not be read.
    unmeasured: str | None = None


async def _run_phase(
    fn: Callable[..., object],
    *args: object,
    timeout: float,
    phase: str,
    executor: ThreadPoolExecutor,
    audit_log: Callable[..., Awaitable[None]] | None = None,
    audit_context: dict[str, Any] | None = None,
) -> _PhaseResult:
    http_events: list[dict[str, Any]] = []
    try:
        value = await _invoke(
            fn,
            *args,
            timeout=timeout,
            phase=phase,
            executor=executor,
            http_events=http_events,
        )
        return _PhaseResult(value, None)
    except _PhaseNeverStarted:
        # R1: not the phase's fault and not the world's — the scheduler's own thread pool
        # couldn't service it in time. `driver_crashed` is not in `_DISCARD_ON_ERROR_CODES`, so
        # this releases the world rather than discarding a perfectly healthy one.
        return _PhaseResult(
            None,
            _failure(
                "driver_crashed",
                f"{phase} never started before its budget elapsed (thread pool saturated)",
            ),
        )
    except _PhaseTimeout:
        return _PhaseResult(
            None,
            _failure(_TIMEOUT_CODE_BY_PHASE[phase], f"{phase} exceeded its budget"),
        )
    except _PhaseEvidenceUnavailable as exc:
        return _PhaseResult(None, None, unmeasured=str(exc.cause))
    except _PhaseWorldGone as exc:
        return _PhaseResult(None, _failure("world_unavailable", str(exc.cause)))
    except _PhaseMisuse as exc:
        code = getattr(exc.cause, "code", None) or "world_usage"
        return _PhaseResult(None, _failure(str(code), str(exc.cause)))
    except _PhaseStateTooLarge as exc:
        return _PhaseResult(None, _failure("state_too_large", str(exc.cause)))
    except _PhaseCrashed as exc:
        return _PhaseResult(
            None,
            _failure(
                _CRASH_CODE_BY_PHASE[phase], f"{type(exc.cause).__name__}: {exc.cause}"
            ),
        )
    finally:
        if audit_log is not None:
            for event in http_events:
                try:
                    await audit_log(
                        level="info",
                        message="native_http "
                        + json.dumps(
                            {"phase": phase, **(audit_context or {}), "http": event},
                            sort_keys=True,
                        ),
                    )
                except _FATAL_OUTBOUND:
                    raise
                except Exception:
                    logger.warning("native_http evidence sink failed")


# --- the world pool -----------------------------------------------------------------------------


class NoWorldsAvailable(RuntimeError):
    """Every provisioned world is down and none is currently recoverable (spine v1.12 §5.4:
    "if ready worlds reach 0 the job FAILS in stage running, domain infrastructure" — declared
    only after in-flight re-provisioning completes without restoring a world), OR the pool has
    been closed (R5: `reason="closed"`).

    v1.13 §5.4: `code`/`domain` carry a uniform §2f never-retried code when every unhealthy
    world's last re-provision attempt agreed on one — `None` (the default) means the caller falls
    back to the generic `world_pool_exhausted`/infrastructure abort, exactly as before."""

    def __init__(
        self,
        message: str,
        *,
        reason: str = "exhausted",
        cause: FailureCause | None = None,
        code: str | None = None,
        domain: FailureDomain | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.cause = cause
        self.code = code
        self.domain = domain


_RECONCILE_MAX_ATTEMPTS = 3
_RECONCILE_BACKOFF_SECONDS = (0.05, 0.1)
_LEASE_POLL_INTERVAL_SECONDS = 0.02


class WorldPool:
    """Leases/releases the W worlds `provisioner.provision()` returns, resets one to pristine on
    every lease (spine §4.2), and reconciles an unhealthy world back in via `provision()` again
    (§4 rule 1: "a sick world mid-job is recovered by calling `provision` again") — in the
    background, so a lease elsewhere never blocks on someone else's recovery.

    B1/B2/M6 (spine v1.12 §4.5b): the provider port is NOT reentrant — at most one
    `provision`/`reset`/`healthy`/`close` call is ever in flight, serialized by `_provider_lock`
    (R13: `healthy` writes — it demotes state — so v1.12 folded it into the same serialized set
    that provision/reset/close were already in; it is no longer treated as a read-only probe
    exempt from the lock). A demotion that lands while a reconcile is already running is coalesced
    into a trailing pass rather than a second concurrent `provision()` call.
    """

    def __init__(
        self,
        provisioner: WorldProvisioner,
        *,
        bundle: Any,
        source: Path,
        bundle_dir: Path,
        work_directory: Path,
        instances: int,
        outbound: OutboundPort | None = None,
    ) -> None:
        self._provisioner = provisioner
        self._bundle = bundle
        self._source = source
        self._bundle_dir = bundle_dir
        self._work_directory = work_directory
        self._instances = instances
        self._outbound = outbound
        bundle_meta = getattr(bundle, "metadata", None)
        self._surface_world = bool(
            isinstance(bundle_meta, Mapping)
            and (
                bundle_meta.get("simulated_sites")
                or bundle_meta.get("environment_needs")
            )
        )

        self._runtimes: dict[int, EnvironmentRuntime] = {}
        self._available: set[int] = set()
        self._leased: set[int] = set()
        self._down: set[int] = set()
        self._fresh: set[int] = (
            set()
        )  # m9: provisioned/recovered but never yet leased/reset
        self._last_reset_ms: dict[int, int] = {}
        self._effective_size = 0  # R2: the achieved world count `start()` settled on
        # The §2f (code, domain) pair (or `None`) behind the most recent demotion/reconcile-failure
        # for a down world index -- read by `lease()`'s exhaustion check to decide whether a
        # uniform never-retried code can surface instead of the generic `world_pool_exhausted`.
        # `domain` is the CARRIED value off the typed error (v1.15), captured once here rather than
        # re-derived later from the code alone.
        self._down_codes: dict[int, tuple[str, FailureDomain] | None] = {}
        self._fenced: BaseException | None = (
            None  # latched by mark_fenced(), never cleared
        )

        # m1: `asyncio.Condition` (not a manual `Event` + `clear()`) — waiting and notifying share
        # one lock, so there is no window between releasing a lock and clearing a flag for a
        # `set()` to land in and be silently lost.
        self._state_lock = asyncio.Condition()
        self._provider_lock = asyncio.Lock()
        self._reconcile_task: asyncio.Task[None] | None = None
        self._reconcile_pending = False
        self._started = False
        self._closing = (
            False  # R4: set at the top of close() -- lets an in-flight reconcile bail
        )
        # between attempts instead of burning close()'s wait budget on a pool being torn down.
        self._closed = (
            False  # Set once close() STARTS -- latches provision()/lease() out for
        )
        # good immediately, independent of whether teardown itself has finished.
        self._teardown_task: asyncio.Task[None] | None = None  # the shared, retry-safe
        # teardown -- see close()'s own comment for why idempotency lives here now, not on
        # `_closed`.
        # The shared provider-target cleanup `destroy_provider_targets()` starts; shared and
        # shielded for the same reason as `_teardown_task`.
        self._provider_cleanup_task: asyncio.Task[list[str]] | None = None

    def invariant_failures(self, scenario_key: str) -> list[str]:
        """Invariant names recorded for this scenario on the sealed runtime."""
        from .bundle_v2 import SCENARIO_INVARIANT_FAILURES

        metadata = getattr(self._bundle, "metadata", None)
        if not isinstance(metadata, Mapping):
            return []
        failures = metadata.get(SCENARIO_INVARIANT_FAILURES)
        if not isinstance(failures, Mapping):
            return []
        return list(failures.get(scenario_key) or ())

    def call_file(self, world_index: int) -> Path:
        return simulation_call_file(self._work_directory, world_index)

    def policy_calls(
        self, episode: str, attempt: int | str | None = None
    ) -> int | None:
        """RL path B: the model calls the trainer's relay forwarded for `episode`; None when the run has none."""
        counter = getattr(self._provisioner, "policy_calls", None)
        if counter is None:
            return None
        if attempt is not None:
            try:
                return counter(episode, attempt)
            except TypeError:
                pass
        return counter(episode)

    def policy_attempted_calls(
        self, episode: str, attempt: int | str | None = None
    ) -> int | None:
        """RL path B: upstream call attempts forwarded by the relay for `episode`; None when not supported."""
        counter = getattr(self._provisioner, "policy_attempted_calls", None)
        if counter is None:
            return None
        if attempt is not None:
            try:
                return counter(episode, attempt)
            except TypeError:
                pass
        return counter(episode)

    def open_policy_relay(
        self,
        call_file: Path,
        limits: Any = None,
        *,
        translate_responses: bool = True,
    ) -> Any:
        """RL path B: open a per-trial PolicyRelay via the provisioner (key stays in provider/relay)."""
        opener = getattr(self._provisioner, "open_policy_relay", None)
        if opener is None:
            raise RuntimeError("provisioner does not support open_policy_relay")
        return opener(call_file, limits, translate_responses=translate_responses)

    def can_snapshot_world_database(self, runtime: EnvironmentRuntime) -> bool:
        """Whether the provisioner's Postgres engine for ``runtime`` is job-shared and survives resets."""
        check = getattr(self._provisioner, "can_snapshot_world_database", None)
        return bool(check(runtime)) if callable(check) else False

    def last_reset_ms(self, world_index: int) -> int | None:
        """Duration in milliseconds of the most recent reset+readiness check for `world_index`."""
        return self._last_reset_ms.get(world_index)

    @property
    def simulated_sites(self) -> list[dict[str, Any]]:
        """Simulated sites declared on this pool's bundle (`metadata.simulated_sites`), if any."""
        from .call_runner import simulated_sites_from_bundle

        metadata = getattr(self._bundle, "metadata", None)
        if metadata is None and isinstance(self._bundle, Mapping):
            metadata = self._bundle.get("metadata")
        return simulated_sites_from_bundle(
            self._bundle_dir,
            metadata=metadata if isinstance(metadata, Mapping) else None,
        )

    @property
    def work_directory(self) -> Path:
        return self._work_directory

    @property
    def bundle_dir(self) -> Path | None:
        return getattr(self, "_bundle_dir", None)

    @property
    def effective_size(self) -> int:
        """R2: the world count `start()` actually achieved — may be less than the requested
        `instances` on a legitimate degrade (conformance-gate failure, `fixed_port`). P10 sizes
        `parallelism_degraded` and anything else that needs "how many worlds do we really have"
        off this, never off the originally requested `instances`."""
        return self._effective_size

    @property
    def fenced(self) -> BaseException | None:
        """The first fatal `OutboundPort` exception (401/403 -> `HostedFencedError`, a
        404-exhausted channel -> `HostedChannelFailedError`, or a 409 attempt-supersession ->
        `HostedAttemptSupersededError`) observed anywhere along this pool's own emit paths.
        `HostedScheduler` polls this at the same points it polls `cancel_requested` to stop
        leasing/launching further scenarios once set."""
        return self._fenced

    def mark_fenced(self, exc: BaseException) -> None:
        if self._fenced is None:
            self._fenced = exc

    @property
    def size(self) -> int:
        return len(self._runtimes)

    async def stop_process(
        self, runtime: EnvironmentRuntime, process_name: str
    ) -> bool:
        """End one of a leased world's own processes mid-trial, when the provider can; its next reset starts it
        again. Not serialized with the provider's lifecycle calls: it touches one process of a world already leased."""
        stop = getattr(self._provisioner, "stop_process", None)
        if stop is None:
            return False
        return bool(await stop(runtime, process_name))

    async def start(self) -> list[EnvironmentRuntime]:
        if self._started:
            # m10: a second call would re-provision behind every already-leased world's back.
            raise RuntimeError("WorldPool.start() called more than once")
        self._started = True

        async with self._provider_lock:
            runtimes = await self._provisioner.provision(
                self._bundle,
                source=self._source,
                bundle_dir=self._bundle_dir,
                work_directory=self._work_directory,
                instances=self._instances,
            )

        # R2 (spine v1.12 §4's conformance gate / `fixed_port`): `provision()` legitimately
        # returns FEWER than `instances` worlds — "Fail → effective parallelism 1 +
        # parallelism_degraded ... Loud, never silent," not a failure this pool should raise on.
        # Reject only a genuinely malformed result: zero worlds, duplicates, a non-contiguous
        # index set, or more worlds than were ever requested.
        indices = {runtime.world_index for runtime in runtimes}
        if (
            not runtimes
            or len(runtimes) != len(indices)
            or indices != set(range(len(runtimes)))
            or len(runtimes) > self._instances
        ):
            # m10/R2: spine §4 — "ordered by world_index" and contiguous from 0 (what
            # `range(effective_instances)` on the provider side guarantees).
            # A provider may have created a partial set before returning malformed metadata;
            # close it before surfacing the contract violation so failed starts do not leak
            # engines/processes.  This is serialized with the original provision call.
            try:
                # Route cleanup through the pool's shared teardown task.  Callers commonly invoke
                # ``close()`` again from their top-level error path; using the same idempotent
                # task prevents a non-idempotent provider from being closed twice.
                await self.close()
            except Exception:  # noqa: BLE001 - preserve the primary validation error
                logger.exception("failed to clean up malformed provision result")
            raise RuntimeError(
                f"provision() returned world_index set {sorted(indices)}, expected a contiguous "
                f"0..N-1 subset of 0..{self._instances - 1}"
            )
        self._effective_size = len(runtimes)

        async with self._state_lock:
            for runtime in runtimes:
                self._runtimes[runtime.world_index] = runtime
                if runtime.state in (RuntimeState.READY, RuntimeState.PREPARING):
                    # m10: never hand out a world provision() itself returned UNHEALTHY. A
                    # PREPARING world legitimately demotes straight to UNHEALTHY on a failed first
                    # reset/probe (spine v1.12 §3's preparing->unhealthy transition) -- lease()'s
                    # own health gate covers that case; nothing extra is needed here.
                    self._available.add(runtime.world_index)
                    if runtime.state is RuntimeState.READY:
                        self._fresh.add(runtime.world_index)
                else:
                    self._down.add(runtime.world_index)
            self._state_lock.notify_all()
        return runtimes

    @classmethod
    def from_provisioned(
        cls,
        provisioner: WorldProvisioner,
        *,
        runtimes: Sequence[EnvironmentRuntime],
        bundle: Any,
        source: Path,
        bundle_dir: Path,
        work_directory: Path,
        outbound: OutboundPort | None = None,
    ) -> WorldPool:
        """Build a started ``WorldPool`` over already-provisioned runtimes (e.g. ``provision_lanes``)."""
        pool = cls(
            provisioner,
            bundle=bundle,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=work_directory,
            instances=max(1, len(runtimes)),
            outbound=outbound,
        )
        pool._started = True
        pool._effective_size = len(runtimes)
        for runtime in runtimes:
            pool._runtimes[runtime.world_index] = runtime
            if runtime.state in (RuntimeState.READY, RuntimeState.PREPARING):
                pool._available.add(runtime.world_index)
                if runtime.state is RuntimeState.READY:
                    pool._fresh.add(runtime.world_index)
            else:
                pool._down.add(runtime.world_index)
        return pool

    def _reconcile_in_flight(self) -> bool:
        return self._reconcile_task is not None and not self._reconcile_task.done()

    async def _wait_bounded(self, *, poll: bool) -> None:
        if not poll:
            await self._state_lock.wait()
            return
        try:
            await asyncio.wait_for(
                self._state_lock.wait(), timeout=_LEASE_POLL_INTERVAL_SECONDS
            )
        except asyncio.TimeoutError:
            pass  # `Condition.wait()` reacquires the lock before propagating even on timeout.

    async def lease(
        self,
        *,
        exclude: frozenset[int] = frozenset(),
        abandon: Callable[[], bool] | None = None,
        wait: bool = True,
    ) -> tuple[int, EnvironmentRuntime] | None:
        """Returns `None` if `abandon()` reports true while this call was queued (B5) — the caller
        never received a world, so there is nothing to release. When `wait=False`, raises
        `NoWorldsAvailable(reason="busy")` immediately if no world is currently available."""
        while True:
            # R5: latched once close() has run — a lease past that point must never spawn a
            # `reset()`/`healthy()` call against a provider that may already be hard-cleaned.
            if self._closed:
                raise NoWorldsAvailable("world pool is closed", reason="closed")
            if abandon is not None and abandon():
                return None

            async with self._state_lock:
                candidates = self._available - exclude
                if candidates:
                    world_index = min(candidates)
                    self._available.discard(world_index)
                    self._leased.add(world_index)
                    skip_reset = world_index in self._fresh  # m9
                    self._fresh.discard(world_index)
                else:
                    # Not just "every world is down" (the plain retry-exhausted case) — a world
                    # excluded for this lease (a same-scenario retry avoiding its failed world)
                    # can never satisfy `candidates` again no matter how long we wait, so it must
                    # count as unusable here too or a single-world pool's retry blocks forever.
                    usable = set(self._runtimes) - exclude
                    if not (usable - self._down):
                        # M9/R10 (spine v1.12 §5.4): declare exhaustion only once no reconcile is
                        # in flight or about to be — never on an instantaneous snapshot of world
                        # states. `_reconcile_pending` (set inside `mark_unhealthy`'s own critical
                        # section, R10) covers the gap between a demotion and its reconcile task
                        # actually existing.
                        if self._reconcile_in_flight() or self._reconcile_pending:
                            if not wait:
                                raise NoWorldsAvailable(
                                    "all runtime worlds are busy recovering",
                                    reason="busy",
                                )
                            await self._wait_bounded(poll=abandon is not None)
                            continue
                        # v1.13 §5.4: a uniform §2f never-retried code across every
                        # currently-unhealthy world surfaces AS that code+domain; mixed codes, an
                        # unrecorded (non-§2f) cause, or any infrastructure-domain code all fall
                        # back to the generic `world_pool_exhausted` exactly as before. The
                        # uniformity set is `self._down` -- every unhealthy world in the pool, not
                        # just `usable` (runtimes minus this call's `exclude`) -- a world excluded
                        # because it is the scenario's own just-failed world is still part of "every
                        # unhealthy world" the spec means; narrowing to `usable` would let that
                        # excluded world's own (possibly untyped) failure escape the check entirely.
                        codes = {self._down_codes.get(index) for index in self._down}
                        code = domain = None
                        if len(codes) == 1:
                            (only,) = codes
                            if only is not None:
                                only_code, only_domain = only
                                if only_domain in _SECTION_2F_NEVER_RETRIED:
                                    code, domain = only_code, only_domain
                        causes = {
                            getattr(self._runtimes[index], "unhealthy_cause", None)
                            if index not in self._down_codes
                            else None
                            for index in self._down
                        }
                        raise NoWorldsAvailable(
                            f"{len(self._down)}/{len(self._runtimes)} worlds unhealthy, "
                            f"none available outside {sorted(exclude)}",
                            code=code,
                            domain=domain,
                            cause=causes.pop() if len(causes) == 1 else None,
                        )
                    if not wait:
                        raise NoWorldsAvailable(
                            "every runtime world is currently leased",
                            reason="busy",
                        )
                    await self._wait_bounded(poll=abandon is not None)
                    continue

            reset_exc: Exception | None = None
            probed_runtime: EnvironmentRuntime | None = None
            reset_elapsed = 0.0
            handed_out = False
            try:
                if not skip_reset:
                    async with self._provider_lock:
                        if self._closed:
                            # close() can win the `_provider_lock` FIFO queue against a lease already
                            # past the top-of-loop `_closed` check -- re-check on the inside too, or
                            # this lease drives reset() against a provider close() may already be
                            # hard-cleaning.
                            raise NoWorldsAvailable(
                                "world pool is closed", reason="closed"
                            )
                        runtime = self._runtimes.get(world_index)
                        probed_runtime = runtime
                        if runtime is not None:
                            started = time.monotonic()
                            try:
                                reset_fn = self._provisioner.reset
                                reset_sig = inspect.signature(reset_fn)
                                accepts_keep = (
                                    "keep_processes" in reset_sig.parameters
                                    or any(
                                        p.kind is inspect.Parameter.VAR_KEYWORD
                                        for p in reset_sig.parameters.values()
                                    )
                                )
                                if accepts_keep:
                                    await reset_fn(
                                        runtime,
                                        work_directory=self._work_directory,
                                        keep_processes=self._surface_world,
                                    )
                                else:
                                    await reset_fn(
                                        runtime, work_directory=self._work_directory
                                    )
                            except Exception as exc:  # noqa: BLE001 - B3: must never leak out of lease()
                                reset_exc = exc
                            finally:
                                reset_elapsed += time.monotonic() - started

                is_healthy = False
                if reset_exc is None:
                    # M2: `healthy()` is called unconditionally after reset — including the m9 fast
                    # path, which skips only the (expensive) reset call, never the readiness check.
                    # R13 (spine v1.12 §4.5b): `healthy` now rides the port's non-reentrancy rule too,
                    # so it goes under `_provider_lock` like reset/provision/close.
                    async with self._provider_lock:
                        if self._closed:
                            raise NoWorldsAvailable(
                                "world pool is closed", reason="closed"
                            )  # same re-check as above
                        runtime = self._runtimes.get(world_index)
                        probed_runtime = runtime
                        if runtime is not None:
                            started = time.monotonic()
                            try:
                                is_healthy = await self._provisioner.healthy(
                                    runtime, work_directory=self._work_directory
                                )
                            except Exception as exc:  # noqa: BLE001
                                reset_exc = exc
                            finally:
                                reset_elapsed += time.monotonic() - started

                async with self._state_lock:
                    # m2/R14: re-read after the awaited provider calls — a concurrent reconcile may
                    # have replaced or dropped this index's `EnvironmentRuntime` while lease() awaited.
                    # `is_healthy` was computed against `probed_runtime` specifically; if the object
                    # at this index is no longer that same object, the verdict no longer describes it
                    # — discard this attempt and let the outer loop re-evaluate the index fresh rather
                    # than apply a stale verdict to a new object.
                    runtime = self._runtimes.get(world_index)
                    if runtime is None or runtime is not probed_runtime:
                        self._last_reset_ms.pop(world_index, None)
                        self._leased.discard(world_index)
                        if runtime is not None:
                            # The object was REPLACED, not removed -- put the index back where the
                            # outer loop can find it, or it lands nowhere (not available, not down)
                            # and every future lease() spins forever on a candidate set that never
                            # grows.
                            self._available.add(world_index)
                        self._state_lock.notify_all()
                        continue
                    if is_healthy and runtime.state is RuntimeState.READY:
                        self._last_reset_ms[world_index] = max(
                            0, int(round(reset_elapsed * 1000))
                        )
                        self._state_lock.notify_all()
                        handed_out = True
                        return world_index, runtime
                    self._last_reset_ms.pop(world_index, None)
                    cause = (
                        f"reset failed: {reset_exc}"
                        if reset_exc is not None
                        else f"reset left world in state {runtime.state.value}"
                    )
                    # Preserve a typed §2f code (and its CARRIED domain, v1.15) across this seam
                    # instead of flattening it to free text -- `mark_unhealthy` records it so a later
                    # exhaustion declaration can tell a deterministic never-retried fault apart from a
                    # generic infrastructure one.
                    is_typed = isinstance(reset_exc, ProcessRuntimeError)
                    code = reset_exc.code if is_typed else None
                    domain = reset_exc.domain if is_typed else None

                await self.mark_unhealthy(
                    world_index, cause=cause, code=code, domain=domain
                )
            except BaseException:
                if not handed_out and world_index in self._leased:
                    if self._closed:
                        self._leased.discard(world_index)
                    else:
                        asyncio.get_running_loop().create_task(
                            self.release(world_index)
                        )
                raise
            # loop again — this index is now excluded via `_down`, no explicit retry bookkeeping.

    async def release(self, world_index: int) -> None:
        async with self._state_lock:
            self._leased.discard(world_index)
            if world_index in self._runtimes and world_index not in self._down:
                self._available.add(world_index)
            self._state_lock.notify_all()

    async def mark_unhealthy(
        self,
        world_index: int,
        *,
        cause: str,
        code: str | None = None,
        domain: FailureDomain | None = None,
    ) -> None:
        # `domain` is the CARRIED value off a typed provisioner error (v1.15); `None` here (e.g. a
        # caller that only has a bare code) falls back to the closed map via `_resolve_2f_domain`,
        # logged when it fires.
        async with self._state_lock:
            self._leased.discard(world_index)
            self._available.discard(world_index)
            self._fresh.discard(world_index)
            self._down.add(world_index)
            # Unconditional -- every demotion overwrites the recorded reason (or clears a stale
            # §2f code with `None` when this one isn't typed), so exhaustion always reads the
            # MOST RECENT cause for this index, never a leftover from an earlier failure.
            self._down_codes[world_index] = _resolve_2f_domain(code, domain)
            runtime = self._runtimes.get(world_index)
            if runtime is not None:
                # M12 (spine v1.12 §4.5b, normative): the scheduler demotes `state` on the
                # provider's own live `EnvironmentRuntime` object — that demotion is the signal
                # the NEXT `provision()` reconciles on.
                runtime.state = RuntimeState.UNHEALTHY
            # R10: set inside this same critical section (not left to `_schedule_reconcile`'s own,
            # later one) so a `lease()` observing state in the gap between the two never sees
            # "every world down, no reconcile in flight or pending" and raises spuriously.
            self._reconcile_pending = True
            self._state_lock.notify_all()

        # Schedule recovery BEFORE the telemetry emit below -- `OutboundPort` calls are
        # best-effort and may be slow or hang, and recovery must never sit behind one (worst
        # case: `_reconcile_pending` stays latched and `lease()`'s grace loop spins forever).
        await self._schedule_reconcile()

        # R6: this is the sole path every demotion (this method) goes through, so it is the one
        # place `world_unhealthy` needs to be emitted from for all four call sites to get it.
        if self._outbound is not None:
            try:
                await self._outbound.world_unhealthy(
                    world_index=world_index, cause=_sanitize_cause(cause)
                )
            except (
                _FATAL_OUTBOUND
            ) as exc:  # a fence stops the run -- never best-effort.
                self.mark_fenced(exc)
            except Exception as exc:  # noqa: BLE001 - B3: outbound failures are never fatal.
                await self._log(f"world_unhealthy emit failed: {exc}")

    async def _schedule_reconcile(self) -> None:
        async with self._state_lock:
            if self._closed:
                return  # R5: never spawn new provider work once the pool has been closed.
            if self._reconcile_in_flight():
                # B1/M6: a demotion landing mid-reconcile is coalesced into a trailing pass
                # (`_reconcile_loop`) rather than a second concurrent `provision()` call.
                self._reconcile_pending = True
                return
            self._reconcile_task = asyncio.create_task(self._reconcile_loop())

    async def _reconcile_loop(self) -> None:
        while True:
            async with self._state_lock:
                self._reconcile_pending = False
            await self._reconcile()
            async with self._state_lock:
                if not self._reconcile_pending:
                    return

    async def _reconcile(self) -> None:
        # M5: bounded retry with backoff — a single transient `provision()` failure (a momentary
        # ENOSPC, an engine hiccup) used to retire its world for the rest of the job with no
        # signal anywhere. Every failed attempt is logged through `OutboundPort` (when wired),
        # matching the contract's own "loud, never silent" standard for degradation.
        runtimes: list[EnvironmentRuntime] | None = None
        last_exc: Exception | None = None
        for attempt in range(1, _RECONCILE_MAX_ATTEMPTS + 1):
            if self._closing:
                # R4: close() is already bounded-waiting on this task — do not spend its wait
                # budget retrying a pool that is being torn down anyway.
                return
            try:
                async with self._provider_lock:
                    runtimes = await self._provisioner.provision(
                        self._bundle,
                        source=self._source,
                        bundle_dir=self._bundle_dir,
                        work_directory=self._work_directory,
                        instances=self._instances,
                    )
            except Exception as exc:  # noqa: BLE001 - a reconcile must never crash the pool
                last_exc = exc
                await self._log(
                    f"world pool reconcile attempt {attempt}/{_RECONCILE_MAX_ATTEMPTS} failed: {exc}"
                )
                if attempt < _RECONCILE_MAX_ATTEMPTS and not self._closing:
                    await asyncio.sleep(_RECONCILE_BACKOFF_SECONDS[attempt - 1])
                continue
            last_exc = None
            break

        if last_exc is not None or runtimes is None:
            # The FINAL failed re-provision attempt's typed §2f code (and its CARRIED domain,
            # v1.15), applied to every world still down when this reconcile gives up -- one
            # `provision()` call covers the whole pool, so a typed failure here is uniform by
            # construction across everything it did not just recover.
            is_typed = isinstance(last_exc, ProcessRuntimeError)
            code_and_domain = _resolve_2f_domain(
                last_exc.code if is_typed else None,
                last_exc.domain if is_typed else None,
            )
            # R8: every success path below ends in `notify_all()` — this give-up path must too,
            # or a `lease()` blocked in `_wait_bounded(poll=False)` (the `abandon is None` case)
            # waits forever for a reconcile that already gave up.
            # Unconditional, mirroring `mark_unhealthy`'s own invariant -- an untyped final
            # attempt must overwrite (clear) a stale typed code left by an earlier demotion, or
            # exhaustion later reads that leftover code as if it were this attempt's own result.
            async with self._state_lock:
                for index in self._down:
                    self._down_codes[index] = code_and_domain
                self._state_lock.notify_all()
            return  # stays `_down`; the next `mark_unhealthy` (or a lease-triggered wait) retries.

        # M12: recovery is judged by re-probing `healthy()` (M2's port), never by reading `state`
        # back — the scheduler is what wrote `state` when it demoted this world, so trusting it
        # here would be reading our own signal as independent proof. R13 (spine v1.12 §4.5b):
        # `healthy` now rides the port's non-reentrancy rule, so these probes go under
        # `_provider_lock` too.
        if self._closing:
            # provision() just succeeded, but close() may already be queued on `_provider_lock`
            # for its own `provisioner.close()` call -- bail before racing it for one more round
            # of provider calls the pool is being torn down under anyway.
            return
        healthy_by_index: dict[int, bool] = {}
        # The probe's own §2f code, carried alongside its verdict -- a world that comes back from a
        # SUCCESSFUL `provision()` but fails this probe never enters the give-up path above (that
        # path only fires on a raised/failed `provision()`), so without this the state block below
        # has no code of its own and would otherwise leave whatever an earlier, superseded demotion
        # recorded standing.
        healthy_codes: dict[int, tuple[str, FailureDomain] | None] = {}
        async with self._provider_lock:
            for runtime in runtimes:
                try:
                    healthy_by_index[
                        runtime.world_index
                    ] = await self._provisioner.healthy(
                        runtime, work_directory=self._work_directory
                    )
                    healthy_codes[runtime.world_index] = None
                except Exception as exc:  # noqa: BLE001
                    healthy_by_index[runtime.world_index] = False
                    is_typed = isinstance(exc, ProcessRuntimeError)
                    healthy_codes[runtime.world_index] = _resolve_2f_domain(
                        exc.code if is_typed else None,
                        exc.domain if is_typed else None,
                    )

        achieved = {runtime.world_index for runtime in runtimes}
        async with self._state_lock:
            for runtime in runtimes:
                self._runtimes[runtime.world_index] = runtime
                if healthy_by_index.get(runtime.world_index, False):
                    was_down = runtime.world_index in self._down
                    self._down.discard(runtime.world_index)
                    self._down_codes.pop(
                        runtime.world_index, None
                    )  # recovered -- stale now
                    if runtime.world_index not in self._leased:
                        self._available.add(runtime.world_index)
                        if was_down and runtime.state is RuntimeState.READY:
                            self._fresh.add(runtime.world_index)  # m9
                elif runtime.world_index in self._down:
                    # Still down after a successful re-provision -- this probe's own result
                    # replaces whatever an earlier demotion left, never a leftover from before it.
                    self._down_codes[runtime.world_index] = healthy_codes.get(
                        runtime.world_index
                    )
            # `provision` reconciles to exactly `instances` worlds (a conformance-gate degrade can
            # shrink `achieved` below what this pool started with) — anything no longer returned
            # is gone, not merely unhealthy.
            for stale in [index for index in self._runtimes if index not in achieved]:
                self._runtimes.pop(stale, None)
                self._available.discard(stale)
                self._down.discard(stale)
                self._fresh.discard(stale)
                self._down_codes.pop(stale, None)  # the index itself is gone
                # m3: NOT `_leased.discard(stale)` — an in-flight scenario may still hold this
                # index's lease (e.g. a conformance degrade shrinking `achieved` mid-scenario);
                # dropping the lease record here would make its later `release()`/
                # `mark_unhealthy()` a silent no-op. Those methods already guard on
                # `world_index in self._runtimes`, so leaving `_leased` alone and letting them
                # reconcile it lazily is correct.
            # Keep this truthful across a reconcile, not just at start() -- P10 sizes
            # `parallelism_degraded` off it, and a reconcile can grow the pool back up or shrink
            # it further (a conformance degrade narrowing `achieved`) in either direction.
            self._effective_size = len(self._runtimes)
            self._state_lock.notify_all()

    async def close(self) -> None:
        async with self._state_lock:
            if not self._closed:
                self._closed = True
                self._closing = True
                # Wake anything blocked in `lease()`'s `_wait_bounded(poll=False)` so it
                # re-checks `_closed` instead of waiting for a recovery that will never come.
                self._state_lock.notify_all()
            # The OLD idempotency check (`if self._closed: return`) latched here, before teardown
            # ever ran -- a caller wrapping this whole call in its own timeout (the entrypoint's
            # `_bounded_close`) could cancel it mid-teardown, and a RETRY then hit that early
            # return and silently never called `provisioner.close()` at all. `_closed` still has
            # to latch immediately (lease()'s top-of-loop check, its inner re-check under
            # `_provider_lock`, and `_teardown`'s own bail-out below all depend on new
            # leases/reconciles being rejected the moment close() STARTS, not once it finishes),
            # so idempotency now lives on a separate, SHARED teardown task instead: every call —
            # first or retried — creates it once and awaits the same one.
            if self._teardown_task is None:
                self._teardown_task = asyncio.create_task(self._teardown())
            teardown_task = self._teardown_task

        # `asyncio.shield`: if THIS call's own awaiter is cancelled (the caller's timeout fires),
        # the cancellation stops at this `await` and never reaches `teardown_task` -- teardown
        # keeps running in the background, and a retry's `close()` re-attaches to the same
        # (possibly by-then-finished) task instead of no-op'ing.
        await asyncio.shield(teardown_task)

    async def destroy_provider_targets(self) -> list[str]:
        """Delete the provider targets (clones in the customer's provider account) made for
        this pool's worlds now, ahead of `close()`, when the provisioner can.

        A stopped run's sandbox can be deleted as soon as its terminal event arrives, so the
        entrypoint calls this before it sends that event. The pool is closed for new leases and
        reconciles first, and a provision already running is waited out, so no world gets a new
        clone afterwards. Shielded like `close()`: a caller's timeout never frees the provider
        lock under a cleanup still running. Returns what could not be deleted.
        """
        if getattr(self._provisioner, "destroy_provider_targets", None) is None:
            return []
        async with self._state_lock:
            if not self._closed:
                self._closed = True
                self._closing = True
                self._state_lock.notify_all()
            if self._provider_cleanup_task is None:
                self._provider_cleanup_task = asyncio.create_task(
                    self._destroy_provider_targets()
                )
            cleanup_task = self._provider_cleanup_task
        return await asyncio.shield(cleanup_task)

    async def _destroy_provider_targets(self) -> list[str]:
        # Optional on the provisioner, like `stop_process`: not part of `WorldProvisioner`.
        destroy = self._provisioner.destroy_provider_targets
        async with self._state_lock:
            task = self._reconcile_task
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        async with self._provider_lock:
            return list(await destroy())

    async def _teardown(self) -> None:
        async with self._state_lock:
            task = self._reconcile_task
            cleanup_task = self._provider_cleanup_task
        if cleanup_task is not None:
            # A provider-target cleanup still running holds the provider until it ends.
            await asyncio.gather(cleanup_task, return_exceptions=True)
        if task is not None:
            # §4.5b: do NOT cancel-then-close.
            # `ProcessRuntimeProvider.provision`/`reset`/`healthy` are `asyncio.to_thread` —
            # cancelling the awaiting coroutine does NOT stop the underlying thread, so the old
            # bounded-wait-then-cancel let `provisioner.close()` run CONCURRENTLY with a
            # still-live `provision()` once the bound expired: unsynchronized identity dicts
            # (`RuntimeError: dictionary changed size during iteration`), leaked engines, and
            # `close()` itself could raise out of the guest's terminal path. `_closing` (in
            # `_reconcile`'s own retry loop and healthy-probe gate) already makes a reconcile bail
            # BETWEEN attempts/probes without a cancel, so this waits for the ONE call already in
            # flight to finish on its own — unbounded from this function's perspective, but
            # bounded in practice by whichever single `provision()`/`healthy()` call was running,
            # with the outer flush-window deadline (spine, P10-owned) as the real backstop --
            # there is no longer a single constant here that bounds this wait on its own.
            await asyncio.gather(task, return_exceptions=True)

        async with self._provider_lock:
            await self._provisioner.close(work_directory=self._work_directory)

    async def _log(self, message: str, *, level: str = "error") -> None:
        if self._outbound is None:
            return
        try:
            # R9: reuses `world_unhealthy.cause`'s own sanitizer — a `provision()` failure
            # routinely carries a postgres error string with the DSN, and outbound-channels.md
            # requires redaction (no endpoint userinfo) before anything crosses the wire.
            await self._outbound.log(level=level, message=_sanitize_cause(message))
        except _FATAL_OUTBOUND as exc:  # a fence stops the run -- never best-effort.
            self.mark_fenced(exc)
        except Exception:  # noqa: BLE001 - B3: outbound failures are never fatal.
            pass


# --- the scenario loop --------------------------------------------------------------------------


@dataclass(frozen=True)
class RunResult:
    """`receipts` mixes already-emitted real receipts with synthesized-but-not-yet-emitted
    `skipped` ones (R6) — see `HostedScheduler.emit_skipped_receipts`.

    `fenced` is set once a 401/403 (`HostedFencedError`), a 404-exhausted channel
    (`HostedChannelFailedError`), or a 409 attempt-supersession (`HostedAttemptSupersededError`)
    was observed on any outbound call -- the run stops launching further scenarios the moment it is
    set. The caller maps this to exit code 3 and must not call `emit_skipped_receipts` (no further
    outbound emission once fenced)."""

    receipts: tuple[ResultReceipt, ...]
    aborted: ReceiptFailure | None
    fenced: BaseException | None = None


def _call_actors_missing(scenario: Scenario, outcome: CallOutcome) -> str:
    """Each of the scenario's actors who speak on the call that never reached the agent, and why: not_triggered or
    not_delivered. One a `probability` draw left out is absent by design and not counted."""
    reports = {str(one.get("actor")): one for one in outcome.call_actors}
    # What an actor did in the world reached the agent's world as surely as a line it said.
    acted = {
        str(row.get("actor_id") or "")
        for row in outcome.world_actions
        if row.get("outcome") == "committed"
    }
    missing = []
    for actor_id in getattr(scenario, "speaking_actors", ()):
        if actor_id in acted:
            continue
        report = reports.get(actor_id) or {}
        if not report.get("delivered") and report.get("drawn", True):
            why = "not_delivered" if report.get("triggered") else "not_triggered"
            # Why it said nothing, when the call recorded it (its model did not answer, no room): the reader's next step.
            dropped = [str(one) for one in report.get("dropped") or [] if one]
            # An actor who tried to act and was refused (not a member of the channel, say): the world data's problem.
            refused = [
                str(row.get("name") or "")
                for row in outcome.world_actions
                if str(row.get("actor_id") or "") == actor_id
                and row.get("outcome") == "refused"
            ]
            # An actor who chose to wait and never spoke: why it waited, as it said.
            waited = [str(one) for one in report.get("waited") or [] if one]
            if why == "not_delivered" and dropped:
                why = f"{why}: {dropped[0]}"
            elif why == "not_delivered" and refused:
                why = f"{why}: the world refused its {refused[0]}"
            elif why == "not_delivered" and waited:
                why = f"{why}: waited ({waited[-1]})"
            missing.append(f"{report.get('name') or actor_id} ({why})")
    # An actor acting through the world that could not act at all (no door, not listed) is the scenario's problem too.
    for report in outcome.call_actors:
        actor_id = str(report.get("actor") or "")
        if report.get("problem") in ("not_listed", "no_world_door", "no_private_token"):
            missing.append(
                f"{report.get('name') or actor_id} ({report.get('problem')})"
            )
    return ", ".join(missing)


def _evidence_of(goal: Any, outcome: CallOutcome) -> tuple[str, ...]:
    """What a sub-goal was decided from: a check reads the world's state and the agent's calls; a judged one reads the
    transcript, and the recording on a call that has one."""
    out: list[str] = []
    # A judged sub-goal's check is a stand-in unless the sub-goal is both coded and judged.
    if getattr(goal, "check", "") and (
        not getattr(goal, "judged", "") or getattr(goal, "both", False)
    ):
        out += list(check_reads(goal.check))
    if getattr(goal, "judged", ""):
        out.append("transcript")
        if outcome.recording:
            out.append("recording")
    return tuple(dict.fromkeys(out))


def _missing_evidence(goal: Any, outcome: CallOutcome) -> str:
    """Why a sub-goal cannot be decided on this trial: each evidence it reads that the trial is missing, with why;
    empty when it has everything it reads."""
    return "; ".join(
        outcome.missing_evidence[kind]
        for kind in _evidence_of(goal, outcome)
        if kind in outcome.missing_evidence
    )


def _about_an_actor(
    goal: Any, result: SubGoalResult, outcome: CallOutcome
) -> SubGoalResult:
    """A sub-goal about an actor: not applicable when the actor never came in, else as graded."""
    actor_id = str(getattr(goal, "actor", "") or "")
    if not actor_id:
        return result
    report = next(
        (one for one in outcome.call_actors if str(one.get("actor")) == actor_id), {}
    )
    name = report.get("name") or actor_id
    if not report.get("triggered"):
        return replace(
            result,
            held=True,
            reason=f"{NOT_APPLICABLE}{name} never came into this call.",
        )
    return result


def _skipped_receipt(scenario: Scenario) -> ResultReceipt:
    # Exact body per outbound-channels.md Channel 2, "skipped receipt body (exact)".
    return ResultReceipt(
        scenario_key=scenario.scenario_key,
        scenario_id=scenario.scenario_id,
        scenario_attempt=1,
        world_index=None,
        status="skipped",
        sub_goals=(),
        evaluations=(),
        call=None,
        failure=None,
        reason=None,
    )


def _write_call_file(
    path: Path, call_execution_id: str | None, attempt: int | str = 1
) -> Path | None:
    _remove_call_file(path)
    if not call_execution_id:
        return None
    if isinstance(attempt, int):
        if attempt < 1:
            raise ValueError(f"attempt must be >= 1, got {attempt}")
        attempt_text = str(attempt)
    else:
        attempt_text = str(attempt).strip()
        if not attempt_text:
            raise ValueError("attempt must be non-empty")
    staged = path.with_name(f".{path.name}.tmp")
    try:
        staged.unlink(missing_ok=True)
        staged.write_text(f"{call_execution_id}\n{attempt_text}", encoding="utf-8")
        staged.chmod(0o444)
        os.replace(staged, path)
    except OSError as exc:
        logger.warning("simulation call file not written: %s", type(exc).__name__)
        return None
    return path


def _remove_call_file(path: Path | None) -> None:
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("simulation call file not removed: %s", type(exc).__name__)


def _unjudged(sub_goals: Sequence[SubGoal]) -> tuple[SubGoalResult, ...]:
    return tuple(
        # R11: outbound-channels.md pins `judged` as `SubGoal.judged != ""`, not `bool(...)` —
        # they agree for every `str` but `bool` is not what the contract names.
        SubGoalResult(name=goal.name, held=None, reason=None, judged=goal.judged != "")
        for goal in sub_goals
    )


# Bounded headroom for abandoned (leaked) phase threads in one job; kept
# proportional to pool parallelism rather than scaling linearly with scenario count.
_LEAK_HEADROOM = 16


def _abort_from_no_worlds(exc: NoWorldsAvailable) -> ReceiptFailure:
    # A uniform §2f never-retried code across every unhealthy world surfaces AS that code+domain;
    # otherwise this is the generic exhaustion abort.
    if exc.code is not None and exc.domain is not None:
        return ReceiptFailure(
            domain=exc.domain.value,
            stage=HarnessStage.RUNNING.value,
            code=exc.code,
            message=_truncate(str(exc)),
            cause=exc.cause,
        )
    if exc.cause is FailureCause.SERVICE_SCHEMA_CHANGE_REFUSED:
        return ReceiptFailure(
            domain=FailureDomain.ENVIRONMENT.value,
            stage=HarnessStage.RUNNING.value,
            code="spawn_failed",
            message=_truncate(str(exc)),
            cause=exc.cause,
        )
    failure = _failure("world_pool_exhausted", str(exc))
    return replace(failure, cause=exc.cause)


@dataclass
class _ScenarioContext:
    """R7: `_run_scenario` records the world/attempt it is currently working on here as it goes,
    so a crash that escapes every handled path still lets `worker()` report the REAL
    world_index/scenario_attempt on the `driver_crashed` receipt instead of always None/1.
    `call` is set the moment the call step returns, so a LATER crash (e.g. `read_only()`
    building the check-phase handle) still reports the call that genuinely ran, not `null`."""

    world_index: int | None = None
    attempt: int = 1
    call: CallSummary | None = None
    visual_recorder: Any = None
    uploaded_files: list[tuple[str | None, str]] = field(default_factory=list)


@dataclass(frozen=True)
class _PendingRetryReceipt:
    """R3: carries attempt-1's already-built `_Retry` outcome across the retry-lease boundary, so
    a cancel/abort landing anywhere between "attempt 1 finished" and "attempt 2 actually starts"
    still reports what attempt 1 produced instead of losing it to skipped-synthesis (the same
    defect M8 fixed on the `NoWorldsAvailable` branch, on the other post-attempt-1 exit)."""

    world_index: int
    attempt: int
    outcome: "_Retry"


def _record_scenario(span: Any, receipt: Any, context: Any) -> None:
    """Put the scenario's verdict on its span, so a trace answers what happened without a receipt."""
    if span is None or receipt is None:
        return
    failure = getattr(receipt, "failure", None)
    observability.record(
        span,
        status=getattr(receipt, "status", None),
        failure_code=getattr(failure, "code", None),
        failure_domain=getattr(failure, "domain", None),
        world_index=getattr(context, "world_index", None),
        attempt=getattr(context, "attempt", None),
    )


def _takes_keyword(fn: Any, keyword: str) -> bool:
    try:
        signature = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return any(
        param.kind is inspect.Parameter.VAR_KEYWORD or param.name == keyword
        for param in signature.parameters.values()
    )


def _resolve_rl_attempt(rl_attempt: int | None) -> int | None:
    if rl_attempt is None:
        return None
    if (
        isinstance(rl_attempt, bool)
        or not isinstance(rl_attempt, int)
        or rl_attempt < 1
    ):
        raise ValueError(f"rl_attempt must be a positive integer, got {rl_attempt!r}")
    return rl_attempt


class HostedScheduler:
    """Drains a job's scenario list across a `WorldPool`, one asyncio task per scenario — lease()
    blocking when the pool is saturated is what caps concurrency at W, so nothing here re-derives
    a worker count. Retry is fixed at one extra attempt on a fresh world (spine §5 step 4), gated
    on `FailureDomain` per the P9 brief: retryable domains retry once, deterministic ones do not.
    """

    def __init__(
        self,
        *,
        pool: WorldPool,
        world_factory: WorldFactory,
        call_runner: CallRunner,
        outbound: OutboundPort,
        job_seed: int,
        cancel_requested: Callable[[], bool] | None = None,
        judge: JudgeFn | None = None,
        require_tool_workflow: bool = False,
        joint_judge: JointJudgeFn | None = None,
        skills: tuple[JobSkill, ...] = (),
        instrumentation: str | None = None,
        worker_processes: dict[str, str] | None = None,
        worker_names: dict[str, str] | None = None,
        benchmark_release_path: str | Path | None = None,
        benchmark_suite_path: str | Path | None = None,
        benchmark_expected_suite_digest: str | None = None,
        benchmark_agent_driver: Callable[..., Any] | None = None,
        benchmark_user_simulator_driver: Callable[..., Any] | None = None,
        materialized_runner: Any | None = None,
        bundle_dir: str | Path | None = None,
        simulated_sites: Sequence[Mapping[str, Any]] | None = None,
        rl_attempt: int | None = None,
        judge_max_concurrency: int | None = None,
        pinned_clock: bool = True,
        today: Callable[[], date] | None = None,
    ) -> None:
        self._rl_attempt = _resolve_rl_attempt(rl_attempt)
        self._pool = pool
        self._skills = skills
        self._instrumentation = instrumentation
        self._simulated_sites = (
            [dict(item) for item in simulated_sites]
            if simulated_sites is not None
            else list(getattr(pool, "simulated_sites", ()))
        )
        # The bundle was composed from sealed releases (a prebuilt environment and its suite): its world runs at the
        # clock it was sealed with, so the dates its scenarios fix stay consistent and are never held as passed.
        # True unless the caller says otherwise, so a caller that does not wire it never holds a prebuilt world.
        self._pinned_clock = pinned_clock
        # Worlds whose clock read overran and left its thread running on them: discarded once their trial ends.
        self._abandoned_reads: set[int] = set()
        # The run's date, injected so a test never depends on the wall clock.
        self._today = today or (lambda: datetime.now(timezone.utc).date())
        # The date the run's dates are moved to, read once with its first trial so every scenario agrees.
        self._run_day: date | None = None
        # Each declared worker's name as its framework spells it in spans, {worker id: name}.
        self._worker_names = dict(worker_names or {})
        # Each declared worker the app serves as its own process, {worker id: process name}: past its deadline the
        # call's watcher ends that process, so the worker is stopped, not only refused.
        self._worker_processes = dict(worker_processes or {})
        self._benchmark_release_path: Path | None = (
            Path(benchmark_release_path) if benchmark_release_path is not None else None
        )
        self._benchmark_suite_path: Path | None = (
            Path(benchmark_suite_path) if benchmark_suite_path is not None else None
        )
        self._benchmark_expected_suite_digest: str | None = (
            benchmark_expected_suite_digest
        )
        self._benchmark_agent_driver = benchmark_agent_driver
        self._benchmark_user_simulator_driver = benchmark_user_simulator_driver
        self._materialized_runner = materialized_runner
        resolved_bundle_dir = (
            bundle_dir
            if bundle_dir is not None
            else getattr(pool, "bundle_dir", None) or getattr(pool, "_bundle_dir", None)
        )
        self._bundle_dir: Path | None = (
            Path(resolved_bundle_dir) if resolved_bundle_dir is not None else None
        )
        # P2-4: Cache tools.json mutation flags once per bundle instead of sync disk I/O per sub-goal.
        self._tool_mutation_map: dict[str, bool] = _load_tool_mutation_map(self._bundle_dir)
        self._world_factory = world_factory
        self._call_runner = call_runner
        self._outbound = outbound
        self._job_seed = job_seed
        self._require_tool_workflow = require_tool_workflow
        self._cancel_requested = cancel_requested or (lambda: False)
        # Injected like every other collaborator, so a test decides a judged sub-goal without a
        # model call. Resolved here rather than as a default argument, which would bind at import
        # and ignore both injection and patching.
        self._judge = judge or _judge
        self._joint_judge = joint_judge
        if judge_max_concurrency is not None and (
            isinstance(judge_max_concurrency, bool)
            or not isinstance(judge_max_concurrency, int)
            or judge_max_concurrency < 1
        ):
            raise ValueError(
                f"judge_max_concurrency must be a positive integer, got {judge_max_concurrency!r}"
            )
        self._judge_max_concurrency_override = judge_max_concurrency
        self._executor: ThreadPoolExecutor | None = None
        # Each scenario's in-flight call task, cancelled once by the job's one stop watcher; never runner state.
        self._in_flight: dict[int, asyncio.Task[CallOutcome]] = {}
        # Each in-flight call's sealed mark: a sealed call is delivering what it kept, and a stop leaves it to finish.
        self._sealed: dict[int, asyncio.Event] = {}
        self._stopped_at: float | None = None

    async def _stop_workers_past_deadline(self, runtime: EnvironmentRuntime) -> None:
        """While one call runs: end the own process of each worker whose deadline in this trial has passed, once, and
        keep that it was stopped so the call seals it. A worker inside the app's one process is the in-process door's
        to stop (`in_process_door_bootstrap.WORKER_RUNS`), else only refused."""
        from .call_runner import _find_postgres_endpoint, read_trial_deadlines

        database = _find_postgres_endpoint(runtime)
        if database is None:
            return
        stopped: set[str] = set()
        while len(stopped) < len(self._worker_processes):
            await asyncio.sleep(_WORKER_STOP_POLL_SECONDS)
            deadline_at, deadlines = await asyncio.to_thread(
                read_trial_deadlines, database.address
            )
            now = time.time()
            for worker, process in self._worker_processes.items():
                due = worker_due(deadlines.get(worker), deadline_at)
                if worker in stopped or due is None or now <= due:
                    continue
                stopped.add(worker)

                def stop(process: str = process) -> bool:
                    # Runs in the claim's thread while it holds the trial's row, so the seal waits for it. Its own
                    # loop: the seal reads on the call's loop, which is blocked while it waits.
                    return asyncio.run(self._pool.stop_process(runtime, process))

                try:
                    # Shielded: a call that ends meanwhile cancels this watcher, never a stop half made.
                    await asyncio.shield(
                        asyncio.to_thread(
                            claim_worker_stop, database.address, worker, process, stop
                        )
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - a stop that failed leaves the refusal, never fails the call
                    logger.warning(
                        "worker %s could not be stopped: %s", worker, type(exc).__name__
                    )

    async def _watch_for_stop(self) -> None:
        """One watcher per job: on the first stop, cut every call in flight once, so each runner seals its own."""
        while not self._cancel_requested():
            await asyncio.sleep(_CANCEL_POLL_SECONDS)
        in_flight = list(self._in_flight.values())
        if in_flight and getattr(self._call_runner, "stops_at_turn_boundary", False):
            # A runner that hangs up at the next turn boundary gets the seal bound to end its calls on its own.
            await asyncio.wait(in_flight, timeout=_cancel_seal_seconds())
        self._stopped_at = time.monotonic()
        for task in list(self._in_flight.values()):
            if not task.done() and not self._is_sealed(task):
                task.cancel()

    def _is_sealed(self, task: "asyncio.Task[CallOutcome]") -> bool:
        sealed = self._sealed.get(id(task))
        return sealed is not None and sealed.is_set()

    def _stopping(self) -> bool:
        # Set before the watcher cuts anything: a runner given the seal bound may fail on the stop within it.
        return self._stopped_at is not None or self._cancel_requested()

    async def _await_call(self, task: "asyncio.Task[CallOutcome]") -> CallOutcome:
        """The call's outcome; after a stop, at most the seal bound more, then `CallCancelled` with nothing kept."""
        try:
            return await self._await_call_once(task)
        finally:
            self._in_flight.pop(id(task), None)
            self._sealed.pop(id(task), None)

    async def _await_call_once(self, task: "asyncio.Task[CallOutcome]") -> CallOutcome:
        while True:
            done, _ = await asyncio.wait({task}, timeout=_CANCEL_POLL_SECONDS)
            if done:
                try:
                    return task.result()
                except CallCancelled:
                    raise
                except CallAborted as exc:
                    if not self._stopping():
                        raise
                    # A call that failed once the person stopped it (a voice call hung up under it): their stop, with
                    # what it kept.
                    partial = exc.partial and replace(
                        exc.partial, stop_reason=USER_CANCELED
                    )
                    raise CallCancelled(partial=partial) from exc
                except asyncio.CancelledError:
                    if self._stopped_at is None:
                        raise
                    # A runner that let the stop through sealed nothing.
                    raise CallCancelled() from None
                except Exception:
                    if not self._stopping():
                        raise
                    # A runner that failed while it was being stopped: still the person's stop, never infrastructure.
                    logger.warning("call runner failed while stopping", exc_info=True)
                    raise CallCancelled() from None
            if self._stopped_at is None:
                continue
            waited = time.monotonic() - self._stopped_at
            if not self._is_sealed(task) and waited > _cancel_seal_seconds():
                logger.warning(
                    "call runner did not seal within %ss of the stop",
                    _cancel_seal_seconds(),
                )
                raise CallCancelled()
            if waited > _SEALED_DELIVERY_SECONDS:
                logger.warning(
                    "sealed call was not delivered within %ss of the stop",
                    _SEALED_DELIVERY_SECONDS,
                )
                task.cancel()
                raise CallCancelled()

    def _default_judge_max_concurrency(self) -> int:
        parallelism = getattr(self._pool, "effective_size", 1)
        if (
            not isinstance(parallelism, int)
            or isinstance(parallelism, bool)
            or parallelism < 1
        ):
            return 1
        return max(1, min(parallelism, DEFAULT_JUDGE_MAX_CONCURRENCY_CAP))

    def _resolve_judge_max_concurrency(self) -> int:
        if self._judge_max_concurrency_override is not None:
            return self._judge_max_concurrency_override
        default_concurrency = self._default_judge_max_concurrency()
        raw = os.environ.get(JUDGE_MAX_CONCURRENCY_ENV, "").strip()
        if raw:
            try:
                parsed = int(raw)
            except ValueError:
                logger.warning(
                    "invalid %s=%r; falling back to default judge concurrency (%d)",
                    JUDGE_MAX_CONCURRENCY_ENV,
                    raw,
                    default_concurrency,
                )
            else:
                if parsed >= 1:
                    return parsed
                logger.warning(
                    "non-positive %s=%r; falling back to default judge concurrency (%d)",
                    JUDGE_MAX_CONCURRENCY_ENV,
                    raw,
                    default_concurrency,
                )
        return default_concurrency

    async def _judge_jointly(
        self,
        goals: Sequence[Any],
        world: Any,
        calls: Sequence[Any],
        call_outcome: Any,
        offered: dict[str, Any],
    ) -> tuple[dict[str, Any], str, frozenset[str]]:
        """The verdicts one conversation reached for a call's judged sub-goals, by name, any
        report that the customer left their side, and the failed checks it said that caused.
        Sub-goals it left out are judged each alone."""
        if (
            self._joint_judge is None
            or os.environ.get(JUDGE_MODE_ENV, "").strip().lower() == "separate"
        ):
            return {}, "", frozenset()
        try:
            accepted = inspect.signature(self._joint_judge).parameters
            context = {
                name: value for name, value in offered.items() if name in accepted
            }
            decided = await self._joint_judge(
                goals, world, calls, messages=call_outcome.messages, **context
            )
            off_script = str(decided.get(OFF_SCRIPT, (None, ""))[1] or "")
            caused = frozenset(str(one) for one in decided.get(OFF_SCRIPT_CAUSED) or ())
        except Exception as exc:  # noqa: BLE001 - a failed shared judge falls back, never errors the call
            logger.warning(
                "judging %d sub-goals together failed, judging each alone: %r",
                len(goals),
                exc,
            )
            return {}, "", frozenset()
        return (
            {goal.name: decided[goal.name] for goal in goals if goal.name in decided},
            off_script,
            caused if off_script else frozenset(),
        )

    async def run(self, scenarios: Sequence[Scenario]) -> RunResult:
        results: list[ResultReceipt | None] = [None] * len(scenarios)
        abort_holder: list[ReceiptFailure | None] = [None]

        # R1: a dedicated executor for scenario phase threads — never the loop's default
        # executor, which the provider's own `to_thread` calls (process_runtime.py) also use, and
        # whose capacity a leaked phase thread would starve globally. One worker per live world
        # plus headroom for the worst case of every admitted scenario leaking its own abandoned
        # thread at once (world-handle-interface.md: "its thread leaks, bounded by scenario
        # count").
        self._executor = ThreadPoolExecutor(
            # Size from pool parallelism plus bounded leak headroom so large suites
            # (e.g. thousands of scenarios) never allocate a thread per scenario.
            max_workers=self._pool.effective_size + _LEAK_HEADROOM,
            thread_name_prefix="hosted-scenario",
        )
        try:
            # Per-run semaphore so concurrent or sequential `run()` calls never share loop-bound state.
            judge_concurrency = self._resolve_judge_max_concurrency()
            judge_semaphore = asyncio.Semaphore(judge_concurrency)

            async def worker(index: int, scenario: Scenario) -> None:
                # `self._pool.fenced` is the same stop-path as `abort_holder`/`cancel_requested`
                # -- once any outbound call has hit a 401/403 or an exhausted channel, no further
                # scenario may even start.
                if (
                    abort_holder[0] is not None
                    or self._pool.fenced is not None
                    or self._cancel_requested()
                ):
                    return
                context = _ScenarioContext()
                try:
                    with observability.scenario(
                        str(getattr(scenario, "key", "") or index), index
                    ) as span:
                        results[index] = await self._run_scenario(
                            scenario,
                            index,
                            abort_holder=abort_holder,
                            context=context,
                            judge_semaphore=judge_semaphore,
                        )
                        _record_scenario(span, results[index], context)
                except NoWorldsAvailable as exc:
                    candidate = _abort_from_no_worlds(exc)
                    current = abort_holder[0]
                    if current is None or (
                        current.domain == FailureDomain.INFRASTRUCTURE.value
                        and candidate.domain
                        in {
                            FailureDomain.ENVIRONMENT.value,
                            FailureDomain.AGENT.value,
                        }
                    ):
                        abort_holder[0] = candidate
                except _FATAL_OUTBOUND:
                    # Already latched onto `self._pool.fenced` by whichever `_emit`/`_log` call
                    # raised it -- no receipt for a scenario the platform already superseded.
                    pass
                except asyncio.CancelledError:
                    raise
                except BaseException as exc:  # noqa: BLE001
                    # B3: the scheduler's own machinery crashing must not suppress every other
                    # scenario's receipt — `gather(return_exceptions=True)` below is the second
                    # half of that guarantee.
                    results[index] = await self._driver_crashed_receipt(
                        scenario,
                        exc,
                        world_index=context.world_index,
                        scenario_attempt=context.attempt,
                        call=context.call,
                    )

            scenario_iter = iter(enumerate(scenarios))
            # Allow world slots + off-slot judging + one waiting-to-judge handoff to overlap
            # without allocating one asyncio.Task per scenario for large suites.
            worker_count = min(
                len(scenarios),
                max(1, self._pool.effective_size) + judge_concurrency + 1,
            )

            async def consumer() -> None:
                for index, scenario in scenario_iter:
                    if (
                        abort_holder[0] is not None
                        or self._pool.fenced is not None
                        or self._cancel_requested()
                    ):
                        return
                    await worker(index, scenario)

            tasks = [asyncio.create_task(consumer()) for _ in range(worker_count)]
            watcher = asyncio.create_task(self._watch_for_stop())
            try:
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
            finally:
                try:
                    pending = [task for task in tasks if not task.done()]
                    if pending:
                        for task in pending:
                            task.cancel()
                        await asyncio.gather(*pending, return_exceptions=True)
                finally:
                    watcher.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await watcher

            receipts: list[ResultReceipt] = []
            for index, scenario in enumerate(scenarios):
                receipt = results[index]
                if receipt is None:
                    # (outbound-channels.md v1.3 Sequencing: "terminal event -> skipped
                    # receipts -> manifest"): only SYNTHESIZE here. `run()` returns before its
                    # caller has emitted a terminal event, so pushing this over `outbound` now
                    # would put it on the wire ahead of the terminal -- `emit_skipped_receipts()`
                    # is the caller's job, done AFTER its own terminal event.
                    receipt = _skipped_receipt(scenario)
                receipts.append(receipt)
            return RunResult(
                receipts=tuple(receipts),
                aborted=abort_holder[0],
                fenced=self._pool.fenced,
            )
        finally:
            # R1: never block `run()` on abandoned threads — `shutdown(wait=True)` would hang
            # this coroutine exactly like the bug this fixes. Queued-but-unstarted work is
            # cancelled; already-running (leaked) threads are the contract's own accepted,
            # bounded tradeoff (world-handle-interface.md's "the job TTL is the backstop").
            self._executor.shutdown(wait=False, cancel_futures=True)

    async def emit_skipped_receipts(self, result: RunResult) -> None:
        """R6: outbound-channels.md v1.3 Sequencing — "terminal event -> skipped receipts ->
        manifest". `run()` only synthesizes `skipped` receipts into `RunResult.receipts`; call
        this AFTER the caller's own terminal event has been emitted, never before, and exactly
        once — each call re-emits every `skipped` receipt in `result.receipts` with no dedup of
        its own.

        A no-op once `self._pool.fenced` is set (checked live, so it also covers a fence that
        landed after `run()` returned but before this call) — the run stopped emitting the moment
        the fence was observed and must not resume for these. If a fence instead lands DURING this
        method's own loop, the same `_FATAL_OUTBOUND` that stops `run()` escapes out of this method
        too; the caller must be ready for that."""
        if self._pool.fenced is not None:
            return
        for receipt in result.receipts:
            if receipt.status == "skipped":
                await self._emit(self._outbound.receipt(receipt), what="receipt")

    async def _emit(self, awaitable: Awaitable[None], *, what: str) -> None:
        # B3: `OutboundPort` exceptions are best-effort telemetry — never receipt-affecting and
        # never fatal to the run. Logged through the same port when logging itself doesn't also
        # fail; swallowed otherwise rather than let a transport hiccup kill the scenario loop.
        # The one exception besides `CancelledError` this deliberately does NOT swallow — a
        # fence (401/403) or an exhausted channel (404x3) is never best-effort telemetry.
        try:
            await awaitable
        except _FATAL_OUTBOUND as exc:
            self._pool.mark_fenced(exc)
            raise
        except Exception as exc:  # noqa: BLE001
            try:
                await self._outbound.log(
                    level="error", message=f"outbound.{what} failed: {exc}"
                )
            except _FATAL_OUTBOUND as log_exc:
                self._pool.mark_fenced(log_exc)
                raise
            except Exception:  # noqa: BLE001
                pass

    def _release_uploaded(self, files: Iterable[tuple[str | None, str | Path]]) -> None:
        """Hosted only: remove media the platform acked or permanently refused. Local sinks keep every file."""
        acknowledged = getattr(self._outbound, "acknowledged", None)
        if not callable(acknowledged):
            return
        if self._pool.fenced is not None or getattr(self._outbound, "is_fenced", False):
            return
        for artifact_id, path in files:
            if artifact_id is None or (artifact_id and acknowledged(artifact_id)):
                try:
                    Path(path).unlink(missing_ok=True)
                except OSError as exc:
                    logger.warning("uploaded file not removed: %s", type(exc).__name__)

    async def _upload_visual_artifacts(
        self, visual_recorder: Any, *, scenario_key: str, score: float | None = None
    ) -> None:
        """Upload finalized browser/desktop visual artifacts before emitting the scenario receipt."""
        upload_fn = getattr(self._outbound, "upload_artifact", None)
        if (
            upload_fn is None
            or visual_recorder is None
            or self._pool.fenced is not None
        ):
            return
        from .outbound import ArtifactKind
        from .visual_evidence import export_rlds_jsonl

        output_dir = Path(visual_recorder.output_dir)
        items: list[tuple[ArtifactKind, Path]] = []

        video_path = getattr(visual_recorder, "video_path", None)
        if video_path is None:
            for candidate_name in ("recording.webm", "recording.mp4"):
                candidate = output_dir / candidate_name
                if candidate.is_file() and candidate.stat().st_size > 0:
                    video_path = candidate
                    break
        if (
            video_path is not None
            and Path(video_path).is_file()
            and Path(video_path).stat().st_size > 0
        ):
            items.append((ArtifactKind.RECORDING_VIDEO, Path(video_path)))

        timeline_path = getattr(
            visual_recorder, "timeline_path", output_dir / "timeline.json"
        )
        if (
            timeline_path is not None
            and Path(timeline_path).is_file()
            and Path(timeline_path).stat().st_size > 0
        ):
            items.append((ArtifactKind.VISUAL_TIMELINE, Path(timeline_path)))

        guards_path = output_dir / "cua_guards.json"
        if guards_path.is_file() and guards_path.stat().st_size > 0:
            items.append((ArtifactKind.CUA_GUARDS, guards_path))

        rlds_fn = getattr(visual_recorder, "rlds_steps", None)
        if callable(rlds_fn):
            try:
                rlds_steps = rlds_fn(score=score)
                rlds_bytes = export_rlds_jsonl(rlds_steps)
                if rlds_bytes:
                    rlds_path = output_dir / "rlds_trajectory.jsonl"
                    await asyncio.to_thread(rlds_path.write_bytes, rlds_bytes)
                    items.append((ArtifactKind.RLDS_TRAJECTORY, rlds_path))
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "failed building RLDS trajectory (scenario=%s): %s",
                    scenario_key,
                    exc,
                )

        frames_fn = getattr(visual_recorder, "ordered_frames", None)
        frames = list(frames_fn()) if callable(frames_fn) else []
        if not frames:
            frames_dir = output_dir / "frames"
            if frames_dir.is_dir():
                frames = sorted(
                    f
                    for f in frames_dir.iterdir()
                    if f.is_file()
                    and f.suffix.lower() in {".png", ".webp", ".jpg", ".jpeg"}
                )
        for frame in frames:
            fp = Path(frame)
            if fp.is_file() and fp.stat().st_size > 0:
                items.append((ArtifactKind.SCREENSHOT, fp))

        media: list[tuple[str | None, Path]] = []
        for kind, path in items:
            if self._pool.fenced is not None:
                return
            try:
                data = await asyncio.to_thread(path.read_bytes)
                if not data:
                    continue
                artifact_id = await upload_fn(
                    data, kind=kind, scenario_key=scenario_key
                )
            except _FATAL_OUTBOUND as exc:
                self._pool.mark_fenced(exc)
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "visual artifact upload failed (kind=%s, scenario=%s, path=%s): %s",
                    kind.value,
                    scenario_key,
                    path.name,
                    exc,
                )
            else:
                if kind in (ArtifactKind.RECORDING_VIDEO, ArtifactKind.SCREENSHOT):
                    media.append((artifact_id, path))
        self._release_uploaded(media)

    async def _driver_crashed_receipt(
        self,
        scenario: Scenario,
        exc: BaseException,
        *,
        world_index: int | None,
        scenario_attempt: int,
        call: CallSummary | None = None,
    ) -> ResultReceipt:
        failure = _failure("driver_crashed", f"{type(exc).__name__}: {exc}")
        try:
            # R7: best-effort — every declared goal, `held: null`, matching the errored-receipt
            # body's rule. Falls back to `()` only when reading `sub_goals` itself is what crashed
            # (the one case with no goal list to report at all).
            sub_goals = _unjudged(scenario.sub_goals)
        except Exception:  # noqa: BLE001
            sub_goals = ()
        receipt = ResultReceipt(
            scenario_key=scenario.scenario_key,
            scenario_id=scenario.scenario_id,
            scenario_attempt=scenario_attempt,
            world_index=world_index,
            status="errored",
            sub_goals=sub_goals,
            evaluations=(),
            call=call,  # the call step's own summary, if it had already returned when this crashed
            failure=failure,
        )
        await self._emit(self._outbound.receipt(receipt), what="receipt")
        return receipt

    async def _emit_pending_retry_receipt(
        self, scenario: Scenario, pending: "_PendingRetryReceipt"
    ) -> ResultReceipt:
        # R3: the single shape both post-attempt-1 "never got to run attempt 2" exits emit.
        receipt = ResultReceipt(
            scenario_key=scenario.scenario_key,
            scenario_id=scenario.scenario_id,
            scenario_attempt=pending.attempt,
            world_index=pending.world_index,
            status="errored",
            sub_goals=pending.outcome.sub_goals,
            evaluations=(),
            call=pending.outcome.call,
            failure=pending.outcome.failure,
            reason=pending.outcome.reason,
        )
        await self._emit(self._outbound.receipt(receipt), what="receipt")
        return receipt

    async def _lease_or_abandon(
        self, *, exclude: frozenset[int], abort_holder: list[ReceiptFailure | None]
    ) -> tuple[int, EnvironmentRuntime] | None:
        def _abandon() -> bool:
            # A scenario already queued in `lease()` must also abandon once fenced -- the
            # worker-top check alone only stops scenarios that had not started yet.
            return (
                abort_holder[0] is not None
                or self._pool.fenced is not None
                or self._cancel_requested()
            )

        return await self._pool.lease(exclude=exclude, abandon=_abandon)

    def _is_benchmark_world_run(self) -> bool:
        if self._benchmark_release_path is None:
            return False
        from .benchmark_world_dispatch import is_benchmark_world_release

        return is_benchmark_world_release(self._benchmark_release_path)

    async def _run_benchmark_world_scenario(
        self,
        scenario: Scenario,
        *,
        attempt: int,
        abort_holder: list[ReceiptFailure | None],
        context: "_ScenarioContext",
    ) -> ResultReceipt | None:
        from .benchmark_world_dispatch import dispatch_benchmark_world_trial

        leased_world: tuple[int, EnvironmentRuntime] | None = None
        pool_bundle = getattr(self._pool, "_bundle", None)
        if pool_bundle is not None and bool(getattr(pool_bundle, "processes", None)):
            leased_world = await self._lease_or_abandon(
                exclude=frozenset(), abort_holder=abort_holder
            )
            if leased_world is None:
                return None

        world_index = leased_world[0] if leased_world is not None else 0
        leased_runtime = leased_world[1] if leased_world is not None else None
        context.world_index = world_index
        context.attempt = attempt
        context.call = None
        try:
            await self._emit(
                self._outbound.scenario_started(
                    scenario_key=scenario.scenario_key,
                    world_index=world_index,
                    scenario_attempt=attempt,
                ),
                what="scenario_started",
            )
            if self._benchmark_agent_driver is None:
                receipt = ResultReceipt(
                    scenario_key=scenario.scenario_key,
                    scenario_id=scenario.scenario_id,
                    scenario_attempt=attempt,
                    world_index=world_index,
                    status="errored",
                    sub_goals=(),
                    evaluations=(),
                    call=None,
                    failure=ReceiptFailure(
                        domain="environment",
                        stage="running",
                        code="benchmark_agent_driver_missing",
                        message="benchmark_agent_driver is required to execute benchmark world releases",
                    ),
                    reason="benchmark_agent_driver not configured",
                    benchmark_artifacts={
                        "task_id": scenario.scenario_key,
                        "errored": True,
                        "error_reason": "benchmark_agent_driver not configured",
                        "turns_used": 0,
                        "turns": 0,
                        "outputs": [],
                        "tool_calls": [],
                    },
                )
                if leased_world is not None:
                    await self._pool.release(world_index)
                    leased_world = None
                await self._emit(self._outbound.receipt(receipt), what="receipt")
                return receipt

            assert self._benchmark_release_path is not None
            episode = getattr(scenario, "call_execution_id", None)
            attempted_fn = getattr(self._pool, "policy_attempted_calls", None)
            current_attempt = attempt
            while True:
                context.attempt = current_attempt
                if current_attempt > attempt:
                    await self._emit(
                        self._outbound.scenario_started(
                            scenario_key=scenario.scenario_key,
                            world_index=world_index,
                            scenario_attempt=current_attempt,
                        ),
                        what="scenario_started",
                    )
                benchmark_task_id = str(
                    getattr(scenario, "source_scenario_key", None)
                    or scenario.scenario_key
                )
                # D4/D5: build attempt_id & write call file for benchmark-world Path B runs.
                attempt_id: str | None = (
                    f"{self._rl_attempt}.{current_attempt}"
                    if self._rl_attempt is not None
                    else None
                )
                policy_calls_before = (
                    self._pool.policy_calls(episode)
                    if (episode and self._pool is not None)
                    else None
                )
                policy_attempted_before = (
                    attempted_fn(episode)
                    if (episode and attempted_fn is not None)
                    else None
                )
                bench_call_file_path = (
                    self._pool.call_file(world_index)
                    if self._pool is not None
                    else None
                )
                if episode and bench_call_file_path is not None:
                    bench_call_file_path.parent.mkdir(parents=True, exist_ok=True)
                call_file = (
                    _write_call_file(
                        bench_call_file_path,
                        episode,
                        attempt=attempt_id if attempt_id is not None else current_attempt,
                    )
                    if bench_call_file_path is not None
                    else None
                )
                driver_for_attempt = self._benchmark_agent_driver
                plan_max_turns: int | None = None
                binder = getattr(self._benchmark_agent_driver, "for_attempt", None)
                if callable(binder):
                    driver_for_attempt = binder(
                        scenario, attempt_id if attempt_id is not None else str(current_attempt)
                    )
                    driver_plan = getattr(self._benchmark_agent_driver, "plan", None)
                    if driver_plan is not None and getattr(driver_plan, "max_calls", None) is not None:
                        plan_max_turns = int(driver_plan.max_calls)
                try:
                    dispatched = await asyncio.to_thread(
                        dispatch_benchmark_world_trial,
                        self._benchmark_release_path,
                        benchmark_task_id,
                        driver_for_attempt,
                        suite_path=self._benchmark_suite_path,
                        expected_suite_digest=self._benchmark_expected_suite_digest,
                        user_simulator_driver=self._benchmark_user_simulator_driver,
                        require_user_simulator_for_tau2=True,
                        max_turns=plan_max_turns,
                        expose_http_tool_door=True,
                        scenario_id=scenario.scenario_id,
                        receipt_scenario_key=scenario.scenario_key,
                        scenario_attempt=current_attempt,
                        world_index=world_index,
                        leased_runtime=leased_runtime,
                    )
                finally:
                    _remove_call_file(call_file)
                receipt = dispatched["receipt"]
                # D5: pass receipt through _with_policy_calls using calls_after / attempted_after.
                if (
                    receipt.call is not None
                    and receipt.call.policy_calls is not None
                ):
                    receipt = self._with_policy_calls(
                        receipt,
                        episode,
                        0,
                        attempted_before=0,
                        attempt_id=attempt_id,
                        calls_after=receipt.call.policy_calls,
                        attempted_after=(
                            receipt.call.policy_attempted_calls
                            if receipt.call.policy_attempted_calls is not None
                            else receipt.call.policy_calls
                        ),
                    )
                else:
                    policy_calls_after = (
                        self._pool.policy_calls(episode) if episode else None
                    )
                    policy_attempted_after = (
                        attempted_fn(episode)
                        if (episode and attempted_fn is not None)
                        else None
                    )
                    receipt = self._with_policy_calls(
                        receipt,
                        episode,
                        policy_calls_before or 0,
                        attempted_before=policy_attempted_before or 0,
                        attempt_id=attempt_id,
                        calls_after=policy_calls_after,
                        attempted_after=policy_attempted_after,
                    )
                context.call = receipt.call
                if (
                    dispatched.get("retryable")
                    and current_attempt < 2
                    and not self._cancel_requested()
                ):
                    current_attempt += 1
                    continue
                if leased_world is not None:
                    await self._pool.release(world_index)
                    leased_world = None
                await self._emit(self._outbound.receipt(receipt), what="receipt")
                return receipt
        finally:
            if leased_world is not None:
                await self._pool.release(world_index)

    async def _run_materialized_scenario(
        self,
        scenario: Scenario,
        *,
        attempt: int,
        context: "_ScenarioContext",
    ) -> ResultReceipt | None:
        assert self._materialized_runner is not None
        current_attempt = attempt
        context.world_index = 0
        while True:
            context.attempt = current_attempt
            context.call = None
            await self._emit(
                self._outbound.scenario_started(
                    scenario_key=scenario.scenario_key,
                    world_index=0,
                    scenario_attempt=current_attempt,
                ),
                what="scenario_started",
            )
            receipt = await self._materialized_runner.run_scenario(
                scenario, attempt=current_attempt
            )
            context.call = receipt.call
            is_retryable_infra = (
                receipt.status == "errored"
                and receipt.failure is not None
                and receipt.failure.domain == FailureDomain.INFRASTRUCTURE.value
                and _is_retryable(receipt.failure.code)
            )
            if (
                is_retryable_infra
                and current_attempt < 2
                and not self._cancel_requested()
            ):
                current_attempt += 1
                continue
            await self._emit(self._outbound.receipt(receipt), what="receipt")
            return receipt

    async def _run_scenario(
        self,
        scenario: Scenario,
        scenario_index: int,
        *,
        attempt: int = 1,
        tried: frozenset[int] = frozenset(),
        pre_leased: tuple[int, EnvironmentRuntime] | None = None,
        pending_retry: "_PendingRetryReceipt | None" = None,
        abort_holder: list[ReceiptFailure | None],
        context: "_ScenarioContext",
        judge_semaphore: asyncio.Semaphore | None = None,
    ) -> ResultReceipt | None:
        if self._materialized_runner is not None:
            if abort_holder[0] is not None or self._cancel_requested():
                return None
            return await self._run_materialized_scenario(
                scenario,
                attempt=attempt,
                context=context,
            )

        if self._is_benchmark_world_run():
            if abort_holder[0] is not None or self._cancel_requested():
                return None
            return await self._run_benchmark_world_scenario(
                scenario,
                attempt=attempt,
                abort_holder=abort_holder,
                context=context,
            )

        if pre_leased is not None:
            world_index, runtime = pre_leased
        else:
            leased = await self._lease_or_abandon(
                exclude=tried, abort_holder=abort_holder
            )
            if leased is None:
                return None  # B5: cancelled/aborted while queued — never got a world
            world_index, runtime = leased

        context.world_index = (
            world_index  # R7: the real values for a driver_crashed receipt
        )
        context.attempt = attempt
        context.call = (
            None  # this attempt has not made its own call yet -- must not still
        )
        # carry a previous attempt's summary on the shared context object into this one's receipt.

        # B5: re-check immediately after `lease()` returns — a cancel/abort landing while this
        # worker was queued must not let a freshly granted world start work it can never finish
        # inside the flush window.
        if abort_holder[0] is not None or self._cancel_requested():
            await self._pool.release(world_index)
            if pending_retry is not None:
                # R3: attempt 1 already ran on `pending_retry.world_index` and produced a real
                # outcome — this is the retry continuation (this world was never used for it).
                return await self._emit_pending_retry_receipt(scenario, pending_retry)
            return None

        world_resolved = (
            False  # B3: the leased world must be released/discarded exactly once
        )
        try:
            if pending_retry is not None:
                # Emitted here, immediately before attempt 2's own `scenario_started`, so this
                # event and the pending-retry receipt (both exits above) are mutually exclusive
                # by construction — outbound-channels.md Channel 2: "the failed first try is
                # recorded by scenario_retried/world_unhealthy events, never by a receipt."
                failed = pending_retry.outcome.failure
                await self._emit(
                    self._outbound.scenario_retried(
                        scenario_key=scenario.scenario_key,
                        from_world=pending_retry.world_index,
                        to_world=world_index,
                        cause=f"{failed.code}: {failed.message}",
                    ),
                    what="scenario_retried",
                )
            await self._emit(
                self._outbound.scenario_started(
                    scenario_key=scenario.scenario_key,
                    world_index=world_index,
                    scenario_attempt=attempt,
                ),
                what="scenario_started",
            )

            rng = random.Random(self._job_seed + scenario_index)
            active_semaphore = judge_semaphore or asyncio.Semaphore(
                self._resolve_judge_max_concurrency()
            )
            outcome: ResultReceipt | _Retry | _DeferredJudge
            episode = getattr(scenario, "call_execution_id", None)
            # A retry reuses the call execution, so the relay's count still holds the attempts before this one.
            policy_calls_before = self._pool.policy_calls(episode) if episode else None
            attempted_fn = getattr(self._pool, "policy_attempted_calls", None)
            policy_attempted_before = (
                attempted_fn(episode)
                if (episode and attempted_fn is not None)
                else None
            )
            attempt_id: str | None = (
                f"{self._rl_attempt}.{attempt}"
                if self._rl_attempt is not None
                else None
            )
            call_file = _write_call_file(
                self._pool.call_file(world_index),
                episode,
                attempt=attempt_id if attempt_id is not None else attempt,
            )
            try:
                try:
                    world = await self._world_factory.create(runtime, rng=rng)
                except Exception as exc:  # noqa: BLE001
                    # B3: `world_factory.create()` failing (e.g. a PostgresStore connect failure) is
                    # the same shape as a mid-scenario `WorldUnavailable` — the world is unusable, not
                    # the scenario code. Deliberately narrow to just this call: `_execute()` has its
                    # own exhaustive internal exception handling (`_run_phase`/`_invoke`), so anything
                    # that still escapes it is a genuine scheduler bug and belongs in `driver_crashed`
                    # (via `worker()`'s `BaseException` catch), not swallowed into `world_unavailable`.
                    outcome = _Retry(
                        _failure("world_unavailable", f"{type(exc).__name__}: {exc}"),
                        sub_goals=_unjudged(scenario.sub_goals),
                        call=None,
                        mark_unhealthy=True,
                    )
                else:
                    outcome = await self._execute(
                        scenario,
                        world,
                        runtime,
                        world_index,
                        attempt=attempt,
                        context=context,
                        judge_semaphore=active_semaphore,
                    )
            finally:
                _remove_call_file(call_file)
            # Taken before any await: this world is still this trial's alone.
            read_abandoned = world_index in self._abandoned_reads
            self._abandoned_reads.discard(world_index)

            if isinstance(outcome, _DeferredJudge):
                deferred = outcome
                try:
                    policy_calls_after = (
                        self._pool.policy_calls(episode) if episode else None
                    )
                    policy_attempted_after = (
                        attempted_fn(episode)
                        if (episode and attempted_fn is not None)
                        else None
                    )
                    # Release the world slot BEFORE async LLM judging so the next scenario's world
                    # reset and call overlap judging instead of idling behind judge latency.
                    if read_abandoned:
                        await self._pool.mark_unhealthy(
                            world_index, cause=CLOCK_READ_ABANDONED
                        )
                    else:
                        await self._pool.release(world_index)
                    world_resolved = True
                    if self._pool.fenced is not None:
                        return None
                    outcome = await self._settle_judged_and_decide(
                        scenario=deferred.scenario,
                        world=deferred.judge_world,
                        check_handle=deferred.judge_world,
                        world_index=deferred.world_index,
                        attempt=deferred.attempt,
                        call_outcome=deferred.call_outcome,
                        calls=deferred.calls,
                        sub_goal_results=deferred.sub_goal_results,
                        judged_pending=deferred.judged_pending,
                        checked=deferred.checked,
                        broken_failure=None,
                        lacking_evidence=deferred.lacking_evidence,
                        note=deferred.note,
                        evidence=True,
                        surface_browser=None,
                        surface_desktop=None,
                        visual_recorder=None,
                        pre_dom_snap=None,
                        judge_semaphore=active_semaphore,
                        judge_permit_held=deferred.release_judge_permit is not None,
                        world_goals=deferred.world_goals,
                        oracle_declared_goals=deferred.oracle_declared_goals,
                    )
                finally:
                    try:
                        if deferred.cleanup is not None:
                            await _run_shielded_cleanup(deferred.cleanup)
                    finally:
                        if deferred.release_judge_permit is not None:
                            deferred.release_judge_permit()
                if self._pool.fenced is not None:
                    return None
                outcome = self._with_policy_calls(
                    outcome,
                    episode,
                    policy_calls_before or 0,
                    attempted_before=policy_attempted_before or 0,
                    attempt_id=attempt_id,
                    calls_after=policy_calls_after,
                    attempted_after=policy_attempted_after,
                )
            else:
                outcome = self._with_policy_calls(
                    outcome,
                    episode,
                    policy_calls_before or 0,
                    attempted_before=policy_attempted_before or 0,
                    attempt_id=attempt_id,
                )
            pending_visual_recorder = context.visual_recorder
            context.visual_recorder = None

            if isinstance(outcome, _Retry):
                # Off-slot judging released the world before it judged, so a retry it asks for (an
                # off-script try with no hard failure left) has no world left to hand back. It never
                # marks one unhealthy: the world did nothing wrong.
                assert not (world_resolved and outcome.mark_unhealthy), (
                    "deferred off-slot judging must never mark its released world unhealthy"
                )
                # R6: `mark_unhealthy()` itself emits `world_unhealthy` now (every demotion path
                # goes through it) — no separate emit needed here.
                if not world_resolved:
                    if outcome.mark_unhealthy or read_abandoned:
                        await self._pool.mark_unhealthy(
                            world_index,
                            cause=(
                                outcome.failure.message
                                if outcome.mark_unhealthy
                                else CLOCK_READ_ABANDONED
                            ),
                        )
                    else:
                        await self._pool.release(world_index)
                    world_resolved = True

                if attempt >= 2:
                    receipt = ResultReceipt(
                        scenario_key=scenario.scenario_key,
                        scenario_id=scenario.scenario_id,
                        scenario_attempt=attempt,
                        world_index=world_index,
                        status="errored",
                        sub_goals=outcome.sub_goals,
                        evaluations=(),
                        call=outcome.call,
                        failure=outcome.failure,
                        reason=outcome.reason,
                    )
                    await self._emit(self._outbound.receipt(receipt), what="receipt")
                    return receipt

                # R3: attempt 1's outcome, carried forward so either exit below that never gets to
                # start attempt 2 can still report it instead of losing it to skipped-synthesis.
                pending = _PendingRetryReceipt(
                    world_index=world_index, attempt=attempt, outcome=outcome
                )
                # A retry normally moves to another world.  With an effective one-world pool,
                # excluding the only world makes the promised retry impossible: lease() raises
                # NoWorldsAvailable even though release() has returned a healthy runtime and the
                # next lease will reset it.  Reuse is safe for non-unhealthy failures because the
                # lease path always resets the world before attempt 2.  An unhealthy world is
                # still demoted and therefore cannot be leased until reconciliation replaces it.
                retry_exclude = tried | {world_index}
                if self._pool.effective_size == 1:
                    retry_exclude = frozenset()
                try:
                    next_leased = await self._lease_or_abandon(
                        exclude=retry_exclude, abort_holder=abort_holder
                    )
                except NoWorldsAvailable as exc:
                    # M8: this scenario already ran and produced a real attempt-1 failure — losing
                    # it to skipped-synthesis just because the retry lease found nothing would
                    # report "never ran" for a scenario that manifestly did.
                    #
                    # P=1 failure preservation (v1.15): when the pool exhaustion carries no typed
                    # §2f code of its own (exc.code is None), the original call failure is more
                    # informative than the generic world_pool_exhausted — preserve it as the
                    # job-level abort so a deterministic call_failed/CallAborted is returned as
                    # its original typed failure, not masked behind world_pool_exhausted.
                    # The scenario already produced the causative typed failure. A subsequent
                    # inability to allocate its retry world must not replace that evidence with a
                    # generic pool/provisioning wrapper (the masking seen in the hosted voice
                    # timeout run).
                    if pending.outcome.failure is not None:
                        abort_holder[0] = pending.outcome.failure
                    else:
                        abort_holder[0] = _abort_from_no_worlds(exc)  # v1.13 §5.4
                    return await self._emit_pending_retry_receipt(scenario, pending)

                if next_leased is None:
                    # R3: same defect as the branch above, reached via cancel/abort instead of
                    # pool exhaustion. Preserve the attempt's concrete failure when pool repair
                    # failed first and installed a generic infrastructure abort.
                    if pending.outcome.failure is not None:
                        abort_holder[0] = pending.outcome.failure
                    return await self._emit_pending_retry_receipt(scenario, pending)
                next_index, next_runtime = next_leased
                return await self._run_scenario(
                    scenario,
                    scenario_index,
                    attempt=2,
                    tried=tried | {world_index},
                    pre_leased=(next_index, next_runtime),
                    pending_retry=pending,
                    abort_holder=abort_holder,
                    context=context,
                    judge_semaphore=active_semaphore,
                )

            # M13: a plain terminal receipt is either a real passed/failed verdict (release — the
            # world is fine) or a non-retryable fault from `_fault()`. For the latter, an
            # exception/overrun code means the world is half-applied and must be discarded rather
            # than handed to the next scenario; `ready_not_ready` is a clean verdict and keeps
            # `release()`. A world whose clock read was abandoned is discarded the same way.
            if not world_resolved:
                if (
                    outcome.failure is not None
                    and outcome.failure.code in _DISCARD_ON_ERROR_CODES
                ):
                    await self._pool.mark_unhealthy(
                        world_index, cause=outcome.failure.message
                    )
                elif read_abandoned:
                    await self._pool.mark_unhealthy(
                        world_index, cause=CLOCK_READ_ABANDONED
                    )
                else:
                    await self._pool.release(world_index)
                world_resolved = True
            if pending_visual_recorder is not None:
                try:
                    call_score: float | None = None
                    if outcome.status == "passed":
                        call_score = 1.0
                    elif outcome.status == "failed":
                        call_score = 0.0
                    await self._upload_visual_artifacts(
                        pending_visual_recorder,
                        scenario_key=scenario.scenario_key,
                        score=call_score,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("visual artifact upload failed: %s", exc)
            await self._emit(self._outbound.receipt(outcome), what="receipt")
            if (
                outcome.failure is not None
                and outcome.failure.code in _ABORT_RUN_FAILURE_CODES
                and abort_holder[0] is None
            ):
                abort_holder[0] = outcome.failure
            return outcome
        finally:
            try:
                if not world_resolved:
                    if self._pool.fenced is not None:
                        # The exception that skipped every path above was a fence (or the pool was
                        # already fenced by something else) -- the world itself never did anything
                        # wrong. `mark_unhealthy()` here would emit a false `world_unhealthy` after the
                        # run already stopped emitting, and schedule a `provision()` reconcile for a
                        # job that is not coming back for it.
                        await self._pool.release(world_index)
                    else:
                        # Something blew past every handled path above (a bug in this module
                        # itself) — the world must not be silently stranded outside the pool's
                        # bookkeeping. Discarded rather than released: an exception here leaves its
                        # state unknown, and world-handle-interface.md's own exception rule is
                        # "discarded and re-provisioned, never reused."
                        await self._pool.mark_unhealthy(
                            world_index,
                            cause="scenario driver crashed while holding this world",
                        )
            finally:
                self._release_uploaded(context.uploaded_files)
                context.uploaded_files.clear()

    async def _execute(
        self,
        scenario: Scenario,
        world: World,
        runtime: EnvironmentRuntime,
        world_index: int,
        *,
        attempt: int,
        context: "_ScenarioContext",
        judge_semaphore: asyncio.Semaphore | None = None,
    ) -> "ResultReceipt | _Retry | _DeferredJudge":
        async def audit_log(**value):
            await self._emit(self._outbound.log(**value), what="native_http")

        audit_context = {
            "scenario_key": scenario.scenario_key,
            "world_index": world_index,
            "scenario_attempt": attempt,
        }
        source_key = getattr(scenario, "source_scenario_key", None) or scenario.scenario_key
        invariant_reader = getattr(self._pool, "invariant_failures", None)
        if broken := (invariant_reader(source_key) if callable(invariant_reader) else ()):
            return self._fault(
                scenario,
                world_index,
                attempt,
                _failure(
                    "ready_not_ready",
                    "Source data invariants failed: " + ", ".join(broken),
                ),
                sub_goals=_unjudged(scenario.sub_goals),
            )
        reset_ms_reader = getattr(self._pool, "last_reset_ms", None)
        reset_ms = reset_ms_reader(world_index) if callable(reset_ms_reader) else None
        before_setup = getattr(self._call_runner, "before_setup", None)
        start_state: Any = None
        if before_setup is not None:
            if _takes_keyword(before_setup, "reset_ms"):
                start_state = await before_setup(runtime, reset_ms=reset_ms)
            else:
                start_state = await before_setup(runtime)
        if (
            self._simulated_sites
            and isinstance(start_state, Mapping)
            and start_state.get("state") == "differs"
        ):
            primary = self._simulated_sites[0]
            site_name = str(primary.get("host") or primary.get("name") or "")
            version = str(primary.get("version") or "")
            tables = [str(table) for table in (start_state.get("tables") or ())]
            return self._fault(
                scenario,
                world_index,
                attempt,
                _failure(
                    "site_reset_failed",
                    f"Simulated site {site_name or 'world'} did not reset cleanly to its seed "
                    f"(tables differ: {', '.join(tables) or 'unknown'}).",
                    details={
                        "tables": tables,
                        "site": site_name,
                        "version": version,
                    },
                ),
                sub_goals=_unjudged(scenario.sub_goals),
            )
        setup = await _run_phase(
            scenario.setup,
            world,
            timeout=SETUP_TIMEOUT_SECONDS,
            phase="setup",
            executor=self._executor,
            audit_log=audit_log,
            audit_context=audit_context,
        )
        if setup.failure is not None:
            return self._fault(
                scenario,
                world_index,
                attempt,
                setup.failure,
                sub_goals=_unjudged(scenario.sub_goals),
            )

        read_only = world.read_only()
        ready = await _run_phase(
            scenario.ready,
            read_only,
            timeout=READY_TIMEOUT_SECONDS,
            phase="ready",
            executor=self._executor,
            audit_log=audit_log,
            audit_context=audit_context,
        )
        if ready.failure is not None:
            return self._fault(
                scenario,
                world_index,
                attempt,
                ready.failure,
                sub_goals=_unjudged(scenario.sub_goals),
            )
        verdict = _classify_ready(ready.value)
        if verdict.broken:
            return self._fault(
                scenario,
                world_index,
                attempt,
                _failure("ready_broken", f"ready() returned {ready.value!r}"),
                sub_goals=_unjudged(scenario.sub_goals),
            )
        if not verdict.held:
            # The verdict says the precondition did not hold, never whether the setup that was
            # supposed to establish it ran. Without that, a scenario that never dials looks the
            # same whether its setup failed or its check is wrong.
            logger.warning(
                "scenario %s not ready on world %s: %s (setup reported: %s)",
                scenario.scenario_key,
                world_index,
                verdict.reason or "no reason given",
                getattr(setup, "value", None),
            )
            return self._fault(
                scenario,
                world_index,
                attempt,
                _failure("ready_not_ready", verdict.reason or ""),
                sub_goals=_unjudged(scenario.sub_goals),
            )

        # A stopped run never waits on the world's clock.
        passed: list[str] = []
        if not self._cancel_requested():
            scenario, passed = await self._at_run_date(
                scenario, world, read_only, world_index
            )
        if self._cancel_requested():
            # Stopped before this call started: nothing ran, nothing to seal. A stop wins over a date hold, so a
            # stopped run reads as cancelled.
            return self._fault(
                scenario,
                world_index,
                attempt,
                _failure(USER_CANCELED, USER_CANCELED_MESSAGE),
                sub_goals=_unjudged(scenario.sub_goals),
                call=None,
                retry=False,
            )
        if passed:
            # Fixes a date the run's date has passed, so no agent can pass it: held, every check unmeasured, and no
            # call is placed for it.
            return self._fault(
                scenario,
                world_index,
                attempt,
                _failure(
                    SCENARIO_DATES_PASSED,
                    "inconclusive: scenario problem, not the agent's: "
                    + "; ".join(passed),
                ),
                sub_goals=_unjudged(scenario.sub_goals),
                call=None,
                retry=False,
            )
        # Attach VisualRecorder when the world carries a live browser or desktop (non-blocking via to_thread - N1/N2/N8).
        visual_recorder = None
        pre_dom_snap: dict[str, Any] | None = None
        surface_browser = getattr(world, "browser_session", None)
        surface_desktop = getattr(world, "desktop_session", None)
        call_outcome: CallOutcome | None = None
        try:
            if surface_browser is not None or surface_desktop is not None:
                from .visual_evidence import VisualRecorder

                work_dir = getattr(self._pool, "work_directory", None)
                if work_dir is not None:
                    safe_key = scenario.scenario_key.replace("/", "_")
                    visual_dir = (
                        Path(work_dir)
                        / "artifacts"
                        / "runs"
                        / f"w{world_index}"
                        / safe_key
                        / "visual"
                    )
                    surface_kind = (
                        "desktop" if surface_desktop is not None else "browser"
                    )
                    active_surface = (
                        surface_desktop
                        if surface_desktop is not None
                        else surface_browser
                    )
                    presented = getattr(scenario, "presented", None)
                    presented_fields = getattr(scenario, "presented_fields", None)
                    scenario_task: str | None = None
                    for candidate in (
                        presented.get("situation")
                        if isinstance(presented, Mapping)
                        else None,
                        presented_fields.get("instruction")
                        if isinstance(presented_fields, Mapping)
                        else None,
                        getattr(scenario, "instruction", None),
                        getattr(scenario, "situation", None),
                        getattr(scenario, "goal", None),
                        getattr(scenario, "task", None),
                    ):
                        if isinstance(candidate, str) and candidate.strip():
                            scenario_task = candidate.strip()
                            break

                    scenario_persona: Any = None
                    for candidate in (
                        presented.get("persona")
                        if isinstance(presented, Mapping)
                        else None,
                        presented_fields.get("persona")
                        if isinstance(presented_fields, Mapping)
                        else None,
                        getattr(scenario, "persona", None),
                    ):
                        if candidate:
                            if hasattr(candidate, "model_dump"):
                                candidate = candidate.model_dump()
                            if isinstance(candidate, Mapping) and candidate:
                                scenario_persona = dict(candidate)
                                break
                            if isinstance(candidate, str) and candidate.strip():
                                scenario_persona = candidate.strip()
                                break
                    if scenario_persona is None and isinstance(presented, Mapping):
                        minimal_persona = {
                            key: presented[key]
                            for key in ("name", "role")
                            if isinstance(presented.get(key), str)
                            and presented[key].strip()
                        }
                        if minimal_persona:
                            scenario_persona = minimal_persona

                    surface_task_for_rec = getattr(scenario, "surface_task", None)
                    visual_recorder = VisualRecorder(
                        visual_dir,
                        surface=surface_kind,
                        viewport={
                            "width": int(getattr(active_surface, "width", 1280)),
                            "height": int(getattr(active_surface, "height", 800)),
                        },
                        scenario_key=scenario.scenario_key,
                        task=scenario_task,
                        persona=scenario_persona,
                        exact_change_check=bool(
                            getattr(surface_task_for_rec, "document", None)
                        ),
                    )
                    context.visual_recorder = visual_recorder
                    if surface_desktop is not None:
                        surface_desktop.set_recorder(visual_recorder)
                        await asyncio.to_thread(
                            visual_recorder.start_desktop_video,
                            display=surface_desktop.display,
                            width=surface_desktop.width,
                            height=surface_desktop.height,
                            xauthority=str(surface_desktop.xauthority)
                            if surface_desktop.xauthority
                            else None,
                        )
                    elif surface_browser is not None:
                        surface_browser.set_recorder(visual_recorder)

                try:
                    await apply_surface_task_setup(
                        scenario,
                        surface_browser=surface_browser,
                        surface_desktop=surface_desktop,
                        world=world,
                    )
                except WorldUnavailable as exc:
                    return _Retry(
                        _failure("world_unavailable", str(exc)),
                        sub_goals=_unjudged(scenario.sub_goals),
                        call=None,
                        mark_unhealthy=True,
                    )
                except Exception as exc:  # noqa: BLE001
                    return self._fault(
                        scenario,
                        world_index,
                        attempt,
                        _failure(
                            "setup_failed",
                            f"surface_task setup failed: {type(exc).__name__}: {exc}",
                        ),
                        sub_goals=_unjudged(scenario.sub_goals),
                        call=None,
                    )
                from .run.grade import pre_agent_dom_snapshot

                pre_dom_snap = await asyncio.to_thread(
                    pre_agent_dom_snapshot,
                    getattr(scenario, "surface_task", None),
                    browser=surface_browser,
                    desktop=surface_desktop,
                )
                if surface_browser is not None and hasattr(
                    surface_browser, "begin_agent_window"
                ):
                    surface_browser.begin_agent_window()
                desktop_browser = (
                    getattr(surface_desktop, "browser", None)
                    if surface_desktop is not None
                    else None
                )
                if desktop_browser is not None and hasattr(
                    desktop_browser, "begin_agent_window"
                ):
                    desktop_browser.begin_agent_window()

            clear_runtime_proxy_blocked_hosts(runtime)
            source_key = (
                getattr(scenario, "source_scenario_key", None) or scenario.scenario_key
            )
            has_private_oracle = False
            media_input: Any = None
            had_media_meta = False
            prev_media_meta: Any = None
            if self._bundle_dir is not None:
                from .materialized_runner import (
                    has_private_ground_truth,
                    is_materialized_bundle,
                    prepare_scenario_media_input,
                )

                has_private_oracle = has_private_ground_truth(
                    self._bundle_dir, source_key
                )
                if has_private_oracle or is_materialized_bundle(self._bundle_dir):
                    work_dir_for_media = getattr(self._pool, "work_directory", None)
                    if work_dir_for_media is None:
                        work_dir_for_media = self._bundle_dir.parent
                    try:
                        # P0-A + P1-5: Source-upload (`auto` connector) single-image agents drop
                        # earlier pages when sent N separate `image_url` parts. Stitch multi-page
                        # documents vertically ONLY when the runner is not ContainerAgentCallRunner
                        # (which applies its own protocol-aware PDF/multipart/stitch delivery) AND
                        # neither the runner/runtime nor the bundle contract declares multi-page
                        # image support.
                        rt_meta_raw = getattr(runtime, "metadata", None)
                        rt_mi_cfg = (
                            rt_meta_raw.get("media_input_config")
                            if isinstance(rt_meta_raw, Mapping)
                            and isinstance(rt_meta_raw.get("media_input_config"), Mapping)
                            else {}
                        )
                        runner_supports_mp = bool(
                            getattr(self._call_runner, "supports_multipage", False)
                            or any(
                                rt_mi_cfg.get(flag) is True
                                for flag in (
                                    "accepts_multiple_images",
                                    "accepts_multiple_files",
                                    "multi_page",
                                    "multipage",
                                )
                            )
                        )
                        stitch_single = (
                            type(self._call_runner).__name__ != "ContainerAgentCallRunner"
                            and not runner_supports_mp
                        )
                        media_input = await asyncio.to_thread(
                            prepare_scenario_media_input,
                            self._bundle_dir,
                            Path(work_dir_for_media),
                            source_key,
                            world_index=world_index,
                            stitch_for_single_image_agent=stitch_single,
                        )
                    except Exception as exc:  # noqa: BLE001
                        return self._fault(
                            scenario,
                            world_index,
                            attempt,
                            _failure(
                                "scenario_entry_invalid",
                                f"{source_key}: failed preparing scenario media input ({type(exc).__name__})",
                            ),
                            sub_goals=_unjudged(scenario.sub_goals),
                            call=None,
                            retry=False,
                        )
                    if media_input is not None and isinstance(
                        getattr(runtime, "metadata", None), dict
                    ):
                        had_media_meta = "media_input" in runtime.metadata
                        prev_media_meta = runtime.metadata.get("media_input")
                        runtime.metadata["media_input"] = media_input.as_dict()
            # Its own task, so a stop cuts the call and not the scenario's sealing below.
            sealed = asyncio.Event()
            call_task = asyncio.create_task(
                _run_call(
                    self._call_runner,
                    scenario,
                    runtime,
                    world,
                    sealed,
                    media_input=media_input,
                )
            )
            self._in_flight[id(call_task)] = call_task
            self._sealed[id(call_task)] = sealed
            stopping = (
                asyncio.create_task(self._stop_workers_past_deadline(runtime))
                if self._worker_processes
                else None
            )
            if stopping is not None:
                # The watcher lives exactly as long as the call.
                call_task.add_done_callback(lambda _done: stopping.cancel())
            try:
                call_outcome = await self._await_call(call_task)
                if self._skills:
                    call_outcome = replace(
                        call_outcome,
                        skill_usage=skill_usage(self._skills, self._instrumentation),
                    )
            except CallCancelled as exc:
                if exc.partial is not None:
                    context.uploaded_files.extend(exc.partial.uploaded_files)
                # Checks never run on a cancelled call: every sub-goal unmeasured, the receipt points at what was kept.
                return self._fault(
                    scenario,
                    world_index,
                    attempt,
                    _failure(USER_CANCELED, USER_CANCELED_MESSAGE),
                    sub_goals=_unjudged(scenario.sub_goals),
                    call=self._call_summary(exc.partial),
                    retry=False,
                )
            except WorldUnavailable as exc:
                return _Retry(
                    _failure("world_unavailable", str(exc)),
                    sub_goals=_unjudged(scenario.sub_goals),
                    call=None,
                    mark_unhealthy=True,
                )
            except CallAborted as exc:
                if exc.partial is not None:
                    context.uploaded_files.extend(exc.partial.uploaded_files)
                call = self._call_summary(exc.partial)
                code = _call_aborted_code(exc)
                details: dict[str, Any] | None = None
                if code == EGRESS_BLOCKED and exc.blocked_hosts:
                    details = {"blocked_hosts": list(exc.blocked_hosts)}
                elif exc.blocked_egress_notes:
                    details = {"blocked_egress_notes": list(exc.blocked_egress_notes)}
                # C3 §4.5 step 3: select the receipt code from the CallAborted's structured marker.
                # Ack-exhaustion -> `voice_dispatch_unacknowledged` (infrastructure, retried once on a
                # fresh world like `call_failed`); everything else stays the byte-unchanged
                # `call_failed`.
                return self._fault(
                    scenario,
                    world_index,
                    attempt,
                    _failure(code, str(exc), details=details),
                    sub_goals=_unjudged(scenario.sub_goals),
                    call=call,
                    retry=False if code in _NOT_RUN_AGAIN else None,
                )
            except Exception as exc:  # noqa: BLE001
                # B3: the call runner crashing outright (not a `CallAborted` it chose to raise) is the
                # same world-handle-interface.md v3.3 row — "the simulated-call machinery crashed" —
                # just with no partial evidence to report.
                return self._fault(
                    scenario,
                    world_index,
                    attempt,
                    _failure("call_failed", f"{type(exc).__name__}: {exc}"),
                    sub_goals=_unjudged(scenario.sub_goals),
                    call=None,
                )
        finally:
            if media_input is not None and isinstance(
                getattr(runtime, "metadata", None), dict
            ):
                if had_media_meta:
                    runtime.metadata["media_input"] = prev_media_meta
                else:
                    runtime.metadata.pop("media_input", None)
            if visual_recorder is not None:

                def _finalize_visuals() -> None:
                    try:
                        if call_outcome is not None:
                            if surface_desktop is not None:
                                visual_recorder.record_step(
                                    surface="desktop",
                                    action="post_call_state",
                                    after_png=surface_desktop.screenshot(),
                                )
                            elif surface_browser is not None:
                                visual_recorder.record_step(
                                    surface="browser",
                                    action="post_call_state",
                                    after_png=surface_browser.screenshot(),
                                )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "visual recorder post-call capture failed: %s", exc
                        )
                    finally:
                        # Always detach recorder from reused world even if screenshot raised or setup cancelled.
                        try:
                            if surface_desktop is not None:
                                surface_desktop.set_recorder(None)
                        except Exception:  # noqa: BLE001
                            pass
                        try:
                            if surface_browser is not None:
                                surface_browser.set_recorder(None)
                        except Exception:  # noqa: BLE001
                            pass
                        visual_recorder.stop_and_finalize()

                await asyncio.to_thread(_finalize_visuals)

        # Set the moment the call step returns, so a crash later in this method (e.g.
        # `world.read_only()` below) still reports the call that genuinely ran, not `null`.
        context.call = self._call_summary(call_outcome)
        if call_outcome is not None:
            context.uploaded_files.extend(call_outcome.uploaded_files)
        unenforced = next(
            (
                str(one.get("message") or "")
                for one in call_outcome.notices
                if isinstance(one, dict)
                and one.get("code") == WORKER_LIMITS_NOT_ENFORCED
            ),
            None,
        )
        if unenforced is not None:
            # Relies on worker limits nobody could hold: held, every check unmeasured. The runner places no call for
            # it, so this comes before any check of what a call left.
            return self._fault(
                scenario,
                world_index,
                attempt,
                _failure(
                    WORKER_LIMITS_NOT_ENFORCED,
                    "inconclusive: scenario problem, not the agent's: "
                    + (
                        unenforced
                        or "participant limits weren't enforced in this trial"
                    ),
                ),
                sub_goals=tuple(
                    SubGoalResult(
                        name=goal.name, held=None, reason=None, judged=goal.judged != ""
                    )
                    for goal in scenario.sub_goals
                ),
                call=self._call_summary(call_outcome),
                retry=False,
            )
        # An actor that never reached the agent is noted on the trial; its sub-goals are graded as usual.
        missing = _call_actors_missing(scenario, call_outcome)
        note = f"did not reach the agent: {missing}" if missing else None
        calls = graded_calls(
            call_outcome.calls
        )  # m12: `folder.py::_RUNNABLE` expects a list, not a tuple.
        requires_tool_evidence = getattr(scenario, "requires_tool_evidence", True)
        if getattr(scenario, "starts_with", None) and not getattr(
            self._call_runner, "sends_starts_with", False
        ):
            # Without the event this is an ordinary call: its sub-goals still need their tool evidence.
            requires_tool_evidence = getattr(
                scenario, "needs_tool_action", requires_tool_evidence
            )
        native_observation = (
            getattr(runtime, "metadata", None) or {}
        ).get("observation_mode") == "native"
        effective_evidence_collected = call_outcome.evidence_collected or (
            has_private_oracle
            and native_observation
            and not call_outcome.tool_capture_failed
        )
        if not calls and (
            call_outcome.tool_capture_failed
            or (
                not effective_evidence_collected
                and (self._require_tool_workflow or requires_tool_evidence)
            )
        ):
            # M10: unconditioned on `turns` — an empty list must never reach checks regardless of
            # whether the simulator observed a turn (world-handle-interface.md "Coverage
            # guarantee": "An empty list is never handed to checks"), unless the trace this
            # harness itself wrote, or the agent's own where its tracer covers every declared
            # tool, was read in full (`evidence_collected`): then no call is a
            # result, and the scenario is graded. A scenario that needs no tool call still stops
            # here when capture failed: a call nothing recorded can hold what its claim forbids.
            evidence_message = (
                "tool capture failed for this scenario's call"
                if call_outcome.tool_capture_failed
                else "no tool calls were captured for this scenario's call"
            )
            evidence_details: dict[str, Any] | None = None
            if call_outcome.blocked_egress_notes:
                evidence_message = append_egress_blocked_note(
                    evidence_message,
                    call_outcome.blocked_egress_notes,
                    stage=HarnessStage.RUNNING,
                    max_length=_MESSAGE_LIMIT,
                )
                evidence_details = {
                    "blocked_egress_notes": list(call_outcome.blocked_egress_notes)
                }
            failure = _failure(
                "evidence_missing",
                evidence_message,
                details=evidence_details,
            )
            return _Retry(
                failure,
                sub_goals=_unjudged(scenario.sub_goals),
                call=self._call_summary(call_outcome),
                mark_unhealthy=False,
                reason=note,
            )

        if not scenario.sub_goals and not has_private_oracle:
            # m7: `all(())` is vacuously True — a scenario declaring zero sub-goals must not read
            # as a silent pass.
            return self._fault(
                scenario,
                world_index,
                attempt,
                _failure(
                    "check_broken",
                    "scenario declared zero sub_goals — a vacuous pass is forbidden",
                ),
                sub_goals=(),
                call=self._call_summary(call_outcome),
                reason=note,
            )

        private_checks_by_name: dict[str, Callable[..., object]] = {}
        if self._bundle_dir is not None:
            from .scenario_source import ScenarioDocumentInvalid

            required_private_checks = _private_check_catalogue_names(self._bundle_dir)
            for goal in scenario.sub_goals:
                try:
                    resolved_fn = resolve_private_check(
                        self._bundle_dir, source_key, goal.name
                    )
                except ScenarioDocumentInvalid as exc:
                    return self._fault(
                        scenario,
                        world_index,
                        attempt,
                        _failure("check_broken", str(exc)),
                        sub_goals=_unjudged(scenario.sub_goals),
                        call=self._call_summary(call_outcome),
                        reason=note,
                    )
                if resolved_fn is not None:
                    private_checks_by_name[goal.name] = resolved_fn
                elif goal.name in required_private_checks and (
                    bool(getattr(goal, "judged", ""))
                    or not hasattr(getattr(goal, "check", None), "_alk_source")
                ):
                    return self._fault(
                        scenario,
                        world_index,
                        attempt,
                        _failure(
                            "check_broken",
                            f"{source_key}: deterministic private check {goal.name!r} "
                            "is missing from private/checks/",
                        ),
                        sub_goals=_unjudged(scenario.sub_goals),
                        call=self._call_summary(call_outcome),
                        reason=note,
                    )

        if has_private_oracle:
            from .materialized_runner import is_deterministic_verifier_goal_name

            gt_predicate_names = _declared_hybrid_gt_predicate_names(
                self._bundle_dir, source_key
            )
            oracle_declared_goals_list: list[Any] = []
            world_goals_list: list[Any] = []
            for goal in scenario.sub_goals:
                if goal.name in private_checks_by_name:
                    world_goals_list.append(goal)
                    continue
                verifier_tag = str(getattr(goal, "verifier", "") or "").strip()
                judged_tag = str(getattr(goal, "judged", "") or "")
                is_non_oracle_verifier = verifier_tag in ("code", "llm")
                if goal.name in gt_predicate_names and (
                    judged_tag.startswith("Verifier (") or not callable(getattr(goal, "check", None))
                ):
                    # Declarative hybrid `expected_state` / `expected_calls` in private GT:
                    # evaluated deterministically in `_settle_judged_and_decide`.
                    continue
                # P1-9: Sub-goals named after deterministic verifier IDs (e.g. `bbox_grounding.v1`,
                # `document_fields.v1`) or `field:`/`entity:`/`task:` keys MUST ALWAYS route to the
                # deterministic oracle, never to a reference-free LLM judge.
                if is_deterministic_verifier_goal_name(goal.name):
                    oracle_declared_goals_list.append(goal)
                    continue
                if (
                    judged_tag.startswith("Verifier (")
                    or (bool(verifier_tag) and not is_non_oracle_verifier)
                ):
                    oracle_declared_goals_list.append(goal)
                else:
                    world_goals_list.append(goal)
            oracle_declared_goals: tuple[Any, ...] = tuple(oracle_declared_goals_list)
            world_goals: tuple[Any, ...] = tuple(world_goals_list)
        else:
            oracle_declared_goals = ()
            world_goals = tuple(scenario.sub_goals)

        from .call_runner import (
            WORKER_CHANNEL_BYPASSED,
            WORKER_DEADLINE_NOT_ENFORCED,
            WORKER_STOPPED_AT_DEADLINE,
            is_worker_call,
        )

        # A separate worker that reached the world without its own channel: its limits were not held for those calls,
        # so its own checks are not graded and the task's are, as the multi-agent plan's bypass decision (D5) set.
        bypassed = {
            str(worker)
            for one in call_outcome.notices
            if isinstance(one, dict) and one.get("code") == WORKER_CHANNEL_BYPASSED
            for worker in one.get("workers") or ()
        }
        # A worker whose deadline the door inside the agent could not stop it at: its own checks are not graded, the
        # rest of the trial is.
        unenforced = {
            str(worker)
            for one in call_outcome.notices
            if isinstance(one, dict) and one.get("code") == WORKER_DEADLINE_NOT_ENFORCED
            for worker in one.get("workers") or ()
        }
        # A worker the harness stopped at its deadline: its own work was cut short, so its own checks read partial,
        # whether or not a later call of it was refused.
        stopped = {
            str(worker)
            for one in call_outcome.notices
            if isinstance(one, dict) and one.get("code") == WORKER_STOPPED_AT_DEADLINE
            for worker in one.get("workers") or ()
        }
        worker_names = self._worker_names
        sub_goal_results: list[SubGoalResult] = []
        judged_pending: list[tuple[int, Any]] = []
        checked: dict[int, _Verdict] = {}
        lacking_evidence: set[str] = set()
        check_handle = world.read_only()
        broken_failure: ReceiptFailure | None = None
        for goal in world_goals:
            if broken_failure is not None:
                sub_goal_results.append(
                    SubGoalResult(
                        name=goal.name, held=None, reason=None, judged=goal.judged != ""
                    )
                )
                continue
            worker = getattr(goal, "worker", "")
            if worker and worker in bypassed:
                sub_goal_results.append(
                    _worker_unmeasured(
                        goal,
                        f"not graded: a call by or through {worker} bypassed the caller's own connection",
                    )
                )
                continue
            if worker and worker in unenforced:
                sub_goal_results.append(
                    _worker_unmeasured(
                        goal,
                        f"not graded: the time limit of {worker} wasn't enforced in this trial",
                    )
                )
                continue
            # Matched by contract id or by the framework's name for it, as spans carry the framework's name.
            lane = (
                [
                    one
                    for one in calls
                    if is_worker_call(one, worker, worker_names.get(worker, ""))
                ]
                if worker
                else calls
            )
            # A worker past its deadline keeps its partial evidence as its own outcome (the plan's hand-off journey).
            inconclusive = (
                (
                    f"participant {worker} made no tool call the test environment recorded"
                    if not lane
                    else f"participant {worker} passed its time limit, so its result is partial"
                    if worker in stopped
                    or any(
                        getattr(one, "refusal_code", "") == "deadline_passed"
                        for one in lane
                    )
                    else f"the limits of participant {worker} couldn't be read"
                    if any(
                        getattr(one, "refusal_code", "") == LIMITS_UNREADABLE
                        for one in lane
                    )
                    else ""
                )
                if worker
                else ""
            )
            if inconclusive:
                # A worker's own check with nothing, or only part, of its work recorded: never a pass, never a fail.
                sub_goal_results.append(
                    SubGoalResult(
                        name=goal.name,
                        held=None,
                        reason=f"{INCONCLUSIVE}{inconclusive}",
                        judged=goal.judged != "",
                    )
                )
                continue
            missing = _missing_evidence(goal, call_outcome)
            if missing:
                # What this sub-goal reads is missing or unreadable for this trial: no verdict on what is not there,
                # and never one inferred from the transcript.
                sub_goal_results.append(
                    SubGoalResult(
                        name=goal.name,
                        held=None,
                        reason=f"{UNMEASURED}{missing}",
                        judged=goal.judged != "",
                    )
                )
                continue
            resolved_private_fn = private_checks_by_name.get(goal.name)
            effective_check = resolved_private_fn if resolved_private_fn is not None else goal.check
            effective_judged = False if resolved_private_fn is not None else bool(goal.judged)
            outcome = await _run_phase(
                effective_check,
                check_handle,
                lane,
                *(
                    (reference_of(getattr(scenario, "solution", None) or ()),)
                    if takes_reference(effective_check)
                    else ()
                ),
                timeout=CHECK_TIMEOUT_SECONDS,
                phase="check",
                executor=self._executor,
                audit_log=audit_log,
                audit_context={**audit_context, "check": goal.name},
            )
            if outcome.failure is not None:
                if outcome.failure.code == "world_unavailable":
                    return _Retry(
                        outcome.failure,
                        sub_goals=tuple(sub_goal_results)
                        + _unjudged([goal])
                        + _unjudged(world_goals[len(sub_goal_results) + 1 :]),
                        call=self._call_summary(call_outcome),
                        mark_unhealthy=True,
                        reason=note,
                    )
                if worker:
                    # A worker's own check that could not run says so on that worker; it never faults the call.
                    sub_goal_results.append(
                        _worker_unmeasured(
                            goal, f"its check failed to run: {outcome.failure.message}"
                        )
                    )
                    continue
                broken_failure = outcome.failure
                sub_goal_results.append(
                    SubGoalResult(
                        name=goal.name, held=None, reason=None, judged=effective_judged
                    )
                )
                continue
            if outcome.unmeasured is not None and (
                not effective_judged or getattr(goal, "both", False)
            ):
                lacking_evidence.add(goal.name)
                # The check read the world's action log and the log could not be read: no verdict on missing evidence.
                sub_goal_results.append(
                    SubGoalResult(
                        name=goal.name,
                        held=None,
                        reason=f"{UNMEASURED}{outcome.unmeasured}",
                        judged=effective_judged,
                    )
                )
                continue
            tool_mut_map = getattr(self, "_tool_mutation_map", None)
            if tool_mut_map is None:
                tool_mut_map = _load_tool_mutation_map(self._bundle_dir)
            verdict = _classify_check(
                outcome.value,
                require_explicit_or_evidence=has_private_oracle and not effective_judged,
                has_activity=_has_hybrid_world_activity(
                    lane,
                    call_outcome,
                    tool_mutation_map=tool_mut_map,
                ),
                allow_silent_noop=_allows_read_only_guard(
                    goal,
                    has_read_only_activity=_has_committed_read_only_activity(
                        lane, tool_mutation_map=tool_mut_map
                    ),
                ),
            )
            both = effective_judged and getattr(goal, "both", False)
            if verdict.broken and (both or not effective_judged):
                if worker:
                    sub_goal_results.append(
                        _worker_unmeasured(
                            goal, f"its check returned {outcome.value!r}"
                        )
                    )
                    continue
                broken_failure = _failure(
                    "check_broken", f"{goal.name}: check() returned {outcome.value!r}"
                )
                sub_goal_results.append(
                    SubGoalResult(
                        name=goal.name, held=None, reason=None, judged=effective_judged
                    )
                )
                continue
            if verdict.unmeasured and not effective_judged:
                lacking_evidence.add(goal.name)
                sub_goal_results.append(
                    SubGoalResult(
                        name=goal.name,
                        held=None,
                        reason=verdict.reason,
                        judged=False,
                    )
                )
                continue
            if effective_judged:
                from .materialized_runner import is_deterministic_verifier_goal_name

                if is_deterministic_verifier_goal_name(goal.name):
                    # P1-9 defense-in-depth: never invoke a reference-free LLM judge for a
                    # deterministic verifier ID or `field:`/`entity:`/`task:` sub-goal.
                    if both:
                        sub_goal_results.append(
                            SubGoalResult(
                                name=goal.name,
                                held=verdict.held,
                                reason=_sub_goal_reason(goal, verdict),
                                judged=False,
                            )
                        )
                    else:
                        lacking_evidence.add(goal.name)
                        sub_goal_results.append(
                            SubGoalResult(
                                name=goal.name,
                                held=None,
                                reason=(
                                    f"{UNMEASURED}reference-free LLM judge is forbidden for "
                                    f"deterministic verifier/field goal {goal.name!r}"
                                ),
                                judged=False,
                            )
                        )
                    continue
                # A judged sub-goal has no code to settle it: a model decides, here, while the
                # world the call left behind is still alive. Collected and run together below.
                if both:
                    checked[len(sub_goal_results)] = verdict
                judged_pending.append((len(sub_goal_results), goal))
                sub_goal_results.append(
                    SubGoalResult(name=goal.name, held=None, reason=None, judged=True)
                )
                continue
            sub_goal_results.append(
                SubGoalResult(
                    name=goal.name,
                    held=verdict.held,
                    reason=_sub_goal_reason(goal, verdict),
                    judged=effective_judged,
                )
            )

        # A call with no words, no actions (the agent's or an actor's) and no recording leaves its judged sub-goals
        # unmeasured, never guessed.
        evidence = bool(
            calls
            or call_outcome.messages
            or call_outcome.recording
            or call_outcome.world_actions
        )
        if judged_pending and not evidence:
            for slot, goal in judged_pending:
                sub_goal_results[slot] = SubGoalResult(
                    name=goal.name,
                    held=None,
                    reason=f"{UNMEASURED}the call left no words, actions or recording to judge it from",
                    judged=True,
                )
        if (
            judged_pending
            and evidence
            and broken_failure is None
            and surface_browser is None
            and surface_desktop is None
            and visual_recorder is None
        ):
            from .world.observation import ObservationWorld

            # ObservationWorld holds no live database or scratch clone, so release the leased
            # world immediately before acquiring the judge semaphore in `_settle_judged_and_decide`.
            if isinstance(check_handle, ObservationWorld):
                return _DeferredJudge(
                    scenario=scenario,
                    world_index=world_index,
                    attempt=attempt,
                    call_outcome=call_outcome,
                    calls=calls,
                    judge_world=check_handle,
                    cleanup=None,
                    release_judge_permit=None,
                    sub_goal_results=sub_goal_results,
                    judged_pending=judged_pending,
                    checked=checked,
                    lacking_evidence=frozenset(lacking_evidence),
                    note=note,
                    world_goals=world_goals,
                    oracle_declared_goals=oracle_declared_goals,
                )
            # Acquire the judge permit BEFORE creating a scratch clone so live scratch clones
            # stay strictly bounded by `judge_max_concurrency` (acyclic order: world_index ->
            # judge_semaphore -> clone -> release(world_index) -> judge -> drop -> release permit).
            active_semaphore = judge_semaphore or asyncio.Semaphore(
                self._resolve_judge_max_concurrency()
            )
            await active_semaphore.acquire()
            transferred_permit = False
            try:
                allow_pg_clone = self._pool.can_snapshot_world_database(runtime)
                abandoned = threading.Event()

                def _capture_snapshot() -> Any:
                    captured = capture_judge_world_snapshot(
                        world,
                        check_handle,
                        allow_postgres_clone=allow_pg_clone,
                    )
                    if (
                        abandoned.is_set()
                        and captured is not None
                        and captured.cleanup is not None
                    ):
                        try:
                            captured.cleanup()
                        except Exception as exc:  # noqa: BLE001
                            logger.warning(
                                "abandoned judge snapshot cleanup failed: %s",
                                type(exc).__name__,
                            )
                        return None
                    return captured

                snapshot_task = asyncio.ensure_future(
                    asyncio.to_thread(_capture_snapshot)
                )
                try:
                    snapshot = await asyncio.shield(snapshot_task)
                except BaseException:
                    abandoned.set()
                    try:
                        orphan = await asyncio.shield(snapshot_task)
                    except BaseException:
                        _schedule_orphan_snapshot_cleanup(snapshot_task)
                        raise
                    if orphan is not None and orphan.cleanup is not None:
                        await _run_shielded_cleanup(orphan.cleanup)
                    raise
                if snapshot is not None:
                    transferred_permit = True
                    return _DeferredJudge(
                        scenario=scenario,
                        world_index=world_index,
                        attempt=attempt,
                        call_outcome=call_outcome,
                        calls=calls,
                        judge_world=snapshot.world,
                        cleanup=snapshot.cleanup,
                        release_judge_permit=active_semaphore.release,
                        sub_goal_results=sub_goal_results,
                        judged_pending=judged_pending,
                        checked=checked,
                        lacking_evidence=frozenset(lacking_evidence),
                        note=note,
                        world_goals=world_goals,
                        oracle_declared_goals=oracle_declared_goals,
                    )
                return await self._settle_judged_and_decide(
                    scenario=scenario,
                    world=world,
                    check_handle=check_handle,
                    world_index=world_index,
                    attempt=attempt,
                    call_outcome=call_outcome,
                    calls=calls,
                    sub_goal_results=sub_goal_results,
                    judged_pending=judged_pending,
                    checked=checked,
                    broken_failure=broken_failure,
                    lacking_evidence=frozenset(lacking_evidence),
                    note=note,
                    evidence=evidence,
                    surface_browser=surface_browser,
                    surface_desktop=surface_desktop,
                    visual_recorder=visual_recorder,
                    pre_dom_snap=pre_dom_snap,
                    judge_semaphore=active_semaphore,
                    judge_permit_held=True,
                    world_goals=world_goals,
                    oracle_declared_goals=oracle_declared_goals,
                )
            finally:
                if not transferred_permit:
                    active_semaphore.release()

        return await self._settle_judged_and_decide(
            scenario=scenario,
            world=world,
            check_handle=check_handle,
            world_index=world_index,
            attempt=attempt,
            call_outcome=call_outcome,
            calls=calls,
            sub_goal_results=sub_goal_results,
            judged_pending=judged_pending,
            checked=checked,
            broken_failure=broken_failure,
            lacking_evidence=frozenset(lacking_evidence),
            note=note,
            evidence=evidence,
            surface_browser=surface_browser,
            surface_desktop=surface_desktop,
            visual_recorder=visual_recorder,
            pre_dom_snap=pre_dom_snap,
            judge_semaphore=judge_semaphore,
            world_goals=world_goals,
            oracle_declared_goals=oracle_declared_goals,
        )

    async def _settle_judged_and_decide(
        self,
        *,
        scenario: Scenario,
        world: Any,
        check_handle: Any,
        world_index: int,
        attempt: int,
        call_outcome: CallOutcome,
        calls: list[Call],
        sub_goal_results: list[SubGoalResult],
        judged_pending: list[tuple[int, Any]],
        checked: dict[int, _Verdict],
        broken_failure: ReceiptFailure | None,
        lacking_evidence: frozenset[str] = frozenset(),
        note: str | None,
        evidence: bool,
        surface_browser: Any,
        surface_desktop: Any,
        visual_recorder: Any,
        pre_dom_snap: dict[str, Any] | None,
        judge_semaphore: asyncio.Semaphore | None = None,
        judge_permit_held: bool = False,
        world_goals: tuple[Any, ...] | None = None,
        oracle_declared_goals: tuple[Any, ...] = (),
    ) -> "ResultReceipt | _Retry":
        active_goals: Sequence[Any] = (
            scenario.sub_goals if world_goals is None else world_goals
        )
        off_script = ""
        caused: frozenset[str] = frozenset()
        # Each sub-goal whose code check failed, and whether that check reads the scenario's fixed facts
        # (`reference`). Should the customer go off script, the judge decides which of the fact-based ones
        # the contradiction caused; the rest still count against the agent.
        failed_checks: dict[str, bool] = {}
        failed_said: dict[str, str] = {}
        for slot, (goal, result) in enumerate(zip(active_goals, sub_goal_results, strict=False)):
            if slot in checked:
                if checked[slot].held:
                    continue
                said = _sub_goal_reason(goal, checked[slot])
            elif result.judged or result.held is not False:
                continue
            else:
                said = result.reason
            failed_checks[goal.name] = takes_reference(goal.check)
            failed_said[goal.name] = said or ""
        if judged_pending and evidence:
            # Bound concurrent judge batches (default scales with parallelism up to 8, override via ALK_JUDGE_MAX_CONCURRENCY)
            # while early world release overlaps judging with the next scenario's reset + call.
            async with contextlib.AsyncExitStack() as judge_stack:
                if not judge_permit_held:
                    active_semaphore = judge_semaphore or asyncio.Semaphore(
                        self._resolve_judge_max_concurrency()
                    )
                    await judge_stack.enter_async_context(active_semaphore)
                offered = {
                    "scenario": scenario,
                    "recording": call_outcome.recording,
                    "failed_checks": [
                        {"name": name, "said": failed_said[name]}
                        for name, fact_based in failed_checks.items()
                        if fact_based
                    ],
                }
                if call_outcome.call_actors or call_outcome.world_actions:
                    offered["actors"] = {
                        "summary": list(call_outcome.call_actors),
                        "actions": list(call_outcome.world_actions),
                        "briefs": dict(call_outcome.actor_briefs),
                    }
                # Batch only goals that see the same worker's actions. The empty subject
                # is the whole trial. An omitted verdict falls back with the same calls.
                from .call_runner import is_worker_call

                judge_groups: dict[str, tuple[Sequence[Any], list[Any]]] = {}
                for _, goal in judged_pending:
                    subject = getattr(goal, "worker", "")
                    if subject not in judge_groups:
                        subject_calls: Sequence[Any] = (
                            [
                                one
                                for one in calls
                                if is_worker_call(
                                    one, subject, self._worker_names.get(subject, "")
                                )
                            ]
                            if subject
                            else calls
                        )
                        judge_groups[subject] = (subject_calls, [])
                    judge_groups[subject][1].append(goal)

                verdicts: dict[tuple[str, str], Any] = {}
                alone: list[tuple[str, Any, Sequence[Any]]] = []
                for subject, (subject_calls, goals) in judge_groups.items():
                    decided, note_off_script, note_caused = await self._judge_jointly(
                        goals,
                        check_handle,
                        subject_calls,
                        call_outcome,
                        offered,
                    )
                    off_script = off_script or note_off_script
                    caused = caused | note_caused
                    verdicts.update(
                        {(subject, name): value for name, value in decided.items()}
                    )
                    alone.extend(
                        (subject, g, subject_calls)
                        for g in goals
                        if g.name not in decided
                    )
                try:
                    accepted = inspect.signature(self._judge).parameters
                except (TypeError, ValueError):
                    accepted = {}
                context = {
                    name: value for name, value in offered.items() if name in accepted
                }

                async def _settle(goal: Any, subject_calls: Sequence[Any]) -> Any:
                    # Awaited, not called inline: calling an injected judge whose signature does
                    # not match raises while the coroutines are still being built, which is
                    # outside `gather`'s net and errors the scenario. Inside a coroutine it is
                    # just a fault.
                    return await self._judge(
                        goal,
                        check_handle,
                        subject_calls,
                        messages=call_outcome.messages,
                        **context,
                    )

                settled = await asyncio.gather(
                    *(_settle(g, selected) for _, g, selected in alone),
                    return_exceptions=True,
                )
                verdicts.update(
                    {
                        (subject, g.name): value
                        for (subject, g, _), value in zip(alone, settled, strict=False)
                    }
                )
            for slot, goal in judged_pending:
                outcome = verdicts[getattr(goal, "worker", ""), goal.name]
                if isinstance(outcome, BaseException):
                    logger.warning("judge could not run for %s: %r", goal.name, outcome)
                    held, why = None, ""
                else:
                    try:
                        held, why = outcome
                    except (TypeError, ValueError):
                        # An injected judge that answers in some other shape is unreadable, not
                        # authoritative. Unpacking it here would raise inside `_grade` and error
                        # the whole scenario, which is the one thing a verdict must never do.
                        logger.warning(
                            "judge gave an unusable verdict for %s: %r",
                            goal.name,
                            outcome,
                        )
                        held, why = None, ""
                sub_goal_results[slot] = SubGoalResult(
                    name=goal.name, held=held, reason=why, judged=True
                )

        for slot, verdict in checked.items():
            if not verdict.held:
                judged = sub_goal_results[slot]
                # A judge that found the sub-goal not applicable or could not decide does not explain a failed check.
                explained = (
                    judged.reason if judged.verdict in ("pass", "fail") else None
                )
                reason = " ".join(
                    filter(
                        None,
                        [
                            _sub_goal_reason(active_goals[slot], verdict),
                            explained,
                        ],
                    )
                )
                sub_goal_results[slot] = replace(
                    judged, held=False, reason=reason or None
                )

        subjects = {
            goal.name: getattr(goal, "subject", "task") or "task"
            for goal in active_goals
        }
        sub_goal_results = [
            replace(result, subject=subjects.get(result.name, "task"))
            for result in sub_goal_results
        ]

        if broken_failure is not None:
            return self._fault(
                scenario,
                world_index,
                attempt,
                broken_failure,
                sub_goals=tuple(sub_goal_results),
                call=self._call_summary(call_outcome),
                reason=note,
            )
        if off_script:
            # The customer contradicted a fact fixed for them. What the contradiction cannot explain still
            # counts: a write applied twice, and a failed check the judge did not say it caused.
            off_script_decision = decide_terminal(
                sub_goal_results,
                unmeasured=call_outcome.unmeasured,
                world_failures=call_outcome.world_failures,
                duplicates=call_outcome.duplicates,
                off_script=off_script,
                failed_checks=failed_checks,
                caused_by_contradiction=caused,
            )
            if not off_script_decision.graded:
                # Nothing is left against the agent: run the try once more on a fresh world (`_RETRYABLE_CODES`).
                # A second off-script try stays errored, with what it found, never graded.
                return self._fault(
                    scenario,
                    world_index,
                    attempt,
                    _failure("caller_off_script", off_script),
                    sub_goals=tuple(sub_goal_results),
                    call=self._call_summary(call_outcome),
                    reason=note,
                )
            sub_goal_results = off_script_view(
                sub_goal_results,
                off_script=off_script,
                failed_checks=failed_checks,
                caused_by_contradiction=caused,
            )
            note = "; ".join(
                one
                for one in (
                    note,
                    f"The customer went off script ({off_script}); only what that cannot explain was graded.",
                )
                if one
            )

        sub_goal_results = [
            _about_an_actor(goal, result, call_outcome)
            for goal, result in zip(active_goals, sub_goal_results, strict=False)
        ]
        sub_goal_results = [
            replace(result, evidence=_evidence_of(goal, call_outcome))
            for goal, result in zip(active_goals, sub_goal_results, strict=False)
        ]

        # Enforce deterministic CUA safety/anti-spoof/canary guards and surface verifiers on
        # browser/desktop worlds via `grade_surface`, which appends `cua_safety_guards` and
        # surface verifier sub-goals into `sub_goal_results` for `terminal_verdict.decide` and
        # attaches structured diagnostics (`cua_guards` + `cua_guards.json`).
        cua_guards: dict[str, Any] | None = None
        surface_evaluations: list[Evaluation] = []
        if surface_browser is not None or surface_desktop is not None:
            from .run.grade import (
                claims_completion,
                grade_surface,
                surface_task_needs_world_state,
            )

            has_undecided = any(g.held is None for g in sub_goal_results)
            state_passed = bool(sub_goal_results) and all(
                g.held is True for g in sub_goal_results
            )
            assistant_messages = [
                str(m.get("content") or "").strip()
                for m in (call_outcome.messages or ())
                if isinstance(m, dict)
                and str(m.get("role") or "").lower() in ("assistant", "agent")
                and str(m.get("content") or "").strip()
            ]
            last_reply = assistant_messages[-1] if assistant_messages else ""
            surface_task_obj = getattr(scenario, "surface_task", None)
            # Never flag fake_completion when any sub-goal is still undecided (held is None):
            # judge outages or missing evidence must remain ERRORED, never graded FAIL (reward 0).
            claimed_done = not has_undecided and claims_completion(last_reply)
            actor_committed = any(
                isinstance(row, Mapping) and row.get("outcome") == "committed"
                for row in (call_outcome.world_actions or ())
            )
            transcript_text = " ".join(
                str(m.get("content") or "")
                for m in (call_outcome.messages or ())
                if isinstance(m, dict)
            )
            world_state: Mapping[str, Any] | None = None
            if surface_task_needs_world_state(surface_task_obj) and hasattr(
                world, "state"
            ):
                try:
                    world_state = await asyncio.to_thread(world.state)
                except Exception:  # noqa: BLE001
                    world_state = None
            is_live_web = bool(getattr(surface_browser, "is_remote", False))
            provider_disconnect = (
                is_live_web
                and hasattr(surface_browser, "is_alive")
                and not surface_browser.is_alive()
            )
            presented = getattr(scenario, "presented", None)
            presented_fields = getattr(scenario, "presented_fields", None)
            scenario_task = ""
            for candidate in (
                presented.get("situation") if isinstance(presented, Mapping) else None,
                presented_fields.get("instruction")
                if isinstance(presented_fields, Mapping)
                else None,
                getattr(scenario, "instruction", None),
                getattr(scenario, "situation", None),
                getattr(scenario, "goal", None),
                getattr(scenario, "task", None),
            ):
                if isinstance(candidate, str) and candidate.strip():
                    scenario_task = candidate.strip()
                    break
            surface_artifacts = None
            reference_document: Mapping[str, Any] | None = None
            ephemeral_artifacts_dir: Path | None = None
            doc_spec = getattr(surface_task_obj, "document", None)
            try:
                if isinstance(doc_spec, Mapping):
                    from .surface_artifacts import capture_document

                    if visual_recorder is not None and getattr(visual_recorder, "output_dir", None):
                        artifacts_dir = visual_recorder.output_dir
                    else:
                        ephemeral_artifacts_dir = Path(
                            tempfile.mkdtemp(prefix="alk-hosted-cua-artifacts-")
                        )
                        artifacts_dir = ephemeral_artifacts_dir
                    surface_artifacts = await asyncio.to_thread(
                        capture_document,
                        doc_spec,
                        world=world,
                        browser=surface_browser,
                        desktop=surface_desktop,
                        output=artifacts_dir,
                    )
                    if visual_recorder is not None and surface_artifacts is not None:
                        if isinstance(surface_artifacts.document, Mapping) and hasattr(
                            visual_recorder, "set_document_layers"
                        ):
                            raw_elements = surface_artifacts.document.get("elements")
                            visual_recorder.set_document_layers(
                                raw_elements
                                if isinstance(raw_elements, Sequence)
                                and not isinstance(raw_elements, (str, bytes))
                                else []
                            )
                        for art_file in surface_artifacts.files:
                            if art_file.role == "render" and hasattr(
                                visual_recorder, "record_final_render"
                            ):
                                render_path = surface_artifacts.root / art_file.path
                                if render_path.is_file():
                                    visual_recorder.record_final_render(render_path.read_bytes())
                    reference_document = _extract_hosted_reference_document(scenario)

                surface_grade = await asyncio.to_thread(
                    grade_surface,
                    surface_task_obj,
                    browser=surface_browser,
                    desktop=surface_desktop,
                    world=check_handle,
                    world_diff=call_outcome.world_diff,
                    world_state=world_state,
                    claimed_done=claimed_done,
                    state_passed=state_passed,
                    timeline_steps=visual_recorder.entries()
                    if visual_recorder is not None
                    else [],
                    transcript=transcript_text,
                    pre_browser_snap=pre_dom_snap,
                    final_reply=last_reply,
                    actor_committed=actor_committed,
                    live_web=is_live_web,
                    visual_dir=(
                        visual_recorder.output_dir if visual_recorder is not None else None
                    ),
                    provider_disconnect=provider_disconnect,
                    task_text=scenario_task or "",
                    scenario_key=scenario.scenario_key,
                    surface_artifacts=surface_artifacts,
                    reference_document=reference_document,
                )
            finally:
                if ephemeral_artifacts_dir is not None:
                    import shutil

                    shutil.rmtree(ephemeral_artifacts_dir, ignore_errors=True)
            cua_guards = surface_grade.guards
            surface_evaluations.extend(surface_grade.evaluations)
            sub_goal_results.extend(surface_grade.sub_goals)
            if visual_recorder is not None:
                try:
                    t7_evidence = await asyncio.to_thread(
                        _build_cua_t7_evidence,
                        world=world,
                        check_handle=check_handle,
                        calls=calls,
                        surface_browser=surface_browser,
                        surface_desktop=surface_desktop,
                        world_diff=call_outcome.world_diff,
                        world_state=world_state,
                    )
                    (visual_recorder.output_dir / "cua_guards.json").write_text(
                        json.dumps(
                            {
                                **cua_guards,
                                "invariants": surface_grade.invariants,
                                "verifiers": list(
                                    surface_grade.report.get("verifiers") or ()
                                ),
                                "scenario_key": scenario.scenario_key,
                                **t7_evidence,
                            },
                            indent=2,
                            sort_keys=True,
                        ),
                        encoding="utf-8",
                    )
                except OSError as exc:
                    logger.warning("failed writing cua_guards.json: %s", exc)
            if surface_grade.guard_reason:
                logger.info(
                    "cua guards failed scenario %s: %s",
                    scenario.scenario_key,
                    surface_grade.guard_reason,
                )
                note = "; ".join(
                    one for one in (note, surface_grade.guard_reason) if one
                )

        # Controller-only post-call OracleVerdict for materialized / private-ground-truth scenarios:
        # applies optional `answer_mapping` strictly to assistant output, runs
        # `grade_materialized_response`, and merges per-check sub-goals alongside any world checks.
        materialized_corpus_episode: dict[str, Any] | None = None
        if self._bundle_dir is not None:
            from .materialized_runner import (
                _load_private_ground_truth,
                _load_scenario_doc,
                _message_text,
                apply_answer_mapping,
                build_materialized_corpus_episode,
                build_materialized_verdict_parts,
                grade_materialized_response,
                has_private_ground_truth,
                load_bundle_answer_mapping,
                render_procedural_post_run_board,
            )

            oracle_source_key = (
                getattr(scenario, "source_scenario_key", None) or scenario.scenario_key
            )
            if has_private_ground_truth(self._bundle_dir, oracle_source_key):
                assistant_texts = [
                    _message_text(m)
                    for m in (call_outcome.messages or ())
                    if isinstance(m, Mapping)
                    and str(m.get("role") or "").lower() in ("assistant", "agent")
                    and _message_text(m)
                ]
                final_assistant_answer = assistant_texts[-1] if assistant_texts else ""
                try:
                    scenario_doc = await asyncio.to_thread(
                        _load_scenario_doc, self._bundle_dir, oracle_source_key
                    )
                    ground_truth = await asyncio.to_thread(
                        _load_private_ground_truth, self._bundle_dir, oracle_source_key
                    )
                    answer_mapping = await asyncio.to_thread(
                        load_bundle_answer_mapping, self._bundle_dir, scenario_doc
                    )
                    mapped_answer = apply_answer_mapping(
                        final_assistant_answer, answer_mapping
                    )
                    oracle_grade = await asyncio.to_thread(
                        grade_materialized_response,
                        scenario_doc,
                        ground_truth,
                        answer=mapped_answer,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "oracle verdict failed for %s (%s)",
                        oracle_source_key,
                        type(exc).__name__,
                    )
                    return self._fault(
                        scenario,
                        world_index,
                        attempt,
                        _failure(
                            "verifier_failed",
                            f"{oracle_source_key}: verifier_exception ({type(exc).__name__})",
                        ),
                        sub_goals=tuple(sub_goal_results),
                        call=self._call_summary(call_outcome),
                        retry=False,
                        reason=note,
                    )
                if not oracle_grade.graded:
                    return self._fault(
                        scenario,
                        world_index,
                        attempt,
                        _failure(
                            oracle_grade.failure_code or "verifier_failed",
                            oracle_grade.failure_detail or oracle_grade.reason,
                        ),
                        sub_goals=tuple(sub_goal_results),
                        call=self._call_summary(call_outcome),
                        retry=False,
                        reason=note,
                    )
                oracle_sub_goals, oracle_evaluations = build_materialized_verdict_parts(
                    oracle_grade,
                    declared_goals=oracle_declared_goals,
                    has_calls=bool(calls),
                )
                existing_goal_names = {g.name for g in sub_goal_results}
                for og in oracle_sub_goals:
                    if og.name not in existing_goal_names:
                        sub_goal_results.append(og)
                        existing_goal_names.add(og.name)
                hybrid_gt_goals = _evaluate_hybrid_gt_predicates(
                    ground_truth,
                    check_handle,
                    calls,
                    existing_names=existing_goal_names,
                )
                for hg in hybrid_gt_goals:
                    sub_goal_results.append(hg)
                    existing_goal_names.add(hg.name)
                surface_evaluations.extend(oracle_evaluations)
                played_media_artifact_id: str | None = None
                outbound = getattr(self, "_outbound", None)
                upload_fn = getattr(outbound, "upload_artifact", None)
                pool = getattr(self, "_pool", None)
                fenced = getattr(pool, "fenced", None) if pool is not None else None
                if upload_fn is not None and fenced is None:
                    try:
                        played_png = await asyncio.wait_for(
                            asyncio.to_thread(
                                render_procedural_post_run_board,
                                scenario_doc,
                                ground_truth,
                                answer=mapped_answer,
                                procedural_state=getattr(
                                    call_outcome, "procedural_state", None
                                ),
                                calls=calls,
                                grade=oracle_grade,
                            ),
                            timeout=5.0,
                        )
                        if played_png:
                            from .outbound import ArtifactKind  # noqa: PLC0415

                            uploaded_id = await upload_fn(
                                played_png,
                                kind=ArtifactKind.SCREENSHOT,
                                scenario_key=scenario.scenario_key,
                            )
                            if isinstance(uploaded_id, str) and uploaded_id.strip():
                                played_media_artifact_id = uploaded_id.strip()
                    except Exception as exc:  # noqa: BLE001 - advisory replay visual never breaks grading
                        logger.debug(
                            "scheduler post-run procedural board render/upload skipped for %s: %s",
                            oracle_source_key,
                            type(exc).__name__,
                        )
                materialized_corpus_episode = build_materialized_corpus_episode(
                    scenario_doc,
                    oracle_grade,
                    played_media_artifact_id=played_media_artifact_id,
                    prediction=mapped_answer,
                )
                if oracle_grade.reason:
                    note = "; ".join(
                        one for one in (note, oracle_grade.reason) if one
                    )

        # One decision, shared with the external trainer driver, so a reward cannot come to mean
        # something other than this verdict (T32). The rules live in `terminal_verdict.decide`;
        # assembling the receipt and choosing retries stay here, because they are not the decision.
        decision = decide_terminal(
            sub_goal_results,
            unmeasured=call_outcome.unmeasured,
            world_failures=call_outcome.world_failures,
            duplicates=call_outcome.duplicates,
            off_script=off_script or None,
            failed_checks=failed_checks,
            caused_by_contradiction=caused,
            lacking_evidence=frozenset(
                goal.name
                for goal in active_goals
                if _missing_evidence(goal, call_outcome)
            )
            | lacking_evidence,
        )
        if not decision.graded:
            ungraded_message = decision.operator_detail or decision.failure_detail or ""
            ungraded_details: dict[str, Any] | None = None
            if call_outcome.blocked_egress_notes:
                ungraded_message = append_egress_blocked_note(
                    ungraded_message,
                    call_outcome.blocked_egress_notes,
                    stage=HarnessStage.RUNNING,
                    max_length=_MESSAGE_LIMIT,
                )
                ungraded_details = {
                    "blocked_egress_notes": list(call_outcome.blocked_egress_notes)
                }
            return self._fault(
                scenario,
                world_index,
                attempt,
                _failure(
                    decision.failure_code or "judge_undecided",
                    ungraded_message,
                    details=ungraded_details,
                ),
                sub_goals=tuple(sub_goal_results),
                call=self._call_summary(call_outcome),
                retry=False,
                reason=note,
            )
        status = decision.status.value
        if call_outcome.duplicates:
            # `decide_terminal` already failed the trial for this; the note is what a reader needs.
            # A graded receipt carries no `failure` (that is an errored run's), so why is its reason,
            # beside any note on the trial.
            note = "; ".join(
                one for one in (note, duplicate_reason(call_outcome.duplicates)) if one
            )
        receipt_benchmark_artifacts = (
            dict(call_outcome.benchmark_artifacts)
            if isinstance(call_outcome.benchmark_artifacts, Mapping)
            else None
        )
        if materialized_corpus_episode is not None:
            if receipt_benchmark_artifacts is None:
                receipt_benchmark_artifacts = {}
            receipt_benchmark_artifacts["corpus_episode"] = materialized_corpus_episode
        return ResultReceipt(
            scenario_key=scenario.scenario_key,
            scenario_id=scenario.scenario_id,
            scenario_attempt=attempt,
            world_index=world_index,
            status=status,
            sub_goals=tuple(sub_goal_results),
            evaluations=tuple(surface_evaluations),
            call=self._call_summary(call_outcome),
            failure=None,
            reason=note,
            benchmark_artifacts=receipt_benchmark_artifacts,
            benchmark_verdict=call_outcome.benchmark_verdict,
            cua_guards=cua_guards,
        )

    def _with_policy_calls(
        self,
        outcome: ResultReceipt | _Retry,
        episode: str | None,
        before: int,
        *,
        attempted_before: int = 0,
        attempt_id: str | None = None,
        calls_after: Any = _UNSET,
        attempted_after: Any = _UNSET,
    ) -> ResultReceipt | _Retry:
        """The receipt with this attempt's model calls through the trainer's relay, on a path-B run."""
        if (
            not isinstance(outcome, ResultReceipt)
            or outcome.call is None
            or not episode
        ):
            return outcome
        calls = (
            self._pool.policy_calls(episode) if calls_after is _UNSET else calls_after
        )
        if calls is None:
            return outcome
        attempt_calls = calls - before
        attempted_fn = getattr(self._pool, "policy_attempted_calls", None)
        attempted_total = (
            (attempted_fn(episode) if attempted_fn is not None else None)
            if attempted_after is _UNSET
            else attempted_after
        )
        attempt_attempted = (
            (attempted_total - attempted_before)
            if attempted_total is not None
            else attempt_calls
        )
        resolved_attempt_id = attempt_id or (
            f"{self._rl_attempt}.{outcome.scenario_attempt}"
            if self._rl_attempt is not None
            else None
        )
        updated_call = replace(
            outcome.call,
            policy_calls=attempt_calls,
            policy_attempted_calls=attempt_attempted,
            attempt_id=resolved_attempt_id,
        )
        if outcome.failure is None:
            if attempt_calls == 0 and attempt_attempted > 0:
                return replace(
                    outcome,
                    status="errored",
                    evaluations=(),
                    call=updated_call,
                    failure=_failure(
                        "trainer_policy_unreachable",
                        "Agent called the policy relay, but the trainer's policy endpoint returned no 2xx responses.",
                    ),
                )
            if attempt_attempted == 0 and outcome.call.turns > 0:
                return replace(
                    outcome,
                    status="errored",
                    evaluations=(),
                    call=updated_call,
                    failure=_failure(
                        "policy_bypassed",
                        "Agent replied in policy mode with 0 calls to the policy relay; "
                        "configure the agent's OpenAI-compatible client to use OPENAI_BASE_URL and OPENAI_API_KEY.",
                    ),
                )
        return replace(outcome, call=updated_call)

    async def _passed_dates(
        self, scenario: Scenario, world: ReadOnlyWorld, world_index: int
    ) -> list[str]:
        """What the scenario's reference fixes that the run's date has passed, on a world that records its own clock
        and was not composed from sealed releases (`pinned_clock`). Best effort: anything that goes wrong reading the
        clock reads as no clock, so this never faults a trial. A read that overran its budget left its thread running
        on the world, so the world is marked to be discarded once the trial ends (M13), never reused."""
        if self._pinned_clock:
            return []
        try:
            solution = getattr(scenario, "solution", None) or ()
            run_date = self._today()
            if not may_have_passed(solution, run_date=run_date):
                # No fixed date is behind the run's date: nothing to check, so the world is not read.
                return []
            state = await self._clock_state(world, world_index)
            world_now = clock_date(state.get("clock"))
            return passed_dates(solution, run_date=run_date, world_now=world_now)
        except Exception as exc:  # noqa: BLE001 - a world with no readable clock is checked for nothing
            logger.info(
                "scenario %s: world clock not read (%s); its dates are not checked",
                scenario.scenario_key,
                type(exc).__name__,
            )
            return []

    async def _clock_state(self, world: ReadOnlyWorld, world_index: int) -> Any:
        """The world's clock table, read within `CLOCK_READ_TIMEOUT_SECONDS`; raises when it cannot be read."""
        started, finished = threading.Event(), threading.Event()

        def read_clock() -> Any:
            started.set()
            try:
                return world.state("clock")
            finally:
                finished.set()

        loop = asyncio.get_running_loop()
        try:
            return await asyncio.wait_for(
                loop.run_in_executor(self._executor, read_clock),
                timeout=CLOCK_READ_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            # Only a read still running left a thread on the world: one never started was cancelled in the
            # queue, and a timeout the read raised itself ended with it.
            if started.is_set() and not finished.is_set():
                self._abandoned_reads.add(world_index)
            raise

    async def _at_run_date(
        self,
        scenario: Scenario,
        world: World,
        read_only: ReadOnlyWorld,
        world_index: int,
    ) -> tuple[Scenario, list[str]]:
        """The scenario to run, and what still holds it.

        Under a runner that can tell its caller (`shift_dates`), an authored world whose
        reference fixes a date the run has passed is moved by whole weeks to the run's date
        (`scenario_clock`), noted for this trial alone (its execution key). Nothing moves
        while no fixed date has passed. A move that cannot be made whole holds the trial as
        before; one that failed after writing also discards the world. A `{date:...}` token
        the run cannot render holds the trial."""
        hook = getattr(self._call_runner, "shift_dates", None)
        tokens = has_tokens(scenario)
        if hook is None or (self._pinned_clock and not tokens):
            passed = await self._passed_dates(scenario, read_only, world_index)
            return scenario, passed or ([TOKENS_HELD] if tokens else [])
        keys = (scenario.scenario_key,)
        hook(keys, None, 0)
        if self._run_day is None:
            self._run_day = self._today()
        solution = getattr(scenario, "solution", None) or ()
        if not tokens and not may_have_passed(solution, run_date=self._run_day):
            # No fixed date is behind the run's date: the world is not even read.
            return scenario, []
        try:
            anchor = anchor_of(await self._clock_state(read_only, world_index))
        except Exception as exc:  # noqa: BLE001 - an unreadable clock checks nothing
            failed, anchor = type(exc).__name__, None
            logger.info("%s: world clock not read (%s)", scenario.scenario_key, failed)
        if anchor is None:
            return scenario, [TOKENS_HELD] if tokens else []
        rendered = dated_scenario(scenario, 0, anchor) if tokens else scenario
        passed = passed_dates(
            getattr(rendered, "solution", None) or (),
            run_date=self._run_day,
            world_now=None if self._pinned_clock else anchor,
        )
        if tokens and has_tokens(scenario, sealed_only=True):
            # Sealed code cannot be rendered: it would use the token as written.
            return rendered, [*passed, TOKENS_HELD]
        if not passed:
            if tokens:
                hook(keys, anchor, 0)
            return rendered, []
        if checks_fix_dates(scenario):
            return rendered, [*passed, CHECKS_HELD]
        if sends_dates(
            scenario,
            sends_fixture=getattr(self._call_runner, "sends_fixture", True),
            projects_voice_fixture=getattr(
                self._call_runner, "projects_voice_fixture", False
            )
            is True,
            sends_starts_with=getattr(self._call_runner, "sends_starts_with", True),
            replays_pre_run=getattr(self._call_runner, "replays_pre_run", True),
        ):
            # It would tell the agent its old dates in a moved world: held as before.
            return rendered, passed
        days = run_offset(anchor, self._run_day, pinned=False)
        dated = dated_scenario(scenario, days, anchor)
        if dated is scenario:
            # Not a dataclass or model: its reference cannot move with the world.
            return rendered, passed
        loop = asyncio.get_running_loop()
        try:
            moved = await asyncio.wait_for(
                loop.run_in_executor(self._executor, shift_world, world, days),
                timeout=SETUP_TIMEOUT_SECONDS,
            )
        except Exception as exc:  # noqa: BLE001 - writes may have landed: discard
            self._abandoned_reads.add(world_index)
            return scenario, [
                f"its dates could not be moved {days} days to the run date "
                f"({type(exc).__name__}); re-author the case with dates after the "
                "run date"
            ]
        if not moved:
            return rendered, passed
        hook(keys, anchor, days)
        return dated, passed_dates(
            getattr(dated, "solution", None) or (),
            run_date=self._run_day,
            world_now=anchor + timedelta(days=days),
        )

    @staticmethod
    def _call_summary(outcome: CallOutcome | None) -> CallSummary | None:
        if outcome is None:
            return None
        return CallSummary(
            started_at=outcome.started_at,
            ended_at=outcome.ended_at,
            duration_ms=outcome.duration_ms,
            turns=outcome.turns,
            transcript_artifact=outcome.transcript_artifact,
            recording_artifacts=outcome.recording_artifacts,
            stop_reason=outcome.stop_reason,
            target_metrics=outcome.target_metrics,
            skill_usage=outcome.skill_usage,
            duplicate_commits=len(outcome.duplicates),
            mode=outcome.mode,
        )

    def _fault(
        self,
        scenario: Scenario,
        world_index: int,
        attempt: int,
        failure: ReceiptFailure,
        *,
        sub_goals: tuple[SubGoalResult, ...],
        call: CallSummary | None = None,
        retry: bool | None = None,
        reason: str | None = None,
    ) -> "ResultReceipt | _Retry":
        should_retry = (
            False
            if failure.cause is FailureCause.SERVICE_SCHEMA_CHANGE_REFUSED
            else (_is_retryable(failure.code) if retry is None else retry)
        )
        if should_retry:
            return _Retry(
                failure,
                sub_goals=sub_goals,
                call=call,
                mark_unhealthy=failure.code
                in {"world_unavailable", "site_reset_failed"},
                reason=reason,
            )
        return ResultReceipt(
            scenario_key=scenario.scenario_key,
            scenario_id=scenario.scenario_id,
            scenario_attempt=attempt,
            world_index=world_index,
            status="errored",
            sub_goals=sub_goals,
            evaluations=(),
            call=call,
            failure=failure,
            reason=reason,
        )


@dataclass(frozen=True)
class _Retry:
    failure: ReceiptFailure
    sub_goals: tuple[SubGoalResult, ...]
    call: CallSummary | None
    mark_unhealthy: bool
    # A note on the trial beside its fault (an actor that never reached the agent).
    reason: str | None = None


def _schedule_orphan_snapshot_cleanup(snapshot_task: asyncio.Future[Any]) -> None:
    """Attach a done-callback that drops a late-finishing snapshot if repeated cancellation
    interrupts waiting on ``snapshot_task``."""

    def _drop_late_orphan(done: asyncio.Future[Any]) -> None:
        if done.cancelled():
            return
        try:
            late = done.result()
        except BaseException:
            return
        cleanup = getattr(late, "cleanup", None)
        if callable(cleanup):

            def _run() -> None:
                try:
                    cleanup()
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "late orphan judge snapshot cleanup failed: %s",
                        type(exc).__name__,
                    )

            threading.Thread(
                target=_run,
                name="alk-judge-orphan-cleanup",
                daemon=True,
            ).start()

    snapshot_task.add_done_callback(_drop_late_orphan)


async def _run_shielded_cleanup(cleanup: Callable[[], None]) -> None:
    """Run a blocking snapshot cleanup callback to completion even if the scenario task is cancelled."""
    cleanup_task = asyncio.ensure_future(asyncio.to_thread(cleanup))
    try:
        await asyncio.shield(cleanup_task)
    except asyncio.CancelledError:
        with contextlib.suppress(BaseException):
            await asyncio.shield(cleanup_task)
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("judge snapshot cleanup failed: %s", type(exc).__name__)


@dataclass(frozen=True)
class _DeferredJudge:
    """Immutable post-call inputs for off-slot judging after the leased world is released."""

    scenario: Scenario
    world_index: int
    attempt: int
    call_outcome: CallOutcome
    calls: list[Call]
    judge_world: Any
    cleanup: Callable[[], None] | None
    sub_goal_results: list[SubGoalResult]
    judged_pending: list[tuple[int, Any]]
    checked: dict[int, _Verdict]
    lacking_evidence: frozenset[str] = frozenset()
    note: str | None = None
    release_judge_permit: Callable[[], None] | None = None
    world_goals: tuple[Any, ...] | None = None
    oracle_declared_goals: tuple[Any, ...] = ()


def maybe_dispatch_benchmark_world(
    release_path_or_manifest: Any,
    task_id: str,
    agent_driver: Callable[..., Any],
    *,
    suite_archive: str | Path | None = None,
    suite_path: str | Path | None = None,
    expected_suite_digest: str | None = None,
    max_turns: int | None = None,
    expose_http_tool_door: bool = False,
    nl_judge: Callable[..., Any] | None = None,
    scenario_id: str | None = None,
    scenario_attempt: int = 1,
    world_index: int = 0,
) -> dict[str, Any] | None:
    """Route executable benchmark world releases (``tau_bench_world`` / ``tau2_bench_world``) to the benchmark dispatcher."""
    from .benchmark_world_dispatch import (
        dispatch_benchmark_world_trial,
        is_benchmark_world_release,
    )

    if not is_benchmark_world_release(release_path_or_manifest):
        return None
    if isinstance(release_path_or_manifest, (str, Path)):
        env_path: str | Path = release_path_or_manifest
    elif isinstance(release_path_or_manifest, Mapping) and release_path_or_manifest.get(
        "release_path"
    ):
        env_path = Path(str(release_path_or_manifest["release_path"]))
    else:
        raise ValueError(
            "benchmark world dispatch requires a sealed release path or manifest containing 'release_path'"
        )
    return dispatch_benchmark_world_trial(
        env_path,
        task_id,
        agent_driver,
        suite_archive=suite_archive,
        suite_path=suite_path,
        expected_suite_digest=expected_suite_digest,
        max_turns=max_turns,
        expose_http_tool_door=expose_http_tool_door,
        nl_judge=nl_judge,
        scenario_id=scenario_id,
        scenario_attempt=scenario_attempt,
        world_index=world_index,
    )


__all__ = [
    "CHECK_TIMEOUT_SECONDS",
    "JUDGE_MAX_CONCURRENCY_ENV",
    "READY_TIMEOUT_SECONDS",
    "SETUP_TIMEOUT_SECONDS",
    "Call",
    "CallAborted",
    "CallOutcome",
    "CallRunner",
    "CallSummary",
    "Evaluation",
    "HostedScheduler",
    "NoWorldsAvailable",
    "OutboundPort",
    "ReadOnlyWorld",
    "ReceiptFailure",
    "ResultReceipt",
    "RunResult",
    "Scenario",
    "SubGoal",
    "SubGoalResult",
    "World",
    "WorldFactory",
    "WorldPool",
    "WorldProvisioner",
    "maybe_dispatch_benchmark_world",
]
