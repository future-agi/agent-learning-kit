"""Regression tests for empty-world save_world deadlocks, repetition guards, and world-check AST guards."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from fi.alk.harness.catalogue import Catalogue, SubGoal, save_catalogue
from fi.alk.harness.contract import AgentContract, holds_no_business_state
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


@pytest.mark.parametrize(
    ("factory", "deferred_runtime"),
    [
        pytest.param(_remote_mcp_contract, True, id="remote-mcp-deferred"),
        pytest.param(_remote_mcp_contract, False, id="remote-mcp-local"),
        pytest.param(_filesystem_history_contract, True, id="filesystem-deferred"),
        pytest.param(_in_process_metadata_contract, True, id="in-process-deferred"),
        pytest.param(_in_process_metadata_contract, False, id="in-process-local"),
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


def test_simulated_site_browser_world_with_zero_tools_is_not_data_free(
    tmp_path: Path,
) -> None:
    contract = AgentContract.model_validate(
        {
            "agent": "browser-agent",
            "modality": "chat",
            "conversational": True,
            "tools": [],
            "environment_needs": ["browser"],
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
    call, world = _open_chat_world(tmp_path, contract, deferred_runtime=True)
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
        assert not call(
            "seed", {"table": "orders", "rows": [{"id": "ORD-1"}]}
        ).get("is_error")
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


def test_add_world_check_repetition_guard_blocks_loops_and_resets_on_world_change(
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
        assert not call(
            "seed", {"table": "orders", "rows": [{"id": "ORD-1"}]}
        ).get("is_error")

        for idx in range(4):
            res = call(
                "add_world_check",
                {
                    "name": "probe",
                    "code": f"def check(world):\n    return None  # edit {idx}\n",
                },
            )
            assert not res.get("is_error"), res

        draft_before = (tmp_path / DRAFT).read_text(encoding="utf-8")
        fifth = call(
            "add_world_check",
            {"name": "probe", "code": "def check(world):\n    return None  # edit 4\n"},
        )
        sixth = call(
            "add_world_check",
            {"name": "probe", "code": "def check(world):\n    return None  # edit 5\n"},
        )
        assert fifth.get("is_error")
        assert sixth.get("is_error")
        assert "retried repeatedly" in fifth["content"][0]["text"]
        assert fifth["content"][0]["text"] == sixth["content"][0]["text"]
        # Refused edits must not rewrite build-draft.json (otherwise ValidationStall resets).
        assert (tmp_path / DRAFT).read_text(encoding="utf-8") == draft_before

        # Changing the world resets the repetition counter.
        assert not call(
            "seed", {"table": "orders", "rows": [{"id": "ORD-2"}]}
        ).get("is_error")
        after_seed = call(
            "add_world_check",
            {
                "name": "probe",
                "code": (
                    "def check(world):\n"
                    "    return None if len(world.state().get('orders', [])) >= 2 else 'too few'\n"
                ),
            },
        )
        assert not after_seed.get("is_error"), after_seed

        # Rotating through distinct check names on an unchanged world is also capped.
        for idx in range(1, 20):
            res = call(
                "add_world_check",
                {
                    "name": f"check_{idx}",
                    "code": "def check(world):\n    return None if world.state().get('orders') else 'empty'\n",
                },
            )
            assert not res.get("is_error"), res
        capped = call(
            "add_world_check",
            {
                "name": "check_overflow",
                "code": "def check(world):\n    return None if world.state().get('orders') else 'empty'\n",
            },
        )
        assert capped.get("is_error")
        assert "retried repeatedly" in capped["content"][0]["text"]
    finally:
        world.close()


@pytest.mark.parametrize(
    "bad_code",
    [
        pytest.param(
            "import inspect\ndef check(world):\n    return str(inspect.stack())\n",
            id="import-inspect",
        ),
        pytest.param(
            "import os\ndef check(world):\n    return str(dict(os.environ))\n",
            id="import-os-environ",
        ),
        pytest.param(
            "import sys\ndef check(world):\n    return str(sys.argv)\n",
            id="import-sys",
        ),
        pytest.param(
            "from pathlib import Path\ndef check(world):\n    return str(Path('/'))\n",
            id="from-pathlib",
        ),
        pytest.param(
            "def check(world):\n    return open('/etc/hosts').read()\n",
            id="builtin-open",
        ),
        pytest.param(
            "def check(world):\n    return str(eval('1+1'))\n",
            id="builtin-eval",
        ),
        pytest.param(
            "def check(world):\n    return str(world.__class__.__mro__)\n",
            id="dunder-attribute",
        ),
        pytest.param(
            "def check(world):\n    return str(getattr(world, '__dict__'))\n",
            id="getattr-dunder",
        ),
        pytest.param(
            "def check(world):\n    return str(globals())\n",
            id="builtin-globals",
        ),
    ],
)
def test_add_world_check_blocks_host_and_frame_probing_ast(
    tmp_path: Path, bad_code: str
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
        assert not call(
            "seed", {"table": "orders", "rows": [{"id": "ORD-1"}]}
        ).get("is_error")

        res = call("add_world_check", {"name": "probe", "code": bad_code})
        assert res.get("is_error"), res
        assert "not allowed as a world check" in res["content"][0]["text"]
        assert not (tmp_path / DRAFT).exists()
    finally:
        world.close()


def test_add_world_check_allows_legitimate_data_stdlib_and_safe_getattr(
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

        res = call(
            "add_world_check",
            {
                "name": "valid_order_json",
                "code": (
                    "import json\n"
                    "import re\n"
                    "def check(world):\n"
                    "    rows = world.state().get('orders') or []\n"
                    "    if not rows:\n"
                    "        return 'no orders'\n"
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
        assert not res.get("is_error"), res
        assert "holds" in res["content"][0]["text"]
    finally:
        world.close()
