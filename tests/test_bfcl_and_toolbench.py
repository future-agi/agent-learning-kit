"""Unit tests for Runner 2: BFCL v3 (AST & Multi-Turn) and ToolBench G1-G3."""

from __future__ import annotations

import json
import tarfile
import time
import urllib.error
from pathlib import Path

import pytest

from fi.alk.bench._errors import BenchError
from fi.alk.bench.runner_protocol import (
    RUNNER_KIND_FUNCTION_CALLING,
    VERDICT_SCHEMA_VERSION,
    WORLD_RUNTIME_FUNCTION_CALLING,
    BenchmarkEpisode,
    BenchmarkRunnerProtocol,
    build_trusted_verdict,
    create_benchmark_runner,
    get_benchmark_runner_class,
    get_world_runner_class,
    resolve_pinned_benchmark_dir,
)
from fi.alk.bench.runners.function_calling import (
    SUPPORTED_FUNCTION_CALLING_BENCHMARKS,
    FunctionCallingBenchmarkRunner,
    ToolBenchMockExecutor,
    VirtualMultiTurnWorkspace,
    grade_bfcl_ast_task,
    grade_bfcl_multi_turn_state_task,
    grade_toolbench_exec_task,
    parse_python_tool_calls,
)
from fi.alk.bench.tau_world_sealing import _write_reproducible_tar_gz


class TestParsePythonToolCalls:
    def test_parses_single_and_parallel_python_calls(self) -> None:
        single = parse_python_tool_calls("calculate_triangle_area(base=10, height=5.0)")
        assert single == [
            {
                "name": "calculate_triangle_area",
                "arguments": {"base": 10, "height": 5.0},
            }
        ]

        parallel = parse_python_tool_calls(
            '[math.sqrt(x=16), get_weather(city="Tokyo", temp=-3)]'
        )
        assert parallel == [
            {"name": "math.sqrt", "arguments": {"x": 16}},
            {"name": "get_weather", "arguments": {"city": "Tokyo", "temp": -3}},
        ]

    def test_parses_json_tool_call_array(self) -> None:
        raw = json.dumps([{"name": "get_stock_price", "arguments": {"ticker": "NVDA"}}])
        parsed = parse_python_tool_calls(raw)
        assert parsed == [{"name": "get_stock_price", "arguments": {"ticker": "NVDA"}}]

    def test_rejects_arbitrary_code_and_syntax_errors(self) -> None:
        with pytest.raises(ValueError):
            parse_python_tool_calls("import os; os.system('id')")
        with pytest.raises(ValueError):
            parse_python_tool_calls("fn(x=(lambda: 1)())")
        with pytest.raises(ValueError):
            parse_python_tool_calls("fn(base=10,")


class TestBfclAstGrader:
    def test_simple_int_float_and_dotted_name_normalization(self) -> None:
        expected = [
            {"math.calculate_area": {"base": [10], "height": [5.0], "unit": ["cm", ""]}}
        ]
        # Underscored function name, float 10.0 == 10, omitted optional arg
        res = grade_bfcl_ast_task(
            expected,
            "math_calculate_area(base=10.0, height=5)",
            mode="simple",
        )
        assert res["passed"] is True
        assert res["reward"] == 1.0

    def test_bool_is_not_conflated_with_int(self) -> None:
        expected = [{"set_flag": {"count": [1]}}]
        res = grade_bfcl_ast_task(
            expected,
            [{"name": "set_flag", "arguments": {"count": True}}],
            mode="simple",
        )
        assert res["passed"] is False

    def test_loose_string_normalization_and_possible_answers(self) -> None:
        expected = [
            {
                "get_current_weather": {
                    "location": ["San Francisco", "San Francisco, CA"],
                    "unit": ["celsius"],
                }
            }
        ]
        res = grade_bfcl_ast_task(
            expected,
            [
                {
                    "name": "get_current_weather",
                    "arguments": {"location": "san francisco.", "unit": "Celsius"},
                }
            ],
            mode="multiple",
        )
        assert res["passed"] is True

    def test_parallel_unordered_multiset_matching(self) -> None:
        expected = [
            {"get_stock_price": {"ticker": ["NVDA"]}},
            {"get_stock_price": {"ticker": ["AAPL"]}},
            {"get_stock_price": {"ticker": ["MSFT"]}},
        ]
        observed = (
            '[get_stock_price(ticker="MSFT"), '
            'get_stock_price(ticker="NVDA"), '
            'get_stock_price(ticker="AAPL")]'
        )
        res = grade_bfcl_ast_task(expected, observed, mode="parallel")
        assert res["passed"] is True
        assert res["matched_count"] == 3

        # Duplicate instead of distinct third call must fail
        bad = (
            '[get_stock_price(ticker="NVDA"), '
            'get_stock_price(ticker="NVDA"), '
            'get_stock_price(ticker="AAPL")]'
        )
        bad_res = grade_bfcl_ast_task(expected, bad, mode="parallel")
        assert bad_res["passed"] is False

    def test_rejects_extra_args_and_syntax_errors(self) -> None:
        expected = [{"f": {"a": [1]}}]
        extra = grade_bfcl_ast_task(
            expected, [{"name": "f", "arguments": {"a": 1, "b": 2}}], mode="simple"
        )
        assert extra["passed"] is False

        syn = grade_bfcl_ast_task(expected, "f(a=1", mode="simple")
        assert syn["passed"] is False
        assert syn["grading_status"] == "graded"
        assert "AST parse failed" in syn["reason"]

    def test_huge_int_deep_unary_and_empty_answer_key_fail_closed(self) -> None:
        # 400-digit integer must not raise OverflowError; must grade cleanly as False
        big_int = 10**400
        res_big = grade_bfcl_ast_task(
            [{"f": {"a": [1.5]}}],
            [{"name": "f", "arguments": {"a": big_int}}],
            mode="simple",
        )
        assert res_big["passed"] is False
        assert res_big["grading_status"] == "graded"

        # Exact equality between two 400-digit ints succeeds cleanly
        res_big_eq = grade_bfcl_ast_task(
            [{"f": {"a": [big_int]}}],
            [{"name": "f", "arguments": {"a": big_int}}],
            mode="simple",
        )
        assert res_big_eq["passed"] is True

        # Deep unary nesting must not crash RecursionError; returns graded False
        deep_unary = "f(a=" + ("-" * 1500) + "1)"
        res_deep = grade_bfcl_ast_task([{"f": {"a": [1]}}], deep_unary, mode="simple")
        assert res_deep["passed"] is False
        assert res_deep["grading_status"] == "graded"

        # Empty expected_calls must FAIL CLOSED (ungraded, passed=False)
        empty_ast = grade_bfcl_ast_task([], [], mode="simple")
        assert empty_ast["passed"] is False
        assert empty_ast["grading_status"] == "ungraded"

        empty_mt = grade_bfcl_multi_turn_state_task({}, {})
        assert empty_mt["passed"] is False
        assert empty_mt["grading_status"] == "ungraded"

        empty_tb = grade_toolbench_exec_task([], [])
        assert empty_tb["passed"] is False
        assert empty_tb["grading_status"] == "ungraded"

    def test_grep_redos_protection_and_non_leaking_reasons(self) -> None:
        ws = VirtualMultiTurnWorkspace(
            {
                "cwd": "/workspace",
                "dirs": ["/", "/workspace"],
                "files": {"/workspace/a.txt": ("a" * 35) + "b"},
            }
        )
        # Real subprocess timeout must defeat nested & polynomial backtracking in < 2s
        for evil_pattern in ("((a+))+$", "(a|aa)+$", ".*.*.*.*.*.*.*.*x"):
            t0 = time.monotonic()
            out_redos, is_err = ws.execute(
                "grep", {"pattern": evil_pattern, "path": "a.txt"}
            )
            elapsed = time.monotonic() - t0
            assert is_err is True
            assert "timed out" in out_redos.lower()
            assert elapsed < 2.0

        out_long, is_err_long = ws.execute(
            "grep", {"pattern": "a" * 300, "path": "a.txt"}
        )
        assert is_err_long is True
        assert "maximum length" in out_long.lower()

        # Verify ToolBench & Multi-Turn reasons never leak secret expected call/field names
        tb_res = grade_toolbench_exec_task(
            expected_calls=[{"secret_internal_api": {"token": ["xyz"]}}],
            observed_calls=[
                {"name": "search_products", "arguments": {"query": "x"}, "error": False}
            ],
        )
        assert tb_res["passed"] is False
        assert "secret_internal_api" not in tb_res["reason"]
        assert "secret_internal_api" not in json.dumps(tb_res["errors"])

        mt_res = grade_bfcl_multi_turn_state_task(
            expected_state={
                "tickets": {"TKT-SECRET": {"status": "closed", "secret_field": "val"}}
            },
            actual_state={"tickets": {"TKT-SECRET": {"status": "open"}}},
            required_calls=[{"secret_helper_call": {"x": [1]}}],
            observed_calls=[],
        )
        assert mt_res["passed"] is False
        assert "TKT-SECRET" not in mt_res["reason"]
        assert "secret_field" not in mt_res["reason"]
        assert "secret_helper_call" not in mt_res["reason"]
        assert "secret_helper_call" not in json.dumps(mt_res["diffs"])


class TestVirtualMultiTurnWorkspace:
    def test_filesystem_and_ticket_operations_are_isolated(self) -> None:
        ws = VirtualMultiTurnWorkspace(
            {
                "cwd": "/workspace",
                "dirs": ["/", "/workspace"],
                "files": {"/workspace/log.txt": "beta\nalpha\nERROR: disk\nalpha"},
                "tickets": {},
                "next_ticket_id": 101,
            }
        )
        _, err = ws.execute("mkdir", {"path": "out"})
        assert not err
        out, err = ws.execute("grep", {"pattern": "ERROR", "path": "log.txt"})
        assert not err
        assert "ERROR: disk" in out
        sorted_out, err = ws.execute("sort", {"path": "log.txt", "unique": True})
        assert not err
        assert sorted_out.splitlines()[0] == "ERROR: disk"
        _, err = ws.execute("echo", {"content": "done", "path": "out/result.txt"})
        assert not err
        wc_out, err = ws.execute("wc", {"path": "out/result.txt"})
        assert not err
        assert json.loads(wc_out)["words"] == 1
        tkt_out, err = ws.execute(
            "create_ticket",
            {"title": "Disk alert", "priority": "high", "assignee": "sre"},
        )
        assert not err
        tid = json.loads(tkt_out)["id"]
        assert tid == "TKT-101"
        _, err = ws.execute(
            "update_ticket",
            {"ticket_id": tid, "status": "resolved", "comment": "fixed"},
        )
        assert not err

        snap = ws.snapshot()
        pass_res = grade_bfcl_multi_turn_state_task(
            {
                "dirs": ["/", "/workspace", "/workspace/out"],
                "files": {
                    "/workspace/log.txt": "beta\nalpha\nERROR: disk\nalpha",
                    "/workspace/out/result.txt": "done",
                },
                "tickets": {
                    "TKT-101": {
                        "id": "TKT-101",
                        "status": "resolved",
                        "comments": ["fixed"],
                    }
                },
            },
            snap,
        )
        assert pass_res["passed"] is True

        fail_res = grade_bfcl_multi_turn_state_task(
            {"files": {"/workspace/out/result.txt": "wrong"}}, snap
        )
        assert fail_res["passed"] is False


class TestToolBenchExecutor:
    def test_rest_api_execution_and_validation(self) -> None:
        tb = ToolBenchMockExecutor()
        res_str, err = tb.execute(
            "search_flights",
            {
                "origin": "SFO",
                "destination": "JFK",
                "date": "2025-07-15",
                "max_price": 400,
            },
        )
        assert not err
        assert json.loads(res_str)["count"] == 1

        # Invalid IATA code fails cleanly
        _, bad_err = tb.execute(
            "search_flights",
            {"origin": "SANFRAN", "destination": "JFK", "date": "2025-07-15"},
        )
        assert bad_err is True

        _, book_err = tb.execute(
            "book_flight",
            {
                "flight_id": "FL-101",
                "passenger_name": "Alice Chen",
                "seat_class": "economy",
            },
        )
        assert not book_err
        grade = grade_toolbench_exec_task(
            expected_calls=[
                {
                    "book_flight": {
                        "flight_id": ["FL-101"],
                        "passenger_name": ["Alice Chen"],
                        "seat_class": ["economy"],
                    }
                }
            ],
            observed_calls=[
                {
                    "name": "book_flight",
                    "arguments": {
                        "flight_id": "FL-101",
                        "passenger_name": "Alice Chen",
                        "seat_class": "economy",
                    },
                    "error": False,
                }
            ],
            expected_state={
                "bookings": [{"flight_id": "FL-101", "status": "confirmed"}]
            },
            actual_state=tb.snapshot(),
            expected_outputs=("FL-101",),
            agent_messages=("Confirmed booking on FL-101",),
        )
        assert grade["passed"] is True


class TestFunctionCallingRunnerAndSealing:
    @pytest.mark.parametrize(
        "benchmark_id", sorted(SUPPORTED_FUNCTION_CALLING_BENCHMARKS)
    )
    def test_protocol_conformance_and_reference_parity(self, benchmark_id: str) -> None:
        runner = create_benchmark_runner(
            RUNNER_KIND_FUNCTION_CALLING, benchmark_id=benchmark_id
        )
        assert isinstance(runner, BenchmarkRunnerProtocol)
        assert (
            get_benchmark_runner_class(RUNNER_KIND_FUNCTION_CALLING)
            is FunctionCallingBenchmarkRunner
        )
        assert (
            get_world_runner_class(WORLD_RUNTIME_FUNCTION_CALLING)
            is FunctionCallingBenchmarkRunner
        )

        tasks = runner.list_tasks("test")
        assert len(tasks) >= 6
        expected_kf = SUPPORTED_FUNCTION_CALLING_BENCHMARKS[benchmark_id]["kf_task_id"]
        assert any(t.task_id == expected_kf and t.known_failure for t in tasks)

        # Open episode via protocol and verify overlapping episode AND reset() rejection
        ep = runner.open_episode(tasks[0])
        assert isinstance(ep, BenchmarkEpisode)
        assert ep.get_prompt()
        assert ep.list_tools()
        assert runner.turns_used == 0
        assert runner.max_turns is not None
        with pytest.raises(BenchError, match="already active"):
            runner.open_episode(tasks[1])
        with pytest.raises(
            BenchError, match="cannot reset runner while an episode is active"
        ):
            runner.reset(tasks[1].task_id)
        ep.close()

        # Parity must pass 100% including known-failure control
        parity = runner.run_reference_parity()
        assert parity["matched"] == parity["total"]
        assert parity["mismatch"] is None
        assert parity["known_failures"] == 1
        assert parity["known_failure_matched"] is True
        assert parity["source_digest"] == parity["fixture_digest"]
        assert parity["source_digest"].startswith("sha256:")

        # Drifted max_turns must be detected with exact fix metadata
        drifted = runner.run_reference_parity(runtime_config={"max_turns": 1})
        assert drifted["mismatch"] is not None
        assert drifted["mismatch"]["config_key"] == "max_turns"
        assert drifted["mismatch"]["fix_action"] == "raise_limit_to_match"

    def test_sealing_and_verifier_isolation(self, tmp_path: Path) -> None:
        runner = FunctionCallingBenchmarkRunner("bfcl-v3-multi-turn")
        reset_state = runner.reset("bfcl-mt-01")
        for secret_key in (
            "expected_calls",
            "expected_state",
            "gold_calls",
            "kf_calls",
            "known_failure",
        ):
            assert secret_key not in reset_state

        env_files, suite_files = runner.build_sealed_world_files()
        env_tar = tmp_path / "environment_release.tar.gz"
        suite_tar = tmp_path / "suite_release.tar.gz"
        _write_reproducible_tar_gz(env_tar, env_files)
        _write_reproducible_tar_gz(suite_tar, suite_files)

        # Ensure zero verifier secrets or known_failure flags inside environment_release.tar.gz
        with tarfile.open(env_tar, "r:*") as tf:
            names = tf.getnames()
            assert not any(n.startswith("verifier/") for n in names)
            for member in tf.getmembers():
                if member.isfile():
                    raw = tf.extractfile(member)
                    assert raw is not None
                    body = raw.read().decode("utf-8")
                    assert "expected_state" not in body
                    assert "gold_calls" not in body
                    assert "known_failure" not in body
                    assert "ready=true" not in body or "scenario.json" in member.name

        # Boots cleanly with load_verifier=False and NO suite archive!
        agent_only = FunctionCallingBenchmarkRunner.from_sealed_release(
            env_tar, load_verifier=False
        )
        try:
            agent_only.reset("bfcl-mt-01")
            res = agent_only.call_tool("mkdir", {"path": "archive"})
            assert res["error"] is False
            with pytest.raises(BenchError, match="held-out verifier ground truth"):
                agent_only.grade_trial("bfcl-mt-01")
        finally:
            agent_only.close()

        # Boots with suite archive and grades canonically via uniform grade_trial(raw_artifacts)
        full = FunctionCallingBenchmarkRunner.from_sealed_release(
            env_tar, suite_archive=suite_tar, load_verifier=True
        )
        try:
            full.reset("bfcl-mt-01")
            full.call_tool("mkdir", {"path": "archive"})
            full.call_tool("mv", {"src": "draft.txt", "dst": "archive/draft.txt"})
            full.call_tool("echo", {"content": "PUBLISHED", "path": "status.txt"})
            artifacts = full.finalize()
            verdict = full.grade_trial(artifacts)
            assert verdict["schema_version"] == VERDICT_SCHEMA_VERSION
            assert verdict["passed"] is True
            assert verdict["reward"] == 1.0

            # Task ID mismatch between raw_artifacts and verifier_spec must raise BenchError
            with pytest.raises(BenchError, match="task_id mismatch"):
                full.grade_trial(artifacts, {"task_id": "bfcl-mt-02"})
        finally:
            full.close()

    def test_upstream_bfcl_selection_and_empty_dir_fail_closed(
        self, tmp_path: Path
    ) -> None:
        empty_dir = tmp_path / "empty_bfcl"
        empty_dir.mkdir()
        with pytest.raises(BenchError, match="zero valid tasks"):
            FunctionCallingBenchmarkRunner(
                "bfcl-v3-simple", upstream_source_path=empty_dir
            )

        # Ensure BFCL_v3_simple.json is chosen over BFCL_v3_live_simple.json
        bfcl_dir = tmp_path / "bfcl_mixed"
        (bfcl_dir / "possible_answer").mkdir(parents=True)
        live_row = {
            "id": "live_wrong_1",
            "question": [[{"role": "user", "content": "Live prompt"}]],
            "function": [],
        }
        canonical_row = {
            "id": "canonical_simple_1",
            "question": [[{"role": "user", "content": "Add 2 and 3."}]],
            "function": [
                {
                    "name": "add_numbers",
                    "description": "Add two integers.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "a": {"type": "integer"},
                            "b": {"type": "integer"},
                        },
                        "required": ["a", "b"],
                    },
                }
            ],
        }
        (bfcl_dir / "BFCL_v3_live_simple.json").write_text(
            json.dumps(live_row) + "\n", encoding="utf-8"
        )
        (bfcl_dir / "BFCL_v3_simple.json").write_text(
            json.dumps(canonical_row) + "\n", encoding="utf-8"
        )
        (bfcl_dir / "possible_answer" / "BFCL_v3_simple.json").write_text(
            json.dumps(
                {
                    "id": "canonical_simple_1",
                    "ground_truth": [{"add_numbers": {"a": [2], "b": [3]}}],
                }
            )
            + "\n",
            encoding="utf-8",
        )
        runner = FunctionCallingBenchmarkRunner(
            "bfcl-v3-simple", upstream_source_path=bfcl_dir
        )
        assert runner.available_task_ids() == ("canonical_simple_1",)

    def test_upstream_jsonl_dataset_loading_and_verdict_scrubbing(
        self, tmp_path: Path
    ) -> None:
        bfcl_dir = tmp_path / "bfcl"
        (bfcl_dir / "possible_answer").mkdir(parents=True)
        q_row = {
            "id": "simple_upstream_1",
            "question": [[{"role": "user", "content": "Add 2 and 3."}]],
            "function": [
                {
                    "name": "add_numbers",
                    "description": "Add two integers.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "a": {"type": "integer"},
                            "b": {"type": "integer"},
                        },
                        "required": ["a", "b"],
                    },
                }
            ],
        }
        pa_row = {
            "id": "simple_upstream_1",
            "ground_truth": [{"add_numbers": {"a": [2], "b": [3]}}],
        }
        (bfcl_dir / "BFCL_v3_simple.json").write_text(
            json.dumps(q_row) + "\n", encoding="utf-8"
        )
        (bfcl_dir / "possible_answer" / "BFCL_v3_simple.json").write_text(
            json.dumps(pa_row) + "\n", encoding="utf-8"
        )

        runner = FunctionCallingBenchmarkRunner(
            "bfcl-v3-simple", upstream_source_path=bfcl_dir
        )
        assert runner.source_mode == "upstream_checkout"
        assert runner.available_task_ids() == ("simple_upstream_1",)

        verdict = build_trusted_verdict(
            grader_kind="bfcl_ast",
            benchmark_id="bfcl-v3-simple",
            upstream_revision="test",
            task_id="simple_upstream_1",
            passed=True,
            details={
                "matched_count": 1,
                "expected_calls": [{"secret": True}],
                "gold_patch": "SECRET",
            },
            extra_fields={"actions_matched": True},
        )
        assert verdict["details"] == {"matched_count": 1}
        assert verdict["actions_matched"] is True

        with pytest.raises(BenchError, match="disallowed verdict extra_field"):
            build_trusted_verdict(
                grader_kind="bfcl_ast",
                benchmark_id="bfcl-v3-simple",
                upstream_revision="test",
                task_id="simple_upstream_1",
                passed=True,
                extra_fields={"gold_patch": "SECRET"},
            )

    def test_resolve_pinned_benchmark_dir_fails_closed_on_http_404(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        url = "https://github.com/org/repo/archive/" + ("a" * 40) + ".tar.gz"
        sha = "b" * 64

        def _fake_open(_url: str, *, timeout: int = 30):
            raise urllib.error.HTTPError(url, 404, "Not Found", hdrs=None, fp=None)

        monkeypatch.setattr(
            "fi.alk.bench.runner_protocol._open_pinned_https_url", _fake_open
        )
        with pytest.raises(BenchError, match="HTTP 404"):
            resolve_pinned_benchmark_dir(
                "bfcl-v3-simple",
                "ALK_BFCL_PATH_UNSET_TEST",
                pinned_archive_url=url,
                expected_sha256=sha,
                cache_dir=tmp_path / "cache",
            )
