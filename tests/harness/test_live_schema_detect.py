"""Unit tests for live schema migration tool detection, ordering, and containment."""

from __future__ import annotations

import json
import os
from pathlib import Path

from fi.alk.harness.source_schema import live
from fi.alk.harness.source_schema.live import (
    _TOOL_ARGV,
    MigrationTool,
    detect,
    source_digest,
)


def test_detect_alembic_valid_and_reads(tmp_path: Path) -> None:
    (tmp_path / "alembic.ini").write_text(
        "[alembic]\nscript_location = %(here)s/alembic\n", encoding="utf-8"
    )
    versions = tmp_path / "alembic" / "versions"
    versions.mkdir(parents=True)
    (versions / "001_init.py").write_text("# migration\n", encoding="utf-8")

    plans = detect(tmp_path, None)
    assert len(plans) == 1
    plan = plans[0]
    assert plan.tool is MigrationTool.ALEMBIC
    assert plan.cwd == "."
    assert plan.argv == _TOOL_ARGV[MigrationTool.ALEMBIC]
    assert plan.runs_repo_code is True
    assert "alembic.ini" in plan.reads
    assert "alembic/versions/001_init.py" in plan.reads


def test_detect_django(tmp_path: Path) -> None:
    (tmp_path / "manage.py").write_text("#!/usr/bin/env python\n", encoding="utf-8")
    mig = tmp_path / "orders" / "migrations"
    mig.mkdir(parents=True)
    (mig / "0001_initial.py").write_text("# initial\n", encoding="utf-8")

    plans = detect(tmp_path, None)
    assert [p.tool for p in plans] == [MigrationTool.DJANGO]
    assert plans[0].argv == _TOOL_ARGV[MigrationTool.DJANGO]
    assert plans[0].runs_repo_code is True
    assert "orders/migrations/0001_initial.py" in plans[0].reads


def test_detect_prisma_sql_only_postgres_and_sorted_dirs(tmp_path: Path) -> None:
    prisma = tmp_path / "prisma"
    (prisma / "migrations" / "20240202_add_orders").mkdir(parents=True)
    (prisma / "migrations" / "20240101_init").mkdir(parents=True)
    (prisma / "schema.prisma").write_text(
        'datasource db {\n  provider = "postgresql"\n  url = env("DATABASE_URL")\n}\n',
        encoding="utf-8",
    )
    (prisma / "migrations" / "20240202_add_orders" / "migration.sql").write_text(
        "CREATE TABLE orders (id int);\n", encoding="utf-8"
    )
    (prisma / "migrations" / "20240101_init" / "migration.sql").write_text(
        "CREATE TABLE users (id int);\n", encoding="utf-8"
    )

    plans = detect(tmp_path, None)
    assert [p.tool for p in plans] == [MigrationTool.PRISMA_SQL]
    plan = plans[0]
    assert plan.argv is None
    assert plan.runs_repo_code is False
    assert plan.sql_files == (
        "prisma/migrations/20240101_init/migration.sql",
        "prisma/migrations/20240202_add_orders/migration.sql",
    )

    # Non-postgres Prisma schema must not match.
    (prisma / "schema.prisma").write_text(
        'datasource db {\n  provider = "sqlite"\n  url = "file:./dev.db"\n}\n',
        encoding="utf-8",
    )
    assert detect(tmp_path, None) == []


def test_detect_drizzle_sql_follows_journal_order(tmp_path: Path) -> None:
    (tmp_path / "drizzle.config.ts").write_text(
        "export default { out: './db/drizzle', dialect: 'postgresql' };\n",
        encoding="utf-8",
    )
    meta = tmp_path / "db" / "drizzle" / "meta"
    meta.mkdir(parents=True)
    # Intentionally non-alphabetical journal order to prove journal drives ordering.
    (meta / "_journal.json").write_text(
        json.dumps(
            {
                "entries": [
                    {"idx": 0, "tag": "zeta_first"},
                    {"idx": 1, "tag": "alpha_second"},
                ]
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "db" / "drizzle" / "zeta_first.sql").write_text(
        "CREATE TABLE a (id int);\n", encoding="utf-8"
    )
    (tmp_path / "db" / "drizzle" / "alpha_second.sql").write_text(
        "CREATE TABLE b (id int);\n", encoding="utf-8"
    )

    plans = detect(tmp_path, None)
    assert [p.tool for p in plans] == [MigrationTool.DRIZZLE_SQL]
    assert plans[0].argv is None
    assert plans[0].runs_repo_code is False
    assert plans[0].sql_files == (
        "db/drizzle/zeta_first.sql",
        "db/drizzle/alpha_second.sql",
    )


def test_detect_drizzle_preserves_dot_prefixed_out_directory(tmp_path: Path) -> None:
    (tmp_path / "drizzle.config.ts").write_text(
        "export default { out: './.drizzle', dialect: 'postgresql' };\n",
        encoding="utf-8",
    )
    meta = tmp_path / ".drizzle" / "meta"
    meta.mkdir(parents=True)
    (meta / "_journal.json").write_text(
        json.dumps({"entries": [{"idx": 0, "tag": "0000_init"}]}),
        encoding="utf-8",
    )
    (tmp_path / ".drizzle" / "0000_init.sql").write_text(
        "CREATE TABLE items (id int);\n", encoding="utf-8"
    )
    plans = detect(tmp_path, None)
    assert [p.tool for p in plans] == [MigrationTool.DRIZZLE_SQL]
    assert plans[0].sql_files == (".drizzle/0000_init.sql",)


def test_detect_knex_sequelize_typeorm(tmp_path: Path) -> None:
    # Knex
    knex_dir = tmp_path / "knex_repo"
    knex_dir.mkdir()
    (knex_dir / "knexfile.cjs").write_text("module.exports = {};\n", encoding="utf-8")
    knex_plans = detect(knex_dir, None)
    assert [p.tool for p in knex_plans] == [MigrationTool.KNEX]
    assert knex_plans[0].argv == _TOOL_ARGV[MigrationTool.KNEX]

    # Sequelize
    seq_dir = tmp_path / "seq_repo"
    (seq_dir / "migrations").mkdir(parents=True)
    (seq_dir / "package.json").write_text(
        json.dumps({"devDependencies": {"sequelize-cli": "^6.6.0"}}),
        encoding="utf-8",
    )
    (seq_dir / "migrations" / "20240101-create-users.js").write_text(
        "module.exports = {};\n", encoding="utf-8"
    )
    seq_plans = detect(seq_dir, None)
    assert [p.tool for p in seq_plans] == [MigrationTool.SEQUELIZE]
    assert seq_plans[0].argv == _TOOL_ARGV[MigrationTool.SEQUELIZE]

    # TypeORM (exactly one data-source.ts)
    to_dir = tmp_path / "typeorm_repo"
    (to_dir / "src").mkdir(parents=True)
    (to_dir / "package.json").write_text(
        json.dumps({"dependencies": {"typeorm": "^0.3.20"}}),
        encoding="utf-8",
    )
    (to_dir / "src" / "data-source.ts").write_text("export {};\n", encoding="utf-8")
    to_plans = detect(to_dir, None)
    assert [p.tool for p in to_plans] == [MigrationTool.TYPEORM]
    assert to_plans[0].argv == (
        *_TOOL_ARGV[MigrationTool.TYPEORM],
        "src/data-source.ts",
    )

    # Ambiguous TypeORM (two data-source files) must NOT be detected.
    (to_dir / "data-source.js").write_text("module.exports = {};\n", encoding="utf-8")
    assert detect(to_dir, None) == []


def test_detect_numbered_sql_natural_sort_and_down_stripping(tmp_path: Path) -> None:
    mig = tmp_path / "db" / "migrations"
    mig.mkdir(parents=True)
    for name in (
        "10_orders.sql",
        "2_users.sql",
        "1_init.sql",
        "2_users.down.sql",
        "3_items_down.sql",
        "down.sql",
        "U004__undo.sql",
        "README.md",
    ):
        (mig / name).write_text("SELECT 1;\n", encoding="utf-8")

    plans = detect(tmp_path, None)
    assert [p.tool for p in plans] == [MigrationTool.NUMBERED_SQL]
    assert plans[0].argv is None
    assert plans[0].runs_repo_code is False
    assert plans[0].sql_files == (
        "db/migrations/1_init.sql",
        "db/migrations/2_users.sql",
        "db/migrations/10_orders.sql",
    )


def test_detect_boot_fallback_only_when_no_other_tool_and_db_url_declared(
    tmp_path: Path,
) -> None:
    (tmp_path / "app.py").write_text("print('hi')\n", encoding="utf-8")
    contract_with_db = {
        "runtime": {
            "required_environment": {"agent": ["POSTGRES_URL", "OPENAI_API_KEY"]}
        }
    }
    plans = detect(tmp_path, contract_with_db)
    assert [p.tool for p in plans] == [MigrationTool.BOOT]
    assert plans[0].runs_repo_code is True
    assert plans[0].argv is None

    # No DB URL var -> no BOOT plan.
    assert (
        detect(
            tmp_path,
            {"runtime": {"required_environment": {"agent": ["OPENAI_API_KEY"]}}},
        )
        == []
    )

    # Once a concrete migration tool exists, BOOT is NOT emitted.
    mig = tmp_path / "migrations"
    mig.mkdir()
    (mig / "001_init.sql").write_text("CREATE TABLE t (id int);\n", encoding="utf-8")
    plans_with_sql = detect(tmp_path, contract_with_db)
    assert [p.tool for p in plans_with_sql] == [MigrationTool.NUMBERED_SQL]


def test_detect_order_when_several_apply_and_argv_is_closed(tmp_path: Path) -> None:
    (tmp_path / "alembic.ini").write_text(
        "[alembic]\nscript_location = alembic\n", encoding="utf-8"
    )
    (tmp_path / "alembic").mkdir()
    (tmp_path / "prisma" / "migrations" / "001_init").mkdir(parents=True)
    (tmp_path / "prisma" / "schema.prisma").write_text(
        'datasource db { provider = "postgresql" }\n', encoding="utf-8"
    )
    (tmp_path / "prisma" / "migrations" / "001_init" / "migration.sql").write_text(
        "CREATE TABLE a (id int);\n", encoding="utf-8"
    )
    (tmp_path / "knexfile.js").write_text("module.exports = {};\n", encoding="utf-8")
    (tmp_path / "migrations").mkdir()
    (tmp_path / "migrations" / "001_init.sql").write_text(
        "CREATE TABLE b (id int);\n", encoding="utf-8"
    )

    plans = detect(tmp_path, None)
    assert [p.tool for p in plans] == [
        MigrationTool.ALEMBIC,
        MigrationTool.PRISMA_SQL,
        MigrationTool.KNEX,
        MigrationTool.NUMBERED_SQL,
    ]
    for plan in plans:
        if plan.argv is not None:
            expected_prefix = _TOOL_ARGV[plan.tool]
            assert plan.argv[: len(expected_prefix)] == expected_prefix


def test_detect_refuses_traversal_and_symlinks(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "001_evil.sql").write_text(
        "CREATE TABLE evil (id int);\n", encoding="utf-8"
    )

    # 1. Alembic script_location traversal
    repo1 = tmp_path / "repo1"
    repo1.mkdir()
    (repo1 / "alembic.ini").write_text(
        "[alembic]\nscript_location = ../outside\n", encoding="utf-8"
    )
    assert detect(repo1, None) == []

    # 2. Alembic symlinked script_location
    repo2 = tmp_path / "repo2"
    repo2.mkdir()
    os.symlink(outside, repo2 / "alembic")
    (repo2 / "alembic.ini").write_text(
        "[alembic]\nscript_location = alembic\n", encoding="utf-8"
    )
    assert detect(repo2, None) == []

    # 3. Drizzle journal traversal & symlink
    repo3 = tmp_path / "repo3"
    (repo3 / "drizzle" / "meta").mkdir(parents=True)
    (repo3 / "drizzle.config.ts").write_text(
        "export default { out: '../outside' };\n", encoding="utf-8"
    )
    assert detect(repo3, None) == []

    (repo3 / "drizzle.config.ts").write_text(
        "export default { out: 'drizzle' };\n", encoding="utf-8"
    )
    (repo3 / "drizzle" / "meta" / "_journal.json").write_text(
        json.dumps({"entries": [{"tag": "../../outside/001_evil"}]}),
        encoding="utf-8",
    )
    assert detect(repo3, None) == []

    # 4. Numbered SQL symlinked file and symlinked dir
    repo4 = tmp_path / "repo4"
    (repo4 / "migrations").mkdir(parents=True)
    os.symlink(outside / "001_evil.sql", repo4 / "migrations" / "001_evil.sql")
    assert detect(repo4, None) == []

    repo5 = tmp_path / "repo5"
    repo5.mkdir()
    os.symlink(outside, repo5 / "migrations")
    assert detect(repo5, None) == []

    # 5. Prisma symlinked migration.sql
    repo6 = tmp_path / "repo6"
    (repo6 / "prisma" / "migrations" / "001_init").mkdir(parents=True)
    (repo6 / "prisma" / "schema.prisma").write_text(
        'datasource db { provider = "postgresql" }\n', encoding="utf-8"
    )
    os.symlink(
        outside / "001_evil.sql",
        repo6 / "prisma" / "migrations" / "001_init" / "migration.sql",
    )
    assert detect(repo6, None) == []


def test_source_digest_changes_on_file_edit_and_is_path_independent(
    tmp_path: Path,
) -> None:
    for name in ("a", "b"):
        root = tmp_path / name
        (root / "migrations").mkdir(parents=True)
        (root / "migrations" / "001_init.sql").write_text(
            "CREATE TABLE items (id serial PRIMARY KEY);\n", encoding="utf-8"
        )
    plan_a = detect(tmp_path / "a", None)[0]
    plan_b = detect(tmp_path / "b", None)[0]
    digest_a = source_digest(tmp_path / "a", plan_a)
    digest_b = source_digest(tmp_path / "b", plan_b)
    assert digest_a.startswith("sha256:")
    assert digest_a == digest_b

    (tmp_path / "b" / "migrations" / "001_init.sql").write_text(
        "CREATE TABLE items (id serial PRIMARY KEY, label text);\n", encoding="utf-8"
    )
    assert source_digest(tmp_path / "b", plan_b) != digest_a
    assert live.DB_URL_NAME.match("DATABASE_URL")
    assert live.DB_URL_NAME.match("POSTGRESQL_DSN")
    assert live.DB_URL_NAME.match("pg_uri")
    assert not live.DB_URL_NAME.match("OPENAI_API_KEY")
