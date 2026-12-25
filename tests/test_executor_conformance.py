"""Conformance tests for alternative ALK harness executors."""

from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path

import pytest

from fi.alk.harness.executor import HarnessExecutor
from fi.alk.harness.executor_contract import (
    EVENTS_ARTIFACT_NAME,
    FAILURE_ARTIFACT_NAME,
    JOB_ARTIFACT_NAME,
    RESULTS_ARTIFACT_NAME,
    SCENARIOS_ARTIFACT_NAME,
    STAGE_FAILED_EVENT,
    STAGE_STARTED_EVENT,
    CanonicalEvent,
    FailureDomain,
    FailureOwner,
    HarnessExecutorProtocol,
    HarnessStage,
    ScenarioEvidenceRecord,
    build_conformance_job,
    check_executor_public_imports,
    summarize_violations,
    validate_executor_run,
    verify_executor_conformance,
)

# Standalone alternative executor source that imports ONLY from the public
# executor_contract module — zero private ALK pipeline imports.
_MINIMAL_ALTERNATIVE_EXECUTOR_SOURCE = 'from __future__ import annotations\n\nimport json\nfrom datetime import datetime, timezone\nfrom pathlib import Path\n\nfrom fi.alk.harness.executor_contract import (\n    EVENTS_ARTIFACT_NAME,\n    FAILURE_ARTIFACT_NAME,\n    JOB_ARTIFACT_NAME,\n    RESULTS_ARTIFACT_NAME,\n    SCENARIOS_ARTIFACT_NAME,\n    STAGE_COMPLETED_EVENT,\n    STAGE_FAILED_EVENT,\n    STAGE_STARTED_EVENT,\n    CanonicalEvent,\n    FailureDomain,\n    HarnessFailure,\n    HarnessJob,\n    HarnessJobStatus,\n    HarnessStage,\n    ScenarioEvidenceRecord,\n    SourceAcquirer,\n)\n\n\nclass MinimalAlternativeExecutor:\n    async def run(\n        self,\n        job: HarnessJob,\n        *,\n        source: Path,\n        output: Path,\n        model: str | None = None,\n        run_model: str | None = None,\n        adjustments_path: Path | None = None,\n    ) -> HarnessJobStatus:\n        output = output.expanduser().resolve()\n        output.mkdir(parents=True, exist_ok=True)\n\n        (output / JOB_ARTIFACT_NAME).write_text(\n            job.model_dump_json(indent=2) + "\\n", encoding="utf-8"\n        )\n\n        scenarios = [\n            {"id": f"scenario-{idx + 1}", "name": f"Scenario {idx + 1}"}\n            for idx in range(max(1, job.scenario_count))\n        ]\n        (output / SCENARIOS_ARTIFACT_NAME).write_text(\n            json.dumps(scenarios, indent=2) + "\\n", encoding="utf-8"\n        )\n\n        events: list[CanonicalEvent] = [\n            CanonicalEvent.create(\n                run_id=job.run_id,\n                test_case_id=job.job_id,\n                event_type=STAGE_STARTED_EVENT,\n                source="alternative_executor",\n                sequence=1,\n                payload={"stage": "running"},\n            )\n        ]\n\n        fail_domain_raw = job.metadata.get("simulate_failure_domain")\n        if isinstance(fail_domain_raw, str):\n            domain = FailureDomain(fail_domain_raw)\n            failure = HarnessFailure(\n                domain=domain,\n                stage=HarnessStage.RUNNING,\n                code=str(job.metadata.get("simulate_failure_code") or "simulated_failure"),\n                message="Simulated executor failure for conformance testing",\n                retryable=domain is not FailureDomain.AGENT,\n            )\n            (output / FAILURE_ARTIFACT_NAME).write_text(\n                failure.model_dump_json(indent=2) + "\\n", encoding="utf-8"\n            )\n            events.append(\n                CanonicalEvent.create(\n                    run_id=job.run_id,\n                    test_case_id=job.job_id,\n                    event_type=STAGE_FAILED_EVENT,\n                    source="alternative_executor",\n                    sequence=2,\n                    payload={\n                        "stage": "running",\n                        "code": failure.code,\n                        "detail": failure.message,\n                    },\n                )\n            )\n            (output / EVENTS_ARTIFACT_NAME).write_text(\n                "\\n".join(e.model_dump_json(exclude_none=True) for e in events) + "\\n",\n                encoding="utf-8",\n            )\n            return HarnessJobStatus(\n                job_id=job.job_id,\n                run_id=job.run_id,\n                stage=HarnessStage.FAILED,\n                updated_at=datetime.now(timezone.utc),\n                detail=failure.code,\n                failure=failure,\n                completed_scenarios=0,\n                total_scenarios=len(scenarios),\n            )\n\n        evidence_dir = output / "evidence"\n        evidence_dir.mkdir(parents=True, exist_ok=True)\n        records: list[dict] = []\n        for scenario in scenarios:\n            rel_trace = f"evidence/{scenario[\'id\']}.json"\n            (output / rel_trace).write_text(\n                json.dumps({"scenario_id": scenario["id"], "source": source.name}) + "\\n",\n                encoding="utf-8",\n            )\n            records.append(\n                ScenarioEvidenceRecord(\n                    scenario_id=scenario["id"],\n                    passed=True,\n                    summary="passed",\n                    metrics={"turns": 1},\n                    artifacts=[rel_trace],\n                ).model_dump()\n            )\n        (output / RESULTS_ARTIFACT_NAME).write_text(\n            json.dumps(records, indent=2) + "\\n", encoding="utf-8"\n        )\n\n        events.append(\n            CanonicalEvent.create(\n                run_id=job.run_id,\n                test_case_id=job.job_id,\n                event_type=STAGE_COMPLETED_EVENT,\n                source="alternative_executor",\n                sequence=2,\n                payload={"stage": "running"},\n            )\n        )\n        (output / EVENTS_ARTIFACT_NAME).write_text(\n            "\\n".join(e.model_dump_json(exclude_none=True) for e in events) + "\\n",\n            encoding="utf-8",\n        )\n        return HarnessJobStatus(\n            job_id=job.job_id,\n            run_id=job.run_id,\n            stage=HarnessStage.COMPLETED,\n            updated_at=datetime.now(timezone.utc),\n            completed_scenarios=len(scenarios),\n            total_scenarios=len(scenarios),\n        )\n\n    async def acquire_and_run(\n        self,\n        job: HarnessJob,\n        *,\n        acquirer: SourceAcquirer,\n        workspace: Path,\n        output: Path,\n        model: str | None = None,\n        run_model: str | None = None,\n    ) -> HarnessJobStatus:\n        source = await acquirer.acquire(job, workspace)\n        return await self.run(\n            job,\n            source=source,\n            output=output,\n            model=model,\n            run_model=run_model,\n        )\n'


def _load_minimal_alternative_executor(tmp_path: Path):
    mod_path = tmp_path / "minimal_alt_executor.py"
    mod_path.write_text(_MINIMAL_ALTERNATIVE_EXECUTOR_SOURCE, encoding="utf-8")
    spec = importlib.util.spec_from_file_location("minimal_alt_executor", mod_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.MinimalAlternativeExecutor(), mod_path


def test_default_harness_executor_satisfies_protocol() -> None:
    assert isinstance(HarnessExecutor(), HarnessExecutorProtocol)


def test_minimal_alternative_executor_uses_only_public_contract_imports() -> None:
    assert check_executor_public_imports(_MINIMAL_ALTERNATIVE_EXECUTOR_SOURCE) == []

    bad_private_symbol = "from fi.alk.harness.cli import _auto\n"
    violations_sym = check_executor_public_imports(bad_private_symbol)
    assert [v.code for v in violations_sym] == ["private_alk_import_forbidden"]
    assert violations_sym[0].category == "isolation"

    bad_private_module = "import fi.alk.harness._deadline\n"
    violations_mod = check_executor_public_imports(bad_private_module)
    assert [v.code for v in violations_mod] == ["private_alk_import_forbidden"]
    assert violations_mod[0].category == "isolation"


def test_minimal_alternative_executor_passes_full_conformance_suite(
    tmp_path: Path,
) -> None:
    source_dir = tmp_path / "agent_repo"
    source_dir.mkdir()
    executor, mod_path = _load_minimal_alternative_executor(tmp_path)

    failing_job = build_conformance_job(
        job_id="conformance-job-fail-env",
        run_id="conformance-run-fail-env",
        source=source_dir,
        scenario_count=2,
        metadata={
            "simulate_failure_domain": FailureDomain.ENVIRONMENT.value,
            "simulate_failure_code": "runtime_boot_failed",
        },
    )

    report = asyncio.run(
        verify_executor_conformance(
            executor,
            source=source_dir,
            work_dir=tmp_path / "work",
            failing_job=failing_job,
            executor_source=mod_path,
        )
    )
    assert report.passed, summarize_violations(report.violations)
    assert set(report.checked_categories) == {
        "lifecycle",
        "artifacts",
        "events",
        "evidence",
        "failure_semantics",
        "isolation",
    }


def test_conformance_catches_missing_or_mismatched_artifacts(tmp_path: Path) -> None:
    source_dir = tmp_path / "agent_repo"
    source_dir.mkdir()
    executor, _ = _load_minimal_alternative_executor(tmp_path)
    job = build_conformance_job(
        job_id="job-artifacts",
        run_id="run-artifacts",
        source=source_dir,
        scenario_count=1,
    )
    out = tmp_path / "out"
    status = asyncio.run(executor.run(job, source=source_dir, output=out))

    # Removing job.json must fail artifacts check
    (out / JOB_ARTIFACT_NAME).unlink()
    report = validate_executor_run(job, status, out, expected_outcome="completed")
    assert not report.passed
    assert "job_artifact_missing" in {v.code for v in report.violations}

    # Writing a mismatched job_id into job.json must fail identity check
    wrong_job = job.model_copy(update={"job_id": "other-job"})
    (out / JOB_ARTIFACT_NAME).write_text(wrong_job.model_dump_json(), encoding="utf-8")
    (out / SCENARIOS_ARTIFACT_NAME).unlink()
    report2 = validate_executor_run(job, status, out, expected_outcome="completed")
    codes = {v.code for v in report2.violations}
    assert "job_artifact_identity_mismatch" in codes
    assert "scenarios_artifact_missing" in codes


def test_conformance_catches_invalid_events_and_duplicate_event_ids(
    tmp_path: Path,
) -> None:
    source_dir = tmp_path / "agent_repo"
    source_dir.mkdir()
    executor, _ = _load_minimal_alternative_executor(tmp_path)
    job = build_conformance_job(
        job_id="job-events",
        run_id="run-events",
        source=source_dir,
        scenario_count=1,
    )
    out = tmp_path / "out"
    status = asyncio.run(executor.run(job, source=source_dir, output=out))

    e1 = CanonicalEvent.create(
        run_id=job.run_id,
        test_case_id=job.job_id,
        event_type=STAGE_STARTED_EVENT,
        source="alt",
        sequence=1,
    ).model_copy(update={"monotonic_ns": 200})
    # Duplicate event_id + regressed monotonic_ns + unexpected failed event
    e2 = e1.model_copy(update={"monotonic_ns": 100, "type": STAGE_FAILED_EVENT})
    (out / EVENTS_ARTIFACT_NAME).write_text(
        e1.model_dump_json(exclude_none=True)
        + "\n"
        + e2.model_dump_json(exclude_none=True)
        + "\n",
        encoding="utf-8",
    )

    report = validate_executor_run(job, status, out, expected_outcome="completed")
    codes = {v.code for v in report.violations}
    assert "event_id_duplicate" in codes
    assert "event_monotonic_regressed" in codes
    assert "stage_completed_event_missing" in codes
    assert "stage_failed_event_unexpected" in codes


def test_conformance_catches_invalid_evidence_and_path_traversal(
    tmp_path: Path,
) -> None:
    source_dir = tmp_path / "agent_repo"
    source_dir.mkdir()
    executor, _ = _load_minimal_alternative_executor(tmp_path)
    job = build_conformance_job(
        job_id="job-evidence",
        run_id="run-evidence",
        source=source_dir,
        scenario_count=2,
    )
    out = tmp_path / "out"
    status = asyncio.run(executor.run(job, source=source_dir, output=out))

    # Create a file outside output/ and try to reference it via ../
    outside = tmp_path / "secret.txt"
    outside.write_text("outside", encoding="utf-8")
    tampered = [
        ScenarioEvidenceRecord(
            scenario_id="scenario-1",
            passed=True,
            artifacts=["../secret.txt"],
        ).model_dump()
    ]
    (out / RESULTS_ARTIFACT_NAME).write_text(json.dumps(tampered), encoding="utf-8")

    report = validate_executor_run(job, status, out, expected_outcome="completed")
    codes = {v.code for v in report.violations}
    assert "evidence_artifact_path_invalid" in codes
    assert "evidence_count_mismatch" in codes
    assert "evidence_missing_scenarios" in codes


def test_conformance_catches_broken_failure_semantics(tmp_path: Path) -> None:
    source_dir = tmp_path / "agent_repo"
    source_dir.mkdir()
    executor, _ = _load_minimal_alternative_executor(tmp_path)
    job = build_conformance_job(
        job_id="job-fail",
        run_id="run-fail",
        source=source_dir,
        scenario_count=1,
        metadata={
            "simulate_failure_domain": FailureDomain.INFRASTRUCTURE.value,
            "simulate_failure_code": "worker_oom",
        },
    )
    out = tmp_path / "out"
    status = asyncio.run(executor.run(job, source=source_dir, output=out))

    # Missing failure.json and status.failure=None must both be caught
    (out / FAILURE_ARTIFACT_NAME).unlink()
    bad_status = status.model_copy(
        update={"stage": HarnessStage.RUNNING, "failure": None}
    )
    report = validate_executor_run(job, bad_status, out, expected_outcome="failed")
    codes = {v.code for v in report.violations}
    assert "status_stage_non_terminal" in codes
    assert "failed_status_missing_failure" in codes
    assert "failure_artifact_missing" in codes

    # Completed run leaving a stale failure.json must also be caught
    ok_job = build_conformance_job(
        job_id="job-ok-stale-fail",
        run_id="run-ok-stale-fail",
        source=source_dir,
        scenario_count=1,
    )
    ok_out = tmp_path / "ok_out"
    ok_status = asyncio.run(executor.run(ok_job, source=source_dir, output=ok_out))
    (ok_out / FAILURE_ARTIFACT_NAME).write_text("{}", encoding="utf-8")
    ok_report = validate_executor_run(
        ok_job, ok_status, ok_out, expected_outcome="completed"
    )
    assert "completed_run_has_failure_file" in {v.code for v in ok_report.violations}


@pytest.mark.parametrize(
    ("domain", "expected_owner", "expected_category"),
    [
        (FailureDomain.AGENT, FailureOwner.CUSTOMER_AGENT, "agent_failure"),
        (FailureDomain.ENVIRONMENT, FailureOwner.FUTUREAGI, "system_failure"),
        (FailureDomain.INFRASTRUCTURE, FailureOwner.FUTUREAGI, "system_failure"),
    ],
)
def test_conformance_verifies_customer_failure_owner_separation(
    tmp_path: Path,
    domain: FailureDomain,
    expected_owner: FailureOwner,
    expected_category: str,
) -> None:
    source_dir = tmp_path / "agent_repo"
    source_dir.mkdir()
    executor, _ = _load_minimal_alternative_executor(tmp_path)
    job = build_conformance_job(
        job_id=f"job-owner-{domain.value}",
        run_id=f"run-owner-{domain.value}",
        source=source_dir,
        scenario_count=1,
        metadata={
            "simulate_failure_domain": domain.value,
            "simulate_failure_code": f"err_{domain.value}",
        },
    )
    out = tmp_path / f"out_{domain.value}"
    status = asyncio.run(executor.run(job, source=source_dir, output=out))
    report = validate_executor_run(job, status, out, expected_outcome="failed")
    assert report.passed, summarize_violations(report.violations)
    assert status.failure is not None
    assert status.failure.owner is expected_owner
    assert status.failure.for_customer().category == expected_category
