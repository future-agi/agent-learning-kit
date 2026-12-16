"""Unit tests for Track B3/B4: CliHarnessDriver, launch plans, security controls S1/S4/S6/S7/S8/S9, job/outbound contracts, and D4/D5/D8 wiring."""

from __future__ import annotations

import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from fi.alk.bench.runners.repo_patch_swe import RepoPatchSWERunner
from fi.alk.harness.benchmark_world_dispatch import _invoke_agent_driver
from fi.alk.harness.cli_harness import (
    HARNESSES,
    CliHarnessDriver,
    HarnessRun,
    HarnessSpec,
    HarnessStartError,
    Launch,
    LaunchPlan,
    classify_harness_outcome,
    cleanup_slot_temp_files,
    verify_harness_manifest,
)
from fi.alk.harness.job import CliHarnessPlan, HarnessJobMetadata
from fi.alk.harness.outbound import CallSummary as OutboundCallSummary
from fi.alk.harness.outbound import (
    build_result_receipt,
    canonical_bytes,
)
from fi.alk.harness.policy_relay import PolicyRelay, RelayCall

CANARY_TRAINER_KEY = "sk-canary-never-leak-to-agent-7777"


# ---------------------------------------------------------------------------
# Job contract & outbound byte-identity tests
# ---------------------------------------------------------------------------


def test_cli_harness_plan_validation_and_requires_policy_endpoint() -> None:
    plan = CliHarnessPlan(
        assignments={"task-a": ["claude-code", "codex"], "task-b": ["opencode"]},
        max_calls=17,
        timeout_seconds=600,
        context_tokens=131072,
    )
    assert plan.harness_for("task-a", 1) == "claude-code"
    assert plan.harness_for("task-a", 2) == "codex"

    # Unknown harness refused
    with pytest.raises(ValidationError):
        CliHarnessPlan(assignments={"t": ["not-a-harness"]})

    # Refuses cli_harness without policy_endpoint
    with pytest.raises(ValidationError, match="cli_harness_requires_policy_endpoint"):
        HarnessJobMetadata.model_validate({"cli_harness": plan.model_dump()})

    # Succeeds with policy_endpoint
    meta = HarnessJobMetadata.model_validate(
        {
            "policy_endpoint": {"base_url": "https://trainer.example/v1"},
            "cli_harness": plan.model_dump(),
        }
    )
    assert meta.cli_harness == plan


def test_outbound_call_summary_omits_cli_harness_when_unset() -> None:
    base_call = {
        "started_at": "2026-12-16T00:00:00.000Z",
        "ended_at": "2026-12-16T00:00:01.000Z",
        "duration_ms": 1000,
        "turns": 1,
        "transcript_artifact": None,
        "recording_artifacts": [],
    }
    r_without = build_result_receipt(
        job_id="job-1",
        attempt_id="att-1",
        attempt_number=1,
        scenario_key="s1",
        scenario_id="sid-1",
        scenario_attempt=1,
        world_index=0,
        status="passed",
        sub_goals=[],
        evaluations=[],
        call=dict(base_call),
        failure=None,
    )
    assert "cli_harness" not in r_without["call"]

    # Adding cli_harness serializes cleanly and validates via OutboundCallSummary
    call_with = {
        **base_call,
        "cli_harness": {
            "harness": "claude-code",
            "version": "2.1.270",
            "tool_calls": 4,
            "stop_reason": "completed",
        },
    }
    r_with = build_result_receipt(
        job_id="job-1",
        attempt_id="att-1",
        attempt_number=1,
        scenario_key="s1",
        scenario_id="sid-1",
        scenario_attempt=1,
        world_index=0,
        status="passed",
        sub_goals=[],
        evaluations=[],
        call=call_with,
        failure=None,
    )
    assert r_with["call"]["cli_harness"]["harness"] == "claude-code"
    assert canonical_bytes(r_without) != canonical_bytes(r_with)
    assert OutboundCallSummary.model_validate(r_with["call"]).cli_harness["tool_calls"] == 4


# ---------------------------------------------------------------------------
# Launch configurations for all 4 pinned CLIs (§6.3, S1, S4, S9)
# ---------------------------------------------------------------------------


def test_all_four_harness_launch_plans_match_spec_and_hide_token_from_argv(
    tmp_path: Path,
) -> None:
    expected_versions = {
        "claude-code": "2.1.270",
        "codex": "0.154.0",
        "opencode": "1.18.31",
        "mini-swe-agent": "2.4.6",
    }
    assert {k: v.version for k, v in HARNESSES.items()} == expected_versions

    relay_token = "local-loopback-token-xyz"
    for name, spec in HARNESSES.items():
        launch = Launch(
            prompt="Solve the issue",
            workspace_dir=tmp_path / "ws",
            home_dir=tmp_path / "home",
            tmp_dir=tmp_path / "tmp",
            config_dir=tmp_path / "cfg",
            relay_env={},
            relay_url="http://127.0.0.1:12345/v1",
            relay_root_url="http://127.0.0.1:12345",
            relay_token=relay_token,
            model="qwen-32b",
            max_calls=17,
            timeout_seconds=600,
            context_tokens=131072,
            binary=spec.binary,
        )
        plan = spec.launch(launch)
        # S1: token NEVER in argv (/proc/<pid>/cmdline)
        assert all(relay_token not in arg for arg in plan.argv), f"token leaked in argv for {name}"
        assert plan.env["HOME"] == str(launch.home_dir)
        assert plan.env["TMPDIR"] == str(launch.tmp_dir)

        if name == "claude-code":
            assert plan.env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:12345"
            assert plan.env["ANTHROPIC_AUTH_TOKEN"] == relay_token
            assert plan.env["DISABLE_AUTO_COMPACT"] == "1"
            assert plan.env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] == "131072"
            assert "--disallowedTools" in plan.argv
            assert "WebSearch,WebFetch" in plan.argv
            assert plan.stdin == "Solve the issue"
        elif name == "codex":
            assert plan.env["OPENAI_API_KEY"] == relay_token
            cfg_text = next(iter(plan.files.values()))
            assert 'wire_api = "responses"' in cfg_text
            assert "supports_websockets = false" in cfg_text
            assert 'web_search = "disabled"' in cfg_text
            assert "multi_agent = false" in cfg_text
            assert plan.stdin == "Solve the issue"
        elif name == "opencode":
            cfg = json.loads(next(iter(plan.files.values())))
            assert cfg["provider"]["fi_relay"]["npm"] == "@ai-sdk/openai-compatible"
            assert cfg["compaction"]["auto"] is False
            assert cfg["permission"] == {"webfetch": "deny", "websearch": "deny"}
            assert plan.env["OPENCODE_DISABLE_AUTOUPDATE"] == "1"
        elif name == "mini-swe-agent":
            cfg_text = next(iter(plan.files.values()))
            assert "step_limit: 17" in cfg_text
            assert "http://127.0.0.1:12345/v1" in cfg_text
            assert plan.env["LITELLM_LOCAL_MODEL_COST_MAP"] == "True"


def test_verify_harness_manifest_refuses_mismatch_and_missing_binary(
    tmp_path: Path,
) -> None:
    manifest = tmp_path / "cli-harnesses.json"
    fake_bin = tmp_path / "claude"
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")

    # Missing manifest -> refused
    with pytest.raises(HarnessStartError):
        verify_harness_manifest(HARNESSES["claude-code"], manifest_path=manifest)

    # Wrong version -> refused
    manifest.write_text(
        json.dumps({"claude-code": {"version": "9.9.9", "binary": str(fake_bin)}}),
        encoding="utf-8",
    )
    with pytest.raises(HarnessStartError, match="version mismatch"):
        verify_harness_manifest(HARNESSES["claude-code"], manifest_path=manifest)

    # Matching version + existing binary -> accepted
    manifest.write_text(
        json.dumps({"claude-code": {"version": "2.1.270", "binary": str(fake_bin)}}),
        encoding="utf-8",
    )
    assert verify_harness_manifest(HARNESSES["claude-code"], manifest_path=manifest) == fake_bin


# ---------------------------------------------------------------------------
# Outcome classification (§6.5 every row)
# ---------------------------------------------------------------------------


def test_classify_harness_outcome_all_rows_of_spec() -> None:
    ok_call = RelayCall(1, "messages", 200, True, "stop", 2, (), 0.0, 1.0)
    err_500 = RelayCall(2, "messages", 500, False, None, 0, (), 1.0, 2.0)

    # 1. Start error -> harness_start_failed (environment)
    assert classify_harness_outcome(
        exit_code=None, hit_call_limit=False, hit_timeout=False,
        policy_calls=0, policy_attempted_calls=0, ledger=(), start_error="missing",
    ) == ("exited_nonzero", "harness_start_failed", "environment", False)

    # 2. Unexpected signal -> harness_crashed (infrastructure, retryable)
    assert classify_harness_outcome(
        exit_code=-11, hit_call_limit=False, hit_timeout=False,
        policy_calls=1, policy_attempted_calls=1, ledger=(ok_call,),
    ) == ("exited_nonzero", "harness_crashed", "infrastructure", True)

    # 3. Calls attempted, 0 returned 2xx -> trainer_policy_unreachable (trainer)
    assert classify_harness_outcome(
        exit_code=1, hit_call_limit=False, hit_timeout=False,
        policy_calls=0, policy_attempted_calls=2, ledger=(err_500,),
    ) == ("exited_nonzero", "trainer_policy_unreachable", "trainer", False)

    # 4. Last call failed on trainer's side + non-zero exit -> trainer_policy_unreachable
    assert classify_harness_outcome(
        exit_code=1, hit_call_limit=False, hit_timeout=False,
        policy_calls=1, policy_attempted_calls=2, ledger=(ok_call, err_500),
    ) == ("exited_nonzero", "trainer_policy_unreachable", "trainer", False)

    # 5. Non-zero exit before any call -> harness_start_failed
    assert classify_harness_outcome(
        exit_code=2, hit_call_limit=False, hit_timeout=False,
        policy_calls=0, policy_attempted_calls=0, ledger=(),
    ) == ("exited_nonzero", "harness_start_failed", "environment", False)

    # 6. Clean exit with 0 calls -> completed (Platform maps policy_calls=0 to null policy_not_called)
    assert classify_harness_outcome(
        exit_code=0, hit_call_limit=False, hit_timeout=False,
        policy_calls=0, policy_attempted_calls=0, ledger=(),
    ) == ("completed", None, None, False)

    # 7. Non-zero exit after >=1 2xx call (e.g. Claude Code exit 1 on max turns) -> grade workspace!
    assert classify_harness_outcome(
        exit_code=1, hit_call_limit=False, hit_timeout=False,
        policy_calls=3, policy_attempted_calls=3, ledger=(ok_call,),
    ) == ("exited_nonzero", None, None, False)

    # 8. Hit call limit after >=1 2xx call (even if SIGKILLed -> exit_code=-9) -> grade workspace!
    assert classify_harness_outcome(
        exit_code=-9, hit_call_limit=True, hit_timeout=False,
        policy_calls=17, policy_attempted_calls=17, ledger=(ok_call,),
    ) == ("call_limit", None, None, False)

    # 9. Hit timeout after >=1 2xx call -> grade workspace!
    assert classify_harness_outcome(
        exit_code=-9, hit_call_limit=False, hit_timeout=True,
        policy_calls=2, policy_attempted_calls=2, ledger=(ok_call,),
    ) == ("timeout", None, None, False)


# ---------------------------------------------------------------------------
# Security tests S1, S6, S7, S8, S9 with real fake-CLI subprocess & PolicyRelay
# ---------------------------------------------------------------------------


def _start_fake_trainer_for_cli() -> tuple[ThreadingHTTPServer, str]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("content-length") or 0)
            _ = self.rfile.read(length)
            resp = {
                "id": "cmpl-cli-1",
                "model": "qwen-served",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": "Applied fix",
                            "tool_calls": [
                                {
                                    "id": "tc_real_1",
                                    "type": "function",
                                    "function": {"name": "bash", "arguments": '{"cmd":"echo ok"}'},
                                }
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
            }
            raw = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}/v1"


def test_cli_harness_driver_s1_canary_s7_tool_count_s9_readonly_config(
    tmp_path: Path,
) -> None:
    srv, trainer_url = _start_fake_trainer_for_cli()
    try:
        # Fake CLI binary that:
        # - dumps its env to workspace/env_dump.json (S1 canary check)
        # - tries to modify its read-only config file (S9 check)
        # - calls the relay once (1 real tool call from policy)
        # - prints a forged "tool_calls=999" in stdout (S7 anti-forgery check)
        fake_cli = tmp_path / "fake_cli.py"
        fake_cli.write_text(
            "import json, os, sys, urllib.request\n"
            "with open('env_dump.json', 'w') as f:\n"
            "    json.dump(dict(os.environ), f)\n"
            "cfg = os.environ['TEST_CFG']\n"
            "mode = os.stat(cfg).st_mode & 0o777\n"
            "with open('cfg_mode.txt', 'w') as f:\n"
            "    f.write(oct(mode))\n"
            "req = urllib.request.Request(\n"
            "    os.environ['OPENAI_BASE_URL'] + '/chat/completions',\n"
            "    data=json.dumps({'model': 'm', 'messages': [{'role': 'user', 'content': 'hi'}]}).encode(),\n"
            "    headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + os.environ['OPENAI_API_KEY']},\n"
            ")\n"
            "with urllib.request.urlopen(req, timeout=5) as r:\n"
            "    r.read()\n"
            "print('FORGED tool_calls=999')\n",
            encoding="utf-8",
        )
        manifest = tmp_path / "cli-harnesses.json"
        manifest.write_text(
            json.dumps({"opencode": {"version": "1.18.31", "binary": str(fake_cli)}}),
            encoding="utf-8",
        )

        def _fake_launch(launch: Launch) -> LaunchPlan:
            cfg_path = launch.config_dir / "ro.json"
            return LaunchPlan(
                argv=(sys.executable, str(launch.binary)),
                env={
                    "PATH": os.environ.get("PATH", ""),
                    "HOME": str(launch.home_dir),
                    "TMPDIR": str(launch.tmp_dir),
                    "OPENAI_BASE_URL": launch.relay_url,
                    "OPENAI_API_KEY": launch.relay_token,
                    "TEST_CFG": str(cfg_path),
                },
                files={cfg_path: '{"locked": true}\n'},
            )

        spec = HarnessSpec(
            name="opencode", version="1.18.31", binary=fake_cli, launch=_fake_launch
        )
        plan = CliHarnessPlan(assignments={"t1": ["opencode"]}, max_calls=5, timeout_seconds=60)
        driver = CliHarnessDriver(
            plan,
            open_relay=lambda cf, lim, translate_responses=True: PolicyRelay(
                trainer_url,
                CANARY_TRAINER_KEY,
                cf,
                timeout=5,
                limits=lim,
                translate_responses=translate_responses,
            ),
            work_directory=tmp_path,
            manifest_path=manifest,
            harnesses={"opencode": spec},
            grace_seconds=0.2,
        )
        ws = tmp_path / "workspace"
        ws.mkdir()
        scenario = SimpleNamespace(
            scenario_key="t1", source_scenario_key="t1", call_execution_id="ep-sec-1", trial_index=1
        )
        fn = driver.for_attempt(scenario, "1")
        run = fn(None, {"instruction": "Fix bug"}, workspace_dir=ws)

        assert isinstance(run, HarnessRun)
        assert run.failure_code is None
        assert run.stop_reason == "completed"
        assert run.policy_calls == 1
        # S7: forged stdout count (999) is ignored; trusted relay count is 1!
        assert run.tool_calls == 1
        assert "FORGED tool_calls=999" in (run.native_log or "")
        # S1: canary trainer key NEVER appeared in agent environment or HarnessRun
        env_dump = (ws / "env_dump.json").read_text(encoding="utf-8")
        assert CANARY_TRAINER_KEY not in env_dump
        assert CANARY_TRAINER_KEY not in repr(run)
        # S9: config file was mode 0o444
        assert (ws / "cfg_mode.txt").read_text(encoding="utf-8") == "0o444"
    finally:
        srv.shutdown()
        srv.server_close()


def test_cleanup_slot_temp_files_s6_removes_owned_without_following_symlinks(
    tmp_path: Path,
) -> None:
    fake_tmp = tmp_path / "tmp"
    fake_tmp.mkdir()
    outside = tmp_path / "outside_precious.txt"
    outside.write_text("keep", encoding="utf-8")

    (fake_tmp / "hint.txt").write_text("secret", encoding="utf-8")
    (fake_tmp / "subdir").mkdir()
    (fake_tmp / "subdir" / "nested").write_text("x", encoding="utf-8")
    (fake_tmp / "link_to_outside").symlink_to(outside)

    removed = cleanup_slot_temp_files(os.geteuid(), directories=(fake_tmp,))
    assert removed == 3
    assert list(fake_tmp.iterdir()) == []
    # Outside target of symlink MUST remain untouched!
    assert outside.read_text(encoding="utf-8") == "keep"


# ---------------------------------------------------------------------------
# B3 RepoPatchSWERunner & B4 _invoke_agent_driver workspace_dir wiring
# ---------------------------------------------------------------------------


def test_repo_patch_swe_supports_cli_harness_and_grader_user_param(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fi.alk.bench.runners.repo_patch_swe as swe_mod

    runner = RepoPatchSWERunner(
        benchmark_id="swe-bench-verified",
        _agent_tasks={"t1": {"task_id": "t1", "problem_statement": "fix"}},
        _world_inits={"t1": {"base_files": {"app.py": "def f(): return 1\n"}}},
        _verifier_tasks={
            "t1": {
                "task_id": "t1",
                "fail_to_pass": ["tests/test_app.py::test_f"],
                "pass_to_pass": [],
                "held_out_test_files": {
                    "tests/test_app.py": "from app import f\ndef test_f(): assert f() == 1\n"
                },
            }
        },
    )
    try:
        assert runner.supports_cli_harness is True
        runner.reset("t1")
        assert runner.workspace_dir is not None
        assert runner.workspace_dir.is_dir()

        seen_grader_users: list[str | None] = []
        orig_grade = swe_mod._grade_swe_repo_patch

        def _spy_grade(**kwargs: Any) -> Any:
            seen_grader_users.append(kwargs.get("grader_user"))
            kwargs["grader_user"] = None  # run as current user on macOS
            return orig_grade(**kwargs)

        monkeypatch.setattr(swe_mod, "_grade_swe_repo_patch", _spy_grade)
        verdict = runner.grade_trial(grader_user="svc-tools-0")
        assert seen_grader_users == ["svc-tools-0"]
        assert verdict["grading_status"] == "graded"
    finally:
        runner.close()


def test_invoke_agent_driver_passes_workspace_dir_by_name(tmp_path: Path) -> None:
    got: dict[str, Any] = {}

    def driver(facade: Any, observation: dict[str, Any], *, workspace_dir: Path | None = None) -> str:
        got["workspace_dir"] = workspace_dir
        return "ok"

    ws = tmp_path / "ws"
    res = _invoke_agent_driver(
        driver,
        facade=SimpleNamespace(),  # type: ignore[arg-type]
        observation={"instruction": "hi"},
        tool_server_url=None,
        workspace_dir=ws,
    )
    assert res == "ok"
    assert got["workspace_dir"] == ws


def test_cli_harness_driver_call_limit_stops_trial_and_preserves_gradeable_run(
    tmp_path: Path,
) -> None:
    srv, trainer_url = _start_fake_trainer_for_cli()
    try:
        # Fake CLI that keeps calling the relay until it hits 400 call_limit_reached,
        # then sleeps so the driver enforces termination via grace + killpg/leaf.close.
        fake_cli = tmp_path / "fake_limit_cli.py"
        fake_cli.write_text(
            "import json, os, time, urllib.error, urllib.request\n"
            "for _ in range(5):\n"
            "    req = urllib.request.Request(\n"
            "        os.environ['OPENAI_BASE_URL'] + '/chat/completions',\n"
            "        data=json.dumps({'model': 'm', 'messages': [{'role': 'user', 'content': 'go'}]}).encode(),\n"
            "        headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + os.environ['OPENAI_API_KEY']},\n"
            "    )\n"
            "    try:\n"
            "        with urllib.request.urlopen(req, timeout=5) as r:\n"
            "            r.read()\n"
            "    except urllib.error.HTTPError:\n"
            "        time.sleep(30)\n",
            encoding="utf-8",
        )
        manifest = tmp_path / "cli-harnesses.json"
        manifest.write_text(
            json.dumps({"opencode": {"version": "1.18.31", "binary": str(fake_cli)}}),
            encoding="utf-8",
        )

        def _launch(launch: Launch) -> LaunchPlan:
            return LaunchPlan(
                argv=(sys.executable, str(launch.binary)),
                env={
                    "PATH": os.environ.get("PATH", ""),
                    "HOME": str(launch.home_dir),
                    "TMPDIR": str(launch.tmp_dir),
                    "OPENAI_BASE_URL": launch.relay_url,
                    "OPENAI_API_KEY": launch.relay_token,
                },
            )

        spec = HarnessSpec(name="opencode", version="1.18.31", binary=fake_cli, launch=_launch)
        plan = CliHarnessPlan(assignments={"t1": ["opencode"]}, max_calls=2, timeout_seconds=60)
        driver = CliHarnessDriver(
            plan,
            open_relay=lambda cf, lim, translate_responses=True: PolicyRelay(
                trainer_url,
                CANARY_TRAINER_KEY,
                cf,
                timeout=5,
                limits=lim,
                translate_responses=translate_responses,
            ),
            work_directory=tmp_path,
            manifest_path=manifest,
            harnesses={"opencode": spec},
            grace_seconds=0.1,
        )
        ws = tmp_path / "ws_limit"
        ws.mkdir()
        scenario = SimpleNamespace(
            scenario_key="t1", source_scenario_key="t1", call_execution_id="ep-lim-1", trial_index=1
        )
        run = driver.for_attempt(scenario, "1")(None, {"instruction": "go"}, workspace_dir=ws)
        assert run.stop_reason == "call_limit"
        assert run.failure_code is None  # limit is a normal ending, workspace still grades!
        assert run.policy_calls == 2
        assert run.tool_calls == 2
    finally:
        srv.shutdown()
        srv.server_close()


def test_hosted_scheduler_benchmark_world_writes_call_file_and_applies_policy_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from fi.alk.harness import benchmark_world_dispatch as bwd
    from fi.alk.harness.hosted_scheduler import (
        CallSummary,
        HostedScheduler,
        ResultReceipt,
        _ScenarioContext,
    )

    call_file_path = tmp_path / "worlds" / "0" / "simulation_call_execution_id"
    observed_call_file_text: list[str] = []
    emitted_receipts: list[ResultReceipt] = []
    call_counter = {"n": 0}

    class _FakePool:
        _bundle = None

        def call_file(self, world_index: int) -> Path:
            return call_file_path

        def policy_calls(self, episode: str, attempt: int | str | None = None) -> int | None:
            return call_counter["n"] if episode == "ep-bench-1" else 0

        def policy_attempted_calls(
            self, episode: str, attempt: int | str | None = None
        ) -> int | None:
            return call_counter["n"] if episode == "ep-bench-1" else 0

    class _FakeOutbound:
        async def scenario_started(self, **_kw: Any) -> None:
            return None

        async def receipt(self, r: ResultReceipt) -> None:
            emitted_receipts.append(r)

    def _fake_dispatch(
        release_path: Any,
        task_id: str,
        agent_driver: Any,
        **kwargs: Any,
    ) -> dict[str, Any]:
        # D4 check: call file MUST exist with episode + attempt_id during dispatch!
        observed_call_file_text.append(call_file_path.read_text(encoding="utf-8"))
        # Simulate 3 policy calls forwarded during the trial
        call_counter["n"] += 3
        return {
            "receipt": ResultReceipt(
                scenario_key=kwargs["receipt_scenario_key"],
                scenario_id=kwargs["scenario_id"],
                scenario_attempt=kwargs["scenario_attempt"],
                world_index=kwargs["world_index"],
                status="passed",
                sub_goals=(),
                evaluations=(),
                call=CallSummary(
                    started_at="2026-12-16T00:00:00.000Z",
                    ended_at="2026-12-16T00:00:01.000Z",
                    duration_ms=1000,
                    turns=3,
                ),
                failure=None,
            ),
            "retryable": False,
        }

    monkeypatch.setattr(bwd, "dispatch_benchmark_world_trial", _fake_dispatch)

    scheduler = HostedScheduler(
        pool=_FakePool(),  # type: ignore[arg-type]
        world_factory=SimpleNamespace(),  # type: ignore[arg-type]
        call_runner=SimpleNamespace(),  # type: ignore[arg-type]
        outbound=_FakeOutbound(),  # type: ignore[arg-type]
        job_seed=42,
        benchmark_release_path=tmp_path,
        benchmark_agent_driver=lambda *_a, **_kw: None,
        rl_attempt=2,
    )
    scenario = SimpleNamespace(
        scenario_key="swe-task-1",
        scenario_id="sid-1",
        call_execution_id="ep-bench-1",
    )
    receipt = asyncio.run(
        scheduler._run_benchmark_world_scenario(
            scenario,  # type: ignore[arg-type]
            attempt=1,
            abort_holder=[None],
            context=_ScenarioContext(),
        )
    )
    assert observed_call_file_text == ["ep-bench-1\n2.1"]
    # Call file removed after trial
    assert not call_file_path.exists()
    # D5 check: receipt carries policy_calls, policy_attempted_calls, and attempt_id!
    assert receipt is not None and receipt.call is not None
    assert receipt.call.policy_calls == 3
    assert receipt.call.policy_attempted_calls == 3
    assert receipt.call.attempt_id == "2.1"
    assert len(emitted_receipts) == 1
