"""Split world PostgreSQL placeholders, authoring, runtime materialization, and repair."""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote as urlquote

import pytest
import test_database_address_from_reading as reading_tests

from fi.alk.harness import credentials
from fi.alk.harness import process_runtime as pr
from fi.alk.harness.bundle_v2 import (
    ProcessUser,
    SecretPurpose,
    SourceProcess,
)
from fi.alk.harness.contract import (
    AgentContract,
    RuntimeConfigFile,
)
from fi.alk.harness.runtime_files import materialize_config_resources
from fi.alk.harness.runtime_repair import (
    _split_database_candidate,
    validate_runtime_plan_patch,
)
from fi.alk.harness.world_roles import (
    SPLIT_DATABASE_SETTINGS,
    WORLD_DATABASE_PARTS,
    WORLD_DOOR_DATABASE_URL,
)

# 1. Parsing world_database_parts


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (
            "postgresql://us%40er:p%2Fa%3Ass+1@localhost:15432/w%2D0",
            {
                "WORLD_DATABASE_HOST": "localhost",
                "WORLD_DATABASE_PORT": "15432",
                "WORLD_DATABASE_NAME": "w-0",
                "WORLD_DATABASE_USER": "us@er",
                "WORLD_DATABASE_PASSWORD": "p/a:ss+1",
            },
        ),
        (
            "postgresql://alk_w0:secret@[::1]:55432/world_0",
            {
                "WORLD_DATABASE_HOST": "::1",
                "WORLD_DATABASE_PORT": "55432",
                "WORLD_DATABASE_NAME": "world_0",
                "WORLD_DATABASE_USER": "alk_w0",
                "WORLD_DATABASE_PASSWORD": "secret",
            },
        ),
        (
            "postgresql://alk_w0:secret@127.0.0.1/world_0",
            {
                "WORLD_DATABASE_HOST": "127.0.0.1",
                "WORLD_DATABASE_PORT": "5432",
                "WORLD_DATABASE_NAME": "world_0",
                "WORLD_DATABASE_USER": "alk_w0",
                "WORLD_DATABASE_PASSWORD": "secret",
            },
        ),
    ],
)
def test_world_database_parts_valid(url: str, expected: dict[str, str]) -> None:
    assert pr.world_database_parts(url) == expected


@pytest.mark.parametrize(
    "bad_url",
    [
        "postgresql://:secret@localhost:5432/w0",
        "postgresql://alk_w0@localhost:5432/w0",
        "postgresql://alk_w0:secret@localhost:5432/",
        "postgresql://alk_w0:secret@localhost:5432/w0/extra",
        "postgresql://alk_w0:secret@:5432/w0",
        "postgresql://alk_w0:secret@localhost:notaport/w0",
    ],
)
def test_world_database_parts_rejects_invalid_url(bad_url: str) -> None:
    with pytest.raises(pr.ProcessRuntimeError) as exc_info:
        pr.world_database_parts(bad_url)
    assert exc_info.value.code == "internal_invalid_database_url"


# 2-4. Rendering, authoritative precedence, output redaction, egress invariance


def _port_plan(*names: str) -> pr.PortPlan:
    return pr.PortPlan({name: idx for idx, name in enumerate(names)}, {}, {}, 2, None)


def test_embedded_split_placeholder_rendering(tmp_path: Path) -> None:
    process = SourceProcess(
        name="agent",
        working_directory=".",
        run_command=["python", "agent.py"],
        user=ProcessUser.SVC_AGENT,
        environment={"PG_ADDR": "{{WORLD_DATABASE_HOST}}:{{WORLD_DATABASE_PORT}}"},
    )
    rendered = pr.render_environment(
        process,
        world_index=0,
        world_dir=tmp_path,
        port_plan=_port_plan("agent"),
        configuration_addresses={
            "WORLD_DATABASE_HOST": "127.0.0.1",
            "WORLD_DATABASE_PORT": "15432",
        },
    )
    assert rendered["PG_ADDR"] == "127.0.0.1:15432"


def test_saved_postgres_password_loses_to_world_database_password_and_redacts(
    tmp_path: Path,
) -> None:
    captured: dict[str, Any] = {}

    def fake_runner(command, *, cwd, env, log_path, user=None, group=None, output_redactions=None):
        captured["env"] = dict(env)
        captured["output_redactions"] = dict(output_redactions or {})
        return SimpleNamespace(pid=1, command=list(command), log_path=log_path)

    source = tmp_path / "build"
    source.mkdir()
    world_dir = tmp_path / "world"
    world_dir.mkdir()
    world_url = "postgresql://alk_w0:world_secret_pw@127.0.0.1:15432/w0"
    addresses = {
        "WORLD_DATABASE_URL": world_url,
        **pr.world_database_parts(world_url),
    }
    process = SourceProcess(
        name="agent",
        working_directory=".",
        run_command=["python", "agent.py"],
        user=ProcessUser.SVC_AGENT,
        environment={
            "POSTGRES_HOST": "{{WORLD_DATABASE_HOST}}",
            "POSTGRES_PORT": "{{WORLD_DATABASE_PORT}}",
            "POSTGRES_DB": "{{WORLD_DATABASE_NAME}}",
            "POSTGRES_USER": "{{WORLD_DATABASE_USER}}",
            "POSTGRES_PASSWORD": "{{WORLD_DATABASE_PASSWORD}}",
        },
        secret_purposes=[SecretPurpose.TARGET_PROVIDER],
    )
    pr.spawn_source_process(
        process,
        build_dir=source,
        world_dir=world_dir,
        world_index=0,
        port_plan=_port_plan("agent"),
        configuration_addresses=addresses,
        secret_purposes={"POSTGRES_PASSWORD": "target_provider"},
        secret_values={"POSTGRES_PASSWORD": "SAVED_USER_SECRET"},
        runner=fake_runner,
    )
    assert captured["env"]["POSTGRES_PASSWORD"] == "world_secret_pw"
    assert captured["env"]["POSTGRES_HOST"] == "127.0.0.1"
    assert captured["env"]["POSTGRES_PORT"] == "15432"
    assert captured["env"]["POSTGRES_DB"] == "w0"
    assert captured["env"]["POSTGRES_USER"] == "alk_w0"
    assert captured["output_redactions"]["WORLD_DATABASE_PASSWORD"] == "world_secret_pw"


def test_egress_environment_unaffected_by_split_parts() -> None:
    from urllib.parse import urlsplit

    world_url = "postgresql://alk_w0:world_pw@127.0.0.1:15432/w0"
    base = {"WORLD_DATABASE_URL": world_url}
    with_parts = {**base, **pr.world_database_parts(world_url)}
    hosts_base = {urlsplit(a).hostname or "" for a in base.values() if "://" in a}
    hosts_with = {urlsplit(a).hostname or "" for a in with_parts.values() if "://" in a}
    assert hosts_base == hosts_with == {"127.0.0.1"}


# 5-8. World-role isolation & endpoint mapping


def test_configuration_addresses_isolated_parts_use_world_role_never_door_or_superuser() -> None:
    endpoints = {
        "world_db": pr.RuntimeEndpoint(
            capability="world_db",
            protocol="postgres",
            address="postgresql://harness:super_secret@127.0.0.1:15432/w1",
            configuration_name="WORLD_DATABASE_URL",
            tool_address="postgresql://alk_w1:world_role_pw@127.0.0.1:15432/w1",
            door_address="postgresql://alk_d1:door_role_pw@127.0.0.1:15432/w1",
            reader_address="postgresql://alk_r1:reader_role_pw@127.0.0.1:15432/w1",
        )
    }
    addresses = pr.configuration_addresses_from_endpoints(endpoints)
    assert addresses["WORLD_DATABASE_HOST"] == "127.0.0.1"
    assert addresses["WORLD_DATABASE_PORT"] == "15432"
    assert addresses["WORLD_DATABASE_NAME"] == "w1"
    assert addresses["WORLD_DATABASE_USER"] == "alk_w1"
    assert addresses["WORLD_DATABASE_PASSWORD"] == "world_role_pw"
    for part in WORLD_DATABASE_PARTS:
        val = addresses[part]
        assert "harness" not in val
        assert "super_secret" not in val
        assert "alk_d1" not in val
        assert "door_role_pw" not in val
        assert "alk_r1" not in val
        assert "reader_role_pw" not in val
    assert addresses[WORLD_DOOR_DATABASE_URL].startswith("postgresql://alk_d1:")
    assert not any(k.startswith("WORLD_DOOR_DATABASE_") and k != WORLD_DOOR_DATABASE_URL for k in addresses)


def test_svc_door_gets_world_role_parts_never_door_role(tmp_path: Path) -> None:
    endpoints = {
        "world_db": pr.RuntimeEndpoint(
            capability="world_db",
            protocol="postgres",
            address="postgresql://harness:super_secret@127.0.0.1:15432/w1",
            configuration_name="WORLD_DATABASE_URL",
            tool_address="postgresql://alk_w1:world_role_pw@127.0.0.1:15432/w1",
            door_address="postgresql://alk_d1:door_role_pw@127.0.0.1:15432/w1",
        )
    }
    addresses = pr.configuration_addresses_from_endpoints(endpoints)
    door_proc = SourceProcess(
        name="world-door",
        working_directory=".",
        run_command=["python", "door.py"],
        user=ProcessUser.SVC_DOOR,
        environment={"DB_USER": "{{WORLD_DATABASE_USER}}", "DB_PASS": "{{WORLD_DATABASE_PASSWORD}}"},
    )
    rendered = pr.render_environment(
        door_proc,
        world_index=1,
        world_dir=tmp_path,
        port_plan=_port_plan("world-door"),
        configuration_addresses=addresses,
    )
    assert rendered["DB_USER"] == "alk_w1"
    assert rendered["DB_PASS"] == "world_role_pw"


def test_configuration_addresses_non_isolated_parts_match_url() -> None:
    endpoints = {
        "world_db": pr.RuntimeEndpoint(
            capability="world_db",
            protocol="postgres",
            address="postgresql://harness:harness_pw@127.0.0.1:15432/w0",
            configuration_name="WORLD_DATABASE_URL",
        )
    }
    addresses = pr.configuration_addresses_from_endpoints(endpoints)
    assert addresses["WORLD_DATABASE_USER"] == "harness"
    assert addresses["WORLD_DATABASE_PASSWORD"] == "harness_pw"
    assert addresses["WORLD_DATABASE_NAME"] == "w0"


def test_non_world_database_capability_emits_no_world_parts() -> None:
    endpoints = {
        "database": pr.RuntimeEndpoint(
            capability="database",
            protocol="postgres",
            address="postgresql://harness:harness_pw@127.0.0.1:15432/w0",
            configuration_name="DATABASE_URL",
        )
    }
    addresses = pr.configuration_addresses_from_endpoints(endpoints)
    assert set(addresses) == {"DATABASE_URL"}


# 13-21. Materialization & authoring wiring


def test_materialize_config_resources_resolves_split_parts_and_fails_closed(
    tmp_path: Path,
) -> None:
    root = tmp_path / "run"
    root.mkdir()
    world_parts = pr.world_database_parts("postgresql://alk_w0:pw123@127.0.0.1:15432/w0")
    cfg = {
        ".alk-world-database.env": RuntimeConfigFile(
            values={
                "POSTGRES_HOST": "{{WORLD_DATABASE_HOST}}",
                "POSTGRES_PORT": "{{WORLD_DATABASE_PORT}}",
                "POSTGRES_DB": "{{WORLD_DATABASE_NAME}}",
                "POSTGRES_USER": "{{WORLD_DATABASE_USER}}",
                "POSTGRES_PASSWORD": "{{WORLD_DATABASE_PASSWORD}}",
            }
        )
    }
    env = materialize_config_resources(root, cfg, [], {}, {}, world_parts=world_parts)
    assert env == {
        "POSTGRES_HOST": "127.0.0.1",
        "POSTGRES_PORT": "15432",
        "POSTGRES_DB": "w0",
        "POSTGRES_USER": "alk_w0",
        "POSTGRES_PASSWORD": "pw123",
    }
    assert (root / ".alk-world-database.env").is_file()

    # Missing parts -> raises and writes nothing
    empty_root = tmp_path / "empty"
    empty_root.mkdir()
    with pytest.raises(OSError, match="runtime config database address missing"):
        materialize_config_resources(empty_root, cfg, [], {}, {}, world_parts={})
    assert not (empty_root / ".alk-world-database.env").exists()

    # Leftover unknown {{WORLD_ token -> raises and writes nothing
    bad_root = tmp_path / "bad"
    bad_root.mkdir()
    bad_cfg = {
        ".alk-world-database.env": RuntimeConfigFile(
            values={"X": "{{WORLD_DATABASE_SOCKET}}"}
        )
    }
    with pytest.raises(OSError, match="runtime config database address missing"):
        materialize_config_resources(bad_root, bad_cfg, [], {}, {}, world_parts=world_parts)
    assert not (bad_root / ".alk-world-database.env").exists()


@pytest.mark.parametrize("configured_by", ["POSTGRES_HOST, POSTGRES_PORT", "POSTGRES_HOST"])
def test_authoring_wires_split_family_from_reading_without_database_url(
    tmp_path: Path, configured_by: str
) -> None:
    plan = reading_tests._plan(
        reading_tests._native_source(tmp_path),
        reading_tests._native_runtime(),
        data_store={"kind": "postgres", "configured_by": configured_by},
    )
    agent = reading_tests._process(plan)
    assert agent.environment["POSTGRES_HOST"] == "{{WORLD_DATABASE_HOST}}"
    assert agent.environment["POSTGRES_PORT"] == "{{WORLD_DATABASE_PORT}}"
    assert agent.environment["POSTGRES_DB"] == "{{WORLD_DATABASE_NAME}}"
    assert agent.environment["POSTGRES_USER"] == "{{WORLD_DATABASE_USER}}"
    assert agent.environment["POSTGRES_PASSWORD"] == "{{WORLD_DATABASE_PASSWORD}}"
    assert "world-db" in agent.depends_on
    assert "DATABASE_URL" not in agent.environment


def test_authoring_wires_pg_family_from_required_environment(tmp_path: Path) -> None:
    plan = reading_tests._plan(
        reading_tests._native_source(tmp_path),
        reading_tests._native_runtime(required_environment={"agent": ["PGPASSWORD"]}),
        data_store={"kind": "postgresql"},
    )
    agent = reading_tests._process(plan)
    assert agent.environment["PGHOST"] == "{{WORLD_DATABASE_HOST}}"
    assert agent.environment["PGPORT"] == "{{WORLD_DATABASE_PORT}}"
    assert agent.environment["PGDATABASE"] == "{{WORLD_DATABASE_NAME}}"
    assert agent.environment["PGUSER"] == "{{WORLD_DATABASE_USER}}"
    assert agent.environment["PGPASSWORD"] == "{{WORLD_DATABASE_PASSWORD}}"
    assert "world-db" in agent.depends_on


def test_authoring_compose_postgres_split_env_replaces_host_and_literal_password(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text("print('ok')\n", encoding="utf-8")
    (source / "pyproject.toml").write_text(
        "[project]\nname='app'\nversion='0.1.0'\n", encoding="utf-8"
    )
    (source / "docker-compose.yml").write_text(
        "services:\n"
        "  postgres:\n"
        "    image: postgres:16\n"
        "  agent:\n"
        "    build: .\n"
        "    depends_on: [postgres]\n"
        "    environment:\n"
        "      POSTGRES_HOST: postgres\n"
        "      POSTGRES_PORT: '5432'\n"
        "      POSTGRES_DB: app_db\n"
        "      POSTGRES_USER: postgres\n"
        "      POSTGRES_PASSWORD: literal_password\n",
        encoding="utf-8",
    )
    plan = reading_tests._plan(
        source,
        {
            "execution": "compose",
            "compose_file": "docker-compose.yml",
            "service": "agent",
            "command": ["python", "agent.py"],
            "interface": {
                "kind": "http",
                "protocol": "openai_chat",
                "port": 8080,
                "path": "/v1/chat/completions",
                "health_path": "/health",
            },
        },
    )
    agent = reading_tests._process(plan)
    assert agent.environment["POSTGRES_HOST"] == "{{WORLD_DATABASE_HOST}}"
    assert agent.environment["POSTGRES_PORT"] == "{{WORLD_DATABASE_PORT}}"
    assert agent.environment["POSTGRES_DB"] == "{{WORLD_DATABASE_NAME}}"
    assert agent.environment["POSTGRES_USER"] == "{{WORLD_DATABASE_USER}}"
    assert agent.environment["POSTGRES_PASSWORD"] == "{{WORLD_DATABASE_PASSWORD}}"
    assert "world-db" in agent.depends_on


def test_unused_bundle_keeps_exact_baseline_manifest_bytes(tmp_path: Path) -> None:
    src = reading_tests._native_source(tmp_path)
    plan = reading_tests._plan(src, reading_tests._native_runtime())
    body = reading_tests._body(plan)
    assert "WORLD_DATABASE_HOST" not in body
    assert "WORLD_DATABASE_PASSWORD" not in body


def test_mysql_reading_with_db_host_is_not_wired(tmp_path: Path) -> None:
    plan = reading_tests._plan(
        reading_tests._native_source(tmp_path),
        reading_tests._native_runtime(required_environment={"agent": ["DB_HOST"]}),
        "DB_HOST",
        data_store={"kind": "mysql", "configured_by": "DB_HOST"},
    )
    agent = reading_tests._process(plan)
    assert "DB_HOST" not in agent.environment


def test_config_file_secret_alias_for_postgres_password_replaced_by_token(
    tmp_path: Path,
) -> None:
    plan = reading_tests._plan(
        reading_tests._native_source(tmp_path),
        reading_tests._native_runtime(
            config_files={
                ".env": {
                    "format": "dotenv",
                    "values": {"POSTGRES_HOST": "localhost"},
                    "secret_aliases": {"POSTGRES_PASSWORD": "POSTGRES_PASSWORD"},
                }
            }
        ),
        data_store={"kind": "postgres", "configured_by": "POSTGRES_HOST"},
    )
    agent = reading_tests._process(plan)
    cfg = agent.config_files[".env"]
    assert cfg.values["POSTGRES_HOST"] == "{{WORLD_DATABASE_HOST}}"
    assert cfg.values["POSTGRES_PASSWORD"] == "{{WORLD_DATABASE_PASSWORD}}"
    assert "POSTGRES_PASSWORD" not in cfg.secret_aliases


def test_local_auth_collision_drops_family_and_logs_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        plan = reading_tests._plan(
            reading_tests._native_source(tmp_path),
            reading_tests._native_runtime(
                interface={
                    "kind": "http",
                    "protocol": "openai_chat",
                    "port": 8080,
                    "path": "/v1/chat/completions",
                    "health_path": "/health",
                    "headers_template": {"Authorization": "Bearer {{local_token}}"},
                    "local_auth": {
                        "server_environment": "POSTGRES_PASSWORD",
                        "template_variable": "local_token",
                    },
                }
            ),
            data_store={"kind": "postgres", "configured_by": "POSTGRES_HOST"},
        )
    agent = reading_tests._process(plan)
    assert "POSTGRES_HOST" not in agent.environment
    assert "POSTGRES_PASSWORD" not in agent.environment
    assert any("POSTGRES_PASSWORD" in rec.message for rec in caplog.records)


def test_full_round_trip_reassembling_spawned_split_values_equals_world_database_url(
    tmp_path: Path,
) -> None:
    plan = reading_tests._plan(
        reading_tests._native_source(tmp_path),
        reading_tests._native_runtime(required_environment={"agent": ["POSTGRES_HOST"]}),
        "POSTGRES_PASSWORD",
        data_store={"kind": "postgres", "configured_by": "POSTGRES_HOST, POSTGRES_PASSWORD"},
    )
    agent = reading_tests._process(plan)
    world_url = "postgresql://alk_w0:hexpw42@127.0.0.1:15432/w0"
    captured: dict[str, str] = {}

    def fake_runner(command, *, cwd, env, log_path, user=None, group=None, output_redactions=None):
        captured.update(env)
        return SimpleNamespace(pid=1, command=list(command), log_path=log_path)

    build_dir = tmp_path / "build"
    build_dir.mkdir()
    world_dir = tmp_path / "world"
    world_dir.mkdir()
    pr.spawn_source_process(
        agent,
        build_dir=build_dir,
        world_dir=world_dir,
        world_index=0,
        port_plan=_port_plan("agent"),
        configuration_addresses={
            "WORLD_DATABASE_URL": world_url,
            **pr.world_database_parts(world_url),
        },
        secret_purposes={"POSTGRES_PASSWORD": "target_provider"},
        secret_values={"POSTGRES_PASSWORD": "SAVED"},
        runner=fake_runner,
    )
    reassembled = (
        f"postgresql://{urlquote(captured['POSTGRES_USER'], safe='')}"
        f":{urlquote(captured['POSTGRES_PASSWORD'], safe='')}"
        f"@{captured['POSTGRES_HOST']}:{captured['POSTGRES_PORT']}"
        f"/{urlquote(captured['POSTGRES_DB'], safe='')}"
    )
    assert reassembled == world_url
    assert "SAVED" not in captured.values()


# 22-23. Runtime repair candidate


def _repair_contract(workdir: str = "") -> AgentContract:
    return AgentContract.model_validate(
        {
            "agent": "demo",
            "runtime": {
                "language": "python",
                "execution": "native",
                "workdir": workdir,
                "command": ["uvicorn", "app.main:app", "--port", "8000"],
                "interface": {
                    "kind": "http",
                    "protocol": "json_template",
                    "port": 8000,
                    "path": "/api/v1/chat",
                    "health_path": "/health",
                    "request_template": {"messages": "{{messages}}"},
                    "response_path": "reply",
                },
            },
        }
    )


@pytest.mark.parametrize("diag_code", ["chat_ingress_failed", "process_dependency_timeout"])
def test_split_database_repair_candidate_handles_incident_log(
    tmp_path: Path, diag_code: str
) -> None:
    (tmp_path / "app").mkdir()
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\ndependencies = ["uvicorn"]\n', encoding="utf-8"
    )
    (tmp_path / "app" / "config.py").write_text(
        'POSTGRES_HOST = os.getenv("POSTGRES_HOST", "localhost")\n'
        'POSTGRES_PASSWORD = os.getenv("POSTGRES_PASSWORD", "postgres")\n',
        encoding="utf-8",
    )
    guidance = (
        "<untrusted_current_target_process_logs>\n"
        'sqlalchemy.exc.OperationalError: (psycopg2.OperationalError) '
        'connection to server at "localhost" (::1), port 5432 failed: '
        'FATAL:  password authentication failed for user "postgres"\n'
        "</untrusted_current_target_process_logs>"
    )
    contract = _repair_contract()
    patch = _split_database_candidate(
        tmp_path, contract, guidance, diagnostic_code=diag_code
    )
    assert patch is not None
    assert patch._kit_made is True
    assert "app/config.py" in patch.evidence_paths
    assert patch.diagnostic_codes == (diag_code,)
    cfg = patch.runtime.config_files[".alk-world-database.env"]
    assert cfg.values == {
        "POSTGRES_HOST": "{{WORLD_DATABASE_HOST}}",
        "POSTGRES_PORT": "{{WORLD_DATABASE_PORT}}",
        "POSTGRES_DB": "{{WORLD_DATABASE_NAME}}",
        "POSTGRES_USER": "{{WORLD_DATABASE_USER}}",
        "POSTGRES_PASSWORD": "{{WORLD_DATABASE_PASSWORD}}",
    }
    validate_runtime_plan_patch(
        tmp_path,
        contract,
        patch,
        allowed_diagnostic_codes={diag_code},
        check_secret_list=False,
    )


def test_split_database_repair_candidate_negative_cases(tmp_path: Path) -> None:
    (tmp_path / "config.py").write_text('POSTGRES_HOST = os.getenv("POSTGRES_HOST")\n', encoding="utf-8")
    contract = _repair_contract()
    ok_log = (
        "<untrusted_current_target_process_logs>\n"
        'FATAL: password authentication failed for user "postgres"\n'
        "</untrusted_current_target_process_logs>"
    )

    # No matching log signature -> None
    assert _split_database_candidate(
        tmp_path,
        contract,
        "<untrusted_current_target_process_logs>KeyError: foo</untrusted_current_target_process_logs>",
    ) is None

    # Config file already exists on disk -> None
    (tmp_path / ".alk-world-database.env").write_text("POSTGRES_HOST=x\n", encoding="utf-8")
    assert _split_database_candidate(tmp_path, contract, ok_log) is None
    (tmp_path / ".alk-world-database.env").unlink()

    # Source has no split family name -> None
    (tmp_path / "config.py").write_text("DATABASE_URL = os.getenv('DATABASE_URL')\n", encoding="utf-8")
    assert _split_database_candidate(tmp_path, contract, ok_log) is None


def test_split_database_repair_rewrites_existing_config_values_without_conflict(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.contract import runtime_public_environment

    (tmp_path / "app").mkdir()
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\ndependencies = ["uvicorn"]\n', encoding="utf-8"
    )
    (tmp_path / "app" / "config.py").write_text(
        'POSTGRES_HOST = os.getenv("POSTGRES_HOST", "localhost")\n', encoding="utf-8"
    )
    # Secret-listed .env on disk must never be cited in evidence_paths
    (tmp_path / ".env").write_text("POSTGRES_HOST=localhost\n", encoding="utf-8")
    contract = AgentContract.model_validate(
        {
            "agent": "demo",
            "runtime": {
                "language": "python",
                "execution": "native",
                "command": ["uvicorn", "app.main:app", "--port", "8000"],
                "config_files": {
                    ".alk-app.env": {
                        "format": "dotenv",
                        "values": {"POSTGRES_HOST": "localhost", "APP_ENV": "test"},
                        "secret_aliases": {},
                    }
                },
                "interface": {
                    "kind": "http",
                    "protocol": "json_template",
                    "port": 8000,
                    "path": "/api/v1/chat",
                    "health_path": "/health",
                    "request_template": {"messages": "{{messages}}"},
                    "response_path": "reply",
                },
            },
        }
    )
    guidance = (
        "<untrusted_current_target_process_logs>\n"
        'FATAL: password authentication failed for user "postgres"\n'
        "</untrusted_current_target_process_logs>"
    )
    patch = _split_database_candidate(tmp_path, contract, guidance)
    assert patch is not None
    assert ".env" not in patch.evidence_paths
    assert patch.runtime.config_files[".alk-app.env"].values["POSTGRES_HOST"] == "{{WORLD_DATABASE_HOST}}"
    assert patch.runtime.config_files[".alk-app.env"].values["APP_ENV"] == "test"
    assert set(patch.runtime.config_files[".alk-world-database.env"].values) == {
        "POSTGRES_PORT",
        "POSTGRES_DB",
        "POSTGRES_USER",
        "POSTGRES_PASSWORD",
    }
    # Must not conflict in runtime_public_environment or materialize_config_resources
    pub = runtime_public_environment(patch.runtime.model_dump(mode="json"))
    assert pub["POSTGRES_HOST"] == "{{WORLD_DATABASE_HOST}}"
    assert pub["POSTGRES_PASSWORD"] == "{{WORLD_DATABASE_PASSWORD}}"
    run_root = tmp_path / "run"
    run_root.mkdir()
    world_parts = pr.world_database_parts("postgresql://alk_w0:pw@127.0.0.1:15432/w0")
    mat = materialize_config_resources(
        run_root, patch.runtime.config_files, [], {}, {}, world_parts=world_parts
    )
    assert mat["POSTGRES_HOST"] == "127.0.0.1"
    assert mat["POSTGRES_PASSWORD"] == "pw"
    # Running again after patch is applied returns None (no loop)
    repaired_contract = contract.model_copy(update={"runtime": patch.runtime})
    assert _split_database_candidate(tmp_path, repaired_contract, guidance) is None


def test_split_database_repair_skips_family_with_existing_secret_alias(
    tmp_path: Path,
) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\ndependencies = ["uvicorn"]\n', encoding="utf-8")
    (tmp_path / "config.py").write_text('POSTGRES_HOST = os.getenv("POSTGRES_HOST")\n', encoding="utf-8")
    contract = AgentContract.model_validate(
        {
            "agent": "demo",
            "runtime": {
                "language": "python",
                "execution": "native",
                "command": ["uvicorn", "app.main:app", "--port", "8000"],
                "config_files": {
                    ".alk-app.env": {
                        "format": "dotenv",
                        "values": {},
                        "secret_aliases": {"POSTGRES_PASSWORD": "POSTGRES_PASSWORD"},
                    }
                },
                "interface": {
                    "kind": "http",
                    "protocol": "json_template",
                    "port": 8000,
                    "path": "/api/v1/chat",
                    "health_path": "/health",
                    "request_template": {"messages": "{{messages}}"},
                    "response_path": "reply",
                },
            },
        }
    )
    guidance = (
        "<untrusted_current_target_process_logs>\n"
        'FATAL: password authentication failed for user "postgres"\n'
        "</untrusted_current_target_process_logs>"
    )
    assert _split_database_candidate(tmp_path, contract, guidance) is None


# 24. Consistency with credentials._HARNESS_PROVIDED


def test_credentials_harness_provided_postgres_names_match_split_families() -> None:
    postgres_family = set(SPLIT_DATABASE_SETTINGS[0])
    assert postgres_family == {
        "POSTGRES_HOST",
        "POSTGRES_PORT",
        "POSTGRES_DB",
        "POSTGRES_USER",
        "POSTGRES_PASSWORD",
    }
    pg_provided = {
        name for name in credentials._HARNESS_PROVIDED if name.startswith("POSTGRES_")
    }
    assert pg_provided == postgres_family


def test_split_database_candidate_respects_scan_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fi.alk.harness import runtime_repair

    # Create 5 unrelated files sorting before z_config.py so a 3-file cap stops before reaching it.
    for i in range(5):
        (tmp_path / f"a_{i:02d}.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "z_config.py").write_text(
        'import os\nhost = os.getenv("POSTGRES_HOST")\n', encoding="utf-8"
    )
    contract = AgentContract.model_validate(
        {
            "agent": "demo",
            "runtime": {
                "language": "python",
                "execution": "native",
                "command": ["python", "a_00.py"],
                "interface": {
                    "kind": "http",
                    "protocol": "json_template",
                    "port": 8000,
                    "path": "/api/v1/chat",
                    "health_path": "/health",
                    "request_template": {"messages": "{{messages}}"},
                    "response_path": "reply",
                },
            }
        }
    )
    guidance = (
        "<untrusted_current_target_process_logs>\n"
        'FATAL: password authentication failed for user "postgres"\n'
        "</untrusted_current_target_process_logs>"
    )
    monkeypatch.setattr(runtime_repair, "_SPLIT_DB_SCAN_MAX_FILES", 3)
    assert _split_database_candidate(tmp_path, contract, guidance) is None

    monkeypatch.setattr(runtime_repair, "_SPLIT_DB_SCAN_MAX_FILES", 10)
    monkeypatch.setattr(runtime_repair, "_SPLIT_DB_SCAN_MAX_BYTES", 10)
    assert _split_database_candidate(tmp_path, contract, guidance) is None

    monkeypatch.setattr(runtime_repair, "_SPLIT_DB_SCAN_MAX_BYTES", 10_000)
    patch = _split_database_candidate(tmp_path, contract, guidance)
    assert patch is not None
    assert "z_config.py" in patch.evidence_paths


def test_split_database_candidate_scopes_under_safe_workdir_and_rejects_unsafe_workdirs(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    backend = repo / "backend"
    backend.mkdir(parents=True)
    (backend / "config.py").write_text(
        'import os\nhost = os.getenv("POSTGRES_HOST")\n', encoding="utf-8"
    )
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "config.py").write_text(
        'import os\nhost = os.getenv("POSTGRES_HOST")\n', encoding="utf-8"
    )
    (repo / "ext_link").symlink_to(outside)
    (repo / "in_link").symlink_to(backend)
    nested_real = repo / "real_dir" / "sub"
    nested_real.mkdir(parents=True)
    (nested_real / "config.py").write_text(
        'import os\nhost = os.getenv("POSTGRES_HOST")\n', encoding="utf-8"
    )
    (repo / "mid_link").symlink_to(repo / "real_dir")
    (repo / "plain_file").write_text("not a dir\n", encoding="utf-8")
    (repo / "x" / ".ssh").mkdir(parents=True)

    guidance = (
        "<untrusted_current_target_process_logs>\n"
        'FATAL: password authentication failed for user "postgres"\n'
        "</untrusted_current_target_process_logs>"
    )

    def _contract_for(workdir: str) -> AgentContract:
        return AgentContract.model_validate(
            {
                "agent": "demo",
                "runtime": {
                    "language": "python",
                    "execution": "native",
                    "workdir": workdir,
                    "command": ["python", "config.py"],
                    "interface": {
                        "kind": "http",
                        "protocol": "json_template",
                        "port": 8000,
                        "path": "/api/v1/chat",
                        "health_path": "/health",
                        "request_template": {"messages": "{{messages}}"},
                        "response_path": "reply",
                    },
                },
            }
        )

    patch = _split_database_candidate(repo, _contract_for("backend"), guidance)
    assert patch is not None
    assert "backend/.alk-world-database.env" in patch.runtime.config_files
    assert ".alk-world-database.env" not in patch.runtime.config_files

    for bad_workdir in (
        "ext_link",
        "in_link",
        "mid_link/sub",
        "../outside",
        "back\\end",
        "$HOME",
        "bad\x00dir",
        ".git",
        ".aws",
        ".ssh",
        "x/.ssh",
        "/",
        "/backend",
        "plain_file",
    ):
        assert _split_database_candidate(repo, _contract_for(bad_workdir), guidance) is None, (
            f"expected None for unsafe workdir={bad_workdir!r}"
        )
