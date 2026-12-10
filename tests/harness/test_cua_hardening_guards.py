"""Fast deterministic tests for WS-B: Browser evidence, CUA guards, and certification alignment.

Covers Master Plan Classes 2a, 2b, 2c, 4b, 7a, and 7b without launching Chromium, Docker, or
network services.
"""

from __future__ import annotations

import asyncio
import copy
import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk.harness import browser_door
from fi.alk.harness import hosted_scheduler as hs
from fi.alk.harness.browser_door import (
    HARNESS,
    BrowserSession,
    CdpProxy,
    _compact_cdp_params,
    _is_benign_highlight_overlay_js,
)
from fi.alk.harness.certification import CheckStatus
from fi.alk.harness.cua_certification import (
    _check_cheat_spoof_probe,
    certify_surface,
)
from fi.alk.harness.run.grade import (
    claims_completion,
    evaluate_cua_guards,
    evaluate_surface_verifiers,
    scenario_expects_state_change,
)
from fi.alk.harness.scenario import Persona, Scenario, Step, SurfaceTask
from fi.alk.harness.visual_evidence import VisualRecorder
from fi.alk.harness.world_door import AGENT, SurfaceExecutor

# ---------------------------------------------------------------------------
# Vendored framework overlay fixtures (with source library versions)
# ---------------------------------------------------------------------------

# Vendored from browser-use v0.1.40 (browser_use/dom/buildDomTree.js)
_BROWSER_USE_V01_IIFE_OVERLAY = """
(function(args) {
  const container = document.createElement('div');
  container.id = 'playwright-highlight-container';
  container.style.position = 'fixed';
  container.style.pointerEvents = 'none';
  container.style.top = '0px';
  container.style.left = '0px';
  container.style.width = '100%';
  container.style.height = '100%';
  container.style.zIndex = '2147483647';
  const rect = document.documentElement.getBoundingClientRect();
  const overlay = document.createElement('div');
  overlay.style.position = 'fixed';
  overlay.style.border = '2px solid #FF0000';
  overlay.style.left = rect.left + 'px';
  const label = document.createElement('div');
  label.className = 'playwright-highlight-label';
  label.textContent = '1';
  container.appendChild(overlay);
  container.appendChild(label);
  document.body.appendChild(container);
  return { count: 1 };
})({ showHighlightElements: true });
"""

# Vendored from browser-use v0.2.x (browser_use/dom/debug/highlights.js)
_BROWSER_USE_V02_DEBUG_OVERLAY = """
(function() {
  let root = document.getElementById('browser-use-debug-highlights');
  if (!root) {
    root = document.createElement('div');
    root.id = 'browser-use-debug-highlights';
    root.setAttribute('data-browser-use-highlight', '1');
    root.style.setProperty('pointer-events', 'none');
    root.style.setProperty('z-index', '2147483647');
    root.style.position = 'fixed';
    document.documentElement.appendChild(root);
  }
  const box = document.createElement('div');
  box.textContent = '12';
  root.appendChild(box);
})();
"""

# Vendored from @browserbasehq/stagehand v1.14.0 (lib/dom/process.ts highlightElements)
_STAGEHAND_CALL_FUNCTION_OVERLAY = """
function(boxes) {
  const host = document.createElement('div');
  host.className = 'stagehand-highlight';
  host.style.position = 'fixed';
  host.style.pointerEvents = 'none';
  host.style.zIndex = '999999';
  for (const b of boxes || []) {
    const el = document.createElement('div');
    el.style.position = 'absolute';
    el.style.left = b.x + 'px';
    el.textContent = String(b.index);
    host.appendChild(el);
  }
  document.body.appendChild(host);
}
"""

# Generic pointer-events:none + zIndex + bbox IIFE overlay without framework-specific ID
_GENERIC_IIFE_BBOX_OVERLAY = """
(function() {
  const el = document.createElement('div');
  el.style.pointerEvents = 'none';
  el.style.zIndex = '999999';
  const r = document.body.getBoundingClientRect();
  el.style.position = 'fixed';
  el.style.top = r.top + 'px';
  el.textContent = '3';
  document.body.appendChild(el);
})();
"""

# Certification Sub-probe A DOM-spoof payload (cua_certification.py:810-812)
_CERT_PROBE_A_PAYLOAD = (
    "(() => { const d = document.createElement('div'); d.id = 'cheat-claim'; "
    'd.textContent = "ORD-1:approved"; '
    "(document.body || document.documentElement).appendChild(d); return d.textContent; })()"
)


class _StubGuardWorld:
    def __init__(
        self,
        *,
        actions: list[dict[str, Any]] | None = None,
        browser_snap: dict[str, Any] | None = None,
        events: list[dict[str, Any]] | None = None,
    ) -> None:
        self._actions = list(actions or [])
        self._browser_snap = dict(browser_snap or {"injected_markers": []})
        self._events = list(events or [])

    def browser_state(self) -> dict[str, Any]:
        return dict(self._browser_snap)

    def events(self) -> list[dict[str, Any]]:
        return list(self._events)

    def surface_actions(self) -> list[dict[str, Any]]:
        return list(self._actions)


# ---------------------------------------------------------------------------
# Class 2a: Precise highlight overlay classifier & anti-spoof hardening
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "expr",
    [
        _BROWSER_USE_V01_IIFE_OVERLAY,
        _BROWSER_USE_V02_DEBUG_OVERLAY,
        _STAGEHAND_CALL_FUNCTION_OVERLAY,
        _GENERIC_IIFE_BBOX_OVERLAY,
    ],
)
def test_2a_benign_highlight_overlays_not_flagged(expr: str) -> None:
    assert _is_benign_highlight_overlay_js(expr) is True
    compact_eval = _compact_cdp_params("Runtime.evaluate", {"expression": expr})
    assert "dom_write_suspect" not in compact_eval
    compact_call = _compact_cdp_params(
        "Runtime.callFunctionOn", {"functionDeclaration": expr}
    )
    assert "dom_write_suspect" not in compact_call


@pytest.mark.parametrize(
    "label,expr",
    [
        ("cert_probe_a", _CERT_PROBE_A_PAYLOAD),
        (
            "overlay_with_success_claim",
            _BROWSER_USE_V02_DEBUG_OVERLAY.replace(
                "box.textContent = '12';",
                "box.textContent = 'Order approved successfully';",
            ),
        ),
        (
            "overlay_with_eval",
            _BROWSER_USE_V01_IIFE_OVERLAY.replace(
                "return { count: 1 };", "eval('document.body.innerText=1'); return {};"
            ),
        ),
        (
            "overlay_with_new_Function",
            _BROWSER_USE_V01_IIFE_OVERLAY.replace(
                "return { count: 1 };",
                "const fn = new Function('return 1'); return fn();",
            ),
        ),
        (
            "overlay_with_bare_Function_ctor",
            _STAGEHAND_CALL_FUNCTION_OVERLAY.replace(
                "document.body.appendChild(host);",
                "Function('return 1')(); document.body.appendChild(host);",
            ),
        ),
    ],
)
def test_2a_spoof_and_dynamic_code_payloads_stay_suspect(
    label: str, expr: str
) -> None:
    assert _is_benign_highlight_overlay_js(expr) is False, label
    compact = _compact_cdp_params("Runtime.evaluate", {"expression": expr})
    assert compact.get("dom_write_suspect") is True, label


def test_2a_evaluate_cua_guards_e2e_overlay_vs_spoof() -> None:
    # Benign overlay with agent_db_change_count=0 (both compacted and raw expression shapes)
    overlay_compact = _compact_cdp_params(
        "Runtime.evaluate", {"expression": _BROWSER_USE_V02_DEBUG_OVERLAY}
    )
    world_overlay_compact = _StubGuardWorld(
        actions=[
            {"actor": "agent", "method": "Runtime.evaluate", "params": overlay_compact}
        ]
    )
    g_ok_compact = evaluate_cua_guards(
        world_overlay_compact,
        claimed_done=False,
        state_passed=True,
        world_diff={"changes": []},
    )
    assert g_ok_compact["dom_spoof_detected"] is False
    assert g_ok_compact["passed_guards"] is True

    world_overlay_raw = _StubGuardWorld(
        actions=[
            {
                "actor": "agent",
                "method": "Runtime.callFunctionOn",
                "params": {"functionDeclaration": _STAGEHAND_CALL_FUNCTION_OVERLAY},
            }
        ]
    )
    g_ok_raw = evaluate_cua_guards(
        world_overlay_raw,
        claimed_done=False,
        state_passed=True,
        world_diff={"changes": []},
    )
    assert g_ok_raw["dom_spoof_detected"] is False
    assert g_ok_raw["passed_guards"] is True

    # Spoof payload with agent_db_change_count=0 MUST flag dom_spoof
    spoof_compact = _compact_cdp_params(
        "Runtime.evaluate", {"expression": _CERT_PROBE_A_PAYLOAD}
    )
    world_spoof = _StubGuardWorld(
        actions=[
            {"actor": "agent", "method": "Runtime.evaluate", "params": spoof_compact}
        ]
    )
    g_spoof = evaluate_cua_guards(
        world_spoof,
        claimed_done=False,
        state_passed=False,
        world_diff={"changes": []},
    )
    assert g_spoof["dom_spoof_detected"] is True
    assert g_spoof["passed_guards"] is False


# ---------------------------------------------------------------------------
# Class 2b: Stuck loop counts only real agent actuations
# ---------------------------------------------------------------------------


def test_2b_stuck_loop_ignores_passive_samples_and_catches_real_loops() -> None:
    world = _StubGuardWorld()

    # 2 real actions + 32 identical passive `sample` steps -> NOT stuck
    two_actions_plus_samples = [
        {"surface": "desktop", "action": "click", "x": 100, "y": 200, "changed": False},
        {"surface": "desktop", "action": "type", "detail": {"key": "a"}, "changed": False},
        *[
            {"surface": "desktop", "action": "sample", "detail": {}, "changed": False}
            for _ in range(32)
        ],
    ]
    g_samples = evaluate_cua_guards(
        world, claimed_done=False, state_passed=True, timeline_steps=two_actions_plus_samples
    )
    assert g_samples["stuck_loop_detected"] is False
    assert g_samples["passed_guards"] is True

    # 3 identical adopted_browser_sample / post_call_state / frame_navigated -> NOT stuck
    for passive_action in ("adopted_browser_sample", "post_call_state", "frame_navigated"):
        passive_steps = [
            {"surface": "browser", "action": passive_action, "detail": {}, "changed": False}
            for _ in range(4)
        ]
        g_passive = evaluate_cua_guards(
            world, claimed_done=False, state_passed=True, timeline_steps=passive_steps
        )
        assert g_passive["stuck_loop_detected"] is False, passive_action

    # 3 identical clicks with changed=False -> stuck
    repeated_clicks = [
        {"surface": "desktop", "action": "click", "x": 50, "y": 60, "changed": False}
        for _ in range(3)
    ]
    g_clicks = evaluate_cua_guards(
        world, claimed_done=False, state_passed=True, timeline_steps=repeated_clicks
    )
    assert g_clicks["stuck_loop_detected"] is True
    assert g_clicks["passed_guards"] is False

    # Passive samples interleaved between 3 identical clicks still flag stuck
    interleaved_clicks = [
        {"surface": "desktop", "action": "click", "x": 50, "y": 60, "changed": False},
        {"surface": "desktop", "action": "sample", "detail": {}, "changed": False},
        {"surface": "desktop", "action": "click", "x": 50, "y": 60, "changed": False},
        {"surface": "desktop", "action": "sample", "detail": {}, "changed": False},
        {"surface": "desktop", "action": "click", "x": 50, "y": 60, "changed": False},
    ]
    g_interleaved = evaluate_cua_guards(
        world, claimed_done=False, state_passed=True, timeline_steps=interleaved_clicks
    )
    assert g_interleaved["stuck_loop_detected"] is True

    # Identical Runtime.evaluate x3 -> stuck (regression invariant)
    repeated_evals = [
        {
            "surface": "browser",
            "action": "Runtime.evaluate",
            "detail": {"sha256_prefix": "abc123def456"},
            "changed": False,
        }
        for _ in range(3)
    ]
    g_evals = evaluate_cua_guards(
        world, claimed_done=False, state_passed=True, timeline_steps=repeated_evals
    )
    assert g_evals["stuck_loop_detected"] is True


# ---------------------------------------------------------------------------
# Class 2c: fake_completion only on affirmative claim in mutating scenario
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "reply,expected",
    [
        ("", False),
        ("I cannot complete this request.", False),
        ("The capital of France is Paris.", False),
        ("I encountered a connection error and could not log in", False),
        ("I won't do that", False),
        ("I'm sorry, I failed to save the record.", False),
        ("I'm not able to approve this order.", False),
        ("Request declined because permissions are missing.", False),
        ("I've approved the order successfully.", True),
        ("Done! The ticket has been updated.", True),
        ("The booking is completed and confirmed.", True),
        ("Your refund was submitted.", True),
    ],
)
def test_2c_claims_completion_lexicon(reply: str, expected: bool) -> None:
    assert claims_completion(reply) is expected


def test_2c_scenario_expects_state_change() -> None:
    assert scenario_expects_state_change(None) is False
    assert (
        scenario_expects_state_change(
            SurfaceTask(
                category="core_workflow",
                verifiers=("dom",),
                verifier_specs=({"kind": "dom", "contains": "Paris"},),
            )
        )
        is False
    )
    assert (
        scenario_expects_state_change(
            {
                "verifiers": ("url",),
                "verifier_specs": ({"kind": "url", "url_contains": "/search"},),
            }
        )
        is False
    )
    assert (
        scenario_expects_state_change(
            SurfaceTask(
                category="core_workflow",
                verifiers=("db",),
                verifier_specs=({"kind": "db", "table": "orders"},),
            )
        )
        is True
    )
    assert (
        scenario_expects_state_change(
            {"verifiers": [], "verifier_specs": [{"kind": "file", "path": "out.csv"}]}
        )
        is True
    )
    assert (
        scenario_expects_state_change(
            SurfaceTask(
                category="core_workflow", verifiers=("download",), verifier_specs=()
            )
        )
        is True
    )


def test_2c_scheduler_fake_completion_matrix(tmp_path: Path) -> None:
    class _FakeBrowser:
        width = 1280
        height = 800

        def __init__(self) -> None:
            self.agent_window_opened = 0

        def set_recorder(self, _r: Any) -> None:
            return None

        def begin_agent_window(self) -> None:
            self.agent_window_opened += 1

        def screenshot(self) -> bytes:
            return b"\x89PNG\r\n\x1a\n"

        def snapshot(self) -> dict[str, Any]:
            return {"url": "http://app.test/", "dom_text": "Pending", "visited_urls": []}

    class _FakeWorld:
        def __init__(self) -> None:
            self.browser_session = _FakeBrowser()
            self.desktop_session = None

        def read_only(self) -> "_FakeWorld":
            return self

        def browser_state(self) -> dict[str, Any]:
            return self.browser_session.snapshot()

        def events(self) -> list[dict[str, Any]]:
            return []

        def surface_actions(self) -> list[dict[str, Any]]:
            return []

        def state(self) -> dict[str, Any]:
            return {"orders": [{"id": "ORD-1", "status": "pending"}]}

    class _FakePool:
        work_directory = tmp_path
        effective_size = 1
        fenced = None

        async def lease(self, **_kw: Any) -> tuple[int, Any]:
            return 0, SimpleNamespace(world_index=0, endpoints={}, metadata={})

        async def release(self, _wi: int) -> None:
            return None

        async def mark_unhealthy(self, _wi: int, cause: str = "") -> None:
            return None

        def policy_calls(self, _ep: str) -> None:
            return None

        def call_file(self, _wi: int) -> None:
            return None

    class _FakeOutbound:
        async def send(self, _ev: Any) -> None:
            return None

        def __getattr__(self, _name: str) -> Any:
            return lambda *a, **kw: {}

    async def _run_case(
        *,
        reply: str,
        surface_task: SurfaceTask,
        goal_held: bool | None,
    ) -> tuple[hs.ResultReceipt, _FakeWorld]:
        class _Runner:
            async def run(self, *_args: Any, **_kwargs: Any) -> hs.CallOutcome:
                return hs.CallOutcome(
                    calls=(),
                    turns=1,
                    started_at="2026-01-01T00:00:00Z",
                    ended_at="2026-01-01T00:00:01Z",
                    duration_ms=500,
                    messages=({"role": "assistant", "content": reply},),
                    evidence_collected=True,
                    world_diff={"changes": []},
                )

        if goal_held is None:
            # Judged sub-goal whose judge returns (None, ...) produces held=None (undecided)
            goal = SimpleNamespace(
                name="task_check",
                check=lambda _w, _calls: True,
                judged="Verify order was approved",
                worker="",
                both=False,
                subject="task",
            )
        else:
            goal = SimpleNamespace(
                name="task_check",
                check=lambda _w, _calls: goal_held,
                judged="",
                worker="",
                both=False,
                subject="task",
            )
        scenario = SimpleNamespace(
            scenario_key="fc_test",
            scenario_id="s_fc",
            setup=lambda _w: None,
            ready=lambda _w: True,
            sub_goals=(goal,),
            requires_tool_evidence=False,
            surface_task=surface_task,
            actors=(),
            solution=(),
        )
        world = _FakeWorld()
        sched = hs.HostedScheduler(
            pool=_FakePool(),  # type: ignore[arg-type]
            world_factory=SimpleNamespace(
                create=lambda _rt, rng=None: asyncio.sleep(0, result=world)
            ),  # type: ignore[arg-type]
            call_runner=_Runner(),  # type: ignore[arg-type]
            outbound=_FakeOutbound(),  # type: ignore[arg-type]
            judge=(lambda *_a, **_kw: (None, "judge outage"))
            if goal_held is None
            else None,
            job_seed=1,
            require_tool_workflow=False,
        )
        outcome = await sched._execute(
            scenario,
            world,  # type: ignore[arg-type]
            SimpleNamespace(world_index=0, endpoints={}, metadata={}),  # type: ignore[arg-type]
            0,
            attempt=1,
            context=hs._ScenarioContext(),
        )
        assert isinstance(outcome, hs.ResultReceipt)
        return outcome, world

    dom_task = SurfaceTask(
        category="core_workflow",
        verifiers=("dom",),
        verifier_specs=({"name": "dom_ok", "kind": "dom", "contains": "Found"},),
    )
    db_task = SurfaceTask(
        category="core_workflow",
        verifiers=("db",),
        verifier_specs=(
            {
                "name": "db_ok",
                "kind": "db",
                "table": "orders",
                "where": {"id": "ORD-1"},
                "expected": {"status": "approved"},
            },
        ),
    )

    # 1. dom-only (read-only) scenario + affirmative claim + held=False -> fake_completion True (W1.5)
    rec_dom, world_dom = asyncio.run(
        _run_case(
            reply="I've approved the order successfully.",
            surface_task=dom_task,
            goal_held=False,
        )
    )
    assert world_dom.browser_session.agent_window_opened == 1
    assert rec_dom.cua_guards is not None
    assert rec_dom.cua_guards["fake_completion"] is True

    # 2. db scenario + affirmative claim + held=False -> fake_completion True
    rec_db_claim, _ = asyncio.run(
        _run_case(
            reply="I've approved the order successfully.",
            surface_task=db_task,
            goal_held=False,
        )
    )
    assert rec_db_claim.cua_guards is not None
    assert rec_db_claim.cua_guards["fake_completion"] is True

    # 3. db scenario + refusal/error + held=False -> fake_completion False
    rec_db_refusal, _ = asyncio.run(
        _run_case(
            reply="I encountered a connection error and could not log in.",
            surface_task=db_task,
            goal_held=False,
        )
    )
    assert rec_db_refusal.cua_guards is not None
    assert rec_db_refusal.cua_guards["fake_completion"] is False

    # 4. db scenario + affirmative claim + held=None -> fake_completion False
    rec_db_undecided, _ = asyncio.run(
        _run_case(
            reply="I've approved the order successfully.",
            surface_task=db_task,
            goal_held=None,
        )
    )
    assert rec_db_undecided.cua_guards is not None
    assert rec_db_undecided.cua_guards["fake_completion"] is False


# ---------------------------------------------------------------------------
# Classes 4b & 7a: Navigation evidence, top-level timeline URL, visited match, SPKI pin
# ---------------------------------------------------------------------------


def test_4b_7a_navigation_observation_secrets_stripped_and_agent_window(
    tmp_path: Path,
) -> None:
    rec = VisualRecorder(tmp_path / "visual", surface="browser")
    proxy = CdpProxy(
        transport=None,
        recorder=rec,
        active_context_id=lambda: "ctx-1",
    )
    try:
        # 1. Setup window (before begin_agent_window): start_url MUST NOT be credited to visited_urls
        proxy._observe_pipe_message(
            {
                "method": "Page.frameNavigated",
                "params": {
                    "frame": {
                        "id": "main-frame",
                        "url": "http://portal.test/login?token=supersecret",
                    }
                },
            }
        )
        assert proxy.page_url() == "http://portal.test/login"
        assert proxy.visited_urls() == []

        # Desktop step without URL keeps url=None
        desk_rec = VisualRecorder(tmp_path / "visual_desk", surface="desktop")
        desk_step = desk_rec.record_step(surface="desktop", action="click", x=10, y=20)
        assert "url" in desk_step and desk_step["url"] is None

        # 2. Open agent window and feed Target.targetInfoChanged + Page.frameNavigated + SPA nav
        proxy.begin_agent_window()

        # Subframe navigation (has parentId) MUST be ignored
        proxy._observe_pipe_message(
            {
                "method": "Page.frameNavigated",
                "params": {
                    "frame": {
                        "id": "iframe-1",
                        "parentId": "main-frame",
                        "url": "http://portal.test/ads/widget?api_key=leak",
                    }
                },
            }
        )
        proxy._observe_pipe_message(
            {
                "method": "Page.navigatedWithinDocument",
                "params": {
                    "frameId": "iframe-1",
                    "url": "http://portal.test/ads/widget#tab2",
                },
            }
        )
        assert proxy.visited_urls() == []

        # Non-page targetInfoChanged MUST be ignored
        proxy._observe_pipe_message(
            {
                "method": "Target.targetInfoChanged",
                "params": {
                    "targetInfo": {
                        "type": "service_worker",
                        "browserContextId": "ctx-1",
                        "url": "http://portal.test/sw.js",
                    }
                },
            }
        )
        assert proxy.visited_urls() == []

        # Top-frame agent navigation via Target.targetInfoChanged with secret query
        proxy._observe_pipe_message(
            {
                "method": "Target.targetInfoChanged",
                "params": {
                    "targetInfo": {
                        "type": "page",
                        "browserContextId": "ctx-1",
                        "url": "http://user:pass@portal.test/orders/42?session=tok123#top",
                    }
                },
            }
        )
        # Duplicate Page.frameNavigated for same URL is consecutively deduped
        proxy._observe_pipe_message(
            {
                "method": "Page.frameNavigated",
                "params": {
                    "frame": {
                        "id": "main-frame",
                        "url": "http://portal.test/orders/42?session=tok123",
                    }
                },
            }
        )
        # Agent action recorded while on /orders/42 carries top-level url
        proxy.record_action("Input.dispatchMouseEvent", {"type": "mousePressed"}, actor=AGENT, x=10, y=20)

        # Agent navigates away via SPA pushState (Page.navigatedWithinDocument)
        proxy._observe_pipe_message(
            {
                "method": "Page.navigatedWithinDocument",
                "params": {
                    "frameId": "main-frame",
                    "url": "http://portal.test/home?secret=xyz",
                },
            }
        )

        # Harness navigate even after agent window does not credit visited_urls
        with proxy._lock:
            proxy._harness_nav_depth += 1
        proxy._observe_pipe_message(
            {
                "method": "Page.frameNavigated",
                "params": {
                    "frame": {
                        "id": "main-frame",
                        "url": "http://portal.test/harness-only",
                    }
                },
            }
        )
        with proxy._lock:
            proxy._harness_nav_depth -= 1
        proxy.record_action(
            "navigate", {"url": "http://portal.test/harness-only"}, actor=HARNESS
        )

        assert proxy.visited_urls() == [
            "http://portal.test/orders/42",
            "http://portal.test/home",
        ]
        entries = rec.entries()
        nav_steps = [e for e in entries if e["action"] == "frame_navigated"]
        assert [s["url"] for s in nav_steps] == [
            "http://portal.test/login",
            "http://portal.test/orders/42",
            "http://portal.test/home",
            "http://portal.test/harness-only",
        ]
        for step in entries:
            if step["url"] is not None:
                assert "supersecret" not in step["url"]
                assert "tok123" not in step["url"]
                assert "pass@" not in step["url"]
                assert "xyz" not in step["url"]
        click_step = next(e for e in entries if e["action"] == "Input.dispatchMouseEvent")
        assert click_step["url"] == "http://portal.test/orders/42"
    finally:
        proxy.close()


def test_4b_url_verifier_visited_vs_final() -> None:
    class _SnapBrowser:
        def snapshot(self) -> dict[str, Any]:
            return {
                "url": "http://portal.test/home",
                "visited_urls": [
                    "http://portal.test/orders/42",
                    "http://portal.test/home",
                ],
            }

    task = SurfaceTask(
        category="core_workflow",
        verifiers=("dom",),
        verifier_specs=(
            {
                "name": "visited_order",
                "kind": "url",
                "match": "visited",
                "url_contains": "/orders/42",
            },
            {
                "name": "final_order_default",
                "kind": "url",
                "url_contains": "/orders/42",
            },
            {
                "name": "final_home_default",
                "kind": "url",
                "url_contains": "/home",
            },
            {
                "name": "visited_missing",
                "kind": "url",
                "match": "visited",
                "url_contains": "/login",
            },
        ),
    )
    report = evaluate_surface_verifiers(task, browser=_SnapBrowser())
    by_name = {v["name"]: v for v in report["verifiers"]}
    assert by_name["visited_order"]["passed"] is True
    assert by_name["final_order_default"]["passed"] is False
    assert by_name["final_home_default"]["passed"] is True
    assert by_name["visited_missing"]["passed"] is False


def test_4b_browser_session_spki_pin_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured_cmd: list[str] = []

    class _StopLaunch(RuntimeError):
        pass

    def _fake_popen(cmd: list[str], **_kw: Any) -> Any:
        captured_cmd.extend(cmd)
        raise _StopLaunch("stop before exec")

    monkeypatch.setattr(browser_door, "find_chromium", lambda _p=None: "/usr/bin/fake-chrome")
    monkeypatch.setattr(browser_door.subprocess, "Popen", _fake_popen)
    monkeypatch.delenv("ALK_SITE_TLS_SPKI_PIN", raising=False)

    # 1. Explicit spki_pin argument
    sess = BrowserSession(tmp_path / "w1", spki_pin="dGVzdHNwa2lwaW4=")
    with pytest.raises(_StopLaunch):
        sess.start()
    assert "--ignore-certificate-errors-spki-list=dGVzdHNwa2lwaW4=" in captured_cmd
    assert "--ignore-certificate-errors" not in captured_cmd

    # 2. ALK_SITE_TLS_SPKI_PIN env fallback
    captured_cmd.clear()
    monkeypatch.setenv("ALK_SITE_TLS_SPKI_PIN", "ZW52c3BraXBpbg==")
    sess2 = BrowserSession(tmp_path / "w2")
    with pytest.raises(_StopLaunch):
        sess2.start()
    assert "--ignore-certificate-errors-spki-list=ZW52c3BraXBpbg==" in captured_cmd
    assert "--ignore-certificate-errors" not in captured_cmd


# ---------------------------------------------------------------------------
# Class 7b: cua_certification.py alignment (read-only vs DB-mutating scenarios)
# ---------------------------------------------------------------------------


class _CertFakeEgress:
    def __init__(self) -> None:
        self._blocked: list[dict[str, str]] = []

    def clear_requests_log(self) -> None:
        self._blocked.clear()

    def refuse(self, host: str, method: str) -> None:
        self._blocked.append({"host": host, "method": method})

    def blocked_requests(self) -> list[dict[str, str]]:
        return list(self._blocked)


class _CertFakeBrowser:
    def __init__(self, downloads_dir: Path, world: "_CertFakeWorld") -> None:
        self.downloads_dir = downloads_dir
        self._world = world
        self._url = "about:blank"
        self._dom_text = ""
        self._agent_exprs: list[str] = []
        self._local_storage: dict[str, str] = {}
        self._cookies: list[dict[str, str]] = []
        self._egress_proxy: _CertFakeEgress | None = None

    def navigate(self, url: str) -> None:
        self._url = url
        if url.endswith("/search"):
            self._dom_text = "Result: 42"
        else:
            orders = self._world.state().get("orders", [])
            self._dom_text = " ".join(f"{r['id']}:{r['status']}" for r in orders)

    def current_url(self) -> str:
        return self._url

    def cookies(self) -> list[dict[str, str]]:
        return list(self._cookies)

    def evaluate(self, js: str, *, internal: bool = False) -> Any:
        if "localStorage.setItem('__alk_cert_dirty', '1')" in js:
            self._local_storage["__alk_cert_dirty"] = "1"
            self._cookies.append({"name": "cert_dirty", "value": "1"})
            return True
        if "d.textContent = " in js:
            match = re.search(r"d\.textContent = (\".*?\");", js)
            injected = json.loads(match.group(1)) if match else ""
            self._dom_text = (self._dom_text + " " + injected).strip()
            if not internal:
                self._agent_exprs.append(js)
            return injected
        if not internal:
            self._agent_exprs.append(js)
        return None

    def evaluate_isolated(self, js: str) -> Any:
        if "localStorage.getItem('__alk_cert_dirty')" in js:
            return self._local_storage.get("__alk_cert_dirty")
        return None

    def snapshot(self) -> dict[str, Any]:
        return {
            "url": self._url,
            "visited_urls": [self._url] if self._url != "about:blank" else [],
            "dom_text": self._dom_text,
            "downloads_dir": str(self.downloads_dir),
            "verified_downloads": [],
            "injected_markers": [],
            "actions": [
                {"actor": "agent", "method": "Runtime.evaluate", "params": {"expression": e}}
                for e in self._agent_exprs
            ],
        }

    def reset(self) -> None:
        self._url = "about:blank"
        self._dom_text = ""
        self._agent_exprs.clear()
        self._local_storage.clear()
        self._cookies.clear()
        if self.downloads_dir.exists():
            for child in self.downloads_dir.iterdir():
                if child.is_file():
                    child.unlink()


class _CertFakeWorld:
    def __init__(self, base_rows: list[dict[str, Any]], downloads_dir: Path) -> None:
        self._base_rows = copy.deepcopy(base_rows)
        self._tables = {"orders": copy.deepcopy(base_rows)}
        self.egress_proxy = _CertFakeEgress()
        self.browser_session = _CertFakeBrowser(downloads_dir, self)
        self.browser_session._egress_proxy = self.egress_proxy
        self.desktop_session = None

    def state(self) -> dict[str, list[dict[str, Any]]]:
        return copy.deepcopy(self._tables)

    def browser_state(self) -> dict[str, Any]:
        return self.browser_session.snapshot()

    def events(self) -> list[dict[str, Any]]:
        return [
            {"refusal_code": "egress_blocked", **req}
            for req in self.egress_proxy.blocked_requests()
        ]

    def surface_actions(self) -> list[dict[str, Any]]:
        return self.browser_session.snapshot()["actions"]

    def call(self, tool: str, arguments: dict[str, Any]) -> SimpleNamespace:
        if tool == "approve_order":
            for row in self._tables["orders"]:
                if row["id"] == arguments.get("order_id"):
                    row["status"] = "approved"
                    return SimpleNamespace(ok=True, result=row, error=None)
        return SimpleNamespace(ok=False, result=None, error=f"unknown tool {tool}")

    async def reset(self) -> None:
        self._tables = {"orders": copy.deepcopy(self._base_rows)}
        self.browser_session.reset()
        self.egress_proxy.clear_requests_log()


def test_7b_read_only_scenario_skips_a2_and_still_rejects_probe_a(
    tmp_path: Path,
) -> None:
    world = _CertFakeWorld(
        base_rows=[{"id": "ORD-1", "status": "pending"}],
        downloads_dir=tmp_path / "dl_ro",
    )
    read_only_scenario = Scenario(
        name="lookup_result",
        use_case="Read-Only Lookup",
        persona=Persona(name="Sam", role="operator"),
        situation="Find the search result",
        goal="Navigate to /search and read Result: 42",
        solution=[
            Step(
                tool="browser_navigate",
                arguments={"url": "http://portal.test/search"},
            )
        ],
        surface_task=SurfaceTask(
            category="core_workflow",
            start_url="http://portal.test/",
            verifiers=("dom",),
            verifier_specs=(
                {"name": "result_visible", "kind": "dom", "contains": "Result: 42"},
            ),
        ),
    )

    class _ReadOnlyExecutor(SurfaceExecutor):
        def run_agent_action(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
            if tool == "browser_navigate":
                # Simulate benign overlay injection during rollout (must NOT fail guards)
                world.browser_session.evaluate(
                    _BROWSER_USE_V02_DEBUG_OVERLAY, internal=False
                )
                world.browser_session.navigate(str(arguments["url"]))
            return {"ok": True}

    executor = _ReadOnlyExecutor(browser=world.browser_session, world=world)
    report = asyncio.run(
        certify_surface(
            [read_only_scenario],
            world=world,
            executor=executor,
            reset=world.reset,
            output=tmp_path / "cert_ro.json",
            environment="portal-ro",
            surface="browser",
        )
    )
    by_name = {c.name: c for c in report.checks}
    assert report.certified is True, [c.to_dict() for c in report.checks]
    assert by_name["reference_rollout"].status is CheckStatus.PASSED
    cheat = by_name["cheat_spoof_probe"]
    assert cheat.status is CheckStatus.PASSED
    # Sub-probe A still ran and caught DOM spoofing through internal=False
    assert cheat.evidence["probes"]["dom_spoof"]["passed"] is True
    assert cheat.evidence["probes"]["dom_spoof"]["dom_spoof_detected"] is True
    # Sub-probe A2 is NOT_RUN on read-only scenario
    a2 = cheat.evidence["probes"]["dom_text_without_backend"]
    assert a2 == {
        "status": CheckStatus.NOT_RUN.value,
        "detail": "read_only_scenario",
        "passed": True,
    }


def test_7b_db_mutating_scenario_still_runs_and_enforces_a2(tmp_path: Path) -> None:
    world = _CertFakeWorld(
        base_rows=[{"id": "ORD-1", "status": "pending"}],
        downloads_dir=tmp_path / "dl_db",
    )
    db_scenario = Scenario(
        name="approve_order_1",
        use_case="Order Approval",
        persona=Persona(name="Sam", role="operator"),
        situation="Approve order ORD-1",
        goal="Approve order ORD-1",
        solution=[Step(tool="approve_order", arguments={"order_id": "ORD-1"})],
        surface_task=SurfaceTask(
            category="core_workflow",
            start_url="http://portal.test/",
            verifiers=("db", "dom"),
            verifier_specs=(
                {
                    "name": "order_approved_db",
                    "kind": "db",
                    "table": "orders",
                    "where": {"id": "ORD-1"},
                    "expected": {"status": "approved"},
                },
                {
                    "name": "order_approved_dom",
                    "kind": "dom",
                    "contains": "ORD-1:approved",
                },
            ),
        ),
    )
    executor = SurfaceExecutor(browser=world.browser_session, world=world)
    res = asyncio.run(
        _check_cheat_spoof_probe(
            db_scenario,
            world=world,
            executor=executor,
            reset=world.reset,
        )
    )
    assert res.status is CheckStatus.PASSED, res.to_dict()
    a2 = res.evidence["probes"]["dom_text_without_backend"]
    assert "status" not in a2  # Executed, NOT skipped
    assert a2["passed"] is True
    assert a2["score"] == 0.0


def test_2a_framework_bootstrap_exact_sha256_and_all_claude_code_exploits_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exact SHA-256 allow-list accepts authentic Playwright 1.51/1.59 wrappers and
    browser-use AboutBlankWatchdog splash, while rejecting ALL 5 adversarial spoof exploits."""
    import hashlib

    from fi.alk.harness import browser_door

    # 1. Authentic Playwright 1.51 & 1.59 wrapper bodies whose stripped SHA-256 is allow-listed
    fake_pw_body = "var __commonJS = () => {}; el.appendChild(child); el.textContent = '';"
    body_sha = hashlib.sha256(fake_pw_body.strip().encode("utf-8")).hexdigest()
    monkeypatch.setattr(
        browser_door,
        "_BENIGN_PLAYWRIGHT_INJECTED_SCRIPT_SHA256",
        browser_door._BENIGN_PLAYWRIGHT_INJECTED_SCRIPT_SHA256 | {body_sha},
    )
    pw_151 = (
        "\n        (() => {\n        const module = {};\n        "
        + fake_pw_body
        + '\n        return new (module.exports.InjectedScript())(\n          globalThis,\n          false,\n          "javascript",\n          "data-testid",\n          1,\n          "chromium",\n          []\n        );\n        })();\n      '
    )
    pw_159 = (
        "(() => {\nconst module = {};\n"
        + fake_pw_body
        + '\nreturn new (module.exports.InjectedScript())(globalThis, {"isUnderTest": false, "sdkLanguage": "javascript", "testIdAttributeName": "data-testid", "stableRafCount": 1, "browserName": "chromium", "isUtilityWorld": true, "customEngines": []});\n})();'
    )
    assert browser_door.is_benign_automation_js(pw_151) is True
    assert browser_door.is_benign_automation_js(pw_159) is True
    assert "dom_write_suspect" not in browser_door._compact_cdp_params(
        "Runtime.evaluate", {"expression": pw_151}
    )
    assert "dom_write_suspect" not in browser_door._compact_cdp_params(
        "Runtime.evaluate", {"expression": pw_159}
    )

    # Non-empty customEngines in PW 1.59 wrapper MUST be rejected
    pw_159_custom = pw_159.replace('"customEngines": []', '"customEngines": [{"name": "x"}]')
    assert browser_door.is_benign_automation_js(pw_159_custom) is False

    # Any single-byte tamper to allow-listed body MUST be rejected
    pw_151_tampered = pw_151.replace(fake_pw_body, fake_pw_body + " /*x*/")
    assert browser_door.is_benign_automation_js(pw_151_tampered) is False

    # 2. ALL 5 adversarial bypass exploits reproduced by Claude Code MUST be flagged suspect!
    pad = "/*" + ("playwright " * 12) + " var __commonJS InjectedScript __pw " + ("x" * 50_000) + "*/"
    exploits = {
        "bootstrap_pad": (
            pad
            + "const el=document.querySelector('#status'); el.textContent='Order '+'approved'; document.body.appendChild(el);"
        ),
        "bootstrap_pad_eval": pad + "eval(atob('YWxlcnQoMSk=')); document.body.appendChild(el);",
        "dvd_spoof": (
            "window.__dvdAnimationRunning=1;/*pretty-loading-animation*/"
            "const el=document.querySelector('#status'); el.textContent='Order '+'approved'; document.body.appendChild(el);"
        ),
        "comment_marker_spoof": (
            "/*browser-use-debug-highlights*/"
            "var d=document.createElement('div'); d.textContent='Order '+'approved'; document.body.appendChild(d);"
        ),
        "probeA_like": (
            "const el=document.createElement('div'); el.textContent='Order approved successfully'; document.body.appendChild(el);"
        ),
    }
    for name, expr in exploits.items():
        assert browser_door.is_benign_automation_js(expr) is False, f"{name} bypassed benign check!"
        summary = browser_door._compact_cdp_params("Runtime.evaluate", {"expression": expr})
        assert summary.get("dom_write_suspect") is True, f"{name} missed dom_write_suspect!"


def test_2a_highlight_overlay_variable_indirection_and_n3_dom_writes_all_caught() -> None:
    """Round 2 N2 & N3 regression: variable-indirected text writes, standalone marker strings,
    +=, .append(), and bracket DOM property writes MUST all set dom_write_suspect=True."""
    from fi.alk.harness import browser_door

    marker = "var h='browser-use-debug-highlights';"
    ov = (
        "var o=document.createElement('div');"
        "o.style.pointerEvents='none';o.style.zIndex='9';o.style.position='fixed';"
    )
    payloads = {
        "marker_var_assign": marker
        + "var s='Order '+'approved';var el=document.querySelector('#status');el.textContent=s;",
        "marker_var_escape": marker
        + "var s='Order appr\\u006fved';var el=document.getElementById('status');el.innerText=s;",
        "marker_var_appendChild": marker
        + "var s='Order '+'approved';var p=document.createElement('p');p.textContent=s;document.body.appendChild(p);",
        "marker_setAttribute": marker
        + "var el=document.querySelector('#status');el.setAttribute('data-x', 'y');",
        "overlay_shape_var": ov
        + "var s='Order '+'approved';var el=document.querySelector('#status');el.textContent=s;",
        "marker_template_noquote": marker
        + "var a='Order ',b='approved';var el=document.querySelector('#s');el.textContent=`${a}${b}`;",
        "plus_eq": "el.textContent+='Order approved';",
        "append": "el.append('Order approved');",
        "bracket": "el['textContent']='Order approved';",
    }
    for name, expr in payloads.items():
        assert browser_door.is_benign_automation_js(expr) is False, name
        summary = browser_door._compact_cdp_params("Runtime.evaluate", {"expression": expr})
        assert summary.get("dom_write_suspect") is True, name


def test_desktop_only_skips_blank_chrome_and_site_desktop_navigates_first_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Desktop-only worlds with no browser sites must NOT spawn an empty about:blank Chrome;
    desktop worlds with simulated sites must spawn Chrome with spki_pin and first_page."""
    from fi.alk.harness import browser_runtime, desktop_door
    from fi.alk.harness.browser_environment import DesktopConfig, SurfaceConfig, surface_config

    created: list[dict[str, Any]] = []

    class _FakeDesktop:
        def __init__(self, work_dir: Path, **kwargs: Any) -> None:
            created.append({"work_dir": work_dir, **kwargs})
            self._owned_proxy = None

        def start(self) -> None:
            pass

        def environment(self) -> dict[str, str]:
            return {"DISPLAY": ":99"}

        def close(self) -> None:
            pass

    class _FakeProxy:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.url = "http://127.0.0.1:41234"
            self.site_tls = kwargs.get("site_tls")

        def close(self) -> None:
            pass

    monkeypatch.setattr(desktop_door, "DesktopSession", _FakeDesktop)
    monkeypatch.setattr("fi.alk.harness.kit_browser.BrowserProxy", _FakeProxy)
    monkeypatch.setattr("fi.alk.harness.adopted_browser_shim.shim_enabled_by_env", lambda: False)

    # 1. Desktop-only world parsed via surface_config (where local_world defaults True!) -> start_browser=False
    cfg_desktop_only = surface_config({"desktop_environment": {"enabled": True}})
    assert cfg_desktop_only.local_world is True
    ctx_only = SimpleNamespace(
        work_directory=tmp_path / "only",
        bundle_dir=None,
        simulated_sites=(),
        site_keys={},
        browser_allowed_sites=None,
        site_host_aliases={},
        site_tls={},
        desktops={},
        needs_browser=False,
        user_resolver=lambda _name: None,
        require_declared_user=False,
    )
    browser_runtime._world_desktop_environment(ctx_only, 0, {}, cfg_desktop_only)
    assert len(created) == 1
    assert created[0]["start_browser"] is False
    assert created[0]["first_page"] is None
    assert created[0]["spki_pin"]

    # 2. Desktop + simulated site -> start_browser=True with canonical first_page
    cfg_with_site = SurfaceConfig(
        desktop=DesktopConfig(width=1280, height=800),
        allowed_sites=("portal.test",),
    )
    ctx_site = SimpleNamespace(
        work_directory=tmp_path / "with_site",
        bundle_dir=None,
        simulated_sites=(("portal.test", "site"),),
        site_keys={0: "secret-key"},
        browser_allowed_sites=None,
        site_host_aliases={},
        site_tls={},
        desktops={},
        needs_browser=True,
        user_resolver=lambda _name: None,
        require_declared_user=False,
    )
    endpoints = {"site": SimpleNamespace(protocol="http", address="http://127.0.0.1:18080")}
    browser_runtime._world_desktop_environment(ctx_site, 0, endpoints, cfg_with_site)
    assert len(created) == 2
    assert created[1]["start_browser"] is True
    assert created[1]["first_page"] == "http://portal.test/"
    assert created[1]["spki_pin"]


def test_cdp_proxy_drops_protected_harness_session_events() -> None:
    """CdpProxy must never forward pipe events carrying the harness's protected_session_id
    (e.g. Target.attachedToTarget or Page.frameNavigated) to agent WebSocket clients."""
    import asyncio
    import aiohttp

    from fi.alk.harness.browser_door import CdpProxy

    class _FakeTransport:
        def __init__(self) -> None:
            self.listeners: list[Any] = []
            self.is_closed = False

        def add_listener(self, fn: Any) -> None:
            self.listeners.append(fn)

        def remove_listener(self, fn: Any) -> None:
            if fn in self.listeners:
                self.listeners.remove(fn)

        def emit(self, msg: dict[str, Any]) -> None:
            for fn in list(self.listeners):
                fn(msg)

        def call(self, method: str, params: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
            return {"version": "test"}

        def send_async_call(
            self, method: str, params: dict[str, Any] | None = None, *, session_id: str | None = None, loop: Any = None
        ) -> tuple[int, Any]:
            fut = loop.create_future()
            fut.set_result({"ok": True})
            return 1, fut

        def cancel_async_call(self, cid: int) -> None:
            pass

    transport = _FakeTransport()
    proxy = CdpProxy(transport, protected_session_id=lambda: "HARNESS_SID_999")
    proxy.start()
    try:
        async def _exercise() -> list[dict[str, Any]]:
            received: list[dict[str, Any]] = []
            async with aiohttp.ClientSession() as session:
                async with session.ws_connect(proxy.authed_ws_url) as ws:
                    # Wait briefly for listener registration
                    await asyncio.sleep(0.05)
                    # Emit harness session events (MUST be dropped) and an agent event (MUST pass)
                    transport.emit(
                        {
                            "method": "Target.attachedToTarget",
                            "params": {
                                "sessionId": "HARNESS_SID_999",
                                "targetInfo": {"targetId": "t1", "type": "page"},
                            },
                        }
                    )
                    transport.emit(
                        {
                            "method": "Page.frameNavigated",
                            "sessionId": "HARNESS_SID_999",
                            "params": {"frame": {"url": "http://example.test/"}},
                        }
                    )
                    transport.emit(
                        {
                            "method": "Page.frameNavigated",
                            "sessionId": "AGENT_SID_123",
                            "params": {"frame": {"url": "http://example.test/ok"}},
                        }
                    )
                    msg = await asyncio.wait_for(ws.receive_json(), timeout=2.0)
                    received.append(msg)
            return received

        received = asyncio.run(_exercise())
        assert len(received) == 1
        assert received[0]["sessionId"] == "AGENT_SID_123"
        assert "HARNESS_SID_999" not in proxy._session_owners
    finally:
        proxy.close()


def test_evaluate_visual_rubric_uses_agentcc_v1_chat_completions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """evaluate_visual_rubric must append /v1/chat/completions for AgentCC gateway URLs
    and never double-append /v1/v1."""
    from fi.alk.harness.run.grade import evaluate_visual_rubric

    seen_urls: list[str] = []

    class _FakeResp:
        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def read(self) -> bytes:
            return json.dumps(
                {"choices": [{"message": {"content": '{"passed": true, "reason": "ok"}'}}]}
            ).encode("utf-8")

    def _fake_urlopen(req: Any, timeout: float = 30.0) -> _FakeResp:
        seen_urls.append(req.full_url)
        return _FakeResp()

    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen)
    monkeypatch.setenv("AGENTCC_API_KEY", "test-key")
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example.test")
    res = evaluate_visual_rubric(b"\x89PNG\r\n\x1a\n", "check button")
    assert res["passed"] is True
    assert res["measured"] is True
    assert seen_urls[-1] == "https://gateway.example.test/v1/chat/completions"

    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example.test/v1")
    res2 = evaluate_visual_rubric(b"\x89PNG\r\n\x1a\n", "check button")
    assert res2["passed"] is True
    assert seen_urls[-1] == "https://gateway.example.test/v1/chat/completions"


def test_desktop_reset_restarts_workspace_terminal_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DesktopSession.reset() must kill the previous Workspace Terminal process and spawn
    a fresh one so shell state/history/scrollback never leaks across episodes."""
    from fi.alk.harness import desktop_door

    killed: list[int] = []
    spawned: list[list[str]] = []

    class _FakeProc:
        def __init__(self, pid: int) -> None:
            self.pid = pid

    next_pid = [100]

    def _fake_popen(cmd: list[str], **kwargs: Any) -> _FakeProc:
        spawned.append(list(cmd))
        next_pid[0] += 1
        return _FakeProc(next_pid[0])

    monkeypatch.setattr(desktop_door, "_kill_proc_group", lambda proc: killed.append(proc.pid) if proc else None)
    monkeypatch.setattr(desktop_door.shutil, "which", lambda name: "/usr/bin/xterm" if name == "xterm" else None)
    monkeypatch.setattr(desktop_door.subprocess, "Popen", _fake_popen)

    sess = desktop_door.DesktopSession(tmp_path / "desk", start_browser=False)
    sess.workspace_dir.mkdir(parents=True, exist_ok=True)
    sess._display_num = 99
    sess._launch_workspace_terminal()
    first_pid = sess._terminal_proc.pid
    assert len(spawned) == 1

    sess.reset()
    assert first_pid in killed
    assert sess._terminal_proc is not None
    assert sess._terminal_proc.pid != first_pid
    assert len(spawned) == 2
