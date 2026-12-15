"""Regression tests for single-party tool fault decoupling and chat persona required fields."""

from __future__ import annotations

import asyncio
from pathlib import Path

from fi.alk.harness.catalogue import Catalogue, save_catalogue
from fi.alk.harness.contract import AgentContract, ToolSpec
from fi.alk.harness.scenario import Persona, Scenario, validate_scenario
from fi.alk.harness.scenario_tools import CANONICAL_AXES, scenario_tools
from fi.alk.harness.world import GeneratedWorld
from fi.alk.harness.world.snapshot import save


def _single_party_env(root: Path, *, with_tools: bool) -> AgentContract:
    class Store(GeneratedWorld):
        name = "store"
        tools = [{"name": "search_items"}, {"name": "place_order"}] if with_tools else []
        handlers = (
            {
                "search_items": "def handle(args, db):\n    return {'items': []}\n",
                "place_order": "def handle(args, db):\n    return {'ok': 1}\n",
            }
            if with_tools
            else {}
        )

    world = Store(":memory:")
    world.connection.executescript("CREATE TABLE items(sku TEXT);")
    save(world, root, notes="test", sequences=[])
    save_catalogue(Catalogue(sub_goals=[]), root)
    contract = AgentContract(
        agent="store_assistant",
        real_use_cases=["search items and place orders"],
        tools=[ToolSpec(name="search_items"), ToolSpec(name="place_order")] if with_tools else [],
    )
    contract.modality = "chat"
    return contract


def test_single_party_tool_agent_offers_faults_in_aim_for(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("ALK_HARNESS_JOB_ID", raising=False)
    monkeypatch.setenv("ALK_HARNESS_CASES_PER_CELL", "1000")

    # Single-party tool agent (no non-caller actors listed): aim_for must still offer tool faults.
    tool_dir = tmp_path / "with_tools"
    tool_dir.mkdir()
    contract = _single_party_env(tool_dir, with_tools=True)
    server, _ = scenario_tools(contract, tool_dir, tool_dir, wanted=20, can_save=False)
    aim = next(one.handler for one in server.tools if one.name == "aim_for")
    reply = asyncio.run(
        aim({"count": 20, "axes": {axis: ["plain"] for axis in CANONICAL_AXES}})
    )["content"][0]["text"]
    assert "timeout_before_commit" in reply, f"Expected fault modes listed in aim_for reply, got: {reply}"

    # Tool-free single-party agent: no actors and no tools, so no faults should be offered.
    no_tool_dir = tmp_path / "no_tools"
    no_tool_dir.mkdir()
    no_tool_contract = _single_party_env(no_tool_dir, with_tools=False)
    server_nt, _ = scenario_tools(no_tool_contract, no_tool_dir, no_tool_dir, wanted=20, can_save=False)
    aim_nt = next(one.handler for one in server_nt.tools if one.name == "aim_for")
    reply_nt = asyncio.run(
        aim_nt({"count": 20, "axes": {axis: ["plain"] for axis in CANONICAL_AXES}})
    )["content"][0]["text"]
    assert "timeout_before_commit" not in reply_nt


def test_chat_persona_requires_age_group_and_occupation_without_accent(tmp_path: Path):
    base_persona = {
        "name": "Elena Vance",
        "location": "Canada",
        "personality": "Polite and curious",
        "communication_style": "Casual and friendly",
        "initial_message": "Hi, do you have the Trail Lantern in stock?",
        "languages": ["English"],
        "accent": "",
    }

    missing_age = Scenario(
        name="missing_age",
        branch="quote item",
        instruction="Ask about the Trail Lantern.",
        persona=Persona(**base_persona, age_group="", occupation="Teacher"),
        keywords=["quote"],
    )
    problems_age = validate_scenario(missing_age, Catalogue(sub_goals=[]), {}, spoken=False)
    assert any("age_group" in p for p in problems_age), (
        f"Expected incomplete persona for blank age_group, got: {problems_age}"
    )

    missing_occ = Scenario(
        name="missing_occ",
        branch="quote item",
        instruction="Ask about the Trail Lantern.",
        persona=Persona(**base_persona, age_group="30-39", occupation=""),
        keywords=["quote"],
    )
    problems_occ = validate_scenario(missing_occ, Catalogue(sub_goals=[]), {}, spoken=False)
    assert any("occupation" in p for p in problems_occ), (
        f"Expected incomplete persona for blank occupation, got: {problems_occ}"
    )

    complete_chat = Scenario(
        name="complete_chat",
        branch="quote item",
        instruction="Ask about the Trail Lantern.",
        persona=Persona(**base_persona, age_group="30-39", occupation="Teacher"),
        keywords=["quote"],
    )
    problems_ok = validate_scenario(complete_chat, Catalogue(sub_goals=[]), {}, spoken=False)
    assert not any(field in p for p in problems_ok for field in ("age_group", "occupation", "accent")), (
        f"Expected complete chat persona without accent to pass, got: {problems_ok}"
    )

    # Also verify submit_scenario schema marks age_group and occupation required on chat contracts.
    contract = _single_party_env(tmp_path, with_tools=True)
    server, _ = scenario_tools(contract, tmp_path, tmp_path, wanted=10, can_save=False)
    submit = next(one for one in server.tools if one.name == "submit_scenario")
    req = set(submit.input_schema["properties"]["persona"]["required"])
    assert {"age_group", "occupation"} <= req, f"Expected age_group & occupation required, got: {req}"
    assert "accent" not in req


def test_edit_existing_scenario_with_blank_age_group_and_occupation_is_allowed(tmp_path: Path):
    from fi.alk.harness.catalogue import SubGoal
    from fi.alk.harness.scenario_tools import accept_scenario

    _single_party_env(tmp_path, with_tools=True)
    catalogue = Catalogue(
        sub_goals=[
            SubGoal(
                name="item_searched",
                what="The agent searched for the requested item.",
                verifier="llm",
                judged="Pass when the agent looks up the item; fail otherwise.",
            )
        ]
    )
    save_catalogue(catalogue, tmp_path)

    base_persona = {
        "name": "Elena Vance",
        "location": "Canada",
        "personality": "Reserved",
        "communication_style": "Collaborative",
        "initial_message": "Hi, do you have item A in stock?",
        "languages": ["English"],
        "accent": "",
        "age_group": "",
        "occupation": "",
    }
    existing = Scenario(
        scenario_key="existing_blank_demo",
        name="existing_blank_demo",
        branch="quote item",
        tests="Check item lookup for an existing scenario.",
        instruction="Ask whether item A is in stock.",
        persona=Persona(**base_persona),
        sub_goals=["item_searched"],
        keywords=["quote"],
        fixture={"origin": "seed"},
    )

    # New scenario with blank age_group/occupation -> refused by validate_scenario and accept_scenario.
    new_problems = validate_scenario(
        existing, catalogue, {}, spoken=False, allow_empty_solution=True, is_new=True
    )
    assert any("age_group" in p for p in new_problems)
    assert any("occupation" in p for p in new_problems)

    new_res = accept_scenario(
        existing.model_dump(),
        world_root=tmp_path,
        catalogue=catalogue,
        kept=[],
        spoken=False,
        allow_empty_solution=True,
        persist=False,
    )
    assert new_res.get("is_error") is True

    # Editing an existing scenario that already had blank age_group/occupation -> NOT refused.
    edit_problems = validate_scenario(
        existing, catalogue, {}, spoken=False, allow_empty_solution=True, is_new=False
    )
    assert not any("age_group" in p or "occupation" in p for p in edit_problems), edit_problems

    edited_payload = {
        **existing.model_dump(),
        "instruction": "Ask whether item A is in stock and request the price.",
    }
    edit_res = accept_scenario(
        edited_payload,
        world_root=tmp_path,
        catalogue=catalogue,
        kept=[existing],
        spoken=False,
        allow_empty_solution=True,
        persist=False,
    )
    assert not edit_res.get("is_error"), edit_res

    # Resubmitting an existing scenario by its name without scenario_key -> NOT refused.
    resubmit_by_name = {
        k: v for k, v in edited_payload.items() if k != "scenario_key"
    }
    resubmit_res = accept_scenario(
        resubmit_by_name,
        world_root=tmp_path,
        catalogue=catalogue,
        kept=[existing],
        spoken=False,
        allow_empty_solution=True,
        persist=False,
    )
    assert not resubmit_res.get("is_error"), resubmit_res
