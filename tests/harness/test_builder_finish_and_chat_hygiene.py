"""A build that cannot finish stops with its blocker; the builder chat shows no harness internals; the
builder cannot read the harness's own code; a stateless crew's empty world is saved (TH-13978)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from test_builder_chat import _live_build_runtime

from fi.alk.harness import builder
from fi.alk.harness.config import secret_refusal
from fi.alk.harness.failure_file import FAILURE_FILE
from fi.alk.harness.hosted_chat_entrypoint import _result_for_the_person


def _finish(runtime):
    stage = asyncio.run(runtime._open_builder())
    return next(one for one in stage.spec.servers["platform"].tools if one.name == "finish_build")


def _said(result) -> str:
    return result["content"][0]["text"]


def test_the_same_finish_refusal_three_times_ends_the_build_with_its_blocker(tmp_path, monkeypatch):
    runtime, _client = _live_build_runtime(tmp_path, monkeypatch, scenario_count=3)
    monkeypatch.setattr(builder, "suite_health", lambda *a, **k: ["case-1: proof no longer holds. judged"])
    finish = _finish(runtime)

    for _ in range(2):
        said = asyncio.run(finish.handler({}))
        assert said["is_error"] and _said(said).startswith("Not finished:")
        assert not (runtime.workspace / FAILURE_FILE).is_file()

    said = asyncio.run(finish.handler({}))
    assert said["is_error"] and "the build has now stopped" in _said(said)
    failure = json.loads((runtime.workspace / FAILURE_FILE).read_text(encoding="utf-8"))
    assert failure["code"] == "build_finish_blocked"
    assert "case-1: proof no longer holds" in failure["message"]
    assert not (runtime.workspace / ".futureagi-build-finished.json").is_file()
    assert runtime._build_is_over()


def test_a_change_between_finish_refusals_starts_the_count_again(tmp_path, monkeypatch):
    runtime, _client = _live_build_runtime(tmp_path, monkeypatch, scenario_count=3)
    monkeypatch.setattr(builder, "suite_health", lambda *a, **k: ["case-1: proof no longer holds"])
    finish = _finish(runtime)
    asyncio.run(finish.handler({}))
    asyncio.run(finish.handler({}))
    edited = next((runtime.workspace / "scenarios").glob("*/scenario.json"))
    edited.write_text(edited.read_text(encoding="utf-8") + "\n", encoding="utf-8")

    said = asyncio.run(finish.handler({}))

    assert _said(said).startswith("Not finished:")
    assert not (runtime.workspace / FAILURE_FILE).is_file()


def test_a_finish_that_passes_is_never_counted_as_a_refusal(tmp_path, monkeypatch):
    runtime, _client = _live_build_runtime(tmp_path, monkeypatch, scenario_count=3)
    monkeypatch.setattr(builder, "suite_health", lambda *a, **k: [])

    said = asyncio.run(_finish(runtime).handler({}))

    assert not said.get("is_error"), said
    assert not (runtime.workspace / FAILURE_FILE).is_file()


def test_the_chat_names_a_skill_read_instead_of_quoting_it():
    skill = "---\nname: build-environment\ndescription: Builds the world.\n---\n\n# Build the environment\nInternal."
    assert _result_for_the_person("read_skill", skill) == "Read the build-environment guidance."


def test_the_chat_drops_hook_wrapping_tool_error_tags_and_harness_paths():
    raw = (
        "<tool_use_error>PreToolUse:Grep hook error: That is not allowed.</tool_use_error>\n"
        "Found 2 files\n/opt/alk-venv/lib/python3.12/site-packages/fi/alk/harness/world/tools.py\n"
        "/work/alk-src/fi/alk/harness/build.py:12:def x\n/usr/local/bin/e2b-control\n"
        "/work/alk-chat-src/fi/alk/harness/contract.py\n"
        "/home/svc-control/.cache/claude-cli-nodejs/-work-authoring/x.txt"
    )
    shown = _result_for_the_person("Grep", raw)
    for gone in ("<tool_use_error>", "PreToolUse", "/opt/alk-venv", "alk-src", "alk-chat-src", "e2b-control", "svc-control"):
        assert gone not in shown
    assert "That is not allowed." in shown


def test_the_chat_keeps_the_agent_source_and_the_workspace_as_they_are():
    said = "Saved to /work/authoring/contract.json.\n/work/source/crews/game-builder-crew/src/game_builder_crew/crew.py"
    assert _result_for_the_person("Read", said) == said


def test_the_builder_cannot_read_or_search_the_harness_own_code():
    for tool, arguments in (
        ("Read", {"file_path": "/opt/alk-venv/lib/python3.12/site-packages/fi/alk/harness/world/tools.py"}),
        ("Read", {"file_path": "/work/alk-src/fi/alk/harness/build.py"}),
        ("Read", {"file_path": "/work/alk-chat-src/fi/alk/harness/world/tools.py"}),
        ("Read", {"file_path": "/usr/local/bin/e2b-control"}),
        ("Grep", {"pattern": "def save_world", "path": "/work/alk-src"}),
        ("Grep", {"pattern": "save_world", "path": "/opt/alk-venv"}),
        ("Glob", {"pattern": "**/*.py", "path": "/usr/local"}),
    ):
        assert "test harness's own code" in secret_refusal(tool, arguments), (tool, arguments)


def test_the_agent_source_its_dependencies_and_the_workspace_stay_readable(tmp_path: Path):
    for tool, arguments in (
        ("Read", {"file_path": "/work/source/crews/game-builder-crew/src/game_builder_crew/crew.py"}),
        ("Read", {"file_path": "/opt/alk-venv/lib/python3.12/site-packages/crewai/crew.py"}),
        ("Read", {"file_path": "/work/authoring/contract.json"}),
        ("Grep", {"pattern": "GameBuilderCrew", "path": "/work/source"}),
        ("Glob", {"pattern": "**/*.yaml", "path": "/work/source/crews/game-builder-crew"}),
        ("Read", {"file_path": "/home/svc-control/.cache/claude-cli-nodejs/-work-authoring/tool-results/a.txt"}),
    ):
        assert secret_refusal(tool, arguments) == "", (tool, arguments)


def test_claude_sessions_carry_the_harness_code_as_read_deny_rules():
    from fi.alk.harness.backends.files import internal_read_rules

    rules = internal_read_rules()
    for folder in ("**/site-packages/fi/alk", "**/alk-src/fi", "**/alk-chat-src/fi"):
        assert f"Read(//{folder})" in rules and f"Read(//{folder}/**)" in rules


def test_an_empty_world_saves_for_a_tool_free_agent_that_does_not_converse(tmp_path):
    """The CrewAI game builder: one request in, code out, no tools and no data. Its empty world used to be
    refused for having no world check, and then for a check that could not fail on an empty world."""
    from fi.alk.harness.catalogue import Catalogue, SubGoal, save_catalogue
    from fi.alk.harness.contract import AgentContract
    from fi.alk.harness.world.tools import world_tools

    contract = AgentContract(agent="game_builder_crew", modality="chat", conversational=False, real_use_cases=["Build a game"])
    save_catalogue(Catalogue(sub_goals=[SubGoal(name="code_only_output", judged=(
        "Applies when: the crew answers.\nPass when: the answer is only Python code.\n"
        "Fail when: it adds prose around the code.\nIf it does not arise: Pass, because nothing was answered."
    ))]), tmp_path)
    server, _world = world_tools(contract, tmp_path)
    tools = {one.name: one.handler for one in server.tools}

    saved = asyncio.run(tools["save_world"]({}))

    assert not saved.get("is_error"), saved


def test_an_agent_with_tools_still_needs_world_checks(tmp_path):
    from fi.alk.harness.catalogue import Catalogue, SubGoal, save_catalogue
    from fi.alk.harness.contract import AgentContract
    from fi.alk.harness.world.tools import world_tools

    contract = AgentContract(
        agent="orders", modality="chat", conversational=False,
        tools=[{"name": "lookup_order", "args": ["order_id"]}], real_use_cases=["Look up an order"],
    )
    save_catalogue(Catalogue(sub_goals=[SubGoal(name="looked_up", check="def check(world, calls):\n    return None\n")]), tmp_path)
    server, _world = world_tools(contract, tmp_path)
    tools = {one.name: one.handler for one in server.tools}

    saved = asyncio.run(tools["save_world"]({}))

    assert saved.get("is_error")


def test_save_changes_while_building_points_at_finish_build_instead_of_resealing(tmp_path, monkeypatch):
    """Reported as `reseal_failed: bundle_schema_unsupported: 'futureagi.environment-bundle.v1'`: the build's own
    bundle was resealed as a published environment's."""
    runtime, _client = _live_build_runtime(tmp_path, monkeypatch, scenario_count=3)
    stage = asyncio.run(runtime._open_builder())
    save = next(one for one in stage.spec.servers["platform"].tools if one.name == "save_changes")
    resealed = []
    monkeypatch.setattr(runtime, "_save_changes", lambda **kwargs: resealed.append(kwargs))

    said = asyncio.run(save.handler({"force": True}))

    assert not said.get("is_error")
    assert "finish_build" in _said(said)
    assert resealed == []


def test_a_real_re_prove_leaves_the_fingerprint_alone_so_the_stop_fires(tmp_path, monkeypatch):
    """No stub of suite_health: every finish_build re-proves the real suite against its world.sqlite. A re-prove that
    touched the fingerprinted files would reset the count on every call and the stop would never fire."""
    from test_nudge_turn import _break_scenario

    runtime, _client = _live_build_runtime(tmp_path, monkeypatch, scenario_count=3)
    _break_scenario(runtime.workspace, "case-1")
    finish = _finish(runtime)
    before = runtime._environment_fingerprint()

    said = asyncio.run(finish.handler({}))

    assert said["is_error"] and "case-1" in _said(said)
    assert runtime._environment_fingerprint() == before
    asyncio.run(finish.handler({}))
    said = asyncio.run(finish.handler({}))
    assert "the build has now stopped" in _said(said)
    failure = json.loads((runtime.workspace / FAILURE_FILE).read_text(encoding="utf-8"))
    assert failure["code"] == "build_finish_blocked"


def test_builder_instructions_list_unsupported_requests_and_forbid_unconfirmed_claims():
    """The builder chat instructions must list unsupported requests (such as editing a hosted
    agent's prompt) with where the user can make each change, and forbid confirming actions
    that no tool actually performed."""
    from fi.alk.harness.config import load_skill

    instructions = load_skill("builder")
    assert "## What this chat cannot do" in instructions
    assert "hosted agent's prompt" in instructions
    assert "Vapi" in instructions and "Retell AI" in instructions
    assert "Build environment" in instructions
    assert "Never confirm an action" in instructions
    assert "stand-in for changing the agent" in instructions
    assert "archived scenario" in instructions
    assert "Environment variables" in instructions


def test_add_rule_tool_description_forbids_changing_hosted_agent_prompt(tmp_path):
    """add_rule only records a rule on the contract and must state that it never changes a hosted
    agent's prompt, model, voice, or tools."""
    from fi.alk.harness.contract import AgentContract
    from fi.alk.harness.world.tools import world_tools

    contract = AgentContract(agent="hosted_voice", modality="voice", conversational=True, real_use_cases=["Order"])
    server, _world = world_tools(contract, tmp_path)
    add_rule_tool = next(one for one in server.tools if one.name == "add_rule")
    assert "never changes a hosted agent's prompt" in add_rule_tool.description
