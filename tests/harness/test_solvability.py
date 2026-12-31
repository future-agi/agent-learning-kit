"""Tests for Phase 5 (Steps 5.1 & 5.2): run_frozen_bundle extraction, post-seal pass@k
solvability sampling, classification, procedural-coverage.json keys, and cli solvability."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk.harness.cli import build_parser
from fi.alk.harness.job import HarnessJob
from fi.alk.harness.local_certified_runtime import LocalCertifiedSink, run_frozen_bundle
from fi.alk.harness.solvability import (
    DEFAULT_REFERENCE_MODEL,
    PROCEDURAL_COVERAGE_FILE,
    PROCEDURAL_COVERAGE_SCHEMA_VERSION,
    build_coverage_report,
    classify_scenario_receipts,
    run_solvability,
    sample_solvability_scenarios,
)


def _setup_authoring(
    tmp_path: Path,
    *,
    environment_needs: list[str] = ["browser"],
    site_mode: str = "simulated",
    scenarios: list[tuple[str, str]] | None = None,
) -> tuple[Path, Path]:
    source = tmp_path / "source"
    source.mkdir(parents=True, exist_ok=True)
    authoring = tmp_path / "authoring"
    bundle = authoring / "generic-harness" / "certified-bundle"
    bundle.mkdir(parents=True, exist_ok=True)

    contract: dict[str, Any] = {
        "agent": "portal_agent",
        "one_liner": "Operates portal",
        "modality": "chat",
        "environment_needs": environment_needs,
        "real_use_cases": ["Approve orders"],
    }
    if environment_needs:
        contract["surface"] = {
            "sites": [
                {
                    "name": "Portal",
                    "purpose": "Orders",
                    "host": "portal.acme.test"
                    if site_mode == "simulated"
                    else "portal.example.com",
                    "mode": site_mode,
                }
            ]
        }
    (bundle / "contract.json").write_text(json.dumps(contract), encoding="utf-8")
    (bundle / "manifest.json").write_text(
        json.dumps({"digest": "sha256:" + "f" * 64}), encoding="utf-8"
    )

    for key, use_case in (
        scenarios
        if scenarios is not None
        else [
            ("case_impossible", "Approvals"),
            ("case_kept", "Approvals"),
            ("case_trivial", "Billing"),
            ("case_errored", "Billing"),
        ]
    ):
        sdir = bundle / "scenarios" / key
        sdir.mkdir(parents=True)
        (sdir / "scenario.json").write_text(
            json.dumps({"name": key, "use_case": use_case}), encoding="utf-8"
        )

    job = HarnessJob.model_validate(
        {
            "job_id": "00000000-0000-0000-0000-000000000010",
            "run_id": "00000000-0000-0000-0000-000000000011",
            "execution": "local",
            "scenario_count": 4,
            "source": {"kind": "archive", "archive_artifact_id": "portal-archive"},
            "agent": {"connector": "http"},
        }
    )
    (tmp_path / "job.json").write_text(job.model_dump_json(), encoding="utf-8")
    return authoring, source


def test_run_frozen_bundle_is_exported() -> None:
    assert callable(run_frozen_bundle)


def test_deterministic_sampling_per_category() -> None:
    records = [
        {"scenario_key": f"a_{i}", "use_case": "Approvals"} for i in range(5)
    ] + [{"scenario_key": f"b_{i}", "use_case": "Billing"} for i in range(5)]

    first = sample_solvability_scenarios(
        records, suite_digest="sha256:abc", per_category=2
    )
    second = sample_solvability_scenarios(
        list(reversed(records)), suite_digest="sha256:abc", per_category=2
    )
    assert first == second
    assert len(first) == 4
    assert sum(1 for k in first if k.startswith("a_")) == 2
    assert sum(1 for k in first if k.startswith("b_")) == 2

    # Different digest changes ordering deterministically
    other = sample_solvability_scenarios(
        records, suite_digest="sha256:xyz", per_category=2
    )
    assert len(other) == 4


def test_classification_0_2_4_and_errored() -> None:
    def _receipts(statuses: list[str]) -> list[SimpleNamespace]:
        return [SimpleNamespace(status=s) for s in statuses]

    assert classify_scenario_receipts(_receipts(["failed"] * 4), k=4) == {
        "passes": 0,
        "attempts": 4,
        "verdict": "impossible",
    }
    assert classify_scenario_receipts(
        _receipts(["passed", "failed", "passed", "failed"]), k=4
    ) == {
        "passes": 2,
        "attempts": 4,
        "verdict": "kept",
    }
    assert classify_scenario_receipts(_receipts(["passed"] * 4), k=4) == {
        "passes": 4,
        "attempts": 4,
        "verdict": "trivial",
    }
    assert (
        classify_scenario_receipts(
            _receipts(["passed", "errored", "passed", "passed"]), k=4
        )["verdict"]
        == "ungraded"
    )
    assert (
        classify_scenario_receipts(_receipts(["passed", "failed"]), k=4)["verdict"]
        == "ungraded"
    )

    report = build_coverage_report(
        ["s_imp", "s_kept", "s_triv", "s_err"],
        {
            "s_imp": _receipts(["failed"] * 4),
            "s_kept": _receipts(["passed", "failed", "passed", "failed"]),
            "s_triv": _receipts(["passed"] * 4),
            "s_err": _receipts(["passed", "errored", "passed", "passed"]),
        },
        k=4,
    )
    assert report["schema_version"] == PROCEDURAL_COVERAGE_SCHEMA_VERSION
    assert report["k"] == 4
    assert report["total_variants"] == 4
    assert report["total_evaluated"] == 4
    assert report["kept_count"] == 1
    assert report["dropped_impossible_count"] == 1
    assert report["dropped_too_hard_count"] == 0
    assert report["dropped_trivial_count"] == 1
    assert report["dropped_ungraded_count"] == 1
    assert report["excluded"] == ["s_imp"]
    assert report["rl_excluded"] == ["s_imp", "s_triv"]


def test_run_solvability_end_to_end_with_fake_runner_and_ui_keys(
    tmp_path: Path,
) -> None:
    authoring, source = _setup_authoring(tmp_path)
    captured_jobs: list[HarnessJob] = []

    scripted_statuses = {
        "case_impossible": ["failed", "failed", "failed", "failed"],
        "case_kept": ["passed", "failed", "passed", "failed"],
        "case_trivial": ["passed", "passed", "passed", "passed"],
        "case_errored": ["passed", "errored", "passed", "passed"],
    }

    async def fake_runner(
        job: HarnessJob,
        *,
        source: Path,
        bundle_dir: Path,
        work: Path,
        sink: LocalCertifiedSink,
    ) -> tuple[int, int]:
        del source, bundle_dir, work
        captured_jobs.append(job)
        for entry in job.metadata["execution_manifest"]:
            src_key = entry["scenario_key"]
            idx = entry["trial_index"] - 1
            status = scripted_statuses[src_key][idx]
            sink.receipts.append(
                SimpleNamespace(scenario_key=entry["execution_key"], status=status)  # type: ignore[arg-type]
            )
        return 0, len(sink.receipts)

    report = asyncio.run(
        run_solvability(
            authoring=authoring,
            source=source,
            k=4,
            per_category=2,
            model=DEFAULT_REFERENCE_MODEL,
            budget_seconds=60.0,
            runner=fake_runner,
        )
    )
    assert len(captured_jobs) == 1
    solv_job = captured_jobs[0]
    assert solv_job.agent.connector == "hosted_agent"
    assert solv_job.agent.config["name"] == "reference-solver"
    assert solv_job.agent.config["model"] == DEFAULT_REFERENCE_MODEL
    assert solv_job.metadata["reference_solver"] is True
    assert len(solv_job.metadata["execution_manifest"]) == 16  # 4 scenarios * k=4

    cov_path = authoring / "generic-harness" / PROCEDURAL_COVERAGE_FILE
    assert cov_path.is_file()
    saved = json.loads(cov_path.read_text(encoding="utf-8"))
    assert saved == report

    # Keys consumed by FE/BrowserSitesCard.jsx:414-447
    for ui_key in (
        "k",
        "total_variants",
        "kept_count",
        "dropped_impossible_count",
        "dropped_too_hard_count",
        "dropped_trivial_count",
    ):
        assert ui_key in saved
    assert saved["excluded"] == ["case_impossible"]
    assert set(saved["rl_excluded"]) == {"case_impossible", "case_trivial"}


def test_run_solvability_skips_live_site_and_non_cua(tmp_path: Path) -> None:
    live_auth, live_src = _setup_authoring(tmp_path / "live", site_mode="live")
    live_res = asyncio.run(run_solvability(authoring=live_auth, source=live_src))
    assert live_res == {"skipped": "live_site"}
    assert json.loads(
        (live_auth / "generic-harness" / PROCEDURAL_COVERAGE_FILE).read_text(
            encoding="utf-8"
        )
    ) == {"skipped": "live_site"}

    chat_auth, chat_src = _setup_authoring(tmp_path / "chat", environment_needs=[])
    chat_res = asyncio.run(run_solvability(authoring=chat_auth, source=chat_src))
    assert chat_res == {"skipped": "not_cua"}


def test_run_solvability_budget_timeout_marks_unfinished_ungraded(
    tmp_path: Path,
) -> None:
    authoring, source = _setup_authoring(tmp_path)

    async def slow_runner(job, *, source, bundle_dir, work, sink):
        del job, source, bundle_dir, work, sink
        await asyncio.sleep(5)
        return 0, 0

    report = asyncio.run(
        run_solvability(
            authoring=authoring,
            source=source,
            k=4,
            per_category=2,
            budget_seconds=0.05,
            runner=slow_runner,
        )
    )
    assert report["dropped_ungraded_count"] == 4
    assert all(entry["verdict"] == "ungraded" for entry in report["scenarios"].values())


def test_cli_solvability_subparser_defaults() -> None:
    parser = build_parser()
    args = parser.parse_args(
        ["solvability", "--authoring", "/work/authoring", "--source", "/work/source"]
    )
    assert args.authoring == "/work/authoring"
    assert args.source == "/work/source"
    assert args.k == 4
    assert args.per_category == 2
    assert args.model is None
    assert args.budget_seconds == 1800.0


def test_solvability_resolves_scenario_key_and_survives_runner_errors(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.scenario_source import ScenarioDocumentInvalid

    authoring, source = _setup_authoring(tmp_path, scenarios=[])
    bundle = authoring / "generic-harness" / "certified-bundle"
    sdir = bundle / "scenarios" / "folder_slug"
    sdir.mkdir(parents=True)
    (sdir / "scenario.json").write_text(
        json.dumps(
            {
                "scenario_key": "explicit-key-1",
                "name": "display-name",
                "use_case": "Approvals",
            }
        ),
        encoding="utf-8",
    )

    seen_keys: list[str] = []

    async def invalid_doc_runner(job, *, source, bundle_dir, work, sink):
        del source, bundle_dir, work, sink
        seen_keys.extend(e["scenario_key"] for e in job.metadata["execution_manifest"])
        raise ScenarioDocumentInvalid("bad check syntax")

    report = asyncio.run(
        run_solvability(
            authoring=authoring,
            source=source,
            k=2,
            per_category=2,
            runner=invalid_doc_runner,
        )
    )
    assert set(seen_keys) == {"explicit-key-1"}
    assert "explicit-key-1" in report["scenarios"]
    assert report["scenarios"]["explicit-key-1"]["verdict"] == "ungraded"
    assert "ScenarioDocumentInvalid: bad check syntax" in report["runner_error"]
    cov_path = authoring / "generic-harness" / PROCEDURAL_COVERAGE_FILE
    assert cov_path.is_file()
    assert json.loads(cov_path.read_text(encoding="utf-8")) == report


def test_run_solvability_fails_loud_when_runner_errors_with_zero_graded(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.local_certified_runtime import LocalCertifiedRunError

    authoring, source = _setup_authoring(tmp_path)

    async def crashing_runner(job, *, source, bundle_dir, work, sink):
        del job, source, bundle_dir, work, sink
        raise LocalCertifiedRunError(
            "infrastructure",
            "call_failed",
            "TypeError: surface_task_for() got multiple values for argument 'bundle_dir' "
            "(token=sk-ant-api03-SECRET1234567890abcdef)",
            completed_scenarios=0,
        )

    with pytest.raises(LocalCertifiedRunError, match="surface_task_for"):
        asyncio.run(
            run_solvability(
                authoring=authoring,
                source=source,
                k=4,
                per_category=2,
                runner=crashing_runner,
            )
        )

    cov_path = authoring / "generic-harness" / PROCEDURAL_COVERAGE_FILE
    assert cov_path.is_file()
    saved = json.loads(cov_path.read_text(encoding="utf-8"))
    assert saved["kept_count"] == 0
    assert saved["dropped_ungraded_count"] == 4
    assert "infrastructure:call_failed:" in saved["runner_error"]
    assert "surface_task_for" in saved["runner_error"]
    assert "sk-ant-api03-SECRET1234567890abcdef" not in saved["runner_error"]


def test_run_solvability_fails_loud_on_inner_timeout_error_with_zero_graded(
    tmp_path: Path,
) -> None:
    authoring, source = _setup_authoring(tmp_path)

    async def inner_timeout_runner(job, *, source, bundle_dir, work, sink):
        del job, source, bundle_dir, work, sink
        raise TimeoutError("cdp_transport timed out")

    with pytest.raises(TimeoutError, match="cdp_transport timed out"):
        asyncio.run(
            run_solvability(
                authoring=authoring,
                source=source,
                k=4,
                per_category=2,
                budget_seconds=60.0,
                runner=inner_timeout_runner,
            )
        )

    cov_path = authoring / "generic-harness" / PROCEDURAL_COVERAGE_FILE
    saved = json.loads(cov_path.read_text(encoding="utf-8"))
    assert "TimeoutError: cdp_transport timed out" in saved["runner_error"]


def test_run_solvability_preserves_partial_graded_results_on_runner_error(
    tmp_path: Path,
) -> None:
    from types import SimpleNamespace

    from fi.alk.harness.local_certified_runtime import LocalCertifiedRunError

    authoring, source = _setup_authoring(tmp_path)

    async def partial_runner(job, *, source, bundle_dir, work, sink):
        del source, bundle_dir, work
        entries = job.metadata["execution_manifest"]
        first_key = entries[0]["scenario_key"]
        first_entries = [e for e in entries if e["scenario_key"] == first_key]
        for idx, entry in enumerate(first_entries):
            sink.receipts.append(
                SimpleNamespace(
                    scenario_key=entry["execution_key"],
                    status="passed" if idx < 2 else "failed",
                )
            )
        raise LocalCertifiedRunError(
            "environment",
            "world_unavailable",
            "world died mid-run",
            completed_scenarios=len(first_entries),
        )

    report = asyncio.run(
        run_solvability(
            authoring=authoring,
            source=source,
            k=4,
            per_category=2,
            runner=partial_runner,
        )
    )
    assert report["kept_count"] == 1
    assert report["dropped_ungraded_count"] == 3
    assert "environment:world_unavailable: world died mid-run" in report["runner_error"]
    cov_path = authoring / "generic-harness" / PROCEDURAL_COVERAGE_FILE
    assert json.loads(cov_path.read_text(encoding="utf-8")) == report


def test_run_solvability_writes_coverage_when_budget_cancel_cleanup_raises(
    tmp_path: Path,
) -> None:
    authoring, source = _setup_authoring(tmp_path)

    async def cleanup_failing_runner(job, *, source, bundle_dir, work, sink):
        del job, source, bundle_dir, work, sink
        try:
            await asyncio.sleep(5)
        finally:
            raise RuntimeError("pool.close failed")

    with pytest.raises(RuntimeError, match="pool.close failed"):
        asyncio.run(
            run_solvability(
                authoring=authoring,
                source=source,
                k=4,
                per_category=2,
                budget_seconds=0.05,
                runner=cleanup_failing_runner,
            )
        )

    cov_path = authoring / "generic-harness" / PROCEDURAL_COVERAGE_FILE
    assert cov_path.is_file()
    saved = json.loads(cov_path.read_text(encoding="utf-8"))
    assert "RuntimeError: pool.close failed" in saved["runner_error"]
    assert saved["runner_fatal"] is True


def test_runner_fatal_marker_set_only_on_fatal_zero_graded_crashes(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.local_certified_runtime import LocalCertifiedRunError
    from fi.alk.harness.scenario_source import ScenarioDocumentInvalid
    from fi.alk.harness.solvability import (
        is_solvability_coverage_complete,
        is_solvability_coverage_failed,
    )

    # 1. Fatal crash with 0 graded -> sets runner_fatal=True and fails loud.
    auth_fatal, src_fatal = _setup_authoring(tmp_path / "fatal")

    async def _fatal_runner(job, *, source, bundle_dir, work, sink):
        del job, source, bundle_dir, work, sink
        raise LocalCertifiedRunError(
            "infrastructure",
            "call_failed",
            "surface_observe_failed",
            completed_scenarios=0,
        )

    with pytest.raises(LocalCertifiedRunError):
        asyncio.run(
            run_solvability(
                authoring=auth_fatal, source=src_fatal, k=4, runner=_fatal_runner
            )
        )
    fatal_doc = json.loads(
        (auth_fatal / "generic-harness" / PROCEDURAL_COVERAGE_FILE).read_text(
            encoding="utf-8"
        )
    )
    assert fatal_doc["runner_fatal"] is True
    assert is_solvability_coverage_failed(fatal_doc) is True
    assert is_solvability_coverage_complete(fatal_doc) is False

    # 2. ScenarioDocumentInvalid (exit 0) -> NO runner_fatal, considered complete.
    auth_doc, src_doc = _setup_authoring(tmp_path / "doc_err")

    async def _doc_err_runner(job, *, source, bundle_dir, work, sink):
        del job, source, bundle_dir, work, sink
        raise ScenarioDocumentInvalid("bad doc")

    doc_report = asyncio.run(
        run_solvability(
            authoring=auth_doc, source=src_doc, k=2, runner=_doc_err_runner
        )
    )
    assert "runner_fatal" not in doc_report
    assert is_solvability_coverage_failed(doc_report) is False
    assert is_solvability_coverage_complete(doc_report, allow_skipped=False) is True

    # 3. Clean budget timeout -> NO runner_fatal, considered complete.
    auth_to, src_to = _setup_authoring(tmp_path / "timeout")

    async def _slow_runner(job, *, source, bundle_dir, work, sink):
        del job, source, bundle_dir, work, sink
        await asyncio.sleep(5)
        return 0, 0

    to_report = asyncio.run(
        run_solvability(
            authoring=auth_to,
            source=src_to,
            k=2,
            budget_seconds=0.05,
            runner=_slow_runner,
        )
    )
    assert "runner_fatal" not in to_report
    assert is_solvability_coverage_failed(to_report) is False
    assert is_solvability_coverage_complete(to_report, allow_skipped=False) is True


def test_verify_solvability_coverage_edge_cases(tmp_path: Path) -> None:
    from fi.alk.harness.job import FailureDomain
    from fi.alk.harness.solvability import (
        SolvabilityCoverageError,
        verify_solvability_coverage,
    )

    def _make_job(metadata: dict[str, Any] | None = None) -> HarnessJob:
        return HarnessJob.model_validate(
            {
                "job_id": "00000000-0000-0000-0000-000000000020",
                "run_id": "00000000-0000-0000-0000-000000000021",
                "execution": "local",
                "scenario_count": 3,
                "source": {"kind": "archive", "archive_artifact_id": "desk-archive"},
                "agent": {"connector": "http"},
                "metadata": metadata or {},
            }
        )

    # 1. Desktop-only contract with surface: null + require_present=True
    work = tmp_path / "desktop_only"
    bundle = work / "bundle"
    bundle.mkdir(parents=True)
    (bundle / "contract.json").write_text(
        json.dumps(
            {
                "agent": "desktop_agent",
                "one_liner": "Operates desktop",
                "modality": "chat",
                "environment_needs": ["desktop"],
                "surface": None,
                "real_use_cases": ["Inspect windows"],
            }
        ),
        encoding="utf-8",
    )
    job = _make_job()

    # Missing file with require_present=False passes.
    verify_solvability_coverage(work, bundle, job, require_present=False)

    # Missing file with require_present=True fails with solvability_coverage_missing (no TypeError on surface: null).
    with pytest.raises(SolvabilityCoverageError) as exc_missing:
        verify_solvability_coverage(work, bundle, job, require_present=True)
    assert exc_missing.value.code == "solvability_coverage_missing"
    assert exc_missing.value.domain is FailureDomain.ENVIRONMENT

    cov_path = work / "authoring" / "generic-harness" / PROCEDURAL_COVERAGE_FILE
    cov_path.parent.mkdir(parents=True, exist_ok=True)

    # Skipped doc on non-live desktop CUA fails with solvability_coverage_mismatch.
    cov_path.write_text(json.dumps({"skipped": "not_cua"}), encoding="utf-8")
    with pytest.raises(SolvabilityCoverageError) as exc_mismatch:
        verify_solvability_coverage(work, bundle, job, require_present=True)
    assert exc_mismatch.value.code == "solvability_coverage_mismatch"

    # ScenarioDocumentInvalid doc (runner_error without runner_fatal) PASSES even with require_present=True!
    cov_path.write_text(
        json.dumps(
            {
                "schema_version": PROCEDURAL_COVERAGE_SCHEMA_VERSION,
                "k": 4,
                "total_variants": 3,
                "total_evaluated": 3,
                "kept_count": 0,
                "dropped_impossible_count": 0,
                "dropped_trivial_count": 0,
                "dropped_ungraded_count": 3,
                "runner_error": "ScenarioDocumentInvalid: bad check",
            }
        ),
        encoding="utf-8",
    )
    verify_solvability_coverage(work, bundle, job, require_present=True)

    # Fatal doc (runner_fatal=True) fails loud even when require_present=False, preserving domain prefix!
    cov_path.write_text(
        json.dumps(
            {
                "schema_version": PROCEDURAL_COVERAGE_SCHEMA_VERSION,
                "k": 4,
                "total_variants": 3,
                "total_evaluated": 3,
                "kept_count": 0,
                "dropped_impossible_count": 0,
                "dropped_trivial_count": 0,
                "dropped_ungraded_count": 3,
                "runner_error": "infrastructure:call_failed: desktop terminated",
                "runner_fatal": True,
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(SolvabilityCoverageError) as exc_fatal:
        verify_solvability_coverage(work, bundle, job, require_present=False)
    assert exc_fatal.value.code == "solvability_coverage_failed"
    assert exc_fatal.value.domain is FailureDomain.INFRASTRUCTURE

    # Non-string runner_error defaults cleanly to INFRASTRUCTURE.
    cov_path.write_text(
        json.dumps({"runner_fatal": True, "runner_error": 123}),
        encoding="utf-8",
    )
    with pytest.raises(SolvabilityCoverageError) as exc_non_str:
        verify_solvability_coverage(work, bundle, job, require_present=False)
    assert exc_non_str.value.domain is FailureDomain.INFRASTRUCTURE

    # provided_bundle and simulation_only bypass the gate cleanly.
    verify_solvability_coverage(
        work, bundle, _make_job({"provided_bundle": True}), require_present=True
    )
    verify_solvability_coverage(
        work, bundle, _make_job({"simulation_only": True}), require_present=True
    )

    # Corrupt JSON: ignored with warning when require_present=False; fails when require_present=True.
    cov_path.write_text("{corrupt-json", encoding="utf-8")
    verify_solvability_coverage(work, bundle, job, require_present=False)
    with pytest.raises(SolvabilityCoverageError) as exc_corrupt:
        verify_solvability_coverage(work, bundle, job, require_present=True)
    assert exc_corrupt.value.code == "solvability_coverage_invalid"

    # Missing contract.json when require_present=True -> typed contract_invalid error (never raw OSError).
    empty_work = tmp_path / "no_contract"
    empty_bundle = empty_work / "bundle"
    empty_bundle.mkdir(parents=True)
    verify_solvability_coverage(empty_work, empty_bundle, job, require_present=False)
    with pytest.raises(SolvabilityCoverageError) as exc_no_contract:
        verify_solvability_coverage(empty_work, empty_bundle, job, require_present=True)
    assert exc_no_contract.value.code == "solvability_coverage_contract_invalid"

    # Corrupt contract.json when require_present=True -> typed contract_invalid error.
    (empty_bundle / "contract.json").write_text("{not-json", encoding="utf-8")
    with pytest.raises(SolvabilityCoverageError) as exc_bad_contract:
        verify_solvability_coverage(empty_work, empty_bundle, job, require_present=True)
    assert exc_bad_contract.value.code == "solvability_coverage_contract_invalid"

    # Non-CUA and live-site contracts pass with require_present=True and NO procedural-coverage.json.
    non_cua_work = tmp_path / "non_cua"
    non_cua_bundle = non_cua_work / "bundle"
    non_cua_bundle.mkdir(parents=True)
    (non_cua_bundle / "contract.json").write_text(
        json.dumps(
            {
                "agent": "chat_agent",
                "one_liner": "Pure chat",
                "modality": "chat",
                "environment_needs": [],
                "real_use_cases": ["Answer questions"],
            }
        ),
        encoding="utf-8",
    )
    verify_solvability_coverage(non_cua_work, non_cua_bundle, job, require_present=True)

    live_work = tmp_path / "live_site"
    live_bundle = live_work / "bundle"
    live_bundle.mkdir(parents=True)
    (live_bundle / "contract.json").write_text(
        json.dumps(
            {
                "agent": "live_agent",
                "one_liner": "Live site",
                "modality": "chat",
                "environment_needs": ["browser"],
                "surface": {
                    "sites": [
                        {
                            "name": "Live",
                            "purpose": "Browse",
                            "host": "live.example.com",
                            "mode": "live",
                        }
                    ]
                },
                "real_use_cases": ["Browse"],
            }
        ),
        encoding="utf-8",
    )
    verify_solvability_coverage(live_work, live_bundle, job, require_present=True)

    # Non-object JSON body and incomplete dict fail with expected codes under require_present=True.
    cov_path.write_text("[]", encoding="utf-8")
    verify_solvability_coverage(work, bundle, job, require_present=False)
    with pytest.raises(SolvabilityCoverageError) as exc_list:
        verify_solvability_coverage(work, bundle, job, require_present=True)
    assert exc_list.value.code == "solvability_coverage_invalid"

    cov_path.write_text(json.dumps({"total_evaluated": 3, "kept_count": 0}), encoding="utf-8")
    with pytest.raises(SolvabilityCoverageError) as exc_incomp:
        verify_solvability_coverage(work, bundle, job, require_present=True)
    assert exc_incomp.value.code == "solvability_coverage_incomplete"


def test_bug30_resolve_reference_model_precedence_and_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bug #30: cli solvability & run_solvability honor sandbox model env vars instead of stale 3.7-flash."""
    from fi.alk.harness.solvability import resolve_reference_model

    for env_name in (
        "ALK_SOLVABILITY_MODEL",
        "ALK_HARNESS_MODEL",
        "SIMULATOR_LLM_MODEL",
        "ALK_VISUAL_JUDGE_MODEL",
    ):
        monkeypatch.delenv(env_name, raising=False)

    # 1. Clean env falls back to DEFAULT_REFERENCE_MODEL.
    assert resolve_reference_model() == DEFAULT_REFERENCE_MODEL

    # 2. ALK_HARNESS_MODEL (prefixed and bare gemini-*) resolves to vertex_ai/gemini-3.8-flash.
    monkeypatch.setenv("ALK_HARNESS_MODEL", "vertex_ai/gemini-3.8-flash")
    assert resolve_reference_model() == "vertex_ai/gemini-3.8-flash"

    monkeypatch.setenv("ALK_HARNESS_MODEL", "gemini-3.8-flash")
    assert resolve_reference_model() == "vertex_ai/gemini-3.8-flash"

    # 3. Non-Vertex ALK_HARNESS_MODEL safely skips to SIMULATOR_LLM_MODEL or default without crashing AgentSpec.
    monkeypatch.setenv("ALK_HARNESS_MODEL", "claude-sonnet-4-6")
    assert resolve_reference_model() == DEFAULT_REFERENCE_MODEL
    monkeypatch.setenv("SIMULATOR_LLM_MODEL", "gemini-3.8-flash")
    assert resolve_reference_model() == "vertex_ai/gemini-3.8-flash"

    # 4. ALK_SOLVABILITY_MODEL beats ALK_HARNESS_MODEL; explicit model beats all env vars.
    monkeypatch.setenv("ALK_HARNESS_MODEL", "vertex_ai/gemini-3.7-flash")
    monkeypatch.setenv("ALK_SOLVABILITY_MODEL", "gemini-3.8-flash")
    assert resolve_reference_model() == "vertex_ai/gemini-3.8-flash"
    assert resolve_reference_model("vertex_ai/gemini-3.7-flash") == "vertex_ai/gemini-3.7-flash"

    # 5. Invalid explicit or ALK_SOLVABILITY_MODEL fails fast up front with ValueError.
    with pytest.raises(ValueError, match="Unsupported solvability reference model"):
        resolve_reference_model("vertex_ai/nonexistent-model")
    monkeypatch.setenv("ALK_SOLVABILITY_MODEL", "vertex_ai/nonexistent-model")
    with pytest.raises(ValueError, match="Unsupported ALK_SOLVABILITY_MODEL"):
        resolve_reference_model()

    # 6. End-to-end run_solvability picks up ALK_HARNESS_MODEL=vertex_ai/gemini-3.8-flash when model=None.
    monkeypatch.delenv("ALK_SOLVABILITY_MODEL", raising=False)
    monkeypatch.setenv("ALK_HARNESS_MODEL", "vertex_ai/gemini-3.8-flash")
    authoring, source = _setup_authoring(tmp_path / "cua")
    seen_models: list[str] = []

    async def capture_runner(job, *, source, bundle_dir, work, sink):
        del source, bundle_dir, work, sink
        seen_models.append(job.agent.config["model"])
        return 0, 0

    asyncio.run(
        run_solvability(
            authoring=authoring, source=source, k=1, per_category=1, runner=capture_runner
        )
    )
    assert seen_models == ["vertex_ai/gemini-3.8-flash"]

    # 7. Non-CUA skip happens BEFORE model resolution, so a bad ALK_SOLVABILITY_MODEL never fails non-CUA jobs.
    monkeypatch.setenv("ALK_SOLVABILITY_MODEL", "vertex_ai/bad-model")
    non_cua_auth, non_cua_src = _setup_authoring(
        tmp_path / "non_cua", environment_needs=[]
    )
    skipped = asyncio.run(
        run_solvability(authoring=non_cua_auth, source=non_cua_src, k=1, runner=capture_runner)
    )
    assert skipped == {"skipped": "not_cua"}

    # 8. Invalid explicit/env model on a CUA job overwrites stale procedural-coverage.json with runner_fatal=True.
    bad_cua_auth, bad_cua_src = _setup_authoring(tmp_path / "bad_model_cua")
    stale_cov = bad_cua_auth / "generic-harness" / PROCEDURAL_COVERAGE_FILE
    stale_cov.parent.mkdir(parents=True, exist_ok=True)
    stale_cov.write_text(json.dumps({"kept_count": 1}), encoding="utf-8")
    with pytest.raises(ValueError, match="Unsupported ALK_SOLVABILITY_MODEL"):
        asyncio.run(
            run_solvability(
                authoring=bad_cua_auth,
                source=bad_cua_src,
                k=1,
                per_category=1,
                runner=capture_runner,
            )
        )
    written = json.loads(stale_cov.read_text(encoding="utf-8"))
    assert written["runner_fatal"] is True
    assert "Unsupported ALK_SOLVABILITY_MODEL" in written["runner_error"]


def test_cli_solvability_establishes_isolation_before_runner_and_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from fi.alk.harness import cli, privilege, solvability

    authoring, source = _setup_authoring(tmp_path)
    args = build_parser().parse_args(
        [
            "solvability",
            "--authoring",
            str(authoring),
            "--source",
            str(source),
            "--k",
            "1",
            "--per-category",
            "1",
        ]
    )

    # 1. Normal path: establish_isolation() and disable_dumpable() run BEFORE run_solvability().
    events: list[str] = []

    def fake_establish():
        events.append("establish_isolation")
        return privilege.IsolationMode.PER_USER

    def fake_dumpable():
        events.append("disable_dumpable")
        raise OSError("not supported on host")

    async def fake_run_solvability(**kwargs):
        events.append("run_solvability")
        return {"kept_count": 1}

    monkeypatch.setattr(privilege, "establish_isolation", fake_establish)
    monkeypatch.setattr(privilege, "disable_dumpable", fake_dumpable)
    monkeypatch.setattr(solvability, "run_solvability", fake_run_solvability)

    rc = asyncio.run(cli._solvability(args))
    assert rc == 0
    assert events == ["establish_isolation", "disable_dumpable", "run_solvability"]

    # 2. Fail-closed path: IsolationUnavailable returns exit code 2 without invoking run_solvability().
    events.clear()

    def failing_establish():
        events.append("establish_isolation_failed")
        raise privilege.IsolationUnavailable("missing required capabilities")

    monkeypatch.setattr(privilege, "establish_isolation", failing_establish)
    rc_fail = asyncio.run(cli._solvability(args))
    captured = capsys.readouterr()
    assert rc_fail == 2
    assert "IsolationUnavailable: missing required capabilities" in captured.err
    assert events == ["establish_isolation_failed"]


def test_format_runner_error_preserves_head_and_tail_for_long_browser_logs() -> None:
    from fi.alk.harness.solvability import _MAX_RUNNER_ERROR_CHARS, _format_runner_error

    dbus_noise = (
        "[2107:2239:1230/140813:ERROR:dbus/bus.cc:405] Failed to connect to the bus "
    ) * 35
    fatal_tail = "FATAL:process_singleton_posix.cc(335)] Failed to create SingletonLock: Permission denied"
    exc = RuntimeError(
        f"browser/spawn_failed: alk-chromium exited early with code -5: {dbus_noise}"
        f"(token=sk-ant-api03-SECRET1234567890abcdef) {fatal_tail}"
    )

    formatted = _format_runner_error(exc)
    assert len(formatted) <= _MAX_RUNNER_ERROR_CHARS
    assert "alk-chromium exited early with code -5" in formatted
    assert " ... [truncated] ... " in formatted
    assert "Failed to create SingletonLock: Permission denied" in formatted
    assert "sk-ant-api03-SECRET1234567890abcdef" not in formatted


def test_run_solvability_preserves_failure_logs_and_skips_symlinks(
    tmp_path: Path,
) -> None:
    import os

    authoring, source = _setup_authoring(tmp_path)
    secret_outside = tmp_path / "outside-secret.txt"
    secret_outside.write_text("DO-NOT-COPY", encoding="utf-8")
    outside_dir = tmp_path / "outside-dir"
    outside_dir.mkdir()
    (outside_dir / "nested.log").write_text("DO-NOT-TRAVERSE", encoding="utf-8")

    async def failing_runner(job, *, source, bundle_dir, work, sink):
        del job, source, bundle_dir, sink
        diag_dir = work / "run" / "generic-harness" / "process-logs"
        diag_dir.mkdir(parents=True, exist_ok=True)
        (diag_dir / "browser.log").write_text("FATAL: chromium tail\n", encoding="utf-8")
        (diag_dir / "leak.log").symlink_to(secret_outside)
        (diag_dir / "linked-dir").symlink_to(outside_dir)
        os.mkfifo(diag_dir / "hang.fifo")
        raise RuntimeError("alk-chromium exited early with code -5")

    with pytest.raises(RuntimeError, match="alk-chromium exited early"):
        asyncio.run(
            run_solvability(
                authoring=authoring,
                source=source,
                k=1,
                per_category=1,
                runner=failing_runner,
            )
        )

    preserved_root = authoring / "generic-harness" / "solvability-logs"
    assert (preserved_root / "process-logs" / "browser.log").read_text(
        encoding="utf-8"
    ) == "FATAL: chromium tail\n"
    assert not (preserved_root / "process-logs" / "leak.log").exists()
    assert not (preserved_root / "process-logs" / "linked-dir").exists()
    assert not (preserved_root / "process-logs" / "hang.fifo").exists()

    # Clean budget timeout also preserves diagnostic logs before TemporaryDirectory cleanup.
    auth_to, src_to = _setup_authoring(tmp_path / "timeout_logs")

    async def slow_runner(job, *, source, bundle_dir, work, sink):
        del job, source, bundle_dir, sink
        diag_dir = work / "run" / "generic-harness" / "process-logs"
        diag_dir.mkdir(parents=True, exist_ok=True)
        (diag_dir / "browser.log").write_text("hung waiting for CDP\n", encoding="utf-8")
        await asyncio.sleep(5)
        return 0, 0

    asyncio.run(
        run_solvability(
            authoring=auth_to,
            source=src_to,
            k=1,
            per_category=1,
            budget_seconds=0.05,
            runner=slow_runner,
        )
    )
    assert (
        auth_to / "generic-harness" / "solvability-logs" / "process-logs" / "browser.log"
    ).read_text(encoding="utf-8") == "hung waiting for CDP\n"

    # Deep nested directory tree is bounded by _MAX_PRESERVED_LOG_DEPTH and never masks the failure.
    from fi.alk.harness.solvability import _MAX_PRESERVED_LOG_DEPTH

    auth_deep, src_deep = _setup_authoring(tmp_path / "deep_logs")

    async def deep_failing_runner(job, *, source, bundle_dir, work, sink):
        del job, source, bundle_dir, sink
        cur = work / "run" / "generic-harness"
        cur.mkdir(parents=True, exist_ok=True)
        (cur / "top.log").write_text("top-level\n", encoding="utf-8")
        for idx in range(_MAX_PRESERVED_LOG_DEPTH + 6):
            cur = cur / f"d{idx}"
            cur.mkdir()
        (cur / "too-deep.log").write_text("beyond depth cap\n", encoding="utf-8")
        raise RuntimeError("deep-tree runner crash")

    with pytest.raises(RuntimeError, match="deep-tree runner crash"):
        asyncio.run(
            run_solvability(
                authoring=auth_deep,
                source=src_deep,
                k=1,
                per_category=1,
                runner=deep_failing_runner,
            )
        )
    deep_cov = json.loads(
        (auth_deep / "generic-harness" / PROCEDURAL_COVERAGE_FILE).read_text(
            encoding="utf-8"
        )
    )
    assert deep_cov["runner_fatal"] is True
    assert "deep-tree runner crash" in deep_cov["runner_error"]
    deep_dst = auth_deep / "generic-harness" / "solvability-logs"
    assert (deep_dst / "top.log").read_text(encoding="utf-8") == "top-level\n"
    assert not list(deep_dst.rglob("too-deep.log"))
