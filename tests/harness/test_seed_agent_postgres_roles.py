"""Unit and Postgres integration tests for builder-side agent PostgreSQL role seeding."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fi.alk.harness import bundle_author_v2 as author
from fi.alk.harness import process_runtime
from fi.alk.harness.agent_postgres_roles import (
    agent_postgres_roles_ddl,
    discover_agent_postgres_roles,
    find_role_definition_sql_files,
    sql_created_roles,
    unseedable_role_reason,
)
from fi.alk.harness.bundle_sql import bundle_statements


class TestRoleDiscovery:
    def test_discovers_static_set_local_and_session_roles(self, tmp_path: Path) -> None:
        (tmp_path / "agent").mkdir()
        (tmp_path / "agent" / "db.py").write_text(
            'def query(cur):\n'
            '    cur.execute("SET LOCAL ROLE analyst_ro")\n'
            '    cur.execute(\'SET SESSION ROLE "MixedCaseRole"\')\n'
            '    cur.execute("SET ROLE \'reader_role\'")\n',
            encoding="utf-8",
        )
        (tmp_path / "agent" / "client.ts").write_text(
            'await client.query("SET LOCAL ROLE ts_reader");\n',
            encoding="utf-8",
        )
        (tmp_path / "db").mkdir()
        (tmp_path / "db" / "queries.sql").write_text(
            "SET ROLE sql_viewer;\nSELECT 1;\n",
            encoding="utf-8",
        )

        discovery = discover_agent_postgres_roles(tmp_path)
        assert discovery.unseedable == ()
        assert discovery.roles == (
            "MixedCaseRole",
            "analyst_ro",
            "reader_role",
            "sql_viewer",
            "ts_reader",
        )
        assert discovery.sources is not None
        assert discovery.sources["analyst_ro"] == ("agent/db.py",)

    def test_ignores_reset_none_default_placeholders_comments_and_tests(self, tmp_path: Path) -> None:
        (tmp_path / "agent").mkdir()
        (tmp_path / "agent" / "db.py").write_text(
            '"""Module docstring mentioning SET LOCAL ROLE docstring_role."""\n'
            "# comment: SET LOCAL ROLE comment_role\n"
            "def run(cur, role):\n"
            '    cur.execute("SET ROLE NONE")\n'
            '    cur.execute("SET LOCAL ROLE DEFAULT")\n'
            '    cur.execute("RESET ROLE")\n'
            '    cur.execute("SET LOCAL ROLE %s", (role,))\n'
            '    cur.execute("SET LOCAL ROLE $1")\n'
            '    cur.execute(f"SET LOCAL ROLE {role}")\n',
            encoding="utf-8",
        )
        (tmp_path / "tests").mkdir()
        (tmp_path / "tests" / "test_db.py").write_text(
            'SQL = "SET LOCAL ROLE test_only_role"\n',
            encoding="utf-8",
        )

        discovery = discover_agent_postgres_roles(tmp_path)
        assert discovery.roles == ()
        assert discovery.unseedable == ()

    def test_flags_unseedable_roles(self, tmp_path: Path) -> None:
        (tmp_path / "agent").mkdir()
        (tmp_path / "agent" / "db.py").write_text(
            'A = "SET LOCAL ROLE postgres"\n'
            'B = "SET LOCAL ROLE pg_read_all_data"\n'
            'C = "SET LOCAL ROLE alk_migrator"\n'
            'D = "SET LOCAL ROLE alk_w0"\n'
            'E = \'SET LOCAL ROLE "bad space"\'\n',
            encoding="utf-8",
        )

        discovery = discover_agent_postgres_roles(tmp_path)
        assert discovery.roles == ()
        flagged = {role for role, _rel, _reason in discovery.unseedable}
        assert flagged == {"postgres", "pg_read_all_data", "alk_migrator", "alk_w0", "bad space"}


class TestOmittedRolesSqlInclusion:
    def test_source_schema_paths_includes_omitted_roles_file_in_order(self, tmp_path: Path) -> None:
        (tmp_path / "agent").mkdir()
        (tmp_path / "agent" / "db.py").write_text(
            'def q(cur):\n    cur.execute("SET LOCAL ROLE analyst_ro")\n',
            encoding="utf-8",
        )
        (tmp_path / "db").mkdir()
        (tmp_path / "db" / "00_schema.sql").write_text(
            "CREATE TABLE orgs (id integer PRIMARY KEY);\n",
            encoding="utf-8",
        )
        (tmp_path / "db" / "01_roles.sql").write_text(
            "CREATE SCHEMA analytics;\n"
            "CREATE VIEW analytics.orgs AS SELECT * FROM public.orgs;\n"
            "DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'analyst_ro') "
            "THEN CREATE ROLE analyst_ro NOLOGIN; END IF; END $$;\n"
            "GRANT USAGE ON SCHEMA analytics TO analyst_ro;\n"
            "GRANT SELECT ON ALL TABLES IN SCHEMA analytics TO analyst_ro;\n",
            encoding="utf-8",
        )
        contract = {
            "data_store": {
                "kind": "postgres",
                "schema_from": "db/00_schema.sql",
            }
        }

        paths = author._source_schema_paths(tmp_path, contract=contract)
        rels = [p.relative_to(tmp_path.resolve()).as_posix() for p in paths]
        assert rels == ["db/00_schema.sql", "db/01_roles.sql"]

    def test_source_schema_paths_unchanged_without_set_role(self, tmp_path: Path) -> None:
        (tmp_path / "agent").mkdir()
        (tmp_path / "agent" / "db.py").write_text(
            'def q(cur):\n    cur.execute("SELECT 1")\n',
            encoding="utf-8",
        )
        (tmp_path / "db").mkdir()
        (tmp_path / "db" / "00_schema.sql").write_text(
            "CREATE TABLE orgs (id integer PRIMARY KEY);\n",
            encoding="utf-8",
        )
        (tmp_path / "db" / "01_roles.sql").write_text(
            "CREATE ROLE unused_role NOLOGIN;\n",
            encoding="utf-8",
        )
        contract = {
            "data_store": {
                "kind": "postgres",
                "schema_from": "db/00_schema.sql",
            }
        }

        paths = author._source_schema_paths(tmp_path, contract=contract)
        rels = [p.relative_to(tmp_path.resolve()).as_posix() for p in paths]
        assert rels == ["db/00_schema.sql"]

    def test_generic_seed_artifacts_does_not_duplicate_role_from_sql_file(self, tmp_path: Path) -> None:
        source = tmp_path / "repo"
        authoring = tmp_path / "authoring"
        staging = tmp_path / "staging"
        (source / "agent").mkdir(parents=True)
        (source / "db").mkdir(parents=True)
        (authoring / "generic-harness").mkdir(parents=True)
        (staging / "seed").mkdir(parents=True)

        (source / "agent" / "db.py").write_text(
            'def q(cur):\n    cur.execute("SET LOCAL ROLE analyst_ro")\n',
            encoding="utf-8",
        )
        (source / "db" / "00_schema.sql").write_text(
            "CREATE TABLE orgs (id integer PRIMARY KEY);\n",
            encoding="utf-8",
        )
        (source / "db" / "01_roles.sql").write_text(
            "CREATE ROLE analyst_ro NOLOGIN;\nGRANT SELECT ON public.orgs TO analyst_ro;\n",
            encoding="utf-8",
        )
        (authoring / "generic-harness" / "world-ir.json").write_text(
            json.dumps({"tables": {"orgs": []}}),
            encoding="utf-8",
        )
        contract = {"data_store": {"kind": "postgres", "schema_from": "db/00_schema.sql"}}

        migrations, _seeds, adopted = author._generic_postgres_seed_artifacts(
            authoring,
            staging,
            source=source,
            contract=contract,
            prefix="-- prefix\n",
            required_roles=("analyst_ro",),
        )
        assert migrations == ["seed/source-schema.sql"]
        assert "source/db/01_roles.sql" in adopted
        rendered = (staging / "seed" / "source-schema.sql").read_text(encoding="utf-8")
        assert "CREATE ROLE analyst_ro NOLOGIN;" in rendered
        assert 'CREATE ROLE "analyst_ro" NOLOGIN;' not in rendered


class TestSyntheticRoleSeeding:
    def test_generic_seed_artifacts_seeds_missing_role_without_roles_file(self, tmp_path: Path) -> None:
        source = tmp_path / "repo"
        authoring = tmp_path / "authoring"
        staging = tmp_path / "staging"
        (source / "agent").mkdir(parents=True)
        (source / "db").mkdir(parents=True)
        (authoring / "generic-harness").mkdir(parents=True)
        (staging / "seed").mkdir(parents=True)

        (source / "agent" / "db.py").write_text(
            'def q(cur):\n'
            '    cur.execute("SET LOCAL ROLE analyst_ro")\n'
            '    cur.execute("SET LOCAL ROLE analyst_rw")\n',
            encoding="utf-8",
        )
        (source / "db" / "00_schema.sql").write_text(
            "CREATE TABLE orgs (id integer PRIMARY KEY);\n"
            "CREATE SCHEMA analytics;\n"
            "CREATE VIEW analytics.orgs AS SELECT id FROM public.orgs;\n",
            encoding="utf-8",
        )
        (authoring / "generic-harness" / "world-ir.json").write_text(
            json.dumps({"tables": {"orgs": []}}),
            encoding="utf-8",
        )
        contract = {"data_store": {"kind": "postgres", "schema_from": "db/00_schema.sql"}}

        migrations, _seeds, _adopted = author._generic_postgres_seed_artifacts(
            authoring,
            staging,
            source=source,
            contract=contract,
            prefix="-- prefix\n",
            required_roles=("analyst_ro", "analyst_rw"),
        )
        assert migrations == ["seed/source-schema.sql"]
        rendered = (staging / "seed" / "source-schema.sql").read_text(encoding="utf-8")
        assert 'CREATE ROLE "analyst_ro" NOLOGIN;' in rendered
        assert 'CREATE ROLE "analyst_rw" NOLOGIN;' in rendered
        assert "harness_seed_sentinel" in rendered
        assert "\\_alk\\_%" in rendered

    def test_generated_ddl_parses_cleanly_through_bundle_statements(self) -> None:
        ddl = agent_postgres_roles_ddl(["analyst_ro", "analyst_rw"])
        stmts = list(bundle_statements(ddl))
        assert len(stmts) == 2
        assert all(kind == "sql" for kind, _stmt, _data, _line in stmts)
        assert sql_created_roles(ddl) == {"analyst_ro", "analyst_rw"}


class TestRefuseUnseedableBeforeSealing:
    def test_unseedable_role_reason_rejects_reserved_and_harness_roles(self) -> None:
        assert unseedable_role_reason("postgres") is not None
        assert unseedable_role_reason("pg_monitor") is not None
        assert unseedable_role_reason("alk_migrator") is not None
        assert unseedable_role_reason("alk_w0") is not None
        assert unseedable_role_reason("bad;role") is not None
        assert unseedable_role_reason("analyst_ro") is None

    def test_agent_postgres_roles_ddl_rejects_unseedable_role(self) -> None:
        with pytest.raises(ValueError, match="agent_postgres_role_unseedable"):
            agent_postgres_roles_ddl(["pg_monitor"])

    def test_generic_seed_artifacts_refuses_when_no_schema_exists_for_missing_role(
        self, tmp_path: Path
    ) -> None:
        source = tmp_path / "repo"
        authoring = tmp_path / "authoring"
        staging = tmp_path / "staging"
        source.mkdir()
        (authoring / "generic-harness").mkdir(parents=True)
        (staging / "seed").mkdir(parents=True)
        (authoring / "generic-harness" / "provided-source-schema.sql").write_text(
            "", encoding="utf-8"
        )
        (authoring / "generic-harness" / "world-ir.json").write_text(
            json.dumps({"tables": {}}), encoding="utf-8"
        )
        contract = {"data_store": {"kind": "postgres"}}

        with pytest.raises(author.BundleAuthorError, match="agent_postgres_role_unseedable"):
            author._generic_postgres_seed_artifacts(
                authoring,
                staging,
                source=source,
                contract=contract,
                prefix="",
                allow_harness_owned_schema=True,
                required_roles=("analyst_ro",),
            )

    def test_find_role_definition_sql_files_skips_already_included(self, tmp_path: Path) -> None:
        (tmp_path / "db").mkdir()
        first = tmp_path / "db" / "01_roles.sql"
        first.write_text("CREATE ROLE analyst_ro NOLOGIN;\n", encoding="utf-8")
        assert find_role_definition_sql_files(tmp_path, ["analyst_ro"], already_included=[first]) == []
        assert find_role_definition_sql_files(tmp_path, ["analyst_ro"]) == [first]


def test_seeded_role_works_end_to_end_on_real_postgres(tmp_path: Path) -> None:
    """Verify generated DDL passes seed_store_safely and grants SET ROLE to alk_w0 on real Postgres 16+."""
    psycopg = pytest.importorskip("psycopg")
    from tests.harness.test_agent_postgres_roles import (
        _drop_db,
        _drop_roles_everywhere,
        _exec_pg,
        _pg_creds,
        _pick_free_port,
        _run_seed_against_real_pg,
    )
    import os
    import shutil
    import subprocess
    import uuid

    env_url = (
        os.environ.get("ALK_TEST_POSTGRES_URL", "").strip()
        or os.environ.get("ALK_TEST_POSTGRES_DSN", "").strip()
    )
    pg_proc_dir: Path | None = None
    pg_ctl_bin: str | None = None
    if env_url:
        pg_url = env_url
    else:
        initdb = shutil.which("initdb") or "/opt/homebrew/bin/initdb"
        pg_ctl = shutil.which("pg_ctl") or "/opt/homebrew/bin/pg_ctl"
        postgres_bin = shutil.which("postgres") or str(Path(initdb).resolve().parent / "postgres")
        if not (Path(initdb).exists() and Path(pg_ctl).exists() and Path(postgres_bin).exists()):
            pytest.skip("No local PostgreSQL binaries or ALK_TEST_POSTGRES_URL")
        pg_proc_dir = tmp_path / "pg_cluster"
        pg_ctl_bin = pg_ctl
        port = _pick_free_port()
        subprocess.run(
            [initdb, "-D", str(pg_proc_dir), "-U", "postgres", "-A", "trust", "--no-locale", "-E", "UTF8"],
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            [pg_ctl, "-D", str(pg_proc_dir), "-o", f"-p {port} -k {pg_proc_dir}", "-l", str(pg_proc_dir / "pg.log"), "start"],
            check=True,
            capture_output=True,
            text=True,
        )
        pg_url = f"postgresql://postgres@127.0.0.1:{port}/postgres"

    role_name = f"seeded_ro_{uuid.uuid4().hex[:6]}"
    baseline_db = ""
    world_db = f"w_seeded_{uuid.uuid4().hex[:6]}"
    try:
        version_rows = _exec_pg(pg_url, "SELECT current_setting('server_version_num')::int", read_only=True)
        if not version_rows or int(version_rows[0][0]) < 160000:
            pytest.skip("PostgreSQL 16+ required for CREATEROLE seed tests")

        schema_sql = (
            "CREATE TABLE IF NOT EXISTS public.harness_seed_sentinel (id text PRIMARY KEY);\n"
            "INSERT INTO public.harness_seed_sentinel(id) VALUES ('ready') ON CONFLICT DO NOTHING;\n"
            "CREATE TABLE public.orgs (id integer PRIMARY KEY, name text NOT NULL);\n"
            "INSERT INTO public.orgs (id, name) VALUES (1, 'Acme');\n"
            "CREATE SCHEMA analytics;\n"
            "CREATE VIEW analytics.orgs AS SELECT id, name FROM public.orgs;\n"
        ) + agent_postgres_roles_ddl([role_name])

        baseline_db, declared_roles = _run_seed_against_real_pg(
            pg_url, tmp_path, schema_sql, keep_db=True
        )
        assert role_name in declared_roles

        host, port, creds = _pg_creds(pg_url)
        process_runtime._grant_world_role_group(
            port=port,
            credentials=creds,
            baseline_db=baseline_db,
            sql_runner=process_runtime.default_sql_runner,
            process_name="world-db",
            door=False,
        )
        _exec_pg(
            pg_url,
            f'ALTER DATABASE "{baseline_db}" WITH IS_TEMPLATE true ALLOW_CONNECTIONS false',
        )
        w_role = process_runtime.world_role(creds, 0)
        process_runtime._reset_template_database(
            host=host,
            port=port,
            credentials=creds,
            template_db=baseline_db,
            world_db=world_db,
            sql_runner=process_runtime.default_sql_runner,
            process_name="world-db",
            isolate=True,
            role=w_role,
            declared_roles=declared_roles,
        )

        with psycopg.connect(
            host=host,
            port=port,
            user=w_role.username,
            password=w_role.password,
            dbname=world_db,
            autocommit=False,
        ) as conn:
            with conn.cursor() as cur:
                cur.execute("SET TRANSACTION READ ONLY")
                cur.execute(f'SET LOCAL ROLE "{role_name}"')
                cur.execute("SET LOCAL search_path = analytics")
                cur.execute("SELECT count(*) FROM orgs")
                assert cur.fetchone() == (1,)
            conn.rollback()
    finally:
        if world_db:
            _drop_db(pg_url, world_db)
        if baseline_db:
            _drop_db(pg_url, baseline_db)
        _drop_roles_everywhere(pg_url, role_name)
        if pg_proc_dir is not None and pg_ctl_bin is not None:
            subprocess.run(
                [pg_ctl_bin, "-D", str(pg_proc_dir), "-m", "immediate", "stop"],
                capture_output=True,
            )
