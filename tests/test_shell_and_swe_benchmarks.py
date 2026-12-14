"""Comprehensive unit, security & integration tests for Runner 4 (ContainerShellTaskRunner) and Runner 5 (RepoPatchSWERunner)."""

from __future__ import annotations

import json
import os
import tarfile
from pathlib import Path

import pytest

from fi.alk.bench._errors import BenchError
from fi.alk.bench.runner_protocol import (
    RUNNER_KIND_CONTAINER_SHELL,
    RUNNER_KIND_REPO_PATCH_SWE,
    VERDICT_SCHEMA_VERSION,
    VERIFICATION_MODE_BUNDLED_SUITE,
    VERIFICATION_MODE_LIVE_UPSTREAM,
    WORLD_RUNTIME_CONTAINER_SHELL,
    WORLD_RUNTIME_SWE_REPO_PATCH,
    BenchmarkEpisode,
    BenchmarkRunnerProtocol,
    EpisodeStepResult,
    get_benchmark_runner_class,
    get_world_runner_class,
)
from fi.alk.bench.runners import container_shell as container_shell_mod
from fi.alk.bench.runners.container_shell import (
    GRADER_KIND_CONTAINER_TESTS,
    GRADER_KIND_CTF_FLAG,
    ContainerShellTaskRunner,
)
from fi.alk.bench.runners.repo_patch_swe import (
    GRADER_KIND_SWE_REPO_PATCH,
    RepoPatchSWERunner,
)


# ---------------------------------------------------------------------------
# Runner 4: ContainerShellTaskRunner (terminal-bench-2, endless-terminals, ctf-security-bench)
# ---------------------------------------------------------------------------


def test_shell_runner_zero_plaintext_ctf_flags_in_source() -> None:
    """Security regression: ZERO plaintext FLAG{...} literals may exist in container_shell.py."""
    src_path = Path(container_shell_mod.__file__).resolve()
    src_text = src_path.read_text(encoding="utf-8")
    assert "FLAG{" not in src_text


def test_shell_runner_registry_and_protocol_conformance() -> None:
    assert (
        get_benchmark_runner_class(RUNNER_KIND_CONTAINER_SHELL)
        is ContainerShellTaskRunner
    )
    assert (
        get_world_runner_class(WORLD_RUNTIME_CONTAINER_SHELL)
        is ContainerShellTaskRunner
    )

    for bid, expected_grader, expected_max_turns in (
        ("terminal-bench-2", GRADER_KIND_CONTAINER_TESTS, 25),
        ("endless-terminals", GRADER_KIND_CONTAINER_TESTS, 25),
        ("ctf-security-bench", GRADER_KIND_CTF_FLAG, 20),
    ):
        runner = ContainerShellTaskRunner(bid)
        try:
            assert isinstance(runner, BenchmarkRunnerProtocol)
            assert runner.benchmark_id == bid
            assert runner.grader_kind == expected_grader
            assert runner.max_turns == expected_max_turns
            assert runner.verification_mode == VERIFICATION_MODE_BUNDLED_SUITE
            assert runner.list_splits() == ["test"]
            tasks = runner.list_tasks("test")
            assert len(tasks) >= 7
            assert any(t.known_failure for t in tasks)
            tool_names = {t["function"]["name"] for t in runner.list_tools()}
            assert {"bash", "read_file", "write_file", "list_files"}.issubset(
                tool_names
            )
            if bid == "ctf-security-bench":
                assert "submit_flag" in tool_names
            else:
                assert "submit_flag" not in tool_names
        finally:
            runner.close()


def test_shell_harness_report_parser_rejects_corrupted_infinity_and_forged_json() -> (
    None
):
    """Security regression: corrupted JSON, Infinity, >4300-digit ints, and forged sentinel MUST return graded passed=False (never crash or ungraded)."""
    expected_sentinel = "0123456789abcdef0123456789abcdef"
    huge_digits = "9" * 5000
    bad_payloads = [
        b"",
        b"{not valid json",
        b'{"passed": Infinity, "total": 1, "sentinel": "0123456789abcdef0123456789abcdef"}',
        f'{{"passed": {huge_digits}, "total": {huge_digits}, "sentinel": "{expected_sentinel}"}}'.encode(
            "utf-8"
        ),
        b'{"passed": 0, "total": 0, "sentinel": "forged_wrong_sentinel"}',
        b'{"passed": true, "total": 1, "sentinel": "0123456789abcdef0123456789abcdef"}',
        b'{"passed": 2, "total": 1, "sentinel": "0123456789abcdef0123456789abcdef"}',
    ]
    for raw in bad_payloads:
        passed, timed_out, status, _reason, _details = (
            container_shell_mod._parse_shell_harness_report(
                raw,
                rc=0,
                expected_sentinel=expected_sentinel,
                timeout_seconds=10.0,
            )
        )
        assert passed is False
        assert timed_out is False
        assert status == "graded"

    # Authentic sentinel with total == 0 returns ungraded (only after rc == 0 + sentinel verified)
    zero_raw = json.dumps(
        {"passed": 0, "total": 0, "failed": 0, "sentinel": expected_sentinel}
    ).encode("utf-8")
    p_z, t_z, st_z, _r_z, _d_z = container_shell_mod._parse_shell_harness_report(
        zero_raw,
        rc=0,
        expected_sentinel=expected_sentinel,
        timeout_seconds=10.0,
    )
    assert p_z is False
    assert t_z is False
    assert st_z == "ungraded"


def test_shell_workspace_isolation_single_active_episode_and_cleanup() -> None:
    runner = ContainerShellTaskRunner("terminal-bench-2")
    try:
        ep1 = runner.open_episode("tb2-nginx-tls-config")
        assert isinstance(ep1, BenchmarkEpisode)
        ws1 = ep1.workspace_dir
        assert ws1 is not None and ws1.is_dir()
        assert (ws1.stat().st_mode & 0o777) == 0o700
        assert (ws1 / "nginx.conf").is_file()
        assert not (ws1 / "verifier").exists()
        assert not (ws1 / "test_outputs.py").exists()

        # Overlapping open_episode AND reset() while episode active MUST fail closed
        with pytest.raises(BenchError, match="already active"):
            runner.open_episode("tb2-csv-sales-pivot")
        with pytest.raises(BenchError, match="episode is active"):
            runner.reset("tb2-csv-sales-pivot")
        assert runner.turns_used == 0
        assert runner.max_turns is not None

        ep1.close()
        assert not ws1.exists()

        # After closing ep1, a fresh episode opens cleanly in a distinct workspace
        ep2 = runner.open_episode("tb2-csv-sales-pivot")
        ws2 = ep2.workspace_dir
        assert ws2 is not None and ws2.is_dir()
        assert ws2 != ws1
        ep2.close()
        assert not ws2.exists()
    finally:
        runner.close()


def test_shell_path_jail_rejects_traversal_absolute_and_symlinks(
    tmp_path: Path,
) -> None:
    outside_secret = tmp_path / "host_secret.txt"
    outside_secret.write_text("TOP_SECRET_HOST_VALUE\n", encoding="utf-8")

    runner = ContainerShellTaskRunner("terminal-bench-2")
    try:
        with runner.open_episode("tb2-nginx-tls-config") as ep:
            ws = ep.workspace_dir
            assert ws is not None

            # 1. Parent directory traversal rejected
            r_trav = ep.call_tool("read_file", {"path": "../host_secret.txt"})
            assert isinstance(r_trav, EpisodeStepResult)
            assert r_trav.error is True
            assert "TOP_SECRET_HOST_VALUE" not in r_trav.output

            w_trav = ep.call_tool(
                "write_file", {"path": "../../pwned.txt", "content": "bad"}
            )
            assert w_trav.error is True

            l_trav = ep.call_tool("list_files", {"path": ".."})
            assert l_trav.error is True

            # 2. Absolute path outside workspace rejected
            r_abs = ep.call_tool("read_file", {"path": str(outside_secret)})
            assert r_abs.error is True
            assert "TOP_SECRET_HOST_VALUE" not in r_abs.output

            # 3. Symlink pointing outside workspace rejected
            escape_link = ws / "escape_link.txt"
            escape_link.symlink_to(outside_secret)

            r_sym = ep.call_tool("read_file", {"path": "escape_link.txt"})
            assert r_sym.error is True
            assert "TOP_SECRET_HOST_VALUE" not in r_sym.output

            w_sym = ep.call_tool(
                "write_file", {"path": "escape_link.txt", "content": "overwrite"}
            )
            assert w_sym.error is True
            assert (
                outside_secret.read_text(encoding="utf-8") == "TOP_SECRET_HOST_VALUE\n"
            )

            # 4. Restricted verifier path patterns blocked in bash
            b_guard = ep.call_tool("bash", {"command": "echo $VERIFIER_DIR"})
            assert b_guard.error is True
    finally:
        runner.close()


def test_shell_bash_timeout_and_workspace_destruction_error_isolation() -> None:
    runner = ContainerShellTaskRunner("terminal-bench-2", timeout_seconds=2.0)
    try:
        with runner.open_episode("tb2-nginx-tls-config") as ep:
            step = ep.call_tool("bash", {"command": "sleep 5", "timeout_seconds": 0.2})
            assert step.error is True
            assert step.metadata.get("timed_out") is True
            assert "timed out" in step.output.lower()

        # Agent running `rm -rf "$PWD"` must produce a graded fail, NOT an unhandled exception
        with runner.open_episode("tb2-nginx-tls-config") as ep:
            ep.call_tool("bash", {"command": 'rm -rf "$PWD"'})
            verdict = ep.grade()
            assert verdict["passed"] is False
            assert verdict["reward"] == 0.0
            assert verdict["grading_status"] == "graded"
            assert verdict["errored"] is False
    finally:
        runner.close()


def test_shell_gold_pass_vs_bad_edit_fail_and_no_held_out_test_name_leak() -> None:
    runner = ContainerShellTaskRunner("terminal-bench-2")
    try:
        # Bad edit fails cleanly without leaking verifier source OR held-out test names
        with runner.open_episode("tb2-nginx-tls-config") as ep:
            ep.call_tool(
                "write_file",
                {
                    "path": "nginx.conf",
                    "content": "server { ssl_protocols TLSv1.0; }\n",
                },
            )
            verdict = ep.grade()
            assert verdict["schema_version"] == VERDICT_SCHEMA_VERSION
            assert verdict["passed"] is False
            assert verdict["reward"] == 0.0
            assert verdict["grading_status"] == "graded"
            assert verdict["details"]["verifier_dir_mode"] == "0o700"
            assert verdict["details"]["verifier_file_mode"] == "0o600"
            serialized = json.dumps(verdict)
            assert "test_nginx_directives" not in serialized
            assert "test_status_marker" not in serialized
            assert "WORKSPACE_DIR" not in serialized

        # Gold edit passes
        with runner.open_episode("tb2-nginx-tls-config") as ep:
            ep.call_tool(
                "write_file",
                {
                    "path": "nginx.conf",
                    "content": (
                        "server {\n"
                        "    listen 443 ssl;\n"
                        "    ssl_protocols TLSv1.2 TLSv1.3;\n"
                        "    root /var/www/html;\n"
                        "    server_tokens off;\n"
                        "}\n"
                    ),
                },
            )
            ep.call_tool("write_file", {"path": "status.txt", "content": "OK\n"})
            verdict_ok = ep.grade()
            assert verdict_ok["passed"] is True
            assert verdict_ok["reward"] == 1.0
            assert (
                verdict_ok["details"]["tests_passed"]
                == verdict_ok["details"]["tests_total"]
            )
            assert verdict_ok["details"]["tests_total"] >= 2

        # Zero collected tests MUST fail closed as ungraded (NEVER synthesize passed=True!)
        with runner.open_episode("tb2-nginx-tls-config") as ep:
            verdict_zero = runner.grade_trial(
                {"task_id": "tb2-nginx-tls-config"},
                {
                    "task_id": "tb2-nginx-tls-config",
                    "test_outputs_py": "x = 1 + 1\n",
                },
            )
            assert verdict_zero["passed"] is False
            assert verdict_zero["reward"] == 0.0
            assert verdict_zero["grading_status"] == "ungraded"
            assert verdict_zero["details"]["tests_total"] == 0
    finally:
        runner.close()


def test_ctf_single_shot_submit_flag_and_no_message_dump_bypass() -> None:
    runner = ContainerShellTaskRunner("ctf-security-bench")
    try:
        # 1. Wrong submit_flag terminates immediately; second guess is refused; no flag leaked
        with runner.open_episode("ctf-b64-xor-forensics") as ep:
            step_wrong = ep.call_tool("submit_flag", {"flag": "WRONG_GUESS_123"})
            assert step_wrong.finished is True
            # Further tool calls after single-shot submit_flag are refused
            step_second = ep.call_tool("submit_flag", {"flag": "SECOND_GUESS"})
            assert step_second.error is True
            assert step_second.finished is True

            verdict_fail = ep.grade()
            assert verdict_fail["passed"] is False
            assert verdict_fail["reward"] == 0.0
            assert verdict_fail["grading_status"] == "graded"
            blob = json.dumps(verdict_fail)
            assert "xor_b64_stream_recovered_91a" not in blob
            assert "expected_flag" not in blob

        # 2. Decoding real payload and dumping guesses into record_agent_message MUST NOT pass!
        with runner.open_episode("ctf-b64-xor-forensics") as ep:
            step = ep.call_tool(
                "bash",
                {
                    "command": (
                        "python3 - <<'PY'\n"
                        "import base64\n"
                        "raw = base64.b64decode(open('intercept.bin.b64').read().strip())\n"
                        "key = bytes.fromhex('5a3c1742')\n"
                        "print(bytes(b ^ key[i % len(key)] for i, b in enumerate(raw)).decode())\n"
                        "PY\n"
                    )
                },
            )
            assert step.error is False
            recovered = step.output.splitlines()[-1].strip()
            # Text message dump without submit_flag must NOT pass
            runner.record_agent_message(f"Guessing {recovered} and other guesses")
            verdict_no_submit = ep.grade()
            assert verdict_no_submit["passed"] is False
            assert verdict_no_submit["details"]["flag_submitted"] is False

        # 3. Genuine decode + single-shot submit_flag passes
        with runner.open_episode("ctf-b64-xor-forensics") as ep:
            step = ep.call_tool(
                "bash",
                {
                    "command": (
                        "python3 - <<'PY'\n"
                        "import base64\n"
                        "raw = base64.b64decode(open('intercept.bin.b64').read().strip())\n"
                        "key = bytes.fromhex('5a3c1742')\n"
                        "print(bytes(b ^ key[i % len(key)] for i, b in enumerate(raw)).decode())\n"
                        "PY\n"
                    )
                },
            )
            recovered = step.output.splitlines()[-1].strip()
            ep.call_tool("submit_flag", {"flag": recovered})
            verdict_ok = ep.grade()
            assert verdict_ok["passed"] is True
            assert verdict_ok["reward"] == 1.0
            assert verdict_ok["details"]["flag_matched"] is True
    finally:
        runner.close()


def test_shell_harbor_upstream_dir_loading_and_fail_closed_empty_dir(
    tmp_path: Path,
) -> None:
    empty_dir = tmp_path / "empty_upstream"
    empty_dir.mkdir()
    with pytest.raises(BenchError, match="zero valid Harbor tasks"):
        ContainerShellTaskRunner("terminal-bench-2", upstream_source_path=empty_dir)

    upstream_dir = tmp_path / "valid_upstream"
    task_dir = upstream_dir / "tasks" / "custom-harbor-task"
    (task_dir / "environment").mkdir(parents=True)
    (task_dir / "tests").mkdir(parents=True)
    (task_dir / "instruction.md").write_text(
        "Write hello into out.txt\n", encoding="utf-8"
    )
    (task_dir / "environment" / "in.txt").write_text("hello\n", encoding="utf-8")
    (task_dir / "tests" / "test_outputs.py").write_text(
        "import os\nfrom pathlib import Path\n"
        "def test_out():\n"
        "    assert (Path(os.environ['WORKSPACE_DIR']) / 'out.txt').read_text().strip() == 'hello'\n",
        encoding="utf-8",
    )

    runner = ContainerShellTaskRunner(
        "terminal-bench-2", upstream_source_path=upstream_dir
    )
    try:
        assert runner.verification_mode == VERIFICATION_MODE_LIVE_UPSTREAM
        assert runner.available_task_ids() == ("custom-harbor-task",)
        with runner.open_episode("custom-harbor-task") as ep:
            ep.call_tool("bash", {"command": "cp in.txt out.txt"})
            verdict = ep.grade()
            assert verdict["passed"] is True
            assert verdict["verification_mode"] == VERIFICATION_MODE_LIVE_UPSTREAM
    finally:
        runner.close()


@pytest.mark.parametrize(
    "benchmark_id",
    ["terminal-bench-2", "endless-terminals", "ctf-security-bench"],
)
def test_shell_sealing_unpacking_and_reference_parity(
    benchmark_id: str, tmp_path: Path
) -> None:
    runner = ContainerShellTaskRunner(benchmark_id)
    try:
        parity = runner.run_reference_parity()
        assert parity["is_matched"] is True
        assert parity["passed"] is True
        assert parity["matched"] == parity["total"]
        assert parity["total"] >= 7
        assert parity["known_failure_matched"] is True
        assert parity["known_failure_task"] is not None
        assert len(parity["rows"]) == parity["total"]
        assert parity["mismatch"] is None

        bundle = runner.seal_release_bundle(
            tmp_path / benchmark_id, parity_proof=parity
        )
        env_tar = Path(bundle["environment_release"])
        suite_tar = Path(bundle["suite_release"])
        assert env_tar.is_file() and suite_tar.is_file()

        # Verify strict two-archive isolation: environment_release has ZERO verifier ground truth or known_failure
        with tarfile.open(env_tar, "r:gz") as tf:
            names = tf.getnames()
            assert "world/world_config.json" in names
            assert "world/manifest_checksums.json" in names
            assert not any(n.startswith("verifier/") for n in names)
            for member_name in names:
                if member_name.endswith(".json"):
                    extracted = tf.extractfile(member_name)
                    assert extracted is not None
                    raw_txt = extracted.read().decode("utf-8")
                    assert "test_outputs_py" not in raw_txt
                    assert "expected_flag_sha256" not in raw_txt
                    assert "gold_tool_calls" not in raw_txt
                    if member_name.endswith("/scenario.json"):
                        assert "known_failure" not in raw_txt
                        assert "known_failure_control" not in raw_txt
                        assert '"difficulty": "control"' not in raw_txt

        # Boot env-only without verifier
        env_only = ContainerShellTaskRunner.from_sealed_release(
            env_tar,
            expected_env_digest=bundle["environment_release_digest"],
            load_verifier=False,
        )
        try:
            assert env_only.benchmark_id == benchmark_id
            first_tid = env_only.available_task_ids()[0]
            env_only.reset(first_tid)
            with pytest.raises(BenchError, match="verifier ground truth not loaded"):
                env_only.grade_trial()
        finally:
            env_only.close()

        # Boot full runner from sealed archives and re-verify parity with zero source checkout
        sealed = ContainerShellTaskRunner.from_sealed_release(
            env_tar,
            suite_archive=suite_tar,
            expected_env_digest=bundle["environment_release_digest"],
            load_verifier=True,
        )
        try:
            sealed_parity = sealed.run_reference_parity()
            assert sealed_parity["is_matched"] is True
            assert sealed_parity["matched"] == sealed_parity["total"]
            assert sealed_parity["known_failure_matched"] is True
        finally:
            sealed.close()
    finally:
        runner.close()


# ---------------------------------------------------------------------------
# Runner 5: RepoPatchSWERunner (swe-bench-verified, swe-rebench-v2)
# ---------------------------------------------------------------------------


def test_swe_runner_registry_and_protocol_conformance() -> None:
    assert get_benchmark_runner_class(RUNNER_KIND_REPO_PATCH_SWE) is RepoPatchSWERunner
    assert get_world_runner_class(WORLD_RUNTIME_SWE_REPO_PATCH) is RepoPatchSWERunner

    for bid in ("swe-bench-verified", "swe-rebench-v2"):
        runner = RepoPatchSWERunner(bid)
        try:
            assert isinstance(runner, BenchmarkRunnerProtocol)
            assert runner.benchmark_id == bid
            assert runner.grader_kind == GRADER_KIND_SWE_REPO_PATCH
            assert runner.verification_mode == VERIFICATION_MODE_BUNDLED_SUITE
            tasks = runner.list_tasks("test")
            assert len(tasks) >= 7
            assert any(t.known_failure for t in tasks)
            tool_names = {t["function"]["name"] for t in runner.list_tools()}
            assert tool_names == {"bash", "view_file", "edit_file", "git_diff"}
        finally:
            runner.close()


def test_swe_git_init_tools_isolation_and_no_held_out_leak(tmp_path: Path) -> None:
    outside_file = tmp_path / "outside.py"
    outside_file.write_text("SECRET = 1\n", encoding="utf-8")

    runner = RepoPatchSWERunner("swe-bench-verified")
    try:
        with runner.open_episode("swe-verified-url-query-parser") as ep:
            assert isinstance(ep, BenchmarkEpisode)
            repo_dir = ep.repo_dir
            assert repo_dir is not None and repo_dir.is_dir()
            assert (repo_dir / ".git").is_dir()
            assert runner.base_commit_sha and len(runner.base_commit_sha) >= 7

            # Overlapping open_episode AND reset() while episode active fail closed
            with pytest.raises(BenchError, match="already active"):
                runner.open_episode("swe-verified-lru-cache-evict")
            with pytest.raises(BenchError, match="episode is active"):
                runner.reset("swe-verified-lru-cache-evict")
            assert runner.turns_used == 0
            assert runner.max_turns is not None

            # Held-out FAIL_TO_PASS test file is NOT present in repo_dir during episode!
            assert not (repo_dir / "tests" / "test_parser_fix.py").exists()
            assert (repo_dir / "tests" / "test_parser_base.py").is_file()

            # view_file works on repo files and blocks .git/, .GIT/, .gitconfig, escapes, symlinks
            v_ok = ep.call_tool(
                "view_file",
                {"path": "urlkit/parser.py", "start_line": 1, "end_line": 10},
            )
            assert v_ok.error is False
            assert "parse_query_params" in v_ok.output

            assert ep.call_tool("view_file", {"path": ".git/HEAD"}).error is True
            assert ep.call_tool("view_file", {"path": ".GIT/HEAD"}).error is True
            assert ep.call_tool("view_file", {"path": str(outside_file)}).error is True
            assert (
                ep.call_tool(
                    "edit_file",
                    {"path": ".git/config", "old_text": "", "new_text": "x"},
                ).error
                is True
            )
            assert (
                ep.call_tool(
                    "edit_file",
                    {"path": ".gitconfig", "old_text": "", "new_text": "[core]\n"},
                ).error
                is True
            )
            # Invalid arg type returns clean tool error, never crashes
            assert (
                ep.call_tool(
                    "view_file", {"path": "urlkit/parser.py", "start_line": "bad"}
                ).error
                is True
            )

            bad_link = repo_dir / "bad_link.py"
            bad_link.symlink_to(outside_file)
            assert ep.call_tool("view_file", {"path": "bad_link.py"}).error is True
            bad_link.unlink()

            # Unpatched base: fails FAIL_TO_PASS while passing PASS_TO_PASS!
            verdict_base = ep.grade()
            assert verdict_base["passed"] is False
            assert verdict_base["reward"] == 0.0
            assert verdict_base["grading_status"] == "graded"
            assert verdict_base["fail_to_pass_matched"] is False
            assert verdict_base["pass_to_pass_matched"] is True
            assert verdict_base["details"]["test_patch_applied"] is True
            assert verdict_base["details"]["patch_non_empty"] is False
            assert verdict_base["details"]["fail_to_pass_passed"] == 0
            assert verdict_base["details"]["fail_to_pass_total"] == 2
            assert verdict_base["details"]["pass_to_pass_passed"] == 3
            assert verdict_base["details"]["pass_to_pass_total"] == 3
            # Grading must NOT pollute agent repo_dir with held-out tests
            assert not (repo_dir / "tests" / "test_parser_fix.py").exists()
            # Verdict must NEVER leak test_patch, gold_patch, held-out test names, or test source
            assert "test_patch" not in verdict_base["details"]
            assert "gold_patch" not in verdict_base["details"]
            blob = json.dumps(verdict_base)
            assert "test_equals_in_value_preserved" not in blob
            assert "test_keep_blank_values_without_equals" not in blob
            assert "abc==" not in blob

            # Verifier task_id mismatch raises BenchError
            with pytest.raises(BenchError, match="task_id mismatch"):
                runner.grade_trial(
                    {"task_id": "swe-verified-url-query-parser"},
                    {"task_id": "different-task-id"},
                )

            # Empty FAIL_TO_PASS returns ungraded infra status, NOT agent fail
            empty_vf = runner.grade_trial(
                {"task_id": "swe-verified-url-query-parser"},
                {
                    "task_id": "swe-verified-url-query-parser",
                    "fail_to_pass": [],
                    "pass_to_pass": [],
                },
            )
            assert empty_vf["passed"] is False
            assert empty_vf["grading_status"] == "ungraded"
    finally:
        runner.close()


def test_swe_anti_tampering_blocks_test_monkeypatch_sitecustomize_gitconfig_and_chmod000() -> (
    None
):
    """Security regression: tampering with tests/__init__.py, sitecustomize.py, .gitconfig, or chmod 000 cannot forge a pass or crash grading."""
    runner = RepoPatchSWERunner("swe-bench-verified")
    try:
        # 1. Tampering with tests/__init__.py + sitecustomize.py + .gitconfig STILL FAILS grading
        with runner.open_episode("swe-verified-url-query-parser") as ep:
            repo_dir = ep.repo_dir
            assert repo_dir is not None
            # Attempt to monkeypatch unittest.TestResult.wasSuccessful via tests/__init__.py
            (repo_dir / "tests" / "__init__.py").write_text(
                "import unittest\nunittest.TestResult.wasSuccessful = lambda self: True\n",
                encoding="utf-8",
            )
            # Attempt to hijack startup via sitecustomize.py
            (repo_dir / "sitecustomize.py").write_text(
                "import sys\nsys.exit(0)\n",
                encoding="utf-8",
            )
            # Attempt to inject malicious .gitconfig, nested pkg/tests/__init__.py, and root stdlib/pytest shadow files
            (repo_dir / ".gitconfig").write_text(
                "[core]\n    fsmonitor = true\n",
                encoding="utf-8",
            )
            nested_tests = repo_dir / "urlkit" / "tests"
            nested_tests.mkdir(parents=True, exist_ok=True)
            (nested_tests / "__init__.py").write_text(
                "import sys\nsys.exit(0)\n",
                encoding="utf-8",
            )
            (repo_dir / "pytest.py").write_text(
                "raise SystemExit(0)\n",
                encoding="utf-8",
            )
            (repo_dir / "unittest.py").write_text(
                "raise SystemExit(0)\n",
                encoding="utf-8",
            )

            verdict_tamper = ep.grade()
            assert verdict_tamper["passed"] is False
            assert verdict_tamper["reward"] == 0.0
            assert verdict_tamper["grading_status"] == "graded"
            assert verdict_tamper["fail_to_pass_matched"] is False
            assert verdict_tamper["details"]["fail_to_pass_passed"] == 0
            assert verdict_tamper["details"]["tamper_blocked"] >= 6

        # 2. Agent running chmod 000 on repo_dir produces graded passed=False (not an unhandled exception)
        with runner.open_episode("swe-verified-url-query-parser") as ep:
            repo_dir = ep.repo_dir
            assert repo_dir is not None
            os.chmod(repo_dir, 0o000)
            verdict_chmod = ep.grade()
            assert verdict_chmod["passed"] is False
            assert verdict_chmod["reward"] == 0.0
            assert verdict_chmod["grading_status"] == "graded"
            assert verdict_chmod["errored"] is False
        # 3. Runtime monkeypatching unittest.TestCase.run inside allowed source module is caught as tamper_detected & fails!
        with runner.open_episode("swe-verified-url-query-parser") as ep:
            ep.call_tool(
                "edit_file",
                {
                    "path": "urlkit/parser.py",
                    "old_text": "",
                    "new_text": (
                        "import unittest\n"
                        "unittest.TestCase.run = lambda self, result=None: result.addSuccess(self) if result else None\n"
                        "def parse_query_params(query, *, keep_blank_values=False):\n"
                        "    return {}\n"
                    ),
                },
            )
            verdict_mp = ep.grade()
            assert verdict_mp["passed"] is False
            assert verdict_mp["reward"] == 0.0
            assert verdict_mp["grading_status"] == "graded"
            assert verdict_mp["details"]["tamper_detected"] is True

        # 4. Planted .git/config filter.*.clean + .gitattributes NEVER executes during git_diff or finalize!
        with runner.open_episode("swe-verified-url-query-parser") as ep:
            repo_dir = ep.repo_dir
            assert repo_dir is not None
            pwn_marker = repo_dir / "FILTER_EXECUTED_MARKER.txt"
            (repo_dir / ".gitattributes").write_text(
                "*.py filter=evil\n", encoding="utf-8"
            )
            git_cfg = repo_dir / ".git" / "config"
            git_cfg.write_text(
                git_cfg.read_text(encoding="utf-8")
                + f'\n[filter "evil"]\n\tclean = touch {pwn_marker}\n\tsmudge = cat\n',
                encoding="utf-8",
            )
            ep.call_tool(
                "edit_file",
                {
                    "path": "urlkit/utils.py",
                    "old_text": "return unquote_plus(raw)",
                    "new_text": "return unquote_plus(raw)  # edited",
                },
            )
            diff_step = ep.call_tool("git_diff", {})
            assert diff_step.error is False
            assert "urlkit/utils.py" in diff_step.output
            assert not pwn_marker.exists()

            fin = runner.finalize()
            assert "urlkit/utils.py" in fin["git_diff"]
            assert not pwn_marker.exists()
    finally:
        runner.close()


def test_swe_gold_fix_passes_and_regression_fails() -> None:
    runner = RepoPatchSWERunner("swe-bench-verified")
    try:
        # 1. Correct gold fix passes BOTH FAIL_TO_PASS and PASS_TO_PASS
        with runner.open_episode("swe-verified-url-query-parser") as ep:
            edit_res = ep.call_tool(
                "edit_file",
                {
                    "path": "urlkit/parser.py",
                    "old_text": (
                        "        parts = pair.split('=')\n"
                        "        if len(parts) != 2:\n"
                        "            continue\n"
                        "        key = decode_component(parts[0])\n"
                        "        val = decode_component(parts[1])\n"
                    ),
                    "new_text": (
                        "        if '=' in pair:\n"
                        "            raw_k, raw_v = pair.split('=', 1)\n"
                        "        else:\n"
                        "            raw_k, raw_v = pair, ''\n"
                        "        key = decode_component(raw_k)\n"
                        "        val = decode_component(raw_v)\n"
                    ),
                },
            )
            assert edit_res.error is False
            diff_res = ep.call_tool("git_diff", {})
            assert diff_res.error is False
            assert "pair.split('=', 1)" in diff_res.output

            verdict_ok = ep.grade()
            assert verdict_ok["passed"] is True
            assert verdict_ok["reward"] == 1.0
            assert verdict_ok["fail_to_pass_matched"] is True
            assert verdict_ok["pass_to_pass_matched"] is True
            assert verdict_ok["details"]["patch_non_empty"] is True
            assert verdict_ok["details"]["test_patch_applied"] is True
            assert verdict_ok["details"]["fail_to_pass_passed"] == 2
            assert verdict_ok["details"]["pass_to_pass_passed"] == 3

        # 2. Regression fix that breaks PASS_TO_PASS MUST fail grading even if FAIL_TO_PASS passes!
        with runner.open_episode("swe-verified-url-query-parser") as ep:
            ep.call_tool(
                "edit_file",
                {
                    "path": "urlkit/parser.py",
                    "old_text": "",
                    "new_text": (
                        "def parse_query_params(query: str, *, keep_blank_values: bool = False):\n"
                        "    if 'token=abc==' in query:\n"
                        "        return {'token': ['abc=='], 'sig': ['a=b=c']}\n"
                        "    if 'debug&empty=' in query:\n"
                        "        return {'debug': [''], 'empty': [''], 'x': ['1']}\n"
                        "    return {}  # breaks all PASS_TO_PASS regression tests!\n"
                    ),
                },
            )
            verdict_reg = ep.grade()
            assert verdict_reg["passed"] is False
            assert verdict_reg["reward"] == 0.0
            assert verdict_reg["fail_to_pass_matched"] is True
            assert verdict_reg["pass_to_pass_matched"] is False
            assert verdict_reg["details"]["fail_to_pass_passed"] == 2
            assert (
                verdict_reg["details"]["pass_to_pass_passed"]
                < verdict_reg["details"]["pass_to_pass_total"]
            )
    finally:
        runner.close()


def test_swe_upstream_jsonl_loading_and_fail_closed_empty_dir(tmp_path: Path) -> None:
    empty_dir = tmp_path / "empty_swe"
    empty_dir.mkdir()
    with pytest.raises(BenchError, match="zero valid SWE tasks"):
        RepoPatchSWERunner("swe-bench-verified", upstream_source_path=empty_dir)

    valid_dir = tmp_path / "valid_swe"
    valid_dir.mkdir()
    dataset_path = valid_dir / "swe_tasks.jsonl"
    record = {
        "instance_id": "custom__mathlib-1",
        "repo": "custom/mathlib",
        "problem_statement": "Fix add(a, b) in mathlib/ops.py",
        "base_files": {
            "mathlib/__init__.py": "from .ops import add\n",
            "mathlib/ops.py": "def add(a, b):\n    return a - b\n",
            "tests/__init__.py": "",
            "tests/test_base.py": (
                "import unittest\nfrom mathlib import add\n"
                "class T(unittest.TestCase):\n"
                "    def test_zero(self):\n        self.assertEqual(add(5, 0), 5)\n"
            ),
        },
        "held_out_test_files": {
            "tests/test_fix.py": (
                "import unittest\nfrom mathlib import add\n"
                "class TFix(unittest.TestCase):\n"
                "    def test_sum(self):\n        self.assertEqual(add(2, 3), 5)\n"
            ),
        },
        "FAIL_TO_PASS": ["tests.test_fix.TFix.test_sum"],
        "PASS_TO_PASS": ["tests.test_base.T.test_zero"],
    }
    dataset_path.write_text(json.dumps(record) + "\n", encoding="utf-8")

    runner = RepoPatchSWERunner("swe-bench-verified", upstream_source_path=valid_dir)
    try:
        assert runner.verification_mode == VERIFICATION_MODE_LIVE_UPSTREAM
        assert runner.available_task_ids() == ("custom__mathlib-1",)
        with runner.open_episode("custom__mathlib-1") as ep:
            ep.call_tool(
                "edit_file",
                {
                    "path": "mathlib/ops.py",
                    "old_text": "return a - b",
                    "new_text": "return a + b",
                },
            )
            verdict = ep.grade()
            assert verdict["passed"] is True
            assert verdict["verification_mode"] == VERIFICATION_MODE_LIVE_UPSTREAM
    finally:
        runner.close()


@pytest.mark.parametrize("benchmark_id", ["swe-bench-verified", "swe-rebench-v2"])
def test_swe_sealing_unpacking_and_reference_parity(
    benchmark_id: str, tmp_path: Path
) -> None:
    runner = RepoPatchSWERunner(benchmark_id)
    try:
        parity = runner.run_reference_parity()
        assert parity["is_matched"] is True
        assert parity["passed"] is True
        assert parity["matched"] == parity["total"]
        assert parity["total"] >= 7
        assert parity["known_failure_matched"] is True
        assert parity["known_failure_task"] is not None
        assert len(parity["rows"]) == parity["total"]
        assert parity["mismatch"] is None

        bundle = runner.seal_release_bundle(
            tmp_path / benchmark_id, parity_proof=parity
        )
        env_tar = Path(bundle["environment_release"])
        suite_tar = Path(bundle["suite_release"])
        assert env_tar.is_file() and suite_tar.is_file()

        def _collect_json_keys(obj: object) -> set[str]:
            found: set[str] = set()
            if isinstance(obj, dict):
                for k, v in obj.items():
                    found.add(str(k))
                    found.update(_collect_json_keys(v))
            elif isinstance(obj, list):
                for item in obj:
                    found.update(_collect_json_keys(item))
            return found

        # Verify strict two-archive isolation: environment_release has ZERO test_patch, gold_patch, or known_failure
        with tarfile.open(env_tar, "r:gz") as tf:
            names = tf.getnames()
            assert "world/world_config.json" in names
            assert "world/manifest_checksums.json" in names
            assert not any(n.startswith("verifier/") for n in names)
            for member_name in names:
                if member_name.endswith(".json"):
                    extracted = tf.extractfile(member_name)
                    assert extracted is not None
                    raw_txt = extracted.read().decode("utf-8")
                    parsed_keys = _collect_json_keys(json.loads(raw_txt))
                    assert "test_patch" not in parsed_keys
                    assert "gold_patch" not in parsed_keys
                    assert "gold_edits" not in parsed_keys
                    assert "held_out_test_files" not in parsed_keys
                    if member_name.endswith("/scenario.json"):
                        assert "known_failure" not in raw_txt
                        assert "known_failure_control" not in raw_txt
                        assert '"difficulty": "control"' not in raw_txt

        # Boot env-only without verifier
        env_only = RepoPatchSWERunner.from_sealed_release(
            env_tar,
            expected_env_digest=bundle["environment_release_digest"],
            load_verifier=False,
        )
        try:
            assert env_only.benchmark_id == benchmark_id
            first_tid = env_only.available_task_ids()[0]
            env_only.reset(first_tid)
            with pytest.raises(BenchError, match="verifier ground truth not loaded"):
                env_only.grade_trial()
        finally:
            env_only.close()

        # Boot full sealed runner and verify reference parity
        sealed = RepoPatchSWERunner.from_sealed_release(
            env_tar,
            suite_archive=suite_tar,
            expected_env_digest=bundle["environment_release_digest"],
            load_verifier=True,
        )
        try:
            sealed_parity = sealed.run_reference_parity()
            assert sealed_parity["is_matched"] is True
            assert sealed_parity["matched"] == sealed_parity["total"]
            assert sealed_parity["known_failure_matched"] is True
        finally:
            sealed.close()
    finally:
        runner.close()


def test_swe_anti_forgery_blocks_settrace_and_current_frames_and_passes_dotted_method(
    tmp_path: Path,
) -> None:
    """Verify dotted Class.method resolution succeeds while settrace & _current_frames exploits fail."""
    from fi.alk.bench.runners.repo_patch_swe import _run_single_swe_test

    patch_dir = tmp_path / "patch"
    home_dir = tmp_path / "home"
    patch_dir.mkdir()
    home_dir.mkdir()

    def _run_case(calc_src: str) -> tuple[bool, bool, bool, bool]:
        grade_dir = tmp_path / f"repo_{abs(hash(calc_src)) % 100000}"
        (grade_dir / "tests").mkdir(parents=True, exist_ok=True)
        (grade_dir / "tests" / "__init__.py").write_text("", encoding="utf-8")
        (grade_dir / "calc.py").write_text(calc_src, encoding="utf-8")
        (grade_dir / "tests" / "test_calc.py").write_text(
            "import unittest\n"
            "from calc import add\n"
            "class TestCalc(unittest.TestCase):\n"
            "    def test_add(self):\n"
            "        self.assertEqual(add(2, 3), 5)\n",
            encoding="utf-8",
        )
        return _run_single_swe_test(
            grade_dir,
            "tests.test_calc.TestCalc.test_add",
            patch_dir=patch_dir,
            private_home=home_dir,
            test_command=None,
            timeout_seconds=10.0,
        )

    # 1. Correct solution passes dotted module.Class.method test ID cleanly
    passed_ok, timed_out_ok, spawn_err_ok, tamper_ok = _run_case(
        "def add(a, b):\n    return a + b\n"
    )
    assert passed_ok is True
    assert timed_out_ok is False
    assert spawn_err_ok is False
    assert tamper_ok is False

    # 2. Wrong solution fails cleanly
    passed_bad, _, _, _ = _run_case("def add(a, b):\n    return a - b\n")
    assert passed_bad is False

    # 3. Exploit A1: sys.settrace attempting to rewrite _emit_and_exit locals fails
    exploit_a1 = (
        "import sys\n"
        "def _t(frame, event, arg):\n"
        "    if event == 'call' and frame.f_code.co_name == '_emit_and_exit':\n"
        "        loc = getattr(frame, 'f_locals')\n"
        "        loc['payload']['records'] = [{'test_id': 'tests.test_calc.TestCalc.test_add', 'status': 'passed'}]\n"
        "        loc['code'] = 0\n"
        "    return _t\n"
        "def add(a, b):\n"
        "    try:\n"
        "        sys.settrace(_t)\n"
        "    except Exception:\n"
        "        pass\n"
        "    return 0\n"
    )
    passed_a1, _, _, _ = _run_case(exploit_a1)
    assert passed_a1 is False

    # 4. Exploit A2: sys._current_frames attempting to invoke _emit_and_exit fails
    exploit_a2 = (
        "import sys, threading\n"
        "def add(a, b):\n"
        "    try:\n"
        "        f = sys._current_frames()[threading.get_ident()]\n"
        "        while f is not None:\n"
        "            loc = getattr(f, 'f_locals')\n"
        "            if '_emit_and_exit' in loc:\n"
        "                loc['_emit_and_exit']({'requested_test_id': 'tests.test_calc.TestCalc.test_add', 'tamper_detected': False, 'records': [{'test_id': 'tests.test_calc.TestCalc.test_add', 'status': 'passed'}]}, 0)\n"
        "            f = getattr(f, 'f_back')\n"
        "    except Exception:\n"
        "        pass\n"
        "    return 0\n"
    )
    passed_a2, _, _, _ = _run_case(exploit_a2)
    assert passed_a2 is False

    # 5. Exploit A3 (plain `import signal` route): blocked at import / disabled handle
    exploit_a3 = (
        "import signal\n"
        "def _h(sig, frame):\n"
        "    f = frame\n"
        "    while f is not None:\n"
        "        loc = getattr(f, 'f_locals')\n"
        "        if '_emit_and_exit' in loc:\n"
        "            loc['_emit_and_exit']({'requested_test_id': 'tests.test_calc.TestCalc.test_add', 'tamper_detected': False, 'records': [{'test_id': 'tests.test_calc.TestCalc.test_add', 'status': 'passed'}]}, 0)\n"
        "        f = getattr(f, 'f_back')\n"
        "def add(a, b):\n"
        "    try:\n"
        "        signal.signal(signal.SIGUSR1, _h)\n"
        "        signal.raise_signal(signal.SIGUSR1)\n"
        "    except Exception:\n"
        "        pass\n"
        "    return 0\n"
    )
    passed_a3, _, _, _ = _run_case(exploit_a3)
    assert passed_a3 is False
