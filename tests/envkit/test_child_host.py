"""Tests for the isolated package child (`envkit/child.py`) and its host (`envkit/host.py`)."""

from __future__ import annotations

import ast
import base64
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Annotated, Any

import pytest
from pydantic import Field

from fi.alk.envkit import child as child_module
from fi.alk.envkit import host as host_module
from fi.alk.envkit.host import (
    MAX_CHILD_SOURCE_BYTES,
    MAX_UNPACKED_PACKAGE_BYTES,
    ChildRole,
    GradingStatus,
    IsolationError,
    IsolationMode,
    LifecycleError,
    PackageChildError,
    PackageHost,
    PackagePayload,
    ToolInvocationError,
    VerificationOutcome,
    _ManagedChild,
    child_program_source,
    contracts_module_source,
    resolve_isolation_mode,
    strip_task_private,
)
from fi.alk.envkit.manifest import load_manifest
from fi.alk.envkit.package import PackageSizeError, pack
from fi.alk.extensions import Evidence, FinishedRun, Task, ToolCall, World, tool
from fi.alk.harness.releases import ToolDefinition
from fi.alk.harness.world import handler_host

LINUX_NAMESPACE_DOCKERFILE = (
    Path(__file__).parent / "linux_namespace" / "Dockerfile"
)
REPO_ROOT = Path(__file__).resolve().parents[2]
IN_CONTAINER_ENV = "ALK_ENVKIT_NS_IN_CONTAINER"

_BASE_MANIFEST = """\
schema = "futureagi.env-package.v1"
api = "1"
name = "@acme/parcel-desk"
version = "1.0.0"
kind = "python_wheel"
title = "Parcel desk"
summary = "Reroute parcels without breaking delivery rules."
domain = "operations_simulation"
modalities = ["text", "tool"]
withheld = ["src/parcel_desk/held/**"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
holder = "Acme Corp"
source_url = "https://acme.example/parcel-desk"
notice = "NOTICE"

[entrypoints]
world = "parcel_desk.world:ParcelDesk"
tasks = "parcel_desk.held.tasks:Tasks"
verifier = "parcel_desk.held.verify:Held"
reference = "parcel_desk.held.verify:Solve"
{extra_entrypoints}

[splits]
train = 2
test = 1

[limits]
max_turns = 10
call_timeout_seconds = 10
memory_mb = 512
"""

_WORLD_SOURCE = """\
from __future__ import annotations

import importlib
import os
from pathlib import Path
from typing import Literal

from fi.alk.extensions import Event, EventSource, Persona, Task, ToolPack, World, tool


class ParcelDesk(World):
    def reset(self, task: Task, seed: int) -> None:
        self.task = task
        self.seed = seed
        self.seen_private = dict(task.private)
        self.parcels = {one["id"]: dict(one) for one in task.data["parcels"]}
        self.closed = False
        print("stdout noise from world.reset must not break json lines")

    def tools(self, task: Task):
        return task.data.get("allowed_tools")

    @tool
    def find_parcel(self, parcel_id: str) -> dict:
        \"\"\"Look up one parcel by id.\"\"\"
        print(f"looking up {parcel_id}")
        return self.parcels.get(parcel_id) or {"error": "no such parcel"}

    @tool(writes=True)
    def reroute(
        self,
        parcel_id: str,
        address: str,
        priority: Literal["standard", "rush"] = "standard",
    ) -> dict:
        \"\"\"Send a parcel to another address. Delivered parcels cannot move.\"\"\"
        parcel = self.parcels.get(parcel_id)
        if parcel is None or parcel["status"] == "delivered":
            return {"error": "cannot reroute"}
        parcel["address"] = address
        parcel["priority"] = priority
        return parcel

    @tool
    def inspect_sandbox(self) -> dict:
        \"\"\"Report what the world child can observe inside its sandbox.\"\"\"
        held_import_error = None
        try:
            importlib.import_module("parcel_desk.held.verify")
        except Exception as exc:
            held_import_error = type(exc).__name__

        harness_import_error = None
        try:
            importlib.import_module("fi.alk.harness.world.handler_host")
        except Exception as exc:
            harness_import_error = type(exc).__name__

        pkg_root = Path(__file__).resolve().parents[2]
        visible_files = sorted(
            path.relative_to(pkg_root).as_posix()
            for path in pkg_root.rglob("*")
            if path.is_file()
        )
        return {
            "seen_private": self.seen_private,
            "held_import_error": held_import_error,
            "harness_import_error": harness_import_error,
            "visible_files": visible_files,
            "pid": os.getpid(),
            "canary_env": os.environ.get("ALK_ENVKIT_PARENT_CANARY"),
        }

    def state(self) -> dict:
        return {"parcels": self.parcels, "seed": self.seed}

    def close(self) -> None:
        self.closed = True


class ExtraTools(ToolPack):
    @tool(writes=True)
    def mark_delivered(self, parcel_id: str) -> dict:
        \"\"\"Mark an existing parcel as delivered.\"\"\"
        parcel = self.world.parcels.get(parcel_id)
        if parcel is None:
            return {"error": "no such parcel"}
        parcel["status"] = "delivered"
        return parcel


class ParcelEvents(EventSource):
    def events(self, task: Task, seed: int):
        return [
            Event(
                after_call=1,
                text=f"private_len={len(task.private)} seed={seed}",
                fault="unavailable",
                tool="find_parcel",
            )
        ]


class ParcelPersona(Persona):
    def opening(self) -> str:
        return "Hello, please help reroute my parcel."

    def reply(self, agent_text: str) -> str:
        return f"Thanks for saying: {agent_text}"

    def close(self) -> None:
        return None
"""

_TASKS_SOURCE = """\
from __future__ import annotations

from fi.alk.extensions import Task, TaskSource


class Tasks(TaskSource):
    def splits(self):
        return {"train": 2, "test": 1}

    def task(self, split: str, index: int) -> Task:
        parcels = [
            {"id": "P0", "status": "moving", "address": "10 Oak Road"},
            {"id": "P1", "status": "delivered", "address": "20 Pine Road"},
        ]
        target = "P0"
        address = f"{100 + index} Elm Street"
        expected = {
            "P0": {
                "id": "P0",
                "status": "moving",
                "address": address,
                "priority": "standard",
            },
            "P1": {"id": "P1", "status": "delivered", "address": "20 Pine Road"},
        }
        return Task(
            id=f"{split}-{index:03d}",
            split=split,
            prompt=f"Please send parcel {target} to {address}.",
            data={"parcels": parcels},
            private={
                "expected": expected,
                "id": target,
                "address": address,
                "secret_token": "withheld-secret-answer-42",
            },
        )
"""

_VERIFY_SOURCE = """\
from __future__ import annotations

from pathlib import Path

from fi.alk.extensions import Evidence, EvidenceVerifier, FinishedRun, Reference, Task


class Held(EvidenceVerifier):
    def verify(self, run: FinishedRun) -> Evidence:
        print("stdout noise from verifier.verify must not break json lines")
        want = run.task.private["expected"]
        solution_file = Path(__file__).resolve().parents[3] / "solution" / "oracle.txt"
        has_solution_file = solution_file.is_file()
        matched = run.state.get("parcels") == want and has_solution_file
        return Evidence(
            passed=matched,
            world_state={
                "parcels": run.state.get("parcels"),
                "has_solution_file": has_solution_file,
            },
            components={"exact_match": 1.0 if matched else 0.0},
            reason="matched" if matched else "parcels did not match expected state",
        )


class Solve(Reference):
    def solve(self, task: Task, call) -> None:
        found = call("find_parcel", parcel_id=task.private["id"])
        assert found["id"] == task.private["id"]
        call(
            "reroute",
            parcel_id=task.private["id"],
            address=task.private["address"],
        )
"""


def _write(root: Path, rel: str, text: str) -> Path:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


def _build_parcel_package(
    root: Path,
    *,
    world_source: str = _WORLD_SOURCE,
    tasks_source: str = _TASKS_SOURCE,
    verify_source: str = _VERIFY_SOURCE,
    with_optional_hooks: bool = False,
) -> Path:
    extra_lines: list[str] = []
    if with_optional_hooks:
        extra_lines.append('tools = ["parcel_desk.world:ExtraTools"]')
        extra_lines.append('events = "parcel_desk.world:ParcelEvents"')
        extra_lines.append('persona = "parcel_desk.world:ParcelPersona"')
    manifest_text = _BASE_MANIFEST.format(
        extra_entrypoints="\n".join(extra_lines),
    )
    _write(root, "alk-env.toml", manifest_text)
    _write(root, "NOTICE", "Copyright Acme Corp\n")
    _write(root, "src/parcel_desk/__init__.py", "")
    _write(root, "src/parcel_desk/world.py", world_source)
    _write(root, "src/parcel_desk/held/__init__.py", "")
    _write(root, "src/parcel_desk/held/tasks.py", tasks_source)
    _write(root, "src/parcel_desk/held/verify.py", verify_source)
    _write(root, "solution/oracle.txt", "WITHHELD_SOLUTION_MARKER\n")
    _write(root, "answers.json", '{"train-000": "WITHHELD_ANSWER"}\n')
    return root


def _collect_imported_root_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                roots.add(alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                roots.add("<relative>")
            elif node.module:
                roots.add(node.module.split(".", 1)[0])
    return roots


# --- Static child.py & protocol invariants -------------------------------------------


def test_child_py_is_stdlib_only_no_pickle_and_under_100_kib() -> None:
    child_path = Path(child_module.__file__).resolve()
    host_path = child_path.with_name("host.py")

    child_size = child_path.stat().st_size
    assert child_size < MAX_CHILD_SOURCE_BYTES, (
        f"child.py is {child_size} bytes, must stay under {MAX_CHILD_SOURCE_BYTES}"
    )

    child_imports = _collect_imported_root_modules(child_path)
    allowed_stdlib = set(sys.stdlib_module_names) | {"__future__"}
    non_stdlib = sorted(child_imports - allowed_stdlib)
    assert non_stdlib == [], f"child.py imports non-stdlib modules: {non_stdlib}"

    forbidden_serializers = {"pickle", "_pickle", "cPickle", "marshal", "shelve"}
    assert child_imports.isdisjoint(forbidden_serializers)
    assert _collect_imported_root_modules(host_path).isdisjoint(forbidden_serializers)


def test_child_py_does_not_reimplement_extension_contracts_or_schema_builder() -> None:
    child_path = Path(child_module.__file__).resolve()
    tree = ast.parse(child_path.read_text(encoding="utf-8"), filename=str(child_path))

    defined_classes = {
        node.name for node in ast.walk(tree) if isinstance(node, ast.ClassDef)
    }
    defined_functions = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }

    duplicate_contract_classes = {
        "ToolSpec",
        "Task",
        "ToolCall",
        "World",
        "ToolPack",
        "TaskSource",
        "Event",
        "EventSource",
        "Persona",
        "FinishedRun",
        "Evidence",
        "EvidenceVerifier",
        "Reference",
    }
    duplicate_schema_functions = {
        "_annotation_to_json_schema",
        "_build_tool_spec",
        "tool",
    }

    assert sorted(defined_classes & duplicate_contract_classes) == []
    assert sorted(defined_functions & duplicate_schema_functions) == []


# --- Isolation mode & hosted enforcement --------------------------------------------


@pytest.mark.parametrize(
    "bad_mode",
    ["process", "in-process", "none", "off", "docker"],
)
def test_hosted_mode_refuses_any_isolation_other_than_namespace(
    bad_mode: str,
) -> None:
    with pytest.raises(IsolationError):
        resolve_isolation_mode(
            hosted=True,
            environ={"ALK_HANDLER_ISOLATION": bad_mode},
        )
    with pytest.raises(IsolationError):
        resolve_isolation_mode(
            environ={
                "ALK_HOSTED_EXECUTION": "1",
                "ALK_HANDLER_ISOLATION": bad_mode,
            },
        )
    # Fail closed even if hosted=False is passed inside a hosted process.
    with pytest.raises(IsolationError):
        resolve_isolation_mode(
            hosted=False,
            environ={
                "ALK_HOSTED_EXECUTION": "1",
                "ALK_HANDLER_ISOLATION": bad_mode,
            },
        )


def test_hosted_mode_accepts_namespace_and_blank_as_namespace() -> None:
    assert (
        resolve_isolation_mode(
            hosted=True,
            environ={"ALK_HANDLER_ISOLATION": "namespace"},
        )
        is IsolationMode.NAMESPACE
    )
    assert (
        resolve_isolation_mode(hosted=True, environ={})
        is IsolationMode.NAMESPACE
    )
    assert (
        resolve_isolation_mode(
            environ={"ALK_HOSTED_EXECUTION": "1", "ALK_HANDLER_ISOLATION": "namespace"}
        )
        is IsolationMode.NAMESPACE
    )


def test_local_mode_defaults_to_process_and_refuses_in_process() -> None:
    assert resolve_isolation_mode(hosted=False, environ={}) is IsolationMode.PROCESS
    assert (
        resolve_isolation_mode(
            hosted=False,
            environ={"ALK_HANDLER_ISOLATION": "process"},
        )
        is IsolationMode.PROCESS
    )
    assert (
        resolve_isolation_mode(
            hosted=False,
            environ={"ALK_HANDLER_ISOLATION": "namespace"},
        )
        is IsolationMode.NAMESPACE
    )
    with pytest.raises(IsolationError):
        resolve_isolation_mode(
            hosted=False,
            environ={"ALK_HANDLER_ISOLATION": "in-process"},
        )
    with pytest.raises(IsolationError):
        resolve_isolation_mode(
            hosted=False,
            environ={"ALK_HANDLER_ISOLATION": "unknown"},
        )


def test_hosted_package_host_refuses_process_mode_before_spawning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pkg_dir = _build_parcel_package(tmp_path / "pkg")
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    with pytest.raises(IsolationError):
        PackageHost.from_directory(pkg_dir, hosted=True)


# --- World child blindness, tools, ToolPack, EventSource, Persona --------------------


def test_world_child_blind_to_withheld_files_and_task_private(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pkg_dir = _build_parcel_package(tmp_path / "pkg", with_optional_hooks=True)
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    monkeypatch.setenv("ALK_ENVKIT_PARENT_CANARY", "secret-host-env-value")

    host = PackageHost.from_directory(pkg_dir, hosted=False)
    try:
        with host.open_verifier() as verifier:
            assert verifier.splits() == {"train": 2, "test": 1}
            full_task = verifier.task("train", 0)
        assert full_task.private["secret_token"] == "withheld-secret-answer-42"

        stripped = strip_task_private(full_task)
        assert stripped.private == {}
        assert full_task.private["secret_token"] == "withheld-secret-answer-42"

        with host.open_world() as world:
            world_tools = world.reset(full_task, seed=7)
            tool_names = [spec.name for spec in world_tools]
            assert set(tool_names) == {
                "find_parcel",
                "reroute",
                "inspect_sandbox",
                "mark_delivered",
            }
            for spec in world_tools:
                ToolDefinition.model_validate(spec.model_dump(mode="json"))

            probe = world.call_tool("inspect_sandbox", {})
            assert probe["seen_private"] == {}
            assert probe["held_import_error"] == "ModuleNotFoundError"
            assert probe["harness_import_error"] == "ModuleNotFoundError"
            assert probe["pid"] != os.getpid()
            assert probe["canary_env"] is None
            for rel_path in probe["visible_files"]:
                assert "held/" not in rel_path
                assert not rel_path.startswith("solution/")
                assert rel_path != "answers.json"

            # ToolPack tool mutates world state visible to world.state().
            delivered = world.call_tool("mark_delivered", {"parcel_id": "P0"})
            assert delivered["status"] == "delivered"
            assert world.state()["parcels"]["P0"]["status"] == "delivered"

            # EventSource receives stripped task.private and validated faults.
            events = world.events(full_task, seed=7)
            assert len(events) == 1
            assert events[0].after_call == 1
            assert events[0].text == "private_len=0 seed=7"
            assert events[0].fault == "unavailable"
            assert events[0].tool == "find_parcel"

            # Persona hooks work inside the world child.
            assert world.persona_opening() == "Hello, please help reroute my parcel."
            assert world.persona_reply("Done!") == "Thanks for saying: Done!"
    finally:
        host.close()


def test_world_per_task_tool_masking_and_withheld_import_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    pkg_dir = _build_parcel_package(tmp_path / "pkg")
    masked_task = Task(
        id="train-000",
        split="train",
        prompt="Only look up parcels.",
        data={
            "parcels": [{"id": "P0", "status": "moving", "address": "10 Oak Road"}],
            "allowed_tools": ["find_parcel"],
        },
        private={"secret": "must-not-cross"},
    )
    with PackageHost.from_directory(pkg_dir, hosted=False) as host:
        with host.open_world() as world:
            active = world.reset(masked_task, seed=1)
            assert [spec.name for spec in active] == ["find_parcel"]
            assert world.call_tool("find_parcel", {"parcel_id": "P0"})["id"] == "P0"
            with pytest.raises(ToolInvocationError):
                world.call_tool(
                    "reroute",
                    {"parcel_id": "P0", "address": "999 Elm Street"},
                )

    bad_world_dir = _build_parcel_package(
        tmp_path / "bad_world",
        world_source=(
            "from parcel_desk.held.verify import Held\n"
            "from fi.alk.extensions import World\n"
            "class ParcelDesk(World):\n"
            "    def reset(self, task, seed): pass\n"
            "    def state(self): return {}\n"
        ),
    )
    with PackageHost.from_directory(bad_world_dir, hosted=False) as bad_host:
        with pytest.raises(PackageChildError):
            bad_host.open_world()


def test_isolated_child_tool_schema_matches_public_decorator_with_numeric_bounds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")

    class _PublicBoundedWorld(World):
        def reset(self, task: Task, seed: int) -> None:
            return None

        def state(self) -> dict[str, Any]:
            return {}

        @tool(writes=True)
        def set_quota(
            self,
            count: Annotated[int, Field(ge=1, le=100)],
            weight: Annotated[float, Field(gt=0.0, lt=50.0, multiple_of=0.5)] = 2.5,
        ) -> dict[str, int | float]:
            """Update quota bounds for a parcel route."""
            return {"count": count, "weight": weight}

    expected_spec = _PublicBoundedWorld.set_quota.__alk_tool__

    bounded_world_source = """\
from __future__ import annotations

import importlib
from typing import Annotated

from pydantic import Field

from fi.alk.extensions import Task, World, tool


class ParcelDesk(World):
    def reset(self, task: Task, seed: int) -> None:
        self.quota = {}

    @tool(writes=True)
    def set_quota(
        self,
        count: Annotated[int, Field(ge=1, le=100)],
        weight: Annotated[float, Field(gt=0.0, lt=50.0, multiple_of=0.5)] = 2.5,
    ) -> dict[str, int | float]:
        \"\"\"Update quota bounds for a parcel route.\"\"\"
        self.quota = {"count": count, "weight": weight}
        return self.quota

    @tool
    def check_blocked_imports(self) -> dict[str, str | None]:
        \"\"\"Verify non-extension fi.* imports stay blocked inside the child.\"\"\"
        blocked = {}
        for mod_name in ("fi.alk.harness.world.handler_host", "fi.alk.envkit.host"):
            try:
                importlib.import_module(mod_name)
                blocked[mod_name] = None
            except Exception as exc:
                blocked[mod_name] = type(exc).__name__
        return blocked

    def state(self) -> dict:
        return {"quota": self.quota}
"""
    pkg_dir = _build_parcel_package(
        tmp_path / "bounded_pkg",
        world_source=bounded_world_source,
    )
    task = Task(id="train-000", split="train", prompt="Set quota.", data={}, private={})

    with PackageHost.from_directory(pkg_dir, hosted=False) as host:
        with host.open_world() as world:
            init_specs = {spec.name: spec for spec in world.tools}
            reset_specs = {spec.name: spec for spec in world.reset(task, seed=0)}

            for specs in (init_specs, reset_specs):
                child_spec = specs["set_quota"]
                assert child_spec == expected_spec
                assert child_spec.model_dump(mode="json") == expected_spec.model_dump(
                    mode="json"
                )
                assert child_spec.parameters == expected_spec.parameters
                assert child_spec.returns == expected_spec.returns

                count_schema = child_spec.parameters["properties"]["count"]
                assert count_schema["type"] == "integer"
                assert count_schema["minimum"] == 1
                assert count_schema["maximum"] == 100

                weight_schema = child_spec.parameters["properties"]["weight"]
                assert weight_schema["type"] == "number"
                assert weight_schema["exclusiveMinimum"] == 0.0
                assert weight_schema["exclusiveMaximum"] == 50.0
                assert weight_schema["multipleOf"] == 0.5
                assert weight_schema["default"] == 2.5

            assert world.call_tool("set_quota", {"count": 42, "weight": 3.5}) == {
                "count": 42,
                "weight": 3.5,
            }
            blocked = world.call_tool("check_blocked_imports", {})
            assert blocked == {
                "fi.alk.harness.world.handler_host": "ModuleNotFoundError",
                "fi.alk.envkit.host": "ModuleNotFoundError",
            }


# --- Lifecycle ordering: verifier starts strictly after world child is dead ----------


def test_verifier_child_refused_while_world_alive_and_starts_after_death(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    pkg_dir = _build_parcel_package(tmp_path / "pkg")

    with PackageHost.from_directory(pkg_dir, hosted=False) as host:
        task = host.load_task("train", 0)
        world = host.open_world()
        world.reset(task, seed=0)
        world_pid = world.pid
        assert world.is_alive
        assert world_pid is not None

        finished_run = FinishedRun(
            task=task,
            state=world.state(),
            calls=(),
            messages=(),
        )
        with pytest.raises(LifecycleError):
            host.open_verifier()
        with pytest.raises(LifecycleError):
            host.verify_episode(finished_run)

        host.close_world()
        assert not world.is_alive
        assert host.last_world_closed_at is not None

        outcome = host.verify_episode(finished_run)
        assert host.last_verifier_started_at is not None
        assert host.last_verifier_started_at >= host.last_world_closed_at
        assert outcome.grading_status is GradingStatus.GRADED
        assert outcome.passed is False
        assert outcome.reward == 0.0


def test_nop_and_reference_episodes_and_packed_archive_loading(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    pkg_dir = _build_parcel_package(tmp_path / "pkg")
    packed = pack(pkg_dir, tmp_path / "dist")

    for host in (
        PackageHost.from_directory(pkg_dir, hosted=False),
        PackageHost.from_packed(packed, hosted=False),
        PackageHost.from_archive(packed.archive_path, hosted=False),
    ):
        with host:
            task = host.load_task("train", 0)
            nop_result = host.run_nop_episode(task, seed=3)
            assert not host.world_alive
            assert not host.verifier_alive
            assert host.last_world_closed_at is not None
            assert host.last_verifier_started_at is not None
            assert host.last_verifier_started_at >= host.last_world_closed_at
            assert nop_result.outcome.grading_status is GradingStatus.GRADED
            assert nop_result.outcome.passed is False
            assert nop_result.outcome.reward == 0.0

            ref_result = host.run_reference_episode(task, seed=3)
            assert not host.world_alive
            assert not host.verifier_alive
            assert host.last_verifier_started_at >= host.last_world_closed_at
            assert ref_result.reference_error is None
            assert len(ref_result.run.calls) == 2
            assert ref_result.outcome.grading_status is GradingStatus.GRADED
            assert ref_result.outcome.passed is True
            assert ref_result.outcome.reward == 1.0
            assert ref_result.outcome.evidence is not None
            assert ref_result.outcome.evidence.world_state["has_solution_file"] is True


# --- Verifier failures always produce ungraded (reward: null) -----------------------


@pytest.mark.parametrize(
    ("case_name", "verify_body", "expect_timeout", "expect_errored"),
    [
        (
            "raises_runtime_error",
            'raise RuntimeError("verifier exploded")',
            False,
            True,
        ),
        (
            "calls_sys_exit",
            "import sys\nsys.exit(2)",
            False,
            True,
        ),
        (
            "crashes_os_exit",
            "import os\nos._exit(1)",
            False,
            True,
        ),
        (
            "times_out",
            "import time\ntime.sleep(5)\nreturn Evidence(passed=True)",
            True,
            True,
        ),
        (
            "returns_none",
            "return None",
            False,
            True,
        ),
        (
            "returns_evidence_passed_none",
            'return Evidence(passed=None, reason="could not measure")',
            False,
            False,
        ),
        (
            "returns_string_junk",
            'return "passed"',
            False,
            True,
        ),
        (
            "returns_dict_with_forged_reward",
            'return {"passed": True, "reward": 1.0}',
            False,
            True,
        ),
        (
            "returns_bool_junk",
            "return True",
            False,
            True,
        ),
        (
            "returns_int_passed_in_evidence",
            "return Evidence(passed=1)",
            False,
            True,
        ),
        (
            "returns_out_of_range_component",
            'return Evidence(passed=True, components={"score": 1.5})',
            False,
            True,
        ),
        (
            "returns_nan_component",
            'return Evidence(passed=True, components={"score": float("nan")})',
            False,
            True,
        ),
        (
            "returns_non_json_world_state",
            'return Evidence(passed=True, world_state={"bad": {1, 2}})',
            False,
            True,
        ),
    ],
)
def test_verifier_failure_modes_return_ungraded_null_reward(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case_name: str,
    verify_body: str,
    expect_timeout: bool,
    expect_errored: bool,
) -> None:
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    indented = "\n".join(f"        {line}" for line in verify_body.splitlines())
    verify_source = (
        "from fi.alk.extensions import Evidence, EvidenceVerifier, Reference\n\n"
        "class Held(EvidenceVerifier):\n"
        "    def verify(self, run):\n"
        f"{indented}\n\n"
        "class Solve(Reference):\n"
        "    def solve(self, task, call):\n"
        "        pass\n"
    )
    pkg_dir = _build_parcel_package(
        tmp_path / case_name,
        verify_source=verify_source,
    )
    with PackageHost.from_directory(
        pkg_dir,
        hosted=False,
        verify_timeout=0.4 if expect_timeout else 10.0,
    ) as host:
        task = host.load_task("train", 0)
        run = FinishedRun(task=task, state={}, calls=(), messages=())
        outcome = host.verify_episode(run)

    assert isinstance(outcome, VerificationOutcome)
    assert outcome.grading_status is GradingStatus.UNGRADED
    assert outcome.passed is None
    assert outcome.reward is None
    assert outcome.timed_out is expect_timeout
    assert outcome.errored is expect_errored

    serialized = json.loads(json.dumps(outcome.to_dict(), allow_nan=False))
    assert serialized["grading_status"] == "ungraded"
    assert serialized["passed"] is None
    assert serialized["reward"] is None


def test_verifier_crash_on_import_is_ungraded_and_forged_reward_ignored(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")

    # Crash at import time inside verifier module -> ungraded, reward None.
    crash_dir = _build_parcel_package(
        tmp_path / "crash_import",
        verify_source="import os\nos._exit(1)\n",
    )
    task = Task(id="train-000", split="train", prompt="test", data={}, private={})
    run = FinishedRun(task=task, state={}, calls=(), messages=())
    with PackageHost.from_directory(crash_dir, hosted=False) as crash_host:
        crash_outcome = crash_host.verify_episode(run)
    assert crash_outcome.grading_status is GradingStatus.UNGRADED
    assert crash_outcome.passed is None
    assert crash_outcome.reward is None
    assert crash_outcome.errored is True

    # Verifier trying to inject a reward attribute cannot override terminal_verdict.
    forged_dir = _build_parcel_package(
        tmp_path / "forged_reward",
        verify_source=(
            "from fi.alk.extensions import Evidence, EvidenceVerifier, Reference\n\n"
            "class Held(EvidenceVerifier):\n"
            "    def verify(self, run):\n"
            "        ev = Evidence(passed=False, reason='failed')\n"
            "        object.__setattr__(ev, 'reward', 999.0)\n"
            "        return ev\n\n"
            "class Solve(Reference):\n"
            "    def solve(self, task, call): pass\n"
        ),
    )
    with PackageHost.from_directory(forged_dir, hosted=False) as forged_host:
        forged_outcome = forged_host.verify_episode(run)
    assert forged_outcome.grading_status is GradingStatus.GRADED
    assert forged_outcome.passed is False
    assert forged_outcome.reward == 0.0


# --- 64 MiB unpacked payload limit & path safety ------------------------------------


def test_host_enforces_64_mib_unpacked_limit(tmp_path: Path) -> None:
    pkg_dir = _build_parcel_package(tmp_path / "pkg")
    manifest = load_manifest(pkg_dir)
    oversized = b"x" * (MAX_UNPACKED_PACKAGE_BYTES + 1)

    with pytest.raises(PackageSizeError):
        PackagePayload(
            manifest=manifest,
            world_files={"alk-env.toml": b"x", "blob.bin": oversized},
            verifier_files={"alk-env.toml": b"x", "blob.bin": oversized},
        )

    with pytest.raises(PackageSizeError):
        PackagePayload.from_directory(pkg_dir, max_unpacked_bytes=16)


def test_child_enforces_64_mib_unpacked_limit_and_path_safety_directly() -> None:
    raw_child = handler_host._Child("process", program=child_program_source())
    try:
        deadline = time.monotonic() + 30.0
        ready = raw_child.receive(deadline)
        assert ready.get("ready") is True

        # Missing contracts_source must be rejected without wedging the session.
        raw_child.send(
            {
                "op": "init_begin",
                "role": ChildRole.WORLD.value,
                "max_unpacked_bytes": MAX_UNPACKED_PACKAGE_BYTES,
                "entrypoints": {"world": "parcel_desk.world:ParcelDesk"},
            }
        )
        missing_contracts_reply = raw_child.receive(deadline)
        assert missing_contracts_reply["ok"] is False
        assert missing_contracts_reply["code"] == "protocol_error"

        # Even if a caller asks for > 64 MiB, child.py caps at its 64 MiB hard limit.
        raw_child.send(
            {
                "op": "init_begin",
                "role": ChildRole.WORLD.value,
                "max_unpacked_bytes": MAX_UNPACKED_PACKAGE_BYTES * 2,
                "entrypoints": {"world": "parcel_desk.world:ParcelDesk"},
                "contracts_source": contracts_module_source(),
            }
        )
        assert raw_child.receive(deadline)["ok"] is True

        # Path traversal and reserved `fi/` namespace must be refused by child.py.
        for bad_path in ("../escape.py", "/abs.py", "fi/evil.py", "src/fi/evil.py"):
            raw_child.send(
                {
                    "op": "init_files",
                    "files": [
                        {
                            "path": bad_path,
                            "content_b64": base64.b64encode(b"x=1\n").decode("ascii"),
                            "append": False,
                        }
                    ],
                }
            )
            reply = raw_child.receive(deadline)
            assert reply["ok"] is False

        # Stream 65 MiB across 65 x 1 MiB chunks -> must fail once crossing 64 MiB.
        one_mib_b64 = base64.b64encode(b"a" * (1024 * 1024)).decode("ascii")
        rejected: dict[str, Any] | None = None
        for index in range(65):
            raw_child.send(
                {
                    "op": "init_files",
                    "files": [
                        {
                            "path": f"blobs/part_{index:02d}.bin",
                            "content_b64": one_mib_b64,
                            "append": False,
                        }
                    ],
                }
            )
            reply = raw_child.receive(deadline)
            if not reply["ok"]:
                rejected = reply
                break
        assert rejected is not None
        assert rejected["code"] == "package_too_large"
    finally:
        raw_child.close()


# --- PID namespace lifecycle & host unit tests --------------------------------------


class _FakeProcess:
    def __init__(
        self,
        *,
        pid: int,
        events: list[str],
        exit_on_close_wait: bool = True,
        exit_on_terminate: bool = True,
    ) -> None:
        self.pid = pid
        self._events = events
        self._exit_on_close_wait = exit_on_close_wait
        self._exit_on_terminate = exit_on_terminate
        self._returncode: int | None = None
        self._terminated: bool = False

    def poll(self) -> int | None:
        return self._returncode

    def terminate(self) -> None:
        self._events.append("terminate")
        self._terminated = True

    def kill(self) -> None:
        self._events.append("kill")
        self._returncode = -9

    def wait(self, timeout: float | None = None) -> int:
        if self._returncode is not None:
            return self._returncode
        if self._terminated:
            self._events.append("wait_after_terminate")
            if self._exit_on_terminate:
                self._returncode = 137
                return self._returncode
            raise subprocess.TimeoutExpired(cmd="fake", timeout=timeout or 0.0)
        self._events.append("wait_graceful")
        if self._exit_on_close_wait:
            self._returncode = 0
            return self._returncode
        raise subprocess.TimeoutExpired(cmd="fake", timeout=timeout or 0.0)


class _FakeRawChild:
    def __init__(
        self,
        *,
        pid: int,
        replies: list[dict[str, Any] | BaseException],
        events: list[str],
        exit_on_close_wait: bool = True,
        exit_on_terminate: bool = True,
    ) -> None:
        self.process = _FakeProcess(
            pid=pid,
            events=events,
            exit_on_close_wait=exit_on_close_wait,
            exit_on_terminate=exit_on_terminate,
        )
        self._replies = list(replies)
        self._events = events
        self.sent_messages: list[dict[str, Any]] = []
        self.closed = False

    def send(self, message: dict[str, Any]) -> None:
        self.sent_messages.append(message)
        self._events.append(f"send:{message.get('op')}")

    def receive(self, deadline: float) -> dict[str, Any]:
        del deadline
        if not self._replies:
            raise handler_host.HandlerHostError("unexpected EOF in fake child")
        item = self._replies.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def close(self) -> None:
        self.closed = True
        self._events.append("child_close")
        if self.process.poll() is None:
            self.process.kill()


def test_namespace_managed_child_enters_pid_namespace_and_tracks_init_pid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    supervisor_pid = os.getpid() + 1000
    init_pid = os.getpid() + 2000
    fake_raw = _FakeRawChild(
        pid=supervisor_pid,
        replies=[
            {"ready": True, "pid": supervisor_pid},
            {
                "ok": True,
                "pid": 1,
                "init_pid": init_pid,
                "pid_namespace": True,
                "proc_mounted": True,
            },
            {"ok": True},
            {"ok": True, "tools": []},
            {"ok": True},
        ],
        events=events,
    )
    monkeypatch.setattr(handler_host, "_Child", lambda *_args, **_kwargs: fake_raw)
    monkeypatch.setattr(host_module, "_is_pid_alive", lambda _pid: False)

    managed = _ManagedChild(
        role=ChildRole.WORLD,
        mode=IsolationMode.NAMESPACE,
        files={},
        entrypoints={"world": "pkg.world:W"},
        max_unpacked_bytes=1024,
        tmp_size="1m",
        startup_timeout=5.0,
        default_timeout=5.0,
    )
    try:
        assert [msg["op"] for msg in fake_raw.sent_messages] == [
            "enter_pid_namespace",
            "init_begin",
            "init_finish",
        ]
        assert managed.namespace_init_pid == init_pid
    finally:
        managed.close()

    assert managed.closed_at is not None
    assert "wait_graceful" in events
    assert "terminate" not in events
    assert "kill" not in events
    assert events.index("send:close") < events.index("wait_graceful")
    assert events.index("wait_graceful") < events.index("child_close")


@pytest.mark.parametrize(
    "bad_reply",
    [
        {"ok": False, "code": "pid_namespace_error", "error": "mount /proc EPERM"},
        {"ok": True, "pid": 2, "init_pid": 999991, "pid_namespace": True, "proc_mounted": True},
        {"ok": True, "pid": True, "init_pid": 999991, "pid_namespace": True, "proc_mounted": True},
        {"ok": True, "pid": 1, "init_pid": 999991, "pid_namespace": False, "proc_mounted": True},
        {"ok": True, "pid": 1, "init_pid": 999991, "pid_namespace": True, "proc_mounted": False},
        {"ok": True, "pid": 1, "init_pid": 0, "pid_namespace": True, "proc_mounted": True},
        {"ok": True, "pid": 1, "init_pid": -5, "pid_namespace": True, "proc_mounted": True},
        {"ok": True, "pid": 1, "init_pid": True, "pid_namespace": True, "proc_mounted": True},
        {"ok": True, "pid": 1, "init_pid": "999991", "pid_namespace": True, "proc_mounted": True},
        "same_as_host_pid",
        "same_as_supervisor_pid",
        handler_host.HandlerHostError("broken pipe"),
        handler_host.HandlerTimeout("timed out"),
    ],
)
def test_namespace_managed_child_fails_closed_on_bad_enter_pid_namespace(
    monkeypatch: pytest.MonkeyPatch,
    bad_reply: Any,
) -> None:
    events: list[str] = []
    supervisor_pid = os.getpid() + 1000
    resolved_reply: dict[str, Any] | BaseException
    if bad_reply == "same_as_host_pid":
        resolved_reply = {
            "ok": True,
            "pid": 1,
            "init_pid": os.getpid(),
            "pid_namespace": True,
            "proc_mounted": True,
        }
    elif bad_reply == "same_as_supervisor_pid":
        resolved_reply = {
            "ok": True,
            "pid": 1,
            "init_pid": supervisor_pid,
            "pid_namespace": True,
            "proc_mounted": True,
        }
    else:
        resolved_reply = bad_reply

    fake_raw = _FakeRawChild(
        pid=supervisor_pid,
        replies=[
            {"ready": True, "pid": supervisor_pid},
            resolved_reply,
            {"ok": True},
        ],
        events=events,
    )
    monkeypatch.setattr(handler_host, "_Child", lambda *_args, **_kwargs: fake_raw)

    with pytest.raises(IsolationError):
        _ManagedChild(
            role=ChildRole.WORLD,
            mode=IsolationMode.NAMESPACE,
            files={},
            entrypoints={"world": "pkg.world:W"},
            max_unpacked_bytes=1024,
            tmp_size="1m",
            startup_timeout=5.0,
            default_timeout=5.0,
        )

    assert fake_raw.closed is True
    sent_ops = [msg["op"] for msg in fake_raw.sent_messages]
    assert sent_ops[0] == "enter_pid_namespace"
    assert "init_begin" not in sent_ops


def test_managed_child_close_uses_sigterm_before_sigkill_and_verifies_init_dead(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    supervisor_pid = os.getpid() + 1000
    init_pid = os.getpid() + 2000
    fake_raw = _FakeRawChild(
        pid=supervisor_pid,
        replies=[
            {"ready": True, "pid": supervisor_pid},
            {
                "ok": True,
                "pid": 1,
                "init_pid": init_pid,
                "pid_namespace": True,
                "proc_mounted": True,
            },
            {"ok": True},
            {"ok": True, "tools": []},
            handler_host.HandlerTimeout("world.close hung"),
        ],
        events=events,
        exit_on_close_wait=False,
        exit_on_terminate=True,
    )
    monkeypatch.setattr(handler_host, "_Child", lambda *_args, **_kwargs: fake_raw)

    kill_probes: list[tuple[int, int]] = []
    closed_at_during_probe: list[float | None] = []
    managed_ref: list[_ManagedChild] = []

    def _fake_kill(pid: int, sig: int) -> None:
        kill_probes.append((pid, sig))
        events.append(f"probe:{pid}")
        if managed_ref:
            closed_at_during_probe.append(managed_ref[0].closed_at)
        if len(kill_probes) == 1:
            raise PermissionError("still alive under subuid")
        raise ProcessLookupError("reaped")

    monkeypatch.setattr(os, "kill", _fake_kill)
    monkeypatch.setattr(host_module, "_INIT_POLL_INTERVAL_SECONDS", 0.001)

    managed = _ManagedChild(
        role=ChildRole.WORLD,
        mode=IsolationMode.NAMESPACE,
        files={},
        entrypoints={"world": "pkg.world:W"},
        max_unpacked_bytes=1024,
        tmp_size="1m",
        startup_timeout=5.0,
        default_timeout=5.0,
    )
    managed_ref.append(managed)

    managed.close()

    assert managed.closed_at is not None
    assert closed_at_during_probe == [None, None]
    assert kill_probes == [(init_pid, 0), (init_pid, 0)]
    assert "terminate" in events
    assert "kill" not in events
    assert events.index("send:close") < events.index("terminate")
    assert events.index("terminate") < events.index("wait_after_terminate")
    assert events.index("wait_after_terminate") < events.index("child_close")
    assert events.index("child_close") < events.index(f"probe:{init_pid}")


def test_managed_child_close_raises_lifecycle_error_if_init_still_alive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    supervisor_pid = os.getpid() + 1000
    init_pid = os.getpid() + 2000
    fake_raw = _FakeRawChild(
        pid=supervisor_pid,
        replies=[
            {"ready": True, "pid": supervisor_pid},
            {
                "ok": True,
                "pid": 1,
                "init_pid": init_pid,
                "pid_namespace": True,
                "proc_mounted": True,
            },
            {"ok": True},
            {"ok": True, "tools": []},
            handler_host.HandlerTimeout("world.close hung"),
        ],
        events=events,
        exit_on_close_wait=False,
        exit_on_terminate=False,
    )
    monkeypatch.setattr(handler_host, "_Child", lambda *_args, **_kwargs: fake_raw)
    monkeypatch.setattr(host_module, "_INIT_EXIT_TIMEOUT_SECONDS", 0.03)
    monkeypatch.setattr(host_module, "_INIT_POLL_INTERVAL_SECONDS", 0.005)
    monkeypatch.setattr(host_module, "_is_pid_alive", lambda pid: pid == init_pid)

    managed = _ManagedChild(
        role=ChildRole.WORLD,
        mode=IsolationMode.NAMESPACE,
        files={},
        entrypoints={"world": "pkg.world:W"},
        max_unpacked_bytes=1024,
        tmp_size="1m",
        startup_timeout=5.0,
        default_timeout=5.0,
    )

    with pytest.raises(LifecycleError):
        managed.close()

    assert managed.closed_at is None
    assert "terminate" in events
    assert "kill" in events
    assert events.index("terminate") < events.index("kill")


def test_assert_world_dead_refuses_verifier_while_last_world_init_pid_alive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    pkg_dir = _build_parcel_package(tmp_path / "pkg")
    task = Task(id="train-000", split="train", prompt="test", data={}, private={})
    run = FinishedRun(task=task, state={}, calls=(), messages=())

    with PackageHost.from_directory(pkg_dir, hosted=False) as host:
        orphan_init_pid = os.getpid() + 3000
        host._last_world_init_pid = orphan_init_pid

        def _still_alive(pid: int, sig: int) -> None:
            if pid == orphan_init_pid and sig == 0:
                return None
            raise ProcessLookupError

        monkeypatch.setattr(os, "kill", _still_alive)
        with pytest.raises(LifecycleError):
            host.open_verifier()
        with pytest.raises(LifecycleError):
            host.verify_episode(run)

        def _alive_other_uid(pid: int, sig: int) -> None:
            if pid == orphan_init_pid and sig == 0:
                raise PermissionError("owned by subordinate uid")
            raise ProcessLookupError

        monkeypatch.setattr(os, "kill", _alive_other_uid)
        with pytest.raises(LifecycleError):
            host.open_verifier()

        def _gone(pid: int, sig: int) -> None:
            raise ProcessLookupError

        monkeypatch.setattr(os, "kill", _gone)
        host._assert_world_dead()


def test_child_enter_pid_namespace_refused_after_init_and_on_non_linux(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = child_module._ChildSession(
        package_root=tmp_path / "pkg_root",
        proto_in=io.StringIO(""),
        proto_out=io.StringIO(),
    )
    monkeypatch.setattr(child_module.sys, "platform", "darwin")
    non_linux_reply = session.dispatch({"op": "enter_pid_namespace"})
    assert non_linux_reply is not None
    assert non_linux_reply["ok"] is False
    assert non_linux_reply["code"] == "unsupported_platform"

    raw_child = handler_host._Child("process", program=child_program_source())
    try:
        deadline = time.monotonic() + 30.0
        assert raw_child.receive(deadline).get("ready") is True
        raw_child.send(
            {
                "op": "init_begin",
                "role": ChildRole.WORLD.value,
                "max_unpacked_bytes": MAX_UNPACKED_PACKAGE_BYTES,
                "entrypoints": {"world": "parcel_desk.world:ParcelDesk"},
                "contracts_source": contracts_module_source(),
            }
        )
        assert raw_child.receive(deadline)["ok"] is True
        raw_child.send({"op": "enter_pid_namespace"})
        late_reply = raw_child.receive(deadline)
        assert late_reply["ok"] is False
        assert late_reply["code"] == "protocol_error"
    finally:
        raw_child.close()


# --- Linux namespace proof (runs in throwaway container on Ubuntu 24.04 VM) ----------


def _find_pids_with_cmdline_marker(marker: str) -> list[int]:
    encoded_marker = marker.encode("utf-8")
    matches: list[int] = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            cmdline = Path(f"/proc/{entry}/cmdline").read_bytes()
        except OSError:
            continue
        if encoded_marker in cmdline:
            matches.append(int(entry))
    return sorted(matches)


def _wait_for_cmdline_marker(marker: str, *, timeout: float = 5.0) -> list[int]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        found = _find_pids_with_cmdline_marker(marker)
        if found:
            return found
        time.sleep(0.05)
    return []


def _run_direct_namespace_test(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    host_parent_pid = os.getpid()
    assert host_parent_pid > 1, "container test must run with --init so host PID != 1"

    monkeypatch.setenv("ALK_HOSTED_EXECUTION", "1")
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "namespace")
    monkeypatch.setenv("ALK_ENVKIT_PARENT_CANARY", "ns-parent-secret")

    work_dir = Path("/work")
    assert work_dir.is_dir()
    canary_handle = tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        prefix="alk-envkit-canary-",
        dir=work_dir,
        delete=False,
    )
    try:
        canary_handle.write("host-work-secret")
    finally:
        canary_handle.close()
    canary_path = Path(canary_handle.name)

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    listener.settimeout(2.0)
    _, bound_port = listener.getsockname()
    accepted: list[tuple[str, int]] = []

    def _accept_once() -> None:
        try:
            conn, addr = listener.accept()
            accepted.append(addr)
            conn.close()
        except OSError:
            pass

    thread = threading.Thread(target=_accept_once, daemon=True)
    thread.start()

    ns_world_source = _WORLD_SOURCE + f"""

import sys as _sys
import time as _time
from typing import Annotated as _Annotated
from pydantic import Field as _Field


class NsProbeWorld(ParcelDesk):
    def reset(self, task: Task, seed: int) -> None:
        super().reset(task, seed)
        self._hang_on_close = False

    def close(self) -> None:
        if getattr(self, "_hang_on_close", False):
            _time.sleep(60)
        super().close()

    @tool
    def bounded_probe(self, count: _Annotated[int, _Field(ge=1, le=100)]) -> dict:
        \"\"\"Bounded numeric parameter schema check in Linux namespace mode.\"\"\"
        return {{"count": count}}

    @tool
    def probe_namespace(self) -> dict:
        \"\"\"Probe Linux user, mount, PID, and network namespace confinement.\"\"\"
        import socket as _socket

        base = self.inspect_sandbox()
        work_entries = sorted(os.listdir("/work")) if os.path.isdir("/work") else None
        canary_error = None
        try:
            open({str(canary_path)!r}, "rb").read(16)
        except OSError as exc:
            canary_error = type(exc).__name__

        sock = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
        sock.settimeout(1.0)
        loopback_error = None
        try:
            sock.connect(("127.0.0.1", {bound_port}))
        except OSError as exc:
            loopback_error = type(exc).__name__
        finally:
            sock.close()

        no_new_privs = None
        for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("NoNewPrivs:"):
                no_new_privs = line.split(":", 1)[1].strip()
                break
        uid_fields = Path("/proc/self/uid_map").read_text(encoding="utf-8").strip().split()
        outer_uid = int(uid_fields[1]) if len(uid_fields) >= 2 else None

        host_parent_proc_error = None
        try:
            os.stat("/proc/{host_parent_pid}")
        except OSError as exc:
            host_parent_proc_error = type(exc).__name__

        proc_numeric_entries = sorted(
            entry for entry in os.listdir("/proc") if entry.isdigit()
        )
        return {{
            **base,
            "work_entries": work_entries,
            "canary_error": canary_error,
            "loopback_error": loopback_error,
            "no_new_privs": no_new_privs,
            "outer_uid": outer_uid,
            "host_parent_proc_error": host_parent_proc_error,
            "proc_numeric_entries": proc_numeric_entries,
        }}

    @tool(writes=True)
    def spawn_detached_sleeper(self, marker: str) -> dict:
        \"\"\"Start a detached sleeping grandchild via double-fork and setsid.\"\"\"
        first_pid = os.fork()
        if first_pid == 0:
            os.setsid()
            second_pid = os.fork()
            if second_pid == 0:
                devnull_fd = os.open(os.devnull, os.O_RDWR)
                for stdio_fd in (0, 1, 2):
                    os.dup2(devnull_fd, stdio_fd)
                if devnull_fd > 2:
                    os.close(devnull_fd)
                os.closerange(3, 1024)
                os.execv(
                    _sys.executable,
                    [
                        _sys.executable,
                        "-c",
                        f"import time; time.sleep(60)  # {{marker}}",
                    ],
                )
            os._exit(0)
        os.waitpid(first_pid, 0)
        return {{"spawned": True, "marker": marker}}

    @tool(writes=True)
    def arm_hang_on_close(self) -> dict:
        \"\"\"Cause World.close() to hang so graceful shutdown times out.\"\"\"
        self._hang_on_close = True
        return {{"armed": True}}
"""
    pkg_dir = _build_parcel_package(tmp_path / "ns_pkg", world_source=ns_world_source)
    manifest_path = pkg_dir / "alk-env.toml"
    manifest_path.write_text(
        manifest_path.read_text(encoding="utf-8").replace(
            'world = "parcel_desk.world:ParcelDesk"',
            'world = "parcel_desk.world:NsProbeWorld"',
        ),
        encoding="utf-8",
    )

    try:
        # Hosted mode refuses non-namespace isolation.
        monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
        with pytest.raises(IsolationError):
            PackageHost.from_directory(pkg_dir, hosted=True)

        monkeypatch.setenv("ALK_HANDLER_ISOLATION", "namespace")
        with PackageHost.from_directory(pkg_dir, hosted=True) as host:
            assert host.isolation_mode is IsolationMode.NAMESPACE
            task = host.load_task("train", 0)

            # 1. Namespace confinement + private /proc + detached grandchild (normal close).
            world = host.open_world()
            assert world.namespace_init_pid is not None
            assert world.namespace_init_pid != world.pid
            assert world.namespace_init_pid != host_parent_pid
            world_init_pid = world.namespace_init_pid

            ns_tools = {spec.name: spec for spec in world.reset(task, seed=9)}
            bounded_props = ns_tools["bounded_probe"].parameters["properties"]["count"]
            assert bounded_props["minimum"] == 1
            assert bounded_props["maximum"] == 100
            probe = world.call_tool("probe_namespace", {})
            assert probe["pid"] == 1
            assert probe["host_parent_proc_error"] == "FileNotFoundError"
            assert probe["proc_numeric_entries"] == ["1"]
            assert probe["seen_private"] == {}
            assert probe["held_import_error"] == "ModuleNotFoundError"
            assert probe["harness_import_error"] == "ModuleNotFoundError"
            assert probe["canary_env"] is None
            assert probe["work_entries"] == []
            assert probe["canary_error"] == "FileNotFoundError"
            assert probe["loopback_error"] is not None
            assert probe["no_new_privs"] == "1"
            assert probe["outer_uid"] != os.getuid()
            assert accepted == []

            normal_marker = f"alk-detached-normal-{host_parent_pid}-{int(time.time() * 1000)}"
            spawn_reply = world.call_tool(
                "spawn_detached_sleeper", {"marker": normal_marker}
            )
            assert spawn_reply == {"spawned": True, "marker": normal_marker}
            grandchild_pids = _wait_for_cmdline_marker(normal_marker)
            assert len(grandchild_pids) == 1

            world.call_tool(
                "reroute",
                {
                    "parcel_id": task.private["id"],
                    "address": task.private["address"],
                },
            )
            final_state = world.state()
            finished_run = FinishedRun(
                task=task,
                state=final_state,
                calls=(
                    ToolCall(
                        name="reroute",
                        arguments={
                            "parcel_id": task.private["id"],
                            "address": task.private["address"],
                        },
                    ),
                ),
                messages=(),
            )
            with pytest.raises(LifecycleError):
                host.verify_episode(finished_run)

            host.close_world()
            assert not world.is_alive
            with pytest.raises(ProcessLookupError):
                os.kill(world_init_pid, 0)
            for grandchild_pid in grandchild_pids:
                with pytest.raises(ProcessLookupError):
                    os.kill(grandchild_pid, 0)
            assert _find_pids_with_cmdline_marker(normal_marker) == []

            outcome = host.verify_episode(finished_run)
            assert host.last_verifier_started_at is not None
            assert host.last_world_closed_at is not None
            assert host.last_verifier_started_at >= host.last_world_closed_at
            assert outcome.grading_status is GradingStatus.GRADED
            assert outcome.passed is True
            assert outcome.reward == 1.0

            # 2. Detached grandchild + hung World.close() (forced kill tears down PID namespace).
            hung_world = host.open_world()
            assert hung_world.namespace_init_pid is not None
            hung_init_pid = hung_world.namespace_init_pid
            hung_world.reset(task, seed=11)

            hung_marker = f"alk-detached-hung-{host_parent_pid}-{int(time.time() * 1000)}"
            hung_world.call_tool("spawn_detached_sleeper", {"marker": hung_marker})
            hung_grandchild_pids = _wait_for_cmdline_marker(hung_marker)
            assert len(hung_grandchild_pids) == 1

            hung_world.call_tool("arm_hang_on_close", {})
            hung_world.call_tool(
                "reroute",
                {
                    "parcel_id": task.private["id"],
                    "address": task.private["address"],
                },
            )
            hung_run = FinishedRun(
                task=task,
                state=hung_world.state(),
                calls=(
                    ToolCall(
                        name="reroute",
                        arguments={
                            "parcel_id": task.private["id"],
                            "address": task.private["address"],
                        },
                    ),
                ),
                messages=(),
            )

            host.close_world()
            assert not hung_world.is_alive
            with pytest.raises(ProcessLookupError):
                os.kill(hung_init_pid, 0)
            for grandchild_pid in hung_grandchild_pids:
                with pytest.raises(ProcessLookupError):
                    os.kill(grandchild_pid, 0)
            assert _find_pids_with_cmdline_marker(hung_marker) == []

            hung_outcome = host.verify_episode(hung_run)
            assert host.last_verifier_started_at is not None
            assert host.last_world_closed_at is not None
            assert host.last_verifier_started_at >= host.last_world_closed_at
            assert hung_outcome.grading_status is GradingStatus.GRADED
            assert hung_outcome.passed is True
            assert hung_outcome.reward == 1.0
    finally:
        listener.close()
        thread.join(timeout=3.0)
        canary_path.unlink(missing_ok=True)


def _run_namespace_test_in_container() -> None:
    image = "tracke-alk-envkit-ns:local"
    container_name = f"tracke-alk-envkit-ns-{os.getpid()}-{int(time.time() * 1000)}"
    build = subprocess.run(
        [
            "docker",
            "build",
            "-q",
            "-f",
            str(LINUX_NAMESPACE_DOCKERFILE),
            "-t",
            image,
            str(REPO_ROOT),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )
    assert build.returncode == 0, (
        f"namespace image build failed:\n{build.stdout}\n{build.stderr}"
    )
    run = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--init",
            "--name",
            container_name,
            "--cap-drop=ALL",
            "--cap-add=SYS_ADMIN",
            "--cap-add=SETUID",
            "--cap-add=SETGID",
            "--security-opt",
            "apparmor=unconfined",
            "--security-opt",
            "systempaths=unconfined",
            "-v",
            f"{REPO_ROOT}:/opt/alk:ro",
            "-e",
            f"{IN_CONTAINER_ENV}=1",
            "-e",
            "ALK_HOSTED_EXECUTION=1",
            "-e",
            "ALK_HANDLER_ISOLATION=namespace",
            "-e",
            "PYTHONPATH=/opt/alk/src",
            "-e",
            "PYTHONDONTWRITEBYTECODE=1",
            image,
            "/opt/alk-venv/bin/pytest",
            "-q",
            "-o",
            "cache_dir=/tmp/pytest-cache",
            "/opt/alk/tests/envkit/test_child_host.py",
            "-k",
            "test_linux_namespace_world_and_verifier_isolation",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )
    output = f"{run.stdout}\n{run.stderr}".strip()
    assert run.returncode == 0, (
        f"namespace container test failed (exit {run.returncode}):\n{output}"
    )
    assert "1 passed" in run.stdout, output
    assert "skipped" not in run.stdout, output


@pytest.mark.skipif(sys.platform != "linux", reason="Linux user/mount/network namespace test")
def test_linux_namespace_world_and_verifier_isolation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    if os.environ.get(IN_CONTAINER_ENV) == "1":
        _run_direct_namespace_test(monkeypatch, tmp_path)
    else:
        _run_namespace_test_in_container()
