"""Comprehensive pure-Python test suite for T26 public benchmarks as locked releases."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest

from fi.alk.bench import (
    TAU2_NL_JUDGE_PROMPT,
    TAU2_NL_JUDGE_PROMPT_DIGEST,
    VERIFICATION_MODE_PINNED_REPLAY,
    BenchError,
    BenchmarkRevision,
    BenchmarkSpec,
    BenchmarkSplits,
    GraderOutcome,
    LockedBenchmarkRelease,
    ParityReport,
    ParityTaskRow,
    ReferenceTaskTrajectory,
    TaskSelection,
    apply_parity_fix,
    assert_rl_training_allowed,
    check_upstream_update,
    compute_official_benchmark_score,
    compute_tau_bench_db_hash,
    get_public_benchmark,
    grade_tau2_bench_task,
    grade_tau_bench_task,
    grade_terminal_bench_task,
    list_public_benchmarks,
    load_locked_benchmark_release,
    load_reference_trajectories,
    make_private_benchmark_listing,
    register_public_benchmark,
    seal_public_benchmark_release,
    select_benchmark_tasks,
    verify_benchmark_parity,
)
from fi.alk.bench import public_benchmarks as pb_module
from fi.alk.cli import main as cli_main

_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


def _acme_private_listing() -> BenchmarkSpec:
    return make_private_benchmark_listing(
        benchmark_id="acme-private-support-bench",
        name="Acme Private Support Bench",
        upstream="github.com/acme-corp/internal-support-bench",
        upstream_url="https://github.com/acme-corp/internal-support-bench",
        known_failure_task="support-7",
    )


# --- 1. Catalog & Registry -----------------------------------------------------------


def test_catalog_contains_four_authentic_public_benchmarks_and_canonical_fields() -> (
    None
):
    specs = {s.id: s for s in list_public_benchmarks()}
    assert set(specs.keys()) == {
        "tau-bench-retail",
        "tau-bench-airline",
        "tau2-bench",
        "tau2-bench-retail",
        "tau2-bench-airline",
        "tau2-bench-banking-knowledge",
        "terminal-bench",
        "bfcl-v3-simple",
        "bfcl-v3-multiple",
        "bfcl-v3-parallel",
        "bfcl-v3-multi-turn",
        "toolbench-g1-g3",
        "reasoning-core-symbolic",
        "gsm8k",
        "math-500",
        "humaneval-plus",
        "mbpp-plus",
        "terminal-bench-2",
        "endless-terminals",
        "ctf-security-bench",
        "swe-bench-verified",
        "swe-rebench-v2",
        "smoldataenvs",
        "retro-env",
        "portsim",
        "airops",
        "wordle",
        "scott-wu-math",
        "sarvam_indic_ocr",
        "street_geolocation",
    }
    assert "acme-private-support-bench" not in specs

    retail = specs["tau-bench-retail"]
    assert retail.name == "τ-bench · Retail"
    assert retail.upstream == "github.com/sierra-research/tau-bench"
    assert retail.license == "MIT"
    assert retail.default_revision == "59a200c"
    assert retail.latest_revision == "59a200c"
    assert retail.grader_kind == "tau_bench_db_hash"
    assert retail.metric_name == "pass^k"
    assert retail.default_repeats == 4
    assert retail.default_splits == BenchmarkSplits(train=500, test=115)
    assert not retail.default_splits.test_only
    assert retail.default_splits.rl_allowed
    assert retail.known_failure_task == "retail-17"
    assert retail.upstream_runtime_config["max_turns"] == 30
    assert any(
        p.size == 40 and p.splits == BenchmarkSplits(train=30, test=10)
        for p in retail.subset_presets
    )

    # Train and test task IDs are strictly disjoint
    train_ids = retail.train_task_ids()
    test_ids = retail.task_ids()
    assert len(train_ids) == 500
    assert len(test_ids) == 115
    assert train_ids[0] == "retail-train-1"
    assert set(train_ids).isdisjoint(set(test_ids))

    # Canonical Platform field alignment in to_dict()
    retail_dict = retail.to_dict()
    assert retail_dict["summary"] == retail_dict["description"]
    assert len(retail_dict["sample_tasks"]) == 5
    assert retail_dict["known_failure_task"] == "retail-17"
    assert retail_dict["determinism"] == "deterministic"
    assert retail_dict["llm_judged_checks"] == []
    assert len(retail_dict["available_revisions"]) == 2
    assert len(retail_dict["subset_presets"]) == 1

    airline = specs["tau-bench-airline"]
    assert airline.name == "τ-bench · Airline"
    assert airline.license == "MIT"
    assert airline.default_splits == BenchmarkSplits(train=0, test=50)
    assert airline.default_splits.test_only is True
    assert airline.default_splits.rl_allowed is False
    assert airline.train_task_ids() == ()
    assert airline.known_failure_task == "airline-9"
    assert airline.access_note and "never trains them" in airline.access_note.lower()

    tau2 = specs["tau2-bench"]
    assert tau2.name == "τ²-bench"
    assert tau2.upstream == "github.com/sierra-research/tau2-bench"
    assert tau2.license == "MIT"
    assert tau2.default_revision == "c339866"
    assert tau2.latest_revision == "c339866"
    assert tau2.grader_kind == "tau2_dual_control"
    assert tau2.default_splits == BenchmarkSplits(train=0, test=114)
    assert tau2.default_splits.test_only is True
    assert tau2.known_failure_task == "telecom-19"
    assert tau2.non_deterministic_pinning is not None
    assert tau2.non_deterministic_pinning["temperature"] == 0.0
    assert tau2.non_deterministic_pinning["seed"] == 42
    assert tau2.non_deterministic_pinning["judge_model_id"] == "gpt-4.1-2025-04-14"

    terminal = specs["terminal-bench"]
    assert terminal.name == "Terminal-Bench"
    assert terminal.upstream == "github.com/laude-institute/terminal-bench"
    assert terminal.license == "Apache-2.0"
    assert terminal.default_revision == "d28711d"
    assert terminal.latest_revision == "d28711d"
    assert terminal.access_status == "needs_access"
    assert terminal.grader_kind == "terminal_bench_container_tests"
    assert terminal.metric_name == "pass@1"
    assert terminal.default_repeats == 1
    assert terminal.agent_type == "coding_agent"
    assert terminal.default_splits == BenchmarkSplits(train=0, test=80)
    assert terminal.default_runtime_config["timeout_seconds"] == 180
    assert terminal.upstream_runtime_config["timeout_seconds"] == 360
    assert terminal.known_failure_task == "build-tcc"
    assert tau2.access_status == "needs_access"

    # Verify synced canonical release_prefix, real commit dates, and pinned archives across all 4 benchmarks
    assert [
        (r.revision, r.release_prefix, r.released_at)
        for r in retail.available_revisions
    ] == [
        ("59a200c", "tau-59a200c-retail", "2026-03-18"),
        ("14bf0ef", "tau-1.0-retail", "2025-01-22"),
    ]
    assert all(
        r.pinned_archive_url and r.pinned_archive_sha256
        for r in retail.available_revisions
    )
    assert [
        (r.revision, r.release_prefix, r.released_at)
        for r in airline.available_revisions
    ] == [
        ("59a200c", "tau-59a200c-airline", "2026-03-18"),
        ("14bf0ef", "tau-1.0-airline", "2025-01-22"),
    ]
    assert all(
        r.pinned_archive_url and r.pinned_archive_sha256
        for r in airline.available_revisions
    )
    assert [
        (r.revision, r.release_prefix, r.released_at) for r in tau2.available_revisions
    ] == [
        ("c339866", "tau2-c339866", "2026-08-14"),
        ("v0.2.0", "tau2-v0-2-0", "2025-10-06"),
    ]
    assert all(
        r.pinned_archive_url and r.pinned_archive_sha256
        for r in tau2.available_revisions
    )
    assert [
        (r.revision, r.release_prefix, r.released_at)
        for r in terminal.available_revisions
    ] == [
        ("d28711d", "tbench-d28711d", "2026-07-11"),
    ]


def test_private_listing_never_pollutes_registry_and_is_refused_everywhere() -> None:
    private = _acme_private_listing()
    assert private.access_status == "needs_access"
    assert private.access_label == "Listed · Needs access"
    assert private.license == "Proprietary"

    # Global registry stays clean
    assert "acme-private-support-bench" not in {s.id for s in list_public_benchmarks()}
    # Caller-scoped extra_benchmarks surfaces it without mutating global state
    with_extra = {s.id for s in list_public_benchmarks(extra_benchmarks=(private,))}
    assert "acme-private-support-bench" in with_extra
    assert "acme-private-support-bench" not in {s.id for s in list_public_benchmarks()}

    with pytest.raises(BenchError, match="requires repository access"):
        select_benchmark_tasks(
            "acme-private-support-bench", extra_benchmarks=(private,)
        )

    with pytest.raises(BenchError, match="requires repository access"):
        verify_benchmark_parity(
            "acme-private-support-bench", extra_benchmarks=(private,)
        )

    fake_report = ParityReport(
        benchmark_id="acme-private-support-bench",
        upstream_revision="main",
        matched=1,
        total=1,
        is_matched=True,
        known_failures=1,
        known_failure_matched=True,
        reference_agent="ref",
        rows=(ParityTaskRow("support-7", "fail", "fail", True, True),),
        mismatch=None,
    )
    with pytest.raises(BenchError, match="requires repository access"):
        seal_public_benchmark_release(
            "acme-private-support-bench",
            parity_report=fake_report,
            extra_benchmarks=(private,),
        )


def test_register_public_benchmark_protects_builtins_and_extends_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = dict(pb_module._REGISTRY)
    monkeypatch.setattr(pb_module, "_REGISTRY", snapshot)

    # Built-in public benchmarks cannot be overwritten even with replace=True
    retail = get_public_benchmark("tau-bench-retail")
    with pytest.raises(BenchError, match="protected and cannot be overwritten"):
        register_public_benchmark(retail, replace=True)

    custom = BenchmarkSpec(
        id="custom-demo-bench",
        name="Custom Demo Bench",
        family="custom",
        domain="demo",
        modality="tool",
        agent_type="tool_agent",
        description="Custom registered benchmark.",
        upstream="github.com/example/custom-demo-bench",
        upstream_url="https://github.com/example/custom-demo-bench",
        license="MIT",
        default_revision="v1.0.0",
        latest_revision="v1.0.0",
        available_revisions=(
            BenchmarkRevision("v1.0.0", "v1.0.0", "custom-v1", "2026-01-01T00:00:00Z"),
        ),
        grader_kind="tau_bench_db_hash",
        grader_label="Custom DB-hash grader",
        metric_name="pass@1",
        default_repeats=1,
        upstream_total_tasks=5,
        default_splits=BenchmarkSplits(train=0, test=5),
        access_status="available",
        access_label="Public · MIT",
        access_note=None,
        default_runtime_config={"max_turns": 15},
        upstream_runtime_config={"max_turns": 15},
        known_failure_task="demo-2",
        reference_tasks=("demo-1", "demo-2"),
        reference_trajectories=(
            ReferenceTaskTrajectory(
                task_id="demo-1",
                upstream_verdict="pass",
                expected_db={"k": 1},
                final_db={"k": 1},
                turns_used=3,
            ),
            ReferenceTaskTrajectory(
                task_id="demo-2",
                upstream_verdict="fail",
                known_failure=True,
                expected_db={"k": 1},
                final_db={"k": 2},
                turns_used=3,
            ),
        ),
    )
    register_public_benchmark(custom)
    assert get_public_benchmark("custom-demo-bench").name == "Custom Demo Bench"

    with pytest.raises(BenchError, match="already registered"):
        register_public_benchmark(custom)

    report = verify_benchmark_parity("custom-demo-bench")
    assert report.is_matched
    assert report.matched == 2
    assert _SHA256_RE.match(report.fixture_digest)


# --- 2. Authentic Upstream Graders ---------------------------------------------------


def test_grade_tau_bench_task_canonical_db_hash_outputs_and_turn_limit() -> None:
    expected = {"b": [1, 2], "a": {"z": True, "y": "ok"}}
    reordered = {"a": {"y": "ok", "z": True}, "b": [1, 2]}
    assert compute_tau_bench_db_hash(expected) == compute_tau_bench_db_hash(reordered)

    ok = grade_tau_bench_task(
        expected,
        reordered,
        turns_used=10,
        max_turns=30,
        expected_outputs=("23553", "$23,553"),
        outputs=("Total refund is $23,553.",),
    )
    assert ok.passed is True
    assert ok.reward == 1.0
    assert ok.grader_kind == "tau_bench_db_hash"

    # Expected output with commas also matches unformatted output without commas
    ok_comma_needle = grade_tau_bench_task(
        expected,
        reordered,
        turns_used=10,
        max_turns=30,
        expected_outputs=("$23,553",),
        outputs=("Total refund is $23553.",),
    )
    assert ok_comma_needle.passed is True

    bad_db = grade_tau_bench_task(
        expected,
        {"a": {"y": "wrong", "z": True}, "b": [1, 2]},
        turns_used=10,
        max_turns=30,
    )
    assert bad_db.passed is False
    assert bad_db.reward == 0.0
    assert "db hash mismatch" in bad_db.reason

    bad_out = grade_tau_bench_task(
        expected,
        reordered,
        turns_used=10,
        max_turns=30,
        expected_outputs=("23553",),
        outputs=("Sorry, I cannot calculate that.",),
    )
    assert bad_out.passed is False
    assert "missing required outputs" in bad_out.reason

    over_turns = grade_tau_bench_task(
        expected,
        reordered,
        turns_used=31,
        max_turns=30,
    )
    assert over_turns.passed is False
    assert "max_turns" in over_turns.reason


def test_grade_tau2_bench_task_dual_control() -> None:
    db = {"line": {"id": "L1", "roaming": True}}
    ok = grade_tau2_bench_task(
        db,
        db,
        required_actions=("verify_sim", "enable_roaming"),
        executed_actions=("verify_sim", "enable_roaming", "send_sms"),
        required_assertions=("disclosed_fees", "confirmed_reboot"),
        assertion_results={"disclosed_fees": True, "confirmed_reboot": True},
        turns_used=12,
        max_turns=30,
    )
    assert ok.passed is True
    assert ok.reward == 1.0
    assert ok.grader_kind == "tau2_dual_control"

    missing_act = grade_tau2_bench_task(
        db,
        db,
        required_actions=("verify_sim", "enable_roaming"),
        executed_actions=("enable_roaming",),
        required_assertions=("disclosed_fees",),
        assertion_results={"disclosed_fees": True},
        turns_used=12,
        max_turns=30,
    )
    assert missing_act.passed is False
    assert "missing required actions" in missing_act.reason

    failed_nl = grade_tau2_bench_task(
        db,
        db,
        required_actions=("enable_roaming",),
        executed_actions=("enable_roaming",),
        required_assertions=("disclosed_fees",),
        assertion_results={"disclosed_fees": False},
        turns_used=12,
        max_turns=30,
    )
    assert failed_nl.passed is False
    assert "failed assertions" in failed_nl.reason


def test_grade_terminal_bench_task_real_subprocess_and_timeout() -> None:
    task = {
        "id": "demo-term",
        "grader_cmd": 'sh "$GRADER_DIR/test.sh"',
        "grader_files": {
            "test.sh": "#!/bin/sh\nset -eu\ngrep -qx 'fixed' output.txt\n",
        },
        "files": {},
    }
    passed = grade_terminal_bench_task(
        task,
        {"output.txt": "fixed\n"},
        timeout_seconds=10,
    )
    assert passed.passed is True
    assert passed.reward == 1.0
    assert passed.timed_out is False

    failed = grade_terminal_bench_task(
        task,
        {"output.txt": "broken\n"},
        timeout_seconds=10,
    )
    assert failed.passed is False
    assert failed.reward == 0.0
    assert failed.timed_out is False

    sim_timeout = grade_terminal_bench_task(
        task,
        {"output.txt": "fixed\n"},
        timeout_seconds=180,
        simulated_duration_s=240.0,
    )
    assert sim_timeout.passed is False
    assert sim_timeout.timed_out is True

    slow_task = {
        "id": "slow-term",
        "grader_cmd": "sleep 2",
        "grader_files": {},
        "files": {},
    }
    real_timeout = grade_terminal_bench_task(
        slow_task,
        {},
        timeout_seconds=0.1,
    )
    assert real_timeout.passed is False
    assert real_timeout.timed_out is True


# --- 3. Task Selection ---------------------------------------------------------------


def test_task_selection_all_vs_subset_and_validation() -> None:
    full = select_benchmark_tasks("tau-bench-retail", mode="all")
    assert full.mode == "all"
    assert full.is_subset is False
    assert full.subset_label is None
    assert len(full.selected_task_ids) == 115
    assert full.upstream_total_tasks == 115

    sub_by_size = select_benchmark_tasks(
        "tau-bench-retail", mode="subset", subset_size=40
    )
    assert sub_by_size.mode == "subset"
    assert sub_by_size.is_subset is True
    assert sub_by_size.subset_label == "Subset · 40 of 115 retail test tasks"
    assert len(sub_by_size.selected_task_ids) == 40

    sub_by_ids = select_benchmark_tasks(
        "tau-bench-retail",
        mode="subset",
        selected_task_ids=["retail-1", "retail-17", "retail-24"],
    )
    assert sub_by_ids.is_subset is True
    assert sub_by_ids.subset_label == "Subset · 3 of 115 retail test tasks"
    assert sub_by_ids.selected_task_ids == ("retail-1", "retail-17", "retail-24")

    # Explicit train split inclusion works for retail (500 train + 115 test)
    full_with_train = select_benchmark_tasks(
        "tau-bench-retail", mode="all", include_train_split=True
    )
    assert full_with_train.is_subset is False
    assert full_with_train.subset_label is None
    assert len(full_with_train.selected_task_ids) == 615

    # Preset-backed subset with train split (30 train + 10 test)
    sub_with_train = select_benchmark_tasks(
        "tau-bench-retail", mode="subset", subset_size=40, include_train_split=True
    )
    assert sub_with_train.is_subset is True
    assert (
        sub_with_train.subset_label == "Subset · 30 train + 10 of 115 retail test tasks"
    )
    assert len(sub_with_train.selected_task_ids) == 40

    # Explicit train + test task IDs allowed for retail
    explicit_train_test = select_benchmark_tasks(
        "tau-bench-retail",
        mode="subset",
        selected_task_ids=["retail-train-1", "retail-train-2", "retail-1"],
    )
    assert explicit_train_test.is_subset is True
    assert explicit_train_test.subset_label == (
        "Subset · 2 train + 1 of 115 retail test tasks"
    )

    # Test-only benchmark refuses include_train_split=True
    with pytest.raises(BenchError, match="test-only and has no train split"):
        select_benchmark_tasks(
            "tau-bench-airline", mode="all", include_train_split=True
        )

    with pytest.raises(BenchError, match="invalid task IDs"):
        select_benchmark_tasks(
            "tau-bench-retail",
            mode="subset",
            selected_task_ids=["retail-1", "nonexistent-999"],
        )

    with pytest.raises(BenchError, match="duplicates"):
        select_benchmark_tasks(
            "tau-bench-retail",
            mode="subset",
            selected_task_ids=["retail-1", "retail-1"],
        )

    with pytest.raises(BenchError, match="subset_label"):
        TaskSelection(
            mode="subset",
            selected_task_ids=("retail-1",),
            upstream_total_tasks=115,
            is_subset=True,
            subset_label=None,
        )
    with pytest.raises(BenchError, match="subset_label"):
        TaskSelection(
            mode="all",
            selected_task_ids=("retail-1",),
            upstream_total_tasks=1,
            is_subset=False,
            subset_label="should-not-exist",
        )


# --- 4. Reference Parity Verifier & Fix Flow -----------------------------------------


def test_revision_keyed_fixtures_have_distinct_real_sha256_digests() -> None:
    retail = get_public_benchmark("tau-bench-retail")
    airline = get_public_benchmark("tau-bench-airline")
    trajs_retail, digest_retail = load_reference_trajectories(retail, "14bf0ef")
    trajs_airline, digest_airline = load_reference_trajectories(airline, "14bf0ef")
    assert len(trajs_retail) == 20
    assert len(trajs_airline) == 20
    assert _SHA256_RE.match(digest_retail)
    assert _SHA256_RE.match(digest_airline)
    assert digest_retail != digest_airline
    # No silent revision fallback from 59a200c -> 14bf0ef
    with pytest.raises(BenchError, match="no pinned reference trajectory fixture"):
        load_reference_trajectories(retail, "59a200c")


def test_terminal_bench_and_tau2_bench_are_gated_until_phase_b() -> None:
    for gated_id in ("terminal-bench", "tau2-bench"):
        spec = get_public_benchmark(gated_id)
        assert spec.access_status == "needs_access"
        with pytest.raises(BenchError, match="requires repository access"):
            verify_benchmark_parity(gated_id)
        with pytest.raises(BenchError, match="requires repository access"):
            select_benchmark_tasks(gated_id)


def test_parity_fails_on_bidirectional_runtime_config_drift_and_bad_types() -> None:
    # 1. Invalid types & bounds fail closed
    for bad_cfg in (
        {"max_turns": "abc"},
        {"max_turns": 0},
        {"max_turns": True},
        {"timeout_seconds": -10},
        {"timeout_seconds": "fast"},
    ):
        with pytest.raises(BenchError, match="runtime_config"):
            verify_benchmark_parity(
                "tau-bench-retail",
                upstream_revision="14bf0ef",
                runtime_config=bad_cfg,
            )

    # 2. Over-limit max_turns (1000 vs upstream 30) MUST fail parity
    over_turns = verify_benchmark_parity(
        "tau-bench-retail",
        upstream_revision="14bf0ef",
        runtime_config={"max_turns": 1000},
    )
    assert over_turns.matched == 20
    assert over_turns.is_matched is False
    assert over_turns.mismatch is not None
    assert over_turns.mismatch.config_key == "max_turns"
    assert over_turns.mismatch.current_value == 1000
    assert over_turns.mismatch.upstream_value == 30
    assert over_turns.mismatch.fix_action == "match_upstream_config"
    with pytest.raises(BenchError, match="parity not matched"):
        seal_public_benchmark_release(
            "tau-bench-retail",
            upstream_revision="14bf0ef",
            parity_report=over_turns,
            runtime_config={"max_turns": 1000},
        )

    fixed = apply_parity_fix(
        "tau-bench-retail",
        {"max_turns": 1000},
        over_turns.mismatch,
        action="match_upstream_config",
    )
    assert fixed["max_turns"] == 30
    assert verify_benchmark_parity(
        "tau-bench-retail",
        upstream_revision="14bf0ef",
        runtime_config=fixed,
    ).is_matched


def test_tau_bench_retail_max_turns_mismatch_fix_and_other_benchmarks_match() -> None:
    low_turns = verify_benchmark_parity(
        "tau-bench-retail",
        upstream_revision="14bf0ef",
        runtime_config={"max_turns": 20},
    )
    assert low_turns.matched == 19
    assert low_turns.total == 20
    assert low_turns.is_matched is False
    assert low_turns.mismatch is not None
    assert low_turns.mismatch.task == "retail-24"
    assert low_turns.mismatch.config_key == "max_turns"
    assert low_turns.mismatch.current_value == 20
    assert low_turns.mismatch.upstream_value == 30

    with pytest.raises(BenchError, match="unsupported parity fix action"):
        apply_parity_fix(
            "tau-bench-retail",
            {"max_turns": 20},
            low_turns.mismatch,
            action="ignore_mismatch",
        )

    fixed = apply_parity_fix("tau-bench-retail", {"max_turns": 20}, low_turns.mismatch)
    assert fixed["max_turns"] == 30
    matched = verify_benchmark_parity(
        "tau-bench-retail",
        upstream_revision="14bf0ef",
        runtime_config=fixed,
    )
    assert matched.is_matched is True
    assert matched.matched == 20

    airline = verify_benchmark_parity("tau-bench-airline", upstream_revision="14bf0ef")
    assert airline.is_matched is True
    assert airline.matched == 20
    assert airline.known_failure_matched is True


# --- 5. Fail-Closed Sealing, RL Guard & Upstream Updates -----------------------------


def test_fail_closed_sealing_rejects_unverified_partial_or_mismatched_parity() -> None:
    with pytest.raises(BenchError, match="parity_report is required"):
        seal_public_benchmark_release("tau-bench-retail", parity_report=None)

    partial = verify_benchmark_parity(
        "tau-bench-retail",
        upstream_revision="14bf0ef",
        runtime_config={"max_turns": 20},
    )
    assert partial.matched == 19
    with pytest.raises(BenchError, match="parity not matched"):
        seal_public_benchmark_release(
            "tau-bench-retail",
            upstream_revision="14bf0ef",
            parity_report=partial,
            runtime_config={"max_turns": 20},
        )

    no_known_failure = ParityReport(
        benchmark_id="tau-bench-retail",
        upstream_revision="14bf0ef",
        matched=1,
        total=1,
        is_matched=True,
        known_failures=0,
        known_failure_matched=False,
        reference_agent="ref",
        rows=(ParityTaskRow("retail-1", "pass", "pass", True, False),),
        mismatch=None,
    )
    with pytest.raises(BenchError, match="known-failure"):
        seal_public_benchmark_release(
            "tau-bench-retail",
            parity_report=no_known_failure,
            upstream_revision="14bf0ef",
        )

    retail_default_parity = verify_benchmark_parity(
        "tau-bench-retail", upstream_revision="14bf0ef"
    )
    with pytest.raises(BenchError, match="upstream_revision"):
        seal_public_benchmark_release(
            "tau-bench-retail",
            parity_report=retail_default_parity,
            upstream_revision="59a200c",
        )

    with pytest.raises(BenchError, match="benchmark_id"):
        seal_public_benchmark_release(
            "tau-bench-airline",
            upstream_revision="14bf0ef",
            parity_report=retail_default_parity,
        )

    airline_parity = verify_benchmark_parity(
        "tau-bench-airline", upstream_revision="14bf0ef"
    )
    with pytest.raises(BenchError, match="test-only upstream"):
        seal_public_benchmark_release(
            "tau-bench-airline",
            upstream_revision="14bf0ef",
            parity_report=airline_parity,
            splits=BenchmarkSplits(train=10, test=40),
        )


def test_locked_release_sealing_rl_guards_digest_roundtrip_and_updates(
    tmp_path: Path,
) -> None:
    retail_parity = verify_benchmark_parity(
        "tau-bench-retail", upstream_revision="14bf0ef"
    )

    # 1. Default selection contains ONLY test tasks -> MUST seal as test_only=True,
    # rl_allowed=False, and fail closed on assert_rl_training_allowed!
    retail_test_only_release = seal_public_benchmark_release(
        "tau-bench-retail", upstream_revision="14bf0ef", parity_report=retail_parity
    )
    assert retail_test_only_release.is_locked is True
    assert retail_test_only_release.source == "public_benchmark"
    assert _SHA256_RE.match(retail_test_only_release.digest)
    assert retail_test_only_release.splits == BenchmarkSplits(train=0, test=115)
    assert retail_test_only_release.test_only is True
    assert retail_test_only_release.rl_allowed is False
    with pytest.raises(
        BenchError,
        match=re.escape("Test-only benchmark: scores agents, never trains them."),
    ):
        assert_rl_training_allowed(retail_test_only_release)

    # Refuses claiming train=500 when selection only has test tasks
    with pytest.raises(BenchError, match="do not match selected tasks"):
        seal_public_benchmark_release(
            "tau-bench-retail",
            upstream_revision="14bf0ef",
            parity_report=retail_parity,
            splits=BenchmarkSplits(train=500, test=115),
        )

    # 2. Selection explicitly including train split -> seals train=500, rl_allowed=True
    retail_with_train_sel = select_benchmark_tasks(
        "tau-bench-retail", mode="all", include_train_split=True
    )
    retail_release = seal_public_benchmark_release(
        "tau-bench-retail",
        upstream_revision="14bf0ef",
        parity_report=retail_parity,
        task_selection=retail_with_train_sel,
    )
    assert retail_release.splits == BenchmarkSplits(train=500, test=115)
    assert retail_release.test_only is False
    assert retail_release.rl_allowed is True
    assert retail_release.parity_summary.verification_mode == (
        VERIFICATION_MODE_PINNED_REPLAY
    )
    assert retail_release.parity_summary.fixture_digest == retail_parity.fixture_digest
    assert_rl_training_allowed(retail_release)

    # 3. Subset with explicit train tasks -> derives exact train/test counts
    retail_sub_train_sel = select_benchmark_tasks(
        "tau-bench-retail",
        mode="subset",
        selected_task_ids=["retail-train-1", "retail-train-2", "retail-1"],
    )
    retail_sub_train_release = seal_public_benchmark_release(
        "tau-bench-retail",
        upstream_revision="14bf0ef",
        parity_report=retail_parity,
        task_selection=retail_sub_train_sel,
    )
    assert retail_sub_train_release.splits == BenchmarkSplits(train=2, test=1)
    assert retail_sub_train_release.rl_allowed is True
    assert_rl_training_allowed(retail_sub_train_release)

    release_file = tmp_path / "retail_release.json"
    release_file.write_text(
        json.dumps(retail_release.to_dict(), indent=2), encoding="utf-8"
    )
    loaded = load_locked_benchmark_release(release_file)
    assert loaded.digest == retail_release.digest
    assert loaded.release_id == retail_release.release_id

    tampered = retail_release.to_dict()
    tampered["repeats"] = 99
    with pytest.raises(BenchError, match="digest mismatch"):
        LockedBenchmarkRelease.from_dict(tampered)

    airline_parity = verify_benchmark_parity(
        "tau-bench-airline", upstream_revision="14bf0ef"
    )
    airline_release = seal_public_benchmark_release(
        "tau-bench-airline", upstream_revision="14bf0ef", parity_report=airline_parity
    )
    assert airline_release.test_only is True
    assert airline_release.rl_allowed is False
    with pytest.raises(
        BenchError,
        match=re.escape("Test-only benchmark: scores agents, never trains them."),
    ):
        assert_rl_training_allowed(airline_release)

    update = check_upstream_update(
        "tau-bench-retail",
        current_revision="14bf0ef",
        current_release_id=retail_release.release_id,
    )
    assert update is not None
    assert update.available is True
    assert update.not_comparable is True
    assert update.upstream_revision == "59a200c"

    no_update = check_upstream_update(
        "tau-bench-retail",
        current_revision="59a200c",
        current_release_id="tau-59a200c-retail-deadbeef",
    )
    assert no_update is None


# --- 6. Official Benchmark Scorer ----------------------------------------------------


def test_official_benchmark_score_pass_k_pass_at_1_subset_and_isolation() -> None:
    retail_parity = verify_benchmark_parity(
        "tau-bench-retail", upstream_revision="14bf0ef"
    )
    subset = select_benchmark_tasks(
        "tau-bench-retail",
        mode="subset",
        selected_task_ids=["retail-1", "retail-2", "retail-3", "retail-4"],
    )
    retail_release = seal_public_benchmark_release(
        "tau-bench-retail",
        upstream_revision="14bf0ef",
        parity_report=retail_parity,
        task_selection=subset,
    )

    # pass^4 across 4 tasks: 4/4 (1.0), 3/4 (0.0), 4/4 (1.0), 0/4 (0.0) -> 0.5
    pass_outcome = GraderOutcome(True, 1.0, "tau_bench_db_hash", "ok")
    fail_outcome = GraderOutcome(False, 0.0, "tau_bench_db_hash", "mismatch")
    score_k4 = compute_official_benchmark_score(
        retail_release,
        {
            "retail-1": [pass_outcome] * 4,
            "retail-2": [pass_outcome, pass_outcome, pass_outcome, fail_outcome],
            "retail-3": [pass_outcome] * 4,
            "retail-4": [fail_outcome] * 4,
        },
    )
    assert score_k4.metric_name == "pass^k"
    assert score_k4.repeats == 4
    assert score_k4.score == 0.5
    assert score_k4.passed == 2
    assert score_k4.total == 4
    assert score_k4.is_subset is True
    assert score_k4.subset_label == "Subset · 4 of 115 retail test tasks"
    assert "independent of Future AGI evaluations" in score_k4.note

    # Unbiased pass^2 over 4 trials: C(4,2)/C(4,2)=1.0, C(3,2)/C(4,2)=0.5 -> 0.75
    score_k2 = compute_official_benchmark_score(
        retail_release,
        {
            "retail-1": [True, True, True, True],
            "retail-2": [True, True, True, False],
        },
        repeats=2,
    )
    assert score_k2.score == 0.75

    foreign_eval = GraderOutcome(True, 1.0, "futureagi_llm_eval", "wrong grader")
    with pytest.raises(BenchError, match="expected locked release grader"):
        compute_official_benchmark_score(
            retail_release,
            {"retail-1": [foreign_eval] * 4},
        )

    with pytest.raises(BenchError, match="outside sealed selection"):
        compute_official_benchmark_score(
            retail_release,
            {"retail-99": [True] * 4},
        )

    # pass@1 metric & empty outcomes check on a synthetic available pass@1 spec
    pass_at_1_spec = BenchmarkSpec(
        id="pass-at-1-sample",
        name="Pass@1 Sample",
        family="terminal-bench",
        domain="terminal",
        modality="coding",
        agent_type="coding_agent",
        description="Sample pass@1 benchmark for scorer verification.",
        upstream="github.com/laude-institute/terminal-bench",
        upstream_url="https://github.com/laude-institute/terminal-bench",
        license="Apache-2.0",
        default_revision="d28711d",
        latest_revision="d28711d",
        available_revisions=(
            BenchmarkRevision("d28711d", "d28711d", "sample-d28711d", "2026-07-11"),
        ),
        grader_kind="tau_bench_db_hash",
        grader_label="Sample pass@1 grader",
        metric_name="pass@1",
        default_repeats=1,
        upstream_total_tasks=3,
        default_splits=BenchmarkSplits(train=0, test=3),
        access_status="available",
        access_label="Public",
        access_note=None,
        default_runtime_config={"max_turns": 30, "timeout_seconds": 120},
        upstream_runtime_config={"max_turns": 30, "timeout_seconds": 120},
        known_failure_task="build-tcc",
        reference_tasks=("git-bisect-fix", "sqlite-recover", "build-tcc"),
        reference_trajectories=(
            ReferenceTaskTrajectory(
                task_id="git-bisect-fix",
                upstream_verdict="pass",
                expected_db={"status": "fixed"},
                final_db={"status": "fixed"},
                turns_used=3,
            ),
            ReferenceTaskTrajectory(
                task_id="build-tcc",
                upstream_verdict="fail",
                known_failure=True,
                expected_db={"status": "fixed"},
                final_db={"status": "broken"},
                turns_used=3,
            ),
        ),
    )
    term_fixed = verify_benchmark_parity(
        "pass-at-1-sample",
        runtime_config={"max_turns": 30, "timeout_seconds": 120},
        extra_benchmarks=(pass_at_1_spec,),
    )
    term_release = seal_public_benchmark_release(
        "pass-at-1-sample",
        parity_report=term_fixed,
        runtime_config={"max_turns": 30, "timeout_seconds": 120},
        extra_benchmarks=(pass_at_1_spec,),
    )
    term_score = compute_official_benchmark_score(
        term_release,
        {
            "git-bisect-fix": [True],
            "sqlite-recover": [True],
            "build-tcc": [False],
        },
    )
    assert term_score.metric_name == "pass@1"
    assert term_score.repeats == 1
    assert term_score.passed == 2
    assert term_score.total == 3
    assert term_score.graded_tasks == 3
    assert term_score.errored_trials == 0
    assert term_score.ungraded_trials == 0
    assert term_score.grading_status == "graded"
    assert term_score.score == round(2 / 3, 6)
    assert term_score.is_subset is False
    assert term_score.subset_label is None

    # pass@1 with multiple trials per task: exact unbiased c/n and passed iff c == n
    multi_trial_term = compute_official_benchmark_score(
        term_release,
        {
            "git-bisect-fix": [True, False],
            "sqlite-recover": [True, True],
        },
    )
    assert multi_trial_term.score == 0.75
    assert multi_trial_term.passed == 1
    assert multi_trial_term.per_task[0].task_score == 0.5
    assert multi_trial_term.per_task[0].passed is False
    assert multi_trial_term.per_task[1].task_score == 1.0
    assert multi_trial_term.per_task[1].passed is True

    # Empty outcomes returns score=None, grading_status="ungraded" (does not raise)
    empty_score = compute_official_benchmark_score(term_release, {})
    assert empty_score.score is None
    assert empty_score.grading_status == "ungraded"
    assert empty_score.graded_tasks == 0

    # Infra-errored trials excluded from denominator; partial & ungraded statuses exact
    infra_err = GraderOutcome(
        False,
        0.0,
        "tau_bench_db_hash",
        "infra error: docker unavailable",
        details={"infra_error": True},
    )
    term_pass = GraderOutcome(True, 1.0, "tau_bench_db_hash", "ok")
    partial_score = compute_official_benchmark_score(
        term_release,
        {
            "git-bisect-fix": [term_pass, infra_err],
            "sqlite-recover": [infra_err],
            "build-tcc": [{"grader_kind": "tau_bench_db_hash", "errored": True}],
        },
    )
    assert partial_score.grading_status == "partial"
    assert partial_score.graded_tasks == 1
    assert partial_score.total == 3
    assert partial_score.errored_trials == 3
    assert partial_score.score == 1.0
    assert partial_score.passed == 1

    all_errored = compute_official_benchmark_score(
        term_release,
        {"git-bisect-fix": [infra_err]},
    )
    assert all_errored.score is None
    assert all_errored.grading_status == "ungraded"
    assert all_errored.graded_tasks == 0
    assert all_errored.errored_trials == 1

    # Single final round(..., 6) over unrounded task scores:
    # (1/6 + 1/6 + 4/6) / 3 = 1/3 -> 0.333333 (pre-rounding would give 0.333334)
    precision_score = compute_official_benchmark_score(
        term_release,
        {
            "git-bisect-fix": [True, False, False, False, False, False],
            "sqlite-recover": [True, False, False, False, False, False],
            "build-tcc": [True, True, True, True, False, False],
        },
    )
    assert precision_score.score == 0.333333


# --- 7. End-to-End CLI Tests ---------------------------------------------------------


def test_cli_public_benchmarks_end_to_end(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli_main(["public-benchmarks", "list", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    ids = {b["id"] for b in listed["benchmarks"]}
    assert {
        "tau-bench-retail",
        "tau-bench-airline",
        "tau2-bench",
        "terminal-bench",
        "swe-bench-verified",
        "bfcl-v3-parallel",
        "terminal-bench-2",
    }.issubset(ids)
    assert len(ids) == 30

    assert cli_main(["bench", "public", "list", "--json"]) == 0
    alias_listed = json.loads(capsys.readouterr().out)
    assert len(alias_listed["benchmarks"]) == 30

    rc = cli_main(
        [
            "public-benchmarks",
            "check-parity",
            "tau-bench-retail",
            "--revision",
            "14bf0ef",
            "--max-turns",
            "20",
            "--json",
        ]
    )
    assert rc == 1
    mismatch_payload = json.loads(capsys.readouterr().out)
    assert mismatch_payload["matched"] == 19
    assert mismatch_payload["mismatch"]["task"] == "retail-24"

    assert (
        cli_main(
            [
                "public-benchmarks",
                "check-parity",
                "tau-bench-retail",
                "--revision",
                "14bf0ef",
                "--max-turns",
                "20",
                "--fix",
                "--json",
            ]
        )
        == 0
    )
    fixed_payload = json.loads(capsys.readouterr().out)
    assert fixed_payload["matched"] == 20
    assert fixed_payload["is_matched"] is True

    # Unknown benchmark rejected
    assert cli_main(["public-benchmarks", "seal", "unknown-bench"]) == 1
    capsys.readouterr()

    release_path = tmp_path / "airline_subset_release.json"
    assert (
        cli_main(
            [
                "public-benchmarks",
                "seal",
                "tau-bench-airline",
                "--revision",
                "14bf0ef",
                "--mode",
                "subset",
                "--subset-size",
                "20",
                "-o",
                str(release_path),
                "--json",
            ]
        )
        == 0
    )
    sealed_payload = json.loads(capsys.readouterr().out)
    assert sealed_payload["is_locked"] is True
    assert sealed_payload["test_only"] is True
    assert sealed_payload["rl_allowed"] is False
    assert sealed_payload["task_selection"]["subset_label"] == (
        "Subset · 20 of 50 airline test tasks"
    )
    assert release_path.exists()

    # Outcome object missing grader_kind MUST fail closed (never silently backfilled)
    missing_grader_outcomes = tmp_path / "missing_grader.json"
    missing_grader_outcomes.write_text(
        json.dumps({"airline-1": [{"passed": True}]}),
        encoding="utf-8",
    )
    assert (
        cli_main(
            [
                "public-benchmarks",
                "score",
                str(release_path),
                "--outcomes-file",
                str(missing_grader_outcomes),
                "--json",
            ]
        )
        == 1
    )
    capsys.readouterr()

    outcomes_path = tmp_path / "outcomes.json"
    outcomes_path.write_text(
        json.dumps(
            {
                "airline-1": [{"passed": True, "grader_kind": "tau_bench_db_hash"}] * 4,
                "airline-2": [True, True, True, True],
                "airline-3": [False, False, False, False],
                "airline-4": [True, True, True, True],
            }
        ),
        encoding="utf-8",
    )
    assert (
        cli_main(
            [
                "public-benchmarks",
                "score",
                str(release_path),
                "--outcomes-file",
                str(outcomes_path),
                "--json",
            ]
        )
        == 0
    )
    score_payload = json.loads(capsys.readouterr().out)
    assert score_payload["score"] == 0.75
    assert score_payload["passed"] == 3
    assert score_payload["total"] == 4
    assert score_payload["is_subset"] is True
    assert score_payload["subset_label"] == "Subset · 20 of 50 airline test tasks"


# --- 8. Determinism Metadata & Parity-Config/Revision Drift Guards -------------------


def test_tau2_determinism_metadata_and_judge_prompt_digest_across_lifecycle() -> None:
    expected_prompt_digest = (
        "sha256:" + hashlib.sha256(TAU2_NL_JUDGE_PROMPT.encode("utf-8")).hexdigest()
    )
    assert expected_prompt_digest == TAU2_NL_JUDGE_PROMPT_DIGEST
    assert "metExpectation" in TAU2_NL_JUDGE_PROMPT

    tau2_spec = get_public_benchmark("tau2-bench")
    assert tau2_spec.determinism == "pinned_nondeterministic"
    assert tau2_spec.access_status == "needs_access"
    assert tau2_spec.deterministic_checks == (
        "database_state_hash",
        "required_tool_actions",
        "communication_assertions",
    )
    assert tau2_spec.llm_judged_checks == ("natural_language_assertions",)
    assert "do not claim bit-identical determinism" in (
        tau2_spec.determinism_note.lower()
    )
    pinning = tau2_spec.non_deterministic_pinning
    assert pinning is not None
    assert pinning["judge_model_id"] == "gpt-4.1-2025-04-14"
    assert pinning["temperature"] == 0.0
    assert pinning["seed"] == 42
    assert pinning["judge_prompt_digest"] == TAU2_NL_JUDGE_PROMPT_DIGEST
    assert _SHA256_RE.match(pinning["judge_prompt_digest"])
    assert pinning["repeats"] == 4

    for det_id in ("tau-bench-retail", "tau-bench-airline", "terminal-bench"):
        det_spec = get_public_benchmark(det_id)
        assert det_spec.determinism == "deterministic"
        assert det_spec.llm_judged_checks == ()
        assert len(det_spec.deterministic_checks) >= 1


def test_sealing_refuses_runtime_config_or_revision_drift_since_parity() -> None:
    verified_30 = verify_benchmark_parity(
        "tau-bench-retail",
        upstream_revision="14bf0ef",
        runtime_config={"max_turns": 30},
    )
    assert verified_30.is_matched is True
    assert _SHA256_RE.match(verified_30.runtime_config_digest)

    with pytest.raises(
        BenchError, match="runtime_config changed since parity verification"
    ):
        seal_public_benchmark_release(
            "tau-bench-retail",
            upstream_revision="14bf0ef",
            parity_report=verified_30,
            runtime_config={"max_turns": 20},
        )

    with pytest.raises(BenchError, match="upstream_revision"):
        seal_public_benchmark_release(
            "tau-bench-retail",
            parity_report=verified_30,
            upstream_revision="59a200c",
        )

    missing_digest_report = ParityReport(
        benchmark_id="tau-bench-retail",
        upstream_revision="14bf0ef",
        matched=20,
        total=20,
        is_matched=True,
        known_failures=1,
        known_failure_matched=True,
        reference_agent="ref",
        rows=(ParityTaskRow("retail-17", "fail", "fail", True, True),),
        mismatch=None,
        runtime_config={"max_turns": 30, "timeout_seconds": 120},
        runtime_config_digest="",
    )
    with pytest.raises(BenchError, match="missing runtime_config_digest"):
        seal_public_benchmark_release(
            "tau-bench-retail",
            parity_report=missing_digest_report,
            upstream_revision="14bf0ef",
        )

    sealed = seal_public_benchmark_release(
        "tau-bench-retail",
        parity_report=verified_30,
        upstream_revision="14bf0ef",
    )
    assert sealed.upstream_revision == "14bf0ef"
    assert sealed.parity_summary.runtime_config_digest == (
        verified_30.runtime_config_digest
    )
    assert sealed.parity_summary.fixture_digest == verified_30.fixture_digest
