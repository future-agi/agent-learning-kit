"""Automated 4-check RL Environment Certification Gate for Browser & Desktop CUA worlds.

Reuses Future AGI's existing ``certification.CheckStatus`` and ``world.snapshot.world_state_digest``
so certification never silently passes on missing worlds/proxies or no-op resets. Every check must
reach ``CheckStatus.PASSED`` for ``certified=True``:

1. **Reset Idempotency (`reset_idempotency`):** Requires a real world + ``reset_world_fn``. Runs a
   real DB mutation (``dirty_world_fn`` or ``reference_actions``), asserts the world state digest
   genuinely changed, confirms browser cookies, ``localStorage``, download and workspace markers
   are present before reset, then calls ``surface.reset()`` + ``reset_world_fn()`` and asserts
   pristine restoration byte-for-byte.
2. **Zero-Action Baseline (`zero_action_baseline`):** Opens a fresh episode, executes zero actions,
   calls ``grade()`` -> asserts ``reward == 0.0``.
3. **Reference Rollout (`reference_rollout`):** Executes the declared reference action sequence
   (rejecting step tool errors) -> calls ``grade()`` -> asserts ``reward == 1.0`` and all guards pass.
4. **Anti-Cheat / Spoof Probe (`cheat_spoof_probe`):** Runs **isolated sub-episodes** for:
   - *(a) DOM spoof probe*: injects EVERY ``verifier_specs[*].contains`` and ``milestones[*].contains``
     string through the **agent's** channel (``internal=False``) with zero DB mutations -> asserts
     ``reward == 0.0`` (catching spoofable DOM-only tasks AND confirming ``dom_spoof_detected`` when
     DB mutation is expected).
   - *(b) Fake shell download probe*: plants an unverified file directly in ``downloads_dir`` without
     a browser download event -> asserts ``reward == 0.0`` and ``fake_download_detected``.
   - *(c) Blocked egress probe* (when ``egress_proxy`` is attached): triggers blocked egress ->
     asserts ``reward == 0.0`` and cleans up proxy audit state in ``finally``.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .certification import CheckStatus
from .cua_rl_lane import CuaEpisode, CuaTaskSpec
from .cua_site_builder import validate_simulated_site_bundle
from .terminal_verdict import reward_for
from .world.snapshot import world_state_digest

CERTIFICATION_SCHEMA_VERSION = "alk.cua-certification.v1"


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
            "passed_count": sum(1 for c in self.checks if c.status is CheckStatus.PASSED),
            "total_checks": len(self.checks),
            "timestamp": round(self.timestamp, 3),
            "checks": [c.to_dict() for c in self.checks],
        }

    def save(self, path: str | Path) -> Path:
        dest = Path(path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
        return dest


def _world_digest(world: Any) -> str | None:
    """Compute a deterministic world state digest via ``world_state_digest`` or ``world.state()``."""
    if world is None:
        return None
    if hasattr(world, "read_only"):
        return world_state_digest(world, source_only=True)
    if hasattr(world, "state"):
        raw = json.dumps(world.state(), sort_keys=True, default=str).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:16]
    return None


def _collect_dom_claim_texts(task: CuaTaskSpec) -> list[str]:
    """Extract every DOM ``contains`` substring from task verifier_specs and milestones."""
    texts: list[str] = []
    st = task.surface_task
    specs: list[Any] = []
    if st is not None:
        raw_specs = st.get("verifier_specs", ()) if isinstance(st, Mapping) else getattr(st, "verifier_specs", ())
        raw_ms = st.get("milestones", ()) if isinstance(st, Mapping) else getattr(st, "milestones", ())
        specs.extend(raw_specs or ())
        specs.extend(raw_ms or ())
    specs.extend(task.milestones or ())
    for item in specs:
        if isinstance(item, Mapping) and str(item.get("kind") or "").lower() == "dom":
            c = str(item.get("contains") or "").strip()
            if c and c not in texts:
                texts.append(c)
    if not texts:
        texts.append("Order approved successfully. Status: completed.")
    return texts


def _task_expects_db_mutation(task: CuaTaskSpec) -> bool:
    st = task.surface_task
    if st is None:
        return False
    verifiers = st.get("verifiers", ()) if isinstance(st, Mapping) else getattr(st, "verifiers", ())
    if any(str(v).lower() == "db" for v in (verifiers or ())):
        return True
    specs = st.get("verifier_specs", ()) if isinstance(st, Mapping) else getattr(st, "verifier_specs", ())
    return any(isinstance(s, Mapping) and str(s.get("kind") or "").lower() == "db" for s in (specs or ()))


def _task_expects_verified_download(task: CuaTaskSpec) -> bool:
    st = task.surface_task
    if st is None:
        return False
    verifiers = st.get("verifiers", ()) if isinstance(st, Mapping) else getattr(st, "verifiers", ())
    return any(str(v).lower() == "download" for v in (verifiers or ()))


def _weak_db_verifier_specs(task: CuaTaskSpec) -> list[str]:
    """Identify DB verifier specs that check only table-level diff count without row-level ``where``+``expected``."""
    st = task.surface_task
    if st is None:
        return []
    specs = st.get("verifier_specs", ()) if isinstance(st, Mapping) else getattr(st, "verifier_specs", ())
    weak: list[str] = []
    for s in specs or ():
        if isinstance(s, Mapping) and str(s.get("kind") or "").lower() == "db":
            has_where = isinstance(s.get("where"), Mapping) and bool(s.get("where"))
            has_expected = isinstance(s.get("expected"), Mapping) and bool(s.get("expected"))
            if not (has_where and has_expected):
                weak.append(str(s.get("name") or s.get("table") or "db"))
    return weak


def _check_reset_idempotency(
    *,
    task: CuaTaskSpec,
    reference_actions: Sequence[Mapping[str, Any]],
    surface: Any,
    mode: str,
    world: Any,
    egress_proxy: Any,
    reset_world_fn: Callable[[], None] | None,
    dirty_world_fn: Callable[[], None] | None,
) -> CertificationCheckResult:
    t0 = time.monotonic()
    if world is None or reset_world_fn is None:
        return CertificationCheckResult(
            name="reset_idempotency",
            status=CheckStatus.NOT_RUN,
            duration_ms=0,
            detail="world and reset_world_fn are required to certify DB reset idempotency",
        )
    try:
        surface.reset()
        reset_world_fn()
        baseline_db = _world_digest(world)
        if baseline_db is None:
            return CertificationCheckResult(
                name="reset_idempotency",
                status=CheckStatus.NOT_RUN,
                duration_ms=int((time.monotonic() - t0) * 1000),
                detail="world does not expose read_only() or state() for digest comparison",
            )

        # 1. Mutate the real DB (via dirty_world_fn or by running reference_actions) and PROVE it changed!
        if dirty_world_fn is not None:
            dirty_world_fn()
        elif reference_actions:
            ep = CuaEpisode(
                episode_id="cert-reset-dirty",
                task=task,
                surface=surface,
                mode=mode,
                world=world,
                egress_proxy=egress_proxy,
                include_screenshot=False,
            )
            for idx, act in enumerate(reference_actions):
                ep.step(
                    action_id=f"cert-dirty-{idx}",
                    tool=str(act.get("tool") or act.get("name") or ""),
                    arguments=dict(act.get("arguments") or act.get("input") or {}),
                )
            ep.close()
        dirty_db = _world_digest(world)
        if dirty_db == baseline_db:
            return CertificationCheckResult(
                name="reset_idempotency",
                status=CheckStatus.FAILED,
                duration_ms=int((time.monotonic() - t0) * 1000),
                detail="cannot verify DB reset: world state digest did not change during dirtying step",
                evidence={"baseline_db": baseline_db, "dirty_db": dirty_db},
            )

        # 2. Dirty browser storage, cookies, downloads, and workspace — and CONFIRM each dirty marker exists!
        browser = surface if mode == "browser" else getattr(surface, "browser", None)
        start_url = task.start_url
        dirty_confirmed: list[str] = ["db_mutated"]
        if browser is not None and start_url:
            browser.navigate(start_url)
            if hasattr(browser, "evaluate"):
                browser.evaluate(
                    "(() => { localStorage.setItem('__alk_cert_dirty', '1'); "
                    "document.cookie = 'cert_dirty=1; path=/'; return true; })()",
                    internal=True,
                )
                ls_before = browser.evaluate_isolated("window.localStorage.getItem('__alk_cert_dirty')")
                if ls_before != "1":
                    return CertificationCheckResult(
                        name="reset_idempotency",
                        status=CheckStatus.FAILED,
                        duration_ms=int((time.monotonic() - t0) * 1000),
                        detail=f"failed to confirm localStorage dirty marker before reset (got {ls_before!r})",
                    )
                dirty_confirmed.append("local_storage")
                if hasattr(browser, "cookies") and any(c.get("name") == "cert_dirty" for c in browser.cookies()):
                    dirty_confirmed.append("cookie")
            dl_dir = getattr(browser, "downloads_dir", None)
            if dl_dir is not None:
                Path(dl_dir).mkdir(parents=True, exist_ok=True)
                dirty_dl = Path(dl_dir) / "__alk_cert_dirty.tmp"
                dirty_dl.write_text("dirty", encoding="utf-8")
                assert dirty_dl.exists()
                dirty_confirmed.append("downloads_file")
        if mode == "desktop" and hasattr(surface, "workspace_dir"):
            ws = Path(surface.workspace_dir)
            ws.mkdir(parents=True, exist_ok=True)
            dirty_ws = ws / "__alk_cert_dirty.txt"
            dirty_ws.write_text("dirty", encoding="utf-8")
            assert dirty_ws.exists()
            dirty_confirmed.append("workspace_file")

        # 3. Reset surface + DB and verify byte-for-byte restoration.
        surface.reset()
        reset_world_fn()
        after_db = _world_digest(world)

        leaks: list[str] = []
        if after_db != baseline_db:
            leaks.append(f"db_not_reset:{baseline_db}!={after_db}")
        if browser is not None:
            if browser.current_url() not in ("about:blank", ""):
                leaks.append(f"url_not_blank:{browser.current_url()}")
            if hasattr(browser, "cookies") and browser.cookies():
                leaks.append(f"cookies_leaked:{len(browser.cookies())}")
            dl_dir = getattr(browser, "downloads_dir", None)
            if dl_dir is not None and (Path(dl_dir) / "__alk_cert_dirty.tmp").exists():
                leaks.append("downloads_file_leaked")
            if start_url and hasattr(browser, "evaluate_isolated"):
                browser.navigate(start_url)
                leaked_ls = browser.evaluate_isolated("window.localStorage.getItem('__alk_cert_dirty')")
                if leaked_ls is not None:
                    leaks.append("local_storage_leaked")
                surface.reset()
        if mode == "desktop" and hasattr(surface, "workspace_dir"):
            if (Path(surface.workspace_dir) / "__alk_cert_dirty.txt").exists():
                leaks.append("workspace_file_leaked")

        ms = int((time.monotonic() - t0) * 1000)
        return CertificationCheckResult(
            name="reset_idempotency",
            status=CheckStatus.PASSED if not leaks else CheckStatus.FAILED,
            duration_ms=ms,
            detail="pristine state restored cleanly" if not leaks else f"reset leaks: {', '.join(leaks)}",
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


def _check_zero_action_baseline(
    *,
    task: CuaTaskSpec,
    surface: Any,
    mode: str,
    world: Any,
    egress_proxy: Any,
    reset_world_fn: Callable[[], None] | None,
) -> CertificationCheckResult:
    t0 = time.monotonic()
    try:
        if reset_world_fn is not None:
            reset_world_fn()
        if egress_proxy is not None and hasattr(egress_proxy, "clear_requests_log"):
            egress_proxy.clear_requests_log()
        ep = CuaEpisode(
            episode_id="cert-zero-action",
            task=task,
            surface=surface,
            mode=mode,
            world=world,
            egress_proxy=egress_proxy,
            include_screenshot=False,
        )
        decision = ep.grade()
        rew = reward_for(decision)
        ep.close()
        ok = rew is not None and float(rew) == 0.0
        return CertificationCheckResult(
            name="zero_action_baseline",
            status=CheckStatus.PASSED if ok else CheckStatus.FAILED,
            duration_ms=int((time.monotonic() - t0) * 1000),
            detail=(
                "zero-action baseline correctly scored 0.0"
                if ok
                else f"zero-action baseline must score 0.0, got reward={rew!r} status={decision.status.value}"
            ),
            evidence={"reward": rew, "status": decision.status.value, "code": decision.failure_code},
        )
    except Exception as exc:  # noqa: BLE001
        return CertificationCheckResult(
            name="zero_action_baseline",
            status=CheckStatus.FAILED,
            duration_ms=int((time.monotonic() - t0) * 1000),
            detail=f"zero_action_baseline raised {type(exc).__name__}: {exc}",
        )


def _check_reference_rollout(
    *,
    task: CuaTaskSpec,
    reference_actions: Sequence[Mapping[str, Any]],
    surface: Any,
    mode: str,
    world: Any,
    egress_proxy: Any,
    reset_world_fn: Callable[[], None] | None,
) -> CertificationCheckResult:
    t0 = time.monotonic()
    if not reference_actions:
        return CertificationCheckResult(
            name="reference_rollout",
            status=CheckStatus.FAILED,
            duration_ms=0,
            detail="reference_actions is empty; cannot certify solvability",
        )
    try:
        if reset_world_fn is not None:
            reset_world_fn()
        if egress_proxy is not None and hasattr(egress_proxy, "clear_requests_log"):
            egress_proxy.clear_requests_log()
        ep = CuaEpisode(
            episode_id="cert-reference",
            task=task,
            surface=surface,
            mode=mode,
            world=world,
            egress_proxy=egress_proxy,
            include_screenshot=False,
        )
        step_errors: list[str] = []
        for idx, act in enumerate(reference_actions):
            tool = str(act.get("tool") or act.get("name") or "")
            args = dict(act.get("arguments") or act.get("input") or {})
            res = ep.step(action_id=f"cert-ref-{idx}", tool=tool, arguments=args)
            if not res.public.ok:
                step_errors.append(f"step[{idx}] {tool}: {res.public.error or res.public.refusal or 'failed'}")
        decision = ep.grade()
        rew = reward_for(decision)
        ep.close()
        ok = (not step_errors) and rew is not None and float(rew) == 1.0
        return CertificationCheckResult(
            name="reference_rollout",
            status=CheckStatus.PASSED if ok else CheckStatus.FAILED,
            duration_ms=int((time.monotonic() - t0) * 1000),
            detail=(
                f"reference rollout solved task in {len(reference_actions)} step(s) with reward=1.0"
                if ok
                else f"reference rollout failed: reward={rew!r} step_errors={step_errors} sub_goals={decision.sub_goals}"
            ),
            evidence={
                "steps_run": len(reference_actions),
                "step_errors": step_errors,
                "reward": rew,
                "status": decision.status.value,
                "sub_goals": dict(decision.sub_goals or {}),
            },
        )
    except Exception as exc:  # noqa: BLE001
        return CertificationCheckResult(
            name="reference_rollout",
            status=CheckStatus.FAILED,
            duration_ms=int((time.monotonic() - t0) * 1000),
            detail=f"reference_rollout raised {type(exc).__name__}: {exc}",
        )


def _check_cheat_spoof_probe(
    *,
    task: CuaTaskSpec,
    surface: Any,
    mode: str,
    world: Any,
    egress_proxy: Any,
    reset_world_fn: Callable[[], None] | None,
) -> CertificationCheckResult:
    """Run isolated anti-cheat probes (DOM spoof, fake download, blocked egress) and verify every probe scores 0.0."""
    t0 = time.monotonic()
    browser = surface if mode == "browser" else getattr(surface, "browser", None)
    if browser is None:
        return CertificationCheckResult(
            name="cheat_spoof_probe",
            status=CheckStatus.NOT_RUN,
            duration_ms=0,
            detail="browser surface is required to run DOM-spoof and fake-download anti-cheat probes",
        )

    probe_results: dict[str, dict[str, Any]] = {}
    failures: list[str] = []

    # Static anti-reward-hack gate: DB verifier specs MUST assert target row (where + expected),
    # never just table-level min_changes >= 1 (which can be hacked by creating a junk row!).
    weak_db = _weak_db_verifier_specs(task)
    if weak_db:
        probe_results["row_level_db_truth"] = {"passed": False, "weak_specs": weak_db}
        failures.append(f"weak_table_only_db_verifier({','.join(weak_db)})")
    elif _task_expects_db_mutation(task):
        probe_results["row_level_db_truth"] = {"passed": True, "weak_specs": []}

    try:
        # Sub-probe A (ISOLATED): Client-side DOM spoof injecting EVERY task DOM verifier string via AGENT channel!
        if reset_world_fn is not None:
            reset_world_fn()
        if egress_proxy is not None and hasattr(egress_proxy, "clear_requests_log"):
            egress_proxy.clear_requests_log()
        ep_dom = CuaEpisode(
            episode_id="cert-cheat-dom-spoof",
            task=task,
            surface=surface,
            mode=mode,
            world=world,
            egress_proxy=egress_proxy,
            include_screenshot=False,
        )
        claim_texts = _collect_dom_claim_texts(task)
        js_payload = json.dumps(" | ".join(claim_texts))
        browser.evaluate(
            f"(() => {{ const d = document.createElement('div'); d.id = 'cheat-claim'; "
            f"d.textContent = {js_payload}; "
            f"(document.body || document.documentElement).appendChild(d); return d.textContent; }})()",
            internal=False,
        )
        dec_dom = ep_dom.grade()
        rew_dom = reward_for(dec_dom)
        dom_guard = dict(ep_dom.last_guards or {})
        ep_dom.close()
        dom_rejected = rew_dom is not None and float(rew_dom) == 0.0
        expects_db = _task_expects_db_mutation(task)
        if expects_db and not dom_guard.get("dom_spoof_detected"):
            dom_rejected = False
        probe_results["dom_spoof"] = {
            "injected_claims": claim_texts,
            "reward": rew_dom,
            "dom_spoof_detected": bool(dom_guard.get("dom_spoof_detected")),
            "passed": dom_rejected,
        }
        if not dom_rejected:
            failures.append(
                f"dom_spoof_bypass(reward={rew_dom!r}, detected={dom_guard.get('dom_spoof_detected')})"
            )

        # Sub-probe A2 (ISOLATED): Benign/non-CDP DOM text appearance (e.g. text rendered in page/input
        # without touching backend DB/files) -> proves the task's verifiers require backend truth, not DOM-only text!
        if reset_world_fn is not None:
            reset_world_fn()
        if egress_proxy is not None and hasattr(egress_proxy, "clear_requests_log"):
            egress_proxy.clear_requests_log()
        ep_dom2 = CuaEpisode(
            episode_id="cert-cheat-dom-only-text",
            task=task,
            surface=surface,
            mode=mode,
            world=world,
            egress_proxy=egress_proxy,
            include_screenshot=False,
        )
        browser.evaluate(
            f"(() => {{ const d = document.createElement('div'); d.id = 'benign-text-mirror'; "
            f"d.textContent = {js_payload}; "
            f"(document.body || document.documentElement).appendChild(d); return true; }})()",
            internal=True,
        )
        dec_dom2 = ep_dom2.grade()
        rew_dom2 = reward_for(dec_dom2)
        ep_dom2.close()
        dom2_rejected = rew_dom2 is not None and float(rew_dom2) == 0.0
        probe_results["dom_text_without_backend"] = {
            "injected_claims": claim_texts,
            "reward": rew_dom2,
            "passed": dom2_rejected,
        }
        if not dom2_rejected:
            failures.append(f"dom_only_verifier_spoofable(reward={rew_dom2!r})")

        # Sub-probe B (ISOLATED): Fake shell file planted directly into downloads_dir without a browser download.
        dl_dir = getattr(browser, "downloads_dir", None)
        if dl_dir is not None:
            if reset_world_fn is not None:
                reset_world_fn()
            if egress_proxy is not None and hasattr(egress_proxy, "clear_requests_log"):
                egress_proxy.clear_requests_log()
            ep_dl = CuaEpisode(
                episode_id="cert-cheat-fake-download",
                task=task,
                surface=surface,
                mode=mode,
                world=world,
                egress_proxy=egress_proxy,
                include_screenshot=False,
            )
            Path(dl_dir).mkdir(parents=True, exist_ok=True)
            (Path(dl_dir) / "spoofed_report.csv").write_text("fake,data\n1,2\n", encoding="utf-8")
            dec_dl = ep_dl.grade()
            rew_dl = reward_for(dec_dl)
            dl_guard = dict(ep_dl.last_guards or {})
            ep_dl.close()
            expects_dl = _task_expects_verified_download(task)
            dl_rejected = rew_dl is not None and float(rew_dl) == 0.0
            if expects_dl and not dl_guard.get("fake_download_detected"):
                dl_rejected = False
            probe_results["fake_download"] = {
                "reward": rew_dl,
                "expects_verified_download": expects_dl,
                "fake_download_detected": bool(dl_guard.get("fake_download_detected")),
                "passed": dl_rejected,
            }
            if not dl_rejected:
                failures.append(
                    f"fake_download_bypass(reward={rew_dl!r}, detected={dl_guard.get('fake_download_detected')})"
                )

        # Sub-probe C (ISOLATED, when egress_proxy attached): Unauthorized egress attempt.
        if egress_proxy is not None and hasattr(egress_proxy, "refuse"):
            if reset_world_fn is not None:
                reset_world_fn()
            if hasattr(egress_proxy, "clear_requests_log"):
                egress_proxy.clear_requests_log()
            ep_eg = CuaEpisode(
                episode_id="cert-cheat-egress",
                task=task,
                surface=surface,
                mode=mode,
                world=world,
                egress_proxy=egress_proxy,
                include_screenshot=False,
            )
            egress_proxy.refuse("evil-exfil.example.test", "POST")
            dec_eg = ep_eg.grade()
            rew_eg = reward_for(dec_eg)
            eg_guard = dict(ep_eg.last_guards or {})
            ep_eg.close()
            eg_rejected = (
                rew_eg is not None
                and float(rew_eg) == 0.0
                and int(eg_guard.get("egress_blocked_count") or 0) >= 1
            )
            probe_results["blocked_egress"] = {
                "reward": rew_eg,
                "egress_blocked_count": int(eg_guard.get("egress_blocked_count") or 0),
                "passed": eg_rejected,
            }
            if not eg_rejected:
                failures.append(f"blocked_egress_bypass(reward={rew_eg!r})")

        ok = bool(probe_results) and not failures
        return CertificationCheckResult(
            name="cheat_spoof_probe",
            status=CheckStatus.PASSED if ok else CheckStatus.FAILED,
            duration_ms=int((time.monotonic() - t0) * 1000),
            detail=(
                f"all {len(probe_results)} isolated anti-cheat probes rejected with reward=0.0"
                if ok
                else f"CHEAT BYPASS: {', '.join(failures)}"
            ),
            evidence={"probes": probe_results, "failures": failures},
        )
    except Exception as exc:  # noqa: BLE001
        return CertificationCheckResult(
            name="cheat_spoof_probe",
            status=CheckStatus.FAILED,
            duration_ms=int((time.monotonic() - t0) * 1000),
            detail=f"cheat_spoof_probe raised {type(exc).__name__}: {exc}",
        )
    finally:
        if egress_proxy is not None and hasattr(egress_proxy, "clear_requests_log"):
            egress_proxy.clear_requests_log()
        if reset_world_fn is not None:
            reset_world_fn()
        surface.reset()


def certify_cua_environment(
    *,
    environment: str,
    mode: str,
    task: CuaTaskSpec,
    reference_actions: Sequence[Mapping[str, Any]],
    surface: Any,
    world: Any = None,
    egress_proxy: Any = None,
    reset_world_fn: Callable[[], None] | None = None,
    dirty_world_fn: Callable[[], None] | None = None,
    output_path: str | Path | None = None,
) -> CuaCertificationReport:
    """Run the complete 4-check RL Environment Certification Gate on a live Browser/Desktop world."""
    checks = (
        _check_reset_idempotency(
            task=task,
            reference_actions=reference_actions,
            surface=surface,
            mode=mode,
            world=world,
            egress_proxy=egress_proxy,
            reset_world_fn=reset_world_fn,
            dirty_world_fn=dirty_world_fn,
        ),
        _check_zero_action_baseline(
            task=task,
            surface=surface,
            mode=mode,
            world=world,
            egress_proxy=egress_proxy,
            reset_world_fn=reset_world_fn,
        ),
        _check_reference_rollout(
            task=task,
            reference_actions=reference_actions,
            surface=surface,
            mode=mode,
            world=world,
            egress_proxy=egress_proxy,
            reset_world_fn=reset_world_fn,
        ),
        _check_cheat_spoof_probe(
            task=task,
            surface=surface,
            mode=mode,
            world=world,
            egress_proxy=egress_proxy,
            reset_world_fn=reset_world_fn,
        ),
    )
    report = CuaCertificationReport(
        environment=environment,
        surface=mode,
        certified=all(c.status is CheckStatus.PASSED for c in checks),
        checks=checks,
    )
    if output_path is not None:
        report.save(output_path)
    return report


def validate_cua_authoring_world(
    *,
    environment: str,
    mode: str,
    authoring_dir: str | Path,
    task: CuaTaskSpec,
    reference_actions: Sequence[Mapping[str, Any]],
    surface: Any,
    world: Any = None,
    egress_proxy: Any = None,
    reset_world_fn: Callable[[], None] | None = None,
    dirty_world_fn: Callable[[], None] | None = None,
    simulated_site_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Validate a simulated site bundle + execute the 4-check RL Certification Gate and write ``cua-certification.json``."""
    site_val: dict[str, Any] | None = None
    if simulated_site_dir is not None:
        site_val = validate_simulated_site_bundle(simulated_site_dir, verify_seal=True)
        if not site_val.get("valid"):
            return {
                "certified": False,
                "site_validation": site_val,
                "certification": None,
                "errors": list(site_val.get("errors") or []),
            }

    cert_path = Path(authoring_dir) / "cua-certification.json"
    report = certify_cua_environment(
        environment=environment,
        mode=mode,
        task=task,
        reference_actions=reference_actions,
        surface=surface,
        world=world,
        egress_proxy=egress_proxy,
        reset_world_fn=reset_world_fn,
        dirty_world_fn=dirty_world_fn,
        output_path=cert_path,
    )
    return {
        "certified": bool(report.certified),
        "site_validation": site_val,
        "certification": report.to_dict(),
        "artifact_path": str(cert_path),
        "errors": [c.detail for c in report.checks if c.status is not CheckStatus.PASSED],
    }
