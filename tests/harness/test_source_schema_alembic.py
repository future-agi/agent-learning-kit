"""Unit tests for static AST Alembic-to-PostgreSQL DDL translation."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from fi.alk.harness.source_schema.alembic import AlembicSchemaError, alembic_revision_sql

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
        'name = "x"\n    op.get_bind().execute(f"UPDATE {name} SET a = 1")\n',
        'op.get_bind().execute(sa.text("CREATE TABLE t (id int)"), {"k": 1})\n',
        'op.get_bind().scalars(sa.text("SELECT 1"))\n',
        'op.create_table("t", sa.Column("v", Vector(1536)))\n',
        'op.create_index("ix_t", "t", ["c"], postgresql_where="c IS NOT NULL")\n',
        'name = "x"\n    op.execute(f"CREATE TABLE {name} (id int)")\n',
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
