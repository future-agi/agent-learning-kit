"""Regression tests for restoring attached Compose Postgres snapshots without schema.sql."""

from __future__ import annotations

import json
from pathlib import Path

from fi.alk.harness.provision import ProvisionedEnvironment
from fi.alk.harness.world.snapshot import MANIFEST, restore
from fi.alk.harness.world.stores.postgres import AttachedPostgresStore


class _FakeAttachedPostgres(AttachedPostgresStore):
    """In-memory stub of AttachedPostgresStore to verify restore() without Docker."""

    def __init__(self) -> None:
        super().__init__("postgresql://app:secret@127.0.0.1:54320/appdb")
        self.started = False
        self.loaded_paths: list[Path] = []

    def start(self) -> None:
        self.started = True

    def load_from(self, path: str | Path) -> None:
        self.loaded_paths.append(Path(path))


class _FakeHarnessStore:
    """In-memory stub of a harness-owned store returned by open_store()."""

    connection = None

    def __init__(self) -> None:
        self.started = False
        self.loaded_paths: list[Path] = []

    def start(self) -> None:
        self.started = True

    def load_from(self, path: str | Path) -> None:
        self.loaded_paths.append(Path(path))


def _write_minimal_postgres_snapshot(root: Path, *, with_schema: bool = False) -> None:
    (root / MANIFEST).write_text(
        json.dumps(
            {
                "agent": "demo-agent",
                "store": "postgres",
                "tools": [],
                "tool_specs": [],
            }
        ),
        encoding="utf-8",
    )
    (root / "store.json").write_text(
        json.dumps({"rows": {}, "counters": {}}), encoding="utf-8"
    )
    if with_schema:
        (root / "schema.sql").write_text("CREATE TABLE items (id INT);", encoding="utf-8")


def _compose_db_env(root: Path) -> ProvisionedEnvironment:
    return ProvisionedEnvironment(
        source=str(root),
        compose_file=str(root / "compose.yml"),
        project="demo-proj",
        services=["db"],
        service_endpoints=[
            {
                "service": "db",
                "kind": "postgres",
                "protocol": "postgres",
                "container_port": 5432,
                "host_port": 54320,
                "configured_host_port": 5432,
                "external_address": "postgresql://127.0.0.1:54320",
                "internal_address": "postgresql://db:5432",
                "configuration_names": ["DATABASE_URL"],
                "readiness_path": "",
            }
        ],
        overrides={"DATABASE_URL": "postgresql://app:secret@127.0.0.1:54320/appdb"},
        running=True,
    )


def test_restore_uses_attached_postgres_store_without_schema_sql(tmp_path, monkeypatch):
    _write_minimal_postgres_snapshot(tmp_path)
    assert not (tmp_path / "schema.sql").exists()

    _compose_db_env(tmp_path).save(tmp_path)

    fake_store = _FakeAttachedPostgres()
    monkeypatch.setattr(
        "fi.alk.harness.provision.attached_postgres_store",
        lambda dest: fake_store,
    )

    world = restore(tmp_path, isolate_source=False)

    assert world.store is fake_store
    assert fake_store.started is True
    assert fake_store.loaded_paths == [tmp_path]


def test_restore_uses_attached_postgres_store_by_service_name(tmp_path, monkeypatch):
    _write_minimal_postgres_snapshot(tmp_path)

    env = ProvisionedEnvironment(
        source=str(tmp_path),
        compose_file=str(tmp_path / "compose.yml"),
        project="demo-proj",
        services=["postgres"],
        overrides={"DATABASE_URL": "postgresql://postgres:pw@127.0.0.1:54321/app"},
        running=True,
    )
    env.save(tmp_path)

    fake_store = _FakeAttachedPostgres()
    monkeypatch.setattr(
        "fi.alk.harness.provision.attached_postgres_store",
        lambda dest: fake_store,
    )

    world = restore(tmp_path, isolate_source=False)

    assert world.store is fake_store
    assert fake_store.loaded_paths == [tmp_path]


def test_restore_with_schema_sql_uses_harness_store_not_attached(tmp_path, monkeypatch):
    """A harness-owned Postgres snapshot (which writes schema.sql) must not attach
    into the repository's own Compose database even when a postgres endpoint exists."""
    _write_minimal_postgres_snapshot(tmp_path, with_schema=True)
    assert (tmp_path / "schema.sql").exists()

    _compose_db_env(tmp_path).save(tmp_path)

    attached_calls: list[Path] = []
    monkeypatch.setattr(
        "fi.alk.harness.provision.attached_postgres_store",
        lambda dest: attached_calls.append(Path(dest)),
    )
    fake_harness_store = _FakeHarnessStore()
    opened_kinds: list[str] = []

    def _fake_open_store(kind: str, *_args, **_kwargs):
        opened_kinds.append(kind)
        return fake_harness_store

    monkeypatch.setattr("fi.alk.harness.world.stores.open_store", _fake_open_store)

    world = restore(tmp_path, isolate_source=False)

    assert attached_calls == []
    assert opened_kinds == ["postgres"]
    assert world.store is fake_harness_store
    assert fake_harness_store.loaded_paths == [tmp_path]
