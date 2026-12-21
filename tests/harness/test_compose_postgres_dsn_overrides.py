"""Regression tests for preserving Postgres credentials and database in Compose DSN overrides."""

from __future__ import annotations

from fi.alk.harness.provision import (
    ProvisionedEnvironment,
    _internal_overrides,
    _overrides,
)


def _postgres_environment(tmp_path, host_port: int = 54320) -> ProvisionedEnvironment:
    compose = tmp_path / "compose.yml"
    compose.write_text(
        "services:\n"
        "  db:\n"
        "    image: postgres:16\n"
        "    ports:\n"
        "      - '5432:5432'\n",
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


def test_postgres_overrides_preserve_compose_user_password_and_database(tmp_path):
    (tmp_path / "agent.py").write_text(
        'import os\nDSN = os.environ["DATABASE_URL"]\n',
        encoding="utf-8",
    )
    environment = _postgres_environment(tmp_path, host_port=54321)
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
