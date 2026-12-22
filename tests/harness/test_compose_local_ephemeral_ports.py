"""Unit tests for ephemeral loopback port publishing on portless Compose services."""

from __future__ import annotations

from pathlib import Path

import yaml

from fi.alk.harness import provision
from types import SimpleNamespace

from fi.alk.harness.provision import (
    ProvisionError,
    ProvisionedEnvironment,
    _internal_overrides,
    _overrides,
    _runtime_services,
    _service_endpoints,
    _wait_for_endpoints,
    _wait_for_environment_endpoints,
    _write_port_override,
)


def _make_env(tmp_path: Path) -> ProvisionedEnvironment:
    compose = tmp_path / "compose.yaml"
    compose.write_text("services: {}\n", encoding="utf-8")
    return ProvisionedEnvironment(
        project="alk-test",
        source=str(tmp_path),
        compose_file=str(compose),
    )


def test_write_port_override_publishes_exposed_ports_on_loopback(tmp_path: Path):
    env = _make_env(tmp_path)
    config = {
        "services": {
            "api": {
                "image": "custom/api:latest",
                "expose": ["8080", "9090/udp"],
            }
        }
    }

    _write_port_override(tmp_path / "out", env, config)

    assert env.compose_override_file
    override_text = Path(env.compose_override_file).read_text(encoding="utf-8")
    assert "ports: !override" in override_text
    assert "target: 8080" in override_text
    assert "target: 9090" in override_text
    assert 'published: "0"' in override_text
    assert 'host_ip: "127.0.0.1"' in override_text
    assert "protocol: udp" in override_text


def test_write_port_override_publishes_known_store_default_ports(
    tmp_path: Path,
):
    env = _make_env(tmp_path)
    config = {
        "services": {
            "db": {"image": "postgres:16"},
            "cache": {"image": "redis:7"},
            "worker": {"image": "custom/worker:latest"},
            "debug_pg": {"image": "postgres:16", "profiles": ["debug"]},
        }
    }

    _write_port_override(tmp_path / "out", env, config)

    assert env.compose_override_file
    raw = Path(env.compose_override_file).read_text(encoding="utf-8")
    # Strip Compose YAML tags before safe_load for structural assertions.
    parsed = yaml.safe_load(raw.replace("!override", ""))
    assert set(parsed["services"].keys()) == {"db", "cache"}
    assert parsed["services"]["db"]["ports"] == [
        {"target": 5432, "published": "0", "host_ip": "127.0.0.1", "protocol": "tcp"}
    ]
    assert parsed["services"]["cache"]["ports"] == [
        {"target": 6379, "published": "0", "host_ip": "127.0.0.1", "protocol": "tcp"}
    ]


def test_write_port_override_does_not_infer_ports_for_sidecars_and_exporters(
    tmp_path: Path,
):
    env = _make_env(tmp_path)
    config = {
        "services": {
            "cache": {"image": "bitnami/redis:7.2"},
            "analytics": {"image": "clickhouse/clickhouse-server:24.8"},
            "db": {"image": "postgres:16@sha256:deadbeef"},
            "cache-exporter": {"image": "oliver006/redis_exporter:v1.62.0"},
            "redis-ui": {"image": "redis/redisinsight:latest"},
            "minio-init": {"image": "minio/mc:latest"},
            "ch-keeper": {"image": "clickhouse/clickhouse-keeper:24.8"},
            "nats-cli": {"image": "natsio/nats-box:latest"},
            "mongo-ui": {"image": "mongo-express:latest"},
            "kafka-console": {"image": "provectuslabs/kafka-ui:latest"},
            "postgres-migrate": {"image": "custom/migrator:latest"},
        }
    }

    _write_port_override(tmp_path / "out", env, config)

    assert env.compose_override_file
    raw = Path(env.compose_override_file).read_text(encoding="utf-8")
    parsed = yaml.safe_load(raw.replace("!override", ""))
    assert set(parsed["services"].keys()) == {"cache", "analytics", "db"}
    assert parsed["services"]["cache"]["ports"] == [
        {"target": 6379, "published": "0", "host_ip": "127.0.0.1", "protocol": "tcp"}
    ]
    assert [p["target"] for p in parsed["services"]["analytics"]["ports"]] == [
        8123,
        9000,
    ]
    assert parsed["services"]["db"]["ports"] == [
        {"target": 5432, "published": "0", "host_ip": "127.0.0.1", "protocol": "tcp"}
    ]


def test_write_port_override_skips_expose_and_inferred_when_non_loopback(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("ALK_DOCKER_PUBLISHED_HOST", "192.0.2.10")
    monkeypatch.delenv("ALK_DOCKER_BIND_HOST", raising=False)
    env = _make_env(tmp_path)
    config = {
        "services": {
            "web": {"image": "custom/web:latest", "ports": [{"target": 8080}]},
            "internal-api": {"image": "custom/api:latest", "expose": ["8081"]},
            "cache": {"image": "redis:7-alpine"},
        }
    }

    _write_port_override(tmp_path / "out", env, config)

    assert env.compose_override_file
    raw = Path(env.compose_override_file).read_text(encoding="utf-8")
    parsed = yaml.safe_load(raw.replace("!override", ""))
    assert set(parsed["services"].keys()) == {"web"}
    assert parsed["services"]["web"]["ports"] == [
        {"target": 8080, "published": "0", "host_ip": "0.0.0.0", "protocol": "tcp"}
    ]


def test_write_port_override_skips_services_with_network_mode(tmp_path: Path):
    env = _make_env(tmp_path)
    config = {
        "services": {
            "app": {"image": "custom/app:latest", "expose": ["8000"]},
            "sidecar-expose": {
                "image": "custom/sidecar:latest",
                "expose": ["8080"],
                "network_mode": "service:app",
            },
            "sidecar-store": {
                "image": "redis:7",
                "network_mode": "service:app",
            },
            "isolated-expose": {
                "image": "custom/job:latest",
                "expose": ["9090"],
                "network_mode": "none",
            },
            "isolated-store": {
                "image": "postgres:16",
                "network_mode": "none",
            },
        }
    }

    _write_port_override(tmp_path / "out", env, config)

    assert env.compose_override_file
    raw = Path(env.compose_override_file).read_text(encoding="utf-8")
    parsed = yaml.safe_load(raw.replace("!override", ""))
    assert set(parsed["services"].keys()) == {"app"}
    assert parsed["services"]["app"]["ports"] == [
        {"target": 8000, "published": "0", "host_ip": "127.0.0.1", "protocol": "tcp"}
    ]
    assert env.inferred_service_ports == {"app": [8000]}


def test_inferred_endpoints_stay_discoverable_but_skip_readiness_wait(
    tmp_path: Path, monkeypatch
):
    monkeypatch.delenv("ALK_RUNNER_CONTAINER", raising=False)
    monkeypatch.delenv("ALK_DOCKER_BIND_HOST", raising=False)
    monkeypatch.delenv("ALK_DOCKER_PUBLISHED_HOST", raising=False)
    env = _make_env(tmp_path)
    raw_config = {
        "services": {
            "api": {"image": "custom/api:latest", "ports": [{"target": 8080}]},
            "search": {"image": "elasticsearch:8.15.0"},
        }
    }

    _write_port_override(tmp_path / "out", env, raw_config)
    assert env.inferred_service_ports == {"search": [9200]}

    merged_config = {
        "services": {
            "api": {
                "image": "custom/api:latest",
                "ports": [{"target": 8080, "published": "0"}],
            },
            "search": {
                "image": "elasticsearch:8.15.0",
                "ports": [{"target": 9200, "published": "0"}],
            },
        }
    }
    env.services = ["api", "search"]
    port_map = {("api", 8080): 41080, ("search", 9200): 41920}
    monkeypatch.setattr(
        provision,
        "_published_port",
        lambda _env, service_name, target: port_map[(service_name, target)],
    )

    env.service_endpoints = _service_endpoints(env, merged_config)
    by_service = {item["service"]: item for item in env.service_endpoints}
    assert set(by_service) == {"api", "search"}
    assert "inferred" not in by_service["api"]
    assert by_service["search"]["inferred"] is True
    assert by_service["search"]["host_port"] == 41920

    waited: list[list[dict[str, object]]] = []
    monkeypatch.setattr(
        provision,
        "_wait_for_endpoints",
        lambda endpoints, *_args, **_kwargs: waited.append(list(endpoints)),
    )
    _wait_for_environment_endpoints(env)
    assert len(waited) == 1
    assert [item["service"] for item in waited[0]] == ["api"]

    monkeypatch.setattr(
        provision,
        "_endpoint_ready",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("inferred endpoint must not be probed")
        ),
    )
    _wait_for_endpoints([by_service["search"]], timeout=0.05, stability_seconds=0.0)


def test_auto_published_readback_failure_drops_exited_init_internal_net_and_udp_expose(
    tmp_path: Path, monkeypatch
):
    monkeypatch.delenv("ALK_DOCKER_BIND_HOST", raising=False)
    monkeypatch.delenv("ALK_DOCKER_PUBLISHED_HOST", raising=False)
    env = _make_env(tmp_path)
    raw_config = {
        "services": {
            "api": {"image": "custom/api:latest", "ports": [{"target": 8080}]},
            "db-init": {"image": "postgres:16-alpine"},
            "internal-cache": {"image": "redis:7", "networks": {"private": {}}},
            "statsd": {"image": "prom/statsd-exporter:latest", "expose": ["8125/udp"]},
        }
    }

    _write_port_override(tmp_path / "out", env, raw_config)
    assert env.inferred_service_ports == {
        "db-init": [5432],
        "internal-cache": [6379],
        "statsd": [8125],
    }

    merged_config = {
        "services": {
            "api": {
                "image": "custom/api:latest",
                "ports": [{"target": 8080, "published": "0", "protocol": "tcp"}],
            },
            "db-init": {
                "image": "postgres:16-alpine",
                "ports": [{"target": 5432, "published": "0", "protocol": "tcp"}],
            },
            "internal-cache": {
                "image": "redis:7",
                "ports": [{"target": 6379, "published": "0", "protocol": "tcp"}],
            },
            "statsd": {
                "image": "prom/statsd-exporter:latest",
                "ports": [{"target": 8125, "published": "0", "protocol": "udp"}],
            },
        }
    }
    env.services = ["api", "db-init", "internal-cache", "statsd"]

    def fake_published_port(_env, service_name: str, target: int) -> int:
        if (service_name, target) == ("api", 8080):
            return 41080
        raise ProvisionError(f"no published port for {service_name}:{target}")

    monkeypatch.setattr(provision, "_published_port", fake_published_port)

    endpoints = _service_endpoints(env, merged_config)
    assert [item["service"] for item in endpoints] == ["api"]
    assert endpoints[0]["host_port"] == 41080


def test_expose_derived_ports_skip_readiness_wait_and_runtime_port_selection(
    tmp_path: Path, monkeypatch
):
    monkeypatch.delenv("ALK_RUNNER_CONTAINER", raising=False)
    monkeypatch.delenv("ALK_DOCKER_BIND_HOST", raising=False)
    monkeypatch.delenv("ALK_DOCKER_PUBLISHED_HOST", raising=False)
    env = _make_env(tmp_path)
    raw_config = {
        "services": {
            "agent": {"image": "custom/agent:latest", "ports": [{"target": 9000}]},
            "blob": {"image": "clickhouse/clickhouse-server:24.8"},
            "search": {"image": "elasticsearch:8.15.0", "expose": ["9200", "9000"]},
        }
    }

    _write_port_override(tmp_path / "out", env, raw_config)
    assert env.inferred_service_ports == {
        "blob": [8123, 9000],
        "search": [9200, 9000],
    }

    merged_config = {
        "services": {
            "agent": {
                "image": "custom/agent:latest",
                "ports": [{"target": 9000, "published": "0"}],
            },
            "blob": {
                "image": "clickhouse/clickhouse-server:24.8",
                "ports": [
                    {"target": 8123, "published": "0"},
                    {"target": 9000, "published": "0"},
                ],
            },
            "search": {
                "image": "elasticsearch:8.15.0",
                "expose": ["9200", "9000"],
                "ports": [
                    {"target": 9200, "published": "0"},
                    {"target": 9000, "published": "0"},
                ],
            },
        }
    }
    contract = SimpleNamespace(
        runtime=SimpleNamespace(interface=SimpleNamespace(port=9000))
    )
    selected = _runtime_services(
        merged_config,
        contract,
        auto_published_ports=env.inferred_service_ports,
    )
    assert selected == ["agent"]

    env.services = ["agent", "search"]
    port_map = {("agent", 9000): 41900, ("search", 9200): 41920, ("search", 9000): 41901}
    monkeypatch.setattr(
        provision,
        "_published_port",
        lambda _env, service_name, target: port_map[(service_name, target)],
    )
    env.service_endpoints = _service_endpoints(env, merged_config)
    search_endpoints = [
        item for item in env.service_endpoints if item["service"] == "search"
    ]
    assert len(search_endpoints) == 2
    assert all(item.get("inferred") is True for item in search_endpoints)

    waited: list[list[dict[str, object]]] = []
    monkeypatch.setattr(
        provision,
        "_wait_for_endpoints",
        lambda endpoints, *_args, **_kwargs: waited.append(list(endpoints)),
    )
    _wait_for_environment_endpoints(env)
    assert len(waited) == 1
    assert [item["service"] for item in waited[0]] == ["agent"]


def test_multi_store_auto_published_urls_match_by_service_host_or_stay_unchanged(
    tmp_path: Path, monkeypatch
):
    monkeypatch.delenv("ALK_DOCKER_BIND_HOST", raising=False)
    monkeypatch.delenv("ALK_DOCKER_PUBLISHED_HOST", raising=False)
    env = _make_env(tmp_path)
    (tmp_path / ".env.example").write_text(
        "ORDERS_DATABASE_URL=postgresql://app:secret@orders-db:5432/orders\n"
        "USERS_DATABASE_URL=postgresql://app:secret@users-db:5432/users\n"
        "AMBIGUOUS_DATABASE_URL=postgresql://app:secret@localhost:5432/app\n",
        encoding="utf-8",
    )
    env.service_endpoints = [
        {
            "service": "orders-db",
            "kind": "postgres",
            "protocol": "postgresql",
            "container_port": 5432,
            "host_port": 45432,
            "configured_host_port": 0,
            "external_address": "postgresql://127.0.0.1:45432",
            "internal_address": "postgresql://orders-db:5432",
            "configuration_names": ["DATABASE_URL"],
            "readiness_path": "",
            "inferred": True,
        },
        {
            "service": "users-db",
            "kind": "postgres",
            "protocol": "postgresql",
            "container_port": 5432,
            "host_port": 45433,
            "configured_host_port": 0,
            "external_address": "postgresql://127.0.0.1:45433",
            "internal_address": "postgresql://users-db:5432",
            "configuration_names": ["DATABASE_URL"],
            "readiness_path": "",
            "inferred": True,
        },
    ]
    config = {"services": {"orders-db": {}, "users-db": {}}}

    external = _overrides(env, config)
    assert external["ORDERS_DATABASE_URL"] == "postgresql://app:secret@127.0.0.1:45432/orders"
    assert external["USERS_DATABASE_URL"] == "postgresql://app:secret@127.0.0.1:45433/users"
    assert "AMBIGUOUS_DATABASE_URL" not in external

    internal = _internal_overrides(env, config)
    assert internal["ORDERS_DATABASE_URL"] == "postgresql://app:secret@orders-db:5432/orders"
    assert internal["USERS_DATABASE_URL"] == "postgresql://app:secret@users-db:5432/users"
    assert "AMBIGUOUS_DATABASE_URL" not in internal
