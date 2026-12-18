from __future__ import annotations

import asyncio
from functools import partial
import hashlib
import json
import os
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk.harness import authoring_runtime_validation as runtime_validation
from fi.alk.harness import bundle_author_v2 as bundle_author
from fi.alk.harness import hosted_authoring_entrypoint as entrypoint
from fi.alk.harness import authoring_entrypoint
from fi.alk.harness.authoring_entrypoint import (
    _prepare_source_data_invariants,
    main as authoring_main,
)
from fi.alk.harness.authoring_runtime_validation import (
    RuntimeValidationError,
    _artifact_digest,
)
from fi.alk.harness.bundle_v2 import load_bundle_v2
from fi.alk.harness.catalogue import Catalogue, SubGoal
from fi.alk.harness.certification import (
    CertificationChecks,
    CheckStatus,
    GenericHarnessArtifactStore,
    RuntimeValidationEvidence,
)
from fi.alk.harness.diagnostics import HarnessDiagnostic
from fi.alk.harness.job import HarnessJob, HarnessStage
from fi.alk.harness.provision import source_fingerprint
from fi.alk.harness.scenario_source import load_scenarios
from fi.alk.harness.source_data_invariants import (
    ARTIFACT,
    author_invariants,
    prune_invariant_scopes,
)
from fi.alk.harness.source_model import SourceModel
from fi.alk.harness.world_ir import WorldIR

_CHECK = "def check(world, calls):\n    return None\n"


def _job(scenario_count: int) -> HarnessJob:
    return HarnessJob.model_validate(
        {
            "job_id": "job-certify",
            "run_id": "run-certify",
            "execution": "hosted",
            "source": {"kind": "archive", "archive_artifact_id": "source-1"},
            "agent": {"connector": "http"},
            "scenario_count": scenario_count,
            "metadata": {"generic_harness_v1": True},
            "runtime": {
                "isolation": "dedicated_vm",
                "cpu_units": 2,
                "memory_mb": 4096,
                "parallelism": 1,
            },
        }
    )


def _scenario(
    authoring: Path, name: str, sub_goals: list[str] | None, **document: object
) -> None:
    """``sub_goals=None`` writes a document without the field, as older suites have."""
    folder = authoring / "scenarios" / str(document.pop("folder", name))
    (folder / "checks").mkdir(parents=True)
    if sub_goals is not None:
        document["sub_goals"] = sub_goals
    (folder / "scenario.json").write_text(
        json.dumps({"name": name, "instruction": f"Test {name}", **document}),
        encoding="utf-8",
    )
    (folder / "setup.py").write_text("def setup(world):\n    return None\n")
    (folder / "ready.py").write_text("def ready(world):\n    return None\n")
    for goal in sub_goals or []:
        (folder / "checks" / f"{goal}.py").write_text("# from another environment\n")


def _assembled(
    tmp_path: Path,
    scenarios: dict[str, list[str]],
    *,
    catalogue: Catalogue | None = None,
) -> tuple[Path, Path, Path]:
    """An environment's files plus a suite's scenarios, as the platform uploads them."""
    source = tmp_path / "source"
    (source / "db").mkdir(parents=True)
    (source / "agent.py").write_text("print('ok')\n", encoding="utf-8")
    (source / "db" / "schema.sql").write_text(
        "CREATE TABLE users (id TEXT PRIMARY KEY);\n", encoding="utf-8"
    )
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    (authoring / "contract.json").write_text(
        json.dumps({"modality": "chat", "tools": []}), encoding="utf-8"
    )
    (authoring / "sub_goals.json").write_text(
        (
            catalogue or Catalogue(sub_goals=[SubGoal(name="works", check=_CHECK)])
        ).model_dump_json(),
        encoding="utf-8",
    )
    artifact_root = authoring / "generic-harness"
    artifact_root.mkdir()
    source_model = SourceModel.create(
        source_digest="sha256:" + source_fingerprint(source), engine="postgres"
    )
    world = WorldIR.create(source_model_fingerprint=source_model.fingerprint, tables=())
    (artifact_root / "source-model.json").write_text(
        source_model.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )
    (artifact_root / "world-ir.json").write_text(
        world.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )
    for name, goals in scenarios.items():
        _scenario(authoring, name, goals)
    job_path = tmp_path / "certify-job.json"
    job_path.write_text(
        _job(max(1, len(scenarios))).model_dump_json(indent=2), encoding="utf-8"
    )
    return source, authoring, job_path


def _certifying_validate(
    calls: list[str], world_isolation: CheckStatus = CheckStatus.PASSED
):
    """Stand-in for the runtime gate: build, record evidence and freeze, as validate_once does."""

    async def validate(job, source, authoring):
        calls.append("validate")
        bundle = authoring.parent / "validation-bundle"
        manifest = bundle_author.author_bundle_v2(
            source=source, job=job, authoring=authoring, output=bundle
        )
        store = GenericHarnessArtifactStore(authoring / "generic-harness")
        store.write_runtime_evidence(
            RuntimeValidationEvidence(
                source_digest=source_fingerprint(source),
                source_schema_hash=store.read_source_model().fingerprint,
                world_ir_hash=store.read_world_ir().fingerprint,
                compiler_version="test-compiler",
                bundle_digest=manifest.digest,
                contract_hash=_artifact_digest(authoring / "contract.json"),
                scenario_set_hash=_artifact_digest(authoring / "scenarios"),
                checks=CertificationChecks(
                    static=CheckStatus.PASSED,
                    schema_and_seed=CheckStatus.PASSED,
                    processes=CheckStatus.PASSED,
                    chat_ingress=CheckStatus.PASSED,
                    source_invariants=CheckStatus.PASSED,
                    scenario_setup_ready=f"{job.scenario_count}/{job.scenario_count}",
                    tool_contract="0/0",
                    action_behavior="0/0",
                    reset_equivalence=CheckStatus.PASSED,
                    world_isolation=world_isolation,
                ),
            )
        )
        runtime_validation._freeze_certified_bundle(bundle, authoring)
        shutil.rmtree(bundle)
        return job.scenario_count

    return validate


def _use_validator(monkeypatch, validate) -> list[dict]:
    seen: list[dict] = []
    real = runtime_validation.validate_and_repair

    async def with_validator(*args, **kwargs):
        seen.append(kwargs)
        return await real(*args, **{**kwargs, "validate": validate})

    monkeypatch.setattr(runtime_validation, "validate_and_repair", with_validator)
    return seen


def _forbid_models(monkeypatch) -> list[str]:
    """Record any model entry point reached; a raise alone would be swallowed into exit 78."""
    from fi.alk.harness import (
        cli,
        repair_authoring,
        runtime_repair,
        session,
        source_data_invariants,
    )

    opened: list[str] = []
    for module, name in (
        (session, "resolve"),
        (cli, "_auto"),
        (cli, "_build"),
        (cli, "_scenarios"),
        (repair_authoring, "request_world_ir_patch"),
        (runtime_repair, "request_runtime_plan_patch"),
        (source_data_invariants, "Stage"),
        (source_data_invariants, "tool_server"),
        (authoring_entrypoint, "inspect_provider_target"),
    ):

        def forbidden(*args, _name=name, **kwargs):
            opened.append(_name)
            raise AssertionError("certify-only must not start a model session")

        monkeypatch.setattr(module, name, forbidden)
    return opened


def _hosted(tmp_path: Path, monkeypatch, argv: list[str]) -> int:
    secrets = tmp_path / "secrets.json"
    secrets.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(entrypoint, "_SECRETS_PATH", secrets)
    monkeypatch.setattr(entrypoint, "_SIMULATOR_SECRETS_PATH", tmp_path / "none.json")
    monkeypatch.setattr(entrypoint, "_ADC_PATH", tmp_path / "adc.json")
    monkeypatch.setattr(entrypoint, "_TARGET_SECRETS_PATH", tmp_path / "target.json")
    monkeypatch.setattr(entrypoint, "_FAILURE_CAUSE_PATH", tmp_path / "cause.json")
    return entrypoint.main(argv)


def _argv(source: Path, authoring: Path, job_path: Path, bundle: Path) -> list[str]:
    return [
        str(job_path),
        "--source",
        str(source),
        "--output",
        str(authoring),
        "--certify-only",
        "--bundle-output",
        str(bundle),
    ]


def test_certify_only_certifies_and_seals_the_exact_validated_bundle(
    tmp_path, monkeypatch
) -> None:
    source, authoring, job_path = _assembled(tmp_path, {"one": ["works"]})
    opened = _forbid_models(monkeypatch)
    calls: list[str] = []
    seen = _use_validator(monkeypatch, _certifying_validate(calls))
    bundle = tmp_path / "bundle"

    assert (
        _hosted(tmp_path, monkeypatch, _argv(source, authoring, job_path, bundle)) == 0
    )

    assert calls == ["validate"]
    budgets = seen[0]["controller"].budgets
    assert (
        budgets.compiler_candidates,
        budgets.environment_patches,
        budgets.scenario_patches,
    ) == (0, 0, 0)
    history = json.loads(
        (authoring / "generic-harness" / "repair-history.json").read_text()
    )
    assert [item["action"] for item in history["decisions"]] == ["certify"]
    certificate = json.loads((authoring / "runtime-validation.json").read_text())
    assert certificate["status"] == "certified"
    frozen = load_bundle_v2(authoring / "generic-harness" / "certified-bundle")
    assert load_bundle_v2(bundle).digest == frozen.digest
    assert (
        (authoring / "scenarios" / "one" / "checks" / "works.py")
        .read_text()
        .startswith("def check(world, calls):")
    )
    assert (bundle / "manifest.json").is_file()
    assert (bundle.parent / "runtime-validation.json").is_file()
    assert json.loads((authoring / "certify-report.json").read_text()) == {
        "dropped": [],
        "narrowed": {},
    }
    assert opened == []


def test_certify_only_rejection_exits_78_without_repair(
    tmp_path, monkeypatch, capsys
) -> None:
    source, authoring, job_path = _assembled(tmp_path, {"one": ["works"]})
    opened = _forbid_models(monkeypatch)
    calls: list[str] = []
    diagnostic = HarnessDiagnostic.create(
        stage=HarnessStage.VALIDATING_ENVIRONMENT,
        component="world_ir",
        code="required_value_missing",
        message="missing value",
    )

    async def rejecting(*args):
        calls.append("validate")
        raise RuntimeValidationError(
            "environment", "invalid", diagnostics=(diagnostic,)
        )

    _use_validator(monkeypatch, rejecting)
    bundle = tmp_path / "bundle"

    assert (
        _hosted(tmp_path, monkeypatch, _argv(source, authoring, job_path, bundle)) == 78
    )

    assert calls == ["validate"]
    history = json.loads(
        (authoring / "generic-harness" / "repair-history.json").read_text()
    )
    assert [item["action"] for item in history["decisions"]] == ["reject"]
    assert history["results"] == []
    assert not bundle.exists()
    assert not (authoring / "certify-report.json").exists()
    assert "RuntimeValidationError: invalid" in capsys.readouterr().err
    assert opened == []


def test_certify_only_grades_only_catalogue_sub_goals_and_persists_count(
    tmp_path, monkeypatch, capsys
) -> None:
    source, authoring, job_path = _assembled(
        tmp_path, {"one": ["works", "gone"], "two": ["gone"]}
    )
    opened = _forbid_models(monkeypatch)
    calls: list[str] = []
    _use_validator(monkeypatch, _certifying_validate(calls))
    bundle = tmp_path / "bundle"

    assert (
        _hosted(tmp_path, monkeypatch, _argv(source, authoring, job_path, bundle)) == 0
    )

    assert sorted(path.name for path in (authoring / "scenarios").iterdir()) == ["one"]
    one = json.loads((authoring / "scenarios" / "one" / "scenario.json").read_text())
    assert one["sub_goals"] == ["works"]
    assert sorted(
        path.name for path in (authoring / "scenarios" / "one" / "checks").iterdir()
    ) == ["works.py"]
    index = json.loads((authoring / "scenarios.json").read_text())
    assert [item["name"] for item in index] == ["one"]
    assert json.loads(job_path.read_text())["scenario_count"] == 1
    assert sum(1 for path in (bundle / "scenarios").iterdir() if path.is_dir()) == 1
    err = capsys.readouterr().err
    assert "one: sub_goals not in the environment catalogue: gone" in err
    assert "two: dropped, no sub_goal left to grade" in err
    assert json.loads((authoring / "certify-report.json").read_text()) == {
        "dropped": ["two"],
        "narrowed": {"one": ["gone"]},
    }
    assert opened == []


def test_certify_only_leaves_scenarios_without_a_sub_goals_field_untouched(
    tmp_path, monkeypatch
) -> None:
    source, authoring, job_path = _assembled(tmp_path, {"one": ["works"]})
    _scenario(authoring, "legacy", None)
    legacy = authoring / "scenarios" / "legacy"
    (legacy / "checks" / "kept.py").write_text("# authored with the suite\n")
    before = (legacy / "scenario.json").read_text()
    opened = _forbid_models(monkeypatch)
    _use_validator(monkeypatch, _certifying_validate([]))
    bundle = tmp_path / "bundle"

    assert (
        _hosted(tmp_path, monkeypatch, _argv(source, authoring, job_path, bundle)) == 0
    )

    assert (legacy / "scenario.json").read_text() == before
    assert sorted(path.name for path in (legacy / "checks").iterdir()) == ["kept.py"]
    index = json.loads((authoring / "scenarios.json").read_text())
    assert [item["name"] for item in index] == ["legacy", "one"]
    assert sum(1 for path in (bundle / "scenarios").iterdir() if path.is_dir()) == 2
    assert json.loads((authoring / "certify-report.json").read_text()) == {
        "dropped": [],
        "narrowed": {},
    }
    assert opened == []


def test_certify_only_drops_a_scenario_with_an_empty_sub_goals_list(
    tmp_path, monkeypatch
) -> None:
    source, authoring, job_path = _assembled(tmp_path, {"one": ["works"], "empty": []})
    opened = _forbid_models(monkeypatch)
    _use_validator(monkeypatch, _certifying_validate([]))
    bundle = tmp_path / "bundle"

    assert (
        _hosted(tmp_path, monkeypatch, _argv(source, authoring, job_path, bundle)) == 0
    )

    assert sorted(path.name for path in (authoring / "scenarios").iterdir()) == ["one"]
    assert json.loads((authoring / "certify-report.json").read_text()) == {
        "dropped": ["empty"],
        "narrowed": {},
    }
    assert opened == []


def test_certify_only_rejects_a_suite_with_nothing_left_to_grade(
    tmp_path, monkeypatch
) -> None:
    source, authoring, job_path = _assembled(tmp_path, {"one": ["gone"]})
    opened = _forbid_models(monkeypatch)
    calls: list[str] = []
    _use_validator(monkeypatch, _certifying_validate(calls))

    assert (
        _hosted(
            tmp_path,
            monkeypatch,
            _argv(source, authoring, job_path, tmp_path / "bundle"),
        )
        == 78
    )
    assert calls == []
    assert opened == []


def test_data_free_review_is_regenerated_after_the_contract_changes(tmp_path) -> None:
    source, authoring, _ = _assembled(tmp_path, {"one": ["works"]})
    artifact = authoring / ARTIFACT
    artifact.write_text(
        json.dumps(
            {
                "status": "not_applicable",
                "reason": "No custom tools, data-store seam, dependencies or runtime business tables",
                "checks": [],
                "tool_execution_proven": False,
                "contract_sha256": "0" * 64,
                "source_sha256": {},
            }
        ),
        encoding="utf-8",
    )

    class EmptyWorld:
        def state(self):
            return {}

    with pytest.raises(ValueError, match="changed after data-free review"):
        asyncio.run(author_invariants(source, authoring, EmptyWorld()))

    assert _prepare_source_data_invariants(_job(1), authoring) == []
    assert not artifact.exists()
    assert asyncio.run(author_invariants(source, authoring, EmptyWorld())) == []
    assert json.loads(artifact.read_text())["contract_sha256"] != "0" * 64


def test_data_ful_review_scopes_are_pruned_to_scenarios_present(tmp_path) -> None:
    _, authoring, _ = _assembled(tmp_path, {"one": ["works"]})
    evidence = [{"path": "agent.py", "quote": "x" * 20, "sha256": "0" * 64}]
    (authoring / ARTIFACT).write_text(
        json.dumps(
            {
                "checks": [
                    {
                        "name": "kept",
                        "violations_sql": "SELECT 1 WHERE false",
                        "evidence": evidence,
                        "scenarios": ["one", "two"],
                    },
                    {
                        "name": "orphaned",
                        "violations_sql": "SELECT 1 WHERE false",
                        "evidence": evidence,
                        "scenarios": ["two"],
                    },
                    {
                        "name": "global",
                        "violations_sql": "SELECT 1 WHERE false",
                        "evidence": evidence,
                        "scenarios": [],
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    assert prune_invariant_scopes(authoring) == ["orphaned"]

    checks = json.loads((authoring / ARTIFACT).read_text())["checks"]
    assert [(check["name"], check["scenarios"]) for check in checks] == [
        ("kept", ["one"]),
        ("global", []),
    ]


_SCHEMA_QUOTE = "CREATE TABLE users (id TEXT PRIMARY KEY)"


def _saved_review(authoring: Path, quotes: dict[str, str]) -> None:
    """A review saved by an earlier agent version: every file it cites has changed since."""
    (authoring / ARTIFACT).write_text(
        json.dumps(
            {
                "checks": [
                    {
                        "name": name,
                        "violations_sql": "SELECT 1 WHERE false",
                        "evidence": [
                            {"path": "db/schema.sql", "quote": quote, "sha256": "0" * 64}
                        ],
                        "scenarios": [],
                    }
                    for name, quote in quotes.items()
                ]
            }
        ),
        encoding="utf-8",
    )


def _reusing_validate(calls: list[str], reused: list[dict]):
    """The certifying stand-in, reusing the saved review as validate_once does."""

    class World:
        def state(self):
            return {"users": []}

    certify = _certifying_validate(calls)

    async def validate(job, source, authoring):
        reused.extend(
            await author_invariants(source, authoring, World(), reuse_only=True)
        )
        return await certify(job, source, authoring)

    return validate


def test_certify_only_drops_invariants_quoting_moved_lines_and_reuses_the_rest(
    tmp_path, monkeypatch, capsys
) -> None:
    source, authoring, job_path = _assembled(tmp_path, {"one": ["works"]})
    _saved_review(
        authoring,
        {"kept": _SCHEMA_QUOTE, "moved": "CREATE TABLE wallets (rider_id TEXT)"},
    )
    opened = _forbid_models(monkeypatch)
    reused: list[dict] = []
    _use_validator(monkeypatch, _reusing_validate([], reused))

    assert (
        _hosted(
            tmp_path,
            monkeypatch,
            _argv(source, authoring, job_path, tmp_path / "bundle"),
        )
        == 0
    )

    assert [check["name"] for check in reused] == ["kept"]
    schema = (source / "db" / "schema.sql").read_bytes()
    assert reused[0]["evidence"][0]["sha256"] == hashlib.sha256(schema).hexdigest()
    assert json.loads((authoring / "certify-report.json").read_text()) == {
        "dropped": [],
        "narrowed": {},
        "stale_invariants": ["moved"],
    }
    assert (
        "source-data invariant moved dropped, it quotes a line this agent "
        "version's source no longer has"
    ) in capsys.readouterr().err
    assert opened == []


def test_certify_only_rejects_when_every_invariant_quotes_a_moved_line(
    tmp_path, monkeypatch, capsys
) -> None:
    source, authoring, job_path = _assembled(tmp_path, {"one": ["works"]})
    _saved_review(authoring, {"moved": "CREATE TABLE wallets (rider_id TEXT)"})
    opened = _forbid_models(monkeypatch)
    calls: list[str] = []
    _use_validator(monkeypatch, _reusing_validate(calls, []))

    assert (
        _hosted(
            tmp_path,
            monkeypatch,
            _argv(source, authoring, job_path, tmp_path / "bundle"),
        )
        == 78
    )

    assert calls == []
    assert "invariants must be authored again" in capsys.readouterr().err
    assert not (authoring / "certify-report.json").exists()
    assert opened == []


def test_certify_only_bundle_failure_exits_78(tmp_path, monkeypatch, capsys) -> None:
    source, authoring, job_path = _assembled(tmp_path, {"one": ["works"]})
    opened = _forbid_models(monkeypatch)
    _use_validator(monkeypatch, _certifying_validate([]))

    bundle = tmp_path / "bundle"

    def broken(**kwargs):
        if kwargs["output"] != bundle:
            return None
        raise bundle_author.BundleAuthorError(
            "certified_bundle_inputs_changed: scenarios"
        )

    monkeypatch.setattr(bundle_author, "_reuse_certified_bundle", broken)

    assert (
        _hosted(
            tmp_path,
            monkeypatch,
            _argv(source, authoring, job_path, tmp_path / "bundle"),
        )
        == 78
    )
    assert (
        "Certified bundle could not be sealed: BundleAuthorError: "
        "certified_bundle_inputs_changed: scenarios"
    ) in capsys.readouterr().err
    assert not (authoring / "certify-report.json").exists()
    assert opened == []


def test_certify_only_writes_the_report_before_sealing(tmp_path, monkeypatch) -> None:
    source, authoring, job_path = _assembled(tmp_path, {"one": ["works"]})
    opened = _forbid_models(monkeypatch)
    _use_validator(monkeypatch, _certifying_validate([]))
    bundle = tmp_path / "bundle"
    real = bundle_author._reuse_certified_bundle
    at_seal: list[tuple[bool, bool]] = []

    def sealing(**kwargs):
        if kwargs["output"] == bundle:
            at_seal.append(
                (
                    (authoring / "certify-report.json").is_file(),
                    (bundle.parent / "runtime-validation.json").exists(),
                )
            )
        return real(**kwargs)

    monkeypatch.setattr(bundle_author, "_reuse_certified_bundle", sealing)

    assert (
        _hosted(tmp_path, monkeypatch, _argv(source, authoring, job_path, bundle)) == 0
    )

    assert at_seal == [(True, False)]
    assert (bundle.parent / "runtime-validation.json").is_file()
    assert opened == []


def test_certify_only_unremovable_stale_report_exits_78(
    tmp_path, monkeypatch, capsys
) -> None:
    source, authoring, job_path = _assembled(tmp_path, {"one": ["works"]})
    (authoring / "certify-report.json").mkdir()
    opened = _forbid_models(monkeypatch)
    calls: list[str] = []
    _use_validator(monkeypatch, _certifying_validate(calls))

    assert (
        _hosted(
            tmp_path,
            monkeypatch,
            _argv(source, authoring, job_path, tmp_path / "bundle"),
        )
        == 78
    )
    assert "Certify-only could not clear stale files" in capsys.readouterr().err
    assert calls == []
    assert opened == []


def test_certify_only_without_a_frozen_bundle_exits_78(
    tmp_path, monkeypatch, capsys
) -> None:
    source, authoring, job_path = _assembled(tmp_path, {"one": ["works"]})
    opened = _forbid_models(monkeypatch)

    async def passing_without_freeze(job, *args):
        return job.scenario_count

    _use_validator(monkeypatch, passing_without_freeze)
    bundle = tmp_path / "bundle"

    assert (
        _hosted(tmp_path, monkeypatch, _argv(source, authoring, job_path, bundle)) == 78
    )
    assert "validation left no certified bundle to seal" in capsys.readouterr().err
    assert not bundle.exists()
    assert not (authoring / "certify-report.json").exists()
    assert opened == []


def test_certify_only_requires_bundle_output(tmp_path) -> None:
    with pytest.raises(SystemExit) as exited:
        authoring_main(
            [
                str(tmp_path / "job.json"),
                "--source",
                str(tmp_path),
                "--output",
                str(tmp_path),
                "--certify-only",
            ]
        )
    assert exited.value.code == 2


def test_certify_only_removes_checks_for_sub_goals_this_environment_judges(
    tmp_path, monkeypatch
) -> None:
    catalogue = Catalogue(
        sub_goals=[
            SubGoal(name="works", check=_CHECK),
            SubGoal(name="opinion", judged="Pass: polite. Fail: rude."),
        ]
    )
    source, authoring, job_path = _assembled(
        tmp_path, {"one": ["works", "opinion"]}, catalogue=catalogue
    )
    opened = _forbid_models(monkeypatch)
    _use_validator(monkeypatch, _certifying_validate([]))
    bundle = tmp_path / "bundle"

    assert (
        _hosted(tmp_path, monkeypatch, _argv(source, authoring, job_path, bundle)) == 0
    )

    checks = authoring / "scenarios" / "one" / "checks"
    assert sorted(path.name for path in checks.iterdir()) == ["works.py"]
    [scenario] = load_scenarios(bundle)
    assert {goal.name: bool(goal.judged) for goal in scenario.sub_goals} == {
        "works": False,
        "opinion": True,
    }
    assert opened == []


def test_certify_only_keeps_folder_names_and_scenario_keys(
    tmp_path, monkeypatch
) -> None:
    source, authoring, job_path = _assembled(tmp_path, {})
    _scenario(authoring, "book_ride", ["works"], folder="Old_Folder", extra_field=1)
    _scenario(authoring, "cancel ride", ["works"], folder="f2", scenario_key="key-2")
    opened = _forbid_models(monkeypatch)
    _use_validator(monkeypatch, _certifying_validate([]))
    bundle = tmp_path / "bundle"

    assert (
        _hosted(tmp_path, monkeypatch, _argv(source, authoring, job_path, bundle)) == 0
    )

    assert sorted(path.name for path in (authoring / "scenarios").iterdir()) == [
        "Old_Folder",
        "f2",
    ]
    document = json.loads(
        (authoring / "scenarios" / "Old_Folder" / "scenario.json").read_text()
    )
    assert (document["scenario_key"], document["extra_field"]) == ("book_ride", 1)
    assert sorted(scenario.scenario_key for scenario in load_scenarios(bundle)) == [
        "book_ride",
        "key-2",
    ]
    assert opened == []


@pytest.mark.parametrize(
    "documents",
    [
        [("a", {"scenario_key": "same"}), ("b", {"scenario_key": "same"})],
        [("same", {"folder": "f1"}), ("same", {"folder": "f2"})],
    ],
)
def test_certify_only_rejects_scenarios_sharing_a_key(
    tmp_path, monkeypatch, capsys, documents
) -> None:
    source, authoring, job_path = _assembled(tmp_path, {})
    for name, document in documents:
        _scenario(authoring, name, ["works"], **document)
    opened = _forbid_models(monkeypatch)
    calls: list[str] = []
    _use_validator(monkeypatch, _certifying_validate(calls))

    assert (
        _hosted(
            tmp_path,
            monkeypatch,
            _argv(source, authoring, job_path, tmp_path / "bundle"),
        )
        == 78
    )
    assert "share scenario_key 'same'" in capsys.readouterr().err
    assert calls == []
    assert opened == []


@pytest.mark.parametrize("name", ["../escape", "..", "a/b"])
def test_certify_only_rejects_a_scenario_name_outside_scenarios(
    tmp_path, monkeypatch, capsys, name
) -> None:
    source, authoring, job_path = _assembled(tmp_path, {"one": ["works"]})
    _scenario(authoring, name, ["works"], folder="escaping")
    opened = _forbid_models(monkeypatch)
    _use_validator(monkeypatch, _certifying_validate([]))

    assert (
        _hosted(
            tmp_path,
            monkeypatch,
            _argv(source, authoring, job_path, tmp_path / "bundle"),
        )
        == 78
    )
    assert f"escaping: invalid scenario name {name!r}" in capsys.readouterr().err
    assert not (tmp_path / "escape").exists()
    assert opened == []


@pytest.mark.parametrize(
    ("catalogue", "message"),
    [
        (None, "sub_goals.json is missing from the environment"),
        ("", "sub_goals.json is empty"),
        ("{}", "sub_goals.json defines no sub_goals"),
    ],
)
def test_certify_only_requires_a_sub_goal_catalogue(
    tmp_path, monkeypatch, capsys, catalogue, message
) -> None:
    source, authoring, job_path = _assembled(tmp_path, {"one": ["works"]})
    if catalogue is None:
        (authoring / "sub_goals.json").unlink()
    else:
        (authoring / "sub_goals.json").write_text(catalogue, encoding="utf-8")
    _forbid_models(monkeypatch)

    assert (
        _hosted(
            tmp_path,
            monkeypatch,
            _argv(source, authoring, job_path, tmp_path / "bundle"),
        )
        == 78
    )
    assert message in capsys.readouterr().err


def test_certify_only_invalid_job_exits_78(tmp_path, monkeypatch, capsys) -> None:
    source, authoring, job_path = _assembled(tmp_path, {"one": ["works"]})
    document = json.loads(job_path.read_text())
    job_path.write_text(json.dumps({**document, "scenario_count": 0}))
    _forbid_models(monkeypatch)

    assert (
        _hosted(
            tmp_path,
            monkeypatch,
            _argv(source, authoring, job_path, tmp_path / "bundle"),
        )
        == 78
    )
    err = capsys.readouterr().err.strip().splitlines()
    assert len(err) == 1
    assert "Certify-only: invalid job document: ValidationError:" in err[0]


def test_certify_only_fails_when_no_saved_invariant_still_applies(
    tmp_path, monkeypatch, capsys
) -> None:
    source, authoring, job_path = _assembled(
        tmp_path, {"one": ["works"], "two": ["gone"]}
    )
    evidence = [{"path": "agent.py", "quote": "x" * 20, "sha256": "0" * 64}]
    (authoring / ARTIFACT).write_text(
        json.dumps(
            {
                "checks": [
                    {
                        "name": "orphaned",
                        "violations_sql": "SELECT 1 WHERE false",
                        "evidence": evidence,
                        "scenarios": ["two"],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    opened = _forbid_models(monkeypatch)
    calls: list[str] = []
    _use_validator(monkeypatch, _certifying_validate(calls))

    assert (
        _hosted(
            tmp_path,
            monkeypatch,
            _argv(source, authoring, job_path, tmp_path / "bundle"),
        )
        == 78
    )
    assert (
        "no saved source-data invariant applies to the scenarios left in the suite"
        in capsys.readouterr().err
    )
    assert calls == []
    assert opened == []


def test_certify_only_never_reads_provider_credentials(tmp_path, monkeypatch) -> None:
    source, authoring, job_path = _assembled(tmp_path, {"one": ["works"]})
    opened = _forbid_models(monkeypatch)
    _use_validator(monkeypatch, _certifying_validate([]))
    target = tmp_path / "target-secrets.json"
    target.write_text('{"VAPI_API_KEY": "secret"}', encoding="utf-8")
    argv = _argv(source, authoring, job_path, tmp_path / "bundle") + [
        "--target-secrets",
        str(target),
        "--provider-profile-cache",
        str(tmp_path / "absent-profile.json"),
    ]

    assert _hosted(tmp_path, monkeypatch, argv) == 0

    assert not target.exists()
    assert not (tmp_path / "absent-profile.json").exists()
    assert opened == []


def _real_runtime(
    tmp_path: Path, monkeypatch, state: dict, authoring: Path | None = None
) -> None:
    """Fake only the process boundary; validate_once and the invariant review stay real.

    With ``authoring``, its chat contract gets an HTTP ingress whose probe passes.
    """
    from fi.alk.harness import chat_readiness, hosted_entrypoint, outbound, process_runtime

    if authoring is not None:
        contract = json.loads((authoring / "contract.json").read_text(encoding="utf-8"))
        contract["runtime"] = {
            "interface": {"kind": "http", "port": 8080, "path": "/chat"}
        }
        (authoring / "contract.json").write_text(json.dumps(contract), encoding="utf-8")

        async def ingress(**_kwargs):
            return None

        monkeypatch.setattr(chat_readiness, "probe_chat_ingress", ingress)

    secrets = tmp_path / "runtime-secrets.json"
    secrets.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(
        runtime_validation,
        "validate_once",
        partial(runtime_validation.validate_once, secrets_path=secrets),
    )
    monkeypatch.setattr(
        outbound,
        "load_capabilities",
        lambda *, unlink: SimpleNamespace(attempt_id="test", expires_at=None),
    )

    class Provider:
        def __init__(self, **kwargs):
            pass

        async def provision(self, *args, work_directory, **kwargs):
            artifacts = work_directory / "artifacts"
            artifacts.mkdir(parents=True, exist_ok=True)
            (artifacts / "build.json").write_text('{"conformance": true}')
            endpoint = SimpleNamespace(address="http://127.0.0.1:1")
            return [SimpleNamespace(endpoints={"target_http": endpoint}, world_index=0)]

        async def reset(self, *args, **kwargs):
            return None

        async def clone_world_database(self, *args, **kwargs):
            return None

        async def close(self, **kwargs):
            return None

    class World:
        def read_only(self):
            return self

        def state(self):
            return state

        def query(self, sql):
            return []

        def checkpoint(self):
            return "baseline"

        def revert(self, checkpoint):
            return None

    class Factory:
        def __init__(self, work, bundle):
            pass

        async def create(self, *args, **kwargs):
            return World()

    monkeypatch.setattr(process_runtime, "ProcessRuntimeProvider", Provider)
    monkeypatch.setattr(hosted_entrypoint, "ProcessWorldFactory", Factory)


def test_certify_only_runs_the_real_runtime_gate_without_a_model(
    tmp_path, monkeypatch
) -> None:
    source, authoring, job_path = _assembled(tmp_path, {"one": ["works"]})
    opened = _forbid_models(monkeypatch)
    _real_runtime(tmp_path, monkeypatch, state={}, authoring=authoring)
    bundle = tmp_path / "bundle"

    assert (
        _hosted(tmp_path, monkeypatch, _argv(source, authoring, job_path, bundle)) == 0
    )

    assert opened == []
    certificate = json.loads((authoring / "runtime-validation.json").read_text())
    assert certificate["status"] == "certified"
    frozen = load_bundle_v2(authoring / "generic-harness" / "certified-bundle")
    assert load_bundle_v2(bundle).digest == frozen.digest
    assert (bundle.parent / "runtime-validation.json").is_file()
    assert json.loads((authoring / ARTIFACT).read_text())["status"] == "not_applicable"


def test_certify_only_accepts_a_plus_python_version_saved_by_an_earlier_kit(
    tmp_path, monkeypatch
) -> None:
    """Stands in for a bundle an earlier kit authored: it copied README wording into runtime.version."""
    from fi.alk.harness import generated_runtime

    source, authoring, job_path = _assembled(tmp_path, {"one": ["works"]})
    opened = _forbid_models(monkeypatch)
    _real_runtime(tmp_path, monkeypatch, state={}, authoring=authoring)
    contract = json.loads((authoring / "contract.json").read_text(encoding="utf-8"))
    contract["runtime"]["version"] = "3.10+"
    (authoring / "contract.json").write_text(json.dumps(contract), encoding="utf-8")
    seen: list[str] = []
    real = generated_runtime._python_language_version

    def spy(root, configured, **kwargs):
        seen.append(configured)
        return real(root, configured, **kwargs)

    monkeypatch.setattr(bundle_author, "_python_language_version", spy)
    monkeypatch.setattr(generated_runtime, "_python_language_version", spy)
    bundle = tmp_path / "bundle"

    assert (
        _hosted(tmp_path, monkeypatch, _argv(source, authoring, job_path, bundle)) == 0
    )

    assert opened == []
    assert "3.10+" in seen
    certificate = json.loads((authoring / "runtime-validation.json").read_text())
    assert certificate["status"] == "certified"


def test_certify_only_asks_for_the_tools_the_qualifying_chat_did_not_show_once(tmp_path, monkeypatch) -> None:
    from fi.alk.harness import tool_routing

    source, authoring, job_path = _assembled(tmp_path, {"one": ["works"]})
    _forbid_models(monkeypatch)
    _real_runtime(tmp_path, monkeypatch, state={}, authoring=authoring)
    asked = []

    async def request_uncovered_tools(**kwargs):
        asked.append(kwargs["authoring"])

    monkeypatch.setattr(tool_routing, "request_uncovered_tools", request_uncovered_tools)

    assert _hosted(tmp_path, monkeypatch, _argv(source, authoring, job_path, tmp_path / "bundle")) == 0
    assert asked == [authoring]


@pytest.mark.parametrize(
    "failure,cause",
    [("agent_crashed", "agent_exited_before_ready"), ("chat_timed_out", "chat_target_timeout")],
)
def test_certify_only_rejection_records_the_closed_cause_and_no_guest_text(
    tmp_path, monkeypatch, failure, cause
) -> None:
    """Through the real runtime gate and repair loop: the cause survives, the text stays out."""
    from fi.alk.harness import chat_readiness, process_runtime
    from fi.alk.harness.job import FailureCause, FailureDomain

    source, authoring, job_path = _assembled(tmp_path, {"one": ["works"]})
    _forbid_models(monkeypatch)
    _real_runtime(tmp_path, monkeypatch, state={}, authoring=authoring)
    guest_text = "RuntimeError: HELD-BACK CASE"
    if failure == "agent_crashed":

        async def provision(self, *args, **kwargs):
            raise process_runtime.ProcessRuntimeError(
                "depends_on",
                "spawn_failed",
                f"agent: exited before started_check passed\n{guest_text}",
                process="agent",
                domain=FailureDomain.AGENT,
                cause=FailureCause.AGENT_EXITED_BEFORE_READY,
            )

        monkeypatch.setattr(process_runtime.ProcessRuntimeProvider, "provision", provision)
    else:

        async def ingress(**_kwargs):
            raise RuntimeValidationError(
                "environment", guest_text, cause=FailureCause.CHAT_TARGET_TIMEOUT
            )

        monkeypatch.setattr(chat_readiness, "probe_chat_ingress", ingress)

    assert (
        _hosted(tmp_path, monkeypatch, _argv(source, authoring, job_path, tmp_path / "bundle"))
        == 78
    )

    recorded = (tmp_path / "cause.json").read_text()
    payload = json.loads(recorded)
    assert payload["schema_version"] == 2
    assert payload["cause"] == cause
    assert set(payload) == {"schema_version", "cause", "kit_version"}
    assert "HELD-BACK" not in recorded


def test_certify_only_refuses_to_author_invariants_for_a_live_world_with_data(
    tmp_path, monkeypatch, capsys
) -> None:
    source, authoring, job_path = _assembled(tmp_path, {"one": ["works"]})
    opened = _forbid_models(monkeypatch)
    _real_runtime(
        tmp_path, monkeypatch, state={"users": [{"id": "u1"}]}, authoring=authoring
    )
    bundle = tmp_path / "bundle"

    assert (
        _hosted(tmp_path, monkeypatch, _argv(source, authoring, job_path, bundle)) == 78
    )

    assert opened == []
    assert "the live world has business tables" in capsys.readouterr().err
    history = json.loads(
        (authoring / "generic-harness" / "repair-history.json").read_text()
    )
    assert [item["action"] for item in history["decisions"]] == ["reject"]
    assert not bundle.exists()
    assert not (authoring / ARTIFACT).exists()


def _saved_world(authoring: Path, *, users: bool) -> None:
    """The environment's world.sqlite; with users, a world its recorded World IR lacks."""
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(authoring / "world.sqlite")) as connection:
        connection.execute("PRAGMA user_version = 1")
        if users:
            connection.execute("CREATE TABLE users (id TEXT PRIMARY KEY)")
            connection.execute("INSERT INTO users VALUES ('u1')")
        connection.commit()


def _recorded(authoring: Path) -> dict[str, bytes]:
    root = authoring / "generic-harness"
    return {
        name: (root / name).read_bytes()
        for name in ("source-model.json", "world-ir.json")
        if (root / name).is_file()
    }


def test_refresh_keeps_the_facts_of_the_agent_the_environment_was_built_from(
    tmp_path,
) -> None:
    source, authoring, job_path = _assembled(tmp_path, {"one": ["works"]})
    _saved_world(authoring, users=False)
    before = _recorded(authoring)

    notes = authoring_entrypoint._refresh_source_facts(
        _job(1), source.resolve(), authoring
    )

    assert notes == []
    assert _recorded(authoring) == before


def test_refresh_describes_another_agent_version_and_reseeds_the_saved_world(
    tmp_path,
) -> None:
    source, authoring, job_path = _assembled(tmp_path, {"one": ["works"]})
    _saved_world(authoring, users=False)
    (source / "agent.py").write_text("print('v2')\n", encoding="utf-8")

    notes = authoring_entrypoint._refresh_source_facts(
        _job(1), source.resolve(), authoring
    )

    store = GenericHarnessArtifactStore(authoring / "generic-harness")
    assert store.read_source_model().source_digest == "sha256:" + source_fingerprint(
        source
    )
    assert not (store.root / "world-ir.json").exists()
    assert len(notes) == 2


def test_refresh_keeps_the_world_ir_when_no_saved_world_can_replace_it(
    tmp_path,
) -> None:
    source, authoring, job_path = _assembled(tmp_path, {"one": ["works"]})
    (source / "agent.py").write_text("print('v2')\n", encoding="utf-8")
    world_ir = (authoring / "generic-harness" / "world-ir.json").read_bytes()

    authoring_entrypoint._refresh_source_facts(_job(1), source.resolve(), authoring)

    store = GenericHarnessArtifactStore(authoring / "generic-harness")
    assert store.read_source_model().source_digest == "sha256:" + source_fingerprint(
        source
    )
    assert (store.root / "world-ir.json").read_bytes() == world_ir


def test_refresh_drops_a_world_ir_the_saved_world_has_outgrown(tmp_path) -> None:
    source, authoring, job_path = _assembled(tmp_path, {"one": ["works"]})
    _saved_world(authoring, users=True)
    root = authoring / "generic-harness"
    model = (root / "source-model.json").read_bytes()

    authoring_entrypoint._refresh_source_facts(_job(1), source.resolve(), authoring)

    assert (root / "source-model.json").read_bytes() == model
    assert not (root / "world-ir.json").exists()


def test_refresh_keeps_a_world_ir_that_differs_from_a_clean_import(tmp_path) -> None:
    """A validation repair lives only in the World IR; the saved world still imports."""
    from fi.alk.harness.source_model import LogicalType
    from fi.alk.harness.world_ir import WorldRow, WorldTable, WorldValue

    source, authoring, job_path = _assembled(tmp_path, {"one": ["works"]})
    _saved_world(authoring, users=False)
    store = GenericHarnessArtifactStore(authoring / "generic-harness")
    repaired = WorldIR.create(
        source_model_fingerprint=store.read_source_model().fingerprint,
        tables=(
            WorldTable(
                source_name="users",
                rows=(
                    WorldRow(
                        identity="u1",
                        values={"id": WorldValue.present(LogicalType.STRING, "u1")},
                    ),
                ),
            ),
        ),
    )
    store.write_world_ir(repaired)
    before = _recorded(authoring)

    assert (
        authoring_entrypoint._refresh_source_facts(
            _job(1), source.resolve(), authoring
        )
        == []
    )
    assert _recorded(authoring) == before


def test_certify_only_validates_with_the_facts_of_the_agent_version_it_runs(
    tmp_path, monkeypatch
) -> None:
    source, authoring, job_path = _assembled(tmp_path, {"one": ["works"]})
    _saved_world(authoring, users=False)
    (source / "agent.py").write_text("print('v2')\n", encoding="utf-8")
    _forbid_models(monkeypatch)
    calls: list[str] = []
    certify = _certifying_validate(calls)
    seen: list[tuple[str, bool]] = []

    async def validate(job, source, authoring):
        store = GenericHarnessArtifactStore(authoring / "generic-harness")
        model = store.read_source_model()
        seen.append((model.source_digest, (store.root / "world-ir.json").exists()))
        # What the seed records once it has imported the saved world.
        store.write_world_ir(
            WorldIR.create(source_model_fingerprint=model.fingerprint, tables=())
        )
        return await certify(job, source, authoring)

    _use_validator(monkeypatch, validate)
    bundle = tmp_path / "bundle"

    assert (
        _hosted(tmp_path, monkeypatch, _argv(source, authoring, job_path, bundle)) == 0
    )

    assert seen == [("sha256:" + source_fingerprint(source), False)]
    bundled = SourceModel.model_validate_json(
        (bundle / "seed" / "source-model.json").read_text(encoding="utf-8")
    )
    assert bundled.source_digest == "sha256:" + source_fingerprint(source)


def _seed_real_postgres(dsn: str, name: str, bundle: Path) -> dict[str, int]:
    """Migrate and seed a fresh database from the bundle, as the world-db process does."""
    import uuid

    from fi.alk.harness import process_runtime as runtime

    psycopg = pytest.importorskip("psycopg")
    parameters = psycopg.conninfo.conninfo_to_dict(dsn)
    database = f"certify_{name}_{uuid.uuid4().hex[:8]}"
    manifest = load_bundle_v2(bundle)
    (store,) = manifest.seed.stores
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{database}"')
    try:
        target = psycopg.conninfo.make_conninfo(dsn, dbname=database)
        with psycopg.connect(target, autocommit=True) as connection:
            for migration in store.migrations:
                connection.execute((bundle / migration).read_text(encoding="utf-8"))
        for seed_file in store.seed_files:
            runtime.apply_seed_file(
                runtime.ManagedEngine.POSTGRES,
                bundle / seed_file,
                port=int(parameters.get("port", 5432)),
                dbname=database,
                credentials=runtime.EngineCredentials(
                    username=str(parameters["user"]),
                    password=str(parameters["password"]),
                ),
                process_name="world-db",
                sync_run=lambda *args, **kwargs: pytest.fail("must not run psql"),
                source_digest=manifest.provenance.source_digest,
            )
        with psycopg.connect(target) as connection:
            return {
                table: connection.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
                for table in ("users", "otp_codes")
                if connection.execute("SELECT to_regclass(%s)", (table,)).fetchone()[0]
            }
    finally:
        with psycopg.connect(dsn, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)')


def _rebuilt_for_v2(tmp_path: Path) -> tuple[Path, Path, Path]:
    """An environment built from source v1, whose world a later rebuild extended for v2."""
    import sqlite3
    from contextlib import closing

    v1, authoring, _ = _assembled(tmp_path, {"one": ["works"]})
    (v1 / "db" / "schema.sql").write_text(
        "CREATE TABLE users (id TEXT PRIMARY KEY, name TEXT NOT NULL);\n",
        encoding="utf-8",
    )
    store = GenericHarnessArtifactStore(authoring / "generic-harness")
    model = SourceModel.create(
        source_digest="sha256:" + source_fingerprint(v1), engine="none"
    )
    store.write_source_model(model)
    store.write_world_ir(
        WorldIR.create(source_model_fingerprint=model.fingerprint, tables=())
    )
    v2 = tmp_path / "source-v2"
    shutil.copytree(v1, v2)
    (v2 / "db" / "schema.sql").write_text(
        "CREATE TABLE users (id TEXT PRIMARY KEY, name TEXT NOT NULL);\n"
        "CREATE TABLE otp_codes (id TEXT PRIMARY KEY, "
        "user_id TEXT NOT NULL REFERENCES users(id), code TEXT NOT NULL);\n",
        encoding="utf-8",
    )
    with closing(sqlite3.connect(authoring / "world.sqlite")) as connection:
        connection.execute("CREATE TABLE users (id TEXT, name TEXT)")
        connection.execute("CREATE TABLE otp_codes (id TEXT, user_id TEXT, code TEXT)")
        connection.execute("INSERT INTO users VALUES ('u1', 'Ada')")
        connection.execute("INSERT INTO otp_codes VALUES ('o1', 'u1', '0000')")
        connection.commit()
    return v1, v2, authoring


@pytest.mark.parametrize("run", ["v2", "v2_unrefreshed", "v1_rollback"])
def test_real_postgres_seeds_the_saved_world_for_the_agent_version_run(
    tmp_path, run: str
) -> None:
    dsn = os.environ.get("ALK_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("set ALK_TEST_POSTGRES_DSN to run the real seed test")
    from fi.alk.harness.process_runtime import ProcessRuntimeError

    v1, v2, authoring = _rebuilt_for_v2(tmp_path)
    source = v1 if run == "v1_rollback" else v2
    if run != "v2_unrefreshed":
        authoring_entrypoint._refresh_source_facts(_job(1), source, authoring)
    bundle = tmp_path / "bundle"
    bundle_author.author_bundle_v2(
        source=source, job=_job(1), authoring=authoring, output=bundle
    )

    if run == "v2":
        assert _seed_real_postgres(dsn, run, bundle) == {"users": 1, "otp_codes": 1}
        return
    with pytest.raises(ProcessRuntimeError) as raised:
        _seed_real_postgres(dsn, run, bundle)
    expected = {
        "v2_unrefreshed": ("source_model_digest_conflict", None),
        "v1_rollback": ("unknown_table", "otp_codes"),
    }[run]
    assert [
        (item.code, item.location.table if item.location else None)
        for item in raised.value.diagnostics
    ] == [expected]


def _recorded_source_model(dsn: str, source: Path, schema: str) -> SourceModel:
    """The source model a build recorded: the source schema and the sentinel, no other harness table."""
    import uuid

    from fi.alk.harness.source_schema.postgres import inspect_postgres

    psycopg = pytest.importorskip("psycopg")
    database = f"recorded_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{database}"')
    try:
        target = psycopg.conninfo.make_conninfo(dsn, dbname=database)
        with psycopg.connect(target, autocommit=True) as connection:
            connection.execute(
                "CREATE TABLE harness_seed_sentinel (id text PRIMARY KEY);\n" + schema
            )
            return inspect_postgres(
                connection, source_digest="sha256:" + source_fingerprint(source)
            )
    finally:
        with psycopg.connect(dsn, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)')


@pytest.mark.parametrize("seed", ["world.sqlite", "world-ir.json"])
def test_real_postgres_recertifies_an_environment_from_its_own_archive(
    tmp_path, seed: str
) -> None:
    """A re-certify seeds the world the first certify sealed, beside the harness's tables."""
    import sqlite3
    from contextlib import closing

    from fi.alk.harness.world_import.sqlite import import_sqlite_world

    dsn = os.environ.get("ALK_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("set ALK_TEST_POSTGRES_DSN to run the real seed test")
    schema = "CREATE TABLE users (id TEXT PRIMARY KEY, name TEXT NOT NULL);\n"
    source, authoring, _ = _assembled(tmp_path, {"one": ["works"]})
    (source / "db" / "schema.sql").write_text(schema, encoding="utf-8")
    with closing(sqlite3.connect(authoring / "world.sqlite")) as connection:
        connection.execute("CREATE TABLE users (id TEXT, name TEXT)")
        connection.execute("INSERT INTO users VALUES ('u1', 'Ada')")
        connection.commit()
    store = GenericHarnessArtifactStore(authoring / "generic-harness")
    store.write_source_model(_recorded_source_model(dsn, source, schema))
    first = tmp_path / "first"
    bundle_author.author_bundle_v2(
        source=source, job=_job(1), authoring=authoring, output=first
    )
    assert _seed_real_postgres(dsn, "first", first) == {"users": 1}

    if seed == "world-ir.json":
        with closing(sqlite3.connect(authoring / "world.sqlite")) as connection:
            imported = import_sqlite_world(
                connection, store.read_source_model(), validate=False
            )
        store.write_world_ir(imported.world)
    again = tmp_path / "again"
    bundle_author.author_bundle_v2(
        source=source, job=_job(1), authoring=authoring, output=again
    )
    (sealed,) = load_bundle_v2(again).seed.stores
    assert any(path.endswith(seed) for path in sealed.seed_files)
    assert _seed_real_postgres(dsn, "again", again) == {"users": 1}


def _rebuilt_voice_environment(tmp_path: Path, agent_code: str):
    """An environment a nudge rebuild renamed geocode_address to search_places in.

    Only the first build recorded entrypoints, so the rename leaves geocode_address's behind
    and search_places without one.
    """
    source, authoring, job_path = _assembled(tmp_path, {"one": ["works"]})
    (source / "agent.py").write_text(agent_code, encoding="utf-8")
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "agent": "rides",
                "modality": "voice",
                "real_use_cases": ["book a ride"],
                "runtime": {"language": "python", "command": ["python", "agent.py"]},
                "data_store": {"kind": "in_process"},
                "tools": [{"name": "book_ride"}, {"name": "search_places"}],
                "tool_entrypoints": [
                    {"tool": "geocode_address", "mode": "service", "endpoint": "geo"},
                    {"tool": "book_ride", "mode": "service", "endpoint": "book"},
                ],
            }
        ),
        encoding="utf-8",
    )
    return source, authoring, job_path


_RIDE_AGENT = (
    "class RideAgent:\n"
    "    async def search_places(self, text): ...\n"
    "    async def book_ride(self): ...\n"
)


def test_certify_only_certifies_tools_a_rebuild_added_to_a_voice_worker(
    tmp_path, monkeypatch, capsys
) -> None:
    source, authoring, job_path = _rebuilt_voice_environment(tmp_path, _RIDE_AGENT)
    opened = _forbid_models(monkeypatch)
    _real_runtime(tmp_path, monkeypatch, state={})
    bundle = tmp_path / "bundle"

    code = _hosted(tmp_path, monkeypatch, _argv(source, authoring, job_path, bundle))

    err = capsys.readouterr().err
    assert code == 0, err
    assert opened == []
    assert "entrypoints dropped for tools the contract no longer has: geocode_address" in err
    contract = json.loads((authoring / "contract.json").read_text())
    assert [entry["tool"] for entry in contract["tool_entrypoints"]] == ["book_ride"]
    assert load_bundle_v2(bundle).digest == load_bundle_v2(
        authoring / "generic-harness" / "certified-bundle"
    ).digest


def test_certify_only_rejects_a_tool_the_runs_source_does_not_define(
    tmp_path, monkeypatch, capsys
) -> None:
    source, authoring, job_path = _rebuilt_voice_environment(
        tmp_path, "class RideAgent:\n    async def book_ride(self): ...\n"
    )
    _forbid_models(monkeypatch)
    _real_runtime(tmp_path, monkeypatch, state={})
    bundle = tmp_path / "bundle"

    assert (
        _hosted(tmp_path, monkeypatch, _argv(source, authoring, job_path, bundle)) == 78
    )

    # The tool and its reason, in the message the platform keeps.
    assert "Tool contract certification rejected: search_places (the submitted source defines no search_places)" in (
        capsys.readouterr().err
    )
    assert not bundle.exists()
    # The contract it was certified from and each reason, kept with the process logs the platform stores.
    kept = json.loads((authoring / "generic-harness" / "process-logs" / "tool-certification-rejected.log").read_text())
    assert kept["rejected"] == {"search_places": "the submitted source defines no search_places"}
    assert "search_places" in kept["tools"] and "tool_entrypoints" in kept and "workers" in kept


def test_refresh_leaves_a_contract_whose_entrypoints_all_have_tools_untouched(
    tmp_path,
) -> None:
    source, authoring, job_path = _rebuilt_voice_environment(tmp_path, _RIDE_AGENT)
    contract = json.loads((authoring / "contract.json").read_text())
    contract["tool_entrypoints"] = contract["tool_entrypoints"][1:]
    (authoring / "contract.json").write_text(json.dumps(contract), encoding="utf-8")
    before = (authoring / "contract.json").read_bytes()

    notes = authoring_entrypoint._refresh_source_facts(
        _job(1), source.resolve(), authoring
    )

    assert (authoring / "contract.json").read_bytes() == before
    assert not any("entrypoints" in note for note in notes)


def _prove_only_argv(source: Path, authoring: Path, job_path: Path, *extra: str) -> list[str]:
    return [str(job_path), "--source", str(source), "--output", str(authoring), "--prove-only", *extra]


@pytest.mark.parametrize("live_pass_fails", [False, True])
def test_prove_only_proves_on_the_sealed_runtime_then_offline(tmp_path, monkeypatch, live_pass_fails):
    from fi.alk.harness import live_proof
    from fi.alk.harness import prove_suite as prove_suite_module

    authoring = tmp_path / "authoring"
    authoring.mkdir()
    job_path = tmp_path / "job.json"
    job_path.write_text(_job(1).model_dump_json(), encoding="utf-8")
    # An earlier job's live results: the requested case may have been edited since.
    live_proof.write_live(authoring, {"case_a": {"assumed": ["stale"]}, "case_b": {"assumed": []}})
    seen: dict[str, object] = {}

    async def on_sealed_runtime(job, source, tree, *, keys, until):
        seen["live_pass"] = (keys, until, live_proof.load_live(tree))
        if live_pass_fails:
            raise RuntimeError("the sealed runtime did not start")
        live_proof.write_live(tree, {"case_a": {"assumed": []}})
        return {"case_a": {"assumed": []}}

    def offline(tree, output, *, deadline_at=None, keys=None, budget=1200, agent_document=None):
        seen["offline"] = (keys, deadline_at, output, live_proof.load_live(tree))
        seen["agent_document"] = agent_document
        return {}

    monkeypatch.setattr(runtime_validation, "prove_on_sealed_runtime", on_sealed_runtime)
    monkeypatch.setattr(prove_suite_module, "prove_suite", offline)
    _forbid_models(monkeypatch)

    status = authoring_entrypoint.main(
        _prove_only_argv(
            tmp_path, authoring, job_path, "--keys", "case_a", "--deadline-at", "10000",
            "--agent-document", str(tmp_path / "agent.json"),
        )
    )

    assert status == 0
    # The agent version's tools reach the offline pass, which bounds each case by them.
    assert seen["agent_document"] == tmp_path / "agent.json"
    assert seen["live_pass"] == ({"case_a"}, 10000 - 600, {"case_b": {"assumed": []}})
    keys, deadline_at, output, live = seen["offline"]
    assert (keys, deadline_at, output) == ({"case_a"}, 10000, authoring / "scenario-proofs.json")
    expected = {"case_b": {"assumed": []}} if live_pass_fails else {"case_a": {"assumed": []}, "case_b": {"assumed": []}}
    assert live == expected
    # A live pass that never ran leaves the asked case unplayed, with why, for the offline pass to read.
    unplayed = live_proof.load_unplayed(authoring)
    assert unplayed == ({"case_a": "RuntimeError: the sealed runtime did not start"} if live_pass_fails else {})


def _sealed_tree(tmp_path: Path, monkeypatch, capabilities: dict, kind=None) -> Path:
    from fi.alk.harness import bundle_v2
    from fi.alk.harness.bundle_v2 import RuntimeKindV2

    authoring = tmp_path / "authoring"
    bundle = authoring / "environment-bundle"
    bundle.mkdir(parents=True)
    (bundle / "contract.json").write_text(
        json.dumps(
            {
                "tools": [{"name": "lookup_order"}, {"name": "refund_order"}],
                "tool_entrypoints": [
                    {"tool": "lookup_order", "mode": "service", "endpoint": "lookup"},
                    {"tool": "refund_order", "mode": "service", "endpoint": "refund"},
                ],
            }
        ),
        encoding="utf-8",
    )
    manifest = SimpleNamespace(
        runtime=SimpleNamespace(kind=kind or RuntimeKindV2.PROCESS),
        capabilities=capabilities,
        metadata={},
    )
    monkeypatch.setattr(bundle_v2, "load_bundle_v2", lambda path: manifest)
    return authoring


def test_prove_on_sealed_runtime_plays_the_cases_on_the_started_bundle(tmp_path, monkeypatch):
    from fi.alk.harness import hosted_entrypoint, live_proof

    from test_negative_controls import Stack
    from proof_world import REFUND_CATALOGUE, catalogue, refund_case

    authoring = _sealed_tree(tmp_path, monkeypatch, {"tool_proxy": object(), "target_http": object()})
    secrets = tmp_path / "secrets.json"
    secrets.write_text("{}", encoding="utf-8")
    stack = Stack()
    started: list[str] = []

    async def provision(manifest, *, source, bundle_dir, work_directory, instances):
        # The sealed bundle, copied inside the runtime's own work directory, the only one its users may pass through.
        assert bundle_dir.parent == work_directory and (bundle_dir / "contract.json").is_file()
        started.append(bundle_dir.name)
        return [stack]

    async def close(*, work_directory):
        started.append("closed")

    stack.provision, stack.close = provision, close
    monkeypatch.setattr(runtime_validation, "_runtime_provider", lambda *args, **kwargs: stack)
    monkeypatch.setattr(hosted_entrypoint, "ProcessWorldFactory", lambda work, bundle: stack)
    monkeypatch.setattr(live_proof, "load_scenarios", lambda path: [refund_case()])
    monkeypatch.setattr(live_proof, "load_catalogue", lambda path: catalogue(**REFUND_CATALOGUE))
    monkeypatch.setattr(live_proof, "_digest", lambda world: repr(sorted(world.state()["refunds"])))

    results = asyncio.run(
        runtime_validation.prove_on_sealed_runtime(_job(1), tmp_path, authoring, secrets_path=secrets)
    )

    assert started == ["bundle", "closed"]
    assert results["refund_case"]["assumed"] == []
    assert live_proof.load_live(authoring)["refund_case"] == results["refund_case"]
    # Only the requested cases are played, within the budget.
    for options in ({"keys": {"another_case"}}, {"until": 0.0}):
        assert asyncio.run(
            runtime_validation.prove_on_sealed_runtime(_job(1), tmp_path, authoring, secrets_path=secrets, **options)
        ) == {}
    # The case the budget kept it from playing is recorded unplayed, with why; a case played since clears it.
    assert live_proof.load_unplayed(authoring) == {"refund_case": live_proof.BUDGET_SPENT}
    asyncio.run(runtime_validation.prove_on_sealed_runtime(_job(1), tmp_path, authoring, secrets_path=secrets))
    assert live_proof.load_unplayed(authoring) == {}


@pytest.mark.parametrize("compose", [False, True])
def test_prove_on_sealed_runtime_starts_nothing_without_a_tool_server(tmp_path, monkeypatch, compose):
    from fi.alk.harness.bundle_v2 import RuntimeKindV2

    capabilities = {"tool_proxy": object()} if compose else {"target_http": object()}
    authoring = _sealed_tree(
        tmp_path, monkeypatch, capabilities, kind=RuntimeKindV2.COMPOSE if compose else None
    )

    def no_provider(*args, **kwargs):
        raise AssertionError("no runtime may start when no tool can be played on it")

    monkeypatch.setattr(runtime_validation, "_runtime_provider", no_provider)
    assert asyncio.run(runtime_validation.prove_on_sealed_runtime(_job(1), tmp_path, authoring)) == {}


def _subfolder_certify(tmp_path: Path, subfolder: str, recorded: str | None):
    """An assembled environment whose repository holds two agents, saved through the real save."""
    from fi.alk.harness.job import RepositorySource, SourceKind, SourceVisibility
    from fi.alk.harness.tools import accept_contract

    source, authoring, job_path = _assembled(tmp_path, {"one": ["works"]})
    for name in ("a", "b"):
        (source / "agents" / name).mkdir(parents=True)
        (source / "agents" / name / "agent.py").write_text("print('ok')\n")
    if recorded is not None:
        saved = accept_contract(
            {
                "agent": "pair",
                "real_use_cases": ["order"],
                "tools": [{"name": "add", "args": ["item_id"]}],
            },
            authoring,
            source_root=source,
            subfolder=recorded,
        )
        assert not saved.get("is_error")
    job = _job(1).model_copy(
        update={
            "source": RepositorySource(
                kind=SourceKind.GITHUB,
                repository="acme/agents",
                commit_sha="a" * 40,
                visibility=SourceVisibility.PUBLIC,
                subfolder=subfolder,
            )
        }
    )
    job_path.write_text(job.model_dump_json(indent=2), encoding="utf-8")
    return source, authoring, job_path


def _written_failure(authoring: Path) -> dict:
    return json.loads((authoring / "failure.json").read_text())


def test_bad_subfolder_writes_failure(tmp_path, monkeypatch) -> None:
    source, authoring, job_path = _subfolder_certify(tmp_path, "agents/missing", None)
    opened = _forbid_models(monkeypatch)
    calls: list[str] = []
    _use_validator(monkeypatch, _certifying_validate(calls))

    code = _hosted(
        tmp_path, monkeypatch, _argv(source, authoring, job_path, tmp_path / "bundle")
    )

    assert code == 78
    failure = _written_failure(authoring)
    assert (failure["domain"], failure["stage"], failure["code"], failure["retryable"]) == (
        "agent",
        "acquiring_source",
        "subfolder_not_found",
        False,
    )
    assert calls == [] and opened == []


def test_contract_from_another_folder_writes_failure(tmp_path, monkeypatch) -> None:
    source, authoring, job_path = _subfolder_certify(tmp_path, "agents/b", "agents/a")
    calls: list[str] = []
    _use_validator(monkeypatch, _certifying_validate(calls))

    code = _hosted(
        tmp_path, monkeypatch, _argv(source, authoring, job_path, tmp_path / "bundle")
    )

    assert code == 78
    failure = _written_failure(authoring)
    assert failure["code"] == "subfolder_not_found"
    assert failure["details"] == {"subfolder": "agents/b", "built_from": "agents/a"}
    assert calls == []


@pytest.mark.parametrize("runtime", ["absent", "null"])
def test_contract_without_runtime_writes_failure(tmp_path, monkeypatch, runtime) -> None:
    source, authoring, job_path = _subfolder_certify(tmp_path, "agents/a", None)
    contract = json.loads((authoring / "contract.json").read_text())
    contract.pop("runtime", None)
    if runtime == "null":
        contract["runtime"] = None
    (authoring / "contract.json").write_text(json.dumps(contract), encoding="utf-8")
    calls: list[str] = []
    _use_validator(monkeypatch, _certifying_validate(calls))

    code = _hosted(
        tmp_path, monkeypatch, _argv(source, authoring, job_path, tmp_path / "bundle")
    )

    assert code == 78
    failure = _written_failure(authoring)
    assert failure["code"] == "subfolder_not_found"
    assert failure["details"] == {"subfolder": "agents/a", "built_from": ""}
    assert calls == []


def test_matching_folder_passes(tmp_path, monkeypatch) -> None:
    source, authoring, job_path = _subfolder_certify(tmp_path, "agents/a", "agents/a")
    reached: list[str] = []

    async def validated(*args, **kwargs):
        reached.append("validate")

    monkeypatch.setattr(runtime_validation, "validate_and_repair", validated)
    monkeypatch.setattr(
        authoring_entrypoint, "_prepare_source_data_invariants", lambda *args, **kwargs: []
    )
    monkeypatch.setattr(
        bundle_author, "_reuse_certified_bundle", lambda **kwargs: object()
    )

    code = _hosted(
        tmp_path, monkeypatch, _argv(source, authoring, job_path, tmp_path / "bundle")
    )

    assert code == 0
    assert reached == ["validate"]
    assert not (authoring / "failure.json").exists()


def test_a_kept_rejected_certification_is_cut_to_the_kept_size_without_splitting_a_character(
    tmp_path, monkeypatch
) -> None:
    from fi.alk.harness import outbound
    from fi.alk.harness.authoring_runtime_validation import _KEPT_LOG_BYTES, keep_rejected_certification
    from fi.alk.harness.contract import AgentContract

    # Text whose byte cap falls in the middle of a two-byte character.
    monkeypatch.setattr(outbound, "redact_outbound_text", lambda text: "a" + "é" * _KEPT_LOG_BYTES)
    keep_rejected_certification(tmp_path, AgentContract(agent="returns"), {"get_order": "no seam"})
    kept = (tmp_path / "tool-certification-rejected.log").read_bytes()
    assert 0 < len(kept) <= _KEPT_LOG_BYTES
    kept.decode("utf-8")


def _in_memory_environment(tmp_path: Path) -> tuple[Path, Path]:
    """An in-memory agent's built environment: no source schema, its world in world.sqlite."""
    import sqlite3

    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text(
        "ORDERS = {}\n\n\ndef look_up(order_id):\n    return ORDERS.get(order_id)\n",
        encoding="utf-8",
    )
    authoring = tmp_path / "built"
    authoring.mkdir()
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "modality": "chat",
                "tools": [{"name": "look_up", "description": "Look up an order."}],
                "data_store": {"kind": "in_process"},
                "tool_entrypoints": [
                    {"tool": "look_up", "mode": "import", "module": "agent", "callable": "look_up"}
                ],
            }
        ),
        encoding="utf-8",
    )
    # An empty handlers folder: the compile seals each tool's binding into it.
    (authoring / "handlers").mkdir()
    (authoring / "sub_goals.json").write_text(
        Catalogue(sub_goals=[SubGoal(name="works", check=_CHECK)]).model_dump_json(),
        encoding="utf-8",
    )
    (authoring / "actors.json").write_text('{"actors": []}\n', encoding="utf-8")
    artifact_root = authoring / "generic-harness"
    artifact_root.mkdir()
    source_model = SourceModel.create(
        source_digest="sha256:" + source_fingerprint(source), engine="postgres"
    )
    world = WorldIR.create(source_model_fingerprint=source_model.fingerprint, tables=())
    (artifact_root / "source-model.json").write_text(
        source_model.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )
    (artifact_root / "world-ir.json").write_text(
        world.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )
    sqlite3.connect(authoring / "world.sqlite").close()
    _scenario(authoring, "one", ["works"])
    return source, authoring


def _uploaded(tmp_path: Path, authoring: Path, sealed: Path, digest: str) -> tuple[Path, Path]:
    """What the platform stages for an uploaded bundle: the client's authoring inputs plus the
    sealed bundle, and a certify job flagged as a provided bundle."""
    uploaded = tmp_path / "uploaded"
    uploaded.mkdir()
    shutil.copy2(authoring / "contract.json", uploaded / "contract.json")
    shutil.copytree(authoring / "scenarios", uploaded / "scenarios")
    shutil.copytree(sealed, uploaded / "environment-bundle")
    job = _job(1).model_dump(mode="json")
    job["metadata"].update({"provided_bundle": True, "bundle_digest": digest})
    job_path = tmp_path / "provided-job.json"
    job_path.write_text(json.dumps(job), encoding="utf-8")
    return uploaded, job_path


def _sealed_in_memory_bundle(
    tmp_path: Path, monkeypatch, calls: list[str]
) -> tuple[Path, Path, Path, str]:
    """Seal an in-memory environment as a local build does; ``calls`` then records only later
    validations (one validator stays installed for the whole test)."""
    source, authoring = _in_memory_environment(tmp_path)
    job_path = tmp_path / "built-job.json"
    # A local build: the platform later re-certifies it from an uploaded archive instead.
    built = _job(1).model_dump(mode="json")
    built.update(
        execution="local", source={"kind": "local_repository", "local_path": str(source)}
    )
    job_path.write_text(json.dumps(built), encoding="utf-8")
    sealed = tmp_path / "sealed"
    _use_validator(monkeypatch, _certifying_validate(calls))
    assert _hosted(tmp_path, monkeypatch, _argv(source, authoring, job_path, sealed)) == 0
    calls.clear()
    return source, authoring, sealed, load_bundle_v2(sealed).digest


def test_provided_in_memory_bundle_certifies_from_its_own_seed(tmp_path, monkeypatch) -> None:
    calls: list[str] = []
    source, authoring, sealed, digest = _sealed_in_memory_bundle(tmp_path, monkeypatch, calls)
    assert load_bundle_v2(sealed).seed.stores[0].seed_files == ["seed/world-ir.json"]
    uploaded, job_path = _uploaded(tmp_path, authoring, sealed, digest)
    assert not (uploaded / "world.sqlite").exists()
    assert not (uploaded / "generic-harness").exists()
    assert not (uploaded / "sub_goals.json").exists()
    opened = _forbid_models(monkeypatch)
    recertified = tmp_path / "recertified"
    # The sandbox holds the same source under another folder name.
    guest_source = tmp_path / "work" / "source"
    shutil.copytree(source, guest_source)

    assert (
        _hosted(tmp_path, monkeypatch, _argv(guest_source, uploaded, job_path, recertified)) == 0
    )

    assert calls == ["validate"]
    # Re-certifying reproduces the uploaded bundle byte for byte.
    assert "handlers/look_up.py" in load_bundle_v2(sealed).provenance.adopted_files
    assert load_bundle_v2(sealed).provenance.source_kind == "local_repository"
    assert load_bundle_v2(recertified).digest == digest
    # Nothing of the seeded world is created beside the bundle.
    assert not (uploaded / "world.sqlite").exists()
    assert opened == []


def test_provided_bundle_with_an_edited_seed_fails_before_certification(
    tmp_path, monkeypatch, capsys
) -> None:
    calls: list[str] = []
    source, authoring, sealed, digest = _sealed_in_memory_bundle(tmp_path, monkeypatch, calls)
    uploaded, job_path = _uploaded(tmp_path, authoring, sealed, digest)
    world = uploaded / "environment-bundle" / "seed" / "world-ir.json"
    world.write_text(world.read_text(encoding="utf-8").replace("[]", '[ ]', 1), encoding="utf-8")

    code = _hosted(tmp_path, monkeypatch, _argv(source, uploaded, job_path, tmp_path / "out"))

    assert code == 78
    assert calls == []
    assert "bundle_file_changed" in capsys.readouterr().err
    assert not (uploaded / "generic-harness" / "world-ir.json").exists()


def test_provided_bundle_must_be_the_digest_the_platform_recorded(
    tmp_path, monkeypatch, capsys
) -> None:
    calls: list[str] = []
    source, authoring, sealed, _digest = _sealed_in_memory_bundle(tmp_path, monkeypatch, calls)
    uploaded, job_path = _uploaded(tmp_path, authoring, sealed, "sha256:" + "0" * 64)

    code = _hosted(tmp_path, monkeypatch, _argv(source, uploaded, job_path, tmp_path / "out"))

    assert code == 78
    assert calls == []
    assert "uploaded bundle" in capsys.readouterr().err


def test_platform_build_never_reads_inputs_from_its_environment_bundle(
    tmp_path, monkeypatch, capsys
) -> None:
    calls: list[str] = []
    source, authoring, sealed, digest = _sealed_in_memory_bundle(tmp_path, monkeypatch, calls)
    uploaded, job_path = _uploaded(tmp_path, authoring, sealed, digest)
    job = json.loads(job_path.read_text(encoding="utf-8"))
    job["metadata"].pop("provided_bundle")
    job_path.write_text(json.dumps(job), encoding="utf-8")

    code = _hosted(tmp_path, monkeypatch, _argv(source, uploaded, job_path, tmp_path / "out"))

    assert code == 78
    assert calls == []
    assert "sub_goals.json is missing" in capsys.readouterr().err
    assert not (uploaded / "generic-harness").exists()


def test_a_consistently_resealed_tampered_bundle_is_refused_before_certification(
    tmp_path, monkeypatch, capsys
) -> None:
    """An uploader who edits a sealed seed file and re-seals the manifest so it verifies on its
    own is still refused: the digest the platform recorded is checked before any re-seal."""
    from fi.alk.harness.bundle_v2 import BUNDLE_V2_MANIFEST, seal_bundle_v2

    calls: list[str] = []
    source, authoring, sealed, digest = _sealed_in_memory_bundle(tmp_path, monkeypatch, calls)
    uploaded, job_path = _uploaded(tmp_path, authoring, sealed, digest)
    bundle = uploaded / "environment-bundle"
    edited = "seed/world-ir.json"
    path = bundle / edited
    path.write_text(path.read_text(encoding="utf-8") + " ", encoding="utf-8")
    manifest = load_bundle_v2(bundle)
    files = [
        record.model_copy(
            update={"sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "size": path.stat().st_size}
        )
        if record.path == edited
        else record
        for record in manifest.files
    ]
    resealed = manifest.model_copy(update={"files": files})
    resealed = resealed.model_copy(update={"digest": seal_bundle_v2(resealed)})
    (bundle / BUNDLE_V2_MANIFEST).write_text(resealed.model_dump_json(indent=2), encoding="utf-8")
    assert load_bundle_v2(bundle).digest != digest

    code = _hosted(tmp_path, monkeypatch, _argv(source, uploaded, job_path, tmp_path / "out"))

    assert code == 78
    assert calls == []
    assert "not the digest the platform recorded" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()
    assert not (uploaded / "generic-harness" / "world-ir.json").exists()


_SKIP_LINE = "source-data invariants: skipped for an uploaded bundle (seed is digest-verified)"


def _recording_review(monkeypatch) -> list[bool]:
    """Record each invariant review the real runtime gate asks for, keeping its behaviour."""
    from fi.alk.harness import source_data_invariants

    reviewed: list[bool] = []
    real = source_data_invariants.author_invariants

    async def recording(*args, **kwargs):
        reviewed.append(True)
        return await real(*args, **kwargs)

    monkeypatch.setattr(source_data_invariants, "author_invariants", recording)
    return reviewed


def test_provided_bundle_skips_the_source_data_review(tmp_path, monkeypatch, capsys) -> None:
    with pytest.MonkeyPatch.context() as sealing:
        source, authoring, sealed, digest = _sealed_in_memory_bundle(tmp_path, sealing, [])
    uploaded, job_path = _uploaded(tmp_path, authoring, sealed, digest)
    assert not (uploaded / ARTIFACT).exists()
    opened = _forbid_models(monkeypatch)
    reviewed = _recording_review(monkeypatch)
    # A live world with business tables and no saved review: a build would have to author one.
    _real_runtime(tmp_path, monkeypatch, state={"orders": [{"id": "A1"}]}, authoring=uploaded)

    code = _hosted(tmp_path, monkeypatch, _argv(source, uploaded, job_path, tmp_path / "out"))

    output = capsys.readouterr()
    assert code == 0, output.err
    assert reviewed == []
    assert _SKIP_LINE in output.out + output.err
    assert not (uploaded / ARTIFACT).exists()
    assert opened == []
    # The certificate says the check did not run, never that it passed.
    evidence = GenericHarnessArtifactStore(uploaded / "generic-harness").read_runtime_evidence()
    assert evidence.checks.source_invariants is CheckStatus.NOT_APPLICABLE
    assert any("uploaded bundle" in item for item in evidence.limitations)


def test_platform_build_still_requires_the_source_data_review(
    tmp_path, monkeypatch, capsys
) -> None:
    source, authoring, job_path = _assembled(tmp_path, {"one": ["works"]})
    _forbid_models(monkeypatch)
    reviewed = _recording_review(monkeypatch)
    _real_runtime(tmp_path, monkeypatch, state={"users": [{"id": "u1"}]}, authoring=authoring)

    code = _hosted(tmp_path, monkeypatch, _argv(source, authoring, job_path, tmp_path / "out"))

    output = capsys.readouterr()
    assert code == 78
    assert reviewed == [True]
    assert "invariants must be authored again" in output.err
    assert _SKIP_LINE not in output.out + output.err


def test_a_re_seal_is_stable_across_hosts_with_different_interpreters(
    tmp_path, monkeypatch
) -> None:
    """A bundle sealed on a laptop re-seals to the same digest in the Linux sandbox, whose
    harness interpreter lives elsewhere: no host interpreter path is sealed."""
    import sys

    calls: list[str] = []
    with pytest.MonkeyPatch.context() as laptop:
        laptop.setattr(sys, "executable", "/Users/someone/project/.venv/bin/python")
        source, authoring, sealed, digest = _sealed_in_memory_bundle(tmp_path, laptop, calls)
    manifest = load_bundle_v2(sealed)
    assert all("/Users/" not in part for process in manifest.processes
               for part in getattr(process, "run_command", None) or [])
    uploaded, job_path = _uploaded(tmp_path, authoring, sealed, digest)
    monkeypatch.setattr(sys, "executable", "/opt/alk-venv/bin/python3.12")
    _use_validator(monkeypatch, _certifying_validate(calls))
    recertified = tmp_path / "recertified"

    assert _hosted(tmp_path, monkeypatch, _argv(source, uploaded, job_path, recertified)) == 0

    assert load_bundle_v2(recertified).digest == digest


def test_a_certificate_the_gate_refuses_fails_reuse_with_a_named_error(
    tmp_path, monkeypatch
) -> None:
    # A check left NOT_RUN (here concurrent world isolation with no parallelism recorded) is refused by the
    # certificate gate; re-entering authoring must name that, not escape as an unexpected error.
    source, authoring, job_path = _assembled(tmp_path, {"one": ["works"]})
    _forbid_models(monkeypatch)
    _use_validator(
        monkeypatch, _certifying_validate([], world_isolation=CheckStatus.NOT_RUN)
    )
    _hosted(tmp_path, monkeypatch, _argv(source, authoring, job_path, tmp_path / "bundle"))
    job = HarnessJob.model_validate_json(job_path.read_text())

    from fi.alk.harness.certification import CertificationGateError

    with pytest.raises(CertificationGateError) as raised:
        bundle_author._reuse_certified_bundle(
            source=source, job=job, authoring=authoring, output=tmp_path / "again"
        )

    # The code is what the hosted entrypoint reports as the build's failure (`_SECTION_2E_CODES`).
    assert raised.value.code == "certification_incomplete"
    assert "world_isolation" in str(raised.value)


_CREW_CONTRACT = {"agent": "game_builder_crew", "modality": "chat", "conversational": False, "tools": []}


def _crew(tmp_path: Path) -> tuple[Path, Path]:
    """A tool-free crew that does not converse and declares no data store (data_store unset): TH-13978."""
    source, authoring, _ = _assembled(tmp_path, {"one": ["works"]})
    (authoring / "contract.json").write_text(json.dumps(_CREW_CONTRACT), encoding="utf-8")
    return source, authoring


class _EmptyWorld:
    def state(self):
        return {}


def test_a_stateless_crew_gets_a_not_applicable_invariant_review(tmp_path) -> None:
    source, authoring = _crew(tmp_path)

    assert asyncio.run(author_invariants(source, authoring, _EmptyWorld())) == []

    assert json.loads((authoring / ARTIFACT).read_text())["status"] == "not_applicable"


def test_certify_only_does_not_ask_a_stateless_crew_for_a_saved_review(tmp_path) -> None:
    _, authoring = _crew(tmp_path)

    assert _prepare_source_data_invariants(_job(1), authoring) == []


def test_the_review_while_writing_skips_a_stateless_crew(tmp_path, monkeypatch) -> None:
    import threading

    from fi.alk.harness import authoring_runtime_validation as validation
    from fi.alk.harness.world import snapshot

    source, authoring = _crew(tmp_path)
    monkeypatch.setattr(snapshot, "saved", lambda _output: True)

    async def never(*_args, **_kwargs):
        raise AssertionError("a stateless crew has no source data to review")

    monkeypatch.setattr(validation, "validate_once", never)
    done = threading.Event()
    finished = threading.Thread(
        target=authoring_entrypoint._review_while_writing, args=(_job(1), source, authoring, done)
    )
    finished.start()
    finished.join(10)
    done.set()

    assert not finished.is_alive()


def _saved_review_matching_source(
    source: Path, authoring: Path, checks: list[tuple[str, str, str]]
) -> None:
    """Write a saved source-data-invariants.json with real SHA-256 digests of the cited source files."""
    (authoring / ARTIFACT).write_text(
        json.dumps(
            {
                "checks": [
                    {
                        "name": name,
                        "violations_sql": "SELECT 1 WHERE false",
                        "evidence": [
                            {
                                "path": rel_path,
                                "quote": quote,
                                "sha256": hashlib.sha256(
                                    (source / rel_path).read_bytes()
                                ).hexdigest(),
                            }
                        ],
                        "scenarios": [],
                    }
                    for name, rel_path, quote in checks
                ]
            }
        ),
        encoding="utf-8",
    )


@pytest.mark.parametrize("violated_at", [None, "one"])
def test_certify_only_warns_instead_of_failing_on_preexisting_invariant_violations_for_prompt_only_candidate(
    tmp_path, monkeypatch, capsys, violated_at
) -> None:
    """A candidate patch editing only prompts/system.md (never touching schema, migrations, or seeds)
    must not fail certify-only on pre-existing source-data invariant violations."""
    from fi.alk.harness import source_data_invariants
    from fi.alk.harness.certification import verify_runtime_certification

    source, authoring, job_path = _assembled(tmp_path, {"one": ["works"]})
    _saved_review_matching_source(
        source, authoring, [("orders_total_cents_matches_order_items", "db/schema.sql", _SCHEMA_QUOTE)]
    )
    # Candidate edits only a prompt file, leaving db/schema.sql byte-for-byte unchanged.
    (source / "prompts").mkdir()
    (source / "prompts" / "system.md").write_text("Divide cents by 100.\n", encoding="utf-8")
    opened = _forbid_models(monkeypatch)
    _real_runtime(tmp_path, monkeypatch, state={"orders": [{"id": 2108}]}, authoring=authoring)

    async def failing_check_invariants(_world, _checks, *, scenario_key=None):
        if scenario_key == violated_at:
            raise ValueError(
                "Source data invariants failed:\n- 'orders_total_cents_matches_order_items' failed (1 violating rows)"
            )

    monkeypatch.setattr(source_data_invariants, "check_invariants", failing_check_invariants)
    bundle = tmp_path / "bundle"

    code = _hosted(tmp_path, monkeypatch, _argv(source, authoring, job_path, bundle))

    err = capsys.readouterr().err
    assert code == 0, err
    assert opened == []
    assert "certify-only: warning:" in err
    assert "orders_total_cents_matches_order_items" in err
    certificate = json.loads((authoring / "runtime-validation.json").read_text(encoding="utf-8"))
    assert certificate["status"] == "certified"
    assert certificate["checks"]["source_invariants"] == "not_applicable"
    assert any("source-data invariant violations" in item for item in certificate["limitations"])
    sealed = load_bundle_v2(bundle)
    verify_runtime_certification(
        bundle.parent / "runtime-validation.json",
        bundle_digest=sealed.digest,
        source_digest=sealed.provenance.source_digest,
    )
    report = json.loads((authoring / "certify-report.json").read_text(encoding="utf-8"))
    assert len(report["invariant_warnings"]) == 1
    assert "orders_total_cents_matches_order_items" in report["invariant_warnings"][0]
    if violated_at == "one":
        passed_cache = json.loads(
            (authoring / "generic-harness" / "setup-checks-passed.json").read_text(encoding="utf-8")
        )
        assert passed_cache == []


def test_certify_only_caches_passing_scenarios_and_excludes_only_warned_scenarios(
    tmp_path, monkeypatch
) -> None:
    """In a 2-scenario suite, a passing scenario is cached in setup-checks-passed.json while a
    scenario that emitted a source-data invariant warning is excluded."""
    from fi.alk.harness import source_data_invariants

    source, authoring, job_path = _assembled(tmp_path, {"one": ["works"], "two": ["works"]})
    _saved_review_matching_source(
        source, authoring, [("orders_total_cents_matches_order_items", "db/schema.sql", _SCHEMA_QUOTE)]
    )
    (source / "prompts").mkdir()
    (source / "prompts" / "system.md").write_text("Candidate prompt edit.\n", encoding="utf-8")
    _forbid_models(monkeypatch)
    _real_runtime(tmp_path, monkeypatch, state={"orders": [{"id": 2108}]}, authoring=authoring)

    async def failing_only_two(_world, _checks, *, scenario_key=None):
        if scenario_key == "two":
            raise ValueError("Source data invariants failed:\n- 'orders_total_cents_matches_order_items' failed")

    monkeypatch.setattr(source_data_invariants, "check_invariants", failing_only_two)
    bundle = tmp_path / "bundle"

    assert _hosted(tmp_path, monkeypatch, _argv(source, authoring, job_path, bundle)) == 0
    passed_cache = json.loads(
        (authoring / "generic-harness" / "setup-checks-passed.json").read_text(encoding="utf-8")
    )
    assert len(passed_cache) == 1
    report = json.loads((authoring / "certify-report.json").read_text(encoding="utf-8"))
    assert len(report["invariant_warnings"]) == 1
    assert report["invariant_warnings"][0].startswith("two: source data:")


def test_certify_only_redacts_secrets_in_invariant_warnings(
    tmp_path, monkeypatch, capsys
) -> None:
    """Secret values in a violating invariant detail must be redacted from stderr and certify-report.json."""
    from fi.alk.harness import source_data_invariants

    source, authoring, job_path = _assembled(tmp_path, {"one": ["works"]})
    _saved_review_matching_source(
        source, authoring, [("orders_total_cents_matches_order_items", "db/schema.sql", _SCHEMA_QUOTE)]
    )
    (source / "prompts").mkdir()
    (source / "prompts" / "system.md").write_text("Candidate prompt edit.\n", encoding="utf-8")
    _forbid_models(monkeypatch)
    _real_runtime(tmp_path, monkeypatch, state={"orders": [{"id": 2108}]}, authoring=authoring)
    secret = "sk-live-secret-token-9876543210"
    (tmp_path / "runtime-secrets.json").write_text(json.dumps({"LLM_API_KEY": secret}), encoding="utf-8")

    async def leaky_check_invariants(_world, _checks, *, scenario_key=None):
        if scenario_key == "one":
            raise ValueError(f"Source data invariants failed: leaked {secret}")

    monkeypatch.setattr(source_data_invariants, "check_invariants", leaky_check_invariants)
    bundle = tmp_path / "bundle"

    assert _hosted(tmp_path, monkeypatch, _argv(source, authoring, job_path, bundle)) == 0
    captured = capsys.readouterr()
    assert secret not in captured.out
    assert secret not in captured.err
    report_text = (authoring / "certify-report.json").read_text(encoding="utf-8")
    assert secret not in report_text
    assert "invariant_warnings" in json.loads(report_text)


@pytest.mark.parametrize("failure_mode", ["chat_ingress", "setup", "ready"])
def test_certify_only_still_enforces_runtime_checks_when_source_invariants_are_warn_only(
    tmp_path, monkeypatch, failure_mode
) -> None:
    """Warn-only source-data invariants must never weaken runtime ingress, setup, or ready enforcement."""
    from fi.alk.harness import chat_readiness, source_data_invariants

    source, authoring, job_path = _assembled(tmp_path, {"one": ["works"]})
    _saved_review_matching_source(
        source, authoring, [("orders_total_cents_matches_order_items", "db/schema.sql", _SCHEMA_QUOTE)]
    )
    (source / "prompts").mkdir()
    (source / "prompts" / "system.md").write_text("Candidate prompt edit.\n", encoding="utf-8")
    _forbid_models(monkeypatch)
    _real_runtime(tmp_path, monkeypatch, state={"orders": [{"id": 2108}]}, authoring=authoring)

    async def failing_check_invariants(_world, _checks, *, scenario_key=None):
        raise ValueError("Source data invariants failed:\n- 'orders_total_cents_matches_order_items' failed")

    monkeypatch.setattr(source_data_invariants, "check_invariants", failing_check_invariants)

    if failure_mode == "chat_ingress":
        async def broken_ingress(**_kwargs):
            raise RuntimeValidationError("environment", "chat ingress failed")

        monkeypatch.setattr(chat_readiness, "probe_chat_ingress", broken_ingress)
    elif failure_mode == "setup":
        (authoring / "scenarios" / "one" / "setup.py").write_text(
            "def setup(world):\n    raise RuntimeError('setup broke')\n", encoding="utf-8"
        )
    else:
        (authoring / "scenarios" / "one" / "ready.py").write_text(
            "def ready(world):\n    return False\n", encoding="utf-8"
        )

    bundle = tmp_path / "bundle"
    assert _hosted(tmp_path, monkeypatch, _argv(source, authoring, job_path, bundle)) == 78
    assert not bundle.exists()


def test_certify_only_still_fails_on_invariant_violation_when_source_did_not_change(
    tmp_path, monkeypatch, capsys
) -> None:
    """Same-source certify-only (e.g. after a world/scenario edit) stays strict on source-data invariants."""
    from fi.alk.harness import source_data_invariants

    source, authoring, job_path = _assembled(tmp_path, {"one": ["works"]})
    _saved_review_matching_source(
        source, authoring, [("orders_total_cents_matches_order_items", "db/schema.sql", _SCHEMA_QUOTE)]
    )
    _forbid_models(monkeypatch)
    _real_runtime(tmp_path, monkeypatch, state={"orders": [{"id": 2108}]}, authoring=authoring)

    async def failing_check_invariants(_world, _checks, *, scenario_key=None):
        if scenario_key == "one":
            raise ValueError("Source data invariants failed:\n- 'orders_total_cents_matches_order_items' failed")

    monkeypatch.setattr(source_data_invariants, "check_invariants", failing_check_invariants)
    bundle = tmp_path / "bundle"

    assert _hosted(tmp_path, monkeypatch, _argv(source, authoring, job_path, bundle)) == 78
    assert "Source data invariants failed" in capsys.readouterr().err
    assert not bundle.exists()


_AGENT_QUOTE = "def check_order_total(order): return order['total_cents']"


def _record_manifest_source_model(source: Path, authoring: Path) -> None:
    """Write a manifest-backed SourceModel via the real build-time after_contract() path."""
    from fi.alk.harness.cli import after_contract

    after_contract(authoring, source, _job(1))
    store = GenericHarnessArtifactStore(authoring / "generic-harness")
    model = store.read_source_model()
    assert model.schema_manifest_complete is True
    store.write_world_ir(WorldIR.create(source_model_fingerprint=model.fingerprint, tables=()))


def test_certify_only_new_bundle_allows_prompt_only_edit_with_uncited_schema_sql(
    tmp_path, monkeypatch
) -> None:
    """New bundles with schema_manifest_complete=True do not falsely fail strict on prompt-only
    edits when db/schema.sql was never cited by the LLM in source-data-invariants.json."""
    from fi.alk.harness import source_data_invariants

    source, authoring, job_path = _assembled(tmp_path, {"one": ["works"]})
    (source / "agent.py").write_text(f"{_AGENT_QUOTE}\n", encoding="utf-8")
    (source / "prompts").mkdir()
    (source / "prompts" / "system.md").write_text("Original prompt.\n", encoding="utf-8")
    _record_manifest_source_model(source, authoring)
    # Invariant quotes agent.py only; db/schema.sql is uncited in source-data-invariants.json.
    _saved_review_matching_source(
        source, authoring, [("orders_total_cents_matches_order_items", "agent.py", _AGENT_QUOTE)]
    )
    # Candidate edits only prompts/system.md.
    (source / "prompts" / "system.md").write_text("Updated prompt.\n", encoding="utf-8")
    _forbid_models(monkeypatch)
    _real_runtime(tmp_path, monkeypatch, state={"orders": [{"id": 2108}]}, authoring=authoring)

    seen_checks: list[int] = []

    async def failing_check_invariants(_world, checks, *, scenario_key=None):
        if not checks:
            return
        seen_checks.append(len(checks))
        if scenario_key == "one":
            raise ValueError("Source data invariants failed:\n- 'orders_total_cents_matches_order_items' failed")

    monkeypatch.setattr(source_data_invariants, "check_invariants", failing_check_invariants)
    bundle = tmp_path / "bundle"

    assert _hosted(tmp_path, monkeypatch, _argv(source, authoring, job_path, bundle)) == 0
    assert seen_checks and all(count == 1 for count in seen_checks)
    assert bundle.exists()
    report = json.loads((authoring / "certify-report.json").read_text(encoding="utf-8"))
    assert "stale_invariants" not in report
    assert len(report["invariant_warnings"]) == 1


@pytest.mark.parametrize(
    "mutation",
    [
        "edit_uncited_schema_sql",
        "add_alembic_py_migration",
        "edit_py_migration",
        "edit_db_seed_py",
        "add_seed_json",
        "remove_compose_init_mount",
        "edit_loader_with_ddl_only",
        "edit_python_loader_without_sql",
    ],
)
def test_certify_only_new_bundle_manifest_stays_strict_on_schema_migration_seed_or_mount_change(
    tmp_path, monkeypatch, capsys, mutation
) -> None:
    """New bundles built via after_contract() track all SQL/Python/data schema, migration, seed,
    Compose initdb mount, and DDL-only loader files deterministically; any change stays strict (exit 78)."""
    from fi.alk.harness import source_data_invariants

    source, authoring, job_path = _assembled(tmp_path, {"one": ["works"]})
    (source / "agent.py").write_text(f"{_AGENT_QUOTE}\n", encoding="utf-8")
    if mutation == "edit_py_migration":
        (source / "migrations").mkdir()
        (source / "migrations" / "001_init.py").write_text("def upgrade(): pass\n", encoding="utf-8")
    elif mutation == "edit_db_seed_py":
        (source / "db" / "seed.py").write_text("ROWS = [1]\n", encoding="utf-8")
    elif mutation == "remove_compose_init_mount":
        (source / "Dockerfile").write_text("FROM python:3.12-slim\nCMD [\"python\", \"agent.py\"]\n", encoding="utf-8")
        (source / "init").mkdir()
        (source / "init" / "01_boot.sql").write_text("CREATE TABLE boot (id INT);\n", encoding="utf-8")
        (source / "docker-compose.yml").write_text(
            "services:\n"
            "  agent:\n"
            "    build: .\n"
            "    command: ['python', 'agent.py']\n"
            "    ports:\n"
            "      - '8080:8080'\n"
            "    depends_on:\n"
            "      - postgres\n"
            "  postgres:\n"
            "    image: postgres:16\n"
            "    volumes:\n"
            "      - ./init/01_boot.sql:/docker-entrypoint-initdb.d/01_boot.sql:ro\n",
            encoding="utf-8",
        )
    elif mutation == "edit_loader_with_ddl_only":
        (source / "seed_loader.py").write_text("def init_db(): return [1]\n", encoding="utf-8")
        contract = json.loads((authoring / "contract.json").read_text(encoding="utf-8"))
        contract["data_store"] = {
            "kind": "sqlite",
            "schema_from": "db/schema.sql",
            "loader_module": "seed_loader",
        }
        (authoring / "contract.json").write_text(json.dumps(contract), encoding="utf-8")
    elif mutation == "edit_python_loader_without_sql":
        (source / "db" / "schema.sql").unlink()
        (source / "store.py").write_text(
            "def init_db():\n    return 'CREATE TABLE orders (id INT)'\n", encoding="utf-8"
        )
        _saved_world(authoring, users=True)
        contract = json.loads((authoring / "contract.json").read_text(encoding="utf-8"))
        contract["data_store"] = {"kind": "sqlite", "loader_module": "store"}
        (authoring / "contract.json").write_text(json.dumps(contract), encoding="utf-8")

    _record_manifest_source_model(source, authoring)
    # Invariant quotes agent.py only so every mutation is verified via the manifest, not LLM quotes.
    _saved_review_matching_source(
        source, authoring, [("orders_total_cents_matches_order_items", "agent.py", _AGENT_QUOTE)]
    )

    if mutation == "edit_uncited_schema_sql":
        (source / "db" / "schema.sql").write_text(
            _SCHEMA_QUOTE + ";\nCREATE TABLE extra (id TEXT PRIMARY KEY);\n", encoding="utf-8"
        )
    elif mutation == "add_alembic_py_migration":
        (source / "alembic" / "versions").mkdir(parents=True)
        (source / "alembic" / "versions" / "001_add_col.py").write_text(
            "def upgrade(): pass\n", encoding="utf-8"
        )
    elif mutation == "edit_py_migration":
        (source / "migrations" / "001_init.py").write_text("def upgrade(): return 2\n", encoding="utf-8")
    elif mutation == "edit_db_seed_py":
        (source / "db" / "seed.py").write_text("ROWS = [1, 2]\n", encoding="utf-8")
    elif mutation == "add_seed_json":
        (source / "seed").mkdir()
        (source / "seed" / "data.json").write_text('[{"id": 1}]\n', encoding="utf-8")
    elif mutation == "remove_compose_init_mount":
        # SQL file stays untouched on disk; only the Compose initdb mount is removed.
        (source / "docker-compose.yml").write_text(
            "services:\n"
            "  agent:\n"
            "    build: .\n"
            "    command: ['python', 'agent.py']\n"
            "    ports:\n"
            "      - '8080:8080'\n"
            "    depends_on:\n"
            "      - postgres\n"
            "  postgres:\n"
            "    image: postgres:16\n",
            encoding="utf-8",
        )
    elif mutation == "edit_loader_with_ddl_only":
        (source / "seed_loader.py").write_text("def init_db(): return [1, 2]\n", encoding="utf-8")
    else:
        (source / "store.py").write_text(
            "def init_db():\n    return 'CREATE TABLE orders (id INT)'\n# mutated\n",
            encoding="utf-8",
        )

    _forbid_models(monkeypatch)
    _real_runtime(tmp_path, monkeypatch, state={"orders": [{"id": 2108}]}, authoring=authoring)

    seen_checks: list[int] = []

    async def failing_check_invariants(_world, checks, *, scenario_key=None):
        if not checks:
            return
        seen_checks.append(len(checks))
        if scenario_key == "one":
            raise ValueError("Source data invariants failed:\n- 'orders_total_cents_matches_order_items' failed")

    monkeypatch.setattr(source_data_invariants, "check_invariants", failing_check_invariants)
    bundle = tmp_path / "bundle"

    assert _hosted(tmp_path, monkeypatch, _argv(source, authoring, job_path, bundle)) == 78
    assert seen_checks and all(count == 1 for count in seen_checks)
    assert "Source data invariants failed" in capsys.readouterr().err
    assert not bundle.exists()


@pytest.mark.parametrize("edit_seed_sql", [False, True])
def test_certify_only_order_ops_shape_allows_business_logic_edit_but_blocks_seed_sql_edit(
    tmp_path, monkeypatch, edit_seed_sql
) -> None:
    """Order Operations shape (data_store.schema_from=data/seed.sql, loader_module=store):
    editing prompts/system.md + store.py business logic with untouched data/seed.sql warns (exit 0);
    editing data/seed.sql stays strict (exit 78)."""
    from fi.alk.harness import source_data_invariants

    source, authoring, job_path = _assembled(tmp_path, {"one": ["works"]})
    (source / "db" / "schema.sql").unlink()
    (source / "data").mkdir()
    seed_sql = (
        "CREATE TABLE orders (id INTEGER PRIMARY KEY, total_cents INTEGER);\n"
        "INSERT INTO orders VALUES (1, 1000);\n"
    )
    (source / "data" / "seed.sql").write_text(seed_sql, encoding="utf-8")
    store_quote = '        if amount_cents > order["total_cents"]:\n            return _fail("over")'
    (source / "store.py").write_text(
        f"def issue_refund(order, amount_cents):\n{store_quote}\n", encoding="utf-8"
    )
    contract = json.loads((authoring / "contract.json").read_text(encoding="utf-8"))
    contract["data_store"] = {
        "kind": "sqlite",
        "schema_from": "data/seed.sql",
        "loaded_by": "init_db",
        "loader_module": "store",
    }
    (authoring / "contract.json").write_text(json.dumps(contract), encoding="utf-8")
    _record_manifest_source_model(source, authoring)
    _saved_review_matching_source(
        source,
        authoring,
        [
            ("products_sku_unique", "data/seed.sql", "CREATE TABLE orders (id INTEGER PRIMARY KEY"),
            ("orders_total_cents_matches_order_items", "store.py", store_quote),
        ],
    )
    # Candidate edits prompt and store.py business logic; optionally edits data/seed.sql too.
    (source / "prompts").mkdir()
    (source / "prompts" / "system.md").write_text("Divide *_cents by 100.\n", encoding="utf-8")
    (source / "store.py").write_text(
        f"def issue_refund(order, amount_cents):\n{store_quote}\n    return 'ok'\n",
        encoding="utf-8",
    )
    if edit_seed_sql:
        (source / "data" / "seed.sql").write_text(
            seed_sql + "INSERT INTO orders VALUES (2, 5000);\n", encoding="utf-8"
        )

    _forbid_models(monkeypatch)
    _real_runtime(tmp_path, monkeypatch, state={"orders": [{"id": 2108}]}, authoring=authoring)

    async def failing_check_invariants(_world, _checks, *, scenario_key=None):
        if scenario_key == "one":
            raise ValueError("Source data invariants failed:\n- 'orders_total_cents_matches_order_items' failed")

    monkeypatch.setattr(source_data_invariants, "check_invariants", failing_check_invariants)
    bundle = tmp_path / "bundle"

    code = _hosted(tmp_path, monkeypatch, _argv(source, authoring, job_path, bundle))
    assert code == (78 if edit_seed_sql else 0)
    assert bundle.exists() is (not edit_seed_sql)


@pytest.mark.parametrize(
    "case",
    ["prompt_only_with_uncited_sql", "edit_cited_py_migration", "edit_cited_sql"],
)
def test_certify_only_legacy_pre_manifest_bundle_fallback(
    tmp_path, monkeypatch, capsys, case
) -> None:
    """Legacy pre-manifest bundles (schema_manifest_complete=False, empty migrations/seeds) allow
    prompt-only edits even when uncited SQL files exist on disk, while failing strict when ANY
    cited file (.py migration/seed or .sql) changes."""
    from fi.alk.harness import source_data_invariants

    source, authoring, job_path = _assembled(tmp_path, {"one": ["works"]})
    # Uncited db/schema.sql stays on disk; cited files are db/seed.py and data/seed.sql.
    seed_py_quote = "SEED_ORDERS = [{'id': 1, 'total_cents': 1000}]"
    seed_sql_quote = "CREATE TABLE orders (id INT PRIMARY KEY, total_cents INT);"
    (source / "db" / "seed.py").write_text(f"{seed_py_quote}\n", encoding="utf-8")
    (source / "data").mkdir()
    (source / "data" / "seed.sql").write_text(f"{seed_sql_quote}\n", encoding="utf-8")
    (source / "prompts").mkdir()
    (source / "prompts" / "system.md").write_text("v1\n", encoding="utf-8")
    store = GenericHarnessArtifactStore(authoring / "generic-harness")
    legacy_model = SourceModel.create(
        source_digest="sha256:" + source_fingerprint(source),
        engine="postgres",
        schema_manifest_complete=False,
    )
    store.write_source_model(legacy_model)
    store.write_world_ir(WorldIR.create(source_model_fingerprint=legacy_model.fingerprint, tables=()))
    _saved_review_matching_source(
        source,
        authoring,
        [
            ("seed_py_check", "db/seed.py", seed_py_quote),
            ("orders_sql_check", "data/seed.sql", seed_sql_quote),
        ],
    )

    if case == "prompt_only_with_uncited_sql":
        (source / "prompts" / "system.md").write_text("v2\n", encoding="utf-8")
    elif case == "edit_cited_py_migration":
        (source / "db" / "seed.py").write_text(
            f"{seed_py_quote}\nEXTRA_SEED = True\n", encoding="utf-8"
        )
    else:
        (source / "data" / "seed.sql").write_text(
            f"{seed_sql_quote}\nINSERT INTO orders VALUES (1, 1000);\n",
            encoding="utf-8",
        )

    _forbid_models(monkeypatch)
    _real_runtime(tmp_path, monkeypatch, state={"orders": [{"id": 2108}]}, authoring=authoring)

    seen_checks: list[int] = []

    async def failing_check_invariants(_world, checks, *, scenario_key=None):
        if not checks:
            return
        seen_checks.append(len(checks))
        if scenario_key == "one":
            raise ValueError("Source data invariants failed:\n- 'orders_sql_check' failed")

    monkeypatch.setattr(source_data_invariants, "check_invariants", failing_check_invariants)
    bundle = tmp_path / "bundle"

    expected_code = 0 if case == "prompt_only_with_uncited_sql" else 78
    assert _hosted(tmp_path, monkeypatch, _argv(source, authoring, job_path, bundle)) == expected_code
    assert seen_checks and all(count == 2 for count in seen_checks)
    assert bundle.exists() is (expected_code == 0)
    if expected_code == 0:
        report = json.loads((authoring / "certify-report.json").read_text(encoding="utf-8"))
        assert "stale_invariants" not in report
        assert len(report["invariant_warnings"]) == 1
    else:
        assert "Source data invariants failed" in capsys.readouterr().err


@pytest.mark.parametrize("model_state", ["missing", "corrupt", "corrupt_contract"])
def test_certify_only_fails_closed_when_source_model_is_missing_or_corrupt(
    tmp_path, monkeypatch, model_state
) -> None:
    """Missing or corrupt source-model.json or contract.json must fail closed (never enter
    warn-only mode), even when run_request.for_agent_fix is True."""
    from fi.alk.harness import source_data_invariants

    source, authoring, job_path = _assembled(tmp_path, {"one": ["works"]})
    job = HarnessJob.model_validate_json(job_path.read_text(encoding="utf-8"))
    job = job.model_copy(
        update={"metadata": {**job.metadata, "run_request": {"for_agent_fix": True}}}
    )
    job_path.write_text(job.model_dump_json(indent=2), encoding="utf-8")
    _saved_review_matching_source(
        source, authoring, [("orders_total_cents_matches_order_items", "db/schema.sql", _SCHEMA_QUOTE)]
    )
    model_path = authoring / "generic-harness" / "source-model.json"
    if model_state == "missing":
        model_path.unlink()
    elif model_state == "corrupt":
        model_path.write_text("{not valid json", encoding="utf-8")
    else:
        (authoring / "contract.json").write_text("{not valid json", encoding="utf-8")

    assert authoring_entrypoint._warn_only_source_invariants(job, source, authoring) is False
    assert (
        authoring_entrypoint._source_seed_or_migration_changed(source, authoring, None)
        is True
    )
    # Full certify-only stays strict when source_model.json is corrupt (refreshed during certify-only,
    # while warn_only_invariants was already decided fail-closed as False).
    if model_state == "corrupt":
        _forbid_models(monkeypatch)
        _real_runtime(tmp_path, monkeypatch, state={"orders": [{"id": 2108}]}, authoring=authoring)

        async def failing_check_invariants(_world, _checks, *, scenario_key=None):
            if scenario_key == "one":
                raise ValueError("Source data invariants failed:\n- 'orders_total_cents_matches_order_items' failed")

        monkeypatch.setattr(source_data_invariants, "check_invariants", failing_check_invariants)
        bundle = tmp_path / "bundle"
        assert _hosted(tmp_path, monkeypatch, _argv(source, authoring, job_path, bundle)) == 78
        assert not bundle.exists()


def test_certify_only_warns_for_agent_fix_job_even_on_base_source(
    tmp_path, monkeypatch
) -> None:
    """An Epoch job (run_request.for_agent_fix=True) certifying base source on a cache miss warns on
    pre-existing invariant violations instead of aborting the Epoch run."""
    from fi.alk.harness import source_data_invariants

    source, authoring, job_path = _assembled(tmp_path, {"one": ["works"]})
    job = HarnessJob.model_validate_json(job_path.read_text(encoding="utf-8"))
    job = job.model_copy(
        update={"metadata": {**job.metadata, "run_request": {"for_agent_fix": True}}}
    )
    job_path.write_text(job.model_dump_json(indent=2), encoding="utf-8")
    _saved_review_matching_source(
        source, authoring, [("orders_total_cents_matches_order_items", "db/schema.sql", _SCHEMA_QUOTE)]
    )
    _forbid_models(monkeypatch)
    _real_runtime(tmp_path, monkeypatch, state={"orders": [{"id": 2108}]}, authoring=authoring)

    async def failing_check_invariants(_world, _checks, *, scenario_key=None):
        if scenario_key == "one":
            raise ValueError("Source data invariants failed:\n- 'orders_total_cents_matches_order_items' failed")

    monkeypatch.setattr(source_data_invariants, "check_invariants", failing_check_invariants)
    bundle = tmp_path / "bundle"

    assert _hosted(tmp_path, monkeypatch, _argv(source, authoring, job_path, bundle)) == 0
    report = json.loads((authoring / "certify-report.json").read_text(encoding="utf-8"))
    assert len(report["invariant_warnings"]) == 1


def test_certify_only_allows_empty_invariants_after_stale_drop_for_candidate_version(
    tmp_path, monkeypatch
) -> None:
    """When a candidate edits the only business-logic line quoted by saved invariants while the
    recorded schema/seed manifest remains identical, certify-only skips source invariants with a limitation."""
    from fi.alk.harness.certification import verify_runtime_certification

    source, authoring, job_path = _assembled(tmp_path, {"one": ["works"]})
    agent_quote = "def handle_refund(): return 'v1'"
    (source / "agent.py").write_text(f"{agent_quote}\n", encoding="utf-8")
    _record_manifest_source_model(source, authoring)
    _saved_review_matching_source(source, authoring, [("moved", "agent.py", agent_quote)])
    # Candidate refactors agent.py so the quoted line moves, leaving db/schema.sql untouched.
    (source / "agent.py").write_text("def handle_refund(): return 'v2'\n", encoding="utf-8")
    _forbid_models(monkeypatch)
    _real_runtime(tmp_path, monkeypatch, state={"users": [{"id": "u1"}]}, authoring=authoring)
    bundle = tmp_path / "bundle"

    assert _hosted(tmp_path, monkeypatch, _argv(source, authoring, job_path, bundle)) == 0
    certificate = json.loads((authoring / "runtime-validation.json").read_text(encoding="utf-8"))
    assert certificate["checks"]["source_invariants"] == "not_applicable"
    assert any("No saved source-data invariants applied" in item for item in certificate["limitations"])
    sealed = load_bundle_v2(bundle)
    verify_runtime_certification(
        bundle.parent / "runtime-validation.json",
        bundle_digest=sealed.digest,
        source_digest=sealed.provenance.source_digest,
    )
    report = json.loads((authoring / "certify-report.json").read_text(encoding="utf-8"))
    assert report["stale_invariants"] == ["moved"]


def _write_provider_bundle(bundle_dir: Path, *, metadata: dict[str, Any]) -> Any:
    from fi.alk.harness.bundle_v2 import (
        BUNDLE_V2_MANIFEST,
        BUNDLE_V2_SCHEMA_VERSION,
        BundleProvenanceV2,
        BundleRuntimeV2,
        CapabilityProtocol,
        CapabilityV2,
        EnvironmentBundleV2,
        EvidenceSeam,
        ManagedEngine,
        ManagedProcess,
        ProcessUser,
        ReadinessProbeV2,
        RuntimeKindV2,
        Seed,
        seal_bundle_v2,
    )

    bundle_dir.mkdir(parents=True, exist_ok=True)
    manifest = EnvironmentBundleV2(
        schema_version=BUNDLE_V2_SCHEMA_VERSION,
        digest="sha256:" + "0" * 64,
        name="refund-desk-tools",
        runtime=BundleRuntimeV2(
            kind=RuntimeKindV2.PROCESS, evidence_seam=EvidenceSeam.TOOL_TRACE
        ),
        processes=[
            ManagedProcess(
                name="world-db",
                engine=ManagedEngine.POSTGRES,
                version="16",
                user=ProcessUser.SVC_DATA,
            )
        ],
        seed=Seed(stores=[]),
        capabilities={
            "world_db": CapabilityV2(
                protocol=CapabilityProtocol.POSTGRES,
                service="world-db",
                container_port=5432,
                configuration_name="WORLD_DATABASE_URL",
            )
        },
        readiness=[ReadinessProbeV2(capability="world_db", timeout_seconds=30)],
        files=[],
        provenance=BundleProvenanceV2(
            source_kind="repo",
            source_digest="0" * 64,
            generator="test",
            generator_version="1",
        ),
        metadata=dict(metadata),
    )
    sealed = manifest.model_copy(update={"digest": seal_bundle_v2(manifest)})
    (bundle_dir / BUNDLE_V2_MANIFEST).write_text(
        json.dumps(sealed.model_dump(mode="json"), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return sealed


def _certify_args(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Any]:
    import argparse

    source, authoring, bundle_output, job_path = (
        tmp_path / "source",
        tmp_path / "authoring",
        tmp_path / "bundle",
        tmp_path / "job.json",
    )
    source.mkdir()
    job = HarnessJob.model_validate(
        {
            "job_id": "job-provider-certify",
            "run_id": "run-provider-certify",
            "execution": "hosted",
            "source": {
                "kind": "github",
                "repository": "commitPirate/refund-desk-tools",
                "visibility": "public",
                "commit_sha": "a" * 40,
            },
            "agent": {
                "connector": "vapi",
                "config": {},
                "secret_refs": {
                    "VAPI_API_KEY": {
                        "manager": "platform-vault",
                        "key": "secret-id",
                        "purpose": "target_provider",
                    }
                },
            },
            "runtime": {"isolation": "dedicated_vm", "cpu_units": 1, "parallelism": 1},
            "scenario_count": 1,
            "metadata": {"generic_harness_v1": True},
        }
    )
    job_path.write_text(job.model_dump_json(indent=2) + "\n", encoding="utf-8")
    certified = authoring / "generic-harness" / "certified-bundle"

    async def fake_validate(*_a: Any, validate: Any, **_kw: Any) -> None:
        rebuilt = _write_provider_bundle(
            certified, metadata={"environment_plan_version": "2"}
        )
        # As validation does: the prior provider records are sealed in before the digest is recorded.
        rebuilt = runtime_validation.seal_provider_metadata(
            certified, rebuilt, validate.keywords.get("provider_metadata")
        )
        (authoring / "runtime-validation.json").write_text(
            json.dumps({"bundle_digest": rebuilt.digest}), encoding="utf-8"
        )
        (authoring / "generic-harness" / "runtime-evidence.json").write_text(
            json.dumps({"bundle_digest": rebuilt.digest}), encoding="utf-8"
        )

    monkeypatch.setattr(runtime_validation, "validate_and_repair", fake_validate)
    monkeypatch.setattr(
        bundle_author,
        "_reuse_certified_bundle",
        lambda *, authoring, **_kw: load_bundle_v2(
            authoring / "generic-harness" / "certified-bundle"
        ),
    )
    for name, value in (
        ("refuse_unusable_folder", False),
        ("_prune_suite_to_catalogue", ([], {})),
        ("_refresh_source_facts", []),
        ("_prepare_source_data_invariants", []),
        ("_warn_only_source_invariants", False),
        ("_drop_stale_invariants", []),
        ("_persist_authored_scenario_count", None),
        ("_write_rl_serve_data", None),
    ):
        monkeypatch.setattr(authoring_entrypoint, name, lambda *_a, _v=value, **_kw: _v)
    return authoring, argparse.Namespace(
        job=job_path,
        source=source,
        output=authoring,
        bundle_output=bundle_output,
        target_secrets=None,
        prove_scenarios=False,
        deadline_at=None,
        agent_document=None,
    )


def test_certify_only_preserves_provider_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    authoring, args = _certify_args(tmp_path, monkeypatch)
    provider_import = {
        "type": "vapi",
        "source_target_id": "asst-source-123",
        "public_capability": "agent_http",
        "environment_tools": [],
        "event_path": "/provider/events",
        "tool_path": "/provider/tools",
        "target_modality": "voice",
    }
    provider_lifecycle = {"type": "vapi", "required_secrets": ["VAPI_API_KEY"]}
    _write_provider_bundle(
        authoring / "environment-bundle",
        metadata={
            "provider_import": provider_import,
            "provider_lifecycle": provider_lifecycle,
        },
    )
    assert authoring_entrypoint._certify_only(args) == 0
    loaded = load_bundle_v2(authoring / "generic-harness" / "certified-bundle")
    assert loaded.metadata["provider_import"]["source_target_id"] == "asst-source-123"
    assert loaded.metadata["provider_lifecycle"] == provider_lifecycle


def test_certify_only_fails_loud_on_corrupt_prior_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    authoring, args = _certify_args(tmp_path, monkeypatch)
    manifest_path = authoring / "environment-bundle" / "manifest.json"
    manifest_path.parent.mkdir(parents=True)
    manifest_path.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(
        runtime_validation.RuntimeValidationError,
        match="provider_import_prior_manifest_unreadable",
    ):
        authoring_entrypoint._certify_only(args)
