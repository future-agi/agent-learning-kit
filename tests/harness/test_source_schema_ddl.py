"""Unit tests for documented_ddl_statements filtering in source_schema/ddl.py."""

from __future__ import annotations

import pytest

from fi.alk.harness.source_schema.ddl import documented_ddl_statements


@pytest.mark.parametrize(
    "stmt",
    [
        "ALTER TABLE trips ENABLE ROW LEVEL SECURITY;",
        "ALTER TABLE trips DISABLE ROW LEVEL SECURITY;",
        "ALTER TABLE trips FORCE ROW LEVEL SECURITY;",
        "ALTER TABLE trips NO FORCE ROW LEVEL SECURITY;",
        "ALTER TABLE IF EXISTS trips ENABLE ROW LEVEL SECURITY;",
        "ALTER TABLE ONLY trips FORCE ROW LEVEL SECURITY;",
        'ALTER TABLE IF EXISTS ONLY "public"."trips" ENABLE ROW LEVEL SECURITY;',
        'ALTER TABLE "weird ""table""" NO FORCE ROW LEVEL SECURITY;',
        "ALTER TABLE trips OWNER TO app_user;",
        'ALTER TABLE IF EXISTS ONLY "public"."trips" OWNER TO "postgres";',
        "ALTER TABLE trips * ENABLE ROW LEVEL SECURITY;",
        "ALTER TABLE t$1 OWNER TO x;",
        "ALTER TABLE élèves OWNER TO x;",
        "ALTER TABLE db.public.trips OWNER TO x;",
        "alter table trips enable row level security",
        "alter table trips owner to postgres",
    ],
)
def test_rls_and_owner_alter_table_statements_are_filtered(stmt: str) -> None:
    assert documented_ddl_statements(stmt) == []


@pytest.mark.parametrize(
    "stmt",
    [
        'ALTER TABLE "owner to" ADD COLUMN x int;',
        "ALTER TABLE trips ADD COLUMN c text DEFAULT 'force row level security';",
        "ALTER TABLE trips ADD COLUMN note text;",
        "CREATE TABLE trips (id int primary key);",
        "CREATE SCHEMA IF NOT EXISTS planner_internal;",
        "CREATE SCHEMA planner_internal;",
    ],
)
def test_schema_alter_table_and_create_statements_are_kept(stmt: str) -> None:
    out = documented_ddl_statements(stmt)
    assert len(out) == 1
    assert out[0].strip() == stmt


@pytest.mark.parametrize(
    "stmt",
    [
        "CREATE SCHEMA IF NOT EXISTS planner_internal AUTHORIZATION app_user;",
        "CREATE SCHEMA AUTHORIZATION app_user;",
        "CREATE SCHEMA public;",
        "CREATE SCHEMA IF NOT EXISTS information_schema;",
        "CREATE SCHEMA IF NOT EXISTS pg_temp_1;",
        "CREATE SCHEMA IF NOT EXISTS alk_w0;",
        'CREATE SCHEMA "QuotedSchema";',
        "CREATE SCHEMA s CREATE TABLE t (id int);",
        "CREATE SCHEMA authorization;",
        "CREATE SCHEMA default;",
        "CREATE SCHEMA user;",
        "CREATE SCHEMA IF NOT EXISTS select;",
        "CREATE SCHEMA current_user;",
        "CREATE SCHEMA k\u212aelvin;",
    ],
)
def test_unsafe_create_schema_statements_are_filtered(stmt: str) -> None:
    assert documented_ddl_statements(stmt) == []
