"""Regression tests for empty-world save_world deadlocks and world-check rewrite guards."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from fi.alk.harness import source_data_invariants as sdi
from fi.alk.harness.catalogue import Catalogue, SubGoal, save_catalogue
from fi.alk.harness.contract import (
    EMBEDDED_STORE_MARKERS,
    NON_RELATIONAL_STORES,
    AgentContract,
    holds_no_business_state,
)
from fi.alk.harness.simulator import save_simulator_prompt
from fi.alk.harness.world.snapshot import read_manifest, saved as world_saved
from fi.alk.harness.world.tools import DRAFT, world_tools

_SIMULATOR_PROMPT = (
    "You are a customer described by {{ persona }}. Follow {{ instruction }} in a "
    "natural multi-turn conversation. Never invent the assistant's responses or claim "
    "a tool result you have not heard. Ask a concise follow-up when needed and end "
    "once the task resolves."
)


def _open_chat_world(
    root: Path,
    contract: AgentContract,
    *,
    deferred_runtime: bool = True,
):
    save_catalogue(
        Catalogue(
            sub_goals=[
                SubGoal(
                    name="helpful_reply",
                    judged=(
                        "Applies when: the user asks a question.\n"
                        "Pass when: the assistant answers directly and helpfully.\n"
                        "Fail when: the assistant refuses without cause or goes off-topic.\n"
                        "If it does not arise: Not applicable."
                    ),
                )
            ]
        ),
        root,
    )
    save_simulator_prompt(_SIMULATOR_PROMPT, root)
    server, world = world_tools(contract, root, deferred_runtime=deferred_runtime)
    tools = {one.name: one.handler for one in server.tools}
    return (lambda name, args: asyncio.run(tools[name](args))), world


def _remote_mcp_contract() -> AgentContract:
    return AgentContract.model_validate(
        {
            "agent": "remote-mcp-chat",
            "modality": "chat",
            "conversational": True,
            "tools": [],
            "tool_entrypoints": [],
            "real_use_cases": ["Answer user questions over HTTP chat"],
            "data_store": {"kind": "none"},
            "data_schema": {},
            "base_environment": {},
            "dependencies": [
                {
                    "kind": "service",
                    "name": "remote-mcp-server",
                    "what": "Remote Streamable-HTTP MCP server providing tools at runtime",
                    "engine": "mcp",
                    "reached": {"host": "mcp.example.com", "port": 443},
                    "used_by": [],
                }
            ],
            "runtime": {
                "execution": "native",
                "language": "python",
                "command": ["uvicorn", "main:app", "--port", "8000"],
                "interface": {
                    "kind": "http",
                    "protocol": "json_template",
                    "path": "/chat",
                    "port": 8000,
                    "request_template": {"message": "{{new_message_content}}"},
                    "response_path": "reply",
                },
            },
        }
    )


def _filesystem_history_contract() -> AgentContract:
    return AgentContract.model_validate(
        {
            "agent": "filesystem-chat-history",
            "modality": "chat",
            "conversational": True,
            "tools": [],
            "tool_entrypoints": [],
            "real_use_cases": ["Maintain multi-turn conversational context"],
            "data_store": {
                "kind": "filesystem",
                "configured_by": "hardcoded in app.py (agent_state.json, agent_history.json)",
            },
            "data_schema": {
                "files": {
                    "agent_state": "opaque json dict dumped by AssistantAgent.save_state()",
                    "agent_history": "list of message objects",
                }
            },
            "base_environment": {
                "files": {
                    "agent_state": {},
                    "agent_history": [],
                }
            },
            "dependencies": [],
            "runtime": {
                "execution": "native",
                "language": "python",
                "command": ["python", "app.py"],
                "interface": {
                    "kind": "http",
                    "protocol": "json_template",
                    "path": "/chat",
                    "port": 8001,
                    "request_template": {
                        "source": "user",
                        "content": "{{new_message_content}}",
                    },
                    "response_path": "content",
                },
            },
        }
    )


def _in_process_metadata_contract() -> AgentContract:
    return AgentContract.model_validate(
        {
            "agent": "in-process-chat-history",
            "modality": "chat",
            "conversational": True,
            "tools": [],
            "tool_entrypoints": [],
            "real_use_cases": ["Maintain multi-turn conversational context"],
            "data_store": {
                "kind": "in_process",
                "configured_by": "hardcoded in app.py (memory dict)",
            },
            "data_schema": {"memory": {"history": "list of messages"}},
            "base_environment": {"memory": {"history": []}},
            "dependencies": [],
        }
    )


def _in_memory_metadata_contract() -> AgentContract:
    return AgentContract.model_validate(
        {
            "agent": "in-memory-chat-history",
            "modality": "chat",
            "conversational": True,
            "tools": [],
            "tool_entrypoints": [],
            "real_use_cases": ["Maintain multi-turn conversational context"],
            "data_store": {
                "kind": "in_memory",
                "configured_by": "hardcoded in app.py (session dict)",
            },
            "data_schema": {"memory": {"history": "list of messages"}},
            "base_environment": {"memory": {"history": []}},
            "dependencies": [],
        }
    )


@pytest.mark.parametrize(
    ("factory", "deferred_runtime"),
    [
        pytest.param(_remote_mcp_contract, True, id="remote-mcp-deferred"),
        pytest.param(_remote_mcp_contract, False, id="remote-mcp-local"),
        pytest.param(_filesystem_history_contract, True, id="filesystem-deferred"),
        pytest.param(_in_process_metadata_contract, True, id="in-process-deferred"),
        pytest.param(_in_process_metadata_contract, False, id="in-process-local"),
        pytest.param(_in_memory_metadata_contract, True, id="in-memory-deferred"),
    ],
)
def test_tool_free_chat_agents_with_non_empty_metadata_save_empty_world_cleanly(
    tmp_path: Path, factory, deferred_runtime: bool
) -> None:
    contract = factory()
    assert holds_no_business_state(contract)

    call, world = _open_chat_world(
        tmp_path, contract, deferred_runtime=deferred_runtime
    )
    try:
        checked = call("check_world", {})
        assert "not applicable" in checked["content"][0]["text"].lower()

        added = call(
            "add_world_check",
            {"name": "verify_clean_slate", "code": "def check(world): return None"},
        )
        assert "not applicable" in added["content"][0]["text"].lower()

        saved = call("save_world", {})
        assert not saved.get("is_error"), saved
        assert world_saved(tmp_path)
        assert world.state() == {}
        assert read_manifest(tmp_path).get("world_checks") == {}
    finally:
        world.close()


def test_resumed_stale_world_checks_do_not_deadlock_legitimately_empty_world(
    tmp_path: Path,
) -> None:
    (tmp_path / DRAFT).write_text(
        json.dumps(
            {
                "world_checks": {
                    "verify_clean_slate": "def check(world):\n    return None\n"
                },
                "sequences": [],
            }
        ),
        encoding="utf-8",
    )
    call, world = _open_chat_world(
        tmp_path, _filesystem_history_contract(), deferred_runtime=True
    )
    try:
        saved = call("save_world", {})
        assert not saved.get("is_error"), saved
        assert world_saved(tmp_path)
        assert read_manifest(tmp_path).get("world_checks") == {}
    finally:
        world.close()


def test_non_data_free_empty_world_refuses_missing_data_instead_of_asking_for_checks(
    tmp_path: Path,
) -> None:
    contract = AgentContract(
        agent="provider-vars",
        modality="chat",
        conversational=True,
        tools=[],
        real_use_cases=["Discuss an account using supplied context"],
        base_environment={"dynamic_variables": {"customer_name": "Customer 4821"}},
    )
    assert not holds_no_business_state(contract)

    call, world = _open_chat_world(tmp_path, contract, deferred_runtime=False)
    try:
        refused = call("save_world", {})
        assert refused.get("is_error"), refused
        text = refused["content"][0]["text"]
        assert "no collections or handlers" in text.lower()
        assert "has no checks of its own yet" not in text

        assert not call(
            "create_schema",
            {"sql": "CREATE TABLE dynamic_variables (customer_name TEXT NOT NULL);"},
        ).get("is_error")
        assert not call(
            "seed",
            {
                "table": "dynamic_variables",
                "rows": [{"customer_name": "Customer 4821"}],
            },
        ).get("is_error")
        assert not call(
            "add_world_check",
            {
                "name": "has_customer",
                "code": (
                    "def check(world):\n"
                    "    rows = world.state().get('dynamic_variables') or []\n"
                    "    return None if rows else 'missing dynamic_variables'\n"
                ),
            },
        ).get("is_error")
        saved = call("save_world", {})
        assert not saved.get("is_error"), saved
        assert world_saved(tmp_path)
    finally:
        world.close()


@pytest.mark.parametrize(
    "contract_data",
    [
        pytest.param(
            {
                "agent": "pg-tool-free",
                "tools": [],
                "data_store": {"kind": "postgres", "schema_from": "db/schema.sql"},
            },
            id="postgres-data-store",
        ),
        pytest.param(
            {
                "agent": "sqlite-tool-free",
                "tools": [],
                "data_store": {"kind": "sqlite", "database": ":memory:"},
            },
            id="sqlite-in-memory-store",
        ),
        pytest.param(
            {
                "agent": "datastore-dependency",
                "tools": [],
                "dependencies": [
                    {
                        "kind": "datastore",
                        "name": "orders_db",
                        "engine": "postgres",
                        "used_by": [],
                    }
                ],
            },
            id="datastore-dependency",
        ),
        pytest.param(
            {
                "agent": "supabase-service-undeclared-store",
                "tools": [],
                "dependencies": [
                    {
                        "kind": "service",
                        "name": "supabase",
                        "engine": "supabase",
                        "used_by": [],
                    }
                ],
            },
            id="supabase-service-undeclared-store",
        ),
        pytest.param(
            {
                "agent": "supabase-service-dsn-undeclared-store",
                "tools": [],
                "dependencies": [
                    {
                        "kind": "service",
                        "name": "supabase",
                        "engine": "supabase",
                        "reached": {"dsn_env": "SUPABASE_URL"},
                        "used_by": [],
                    }
                ],
            },
            id="supabase-service-dsn-undeclared-store",
        ),
        pytest.param(
            {
                "agent": "dynamodb-service-undeclared-store",
                "tools": [],
                "dependencies": [
                    {
                        "kind": "service",
                        "name": "dynamodb",
                        "engine": "dynamodb",
                        "used_by": [],
                    }
                ],
            },
            id="dynamodb-service-undeclared-store",
        ),
        pytest.param(
            {
                "agent": "dynamodb-service-and-store",
                "tools": [],
                "data_store": {"kind": "dynamodb"},
                "dependencies": [
                    {
                        "kind": "service",
                        "name": "dynamodb",
                        "engine": "dynamodb",
                        "used_by": [],
                    }
                ],
            },
            id="dynamodb-service-and-store",
        ),
        pytest.param(
            {
                "agent": "used-by-dependency-with-none-store",
                "tools": [],
                "data_store": {"kind": "none"},
                "dependencies": [
                    {
                        "kind": "service",
                        "name": "remote-mcp-server",
                        "engine": "mcp",
                        "used_by": ["search"],
                    }
                ],
            },
            id="used-by-dependency-with-none-store",
        ),
        pytest.param(
            {
                "agent": "adoptable-in-process",
                "tools": [],
                "data_store": {"kind": "in_process", "loaded_by": "app.state:load"},
            },
            id="in-process-with-loader",
        ),
        pytest.param(
            {
                "agent": "unspecified-store-schema",
                "tools": [],
                "data_schema": {"orders": {"id": "text"}},
            },
            id="unspecified-store-with-schema",
        ),
        pytest.param(
            {
                "agent": "none-store-with-base-env",
                "tools": [],
                "data_store": {"kind": "none"},
                "base_environment": {"dynamic_variables": {"customer": "Alice"}},
            },
            id="none-store-with-base-environment",
        ),
    ],
)
def test_holds_no_business_state_stays_false_for_real_stateful_contracts(
    contract_data: dict,
) -> None:
    contract = AgentContract.model_validate(contract_data)
    assert not holds_no_business_state(contract)


@pytest.mark.parametrize(
    ("contract_data", "expected"),
    [
        pytest.param(
            {
                "agent": "in-memory-with-schema",
                "modality": "chat",
                "conversational": True,
                "tools": [],
                "real_use_cases": ["Maintain multi-turn session state"],
                "data_store": {"kind": "in_memory"},
                "data_schema": {"session": {"messages": "list"}},
            },
            True,
            id="in-memory-with-data-schema-no-seam",
        ),
        pytest.param(
            {
                "agent": "filesystem-configured-schema-and-base",
                "modality": "chat",
                "conversational": True,
                "tools": [],
                "real_use_cases": ["Persist chat history in local JSON files"],
                "data_store": {
                    "kind": "filesystem",
                    "configured_by": "hardcoded in app.py (state.json)",
                },
                "data_schema": {"files": {"state": "json dict"}},
                "base_environment": {"files": {"state": {}, "history": []}},
            },
            True,
            id="filesystem-with-configured-by-schema-and-base-env",
        ),
        pytest.param(
            {
                "agent": "in-memory-with-loader-and-schema",
                "modality": "chat",
                "conversational": True,
                "tools": [],
                "real_use_cases": ["Inspect seeded in-memory records"],
                "data_store": {"kind": "in_memory", "loaded_by": "app.state:load"},
                "data_schema": {"orders": {"id": "text"}},
            },
            False,
            id="in-memory-with-loader-seam",
        ),
        pytest.param(
            {
                "agent": "filesystem-with-schema-from",
                "modality": "chat",
                "conversational": True,
                "tools": [],
                "real_use_cases": ["Inspect seeded records"],
                "data_store": {
                    "kind": "filesystem",
                    "configured_by": "DATA_DIR",
                    "schema_from": "schema.sql",
                },
                "data_schema": {"orders": {"id": "text"}},
                "base_environment": {"orders": []},
            },
            False,
            id="filesystem-with-schema-from-seam",
        ),
        pytest.param(
            {
                "agent": "none-store-with-schema",
                "modality": "chat",
                "conversational": True,
                "tools": [],
                "real_use_cases": ["Discuss supplied account context"],
                "data_store": {"kind": "none"},
                "data_schema": {"dynamic_variables": {"customer": "text"}},
            },
            False,
            id="none-store-with-data-schema",
        ),
    ],
)
def test_non_relational_stores_with_schema_or_base_environment_pin_intended_statefulness(
    tmp_path: Path, contract_data: dict, expected: bool
) -> None:
    """Private non-relational stores without a loader/schema seam intentionally ignore
    descriptive data_schema/base_environment notes (skipping early readiness review and
    saving an empty world without a baseline), while any loader/schema seam or kind=none
    stays stateful."""
    contract = AgentContract.model_validate(contract_data)
    assert holds_no_business_state(contract) is expected

    if expected:
        call, world = _open_chat_world(tmp_path, contract, deferred_runtime=True)
        try:
            saved = call("save_world", {})
            assert not saved.get("is_error"), saved
            assert world_saved(tmp_path)
            assert world.state() == {}
        finally:
            world.close()


@pytest.mark.parametrize("engine", ["supabase", "dynamodb"])
@pytest.mark.parametrize("deferred_runtime", [True, False])
def test_service_dependency_with_empty_used_by_cannot_save_unseeded_empty_world(
    tmp_path: Path, engine: str, deferred_runtime: bool
) -> None:
    contract = AgentContract.model_validate(
        {
            "agent": f"{engine}-chat",
            "modality": "chat",
            "conversational": True,
            "tools": [],
            "real_use_cases": ["Answer order status questions"],
            "dependencies": [
                {
                    "kind": "service",
                    "name": engine,
                    "engine": engine,
                    "used_by": [],
                }
            ],
        }
    )
    assert not holds_no_business_state(contract)

    call, world = _open_chat_world(
        tmp_path, contract, deferred_runtime=deferred_runtime
    )
    try:
        checked = call("check_world", {})
        assert "not applicable" not in checked["content"][0]["text"].lower()

        refused = call("save_world", {})
        assert refused.get("is_error"), refused
        assert "no collections or handlers" in refused["content"][0]["text"].lower()
        assert not world_saved(tmp_path)

        assert not call(
            "create_schema", {"sql": "CREATE TABLE orders (id TEXT PRIMARY KEY);"}
        ).get("is_error")
        assert not call("seed", {"table": "orders", "rows": [{"id": "ORD-1"}]}).get(
            "is_error"
        )
        assert not call(
            "add_world_check",
            {
                "name": "has_orders",
                "code": (
                    "def check(world):\n"
                    "    return None if world.state().get('orders') else 'missing orders'\n"
                ),
            },
        ).get("is_error")
        saved = call("save_world", {})
        assert not saved.get("is_error"), saved
        assert world_saved(tmp_path)
    finally:
        world.close()


@pytest.mark.parametrize(
    ("store_kind", "deferred_runtime"),
    [
        pytest.param("postgres", True, id="postgres-deferred"),
        pytest.param("sqlite", True, id="sqlite-deferred"),
        pytest.param("sqlite", False, id="sqlite-local"),
    ],
)
def test_tool_free_database_world_still_requires_seeded_baseline(
    tmp_path: Path, store_kind: str, deferred_runtime: bool
) -> None:
    contract = AgentContract.model_validate(
        {
            "agent": "db-chat",
            "modality": "chat",
            "conversational": True,
            "tools": [],
            "real_use_cases": ["Inspect seeded tickets"],
            "data_store": {"kind": store_kind, "schema_from": "db/schema.sql"},
        }
    )
    call, world = _open_chat_world(
        tmp_path, contract, deferred_runtime=deferred_runtime
    )
    try:
        checked = call("check_world", {})
        assert "not applicable" not in checked["content"][0]["text"].lower()

        added = call(
            "add_world_check",
            {"name": "tickets", "code": "def check(world): return None"},
        )
        assert "not applicable" not in added["content"][0]["text"].lower()

        refused = call("save_world", {})
        assert refused.get("is_error"), refused
        text = refused["content"][0]["text"]
        assert store_kind in text and "db/schema.sql" in text
        assert not world_saved(tmp_path)
    finally:
        world.close()


def test_tool_free_database_with_own_loader_saves_empty_deferred_world_with_warning(
    tmp_path: Path,
) -> None:
    contract = AgentContract.model_validate(
        {
            "agent": "self-seeded-db-chat",
            "modality": "chat",
            "conversational": True,
            "tools": [],
            "real_use_cases": ["Inspect seeded tickets"],
            "data_store": {"kind": "postgres", "loaded_by": "app.seed:load"},
        }
    )
    call, world = _open_chat_world(tmp_path, contract, deferred_runtime=True)
    try:
        saved = call("save_world", {})
        assert not saved.get("is_error"), saved
        text = saved["content"][0]["text"]
        assert "WARNING" in text and "postgres" in text and "app.seed:load" in text
        assert world_saved(tmp_path)
    finally:
        world.close()


def test_simulated_site_browser_world_preserves_stateful_and_static_behavior(
    tmp_path: Path,
) -> None:
    stateful = AgentContract.model_validate(
        {
            "agent": "stateful-browser-agent",
            "modality": "chat",
            "conversational": True,
            "tools": [],
            "environment_needs": ["browser"],
            "data_schema": {"tickets": {"id": "text", "status": "text"}},
            "surface": {
                "sites": [
                    {
                        "name": "portal",
                        "host": "portal.example.test",
                        "mode": "simulated",
                        "purpose": "Ticket portal",
                        "key_flows": ["list_tickets"],
                    }
                ],
            },
            "real_use_cases": ["Resolve tickets on portal"],
        }
    )
    call, world = _open_chat_world(
        tmp_path / "stateful", stateful, deferred_runtime=True
    )
    try:
        checked = call("check_world", {})
        assert "not applicable" not in checked["content"][0]["text"].lower()

        added = call(
            "add_world_check",
            {"name": "tickets", "code": "def check(world): return None"},
        )
        assert "not applicable" not in added["content"][0]["text"].lower()
    finally:
        world.close()

    static = AgentContract.model_validate(
        {
            "agent": "static-browser-agent",
            "modality": "chat",
            "conversational": True,
            "tools": [],
            "data_store": {"kind": "none"},
            "environment_needs": ["browser"],
            "surface": {
                "sites": [
                    {
                        "name": "portal",
                        "host": "portal.example.test",
                        "mode": "simulated",
                        "purpose": "Reference portal",
                        "key_flows": ["read"],
                    }
                ],
            },
            "real_use_cases": ["Read portal pages"],
        }
    )
    call, world = _open_chat_world(tmp_path / "static", static, deferred_runtime=True)
    try:
        before_site = call("save_world", {})
        assert before_site.get("is_error")
        assert "site_required" in before_site["content"][0]["text"]

        assert not call(
            "scaffold_site", {"name": "portal", "host": "portal.example.test"}
        ).get("is_error")
        assert not call(
            "write_site_file",
            {
                "path": "index.html",
                "content": (
                    "<!doctype html><html><head><title>Portal</title></head>"
                    "<body><form><input name='q'><button>Go</button></form>"
                    "<select><option>a</option></select></body></html>"
                ),
            },
        ).get("is_error")
        assert not call("save_site", {}).get("is_error")

        after_site = call("save_world", {})
        assert not after_site.get("is_error"), after_site
        assert world_saved(tmp_path / "static")
    finally:
        world.close()


def test_populated_world_still_enforces_mutation_testing_and_stuck_guard(
    tmp_path: Path,
) -> None:
    contract = AgentContract(
        agent="orders-chat",
        modality="chat",
        conversational=True,
        tools=[],
        real_use_cases=["Inspect orders"],
        data_store={"kind": "postgres"},
    )
    call, world = _open_chat_world(tmp_path, contract, deferred_runtime=True)
    try:
        assert not call(
            "create_schema", {"sql": "CREATE TABLE orders (id TEXT PRIMARY KEY);"}
        ).get("is_error")
        assert not call("seed", {"table": "orders", "rows": [{"id": "ORD-1"}]}).get(
            "is_error"
        )
        assert not call(
            "add_world_check",
            {"name": "hollow", "code": "def check(world):\n    return None\n"},
        ).get("is_error")

        first = call("save_world", {})
        second = call("save_world", {})
        third = call("save_world", {})
        fourth = call("save_world", {})

        assert all(res.get("is_error") for res in (first, second, third, fourth))
        assert "stayed green through all world mutations" in first["content"][0]["text"]
        assert "third or later" not in first["content"][0]["text"]
        assert "third or later" not in second["content"][0]["text"]
        assert "third or later" in third["content"][0]["text"]
        # Constant error message on repeated refusals so ValidationStall can detect loops.
        assert third["content"][0]["text"] == fourth["content"][0]["text"]

        # Replacing with a real check that inspects seeded rows succeeds cleanly.
        assert not call(
            "add_world_check",
            {
                "name": "hollow",
                "code": (
                    "def check(world):\n"
                    "    return None if world.state().get('orders') else 'no orders'\n"
                ),
            },
        ).get("is_error")
        saved = call("save_world", {})
        assert not saved.get("is_error"), saved
        assert world_saved(tmp_path)
    finally:
        world.close()


def test_add_world_check_rewrite_guard_allows_many_distinct_checks_and_caps_same_name(
    tmp_path: Path,
) -> None:
    contract = AgentContract(
        agent="orders-chat",
        modality="chat",
        conversational=True,
        tools=[],
        real_use_cases=["Inspect orders"],
        data_store={"kind": "postgres"},
    )
    call, world = _open_chat_world(tmp_path, contract, deferred_runtime=True)
    try:
        assert not call(
            "create_schema", {"sql": "CREATE TABLE orders (id TEXT PRIMARY KEY);"}
        ).get("is_error")
        assert not call("seed", {"table": "orders", "rows": [{"id": "ORD-1"}]}).get(
            "is_error"
        )

        # 25 distinct checks plus a few rewrites on an unchanged world must not trip a total-edits cap.
        for idx in range(25):
            res = call(
                "add_world_check",
                {
                    "name": f"check_{idx}",
                    "code": (
                        "def check(world):\n"
                        f"    return None if world.state().get('orders') else 'empty {idx}'\n"
                    ),
                },
            )
            assert not res.get("is_error"), res

        # Broken submissions must not consume the rewrite budget for a check name.
        for idx in range(6):
            broken = call(
                "add_world_check",
                {"name": "orders_valid", "code": f"raise ValueError({idx})\n"},
            )
            assert broken.get("is_error")
            assert "is not a working check" in broken["content"][0]["text"]

        initial = call(
            "add_world_check",
            {
                "name": "orders_valid",
                "code": "def check(world):\n    return None if world.state().get('orders') else 'empty'\n",
            },
        )
        assert not initial.get("is_error"), initial

        # Up to 4 rewrites of the same check name on an unchanged world succeed; the 5th rewrite is refused.
        for idx in range(4):
            res = call(
                "add_world_check",
                {
                    "name": "orders_valid",
                    "code": f"def check(world):\n    return None if world.state().get('orders') else 'r{idx}'\n",
                },
            )
            assert not res.get("is_error"), res

        draft_before = (tmp_path / DRAFT).read_text(encoding="utf-8")
        fifth_rewrite = call(
            "add_world_check",
            {
                "name": "orders_valid",
                "code": "def check(world):\n    return None if world.state().get('orders') else 'r4'\n",
            },
        )
        sixth_rewrite = call(
            "add_world_check",
            {
                "name": "orders_valid",
                "code": "def check(world):\n    return None if world.state().get('orders') else 'r5'\n",
            },
        )
        assert fifth_rewrite.get("is_error")
        assert sixth_rewrite.get("is_error")
        assert "retried repeatedly" in fifth_rewrite["content"][0]["text"]
        assert (
            fifth_rewrite["content"][0]["text"] == sixth_rewrite["content"][0]["text"]
        )
        # Refused edits must not rewrite build-draft.json (otherwise ValidationStall resets).
        assert (tmp_path / DRAFT).read_text(encoding="utf-8") == draft_before

        # Changing the world resets the per-name rewrite counter.
        assert not call("seed", {"table": "orders", "rows": [{"id": "ORD-2"}]}).get(
            "is_error"
        )
        after_seed = call(
            "add_world_check",
            {
                "name": "orders_valid",
                "code": (
                    "def check(world):\n"
                    "    return None if len(world.state().get('orders', [])) >= 2 else 'too few'\n"
                ),
            },
        )
        assert not after_seed.get("is_error"), after_seed

        saved = call("save_world", {})
        assert not saved.get("is_error"), saved
        assert len(read_manifest(tmp_path).get("world_checks") or {}) == 26
    finally:
        world.close()


def test_add_world_check_allows_type_dunder_name_and_io_csv_stdlib(
    tmp_path: Path,
) -> None:
    contract = AgentContract(
        agent="orders-chat",
        modality="chat",
        conversational=True,
        tools=[],
        real_use_cases=["Inspect orders"],
        data_store={"kind": "postgres"},
    )
    call, world = _open_chat_world(tmp_path, contract, deferred_runtime=True)
    try:
        assert not call(
            "create_schema",
            {"sql": "CREATE TABLE orders (id TEXT PRIMARY KEY, meta TEXT);"},
        ).get("is_error")
        assert not call(
            "seed",
            {
                "table": "orders",
                "rows": [{"id": "ORD-1", "meta": '{"total": 42}'}],
            },
        ).get("is_error")

        type_name_res = call(
            "add_world_check",
            {
                "name": "row_type_name",
                "code": (
                    "def check(world):\n"
                    "    rows = world.state().get('orders') or []\n"
                    "    if not rows:\n"
                    "        return 'no orders'\n"
                    "    return None if type(rows[0]).__name__ == 'dict' else type(rows[0]).__name__\n"
                ),
            },
        )
        assert not type_name_res.get("is_error"), type_name_res
        assert "holds" in type_name_res["content"][0]["text"]

        io_csv_res = call(
            "add_world_check",
            {
                "name": "io_csv_order_check",
                "code": (
                    "import csv\n"
                    "import io\n"
                    "import json\n"
                    "import re\n"
                    "def check(world):\n"
                    "    rows = world.state().get('orders') or []\n"
                    "    if not rows:\n"
                    "        return 'no orders'\n"
                    "    parsed = list(csv.reader(io.StringIO('id\\nORD-1')))\n"
                    "    if len(parsed) < 2:\n"
                    "        return 'bad csv'\n"
                    "    for row in rows:\n"
                    "        if not re.match(r'^ORD-\\d+$', str(row.get('id', ''))):\n"
                    "            return 'bad id'\n"
                    "        data = json.loads(row['meta'])\n"
                    "        if data.get('total', 0) <= 0:\n"
                    "            return 'non-positive total'\n"
                    "    return None\n"
                ),
            },
        )
        assert not io_csv_res.get("is_error"), io_csv_res
        assert "holds" in io_csv_res["content"][0]["text"]
    finally:
        world.close()


@pytest.mark.parametrize("store_kind", sorted(NON_RELATIONAL_STORES))
def test_shared_non_relational_stores_agree_across_contract_and_source_invariants(
    tmp_path: Path, store_kind: str
) -> None:
    assert NON_RELATIONAL_STORES <= EMBEDDED_STORE_MARKERS

    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text("agent = object()\n", encoding="utf-8")
    out = tmp_path / "authoring"
    out.mkdir()
    (out / "scenarios").mkdir()
    (out / "contract.json").write_text(
        json.dumps(
            {
                "agent": "non-relational-agent",
                "tools": [{"name": "lookup", "args": ["id"]}],
                "data_store": {"kind": store_kind},
            }
        ),
        encoding="utf-8",
    )
    world = SimpleNamespace(state=lambda: {"harness_seed_sentinel": []})
    assert asyncio.run(sdi.author_invariants(source, out, world)) == []
    review = json.loads((out / sdi.ARTIFACT).read_text(encoding="utf-8"))
    assert review["status"] == "not_applicable"


@pytest.mark.parametrize("kind", ["none", "", "in_process", "filesystem", "postgres"])
def test_a_structured_configuration_does_not_change_whether_a_store_holds_state(
    kind: str,
) -> None:
    def holds_none(**store: object) -> bool:
        return holds_no_business_state(
            AgentContract.model_validate(
                {
                    "agent": "configuration-only",
                    "modality": "chat",
                    "conversational": True,
                    "tools": [],
                    "real_use_cases": ["Answer order status questions"],
                    "data_store": {"kind": kind, **store},
                }
            )
        )

    named = holds_none(configuration={"source": "environment", "ref": "DATA_DIR"})

    assert named == holds_none()
    assert named == (kind != "postgres")


def test_filesystem_store_with_variable_and_base_records_emits_one_line_build_note(
    tmp_path: Path,
) -> None:
    from fi.alk.harness import build as harness_build
    from fi.alk.harness.world.tools import (
        ignored_filesystem_base_data,
        ignored_filesystem_base_data_note,
    )

    flagged = AgentContract.model_validate(
        {
            "agent": "fs-var-records",
            "modality": "chat",
            "conversational": True,
            "tools": [],
            "real_use_cases": ["Answer order status questions"],
            "data_store": {"kind": "filesystem", "configured_by": "DATA_DIR"},
            "base_environment": {
                "orders": [{"id": "ORD-1", "status": "open"}],
                "customers": [{"id": "CUST-1"}],
                "empty_placeholder": {},
            },
        }
    )
    assert holds_no_business_state(flagged)
    assert ignored_filesystem_base_data(flagged) == (
        "DATA_DIR",
        ("customers", "orders"),
    )
    expected_note = ignored_filesystem_base_data_note(flagged)
    assert expected_note and "\n" not in expected_note

    # Prose configured_by, empty base_environment placeholders, non-filesystem stores,
    # and filesystem stores with a schema seam produce no ignored-base-data note.
    prose_contract = _filesystem_history_contract()
    empty_records_contract = AgentContract.model_validate(
        {
            "agent": "fs-var-empty",
            "modality": "chat",
            "conversational": True,
            "tools": [],
            "real_use_cases": ["Maintain chat history"],
            "data_store": {"kind": "filesystem", "configured_by": "DATA_DIR"},
            "base_environment": {"files": {"agent_state": {}, "agent_history": []}},
        }
    )
    in_memory_contract = AgentContract.model_validate(
        {
            "agent": "mem-var-records",
            "modality": "chat",
            "conversational": True,
            "tools": [],
            "real_use_cases": ["Maintain session state"],
            "data_store": {"kind": "in_memory", "configured_by": "STATE_VAR"},
            "base_environment": {"orders": [{"id": "ORD-1"}]},
        }
    )
    for other in (prose_contract, empty_records_contract, in_memory_contract):
        assert ignored_filesystem_base_data(other) is None
        assert ignored_filesystem_base_data_note(other) == ""

    flagged_dir = tmp_path / "flagged"
    flagged_dir.mkdir()
    call, world = _open_chat_world(flagged_dir, flagged, deferred_runtime=True)
    try:
        saved = call("save_world", {})
        assert not saved.get("is_error"), saved
        assert world_saved(flagged_dir)
        assert expected_note in saved["content"][0]["text"].splitlines()
        assert read_manifest(flagged_dir)["notes"] == expected_note
    finally:
        world.close()

    stage, _ = harness_build.open_stage(flagged, out=flagged_dir, deferred_runtime=True)
    assert expected_note in stage.spec.system_prompt.splitlines()

    prose_dir = tmp_path / "prose"
    prose_dir.mkdir()
    call_prose, world_prose = _open_chat_world(
        prose_dir, prose_contract, deferred_runtime=True
    )
    try:
        saved_prose = call_prose("save_world", {})
        assert not saved_prose.get("is_error"), saved_prose
        assert read_manifest(prose_dir)["notes"] == ""
    finally:
        world_prose.close()
