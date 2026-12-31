"""Regression tests for preserving Postgres credentials and database in Compose DSN overrides."""

from __future__ import annotations

from fi.alk.harness.provision import (
    ProvisionedEnvironment,
    _internal_overrides,
    _overrides,
    redact_url_password,
)


def _postgres_environment(
    tmp_path,
    host_port: int = 54320,
    *,
    compose_env_lines: str = "",
) -> ProvisionedEnvironment:
    compose = tmp_path / "compose.yml"
    compose.write_text(
        "services:\n"
        "  db:\n"
        "    image: postgres:16\n"
        "    ports:\n"
        "      - '5432:5432'\n"
        + compose_env_lines,
        encoding="utf-8",
    )
    return ProvisionedEnvironment(
        source=str(tmp_path),
        compose_file=str(compose),
        project="pg-dsn-test",
        services=["db"],
        service_endpoints=[
            {
                "service": "db",
                "kind": "postgres",
                "protocol": "postgres",
                "container_port": 5432,
                "host_port": host_port,
                "configured_host_port": 5432,
                "external_address": f"postgresql://127.0.0.1:{host_port}",
                "internal_address": "postgresql://db:5432",
                "configuration_names": ["DATABASE_URL", "POSTGRES_URL"],
                "readiness_path": "",
            }
        ],
    )


def test_postgres_overrides_preserve_literal_compose_user_password_and_database(tmp_path):
    (tmp_path / "agent.py").write_text(
        'import os\nDSN = os.environ["DATABASE_URL"]\n',
        encoding="utf-8",
    )
    environment = _postgres_environment(
        tmp_path,
        host_port=54321,
        compose_env_lines=(
            "    environment:\n"
            "      POSTGRES_USER: app_user\n"
            "      POSTGRES_PASSWORD: 'p@ss/word'\n"
            "      POSTGRES_DB: orders_db\n"
        ),
    )
    config = {
        "services": {
            "db": {
                "environment": {
                    "POSTGRES_USER": "app_user",
                    "POSTGRES_PASSWORD": "p@ss/word",
                    "POSTGRES_DB": "orders_db",
                }
            }
        }
    }

    external = _overrides(environment, config)
    internal = _internal_overrides(environment, config)

    assert external["DATABASE_URL"] == "postgresql://app_user:p%40ss%2Fword@127.0.0.1:54321/orders_db"
    assert internal["DATABASE_URL"] == "postgresql://app_user:p%40ss%2Fword@db:5432/orders_db"


def test_postgres_overrides_never_persist_interpolated_or_env_file_password(tmp_path):
    (tmp_path / "agent.py").write_text(
        'import os\nDSN = os.environ["DATABASE_URL"]\n',
        encoding="utf-8",
    )
    sentinel = "runtime-secret-sentinel-999"

    # Case 1: interpolated ${DB_PASSWORD} in compose.yml
    env_interp = _postgres_environment(
        tmp_path,
        host_port=54324,
        compose_env_lines=(
            "    environment:\n"
            "      POSTGRES_USER: app\n"
            "      POSTGRES_PASSWORD: '${DB_PASSWORD}'\n"
            "      POSTGRES_DB: orders\n"
        ),
    )
    config = {
        "services": {
            "db": {
                "environment": {
                    "POSTGRES_USER": "app",
                    "POSTGRES_PASSWORD": sentinel,
                    "POSTGRES_DB": "orders",
                }
            }
        }
    }
    env_interp.overrides = _overrides(env_interp, config)
    env_interp.internal_overrides = _internal_overrides(env_interp, config)
    saved = env_interp.save(tmp_path)

    assert env_interp.overrides["DATABASE_URL"] == "postgresql://app@127.0.0.1:54324/orders"
    assert env_interp.internal_overrides["DATABASE_URL"] == "postgresql://app@db:5432/orders"
    assert sentinel not in saved.read_text(encoding="utf-8")

    # Case 2: env_file-sourced password (absent from compose.yml environment block)
    env_file = _postgres_environment(
        tmp_path,
        host_port=54325,
        compose_env_lines="    env_file:\n      - .env\n",
    )
    env_file.overrides = _overrides(env_file, config)
    env_file.internal_overrides = _internal_overrides(env_file, config)
    saved_env_file = env_file.save(tmp_path)

    assert env_file.overrides["DATABASE_URL"] == "postgresql://app@127.0.0.1:54325/orders"
    assert env_file.internal_overrides["DATABASE_URL"] == "postgresql://app@db:5432/orders"
    assert sentinel not in saved_env_file.read_text(encoding="utf-8")


def test_postgres_overrides_omit_empty_password_separator(tmp_path):
    (tmp_path / "agent.py").write_text(
        'import os\nDSN = os.environ["DATABASE_URL"]\n',
        encoding="utf-8",
    )
    environment = _postgres_environment(tmp_path, host_port=54322)
    config = {
        "services": {
            "db": {
                "environment": {
                    "POSTGRES_USER": "app",
                    "POSTGRES_DB": "appdb",
                }
            }
        }
    }

    assert _overrides(environment, config)["DATABASE_URL"] == "postgresql://app@127.0.0.1:54322/appdb"
    assert _internal_overrides(environment, config)["DATABASE_URL"] == "postgresql://app@db:5432/appdb"


def test_portless_postgres_url_default_preserves_user_password_and_database(tmp_path):
    (tmp_path / "agent.py").write_text(
        'import os\n'
        'DSN = os.getenv("DATABASE_URL", "postgresql://custom:secret@db/customdb")\n',
        encoding="utf-8",
    )
    environment = _postgres_environment(tmp_path, host_port=54323)
    config = {"services": {"db": {"environment": {}}}}

    assert (
        _overrides(environment, config)["DATABASE_URL"]
        == "postgresql://custom:secret@127.0.0.1:54323/customdb"
    )
    assert (
        _internal_overrides(environment, config)["DATABASE_URL"]
        == "postgresql://custom:secret@db:5432/customdb"
    )


def test_redact_url_password_masks_credentials_without_altering_host_or_db():
    assert (
        redact_url_password("postgresql://app_user:p%40ss%2Fword@127.0.0.1:54321/orders_db")
        == "postgresql://app_user:***@127.0.0.1:54321/orders_db"
    )
    assert (
        redact_url_password("postgresql://app@127.0.0.1:54321/orders_db")
        == "postgresql://app@127.0.0.1:54321/orders_db"
    )
    assert redact_url_password("54321") == "54321"
