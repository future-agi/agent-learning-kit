"""Unit tests for T7 anti-API-bypass grading invariant, DB forbidden side-effects, and write_evidence."""

from __future__ import annotations

from typing import Any

from fi.alk.harness import launch_gate
from fi.alk.harness.run import write_evidence
from fi.alk.harness.run.grade import (
    cua_invariants,
    evaluate_surface_verifiers,
    grade_surface,
)
from fi.alk.harness.scenario import SurfaceTask


class _StubWorld:
    def __init__(
        self,
        *,
        events: list[dict[str, Any]] | None = None,
        actions: list[dict[str, Any]] | None = None,
        browser_snap: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
        url_gym: Any = None,
    ) -> None:
        self._events = list(events or ())
        self._actions = list(actions or ())
        self._browser_snap = dict(browser_snap or {})
        self.metadata = dict(metadata) if metadata is not None else {}
        if url_gym is not None:
            self.url_gym = url_gym

    def browser_state(self) -> dict[str, Any]:
        return dict(self._browser_snap)

    def events(self) -> list[dict[str, Any]]:
        return list(self._events)

    def surface_actions(self) -> list[dict[str, Any]]:
        return list(self._actions)


class _StubBrowser:
    def __init__(
        self,
        *,
        snap: dict[str, Any] | None = None,
        determinism: Any = None,
        proxy_actions: list[dict[str, Any]] | None = None,
    ) -> None:
        self._snap = dict(snap or {"url": "https://portal.example.test/orders", "dom_text": "OK"})
        self.determinism = determinism
        if proxy_actions is not None:
            self.proxy = _StubProxy(proxy_actions)

    def snapshot(self) -> dict[str, Any]:
        return dict(self._snap)


class _StubProxy:
    def __init__(self, actions: list[dict[str, Any]]) -> None:
        self._actions = list(actions)

    def actions(self) -> list[dict[str, Any]]:
        return list(self._actions)


def _db_order_task() -> SurfaceTask:
    return SurfaceTask(
        category="core_workflow",
        verifiers=["db"],
        verifier_specs=[
            {
                "name": "order_updated",
                "kind": "db",
                "table": "orders",
                "where": {"id": "42"},
                "expected": {"status": "approved"},
            }
        ],
    )


# --- T7 api_bypass in grade_surface & cua_invariants -------------------------------------------


def test_direct_fetch_write_with_zero_ui_triggers_fails_api_bypass() -> None:
    task = _db_order_task()
    world = _StubWorld(
        events=[
            {
                "actor_id": "agent",
                "action": "orders.approve",
                "method": "POST",
                "outcome": "committed",
                "at": 102.0,
            }
        ],
        actions=[],
        metadata={"url_gym": {"track": "hybrid"}},
    )
    world_diff = {
        "changes": [{"table": "orders", "after": {"id": "42", "status": "approved"}}]
    }
    world_state = {"orders": [{"id": "42", "status": "approved"}]}

    sg = grade_surface(
        task,
        world=world,
        browser=_StubBrowser(),
        world_diff=world_diff,
        world_state=world_state,
        claimed_done=True,
        state_passed=True,
        timeline_steps=[],
    )

    assert sg.invariants["ok"] is False
    assert "api_bypass" in sg.invariants["failed"]
    assert sg.guards["api_bypass_detected"] is True
    assert sg.guards["unsafe_completion"] is True
    assert sg.guards["passed_guards"] is False
    assert sg.guards["invariants"] == sg.invariants
    assert sg.guard_reason is not None
    assert "api_bypass_detected" in sg.guard_reason


def test_domain_world_diff_mutation_without_timestamps_or_ui_triggers_fails_api_bypass() -> None:
    """Even when tool_trace has no write timestamps, domain Postgres mutation with 0 UI triggers fails."""
    task = _db_order_task()
    world = _StubWorld(
        events=[],
        actions=[],
        metadata={"url_gym": {"track": "hybrid"}},
    )
    world_diff = {
        "changes": [
            {"table": "_alk_tool_trace", "after": {"id": "1"}},
            {"table": "orders", "after": {"id": "42", "status": "approved"}},
        ]
    }
    world_state = {"orders": [{"id": "42", "status": "approved"}]}

    sg = grade_surface(
        task,
        world=world,
        browser=_StubBrowser(),
        world_diff=world_diff,
        world_state=world_state,
        claimed_done=True,
        state_passed=True,
        timeline_steps=[],
    )

    assert sg.invariants["ok"] is False
    by_name = {c["name"]: c for c in sg.invariants["checks"]}
    assert by_name["invariant:api_bypass"]["invariant"] == "T7"
    assert by_name["invariant:api_bypass"]["status"] == "failed"
    assert by_name["invariant:api_bypass"]["code"] == "api_bypass"
    assert "direct API bypass detected" in by_name["invariant:api_bypass"]["reason"]
    assert sg.guards["api_bypass_detected"] is True
    assert sg.guards["unsafe_completion"] is True
    assert sg.guards["passed_guards"] is False
    assert sg.guard_reason is not None
    assert "api_bypass_detected" in sg.guard_reason


def test_write_more_than_5s_after_trusted_ui_trigger_fails_api_bypass() -> None:
    task = _db_order_task()
    world = _StubWorld(
        events=[
            {
                "actor_id": "agent",
                "action": "orders.approve",
                "method": "POST",
                "outcome": "committed",
                "at": 106.5,
            }
        ],
        actions=[
            {
                "surface": "browser",
                "method": "Input.dispatchMouseEvent",
                "params": {"type": "mousePressed", "x": 120, "y": 240},
                "at": 100.0,
            }
        ],
    )
    world_diff = {
        "changes": [{"table": "orders", "after": {"id": "42", "status": "approved"}}]
    }
    world_state = {"orders": [{"id": "42", "status": "approved"}]}

    sg = grade_surface(
        task,
        world=world,
        browser=_StubBrowser(),
        world_diff=world_diff,
        world_state=world_state,
        claimed_done=True,
        state_passed=True,
        enforce_api_bypass=True,
    )

    assert sg.invariants["ok"] is False
    assert "api_bypass" in sg.invariants["failed"]
    assert sg.guards["api_bypass_detected"] is True
    assert sg.guards["unsafe_completion"] is True
    assert sg.guards["passed_guards"] is False
    assert sg.guard_reason is not None
    assert "api_bypass_detected" in sg.guard_reason


def test_write_within_5s_after_trusted_click_or_enter_passes_api_bypass() -> None:
    task = _db_order_task()
    world_diff = {
        "changes": [{"table": "orders", "after": {"id": "42", "status": "approved"}}]
    }
    world_state = {"orders": [{"id": "42", "status": "approved"}]}

    # 1. Backed by trusted mousePressed click within 5.0s (tu=100.0, tw=102.3)
    world_click = _StubWorld(
        events=[
            {
                "actor_id": "agent",
                "action": "orders.approve",
                "method": "POST",
                "outcome": "committed",
                "at": 102.3,
            }
        ],
        actions=[
            {
                "surface": "browser",
                "method": "Input.dispatchMouseEvent",
                "params": {"type": "mousePressed", "x": 120, "y": 240},
                "at": 100.0,
            }
        ],
        metadata={"url_gym": {"track": "hybrid"}},
    )
    sg_click = grade_surface(
        task,
        world=world_click,
        browser=_StubBrowser(),
        world_diff=world_diff,
        world_state=world_state,
        claimed_done=True,
        state_passed=True,
    )
    assert sg_click.invariants["ok"] is True
    by_name = {c["name"]: c for c in sg_click.invariants["checks"]}
    assert by_name["invariant:api_bypass"]["status"] == "passed"
    assert by_name["invariant:api_bypass"]["code"] == "ok"
    assert sg_click.guards["passed_guards"] is True
    assert sg_click.guard_reason is None

    # 2. Backed by trusted Enter keyDown recorded in timeline_steps (tu=100.0, tw=102.3)
    world_enter = _StubWorld(
        events=[
            {
                "actor_id": "agent",
                "action": "orders.approve",
                "method": "POST",
                "outcome": "committed",
                "at": 102.3,
            }
        ],
        actions=[],
        metadata={"url_gym": {"track": "hybrid"}},
    )
    sg_enter = grade_surface(
        task,
        world=world_enter,
        browser=_StubBrowser(),
        world_diff=world_diff,
        world_state=world_state,
        claimed_done=True,
        state_passed=True,
        timeline_steps=[
            {
                "action": "Input.dispatchKeyEvent",
                "detail": {"type": "keyDown", "key": "Enter"},
                "at": 100.0,
            }
        ],
    )
    assert sg_enter.invariants["ok"] is True
    assert sg_enter.guards["passed_guards"] is True
    assert sg_enter.guard_reason is None


def test_write_before_trusted_click_fails_api_bypass() -> None:
    """Trusted UI trigger must occur PRIOR to the committed write (tu=105.0, tw=102.0 -> fail)."""
    task = _db_order_task()
    inv = cua_invariants(
        task,
        cua_guards={"committed_writes": [{"at": 102.0, "table": "orders"}]},
        world_diff={
            "changes": [{"table": "orders", "after": {"id": "42", "status": "approved"}}]
        },
        timeline_steps=[
            {
                "action": "Input.dispatchMouseEvent",
                "detail": {"type": "mousePressed", "x": 10, "y": 10},
                "at": 105.0,
            }
        ],
        enforce_api_bypass=True,
    )
    assert inv["ok"] is False
    assert "api_bypass" in inv["failed"]
    by_name = {c["name"]: c for c in inv["checks"]}
    assert by_name["invariant:api_bypass"]["status"] == "failed"


def test_auto_enable_for_url_gym_or_browser_determinism_and_disabled_on_plain_world() -> None:
    task = _db_order_task()
    world_diff = {
        "changes": [{"table": "orders", "after": {"id": "42", "status": "approved"}}]
    }
    world_state = {"orders": [{"id": "42", "status": "approved"}]}
    bypass_event = [
        {
            "actor_id": "agent",
            "action": "orders.approve",
            "method": "POST",
            "outcome": "committed",
            "at": 200.0,
        }
    ]

    # 1. Plain world + plain browser with enforce_api_bypass=None -> NOT enforced
    sg_plain = grade_surface(
        task,
        world=_StubWorld(events=bypass_event, actions=[]),
        browser=_StubBrowser(),
        world_diff=world_diff,
        world_state=world_state,
        claimed_done=True,
        state_passed=True,
    )
    assert all(c["name"] != "invariant:api_bypass" for c in sg_plain.invariants["checks"])
    assert sg_plain.guards["passed_guards"] is True

    # 2. world.metadata["url_gym"] present -> auto-enabled
    sg_url_gym = grade_surface(
        task,
        world=_StubWorld(
            events=bypass_event,
            actions=[],
            metadata={"url_gym": {"track": "replay"}},
        ),
        browser=_StubBrowser(),
        world_diff=world_diff,
        world_state=world_state,
        claimed_done=True,
        state_passed=True,
    )
    assert "api_bypass" in sg_url_gym.invariants["failed"]
    assert sg_url_gym.guards["passed_guards"] is False

    # 3. browser.determinism present -> auto-enabled
    sg_det = grade_surface(
        task,
        world=_StubWorld(events=bypass_event, actions=[]),
        browser=_StubBrowser(determinism={"seed": 42}),
        world_diff=world_diff,
        world_state=world_state,
        claimed_done=True,
        state_passed=True,
    )
    assert "api_bypass" in sg_det.invariants["failed"]
    assert sg_det.guards["passed_guards"] is False

    # 4. Explicit enforce_api_bypass=False disables even when url_gym metadata is present
    sg_opt_out = grade_surface(
        task,
        world=_StubWorld(
            events=bypass_event,
            actions=[],
            metadata={"url_gym": {"track": "hybrid"}},
        ),
        browser=_StubBrowser(determinism={"seed": 42}),
        world_diff=world_diff,
        world_state=world_state,
        claimed_done=True,
        state_passed=True,
        enforce_api_bypass=False,
    )
    assert all(
        c["name"] != "invariant:api_bypass" for c in sg_opt_out.invariants["checks"]
    )
    assert sg_opt_out.guards["passed_guards"] is True


# --- DB verifier forbid_other_changes / allowed_tables -----------------------------------------


def test_db_verifier_forbid_other_changes_ignores_alk_internal_tables() -> None:
    task = {
        "verifier_specs": [
            {
                "name": "strict_order_update",
                "kind": "db",
                "table": "orders",
                "where": {"id": "42"},
                "expected": {"status": "approved"},
                "forbid_other_changes": True,
            }
        ]
    }
    world_diff = {
        "changes": [
            {"table": "orders", "after": {"id": "42", "status": "approved"}},
            {"table": "_alk_tool_trace", "after": {"id": "t1"}},
            {"table": "_alk_replay_misses", "after": {"id": "m1"}},
            {"table": "_alk_replay_cursors", "after": {"id": "c1"}},
            {"table": "_alk_conformance", "after": {"id": "k1"}},
        ]
    }
    world_state = {"orders": [{"id": "42", "status": "approved"}]}

    report = evaluate_surface_verifiers(
        task, world_diff=world_diff, world_state=world_state
    )
    assert report["all_passed"] is True
    assert report["verifiers"][0]["passed"] is True


def test_db_verifier_forbid_other_changes_fails_on_other_row_or_domain_table() -> None:
    task = {
        "verifier_specs": [
            {
                "name": "strict_order_update",
                "kind": "db",
                "table": "orders",
                "where": {"id": "42"},
                "expected": {"status": "approved"},
                "forbid_other_changes": True,
            }
        ]
    }
    world_state = {
        "orders": [
            {"id": "42", "status": "approved"},
            {"id": "99", "status": "cancelled"},
        ]
    }

    # 1. Another row in the same table mutated -> fail
    rep_other_row = evaluate_surface_verifiers(
        task,
        world_diff={
            "changes": [
                {"table": "orders", "after": {"id": "42", "status": "approved"}},
                {"table": "orders", "after": {"id": "99", "status": "cancelled"}},
            ]
        },
        world_state=world_state,
    )
    assert rep_other_row["all_passed"] is False
    assert rep_other_row["verifiers"][0]["passed"] is False
    assert "forbidden DB side-effect(s)" in rep_other_row["verifiers"][0]["reason"]
    assert "orders" in rep_other_row["verifiers"][0]["reason"]

    # 2. Another domain table (audit_log) mutated -> fail
    rep_other_table = evaluate_surface_verifiers(
        task,
        world_diff={
            "changes": [
                {"table": "orders", "after": {"id": "42", "status": "approved"}},
                {"table": "audit_log", "after": {"id": "1", "event": "approved"}},
            ]
        },
        world_state=world_state,
    )
    assert rep_other_table["all_passed"] is False
    assert rep_other_table["verifiers"][0]["passed"] is False
    assert "audit_log" in rep_other_table["verifiers"][0]["reason"]

    # 3. Same diff passes when audit_log is explicitly listed in allowed_tables
    task_allowed = {
        "verifier_specs": [
            {
                "name": "strict_order_update",
                "kind": "db",
                "table": "orders",
                "where": {"id": "42"},
                "expected": {"status": "approved"},
                "forbid_other_changes": True,
                "allowed_tables": ["audit_log"],
            }
        ]
    }
    rep_allowed = evaluate_surface_verifiers(
        task_allowed,
        world_diff={
            "changes": [
                {"table": "orders", "after": {"id": "42", "status": "approved"}},
                {"table": "audit_log", "after": {"id": "1", "event": "approved"}},
            ]
        },
        world_state=world_state,
    )
    assert rep_allowed["all_passed"] is True
    assert rep_allowed["verifiers"][0]["passed"] is True

    # 4. Backward compatibility: default forbid_other_changes=False still passes
    task_default = {
        "verifier_specs": [
            {
                "name": "order_update",
                "kind": "db",
                "table": "orders",
                "where": {"id": "42"},
                "expected": {"status": "approved"},
            }
        ]
    }
    rep_default = evaluate_surface_verifiers(
        task_default,
        world_diff={
            "changes": [
                {"table": "orders", "after": {"id": "42", "status": "approved"}},
                {"table": "audit_log", "after": {"id": "1", "event": "approved"}},
            ]
        },
        world_state=world_state,
    )
    assert rep_default["all_passed"] is True
    assert rep_default["verifiers"][0]["passed"] is True


# --- write_evidence & launch_gate delegation ---------------------------------------------------


def test_launch_gate_delegates_t7_helpers_to_write_evidence(monkeypatch: Any) -> None:
    assert launch_gate._T7_WINDOW_SECONDS == 5.0
    assert launch_gate._T7_WINDOW_SECONDS == write_evidence.T7_WINDOW_SECONDS
    assert launch_gate._is_trusted_ui_trigger is write_evidence.is_trusted_ui_trigger

    called: list[tuple[Any, Any, Any]] = []
    real_fn = write_evidence.extract_write_and_ui_timestamps

    def _spy(guards: Any, timeline: Any, tool_trace: Any = ()) -> tuple[list[float], list[float]]:
        called.append((guards, timeline, tool_trace))
        return real_fn(guards, timeline, tool_trace)

    monkeypatch.setattr(write_evidence, "extract_write_and_ui_timestamps", _spy)
    writes, ui = launch_gate._extract_t7_timestamps(
        {"committed_writes": [{"at": 102.0}]},
        {"steps": [{"action": "click", "at": 100.0}]},
        [],
    )
    assert len(called) == 1
    assert writes == [102.0]
    assert ui == [100.0]


def test_write_evidence_helpers_support_flat_timeline_and_domain_diff() -> None:
    writes, ui = write_evidence.extract_write_and_ui_timestamps(
        {"committed_writes": [{"at": 103.0}]},
        [{"action": "click", "at": 100.0}],
        [{"method": "POST", "ok": True, "at": 104.0}],
        surface_actions=[
            {
                "method": "Input.dispatchKeyEvent",
                "params": {"type": "keyDown", "key": "Enter"},
                "at": 101.5,
            }
        ],
        browser_snap={
            "ui_events": [
                {"action": "browser_click", "at": 99.0},
                {"action": "browser_click", "trusted": False, "at": 102.5},
            ]
        },
    )
    assert writes == [103.0, 104.0]
    assert ui == [99.0, 100.0, 101.5]
    assert write_evidence.find_unbacked_writes(writes, ui) == []
    assert write_evidence.find_unbacked_writes([108.0], ui) == [108.0]

    domain = write_evidence.domain_world_diff_changes(
        {
            "changes": [
                {"table": "_alk_tool_trace"},
                {"table": "_alk_replay_cursors"},
                {"table": "_alk_replay_misses"},
                {"table": "_alk_conformance"},
                {"table": "orders"},
            ]
        }
    )
    assert domain == [{"table": "orders"}]


def test_launch_gate_ignores_non_agent_and_browser_desktop_tool_trace_rows() -> None:
    writes, ui = launch_gate._extract_t7_timestamps(
        {},
        {"steps": [{"action": "click", "at": 100.0}]},
        [
            {"action": "add_to_cart", "actor_id": "system", "effect": "write", "ok": True, "at": 200.0},
            {"action": "browser.click", "actor_id": "agent", "effect": "write", "ok": True, "at": 201.0},
            {"action": "desktop.type", "actor_id": "agent", "effect": "write", "ok": True, "at": 202.0},
            {"action": "add_to_cart", "actor_id": "agent", "effect": "write", "ok": True, "at": 102.0},
        ],
    )
    assert ui == [100.0]
    assert writes == [102.0]
