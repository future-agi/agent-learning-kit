"""Unit tests for adopted_state encoding, HostedWorld read-back/write-guard, and diagnostics."""

from __future__ import annotations

import copy
import json
import random
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness import adopted_state
from fi.alk.harness.diagnostics import RepairOwner, diagnostic_policy
from fi.alk.harness.world.errors import (
    STATE_INVALID_KINDS,
    WorldReadOnly,
    WorldStateInvalid,
    WorldStateWriteUnsupported,
    state_invalid_code,
)
from fi.alk.harness.world.handle import HostedWorld
from fi.alk.harness.world.snapshot import world_state_digest


class _FakeStore:
    def __init__(self, tables: dict[str, list[dict[str, Any]]]) -> None:
        self._tables = tables

    def query(self, sql: str, params: Any = ()) -> list[dict[str, Any]]:
        _ = params
        if "pg_tables" in sql:
            return [{"tablename": name} for name in self._tables]
        return []

    def dump_tables(self, tables: list[str]) -> dict[str, list[dict[str, Any]]]:
        return {name: list(self._tables.get(name, [])) for name in tables}


def _world(
    tables: dict[str, list[dict[str, Any]]],
    adopted_shapes: dict[str, dict[str, str]] | None = None,
) -> HostedWorld:
    baseline = {name: len(rows) for name, rows in tables.items()}
    return HostedWorld(
        _FakeStore(tables),  # type: ignore[arg-type]
        world_index=0,
        rng=random.Random(0),
        baseline_row_counts=baseline,
        adopted_shapes=adopted_shapes,
    )


def test_read_back_round_trips_keyed_rows_values_and_scalar() -> None:
    keyed_rows = [
        {"_id": "ord-2", "_ord": 1, "doc": json.dumps({"total": 20})},
        {"_id": "ord-1", "_ord": 0, "doc": json.dumps({"total": 10})},
    ]
    rebuilt = adopted_state.read_back("orders", keyed_rows, {"kind": adopted_state.KEYED})
    assert list(rebuilt.keys()) == ["ord-1", "ord-2"]
    assert rebuilt["ord-1"] == {"total": 10}

    list_rows = [
        {"_ord": 0, "doc": json.dumps("alpha")},
        {"_ord": 1, "doc": json.dumps("beta")},
    ]
    assert adopted_state.read_back("tags", list_rows, {"kind": adopted_state.VALUES}) == [
        "alpha",
        "beta",
    ]

    scalar_rows = [{"_ord": 0, "doc": json.dumps(42.5)}]
    assert adopted_state.read_back("limit", scalar_rows, {"kind": adopted_state.SCALAR}) == 42.5


def test_read_back_rejects_duplicate_key_and_multiple_scalar_rows() -> None:
    dup_rows = [
        {"_id": "k1", "_ord": 0, "doc": json.dumps({"a": 1})},
        {"_id": "k1", "_ord": 1, "doc": json.dumps({"a": 2})},
    ]
    with pytest.raises(adopted_state.AdoptedStateError):
        adopted_state.read_back("orders", dup_rows, {"kind": adopted_state.KEYED})

    multi_scalar = [
        {"_ord": 0, "doc": json.dumps(1)},
        {"_ord": 1, "doc": json.dumps(2)},
    ]
    with pytest.raises(adopted_state.AdoptedStateError):
        adopted_state.read_back("flag", multi_scalar, {"kind": adopted_state.SCALAR})


def test_hosted_world_read_back_frozen_view_write_guard_and_digest() -> None:
    tables = {
        "orders": [
            {"_id": "o1", "_ord": 0, "doc": json.dumps({"status": "open"})},
        ]
    }
    shapes = {"orders": {"kind": adopted_state.KEYED}}
    world = _world(tables, adopted_shapes=shapes)

    # Writable handle returns shaped dict.
    assert world.state()["orders"] == {"o1": {"status": "open"}}
    assert world._execution_state()["adopted_shapes"] == shapes

    # Read-only handle returns frozen nested dict; copying yields a normal writable dict.
    ro_state = world.read_only().state()
    assert ro_state["orders"] == {"o1": {"status": "open"}}
    with pytest.raises(WorldReadOnly):
        ro_state["orders"]["o2"] = {"status": "closed"}
    with pytest.raises(WorldReadOnly):
        ro_state["orders"]["o1"]["status"] = "mutated"
    copied = copy.deepcopy(ro_state["orders"])
    copied["o2"] = {"status": "closed"}
    assert "o2" in copied

    # Writes to carried collections fail closed with WorldStateWriteUnsupported.
    with pytest.raises(WorldStateWriteUnsupported) as put_exc:
        world.put("orders", {"status": "new"})
    assert state_invalid_code(str(put_exc.value)) == "adopted_state_write_unsupported"
    with pytest.raises(WorldStateWriteUnsupported):
        world.change("orders", "o1", {"status": "closed"})
    with pytest.raises(WorldStateWriteUnsupported):
        world.drop("orders", "o1")

    # Digest hashes raw table rows (so changing row doc changes the digest).
    d1 = world_state_digest(world)
    tables2 = {
        "orders": [
            {"_id": "o1", "_ord": 0, "doc": json.dumps({"status": "closed"})},
        ]
    }
    d2 = world_state_digest(_world(tables2, adopted_shapes=shapes))
    assert d1 != d2


def test_hosted_world_raises_world_state_invalid_on_corrupt_carried_row() -> None:
    tables = {
        "orders": [
            {"_id": None, "_ord": 0, "doc": json.dumps({"status": "open"})},
        ]
    }
    world = _world(tables, adopted_shapes={"orders": {"kind": adopted_state.KEYED}})
    with pytest.raises(WorldStateInvalid) as exc:
        world.state()
    assert state_invalid_code(str(exc.value)) == "adopted_state_invalid"
    assert set(STATE_INVALID_KINDS) == {
        "adopted_state_invalid",
        "adopted_state_write_unsupported",
    }


def test_adopted_state_diagnostic_codes_registered_as_unsupported() -> None:
    for code in (
        "adopted_state_not_hosted",
        "adopted_state_check_unsupported",
        "adopted_state_invalid",
        "adopted_state_write_unsupported",
    ):
        assert diagnostic_policy(code).owner is RepairOwner.UNSUPPORTED


def test_write_and_read_shapes_round_trip(tmp_path: Path) -> None:
    shapes = {"orders": {"kind": adopted_state.KEYED}}
    path = adopted_state.write_shapes(tmp_path, shapes)
    assert path.name == adopted_state.SHAPES_FILE
    assert adopted_state.read_shapes(tmp_path) == shapes
