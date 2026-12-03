"""A world whose data the agent keeps in its own frozen state (``state.json``): the hosted seed carries it, read-only,
and scenarios with a code check, or whose setup writes a carried collection, are left out of the validated set,
noticed and refused if a run asks for them."""

from __future__ import annotations

import asyncio
import copy
import io
import json
import pickle
import random
import re
import shutil
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from fi.alk.harness import adopted_state
from fi.alk.harness.authoring_runtime_validation import (
    RuntimeValidationError,
    _adopted_exclusions,
    _exclusion_counts,
    _state_invalid_error,
    _stored_in_world,
    validate_and_repair,
    validate_once,
)
from fi.alk.harness.bundle_author_v2 import (
    AdoptedStateRejected,
    _adopted_seed_sql,
    _adopted_world,
    _carried_world,
    _carry_adopted_state,
    _generic_postgres_seed_artifacts,
    _mark_exclusions,
    _seed_carries_state,
)
from fi.alk.harness.catalogue import Catalogue, SubGoal, save_catalogue
from fi.alk.harness.certification import GenericHarnessArtifactStore
from fi.alk.harness.compile.postgres import compile_postgres
from fi.alk.harness.diagnostics import HarnessDiagnostic
from fi.alk.harness.folder import read_all, write_folder, write_index
from fi.alk.harness.hosted_scheduler import _run_phase
from fi.alk.harness.job import FailureDomain, HarnessStage
from fi.alk.harness.process_runtime import GenericWorldSeedError, _compose_seed_source_model
from fi.alk.harness.prove import checks_for, judged_only
from fi.alk.harness.repair_patch import RepairPatchRejected
from fi.alk.harness.scenario import Scenario
from fi.alk.harness.source_model import LogicalType, SourceColumn, SourceModel, SourceTable
from fi.alk.harness.world.errors import (
    WorldReadOnly,
    WorldStateInvalid,
    WorldStateWriteUnsupported,
    WorldUnavailable,
)
from fi.alk.harness.world.handle import HostedWorld
from fi.alk.harness.world.snapshot import restore, world_state_digest
from fi.alk.harness.world.stores.inprocess import ID as INPROCESS_ID
from fi.alk.harness.world_import.sqlite import import_sqlite_world
from fi.alk.harness.world_ir import WorldIR, WorldRow, WorldTable, WorldValue

CODE_CHECK = "def check(world, calls):\n    return None\n"
UNSUPPORTED = "code-checked scenarios are not supported on adopted-state worlds yet"

# The shape an agent keeps its data in: records keyed by id, a keyed group with nothing in it yet, and a list of
# plain values.
STATE = {
    "orders": {
        "NW-5003": {
            "customer_id": "C-1003",
            "placed": "2026-11-22",
            "total": 240.0,
            "items": [{"sku": "x"}],
        }
    },
    "approvals": {},
    "verified": [],
}

# What a carried table is declared as in the hosted schema: a keyed collection's, and a list's or one value's. The
# record is the JSON text it was written as, never jsonb, which would read a float such as 1e+16 back as an integer.
KEYED_DDL = 'CREATE TABLE IF NOT EXISTS "{name}" ("_id" text PRIMARY KEY, "_ord" bigint NOT NULL, "doc" text);'
LISTED_DDL = 'CREATE TABLE IF NOT EXISTS "{name}" ("_ord" bigint PRIMARY KEY, "doc" text);'


def _suite(root: Path, *, judged: int = 4, coded: int = 1) -> list[Scenario]:
    catalogue = Catalogue(
        sub_goals=[
            SubGoal(name="explained", judged="The agent explained its answer."),
            SubGoal(name="refund_recorded", check=CODE_CHECK),
            SubGoal(name="identity_checked", check=CODE_CHECK),
        ]
    )
    suite = [Scenario(name=f"judged-{index}", sub_goals=["explained"]) for index in range(judged)]
    suite += [
        Scenario(name=f"coded-{index}", sub_goals=["explained", "refund_recorded", "identity_checked"])
        for index in range(coded)
    ]
    save_catalogue(catalogue, root)
    for scenario in suite:
        write_folder(scenario, catalogue, root)
    return suite


def _authoring(tmp_path: Path, state=STATE, name: str = "authoring") -> Path:
    authoring = tmp_path / name
    authoring.mkdir()
    with closing(sqlite3.connect(authoring / "world.sqlite")) as connection:
        connection.execute("CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT)")
        connection.execute("INSERT INTO meta VALUES ('region', 'eu')")
        connection.commit()
    if state is not None:
        (authoring / "state.json").write_text(json.dumps(state), encoding="utf-8")
    return authoring


def _seed(tmp_path: Path, authoring: Path, **options):
    source = tmp_path / "source"
    source.mkdir(exist_ok=True)
    staging = tmp_path / "staging"
    (staging / "seed").mkdir(parents=True)
    contract = options.pop("contract", {"data_store": {"kind": "in_process"}})
    result = _generic_postgres_seed_artifacts(
        authoring,
        staging,
        source=source,
        contract=contract,
        prefix="",
        allow_harness_owned_schema=True,
    )
    return staging, result


def _sealed(tmp_path: Path, authoring: Path) -> Path:
    """A staged bundle as a build seals it: the world with the state carried in, and the schema it is migrated by."""
    staging, _ = _seed(tmp_path, authoring)
    return staging


def _tables(path: Path) -> set[str]:
    with closing(sqlite3.connect(path)) as connection:
        return {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}


# -- which scenarios are left out ------------------------------------------------------------------------------


def test_a_scenario_with_any_code_check_is_excluded_and_the_judged_only_ones_are_not(tmp_path: Path) -> None:
    _suite(tmp_path, judged=4, coded=1)

    excluded = adopted_state.excluded_scenarios(tmp_path)

    assert [(item.scenario_key, item.checks) for item in excluded] == [
        ("coded-0", ("refund_recorded", "identity_checked"))
    ]
    assert excluded[0].message.endswith(UNSUPPORTED)
    assert "coded-0" in excluded[0].message and "refund_recorded, identity_checked" in excluded[0].message
    assert excluded[0].notice()["code"] == "adopted_state_check_unsupported"


def test_the_exclusion_is_the_proofs_own_judged_only_definition(tmp_path: Path) -> None:
    suite = _suite(tmp_path, judged=2, coded=1)
    catalogue = Catalogue(
        sub_goals=[
            SubGoal(name="explained", judged="x"),
            SubGoal(name="refund_recorded", check=CODE_CHECK),
            SubGoal(name="identity_checked", check=CODE_CHECK),
        ]
    )

    for scenario in suite:
        coded = bool(checks_for(scenario, catalogue))
        assert judged_only(scenario, catalogue) is (not coded)
        assert any(item.scenario_key == scenario.scenario_key for item in adopted_state.excluded_scenarios(tmp_path)) is coded


def test_a_scenario_that_cannot_be_read_or_a_missing_catalogue_is_an_error_not_a_pass(tmp_path: Path) -> None:
    _suite(tmp_path)
    (tmp_path / "scenarios/judged-0/scenario.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(adopted_state.AdoptedStateError, match="judged-0"):
        adopted_state.excluded_scenarios(tmp_path)

    other = tmp_path / "other"
    _suite(other)
    (other / "sub_goals.json").unlink()
    with pytest.raises(adopted_state.AdoptedStateError, match="sub_goals.json"):
        adopted_state.excluded_scenarios(other)
    # No scenarios, nothing to tell apart.
    assert adopted_state.excluded_scenarios(tmp_path / "empty") == []


def test_an_exclusion_naming_no_scenario_is_an_error() -> None:
    scenarios = [SimpleNamespace(scenario_key="a"), SimpleNamespace(scenario_key="b")]
    with pytest.raises(adopted_state.AdoptedStateError, match="gone"):
        adopted_state.split(scenarios, [adopted_state.Exclusion("gone", "gone", ("c",))])

    active, left_out = adopted_state.split(scenarios, [adopted_state.Exclusion("b", "b", ("c",))])
    assert [one.scenario_key for one in active] == ["a"]
    assert [one.scenario_key for one in left_out] == ["b"]
    # A selected trial of a scenario is matched by the scenario it was selected from.
    trial = SimpleNamespace(scenario_key="b-trial-1", source_scenario_key="b")
    assert adopted_state.split([trial], [adopted_state.Exclusion("b", "b", ("c",))]) == ([], [trial])


def test_the_scenario_index_marks_excluded_scenarios_and_is_unchanged_without_them(tmp_path: Path) -> None:
    _suite(tmp_path, judged=2, coded=1)
    index = write_index(read_all(tmp_path), tmp_path)
    plain = index.read_bytes()
    assert all("excluded" not in entry for entry in json.loads(plain))

    adopted_state.write_excluded(tmp_path / "generic-harness", adopted_state.excluded_scenarios(tmp_path))
    write_index(read_all(tmp_path), tmp_path)

    entries = {entry["name"]: entry for entry in json.loads(index.read_text(encoding="utf-8"))}
    assert entries["coded-0"]["excluded"] is True
    assert entries["coded-0"]["excluded_reason"] == "adopted_state_check_unsupported"
    assert entries["coded-0"]["excluded_checks"] == ["refund_recorded", "identity_checked"]
    assert UNSUPPORTED in entries["coded-0"]["notice"]
    assert all("excluded" not in entries[name] for name in ("judged-0", "judged-1"))

    (tmp_path / "generic-harness" / adopted_state.EXCLUDED_FILE).unlink()
    write_index(read_all(tmp_path), tmp_path)
    assert index.read_bytes() == plain


# -- the hosted seed carries the frozen state ---------------------------------------------------------------------


def test_the_generic_seed_carries_keyed_state_as_rows(tmp_path: Path) -> None:
    authoring = _authoring(tmp_path)

    staging, (migrations, seed_files, adopted) = _seed(tmp_path, authoring)

    schema = (staging / "seed/source-schema.sql").read_text(encoding="utf-8")
    assert migrations == ["seed/source-schema.sql"]
    assert seed_files == ["seed/world.sqlite"]
    assert adopted[:2] == ["world.sqlite", "state.json"]
    # One row per record: its key, the position it was written at, and the record itself as JSON text.
    assert KEYED_DDL.format(name="orders") in schema
    # Groups with nothing in them are still tables, so a check's `state()` does not miss them.
    assert KEYED_DDL.format(name="approvals") in schema
    assert LISTED_DDL.format(name="verified") in schema
    # The world's own table is declared once.
    assert schema.count('CREATE TABLE IF NOT EXISTS "meta"') == 1
    with closing(sqlite3.connect(staging / "seed/world.sqlite")) as connection:
        orders = connection.execute("SELECT _id, _ord, doc FROM orders").fetchall()
        assert [(key, position, json.loads(doc)) for key, position, doc in orders] == [
            ("NW-5003", 0, STATE["orders"]["NW-5003"])
        ]
        assert connection.execute("SELECT count(*) FROM approvals").fetchone() == (0,)
        assert connection.execute("SELECT v FROM meta WHERE k = 'region'").fetchone() == ("eu",)


def test_the_generic_seed_without_frozen_state_is_exactly_the_world(tmp_path: Path) -> None:
    authoring = _authoring(tmp_path, state=None)

    staging, (_migrations, seed_files, adopted) = _seed(tmp_path, authoring)

    assert seed_files == ["seed/world.sqlite"]
    assert (staging / "seed/world.sqlite").read_bytes() == (authoring / "world.sqlite").read_bytes()
    assert "state.json" not in adopted
    schema = (staging / "seed/source-schema.sql").read_text(encoding="utf-8")
    assert "orders" not in schema


def test_the_generic_seed_adds_state_to_a_source_schema(tmp_path: Path) -> None:
    authoring = _authoring(tmp_path)
    source = tmp_path / "source"
    (source / "db").mkdir(parents=True)
    (source / "db/schema.sql").write_text("CREATE TABLE customers (id text PRIMARY KEY);\n", encoding="utf-8")

    staging, (_migrations, seed_files, adopted) = _seed(
        tmp_path, authoring, contract={"data_store": {"kind": "postgres"}}
    )

    schema = (staging / "seed/source-schema.sql").read_text(encoding="utf-8")
    assert "CREATE TABLE customers" in schema
    assert 'CREATE TABLE IF NOT EXISTS "orders"' in schema
    assert seed_files == ["seed/world.sqlite"]
    assert "db/schema.sql" in " ".join(adopted) and "state.json" in adopted


def test_a_table_the_database_holds_wins_over_a_state_collection_of_the_same_name(tmp_path: Path) -> None:
    authoring = _authoring(tmp_path, state={"meta": {"region": {"v": "us"}}, "orders": {"A": {"total": 1}}})

    staging, _ = _seed(tmp_path, authoring)

    with closing(sqlite3.connect(staging / "seed/world.sqlite")) as connection:
        assert connection.execute("SELECT k, v FROM meta").fetchall() == [("region", "eu")]
        assert connection.execute("SELECT _id, doc FROM orders").fetchall() == [("A", '{"total":1}')]
    schema = (staging / "seed/source-schema.sql").read_text(encoding="utf-8")
    assert schema.count('CREATE TABLE IF NOT EXISTS "meta"') == 1


def test_a_state_that_is_not_a_mapping_is_the_one_collection_state(tmp_path: Path) -> None:
    authoring = _authoring(tmp_path, state=[{"a": 1}, {"a": 2}])
    scratch = tmp_path / "scratch"
    scratch.mkdir()

    built = _adopted_world(authoring, scratch)

    assert built is not None
    path, created, _declared, shapes = built
    assert created == ["state"]
    assert shapes == {"state": {"kind": "rows"}}
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("SELECT _ord, doc FROM state").fetchall() == [(0, '{"a":1}'), (1, '{"a":2}')]


def test_every_record_is_carried_whole_whatever_its_fields_and_their_types(tmp_path: Path) -> None:
    # Fields of mixed types across records, records with fields the others lack, and field names that differ only in
    # case: the table is the same three columns whatever the records hold.
    records = [{"v": 1, "f": 1.5, "b": True, "n": 7}, {"v": "x", "f": 2, "extra": [1]}, {"x": 1, "X": 2}]
    authoring = _authoring(tmp_path, state={"t": records})
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    built = _adopted_world(authoring, scratch)
    assert built is not None

    with closing(sqlite3.connect(built[0])) as connection:
        types = {row[1]: row[2] for row in connection.execute("PRAGMA table_info(t)")}
        assert types == {"_ord": "INTEGER", "doc": "TEXT"}
        held = connection.execute("SELECT _ord, doc FROM t").fetchall()
    assert sorted((position, json.loads(doc)) for position, doc in held) == list(enumerate(records))
    # The record is JSON text, parsed only when read back; a key is text whatever it reads as.
    assert built[2] == {("t", "doc"): "TEXT"}


def test_untrusted_names_and_values_are_quoted_in_the_generated_sql(tmp_path: Path) -> None:
    name = 'it\'s "q"; DROP TABLE x'
    authoring = _authoring(tmp_path, state={name: {"k'1": {"note": "O'Brien"}}})

    sql, adopted = _adopted_seed_sql(authoring)

    assert adopted == ["world.sqlite", "state.json"]
    assert 'CREATE TABLE IF NOT EXISTS "it\'s ""q""; DROP TABLE x"' in sql
    assert """'{"note":"O''Brien"}'""" in sql
    assert "'k''1'" in sql


def test_the_non_generic_seed_carries_the_state_after_the_worlds_own_rows(tmp_path: Path) -> None:
    authoring = _authoring(tmp_path)

    sql, adopted = _adopted_seed_sql(authoring)

    assert adopted == ["world.sqlite", "state.json"]
    assert sql.index('CREATE TABLE IF NOT EXISTS "meta"') < sql.index('CREATE TABLE IF NOT EXISTS "orders"')
    assert KEYED_DDL.format(name="orders") in sql
    assert (
        """INSERT INTO "orders" ("_id", "_ord", "doc") VALUES ('NW-5003', 0, '{"customer_id":"C-1003","""
        """"placed":"2026-11-22","total":240.0,"items":[{"sku":"x"}]}');"""
    ) in sql

    # Without frozen state, nothing is added and nothing is named.
    plain = _authoring(tmp_path, state=None, name="plain")
    plain_sql, plain_adopted = _adopted_seed_sql(plain)
    assert plain_adopted == ["world.sqlite"] and "orders" not in plain_sql


# -- an untrusted, malformed or oversized state is a typed refusal -----------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        "{not json",
        '{"a": NaN}',
        '{"a": Infinity}',
        '{"a": [{"x": 1e999}]}',
        '{"a": [{"x": "\\u0000"}]}',
        '{"a": [{"\\ud800": 1}]}',
        '{"a": [{"x": 18446744073709551616}]}',
        '{"": [{"x": 1}]}',
        '{"sqlite_x": [{"x": 1}]}',
        '{"_alk_x": [{"x": 1}]}',
        '{"harness_seed_sentinel": [{"x": 1}]}',
        '{"' + "n" * 64 + '": [{"x": 1}]}',
        '{"a": [{"x": 1}], "A": [{"x": 1}]}',
        '{"a": ' + "[" * 100 + "]" * 100 + "}",
        '{"a": {"k\\u0000": {"x": 1}}}',
        "[" * 5000 + "]" * 5000,
        "\xff\xfe",
    ],
)
def test_a_malformed_state_is_a_typed_environment_refusal_never_a_traceback(tmp_path: Path, raw: str) -> None:
    authoring = _authoring(tmp_path, state=None)
    (authoring / "state.json").write_bytes(raw.encode("latin-1"))
    seed = tmp_path / "seed"
    seed.mkdir()

    with pytest.raises(AdoptedStateRejected) as rejected:
        _carry_adopted_state(authoring, seed)

    assert rejected.value.code == "adopted_state_invalid"
    assert "state.json" in str(rejected.value)
    assert not (seed / "world.sqlite").exists()


def test_an_oversized_state_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed = tmp_path / "seed"
    seed.mkdir()
    monkeypatch.setattr(adopted_state, "MAX_STATE_BYTES", 64)
    with pytest.raises(AdoptedStateRejected, match="larger than"):
        _carry_adopted_state(_authoring(tmp_path, name="big"), seed)

    monkeypatch.setattr(adopted_state, "MAX_STATE_BYTES", 4 * 1024 * 1024)
    monkeypatch.setattr(adopted_state, "MAX_STATE_ROWS", 2)
    many = _authoring(tmp_path, state={"a": [{"x": 1}, {"x": 2}, {"x": 3}]}, name="many")
    with pytest.raises(AdoptedStateRejected, match="more than 2 records"):
        _carry_adopted_state(many, seed)

    monkeypatch.setattr(adopted_state, "MAX_STATE_ROWS", 100_000)
    monkeypatch.setattr(adopted_state, "MAX_COLUMNS", 3)
    wide = _authoring(tmp_path, state={"a": [{"p": 1, "q": 2, "r": 3, "s": 4}]}, name="wide")
    with pytest.raises(AdoptedStateRejected, match="more than 3 fields"):
        _carry_adopted_state(wide, seed)


def test_a_state_beside_no_sqlite_world_cannot_be_carried(tmp_path: Path) -> None:
    authoring = tmp_path / "authoring"
    (authoring / "generic-harness").mkdir(parents=True)
    (authoring / "generic-harness/world-ir.json").write_text("{}", encoding="utf-8")
    (authoring / "state.json").write_text("{}", encoding="utf-8")

    with pytest.raises(AdoptedStateRejected, match="no world.sqlite"):
        _seed(tmp_path, authoring)


# -- a sealed bundle is checked against the world with the state carried, by what it holds -----------------------


def test_a_sealed_seed_is_compared_by_content_not_bytes(tmp_path: Path) -> None:
    authoring = _authoring(tmp_path)
    seed = tmp_path / "seed"
    seed.mkdir()
    _carry_adopted_state(authoring, seed)
    sealed = seed / "world.sqlite"
    assert _seed_carries_state(authoring, sealed)

    # The same world written out again as another file, beside the same shapes record, still matches.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    shutil.copy2(seed / adopted_state.SHAPES_FILE, elsewhere / adopted_state.SHAPES_FILE)
    rewritten = elsewhere / "world.sqlite"
    with closing(sqlite3.connect(sealed)) as source, closing(sqlite3.connect(rewritten)) as target:
        target.executescript("\n".join(source.iterdump()))
    assert _seed_carries_state(authoring, rewritten)

    # The plain world is not what an adopted world seeds, and neither is a seed with other state.
    assert not _seed_carries_state(authoring, authoring / "world.sqlite")
    assert not _seed_carries_state(authoring, tmp_path / "missing.sqlite")
    (authoring / "state.json").write_text(json.dumps({"orders": {"NW-5003": {"total": 1.0}}}), encoding="utf-8")
    assert not _seed_carries_state(authoring, sealed)


def test_a_reseal_keeps_the_carried_tables_when_the_world_is_edited(tmp_path: Path) -> None:
    authoring = _authoring(tmp_path)
    staging = _sealed(tmp_path, authoring)
    sealed = staging / "seed/world.sqlite"

    # Nothing changed: nothing is rewritten.
    assert _carried_world(authoring, staging) == set()

    with closing(sqlite3.connect(authoring / "world.sqlite")) as connection:
        connection.execute("INSERT INTO meta VALUES ('tier', 'gold')")
        connection.commit()
    assert _carried_world(authoring, staging) == {"seed/world.sqlite"}

    assert {"meta", "orders", "approvals", "verified"} <= _tables(sealed)
    with closing(sqlite3.connect(sealed)) as connection:
        assert connection.execute("SELECT count(*) FROM meta").fetchone() == (2,)
        assert connection.execute("SELECT _id FROM orders").fetchall() == [("NW-5003",)]
    assert _carried_world(authoring, staging) == set()


def test_a_reseal_carries_changed_rows_but_refuses_a_state_the_sealed_schema_does_not_declare(tmp_path: Path) -> None:
    authoring = _authoring(tmp_path)
    staging = _sealed(tmp_path, authoring)
    sealed = staging / "seed/world.sqlite"

    def orders() -> list[Any]:
        with closing(sqlite3.connect(sealed)) as connection:
            return [json.loads(doc) for (doc,) in connection.execute("SELECT doc FROM orders")]

    # The same collections with other values: the rows are carried.
    changed = {**STATE, "orders": {"NW-5003": {**STATE["orders"]["NW-5003"], "total": 300.0}}}
    (authoring / "state.json").write_text(json.dumps(changed), encoding="utf-8")
    assert _carried_world(authoring, staging) == {"seed/world.sqlite"}
    assert [order["total"] for order in orders()] == [300.0]

    # A field's type, or a field, is the record's own: the rows are carried, the schema is unchanged.
    retyped = {**changed, "orders": {"NW-5003": {**changed["orders"]["NW-5003"], "total": "300", "note": None}}}
    (authoring / "state.json").write_text(json.dumps(retyped), encoding="utf-8")
    assert _carried_world(authoring, staging) == {"seed/world.sqlite"}
    assert orders() == [retyped["orders"]["NW-5003"]]

    # A collection the migrated schema never declared would fail every hosted seed.
    before = sealed.read_bytes()
    (authoring / "state.json").write_text(json.dumps({**retyped, "refunds": {"R-1": {"amount": 5}}}), encoding="utf-8")
    with pytest.raises(AdoptedStateRejected, match="build the environment again"):
        _carried_world(authoring, staging)
    assert sealed.read_bytes() == before


def test_a_reseal_of_a_world_ir_seed_refuses_state_added_after_the_build(tmp_path: Path) -> None:
    authoring = _authoring(tmp_path)
    staging = tmp_path / "staging"
    (staging / "seed").mkdir(parents=True)
    (staging / "seed/world-ir.json").write_text("{}", encoding="utf-8")
    (staging / "seed/source-model.json").write_text("{}", encoding="utf-8")

    with pytest.raises(AdoptedStateRejected, match="added after this bundle was built"):
        _carried_world(authoring, staging)


# -- carried values keep their shape, and every bound is typed -------------------------------------------------


def test_a_state_string_that_reads_as_json_stays_a_string(tmp_path: Path) -> None:
    deep = "[" * 5000 + "]" * 5000
    state = {"t": [{"s": "[]"}, {"s": "{}"}], "d": [{"s": deep}], "v": ["[]", "5"], "k": {"[1]": {"s": "x"}}}
    authoring = _authoring(tmp_path, state=state)

    tables, shapes = _sealed_seed(tmp_path, authoring)

    staging = tmp_path / "staging"
    schema = (staging / "seed/source-schema.sql").read_text(encoding="utf-8")
    for name in ("t", "d", "v"):
        assert LISTED_DDL.format(name=name) in schema
    # A key that reads as JSON is still text.
    assert KEYED_DDL.format(name="k") in schema
    sql, _adopted = _adopted_seed_sql(authoring)
    assert """INSERT INTO "t" ("_ord", "doc") VALUES (0, '{"s":"[]"}');""" in sql
    assert """INSERT INTO "v" ("_ord", "doc") VALUES (0, '"[]"');""" in sql
    assert """INSERT INTO "v" ("_ord", "doc") VALUES (1, '"5"');""" in sql
    # Compared by what it holds without reading the strings as JSON.
    assert _seed_carries_state(authoring, staging / "seed/world.sqlite")
    # And read back on a hosted world as the strings they are.
    assert _hosted(tables, shapes).state() == {**state, "meta": [{"k": "region", "v": "eu"}]}


def test_a_collection_whose_records_have_different_fields_reads_back_without_fields_they_lack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The bound is on one record's fields, never on the fields of all of them together.
    monkeypatch.setattr(adopted_state, "MAX_COLUMNS", 3)
    ragged = [{"p": 1, "q": 2}, {"r": 3, "s": 4}, {}]
    authoring = _authoring(tmp_path, state={"a": ragged, "k": {"x": {"p": 1}, "y": {"q": [None]}}})

    tables, shapes = _sealed_seed(tmp_path, authoring)
    hosted = _hosted(tables, shapes).state()

    assert hosted["a"] == ragged
    assert hosted["k"] == {"x": {"p": 1}, "y": {"q": [None]}}
    assert all(None not in record.values() for record in hosted["a"])


def test_the_collection_row_bound_matches_what_a_hosted_world_reads_back() -> None:
    from fi.alk.harness.world.handle import STATE_ROW_CAP

    assert adopted_state.MAX_COLLECTION_ROWS == STATE_ROW_CAP == 5000


@pytest.mark.parametrize("count", [5000, 5001])
def test_a_collection_past_the_hosted_row_bound_is_refused_at_build(tmp_path: Path, count: int) -> None:
    authoring = _authoring(tmp_path, state={"events": [{"n": index} for index in range(count)]})
    seed = tmp_path / "seed"
    seed.mkdir()

    if count <= adopted_state.MAX_COLLECTION_ROWS:
        _carry_adopted_state(authoring, seed)
        assert (seed / "world.sqlite").is_file()
        return
    with pytest.raises(AdoptedStateRejected, match="holds 5001 records, more than the 5000") as rejected:
        _carry_adopted_state(authoring, seed)

    assert rejected.value.code == "adopted_state_invalid"
    assert not (seed / "world.sqlite").exists()


@pytest.mark.parametrize(
    "key, refused",
    [
        ("k" * 1024, False),
        ("k" * 1025, True),
        # Counted in UTF-8 bytes, not characters: each of these is two.
        ("é" * 512, False),
        ("é" * 513, True),
    ],
)
def test_a_key_longer_than_the_hosted_primary_key_holds_is_refused_at_build(
    tmp_path: Path, key: str, refused: bool
) -> None:
    assert adopted_state.MAX_KEY_BYTES == 1024
    authoring = _authoring(tmp_path, state={"orders": {key: {"total": 1}}, "limits": {key: 5}})
    seed = tmp_path / "seed"
    seed.mkdir()

    if not refused:
        _carry_adopted_state(authoring, seed)
        assert (seed / "world.sqlite").is_file()
        return
    with pytest.raises(AdoptedStateRejected, match="longer than 1024 bytes") as rejected:
        _carry_adopted_state(authoring, seed)

    assert rejected.value.code == "adopted_state_invalid"
    assert "state.json" in str(rejected.value)
    assert not any(seed.iterdir())


def test_the_carried_tables_start_on_their_own_line_after_a_schema_ending_in_a_comment(tmp_path: Path) -> None:
    authoring = _authoring(tmp_path)
    source = tmp_path / "source"
    (source / "db").mkdir(parents=True)
    (source / "db/schema.sql").write_text(
        "CREATE TABLE customers (id text PRIMARY KEY);\n-- end of schema", encoding="utf-8"
    )

    staging, _ = _seed(tmp_path, authoring, contract={"data_store": {"kind": "postgres"}})

    schema = (staging / "seed/source-schema.sql").read_text(encoding="utf-8")
    assert 'CREATE TABLE IF NOT EXISTS "orders"' in schema
    assert not any("--" in line and "CREATE TABLE" in line for line in schema.splitlines())


def test_a_check_file_the_catalogue_does_not_settle_in_code_is_an_error_not_a_judged_only_scenario(
    tmp_path: Path,
) -> None:
    _suite(tmp_path, judged=2, coded=1)
    # A run grades whatever check file it finds, so this scenario is not judged-only whatever the catalogue says.
    checks = tmp_path / "scenarios/judged-0/checks"
    checks.mkdir(parents=True, exist_ok=True)
    (checks / "explained.py").write_text(CODE_CHECK, encoding="utf-8")

    with pytest.raises(adopted_state.AdoptedStateError, match="judged-0.*explained") as raised:
        adopted_state.excluded_scenarios(tmp_path)

    assert raised.value.code == "adopted_state_invalid"


# -- the marks and counts follow the world -------------------------------------------------------------------------


def test_a_world_that_no_longer_keeps_state_drops_the_marks_an_earlier_build_left(tmp_path: Path) -> None:
    _suite(tmp_path, judged=2, coded=1)
    index = write_index(read_all(tmp_path), tmp_path)
    plain = index.read_bytes()
    _mark_exclusions(tmp_path, adopted_state.excluded_scenarios(tmp_path))
    assert any(entry.get("excluded") for entry in json.loads(index.read_text(encoding="utf-8")))

    _mark_exclusions(tmp_path, None)

    assert not (tmp_path / "generic-harness" / adopted_state.EXCLUDED_FILE).exists()
    assert index.read_bytes() == plain
    # With no record left behind nothing is written.
    index.unlink()
    _mark_exclusions(tmp_path, None)
    assert not index.exists()


def test_a_validation_of_a_world_that_no_longer_keeps_state_drops_its_marks_from_the_scenario_index(
    tmp_path: Path,
) -> None:
    _suite(tmp_path, judged=2, coded=1)
    index = write_index(read_all(tmp_path), tmp_path)
    plain = index.read_bytes()
    # An earlier build of this world kept its data in the agent's own state, and marked the scenario it left out.
    _mark_exclusions(tmp_path, adopted_state.excluded_scenarios(tmp_path))
    assert any(entry.get("excluded") for entry in json.loads(index.read_text(encoding="utf-8")))
    assert not (tmp_path / adopted_state.STATE_FILE).exists()
    scenarios = [SimpleNamespace(scenario_key=key) for key in ("judged-0", "judged-1", "coded-0")]

    gradable, exclusions = _adopted_exclusions(tmp_path / "bundle", tmp_path, scenarios)

    assert (gradable, exclusions) == (scenarios, None)
    assert not (tmp_path / "generic-harness" / adopted_state.EXCLUDED_FILE).exists()
    # The index no longer says any scenario is left out: it is the index as written without the marks.
    assert index.read_bytes() == plain


def test_a_validation_record_without_a_certificate_carries_the_counts_only_for_an_adopted_world(
    tmp_path: Path,
) -> None:
    authoring = _authoring(tmp_path)
    assert _exclusion_counts(authoring, 4) == {}

    excluded = [adopted_state.Exclusion("coded-0", "coded-0", ("refund_recorded",))]
    adopted_state.write_excluded(authoring / "generic-harness", excluded)

    counts = _exclusion_counts(authoring, 4)

    assert {key: counts[key] for key in ("scenarios_total", "scenarios_excluded", "scenarios_validated")} == {
        "scenarios_total": 5,
        "scenarios_excluded": 1,
        "scenarios_validated": 4,
    }
    assert counts["notices"][0]["code"] == "adopted_state_check_unsupported"
    assert UNSUPPORTED in counts["notices"][0]["message"]


# -- a hosted world gives the carried collections back in the shape the authoring world does ---------------------

# A refund scenario's world: orders and customers keyed by id, nothing approved yet and nobody verified yet.
REFUND_ORDERS = {
    f"NW-500{index}": {
        "customer_id": f"C-100{min(index, 6)}",
        "status": "delivered" if index % 2 else "shipped",
        "lines": [{"price_usd": 40.0 * index, "qty": 1, "final_sale": False}],
        "refunds_to_date_usd": 0.0,
    }
    for index in range(1, 9)
}
REFUND_ORDERS["NW-5003"] = {
    "customer_id": "C-1003",
    "status": "delivered",
    "lines": [{"price_usd": 240.0, "qty": 1, "final_sale": False}],
    "refunds_to_date_usd": 0.0,
}
REFUND_CUSTOMERS = {f"C-100{index}": {"name": f"Customer {index}", "tier": "standard"} for index in range(1, 7)}
REFUND_CUSTOMERS["C-1003"] = {"name": "Priya Nair", "tier": "standard"}
REFUND_STATE = {"orders": REFUND_ORDERS, "customers": REFUND_CUSTOMERS, "approvals": {}, "verified": []}
# Every other shape a collection can have: plain values in a list or under keys, one value, records in a list.
EVERY_SHAPE = {
    **REFUND_STATE,
    "tags": ["vip", "late"],
    "limits": {"daily": 500, "weekly": 2000},
    "version": 3,
    "events": [{"kind": "opened", "n": 1}, {"kind": "paid", "n": 2}],
}


def _refund_ready(world: Any) -> bool:
    """A judged-only refund scenario's ready, as it is written against the authoring world."""
    state = world.state()
    order = state["orders"].get("NW-5003")
    return (
        order is not None
        and order["customer_id"] == "C-1003"
        and order["status"] == "delivered"
        and order["lines"][0]["price_usd"] == 240.0
        and "C-1003" in state["customers"]
        and state["customers"]["C-1003"]["name"] == "Priya Nair"
        and state["approvals"] == {}
        and state["verified"] == []
    )


class _Database:
    """The hosted database as `HostedWorld` reads it: each table's rows, and the table list its catalogue gives."""

    def __init__(self, tables: dict[str, list[dict[str, Any]]]) -> None:
        self.tables = tables

    def dsn(self) -> str:
        return "postgresql://world/fixture"

    def query(self, statement: str, params: tuple = ()) -> list[dict[str, Any]]:
        assert "pg_tables" in statement
        return [{"tablename": name} for name in sorted(self.tables)]

    def state(self, only: list[str] | None = None) -> dict[str, list[dict[str, Any]]]:
        names = self.tables if only is None else only
        return {name: [dict(row) for row in self.tables[name]] for name in names}

    def table(self, name: str) -> list[dict[str, Any]]:
        return [dict(row) for row in self.tables[name]]

    def add(self, name: str, record: dict[str, Any]) -> dict[str, Any]:
        self.tables[name].append(dict(record))
        return dict(record)


def _hosted(tables: dict[str, list[dict[str, Any]]], shapes: dict[str, dict[str, str]] | None) -> HostedWorld:
    return HostedWorld(
        _Database(tables),
        0,
        random.Random(0),
        {name: len(rows) for name, rows in tables.items()},
        adopted_shapes=shapes,
    )


# How the hosted database inspects a column of each type the seed's schema declares (`source_schema.postgres`).
_INSPECTED = {
    "text": LogicalType.STRING,
    "bigint": LogicalType.INTEGER,
    "double precision": LogicalType.NUMBER,
    "boolean": LogicalType.BOOLEAN,
    "jsonb": LogicalType.JSON,
}
_TABLE = re.compile(r'^CREATE TABLE IF NOT EXISTS "((?:[^"]|"")+)" \((.*)\);$')
_COLUMN = re.compile(r'^"((?:[^"]|"")+)" ([a-z ]+?)( PRIMARY KEY)?( NOT NULL)?$')


def _inspected(schema: str) -> SourceModel:
    """The source model the hosted database gives once ``schema`` is migrated: each table and column as declared,
    read from the schema text itself, so a column the build declares another way is not what is imported here."""
    tables = []
    for line in schema.splitlines():
        table = _TABLE.match(line)
        if table is None:
            continue
        columns, primary_key = [], []
        for definition in table.group(2).split(", "):
            column = _COLUMN.match(definition)
            assert column is not None, definition
            name = column.group(1).replace('""', '"')
            if column.group(3):
                primary_key.append(name)
            columns.append(
                SourceColumn(
                    name=name,
                    logical_type=_INSPECTED[column.group(2)],
                    native_type=column.group(2),
                    nullable=not (column.group(3) or column.group(4)),
                    has_default=False,
                )
            )
        tables.append(
            SourceTable(name=table.group(1).replace('""', '"'), columns=tuple(columns), primary_key=tuple(primary_key))
        )
    return SourceModel.create(source_digest="sha256:" + "e" * 64, engine="postgres", tables=tuple(tables))


def _sealed_seed(
    tmp_path: Path, authoring: Path, *, reverse: bool = True
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, dict[str, str]] | None]:
    """What the hosted database holds once the build's sealed seed is imported, and the shapes record sealed beside
    it, as a hosted run gets there: the seed's world.sqlite imported against the schema it is migrated by, compiled to
    the rows inserted, and read back as PostgreSQL gives them: a jsonb column parsed, a text column (a carried record)
    as its text. A table without an ``ORDER BY`` comes back
    in no promised order: here in the order the import compiles them (by row identity), reversed unless ``reverse`` is
    False, never the order they were written in."""
    staging, _ = _seed(tmp_path, authoring)
    seed = staging / "seed"
    source = _inspected((seed / "source-schema.sql").read_text(encoding="utf-8"))
    with closing(sqlite3.connect(f"file:{seed / 'world.sqlite'}?mode=ro", uri=True)) as connection:
        world = import_sqlite_world(connection, source, validate=False).world
    compiled = compile_postgres(source, world, reconcile_existing=True)
    columns = {table.name: {column.name: column for column in table.columns} for table in source.tables}
    tables: dict[str, list[dict[str, Any]]] = {table.name: [] for table in source.tables}
    for operation in compiled.operations:
        row: dict[str, Any] = {}
        for name, value in zip(operation.columns, operation.params):
            if value is not None and columns[operation.table][name].logical_type is LogicalType.JSON:
                value = json.loads(value)
            row[name] = value
        tables[operation.table].append(row)
    if reverse:
        for rows in tables.values():
            rows.reverse()
    return tables, adopted_state.read_shapes(seed)


def _authoring_state(authoring: Path) -> dict[str, Any]:
    """What the authoring world's `state()` gives once restored from its folder, as every scenario starts from it."""
    (authoring / "manifest.json").write_text(json.dumps({"agent": "refunds", "tools": []}), encoding="utf-8")
    world = restore(authoring)
    try:
        return world.state()
    finally:
        world.close()


def test_a_hosted_world_reads_carried_collections_back_as_the_authoring_world_does(tmp_path: Path) -> None:
    authoring = _authoring(tmp_path, state=EVERY_SHAPE)
    tables, shapes = _sealed_seed(tmp_path, authoring)
    authored = _authoring_state(authoring)
    world = _hosted(tables, shapes)

    hosted = world.state()

    assert shapes == {
        "approvals": {"kind": "keyed"},
        "customers": {"kind": "keyed"},
        "events": {"kind": "rows"},
        "limits": {"kind": "keyed_values"},
        "orders": {"kind": "keyed"},
        "tags": {"kind": "values"},
        "verified": {"kind": "rows"},
        "version": {"kind": "scalar"},
    }
    assert set(hosted) == set(EVERY_SHAPE) | {"meta"}
    assert hosted == {name: authored[name] for name in hosted}
    for view in (hosted, world.read_only().state()):
        orders = view["orders"]
        assert orders.get("NW-5003") == EVERY_SHAPE["orders"]["NW-5003"]
        assert "NW-5003" in orders and sorted(orders) == sorted(REFUND_ORDERS)
        # The key column is taken out of each record once; the record holds its own fields and nothing else.
        assert adopted_state.KEY_COLUMN not in orders["NW-5003"]
        assert view["customers"]["C-1003"] == {"name": "Priya Nair", "tier": "standard"}
        assert view["approvals"] == {} and view["verified"] == []
        assert view["tags"] == ["vip", "late"]
        assert view["limits"] == {"daily": 500, "weekly": 2000}
        assert view["version"] == 3
        assert view["events"] == [{"kind": "opened", "n": 1}, {"kind": "paid", "n": 2}]
        # A table of the world itself is its rows, as it always was.
        assert view["meta"] == [{"k": "region", "v": "eu"}]
    # One table read alone comes back the same way.
    assert world.state("orders") == {"orders": authored["orders"]}
    assert adopted_state.KEY_COLUMN == INPROCESS_ID


def test_a_judged_only_refund_scenarios_ready_holds_on_the_hosted_world_as_it_does_while_authoring(
    tmp_path: Path,
) -> None:
    authoring = _authoring(tmp_path, state=REFUND_STATE)
    tables, shapes = _sealed_seed(tmp_path, authoring)
    authored = _authoring_state(authoring)
    world = _hosted(tables, shapes)

    class Authoring:
        def state(self) -> dict[str, Any]:
            return authored

    assert _refund_ready(Authoring()) is True
    assert _refund_ready(world.read_only()) is True
    assert _refund_ready(world) is True
    # Read as plain rows, as a hosted world read every table before, the same ready could not hold.
    with pytest.raises(AttributeError):
        _refund_ready(_hosted(tables, None).read_only())


def test_the_shapes_cross_to_the_phase_worker_and_a_world_rebuilt_from_them_reads_the_same(tmp_path: Path) -> None:
    authoring = _authoring(tmp_path, state=REFUND_STATE)
    tables, shapes = _sealed_seed(tmp_path, authoring)
    world = _hosted(tables, shapes)

    payload = json.loads(json.dumps(world.read_only()._execution_state()))

    assert payload["adopted_shapes"] == shapes and payload["read_only"] is True
    # As the phase worker builds its world from the payload.
    rebuilt = HostedWorld(
        _Database(tables),
        payload["world_index"],
        random.Random(0),
        payload["baseline"],
        _validate_baseline=False,
        adopted_shapes=payload.get("adopted_shapes"),
    )
    assert rebuilt.read_only().state() == world.state()


def test_a_world_without_carried_state_reads_exactly_as_before(tmp_path: Path) -> None:
    authoring = _authoring(tmp_path, state=None)
    tables, shapes = _sealed_seed(tmp_path, authoring)
    assert shapes is None
    assert not (tmp_path / "staging/seed" / adopted_state.SHAPES_FILE).exists()
    # Rows that would be refused on a keyed carried table are only rows here, as they always were.
    tables["orders"] = [{"_id": "NW-5003", "total": 240.0}, {"_id": "NW-5003", "total": 1.0}]
    world = _hosted(tables, shapes)
    expected = {
        "meta": [{"k": "region", "v": "eu"}],
        "orders": [{"_id": "NW-5003", "total": 240.0}, {"_id": "NW-5003", "total": 1.0}],
    }

    assert world.state() == expected
    viewed = world.read_only().state()
    assert viewed == expected
    assert all(type(rows) is list and all(type(row) is dict for row in rows) for rows in viewed.values())
    assert world.state("orders") == {"orders": expected["orders"]}
    assert "adopted_shapes" not in world._execution_state()
    assert "adopted_shapes" not in world.read_only()._execution_state()


# A record as the hosted database holds it: the JSON text it was written as.
DELIVERED = '{"status":"delivered"}'


@pytest.mark.parametrize(
    "rows, why",
    [
        (
            [{"_id": "NW-5003", "_ord": 0, "doc": DELIVERED}, {"_id": "NW-5003", "_ord": 1, "doc": DELIVERED}],
            "is keyed by _id, but more than one row has the same one",
        ),
        ([{"_id": None, "_ord": 0, "doc": DELIVERED}], "is keyed by _id, but a row has none"),
        ([{"_ord": 0, "doc": DELIVERED}], "is keyed by _id, but a row has none"),
        ([{"_id": "NW-5003", "doc": DELIVERED}], "is ordered by _ord, but a row has none"),
        ([{"_id": "NW-5003", "_ord": True, "doc": DELIVERED}], "is ordered by _ord, but a row has none"),
        (
            [{"_id": "A", "_ord": 0, "doc": DELIVERED}, {"_id": "B", "_ord": 0, "doc": DELIVERED}],
            "is ordered by _ord, but more than one row has the same one",
        ),
        ([{"_id": "NW-5003", "_ord": 0}], "holds each record in doc, but a row has none"),
        # A record that is not JSON text: never handed on as whatever the database gave.
        (
            [{"_id": "NW-5003", "_ord": 0, "doc": None}],
            "holds each record in doc as JSON text, but a row holds NoneType",
        ),
        (
            [{"_id": "NW-5003", "_ord": 0, "doc": {"status": "delivered"}}],
            "holds each record in doc as JSON text, but a row holds dict",
        ),
        ([{"_id": "NW-5003", "_ord": 0, "doc": "{not json"}], "as JSON text, but a row's cannot be read"),
        ([{"_id": "NW-5003", "_ord": 0, "doc": "NaN"}], "as JSON text, but a row's cannot be read"),
        ([{"_id": "NW-5003", "_ord": 0, "doc": "[" * 100_000}], "as JSON text, but a row's cannot be read"),
    ],
)
def test_a_keyed_collection_with_a_missing_or_repeated_key_is_refused_typed_never_last_wins(
    rows: list[dict[str, Any]], why: str
) -> None:
    world = _hosted({"orders": rows, "meta": [{"k": "region", "v": "eu"}]}, {"orders": {"kind": "keyed"}})

    for read in (world.state, world.read_only().state, lambda: world.state("orders")):
        with pytest.raises(WorldStateInvalid, match=why) as refused:
            read()
        assert str(refused.value).startswith(f"{adopted_state.INVALID}: 'orders' ")
        # A kind of WorldUnavailable: a run reports it as the environment's, never as the scenario's.
        assert isinstance(refused.value, WorldUnavailable)
    assert WorldStateInvalid.code == adopted_state.INVALID
    # The harness's own fingerprint reads the rows the database holds, so it is not stopped by the shape.
    assert world_state_digest(world) == world_state_digest(world)


def test_one_value_held_as_several_rows_is_refused() -> None:
    world = _hosted({"version": [{"_ord": 0, "doc": "3"}, {"_ord": 1, "doc": "4"}]}, {"version": {"kind": "scalar"}})

    with pytest.raises(WorldStateInvalid, match="holds one value"):
        world.state()
    assert _hosted({"version": []}, {"version": {"kind": "scalar"}}).state() == {"version": None}
    # A JSON null is a value like any other.
    assert _hosted({"version": [{"_ord": 0, "doc": "null"}]}, {"version": {"kind": "scalar"}}).state() == {
        "version": None
    }


# A keyed carried table the database holds two rows of under one key.
REPEATED = {"orders": [{"_id": "A", "_ord": 0, "doc": "{}"}, {"_id": "A", "_ord": 1, "doc": "{}"}]}


def test_a_phase_that_cannot_read_the_carried_state_fails_as_the_environments_not_the_scenarios() -> None:
    from dataclasses import replace

    world = _hosted(copy.deepcopy(REPEATED), {"orders": {"kind": "keyed"}})

    def ready(world: Any) -> Any:
        return world.state()

    with ThreadPoolExecutor(max_workers=1) as executor:
        result = asyncio.run(_run_phase(ready, world.read_only(), timeout=10, phase="ready", executor=executor))

    assert result.failure is not None
    assert result.failure.code == "world_unavailable"
    assert result.failure.domain == FailureDomain.ENVIRONMENT.value
    error = _state_invalid_error(result.failure, "refund-1: ready")
    assert error is not None
    assert error.phase == "environment"
    assert [diagnostic.code for diagnostic in error.diagnostics] == [adopted_state.INVALID]
    assert str(error).startswith(f"validating_environment/{adopted_state.INVALID}: refund-1: ready: ")
    # Any other phase failure is left to the scenario as before.
    assert _state_invalid_error(replace(result.failure, code="ready_broken"), "refund-1: ready") is None
    assert _state_invalid_error(replace(result.failure, message="the world went away"), "refund-1: ready") is None


TYPED_REPLY = f"{adopted_state.INVALID}: 'orders' is keyed by _id, but more than one row has the same one"
LONG_REPLY = f"{adopted_state.INVALID}: " + "x" * 1000
GENERIC_REPLY = f"{adopted_state.INVALID}: ready worker raised it"


@pytest.mark.parametrize(
    "said, expected",
    [
        (TYPED_REPLY, TYPED_REPLY),
        # Only so much of a typed message crosses back.
        (LONG_REPLY, LONG_REPLY[:240]),
        # Text of scenario code's own, raised as the same error: only the generic line crosses back.
        ("the customer's card ends 4242", GENERIC_REPLY),
        (None, GENERIC_REPLY),
    ],
)
def test_a_phase_worker_that_cannot_read_the_carried_state_fails_as_the_environments_not_the_scenarios(
    monkeypatch: pytest.MonkeyPatch, said: str | None, expected: str
) -> None:
    from fi.alk.harness import isolated_process

    world = _hosted(copy.deepcopy(REPEATED), {"orders": {"kind": "keyed"}})
    sent: list[dict[str, Any]] = []

    async def worker(module: str, payload: dict[str, Any], **_options: Any) -> dict[str, Any]:
        sent.append(payload)
        reply: dict[str, Any] = {
            "error": WorldStateInvalid.__name__,
            "world_error": WorldStateInvalid.__name__,
            "rng": random.Random(0).getstate(),
        }
        if said is not None:
            reply["world_message"] = said
        # What crosses back is JSON, as the worker writes it.
        return json.loads(json.dumps(reply))

    monkeypatch.setattr(isolated_process, "run_json_worker", worker)

    def ready(world: Any) -> Any:
        raise AssertionError("a phase with its own source runs in the phase worker, never here")

    ready._alk_source = "def ready(world):\n    return world.state()\n"
    ready._alk_entry = "ready"

    with ThreadPoolExecutor(max_workers=1) as executor:
        result = asyncio.run(_run_phase(ready, world.read_only(), timeout=10, phase="ready", executor=executor))

    [payload] = sent
    assert payload["world"]["adopted_shapes"] == {"orders": {"kind": "keyed"}}
    assert payload["world"]["read_only"] is True
    assert result.failure is not None
    assert result.failure.code == "world_unavailable"
    assert result.failure.domain == FailureDomain.ENVIRONMENT.value
    assert result.failure.message == expected
    error = _state_invalid_error(result.failure, "refund-1: ready")
    assert error is not None
    assert [diagnostic.code for diagnostic in error.diagnostics] == [adopted_state.INVALID]


@pytest.mark.parametrize(
    "write",
    [
        lambda world, table: world.put(table, {"status": "refunded"}),
        lambda world, table: world.put(table, {"_id": "NW-9", "status": "refunded"}, key="_id"),
        lambda world, table: world.put(table, {"_id": "NW-9", "status": "refunded"}, key="NW-9"),
        lambda world, table: world.put(collection=table, record={"status": "refunded"}),
        lambda world, table: world.change(table, "NW-5003", {"status": "refunded"}),
        lambda world, table: world.change(table, "NW-5003", {"status": "refunded"}, by="_id"),
        lambda world, table: world.drop(table, "NW-5003"),
        lambda world, table: world.drop(table),
    ],
)
def test_every_write_to_a_carried_collection_is_refused_typed_and_reaches_nothing(write: Any) -> None:
    tables = {
        "orders": [{"_id": "NW-5003", "_ord": 0, "doc": '{"status":"delivered"}'}],
        "limits": [{"_id": "daily", "_ord": 0, "doc": "500"}],
        "events": [{"_ord": 0, "doc": '{"kind":"opened","n":1}'}],
        "tags": [{"_ord": 0, "doc": '"vip"'}],
        "version": [{"_ord": 0, "doc": "3"}],
    }
    shapes = {
        "orders": {"kind": "keyed"},
        "limits": {"kind": "keyed_values"},
        "events": {"kind": "rows"},
        "tags": {"kind": "values"},
        "version": {"kind": "scalar"},
    }
    world = _hosted(copy.deepcopy(tables), shapes)
    before = world.state()

    for table in shapes:
        with pytest.raises(WorldStateWriteUnsupported) as refused:
            write(world, table)
        assert str(refused.value).startswith(f"{adopted_state.WRITE_UNSUPPORTED}: ")
        assert repr(table) in str(refused.value) and adopted_state.WRITE_TEXT in str(refused.value)
        # The environment's, as an unreadable carried collection is: never the scenario's mistake.
        assert isinstance(refused.value, WorldStateInvalid) and isinstance(refused.value, WorldUnavailable)
        assert refused.value.code == adopted_state.WRITE_UNSUPPORTED
    # Nothing reached the database.
    assert world.state() == before


def test_a_world_that_carries_no_frozen_state_takes_writes_as_it_always_did() -> None:
    plain = _hosted({"orders": [{"_id": "NW-5003", "status": "delivered"}]}, None)
    plain.put("orders", {"status": "refunded"})
    assert plain.state("orders") == {"orders": [{"_id": "NW-5003", "status": "delivered"}, {"status": "refunded"}]}
    # A table of the world beside carried collections takes them too.
    world = _hosted(
        {"orders": [{"_id": "A", "_ord": 0, "doc": "{}"}], "meta": [{"k": "region", "v": "eu"}]},
        {"orders": {"kind": "keyed"}},
    )
    world.put("meta", {"k": "tier", "v": "gold"})
    assert world.state("meta") == {"meta": [{"k": "region", "v": "eu"}, {"k": "tier", "v": "gold"}]}


def test_the_read_only_view_gives_the_same_shapes_and_none_of_them_can_be_changed(tmp_path: Path) -> None:
    authoring = _authoring(tmp_path, state=REFUND_STATE)
    tables, shapes = _sealed_seed(tmp_path, authoring)
    world = _hosted(tables, shapes)

    viewed = world.read_only().state()
    orders = viewed["orders"]

    assert viewed == world.state()
    assert isinstance(orders, dict) and isinstance(orders["NW-5003"]["lines"], list)
    changes = [
        lambda: orders.__setitem__("NW-9999", {}),
        lambda: orders.__delitem__("NW-5003"),
        lambda: orders.pop("NW-5003"),
        lambda: orders.popitem(),
        lambda: orders.update({"NW-9999": {}}),
        lambda: orders.setdefault("NW-9999", {}),
        lambda: orders.clear(),
        lambda: orders["NW-5003"].__setitem__("status", "refunded"),
        lambda: orders["NW-5003"]["lines"].append({}),
        lambda: orders["NW-5003"]["lines"].__setitem__(0, {}),
        lambda: orders["NW-5003"]["lines"][0].__setitem__("qty", 2),
        lambda: viewed["approvals"].__setitem__("NW-5003", True),
        lambda: viewed["verified"].append("C-1003"),
        lambda: viewed["verified"].extend(["C-1003"]),
        # Filling a view again, which would replace or empty what it holds.
        lambda: orders.__init__({"NW-9999": {}}),
        lambda: orders["NW-5003"]["lines"].__init__(),
        lambda: viewed["verified"].__init__(["C-1003"]),
    ]
    for change in changes:
        with pytest.raises(WorldReadOnly):
            change()
    # The view itself is as it was read, not only the database behind it.
    assert viewed == world.state()
    assert world.state()["orders"]["NW-5003"]["status"] == "delivered"
    # A copy is the caller's own: an ordinary dict that can be changed. It reads and serialises as the view does.
    mine = copy.deepcopy(orders)
    mine["NW-5003"]["status"] = "refunded"
    mine["NW-5003"]["lines"].append({})
    assert type(mine) is dict and type(mine["NW-5003"]["lines"]) is list
    assert type(copy.copy(orders)) is dict and copy.copy(orders) == orders
    assert pickle.loads(pickle.dumps(orders)) == orders
    assert json.loads(json.dumps(orders)) == orders
    assert orders["NW-5003"]["status"] == "delivered"
    # The writable handle's own view is an ordinary dict, as before.
    world.state()["orders"]["NW-9999"] = {}


@pytest.mark.parametrize(
    "state, why",
    [
        ({"settings": {"currency": "USD", "limits": {"daily": 5}}}, "mixes records with plain values"),
        ({"queue": [{"id": 1}, 5]}, "mixes records with plain values"),
        ({"orders": {"NW-5003": {"_id": "NW-9999", "total": 1.0}}}, "its own _id field"),
    ],
)
def test_a_collection_that_could_not_be_read_back_as_written_is_refused_at_build(
    tmp_path: Path, state: dict[str, Any], why: str
) -> None:
    authoring = _authoring(tmp_path, state=state)
    seed = tmp_path / "seed"
    seed.mkdir()

    with pytest.raises(AdoptedStateRejected, match=why) as rejected:
        _carry_adopted_state(authoring, seed)

    assert rejected.value.code == "adopted_state_invalid"
    assert "state.json" in str(rejected.value)
    assert not any(seed.iterdir())


def test_both_seeds_write_how_each_carried_collection_reads_back_beside_them(tmp_path: Path) -> None:
    # `meta` is a table of the world: the collection of that name is not carried, so it is not recorded either.
    authoring = _authoring(tmp_path, state={**STATE, "meta": {"region": {"v": "us"}}})
    expected = {"approvals": {"kind": "keyed"}, "orders": {"kind": "keyed"}, "verified": {"kind": "rows"}}

    staging, _ = _seed(tmp_path, authoring)
    generic = staging / "seed" / adopted_state.SHAPES_FILE
    assert adopted_state.read_shapes(staging / "seed") == expected

    other = tmp_path / "non-generic"
    other.mkdir()
    _adopted_seed_sql(authoring, seed=other)
    assert (other / adopted_state.SHAPES_FILE).read_bytes() == generic.read_bytes()
    assert json.loads(generic.read_text(encoding="utf-8"))["version"] == adopted_state.SHAPES_VERSION

    # Without frozen state nothing is recorded, in either seed.
    plain = _authoring(tmp_path, state=None, name="plain")
    _adopted_seed_sql(plain, seed=other / "plain")
    assert not (other / "plain").exists()


def test_a_sealed_seed_whose_shapes_record_differs_is_not_the_world_it_was_built_from(tmp_path: Path) -> None:
    authoring = _authoring(tmp_path, state={"flags": {"a": {"value": 1}}})
    staging = _sealed(tmp_path, authoring)
    sealed = staging / "seed/world.sqlite"
    record = staging / "seed" / adopted_state.SHAPES_FILE
    assert _seed_carries_state(authoring, sealed)
    assert _carried_world(authoring, staging) == set()

    # A mapping of plain values is shaped another way: the sealed record says how the bundle reads it back.
    (authoring / "state.json").write_text(json.dumps({"flags": {"a": 1}}), encoding="utf-8")
    assert not _seed_carries_state(authoring, sealed)
    before = sealed.read_bytes(), record.read_bytes()
    with pytest.raises(AdoptedStateRejected, match="shaped since this bundle was built"):
        _carried_world(authoring, staging)
    assert (sealed.read_bytes(), record.read_bytes()) == before

    # A sealed record that cannot be read, or none at all, is not what a build of this world seals either.
    (authoring / "state.json").write_text(json.dumps({"flags": {"a": {"value": 1}}}), encoding="utf-8")
    record.write_text("{not json", encoding="utf-8")
    assert not _seed_carries_state(authoring, sealed)
    # A reseal says why: a record of the earlier jsonb encoding, or one that cannot be read, not a changed shape.
    for body in ('{"version": 2, "collections": {"flags": {"kind": "keyed"}}}', "{not json"):
        record.write_text(body, encoding="utf-8")
        with pytest.raises(AdoptedStateRejected, match="sealed with an older adopted-state encoding") as older:
            _carried_world(authoring, staging)
        assert older.value.code == adopted_state.INVALID
        assert "build the environment again" in str(older.value)
    record.unlink()
    assert not _seed_carries_state(authoring, sealed)
    with pytest.raises(AdoptedStateRejected, match="build the environment again"):
        _carried_world(authoring, staging)


def test_a_reseal_of_a_world_that_no_longer_keeps_state_drops_the_shapes_record(tmp_path: Path) -> None:
    authoring = _authoring(tmp_path)
    staging = _sealed(tmp_path, authoring)
    record = staging / "seed" / adopted_state.SHAPES_FILE
    assert record.is_file()

    (authoring / "state.json").unlink()

    assert _carried_world(authoring, staging) == {"seed/world.sqlite"}
    assert not record.exists()
    assert (staging / "seed/world.sqlite").read_bytes() == (authoring / "world.sqlite").read_bytes()


@pytest.mark.parametrize(
    "body",
    [
        "{not json",
        "[]",
        '{"version": 3}',
        # A record of the encoding before rows held one record each: its tables cannot be read back this way.
        '{"version": 1, "collections": {}}',
        # Nor one of the encoding that held each record as jsonb, which read a float such as 1e+16 back as an integer.
        '{"version": 2, "collections": {}}',
        '{"version": 4, "collections": {}}',
        '{"version": 3, "collections": {"t": "keyed"}}',
        '{"version": 3, "collections": {"t": {"kind": "tree"}}}',
    ],
)
def test_a_shapes_record_that_cannot_be_read_is_an_error_and_no_record_is_none(tmp_path: Path, body: str) -> None:
    assert adopted_state.read_shapes(tmp_path) is None

    (tmp_path / adopted_state.SHAPES_FILE).write_text(body, encoding="utf-8")

    with pytest.raises(adopted_state.AdoptedStateError, match=adopted_state.SHAPES_FILE):
        adopted_state.read_shapes(tmp_path)
    assert _exclusion_counts(_authoring(tmp_path, state=None, name="plain"), 4) == {}


# -- a rebuild in the same authoring folder, over the source model an earlier build's seeds recorded ---------------


def _build(tmp_path: Path, authoring: Path, name: str) -> Path:
    """One build of ``authoring``'s seed, in a folder of its own; the staged ``seed`` folder."""
    root = tmp_path / name
    root.mkdir()
    staging, _ = _seed(root, authoring)
    return staging / "seed"


def _live(seed: Path) -> SourceModel:
    """The source model the hosted database gives once ``seed``'s schema is migrated."""
    return _inspected((seed / "source-schema.sql").read_text(encoding="utf-8"))


def _recorded_by_seed(authoring: Path, model: SourceModel) -> None:
    """What every seed writes back to the authoring folder (`process_runtime.apply_postgres_sqlite_world`): the source
    model with every table the database held, the carried ones too. A rebuild of the same source keeps it."""
    GenericHarnessArtifactStore(authoring / "generic-harness").write_source_model(model)


def _seeded(seed: Path, authoring: Path) -> SourceModel:
    """The source model a hosted seed of ``seed`` imports the world under: the sealed model composed with the live
    schema, as `apply_postgres_sqlite_world` composes them before a row is imported, the authoring folder as its
    artifact root."""
    return _compose_seed_source_model(_live(seed), seed / "world.sqlite", authoring / "generic-harness")


def _with_columns(model: SourceModel, columns: dict[tuple[str, str], SourceColumn]) -> SourceModel:
    """``model`` with the columns ``columns`` names (by table and column) declared as given there instead."""
    # Every other fact of each table (keys, constraints) kept as it is.
    tables = tuple(
        table.model_copy(
            update={"columns": tuple(columns.get((table.name, column.name), column) for column in table.columns)}
        )
        for table in model.tables
    )
    return SourceModel.create(source_digest=model.source_digest, engine=model.engine, tables=tables)


def _jsonb(name: str) -> SourceColumn:
    """A column as `source_schema.postgres` inspects one declared jsonb."""
    return SourceColumn(name=name, logical_type=LogicalType.JSON, native_type="jsonb", nullable=True, has_default=False)


def _columns(model: SourceModel, table: str) -> dict[str, SourceColumn]:
    (found,) = [held for held in model.tables if held.name == table]
    return {column.name: column for column in found.columns}


CARRIED = ("approvals", "orders", "verified")


def test_a_world_sealed_with_jsonb_records_rebuilt_seeds_them_as_text_with_no_source_model_conflict(
    tmp_path: Path,
) -> None:
    authoring = _authoring(tmp_path)
    first = _build(tmp_path, authoring, "sealed-v2")
    # What the seeds of a build under the earlier encoding (shapes version 2) recorded: each carried record jsonb.
    stale = _with_columns(_live(first), {(name, "doc"): _jsonb("doc") for name in CARRIED})
    assert {_columns(stale, name)["doc"].native_type for name in CARRIED} == {"jsonb"}
    _recorded_by_seed(authoring, stale)

    seed = _build(tmp_path, authoring, "rebuilt")
    # A conflict raises GenericWorldSeedError (source_model_conflict): returning at all is the no-conflict assertion.
    composed = _seeded(seed, authoring)

    # The carried tables are the ones this build declares, each record as text; no conflict with what was recorded.
    for name in CARRIED:
        doc = _columns(composed, name)["doc"]
        assert (doc.native_type, doc.logical_type) == ("text", LogicalType.STRING), name
    schema = (seed / "source-schema.sql").read_text(encoding="utf-8")
    assert KEYED_DDL.format(name="orders") in schema and KEYED_DDL.format(name="approvals") in schema
    assert LISTED_DDL.format(name="verified") in schema
    # The sealed model leaves the carried tables to the live schema, and keeps every other table it recorded.
    sealed = SourceModel.model_validate_json((seed / "source-model.json").read_text(encoding="utf-8"))
    assert sealed.tables == tuple(table for table in stale.tables if table.name not in CARRIED)
    assert [table.name for table in sealed.tables] == ["meta"]
    assert _columns(composed, "meta") == _columns(stale, "meta")
    # A build does not rewrite the authoring folder's record: the seed writes it back, now with each record as text.
    assert GenericHarnessArtifactStore(authoring / "generic-harness").read_source_model() == stale
    # The rows import and compile under the composed model, as the seed goes on to do.
    with closing(sqlite3.connect(f"file:{seed / 'world.sqlite'}?mode=ro", uri=True)) as connection:
        world = import_sqlite_world(connection, composed, validate=False).world
    compiled = compile_postgres(composed, world, reconcile_existing=True)
    assert {operation.table for operation in compiled.operations} >= {"orders", "meta"}


@pytest.mark.parametrize(
    "name, before, after, columns, key",
    [
        ("approvals", {}, [], ["_ord", "doc"], ("_ord",)),
        ("verified", [], {}, ["_id", "_ord", "doc"], ("_id",)),
    ],
)
def test_a_rebuild_after_a_collection_changed_shape_seeds_the_shape_it_has_now(
    tmp_path: Path, name: str, before: Any, after: Any, columns: list[str], key: tuple[str, ...]
) -> None:
    authoring = _authoring(tmp_path, state={**STATE, name: before})
    first = _build(tmp_path, authoring, "before")
    _recorded_by_seed(authoring, _live(first))
    assert list(_columns(_live(first), name)) != columns

    (authoring / "state.json").write_text(json.dumps({**STATE, name: after}), encoding="utf-8")
    seed = _build(tmp_path, authoring, "after")
    # A conflict raises GenericWorldSeedError (source_model_conflict): returning at all is the no-conflict assertion.
    composed = _seeded(seed, authoring)

    (table,) = [held for held in composed.tables if held.name == name]
    assert [column.name for column in table.columns] == columns and table.primary_key == key
    ddl = (KEYED_DDL if key == ("_id",) else LISTED_DDL).format(name=name)
    assert ddl in (seed / "source-schema.sql").read_text(encoding="utf-8")
    assert adopted_state.read_shapes(seed)[name] == {"kind": "keyed" if key == ("_id",) else "rows"}


def test_a_rebuild_still_refuses_a_recorded_table_of_the_world_that_conflicts_with_the_live_schema(
    tmp_path: Path,
) -> None:
    authoring = _authoring(tmp_path)
    first = _build(tmp_path, authoring, "first")
    # Only the carried tables are left to this build: a table of the world itself recorded otherwise still conflicts.
    recorded = _with_columns(
        _live(first),
        {("meta", "v"): _jsonb("v"), **{(name, "doc"): _jsonb("doc") for name in CARRIED}},
    )
    assert _columns(recorded, "meta")["v"].native_type == "jsonb"
    _recorded_by_seed(authoring, recorded)
    seed = _build(tmp_path, authoring, "second")

    with pytest.raises(GenericWorldSeedError) as refused:
        _seeded(seed, authoring)

    (diagnostic,) = refused.value.diagnostics
    assert diagnostic.code == "source_model_conflict"
    assert diagnostic.location is not None and diagnostic.location.table == "meta"

    # A world without frozen state seals the recorded model byte for byte, as it always did.
    plain = _authoring(tmp_path, state=None, name="plain")
    _recorded_by_seed(plain, recorded)
    plain_seed = _build(tmp_path, plain, "plain-build")
    assert (plain_seed / "source-model.json").read_bytes() == (
        plain / "generic-harness" / "source-model.json"
    ).read_bytes()


def _raw_record(authoring: Path, body: str) -> bytes:
    """Write ``body`` as the authoring folder's recorded source model, as given (never through the store, which writes
    indented JSON ending in a newline), and return its bytes."""
    record = authoring / "generic-harness" / "source-model.json"
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(body, encoding="utf-8")
    return record.read_bytes()


def test_a_build_with_carried_state_seals_a_recorded_model_naming_no_carried_table_byte_for_byte(
    tmp_path: Path,
) -> None:
    authoring = _authoring(tmp_path)
    first = _build(tmp_path, authoring, "first")
    world_only = tuple(table for table in _live(first).tables if table.name not in CARRIED)
    assert [table.name for table in world_only] == ["meta"]
    recorded = SourceModel.create(source_digest="sha256:" + "e" * 64, engine="postgres", tables=world_only)
    # Compact, with no closing newline: the same facts written again by the store would be other bytes.
    held = _raw_record(authoring, recorded.model_dump_json())
    assert not held.endswith(b"\n")

    seed = _build(tmp_path, authoring, "rebuilt")

    # The state is carried in this build, so the record is read and filtered; none of it is a carried table.
    assert set(adopted_state.read_shapes(seed)) == set(CARRIED)
    schema = (seed / "source-schema.sql").read_text(encoding="utf-8")
    assert KEYED_DDL.format(name="orders") in schema and LISTED_DDL.format(name="verified") in schema
    assert (seed / "source-model.json").read_bytes() == held
    assert (authoring / "generic-harness" / "source-model.json").read_bytes() == held


@pytest.mark.parametrize(
    "body",
    [
        '{"schema_version": "futureagi.source-model.v2", "tables": [',
        '{"tables": []}',
    ],
    ids=["truncated-json", "json-that-is-not-a-source-model"],
)
def test_a_build_with_carried_state_seals_a_recorded_model_it_cannot_read_byte_for_byte(
    tmp_path: Path, body: str
) -> None:
    authoring = _authoring(tmp_path)
    held = _raw_record(authoring, body)

    # Returning at all is the no-exception assertion: an unreadable record is left to the seed to report.
    seed = _build(tmp_path, authoring, "build")

    assert set(adopted_state.read_shapes(seed)) == set(CARRIED)
    assert KEYED_DDL.format(name="orders") in (seed / "source-schema.sql").read_text(encoding="utf-8")
    assert (seed / "source-model.json").read_bytes() == held
    assert (authoring / "generic-harness" / "source-model.json").read_bytes() == held


# -- a live carried table that is not the one the build declares is still refused at seed --------------------------
#
# The sealed source model no longer names the carried tables, and the build creates each with CREATE TABLE IF NOT
# EXISTS: a migration that made a table of that name first, in another shape, is left in place. Each case is the live
# schema with one carried table so made: ``orders`` holds a record, ``approvals`` none; ``tags``, ``limits`` and
# ``version`` (built from ``EVERY_SHAPE``) hold plain values.

_ORDERS = KEYED_DDL.format(name="orders")
_APPROVALS = KEYED_DDL.format(name="approvals")
DRIFTED = {
    "orders-without-doc": (
        _ORDERS,
        'CREATE TABLE IF NOT EXISTS "orders" ("_id" text PRIMARY KEY, "_ord" bigint NOT NULL);',
    ),
    "orders-without-ord": (_ORDERS, 'CREATE TABLE IF NOT EXISTS "orders" ("_id" text PRIMARY KEY, "doc" text);'),
    "orders-id-bigint": (
        _ORDERS,
        'CREATE TABLE IF NOT EXISTS "orders" ("_id" bigint PRIMARY KEY, "_ord" bigint NOT NULL, "doc" text);',
    ),
    "orders-extra-required-column": (
        _ORDERS,
        'CREATE TABLE IF NOT EXISTS "orders" ("_id" text PRIMARY KEY, "_ord" bigint NOT NULL, "doc" text, '
        '"tenant" text NOT NULL);',
    ),
    "orders-listed-shape": (_ORDERS, LISTED_DDL.format(name="orders")),
    "orders-doc-jsonb": (
        _ORDERS,
        'CREATE TABLE IF NOT EXISTS "orders" ("_id" text PRIMARY KEY, "_ord" bigint NOT NULL, "doc" jsonb);',
    ),
    "orders-no-primary-key": (
        _ORDERS,
        'CREATE TABLE IF NOT EXISTS "orders" ("_id" text NOT NULL, "_ord" bigint NOT NULL, "doc" text);',
    ),
    "empty-approvals-doc-jsonb": (
        _APPROVALS,
        'CREATE TABLE IF NOT EXISTS "approvals" ("_id" text PRIMARY KEY, "_ord" bigint NOT NULL, "doc" jsonb);',
    ),
    "empty-approvals-extra-required-column": (
        _APPROVALS,
        'CREATE TABLE IF NOT EXISTS "approvals" ("_id" text PRIMARY KEY, "_ord" bigint NOT NULL, "doc" text, '
        '"tenant" text NOT NULL);',
    ),
    "approvals-missing": (_APPROVALS, None),
    # A collection of plain values, in a list, under keys, or one value alone, with its doc held as jsonb.
    "tags-values-doc-jsonb": (
        LISTED_DDL.format(name="tags"),
        'CREATE TABLE IF NOT EXISTS "tags" ("_ord" bigint PRIMARY KEY, "doc" jsonb);',
    ),
    "limits-keyed-values-doc-jsonb": (
        KEYED_DDL.format(name="limits"),
        'CREATE TABLE IF NOT EXISTS "limits" ("_id" text PRIMARY KEY, "_ord" bigint NOT NULL, "doc" jsonb);',
    ),
    "version-scalar-doc-jsonb": (
        LISTED_DDL.format(name="version"),
        'CREATE TABLE IF NOT EXISTS "version" ("_ord" bigint PRIMARY KEY, "doc" jsonb);',
    ),
}
# The state each case is built from, when not ``STATE``; with the shape its drifted table is sealed as.
DRIFTED_STATE = {
    "tags-values-doc-jsonb": (EVERY_SHAPE, adopted_state.VALUES),
    "limits-keyed-values-doc-jsonb": (EVERY_SHAPE, adopted_state.KEYED_VALUES),
    "version-scalar-doc-jsonb": (EVERY_SHAPE, adopted_state.SCALAR),
}


def _drifted_rebuild(tmp_path: Path, case: str) -> tuple[Path, Path, SourceModel, SourceModel]:
    """A rebuild over what an earlier build's seed recorded, and the live schema of its seed with the carried table
    ``case`` names made otherwise than the build declares it: the authoring folder, the seed, the recorded model and
    the live one."""
    authoring = _authoring(tmp_path, state=DRIFTED_STATE.get(case, (STATE, None))[0])
    first = _build(tmp_path, authoring, "first")
    recorded = _live(first)
    _recorded_by_seed(authoring, recorded)
    seed = _build(tmp_path, authoring, "rebuilt")
    declared, live_ddl = DRIFTED[case]
    lines = (seed / "source-schema.sql").read_text(encoding="utf-8").splitlines()
    assert declared in lines
    if live_ddl is None:
        lines = [line for line in lines if line != declared]
    else:
        lines = [live_ddl if line == declared else line for line in lines]
    return authoring, seed, recorded, _inspected("\n".join(lines))


def _seed_into(
    monkeypatch: pytest.MonkeyPatch, seed: Path, authoring: Path, live: SourceModel, applied: list[Any]
) -> None:
    """The hosted seed of ``seed``'s world.sqlite (`process_runtime.apply_postgres_sqlite_world`), run for real over a
    database whose migrated schema inspects as ``live``: the sealed model composed, the rows imported and compiled.
    What PostgreSQL would be sent is appended to ``applied`` instead."""
    from fi.alk.harness import process_runtime
    from fi.alk.harness.compile import postgres as postgres_compiler
    from fi.alk.harness.source_schema import postgres as postgres_schema

    class Connection:
        def __enter__(self) -> "Connection":
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

    fake = ModuleType("psycopg")
    fake.connect = lambda **_kwargs: Connection()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "psycopg", fake)
    monkeypatch.setattr(postgres_schema, "inspect_postgres", lambda *_a, **_k: live)
    monkeypatch.setattr(postgres_compiler, "apply_postgres", lambda _connection, program: applied.append(program))
    process_runtime.apply_postgres_sqlite_world(
        seed / "world.sqlite",
        port=5432,
        dbname="world",
        credentials=process_runtime.EngineCredentials(username="harness", password="pw"),
        source_digest="e" * 64,
        artifact_root=authoring / "generic-harness",
    )


@pytest.mark.parametrize(
    "case, table, column",
    [
        ("orders-without-doc", "orders", "doc"),
        ("orders-without-ord", "orders", "_ord"),
        ("orders-id-bigint", "orders", "_id"),
        ("orders-extra-required-column", "orders", "tenant"),
        ("orders-listed-shape", "orders", "_id"),
        ("orders-doc-jsonb", "orders", "doc"),
        ("orders-no-primary-key", "orders", None),
        ("empty-approvals-doc-jsonb", "approvals", "doc"),
        ("empty-approvals-extra-required-column", "approvals", "tenant"),
        ("approvals-missing", "approvals", None),
        ("tags-values-doc-jsonb", "tags", "doc"),
        ("limits-keyed-values-doc-jsonb", "limits", "doc"),
        ("version-scalar-doc-jsonb", "version", "doc"),
    ],
)
def test_a_live_carried_table_the_build_does_not_declare_is_refused_at_seed_before_a_row_is_imported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, table: str, column: str | None
) -> None:
    authoring, seed, recorded, live = _drifted_rebuild(tmp_path, case)
    applied: list[Any] = []
    if case in DRIFTED_STATE:
        # Sealed as a collection of plain values: the check holds every shape, not records alone.
        assert adopted_state.read_shapes(seed)[table] == {"kind": DRIFTED_STATE[case][1]}

    # The step: `process_runtime._refuse_carried_table_drift`, run by `_compose_seed_source_model` on the inspected
    # schema, compares each table the sealed shapes record names with `adopted_state.declared_table`.
    with pytest.raises(GenericWorldSeedError) as refused:
        _seed_into(monkeypatch, seed, authoring, live, applied)

    (diagnostic,) = refused.value.diagnostics
    assert (diagnostic.code, diagnostic.component) == (adopted_state.INVALID, "adopted_state")
    assert diagnostic.domain == FailureDomain.ENVIRONMENT
    assert diagnostic.location is not None
    assert (diagnostic.location.table, diagnostic.location.column) == (table, column)
    # Refused before a row was imported: nothing sent, and the authoring folder's record not written back.
    assert applied == []
    assert GenericHarnessArtifactStore(authoring / "generic-harness").read_source_model() == recorded


@pytest.mark.parametrize(
    "case, refused_by",
    [
        # The import (`world_import.sqlite.import_sqlite_world`): a column of the seed's table the live one lacks.
        ("orders-without-doc", ("unknown_column", "world_import", "orders", "doc")),
        ("orders-without-ord", ("unknown_column", "world_import", "orders", "_ord")),
        ("orders-listed-shape", ("unknown_column", "world_import", "orders", "_id")),
        ("approvals-missing", ("unknown_table", "world_import", "approvals", None)),
        # The import: a text key cannot be a bigint (integer_value_invalid).
        ("orders-id-bigint", ("value_shape_mismatch", "world_import", "orders", "_id")),
        # The compile (`compile_postgres` -> `validate_world_ir`): a required column no carried row has a value for.
        ("orders-extra-required-column", ("required_value_missing", "world_ir", "orders", "tenant")),
        # No later step: the rows reach PostgreSQL. A jsonb doc would hand a string record that reads as JSON back
        # as that JSON; without the primary key a repeated key or position is found only when the world is read;
        # an empty table has no row to refuse.
        ("orders-doc-jsonb", None),
        ("orders-no-primary-key", None),
        ("empty-approvals-doc-jsonb", None),
        ("empty-approvals-extra-required-column", None),
    ],
)
def test_without_the_carried_table_check_only_the_import_and_compile_refuse_and_some_tables_reach_postgres(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, refused_by: tuple[str, str, str, str | None] | None
) -> None:
    from fi.alk.harness import process_runtime

    authoring, seed, _recorded, live = _drifted_rebuild(tmp_path, case)
    applied: list[Any] = []
    monkeypatch.setattr(process_runtime, "_refuse_carried_table_drift", lambda *_args: None)

    if refused_by is None:
        _seed_into(monkeypatch, seed, authoring, live, applied)
        assert len(applied) == 1
        return
    with pytest.raises(GenericWorldSeedError) as refused:
        _seed_into(monkeypatch, seed, authoring, live, applied)
    (diagnostic,) = refused.value.diagnostics
    location = diagnostic.location
    assert (diagnostic.code, diagnostic.component, location.table, location.column) == refused_by
    assert applied == []


def test_the_live_tables_a_build_declares_pass_the_carried_table_check_for_every_shape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    authoring = _authoring(tmp_path, state=EVERY_SHAPE)
    seed = _build(tmp_path, authoring, "build")
    live = _live(seed)
    shapes = adopted_state.read_shapes(seed)
    assert shapes and {shape["kind"] for shape in shapes.values()} == set(adopted_state.KINDS)

    # What the build's DDL inspects as is what the check holds each carried table to.
    for name, shape in shapes.items():
        (table,) = [held for held in live.tables if held.name == name]
        declared, key = adopted_state.declared_table(shape)
        assert {column.name: column.native_type for column in table.columns} == declared, name
        assert table.primary_key == key, name
    applied: list[Any] = []
    _seed_into(monkeypatch, seed, authoring, live, applied)
    assert len(applied) == 1


def test_a_shapes_record_the_seed_cannot_read_is_refused_typed_before_a_row_is_imported(tmp_path: Path) -> None:
    from fi.alk.harness.process_runtime import _refuse_carried_table_drift

    authoring = _authoring(tmp_path)
    seed = _build(tmp_path, authoring, "build")
    live = _live(seed)
    _refuse_carried_table_drift(live, seed)
    (seed / adopted_state.SHAPES_FILE).write_text("{not json", encoding="utf-8")

    with pytest.raises(GenericWorldSeedError) as refused:
        _refuse_carried_table_drift(live, seed)

    (diagnostic,) = refused.value.diagnostics
    assert (diagnostic.code, diagnostic.location) == (adopted_state.INVALID, None)
    # No shapes record, no carried table: nothing to hold the live schema to.
    (seed / adopted_state.SHAPES_FILE).unlink()
    _refuse_carried_table_drift(live, seed)


# -- a carried collection reads back exactly as written, through the hosted import -------------------------------

# Lists long enough that no import order matches the order written by chance; values of every JSON type, nested
# values, nulls, and records with fields the others lack.
ORDERED = {
    "queue": [f"job-{index:02d}" for index in range(20, 0, -1)],
    "mixed": [3, "3", 3.5, True, None, [1, "a"], [{"deep": [None, {"x": False}]}]],
    # Fields out of alphabetical order, so a record read back with its fields sorted would show.
    "events": [{"n": 2, "kind": "opened"}, {"kind": "paid"}, {"note": None, "n": 1}, {}],
    "nested": [{"deep": {"deeper": [None, {"x": False}, "[]"]}}],
    "limits": {"weekly": 2000, "daily": "500", "none": None, "flags": [True, False]},
    "orders": {f"NW-{index}": {"total": index} for index in (9, 3, 7, 1, 5)},
    "version": "3",
}


@pytest.mark.parametrize("reverse", [False, True])
def test_a_carried_collection_reads_back_in_the_order_written_whatever_order_the_database_gives(
    tmp_path: Path, reverse: bool
) -> None:
    authoring = _authoring(tmp_path, state=ORDERED)
    tables, shapes = _sealed_seed(tmp_path, authoring, reverse=reverse)

    hosted = _hosted(tables, shapes).state()
    authored = _authoring_state(authoring)

    # The database gave the rows in another order than the one written.
    assert [json.loads(row["doc"]) for row in tables["queue"]] != ORDERED["queue"]
    for name, written in ORDERED.items():
        assert hosted[name] == written == authored[name], name
        # Equal and in the same order: a mapping's keys too.
        if isinstance(written, dict):
            assert list(hosted[name]) == list(written), name
    # A record's fields in the order written, as the authoring world gives them, never sorted.
    assert [list(record) for record in hosted["events"]] == [["n", "kind"], ["kind"], ["note", "n"], []]
    assert [list(record) for record in authored["events"]] == [["n", "kind"], ["kind"], ["note", "n"], []]
    # Types as written: a number stays a number and a string that reads as one stays a string.
    assert [type(value) for value in hosted["mixed"]] == [int, str, float, bool, type(None), list, list]
    assert hosted["limits"]["daily"] == "500" and hosted["version"] == "3"
    # A record has the fields it was written with, and no others.
    assert hosted["events"][1] == {"kind": "paid"} and hosted["events"][3] == {}
    assert shapes == {
        "events": {"kind": "rows"},
        "limits": {"kind": "keyed_values"},
        "mixed": {"kind": "values"},
        "nested": {"kind": "rows"},
        "orders": {"kind": "keyed"},
        "queue": {"kind": "values"},
        "version": {"kind": "scalar"},
    }


def test_the_non_generic_seed_carries_every_value_as_its_json_text(tmp_path: Path) -> None:
    authoring = _authoring(tmp_path, state={"mixed": [3, "vip", 2.5, True, None, [1]], "version": 3})

    sql, _adopted = _adopted_seed_sql(authoring)

    assert LISTED_DDL.format(name="mixed") in sql and LISTED_DDL.format(name="version") in sql
    # Every value is the JSON text it was written as, quoted: a JSON null too, which is text and never SQL NULL.
    for position, literal in enumerate(["'3'", """'"vip"'""", "'2.5'", "'true'", "'null'", "'[1]'"]):
        assert f'INSERT INTO "mixed" ("_ord", "doc") VALUES ({position}, {literal});' in sql
    assert """INSERT INTO "version" ("_ord", "doc") VALUES (0, '3');""" in sql


def test_a_float_as_large_as_an_integer_reads_back_a_float_and_an_integer_an_integer(tmp_path: Path) -> None:
    # 1e16 == 10**16 in Python, so only the types tell a float read back as an integer apart from one read back right.
    state = {
        "amounts": [1e16, 1e23, 0.1, 2**53 + 1, 10**18],
        "limits": {"cap": 1e16, "big": 2**53 + 1},
        "rate": 1e23,
    }
    authoring = _authoring(tmp_path, state=state)

    tables, shapes = _sealed_seed(tmp_path, authoring)

    # Held as the text it was written as: a jsonb column keeps a number as a numeric, and reads 1e+16 back as 10**16.
    schema = (tmp_path / "staging/seed/source-schema.sql").read_text(encoding="utf-8")
    assert LISTED_DDL.format(name="amounts") in schema and KEYED_DDL.format(name="limits") in schema
    assert LISTED_DDL.format(name="rate") in schema
    assert [row["doc"] for row in sorted(tables["amounts"], key=lambda row: row["_ord"])] == [
        "1e+16",
        "1e+23",
        "0.1",
        "9007199254740993",
        "1000000000000000000",
    ]
    # The non-generic seed writes the same text.
    sql, _adopted = _adopted_seed_sql(authoring)
    assert """INSERT INTO "amounts" ("_ord", "doc") VALUES (0, '1e+16');""" in sql
    assert """INSERT INTO "rate" ("_ord", "doc") VALUES (0, '1e+23');""" in sql
    hosted = _hosted(tables, shapes).state()
    authored = _authoring_state(authoring)
    for name, written in state.items():
        assert hosted[name] == written == authored[name], name
    assert [type(value) for value in hosted["amounts"]] == [float, float, float, int, int]
    assert hosted["amounts"][1] != 10**23 and hosted["amounts"][3] == 2**53 + 1
    assert {key: type(value) for key, value in hosted["limits"].items()} == {"cap": float, "big": int}
    assert type(hosted["rate"]) is float and hosted["rate"] == 1e23


def test_a_seed_value_in_a_jsonb_column_is_unchanged_for_objects_and_arrays() -> None:
    from fi.alk.harness.bundle_author_v2 import _seed_literal, _sql_literal

    # What every other world's JSON columns were seeded with stays byte for byte the same.
    assert _seed_literal('{"b": 1, "a": [2]}', "jsonb") == """'{"a": [2], "b": 1}'"""
    assert _seed_literal("[1, 2]", "jsonb") == "'[1, 2]'"
    assert _seed_literal("null", "jsonb") == "NULL"
    assert _seed_literal("plain", "text") == "'plain'"
    assert _seed_literal(5, "bigint") == "5"
    # A number, string or boolean in a jsonb column (one a contract declares JSON, a dict or a list) is quoted JSON
    # text: bare, it is not a jsonb literal. Whether the cell holds its JSON text or the value itself.
    assert _seed_literal("5", "jsonb") == "'5'"
    assert _seed_literal(5, "jsonb") == "'5'"
    assert _seed_literal('"vip"', "jsonb") == """'"vip"'"""
    assert _seed_literal("true", "jsonb") == "'true'"
    assert _seed_literal(True, "jsonb") == "'true'"
    assert _seed_literal("2.5", "jsonb") == "'2.5'"
    assert _seed_literal(2.5, "jsonb") == "'2.5'"
    assert _seed_literal('"it\'s"', "jsonb") == """'"it''s"'"""
    # A blob in a JSON column is written as it always was, never a traceback at build.
    assert _seed_literal(b"\x01'", "jsonb") == _sql_literal(b"\x01'")


# -- a write to a carried collection, and a scenario whose setup makes one ----------------------------------------


def test_carried_collections_are_the_states_but_those_a_table_of_the_world_holds(tmp_path: Path) -> None:
    authoring = _authoring(tmp_path, state={"orders": {}, "meta": {"region": {"v": "us"}}, "tags": []})
    assert adopted_state.carried_collections(authoring) == {"orders", "tags"}
    assert adopted_state.carried_collections(_authoring(tmp_path, state=None, name="plain")) == frozenset()
    listed = _authoring(tmp_path, state=[{"a": 1}], name="listed")
    assert adopted_state.carried_collections(listed) == {"state"}
    broken = _authoring(tmp_path, state=None, name="broken")
    (broken / "state.json").write_text("{not json", encoding="utf-8")
    assert adopted_state.carried_collections(broken) == frozenset()


def test_a_setup_that_writes_a_carried_collection_by_name_is_told_and_a_computed_one_is_left_to_the_world() -> None:
    carried = {"orders", "approvals"}
    source = (
        "def setup(world):\n"
        "    world.put('orders', {'_id': 'NW-9'})\n"
        "    world.change('meta', 'region', {'v': 'us'})\n"
        "    world.drop(collection='approvals')\n"
        "    name = 'orders'\n"
        "    world.change(name, 'NW-9', {})\n"
        "    world.state()\n"
    )

    assert adopted_state.setup_writes(source, carried) == ("approvals", "orders")
    assert adopted_state.setup_writes("def setup(world):\n    name = 'orders'\n    world.drop(name)\n", carried) == ()
    assert adopted_state.setup_writes("def setup(world):\n    world.state()\n", carried) == ()
    assert adopted_state.setup_writes("def setup(world:\n", carried) == ()
    assert adopted_state.setup_writes(source, ()) == ()


def test_a_scenario_whose_setup_writes_a_carried_collection_is_left_out_with_its_own_code(tmp_path: Path) -> None:
    catalogue = Catalogue(
        sub_goals=[
            SubGoal(name="explained", judged="The agent explained its answer."),
            SubGoal(name="refund_recorded", check=CODE_CHECK),
        ]
    )
    save_catalogue(catalogue, tmp_path)
    put = "def setup(world):\n    world.put('orders', {'_id': 'NW-9', 'total': 1})\n"
    suite = [
        Scenario(name="reads", sub_goals=["explained"], setup_code="def setup(world):\n    world.state()\n"),
        Scenario(name="writes", sub_goals=["explained"], setup_code=put),
        Scenario(name="writes-the-world", sub_goals=["explained"], setup_code=put.replace("orders", "meta")),
        Scenario(name="checked-and-writes", sub_goals=["refund_recorded"], setup_code=put),
    ]
    for scenario in suite:
        write_folder(scenario, catalogue, tmp_path)

    excluded = {item.name: item for item in adopted_state.excluded_scenarios(tmp_path, {"orders"})}

    assert sorted(excluded) == ["checked-and-writes", "writes"]
    writes = excluded["writes"]
    assert (writes.checks, writes.writes, writes.code) == ((), ("orders",), adopted_state.WRITE_UNSUPPORTED)
    assert writes.message == f"{writes.scenario_key} is excluded: its setup writes orders; {adopted_state.WRITE_TEXT}"
    assert writes.notice() == {
        "code": adopted_state.WRITE_UNSUPPORTED,
        "scenario": writes.scenario_key,
        "checks": [],
        "writes": ["orders"],
        "message": writes.message,
    }
    assert writes.limitation == f"{adopted_state.WRITE_UNSUPPORTED}: {writes.message}"
    both = excluded["checked-and-writes"]
    assert both.code == adopted_state.CHECK_UNSUPPORTED and both.writes == ("orders",)
    assert UNSUPPORTED in both.message and adopted_state.WRITE_TEXT in both.message
    # Without carried collections, only the code check counts, as before.
    assert [item.name for item in adopted_state.excluded_scenarios(tmp_path)] == ["checked-and-writes"]

    # Sealed, read back and marked in the index with what it writes.
    adopted_state.write_excluded(tmp_path / "generic-harness", list(excluded.values()))
    assert {item.name: item for item in adopted_state.read_excluded(tmp_path / "generic-harness")} == excluded
    index = write_index(read_all(tmp_path), tmp_path)
    entries = {entry["name"]: entry for entry in json.loads(index.read_text(encoding="utf-8"))}
    assert entries["writes"]["excluded_reason"] == adopted_state.WRITE_UNSUPPORTED
    assert entries["writes"]["excluded_writes"] == ["orders"]
    assert "excluded_writes" not in entries.get("reads", {})


def test_a_refusal_and_the_not_hosted_line_say_what_a_left_out_setup_writes() -> None:
    checked = adopted_state.Exclusion("a", "a", ("refund_recorded",))
    written = adopted_state.Exclusion("b", "b", (), ("orders",))

    assert adopted_state.refusal({"a": checked}) == (
        f"{adopted_state.CHECK_UNSUPPORTED}: {checked.message}. Select scenarios judged on the call itself."
    )
    both = adopted_state.refusal({"a": checked, "b": written})
    assert both.startswith(f"{adopted_state.CHECK_UNSUPPORTED}, {adopted_state.WRITE_UNSUPPORTED}: ")
    assert both.endswith("whose setup writes no carried collection.")
    line = adopted_state.not_hosted_message([checked, written])
    assert line.startswith(f"validating_environment/{adopted_state.NOT_HOSTED}: all 2 scenarios are excluded (a, b); ")
    assert line.endswith(f"{UNSUPPORTED}; {adopted_state.WRITE_TEXT}. Checks: a: refund_recorded. Writes: b: orders")
    assert adopted_state.not_hosted_message([checked]).endswith(f"{UNSUPPORTED}. Checks: a: refund_recorded")


def test_the_scenario_index_marks_an_excluded_scenario_by_its_key_never_by_a_name_another_now_has(
    tmp_path: Path,
) -> None:
    _suite(tmp_path, judged=2, coded=0)
    # Recorded for a scenario since renamed: the name it had is now another scenario's.
    adopted_state.write_excluded(
        tmp_path / "generic-harness", [adopted_state.Exclusion("gone-key", "judged-1", ("refund_recorded",))]
    )

    index = write_index(read_all(tmp_path), tmp_path)

    assert all("excluded" not in entry for entry in json.loads(index.read_text(encoding="utf-8")))
    assert set(adopted_state.exclusion_markers(tmp_path)) == {"gone-key"}


def test_a_write_refused_in_setup_fails_as_the_environments_with_its_own_code() -> None:
    world = _hosted({"orders": [{"_id": "A", "_ord": 0, "doc": "{}"}]}, {"orders": {"kind": "keyed"}})

    def setup(world: Any) -> None:
        world.put("orders", {"_id": "B"})

    with ThreadPoolExecutor(max_workers=1) as executor:
        result = asyncio.run(_run_phase(setup, world, timeout=10, phase="setup", executor=executor))

    assert result.failure is not None
    # Its own code, never `world_unavailable`: that would be retried on another world and demote both.
    assert result.failure.code == adopted_state.WRITE_UNSUPPORTED
    assert result.failure.domain == FailureDomain.ENVIRONMENT.value
    error = _state_invalid_error(result.failure, "refund-1: setup")
    assert error is not None
    assert error.phase == "environment"
    assert [diagnostic.code for diagnostic in error.diagnostics] == [adopted_state.WRITE_UNSUPPORTED]
    assert str(error).startswith(f"validating_environment/{adopted_state.WRITE_UNSUPPORTED}: refund-1: setup: ")


def test_a_write_refused_in_a_phase_worker_crosses_back_with_its_own_code(monkeypatch: pytest.MonkeyPatch) -> None:
    from fi.alk.harness import isolated_process

    world = _hosted({"orders": [{"_id": "A", "_ord": 0, "doc": "{}"}]}, {"orders": {"kind": "keyed"}})
    said = f"{adopted_state.WRITE_UNSUPPORTED}: put('orders') names a collection carried from the agent's own state"

    async def worker(module: str, payload: dict[str, Any], **_options: Any) -> dict[str, Any]:
        return {
            "error": WorldStateInvalid.__name__,
            "world_error": WorldStateInvalid.__name__,
            "world_message": said,
            "rng": random.Random(0).getstate(),
        }

    monkeypatch.setattr(isolated_process, "run_json_worker", worker)

    def setup(world: Any) -> Any:
        raise AssertionError("a phase with its own source runs in the phase worker, never here")

    setup._alk_source = "def setup(world):\n    world.put('orders', {'_id': 'B'})\n"
    setup._alk_entry = "setup"

    with ThreadPoolExecutor(max_workers=1) as executor:
        result = asyncio.run(_run_phase(setup, world, timeout=10, phase="setup", executor=executor))

    assert result.failure is not None and result.failure.message == said
    assert result.failure.code == adopted_state.WRITE_UNSUPPORTED
    error = _state_invalid_error(result.failure, "refund-1: setup")
    assert error is not None
    assert [diagnostic.code for diagnostic in error.diagnostics] == [adopted_state.WRITE_UNSUPPORTED]


@pytest.mark.parametrize("where", ["setup", "call"])
def test_a_refused_carried_write_is_one_typed_errored_receipt_never_retried_and_its_world_kept(where: str) -> None:
    # A write the build could not see, through a collection named by a variable: refused alike on every world, so
    # a run neither retries it on another world nor demotes the world it ran on.
    from test_hosted_scheduler import (
        FakeCallRunner,
        FakeOutbound,
        FakeScenario,
        FakeSubGoal,
        FakeWorldFactory,
        _pool,
        _spy_world_outcomes,
    )

    from fi.alk.harness import hosted_scheduler as hs

    message = (
        f"{adopted_state.WRITE_UNSUPPORTED}: put('orders') names a collection carried from the agent's own state; "
        f"{adopted_state.WRITE_TEXT}"
    )

    def setup(world: Any) -> None:
        raise WorldStateWriteUnsupported(message)

    async def scenario() -> None:
        outbound = FakeOutbound()
        # Two worlds, so a retry would have somewhere to go.
        pool, _ = _pool(2, outbound=outbound)
        await pool.start()
        handed_back = _spy_world_outcomes(pool)
        runner = FakeCallRunner({"s1": WorldStateWriteUnsupported(message)} if where == "call" else {})
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=FakeWorldFactory(),
            call_runner=runner,
            outbound=outbound,
            job_seed=1,
        )
        options = {"setup_fn": setup} if where == "setup" else {}
        result = await scheduler.run(
            [FakeScenario("s1", "id-1", sub_goals=[FakeSubGoal("g", lambda w, c: None)], **options)]
        )

        [receipt] = result.receipts
        assert (receipt.status, receipt.scenario_attempt) == ("errored", 1)
        assert receipt.failure.code == adopted_state.WRITE_UNSUPPORTED
        assert receipt.failure.domain == FailureDomain.ENVIRONMENT.value
        assert receipt.failure.message == message
        assert all(goal.held is None for goal in receipt.sub_goals)
        # Released, never demoted: the refused write reached nothing, and a lease resets the world anyway.
        assert handed_back == [("release", 0)]
        kinds = [event for event, _ in outbound.events]
        assert "scenario_retried" not in kinds and "world_unhealthy" not in kinds
        assert runner.calls == ([("s1", 0)] if where == "call" else [])
        await pool.close()

    asyncio.run(scenario())
    assert hs._is_retryable(adopted_state.WRITE_UNSUPPORTED) is False
    assert hs._is_retryable("world_unavailable") is True


def test_a_bundle_whose_carried_shapes_record_cannot_be_read_is_one_typed_errored_receipt_never_retried() -> None:
    # The world factory refuses a sealed record it cannot read (`ProcessWorldFactory._adopted_shapes`): the same
    # bundle on every world, so a run neither retries the scenario on another world nor demotes the one it leased.
    from test_hosted_scheduler import (
        FakeCallRunner,
        FakeOutbound,
        FakeScenario,
        FakeSubGoal,
        FakeWorldFactory,
        _pool,
        _spy_world_outcomes,
    )

    from fi.alk.harness import hosted_scheduler as hs

    message = f"{adopted_state.INVALID}: {adopted_state.SHAPES_FILE} cannot be read: ValueError"
    created: list[int] = []

    class UnreadableShapes(FakeWorldFactory):
        async def create(self, runtime: Any, *, rng: random.Random) -> Any:
            created.append(runtime.world_index)
            raise WorldStateInvalid(message)

    async def scenario() -> None:
        outbound = FakeOutbound()
        # Two worlds, so a retry would have somewhere to go.
        pool, _ = _pool(2, outbound=outbound)
        await pool.start()
        handed_back = _spy_world_outcomes(pool)
        runner = FakeCallRunner({})
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=UnreadableShapes(),
            call_runner=runner,
            outbound=outbound,
            job_seed=1,
        )
        result = await scheduler.run([FakeScenario("s1", "id-1", sub_goals=[FakeSubGoal("g", lambda w, c: None)])])

        [receipt] = result.receipts
        assert (receipt.status, receipt.scenario_attempt) == ("errored", 1)
        assert receipt.failure.code == adopted_state.INVALID
        assert receipt.failure.domain == FailureDomain.ENVIRONMENT.value
        assert receipt.failure.message == message
        assert all(goal.held is None for goal in receipt.sub_goals)
        # Released, never demoted, and made once: no other world is tried for a record every world reads the same.
        assert handed_back == [("release", 0)]
        assert created == [0]
        kinds = [event for event, _ in outbound.events]
        assert "scenario_retried" not in kinds and "world_unhealthy" not in kinds
        assert runner.calls == []
        await pool.close()

    asyncio.run(scenario())
    assert hs._is_retryable(adopted_state.INVALID) is False
    assert hs.STATE_INVALID == adopted_state.INVALID


def _phase_worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tables, shapes, source: str, *, read_only: bool):
    """What the real phase worker writes back for ``source``, run on a world rebuilt from the payload the scheduler
    sends it, over ``tables`` as the hosted database holds them."""
    from fi.alk.harness import phase_worker
    from fi.alk.harness.isolated_process import CHANNEL_FD_ENV
    from fi.alk.harness.world.stores import postgres

    world = _hosted(copy.deepcopy(tables), shapes)
    handle = world.read_only() if read_only else world
    entry = source.split("(", 1)[0].removeprefix("def ")
    payload = {
        "source": source,
        "entry": entry,
        "world": json.loads(json.dumps(handle._execution_state())),
        "private_http": world._http_client._private_http_state(),
    }
    out = tmp_path / f"{entry}-result.json"
    monkeypatch.setattr(postgres, "AttachedPostgresStore", lambda dsn, **_options: _Database(copy.deepcopy(tables)))
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    monkeypatch.setattr(sys, "argv", ["phase_worker", str(out)])
    monkeypatch.delenv(CHANNEL_FD_ENV, raising=False)
    asyncio.run(phase_worker.main())
    return json.loads(out.read_text(encoding="utf-8"))


def test_the_phase_worker_reads_the_carried_shapes_it_is_sent_and_reports_a_carried_write_typed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tables = {"orders": [{"_id": "NW-5003", "_ord": 1, "doc": '{"total":1}'}, {"_id": "NW-1", "_ord": 0, "doc": "{}"}]}
    shapes = {"orders": {"kind": "keyed"}}

    read = _phase_worker(
        tmp_path, monkeypatch, tables, shapes, "def ready(world):\n    return ','.join(world.state()['orders'])\n",
        read_only=True,
    )
    assert "error" not in read and read["value"] == "NW-1,NW-5003"

    wrote = _phase_worker(
        tmp_path, monkeypatch, tables, shapes, "def setup(world):\n    world.put('orders', {'_id': 'NW-9'})\n",
        read_only=False,
    )
    assert wrote["world_error"] == WorldStateInvalid.__name__
    assert wrote["world_message"].startswith(f"{adopted_state.WRITE_UNSUPPORTED}: put('orders')")


def test_the_hosted_world_factory_hands_every_world_the_shapes_sealed_in_the_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fi.alk.harness import hosted_entrypoint
    from fi.alk.harness.world import observation

    bundle = tmp_path / "bundle"
    (bundle / "seed").mkdir(parents=True)
    made: list[dict[str, Any]] = []
    monkeypatch.setattr(hosted_entrypoint, "_find_postgres_endpoint", lambda runtime: SimpleNamespace(capability="db"))
    monkeypatch.setattr(
        hosted_entrypoint,
        "load_build_output",
        lambda work: {"stores": [{"capability": "db", "row_counts": {"orders": 1}}]},
    )
    monkeypatch.setattr(hosted_entrypoint, "attached_world_store", lambda endpoint: "store")
    monkeypatch.setattr(observation, "http_endpoints", lambda runtime: {})
    monkeypatch.setattr(hosted_entrypoint, "HostedWorld", lambda *args, **options: made.append(options) or options)
    factory = hosted_entrypoint.ProcessWorldFactory.__new__(hosted_entrypoint.ProcessWorldFactory)
    factory._work_directory, factory._bundle_dir, factory._observations, factory._from_release = (
        tmp_path, bundle, {}, False,
    )

    def create() -> Any:
        return asyncio.run(factory.create(SimpleNamespace(world_index=0, metadata={}), rng=random.Random(0)))

    # A bundle that carries nothing: every world reads its tables as rows, as before.
    create()
    assert made[-1]["adopted_shapes"] is None
    adopted_state.write_shapes(bundle / "seed", {"orders": {"kind": "keyed"}})
    create()
    assert made[-1]["adopted_shapes"] == {"orders": {"kind": "keyed"}}
    # A record that cannot be read leaves no world, as the environment's.
    (bundle / "seed" / adopted_state.SHAPES_FILE).write_text("{not json", encoding="utf-8")
    with pytest.raises(WorldStateInvalid, match=f"^{adopted_state.INVALID}: "):
        create()
    assert len(made) == 2


# -- what the build, the validation and a local run do with all of it ----------------------------------------------


@pytest.mark.parametrize("generic", [False, True])
@pytest.mark.parametrize("code", sorted({*adopted_state.EXCLUSION_CODES, adopted_state.NOT_HOSTED, adopted_state.INVALID}))
def test_no_repair_runs_for_a_failure_of_a_world_that_keeps_its_data_in_the_agents_own_state(
    tmp_path: Path, code: str, generic: bool
) -> None:
    repairs = []

    async def validate(*_args: Any) -> int:
        raise RuntimeValidationError(
            "environment",
            f"validating_environment/{code}: nothing a repair can change",
            diagnostics=(
                HarnessDiagnostic.create(
                    stage=HarnessStage.VALIDATING_ENVIRONMENT,
                    component="adopted_state",
                    code=code,
                    message="nothing a repair can change",
                ),
            ),
        )

    async def repair(*args: Any) -> int:
        repairs.append(args)
        return 0

    job = SimpleNamespace(metadata={"generic_harness_v1": True}, scenario_count=1) if generic else None
    with pytest.raises(RuntimeValidationError, match=code):
        asyncio.run(validate_and_repair(job, tmp_path, tmp_path, validate=validate, repair=repair))
    assert repairs == []


def test_a_state_the_hosted_seed_cannot_carry_fails_validation_as_the_environments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fi.alk.harness import bundle_author_v2, pre_run, process_runtime

    authoring = tmp_path / "authoring"
    authoring.mkdir()
    secrets = tmp_path / "secrets.json"
    secrets.write_text("{}")

    class Provider:
        """Nothing starts: the build is refused before any runtime would."""

        def __init__(self, **kwargs: Any) -> None:
            pass

        async def provision(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("no runtime starts for a state the seed cannot carry")

        async def close(self, **kwargs: Any) -> None:
            pass

    async def refresh(root: Path, write: Any = None) -> list[str]:
        return []

    def compile_bundle(**kwargs: Any) -> Any:
        raise AdoptedStateRejected("state.json holds a NUL character")

    monkeypatch.setattr(process_runtime, "ProcessRuntimeProvider", Provider)
    monkeypatch.setattr(pre_run, "refresh_stale", refresh)
    monkeypatch.setattr(bundle_author_v2, "author_bundle_v2", compile_bundle)
    job = SimpleNamespace(agent=SimpleNamespace(secret_refs={}))

    with pytest.raises(RuntimeValidationError) as refused:
        asyncio.run(validate_once(job, tmp_path, authoring, secrets_path=secrets, local_runtime=True))

    assert refused.value.phase == "environment"
    assert [diagnostic.code for diagnostic in refused.value.diagnostics] == [adopted_state.INVALID]
    assert str(refused.value).startswith(f"validating_environment/{adopted_state.INVALID}: state.json holds a NUL")


def test_the_data_free_review_counts_no_carried_collection_as_a_business_table(tmp_path: Path) -> None:
    from fi.alk.harness import source_data_invariants

    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text("STATE = {}\n", encoding="utf-8")
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    (authoring / "state.json").write_text(json.dumps(REFUND_STATE), encoding="utf-8")
    (authoring / "contract.json").write_text(json.dumps({"data_store": {"kind": "in_process"}}), encoding="utf-8")

    class World:
        def __init__(self, extra: dict[str, Any]) -> None:
            self.extra = extra

        def state(self) -> dict[str, Any]:
            return {**copy.deepcopy(REFUND_STATE), **self.extra}

    checks = asyncio.run(source_data_invariants.author_invariants(source, authoring, World({}), reuse_only=True))

    assert checks == []
    evidence = json.loads((authoring / source_data_invariants.ARTIFACT).read_text(encoding="utf-8"))
    assert evidence["status"] == "not_applicable"
    # A table that is not one of them still needs its review.
    (authoring / source_data_invariants.ARTIFACT).unlink()
    with pytest.raises(RuntimeValidationError, match="business tables"):
        asyncio.run(
            source_data_invariants.author_invariants(source, authoring, World({"invoices": []}), reuse_only=True)
        )


def _carried_source() -> SourceModel:
    def column(name: str, logical_type: LogicalType, native: str, *, nullable: bool = False) -> SourceColumn:
        return SourceColumn(name=name, logical_type=logical_type, native_type=native, nullable=nullable, has_default=False)

    return SourceModel.create(
        source_digest="sha256:" + "e" * 64,
        engine="postgres",
        tables=(
            SourceTable(
                name="meta",
                columns=(column("k", LogicalType.STRING, "text"), column("v", LogicalType.STRING, "text", nullable=True)),
                primary_key=("k",),
            ),
            SourceTable(
                name="orders",
                columns=(
                    column("_id", LogicalType.STRING, "text"),
                    column("_ord", LogicalType.INTEGER, "bigint"),
                    column("doc", LogicalType.STRING, "text", nullable=True),
                ),
                primary_key=("_id",),
            ),
        ),
    )


def test_a_repaired_world_keeps_the_carried_collections_out_of_world_sqlite(tmp_path: Path) -> None:
    authoring = _authoring(tmp_path, state={"orders": {"NW-5003": {"total": 1}}})
    source = _carried_source()
    with closing(sqlite3.connect(authoring / "world.sqlite")) as connection:
        [meta] = import_sqlite_world(connection, source, validate=False).world.tables
    [region] = meta.rows

    def world(v: str, total: int) -> WorldIR:
        changed = WorldRow(identity=region.identity, values={**region.values, "v": WorldValue.present(LogicalType.STRING, v)})
        order = WorldRow(
            identity="row-orders",
            values={
                "_id": WorldValue.present(LogicalType.STRING, "NW-5003"),
                "_ord": WorldValue.present(LogicalType.INTEGER, 0),
                "doc": WorldValue.present(LogicalType.STRING, json.dumps({"total": total})),
            },
        )
        return WorldIR.create(
            source_model_fingerprint=source.fingerprint,
            tables=(WorldTable(source_name="meta", rows=(changed,)), WorldTable(source_name="orders", rows=(order,))),
        )

    before = world("eu", 1)
    stored = _stored_in_world(authoring, world("us", 1), source, before=before)

    # The repair to the world's own table is written; the carried collection is not, and still reads from state.json.
    assert _tables(authoring / "world.sqlite") == {"meta"}
    with closing(sqlite3.connect(authoring / "world.sqlite")) as connection:
        assert connection.execute("SELECT v FROM meta").fetchall() == [("us",)]
    assert adopted_state.carried_collections(authoring) == {"orders"}
    # The IR still holds it, as the seed does.
    assert stored == world("us", 1)

    # A repair that changes the carried state is not the repair's to make: refused, nothing written.
    held = (authoring / "world.sqlite").read_bytes()
    with pytest.raises(RepairPatchRejected):
        _stored_in_world(authoring, world("eu", 2), source, before=world("us", 1))
    assert (authoring / "world.sqlite").read_bytes() == held


def test_a_local_run_of_a_bundle_with_scenarios_left_out_is_refused_before_a_run_folder_or_runtime(
    tmp_path: Path,
) -> None:
    import inspect

    from fi.alk.harness import local_certified_runtime as local

    bundle = tmp_path / "bundle"
    bundle.mkdir()
    # Nothing left out, nothing refused.
    local._refuse_excluded(bundle)

    checked = adopted_state.Exclusion("a", "a", ("refund_recorded",))
    written = adopted_state.Exclusion("b", "b", (), ("orders",))
    for items, code in (
        ([checked], adopted_state.CHECK_UNSUPPORTED),
        ([written], adopted_state.WRITE_UNSUPPORTED),
        ([checked, written], adopted_state.CHECK_UNSUPPORTED),
    ):
        adopted_state.write_excluded(bundle, items)
        with pytest.raises(local.LocalCertifiedRunError) as refused:
            local._refuse_excluded(bundle)
        assert (refused.value.domain, refused.value.code, refused.value.completed_scenarios) == ("environment", code, 0)
        assert str(refused.value) == adopted_state.refusal({item.scenario_key: item for item in items})
    (bundle / adopted_state.EXCLUDED_FILE).write_text("{not json", encoding="utf-8")
    with pytest.raises(local.LocalCertifiedRunError) as unreadable:
        local._refuse_excluded(bundle)
    assert unreadable.value.code == adopted_state.INVALID
    # Asked before the run folder is made and before the pool starts.
    body = inspect.getsource(local.run_local_certified)
    assert body.index("_refuse_excluded(bundle_dir)") < body.index("runs.mkdir(") < body.index("pool.start()")
