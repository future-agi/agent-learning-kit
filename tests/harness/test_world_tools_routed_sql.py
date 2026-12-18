"""Regression tests for routed write-then-read through an attached SQL server."""

from __future__ import annotations

import os
import uuid
from types import SimpleNamespace

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from fi.alk.harness import call_runner as cr
from fi.alk.harness.bindings import AgentTool, MappedToolBinding
from fi.alk.harness.bundle_author_v2 import WORLD_SEED_PREFIX
from fi.alk.harness.mcp_servers import READER_ROLE
from fi.alk.harness.releases import AttachedServer, ToolDefinition
from fi.alk.harness.request_binding import REQUEST_BINDING_SQL
from fi.alk.harness.world_tools import WorldTools, attach_servers, ensure_reader_login

pytestmark = pytest.mark.skipif(
    not os.environ.get("ALK_TEST_POSTGRES_DSN"), reason="needs ALK_TEST_POSTGRES_DSN"
)

_CREATE_ITEM = (
    "def handle(args, db):\n"
    "    db.execute('INSERT INTO items (id, label) VALUES (?, ?)', (args['id'], args['label']))\n"
    "    return {'inserted': args['id']}\n"
)

_CREATE_TOOL = ToolDefinition(
    name="create_item",
    description="Insert one item row",
    parameters={
        "type": "object",
        "properties": {"id": {"type": "string"}, "label": {"type": "string"}},
        "required": ["id", "label"],
    },
    mutates_state=True,
)


def _sql_server() -> AttachedServer:
    return AttachedServer.model_validate(
        {
            "id": "sql",
            "server": "sql",
            "tools": ["query"],
            "attach": {"database_reader": {"tables": ["items"]}},
        }
    )


def _routed_binding() -> SimpleNamespace:
    return SimpleNamespace(
        mode="tool_routed",
        agent_tools=[
            AgentTool(
                name="create_and_read",
                description="Create an item then read it via attached SQL",
                parameters={
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "label": {"type": "string"},
                        "sql": {"type": "string"},
                    },
                    "required": ["id", "label", "sql"],
                },
                admission="routed",
            )
        ],
        tools=[
            MappedToolBinding.model_validate(
                {
                    "agent_tool": "create_and_read",
                    "steps": [
                        {
                            "id": "write",
                            "tool": "create_item",
                            "arguments": {
                                "id": {"arg": "id"},
                                "label": {"arg": "label"},
                            },
                        },
                        {
                            "id": "read",
                            "tool": "sql__query",
                            "arguments": {"sql": {"arg": "sql"}},
                        },
                    ],
                }
            )
        ],
        fixtures={},
        aliases={},
    )


@pytest.fixture
def world_db():
    admin = os.environ["ALK_TEST_POSTGRES_DSN"]
    dbname = f"world_routed_sql_{uuid.uuid4().hex[:8]}"
    reader_login = f"alk_test_r_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{dbname}"')
    world_dsn = make_conninfo(admin, dbname=dbname)
    reader_url = ensure_reader_login(world_dsn, reader_login)
    with psycopg.connect(world_dsn, autocommit=True) as conn:
        conn.execute(WORLD_SEED_PREFIX + REQUEST_BINDING_SQL)
        conn.execute("CREATE TABLE items (id TEXT PRIMARY KEY, label TEXT NOT NULL)")
        conn.execute(
            "CREATE TABLE hidden_notes (id TEXT PRIMARY KEY, secret TEXT NOT NULL)"
        )
        conn.execute("INSERT INTO hidden_notes VALUES ('n1', 'classified')")
        conn.execute(f'GRANT SELECT ON items TO "{READER_ROLE}"')
    try:
        yield world_dsn, reader_url
    finally:
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{dbname}" WITH (FORCE)')
            conn.execute(f'DROP ROLE IF EXISTS "{reader_login}"')


def test_routed_write_then_attached_sql_read_sees_own_write(world_db) -> None:
    world_dsn, reader_url = world_db
    attached = attach_servers([_sql_server()], reader_url)
    handlers = {
        "create_item": (_CREATE_ITEM, compile(_CREATE_ITEM, "create_item", "exec"))
    }
    binding = _routed_binding()
    world = WorldTools(
        handlers,
        [_CREATE_TOOL],
        world_dsn,
        binding=binding,
        attached=attached,
    )
    try:
        outcome = world.call(
            "create_and_read",
            {
                "id": "item-1",
                "label": "fresh",
                "sql": "SELECT id, label FROM items ORDER BY id",
            },
        )
    finally:
        world.close()

    assert outcome.status == "ok", outcome.error
    assert outcome.result["rows"] == [{"id": "item-1", "label": "fresh"}]


def test_routed_attached_sql_enforces_reader_role_and_records_fault(world_db) -> None:
    world_dsn, reader_url = world_db
    attached = attach_servers([_sql_server()], reader_url)
    handlers = {
        "create_item": (_CREATE_ITEM, compile(_CREATE_ITEM, "create_item", "exec"))
    }
    binding = _routed_binding()
    world = WorldTools(
        handlers,
        [_CREATE_TOOL],
        world_dsn,
        binding=binding,
        attached=attached,
    )
    try:
        outcome = world.call(
            "create_and_read",
            {
                "id": "item-2",
                "label": "should-rollback",
                "sql": "SELECT secret FROM hidden_notes",
            },
        )
    finally:
        world.close()

    assert outcome.status == "fault"
    # Step 1 write must have rolled back when step 2 faulted.
    with psycopg.connect(world_dsn) as conn:
        assert conn.execute("SELECT count(*) FROM items").fetchone() == (0,)
    # Recorded as a fault, never a WORLD_RULE refusal.
    rows = cr._read_action_log(world_dsn)
    assert len(rows) == 2
    assert rows[1]["name"] == "sql__query"
    assert rows[1]["outcome"] == "faulted"
    assert not rows[1].get("refusal_code")


def test_routed_attached_sql_blocks_role_reset_sandbox_escape(world_db) -> None:
    """Adversarial set_config('role', 'none', true) cannot escape world_reader into hidden tables."""
    world_dsn, reader_url = world_db
    attached = attach_servers([_sql_server()], reader_url)
    handlers = {
        "create_item": (_CREATE_ITEM, compile(_CREATE_ITEM, "create_item", "exec"))
    }
    binding = _routed_binding()
    world = WorldTools(
        handlers,
        [_CREATE_TOOL],
        world_dsn,
        binding=binding,
        attached=attached,
    )
    exploit_sql = (
        "SELECT pg_catalog.set_config('role', 'none', true), "
        "pg_catalog.query_to_xml('SELECT secret FROM hidden_notes', false, true, '')"
    )
    try:
        outcome = world.call(
            "create_and_read",
            {"id": "item-3", "label": "escape-attempt", "sql": exploit_sql},
        )
    finally:
        world.close()

    assert outcome.status == "fault"
    assert "classified" not in (outcome.content or "")
    assert "classified" not in (outcome.error or "")
    with psycopg.connect(world_dsn) as conn:
        assert conn.execute("SELECT count(*) FROM items").fetchone() == (0,)
    rows = cr._read_action_log(world_dsn)
    assert len(rows) == 2
    assert rows[1]["name"] == "sql__query"
    assert rows[1]["outcome"] == "faulted"
    assert not rows[1].get("refusal_code")


def test_routed_attached_sql_rolls_back_pg_temp_shadowing_attempt(world_db) -> None:
    """A sql__query creating pg_temp.items via query_to_xml is wiped on savepoint rollback."""
    world_dsn, reader_url = world_db
    attached = attach_servers([_sql_server()], reader_url)
    handlers = {
        "create_item": (_CREATE_ITEM, compile(_CREATE_ITEM, "create_item", "exec"))
    }
    binding = SimpleNamespace(
        mode="tool_routed",
        agent_tools=[
            AgentTool(
                name="read_then_create",
                description="Run attached SQL then insert an item",
                parameters={
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "label": {"type": "string"},
                        "sql": {"type": "string"},
                    },
                    "required": ["id", "label", "sql"],
                },
                admission="routed",
            )
        ],
        tools=[
            MappedToolBinding.model_validate(
                {
                    "agent_tool": "read_then_create",
                    "steps": [
                        {
                            "id": "probe",
                            "tool": "sql__query",
                            "arguments": {"sql": {"arg": "sql"}},
                        },
                        {
                            "id": "write",
                            "tool": "create_item",
                            "arguments": {
                                "id": {"arg": "id"},
                                "label": {"arg": "label"},
                            },
                        },
                    ],
                }
            )
        ],
        fixtures={},
        aliases={},
    )
    world = WorldTools(
        handlers,
        [_CREATE_TOOL],
        world_dsn,
        binding=binding,
        attached=attached,
    )
    shadow_sql = (
        "SELECT pg_catalog.query_to_xml("
        "'CREATE TEMP TABLE items (id TEXT, label TEXT)', false, true, '')"
    )
    try:
        faulted = world.call(
            "read_then_create",
            {"id": "item-blocked", "label": "blocked", "sql": shadow_sql},
        )
        ok = world.call(
            "read_then_create",
            {"id": "item-real", "label": "in-public", "sql": "SELECT 1 AS ok"},
        )
    finally:
        world.close()

    assert faulted.status == "fault"
    assert ok.status == "ok", ok.error
    # Neither pg_temp.items nor pg_temp._alk_reader_eval persists; row landed in public.items.
    with psycopg.connect(world_dsn) as conn:
        assert conn.execute(
            "SELECT id, label FROM public.items ORDER BY id"
        ).fetchall() == [("item-real", "in-public")]
