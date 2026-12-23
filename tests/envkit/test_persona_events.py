"""Tests for Persona/EventSource episode driving in PackageTaskRunner and HarnessSpec re-export."""

from __future__ import annotations

import dataclasses
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import fi.alk.extensions as extensions
from fi.alk.bench._errors import BenchError
from fi.alk.bench.runner_protocol import BenchmarkTaskSpec
from fi.alk.bench.tau_world_sealing import _write_reproducible_tar_gz
from fi.alk.envkit.certify import (
    ENVIRONMENT_RELEASE_ARCHIVE,
    EXIT_CERTIFIED,
    SUITE_RELEASE_ARCHIVE,
    certify_package,
    scoped_handler_isolation,
)
from fi.alk.envkit.host import IsolationMode, PackageChildError, WorldChild
from fi.alk.envkit.runner import FaultMode, PackageEpisode, PackageTaskRunner
from fi.alk.extensions import (
    EXTENSION_POINTS,
    ExtensionError,
    extension_admission,
    register_agent,
    registered,
    resolve,
)
from fi.alk.harness.bench_releases import BenchReleases
from fi.alk.harness.ors_adapter import SessionStore
from fi.alk.harness.ors_routes import ors_router
from fi.alk.harness.terminal_verdict import Status, reward_for
from fi.alk.harness.world_door import FAULT_MODES


@pytest.fixture(autouse=True)
def _use_process_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Packages never execute in-process; override conftest's default."""
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")


@pytest.fixture
def _clean_extension_registry() -> Any:
    extensions._reset_extensions()
    yield
    extensions._reset_extensions()


def _write(root: Path, rel: str, text: str) -> Path:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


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


_COMBINED_MANIFEST = """\
schema = "futureagi.env-package.v1"
api = "1"
name = "@acme/persona-parcel"
version = "1.0.0"
kind = "python_wheel"
title = "Persona and event parcel fixture"
summary = "Package fixture testing Persona, EventSource, and world_door faults."
domain = "operations_simulation"
modalities = ["text", "tool"]
withheld = ["src/persona_parcel/held/**"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
holder = "Acme Corp"
source_url = "https://acme.example/persona-parcel"
notice = "NOTICE"

[entrypoints]
world = "persona_parcel.world:ParcelWorld"
tasks = "persona_parcel.held.tasks:ParcelTasks"
verifier = "persona_parcel.held.verify:ParcelVerifier"
reference = "persona_parcel.held.verify:ParcelReference"
{extra_entrypoints}

[splits]
train = 2
test = 1

[limits]
max_turns = 12
call_timeout_seconds = 10
memory_mb = 512
"""

_COMBINED_WORLD_SOURCE = """\
from __future__ import annotations

import importlib
import os
import time

from fi.alk.extensions import Event, EventSource, Persona, Task, World, tool


class ParcelWorld(World):
    def reset(self, task: Task, seed: int) -> None:
        self.task = task
        self.seed = seed
        self.seen_private = dict(task.private)
        self.parcels = {one["id"]: dict(one) for one in task.data["parcels"]}
        self.reroute_executions = 0

    def tools(self, task: Task):
        return task.data.get("allowed_tools")

    @tool
    def find_parcel(self, parcel_id: str) -> dict:
        \"\"\"Look up a parcel by identifier.\"\"\"
        return self.parcels.get(parcel_id) or {"error": "not found"}

    @tool(writes=True)
    def reroute(self, parcel_id: str, address: str) -> dict:
        \"\"\"Reroute an in-transit parcel to a new address.\"\"\"
        self.reroute_executions += 1
        parcel = self.parcels.get(parcel_id)
        if parcel is None or parcel["status"] == "delivered":
            return {"error": "cannot reroute"}
        parcel["address"] = address
        return {"id": parcel_id, "address": address, "executions": self.reroute_executions}

    @tool
    def inspect_child(self) -> dict:
        \"\"\"Return child isolation details.\"\"\"
        held_error = None
        try:
            importlib.import_module("persona_parcel.held.verify")
        except Exception as exc:
            held_error = type(exc).__name__
        return {
            "pid": os.getpid(),
            "seen_private": self.seen_private,
            "held_error": held_error,
        }

    def state(self) -> dict:
        return {
            "parcels": self.parcels,
            "reroute_executions": self.reroute_executions,
        }


class CollidingSayWorld(ParcelWorld):
    @tool
    def say(self, text: str) -> dict:
        \"\"\"World tool that shares the default speech tool name.\"\"\"
        return {"world_said": text}


class ParcelPersona(Persona):
    def __init__(self) -> None:
        self._turns = 0

    def opening(self) -> str:
        held_blocked = False
        try:
            importlib.import_module("persona_parcel.held.verify")
        except ModuleNotFoundError:
            held_blocked = True
        return f"Hi, please help reroute parcel P0 (child_pid={os.getpid()} held_blocked={held_blocked})."

    def reply(self, agent_text: str) -> str:
        self._turns += 1
        if "trigger-error" in agent_text:
            raise RuntimeError("simulated persona crash")
        if "trigger-timeout" in agent_text:
            time.sleep(5.0)
            return "too late"
        if "stuck" in agent_text:
            return "I give up. [STUCK]"
        if "confirm" in agent_text or self._turns >= 2:
            return f"Great, received: {agent_text} [DONE]"
        return f"Thanks for the update ({self._turns}): {agent_text}"

    def close(self) -> None:
        return None


class ParcelEvents(EventSource):
    def events(self, task: Task, seed: int):
        raw_specs = task.data.get("event_specs")
        if isinstance(raw_specs, list):
            out = []
            for spec in raw_specs:
                text = str(spec.get("text") or "").format(
                    seed=seed,
                    private_len=len(task.private),
                    pid=os.getpid(),
                )
                out.append(
                    Event(
                        after_call=int(spec["after_call"]),
                        text=text,
                        fault=spec.get("fault"),
                        tool=spec.get("tool"),
                    )
                )
            return out
        return [
            Event(
                after_call=0,
                text=f"Dispatch bulletin (seed={seed}, private_len={len(task.private)}).",
            ),
            Event(
                after_call=1,
                text="Address update: confirm with customer after rerouting.",
                fault="unavailable",
                tool="reroute",
            ),
        ]
"""

_COMBINED_TASKS_SOURCE = """\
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
        offset = 100 if split == "train" else 500
        address = f"{offset + index} Elm Street"
        expected = {
            "P0": {"id": "P0", "status": "moving", "address": address},
            "P1": {"id": "P1", "status": "delivered", "address": "20 Pine Road"},
        }
        data: dict[str, object] = {"parcels": parcels}
        if split == "train" and index == 1:
            data["allowed_tools"] = ["find_parcel", "reroute"]
        return Task(
            id=f"{split}-{index:03d}",
            split=split,
            prompt=f"Reroute parcel P0 to {address}.",
            data=data,
            private={
                "expected": expected,
                "id": "P0",
                "address": address,
                "secret_token": f"HELD-PERSONA-SECRET-{split.upper()}-{index:03d}",
            },
        )
"""

_COMBINED_VERIFY_SOURCE = """\
from __future__ import annotations

from fi.alk.extensions import Evidence, EvidenceVerifier, FinishedRun, Reference, Task


class ParcelVerifier(EvidenceVerifier):
    def verify(self, run: FinishedRun) -> Evidence:
        want = run.task.private["expected"]
        matched = run.state.get("parcels") == want
        return Evidence(
            passed=matched,
            world_state={
                "parcels": run.state.get("parcels"),
                "reroute_executions": run.state.get("reroute_executions"),
                "message_count": len(run.messages),
                "messages": [dict(msg) for msg in run.messages],
                "call_errors": [
                    {"name": call.name, "error": call.error}
                    for call in run.calls
                    if call.error is not None
                ],
                "call_count": len(run.calls),
            },
            components={"exact_match": 1.0 if matched else 0.0},
            reason="matched expected parcels" if matched else "parcels did not match",
        )


class ParcelReference(Reference):
    def solve(self, task: Task, call) -> None:
        call("reroute", parcel_id=task.private["id"], address=task.private["address"])
"""


def _build_and_certify_package(
    tmp_path: Path,
    *,
    world_class: str = "ParcelWorld",
    with_persona: bool = True,
    with_events: bool = True,
    tasks_source: str = _COMBINED_TASKS_SOURCE,
) -> Path:
    pkg_dir = tmp_path / "pkg"
    extra_lines: list[str] = []
    if with_events:
        extra_lines.append('events = "persona_parcel.world:ParcelEvents"')
    if with_persona:
        extra_lines.append('persona = "persona_parcel.world:ParcelPersona"')
    manifest_text = _COMBINED_MANIFEST.replace(
        'world = "persona_parcel.world:ParcelWorld"',
        f'world = "persona_parcel.world:{world_class}"',
    ).format(extra_entrypoints="\n".join(extra_lines))

    _write(pkg_dir, "alk-env.toml", manifest_text)
    _write(pkg_dir, "NOTICE", "Copyright Acme Corp\n")
    _write(pkg_dir, "src/persona_parcel/__init__.py", "")
    _write(pkg_dir, "src/persona_parcel/world.py", _COMBINED_WORLD_SOURCE)
    _write(pkg_dir, "src/persona_parcel/held/__init__.py", "")
    _write(pkg_dir, "src/persona_parcel/held/tasks.py", tasks_source)
    _write(pkg_dir, "src/persona_parcel/held/verify.py", _COMBINED_VERIFY_SOURCE)

    out_dir = tmp_path / "bundle"
    result = certify_package(pkg_dir, output_dir=out_dir)
    assert result.exit_code == EXIT_CERTIFIED, (
        f"fixture certification failed: {result.error_code}: {result.error_detail} "
        f"checks={[c.to_dict() for c in result.checks]}"
    )
    return out_dir


@pytest.fixture(scope="module")
def combined_bundle(tmp_path_factory: pytest.TempPathFactory) -> Path:
    with scoped_handler_isolation(IsolationMode.PROCESS):
        return _build_and_certify_package(
            tmp_path_factory.mktemp("ak27_combined"),
            with_persona=True,
            with_events=True,
        )


@pytest.fixture(scope="module")
def events_only_bundle(tmp_path_factory: pytest.TempPathFactory) -> Path:
    with scoped_handler_isolation(IsolationMode.PROCESS):
        return _build_and_certify_package(
            tmp_path_factory.mktemp("ak27_events_only"),
            with_persona=False,
            with_events=True,
        )


def _bundle_with_custom_event_specs(
    base_bundle: Path,
    tmp_path: Path,
    event_specs: list[dict[str, Any]],
) -> Path:
    """Reseal a certified bundle with custom ``event_specs`` on ``train-000``."""
    runner = PackageTaskRunner.from_sealed_release(
        base_bundle / ENVIRONMENT_RELEASE_ARCHIVE,
        suite_archive=base_bundle / SUITE_RELEASE_ARCHIVE,
    )
    try:
        env_files, suite_files = runner.build_sealed_world_files()
    finally:
        runner.close()

    scenario_key = "scenarios/train-000/scenario.json"
    scenario_payload = json.loads(env_files[scenario_key].decode("utf-8"))
    scenario_payload["data"]["event_specs"] = event_specs
    patched_bytes = (
        json.dumps(scenario_payload, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")
    env_files[scenario_key] = patched_bytes
    suite_files[scenario_key] = patched_bytes

    _write_reproducible_tar_gz(tmp_path / ENVIRONMENT_RELEASE_ARCHIVE, env_files)
    _write_reproducible_tar_gz(tmp_path / SUITE_RELEASE_ARCHIVE, suite_files)
    return tmp_path


# --- 1. HarnessSpec lazy re-export & `agent` registry point -------------------------


def test_harness_spec_lazy_reexport_preserves_zero_harness_import_at_import_time() -> None:
    probe = (
        "import dataclasses, json, sys\n"
        "import fi.alk.extensions as ext\n"
        "before_has_harness = any(m.startswith('fi.alk.harness') for m in sys.modules)\n"
        "before_in_dict = 'HarnessSpec' in ext.__dict__\n"
        "in_all = 'HarnessSpec' in ext.__all__\n"
        "in_dir = 'HarnessSpec' in dir(ext)\n"
        "spec_cls = ext.HarnessSpec\n"
        "from fi.alk.harness.cli_harness import HarnessSpec as DirectSpec\n"
        "payload = {\n"
        "    'before_has_harness': before_has_harness,\n"
        "    'before_in_dict': before_in_dict,\n"
        "    'in_all': in_all,\n"
        "    'in_dir': in_dir,\n"
        "    'is_same_class': spec_cls is DirectSpec,\n"
        "    'fields': [f.name for f in dataclasses.fields(spec_cls)],\n"
        "}\n"
        "print(json.dumps(payload))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        check=True,
    )
    result = json.loads(proc.stdout)
    assert result["before_has_harness"] is False
    assert result["before_in_dict"] is False
    assert result["in_all"] is True
    assert result["in_dir"] is True
    assert result["is_same_class"] is True
    assert result["fields"] == ["name", "version", "binary", "launch"]

    with pytest.raises(AttributeError):
        getattr(extensions, "DefinitelyNotAnExport")


def test_agent_registry_point_round_trip_and_admission(
    _clean_extension_registry: None,
) -> None:
    assert "agent" in EXTENSION_POINTS
    assert EXTENSION_POINTS[-1] == "agent"

    from fi.alk.extensions import HarnessSpec

    spec = HarnessSpec(
        name="acme-cli",
        version="1.0.0",
        binary=Path("/usr/local/bin/acme-cli"),
        launch=lambda launch: launch,  # type: ignore[arg-type, return-value]
    )
    assert [field.name for field in dataclasses.fields(spec)] == [
        "name",
        "version",
        "binary",
        "launch",
    ]

    record = register_agent(
        {
            "name": "acme.custom_cli",
            "provides": spec,
            "evidence_class_capability": ["local_gate"],
        }
    )
    assert record["point"] == "agent"
    assert record["provides"] is spec
    assert "acme.custom_cli" in registered("agent")
    assert resolve("agent", "acme.custom_cli") is record

    with pytest.raises(ExtensionError, match="collision"):
        register_agent({"name": "acme.custom_cli"})

    with pytest.raises(ExtensionError, match="namespaced"):
        register_agent({"name": "not_namespaced"})

    # Admission: non-gated passes, gated requires conformance_green + admissible evidence.
    assert extension_admission(record, {"gated": False})["admitted"] is True
    assert extension_admission(record, {"gated": True})["admitted"] is False
    assert (
        extension_admission(
            {**record, "conformance_green": True},
            {"gated": True},
        )["admitted"]
        is True
    )


# --- 2. Persona + EventSource in PackageTaskRunner.open_episode ----------------------


def test_persona_and_events_drive_episode_directly_and_feed_verifier(
    combined_bundle: Path,
) -> None:
    runner = PackageTaskRunner.from_sealed_release(
        combined_bundle / ENVIRONMENT_RELEASE_ARCHIVE,
        suite_archive=combined_bundle / SUITE_RELEASE_ARCHIVE,
    )
    try:
        tasks = runner.list_tasks(split="train")
        assert len(tasks) == 2
        spec_0, spec_1 = tasks
        assert isinstance(spec_0, BenchmarkTaskSpec)
        assert spec_0.metadata["persona"] == "persona_parcel.world:ParcelPersona"
        assert spec_0.metadata["events"] == "persona_parcel.world:ParcelEvents"
        assert spec_0.metadata["speech_tool"] == "say"
        assert "HELD-PERSONA-SECRET" not in json.dumps(spec_0.to_dict())

        # Speech tool is listed on both unmasked and tool-masked tasks.
        all_tool_names = [t["function"]["name"] for t in runner.list_tools()]
        assert "say" in all_tool_names
        masked_tool_names = [t["function"]["name"] for t in runner.list_tools(spec_1)]
        assert "say" in masked_tool_names
        assert "inspect_child" not in masked_tool_names

        episode = runner.open_episode(spec_0, seed=7)
        try:
            assert isinstance(episode, PackageEpisode)
            assert episode.speech_tool == "say"
            assert episode.persona_opening is not None
            assert "held_blocked=True" in episode.persona_opening
            assert f"child_pid={os.getpid()}" not in episode.persona_opening
            assert "persona_parcel" not in sys.modules

            # Prompt combines task prompt, persona opening, and after_call=0 event text.
            prompt = episode.get_prompt()
            assert "Reroute parcel P0 to 100 Elm Street." in prompt
            assert "Hi, please help reroute parcel P0" in prompt
            assert "Dispatch bulletin (seed=7, private_len=0)." in prompt

            # Episode tools include say alongside world tools.
            ep_tool_names = [t["function"]["name"] for t in episode.list_tools()]
            assert "say" in ep_tool_names
            assert "reroute" in ep_tool_names

            # Invalid say arguments fail gracefully without killing the episode.
            bad_say = episode.call_tool("say", {"message": 123})
            assert bad_say.error is True
            assert bad_say.finished is False

            # First speech turn routes to Persona.reply inside WorldChild.
            reply_1 = episode.say("Checking your parcel now.")
            assert reply_1.error is False
            assert reply_1.finished is False
            assert reply_1.output == "Thanks for the update (1): Checking your parcel now."
            assert reply_1.metadata["conversation_ended"] is False

            # World call #1: find_parcel succeeds and delivers the after_call=1 text event.
            find_step = episode.call_tool("find_parcel", {"parcel_id": "P0"})
            assert find_step.error is False
            assert find_step.finished is False
            assert "Address update: confirm with customer after rerouting." in find_step.output
            assert find_step.metadata["events"] == [
                "Address update: confirm with customer after rerouting."
            ]
            assert len(find_step.metadata["blocks"]) == 2

            # World call #2: reroute hits the after_call=1 unavailable fault (one-shot, no mutation).
            fault_step = episode.call_tool(
                "reroute", {"parcel_id": "P0", "address": "100 Elm Street"}
            )
            assert fault_step.error is True
            assert fault_step.finished is False
            assert fault_step.metadata["fault"] == "unavailable"
            assert "unavailable" in fault_step.output.lower()

            # World call #3: retry reroute succeeds (only 1 actual world execution).
            retry_step = episode.call_tool(
                "reroute", {"parcel_id": "P0", "address": "100 Elm Street"}
            )
            assert retry_step.error is False
            assert json.loads(retry_step.output)["executions"] == 1

            # Second speech turn triggers persona [DONE]; marker is stripped from output.
            reply_2 = episode.call_tool("say", {"message": "Please confirm your new address."})
            assert reply_2.error is False
            assert reply_2.finished is True
            assert "[DONE]" not in reply_2.output
            assert "Great, received: Please confirm your new address." == reply_2.output
            assert reply_2.metadata["conversation_ended"] is True
            assert reply_2.metadata["end_reason"] == "customer_done"

            # Subsequent calls after persona ended are rejected.
            after_end = episode.call_tool("find_parcel", {"parcel_id": "P0"})
            assert after_end.error is True
            assert after_end.finished is True

            # Grade verifies world state, full message history, and faulted call log.
            verdict = episode.grade()
            assert verdict["passed"] is True
            assert verdict["grading_status"] == "graded"
            assert verdict["reward"] == 1.0
            ws = verdict["world_state"]["episode"]["world_state"]
            assert ws["reroute_executions"] == 1
            assert ws["call_errors"] == [{"name": "reroute", "error": "unavailable"}]
            roles = [msg["role"] for msg in ws["messages"]]
            assert roles == ["user", "system", "assistant", "user", "system", "assistant", "user"]
            assert any("Dispatch bulletin (seed=7, private_len=0)." in m["content"] for m in ws["messages"])
            assert any("Address update: confirm with customer" in m["content"] for m in ws["messages"])
            assert ws["messages"][-1]["content"] == "Great, received: Please confirm your new address."

            # Strict lifecycle ordering: world child dead before verifier child starts.
            assert episode._host.last_world_closed_at is not None
            assert episode._host.last_verifier_started_at is not None
            assert episode._host.last_world_closed_at <= episode._host.last_verifier_started_at
        finally:
            episode.close()
    finally:
        runner.close()


# --- 3. Full BenchReleases + ORS HTTP serving (zero Track A edits) ------------------


def test_bench_releases_and_ors_serve_persona_and_events_without_track_a_changes(
    combined_bundle: Path,
) -> None:
    releases = BenchReleases(combined_bundle)
    try:
        app = FastAPI()
        app.include_router(ors_router(releases, store=SessionStore()))
        client = TestClient(app)

        sid = _parse_sse_task_id(client.post("/create_session").text)
        headers = {"X-Session-ID": sid}
        create_resp = client.post(
            "/create",
            headers=headers,
            json={"env_name": "persona_parcel", "task_spec": "train-000"},
        )
        assert create_resp.status_code == 200

        # /prompt carries task prompt + persona opening + after_call=0 event.
        prompt_blocks = client.get("/persona_parcel/prompt", headers=headers).json()
        combined_prompt = "\n".join(block["text"] for block in prompt_blocks)
        assert "Reroute parcel P0 to 100 Elm Street." in combined_prompt
        assert "Hi, please help reroute parcel P0" in combined_prompt
        assert "Dispatch bulletin (seed=0, private_len=0)." in combined_prompt

        # /task_tools includes the persona speech tool.
        task_tools = client.get("/persona_parcel/task_tools", headers=headers).json()
        tool_names = [item["name"] for item in task_tools["tools"]]
        assert "say" in tool_names
        assert "reroute" in tool_names

        # Call #1: find_parcel emits both tool output block and after_call=1 event block.
        call_1 = _parse_sse_last_json(
            client.post(
                "/persona_parcel/call",
                headers=headers,
                json={"name": "find_parcel", "input": {"parcel_id": "P0"}},
            ).text
        )
        assert call_1["ok"] is True
        block_texts = [block["text"] for block in call_1["output"]["blocks"]]
        assert len(block_texts) == 2
        assert "10 Oak Road" in block_texts[0]
        assert "Address update: confirm with customer after rerouting." in block_texts[1]

        # Call #2: reroute hits scheduled unavailable fault -> ok=False.
        call_2 = _parse_sse_last_json(
            client.post(
                "/persona_parcel/call",
                headers=headers,
                json={
                    "name": "reroute",
                    "input": {"parcel_id": "P0", "address": "100 Elm Street"},
                },
            ).text
        )
        assert call_2["ok"] is False

        # Call #3: retry reroute succeeds.
        call_3 = _parse_sse_last_json(
            client.post(
                "/persona_parcel/call",
                headers=headers,
                json={
                    "name": "reroute",
                    "input": {"parcel_id": "P0", "address": "100 Elm Street"},
                },
            ).text
        )
        assert call_3["ok"] is True

        # Call #4: say talks to the Persona inside WorldChild.
        call_4 = _parse_sse_last_json(
            client.post(
                "/persona_parcel/call",
                headers=headers,
                json={"name": "say", "input": {"message": "confirm reroute"}},
            ).text
        )
        assert call_4["ok"] is True
        say_text = call_4["output"]["blocks"][0]["text"]
        assert "Great, received: confirm reroute" in say_text
        assert "[DONE]" not in say_text

        # End conversation and verify trusted verdict + scrubbed secret isolation.
        end_body = _parse_sse_last_json(
            client.post(
                "/persona_parcel/call",
                headers=headers,
                json={"name": "end_conversation", "input": {}},
            ).text
        )
        assert end_body["ok"] is True
        assert end_body["output"]["finished"] is True
        assert end_body["output"]["reward"] == 1.0
        grading = end_body["output"]["metadata"]["futureagi_grading"]
        assert grading["graded"] is True
        ws = grading["observations"]["world_state"]["episode"]["world_state"]
        assert ws["message_count"] >= 4
        assert ws["call_errors"] == [{"name": "reroute", "error": "unavailable"}]
        assert "HELD-PERSONA-SECRET" not in json.dumps(end_body)
    finally:
        releases.close()


# --- 4. All 5 world_door.FAULT_MODES & invalid fault fail-closed --------------------


@pytest.mark.parametrize(
    ("fault_mode", "expect_committed", "expected_status", "expected_phrase"),
    [
        ("timeout_before_commit", False, 504, "timeout"),
        ("timeout_after_commit", True, 504, "timeout"),
        ("unavailable", False, 503, "unavailable"),
        ("error", False, 500, "error"),
        ("approval_required", False, 403, "approval required"),
    ],
)
def test_all_world_door_fault_modes_and_commit_semantics(
    events_only_bundle: Path,
    tmp_path: Path,
    fault_mode: str,
    expect_committed: bool,
    expected_status: int,
    expected_phrase: str,
) -> None:
    assert fault_mode in FAULT_MODES

    bundle_dir = _bundle_with_custom_event_specs(
        events_only_bundle,
        tmp_path,
        [{"after_call": 0, "fault": fault_mode, "tool": "reroute", "text": ""}],
    )
    runner = PackageTaskRunner.from_sealed_release(
        bundle_dir / ENVIRONMENT_RELEASE_ARCHIVE,
        suite_archive=bundle_dir / SUITE_RELEASE_ARCHIVE,
    )
    try:
        episode = runner.open_episode("train-000")
        try:
            # Tool-specific fault on reroute does not affect find_parcel.
            lookup = episode.call_tool("find_parcel", {"parcel_id": "P0"})
            assert lookup.error is False

            # First reroute triggers the scheduled fault.
            faulted = episode.call_tool(
                "reroute", {"parcel_id": "P0", "address": "100 Elm Street"}
            )
            assert faulted.error is True
            assert faulted.finished is False
            assert faulted.metadata["fault"] == fault_mode
            assert faulted.metadata["status"] == expected_status
            assert expected_phrase in faulted.output.lower()
            # Agent must never see the committed tool payload on timeout_after_commit.
            assert "100 Elm Street" not in faulted.output

            # Inspect world state to verify whether the write committed.
            after_fault = json.loads(
                episode.call_tool("find_parcel", {"parcel_id": "P0"}).output
            )
            if expect_committed:
                assert after_fault["address"] == "100 Elm Street"
                verdict = episode.grade()
                assert verdict["passed"] is True
                ws = verdict["world_state"]["episode"]["world_state"]
                assert ws["reroute_executions"] == 1
                assert ws["call_errors"] == [{"name": "reroute", "error": fault_mode}]
            else:
                assert after_fault["address"] == "10 Oak Road"
                # Fault is one-shot: retrying reroute succeeds and commits.
                retry = episode.call_tool(
                    "reroute", {"parcel_id": "P0", "address": "100 Elm Street"}
                )
                assert retry.error is False
                verdict = episode.grade()
                assert verdict["passed"] is True
                ws = verdict["world_state"]["episode"]["world_state"]
                assert ws["reroute_executions"] == 1
                assert ws["call_errors"] == [{"name": "reroute", "error": fault_mode}]
        finally:
            episode.close()
    finally:
        runner.close()


def test_wildcard_fault_skips_persona_speech_and_masked_tools(
    combined_bundle: Path,
    tmp_path: Path,
) -> None:
    bundle_dir = _bundle_with_custom_event_specs(
        combined_bundle,
        tmp_path,
        [{"after_call": 0, "fault": "unavailable", "tool": None, "text": ""}],
    )
    runner = PackageTaskRunner.from_sealed_release(
        bundle_dir / ENVIRONMENT_RELEASE_ARCHIVE,
        suite_archive=bundle_dir / SUITE_RELEASE_ARCHIVE,
    )
    try:
        episode = runner.open_episode("train-000")
        try:
            # Persona speech is not a world action and must not consume a wildcard fault.
            said = episode.say("Hello customer")
            assert said.error is False

            # Unknown/unpermitted tool must not consume a wildcard fault either.
            bad_tool = episode.call_tool("nonexistent_tool", {})
            assert bad_tool.error is True
            assert bad_tool.metadata.get("fault") is None

            # The next real world tool call hits the wildcard fault.
            first_world = episode.call_tool("find_parcel", {"parcel_id": "P0"})
            assert first_world.error is True
            assert first_world.metadata["fault"] == "unavailable"

            # Subsequent call succeeds.
            second_world = episode.call_tool("find_parcel", {"parcel_id": "P0"})
            assert second_world.error is False
        finally:
            episode.close()
    finally:
        runner.close()


def test_invalid_fault_mode_fails_closed_on_open_episode(
    combined_bundle: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fi.alk.extensions import Event

    def _bad_events(self: WorldChild, task: Any, seed: int = 0, **kwargs: Any) -> tuple[Event, ...]:
        del self, task, seed, kwargs
        return (Event(after_call=0, text="", fault="not_a_real_fault_mode", tool="reroute"),)

    monkeypatch.setattr(WorldChild, "events", _bad_events)
    runner = PackageTaskRunner.from_sealed_release(
        combined_bundle / ENVIRONMENT_RELEASE_ARCHIVE,
        suite_archive=combined_bundle / SUITE_RELEASE_ARCHIVE,
    )
    try:
        with pytest.raises(PackageChildError, match="Invalid Event.fault"):
            runner.open_episode("train-000")
    finally:
        runner.close()


# --- 5. Speech tool collision, persona failures (INV-1), and reseal round-trip ------


def test_speech_tool_avoids_collision_with_world_say_tool(tmp_path: Path) -> None:
    bundle_dir = _build_and_certify_package(
        tmp_path,
        world_class="CollidingSayWorld",
        with_persona=True,
        with_events=False,
    )
    runner = PackageTaskRunner.from_sealed_release(
        bundle_dir / ENVIRONMENT_RELEASE_ARCHIVE,
        suite_archive=bundle_dir / SUITE_RELEASE_ARCHIVE,
    )
    try:
        tool_names = [t["function"]["name"] for t in runner.list_tools()]
        assert "say" in tool_names
        assert "say_" in tool_names

        episode = runner.open_episode("train-000")
        try:
            assert episode.speech_tool == "say_"
            world_step = episode.call_tool("say", {"text": "world message"})
            assert world_step.error is False
            assert json.loads(world_step.output) == {"world_said": "world message"}

            persona_step = episode.call_tool("say_", {"message": "confirm"})
            assert persona_step.error is False
            assert persona_step.finished is True
            assert persona_step.output == "Great, received: confirm"
        finally:
            episode.close()

        # Re-sealing through build_sealed_world_files does not duplicate or shift say_.
        env_files, suite_files = runner.build_sealed_world_files()
        rt_env = tmp_path / "rt_env.tar.gz"
        rt_suite = tmp_path / "rt_suite.tar.gz"
        _write_reproducible_tar_gz(rt_env, env_files)
        _write_reproducible_tar_gz(rt_suite, suite_files)

        reloaded = PackageTaskRunner.from_sealed_release(rt_env, suite_archive=rt_suite)
        try:
            reloaded_names = [t["function"]["name"] for t in reloaded.list_tools()]
            assert reloaded_names.count("say") == 1
            assert reloaded_names.count("say_") == 1
            assert "say__" not in reloaded_names
        finally:
            reloaded.close()
    finally:
        runner.close()


@pytest.mark.parametrize("trigger", ["trigger-error", "trigger-timeout"])
def test_persona_reply_failure_maps_to_ungraded_never_zero(
    combined_bundle: Path,
    monkeypatch: pytest.MonkeyPatch,
    trigger: str,
) -> None:
    if trigger == "trigger-timeout":
        monkeypatch.setattr("fi.alk.envkit.host.WorldChild.persona_reply", _timeout_persona_reply)

    releases = BenchReleases(combined_bundle)
    try:
        raw_ep = releases._runner.open_episode("train-000")
        try:
            step = raw_ep.call_tool("say", {"message": trigger})
            assert step.error is True
            assert step.finished is True
            verdict = raw_ep.grade()
            assert verdict["grading_status"] == "ungraded"
            assert verdict["reward"] is None
            if trigger == "trigger-timeout":
                assert verdict["timed_out"] is True
        finally:
            raw_ep.close()

        ors_ep = releases.open_episode("persona_parcel", split="train", index=0)
        try:
            receipt = ors_ep.step(
                action_id=f"act-{trigger}",
                tool="say",
                arguments={"message": trigger},
            )
            assert receipt.public.ok is False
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


def _timeout_persona_reply(
    self: WorldChild,
    agent_text: str,
    *,
    timeout: float | None = None,
) -> str:
    from fi.alk.envkit.host import ChildTimeoutError

    del self, agent_text, timeout
    raise ChildTimeoutError("simulated persona reply timeout")


def test_persona_stuck_marker_ends_episode_cleanly(combined_bundle: Path) -> None:
    runner = PackageTaskRunner.from_sealed_release(
        combined_bundle / ENVIRONMENT_RELEASE_ARCHIVE,
        suite_archive=combined_bundle / SUITE_RELEASE_ARCHIVE,
    )
    try:
        episode = runner.open_episode("train-000")
        try:
            step = episode.say("I am stuck")
            assert step.error is False
            assert step.finished is True
            assert step.output == "I give up."
            assert "[STUCK]" not in step.output
            assert step.metadata["end_reason"] == "customer_gave_up"
        finally:
            episode.close()
    finally:
        runner.close()


def test_fault_mode_enum_matches_world_door_fault_modes_and_out_of_order_events(
    events_only_bundle: Path,
    tmp_path: Path,
) -> None:
    assert {mode.value for mode in FaultMode} == set(FAULT_MODES)

    bundle_dir = _bundle_with_custom_event_specs(
        events_only_bundle,
        tmp_path,
        [
            {"after_call": 2, "text": "Second-call notice"},
            {"after_call": 1, "text": "First-call notice A"},
            {"after_call": 1, "text": "First-call notice B"},
        ],
    )
    runner = PackageTaskRunner.from_sealed_release(
        bundle_dir / ENVIRONMENT_RELEASE_ARCHIVE,
        suite_archive=bundle_dir / SUITE_RELEASE_ARCHIVE,
    )
    try:
        episode = runner.open_episode("train-000")
        try:
            assert episode.speech_tool is None
            with pytest.raises(BenchError, match="Persona speech tool"):
                episode.say("hello")

            step_1 = episode.call_tool("find_parcel", {"parcel_id": "P0"})
            assert step_1.error is False
            assert step_1.metadata["events"] == [
                "First-call notice A",
                "First-call notice B",
            ]

            step_2 = episode.call_tool("find_parcel", {"parcel_id": "P1"})
            assert step_2.error is False
            assert step_2.metadata["events"] == ["Second-call notice"]
        finally:
            episode.close()
    finally:
        runner.close()


def test_sealed_scenario_top_level_persona_travels_in_task_data_and_metadata(
    combined_bundle: Path,
    tmp_path: Path,
) -> None:
    runner = PackageTaskRunner.from_sealed_release(
        combined_bundle / ENVIRONMENT_RELEASE_ARCHIVE,
        suite_archive=combined_bundle / SUITE_RELEASE_ARCHIVE,
    )
    try:
        env_files, suite_files = runner.build_sealed_world_files()
    finally:
        runner.close()

    # Inject a top-level persona descriptor into a sealed scenario.json and reseal.
    scenario_key = "scenarios/train-000/scenario.json"
    scenario_payload = json.loads(env_files[scenario_key].decode("utf-8"))
    scenario_payload["persona"] = {"customer_name": "Dana", "tone": "urgent"}
    patched_bytes = (json.dumps(scenario_payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    env_files[scenario_key] = patched_bytes
    suite_files[scenario_key] = patched_bytes

    env_tar = tmp_path / "persona_meta_env.tar.gz"
    suite_tar = tmp_path / "persona_meta_suite.tar.gz"
    _write_reproducible_tar_gz(env_tar, env_files)
    _write_reproducible_tar_gz(suite_tar, suite_files)

    reloaded = PackageTaskRunner.from_sealed_release(env_tar, suite_archive=suite_tar)
    try:
        spec = next(t for t in reloaded.list_tasks(split="train") if t.task_id == "train-000")
        assert spec.metadata["task_persona"] == {"customer_name": "Dana", "tone": "urgent"}
        assert reloaded._agent_tasks["train-000"].data["persona"] == {
            "customer_name": "Dana",
            "tone": "urgent",
        }
    finally:
        reloaded.close()
