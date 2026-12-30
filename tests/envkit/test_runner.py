"""Tests for PackageTaskRunner registration, isolation, and BenchReleases ORS serving."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tarfile
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from fi.alk.bench._errors import BenchError
from fi.alk.bench.runner_protocol import (
    BENCHMARK_RUNNER_REGISTRY,
    RUNNER_KIND_ENV_PACKAGE,
    WORLD_RUNTIME_ENV_PACKAGE,
    WORLD_RUNTIME_RUNNER_REGISTRY,
    BenchmarkEpisode,
    BenchmarkRunnerProtocol,
    ensure_default_runners_registered,
    get_benchmark_runner_class,
    get_world_runner_class,
)
from fi.alk.bench.tau_world_runner import load_benchmark_world_runner
from fi.alk.bench.tau_world_sealing import (
    BENCHMARK_WORLD_RUNTIMES,
    RESERVED_BENCHMARK_WORLD_RUNTIMES,
    _write_reproducible_tar_gz,
)
from fi.alk.bench.world_observation import (
    MAX_WORLD_STATE_BYTES,
    WORLD_OBSERVATION_SCHEMA,
)
from fi.alk.envkit.certify import (
    ENVIRONMENT_RELEASE_ARCHIVE,
    EXIT_CERTIFIED,
    SUITE_RELEASE_ARCHIVE,
    certify_package,
    scoped_handler_isolation,
)
from fi.alk.envkit.host import IsolationError, IsolationMode
from fi.alk.envkit.runner import (
    GRADER_KIND_ENV_PACKAGE,
    PackageEpisode,
    PackageTaskRunner,
)
from fi.alk.harness.bench_releases import BenchReleases, is_bench_release_dir
from fi.alk.harness.ors_adapter import SessionStore
from fi.alk.harness.ors_routes import ors_router
from fi.alk.harness.terminal_verdict import Status, reward_for


@pytest.fixture(autouse=True)
def _use_process_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Override tests/conftest.py's in-process default; packages never run in-process."""
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")


def _write(root: Path, rel: str, text: str) -> Path:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


_RUNNER_MANIFEST = """\
schema = "futureagi.env-package.v1"
api = "1"
name = "@acme/parcel-runner"
version = "1.2.3"
kind = "python_wheel"
title = "Parcel runner fixture"
summary = "Parcel rerouting fixture for PackageTaskRunner tests."
domain = "operations_simulation"
modalities = ["text", "tool"]
withheld = ["src/parcel_runner/held/**"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
holder = "Acme Corp"
source_url = "https://acme.example/parcel-runner"
notice = "NOTICE"

[entrypoints]
world = "parcel_runner.world:ParcelRunnerWorld"
tools = ["parcel_runner.world:ExtraParcelTools"]
tasks = "parcel_runner.held.tasks:ParcelTasks"
verifier = "parcel_runner.held.verify:ParcelVerifier"
reference = "parcel_runner.held.verify:ParcelReference"

[splits]
train = 2
test = 1

[limits]
max_turns = 10
call_timeout_seconds = 10
memory_mb = 512
"""

_RUNNER_WORLD_SOURCE = """\
from __future__ import annotations

import importlib
import os
from pathlib import Path

from fi.alk.extensions import Task, ToolPack, World, tool


class ParcelRunnerWorld(World):
    def reset(self, task: Task, seed: int) -> None:
        self.task = task
        self.seed = seed
        self.seen_private = dict(task.private)
        self.parcels = {one["id"]: dict(one) for one in task.data["parcels"]}
        self.verifier_mode = "normal"

    def tools(self, task: Task):
        return task.data.get("allowed_tools")

    @tool
    def find_parcel(self, parcel_id: str) -> dict:
        \"\"\"Look up one parcel by id.\"\"\"
        return self.parcels.get(parcel_id) or {"error": "no such parcel"}

    @tool(writes=True)
    def reroute(self, parcel_id: str, address: str) -> dict:
        \"\"\"Send a parcel to a new address.\"\"\"
        parcel = self.parcels.get(parcel_id)
        if parcel is None or parcel["status"] == "delivered":
            return {"error": "cannot reroute"}
        parcel["address"] = address
        return parcel

    @tool(writes=True)
    def set_verifier_mode(self, mode: str) -> dict:
        \"\"\"Select a verifier edge-case mode for testing.\"\"\"
        self.verifier_mode = mode
        return {"verifier_mode": self.verifier_mode}

    @tool
    def probe_isolation(self) -> dict:
        \"\"\"Return child process isolation facts.\"\"\"
        held_import_error = None
        try:
            importlib.import_module("parcel_runner.held.verify")
        except Exception as exc:
            held_import_error = type(exc).__name__

        pkg_root = Path(__file__).resolve().parents[2]
        visible_files = sorted(
            path.relative_to(pkg_root).as_posix()
            for path in pkg_root.rglob("*")
            if path.is_file()
        )
        return {
            "pid": os.getpid(),
            "seen_private": self.seen_private,
            "held_import_error": held_import_error,
            "visible_files": visible_files,
        }

    def state(self) -> dict:
        return {
            "parcels": self.parcels,
            "verifier_mode": self.verifier_mode,
        }


class ExtraParcelTools(ToolPack):
    @tool
    def extra_inspect(self) -> dict:
        \"\"\"Return the number of tracked parcels.\"\"\"
        return {"count": len(self.world.parcels)}
"""

_RUNNER_TASKS_SOURCE = """\
from __future__ import annotations

from fi.alk.extensions import Task, TaskSource


class ParcelTasks(TaskSource):
    def splits(self) -> dict[str, int]:
        return {"train": 2, "test": 1}

    def task(self, split: str, index: int) -> Task:
        parcels = [
            {"id": "P0", "status": "moving", "address": "10 Oak Road"},
            {"id": "P1", "status": "delivered", "address": "20 Pine Road"},
        ]
        target = "P0"
        offset = 100 if split == "train" else 500
        address = f"{offset + index} Elm Street"
        expected = {
            "P0": {"id": "P0", "status": "moving", "address": address},
            "P1": {"id": "P1", "status": "delivered", "address": "20 Pine Road"},
        }
        # First train task masks out extra_inspect to verify per-task tool filtering.
        data: dict[str, object] = {"parcels": parcels}
        if split == "train" and index == 0:
            data["allowed_tools"] = [
                "find_parcel",
                "reroute",
                "set_verifier_mode",
                "probe_isolation",
            ]
        return Task(
            id=f"{split}-{index:03d}",
            split=split,
            prompt=f"Please send parcel {target} to {address}.",
            data=data,
            private={
                "expected": expected,
                "id": target,
                "address": address,
                "secret_token": f"HELD-RUNNER-SECRET-{split.upper()}-{index:03d}",
            },
        )
"""

_RUNNER_VERIFY_SOURCE = """\
from __future__ import annotations

import os
import time

from fi.alk.extensions import Evidence, EvidenceVerifier, FinishedRun, Reference, Task


class ParcelVerifier(EvidenceVerifier):
    def verify(self, run: FinishedRun) -> Evidence:
        mode = run.state.get("verifier_mode", "normal")
        if mode == "passed_none":
            return Evidence(
                passed=None,
                world_state={"note": "indeterminate"},
                reason="cannot measure this episode",
            )
        if mode == "raises":
            raise RuntimeError("simulated verifier exception")
        if mode == "returns_none":
            return None  # type: ignore[return-value]
        if mode == "returns_number":
            return 0.95  # type: ignore[return-value]
        if mode == "returns_junk":
            return {"reward": 1.0}  # type: ignore[return-value]
        if mode == "crashes":
            os._exit(42)
        if mode == "times_out":
            time.sleep(5.0)
            return Evidence(passed=True)
        if mode == "forbidden_keys":
            return Evidence(
                passed=True,
                world_state={
                    "safe_key": "visible",
                    "expected_answer": "must-be-scrubbed",
                    "nested": {
                        "gold_solution": "must-be-scrubbed",
                        "verifier_script": "must-be-scrubbed",
                        "kept": 7,
                    },
                },
                components={"exact_match": 1.0},
                reason="checked with forbidden keys",
            )
        if mode == "oversized":
            return Evidence(
                passed=True,
                world_state={"blob": "A" * 70_000},
                components={"exact_match": 1.0},
                reason="oversized world state",
            )

        want = run.task.private["expected"]
        matched = run.state.get("parcels") == want
        return Evidence(
            passed=matched,
            world_state={
                "parcels": run.state.get("parcels"),
                "call_count": len(run.calls),
            },
            components={"exact_match": 1.0 if matched else 0.0},
            reason="matched expected parcels" if matched else "parcels did not match",
        )


class ParcelReference(Reference):
    def solve(self, task: Task, call) -> None:
        call("reroute", parcel_id=task.private["id"], address=task.private["address"])
"""


def _build_and_certify_parcel_package(tmp_path: Path) -> Path:
    pkg_dir = tmp_path / "parcel_runner_pkg"
    _write(pkg_dir, "alk-env.toml", _RUNNER_MANIFEST)
    _write(pkg_dir, "NOTICE", "Copyright Acme Corp\n")
    _write(pkg_dir, "src/parcel_runner/__init__.py", "")
    _write(pkg_dir, "src/parcel_runner/world.py", _RUNNER_WORLD_SOURCE)
    _write(pkg_dir, "src/parcel_runner/held/__init__.py", "")
    _write(pkg_dir, "src/parcel_runner/held/tasks.py", _RUNNER_TASKS_SOURCE)
    _write(pkg_dir, "src/parcel_runner/held/verify.py", _RUNNER_VERIFY_SOURCE)

    out_dir = tmp_path / "certified_bundle"
    result = certify_package(pkg_dir, output_dir=out_dir)
    assert result.exit_code == EXIT_CERTIFIED, (
        f"fixture certification failed: {result.error_code}: {result.error_detail} "
        f"checks={[c.to_dict() for c in result.checks]}"
    )
    return out_dir


@pytest.fixture(scope="module")
def certified_bundle(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Certify the parcel_runner python_wheel fixture once per module."""
    with scoped_handler_isolation(IsolationMode.PROCESS):
        return _build_and_certify_parcel_package(tmp_path_factory.mktemp("ak21_bundle"))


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


# --- 1. Registration & Runtime Constants ---------------------------------------------


def test_registration_constants_and_sealing_sets() -> None:
    assert WORLD_RUNTIME_ENV_PACKAGE == "env_package_world"
    assert RUNNER_KIND_ENV_PACKAGE == "env_package"

    ensure_default_runners_registered()

    assert BENCHMARK_RUNNER_REGISTRY[RUNNER_KIND_ENV_PACKAGE] is PackageTaskRunner
    assert WORLD_RUNTIME_RUNNER_REGISTRY[WORLD_RUNTIME_ENV_PACKAGE] is PackageTaskRunner
    assert get_benchmark_runner_class(RUNNER_KIND_ENV_PACKAGE) is PackageTaskRunner
    assert get_world_runner_class(WORLD_RUNTIME_ENV_PACKAGE) is PackageTaskRunner

    assert WORLD_RUNTIME_ENV_PACKAGE in BENCHMARK_WORLD_RUNTIMES
    assert WORLD_RUNTIME_ENV_PACKAGE not in RESERVED_BENCHMARK_WORLD_RUNTIMES


# --- 2. Protocol Conformance, Per-Task Tools & Child Isolation -----------------------


def test_protocol_lifecycle_isolation_and_per_task_tools(
    certified_bundle: Path,
) -> None:
    bundle_root = certified_bundle
    env_tar = bundle_root / ENVIRONMENT_RELEASE_ARCHIVE
    suite_tar = bundle_root / SUITE_RELEASE_ARCHIVE

    runner = load_benchmark_world_runner(env_tar, suite_archive=suite_tar)
    try:
        assert isinstance(runner, PackageTaskRunner)
        assert isinstance(runner, BenchmarkRunnerProtocol)
        assert runner.runner_kind == RUNNER_KIND_ENV_PACKAGE
        assert runner.world_runtime == WORLD_RUNTIME_ENV_PACKAGE
        assert runner.grader_kind == GRADER_KIND_ENV_PACKAGE
        assert runner.benchmark_id == "parcel_runner"
        assert runner.domain == "operations_simulation"
        assert runner.max_turns == 10

        assert set(runner.list_splits()) == {"train", "test"}
        train_tasks = runner.list_tasks(split="train")
        test_tasks = runner.list_tasks(split="test")
        assert [task.task_id for task in train_tasks] == ["train-000", "train-001"]
        assert [task.task_id for task in test_tasks] == ["test-000"]

        # Agent-visible task specs must never contain held-out private secrets.
        serialized_tasks = json.dumps([t.to_dict() for t in [*train_tasks, *test_tasks]])
        assert "HELD-RUNNER-SECRET" not in serialized_tasks

        # Published tools include both World and ToolPack tools.
        all_tool_names = [t["function"]["name"] for t in runner.list_tools()]
        assert "find_parcel" in all_tool_names
        assert "reroute" in all_tool_names
        assert "extra_inspect" in all_tool_names

        # Per-task tool masking via World.tools(task).
        masked_names = [t["function"]["name"] for t in runner.list_tools(train_tasks[0])]
        assert masked_names == [
            "find_parcel",
            "reroute",
            "set_verifier_mode",
            "probe_isolation",
        ]
        assert "extra_inspect" not in masked_names

        unmasked_names = [t["function"]["name"] for t in runner.list_tools(train_tasks[1])]
        assert "extra_inspect" in unmasked_names

        # Open an episode for the masked task and verify isolation + grading.
        episode = runner.open_episode(train_tasks[0])
        try:
            assert isinstance(episode, PackageEpisode)
            assert isinstance(episode, BenchmarkEpisode)
            assert "P0" in episode.get_prompt()
            assert [t["function"]["name"] for t in episode.list_tools()] == masked_names

            # Calling a masked-out tool returns an error step.
            masked_step = episode.call_tool("extra_inspect", {})
            assert masked_step.error is True

            # Verify code runs in isolated child, never host process, with no withheld files.
            probe_step = episode.call_tool("probe_isolation", {})
            assert probe_step.error is False
            probe = json.loads(probe_step.output)
            assert probe["pid"] != os.getpid()
            assert probe["seen_private"] == {}
            assert probe["held_import_error"] == "ModuleNotFoundError"
            assert not any("held" in rel for rel in probe["visible_files"])
            assert "parcel_runner" not in sys.modules

            # Solve the task and grade.
            solve_step = episode.call_tool(
                "reroute", {"parcel_id": "P0", "address": "100 Elm Street"}
            )
            assert solve_step.error is False
            assert solve_step.reward == 0.0
            assert runner.turns_used >= 2

            verdict = episode.grade()
            assert verdict["passed"] is True
            assert verdict["grading_status"] == "graded"
            assert verdict["reward"] == 1.0
            assert verdict["world_runtime"] == WORLD_RUNTIME_ENV_PACKAGE
            assert verdict["grader_kind"] == GRADER_KIND_ENV_PACKAGE
            assert verdict["task_id"] == "train-000"

            world_state = verdict["world_state"]
            assert world_state["schema_version"] == WORLD_OBSERVATION_SCHEMA
            assert world_state["world_runtime"] == WORLD_RUNTIME_ENV_PACKAGE
            assert world_state["grader_kind"] == GRADER_KIND_ENV_PACKAGE
            assert world_state["episode"]["world_state"]["parcels"]["P0"]["address"] == (
                "100 Elm Street"
            )
            assert world_state["components"] == {"exact_match": 1.0}

            # World child must have died strictly before verifier child started.
            assert episode._host.last_world_closed_at is not None
            assert episode._host.last_verifier_started_at is not None
            assert episode._host.last_world_closed_at <= episode._host.last_verifier_started_at
            assert not episode._host.world_alive
            assert not episode._host.verifier_alive

            # Frozen episode refuses further tool calls.
            post_freeze = episode.call_tool("find_parcel", {"parcel_id": "P0"})
            assert post_freeze.error is True
            assert post_freeze.finished is True
        finally:
            episode.close()

        assert "parcel_runner" not in sys.modules
    finally:
        runner.close()


# --- 3. BenchReleases & ORS Serving (No Edits to bench_releases.py) ------------------


def test_bench_releases_serves_certified_bundle_and_ors_wire(
    certified_bundle: Path,
) -> None:
    bundle_root = certified_bundle
    assert is_bench_release_dir(bundle_root) is True

    releases = BenchReleases(bundle_root)
    try:
        assert releases.environments() == ["parcel_runner"]
        split_names = {s.name for s in releases.splits("parcel_runner")}
        assert split_names == {"train", "test"}

        # Direct BenchReleases open -> step -> grade (passing episode).
        ep_pass = releases.open_episode("parcel_runner", split="train", index=0)
        try:
            # Per-task tools on Episode catalogue reflect World.tools(task).
            ep_tool_names = [tool.name for tool in ep_pass.catalogue.published()]
            assert "reroute" in ep_tool_names
            assert "extra_inspect" not in ep_tool_names

            receipt = ep_pass.step(
                action_id="act-reroute-1",
                tool="reroute",
                arguments={"parcel_id": "P0", "address": "100 Elm Street"},
            )
            assert receipt.public.ok is True
            assert receipt.private.outcome == "committed"

            decision = releases.grade(ep_pass)
            assert decision is not None
            assert decision.status is Status.PASSED
            assert decision.graded is True
            assert reward_for(decision) == 1.0
            assert decision.provenance is not None
            ws = decision.provenance["world_state"]
            assert ws["schema_version"] == WORLD_OBSERVATION_SCHEMA
            assert ws["components"] == {"exact_match": 1.0}
        finally:
            ep_pass.close()

        # Direct BenchReleases open -> nop -> grade (failing episode -> 0.0).
        ep_fail = releases.open_episode("parcel_runner", split="test", index=0)
        try:
            decision_fail = releases.grade(ep_fail)
            assert decision_fail is not None
            assert decision_fail.status is Status.FAILED
            assert decision_fail.graded is True
            assert reward_for(decision_fail) == 0.0
        finally:
            ep_fail.close()

        # Full ORS wire roundtrip through FastAPI ors_router.
        app = FastAPI()
        app.include_router(ors_router(releases, store=SessionStore()))
        client = TestClient(app)

        assert client.get("/list_environments").json() == ["parcel_runner"]
        tasks_resp = client.post("/parcel_runner/tasks", json={"split": "train"}).json()
        assert tasks_resp["tasks"] == ["train-000", "train-001"]

        sid = _parse_sse_task_id(client.post("/create_session").text)
        headers = {"X-Session-ID": sid}
        create_resp = client.post(
            "/create",
            headers=headers,
            json={"env_name": "parcel_runner", "task_spec": "train-000"},
        )
        assert create_resp.status_code == 200

        task_tools = client.get("/parcel_runner/task_tools", headers=headers).json()
        wire_tool_names = [item["name"] for item in task_tools["tools"]]
        assert "reroute" in wire_tool_names
        assert "extra_inspect" not in wire_tool_names

        call_resp = client.post(
            "/parcel_runner/call",
            headers=headers,
            json={
                "name": "reroute",
                "input": {"parcel_id": "P0", "address": "100 Elm Street"},
            },
        )
        assert call_resp.status_code == 200
        assert _parse_sse_last_json(call_resp.text)["ok"] is True

        end_resp = client.post(
            "/parcel_runner/call",
            headers=headers,
            json={"name": "end_conversation", "input": {}},
        )
        assert end_resp.status_code == 200
        end_body = _parse_sse_last_json(end_resp.text)
        assert end_body["output"]["finished"] is True
        assert end_body["output"]["reward"] == 1.0
        grading = end_body["output"]["metadata"]["futureagi_grading"]
        assert grading["graded"] is True
        assert grading["observations"]["world_state"]["schema_version"] == (
            WORLD_OBSERVATION_SCHEMA
        )
        assert "HELD-RUNNER-SECRET" not in json.dumps(end_body)
    finally:
        releases.close()


def test_bench_releases_serves_extracted_environment_and_suite_dirs(
    certified_bundle: Path,
    tmp_path: Path,
) -> None:
    """Extracted environment/ + suite/ directory (as `alk env serve` builds) works via BenchReleases."""
    bundle_root = certified_bundle
    extracted = tmp_path / "extracted_only"
    with tarfile.open(bundle_root / ENVIRONMENT_RELEASE_ARCHIVE, "r:gz") as env_tf:
        env_tf.extractall(extracted / "environment")
    with tarfile.open(bundle_root / SUITE_RELEASE_ARCHIVE, "r:gz") as suite_tf:
        suite_tf.extractall(extracted / "suite")

    assert is_bench_release_dir(extracted) is True
    releases = BenchReleases(extracted)
    try:
        ep = releases.open_episode("parcel_runner", split="train", index=1)
        try:
            receipt = ep.step(
                action_id="act-reroute-extracted",
                tool="reroute",
                arguments={"parcel_id": "P0", "address": "101 Elm Street"},
            )
            assert receipt.public.ok is True
            decision = releases.grade(ep)
            assert decision is not None
            assert decision.status is Status.PASSED
            assert reward_for(decision) == 1.0
        finally:
            ep.close()
    finally:
        releases.close()


# --- 4. Ungraded Verifier Outcomes (Reward is None, Never 0.0) -----------------------


@pytest.mark.parametrize(
    "verifier_mode",
    [
        "passed_none",
        "raises",
        "returns_none",
        "returns_number",
        "returns_junk",
        "crashes",
        "times_out",
    ],
)
def test_ungraded_verifier_outcomes_have_none_reward_never_zero(
    certified_bundle: Path,
    monkeypatch: pytest.MonkeyPatch,
    verifier_mode: str,
) -> None:
    if verifier_mode == "times_out":
        monkeypatch.setattr("fi.alk.envkit.runner.DEFAULT_VERIFY_TIMEOUT_SECONDS", 0.4)

    bundle_root = certified_bundle
    releases = BenchReleases(bundle_root)
    try:
        # 1. Verify raw runner verdict has grading_status == "ungraded" and reward is None.
        raw_ep = releases._runner.open_episode("train-000")
        try:
            step = raw_ep.call_tool("set_verifier_mode", {"mode": verifier_mode})
            assert step.error is False
            verdict = raw_ep.grade()
            assert verdict["grading_status"] == "ungraded"
            assert verdict["reward"] is None
            if verifier_mode == "times_out":
                assert verdict["timed_out"] is True
            assert verdict["world_state"]["schema_version"] == WORLD_OBSERVATION_SCHEMA
        finally:
            raw_ep.close()

        # 2. Verify BenchReleases translates ungraded -> Status.ERRORED and reward_for == None.
        ors_ep = releases.open_episode("parcel_runner", split="train", index=0)
        try:
            receipt = ors_ep.step(
                action_id=f"act-mode-{verifier_mode}",
                tool="set_verifier_mode",
                arguments={"mode": verifier_mode},
            )
            assert receipt.public.ok is True
            decision = releases.grade(ors_ep)
            assert decision is not None
            assert decision.status is Status.ERRORED
            assert decision.failure_code == "not_gradable"
            assert decision.graded is False
            assert reward_for(decision) is None
        finally:
            ors_ep.close()
    finally:
        releases.close()


# --- 5. WorldObservation Scrubbing & 64 KiB Cap --------------------------------------


def test_world_observation_scrubbing_and_64kib_cap(
    certified_bundle: Path,
) -> None:
    bundle_root = certified_bundle
    runner = PackageTaskRunner.from_sealed_release(
        bundle_root / ENVIRONMENT_RELEASE_ARCHIVE,
        suite_archive=bundle_root / SUITE_RELEASE_ARCHIVE,
    )
    try:
        # Forbidden keys in Evidence.world_state are recursively scrubbed.
        ep_scrub = runner.open_episode("train-000")
        try:
            ep_scrub.call_tool("set_verifier_mode", {"mode": "forbidden_keys"})
            verdict = ep_scrub.grade()
            assert verdict["passed"] is True
            ws_inner = verdict["world_state"]["episode"]["world_state"]
            assert ws_inner["safe_key"] == "visible"
            assert "expected_answer" not in ws_inner
            assert "gold_solution" not in ws_inner["nested"]
            assert "verifier_script" not in ws_inner["nested"]
            assert ws_inner["nested"]["kept"] == 7
        finally:
            ep_scrub.close()

        # Oversized world_state (> 64 KiB) is replaced by compact truncation sentinel.
        ep_big = runner.open_episode("train-000")
        try:
            ep_big.call_tool("set_verifier_mode", {"mode": "oversized"})
            verdict = ep_big.grade()
            assert verdict["passed"] is True
            ws = verdict["world_state"]
            assert ws["schema_version"] == WORLD_OBSERVATION_SCHEMA
            assert ws["truncated"] is True
            assert ws["bytes"] > MAX_WORLD_STATE_BYTES
            encoded = json.dumps(ws, separators=(",", ":")).encode("utf-8")
            assert len(encoded) <= MAX_WORLD_STATE_BYTES
        finally:
            ep_big.close()
    finally:
        runner.close()


# --- 6. Integrity, load_verifier=False, Isolation & Protocol Roundtrip ---------------


def test_integrity_load_verifier_false_isolation_and_roundtrip(
    certified_bundle: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle_root = certified_bundle
    env_tar = bundle_root / ENVIRONMENT_RELEASE_ARCHIVE
    suite_tar = bundle_root / SUITE_RELEASE_ARCHIVE

    # Mismatched expected_env_digest fails closed before unpacking.
    with pytest.raises(BenchError, match="digest mismatch"):
        PackageTaskRunner.from_sealed_release(
            env_tar,
            suite_archive=suite_tar,
            expected_env_digest="sha256:" + ("0" * 64),
        )

    # Correct expected_env_digest succeeds.
    actual_env_digest = "sha256:" + hashlib.sha256(env_tar.read_bytes()).hexdigest()
    runner = PackageTaskRunner.from_sealed_release(
        env_tar,
        suite_archive=suite_tar,
        expected_env_digest=actual_env_digest,
    )
    try:
        # build_sealed_world_files roundtrip + load_verifier=False grading -> ungraded.
        env_files, suite_files = runner.build_sealed_world_files()
        assert not any("held" in name for name in env_files)
        assert "world/manifest_checksums.json" in env_files

        rt_env_tar = tmp_path / "rt_env.tar.gz"
        rt_suite_tar = tmp_path / "rt_suite.tar.gz"
        _write_reproducible_tar_gz(rt_env_tar, env_files)
        _write_reproducible_tar_gz(rt_suite_tar, suite_files)

        no_verifier_runner = PackageTaskRunner.from_sealed_release(
            rt_env_tar,
            load_verifier=False,
        )
        try:
            ep = no_verifier_runner.open_episode("train-000")
            try:
                verdict = ep.grade()
                assert verdict["grading_status"] == "ungraded"
                assert verdict["reward"] is None
            finally:
                ep.close()
        finally:
            no_verifier_runner.close()

        # Reference parity check passes via isolated children.
        parity = runner.run_reference_parity(sample_size=2)
        assert parity["is_matched"] is True
        assert parity["passed"] is True
        assert parity["total"] == 2
    finally:
        runner.close()

    # Tampering with a file inside world/package fails closed on checksum verification.
    tampered_dir = tmp_path / "tampered_env"
    with tarfile.open(env_tar, "r:gz") as tf:
        tf.extractall(tampered_dir)
    world_py = tampered_dir / "world" / "package" / "src" / "parcel_runner" / "world.py"
    world_py.write_text(world_py.read_text(encoding="utf-8") + "\n# tampered\n", encoding="utf-8")
    with pytest.raises(BenchError, match="checksum|digest"):
        PackageTaskRunner.from_sealed_release(tampered_dir, suite_archive=suite_tar)

    # In-process isolation is always refused for packages.
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "in-process")
    isolated_runner = PackageTaskRunner.from_sealed_release(
        env_tar,
        suite_archive=suite_tar,
    )
    try:
        with pytest.raises(IsolationError):
            isolated_runner.open_episode("train-000")
    finally:
        isolated_runner.close()


def test_hosted_e2b_dispatch_and_scenario_source_end_to_end(
    certified_bundle: Path,
    tmp_path: Path,
) -> None:
    """Sealed env_package releases load in scenario_source and grade via dispatch_benchmark_world_trial."""
    import urllib.request

    from fi.alk.harness.benchmark_world_dispatch import (
        _compute_verifier_source_digest,
        dispatch_benchmark_world_trial,
        is_benchmark_world_release,
    )
    from fi.alk.harness.scenario_source import load_scenarios

    # Assemble a combined /work/bundle directory mirroring releases.py E2B staging.
    staged = tmp_path / "staged_bundle"
    staged.mkdir()
    with tarfile.open(certified_bundle / ENVIRONMENT_RELEASE_ARCHIVE, "r:gz") as tf:
        tf.extractall(staged)
    with tarfile.open(certified_bundle / SUITE_RELEASE_ARCHIVE, "r:gz") as tf:
        tf.extractall(staged)

    assert is_benchmark_world_release(staged) is True

    # 1. Hosted scenario_source must load every scenario with a non-empty scenario_key.
    loaded = load_scenarios(staged, defer_execution=True)
    loaded_keys = {sc.scenario_key for sc in loaded}
    assert "train-000" in loaded_keys
    assert all(sc.scenario_key for sc in loaded)

    suite_digest = _compute_verifier_source_digest(staged)

    # 2. Passing agent via loopback TauWorldToolServer Agent Door.
    def _passing_agent(
        facade: Any,
        observation: dict[str, Any],
        *,
        tool_server_url: str | None = None,
    ) -> dict[str, Any]:
        assert not hasattr(facade, "_runner")
        assert observation["world_runtime"] == "env_package_world"
        assert observation["task_id"] == "train-000"
        assert tool_server_url
        with urllib.request.urlopen(f"{tool_server_url}/tools") as resp:
            tools_payload = json.loads(resp.read().decode("utf-8"))
        tool_names = {
            (t.get("function") or {}).get("name") for t in tools_payload["tools"]
        }
        assert "reroute" in tool_names

        req = urllib.request.Request(
            f"{tool_server_url}/tools/reroute",
            data=json.dumps({"parcel_id": "P0", "address": "100 Elm Street"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req) as resp:
            call_out = json.loads(resp.read().decode("utf-8"))
        assert call_out["error"] is False
        return {"agent_messages": ["Rerouted parcel P0 to 100 Elm Street."]}

    pass_res = dispatch_benchmark_world_trial(
        staged,
        "train-000",
        _passing_agent,
        suite_path=staged,
        expected_suite_digest=suite_digest,
        expose_http_tool_door=True,
        scenario_id="sc-000",
        receipt_scenario_key="train-000",
    )
    assert pass_res["errored"] is False
    assert pass_res["benchmark_verdict"] is not None
    assert pass_res["benchmark_verdict"]["grading_status"] == "graded"
    assert pass_res["benchmark_verdict"]["passed"] is True
    assert pass_res["receipt"].status == "passed"

    # 3. Failing no-op agent returns honest graded failure.
    def _failing_agent(
        facade: Any,
        observation: dict[str, Any],
        *,
        tool_server_url: str | None = None,
    ) -> dict[str, Any]:
        del facade, observation, tool_server_url
        return {"agent_messages": ["I did nothing."]}

    fail_res = dispatch_benchmark_world_trial(
        staged,
        "train-000",
        _failing_agent,
        suite_path=staged,
        expected_suite_digest=suite_digest,
        expose_http_tool_door=True,
        scenario_id="sc-000",
        receipt_scenario_key="train-000",
    )
    assert fail_res["errored"] is False
    assert fail_res["benchmark_verdict"] is not None
    assert fail_res["benchmark_verdict"]["grading_status"] == "graded"
    assert fail_res["benchmark_verdict"]["passed"] is False
    assert fail_res["receipt"].status == "failed"
