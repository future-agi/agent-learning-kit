"""A world whose data the agent keeps in its own frozen state (``state.json``): the hosted seed carries it, and
scenarios with a code check are left out of the validated set, noticed and refused if a run asks for them."""

from __future__ import annotations

import asyncio
import copy
import json
import pickle
import random
import shutil
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness import adopted_state
from fi.alk.harness.authoring_runtime_validation import _exclusion_counts, _state_invalid_error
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
from fi.alk.harness.folder import read_all, write_folder, write_index
from fi.alk.harness.hosted_scheduler import _run_phase
from fi.alk.harness.job import FailureDomain
from fi.alk.harness.prove import checks_for, judged_only
from fi.alk.harness.scenario import Scenario
from fi.alk.harness.world.errors import WorldReadOnly, WorldStateInvalid, WorldUnavailable, WorldUsageError
from fi.alk.harness.world.handle import HostedWorld
from fi.alk.harness.world.snapshot import restore, world_state_digest
from fi.alk.harness.world.stores.inprocess import ID as INPROCESS_ID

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
    from types import SimpleNamespace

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
    # The key is `_id`; the nested items are jsonb; numbers stay numbers.
    assert 'CREATE TABLE IF NOT EXISTS "orders" ("_id" text, "customer_id" text, "items" jsonb, ' in schema
    assert '"placed" text, "total" double precision)' in schema
    # Groups with nothing in them are still tables, so a check's `state()` does not miss them.
    assert 'CREATE TABLE IF NOT EXISTS "approvals" ("_id" text);' in schema
    assert 'CREATE TABLE IF NOT EXISTS "verified" ("value" text);' in schema
    # The world's own table is declared once.
    assert schema.count('CREATE TABLE IF NOT EXISTS "meta"') == 1
    with closing(sqlite3.connect(staging / "seed/world.sqlite")) as connection:
        orders = connection.execute("SELECT _id, customer_id, placed, total, items FROM orders").fetchall()
        assert [(a, b, c, d, json.loads(e)) for a, b, c, d, e in orders] == [
            ("NW-5003", "C-1003", "2026-11-22", 240.0, [{"sku": "x"}])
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
        assert connection.execute("SELECT _id, total FROM orders").fetchall() == [("A", 1)]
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
        assert connection.execute("SELECT a FROM state ORDER BY rowid").fetchall() == [(1,), (2,)]


def test_a_mixed_column_is_text_and_a_uniform_one_keeps_its_type(tmp_path: Path) -> None:
    authoring = _authoring(
        tmp_path,
        state={"t": [{"v": 1, "f": 1.5, "b": True, "n": 7}, {"v": "x", "f": 2, "b": False, "n": 8}]},
    )
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    built = _adopted_world(authoring, scratch)
    assert built is not None

    with closing(sqlite3.connect(built[0])) as connection:
        types = {row[1]: row[2] for row in connection.execute("PRAGMA table_info(t)")}
        assert types == {"b": "BOOLEAN", "f": "REAL", "n": "INTEGER", "v": "TEXT"}
        assert connection.execute("SELECT v FROM t ORDER BY rowid").fetchall() == [("1",), ("x",)]


def test_untrusted_names_and_values_are_quoted_in_the_generated_sql(tmp_path: Path) -> None:
    name = 'it\'s "q"; DROP TABLE x'
    authoring = _authoring(tmp_path, state={name: {"k'1": {"note": "O'Brien"}}})

    sql, adopted = _adopted_seed_sql(authoring)

    assert adopted == ["world.sqlite", "state.json"]
    assert 'CREATE TABLE IF NOT EXISTS "it\'s ""q""; DROP TABLE x"' in sql
    assert "'O''Brien'" in sql
    assert "'k''1'" in sql


def test_the_non_generic_seed_carries_the_state_after_the_worlds_own_rows(tmp_path: Path) -> None:
    authoring = _authoring(tmp_path)

    sql, adopted = _adopted_seed_sql(authoring)

    assert adopted == ["world.sqlite", "state.json"]
    assert sql.index('CREATE TABLE IF NOT EXISTS "meta"') < sql.index('CREATE TABLE IF NOT EXISTS "orders"')
    assert """INSERT INTO "orders" ("_id", "customer_id", "items", "placed", "total") VALUES ('NW-5003', 'C-1003', """ in sql
    assert "'2026-11-22', 240.0)" in sql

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
        '{"a": [{"x": 1, "X": 2}]}',
        '{"a": ' + "[" * 100 + "]" * 100 + "}",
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

    # The same collections and fields with other values: the rows are carried.
    changed = {**STATE, "orders": {"NW-5003": {**STATE["orders"]["NW-5003"], "total": 300.0}}}
    (authoring / "state.json").write_text(json.dumps(changed), encoding="utf-8")
    assert _carried_world(authoring, staging) == {"seed/world.sqlite"}
    with closing(sqlite3.connect(sealed)) as connection:
        assert connection.execute("SELECT total FROM orders").fetchall() == [(300.0,)]

    # A collection, or a field type, the migrated schema never declared would fail every hosted seed.
    before = sealed.read_bytes()
    for state in (
        {**changed, "refunds": {"R-1": {"amount": 5}}},
        {**changed, "orders": {"NW-5003": {**changed["orders"]["NW-5003"], "total": "300"}}},
    ):
        (authoring / "state.json").write_text(json.dumps(state), encoding="utf-8")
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
    authoring = _authoring(tmp_path, state={"t": [{"s": "[]"}, {"s": "{}"}], "d": [{"s": deep}]})

    staging, _ = _seed(tmp_path, authoring)

    schema = (staging / "seed/source-schema.sql").read_text(encoding="utf-8")
    assert 'CREATE TABLE IF NOT EXISTS "t" ("s" text);' in schema
    assert 'CREATE TABLE IF NOT EXISTS "d" ("s" text);' in schema
    sql, _adopted = _adopted_seed_sql(authoring)
    assert """INSERT INTO "t" ("s") VALUES ('[]');""" in sql
    # Compared by what it holds without reading the strings as JSON.
    assert _seed_carries_state(authoring, staging / "seed/world.sqlite")


def test_a_collection_wider_than_the_bound_across_its_records_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(adopted_state, "MAX_COLUMNS", 3)
    authoring = _authoring(tmp_path, state={"a": [{"p": 1, "q": 2}, {"r": 3, "s": 4}]})
    seed = tmp_path / "seed"
    seed.mkdir()

    with pytest.raises(AdoptedStateRejected, match="more than 3 fields across its records") as rejected:
        _carry_adopted_state(authoring, seed)

    assert rejected.value.code == "adopted_state_invalid"
    assert not (seed / "world.sqlite").exists()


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


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _sealed_seed(
    tmp_path: Path, authoring: Path
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, dict[str, str]] | None]:
    """What the hosted database holds once the build's sealed seed is imported, and the shapes record sealed beside
    it. The rows are the seed's, read as PostgreSQL gives them back: JSON columns parsed, booleans as booleans."""
    staging, _ = _seed(tmp_path, authoring)
    seed = staging / "seed"
    scratch = tmp_path / "declared"
    scratch.mkdir()
    built = _adopted_world(authoring, scratch)
    declared = built[2] if built is not None else {}
    tables: dict[str, list[dict[str, Any]]] = {}
    with closing(sqlite3.connect(seed / "world.sqlite")) as connection:
        names = [row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        for name in names:
            types = {row[1]: row[2] for row in connection.execute(f"PRAGMA table_info({_quoted(name)})")}
            cursor = connection.execute(f"SELECT * FROM {_quoted(name)} ORDER BY rowid")
            columns = [description[0] for description in cursor.description]
            rows = []
            for values in cursor.fetchall():
                row: dict[str, Any] = {}
                for column, value in zip(columns, values):
                    if value is not None and declared.get((name, column)) == "JSONB":
                        value = json.loads(value)
                    elif value is not None and types[column] == "BOOLEAN":
                        value = bool(value)
                    row[column] = value
                rows.append(row)
            tables[name] = rows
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


@pytest.mark.parametrize(
    "rows, why",
    [
        ([{"_id": "NW-5003", "status": "delivered"}, {"_id": "NW-5003", "status": "refunded"}], "more than one row"),
        ([{"_id": None, "status": "delivered"}], "a row has none"),
        ([{"status": "delivered"}], "a row has none"),
    ],
)
def test_a_keyed_collection_with_a_missing_or_repeated_key_is_refused_typed_never_last_wins(
    rows: list[dict[str, Any]], why: str
) -> None:
    world = _hosted({"orders": rows, "meta": [{"k": "region", "v": "eu"}]}, {"orders": {"kind": "keyed"}})

    for read in (world.state, world.read_only().state, lambda: world.state("orders")):
        with pytest.raises(WorldStateInvalid, match=why) as refused:
            read()
        assert str(refused.value).startswith(f"{adopted_state.INVALID}: 'orders' is keyed")
        # A kind of WorldUnavailable: a run reports it as the environment's, never as the scenario's.
        assert isinstance(refused.value, WorldUnavailable)
    assert WorldStateInvalid.code == adopted_state.INVALID
    # The harness's own fingerprint reads the rows the database holds, so it is not stopped by the shape.
    assert world_state_digest(world) == world_state_digest(world)


def test_one_value_held_as_several_rows_is_refused() -> None:
    world = _hosted({"version": [{"value": 3}, {"value": 4}]}, {"version": {"kind": "scalar"}})

    with pytest.raises(WorldStateInvalid, match="holds one value"):
        world.state()
    assert _hosted({"version": []}, {"version": {"kind": "scalar"}}).state() == {"version": None}


def test_a_phase_that_cannot_read_the_carried_state_fails_as_the_environments_not_the_scenarios() -> None:
    from dataclasses import replace

    world = _hosted({"orders": [{"_id": "A"}, {"_id": "A"}]}, {"orders": {"kind": "keyed"}})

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

    world = _hosted({"orders": [{"_id": "A"}, {"_id": "A"}]}, {"orders": {"kind": "keyed"}})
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


def test_a_record_put_with_no_key_into_a_carried_keyed_table_is_the_scenarios_mistake_as_while_authoring() -> None:
    tables = {
        "orders": [{"_id": "NW-5003", "status": "delivered"}],
        "limits": [{"_id": "daily", "value": 500}],
        "events": [{"kind": "opened", "n": 1}],
    }
    shapes = {"orders": {"kind": "keyed"}, "limits": {"kind": "keyed_values"}, "events": {"kind": "rows"}}
    world = _hosted(tables, shapes)

    for table in ("orders", "limits"):
        with pytest.raises(WorldUsageError, match="is keyed, so adding to it needs a key"):
            world.put(table, {"status": "refunded"})
    # Nothing reached the database: the keyed tables still read back whole.
    assert world.state("orders") == {"orders": {"NW-5003": {"status": "delivered"}}}
    assert world.state("limits") == {"limits": {"daily": 500}}
    # A list of records takes one as it always did.
    world.put("events", {"kind": "paid", "n": 2})
    assert world.state("events") == {"events": [{"kind": "opened", "n": 1}, {"kind": "paid", "n": 2}]}
    # A world that carries no frozen state is untouched: the same put reaches its table.
    plain = _hosted({"orders": [{"_id": "NW-5003", "status": "delivered"}]}, None)
    plain.put("orders", {"status": "refunded"})
    assert plain.state("orders") == {"orders": [{"_id": "NW-5003", "status": "delivered"}, {"status": "refunded"}]}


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

    # A mapping of plain values makes exactly the same rows: only the sealed record tells the two apart.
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
        '{"version": 1}',
        '{"version": 2, "collections": {}}',
        '{"version": 1, "collections": {"t": "keyed"}}',
        '{"version": 1, "collections": {"t": {"kind": "tree"}}}',
    ],
)
def test_a_shapes_record_that_cannot_be_read_is_an_error_and_no_record_is_none(tmp_path: Path, body: str) -> None:
    assert adopted_state.read_shapes(tmp_path) is None

    (tmp_path / adopted_state.SHAPES_FILE).write_text(body, encoding="utf-8")

    with pytest.raises(adopted_state.AdoptedStateError, match=adopted_state.SHAPES_FILE):
        adopted_state.read_shapes(tmp_path)
    assert _exclusion_counts(_authoring(tmp_path, state=None, name="plain"), 4) == {}
