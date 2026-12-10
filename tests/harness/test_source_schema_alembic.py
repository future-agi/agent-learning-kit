"""Unit tests for static AST Alembic-to-PostgreSQL DDL translation."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from fi.alk.harness.source_schema.alembic import AlembicSchemaError, alembic_revision_ddl


def alembic_revision_sql(versions: Path, *, root: Path) -> list[tuple[str, str]]:
    return [(item.relative_path, item.sql) for item in alembic_revision_ddl(versions, root=root)]

_INITIAL_TEMPLATE_MIGRATION = '''
"""Initial schema."""

from typing import Sequence, Union

import sqlalchemy as sa
import sqlmodel

from alembic import op

revision: str = "b25d38b0cd7c"
down_revision: Union[str, Sequence[str], None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "user",
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("email", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("hashed_password", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("username", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_user_email"), "user", ["email"], unique=True)
    op.create_table(
        "session",
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("id", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("name", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("username", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "thread",
        sa.Column("id", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )


def downgrade() -> None:
    op.drop_table("thread")
    op.drop_table("session")
    op.drop_index(op.f("ix_user_email"), table_name="user")
    op.drop_table("user")
'''


def _write_versions(tmp_path: Path, files: dict[str, str]) -> Path:
    versions = tmp_path / "alembic" / "versions"
    versions.mkdir(parents=True, exist_ok=True)
    for name, body in files.items():
        (versions / name).write_text(body.lstrip("\n"), encoding="utf-8")
    return versions


def test_a15_fastapi_langgraph_template_migration(tmp_path: Path) -> None:
    versions = _write_versions(
        tmp_path, {"b25d38b0cd7c_initial_schema.py": _INITIAL_TEMPLATE_MIGRATION}
    )

    result = alembic_revision_sql(versions, root=tmp_path)

    assert len(result) == 1
    relpath, sql = result[0]
    assert relpath == "alembic/versions/b25d38b0cd7c_initial_schema.py"
    assert 'CREATE TABLE "user"' in sql
    assert '"id" SERIAL NOT NULL' in sql
    assert '"email" VARCHAR NOT NULL' in sql
    assert 'CREATE UNIQUE INDEX "ix_user_email" ON "user" ("email");' in sql
    assert 'FOREIGN KEY ("user_id") REFERENCES "user" ("id")' in sql
    assert 'CREATE TABLE "thread"' in sql
    assert '"id" VARCHAR NOT NULL' in sql


def test_revision_chain_ordering_and_merge(tmp_path: Path) -> None:
    versions = _write_versions(
        tmp_path,
        {
            "z_base.py": (
                'revision = "r1"\ndown_revision: str | None = None\n'
                'def upgrade():\n    op.create_table("a", sa.Column("id", sa.Integer(), primary_key=True))\n'
            ),
            "m_branch_a.py": (
                'revision = "r2a"\ndown_revision = "r1"\n'
                'def upgrade():\n    op.add_column("a", sa.Column("x", sa.Text()))\n'
            ),
            "a_branch_b.py": (
                'revision = "r2b"\ndown_revision = "r1"\n'
                'def upgrade():\n    op.add_column("a", sa.Column("y", sa.Boolean()))\n'
            ),
            "0_merge.py": (
                'revision = "r3"\ndown_revision = ("r2a", "r2b")\n'
                'def upgrade():\n    op.add_column("a", sa.Column("z", sa.Integer()))\n'
            ),
        },
    )

    result = alembic_revision_sql(versions, root=tmp_path)

    assert [rel for rel, _ in result] == [
        "alembic/versions/z_base.py",
        "alembic/versions/m_branch_a.py",
        "alembic/versions/a_branch_b.py",
        "alembic/versions/0_merge.py",
    ]


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        (
            {
                "a.py": 'revision = "r1"\ndown_revision = None\ndef upgrade(): pass\n',
                "b.py": 'revision = "r1"\ndown_revision = None\ndef upgrade(): pass\n',
            },
            "duplicate revision",
        ),
        (
            {
                "a.py": 'revision = "r2"\ndown_revision = "missing"\ndef upgrade(): pass\n',
            },
            "unknown parent",
        ),
        (
            {
                "a.py": 'revision = "r1"\ndown_revision = "r2"\ndef upgrade(): pass\n',
                "b.py": 'revision = "r2"\ndown_revision = "r1"\ndef upgrade(): pass\n',
            },
            "cycle",
        ),
    ],
)
def test_revision_chain_errors(tmp_path: Path, files: dict[str, str], expected: str) -> None:
    versions = _write_versions(tmp_path, files)
    with pytest.raises(AlembicSchemaError, match=expected):
        alembic_revision_sql(versions, root=tmp_path)


def test_later_operations_and_batch_alter_table(tmp_path: Path) -> None:
    versions = _write_versions(
        tmp_path,
        {
            "001_init.py": (
                'revision = "001"\ndown_revision = None\n'
                "def upgrade():\n"
                '    op.create_table("items", sa.Column("id", sa.Integer(), primary_key=True))\n'
                '    op.create_table("tags", sa.Column("id", sa.Integer(), primary_key=True))\n'
            ),
            "002_alter.py": (
                'revision = "002"\ndown_revision = "001"\n'
                "def upgrade():\n"
                '    op.add_column("items", sa.Column("note", sa.String(120), nullable=True))\n'
                '    op.alter_column("items", "note", existing_type=sa.String(120), type_=sa.Text(), nullable=False)\n'
                '    op.create_foreign_key("fk_items_tag", "items", "tags", ["id"], ["id"], ondelete="CASCADE")\n'
                '    op.drop_constraint("fk_items_tag", "items", type_="foreignkey")\n'
                '    with op.batch_alter_table("items") as batch_op:\n'
                '        batch_op.add_column(sa.Column("extra", sa.JSON()))\n'
                '        batch_op.drop_column("note")\n'
            ),
        },
    )

    result = alembic_revision_sql(versions, root=tmp_path)

    ddl = "\n".join(sql for _, sql in result)
    assert 'ALTER TABLE "items" ADD COLUMN "note" VARCHAR(120);' in ddl
    assert 'ALTER TABLE "items" ALTER COLUMN "note" TYPE TEXT;' in ddl
    assert 'ALTER TABLE "items" ALTER COLUMN "note" SET NOT NULL;' in ddl
    assert 'ALTER TABLE "items" ADD CONSTRAINT "fk_items_tag" FOREIGN KEY ("id") REFERENCES "tags" ("id") ON DELETE CASCADE;' in ddl
    assert 'ALTER TABLE "items" DROP CONSTRAINT "fk_items_tag";' in ddl
    assert 'ALTER TABLE "items" ADD COLUMN "extra" JSON;' in ddl
    assert 'ALTER TABLE "items" DROP COLUMN "note";' in ddl


@pytest.mark.parametrize(
    ("sa_type", "expected_sql"),
    [
        ("sa.Integer()", "INTEGER"),
        ("sa.BigInteger()", "BIGINT"),
        ("sa.SmallInteger()", "SMALLINT"),
        ("sa.String(64)", "VARCHAR(64)"),
        ("sa.String()", "VARCHAR"),
        ("sqlmodel.sql.sqltypes.AutoString()", "VARCHAR"),
        ("sa.Text()", "TEXT"),
        ("sa.Boolean()", "BOOLEAN"),
        ("sa.Float()", "FLOAT"),
        ("sa.Numeric(10, 2)", "NUMERIC(10, 2)"),
        ("sa.DateTime(timezone=True)", "TIMESTAMP WITH TIME ZONE"),
        ("sa.DateTime()", "TIMESTAMP WITHOUT TIME ZONE"),
        ("sa.Date()", "DATE"),
        ("sa.Time(timezone=True)", "TIME WITH TIME ZONE"),
        ("sa.Interval()", "INTERVAL"),
        ("sa.LargeBinary()", "BYTEA"),
        ("postgresql.UUID(as_uuid=True)", "UUID"),
        ("sa.JSON()", "JSON"),
        ("postgresql.JSONB()", "JSONB"),
        ("postgresql.ARRAY(sa.String())", "VARCHAR[]"),
        ("postgresql.INET()", "INET"),
    ],
)
def test_column_type_mappings(tmp_path: Path, sa_type: str, expected_sql: str) -> None:
    versions = _write_versions(
        tmp_path,
        {
            "001.py": (
                'revision = "001"\ndown_revision = None\n'
                "def upgrade():\n"
                f'    op.create_table("t", sa.Column("c", {sa_type}))\n'
            )
        },
    )

    [(_, sql)] = alembic_revision_sql(versions, root=tmp_path)
    assert f'"c" {expected_sql}' in sql


def test_enum_emitted_once_across_tables(tmp_path: Path) -> None:
    versions = _write_versions(
        tmp_path,
        {
            "001.py": (
                'revision = "001"\ndown_revision = None\n'
                "def upgrade():\n"
                '    status = sa.Enum("open", "closed", name="ticket_status")\n'
                '    op.create_table("a", sa.Column("s", status, nullable=False))\n'
                '    op.create_table("b", sa.Column("s", sa.Enum("open", "closed", name="ticket_status")))\n'
            )
        },
    )

    [(_, sql)] = alembic_revision_sql(versions, root=tmp_path)
    assert sql.count('CREATE TYPE "ticket_status" AS ENUM (\'open\', \'closed\');') == 1
    assert '"s" "ticket_status" NOT NULL' in sql


def test_serial_and_identity_rules(tmp_path: Path) -> None:
    versions = _write_versions(
        tmp_path,
        {
            "001.py": (
                'revision = "001"\ndown_revision = None\n'
                "def upgrade():\n"
                '    op.create_table("composite", sa.Column("a", sa.Integer(), primary_key=True), sa.Column("b", sa.Integer(), primary_key=True))\n'
                '    op.create_table("strpk", sa.Column("id", sa.String(), primary_key=True))\n'
                '    op.create_table("noauto", sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False))\n'
                '    op.create_table("ident", sa.Column("id", sa.Integer(), sa.Identity(always=True), primary_key=True))\n'
            )
        },
    )

    [(_, sql)] = alembic_revision_sql(versions, root=tmp_path)
    assert '"a" INTEGER NOT NULL' in sql
    assert '"b" INTEGER NOT NULL' in sql
    assert '"id" VARCHAR NOT NULL' in sql
    assert '"id" INTEGER NOT NULL' in sql
    assert '"id" INTEGER GENERATED ALWAYS AS IDENTITY NOT NULL' in sql
    assert "SERIAL" not in sql


def test_op_execute_get_bind_and_bulk_insert(tmp_path: Path) -> None:
    versions = _write_versions(
        tmp_path,
        {
            "001.py": (
                'revision = "001"\ndown_revision = None\n'
                "def upgrade():\n"
                '    op.execute("CREATE EXTENSION IF NOT EXISTS pgcrypto; INSERT INTO x VALUES (1);")\n'
                '    op.bulk_insert(None, [{"a": 1}])\n'
                '    conn = op.get_bind()\n'
                '    status = sa.Enum("open", "closed", name="job_status")\n'
                "    status.create(conn, checkfirst=True)\n"
                '    conn.execute(sa.text("CREATE EXTENSION IF NOT EXISTS citext;"))\n'
            ),
            "002_data.py": (
                'revision = "002"\ndown_revision = "001"\n'
                "def upgrade():\n"
                "    conn = op.get_bind()\n"
                '    conn.execute("UPDATE x SET a = 2")\n'
                '    conn.execute(sa.text("UPDATE x SET a = :val"), {"val": 3})\n'
                '    op.get_bind().execute("SELECT 1")\n'
            ),
        },
    )

    [(_, sql)] = alembic_revision_sql(versions, root=tmp_path)
    assert "CREATE EXTENSION IF NOT EXISTS pgcrypto;" in sql
    assert "CREATE EXTENSION IF NOT EXISTS citext;" in sql
    assert 'CREATE TYPE "job_status" AS ENUM (\'open\', \'closed\');' in sql
    assert "INSERT INTO" not in sql
    assert "UPDATE" not in sql


def test_ansi_server_defaults_alter_false_named_fk_early_vars_and_drop_if_exists(tmp_path: Path) -> None:
    versions = _write_versions(
        tmp_path,
        {
            "001.py": (
                'revision = "001"\ndown_revision = None\n'
                "def upgrade():\n"
                '    a = "first_col"\n'
                "    b = a\n"
                '    a = "second_col"\n'
                '    op.create_table(\n'
                '        "parents",\n'
                '        sa.Column("id", sa.Integer(), primary_key=True),\n'
                '        sa.Column("created_at", sa.DateTime(), server_default=sa.func.current_timestamp()),\n'
                '        sa.Column("slug", sa.String(40), unique=True, index=True),\n'
                '        sa.Column(b, sa.Text()),\n'
                '        sa.Column(a, sa.Text()),\n'
                "    )\n"
                '    op.create_table(\n'
                '        "children",\n'
                '        sa.Column("id", sa.Integer(), primary_key=True),\n'
                '        sa.Column("parent_id", sa.Integer(), sa.ForeignKey("parents.id", name="fk_child_parent", ondelete="CASCADE")),\n'
                "    )\n"
                '    op.alter_column("parents", "slug", server_default=False)\n'
                '    op.drop_table("old_table", if_exists=True)\n'
            )
        },
    )

    [(_, sql)] = alembic_revision_sql(versions, root=tmp_path)
    assert "DEFAULT CURRENT_TIMESTAMP" in sql
    assert "current_timestamp()" not in sql.lower()
    assert '"slug" VARCHAR(40),' in sql
    assert 'CREATE UNIQUE INDEX "ix_parents_slug" ON "parents" ("slug");' in sql
    assert '"first_col" TEXT' in sql and '"second_col" TEXT' in sql
    assert 'CONSTRAINT "fk_child_parent" REFERENCES "parents" ("id") ON DELETE CASCADE' in sql
    assert "DROP DEFAULT" not in sql
    assert 'DROP TABLE IF EXISTS "old_table";' in sql


@pytest.mark.parametrize(
    "body",
    [
        'op.create_table("t", sa.Column("s", sa.String(10, collation="C")))\n',
        'op.create_table("t", sa.Column("id", sa.Integer()), sa.UniqueConstraint("id", postgresql_nulls_not_distinct=True))\n',
        'op.create_table("t", sa.Column("p", sa.Integer(), sa.ForeignKey("x.id", deferrable=True)))\n',
        'op.create_foreign_key("fk", "a", "b", ["x"], ["id"], deferrable=True)\n',
    ],
)
def test_unsupported_kwargs_fail_closed(tmp_path: Path, body: str) -> None:
    versions = _write_versions(
        tmp_path,
        {"001.py": f'revision = "001"\ndown_revision = None\ndef upgrade():\n    {body}'},
    )
    with pytest.raises(AlembicSchemaError, match="unsupported"):
        alembic_revision_sql(versions, root=tmp_path)


@pytest.mark.parametrize(
    "body",
    [
        'if True:\n        op.create_table("t", sa.Column("id", sa.Integer()))\n',
        'op.get_bind().execute(sa.text("CREATE TABLE t (id int)"), {"k": 1})\n',
        'op.get_bind().scalars(sa.text("SELECT 1"))\n',
        'op.create_table("t", sa.Column("v", Vector(1536)))\n',
        'op.execute(f"CREATE TABLE {unbound} (id int)")\n',
        'op.execute(f"CREATE TABLE {get_name()} (id int)")\n',
        'name = "x"\n    op.execute(f"CREATE TABLE {name!r} (id int)")\n',
        'name = "x"\n    op.execute(f"CREATE TABLE {name:>5} (id int)")\n',
        'flag = True\n    op.execute(f"CREATE TABLE t_{flag} (id int)")\n',
    ],
)
def test_unsupported_migration_code_raises_with_location(tmp_path: Path, body: str) -> None:
    versions = _write_versions(
        tmp_path,
        {"001.py": f'revision = "001"\ndown_revision = None\ndef upgrade():\n    {body}'},
    )

    with pytest.raises(AlembicSchemaError, match=r"alembic/versions/001\.py:\d+:"):
        alembic_revision_sql(versions, root=tmp_path)


def test_migration_code_is_never_executed(tmp_path: Path) -> None:
    sentinel = tmp_path / "pwned.txt"
    versions = _write_versions(
        tmp_path,
        {
            "001.py": (
                f'open({str(sentinel)!r}, "w").write("executed")\n'
                "raise SystemExit(1)\n"
                'revision = "001"\ndown_revision = None\n'
                'def upgrade():\n    op.create_table("t", sa.Column("id", sa.Integer(), primary_key=True))\n'
            )
        },
    )

    [(_, sql)] = alembic_revision_sql(versions, root=tmp_path)
    assert 'CREATE TABLE "t"' in sql
    assert not sentinel.exists()


def test_safety_symlink_size_limit_and_quoting(tmp_path: Path) -> None:
    outside = tmp_path / "outside.py"
    outside.write_text(
        'revision = "r1"\ndown_revision = None\ndef upgrade(): pass\n',
        encoding="utf-8",
    )
    repo = tmp_path / "repo"
    versions = _write_versions(
        repo,
        {"002.py": 'revision = "r2"\ndown_revision = "r1"\ndef upgrade(): pass\n'},
    )
    (versions / "001.py").symlink_to(outside)
    with pytest.raises(AlembicSchemaError, match="unknown parent"):
        alembic_revision_sql(versions, root=repo)

    big_repo = tmp_path / "big"
    big_versions = _write_versions(
        big_repo,
        {"001.py": 'revision = "r1"\ndown_revision = None\n' + ("# " + "a" * 100 + "\n") * 2000},
    )
    with pytest.raises(AlembicSchemaError, match="exceeds"):
        alembic_revision_sql(big_versions, root=big_repo)

    quote_repo = tmp_path / "quote"
    quote_versions = _write_versions(
        quote_repo,
        {
            "001.py": (
                'revision = "r1"\ndown_revision = None\n'
                'def upgrade():\n    op.create_table(\'a"b\', sa.Column("user", sa.Integer(), primary_key=True))\n'
            )
        },
    )
    [(_, sql)] = alembic_revision_sql(quote_versions, root=quote_repo)
    assert 'CREATE TABLE "a""b"' in sql
    assert '"user" SERIAL NOT NULL' in sql


@pytest.mark.skipif(not os.environ.get("ALK_TEST_POSTGRES_DSN"), reason="ALK_TEST_POSTGRES_DSN not set")
def test_a15_ddl_executes_in_real_postgres(tmp_path: Path) -> None:
    import psycopg

    from fi.alk.harness.source_schema.postgres import inspect_postgres

    versions = _write_versions(
        tmp_path, {"b25d38b0cd7c_initial_schema.py": _INITIAL_TEMPLATE_MIGRATION}
    )
    [(_, sql)] = alembic_revision_sql(versions, root=tmp_path)
    dsn = os.environ["ALK_TEST_POSTGRES_DSN"]
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute('DROP TABLE IF EXISTS "session", "thread", "user" CASCADE')
        conn.execute(sql)
        schema = inspect_postgres(conn, source_digest="sha256:" + "0" * 64)
    names = {table.name for table in schema.tables}
    assert {"user", "session", "thread"}.issubset(names)
    user_table = next(table for table in schema.tables if table.name == "user")
    id_col = next(col for col in user_table.columns if col.name == "id")
    assert id_col.has_default and "nextval" in (id_col.default_expression or "")


def test_trip_planner_partial_index_dialect_guard_and_rls_loop(tmp_path: Path) -> None:
    versions = _write_versions(
        tmp_path,
        {
            "0001_trips.py": (
                'from alembic import op\n'
                'import sqlalchemy as sa\n'
                'revision = "0001"\n'
                'down_revision = None\n'
                'def upgrade():\n'
                '    op.create_table(\n'
                '        "trips",\n'
                '        sa.Column("id", sa.String(36), primary_key=True),\n'
                '        sa.Column("user_id", sa.String(36), nullable=False),\n'
                '        sa.Column("status", sa.String(24), nullable=False),\n'
                '    )\n'
                '    op.create_index(\n'
                '        "ix_trips_one_active",\n'
                '        "trips",\n'
                '        ["user_id"],\n'
                '        unique=True,\n'
                '        postgresql_where=sa.text("status IN (\'queued\', \'running\')"),\n'
                '        sqlite_where=sa.text("status IN (\'queued\', \'running\')"),\n'
                '    )\n'
                '    if op.get_bind().dialect.name == "postgresql":\n'
                '        op.execute("CREATE SCHEMA IF NOT EXISTS planner_internal")\n'
                '        op.execute("REVOKE ALL ON SCHEMA planner_internal FROM PUBLIC")\n'
                '        for table in ("trips", "trip_runs"):\n'
                '            op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")\n'
            )
        },
    )
    [(_, sql)] = alembic_revision_sql(versions, root=tmp_path)
    assert (
        'CREATE UNIQUE INDEX "ix_trips_one_active" ON "trips" ("user_id") '
        "WHERE (status IN ('queued', 'running'));"
    ) in sql
    assert "ROW LEVEL SECURITY" not in sql.upper()
    assert "REVOKE ALL" not in sql.upper()
    assert "CREATE SCHEMA IF NOT EXISTS planner_internal;" in sql
    assert "REVOKE" not in sql.upper()


@pytest.mark.parametrize("style", ["create_index", "inline_index"])
def test_index_pg_dialect_kwargs_and_clause_order(tmp_path: Path, style: str) -> None:
    if style == "create_index":
        body = (
            '    op.create_table("t", sa.Column("id", sa.Integer(), primary_key=True), '
            'sa.Column("c", sa.Text()), sa.Column("d", sa.Text()))\n'
            '    op.create_index("ix_where_str", "t", ["c"], postgresql_where="c IS NOT NULL")\n'
            '    op.create_index("ix_where_text", "t", ["c"], postgresql_where=sa.text("c <> \'\'"))\n'
            '    op.create_index("ix_using", "t", ["c"], postgresql_using="GIN")\n'
            '    op.create_index("ix_inc", "t", ["c"], postgresql_include=["d"])\n'
            '    op.create_index("ix_conc", "t", ["c"], postgresql_concurrently=True)\n'
            '    op.create_index("ix_all", "t", ["c"], unique=True, if_not_exists=True, '
            'postgresql_using="BTREE", postgresql_include=["d"], '
            'postgresql_where=sa.text("c IS NOT NULL"), postgresql_concurrently=True)\n'
        )
    else:
        body = (
            '    op.create_table(\n'
            '        "t",\n'
            '        sa.Column("id", sa.Integer(), primary_key=True),\n'
            '        sa.Column("c", sa.Text()),\n'
            '        sa.Column("d", sa.Text()),\n'
            '        sa.Index("ix_where_str", "c", postgresql_where="c IS NOT NULL"),\n'
            '        sa.Index("ix_where_text", "c", postgresql_where=sa.text("c <> \'\'")),\n'
            '        sa.Index("ix_using", "c", postgresql_using="GIN"),\n'
            '        sa.Index("ix_inc", "c", postgresql_include=["d"]),\n'
            '        sa.Index("ix_conc", "c", postgresql_concurrently=True),\n'
            '        sa.Index("ix_all", "c", unique=True, postgresql_using="BTREE", '
            'postgresql_include=["d"], postgresql_where=sa.text("c IS NOT NULL"), '
            'postgresql_concurrently=True),\n'
            '    )\n'
        )
    versions = _write_versions(
        tmp_path,
        {"001.py": f'revision = "001"\ndown_revision = None\ndef upgrade():\n{body}'},
    )
    [(_, sql)] = alembic_revision_sql(versions, root=tmp_path)
    assert 'CREATE INDEX "ix_where_str" ON "t" ("c") WHERE (c IS NOT NULL);' in sql
    assert 'CREATE INDEX "ix_where_text" ON "t" ("c") WHERE (c <> \'\');' in sql
    assert 'CREATE INDEX "ix_using" ON "t" USING gin ("c");' in sql
    assert 'CREATE INDEX "ix_inc" ON "t" ("c") INCLUDE ("d");' in sql
    assert 'CREATE INDEX "ix_conc" ON "t" ("c");' in sql
    ine = "IF NOT EXISTS " if style == "create_index" else ""
    assert (
        f'CREATE UNIQUE INDEX {ine}"ix_all" ON "t" USING btree ("c") INCLUDE ("d") '
        "WHERE (c IS NOT NULL);"
    ) in sql


@pytest.mark.parametrize(
    ("kw", "val"),
    [
        ("postgresql_concurrently", "True"),
        ("sqlite_where", 'sa.text("c IS NOT NULL")'),
        ("mysql_length", "10"),
        ("mysql_prefix", '"FULLTEXT"'),
        ("mysql_using", '"BTREE"'),
        ("mysql_with_parser", '"ngram"'),
        ("mariadb_length", "10"),
        ("mariadb_prefix", '"FULLTEXT"'),
        ("mariadb_using", '"BTREE"'),
        ("mariadb_with_parser", '"ngram"'),
        ("mssql_clustered", "True"),
        ("mssql_include", '["d"]'),
        ("mssql_where", 'sa.text("c IS NOT NULL")'),
        ("mssql_columnstore", "True"),
        ("oracle_bitmap", "True"),
        ("oracle_compress", "1"),
    ],
)
def test_index_ignored_dialect_kwargs(tmp_path: Path, kw: str, val: str) -> None:
    versions = _write_versions(
        tmp_path,
        {
            "001.py": (
                'revision = "001"\ndown_revision = None\n'
                f'def upgrade():\n    op.create_index("ix_t", "t", ["c"], {kw}={val})\n'
            )
        },
    )
    [(_, sql)] = alembic_revision_sql(versions, root=tmp_path)
    assert sql.strip() == 'CREATE INDEX "ix_t" ON "t" ("c");'


@pytest.mark.parametrize(
    "kw_expr",
    [
        'postgresql_wher="c IS NOT NULL"',
        'sqllite_where="c IS NOT NULL"',
        'postgresql_ops={"c": "text_pattern_ops"}',
        'postgresql_with={"fillfactor": 70}',
        'postgresql_tablespace="fast"',
        'postgresql_nulls_not_distinct=True',
        'postgresql_using="gin; drop"',
        'postgresql_using="btr ee"',
        'postgresql_using="gin\\n"',
        'postgresql_include=[1]',
        'postgresql_concurrently="yes"',
        'postgresql_where=sa.column("c") > 1',
        'postgresql_where="   "',
    ],
)
def test_index_invalid_dialect_kwargs_fail_closed(tmp_path: Path, kw_expr: str) -> None:
    versions = _write_versions(
        tmp_path,
        {
            "001.py": (
                'revision = "001"\ndown_revision = None\n'
                f'def upgrade():\n    op.create_index("ix_t", "t", ["c"], {kw_expr})\n'
            )
        },
    )
    with pytest.raises(AlembicSchemaError, match=r"alembic/versions/001\.py:\d+:"):
        alembic_revision_sql(versions, root=tmp_path)


@pytest.mark.parametrize(
    "token",
    ["; DROP TABLE t", "-- comment", "/* comment */", "\\x00", "'unbalanced", '\\"unbalanced', "$$x$$", "$tag$x$tag$"],
)
@pytest.mark.parametrize(
    "template",
    [
        'op.create_index("ix_t", "t", ["c"], postgresql_where="c > 0 {tok}")',
        'op.create_table("t", sa.Column("c", sa.Integer()), sa.CheckConstraint("c > 0 {tok}"))',
        'op.create_check_constraint("ck", "t", "c > 0 {tok}")',
        'op.create_table("t", sa.Column("c", sa.Integer(), server_default=sa.text("0 {tok}")))',
        'op.alter_column("t", "c", type_=sa.Integer(), postgresql_using="c::int {tok}")',
    ],
)
def test_sql_fragment_injection_tokens_fail_closed(
    tmp_path: Path, token: str, template: str
) -> None:
    stmt = template.format(tok=token)
    versions = _write_versions(
        tmp_path,
        {"001.py": f'revision = "001"\ndown_revision = None\ndef upgrade():\n    {stmt}\n'},
    )
    with pytest.raises(AlembicSchemaError, match=r"alembic/versions/001\.py:\d+:"):
        alembic_revision_sql(versions, root=tmp_path)


@pytest.mark.parametrize(
    ("setup", "cond", "expect_pg"),
    [
        ("", 'op.get_bind().dialect.name == "postgresql"', True),
        ("", '"postgresql" == op.get_bind().dialect.name', True),
        ("", 'op.get_bind().dialect.name != "postgresql"', False),
        ("", '"sqlite" != op.get_bind().dialect.name', True),
        ("", 'op.get_bind().dialect.name in ("postgresql", "postgres")', True),
        ("", 'op.get_bind().dialect.name in ["sqlite", "mysql"]', False),
        ("", 'op.get_bind().dialect.name not in {"sqlite", "mysql"}', True),
        ("", 'op.get_bind().dialect.name not in ("postgresql",)', False),
        ("", 'op.get_context().dialect.name == "postgresql"', True),
        ("    bind = op.get_bind()\n", 'bind.dialect.name == "postgresql"', True),
        ("    ctx = op.get_context()\n    dialect = ctx.dialect\n", 'dialect.name == "sqlite"', False),
        ("    dname = op.get_bind().dialect.name\n", 'dname == "postgresql"', True),
        (
            '    bind = op.get_bind()\n    is_pg = bind.dialect.name == "postgresql"\n',
            "is_pg",
            True,
        ),
    ],
)
def test_static_dialect_guards(
    tmp_path: Path, setup: str, cond: str, expect_pg: bool
) -> None:
    versions = _write_versions(
        tmp_path,
        {
            "001.py": (
                'revision = "001"\ndown_revision = None\n'
                "def upgrade():\n"
                f"{setup}"
                f"    if {cond}:\n"
                '        op.create_table("pg_only", sa.Column("id", sa.Integer(), primary_key=True))\n'
                '    elif op.get_bind().dialect.name == "sqlite":\n'
                '        op.create_table("sqlite_only", sa.Column("id", sa.Integer(), primary_key=True))\n'
                "    else:\n"
                '        op.create_table("other_only", sa.Column("id", sa.Integer(), primary_key=True))\n'
            )
        },
    )
    [(_, sql)] = alembic_revision_sql(versions, root=tmp_path)
    if expect_pg:
        assert 'CREATE TABLE "pg_only"' in sql
        assert "sqlite_only" not in sql
        assert "other_only" not in sql
    else:
        assert 'CREATE TABLE "other_only"' in sql
        assert "pg_only" not in sql
        assert "sqlite_only" not in sql


@pytest.mark.parametrize(
    "cond",
    [
        "True",
        'op.get_bind().dialect.name == "postgresql" and op.get_bind().dialect.name != "sqlite"',
        'op.get_bind().dialect.name == "postgresql" or op.get_bind().dialect.name == "sqlite"',
        'op.get_bind().dialect.name.startswith("post")',
        'op.get_bind().dialect.name == get_dialect()',
        '"pg" in op.get_bind().dialect.name',
    ],
)
def test_unsupported_if_guards_fail_closed(tmp_path: Path, cond: str) -> None:
    versions = _write_versions(
        tmp_path,
        {
            "001.py": (
                'revision = "001"\ndown_revision = None\n'
                f'def upgrade():\n    if {cond}:\n        op.create_table("t", sa.Column("id", sa.Integer()))\n'
            )
        },
    )
    with pytest.raises(AlembicSchemaError, match="unsupported statement If"):
        alembic_revision_sql(versions, root=tmp_path)


def test_static_dialect_guard_inside_batch_alter_table(tmp_path: Path) -> None:
    versions = _write_versions(
        tmp_path,
        {
            "001.py": (
                'revision = "001"\ndown_revision = None\n'
                "def upgrade():\n"
                '    with op.batch_alter_table("users") as batch_op:\n'
                '        if op.get_bind().dialect.name == "postgresql":\n'
                '            batch_op.add_column(sa.Column("pg_col", sa.Text()))\n'
                "        else:\n"
                '            batch_op.add_column(sa.Column("other_col", sa.Text()))\n'
            )
        },
    )
    [(_, sql)] = alembic_revision_sql(versions, root=tmp_path)
    assert 'ALTER TABLE "users" ADD COLUMN "pg_col" TEXT;' in sql
    assert "other_col" not in sql


def test_literal_for_loops_and_fstrings(tmp_path: Path) -> None:
    versions = _write_versions(
        tmp_path,
        {
            "001.py": (
                'revision = "001"\ndown_revision = None\n'
                "def upgrade():\n"
                '    name = "x"\n'
                '    op.get_bind().execute(f"UPDATE {name} SET a = 1")\n'
                '    op.execute(f"CREATE TABLE {name} (id int)")\n'
                '    for table in ("a", "b"):\n'
                '        for n in [1, 2]:\n'
                '            op.create_index(f"ix_{table}_{n}", table, [f"col_{n}"])\n'
                '    op.create_index(f"ix_last_{table}", table, ["last_col"])\n'
                '    for unused in ():\n'
                '        op.create_table("never", sa.Column("id", sa.Integer()))\n'
            )
        },
    )
    [(_, sql)] = alembic_revision_sql(versions, root=tmp_path)
    assert "UPDATE" not in sql
    assert "CREATE TABLE x (id int);" in sql
    assert 'CREATE INDEX "ix_a_1" ON "a" ("col_1");' in sql
    assert 'CREATE INDEX "ix_a_2" ON "a" ("col_2");' in sql
    assert 'CREATE INDEX "ix_b_1" ON "b" ("col_1");' in sql
    assert 'CREATE INDEX "ix_b_2" ON "b" ("col_2");' in sql
    assert 'CREATE INDEX "ix_last_b" ON "b" ("last_col");' in sql
    assert "never" not in sql


@pytest.mark.parametrize(
    "body",
    [
        'for t in {"a", "b"}:\n        op.drop_table(t)\n',
        'for a, b in [("x", "y")]:\n        op.drop_table(a)\n',
        'for t in ("a",):\n        op.drop_table(t)\n    else:\n        pass\n',
        'for t in ("a",):\n        break\n',
        'for t in get_tables():\n        op.drop_table(t)\n',
        'for t in (True,):\n        op.drop_table("a")\n',
        'for t in (1.5,):\n        op.drop_table("a")\n',
    ],
)
def test_unsupported_for_loops_fail_closed(tmp_path: Path, body: str) -> None:
    versions = _write_versions(
        tmp_path,
        {"001.py": f'revision = "001"\ndown_revision = None\ndef upgrade():\n    {body}'},
    )
    with pytest.raises(AlembicSchemaError, match=r"alembic/versions/001\.py:\d+:"):
        alembic_revision_sql(versions, root=tmp_path)


@pytest.mark.skipif(not os.environ.get("ALK_TEST_POSTGRES_DSN"), reason="ALK_TEST_POSTGRES_DSN not set")
def test_partial_index_executes_in_real_postgres(tmp_path: Path) -> None:
    import psycopg

    versions = _write_versions(
        tmp_path,
        {
            "0001_trips.py": (
                'revision = "0001"\ndown_revision = None\n'
                "def upgrade():\n"
                '    op.create_table("partial_idx_trips", sa.Column("id", sa.String(36), primary_key=True), '
                'sa.Column("user_id", sa.String(36), nullable=False), '
                'sa.Column("status", sa.String(24), nullable=False))\n'
                '    op.create_index("ix_partial_idx_one_active", "partial_idx_trips", ["user_id"], unique=True, '
                'postgresql_where=sa.text("status IN (\'queued\', \'running\')"), '
                'sqlite_where=sa.text("status IN (\'queued\', \'running\')"))\n'
            )
        },
    )
    [(_, sql)] = alembic_revision_sql(versions, root=tmp_path)
    dsn = os.environ["ALK_TEST_POSTGRES_DSN"]
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute('DROP TABLE IF EXISTS "partial_idx_trips" CASCADE')
        conn.execute(sql)
        row = conn.execute(
            "SELECT indexdef FROM pg_indexes WHERE indexname = 'ix_partial_idx_one_active'"
        ).fetchone()
    assert row is not None and "WHERE" in row[0]


def test_batch_and_inline_index_pg_kwargs_none_and_typos(tmp_path: Path) -> None:
    versions = _write_versions(
        tmp_path,
        {
            "001.py": (
                'revision = "001"\ndown_revision = None\n'
                "def upgrade():\n"
                '    with op.batch_alter_table("users") as batch_op:\n'
                '        batch_op.create_index("ix_b", ["email"], unique=True, '
                'postgresql_where=sa.text("active = true"), sqlite_where=sa.text("active = 1"))\n'
                '        batch_op.create_index("ix_none", ["email"], postgresql_where=None, '
                'postgresql_using=None, postgresql_include=None)\n'
            )
        },
    )
    [(_, sql)] = alembic_revision_sql(versions, root=tmp_path)
    assert 'CREATE UNIQUE INDEX "ix_b" ON "users" ("email") WHERE (active = true);' in sql
    assert 'CREATE INDEX "ix_none" ON "users" ("email");' in sql

    for bad_body in (
        'with op.batch_alter_table("users") as batch_op:\n        batch_op.create_index("ix", ["a"], postgresql_wher="a > 0")\n',
        'op.create_table("u", sa.Column("a", sa.Integer()), sa.Index("ix", "a", postgresql_wher="a > 0"))\n',
        'op.create_table("u", sa.Column("a", sa.Integer()), sa.Index("ix", "a", postgresql_ops={"a": "varchar_pattern_ops"}))\n',
    ):
        bad_dir = _write_versions(
            tmp_path / f"bad_{abs(hash(bad_body))}",
            {"001.py": f'revision = "001"\ndown_revision = None\ndef upgrade():\n    {bad_body}'},
        )
        with pytest.raises(AlembicSchemaError, match="unsupported"):
            alembic_revision_sql(bad_dir, root=bad_dir.parent.parent)


def test_fstring_snapshot_and_self_referential_rebind_and_loop_cap(tmp_path: Path) -> None:
    # Finding 1: f-string assignment captures value at assignment time, not later rebind
    v1 = _write_versions(
        tmp_path / "r1",
        {
            "001.py": (
                'revision = "001"\ndown_revision = None\n'
                "def upgrade():\n"
                '    name = "a"\n'
                '    idx = f"ix_{name}"\n'
                '    name = "b"\n'
                '    op.create_index(idx, "t", ["c"])\n'
                '    t = "first"\n'
                '    prefix = f"ix_{t}"\n'
                '    wrapped = op.f(f"ix_wrap_{t}")\n'
                '    pred = sa.text(f"kind = \'{t}\'")\n'
                '    for t in ("x", "y"):\n'
                '        op.create_index(f"{prefix}_{t}", t, ["c"])\n'
                '    op.create_index(wrapped, "t", ["c"], postgresql_where=pred)\n'
            )
        },
    )
    [(_, sql1)] = alembic_revision_sql(v1, root=tmp_path / "r1")
    assert 'CREATE INDEX "ix_a" ON "t" ("c");' in sql1
    assert 'CREATE INDEX "ix_first_x" ON "x" ("c");' in sql1
    assert 'CREATE INDEX "ix_first_y" ON "y" ("c");' in sql1
    assert 'CREATE INDEX "ix_wrap_first" ON "t" ("c") WHERE (kind = \'first\');' in sql1

    # Finding 3: self-referential assignment (bound, unbound, and deep nesting) never raises RecursionError
    v2 = _write_versions(
        tmp_path / "r2",
        {
            "001.py": (
                'revision = "001"\ndown_revision = None\n'
                "def upgrade():\n"
                '    for t in ("a",):\n'
                "        t = [t]\n"
                '        op.create_index("ix_self", "x", t)\n'
            )
        },
    )
    [(_, sql2)] = alembic_revision_sql(v2, root=tmp_path / "r2")
    assert 'CREATE INDEX "ix_self" ON "x" ("a");' in sql2

    v2_unbound = _write_versions(
        tmp_path / "r2_unbound",
        {
            "001.py": (
                'revision = "001"\ndown_revision = None\n'
                "def upgrade():\n"
                "    t = [t]\n"
                '    op.create_index("ix_self", "x", t)\n'
            )
        },
    )
    with pytest.raises(AlembicSchemaError):
        alembic_revision_sql(v2_unbound, root=tmp_path / "r2_unbound")

    v2_deep = _write_versions(
        tmp_path / "r2_deep",
        {
            "001.py": (
                'revision = "001"\ndown_revision = None\n'
                "def upgrade():\n"
                '    t = "a"\n'
                + "    t = [t]\n" * 60
                + '    op.create_index("ix_deep", "x", t)\n'
            )
        },
    )
    with pytest.raises(AlembicSchemaError):
        alembic_revision_sql(v2_deep, root=tmp_path / "r2_deep")

    # Finding 2: nested literal loops are capped with AlembicSchemaError
    items = ", ".join(f'"{i}"' for i in range(40))
    v3 = _write_versions(
        tmp_path / "r3",
        {
            "001.py": (
                'revision = "001"\ndown_revision = None\n'
                "def upgrade():\n"
                f"    for a in ({items}):\n"
                f"        for b in ({items}):\n"
                f"            for c in ({items}):\n"
                '                op.drop_table(f"t_{a}_{b}_{c}")\n'
            )
        },
    )
    with pytest.raises(AlembicSchemaError, match="loop iteration limit"):
        alembic_revision_sql(v3, root=tmp_path / "r3")


def test_sql_fragment_allows_quoted_tokens_and_rejects_escape_smuggling(tmp_path: Path) -> None:
    versions = _write_versions(
        tmp_path / "quoted_ok",
        {
            "001.py": (
                'revision = "001"\ndown_revision = None\n'
                "def upgrade():\n"
                '    op.create_table(\n'
                '        "notes",\n'
                '        sa.Column("a", sa.Text(), server_default=sa.text("\'a;b\'")),\n'
                '        sa.Column("b", sa.Text(), server_default=sa.text("\'a--b/*c*/\'")),\n'
                '        sa.Column("c", sa.Text(), server_default=sa.text("E\'it\\\\\'s;ok\'")),\n'
                '        sa.CheckConstraint("a <> \'x;y\'"),\n'
                "    )\n"
                '    op.create_index(\n'
                '        "ix_notes_a", "notes", ["a"],\n'
                '        postgresql_where=sa.text("a <> \'a;b\' AND \\"a\\" <> \'c--d\'"),\n'
                "    )\n"
            )
        },
    )
    [(_, sql)] = alembic_revision_sql(versions, root=tmp_path / "quoted_ok")
    assert "DEFAULT 'a;b'" in sql
    assert "DEFAULT 'a--b/*c*/'" in sql
    assert "DEFAULT E'it\\'s;ok'" in sql
    assert "CHECK (a <> 'x;y')" in sql
    assert "WHERE (a <> 'a;b' AND \"a\" <> 'c--d')" in sql

    smuggle = _write_versions(
        tmp_path / "escape_smuggle",
        {
            "001.py": (
                'revision = "001"\ndown_revision = None\n'
                "def upgrade():\n"
                '    op.create_table(\n'
                '        "t",\n'
                '        sa.Column("c", sa.Text(), server_default=sa.text("E\'a\\\\\'\'; DROP TABLE t --\'")),\n'
                "    )\n"
            )
        },
    )
    with pytest.raises(AlembicSchemaError, match="unsafe SQL token"):
        alembic_revision_sql(smuggle, root=tmp_path / "escape_smuggle")


def test_postgresql_where_non_text_expression_has_clear_error(tmp_path: Path) -> None:
    versions = _write_versions(
        tmp_path,
        {
            "001.py": (
                'revision = "001"\ndown_revision = None\n'
                "def upgrade():\n"
                '    op.create_index(\n'
                '        "ix_t", "t", ["c"],\n'
                '        postgresql_where=sa.column("deleted_at").is_(None),\n'
                "    )\n"
            )
        },
    )
    with pytest.raises(
        AlembicSchemaError,
        match=r"postgresql_where only supports sa\.text\(\.\.\.\) or a string literal",
    ):
        alembic_revision_sql(versions, root=tmp_path)


def test_portable_server_defaults_and_dialect_guards_not_flagged_as_raw_sql(
    tmp_path: Path,
) -> None:
    versions = _write_versions(
        tmp_path,
        {
            "001.py": (
                'revision = "001"\ndown_revision = None\n'
                "from alembic import op\nimport sqlalchemy as sa\n\n"
                "def upgrade():\n"
                '    op.create_table(\n'
                '        "events",\n'
                '        sa.Column("id", sa.Integer(), primary_key=True),\n'
                '        sa.Column("c1", sa.DateTime(timezone=True), server_default=sa.func.now()),\n'
                '        sa.Column("c2", sa.DateTime(timezone=True), server_default=sa.func.current_timestamp()),\n'
                '        sa.Column("c3", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP")),\n'
                '        sa.Column("c4", sa.DateTime(timezone=True), server_default=sa.text("(CURRENT_TIMESTAMP)")),\n'
                '        sa.Column("c5", sa.DateTime(timezone=True), server_default=sa.text("now()")),\n'
                "    )\n"
                '    if op.get_bind().dialect.name == "sqlite":\n'
                '        op.execute("CREATE TRIGGER sqlite_only AFTER INSERT ON events BEGIN SELECT 1; END")\n'
                '    if op.get_bind().dialect.name == "postgresql":\n'
                '        op.execute("CREATE INDEX IF NOT EXISTS ix_events_c1 ON events (c1)")\n'
            )
        },
    )
    [ddl] = alembic_revision_ddl(versions, root=tmp_path)
    assert ddl.has_unguarded_raw_sql is False
    assert "DEFAULT now()" in ddl.sql
    assert "DEFAULT CURRENT_TIMESTAMP" in ddl.sql
    assert "ix_events_c1" in ddl.sql
    assert "sqlite_only" not in ddl.sql


@pytest.mark.parametrize(
    "default_expr",
    [
        'sa.text("(datetime(\'now\'))")',
        'sa.text("0")',
        "sa.func.datetime()",
    ],
)
def test_non_portable_server_defaults_flagged_as_unguarded_raw_sql(
    tmp_path: Path, default_expr: str
) -> None:
    versions = _write_versions(
        tmp_path,
        {
            "001.py": (
                'revision = "001"\ndown_revision = None\n'
                "from alembic import op\nimport sqlalchemy as sa\n\n"
                "def upgrade():\n"
                f'    op.create_table("notes", sa.Column("v", sa.Text(), server_default={default_expr}))\n'
            )
        },
    )
    [ddl] = alembic_revision_ddl(versions, root=tmp_path)
    assert ddl.has_unguarded_raw_sql is True


def test_alembic_dialect_guarded_create_schema_adopted_and_authorization_dropped(
    tmp_path: Path,
) -> None:
    versions = _write_versions(
        tmp_path,
        {
            "0001_trips.py": (
                'revision = "0001"\ndown_revision = None\n'
                "from alembic import op\nimport sqlalchemy as sa\n\n"
                "def upgrade():\n"
                '    if op.get_bind().dialect.name == "postgresql":\n'
                '        op.execute("CREATE SCHEMA IF NOT EXISTS planner_internal")\n'
                '        op.execute("CREATE SCHEMA IF NOT EXISTS bad_auth AUTHORIZATION other_role")\n'
                '    op.create_table("trips", sa.Column("id", sa.String(), primary_key=True))\n'
            )
        },
    )
    [ddl] = alembic_revision_ddl(versions, root=tmp_path)
    assert ddl.has_unguarded_raw_sql is False
    assert "CREATE SCHEMA IF NOT EXISTS planner_internal;" in ddl.sql
    assert "bad_auth" not in ddl.sql
    assert "AUTHORIZATION" not in ddl.sql
