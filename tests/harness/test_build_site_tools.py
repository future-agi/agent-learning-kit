"""Tests for Step 3.4: Build-stage site tools (scaffold_site, write_site_file, save_site)
and save_world gating without affecting voice/chat tool surfaces."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness import build
from fi.alk.harness.contract import AgentContract, SurfaceNeeds, SurfaceSite, ToolSpec
from fi.alk.harness.world import tools as world_tools_mod


def _published_names(server: Any) -> list[str]:
    instance = server.get("instance") if isinstance(server, dict) else server
    tool_list = (
        getattr(instance, "_tool_list", None) or getattr(instance, "tools", None) or ()
    )
    return sorted(t.name for t in tool_list)


def _tool_by_name(server: Any, name: str) -> Any:
    instance = server.get("instance") if isinstance(server, dict) else server
    tool_list = (
        getattr(instance, "_tool_list", None) or getattr(instance, "tools", None) or ()
    )
    for t in tool_list:
        if t.name == name:
            return t
    raise AssertionError(f"tool {name!r} not found in {[t.name for t in tool_list]}")


def _browser_contract(*, mode: str = "simulated") -> AgentContract:
    return AgentContract(
        agent="portal_bot",
        one_liner="Manages customer tickets in the portal.",
        modality="chat",
        environment_needs=["browser"],
        surface=SurfaceNeeds(
            sites=[
                SurfaceSite(
                    name="Portal",
                    purpose="Ticket management",
                    host="portal.acme.test"
                    if mode == "simulated"
                    else "portal.example.com",
                    mode=mode,  # type: ignore[arg-type]
                    key_flows=["approve_ticket"],
                )
            ]
        ),
        tools=[
            ToolSpec(
                name="approve_ticket",
                args=["ticket_id"],
                description="Approve a pending ticket.",
            )
        ],
        data_schema={"tickets": {"id": "text", "status": "text"}},
        real_use_cases=["Approve open ticket"],
    )


def _voice_contract() -> AgentContract:
    return AgentContract(
        agent="voice_bot",
        one_liner="Answers support calls.",
        modality="voice",
        environment_needs=[],
        real_use_cases=["Answer a billing inquiry"],
    )


def test_voice_and_chat_tool_list_matches_tool_names_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fi.alk.harness.world import workspace

    monkeypatch.setattr(workspace, "available", lambda: "")
    voice_server, _ = world_tools_mod.world_tools(_voice_contract(), tmp_path / "voice")
    assert _published_names(voice_server) == sorted(world_tools_mod.TOOL_NAMES)

    stage, _ = build.open_stage(_voice_contract(), out=tmp_path / "voice_stage")
    stage_server = stage.spec.servers[world_tools_mod.WORLD_SERVER]
    assert _published_names(stage_server) == sorted(world_tools_mod.TOOL_NAMES)


def test_browser_stage_exposes_site_tools_and_enforces_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fi.alk.harness.world import workspace

    monkeypatch.setattr(workspace, "available", lambda: "")
    dest = tmp_path / "browser_world"
    contract = _browser_contract(mode="simulated")
    server, world = world_tools_mod.world_tools(contract, dest)
    published = _published_names(server)
    assert set(world_tools_mod.SITE_TOOL_NAMES).issubset(set(published))
    assert published == sorted(
        [*world_tools_mod.TOOL_NAMES, *world_tools_mod.SITE_TOOL_NAMES]
    )

    # Register one real handler on world
    world.handlers["approve_ticket"] = (
        "def handle(args, db):\n    return {'approved': args.get('ticket_id')}\n"
    )

    scaffold = _tool_by_name(server, "scaffold_site")
    write_file = _tool_by_name(server, "write_site_file")
    save_site = _tool_by_name(server, "save_site")
    save_world = _tool_by_name(server, "save_world")

    # 1. save_world is blocked before scaffold_site/save_site
    blocked = asyncio.run(save_world.handler({}))
    assert blocked.get("is_error")
    assert (
        "site_required: call scaffold_site/save_site first"
        in blocked["content"][0]["text"]
    )

    # 2. Path traversal and disallowed extensions are refused
    for bad_path in (
        "../escape.html",
        "/etc/passwd.html",
        "sub/../../x.js",
        "shell.py",
        "a/b.sh",
    ):
        res = asyncio.run(write_file.handler({"path": bad_path, "content": "x"}))
        assert res.get("is_error"), f"expected traversal/ext refusal for {bad_path!r}"

    # Oversize > 256 KiB is refused
    oversize = asyncio.run(
        write_file.handler({"path": "big.js", "content": "a" * (256 * 1024 + 1)})
    )
    assert oversize.get("is_error")

    # 3. Scaffold valid site -> save_site passes
    scaf_res = asyncio.run(
        scaffold.handler({"name": "Portal", "host": "portal.acme.test"})
    )
    assert not scaf_res.get("is_error"), scaf_res
    assert (dest / "site.json").is_file()
    assert (dest / "site" / "index.html").is_file()
    assert (dest / "site" / "app.js").is_file()

    ok_save = asyncio.run(save_site.handler({}))
    assert not ok_save.get("is_error"), ok_save

    # 4. Page calling an unknown /api/x is refused by save_site
    bad_js = asyncio.run(
        write_file.handler(
            {"path": "app.js", "content": 'fetch("/api/nonexistent_tool");\n'}
        )
    )
    assert not bad_js.get("is_error"), bad_js
    refused_save = asyncio.run(save_site.handler({}))
    assert refused_save.get("is_error")
    assert "site_tool_unknown" in refused_save["content"][0]["text"]

    # Because write_site_file invalidated site_saved, save_world is blocked again
    blocked_again = asyncio.run(save_world.handler({}))
    assert blocked_again.get("is_error")
    assert "site_required" in blocked_again["content"][0]["text"]


def test_desktop_only_and_live_only_contracts_do_not_require_site(
    tmp_path: Path,
) -> None:
    desktop = AgentContract(
        agent="desk_bot",
        one_liner="Desktop agent",
        modality="chat",
        environment_needs=["desktop"],
        surface=SurfaceNeeds(desktop_apps=["libreoffice"]),
        real_use_cases=["Edit spreadsheet"],
    )
    assert world_tools_mod._requires_simulated_site(desktop) is False

    live_browser = _browser_contract(mode="live")
    assert world_tools_mod._requires_simulated_site(live_browser) is False


def test_write_site_handler_pure_browser_end_to_end_and_author_bundle_v2(
    tmp_path: Path,
) -> None:
    import json

    from fi.alk.harness.bundle_author_v2 import author_bundle_v2
    from fi.alk.harness.job import HarnessJob
    from fi.alk.harness.releases import TOOL_SERVER_DIRECTORY, load_tools
    from fi.alk.harness.world_tools import load_handlers

    dest = tmp_path / "deskflow_world"
    contract = AgentContract(
        agent="deskflow_triage",
        one_liner="Triages support tickets in the DeskFlow web portal.",
        modality="chat",
        conversational=False,
        environment_needs=["browser"],
        surface=SurfaceNeeds(
            sites=[
                SurfaceSite(
                    name="DeskFlow",
                    purpose="Support ticket queue",
                    host="deskflow.acme.test",
                    mode="simulated",
                    key_flows=["list_tickets", "resolve_ticket"],
                )
            ]
        ),
        tools=[],
        data_schema={"tickets": {"id": "text", "title": "text", "status": "text"}},
        real_use_cases=["Resolve an open support ticket"],
    )
    dest.mkdir()
    (dest / "contract.json").write_text(
        contract.model_dump_json(indent=2), encoding="utf-8"
    )
    server, _world = world_tools_mod.world_tools(contract, dest)
    assert "write_site_handler" in _published_names(server)

    create_schema = _tool_by_name(server, "create_schema")
    seed = _tool_by_name(server, "seed")
    write_handler = _tool_by_name(server, "write_site_handler")
    run_tool = _tool_by_name(server, "run_tool")
    scaffold = _tool_by_name(server, "scaffold_site")
    save_site = _tool_by_name(server, "save_site")
    add_world_check = _tool_by_name(server, "add_world_check")
    add_sub_goal = _tool_by_name(server, "add_sub_goal")
    save_world = _tool_by_name(server, "save_world")

    # Reject invalid names, unsafe imports, banned builtins, missing handle, and non-dict returns
    for bad_args in (
        {"name": "BadName", "code": "def handle(args, db):\n    return {}\n"},
        {"name": "def", "code": "def handle(args, db):\n    return {}\n"},
        {"name": "../x", "code": "def handle(args, db):\n    return {}\n"},
        {
            "name": "evil_import",
            "code": "import os\ndef handle(args, db):\n    return {'x': os.getcwd()}\n",
        },
        {
            "name": "evil_eval",
            "code": "def handle(args, db):\n    return {'x': eval('1')}\n",
        },
        {"name": "no_handle", "code": "def other(args, db):\n    return {}\n"},
        {"name": "bad_return", "code": "def handle(args, db):\n    return 'text'\n"},
    ):
        bad_res = asyncio.run(write_handler.handler(bad_args))
        assert bad_res.get("is_error"), f"expected error for {bad_args}"

    # Schema + seed
    assert not asyncio.run(
        create_schema.handler(
            {
                "sql": "CREATE TABLE tickets (id TEXT PRIMARY KEY, title TEXT NOT NULL, status TEXT NOT NULL);"
            }
        )
    ).get("is_error")
    assert not asyncio.run(
        seed.handler(
            {
                "table": "tickets",
                "rows": [
                    {"id": "T-101", "title": "Invoice sync failure", "status": "open"},
                    {"id": "T-102", "title": "SSO login loop", "status": "open"},
                ],
            }
        )
    ).get("is_error")

    # Author site handlers for key_flows on a tools=[] contract
    list_res = asyncio.run(
        write_handler.handler(
            {
                "name": "list_tickets",
                "description": "List tickets in the DeskFlow queue.",
                "parameters": {
                    "type": "object",
                    "properties": {"status": {"type": "string"}},
                },
                "code": (
                    "def handle(args, db):\n"
                    "    status = args.get('status')\n"
                    "    if status:\n"
                    "        rows = db.query('SELECT * FROM tickets WHERE status = ?', [status])\n"
                    "    else:\n"
                    "        rows = db.query('SELECT * FROM tickets')\n"
                    "    return {'tickets': rows}\n"
                ),
            }
        )
    )
    assert not list_res.get("is_error"), list_res

    resolve_res = asyncio.run(
        write_handler.handler(
            {
                "name": "resolve_ticket",
                "description": "Mark a support ticket as resolved.",
                "parameters": {
                    "type": "object",
                    "properties": {"ticket_id": {"type": "string"}},
                    "required": ["ticket_id"],
                },
                "code": (
                    "def handle(args, db):\n"
                    "    tid = str(args.get('ticket_id') or '').strip()\n"
                    "    if not tid:\n"
                    "        raise ToolError('ticket_id is required', category='invalid_input')\n"
                    "    row = db.one('SELECT * FROM tickets WHERE id = ?', [tid])\n"
                    "    if row is None:\n"
                    "        raise ToolError(f'ticket {tid} not found', category='not_found')\n"
                    "    db.execute('UPDATE tickets SET status = ? WHERE id = ?', ['resolved', tid])\n"
                    "    return {'ticket_id': tid, 'status': 'resolved'}\n"
                ),
            }
        )
    )
    assert not resolve_res.get("is_error"), resolve_res

    assert (dest / "handlers" / "list_tickets.py").is_file()
    assert (dest / "handlers" / "resolve_ticket.py").is_file()
    assert (dest / "tools.json").is_file()

    # Exercise handlers via run_tool (non-mutating read + refusal check)
    run_list = asyncio.run(
        run_tool.handler({"tool_name": "list_tickets", "arguments": {}})
    )
    assert not run_list.get("is_error"), run_list
    assert "T-101" in run_list["content"][0]["text"]
    run_refusal = asyncio.run(
        run_tool.handler(
            {"tool_name": "resolve_ticket", "arguments": {"ticket_id": "NOPE"}}
        )
    )
    assert not run_refusal.get("is_error"), run_refusal
    assert "refused" in run_refusal["content"][0]["text"]

    # scaffold_site -> save_site -> world check + sub-goal -> save_world
    scaf = asyncio.run(
        scaffold.handler({"name": "DeskFlow", "host": "deskflow.acme.test"})
    )
    assert not scaf.get("is_error"), scaf
    app_js = (dest / "site" / "app.js").read_text(encoding="utf-8")
    assert '"/api/list_tickets"' in app_js
    assert '"/api/resolve_ticket"' in app_js
    index_html = (dest / "site" / "index.html").read_text(encoding="utf-8")
    assert 'name="ticket_id"' in index_html

    assert not asyncio.run(save_site.handler({})).get("is_error")
    assert not asyncio.run(
        add_world_check.handler(
            {
                "name": "has_open_tickets",
                "code": (
                    "def check(world):\n"
                    "    rows = world.state().get('tickets') or []\n"
                    "    return None if len(rows) >= 2 else 'expected seeded tickets'\n"
                ),
            }
        )
    ).get("is_error")
    assert not asyncio.run(
        add_sub_goal.handler(
            {
                "name": "ticket_resolved",
                "what": "Target ticket is resolved in the tickets table",
                "check": (
                    "def check(world, calls):\n"
                    "    rows = world.state().get('tickets') or []\n"
                    "    return None if any(r.get('status') == 'resolved' for r in rows) else 'not done: no resolved ticket'\n"
                ),
            }
        )
    ).get("is_error")

    saved = asyncio.run(save_world.handler({}))
    assert not saved.get("is_error"), saved

    # Package through author_bundle_v2 and verify tool-server/tools.json + handlers + site/app.js
    source = tmp_path / "src"
    source.mkdir()
    (source / "agent.py").write_text(
        "def agent_callback(messages, **kwargs):\n    return {'content': 'done'}\n",
        encoding="utf-8",
    )
    scen_dir = dest / "scenarios" / "resolve_t101"
    scen_dir.mkdir(parents=True, exist_ok=True)
    (scen_dir / "scenario.json").write_text(
        json.dumps(
            {
                "name": "resolve_t101",
                "persona": {"name": "Dana", "role": "operator"},
                "situation": "Resolve ticket T-101",
                "goal": "Mark T-101 resolved",
            }
        ),
        encoding="utf-8",
    )
    (scen_dir / "setup.py").write_text(
        "def setup(world):\n    pass\n", encoding="utf-8"
    )
    (scen_dir / "ready.py").write_text(
        "def ready(world):\n    return True\n", encoding="utf-8"
    )
    job = HarnessJob.model_validate(
        {
            "job_id": "00000000-0000-0000-0000-000000000010",
            "run_id": "00000000-0000-0000-0000-000000000011",
            "execution": "local",
            "scenario_count": 1,
            "source": {"kind": "archive", "archive_artifact_id": "deskflow-archive"},
            "agent": {"connector": "http"},
        }
    )
    bundle_out = tmp_path / "deskflow_bundle"
    author_bundle_v2(
        source=source,
        job=job,
        authoring=dest,
        output=bundle_out,
        include_scenarios=True,
    )

    ts_dir = bundle_out / TOOL_SERVER_DIRECTORY
    bundled_app_js = (ts_dir / "site" / "app.js").read_text(encoding="utf-8")
    assert '"/api/list_tickets"' in bundled_app_js
    assert '"/api/resolve_ticket"' in bundled_app_js

    raw_tools = json.loads((ts_dir / "tools.json").read_text(encoding="utf-8"))
    assert isinstance(raw_tools, list)
    assert {item["name"] for item in raw_tools} == {"list_tickets", "resolve_ticket"}

    # Must load cleanly via canonical site_server loaders
    parsed_tools = load_tools(ts_dir)
    assert {t.name for t in parsed_tools} == {"list_tickets", "resolve_ticket"}
    loaded_handlers = load_handlers(ts_dir / "tools.json", ts_dir / "handlers")
    assert set(loaded_handlers) == {"list_tickets", "resolve_ticket"}
