"""Sequence expectations use the values a world's store or adopted handlers expose."""

from contextlib import closing
from decimal import Decimal

import pytest

from fi.alk.harness.contract import AgentContract, ToolSpec
from fi.alk.harness.world import SEQUENCE, GeneratedWorld, probe
from fi.alk.harness.world.expectations import check_state, unresolvable


def test_probe_checks_keyed_state_and_restores_it():
    contract = AgentContract(tools=[ToolSpec(name="cancel_order", args=["order_id"])])
    sequence = {
        "name": "cancel",
        "calls": [{"tool": "cancel_order", "arguments": {"order_id": "ORD-1"}}],
        "expect_state": {"orders.status": "cancelled"},
    }
    with closing(GeneratedWorld()) as world:
        world.state_object = {"orders": {"ORD-1": {"status": "open"}}}
        world.handlers["cancel_order"] = (
            "def handle(args, db):\n"
            "    order = db.state['orders'].get(args.get('order_id'))\n"
            "    if order is None:\n"
            "        raise ToolError('no such order')\n"
            "    order['status'] = 'cancelled'\n"
            "    return order['status']\n"
        )
        report = probe(world, contract, sequences=[sequence])
        result, = (result for result in report.results if result.kind == SEQUENCE)
        assert result.passed, result.detail
        assert world.state_object == {"orders": {"ORD-1": {"status": "open"}}}

        def interrupted_sequences():
            yield sequence
            raise RuntimeError("sequence stream stopped")

        with pytest.raises(RuntimeError, match="sequence stream stopped"):
            probe(world, contract, sequences=interrupted_sequences())
        assert world.state_object == {"orders": {"ORD-1": {"status": "open"}}}


def test_sequence_reports_an_unreadable_expectation():
    class Unreadable(dict):
        def items(self):
            raise ValueError("expectations unavailable")

    with closing(GeneratedWorld()) as world:
        report = probe(world, AgentContract(), sequences=[{"expect_state": Unreadable(a=1)}])
    failure, = report.failures
    assert failure.kind == SEQUENCE
    assert "expectations unavailable" in failure.detail


def test_scalar_and_keyed_collections_resolve_as_rows():
    state = {"skus": ["A", "B"], "orders": {"ORD-1": {"status": "open"}}}
    expected = {"skus.value": "A", "skus.count": 2, "orders.status": "open"}
    assert unresolvable(state, expected) == []
    assert check_state(state, expected) == []
    assert unresolvable(state, {"orders.missing": "x"})
    assert check_state(state, {"skus.value": "C"})


def test_boolean_and_numeric_expectations_match_database_values():
    state = {"s": [{"active": 1, "balance": 100.0, "amount": Decimal("5.00")}]}
    assert check_state(state, {"s.active": True, "s.balance": 100, "s.amount": 5}) == []
    assert check_state(state, {"s.active": False}) == [
        "s.active: no row has active=False; found 1"
    ]
    assert check_state({"s": [{"rate": Decimal("0.10")}]}, {"s.rate": 0.1}) == []
    flags = {"s": [{"active": "false"}, {"active": "true"}]}
    assert check_state(flags, {"s.active": [False, True]}) == []
    assert check_state(state, {"s.balance": [100, 101]}) == [
        "s.balance: no row has balance=101; found 100.0"
    ]
