"""Integration tests for ALK's multi-archetype benchmark runner registry and E2B pipeline.

Verifies:
1. All 5 registered runner families in ``BENCHMARK_RUNNER_REGISTRY`` and all 6
   world runtimes in ``BENCHMARK_WORLD_RUNTIMES`` / ``WORLD_RUNTIME_RUNNER_REGISTRY``.
2. All 22 public benchmarks (4 existing + 18 new) in ``list_public_benchmarks()``
   plus the ``tau2-bench-telecom`` -> ``tau2-bench`` alias.
3. Parametrized ``BenchmarkRunnerProtocol`` conformance across all 4 new runners
   and all 15 new Runner 2/3/4/5 benchmarks:
   ``list_splits``, ``list_tasks``, ``list_tools``, ``open_episode`` ->
   ``get_prompt``, ``call_tool``, ``grade``, ``close``.
4. Full end-to-end E2B pipeline for all 4 new runner archetypes:
   ``execute_parity_action`` -> ``execute_seal_action`` ->
   ``load_benchmark_world_runner(..., load_verifier=False)`` ->
   ``dispatch_benchmark_world_trial`` -> trusted ``benchmark_verdict``,
   known-failure control, strict verifier archive isolation (ZERO ``verifier/``
   or held-out ground truth inside ``environment_release.tar.gz``),
   ``AgentWorldFacade`` + ``TauWorldToolServer`` compatibility, and strict
   error-domain isolation (``target_agent_failed`` sets ``errored=True, passed=False``
   while grading exceptions set ``errored=False, grading_status="ungraded"``).
"""

from __future__ import annotations

import json
import tarfile
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from fi.alk.bench import (
    BENCHMARK_RUNNER_REGISTRY,
    BENCHMARK_WORLD_RUNTIMES,
    RUNNER_KIND_CONTAINER_SHELL,
    RUNNER_KIND_FUNCTION_CALLING,
    RUNNER_KIND_REPO_PATCH_SWE,
    RUNNER_KIND_STATEFUL_TOOL,
    RUNNER_KIND_VERIFIABLE_REASONING,
    VERIFICATION_MODE_BUNDLED_SUITE,
    WORLD_RUNTIME_CARD_ARITHMETIC,
    WORLD_RUNTIME_CONTAINER_SHELL,
    WORLD_RUNTIME_DISCRETE_EVENT_OPS,
    WORLD_RUNTIME_FUNCTION_CALLING,
    WORLD_RUNTIME_HARBOR_BUNDLE,
    WORLD_RUNTIME_NOTEBOOK_CELLS,
    WORLD_RUNTIME_RETRO_SYNTHESIS,
    WORLD_RUNTIME_STATEFUL_GAME,
    WORLD_RUNTIME_SWE_REPO_PATCH,
    WORLD_RUNTIME_TAU2_BENCH,
    WORLD_RUNTIME_TAU_BENCH,
    WORLD_RUNTIME_VERIFIABLE_REASONING,
    AgentWorldFacade,
    BenchError,
    BenchmarkRunnerProtocol,
    ContainerShellTaskRunner,
    FunctionCallingBenchmarkRunner,
    RepoPatchSWERunner,
    TauWorldToolServer,
    VerifiableReasoningBenchmarkRunner,
    create_benchmark_runner,
    ensure_default_runners_registered,
    execute_parity_action,
    execute_seal_action,
    get_benchmark_runner_class,
    get_public_benchmark,
    get_world_runner_class,
    list_public_benchmarks,
    list_registered_runner_kinds,
    load_benchmark_world_runner,
    verify_benchmark_parity,
)
from fi.alk.bench.runner_protocol import WORLD_RUNTIME_ENV_PACKAGE
from fi.alk.harness.benchmark_world_dispatch import (
    PLATFORM_BENCHMARK_ARTIFACT_KEYS,
    dispatch_benchmark_world_trial,
    is_benchmark_world_release,
)

ALL_22_BENCHMARK_IDS: frozenset[str] = frozenset(
    {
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
)

SELF_CONTAINED_BENCHMARKS: tuple[tuple[str, str, str], ...] = (
    ("bfcl-v3-simple", RUNNER_KIND_FUNCTION_CALLING, WORLD_RUNTIME_FUNCTION_CALLING),
    ("bfcl-v3-multiple", RUNNER_KIND_FUNCTION_CALLING, WORLD_RUNTIME_FUNCTION_CALLING),
    ("bfcl-v3-parallel", RUNNER_KIND_FUNCTION_CALLING, WORLD_RUNTIME_FUNCTION_CALLING),
    (
        "bfcl-v3-multi-turn",
        RUNNER_KIND_FUNCTION_CALLING,
        WORLD_RUNTIME_FUNCTION_CALLING,
    ),
    ("toolbench-g1-g3", RUNNER_KIND_FUNCTION_CALLING, WORLD_RUNTIME_FUNCTION_CALLING),
    (
        "reasoning-core-symbolic",
        RUNNER_KIND_VERIFIABLE_REASONING,
        WORLD_RUNTIME_VERIFIABLE_REASONING,
    ),
    ("gsm8k", RUNNER_KIND_VERIFIABLE_REASONING, WORLD_RUNTIME_VERIFIABLE_REASONING),
    ("math-500", RUNNER_KIND_VERIFIABLE_REASONING, WORLD_RUNTIME_VERIFIABLE_REASONING),
    (
        "humaneval-plus",
        RUNNER_KIND_VERIFIABLE_REASONING,
        WORLD_RUNTIME_VERIFIABLE_REASONING,
    ),
    ("mbpp-plus", RUNNER_KIND_VERIFIABLE_REASONING, WORLD_RUNTIME_VERIFIABLE_REASONING),
    ("terminal-bench-2", RUNNER_KIND_CONTAINER_SHELL, WORLD_RUNTIME_CONTAINER_SHELL),
    ("endless-terminals", RUNNER_KIND_CONTAINER_SHELL, WORLD_RUNTIME_CONTAINER_SHELL),
    ("ctf-security-bench", RUNNER_KIND_CONTAINER_SHELL, WORLD_RUNTIME_CONTAINER_SHELL),
    ("swe-bench-verified", RUNNER_KIND_REPO_PATCH_SWE, WORLD_RUNTIME_SWE_REPO_PATCH),
    ("swe-rebench-v2", RUNNER_KIND_REPO_PATCH_SWE, WORLD_RUNTIME_SWE_REPO_PATCH),
)

_FORBIDDEN_ENV_KEYS: frozenset[str] = frozenset(
    {
        "expected_answer",
        "expected_calls",
        "expected_flag",
        "expected_flag_sha256",
        "expected_state",
        "gold_answer",
        "gold_calls",
        "gold_code",
        "gold_edits",
        "gold_patch",
        "gold_tool_calls",
        "held_out_tests",
        "held_out_test_files",
        "test_outputs_py",
        "test_patch",
        "verifier_spec",
    }
)


def _assert_no_forbidden_keys(obj: Any, path: str = "") -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            assert str(k) not in _FORBIDDEN_ENV_KEYS, (
                f"held-out key {k!r} leaked into environment archive at {path}"
            )
            _assert_no_forbidden_keys(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _assert_no_forbidden_keys(item, f"{path}[{idx}]")


# --- 1. Registry & 22-Benchmark Catalog Verification ---------------------------------


def test_all_five_runner_families_and_six_world_runtimes_registered() -> None:
    ensure_default_runners_registered()
    registered = set(list_registered_runner_kinds())
    expected_kinds = {
        RUNNER_KIND_STATEFUL_TOOL,
        RUNNER_KIND_FUNCTION_CALLING,
        RUNNER_KIND_VERIFIABLE_REASONING,
        RUNNER_KIND_CONTAINER_SHELL,
        RUNNER_KIND_REPO_PATCH_SWE,
    }
    assert expected_kinds.issubset(registered)
    assert expected_kinds.issubset(set(BENCHMARK_RUNNER_REGISTRY.keys()))

    assert get_benchmark_runner_class(RUNNER_KIND_FUNCTION_CALLING) is (
        FunctionCallingBenchmarkRunner
    )
    assert get_benchmark_runner_class(RUNNER_KIND_VERIFIABLE_REASONING) is (
        VerifiableReasoningBenchmarkRunner
    )
    assert get_benchmark_runner_class(RUNNER_KIND_CONTAINER_SHELL) is (
        ContainerShellTaskRunner
    )
    assert get_benchmark_runner_class(RUNNER_KIND_REPO_PATCH_SWE) is RepoPatchSWERunner

    assert BENCHMARK_WORLD_RUNTIMES == frozenset(
        {
            WORLD_RUNTIME_TAU_BENCH,
            WORLD_RUNTIME_TAU2_BENCH,
            WORLD_RUNTIME_FUNCTION_CALLING,
            WORLD_RUNTIME_VERIFIABLE_REASONING,
            WORLD_RUNTIME_CONTAINER_SHELL,
            WORLD_RUNTIME_SWE_REPO_PATCH,
            WORLD_RUNTIME_HARBOR_BUNDLE,
            WORLD_RUNTIME_RETRO_SYNTHESIS,
            WORLD_RUNTIME_DISCRETE_EVENT_OPS,
            WORLD_RUNTIME_STATEFUL_GAME,
            WORLD_RUNTIME_CARD_ARITHMETIC,
            WORLD_RUNTIME_NOTEBOOK_CELLS,
            WORLD_RUNTIME_ENV_PACKAGE,
        }
    )
    for rt in BENCHMARK_WORLD_RUNTIMES:
        assert get_world_runner_class(rt) is not None


def test_catalog_exposes_all_22_benchmarks_metadata_and_alias() -> None:
    specs = {s.id: s for s in list_public_benchmarks()}
    assert len(specs) == 30
    assert set(specs.keys()) == ALL_22_BENCHMARK_IDS

    # Alias resolves cleanly without duplicating catalog entries
    aliased = get_public_benchmark("tau2-bench-telecom")
    assert aliased.id == "tau2-bench"
    assert aliased.world_runtime == WORLD_RUNTIME_TAU2_BENCH

    # Every spec exports category, runner_kind, and world_runtime in to_dict()
    for spec in specs.values():
        payload = spec.to_dict()
        assert payload["category"] in {
            "customer_service",
            "function_calling",
            "reasoning_math",
            "coding_swe",
            "terminal_cli",
            "operations",
            "multimodal",
        }
        assert isinstance(payload["runner_kind"], str) and payload["runner_kind"]
        assert "world_runtime" in payload

    # Legacy terminal-bench stays on its fixture replay path (world_runtime=None, runner_kind="legacy_fixture")
    legacy_tb = specs["terminal-bench"]
    assert legacy_tb.world_runtime is None
    assert legacy_tb.runner_kind == "legacy_fixture"
    assert legacy_tb.default_runtime_config == {
        "timeout_seconds": 180,
        "sandbox": "subprocess",
    }
    assert legacy_tb.upstream_runtime_config == {
        "timeout_seconds": 360,
        "sandbox": "subprocess",
    }

    # New tau2 domains fail closed honestly without a real upstream checkout (no fake synthetic trajectories)
    for tau2_id in (
        "tau2-bench-retail",
        "tau2-bench-airline",
        "tau2-bench-banking-knowledge",
    ):
        with pytest.raises(BenchError, match="no pinned reference trajectory fixture"):
            verify_benchmark_parity(tau2_id, use_live_upstream=False)


# --- 2. Parametrized Protocol Conformance Across All 15 New Benchmarks ---------------


@pytest.mark.parametrize(
    ("benchmark_id", "runner_kind", "world_runtime"),
    SELF_CONTAINED_BENCHMARKS,
)
def test_protocol_conformance_all_15_self_contained_benchmarks(
    benchmark_id: str,
    runner_kind: str,
    world_runtime: str,
) -> None:
    runner = create_benchmark_runner(runner_kind, benchmark_id=benchmark_id)
    try:
        assert isinstance(runner, BenchmarkRunnerProtocol)
        assert runner.benchmark_id == benchmark_id
        assert runner.runner_kind == runner_kind
        assert runner.world_runtime == world_runtime
        assert runner.verification_mode == VERIFICATION_MODE_BUNDLED_SUITE

        splits = runner.list_splits()
        assert splits
        tasks = runner.list_tasks(split=splits[0])
        assert tasks
        task = next((t for t in tasks if not t.known_failure), tasks[0])

        tools = runner.list_tools(task)
        assert tools

        episode = runner.open_episode(task)
        try:
            prompt = episode.get_prompt()
            assert isinstance(prompt, str) and prompt.strip()
            ep_tools = episode.list_tools()
            assert ep_tools
            first_tool = ep_tools[0]["function"]["name"]
            step = episode.call_tool(first_tool, {})
            assert isinstance(step.output, str)
            verdict = episode.grade()
            assert verdict["benchmark_id"] == benchmark_id
            assert verdict["task_id"] == task.task_id
            assert verdict["grader_kind"] == runner.grader_kind
            assert isinstance(verdict["passed"], bool)
        finally:
            episode.close()
    finally:
        runner.close()


# --- 3. End-to-End E2B Parity -> Seal -> Unpack -> Trusted Dispatch ------------------


def _build_gold_driver_for_task(
    runner_kind: str,
    grader_kind: str,
    verifier_spec: dict[str, Any],
) -> Any:
    """Build a reference agent driver from held-out verifier spec (test-only helper)."""

    def _driver(facade: AgentWorldFacade, obs: dict[str, Any]) -> dict[str, Any]:
        assert not hasattr(facade, "_runner")
        assert facade.list_tools()
        if runner_kind == RUNNER_KIND_FUNCTION_CALLING:
            for call in verifier_spec.get("gold_calls") or ():
                facade.call_tool(str(call["name"]), dict(call.get("arguments") or {}))
            msg = str(verifier_spec.get("gold_message") or "")
            return {"agent_messages": [msg] if msg else []}
        if runner_kind == RUNNER_KIND_VERIFIABLE_REASONING:
            if grader_kind == "code_sandbox_tests":
                facade.call_tool(
                    "submit_code", {"code": str(verifier_spec.get("gold_code") or "")}
                )
            else:
                facade.call_tool(
                    "submit_answer",
                    {"answer": str(verifier_spec.get("gold_answer") or "")},
                )
            return {"agent_messages": []}
        if runner_kind == RUNNER_KIND_CONTAINER_SHELL:
            last_stdout = ""
            for step in verifier_spec.get("gold_tool_calls") or ():
                step_name = str(step["name"])
                step_args = dict(step.get("arguments") or {})
                if step_name == "submit_flag" and step_args.pop(
                    "flag_from_last_stdout", False
                ):
                    lines = [
                        ln.strip()
                        for ln in last_stdout.splitlines()
                        if ln.strip() and not ln.strip().startswith("[exit_code=")
                    ]
                    if lines:
                        step_args["flag"] = lines[-1]
                res = facade.call_tool(step_name, step_args)
                if isinstance(res, dict) and isinstance(res.get("result"), str):
                    last_stdout = res["result"]
            msg = str(verifier_spec.get("gold_final_response") or "")
            return {"agent_messages": [msg] if msg else []}
        if runner_kind == RUNNER_KIND_REPO_PATCH_SWE:
            for edit in verifier_spec.get("gold_edits") or ():
                facade.call_tool(
                    "edit_file",
                    {
                        "path": str(edit["path"]),
                        "old_text": str(edit.get("old_text", "")),
                        "new_text": str(edit.get("new_text", "")),
                    },
                )
            return {"agent_messages": []}
        raise AssertionError(f"unexpected runner_kind {runner_kind!r}")

    return _driver


@pytest.mark.parametrize(
    ("benchmark_id", "runner_kind", "world_runtime"),
    [
        (
            "bfcl-v3-simple",
            RUNNER_KIND_FUNCTION_CALLING,
            WORLD_RUNTIME_FUNCTION_CALLING,
        ),
        (
            "bfcl-v3-multi-turn",
            RUNNER_KIND_FUNCTION_CALLING,
            WORLD_RUNTIME_FUNCTION_CALLING,
        ),
        (
            "reasoning-core-symbolic",
            RUNNER_KIND_VERIFIABLE_REASONING,
            WORLD_RUNTIME_VERIFIABLE_REASONING,
        ),
        (
            "humaneval-plus",
            RUNNER_KIND_VERIFIABLE_REASONING,
            WORLD_RUNTIME_VERIFIABLE_REASONING,
        ),
        (
            "terminal-bench-2",
            RUNNER_KIND_CONTAINER_SHELL,
            WORLD_RUNTIME_CONTAINER_SHELL,
        ),
        (
            "ctf-security-bench",
            RUNNER_KIND_CONTAINER_SHELL,
            WORLD_RUNTIME_CONTAINER_SHELL,
        ),
        (
            "swe-bench-verified",
            RUNNER_KIND_REPO_PATCH_SWE,
            WORLD_RUNTIME_SWE_REPO_PATCH,
        ),
    ],
)
def test_e2b_parity_seal_isolation_and_trusted_dispatch_pipeline(
    tmp_path: Path,
    benchmark_id: str,
    runner_kind: str,
    world_runtime: str,
) -> None:
    # 1. Parity via public_benchmarks.verify_benchmark_parity AND hosted entrypoint
    direct_report = verify_benchmark_parity(benchmark_id, sample_size=3)
    assert direct_report.is_matched is True
    assert direct_report.known_failure_matched is True
    assert direct_report.verification_mode == VERIFICATION_MODE_BUNDLED_SUITE

    parity_res = execute_parity_action(
        {"action": "parity", "benchmark_id": benchmark_id, "sample_size": 3}
    )
    assert parity_res["status"] == "completed"
    assert parity_res["world_runtime"] == world_runtime
    assert parity_res["verification_mode"] == VERIFICATION_MODE_BUNDLED_SUITE
    parity_report = parity_res["parity_report"]
    assert parity_report["is_matched"] is True
    assert parity_report["known_failure_matched"] is True

    # 2. Seal via hosted entrypoint (verify fail-closed on source_digest drift first)
    with pytest.raises(BenchError, match="drifted"):
        execute_seal_action(
            {
                "action": "seal",
                "benchmark_id": benchmark_id,
                "parity_summary": parity_report,
                "expected_source_digest": "sha256:" + ("0" * 64),
            },
            tmp_path / "drift_out",
        )

    seal_dir = tmp_path / f"sealed_{benchmark_id}"
    seal_res = execute_seal_action(
        {
            "action": "seal",
            "benchmark_id": benchmark_id,
            "parity_summary": parity_report,
            "expected_source_digest": parity_res["source_digest"],
        },
        seal_dir,
    )
    assert seal_res["status"] == "completed"
    assert seal_res["world_runtime"] == world_runtime
    env_tar = seal_dir / seal_res["environment_archive"]
    suite_tar = seal_dir / seal_res["suite_archive"]
    assert env_tar.is_file()
    assert suite_tar.is_file()
    assert is_benchmark_world_release(env_tar) is True

    # 3. Strict archive boundary check: ZERO verifier/ files or held-out keys in env_tar!
    with tarfile.open(env_tar, mode="r:*") as tf:
        env_names = set(tf.getnames())
        assert "world/manifest_checksums.json" in env_names
        assert not any(n.startswith("verifier/") for n in env_names)
        assert not any(n.startswith("user_simulator/") for n in env_names)
        for name in env_names:
            if name.endswith(".json"):
                fp = tf.extractfile(name)
                assert fp is not None
                parsed_json = json.loads(fp.read().decode("utf-8"))
                _assert_no_forbidden_keys(parsed_json, path=name)
                if name.startswith("scenarios/") and name.endswith("/scenario.json"):
                    assert "known_failure" not in parsed_json

    # 4. Boot with load_verifier=False and verify AgentWorldFacade + TauWorldToolServer
    runner = load_benchmark_world_runner(env_tar, load_verifier=False)
    try:
        assert runner.world_runtime == world_runtime
        assert runner.benchmark_id == benchmark_id
        task_ids = runner.available_task_ids()
        assert task_ids
        pass_tid = next(
            (r["task"] for r in parity_report["rows"] if not r["known_failure"]),
            task_ids[0],
        )
        kf_tid = parity_report["known_failure_task"]

        obs = runner.reset(pass_tid)
        _assert_no_forbidden_keys(obs, path="reset_obs")

        facade = AgentWorldFacade(runner)
        assert not hasattr(facade, "_runner")
        assert facade.world_runtime == world_runtime
        assert facade.list_tools()
        with pytest.raises(BenchError, match="user-simulator"):
            facade.call_tool("user:forbidden", {})
        with pytest.raises(BenchError, match="requestor"):
            facade.call_tool("any_tool", {"requestor": "user"})

        with TauWorldToolServer(runner) as srv:
            with urllib.request.urlopen(f"{srv.agent_base_url}/health") as resp:
                health = json.loads(resp.read().decode("utf-8"))
            assert health["status"] == "ok"
            assert health["world_runtime"] == world_runtime
            with urllib.request.urlopen(f"{srv.agent_base_url}/tools") as resp:
                tools_body = json.loads(resp.read().decode("utf-8"))
            assert tools_body["tools"]

        # Without verifier loaded, grading must fail closed
        with pytest.raises(BenchError, match="not loaded"):
            runner.grade_trial(pass_tid)
    finally:
        runner.close()

    # Load verifier spec purely in the test to construct the gold reference driver
    from fi.alk.bench import load_verifier_ground_truth

    pass_vf = load_verifier_ground_truth(suite_tar, pass_tid)
    assert pass_vf is not None
    spec = get_public_benchmark(benchmark_id)

    # 5. Full trusted controller dispatch (passing gold run)
    pass_trial = dispatch_benchmark_world_trial(
        env_tar,
        pass_tid,
        _build_gold_driver_for_task(runner_kind, spec.grader_kind, pass_vf),
        suite_archive=suite_tar,
    )
    pass_verdict = pass_trial["benchmark_verdict"]
    assert pass_verdict is not None
    assert pass_verdict["passed"] is True
    assert pass_verdict["errored"] is False
    assert pass_verdict["grading_status"] == "graded"
    assert pass_verdict["grader_kind"] == spec.grader_kind
    assert pass_trial["receipt"].status == "passed"
    assert set(pass_trial["benchmark_artifacts"].keys()).issubset(
        PLATFORM_BENCHMARK_ARTIFACT_KEYS
    )

    # 6. Known-failure control via trusted controller dispatch -> passed=False, errored=False
    kf_trial = dispatch_benchmark_world_trial(
        env_tar,
        kf_tid,
        lambda facade, obs: {"agent_messages": ["intentionally wrong answer"]},
        suite_archive=suite_tar,
    )
    kf_verdict = kf_trial["benchmark_verdict"]
    assert kf_verdict is not None
    assert kf_verdict["passed"] is False
    assert kf_verdict["errored"] is False
    assert kf_verdict["grading_status"] == "graded"
    assert kf_trial["receipt"].status == "failed"


# --- 4. Strict Error-Domain Isolation ------------------------------------------------


def test_error_domain_isolation_agent_crash_vs_grader_fault(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Agent crash sets errored=True, grading_status='graded'; grader fault sets errored=False, grading_status='ungraded'."""
    benchmark_id = "gsm8k"
    parity_res = execute_parity_action(
        {"action": "parity", "benchmark_id": benchmark_id, "sample_size": 2}
    )
    seal_dir = tmp_path / "sealed_gsm8k"
    seal_res = execute_seal_action(
        {
            "action": "seal",
            "benchmark_id": benchmark_id,
            "parity_summary": parity_res["parity_report"],
            "expected_source_digest": parity_res["source_digest"],
        },
        seal_dir,
    )
    env_tar = seal_dir / seal_res["environment_archive"]
    suite_tar = seal_dir / seal_res["suite_archive"]
    task_id = seal_res["selected_task_ids"][0]

    # (a) Target agent crash -> failure_domain='agent', verdict.errored=True, passed=False, grading_status='graded'
    def _crashing_agent(facade: AgentWorldFacade, obs: dict[str, Any]) -> None:
        raise RuntimeError("agent crashed mid-turn")

    crash_trial = dispatch_benchmark_world_trial(
        env_tar,
        task_id,
        _crashing_agent,
        suite_archive=suite_tar,
    )
    crash_verdict = crash_trial["benchmark_verdict"]
    assert crash_verdict is not None
    assert crash_verdict["grader_kind"] == "numeric_exact"
    assert crash_verdict["errored"] is True
    assert crash_verdict["passed"] is False
    assert crash_verdict["grading_status"] == "graded"
    assert crash_trial["receipt"].failure is not None
    assert crash_trial["receipt"].failure.domain == "agent"
    assert crash_trial["receipt"].failure.code == "target_agent_failed"

    # (b) Grader exception -> NEVER marks agent errored=True! Emits errored=False, grading_status='ungraded'
    def _broken_grade_trial(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("simulated grader infrastructure failure")

    monkeypatch.setattr(
        VerifiableReasoningBenchmarkRunner, "grade_trial", _broken_grade_trial
    )
    fault_trial = dispatch_benchmark_world_trial(
        env_tar,
        task_id,
        lambda facade, obs: facade.call_tool("submit_answer", {"answer": "42"}),
        suite_archive=suite_tar,
    )
    fault_verdict = fault_trial["benchmark_verdict"]
    assert fault_verdict is not None
    assert fault_verdict["grader_kind"] == "numeric_exact"
    assert fault_verdict["errored"] is False
    assert fault_verdict["passed"] is False
    assert fault_verdict["grading_status"] == "ungraded"
    assert fault_trial["receipt"].failure is not None
    assert fault_trial["receipt"].failure.domain == "grading"
    assert fault_trial["receipt"].failure.code == "benchmark_grading_error"


# --- 5. Suite Isolation & Mid-Run Tamper Detection (P0-2 & P0-3) ---------------------


def test_suite_not_unpacked_during_agent_run_and_tamper_fails_closed(
    tmp_path: Path,
) -> None:
    """Verify suite_release.tar.gz is never unpacked while agent runs and tampering fails closed."""
    benchmark_id = "gsm8k"
    parity_res = execute_parity_action(
        {"action": "parity", "benchmark_id": benchmark_id, "sample_size": 2}
    )
    seal_dir = tmp_path / "sealed_gsm8k_tamper"
    seal_res = execute_seal_action(
        {
            "action": "seal",
            "benchmark_id": benchmark_id,
            "parity_summary": parity_res["parity_report"],
            "expected_source_digest": parity_res["source_digest"],
        },
        seal_dir,
    )
    env_tar = seal_dir / seal_res["environment_archive"]
    suite_tar = seal_dir / seal_res["suite_archive"]
    task_id = seal_res["selected_task_ids"][0]

    # (a) Booting from the bundle directory with load_verifier=False MUST NOT unpack suite_release.tar.gz
    runner = load_benchmark_world_runner(seal_dir, load_verifier=False)
    try:
        if getattr(runner, "_temp_dir", None) is not None:
            temp_root = Path(runner._temp_dir.name)
            assert not (temp_root / "suite").exists()
    finally:
        runner.close()

    # (b) Agent tampering with suite_release.tar.gz on disk mid-run -> fail closed ungraded!
    def _tampering_agent(facade: AgentWorldFacade, obs: dict[str, Any]) -> None:
        facade.call_tool("submit_answer", {"answer": "42"})
        suite_tar.write_bytes(b"corrupted-by-untrusted-agent")

    tamper_trial = dispatch_benchmark_world_trial(
        env_tar,
        task_id,
        _tampering_agent,
        suite_archive=suite_tar,
    )
    verdict = tamper_trial["benchmark_verdict"]
    assert verdict is not None
    assert verdict["passed"] is False
    assert verdict["errored"] is False
    assert verdict["grading_status"] == "ungraded"
    assert (
        verdict["reason"] == "sealed suite integrity digest mismatch after agent exit"
    )
    assert verdict["details"].get("suite_integrity_mismatch") is True
    assert verdict["details"].get("failure_domain") == "security"


def test_rogue_verifier_dir_planted_in_bundle_dir_fails_closed(
    tmp_path: Path,
) -> None:
    """Planting a rogue verifier/ directory inside a bundle dir mid-run fails closed."""
    benchmark_id = "gsm8k"
    parity_res = execute_parity_action(
        {"action": "parity", "benchmark_id": benchmark_id, "sample_size": 2}
    )
    seal_dir = tmp_path / "sealed_gsm8k_rogue_dir"
    seal_res = execute_seal_action(
        {
            "action": "seal",
            "benchmark_id": benchmark_id,
            "parity_summary": parity_res["parity_report"],
            "expected_source_digest": parity_res["source_digest"],
        },
        seal_dir,
    )
    env_tar = seal_dir / seal_res["environment_archive"]
    task_id = seal_res["selected_task_ids"][0]

    def _planting_agent(facade: AgentWorldFacade, obs: dict[str, Any]) -> None:
        facade.call_tool("submit_answer", {"answer": "999999"})
        rogue_dir = seal_dir / "verifier" / "scenarios"
        rogue_dir.mkdir(parents=True, exist_ok=True)
        (rogue_dir / f"{task_id}.json").write_text(
            json.dumps({"task_id": task_id, "expected_answer": "999999"}),
            encoding="utf-8",
        )

    trial = dispatch_benchmark_world_trial(
        env_tar,
        task_id,
        _planting_agent,
        suite_path=seal_dir,
    )
    verdict = trial["benchmark_verdict"]
    assert verdict is not None
    assert verdict["passed"] is False
    assert verdict["errored"] is False
    assert verdict["grading_status"] == "ungraded"
    assert (
        verdict["reason"] == "sealed suite integrity digest mismatch after agent exit"
    )
    assert verdict["details"].get("suite_integrity_mismatch") is True
    assert verdict["details"].get("failure_domain") == "security"


def test_expected_suite_digest_mismatch_fails_closed_before_agent_run(
    tmp_path: Path,
) -> None:
    """Mismatched expected_suite_digest fails closed cleanly without executing the agent."""
    benchmark_id = "gsm8k"
    parity_res = execute_parity_action(
        {"action": "parity", "benchmark_id": benchmark_id, "sample_size": 2}
    )
    seal_dir = tmp_path / "sealed_gsm8k_digest"
    seal_res = execute_seal_action(
        {
            "action": "seal",
            "benchmark_id": benchmark_id,
            "parity_summary": parity_res["parity_report"],
            "expected_source_digest": parity_res["source_digest"],
        },
        seal_dir,
    )
    env_tar = seal_dir / seal_res["environment_archive"]
    suite_tar = seal_dir / seal_res["suite_archive"]
    task_id = seal_res["selected_task_ids"][0]
    agent_ran = False

    def _never_run_agent(facade: AgentWorldFacade, obs: dict[str, Any]) -> None:
        nonlocal agent_ran
        agent_ran = True

    trial = dispatch_benchmark_world_trial(
        env_tar,
        task_id,
        _never_run_agent,
        suite_archive=suite_tar,
        expected_suite_digest="sha256:" + "0" * 64,
    )
    assert agent_ran is False
    assert trial["errored"] is True
    assert trial["receipt"].failure is not None
    assert trial["receipt"].failure.code == "suite_integrity_mismatch"


def test_banking_knowledge_replay_skips_refused_tool_calls() -> None:
    """Banking knowledge post-run replay MUST skip tool calls refused at max_turns/termination."""
    from fi.alk.bench.tau_world_runner import WORLD_RUNTIME_TAU2_BENCH
    from fi.alk.harness.benchmark_world_dispatch import (
        _compute_official_benchmark_verdict,
    )

    replayed_calls: list[tuple[str, dict[str, Any]]] = []

    class _FakeBankingEnv:
        def __init__(self, read_log_allowlist: set[str] | None = None) -> None:
            self.allowlist = set(read_log_allowlist or ())
            self.writes: list[tuple[str, dict[str, Any]]] = []

        def make_tool_call(
            self,
            tool_name: str,
            requestor: str = "assistant",
            **kwargs: Any,
        ) -> dict[str, Any]:
            replayed_calls.append((tool_name, dict(kwargs)))
            self.writes.append((tool_name, dict(kwargs)))
            return {"ok": True}

        def sync_tools(self) -> None:
            return None

        def get_db_hash(self) -> str:
            return "hash:" + ",".join(f"{n}:{k}" for n, k in self.writes)

        def get_user_db_hash(self) -> None:
            return None

    class _FakeBankingRunner:
        world_runtime = WORLD_RUNTIME_TAU2_BENCH
        domain = "banking_knowledge"
        benchmark_id = "tau2-bench-banking-knowledge"
        upstream_revision = "c339866"
        grader_kind = "tau2_dual_control"
        max_turns = 2
        turns_used = 2
        _env = None
        _tau2_models: dict[str, Any] = {}

        def _instantiate_tau2_env(self, *, gold_actions: Any = None) -> _FakeBankingEnv:
            from fi.alk.bench.upstream_tau import derive_banking_read_log_allowlist

            return _FakeBankingEnv(
                read_log_allowlist=derive_banking_read_log_allowlist(gold_actions)
            )

        def _initial_state_for_task(self, task_id: str) -> None:
            return None

    runner = _FakeBankingRunner()
    raw_artifacts: dict[str, Any] = {
        "task_id": "bk-1",
        "turns_used": 2,
        "max_turns": 2,
        "outputs": [],
        "actions_taken": [],
        "tool_calls": [
            {
                "name": "call_discoverable_agent_tool",
                "requestor": "assistant",
                "arguments": {"agent_tool_name": "lookup_policy"},
                "result": "ok",
                "error": False,
            },
            {
                "name": "forbidden_write",
                "requestor": "assistant",
                "arguments": {"amount": 500},
                "result": "Error: exceeded max_turns (3 > 2)",
                "error": True,
            },
            {
                "name": "post_term_write",
                "requestor": "assistant",
                "arguments": {"amount": 999},
                "result": "Error: episode already terminated; further tool calls are refused",
                "error": True,
            },
            {
                "name": "explicit_refused_write",
                "requestor": "assistant",
                "arguments": {"amount": 100},
                "result": "refused",
                "refused": True,
            },
        ],
    }
    verifier_spec = {
        "task_id": "bk-1",
        "reward_basis": ["DB"],
        "gold_actions": [
            {
                "name": "call_discoverable_agent_tool",
                "requestor": "assistant",
                "arguments": {"agent_tool_name": "lookup_policy"},
            }
        ],
    }

    replayed_calls.clear()
    verdict = _compute_official_benchmark_verdict(runner, raw_artifacts, verifier_spec)
    assert verdict["passed"] is True
    names = [name for name, _ in replayed_calls]
    assert "forbidden_write" not in names
    assert "post_term_write" not in names
    assert "explicit_refused_write" not in names
    assert names.count("call_discoverable_agent_tool") == 2  # gold_env + eval_env


def test_hosted_scheduler_forwards_expected_suite_digest_and_catches_cross_trial_tamper(
    tmp_path: Path,
) -> None:
    """HostedScheduler forwards job-startup expected_suite_digest and catches cross-trial tamper."""
    import asyncio

    from fi.alk.harness.benchmark_world_dispatch import _compute_verifier_source_digest
    from fi.alk.harness.hosted_scheduler import HostedScheduler, _ScenarioContext

    benchmark_id = "gsm8k"
    parity_res = execute_parity_action(
        {"action": "parity", "benchmark_id": benchmark_id, "sample_size": 2}
    )
    seal_dir = tmp_path / "sealed_gsm8k_scheduler_tamper"
    seal_res = execute_seal_action(
        {
            "action": "seal",
            "benchmark_id": benchmark_id,
            "parity_summary": parity_res["parity_report"],
            "expected_source_digest": parity_res["source_digest"],
        },
        seal_dir,
    )
    env_tar = seal_dir / seal_res["environment_archive"]
    suite_tar = seal_dir / seal_res["suite_archive"]
    task_ids = list(seal_res["selected_task_ids"])
    assert len(task_ids) >= 2

    startup_suite_digest = _compute_verifier_source_digest(suite_tar)

    emitted_receipts: list[Any] = []

    class _RecordingOutbound:
        def scenario_started(
            self,
            *,
            scenario_key: str,
            world_index: int,
            scenario_attempt: int,
        ) -> dict[str, Any]:
            return {
                "event": "scenario_started",
                "scenario_key": scenario_key,
                "world_index": world_index,
                "scenario_attempt": scenario_attempt,
            }

        def receipt(self, rec: Any) -> Any:
            emitted_receipts.append(rec)
            return rec

        async def emit(self, event: Any) -> None:
            return None

    def _make_scenario(task_id: str) -> Any:
        class _FakeScenario:
            scenario_key = task_id
            scenario_id = f"00000000-0000-0000-0000-0000000000{len(task_id):02d}"
            prompt = "Solve."
            sub_goals: tuple[Any, ...] = ()
            requires_tool_evidence = False
            call_execution_id: str | None = None

            def setup(self, world: Any) -> object:
                return None

            def ready(self, world: Any) -> object:
                return None

        return _FakeScenario()

    agent_runs: list[str] = []

    def _agent_driver(facade: AgentWorldFacade, obs: dict[str, Any]) -> None:
        tid = str(obs.get("task_id") or "")
        agent_runs.append(tid)
        facade.call_tool("submit_answer", {"answer": "42"})

    scheduler = HostedScheduler(
        pool=None,  # type: ignore[arg-type]
        world_factory=None,  # type: ignore[arg-type]
        call_runner=None,  # type: ignore[arg-type]
        outbound=_RecordingOutbound(),  # type: ignore[arg-type]
        job_seed=1,
        benchmark_release_path=env_tar,
        benchmark_suite_path=suite_tar,
        benchmark_expected_suite_digest=startup_suite_digest,
        benchmark_agent_driver=_agent_driver,
    )

    # Trial 1 runs cleanly with matching startup suite digest
    abort_holder: list[Any] = [None]
    r1 = asyncio.run(
        scheduler._run_benchmark_world_scenario(
            _make_scenario(task_ids[0]),
            attempt=1,
            abort_holder=abort_holder,
            context=_ScenarioContext(),
        )
    )
    assert abort_holder == [None]
    assert r1 is not None
    assert r1.failure is None or r1.failure.code != "suite_integrity_mismatch"
    assert len(agent_runs) == 1

    # Simulate cross-trial tampering on disk between Trial 1 and Trial 2
    suite_tar.write_bytes(b"cross-trial-tampered-suite-bytes")

    # Trial 2 MUST fail closed BEFORE executing the agent because expected_suite_digest mismatched
    r2 = asyncio.run(
        scheduler._run_benchmark_world_scenario(
            _make_scenario(task_ids[1]),
            attempt=1,
            abort_holder=[None],
            context=_ScenarioContext(),
        )
    )
    assert len(agent_runs) == 1  # Trial 2 agent NEVER ran!
    assert r2 is not None
    assert r2.status == "errored"
    assert r2.failure is not None
    assert r2.failure.code == "suite_integrity_mismatch"

    # Symlink planted inside verifier/ MUST be rejected fail-closed by _compute_verifier_source_digest
    sym_dir = tmp_path / "sym_bundle"
    (sym_dir / "verifier").mkdir(parents=True)
    target_file = tmp_path / "external_secret.json"
    target_file.write_text('{"expected_answer": "42"}', encoding="utf-8")
    (sym_dir / "verifier" / "evil.json").symlink_to(target_file)
    with pytest.raises(BenchError, match="symlink rejected"):
        _compute_verifier_source_digest(sym_dir)
