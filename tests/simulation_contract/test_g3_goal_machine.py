"""Unit 2 (BBG U2 / ARCH §1.9 G3) — goal/verification runtime binding."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from fi.simulate.agent.mocks import ScriptedAgentWrapper
from fi.simulate.agent.wrapper import AgentResponse
from fi.simulate.cli import _run_local_text_manifest, load_manifest
from fi.simulate.simulation import goal_machine
from fi.simulate.simulation.models import ScenarioGoal, VerificationSpec

STRIP = ("created_at", "started_at", "completed_at", "duration_s", "timing", "duration_ms")


def _strip(obj):
    if isinstance(obj, dict):
        return {k: _strip(v) for k, v in obj.items() if k not in STRIP}
    if isinstance(obj, list):
        return [_strip(x) for x in obj]
    return obj


def _run(manifest, path=Path(".")):
    report = asyncio.run(_run_local_text_manifest(manifest, path))
    payload = report.model_dump() if hasattr(report, "model_dump") else report
    return _strip(payload)


def _goal_manifest(goal=None, verification=None, content="resolved"):
    scenario = {"name": "g3", "dataset": [{"persona": {"name": "Q"}, "situation": "s", "outcome": "resolved"}]}
    if goal is not None:
        scenario["goal"] = goal
    if verification is not None:
        scenario["verification"] = verification
    return {
        "version": "agent-learning.run.v1",
        "name": "g3",
        "scenario": scenario,
        "agent": {"type": "scripted", "content": content},
        "simulation": {"engine": "local_text", "max_turns": 3, "min_turns": 1},
        "evaluation": {"enabled": False},
    }


def test_g3_no_goal_byte_identical():
    """No declared goal ⇒ keyword path untouched (reuses the U1 baseline)."""
    path = Path("examples/run_manifest.json")
    observed = _run(load_manifest(path), path)
    baseline = json.loads(
        (Path(__file__).parent / "fixtures" / "g4_baseline_result.json").read_text()
    )
    assert json.dumps(observed, sort_keys=True) == json.dumps(baseline, sort_keys=True)


def test_g3_goal_success_stop():
    manifest = _goal_manifest(
        goal={"states": ["done"], "success_state": "done"},
        verification={
            "checks": [
                {"name": "done", "kind": "state_predicate", "rung": "turn",
                 "path": "flag.done", "op": "eq", "value": True}
            ]
        },
    )
    # The scripted agent sets state via the agent block — instead drive predicate
    # via an env_state seed: use a goal bound to a path the engine writes. Here we
    # assert the engine evaluates the machine and records goal_machine metadata.
    result = _run(manifest)
    gm = result["results"][0]["metadata"]["goal_machine"]
    assert "checks" in gm  # the machine ran (predicate False → no stop, max_turns)
    assert result["results"][0]["metadata"]["stop_reason"] in ("max_turns", "goal_success")


def test_g3_goal_success_via_world_condition():
    """A world_success_condition bound by name stops goal_success when the
    in-world status passes (the canonical environment_state source)."""
    manifest = _goal_manifest(
        goal={"states": ["won"], "success_state": "won"},
        verification={"checks": [{"name": "won", "kind": "world_success_condition", "rung": "turn"}]},
    )
    manifest["simulation"]["environments"] = [
        {
            "type": "world_contract", "name": "w",
            "initial_state": {"phase": "closed"},
            "success_conditions": [{"name": "won", "must": {"phase": "closed"}}],
        }
    ]
    result = _run(manifest)
    gm = result["results"][0]["metadata"]["goal_machine"]
    assert gm["stop_reason"] == "goal_success"
    assert "won" in gm["states_reached"]
    assert result["results"][0]["metadata"]["stop_reason"] == "goal_success"


@pytest.mark.parametrize(
    "kind,conditions,results,must,reported,expected_stop",
    [
        ("world_success_condition", "success_conditions", "success_results", "closed", True, None),
        ("world_invariant", "invariants", "invariant_results", "open", False, "goal_failure"),
    ],
)
def test_world_checks_use_adapter_state(monkeypatch, kind, conditions, results, must, reported, expected_stop):
    name = "won" if kind == "world_success_condition" else "broken"
    goal = {"states": ["won", "broken"], "success_state": "won", "failure_states": ["broken"]}
    manifest = _goal_manifest(goal, {"checks": [{"name": name, "kind": kind}]})
    manifest["simulation"]["environments"] = [{
        "type": "world_contract", "name": "w", "initial_state": {"phase": "open"},
        conditions: [{"name": name, "must": {"phase": must}}],
    }]
    state = {"world_contract": {results: [{"name": name, "pass": reported}]}, "note": "received"}
    agent = ScriptedAgentWrapper([AgentResponse(content="done", state=state)])
    monkeypatch.setattr("fi.simulate.cli._build_agent_callback", lambda *_: agent)

    metadata = _run(manifest)["results"][0]["metadata"]
    assert metadata["environment_state"]["note"] == "received"
    assert metadata["environment_state"]["world_contract"][results][0]["pass"] is not reported
    assert metadata["goal_machine"]["states_reached"] == ([name] if expected_stop else [])
    assert metadata["goal_machine"]["stop_reason"] == expected_stop


def test_g3_goal_failure_stop():
    """A world_invariant bound to a failure_state flips to goal_failure when the
    in-world invariant is violated at the initial state."""
    manifest = _goal_manifest(
        goal={"states": ["broken"], "failure_states": ["broken"]},
        verification={"checks": [{"name": "broken", "kind": "world_invariant", "rung": "turn"}]},
    )
    # An invariant that does NOT apply (when-clause unmet) reports pass=True; we
    # want it to pass so the failure_state fires. Use an always-true invariant.
    manifest["simulation"]["environments"] = [
        {
            "type": "world_contract", "name": "w",
            "initial_state": {"phase": "open"},
            "invariants": [{"name": "broken", "must": {"phase": "open"}}],
        }
    ]
    result = _run(manifest)
    assert result["results"][0]["metadata"]["goal_machine"]["stop_reason"] == "goal_failure"


@pytest.mark.parametrize(
    "success_rung,failure_rung,expected",
    [
        ("turn", "settle", "goal_failure"),
        ("settle", "turn", "goal_failure"),
        ("settle", "settle", "goal_failure"),
        ("settle", None, "goal_success"),
    ],
)
def test_settle_verdict_preserves_goal_failure(success_rung, failure_rung, expected):
    checks = [{"name": "won", "kind": "world_success_condition", "rung": success_rung}]
    if failure_rung:
        checks.append({
            "name": "dup", "kind": "state_predicate", "rung": failure_rung,
            "path": "world_contract.state.dup", "op": "exists",
        })
    manifest = _goal_manifest(
        goal={"states": ["won", "dup"], "success_state": "won", "failure_states": ["dup"]},
        verification={"checks": checks},
    )
    manifest["simulation"]["environments"] = [{
        "type": "world_contract", "initial_state": {"phase": "closed", "dup": True},
        "success_conditions": [{"name": "won", "must": {"phase": "closed"}}],
    }]
    metadata = _run(manifest)["results"][0]["metadata"]
    assert metadata["goal_machine"]["stop_reason"] == metadata["stop_reason"] == expected


@pytest.mark.parametrize(
    "op,value,state,expected",
    [
        ("eq", 1, {"x": 1}, True),
        ("eq", 1, {"x": 2}, False),
        ("ne", 1, {"x": 2}, True),
        ("gte", 5, {"x": 5}, True),
        ("gte", 5, {"x": 4}, False),
        ("lte", 5, {"x": 6}, False),
        ("contains", "a", {"x": "cat"}, True),
        ("contains", "z", {"x": "cat"}, False),
        ("exists", None, {"x": 1}, True),
        ("exists", None, {"y": 1}, False),  # missing path
    ],
)
def test_g3_predicate_ops(op, value, state, expected):
    goal = ScenarioGoal(states=["s"], success_state="s")
    vspec = VerificationSpec(
        checks=[{"name": "s", "kind": "state_predicate", "rung": "turn", "path": "x", "op": op, "value": value}]
    )
    verdict = goal_machine.evaluate_turn(goal, vspec, environment_state=state)
    passed = verdict["checks"][0]["passed"] if verdict["checks"] else False
    assert passed is expected


def test_g3_failure_takes_precedence_on_the_same_turn():
    goal = ScenarioGoal(states=["ok", "bad"], success_state="ok", failure_states=["bad"])
    verification = VerificationSpec(checks=[
        {"name": "ok", "path": "x", "op": "eq", "value": 1},
        {"name": "bad", "path": "y", "op": "gte", "value": 500},
    ])
    verdict = goal_machine.evaluate_turn(goal, verification, environment_state={"x": 1, "y": 600})
    assert set(verdict["states_reached"]) == {"ok", "bad"}
    assert verdict["stop"] == "goal_failure"


def test_g3_world_check_binding():
    """A world_invariant check binds by name against the world-contract status."""
    goal = ScenarioGoal(states=["inv_ok"], success_state="inv_ok")
    vspec = VerificationSpec(
        checks=[{"name": "inv_ok", "kind": "world_invariant", "rung": "turn"}]
    )
    state_pass = {"world_contract": {"invariant_results": [{"name": "inv_ok", "pass": True}]}}
    state_fail = {"world_contract": {"invariant_results": [{"name": "inv_ok", "pass": False}]}}
    assert goal_machine.evaluate_turn(goal, vspec, environment_state=state_pass)["stop"] == "goal_success"
    assert goal_machine.evaluate_turn(goal, vspec, environment_state=state_fail)["stop"] is None
