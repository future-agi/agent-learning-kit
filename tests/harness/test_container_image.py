"""Comprehensive tests for container image inspection, proving, and atomic release sealing."""

from __future__ import annotations

import inspect as py_inspect
import io
import json
import sqlite3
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
    cli as harness_cli,
    inspect_container_image,
    prove_container_world,
    releases as harness_releases,
    seal_container_world,
)
from fi.alk.harness.container_image import (
    ContainerImageInspection,
    ContainerProofReport,
    ContainerRuntime,
    ProofCheck,
)
from fi.alk.harness.container_image import sqlite_introspect
from fi.alk.harness.container_image.models import (
    REQUIRED_PROOF_CHECKS,
    ColumnInfo,
    DiscoveredTool,
    TableInfo,
    validate_pinned_image_ref,
)
from fi.alk.harness.container_image.parsers import (
    merge_discovered_tools,
    parse_mcp_tools,
    parse_openapi_tools,
)
from fi.alk.harness.container_image.pii import detect_personal_data
from fi.alk.harness.container_image.probe import (
    DockerImageProbeRunner,
    LocalFixtureProbeRunner,
    _run_capped_subprocess,
    build_isolated_docker_args,
    extract_sqlite_schema,
)
from fi.alk.harness.releases import (
    ENVIRONMENT_RELEASE_SCHEMA,
    ReleaseError,
    load_environment_release,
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
        "inspect_container_image",
        "prove_container_world",
        "seal_container_world",
    ):
        assert symbol in harness_pkg.__all__
    for internal in (
        "DockerImageProbeRunner",
        "LocalFixtureProbeRunner",
        "build_isolated_docker_args",
        "extract_sqlite_schema",
    ):
        assert internal not in harness_pkg.__all__
        assert internal not in container_image_pkg.__all__

    assert set(container_image_pkg.__all__) == {
        "ContainerImageError",
        "ContainerImageInspection",
        "ContainerProofReport",
        "ContainerRuntime",
        "ProofCheck",
        "inspect_container_image",
        "prove_container_world",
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
    "unsupported_runtime", ["postgres_rest", "mysql_rest", "mongo_graphql"]
)
def test_only_sqlite_mcp_runtime_is_supported(unsupported_runtime: str) -> None:
    assert [r.value for r in ContainerRuntime] == ["sqlite_mcp"]

    with pytest.raises(ContainerImageError) as exc_info:
        inspect_container_image(
            VALID_IMAGE_REF, unsupported_runtime, runner=LocalFixtureProbeRunner()
        )
    assert exc_info.value.code == "runtime_unsupported"

    with pytest.raises(ContainerImageError) as exc_info:
        DockerImageProbeRunner().probe(VALID_IMAGE_REF, unsupported_runtime)  # type: ignore[arg-type]
    assert exc_info.value.code == "runtime_unsupported"


# --- 2. Isolated Docker args, streaming byte caps & error paths ----------------------------------


def test_build_isolated_docker_args_enforces_strict_isolation() -> None:
    args = build_isolated_docker_args(
        VALID_IMAGE_REF, entrypoint_cmd=["python3", "-I", "-c", "print('{}')"]
    )
    assert args[:11] == [
        "docker",
        "run",
        "--rm",
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--pids-limit=128",
        "--memory=512m",
        "--user",
        "65534:65534",
    ]
    assert args[11:16] == ["--entrypoint", "python3", VALID_IMAGE_REF, "-I", "-c"]
    assert args[16] == "print('{}')"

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
    assert calls[0] == ["docker", "image", "inspect", VALID_IMAGE_REF]
    assert "--network=none" in calls[1]
    assert "--read-only" in calls[1]
    assert "--cap-drop=ALL" in calls[1]
    assert "--user" in calls[1]
    assert "-I" in calls[1]

    # RepoDigest mismatch fails loud.
    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda cmd, **kw: _FakePopen(
            stdout=json.dumps(
                [{"RepoDigests": [f"ghcr.io/acme/other@sha256:{'b' * 64}"]}]
            ).encode()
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

    # Docker timeout.
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: _FakePopen(timeout=True))
    with pytest.raises(ContainerImageError) as exc_info:
        DockerImageProbeRunner().probe(VALID_IMAGE_REF, ContainerRuntime.SQLITE_MCP)
    assert exc_info.value.code == "image_probe_failed"
    assert exc_info.value.retryable is True

    # Non-zero exit on docker run.
    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda cmd, **kw: (
            _FakePopen(stdout=json.dumps([{"RepoDigests": [VALID_IMAGE_REF]}]).encode())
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
            _FakePopen(stdout=json.dumps([{"RepoDigests": [VALID_IMAGE_REF]}]).encode())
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
            _FakePopen(stdout=json.dumps([{"RepoDigests": [VALID_IMAGE_REF]}]).encode())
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
    assert verified.metadata["runtime"] == "sqlite_mcp"
    assert verified.metadata["probe"] == "fixture"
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
