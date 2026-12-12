"""Frozen golden corpus cases covering schema, Python, Node, and existing fixtures."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal


@dataclass(frozen=True)
class GoldenCase:
    name: str
    fixture: str  # path relative to tests/fixtures
    kind: Literal["schema", "plan", "bundle"]
    contract: dict[str, Any] | None = None  # runtime/data_store the planner needs
    job_metadata: dict[str, Any] = field(default_factory=dict)
    expect_reason: str | None = None  # optional substring checked on refusal detail


def _http_chat_contract(
    *,
    language: str,
    command: list[str],
    workdir: str = "",
    extras: list[str] | None = None,
    version: str = "",
) -> dict[str, Any]:
    runtime: dict[str, Any] = {
        "language": language,
        "execution": "native",
        "command": command,
        "interface": {
            "kind": "http",
            "protocol": "openai_chat",
            "port": 8080,
            "path": "/v1/chat/completions",
            "health_path": "/health",
        },
    }
    if workdir:
        runtime["workdir"] = workdir
    if extras:
        runtime["extras"] = extras
    if version:
        runtime["version"] = version
    return {"modality": "chat", "runtime": runtime}


CASES: tuple[GoldenCase, ...] = (
    # --- Schema ---
    GoldenCase(
        name="schema_db_sql",
        fixture="golden_repos/schema_db_sql",
        kind="schema",
        contract={"data_store": {"kind": "postgres"}},
    ),
    GoldenCase(
        name="schema_compose_initdb",
        fixture="golden_repos/schema_compose_initdb",
        kind="schema",
        contract={
            "data_store": {"kind": "postgres"},
            "runtime": {"compose_file": "compose.yml"},
        },
    ),
    GoldenCase(
        name="alembic_simple",
        fixture="golden_repos/alembic_simple",
        kind="schema",
        contract={"data_store": {"kind": "postgres"}},
    ),
    GoldenCase(
        name="alembic_batch_enum",
        fixture="golden_repos/alembic_batch_enum",
        kind="schema",
        contract={"data_store": {"kind": "postgres"}},
    ),
    GoldenCase(
        name="alembic_unsupported_typedecorator",
        fixture="golden_repos/alembic_unsupported_typedecorator",
        kind="schema",
        contract={"data_store": {"kind": "postgres"}},
        expect_reason="unsupported column type 'EncryptedBlobType'",
    ),
    GoldenCase(
        name="readme_sql",
        fixture="golden_repos/readme_sql",
        kind="schema",
        contract={"data_store": {"kind": "postgres"}},
    ),
    GoldenCase(
        name="langgraph_pg_checkpointer",
        fixture="golden_repos/langgraph_pg_checkpointer",
        kind="bundle",
    ),
    GoldenCase(
        name="sqlite_only_alembic_raw",
        fixture="golden_repos/sqlite_only_alembic_raw",
        kind="schema",
        contract={"data_store": {"kind": "sqlite"}},
    ),
    # --- Python ---
    GoldenCase(
        name="uv_locked",
        fixture="golden_repos/uv_locked",
        kind="plan",
        contract=_http_chat_contract(language="python", command=["python", "agent.py"]),
    ),
    GoldenCase(
        name="uv_workspace_member",
        fixture="golden_repos/uv_workspace_member",
        kind="plan",
        contract=_http_chat_contract(
            language="python",
            workdir="packages/agent",
            command=["python", "agent.py"],
        ),
    ),
    GoldenCase(
        name="pyproject_no_lock",
        fixture="golden_repos/pyproject_no_lock",
        kind="plan",
        contract=_http_chat_contract(language="python", command=["python", "agent.py"]),
    ),
    GoldenCase(
        name="requirements_only",
        fixture="golden_repos/requirements_only",
        kind="plan",
        contract=_http_chat_contract(language="python", command=["python", "agent.py"]),
    ),
    GoldenCase(
        name="requirements_relative_include",
        fixture="golden_repos/requirements_relative_include",
        kind="plan",
        contract=_http_chat_contract(
            language="python",
            workdir="app",
            command=["python", "agent.py"],
        ),
    ),
    GoldenCase(
        name="setup_py_only",
        fixture="golden_repos/setup_py_only",
        kind="plan",
        contract=_http_chat_contract(language="python", command=["python", "agent.py"]),
    ),
    GoldenCase(
        name="uv_extras",
        fixture="golden_repos/uv_extras",
        kind="plan",
        contract=_http_chat_contract(
            language="python",
            extras=["voice"],
            command=["python", "agent.py"],
        ),
    ),
    GoldenCase(
        name="python_version_file",
        fixture="golden_repos/python_version_file",
        kind="plan",
        contract=_http_chat_contract(language="python", command=["python", "agent.py"]),
    ),
    GoldenCase(
        name="poetry_project_table",
        fixture="golden_repos/poetry_project_table",
        kind="plan",
        contract=_http_chat_contract(language="python", command=["python", "agent.py"]),
    ),
    # --- Node ---
    GoldenCase(
        name="npm_locked",
        fixture="golden_repos/npm_locked",
        kind="plan",
        contract=_http_chat_contract(language="node", command=["node", "index.js"]),
    ),
    GoldenCase(
        name="npm_unlocked",
        fixture="golden_repos/npm_unlocked",
        kind="plan",
        contract=_http_chat_contract(language="node", command=["node", "index.js"]),
    ),
    GoldenCase(
        name="npm_two_locks",
        fixture="golden_repos/npm_two_locks",
        kind="plan",
        contract=_http_chat_contract(language="node", command=["node", "index.js"]),
        expect_reason="expected exactly one lockfile",
    ),
    GoldenCase(
        name="pnpm_locked",
        fixture="golden_repos/pnpm_locked",
        kind="plan",
        contract=_http_chat_contract(language="node", command=["node", "index.js"]),
    ),
    GoldenCase(
        name="yarn1_locked",
        fixture="golden_repos/yarn1_locked",
        kind="plan",
        contract=_http_chat_contract(language="node", command=["node", "index.js"]),
    ),
    GoldenCase(
        name="yarn_berry_pinned",
        fixture="golden_repos/yarn_berry_pinned",
        kind="plan",
        contract=_http_chat_contract(language="node", command=["node", "index.js"]),
    ),
    GoldenCase(
        name="bun_locked",
        fixture="golden_repos/bun_locked",
        kind="plan",
        contract=_http_chat_contract(
            language="bun", command=["bun", "run", "index.ts"]
        ),
    ),
    GoldenCase(
        name="npm_workspace_ts",
        fixture="golden_repos/npm_workspace_ts",
        kind="plan",
        contract=_http_chat_contract(
            language="node",
            workdir="packages/agent",
            command=["node", "index.js"],
        ),
    ),
    GoldenCase(
        name="tsx_launcher",
        fixture="golden_repos/tsx_launcher",
        kind="plan",
        contract=_http_chat_contract(
            language="node", command=["npx", "tsx", "server.ts"]
        ),
    ),
    # --- Existing repository fixtures ---
    GoldenCase(
        name="returns_multi_agent",
        fixture="harness_agents/returns_multi_agent",
        kind="plan",
        contract={
            "modality": "chat",
            "runtime": {
                "language": "python",
                "execution": "native",
                "command": ["python", "agent.py"],
                "interface": {
                    "kind": "http",
                    "protocol": "openai_chat",
                    "port": 8080,
                    "path": "/v1/chat/completions",
                    "health_path": "/health",
                },
            },
            "runtime_dependencies": [
                {
                    "name": "returns_ledger",
                    "kind": "service",
                    "engine": "http",
                    "reached": {
                        "dsn_env": "RETURNS_API_URL",
                        "host": "127.0.0.1",
                        "port": 8090,
                    },
                    "used_by": [
                        "get_order",
                        "list_refunds",
                        "update_order_status",
                        "issue_refund",
                    ],
                }
            ],
            "tool_entrypoints": [
                {
                    "tool": name,
                    "mode": "import",
                    "module": "agent",
                    "callable": name,
                    "endpoint": endpoint,
                    "method": "POST",
                }
                for name, endpoint in (
                    ("get_order", "orders/get"),
                    ("list_refunds", "refunds/list"),
                    ("update_order_status", "orders/status"),
                    ("issue_refund", "refunds/issue"),
                )
            ],
        },
    ),
    # Deliberate refusal case: voice_analytics_agent declares an image-only ClickHouse service
    # (`engine_unsupported`), pinning that unsupported engines stay refused with flags on.
    GoldenCase(
        name="voice_analytics_agent",
        fixture="harness_agents/voice_analytics_agent",
        kind="plan",
        expect_reason="image-only service 'clickhouse'",
    ),
    GoldenCase(
        name="voice_ledger_agent",
        fixture="harness_agents/voice_ledger_agent",
        kind="schema",
        contract={
            "data_store": {"kind": "postgres", "schema_from": "init.sql"},
        },
    ),
    GoldenCase(
        name="hosted_bundle_v2_chat_authoring",
        fixture="hosted_bundle_v2/chat_authoring",
        kind="bundle",
    ),
    # Generic-pipeline production seed path (_generic_postgres_seed_artifacts):
    # one passing world-ir bundle and one compile-time refusal pinning ALK-4's trigger.
    GoldenCase(
        name="generic_postgres_world_ir",
        fixture="golden_repos/generic_postgres_world_ir",
        kind="bundle",
        job_metadata={"generic_harness_v1": True},
    ),
    GoldenCase(
        name="generic_postgres_schema_required",
        fixture="golden_repos/generic_postgres_schema_required",
        kind="bundle",
        job_metadata={"generic_harness_v1": True},
        expect_reason="no source-owned PostgreSQL schema found",
    ),
)
