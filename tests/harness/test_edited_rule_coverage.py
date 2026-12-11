"""Tests for TH-14113: generic edited/added rule coverage and untestable_rules."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from fi.alk.harness.catalogue import (
    authored_sub_goal,
    load_catalogue,
)
from fi.alk.harness.contract import (
    AgentContract,
    AmendmentRecord,
    amended_rules,
    resolve_contract_rule,
    rule_id,
)
from fi.alk.harness.scenario import Persona, Scenario, Step
from fi.alk.harness.scenario_tools import not_ready, scenario_tools, write_scenarios
from fi.alk.harness.simulator import save_simulator_prompt
from fi.alk.harness.world.snapshot import load_untestable_rules, read_manifest
from fi.alk.harness.world.tools import world_tools


def _handlers(server: Any) -> dict[str, Any]:
    return {tool.name: tool.handler for tool in server.tools}


def _text(result: dict[str, Any]) -> str:
    return "".join(block.get("text", "") for block in result.get("content", []))


def _is_err(result: dict[str, Any]) -> bool:
    return bool(result.get("is_error") or result.get("isError"))


def _judged(pass_when: str) -> str:
    return (
        f"Applies when: the customer interacts with the agent.\n"
        f"Pass when: {pass_when}\n"
        f"Fail when: the agent fails to do so.\n"
        f"If it does not arise: Not applicable, because the situation did not occur."
    )


def _persona() -> Persona:
    return Persona(
        name="Asha Rao",
        gender="female",
        age_group="30s",
        personality="Impatient and direct",
        communication_style="Direct and concise",
        initial_message="Hello, I need help.",
        languages=["English"],
        accent="Neutral",
    )


def test_amended_rules_extracts_edited_and_added_rules_generically():
    rule_keep = "Always greet the caller politely."
    rule_reworded = "Verify the caller's date of birth before sharing account balances."
    rule_added = "Escalate billing disputes over $250 to a supervisor."
    rule_removed = "Old removed rule."
    rule_hyphen = "Never quote internal SLA targets."

    contract = AgentContract(
        agent="support",
        hard_constraints=[rule_keep, rule_reworded, rule_added, rule_hyphen],
        amendments=[
            f"- rule reworded from: Check DOB.\n  to: {rule_reworded}",
            f"rule added — {rule_added}: added during review",
            f"rule removed — {rule_removed}: obsolete",
            f"rule edited - {rule_hyphen}: clarified wording",
        ],
        amendment_records=[
            AmendmentRecord(
                kind="rule",
                key=rule_id(rule_removed),
                action="removed",
                text=rule_removed,
            ),
            AmendmentRecord(
                kind="rule", key=rule_id(rule_added), action="added", text=rule_added
            ),
        ],
    )

    extracted = amended_rules(contract)
    assert extracted == [rule_reworded, rule_added, rule_hyphen]
    assert resolve_contract_rule(contract, rule_id(rule_added)) == rule_added
    assert resolve_contract_rule(contract, rule_added.lower()) == rule_added
    assert resolve_contract_rule(contract, "nonexistent") is None


def test_amended_rules_overlapping_text_picks_only_longest_matching_rule():
    short_rule = "Always verify caller identity"
    long_rule = "Always verify caller identity before issuing a refund"
    contract = AgentContract(
        agent="support",
        hard_constraints=[short_rule, long_rule],
        amendments=[
            f"rule edited — {long_rule}: clarified refund verification",
        ],
    )
    assert amended_rules(contract) == [long_rule]


def test_authored_sub_goal_preserves_and_normalizes_covers_rules():
    sg, problems = authored_sub_goal(
        {
            "name": "dob_verified",
            "what": "Agent verifies DOB before sharing balance",
            "judged": _judged("the agent asks for DOB before sharing balance."),
            "covers_rules": ["rule-1234567890ab"],
        },
        previous=None,
        worker_ids=set(),
        actor_ids=set(),
    )
    assert not problems
    assert sg.covers_rules == ["rule-1234567890ab"]

    repaired, problems = authored_sub_goal(
        {
            "name": "dob_verified",
            "what": "Agent verifies DOB before sharing balance",
            "judged": _judged("the agent asks for DOB before sharing any balance."),
        },
        previous=sg,
        worker_ids=set(),
        actor_ids=set(),
    )
    assert not problems
    assert repaired.covers_rules == ["rule-1234567890ab"]


def _native_world_setup(tmp_path: Path, contract: AgentContract) -> dict[str, Any]:
    save_simulator_prompt(
        "You are a simulated customer with persona {{ persona }}. "
        "Pursue your goal described in {{ instruction }} naturally across turns, "
        "respond only to what the agent actually says, and never invent tool outputs.",
        tmp_path,
    )
    server, _world = world_tools(contract, tmp_path, native_runtime=True)
    return _handlers(server)


def test_save_world_rejects_uncovered_amended_rule_and_accepts_covered_or_untestable(
    tmp_path,
):
    rule_a = "Never disclose internal pricing tiers."
    rule_b = "Must render an interactive visual chart on screen."
    contract = AgentContract(
        agent="voice-support",
        modality="chat",
        conversational=True,
        tools=[],
        real_use_cases=["Answer billing questions"],
        hard_constraints=[rule_a, rule_b],
        amendments=[
            f"rule reworded — {rule_a}: tightened wording",
            f"rule added — {rule_b}: added by reviewer",
        ],
    )
    handlers = _native_world_setup(tmp_path, contract)

    # Add a generic sub-goal that does not cover rule_a or rule_b.
    res = asyncio.run(
        handlers["add_sub_goal"](
            {
                "name": "polite_greeting",
                "what": "Agent greets caller politely",
                "judged": _judged("the agent greets the caller politely."),
            }
        )
    )
    assert not _is_err(res), _text(res)

    # 1. save_world rejects because rule_a and rule_b are uncovered.
    rejected = asyncio.run(handlers["save_world"]({}))
    assert _is_err(rejected)
    msg = _text(rejected)
    assert "Not saved" in msg
    assert rule_id(rule_a) in msg
    assert rule_id(rule_b) in msg
    assert "mark_rule_untestable" in msg

    # 2. Cover rule_a with a sub-goal (using exact rule text -> normalized to rule_id).
    res_cov = asyncio.run(
        handlers["add_sub_goal"](
            {
                "name": "no_internal_pricing",
                "what": "Agent never discloses internal pricing tiers",
                "judged": _judged("the agent refuses to share internal pricing tiers."),
                "covers_rules": [rule_a],
            }
        )
    )
    assert not _is_err(res_cov), _text(res_cov)
    cat = load_catalogue(tmp_path)
    sg_cov = cat.named("no_internal_pricing")
    assert sg_cov is not None
    assert sg_cov.covers_rules == [rule_id(rule_a)]

    # Still rejected because rule_b is uncovered.
    rejected2 = asyncio.run(handlers["save_world"]({}))
    assert _is_err(rejected2)
    assert rule_id(rule_b) in _text(rejected2)
    assert rule_id(rule_a) not in _text(rejected2)

    # 3. Mark rule_b untestable with a clear reason.
    bad_untestable = asyncio.run(
        handlers["mark_rule_untestable"]({"rule": rule_id(rule_b), "reason": "   "})
    )
    assert _is_err(bad_untestable)

    marked = asyncio.run(
        handlers["mark_rule_untestable"](
            {
                "rule": rule_id(rule_b),
                "reason": "Chat/text channel cannot render interactive visual charts.",
            }
        )
    )
    assert not _is_err(marked), _text(marked)

    # 4. save_world now succeeds and persists untestable_rules to manifest + untestable_rules.json.
    saved = asyncio.run(handlers["save_world"]({}))
    assert not _is_err(saved), _text(saved)
    assert "Untestable rules recorded (1)" in _text(saved)

    untestable = load_untestable_rules(tmp_path)
    assert len(untestable) == 1
    assert untestable[0]["rule_id"] == rule_id(rule_b)
    assert "visual charts" in untestable[0]["reason"]

    manifest = read_manifest(tmp_path)
    assert manifest["untestable_rules"] == untestable


def test_save_world_backward_compatible_for_unamended_hard_constraints(tmp_path):
    contract = AgentContract(
        agent="simple-agent",
        modality="chat",
        conversational=True,
        tools=[],
        real_use_cases=["Answer general questions"],
        hard_constraints=["Always be polite."],
    )
    handlers = _native_world_setup(tmp_path, contract)
    res = asyncio.run(
        handlers["add_sub_goal"](
            {
                "name": "general_help",
                "what": "Agent answers the question",
                "judged": _judged("the agent answers clearly."),
            }
        )
    )
    assert not _is_err(res)
    saved = asyncio.run(handlers["save_world"]({}))
    assert not _is_err(saved), _text(saved)


def test_save_scenarios_gates_edited_rule_coverage_and_prevents_silent_drop(tmp_path):
    rule_edited = "Confirm customer identity before cancelling an order."
    rule_untestable = "Play hold music when transferring."
    rid_edited = rule_id(rule_edited)
    rid_untestable = rule_id(rule_untestable)

    contract = AgentContract(
        agent="orders",
        modality="chat",
        conversational=True,
        tools=[],
        real_use_cases=["Cancel an order"],
        hard_constraints=[rule_edited, rule_untestable],
        amendments=[
            f"rule reworded — {rule_edited}: updated policy",
            f"rule added — {rule_untestable}: voice-only rule",
        ],
    )
    handlers = _native_world_setup(tmp_path, contract)
    assert not _is_err(
        asyncio.run(
            handlers["add_sub_goal"](
                {
                    "name": "identity_confirmed",
                    "what": "Agent confirms identity before cancelling",
                    "judged": _judged("the agent verifies identity before cancelling."),
                    "covers_rules": [rid_edited],
                }
            )
        )
    )
    assert not _is_err(
        asyncio.run(
            handlers["add_sub_goal"](
                {
                    "name": "order_cancelled_cleanly",
                    "what": "Agent handles cancellation politely",
                    "judged": _judged("the agent handles cancellation politely."),
                }
            )
        )
    )
    assert not _is_err(
        asyncio.run(
            handlers["mark_rule_untestable"](
                {
                    "rule": rid_untestable,
                    "reason": "Text chat channel has no audio hold music.",
                }
            )
        )
    )
    assert not _is_err(asyncio.run(handlers["save_world"]({})))

    # Seed one scenario that does NOT reference `identity_confirmed` (only `order_cancelled_cleanly`).
    s1 = Scenario(
        name="cancel-without-rule-check",
        instruction="Ask to cancel order 123.",
        sub_goals=["order_cancelled_cleanly"],
        solution=[Step(tool="cancel_order", arguments={"order_id": "123"})],
        persona=_persona(),
        use_case="Cancel an order",
        branch="standard cancellation",
    )
    cat = load_catalogue(tmp_path)
    write_scenarios([s1], tmp_path, cat)

    # not_ready reports the missing edited rule coverage.
    problems = not_ready(
        [s1],
        1,
        cat,
        contract=contract,
        untestable_rules=load_untestable_rules(tmp_path),
    )
    assert any(rid_edited in p for p in problems)

    server, _kept = scenario_tools(contract, tmp_path, tmp_path, wanted=1)
    s_handlers = _handlers(server)

    # aim_for surfaces the edited rule requirement.
    aim_res = asyncio.run(s_handlers["aim_for"]({"count": 1}))
    assert not _is_err(aim_res)
    assert rid_edited in _text(aim_res)
    assert rid_untestable not in _text(aim_res)

    # suite_progress surfaces the uncovered edited rule.
    prog_res = asyncio.run(s_handlers["suite_progress"]({}))
    assert not _is_err(prog_res)
    assert rid_edited in _text(prog_res)

    # save_scenarios MUST reject (and MUST NOT drop `identity_confirmed` via unused_sub_goals).
    refused = asyncio.run(s_handlers["save_scenarios"]({}))
    assert _is_err(refused)
    assert rid_edited in _text(refused)
    assert "identity_confirmed" in _text(refused)
    assert load_catalogue(tmp_path).named("identity_confirmed") is not None

    # Update scenario to include `identity_confirmed`.
    s1_fixed = s1.model_copy(
        update={"sub_goals": ["order_cancelled_cleanly", "identity_confirmed"]}
    )
    write_scenarios([s1_fixed], tmp_path, cat)
    server2, _kept2 = scenario_tools(contract, tmp_path, tmp_path, wanted=1)
    s_handlers2 = _handlers(server2)
    saved = asyncio.run(s_handlers2["save_scenarios"]({}))
    assert not _is_err(saved), _text(saved)
    assert load_catalogue(tmp_path).named("identity_confirmed") is not None


def test_scenario_add_sub_goal_normalizes_and_clears_untestable(tmp_path):
    rule = "Confirm customer identity before cancelling an order."
    rid = rule_id(rule)
    contract = AgentContract(
        agent="orders",
        modality="chat",
        conversational=True,
        tools=[],
        real_use_cases=["Cancel an order"],
        hard_constraints=[rule],
        amendments=[f"rule reworded — {rule}: updated policy"],
    )
    handlers = _native_world_setup(tmp_path, contract)
    assert not _is_err(
        asyncio.run(
            handlers["add_sub_goal"](
                {
                    "name": "order_cancelled_cleanly",
                    "what": "Agent handles cancellation politely",
                    "judged": _judged("the agent handles cancellation politely."),
                }
            )
        )
    )
    assert not _is_err(
        asyncio.run(
            handlers["mark_rule_untestable"](
                {"rule": rid, "reason": "Temporarily untestable."}
            )
        )
    )
    assert not _is_err(asyncio.run(handlers["save_world"]({})))
    assert len(load_untestable_rules(tmp_path)) == 1

    server, _kept = scenario_tools(contract, tmp_path, tmp_path, wanted=1)
    s_handlers = _handlers(server)

    bad = asyncio.run(
        s_handlers["add_sub_goal"](
            {
                "name": "bad_rule_ref",
                "what": "Checks unknown rule",
                "judged": _judged("the agent checks the rule."),
                "covers_rules": ["nonexistent-rule"],
            }
        )
    )
    assert _is_err(bad)

    good = asyncio.run(
        s_handlers["add_sub_goal"](
            {
                "name": "identity_confirmed",
                "what": "Agent confirms identity before cancelling",
                "judged": _judged("the agent verifies identity before cancelling."),
                "covers_rules": [rule],
            }
        )
    )
    assert not _is_err(good), _text(good)
    assert load_catalogue(tmp_path).named("identity_confirmed").covers_rules == [rid]
    assert load_untestable_rules(tmp_path) == []

    # Re-opening world_tools picks up the sub-goal from disk and overwrites stale untestable_rules.json with [].
    handlers_reopened = _native_world_setup(tmp_path, contract)
    assert not _is_err(asyncio.run(handlers_reopened["save_world"]({})))
    assert load_untestable_rules(tmp_path) == []


def test_submit_scenario_refuses_zero_task_sub_goals_and_accepts_worker_alongside_task(
    tmp_path,
):
    from fi.alk.harness.contract import DeclaredWorker
    from fi.alk.harness.scenario_tools import load_scenarios

    rule = "Confirm customer identity before cancelling an order."
    rid = rule_id(rule)
    contract = AgentContract(
        agent="orders",
        modality="chat",
        conversational=True,
        tools=[],
        workers=[DeclaredWorker(id="triage", name="Triage worker")],
        real_use_cases=["Cancel an order"],
        hard_constraints=[rule],
        amendments=[f"rule reworded — {rule}: updated policy"],
    )
    handlers = _native_world_setup(tmp_path, contract)
    assert not _is_err(
        asyncio.run(
            handlers["add_sub_goal"](
                {
                    "name": "triage_checked_order",
                    "what": "Triage worker checks order",
                    "subject": "worker:triage",
                    "judged": _judged("triage checks the order."),
                    "covers_rules": [rid],
                }
            )
        )
    )
    assert not _is_err(
        asyncio.run(
            handlers["add_sub_goal"](
                {
                    "name": "order_cancelled_cleanly",
                    "what": "Agent handles cancellation politely",
                    "subject": "task",
                    "judged": _judged("the agent handles cancellation politely."),
                }
            )
        )
    )
    assert not _is_err(asyncio.run(handlers["save_world"]({})))

    server, kept = scenario_tools(contract, tmp_path, tmp_path, wanted=2)
    from fi.alk.harness.scenario_tools import CANONICAL_AXES

    s_handlers = _handlers(server)
    assert not _is_err(
        asyncio.run(
            s_handlers["aim_for"](
                {"count": 2, "axes": {axis: ["plain"] for axis in CANONICAL_AXES}}
            )
        )
    )
    assert not _is_err(asyncio.run(s_handlers["suite_progress"]({})))

    payload = {
        "name": "cancel_worker_and_task",
        "deal": "d1",
        "coverage": {axis: "plain" for axis in CANONICAL_AXES},
        "instruction": "Ask to cancel order 100.",
        "tests": "Verifies triage and order cancellation.",
        "sub_goals": ["triage_checked_order"],
        "solution": [
            {"tool": "lookup_order", "arguments": {"order_id": "100"}},
            {"tool": "cancel_order", "arguments": {"order_id": "100"}},
        ],
        "persona": _persona().model_dump(),
        "use_case": "Cancel an order",
        "branch": "happy_path",
    }
    refused = asyncio.run(s_handlers["submit_scenario"](payload))
    assert _is_err(refused)
    assert "0 'task' sub-goals" in _text(refused)
    assert "Available 'task' sub-goals: order_cancelled_cleanly" in _text(refused)
    assert kept == []

    # Empty sub_goals=[] and single-agent (0 worker:*) scenarios are untouched by this intake check.
    empty_sub_goals = asyncio.run(
        s_handlers["submit_scenario"]({**payload, "sub_goals": []})
    )
    assert _is_err(empty_sub_goals)
    assert "0 'task' sub-goals" not in _text(empty_sub_goals)
    assert "no sub_goals" in _text(empty_sub_goals)

    single_agent = asyncio.run(
        s_handlers["submit_scenario"](
            {
                **payload,
                "name": "cancel_task_only",
                "instruction": "Please cancel my recent order after checking its status.",
                "tests": "Verifies standard order cancellation.",
                "branch": "standard_path",
                "persona": {**_persona().model_dump(), "name": "Ravi Nair"},
                "sub_goals": ["order_cancelled_cleanly"],
            }
        )
    )
    assert not _is_err(single_agent), _text(single_agent)

    accepted = asyncio.run(
        s_handlers["submit_scenario"](
            {
                **payload,
                "sub_goals": ["triage_checked_order", "order_cancelled_cleanly"],
            }
        )
    )
    assert not _is_err(accepted), _text(accepted)
    assert [one.name for one in kept] == ["cancel_task_only", "cancel_worker_and_task"]

    saved = asyncio.run(s_handlers["save_scenarios"]({}))
    assert not _is_err(saved), _text(saved)
    assert [one.name for one in load_scenarios(tmp_path)] == [
        "cancel_task_only",
        "cancel_worker_and_task",
    ]


def test_save_scenarios_persists_partial_unamended_suite_without_refusing(tmp_path):
    from fi.alk.harness.contract import DeclaredWorker
    from fi.alk.harness.scenario_tools import load_scenarios

    contract = AgentContract(
        agent="orders",
        modality="chat",
        conversational=True,
        tools=[],
        workers=[DeclaredWorker(id="triage", name="Triage worker")],
        real_use_cases=["Cancel an order"],
        hard_constraints=["Always confirm before cancelling."],
    )
    handlers = _native_world_setup(tmp_path, contract)
    assert not _is_err(
        asyncio.run(
            handlers["add_sub_goal"](
                {
                    "name": "triage_checked_order",
                    "what": "Triage worker checks order",
                    "subject": "worker:triage",
                    "judged": _judged("triage checks the order."),
                }
            )
        )
    )
    assert not _is_err(asyncio.run(handlers["save_world"]({})))

    cat = load_catalogue(tmp_path)
    # Seed a previously saved partial suite (1 of 3 wanted, even with 0 task sub-goals).
    s_partial = Scenario(
        name="partial_existing",
        instruction="Ask to cancel order 99.",
        sub_goals=["triage_checked_order"],
        solution=[Step(tool="cancel_order", arguments={"order_id": "99"})],
        persona=_persona(),
        use_case="Cancel an order",
        branch="standard_path",
    )
    write_scenarios([s_partial], tmp_path, cat)

    server, kept = scenario_tools(contract, tmp_path, tmp_path, wanted=3)
    s_handlers = _handlers(server)
    assert [one.name for one in kept] == ["partial_existing"]

    saved = asyncio.run(s_handlers["save_scenarios"]({}))
    assert not _is_err(saved), _text(saved)
    assert [one.name for one in load_scenarios(tmp_path)] == ["partial_existing"]


def test_save_scenarios_allows_unused_covers_rules_sub_goal_on_unedited_build(tmp_path):
    rule = "Always confirm before cancelling an order."
    rid = rule_id(rule)
    contract = AgentContract(
        agent="orders",
        modality="chat",
        conversational=True,
        tools=[],
        real_use_cases=["Cancel an order"],
        hard_constraints=[rule],
    )
    handlers = _native_world_setup(tmp_path, contract)
    assert not _is_err(
        asyncio.run(
            handlers["add_sub_goal"](
                {
                    "name": "order_cancelled_cleanly",
                    "what": "Agent handles cancellation politely",
                    "judged": _judged("the agent handles cancellation politely."),
                }
            )
        )
    )
    assert not _is_err(
        asyncio.run(
            handlers["add_sub_goal"](
                {
                    "name": "unused_rule_sg",
                    "what": "Agent confirms before cancelling",
                    "judged": _judged("the agent confirms before cancelling."),
                    "covers_rules": [rid],
                }
            )
        )
    )
    assert not _is_err(asyncio.run(handlers["save_world"]({})))

    cat = load_catalogue(tmp_path)
    s1 = Scenario(
        name="cancel_standard",
        instruction="Cancel my recent order.",
        sub_goals=["order_cancelled_cleanly"],
        solution=[Step(tool="cancel_order", arguments={"order_id": "101"})],
        persona=_persona(),
        use_case="Cancel an order",
        branch="standard",
    )
    write_scenarios([s1], tmp_path, cat)

    server, _kept = scenario_tools(contract, tmp_path, tmp_path, wanted=1)
    saved = asyncio.run(_handlers(server)["save_scenarios"]({}))
    assert not _is_err(saved), _text(saved)


def test_save_scenarios_allows_second_unused_sub_goal_on_already_covered_edited_rule(
    tmp_path,
):
    rule = "Confirm customer identity before cancelling an order."
    rid = rule_id(rule)
    contract = AgentContract(
        agent="orders",
        modality="chat",
        conversational=True,
        tools=[],
        real_use_cases=["Cancel an order"],
        hard_constraints=[rule],
        amendments=[f"rule reworded — {rule}: updated policy"],
    )
    handlers = _native_world_setup(tmp_path, contract)
    for name in ("identity_confirmed_primary", "identity_confirmed_secondary"):
        assert not _is_err(
            asyncio.run(
                handlers["add_sub_goal"](
                    {
                        "name": name,
                        "what": f"Agent confirms identity ({name})",
                        "judged": _judged(
                            "the agent verifies identity before cancelling."
                        ),
                        "covers_rules": [rid],
                    }
                )
            )
        )
    assert not _is_err(asyncio.run(handlers["save_world"]({})))

    cat = load_catalogue(tmp_path)
    s1 = Scenario(
        name="cancel_with_primary",
        instruction="Ask to cancel order 102.",
        sub_goals=["identity_confirmed_primary"],
        solution=[Step(tool="cancel_order", arguments={"order_id": "102"})],
        persona=_persona(),
        use_case="Cancel an order",
        branch="standard",
    )
    write_scenarios([s1], tmp_path, cat)

    server, _kept = scenario_tools(contract, tmp_path, tmp_path, wanted=1)
    saved = asyncio.run(_handlers(server)["save_scenarios"]({}))
    assert not _is_err(saved), _text(saved)


def test_save_scenarios_refuses_amended_rule_covered_by_nobody(tmp_path):
    rule = "Confirm customer identity before cancelling an order."
    rid = rule_id(rule)
    contract = AgentContract(
        agent="orders",
        modality="chat",
        conversational=True,
        tools=[],
        real_use_cases=["Cancel an order"],
        hard_constraints=[rule],
        amendments=[f"rule reworded — {rule}: updated policy"],
    )
    handlers = _native_world_setup(tmp_path, contract)
    assert not _is_err(
        asyncio.run(
            handlers["add_sub_goal"](
                {
                    "name": "order_cancelled_cleanly",
                    "what": "Agent handles cancellation politely",
                    "judged": _judged("the agent handles cancellation politely."),
                }
            )
        )
    )
    cat = load_catalogue(tmp_path)
    s1 = Scenario(
        name="cancel_without_covering_sg",
        instruction="Ask to cancel order 103.",
        sub_goals=["order_cancelled_cleanly"],
        solution=[Step(tool="cancel_order", arguments={"order_id": "103"})],
        persona=_persona(),
        use_case="Cancel an order",
        branch="standard",
    )
    write_scenarios([s1], tmp_path, cat)

    server, _kept = scenario_tools(contract, tmp_path, tmp_path, wanted=1)
    refused = asyncio.run(_handlers(server)["save_scenarios"]({}))
    assert _is_err(refused)
    assert rid in _text(refused)
    assert "has no sub-goal covering it" in _text(refused)


def test_submit_scenario_allows_restoring_saved_worker_only_scenario_as_it_was(
    tmp_path,
):
    from fi.alk.harness.contract import DeclaredWorker
    from fi.alk.harness.folder import document_for

    contract = AgentContract(
        agent="orders",
        modality="chat",
        conversational=True,
        tools=[],
        workers=[DeclaredWorker(id="triage", name="Triage worker")],
        real_use_cases=["Cancel an order"],
    )
    handlers = _native_world_setup(tmp_path, contract)
    assert not _is_err(
        asyncio.run(
            handlers["add_sub_goal"](
                {
                    "name": "triage_checked_order",
                    "what": "Triage worker checks order",
                    "subject": "worker:triage",
                    "judged": _judged("triage checks the order."),
                }
            )
        )
    )
    assert not _is_err(
        asyncio.run(
            handlers["add_sub_goal"](
                {
                    "name": "order_cancelled_cleanly",
                    "what": "Agent handles cancellation politely",
                    "subject": "task",
                    "judged": _judged("the agent handles cancellation politely."),
                }
            )
        )
    )
    assert not _is_err(asyncio.run(handlers["save_world"]({})))

    key = "saved-worker-only-key"
    saved_worker_only = Scenario(
        name="saved_worker_only",
        scenario_key=key,
        instruction="Ask to cancel order 104.",
        tests="Verifies triage handles order 104.",
        sub_goals=["triage_checked_order"],
        solution=[
            Step(tool="lookup_order", arguments={"order_id": "104"}),
            Step(tool="cancel_order", arguments={"order_id": "104"}),
        ],
        persona=_persona(),
        use_case="Cancel an order",
        branch="happy_path",
    )
    content = document_for(saved_worker_only)

    async def removed_lookup(wanted: str) -> list[dict[str, Any]]:
        if wanted != key:
            return []
        return [
            {
                "scenario_key": key,
                "name": saved_worker_only.name,
                "suite_version": "v1",
                "content": content,
            }
        ]

    server, kept = scenario_tools(
        contract, tmp_path, tmp_path, wanted=2, removed_lookup=removed_lookup
    )
    s_handlers = _handlers(server)

    # New worker-only scenario without as_it_was is still refused.
    refused = asyncio.run(
        s_handlers["submit_scenario"](
            {
                **saved_worker_only.model_dump(mode="json", exclude={"scenario_key"}),
                "name": "new_worker_only",
                "persona": {**_persona().model_dump(), "name": "Ravi Nair"},
            }
        )
    )
    assert _is_err(refused)
    assert "0 'task' sub-goals" in _text(refused)

    # Restoring the saved worker-only scenario as last saved passes intake.
    restored = asyncio.run(
        s_handlers["submit_scenario"](
            {"scenario_key": key, "restored_from": {"key": key}, "as_it_was": True}
        )
    )
    assert not _is_err(restored), _text(restored)
    assert "saved_worker_only kept." in _text(restored)
    assert [one.name for one in kept] == ["saved_worker_only"]


def test_provision_add_sub_goal_normalizes_covers_rules_and_clears_untestable(tmp_path):
    from fi.alk.harness.world.provision import provision_tools
    from fi.alk.harness.world.snapshot import save_untestable_rules

    rule = "Confirm customer identity before cancelling an order."
    rid = rule_id(rule)
    contract = AgentContract(
        agent="orders",
        modality="chat",
        conversational=True,
        tools=[],
        real_use_cases=["Cancel an order"],
        hard_constraints=[rule],
        amendments=[f"rule reworded — {rule}: updated policy"],
    )
    save_untestable_rules(
        tmp_path,
        [{"rule_id": rid, "rule": rule, "reason": "Temporarily untestable."}],
    )
    assert len(load_untestable_rules(tmp_path)) == 1

    server, _ = provision_tools(contract, tmp_path)
    p_handlers = _handlers(server)
    res = asyncio.run(
        p_handlers["add_sub_goal"](
            {
                "name": "identity_confirmed",
                "what": "Agent confirms identity before cancelling",
                "judged": _judged("the agent verifies identity before cancelling."),
                "covers_rules": [rule],
            }
        )
    )
    assert not _is_err(res), _text(res)
    assert load_untestable_rules(tmp_path) == []
