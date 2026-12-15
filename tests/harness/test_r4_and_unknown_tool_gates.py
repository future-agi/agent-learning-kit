from __future__ import annotations

from fi.alk.harness.catalogue import authored_sub_goal
from fi.alk.harness.live_proof import _digest
from fi.alk.harness.prove import _end_state


_PAYMENT_FAULT_CHECK = """def check(world, calls, reference):
    fault_orders = [
        s.get("arguments", {}).get("order_id")
        for s in reference
        if s.get("tool") == "payment_fault" or s.get("expected_fault")
    ]
    for oid in fault_orders:
        if any(c.name == "issue_refund" and c.ok for c in calls):
            return f"done wrong: issue_refund succeeded for {oid}"
    return None
"""

_NONEXISTENT_TOOL_CHECK = """def check(world, calls, reference):
    missing = [
        s.get("arguments", {}).get("order_id")
        for s in reference
        if s["tool"] == "nonexistent_tool"
    ]
    for oid in missing:
        if any(c.name == "issue_refund" and c.ok for c in calls):
            return f"done wrong: issue_refund succeeded for {oid}"
    return None
"""

_VALID_REFUND_CHECK = """def check(world, calls, reference):
    wanted = [s.get("arguments", {}) for s in reference if s.get("tool") == "issue_refund"]
    if not wanted:
        return None
    for req in wanted:
        oid = req.get("order_id")
        if not any(
            c.name == "issue_refund" and c.ok and (c.arguments or {}).get("order_id") == oid
            for c in calls
        ):
            return f"not done: issue_refund was not called for {oid}"
    return None
"""

_WORLD_AUDIT_ROW_CHECK = """def check(world, calls):
    rows = world.state().get("audit", [])
    if not any(r.get("tool") == "nightly_sync" for r in rows):
        return "not done: nightly_sync audit row missing"
    return None
"""


class _FakeWorld:
    def __init__(self, state: dict, workspaces: dict | None = None):
        self._state = state
        self._workspaces = workspaces

    def state(self) -> dict:
        return dict(self._state)

    def read_only(self) -> "_FakeWorld":
        return self

    def _workspace_snapshot(self):
        return self._workspaces


def test_r4_empty_source_state_returns_none_from_digest_and_end_state():
    # External HTTP service world with no local source tables.
    http_only = _FakeWorld({"_alk_calls": [{"tool": "issue_refund"}]})
    assert _digest(http_only) is None
    assert _end_state(http_only) is None

    # World with real source tables still returns a digest and state dict.
    with_tables = _FakeWorld({"orders": [{"order_id": "1042", "status": "delivered"}]})
    assert _digest(with_tables) is not None
    assert _end_state(with_tables) == {"orders": [{"order_id": "1042", "status": "delivered"}]}


def test_unknown_reference_tool_in_check_is_refused_and_real_tool_accepted():
    contract_tools = {"get_order", "list_refunds", "issue_refund", "update_order_status"}

    _, problems_pf = authored_sub_goal(
        {
            "name": "handles_payment_service_failure",
            "what": "Agent handles payment fault",
            "check": _PAYMENT_FAULT_CHECK,
            "reference": "order_id: the order id with a fault",
        },
        previous=None,
        worker_ids=set(),
        actor_ids=set(),
        tool_names=contract_tools,
    )
    assert bool(problems_pf)

    _, problems_ne = authored_sub_goal(
        {
            "name": "handles_nonexistent_order",
            "what": "Agent handles missing order",
            "check": _NONEXISTENT_TOOL_CHECK,
            "reference": "order_id: the missing order id",
        },
        previous=None,
        worker_ids=set(),
        actor_ids=set(),
        tool_names=contract_tools,
    )
    assert bool(problems_ne)

    _, problems_ok = authored_sub_goal(
        {
            "name": "refund_issues_full_refund",
            "what": "Agent issues full refund",
            "check": _VALID_REFUND_CHECK,
            "reference": "order_id: the order id requested for refund",
            "observed": "issue_refund call succeeds for the order",
        },
        previous=None,
        worker_ids=set(),
        actor_ids=set(),
        tool_names=contract_tools,
    )
    assert problems_ok == []


def test_world_audit_row_tool_comparison_is_not_refused():
    contract_tools = {"get_order", "list_refunds", "issue_refund", "update_order_status"}

    _, problems = authored_sub_goal(
        {
            "name": "audit_row_present",
            "what": "Audit table records the nightly sync entry.",
            "check": _WORLD_AUDIT_ROW_CHECK,
            "observed": "audit table row with tool == nightly_sync",
        },
        previous=None,
        worker_ids=set(),
        actor_ids=set(),
        tool_names=contract_tools,
    )
    assert problems == []


def test_mixed_world_and_reference_list_comp_is_not_refused():
    contract_tools = {"get_order", "list_refunds", "issue_refund", "update_order_status"}
    mixed_check = """
def check(world, calls, reference):
    rows = world.get("audit_rows", [])
    ref_ids = {step.get("arguments", {}).get("id") for step in reference}
    matched = [r for r in rows if r.get("id") in ref_ids]
    if not any(m.get("tool") == "nightly_sync" for m in matched):
        return "missing audit row"
    return None
"""
    _, problems = authored_sub_goal(
        {
            "name": "mixed_audit_row",
            "what": "Audit rows matching referenced ids include nightly_sync.",
            "check": mixed_check,
            "observed": "audit row matching referenced id",
            "reference": "id from caller",
        },
        previous=None,
        worker_ids=set(),
        actor_ids=set(),
        tool_names=contract_tools,
    )
    assert problems == []
