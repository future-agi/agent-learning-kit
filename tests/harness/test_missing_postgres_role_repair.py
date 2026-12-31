"""A role the agent switches to and the world database never creates is found from the agent's own failed call."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from fi.alk.harness import bundle_author_v2 as author
from fi.alk.harness import chat_call_runner, cli, failure_record
from fi.alk.harness.authoring_runtime_validation import (
    RuntimeValidationError,
    validate_and_repair,
)
from fi.alk.harness.chat_readiness import (
    MISSING_POSTGRES_ROLE,
    missing_postgres_role,
    missing_postgres_role_message,
    probe_chat_workflow,
)
from fi.alk.harness.contract import AgentContract, Runtime, RuntimeInterface
from fi.alk.harness.diagnostics import HarnessDiagnostic
from fi.alk.harness.job import HarnessJob, HarnessStage
from fi.alk.harness.world.runtime import Call

MISSING = 'role "analyst_ro" does not exist'
SCHEMA = "CREATE TABLE orgs (id integer PRIMARY KEY);\n"


def _call(**fields) -> Call:
    return Call(name="run_query", arguments={"sql": "SELECT 1"}, **fields)


@pytest.mark.parametrize(
    "fields",
    [
        dict(ok=False, error=MISSING),
        dict(ok=False, error=f"psycopg.errors.InvalidParameterValue: {MISSING}"),
        dict(ok=False, error=f"ERROR: {MISSING} (SQLSTATE 22023)"),
        dict(ok=False, result=f"error: {MISSING}\n"),
        dict(ok=False, result={"error": MISSING, "pgcode": "22023"}),
        # The tool caught the error and answered with its own error payload.
        dict(ok=True, result={"ok": False, "error": MISSING}),
        dict(ok=True, result={"status": "error", "message": MISSING}),
    ],
)
def test_a_failed_call_names_the_role_the_database_does_not_have(fields):
    assert missing_postgres_role([_call(ok=True, result={"rows": []}), _call(**fields)]) == "analyst_ro"


@pytest.mark.parametrize(
    "call",
    [
        # Text the agent never ran: a prompt, a denylist, a comment or a fixture mentioning SET ROLE.
        Call(name="run_query", arguments={"sql": "SET ROLE admin"}, ok=True, result={"rows": []}),
        Call(name="run_query", arguments={"note": MISSING}, ok=True, result={"rows": [[MISSING]]}),
        _call(ok=True, result={"answer": f"Do not SET ROLE admin. {MISSING}"}),
        _call(ok=True, result=MISSING),
        _call(ok=False, error="Never run SET ROLE postgres"),
        _call(ok=False, error=f"The {MISSING} in this workspace"),
        # Another PostgreSQL failure that happens to use the same words.
        _call(ok=False, error=f"ERROR: {MISSING} (SQLSTATE 42704)"),
        _call(ok=False, result={"error": MISSING, "pgcode": "42704"}),
        # The world's own tool said no.
        _call(ok=False, refused=True, refusal_code="world_rule", error=MISSING),
    ],
)
def test_text_that_is_not_the_agents_own_missing_role_failure_names_nothing(call):
    assert missing_postgres_role([call]) is None


def _probe(tmp_path, monkeypatch, calls):
    class Runner:
        def __init__(self, _artifacts, _context):
            self._contract = None
            self.received = []

        async def run(self, _scenario, _runtime):
            return SimpleNamespace(calls=tuple(calls), turns=1)

    monkeypatch.setattr(chat_call_runner, "HostedChatCallRunner", Runner)
    bundle = tmp_path / "bundle"
    (bundle / "scenarios" / "private").mkdir(parents=True)
    (bundle / "contract.json").write_text(
        AgentContract(
            runtime=Runtime(
                language="python",
                command=["python", "app.py"],
                interface=RuntimeInterface(kind="http", path="/chat", port=8080),
            )
        ).model_dump_json()
    )
    (bundle / "scenarios" / "private" / "scenario.json").write_text(
        json.dumps({"scenario_key": "private", "name": "private", "instruction": "Count the orgs"})
    )
    return probe_chat_workflow(
        job=SimpleNamespace(metadata={}, require_tool_workflow=True),
        source=tmp_path,
        bundle=bundle,
        authoring=tmp_path,
        work_directory=tmp_path,
        runtime=SimpleNamespace(
            metadata={"observation_mode": "native"},
            world_index=0,
            endpoints={"target_http": SimpleNamespace(address="http://x", protocol="http")},
        ),
        scenario=SimpleNamespace(scenario_key="private", scenario_id="private-id"),
        candidate_hash="candidate",
        bundle_digest="bundle",
        secret_values={},
        redaction_values={},
        timeout=1,
    )


def _receipt(tmp_path) -> dict:
    (path,) = (tmp_path / "generic-harness" / "chat-readiness").glob("*/receipt.json")
    return json.loads(path.read_text())


def test_the_readiness_call_fails_naming_the_missing_role_and_the_fix(tmp_path, monkeypatch):
    calls = [_call(ok=False, error=MISSING)]
    with pytest.raises(RuntimeValidationError) as failure:
        asyncio.run(_probe(tmp_path, monkeypatch, calls))
    diagnostic = failure.value.diagnostics[0]
    assert failure.value.phase == "environment"
    assert diagnostic.code == MISSING_POSTGRES_ROLE
    assert diagnostic.repair_strategy == "declare_role_seed_file"
    assert str(failure.value).startswith(missing_postgres_role_message("analyst_ro"))
    assert 'Add a roles file creating "analyst_ro"' in str(failure.value)
    assert _receipt(tmp_path)["status"] == "failed"


def test_a_readiness_call_whose_role_exists_passes_as_before(tmp_path, monkeypatch):
    # The agent's own migrations made the role: SET ROLE went through and nothing is said about it.
    calls = [_call(ok=True, result={"rows": [[3]], "ran_as": "analyst_ro"})]
    asyncio.run(_probe(tmp_path, monkeypatch, calls))
    receipt = _receipt(tmp_path)
    assert receipt["status"] == "passed"
    assert "diagnostic" not in receipt


def _diagnostic() -> HarnessDiagnostic:
    return HarnessDiagnostic.create(
        stage=HarnessStage.CONNECTING_AGENT,
        component="chat_ingress",
        code=MISSING_POSTGRES_ROLE,
        message=missing_postgres_role_message("analyst_ro"),
    )


def _build(tmp_path, monkeypatch, *, roles_file: bool):
    """A source whose reading left the roles file out of `schema_from`, and a validation that fails as the readiness
    call does until the saved contract lists a file creating the role."""
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    (source / "db").mkdir(parents=True)
    authoring.mkdir()
    (source / "db" / "00_schema.sql").write_text(SCHEMA)
    if roles_file:
        (source / "db" / "01_roles.sql").write_text("CREATE ROLE analyst_ro NOLOGIN;\n")
    contract = AgentContract(
        agent="analyst",
        runtime=Runtime(language="python"),
        data_store={"kind": "postgres", "schema_from": "db/00_schema.sql"},
    )
    contract_path = authoring / "contract.json"
    contract_path.write_text(contract.model_dump_json(indent=2) + "\n")
    monkeypatch.setattr(failure_record, "FAILURE_RECORD", tmp_path / "failure.json")
    seen: list[str] = []

    async def understand(args):
        seen.extend(args.guidance)
        candidate = contract.model_dump()
        candidate["agent"] = "must-not-be-promoted"
        if roles_file:
            candidate["data_store"]["schema_from"] = ["db/00_schema.sql", "db/01_roles.sql"]
        Path(args.out, "contract.json").write_text(json.dumps(candidate))
        return 0

    monkeypatch.setattr(cli, "_understand", understand)

    async def validate(*_args):
        saved = AgentContract.model_validate_json(contract_path.read_text())
        if "db/01_roles.sql" not in saved.data_store.schema_from:
            diagnostic = _diagnostic()
            raise RuntimeValidationError(
                "environment", diagnostic.redacted_message, diagnostics=(diagnostic,)
            )
        return 1

    job = SimpleNamespace(metadata={"generic_harness_v1": True}, scenario_count=0)
    return job, source, authoring, contract, validate, seen


def test_a_missing_role_goes_back_to_the_reading_which_lists_the_roles_file(tmp_path, monkeypatch):
    job, source, authoring, contract, validate, seen = _build(tmp_path, monkeypatch, roles_file=True)
    asyncio.run(validate_and_repair(job, source, authoring, validate=validate))
    guidance = "\n".join(seen)
    assert 'The agent switches to PostgreSQL role "analyst_ro", which the world database never creates.' in guidance
    assert 'Add a roles file creating "analyst_ro" with only the privileges the agent needs' in guidance
    assert "add it to data_store.schema_from" in guidance
    saved = AgentContract.model_validate_json((authoring / "contract.json").read_text())
    assert saved.data_store.schema_from == "db/00_schema.sql\ndb/01_roles.sql"
    assert saved.agent == contract.agent
    paths = author._source_schema_paths(source, contract=saved.model_dump())
    assert [path.name for path in paths] == ["00_schema.sql", "01_roles.sql"]
    assert json.loads((authoring / "runtime-validation.json").read_text())["status"] == "passed"


def test_a_role_still_missing_after_repair_stops_the_build_before_sealing(tmp_path, monkeypatch):
    job, source, authoring, contract, validate, seen = _build(tmp_path, monkeypatch, roles_file=False)
    with pytest.raises(RuntimeValidationError) as failure:
        asyncio.run(validate_and_repair(job, source, authoring, validate=validate))
    assert seen
    assert failure.value.diagnostics[0].code == MISSING_POSTGRES_ROLE
    assert not (authoring / "runtime-validation.json").exists()
    assert not (authoring / "generic-harness" / "certificate.json").exists()
    assert AgentContract.model_validate_json((authoring / "contract.json").read_text()) == contract
    record = json.loads((tmp_path / "failure.json").read_text())
    assert record["code"] == MISSING_POSTGRES_ROLE
    assert record["message"] == missing_postgres_role_message("analyst_ro")
    assert "SET ROLE" not in record["message"] and "22023" not in record["message"]


PROSE = {
    "agent/prompts.py": 'SYSTEM = "Never run SET ROLE postgres. Do not SET ROLE admin."\n',
    "agent/guard.py": 'DENIED = ("SET ROLE postgres", "SET SESSION ROLE pg_read_all_data")\n',
    "agent/db.ts": "const a = 1; /* SET ROLE postgres */\nawait client.query(`SET LOCAL ROLE analyst_ro`);\n",
    "app/testing/fixtures.py": 'SQL = "SET LOCAL ROLE fixture_only"\n',
    "docs/notes.md": "Operators SET ROLE to the reader before querying.\n",
}
OWN_MIGRATION = {
    "agent/db.py": 'def q(cur):\n    cur.execute("SET LOCAL ROLE analyst_ro")\n',
    "agent/migrate.py": (
        "def migrate(cur):\n"
        '    cur.execute("CREATE ROLE analyst_ro NOLOGIN")\n'
        '    cur.execute("GRANT SELECT ON orgs TO analyst_ro")\n'
    ),
}


def _sealed_seed(root: Path, extra: dict[str, str]) -> str:
    """The world seed the bundle author seals for a source holding `extra` beside its entry file."""
    source = root / "source"
    scenario = root / "authoring" / "scenarios" / "one"
    (scenario / "checks").mkdir(parents=True)
    source.mkdir()
    (source / "agent.py").write_text("print('ok')\n")
    for relative, text in extra.items():
        path = source / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    (scenario / "scenario.json").write_text(
        json.dumps({"name": "one", "instruction": "Test one", "sub_goals": ["works"]})
    )
    (scenario / "setup.py").write_text("def setup(world):\n    return None\n")
    (scenario / "ready.py").write_text("def ready(world):\n    return None\n")
    (scenario / "checks" / "works.py").write_text("def check(world, calls):\n    return None\n")
    job = HarnessJob.model_validate(
        {
            "job_id": "job-v2",
            "run_id": "run-v2",
            "execution": "hosted",
            "source": {"kind": "archive", "archive_artifact_id": "source-1"},
            "agent": {"connector": "http", "secret_refs": {}},
            "scenario_count": 1,
            "runtime": {"isolation": "dedicated_vm", "cpu_units": 2, "memory_mb": 4096, "parallelism": 1},
        }
    )
    author.author_bundle_v2(source=source, job=job, authoring=root / "authoring", output=root / "bundle")
    return (root / "bundle" / "seed" / "world.sql").read_text()


@pytest.mark.parametrize("extra", [PROSE, OWN_MIGRATION], ids=["prose", "own_migration"])
def test_source_text_about_roles_changes_nothing_the_build_seals(tmp_path, extra):
    # Prompts, denylists, comments, fixtures and prose are never read for roles, and a role the agent's own migration
    # creates gets no seed of ours: the build seals what the same source seals without that text.
    plain = _sealed_seed(tmp_path / "plain", {})
    assert _sealed_seed(tmp_path / "with_text", extra) == plain
    assert "CREATE ROLE" not in plain.upper()


def test_a_build_with_no_missing_role_failure_never_asks_for_a_repair(tmp_path, monkeypatch):
    job, source, authoring, contract, _validate, seen = _build(tmp_path, monkeypatch, roles_file=False)
    for relative, text in {**PROSE, **OWN_MIGRATION}.items():
        path = source / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    before = (authoring / "contract.json").read_bytes()

    async def validate(*_args):
        return 1

    asyncio.run(validate_and_repair(job, source, authoring, validate=validate))
    assert not seen
    assert (authoring / "contract.json").read_bytes() == before
    assert not (tmp_path / "failure.json").exists()
