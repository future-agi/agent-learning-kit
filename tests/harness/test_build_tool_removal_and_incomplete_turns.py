"""Regression tests for contract tool preservation during build and failed model turns."""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path
from types import SimpleNamespace

from fi.alk.harness import build, cli
from fi.alk.harness.backends.base import SessionSpec, StageDone
from fi.alk.harness.contract import AgentContract, ToolSpec, write_contract
from fi.alk.harness.session import Stage, Turn
from fi.alk.harness.world.tools import world_tools


def _contract_with_tool() -> AgentContract:
    return AgentContract(
        agent="support-agent",
        one_liner="Handles customer support orders.",
        real_use_cases=["Look up an order by id"],
        tools=[ToolSpec(name="lookup_order", args=["order_id"])],
    )


def _tool_by_name(server, name: str):
    for spec in server.tools:
        if spec.name == name:
            return spec.handler
    raise AssertionError(f"tool {name!r} not found")


def test_world_tools_fix_tool_refuses_removing_contract_tool(tmp_path: Path) -> None:
    contract = _contract_with_tool()
    write_contract(contract, tmp_path)
    server, _world = world_tools(contract, tmp_path, keep_contract_tools=True)

    fix_tool_spec = next(spec for spec in server.tools if spec.name == "fix_tool")
    assert "remove" not in fix_tool_spec.input_schema.get("properties", {})
    fix_tool_handler = fix_tool_spec.handler
    result = asyncio.run(
        fix_tool_handler(
            {
                "tool_name": "lookup_order",
                "remove": True,
                "why": "cannot import module",
            }
        )
    )

    assert result.get("is_error") is True
    text = result["content"][0]["text"]
    assert "tool lookup_order could not be reached: cannot import module" in text
    assert contract.tool_names() == {"lookup_order"}


def test_save_world_refuses_when_initial_contract_tools_were_removed(
    tmp_path: Path,
) -> None:
    contract = _contract_with_tool()
    write_contract(contract, tmp_path)
    server, _world = world_tools(contract, tmp_path, keep_contract_tools=True)

    contract.tools.clear()
    save_world_handler = _tool_by_name(server, "save_world")
    result = asyncio.run(save_world_handler({}))

    assert result.get("is_error") is True
    text = result["content"][0]["text"]
    assert "tool lookup_order could not be reached" in text
    assert not (tmp_path / "world.json").exists()


def test_stage_done_with_tool_use_stop_reason_marks_turn_failed() -> None:
    stage = Stage(SessionSpec(system_prompt="test"), name="build")
    turn = Turn()
    events = stage._events(StageDone(outcome="tool_use", turns=4), turn)

    assert turn.outcome == "failed"
    assert turn.stop_reason == "tool_use"
    assert "stop_reason=tool_use" in turn.error
    assert events and events[0].detail["stop_reason"] == "tool_use"
    assert events[0].detail["outcome"] == "failed"


def test_cli_build_exits_nonzero_on_failed_tool_use_turn(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    contract = _contract_with_tool()
    write_contract(contract, tmp_path)

    fake_stage = SimpleNamespace(
        history=[
            Turn(
                outcome="failed",
                stop_reason="tool_use",
                error="the model call failed: stop_reason=tool_use",
            )
        ],
        spent_usd=0.01,
        spec=SimpleNamespace(servers={}, system_prompt=""),
    )

    async def fake_converse(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr(cli, "require_buildable", lambda *_a, **_kw: None)
    monkeypatch.setattr(cli, "build_stage", lambda *_a, **_kw: (fake_stage, tmp_path))
    monkeypatch.setattr(cli, "_converse", fake_converse)
    monkeypatch.setattr(cli, "world_saved", lambda _dest: True)

    args = argparse.Namespace(
        name="support-agent",
        out=str(tmp_path),
        path="",
        interactive=False,
        guidance="",
        skip_source_provision=True,
        external_runtime=False,
    )
    code = asyncio.run(cli._build(args))

    assert code == 1
    stderr = capsys.readouterr().err
    assert "incomplete" in stderr.lower()
    assert "stop_reason=tool_use" in stderr


def test_cli_build_exits_nonzero_when_contract_tools_removed(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    contract = _contract_with_tool()
    write_contract(contract, tmp_path)

    fake_stage = SimpleNamespace(
        history=[Turn(outcome="success", stop_reason="success")],
        spent_usd=0.01,
        spec=SimpleNamespace(servers={}, system_prompt=""),
    )

    async def fake_converse(*_args, **_kwargs) -> None:
        emptied = contract.model_copy(update={"tools": []})
        write_contract(emptied, tmp_path)

    monkeypatch.setattr(cli, "require_buildable", lambda *_a, **_kw: None)
    monkeypatch.setattr(cli, "build_stage", lambda *_a, **_kw: (fake_stage, tmp_path))
    monkeypatch.setattr(cli, "_converse", fake_converse)
    monkeypatch.setattr(cli, "world_saved", lambda _dest: True)

    args = argparse.Namespace(
        name="support-agent",
        out=str(tmp_path),
        path="",
        interactive=False,
        guidance="",
        skip_source_provision=True,
        external_runtime=False,
    )
    code = asyncio.run(cli._build(args))

    assert code == 1
    stderr = capsys.readouterr().err
    assert "tool lookup_order could not be reached" in stderr


def test_cli_scenarios_exits_nonzero_on_failed_tool_use_turn(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    contract = _contract_with_tool()
    write_contract(contract, tmp_path)

    fake_stage = SimpleNamespace(
        history=[
            Turn(
                outcome="failed",
                stop_reason="tool_use",
                error="the model call failed: stop_reason=tool_use",
            )
        ],
        spent_usd=0.02,
    )

    async def fake_converse(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr(cli, "world_saved", lambda _dest: True)
    monkeypatch.setattr(cli, "load_written", lambda _dest: [SimpleNamespace(name="s1")])
    monkeypatch.setattr(
        cli, "scenario_stage", lambda *_a, **_kw: (fake_stage, tmp_path)
    )
    monkeypatch.setattr(cli, "_converse", fake_converse)

    args = argparse.Namespace(
        name="support-agent",
        out=str(tmp_path),
        count=1,
        interactive=False,
        guidance="",
    )
    code = asyncio.run(cli._scenarios(args))

    assert code == 1
    stderr = capsys.readouterr().err
    assert "incomplete" in stderr.lower()
    assert "stop_reason=tool_use" in stderr


def test_open_stage_default_allows_fix_tool_removal_for_rebuild_and_hosted_builder(
    tmp_path: Path,
) -> None:
    contract = AgentContract(
        agent="support-agent",
        one_liner="Handles customer support orders.",
        real_use_cases=["Look up an order by id"],
        tools=[
            ToolSpec(name="lookup_order", args=["order_id"]),
            ToolSpec(name="legacy_cancel", args=["order_id"]),
        ],
    )
    write_contract(contract, tmp_path)
    stage, _ = build.open_stage(contract, out=tmp_path)
    world_server = stage.spec.servers["world"]
    fix_tool_spec = next(spec for spec in world_server.tools if spec.name == "fix_tool")
    assert "remove" in fix_tool_spec.input_schema.get("properties", {})

    result = asyncio.run(
        fix_tool_spec.handler(
            {
                "tool_name": "legacy_cancel",
                "remove": True,
                "why": "the new agent version no longer defines it",
            }
        )
    )

    assert not result.get("is_error")
    assert "legacy_cancel removed" in result["content"][0]["text"]
    assert contract.tool_names() == {"lookup_order"}


def test_world_tools_default_allows_save_world_after_design_drop_tool(
    tmp_path: Path,
) -> None:
    contract = AgentContract(
        agent="appointment-booking",
        one_liner="Books patient appointments.",
        real_use_cases=["Book an appointment"],
        tools=[
            ToolSpec(name="book_appointment", args=["patient_id", "slot"]),
            ToolSpec(name="verify_patient", args=["patient_id"]),
        ],
    )
    write_contract(contract, tmp_path)
    server, _world = world_tools(contract, tmp_path)

    # Simulate DesignTools.drop_tool -> refresh_contract mutating the shared contract in place.
    contract.tools[:] = [t for t in contract.tools if t.name != "verify_patient"]
    save_world_handler = _tool_by_name(server, "save_world")
    result = asyncio.run(save_world_handler({}))

    text = result["content"][0]["text"]
    assert "Never remove contract tools to pass coverage" not in text


def test_cli_build_passes_keep_contract_tools_to_build_stage(
    tmp_path: Path, monkeypatch
) -> None:
    contract = _contract_with_tool()
    write_contract(contract, tmp_path)
    captured: dict[str, object] = {}

    fake_stage = SimpleNamespace(
        history=[Turn(outcome="success", stop_reason="success")],
        spent_usd=0.01,
        spec=SimpleNamespace(servers={}, system_prompt=""),
    )

    def fake_build_stage(*_args, **kwargs):
        captured.update(kwargs)
        return fake_stage, tmp_path

    async def fake_converse(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr(cli, "require_buildable", lambda *_a, **_kw: None)
    monkeypatch.setattr(cli, "build_stage", fake_build_stage)
    monkeypatch.setattr(cli, "_converse", fake_converse)
    monkeypatch.setattr(cli, "world_saved", lambda _dest: False)

    args = argparse.Namespace(
        name="support-agent",
        out=str(tmp_path),
        path="",
        interactive=False,
        guidance="",
        skip_source_provision=True,
        external_runtime=False,
    )
    asyncio.run(cli._build(args))

    assert captured.get("keep_contract_tools") is True

