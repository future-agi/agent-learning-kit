"""A world whose data the agent keeps in its own frozen state (``state.json``): the hosted seed carries it, and
scenarios with a code check are left out of the validated set, noticed and refused if a run asks for them."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from fi.alk.harness import adopted_state
from fi.alk.harness.authoring_runtime_validation import _exclusion_counts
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
from fi.alk.harness.prove import checks_for, judged_only
from fi.alk.harness.scenario import Scenario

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
    authoring = _authoring(tmp_path, state=[{"a": 1}, 5])
    scratch = tmp_path / "scratch"
    scratch.mkdir()

    built = _adopted_world(authoring, scratch)

    assert built is not None
    path, created, _declared = built
    assert created == ["state"]
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("SELECT a, value FROM state ORDER BY rowid").fetchall() == [(1, None), (None, 5)]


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

    # The same world written out again as another file still matches.
    copy = tmp_path / "copy.sqlite"
    with closing(sqlite3.connect(sealed)) as source, closing(sqlite3.connect(copy)) as target:
        target.executescript("\n".join(source.iterdump()))
    assert _seed_carries_state(authoring, copy)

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
    assert _exclusion_counts(_authoring(tmp_path, state=None, name="plain"), 4) == {}
