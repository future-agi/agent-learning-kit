"""Unit tests for Runner 3: Reasoning Core, GSM8K, MATH-500, HumanEval+, MBPP+."""

from __future__ import annotations

import json
import tarfile
from pathlib import Path

import pytest

from fi.alk.bench._errors import BenchError
from fi.alk.bench.runner_protocol import (
    RUNNER_KIND_VERIFIABLE_REASONING,
    VERDICT_SCHEMA_VERSION,
    WORLD_RUNTIME_VERIFIABLE_REASONING,
    BenchmarkEpisode,
    BenchmarkRunnerProtocol,
    create_benchmark_runner,
    get_benchmark_runner_class,
    get_world_runner_class,
)
from fi.alk.bench.runners.verifiable_reasoning import (
    SUPPORTED_VERIFIABLE_REASONING_BENCHMARKS,
    VerifiableReasoningBenchmarkRunner,
    extract_boxed_answer,
    extract_gsm8k_answer,
    grade_code_sandbox_task,
    grade_gsm8k_task,
    grade_math_500_task,
    grade_symbolic_reasoning_task,
    normalize_numeric_value,
    run_python_code_tests_isolated,
)
from fi.alk.bench.tau_world_sealing import _write_reproducible_tar_gz


class TestReasoningCoreSymbolicVerifiers:
    def test_propositional_sat_and_entailment(self) -> None:
        sat_spec = {
            "type": "propositional_logic",
            "subtype": "sat_assignment",
            "formulas": ["A -> B", "B -> C", "A AND C"],
        }
        ok = grade_symbolic_reasoning_task(sat_spec, "A=True, B=True, C=True")
        assert ok["passed"] is True
        bad = grade_symbolic_reasoning_task(sat_spec, "A=True, B=False, C=True")
        assert bad["passed"] is False

        ent_spec = {
            "type": "propositional_logic",
            "subtype": "entailment",
            "premises": ["P -> Q", "Q -> R", "NOT R"],
            "conclusion": "NOT P",
        }
        assert grade_symbolic_reasoning_task(ent_spec, "entailed")["passed"] is True
        assert (
            grade_symbolic_reasoning_task(ent_spec, "not_entailed")["passed"] is False
        )

    def test_strips_blocks_world_planning_verifier(self) -> None:
        spec = {
            "type": "strips_plan",
            "initial_state": ["on(b,a)", "on_table(a)", "clear(b)", "hand_empty"],
            "goal_state": ["on(a,b)", "on_table(b)"],
            "max_steps": 5,
        }
        good = grade_symbolic_reasoning_task(
            spec, "unstack(b,a), putdown(b), pickup(a), stack(a,b)"
        )
        assert good["passed"] is True

        # Violates precondition (picking up covered block a)
        bad_pre = grade_symbolic_reasoning_task(spec, "pickup(a), stack(a,b)")
        assert bad_pre["passed"] is False
        assert "precondition" in bad_pre["reason"]

        # Valid steps but goal not reached
        incomplete = grade_symbolic_reasoning_task(spec, "unstack(b,a), putdown(b)")
        assert incomplete["passed"] is False

    def test_cfg_derivation_and_membership(self) -> None:
        deriv_spec = {
            "type": "cfg",
            "subtype": "derivation",
            "start": "S",
            "productions": {"S": ["aSb", "ab"]},
            "target": "aabb",
        }
        assert (
            grade_symbolic_reasoning_task(deriv_spec, "S => aSb => aabb")["passed"]
            is True
        )
        assert grade_symbolic_reasoning_task(deriv_spec, "S => aabb")["passed"] is False

        mem_spec = {
            "type": "cfg",
            "subtype": "membership",
            "start": "S",
            "productions": {"S": ["aSb", "ab"]},
            "candidate": "aaabbb",
        }
        assert grade_symbolic_reasoning_task(mem_spec, "yes")["passed"] is True
        assert grade_symbolic_reasoning_task(mem_spec, "no")["passed"] is False

    def test_graph_shortest_path_and_modular_arithmetic(self) -> None:
        graph_spec = {
            "type": "graph_path",
            "start": "A",
            "target": "D",
            "graph": {
                "A": {"B": 1, "C": 5},
                "B": {"C": 1, "D": 6},
                "C": {"D": 1},
                "D": {},
            },
        }
        assert (
            grade_symbolic_reasoning_task(graph_spec, "A -> B -> C -> D")["passed"]
            is True
        )
        # Suboptimal valid path (cost 6 vs optimal 3)
        assert (
            grade_symbolic_reasoning_task(graph_spec, "A -> C -> D")["passed"] is False
        )
        # Non-existent edge
        assert grade_symbolic_reasoning_task(graph_spec, "A -> D")["passed"] is False

        mod_spec = {
            "type": "modular_arithmetic",
            "min_value": 1,
            "max_value": 105,
            "congruences": [
                {"mod": 3, "rem": 2},
                {"mod": 5, "rem": 3},
                {"mod": 7, "rem": 2},
            ],
        }
        assert grade_symbolic_reasoning_task(mod_spec, "23")["passed"] is True
        assert grade_symbolic_reasoning_task(mod_spec, "24")["passed"] is False


class TestGsm8kAndMath500Graders:
    def test_gsm8k_extraction_and_canonical_numeric_equivalence(self) -> None:
        assert extract_gsm8k_answer("Step 1... #### $1,250.00") == "$1,250.00"
        assert normalize_numeric_value("$1,250.00") == normalize_numeric_value("1250")
        assert normalize_numeric_value("-3/4") == normalize_numeric_value("-0.75")

        assert grade_gsm8k_task("18", "Working...\n#### $18.00")["passed"] is True
        assert grade_gsm8k_task("18", "#### 19")["passed"] is False
        assert grade_gsm8k_task("0.75", "3/4")["passed"] is True

        # DoS guard: huge scientific exponent must return graded False instantly!
        dos_res = grade_gsm8k_task("18", "#### 1e999999999")
        assert dos_res["passed"] is False
        assert dos_res["grading_status"] == "graded"

        # Empty expected answer fails closed (ungraded)
        empty_res = grade_gsm8k_task("", "#### 18")
        assert empty_res["passed"] is False
        assert empty_res["grading_status"] == "ungraded"

    def test_math500_nested_boxed_and_symbolic_equivalence(self) -> None:
        text = r"First try \boxed{0}, wait actually \boxed{\frac{\sqrt{2}}{2}}."
        assert extract_boxed_answer(text) == r"\frac{\sqrt{2}}{2}"

        # Radical equivalence: sqrt(2)/2 == 1/sqrt(2)
        assert (
            grade_math_500_task(
                r"\frac{\sqrt{2}}{2}", r"Thus \boxed{\frac{1}{\sqrt{2}}}"
            )["passed"]
            is True
        )

        # Fraction / decimal equivalence
        assert grade_math_500_task(r"\frac{3}{4}", r"\boxed{0.75}")["passed"] is True

        # Pi equivalence
        assert grade_math_500_task(r"25\pi", r"\boxed{25*\pi}")["passed"] is True

        # Comma-separated roots unordered
        assert grade_math_500_task("2, 5", r"\boxed{5, 2}")["passed"] is True

        # Algebraic polynomial equivalence via safe AST probing
        assert (
            grade_math_500_task("x^2 - 1", r"\boxed{(x - 1)(x + 1)}")["passed"] is True
        )

        # Wrong value & unsafe expression rejection
        assert grade_math_500_task("720", r"\boxed{540}")["passed"] is False
        assert (
            grade_math_500_task("1", r"\boxed{__import__('os').system('id')}")["passed"]
            is False
        )

        # DoS guard: nested exponentiation must return graded False instantly!
        nested_pow_dos = grade_math_500_task("1", r"\boxed{((2^{64})^{64})^{64}}")
        assert nested_pow_dos["passed"] is False
        assert nested_pow_dos["grading_status"] == "graded"

        # Empty expected answer fails closed
        empty_math = grade_math_500_task("", r"\boxed{1}")
        assert empty_math["passed"] is False
        assert empty_math["grading_status"] == "ungraded"


class TestCodeSandboxExecution:
    def test_isolated_subprocess_pass_fail_syntax_and_timeout(self) -> None:
        held_out = (
            "def check(candidate):\n"
            "    assert candidate(2, 3) == 5\n"
            "    assert candidate(-1, 4) == 3\n"
        )
        good_code = "def add(a, b):\n    return a + b\n"
        pass_res = grade_code_sandbox_task(
            good_code, held_out, entry_point="add", timeout_seconds=5.0
        )
        assert pass_res["passed"] is True
        assert pass_res["timed_out"] is False

        bad_code = "def add(a, b):\n    return a - b\n"
        fail_res = grade_code_sandbox_task(
            bad_code, held_out, entry_point="add", timeout_seconds=5.0
        )
        assert fail_res["passed"] is False
        assert fail_res["status"] == "assertion_failed"
        # Ensure held-out test line is not leaked in reason
        assert "candidate(-1, 4)" not in fail_res["reason"]

        syn_res = grade_code_sandbox_task(
            "def add(a, b)\n    return a + b", held_out, entry_point="add"
        )
        assert syn_res["passed"] is False
        assert syn_res["status"] == "syntax_error"

        loop_code = "def add(a, b):\n    while True:\n        pass\n"
        to_res = run_python_code_tests_isolated(
            loop_code, held_out, entry_point="add", timeout_seconds=0.8
        )
        assert to_res["passed"] is False
        assert to_res["timed_out"] is True
        assert to_res["status"] == "timeout"

    def test_sandbox_blocks_sys_exit_sol_ns_tamper_and_empty_tests(self) -> None:
        held_out = (
            "def check(candidate):\n"
            "    assert candidate(2, 3) == 5\n"
            "    assert candidate(10, 20) == 30\n"
        )

        # Exploit 1: sys.exit(0) must NEVER forge a pass!
        sys_exit_exploit = "import sys\nsys.exit(0)\ndef add(a, b): return 0\n"
        res_exit = grade_code_sandbox_task(
            sys_exit_exploit, held_out, entry_point="add", timeout_seconds=5.0
        )
        assert res_exit["passed"] is False

        # Exploit 2: direct raise SystemExit(0) must NEVER forge a pass!
        sysexit_raise = "raise SystemExit(0)\n"
        res_raise = grade_code_sandbox_task(
            sysexit_raise, held_out, entry_point="add", timeout_seconds=5.0
        )
        assert res_raise["passed"] is False

        # Exploit 3: sol_ns tampering (defining fake check() or mutating globals) must fail!
        tamper_code = (
            "def check(candidate):\n    return None\ndef add(a, b):\n    return -999\n"
        )
        res_tamper = grade_code_sandbox_task(
            tamper_code, held_out, entry_point="add", timeout_seconds=5.0
        )
        assert res_tamper["passed"] is False

        # Exploit 4: attempting to import fi.alk.bench to inspect bundled tests must fail!
        import_exploit = (
            "import fi.alk.bench.runners.verifiable_reasoning as vr\n"
            "def add(a, b): return a + b\n"
        )
        res_import = grade_code_sandbox_task(
            import_exploit, held_out, entry_point="add", timeout_seconds=5.0
        )
        assert res_import["passed"] is False

        # Exploit 5: sys._getframe(1).f_locals token-stealing exploit must FAIL!
        frame_exploit = (
            "import sys\n"
            "def add(a, b):\n"
            "    f = sys._getframe(1)\n"
            "    return f.f_locals\n"
        )
        res_frame = grade_code_sandbox_task(
            frame_exploit, held_out, entry_point="add", timeout_seconds=5.0
        )
        assert res_frame["passed"] is False

        # Exploit 6: FakeEq object with custom __eq__ returning True must FAIL!
        fake_eq_exploit = (
            "class FakeEq:\n"
            "    def __eq__(self, other):\n"
            "        return True\n"
            "def add(a, b):\n"
            "    return FakeEq()\n"
        )
        res_fake_eq = grade_code_sandbox_task(
            fake_eq_exploit, held_out, entry_point="add", timeout_seconds=5.0
        )
        assert res_fake_eq["passed"] is False

        # Exploit 7: posix._exit(0) premature exit exploit must FAIL!
        posix_exit_exploit = "import posix\ndef add(a, b):\n    posix._exit(0)\n"
        res_posix_exit = grade_code_sandbox_task(
            posix_exit_exploit, held_out, entry_point="add", timeout_seconds=5.0
        )
        assert res_posix_exit["passed"] is False

        # Exploit 8: _posixsubprocess.fork_exec & subprocess._fork_exec must FAIL with zero host leak!
        posix_subproc_exploit = (
            "import _posixsubprocess\n"
            "def add(a, b):\n"
            "    _posixsubprocess.fork_exec([b'/bin/cat', b'/etc/hosts'], [b'/bin/cat'], True, (), None, None, -1, -1, -1, -1, -1, -1, -1, -1, False, False, 0, None, None, None, -1, None, False)\n"
            "    return a + b\n"
        )
        res_posix_sub = grade_code_sandbox_task(
            posix_subproc_exploit, held_out, entry_point="add", timeout_seconds=5.0
        )
        assert res_posix_sub["passed"] is False

        subproc_internal_exploit = (
            "import subprocess\ndef add(a, b):\n    return subprocess._fork_exec\n"
        )
        res_sub_int = grade_code_sandbox_task(
            subproc_internal_exploit, held_out, entry_point="add", timeout_seconds=5.0
        )
        assert res_sub_int["passed"] is False

        # Also verify run_sample_check blocks _posixsubprocess with zero host file leak!
        vr_runner = VerifiableReasoningBenchmarkRunner("humaneval-plus")
        vr_runner.reset("HumanEval/10")
        sample_escape = vr_runner.call_tool(
            "run_sample_check",
            {
                "code": (
                    "import _posixsubprocess\n"
                    "def is_palindrome(string: str) -> bool:\n"
                    "    return string == string[::-1]\n"
                )
            },
        )
        assert sample_escape["error"] is True
        sample_payload = json.loads(sample_escape["result"])
        assert sample_payload["sample_passed"] is False
        assert "localhost" not in sample_payload.get("stdout", "")

        # Empty held-out test suite must FAIL CLOSED (ungraded, errored=False)
        empty_tests = grade_code_sandbox_task(
            "def add(a, b): return a + b\n", "   ", entry_point="add"
        )
        assert empty_tests["passed"] is False
        assert empty_tests["errored"] is False
        assert empty_tests["grading_status"] == "ungraded"


class TestVerifiableReasoningRunnerAndSealing:
    @pytest.mark.parametrize(
        "benchmark_id", sorted(SUPPORTED_VERIFIABLE_REASONING_BENCHMARKS)
    )
    def test_protocol_conformance_and_reference_parity(self, benchmark_id: str) -> None:
        runner = create_benchmark_runner(
            RUNNER_KIND_VERIFIABLE_REASONING, benchmark_id=benchmark_id
        )
        assert isinstance(runner, BenchmarkRunnerProtocol)
        assert (
            get_benchmark_runner_class(RUNNER_KIND_VERIFIABLE_REASONING)
            is VerifiableReasoningBenchmarkRunner
        )
        assert (
            get_world_runner_class(WORLD_RUNTIME_VERIFIABLE_REASONING)
            is VerifiableReasoningBenchmarkRunner
        )

        tasks = runner.list_tasks("test")
        assert len(tasks) >= 6
        expected_kf = SUPPORTED_VERIFIABLE_REASONING_BENCHMARKS[benchmark_id][
            "kf_task_id"
        ]
        assert any(t.task_id == expected_kf and t.known_failure for t in tasks)

        ep = runner.open_episode(tasks[0])
        assert isinstance(ep, BenchmarkEpisode)
        assert ep.get_prompt()
        assert ep.list_tools()
        assert runner.turns_used == 0
        expected_max_turns = {
            "reasoning-core-symbolic": 4,
            "gsm8k": 4,
            "math-500": 4,
            "humaneval-plus": 8,
            "mbpp-plus": 8,
        }[benchmark_id]
        assert runner.max_turns == expected_max_turns
        with pytest.raises(BenchError, match="already active"):
            runner.open_episode(tasks[1])
        with pytest.raises(
            BenchError, match="cannot reset runner while an episode is active"
        ):
            runner.reset(tasks[1].task_id)
        ep.close()

        parity = runner.run_reference_parity()
        assert parity["matched"] == parity["total"]
        assert parity["mismatch"] is None
        assert parity["known_failures"] == 1
        assert parity["known_failure_matched"] is True
        assert parity["source_digest"] == parity["fixture_digest"]
        assert parity["source_digest"].startswith("sha256:")

    def test_code_sample_check_and_strict_verifier_isolation(
        self, tmp_path: Path
    ) -> None:
        runner = VerifiableReasoningBenchmarkRunner("humaneval-plus")
        state = runner.reset("HumanEval/10")
        assert "held_out_tests" not in state
        assert "gold_code" not in state
        assert "known_failure" not in state
        assert "public_examples" in state

        # run_sample_check executes public test ONLY
        sample = runner.call_tool(
            "run_sample_check",
            {
                "code": "def is_palindrome(string: str) -> bool:\n    return string == string[::-1]\n"
            },
        )
        assert sample["error"] is False
        assert json.loads(sample["result"])["sample_passed"] is True

        env_files, suite_files = runner.build_sealed_world_files()
        env_tar = tmp_path / "environment_release.tar.gz"
        suite_tar = tmp_path / "suite_release.tar.gz"
        _write_reproducible_tar_gz(env_tar, env_files)
        _write_reproducible_tar_gz(suite_tar, suite_files)

        # Held-out tests, gold code, actual held-out assertion strings, and known_failure MUST NOT exist in environment_release.tar.gz
        with tarfile.open(env_tar, "r:*") as tf:
            for member in tf.getmembers():
                if member.isfile():
                    raw = tf.extractfile(member)
                    assert raw is not None
                    body = raw.read().decode("utf-8")
                    assert "held_out_tests" not in body
                    assert "gold_code" not in body
                    assert "known_failure" not in body
                    assert "candidate('abba')" not in body

        agent_only = VerifiableReasoningBenchmarkRunner.from_sealed_release(
            env_tar, load_verifier=False
        )
        try:
            agent_only.reset("HumanEval/10")
            agent_only.call_tool(
                "submit_code",
                {
                    "code": "def is_palindrome(string: str) -> bool:\n    return string == string[::-1]\n"
                },
            )
            with pytest.raises(BenchError, match="held-out verifier ground truth"):
                agent_only.grade_trial("HumanEval/10")
        finally:
            agent_only.close()

        full = VerifiableReasoningBenchmarkRunner.from_sealed_release(
            env_tar, suite_archive=suite_tar, load_verifier=True
        )
        try:
            full.reset("HumanEval/10")
            full.call_tool(
                "submit_code",
                {
                    "code": "def is_palindrome(string: str) -> bool:\n    return string == string[::-1]\n"
                },
            )
            artifacts = full.finalize()
            verdict = full.grade_trial(artifacts)
            assert verdict["schema_version"] == VERDICT_SCHEMA_VERSION
            assert verdict["passed"] is True
            assert verdict["reward"] == 1.0

            with pytest.raises(BenchError, match="task_id mismatch"):
                full.grade_trial(artifacts, {"task_id": "HumanEval/0"})
        finally:
            full.close()

    def test_upstream_gsm8k_jsonl_loader_and_empty_dir_fail_closed(
        self, tmp_path: Path
    ) -> None:
        empty_dir = tmp_path / "empty_gsm8k"
        empty_dir.mkdir()
        with pytest.raises(BenchError, match="zero valid tasks"):
            VerifiableReasoningBenchmarkRunner("gsm8k", upstream_source_path=empty_dir)

        ds = tmp_path / "gsm8k_test.jsonl"
        ds.write_text(
            json.dumps(
                {
                    "id": "gsm8k-up-1",
                    "question": "What is 6 * 7?",
                    "answer": "6 * 7 = 42\n#### 42",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        runner = VerifiableReasoningBenchmarkRunner("gsm8k", upstream_source_path=ds)
        assert runner.source_mode == "upstream_checkout"
        digest_before = runner.source_digest
        runner.reset("gsm8k-up-1")
        runner.call_tool("submit_answer", {"answer": "#### 42"})
        verdict = runner.grade_trial("gsm8k-up-1")
        assert verdict["passed"] is True

        # Mutating expected answer must change full-content source_digest
        ds.write_text(
            json.dumps(
                {
                    "id": "gsm8k-up-1",
                    "question": "What is 6 * 7?",
                    "answer": "6 * 7 = 43\n#### 43",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        runner_mutated = VerifiableReasoningBenchmarkRunner(
            "gsm8k", upstream_source_path=ds
        )
        assert runner_mutated.source_digest != digest_before
