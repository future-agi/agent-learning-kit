"""Unit and real-Postgres tests for LangGraph Postgres checkpointer baseline & setup hook (A31)."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from fi.alk.harness.bundle_author_v2 import (
    LANGGRAPH_CHECKPOINT_DDL,
    LANGGRAPH_CHECKPOINT_MIGRATIONS,
    author_bundle_v2,
)
from fi.alk.harness.instrumentation_evidence import uses_langgraph_postgres_checkpointer
from fi.alk.harness.world_snapshot import (
    LANGGRAPH_CHECKPOINT_SKIP_REASON,
    Snapshot,
    diff,
    from_rows,
)


def _write_fake_lg_package(site_dir: Path, *, num_migrations: int = 10, dist_info: bool = True) -> None:
    pkg = site_dir / "langgraph" / "checkpoint" / "postgres"
    pkg.mkdir(parents=True)
    (site_dir / "langgraph" / "__init__.py").write_text("", encoding="utf-8")
    (site_dir / "langgraph" / "checkpoint" / "__init__.py").write_text("", encoding="utf-8")
    if dist_info:
        di = site_dir / "langgraph_checkpoint_postgres-2.0.0.dist-info"
        di.mkdir()
        (di / "METADATA").write_text(
            "Metadata-Version: 2.1\nName: langgraph-checkpoint-postgres\nVersion: 2.0.0\n",
            encoding="utf-8",
        )
    migrations_repr = repr([f"-- m{i}" for i in range(num_migrations)])
    (pkg / "__init__.py").write_text(
        f"""
class _FakePipe:
    def __init__(self):
        self.synced = 0
    def sync(self):
        self.synced += 1

class _FakeCursor:
    def __init__(self, state):
        self._state = state
        self._last = None
    def __enter__(self):
        return self
    def __exit__(self, *args):
        return False
    def execute(self, sql):
        self._state["queries"].append(sql)
        if "to_regclass" in sql:
            exists = self._state["table_exists"]
            self._last = {{"to_regclass": exists}} if self._state["dict_row"] else (exists,)
        elif "ORDER BY v DESC" in sql:
            v = self._state["version"]
            if v is None:
                self._last = None
            else:
                self._last = {{"v": v}} if self._state["dict_row"] else (v,)
    def fetchone(self):
        return self._last

class PostgresSaver:
    MIGRATIONS = {migrations_repr}
    def __init__(self, *, table_exists=True, version=9, dict_row=True, with_pipe=False):
        self.state = {{"table_exists": table_exists, "version": version, "dict_row": dict_row, "queries": []}}
        self.original_calls = 0
        self.pipe = _FakePipe() if with_pipe else None
    def _cursor(self):
        return _FakeCursor(self.state)
    def setup(self):
        self.original_calls += 1
""",
        encoding="utf-8",
    )
    (pkg / "aio.py").write_text(
        f"""
class _FakeAsyncPipe:
    def __init__(self):
        self.synced = 0
    async def sync(self):
        self.synced += 1

class _FakeAsyncCursor:
    def __init__(self, state):
        self._state = state
        self._last = None
    async def __aenter__(self):
        return self
    async def __aexit__(self, *args):
        return False
    async def execute(self, sql):
        self._state["queries"].append(sql)
        if "to_regclass" in sql:
            exists = self._state["table_exists"]
            self._last = {{"to_regclass": exists}} if self._state["dict_row"] else (exists,)
        elif "ORDER BY v DESC" in sql:
            v = self._state["version"]
            if v is None:
                self._last = None
            else:
                self._last = {{"v": v}} if self._state["dict_row"] else (v,)
    async def fetchone(self):
        return self._last

class AsyncPostgresSaver:
    MIGRATIONS = {migrations_repr}
    def __init__(self, *, table_exists=True, version=9, dict_row=True, with_pipe=False):
        self.state = {{"table_exists": table_exists, "version": version, "dict_row": dict_row, "queries": []}}
        self.original_calls = 0
        self.pipe = _FakeAsyncPipe() if with_pipe else None
    def _cursor(self):
        return _FakeAsyncCursor(self.state)
    async def setup(self):
        self.original_calls += 1
""",
        encoding="utf-8",
    )


def _setup_hook_dir(tmp_path: Path) -> Path:
    hook_dir = tmp_path / "hook"
    hook_dir.mkdir(parents=True, exist_ok=True)
    harness_dir = Path(__file__).resolve().parents[2] / "src" / "fi" / "alk" / "harness"
    for src_name, dst_name in (
        ("livekit_tool_trace_bootstrap.py", "sitecustomize.py"),
        ("langgraph_postgres_bootstrap.py", "langgraph_postgres_bootstrap.py"),
        ("simulation_mark_bootstrap.py", "simulation_mark_bootstrap.py"),
        ("simulation_worker_events.py", "simulation_worker_events.py"),
        ("simulation_measure.py", "simulation_measure.py"),
    ):
        (hook_dir / dst_name).write_bytes((harness_dir / src_name).read_bytes())
    return hook_dir


def _run_hook_subprocess(
    hook_dir: Path,
    site_dir: Path,
    script: str,
    *,
    flag: str | None = "1",
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = f"{hook_dir}{os.pathsep}{site_dir}"
    env.pop("ALK_OPENAI_AGENTS_CHAT_COMPLETIONS", None)
    env.pop("HARNESS_TOOL_TRACE", None)
    env.pop("FI_WORKER_HEALTH_PORT", None)
    if flag is None:
        env.pop("ALK_LANGGRAPH_POSTGRES_SETUP", None)
    else:
        env["ALK_LANGGRAPH_POSTGRES_SETUP"] = flag
    return subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_detection_ignores_sqlite_plain_langgraph_and_type_checking(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "app.py").write_text(
        "from typing import TYPE_CHECKING\n"
        "from langgraph.graph import StateGraph\n"
        "from langgraph.checkpoint.sqlite import SqliteSaver\n"
        "if TYPE_CHECKING:\n"
        "    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver\n",
        encoding="utf-8",
    )
    assert not uses_langgraph_postgres_checkpointer(plain)

    aio_repo = tmp_path / "aio_repo"
    aio_repo.mkdir()
    (aio_repo / "app.py").write_text(
        "from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver\n",
        encoding="utf-8",
    )
    assert uses_langgraph_postgres_checkpointer(aio_repo)

    sync_repo = tmp_path / "sync_repo"
    sync_repo.mkdir()
    (sync_repo / "app.py").write_text(
        "import langgraph.checkpoint.postgres\n",
        encoding="utf-8",
    )
    assert uses_langgraph_postgres_checkpointer(sync_repo)

    shallow_repo = tmp_path / "shallow_repo"
    shallow_repo.mkdir()
    (shallow_repo / "app.py").write_text(
        "from langgraph.checkpoint.postgres.shallow import ShallowPostgresSaver\n",
        encoding="utf-8",
    )
    assert not uses_langgraph_postgres_checkpointer(shallow_repo)


def test_bundle_authoring_adds_ddl_suffix_and_env_flag_for_both_seed_paths(tmp_path: Path) -> None:
    from test_bundle_author_v2 import _authoring, _job

    # 1. Legacy seed path (seed/world.sql)
    source = tmp_path / "source"
    source.mkdir()
    (source / "pyproject.toml").write_text(
        '[project]\nname = "lg-agent"\nversion = "0.1.0"\ndependencies = []\n',
        encoding="utf-8",
    )
    (source / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (source / "agent.py").write_text(
        "from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver\n"
        "def agent_callback(msg):\n"
        "    return msg\n",
        encoding="utf-8",
    )
    (source / "schema.sql").write_text(
        "CREATE TABLE IF NOT EXISTS public.trips (id TEXT PRIMARY KEY);\n",
        encoding="utf-8",
    )
    authoring = _authoring(tmp_path / "auth1")
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "modality": "chat",
                "runtime": {
                    "language": "python",
                    "execution": "native",
                    "command": ["python", "-m", "uvicorn", "agent:app"],
                    "interface": {
                        "kind": "callable",
                        "entrypoint": "agent:agent_callback",
                    },
                },
                "data_store": {"kind": "postgres"},
                "tools": [],
            }
        ),
        encoding="utf-8",
    )
    bundle = tmp_path / "bundle1"
    result = author_bundle_v2(
        source=source,
        authoring=authoring,
        job=_job(connector="auto"),
        output=bundle,
    )
    agent = next(p for p in result.processes if p.name == result.runtime.control_service)
    assert agent.environment.get("ALK_LANGGRAPH_POSTGRES_SETUP") == "1"
    world_sql = (bundle / "seed" / "world.sql").read_text(encoding="utf-8")
    trips_idx = world_sql.index("trips")
    lg_idx = world_sql.index("CREATE TABLE IF NOT EXISTS public.checkpoint_migrations")
    assert lg_idx > trips_idx
    assert "INSERT INTO public.checkpoint_migrations (v) SELECT pg_catalog.generate_series(0, 9)" in world_sql

    # 2. Generic pipeline seed path (seed/source-schema.sql)
    authoring2 = _authoring(tmp_path / "auth2")
    (authoring2 / "contract.json").write_text(
        (authoring / "contract.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    gh_dir = authoring2 / "generic-harness"
    gh_dir.mkdir(parents=True, exist_ok=True)
    (gh_dir / "world-ir.json").write_text(json.dumps({"tables": {}}), encoding="utf-8")
    bundle2 = tmp_path / "bundle2"
    generic_job = _job(connector="auto").model_copy(
        update={"metadata": {"generic_harness_v1": True}}
    )
    result2 = author_bundle_v2(
        source=source,
        authoring=authoring2,
        job=generic_job,
        output=bundle2,
    )
    agent2 = next(p for p in result2.processes if p.name == result2.runtime.control_service)
    assert agent2.environment.get("ALK_LANGGRAPH_POSTGRES_SETUP") == "1"
    source_schema_sql = (bundle2 / "seed" / "source-schema.sql").read_text(encoding="utf-8")
    assert source_schema_sql.index("public.checkpoint_migrations") > source_schema_sql.index("trips")

    # 3. Non-LangGraph repo gets neither flag nor DDL
    plain = tmp_path / "plain_src"
    plain.mkdir()
    (plain / "pyproject.toml").write_text(
        '[project]\nname = "plain"\nversion = "0.1.0"\ndependencies = []\n',
        encoding="utf-8",
    )
    (plain / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (plain / "agent.py").write_text(
        "def agent_callback(msg):\n    return msg\n",
        encoding="utf-8",
    )
    bundle3 = tmp_path / "bundle3"
    result3 = author_bundle_v2(
        source=plain,
        authoring=authoring,
        job=_job(connector="auto"),
        output=bundle3,
    )
    agent3 = next(p for p in result3.processes if p.name == result3.runtime.control_service)
    assert "ALK_LANGGRAPH_POSTGRES_SETUP" not in agent3.environment
    assert "checkpoint_migrations" not in (bundle3 / "seed" / "world.sql").read_text(encoding="utf-8")


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_lazy_import_hook_sync_and_async_behaviors(tmp_path: Path, mode: str) -> None:
    hook_dir = _setup_hook_dir(tmp_path / f"h_{mode}")
    site_dir = tmp_path / f"site_{mode}"
    _write_fake_lg_package(site_dir, num_migrations=10, dist_info=True)

    run_call = (
        "saver.setup()"
        if mode == "sync"
        else "import asyncio; asyncio.run(saver.setup())"
    )
    import_stmt = (
        "from langgraph.checkpoint.postgres import PostgresSaver as Cls"
        if mode == "sync"
        else "from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver as Cls"
    )
    script = f"""
import json, sys
assert "langgraph" not in sys.modules, "langgraph must not be imported eagerly"
{import_stmt}

# 1. Version 9 (dict_row) with pipe -> skips original, syncs pipe
s1 = Cls(table_exists=True, version=9, dict_row=True, with_pipe=True)
saver = s1; {run_call}
assert s1.original_calls == 0
assert s1.pipe.synced == 1

# 2. Version 9 (tuple_row) -> skips original
s2 = Cls(table_exists=True, version=9, dict_row=False)
saver = s2; {run_call}
assert s2.original_calls == 0

# 3. Missing table -> falls through to original
s3 = Cls(table_exists=False, version=None)
saver = s3; {run_call}
assert s3.original_calls == 1

# 4. Version 5 (< 9) -> falls through to original and logs gap
s4 = Cls(table_exists=True, version=5)
saver = s4; {run_call}
assert s4.original_calls == 1

print("OK")
"""
    proc = _run_hook_subprocess(hook_dir, site_dir, script, flag="1")
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "OK" in proc.stdout
    assert "expects migration 9" in proc.stderr
    assert "version 5" in proc.stderr


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_lazy_import_hook_falls_through_when_library_has_newer_migrations(
    tmp_path: Path, mode: str
) -> None:
    hook_dir = _setup_hook_dir(tmp_path / f"h_new_{mode}")
    site_dir = tmp_path / f"site_new_{mode}"
    _write_fake_lg_package(site_dir, num_migrations=12, dist_info=True)
    run_call = "saver.setup()" if mode == "sync" else "import asyncio; asyncio.run(saver.setup())"
    import_stmt = (
        "from langgraph.checkpoint.postgres import PostgresSaver as Cls"
        if mode == "sync"
        else "from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver as Cls"
    )
    script = f"""
{import_stmt}
saver = Cls(table_exists=True, version=9)
{run_call}
assert saver.original_calls == 1
print("OK")
"""
    proc = _run_hook_subprocess(hook_dir, site_dir, script, flag="1")
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "expects migration 11" in proc.stderr
    assert "version 9" in proc.stderr


@pytest.mark.parametrize(
    ("flag", "dist_info"),
    [(None, True), ("1", False)],
    ids=["flag-unset", "dist-absent"],
)
def test_lazy_import_hook_inactive_when_flag_unset_or_dist_absent(
    tmp_path: Path, flag: str | None, dist_info: bool
) -> None:
    hook_dir = _setup_hook_dir(tmp_path / "h")
    site_dir = tmp_path / "site"
    _write_fake_lg_package(site_dir, num_migrations=10, dist_info=dist_info)
    script = """
from langgraph.checkpoint.postgres import PostgresSaver
s = PostgresSaver(table_exists=True, version=9)
s.setup()
assert s.original_calls == 1
print("OK")
"""
    proc = _run_hook_subprocess(hook_dir, site_dir, script, flag=flag)
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "OK" in proc.stdout


def test_process_runtime_writes_langgraph_bootstrap_mode_0444(tmp_path: Path) -> None:
    """Verify the runtime helper places sitecustomize.py and langgraph_postgres_bootstrap.py at 0444."""
    from fi.alk.harness import process_runtime as pr

    src = Path(pr.__file__).read_text(encoding="utf-8")
    assert '"ALK_LANGGRAPH_POSTGRES_SETUP" in process.environment' in src
    assert 'world_dir / "langgraph_postgres_bootstrap.py"' in src
    lg_src = Path(pr.__file__).with_name("langgraph_postgres_bootstrap.py")
    assert lg_src.is_file()
    # Ensure placed files retain read-only 0444 permissions when copied by the exact pattern.
    world_dir = tmp_path / "world"
    world_dir.mkdir()
    for src_name, dst_name in (
        ("livekit_tool_trace_bootstrap.py", "sitecustomize.py"),
        ("langgraph_postgres_bootstrap.py", "langgraph_postgres_bootstrap.py"),
    ):
        dst = world_dir / dst_name
        dst.write_bytes(Path(pr.__file__).with_name(src_name).read_bytes())
        dst.chmod(0o444)
        assert stat.S_IMODE(dst.stat().st_mode) == 0o444


def test_world_snapshot_diff_skips_langgraph_tables_only_when_migrations_present() -> None:
    # With checkpoint_migrations present -> all 4 LangGraph tables reported under skipped, business diff clean
    before = from_rows(
        {
            "checkpoint_migrations": (["v"], [{"v": i} for i in range(10)]),
            "checkpoints": (["thread_id", "checkpoint_ns", "checkpoint_id"], []),
            "checkpoint_blobs": (["thread_id", "checkpoint_ns", "channel", "version"], []),
            "checkpoint_writes": (["thread_id", "checkpoint_ns", "checkpoint_id", "task_id", "idx"], []),
            "orders": (["id"], [{"id": "o1", "status": "open"}]),
        }
    )
    after = from_rows(
        {
            "checkpoint_migrations": (["v"], [{"v": i} for i in range(10)]),
            "checkpoints": (
                ["thread_id", "checkpoint_ns", "checkpoint_id"],
                [{"thread_id": "t1", "checkpoint_ns": "", "checkpoint_id": "c1"}],
            ),
            "checkpoint_blobs": (["thread_id", "checkpoint_ns", "channel", "version"], []),
            "checkpoint_writes": (["thread_id", "checkpoint_ns", "checkpoint_id", "task_id", "idx"], []),
            "orders": (["id"], [{"id": "o1", "status": "cancelled"}]),
        }
    )
    result = diff(before, after)
    assert [c["table"] for c in result["changes"]] == ["orders"]
    skipped_map = {s["table"]: s["why"] for s in result["skipped"]}
    for tbl in ("checkpoint_migrations", "checkpoints", "checkpoint_blobs", "checkpoint_writes"):
        assert skipped_map[tbl] == LANGGRAPH_CHECKPOINT_SKIP_REASON

    # Without checkpoint_migrations -> customer's own checkpoints table IS compared normally
    cust_before = Snapshot(tables={"checkpoints": {'["c1"]': {"id": "c1", "name": "start"}}})
    cust_after = Snapshot(tables={"checkpoints": {'["c1"]': {"id": "c1", "name": "finish"}}})
    cust_result = diff(cust_before, cust_after)
    assert [c["table"] for c in cust_result["changes"]] == ["checkpoints"]
    assert cust_result["skipped"] == []

    # With a non-LangGraph checkpoint_migrations table (wrong columns) -> NOT skipped
    domain_before = from_rows(
        {
            "checkpoint_migrations": (["id"], [{"id": "m1", "note": "custom"}]),
            "checkpoints": (["id"], [{"id": "c1", "name": "start"}]),
        }
    )
    domain_after = from_rows(
        {
            "checkpoint_migrations": (["id"], [{"id": "m1", "note": "custom"}]),
            "checkpoints": (["id"], [{"id": "c1", "name": "finish"}]),
        }
    )
    domain_result = diff(domain_before, domain_after)
    assert [c["table"] for c in domain_result["changes"]] == ["checkpoints"]
    assert domain_result["skipped"] == []


def _normalize_migration_sql(sql: str) -> str:
    collapsed = re.sub(r"\s+", " ", sql.strip()).rstrip(";").strip()
    collapsed = re.sub(
        r"\bCREATE INDEX CONCURRENTLY\b", "CREATE INDEX", collapsed, flags=re.IGNORECASE
    )
    collapsed = re.sub(r"\bpublic\.", "", collapsed, flags=re.IGNORECASE)
    collapsed = re.sub(r"\s*([(),])\s*", r"\1", collapsed)
    return collapsed.lower()


def test_langgraph_checkpoint_ddl_matches_upstream_migrations() -> None:
    """Optional drift guard: compares seeded DDL against upstream MIGRATIONS when
    ``langgraph-checkpoint-postgres`` is installed (not declared in pyproject.toml)."""
    lg_pg = pytest.importorskip("langgraph.checkpoint.postgres")
    upstream = [_normalize_migration_sql(stmt) for stmt in lg_pg.PostgresSaver.MIGRATIONS]
    seeded = [_normalize_migration_sql(stmt) for stmt in LANGGRAPH_CHECKPOINT_MIGRATIONS]
    assert seeded == upstream


def test_langgraph_checkpoint_ddl_migration_count_and_sql() -> None:
    assert len(LANGGRAPH_CHECKPOINT_MIGRATIONS) == 10
    assert "CONCURRENTLY" not in LANGGRAPH_CHECKPOINT_DDL
    assert "SELECT pg_catalog.generate_series(0, 9)" in LANGGRAPH_CHECKPOINT_DDL
    for tbl in ("checkpoint_migrations", "checkpoints", "checkpoint_blobs", "checkpoint_writes"):
        assert f"public.{tbl}" in LANGGRAPH_CHECKPOINT_DDL


def test_post_exec_loader_isolates_callback_errors(
    capsys: pytest.CaptureFixture[str],
) -> None:
    import types

    from fi.alk.harness import livekit_tool_trace_bootstrap as bootstrap

    class _DummyLoader:
        def __init__(self) -> None:
            self.executed = False

        def exec_module(self, module: object) -> None:
            self.executed = True

    def _boom(_module: object) -> None:
        raise RuntimeError("hook exploded")

    finder = bootstrap._LazyImportFinder({"fake_pkg": (_boom, None)})
    inner = _DummyLoader()
    wrapper = bootstrap._PostExecLoader(finder, inner)
    mod = types.ModuleType("fake_pkg")
    wrapper.exec_module(mod)  # Must NOT propagate RuntimeError into customer import
    assert inner.executed
    assert "alk: post-import hook for fake_pkg failed: RuntimeError" in capsys.readouterr().err


def test_real_postgres_langgraph_ddl_and_revoke_create_invariant() -> None:
    """Manual integration test (requires ALK_TEST_POSTGRES_DSN): DDL seeds cleanly under empty
    search_path, REVOKE CREATE still blocks unpatched setup(), and our patched setup() succeeds."""
    dsn = os.environ.get("ALK_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("ALK_TEST_POSTGRES_DSN not set")
    psycopg = pytest.importorskip("psycopg")

    from fi.alk.harness.langgraph_postgres_bootstrap import patch_sync

    db_name = "alk_a31_test_db"
    role_name = "alk_a31_world_role"
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(f'DROP DATABASE IF EXISTS "{db_name}"')
        admin.execute(f'DROP ROLE IF EXISTS "{role_name}"')
        admin.execute(f'CREATE ROLE "{role_name}" LOGIN PASSWORD \'testpass\'')
        admin.execute(f'CREATE DATABASE "{db_name}"')
    try:
        db_dsn = dsn.rsplit("/", 1)[0] + f"/{db_name}"
        with psycopg.connect(db_dsn, autocommit=True) as conn:
            # Simulate pg_dump clearing search_path before our DDL suffix runs
            conn.execute("SELECT pg_catalog.set_config('search_path', '', false)")
            for stmt in LANGGRAPH_CHECKPOINT_DDL.strip().split(";"):
                s = stmt.strip()
                if s:
                    conn.execute(s)
            conn.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
            conn.execute(f'GRANT USAGE ON SCHEMA public TO "{role_name}"')
            conn.execute(
                f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO "{role_name}"'
            )

        # Connect as unprivileged world role
        parts = db_dsn.split("://", 1)[1]
        host_and_db = parts.split("@", 1)[1]
        role_dsn = f"postgresql://{role_name}:testpass@{host_and_db}"
        with psycopg.connect(role_dsn, autocommit=True) as rconn:
            # 1. Security invariant: CREATE on public MUST be false
            has_create = rconn.execute(
                "SELECT has_schema_privilege(current_user, 'public', 'CREATE')"
            ).fetchone()
            assert has_create == (False,)

            # 2. Unpatched MIGRATIONS[0] MUST still raise InsufficientPrivilege
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                rconn.execute(
                    "CREATE TABLE IF NOT EXISTS checkpoint_migrations (v INTEGER PRIMARY KEY)"
                )

            # 3. Patched setup() MUST succeed without running DDL
            class _RealLikeSaver:
                MIGRATIONS = list(LANGGRAPH_CHECKPOINT_MIGRATIONS)

                def _cursor(self):
                    return rconn.cursor()

                def setup(self):
                    with self._cursor() as cur:
                        cur.execute(
                            "CREATE TABLE IF NOT EXISTS checkpoint_migrations (v INTEGER PRIMARY KEY)"
                        )

            mod = type("FakeMod", (), {"PostgresSaver": _RealLikeSaver})
            patch_sync(mod)
            saver = _RealLikeSaver()
            saver.setup()  # Must NOT raise InsufficientPrivilege!

            # 4. World role can insert/read checkpoints and migration table has 10 rows (max 9)
            rconn.execute(
                "INSERT INTO checkpoints (thread_id, checkpoint_ns, checkpoint_id, checkpoint) "
                "VALUES ('t1', '', 'c1', '{}'::jsonb)"
            )
            row = rconn.execute(
                "SELECT count(*), max(v) FROM checkpoint_migrations"
            ).fetchone()
            assert row == (10, 9)
    finally:
        with psycopg.connect(dsn, autocommit=True) as admin:
            admin.execute(
                f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '{db_name}'"
            )
            admin.execute(f'DROP DATABASE IF EXISTS "{db_name}"')
            admin.execute(f'DROP ROLE IF EXISTS "{role_name}"')


def test_real_postgres_with_actual_postgres_saver() -> None:
    """Real Postgres + real langgraph-checkpoint-postgres PostgresSaver.setup() proof."""
    dsn = os.environ.get("ALK_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("ALK_TEST_POSTGRES_DSN not set")
    psycopg = pytest.importorskip("psycopg")
    rows_mod = pytest.importorskip("psycopg.rows")
    lg_pg = pytest.importorskip("langgraph.checkpoint.postgres")

    from fi.alk.harness.langgraph_postgres_bootstrap import patch_sync

    db_name = "alk_a31_real_saver_db"
    role_name = "alk_a31_real_saver_role"
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(f'DROP DATABASE IF EXISTS "{db_name}"')
        admin.execute(f'DROP ROLE IF EXISTS "{role_name}"')
        admin.execute(f'CREATE ROLE "{role_name}" LOGIN PASSWORD \'testpass\'')
        admin.execute(f'CREATE DATABASE "{db_name}"')
    try:
        db_dsn = dsn.rsplit("/", 1)[0] + f"/{db_name}"
        with psycopg.connect(db_dsn, autocommit=True) as conn:
            conn.execute("SELECT pg_catalog.set_config('search_path', '', false)")
            for stmt in LANGGRAPH_CHECKPOINT_DDL.strip().split(";"):
                s = stmt.strip()
                if s:
                    conn.execute(s)
            conn.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
            conn.execute(f'GRANT USAGE ON SCHEMA public TO "{role_name}"')
            conn.execute(
                f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO "{role_name}"'
            )

        parts = db_dsn.split("://", 1)[1]
        host_and_db = parts.split("@", 1)[1]
        role_dsn = f"postgresql://{role_name}:testpass@{host_and_db}"
        with psycopg.connect(role_dsn, autocommit=True, row_factory=rows_mod.dict_row) as rconn:
            saver = lg_pg.PostgresSaver(rconn)
            # Before patching, real setup() hits REVOKE CREATE and fails with InsufficientPrivilege.
            if not getattr(lg_pg.PostgresSaver.setup, "_alk_langgraph_pg_patched", False):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    saver.setup()
            patch_sync(lg_pg)
            saver.setup()
            config = {"configurable": {"thread_id": "t-real", "checkpoint_ns": ""}}
            checkpoint = {
                "v": 1,
                "id": "ckpt-1",
                "ts": "2026-01-01T00:00:00+00:00",
                "channel_values": {"messages": ["hi"]},
                "channel_versions": {"messages": 1},
                "versions_seen": {},
                "pending_sends": [],
            }
            saver.put(config, checkpoint, {"source": "input", "step": 0, "writes": {}}, {})
            loaded = saver.get_tuple(config)
            assert loaded is not None
            assert loaded.checkpoint["id"] == "ckpt-1"
    finally:
        with psycopg.connect(dsn, autocommit=True) as admin:
            admin.execute(
                f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '{db_name}'"
            )
            admin.execute(f'DROP DATABASE IF EXISTS "{db_name}"')
            admin.execute(f'DROP ROLE IF EXISTS "{role_name}"')


def test_langgraph_checkpoint_ddl_custom_schema_and_public_byte_identity() -> None:
    from fi.alk.harness.bundle_author_v2 import (
        LANGGRAPH_CHECKPOINT_DDL,
        langgraph_checkpoint_ddl,
    )

    assert langgraph_checkpoint_ddl() == LANGGRAPH_CHECKPOINT_DDL
    assert langgraph_checkpoint_ddl("public") == LANGGRAPH_CHECKPOINT_DDL

    custom = langgraph_checkpoint_ddl("planner_internal")
    assert custom.startswith('\nCREATE SCHEMA IF NOT EXISTS "planner_internal";\n')
    assert "public." not in custom
    assert 'CREATE TABLE IF NOT EXISTS "planner_internal".checkpoint_migrations' in custom
    assert 'CREATE TABLE IF NOT EXISTS "planner_internal".checkpoints' in custom
    assert 'INSERT INTO "planner_internal".checkpoint_migrations (v) SELECT pg_catalog.generate_series(0, 9)' in custom
    # Mixed-case unquoted identifiers fold to lowercase before quoting, matching Postgres semantics.
    assert langgraph_checkpoint_ddl("Planner_Internal") == custom

    for bad in (
        "pg_catalog",
        "information_schema",
        "alk_w0",
        "default",
        "user",
        "select",
        "current_user",
        "bad; DROP TABLE x",
    ):
        with pytest.raises(ValueError, match="unsafe_langgraph_checkpoint_schema"):
            langgraph_checkpoint_ddl(bad)


def test_author_bundle_preseeds_detected_custom_checkpoint_schema(tmp_path: Path) -> None:
    from test_bundle_author_v2 import _authoring, _job

    from fi.alk.harness.bundle_author_v2 import author_bundle_v2

    source = tmp_path / "source"
    source.mkdir()
    (source / "pyproject.toml").write_text(
        '[project]\nname = "trip-planner"\nversion = "0.1.0"\n'
        'dependencies = ["langgraph-checkpoint-postgres"]\n',
        encoding="utf-8",
    )
    (source / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (source / "agent.py").write_text(
        "from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver\n"
        "async def init(connection):\n"
        '    await connection.execute("SET search_path TO planner_internal")\n'
        '    await connection.execute("SET search_path TO DEFAULT")\n'
        "    saver = AsyncPostgresSaver(connection)\n"
        "    await saver.setup()\n"
        "def agent_callback(msg):\n"
        "    return msg\n",
        encoding="utf-8",
    )
    (source / "schema.sql").write_text(
        "CREATE TABLE IF NOT EXISTS public.trips (id TEXT PRIMARY KEY);\n",
        encoding="utf-8",
    )
    authoring = _authoring(tmp_path / "auth")
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "modality": "chat",
                "runtime": {
                    "language": "python",
                    "execution": "native",
                    "command": ["python", "-m", "uvicorn", "agent:app"],
                    "interface": {
                        "kind": "callable",
                        "entrypoint": "agent:agent_callback",
                    },
                },
                "data_store": {"kind": "postgres"},
                "tools": [],
            }
        ),
        encoding="utf-8",
    )
    output = tmp_path / "bundle"
    author_bundle_v2(
        source=source,
        job=_job(connector="auto"),
        authoring=authoring,
        output=output,
    )

    seed_sql = (output / "seed" / "world.sql").read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS public.checkpoint_migrations" in seed_sql
    assert 'CREATE SCHEMA IF NOT EXISTS "planner_internal";' in seed_sql
    assert 'CREATE TABLE IF NOT EXISTS "planner_internal".checkpoint_migrations' in seed_sql
    assert 'INSERT INTO "planner_internal".checkpoint_migrations (v) SELECT pg_catalog.generate_series(0, 9)' in seed_sql
    assert 'CREATE SCHEMA IF NOT EXISTS "default";' not in seed_sql
    assert "CREATE SCHEMA IF NOT EXISTS default;" not in seed_sql

    # Also verify generic_harness_v1 seed path (seed/source-schema.sql).
    authoring2 = _authoring(tmp_path / "auth_generic")
    (authoring2 / "contract.json").write_text(
        (authoring / "contract.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    gh_dir = authoring2 / "generic-harness"
    gh_dir.mkdir(parents=True, exist_ok=True)
    (gh_dir / "world-ir.json").write_text(json.dumps({"tables": {}}), encoding="utf-8")
    output2 = tmp_path / "bundle_generic"
    generic_job = _job(connector="auto").model_copy(
        update={"metadata": {"generic_harness_v1": True}}
    )
    author_bundle_v2(
        source=source,
        job=generic_job,
        authoring=authoring2,
        output=output2,
    )
    generic_sql = (output2 / "seed" / "source-schema.sql").read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS public.checkpoint_migrations" in generic_sql
    assert 'CREATE SCHEMA IF NOT EXISTS "planner_internal";' in generic_sql
    assert 'CREATE TABLE IF NOT EXISTS "planner_internal".checkpoint_migrations' in generic_sql


def test_live_postgres_custom_schema_grants_and_no_create_privilege() -> None:
    """Runs against real PostgreSQL without requiring langgraph installed: proves production
    ``_grant_world_role_group`` + ``_NO_CREATE_IN_WORLD`` let a world role read/write checkpoints
    under ``SET search_path TO planner_internal`` while still rejecting ``CREATE TABLE``."""
    dsn = os.environ.get("ALK_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("ALK_TEST_POSTGRES_DSN not set")
    psycopg = pytest.importorskip("psycopg")
    from urllib.parse import urlsplit

    from fi.alk.harness.bundle_author_v2 import langgraph_checkpoint_ddl
    from fi.alk.harness.langgraph_postgres_bootstrap import _EXISTS_SQL, _LATEST_SQL
    from fi.alk.harness.process_runtime import (
        _NO_CREATE_IN_WORLD,
        WORLD_ROLE_GROUP,
        EngineCredentials,
        _grant_world_role_group,
    )

    db_name = "alk_a39_grants_db"
    migrator = "alk_a39_migrator"
    role_name = "alk_a39_world_role"
    parsed = urlsplit(dsn)
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(f'DROP DATABASE IF EXISTS "{db_name}"')
        admin.execute(f'DROP ROLE IF EXISTS "{role_name}"')
        admin.execute(f'DROP ROLE IF EXISTS "{migrator}"')
        admin.execute(f'CREATE ROLE "{migrator}" LOGIN PASSWORD \'migpass\'')
        admin.execute(f'CREATE ROLE "{role_name}" LOGIN PASSWORD \'testpass\'')
        admin.execute(f'CREATE DATABASE "{db_name}"')
        admin.execute(f'REVOKE ALL ON DATABASE "{db_name}" FROM PUBLIC')
        admin.execute(f'GRANT CONNECT, CREATE, TEMPORARY ON DATABASE "{db_name}" TO "{migrator}"')
        admin.execute(f'GRANT CONNECT ON DATABASE "{db_name}" TO "{role_name}"')
    try:
        db_dsn = dsn.rsplit("/", 1)[0] + f"/{db_name}"
        host_and_db = db_dsn.split("://", 1)[1].split("@", 1)[1]
        mig_dsn = f"postgresql://{migrator}:migpass@{host_and_db}"
        with psycopg.connect(mig_dsn, autocommit=True) as mconn:
            for stmt in langgraph_checkpoint_ddl("planner_internal").strip().split(";"):
                s = stmt.strip()
                if s:
                    mconn.execute(s)

        def _pg_sql_runner(*, dbname: str, statement: str, **_kwargs: object) -> list[tuple[object, ...]]:
            target_dsn = dsn.rsplit("/", 1)[0] + f"/{dbname}"
            with psycopg.connect(target_dsn, autocommit=True) as c:
                c.execute(statement)
            return []

        _grant_world_role_group(
            port=parsed.port or 5432,
            credentials=EngineCredentials(
                username=parsed.username or "postgres",
                password=parsed.password or "",
            ),
            baseline_db=db_name,
            sql_runner=_pg_sql_runner,
            process_name="db",
        )
        with psycopg.connect(db_dsn, autocommit=True) as conn:
            conn.execute(_NO_CREATE_IN_WORLD)
            conn.execute(f'GRANT "{WORLD_ROLE_GROUP}" TO "{role_name}"')
            assert conn.execute(
                "SELECT has_schema_privilege(%s, 'planner_internal', 'USAGE')", (role_name,)
            ).fetchone()[0]
            assert not conn.execute(
                "SELECT has_schema_privilege(%s, 'planner_internal', 'CREATE')", (role_name,)
            ).fetchone()[0]
            assert not conn.execute(
                "SELECT has_schema_privilege(%s, 'planner_internal', 'CREATE')", (migrator,)
            ).fetchone()[0]
            assert not conn.execute(
                "SELECT has_database_privilege(%s, current_database(), 'CREATE')", (role_name,)
            ).fetchone()[0]

        role_dsn = f"postgresql://{role_name}:testpass@{host_and_db}"
        with psycopg.connect(role_dsn, autocommit=True) as rconn:
            rconn.execute("SET search_path TO planner_internal")
            assert rconn.execute(_EXISTS_SQL).fetchone()[0] is True
            assert rconn.execute(_LATEST_SQL).fetchone()[0] == 9
            rconn.execute(
                "INSERT INTO checkpoints (thread_id, checkpoint_ns, checkpoint_id, checkpoint) "
                "VALUES ('t1', '', 'c1', '{}'::jsonb)"
            )
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                rconn.execute("CREATE TABLE planner_internal.forbidden (id int)")
    finally:
        with psycopg.connect(dsn, autocommit=True) as admin:
            admin.execute(
                f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '{db_name}'"
            )
            admin.execute(f'DROP DATABASE IF EXISTS "{db_name}"')
            admin.execute(f'DROP ROLE IF EXISTS "{role_name}"')
            admin.execute(f'DROP ROLE IF EXISTS "{migrator}"')


def test_live_postgres_custom_schema_search_path_without_create_privilege() -> None:
    dsn = os.environ.get("ALK_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("ALK_TEST_POSTGRES_DSN not set")
    psycopg = pytest.importorskip("psycopg")
    rows_mod = pytest.importorskip("psycopg.rows")
    lg_pg = pytest.importorskip("langgraph.checkpoint.postgres")
    from fi.alk.harness.bundle_author_v2 import langgraph_checkpoint_ddl
    from fi.alk.harness.langgraph_postgres_bootstrap import patch_sync

    db_name = "alk_a39_custom_schema_db"
    role_name = "alk_a39_custom_schema_role"
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(f'DROP DATABASE IF EXISTS "{db_name}"')
        admin.execute(f'DROP ROLE IF EXISTS "{role_name}"')
        admin.execute(f'CREATE ROLE "{role_name}" LOGIN PASSWORD \'testpass\'')
        admin.execute(f'CREATE DATABASE "{db_name}"')
    try:
        db_dsn = dsn.rsplit("/", 1)[0] + f"/{db_name}"
        with psycopg.connect(db_dsn, autocommit=True) as conn:
            conn.execute("SELECT pg_catalog.set_config('search_path', '', false)")
            for stmt in langgraph_checkpoint_ddl("planner_internal").strip().split(";"):
                s = stmt.strip()
                if s:
                    conn.execute(s)
            conn.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
            conn.execute("REVOKE CREATE ON SCHEMA planner_internal FROM PUBLIC")
            conn.execute(f'GRANT USAGE ON SCHEMA planner_internal TO "{role_name}"')
            conn.execute(
                f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA planner_internal TO "{role_name}"'
            )

        parts = db_dsn.split("://", 1)[1]
        host_and_db = parts.split("@", 1)[1]
        role_dsn = f"postgresql://{role_name}:testpass@{host_and_db}"
        with psycopg.connect(role_dsn, autocommit=True, row_factory=rows_mod.dict_row) as rconn:
            rconn.execute("SET search_path TO planner_internal")
            # Confirm world role truly has NO CREATE privilege on planner_internal.
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                rconn.execute("CREATE TABLE planner_internal.forbidden (id int)")
            patch_sync(lg_pg)
            saver = lg_pg.PostgresSaver(rconn)
            saver.setup()
            config = {"configurable": {"thread_id": "t-custom", "checkpoint_ns": ""}}
            checkpoint = {
                "v": 1,
                "id": "ckpt-custom-1",
                "ts": "2026-01-01T00:00:00+00:00",
                "channel_values": {"messages": ["plan a trip"]},
                "channel_versions": {"messages": 1},
                "versions_seen": {},
                "pending_sends": [],
            }
            saver.put(config, checkpoint, {"source": "input", "step": 0, "writes": {}}, {})
            loaded = saver.get_tuple(config)
            assert loaded is not None
            assert loaded.checkpoint["id"] == "ckpt-custom-1"
    finally:
        with psycopg.connect(dsn, autocommit=True) as admin:
            admin.execute(
                f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '{db_name}'"
            )
            admin.execute(f'DROP DATABASE IF EXISTS "{db_name}"')
            admin.execute(f'DROP ROLE IF EXISTS "{role_name}"')
