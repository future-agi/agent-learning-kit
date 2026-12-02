"""The parts of `LaneReleases` that need no lane: what is published, what is served, and how a lease is given back."""

from __future__ import annotations

import queue
from types import SimpleNamespace

import pytest

from fi.alk.harness.contract import AgentContract
from fi.alk.harness import live_proof
from fi.alk.harness.lane_releases import _door_tools, _LaneCatalogue, _Lease, _unplayable
from fi.alk.harness.process_runtime import RuntimeEndpoint
from fi.alk.harness.proofs import unprovable_entry
from fi.alk.harness.scenario import Scenario, Step

CONTRACT = AgentContract.model_validate(
    {
        "agent": "orders",
        "real_use_cases": ["refund"],
        "tools": [
            {"name": "look_up", "args": ["order_id"], "arg_types": {"order_id": "str"}, "description": "Find an order."},
            {"name": "refund", "args": ["order_id", "amount"], "arg_types": {"order_id": "str", "amount": "float"}},
            {"name": "say", "args": ["text"]},
            {"name": "note", "args": ["order_id"]},
        ],
        "tool_entrypoints": [
            {"tool": "look_up", "mode": "import", "module": "m", "callable": "look_up", "effect": "read"},
            {"tool": "refund", "mode": "service", "endpoint": "/refunds/issue", "method": "post", "effect": "write"},
            {"tool": "say", "mode": "import", "module": "m", "callable": "say"},
            {"tool": "note", "mode": "service", "endpoint": "/orders/{id}/note", "method": "POST"},
        ],
    }
)
DRIVABLE = {"look_up": None, "refund": None, "say": None, "note": "its route takes a path parameter"}


def test_the_catalogue_publishes_drivable_tools_typed_and_names_a_call_as_the_hosted_lane_does():
    catalogue = _LaneCatalogue(CONTRACT, DRIVABLE, speaks=True)
    published = {tool.name: tool for tool in catalogue.published()}
    assert list(published) == ["look_up", "refund", "say", "say_"], "note is not drivable, and the speech tool moves off `say`"
    assert catalogue.speech_tool == "say_"
    assert published["refund"].input_schema["properties"] == {"order_id": {"type": "string"}, "amount": {"type": "number"}}
    # A route names the call (`<service>.<action>`); a tool with none is its own name. The effect is the contract's.
    assert (catalogue.world_action("refund"), catalogue.world_action("look_up")) == ("refunds.issue", "look_up")
    assert (catalogue.effect("refund"), catalogue.effect("look_up"), catalogue.effect("say")) == ("write", "read", "")
    assert catalogue.methods == {"refund": "POST"}, "the route's method, upper-cased"


def test_without_a_customer_there_is_no_speech_tool():
    catalogue = _LaneCatalogue(CONTRACT, DRIVABLE, speaks=False)
    assert catalogue.speech_tool is None and "say_" not in {tool.name for tool in catalogue.published()}


def _scenario(*tools: str) -> Scenario:
    return Scenario(name="s", solution=[Step(tool=tool) for tool in tools])


def test_a_scenario_is_served_when_the_build_proved_or_kept_it_and_every_solution_tool_is_drivable():
    proved = {**unprovable_entry("x"), "proved": True}
    kept = {**unprovable_entry("x"), "kept_as_written": True, "assumed": ["look_up"], "blocked_reason": "solution_assumed"}
    assert _unplayable(proved, _scenario("refund"), DRIVABLE) == ""
    assert _unplayable(kept, _scenario("look_up", "refund"), DRIVABLE) == ""
    assert _unplayable(kept, _scenario(), DRIVABLE) == ""


def test_a_scenario_is_not_served_when_unproved_or_when_a_solution_tool_cannot_be_driven():
    kept = {**unprovable_entry("x"), "kept_as_written": True, "blocked_reason": "solution_assumed"}
    assert _unplayable(None, _scenario("refund"), DRIVABLE).startswith("not proved")
    assert _unplayable(unprovable_entry("broken"), _scenario("refund"), DRIVABLE).startswith("not proved")
    assert "note (its route takes a path parameter)" in _unplayable(kept, _scenario("look_up", "note"), DRIVABLE)
    assert "ghost (it is not a tool of this agent)" in _unplayable(kept, _scenario("ghost"), DRIVABLE)


def test_a_lease_gives_its_lane_back_once_and_closes_the_handler_child_once():
    lanes: queue.Queue = queue.Queue()
    lease = _Lease(lanes, "lane-0")
    closed = []
    lease.child = SimpleNamespace(close=lambda: closed.append(1))
    lease.release()
    lease.release()
    assert lanes.get_nowait() == "lane-0" and lanes.empty() and closed == [1]


def test_a_lane_that_did_not_come_back_healthy_is_not_offered_again():
    lanes: queue.Queue = queue.Queue()
    lease = _Lease(lanes, "lane-0")
    lease.sound = False
    lease.release()
    assert lanes.empty()


@pytest.mark.parametrize(
    "reason",
    # Each way a case is kept as written other than "the proof's lane could not run the reference's tools": a model's
    # judgment of the case, a case that predates a rule, controls no lane ran, a case only a judge grades, a proof left to
    # the runtime. None says the reference ran and the checks told it from a wrong run, which is what a reward rests on.
    ["policy_conflict", "no_negative_control", "control_misses_case_goal", "control_not_run", "judged_only", "proof_deferred"],
)
def test_a_scenario_kept_as_written_for_any_other_reason_is_not_served(reason):
    kept = {**unprovable_entry("a model judged it"), "kept_as_written": True, "blocked_reason": reason}
    why = _unplayable(kept, _scenario("refund"), DRIVABLE)
    assert reason in why and why.startswith("kept as written"), why
    # The same scenario, kept only because its reference's tool could not run in the proof's lane, is served.
    assumed = {**kept, "blocked_reason": "solution_assumed", "assumed": ["refund"]}
    assert _unplayable(assumed, _scenario("refund"), DRIVABLE) == ""


def test_a_scenario_with_no_recorded_reason_is_not_served_as_kept_as_written():
    assert _unplayable({"kept_as_written": True}, _scenario("refund"), DRIVABLE).startswith("kept as written")


def test_a_tool_only_an_mcp_toolbox_serves_is_not_offered_to_a_trainer(monkeypatch):
    """`drivable_tools` counts a toolbox tool drivable, but the door an episode plays through never calls one."""
    contract = AgentContract.model_validate(
        {
            "agent": "orders",
            "real_use_cases": ["find"],
            "tools": [{"name": "find_user"}, {"name": "refund"}],
            "tool_entrypoints": [
                {"tool": "find_user", "mode": "service", "service": "toolbox", "method": "POST"},
                {"tool": "refund", "mode": "service", "endpoint": "/refunds/issue", "method": "POST"},
            ],
        }
    )
    monkeypatch.setattr(live_proof, "mcp_request", lambda *args, **kwargs: {"result": {"tools": [{"name": "find_user"}]}})
    endpoints = {"mcp_toolbox": RuntimeEndpoint(capability="mcp_toolbox", protocol="http", address="http://127.0.0.1:9")}
    offered = _door_tools(contract, {"find_user": None, "refund": "some other reason"}, endpoints)
    assert "toolbox" in offered["find_user"] and offered["refund"] == "some other reason"
    # With no toolbox in the lane, nothing is taken away.
    assert _door_tools(contract, {"find_user": None, "refund": None}, {}) == {"find_user": None, "refund": None}
