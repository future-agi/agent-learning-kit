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
    class Bookshop(GeneratedWorld):
        name = "bookshop"
        tools = [{"name": "search_books"}, {"name": "place_order"}] if with_tools else []
        handlers = (
            {
                "search_books": "def handle(args, db):\n    return {'books': []}\n",
                "place_order": "def handle(args, db):\n    return {'ok': 1}\n",
            }
            if with_tools
            else {}
        )

    world = Bookshop(":memory:")
    world.connection.executescript("CREATE TABLE books(isbn TEXT);")
    save(world, root, notes="test", sequences=[])
    save_catalogue(Catalogue(sub_goals=[]), root)
    contract = AgentContract(
        agent="page_turner",
        real_use_cases=["search books and place orders"],
        tools=[ToolSpec(name="search_books"), ToolSpec(name="place_order")] if with_tools else [],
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
    assert "fault" in reply.lower(), f"Expected tool faults offered in aim_for reply, got: {reply}"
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
    base_persona = dict(
        name="Elena Vance",
        location="Canada",
        personality="Polite and curious",
        communication_style="Casual and friendly",
        initial_message="Hi, do you have The Great Gatsby in stock?",
        languages=["English"],
        accent="",
    )

    missing_age = Scenario(
        name="missing_age",
        branch="quote book",
        instruction="Ask about The Great Gatsby.",
        persona=Persona(**base_persona, age_group="", occupation="Teacher"),
        keywords=["quote"],
    )
    problems_age = validate_scenario(missing_age, Catalogue(sub_goals=[]), {}, spoken=False)
    assert any("persona is incomplete" in p and "age_group" in p for p in problems_age), (
        f"Expected incomplete persona for blank age_group, got: {problems_age}"
    )

    missing_occ = Scenario(
        name="missing_occ",
        branch="quote book",
        instruction="Ask about The Great Gatsby.",
        persona=Persona(**base_persona, age_group="30-39", occupation=""),
        keywords=["quote"],
    )
    problems_occ = validate_scenario(missing_occ, Catalogue(sub_goals=[]), {}, spoken=False)
    assert any("persona is incomplete" in p and "occupation" in p for p in problems_occ), (
        f"Expected incomplete persona for blank occupation, got: {problems_occ}"
    )

    complete_chat = Scenario(
        name="complete_chat",
        branch="quote book",
        instruction="Ask about The Great Gatsby.",
        persona=Persona(**base_persona, age_group="30-39", occupation="Teacher"),
        keywords=["quote"],
    )
    problems_ok = validate_scenario(complete_chat, Catalogue(sub_goals=[]), {}, spoken=False)
    assert not any("persona is incomplete" in p for p in problems_ok), (
        f"Expected complete chat persona without accent to pass, got: {problems_ok}"
    )

    # Also verify submit_scenario schema marks age_group and occupation required on chat contracts.
    contract = _single_party_env(tmp_path, with_tools=True)
    server, _ = scenario_tools(contract, tmp_path, tmp_path, wanted=10, can_save=False)
    submit = next(one for one in server.tools if one.name == "submit_scenario")
    req = set(submit.input_schema["properties"]["persona"]["required"])
    assert {"age_group", "occupation"} <= req, f"Expected age_group & occupation required, got: {req}"
    assert "accent" not in req
