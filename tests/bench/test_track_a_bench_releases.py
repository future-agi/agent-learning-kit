"""Unit & ORS wire integration tests for A2: BenchReleases, sandbox_server, releases, ors_adapter."""

from __future__ import annotations

import json
import stat
from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from fi.alk.bench import (
    ContainerShellTaskRunner,
    StatefulGameRunner,
    WorldObservation,
    build_trusted_verdict,
    execute_parity_action,
    execute_seal_action,
)
from fi.alk.harness import ors_adapter
from fi.alk.harness import releases as releases_mod
from fi.alk.harness.bench_releases import (
    BENCH_ENV_ARCHIVE,
    BENCH_SUITE_ARCHIVE,
    BenchReleases,
    _decision_from_verdict,
    is_bench_release_dir,
)
from fi.alk.harness.ors_adapter import SessionStore
from fi.alk.harness.ors_routes import ors_router
from fi.alk.harness.sandbox_server import ServeRequest, _ServedReleases
from fi.alk.harness.terminal_verdict import Decision, Status, reward_for


def _parse_sse_last_json(body: str) -> dict[str, Any]:
    chunks: list[str] = []
    event_name = ""
    for line in body.splitlines():
        if line.startswith("event:"):
            event_name = line.split(":", 1)[1].strip()
        elif line.startswith("data:") and event_name in {"chunk", "end"}:
            chunks.append(line.split(":", 1)[1].lstrip(" "))
    return json.loads("".join(chunks))


def _parse_sse_task_id(body: str) -> str:
    event_name = ""
    for line in body.splitlines():
        if line.startswith("event:"):
            event_name = line.split(":", 1)[1].strip()
        elif line.startswith("data:") and event_name == "task_id":
            return line.split(":", 1)[1].strip()
    raise AssertionError(f"no task_id event found in SSE response: {body!r}")


def _seal_gsm8k(tmp_path: Path) -> Path:
    parity = execute_parity_action({"action": "parity", "benchmark_id": "gsm8k", "sample_size": 2})
    out = tmp_path / "sealed_gsm8k"
    execute_seal_action(
        {
            "action": "seal",
            "benchmark_id": "gsm8k",
            "parity_summary": parity["parity_report"],
            "expected_source_digest": parity["source_digest"],
        },
        out,
    )
    return out


def test_is_bench_release_dir_positive_and_negative(tmp_path: Path) -> None:
    sealed = _seal_gsm8k(tmp_path)
    assert is_bench_release_dir(sealed) is True

    # Empty dir is False
    empty = tmp_path / "empty"
    empty.mkdir()
    assert is_bench_release_dir(empty) is False

    # Corrupted archive fails closed (False)
    corrupt = tmp_path / "corrupt"
    corrupt.mkdir()
    (corrupt / BENCH_ENV_ARCHIVE).write_bytes(b"not a tar.gz")
    assert is_bench_release_dir(corrupt) is False

    # Unregistered world_runtime fails closed (False)
    unreg = tmp_path / "unreg"
    (unreg / "world").mkdir(parents=True)
    (unreg / "world" / "world_config.json").write_text(
        json.dumps({"world_runtime": "nonexistent_world"}), encoding="utf-8"
    )
    assert is_bench_release_dir(unreg) is False


def test_decision_from_verdict_all_four_branches_and_inv1() -> None:
    # 1. Ungraded -> Status.ERRORED, failure_code="not_gradable", reward_for == None (INV-1 / S-9)
    v_ungraded = build_trusted_verdict(
        grader_kind="harbor_reward_file",
        benchmark_id="smoldataenvs",
        upstream_revision="v1",
        task_id="t1",
        passed=False,
        reward=0.0,
        grading_status="ungraded",
        reason="reward.txt missing",
    )
    d_ungraded = _decision_from_verdict(v_ungraded)
    assert d_ungraded.status is Status.ERRORED
    assert d_ungraded.failure_code == "not_gradable"
    assert d_ungraded.graded is False
    assert reward_for(d_ungraded) is None

    # 2. Errored -> Status.ERRORED, failure_code="environment_failed", reward_for == None
    v_err = build_trusted_verdict(
        grader_kind="numeric_exact",
        benchmark_id="gsm8k",
        upstream_revision="v1",
        task_id="t2",
        passed=False,
        errored=True,
        grading_status="graded",
        reason="world crashed",
    )
    d_err = _decision_from_verdict(v_err)
    assert d_err.status is Status.ERRORED
    assert d_err.failure_code == "environment_failed"
    assert reward_for(d_err) is None

    # 3. Passed with world_state and sub_goals
    obs = WorldObservation(
        world_runtime="stateful_game_world",
        grader_kind="game_state_verifier",
        episode={"solved": True, "guesses_used": 2},
    )
    v_pass = build_trusted_verdict(
        grader_kind="game_state_verifier",
        benchmark_id="wordle",
        upstream_revision="v1",
        task_id="t3",
        passed=True,
        extra_fields={"outputs_matched": True},
        world_state=obs.to_dict(),
    )
    d_pass = _decision_from_verdict(v_pass)
    assert d_pass.status is Status.PASSED
    assert reward_for(d_pass) == 1.0
    assert d_pass.sub_goals == {"outputs_matched": True}
    gs = ors_adapter.grading_status(d_pass)
    assert gs["observations"]["world_state"]["episode"]["solved"] is True
    assert gs["observations"]["sub_goals"] == {"outputs_matched": True}
    assert "world_state" not in (gs.get("provenance") or {})

    # 4. Failed -> Status.FAILED, reward_for == 0.0
    v_fail = build_trusted_verdict(
        grader_kind="numeric_exact",
        benchmark_id="gsm8k",
        upstream_revision="v1",
        task_id="t4",
        passed=False,
    )
    d_fail = _decision_from_verdict(v_fail)
    assert d_fail.status is Status.FAILED
    assert reward_for(d_fail) == 0.0

    # 5. P2-A3: missing or unknown grading_status MUST become ungraded (reward=None), never 0.0!
    for bad_status in (None, "", "unknown_state", "partial"):
        raw = dict(v_fail)
        if bad_status is None:
            raw.pop("grading_status", None)
        else:
            raw["grading_status"] = bad_status
        d_bad = _decision_from_verdict(raw)
        assert d_bad.status is Status.ERRORED
        assert d_bad.failure_code == "not_gradable"
        assert d_bad.graded is False
        assert reward_for(d_bad) is None


def test_n1_cua_gate_inspects_root_release_json_and_archive_release_json(tmp_path: Path) -> None:
    """P2-A1: _ServedReleases._rl_ineligible_reason checks root release.json and environment_release.tar.gz."""
    from fi.alk.bench.tau_world_sealing import _write_reproducible_tar_gz

    # 1. Root release.json declaring browser need -> cua_certification_missing
    root_bundle = tmp_path / "root_cua"
    root_bundle.mkdir()
    (root_bundle / "release.json").write_text(
        json.dumps({"environment_needs": ["browser"]}), encoding="utf-8"
    )
    assert _ServedReleases._rl_ineligible_reason(root_bundle) == "cua_certification_missing"

    # 2. Archive-form bench release with release.json inside environment_release.tar.gz -> cua_certification_missing
    arch_bundle = tmp_path / "arch_cua"
    arch_bundle.mkdir()
    _write_reproducible_tar_gz(
        arch_bundle / BENCH_ENV_ARCHIVE,
        {
            "world/world_config.json": json.dumps({"world_runtime": "stateful_game_world"}).encode("utf-8"),
            "release.json": json.dumps({"environment_needs": ["browser"]}).encode("utf-8"),
        },
    )
    assert _ServedReleases._rl_ineligible_reason(arch_bundle) == "cua_certification_missing"


def test_ors_adapter_grading_status_unchanged_without_world_state() -> None:
    d = Decision(status=Status.PASSED, provenance={"env": "demo", "task": "t1"})
    gs = ors_adapter.grading_status(d)
    assert gs["graded"] is True
    assert gs["provenance"] == {"env": "demo", "task": "t1"}
    assert "observations" not in gs


def test_bench_releases_ors_full_lifecycle_and_world_state_on_wire(tmp_path: Path) -> None:
    from fastapi import FastAPI

    # Seal Wordle so we verify world_state travels all the way to the ORS wire
    game_runner = StatefulGameRunner(benchmark_id="wordle")
    seal_dir = tmp_path / "sealed_wordle"
    game_runner.seal_release_bundle(seal_dir)
    game_runner.close()

    releases = BenchReleases(seal_dir)
    try:
        assert releases.environments() == ["wordle"]
        app = FastAPI()
        app.include_router(ors_router(releases, store=SessionStore()))
        client = TestClient(app)

        assert client.get("/list_environments").json() == ["wordle"]
        splits = client.get("/wordle/splits").json()
        assert {"name": "train", "type": "train"} in splits
        assert {"name": "test", "type": "test"} in splits

        tasks_resp = client.post("/wordle/tasks", json={"split": "test"}).json()
        assert "wordle-049" in tasks_resp["tasks"]
        assert all("crane" not in t.lower() for t in tasks_resp["tasks"])

        tools_resp = client.get("/wordle/tools").json()
        tool_names = [t["name"] for t in tools_resp["tools"]]
        assert "guess" in tool_names and "get_state" in tool_names
        assert tools_resp["terminal_tool"]["name"] == "end_conversation"

        sid = _parse_sse_task_id(client.post("/create_session").text)
        headers = {"X-Session-ID": sid}
        assert client.post("/create", headers=headers, json={"env_name": "wordle", "task_spec": "wordle-049"}).status_code == 200

        prompt_blocks = client.get("/wordle/prompt", headers=headers).json()
        assert prompt_blocks and "Wordle" in prompt_blocks[0]["text"]
        assert "crane" not in prompt_blocks[0]["text"].lower()

        # Make a guess
        r_guess = client.post(
            "/wordle/call",
            headers=headers,
            json={"name": "guess", "input": {"word": "crane"}},
        )
        assert r_guess.status_code == 200
        guess_body = _parse_sse_last_json(r_guess.text)
        assert guess_body["ok"] is True

        # End episode -> grade -> reward 1.0 + world_state under observations
        r_end = client.post(
            "/wordle/call",
            headers=headers,
            json={"name": "end_conversation", "input": {}},
        )
        assert r_end.status_code == 200
        end_body = _parse_sse_last_json(r_end.text)
        assert end_body["ok"] is True
        assert end_body["output"]["finished"] is True
        assert end_body["output"]["reward"] == 1.0
        grading = end_body["output"]["metadata"]["futureagi_grading"]
        assert grading["graded"] is True
        assert grading["observations"]["world_state"]["episode"]["solved"] is True
        assert "target_word" not in json.dumps(end_body)
    finally:
        releases.close()


def test_bench_releases_ungraded_on_wire_is_null_not_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi import FastAPI

    seal_dir = _seal_gsm8k(tmp_path)
    releases = BenchReleases(seal_dir)
    try:
        # Force runner.grade_trial to emit an ungraded verdict
        monkeypatch.setattr(
            releases._runner,
            "grade_trial",
            lambda *a, **kw: build_trusted_verdict(
                grader_kind="numeric_exact",
                benchmark_id="gsm8k",
                upstream_revision="v1",
                task_id="gsm8k-1",
                passed=False,
                reward=0.0,
                grading_status="ungraded",
                reason="simulated ungraded verifier",
            ),
        )
        app = FastAPI()
        app.include_router(ors_router(releases, store=SessionStore()))
        client = TestClient(app)

        sid = _parse_sse_task_id(client.post("/create_session").text)
        headers = {"X-Session-ID": sid}
        first_task = client.post("/gsm8k/tasks", json={"split": "test"}).json()["tasks"][0]
        assert client.post("/create", headers=headers, json={"env_name": "gsm8k", "task_spec": first_task}).status_code == 200

        r_end = client.post(
            "/gsm8k/call",
            headers=headers,
            json={"name": "end_conversation", "input": {}},
        )
        body = _parse_sse_last_json(r_end.text)
        assert body["output"]["finished"] is True
        assert body["output"]["reward"] is None
        assert body["output"]["metadata"]["futureagi_grading"]["graded"] is False
        assert body["output"]["metadata"]["futureagi_grading"]["code"] == "not_gradable"
    finally:
        releases.close()


def test_sandbox_server_three_way_dispatch_summary_and_releases_verify(tmp_path: Path) -> None:
    shell_runner = ContainerShellTaskRunner(benchmark_id="terminal-bench-2")
    seal_dir = tmp_path / "tb2_bundle"
    shell_runner.seal_release_bundle(seal_dir)
    shell_runner.close()

    served = _ServedReleases()
    req = ServeRequest(
        environment="terminal-bench-2",
        bundle_root=str(seal_dir),
        roster={},
    )
    summary = served.serve(tmp_path, req)
    assert summary["environment"] == "terminal-bench-2"
    assert summary["tasks"] > 0
    assert summary["unserved"] == {}
    assert "lanes" not in summary  # Bench releases never report lanes

    # Archive permissions locked owner-only (0o600) by _lock_owner_only
    env_mode = stat.S_IMODE((seal_dir / BENCH_ENV_ARCHIVE).stat().st_mode)
    suite_mode = stat.S_IMODE((seal_dir / BENCH_SUITE_ARCHIVE).stat().st_mode)
    assert env_mode == 0o600
    assert suite_mode == 0o600

    # Idempotent retry returns same summary
    assert served.serve(tmp_path, req) == summary

    # Second differing serve raises 409
    other = tmp_path / "other"
    other.mkdir()
    with pytest.raises(HTTPException) as exc_400:
        served.serve(tmp_path, ServeRequest(environment="x", bundle_root=str(other), roster={}))
    assert exc_400.value.status_code == 400

    other_req = ServeRequest(
        environment="terminal-bench-2",
        bundle_root=str(seal_dir),
        roster={"tb2-kf": "test"},
    )
    with pytest.raises(HTTPException) as exc_409:
        served.serve(tmp_path, other_req)
    assert exc_409.value.status_code == 409

    # releases.py: bench_oracle_nop_contrast allowlisted + verify CLI works on sealed bench dir (S-11)
    assert "bench_oracle_nop_contrast" in releases_mod._BENCHMARK_PROOF_ENGINES
    assert releases_mod.main(["verify", str(seal_dir)]) == 0
    served._loaded.close()
