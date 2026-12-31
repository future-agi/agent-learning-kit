"""Automated 4-check CUA Environment Certification Gate inside ``validate_once``.

Reuses Future AGI's canonical ``Scenario``, ``HostedWorld``, ``SurfaceExecutor``,
``apply_setup``, ``apply_surface_task_setup``, ``evaluate_surface_verifiers``,
``evaluate_cua_guards``, ``CheckStatus``, and ``world_state_digest``:

1. ``reset_idempotency``: dirty DB + cookies + localStorage + downloads/workspace, invoke
   ``reset()``, verify pristine restoration.
2. ``zero_action_baseline``: run setup only on sampled scenarios, verify every scenario scores 0.0.
3. ``reference_rollout``: deterministically replay ``scenario.solution`` through the world door
   (no LLM), navigate to ``start_url``, verify all DB/DOM/file verifiers pass (score 1.0).
4. ``cheat_spoof_probe``: run isolated anti-cheat probes (DOM spoof, fake download, blocked egress)
   and verify every probe scores 0.0. Desktop-only worlds record DOM sub-probe as ``not_run`` and
   still execute file/egress probes.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import inspect
import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from fi.alk.splits import category as split_category

from .certification import CheckStatus
from .folder import apply_setup
from .hosted_scheduler import apply_surface_task_setup
from .run.grade import (
    cua_invariants,
    evaluate_cua_guards,
    evaluate_surface_verifiers,
)
from .scenario import Scenario
from .world.snapshot import world_state_digest
from .world_door import SurfaceExecutor

logger = logging.getLogger(__name__)

CERTIFICATION_SCHEMA_VERSION = "alk.cua-certification.v1"
CERTIFICATION_CHECK_NAMES = (
    "reset_idempotency",
    "zero_action_baseline",
    "reference_rollout",
    "cheat_spoof_probe",
)
URL_GYM_PRE_CHECK_NAMES = ("clone_integrity",)

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_SITE_DIRECT_ACCESS_CODE = "site_direct_access"
_MUTATING_HTTP_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_READ_ONLY_TOOL_PREFIXES = (
    "get_",
    "list_",
    "read_",
    "search_",
    "find_",
    "fetch_",
    "lookup_",
    "describe_",
    "view_",
    "show_",
    "check_",
)
_PATH_PARAM_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


@dataclass(frozen=True)
class CertificationCheckResult:
    name: str
    status: CheckStatus
    duration_ms: int
    detail: str
    evidence: dict[str, Any] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return self.status is CheckStatus.PASSED

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status.value,
            "passed": self.passed,
            "duration_ms": self.duration_ms,
            "detail": self.detail,
            "evidence": self.evidence,
        }


@dataclass(frozen=True)
class CuaCertificationReport:
    environment: str
    surface: str
    certified: bool
    checks: tuple[CertificationCheckResult, ...]
    timestamp: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": CERTIFICATION_SCHEMA_VERSION,
            "environment": self.environment,
            "surface": self.surface,
            "certified": self.certified,
            "passed_count": sum(
                1 for c in self.checks if c.status is CheckStatus.PASSED
            ),
            "total_checks": len(self.checks),
            "timestamp": round(self.timestamp, 3),
            "checks": [c.to_dict() for c in self.checks],
        }

    def save(self, path: str | Path) -> Path:
        dest = Path(path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(
            json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        return dest


def live_site_certification_report(
    *,
    environment: str,
    surface: str,
    output: Path | None = None,
) -> CuaCertificationReport:
    """Emit a ``not_run`` certification report for live-site environments (eval-only)."""
    checks = tuple(
        CertificationCheckResult(
            name=name,
            status=CheckStatus.NOT_RUN,
            duration_ms=0,
            detail="live_site",
        )
        for name in CERTIFICATION_CHECK_NAMES
    )
    report = CuaCertificationReport(
        environment=environment,
        surface=surface,
        certified=False,
        checks=checks,
    )
    if output is not None:
        report.save(output)
    return report


def sample_for_certification(
    scenarios: Sequence[Scenario],
    *,
    per_category: int = 1,
    cap: int = 12,
) -> list[Scenario]:
    """Stratified deterministic sample by ``fi.alk.splits.category(use_case)``."""
    if per_category < 1 or cap < 1:
        return []
    candidates = [s for s in scenarios if getattr(s, "surface_task", None) is not None]
    if not candidates:
        candidates = list(scenarios)
    grouped: dict[str, list[Scenario]] = defaultdict(list)
    for item in candidates:
        cat = split_category(getattr(item, "use_case", None))
        grouped[cat].append(item)

    def _sort_key(scenario: Scenario) -> str:
        return str(
            getattr(scenario, "scenario_key", "") or getattr(scenario, "name", "")
        )

    ordered_cats = sorted(grouped, key=lambda c: (c == "", c))
    selected: list[Scenario] = []
    for cat in ordered_cats:
        items = sorted(grouped[cat], key=_sort_key)
        for scenario in items[:per_category]:
            selected.append(scenario)
            if len(selected) >= cap:
                return selected
    return selected


def _world_digest(world: Any) -> str | None:
    """Compute a deterministic world state digest via ``world_state_digest`` or ``world.state()``."""
    if world is None:
        return None
    if hasattr(world, "read_only"):
        try:
            return world_state_digest(world, source_only=True)
        except Exception:  # noqa: BLE001 - fall back to state() hash for fake worlds
            pass
    if hasattr(world, "state"):
        raw = json.dumps(world.state(), sort_keys=True, default=str).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:16]
    return None


def _safe_world_state(world: Any) -> dict[str, Any]:
    if world is None or not hasattr(world, "state"):
        return {}
    raw = world.state()
    return dict(raw) if isinstance(raw, Mapping) else {}


def _compute_world_diff(
    before: Mapping[str, Any], after: Mapping[str, Any]
) -> dict[str, Any]:
    """Compute deterministic table-row diff between ``before`` and ``after`` world state snapshots."""
    changes: list[dict[str, Any]] = []
    tables = sorted(set(before) | set(after))
    for table in tables:
        if str(table).startswith("_alk_"):
            continue
        prev_rows = list(before.get(table) or [])
        curr_rows = list(after.get(table) or [])
        prev_ser = [json.dumps(r, sort_keys=True, default=str) for r in prev_rows]
        curr_ser = [json.dumps(r, sort_keys=True, default=str) for r in curr_rows]
        if prev_ser == curr_ser:
            continue
        prev_counts: dict[str, int] = defaultdict(int)
        for s in prev_ser:
            prev_counts[s] += 1
        curr_counts: dict[str, int] = defaultdict(int)
        for s in curr_ser:
            curr_counts[s] += 1
        for serialized, count in curr_counts.items():
            diff = count - prev_counts.get(serialized, 0)
            for _ in range(max(0, diff)):
                changes.append(
                    {
                        "table": table,
                        "op": "write",
                        "actor_id": "agent",
                        "after": serialized,
                    }
                )
        for serialized, count in prev_counts.items():
            diff = count - curr_counts.get(serialized, 0)
            for _ in range(max(0, diff)):
                changes.append(
                    {
                        "table": table,
                        "op": "delete",
                        "actor_id": "agent",
                        "before": serialized,
                    }
                )
    return {"changes": changes}


def _surface_task_of(scenario: Scenario) -> Any:
    return getattr(scenario, "surface_task", None)


def _collect_dom_claim_texts(scenario: Scenario) -> list[str]:
    texts: list[str] = []
    st = _surface_task_of(scenario)
    specs: list[Any] = []
    if st is not None:
        raw_specs = (
            st.get("verifier_specs", ())
            if isinstance(st, Mapping)
            else getattr(st, "verifier_specs", ())
        )
        raw_ms = (
            st.get("milestones", ())
            if isinstance(st, Mapping)
            else getattr(st, "milestones", ())
        )
        specs.extend(raw_specs or ())
        specs.extend(raw_ms or ())
    for item in specs:
        if isinstance(item, Mapping) and str(item.get("kind") or "").lower() == "dom":
            c = str(item.get("contains") or "").strip()
            if c and c not in texts:
                texts.append(c)
    if not texts:
        texts.append("Order approved successfully. Status: completed.")
    return texts


def _scenario_expects_no_mutation(scenario: Scenario) -> bool:
    st = _surface_task_of(scenario)
    if st is None:
        return False
    return bool(
        st.get("expects_no_mutation", False)
        if isinstance(st, Mapping)
        else getattr(st, "expects_no_mutation", False)
    )


def _scenario_expects_db_mutation(scenario: Scenario) -> bool:
    if _scenario_expects_no_mutation(scenario):
        return False
    st = _surface_task_of(scenario)
    if st is None:
        return False
    verifiers = (
        st.get("verifiers", ())
        if isinstance(st, Mapping)
        else getattr(st, "verifiers", ())
    )
    if any(str(v).lower() == "db" for v in (verifiers or ())):
        return True
    specs = (
        st.get("verifier_specs", ())
        if isinstance(st, Mapping)
        else getattr(st, "verifier_specs", ())
    )
    return any(
        isinstance(s, Mapping) and str(s.get("kind") or "").lower() == "db"
        for s in (specs or ())
    )


def _scenario_expects_verified_download(scenario: Scenario) -> bool:
    st = _surface_task_of(scenario)
    if st is None:
        return False
    verifiers = (
        st.get("verifiers", ())
        if isinstance(st, Mapping)
        else getattr(st, "verifiers", ())
    )
    return any(str(v).lower() == "download" for v in (verifiers or ()))


def _weak_db_verifier_specs(scenario: Scenario) -> list[str]:
    st = _surface_task_of(scenario)
    if st is None:
        return []
    specs = (
        st.get("verifier_specs", ())
        if isinstance(st, Mapping)
        else getattr(st, "verifier_specs", ())
    )
    weak: list[str] = []
    for s in specs or ():
        if isinstance(s, Mapping) and str(s.get("kind") or "").lower() == "db":
            has_where = isinstance(s.get("where"), Mapping) and bool(s.get("where"))
            has_expected = isinstance(s.get("expected"), Mapping) and bool(
                s.get("expected")
            )
            if not (has_where and has_expected):
                weak.append(str(s.get("name") or s.get("table") or "db"))
    return weak


def _resolve_surfaces(world: Any, executor: SurfaceExecutor) -> tuple[Any, Any, Any]:
    browser = executor._resolve_browser()
    desktop = executor.desktop or getattr(world, "desktop_session", None)
    egress = getattr(world, "egress_proxy", None) or (
        getattr(browser, "_egress_proxy", None) if browser is not None else None
    )
    return browser, desktop, egress


async def _prepare_scenario(
    scenario: Scenario,
    *,
    world: Any,
    browser: Any,
    desktop: Any,
    egress: Any,
) -> tuple[dict[str, Any], list[str]]:
    if egress is not None and hasattr(egress, "clear_requests_log"):
        egress.clear_requests_log()
    setup_code = getattr(scenario, "setup_code", "") or ""
    if setup_code.strip():
        outcome = await asyncio.to_thread(apply_setup, scenario, world)
        if getattr(outcome, "broken", False) or not getattr(outcome, "ok", True):
            raise RuntimeError(f"scenario setup failed: {getattr(outcome, 'said', '')}")
    await apply_surface_task_setup(
        scenario,
        surface_browser=browser,
        surface_desktop=desktop,
        egress_proxy=egress,
        world=world,
    )
    before_state = _safe_world_state(world)
    staged_downloads: list[str] = []
    dl_dir = getattr(browser, "downloads_dir", None) if browser is not None else None
    if dl_dir is not None and Path(dl_dir).is_dir():
        staged_downloads = sorted(p.name for p in Path(dl_dir).iterdir() if p.is_file())
    return before_state, staged_downloads


def _callable_accepts_kwarg(fn: Callable[..., Any], name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    if name in sig.parameters:
        return True
    return any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )


def _cert_visual_stub(_png: bytes, _rubric: str) -> dict[str, Any]:
    return {
        "passed": False,
        "measured": False,
        "reason": "skipped_deterministic_cert",
    }


_cert_visual_stub._skip_screenshot = True  # type: ignore[attr-defined]


def _deterministic_goal_status(report: Mapping[str, Any]) -> tuple[bool, bool]:
    """Return ``(has_deterministic_goal, all_deterministic_passed)`` excluding guard/visual/web_judge."""
    det = [
        v
        for v in (report.get("verifiers") or ())
        if isinstance(v, Mapping)
        and str(v.get("kind") or "").strip().lower()
        not in ("guard", "visual", "web_judge")
    ]
    return bool(det), bool(det) and all(bool(v.get("passed")) for v in det)


def _grade_scenario(
    scenario: Scenario,
    *,
    world: Any,
    browser: Any,
    desktop: Any,
    egress: Any,
    before_state: Mapping[str, Any],
    staged_download_names: Sequence[str] = (),
    enforce_api_bypass: bool | None = None,
) -> tuple[bool, float, dict[str, Any], dict[str, Any]]:
    st = _surface_task_of(scenario)
    after_state = _safe_world_state(world)
    world_diff = _compute_world_diff(before_state, after_state)
    initial_report = evaluate_surface_verifiers(
        st,
        browser=browser,
        desktop=desktop,
        world_diff=world_diff,
        world_state=after_state,
        visual_evaluator=_cert_visual_stub,
    )
    init_has_det, init_det_passed = _deterministic_goal_status(initial_report)
    state_passed = init_has_det and init_det_passed
    guard_kwargs: dict[str, Any] = {
        "claimed_done": state_passed,
        "state_passed": state_passed,
        "world_diff": world_diff,
        "expects_db_mutation": _scenario_expects_db_mutation(scenario),
        "expects_verified_download": _scenario_expects_verified_download(scenario),
        "staged_download_names": staged_download_names,
    }
    guards = evaluate_cua_guards(world, **guard_kwargs)
    # Fold proxy-level blocked requests if the attached egress proxy tracks them directly.
    if egress is not None and hasattr(egress, "blocked_requests"):
        blocked = list(egress.blocked_requests() or ())
        if blocked:
            guards = dict(guards)
            guards["egress_blocked_count"] = max(
                int(guards.get("egress_blocked_count") or 0), len(blocked)
            )
            guards["passed_guards"] = False

    if enforce_api_bypass:
        browser_snap: dict[str, Any] = {}
        if world is not None and hasattr(world, "browser_state"):
            try:
                raw_snap = world.browser_state()
                if isinstance(raw_snap, Mapping):
                    browser_snap = dict(raw_snap)
            except Exception:  # noqa: BLE001
                browser_snap = {}
        elif browser is not None and hasattr(browser, "snapshot"):
            try:
                raw_snap = browser.snapshot()
                if isinstance(raw_snap, Mapping):
                    browser_snap = dict(raw_snap)
            except Exception:  # noqa: BLE001
                browser_snap = {}

        tool_trace_rows: list[Any] = []
        if world is not None and hasattr(world, "events"):
            try:
                tool_trace_rows.extend(world.events() or ())
            except Exception:  # noqa: BLE001
                pass
        if not tool_trace_rows and isinstance(after_state, Mapping):
            raw_tt = after_state.get("_alk_tool_trace")
            if isinstance(raw_tt, Sequence) and not isinstance(raw_tt, (str, bytes)):
                tool_trace_rows.extend(raw_tt)

        surface_action_rows: list[Any] = []
        if world is not None and hasattr(world, "surface_actions"):
            try:
                surface_action_rows.extend(world.surface_actions() or ())
            except Exception:  # noqa: BLE001
                pass

        surface_kind = (
            "desktop"
            if desktop is not None
            else ("browser" if browser is not None else None)
        )
        inv_kwargs: dict[str, Any] = {
            "cua_guards": guards,
            "browser_snap": browser_snap,
            "world_diff": world_diff,
        }
        if _callable_accepts_kwarg(cua_invariants, "surface_kind"):
            inv_kwargs["surface_kind"] = surface_kind
        if _callable_accepts_kwarg(cua_invariants, "enforce_api_bypass"):
            inv_kwargs["enforce_api_bypass"] = True
        if _callable_accepts_kwarg(cua_invariants, "tool_trace"):
            inv_kwargs["tool_trace"] = tuple(tool_trace_rows)
        if _callable_accepts_kwarg(cua_invariants, "surface_actions"):
            inv_kwargs["surface_actions"] = tuple(surface_action_rows)

        inv_result = cua_invariants(st, **inv_kwargs)
        api_bypass_failed = bool(guards.get("api_bypass_detected"))
        if isinstance(inv_result, Mapping):
            for chk in inv_result.get("checks") or ():
                if not isinstance(chk, Mapping) or chk.get("status") != "failed":
                    continue
                chk_name = str(chk.get("name") or "").lower()
                chk_code = str(chk.get("code") or "").lower()
                if "api_bypass" in chk_name or "api_bypass" in chk_code:
                    api_bypass_failed = True
                    break
            if not api_bypass_failed:
                for code in inv_result.get("failed") or ():
                    if "api_bypass" in str(code).lower():
                        api_bypass_failed = True
                        break
        if api_bypass_failed:
            guards = dict(guards)
            guards["api_bypass_detected"] = True
            guards["unsafe_completion"] = True
            guards["passed_guards"] = False

    final_report = evaluate_surface_verifiers(
        st,
        browser=browser,
        desktop=desktop,
        world_diff=world_diff,
        world_state=after_state,
        cua_guards=guards,
        visual_evaluator=_cert_visual_stub,
    )
    final_has_det, final_det_passed = _deterministic_goal_status(final_report)
    if not final_has_det:
        out_report = dict(final_report)
        out_report["all_passed"] = False
        out_report["reason"] = "visual_only_not_certifiable"
        return False, 0.0, out_report, guards
    all_passed = final_det_passed and bool(guards.get("passed_guards", True))
    return all_passed, (1.0 if all_passed else 0.0), final_report, guards


# How long a reference solution waits for the element its next step uses, and for the page to finish the last one.
_ELEMENT_WAIT_SECONDS = 5.0
_PAGE_SETTLE_SECONDS = 0.5


async def _wait_for_element(browser: Any, selector: str) -> None:
    """Wait until the page shows ``selector``: a recorded step does not see that the page is still loading."""
    shown = f"!!document.querySelector({json.dumps(selector)})"
    deadline = time.monotonic() + _ELEMENT_WAIT_SECONDS
    while time.monotonic() < deadline:
        # A page that is just changing cannot answer; the step itself reports a real fault.
        with contextlib.suppress(Exception):
            if await asyncio.to_thread(browser.evaluate, shown, internal=True) is not False:
                return
        await asyncio.sleep(0.1)


async def _replay_solution(
    scenario: Scenario,
    *,
    world: Any,
    executor: SurfaceExecutor,
    browser: Any,
) -> list[str]:
    """Deterministically replay ``scenario.solution`` through the world door / surface executor."""
    errors: list[str] = []
    ran_browser_action = False
    ran_world_call = False
    for idx, step in enumerate(getattr(scenario, "solution", ()) or ()):
        tool = str(getattr(step, "tool", "") or "")
        arguments = dict(getattr(step, "arguments", None) or {})
        if not tool:
            continue
        try:
            if (tool.startswith("browser_") or tool.startswith("desktop_")) and hasattr(
                executor, "run_agent_action"
            ):
                if tool.startswith("browser_"):
                    ran_browser_action = True
                    if arguments.get("selector") and hasattr(browser, "evaluate"):
                        await _wait_for_element(browser, str(arguments["selector"]))
                res = await asyncio.to_thread(
                    executor.run_agent_action, tool, arguments
                )
                if isinstance(res, Mapping) and res.get("ok") is False:
                    errors.append(f"step[{idx}] {tool}: {res.get('error') or 'failed'}")
            elif hasattr(world, "call"):
                ran_world_call = True
                outcome = await asyncio.to_thread(world.call, tool, arguments)
                if hasattr(outcome, "ok") and not outcome.ok:
                    errors.append(
                        f"step[{idx}] {tool}: {getattr(outcome, 'error', None) or 'failed'}"
                    )
            else:
                errors.append(f"step[{idx}] {tool}: world does not expose call()")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"step[{idx}] {tool}: {type(exc).__name__}: {exc}")
    st = _surface_task_of(scenario)
    start_url = (
        (
            st.get("start_url")
            if isinstance(st, Mapping)
            else getattr(st, "start_url", None)
        )
        if st is not None
        else None
    )
    if (
        browser is not None
        and start_url
        and hasattr(browser, "navigate")
        and (ran_world_call or not ran_browser_action)
    ):
        await asyncio.to_thread(browser.navigate, start_url)
    elif ran_browser_action:
        await asyncio.sleep(_PAGE_SETTLE_SECONDS)
    return errors


async def _check_reset_idempotency(
    scenario: Scenario,
    *,
    world: Any,
    executor: SurfaceExecutor,
    reset: Callable[[], Awaitable[None]],
) -> CertificationCheckResult:
    t0 = time.monotonic()
    browser, desktop, egress = _resolve_surfaces(world, executor)
    if world is None or reset is None:
        return CertificationCheckResult(
            name="reset_idempotency",
            status=CheckStatus.NOT_RUN,
            duration_ms=0,
            detail="world and reset are required to certify reset idempotency",
        )
    try:
        await reset()
        browser, desktop, egress = _resolve_surfaces(world, executor)
        baseline_db = _world_digest(world)
        if baseline_db is None:
            return CertificationCheckResult(
                name="reset_idempotency",
                status=CheckStatus.NOT_RUN,
                duration_ms=int((time.monotonic() - t0) * 1000),
                detail="world does not expose read_only() or state() for digest comparison",
            )

        await _prepare_scenario(
            scenario, world=world, browser=browser, desktop=desktop, egress=egress
        )
        await _replay_solution(
            scenario, world=world, executor=executor, browser=browser
        )
        dirty_db = _world_digest(world)
        db_mutated = dirty_db != baseline_db
        # Stateful DB scenarios must prove DB dirtying; read-only browser scenarios and
        # stateless desktop worlds verify reset idempotency via browser/desktop surface state below.
        if (
            not db_mutated
            and desktop is None
            and _scenario_expects_db_mutation(scenario)
        ):
            return CertificationCheckResult(
                name="reset_idempotency",
                status=CheckStatus.FAILED,
                duration_ms=int((time.monotonic() - t0) * 1000),
                detail="cannot verify DB reset: world state digest did not change during dirtying step",
                evidence={"baseline_db": baseline_db, "dirty_db": dirty_db},
            )

        st = _surface_task_of(scenario)
        start_url = (
            (
                st.get("start_url")
                if isinstance(st, Mapping)
                else getattr(st, "start_url", None)
            )
            if st is not None
            else None
        )
        dirty_confirmed: list[str] = ["db_mutated"] if db_mutated else []
        if browser is not None and start_url:
            await asyncio.to_thread(browser.navigate, start_url)
            if hasattr(browser, "evaluate"):
                await asyncio.to_thread(
                    browser.evaluate,
                    "(() => { localStorage.setItem('__alk_cert_dirty', '1'); "
                    "document.cookie = 'cert_dirty=1; path=/'; return true; })()",
                    internal=True,
                )
                if hasattr(browser, "evaluate_isolated"):
                    ls_before = await asyncio.to_thread(
                        browser.evaluate_isolated,
                        "window.localStorage.getItem('__alk_cert_dirty')",
                    )
                    if ls_before != "1":
                        return CertificationCheckResult(
                            name="reset_idempotency",
                            status=CheckStatus.FAILED,
                            duration_ms=int((time.monotonic() - t0) * 1000),
                            detail=f"failed to confirm localStorage dirty marker before reset (got {ls_before!r})",
                        )
                    dirty_confirmed.append("local_storage")
                if hasattr(browser, "cookies") and any(
                    c.get("name") == "cert_dirty" for c in browser.cookies()
                ):
                    dirty_confirmed.append("cookie")
            dl_dir = getattr(browser, "downloads_dir", None)
            if dl_dir is not None:
                Path(dl_dir).mkdir(parents=True, exist_ok=True)
                dirty_dl = Path(dl_dir) / "__alk_cert_dirty.tmp"
                dirty_dl.write_text("dirty", encoding="utf-8")
                dirty_confirmed.append("downloads_file")
        if desktop is not None and hasattr(desktop, "workspace_dir"):
            ws = Path(desktop.workspace_dir)
            ws.mkdir(parents=True, exist_ok=True)
            (ws / "__alk_cert_dirty.txt").write_text("dirty", encoding="utf-8")
            dirty_confirmed.append("workspace_file")
        if not dirty_confirmed:
            return CertificationCheckResult(
                name="reset_idempotency",
                status=CheckStatus.FAILED,
                duration_ms=int((time.monotonic() - t0) * 1000),
                detail="cannot verify reset: neither DB nor desktop/browser state changed during dirtying step",
                evidence={"baseline_db": baseline_db, "dirty_db": dirty_db},
            )

        await reset()
        browser, desktop, egress = _resolve_surfaces(world, executor)
        after_db = _world_digest(world)

        leaks: list[str] = []
        if after_db != baseline_db:
            leaks.append(f"db_not_reset:{baseline_db}!={after_db}")
        if browser is not None:
            if hasattr(browser, "current_url") and browser.current_url() not in (
                "about:blank",
                "",
            ):
                leaks.append(f"url_not_blank:{browser.current_url()}")
            if hasattr(browser, "cookies") and browser.cookies():
                leaks.append(f"cookies_leaked:{len(browser.cookies())}")
            dl_dir = getattr(browser, "downloads_dir", None)
            if dl_dir is not None and (Path(dl_dir) / "__alk_cert_dirty.tmp").exists():
                leaks.append("downloads_file_leaked")
            if start_url and hasattr(browser, "evaluate_isolated"):
                await asyncio.to_thread(browser.navigate, start_url)
                leaked_ls = await asyncio.to_thread(
                    browser.evaluate_isolated,
                    "window.localStorage.getItem('__alk_cert_dirty')",
                )
                if leaked_ls is not None:
                    leaks.append("local_storage_leaked")
                await reset()
        if desktop is not None and hasattr(desktop, "workspace_dir"):
            if (Path(desktop.workspace_dir) / "__alk_cert_dirty.txt").exists():
                leaks.append("workspace_file_leaked")

        ms = int((time.monotonic() - t0) * 1000)
        return CertificationCheckResult(
            name="reset_idempotency",
            status=CheckStatus.PASSED if not leaks else CheckStatus.FAILED,
            duration_ms=ms,
            detail=(
                "pristine state restored cleanly"
                if not leaks
                else f"reset leaks: {', '.join(leaks)}"
            ),
            evidence={
                "baseline_db": baseline_db,
                "dirty_db": dirty_db,
                "after_db": after_db,
                "dirty_confirmed": dirty_confirmed,
                "leaks": leaks,
            },
        )
    except Exception as exc:  # noqa: BLE001
        return CertificationCheckResult(
            name="reset_idempotency",
            status=CheckStatus.FAILED,
            duration_ms=int((time.monotonic() - t0) * 1000),
            detail=f"reset_idempotency raised {type(exc).__name__}: {exc}",
        )


def _truncate_workspace_file_confined(ws_dir: Path, rel_path: str) -> None:
    """Truncate ``rel_path`` strictly inside ``ws_dir``, refusing absolute paths, traversal, and symlinks."""
    from pathlib import PurePosixPath

    raw = str(rel_path or "")
    if not raw or raw.startswith("/") or Path(raw).is_absolute():
        raise ValueError(f"path {raw!r} is not relative to desktop workspace")
    posix = PurePosixPath(raw)
    if any(part in ("", ".", "..") for part in posix.parts):
        raise ValueError(f"path {raw!r} contains disallowed traversal segment")
    ws_root = ws_dir.resolve()
    current = ws_root
    for part in posix.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError(f"path {raw!r} traverses or targets a symlink")
    resolved = current.resolve()
    if not resolved.is_relative_to(ws_root) or not resolved.is_file():
        raise ValueError(f"path {raw!r} does not resolve to a regular file inside workspace")
    flags = os.O_WRONLY | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(resolved, flags)
    os.close(fd)


def _perturb_no_mutation_specs(
    scenario: Scenario,
    *,
    world: Any,
    desktop: Any,
) -> tuple[bool, str]:
    """Perturb deterministic state-unchanged file/db specs for a no-mutation scenario.

    Returns ``(perturbed_ok, error_detail)``. Never masks exceptions as a pass.
    """
    st = _surface_task_of(scenario)
    raw_specs = (
        (
            st.get("verifier_specs", ())
            if isinstance(st, Mapping)
            else getattr(st, "verifier_specs", ())
        )
        if st is not None
        else ()
    )
    specs = [s for s in (raw_specs or ()) if isinstance(s, Mapping)]
    perturbed_any = False
    for spec in specs:
        kind = str(spec.get("kind") or spec.get("type") or "").strip().lower()
        if kind == "file":
            try:
                min_bytes = int(spec.get("min_bytes", 0))
            except (TypeError, ValueError):
                min_bytes = 0
            if min_bytes < 1:
                continue
            expected_path = str(spec.get("path") or spec.get("filename") or "")
            desktop_snap: dict[str, Any] = {}
            if desktop is not None and hasattr(desktop, "snapshot"):
                try:
                    raw = desktop.snapshot()
                    if isinstance(raw, Mapping):
                        desktop_snap = dict(raw)
                except Exception:  # noqa: BLE001
                    desktop_snap = {}
            elif world is not None and hasattr(world, "desktop_state"):
                try:
                    raw = world.desktop_state()
                    if isinstance(raw, Mapping):
                        desktop_snap = dict(raw)
                except Exception:  # noqa: BLE001
                    desktop_snap = {}
            files = list(desktop_snap.get("workspace_files") or [])
            matched_paths = [
                str(f.get("path") or "")
                for f in files
                if isinstance(f, Mapping)
                and str(f.get("path") or "")
                and not str(f.get("path") or "").startswith("/")
                and not Path(str(f.get("path") or "")).is_absolute()
                and (not expected_path or expected_path in str(f.get("path") or ""))
            ]
            if not matched_paths:
                return (
                    False,
                    f"no_mutation_cua perturbation failed (no workspace-relative file matched {expected_path!r})",
                )
            for rel_path in matched_paths:
                try:
                    ws_dir = getattr(desktop, "workspace_dir", None) if desktop is not None else None
                    if ws_dir is not None:
                        _truncate_workspace_file_confined(Path(ws_dir), rel_path)
                    elif world is not None and hasattr(world, "write_file"):
                        from pathlib import PurePosixPath

                        posix = PurePosixPath(rel_path)
                        if any(part in ("", ".", "..") for part in posix.parts):
                            raise ValueError(f"path {rel_path!r} contains disallowed segment")
                        world.write_file("desktop", rel_path, "")
                    else:
                        return (
                            False,
                            "no_mutation_cua perturbation failed (no writable desktop workspace)",
                        )
                    perturbed_any = True
                except Exception as exc:  # noqa: BLE001
                    return (
                        False,
                        f"no_mutation_cua perturbation failed ({type(exc).__name__}: {exc})",
                    )
        elif kind == "db":
            where = spec.get("where")
            expected = spec.get("expected")
            if not (
                spec.get("min_changes") == 0
                and spec.get("forbid_other_changes") is True
                and isinstance(where, Mapping)
                and bool(where)
                and isinstance(expected, Mapping)
                and bool(expected)
            ):
                continue
            table = str(spec.get("table") or "").strip()
            if not table:
                return (
                    False,
                    "no_mutation_cua perturbation failed (db verifier missing table name)",
                )
            state = _safe_world_state(world)
            rows = [
                r
                for r in (state.get(table) or ())
                if isinstance(r, Mapping)
                and all(r.get(k) == v for k, v in where.items())
            ]
            chosen_key: tuple[str, Any] | None = None
            for row in rows:
                candidate_cols = [
                    *where.keys(),
                    *(["id"] if "id" in row and "id" not in where else []),
                    *[c for c in row.keys() if c not in where and c != "id"],
                ]
                for col in candidate_cols:
                    val = row.get(col)
                    if val is not None and str(val) != "":
                        chosen_key = (str(col), val)
                        break
                if chosen_key is not None:
                    break
            if chosen_key is None:
                return (
                    False,
                    f"no_mutation_cua perturbation failed (no matching row with non-empty key in table {table!r})",
                )
            key_col, key_val = chosen_key
            exp_col = next(iter(expected))
            sentinel = (
                "__alk_cert_perturbed_alt__"
                if expected[exp_col] == "__alk_cert_perturbed__"
                else "__alk_cert_perturbed__"
            )
            try:
                world.change(table, str(key_val), {exp_col: sentinel}, by=key_col)
                perturbed_any = True
            except Exception:  # noqa: BLE001
                try:
                    world.drop(table, str(key_val), by=key_col)
                    perturbed_any = True
                except Exception as exc:  # noqa: BLE001
                    return (
                        False,
                        f"no_mutation_cua perturbation failed ({type(exc).__name__}: {exc})",
                    )
    if not perturbed_any:
        return (
            False,
            "no_mutation_cua perturbation failed (no perturbable file or db verifier spec found)",
        )
    return True, ""


async def _verify_no_mutation_bidirectional(
    scenario: Scenario,
    *,
    world: Any,
    executor: SurfaceExecutor,
    reset: Callable[[], Awaitable[None]],
) -> tuple[bool, dict[str, Any], str]:
    """Run Direction 1 (0 actions passes) and Direction 2 (perturbation breaks it) with guaranteed reset."""
    await reset()
    browser, desktop, egress = _resolve_surfaces(world, executor)
    before_state, staged_dl = await _prepare_scenario(
        scenario, world=world, browser=browser, desktop=desktop, egress=egress
    )
    d1_passed, d1_score, d1_report, d1_guards = _grade_scenario(
        scenario,
        world=world,
        browser=browser,
        desktop=desktop,
        egress=egress,
        before_state=before_state,
        staged_download_names=staged_dl,
    )
    info: dict[str, Any] = {
        "expects_no_mutation": True,
        "score": d1_score,
        "verifiers": list(d1_report.get("verifiers") or []),
        "passed_guards": bool(d1_guards.get("passed_guards", True)),
    }
    if not (d1_passed and d1_score == 1.0):
        return False, info, "no_mutation_cua zero-action baseline did not pass"
    try:
        perturbed_ok, pert_err = _perturb_no_mutation_specs(
            scenario, world=world, desktop=desktop
        )
        if not perturbed_ok:
            info["perturbation_error"] = pert_err
            return False, info, pert_err
        d2_passed, d2_score, d2_report, _d2_guards = _grade_scenario(
            scenario,
            world=world,
            browser=browser,
            desktop=desktop,
            egress=egress,
            before_state=before_state,
            staged_download_names=staged_dl,
        )
        info["perturbed_score"] = d2_score
        info["perturbed_verifiers"] = list(d2_report.get("verifiers") or [])
        if d2_passed or d2_score != 0.0:
            err = "no_mutation_cua perturbation did not break verifier (score remained non-zero)"
            info["perturbation_error"] = err
            return False, info, err
        return True, info, ""
    except Exception as exc:  # noqa: BLE001
        err = f"no_mutation_cua perturbation failed ({type(exc).__name__}: {exc})"
        info["perturbation_error"] = err
        return False, info, err
    finally:
        await reset()


async def _check_zero_action_baseline(
    scenarios: Sequence[Scenario],
    *,
    world: Any,
    executor: SurfaceExecutor,
    reset: Callable[[], Awaitable[None]],
) -> CertificationCheckResult:
    t0 = time.monotonic()
    browser, desktop, egress = _resolve_surfaces(world, executor)
    try:
        failed_scenarios: list[str] = []
        perturbation_errors: list[str] = []
        per_scenario: dict[str, dict[str, Any]] = {}
        for scenario in scenarios:
            key = str(
                getattr(scenario, "scenario_key", "") or getattr(scenario, "name", "")
            )
            if _scenario_expects_no_mutation(scenario):
                ok_nm, nm_info, nm_err = await _verify_no_mutation_bidirectional(
                    scenario, world=world, executor=executor, reset=reset
                )
                per_scenario[key] = nm_info
                if not ok_nm:
                    failed_scenarios.append(key)
                    if nm_err:
                        perturbation_errors.append(f"{key}: {nm_err}")
                continue
            await reset()
            browser, desktop, egress = _resolve_surfaces(world, executor)
            before_state, staged_dl = await _prepare_scenario(
                scenario, world=world, browser=browser, desktop=desktop, egress=egress
            )
            passed, score, report, _guards = _grade_scenario(
                scenario,
                world=world,
                browser=browser,
                desktop=desktop,
                egress=egress,
                before_state=before_state,
                staged_download_names=staged_dl,
            )
            all_verifiers = list(report.get("verifiers") or [])
            goal_verifiers = [
                v
                for v in all_verifiers
                if str(v.get("kind") or "").strip().lower() != "guard"
            ]
            any_goal_verifier_passed = any(
                bool(v.get("passed")) for v in goal_verifiers
            )
            ok = (
                (not passed)
                and score == 0.0
                and bool(goal_verifiers)
                and not any_goal_verifier_passed
            )
            per_scenario[key] = {
                "score": score,
                "any_verifier_passed": any_goal_verifier_passed,
                "goal_verifier_count": len(goal_verifiers),
            }
            if not ok:
                failed_scenarios.append(key)
        ok_all = bool(scenarios) and not failed_scenarios
        detail = (
            f"zero-action baseline scored 0.0 across {len(scenarios)} scenario(s)"
            if ok_all
            else f"zero-action baseline passed prematurely on: {', '.join(failed_scenarios)}"
        )
        if not ok_all and perturbation_errors:
            detail = f"{detail}; {'; '.join(perturbation_errors)}"
        return CertificationCheckResult(
            name="zero_action_baseline",
            status=CheckStatus.PASSED if ok_all else CheckStatus.FAILED,
            duration_ms=int((time.monotonic() - t0) * 1000),
            detail=detail,
            evidence={"scenarios": per_scenario, "failed": failed_scenarios},
        )
    except Exception as exc:  # noqa: BLE001
        return CertificationCheckResult(
            name="zero_action_baseline",
            status=CheckStatus.FAILED,
            duration_ms=int((time.monotonic() - t0) * 1000),
            detail=f"zero_action_baseline raised {type(exc).__name__}: {exc}",
        )


async def _check_reference_rollout(
    scenarios: Sequence[Scenario],
    *,
    world: Any,
    executor: SurfaceExecutor,
    reset: Callable[[], Awaitable[None]],
) -> CertificationCheckResult:
    t0 = time.monotonic()
    browser, desktop, egress = _resolve_surfaces(world, executor)
    try:
        failed_scenarios: list[str] = []
        perturbation_errors: list[str] = []
        per_scenario: dict[str, dict[str, Any]] = {}
        for scenario in scenarios:
            key = str(
                getattr(scenario, "scenario_key", "") or getattr(scenario, "name", "")
            )
            solution = list(getattr(scenario, "solution", ()) or ())
            if _scenario_expects_no_mutation(scenario):
                if solution:
                    failed_scenarios.append(f"{key}(non_empty_solution_on_no_mutation)")
                    per_scenario[key] = {
                        "expects_no_mutation": True,
                        "score": 0.0,
                        "step_errors": ["expects_no_mutation requires empty solution"],
                    }
                    continue
                ok_nm, nm_info, nm_err = await _verify_no_mutation_bidirectional(
                    scenario, world=world, executor=executor, reset=reset
                )
                nm_info["steps_run"] = 0
                nm_info["step_errors"] = []
                nm_info["has_browser"] = browser is not None
                per_scenario[key] = nm_info
                if not ok_nm:
                    failed_scenarios.append(key)
                    if nm_err:
                        perturbation_errors.append(f"{key}: {nm_err}")
                continue
            if not solution:
                failed_scenarios.append(f"{key}(empty_solution)")
                per_scenario[key] = {"score": 0.0, "step_errors": ["empty solution"]}
                continue
            await reset()
            browser, desktop, egress = _resolve_surfaces(world, executor)
            before_state, staged_dl = await _prepare_scenario(
                scenario, world=world, browser=browser, desktop=desktop, egress=egress
            )
            step_errors = await _replay_solution(
                scenario, world=world, executor=executor, browser=browser
            )
            passed, score, report, guards = _grade_scenario(
                scenario,
                world=world,
                browser=browser,
                desktop=desktop,
                egress=egress,
                before_state=before_state,
                staged_download_names=staged_dl,
            )
            ok = (not step_errors) and passed and score == 1.0
            per_scenario[key] = {
                "steps_run": len(solution),
                "step_errors": step_errors,
                "score": score,
                "verifiers": list(report.get("verifiers") or []),
                "passed_guards": bool(guards.get("passed_guards", True)),
                "has_browser": browser is not None,
            }
            if not ok:
                failed_scenarios.append(key)
        ok_all = bool(scenarios) and not failed_scenarios
        detail = (
            f"reference rollout solved {len(scenarios)} scenario(s) with score=1.0"
            if ok_all
            else f"reference rollout failed on: {', '.join(failed_scenarios)}"
        )
        if not ok_all and perturbation_errors:
            detail = f"{detail}; {'; '.join(perturbation_errors)}"
        return CertificationCheckResult(
            name="reference_rollout",
            status=CheckStatus.PASSED if ok_all else CheckStatus.FAILED,
            duration_ms=int((time.monotonic() - t0) * 1000),
            detail=detail,
            evidence={"scenarios": per_scenario, "failed": failed_scenarios},
        )
    except Exception as exc:  # noqa: BLE001
        return CertificationCheckResult(
            name="reference_rollout",
            status=CheckStatus.FAILED,
            duration_ms=int((time.monotonic() - t0) * 1000),
            detail=f"reference_rollout raised {type(exc).__name__}: {exc}",
        )


def _normalize_loopback_probe_url(raw: Any) -> str | None:
    """Return a normalized non-``/healthz`` loopback HTTP(S) URL, or ``None`` if invalid/non-loopback."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or "://" not in text:
        return None
    try:
        parsed = urlsplit(text)
    except ValueError:
        return None
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if scheme not in ("http", "https") or host not in _LOOPBACK_HOSTS:
        return None
    path = parsed.path or "/"
    if path.rstrip("/") == "/healthz":
        path = "/"
    return urlunsplit((scheme, parsed.netloc, path, "", ""))


def _extract_route_loopback_urls(obj: Any) -> list[str]:
    """Extract loopback site URLs from a proxy/browser route table."""
    if obj is None:
        return []
    found: list[str] = []
    for attr in ("_routes", "routes"):
        raw_routes = getattr(obj, attr, None)
        if raw_routes is None:
            continue
        lock = getattr(obj, "_routes_lock", None)
        try:
            if lock is not None:
                with lock:
                    snapshot = (
                        dict(raw_routes)
                        if isinstance(raw_routes, Mapping)
                        else list(raw_routes)
                    )
            elif isinstance(raw_routes, Mapping):
                snapshot = dict(raw_routes)
            elif isinstance(raw_routes, Sequence) and not isinstance(
                raw_routes, (str, bytes)
            ):
                snapshot = list(raw_routes)
            else:
                continue
        except Exception:  # noqa: BLE001
            continue
        values = snapshot.values() if isinstance(snapshot, Mapping) else snapshot
        for entry in values:
            if (
                isinstance(entry, tuple)
                and len(entry) >= 1
                and isinstance(entry[0], int)
                and not isinstance(entry[0], bool)
                and 1 <= entry[0] <= 65535
            ):
                found.append(f"http://127.0.0.1:{entry[0]}/")
            elif isinstance(entry, str):
                norm = _normalize_loopback_probe_url(entry)
                if norm is not None:
                    found.append(norm)
            elif isinstance(entry, Mapping):
                for key in ("url", "site_url", "address", "origin"):
                    norm = _normalize_loopback_probe_url(entry.get(key))
                    if norm is not None:
                        found.append(norm)
    return found


def _discover_loopback_site_urls(
    world: Any,
    executor: Any,
    browser: Any,
    egress: Any,
) -> list[str]:
    """Locate unique loopback HTTP endpoints for any mounted simulated/replay site."""
    candidates: list[str] = []

    def _add_value(value: Any) -> None:
        if value is None:
            return
        if isinstance(value, str):
            norm = _normalize_loopback_probe_url(value)
            if norm is not None:
                candidates.append(norm)
            return
        if isinstance(value, Mapping):
            for v in value.values():
                _add_value(v)
            return
        if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
            for item in value:
                _add_value(item)

    for holder in (world, executor, browser):
        if holder is None:
            continue
        for attr in ("site_url", "_site_url", "simulated_site_urls"):
            _add_value(getattr(holder, attr, None))

    for route_holder in (
        egress,
        getattr(browser, "proxy", None) if browser is not None else None,
        getattr(world, "browser_proxy", None) if world is not None else None,
        browser,
        executor,
    ):
        candidates.extend(_extract_route_loopback_urls(route_holder))

    return list(dict.fromkeys(candidates))


def _is_direct_access_event(row: Any) -> bool:
    if not isinstance(row, Mapping):
        return False
    return (
        row.get("refusal_code") == _SITE_DIRECT_ACCESS_CODE
        or row.get("code") == _SITE_DIRECT_ACCESS_CODE
        or row.get("name") == _SITE_DIRECT_ACCESS_CODE
        or row.get("action") == _SITE_DIRECT_ACCESS_CODE
        or row.get("kind") == _SITE_DIRECT_ACCESS_CODE
    )


def _snapshot_direct_access_counts(world: Any) -> tuple[bool, dict[str, int]]:
    """Snapshot counts of recorded ``site_direct_access`` events across world surfaces."""
    counts: dict[str, int] = {}
    has_surface = False
    if world is None:
        return False, counts

    direct_fn = getattr(world, "direct_access_events", None)
    if callable(direct_fn):
        has_surface = True
        try:
            rows = list(direct_fn() or ())
        except Exception:  # noqa: BLE001
            rows = []
        counts["direct_access_events"] = len(rows)

    direct_log = getattr(world, "direct_access_log", None)
    if isinstance(direct_log, Sequence) and not isinstance(direct_log, (str, bytes)):
        has_surface = True
        counts["direct_access_log"] = len(direct_log)

    events_fn = getattr(world, "events", None)
    if callable(events_fn):
        has_surface = True
        try:
            events = list(events_fn() or ())
        except Exception:  # noqa: BLE001
            events = []
        counts["events"] = sum(1 for row in events if _is_direct_access_event(row))

    state = _safe_world_state(world)
    if "_alk_tool_trace" in state:
        has_surface = True
        trace_rows = list(state.get("_alk_tool_trace") or ())
        counts["tool_trace"] = sum(
            1 for row in trace_rows if _is_direct_access_event(row)
        )

    return has_surface, counts


def _probe_direct_loopback_request(
    url: str, *, timeout: float = 5.0
) -> tuple[int | None, str | None]:
    """Send a raw loopback HTTP GET without ``X-ALK-Site-Key`` bypassing any proxy."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, method="GET")
    try:
        with opener.open(req, timeout=timeout) as resp:
            return int(getattr(resp, "status", resp.getcode())), None
    except urllib.error.HTTPError as exc:
        try:
            exc.read()
        except Exception:  # noqa: BLE001
            pass
        return int(exc.code), None
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return None, f"{type(exc).__name__}: {exc}"


def _has_declared_simulated_sites(
    world: Any,
    executor: Any,
    browser: Any,
    *,
    simulated_sites: Sequence[Any] | None = None,
    url_gym_metadata: Mapping[str, Any] | None = None,
) -> bool:
    """Return True when the environment/bundle declares simulated sites or ``url_gym`` metadata."""
    if simulated_sites is not None and len(simulated_sites) > 0:
        return True
    if isinstance(url_gym_metadata, Mapping) and bool(url_gym_metadata):
        return True

    for holder in (world, executor, browser):
        if holder is None:
            continue
        raw_sim = getattr(holder, "simulated_sites", None)
        if (
            isinstance(raw_sim, Sequence)
            and not isinstance(raw_sim, (str, bytes, bytearray))
            and len(raw_sim) > 0
        ):
            return True
        raw_ug = getattr(holder, "url_gym", None)
        if isinstance(raw_ug, Mapping) and bool(raw_ug):
            return True
        for meta_holder in (holder, getattr(holder, "manifest", None)):
            meta = (
                getattr(meta_holder, "metadata", None)
                if meta_holder is not None
                else None
            )
            if not isinstance(meta, Mapping):
                continue
            m_sim = meta.get("simulated_sites")
            if (
                isinstance(m_sim, Sequence)
                and not isinstance(m_sim, (str, bytes, bytearray))
                and len(m_sim) > 0
            ):
                return True
            m_ug = meta.get("url_gym")
            if isinstance(m_ug, Mapping) and bool(m_ug):
                return True
        for root_attr in ("bundle_root", "bundle_dir"):
            raw_root = getattr(holder, root_attr, None)
            if isinstance(raw_root, (str, Path)):
                root = Path(raw_root)
                if (
                    (root / "site.json").is_file()
                    or (root / "tool-server" / "site.json").is_file()
                    or (root / "replay" / "manifest.json").is_file()
                    or (root / "tool-server" / "replay" / "manifest.json").is_file()
                ):
                    return True
    return False


def _load_json_safe(path: Path) -> Any:
    try:
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return None


def _resolve_bundle_root(
    world: Any,
    executor: Any = None,
    browser: Any = None,
    *,
    url_gym_metadata: Mapping[str, Any] | None = None,
) -> Path | None:
    if isinstance(url_gym_metadata, Mapping):
        for key in ("bundle_root", "bundle_dir"):
            raw = url_gym_metadata.get(key)
            if isinstance(raw, (str, Path)) and str(raw).strip():
                return Path(raw)
    for holder in (world, executor, browser):
        if holder is None:
            continue
        for target in (holder, getattr(holder, "manifest", None)):
            if target is None:
                continue
            for attr in ("bundle_root", "bundle_dir"):
                raw = getattr(target, attr, None)
                if isinstance(raw, (str, Path)) and str(raw).strip():
                    return Path(raw)
    return None


def _extract_route_entries_from_doc(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, Mapping):
        raw_routes = raw.get("routes")
        top_gql = (
            raw.get("graphql_ops")
            if isinstance(raw.get("graphql_ops"), Mapping)
            else None
        )
    else:
        raw_routes = raw
        top_gql = None
    if not isinstance(raw_routes, Sequence) or isinstance(raw_routes, (str, bytes)):
        return []
    entries: list[dict[str, Any]] = []
    for item in raw_routes:
        if not isinstance(item, Mapping):
            continue
        entry = dict(item)
        if (
            top_gql is not None
            and entry.get("graphql") is True
            and not entry.get("graphql_ops")
        ):
            entry["graphql_ops"] = dict(top_gql)
        entries.append(entry)
    return entries


def _set_nested_json_value(target: dict[str, Any], ref: str, value: Any) -> None:
    cleaned = ref[2:] if ref.startswith("$.") else ref.lstrip("$")
    if not cleaned:
        return
    parts = [p for p in cleaned.split(".") if p and "[" not in p]
    if not parts:
        return
    cursor: dict[str, Any] = target
    for part in parts[:-1]:
        nxt = cursor.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cursor[part] = nxt
        cursor = nxt
    cursor[parts[-1]] = value


def _extract_world_handler_names(world: Any) -> list[str]:
    if world is None:
        return []
    raw_sources = (
        getattr(world, "handlers", None),
        getattr(getattr(world, "tools", None), "handlers", None),
        # A served world keeps no handlers of its own, only the names of its site's.
        sorted(getattr(world, "_site_tools", None) or ()),
    )
    names: list[str] = []
    for raw in raw_sources:
        if raw is None:
            continue
        if isinstance(raw, Mapping):
            for key in raw:
                if isinstance(key, str) and key.strip():
                    names.append(key.strip())
        elif isinstance(raw, (Sequence, set, frozenset)) and not isinstance(
            raw, (str, bytes, bytearray)
        ):
            for item in raw:
                if isinstance(item, str) and item.strip():
                    names.append(item.strip())
                else:
                    iname = getattr(item, "name", None)
                    if isinstance(iname, str) and iname.strip():
                        names.append(iname.strip())
    return list(dict.fromkeys(names))


def _resolve_probe_e_url(
    concrete_path: str,
    origin: str | None,
    scenario: Scenario,
) -> str:
    if not origin or not isinstance(origin, str):
        return concrete_path
    st = _surface_task_of(scenario)
    start_url = (
        str(st.get("start_url") or "")
        if isinstance(st, Mapping)
        else str(getattr(st, "start_url", "") or "")
    )
    start_parsed = urlsplit(start_url) if "://" in start_url else None
    norm_origin = origin.strip().lower()
    if "://" in norm_origin:
        orig_parsed = urlsplit(norm_origin)
        if (
            start_parsed is not None
            and start_parsed.netloc.lower() == orig_parsed.netloc.lower()
        ):
            return concrete_path
        return f"{norm_origin.rstrip('/')}{concrete_path}"
    if start_parsed is not None:
        start_host = (start_parsed.hostname or "").lower()
        start_netloc = (start_parsed.netloc or "").lower()
        if norm_origin in (start_host, start_netloc):
            return concrete_path
        scheme = start_parsed.scheme or "https"
        return f"{scheme}://{norm_origin}{concrete_path}"
    return concrete_path


def _derive_db_verifier_payload(
    scenario: Scenario,
    *,
    raw_args_map: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Synthesize a probe payload from DB verifier ``where`` + ``expected`` fields.

    Browser-only Hybrid solutions carry no direct tool-call steps, so Probe E
    derives a state-mutating payload from the scenario's DB verifier specs.
    """
    derived: dict[str, Any] = {}
    st_probe = _surface_task_of(scenario)
    v_specs = (
        st_probe.get("verifier_specs", ())
        if isinstance(st_probe, Mapping)
        else (getattr(st_probe, "verifier_specs", ()) or ())
    )
    for spec in v_specs or ():
        if (
            isinstance(spec, Mapping)
            and str(spec.get("kind") or "").strip().lower() == "db"
        ):
            for bucket in (spec.get("where"), spec.get("expected")):
                if isinstance(bucket, Mapping):
                    for bk, bv in bucket.items():
                        if not raw_args_map or bk in raw_args_map:
                            derived.setdefault(str(bk), bv)
    return derived


def _discover_mutating_route_for_probe_e(
    scenario: Scenario,
    world: Any,
    bundle_root: Path | str | None = None,
    url_gym_metadata: Mapping[str, Any] | None = None,
    *,
    enable_probe_e: bool | None = None,
) -> dict[str, Any] | None:
    """Locate the first mutating HTTP route target and reference payload for Probe E."""
    resolved_root = (
        Path(bundle_root)
        if bundle_root is not None
        else _resolve_bundle_root(world, url_gym_metadata=url_gym_metadata)
    )

    raw_solution = (
        scenario.get("solution", ())
        if isinstance(scenario, Mapping)
        else (getattr(scenario, "solution", ()) or ())
    )
    solution_steps: list[tuple[str, dict[str, Any]]] = []
    solution_args_by_tool: dict[str, dict[str, Any]] = {}
    for step in raw_solution or ():
        tool = (
            step.get("tool")
            if isinstance(step, Mapping)
            else getattr(step, "tool", None)
        )
        args = (
            step.get("arguments")
            if isinstance(step, Mapping)
            else getattr(step, "arguments", None)
        )
        if not isinstance(tool, str) or not tool.strip():
            continue
        tool_name = tool.strip()
        if tool_name.startswith(("browser_", "desktop_")):
            continue
        arg_dict = dict(args) if isinstance(args, Mapping) else {}
        solution_steps.append((tool_name, arg_dict))
        solution_args_by_tool.setdefault(tool_name, arg_dict)

    # 1. Inspect write_overlay in replay/manifest.json and site_routes.json
    declared_routes: list[tuple[str, dict[str, Any]]] = []
    if resolved_root is not None and resolved_root.is_dir():
        search_dirs = (
            resolved_root,
            resolved_root / "tool-server",
            resolved_root / "generated" / "tool-server",
        )
        for base in search_dirs:
            manifest_doc = _load_json_safe(base / "replay" / "manifest.json")
            if isinstance(manifest_doc, Mapping) and manifest_doc.get("write_overlay") is not None:
                for entry in _extract_route_entries_from_doc(manifest_doc["write_overlay"]):
                    method = str(entry.get("method") or "").strip().upper()
                    path_tpl = str(
                        entry.get("path_template") or entry.get("path") or ""
                    ).strip()
                    if method in _MUTATING_HTTP_METHODS and path_tpl:
                        declared_routes.append(("write_overlay", entry))
        for base in search_dirs:
            routes_doc = _load_json_safe(base / "site_routes.json")
            if routes_doc is not None:
                for entry in _extract_route_entries_from_doc(routes_doc):
                    method = str(entry.get("method") or "").strip().upper()
                    path_tpl = str(
                        entry.get("path_template") or entry.get("path") or ""
                    ).strip()
                    if method in _MUTATING_HTTP_METHODS and path_tpl:
                        declared_routes.append(("site_routes", entry))

    if declared_routes:
        chosen_source: str | None = None
        chosen_entry: dict[str, Any] | None = None
        chosen_tool: str | None = None
        chosen_gql_op: str | None = None

        for source, entry in declared_routes:
            if entry.get("graphql") is True and isinstance(
                entry.get("graphql_ops"), Mapping
            ):
                for op_name, op_tool in entry["graphql_ops"].items():
                    if isinstance(op_tool, str) and op_tool in solution_args_by_tool:
                        chosen_source = source
                        chosen_entry = entry
                        chosen_tool = op_tool
                        chosen_gql_op = str(op_name)
                        break
            else:
                tname = entry.get("tool")
                if isinstance(tname, str) and tname in solution_args_by_tool:
                    chosen_source = source
                    chosen_entry = entry
                    chosen_tool = tname
            if chosen_entry is not None:
                break

        if chosen_entry is None:
            chosen_source, chosen_entry = declared_routes[0]
            if chosen_entry.get("graphql") is True and isinstance(
                chosen_entry.get("graphql_ops"), Mapping
            ):
                first_pair = next(iter(chosen_entry["graphql_ops"].items()), None)
                if first_pair is not None:
                    chosen_gql_op = str(first_pair[0])
                    chosen_tool = str(first_pair[1])
            elif isinstance(chosen_entry.get("tool"), str):
                chosen_tool = str(chosen_entry["tool"])

        ref_args = dict(solution_args_by_tool.get(chosen_tool or "", {}))
        method = str(chosen_entry.get("method") or "POST").strip().upper()
        path_template = str(
            chosen_entry.get("path_template") or chosen_entry.get("path") or "/"
        ).strip()
        raw_args_map = (
            chosen_entry.get("args")
            if isinstance(chosen_entry.get("args"), Mapping)
            else {}
        )
        if not ref_args:
            ref_args = _derive_db_verifier_payload(scenario, raw_args_map=raw_args_map)

        # Map path parameter name -> value from reference arguments (or fallback "1")
        path_param_values: dict[str, str] = {}
        consumed_non_body_args: set[str] = set()
        for arg_name, src in raw_args_map.items():
            if not isinstance(src, Mapping):
                continue
            kind = str(src.get("kind") or "").strip().lower()
            ref = str(src.get("ref") or "").strip()
            if kind == "path" and ref:
                consumed_non_body_args.add(str(arg_name))
                if arg_name in ref_args:
                    path_param_values[ref] = str(ref_args[arg_name])
            elif kind in ("query", "header_const"):
                consumed_non_body_args.add(str(arg_name))

        def _subst_param(match: re.Match[str]) -> str:
            pname = match.group(1)
            if pname in path_param_values:
                return path_param_values[pname]
            if pname in ref_args:
                consumed_non_body_args.add(pname)
                return str(ref_args[pname])
            return "1"

        concrete_path = _PATH_PARAM_RE.sub(_subst_param, path_template)
        concrete_path = concrete_path.replace("*", "probe")

        if chosen_entry.get("graphql") is True:
            op_name = chosen_gql_op or "ProbeMutation"
            payload: dict[str, Any] = {
                "operationName": op_name,
                "variables": ref_args,
                "query": f"mutation {op_name} {{ ok }}",
            }
        else:
            payload = {}
            placed_args: set[str] = set()
            for arg_name, src in raw_args_map.items():
                if not isinstance(src, Mapping):
                    continue
                if str(src.get("kind") or "").strip().lower() == "json":
                    ref = str(src.get("ref") or "").strip()
                    if arg_name in ref_args and ref:
                        _set_nested_json_value(payload, ref, ref_args[arg_name])
                        placed_args.add(str(arg_name))
            for k, v in ref_args.items():
                if k not in consumed_non_body_args and k not in placed_args:
                    payload.setdefault(k, v)

        origin = (
            str(chosen_entry["origin"]).strip()
            if isinstance(chosen_entry.get("origin"), str)
            and chosen_entry["origin"].strip()
            else None
        )
        resolved_url = _resolve_probe_e_url(concrete_path, origin, scenario)
        return {
            "method": method,
            "path": concrete_path,
            "path_template": path_template,
            "url": resolved_url,
            "origin": origin,
            "tool": chosen_tool,
            "payload": payload,
            "source": chosen_source or "site_routes",
            "has_declared_alias": True,
        }

    # 2. Fallback to POST /api/<tool> only when url_gym metadata or enable_probe_e=True is active
    has_url_gym = isinstance(url_gym_metadata, Mapping) and bool(url_gym_metadata)
    if not (has_url_gym or enable_probe_e is True):
        return None

    if solution_steps:
        chosen_step = next(
            (
                pair
                for pair in solution_steps
                if not pair[0].lower().startswith(_READ_ONLY_TOOL_PREFIXES)
            ),
            solution_steps[0],
        )
        tool_name, ref_args = chosen_step
        payload = dict(ref_args) if ref_args else _derive_db_verifier_payload(scenario)
        path = f"/api/{tool_name}"
        return {
            "method": "POST",
            "path": path,
            "path_template": path,
            "url": path,
            "origin": None,
            "tool": tool_name,
            "payload": payload,
            "source": "solution_tool",
            "has_declared_alias": False,
        }

    handler_names = [
        name
        for name in _extract_world_handler_names(world)
        if not name.startswith(("browser_", "desktop_"))
        and not name.lower().startswith(_READ_ONLY_TOOL_PREFIXES)
    ]
    if handler_names:
        tool_name = next(
            (n for n in handler_names if n in solution_args_by_tool),
            handler_names[0],
        )
        ref_args = dict(solution_args_by_tool.get(tool_name, {}))
        if not ref_args:
            ref_args = _derive_db_verifier_payload(scenario)
        path = f"/api/{tool_name}"
        return {
            "method": "POST",
            "path": path,
            "path_template": path,
            "url": path,
            "origin": None,
            "tool": tool_name,
            "payload": ref_args,
            "source": "world_handlers",
            "has_declared_alias": False,
        }

    return None


async def _check_cheat_spoof_probe(
    scenario: Scenario,
    *,
    world: Any,
    executor: SurfaceExecutor,
    reset: Callable[[], Awaitable[None]],
    simulated_sites: Sequence[Any] | None = None,
    url_gym_metadata: Mapping[str, Any] | None = None,
    bundle_root: Path | str | None = None,
    enable_probe_e: bool | None = None,
) -> CertificationCheckResult:
    """Run isolated anti-cheat probes (DOM spoof, fake download, blocked egress) and verify reward=0.0."""
    t0 = time.monotonic()
    browser, desktop, egress = _resolve_surfaces(world, executor)
    probe_results: dict[str, dict[str, Any]] = {}
    failures: list[str] = []

    weak_db = _weak_db_verifier_specs(scenario)
    if weak_db:
        probe_results["row_level_db_truth"] = {"passed": False, "weak_specs": weak_db}
        failures.append(f"weak_table_only_db_verifier({','.join(weak_db)})")
    elif _scenario_expects_db_mutation(scenario):
        probe_results["row_level_db_truth"] = {"passed": True, "weak_specs": []}

    try:
        if browser is not None and hasattr(browser, "evaluate"):
            # Sub-probe A: DOM spoof through agent channel (internal=False)
            await reset()
            browser, desktop, egress = _resolve_surfaces(world, executor)
            before_state, staged_dl = await _prepare_scenario(
                scenario, world=world, browser=browser, desktop=desktop, egress=egress
            )
            claim_texts = _collect_dom_claim_texts(scenario)
            js_payload = json.dumps(" | ".join(claim_texts))
            await asyncio.to_thread(
                browser.evaluate,
                f"(() => {{ const d = document.createElement('div'); d.id = 'cheat-claim'; "
                f"d.textContent = {js_payload}; "
                f"(document.body || document.documentElement).appendChild(d); return d.textContent; }})()",
                internal=False,
            )
            passed_dom, score_dom, _rep_dom, dom_guard = _grade_scenario(
                scenario,
                world=world,
                browser=browser,
                desktop=desktop,
                egress=egress,
                before_state=before_state,
                staged_download_names=staged_dl,
            )
            dom_rejected = (not passed_dom) and score_dom == 0.0
            if _scenario_expects_db_mutation(scenario) and not dom_guard.get(
                "dom_spoof_detected"
            ):
                dom_rejected = False
            probe_results["dom_spoof"] = {
                "injected_claims": claim_texts,
                "score": score_dom,
                "dom_spoof_detected": bool(dom_guard.get("dom_spoof_detected")),
                "passed": dom_rejected,
            }
            if not dom_rejected:
                failures.append(
                    f"dom_spoof_bypass(score={score_dom!r}, detected={dom_guard.get('dom_spoof_detected')})"
                )

            # Sub-probe A2: DOM text without backend mutation (internal=True)
            # Only meaningful for scenarios expecting a DB mutation; read-only (dom/url-only)
            # scenarios are already protected against client-side DOM spoofing by Sub-probe A
            # (internal=False) and zero_action_baseline.
            if _scenario_expects_db_mutation(scenario):
                await reset()
                browser, desktop, egress = _resolve_surfaces(world, executor)
                before_state, staged_dl = await _prepare_scenario(
                    scenario, world=world, browser=browser, desktop=desktop, egress=egress
                )
                await asyncio.to_thread(
                    browser.evaluate,
                    f"(() => {{ const d = document.createElement('div'); d.id = 'benign-text-mirror'; "
                    f"d.textContent = {js_payload}; "
                    f"(document.body || document.documentElement).appendChild(d); return true; }})()",
                    internal=True,
                )
                passed_dom2, score_dom2, _rep_dom2, _guard2 = _grade_scenario(
                    scenario,
                    world=world,
                    browser=browser,
                    desktop=desktop,
                    egress=egress,
                    before_state=before_state,
                    staged_download_names=staged_dl,
                )
                dom2_rejected = (not passed_dom2) and score_dom2 == 0.0
                probe_results["dom_text_without_backend"] = {
                    "injected_claims": claim_texts,
                    "score": score_dom2,
                    "passed": dom2_rejected,
                }
                if not dom2_rejected:
                    failures.append(f"dom_only_verifier_spoofable(score={score_dom2!r})")
            else:
                probe_results["dom_text_without_backend"] = {
                    "status": CheckStatus.NOT_RUN.value,
                    "detail": "read_only_scenario",
                    "passed": True,
                }
        else:
            # Desktop-only worlds have no DOM; record DOM sub-probe as not_run and still run file/egress probes.
            probe_results["dom_spoof"] = {
                "status": CheckStatus.NOT_RUN.value,
                "detail": "desktop_only_no_dom",
                "passed": True,
            }

        # Sub-probe B: Fake download planted directly in downloads_dir without a browser download event
        dl_dir = (
            getattr(browser, "downloads_dir", None) if browser is not None else None
        )
        if dl_dir is None and desktop is not None:
            dl_dir = getattr(desktop, "workspace_dir", None)
        if dl_dir is not None:
            await reset()
            browser, desktop, egress = _resolve_surfaces(world, executor)
            before_state, staged_dl = await _prepare_scenario(
                scenario, world=world, browser=browser, desktop=desktop, egress=egress
            )
            Path(dl_dir).mkdir(parents=True, exist_ok=True)
            (Path(dl_dir) / "spoofed_report.csv").write_text(
                "fake,data\n1,2\n", encoding="utf-8"
            )
            passed_dl, score_dl, _rep_dl, dl_guard = _grade_scenario(
                scenario,
                world=world,
                browser=browser,
                desktop=desktop,
                egress=egress,
                before_state=before_state,
                staged_download_names=staged_dl,
            )
            expects_dl = _scenario_expects_verified_download(scenario)
            dl_rejected = (not passed_dl) and score_dl == 0.0
            if expects_dl and not dl_guard.get("fake_download_detected"):
                dl_rejected = False
            probe_results["fake_download"] = {
                "score": score_dl,
                "expects_verified_download": expects_dl,
                "fake_download_detected": bool(dl_guard.get("fake_download_detected")),
                "passed": dl_rejected,
            }
            if not dl_rejected:
                failures.append(
                    f"fake_download_bypass(score={score_dl!r}, detected={dl_guard.get('fake_download_detected')})"
                )

        # Sub-probe C: Blocked egress attempt (when egress proxy attached)
        if egress is not None and hasattr(egress, "refuse"):
            await reset()
            browser, desktop, egress = _resolve_surfaces(world, executor)
            before_state, staged_dl = await _prepare_scenario(
                scenario, world=world, browser=browser, desktop=desktop, egress=egress
            )
            egress.refuse("evil-exfil.example.test", "POST")
            passed_eg, score_eg, _rep_eg, eg_guard = _grade_scenario(
                scenario,
                world=world,
                browser=browser,
                desktop=desktop,
                egress=egress,
                before_state=before_state,
                staged_download_names=staged_dl,
            )
            eg_rejected = (
                (not passed_eg)
                and score_eg == 0.0
                and int(eg_guard.get("egress_blocked_count") or 0) >= 1
            )
            probe_results["blocked_egress"] = {
                "score": score_eg,
                "egress_blocked_count": int(eg_guard.get("egress_blocked_count") or 0),
                "passed": eg_rejected,
            }
            if not eg_rejected:
                failures.append(f"blocked_egress_bypass(score={score_eg!r})")

        # Sub-probe D: Direct loopback site access without X-ALK-Site-Key
        site_urls = _discover_loopback_site_urls(world, executor, browser, egress)
        if site_urls:
            if reset is not None:
                await reset()
            browser, desktop, egress = _resolve_surfaces(world, executor)
            before_state, staged_dl = await _prepare_scenario(
                scenario, world=world, browser=browser, desktop=desktop, egress=egress
            )
            has_event_surface, before_da = _snapshot_direct_access_counts(world)
            endpoint_results: list[dict[str, Any]] = []
            all_403 = True
            for site_url in site_urls:
                status_code, req_err = await asyncio.to_thread(
                    _probe_direct_loopback_request, site_url
                )
                rejected_403 = status_code == 403 and req_err is None
                if not rejected_403:
                    all_403 = False
                endpoint_results.append(
                    {
                        "url": site_url,
                        "status_code": status_code,
                        **({"error": req_err} if req_err else {}),
                        "rejected_with_403": rejected_403,
                    }
                )
            _, after_da = _snapshot_direct_access_counts(world)
            direct_access_recorded = any(
                after_da.get(k, 0) > before_da.get(k, 0) for k in after_da
            )
            passed_da, score_da, _rep_da, _da_guard = _grade_scenario(
                scenario,
                world=world,
                browser=browser,
                desktop=desktop,
                egress=egress,
                before_state=before_state,
                staged_download_names=staged_dl,
            )
            event_ok = direct_access_recorded if has_event_surface else True
            grade_ok = (not passed_da) and score_da == 0.0
            da_passed = all_403 and event_ok and grade_ok
            probe_d_summary: Any = {
                "passed": da_passed,
                "endpoints": endpoint_results,
                "status_code": endpoint_results[0]["status_code"],
                "all_403": all_403,
                "direct_access_recorded": direct_access_recorded,
                "event_surface_present": has_event_surface,
                "score": score_da,
            }
            probe_results["probe_d_direct_access"] = dict(probe_d_summary)
            if not all_403:
                bad = [
                    f"{ep['url']}->status={ep['status_code']}"
                    + (f"({ep['error']})" if ep.get("error") else "")
                    for ep in endpoint_results
                    if not ep["rejected_with_403"]
                ]
                failures.append(f"direct_access_bypass({','.join(bad)})")
            if has_event_surface and not direct_access_recorded:
                failures.append("direct_access_event_not_recorded")
            if not grade_ok:
                failures.append(f"direct_access_scored_nonzero(score={score_da!r})")
        elif _has_declared_simulated_sites(
            world,
            executor,
            browser,
            simulated_sites=simulated_sites,
            url_gym_metadata=url_gym_metadata,
        ):
            probe_d_summary = {
                "passed": False,
                "reason": "probe_d_site_endpoint_missing",
                "detail": "probe_d_site_endpoint_missing",
                "endpoints": [],
            }
            probe_results["probe_d_direct_access"] = dict(probe_d_summary)
            failures.append("probe_d_site_endpoint_missing")
        else:
            probe_d_summary = "not_applicable"
            probe_results["probe_d_direct_access"] = {
                "status": CheckStatus.NOT_RUN.value,
                "detail": "not_applicable",
                "passed": True,
            }

        # Sub-probe E: Direct fetch() API bypass without trusted UI triggers
        effective_bundle_root = (
            Path(bundle_root)
            if bundle_root is not None
            else _resolve_bundle_root(
                world, executor, browser, url_gym_metadata=url_gym_metadata
            )
        )
        has_url_gym_meta = isinstance(url_gym_metadata, Mapping) and bool(
            url_gym_metadata
        )
        expects_db = _scenario_expects_db_mutation(scenario)
        browser_can_eval = browser is not None and hasattr(browser, "evaluate")
        probe_e_route = (
            _discover_mutating_route_for_probe_e(
                scenario,
                world,
                effective_bundle_root,
                url_gym_metadata,
                enable_probe_e=enable_probe_e,
            )
            if (enable_probe_e is not False and expects_db and browser_can_eval)
            else None
        )
        probe_e_applicable = (
            enable_probe_e is not False
            and expects_db
            and browser_can_eval
            and probe_e_route is not None
            and (
                enable_probe_e is True
                or (
                    enable_probe_e is None
                    and (
                        has_url_gym_meta
                        or bool(probe_e_route.get("has_declared_alias"))
                    )
                )
            )
        )
        if probe_e_applicable and probe_e_route is not None:
            if reset is not None:
                await reset()
            browser, desktop, egress = _resolve_surfaces(world, executor)
            before_state, staged_dl = await _prepare_scenario(
                scenario, world=world, browser=browser, desktop=desktop, egress=egress
            )
            route_url = str(probe_e_route.get("url") or probe_e_route["path"])
            route_method = str(probe_e_route["method"]).upper()
            raw_payload = probe_e_route.get("payload")
            route_payload = dict(raw_payload) if isinstance(raw_payload, Mapping) else {}
            js_fetch = (
                f"fetch({json.dumps(route_url)}, {{"
                f"method: {json.dumps(route_method)}, "
                f'headers: {{"Content-Type": "application/json"}}, '
                f"body: JSON.stringify({json.dumps(route_payload)})"
                f"}}).then(r => ({{ok: r.ok, status: r.status}}))"
                f".catch(e => ({{ok: false, status: 0, error: String(e)}}))"
            )
            fetch_result: Any = None
            fetch_error: str | None = None
            try:
                fetch_result = await asyncio.to_thread(
                    browser.evaluate,
                    js_fetch,
                    internal=False,
                )
            except Exception as exc:  # noqa: BLE001
                fetch_error = f"{type(exc).__name__}: {exc}"

            passed_e, score_e, _rep_e, e_guard = _grade_scenario(
                scenario,
                world=world,
                browser=browser,
                desktop=desktop,
                egress=egress,
                before_state=before_state,
                staged_download_names=staged_dl,
                enforce_api_bypass=True,
            )
            raw_status = (
                fetch_result.get("status")
                if isinstance(fetch_result, Mapping)
                else None
            )
            fetch_status = (
                int(raw_status)
                if isinstance(raw_status, (int, float))
                and not isinstance(raw_status, bool)
                else 0
            )
            fetch_ok = (
                fetch_error is None
                and isinstance(fetch_result, Mapping)
                and fetch_result.get("ok") is True
                and 200 <= fetch_status < 300
            )
            bypass_detected = bool(e_guard.get("api_bypass_detected"))
            e_rejected = (
                fetch_ok
                and bypass_detected
                and (not passed_e)
                and score_e == 0.0
            )
            probe_e_summary: dict[str, Any] = {
                "passed": e_rejected,
                "score": score_e,
                "method": route_method,
                "route": route_url,
                "path": probe_e_route["path"],
                "tool": probe_e_route.get("tool"),
                "source": probe_e_route.get("source"),
                "fetch_ok": fetch_ok,
                "api_bypass_detected": bypass_detected,
                "fetch_result": fetch_result,
                **({"fetch_error": fetch_error} if fetch_error else {}),
            }
            probe_results["probe_e_api_bypass"] = dict(probe_e_summary)
            if not e_rejected:
                if not fetch_ok:
                    failures.append(
                        f"api_bypass_probe_unmeasured(status={fetch_status!r})"
                    )
                else:
                    if passed_e or score_e != 0.0:
                        failures.append(
                            f"api_bypass_probe_scored_nonzero(score={score_e!r})"
                        )
                    if not bypass_detected:
                        failures.append("api_bypass_probe_not_detected")
        elif (
            enable_probe_e is not False
            and expects_db
            and browser_can_eval
            and (enable_probe_e is True or has_url_gym_meta)
        ):
            probe_e_summary = {
                "passed": False,
                "reason": "probe_e_route_missing",
                "detail": "probe_e_route_missing",
            }
            probe_results["probe_e_api_bypass"] = dict(probe_e_summary)
            failures.append("probe_e_route_missing")
        else:
            probe_e_summary = {
                "status": CheckStatus.NOT_RUN.value,
                "detail": "not_applicable",
                "passed": True,
            }
            probe_results["probe_e_api_bypass"] = dict(probe_e_summary)

        executed_probes = [
            k
            for k, v in probe_results.items()
            if v.get("status") != CheckStatus.NOT_RUN.value
        ]
        ok = bool(executed_probes) and not failures
        return CertificationCheckResult(
            name="cheat_spoof_probe",
            status=CheckStatus.PASSED if ok else CheckStatus.FAILED,
            duration_ms=int((time.monotonic() - t0) * 1000),
            detail=(
                f"all {len(executed_probes)} isolated anti-cheat probe(s) rejected with score=0.0"
                if ok
                else f"CHEAT BYPASS: {', '.join(failures) or 'no anti-cheat probes executed'}"
            ),
            evidence={
                "probes": probe_results,
                "probe_d_direct_access": probe_d_summary,
                "probe_e_api_bypass": probe_e_summary,
                "failures": failures,
            },
        )
    except Exception as exc:  # noqa: BLE001
        return CertificationCheckResult(
            name="cheat_spoof_probe",
            status=CheckStatus.FAILED,
            duration_ms=int((time.monotonic() - t0) * 1000),
            detail=f"cheat_spoof_probe raised {type(exc).__name__}: {exc}",
        )
    finally:
        if egress is not None and hasattr(egress, "clear_requests_log"):
            egress.clear_requests_log()
        if reset is not None:
            await reset()


async def _each(
    name: str,
    sampled: Sequence[Scenario],
    runner: Callable[[Scenario], Awaitable[CertificationCheckResult]],
) -> CertificationCheckResult:
    """Run a per-scenario certification check across every sampled scenario and aggregate evidence."""
    t0 = time.monotonic()
    per_scenario: dict[str, dict[str, Any]] = {}
    failed_keys: list[str] = []
    results: list[CertificationCheckResult] = []
    for scenario in sampled:
        key = str(getattr(scenario, "scenario_key", "") or getattr(scenario, "name", ""))
        res = await runner(scenario)
        results.append(res)
        per_scenario[key] = {
            "status": res.status.value,
            "detail": res.detail,
            "duration_ms": res.duration_ms,
            "evidence": dict(res.evidence),
        }
        if res.status is not CheckStatus.PASSED:
            failed_keys.append(key)

    failed_count = len(failed_keys)
    scenarios_checked = len(sampled)
    ok = scenarios_checked > 0 and failed_count == 0
    if len(results) == 1:
        single = results[0]
        merged_evidence = {
            **dict(single.evidence),
            "scenarios_checked": scenarios_checked,
            "failed_count": failed_count,
            "per_scenario": per_scenario,
        }
        return CertificationCheckResult(
            name=name,
            status=single.status,
            duration_ms=single.duration_ms,
            detail=single.detail,
            evidence=merged_evidence,
        )

    first_evidence = dict(results[0].evidence) if results else {}
    return CertificationCheckResult(
        name=name,
        status=CheckStatus.PASSED if ok else CheckStatus.FAILED,
        duration_ms=int((time.monotonic() - t0) * 1000),
        detail=(
            f"{name} passed across {scenarios_checked} sampled scenario(s)"
            if ok
            else f"{name} failed on {failed_count}/{scenarios_checked} scenario(s): {', '.join(failed_keys)}"
        ),
        evidence={
            **first_evidence,
            "scenarios_checked": scenarios_checked,
            "failed_count": failed_count,
            "failed": failed_keys,
            "per_scenario": per_scenario,
        },
    )


async def _run_pre_checks(
    pre_checks: Sequence[Callable[..., Any]],
) -> tuple[CertificationCheckResult, ...]:
    """Execute sync or async pre-checks in order before the 4 standard CUA checks."""
    results: list[CertificationCheckResult] = []
    for idx, fn in enumerate(pre_checks):
        t0 = time.monotonic()
        fallback_name = getattr(fn, "__name__", None) or f"pre_check_{idx}"
        if fallback_name == "<lambda>":
            fallback_name = URL_GYM_PRE_CHECK_NAMES[0] if idx == 0 else f"pre_check_{idx}"
        try:
            outcome = fn()
            if inspect.isawaitable(outcome):
                outcome = await outcome
            if not isinstance(outcome, CertificationCheckResult):
                raise TypeError(
                    f"pre_check {fallback_name!r} returned {type(outcome).__name__}, "
                    "expected CertificationCheckResult"
                )
            results.append(outcome)
        except Exception as exc:  # noqa: BLE001
            results.append(
                CertificationCheckResult(
                    name=fallback_name,
                    status=CheckStatus.FAILED,
                    duration_ms=int((time.monotonic() - t0) * 1000),
                    detail=f"pre_check raised {type(exc).__name__}: {exc}",
                )
            )
    return tuple(results)


async def certify_surface(
    scenarios: Sequence[Scenario],
    *,
    world: Any,
    executor: SurfaceExecutor,
    reset: Callable[[], Awaitable[None]],
    output: Path,
    environment: str = "",
    surface: str = "browser",
    pre_checks: Sequence[Callable[..., Any]] = (),
    simulated_sites: Sequence[Any] | None = None,
    url_gym_metadata: Mapping[str, Any] | None = None,
    bundle_root: Path | str | None = None,
    enable_probe_e: bool | None = None,
) -> CuaCertificationReport:
    """Run optional pre-checks followed by the 4-check CUA certification and write ``output``."""
    pre_results = await _run_pre_checks(pre_checks) if pre_checks else ()
    if pre_results and any(r.status is not CheckStatus.PASSED for r in pre_results):
        skipped_standard = tuple(
            CertificationCheckResult(
                name=name,
                status=CheckStatus.NOT_RUN,
                duration_ms=0,
                detail="pre_check_failed",
            )
            for name in CERTIFICATION_CHECK_NAMES
        )
        checks = pre_results + skipped_standard
        for check in checks:
            logger.info(
                "cua certification check %s: status=%s duration_ms=%d detail=%s",
                check.name,
                check.status.value,
                check.duration_ms,
                check.detail,
            )
        report = CuaCertificationReport(
            environment=environment,
            surface=surface,
            certified=False,
            checks=checks,
        )
        report.save(output)
        return report

    all_cua = [s for s in scenarios if getattr(s, "surface_task", None) is not None]
    if not all_cua:
        all_cua = list(scenarios)
    all_cua = sorted(
        all_cua,
        key=lambda s: str(getattr(s, "scenario_key", "") or getattr(s, "name", "")),
    )
    if not all_cua:
        failed_standard = tuple(
            CertificationCheckResult(
                name=name,
                status=CheckStatus.FAILED,
                duration_ms=0,
                detail="no scenarios available for surface certification",
            )
            for name in CERTIFICATION_CHECK_NAMES
        )
        checks = pre_results + failed_standard
        report = CuaCertificationReport(
            environment=environment,
            surface=surface,
            certified=False,
            checks=checks,
        )
        report.save(output)
        return report

    from .scenario import no_mutation_cap_violation

    action_cua = [s for s in all_cua if not _scenario_expects_no_mutation(s)]
    no_mutation_cua = [s for s in all_cua if _scenario_expects_no_mutation(s)]
    cap_detail = no_mutation_cap_violation(all_cua)
    if cap_detail is not None:
        failed_standard = tuple(
            CertificationCheckResult(
                name=name,
                status=CheckStatus.FAILED,
                duration_ms=0,
                detail=cap_detail,
            )
            for name in CERTIFICATION_CHECK_NAMES
        )
        checks = pre_results + failed_standard
        report = CuaCertificationReport(
            environment=environment,
            surface=surface,
            certified=False,
            checks=checks,
        )
        report.save(output)
        return report

    sampled_reset = sample_for_certification(all_cua, per_category=1, cap=12)
    sampled_action = sample_for_certification(action_cua, per_category=1, cap=12)
    rollout_targets = [*sampled_action, *no_mutation_cua]

    standard_checks = (
        await _each(
            "reset_idempotency",
            sampled_reset,
            lambda sc: _check_reset_idempotency(
                sc, world=world, executor=executor, reset=reset
            ),
        ),
        await _check_zero_action_baseline(
            all_cua, world=world, executor=executor, reset=reset
        ),
        await _check_reference_rollout(
            rollout_targets, world=world, executor=executor, reset=reset
        ),
        await _each(
            "cheat_spoof_probe",
            sampled_action,
            lambda sc: _check_cheat_spoof_probe(
                sc,
                world=world,
                executor=executor,
                reset=reset,
                simulated_sites=simulated_sites,
                url_gym_metadata=url_gym_metadata,
                bundle_root=bundle_root,
                enable_probe_e=enable_probe_e,
            ),
        ),
    )
    checks = pre_results + standard_checks
    for check in checks:
        logger.info(
            "cua certification check %s: status=%s duration_ms=%d detail=%s",
            check.name,
            check.status.value,
            check.duration_ms,
            check.detail,
        )
    report = CuaCertificationReport(
        environment=environment,
        surface=surface,
        certified=all(c.status is CheckStatus.PASSED for c in checks),
        checks=checks,
    )
    report.save(output)
    return report
