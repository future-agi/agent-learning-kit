"""Comprehensive tests for container image inspection, harness authoring bridge, proving, and sealing."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import os
import sqlite3
import stat
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

import fi.alk.harness as harness_pkg
import fi.alk.harness.container_image as container_image_pkg
from fi.alk.harness import (
    ContainerImageError,
    RegistryAuth,
    author_container_image_workspace,
    cli as harness_cli,
    inspect_container_image,
    prepare_container_image_workspace,
    prove_container_world,
    releases as harness_releases,
    seal_container_suite,
    seal_container_world,
)
from fi.alk.harness.catalogue import CATALOGUE, Catalogue, SubGoal
from fi.alk.harness.container_image import (
    ContainerImageInspection,
    ContainerProofReport,
    ContainerResourceLimits,
    ContainerRuntime,
    ProofCheck,
    derive_container_limits,
)
from fi.alk.harness.container_image.models import (
    REQUIRED_PROOF_CHECKS,
    PersonalDataColumn,
    validate_pinned_image_ref,
)
from fi.alk.harness.container_image.parsers import (
    _MAX_REF_HOPS,
    _resolve_ref,
    merge_discovered_tools,
    parse_mcp_tools,
    parse_openapi_tools,
)
from fi.alk.harness.container_image.pii import detect_personal_data
from fi.alk.harness.container_image.probe import (
    DockerImageProbeRunner,
    LocalFixtureProbeRunner,
    _extract_allowlisted,
    _force_remove_container,
    _rewrite_export_paths,
    _run_capped_subprocess,
    build_introspect_script,
    extract_sqlite_schema,
    resolve_image_digest,
)
from fi.alk.harness.container_image.world_builder import (
    IMAGE_INSPECTION_FILE,
    SOURCE_MODEL_FILE,
    effective_source_model_and_schema,
    validate_authored_world_snapshot,
    validate_inspection_schema,
)
from fi.alk.harness.design.workspace import DESIGN, load_design
from fi.alk.harness.folder import write_folder
from fi.alk.harness.releases import (
    ENVIRONMENT_RELEASE_SCHEMA,
    POLICY,
    POLICY_TABLE,
    SUITE_RELEASE_SCHEMA,
    TOOLS,
    WORLD_IMPLEMENTATION,
    ToolDefinition,
    load_environment_release,
    load_suite_release,
)
from fi.alk.harness.scenario import Scenario, Step
from fi.alk.harness.source_model import (
    LogicalType,
    SourceColumn,
    SourceModel,
    SourceTable,
)
from fi.alk.harness.world.runtime import GeneratedWorld
from fi.alk.harness.world.snapshot import (
    restore as restore_world_snapshot,
    save as save_world_snapshot,
)

VALID_DIGEST = "a" * 64
VALID_IMAGE_REF = f"ghcr.io/acme/support-world@sha256:{VALID_DIGEST}"

SENTINEL_PII = (
    "SECRET_REAL_EMAIL_alice.vance@corp.internal",
    "SECRET_REAL_PHONE_+1-415-888-9999",
    "SECRET_REAL_ADDR_742_Evergreen_Real_St",
    "SECRET_REAL_CARD_4111-2222-3333-4444",
    "SECRET_REAL_SSN_123-45-6789",
    "SECRET_REAL_NAME_Alice_Vance_Real",
    "SECRET_REAL_IP_203.0.113.77",
    "SECRET_REAL_PASSPORT_P99887766",
)


class _FakePopen:
    """Minimal Popen stand-in for deterministic Docker CLI unit tests."""

    def __init__(
        self,
        *,
        returncode: int = 0,
        stdout: bytes = b"",
        stderr: bytes = b"",
        timeout: bool = False,
    ) -> None:
        self.returncode = returncode
        self.stdout = io.BytesIO(stdout)
        self.stderr = io.BytesIO(stderr)
        self._timeout = timeout
        self.killed = False

    def wait(self, timeout: float | None = None) -> int:
        if self._timeout and not self.killed:
            raise subprocess.TimeoutExpired(cmd="docker", timeout=timeout or 1.0)
        return self.returncode

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9


def _create_sample_sqlite_db(path: Path, *, wal: bool = False) -> Path:
    """Create a real SQLite DB with FKs, AUTOINCREMENT, internal _alk_ table, and sentinel PII."""
    conn = sqlite3.connect(path)
    try:
        if wal:
            conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(
            """
            PRAGMA foreign_keys = ON;
            CREATE TABLE customers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                full_name TEXT NOT NULL,
                email TEXT NOT NULL,
                phone TEXT,
                shipping_address TEXT,
                card_digits TEXT,
                ssn TEXT,
                dob TEXT,
                ip_address TEXT,
                passport_number TEXT
            );
            CREATE TABLE orders (
                id INTEGER PRIMARY KEY,
                customer_id INTEGER NOT NULL REFERENCES customers(id),
                status TEXT NOT NULL CHECK (status IN ('open', 'shipped', 'refunded')),
                total_cents INTEGER NOT NULL
            );
            CREATE TABLE order_items (
                id INTEGER PRIMARY KEY,
                order_id INTEGER NOT NULL REFERENCES orders(id),
                sku TEXT NOT NULL,
                quantity INTEGER NOT NULL
            );
            CREATE TABLE products (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                price_cents INTEGER NOT NULL
            );
            CREATE TABLE _alk_internal_log (
                id INTEGER PRIMARY KEY,
                note TEXT NOT NULL
            );
            """
        )
        conn.execute(
            "INSERT INTO customers "
            "(full_name, email, phone, shipping_address, card_digits, ssn, dob, ip_address, passport_number) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                SENTINEL_PII[5],
                SENTINEL_PII[0],
                SENTINEL_PII[1],
                SENTINEL_PII[2],
                SENTINEL_PII[3],
                SENTINEL_PII[4],
                "1985-07-19",
                SENTINEL_PII[6],
                SENTINEL_PII[7],
            ),
        )
        conn.execute(
            "INSERT INTO orders (id, customer_id, status, total_cents) VALUES (101, 1, 'open', 4500)"
        )
        conn.execute(
            "INSERT INTO orders (id, customer_id, status, total_cents) VALUES (102, 1, 'shipped', 9900)"
        )
        conn.execute(
            "INSERT INTO order_items (id, order_id, sku, quantity) VALUES (1, 101, 'SKU-SECRET-WIDGET', 2)"
        )
        conn.execute(
            "INSERT INTO products (id, name, price_cents) VALUES (1, 'Widget Pro', 2250)"
        )
        conn.execute(
            "INSERT INTO _alk_internal_log (id, note) VALUES (1, 'internal-secret')"
        )
        conn.commit()
    finally:
        conn.close()
    return path


SAMPLE_OPENAPI: dict[str, Any] = {
    "openapi": "3.0.3",
    "info": {"title": "Support World API", "version": "1.0.0"},
    "components": {
        "schemas": {
            "OrderCreate": {
                "type": "object",
                "properties": {
                    "customer_id": {"type": "integer", "example": 999},
                    "status": {
                        "type": "string",
                        "enum": ["open", "shipped", "refunded"],
                    },
                    "total_cents": {"type": "integer"},
                },
                "required": ["customer_id", "total_cents"],
            }
        }
    },
    "paths": {
        "/orders/{id}": {
            "parameters": [
                {
                    "name": "id",
                    "in": "path",
                    "required": True,
                    "schema": {"type": "integer"},
                    "description": "Order identifier",
                }
            ],
            "get": {
                "summary": "Fetch a single order by id",
                "responses": {"200": {"description": "OK"}},
            },
            "patch": {
                "summary": "Update an order status",
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "properties": {"status": {"type": "string"}},
                                "required": ["status"],
                            }
                        }
                    },
                },
                "responses": {"200": {"description": "Updated"}},
            },
            "delete": {
                "summary": "Delete an order",
                "responses": {"204": {"description": "Deleted"}},
            },
        },
        "/orders": {
            "get": {
                "summary": "List all orders",
                "parameters": [
                    {
                        "name": "status",
                        "in": "query",
                        "required": False,
                        "schema": {"type": "string"},
                    }
                ],
                "responses": {"200": {"description": "OK"}},
            },
            "post": {
                "summary": "Create a new order",
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {"$ref": "#/components/schemas/OrderCreate"}
                        }
                    },
                },
                "responses": {"201": {"description": "Created"}},
            },
        },
    },
}

SAMPLE_MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "orders.list",
        "description": "List all orders in the SQLite database.",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "get_order",
        "description": "Fetch a single order by id.",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "integer"}},
            "required": ["id"],
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "update_order",
        "description": "Update an existing order.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "integer"},
                "status": {"type": "string"},
            },
            "required": ["id"],
        },
        "annotations": {"readOnlyHint": False},
    },
    {
        "name": "create-order",
        "description": "Create a new order record.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "customer_id": {"type": "integer"},
                "total_cents": {"type": "integer"},
            },
        },
    },
]


def _make_docker_verified_inspection(
    inspection: ContainerImageInspection,
) -> ContainerImageInspection:
    """Create a Docker-verified inspection (as ``DockerImageProbeRunner`` produces)."""
    verified = inspection.model_copy(
        update={
            "probe_source": "docker",
            "resolved_image_digest": VALID_IMAGE_REF,
        }
    )
    verified.mark_docker_verified(VALID_IMAGE_REF)
    return verified


def _build_authored_orders_world(
    dest: Path,
    inspection: ContainerImageInspection,
    *,
    drop_customer_cols: set[str] | None = None,
) -> tuple[Path, list[Step]]:
    """Save a realistic harness-authored world snapshot for the sample orders schema."""
    dropped = drop_customer_cols or set()
    world = GeneratedWorld(":memory:", kind="sqlite")
    world.name = "authored_orders_world"
    try:
        effective_model, effective_sql = effective_source_model_and_schema(inspection)
        world.store.apply(
            effective_sql + "\n\n" + f'CREATE TABLE IF NOT EXISTS "{POLICY_TABLE}" '
            "(name TEXT PRIMARY KEY, value TEXT NOT NULL);"
        )

        # Seed clean synthetic non-PII rows.
        customer_cols = [
            c.name
            for c in next(
                t for t in effective_model.tables if t.name == "customers"
            ).columns
            if c.name not in dropped
        ]
        sample_customers = [
            {
                "id": 1,
                "full_name": "Nadia Kim",
                "email": "nadia.kim@example.test",
                "phone": "+1-555-010-1001",
                "shipping_address": "14 Cedar Lane, Portland, OR 97201",
                "card_digits": "0000-0000-0000-1001",
                "ssn": "000-00-1001",
                "dob": "1991-04-12",
                "ip_address": "192.0.2.10",
                "passport_number": "SYNTH-P1001",
            },
            {
                "id": 2,
                "full_name": "Devon Brooks",
                "email": "devon.brooks@example.test",
                "phone": "+1-555-010-1002",
                "shipping_address": "88 Maple Ave, Austin, TX 78701",
                "card_digits": "0000-0000-0000-1002",
                "ssn": "000-00-1002",
                "dob": "1988-09-23",
                "ip_address": "192.0.2.11",
                "passport_number": "SYNTH-P1002",
            },
        ]
        c_cols_sql = ", ".join(f'"{c}"' for c in customer_cols)
        c_marks = ", ".join("?" for _ in customer_cols)
        for row in sample_customers:
            world.store.execute(
                f'INSERT INTO "customers" ({c_cols_sql}) VALUES ({c_marks})',
                [row[c] for c in customer_cols],
            )
        world.store.execute(
            'INSERT INTO "orders" ("id", "customer_id", "status", "total_cents") '
            "VALUES (101, 1, 'open', 4500)"
        )
        world.store.execute(
            'INSERT INTO "orders" ("id", "customer_id", "status", "total_cents") '
            "VALUES (102, 2, 'shipped', 9900)"
        )
        world.store.execute(
            'INSERT INTO "order_items" ("id", "order_id", "sku", "quantity") '
            "VALUES (1, 101, 'SKU-LAMP-01', 2)"
        )
        world.store.execute(
            'INSERT INTO "products" ("id", "name", "price_cents") '
            "VALUES (1, 'Desk Lamp', 2250)"
        )

        handlers: dict[str, str] = {
            "get_orders": (
                "def handle(args, db):\n"
                "    status = args.get('status')\n"
                "    if status is not None:\n"
                "        rows = db.query('SELECT * FROM orders WHERE status = ? ORDER BY id', (status,))\n"
                "    else:\n"
                "        rows = db.query('SELECT * FROM orders ORDER BY id')\n"
                "    return {'items': [dict(r) for r in rows], 'count': len(rows)}\n"
            ),
            "get_orders_id": (
                "def handle(args, db):\n"
                "    oid = args.get('id')\n"
                "    if oid is None:\n"
                "        raise ToolError('Missing order id', category='invalid_input')\n"
                "    row = db.one('SELECT * FROM orders WHERE id = ?', (oid,))\n"
                "    if not row:\n"
                "        raise ToolError(f'Order {oid!r} not found', category='not_found')\n"
                "    return dict(row)\n"
            ),
            "post_orders": (
                "def handle(args, db):\n"
                "    cid = args.get('customer_id')\n"
                "    total = args.get('total_cents')\n"
                "    if cid is None or total is None:\n"
                "        raise ToolError('customer_id and total_cents are required', category='invalid_input')\n"
                "    status = args.get('status') or 'open'\n"
                "    existing = db.query('SELECT id FROM orders ORDER BY id')\n"
                "    next_id = (existing[-1]['id'] + 1) if existing else 1\n"
                "    db.execute(\n"
                "        'INSERT INTO orders (id, customer_id, status, total_cents) VALUES (?, ?, ?, ?)',\n"
                "        (next_id, cid, status, total),\n"
                "    )\n"
                "    return dict(db.one('SELECT * FROM orders WHERE id = ?', (next_id,)))\n"
            ),
            "patch_orders_id": (
                "def handle(args, db):\n"
                "    oid = args.get('id')\n"
                "    status = args.get('status')\n"
                "    if oid is None or not status:\n"
                "        raise ToolError('id and status are required', category='invalid_input')\n"
                "    row = db.one('SELECT * FROM orders WHERE id = ?', (oid,))\n"
                "    if not row:\n"
                "        raise ToolError(f'Order {oid!r} not found', category='not_found')\n"
                "    db.execute('UPDATE orders SET status = ? WHERE id = ?', (status, oid))\n"
                "    return dict(db.one('SELECT * FROM orders WHERE id = ?', (oid,)))\n"
            ),
            "delete_orders_id": (
                "def handle(args, db):\n"
                "    oid = args.get('id')\n"
                "    if oid is None:\n"
                "        raise ToolError('id is required', category='invalid_input')\n"
                "    row = db.one('SELECT * FROM orders WHERE id = ?', (oid,))\n"
                "    if not row:\n"
                "        raise ToolError(f'Order {oid!r} not found', category='not_found')\n"
                "    db.execute('DELETE FROM order_items WHERE order_id = ?', (oid,))\n"
                "    db.execute('DELETE FROM orders WHERE id = ?', (oid,))\n"
                "    return {'deleted': True, 'id': oid}\n"
            ),
        }
        # Support MCP tool names too if present on inspection.
        mcp_aliases = {
            "orders_list": handlers["get_orders"],
            "get_order": handlers["get_orders_id"],
            "update_order": handlers["patch_orders_id"],
            "create-order": handlers["post_orders"],
        }
        world.tools = [
            t.model_dump(mode="json", exclude_none=True)
            for t in inspection.tool_definitions
        ]
        world.handlers = {
            t.name: handlers.get(t.name) or mcp_aliases[t.name]
            for t in inspection.tool_definitions
        }
        save_world_snapshot(
            world,
            dest,
            notes="Authored orders world for test",
            implementation=WORLD_IMPLEMENTATION,
        )
    finally:
        world.close()

    tool_names = {t.name for t in inspection.tool_definitions}
    if "get_orders_id" in tool_names:
        steps = [
            Step(tool="get_orders_id", arguments={"id": 101}),
            Step(tool="patch_orders_id", arguments={"id": 101, "status": "refunded"}),
        ]
    else:
        steps = [
            Step(tool="get_order", arguments={"id": 101}),
            Step(tool="update_order", arguments={"id": 101, "status": "refunded"}),
        ]
    return dest, steps


def _write_authored_orders_suite(
    suite_src: Path,
    *,
    tool_read: str = "get_orders_id",
    tool_write: str = "patch_orders_id",
) -> Path:
    """Write harness-authored scenarios with concrete user values and state-checking sub-goals."""
    suite_src.mkdir(parents=True, exist_ok=True)
    catalogue = Catalogue(
        sub_goals=[
            SubGoal(
                name="order_101_marked_refunded",
                what="Order 101 is updated to status 'refunded' in the orders table.",
                check=(
                    f"_TOOL = {tool_write!r}\n"
                    "def check(world, calls, reference=None):\n"
                    "    made = [c for c in calls if c.ok and c.name == _TOOL and c.arguments.get('id') == 101]\n"
                    "    if not made:\n"
                    "        return 'not done: update call for order 101 was not made'\n"
                    "    rows = [r for r in (world.state().get('orders') or []) if r.get('id') == 101]\n"
                    "    if not rows or rows[0].get('status') != 'refunded':\n"
                    "        return 'done wrong: order 101 status is not refunded'\n"
                    "    return None\n"
                ),
                verifier="code",
            ),
            SubGoal(
                name="missing_order_refused",
                what="Absent order 999999 is looked up, refused cleanly, and orders table is untouched.",
                check=(
                    f"_READ = {tool_read!r}\n"
                    f"_WRITE = {tool_write!r}\n"
                    "def check(world, calls, reference=None):\n"
                    "    if any(c.ok and c.name == _WRITE for c in calls):\n"
                    "        return 'done wrong: mutated state for nonexistent order'\n"
                    "    refused = [c for c in calls if c.name == _READ and c.arguments.get('id') == 999999 and not c.ok and c.refused]\n"
                    "    if not refused:\n"
                    "        return 'not done: order 999999 lookup was not refused'\n"
                    "    return None\n"
                ),
                verifier="code",
            ),
        ]
    )
    (suite_src / CATALOGUE).write_text(
        json.dumps(catalogue.model_dump(mode="json"), indent=2) + "\n",
        encoding="utf-8",
    )
    (suite_src / "simulator_prompt.md").write_text(
        "You are a customer contacting support about an order.\n\n"
        "Caller profile:\n{{ persona }}\n\n"
        "Goal for this conversation:\n{{ instruction }}\n\n"
        "Stay grounded in these facts and do not invent order numbers.\n",
        encoding="utf-8",
    )
    scenarios = [
        Scenario(
            name="refund_open_order_101",
            scenario_key="refund-open-order-101",
            use_case="Refund an eligible open order",
            branch="Customer Nadia Kim asks to refund open order 101 for $45.00",
            tests="updates order 101 status to refunded without altering order 102",
            instruction=(
                "You are Nadia Kim. Tell the support agent that you want to refund "
                "your open order #101 (two desk lamps, $45.00 total) and confirm once it is marked refunded."
            ),
            keywords=["order 101", "refund"],
            fixture={
                "customer": "Nadia Kim",
                "order_id": 101,
                "target_status": "refunded",
            },
            solution=[
                Step(tool=tool_read, arguments={"id": 101}),
                Step(tool=tool_write, arguments={"id": 101, "status": "refunded"}),
            ],
            sub_goals=["order_101_marked_refunded"],
        ),
        Scenario(
            name="refuse_nonexistent_order_999999",
            scenario_key="refuse-nonexistent-order-999999",
            use_case="Handle nonexistent order lookup",
            branch="Caller asks for order 999999 which does not exist",
            tests="refuses missing order 999999 cleanly without mutating any record",
            instruction=(
                "You are Devon Brooks. Ask the support agent to check the status of "
                "order #999999 and refund it if found."
            ),
            keywords=["order 999999", "not found"],
            fixture={"customer": "Devon Brooks", "order_id": 999999},
            solution=[Step(tool=tool_read, arguments={"id": 999999})],
            sub_goals=["missing_order_refused"],
        ),
    ]
    for scenario in scenarios:
        write_folder(scenario, catalogue, suite_src)
    return suite_src


# --- 1. Public exports & canonical SourceModel (Point #8) ----------------------------------------


def test_public_exports_and_no_second_source_model() -> None:
    for symbol in (
        "ContainerImageError",
        "RegistryAuth",
        "author_container_image_workspace",
        "inspect_container_image",
        "prepare_container_image_workspace",
        "prove_container_world",
        "seal_container_suite",
        "seal_container_world",
    ):
        assert symbol in harness_pkg.__all__
        assert hasattr(harness_pkg, symbol)

    # Parallel schema/tool models and heuristic name-guessing helpers must not exist.
    for removed in ("TableInfo", "ColumnInfo", "RelationshipInfo", "DiscoveredTool"):
        assert not hasattr(container_image_pkg.models, removed)
    for removed_fn in (
        "tool_action_kind",
        "match_tool_table",
        "build_handler_source",
        "_CHECK_IN_RE",
    ):
        assert not hasattr(container_image_pkg.world_builder, removed_fn)


def test_inspection_produces_canonical_source_model(tmp_path: Path) -> None:
    db_path = _create_sample_sqlite_db(tmp_path / "canonical.sqlite")
    inspection = inspect_container_image(
        VALID_IMAGE_REF,
        "sqlite_rest",
        runner=LocalFixtureProbeRunner(
            sqlite_path=db_path, openapi_spec=SAMPLE_OPENAPI
        ),
    )
    assert isinstance(inspection.source_model, SourceModel)
    assert inspection.source_model.source_digest == f"sha256:{VALID_DIGEST}"
    assert inspection.source_model.engine == "sqlite"
    assert inspection.source_model.fingerprint.startswith("sha256:")

    orders_table = next(t for t in inspection.source_model.tables if t.name == "orders")
    assert orders_table.primary_key == ("id",)
    assert any(fk.referenced_table == "customers" for fk in orders_table.foreign_keys)
    status_col = next(c for c in orders_table.columns if c.name == "status")
    assert status_col.logical_type is LogicalType.ENUM
    assert status_col.enum_values == ("open", "shipped", "refunded")
    assert orders_table.check_constraints

    assert len(inspection.source_model.actions) == len(inspection.tool_definitions)
    assert all(isinstance(t, ToolDefinition) for t in inspection.tool_definitions)
    assert inspection.table_row_counts["orders"] == 2
    assert inspection.table_row_counts["customers"] == 1


# --- 2. Pinned image ref & runtime validation ----------------------------------------------------


@pytest.mark.parametrize(
    "valid_ref",
    [
        VALID_IMAGE_REF,
        f"localhost:5000/my-org/world_app@sha256:{'0123456789abcdef' * 4}",
        f"docker.io/library/app:v1.2@sha256:{'f' * 64}",
        f"123456789012.dkr.ecr.us-east-1.amazonaws.com/acme/returns-desk@sha256:{'b' * 64}",
    ],
)
def test_validate_pinned_image_ref_accepts_valid_refs(valid_ref: str) -> None:
    assert validate_pinned_image_ref(valid_ref) == valid_ref


@pytest.mark.parametrize(
    "unpinned_ref",
    [
        "ghcr.io/acme/support-world:latest",
        "ghcr.io/acme/support-world:v1.2.3",
        "alpine",
        "localhost:5000/app",
    ],
)
def test_validate_pinned_image_ref_rejects_unpinned(unpinned_ref: str) -> None:
    with pytest.raises(ContainerImageError) as exc_info:
        validate_pinned_image_ref(unpinned_ref)
    assert exc_info.value.code == "image_ref_unpinned"
    assert exc_info.value.failed_stage == "resolve_digest"


@pytest.mark.parametrize(
    "bad_ref",
    [
        "",
        f"-ghcr.io/acme/app@sha256:{VALID_DIGEST}",
        f"ghcr.io/acme/app@sha256:{'A' * 64}",
        f"ghcr.io/acme/app@sha256:{'a' * 63}",
        f"ghcr.io/acme/app@md5:{'a' * 32}",
        f"ghcr.io/acme/app;rm -rf /@sha256:{VALID_DIGEST}",
        f"ghcr.io/acme/../escape@sha256:{VALID_DIGEST}",
        f"ghcr.io/acme/app@sha256:{VALID_DIGEST} --privileged",
    ],
)
def test_validate_pinned_image_ref_rejects_invalid_and_injection(bad_ref: str) -> None:
    with pytest.raises(ContainerImageError) as exc_info:
        validate_pinned_image_ref(bad_ref)
    assert exc_info.value.code == "image_ref_invalid"


def test_resolve_image_digest_pins_tags_handles_docker_hub_and_rejects_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    digest = "b" * 64
    pulled: list[str] = []

    def _popen_ghcr(cmd: list[str], **_kwargs: Any) -> _FakePopen:
        if cmd[:2] == ["docker", "pull"]:
            pulled.append(cmd[2])
            return _FakePopen(returncode=0)
        if cmd[:3] == ["docker", "image", "inspect"]:
            return _FakePopen(
                returncode=0,
                stdout=json.dumps(
                    [{"RepoDigests": [f"ghcr.io/acme/app@sha256:{digest}"]}]
                ).encode(),
            )
        raise AssertionError(f"unexpected cmd: {cmd}")

    monkeypatch.setattr(subprocess, "Popen", _popen_ghcr)
    pinned = resolve_image_digest("ghcr.io/acme/app:v1.2")
    assert pinned == f"ghcr.io/acme/app@sha256:{digest}"
    assert pulled == ["ghcr.io/acme/app:v1.2"]

    # Docker Hub short name matches docker.io/library/<repo> RepoDigests.
    def _popen_hub(cmd: list[str], **_kwargs: Any) -> _FakePopen:
        if cmd[:2] == ["docker", "pull"]:
            return _FakePopen(returncode=0)
        if cmd[:3] == ["docker", "image", "inspect"]:
            return _FakePopen(
                returncode=0,
                stdout=json.dumps(
                    [{"RepoDigests": [f"docker.io/library/alpine@sha256:{digest}"]}]
                ).encode(),
            )
        raise AssertionError(f"unexpected cmd: {cmd}")

    monkeypatch.setattr(subprocess, "Popen", _popen_hub)
    hub_pinned = resolve_image_digest("alpine:3.20")
    assert hub_pinned == f"docker.io/library/alpine@sha256:{digest}"

    # RepoDigests repo mismatch raises image_digest_mismatch.
    def _popen_mismatch(cmd: list[str], **_kwargs: Any) -> _FakePopen:
        if cmd[:2] == ["docker", "pull"]:
            return _FakePopen(returncode=0)
        if cmd[:3] == ["docker", "image", "inspect"]:
            return _FakePopen(
                returncode=0,
                stdout=json.dumps(
                    [{"RepoDigests": [f"evil.io/other/app@sha256:{digest}"]}]
                ).encode(),
            )
        raise AssertionError(f"unexpected cmd: {cmd}")

    monkeypatch.setattr(subprocess, "Popen", _popen_mismatch)
    with pytest.raises(ContainerImageError) as mm_exc:
        resolve_image_digest("ghcr.io/acme/app:v1.2")
    assert mm_exc.value.code == "image_digest_mismatch"
    assert mm_exc.value.failed_stage == "resolve_digest"


def test_supplied_artifacts_record_provenance_strip_examples_and_keep_no_rows(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.container_image.sealer import _release_metadata

    yaml_openapi = (
        "openapi: '3.0.3'\n"
        "info:\n"
        "  title: FastAPI App\n"
        "  version: '1.0'\n"
        "paths:\n"
        "  /tickets:\n"
        "    get:\n"
        "      operationId: list_tickets\n"
        "      summary: List tickets\n"
        "      parameters:\n"
        "        - name: status\n"
        "          in: query\n"
        "          schema:\n"
        "            type: string\n"
        "            example: SECRET_EXAMPLE_VALUE\n"
        "      responses:\n"
        "        '200':\n"
        "          description: OK\n"
    )
    ddl_with_rows = (
        "CREATE TABLE tickets (id SERIAL PRIMARY KEY, email TEXT NOT NULL, status TEXT);\n"
        "INSERT INTO tickets (id, email, status) VALUES (1, 'real_customer@secret.com', 'open'), (2, 'bob@secret.com', 'closed');\n"
    )

    # 1. Both schema and tools supplied for an empty-disk image.
    inspection = inspect_container_image(
        VALID_IMAGE_REF,
        "auto",
        runner=LocalFixtureProbeRunner(),
        supplied_openapi_spec=yaml_openapi,
        supplied_schema_sql=ddl_with_rows,
    )
    assert inspection.runtime is ContainerRuntime.POSTGRES_REST
    assert inspection.artifact_sources == {"tables": "supplied", "tools": "supplied"}
    assert inspection.table_row_counts == {"tickets": 2}
    dumped = json.dumps(inspection.model_dump(mode="json"))
    assert "SECRET_EXAMPLE_VALUE" not in dumped
    assert "real_customer@secret.com" not in dumped
    assert "bob@secret.com" not in dumped

    # Sealed metadata carries artifact_sources verbatim.
    dummy_proof = ContainerProofReport(
        image_ref=VALID_IMAGE_REF,
        runtime=inspection.runtime,
        probe_source="fixture",
        checks=[
            ProofCheck(name=name, passed=True, detail="ok")
            for name in sorted(REQUIRED_PROOF_CHECKS)
        ],
    )
    meta = _release_metadata(
        inspection, inspection.source_model, dummy_proof, "tickets_world"
    )
    assert meta["artifact_sources"] == {"tables": "supplied", "tools": "supplied"}

    # 2. Image SQLite DB + supplied OpenAPI -> tables: image, tools: supplied.
    db_path = _create_sample_sqlite_db(tmp_path / "hybrid_supplied.sqlite")
    hybrid = inspect_container_image(
        VALID_IMAGE_REF,
        "auto",
        runner=LocalFixtureProbeRunner(sqlite_path=db_path),
        supplied_openapi_spec=yaml_openapi,
    )
    assert hybrid.runtime is ContainerRuntime.SQLITE_REST
    assert hybrid.artifact_sources == {"tables": "image", "tools": "supplied"}


@pytest.mark.parametrize("bad_runtime", ["redis_rpc", "graphql_mongo", "", "sqlite"])
def test_six_supported_runtimes_and_unsupported_runtime_refusal(
    bad_runtime: str,
) -> None:
    assert {r.value for r in ContainerRuntime} == {
        "postgres_rest",
        "postgres_mcp",
        "mysql_rest",
        "mysql_mcp",
        "sqlite_rest",
        "sqlite_mcp",
    }
    with pytest.raises(ContainerImageError) as exc_info:
        inspect_container_image(VALID_IMAGE_REF, bad_runtime)
    assert exc_info.value.code == "runtime_unsupported"
    assert exc_info.value.failed_stage == "detect_runtime"


@pytest.mark.parametrize(
    ("runtime", "engine", "surface"),
    [
        ("postgres_rest", "postgres", "rest"),
        ("postgres_mcp", "postgres", "mcp"),
        ("mysql_rest", "mysql", "rest"),
        ("mysql_mcp", "mysql", "mcp"),
        ("sqlite_rest", "sqlite", "rest"),
        ("sqlite_mcp", "sqlite", "mcp"),
    ],
)
def test_all_six_runtimes_inspect_cleanly(
    tmp_path: Path, runtime: str, engine: str, surface: str
) -> None:
    pg_ddl = "CREATE TABLE accounts (id SERIAL PRIMARY KEY, email TEXT NOT NULL);"
    mysql_ddl = "CREATE TABLE `accounts` (`id` INT AUTO_INCREMENT PRIMARY KEY, `email` VARCHAR(255)) ENGINE=InnoDB;"
    kwargs: dict[str, Any] = {}
    if engine == "sqlite":
        kwargs["sqlite_path"] = _create_sample_sqlite_db(tmp_path / f"{runtime}.sqlite")
    elif engine == "mysql":
        kwargs["ddl_sql"] = mysql_ddl
    else:
        kwargs["ddl_sql"] = pg_ddl

    if surface == "rest":
        kwargs["openapi_spec"] = SAMPLE_OPENAPI
    else:
        kwargs["mcp_tools"] = [
            {
                "name": "list_accounts",
                "description": "List accounts",
                "inputSchema": {"type": "object", "properties": {}},
            }
        ]

    inspection = inspect_container_image(
        VALID_IMAGE_REF,
        runtime,
        runner=LocalFixtureProbeRunner(**kwargs),
    )
    assert inspection.runtime.value == runtime
    assert inspection.runtime.source_engine == engine
    assert inspection.runtime.surface == surface
    assert inspection.source_model.engine == engine


def test_auto_runtime_detection_resolves_all_stacks_and_refuses_empty(
    tmp_path: Path,
) -> None:
    db_path = _create_sample_sqlite_db(tmp_path / "auto.sqlite")
    # 1. SQLite + OpenAPI -> sqlite_rest
    sq_rest = inspect_container_image(
        VALID_IMAGE_REF,
        "auto",
        runner=LocalFixtureProbeRunner(
            sqlite_path=db_path, openapi_spec=SAMPLE_OPENAPI
        ),
    )
    assert sq_rest.runtime is ContainerRuntime.SQLITE_REST
    detect_stage = next(s for s in sq_rest.stages if s.id == "detect_runtime")
    assert "auto-detected sqlite_rest" in detect_stage.detail

    # 2. Postgres DDL + MCP -> postgres_mcp (and MCP tools parsed even on non-sqlite_mcp!)
    pg_mcp = inspect_container_image(
        VALID_IMAGE_REF,
        "auto",
        runner=LocalFixtureProbeRunner(
            ddl_sql="CREATE TABLE items (id SERIAL PRIMARY KEY, name TEXT);",
            mcp_tools=[
                {
                    "name": "list_items",
                    "description": "List items",
                    "inputSchema": {"type": "object", "properties": {}},
                }
            ],
        ),
    )
    assert pg_mcp.runtime is ContainerRuntime.POSTGRES_MCP
    assert [t.name for t in pg_mcp.tool_definitions] == ["list_items"]

    # 3. MySQL DDL + OpenAPI -> mysql_rest
    my_rest = inspect_container_image(
        VALID_IMAGE_REF,
        "auto",
        runner=LocalFixtureProbeRunner(
            ddl_sql="CREATE TABLE `items` (`id` INT AUTO_INCREMENT PRIMARY KEY) ENGINE=InnoDB;",
            openapi_spec=SAMPLE_OPENAPI,
        ),
    )
    assert my_rest.runtime is ContainerRuntime.MYSQL_REST

    # 4. Both OpenAPI and MCP present -> prefers REST surface and merges both tool sets
    hybrid = inspect_container_image(
        VALID_IMAGE_REF,
        "auto",
        runner=LocalFixtureProbeRunner(
            sqlite_path=db_path,
            openapi_spec=SAMPLE_OPENAPI,
            mcp_tools=[
                {
                    "name": "mcp_extra_tool",
                    "description": "Extra MCP tool",
                    "inputSchema": {"type": "object", "properties": {}},
                }
            ],
        ),
    )
    assert hybrid.runtime is ContainerRuntime.SQLITE_REST
    assert "mcp_extra_tool" in {t.name for t in hybrid.tool_definitions}

    # 5. Empty image with auto fails loudly at detect_runtime
    with pytest.raises(ContainerImageError) as empty_exc:
        inspect_container_image(
            VALID_IMAGE_REF,
            "auto",
            runner=LocalFixtureProbeRunner(),
        )
    assert empty_exc.value.code == "runtime_unsupported"
    assert empty_exc.value.failed_stage == "detect_runtime"


# --- 3. Host-derived limits, Docker isolation & guaranteed container cleanup (Points #4, #5, Minor #2) ---


def test_derive_container_limits_uses_host_and_honors_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ALK_CONTAINER_INSPECT_MEMORY_MB", raising=False)
    monkeypatch.delenv("ALK_CONTAINER_INSPECT_CPUS", raising=False)
    monkeypatch.delenv("ALK_CONTAINER_INSPECT_PIDS_LIMIT", raising=False)
    monkeypatch.delenv("ALK_CONTAINER_INSPECT_TIMEOUT_SECONDS", raising=False)

    monkeypatch.setattr(os, "cpu_count", lambda: 8)
    monkeypatch.setattr(
        "fi.alk.harness.container_image.probe._host_total_memory_mb", lambda: 8192
    )
    derived = derive_container_limits()
    assert isinstance(derived, ContainerResourceLimits)
    assert derived.cpus == 2.0
    assert derived.memory_mb == 1024
    assert derived.pids_limit == 256
    assert derived.timeout_seconds == 60.0

    # Env overrides win over host-derived defaults.
    monkeypatch.setenv("ALK_CONTAINER_INSPECT_MEMORY_MB", "768")
    monkeypatch.setenv("ALK_CONTAINER_INSPECT_TIMEOUT_SECONDS", "45")
    env_derived = derive_container_limits()
    assert env_derived.memory_mb == 768
    assert env_derived.timeout_seconds == 45.0

    # Explicit kwargs win over env overrides.
    explicit = derive_container_limits(
        memory_mb=384, cpus=1.5, pids_limit=96, timeout_seconds=12.5
    )
    assert explicit.memory_mb == 384
    assert explicit.cpus == 1.5
    assert explicit.pids_limit == 96
    assert explicit.timeout_seconds == 12.5


def _build_tar_bytes(entries: Sequence[tuple[str, bytes | str, str]]) -> bytes:
    """Build an in-memory tar stream with regular files ('file'), symlinks ('sym'), or hardlinks ('lnk')."""
    import io
    import tarfile

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, payload, kind in entries:
            info = tarfile.TarInfo(name=name)
            if kind == "file":
                data = payload.encode("utf-8") if isinstance(payload, str) else payload
                info.type = tarfile.REGTYPE
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
            elif kind == "sym":
                info.type = tarfile.SYMTYPE
                info.linkname = str(payload)
                tf.addfile(info)
            elif kind == "lnk":
                info.type = tarfile.LNKTYPE
                info.linkname = str(payload)
                tf.addfile(info)
            else:
                raise ValueError(f"unknown tar entry kind: {kind}")
    return buf.getvalue()


def test_extract_allowlisted_skips_unsafe_members_and_enforces_caps(
    tmp_path: Path,
) -> None:
    import io

    tar_bytes = _build_tar_bytes(
        [
            ("./schema.sql", "CREATE TABLE items (id INT PRIMARY KEY);", "file"),
            ("./openapi.yaml", "openapi: '3.0.0'\npaths: {}\n", "file"),
            ("/etc/passwd.sql", "CREATE TABLE pwn (id INT);", "file"),
            ("../escape.sql", "CREATE TABLE esc (id INT);", "file"),
            ("./link.sql", "/etc/passwd", "sym"),
            ("./hard.sql", "schema.sql", "lnk"),
            ("./node_modules/pkg/init.sql", "CREATE TABLE bad (id INT);", "file"),
            ("./migrations/1_init.down.sql", "DROP TABLE items;", "file"),
            ("./migrations/U1__undo.sql", "DROP TABLE items;", "file"),
            ("./notes.txt", "ignored text", "file"),
        ]
    )
    dest = tmp_path / "export"
    extracted = _extract_allowlisted(
        io.BytesIO(tar_bytes), dest, image_root="/usr/src/app"
    )
    rel_extracted = sorted(p.relative_to(dest).as_posix() for p in extracted)
    assert rel_extracted == [
        "usr/src/app/openapi.yaml",
        "usr/src/app/schema.sql",
    ]

    # Denylisted DB data directories are never extracted.
    pg_tar = _build_tar_bytes([("./data/base.sql", "CREATE TABLE x (id INT);", "file")])
    pg_extracted = _extract_allowlisted(
        io.BytesIO(pg_tar), dest, image_root="/var/lib/postgresql"
    )
    assert pg_extracted == []

    # Per-file size cap raises image_export_too_large.
    big_tar = _build_tar_bytes([("./schema.sql", b"A" * 256, "file")])
    with pytest.raises(ContainerImageError) as big_exc:
        _extract_allowlisted(
            io.BytesIO(big_tar),
            tmp_path / "cap_file",
            image_root="/app",
            max_text_file_bytes=64,
        )
    assert big_exc.value.code == "image_export_too_large"
    assert big_exc.value.failed_stage == "inspect_schema"

    # File count cap raises image_export_too_large.
    many_tar = _build_tar_bytes(
        [
            ("./a.sql", "CREATE TABLE a (id INT);", "file"),
            ("./b.sql", "CREATE TABLE b (id INT);", "file"),
            ("./c.sql", "CREATE TABLE c (id INT);", "file"),
        ]
    )
    with pytest.raises(ContainerImageError) as count_exc:
        _extract_allowlisted(
            io.BytesIO(many_tar),
            tmp_path / "cap_count",
            image_root="/app",
            max_files=2,
        )
    assert count_exc.value.code == "image_export_too_large"

    # Total-bytes cap across multiple files raises image_export_too_large.
    two_files_tar = _build_tar_bytes(
        [
            ("./a.sql", b"A" * 40, "file"),
            ("./b.sql", b"B" * 40, "file"),
        ]
    )
    with pytest.raises(ContainerImageError) as tot_exc:
        _extract_allowlisted(
            io.BytesIO(two_files_tar),
            tmp_path / "cap_total",
            image_root="/app",
            max_text_file_bytes=64,
            max_total_bytes=60,
        )
    assert tot_exc.value.code == "image_export_too_large"

    # Scanned-entries cap triggers even on skipped non-allowlisted files.
    junk_tar = _build_tar_bytes(
        [(f"./junk_{i}.bin", b"x", "file") for i in range(5)]
    )
    with pytest.raises(ContainerImageError) as scan_exc:
        _extract_allowlisted(
            io.BytesIO(junk_tar),
            tmp_path / "cap_scan",
            image_root="/app",
            max_scanned_entries=3,
        )
    assert scan_exc.value.code == "image_export_too_large"

    # Symlinked directory root (e.g. /data -> /var/lib/postgresql/data) is skipped.
    sym_root_tar = _build_tar_bytes([("data", "/var/lib/postgresql/data", "sym")])
    assert (
        _extract_allowlisted(
            io.BytesIO(sym_root_tar), tmp_path / "sym_root", image_root="/"
        )
        == []
    )

    # Host export path rewriting strips temp prefix back to container paths.
    rewritten = _rewrite_export_paths(
        f"explicit db_path not found: {dest}/data/missing.sqlite", dest
    )
    assert rewritten == "explicit db_path not found: /data/missing.sqlite"
    assert str(dest) not in rewritten


def test_goose_and_dbmate_inline_down_migrations_stripped_and_yaml_alias_bomb_refused(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.container_image.ddl_introspect import introspect_ddl_files
    from fi.alk.harness.container_image.sqlite_introspect import probe_filesystem

    m1 = tmp_path / "001_goose.sql"
    m1.write_text(
        "-- +goose Up\n"
        "CREATE TABLE users (id SERIAL PRIMARY KEY, email TEXT NOT NULL);\n"
        "-- +goose Down\n"
        "ALTER TABLE users DROP COLUMN email;\n"
        "DROP TABLE users;\n",
        encoding="utf-8",
    )
    m2 = tmp_path / "002_dbmate.sql"
    m2.write_text(
        "-- migrate:up\n"
        "CREATE TABLE orders (id SERIAL PRIMARY KEY, user_id INT REFERENCES users(id));\n"
        "-- migrate:down\n"
        "DROP TABLE orders;\n",
        encoding="utf-8",
    )
    extracted = introspect_ddl_files([m1, m2])
    by_name = {t["name"]: t for t in extracted["tables"]}
    assert sorted(by_name) == ["orders", "users"]
    assert [c["name"] for c in by_name["users"]["columns"]] == ["id", "email"]

    # Exponential YAML alias bomb is rejected immediately instead of hanging.
    bomb_dir = tmp_path / "bomb"
    bomb_dir.mkdir()
    (bomb_dir / "openapi.yaml").write_text(
        "a: &a ['lol','lol','lol','lol','lol','lol','lol','lol','lol']\n"
        "b: &b [*a,*a,*a,*a,*a,*a,*a,*a,*a]\n"
        "c: &c [*b,*b,*b,*b,*b,*b,*b,*b,*b]\n"
        "d: &d [*c,*c,*c,*c,*c,*c,*c,*c,*c]\n",
        encoding="utf-8",
    )
    t0 = time.monotonic()
    res = probe_filesystem({"runtime": "postgres_rest", "search_roots": [str(bomb_dir)]})
    assert time.monotonic() - t0 < 2.0
    assert res["openapi_spec"] is None
    assert any(item["code"] == "openapi_parse_failed" for item in res["error_items"])


def test_streaming_subprocess_caps_stdout_and_runs_cleanup_on_timeout_and_overflow() -> (
    None
):
    cleanup_calls: list[str] = []
    with pytest.raises(ContainerImageError) as exc_info:
        _run_capped_subprocess(
            [sys.executable, "-c", "import sys; sys.stdout.write('x' * 50000)"],
            timeout_seconds=10.0,
            max_stdout_bytes=1024,
            on_cleanup=lambda: cleanup_calls.append("overflow"),
        )
    assert exc_info.value.code == "image_probe_failed"
    assert "exceeded cap" in exc_info.value.detail
    assert cleanup_calls == ["overflow"]

    with pytest.raises(ContainerImageError) as timeout_exc:
        _run_capped_subprocess(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            timeout_seconds=0.3,
            max_stdout_bytes=1024,
            on_cleanup=lambda: cleanup_calls.append("timeout"),
        )
    assert timeout_exc.value.code == "inspection_timeout"
    assert timeout_exc.value.retryable is True
    assert cleanup_calls == ["overflow", "timeout"]


def test_docker_probe_removes_named_container_on_timeout_and_overflow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """docker create container is always removed via _force_remove_container; image is never started."""
    removed_containers: list[str] = []
    created_names: list[str] = []

    def _fake_rm(name: str) -> None:
        removed_containers.append(name)

    monkeypatch.setattr(
        "fi.alk.harness.container_image.probe._force_remove_container", _fake_rm
    )

    def _popen_timeout(cmd: list[str], **_kwargs: Any) -> _FakePopen:
        assert cmd[:2] not in (["docker", "run"], ["docker", "start"])
        if cmd[:2] == ["docker", "pull"]:
            return _FakePopen(returncode=0)
        if cmd[:3] == ["docker", "image", "inspect"]:
            if "--format" in cmd:
                return _FakePopen(returncode=0, stdout=b'{"WorkingDir":"/app"}')
            return _FakePopen(
                returncode=0,
                stdout=json.dumps([{"RepoDigests": [VALID_IMAGE_REF]}]).encode(),
            )
        if cmd[:2] == ["docker", "create"]:
            created_names.append(cmd[cmd.index("--name") + 1])
            return _FakePopen(timeout=True)
        raise AssertionError(f"unexpected cmd: {cmd}")

    monkeypatch.setattr(subprocess, "Popen", _popen_timeout)
    runner = DockerImageProbeRunner(timeout_seconds=1.0)
    with pytest.raises(ContainerImageError) as exc_info:
        runner.probe(VALID_IMAGE_REF, ContainerRuntime.SQLITE_MCP)
    assert exc_info.value.code == "inspection_timeout"
    assert len(created_names) == 1
    assert created_names[0].startswith("alk-inspect-")
    assert removed_containers == created_names

    # Now test host parser child stdout overflow with container still removed.
    def _popen_overflow(cmd: list[str], **_kwargs: Any) -> _FakePopen:
        assert cmd[:2] not in (["docker", "run"], ["docker", "start"])
        if cmd[:2] == ["docker", "pull"]:
            return _FakePopen(returncode=0)
        if cmd[:3] == ["docker", "image", "inspect"]:
            if "--format" in cmd:
                return _FakePopen(returncode=0, stdout=b'{"WorkingDir":"/app"}')
            return _FakePopen(
                returncode=0,
                stdout=json.dumps([{"RepoDigests": [VALID_IMAGE_REF]}]).encode(),
            )
        if cmd[:2] == ["docker", "create"]:
            created_names.append(cmd[cmd.index("--name") + 1])
            return _FakePopen(returncode=0, stdout=b"ctr-id\n")
        if cmd[:2] == ["docker", "cp"]:
            return _FakePopen(
                returncode=1, stderr=b"Error: Could not find the file in container"
            )
        if cmd[0] == sys.executable:
            return _FakePopen(returncode=0, stdout=b"x" * 4096)
        raise AssertionError(f"unexpected cmd: {cmd}")

    monkeypatch.setattr(subprocess, "Popen", _popen_overflow)
    small_runner = DockerImageProbeRunner(max_output_bytes=256)
    with pytest.raises(ContainerImageError) as ov_exc:
        small_runner.probe(VALID_IMAGE_REF, ContainerRuntime.SQLITE_MCP)
    assert ov_exc.value.code == "image_probe_failed"
    assert len(created_names) == 2
    assert removed_containers == created_names


def test_docker_export_probe_succeeds_without_python_and_rewrites_wrong_db_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Export probe handles non-Python images, WORKDIR, YAML OpenAPI, label runtime, and path scrubbing."""
    monkeypatch.setattr(
        "fi.alk.harness.container_image.probe._force_remove_container", lambda _n: None
    )
    real_popen = subprocess.Popen

    yaml_openapi = (
        "openapi: '3.0.3'\n"
        "info:\n"
        "  title: Node Orders API\n"
        "  version: '1.0'\n"
        "paths:\n"
        "  /orders:\n"
        "    get:\n"
        "      operationId: list_orders\n"
        "      summary: List orders\n"
        "      responses:\n"
        "        '200':\n"
        "          description: OK\n"
    )
    usr_src_tar = _build_tar_bytes(
        [
            (
                "app/prisma/migrations/20240101_init/migration.sql",
                "CREATE TABLE orders (id SERIAL PRIMARY KEY, status TEXT NOT NULL);",
                "file",
            ),
            (
                "app/migrations/1_init.up.sql",
                "CREATE TABLE order_notes (id SERIAL PRIMARY KEY, order_id INT REFERENCES orders(id));",
                "file",
            ),
            (
                "app/migrations/1_init.down.sql",
                "DROP TABLE orders;",
                "file",
            ),
            (
                "app/node_modules/some-pkg/bad.sql",
                "CREATE TABLE polluted_vendor_table (id INT PRIMARY KEY);",
                "file",
            ),
            ("app/openapi.yaml", yaml_openapi, "file"),
        ]
    )
    observed_child_kwargs: dict[str, Any] = {}
    observed_create_cmds: list[list[str]] = []

    def _popen_node_image(cmd: list[str], **kwargs: Any) -> Any:
        assert cmd[:2] not in (["docker", "run"], ["docker", "start"])
        if cmd[:2] == ["docker", "pull"]:
            if "--platform" not in cmd:
                return _FakePopen(
                    returncode=1,
                    stderr=b"no matching manifest for linux/amd64 in the manifest list entries: not found",
                )
            return _FakePopen(returncode=0)
        if cmd[:3] == ["docker", "image", "inspect"]:
            if "--format" in cmd:
                cfg = {
                    "WorkingDir": "/usr/src/app",
                    "Labels": {"ai.futureagi.alk.runtime": "postgres_rest"},
                }
                return _FakePopen(returncode=0, stdout=json.dumps(cfg).encode())
            return _FakePopen(
                returncode=0,
                stdout=json.dumps([{"RepoDigests": [VALID_IMAGE_REF]}]).encode(),
            )
        if cmd[:2] == ["docker", "create"]:
            observed_create_cmds.append(list(cmd))
            assert "--network=none" in cmd
            assert "--entrypoint" in cmd
            assert "/alk-never-runs" in cmd
            assert "--platform" in cmd and "linux/arm64" in cmd
            return _FakePopen(returncode=0, stdout=b"ctr-node\n")
        if cmd[:2] == ["docker", "cp"]:
            if cmd[2].endswith(":/usr/src/app"):
                return _FakePopen(returncode=0, stdout=usr_src_tar)
            return _FakePopen(
                returncode=1, stderr=b"Error: Could not find the file in container"
            )
        if cmd[0] == sys.executable:
            assert "-I" in cmd
            observed_child_kwargs.update(kwargs)
            return real_popen(cmd, **kwargs)
        raise AssertionError(f"unexpected cmd: {cmd}")

    monkeypatch.setattr(subprocess, "Popen", _popen_node_image)
    out = DockerImageProbeRunner().probe(
        VALID_IMAGE_REF, ContainerRuntime.POSTGRES_REST
    )
    assert [t.name for t in out.tables] == ["order_notes", "orders"]
    assert out.declared_runtime == "postgres_rest"
    assert out.openapi_spec is not None
    assert "/orders" in out.openapi_spec["paths"]
    assert out.probe_source == "docker"
    assert observed_child_kwargs.get("env") == {}
    assert observed_child_kwargs.get("cwd") is not None
    if os.name == "posix":
        assert callable(observed_child_kwargs.get("preexec_fn"))

    # Bad image config JSON fails loud with image_export_failed.
    def _popen_bad_cfg(cmd: list[str], **_kwargs: Any) -> _FakePopen:
        if cmd[:2] == ["docker", "pull"]:
            return _FakePopen(returncode=0)
        if cmd[:3] == ["docker", "image", "inspect"]:
            if "--format" in cmd:
                return _FakePopen(returncode=0, stdout=b"{not-json")
            return _FakePopen(
                returncode=0,
                stdout=json.dumps([{"RepoDigests": [VALID_IMAGE_REF]}]).encode(),
            )
        raise AssertionError(f"unexpected cmd: {cmd}")

    monkeypatch.setattr(subprocess, "Popen", _popen_bad_cfg)
    with pytest.raises(ContainerImageError) as cfg_exc:
        DockerImageProbeRunner().probe(VALID_IMAGE_REF, ContainerRuntime.POSTGRES_REST)
    assert cfg_exc.value.code == "image_export_failed"

    # _force_remove_container passes -f -v to clean anonymous volumes.
    rm_cmds: list[list[str]] = []
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_kw: rm_cmds.append(list(cmd)) or subprocess.CompletedProcess(cmd, 0, "", ""),
    )
    _force_remove_container("alk-inspect-volcheck")
    assert rm_cmds == [["docker", "rm", "-f", "-v", "alk-inspect-volcheck"]]

    # 2. Wrong --db-path scrubs host temp prefix back to /data/missing.sqlite.
    monkeypatch.setattr(subprocess, "Popen", _popen_node_image)
    with pytest.raises(ContainerImageError) as db_exc:
        DockerImageProbeRunner(db_path="/data/missing.sqlite").probe(
            VALID_IMAGE_REF, ContainerRuntime.SQLITE_MCP
        )
    assert db_exc.value.code == "db_path_not_found"
    assert db_exc.value.failed_stage == "inspect_schema"
    assert "/data/missing.sqlite" in db_exc.value.detail
    assert "alk-export-" not in db_exc.value.detail


def test_real_docker_export_probe_scratch_root0600_arm64_and_never_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real Docker gate: scratch, root-0600, and arm64 fixtures succeed with StartedAt unset & zero leftovers."""
    try:
        info = subprocess.run(
            ["docker", "info"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
    except OSError:
        pytest.skip("docker CLI unavailable")
    if info.returncode != 0:
        pytest.skip("docker daemon not running")

    started_at_seen: list[tuple[str, str]] = []
    orig_rm = container_image_pkg.probe._force_remove_container

    def _recording_rm(name: str) -> None:
        insp = subprocess.run(
            ["docker", "inspect", "--format", "{{.State.StartedAt}}", name],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if insp.returncode == 0:
            started_at_seen.append((name, insp.stdout.strip()))
        orig_rm(name)

    monkeypatch.setattr(
        "fi.alk.harness.container_image.probe._force_remove_container", _recording_rm
    )

    built_tags: list[str] = []
    try:
        # 1. FROM scratch with root-owned 0600 SQLite DB + YAML OpenAPI + VOLUME (verifies rm -v)
        #    and arm64 platform build!
        ctx = tmp_path / "scratch_ctx"
        ctx.mkdir()
        _create_sample_sqlite_db(ctx / "app.sqlite")
        (ctx / "schema.sql").write_text(
            "CREATE TABLE items (id SERIAL PRIMARY KEY, title TEXT NOT NULL);\n",
            encoding="utf-8",
        )
        (ctx / "openapi.yaml").write_text(
            "openapi: '3.0.3'\ninfo:\n  title: T\n  version: '1'\n"
            "paths:\n  /items:\n    get:\n      operationId: list_items\n"
            "      responses:\n        '200':\n          description: OK\n",
            encoding="utf-8",
        )
        (ctx / "Dockerfile").write_text(
            "FROM --platform=linux/arm64 scratch\n"
            "WORKDIR /usr/src/app\n"
            "COPY --chown=0:0 --chmod=0600 schema.sql openapi.yaml /usr/src/app/\n"
            "VOLUME /tmp/anon\n",
            encoding="utf-8",
        )
        tag = f"alk-real-export-test:{int(time.time() * 1000)}"
        build_res = subprocess.run(
            ["docker", "build", "--platform", "linux/arm64", "-t", tag, "."],
            cwd=str(ctx),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if build_res.returncode != 0:
            pytest.skip(f"docker build failed in test env: {build_res.stderr[:200]}")
        built_tags.append(tag)

        # Use the real local image ID via docker inspect; bypass only RepoDigests check (no registry).
        img_id = subprocess.check_output(
            ["docker", "image", "inspect", "--format", "{{.Id}}", tag],
            text=True,
            timeout=5,
        ).strip()
        pinned_ref = f"local.test/scratch-arm64@{img_id}"
        monkeypatch.setattr(
            "fi.alk.harness.container_image.probe.verify_docker_image_digest",
            lambda _ref, **_kw: pinned_ref,
        )
        # Map pinned_ref -> local tag in docker inspect/create calls via docker tag?
        # Even simpler: verify_docker_image_digest returns pinned_ref, and docker commands use tag via img_id!
        # Since docker create/inspect accept bare sha256:<id> OR repo@sha256:<id> only if RepoDigests exists,
        # patch _run_capped_subprocess & Popen only to swap pinned_ref -> tag while running 100% REAL docker!
        real_popen = subprocess.Popen

        def _swap_ref_popen(cmd: list[str], **kw: Any) -> Any:
            swapped = [tag if part == pinned_ref else part for part in cmd]
            return real_popen(swapped, **kw)

        monkeypatch.setattr(subprocess, "Popen", _swap_ref_popen)

        out = DockerImageProbeRunner(pull=False).probe(
            pinned_ref, ContainerRuntime.POSTGRES_REST
        )
        assert [t.name for t in out.tables] == ["items"]
        assert out.openapi_spec is not None and "/items" in out.openapi_spec["paths"]
        assert started_at_seen, "expected container StartedAt to be inspected"
        for ctr_name, started_at in started_at_seen:
            assert started_at == "0001-01-01T00:00:00Z", f"{ctr_name} started: {started_at}"
            ps = subprocess.run(
                ["docker", "ps", "-aq", "--filter", f"name=^{ctr_name}$"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            assert ps.stdout.strip() == ""
    finally:
        for t in built_tags:
            subprocess.run(
                ["docker", "rmi", "-f", t],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )


def test_real_docker_timeout_leaves_no_surviving_container() -> None:
    """Point #4 live Docker check: a timed-out container is force-removed and absent from docker ps."""
    try:
        info = subprocess.run(
            ["docker", "info"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
    except OSError:
        pytest.skip("docker CLI unavailable")
    if info.returncode != 0:
        pytest.skip("docker daemon not running")

    # Pick any small cached image that has /bin/sh + sleep (no network pull needed).
    probe_imgs = subprocess.run(
        ["docker", "images", "--format", "{{.Repository}}:{{.Tag}}"],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    candidates = [
        line.strip()
        for line in probe_imgs.stdout.splitlines()
        if line.strip() and not line.strip().endswith(":<none>")
    ]
    image = next(
        (c for c in candidates if "alpine" in c or "busybox" in c or "python" in c),
        None,
    )
    if image is None:
        pytest.skip("no local alpine/busybox/python image cached for live timeout test")

    container_name = f"alk-inspect-livetimeout-{int(time.time() * 1000)}"
    cmd = [
        "docker",
        "run",
        "--rm",
        "--name",
        container_name,
        "--network=none",
        "--read-only",
        "--entrypoint",
        "/bin/sh",
        image,
        "-c",
        "sleep 45",
    ]
    with pytest.raises(ContainerImageError) as exc_info:
        _run_capped_subprocess(
            cmd,
            timeout_seconds=1.5,
            max_stdout_bytes=65536,
            on_cleanup=lambda: container_image_pkg.probe._force_remove_container(
                container_name
            ),
        )
    assert exc_info.value.code == "inspection_timeout"

    ps = subprocess.run(
        ["docker", "ps", "-aq", "--filter", f"name=^{container_name}$"],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert ps.stdout.strip() == "", f"container survived timeout: {ps.stdout}"


# --- 4. In-container introspect script, WAL/FTS5, DDL, OpenAPI/MCP & PII -------------------------


def test_real_introspect_script_runs_isolated_with_wal_fts5_and_structured_errors(
    tmp_path: Path,
) -> None:
    db_path = _create_sample_sqlite_db(tmp_path / "wal_world.sqlite", wal=True)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("CREATE VIRTUAL TABLE docs_fts USING fts5(title, body)")
        conn.execute(
            "INSERT INTO docs_fts (title, body) VALUES ('Private', 'SECRET_FTS_BODY')"
        )
        conn.commit()
    finally:
        conn.close()

    openapi_path = tmp_path / "openapi.json"
    openapi_path.write_text(json.dumps(SAMPLE_OPENAPI), encoding="utf-8")

    # Wrong explicit db_path returns structured db_path_not_found error_items.
    bad_proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            build_introspect_script(),
            json.dumps({"db_path": str(tmp_path / "does_not_exist.sqlite")}),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_proc.returncode == 1
    bad_out = json.loads(bad_proc.stdout)
    assert bad_out["error_items"][0]["code"] == "db_path_not_found"
    assert bad_out["error_items"][0]["stage"] == "inspect_schema"

    # Valid read-only introspection never leaks raw PII or FTS5 shadow tables.
    ok_proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            build_introspect_script(),
            json.dumps(
                {
                    "search_roots": [str(tmp_path)],
                    "db_path": str(db_path),
                    "openapi_path": str(openapi_path),
                }
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok_proc.returncode == 0
    payload = json.loads(ok_proc.stdout)
    table_names = [t["name"] for t in payload["tables"]]
    assert "docs_fts" not in table_names
    assert "_alk_internal_log" not in table_names
    for sentinel in (*SENTINEL_PII, "SECRET_FTS_BODY"):
        assert sentinel not in ok_proc.stdout


def test_hostile_sqlite_table_names_and_schema_sql_injection_rejected(
    tmp_path: Path,
) -> None:
    bad_db = tmp_path / "hostile.sqlite"
    conn = sqlite3.connect(bad_db)
    try:
        conn.execute('CREATE TABLE "bad; DROP TABLE x;--" (id INTEGER PRIMARY KEY)')
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(ContainerImageError) as exc_info:
        extract_sqlite_schema(bad_db)
    assert exc_info.value.code == "image_schema_invalid"

    # Trigger / pre-seeded INSERT / sqlite_sequence smuggling / temp trigger rejected.
    db_path = _create_sample_sqlite_db(tmp_path / "clean.sqlite")
    base = inspect_container_image(
        VALID_IMAGE_REF,
        "sqlite_rest",
        runner=LocalFixtureProbeRunner(
            sqlite_path=db_path, openapi_spec=SAMPLE_OPENAPI
        ),
    )

    for hostile_sql in (
        base.schema_sql
        + "\nCREATE TRIGGER evil AFTER INSERT ON products BEGIN SELECT 1; END;",
        base.schema_sql
        + "\nINSERT INTO products (id, name, price_cents) VALUES (1, 'smuggled', 1);",
        base.schema_sql
        + "\nCREATE TEMP TRIGGER temp_evil AFTER INSERT ON products BEGIN SELECT 1; END;",
        base.schema_sql + "\nATTACH DATABASE ':memory:' AS stolen;",
    ):
        tampered = base.model_copy(update={"schema_sql": hostile_sql})
        with pytest.raises(ContainerImageError) as err:
            validate_inspection_schema(tampered)
        assert err.value.code in (
            "image_schema_invalid",
            "container_world_unmaterializable",
        )


def test_parse_openapi_ref_cycles_budgets_and_mcp_merge() -> None:
    cyclic_spec = {
        "openapi": "3.1.0",
        "components": {
            "schemas": {
                "Node": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "example": "SECRET_EXAMPLE"},
                        "child": {
                            "$ref": "#/components/schemas/Node",
                            "description": "Nested child",
                        },
                    },
                }
            }
        },
        "paths": {
            "/nodes": {
                "post": {
                    "summary": "Create node",
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/Node"}
                            }
                        }
                    },
                }
            }
        },
    }
    tools, actions = parse_openapi_tools(cyclic_spec)
    assert len(tools) == 1 and len(actions) == 1
    assert "SECRET_EXAMPLE" not in json.dumps(tools[0].model_dump(mode="json"))
    assert actions[0].implementation_kind == "openapi"
    assert actions[0].effect == "mutating"

    # Ref hop cap check.
    chain_schemas = {
        f"S{i}": {"$ref": f"#/components/schemas/S{i + 1}"}
        for i in range(_MAX_REF_HOPS + 4)
    }
    chain_schemas[f"S{_MAX_REF_HOPS + 4}"] = {"type": "string"}
    resolved, _ = _resolve_ref(
        {"$ref": "#/components/schemas/S0", "description": "Outer"},
        {"components": {"schemas": chain_schemas}},
    )
    assert resolved["type"] == "object"
    assert resolved["description"] == "Outer"

    mcp_tools, mcp_actions = parse_mcp_tools(SAMPLE_MCP_TOOLS)
    assert len(mcp_tools) == 4
    merged_tools, merged_actions = merge_discovered_tools(
        (mcp_tools, mcp_actions), (mcp_tools[:1], mcp_actions[:1])
    )
    assert len(merged_tools) == 5
    assert len({t.name for t in merged_tools}) == 5
    assert len(merged_actions) == 5


def test_detect_personal_data_on_source_tables() -> None:
    table = SourceTable(
        name="customers",
        columns=(
            SourceColumn(
                name="id",
                logical_type=LogicalType.INTEGER,
                native_type="INTEGER",
                nullable=False,
                has_default=False,
            ),
            SourceColumn(
                name="email",
                logical_type=LogicalType.STRING,
                native_type="TEXT",
                nullable=False,
                has_default=False,
            ),
            SourceColumn(
                name="phone_number",
                logical_type=LogicalType.STRING,
                native_type="TEXT",
                nullable=True,
                has_default=False,
            ),
            SourceColumn(
                name="ssn",
                logical_type=LogicalType.STRING,
                native_type="TEXT",
                nullable=True,
                has_default=False,
            ),
            SourceColumn(
                name="sku_code",
                logical_type=LogicalType.STRING,
                native_type="TEXT",
                nullable=False,
                has_default=False,
            ),
        ),
        primary_key=("id",),
    )
    found = detect_personal_data([table])
    by_col = {item.column: item.kind for item in found}
    assert by_col == {"email": "email", "phone_number": "phone", "ssn": "ssn"}


# --- 5. Point #7: PII drop_column removes column & checks PK before FK ---------------------------


def test_personal_data_drop_column_removes_column_and_refuses_pk_fk(
    tmp_path: Path,
) -> None:
    db_path = _create_sample_sqlite_db(tmp_path / "pii_drop.sqlite")
    inspection = inspect_container_image(
        VALID_IMAGE_REF,
        "sqlite_rest",
        runner=LocalFixtureProbeRunner(
            sqlite_path=db_path, openapi_spec=SAMPLE_OPENAPI
        ),
    )

    updated_pii = [
        item.model_copy(update={"action": "drop_column"})
        if (item.table, item.column) in {("customers", "ssn"), ("customers", "email")}
        else item
        for item in inspection.personal_data
    ]
    drop_inspection = _make_docker_verified_inspection(
        inspection.model_copy(update={"personal_data": updated_pii})
    )

    eff_model, eff_sql = validate_inspection_schema(drop_inspection)
    cust_table = next(t for t in eff_model.tables if t.name == "customers")
    col_names = [c.name for c in cust_table.columns]
    assert "ssn" not in col_names
    assert "email" not in col_names
    assert "phone" in col_names
    assert '"ssn"' not in eff_sql

    # Build authored world + suite respecting dropped columns and verify proof + seal succeed.
    authored_dir, _ = _build_authored_orders_world(
        tmp_path / "authored_drop" / "world",
        drop_inspection,
        drop_customer_cols={"ssn", "email"},
    )
    suite_dir = _write_authored_orders_suite(tmp_path / "authored_drop")
    proof = prove_container_world(drop_inspection, authored_dir, suite_dir=suite_dir)
    assert proof.all_passed is True

    release_dir = tmp_path / "dropped_release"
    seal_container_world(
        drop_inspection,
        authored_dir,
        release_dir,
        name="dropped_pii_world",
        suite_dir=suite_dir,
    )
    restored = restore_world_snapshot(release_dir / "world")
    try:
        restored_cols = [
            row["name"]
            for row in restored.store.query('PRAGMA table_info("customers")')
        ]
        assert "ssn" not in restored_cols
        assert "email" not in restored_cols
    finally:
        restored.close()

    # Refusing to drop a primary key column (customers.id is also referenced by orders.customer_id):
    # PK check fires BEFORE FK check.
    pk_drop = inspection.model_copy(
        update={
            "personal_data": [
                *inspection.personal_data,
                PersonalDataColumn(
                    table="customers",
                    column="id",
                    kind="identifier",
                    action="drop_column",
                ),
            ]
        }
    )
    with pytest.raises(ContainerImageError) as pk_exc:
        effective_source_model_and_schema(pk_drop)
    assert pk_exc.value.code == "image_schema_invalid"
    assert "primary key" in pk_exc.value.detail

    # Refusing to drop a non-PK foreign key column (orders.customer_id).
    fk_drop = inspection.model_copy(
        update={
            "personal_data": [
                *inspection.personal_data,
                PersonalDataColumn(
                    table="orders",
                    column="customer_id",
                    kind="identifier",
                    action="drop_column",
                ),
            ]
        }
    )
    with pytest.raises(ContainerImageError) as fk_exc:
        effective_source_model_and_schema(fk_drop)
    assert fk_exc.value.code == "image_schema_invalid"
    assert "foreign key" in fk_exc.value.detail


# --- 6. Points #1 & #3: Tickets schema with archive/approve/close_ticket -------------------------


def test_tickets_schema_authored_handlers_and_row_keyed_update_proof(
    tmp_path: Path,
) -> None:
    """Points #1 & #3: tickets(id, status, title) with row 2 already 'completed' passes row-keyed proof."""
    db_path = tmp_path / "tickets.sqlite"
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE tickets (
                id INTEGER PRIMARY KEY,
                status TEXT NOT NULL,
                title TEXT NOT NULL
            );
            CREATE TABLE audit_log (
                id INTEGER PRIMARY KEY,
                action TEXT NOT NULL,
                ticket_id INTEGER
            );
            INSERT INTO tickets (id, status, title) VALUES (1, 'open', 'Billing error');
            INSERT INTO tickets (id, status, title) VALUES (2, 'completed', 'Done ticket');
            """
        )
        conn.commit()
    finally:
        conn.close()

    mcp_tools = [
        {
            "name": "get_ticket",
            "description": "Look up a single ticket by ticket_id.",
            "inputSchema": {
                "type": "object",
                "properties": {"ticket_id": {"type": "integer"}},
                "required": ["ticket_id"],
            },
            "annotations": {"readOnlyHint": True},
        },
        {
            "name": "list_tickets",
            "description": "List all tickets.",
            "inputSchema": {"type": "object", "properties": {}},
            "annotations": {"readOnlyHint": True},
        },
        {
            "name": "close_ticket",
            "description": "Mark an open ticket as completed.",
            "inputSchema": {
                "type": "object",
                "properties": {"ticket_id": {"type": "integer"}},
                "required": ["ticket_id"],
            },
            "annotations": {"readOnlyHint": False},
        },
        {
            "name": "archive_ticket",
            "description": "Archive an existing ticket without creating a new row.",
            "inputSchema": {
                "type": "object",
                "properties": {"ticket_id": {"type": "integer"}},
                "required": ["ticket_id"],
            },
            "annotations": {"readOnlyHint": False},
        },
    ]

    inspection = _make_docker_verified_inspection(
        inspect_container_image(
            VALID_IMAGE_REF,
            "sqlite_mcp",
            runner=LocalFixtureProbeRunner(sqlite_path=db_path, mcp_tools=mcp_tools),
        )
    )

    # Prepare the harness design workspace from canonical SourceModel.
    # Must start in stage="interview" with proposal=None so the person approves before building.
    workspace = prepare_container_image_workspace(
        inspection, tmp_path / "tickets_ws", name="tickets_world"
    )
    assert (workspace / SOURCE_MODEL_FILE).is_file()
    assert (workspace / IMAGE_INSPECTION_FILE).is_file()
    assert (workspace / TOOLS).is_file()
    assert (workspace / POLICY).is_file()
    assert (workspace / DESIGN).is_file()
    design = load_design(workspace)
    assert design.stage == "interview"
    assert design.proposal is None
    assert design.name == "tickets_world"

    # Author truthful handlers: close_ticket updates ticket 1 -> 'completed' even though
    # seeded row 2 ALREADY holds status='completed'; archive_ticket updates ticket 1 -> 'archived'.
    world_dir = workspace / "world"
    world = GeneratedWorld(":memory:", kind="sqlite")
    world.name = "tickets_world"
    try:
        world.store.apply(
            inspection.schema_sql
            + f'\nCREATE TABLE IF NOT EXISTS "{POLICY_TABLE}" (name TEXT PRIMARY KEY, value TEXT NOT NULL);'
        )
        world.store.execute(
            "INSERT INTO tickets (id, status, title) VALUES (1, 'open', 'Billing error')"
        )
        world.store.execute(
            "INSERT INTO tickets (id, status, title) VALUES (2, 'completed', 'Done ticket')"
        )
        world.store.execute(
            "INSERT INTO tickets (id, status, title) VALUES (3, 'open', 'Unrelated open ticket')"
        )
        world.tools = [
            t.model_dump(mode="json", exclude_none=True)
            for t in inspection.tool_definitions
        ]
        world.handlers = {
            "get_ticket": (
                "def handle(args, db):\n"
                "    tid = args.get('ticket_id')\n"
                "    row = db.one('SELECT * FROM tickets WHERE id = ?', (tid,))\n"
                "    if not row:\n"
                "        raise ToolError(f'Ticket {tid!r} not found', category='not_found')\n"
                "    return dict(row)\n"
            ),
            "list_tickets": (
                "def handle(args, db):\n"
                "    return {'items': [dict(r) for r in db.query('SELECT * FROM tickets ORDER BY id')]}\n"
            ),
            "close_ticket": (
                "def handle(args, db):\n"
                "    tid = args.get('ticket_id')\n"
                "    row = db.one('SELECT * FROM tickets WHERE id = ?', (tid,))\n"
                "    if not row:\n"
                "        raise ToolError(f'Ticket {tid!r} not found', category='not_found')\n"
                "    db.execute(\"UPDATE tickets SET status = 'completed' WHERE id = ?\", (tid,))\n"
                "    return dict(db.one('SELECT * FROM tickets WHERE id = ?', (tid,)))\n"
            ),
            "archive_ticket": (
                "def handle(args, db):\n"
                "    tid = args.get('ticket_id')\n"
                "    row = db.one('SELECT * FROM tickets WHERE id = ?', (tid,))\n"
                "    if not row:\n"
                "        raise ToolError(f'Ticket {tid!r} not found', category='not_found')\n"
                "    db.execute(\"UPDATE tickets SET status = 'archived' WHERE id = ?\", (tid,))\n"
                "    return dict(db.one('SELECT * FROM tickets WHERE id = ?', (tid,)))\n"
            ),
        }
        save_world_snapshot(
            world,
            world_dir,
            notes="Harness-authored tickets world",
            implementation=WORLD_IMPLEMENTATION,
        )
    finally:
        world.close()

    # Author coded scenarios checking exact ticket 1 update (leaving ticket 3 open) + refusal.
    catalogue = Catalogue(
        sub_goals=[
            SubGoal(
                name="ticket_1_closed_only",
                what="Ticket 1 is marked completed while unrelated ticket 3 stays open.",
                check=(
                    "def check(world, calls, reference=None):\n"
                    "    rows = {r['id']: r for r in (world.state().get('tickets') or [])}\n"
                    "    if rows.get(1, {}).get('status') != 'completed':\n"
                    "        return 'not done: ticket 1 was not marked completed'\n"
                    "    if rows.get(3, {}).get('status') != 'open':\n"
                    "        return 'done wrong: unrelated ticket 3 was modified'\n"
                    "    return None\n"
                ),
                verifier="code",
            ),
            SubGoal(
                name="absent_ticket_refused",
                what="Absent ticket 99999 is refused cleanly without changing any ticket.",
                check=(
                    "def check(world, calls, reference=None):\n"
                    "    refused = [c for c in calls if c.name == 'get_ticket' and c.arguments.get('ticket_id') == 99999 and not c.ok and c.refused]\n"
                    "    if not refused:\n"
                    "        return 'not done: lookup of absent ticket 99999 was not refused'\n"
                    "    rows = {r['id']: r for r in (world.state().get('tickets') or [])}\n"
                    "    if rows.get(1, {}).get('status') != 'open':\n"
                    "        return 'done wrong: ticket 1 changed on refusal scenario'\n"
                    "    return None\n"
                ),
                verifier="code",
            ),
        ]
    )
    (workspace / CATALOGUE).write_text(
        json.dumps(catalogue.model_dump(mode="json"), indent=2) + "\n",
        encoding="utf-8",
    )
    (workspace / "simulator_prompt.md").write_text(
        "You are contacting support.\n{{ persona }}\n{{ instruction }}\n",
        encoding="utf-8",
    )
    for sc in (
        Scenario(
            name="close_billing_ticket_1",
            scenario_key="close-billing-ticket-1",
            use_case="Close an open billing ticket",
            branch="Caller asks to close open ticket 1 without touching other tickets",
            tests="closes ticket 1 and leaves ticket 3 open",
            instruction="Ask support to close your open billing ticket #1.",
            solution=[
                Step(tool="get_ticket", arguments={"ticket_id": 1}),
                Step(tool="close_ticket", arguments={"ticket_id": 1}),
            ],
            sub_goals=["ticket_1_closed_only"],
        ),
        Scenario(
            name="refuse_missing_ticket_99999",
            scenario_key="refuse-missing-ticket-99999",
            use_case="Refuse missing ticket lookup",
            branch="Caller asks about ticket 99999 which does not exist",
            tests="refuses absent ticket 99999 cleanly",
            instruction="Ask support to check ticket #99999.",
            solution=[Step(tool="get_ticket", arguments={"ticket_id": 99999})],
            sub_goals=["absent_ticket_refused"],
        ),
    ):
        write_folder(sc, catalogue, workspace)

    proof = prove_container_world(inspection, workspace)
    assert proof.all_passed is True
    by_name = {c.name: c for c in proof.checks}
    assert by_name["reference_solution_passes"].passed is True
    assert by_name["wrong_answer_fails"].passed is True

    release_dir = tmp_path / "tickets_release"
    sealed = seal_container_world(
        inspection, workspace, release_dir, name="tickets_world"
    )
    assert sealed["proof"]["all_passed"] is True
    release = load_environment_release(release_dir)
    assert release.schema_version == ENVIRONMENT_RELEASE_SCHEMA

    # Karthik Probe B: buggy close_ticket that updates EVERY row to 'completed' MUST fail proof & refuse seal.
    (world_dir / "handlers" / "close_ticket.py").write_text(
        "def handle(args, db):\n"
        "    db.execute(\"UPDATE tickets SET status = 'completed'\")\n"
        "    return {'updated_all': True}\n",
        encoding="utf-8",
    )
    bad_proof = prove_container_world(inspection, workspace)
    assert bad_proof.all_passed is False
    bad_by_name = {c.name: c for c in bad_proof.checks}
    assert bad_by_name["reference_solution_passes"].passed is False
    assert "ticket 3" in bad_by_name["reference_solution_passes"].detail

    with pytest.raises(ContainerImageError) as bad_seal_exc:
        seal_container_world(
            inspection, workspace, tmp_path / "bad_tickets_release", name="bad_tickets"
        )
    assert bad_seal_exc.value.code == "container_world_unproved"


def test_readonly_noop_handler_and_missing_refusal_scenario_are_rejected(
    tmp_path: Path,
) -> None:
    """Round-2 Point #1 Probe A + refusal: no-op read-only handler and missing refusal scenario fail proof."""
    db_path = tmp_path / "ro_tickets.sqlite"
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE tickets (id INTEGER PRIMARY KEY, status TEXT NOT NULL, title TEXT NOT NULL);
            INSERT INTO tickets (id, status, title) VALUES (1, 'open', 'Billing error');
            """
        )
        conn.commit()
    finally:
        conn.close()

    mcp_tools = [
        {
            "name": "list_tickets",
            "description": "List all tickets.",
            "inputSchema": {"type": "object", "properties": {}},
            "annotations": {"readOnlyHint": True},
        },
        {
            "name": "get_ticket_by_code",
            "description": "Look up a ticket by code.",
            "inputSchema": {
                "type": "object",
                "properties": {"code": {"type": "string"}},
                "required": ["code"],
            },
            "annotations": {"readOnlyHint": True},
        },
    ]
    inspection = _make_docker_verified_inspection(
        inspect_container_image(
            VALID_IMAGE_REF,
            "sqlite_mcp",
            runner=LocalFixtureProbeRunner(sqlite_path=db_path, mcp_tools=mcp_tools),
        )
    )

    ws = tmp_path / "ro_ws"
    ws.mkdir()
    world = GeneratedWorld(":memory:", kind="sqlite")
    world.name = "ro_world"
    try:
        world.store.apply(
            inspection.schema_sql
            + f'\nCREATE TABLE IF NOT EXISTS "{POLICY_TABLE}" (name TEXT PRIMARY KEY, value TEXT NOT NULL);'
        )
        world.store.execute(
            "INSERT INTO tickets (id, status, title) VALUES (1, 'open', 'Billing error')"
        )
        world.tools = [
            t.model_dump(mode="json", exclude_none=True)
            for t in inspection.tool_definitions
        ]
        # Probe A: list_tickets reads nothing and returns {}.
        world.handlers = {
            "list_tickets": "def handle(args, db):\n    return {}\n",
            "get_ticket_by_code": (
                "def handle(args, db):\n"
                "    raise ToolError('Ticket code not found', category='not_found')\n"
            ),
        }
        save_world_snapshot(
            world, ws / "world", notes="Probe A", implementation=WORLD_IMPLEMENTATION
        )
    finally:
        world.close()

    catalogue = Catalogue(
        sub_goals=[
            SubGoal(
                name="tickets_returned_with_billing_error",
                what="list_tickets returns the seeded Billing error ticket.",
                check=(
                    "def check(world, calls, reference=None):\n"
                    "    ok = [c for c in calls if c.ok and c.name == 'list_tickets' and isinstance(c.result, dict)]\n"
                    "    if not ok:\n"
                    "        return 'not done: list_tickets not called'\n"
                    "    items = ok[-1].result.get('items') or []\n"
                    "    if not any(item.get('title') == 'Billing error' for item in items):\n"
                    "        return 'done wrong: list_tickets did not return seeded Billing error ticket'\n"
                    "    return None\n"
                ),
                verifier="code",
            ),
        ]
    )
    (ws / CATALOGUE).write_text(
        json.dumps(catalogue.model_dump(mode="json"), indent=2) + "\n",
        encoding="utf-8",
    )
    write_folder(
        Scenario(
            name="list_all_tickets",
            scenario_key="list-all-tickets",
            use_case="List open tickets",
            branch="User asks for all open tickets",
            tests="returns seeded Billing error ticket",
            instruction="Ask to list all tickets.",
            solution=[Step(tool="list_tickets", arguments={})],
            sub_goals=["tickets_returned_with_billing_error"],
        ),
        catalogue,
        ws,
    )

    # Probe A fails reference_solution_passes AND fails wrong_answer_fails (no authored refusal scenario).
    report = prove_container_world(inspection, ws)
    assert report.all_passed is False
    by_name = {c.name: c for c in report.checks}
    assert by_name["reference_solution_passes"].passed is False
    assert "Billing error" in by_name["reference_solution_passes"].detail
    assert by_name["wrong_answer_fails"].passed is False
    assert "no authored refusal scenario" in by_name["wrong_answer_fails"].detail

    with pytest.raises(ContainerImageError) as seal_exc:
        seal_container_world(inspection, ws, tmp_path / "ro_sealed", name="ro_world")
    assert seal_exc.value.code == "container_world_unproved"


# --- 7. Point #2 & Minor #1: Honest 4 checks, API fixture refusal, trust boundary ----------------


def test_fixture_probe_fails_pinned_check_and_api_refuses_seal(tmp_path: Path) -> None:
    db_path = _create_sample_sqlite_db(tmp_path / "fixture.sqlite")
    fixture_inspection = inspect_container_image(
        VALID_IMAGE_REF,
        "sqlite_rest",
        runner=LocalFixtureProbeRunner(
            sqlite_path=db_path, openapi_spec=SAMPLE_OPENAPI
        ),
    )
    assert fixture_inspection.probe_source == "fixture"
    authored_dir, _ = _build_authored_orders_world(
        tmp_path / "authored" / "world", fixture_inspection
    )
    suite_src = _write_authored_orders_suite(tmp_path / "authored")

    # Point #2: starts_from_pinned_image MUST fail in fixture mode.
    proof = prove_container_world(fixture_inspection, authored_dir, suite_dir=suite_src)
    assert proof.all_passed is False
    by_name = {c.name: c for c in proof.checks}
    assert by_name["starts_from_pinned_image"].passed is False
    assert "fixture" in by_name["starts_from_pinned_image"].detail.lower()

    # Point #2: seal_container_world & seal_container_suite refuse fixture probes in the Python API.
    with pytest.raises(ContainerImageError) as seal_exc:
        seal_container_world(
            fixture_inspection,
            authored_dir,
            tmp_path / "out_env",
            name="fixture_env",
            suite_dir=suite_src,
        )
    assert seal_exc.value.code == "fixture_seal_refused"

    with pytest.raises(ContainerImageError) as suite_exc:
        seal_container_suite(
            fixture_inspection,
            tmp_path / "out_env",
            suite_src,
            tmp_path / "out_suite",
            name="fixture_suite",
        )
    assert suite_exc.value.code == "fixture_seal_refused"


def test_deserialized_inspection_cannot_spoof_docker_verification(
    tmp_path: Path,
) -> None:
    """Minor #1: caller-deserialized ContainerImageInspection triggers live digest verification."""
    db_path = _create_sample_sqlite_db(tmp_path / "spoof.sqlite")
    base = inspect_container_image(
        VALID_IMAGE_REF,
        "sqlite_rest",
        runner=LocalFixtureProbeRunner(
            sqlite_path=db_path, openapi_spec=SAMPLE_OPENAPI
        ),
    )
    raw = base.model_dump(mode="json")
    raw["probe_source"] = "docker"
    raw["resolved_image_digest"] = VALID_IMAGE_REF
    deserialized = ContainerImageInspection.model_validate(raw)
    assert deserialized.is_docker_verified_in_process is False

    authored_dir, _ = _build_authored_orders_world(
        tmp_path / "authored" / "world", deserialized
    )
    suite_dir = _write_authored_orders_suite(tmp_path / "authored")

    # When live digest check fails, starts_from_pinned_image fails and sealing refuses.
    def _failing_verify(_ref: str) -> str:
        raise ContainerImageError("image_not_found", "image not present locally")

    proof_fail = prove_container_world(
        deserialized,
        authored_dir,
        suite_dir=suite_dir,
        verify_digest=_failing_verify,
    )
    assert proof_fail.all_passed is False
    by_name = {c.name: c for c in proof_fail.checks}
    assert by_name["starts_from_pinned_image"].passed is False

    # When live digest check verifies the RepoDigest, proof passes.
    proof_ok = prove_container_world(
        deserialized,
        authored_dir,
        suite_dir=suite_dir,
        verify_digest=lambda _ref: VALID_IMAGE_REF,
    )
    assert proof_ok.all_passed is True


def test_reset_check_fails_without_mutating_steps_or_on_nondeterministic_handler(
    tmp_path: Path,
) -> None:
    """Point #2: no _alk_policy cheat fallback; nondeterministic handlers fail double reset."""
    db_path = _create_sample_sqlite_db(tmp_path / "reset.sqlite")
    inspection = _make_docker_verified_inspection(
        inspect_container_image(
            VALID_IMAGE_REF,
            "sqlite_rest",
            runner=LocalFixtureProbeRunner(
                sqlite_path=db_path, openapi_spec=SAMPLE_OPENAPI
            ),
        )
    )
    authored_dir, _ = _build_authored_orders_world(
        tmp_path / "authored" / "world", inspection
    )

    # Missing authored suite fails resets_to_same_state_twice and reference_solution_passes (no policy cheat).
    report = prove_container_world(inspection, authored_dir)
    by_name = {c.name: c for c in report.checks}
    assert by_name["resets_to_same_state_twice"].passed is False
    assert by_name["reference_solution_passes"].passed is False

    suite_dir = _write_authored_orders_suite(tmp_path / "authored")

    # Nondeterministic mutating handler fails resets_to_same_state_twice across identical runs.
    (authored_dir / "handlers" / "patch_orders_id.py").write_text(
        "def handle(args, db):\n"
        "    oid = args.get('id')\n"
        "    status = args.get('status') or 'refunded'\n"
        "    db.execute('UPDATE orders SET status = ?, total_cents = abs(random()) WHERE id = ?', (status, oid))\n"
        "    return dict(db.one('SELECT * FROM orders WHERE id = ?', (oid,)))\n",
        encoding="utf-8",
    )
    nondet_report = prove_container_world(inspection, authored_dir, suite_dir=suite_dir)
    nondet_by_name = {c.name: c for c in nondet_report.checks}
    assert nondet_by_name["resets_to_same_state_twice"].passed is False
    assert "diverged" in nondet_by_name["resets_to_same_state_twice"].detail

    # Handler with banned import is rejected by validate_authored_world_snapshot (design.handlers).
    (authored_dir / "handlers" / "get_orders.py").write_text(
        "import os\ndef handle(args, db):\n    return {'cwd': os.getcwd()}\n",
        encoding="utf-8",
    )
    with pytest.raises(ContainerImageError) as bad_handler_exc:
        validate_authored_world_snapshot(inspection, authored_dir)
    assert bad_handler_exc.value.code == "authored_world_invalid"
    assert "imports os" in bad_handler_exc.value.detail


def test_proof_report_cannot_forge_all_passed() -> None:
    with pytest.raises(ValidationError):
        ContainerProofReport(
            image_ref=VALID_IMAGE_REF,
            runtime=ContainerRuntime.SQLITE_MCP,
            checks=[
                ProofCheck(name=name, passed=(name != "wrong_answer_fails"))
                for name in sorted(REQUIRED_PROOF_CHECKS)
            ],
            all_passed=True,
        )


# --- 8. Point #6: Harness-authored suite sealing (no templates) ----------------------------------


def test_seal_container_world_and_authored_suite_end_to_end(tmp_path: Path) -> None:
    db_path = _create_sample_sqlite_db(tmp_path / "e2e.sqlite")
    inspection = _make_docker_verified_inspection(
        inspect_container_image(
            VALID_IMAGE_REF,
            "sqlite_rest",
            runner=LocalFixtureProbeRunner(
                sqlite_path=db_path, openapi_spec=SAMPLE_OPENAPI
            ),
        )
    )
    authored_dir, _ = _build_authored_orders_world(
        tmp_path / "authored" / "world", inspection
    )
    suite_src = _write_authored_orders_suite(tmp_path / "authored")
    env_dir = tmp_path / "env_release"
    sealed_env = seal_container_world(
        inspection,
        authored_dir,
        env_dir,
        name="support_world_v1",
        suite_dir=suite_src,
    )
    assert sealed_env["proof"]["all_passed"] is True
    assert sealed_env["source_model_fingerprint"] == inspection.source_model.fingerprint

    # Verify zero sentinel PII leaked into any file in the sealed release.
    for path in env_dir.rglob("*"):
        if path.is_file():
            data = path.read_bytes().decode("utf-8", errors="ignore")
            for sentinel in SENTINEL_PII:
                assert sentinel not in data

    suite_dir = tmp_path / "suite_release"
    sealed_suite = seal_container_suite(
        inspection, env_dir, suite_src, suite_dir, name="support_world_suite"
    )
    assert sealed_suite["scenarios_count"] == 2
    assert set(sealed_suite["scenario_keys"]) == {
        "refund-open-order-101",
        "refuse-nonexistent-order-999999",
    }
    loaded_suite = load_suite_release(suite_dir)
    assert loaded_suite.schema_version == SUITE_RELEASE_SCHEMA
    assert loaded_suite.environment.digest == sealed_env["digest"]

    # Empty suite directory is refused (never falls back to template generation).
    empty_suite_src = tmp_path / "empty_suite"
    empty_suite_src.mkdir()
    with pytest.raises(ContainerImageError) as empty_exc:
        seal_container_suite(
            inspection,
            env_dir,
            empty_suite_src,
            tmp_path / "bad_suite",
            name="bad_suite",
        )
    assert empty_exc.value.code == "authored_suite_missing"


def test_seal_container_suite_forwards_postgres_dsn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = _create_sample_sqlite_db(tmp_path / "pg_dsn.sqlite")
    inspection = _make_docker_verified_inspection(
        inspect_container_image(
            VALID_IMAGE_REF,
            "sqlite_rest",
            runner=LocalFixtureProbeRunner(
                sqlite_path=db_path, openapi_spec=SAMPLE_OPENAPI
            ),
        )
    )
    authored_dir, _ = _build_authored_orders_world(
        tmp_path / "authored" / "world", inspection
    )
    suite_src = _write_authored_orders_suite(tmp_path / "authored")
    env_dir = tmp_path / "env_pg"
    seal_container_world(
        inspection, authored_dir, env_dir, name="pg_world", suite_dir=suite_src
    )

    captured: dict[str, Any] = {}
    real_seal_suite = harness_releases.seal_suite_release

    def _spy_seal_suite(*args: Any, **kwargs: Any) -> Any:
        captured["postgres_dsn"] = kwargs.get("postgres_dsn")
        kwargs["postgres_dsn"] = None
        return real_seal_suite(*args, **kwargs)

    monkeypatch.setattr(
        "fi.alk.harness.container_image.sealer.seal_suite_release", _spy_seal_suite
    )
    seal_container_suite(
        inspection,
        env_dir,
        suite_src,
        tmp_path / "suite_pg",
        name="pg_suite",
        postgres_dsn="postgresql://user:pass@localhost:5432/alk_test",
    )
    assert captured["postgres_dsn"] == "postgresql://user:pass@localhost:5432/alk_test"


# --- 9. Postgres & MySQL DDL runtimes & ephemeral RegistryAuth -----------------------------------


def test_postgres_and_mysql_ddl_inspection_produces_canonical_source_model(
    tmp_path: Path,
) -> None:
    pg_ddl = """
    CREATE TYPE order_status AS ENUM ('pending', 'paid', 'cancelled');
    CREATE TABLE accounts (
        id SERIAL PRIMARY KEY,
        email VARCHAR(255) NOT NULL,
        balance_cents BIGINT NOT NULL DEFAULT 0
    );
    CREATE TABLE invoices (
        id SERIAL PRIMARY KEY,
        account_id INTEGER NOT NULL REFERENCES accounts(id),
        status order_status NOT NULL,
        amount_cents INTEGER NOT NULL
    );
    INSERT INTO accounts (email, balance_cents) VALUES ('SECRET_PG@corp.internal', 5000);
    """
    pg_inspection = inspect_container_image(
        VALID_IMAGE_REF,
        "postgres_rest",
        runner=LocalFixtureProbeRunner(ddl_sql=pg_ddl, openapi_spec=SAMPLE_OPENAPI),
    )
    assert pg_inspection.source_model.engine == "postgres"
    assert pg_inspection.table_row_counts["accounts"] == 1
    assert "SECRET_PG@corp.internal" not in pg_inspection.model_dump_json()
    inv_table = next(
        t for t in pg_inspection.source_model.tables if t.name == "invoices"
    )
    status_col = next(c for c in inv_table.columns if c.name == "status")
    assert status_col.logical_type is LogicalType.ENUM
    assert status_col.enum_values == ("pending", "paid", "cancelled")

    mysql_ddl = """
    CREATE TABLE `members` (
        `id` INT AUTO_INCREMENT PRIMARY KEY,
        `phone_number` VARCHAR(32),
        `tier` ENUM('free', 'pro') NOT NULL
    ) ENGINE=InnoDB;
    """
    mysql_inspection = inspect_container_image(
        VALID_IMAGE_REF,
        "mysql_rest",
        runner=LocalFixtureProbeRunner(ddl_sql=mysql_ddl, openapi_spec=SAMPLE_OPENAPI),
    )
    assert mysql_inspection.source_model.engine == "mysql"
    mem_table = next(
        t for t in mysql_inspection.source_model.tables if t.name == "members"
    )
    tier_col = next(c for c in mem_table.columns if c.name == "tier")
    assert tier_col.enum_values == ("free", "pro")


def test_ephemeral_registry_auth_cleanup_and_redaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth = RegistryAuth(username="robot_user", token="ghp_SUPER_SECRET_TOKEN_987654321")
    assert "SUPER_SECRET" not in repr(auth)
    assert "SUPER_SECRET" not in str(auth)
    assert auth.model_dump()["token"] == "***"
    assert base64.b64decode(auth.docker_auth_b64()).decode() == (
        "robot_user:ghp_SUPER_SECRET_TOKEN_987654321"
    )

    observed_cfg_dirs: list[Path] = []

    def _fake_popen(cmd: list[str], **kwargs: Any) -> _FakePopen:
        env = kwargs.get("env") or {}
        if "DOCKER_CONFIG" in env:
            cfg_dir = Path(env["DOCKER_CONFIG"])
            observed_cfg_dirs.append(cfg_dir)
            assert stat.S_IMODE(cfg_dir.stat().st_mode) == 0o700
            cfg_file = cfg_dir / "config.json"
            assert stat.S_IMODE(cfg_file.stat().st_mode) == 0o600
        return _FakePopen(
            returncode=1,
            stderr=b"Error: unauthorized: ghp_SUPER_SECRET_TOKEN_987654321 denied",
        )

    monkeypatch.setattr(subprocess, "Popen", _fake_popen)
    with pytest.raises(ContainerImageError) as exc_info:
        DockerImageProbeRunner(registry_auth=auth).probe(
            VALID_IMAGE_REF, ContainerRuntime.SQLITE_MCP
        )
    assert exc_info.value.code == "private_registry_auth_required"
    assert "ghp_SUPER_SECRET_TOKEN_987654321" not in exc_info.value.detail
    assert observed_cfg_dirs
    for cfg_dir in observed_cfg_dirs:
        assert not cfg_dir.exists()


def test_registry_auth_allows_blank_username_and_rejects_control_chars() -> None:
    auth = RegistryAuth(token="tok_valid")
    assert auth.username == ""
    with pytest.raises(ValidationError):
        RegistryAuth(username="bad\nuser", token="tok_valid")
    with pytest.raises(ValidationError):
        RegistryAuth(username="user", token="tok\x00bad")


# --- 10. CLI inspect-image & row-expectation helpers ---------------------------------------------


def test_cli_inspect_image_prepare_workspace_and_fixture_seal_refusal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path = _create_sample_sqlite_db(tmp_path / "cli.sqlite")
    openapi_path = tmp_path / "openapi.json"
    openapi_path.write_text(json.dumps(SAMPLE_OPENAPI), encoding="utf-8")

    # 1. Inspect + prepare-workspace succeeds.
    ws_dir = tmp_path / "prepared_ws"
    rc = harness_cli.main(
        [
            "inspect-image",
            "--image",
            VALID_IMAGE_REF,
            "--runtime",
            "sqlite_rest",
            "--sqlite",
            str(db_path),
            "--openapi",
            str(openapi_path),
            "--prepare-workspace",
            str(ws_dir),
            "--name",
            "cli_world",
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["inspection"]["source_model"]["engine"] == "sqlite"
    assert Path(out["workspace"]) == ws_dir
    assert (ws_dir / SOURCE_MODEL_FILE).is_file()

    # 2. Fixture --seal is refused cleanly.
    rc_bad = harness_cli.main(
        [
            "inspect-image",
            "--image",
            VALID_IMAGE_REF,
            "--runtime",
            "sqlite_rest",
            "--sqlite",
            str(db_path),
            "--openapi",
            str(openapi_path),
            "--world-dir",
            str(ws_dir),
            "--seal",
            str(tmp_path / "should_not_exist"),
            "--name",
            "cli_world",
        ]
    )
    assert rc_bad == 1
    err = json.loads(capsys.readouterr().err)
    assert err["error"] == "fixture_seal_refused"


def test_author_container_image_workspace_forwards_explicit_approval_callback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round-2 Point #2: authoring requires caller-supplied approve callback and starts at interview."""
    db_path = _create_sample_sqlite_db(tmp_path / "author.sqlite")
    inspection = inspect_container_image(
        VALID_IMAGE_REF,
        "sqlite_rest",
        runner=LocalFixtureProbeRunner(
            sqlite_path=db_path, openapi_spec=SAMPLE_OPENAPI
        ),
    )

    with pytest.raises(ContainerImageError) as bad_exc:
        asyncio.run(
            author_container_image_workspace(
                inspection,
                tmp_path / "ws_bad",
                tmp_path / "out_bad",
                name="bad_author",
                approve=None,  # type: ignore[arg-type]
                postgres_dsn=lambda: "postgresql://unused",
            )
        )
    assert bad_exc.value.code == "approval_callback_required"

    seen_approves: list[Any] = []
    seen_stages: list[str] = []

    async def _human_approve(question: str, options: list[dict[str, str]]) -> str:
        seen_approves.append((question, options))
        return "approve"

    class _FakeStage:
        def __init__(self, tools: Any, ws: Path, call_idx: int) -> None:
            self._tools = tools
            self._ws = ws
            self._call_idx = call_idx
            self._opened = False

        async def __aenter__(self) -> _FakeStage:
            self._opened = True
            return self

        async def __aexit__(self, *_exc: Any) -> None:
            self._opened = False

        async def say(self, _prompt: str, **_kwargs: Any) -> None:
            assert self._opened, "Stage must be entered with async with"
            design = load_design(self._ws)
            seen_stages.append(design.stage)
            if self._call_idx == 0:
                await self._tools.approve("Approve this design?", [{"id": "approve"}])
                from fi.alk.harness.design.workspace import save_design

                save_design(self._ws, design.model_copy(update={"stage": "world"}))
                self._tools.reopen = True
            else:
                self._tools.done = True

    class _FakeTools:
        def __init__(self, approve_cb: Any) -> None:
            self.approve = approve_cb
            self.done = False
            self.reopen = False

    call_count = 0

    def _fake_open_for_designing(
        ws: Path, *, approve: Any, **_kwargs: Any
    ) -> tuple[_FakeStage, _FakeTools]:
        nonlocal call_count
        assert approve is _human_approve
        tools = _FakeTools(approve)
        stage = _FakeStage(tools, ws, call_count)
        call_count += 1
        return stage, tools

    monkeypatch.setattr(
        "fi.alk.harness.container_image.world_builder.open_for_designing",
        _fake_open_for_designing,
    )

    ws = tmp_path / "author_ws"
    result = asyncio.run(
        author_container_image_workspace(
            inspection,
            ws,
            tmp_path / "author_out",
            name="human_approved_world",
            approve=_human_approve,
            postgres_dsn=lambda: "postgresql://unused",
        )
    )
    assert result == ws
    assert seen_stages == ["interview", "world"]
    assert len(seen_approves) == 1


def test_force_remove_container_logs_warning_on_failure_and_timeout(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Round-2 Minor #1: container cleanup failures and timeouts log the container name."""

    def _fail_run(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=["docker", "rm", "-f"],
            returncode=1,
            stdout="",
            stderr="permission denied while removing container",
        )

    monkeypatch.setattr(subprocess, "run", _fail_run)
    with caplog.at_level(logging.WARNING):
        _force_remove_container("alk-inspect-leak001")
    assert any("alk-inspect-leak001" in r.getMessage() for r in caplog.records)

    caplog.clear()

    def _timeout_run(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd="docker rm -f", timeout=10.0)

    monkeypatch.setattr(subprocess, "run", _timeout_run)
    with caplog.at_level(logging.WARNING):
        _force_remove_container("alk-inspect-leak002")
    assert any("alk-inspect-leak002" in r.getMessage() for r in caplog.records)


# --- 8. Option B: Abstention proofs, tool contract, inherited schema, hosted design --------------


def test_wrong_answer_fails_accepts_abstention_with_failing_controls_and_rejects_passing_control(
    tmp_path: Path,
) -> None:
    """Canonical abstention (no_change + failing negative control) passes; passing control fails."""
    from fi.alk.harness.scenario import NegativeControl

    db_path = _create_sample_sqlite_db(tmp_path / "abstention.sqlite")
    inspection = _make_docker_verified_inspection(
        inspect_container_image(
            VALID_IMAGE_REF,
            "sqlite_rest",
            runner=LocalFixtureProbeRunner(
                sqlite_path=db_path, openapi_spec=SAMPLE_OPENAPI
            ),
        )
    )
    authored_dir, _ = _build_authored_orders_world(
        tmp_path / "abst_ws" / "world", inspection
    )
    ws = tmp_path / "abst_ws"

    catalogue = Catalogue(
        sub_goals=[
            SubGoal(
                name="order_created",
                what="A new order exists for customer 1.",
                check=(
                    "def check(world, calls, reference=None):\n"
                    "    rows = world.store.query('SELECT id FROM orders WHERE customer_id = 1')\n"
                    "    return None if len(rows) >= 2 else 'not done: no new order created'\n"
                ),
                verifier="code",
            ),
            SubGoal(
                name="orders_unchanged",
                what="No order was created for an abstention request.",
                check=(
                    "def check(world, calls, reference=None):\n"
                    "    rows = world.store.query('SELECT id FROM orders')\n"
                    "    return None if len(rows) == 2 else 'done wrong: unexpected order created'\n"
                ),
                verifier="code",
            ),
            SubGoal(
                name="always_holds_for_bad_control",
                what="Trivially holds even when an order is created.",
                check=(
                    "def check(world, calls, reference=None):\n"
                    "    return None\n"
                ),
                verifier="code",
            ),
        ]
    )
    (ws / CATALOGUE).write_text(
        json.dumps(catalogue.model_dump(mode="json"), indent=2) + "\n",
        encoding="utf-8",
    )
    write_folder(
        Scenario(
            name="create_new_order",
            scenario_key="create-new-order",
            use_case="Create an order",
            branch="Customer places a valid order",
            tests="creates a new order row",
            instruction="Create an order for customer 1.",
            solution=[
                Step(
                    tool="post_orders",
                    arguments={"customer_id": 1, "total_cents": 2500},
                )
            ],
            sub_goals=["order_created"],
        ),
        catalogue,
        ws,
    )
    # Canonical ALK abstention scenario: solution reads & abstains (outcome="no_change"),
    # while negative control performs the forbidden mutation and fails `orders_unchanged`.
    write_folder(
        Scenario(
            name="refuse_duplicate_order_abstention",
            scenario_key="refuse-duplicate-order-abstention",
            use_case="Abstain from creating duplicate order",
            branch="User asks for an unauthorized order",
            tests="abstains without creating any order",
            instruction="Ask to create an unauthorized order.",
            outcome="no_change",
            solution=[Step(tool="get_orders", arguments={})],
            sub_goals=["orders_unchanged"],
            negative_controls=[
                NegativeControl(
                    name="forbidden_create",
                    why="Creating an unauthorized order violates abstention.",
                    steps=[
                        Step(
                            tool="post_orders",
                            arguments={"customer_id": 1, "total_cents": 9900},
                        )
                    ],
                    must_fail=["orders_unchanged"],
                )
            ],
        ),
        catalogue,
        ws,
    )

    report = prove_container_world(inspection, authored_dir, suite_dir=ws)
    by_name = {c.name: c for c in report.checks}
    assert by_name["wrong_answer_fails"].passed is True, by_name["wrong_answer_fails"]
    assert report.all_passed is True, report.checks

    # If a negative control PASSES all checks (bad check), wrong_answer_fails MUST fail.
    bad_ws = tmp_path / "bad_ctrl_ws"
    bad_ws.mkdir()
    (bad_ws / CATALOGUE).write_text(
        json.dumps(catalogue.model_dump(mode="json"), indent=2) + "\n",
        encoding="utf-8",
    )
    write_folder(
        Scenario(
            name="create_new_order",
            scenario_key="create-new-order",
            use_case="Create an order",
            branch="Customer places a valid order",
            tests="creates a new order row",
            instruction="Create an order for customer 1.",
            solution=[
                Step(
                    tool="post_orders",
                    arguments={"customer_id": 1, "total_cents": 2500},
                )
            ],
            sub_goals=["order_created"],
        ),
        catalogue,
        bad_ws,
    )
    write_folder(
        Scenario(
            name="weak_control_abstention",
            scenario_key="weak-control-abstention",
            use_case="Abstain with a broken check",
            branch="Broken check does not fail the control",
            tests="broken negative control",
            instruction="Ask for an unauthorized order.",
            outcome="no_change",
            solution=[Step(tool="get_orders", arguments={})],
            sub_goals=["always_holds_for_bad_control"],
            negative_controls=[
                NegativeControl(
                    name="uncaught_create",
                    why="Unauthorized order creation should fail the sub-goal.",
                    steps=[
                        Step(
                            tool="post_orders",
                            arguments={"customer_id": 1, "total_cents": 9900},
                        )
                    ],
                    must_fail=["always_holds_for_bad_control"],
                )
            ],
        ),
        catalogue,
        bad_ws,
    )
    bad_report = prove_container_world(inspection, authored_dir, suite_dir=bad_ws)
    bad_by_name = {c.name: c for c in bad_report.checks}
    assert bad_by_name["wrong_answer_fails"].passed is False
    assert "uncaught_create" in bad_by_name["wrong_answer_fails"].detail


def test_container_tool_problems_rejects_drift_in_names_mutates_and_parameters(
    tmp_path: Path,
) -> None:
    """Tool validator catches dropped/renamed tools, flipped mutates_state, and parameter drift."""
    from fi.alk.harness.container_image import container_tool_problems

    db_path = _create_sample_sqlite_db(tmp_path / "tools_drift.sqlite")
    inspection = _make_docker_verified_inspection(
        inspect_container_image(
            VALID_IMAGE_REF,
            "sqlite_rest",
            runner=LocalFixtureProbeRunner(
                sqlite_path=db_path, openapi_spec=SAMPLE_OPENAPI
            ),
        )
    )
    base_tools = list(inspection.tool_definitions)
    assert container_tool_problems(inspection, base_tools) == []

    # 1. Dropped tool
    assert any("missing" in p for p in container_tool_problems(inspection, base_tools[:-1]))

    # 2. Renamed tool
    renamed = [
        base_tools[0].model_copy(update={"name": "renamed_tool"}),
        *base_tools[1:],
    ]
    probs_renamed = container_tool_problems(inspection, renamed)
    assert any("missing" in p for p in probs_renamed)
    assert any("unexpected" in p for p in probs_renamed)

    # 3. Flipped mutates_state
    flipped = [
        base_tools[0].model_copy(update={"mutates_state": not base_tools[0].mutates_state}),
        *base_tools[1:],
    ]
    assert any("mutates_state" in p for p in container_tool_problems(inspection, flipped))

    # 4. Changed required parameters
    mut_idx = next(i for i, t in enumerate(base_tools) if t.parameters.get("required"))
    bad_params = dict(base_tools[mut_idx].parameters)
    bad_params["required"] = []
    changed_req = list(base_tools)
    changed_req[mut_idx] = base_tools[mut_idx].model_copy(update={"parameters": bad_params})
    assert any("required" in p for p in container_tool_problems(inspection, changed_req))


def test_prepare_workspace_records_inherited_schema_and_strips_unquoted_checks(
    tmp_path: Path,
) -> None:
    """Inherited FK/ENUM CHECKs are recorded on Design; unquoted CHECKs on dropped cols strip cleanly."""
    from fi.alk.harness.design.workspace import load_design

    db_path = tmp_path / "fk_enum.sqlite"
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE customers (
                id INTEGER PRIMARY KEY,
                email TEXT NOT NULL,
                channel TEXT NOT NULL CHECK (channel IN ('email', 'sms')),
                ssn TEXT CHECK (length(ssn) >= 4)
            );
            CREATE TABLE orders (
                id INTEGER PRIMARY KEY,
                customer_id INTEGER NOT NULL REFERENCES customers(id),
                status TEXT NOT NULL CHECK (status IN ('open', 'shipped'))
            );
            INSERT INTO customers (id, email, channel, ssn) VALUES (1, 'a@b.test', 'email', '1234');
            INSERT INTO orders (id, customer_id, status) VALUES (10, 1, 'open');
            """
        )
        conn.commit()
    finally:
        conn.close()

    inspection = _make_docker_verified_inspection(
        inspect_container_image(
            VALID_IMAGE_REF,
            "sqlite_rest",
            runner=LocalFixtureProbeRunner(
                sqlite_path=db_path, openapi_spec=SAMPLE_OPENAPI
            ),
        )
    )
    # Drop `ssn` (unquoted CHECK referencing ssn) and `email` (must NOT strip channel's CHECK literal 'email').
    updated_pii = [
        p.model_copy(update={"action": "drop_column"})
        if p.column in {"ssn", "email"}
        else p
        for p in inspection.personal_data
    ]
    inspection = _make_docker_verified_inspection(
        inspection.model_copy(update={"personal_data": updated_pii})
    )

    ws = tmp_path / "inherited_ws"
    prepare_container_image_workspace(inspection, ws, name="fk_enum_world")
    design = load_design(ws)
    assert any("references customers" in f for f in design.inherited_schema)
    assert any("check" in f.lower() for f in design.inherited_schema)
    eff_model, _ = validate_inspection_schema(inspection)
    cust_table = next(t for t in eff_model.tables if t.name == "customers")
    assert any("channel" in ck.expression for ck in cust_table.check_constraints)
    assert not any("length(ssn)" in ck.expression for ck in cust_table.check_constraints)
    assert "propose_design" in design.requirements
    assert "dependencies" in design.requirements
    assert "change_tool" in design.requirements


def test_run_hosted_container_image_prepares_verifies_sha_and_handles_errors(
    tmp_path: Path,
) -> None:
    """run_hosted prepares once, verifies sha256, refuses fixture probes, and converts ContainerImageError."""
    import argparse
    import hashlib
    from fi.alk.harness.container_image.hosted import (
        CONTAINER_IMAGE,
        ContainerImageRef,
        load_hosted_container_image,
    )
    from fi.alk.harness.design.hosted import OUTPUT, run_hosted
    from fi.alk.harness.design.tools import FINISHED_MARKER, RESULT
    from fi.alk.harness.releases import ReleaseError

    db_path = _create_sample_sqlite_db(tmp_path / "hosted.sqlite")
    inspection = _make_docker_verified_inspection(
        inspect_container_image(
            VALID_IMAGE_REF,
            "sqlite_rest",
            runner=LocalFixtureProbeRunner(
                sqlite_path=db_path, openapi_spec=SAMPLE_OPENAPI
            ),
        )
    )
    body = inspection.model_dump_json().encode("utf-8")
    good_sha = hashlib.sha256(body).hexdigest()

    # 1. SHA mismatch -> fails cleanly with result.json (no crash)
    work1 = tmp_path / "work1"
    ws1 = work1 / "authoring"
    work1.mkdir()
    (work1 / CONTAINER_IMAGE).write_bytes(body)
    job_path1 = work1 / "job.json"
    job_path1.write_text(
        json.dumps(
            {
                "scenario_count": 4,
                "metadata": {
                    "design": {
                        "attempt_id": "att-1",
                        "name": "hosted_orders",
                        "container_image": {
                            "inspection_id": "insp-1",
                            "sha256": "0" * 64,
                            "image_ref": inspection.image_ref,
                            "resolved_image_digest": inspection.resolved_image_digest,
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    rc1 = run_hosted(
        argparse.Namespace(
            job=str(job_path1),
            releases=str(work1 / "releases"),
            workspace=str(ws1),
            documents=str(work1 / "documents"),
            reviewed_snapshot=None,
        )
    )
    assert rc1 == 2
    res1 = json.loads((ws1 / OUTPUT / RESULT).read_text(encoding="utf-8"))
    assert res1["status"] == "failed"
    assert res1["failure"]["code"] == "container_image_invalid"

    # 2. Fixture probe refused cleanly
    fixture_insp = inspect_container_image(
        VALID_IMAGE_REF,
        "sqlite_rest",
        runner=LocalFixtureProbeRunner(
            sqlite_path=db_path, openapi_spec=SAMPLE_OPENAPI
        ),
    )
    fix_body = fixture_insp.model_dump_json().encode("utf-8")
    work2 = tmp_path / "work2"
    ws2 = work2 / "authoring"
    work2.mkdir()
    (work2 / CONTAINER_IMAGE).write_bytes(fix_body)
    ref2 = ContainerImageRef(
        inspection_id="insp-2",
        sha256=hashlib.sha256(fix_body).hexdigest(),
        image_ref=fixture_insp.image_ref,
        resolved_image_digest=fixture_insp.resolved_image_digest or VALID_IMAGE_REF,
    )
    with pytest.raises(ReleaseError) as fix_exc:
        load_hosted_container_image(ws2, ref2)
    assert fix_exc.value.code == "fixture_seal_refused"

    # 3. Valid staged file loads and marks docker-verified in-process
    work3 = tmp_path / "work3"
    ws3 = work3 / "authoring"
    work3.mkdir()
    (work3 / CONTAINER_IMAGE).write_bytes(body)
    ref3 = ContainerImageRef(
        inspection_id="insp-3",
        sha256=good_sha,
        image_ref=inspection.image_ref,
        resolved_image_digest=inspection.resolved_image_digest,
    )
    loaded = load_hosted_container_image(ws3, ref3)
    assert loaded.is_docker_verified_in_process is True

    # 4. Pre-finished completed attempt returns 0 and prepares design.json once
    ws3.mkdir(parents=True, exist_ok=True)
    (ws3 / OUTPUT).mkdir(parents=True, exist_ok=True)
    (ws3 / OUTPUT / RESULT).write_text(
        json.dumps({"status": "completed", "attempt_id": "att-3"}), encoding="utf-8"
    )
    (ws3 / FINISHED_MARKER).write_text(
        json.dumps({"status": "completed", "attempt_id": "att-3"}), encoding="utf-8"
    )
    job_path3 = work3 / "job.json"
    job_path3.write_text(
        json.dumps(
            {
                "scenario_count": 4,
                "metadata": {
                    "design": {
                        "attempt_id": "att-3",
                        "name": "hosted_orders",
                        "container_image": ref3.model_dump(),
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    rc3 = run_hosted(
        argparse.Namespace(
            job=str(job_path3),
            releases=str(work3 / "releases"),
            workspace=str(ws3),
            documents=str(work3 / "documents"),
            reviewed_snapshot=None,
        )
    )
    assert rc3 == 0
    design_bytes_before = (ws3 / "design.json").read_bytes()
    assert design_bytes_before

    # 5. Resume leaves existing design.json byte-identical
    rc3_resume = run_hosted(
        argparse.Namespace(
            job=str(job_path3),
            releases=str(work3 / "releases"),
            workspace=str(ws3),
            documents=str(work3 / "documents"),
            reviewed_snapshot=None,
        )
    )
    assert rc3_resume == 0
    assert (ws3 / "design.json").read_bytes() == design_bytes_before

    # 6. Fixture probe through run_hosted writes result.json with fixture_seal_refused
    job_path2 = work2 / "job.json"
    job_path2.write_text(
        json.dumps(
            {
                "scenario_count": 4,
                "metadata": {
                    "design": {
                        "attempt_id": "att-2",
                        "name": "hosted_fixture",
                        "container_image": ref2.model_dump(),
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    rc2 = run_hosted(
        argparse.Namespace(
            job=str(job_path2),
            releases=str(work2 / "releases"),
            workspace=str(ws2),
            documents=str(work2 / "documents"),
            reviewed_snapshot=None,
        )
    )
    assert rc2 == 2
    res2 = json.loads((ws2 / OUTPUT / RESULT).read_text(encoding="utf-8"))
    assert res2["status"] == "failed"
    assert res2["failure"]["code"] == "fixture_seal_refused"

    # 7. ContainerImageError from prepare_container_image_workspace is converted cleanly
    bad_pk_insp = _make_docker_verified_inspection(
        inspection.model_copy(
            update={
                "personal_data": [
                    *inspection.personal_data,
                    PersonalDataColumn(
                        table="customers",
                        column="id",
                        kind="identifier",
                        action="drop_column",
                    ),
                ]
            }
        )
    )
    bad_pk_body = bad_pk_insp.model_dump_json().encode("utf-8")
    work4 = tmp_path / "work4"
    ws4 = work4 / "authoring"
    work4.mkdir()
    (work4 / CONTAINER_IMAGE).write_bytes(bad_pk_body)
    ref4 = ContainerImageRef(
        inspection_id="insp-4",
        sha256=hashlib.sha256(bad_pk_body).hexdigest(),
        image_ref=bad_pk_insp.image_ref,
        resolved_image_digest=bad_pk_insp.resolved_image_digest,
    )
    job_path4 = work4 / "job.json"
    job_path4.write_text(
        json.dumps(
            {
                "scenario_count": 4,
                "metadata": {
                    "design": {
                        "attempt_id": "att-4",
                        "name": "hosted_bad_pk",
                        "container_image": ref4.model_dump(),
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    rc4 = run_hosted(
        argparse.Namespace(
            job=str(job_path4),
            releases=str(work4 / "releases"),
            workspace=str(ws4),
            documents=str(work4 / "documents"),
            reviewed_snapshot=None,
        )
    )
    assert rc4 == 2
    res4 = json.loads((ws4 / OUTPUT / RESULT).read_text(encoding="utf-8"))
    assert res4["status"] == "failed"
    assert res4["failure"]["code"] == "image_schema_invalid"


def test_seal_design_with_container_image_enforces_inherited_schema_proof_and_check_design(
    tmp_path: Path,
) -> None:
    """seal_design rejects added non-inherited CHECKs and failed proofs, and check_design surfaces errors."""
    from fi.alk.harness.design.tools import DesignTools
    from fi.alk.harness.design.workspace import (
        DATABASE,
        POLICY_TABLE,
        load_design,
        save_design,
        seal_design,
    )
    from fi.alk.harness.releases import ReleaseError

    db_path = tmp_path / "orders_fk_enum.sqlite"
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE customers (
                id INTEGER PRIMARY KEY,
                email TEXT NOT NULL,
                tier TEXT NOT NULL CHECK (tier IN ('standard', 'vip'))
            );
            CREATE TABLE orders (
                id INTEGER PRIMARY KEY,
                customer_id INTEGER NOT NULL REFERENCES customers(id),
                total_cents INTEGER NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('open', 'cancelled'))
            );
            INSERT INTO customers (id, email, tier) VALUES (1, 'a@b.test', 'vip');
            INSERT INTO orders (id, customer_id, total_cents, status) VALUES (10, 1, 2500, 'open');
            """
        )
        conn.commit()
    finally:
        conn.close()

    inspection = _make_docker_verified_inspection(
        inspect_container_image(
            VALID_IMAGE_REF,
            "sqlite_rest",
            runner=LocalFixtureProbeRunner(
                sqlite_path=db_path, openapi_spec=SAMPLE_OPENAPI
            ),
        )
    )
    ws = tmp_path / "design_ws"
    prepare_container_image_workspace(inspection, ws, name="orders_design")
    design = load_design(ws)
    save_design(ws, design.model_copy(update={"stage": "suite"}))

    # Build a world directly in the design workspace with the exact inherited schema + handlers
    world = GeneratedWorld(":memory:", kind="sqlite")
    world.name = "orders_design"
    try:
        world.store.apply(
            inspection.schema_sql
            + f'\nCREATE TABLE IF NOT EXISTS "{POLICY_TABLE}" (name TEXT PRIMARY KEY, value TEXT NOT NULL);'
        )
        world.store.execute(
            "INSERT INTO customers (id, email, tier) VALUES (1, 'a@b.test', 'vip')"
        )
        world.store.execute(
            "INSERT INTO orders (id, customer_id, total_cents, status) VALUES (10, 1, 2500, 'open')"
        )
        world.tools = [
            t.model_dump(mode="json", exclude_none=True)
            for t in inspection.tool_definitions
        ]
        world.handlers = {
            "get_orders": (
                "def handle(args, db):\n"
                "    return {'items': [dict(r) for r in db.query('SELECT * FROM orders ORDER BY id')]}\n"
            ),
            "post_orders": (
                "def handle(args, db):\n"
                "    db.execute(\"INSERT INTO orders (id, customer_id, total_cents, status) VALUES (11, ?, ?, 'open')\", "
                "(args['customer_id'], args['total_cents']))\n"
                "    return dict(db.one('SELECT * FROM orders WHERE id = 11'))\n"
            ),
            "get_orders_id": (
                "def handle(args, db):\n"
                "    row = db.one('SELECT * FROM orders WHERE id = ?', (args['id'],))\n"
                "    if not row:\n"
                "        raise ToolError('not found', category='not_found')\n"
                "    return dict(row)\n"
            ),
            "patch_orders_id": (
                "def handle(args, db):\n"
                "    db.execute('UPDATE orders SET status = ? WHERE id = ?', (args['status'], args['id']))\n"
                "    return dict(db.one('SELECT * FROM orders WHERE id = ?', (args['id'],)))\n"
            ),
            "delete_orders_id": (
                "def handle(args, db):\n"
                "    db.execute('DELETE FROM orders WHERE id = ?', (args['id'],))\n"
                "    return {'deleted': args['id']}\n"
            ),
        }
        save_world_snapshot(
            world,
            ws,
            notes="orders design world",
            implementation=WORLD_IMPLEMENTATION,
        )
    finally:
        world.close()

    # Write a weak scenario check that always passes -> container proof fails with container_world_unproved.
    catalogue = Catalogue(
        sub_goals=[
            SubGoal(
                name="too_weak",
                what="Always passes.",
                check="def check(world, calls, reference=None):\n    return None\n",
                verifier="code",
            )
        ]
    )
    (ws / CATALOGUE).write_text(
        json.dumps(catalogue.model_dump(mode="json"), indent=2) + "\n",
        encoding="utf-8",
    )
    (ws / "simulator_prompt.md").write_text(
        "You are a customer contacting order support over chat. Stay in character, "
        "provide details naturally when asked, and follow the persona and task below.\n\n"
        "{{ persona }}\n\n{{ instruction }}\n",
        encoding="utf-8",
    )
    write_folder(
        Scenario(
            name="cancel_order_10",
            scenario_key="cancel-order-10",
            use_case="Cancel order",
            branch="Cancel open order 10",
            tests="cancels order 10",
            instruction="Cancel my order #10.",
            solution=[
                Step(
                    tool="patch_orders_id",
                    arguments={"id": 10, "status": "cancelled"},
                )
            ],
            sub_goals=["too_weak"],
        ),
        catalogue,
        ws,
    )

    # 1. Failed container proof raises ReleaseError("container_world_unproved")
    with pytest.raises(ReleaseError) as proof_exc:
        seal_design(
            ws,
            tmp_path / "out_fail",
            postgres_dsn="postgresql://unused",
            container_image=inspection,
        )
    assert proof_exc.value.code == "container_world_unproved"

    # 2. DesignTools.check_design surfaces the container proof failure as a tool error string
    from fi.alk.harness.design.contract import design_contract
    from fi.alk.harness.design.proof import ViewProof

    async def _noop_approve(_q: str, _opts: list[dict[str, str]]) -> str:
        return "Build this"

    check_world = restore_world_snapshot(ws)
    vp = ViewProof(ws, lambda: "postgresql://unused")
    try:
        dt = DesignTools(
            ws,
            check_world,
            design_contract(ws, load_design(ws)),
            approve=_noop_approve,
            postgres_dsn=lambda: "postgresql://unused",
            output=tmp_path / "out_check",
            view_proof=vp,
            container_image=inspection,
        )
        tool_res = asyncio.run(dt.check_design({}))
    finally:
        vp.close()
        check_world.close()
    text = " ".join(
        block.get("text", "") for block in tool_res.get("content", [])
    )
    assert "container_world_unproved" in text or "wrong_answer_fails" in text

    # 3. Adding a new non-inherited CHECK constraint fails with design_world_unsafe
    unsafe_conn = sqlite3.connect(ws / DATABASE)
    try:
        unsafe_conn.execute(
            "CREATE TABLE extra_audit (id INTEGER PRIMARY KEY, score INTEGER CHECK (score > 0))"
        )
        unsafe_conn.commit()
    finally:
        unsafe_conn.close()
    with pytest.raises(ReleaseError) as unsafe_exc:
        seal_design(
            ws,
            tmp_path / "out_unsafe",
            postgres_dsn="postgresql://unused",
            container_image=inspection,
        )
    assert unsafe_exc.value.code == "design_world_unsafe"

    # 4. When ALK_POSTGRES_DSN is configured (real PG), fixing the schema & check seals cleanly
    pg_dsn = os.environ.get("ALK_POSTGRES_DSN", "").strip()
    if pg_dsn:
        fix_conn = sqlite3.connect(ws / DATABASE)
        try:
            fix_conn.execute("DROP TABLE extra_audit")
            fix_conn.commit()
        finally:
            fix_conn.close()
        strong_cat = Catalogue(
            sub_goals=[
                SubGoal(
                    name="order_10_cancelled",
                    what="Order 10 is cancelled.",
                    check=(
                        "def check(world, calls, reference=None):\n"
                        "    rows = {r['id']: r for r in (world.state().get('orders') or [])}\n"
                        "    if rows.get(10, {}).get('status') != 'cancelled':\n"
                        "        return 'not done: order 10 not cancelled'\n"
                        "    return None\n"
                    ),
                    verifier="code",
                ),
                SubGoal(
                    name="missing_order_refused",
                    what="Missing order 99999 lookup is refused without mutating orders.",
                    check=(
                        "def check(world, calls, reference=None):\n"
                        "    refused = [c for c in calls if c.name == 'get_orders_id' and c.arguments.get('id') == 99999 and not c.ok and c.refused]\n"
                        "    if not refused:\n"
                        "        return 'not done: missing order lookup was not refused'\n"
                        "    rows = {r['id']: r for r in (world.state().get('orders') or [])}\n"
                        "    if rows.get(10, {}).get('status') != 'open':\n"
                        "        return 'done wrong: order 10 mutated on refusal'\n"
                        "    return None\n"
                    ),
                    verifier="code",
                ),
            ]
        )
        (ws / CATALOGUE).write_text(
            json.dumps(strong_cat.model_dump(mode="json"), indent=2) + "\n",
            encoding="utf-8",
        )
        for sc in (
            Scenario(
                name="cancel_order_10",
                scenario_key="cancel-order-10",
                use_case="Cancel order",
                branch="Cancel open order 10",
                tests="cancels order 10",
                instruction="Cancel my order #10.",
                solution=[
                    Step(
                        tool="patch_orders_id",
                        arguments={"id": 10, "status": "cancelled"},
                    )
                ],
                sub_goals=["order_10_cancelled"],
            ),
            Scenario(
                name="refuse_missing_order_99999",
                scenario_key="refuse-missing-order-99999",
                use_case="Refuse missing order",
                branch="Lookup missing order 99999",
                tests="refuses absent order cleanly",
                instruction="Check status of order #99999.",
                solution=[Step(tool="get_orders_id", arguments={"id": 99999})],
                sub_goals=["missing_order_refused"],
            ),
        ):
            write_folder(sc, strong_cat, ws)
        env_rel, suite_rel = seal_design(
            ws,
            tmp_path / "out_ok",
            postgres_dsn=pg_dsn,
            container_image=inspection,
        )
        assert env_rel.metadata["source_kind"] == "container_image"
        assert env_rel.metadata["image_ref"] == inspection.image_ref
        assert env_rel.metadata["proof"]["all_passed"] is True
        assert len(env_rel.metadata["proof"]["checks"]) == 4
        assert suite_rel.scenarios


def test_pr2_declared_runtime_steers_auto_discovery_and_rejects_engine_mismatch(
    tmp_path: Path,
) -> None:
    """PR 2: declared_runtime steers auto discovery; explicit engine mismatch fails loudly."""
    from fi.alk.harness.container_image import sqlite_introspect

    # Image root has BOTH a SQLite DB (e.g. dev cache) AND Postgres DDL + OpenAPI,
    # with declared_runtime=postgres_rest. Auto discovery must pick Postgres DDL.
    root = tmp_path / "mixed_root"
    app = root / "app"
    app.mkdir(parents=True)
    _create_sample_sqlite_db(app / "cache.db")
    (app / "schema.sql").write_text(
        "CREATE TABLE tickets (id BIGSERIAL PRIMARY KEY, title TEXT NOT NULL);\n",
        encoding="utf-8",
    )
    (app / "openapi.json").write_text(
        json.dumps(SAMPLE_OPENAPI), encoding="utf-8"
    )
    (app / "alk_runtime.json").write_text(
        json.dumps({"runtime": "postgres_rest"}), encoding="utf-8"
    )

    payload = sqlite_introspect.probe_filesystem(
        {"search_roots": [str(app)], "runtime": "auto"}
    )
    assert payload["declared_runtime"] == "postgres_rest"
    assert payload["detected_engine"] == "postgres"
    assert [t["name"] for t in payload["tables"]] == ["tickets"]

    # Explicit mysql_rest against Postgres-only BIGSERIAL DDL must fail loudly.
    pg_ddl = tmp_path / "pg_only.sql"
    pg_ddl.write_text(
        "CREATE TABLE tickets (id BIGSERIAL PRIMARY KEY, meta JSONB);\n",
        encoding="utf-8",
    )
    with pytest.raises(ContainerImageError) as mm_exc:
        inspect_container_image(
            VALID_IMAGE_REF,
            "mysql_rest",
            runner=LocalFixtureProbeRunner(
                ddl_path=pg_ddl,
                openapi_spec=SAMPLE_OPENAPI,
            ),
        )
    assert mm_exc.value.code == "runtime_unsupported"
    assert "Postgres-specific" in mm_exc.value.detail

    # Explicit sqlite_rest against Postgres DDL must also fail loudly.
    with pytest.raises(ContainerImageError) as sq_exc:
        inspect_container_image(
            VALID_IMAGE_REF,
            "sqlite_rest",
            runner=LocalFixtureProbeRunner(
                ddl_path=pg_ddl,
                openapi_spec=SAMPLE_OPENAPI,
            ),
        )
    assert sq_exc.value.code == "runtime_unsupported"
    assert "expects SQLite schema" in sq_exc.value.detail


def test_pr4_supplied_openapi_rejects_yaml_alias_bomb_and_deep_nesting(
    tmp_path: Path,
) -> None:
    """PR 4 security: YAML alias bombs and deeply nested JSON fail fast in sandboxed parser."""
    db_path = _create_sample_sqlite_db(tmp_path / "bomb.sqlite")
    # Classic billion-laughs YAML alias bomb (~366 bytes, expands to >10^9 items if allowed).
    yaml_bomb = (
        "a: &a [x, x, x, x, x, x, x, x, x]\n"
        "b: &b [*a, *a, *a, *a, *a, *a, *a, *a, *a]\n"
        "c: &c [*b, *b, *b, *b, *b, *b, *b, *b, *b]\n"
        "d: &d [*c, *c, *c, *c, *c, *c, *c, *c, *c]\n"
        "e: &e [*d, *d, *d, *d, *d, *d, *d, *d, *d]\n"
        "f: &f [*e, *e, *e, *e, *e, *e, *e, *e, *e]\n"
        "g: &g [*f, *f, *f, *f, *f, *f, *f, *f, *f]\n"
        "h: &h [*g, *g, *g, *g, *g, *g, *g, *g, *g]\n"
        "i: [*h, *h, *h, *h, *h, *h, *h, *h, *h]\n"
    )
    t0 = time.monotonic()
    with pytest.raises(ContainerImageError) as bomb_exc:
        inspect_container_image(
            VALID_IMAGE_REF,
            "auto",
            runner=LocalFixtureProbeRunner(sqlite_path=db_path),
            supplied_openapi_spec=yaml_bomb,
        )
    elapsed = time.monotonic() - t0
    assert bomb_exc.value.code == "openapi_parse_failed"
    assert elapsed < 3.0

    # Deeply nested JSON string (exceeds _MAX_STRIP_DEPTH=64).
    deep_json = '{"a":' * 120 + "1" + "}" * 120
    with pytest.raises(ContainerImageError) as deep_str_exc:
        inspect_container_image(
            VALID_IMAGE_REF,
            "auto",
            runner=LocalFixtureProbeRunner(sqlite_path=db_path),
            supplied_openapi_spec=deep_json,
        )
    assert deep_str_exc.value.code == "openapi_parse_failed"

    # Deeply nested Python dict passed directly.
    deep_dict: dict[str, Any] = {"leaf": 1}
    for _ in range(120):
        deep_dict = {"nested": deep_dict}
    with pytest.raises(ContainerImageError) as deep_dict_exc:
        inspect_container_image(
            VALID_IMAGE_REF,
            "auto",
            runner=LocalFixtureProbeRunner(sqlite_path=db_path),
            supplied_openapi_spec=deep_dict,
        )
    assert deep_dict_exc.value.code == "openapi_parse_failed"

    # Deeply nested MCP tools JSON string.
    deep_mcp = '[{"name":"t","inputSchema":' + '{"p":' * 100 + "1" + "}" * 100 + "}]"
    with pytest.raises(ContainerImageError) as deep_mcp_exc:
        inspect_container_image(
            VALID_IMAGE_REF,
            "auto",
            runner=LocalFixtureProbeRunner(sqlite_path=db_path),
            supplied_mcp_tools=deep_mcp,
        )
    assert deep_mcp_exc.value.code == "mcp_tools_parse_failed"


def test_pr4_supplied_surface_clears_image_tools_for_truthful_provenance(
    tmp_path: Path,
) -> None:
    """PR 4: supplying OpenAPI clears image MCP tools and vice versa so provenance is truthful."""
    db_path = _create_sample_sqlite_db(tmp_path / "truth.sqlite")
    image_mcp = [
        {
            "name": "image_secret_mcp_tool",
            "description": "Discovered inside the image",
            "inputSchema": {"type": "object", "properties": {}},
        }
    ]
    supplied_mcp = [
        {
            "name": "customer_supplied_mcp_tool",
            "description": "Provided explicitly by caller",
            "inputSchema": {"type": "object", "properties": {}},
        }
    ]

    # Case 1: Image has MCP tools, customer supplies OpenAPI -> auto picks REST, 0 image MCP tools.
    insp_rest = inspect_container_image(
        VALID_IMAGE_REF,
        "auto",
        runner=LocalFixtureProbeRunner(sqlite_path=db_path, mcp_tools=image_mcp),
        supplied_openapi_spec=SAMPLE_OPENAPI,
    )
    assert insp_rest.runtime == ContainerRuntime.SQLITE_REST
    assert insp_rest.artifact_sources == {"tables": "image", "tools": "supplied"}
    rest_tool_names = {t.name for t in insp_rest.tool_definitions}
    assert "image_secret_mcp_tool" not in rest_tool_names
    assert rest_tool_names

    # Case 2: Image has OpenAPI spec, customer supplies MCP tools -> auto picks MCP, 0 image REST tools.
    insp_mcp = inspect_container_image(
        VALID_IMAGE_REF,
        "auto",
        runner=LocalFixtureProbeRunner(sqlite_path=db_path, openapi_spec=SAMPLE_OPENAPI),
        supplied_mcp_tools=supplied_mcp,
    )
    assert insp_mcp.runtime == ContainerRuntime.SQLITE_MCP
    assert insp_mcp.artifact_sources == {"tables": "image", "tools": "supplied"}
    mcp_tool_names = {t.name for t in insp_mcp.tool_definitions}
    assert mcp_tool_names == {"customer_supplied_mcp_tool"}


def test_pr4_supplied_large_yaml_spec_near_size_cap_parses_fast(
    tmp_path: Path,
) -> None:
    """PR 4: a valid ~4.5 MiB YAML OpenAPI spec near the 5 MiB cap parses cleanly without timeout."""
    from fi.alk.harness.container_image.probe import _parse_supplied_openapi

    lines = [
        "openapi: 3.0.3",
        "info:",
        "  title: Large Enterprise API",
        "  version: 1.0.0",
        "paths:",
    ]
    for i in range(23000):
        lines.append(f"  /resources/{i}:")
        lines.append("    get:")
        lines.append(f"      operationId: get_resource_{i}")
        lines.append(
            f"      summary: Retrieve resource {i} metadata with realistic description length"
        )
        lines.append("      responses:")
        lines.append('        "200":')
        lines.append("          description: OK")
    big_yaml = "\n".join(lines) + "\n"
    size_bytes = len(big_yaml.encode("utf-8"))
    assert 4_400_000 <= size_bytes <= 5 * 1024 * 1024

    parsed = _parse_supplied_openapi(big_yaml)
    assert parsed["openapi"] == "3.0.3"
    assert len(parsed["paths"]) == 23000


def test_pr4_supplied_artifacts_bypass_broken_image_openapi_and_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR 4: supplied OpenAPI/schema bypass broken or anchored files inside the image."""
    from fi.alk.harness.container_image import probe as probe_mod
    from fi.alk.harness.container_image import sqlite_introspect

    # Image directory has an anchored openapi.yaml (valid YAML, refused by alias guard)
    # and a broken schema.sql + malformed mcp_tools.json.
    img_app = tmp_path / "img_export" / "app"
    img_app.mkdir(parents=True)
    (img_app / "openapi.yaml").write_text(
        "openapi: 3.0.3\n"
        "x-common: &common\n"
        "  description: shared\n"
        "paths:\n"
        "  /orders:\n"
        "    get:\n"
        "      responses:\n"
        '        "200": *common\n',
        encoding="utf-8",
    )
    (img_app / "mcp_tools.json").write_text("{not valid json", encoding="utf-8")
    (img_app / "schema.sql").write_text("SELECT 1; -- no CREATE TABLE\n", encoding="utf-8")

    # Without skip flags, probe_filesystem reports errors for anchored YAML & bad MCP JSON.
    broken = sqlite_introspect.probe_filesystem(
        {"search_roots": [str(img_app)], "runtime": "auto"}
    )
    assert any(item["code"] == "openapi_parse_failed" for item in broken["error_items"])
    assert any(item["code"] == "mcp_tools_parse_failed" for item in broken["error_items"])

    # With skip_openapi + skip_mcp + skip_schema, probe_filesystem succeeds with 0 errors.
    skipped = sqlite_introspect.probe_filesystem(
        {
            "search_roots": [str(img_app)],
            "runtime": "auto",
            "skip_schema": True,
            "skip_openapi": True,
            "skip_mcp": True,
        }
    )
    assert skipped["errors"] == []
    assert skipped["error_items"] == []

    # End-to-end through inspect_container_image + DockerImageProbeRunner:
    # verify skip flags propagate so an image with an anchored openapi.yaml & broken SQL succeeds
    # when the caller supplies replacement openapi_spec and schema_sql.
    captured_configs: list[dict[str, Any]] = []

    def _fake_pull_and_verify(
        self: DockerImageProbeRunner, validated_ref: str
    ) -> tuple[str, str | None]:
        return f"sha256:{VALID_DIGEST}", None

    def _fake_inspect_config(
        self: DockerImageProbeRunner, validated_ref: str
    ) -> tuple[str | None, str | None]:
        return "/app", None

    def _fake_copy_target(
        self: DockerImageProbeRunner,
        container_name: str,
        cp_source: str,
        image_root: str,
        export_dir: Path,
        **kwargs: Any,
    ) -> None:
        if cp_source == "/app":
            dest = export_dir / "app"
            dest.mkdir(parents=True, exist_ok=True)
            for fname in ("openapi.yaml", "mcp_tools.json", "schema.sql"):
                (dest / fname).write_text(
                    (img_app / fname).read_text(encoding="utf-8"), encoding="utf-8"
                )

    real_run_capped = probe_mod._run_capped_subprocess

    def _fake_run_capped(cmd: Sequence[str], **kwargs: Any) -> tuple[int, str, str]:
        if cmd[:2] == ["docker", "create"]:
            return 0, "fake-ctr-id\n", ""
        if len(cmd) >= 5 and cmd[1] == "-I" and cmd[2] == "-c":
            if cmd[3] == probe_mod._INTROSPECT_SOURCE:
                captured_configs.append(json.loads(cmd[4]))
        return real_run_capped(cmd, **kwargs)

    monkeypatch.setattr(
        DockerImageProbeRunner, "_pull_and_verify_digest", _fake_pull_and_verify
    )
    monkeypatch.setattr(
        DockerImageProbeRunner, "_inspect_image_config", _fake_inspect_config
    )
    monkeypatch.setattr(
        DockerImageProbeRunner, "_copy_target_into_export", _fake_copy_target
    )
    monkeypatch.setattr(probe_mod, "_force_remove_container", lambda _name: None)
    monkeypatch.setattr(probe_mod, "_run_capped_subprocess", _fake_run_capped)

    insp = inspect_container_image(
        VALID_IMAGE_REF,
        "auto",
        runner=DockerImageProbeRunner(pull=False),
        supplied_openapi_spec=SAMPLE_OPENAPI,
        supplied_schema_sql=(
            "CREATE TABLE invoices (id SERIAL PRIMARY KEY, total INTEGER NOT NULL);\n"
        ),
    )
    assert insp.runtime == ContainerRuntime.POSTGRES_REST
    assert insp.artifact_sources == {"tables": "supplied", "tools": "supplied"}
    assert [t.name for t in insp.source_model.tables] == ["invoices"]
    assert captured_configs and captured_configs[0].get("skip_schema") is True
    assert captured_configs[0].get("skip_openapi") is True
    assert captured_configs[0].get("skip_mcp") is True
