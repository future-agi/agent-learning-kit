"""Unit tests for ephemeral loopback port publishing on portless Compose services."""

from __future__ import annotations

from pathlib import Path

import yaml

from fi.alk.harness import provision
from fi.alk.harness.provision import (
    ProvisionedEnvironment,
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
    assert env.inferred_service_ports == {}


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
