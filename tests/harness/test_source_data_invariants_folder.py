from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest

from fi.alk.harness import source_data_invariants as invariants


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "agents" / "a" / "tools").mkdir(parents=True)
    (root / "agents" / "b").mkdir(parents=True)
    (root / "db.py").write_text("x = 1\n")
    (root / "agents" / "shared.py").write_text("x = 2\n")
    (root / "agents" / "a" / "tools" / "orders.py").write_text("x = 3\n")
    (root / "agents" / "a" / "agent.py").write_text("x = 4\n")
    (root / "agents" / "b" / "agent.py").write_text("x = 5\n")
    return root


def _authoring(tmp_path: Path, folder: str | None) -> Path:
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    runtime = {"source_subfolder": folder} if folder else {}
    (authoring / "contract.json").write_text(json.dumps({"runtime": runtime}))
    return authoring


class _Stop(Exception):
    pass


def _watch(monkeypatch) -> list[str]:
    asked: list[str] = []

    def spy(root, folder=""):
        asked.append(folder)
        raise _Stop

    monkeypatch.setattr(invariants, "source_files", spy)
    return asked


def test_invariant_review_lists_only_folder_and_above(tmp_path, repo, monkeypatch):
    listed = invariants.source_files(repo, "agents/a")
    assert set(listed) == {
        "db.py",
        "agents/shared.py",
        "agents/a/agent.py",
        "agents/a/tools/orders.py",
    }

    # Both reviews read the folder the contract recorded.
    asked = _watch(monkeypatch)
    authoring = _authoring(tmp_path, "agents/a")
    with pytest.raises(_Stop):
        asyncio.run(invariants.author_invariants(repo, authoring, None))
    with pytest.raises(_Stop):
        asyncio.run(
            invariants.review_while_writing(
                repo, authoring, None, endpoints=None, world_key="w", done=None, expected=1
            )
        )
    assert asked == ["agents/a", "agents/a"]


def test_no_subfolder_lists_whole_repo(tmp_path, repo, monkeypatch):
    assert set(invariants.source_files(repo)) == {
        "db.py",
        "agents/shared.py",
        "agents/a/agent.py",
        "agents/a/tools/orders.py",
        "agents/b/agent.py",
    }

    asked = _watch(monkeypatch)
    with pytest.raises(_Stop):
        asyncio.run(invariants.author_invariants(repo, _authoring(tmp_path, None), None))
    assert asked == [""]


def test_a_linked_folder_is_listed_by_what_it_points_at(repo):
    os.symlink(repo / "agents" / "a", repo / "agents" / "alias")

    assert set(invariants.source_files(repo, "agents/alias")) == set(
        invariants.source_files(repo, "agents/a")
    )


def test_a_folder_that_cannot_be_resolved_is_taken_as_written(repo):
    assert set(invariants.source_files(repo, "agents/gone")) == {"db.py", "agents/shared.py"}


def test_a_link_named_like_code_to_a_credential_file_is_not_listed(tmp_path):
    # TH-9042: the review session reads any listed file whole, so one is judged where it resolves.
    (tmp_path / "app.py").write_text("x = 1\n")
    (tmp_path / ".pgpass").write_text("db:5432:app:admin:fake-pass-123\n")
    (tmp_path / "prod.tfvars").write_text('db_password = "fake-pass-123"\n')
    (tmp_path / "settings_local.py").symlink_to(".pgpass")
    (tmp_path / "vars.sql").symlink_to("prod.tfvars")

    listed = invariants.source_files(tmp_path)

    assert set(listed) == {"app.py"}


def test_sqlite_dialect_rewrites_quoted_qualified_and_case_numeric_casts() -> None:
    sql_quoted = (
        'SELECT "t"."amount"::numeric FROM "t" WHERE "t"."rate"::double precision > 0'
    )
    rewritten_quoted = invariants.sqlite_dialect(sql_quoted)
    assert 'CAST("t"."amount" AS REAL)' in rewritten_quoted
    assert 'CAST("t"."rate" AS REAL)' in rewritten_quoted
    assert "::numeric" not in rewritten_quoted
    assert "::double precision" not in rewritten_quoted

    sql_case = (
        "SELECT CASE WHEN status = 'ok' THEN amount ELSE 0 END::numeric AS val "
        "FROM orders WHERE (CASE WHEN flag THEN 1 ELSE 2 END)::real > 0"
    )
    rewritten_case = invariants.sqlite_dialect(sql_case)
    assert (
        "CAST(CASE WHEN status = 'ok' THEN amount ELSE 0 END AS REAL)"
        in rewritten_case
    )
    assert "CAST((CASE WHEN flag THEN 1 ELSE 2 END) AS REAL)" in rewritten_case
    assert "::numeric" not in rewritten_case
    assert "::real" not in rewritten_case

    # String literals and comments must remain untouched.
    sql_literal = (
        "SELECT '\"t\".\"col\"::numeric' AS txt -- CASE WHEN a THEN 1 END::numeric"
    )
    assert invariants.sqlite_dialect(sql_literal) == sql_literal


def test_sqlite_dialect_executes_quoted_and_case_numeric_invariants_in_sqlite() -> None:
    import sqlite3

    conn = sqlite3.connect(":memory:")
    try:
        conn.execute('CREATE TABLE "orders" ("id" TEXT, "amount" TEXT, "kind" TEXT)')
        conn.execute(
            'INSERT INTO "orders" VALUES (?, ?, ?)',
            ("o1", "-5.25", "refund"),
        )
        conn.execute(
            'INSERT INTO "orders" VALUES (?, ?, ?)',
            ("o2", "10.00", "sale"),
        )

        q1 = invariants.sqlite_dialect(
            'SELECT "orders"."id" FROM "orders" WHERE "orders"."amount"::numeric < 0'
        )
        assert conn.execute(q1).fetchall() == [("o1",)]

        q2 = invariants.sqlite_dialect(
            'SELECT "orders"."id" FROM "orders" '
            "WHERE CASE WHEN kind = 'refund' THEN amount ELSE '1' END::numeric < 0"
        )
        assert conn.execute(q2).fetchall() == [("o1",)]
    finally:
        conn.close()


def test_sqlite_dialect_rewrites_function_call_and_chained_numeric_casts() -> None:
    import sqlite3

    sql_fn = (
        "SELECT COALESCE(amount, '0')::numeric, ABS(amount::numeric)::real "
        'FROM "orders" WHERE SUM("orders"."amount"::numeric)::double precision < 0'
    )
    rewritten = invariants.sqlite_dialect(sql_fn)
    assert "CAST(COALESCE(amount, '0') AS REAL)" in rewritten
    assert "CAST(ABS(CAST(amount AS REAL)) AS REAL)" in rewritten
    assert 'CAST(SUM(CAST("orders"."amount" AS REAL)) AS REAL)' in rewritten
    assert "::numeric" not in rewritten
    assert "::real" not in rewritten
    assert "::double precision" not in rewritten

    # Chained numeric casts rewrite cleanly.
    chained = invariants.sqlite_dialect('SELECT "t"."amount"::numeric::real FROM "t"')
    assert chained == 'SELECT CAST(CAST("t"."amount" AS REAL) AS REAL) FROM "t"'

    # Execute function-call cast directly in SQLite.
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute('CREATE TABLE "orders" ("id" TEXT, "amount" TEXT)')
        conn.execute('INSERT INTO "orders" VALUES (?, ?)', ("o1", None))
        conn.execute('INSERT INTO "orders" VALUES (?, ?)', ("o2", "-4.5"))
        q = invariants.sqlite_dialect(
            'SELECT "id" FROM "orders" WHERE COALESCE("amount", \'0\')::numeric < 0'
        )
        assert conn.execute(q).fetchall() == [("o2",)]
    finally:
        conn.close()
