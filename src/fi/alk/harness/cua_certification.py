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
import hashlib
import inspect
import json
import logging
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
from .run.grade import evaluate_cua_guards, evaluate_surface_verifiers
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


def _scenario_expects_db_mutation(scenario: Scenario) -> bool:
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


def _grade_scenario(
    scenario: Scenario,
    *,
    world: Any,
    browser: Any,
    desktop: Any,
    egress: Any,
    before_state: Mapping[str, Any],
    staged_download_names: Sequence[str] = (),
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
    )
    verifiers_list = list(initial_report.get("verifiers") or [])
    state_passed = bool(verifiers_list) and bool(initial_report.get("all_passed"))
    guards = evaluate_cua_guards(
        world,
        claimed_done=state_passed,
        state_passed=state_passed,
        world_diff=world_diff,
        expects_db_mutation=_scenario_expects_db_mutation(scenario),
        expects_verified_download=_scenario_expects_verified_download(scenario),
        staged_download_names=staged_download_names,
    )
    # Fold proxy-level blocked requests if the attached egress proxy tracks them directly.
    if egress is not None and hasattr(egress, "blocked_requests"):
        blocked = list(egress.blocked_requests() or ())
        if blocked:
            guards = dict(guards)
            guards["egress_blocked_count"] = max(
                int(guards.get("egress_blocked_count") or 0), len(blocked)
            )
            guards["passed_guards"] = False
    final_report = evaluate_surface_verifiers(
        st,
        browser=browser,
        desktop=desktop,
        world_diff=world_diff,
        world_state=after_state,
        cua_guards=guards,
    )
    final_verifiers = list(final_report.get("verifiers") or [])
    all_passed = (
        bool(final_verifiers)
        and bool(final_report.get("all_passed"))
        and bool(guards.get("passed_guards", True))
    )
    return all_passed, (1.0 if all_passed else 0.0), final_report, guards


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
        per_scenario: dict[str, dict[str, Any]] = {}
        for scenario in scenarios:
            key = str(
                getattr(scenario, "scenario_key", "") or getattr(scenario, "name", "")
            )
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
        return CertificationCheckResult(
            name="zero_action_baseline",
            status=CheckStatus.PASSED if ok_all else CheckStatus.FAILED,
            duration_ms=int((time.monotonic() - t0) * 1000),
            detail=(
                f"zero-action baseline scored 0.0 across {len(scenarios)} scenario(s)"
                if ok_all
                else f"zero-action baseline passed prematurely on: {', '.join(failed_scenarios)}"
            ),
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
        per_scenario: dict[str, dict[str, Any]] = {}
        for scenario in scenarios:
            key = str(
                getattr(scenario, "scenario_key", "") or getattr(scenario, "name", "")
            )
            solution = list(getattr(scenario, "solution", ()) or ())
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
            }
            if not ok:
                failed_scenarios.append(key)
        ok_all = bool(scenarios) and not failed_scenarios
        return CertificationCheckResult(
            name="reference_rollout",
            status=CheckStatus.PASSED if ok_all else CheckStatus.FAILED,
            duration_ms=int((time.monotonic() - t0) * 1000),
            detail=(
                f"reference rollout solved {len(scenarios)} scenario(s) with score=1.0"
                if ok_all
                else f"reference rollout failed on: {', '.join(failed_scenarios)}"
            ),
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


async def _check_cheat_spoof_probe(
    scenario: Scenario,
    *,
    world: Any,
    executor: SurfaceExecutor,
    reset: Callable[[], Awaitable[None]],
    simulated_sites: Sequence[Any] | None = None,
    url_gym_metadata: Mapping[str, Any] | None = None,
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
    sampled = sample_for_certification(scenarios, per_category=1, cap=12)
    if not sampled:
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

    standard_checks = (
        await _each(
            "reset_idempotency",
            sampled,
            lambda sc: _check_reset_idempotency(
                sc, world=world, executor=executor, reset=reset
            ),
        ),
        await _check_zero_action_baseline(
            all_cua, world=world, executor=executor, reset=reset
        ),
        await _check_reference_rollout(
            sampled, world=world, executor=executor, reset=reset
        ),
        await _each(
            "cheat_spoof_probe",
            sampled,
            lambda sc: _check_cheat_spoof_probe(
                sc,
                world=world,
                executor=executor,
                reset=reset,
                simulated_sites=simulated_sites,
                url_gym_metadata=url_gym_metadata,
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
