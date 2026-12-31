"""A role the agent switches to and the world database never creates is found from the agent's own failed call."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from fi.alk.harness import bundle_author_v2 as author
from fi.alk.harness import call_runner, chat_call_runner, cli, failure_record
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
from fi.alk.harness.diagnostics import HarnessDiagnostic, RepairOwner
from fi.alk.harness.failure_reasons import REASON_BUCKETS, ReasonCode, reason_of
from fi.alk.harness.job import HarnessJob, HarnessStage
from fi.alk.harness.world.runtime import Call

MISSING = 'role "analyst_ro" does not exist'
RAISED = f"InvalidParameterValue('{MISSING}')"
SCHEMA = "CREATE TABLE orgs (id integer PRIMARY KEY);\n"
POSTGRES = SimpleNamespace(address="postgresql://world", protocol="postgres")
# The row the world's call log holds when the agent's tool caught the error and answered with it.
STORED_ROW = {
    "name": "run_sql",
    "arguments": {"sql": "SELECT count(*) FROM orgs"},
    "ok": True,
    "error": None,
    "result": {
        "output": 'content=\'{"ok": false, "error": "role \\\\"analyst_ro\\\\" does not exist"}\' '
        "name='run_sql' tool_call_id='call_1'"
    },
}
# The row the door writes when the driver's error was raised through the tool.
RAISED_ROW = {
    "name": "run_sql",
    "arguments": {"sql": "SELECT count(*) FROM orgs"},
    "ok": False,
    "error": RAISED,
    "result": None,
    "outcome": "faulted",
    "sqlstate": "22023",
}


def _call(**fields) -> Call:
    return Call(name="run_query", arguments={"sql": "SELECT 1"}, **fields)


def _collected(monkeypatch, row) -> tuple[Call, ...]:
    """`row` as the real collector turns a stored call log row into a call."""
    monkeypatch.setattr(call_runner, "read_tool_trace", lambda *_a, **_k: [dict(row)])
    monkeypatch.setattr(call_runner, "_trace_failures", lambda *_a, **_k: 0)
    return call_runner.collect_tool_trace_calls(SimpleNamespace(endpoints={"database": POSTGRES}))


def test_the_stored_row_of_a_tool_that_answered_with_the_error_names_the_role(monkeypatch):
    (call,) = _collected(monkeypatch, STORED_ROW)
    assert call.db_error is True and call.ok is False
    assert missing_postgres_role([call]) == "analyst_ro"


@pytest.mark.parametrize("sqlstate", ["22023", ""])
def test_the_stored_row_of_a_raised_driver_error_names_the_role(monkeypatch, sqlstate):
    (call,) = _collected(monkeypatch, {**RAISED_ROW, "sqlstate": sqlstate})
    assert call.db_error is True and call.sqlstate == sqlstate
    assert missing_postgres_role([call]) == "analyst_ro"


@pytest.mark.parametrize(
    "fields",
    [
        dict(db_error=True, error=MISSING),
        dict(db_error=True, sqlstate="22023", error=RAISED),
        dict(db_error=True, error=f"ERROR: {MISSING} (SQLSTATE 22023)"),
        # The runner had no error text of its own; the tool's error payload carries the message.
        dict(db_error=True, error="no error given", result={"ok": False, "error": MISSING}),
    ],
)
def test_a_database_error_call_names_the_role_the_database_does_not_have(fields):
    assert missing_postgres_role([_call(ok=True, result={"rows": []}), _call(**fields)]) == "analyst_ro"


@pytest.mark.parametrize(
    "call",
    [
        # Text the agent never ran: a prompt, a denylist, a comment or a fixture mentioning SET ROLE.
        Call(name="run_query", arguments={"sql": "SET ROLE admin"}, ok=True, result={"rows": []}),
        Call(name="run_query", arguments={"note": MISSING}, ok=True, result={"rows": [[MISSING]]}),
        _call(ok=True, result={"answer": f"Do not SET ROLE admin. {MISSING}"}),
        # A tool's own answer or failure that was not recorded as a database error.
        _call(ok=True, result={"status": "error", "message": MISSING}),
        _call(ok=True, result={"ok": False, "error": MISSING}),
        _call(ok=False, error=MISSING),
        # Another PostgreSQL failure that happens to use the same words.
        _call(db_error=True, sqlstate="42704", error=MISSING),
        _call(db_error=True, error=f"ERROR: {MISSING} (SQLSTATE 42704)"),
        _call(db_error=True, error="failed", result={"ok": False, "error": f"{MISSING} pgcode=42704"}),
        # A role error that names no role, and a name that is not one.
        _call(db_error=True, sqlstate="22023", error='invalid value for parameter "role": "x"'),
        _call(db_error=True, error='role "a\nb" does not exist'),
        # The world's own tool said no.
        _call(db_error=True, refused=True, refusal_code="world_rule", error=MISSING),
    ],
)
def test_a_call_that_is_not_the_agents_own_missing_role_failure_names_nothing(call):
    assert missing_postgres_role([call]) is None


def _probe(tmp_path, monkeypatch, calls, *, postgres=True):
    class Runner:
        def __init__(self, _artifacts, _context):
            self._contract = None
            self.received = []

        async def run(self, _scenario, _runtime):
            return SimpleNamespace(calls=tuple(calls), turns=1)

    monkeypatch.setattr(chat_call_runner, "HostedChatCallRunner", Runner)
    bundle = tmp_path / "bundle"
    (bundle / "scenarios" / "private").mkdir(parents=True, exist_ok=True)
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
    endpoints = {"target_http": SimpleNamespace(address="http://x", protocol="http")}
    if postgres:
        endpoints["database"] = POSTGRES
    return probe_chat_workflow(
        job=SimpleNamespace(metadata={}, require_tool_workflow=True),
        source=tmp_path,
        bundle=bundle,
        authoring=tmp_path,
        work_directory=tmp_path,
        runtime=SimpleNamespace(
            metadata={"observation_mode": "native"}, world_index=0, endpoints=endpoints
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


def test_the_readiness_call_fails_as_a_source_owned_missing_role(tmp_path, monkeypatch):
    calls = _collected(monkeypatch, STORED_ROW)
    with pytest.raises(RuntimeValidationError) as failure:
        asyncio.run(_probe(tmp_path, monkeypatch, calls))
    diagnostic = failure.value.diagnostics[0]
    assert failure.value.phase == "environment"
    assert diagnostic.code == MISSING_POSTGRES_ROLE
    assert diagnostic.repair_strategy == "declare_role_seed_file"
    assert str(failure.value).startswith(missing_postgres_role_message("analyst_ro"))
    assert failure.value.reason.code is ReasonCode.AGENT_POSTGRES_ROLE_MISSING
    assert failure.value.reason.owner is RepairOwner.SOURCE
    assert _receipt(tmp_path)["status"] == "failed"


def test_a_world_without_postgres_is_never_checked_for_a_missing_role(tmp_path, monkeypatch):
    calls = [_call(db_error=True, error=MISSING), _call(ok=True, result={"rows": [[3]]})]
    asyncio.run(_probe(tmp_path, monkeypatch, calls, postgres=False))
    receipt = _receipt(tmp_path)
    assert receipt["status"] == "passed"
    assert "diagnostic" not in receipt


def test_a_readiness_call_whose_role_exists_passes_as_before(tmp_path, monkeypatch):
    # The agent's own migrations made the role: SET ROLE went through and nothing is said about it.
    calls = [_call(ok=True, result={"rows": [[3]], "ran_as": "analyst_ro"})]
    asyncio.run(_probe(tmp_path, monkeypatch, calls))
    receipt = _receipt(tmp_path)
    assert receipt["status"] == "passed"
    assert "diagnostic" not in receipt


def _diagnostic(code=MISSING_POSTGRES_ROLE) -> HarnessDiagnostic:
    return HarnessDiagnostic.create(
        stage=HarnessStage.CONNECTING_AGENT,
        component="chat_ingress",
        code=code,
        message=missing_postgres_role_message("analyst_ro"),
    )


def _build(tmp_path, monkeypatch, *, roles_file: bool, data_store: bool = True, beside=(), listed=None):
    """A source whose reading left the roles file out of `schema_from`, and a validation that fails as the readiness
    call does until the saved contract lists a file creating the role. `listed` is what the repair reading lists."""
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
        data_store={"kind": "postgres", "schema_from": "db/00_schema.sql"} if data_store else None,
    )
    contract_path = authoring / "contract.json"
    contract_path.write_text(contract.model_dump_json(indent=2) + "\n")
    monkeypatch.setattr(failure_record, "FAILURE_RECORD", tmp_path / "failure.json")
    seen: list[str] = []

    async def understand(args):
        seen.extend(args.guidance)
        candidate = contract.model_dump()
        candidate["agent"] = "must-not-be-promoted"
        candidate["data_store"] = {
            "kind": "postgres",
            "schema_from": listed
            or (["db/00_schema.sql", "db/01_roles.sql"] if roles_file else "db/00_schema.sql"),
        }
        Path(args.out, "contract.json").write_text(json.dumps(candidate))
        return 0

    monkeypatch.setattr(cli, "_understand", understand)

    async def validate(*_args):
        saved = AgentContract.model_validate_json(contract_path.read_text())
        if saved.data_store is None or "db/01_roles.sql" not in saved.data_store.schema_from:
            # The failure the readiness call itself raises for the stored row.
            try:
                await _probe(tmp_path / f"probe-{len(seen)}", monkeypatch, _collected(monkeypatch, STORED_ROW))
            except RuntimeValidationError as failure:
                failure.diagnostics += tuple(_diagnostic(code) for code in beside)
                raise
        return 1

    job = SimpleNamespace(metadata={"generic_harness_v1": True}, scenario_count=0)
    return job, source, authoring, contract, validate, seen


@pytest.mark.parametrize("beside", [(), ("generated_setup_invalid",)], ids=["alone", "with_another_diagnostic"])
def test_a_missing_role_goes_back_to_the_reading_which_lists_the_roles_file(tmp_path, monkeypatch, beside):
    job, source, authoring, contract, validate, seen = _build(tmp_path, monkeypatch, roles_file=True, beside=beside)
    asyncio.run(validate_and_repair(job, source, authoring, validate=validate))
    assert seen
    saved = AgentContract.model_validate_json((authoring / "contract.json").read_text())
    assert saved.data_store.schema_from == "db/00_schema.sql\ndb/01_roles.sql"
    assert saved.agent == contract.agent
    paths = author._source_schema_paths(source, contract=saved.model_dump())
    assert [path.name for path in paths] == ["00_schema.sql", "01_roles.sql"]
    assert json.loads((authoring / "runtime-validation.json").read_text())["status"] == "passed"


def test_a_role_still_missing_after_repair_stops_the_build_as_the_sources_to_fix(tmp_path, monkeypatch):
    job, source, authoring, contract, validate, seen = _build(tmp_path, monkeypatch, roles_file=False)
    with pytest.raises(RuntimeValidationError) as failure:
        asyncio.run(validate_and_repair(job, source, authoring, validate=validate))
    assert seen
    assert failure.value.diagnostics[0].code == MISSING_POSTGRES_ROLE
    reason = reason_of(failure.value)
    assert reason.code is ReasonCode.AGENT_POSTGRES_ROLE_MISSING
    assert reason.owner is RepairOwner.SOURCE
    assert REASON_BUCKETS[reason.code] == "user_actionable"
    assert not (authoring / "runtime-validation.json").exists()
    assert not (authoring / "generic-harness" / "certificate.json").exists()
    assert AgentContract.model_validate_json((authoring / "contract.json").read_text()) == contract
    record = json.loads((tmp_path / "failure.json").read_text())
    assert record["code"] == MISSING_POSTGRES_ROLE
    assert record["message"] == missing_postgres_role_message("analyst_ro")


@pytest.mark.parametrize(
    ("roles_file", "listed"),
    [(False, ["db/00_schema.sql", "db/01_roles.sql"]), (True, ["db/01_roles.sql"])],
    ids=["a_file_the_source_does_not_hold", "a_listed_file_dropped"],
)
def test_a_repair_listing_no_new_source_file_is_not_promoted_and_stops_as_the_sources_to_fix(
    tmp_path, monkeypatch, roles_file, listed
):
    job, source, authoring, contract, validate, seen = _build(
        tmp_path, monkeypatch, roles_file=roles_file, listed=listed
    )
    with pytest.raises(RuntimeValidationError) as failure:
        asyncio.run(validate_and_repair(job, source, authoring, validate=validate))
    # The reading can only read: it is told so, and to leave the list alone when no source file creates the role.
    assert any("you cannot create one" in text and "submit data_store unchanged" in text for text in seen)
    assert reason_of(failure.value).code is ReasonCode.AGENT_POSTGRES_ROLE_MISSING
    assert AgentContract.model_validate_json((authoring / "contract.json").read_text()) == contract
    assert json.loads((tmp_path / "failure.json").read_text())["code"] == MISSING_POSTGRES_ROLE


def test_a_missing_role_without_a_declared_data_store_reads_nothing_and_promotes_none(tmp_path, monkeypatch):
    job, source, authoring, contract, validate, seen = _build(
        tmp_path, monkeypatch, roles_file=True, data_store=False
    )
    with pytest.raises(RuntimeValidationError):
        asyncio.run(validate_and_repair(job, source, authoring, validate=validate))
    assert not seen
    assert AgentContract.model_validate_json((authoring / "contract.json").read_text()) == contract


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
