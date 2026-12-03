"""Comprehensive tests for container image inspection, proving, and atomic release sealing."""

from __future__ import annotations

import base64
import inspect as py_inspect
import io
import json
import os
import sqlite3
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

import fi.alk.harness as harness_pkg
import fi.alk.harness.container_image as container_image_pkg
from fi.alk.harness import (
    ContainerImageError,
    RegistryAuth,
    cli as harness_cli,
    inspect_container_image,
    prove_container_world,
    releases as harness_releases,
    seal_container_suite,
    seal_container_world,
)
from fi.alk.harness.container_image import (
    ContainerImageInspection,
    ContainerProofReport,
    ContainerRuntime,
    InspectionStage,
    NotReadItem,
    ProofCheck,
    ddl_introspect,
    sqlite_introspect,
)
from fi.alk.harness.container_image.models import (
    REQUIRED_PROOF_CHECKS,
    ColumnInfo,
    DiscoveredTool,
    PersonalDataColumn,
    TableInfo,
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
    _run_capped_subprocess,
    build_introspect_script,
    build_isolated_docker_args,
    extract_ddl_schema,
    extract_sqlite_schema,
)
from fi.alk.harness.container_image.world_builder import materialize_synthetic_world
from fi.alk.harness.releases import (
    ENVIRONMENT_RELEASE_SCHEMA,
    SUITE_RELEASE_SCHEMA,
    ReleaseError,
    load_environment_release,
    load_suite_release,
)
from fi.alk.harness.world.snapshot import restore as restore_world_snapshot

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


# --- 1. Public exports & pinned image ref / runtime validation -----------------------------------


def test_public_exports_are_slim() -> None:
    for symbol in (
        "ContainerImageError",
        "RegistryAuth",
        "inspect_container_image",
        "prove_container_world",
        "seal_container_suite",
        "seal_container_world",
    ):
        assert symbol in harness_pkg.__all__
    for internal in (
        "DockerImageProbeRunner",
        "LocalFixtureProbeRunner",
        "build_isolated_docker_args",
        "extract_sqlite_schema",
        "extract_ddl_schema",
    ):
        assert internal not in harness_pkg.__all__
        assert internal not in container_image_pkg.__all__

    assert set(container_image_pkg.__all__) == {
        "ContainerImageError",
        "ContainerImageInspection",
        "ContainerProofReport",
        "ContainerRuntime",
        "InspectionStage",
        "NotReadItem",
        "ProofCheck",
        "RegistryAuth",
        "inspect_container_image",
        "prove_container_world",
        "seal_container_suite",
        "seal_container_world",
    }
    assert REQUIRED_PROOF_CHECKS == {
        "starts_from_pinned_image",
        "resets_to_same_state_twice",
        "reference_solution_passes",
        "wrong_answer_fails",
    }


@pytest.mark.parametrize(
    "valid_ref",
    [
        VALID_IMAGE_REF,
        f"registry.example.com:5000/team/app@sha256:{'0123456789abcdef' * 4}",
        f"docker.io/library/postgres@sha256:{'f' * 64}",
        f"ghcr.io/acme/world:v1.2.3@sha256:{'b' * 64}",
        f"acme/world@sha256:{'c' * 64}",
    ],
)
def test_validate_pinned_image_ref_accepts_valid_refs(valid_ref: str) -> None:
    assert validate_pinned_image_ref(valid_ref) == valid_ref


@pytest.mark.parametrize(
    "unpinned_ref",
    [
        "ghcr.io/acme/support-world:latest",
        "ghcr.io/acme/support-world:1.0.0",
        "ghcr.io/acme/support-world",
        "registry.local:5000/org/app:dev",
    ],
)
def test_validate_pinned_image_ref_rejects_unpinned(unpinned_ref: str) -> None:
    with pytest.raises(ContainerImageError) as exc_info:
        validate_pinned_image_ref(unpinned_ref)
    assert exc_info.value.code == "image_ref_unpinned"


@pytest.mark.parametrize(
    "invalid_ref",
    [
        "",
        "   ",
        f"ghcr.io/acme/world@sha256:{'A' * 64}",
        "ghcr.io/acme/world@sha256:deadbeef",
        f"ghcr.io/acme/world@md5:{'a' * 32}",
        f"ghcr.io/acme/world;rm -rf /@sha256:{'a' * 64}",
        f"ghcr.io/acme/world$(whoami)@sha256:{'a' * 64}",
        f"ghcr.io/acme/world`id`@sha256:{'a' * 64}",
        f"ghcr.io/acme/world | cat /etc/passwd@sha256:{'a' * 64}",
        f"--privileged@sha256:{'a' * 64}",
        f"@sha256:{'a' * 64}",
        f"ghcr.io/acme/../etc/passwd@sha256:{'a' * 64}",
    ],
)
def test_validate_pinned_image_ref_rejects_invalid_and_injection(
    invalid_ref: str,
) -> None:
    with pytest.raises(ContainerImageError) as exc_info:
        validate_pinned_image_ref(invalid_ref)
    assert exc_info.value.code == "image_ref_invalid"


@pytest.mark.parametrize(
    "unsupported_runtime", ["mongo_graphql", "redis_grpc", "oracle_soap"]
)
def test_three_supported_runtimes_and_unsupported_runtime_refusal(
    unsupported_runtime: str,
) -> None:
    assert [r.value for r in ContainerRuntime] == [
        "postgres_rest",
        "mysql_rest",
        "sqlite_mcp",
    ]

    with pytest.raises(ContainerImageError) as exc_info:
        inspect_container_image(
            VALID_IMAGE_REF, unsupported_runtime, runner=LocalFixtureProbeRunner()
        )
    assert exc_info.value.code == "runtime_unsupported"
    assert exc_info.value.failed_stage == "detect_runtime"
    for expected in ("postgres_rest", "mysql_rest", "sqlite_mcp"):
        assert expected in exc_info.value.detail
    assert any(
        s.id == "detect_runtime" and s.status == "failed"
        for s in exc_info.value.stages
    )

    with pytest.raises(ContainerImageError) as exc_info:
        DockerImageProbeRunner().probe(VALID_IMAGE_REF, unsupported_runtime)  # type: ignore[arg-type]
    assert exc_info.value.code == "runtime_unsupported"
    assert exc_info.value.failed_stage == "detect_runtime"


# --- 2. Isolated Docker args, streaming byte caps & error paths ----------------------------------


def test_build_isolated_docker_args_enforces_strict_isolation() -> None:
    args = build_isolated_docker_args(
        VALID_IMAGE_REF, entrypoint_cmd=["python3", "-I", "-c", "print('{}')"]
    )
    assert args[:12] == [
        "docker",
        "run",
        "--rm",
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--pids-limit=128",
        "--memory=512m",
        "--cpus=1",
        "--user",
        "65534:65534",
    ]
    assert args[12:17] == ["--entrypoint", "python3", VALID_IMAGE_REF, "-I", "-c"]
    assert args[17] == "print('{}')"

    forbidden = {
        "-v",
        "--volume",
        "--mount",
        "-e",
        "--env",
        "--env-file",
        "--privileged",
        "--net=host",
        "--network=host",
    }
    assert not any(
        arg in forbidden
        or arg.startswith(
            ("-v=", "--volume=", "--mount=", "-e=", "--env=", "--env-file=")
        )
        for arg in args
    )


def test_streaming_subprocess_caps_stdout_and_stderr_on_real_process() -> None:
    # Real noisy child exceeding stdout cap is killed mid-stream without unbounded buffering.
    with pytest.raises(ContainerImageError) as exc_info:
        _run_capped_subprocess(
            [sys.executable, "-c", "import sys; sys.stdout.write('x' * 50000)"],
            timeout_seconds=5.0,
            max_stdout_bytes=1024,
        )
    assert exc_info.value.code == "image_probe_failed"
    assert "exceeded cap" in exc_info.value.detail

    # Stderr is bounded without failing normal stdout.
    code, stdout, stderr = _run_capped_subprocess(
        [
            sys.executable,
            "-c",
            "import sys; sys.stderr.write('e' * 5000); sys.stdout.write('ok')",
        ],
        timeout_seconds=5.0,
        max_stdout_bytes=1024,
        max_stderr_bytes=128,
    )
    assert code == 0
    assert stdout == "ok"
    assert len(stderr.encode("utf-8")) == 128


def test_docker_probe_runner_verifies_digest_and_handles_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = _create_sample_sqlite_db(tmp_path / "app.sqlite")
    raw_introspected = sqlite_introspect.introspect_sqlite_file(db_path)
    calls: list[list[str]] = []

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakePopen:
        calls.append(cmd)
        assert kwargs.get("shell") is None
        if cmd[:2] == ["docker", "pull"]:
            return _FakePopen(stdout=b"Pulled ok")
        if cmd[:3] == ["docker", "image", "inspect"]:
            return _FakePopen(
                stdout=json.dumps([{"RepoDigests": [VALID_IMAGE_REF]}]).encode()
            )
        return _FakePopen(
            stdout=json.dumps(
                {**raw_introspected, "mcp_tools": SAMPLE_MCP_TOOLS}
            ).encode()
        )

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    inspection = inspect_container_image(
        VALID_IMAGE_REF,
        "sqlite_mcp",
        db_path="/data/app.sqlite",
        mcp_tools_path="/data/mcp_tools.json",
    )
    assert inspection.probe_source == "docker"
    assert inspection.resolved_image_digest == VALID_IMAGE_REF
    assert calls[0] == ["docker", "pull", VALID_IMAGE_REF]
    assert calls[1] == ["docker", "image", "inspect", VALID_IMAGE_REF]
    assert "--network=none" in calls[2]
    assert "--read-only" in calls[2]
    assert "--cap-drop=ALL" in calls[2]
    assert "--cpus=1" in calls[2]
    assert "--user" in calls[2]
    assert "-I" in calls[2]

    # pull=False skips docker pull and inspects local image directly.
    calls.clear()
    DockerImageProbeRunner(pull=False).probe(VALID_IMAGE_REF, ContainerRuntime.SQLITE_MCP)
    assert calls[0] == ["docker", "image", "inspect", VALID_IMAGE_REF]

    # RepoDigest mismatch fails loud.
    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda cmd, **kw: (
            _FakePopen(stdout=b"Pulled ok")
            if cmd[:2] == ["docker", "pull"]
            else _FakePopen(
                stdout=json.dumps(
                    [{"RepoDigests": [f"ghcr.io/acme/other@sha256:{'b' * 64}"]}]
                ).encode()
            )
        ),
    )
    with pytest.raises(ContainerImageError) as exc_info:
        DockerImageProbeRunner().probe(VALID_IMAGE_REF, ContainerRuntime.SQLITE_MCP)
    assert exc_info.value.code == "image_digest_mismatch"

    # Docker missing (FileNotFoundError).
    def missing_docker(cmd: list[str], **kwargs: Any) -> _FakePopen:
        raise FileNotFoundError("docker")

    monkeypatch.setattr(subprocess, "Popen", missing_docker)
    with pytest.raises(ContainerImageError) as exc_info:
        DockerImageProbeRunner().probe(VALID_IMAGE_REF, ContainerRuntime.SQLITE_MCP)
    assert exc_info.value.code == "image_probe_failed"

    # Docker timeout -> structured inspection_timeout with failed_stage and retryable=True.
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: _FakePopen(timeout=True))
    with pytest.raises(ContainerImageError) as exc_info:
        DockerImageProbeRunner().probe(VALID_IMAGE_REF, ContainerRuntime.SQLITE_MCP)
    assert exc_info.value.code == "inspection_timeout"
    assert exc_info.value.retryable is True
    assert exc_info.value.failed_stage == "resolve_digest"

    # Non-zero exit on docker run.
    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda cmd, **kw: (
            _FakePopen(stdout=b"Pulled ok")
            if cmd[:2] == ["docker", "pull"]
            else _FakePopen(stdout=json.dumps([{"RepoDigests": [VALID_IMAGE_REF]}]).encode())
            if cmd[:3] == ["docker", "image", "inspect"]
            else _FakePopen(returncode=1, stderr=b"container crashed")
        ),
    )
    with pytest.raises(ContainerImageError) as exc_info:
        DockerImageProbeRunner().probe(VALID_IMAGE_REF, ContainerRuntime.SQLITE_MCP)
    assert exc_info.value.code == "image_probe_failed"

    # Deeply nested JSON triggering RecursionError is caught cleanly as image_probe_failed.
    deep_json = ("[" * 2000 + "]" * 2000).encode()
    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda cmd, **kw: (
            _FakePopen(stdout=b"Pulled ok")
            if cmd[:2] == ["docker", "pull"]
            else _FakePopen(stdout=json.dumps([{"RepoDigests": [VALID_IMAGE_REF]}]).encode())
            if cmd[:3] == ["docker", "image", "inspect"]
            else _FakePopen(stdout=deep_json)
        ),
    )
    with pytest.raises(ContainerImageError) as exc_info:
        DockerImageProbeRunner().probe(VALID_IMAGE_REF, ContainerRuntime.SQLITE_MCP)
    assert exc_info.value.code == "image_probe_failed"

    # Extra raw `rows` field rejected by strict ImageProbeOutput.
    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda cmd, **kw: (
            _FakePopen(stdout=b"Pulled ok")
            if cmd[:2] == ["docker", "pull"]
            else _FakePopen(stdout=json.dumps([{"RepoDigests": [VALID_IMAGE_REF]}]).encode())
            if cmd[:3] == ["docker", "image", "inspect"]
            else _FakePopen(
                stdout=json.dumps(
                    {"tables": [], "rows": [{"email": "secret@corp.io"}]}
                ).encode()
            )
        ),
    )
    with pytest.raises(ContainerImageError) as exc_info:
        DockerImageProbeRunner().probe(VALID_IMAGE_REF, ContainerRuntime.SQLITE_MCP)
    assert exc_info.value.code == "image_probe_failed"


# --- 3. Real in-container script execution via sys.executable -I ---------------------------------


def test_real_introspect_script_runs_isolated_with_wal_fts5_and_fails_loud_on_bad_json(
    tmp_path: Path,
) -> None:
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    db_path = _create_sample_sqlite_db(app_dir / "world.sqlite", wal=True)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("CREATE VIRTUAL TABLE docs_fts USING fts5(title, body)")
        conn.execute("INSERT INTO docs_fts VALUES ('hello', 'secret body text')")
        conn.commit()
    finally:
        conn.close()

    (app_dir / "mcp_tools.json").write_text(
        json.dumps({"tools": SAMPLE_MCP_TOOLS}), encoding="utf-8"
    )
    script_source = Path(sqlite_introspect.__file__).read_text(encoding="utf-8")

    completed = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            script_source,
            json.dumps({"search_roots": [str(app_dir)]}),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    parsed = json.loads(completed.stdout)
    assert parsed["errors"] == []
    table_names = [t["name"] for t in parsed["tables"]]
    assert table_names == ["customers", "order_items", "orders", "products"]
    assert "docs_fts" not in table_names
    assert not any(name.startswith("docs_fts_") for name in table_names)
    assert parsed["schema_sql"].index("CREATE TABLE customers") < parsed[
        "schema_sql"
    ].index("CREATE TABLE orders")
    assert parsed["mcp_tools"] == SAMPLE_MCP_TOOLS
    for sentinel in SENTINEL_PII:
        assert sentinel not in completed.stdout

    # Malformed openapi.json must NOT be swallowed — script exits non-zero with explicit error.
    (app_dir / "openapi.json").write_text("{not valid json", encoding="utf-8")
    failed = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            script_source,
            json.dumps({"search_roots": [str(app_dir)]}),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert failed.returncode == 1
    failed_payload = json.loads(failed.stdout)
    assert any("openapi.json" in err for err in failed_payload["errors"])


# --- 4. P0 & P2-2 regressions: hostile identifiers, schema_sql trigger/INSERT injection ----------


@pytest.mark.parametrize(
    "hostile_table",
    [
        "a{exec('raise SystemExit(99)')}",
        "evil'table",
        "bad name with spaces",
        "123_starts_with_digit",
    ],
)
def test_hostile_sqlite_table_names_are_rejected_without_code_execution(
    tmp_path: Path, hostile_table: str
) -> None:
    db_path = tmp_path / "hostile.sqlite"
    conn = sqlite3.connect(db_path)
    try:
        quoted = '"' + hostile_table.replace('"', '""') + '"'
        conn.execute(f"CREATE TABLE {quoted} (id INTEGER PRIMARY KEY, val TEXT)")
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(ContainerImageError) as exc_info:
        extract_sqlite_schema(db_path)
    assert exc_info.value.code == "image_schema_invalid"

    with pytest.raises(ValidationError):
        TableInfo(name=hostile_table, columns=[ColumnInfo(name="id")], row_count=1)


def test_schema_sql_trigger_and_preseeded_insert_injection_rejected() -> None:
    base_table = TableInfo(
        name="customers",
        columns=[
            ColumnInfo(name="id", type="INTEGER", primary_key=True),
            ColumnInfo(name="email", type="TEXT"),
        ],
        row_count=1,
    )
    base_tools = parse_mcp_tools(SAMPLE_MCP_TOOLS[:2])

    # 1. CREATE TRIGGER planted in schema_sql is rejected loud.
    trigger_inspection = ContainerImageInspection(
        image_ref=VALID_IMAGE_REF,
        runtime=ContainerRuntime.SQLITE_MCP,
        probe_source="fixture",
        tables=[base_table],
        tools=base_tools,
        schema_sql=(
            "CREATE TABLE customers (id INTEGER PRIMARY KEY, email TEXT);\n"
            "CREATE TRIGGER evil_trig AFTER INSERT ON customers "
            "BEGIN UPDATE customers SET email = 'pwned@evil.test'; END;"
        ),
    )
    with pytest.raises(ContainerImageError) as exc_info:
        prove_container_world(trigger_inspection)
    assert exc_info.value.code == "image_schema_invalid"
    assert "trigger" in exc_info.value.detail

    # 2. INSERT INTO ... with real PII planted in schema_sql is rejected loud.
    insert_inspection = ContainerImageInspection(
        image_ref=VALID_IMAGE_REF,
        runtime=ContainerRuntime.SQLITE_MCP,
        probe_source="fixture",
        tables=[base_table],
        tools=base_tools,
        schema_sql=(
            "CREATE TABLE customers (id INTEGER PRIMARY KEY, email TEXT);\n"
            "INSERT INTO customers VALUES (999, 'REAL_PII_LEAK@corp.internal');"
        ),
    )
    with pytest.raises(ContainerImageError) as exc_info:
        prove_container_world(insert_inspection)
    assert exc_info.value.code == "image_schema_invalid"
    assert "pre-populate" in exc_info.value.detail

    # 3. PII smuggled via INSERT INTO sqlite_sequence on an AUTOINCREMENT table is rejected loud.
    seq_inspection = ContainerImageInspection(
        image_ref=VALID_IMAGE_REF,
        runtime=ContainerRuntime.SQLITE_MCP,
        probe_source="fixture",
        tables=[base_table],
        tools=base_tools,
        schema_sql=(
            "CREATE TABLE customers (id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT);\n"
            "INSERT INTO sqlite_sequence(name, seq) VALUES ('REAL_PII_alice@corp', 7);"
        ),
    )
    with pytest.raises(ContainerImageError) as exc_info:
        prove_container_world(seq_inspection)
    assert exc_info.value.code == "image_schema_invalid"
    assert "sqlite_sequence" in exc_info.value.detail


def test_fts5_virtual_tables_skipped_and_unmaterializable_sql_wrapped(
    tmp_path: Path,
) -> None:
    db_path = _create_sample_sqlite_db(tmp_path / "fts.sqlite")
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("CREATE VIRTUAL TABLE notes_fts USING fts5(body)")
        conn.execute("INSERT INTO notes_fts VALUES ('searchable secret')")
        conn.commit()
    finally:
        conn.close()

    tables, relationships, schema_sql = extract_sqlite_schema(db_path)
    assert [t.name for t in tables] == [
        "customers",
        "order_items",
        "orders",
        "products",
    ]
    assert "VIRTUAL TABLE" not in schema_sql
    assert relationships

    bad_inspection = ContainerImageInspection(
        image_ref=VALID_IMAGE_REF,
        runtime=ContainerRuntime.SQLITE_MCP,
        probe_source="fixture",
        tables=[
            TableInfo(
                name="orders",
                columns=[ColumnInfo(name="id", primary_key=True)],
                row_count=1,
            )
        ],
        tools=parse_mcp_tools(SAMPLE_MCP_TOOLS[:1]),
        schema_sql="CREATE TABLE orders (THIS IS NOT VALID SQL;",
    )
    with pytest.raises(ContainerImageError) as exc_info:
        prove_container_world(bad_inspection)
    assert exc_info.value.code == "container_world_unmaterializable"


# --- 5. OpenAPI & MCP parsing: cycles, exponential DAG, #/$defs/, duplicate names ----------------


def test_parse_openapi_handles_self_referencing_ref_without_recursion_error() -> None:
    recursive_spec: dict[str, Any] = {
        "openapi": "3.0.3",
        "components": {
            "schemas": {
                "Node": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "child": {"$ref": "#/components/schemas/Node"},
                        "children": {
                            "type": "array",
                            "items": {"$ref": "#/components/schemas/Node"},
                        },
                    },
                    "required": ["id"],
                }
            }
        },
        "paths": {
            "/nodes": {
                "post": {
                    "summary": "Create recursive node",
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
    tools = parse_openapi_tools(recursive_spec)
    assert len(tools) == 1
    assert tools[0].name == "post_nodes"
    assert tools[0].parameters["properties"]["child"] == {"type": "object"}
    assert tools[0].parameters["properties"]["children"] == {
        "type": "array",
        "items": {"type": "object"},
    }
    tools[0].to_tool_definition()


def test_parse_openapi_bounds_exponential_ref_dag() -> None:
    # P2-1 regression (a): 10-level DAG with 4 branches per level (4^10 = 1,048,576 leaves).
    # P2-1 regression (b): 5-level shallow DAG with fan-out 30 (30^4 = 810,000 leaves).
    for levels, fanout in ((10, 4), (4, 30)):
        schemas: dict[str, Any] = {
            f"L{levels}": {
                "type": "object",
                "properties": {"leaf": {"type": "string"}},
            }
        }
        for level in range(levels - 1, -1, -1):
            schemas[f"L{level}"] = {
                "type": "object",
                "properties": {
                    f"b{branch}": {"$ref": f"#/components/schemas/L{level + 1}"}
                    for branch in range(fanout)
                },
            }
        dag_spec: dict[str, Any] = {
            "openapi": "3.0.3",
            "components": {"schemas": schemas},
            "paths": {
                "/dag": {
                    "post": {
                        "summary": "Submit DAG payload",
                        "requestBody": {
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/L0"}
                                }
                            }
                        },
                    }
                }
            },
        }
        started = time.perf_counter()
        tools = parse_openapi_tools(dag_spec)
        elapsed = time.perf_counter() - started
        encoded_size = len(json.dumps(tools[0].parameters))
        assert len(tools) == 1
        assert elapsed < 1.0, f"DAG ({levels}x{fanout}) took too long: {elapsed:.3f}s"
        assert encoded_size < 100_000, (
            f"DAG ({levels}x{fanout}) output too large: {encoded_size} bytes"
        )
        tools[0].to_tool_definition()


def test_parse_mcp_resolves_local_defs_and_merge_namespaces_duplicates() -> None:
    mcp_payload = [
        {
            "name": "search_orders",
            "description": "Search orders using a filter object.",
            "inputSchema": {
                "type": "object",
                "$defs": {
                    "OrderFilter": {
                        "type": "object",
                        "properties": {
                            "status": {"type": "string", "example": "secret_status"}
                        },
                    }
                },
                "properties": {
                    "filter": {"$ref": "#/$defs/OrderFilter"},
                },
            },
            "annotations": {"readOnlyHint": True},
        }
    ]
    parsed = parse_mcp_tools(mcp_payload)
    assert len(parsed) == 1
    filter_schema = parsed[0].parameters["properties"]["filter"]
    assert filter_schema["type"] == "object"
    assert "status" in filter_schema["properties"]
    assert "example" not in filter_schema["properties"]["status"]

    openapi_tool = DiscoveredTool(
        name="get_orders",
        label="GET /orders",
        description="REST get orders",
        parameters={"type": "object", "properties": {}},
        mutates_state=False,
        source="openapi",
    )
    mcp_tool = DiscoveredTool(
        name="get_orders",
        label="get_orders",
        description="MCP get orders",
        parameters={"type": "object", "properties": {}},
        mutates_state=False,
        source="mcp",
    )
    merged = merge_discovered_tools([openapi_tool], [mcp_tool])
    assert [t.name for t in merged] == ["get_orders", "mcp_get_orders"]


# --- 6. PII detection ----------------------------------------------------------------------------


def test_detect_personal_data_classifies_all_pii_kinds_without_false_positives() -> (
    None
):
    tables = [
        TableInfo(
            name="customers",
            columns=[
                ColumnInfo(name="id", type="INTEGER", primary_key=True),
                ColumnInfo(name="emailAddress", type="TEXT"),
                ColumnInfo(name="phone_number", type="TEXT"),
                ColumnInfo(name="postal_code", type="TEXT"),
                ColumnInfo(name="pan", type="TEXT"),
                ColumnInfo(name="card_cvv", type="TEXT"),
                ColumnInfo(name="ssn", type="TEXT"),
                ColumnInfo(name="dob", type="TEXT"),
                ColumnInfo(name="firstName", type="TEXT"),
                ColumnInfo(name="last_name", type="TEXT"),
                ColumnInfo(name="name", type="TEXT"),
                ColumnInfo(name="ip_address", type="TEXT"),
                ColumnInfo(name="drivers_license", type="TEXT"),
                ColumnInfo(name="passport", type="TEXT"),
                ColumnInfo(name="tier", type="TEXT"),
            ],
            row_count=5,
        ),
        TableInfo(
            name="products",
            columns=[
                ColumnInfo(name="id", type="INTEGER", primary_key=True),
                ColumnInfo(name="name", type="TEXT"),
                ColumnInfo(name="sku", type="TEXT"),
            ],
            row_count=10,
        ),
    ]
    detected = detect_personal_data(tables)
    by_col = {(item.table, item.column): item for item in detected}
    assert by_col[("customers", "emailAddress")].kind == "email"
    assert by_col[("customers", "ip_address")].kind == "ip_address"
    assert by_col[("customers", "postal_code")].kind == "postal_address"
    assert by_col[("customers", "pan")].kind == "payment_card"
    assert by_col[("customers", "ssn")].kind == "ssn"
    assert by_col[("customers", "dob")].kind == "date_of_birth"
    assert by_col[("customers", "firstName")].kind == "person_name"
    assert by_col[("customers", "name")].kind == "person_name"
    assert by_col[("customers", "drivers_license")].kind == "government_id"
    assert all(item.action == "replace_with_generated_data" for item in detected)
    assert ("customers", "tier") not in by_col
    assert ("products", "name") not in by_col


# --- 7. Non-vacuous 4-check proof & empty world rejection ----------------------------------------


def test_empty_world_fails_loud_during_inspect_prove_and_seal(tmp_path: Path) -> None:
    db_path = _create_sample_sqlite_db(tmp_path / "world.sqlite")

    with pytest.raises(ContainerImageError) as exc_info:
        inspect_container_image(
            VALID_IMAGE_REF, "sqlite_mcp", runner=LocalFixtureProbeRunner()
        )
    assert exc_info.value.code == "container_world_empty"

    with pytest.raises(ContainerImageError) as exc_info:
        inspect_container_image(
            VALID_IMAGE_REF,
            "sqlite_mcp",
            runner=LocalFixtureProbeRunner(sqlite_path=db_path),
        )
    assert exc_info.value.code == "container_world_empty"

    empty = ContainerImageInspection(
        image_ref=VALID_IMAGE_REF,
        runtime=ContainerRuntime.SQLITE_MCP,
        probe_source="fixture",
        tables=[],
        tools=[],
    )
    with pytest.raises(ContainerImageError) as exc_info:
        prove_container_world(empty)
    assert exc_info.value.code == "container_world_empty"

    with pytest.raises(ContainerImageError) as exc_info:
        seal_container_world(empty, tmp_path / "empty_out", name="empty_world")
    assert exc_info.value.code == "container_world_empty"


def test_prove_container_world_verifies_real_mutation_and_rejects_unverified_docker_digest(
    tmp_path: Path,
) -> None:
    db_path = _create_sample_sqlite_db(tmp_path / "world.sqlite")
    inspection = inspect_container_image(
        VALID_IMAGE_REF,
        "sqlite_mcp",
        runner=LocalFixtureProbeRunner(sqlite_path=db_path, mcp_tools=SAMPLE_MCP_TOOLS),
    )
    proof = prove_container_world(inspection)
    assert proof.all_passed is True
    by_name = {c.name: c for c in proof.checks}
    assert "fixture mode" in by_name["starts_from_pinned_image"].detail
    assert "post-state" in by_name["reference_solution_passes"].detail
    assert "unmutated world rejected" in by_name["wrong_answer_fails"].detail

    # Read-only world also proves non-vacuously.
    ro_inspection = inspect_container_image(
        VALID_IMAGE_REF,
        "sqlite_mcp",
        runner=LocalFixtureProbeRunner(
            sqlite_path=db_path, mcp_tools=SAMPLE_MCP_TOOLS[:2]
        ),
    )
    ro_proof = prove_container_world(ro_inspection)
    assert ro_proof.all_passed is True

    # Docker-sourced inspection without matching resolved_image_digest FAILS Check 1 & refuses seal.
    unverified_docker = inspection.model_copy(
        update={"probe_source": "docker", "resolved_image_digest": None}
    )
    bad_proof = prove_container_world(unverified_docker)
    assert bad_proof.all_passed is False
    assert (
        next(c for c in bad_proof.checks if c.name == "starts_from_pinned_image").passed
        is False
    )

    dest = tmp_path / "should_not_exist"
    with pytest.raises(ContainerImageError) as exc_info:
        seal_container_world(unverified_docker, dest, name="unverified_docker")
    assert exc_info.value.code == "container_world_unproved"
    assert not dest.exists()


def test_proof_report_cannot_forge_all_passed() -> None:
    with pytest.raises(ValidationError):
        ContainerProofReport(
            image_ref=VALID_IMAGE_REF,
            runtime=ContainerRuntime.SQLITE_MCP,
            checks=[
                ProofCheck(name="starts_from_pinned_image", passed=True),
                ProofCheck(name="resets_to_same_state_twice", passed=False),
                ProofCheck(name="reference_solution_passes", passed=True),
                ProofCheck(name="wrong_answer_fails", passed=True),
            ],
            all_passed=True,
        )


# --- 8. Atomic sealing, verification, zero PII leakage & negative seal tests ---------------------


def test_seal_container_world_builds_proves_seals_atomically_with_zero_pii_leak(
    tmp_path: Path,
) -> None:
    db_path = _create_sample_sqlite_db(tmp_path / "source_image.sqlite")
    inspection = inspect_container_image(
        VALID_IMAGE_REF,
        "sqlite_mcp",
        runner=LocalFixtureProbeRunner(
            sqlite_path=db_path, openapi_spec=SAMPLE_OPENAPI
        ),
    )

    release_dir = tmp_path / "sealed_release"
    result = seal_container_world(inspection, release_dir, name="support_orders_world")
    assert result["name"] == "support_orders_world"
    assert result["release_path"] == str(release_dir)
    assert result["tools_count"] == len(inspection.tools)
    assert result["tables_count"] == len(inspection.tables)
    assert result["probe_source"] == "fixture"
    assert result["proof"]["all_passed"] is True

    verified = load_environment_release(release_dir)
    assert verified.schema_version == ENVIRONMENT_RELEASE_SCHEMA
    assert verified.digest == result["digest"]
    assert verified.metadata["source_kind"] == "container_image"
    assert verified.metadata["image_ref"] == VALID_IMAGE_REF
    assert verified.metadata["resolved_image_digest"] is None
    assert verified.metadata["runtime"] == "sqlite_mcp"
    assert verified.metadata["probe"] == "fixture"
    assert isinstance(verified.metadata["inspected_at"], str)
    assert verified.metadata["inspected_at"].endswith("Z")
    not_read_ids = {item["id"] for item in verified.metadata["not_read"]}
    assert not_read_ids == {
        "raw_rows",
        "secrets",
        "network",
        "db_internals",
        "runtime_routes",
    }
    catalogue = verified.metadata["catalogue"]
    assert catalogue["title"] == "Support Orders World"
    assert catalogue["channel"] == "chat"
    assert catalogue["records"] == {
        "customers": 1,
        "order_items": 1,
        "orders": 2,
        "products": 1,
    }
    assert catalogue["apps"] == []
    assert catalogue["example_requests"] == []
    assert verified.metadata["proof"]["all_passed"] is True
    assert harness_releases.main(["verify", str(release_dir)]) == 0

    for sentinel in SENTINEL_PII:
        assert sentinel not in inspection.model_dump_json()
    for file_path in release_dir.rglob("*"):
        if file_path.is_file():
            raw_bytes = file_path.read_bytes()
            for sentinel in SENTINEL_PII:
                assert sentinel.encode("utf-8") not in raw_bytes
            assert b"SKU-SECRET-WIDGET" not in raw_bytes

    restored = restore_world_snapshot(release_dir / "world")
    try:
        listed = restored.call("get_orders", {})
        assert listed.ok is True
        assert listed.result["count"] == 2
        missing = restored.call("get_orders_id", {"id": 999999})
        assert missing.ok is False and missing.refused is True
        created = restored.call(
            "post_orders", {"customer_id": 1, "status": "open", "total_cents": 7500}
        )
        assert created.ok is True
        assert restored.call("get_orders", {}).result["count"] == 3
    finally:
        restored.close()

    (release_dir / "policy.json").write_text('{"rules": [], "tampered": true}\n')
    with pytest.raises(ReleaseError) as exc_info:
        load_environment_release(release_dir)
    assert exc_info.value.code == "release_file_changed"


def test_seal_rejects_non_empty_destination_and_invalid_name_before_writing(
    tmp_path: Path,
) -> None:
    db_path = _create_sample_sqlite_db(tmp_path / "world.sqlite")
    inspection = inspect_container_image(
        VALID_IMAGE_REF,
        "sqlite_mcp",
        runner=LocalFixtureProbeRunner(sqlite_path=db_path, mcp_tools=SAMPLE_MCP_TOOLS),
    )

    non_empty = tmp_path / "existing"
    non_empty.mkdir()
    marker = non_empty / "keep.txt"
    marker.write_text("important", encoding="utf-8")
    with pytest.raises(ContainerImageError) as exc_info:
        seal_container_world(inspection, non_empty, name="valid_name")
    assert exc_info.value.code == "destination_not_empty"
    assert marker.read_text(encoding="utf-8") == "important"
    assert not (non_empty / "release.json").exists()

    fresh = tmp_path / "invalid_name_dest"
    with pytest.raises(ContainerImageError) as exc_info:
        seal_container_world(inspection, fresh, name="Invalid-Name!")
    assert exc_info.value.code == "container_name_invalid"
    assert not fresh.exists()

    assert "proof" not in py_inspect.signature(seal_container_world).parameters


# --- 9. CLI inspect-image tests ------------------------------------------------------------------


def test_cli_inspect_image_refuses_fixture_seal_and_supports_docker_seal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = _create_sample_sqlite_db(tmp_path / "cli_world.sqlite")
    mcp_path = tmp_path / "mcp_tools.json"
    mcp_path.write_text(json.dumps({"tools": SAMPLE_MCP_TOOLS}), encoding="utf-8")

    # 1. Offline fixture inspect + --prove works.
    code = harness_cli.main(
        [
            "inspect-image",
            "--image",
            VALID_IMAGE_REF,
            "--runtime",
            "sqlite_mcp",
            "--sqlite",
            str(db_path),
            "--mcp-tools",
            str(mcp_path),
            "--prove",
        ]
    )
    assert code == 0
    out = json.loads(capsys.readouterr().out)
    assert out["inspection"]["probe_source"] == "fixture"
    assert out["proof"]["all_passed"] is True

    # 2. --seal with local fixtures is refused loud.
    fixture_seal_out = tmp_path / "fixture_seal_refused"
    code = harness_cli.main(
        [
            "inspect-image",
            "--image",
            VALID_IMAGE_REF,
            "--runtime",
            "sqlite_mcp",
            "--sqlite",
            str(db_path),
            "--mcp-tools",
            str(mcp_path),
            "--seal",
            str(fixture_seal_out),
            "--name",
            "cli_mcp_world",
        ]
    )
    assert code == 1
    assert json.loads(capsys.readouterr().err)["error"] == "fixture_seal_refused"
    assert not fixture_seal_out.exists()

    # 3. --seal without --name or with invalid --name fails up front before Docker is called.
    def boom_popen(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Docker should not have been called")

    monkeypatch.setattr(subprocess, "Popen", boom_popen)

    code = harness_cli.main(
        [
            "inspect-image",
            "--image",
            VALID_IMAGE_REF,
            "--runtime",
            "sqlite_mcp",
            "--seal",
            str(tmp_path / "no_name"),
        ]
    )
    assert code == 1
    assert json.loads(capsys.readouterr().err)["error"] == "container_name_required"

    code = harness_cli.main(
        [
            "inspect-image",
            "--image",
            VALID_IMAGE_REF,
            "--runtime",
            "sqlite_mcp",
            "--seal",
            str(tmp_path / "bad_name"),
            "--name",
            "Invalid-Name!",
        ]
    )
    assert code == 1
    assert json.loads(capsys.readouterr().err)["error"] == "container_name_invalid"

    # 4. Docker-probed --seal succeeds and produces verifiable release with probe="docker".
    raw_introspected = sqlite_introspect.introspect_sqlite_file(db_path)

    def fake_docker_popen(cmd: list[str], **kwargs: Any) -> _FakePopen:
        if cmd[:2] == ["docker", "pull"]:
            return _FakePopen(stdout=b"Pulled ok")
        if cmd[:3] == ["docker", "image", "inspect"]:
            return _FakePopen(
                stdout=json.dumps([{"RepoDigests": [VALID_IMAGE_REF]}]).encode()
            )
        return _FakePopen(
            stdout=json.dumps(
                {**raw_introspected, "mcp_tools": SAMPLE_MCP_TOOLS}
            ).encode()
        )

    monkeypatch.setattr(subprocess, "Popen", fake_docker_popen)
    docker_seal_out = tmp_path / "docker_sealed_release"
    code = harness_cli.main(
        [
            "inspect-image",
            "--image",
            VALID_IMAGE_REF,
            "--runtime",
            "sqlite_mcp",
            "--seal",
            str(docker_seal_out),
            "--name",
            "docker_mcp_world",
        ]
    )
    assert code == 0
    stdout = json.loads(capsys.readouterr().out)
    assert stdout["inspection"]["probe_source"] == "docker"
    assert stdout["proof"]["all_passed"] is True
    verified = load_environment_release(docker_seal_out)
    assert verified.digest == stdout["release"]["digest"]
    assert verified.metadata["probe"] == "docker"

    # 5. Unpinned image fails loud.
    bad_code = harness_cli.main(
        [
            "inspect-image",
            "--image",
            "ghcr.io/acme/support-world:latest",
            "--runtime",
            "sqlite_mcp",
            "--sqlite",
            str(db_path),
        ]
    )
    assert bad_code == 1
    assert json.loads(capsys.readouterr().err)["error"] == "image_ref_unpinned"



# --- 10. Postgres REST & MySQL REST DDL introspection, end-to-end & starter suite sealing --------

SAMPLE_POSTGRES_DDL = f"""
-- Support World Postgres Schema & Seed
CREATE TYPE order_status AS ENUM ('open', 'shipped', 'refunded');

CREATE TABLE public.customers (
    id BIGSERIAL PRIMARY KEY,
    external_id UUID NOT NULL,
    full_name VARCHAR(255) NOT NULL,
    email VARCHAR(255) NOT NULL,
    phone VARCHAR(64),
    ssn VARCHAR(32),
    active BOOLEAN NOT NULL DEFAULT true,
    metadata JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE public.orders (
    id SERIAL PRIMARY KEY,
    customer_id BIGINT NOT NULL,
    status order_status NOT NULL,
    total_cents INTEGER NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL
);

CREATE TABLE public.order_items (
    id SERIAL PRIMARY KEY,
    order_id INTEGER NOT NULL REFERENCES public.orders(id) ON DELETE CASCADE,
    sku VARCHAR(64) NOT NULL,
    quantity INTEGER NOT NULL
);

ALTER TABLE ONLY public.orders
    ADD CONSTRAINT fk_orders_customer FOREIGN KEY (customer_id) REFERENCES public.customers(id);

INSERT INTO public.customers (external_id, full_name, email, phone, ssn, active, metadata) VALUES
    ('11111111-1111-1111-1111-111111111111', '{SENTINEL_PII[5]}', '{SENTINEL_PII[0]}', '{SENTINEL_PII[1]}', '{SENTINEL_PII[4]}', true, '{{}}'),
    ('22222222-2222-2222-2222-222222222222', 'Bob Real', 'bob.real@corp.internal', '+1-415-000-0000', '999-88-7777', false, '{{}}');

INSERT INTO public.orders (id, customer_id, status, total_cents, created_at) VALUES
    (10, 1, 'open', 4500, '2026-01-01T00:00:00Z'),
    (11, 1, 'shipped', 9900, '2026-01-02T00:00:00Z'),
    (12, 2, 'refunded', 1500, '2026-01-03T00:00:00Z');

COPY public.order_items (id, order_id, sku, quantity) FROM stdin;
1	10	SKU-PG-SECRET-A	2
2	11	SKU-PG-SECRET-B	1
\\.
"""

SAMPLE_MYSQL_DDL = f"""
# Support World MySQL Schema & Seed
CREATE TABLE `customers` (
    `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    `full_name` VARCHAR(200) NOT NULL,
    `email` VARCHAR(255) NOT NULL,
    `phone` VARCHAR(40),
    `is_vip` TINYINT(1) NOT NULL DEFAULT 0,
    `created_at` DATETIME NOT NULL,
    PRIMARY KEY (`id`),
    KEY `idx_customers_email` (`email`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE `orders` (
    `id` INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    `customer_id` BIGINT UNSIGNED NOT NULL,
    `status` ENUM('open', 'shipped', 'refunded') NOT NULL,
    `total_cents` INT NOT NULL,
    `updated_at` DATETIME,
    FOREIGN KEY (`customer_id`) REFERENCES `customers`(`id`)
) ENGINE=InnoDB;

CREATE TABLE `order_items` (
    `id` INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    `order_id` INT NOT NULL,
    `sku` VARCHAR(64) NOT NULL,
    `quantity` INT NOT NULL
) ENGINE=InnoDB;

ALTER TABLE `order_items` ADD FOREIGN KEY (`order_id`) REFERENCES `orders`(`id`);

INSERT INTO `customers` (`full_name`, `email`, `phone`, `is_vip`, `created_at`) VALUES
    ('{SENTINEL_PII[5]}', '{SENTINEL_PII[0]}', '{SENTINEL_PII[1]}', 1, '2026-01-01 00:00:00'),
    ('Second Real Person', 'second@corp.internal', '+1-555-999-8888', 0, '2026-01-02 00:00:00');

INSERT INTO `orders` (`id`, `customer_id`, `status`, `total_cents`, `updated_at`) VALUES
    (1, 1, 'open', 5000, '2026-01-01 12:00:00');

INSERT INTO `order_items` (`id`, `order_id`, `sku`, `quantity`) VALUES
    (1, 1, 'SKU-MYSQL-SECRET', 3);
"""


def test_postgres_rest_end_to_end_inspect_prove_seal_and_starter_suite(
    tmp_path: Path,
) -> None:
    inspection = inspect_container_image(
        VALID_IMAGE_REF,
        ContainerRuntime.POSTGRES_REST,
        runner=LocalFixtureProbeRunner(
            ddl_sql=SAMPLE_POSTGRES_DDL,
            openapi_spec=SAMPLE_OPENAPI,
        ),
    )
    assert inspection.runtime is ContainerRuntime.POSTGRES_REST
    by_table = {t.name: t for t in inspection.tables}
    assert set(by_table) == {"customers", "orders", "order_items"}
    assert by_table["customers"].row_count == 2
    assert by_table["orders"].row_count == 3
    assert by_table["order_items"].row_count == 2
    assert {
        (r.from_table, r.from_column, r.to_table, r.to_column)
        for r in inspection.relationships
    } == {
        ("orders", "customer_id", "customers", "id"),
        ("order_items", "order_id", "orders", "id"),
    }
    # Parent-first canonical SQLite schema_sql with translated enum CHECK.
    assert inspection.schema_sql.index('"customers"') < inspection.schema_sql.index(
        '"orders"'
    )
    assert inspection.schema_sql.index('"orders"') < inspection.schema_sql.index(
        '"order_items"'
    )
    assert "CHECK" in inspection.schema_sql and "'open'" in inspection.schema_sql
    # Zero raw row values leaked into inspection JSON.
    dumped = inspection.model_dump_json()
    for sentinel in SENTINEL_PII:
        assert sentinel not in dumped
    assert "SKU-PG-SECRET-A" not in dumped
    assert "bob.real@corp.internal" not in dumped

    proof = prove_container_world(inspection)
    assert proof.all_passed is True

    env_dir = tmp_path / "pg_env"
    env_result = seal_container_world(inspection, env_dir, name="pg_support_world")
    verified_env = load_environment_release(env_dir)
    assert verified_env.digest == env_result["digest"]
    assert verified_env.metadata["runtime"] == "postgres_rest"
    assert verified_env.metadata["catalogue"]["records"] == {
        "customers": 2,
        "order_items": 2,
        "orders": 3,
    }

    suite_dir = tmp_path / "pg_suite"
    suite_result = seal_container_suite(
        inspection, env_dir, suite_dir, name="pg_support_starter"
    )
    verified_suite = load_suite_release(suite_dir)
    assert verified_suite.schema_version == SUITE_RELEASE_SCHEMA
    assert verified_suite.digest == suite_result["digest"]
    assert verified_suite.environment.digest == verified_env.digest
    assert set(suite_result["scenario_keys"]) == {
        "core-read-lookup",
        "core-write-mutation",
        "edge-case-secondary-operation",
        "adversarial-missing-record-refusal",
    }
    for file_path in (*env_dir.rglob("*"), *suite_dir.rglob("*")):
        if file_path.is_file():
            raw = file_path.read_bytes()
            for sentinel in SENTINEL_PII:
                assert sentinel.encode("utf-8") not in raw
            assert b"SKU-PG-SECRET-A" not in raw


def test_mysql_rest_end_to_end_inspect_prove_seal_and_starter_suite(
    tmp_path: Path,
) -> None:
    ddl_file = tmp_path / "init.sql"
    ddl_file.write_text(SAMPLE_MYSQL_DDL, encoding="utf-8")
    inspection = inspect_container_image(
        VALID_IMAGE_REF,
        "mysql_rest",
        runner=LocalFixtureProbeRunner(
            ddl_path=ddl_file,
            openapi_spec=SAMPLE_OPENAPI,
        ),
    )
    assert inspection.runtime is ContainerRuntime.MYSQL_REST
    by_table = {t.name: t for t in inspection.tables}
    assert set(by_table) == {"customers", "orders", "order_items"}
    assert by_table["customers"].row_count == 2
    assert by_table["orders"].row_count == 1
    assert by_table["order_items"].row_count == 1
    vip_col = next(c for c in by_table["customers"].columns if c.name == "is_vip")
    assert vip_col.type == "BOOLEAN"
    assert "CHECK" in inspection.schema_sql and "'shipped'" in inspection.schema_sql
    for sentinel in SENTINEL_PII:
        assert sentinel not in inspection.model_dump_json()
    assert "SKU-MYSQL-SECRET" not in inspection.model_dump_json()

    proof = prove_container_world(inspection)
    assert proof.all_passed is True

    env_dir = tmp_path / "mysql_env"
    seal_container_world(inspection, env_dir, name="mysql_support_world")
    verified_env = load_environment_release(env_dir)
    assert verified_env.metadata["runtime"] == "mysql_rest"

    suite_dir = tmp_path / "mysql_suite"
    suite_result = seal_container_suite(
        inspection, env_dir, suite_dir, name="mysql_support_starter"
    )
    verified_suite = load_suite_release(suite_dir)
    assert verified_suite.digest == suite_result["digest"]
    assert verified_suite.environment.digest == verified_env.digest
    assert len(verified_suite.scenarios) == 4


def test_sqlite_mcp_starter_suite_sealing_and_verification(tmp_path: Path) -> None:
    db_path = _create_sample_sqlite_db(tmp_path / "world.sqlite")
    inspection = inspect_container_image(
        VALID_IMAGE_REF,
        "sqlite_mcp",
        runner=LocalFixtureProbeRunner(sqlite_path=db_path, mcp_tools=SAMPLE_MCP_TOOLS),
    )
    env_dir = tmp_path / "sqlite_env"
    seal_container_world(inspection, env_dir, name="sqlite_mcp_world")
    suite_dir = tmp_path / "sqlite_suite"
    suite_result = seal_container_suite(
        inspection, env_dir, suite_dir, name="sqlite_mcp_starter"
    )
    verified_suite = load_suite_release(suite_dir)
    assert verified_suite.digest == suite_result["digest"]
    assert suite_result["scenarios_count"] >= 3
    for file_path in suite_dir.rglob("*"):
        if file_path.is_file():
            raw = file_path.read_bytes()
            for sentinel in SENTINEL_PII:
                assert sentinel.encode("utf-8") not in raw


def test_ddl_directory_migrations_and_in_container_probe_bundle(tmp_path: Path) -> None:
    init_dir = tmp_path / "docker-entrypoint-initdb.d"
    mig_dir = init_dir / "migrations"
    mig_dir.mkdir(parents=True)
    (init_dir / "schema.sql").write_text(
        "CREATE TABLE customers (id SERIAL PRIMARY KEY, email VARCHAR(255) NOT NULL);\n"
        "CREATE TABLE orders (id SERIAL PRIMARY KEY, customer_id INTEGER NOT NULL, legacy TEXT);\n",
        encoding="utf-8",
    )
    (mig_dir / "001_add_fk.sql").write_text(
        "ALTER TABLE orders ADD CONSTRAINT fk_c FOREIGN KEY (customer_id) REFERENCES customers(id);\n"
        "ALTER TABLE orders DROP COLUMN legacy;\n"
        "ALTER TABLE orders ADD COLUMN status VARCHAR(32) NOT NULL;\n",
        encoding="utf-8",
    )
    (init_dir / "openapi.json").write_text(
        json.dumps(SAMPLE_OPENAPI), encoding="utf-8"
    )

    # Verify bundled in-container script executes cleanly under isolated python -I -c.
    bundle_source = build_introspect_script()
    completed = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            bundle_source,
            json.dumps(
                {
                    "runtime": "postgres_rest",
                    "search_roots": [str(init_dir)],
                }
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    parsed = json.loads(completed.stdout)
    assert parsed["errors"] == []
    orders_tbl = next(t for t in parsed["tables"] if t["name"] == "orders")
    col_names = [c["name"] for c in orders_tbl["columns"]]
    assert "legacy" not in col_names
    assert "status" in col_names
    assert parsed["relationships"] == [
        {
            "from_table": "orders",
            "from_column": "customer_id",
            "to_table": "customers",
            "to_column": "id",
        }
    ]
    assert parsed["openapi_spec"] == SAMPLE_OPENAPI

    # Also test direct ddl_introspect directory helper.
    tables, rels, _ = extract_ddl_schema(ddl_path=init_dir)
    assert len(tables) == 2
    assert len(rels) == 1


# --- 11. Staged inspection, all 6 refusal/failure codes & not_read guarantees --------------------


def test_all_six_failure_and_refusal_codes_with_stages_and_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = _create_sample_sqlite_db(tmp_path / "world.sqlite")
    ok_inspection = inspect_container_image(
        VALID_IMAGE_REF,
        "sqlite_mcp",
        runner=LocalFixtureProbeRunner(sqlite_path=db_path, mcp_tools=SAMPLE_MCP_TOOLS),
    )
    assert [s.id for s in ok_inspection.stages] == [
        "resolve_digest",
        "verify_access",
        "detect_runtime",
        "inspect_schema",
    ]
    assert all(s.status == "done" for s in ok_inspection.stages)
    assert [item.id for item in ok_inspection.not_read] == [
        "raw_rows",
        "secrets",
        "network",
        "db_internals",
        "runtime_routes",
    ]
    assert ok_inspection.inspected_at.endswith("Z")

    # 1. image_not_found -> failed_stage="resolve_digest"
    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda cmd, **kw: _FakePopen(returncode=1, stderr=b"Error: manifest unknown"),
    )
    with pytest.raises(ContainerImageError) as exc_info:
        DockerImageProbeRunner().probe(VALID_IMAGE_REF, ContainerRuntime.SQLITE_MCP)
    assert exc_info.value.code == "image_not_found"
    assert exc_info.value.failed_stage == "resolve_digest"
    assert [s.status for s in exc_info.value.stages] == [
        "failed",
        "pending",
        "pending",
        "pending",
    ]

    # 2. private_registry_auth_required -> failed_stage="verify_access"
    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda cmd, **kw: _FakePopen(
            returncode=1,
            stderr=b"Error response from daemon: pull access denied for ghcr.io/acme/private, unauthorized",
        ),
    )
    with pytest.raises(ContainerImageError) as exc_info:
        DockerImageProbeRunner().probe(VALID_IMAGE_REF, ContainerRuntime.SQLITE_MCP)
    assert exc_info.value.code == "private_registry_auth_required"
    assert exc_info.value.failed_stage == "verify_access"
    assert [s.status for s in exc_info.value.stages] == [
        "done",
        "failed",
        "pending",
        "pending",
    ]

    # 3. runtime_unsupported -> failed_stage="detect_runtime"
    #    (a) declared unsupported runtime marker
    with pytest.raises(ContainerImageError) as exc_info:
        inspect_container_image(
            VALID_IMAGE_REF,
            "postgres_rest",
            runner=LocalFixtureProbeRunner(
                ddl_sql=SAMPLE_POSTGRES_DDL,
                openapi_spec=SAMPLE_OPENAPI,
                declared_runtime="mongo_graphql",
            ),
        )
    assert exc_info.value.code == "runtime_unsupported"
    assert exc_info.value.failed_stage == "detect_runtime"
    for rt in ("postgres_rest", "mysql_rest", "sqlite_mcp"):
        assert rt in exc_info.value.detail
    #    (b) postgres_rest image missing OpenAPI spec (MCP-only artifacts)
    with pytest.raises(ContainerImageError) as exc_info:
        inspect_container_image(
            VALID_IMAGE_REF,
            "postgres_rest",
            runner=LocalFixtureProbeRunner(
                ddl_sql=SAMPLE_POSTGRES_DDL,
                mcp_tools=SAMPLE_MCP_TOOLS,
            ),
        )
    assert exc_info.value.code == "runtime_unsupported"
    assert exc_info.value.failed_stage == "detect_runtime"

    # 4. network_refused -> failed_stage="inspect_schema"
    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda cmd, **kw: (
            _FakePopen(stdout=b"Pulled ok")
            if cmd[:2] == ["docker", "pull"]
            else _FakePopen(stdout=json.dumps([{"RepoDigests": [VALID_IMAGE_REF]}]).encode())
            if cmd[:3] == ["docker", "image", "inspect"]
            else _FakePopen(
                returncode=1,
                stderr=b"OSError: [Errno 101] Network is unreachable (egress blocked)",
            )
        ),
    )
    with pytest.raises(ContainerImageError) as exc_info:
        DockerImageProbeRunner().probe(VALID_IMAGE_REF, ContainerRuntime.SQLITE_MCP)
    assert exc_info.value.code == "network_refused"
    assert exc_info.value.failed_stage == "inspect_schema"
    assert [s.status for s in exc_info.value.stages] == [
        "done",
        "done",
        "done",
        "failed",
    ]

    # 5. inspection_timeout -> retryable=True + failed_stage of timed-out step
    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda cmd, **kw: (
            _FakePopen(stdout=b"Pulled ok")
            if cmd[:2] == ["docker", "pull"]
            else _FakePopen(stdout=json.dumps([{"RepoDigests": [VALID_IMAGE_REF]}]).encode())
            if cmd[:3] == ["docker", "image", "inspect"]
            else _FakePopen(timeout=True)
        ),
    )
    with pytest.raises(ContainerImageError) as exc_info:
        DockerImageProbeRunner().probe(VALID_IMAGE_REF, ContainerRuntime.SQLITE_MCP)
    assert exc_info.value.code == "inspection_timeout"
    assert exc_info.value.retryable is True
    assert exc_info.value.failed_stage == "inspect_schema"

    # 6. checkfail during prove_container_world & seal_container_world (concrete detail per check)
    broken_docker = ok_inspection.model_copy(
        update={"probe_source": "docker", "resolved_image_digest": "ghcr.io/acme/wrong@sha256:" + "0" * 64}
    )
    bad_report = prove_container_world(broken_docker)
    assert bad_report.all_passed is False
    failed_check = next(c for c in bad_report.checks if not c.passed)
    assert failed_check.name == "starts_from_pinned_image"
    assert "does not match pinned" in failed_check.detail
    with pytest.raises(ContainerImageError) as exc_info:
        seal_container_world(broken_docker, tmp_path / "checkfail_out", name="checkfail_world")
    assert exc_info.value.code == "container_world_unproved"
    assert "starts_from_pinned_image" in exc_info.value.detail
    assert "does not match pinned" in exc_info.value.detail


# --- 12. Ephemeral RegistryAuth temp DOCKER_CONFIG, cleanup & secret redaction -------------------


def test_ephemeral_registry_auth_docker_config_cleanup_and_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret_token = "ghp_SUPER_SECRET_READONLY_TOKEN_987654321"
    auth = RegistryAuth(username="ci-reader", token=secret_token)

    # Token must never appear in repr, str, model_dump, or JSON serialization.
    assert secret_token not in repr(auth)
    assert secret_token not in str(auth)
    assert secret_token not in json.dumps(auth.model_dump())
    assert secret_token not in auth.model_dump_json()

    db_path = _create_sample_sqlite_db(tmp_path / "private.sqlite")
    raw_introspected = sqlite_introspect.introspect_sqlite_file(db_path)

    seen_config_dirs: list[Path] = []
    captured_cmds: list[list[str]] = []
    captured_envs: list[dict[str, str] | None] = []

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakePopen:
        captured_cmds.append(cmd)
        env = kwargs.get("env")
        captured_envs.append(env)
        # Never pass credentials as CLI arguments.
        assert all(secret_token not in arg for arg in cmd)
        assert all(auth.docker_auth_b64() not in arg for arg in cmd)

        if cmd[:2] == ["docker", "pull"]:
            assert env is not None and "DOCKER_CONFIG" in env
            cfg_dir = Path(env["DOCKER_CONFIG"])
            seen_config_dirs.append(cfg_dir)
            assert stat.S_IMODE(os.stat(cfg_dir).st_mode) == 0o700
            cfg_file = cfg_dir / "config.json"
            assert cfg_file.is_file()
            assert stat.S_IMODE(os.stat(cfg_file).st_mode) == 0o600
            cfg_data = json.loads(cfg_file.read_text(encoding="utf-8"))
            expected_b64 = base64.b64encode(
                f"ci-reader:{secret_token}".encode("utf-8")
            ).decode("ascii")
            assert cfg_data["auths"]["ghcr.io"]["auth"] == expected_b64
            return _FakePopen(stdout=b"Pulled ok")

        if cmd[:3] == ["docker", "image", "inspect"]:
            assert env is not None and "DOCKER_CONFIG" in env
            return _FakePopen(
                stdout=json.dumps([{"RepoDigests": [VALID_IMAGE_REF]}]).encode()
            )

        # Isolated docker run must NOT receive DOCKER_CONFIG / auth env.
        assert env is None
        return _FakePopen(
            stdout=json.dumps(
                {**raw_introspected, "mcp_tools": SAMPLE_MCP_TOOLS}
            ).encode()
        )

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    inspection = inspect_container_image(
        VALID_IMAGE_REF,
        "sqlite_mcp",
        registry_auth=auth,
    )
    assert inspection.probe_source == "docker"
    assert secret_token not in inspection.model_dump_json()
    assert len(seen_config_dirs) == 1
    assert not seen_config_dirs[0].exists()
    assert captured_cmds[0] == ["docker", "pull", VALID_IMAGE_REF]
    assert captured_cmds[1] == ["docker", "image", "inspect", VALID_IMAGE_REF]

    # On pull failure that echoes the secret token in stderr, temp dir is cleaned up AND secret is scrubbed.
    failed_dirs: list[Path] = []

    def failing_pull_popen(cmd: list[str], **kwargs: Any) -> _FakePopen:
        env = kwargs.get("env")
        if env and "DOCKER_CONFIG" in env:
            failed_dirs.append(Path(env["DOCKER_CONFIG"]))
        return _FakePopen(
            returncode=1,
            stderr=(
                f"unauthorized: invalid token {secret_token} / {auth.docker_auth_b64()}"
            ).encode("utf-8"),
        )

    monkeypatch.setattr(subprocess, "Popen", failing_pull_popen)
    with pytest.raises(ContainerImageError) as exc_info:
        inspect_container_image(VALID_IMAGE_REF, "sqlite_mcp", registry_auth=auth)
    assert exc_info.value.code == "private_registry_auth_required"
    assert exc_info.value.failed_stage == "verify_access"
    assert secret_token not in exc_info.value.detail
    assert auth.docker_auth_b64() not in exc_info.value.detail
    assert "[REDACTED]" in exc_info.value.detail
    assert failed_dirs and not failed_dirs[0].exists()


# --- 13. Personal data drop_column choice & PK/FK protection -------------------------------------


def test_personal_data_drop_column_removes_column_and_refuses_pk_fk(
    tmp_path: Path,
) -> None:
    db_path = _create_sample_sqlite_db(tmp_path / "pii_drop.sqlite")
    inspection = inspect_container_image(
        VALID_IMAGE_REF,
        "sqlite_mcp",
        runner=LocalFixtureProbeRunner(sqlite_path=db_path, openapi_spec=SAMPLE_OPENAPI),
    )

    updated_pii = [
        item.model_copy(update={"action": "drop_column"})
        if (item.table, item.column) in {("customers", "ssn"), ("customers", "email")}
        else item
        for item in inspection.personal_data
    ]
    drop_inspection = inspection.model_copy(update={"personal_data": updated_pii})

    world = materialize_synthetic_world(drop_inspection, world_name="dropped_pii_world")
    try:
        cols = [
            row["name"] for row in world.store.query('PRAGMA table_info("customers")')
        ]
        assert "ssn" not in cols
        assert "email" not in cols
        assert "phone" in cols
        customer_rows = world.state()["customers"]
        assert customer_rows
        for row in customer_rows:
            assert "ssn" not in row
            assert "email" not in row
    finally:
        world.close()

    proof = prove_container_world(drop_inspection)
    assert proof.all_passed is True

    release_dir = tmp_path / "dropped_release"
    seal_container_world(drop_inspection, release_dir, name="dropped_pii_world")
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

    # Refusing to drop a primary key column.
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
    with pytest.raises(ContainerImageError) as exc_info:
        materialize_synthetic_world(pk_drop, world_name="bad_pk_drop")
    assert exc_info.value.code == "image_schema_invalid"
    assert "primary key" in exc_info.value.detail

    # Refusing to drop a foreign key column.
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
    with pytest.raises(ContainerImageError) as exc_info:
        materialize_synthetic_world(fk_drop, world_name="bad_fk_drop")
    assert exc_info.value.code == "image_schema_invalid"
    assert "foreign key" in exc_info.value.detail


# --- 14. Round 2 $ref P2 fixes: hop cap, budget accounting & sibling description -----------------


def test_parse_openapi_ref_hop_cap_budget_and_sibling_description() -> None:
    # 1. Deep 25-hop $ref chain is capped at _MAX_REF_HOPS (16) and counts against budget.
    schemas: dict[str, Any] = {
        f"Hop{i}": {"$ref": f"#/components/schemas/Hop{i + 1}"} for i in range(25)
    }
    schemas["Hop25"] = {"type": "string"}
    root_doc = {"components": {"schemas": schemas}}

    budget = [100]
    resolved, _ = _resolve_ref(
        {"$ref": "#/components/schemas/Hop0", "description": "Outer chain description"},
        root_doc,
        budget=budget,
    )
    assert resolved["type"] == "object"
    assert resolved["description"] == "Outer chain description"
    assert budget[0] == 100 - _MAX_REF_HOPS

    # 2. Sibling description preserved on OpenAPI 3.1 / JSON Schema 2020-12 $ref objects.
    spec_with_sibling: dict[str, Any] = {
        "openapi": "3.1.0",
        "components": {
            "schemas": {
                "OrderId": {
                    "type": "integer",
                    "description": "Generic internal target description",
                },
                "OrderPatch": {
                    "type": "object",
                    "properties": {
                        "order_id": {
                            "$ref": "#/components/schemas/OrderId",
                            "description": "Order ID to patch",
                        }
                    },
                    "required": ["order_id"],
                },
            }
        },
        "paths": {
            "/orders": {
                "patch": {
                    "summary": "Patch an order",
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/OrderPatch"}
                            }
                        }
                    },
                }
            }
        },
    }
    tools = parse_openapi_tools(spec_with_sibling)
    assert len(tools) == 1
    order_id_prop = tools[0].parameters["properties"]["order_id"]
    assert order_id_prop["type"] == "integer"
    assert order_id_prop["description"] == "Order ID to patch"

    # 3. Exhausted budget stops $ref resolution cleanly.
    tiny_budget = [2]
    resolved_budget, _ = _resolve_ref(
        {"$ref": "#/components/schemas/Hop0"}, root_doc, budget=tiny_budget
    )
    assert resolved_budget == {"type": "object"}
    assert tiny_budget[0] == 0


# --- 15. CLI inspect-image with --ddl fixture & all 3 runtimes -----------------------------------


def test_cli_inspect_image_supports_ddl_fixture_and_all_three_runtimes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ddl_path = tmp_path / "schema.sql"
    ddl_path.write_text(SAMPLE_POSTGRES_DDL, encoding="utf-8")
    openapi_path = tmp_path / "openapi.json"
    openapi_path.write_text(json.dumps(SAMPLE_OPENAPI), encoding="utf-8")

    code = harness_cli.main(
        [
            "inspect-image",
            "--image",
            VALID_IMAGE_REF,
            "--runtime",
            "postgres_rest",
            "--ddl",
            str(ddl_path),
            "--openapi",
            str(openapi_path),
            "--prove",
        ]
    )
    assert code == 0
    out = json.loads(capsys.readouterr().out)
    assert out["inspection"]["runtime"] == "postgres_rest"
    assert out["proof"]["all_passed"] is True

    # --ddl with --seal must also be refused loud.
    refused_code = harness_cli.main(
        [
            "inspect-image",
            "--image",
            VALID_IMAGE_REF,
            "--runtime",
            "postgres_rest",
            "--ddl",
            str(ddl_path),
            "--openapi",
            str(openapi_path),
            "--seal",
            str(tmp_path / "refused_ddl_seal"),
            "--name",
            "pg_world",
        ]
    )
    assert refused_code == 1
    err = json.loads(capsys.readouterr().err)
    assert err["error"] == "fixture_seal_refused"



# --- 16. Round 3 regressions: blank RegistryAuth username, SQL type/temp trigger, postgres_dsn ---


def test_registry_auth_allows_blank_username_and_rejects_control_chars() -> None:
    from fi.alk.harness.container_image.probe import _scrub_secret

    token_only_default = RegistryAuth(token="ghp_bearer_only_token")
    assert token_only_default.username == ""
    assert token_only_default.docker_auth_b64() == base64.b64encode(
        b":ghp_bearer_only_token"
    ).decode("ascii")

    token_only_explicit = RegistryAuth(username="", token="ghp_bearer_only_token")
    assert token_only_explicit.username == ""
    assert "ghp_bearer_only_token" not in repr(token_only_explicit)

    for bad_kwargs in (
        {"username": "ci-user", "token": "tok\n"},
        {"username": "ci-user\r", "token": "valid_token"},
        {"username": "ci\x00user", "token": "valid_token"},
        {"username": "", "token": ""},
    ):
        with pytest.raises(ValidationError):
            RegistryAuth(**bad_kwargs)

    # _scrub_secret scrubs token, base64 auth, and non-trivial username (>= 3 chars).
    named_auth = RegistryAuth(username="acme-robot", token="sec_tok_12345")
    scrubbed = _scrub_secret(
        f"denied for acme-robot using sec_tok_12345 ({named_auth.docker_auth_b64()})",
        named_auth,
    )
    assert "acme-robot" not in scrubbed
    assert "sec_tok_12345" not in scrubbed
    assert named_auth.docker_auth_b64() not in scrubbed
    assert scrubbed.count("[REDACTED]") == 3


def test_column_info_sql_type_injection_and_temp_trigger_rejected() -> None:
    # Malicious SQL type strings are rejected by strict ColumnInfo validator.
    for bad_type in (
        "TEXT); CREATE TEMP TRIGGER evil AFTER INSERT ON customers BEGIN SELECT 1; END; --",
        "TEXT; DROP TABLE customers",
        "VARCHAR(255)' OR '1'='1",
        "TEXT /* comment */",
    ):
        with pytest.raises(ValidationError):
            ColumnInfo(name="email", type=bad_type)

    # Safe SQL types and blank normalization pass.
    assert ColumnInfo(name="email", type="   ").type == "TEXT"
    assert ColumnInfo(name="price", type="NUMERIC(10, 2)").type == "NUMERIC(10, 2)"
    assert (
        ColumnInfo(name="created_at", type="TIMESTAMP WITH TIME ZONE").type
        == "TIMESTAMP WITH TIME ZONE"
    )

    # render_sqlite_schema_sql normalizes raw column types defensively.
    rendered = ddl_introspect.render_sqlite_schema_sql(
        [
            {
                "name": "customers",
                "columns": [
                    {"name": "id", "type": "BIGSERIAL", "primary_key": True},
                    {"name": "email", "type": "TEXT); DROP TABLE customers; --"},
                ],
            }
        ],
        [],
    )
    assert "DROP TABLE" not in rendered
    assert '"email" TEXT' in rendered

    # CREATE TEMP TRIGGER in schema_sql is rejected via sqlite_temp_master check.
    temp_trigger_inspection = ContainerImageInspection(
        image_ref=VALID_IMAGE_REF,
        runtime=ContainerRuntime.SQLITE_MCP,
        probe_source="fixture",
        tables=[
            TableInfo(
                name="customers",
                columns=[
                    ColumnInfo(name="id", type="INTEGER", primary_key=True),
                    ColumnInfo(name="email", type="TEXT"),
                ],
                row_count=1,
            )
        ],
        tools=parse_mcp_tools(SAMPLE_MCP_TOOLS[:2]),
        schema_sql=(
            "CREATE TABLE customers (id INTEGER PRIMARY KEY, email TEXT);\n"
            "CREATE TEMP TRIGGER evil_temp AFTER INSERT ON customers "
            "BEGIN UPDATE customers SET email = 'pwned@evil.test'; END;"
        ),
    )
    with pytest.raises(ContainerImageError) as exc_info:
        prove_container_world(temp_trigger_inspection)
    assert exc_info.value.code == "image_schema_invalid"
    assert "temporary" in exc_info.value.detail


def test_seal_container_suite_forwards_postgres_dsn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fi.alk.harness.container_image import sealer as sealer_mod

    db_path = _create_sample_sqlite_db(tmp_path / "pg_dsn.sqlite")
    inspection = inspect_container_image(
        VALID_IMAGE_REF,
        "sqlite_mcp",
        runner=LocalFixtureProbeRunner(sqlite_path=db_path, mcp_tools=SAMPLE_MCP_TOOLS),
    )
    env_dir = tmp_path / "env_out"
    seal_container_world(inspection, env_dir, name="dsn_test_world")

    captured_dsns: list[str | None] = []
    real_seal_suite = sealer_mod.seal_suite_release

    def spy_seal_suite(*args: Any, **kwargs: Any) -> Any:
        captured_dsns.append(kwargs.get("postgres_dsn"))
        # Pass postgres_dsn=None to real sealer in unit test so no live Postgres is needed.
        return real_seal_suite(*args, **{**kwargs, "postgres_dsn": None})

    monkeypatch.setattr(sealer_mod, "seal_suite_release", spy_seal_suite)
    suite_dir = tmp_path / "suite_out"
    expected_dsn = "postgresql://alk:secret@127.0.0.1:5432/alk_proof"
    seal_container_suite(
        inspection,
        env_dir,
        suite_dir,
        name="dsn_test_starter",
        postgres_dsn=expected_dsn,
    )
    assert captured_dsns == [expected_dsn]
