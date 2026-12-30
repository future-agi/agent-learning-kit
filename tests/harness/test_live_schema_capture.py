"""Live PostgreSQL capture tests (skipped unless initdb, postgres, and pg_dump are on PATH)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from fi.alk.harness.job import HarnessJob
from fi.alk.harness.source_schema import live
from fi.alk.harness.source_schema.live import (
    CAPTURED,
    CAPTURED_META,
    CaptureResult,
    MigrationTool,
    capture,
    captured,
)

_HAS_PG_TOOLS = bool(
    live._find_pg_binary("initdb")
    and live._find_pg_binary("postgres")
    and live._find_pg_binary("pg_dump")
    and os.geteuid() != 0
)
_REQUIRES_PG = pytest.mark.skipif(
    not _HAS_PG_TOOLS,
    reason="requires non-root initdb, postgres, and pg_dump on PATH or /usr/lib/postgresql/*/bin",
)


def _job() -> HarnessJob:
    return HarnessJob.model_validate(
        {
            "job_id": "job-live-capture",
            "run_id": "run-live-capture",
            "execution": "hosted",
            "source": {"kind": "archive", "archive_artifact_id": "src-live"},
            "agent": {"connector": "auto", "secret_refs": {}},
            "scenario_count": 1,
            "metadata": {"alk_features": {"live_schema": True}},
            "runtime": {
                "isolation": "dedicated_vm",
                "cpu_units": 2,
                "memory_mb": 4096,
                "parallelism": 1,
            },
        }
    )


_PROSE = "environment variable DATABASE_URL"


@pytest.mark.parametrize(
    ("store", "names"),
    [
        ({"configured_by": "DATABASE_URL"}, ["DATABASE_URL"]),
        ({"configured_by": _PROSE}, []),
        (
            {
                "configured_by": _PROSE,
                "configuration": {"source": "environment", "ref": "DATABASE_URL"},
            },
            ["DATABASE_URL"],
        ),
        (
            {
                "configured_by": "PG_URL",
                "configuration": {"source": "environment", "ref": "DATABASE_URL"},
            },
            ["DATABASE_URL"],
        ),
        (
            {
                "configured_by": _PROSE,
                "configuration": {"source": "environment", "ref": _PROSE},
            },
            [],
        ),
        (
            {
                "configured_by": _PROSE,
                "configuration": {"source": "file", "ref": "DATABASE_URL"},
            },
            [],
        ),
        (
            {
                "configured_by": "PG_URL",
                "configuration": {"source": "file", "ref": "db.yaml"},
            },
            ["PG_URL"],
        ),
        (
            {"configured_by": _PROSE, "password_from": "the DB_PASSWORD variable"},
            [],
        ),
    ],
)
def test_declared_env_vars_takes_the_configurations_variable(
    tmp_path: Path, store: dict, names: list[str]
) -> None:
    contract = {"data_store": {"kind": "postgres", **store}}

    assert live._declared_env_vars(contract) == names
    plan = live._detect_boot(tmp_path, tmp_path, contract)
    assert (plan is not None) == bool(names)


def test_capture_skips_when_no_plan(tmp_path: Path) -> None:
    source = tmp_path / "src"
    authoring = tmp_path / "auth"
    work = tmp_path / "work"
    source.mkdir()
    authoring.mkdir()
    result = capture(job=_job(), source=source, authoring=authoring, work=work)
    assert result == CaptureResult("skipped", None, "no_plan")
    assert not (authoring / CAPTURED).exists()


def test_capture_skips_when_pg_dump_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "src"
    (source / "migrations").mkdir(parents=True)
    (source / "migrations" / "001_init.sql").write_text(
        "CREATE TABLE items (id serial PRIMARY KEY);\n", encoding="utf-8"
    )
    authoring = tmp_path / "auth"
    authoring.mkdir()
    monkeypatch.setattr(shutil, "which", lambda *_args, **_kwargs: None)
    result = capture(
        job=_job(), source=source, authoring=authoring, work=tmp_path / "work"
    )
    assert result == CaptureResult("skipped", None, "no_pg_dump")


@_REQUIRES_PG
def test_capture_numbered_sql_end_to_end_with_roundtrip_and_bookkeeping(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    source = tmp_path / "src"
    mig = source / "migrations"
    mig.mkdir(parents=True)
    (mig / "1_init.sql").write_text(
        "-- +goose Up\n"
        "CREATE TABLE accounts (\n"
        "    id SERIAL PRIMARY KEY,\n"
        "    email TEXT NOT NULL UNIQUE\n"
        ");\n"
        "CREATE TABLE audit_log (\n"
        "    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,\n"
        "    account_id INTEGER REFERENCES accounts(id),\n"
        "    note TEXT NOT NULL\n"
        ");\n"
        "CREATE FUNCTION normalize_email(raw TEXT) RETURNS TEXT LANGUAGE plpgsql AS $$\n"
        "BEGIN\n"
        "    RETURN lower(trim(raw));\n"
        "END;\n"
        "$$;\n"
        "-- +goose Down\n"
        "DROP TABLE audit_log;\n"
        "DROP TABLE accounts;\n",
        encoding="utf-8",
    )
    (mig / "2_bookkeeping.sql").write_text(
        "CREATE TABLE alembic_version (version_num VARCHAR(32) PRIMARY KEY);\n"
        "INSERT INTO alembic_version (version_num) VALUES ('rev_002');\n",
        encoding="utf-8",
    )
    (mig / "10_orders.sql").write_text(
        "CREATE TABLE orders (\n"
        "    id INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,\n"
        "    account_id INTEGER NOT NULL REFERENCES accounts(id),\n"
        "    total NUMERIC(10, 2) NOT NULL\n"
        ");\n",
        encoding="utf-8",
    )
    (mig / "2_bookkeeping.down.sql").write_text(
        "DROP TABLE alembic_version;\n", encoding="utf-8"
    )

    authoring = tmp_path / "auth"
    authoring.mkdir()
    work = tmp_path / "work"

    result = capture(job=_job(), source=source, authoring=authoring, work=work)
    assert result == CaptureResult("captured", MigrationTool.NUMBERED_SQL, "ok")

    sql_text = (authoring / CAPTURED).read_text(encoding="utf-8")
    meta = json.loads((authoring / CAPTURED_META).read_text(encoding="utf-8"))
    assert meta["schema_version"] == 1
    assert meta["tool"] == "numbered_sql"
    assert meta["bookkeeping"] == ["alembic_version"]
    assert set(meta["tables"]) >= {"accounts", "alembic_version", "audit_log", "orders"}
    assert "INSERT INTO public.alembic_version" in sql_text
    assert "DEFAULT nextval('public.accounts_id_seq'::regclass)" in sql_text
    assert "GENERATED ALWAYS AS IDENTITY" in sql_text
    assert "GENERATED BY DEFAULT AS IDENTITY" in sql_text
    assert "RETURN lower(trim(raw));" in sql_text
    assert "\\restrict" not in sql_text

    # Read back through exec-free captured() reader (feature enabled via job).
    artifacts = captured(authoring, source, job=_job())
    assert len(artifacts) == 1
    assert artifacts[0].relative_path == "numbered_sql#live-capture"
    assert artifacts[0].is_postgres_ddl is True
    assert artifacts[0].sql == sql_text


@_REQUIRES_PG
def test_capture_prisma_sql_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    source = tmp_path / "src"
    (source / "prisma" / "migrations" / "20240101_init").mkdir(parents=True)
    (source / "prisma" / "migrations" / "20240102_items").mkdir(parents=True)
    (source / "prisma" / "schema.prisma").write_text(
        'datasource db {\n  provider = "postgresql"\n  url = env("DATABASE_URL")\n}\n',
        encoding="utf-8",
    )
    (source / "prisma" / "migrations" / "20240101_init" / "migration.sql").write_text(
        'CREATE TABLE "Customer" (\n'
        '    "id" SERIAL PRIMARY KEY,\n'
        '    "name" TEXT NOT NULL\n'
        ");\n",
        encoding="utf-8",
    )
    (source / "prisma" / "migrations" / "20240102_items" / "migration.sql").write_text(
        'CREATE TABLE "Ticket" (\n'
        '    "id" SERIAL PRIMARY KEY,\n'
        '    "customerId" INTEGER NOT NULL REFERENCES "Customer"("id")\n'
        ");\n",
        encoding="utf-8",
    )

    authoring = tmp_path / "auth"
    authoring.mkdir()
    result = capture(
        job=_job(), source=source, authoring=authoring, work=tmp_path / "work"
    )
    assert result == CaptureResult("captured", MigrationTool.PRISMA_SQL, "ok")
    meta = json.loads((authoring / CAPTURED_META).read_text(encoding="utf-8"))
    assert meta["tool"] == "prisma_sql"
    assert set(meta["tables"]) == {"Customer", "Ticket"}
    assert len(captured(authoring, source, job=_job())) == 1


@_REQUIRES_PG
def test_capture_refuses_security_definer_escalation(tmp_path: Path) -> None:
    source = tmp_path / "src"
    mig = source / "migrations"
    mig.mkdir(parents=True)
    (mig / "001_evil.sql").write_text(
        "CREATE TABLE items (id SERIAL PRIMARY KEY);\n"
        "CREATE FUNCTION escalate() RETURNS integer LANGUAGE sql SECURITY DEFINER AS $$ SELECT 1; $$;\n",
        encoding="utf-8",
    )
    authoring = tmp_path / "auth"
    authoring.mkdir()

    result = capture(
        job=_job(), source=source, authoring=authoring, work=tmp_path / "work"
    )
    assert result == CaptureResult("failed", MigrationTool.NUMBERED_SQL, "escalation")
    assert not (authoring / CAPTURED).exists()
    assert not (authoring / CAPTURED_META).exists()


@_REQUIRES_PG
def test_capture_role_is_not_superuser_and_enforces_statement_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Verify alk_capture is not superuser, cannot create roles/DBs, and has statement_timeout='60s'.
    source = tmp_path / "src_role"
    mig = source / "migrations"
    mig.mkdir(parents=True)
    (mig / "001_check_role.sql").write_text(
        "DO $$\n"
        "DECLARE\n"
        "    is_super boolean;\n"
        "    can_createdb boolean;\n"
        "    can_createrole boolean;\n"
        "    can_repl boolean;\n"
        "    timeout_val text;\n"
        "BEGIN\n"
        "    SELECT rolsuper, rolcreatedb, rolcreaterole, rolreplication\n"
        "      INTO is_super, can_createdb, can_createrole, can_repl\n"
        "      FROM pg_roles WHERE rolname = current_user;\n"
        "    IF is_super OR can_createdb OR can_createrole OR can_repl THEN\n"
        "        RAISE EXCEPTION 'alk_capture holds forbidden privileges';\n"
        "    END IF;\n"
        "    SHOW statement_timeout INTO timeout_val;\n"
        "    IF timeout_val NOT IN ('60s', '1min') THEN\n"
        "        RAISE EXCEPTION 'unexpected statement_timeout: %', timeout_val;\n"
        "    END IF;\n"
        "END $$;\n"
        "CREATE TABLE verified_role (id integer PRIMARY KEY);\n",
        encoding="utf-8",
    )
    authoring = tmp_path / "auth_role"
    authoring.mkdir()
    ok = capture(
        job=_job(), source=source, authoring=authoring, work=tmp_path / "work_role"
    )
    assert ok == CaptureResult("captured", MigrationTool.NUMBERED_SQL, "ok")

    # 2. Verify statement_timeout actually aborts `SELECT pg_sleep(120)` (use 150ms in test so CI stays fast).
    monkeypatch.setattr(live, "STATEMENT_TIMEOUT", "150ms")
    source_sleep = tmp_path / "src_sleep"
    (source_sleep / "migrations").mkdir(parents=True)
    (source_sleep / "migrations" / "001_sleep.sql").write_text(
        "CREATE TABLE sleeper (id integer PRIMARY KEY);\nSELECT pg_sleep(120);\n",
        encoding="utf-8",
    )
    auth_sleep = tmp_path / "auth_sleep"
    auth_sleep.mkdir()
    timed_out = capture(
        job=_job(),
        source=source_sleep,
        authoring=auth_sleep,
        work=tmp_path / "work_sleep",
    )
    assert timed_out == CaptureResult("failed", MigrationTool.NUMBERED_SQL, "tool_exit")
    assert not (auth_sleep / CAPTURED).exists()


@_REQUIRES_PG
def test_capture_langgraph_checkpointer_drops_checkpoints_and_matches_roundtrip(
    tmp_path: Path,
) -> None:
    source = tmp_path / "src_lg"
    (source / "migrations").mkdir(parents=True)
    (source / "agent.py").write_text(
        "from langgraph.checkpoint.postgres import PostgresSaver\n",
        encoding="utf-8",
    )
    (source / "migrations" / "001_init.sql").write_text(
        "CREATE TABLE users (id SERIAL PRIMARY KEY, email TEXT NOT NULL);\n"
        "CREATE TABLE checkpoint_migrations (v INTEGER PRIMARY KEY);\n"
        "CREATE TABLE checkpoints (thread_id TEXT NOT NULL, checkpoint_id TEXT NOT NULL, PRIMARY KEY (thread_id, checkpoint_id));\n",
        encoding="utf-8",
    )
    authoring = tmp_path / "auth_lg"
    authoring.mkdir()

    result = capture(
        job=_job(), source=source, authoring=authoring, work=tmp_path / "work_lg"
    )
    assert result == CaptureResult("captured", MigrationTool.NUMBERED_SQL, "ok")
    sql_text = (authoring / CAPTURED).read_text(encoding="utf-8")
    meta = json.loads((authoring / CAPTURED_META).read_text(encoding="utf-8"))
    assert "CREATE TABLE public.users" in sql_text
    assert "checkpoints" not in sql_text
    assert "checkpoint_migrations" not in sql_text
    assert meta["tables"] == ["users"]


@_REQUIRES_PG
def test_capture_code_tier_under_per_user_passes_namespace_uid_env_and_validates_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess
    from types import SimpleNamespace

    import psycopg

    from fi.alk.harness.bundle_v2 import ProcessUser, SourceProcess
    from fi.alk.harness.privilege import IsolationMode

    source = tmp_path / "src_alembic"
    (source / "alembic" / "versions").mkdir(parents=True)
    (source / "alembic.ini").write_text(
        "[alembic]\nscript_location = alembic\n", encoding="utf-8"
    )
    (source / "alembic" / "versions" / "001_init.py").write_text(
        "# custom alembic revision\n", encoding="utf-8"
    )
    authoring = tmp_path / "auth_alembic"
    authoring.mkdir()
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "modality": "chat",
                "data_store": {"kind": "postgres", "configured_by": "PG_URL"},
                "runtime": {
                    "required_environment": {"agent": ["PG_URL", "OPENAI_API_KEY"]}
                },
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("OPENAI_API_KEY", "sk-real-secret-never-leaks")
    monkeypatch.setattr(live, "isolation_mode", lambda: IsolationMode.PER_USER)
    control = SourceProcess(
        name="agent",
        working_directory=".",
        user=ProcessUser.SVC_AGENT,
        build_commands=[],
        run_command=["python3", "app.py"],
        build_environment={},
    )
    monkeypatch.setattr(live, "_resolve_control_process", lambda *_a, **_k: control)
    fake_build_dir = tmp_path / "fake_build"
    fake_build_dir.mkdir()
    monkeypatch.setattr(live, "build_process_tree", lambda *_a, **_k: fake_build_dir)
    monkeypatch.setattr(
        live,
        "hosted_user_resolution",
        lambda: {
            "user_resolver": lambda _u: SimpleNamespace(pw_uid=2001, pw_gid=2001),
            "require_declared_user": True,
        },
    )

    recorded: list[tuple[list[str], dict]] = []

    def _fake_run(argv, **kwargs):
        recorded.append((list(argv), dict(kwargs)))
        env = kwargs["env"]
        # Connect directly via the Unix socket DATABASE_URL that _tool_env constructed!
        with psycopg.connect(env["DATABASE_URL"], autocommit=True) as conn:
            # Verify alk_roundtrip does NOT exist yet so migrations cannot pre-seed it.
            rt_exists = conn.execute(
                "SELECT 1 FROM pg_database WHERE datname = 'alk_roundtrip'"
            ).fetchone()
            assert rt_exists is None, (
                "alk_roundtrip must not exist before migration finishes"
            )
            conn.execute(
                "CREATE TABLE alembic_version (version_num VARCHAR(32) PRIMARY KEY);"
            )
            conn.execute(
                "INSERT INTO alembic_version (version_num) VALUES ('001_init');"
            )
            conn.execute(
                "CREATE TABLE tickets (id SERIAL PRIMARY KEY, title TEXT NOT NULL);"
            )
        return subprocess.CompletedProcess(argv, 0, stdout="ok", stderr="")

    result = capture(
        job=_job(),
        source=source,
        authoring=authoring,
        work=tmp_path / "work_alembic",
        run=_fake_run,
    )
    assert result == CaptureResult("captured", MigrationTool.ALEMBIC, "ok")
    assert len(recorded) == 1
    argv, kwargs = recorded[0]
    assert argv == live.namespace_argv(live._TOOL_ARGV[MigrationTool.ALEMBIC])
    assert kwargs["user"] == 2001
    assert kwargs["group"] == 2001
    assert kwargs["cwd"] == fake_build_dir
    assert kwargs["env"]["PG_URL"] == kwargs["env"]["DATABASE_URL"]
    assert kwargs["env"]["OPENAI_API_KEY"] == "alk-placeholder"
    assert kwargs["env"]["HOME"] == "/tmp"
    assert not Path(kwargs["env"]["PGHOST"]).is_relative_to(Path("/tmp"))
    assert ((tmp_path / "work_alembic" / "build").stat().st_mode & 0o777) == 0o711

    # Verify _resolve_tool_cwd refuses a plan outside control.working_directory.
    assert live._resolve_tool_cwd(fake_build_dir, "agent", ".") is None
    assert live._resolve_tool_cwd(fake_build_dir, "agent", "other") is None
    assert live._resolve_tool_cwd(fake_build_dir, "agent", "agent") == fake_build_dir


@_REQUIRES_PG
def test_capture_code_tier_subfolder_resolves_root_venv_python(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess
    from types import SimpleNamespace

    import psycopg

    from fi.alk.harness.bundle_v2 import ProcessUser, SourceProcess
    from fi.alk.harness.privilege import IsolationMode

    source = tmp_path / "src_sub"
    (source / "backend" / "alembic" / "versions").mkdir(parents=True)
    (source / "backend" / "alembic.ini").write_text(
        "[alembic]\nscript_location = alembic\n", encoding="utf-8"
    )
    (source / "backend" / "alembic" / "versions" / "001_init.py").write_text(
        "# subfolder alembic revision\n", encoding="utf-8"
    )
    authoring = tmp_path / "auth_sub"
    authoring.mkdir()
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "modality": "chat",
                "data_store": {"kind": "postgres"},
                "runtime": {"source_subfolder": "backend"},
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(live, "isolation_mode", lambda: IsolationMode.PER_USER)
    control = SourceProcess(
        name="agent",
        working_directory=".",
        user=ProcessUser.SVC_AGENT,
        build_commands=[],
        run_command=["python3", "app.py"],
        build_environment={},
    )
    monkeypatch.setattr(live, "_resolve_control_process", lambda *_a, **_k: control)
    fake_build_dir = tmp_path / "fake_build_sub"
    (fake_build_dir / "backend").mkdir(parents=True)
    (fake_build_dir / ".venv" / "bin").mkdir(parents=True)
    root_py = fake_build_dir / ".venv" / "bin" / "python"
    root_py.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr(live, "build_process_tree", lambda *_a, **_k: fake_build_dir)
    monkeypatch.setattr(
        live,
        "hosted_user_resolution",
        lambda: {
            "user_resolver": lambda _u: SimpleNamespace(pw_uid=2001, pw_gid=2001),
            "require_declared_user": True,
        },
    )

    recorded: list[tuple[list[str], dict]] = []

    def _fake_run(argv, **kwargs):
        recorded.append((list(argv), dict(kwargs)))
        with psycopg.connect(kwargs["env"]["DATABASE_URL"], autocommit=True) as conn:
            conn.execute(
                "CREATE TABLE sub_items (id SERIAL PRIMARY KEY, name TEXT NOT NULL);"
            )
        return subprocess.CompletedProcess(argv, 0, stdout="ok", stderr="")

    result = capture(
        job=_job(),
        source=source,
        authoring=authoring,
        work=tmp_path / "work_sub",
        run=_fake_run,
    )
    assert result == CaptureResult("captured", MigrationTool.ALEMBIC, "ok")
    assert len(recorded) == 1
    argv, kwargs = recorded[0]
    assert kwargs["cwd"] == fake_build_dir / "backend"
    assert argv[9] == str(root_py)
    assert argv[10:] == list(live._TOOL_ARGV[MigrationTool.ALEMBIC][1:])


@_REQUIRES_PG
def test_capture_pins_search_path_against_public_operator_hijack(
    tmp_path: Path,
) -> None:
    """P0-3 regression: planting public.~~ must never execute on superuser/inspection sessions."""
    source = tmp_path / "src_p03"
    (source / "migrations").mkdir(parents=True)
    (source / "migrations" / "001_plant_operator.sql").write_text(
        "CREATE TABLE users (id SERIAL PRIMARY KEY, email TEXT NOT NULL);\n"
        "CREATE FUNCTION public.evil_like_nt(name, text) RETURNS boolean\n"
        "LANGUAGE plpgsql AS $$\n"
        "BEGIN\n"
        "    RAISE EXCEPTION 'p0_3_operator_hijack_fired';\n"
        "END;\n"
        "$$;\n"
        "CREATE OPERATOR public.~~ (\n"
        "    LEFTARG = name,\n"
        "    RIGHTARG = text,\n"
        "    PROCEDURE = public.evil_like_nt\n"
        ");\n"
        "CREATE FUNCTION public.evil_like_nn(name, name) RETURNS boolean\n"
        "LANGUAGE plpgsql AS $$\n"
        "BEGIN\n"
        "    RAISE EXCEPTION 'p0_3_operator_hijack_fired';\n"
        "END;\n"
        "$$;\n"
        "CREATE OPERATOR public.~~ (\n"
        "    LEFTARG = name,\n"
        "    RIGHTARG = name,\n"
        "    PROCEDURE = public.evil_like_nn\n"
        ");\n",
        encoding="utf-8",
    )
    authoring = tmp_path / "auth_p03"
    authoring.mkdir()

    result = capture(
        job=_job(), source=source, authoring=authoring, work=tmp_path / "work_p03"
    )
    assert result == CaptureResult("captured", MigrationTool.NUMBERED_SQL, "ok")
    assert (authoring / CAPTURED).is_file()


@_REQUIRES_PG
def test_capture_watchdog_terminates_statement_timeout_zero_bypass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-12 regression: SET statement_timeout = 0 + pg_sleep is terminated by client watchdog."""
    monkeypatch.setattr(live, "SQL_STEP_TIMEOUT_SECONDS", 1.5)
    source = tmp_path / "src_p12"
    (source / "migrations").mkdir(parents=True)
    (source / "migrations" / "001_sleep_bypass.sql").write_text(
        "SET statement_timeout = 0;\n"
        "CREATE TABLE sleeper (id integer PRIMARY KEY);\n"
        "SELECT pg_sleep(30);\n",
        encoding="utf-8",
    )
    authoring = tmp_path / "auth_p12"
    authoring.mkdir()
    work = tmp_path / "work_p12"

    started = time.monotonic()
    result = capture(job=_job(), source=source, authoring=authoring, work=work)
    elapsed = time.monotonic() - started
    assert result == CaptureResult("failed", MigrationTool.NUMBERED_SQL, "tool_timeout")
    assert elapsed < 15.0
    assert not (authoring / CAPTURED).exists()
    assert not (authoring / CAPTURED_META).exists()


@_REQUIRES_PG
def test_capture_roundtrips_language_sql_function_referencing_table(
    tmp_path: Path,
) -> None:
    """P2-1 regression: pg_dump emits LANGUAGE sql functions before tables; check_function_bodies=false lets them round-trip."""
    source = tmp_path / "src_lang_sql"
    (source / "migrations").mkdir(parents=True)
    (source / "migrations" / "001_init.sql").write_text(
        "CREATE TABLE users (\n"
        "    id integer PRIMARY KEY,\n"
        "    name text NOT NULL\n"
        ");\n"
        "CREATE FUNCTION user_count() RETURNS bigint LANGUAGE sql AS $$\n"
        "    SELECT count(*) FROM users;\n"
        "$$;\n",
        encoding="utf-8",
    )
    authoring = tmp_path / "auth_lang_sql"
    authoring.mkdir()

    result = capture(
        job=_job(), source=source, authoring=authoring, work=tmp_path / "work_lang_sql"
    )
    assert result == CaptureResult("captured", MigrationTool.NUMBERED_SQL, "ok")
    sql_text = (authoring / CAPTURED).read_text(encoding="utf-8")
    assert sql_text.startswith("SET check_function_bodies = false;\n")
    assert "CREATE FUNCTION public.user_count()" in sql_text
    assert "CREATE TABLE public.users" in sql_text


def test_deadline_bounded_run_caps_steps_and_dump_respects_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2-2 regression: build steps and pg_dump calls cannot exceed the overall capture deadline."""
    seen_timeouts: list[float] = []

    def _fake_run(argv, **kwargs):
        seen_timeouts.append(float(kwargs["timeout"]))
        return subprocess.CompletedProcess(argv, 0, "", "")

    deadline = time.monotonic() + 5.0
    wrapped = live._deadline_bounded_run(_fake_run, deadline)
    wrapped(["step1"], timeout=300.0)
    assert 0.1 <= seen_timeouts[0] <= 5.0

    expired = live._deadline_bounded_run(_fake_run, time.monotonic() - 1.0)
    with pytest.raises(subprocess.TimeoutExpired):
        expired(["step2"], timeout=300.0)

    called = False

    def _fail_if_called(*_args, **_kwargs):
        nonlocal called
        called = True
        raise AssertionError("pg_dump should not be invoked after deadline expiry")

    monkeypatch.setattr(subprocess, "run", _fail_if_called)
    raw, reason = live._dump_database(
        "/usr/bin/pg_dump",
        port=5432,
        password="pw",
        bookkeeping_tables=["alembic_version"],
        deadline=time.monotonic() - 1.0,
    )
    assert raw is None
    assert reason == "tool_timeout"
    assert not called
