from __future__ import annotations

import base64
import hashlib
import io
from dataclasses import replace
import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tarfile
from collections.abc import Callable
from pathlib import Path

import pytest

from fi.alk.harness.bundle_author_v2 import (
    BundleAuthorError,
    _CALLBACK_SPAN_ENVIRONMENT,
    _SOURCE_TOOL_TRACE_VERSION,
    _carries_world,
    _compile_source_tool_handlers,
    _contract_column_declarations,
    _contract_sql_type,
    _docker_python,
    dockerfile_run,
    _observed_by_frameworks,
    _source_schema_artifacts,
    _sqlite_sql,
    _uv_sync_build_command,
    author_bundle_v2,
    reseal_scenarios,
    resolve_environment_plan,
    sealed_from,
)
from fi.alk.harness import framework_servers
from fi.alk.harness.generated_runtime import framework_instrumentation_command
from fi.alk.harness.authoring_runtime_validation import _artifact_digest
from fi.alk.harness.bundle_v2 import ProcessUser, load_bundle_v2, seal_bundle_v2
from fi.alk.harness.node_workspace_compile import _NODE_WORKSPACE_DIST_PROBE
from fi.alk.harness.certification import (
    CertificationAuthoring,
    CertificationChecks,
    CertificationCompiler,
    CertificationRuntime,
    CertificationSource,
    CertificationStatus,
    CheckStatus,
    HarnessCertification,
)
from fi.alk.harness.generated_runtime import GeneratedRuntimeError
from fi.alk.harness.job import (
    HarnessJob,
    ProviderExecutionMode,
    RepositorySource,
    SourceKind,
    SourceVisibility,
)
from fi.alk.harness.process_preflight import preflight_bundle
from fi.alk.harness.process_runtime import plan_ports
from fi.alk.harness.provision import source_fingerprint
from fi.alk.harness.repair_controller import RepairHistory
from fi.alk.harness.source_model import SourceModel
from fi.alk.harness.world.runtime import GeneratedWorld
from fi.alk.harness.world_ir import WorldIR
from fi.alk.studio import environment_sources as source_transport


def test_source_tool_handler_preserves_safe_display_name(tmp_path: Path) -> None:
    written = _compile_source_tool_handlers(
        {
            "tool_entrypoints": [
                {
                    "tool": "Character Counter Tool",
                    "mode": "import",
                    "module": "example.tools",
                    "callable": "count",
                }
            ]
        },
        tmp_path,
    )

    assert written == ["handlers/Character Counter Tool.py"]
    assert (tmp_path / written[0]).is_file()


def test_source_tool_handler_rejects_path_separator(tmp_path: Path) -> None:
    with pytest.raises(BundleAuthorError, match="contract_tool_name_unsafe"):
        _compile_source_tool_handlers(
            {
                "tool_entrypoints": [
                    {
                        "tool": "../escape",
                        "mode": "import",
                        "module": "example.tools",
                        "callable": "count",
                    }
                ]
            },
            tmp_path,
        )


@pytest.mark.parametrize("dependency", ["requirements", "selected", "unselected", "extra", "supplemental"])
@pytest.mark.parametrize("mode", ["import", "construct", "none", "http"])
def test_native_command_tool_trace_uses_executable_source_bindings(
    tmp_path: Path, dependency: str, mode: str,
) -> None:
    (tmp_path / "agent.py").write_text("print('ready')\n")
    dependencies = '["crewai==1.6.1"]' if dependency == "selected" else "[]"
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname="agent"\nversion="1"\n'
        f'dependencies={dependencies}\n'
        '[project.optional-dependencies]\ncrew=["crewai==1.6.1"]\n'
    )
    (tmp_path / "requirements.txt").write_text("crewai==1.6.1\n")
    if dependency == "requirements":
        (tmp_path / "pyproject.toml").unlink()
    runtime = {
        "language": "python", "execution": "native", "command": ["python", "agent.py"],
        "extras": ["crew"] if dependency == "extra" else [],
        "requirements_files": ["requirements.txt"] if dependency == "supplemental" else [],
    }
    entries = [] if mode == "none" else [{
        "tool": "Lookup tool", "mode": mode, "module": "agent_tools", "callable": "lookup",
    }]
    plan = resolve_environment_plan(
        tmp_path, _job(connector="auto"), contract_runtime=runtime,
        tool_entrypoints=entries, contract_interface_kind="command", contract_modality="chat",
    )
    control = next(p for p in plan.processes if p.name == plan.control_service)
    assert control.environment["HARNESS_TOOL_TRACE"] == "{{WORLD_DIR}}/agent-tool-calls.jsonl"
    assert control.environment["ALK_OBSERVE_FRAMEWORKS"] == "1"
    assert control.build_commands[-1] == framework_instrumentation_command()
    assert (control.environment.get("ALK_CREWAI_TOOL_TRACE") == "1") == (
        dependency in {"requirements", "selected", "extra", "supplemental"}
    )
    if mode in {"none", "http"}:
        assert "ALK_TOOL_TRACE_BINDINGS" not in control.environment
    else:
        assert json.loads(control.environment["ALK_TOOL_TRACE_BINDINGS"]) == [{
            "name": "Lookup tool", "module": "agent_tools", "callable": "lookup",
        }]
    assert all(
        "HARNESS_TOOL_TRACE" not in getattr(p, "environment", {})
        for p in plan.processes if p.name != plan.control_service
    )


def test_an_http_python_agent_is_observed_through_its_framework_spans(tmp_path: Path) -> None:
    (tmp_path / "agent.py").write_text("print('ready')\n")
    (tmp_path / "requirements.txt").write_text("openai-agents==0.24.0\n")
    runtime = {"language": "python", "execution": "native", "command": ["python", "agent.py"]}
    plan = resolve_environment_plan(
        tmp_path, _job(connector="auto"), contract_runtime=runtime,
        tool_entrypoints=[{"tool": "lookup", "mode": "import", "module": "agent", "callable": "lookup"}],
        contract_interface_kind="http", contract_modality="chat",
    )
    voice = resolve_environment_plan(
        tmp_path, _job(connector="auto"), contract_runtime=runtime,
        tool_entrypoints=[], contract_interface_kind="http", contract_modality="voice",
    )
    # A voice agent's tool calls are traced by its LiveKit worker: none is bound. Its framework's spans are read for
    # the hand-offs between its agents, and a call both report is counted once.
    voice_control = next(p for p in voice.processes if p.name == voice.control_service)
    assert "ALK_TOOL_TRACE_BINDINGS" not in voice_control.environment
    assert voice_control.environment["ALK_OBSERVE_FRAMEWORKS"] == "1"
    assert voice_control.build_commands[-1] == framework_instrumentation_command()
    control = next(p for p in plan.processes if p.name == plan.control_service)
    assert control.environment["HARNESS_TOOL_TRACE"] == "{{WORLD_DIR}}/agent-tool-calls.jsonl"
    assert control.environment["ALK_OBSERVE_FRAMEWORKS"] == "1"
    assert "ALK_TOOL_TRACE_BINDINGS" not in control.environment
    assert control.build_commands[-1] == framework_instrumentation_command()


@pytest.mark.parametrize("uv", ["exit 1", "exec sleep 30"])
def test_an_instrumentor_that_fails_or_stalls_is_a_warning_and_the_build_goes_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, uv: str
) -> None:
    from fi.alk.harness import generated_runtime
    from fi.alk.harness.generated_runtime import FRAMEWORK_INSTRUMENTORS

    assert all(
        "==" in one
        for _framework, one in FRAMEWORK_INSTRUMENTORS
        if one.startswith("traceai-")
    )
    monkeypatch.setattr(generated_runtime, "INSTRUMENTOR_INSTALL_SECONDS", 1)
    installed = tmp_path / "site"
    (installed / "crewai-1.0.dist-info").mkdir(parents=True)
    (installed / "crewai-1.0.dist-info" / "METADATA").write_text(
        "Name: crewai\nVersion: 1.0\n"
    )
    tools = tmp_path / "bin"
    tools.mkdir()
    (tools / "uv").write_text(f"#!/bin/sh\n{uv}\n")
    (tools / "uv").chmod(0o755)
    (tools / "python3").symlink_to(sys.executable)
    result = subprocess.run(
        generated_runtime.framework_instrumentation_command(),
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env={"PATH": f"{tools}:/bin:/usr/bin", "PYTHONPATH": str(installed)},
        timeout=60,
    )
    assert result.returncode == 0
    assert (
        "warning: framework instrumentor not installed, its calls go unobserved: traceai-crewai=="
        in result.stderr
    )


@pytest.mark.parametrize(
    ("command", "project"),
    [
        (
            [
                "uv",
                "run",
                "--project",
                "graphs/python",
                "--with",
                "langgraph-cli[inmem]",
                "langgraph",
                "dev",
            ],
            "graphs/python",
        ),
        (["uv", "run", "--project=app", "python", "main.py"], "app"),
        (["uv", "run", "python", "agent.py"], ""),
        (["python", "agent.py"], ""),
    ],
)
def test_framework_instrumentors_go_where_a_uv_run_project_s_frameworks_are(
    tmp_path: Path, command: list[str], project: str
) -> None:
    from fi.alk.harness.generated_runtime import uv_run_project

    assert uv_run_project(command) == project
    (tmp_path / "agent.py").write_text("print('ready')\n")
    runtime = {"language": "python", "execution": "native", "command": command}
    plan = resolve_environment_plan(
        tmp_path,
        _job(connector="auto"),
        contract_runtime=runtime,
        tool_entrypoints=[],
        contract_interface_kind="http",
        contract_modality="chat",
    )
    control = next(p for p in plan.processes if p.name == plan.control_service)
    step = control.build_commands[-1]
    assert step == framework_instrumentation_command(project)
    if project:
        assert step[2].startswith(f"uv sync --project {project} || echo ")
        assert f"{project}/.venv/bin/python" in step[2]
    else:
        assert "uv sync" not in step[2] and "p=.venv/bin/python" in step[2]


@pytest.mark.parametrize("interface", ["http", "command"])
def test_sdk_factory_tools_are_observed_in_their_real_package(tmp_path: Path, interface: str) -> None:
    package = tmp_path / "desk"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "chat.py").write_text(
        "from agents import function_tool\n"
        "def make_tools():\n"
        "    @function_tool\n"
        "    async def read_balance(employee: str): return employee\n"
        "    return read_balance\n"
    )
    plan = resolve_environment_plan(
        tmp_path, _job(connector="auto"),
        contract_runtime={"language": "python", "execution": "native", "command": ["python", "-m", "desk.chat"]},
        tool_entrypoints=[{"tool": "read_balance", "mode": "unreachable", "module": "chat", "callable": "read_balance"}],
        contract_interface_kind=interface, contract_modality="chat",
    )
    process = next(p for p in plan.processes if p.name == plan.control_service)
    assert json.loads(process.environment["ALK_TOOL_TRACE_BINDINGS"]) == [
        {"name": "read_balance", "module": "desk.chat", "callable": "read_balance"}
    ]


def test_bundle_author_carries_command_tool_trace_bindings(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text("print('ready')\n")
    (source / "agent_tools.py").write_text("def lookup(query): return query\n")
    (source / "requirements.txt").write_text("crewai==1.6.1\n")
    authoring = _authoring(tmp_path)
    _write_chat_contract(
        authoring, command=["python", "agent.py"],
        interface={"kind": "command", "protocol": "fi.alk"},
    )
    contract_path = authoring / "contract.json"
    contract = json.loads(contract_path.read_text())
    contract["tool_entrypoints"] = [
        {
            "tool": "lookup",
            "mode": "import",
            "module": "agent_tools",
            "callable": "lookup",
        },
        {
            "tool": "editor",
            "mode": "construct",
            "module": "agent_tools",
            "callable": "Editor.update",
        },
    ]
    contract_path.write_text(json.dumps(contract))
    bundle = author_bundle_v2(
        source=source, job=_job(connector="auto"), authoring=authoring,
        output=tmp_path / "bundle",
    )
    process = next(p for p in bundle.processes if p.name == bundle.runtime.control_service)
    assert process.environment["HARNESS_TOOL_TRACE"] == "{{WORLD_DIR}}/agent-tool-calls.jsonl"
    assert process.environment["ALK_CREWAI_TOOL_TRACE"] == "1"
    assert json.loads(process.environment["ALK_TOOL_TRACE_BINDINGS"]) == [
        {"name": "lookup", "module": "agent_tools", "callable": "lookup"},
        {
            "name": "editor",
            "module": "agent_tools",
            "callable": "Editor.update",
        },
    ]


def test_reseal_compiles_tools_added_to_a_traced_command_agent(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text("print('ready')\n")
    (source / "agent_tools.py").write_text(
        "def lookup(query): return query\n"
        "def update(value): return value\n"
    )
    (source / "requirements.txt").write_text("requests==2.32.5\n")
    authoring = _authoring(tmp_path)
    _write_chat_contract(
        authoring, command=["python", "agent.py"],
        interface={"kind": "command", "protocol": "fi.alk"},
    )
    contract_path = authoring / "contract.json"
    contract = json.loads(contract_path.read_text())
    contract["tools"] = [{"name": "lookup", "args": ["query"]}]
    contract["tool_entrypoints"] = [{
        "tool": "lookup", "mode": "import", "module": "agent_tools", "callable": "lookup",
    }]
    contract_path.write_text(json.dumps(contract))
    bundle = authoring / "environment-bundle"
    author_bundle_v2(
        source=source, job=_job(connector="auto"), authoring=authoring, output=bundle,
    )
    contract["tools"].append({"name": "update", "args": ["value"]})
    contract["tool_entrypoints"].append({
        "tool": "update", "mode": "import", "module": "agent_tools", "callable": "update",
    })
    contract_path.write_text(json.dumps(contract))

    reseal_scenarios(authoring)

    resealed = load_bundle_v2(bundle)
    assert resealed.metadata["source_tool_trace_version"] == _SOURCE_TOOL_TRACE_VERSION
    assert "handlers/update.py" in {file.path for file in resealed.files}
    assert "contract_copied" not in resealed.metadata


def test_reseal_binds_a_tool_added_to_a_command_agent_built_with_none(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text("print('ready')\n")
    (source / "agent_tools.py").write_text("def lookup(query): return query\n")
    (source / "requirements.txt").write_text("requests==2.32.5\n")
    authoring = _authoring(tmp_path)
    _write_chat_contract(
        authoring,
        command=["python", "agent.py"],
        interface={"kind": "command", "protocol": "fi.alk"},
    )
    contract_path = authoring / "contract.json"
    contract = json.loads(contract_path.read_text())
    contract["tools"] = [{"name": "lookup", "args": ["query"]}]
    contract["tool_entrypoints"] = []
    contract_path.write_text(json.dumps(contract))
    bundle = authoring / "environment-bundle"
    author_bundle_v2(
        source=source, job=_job(connector="auto"), authoring=authoring, output=bundle
    )
    contract["tool_entrypoints"] = [
        {
            "tool": "lookup",
            "mode": "import",
            "module": "agent_tools",
            "callable": "lookup",
        }
    ]
    contract_path.write_text(json.dumps(contract))

    reseal_scenarios(authoring)

    resealed = load_bundle_v2(bundle)
    control = next(
        p for p in resealed.processes if p.name == resealed.runtime.control_service
    )
    assert json.loads(control.environment["ALK_TOOL_TRACE_BINDINGS"]) == [
        {"name": "lookup", "module": "agent_tools", "callable": "lookup"}
    ]


@pytest.mark.parametrize("trace_version", [1, _SOURCE_TOOL_TRACE_VERSION])
def test_reseal_compiles_tools_added_to_a_bundle_sealed_before_framework_observation(
    tmp_path: Path, trace_version: int,
) -> None:
    from fi.alk.harness.bundle_author_v2 import _files
    from fi.alk.harness.bundle_v2 import BUNDLE_V2_MANIFEST, seal_bundle_v2

    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text("print('ready')\n")
    (source / "agent_tools.py").write_text(
        "def lookup(query): return query\ndef update(value): return value\n"
    )
    (source / "requirements.txt").write_text("requests==2.32.5\n")
    authoring = _authoring(tmp_path)
    _write_chat_contract(
        authoring,
        command=["python", "agent.py"],
        interface={"kind": "command", "protocol": "fi.alk"},
    )
    contract_path = authoring / "contract.json"
    contract = json.loads(contract_path.read_text())
    contract["tools"] = [{"name": "lookup", "args": ["query"]}]
    contract["tool_entrypoints"] = [
        {
            "tool": "lookup",
            "mode": "import",
            "module": "agent_tools",
            "callable": "lookup",
        }
    ]
    contract_path.write_text(json.dumps(contract))
    bundle = authoring / "environment-bundle"
    author_bundle_v2(
        source=source, job=_job(connector="auto"), authoring=authoring, output=bundle
    )
    # A bundle without framework observation can be resealed only while its tool tracer is current.
    manifest = load_bundle_v2(bundle)
    observation = framework_instrumentation_command()
    processes = [
        process.model_copy(
            update={
                "environment": {
                    k: v
                    for k, v in process.environment.items()
                    if k != "ALK_OBSERVE_FRAMEWORKS"
                },
                "build_commands": [
                    step for step in process.build_commands if step != observation
                ],
            }
        )
        if hasattr(process, "build_commands")
        else process
        for process in manifest.processes
    ]
    manifest = manifest.model_copy(
        update={
            "processes": processes,
            "files": _files(bundle),
            "metadata": {**manifest.metadata, "source_tool_trace_version": trace_version},
        }
    )
    manifest = manifest.model_copy(update={"digest": seal_bundle_v2(manifest)})
    (bundle / BUNDLE_V2_MANIFEST).write_text(
        json.dumps(manifest.model_dump(mode="json"), indent=2, sort_keys=True) + "\n"
    )
    contract["tools"].append({"name": "update", "args": ["value"]})
    contract["tool_entrypoints"].append(
        {
            "tool": "update",
            "mode": "import",
            "module": "agent_tools",
            "callable": "update",
        }
    )
    contract_path.write_text(json.dumps(contract))

    reseal_scenarios(authoring)

    resealed = load_bundle_v2(bundle)
    if trace_version == _SOURCE_TOOL_TRACE_VERSION:
        assert "handlers/update.py" in {file.path for file in resealed.files}
        assert "contract_copied" not in resealed.metadata
    else:
        # An old tracer needs a rebuild before its edited tools can be certified.
        assert "handlers/update.py" not in {file.path for file in resealed.files}
        assert resealed.metadata["contract_copied"] is True


def test_reseal_preserves_construct_only_crewai_command_trace(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text("print('ready')\n")
    (source / "agent_tools.py").write_text(
        "class Editor:\n"
        "    def update(self, value): return value\n"
    )
    (source / "requirements.txt").write_text("crewai==1.6.1\n")
    authoring = _authoring(tmp_path)
    _write_chat_contract(
        authoring, command=["python", "agent.py"],
        interface={"kind": "command", "protocol": "fi.alk"},
    )
    contract_path = authoring / "contract.json"
    contract = json.loads(contract_path.read_text())
    contract["tool_entrypoints"] = [{
        "tool": "editor", "mode": "construct", "module": "agent_tools",
        "callable": "Editor.update",
    }]
    contract_path.write_text(json.dumps(contract))
    bundle_path = authoring / "environment-bundle"
    built = author_bundle_v2(
        source=source, job=_job(connector="auto"), authoring=authoring,
        output=bundle_path,
    )
    original = next(
        process for process in built.processes
        if process.name == built.runtime.control_service
    ).environment

    contract["one_liner"] = "edited after the build"
    contract_path.write_text(json.dumps(contract))
    reseal_scenarios(authoring)

    resealed = load_bundle_v2(bundle_path)
    process = next(
        item for item in resealed.processes
        if item.name == resealed.runtime.control_service
    )
    assert process.environment == original
    assert process.environment["HARNESS_TOOL_TRACE"] == (
        "{{WORLD_DIR}}/agent-tool-calls.jsonl"
    )
    assert process.environment["ALK_CREWAI_TOOL_TRACE"] == "1"
    assert json.loads(process.environment["ALK_TOOL_TRACE_BINDINGS"]) == [{
        "name": "editor", "module": "agent_tools", "callable": "Editor.update",
    }]
    assert resealed.metadata["source_tool_trace_version"] == _SOURCE_TOOL_TRACE_VERSION


def _job(
    *,
    connector: str,
    with_secrets: bool = False,
    scenario_count: int = 1,
    secret_aliases: tuple[str, ...] = ("LIVEKIT_API_KEY",),
    metadata: dict[str, object] | None = None,
) -> HarnessJob:
    secret_refs = {}
    if with_secrets:
        # A source that really imports livekit declares the full credential set, where a toy
        # `print('agent')` entry declares none, so a realistic fixture needs more than the key.
        secret_refs = {
            alias: {
                "manager": "platform-vault",
                "key": alias.lower().replace("_", "-"),
                "purpose": "target_provider",
            }
            for alias in secret_aliases
        }
    return HarnessJob.model_validate(
        {
            "job_id": "job-v2",
            "run_id": "run-v2",
            "execution": "hosted",
            "source": {"kind": "archive", "archive_artifact_id": "source-1"},
            "agent": {"connector": connector, "secret_refs": secret_refs},
            "scenario_count": scenario_count,
            "metadata": metadata or {},
            "runtime": {
                "isolation": "dedicated_vm",
                "cpu_units": 2,
                "memory_mb": 4096,
                "parallelism": 1,
            },
        }
    )


def _authoring(root: Path) -> Path:
    artifact = root / "authoring"
    scenario = artifact / "scenarios" / "one"
    (scenario / "checks").mkdir(parents=True)
    (scenario / "scenario.json").write_text(
        json.dumps({"name": "one", "instruction": "Test one", "sub_goals": ["works"]}),
        encoding="utf-8",
    )
    (scenario / "setup.py").write_text(
        "def setup(world):\n    return None\n", encoding="utf-8"
    )
    (scenario / "ready.py").write_text(
        "def ready(world):\n    return None\n", encoding="utf-8"
    )
    (scenario / "checks" / "works.py").write_text(
        "def check(world, calls):\n    return None\n", encoding="utf-8"
    )
    return artifact


def _write_voice_contract(authoring: Path) -> None:
    (authoring / "contract.json").write_text(
        json.dumps({"modality": "voice"}), encoding="utf-8"
    )


def _write_callable_contract(authoring: Path) -> None:
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "modality": "chat",
                "runtime": {
                    "language": "python",
                    "interface": {
                        "kind": "callable",
                        "protocol": "fi.alk",
                        "include_tools": True,
                    },
                },
            }
        ),
        encoding="utf-8",
    )


def _write_chat_contract(
    authoring: Path,
    *,
    command: list[str],
    workdir: str = ".",
    language: str = "python",
    interface: dict[str, object] | None = None,
    data_store: str = "none",
) -> None:
    runtime: dict[str, object] = {
        "language": language,
        "command": command,
        "workdir": workdir,
    }
    if interface is not None:
        runtime["interface"] = interface
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "modality": "chat",
                "runtime": runtime,
                "data_store": {"kind": data_store},
                "tools": [],
            }
        ),
        encoding="utf-8",
    )


def test_connect_only_provider_source_needs_no_agent_process(tmp_path: Path) -> None:
    source = tmp_path / "provider-target"
    source.mkdir()
    authoring = _authoring(tmp_path)
    _write_voice_contract(authoring)
    job = HarnessJob.model_validate(
        {
            "job_id": "provider-only-job",
            "run_id": "provider-only-run",
            "execution": "hosted",
            "source": {"kind": "provider", "visibility": "public"},
            "agent": {
                "connector": "retell",
                "mode": ProviderExecutionMode.CONNECT_ONLY.value,
                "config": {"agent_id": "agent_existing"},
                "secret_refs": {
                    "RETELL_API_KEY": {
                        "manager": "platform-vault",
                        "key": "retell-key",
                        "purpose": "target_provider",
                    }
                },
            },
            "scenario_count": 1,
            "runtime": {
                "isolation": "dedicated_vm",
                "cpu_units": 2,
                "memory_mb": 4096,
                "parallelism": 1,
            },
        }
    )

    plan = resolve_environment_plan(source, job, contract_modality="voice")
    assert plan.packaging == "provider_connect_only"
    assert plan.control_service is None
    assert [process.name for process in plan.processes] == ["world-db"]

    output = tmp_path / "bundle"
    bundle = author_bundle_v2(
        source=source,
        job=job,
        authoring=authoring,
        output=output,
    )

    assert bundle.runtime.control_service is None
    assert [process.name for process in bundle.processes] == ["world-db"]
    assert bundle.metadata["provider_connect_only"] == {"connector": "retell"}
    preflight_bundle(
        output,
        bundle,
        parallelism=1,
        secret_refs={"RETELL_API_KEY": "target_provider"},
    )


def test_provider_connect_only_chat_ignores_json_runtime_language_and_dockerfile(
    tmp_path,
):
    """Bug #33: connect-only provider jobs run no local source code, so runtime.language='json'
    (and runtime.dockerfile) from provider_definition.json must not fail process-lane gates."""
    source = tmp_path / "source"
    source.mkdir()
    job = HarnessJob.model_validate(
        {
            "job_id": "job-retell-chat-json",
            "run_id": "run-retell-chat-json",
            "execution": "hosted",
            "source": {"kind": "provider", "visibility": "public"},
            "agent": {
                "connector": "retell_chat",
                "mode": "connect_only",
                "config": {"agent_id": "agent_retell_chat_1"},
                "secret_refs": {
                    "RETELL_API_KEY": {
                        "manager": "platform-vault",
                        "key": "retell-key",
                        "purpose": "target_provider",
                    }
                },
            },
            "scenario_count": 1,
            "runtime": {
                "isolation": "dedicated_vm",
                "cpu_units": 2,
                "memory_mb": 4096,
                "parallelism": 1,
            },
        }
    )

    plan = resolve_environment_plan(
        source,
        job,
        contract_modality="chat",
        contract_runtime={"language": "json", "dockerfile": "Dockerfile"},
    )
    assert plan.packaging == "provider_connect_only"
    assert plan.control_service is None
    assert [process.name for process in plan.processes] == ["world-db"]


def test_remote_cua_ignores_json_runtime_language(tmp_path):
    """Remote CUA jobs run no local customer source process and skip the source-language gate."""
    source = tmp_path / "source"
    source.mkdir()
    job = HarnessJob.model_validate(
        {
            "job_id": "job-remote-cua-json",
            "run_id": "run-remote-cua-json",
            "execution": "hosted",
            "source": {
                "kind": "remote",
                "endpoint": "https://agent.example.com/turn",
            },
            "agent": {
                "connector": "cua_endpoint",
                "config": {},
                "secret_refs": {
                    "CUA_ENDPOINT_TOKEN": {
                        "manager": "platform-vault",
                        "key": "cua-token",
                        "purpose": "target_provider",
                    }
                },
            },
            "scenario_count": 1,
            "metadata": {
                "generic_harness_v1": True,
                "surface_works_by": "page",
                "browser_local_world": True,
            },
            "runtime": {
                "isolation": "dedicated_vm",
                "cpu_units": 2,
                "memory_mb": 4096,
                "parallelism": 1,
            },
        }
    )

    from fi.alk.harness.bundle_author_v2 import REMOTE_CUA_PACKAGING

    plan = resolve_environment_plan(
        source,
        job,
        contract_modality="chat",
        contract_runtime={"language": "json"},
    )
    assert plan.packaging == REMOTE_CUA_PACKAGING
    assert plan.control_service is None


def test_website_job_is_packaged_without_an_agent_process(tmp_path):
    """A website has no source: an empty folder is not a repository without an agent.py."""
    from fi.alk.harness.bundle_v2 import WEBSITE_PACKAGING

    source = tmp_path / "source"
    source.mkdir()
    website = HarnessJob.model_validate(
        {
            "job_id": "job-website",
            "run_id": "run-website",
            "execution": "hosted",
            "source": {
                "kind": "website",
                "website": {"url": "https://shop.example.com/", "authorization_attested": True},
            },
            "agent": {"connector": "auto"},
            "scenario_count": 1,
            "runtime": {"isolation": "dedicated_vm"},
        }
    )
    plan = resolve_environment_plan(source, website, contract_modality="chat")
    assert plan.packaging == WEBSITE_PACKAGING
    assert plan.control_service is None
    assert [process.name for process in plan.processes] == ["world-db"]

    with pytest.raises(BundleAuthorError, match="component_ambiguous"):
        resolve_environment_plan(source, _job(connector="auto"), contract_modality="chat")


def test_non_connect_only_provider_and_repo_still_reject_json_runtime_language(
    tmp_path,
):
    """Repo-backed jobs and PROVIDER_IMPORT jobs still enforce the process-lane language gate."""
    from fi.alk.harness.failure_reasons import ReasonCode

    source = tmp_path / "source"
    source.mkdir()
    repo_job = _job(connector="auto")
    with pytest.raises(BundleAuthorError, match="runtime_language_unsupported") as repo_exc:
        resolve_environment_plan(
            source,
            repo_job,
            contract_modality="chat",
            contract_runtime={"language": "json"},
        )
    assert repo_exc.value.reason is not None
    assert repo_exc.value.reason.code is ReasonCode.RUNTIME_LANGUAGE_UNSUPPORTED

    provider_import_job = HarnessJob.model_validate(
        {
            "job_id": "job-provider-import-json",
            "run_id": "run-provider-import-json",
            "execution": "hosted",
            "source": {"kind": "provider", "visibility": "public"},
            "agent": {
                "connector": "retell",
                "mode": "provider_import",
                "config": {"agent_id": "agent_retell_import_1"},
                "secret_refs": {
                    "RETELL_API_KEY": {
                        "manager": "platform-vault",
                        "key": "retell-key",
                        "purpose": "target_provider",
                    }
                },
            },
            "scenario_count": 1,
            "runtime": {
                "isolation": "dedicated_vm",
                "cpu_units": 2,
                "memory_mb": 4096,
                "parallelism": 1,
            },
        }
    )
    with pytest.raises(BundleAuthorError, match="runtime_language_unsupported") as imp_exc:
        resolve_environment_plan(
            source,
            provider_import_job,
            contract_modality="voice",
            contract_runtime={"language": "json"},
        )
    assert imp_exc.value.reason is not None
    assert imp_exc.value.reason.code is ReasonCode.RUNTIME_LANGUAGE_UNSUPPORTED


@pytest.mark.parametrize(
    ("surface", "metadata", "env_needs", "with_site"),
    [
        (
            "browser",
            {
                "generic_harness_v1": True,
                "surface_works_by": "page",
                "browser_local_world": True,
                "simulated_sites": [{"host": "portal.acme.test", "name": "Portal"}],
            },
            ["browser"],
            True,
        ),
        (
            "desktop",
            {
                "generic_harness_v1": True,
                "surface_works_by": "screen",
                "desktop_environment": {"enabled": True, "width": 1280, "height": 800},
            },
            ["desktop"],
            False,
        ),
    ],
)
def test_remote_cua_endpoint_builds_without_customer_source_and_passes_preflight(
    tmp_path: Path,
    surface: str,
    metadata: dict[str, object],
    env_needs: list[str],
    with_site: bool,
) -> None:
    from fi.alk.harness.bundle_v2 import REMOTE_CUA_PACKAGING, load_bundle_v2

    source = tmp_path / f"empty-source-{surface}"
    source.mkdir()
    authoring = _authoring(tmp_path / f"authoring-{surface}")
    contract_doc: dict[str, object] = {
        "agent": f"cua-{surface}",
        "modality": "chat",
        "environment_needs": env_needs,
        "surface": {
            "sites": (
                [
                    {
                        "name": "Portal",
                        "host": "portal.acme.test",
                        "mode": "simulated",
                        "purpose": "Billing portal",
                    }
                ]
                if with_site
                else []
            ),
            "desktop_apps": [],
            "collateral_kinds": [],
        },
        "tools": [],
    }
    (authoring / "contract.json").write_text(
        json.dumps(contract_doc, indent=2), encoding="utf-8"
    )
    with sqlite3.connect(authoring / "world.sqlite") as database:
        database.execute("CREATE TABLE items (id TEXT PRIMARY KEY)")
    if with_site:
        (authoring / "site.json").write_text(
            json.dumps(
                {
                    "host": "portal.acme.test",
                    "name": "Portal",
                    "kind": "static",
                    "version": "1",
                    "pages": ["/"],
                    "seed_label": "default",
                    "reset_method": "database",
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        site_dir = authoring / "site"
        site_dir.mkdir(parents=True, exist_ok=True)
        (site_dir / "index.html").write_text(
            "<html><body><h1>Portal</h1></body></html>\n", encoding="utf-8"
        )

    job = HarnessJob.model_validate(
        {
            "job_id": f"cua-{surface}-job",
            "run_id": f"cua-{surface}-run",
            "execution": "hosted",
            "source": {
                "kind": "remote",
                "endpoint": "https://agent.example.com/turn",
            },
            "agent": {
                "connector": "cua_endpoint",
                "config": {},
                "secret_refs": {
                    "CUA_ENDPOINT_TOKEN": {
                        "manager": "platform-vault",
                        "key": "cua-token",
                        "purpose": "target_provider",
                    }
                },
            },
            "scenario_count": 1,
            "metadata": metadata,
            "runtime": {
                "isolation": "dedicated_vm",
                "cpu_units": 2,
                "memory_mb": 4096,
                "parallelism": 1,
            },
        }
    )

    plan = resolve_environment_plan(source, job, contract_modality="chat")
    assert plan.packaging == REMOTE_CUA_PACKAGING
    assert plan.control_service is None

    output = tmp_path / f"bundle-{surface}"
    bundle = author_bundle_v2(
        source=source,
        job=job,
        authoring=authoring,
        output=output,
    )
    reloaded = load_bundle_v2(output)
    assert reloaded.digest == bundle.digest
    assert reloaded.runtime.control_service is None
    assert reloaded.metadata["packaging"] == REMOTE_CUA_PACKAGING
    assert reloaded.metadata["environment_needs"] == env_needs
    process_names = [process.name for process in reloaded.processes]
    assert "world-db" in process_names
    if with_site:
        assert "site-server" in process_names
    # Preflight passes both with the optional token ref and without any secret ref.
    preflight_bundle(
        output,
        reloaded,
        parallelism=1,
        secret_refs={"CUA_ENDPOINT_TOKEN": "target_provider"},
    )
    preflight_bundle(
        output,
        reloaded,
        parallelism=1,
        secret_refs={},
    )


def test_phone_connect_only_uses_platform_telephony_without_target_secret(
    tmp_path: Path,
) -> None:
    source = tmp_path / "phone-target"
    source.mkdir()
    authoring = _authoring(tmp_path)
    _write_voice_contract(authoring)
    job = HarnessJob.model_validate(
        {
            "job_id": "phone-only-job",
            "run_id": "phone-only-run",
            "execution": "hosted",
            "source": {"kind": "provider", "visibility": "public"},
            "agent": {
                "connector": "phone",
                "mode": ProviderExecutionMode.CONNECT_ONLY.value,
                "config": {
                    "phone_number": "+14155551234",
                    "target_system_prompt": "Answer questions about a ride booking.",
                },
                "secret_refs": {},
            },
            "scenario_count": 1,
            "runtime": {
                "isolation": "dedicated_vm",
                "cpu_units": 2,
                "memory_mb": 4096,
                "parallelism": 1,
            },
        }
    )

    bundle = author_bundle_v2(
        source=source,
        job=job,
        authoring=authoring,
        output=tmp_path / "bundle",
    )

    assert bundle.metadata["provider_connect_only"] == {"connector": "phone"}
    preflight_bundle(tmp_path / "bundle", bundle, parallelism=1, secret_refs={})


def test_phone_connect_only_does_not_require_a_local_transport_seam(
    tmp_path: Path,
) -> None:
    source = tmp_path / "phone-target"
    source.mkdir()
    job = HarnessJob.model_validate(
        {
            "job_id": "phone-only-job",
            "run_id": "phone-only-run",
            "execution": "hosted",
            "source": {"kind": "provider", "visibility": "public"},
            "agent": {
                "connector": "phone",
                "mode": "connect_only",
                "config": {
                    "phone_number": "+14155551234",
                    "target_system_prompt": "Answer questions about a ride booking.",
                },
            },
            "scenario_count": 1,
            "runtime": {
                "isolation": "dedicated_vm",
                "cpu_units": 2,
                "memory_mb": 4096,
                "parallelism": 1,
            },
        }
    )

    plan = resolve_environment_plan(
        source,
        job,
        contract_modality="voice",
        runtime_dependencies=[
            {
                "kind": "transport",
                "name": "phone_network",
                "engine": "telephony",
                "reached": {},
            }
        ],
    )

    assert plan.packaging == "provider_connect_only"


def test_generic_connect_only_provider_uses_authored_world_schema(
    tmp_path: Path,
) -> None:
    source = tmp_path / "provider-target"
    source.mkdir()
    authoring = _authoring(tmp_path)
    _write_voice_contract(authoring)
    with sqlite3.connect(authoring / "world.sqlite") as database:
        database.execute("CREATE TABLE accounts (id TEXT PRIMARY KEY, status TEXT)")
        database.execute("INSERT INTO accounts VALUES ('acct-1', 'active')")
    body = {
        "job_id": "provider-generic-job",
        "run_id": "provider-generic-run",
        "execution": "hosted",
        "source": {"kind": "provider", "visibility": "public"},
        "agent": {
            "connector": "retell",
            "mode": "connect_only",
            "config": {"agent_id": "agent_existing"},
            "secret_refs": {
                "RETELL_API_KEY": {
                    "manager": "platform-vault",
                    "key": "retell-key",
                    "purpose": "target_provider",
                }
            },
        },
        "scenario_count": 1,
        "metadata": {"generic_harness_v1": True},
        "runtime": {
            "isolation": "dedicated_vm",
            "cpu_units": 2,
            "memory_mb": 4096,
            "parallelism": 1,
        },
    }

    bundle = author_bundle_v2(
        source=source,
        job=HarnessJob.model_validate(body),
        authoring=authoring,
        output=tmp_path / "bundle",
    )

    assert bundle.metadata["generic_harness"] == "v1"
    schema = (tmp_path / "bundle" / "seed" / "source-schema.sql").read_text()
    assert 'CREATE TABLE IF NOT EXISTS "accounts"' in schema
    assert "acct-1" not in schema


def test_connect_only_repository_source_still_compiles_uploaded_code(
    tmp_path: Path,
) -> None:
    source = tmp_path / "provider-target-with-code"
    source.mkdir()
    (source / "agent.py").write_text("print('agent')\n", encoding="utf-8")
    body = _job(connector="retell").model_dump(mode="json")
    body["agent"] = {
        "connector": "retell",
        "mode": ProviderExecutionMode.CONNECT_ONLY.value,
        "config": {"agent_id": "agent_existing"},
    }
    job = HarnessJob.model_validate(body)

    plan = resolve_environment_plan(source, job, contract_modality="voice")

    assert plan.packaging == "generated_python"
    assert plan.control_service == "agent"
    assert [process.name for process in plan.processes] == ["world-db", "agent"]


def test_bundle_compiles_discovered_source_tool_entrypoint(tmp_path: Path) -> None:
    source = tmp_path / "chat-agent"
    source.mkdir()
    (source / "agent.py").write_text("print('agent')\n", encoding="utf-8")
    (source / "customer_tools.py").write_text(
        "def lookup_account(email):\n    return {'email': email, 'status': 'active'}\n",
        encoding="utf-8",
    )
    authoring = _authoring(tmp_path)
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "modality": "chat",
                "runtime": {
                    "language": "python",
                    "interface": {
                        "kind": "openai_chat",
                        "protocol": "openai",
                        "include_tools": False,
                    },
                },
                "tools": [
                    {
                        "name": "lookup_account",
                        "args": ["email"],
                        "arg_types": {"email": "str"},
                    }
                ],
                "tool_entrypoints": [
                    {
                        "tool": "lookup_account",
                        "mode": "import",
                        "module": "customer_tools",
                        "callable": "lookup_account",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    output = tmp_path / "bundle"
    author_bundle_v2(
        source=source,
        job=_job(connector="http"),
        authoring=authoring,
        output=output,
    )

    handler = (output / "handlers" / "lookup_account.py").read_text(encoding="utf-8")
    assert "from customer_tools import lookup_account" in handler
    # The adopted tool is called the way its own signature expects (keywords here), through the shared caller.
    assert "return settled(call_agent_tool(lookup_account, args, db, state=False))" in handler
    load_bundle_v2(output)
    world = GeneratedWorld(":memory:")
    world.handlers["lookup_account"] = handler
    world.reach(str(source))
    call = world.call("lookup_account", {"email": "customer@example.com"})
    assert call.ok is True
    assert call.result == {
        "email": "customer@example.com",
        "status": "active",
    }


def test_a_reseal_keeps_framework_observation_of_a_chat_agent_with_no_import_tools(
    tmp_path: Path,
) -> None:
    source = tmp_path / "chat-agent"
    source.mkdir()
    (source / "agent.py").write_text("print('ready')\n", encoding="utf-8")
    authoring = _authoring(tmp_path)
    _write_chat_contract(
        authoring,
        command=["python3", "agent.py"],
        interface={
            "kind": "http",
            "protocol": "openai_chat",
            "port": 8080,
            "path": "/v1/chat/completions",
            "include_tools": False,
        },
    )
    bundle = authoring / "environment-bundle"
    author_bundle_v2(
        source=source, job=_job(connector="auto"), authoring=authoring, output=bundle
    )
    contract_path = authoring / "contract.json"
    contract = json.loads(contract_path.read_text())
    contract["notes"] = "edited after the build"
    contract_path.write_text(json.dumps(contract))

    reseal_scenarios(authoring)

    resealed = load_bundle_v2(bundle)
    control = next(
        p for p in resealed.processes if p.name == resealed.runtime.control_service
    )
    assert control.environment["ALK_OBSERVE_FRAMEWORKS"] == "1"
    assert (
        control.environment["HARNESS_TOOL_TRACE"]
        == "{{WORLD_DIR}}/agent-tool-calls.jsonl"
    )
    assert "ALK_TOOL_TRACE_BINDINGS" not in control.environment


def test_bundle_observes_imported_chat_tool_execution(tmp_path: Path) -> None:
    source = tmp_path / "chat-agent"
    source.mkdir()
    (source / "agent.py").write_text(
        "def search_books(query):\n    return {'query': query, 'matches': 1}\n",
        encoding="utf-8",
    )
    authoring = _authoring(tmp_path)
    _write_chat_contract(
        authoring,
        command=["python3", "agent.py"],
        interface={
            "kind": "http", "protocol": "openai_chat", "port": 8080,
            "path": "/v1/chat/completions", "include_tools": False,
        },
    )
    contract_path = authoring / "contract.json"
    contract = json.loads(contract_path.read_text())
    contract["tool_entrypoints"] = [
        {
            "tool": "search_books", "mode": "import", "module": "agent",
            "callable": "search_books",
        }
    ]
    contract_path.write_text(json.dumps(contract))
    bundle = author_bundle_v2(
        source=source, job=_job(connector="http"), authoring=authoring,
        output=tmp_path / "bundle",
    )
    process = next(
        item for item in bundle.processes if item.name == bundle.runtime.control_service
    )
    trace = tmp_path / "agent-tool-calls.jsonl"
    bootstrap = Path(__file__).resolve().parents[2] / "src/fi/alk/harness/livekit_tool_trace_bootstrap.py"
    shutil.copy2(bootstrap, source / "sitecustomize.py")
    result = subprocess.run(
        [sys.executable, "-c", "from agent import search_books; print(search_books('Dune'))"],
        env={
            **os.environ,
            **{
                key: value.replace("{{WORLD_DIR}}", str(tmp_path))
                for key, value in process.environment.items()
            },
            "PYTHONPATH": str(source),
        },
        capture_output=True, text=True, check=True,
    )
    assert "'matches': 1" in result.stdout
    records = [json.loads(line) for line in trace.read_text().splitlines()]
    assert records[0]["name"] == "search_books"
    assert records[0]["arguments"] == {"query": "Dune"}
    assert bundle.metadata["source_tool_trace_version"] == _SOURCE_TOOL_TRACE_VERSION


def test_tool_registration_is_not_observed_as_tool_execution(tmp_path: Path) -> None:
    source = tmp_path / "chat-agent"
    source.mkdir()
    (source / "agent.py").write_text("print('agent')\n", encoding="utf-8")
    (source / "tools.py").write_text(
        "class Editor:\n"
        "    @classmethod\n"
        "    def prepare(cls, context):\n"
        "        return [{'name': 'edit', 'description': 'Edit a file'}]\n",
        encoding="utf-8",
    )
    authoring = _authoring(tmp_path)
    _write_chat_contract(
        authoring,
        command=["python3", "agent.py"],
        interface={
            "kind": "http", "protocol": "openai_chat", "port": 8080,
            "path": "/chat", "include_tools": False,
        },
    )
    contract_path = authoring / "contract.json"
    contract = json.loads(contract_path.read_text())
    contract["tool_entrypoints"] = [
        {
            "tool": "edit", "mode": "construct", "module": "tools",
            "callable": "Editor.prepare", "factory": "Editor()",
        }
    ]
    contract_path.write_text(json.dumps(contract))
    bundle = author_bundle_v2(
        source=source, job=_job(connector="http"), authoring=authoring,
        output=tmp_path / "bundle",
    )
    process = next(p for p in bundle.processes if p.name == bundle.runtime.control_service)
    trace = tmp_path / "agent-tool-calls.jsonl"
    bootstrap = Path(__file__).resolve().parents[2] / "src/fi/alk/harness/livekit_tool_trace_bootstrap.py"
    shutil.copy2(bootstrap, source / "sitecustomize.py")
    result = subprocess.run(
        [sys.executable, "-c", "from tools import Editor; print(Editor.prepare({}))"],
        env={
            **os.environ,
            **{k: v.replace("{{WORLD_DIR}}", str(tmp_path)) for k, v in process.environment.items()},
            "PYTHONPATH": str(source),
        },
        capture_output=True, text=True, check=True,
    )
    assert "Edit a file" in result.stdout
    assert not trace.exists(), "Registering a tool does not prove the agent executed it"


def test_auto_voice_contract_compiles_livekit_process_runtime(tmp_path: Path) -> None:
    source = tmp_path / "voice-agent"
    source.mkdir()
    (source / "agent.py").write_text("print('agent')\n", encoding="utf-8")
    (source / "Dockerfile").write_text("FROM python:3.13\n", encoding="utf-8")
    (source / "pyproject.toml").write_text(
        "[project]\nname='agent'\nversion='1'\n", encoding="utf-8"
    )
    authoring = _authoring(tmp_path)
    _write_voice_contract(authoring)
    contract_path = authoring / "contract.json"
    contract = json.loads(contract_path.read_text())
    contract["tool_entrypoints"] = [
        {
            "tool": "search_books", "mode": "import", "module": "agent",
            "callable": "search_books",
        }
    ]
    contract_path.write_text(json.dumps(contract))
    job = _job(
        connector="auto",
        with_secrets=True,
        secret_aliases=("LIVEKIT_API_KEY", "LIVEKIT_API_SECRET", "LIVEKIT_URL"),
    )

    bundle = author_bundle_v2(
        source=source, job=job, authoring=authoring, output=tmp_path / "bundle"
    )

    agent = next(process for process in bundle.processes if process.name == "agent")
    assert agent.environment["LIVEKIT_AGENT_NAME"].endswith("-w{{WORLD_INDEX}}")
    assert agent.environment["HARNESS_MODE"] == "1"
    # The LiveKit worker traces the tool calls, so none is bound; the framework's spans are read for hand-offs, in the
    # one trace file, with the instrumentors installed at build.
    assert "ALK_TOOL_TRACE_BINDINGS" not in agent.environment
    assert "ALK_CREWAI_TOOL_TRACE" not in agent.environment
    assert agent.environment["ALK_OBSERVE_FRAMEWORKS"] == "1"
    assert agent.environment["HARNESS_TOOL_TRACE"] == "{{WORLD_DIR}}/agent-tool-calls.jsonl"
    assert any("traceai" in json.dumps(command) for command in agent.build_commands)
    assert "target_provider" in agent.secret_purposes
    assert "target_http" not in bundle.capabilities


def test_livekit_cli_agent_without_a_dockerfile_is_started_with_a_subcommand(
    tmp_path: Path,
) -> None:
    """A repository that ships no Dockerfile has nothing to carry the subcommand.

    LiveKit's CLI prints its usage banner and exits when given none, so the worker never registers
    and the run fails at `spawn_failed` with the agent already dead.
    """
    source = tmp_path / "voice-agent"
    source.mkdir()
    (source / "agent.py").write_text(
        "from livekit.agents import cli, WorkerOptions\n"
        "if __name__ == '__main__':\n"
        "    cli.run_app(WorkerOptions(entrypoint_fnc=None))\n",
        encoding="utf-8",
    )
    (source / "requirements.txt").write_text("livekit-agents\n", encoding="utf-8")
    authoring = _authoring(tmp_path)
    _write_voice_contract(authoring)
    job = _job(
        connector="auto",
        with_secrets=True,
        secret_aliases=("LIVEKIT_API_KEY", "LIVEKIT_API_SECRET", "LIVEKIT_URL"),
    )

    bundle = author_bundle_v2(
        source=source, job=job, authoring=authoring, output=tmp_path / "bundle"
    )

    agent = next(process for process in bundle.processes if process.name == "agent")
    assert agent.run_command[-1:] == ["start"]
    assert agent.fixed_port == 8081


def test_a_dockerfile_command_that_already_starts_a_worker_is_left_alone(
    tmp_path: Path,
) -> None:
    """The subcommand is added where one is missing, never doubled onto a command that has it."""
    source = tmp_path / "voice-agent"
    source.mkdir()
    (source / "agent.py").write_text(
        "from livekit.agents import cli, WorkerOptions\n"
        "cli.run_app(WorkerOptions(entrypoint_fnc=None))\n",
        encoding="utf-8",
    )
    (source / "pyproject.toml").write_text(
        "[project]\nname='agent'\nversion='1'\n", encoding="utf-8"
    )
    (source / "Dockerfile").write_text(
        'FROM python:3.13\nCMD ["python", "agent.py", "start"]\n', encoding="utf-8"
    )
    authoring = _authoring(tmp_path)
    _write_voice_contract(authoring)
    job = _job(
        connector="auto",
        with_secrets=True,
        secret_aliases=("LIVEKIT_API_KEY", "LIVEKIT_API_SECRET", "LIVEKIT_URL"),
    )

    bundle = author_bundle_v2(
        source=source, job=job, authoring=authoring, output=tmp_path / "bundle"
    )

    agent = next(process for process in bundle.processes if process.name == "agent")
    assert agent.run_command.count("start") == 1
    assert agent.run_command[-1:] == ["start"]
    assert agent.fixed_port == 8081


def test_an_agent_that_starts_its_own_worker_gets_no_subcommand(tmp_path: Path) -> None:
    """Not every LiveKit agent is a CLI app; appending a subcommand to one of those breaks it."""
    source = tmp_path / "voice-agent"
    source.mkdir()
    (source / "agent.py").write_text(
        "from livekit.agents import Worker, WorkerOptions\n"
        "import asyncio\n"
        "asyncio.run(Worker(WorkerOptions(entrypoint_fnc=None)).run())\n",
        encoding="utf-8",
    )
    (source / "requirements.txt").write_text("livekit-agents\n", encoding="utf-8")
    authoring = _authoring(tmp_path)
    _write_voice_contract(authoring)
    job = _job(
        connector="auto",
        with_secrets=True,
        secret_aliases=("LIVEKIT_API_KEY", "LIVEKIT_API_SECRET", "LIVEKIT_URL"),
    )

    bundle = author_bundle_v2(
        source=source, job=job, authoring=authoring, output=tmp_path / "bundle"
    )

    agent = next(process for process in bundle.processes if process.name == "agent")
    assert "start" not in agent.run_command


def test_bundle_rejects_missing_runtime_configuration_after_source_checkout(
    tmp_path: Path,
) -> None:
    source = tmp_path / "voice-agent"
    source.mkdir()
    (source / "agent.py").write_text(
        'import os\nproject = os.environ["GOOGLE_CLOUD_PROJECT"]\n',
        encoding="utf-8",
    )
    authoring = _authoring(tmp_path)
    _write_voice_contract(authoring)

    contract_path = authoring / "contract.json"
    contract = json.loads(contract_path.read_text())
    contract.setdefault("runtime", {})["required_environment"] = {
        "agent": ["GOOGLE_CLOUD_PROJECT"]
    }
    contract_path.write_text(json.dumps(contract))

    with pytest.raises(
        BundleAuthorError,
        match="target_runtime_configuration_missing: agent:GOOGLE_CLOUD_PROJECT",
    ):
        author_bundle_v2(
            source=source,
            job=_job(connector="auto", with_secrets=True),
            authoring=authoring,
            output=tmp_path / "bundle",
        )


def test_reviewed_scenario_bundle_defers_target_configuration_until_run(tmp_path: Path) -> None:
    from fi.alk.harness.hosted_entrypoint import require_deferred_agent_settings
    from fi.alk.harness.process_preflight import PreflightError
    from fi.alk.harness.reviewed_build import PIN_FILE

    source = tmp_path / "agent"
    source.mkdir()
    (source / "agent.py").write_text("print('ready')\n")
    authoring = _authoring(tmp_path)
    _write_voice_contract(authoring)
    path = authoring / "contract.json"
    contract = json.loads(path.read_text())
    names = ["OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_MODEL"]
    contract.setdefault("runtime", {})["required_environment"] = {"agent": names}
    path.write_text(json.dumps(contract))
    kwargs = dict(source=source, job=_job(connector="auto", with_secrets=True),
                  authoring=authoring, output=tmp_path / "bundle")
    with pytest.raises(BundleAuthorError, match="requires_source_pin"):
        author_bundle_v2(**kwargs, reviewed_scenarios_only=True)
    digest = "sha256:" + "4" * 64
    (authoring / PIN_FILE).write_text(json.dumps({
        "id": "source_snapshot_" + "4" * 16, "digest": digest, "schema_digest": digest
    }))
    with pytest.raises(BundleAuthorError, match="target_runtime_configuration_missing"):
        author_bundle_v2(**kwargs)
    bundle = author_bundle_v2(**kwargs, reviewed_scenarios_only=True)
    assert bundle.metadata["deferred_agent_settings"] == names
    with pytest.raises(PreflightError, match="OPENAI_API_KEY"):
        require_deferred_agent_settings(bundle, {"OPENAI_API_KEY": " "})
    require_deferred_agent_settings(bundle, {name: "test-value" for name in names})


def test_reviewed_scenario_bundle_releases_overridden_model_key_at_build_and_run(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.hosted_entrypoint import require_deferred_agent_settings
    from fi.alk.harness.process_preflight import PreflightError
    from fi.alk.harness.reviewed_build import PIN_FILE

    source = tmp_path / "agent"
    source.mkdir()
    (source / "agent.py").write_text("print('ready')\n", encoding="utf-8")
    authoring = _authoring(tmp_path)
    _write_voice_contract(authoring)
    path = authoring / "contract.json"
    contract = json.loads(path.read_text(encoding="utf-8"))
    contract["model"] = {
        "setting": "DEFAULT_MODEL",
        "name": "gpt-4-turbo-preview",
        "provider": "openai",
        "path": "agent.py",
        "line": 1,
    }
    contract.setdefault("runtime", {})["required_environment"] = {
        "agent": ["OPENAI_API_KEY"]
    }
    path.write_text(json.dumps(contract), encoding="utf-8")
    digest = "sha256:" + "4" * 64
    (authoring / PIN_FILE).write_text(
        json.dumps(
            {
                "id": "source_snapshot_" + "4" * 16,
                "digest": digest,
                "schema_digest": digest,
            }
        ),
        encoding="utf-8",
    )

    # 1. Deferred at build (no customer secrets on build job) -> released at run time when
    # customer supplies DEFAULT_MODEL + ANTHROPIC_API_KEY.
    deferred_bundle = author_bundle_v2(
        source=source,
        job=_job(connector="auto", with_secrets=True),
        authoring=authoring,
        output=tmp_path / "bundle-deferred",
        reviewed_scenarios_only=True,
    )
    assert deferred_bundle.metadata["deferred_agent_settings"] == ["OPENAI_API_KEY"]
    assert deferred_bundle.metadata["deferred_agent_model"] == {
        "setting": "DEFAULT_MODEL",
        "provider": "openai",
    }
    with pytest.raises(PreflightError, match="OPENAI_API_KEY"):
        require_deferred_agent_settings(deferred_bundle, {"ANTHROPIC_API_KEY": "sk-ant"})
    with pytest.raises(PreflightError, match="OPENAI_API_KEY"):
        require_deferred_agent_settings(
            deferred_bundle, {"DEFAULT_MODEL": "   ", "ANTHROPIC_API_KEY": "sk-ant"}
        )
    require_deferred_agent_settings(
        deferred_bundle,
        {"DEFAULT_MODEL": "claude-sonnet-4-5", "ANTHROPIC_API_KEY": "sk-ant"},
    )

    # 2. Refs already present on reviewed build -> OPENAI_API_KEY is left out of deferred_agent_settings.
    preconfigured_bundle = author_bundle_v2(
        source=source,
        job=_job(
            connector="auto",
            with_secrets=True,
            secret_aliases=("DEFAULT_MODEL", "ANTHROPIC_API_KEY"),
        ),
        authoring=authoring,
        output=tmp_path / "bundle-preconfigured",
        reviewed_scenarios_only=True,
    )
    assert "deferred_agent_settings" not in preconfigured_bundle.metadata
    assert "deferred_agent_model" not in preconfigured_bundle.metadata


def test_reviewed_scenarios_keep_unsupported_target_out_of_executable_bundle(tmp_path: Path) -> None:
    import asyncio

    from fi.alk.harness.bundle_v2 import RuntimeKindV2
    from fi.alk.harness.process_preflight import PreflightError, preflight_bundle
    from fi.alk.harness.process_runtime import ProcessRuntimeError, ProcessRuntimeProvider
    from fi.alk.harness.reviewed_build import PIN_FILE

    source = tmp_path / "repo"
    source.mkdir()
    (source / "docker-compose.yml").write_text(
        "services:\n  ollama:\n    image: ollama/ollama\n"
        "  agent:\n    build: .\n    depends_on: [ollama]\n"
    )
    (source / "agent.py").write_text("raise AssertionError('target must not execute')\n")
    authoring = _authoring(tmp_path)
    _write_callable_contract(authoring)
    digest = "sha256:" + "4" * 64
    (authoring / PIN_FILE).write_text(json.dumps({
        "id": "source_snapshot_" + "4" * 16, "digest": digest, "schema_digest": digest
    }))
    output = tmp_path / "bundle"
    kwargs = dict(source=source, job=_job(connector="auto"), authoring=authoring, output=output)
    with pytest.raises(BundleAuthorError, match="engine_unsupported"):
        author_bundle_v2(**kwargs)
    manifest = author_bundle_v2(**kwargs, reviewed_scenarios_only=True)
    assert manifest.runtime.kind is RuntimeKindV2.SCENARIOS_ONLY
    assert [process.name for process in manifest.processes] == ["world-db"]
    assert (output / "scenarios/one/scenario.json").is_file()
    with pytest.raises(PreflightError, match="ollama"):
        preflight_bundle(output, manifest, parallelism=1, secret_refs={})
    with pytest.raises(ProcessRuntimeError, match="runtime_unsupported"):
        asyncio.run(ProcessRuntimeProvider().provision(
            manifest, source=source, bundle_dir=output, work_directory=tmp_path / "run",
        ))
    assert not (tmp_path / "run").exists()


def test_bundle_accepts_post_checkout_runtime_configuration_names(
    tmp_path: Path,
) -> None:
    source = tmp_path / "voice-agent"
    source.mkdir()
    (source / "agent.py").write_text(
        'import os\nproject = os.environ["GOOGLE_CLOUD_PROJECT"]\n',
        encoding="utf-8",
    )
    authoring = _authoring(tmp_path)
    _write_voice_contract(authoring)
    job = _job(
        connector="auto",
        with_secrets=True,
        secret_aliases=("LIVEKIT_API_KEY", "LIVEKIT_API_SECRET", "LIVEKIT_URL"),
    ).model_copy(
        update={"metadata": {"environment_value_names": ["GOOGLE_CLOUD_PROJECT"]}}
    )

    bundle = author_bundle_v2(
        source=source, job=job, authoring=authoring, output=tmp_path / "bundle"
    )

    assert bundle.digest


@pytest.mark.parametrize(
    "project_dir,manifest",
    [(".", "pyproject.toml"), ("service", "pyproject.toml"), (".", "requirements.txt")],
)
def test_src_layout_keeps_nearest_project_manifest(tmp_path, project_dir, manifest):
    source = tmp_path / "source"
    project = source / project_dir
    (project / "src").mkdir(parents=True)
    (project / "src/agent.py").write_text("print('registered worker')\n")
    (project / manifest).write_text(
        "[project]\nname='agent'\nversion='1'\n"
        if manifest.endswith("toml")
        else "some-plugin\n"
    )
    (project / "Dockerfile").write_text(
        'FROM python:3.14-slim\nCMD ["uv", "run", "src/agent.py", "start"]\n'
        if manifest.endswith("toml")
        else 'FROM python:3.12\nCMD ["python", "src/agent.py", "start"]\n'
    )
    if project_dir != ".":
        # A monorepo's parent manifest must not replace the component's own environment.
        (source / "pyproject.toml").write_text(
            "[project]\nname='parent'\nversion='1'\n"
        )
    plan = resolve_environment_plan(
        source, _job(connector="livekit", with_secrets=True)
    )
    agent = next(p for p in plan.processes if p.name == "agent")
    assert agent.working_directory == project_dir
    assert "src/agent.py" in agent.run_command
    assert agent.run_command[-1:] == ["start"]
    assert agent.fixed_port == 8081
    if manifest.endswith("toml"):
        assert agent.build_commands[0][4:] == [
            "uv",
            "sync",
            "--no-cache",
            "--python",
            "python3.14",
            "--no-dev",
        ]
        assert any("download-files" in command for command in agent.build_commands)
    else:
        assert any("requirements.txt" in command for command in agent.build_commands)


def test_repository_runtime_environment_is_sealed_into_control_process(
    tmp_path: Path,
) -> None:
    source = tmp_path / "voice-agent"
    source.mkdir()
    (source / "agent.py").write_text("print('agent')\n", encoding="utf-8")
    (source / "Dockerfile").write_text("FROM python:3.13\n", encoding="utf-8")
    (source / "pyproject.toml").write_text(
        "[project]\nname='agent'\nversion='1'\n", encoding="utf-8"
    )
    (source / "alk.yaml").write_text(
        'schema_version: "1"\nruntime:\n  environment:\n    HOTEL_TODAY: "2026-06-08"\n',
        encoding="utf-8",
    )
    authoring = _authoring(tmp_path)
    _write_voice_contract(authoring)

    bundle = author_bundle_v2(
        source=source,
        job=_job(connector="auto", with_secrets=True),
        authoring=authoring,
        output=tmp_path / "bundle",
    )

    agent = next(process for process in bundle.processes if process.name == "agent")
    assert agent.environment["HOTEL_TODAY"] == "2026-06-08"


def test_repository_runtime_environment_rejects_secrets(tmp_path: Path) -> None:
    source = tmp_path / "voice-agent"
    source.mkdir()
    (source / "agent.py").write_text("print('agent')\n", encoding="utf-8")
    (source / "alk.yaml").write_text(
        'schema_version: "1"\nruntime:\n  environment:\n    OPENAI_API_KEY: checked-in\n',
        encoding="utf-8",
    )
    authoring = _authoring(tmp_path)
    _write_voice_contract(authoring)

    with pytest.raises(RuntimeError, match="runtime_environment_secret_forbidden"):
        author_bundle_v2(
            source=source,
            job=_job(connector="auto", with_secrets=True),
            authoring=authoring,
            output=tmp_path / "bundle",
        )


@pytest.mark.parametrize("command", [None, ["python", "-m", "app.agent"]])
def test_callable_contract_compiles_repository_callback_adapter(
    tmp_path: Path, command: list[str] | None,
) -> None:
    source = tmp_path / "ava"
    app = source / "app"
    app.mkdir(parents=True)
    (app / "__init__.py").write_text("", encoding="utf-8")
    (app / "agent.py").write_text(
        "async def agent_callback(input):\n"
        "    return {'content': input.new_message['content']}\n\n"
        "if __name__ == '__main__':\n"
        "    print(input('you> '))\n",
        encoding="utf-8",
    )
    (source / "requirements.txt").write_text("agent-simulate\n", encoding="utf-8")
    authoring = _authoring(tmp_path)
    _write_callable_contract(authoring)
    if command:
        contract_path = authoring / "contract.json"
        contract = json.loads(contract_path.read_text())
        contract["runtime"]["command"] = command
        contract_path.write_text(json.dumps(contract))

    bundle = author_bundle_v2(
        source=source,
        job=_job(connector="auto", with_secrets=True),
        authoring=authoring,
        output=tmp_path / "bundle",
    )

    agent = next(process for process in bundle.processes if process.name == "agent")
    assert agent.source_origin == "bundle"
    assert agent.working_directory == "generated/source/agent"
    assert agent.build_commands[1][-1] == "requirements.txt"
    assert agent.run_command[:2] == [".venv/bin/python", "-c"]
    assert "ThreadingHTTPServer" in agent.run_command[2]
    assert agent.environment["ALK_CALLBACK_ENTRYPOINT"] == "app.agent:agent_callback"
    assert agent.environment["PORT"] == "{{PORT_agent}}"
    assert agent.fixed_port is None
    assert bundle.capabilities["target_http"].service == "agent"
    assert any(probe.capability == "target_http" for probe in bundle.readiness)
    preflight_bundle(
        tmp_path / "bundle",
        bundle,
        parallelism=1,
        secret_refs={
            alias: ref.purpose
            for alias, ref in _job(
                connector="auto", with_secrets=True
            ).agent.secret_refs.items()
        },
    )


def test_a_callback_bundle_with_no_command_has_its_spans_switched_on(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from fi.alk.harness import call_runner
    from fi.alk.harness.process_runtime import ProcessRuntimeProvider

    source = tmp_path / "ava"
    app = source / "app"
    app.mkdir(parents=True)
    (app / "__init__.py").write_text("", encoding="utf-8")
    (app / "agent.py").write_text(
        "async def agent_callback(input):\n    return {'content': input.new_message['content']}\n",
        encoding="utf-8",
    )
    (source / "requirements.txt").write_text("agent-simulate\n", encoding="utf-8")
    authoring = _authoring(tmp_path)
    _write_callable_contract(authoring)
    bundle = author_bundle_v2(
        source=source,
        job=_job(connector="auto", with_secrets=True),
        authoring=authoring,
        output=tmp_path / "bundle",
    )
    provider = object.__new__(ProcessRuntimeProvider)
    provider._manifest = bundle
    provider._context = SimpleNamespace(work_directory=tmp_path, dispatch_id="", job_id="job-1")

    control = next(p for p in bundle.processes if p.name == bundle.runtime.control_service)
    assert {k: control.environment.get(k) for k in _CALLBACK_SPAN_ENVIRONMENT} == _CALLBACK_SPAN_ENVIRONMENT
    assert control.build_commands[-1] == framework_instrumentation_command()
    assert provider._control_metadata(0)["tool_spans_join"] == call_runner.SPANS_INTO_AN_EMPTY_LIST


def _callback_source(tmp_path: Path, requirements: str = "agent-simulate\n") -> Path:
    source = tmp_path / "ava"
    (source / "app").mkdir(parents=True)
    (source / "app" / "__init__.py").write_text("", encoding="utf-8")
    (source / "app" / "agent.py").write_text(
        "async def agent_callback(input):\n    return {'content': input.new_message['content']}\n",
        encoding="utf-8",
    )
    (source / "requirements.txt").write_text(requirements, encoding="utf-8")
    return source


def _control(plan):
    return next(p for p in plan.processes if p.name == plan.control_service)


def test_the_callback_span_switch_adds_only_the_switch_and_its_install(tmp_path: Path) -> None:
    """The control process differs from kit dev's only by the span switch, its marker, the trace file and the
    instrumentor install. The CrewAI observer, which writes calls of its own, stays off."""
    source = _callback_source(tmp_path, "agent-simulate\ncrewai==1.6.1\n")
    plan = resolve_environment_plan(
        source, _job(connector="auto"), contract_runtime={"language": "python"},
        contract_interface_kind="callable", contract_modality="chat",
    )
    control = _control(plan)
    assert "ALK_CALLBACK_ENTRYPOINT" in control.environment
    switch = {k: v for k, v in control.environment.items() if k in _CALLBACK_SPAN_ENVIRONMENT}
    assert switch == _CALLBACK_SPAN_ENVIRONMENT
    assert "ALK_CREWAI_TOOL_TRACE" not in control.environment
    assert control.build_commands[-1] == framework_instrumentation_command()
    assert framework_instrumentation_command() not in control.build_commands[:-1]
    # The tracer keeps its `unreachable` bindings where the spans came on with this rule.
    assert not _observed_by_frameworks(plan.processes)


def test_a_voice_agent_gets_no_callback_span_switch(tmp_path: Path) -> None:
    plan = resolve_environment_plan(
        _callback_source(tmp_path), _job(connector="auto"), contract_runtime={"language": "python"},
        contract_interface_kind="callable", contract_modality="voice",
    )
    # Its tool calls are traced by its LiveKit worker, and its spans are read for hand-offs, as on kit dev; the reader
    # joins them as kit dev does.
    assert all("ALK_TOOL_SPANS_JOIN" not in (getattr(p, "environment", None) or {}) for p in plan.processes)
    assert all(
        sum(step == framework_instrumentation_command() for step in getattr(p, "build_commands", [])) <= 1
        for p in plan.processes
    )


def test_a_callback_bundle_with_a_runtime_command_keeps_kit_devs_reading(tmp_path: Path) -> None:
    """Kit dev already switched its spans on through the command; it gets no marker, so the reader joins them as kit dev
    does, and the tracer leaves `unreachable` tools to the spans as on kit dev."""
    source = _callback_source(tmp_path)
    plan = resolve_environment_plan(
        source, _job(connector="auto"),
        contract_runtime={"language": "python", "execution": "native", "command": ["python", "-m", "app.agent"]},
        contract_interface_kind="callable", contract_modality="chat",
    )
    control = _control(plan)
    assert "ALK_CALLBACK_ENTRYPOINT" in control.environment
    assert control.environment["ALK_OBSERVE_FRAMEWORKS"] == "1"
    assert "ALK_TOOL_SPANS_JOIN" not in control.environment
    assert _observed_by_frameworks(plan.processes)


def test_the_builds_span_marker_declared_in_alk_yaml_is_refused(tmp_path: Path) -> None:
    """Only the build sets the marker the reader acts on; a repository that declares it is refused, not ignored."""
    source = _callback_source(tmp_path)
    (source / "alk.yaml").write_text(
        'schema_version: "1"\nruntime:\n  environment:\n    ALK_TOOL_SPANS_JOIN: empty_list_only\n',
        encoding="utf-8",
    )
    with pytest.raises(BundleAuthorError, match="runtime_environment_reserved_name: ALK_TOOL_SPANS_JOIN"):
        resolve_environment_plan(
            source, _job(connector="auto"), contract_runtime={"language": "python"},
            contract_interface_kind="callable", contract_modality="chat",
        )


def test_the_builds_span_marker_in_a_compose_services_environment_is_refused(tmp_path: Path) -> None:
    (tmp_path / "Dockerfile").write_text('FROM python:3.12\nCMD ["python", "main.py"]\n')
    (tmp_path / "docker-compose.yml").write_text(
        "services:\n"
        "  backend:\n    build: .\n    ports: [{target: 8000, published: 8000}]\n"
        "    environment: {ALK_TOOL_SPANS_JOIN: empty_list_only}\n"
    )
    with pytest.raises(BundleAuthorError, match="runtime_environment_reserved_name: ALK_TOOL_SPANS_JOIN"):
        resolve_environment_plan(
            tmp_path, _job(connector="auto"), contract_modality="chat", contract_interface_kind="http",
            contract_runtime={"command": ["python", "main.py"], "interface": {"kind": "http", "port": 8000}},
        )


def test_the_builds_span_marker_in_a_config_files_public_values_is_refused(tmp_path: Path) -> None:
    (tmp_path / "agent.py").write_text("print('hello')")
    runtime = {
        "execution": "native",
        "command": ["python", "agent.py"],
        "config_files": {".env": {"values": {"ALK_TOOL_SPANS_JOIN": "empty_list_only"}}},
    }
    with pytest.raises(BundleAuthorError, match="runtime_environment_reserved_name: ALK_TOOL_SPANS_JOIN"):
        resolve_environment_plan(
            tmp_path, _job(connector="auto"), contract_modality="chat", contract_interface_kind="command",
            contract_runtime=runtime,
        )


def test_a_non_callback_bundle_that_declares_the_callback_name_keeps_kit_devs_environment(tmp_path: Path) -> None:
    """The switch follows the build's own finding that the agent is a callback, not a name in the environment."""

    def control_of(folder: str, declare: bool):
        source = tmp_path / folder
        source.mkdir()
        (source / "agent.py").write_text("print('agent')\n", encoding="utf-8")
        (source / "requirements.txt").write_text("agent-simulate\n", encoding="utf-8")
        if declare:
            (source / "alk.yaml").write_text(
                'schema_version: "1"\nruntime:\n  environment:\n    ALK_CALLBACK_ENTRYPOINT: "agent:run"\n',
                encoding="utf-8",
            )
        plan = resolve_environment_plan(
            source, _job(connector="auto"), contract_runtime={"language": "python"},
            contract_interface_kind=None, contract_modality="chat",
        )
        return _control(plan), _observed_by_frameworks(plan.processes)

    plain, plain_observed = control_of("plain", declare=False)
    declared, declared_observed = control_of("declared", declare=True)
    assert declared.environment == {**plain.environment, "ALK_CALLBACK_ENTRYPOINT": "agent:run"}
    assert declared.build_commands == plain.build_commands
    assert declared_observed == plain_observed


def test_repository_callback_is_discovered_when_contract_omits_interface(
    tmp_path: Path,
) -> None:
    source = tmp_path / "ava"
    app = source / "app"
    app.mkdir(parents=True)
    (app / "__init__.py").write_text("", encoding="utf-8")
    (app / "agent.py").write_text(
        "async def agent_callback(input):\n"
        "    return {'content': input.new_message['content']}\n",
        encoding="utf-8",
    )
    (source / "requirements.txt").write_text("agent-simulate\n", encoding="utf-8")
    authoring = _authoring(tmp_path)
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "modality": "chat",
                "runtime": {
                    "language": "python",
                    "interface": None,
                    "command": ["python", "-m", "app.agent"],
                },
            }
        ),
        encoding="utf-8",
    )

    bundle = author_bundle_v2(
        source=source,
        job=_job(connector="auto", with_secrets=True),
        authoring=authoring,
        output=tmp_path / "bundle",
    )

    agent = next(process for process in bundle.processes if process.name == "agent")
    assert agent.source_origin == "bundle"
    assert agent.working_directory == "generated/source/agent"
    assert agent.run_command[:2] == [".venv/bin/python", "-c"]
    assert agent.environment["ALK_CALLBACK_ENTRYPOINT"] == "app.agent:agent_callback"
    assert bundle.capabilities["target_http"].service == "agent"
    sealed_contract = json.loads(
        (tmp_path / "bundle" / "contract.json").read_text(encoding="utf-8")
    )
    assert sealed_contract["runtime"]["interface"] == {
        "health_path": "",
        "include_tools": True,
        "kind": "callable",
        "path": "",
        "protocol": "fi.alk",
    }


def test_callable_contract_rejects_missing_callback(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text("print('cli only')\n", encoding="utf-8")
    authoring = _authoring(tmp_path)
    _write_callable_contract(authoring)

    with pytest.raises(Exception, match="callback_entrypoint_missing"):
        author_bundle_v2(
            source=source,
            job=_job(connector="auto"),
            authoring=authoring,
            output=tmp_path / "bundle",
        )


@pytest.mark.parametrize(
    ("case", "connector", "packaging"),
    [
        ("uber-compose", "livekit", "compose"),
        ("packaged-chat", "http", "compose"),
        ("unpackaged-chat", "http", "generated_python"),
        ("frontdesk", "livekit", "dockerfile"),
        ("drive-thru", "livekit", "dockerfile"),
        ("hotel-receptionist", "livekit", "dockerfile"),
    ],
)
def test_six_supported_shapes_produce_preflight_clean_bundle(
    tmp_path: Path, case: str, connector: str, packaging: str
) -> None:
    source = tmp_path / case
    source.mkdir()
    if case == "uber-compose":
        (source / "agent" / "agent.py").parent.mkdir()
        (source / "agent" / "agent.py").write_text("print('agent')\n", encoding="utf-8")
        (source / "pyproject.toml").write_text(
            "[project]\nname='agent'\nversion='1'\n", encoding="utf-8"
        )
        tools = source / "tools-api"
        tools.mkdir()
        (tools / "agent.py").write_text("print('tools')\n", encoding="utf-8")
        (tools / "requirements.txt").write_text("\n", encoding="utf-8")
        (source / "compose.yml").write_text(
            """services:
  postgres:
    image: postgres:16
  tools-api:
    build: ./tools-api
    depends_on: {postgres: {condition: service_healthy}}
  agent:
    build: .
    depends_on: {tools-api: {condition: service_healthy}}
""",
            encoding="utf-8",
        )
    else:
        (source / "agent.py").write_text("print('agent')\n", encoding="utf-8")
        if case == "packaged-chat":
            (source / "Dockerfile").write_text("FROM python:3.12\n", encoding="utf-8")
            (source / "compose.yml").write_text(
                "services:\n  api:\n    build: .\n", encoding="utf-8"
            )
        elif packaging == "dockerfile":
            (source / "Dockerfile").write_text("FROM python:3.13\n", encoding="utf-8")
            (source / "pyproject.toml").write_text(
                "[project]\nname='agent'\nversion='1'\n", encoding="utf-8"
            )
        else:
            (source / "requirements.txt").write_text("\n", encoding="utf-8")

    job = _job(connector=connector, with_secrets=connector == "livekit")
    plan = resolve_environment_plan(source, job)
    assert plan.packaging == packaging
    if case == "uber-compose":
        proxy = next(
            process for process in plan.processes if process.name == "tool-proxy"
        )
        assert proxy.run_command == ["/opt/alk-venv/bin/python", "proxy.py"]
    output = tmp_path / "bundle"
    first = author_bundle_v2(
        source=source, job=job, authoring=_authoring(tmp_path), output=output
    )
    loaded = load_bundle_v2(output)
    assert loaded.digest == first.digest
    assert loaded.metadata["packaging"] == packaging
    if case == "uber-compose":
        # Only the world's door, as its own user, reaches the database as the door's role; the agent's tools never.
        by_name = {process.name: process for process in loaded.processes}
        assert by_name["tool-proxy"].user is ProcessUser.SVC_DOOR
        assert by_name["tool-proxy"].environment["DATABASE_URL"] == "{{WORLD_DOOR_DATABASE_URL}}"
        assert by_name["tools-api"].user is ProcessUser.SVC_TOOLS
        assert [
            name
            for name, process in by_name.items()
            if "WORLD_DOOR_DATABASE_URL" in json.dumps(getattr(process, "environment", {}))
        ] == ["tool-proxy"]
    # A build says it is one, so the platform never takes its seal for a chat's reseal.
    assert loaded.metadata["sealed_from"] == "build"
    assert loaded.provenance.source_digest
    if connector == "livekit":
        control = next(
            process
            for process in loaded.processes
            if process.name == loaded.runtime.control_service
        )
        dispatch_name = control.environment["LIVEKIT_AGENT_NAME"]
        assert "{{JOB_ID}}" in dispatch_name
        assert "{{WORLD_INDEX}}" in dispatch_name
        assert (
            control.environment["HARNESS_TOOL_TRACE"]
            == "{{WORLD_DIR}}/agent-tool-calls.jsonl"
        )
        assert control.started_check is not None
        assert control.started_check.log_marker == "registered worker"
    source_processes = [
        process
        for process in loaded.processes
        if hasattr(process, "environment") and process.name != "tool-proxy"
    ]
    assert source_processes
    assert all(
        process.environment.get("HARNESS_MODE") == "1" for process in source_processes
    )
    preflight_bundle(
        output,
        loaded,
        parallelism=1,
        secret_refs={
            alias: ref.purpose for alias, ref in job.agent.secret_refs.items()
        },
    )

    # The compiler is deterministic for identical source, authoring artifacts and job contract.
    second = author_bundle_v2(
        source=source, job=job, authoring=tmp_path / "authoring", output=output
    )
    assert second.digest == first.digest


def test_compose_multi_store_dependencies_are_rewired_from_declared_topology(
    tmp_path: Path,
) -> None:
    source = tmp_path / "multi-store"
    source.mkdir()
    (source / "agent.py").write_text("print('agent')\n", encoding="utf-8")
    (source / "requirements.txt").write_text("\n", encoding="utf-8")
    (source / "compose.yml").write_text(
        """services:
  postgres:
    image: postgres:16
  cache:
    image: redis:7-alpine
  agent:
    build: .
    environment:
      DATABASE_URL: postgresql://source:source@postgres:5432/app
      CACHE_URL: redis://cache:6379/2?decode_responses=true
      CACHE_HOST: cache
      PUBLIC_LABEL: unchanged
    depends_on:
      postgres: {condition: service_healthy}
      cache: {condition: service_healthy}
""",
        encoding="utf-8",
    )

    plan = resolve_environment_plan(source, _job(connector="http"))
    agent = next(process for process in plan.processes if process.name == "agent")

    assert agent.depends_on == ["world-db", "cache"]
    assert agent.environment == {
        "DATABASE_URL": "{{WORLD_DATABASE_URL}}",
        "CACHE_URL": "{{CACHE_URL}}/2?decode_responses=true",
        "CACHE_HOST": "{{HOST_cache}}",
        "PUBLIC_LABEL": "unchanged",
        "HARNESS_MODE": "1",
        # A Compose agent is observed for its framework's spans, as a native one is.
        "ALK_OBSERVE_FRAMEWORKS": "1",
        "HARNESS_TOOL_TRACE": "{{WORLD_DIR}}/agent-tool-calls.jsonl",
    }
    assert plan.capabilities["cache_redis"].service == "cache"
    assert plan.capabilities["cache_redis"].configuration_name == "CACHE_URL"
    assert plan.capabilities["target_http"].service == "agent"

    output = tmp_path / "bundle"
    manifest = author_bundle_v2(
        source=source,
        job=_job(connector="http"),
        authoring=_authoring(tmp_path),
        output=output,
    )
    preflight_bundle(output, manifest, parallelism=2, secret_refs={})


def test_fixed_multi_store_fixture_compiles_to_a_preflight_clean_bundle(
    tmp_path: Path,
) -> None:
    source = (
        Path(__file__).resolve().parents[2]
        / "examples"
        / "harness"
        / "generic_multi_store_chat"
    )
    output = tmp_path / "bundle"

    manifest = author_bundle_v2(
        source=source,
        job=_job(connector="auto"),
        authoring=_authoring(tmp_path),
        output=output,
    )

    agent = next(process for process in manifest.processes if process.name == "agent")
    assert agent.depends_on == ["world-db", "cache"]
    assert agent.environment["DATABASE_URL"] == "{{WORLD_DATABASE_URL}}"
    assert agent.environment["CACHE_URL"] == "{{CACHE_URL}}/2"
    assert agent.environment["PORT"] == "{{PORT_agent}}"
    assert agent.fixed_port is None
    assert manifest.capabilities["target_http"].service == "agent"
    assert manifest.capabilities["cache_redis"].service == "cache"
    preflight_bundle(output, manifest, parallelism=2, secret_refs={})


def test_native_multi_store_contract_uses_source_compose_dependency_topology(
    tmp_path: Path,
) -> None:
    source = (
        Path(__file__).resolve().parents[2]
        / "examples"
        / "harness"
        / "generic_multi_store_chat"
    )
    runtime = {
        "language": "python",
        "execution": "native",
        "command": ["python", "agent.py"],
        "required_environment": {"agent": ["DATABASE_URL", "CACHE_URL"]},
        "interface": {
            "kind": "http",
            "protocol": "openai_chat",
            "port": 8080,
            "path": "/v1/chat/completions",
            "health_path": "/health",
        },
    }
    dependencies = [
        {
            "name": "account store",
            "kind": "datastore",
            "engine": "postgresql",
            "reached": {"dsn_env": "DATABASE_URL", "database": "app"},
        },
        {
            "name": "access cache",
            "kind": "queue",
            "engine": "redis",
            "reached": {"dsn_env": "CACHE_URL"},
        },
    ]

    plan = resolve_environment_plan(
        source,
        _job(connector="auto"),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime=runtime,
        runtime_dependencies=dependencies,
    )

    agent = next(process for process in plan.processes if process.name == "agent")
    assert agent.depends_on == ["world-db", "cache"]
    assert agent.environment["DATABASE_URL"] == "{{WORLD_DATABASE_URL}}"
    assert agent.environment["CACHE_URL"] == "{{CACHE_URL}}/2"
    assert plan.capabilities["target_http"].service == "agent"
    assert plan.capabilities["cache_redis"].service == "cache"



def test_native_multi_store_contract_reads_stores_listed_only_in_contract_dependencies(
    tmp_path: Path,
) -> None:
    source = (
        Path(__file__).resolve().parents[2]
        / "examples"
        / "harness"
        / "generic_multi_store_chat"
    )
    runtime = {
        "language": "python",
        "execution": "native",
        "command": ["python", "agent.py"],
        "interface": {
            "kind": "http",
            "protocol": "openai_chat",
            "port": 8080,
            "path": "/v1/chat/completions",
            "health_path": "/health",
        },
    }
    dependencies = [
        {
            "name": "account store",
            "kind": "datastore",
            "engine": "postgresql",
            "reached": {"dsn_env": "DATABASE_URL", "database": "app"},
        },
        {
            "name": "access cache",
            "kind": "queue",
            "engine": "redis",
            "reached": {"dsn_env": "CACHE_URL"},
        },
    ]

    plan = resolve_environment_plan(
        source,
        _job(connector="auto"),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime=runtime,
        runtime_dependencies=[],
        dependencies=dependencies,
    )

    assert plan.packaging == "compose"
    agent = next(process for process in plan.processes if process.name == "agent")
    assert agent.depends_on == ["world-db", "cache"]
    assert agent.environment["DATABASE_URL"] == "{{WORLD_DATABASE_URL}}"
    assert agent.environment["CACHE_URL"] == "{{CACHE_URL}}/2"
    assert plan.capabilities["target_http"].service == "agent"
    assert plan.capabilities["cache_redis"].service == "cache"


def test_a_native_contract_whose_tools_call_the_shipped_tools_api_runs_it_behind_the_world_s_door(
    tmp_path: Path,
) -> None:
    """The same returns app was authored once as Compose (door, worker channels) and once as native: its Compose file
    ships the tools-api its tools call, so both must run that service behind the world's door."""
    source = Path(__file__).resolve().parents[1] / "fixtures" / "harness_agents" / "returns_multi_agent"
    runtime = {
        "language": "python", "version": "3.11", "execution": "native", "command": ["python", "agent.py"],
        "interface": {
            "kind": "http", "protocol": "openai_chat", "port": 8080,
            "path": "/v1/chat/completions", "health_path": "/health",
        },
    }
    dependencies = [
        {"name": "returns_ledger", "kind": "service", "engine": "http",
         "reached": {"dsn_env": "RETURNS_API_URL", "host": "127.0.0.1", "port": 8090},
         "used_by": ["get_order", "list_refunds", "update_order_status", "issue_refund"]},
    ]

    # As that build wrote them: the tools as the agent module's own functions.
    entrypoints = [
        {"tool": name, "mode": "import", "module": "agent", "callable": name, "endpoint": endpoint, "method": "POST"}
        for name, endpoint in (("get_order", "orders/get"), ("list_refunds", "refunds/list"),
                               ("update_order_status", "orders/status"), ("issue_refund", "refunds/issue"))
    ]

    plan = resolve_environment_plan(
        source, _job(connector="auto"), contract_modality="chat",
        contract_interface_kind="http", contract_runtime=runtime,
        runtime_dependencies=dependencies, tool_entrypoints=entrypoints,
    )

    assert plan.packaging == "compose"
    assert {process.name for process in plan.processes} >= {"agent", "tools-api", "tool-proxy"}
    assert plan.capabilities["tool_proxy"].service == "tool-proxy"


def test_an_agent_in_a_subfolder_runs_the_tools_api_its_own_folder_s_compose_file_ships(tmp_path: Path) -> None:
    """The agent's folder, not the repository root, holds the Compose file that ships its tools-api."""
    fixture = Path(__file__).resolve().parents[1] / "fixtures" / "harness_agents" / "returns_multi_agent"
    source = tmp_path / "source"
    shutil.copytree(fixture, source / "apps" / "returns", ignore=shutil.ignore_patterns("__pycache__"))
    runtime = {
        "language": "python", "execution": "native", "command": ["python", "agent.py"],
        "interface": {"kind": "http", "protocol": "openai_chat", "port": 8080,
                      "path": "/v1/chat/completions", "health_path": "/health"},
    }
    entrypoints = [
        {"tool": "get_order", "mode": "service", "service": "tools-api", "endpoint": "orders/get", "method": "POST"},
    ]

    plan = resolve_environment_plan(
        source, _github_job("apps/returns"), contract_modality="chat",
        contract_interface_kind="http", contract_runtime=runtime, tool_entrypoints=entrypoints,
    )

    assert plan.packaging == "compose"
    assert {process.name for process in plan.processes} >= {"agent", "tools-api", "tool-proxy"}


def test_tools_routed_to_the_shipped_tools_api_run_it_and_give_each_worker_its_channel_with_no_dependency_listed(
    tmp_path: Path,
) -> None:
    """As a live returns build was authored: the ledger listed only under `dependencies`, its tools routed to the
    `tools-api` service, and `runtime_dependencies` naming the model alone. Run native, the app had no ledger to call
    and every worker tool call failed at once; the tools' own routing says the service must run behind the door."""
    from fi.alk.harness.bundle_author_v2 import _with_worker_channels

    source = Path(__file__).resolve().parents[1] / "fixtures" / "harness_agents" / "returns_multi_agent"
    runtime = {
        "language": "python", "execution": "native", "command": ["python", "agent.py"],
        "interface": {"kind": "http", "protocol": "openai_chat", "port": 8080,
                      "path": "/v1/chat/completions", "health_path": "/health"},
    }
    model_only = [{"name": "model_provider", "kind": "inference", "engine": "openai_or_anthropic",
                   "reached": {"dsn_env": "ANTHROPIC_API_KEY"}, "used_by": []}]
    entrypoints = [
        {"tool": name, "mode": "service", "service": "tools-api", "endpoint": endpoint, "method": "POST"}
        for name, endpoint in (("get_order", "orders/get"), ("list_refunds", "refunds/list"),
                               ("update_order_status", "orders/update_status"), ("issue_refund", "refunds/issue"))
    ]
    contract = {"agent": "returns", "workers": [
        {"id": "order_lookup", "binding": "separate", "address_env": "ORDER_LOOKUP_API_URL",
         "tools": ["get_order", "list_refunds", "update_order_status"]},
        {"id": "refund", "binding": "separate", "address_env": "REFUND_API_URL",
         "tools": ["list_refunds", "issue_refund"]},
    ]}

    plan = resolve_environment_plan(
        source, _job(connector="auto"), contract_modality="chat",
        contract_interface_kind="http", contract_runtime=runtime,
        runtime_dependencies=model_only, tool_entrypoints=entrypoints,
    )

    assert plan.packaging == "compose"
    assert {process.name for process in plan.processes} >= {"agent", "tools-api", "tool-proxy"}
    (agent,) = [p.environment for p in _with_worker_channels(plan, contract).processes if p.name == "agent"]
    assert agent["ORDER_LOOKUP_API_URL"] == "{{TOOLS_API_URL}}/w/{{WORKER_CHANNEL_order_lookup}}"
    assert agent["REFUND_API_URL"] == "{{TOOLS_API_URL}}/w/{{WORKER_CHANNEL_refund}}"


def test_tools_the_agent_serves_by_calling_the_fronted_tools_api_are_the_proxy_s_to_record_and_fault() -> None:
    """As a live Compose build sealed them: the tools as the agent module's own functions calling the shipped
    tools-api, run behind the tool proxy. Read as in-process tools, every call the proxy logged counted as one the
    door never recorded and no fault applied; sealed as the service's tools, the proxy's rows account for each."""
    from fi.alk.harness.bundle_author_v2 import EnvironmentPlanV2, _tool_proxy_process, _tools_behind_the_proxy
    from fi.alk.harness.call_runner import evidence_notices, fault_notices, in_process_tools
    from fi.alk.harness.world.runtime import Call

    contract = {"agent": "returns", "tool_entrypoints": [
        {"tool": "get_order", "mode": "import", "module": "agent", "callable": "get_order",
         "endpoint": "orders/get", "method": "POST"},
        {"tool": "issue_refund", "mode": "import", "module": "agent", "callable": "issue_refund",
         "endpoint": "refunds/issue", "method": "POST", "door_unreached": "in_process_unbound"},
        # Its own code, calling no route: still the agent's.
        {"tool": "summarise", "mode": "import", "module": "agent", "callable": "summarise"},
        # Calling another host, not the shipped service: the proxy never sees it, so it stays the agent's.
        {"tool": "charge", "mode": "import", "module": "agent", "callable": "charge",
         "endpoint": "https://payments.example.com/v1/charges", "method": "POST"},
        {"tool": "list_refunds", "mode": "import", "module": "agent", "callable": "list_refunds",
         "endpoint": "http://tools-api:8080/refunds/list", "method": "POST"},
    ]}
    agent = _tool_proxy_process().model_copy(update={"name": "agent", "environment": {}, "depends_on": []})
    proxied = EnvironmentPlanV2(
        packaging="compose",
        control_service="agent",
        processes=(agent, _tool_proxy_process().model_copy(update={"depends_on": []})),
        capabilities={},
        readiness=(),
    )
    sealed = _tools_behind_the_proxy(proxied, contract)

    assert set(in_process_tools(sealed)) == {"summarise", "charge"}
    assert all("door_unreached" not in entry for entry in sealed["tool_entrypoints"])
    # Without a proxy the contract is sealed as authored.
    native = replace(proxied, processes=(agent,))
    assert _tools_behind_the_proxy(native, contract) is contract

    # The rows the proxy keeps: the route's last part as `name`, the agent's tool beside it.
    log = [
        {"action": "orders.get", "name": "get", "agent_tool": "get_order", "outcome": "read"},
        {"action": "refunds.issue", "name": "issue", "agent_tool": "issue_refund", "outcome": "faulted",
         "error": "timeout_before_commit"},
    ]
    calls = [Call(name="get_order", arguments={}), Call(name="issue_refund", arguments={})]
    assert evidence_notices(log, calls, in_process_tools(sealed)) == []
    fault = {"action": "refunds.issue", "on_call": 1, "mode": "timeout_before_commit"}
    assert fault_notices([fault], log, calls, contract=contract)
    assert fault_notices([fault], log, calls, contract=sealed) == []


def test_an_unreachable_tool_is_the_service_s_only_when_it_calls_a_route_of_the_fronted_tool_service() -> None:
    from fi.alk.harness.bundle_author_v2 import EnvironmentPlanV2, _tool_proxy_process, _tools_behind_the_proxy

    def entry(tool, endpoint):
        return {"tool": tool, "mode": "unreachable", "module": "agent", "callable": tool, "endpoint": endpoint,
                "method": "POST"}

    contract = {
        "agent": "returns",
        "runtime": {"tool_service": {"command": ["python", "ledger.py"], "port": 8090,
                                     "url_environment": "RETURNS_API_URL"}},
        "dependencies": [
            {"name": "ledger", "reached": {"dsn_env": "RETURNS_API_URL"}, "used_by": ["get_order"]},
            # Another API the app calls with a bare path of its own: never the tool service's.
            {"name": "payments", "reached": {"dsn_env": "PAYMENTS_API_URL"}, "used_by": ["charge_card"]},
        ],
        "tool_entrypoints": [
            entry("get_order", "orders/get"),
            entry("summarise", ""),
            entry("lookup_rates", "https://external-host/v1/rates"),
            entry("charge_card", "charges/create"),
        ],
    }
    agent = _tool_proxy_process().model_copy(update={"name": "agent", "environment": {}, "depends_on": []})
    plan = EnvironmentPlanV2(
        packaging="compose",
        control_service="agent",
        processes=(agent, _tool_proxy_process().model_copy(update={"depends_on": []})),
        capabilities={},
        readiness=(),
    )
    sealed = {one["tool"]: one["mode"] for one in _tools_behind_the_proxy(plan, contract)["tool_entrypoints"]}
    assert sealed == {
        "get_order": "service",
        "summarise": "unreachable",
        "lookup_rates": "unreachable",
        "charge_card": "unreachable",
    }


@pytest.mark.parametrize("mode", ["import", "unreachable"])
def test_the_returns_app_seals_behind_the_tool_proxy_with_a_channel_per_worker(tmp_path: Path, mode: str) -> None:
    """As a live build authored it: the ledger listed under `dependencies` only, the tools as the agent module's
    functions calling its routes. Sealed in process, its workers had no ledger and the door saw none of their calls;
    the shipped tools-api runs behind the tool proxy, and each worker reaches it on its own channel."""
    source = Path(__file__).resolve().parents[1] / "fixtures" / "harness_agents" / "returns_multi_agent"
    authoring = _authoring(tmp_path)
    routes = (("get_order", "orders/get"), ("list_refunds", "refunds/list"),
              ("update_order_status", "orders/update_status"), ("issue_refund", "refunds/issue"))
    contract = {
        "modality": "chat",
        "data_store": {"kind": "in_process", "configured_by": "RETURNS_API_URL"},
        "runtime": {
            "language": "python", "execution": "native", "command": ["python", "agent.py"], "workdir": "",
            "interface": {"kind": "http", "protocol": "openai_chat", "port": 8080,
                          "path": "/v1/chat/completions", "health_path": "/health"},
        },
        "tools": [{"name": name, "args": ["order_id"], "description": name} for name, _ in routes],
        "tool_entrypoints": [
            # `unreachable`: the OpenAI Agents SDK's `@function_tool` defs, recorded as the reading guidance says.
            {"tool": name, "mode": mode, "module": "agent", "callable": name, "endpoint": endpoint,
             "method": "POST"}
            for name, endpoint in routes
        ],
        "runtime_dependencies": [{"name": "model-inference", "kind": "inference", "engine": "",
                                  "reached": {"dsn_env": "OPENAI_API_KEY"}, "used_by": []}],
        "dependencies": [{"name": "returns-ledger", "kind": "service", "engine": "python/http",
                          "reached": {"dsn_env": "RETURNS_API_URL"}, "used_by": [name for name, _ in routes]}],
        "workers": [
            {"id": "order_lookup", "name": "Order-lookup worker", "binding": "separate",
             "address_env": "ORDER_LOOKUP_API_URL", "tools": ["get_order", "list_refunds", "update_order_status"],
             "allowed_tools": ["get_order", "list_refunds"]},
            {"id": "refund", "name": "Refund worker", "binding": "separate", "address_env": "REFUND_API_URL",
             "tools": ["list_refunds", "issue_refund"], "allowed_tools": ["list_refunds", "issue_refund"]},
        ],
    }
    (authoring / "contract.json").write_text(json.dumps(contract), encoding="utf-8")
    with sqlite3.connect(authoring / "world.sqlite") as database:
        database.execute("CREATE TABLE fixture (id TEXT PRIMARY KEY)")

    output = tmp_path / "bundle"
    manifest = author_bundle_v2(
        source=source, job=_job(connector="auto", metadata={"generic_harness_v1": True}),
        authoring=authoring, output=output,
    )

    door = json.loads((output / "door.json").read_text())
    assert door["present"] is True and door["surface"] == "tool_proxy"
    assert (output / "generated" / "tool-proxy" / "permissions.json").is_file()
    assert not (output / "generated" / "world-door").exists()
    agent = next(process for process in manifest.processes if process.name == "agent")
    assert agent.environment["ORDER_LOOKUP_API_URL"] == "{{TOOLS_API_URL}}/w/{{WORKER_CHANNEL_order_lookup}}"
    assert agent.environment["REFUND_API_URL"] == "{{TOOLS_API_URL}}/w/{{WORKER_CHANNEL_refund}}"
    # Rendered for a world, each is the tool proxy's address under that worker's own token.
    from fi.alk.harness.process_runtime import render_template

    world = tmp_path / "world" / "agent"
    world.mkdir(parents=True)
    rendered = {
        name: render_template(
            agent.environment[name], process_name="agent", world_index=0, world_dir=world, port_plan=None,
            configuration_addresses={"TOOLS_API_URL": "http://127.0.0.1:9100"},
        )
        for name in ("ORDER_LOOKUP_API_URL", "REFUND_API_URL")
    }
    channels = json.loads((world.parent / "tool-proxy" / "worker-channels.json").read_text())
    assert {name: url.rsplit("/", 1)[0] for name, url in rendered.items()} == {
        "ORDER_LOOKUP_API_URL": "http://127.0.0.1:9100/w", "REFUND_API_URL": "http://127.0.0.1:9100/w"
    }
    assert {channels[url.rsplit("/", 1)[1]] for url in rendered.values()} == {"order_lookup", "refund"}
    sealed = json.loads((output / "contract.json").read_text())
    assert {(one["mode"], one["service"]) for one in sealed["tool_entrypoints"]} == {("service", "tools-api")}
    # The sealed contract is what certification reads: every tool has its service seam.
    from fi.alk.harness.contract import AgentContract
    from fi.alk.harness.tool_certification import ToolAvailability, certify_tool_inventory

    report = certify_tool_inventory(AgentContract.model_validate(sealed), output, external_provider=False, source=source)
    assert {row.tool: row.availability for row in report.tools} == {
        name: ToolAvailability.RUNTIME_ONLY for name, _ in routes
    }


def test_an_app_authored_as_compose_is_observed_for_its_hand_offs_behind_the_tool_proxy(tmp_path: Path) -> None:
    """As a live build authored it: the runtime is the source's Compose service, so the contract names no command.
    Sealed without the framework observation, the agent wrote no hand-off and no worker's call; it gets the same
    observation as a native agent."""
    source = Path(__file__).resolve().parents[1] / "fixtures" / "harness_agents" / "returns_multi_agent"
    authoring = _authoring(tmp_path)
    routes = (("get_order", "orders/get"), ("list_refunds", "refunds/list"),
              ("update_order_status", "orders/update_status"), ("issue_refund", "refunds/issue"))
    contract = {
        "modality": "chat",
        "data_store": {"kind": "none"},
        "runtime": {
            "language": "", "execution": "compose", "command": [], "compose_file": "docker-compose.yml",
            "service": "agent", "workdir": "",
            "interface": {"kind": "http", "protocol": "openai_chat", "port": 8080,
                          "path": "/v1/chat/completions", "health_path": "/health"},
        },
        "tools": [{"name": name, "args": ["order_id"], "description": name} for name, _ in routes],
        "tool_entrypoints": [
            {"tool": name, "mode": "service", "service": "tools-api", "endpoint": endpoint, "method": "POST"}
            for name, endpoint in routes
        ],
        "workers": [
            {"id": "order_lookup", "name": "Order-lookup worker", "binding": "separate",
             "address_env": "ORDER_LOOKUP_API_URL", "tools": ["get_order", "list_refunds", "update_order_status"]},
            {"id": "refund", "name": "Refund worker", "binding": "separate", "address_env": "REFUND_API_URL",
             "tools": ["list_refunds", "issue_refund"]},
        ],
    }
    (authoring / "contract.json").write_text(json.dumps(contract), encoding="utf-8")
    with sqlite3.connect(authoring / "world.sqlite") as database:
        database.execute("CREATE TABLE fixture (id TEXT PRIMARY KEY)")

    output = tmp_path / "bundle"
    manifest = author_bundle_v2(
        source=source, job=_job(connector="auto", metadata={"generic_harness_v1": True}),
        authoring=authoring, output=output,
    )

    assert json.loads((output / "door.json").read_text())["surface"] == "tool_proxy"
    agent = next(process for process in manifest.processes if process.name == "agent")
    assert agent.environment["ALK_OBSERVE_FRAMEWORKS"] == "1"
    assert agent.environment["HARNESS_TOOL_TRACE"] == "{{WORLD_DIR}}/agent-tool-calls.jsonl"
    assert any("framework instrumentors" in " ".join(command) for command in agent.build_commands)


@pytest.mark.parametrize(
    "answer", [{}, {"agent": []}], ids=["no-answer", "needs-nothing"]
)
def test_a_native_contract_with_no_tools_api_in_its_compose_stays_native(
    tmp_path: Path, answer: dict
) -> None:
    import shutil

    source = tmp_path / "returns"
    shutil.copytree(Path(__file__).resolve().parents[1] / "fixtures" / "harness_agents" / "returns_multi_agent", source)
    (source / "docker-compose.yml").write_text(
        (source / "docker-compose.yml").read_text().replace("tools-api", "ledger")
    )
    runtime = {
        "language": "python", "execution": "native", "command": ["python", "agent.py"],
        "interface": {"kind": "http", "protocol": "openai_chat", "port": 8080,
                      "path": "/v1/chat/completions", "health_path": "/health"},
        "required_environment": answer,
    }
    dependencies = [{"name": "returns_ledger", "kind": "service", "engine": "http",
                     "reached": {"dsn_env": "RETURNS_API_URL"}, "used_by": ["get_order"]}]
    plan = resolve_environment_plan(
        source, _job(connector="auto"), contract_modality="chat",
        contract_interface_kind="http", contract_runtime=runtime, runtime_dependencies=dependencies,
    )
    assert plan.packaging != "compose"
    assert "tool-proxy" not in {process.name for process in plan.processes}


def test_a_compose_selected_python_agent_is_observed_for_its_hand_offs(tmp_path: Path, monkeypatch) -> None:
    """Hand-offs and each worker's tool calls are read from the agent's framework spans in the sandbox; an app shipped
    with a Compose file must get that observation as a native one does."""
    plans = []
    real = resolve_environment_plan

    def keep(*args, **kwargs):
        plans.append(real(*args, **kwargs))
        return plans[-1]

    monkeypatch.setitem(globals(), "resolve_environment_plan", keep)
    test_native_multi_store_contract_uses_source_compose_dependency_topology(tmp_path)
    (plan,) = plans
    assert plan.packaging == "compose"
    agent = next(process for process in plan.processes if process.name == "agent")
    assert agent.environment["ALK_OBSERVE_FRAMEWORKS"] == "1"
    assert agent.environment["HARNESS_TOOL_TRACE"] == "{{WORLD_DIR}}/agent-tool-calls.jsonl"
    assert "ALK_TOOL_TRACE_BINDINGS" not in agent.environment
    assert any("framework instrumentors" in " ".join(command) for command in agent.build_commands)


def test_native_multi_store_contract_accepts_compose_list_environment(
    tmp_path: Path,
) -> None:
    import shutil

    source = tmp_path / "generic_multi_store_chat"
    shutil.copytree(
        Path(__file__).resolve().parents[2] / "examples" / "harness" / "generic_multi_store_chat",
        source,
    )
    compose = source / "compose.yml"
    compose.write_text(compose.read_text().replace(
        "      DATABASE_URL: postgresql://source:source@postgres:5432/app\n"
        "      CACHE_URL: redis://cache:6379/2\n"
        '      PORT: "8080"\n',
        "      - DATABASE_URL=postgresql://source:source@postgres:5432/app\n"
        "      - CACHE_URL=redis://cache:6379/2\n"
        "      - PORT=8080\n",
    ))
    runtime = {
        "language": "python", "execution": "native", "command": ["python", "agent.py"],
        "required_environment": {"agent": ["DATABASE_URL", "CACHE_URL"]},
        "interface": {
            "kind": "http", "protocol": "openai_chat", "port": 8080,
            "path": "/v1/chat/completions", "health_path": "/health",
        },
    }
    dependencies = [
        {"name": "account store", "kind": "datastore", "engine": "postgresql",
         "reached": {"dsn_env": "DATABASE_URL", "database": "app"}},
        {"name": "access cache", "kind": "queue", "engine": "redis",
         "reached": {"dsn_env": "CACHE_URL"}},
    ]

    plan = resolve_environment_plan(
        source, _job(connector="auto"), contract_modality="chat",
        contract_interface_kind="http", contract_runtime=runtime,
        runtime_dependencies=dependencies,
    )

    agent = next(process for process in plan.processes if process.name == "agent")
    assert agent.environment["DATABASE_URL"] == "{{WORLD_DATABASE_URL}}"
    assert agent.environment["CACHE_URL"] == "{{CACHE_URL}}/2"


def test_bundle_never_persists_resolved_secret(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text("print('ok')\n", encoding="utf-8")
    job = _job(connector="livekit", with_secrets=True)
    output = tmp_path / "bundle"
    author_bundle_v2(
        source=source, job=job, authoring=_authoring(tmp_path), output=output
    )
    manifest = (output / "manifest.json").read_text(encoding="utf-8")
    assert "livekit-key" not in manifest
    assert "target_provider" in manifest


def test_environment_backed_vapi_lifecycle_is_sealed_into_bundle_metadata(
    tmp_path: Path,
) -> None:
    source = tmp_path / "vapi-source"
    source.mkdir()
    (source / "agent.py").write_text(
        "from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8"
    )
    (source / "requirements.txt").write_text("fastapi==0.116.1\n", encoding="utf-8")
    (source / "alk.yaml").write_text(
        """
schema_version: "1"
provider:
  type: vapi
  scope: world
  process: agent
  public_capability: target_http
  event_path: /provider/events
  tool_path: /provider/tools
  required_secrets: [VAPI_API_KEY]
  provision: {command: [python, provider_target.py, provision]}
  destroy: {command: [python, provider_target.py, destroy]}
""",
        encoding="utf-8",
    )
    (source / "provider_target.py").write_text("pass\n", encoding="utf-8")
    job = HarnessJob.model_validate(
        {
            "job_id": "job-vapi-v2",
            "run_id": "run-vapi-v2",
            "execution": "hosted",
            "source": {"kind": "archive", "archive_artifact_id": "source-1"},
            "agent": {
                "connector": "vapi",
                "mode": "environment_backed",
                "config": {"lifecycle_manifest": "alk.yaml"},
                "secret_refs": {
                    "VAPI_API_KEY": {
                        "manager": "platform-vault",
                        "key": "vapi-key",
                        "purpose": "target_provider",
                    }
                },
            },
            "scenario_count": 1,
            "runtime": {
                "isolation": "dedicated_vm",
                "cpu_units": 2,
                "memory_mb": 4096,
                "parallelism": 1,
            },
        }
    )
    output = tmp_path / "vapi-bundle"
    authoring = _authoring(tmp_path)
    with sqlite3.connect(authoring / "world.sqlite") as database:
        database.execute("CREATE TABLE preferences (id TEXT PRIMARY KEY, value TEXT)")

    bundle = author_bundle_v2(
        source=source,
        job=job,
        authoring=authoring,
        output=output,
    )

    lifecycle = bundle.metadata["provider_lifecycle"]
    assert lifecycle["type"] == "vapi"
    assert lifecycle["required_secrets"] == ["VAPI_API_KEY"]
    assert lifecycle["public_capability"] == "target_http"
    preflight_bundle(
        output,
        bundle,
        parallelism=1,
        secret_refs={"VAPI_API_KEY": "target_provider"},
    )


def test_vapi_provider_import_is_sealed_with_detected_http_capability(
    tmp_path: Path,
) -> None:
    source = tmp_path / "vapi-import-source"
    source.mkdir()
    (source / "agent.py").write_text(
        "from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8"
    )
    (source / "requirements.txt").write_text("fastapi==0.116.1\n", encoding="utf-8")
    job = HarnessJob.model_validate(
        {
            "job_id": "job-vapi-import",
            "run_id": "run-vapi-import",
            "execution": "hosted",
            "source": {"kind": "archive", "archive_artifact_id": "source-1"},
            "agent": {
                "connector": "vapi",
                "mode": "provider_import",
                "config": {"assistant_id": "source-assistant"},
                "secret_refs": {
                    "VAPI_API_KEY": {
                        "manager": "platform-vault",
                        "key": "vapi-key",
                        "purpose": "target_provider",
                    }
                },
            },
            "scenario_count": 1,
            "runtime": {
                "isolation": "dedicated_vm",
                "cpu_units": 2,
                "memory_mb": 4096,
                "parallelism": 1,
            },
        }
    )
    output = tmp_path / "vapi-import-bundle"

    bundle = author_bundle_v2(
        source=source,
        job=job,
        authoring=_authoring(tmp_path),
        output=output,
    )

    imported = bundle.metadata["provider_import"]
    assert imported["type"] == "vapi"
    assert imported["source_target_id"] == "source-assistant"
    assert imported["public_capability"] == "target_http"
    preflight_bundle(
        output,
        bundle,
        parallelism=1,
        secret_refs={"VAPI_API_KEY": "target_provider"},
    )


def test_bundle_limits_authoring_scenarios_to_requested_count(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text("print('ok')\n", encoding="utf-8")
    authoring = _authoring(tmp_path)
    second = authoring / "scenarios" / "two"
    (second / "checks").mkdir(parents=True)
    (second / "scenario.json").write_text(
        json.dumps({"name": "two", "instruction": "Test two", "sub_goals": ["works"]}),
        encoding="utf-8",
    )
    (second / "setup.py").write_text(
        "def setup(world):\n    return None\n", encoding="utf-8"
    )
    (second / "ready.py").write_text(
        "def ready(world):\n    return None\n", encoding="utf-8"
    )
    (second / "checks" / "works.py").write_text(
        "def check(world, calls):\n    return None\n", encoding="utf-8"
    )

    output = tmp_path / "bundle"
    author_bundle_v2(
        source=source,
        job=_job(connector="http", scenario_count=1),
        authoring=authoring,
        output=output,
    )
    assert [path.name for path in (output / "scenarios").iterdir()] == ["one"]


def test_reviewed_source_pin_is_hashed_into_bundle_and_reseal(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text("print('ok')\n", encoding="utf-8")
    authoring = _authoring(tmp_path)
    output = authoring / "environment-bundle"
    job = _job(connector="http")
    snapshot = authoring / "reviewed-source.json"
    results = []
    for character in ("a", "b"):
        pin = {
            "id": "source_snapshot_" + character * 16,
            "digest": "sha256:" + character * 64,
            "schema_digest": "sha256:" + "c" * 64,
        }
        snapshot.write_text(json.dumps(pin))
        bundle = author_bundle_v2(source=source, job=job, authoring=authoring, output=output)
        assert load_bundle_v2(output).metadata["reviewed_source"] == pin
        assert json.loads((output / snapshot.name).read_bytes()) == pin
        assert any(item.path == snapshot.name for item in bundle.files)
        results.append((bundle.digest, sealed_from(authoring)))

    assert all(left != right for left, right in zip(*results, strict=True))
    snapshot.unlink()
    with pytest.raises(BundleAuthorError, match="source_snapshot_changed"):
        reseal_scenarios(authoring)


def test_bundle_preserves_sqlite_scalar_types_and_boolean_values(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text("print('ok')\n", encoding="utf-8")
    authoring = _authoring(tmp_path)
    database = sqlite3.connect(authoring / "world.sqlite")
    try:
        database.execute(
            "CREATE TABLE payment_methods ("
            "id TEXT PRIMARY KEY, is_valid BOOLEAN, is_expired BOOLEAN, "
            "attempts INTEGER, score REAL)"
        )
        database.execute(
            "INSERT INTO payment_methods VALUES (?, ?, ?, ?, ?)",
            ("pm-1", True, False, 3, 0.75),
        )
        database.commit()
    finally:
        database.close()

    output = tmp_path / "bundle"
    author_bundle_v2(
        source=source,
        job=_job(connector="http"),
        authoring=authoring,
        output=output,
    )
    seed_sql = (output / "seed" / "world.sql").read_text(encoding="utf-8")
    assert (
        'CREATE TABLE IF NOT EXISTS "payment_methods" '
        '("id" text PRIMARY KEY, "is_valid" boolean, "is_expired" boolean, '
        '"attempts" bigint, "score" double precision);' in seed_sql
    )
    assert (
        'INSERT INTO "payment_methods" '
        '("id", "is_valid", "is_expired", "attempts", "score") '
        "VALUES ('pm-1', TRUE, FALSE, 3, 0.75);" in seed_sql
    )


def test_bundle_uses_contract_boolean_type_when_sqlite_erases_it(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text("print('ok')\n", encoding="utf-8")
    authoring = _authoring(tmp_path)
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "modality": "voice",
                "data_schema": {
                    "otp_codes": {
                        "phone": "TEXT PRIMARY KEY",
                        "issued_at": "TIMESTAMPTZ NOT NULL DEFAULT now()",
                        "attempts_left": "INT NOT NULL DEFAULT 3",
                        "verified": "BOOLEAN NOT NULL DEFAULT FALSE",
                    },
                    "market_config": {
                        "market": "TEXT PRIMARY KEY",
                        "available_products": "TEXT[] NOT NULL DEFAULT '{}'",
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    database = sqlite3.connect(authoring / "world.sqlite")
    try:
        # This is how SQLite reports booleans from generated authoring worlds.
        database.execute(
            "CREATE TABLE otp_codes ("
            "phone TEXT PRIMARY KEY, issued_at TEXT, "
            "attempts_left INTEGER NOT NULL DEFAULT 3, "
            "verified INTEGER NOT NULL DEFAULT 0)"
        )
        database.execute(
            "INSERT INTO otp_codes VALUES (?, ?, ?, ?)",
            ("+14155550101", "2026-09-04T12:00:00Z", 3, 0),
        )
        database.execute(
            "CREATE TABLE market_config ("
            "market TEXT PRIMARY KEY, available_products TEXT NOT NULL DEFAULT '[]')"
        )
        database.execute(
            "INSERT INTO market_config VALUES (?, ?)",
            ("US-SF", '["uberx", "comfort"]'),
        )
        database.commit()
    finally:
        database.close()

    compiled_world = _sqlite_sql(
        authoring / "world.sqlite",
        contract_declarations=_contract_column_declarations(
            json.loads((authoring / "contract.json").read_text(encoding="utf-8"))
        ),
    )
    assert "\"available_products\" text[] NOT NULL DEFAULT '{}'" in compiled_world
    assert "VALUES ('US-SF', '{\"uberx\",\"comfort\"}');" in compiled_world

    output = tmp_path / "bundle"
    author_bundle_v2(
        source=source,
        job=_job(connector="http"),
        authoring=authoring,
        output=output,
    )

    seed_sql = (output / "seed" / "world.sql").read_text(encoding="utf-8")
    assert '"issued_at" timestamptz DEFAULT now()' in seed_sql
    assert '"attempts_left" bigint NOT NULL DEFAULT 3' in seed_sql
    assert '"verified" boolean NOT NULL DEFAULT FALSE' in seed_sql
    assert "'2026-09-04T12:00:00Z', 3, FALSE);" in seed_sql


def test_bundle_uses_widest_numeric_type_from_language_union(tmp_path: Path) -> None:
    authoring = _authoring(tmp_path)
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "modality": "chat",
                "data_schema": {"feedback": {"score": "int | float"}},
            }
        ),
        encoding="utf-8",
    )
    database = sqlite3.connect(authoring / "world.sqlite")
    try:
        database.execute("CREATE TABLE feedback (score INTEGER)")
        database.execute("INSERT INTO feedback VALUES (?)", (5.0,))
        database.commit()
    finally:
        database.close()

    compiled_world = _sqlite_sql(
        authoring / "world.sqlite",
        contract_declarations=_contract_column_declarations(
            json.loads((authoring / "contract.json").read_text(encoding="utf-8"))
        ),
    )

    assert '"score" double precision' in compiled_world


@pytest.mark.parametrize(
    ("declaration", "expected"),
    [
        ("bool, whether the rider is on the block list", "boolean"),
        ("number of items in the cart list", "double precision"),
    ],
)
def test_contract_scalar_type_ignores_container_words_in_prose(
    declaration: str, expected: str
) -> None:
    assert _contract_sql_type(declaration) == expected


def test_bundle_preserves_container_shape_from_descriptive_contract(
    tmp_path: Path,
) -> None:
    authoring = _authoring(tmp_path)
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "modality": "chat",
                "data_schema": {
                    "clients": {
                        "holdings": (
                            "list of dicts with ticker (str), qty (int), "
                            "cost_basis (float)"
                        )
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    database = sqlite3.connect(authoring / "world.sqlite")
    try:
        database.execute("CREATE TABLE clients (holdings TEXT)")
        database.execute(
            "INSERT INTO clients VALUES (?)",
            ('[{"ticker":"NVDA","qty":2,"cost_basis":100.5}]',),
        )
        database.commit()
    finally:
        database.close()

    compiled_world = _sqlite_sql(
        authoring / "world.sqlite",
        contract_declarations=_contract_column_declarations(
            json.loads((authoring / "contract.json").read_text(encoding="utf-8"))
        ),
    )

    assert '"holdings" jsonb' in compiled_world
    assert '"cost_basis": 100.5' in compiled_world
    assert '"ticker": "NVDA"' in compiled_world


def test_bundle_maps_structured_dict_and_list_data_schema_to_jsonb(
    tmp_path: Path,
) -> None:
    authoring = _authoring(tmp_path)
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "modality": "chat",
                "data_schema": {
                    "phones": {
                        "product_id": "string",
                        "selling_price": "integer",
                        "offers": {
                            "auto_coupon": "integer",
                            "bank_offers": "array[object]",
                            "flipkart_pay_later": "boolean",
                        },
                        "insights": {
                            "rating": "number",
                            "pros": "array[string]",
                        },
                        "tags": ["string"],
                        "display_name": {"type": "string", "nullable": False},
                        "in_stock": {"type": "boolean"},
                        "status": ["open", "closed"],
                    },
                    "tickets_empty": {
                        "id": "string",
                        "status": ["open", "closed"],
                        "labels": ["string"],
                        "metadata": {"priority": "integer"},
                    },
                    "tickets_null": {
                        "id": "string",
                        "status": ["open", "closed"],
                        "labels": ["string"],
                        "metadata": {"priority": "integer"},
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    offers_json = json.dumps(
        {"auto_coupon": 500, "bank_offers": [], "flipkart_pay_later": True}
    )
    insights_json = json.dumps({"rating": 4.4, "pros": ["battery"]})
    tags_json = json.dumps(["5g", "featured"])
    database = sqlite3.connect(authoring / "world.sqlite")
    try:
        database.execute(
            "CREATE TABLE phones ("
            "product_id TEXT PRIMARY KEY NOT NULL, "
            "selling_price INTEGER NOT NULL, "
            "offers JSON NOT NULL, "
            "insights JSON NOT NULL, "
            "tags JSON NOT NULL, "
            "display_name TEXT NOT NULL, "
            "in_stock INTEGER NOT NULL, "
            "status TEXT NOT NULL)"
        )
        database.execute(
            "INSERT INTO phones VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "MOTO01",
                22999,
                offers_json,
                insights_json,
                tags_json,
                "Alice",
                1,
                "open",
            ),
        )
        database.execute(
            "CREATE TABLE tickets_empty ("
            "id TEXT PRIMARY KEY NOT NULL, "
            "status TEXT, "
            "labels JSON, "
            "metadata TEXT)"
        )
        database.execute(
            "CREATE TABLE tickets_null ("
            "id TEXT PRIMARY KEY NOT NULL, "
            "status TEXT, "
            "labels JSON, "
            "metadata TEXT)"
        )
        database.execute(
            "INSERT INTO tickets_null VALUES (?, ?, ?, ?)",
            ("T1", None, None, None),
        )
        database.commit()
    finally:
        database.close()

    contract = json.loads((authoring / "contract.json").read_text(encoding="utf-8"))
    compiled_world = _sqlite_sql(
        authoring / "world.sqlite",
        contract_declarations=_contract_column_declarations(contract),
    )

    assert '"selling_price" bigint NOT NULL' in compiled_world
    assert '"offers" jsonb NOT NULL' in compiled_world
    assert '"insights" jsonb NOT NULL' in compiled_world
    assert '"tags" jsonb NOT NULL' in compiled_world
    assert '"display_name" text NOT NULL' in compiled_world
    assert '"in_stock" boolean NOT NULL' in compiled_world
    assert '"status" text NOT NULL' in compiled_world
    # Rows must emit structured JSON values directly (not double-encoded strings)
    # and scalar descriptor / enum columns must keep their scalar SQL values.
    assert (
        '\'{"auto_coupon": 500, "bank_offers": [], "flipkart_pay_later": true}\''
        in compiled_world
    )
    assert '\'{"pros": ["battery"], "rating": 4.4}\'' in compiled_world
    assert '\'["5g", "featured"]\'' in compiled_world
    assert "'Alice', TRUE, 'open');" in compiled_world
    # Empty and all-NULL tables: list declarations on TEXT stay text (enum values),
    # while JSON-declared list columns and nested dict schemas compile to jsonb.
    assert (
        'CREATE TABLE IF NOT EXISTS "tickets_empty" '
        '("id" text PRIMARY KEY, "status" text, "labels" jsonb, "metadata" jsonb);'
        in compiled_world
    )
    assert (
        'CREATE TABLE IF NOT EXISTS "tickets_null" '
        '("id" text PRIMARY KEY, "status" text, "labels" jsonb, "metadata" jsonb);'
        in compiled_world
    )


def test_sqlite_value_rejects_invalid_json_with_bundle_author_error() -> None:
    from fi.alk.harness.bundle_author_v2 import _sqlite_value

    with pytest.raises(
        BundleAuthorError, match="sqlite_json_value_invalid.*phones.offers"
    ):
        _sqlite_value("not-json", "jsonb", column_ref="phones.offers")


def test_adopted_source_schema_applies_defaults_for_authored_nulls(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    (source / "db").mkdir(parents=True)
    (source / "agent.py").write_text("print('ok')\n", encoding="utf-8")
    (source / "db" / "schema.sql").write_text(
        "CREATE TABLE call_attempts ("
        "call_id TEXT PRIMARY KEY, "
        "room_name TEXT NOT NULL DEFAULT '', "
        "recording_url TEXT NOT NULL DEFAULT '', "
        "updated_at TIMESTAMPTZ NOT NULL DEFAULT now(), "
        "optional_note TEXT);\n",
        encoding="utf-8",
    )
    authoring = _authoring(tmp_path)
    database = sqlite3.connect(authoring / "world.sqlite")
    try:
        database.execute(
            "CREATE TABLE call_attempts ("
            "call_id TEXT PRIMARY KEY, room_name TEXT, recording_url TEXT, "
            "updated_at TEXT, optional_note TEXT)"
        )
        database.execute(
            "INSERT INTO call_attempts VALUES (?, ?, ?, ?, ?)",
            ("call-1", None, None, None, None),
        )
        database.commit()
    finally:
        database.close()

    output = tmp_path / "bundle"
    author_bundle_v2(
        source=source,
        job=_job(connector="http"),
        authoring=authoring,
        output=output,
    )

    seed_sql = (output / "seed" / "world.sql").read_text(encoding="utf-8")
    assert 'INSERT INTO "call_attempts" ("call_id")' in seed_sql
    assert '"room_name", "recording_url", "updated_at", "optional_note"' not in seed_sql


def test_generic_pipeline_packages_source_schema_and_world_separately(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    (source / "db").mkdir(parents=True)
    (source / "agent.py").write_text("print('ok')\n", encoding="utf-8")
    (source / "db" / "schema.sql").write_text(
        "CREATE TABLE users (id TEXT PRIMARY KEY, tags TEXT[] NOT NULL);\n",
        encoding="utf-8",
    )
    authoring = _authoring(tmp_path)
    (authoring / "runtime-validation.json").write_text(
        '{"status":"certified"}\n', encoding="utf-8"
    )
    database = sqlite3.connect(authoring / "world.sqlite")
    try:
        database.execute("CREATE TABLE users (id TEXT, tags TEXT)")
        database.execute(
            "INSERT INTO users VALUES (?, ?)",
            ("user-1", '["priority"]'),
        )
        database.commit()
    finally:
        database.close()

    output = tmp_path / "bundle"
    manifest = author_bundle_v2(
        source=source,
        job=_job(connector="http", metadata={"generic_harness_v1": True}),
        authoring=authoring,
        output=output,
    )

    store = manifest.seed.stores[0]
    assert store.migrations == ["seed/source-schema.sql"]
    assert store.seed_files == ["seed/world.sqlite"]
    assert manifest.metadata["generic_harness"] == "v1"
    assert (tmp_path / "runtime-validation.json").read_text(encoding="utf-8") == (
        '{"status":"certified"}\n'
    )
    schema = (output / "seed" / "source-schema.sql").read_text(encoding="utf-8")
    assert "CREATE TABLE users" in schema
    assert "user-1" not in schema
    with sqlite3.connect(output / "seed" / "world.sqlite") as copied:
        assert copied.execute("SELECT tags FROM users").fetchone() == ('["priority"]',)
    preflight_bundle(output, manifest, parallelism=1, secret_refs={})


def test_documented_readme_schema_is_adopted_without_setup_or_fixture_sql(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "README.md").write_text(
        """# Local setup

```sql
CREATE DATABASE ticketsdb;
\\c ticketsdb
CREATE TABLE tickets (
    id SERIAL PRIMARY KEY,
    title TEXT NOT NULL,
    marker TEXT DEFAULT '--',
    description TEXT
);
INSERT INTO tickets (title, description) VALUES ('Broken login', 'Fixture');
```

```sql
CREATE TABLE tickets (id BIGINT PRIMARY KEY, embedding vector(768));
```
""",
        encoding="utf-8",
    )

    artifacts = _source_schema_artifacts(source)

    assert len(artifacts) == 1
    assert artifacts[0].relative_path == "README.md#sql-1"
    assert "CREATE TABLE tickets" in artifacts[0].sql
    assert "title TEXT NOT NULL" in artifacts[0].sql
    assert "marker TEXT DEFAULT '--'" in artifacts[0].sql
    assert "description TEXT" in artifacts[0].sql
    assert "CREATE DATABASE" not in artifacts[0].sql
    assert "INSERT INTO" not in artifacts[0].sql
    assert "embedding" not in artifacts[0].sql


def test_documented_readme_schema_keeps_dependencies_across_sql_fences(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "README.md").write_text(
        """# Local setup

```sql
CREATE EXTENSION IF NOT EXISTS pgcrypto;
CREATE TYPE ride_status AS ENUM ('requested', 'accepted');
CREATE SEQUENCE ride_number_seq;
CREATE TABLE rides (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    status ride_status NOT NULL,
    ride_number BIGINT DEFAULT nextval('ride_number_seq')
);
```

```postgresql
CREATE TABLE riders (id UUID PRIMARY KEY);
ALTER TABLE rides ADD COLUMN rider_id UUID REFERENCES riders(id);
CREATE INDEX rides_rider_id_idx ON rides (rider_id);
INSERT INTO riders VALUES (gen_random_uuid());
```
""",
        encoding="utf-8",
    )

    artifacts = _source_schema_artifacts(source)

    assert [artifact.relative_path for artifact in artifacts] == [
        "README.md#sql-1",
        "README.md#sql-2",
    ]
    sql = "\n".join(artifact.sql for artifact in artifacts)
    assert "CREATE EXTENSION" in sql
    assert "CREATE TYPE ride_status" in sql
    assert "CREATE SEQUENCE ride_number_seq" in sql
    assert "CREATE TABLE rides" in sql
    assert "CREATE TABLE riders" in sql
    assert "ALTER TABLE rides" in sql
    assert "CREATE INDEX rides_rider_id_idx" in sql
    assert "INSERT INTO" not in sql


def test_documented_readme_schema_skips_an_alternative_fence_not_later_tables(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "README.md").write_text(
        """```sql
CREATE TABLE items (id BIGINT PRIMARY KEY);
```

```sql
CREATE TABLE items (id UUID PRIMARY KEY);
ALTER TABLE items ADD COLUMN cloud_only TEXT;
```

```sql
CREATE TABLE audit_log (id BIGINT PRIMARY KEY);
```
""",
        encoding="utf-8",
    )

    artifacts = _source_schema_artifacts(source)

    sql = "\n".join(artifact.sql for artifact in artifacts)
    assert [artifact.relative_path for artifact in artifacts] == [
        "README.md#sql-1",
        "README.md#sql-3",
    ]
    assert "cloud_only" not in sql
    assert "CREATE TABLE audit_log" in sql


def test_docker_python_respects_project_requires_python(tmp_path: Path) -> None:
    (tmp_path / "Dockerfile").write_text(
        "FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim\n",
        encoding="utf-8",
    )
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='agent'\nversion='1'\nrequires-python='>=3.10,<3.13'\n",
        encoding="utf-8",
    )

    assert _docker_python(tmp_path) == "python3.12"


class _Python310Sys:
    """`sys` as a module's Python 3.10 gate sees it, so that branch runs on this interpreter."""

    version_info = (3, 10, 18, "final", 0)

    def __getattr__(self, name):
        return getattr(sys, name)


def test_on_the_python310_branch_docker_python_reads_the_bound_only_with_a_toml_reader(
    tmp_path: Path, monkeypatch
) -> None:
    """On 3.10 the project's requires-python is read through tomli when it is installed; without a TOML reader the
    pyproject is left unread and the default stands, rather than the bundle failing."""
    from fi.alk.harness import _toml, bundle_author_v2

    monkeypatch.setattr(bundle_author_v2, "sys", _Python310Sys())
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='agent'\nversion='1'\nrequires-python='>=3.10,<3.12'\n",
        encoding="utf-8",
    )
    if _toml.tomllib is not None:
        monkeypatch.setattr(bundle_author_v2, "tomllib", _toml.tomllib)
        assert _docker_python(tmp_path) == "python3.11"
    # What the module binds on 3.10 without tomli.
    monkeypatch.setattr(bundle_author_v2, "tomllib", None)
    assert _docker_python(tmp_path) == "python3.12"


@pytest.mark.parametrize("version", ["3.14", "3.14.2"])
@pytest.mark.parametrize("manifest", ["pyproject.toml", "requirements.txt", None])
def test_native_python_provisions_source_pin(tmp_path: Path, version: str, manifest: str | None) -> None:
    from fi.alk.harness.bundle_author_v2 import _plan_python

    (tmp_path / ".python-version").write_text(version + "\n")
    (tmp_path / "Dockerfile").write_text("FROM python:3.12\n")
    (tmp_path / "agent.py").write_text("print('hello')\n")
    if manifest:
        (tmp_path / manifest).write_text(
            "[project]\nname='agent'\nversion='1'\nrequires-python='>=3.11,<3.15'\n"
            if manifest == "pyproject.toml" else ""
        )
    process = _plan_python(
        tmp_path, name="agent", root=tmp_path, entry="agent.py", control=True,
        needs_secrets=False,
    )
    command = " ".join(process.build_commands[0])
    assert "uv " in command
    assert "--python" in command
    minor = ".".join(version.split(".")[:2])
    assert f"=={minor}.*" in command
    if manifest != "pyproject.toml":
        assert process.run_command == [".venv/bin/python", "agent.py"]


def test_uv_sync_repairs_only_a_stale_lock_in_the_build_copy(tmp_path: Path) -> None:
    (tmp_path / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    binary = tmp_path / "bin"
    binary.mkdir()
    calls = tmp_path / "calls"
    uv = binary / "uv"
    uv.write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "$*" >> "$UV_CALLS"\n'
        'case " $* " in\n'
        '  *" --locked "*) echo "The lockfile at uv.lock needs to be updated" >&2; exit 2;;\n'
        "  *) exit 0;;\n"
        "esac\n",
        encoding="utf-8",
    )
    uv.chmod(0o755)

    completed = subprocess.run(
        _uv_sync_build_command(
            tmp_path, "python3.12", extra_arguments=["--all-packages", "--extra", "cloud"]
        ),
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": f"{binary}:{os.environ['PATH']}",
            "UV_CALLS": str(calls),
        },
        check=False,
    )

    assert completed.returncode == 0
    attempts = calls.read_text(encoding="utf-8").splitlines()
    assert len(attempts) == 2
    assert "--locked" in attempts[0]
    assert "--locked" not in attempts[1]
    assert "--no-dev" in attempts[0]
    assert "--no-dev" in attempts[1]
    assert all("--all-packages --extra cloud" in attempt for attempt in attempts)


def test_uv_sync_does_not_reinterpret_other_install_failures(tmp_path: Path) -> None:
    (tmp_path / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    binary = tmp_path / "bin"
    binary.mkdir()
    calls = tmp_path / "calls"
    uv = binary / "uv"
    uv.write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "$*" >> "$UV_CALLS"\n'
        'echo "Could not connect to package registry" >&2\n'
        "exit 7\n",
        encoding="utf-8",
    )
    uv.chmod(0o755)

    completed = subprocess.run(
        _uv_sync_build_command(tmp_path, "python3.12"),
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": f"{binary}:{os.environ['PATH']}",
            "UV_CALLS": str(calls),
        },
        check=False,
    )

    assert completed.returncode == 7
    assert len(calls.read_text(encoding="utf-8").splitlines()) == 1


def test_uv_sync_falls_back_when_lockfile_is_missing_in_build_copy(
    tmp_path: Path,
) -> None:
    (tmp_path / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    binary = tmp_path / "bin"
    binary.mkdir()
    calls = tmp_path / "calls"
    uv = binary / "uv"
    uv.write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "$*" >> "$UV_CALLS"\n'
        'case " $* " in\n'
        '  *" --locked "*) echo "error: Unable to find lockfile at `uv.lock`, but `--locked` was provided." >&2; exit 2;;\n'
        "  *) exit 0;;\n"
        "esac\n",
        encoding="utf-8",
    )
    uv.chmod(0o755)

    completed = subprocess.run(
        _uv_sync_build_command(tmp_path, "python3.12", extra_arguments=["--extra", "cloud"]),
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": f"{binary}:{os.environ['PATH']}",
            "UV_CALLS": str(calls),
        },
        check=False,
    )

    assert completed.returncode == 0
    attempts = calls.read_text(encoding="utf-8").splitlines()
    assert len(attempts) == 2
    assert "--locked" in attempts[0]
    assert "--locked" not in attempts[1]
    assert all("--extra cloud" in attempt for attempt in attempts)


def test_discovered_python_component_supports_livekit_main_py_entrypoints(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.bundle_author_v2 import _discovered_python_component
    from fi.alk.harness.input_requests import (
        InputPolicy,
        InputType,
        question_id,
        use_input_policy,
    )

    livekit_worker = (
        "from livekit import agents\n"
        "from livekit.agents import AgentServer, AgentSession\n"
        "server = AgentServer()\n"
        "if __name__ == '__main__':\n"
        "    agents.cli.run_app(server)\n"
    )

    # Single LiveKit entrypoint named main.py (no agent.py).
    single = tmp_path / "single"
    single.mkdir()
    (single / "pyproject.toml").write_text('[project]\nname = "lk"\n', encoding="utf-8")
    (single / "main.py").write_text(livekit_worker, encoding="utf-8")
    (single / "helper.py").write_text("x = 1\n", encoding="utf-8")
    assert _discovered_python_component(single, livekit=True) == (single, "main.py")
    # Non-LiveKit discovery still requires agent.py.
    with pytest.raises(BundleAuthorError, match="component_ambiguous"):
        _discovered_python_component(single, livekit=False)

    # Multiple LiveKit entrypoints where one is canonical main.py (e.g. main.py + pipeline_agent.py).
    pair = tmp_path / "pair"
    sub = pair / "voice_agents" / "livekit_gemini_agents"
    sub.mkdir(parents=True)
    (sub / "pyproject.toml").write_text('[project]\nname = "lk-gemini"\n', encoding="utf-8")
    (sub / "main.py").write_text(livekit_worker, encoding="utf-8")
    (sub / "pipeline_agent.py").write_text(livekit_worker, encoding="utf-8")
    assert _discovered_python_component(pair, search=sub, livekit=True) == (sub, "main.py")

    # Explicit user entrypoint choice still overrides canonical main.py.
    qid = question_id(InputType.CHOOSE_ENTRYPOINT, "entrypoint")
    policy = InputPolicy(enabled=True, answered={qid: {"value": "pipeline_agent.py"}})
    with use_input_policy(policy):
        assert _discovered_python_component(pair, search=sub, livekit=True) == (
            sub,
            "pipeline_agent.py",
        )

    # Two non-main.py LiveKit workers remain ambiguous.
    ambig = tmp_path / "ambig"
    ambig.mkdir()
    (ambig / "worker_a.py").write_text(livekit_worker, encoding="utf-8")
    (ambig / "worker_b.py").write_text(livekit_worker, encoding="utf-8")
    with pytest.raises(BundleAuthorError, match="component_ambiguous"):
        _discovered_python_component(ambig, livekit=True)

    # A real CLI runner (worker.py calling cli.run_app(...)) strictly outranks a main.py helper
    # that only constructs AgentServer or merely references cli.run_app without calling it.
    tiered = tmp_path / "tiered"
    tiered.mkdir()
    (tiered / "main.py").write_text(
        "from livekit import agents\n"
        "from livekit.agents import AgentServer\n"
        "server = AgentServer()\n"
        "runner_ref = agents.cli.run_app\n",
        encoding="utf-8",
    )
    (tiered / "worker.py").write_text(livekit_worker, encoding="utf-8")
    assert _discovered_python_component(tiered, livekit=True) == (tiered, "worker.py")


@pytest.mark.parametrize(
    ("pyproject_body", "stderr_lines", "expected_suffix"),
    [
        (
            '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = ">=3.10,<3.14"\n'
            '[build-system]\nrequires = ["setuptools"]\nbuild-backend = "setuptools.build_meta"\n',
            (
                "hint: While the active Python version is 3.12, the resolution",
                "  failed for other Python versions supported by your project.",
            ),
            " -e .",
        ),
        (
            '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = ">=3.10,<3.14"\n'
            '[tool.uv]\npackage = false\n',
            (
                "hint: `requires-python` (>=3.10) includes Python versions that are",
                "  not supported by your dependencies.",
            ),
            "",
        ),
        (
            '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = ">=3.10,<3.14"\n',
            (
                "hint: While the active Python version is 3.12, the resolution",
                "  failed for other Python versions supported by your project.",
            ),
            "",
        ),
        (
            '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = ">=3.10,<3.14"\n'
            '[dependency-groups]\nruntime = ["httpx"]\ndev = ["pytest"]\n'
            '[tool.uv]\ndefault-groups = ["runtime", "dev"]\n',
            (
                "hint: While the active Python version is 3.12, the resolution",
                "  failed for other Python versions supported by your project.",
            ),
            " --group runtime",
        ),
        (
            '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = ">=3.10,<3.14"\n'
            '[dependency-groups]\nruntime = ["httpx"]\nops = ["rich"]\ndev = ["pytest"]\n'
            '[tool.uv]\ndefault-groups = "all"\n',
            (
                "hint: While the active Python version is 3.12, the resolution",
                "  failed for other Python versions supported by your project.",
            ),
            " --group runtime --group ops",
        ),
    ],
    ids=[
        "package_with_build_system_wrapped_first_hint",
        "uv_package_false_wrapped_second_hint",
        "no_build_system",
        "default_groups_list_skips_dev",
        "default_groups_all_skips_dev",
    ],
)
def test_unlocked_uv_sync_falls_back_to_selected_interpreter_on_other_python_split(
    tmp_path: Path,
    pyproject_body: str,
    stderr_lines: tuple[str, ...],
    expected_suffix: str,
) -> None:
    (tmp_path / "pyproject.toml").write_text(pyproject_body, encoding="utf-8")
    binary = tmp_path / "bin"
    binary.mkdir()
    calls = tmp_path / "calls"
    uv = binary / "uv"
    stderr_cmds = "\n".join(f"  echo {shlex.quote(line)} >&2" for line in stderr_lines)
    uv.write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "$*" >> "$UV_CALLS"\n'
        'if [ "$1" = "sync" ]; then\n'
        f"{stderr_cmds}\n"
        "  exit 1\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    uv.chmod(0o755)

    completed = subprocess.run(
        _uv_sync_build_command(
            tmp_path, "python3.12", extra_arguments=["--extra", "cloud"]
        ),
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": f"{binary}:{os.environ['PATH']}",
            "UV_CALLS": str(calls),
        },
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    attempts = calls.read_text(encoding="utf-8").splitlines()
    assert attempts[0] == "sync --no-cache --python python3.12 --no-dev --extra cloud"
    assert attempts[1] == "venv --allow-existing --python python3.12 .venv"
    expected_pip = (
        "pip install --no-cache --python .venv/bin/python -r pyproject.toml --extra cloud"
        + expected_suffix
    )
    assert attempts[2] == expected_pip
    assert len(attempts) == 3


def test_unlocked_uv_sync_keeps_other_failures(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    binary = tmp_path / "bin"
    binary.mkdir()
    calls = tmp_path / "calls"
    uv = binary / "uv"
    uv.write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "$*" >> "$UV_CALLS"\n'
        'echo "Could not connect to package registry" >&2\n'
        "exit 7\n",
        encoding="utf-8",
    )
    uv.chmod(0o755)

    completed = subprocess.run(
        _uv_sync_build_command(tmp_path, "python3.12"),
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": f"{binary}:{os.environ['PATH']}",
            "UV_CALLS": str(calls),
        },
        check=False,
    )

    assert completed.returncode == 7
    assert len(calls.read_text(encoding="utf-8").splitlines()) == 1


def test_unlocked_uv_sync_fallback_propagates_pip_install_failure(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = ">=3.10"\n',
        encoding="utf-8",
    )
    binary = tmp_path / "bin"
    binary.mkdir()
    calls = tmp_path / "calls"
    uv = binary / "uv"
    uv.write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "$*" >> "$UV_CALLS"\n'
        'if [ "$1" = "sync" ]; then\n'
        '  echo "hint: requires-python includes Python versions that are not supported by your dependencies." >&2\n'
        "  exit 1\n"
        "fi\n"
        'if [ "$1" = "pip" ]; then\n'
        '  echo "pip install failed for selected interpreter" >&2\n'
        "  exit 5\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    uv.chmod(0o755)

    completed = subprocess.run(
        _uv_sync_build_command(tmp_path, "python3.12"),
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": f"{binary}:{os.environ['PATH']}",
            "UV_CALLS": str(calls),
        },
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 5
    assert "includes Python versions that are not supported by your dependencies" in completed.stderr
    assert "pip install failed for selected interpreter" in completed.stderr
    attempts = calls.read_text(encoding="utf-8").splitlines()
    assert len(attempts) == 3
    assert attempts[0].startswith("sync ")
    assert attempts[1].startswith("venv ")
    assert attempts[2].startswith("pip install ")


def test_unlocked_uv_sync_handles_non_table_tool_key(tmp_path: Path) -> None:
    from fi.alk.harness.generated_runtime import _python_language_version

    (tmp_path / "pyproject.toml").write_text(
        'tool = "x"\n[project]\nname = "demo"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    command = _uv_sync_build_command(tmp_path, "python3.12")
    assert command[:2] == ["sh", "-c"]
    assert command[4:] == ["uv", "sync", "--no-cache", "--python", "python3.12", "--no-dev"]
    assert _python_language_version(tmp_path, "3.12", interpreter_selector=True) == "==3.12.*"


@pytest.mark.parametrize(
    ("pyproject_body", "extra_arguments"),
    [
        (
            '[project]\nname = "ws"\nversion = "0.1.0"\n[tool.uv.workspace]\nmembers = ["apps/*"]\n',
            ["--all-packages"],
        ),
        (
            '[project]\nname = "app"\nversion = "0.1.0"\n',
            ["--package", "app"],
        ),
        (
            '[project]\nname = "app"\nversion = "0.1.0"\n',
            ["--package=app"],
        ),
    ],
    ids=["workspace_root", "package_flag", "package_equals_flag"],
)
def test_uv_workspace_and_package_sync_keep_plain_sync(
    tmp_path: Path, pyproject_body: str, extra_arguments: list[str]
) -> None:
    (tmp_path / "pyproject.toml").write_text(pyproject_body, encoding="utf-8")
    command = _uv_sync_build_command(
        tmp_path, "python3.12", extra_arguments=extra_arguments
    )
    assert command == [
        "uv",
        "sync",
        "--no-cache",
        "--python",
        "python3.12",
        "--no-dev",
        *extra_arguments,
    ]


@pytest.mark.parametrize(
    ("declared", "python_version_file", "requires", "uv_environments", "expected_selector"),
    [
        ("3.10", None, ">=3.10,<3.14", None, "<3.14,==3.12.*,>=3.10"),
        ("3.10.12", None, ">=3.10,<3.14", None, "<3.14,==3.12.*,>=3.10"),
        ("", "3.10", ">=3.10,<3.14", None, "<3.14,==3.12.*,>=3.10"),
        ("3.15", None, ">=3.10", None, "==3.12.*,>=3.10"),
        (
            "3.10",
            None,
            ">=3.10,<3.14",
            ["python_version >= '3.13'"],
            "<3.14,==3.13.*,>=3.10",
        ),
    ],
    ids=[
        "minor_310",
        "patch_310",
        "dot_python_version_310",
        "unshipped_315_with_broad_floor",
        "uv_environments_excludes_312",
    ],
)
def test_native_python_never_requests_unprovisioned_minor(
    tmp_path: Path,
    declared: str,
    python_version_file: str | None,
    requires: str,
    uv_environments: list[str] | None,
    expected_selector: str,
) -> None:
    from fi.alk.harness.bundle_author_v2 import _plan_python
    from fi.alk.harness.generated_runtime import _python_language_version

    (tmp_path / "agent.py").write_text("print('hi')\n", encoding="utf-8")
    pyproject = f'[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = "{requires}"\n'
    if uv_environments is not None:
        pyproject += f"[tool.uv]\nenvironments = {json.dumps(uv_environments)}\n"
    (tmp_path / "pyproject.toml").write_text(pyproject, encoding="utf-8")
    if python_version_file is not None:
        (tmp_path / ".python-version").write_text(python_version_file + "\n", encoding="utf-8")

    process = _plan_python(
        tmp_path,
        name="agent",
        root=tmp_path,
        entry="agent.py",
        control=True,
        needs_secrets=False,
        version=declared,
    )
    build_cmd = process.build_commands[0]
    py_idx = build_cmd.index("--python")
    assert build_cmd[py_idx + 1] == expected_selector

    # Docker image-tag path (interpreter_selector=False) remains unchanged when environments admit 3.10.
    if uv_environments is None and requires.startswith(">=3.10"):
        assert _python_language_version(tmp_path, "3.10") == "3.10"


@pytest.mark.parametrize(
    ("declared", "requires", "expect_source_refusal"),
    [
        ("3.10", ">=3.10,<3.11", True),
        ("3.15", "==3.15.*", True),
        ("3.12", "==3.15.*", True),
        ("3.15.3", "==3.15.*", True),
        ("3.10", ">=3.11", False),
        ("3.12", ">=3.13", False),
    ],
    ids=[
        "only_310_allowed",
        "unshipped_315",
        "native_312_with_unshipped_315_requires",
        "exact_patch_315",
        "unshipped_310_below_311_floor",
        "native_312_below_313_floor",
    ],
)
def test_native_python_refuses_unprovisioned_only_projects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    declared: str,
    requires: str,
    expect_source_refusal: bool,
) -> None:
    """Bug #36: hosted projects whose requires-python admits no preinstalled native Python refuse
    cleanly at plan time instead of emitting ==3.15.* or contradictory ==3.12.*,==3.15.* to uv sync."""
    from fi.alk.harness.bundle_author_v2 import _plan_python
    from fi.alk.harness.failure_reasons import ReasonCode
    from fi.alk.harness.generated_runtime import _python_language_version

    monkeypatch.setenv("ALK_HOSTED_EXECUTION", "1")
    (tmp_path / "agent.py").write_text("print('hi')\n", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(
        f'[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = "{requires}"\n',
        encoding="utf-8",
    )
    with pytest.raises(BundleAuthorError) as exc_info:
        _plan_python(
            tmp_path,
            name="agent",
            root=tmp_path,
            entry="agent.py",
            control=True,
            needs_secrets=False,
            version=declared,
        )
    if expect_source_refusal:
        assert exc_info.value.reason is not None
        assert exc_info.value.reason.code is ReasonCode.PYTHON_VERSION_UNSUPPORTED
    else:
        assert exc_info.value.reason is None
    if declared == "3.10":
        # Docker image-tag path (interpreter_selector=False) still accepts 3.10.
        assert _python_language_version(tmp_path, "3.10") == "3.10"


@pytest.mark.parametrize(
    ("dockerfile_text", "pyproject_text", "expected_python"),
    [
        (
            "FROM python:3.10-slim\n",
            '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = ">=3.10"\n',
            "python3.12",
        ),
        (
            "FROM python:3.10-slim\n",
            '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = ">=3.10"\n'
            '[tool.uv]\nenvironments = ["python_version >= \'3.13\'"]\n',
            "python3.13",
        ),
        (
            "FROM python:3.10-slim\n",
            None,
            "python3.12",
        ),
    ],
    ids=[
        "dockerfile_310_admits_312",
        "dockerfile_310_uv_environments_313",
        "dockerfile_310_without_pyproject",
    ],
)
def test_native_plan_without_declared_version_substitutes_unprovisioned_dockerfile_minor(
    tmp_path: Path,
    dockerfile_text: str,
    pyproject_text: str | None,
    expected_python: str,
) -> None:
    from fi.alk.harness.bundle_author_v2 import _plan_python

    (tmp_path / "agent.py").write_text("print('hi')\n", encoding="utf-8")
    (tmp_path / "Dockerfile").write_text(dockerfile_text, encoding="utf-8")
    if pyproject_text is not None:
        (tmp_path / "pyproject.toml").write_text(pyproject_text, encoding="utf-8")

    assert _docker_python(tmp_path) == expected_python
    if pyproject_text is not None:
        process = _plan_python(
            tmp_path,
            name="agent",
            root=tmp_path,
            entry="agent.py",
            control=True,
            needs_secrets=False,
        )
        build_cmd = process.build_commands[0]
        assert build_cmd[build_cmd.index("--python") + 1] == expected_python


@pytest.mark.parametrize(
    ("dockerfile_text", "requires"),
    [
        ("FROM python:3.10-slim\n", ">=3.10,<3.11"),
        ("", "==3.15.*"),
        ("FROM python:3.15-slim\n", "==3.15.*"),
    ],
    ids=[
        "dockerfile_310_only_310_allowed",
        "no_dockerfile_requires_315",
        "dockerfile_315_requires_315",
    ],
)
def test_docker_python_refuses_when_no_native_python_is_admitted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    dockerfile_text: str,
    requires: str,
) -> None:
    from fi.alk.harness.bundle_author_v2 import _plan_python
    from fi.alk.harness.failure_reasons import ReasonCode
    from fi.alk.harness.generated_runtime import GeneratedRuntimeError

    monkeypatch.setenv("ALK_HOSTED_EXECUTION", "1")
    (tmp_path / "agent.py").write_text("print('hi')\n", encoding="utf-8")
    if dockerfile_text:
        (tmp_path / "Dockerfile").write_text(dockerfile_text, encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(
        f'[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = "{requires}"\n',
        encoding="utf-8",
    )
    with pytest.raises(GeneratedRuntimeError) as gr_exc:
        _docker_python(tmp_path)
    assert gr_exc.value.reason is not None
    assert gr_exc.value.reason.code is ReasonCode.PYTHON_VERSION_UNSUPPORTED

    with pytest.raises(BundleAuthorError) as ba_exc:
        _plan_python(
            tmp_path,
            name="agent",
            root=tmp_path,
            entry="agent.py",
            control=True,
            needs_secrets=False,
        )
    assert ba_exc.value.reason is not None
    assert ba_exc.value.reason.code is ReasonCode.PYTHON_VERSION_UNSUPPORTED


def test_uv_run_process_sets_uv_python_downloads_never(tmp_path: Path) -> None:
    from fi.alk.harness.bundle_author_v2 import _plan_python

    (tmp_path / "agent.py").write_text("print('hi')\n", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = ">=3.12"\n',
        encoding="utf-8",
    )
    process = _plan_python(
        tmp_path,
        name="agent",
        root=tmp_path,
        entry="agent.py",
        control=True,
        needs_secrets=False,
        run_override=["uv", "run", "python", "agent.py"],
    )
    assert process.environment["UV_OFFLINE"] == "1"
    assert process.environment["UV_NO_SYNC"] == "1"
    assert process.environment["UV_PYTHON_DOWNLOADS"] == "never"


def test_native_pythons_match_hosted_image() -> None:
    import re

    from fi.alk.harness.generated_runtime import _NATIVE_PYTHONS

    dockerfile = Path(__file__).resolve().parents[2] / "Dockerfile.hosted"
    text = dockerfile.read_text(encoding="utf-8")
    found = {
        match.group(1)
        for match in re.finditer(r"\bpython(3\.1\d)\b", text)
    }
    assert found == set(_NATIVE_PYTHONS)


def test_generic_pipeline_prefers_canonical_world_ir(tmp_path: Path) -> None:
    source = tmp_path / "source"
    (source / "db").mkdir(parents=True)
    (source / "agent.py").write_text("print('ok')\n", encoding="utf-8")
    (source / "db" / "schema.sql").write_text(
        "CREATE TABLE users (id TEXT PRIMARY KEY);\n", encoding="utf-8"
    )
    authoring = _authoring(tmp_path)
    artifact_root = authoring / "generic-harness"
    artifact_root.mkdir()
    source_model = SourceModel.create(
        source_digest="sha256:" + source_fingerprint(source),
        engine="postgres",
        configuration_names=("APPLICATION_MODE",),
    )
    (artifact_root / "source-model.json").write_text(
        source_model.model_dump_json(), encoding="utf-8"
    )
    world = WorldIR.create(
        source_model_fingerprint=source_model.fingerprint,
        tables=(),
    )
    (artifact_root / "world-ir.json").write_text(
        world.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )
    (artifact_root / "source-model.schema.json").write_text(
        '{"title":"SourceModel"}\n', encoding="utf-8"
    )
    (artifact_root / "world-ir.schema.json").write_text(
        '{"title":"WorldIR"}\n', encoding="utf-8"
    )
    # A world.sqlite the IR was imported from: the IR is its cache.
    with sqlite3.connect(authoring / "world.sqlite") as database:
        database.execute("PRAGMA user_version = 1")

    output = tmp_path / "bundle"
    manifest = author_bundle_v2(
        source=source,
        job=_job(connector="http", metadata={"generic_harness_v1": True}),
        authoring=authoring,
        output=output,
    )

    store = manifest.seed.stores[0]
    assert store.seed_files == ["seed/world-ir.json"]
    assert (output / "seed" / "world-ir.json").read_text() == (
        artifact_root / "world-ir.json"
    ).read_text()
    assert not (output / "seed" / "world.sqlite").exists()
    assert (output / "seed" / "source-model.json").read_bytes() == (
        artifact_root / "source-model.json"
    ).read_bytes()
    assert "generic-harness/source-model.json" in manifest.provenance.adopted_files
    assert any(item.path == "seed/source-model.json" for item in manifest.files)
    assert "generic-harness/world-ir.json" in manifest.provenance.adopted_files
    assert (
        "generic-harness/source-model.schema.json" in manifest.provenance.adopted_files
    )
    assert "generic-harness/world-ir.schema.json" in manifest.provenance.adopted_files
    assert (output / "contracts" / "source-model.schema.json").is_file()
    assert (output / "contracts" / "world-ir.schema.json").is_file()
    preflight_bundle(output, manifest, parallelism=1, secret_refs={})


def test_a_certify_only_certifies_the_bundle_that_holds_the_prior_provider_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import argparse

    from fi.alk.harness import authoring_entrypoint
    from fi.alk.harness import authoring_runtime_validation as arv

    source = tmp_path / "source"
    (source / "db").mkdir(parents=True)
    (source / "agent.py").write_text("print('ok')\n", encoding="utf-8")
    (source / "db" / "schema.sql").write_text(
        "CREATE TABLE users (id TEXT PRIMARY KEY);\n", encoding="utf-8"
    )
    authoring = _authoring(tmp_path)
    (authoring / "contract.json").write_text(
        json.dumps({"modality": "chat", "tools": []}), encoding="utf-8"
    )
    artifact_root = authoring / "generic-harness"
    artifact_root.mkdir()
    source_model = SourceModel.create(
        source_digest="sha256:" + source_fingerprint(source), engine="postgresql"
    )
    world = WorldIR.create(source_model_fingerprint=source_model.fingerprint, tables=())
    (artifact_root / "source-model.json").write_text(
        source_model.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )
    (artifact_root / "world-ir.json").write_text(
        world.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )
    job = _job(connector="http", metadata={"generic_harness_v1": True})
    job_path = tmp_path / "job.json"
    job_path.write_text(job.model_dump_json(), encoding="utf-8")
    built = author_bundle_v2(
        source=source, job=job, authoring=authoring, output=tmp_path / "built"
    )
    # The manifest the platform sends with a certify: only its provider records are read.
    lifecycle = {
        "type": "vapi",
        "process": built.runtime.control_service,
        "public_capability": next(
            name
            for name, capability in built.capabilities.items()
            if capability.protocol.value == "http"
        ),
        "provision": {"command": ["python", "provider_target.py", "provision"]},
        "destroy": {"command": ["python", "provider_target.py", "destroy"]},
    }
    (authoring / "environment-bundle").mkdir()
    (authoring / "environment-bundle" / "manifest.json").write_text(
        json.dumps({"metadata": {"provider_lifecycle": lifecycle}}), encoding="utf-8"
    )

    async def validated(job, source, authoring, *, validate, **_):
        # Validation's own order once the runtime checks pass: the prior provider records are sealed in, the
        # bundle is frozen, and the certificate is issued for that digest.
        bundle = tmp_path / "validated"
        manifest = author_bundle_v2(
            source=source, job=job, authoring=authoring, output=bundle
        )
        if prior := validate.keywords.get("provider_metadata"):
            manifest = arv.seal_provider_metadata(bundle, manifest, prior)
        shutil.copytree(bundle, artifact_root / "certified-bundle")
        certificate = HarnessCertification.create(
            status=CertificationStatus.CERTIFIED,
            source=CertificationSource(
                digest=source_fingerprint(source), schema_hash=source_model.fingerprint
            ),
            authoring=CertificationAuthoring(
                contract_hash=_artifact_digest(authoring / "contract.json"),
                world_ir_hash=world.fingerprint,
                scenario_set_hash=_artifact_digest(authoring / "scenarios"),
            ),
            compiler=CertificationCompiler(
                version="test-compiler", bundle_digest=manifest.digest
            ),
            runtime=CertificationRuntime(snapshot="test", validation_attempts=1),
            checks=CertificationChecks(
                static=CheckStatus.PASSED,
                schema_and_seed=CheckStatus.PASSED,
                processes=CheckStatus.PASSED,
                chat_ingress=CheckStatus.PASSED,
                source_invariants=CheckStatus.PASSED,
                scenario_setup_ready="1/1",
                tool_contract="0/0",
                action_behavior="0/0",
                reset_equivalence=CheckStatus.PASSED,
                world_isolation=CheckStatus.PASSED,
            ),
            repairs=RepairHistory(
                decisions=(),
                results=(),
                compiler_candidates_used=0,
                environment_patches_used=0,
                scenario_patches_used=0,
            ),
        )
        (authoring / "runtime-validation.json").write_text(
            certificate.model_dump_json(indent=2) + "\n", encoding="utf-8"
        )

    monkeypatch.setattr(arv, "validate_and_repair", validated)
    for name, value in (
        ("refuse_unusable_folder", False),
        ("_prune_suite_to_catalogue", ([], {})),
        ("_refresh_source_facts", []),
        ("_prepare_source_data_invariants", []),
        ("_warn_only_source_invariants", False),
        ("_drop_stale_invariants", []),
        ("_persist_authored_scenario_count", None),
        ("_write_rl_serve_data", None),
    ):
        monkeypatch.setattr(
            authoring_entrypoint, name, lambda *_a, _v=value, **_kw: _v
        )

    # The seal goes through the real gate, which reads the certificate against the bundle it publishes.
    assert (
        authoring_entrypoint._certify_only(
            argparse.Namespace(
                job=job_path,
                source=source,
                output=authoring,
                bundle_output=tmp_path / "bundle",
                target_secrets=None,
                prove_scenarios=False,
                deadline_at=None,
                agent_document=None,
            )
        )
        == 0
    )
    assert load_bundle_v2(tmp_path / "bundle").metadata["provider_lifecycle"] == lifecycle


@pytest.mark.parametrize("source_invariants", [CheckStatus.PASSED, CheckStatus.NOT_APPLICABLE])
def test_generic_pipeline_reuses_the_exact_runtime_certified_bundle(
    tmp_path: Path, source_invariants,
) -> None:
    source = tmp_path / "source"
    (source / "db").mkdir(parents=True)
    (source / "agent.py").write_text("print('ok')\n", encoding="utf-8")
    (source / "db" / "schema.sql").write_text(
        "CREATE TABLE users (id TEXT PRIMARY KEY);\n", encoding="utf-8"
    )
    authoring = _authoring(tmp_path)
    (authoring / "contract.json").write_text(
        json.dumps({"modality": "chat", "tools": []}), encoding="utf-8"
    )
    artifact_root = authoring / "generic-harness"
    artifact_root.mkdir()
    source_model = SourceModel.create(
        source_digest="sha256:" + source_fingerprint(source), engine="postgresql"
    )
    world = WorldIR.create(source_model_fingerprint=source_model.fingerprint, tables=())
    (artifact_root / "source-model.json").write_text(
        source_model.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )
    (artifact_root / "world-ir.json").write_text(
        world.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )
    job = _job(connector="http", metadata={"generic_harness_v1": True})
    validated = tmp_path / "validated"
    manifest = author_bundle_v2(
        source=source, job=job, authoring=authoring, output=validated
    )
    shutil.copytree(validated, artifact_root / "certified-bundle")
    certificate = HarnessCertification.create(
        status=CertificationStatus.CERTIFIED,
        source=CertificationSource(
            digest=source_fingerprint(source), schema_hash=source_model.fingerprint
        ),
        authoring=CertificationAuthoring(
            contract_hash=_artifact_digest(authoring / "contract.json"),
            world_ir_hash=world.fingerprint,
            scenario_set_hash=_artifact_digest(authoring / "scenarios"),
        ),
        compiler=CertificationCompiler(
            version="test-compiler", bundle_digest=manifest.digest
        ),
        runtime=CertificationRuntime(snapshot="test", validation_attempts=1),
        checks=CertificationChecks(
            static=CheckStatus.PASSED,
            schema_and_seed=CheckStatus.PASSED,
            processes=CheckStatus.PASSED,
            chat_ingress=CheckStatus.PASSED,
            source_invariants=source_invariants,
            scenario_setup_ready="1/1",
            tool_contract="0/0",
            action_behavior="0/0",
            reset_equivalence=CheckStatus.PASSED,
            world_isolation=CheckStatus.PASSED,
        ),
        limitations=("No runtime SQL business tables; private state is not certified",),
        repairs=RepairHistory(
            decisions=(),
            results=(),
            compiler_candidates_used=0,
            environment_patches_used=0,
            scenario_patches_used=0,
        ),
    )
    (authoring / "runtime-validation.json").write_text(
        certificate.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )

    # Excluded interpreter caches must not replace the certified environment bytes.
    (source / "__pycache__").mkdir()
    (source / "__pycache__" / "generated.pyc").write_text(
        "def agent_callback(message):\n    return message\n", encoding="utf-8"
    )
    execution = tmp_path / "execution"
    reused = author_bundle_v2(
        source=source, job=job, authoring=authoring, output=execution
    )

    assert reused.digest == manifest.digest
    assert (tmp_path / "runtime-validation.json").is_file()
    assert load_bundle_v2(execution).digest == manifest.digest

    changed_world = WorldIR.create(
        source_model_fingerprint="sha256:" + "f" * 64, tables=()
    )
    (artifact_root / "world-ir.json").write_text(changed_world.model_dump_json())
    with pytest.raises(BundleAuthorError, match="certified_bundle_inputs_changed: world"):
        author_bundle_v2(
            source=source, job=job, authoring=authoring, output=tmp_path / "changed-world"
        )
    (artifact_root / "world-ir.json").write_text(world.model_dump_json())

    # A black-box hosted agent has no harness-owned schema/world. Those fingerprints are
    # intentionally synthetic and must not be compared to model-authored placeholder artifacts
    # when the certificate marks the corresponding checks not applicable.
    external_certificate = HarnessCertification.create(
        status=CertificationStatus.CERTIFIED,
        source=CertificationSource(
            digest=source_fingerprint(source), schema_hash="sha256:" + "a" * 64
        ),
        authoring=CertificationAuthoring(
            contract_hash=_artifact_digest(authoring / "contract.json"),
            world_ir_hash="sha256:" + "b" * 64,
            scenario_set_hash=_artifact_digest(authoring / "scenarios"),
        ),
        compiler=CertificationCompiler(
            version="external-provider-black-box", bundle_digest=manifest.digest
        ),
        runtime=CertificationRuntime(snapshot="test", validation_attempts=1),
        checks=CertificationChecks(
            static=CheckStatus.PASSED,
            schema_and_seed=CheckStatus.NOT_APPLICABLE,
            processes=CheckStatus.PASSED,
            chat_ingress=CheckStatus.PASSED,
            source_invariants=CheckStatus.NOT_APPLICABLE,
            scenario_setup_ready="1/1",
            tool_contract="0/0",
            action_behavior="0/0",
            reset_equivalence=CheckStatus.NOT_APPLICABLE,
            world_isolation=CheckStatus.NOT_APPLICABLE,
        ),
        repairs=RepairHistory(
            decisions=(),
            results=(),
            compiler_candidates_used=0,
            environment_patches_used=0,
            scenario_patches_used=0,
        ),
        limitations=("provider state is external",),
    )
    (authoring / "runtime-validation.json").write_text(
        external_certificate.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )
    external_execution = tmp_path / "external-execution"
    external_reused = author_bundle_v2(
        source=source, job=job, authoring=authoring, output=external_execution
    )
    assert external_reused.digest == manifest.digest

    from fi.alk.harness.certification import CertificationGateError

    (source / "build").mkdir()
    (source / "build" / "agent.py").write_text("print('new source')\n")
    with pytest.raises(CertificationGateError, match="source digest"):
        author_bundle_v2(
            source=source, job=job, authoring=authoring, output=tmp_path / "changed-source"
        )


def test_generic_pipeline_requires_source_schema_and_world(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text("print('ok')\n", encoding="utf-8")
    authoring = _authoring(tmp_path)

    with pytest.raises(BundleAuthorError, match="source_schema_required"):
        author_bundle_v2(
            source=source,
            job=_job(connector="http", metadata={"generic_harness_v1": True}),
            authoring=authoring,
            output=tmp_path / "bundle",
        )


def test_generic_pipeline_compiles_harness_schema_for_in_process_store(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text("print('ok')\n", encoding="utf-8")
    authoring = _authoring(tmp_path)
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "modality": "chat",
                "data_store": {"kind": "in_process"},
                "data_schema": {"accounts": {"id": "TEXT PRIMARY KEY"}},
            }
        ),
        encoding="utf-8",
    )
    database = sqlite3.connect(authoring / "world.sqlite")
    try:
        database.execute("CREATE TABLE accounts (id TEXT PRIMARY KEY, status TEXT)")
        database.execute("INSERT INTO accounts VALUES (?, ?)", ("acct-1", "active"))
        database.commit()
    finally:
        database.close()

    output = tmp_path / "bundle"
    manifest = author_bundle_v2(
        source=source,
        job=_job(connector="http", metadata={"generic_harness_v1": True}),
        authoring=authoring,
        output=output,
    )

    store = manifest.seed.stores[0]
    assert store.migrations == ["seed/source-schema.sql"]
    assert store.seed_files == ["seed/world.sqlite"]
    schema = (output / "seed" / "source-schema.sql").read_text(encoding="utf-8")
    assert 'CREATE TABLE IF NOT EXISTS "accounts"' in schema
    assert "acct-1" not in schema
    with sqlite3.connect(output / "seed" / "world.sqlite") as copied:
        assert copied.execute("SELECT status FROM accounts").fetchone() == ("active",)


_SQLITE_ORDERS_DDL = (
    "CREATE TABLE orders (\n"
    "  id INTEGER PRIMARY KEY AUTOINCREMENT,\n"
    "  status TEXT NOT NULL\n"
    ");\n"
)


@pytest.mark.parametrize(
    ("path", "content", "schema_from"),
    [
        ("data/seed.sql", _SQLITE_ORDERS_DDL, "data/seed.sql"),
        ("schema.sql", _SQLITE_ORDERS_DDL, ""),
        ("README.md", f"# Orders\n\n```sql\n{_SQLITE_ORDERS_DDL}```\n", ""),
    ],
    ids=["declared", "conventional", "readme"],
)
def test_generic_pipeline_adopts_a_sqlite_stores_schema_as_postgres(
    tmp_path: Path, path: str, content: str, schema_from: str
) -> None:
    source = tmp_path / "source"
    (source / path).parent.mkdir(parents=True)
    (source / "agent.py").write_text("print('ok')\n", encoding="utf-8")
    (source / path).write_text(content, encoding="utf-8")
    authoring = _authoring(tmp_path)
    contract = {
        "modality": "chat",
        "data_store": {"kind": "sqlite", "schema_from": schema_from},
    }
    (authoring / "contract.json").write_text(json.dumps(contract), encoding="utf-8")
    with sqlite3.connect(authoring / "world.sqlite") as database:
        database.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, status TEXT)")
        database.execute("INSERT INTO orders VALUES (?, ?)", (1, "shipped"))

    output = tmp_path / "bundle"
    manifest = author_bundle_v2(
        source=source,
        job=_job(connector="http", metadata={"generic_harness_v1": True}),
        authoring=authoring,
        output=output,
    )

    assert manifest.seed.stores[0].migrations == ["seed/source-schema.sql"]
    schema = (output / "seed" / "source-schema.sql").read_text(encoding="utf-8")
    assert "AUTOINCREMENT" not in schema
    # The source's own columns, not the authored world's: only the source says NOT NULL.
    assert (
        'CREATE TABLE IF NOT EXISTS "orders" ("id" bigint PRIMARY KEY, '
        '"status" text NOT NULL);'
    ) in schema


def test_generic_pipeline_refuses_a_sqlite_store_schema_sqlite_cannot_load(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    (source / "db").mkdir(parents=True)
    (source / "agent.py").write_text("print('ok')\n", encoding="utf-8")
    (source / "db" / "schema.sql").write_text("CREATE TABLE (;\n", encoding="utf-8")
    authoring = _authoring(tmp_path)
    (authoring / "contract.json").write_text(
        json.dumps({"modality": "chat", "data_store": {"kind": "sqlite"}}),
        encoding="utf-8",
    )
    sqlite3.connect(authoring / "world.sqlite").close()

    with pytest.raises(BundleAuthorError, match="source_schema_not_sqlite"):
        author_bundle_v2(
            source=source,
            job=_job(connector="http", metadata={"generic_harness_v1": True}),
            authoring=authoring,
            output=tmp_path / "bundle",
        )


@pytest.mark.parametrize(
    "escape",
    [
        "ATTACH DATABASE '{outside}' AS outside; CREATE TABLE outside.proof (id INTEGER);",
        "CREATE TABLE orders (id INTEGER); VACUUM INTO '{outside}';",
        "ATTACH DATABASE 'relative.db' AS outside; CREATE TABLE outside.proof (id INTEGER);",
    ],
    ids=["attach", "vacuum-into", "attach-relative"],
)
def test_a_sqlite_store_schema_cannot_write_outside_its_scratch_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, escape: str
) -> None:
    monkeypatch.chdir(tmp_path)
    outside = tmp_path / "outside.db"
    source = tmp_path / "source"
    (source / "db").mkdir(parents=True)
    (source / "agent.py").write_text("print('ok')\n", encoding="utf-8")
    (source / "db" / "schema.sql").write_text(
        escape.format(outside=outside), encoding="utf-8"
    )
    authoring = _authoring(tmp_path)
    (authoring / "contract.json").write_text(
        json.dumps({"modality": "chat", "data_store": {"kind": "sqlite"}}),
        encoding="utf-8",
    )
    sqlite3.connect(authoring / "world.sqlite").close()

    with pytest.raises(BundleAuthorError, match="source_schema_not_sqlite"):
        author_bundle_v2(
            source=source,
            job=_job(connector="http", metadata={"generic_harness_v1": True}),
            authoring=authoring,
            output=tmp_path / "bundle",
        )
    assert not outside.exists()
    assert not (tmp_path / "relative.db").exists()


def test_generic_pipeline_accepts_explicitly_tool_free_agent(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text("print('ok')\n", encoding="utf-8")
    authoring = _authoring(tmp_path)
    (authoring / "contract.json").write_text(
        json.dumps({"modality": "voice", "tools": []}),
        encoding="utf-8",
    )
    with sqlite3.connect(authoring / "world.sqlite") as database:
        database.execute("CREATE TABLE session_state (id TEXT PRIMARY KEY)")

    manifest = author_bundle_v2(
        source=source,
        job=_job(connector="livekit", metadata={"generic_harness_v1": True}),
        authoring=authoring,
        output=tmp_path / "bundle",
    )

    assert manifest.metadata["generic_harness"] == "v1"
    schema = (tmp_path / "bundle" / "seed" / "source-schema.sql").read_text()
    assert 'CREATE TABLE IF NOT EXISTS "session_state"' in schema


def test_generic_pipeline_still_requires_schema_for_declared_postgres(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text("print('ok')\n", encoding="utf-8")
    authoring = _authoring(tmp_path)
    (authoring / "contract.json").write_text(
        json.dumps({"modality": "chat", "data_store": {"kind": "postgres"}}),
        encoding="utf-8",
    )
    database = sqlite3.connect(authoring / "world.sqlite")
    database.close()

    with pytest.raises(BundleAuthorError, match="source_schema_required"):
        author_bundle_v2(
            source=source,
            job=_job(connector="http", metadata={"generic_harness_v1": True}),
            authoring=authoring,
            output=tmp_path / "bundle",
        )


def test_bundle_preserves_sqlite_unique_constraints_for_upserts(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text("print('ok')\n", encoding="utf-8")
    authoring = _authoring(tmp_path)
    database = sqlite3.connect(authoring / "world.sqlite")
    try:
        database.execute(
            "CREATE TABLE users (rider_id TEXT PRIMARY KEY, phone TEXT UNIQUE NOT NULL)"
        )
        database.execute(
            "INSERT INTO users (rider_id, phone) VALUES (?, ?)",
            ("rider-1", "+14155550101"),
        )
        database.commit()
    finally:
        database.close()

    output = tmp_path / "bundle"
    author_bundle_v2(
        source=source,
        job=_job(connector="http"),
        authoring=authoring,
        output=output,
    )

    seed_sql = (output / "seed" / "world.sql").read_text(encoding="utf-8")
    assert (
        'CREATE TABLE IF NOT EXISTS "users" '
        '("rider_id" text PRIMARY KEY, "phone" text NOT NULL, UNIQUE ("phone"));'
        in seed_sql
    )


def test_bundle_preserves_composite_sqlite_primary_key(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text("print('ok')\n", encoding="utf-8")
    authoring = _authoring(tmp_path)
    database = sqlite3.connect(authoring / "world.sqlite")
    try:
        database.execute(
            "CREATE TABLE performance (client_id TEXT, period TEXT, value REAL, "
            "PRIMARY KEY (client_id, period))"
        )
        database.execute(
            "INSERT INTO performance (client_id, period, value) VALUES (?, ?, ?)",
            ("CLI-01", "YTD", 0.12),
        )
        database.commit()
    finally:
        database.close()

    output = tmp_path / "bundle"
    author_bundle_v2(
        source=source,
        job=_job(connector="http"),
        authoring=authoring,
        output=output,
    )

    seed_sql = (output / "seed" / "world.sql").read_text(encoding="utf-8")
    assert (
        'CREATE TABLE IF NOT EXISTS "performance" '
        '("client_id" text, "period" text, "value" double precision, '
        'PRIMARY KEY ("client_id", "period"));' in seed_sql
    )


def test_bundle_promotes_sqlite_json_text_to_postgres_jsonb(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text("print('ok')\n", encoding="utf-8")
    authoring = _authoring(tmp_path)
    database = sqlite3.connect(authoring / "world.sqlite")
    try:
        database.execute(
            "CREATE TABLE users (id TEXT PRIMARY KEY, accessibility_needs TEXT, note TEXT)"
        )
        database.execute(
            "INSERT INTO users VALUES (?, ?, ?)",
            ("rider-1", json.dumps(["wheelchair"]), "ordinary text"),
        )
        database.execute(
            "INSERT INTO users VALUES (?, ?, ?)",
            ("rider-2", json.dumps([]), "123"),
        )
        database.commit()
    finally:
        database.close()

    output = tmp_path / "bundle"
    author_bundle_v2(
        source=source,
        job=_job(connector="http"),
        authoring=authoring,
        output=output,
    )
    seed_sql = (output / "seed" / "world.sql").read_text(encoding="utf-8")
    assert (
        'CREATE TABLE IF NOT EXISTS "users" '
        '("id" text PRIMARY KEY, "accessibility_needs" jsonb, "note" text);' in seed_sql
    )
    assert "'[\"wheelchair\"]'" in seed_sql
    assert "'[]'" in seed_sql


def test_bundle_combines_schema_with_frozen_store_rows(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text("print('ok')\n", encoding="utf-8")
    authoring = _authoring(tmp_path)
    (authoring / "schema.sql").write_text(
        "SET search_path = '';\nCREATE TABLE public.users "
        "(id text PRIMARY KEY, tags text[], active boolean);\n",
        encoding="utf-8",
    )
    (authoring / "store.json").write_text(
        json.dumps(
            {
                "rows": {
                    "users": [
                        {"id": "rider-1", "tags": ["priority", "voice"], "active": True}
                    ]
                }
            }
        ),
        encoding="utf-8",
    )

    output = tmp_path / "bundle"
    manifest = author_bundle_v2(
        source=source,
        job=_job(connector="http"),
        authoring=authoring,
        output=output,
    )
    seed_sql = (output / "seed" / "world.sql").read_text(encoding="utf-8")
    assert "CREATE TABLE public.users" in seed_sql
    assert 'INSERT INTO public."users"' in seed_sql
    assert 'jsonb_populate_recordset(NULL::public."users"' in seed_sql
    assert '"priority"' in seed_sql
    assert "session_replication_role" not in seed_sql
    assert "EXCEPTION WHEN foreign_key_violation" in seed_sql
    assert "seed_dependency_unresolved" in seed_sql
    assert "schema.sql" in manifest.provenance.adopted_files
    assert "store.json" in manifest.provenance.adopted_files


def test_bundle_uses_source_schema_when_fresh_contract_omits_a_column(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    (source / "db").mkdir(parents=True)
    (source / "agent.py").write_text("print('ok')\n", encoding="utf-8")
    (source / "db" / "schema.sql").write_text(
        "CREATE TABLE bookings ("
        "booking_ref TEXT PRIMARY KEY, rider_id TEXT, phone_verified BOOLEAN);\n",
        encoding="utf-8",
    )
    # The model-authored representation is deliberately lossy: this reproduces the dev failure
    # where a fresh contract omitted booking_ref even though the submitted repository required it.
    authoring = _authoring(tmp_path)
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "modality": "voice",
                "data_store": {"schema_from": "db/schema.sql"},
                "data_schema": {
                    "bookings": {
                        "rider_id": "TEXT",
                        "phone_verified": "BOOLEAN",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    database = sqlite3.connect(authoring / "world.sqlite")
    try:
        database.execute(
            "CREATE TABLE bookings (rider_id TEXT, phone_verified INTEGER)"
        )
        database.execute("INSERT INTO bookings VALUES (?, ?)", ("rider-1", 1))
        database.commit()
    finally:
        database.close()

    output = tmp_path / "bundle"
    manifest = author_bundle_v2(
        source=source,
        job=_job(connector="http"),
        authoring=authoring,
        output=output,
    )

    seed_sql = (output / "seed" / "world.sql").read_text(encoding="utf-8")
    assert "booking_ref TEXT PRIMARY KEY" in seed_sql
    assert 'CREATE TABLE IF NOT EXISTS "bookings"' not in seed_sql
    assert (
        'INSERT INTO "bookings" ("rider_id", "phone_verified") '
        "VALUES (''''rider-1'''', TRUE);" in seed_sql
    )
    assert "source/db/schema.sql" in manifest.provenance.adopted_files
    assert "world.sqlite" in manifest.provenance.adopted_files


def test_bundle_discovers_compose_mounted_schema_without_model_hint(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    (source / "database").mkdir(parents=True)
    (source / "agent.py").write_text("print('ok')\n", encoding="utf-8")
    (source / "database" / "001-ddl.sql").write_text(
        "CREATE TABLE accounts (id TEXT PRIMARY KEY, status TEXT NOT NULL);\n",
        encoding="utf-8",
    )
    (source / "database" / "002-seed.sql").write_text(
        "INSERT INTO accounts VALUES ('stale', 'stale');\n",
        encoding="utf-8",
    )
    (source / "compose.yml").write_text(
        "services:\n"
        "  postgres:\n"
        "    image: postgres:16\n"
        "    volumes:\n"
        "      - ./database/001-ddl.sql:/docker-entrypoint-initdb.d/01.sql:ro\n"
        "      - ./database/002-seed.sql:/docker-entrypoint-initdb.d/02.sql:ro\n"
        "  agent:\n"
        "    build: .\n",
        encoding="utf-8",
    )
    authoring = _authoring(tmp_path)
    database = sqlite3.connect(authoring / "world.sqlite")
    try:
        database.execute("CREATE TABLE accounts (id TEXT PRIMARY KEY, status TEXT)")
        database.execute("INSERT INTO accounts VALUES (?, ?)", ("fresh", "active"))
        database.commit()
    finally:
        database.close()

    output = tmp_path / "bundle"
    manifest = author_bundle_v2(
        source=source,
        job=_job(connector="http"),
        authoring=authoring,
        output=output,
    )

    seed_sql = (output / "seed" / "world.sql").read_text(encoding="utf-8")
    assert "CREATE TABLE accounts" in seed_sql
    assert "''''fresh'''', ''''active''''" in seed_sql
    assert "'stale', 'stale'" not in seed_sql
    assert "source/database/001-ddl.sql" in manifest.provenance.adopted_files


def test_bundle_rejects_missing_declared_source_schema(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text("print('ok')\n", encoding="utf-8")
    authoring = _authoring(tmp_path)
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "modality": "voice",
                "data_store": {"schema_from": "db/missing-schema.sql"},
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(BundleAuthorError, match="source_schema_missing"):
        author_bundle_v2(
            source=source,
            job=_job(connector="http"),
            authoring=authoring,
            output=tmp_path / "bundle",
        )


def test_source_schema_paths_accepts_list_in_order_and_rejects_multipath_string(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.bundle_author_v2 import _source_schema_paths

    source = tmp_path / "source"
    (source / "db").mkdir(parents=True)
    (source / "db" / "01_roles.sql").write_text(
        "CREATE ROLE reader;\n", encoding="utf-8"
    )
    (source / "db" / "00_schema.sql").write_text(
        "CREATE TABLE items (id INT PRIMARY KEY);\n", encoding="utf-8"
    )

    paths = _source_schema_paths(
        source,
        contract={"data_store": {"schema_from": ["db/01_roles.sql", "db/00_schema.sql"]}},
    )
    assert [p.relative_to(source).as_posix() for p in paths] == [
        "db/01_roles.sql",
        "db/00_schema.sql",
    ]

    with pytest.raises(BundleAuthorError, match="one path per entry; give a list"):
        _source_schema_paths(
            source,
            contract={
                "data_store": {"schema_from": "db/00_schema.sql and db/01_roles.sql"}
            },
        )


def test_source_schema_paths_preserves_sorted_candidates_and_prose_fallback(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.bundle_author_v2 import _source_schema_paths

    source = tmp_path / "source"
    (source / "db").mkdir(parents=True)
    (source / "schema.sql").write_text("CREATE TABLE root_t (id INT);\n", encoding="utf-8")
    (source / "db" / "schema.sql").write_text("CREATE TABLE db_t (id INT);\n", encoding="utf-8")
    (source / "db" / "01_roles.sql").write_text("CREATE ROLE reader;\n", encoding="utf-8")
    (source / "db" / "00_extra.sql").write_text("CREATE TABLE extra (id INT);\n", encoding="utf-8")

    # Non-declared candidates stay sorted (`db/schema.sql` before `schema.sql`),
    # and declared list entries are appended in declared order.
    paths = _source_schema_paths(
        source,
        contract={"data_store": {"schema_from": ["db/01_roles.sql", "db/00_extra.sql"]}},
    )
    assert [p.relative_to(source).as_posix() for p in paths] == [
        "db/schema.sql",
        "schema.sql",
        "db/01_roles.sql",
        "db/00_extra.sql",
    ]

    # Single prose string falls back to dev's tolerant path when candidates exist.
    fallback = _source_schema_paths(
        source,
        contract={"data_store": {"schema_from": "db/schema.sql and db/seed.sql"}},
    )
    assert [p.relative_to(source).as_posix() for p in fallback] == [
        "db/schema.sql",
        "schema.sql",
    ]


def test_contract_tool_refuses_joined_multi_path_schema_from(tmp_path: Path) -> None:
    import asyncio
    from fi.alk.harness.tools import contract_tools

    tools = {
        tool.name: tool
        for tool in contract_tools(tmp_path / "contract.json", source_root=tmp_path).tools
    }
    result = asyncio.run(
        tools["submit_contract"].handler(
            {
                "agent": "demo",
                "modality": "chat",
                "data_store": {
                    "kind": "postgres",
                    "schema_from": "db/00_schema.sql and db/01_roles.sql",
                },
                "tools": [],
            }
        )
    )
    assert "one path per entry; give a list" in str(result)


def test_schema_from_list_serializes_to_platform_str_and_round_trips_in_order(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.bundle_author_v2 import _source_schema_paths
    from fi.alk.harness.contract import AgentContract
    from fi.alk.harness.source_discovery import parse_schema_from_entries

    source = tmp_path / "source"
    (source / "db").mkdir(parents=True)
    (source / "db" / "01_roles.sql").write_text("CREATE ROLE reader;\n", encoding="utf-8")
    (source / "db" / "00_schema.sql").write_text("CREATE TABLE items (id INT);\n", encoding="utf-8")

    contract = AgentContract.model_validate(
        {
            "agent": "demo",
            "modality": "chat",
            "data_store": {
                "kind": "postgres",
                "schema_from": ["db/01_roles.sql", "db/00_schema.sql"],
            },
            "tools": [],
        }
    )
    assert contract.data_store is not None
    assert isinstance(contract.data_store.schema_from, str)
    assert contract.data_store.schema_from == "db/01_roles.sql\ndb/00_schema.sql"
    dumped = contract.model_dump(mode="json")
    assert dumped["data_store"]["schema_from"] == "db/01_roles.sql\ndb/00_schema.sql"
    assert parse_schema_from_entries(contract.data_store.schema_from) == [
        "db/01_roles.sql",
        "db/00_schema.sql",
    ]
    paths = _source_schema_paths(source, contract=dumped)
    assert [p.relative_to(source).as_posix() for p in paths] == [
        "db/01_roles.sql",
        "db/00_schema.sql",
    ]


# --- C1 (world-port-model v1.3): authoring the parallelism seams (Track A′) ------------------


def _livekit_compose_with_command_fixed_tools(source: Path) -> None:
    """A voice bundle whose tools-api pins its port in a Dockerfile exec-form CMD — the
    command-fixed shape C1 §1 names as the concrete `tools-api` rewrite target."""
    source.mkdir()
    agent = source / "agent"
    agent.mkdir()
    (agent / "agent.py").write_text("print('agent')\n", encoding="utf-8")
    (source / "pyproject.toml").write_text(
        "[project]\nname='agent'\nversion='1'\n", encoding="utf-8"
    )
    tools = source / "tools-api"
    tools.mkdir()
    (tools / "main.py").write_text("print('tools')\n", encoding="utf-8")
    (tools / "pyproject.toml").write_text(
        "[project]\nname='tools'\nversion='1'\n", encoding="utf-8"
    )
    (tools / "Dockerfile").write_text(
        'FROM python:3.12\nCMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8080"]\n',
        encoding="utf-8",
    )
    (source / "compose.yml").write_text(
        """services:
  postgres:
    image: postgres:16
  tools-api:
    build: ./tools-api
    depends_on: {postgres: {condition: service_healthy}}
  agent:
    build: .
    depends_on: {tools-api: {condition: service_healthy}}
""",
        encoding="utf-8",
    )


def test_command_fixed_tools_api_is_rewritten_consumable(tmp_path: Path) -> None:
    # C1 §1 / checklist 2: mark tools-api consumable AND rewrite its verbatim-exec'd run_command
    # into the ONE valid wiring — `$FI_TOOLS_PORT` inside `sh -c`, fed by an env value carrying
    # `{{PORT_tools-api}}`. A bare token in argv would not work (run_command is never rendered).
    source = tmp_path / "voice-compose"
    _livekit_compose_with_command_fixed_tools(source)
    plan = resolve_environment_plan(
        source, _job(connector="livekit", with_secrets=True)
    )

    tools = next(p for p in plan.processes if p.name == "tools-api")
    assert tools.fixed_port == 8080
    assert tools.fixed_port_consumable is True
    assert tools.run_command == [
        "sh",
        "-c",
        "uvicorn main:app --host 0.0.0.0 --port $FI_TOOLS_PORT",
    ]
    assert tools.environment["FI_TOOLS_PORT"] == "{{PORT_tools-api}}"


def test_command_fixed_tools_api_stays_preflight_clean_and_round_trips(
    tmp_path: Path,
) -> None:
    source = tmp_path / "voice-compose"
    _livekit_compose_with_command_fixed_tools(source)
    job = _job(connector="livekit", with_secrets=True)
    output = tmp_path / "bundle"
    first = author_bundle_v2(
        source=source, job=job, authoring=_authoring(tmp_path), output=output
    )
    loaded = load_bundle_v2(output)
    assert loaded.digest == first.digest
    tools = next(p for p in loaded.processes if p.name == "tools-api")
    assert tools.fixed_port_consumable is True
    preflight_bundle(
        output,
        loaded,
        parallelism=1,
        secret_refs={
            alias: ref.purpose for alias, ref in job.agent.secret_refs.items()
        },
    )


def test_tools_api_without_a_port_command_stays_non_consumable(tmp_path: Path) -> None:
    # Honest wiring (C1 §1): a tools-api whose command carries no `--port` literal cannot be
    # wired to `$FI_TOOLS_PORT`, so authoring MUST NOT flag it consumable (that would be the
    # exact `fixed_port_consumable_unwired` lie). It stays code-fixed and degrades at W>1.
    source = tmp_path / "uber-compose"
    source.mkdir()
    (source / "agent" / "agent.py").parent.mkdir()
    (source / "agent" / "agent.py").write_text("print('agent')\n", encoding="utf-8")
    (source / "pyproject.toml").write_text(
        "[project]\nname='agent'\nversion='1'\n", encoding="utf-8"
    )
    tools = source / "tools-api"
    tools.mkdir()
    (tools / "agent.py").write_text("print('tools')\n", encoding="utf-8")
    (tools / "requirements.txt").write_text("\n", encoding="utf-8")
    (source / "compose.yml").write_text(
        """services:
  postgres:
    image: postgres:16
  tools-api:
    build: ./tools-api
    depends_on: {postgres: {condition: service_healthy}}
  agent:
    build: .
    depends_on: {tools-api: {condition: service_healthy}}
""",
        encoding="utf-8",
    )
    plan = resolve_environment_plan(
        source, _job(connector="livekit", with_secrets=True)
    )
    tools_proc = next(p for p in plan.processes if p.name == "tools-api")
    assert tools_proc.fixed_port == 8080
    assert tools_proc.fixed_port_consumable is False
    assert "FI_TOOLS_PORT" not in tools_proc.environment


def _livekit_compose_single_api_worker(source: Path) -> None:
    """A voice bundle whose ONLY source service is `api` (no separate agent): the LiveKit control
    worker is ALSO a command-fixed HTTP server. Track A′ D37: this ONE process would receive both
    FI_WORKER_HEALTH_PORT and FI_TOOLS_PORT bound to the SAME `{{PORT_api}}` token."""
    source.mkdir()
    api = source / "api"
    api.mkdir()
    (api / "agent.py").write_text("print('api')\n", encoding="utf-8")
    (api / "pyproject.toml").write_text(
        "[project]\nname='api'\nversion='1'\n", encoding="utf-8"
    )
    (api / "Dockerfile").write_text(
        'FROM python:3.12\nCMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8080"]\n',
        encoding="utf-8",
    )
    (source / "compose.yml").write_text(
        """services:
  postgres:
    image: postgres:16
  api:
    build: ./api
    depends_on: {postgres: {condition: service_healthy}}
""",
        encoding="utf-8",
    )


def test_conflated_worker_and_http_server_stays_non_consumable(tmp_path: Path) -> None:
    # Track A′ D37: a single process that is BOTH the knob-bearing LiveKit control worker AND a
    # consumable HTTP server would get FI_WORKER_HEALTH_PORT and FI_TOOLS_PORT bound to the SAME
    # `{{PORT_api}}` token -> the worker health server and the HTTP server collide on one port at
    # ANY W. Such a conflated process MUST NOT be flagged consumable; it stays code-fixed and
    # degrades to W=1 honestly (at W=1 the default health port does not collide).
    source = tmp_path / "conflated-voice"
    _livekit_compose_single_api_worker(source)
    plan = resolve_environment_plan(
        source, _job(connector="livekit", with_secrets=True)
    )

    api = next(p for p in plan.processes if p.name == "api")
    # It IS the knob-bearing control worker...
    assert api.environment["FI_WORKER_HEALTH_PORT"] == "{{PORT_api}}"
    # ...so it is NOT flagged consumable and carries NO FI_TOOLS_PORT rewrite (no port collision).
    assert api.fixed_port == 8080
    assert api.fixed_port_consumable is False
    assert "FI_TOOLS_PORT" not in api.environment


def test_normal_separate_tools_api_is_still_consumable(tmp_path: Path) -> None:
    # Track A′ D37 anti-regression: the NORMAL topology (control=agent + a SEPARATE tools-api) is
    # unaffected — the separate tools-api still gets the consumable rewrite (it is not the
    # knob-bearing worker), and the agent control worker is not an HTTP server at all.
    source = tmp_path / "voice-compose"
    _livekit_compose_with_command_fixed_tools(source)
    plan = resolve_environment_plan(
        source, _job(connector="livekit", with_secrets=True)
    )

    tools = next(p for p in plan.processes if p.name == "tools-api")
    assert tools.fixed_port_consumable is True
    assert tools.environment["FI_TOOLS_PORT"] == "{{PORT_tools-api}}"
    assert "FI_WORKER_HEALTH_PORT" not in tools.environment
    control = next(p for p in plan.processes if p.name == "agent")
    assert control.environment["FI_WORKER_HEALTH_PORT"] == "{{PORT_agent}}"
    assert "FI_TOOLS_PORT" not in control.environment


def test_livekit_worker_carries_the_worker_knob_env(tmp_path: Path) -> None:
    # C1 §4: FI_WORKER_HEALTH_PORT is authored UNCONDITIONALLY into every LiveKit-worker process,
    # each fed its OWN `{{PORT_<name>}}`. Its presence IS the knob-bearing mark; it is the only
    # worker knob authored -- FI_LOAD_THRESHOLD / FI_NUM_IDLE_PROCESSES are hardcoded by the
    # harness's own sitecustomize shim at worker start instead, so there is nothing to author.
    source = tmp_path / "voice-compose"
    _livekit_compose_with_command_fixed_tools(source)
    plan = resolve_environment_plan(
        source, _job(connector="livekit", with_secrets=True)
    )

    control = next(p for p in plan.processes if p.name == "agent")
    assert control.environment["FI_WORKER_HEALTH_PORT"] == "{{PORT_agent}}"
    assert "FI_LOAD_THRESHOLD" not in control.environment
    assert "FI_NUM_IDLE_PROCESSES" not in control.environment
    # D32 / C3 §4.5: the dispatch-ack opt-in does NOT belong on the agent-under-test child. The
    # engine reads it from the GUEST MAIN PROCESS env (armed by `hosted_entrypoint`), not from the
    # spawned worker's environment, so the worker-knob authoring must not carry it.
    assert "FI_HOSTED_DISPATCH_ACK" not in control.environment
    # LIVEKIT_AGENT_NAME carries BOTH the job-id and world-index (C1 item 4 / §3).
    dispatch = control.environment["LIVEKIT_AGENT_NAME"]
    assert "{{JOB_ID}}" in dispatch and "{{WORLD_INDEX}}" in dispatch
    # The non-worker tools-api process must NOT be marked knob-bearing.
    tools = next(p for p in plan.processes if p.name == "tools-api")
    assert "FI_WORKER_HEALTH_PORT" not in tools.environment
    assert "FI_HOSTED_DISPATCH_ACK" not in tools.environment


def test_generated_python_livekit_worker_carries_the_worker_knob_env(
    tmp_path: Path,
) -> None:
    # The non-compose (generated_python) lane authors the same knobs onto its single worker.
    source = tmp_path / "voice-agent"
    source.mkdir()
    (source / "agent.py").write_text("print('agent')\n", encoding="utf-8")
    plan = resolve_environment_plan(
        source, _job(connector="livekit", with_secrets=True)
    )

    control = next(p for p in plan.processes if p.name == "agent")
    assert control.environment["FI_WORKER_HEALTH_PORT"] == "{{PORT_agent}}"
    assert "FI_LOAD_THRESHOLD" not in control.environment
    assert "FI_NUM_IDLE_PROCESSES" not in control.environment
    # D32 / C3 §4.5: the flag is guest-main-only, never authored onto the agent-under-test child.
    assert "FI_HOSTED_DISPATCH_ACK" not in control.environment
    dispatch = control.environment["LIVEKIT_AGENT_NAME"]
    assert "{{JOB_ID}}" in dispatch and "{{WORLD_INDEX}}" in dispatch


def test_non_livekit_control_has_no_worker_knob_env(tmp_path: Path) -> None:
    # The knobs are LiveKit-worker-only; a plain HTTP agent is not knob-bearing.
    source = tmp_path / "chat-agent"
    source.mkdir()
    (source / "agent.py").write_text("print('agent')\n", encoding="utf-8")
    plan = resolve_environment_plan(source, _job(connector="http"))

    control = next(p for p in plan.processes if p.name == "agent")
    assert "FI_WORKER_HEALTH_PORT" not in control.environment
    assert "FI_LOAD_THRESHOLD" not in control.environment
    assert "FI_HOSTED_DISPATCH_ACK" not in control.environment


def test_chat_command_runtime_compiles_generic_subprocess_bridge(
    tmp_path: Path, monkeypatch,
) -> None:
    monkeypatch.delenv("ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS", raising=False)
    monkeypatch.setenv("ALK_CHAT_TARGET_TIMEOUT_SECONDS", "120")
    source = tmp_path / "source"
    source.mkdir()
    (source / "requirements.txt").write_text("\n", encoding="utf-8")
    (source / "main.py").write_text("print('real target output')\n", encoding="utf-8")
    authoring = _authoring(tmp_path)
    interface = {"kind": "command", "protocol": "fi.alk"}
    _write_chat_contract(authoring, command=["python", "main.py"], interface=interface)
    with sqlite3.connect(authoring / "world.sqlite") as database:
        database.execute("CREATE TABLE fixture (id TEXT PRIMARY KEY)")

    output = tmp_path / "bundle"
    job = _job(connector="auto", metadata={"generic_harness_v1": True})
    job.agent.config["chat_call_timeout_seconds"] = 600
    manifest = author_bundle_v2(source=source, job=job, authoring=authoring, output=output)

    agent = next(process for process in manifest.processes if process.name == "agent")
    assert agent.source_origin == "bundle"
    assert agent.working_directory == "generated/source/agent"
    assert agent.fixed_port is None
    assert float(agent.environment["ALK_SUBPROCESS_TIMEOUT_SECONDS"]) == 599
    assert agent.environment["ALK_SUBPROCESS_COMMAND"] == json.dumps(
        [".venv/bin/python", "main.py"]
    )
    assert "ThreadingHTTPServer" in agent.run_command[-1]
    assert manifest.capabilities["target_http"].service == "agent"
    sealed_contract = json.loads((output / "contract.json").read_text(encoding="utf-8"))
    assert sealed_contract["runtime"]["interface"] == interface
    preflight_bundle(output, manifest, parallelism=1, secret_refs={})


def test_command_bridge_serves_a_two_minute_turn(tmp_path: Path, monkeypatch) -> None:
    import runpy
    import threading
    import urllib.request
    from http.server import ThreadingHTTPServer

    monkeypatch.delenv("ALK_CHAT_TARGET_TIMEOUT_SECONDS", raising=False)
    monkeypatch.delenv("ALK_SUBPROCESS_TIMEOUT_SECONDS", raising=False)
    (tmp_path / "main.py").write_text("import time\ntime.sleep(120)\nprint('ok')\n")
    plan = resolve_environment_plan(
        tmp_path,
        _job(connector="auto"),
        contract_modality="chat",
        contract_interface_kind="command",
        contract_runtime={"command": ["python", "main.py"]},
    )
    agent = next(process for process in plan.processes if process.name == plan.control_service)
    for key, value in agent.environment.items():
        monkeypatch.setenv(key, value)
    bridge = tmp_path / "bridge.py"
    bridge.write_text(agent.run_command[-1], encoding="utf-8")
    handler = runpy.run_path(str(bridge))["Handler"]

    # Model the command's elapsed time without making the test wait two minutes.
    class FakePopen:
        def __init__(self, argv, **kwargs):
            self.argv = argv
            self.pid = 999999
            self.returncode = 0

        def communicate(self, input=None, timeout=None):
            if timeout is None or timeout < 120:
                raise subprocess.TimeoutExpired(self.argv, timeout or 0)
            return "ok\n", ""

        def kill(self):
            pass

    monkeypatch.setattr(subprocess, "Popen", FakePopen)
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        server.timeout = 5
        thread = threading.Thread(target=server.handle_request)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/invoke"
            with urllib.request.urlopen(url, data=b"{}", timeout=5) as response:
                assert response.status == 200
                assert json.load(response) == {"content": "ok"}
        finally:
            thread.join()


def test_chat_command_temp_file_compiles_without_env_placeholders_and_passes_preflight(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    pkg = source / "m2a"
    pkg.mkdir(parents=True)
    (source / "requirements.txt").write_text("\n", encoding="utf-8")
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "cli.py").write_text("print('ok')\n", encoding="utf-8")
    authoring = _authoring(tmp_path)
    interface = {
        "kind": "command",
        "protocol": "fi.alk",
        "command_input": {"mode": "temp_file", "filename": "transcript.txt"},
    }
    _write_chat_contract(
        authoring,
        command=["python", "-m", "m2a.cli", "run", "{{input_file}}"],
        interface=interface,
    )
    with sqlite3.connect(authoring / "world.sqlite") as database:
        database.execute("CREATE TABLE fixture (id TEXT PRIMARY KEY)")

    output = tmp_path / "bundle"
    manifest = author_bundle_v2(
        source=source,
        job=_job(connector="auto", metadata={"generic_harness_v1": True}),
        authoring=authoring,
        output=output,
    )

    agent = next(process for process in manifest.processes if process.name == "agent")
    assert agent.environment["ALK_SUBPROCESS_COMMAND"] == json.dumps(
        [".venv/bin/python", "-m", "m2a.cli", "run"]
    )
    assert json.loads(agent.environment["ALK_SUBPROCESS_INPUT"]) == {
        "mode": "temp_file",
        "arg_index": 4,
        "filename": "transcript.txt",
    }
    assert "{{" not in agent.environment["ALK_SUBPROCESS_COMMAND"]
    assert "{{" not in agent.environment["ALK_SUBPROCESS_INPUT"]
    sealed_contract = json.loads((output / "contract.json").read_text(encoding="utf-8"))
    assert sealed_contract["runtime"]["interface"] == interface
    preflight_bundle(output, manifest, parallelism=1, secret_refs={})


def test_chat_command_argv_compiles_middle_slot_index_and_passes_preflight(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "requirements.txt").write_text("\n", encoding="utf-8")
    (source / "cli.py").write_text("print('ok')\n", encoding="utf-8")
    authoring = _authoring(tmp_path)
    interface = {
        "kind": "command",
        "protocol": "fi.alk",
        "command_input": {"mode": "argv"},
    }
    _write_chat_contract(
        authoring,
        command=["python", "cli.py", "--prompt", "{{new_message_content}}", "--json"],
        interface=interface,
    )
    with sqlite3.connect(authoring / "world.sqlite") as database:
        database.execute("CREATE TABLE fixture (id TEXT PRIMARY KEY)")

    output = tmp_path / "bundle"
    manifest = author_bundle_v2(
        source=source,
        job=_job(connector="auto", metadata={"generic_harness_v1": True}),
        authoring=authoring,
        output=output,
    )

    agent = next(process for process in manifest.processes if process.name == "agent")
    assert agent.environment["ALK_SUBPROCESS_COMMAND"] == json.dumps(
        [".venv/bin/python", "cli.py", "--prompt", "--json"]
    )
    assert json.loads(agent.environment["ALK_SUBPROCESS_INPUT"]) == {
        "mode": "argv",
        "arg_index": 3,
    }
    preflight_bundle(output, manifest, parallelism=1, secret_refs={})


def test_chat_command_temp_file_shifts_arg_index_under_uv_and_rejects_launcher_slot(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    pkg = source / "m2a"
    pkg.mkdir(parents=True)
    (source / "pyproject.toml").write_text(
        '[project]\nname = "m2a"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    (source / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "cli.py").write_text("print('ok')\n", encoding="utf-8")
    runtime = {
        "execution": "native",
        "command": ["python", "-m", "m2a.cli", "run", "{{input_file}}"],
        "interface": {
            "kind": "command",
            "protocol": "fi.alk",
            "command_input": {"mode": "temp_file", "filename": "transcript.txt"},
        },
    }

    plan = resolve_environment_plan(
        source,
        _job(connector="auto", metadata={"generic_harness_v1": True}),
        contract_modality="chat",
        contract_interface_kind="command",
        contract_runtime=runtime,
    )
    agent = next(process for process in plan.processes if process.name == "agent")
    assert agent.environment["ALK_SUBPROCESS_COMMAND"] == json.dumps(
        ["uv", "run", "--no-sync", "python", "-m", "m2a.cli", "run"]
    )
    assert json.loads(agent.environment["ALK_SUBPROCESS_INPUT"]) == {
        "mode": "temp_file",
        "arg_index": 7,
        "filename": "transcript.txt",
    }

    hostile_runtime = {
        **runtime,
        "command": ["{{input_file}}", "run"],
    }
    with pytest.raises(BundleAuthorError, match="runtime_command_template_launcher_forbidden"):
        resolve_environment_plan(
            source,
            _job(connector="auto", metadata={"generic_harness_v1": True}),
            contract_modality="chat",
            contract_interface_kind="command",
            contract_runtime=hostile_runtime,
        )


@pytest.mark.parametrize(
    "source_text",
    [
        "print('target')\n",
        "from http.server import HTTPServer, BaseHTTPRequestHandler\n"
        "HTTPServer(('127.0.0.1', 9119), BaseHTTPRequestHandler).serve_forever()\n",
    ],
)
@pytest.mark.parametrize("interface_kind", [None, "callable"])
def test_chat_command_without_supported_interface_requires_runtime_repair(
    tmp_path: Path, source_text: str, interface_kind: str | None,
) -> None:
    from fi.alk.harness.authoring_runtime_validation import (
        RuntimeValidationError,
        _fallback_diagnostic,
        _needs_runtime_plan_repair,
    )

    source = tmp_path / "source"
    source.mkdir()
    (source / "requirements.txt").write_text("\n", encoding="utf-8")
    (source / "main.py").write_text(source_text, encoding="utf-8")
    authoring = _authoring(tmp_path)
    _write_chat_contract(
        authoring,
        command=["python", "main.py"],
        interface={
            "kind": interface_kind,
            "protocol": "fi.alk",
            "path": "",
            "health_path": "",
            "include_tools": True,
        } if interface_kind else None,
    )
    with sqlite3.connect(authoring / "world.sqlite") as database:
        database.execute("CREATE TABLE fixture (id TEXT PRIMARY KEY)")

    output = tmp_path / "bundle"
    with pytest.raises(
        BundleAuthorError, match="generated_runtime_entrypoint_ambiguous"
    ) as failure:
        author_bundle_v2(
            source=source,
            job=_job(connector="auto", metadata={"generic_harness_v1": True}),
            authoring=authoring,
            output=output,
        )
    diagnostic = _fallback_diagnostic(
        RuntimeValidationError("environment", str(failure.value))
    )
    assert diagnostic.code == "generated_runtime_plan_invalid"
    assert "chat" in diagnostic.redacted_message
    assert _needs_runtime_plan_repair((diagnostic,))
    assert not (output / "contract.json").exists()


def test_declared_langgraph_graph_compiles_without_agent_script(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("ALK_CHAT_TARGET_TIMEOUT_SECONDS", "180")
    source = tmp_path / "source"
    graph_source = source / "src" / "example" / "graph.py"
    graph_source.parent.mkdir(parents=True)
    graph_source.write_text("graph = object()\n", encoding="utf-8")
    (source / "pyproject.toml").write_text(
        '[project]\nname = "example"\nversion = "0.1"\n', encoding="utf-8"
    )
    (source / "langgraph.json").write_text(
        json.dumps({"graphs": {"Example": "./src/example/graph.py:graph"}}),
        encoding="utf-8",
    )
    (source / ".env.example").write_text("UNUSED_PROVIDER_API_KEY=your-key\n")
    authoring = _authoring(tmp_path)
    _write_chat_contract(authoring, command=[])
    with sqlite3.connect(authoring / "world.sqlite") as database:
        database.execute("CREATE TABLE fixture (id TEXT PRIMARY KEY)")

    output = tmp_path / "bundle"
    manifest = author_bundle_v2(
        source=source,
        job=_job(connector="auto", metadata={"generic_harness_v1": True}),
        authoring=authoring,
        output=output,
    )

    agent = next(process for process in manifest.processes if process.name == "agent")
    assert agent.environment["ALK_LANGGRAPH_ENTRYPOINT"] == "src/example/graph.py:graph"
    assert float(agent.environment["ALK_LANGGRAPH_TIMEOUT_SECONDS"]) == 179
    assert agent.fixed_port is None
    assert "ThreadingHTTPServer" in agent.run_command[-1]
    sealed_contract = json.loads((output / "contract.json").read_text())
    assert sealed_contract["runtime"]["interface"]["kind"] == "callable"


def _graph_plan(
    tmp_path: Path,
    *,
    modality: str = "chat",
    runtime: dict | None = None,
    kind: str = "callable",
    agent="",
):
    source = tmp_path / "graph"
    source.mkdir()
    (source / "graph.py").write_text("graph = object()\n", encoding="utf-8")
    (source / "requirements.txt").write_text(
        "langgraph\ncrewai==1.15.33\n", encoding="utf-8"
    )
    (source / "langgraph.json").write_text(
        json.dumps({"graphs": {"Example": "./graph.py:graph"}}), encoding="utf-8"
    )
    if agent:
        (source / "agent.py").write_text(agent, encoding="utf-8")
    return resolve_environment_plan(
        source,
        _job(connector="auto"),
        contract_runtime=runtime or {"language": "python"},
        contract_interface_kind=kind,
        contract_modality=modality,
    )


def test_a_graph_agent_with_no_command_has_its_spans_switched_on_once(
    tmp_path: Path,
) -> None:
    plan = _graph_plan(tmp_path)
    control = _control(plan)

    assert "ALK_LANGGRAPH_ENTRYPOINT" in control.environment
    assert {
        k: control.environment.get(k) for k in _CALLBACK_SPAN_ENVIRONMENT
    } == _CALLBACK_SPAN_ENVIRONMENT
    assert control.build_commands.count(framework_instrumentation_command()) == 1
    assert control.build_commands[-1] == framework_instrumentation_command()
    # The observer that writes calls of its own stays off, and the tracer keeps what it watched.
    assert "ALK_CREWAI_TOOL_TRACE" not in control.environment
    assert not _observed_by_frameworks(plan.processes)


def test_a_graph_bundle_tells_the_reader_to_join_its_spans_as_a_callback_bundle_s(
    tmp_path: Path,
) -> None:
    from types import SimpleNamespace

    from fi.alk.harness import call_runner
    from fi.alk.harness.process_runtime import ProcessRuntimeProvider

    plan = _graph_plan(tmp_path)
    provider = object.__new__(ProcessRuntimeProvider)
    provider._manifest = SimpleNamespace(
        processes=list(plan.processes),
        runtime=SimpleNamespace(control_service=plan.control_service),
    )
    provider._context = SimpleNamespace(
        work_directory=tmp_path, dispatch_id="", job_id="job-1"
    )

    assert (
        provider._control_metadata(0)["tool_spans_join"]
        == call_runner.SPANS_INTO_AN_EMPTY_LIST
    )


def test_a_voice_graph_agent_gets_no_span_switch(tmp_path: Path) -> None:
    plan = _graph_plan(tmp_path, modality="voice", agent="print('x')\n")

    assert all(
        "ALK_TOOL_SPANS_JOIN" not in (getattr(p, "environment", None) or {})
        for p in plan.processes
    )


def test_a_graph_folder_s_agent_with_a_command_keeps_kit_devs_reading(
    tmp_path: Path,
) -> None:
    plan = _graph_plan(
        tmp_path,
        kind="command",
        agent="print('x')\n",
        runtime={
            "language": "python",
            "execution": "native",
            "command": ["python", "agent.py"],
        },
    )

    assert "ALK_LANGGRAPH_ENTRYPOINT" not in _control(plan).environment
    assert "ALK_TOOL_SPANS_JOIN" not in _control(plan).environment


_ONE_GRAPH = {"graphs": {"support_desk": "./agent.py:graph"}}
# A command a reading wrote beside a callable interface, which starts no chat interface at all.
_FILLER_COMMAND = ["python", "-m", "langgraph_cli", "--help"]


def _graph_app(
    root: Path, config: dict[str, object] | None, files: dict[str, str] | None = None
) -> Path:
    """A LangGraph app as uploads ship it: no agent_callback, no langgraph-cli installed, and
    ``config`` as its langgraph.json (None for none)."""
    root.mkdir()
    (root / "requirements.txt").write_text("langgraph\n", encoding="utf-8")
    (root / "agent.py").write_text("graph = object()\n", encoding="utf-8")
    if config is not None:
        (root / "langgraph.json").write_text(json.dumps(config), encoding="utf-8")
    for name, text in (files or {}).items():
        (root / name).write_text(text, encoding="utf-8")
    return root


def _callable_with_command_bundle(tmp_path: Path, source: Path, **runtime: object):
    authoring = _authoring(tmp_path)
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "modality": "chat",
                "runtime": {
                    "language": "python",
                    "command": _FILLER_COMMAND,
                    "interface": {
                        "kind": "callable",
                        "protocol": "fi.alk",
                        "include_tools": True,
                    },
                    **runtime,
                },
                "data_store": {"kind": "none"},
                "tools": [],
            }
        ),
        encoding="utf-8",
    )
    with sqlite3.connect(authoring / "world.sqlite") as database:
        database.execute("CREATE TABLE fixture (id TEXT PRIMARY KEY)")
    output = tmp_path / "bundle"
    manifest = author_bundle_v2(
        source=source,
        job=_job(connector="auto", metadata={"generic_harness_v1": True}),
        authoring=authoring,
        output=output,
    )
    return manifest, output


def test_callable_with_a_filler_command_serves_the_declared_langgraph_graph(
    tmp_path: Path,
) -> None:
    source = _graph_app(tmp_path / "source", _ONE_GRAPH)

    manifest, output = _callable_with_command_bundle(tmp_path, source)

    agent = _agent_of(manifest)
    assert agent.environment["ALK_LANGGRAPH_ENTRYPOINT"] == "agent.py:graph"
    assert "ALK_CALLBACK_ENTRYPOINT" not in agent.environment
    runtime = _sealed(output)["runtime"]
    assert runtime["command"] == []
    assert runtime["interface"]["kind"] == "callable"
    assert runtime["interface"]["protocol"] == "fi.alk"
    assert runtime["interface"]["include_tools"] is False


def test_callable_with_a_filler_command_and_native_execution_seals_auto(
    tmp_path: Path,
) -> None:
    source = _graph_app(tmp_path / "source", _ONE_GRAPH)

    manifest, output = _callable_with_command_bundle(tmp_path, source, execution="native")

    assert _agent_of(manifest).environment["ALK_LANGGRAPH_ENTRYPOINT"] == "agent.py:graph"
    runtime = _sealed(output)["runtime"]
    assert runtime["execution"] == "auto"
    assert runtime["command"] == []


def test_callable_graph_route_keeps_the_sources_tool_service(tmp_path: Path) -> None:
    source = _graph_app(
        tmp_path / "source", _ONE_GRAPH, files={"ops.py": "print('tools')\n"}
    )
    service = {
        "command": ["python", "ops.py", "--port", "8787"],
        "port": 8787,
        "url_environment": "NORTHWIND_API_URL",
    }

    manifest, output = _callable_with_command_bundle(
        tmp_path, source, execution="native", tool_service=service
    )

    assert {"agent", "tools-api", "tool-proxy"} <= {
        process.name for process in manifest.processes
    }
    assert manifest.capabilities["tools_api"].service == "tools-api"
    agent = _agent_of(manifest)
    assert agent.environment["ALK_LANGGRAPH_ENTRYPOINT"] == "agent.py:graph"
    assert agent.environment["NORTHWIND_API_URL"] == "{{TOOLS_API_URL}}"
    runtime = _sealed(output)["runtime"]
    assert runtime["tool_service"] == service
    assert runtime["command"] == [] and runtime["execution"] == "auto"


@pytest.mark.parametrize(
    "config",
    [
        pytest.param(None, id="no-langgraph-json"),
        pytest.param(
            {"graphs": {"a": "./agent.py:graph", "b": "./agent.py:graph"}}, id="two-graphs"
        ),
        pytest.param({**_ONE_GRAPH, "http": {"app": "./agent.py:app"}}, id="http-key"),
    ],
)
def test_callable_with_a_command_and_no_servable_graph_is_still_refused(
    tmp_path: Path, config: dict[str, object] | None
) -> None:
    source = _graph_app(tmp_path / "source", config)

    with pytest.raises(
        BundleAuthorError, match="generated_runtime_entrypoint_ambiguous"
    ) as failure:
        _callable_with_command_bundle(tmp_path, source)

    assert "langgraph.json" in str(failure.value)
    assert "runtime.command" in str(failure.value)
    assert not (tmp_path / "bundle" / "contract.json").exists()


def test_callable_with_an_explicit_entrypoint_is_not_replaced_by_the_graph(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.bundle_author_v2 import _callable_graph_without_callback

    source = _graph_app(tmp_path / "source", _ONE_GRAPH)
    runtime = {
        "language": "python",
        "command": _FILLER_COMMAND,
        "interface": {"kind": "callable", "protocol": "fi.alk"},
    }

    assert _callable_graph_without_callback(source, source, runtime) is not None
    explicit = {
        **runtime,
        "interface": {**runtime["interface"], "entrypoint": "agent:graph"},
    }
    assert _callable_graph_without_callback(source, source, explicit) is None


def test_langgraph_graph_outside_source_is_rejected(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "langgraph.json").write_text(
        json.dumps({"graphs": {"Unsafe": "../outside.py:graph"}}), encoding="utf-8"
    )
    with pytest.raises(BundleAuthorError, match="langgraph_graph_invalid"):
        resolve_environment_plan(
            source,
            _job(connector="auto"),
            contract_modality="chat",
            contract_runtime={},
        )


def test_a_langgraphjs_graph_is_not_a_python_graph(tmp_path: Path) -> None:
    from fi.alk.harness.bundle_author_v2 import _langgraph_entrypoint

    def config(graphs: dict) -> None:
        (tmp_path / "langgraph.json").write_text(
            json.dumps({"node_version": "20", "graphs": graphs}), encoding="utf-8"
        )

    for declaration in (
        "./src/react_agent/graph.ts:graph",
        "./src/graph.mjs:graph",
        "./src/graph.js:graph",
    ):
        config({"agent": declaration})
        assert _langgraph_entrypoint(tmp_path) is None
    config({"a": "./src/a.ts:graph", "b": "./src/b.ts:graph"})
    assert _langgraph_entrypoint(tmp_path) is None
    config({"a": "./a.py:graph", "b": "./src/b.ts:graph"})
    with pytest.raises(BundleAuthorError, match="langgraph_graph_ambiguous"):
        _langgraph_entrypoint(tmp_path)
    config({"agent": "./graph.rb:graph"})
    with pytest.raises(BundleAuthorError, match="langgraph_graph_invalid"):
        _langgraph_entrypoint(tmp_path)


def test_nested_script_runtime_uses_project_environment_without_agent_py(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    (source / "src" / "package").mkdir(parents=True)
    (source / "pyproject.toml").write_text(
        "[project]\nname='target'\nversion='1'\n"
        "[project.scripts]\nkickoff='package.main:main'\n",
        encoding="utf-8",
    )
    (source / "src" / "package" / "main.py").write_text(
        "def main():\n    print('target')\n",
        encoding="utf-8",
    )
    authoring = _authoring(tmp_path)
    _write_chat_contract(authoring, command=["kickoff"], workdir="src")

    plan = resolve_environment_plan(
        source,
        _job(connector="auto"),
        contract_modality="chat",
        contract_interface_kind="command",
        contract_runtime={"command": ["kickoff"], "workdir": "src"},
    )

    agent = next(process for process in plan.processes if process.name == "agent")
    assert agent.working_directory == "."
    assert agent.environment["ALK_SUBPROCESS_COMMAND"] == json.dumps(
        ["uv", "run", "--no-sync", "kickoff"]
    )
    assert "ThreadingHTTPServer" in agent.run_command[-1]


def test_agent_entrypoint_discovery_ignores_generated_virtualenv(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    (source / "app").mkdir(parents=True)
    (source / "app" / "agent.py").write_text("print('target')\n")
    dependency = source / ".venv" / "lib" / "site-packages" / "other"
    dependency.mkdir(parents=True)
    (dependency / "agent.py").write_text("print('dependency')\n")

    plan = resolve_environment_plan(
        source,
        _job(connector="auto"),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime={"command": [], "workdir": ""},
    )

    agent = next(process for process in plan.processes if process.name == "agent")
    assert agent.working_directory == "app"
    assert "agent.py" in agent.run_command


def test_http_runtime_uses_dockerfile_cmd_when_contract_omits_command(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    (source / "app").mkdir(parents=True)
    (source / "app" / "agent.py").write_text("print('not the server')\n")
    (source / "app" / "server.py").write_text("app = object()\n")
    (source / "Dockerfile").write_text(
        'FROM python:3.12\nCMD ["uv", "run", "uvicorn", "app.server:app", '
        '"--host", "0.0.0.0", "--port", "8080"]\n'
    )

    plan = resolve_environment_plan(
        source,
        _job(connector="auto"),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime={"command": [], "interface": {"kind": "http", "port": 8080}},
    )

    agent = next(process for process in plan.processes if process.name == "agent")
    assert agent.working_directory == "."
    assert agent.run_command[:4] == ["uv", "run", "uvicorn", "app.server:app"]


def test_declared_http_runtime_uses_contract_command_port_and_health(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    (source / "app").mkdir(parents=True)
    (source / "pyproject.toml").write_text(
        "[project]\nname='target'\nversion='1'\n", encoding="utf-8"
    )
    (source / "app" / "server.py").write_text("app = object()\n", encoding="utf-8")
    runtime = {
        "command": [
            "uv",
            "run",
            "uvicorn",
            "app.server:app",
            "--host",
            "0.0.0.0",
            "--port",
            "9090",
        ],
        "workdir": ".",
        "interface": {
            "kind": "http",
            "protocol": "custom",
            "path": "/invoke",
            "health_path": "/docs",
            "port": 9090,
        },
    }

    plan = resolve_environment_plan(
        source,
        _job(connector="auto"),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime=runtime,
    )

    agent = next(process for process in plan.processes if process.name == "agent")
    assert agent.working_directory == "."
    assert agent.run_command == runtime["command"]
    assert agent.fixed_port == 9090
    assert agent.environment["PORT"] == "{{PORT_agent}}"
    readiness = next(
        item for item in plan.readiness if item.capability == "target_http"
    )
    assert readiness.path == "/docs"


_PLAIN_HTTP_RUNTIME = {
    "language": "python",
    "command": ["python", "agent.py"],
    "workdir": ".",
    "interface": {
        "kind": "http",
        "protocol": "openai_chat",
        "path": "/chat",
        "health_path": "/health",
        "port": 8080,
    },
}


def _plain_http_agent(source: Path, files: dict[str, str]):
    for name, text in {"agent.py": "", **files}.items():
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    plan = resolve_environment_plan(
        source,
        _job(connector="auto"),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime=_PLAIN_HTTP_RUNTIME,
    )
    return next(process for process in plan.processes if process.name == "agent")


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("agent.py", 'port = int(os.environ.get("PORT", "8080"))\n'),
        ("agent.py", "port = int(os.environ['PORT'])\n"),
        ("agent.py", 'port = int(os.getenv("PORT", 8080))\n'),
        ("app/server.py", 'port = os.environ.get(\n    "PORT",\n    "8080",\n)\n'),
        ("server.ts", "const port = Number(process.env.PORT ?? 8080);\n"),
        ("server.ts", "const port = Number(Bun.env.PORT ?? 8080);\n"),
    ],
)
def test_http_agent_that_reads_port_has_no_fixed_port(
    tmp_path: Path, name: str, text: str
) -> None:
    agent = _plain_http_agent(tmp_path / "source", {name: text})
    assert agent.fixed_port is None
    assert agent.environment["PORT"] == "{{PORT_agent}}"
    assert agent.started_check is not None and agent.started_check.port is True


@pytest.mark.parametrize(
    "files",
    [
        {"agent.py": 'ThreadingHTTPServer(("0.0.0.0", 8080), Handler)\n'},
        {"agent.py": 'db_port = os.environ.get("DB_PORT", "5432")\n'},
        {"agent.py": "port = process.env.PORT_ADMIN\n"},
        {".venv/lib/uvicorn.py": 'port = os.environ.get("PORT")\n'},
        {"node_modules/server.js": "const port = process.env.PORT;\n"},
    ],
)
def test_http_agent_without_a_port_read_keeps_its_fixed_port(
    tmp_path: Path, files: dict[str, str]
) -> None:
    assert _plain_http_agent(tmp_path / "source", files).fixed_port == 8080


def test_http_agent_that_reads_port_passes_preflight_at_several_worlds(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text(
        'port = int(os.environ.get("PORT", "8080"))\n', encoding="utf-8"
    )
    authoring = _authoring(tmp_path)
    _write_chat_contract(
        authoring,
        command=_PLAIN_HTTP_RUNTIME["command"],
        interface=_PLAIN_HTTP_RUNTIME["interface"],
    )
    output = tmp_path / "bundle"
    job = _job(connector="auto")

    bundle = author_bundle_v2(
        source=source, job=job, authoring=authoring, output=output
    )

    preflight_bundle(
        output,
        load_bundle_v2(output),
        parallelism=4,
        secret_refs={
            alias: ref.purpose for alias, ref in job.agent.secret_refs.items()
        },
    )
    plan = plan_ports(bundle, instances=4)
    assert plan.effective_instances == 4
    assert plan.degraded_reason is None
    assert plan.port_for("agent", 0) != plan.port_for("agent", 1)


@pytest.mark.parametrize(
    ("extra_env", "filename", "source_body", "cmd"),
    [
        (
            "",
            "agent/server.py",
            'import os\nPORT = int(os.environ.get("AGENT_PORT", os.environ.get("PORT", "8080")))\n',
            ["python", "-m", "agent.server"],
        ),
        (
            "",
            "agent/server.py",
            'import os\nPORT = int(os.environ.get("PORT") or os.environ.get("AGENT_PORT") or "8080")\n',
            ["python", "-m", "agent.server"],
        ),
        (
            "",
            "agent/server.py",
            'import os\nPORT = int(os.environ.get("AGENT_PORT", "8080"))\n',
            ["python", "-m", "agent.server"],
        ),
        (
            "ENV AGENT_HOST=0.0.0.0\n",
            "agent/server.py",
            'import os\nPORT = int(os.environ.get("AGENT_PORT", os.environ.get("PORT", "8080")))\n',
            ["python", "-m", "agent.server"],
        ),
        (
            "ENV AGENT_HOST=::1\n",
            "agent/server.py",
            'import os\nPORT = int(os.environ.get("AGENT_PORT", os.environ.get("PORT", "8080")))\n',
            ["python", "-m", "agent.server"],
        ),
        (
            "ENV AGENT_HOST=[::]\n",
            "agent/server.py",
            'import os\nPORT = int(os.environ.get("AGENT_PORT", os.environ.get("PORT", "8080")))\n',
            ["python", "-m", "agent.server"],
        ),
        (
            "ENV AGENT_HOST=127.0.1.1\n",
            "agent/server.py",
            'import os\nPORT = int(os.environ.get("AGENT_PORT", os.environ.get("PORT", "8080")))\n',
            ["python", "-m", "agent.server"],
        ),
        (
            "ENV AGENT_URL=http://localhost:8080\n",
            "agent/server.py",
            'import os\nPORT = int(os.environ.get("AGENT_PORT", os.environ.get("PORT", "8080")))\n',
            ["python", "-m", "agent.server"],
        ),
        (
            "ENV AGENT_URL=http://[::1]:8080\n",
            "agent/server.py",
            'import os\nPORT = int(os.environ.get("AGENT_PORT", os.environ.get("PORT", "8080")))\n',
            ["python", "-m", "agent.server"],
        ),
        (
            "ENV AGENT_URL=localhost:8080\n",
            "agent/server.py",
            'import os\nPORT = int(os.environ.get("AGENT_PORT", os.environ.get("PORT", "8080")))\n',
            ["python", "-m", "agent.server"],
        ),
        (
            "ENV AGENT_URL=0.0.0.0:8080\n",
            "agent/server.py",
            'import os\nPORT = int(os.environ.get("AGENT_PORT", os.environ.get("PORT", "8080")))\n',
            ["python", "-m", "agent.server"],
        ),
        (
            "ENV AGENT_URL=127.0.0.1:8080\n",
            "agent/server.py",
            'import os\nPORT = int(os.environ.get("AGENT_PORT", os.environ.get("PORT", "8080")))\n',
            ["python", "-m", "agent.server"],
        ),
        (
            "ENV AGENT_URL=[::1]:8080\n",
            "agent/server.py",
            'import os\nPORT = int(os.environ.get("AGENT_PORT", os.environ.get("PORT", "8080")))\n',
            ["python", "-m", "agent.server"],
        ),
        (
            "",
            "server.js",
            "const port = Number(process.env.AGENT_PORT || process.env.PORT || 8080);\n",
            ["node", "server.js"],
        ),
        (
            "",
            "server.js",
            'const port = Number(process.env["AGENT_PORT"] || process.env["PORT"] || 8080);\n',
            ["node", "server.js"],
        ),
        (
            "",
            "server.ts",
            "const port = Number(Deno.env.get('AGENT_PORT') || Deno.env.get('PORT') || 8080);\n",
            ["deno", "run", "server.ts"],
        ),
    ],
)
def test_http_agent_wires_read_port_alias_to_world_placeholder_and_keeps_parallelism(
    tmp_path: Path, extra_env: str, filename: str, source_body: str, cmd: list[str]
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    entry_path = source / filename
    entry_path.parent.mkdir(parents=True, exist_ok=True)
    if filename.endswith(".py"):
        (source / "requirements.txt").write_text("langgraph\n", encoding="utf-8")
        (source / "agent/__init__.py").write_text("", encoding="utf-8")
    else:
        (source / "package.json").write_text('{"name":"agent"}\n', encoding="utf-8")
        (source / "package-lock.json").write_text('{"lockfileVersion": 3}', encoding="utf-8")
    entry_path.write_text(source_body, encoding="utf-8")
    (source / "Dockerfile").write_text(
        f"FROM python:3.12\n{extra_env}ENV AGENT_PORT=8080\nCMD {json.dumps(cmd)}\n",
        encoding="utf-8",
    )
    authoring = _authoring(tmp_path)
    _write_chat_contract(
        authoring,
        command=cmd,
        language="python" if filename.endswith(".py") else "node",
        interface=_PLAIN_HTTP_RUNTIME["interface"],
    )
    output = tmp_path / "bundle"
    bundle = author_bundle_v2(
        source=source, job=_job(connector="auto"), authoring=authoring, output=output
    )
    agent = next(p for p in bundle.processes if p.name == "agent")
    assert agent.fixed_port is None
    assert agent.environment["PORT"] == "{{PORT_agent}}"
    assert agent.environment["AGENT_PORT"] == "{{PORT_agent}}"
    plan = plan_ports(load_bundle_v2(output), instances=2)
    assert plan.effective_instances == 2
    assert plan.degraded_reason is None
    assert plan.port_for("agent", 0) != plan.port_for("agent", 1)


def test_http_agent_ignores_non_port_unused_and_mismatched_env_vars_for_port_wiring(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "Dockerfile").write_text(
        (
            "FROM python:3.12\n"
            "ENV MAX_RETRIES=8080\n"
            "ENV UNUSED_PORT=8080\n"
            "ENV OTHER_PORT=9090\n"
            "ENV TOOLS_PORT=8080\n"
            "ENV TOOLS_HOST=tools\n"
            "ENV API_PORT=8080\n"
            "ENV API_URL=http://api:8080\n"
            "ENV SVC_PORT=8080\n"
            "ENV SVC_URL=svc:8080\n"
            "ENV PEER_PORT=8080\n"
            "ENV PEER_URL=peer\n"
            "ENV BAD1_PORT=8080\n"
            "ENV BAD1_URL=http://[::1\n"
            "ENV BAD2_PORT=8080\n"
            "ENV BAD2_URL=http://[zz]:8080\n"
            "ENV COMMENTED_PORT=8080\n"
            'CMD ["python", "agent.py"]\n'
        ),
        encoding="utf-8",
    )
    agent = _plain_http_agent(
        source,
        {
            "agent.py": (
                "import os\n"
                'retries = int(os.environ.get("MAX_RETRIES", "8080"))\n'
                'other = int(os.environ.get("OTHER_PORT", "9090"))\n'
                'tools = int(os.environ.get("TOOLS_PORT", "8080"))\n'
                'api = int(os.environ.get("API_PORT", "8080"))\n'
                'svc = int(os.environ.get("SVC_PORT", "8080"))\n'
                'peer = int(os.environ.get("PEER_PORT", "8080"))\n'
                'bad1 = int(os.environ.get("BAD1_PORT", "8080"))\n'
                'bad2 = int(os.environ.get("BAD2_PORT", "8080"))\n'
                '# ignored = int(os.environ.get("COMMENTED_PORT", "8080"))\n'
                'port = int(os.environ.get("PORT", "8080"))\n'
            )
        },
    )
    assert agent.fixed_port is None
    assert agent.environment["PORT"] == "{{PORT_agent}}"
    assert agent.environment["MAX_RETRIES"] == "8080"
    assert agent.environment["UNUSED_PORT"] == "8080"
    assert agent.environment["OTHER_PORT"] == "9090"
    assert agent.environment["TOOLS_PORT"] == "8080"
    assert agent.environment["API_PORT"] == "8080"
    assert agent.environment["SVC_PORT"] == "8080"
    assert agent.environment["PEER_PORT"] == "8080"
    assert agent.environment["BAD1_PORT"] == "8080"
    assert agent.environment["BAD2_PORT"] == "8080"
    assert agent.environment["COMMENTED_PORT"] == "8080"

    # Unset AGENT_PORT with AGENT_PORT -> PORT fallback clears fixed_port and wires PORT.
    unset_agent = _plain_http_agent(
        tmp_path / "unset_alt",
        {
            "agent.py": 'import os\nPORT = int(os.environ.get("AGENT_PORT", os.environ.get("PORT", "8080")))\n'
        },
    )
    assert unset_agent.fixed_port is None
    assert unset_agent.environment["PORT"] == "{{PORT_agent}}"

    # Hard-coded port reader keeps fixed_port even if AGENT_PORT=8080 is declared in Dockerfile.
    hardcoded = tmp_path / "hardcoded"
    hardcoded.mkdir()
    (hardcoded / "Dockerfile").write_text(
        'FROM python:3.12\nENV AGENT_PORT=8080\nCMD ["python", "agent.py"]\n',
        encoding="utf-8",
    )
    fixed_agent = _plain_http_agent(hardcoded, {"agent.py": "PORT = 8080\n"})
    assert fixed_agent.fixed_port == 8080
    assert fixed_agent.environment["AGENT_PORT"] == "8080"

    # Literal PORT-only detection preserves dev _reads_port_from_environment behavior.
    dev_port_parity = _plain_http_agent(
        tmp_path / "dev_port_parity",
        {"server.js": 'const p = Number(process.env["PORT"] || 8080);\n'},
    )
    assert dev_port_parity.fixed_port == 8080


@pytest.mark.parametrize("declare_mount_root", [False, True])
def test_declared_http_runtime_selects_gpt_researcher_compose_backend(
    tmp_path: Path, monkeypatch, declare_mount_root: bool
) -> None:
    fixture = Path(__file__).parents[1] / "fixtures" / "gpt_researcher_compose.yml"
    shutil.copyfile(fixture, tmp_path / "docker-compose.yml")
    (tmp_path / "Dockerfile").write_text(
        "FROM python:3.12\nCMD uvicorn main:app --port 8000\n"
    )
    (tmp_path / "main.py").write_text("print('server')\n")
    monkeypatch.setenv("PWD", "/ambient-private")
    if declare_mount_root:
        (tmp_path / "alk.yaml").write_text(
            'schema_version: "1"\nruntime:\n  environment:\n    PWD: "."\n'
        )
    else:
        with pytest.raises(
            BundleAuthorError, match="compose_structural_configuration_missing: PWD"
        ):
            resolve_environment_plan(
                tmp_path,
                _job(connector="auto"),
                contract_modality="chat",
                contract_interface_kind="http",
                contract_runtime={
                    "command": ["python", "main.py"],
                    "interface": {"kind": "http", "port": 8000, "health_path": "/"},
                },
            )
        return
    plan = resolve_environment_plan(
        tmp_path,
        _job(connector="auto"),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime={
            "command": ["python", "main.py"],
            "interface": {"kind": "http", "port": 8000, "health_path": "/"},
        },
    )
    assert plan.control_service == "gpt-researcher"
    assert [process.name for process in plan.processes] == [
        "world-db",
        "gpt-researcher",
    ]
    agent = plan.processes[1]
    assert agent.environment["PWD"] == "."
    assert agent.run_command == ["python", "main.py"]
    assert agent.fixed_port == 8000
    assert plan.capabilities["target_http"].container_port == 8000
    assert (
        next(
            probe for probe in plan.readiness if probe.capability == "target_http"
        ).path
        == "/"
    )


@pytest.mark.parametrize("command", [[], ["python", "agent.py", "start"]])
def test_voice_runtime_with_http_health_interface_keeps_worker_entrypoint(
    tmp_path: Path, command: list[str]
) -> None:
    (tmp_path / "agent.py").write_text("print('worker')\n")
    plan = resolve_environment_plan(
        tmp_path,
        _job(connector="livekit"),
        contract_modality="voice",
        contract_interface_kind="http",
        contract_runtime={
            "workdir": ".",
            "command": command,
            "interface": {"kind": "http", "port": 8081},
        },
    )
    agent = next(process for process in plan.processes if process.name == "agent")
    assert "agent.py" in agent.run_command
    assert agent.started_check.log_marker == "registered worker"


def test_http_workspace_requires_native_command_before_selecting_internal_agent(
    tmp_path: Path,
) -> None:
    backend = tmp_path / "backend"
    harness = backend / "packages" / "harness"
    extension = backend / "packages" / "extension-api"
    harness.mkdir(parents=True)
    extension.mkdir()
    (backend / "pyproject.toml").write_text(
        "[project]\nname='gateway'\nversion='1'\n"
        "[tool.uv.workspace]\nmembers=['packages/harness', 'packages/extension-api']\n"
    )
    (backend / "uv.lock").write_text("version = 1\n")
    (harness / "pyproject.toml").write_text("[project]\nname='harness'\nversion='1'\n")
    (extension / "pyproject.toml").write_text(
        "[project]\nname='extension-api'\nversion='1'\n"
    )
    (harness / "agent.py").write_text("agent = object()\n")
    runtime = {
        "workdir": "backend",
        "command": [],
        "interface": {"kind": "http", "port": 8001, "health_path": "/health"},
    }
    with pytest.raises(BundleAuthorError, match="runtime_http_command_missing"):
        resolve_environment_plan(
            tmp_path,
            _job(connector="auto"),
            contract_modality="chat",
            contract_interface_kind="http",
            contract_runtime=runtime,
        )

    runtime["command"] = ["uv", "run", "--no-sync", "uvicorn", "app.gateway.app:app"]
    plan = resolve_environment_plan(
        tmp_path,
        _job(connector="auto"),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime=runtime,
    )
    agent = next(process for process in plan.processes if process.name == "agent")
    assert agent.working_directory == "backend"
    assert agent.run_command == runtime["command"]
    assert "--locked" in agent.build_commands[0][-1]
    assert (
        tmp_path / agent.working_directory / "packages/harness/pyproject.toml"
    ).is_file()
    assert (
        tmp_path / agent.working_directory / "packages/extension-api/pyproject.toml"
    ).is_file()


def test_runtime_config_and_directory_outside_process_source_include_path_context(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    backend = repo / "backend"
    backend.mkdir(parents=True)
    (backend / "pyproject.toml").write_text("[project]\nname='svc'\nversion='1'\n")
    (backend / "uv.lock").write_text("version = 1\n")
    (backend / "app.py").write_text("app = object()\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    (repo / "state").symlink_to(outside)

    base_runtime = {
        "workdir": "backend",
        "command": ["uv", "run", "--no-sync", "uvicorn", "app:app"],
        "interface": {"kind": "http", "port": 8001, "health_path": "/health"},
    }

    with pytest.raises(
        BundleAuthorError,
        match=r"^runtime_config_outside_process_source: \.env is outside process working_directory backend",
    ) as cfg_exc:
        resolve_environment_plan(
            repo,
            _job(connector="auto"),
            contract_modality="chat",
            contract_interface_kind="http",
            contract_runtime={
                **base_runtime,
                "config_files": {".env": {"format": "dotenv", "values": {"FOO": "bar"}}},
            },
        )
    assert str(cfg_exc.value).split(":", 1)[0] == "runtime_config_outside_process_source"

    with pytest.raises(
        BundleAuthorError,
        match=r"^runtime_directory_outside_process_source: state is outside process working_directory backend",
    ) as dir_exc:
        resolve_environment_plan(
            repo,
            _job(connector="auto"),
            contract_modality="chat",
            contract_interface_kind="http",
            contract_runtime={
                **base_runtime,
                "directories": ["state"],
            },
        )
    assert str(dir_exc.value).split(":", 1)[0] == "runtime_directory_outside_process_source"


def test_declared_compose_runtime_keeps_transitive_dependencies(tmp_path: Path) -> None:
    (tmp_path / "Dockerfile").write_text(
        'FROM python:3.12\nCMD ["python", "main.py"]\n'
    )
    (tmp_path / "docker-compose.yml").write_text(
        "services:\n"
        "  backend:\n    build: .\n    ports: [{target: 8000, published: 8000}]\n"
        "    depends_on: {cache: {condition: service_started}}\n"
        "  cache:\n    image: redis:7\n    depends_on: [postgres]\n"
        "  postgres:\n    image: postgres:16\n"
        "  unrelated:\n    image: unsupported:latest\n"
    )
    plan = resolve_environment_plan(
        tmp_path,
        _job(connector="auto"),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime={
            "command": ["python", "main.py"],
            "interface": {"kind": "http", "port": 8000},
        },
    )
    assert {process.name for process in plan.processes} == {
        "world-db",
        "cache",
        "backend",
    }
    assert next(
        process for process in plan.processes if process.name == "backend"
    ).depends_on == ["cache"]


@pytest.mark.parametrize(
    ("postgres_image", "redis_image", "redis_version"),
    [
        ("postgres", "redis", "7"),
        ("registry.example/team/postgres:16", "bitnami/redis:7-alpine", "7"),
    ],
)
def test_declared_compose_runtime_accepts_catalog_images_without_a_tag_or_with_a_namespace(
    tmp_path: Path,
    postgres_image: str,
    redis_image: str,
    redis_version: str,
) -> None:
    (tmp_path / "Dockerfile").write_text(
        'FROM python:3.12\nCMD ["python", "main.py"]\n'
    )
    (tmp_path / "docker-compose.yml").write_text(
        "services:\n"
        "  backend:\n    build: .\n    ports: ['8000:8000']\n"
        "    depends_on: [cache, postgres]\n"
        f"  cache:\n    image: {redis_image}\n"
        f"  postgres:\n    image: {postgres_image}\n"
    )

    plan = resolve_environment_plan(
        tmp_path,
        _job(connector="auto"),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime={
            "command": ["python", "main.py"],
            "interface": {"kind": "http", "port": 8000},
        },
    )

    cache = next(process for process in plan.processes if process.name == "cache")
    assert cache.version == redis_version
    assert {process.name for process in plan.processes} == {
        "world-db",
        "cache",
        "backend",
    }


@pytest.mark.parametrize("ports", ["8000:8000", "8001:8001", "8000:8000/udp"])
def test_declared_compose_runtime_rejects_ambiguous_or_missing_match(
    tmp_path: Path, ports: str
) -> None:
    (tmp_path / "docker-compose.yml").write_text(
        "services:\n"
        f"  first:\n    build: .\n    ports: ['{ports}']\n"
        f"  second:\n    build: .\n    ports: ['{ports}']\n"
    )
    with pytest.raises(BundleAuthorError, match="control_service_ambiguous"):
        resolve_environment_plan(
            tmp_path,
            _job(connector="auto"),
            contract_modality="chat",
            contract_interface_kind="http",
            contract_runtime={
                "command": ["python", "main.py"],
                "interface": {"kind": "http", "port": 8000},
            },
        )


@pytest.mark.parametrize(
    ("dependency", "error"),
    [
        ("depends_on: [missing]", "compose_dependency_missing"),
        ("depends_on: worker", "compose_dependency_invalid"),
        ("depends_on: [{worker: {}}]", "compose_dependency_invalid"),
        ("links: [worker]", "compose_dependency_unsupported"),
        ("volumes_from: [worker]", "compose_dependency_unsupported"),
        ("network_mode: service:worker", "compose_dependency_unsupported"),
        ("ipc: service:worker", "compose_dependency_unsupported"),
        ("pid: service:worker", "compose_dependency_unsupported"),
        (
            "environment: {CACHE_URL: 'redis://worker:6379'}",
            "compose_dependency_undeclared",
        ),
        ("environment: [CACHE_HOST=worker]", "compose_dependency_undeclared"),
    ],
)
def test_declared_compose_runtime_does_not_drop_dependency_references(
    tmp_path: Path, dependency: str, error: str
) -> None:
    (tmp_path / "docker-compose.yml").write_text(
        "services:\n"
        "  backend:\n    build: .\n    ports: ['8000:8000']\n"
        f"    {dependency}\n"
        "  worker:\n    build: ./worker\n"
    )
    with pytest.raises(BundleAuthorError, match=error):
        resolve_environment_plan(
            tmp_path,
            _job(connector="auto"),
            contract_modality="chat",
            contract_interface_kind="http",
            contract_runtime={
                "command": ["python", "main.py"],
                "interface": {"kind": "http", "port": 8000},
            },
        )


def test_declared_compose_http_runtime_ignores_udp_port_match(tmp_path: Path) -> None:
    (tmp_path / "docker-compose.yml").write_text(
        "services:\n"
        "  tcp:\n    build: .\n    ports: ['8000:8000/tcp']\n"
        "  udp:\n    build: .\n    ports: [{target: 8000, protocol: udp}]\n"
    )
    plan = resolve_environment_plan(
        tmp_path,
        _job(connector="auto"),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime={
            "command": ["python", "main.py"],
            "interface": {"kind": "http", "port": 8000},
        },
    )
    assert plan.control_service == "tcp"
    assert [process.name for process in plan.processes] == ["world-db", "tcp"]


def test_adk_web_command_without_interface_uses_source_http_api(tmp_path: Path) -> None:
    source = tmp_path / "source"
    app = source / "software_bug_assistant"
    app.mkdir(parents=True)
    (source / "pyproject.toml").write_text(
        "[project]\nname='software-bug-assistant'\nversion='1'\n", encoding="utf-8"
    )
    (app / "__init__.py").write_text("", encoding="utf-8")
    (app / "agent.py").write_text("root_agent = object()\n", encoding="utf-8")
    authoring = _authoring(tmp_path)
    command = [
        "uv",
        "run",
        "adk",
        "web",
        "--host",
        "0.0.0.0",
        "--port",
        "8080",
    ]
    _write_chat_contract(authoring, command=command)
    with sqlite3.connect(authoring / "world.sqlite") as database:
        database.execute("CREATE TABLE fixture (id TEXT PRIMARY KEY)")

    output = tmp_path / "bundle"
    manifest = author_bundle_v2(
        source=source,
        job=_job(connector="auto", metadata={"generic_harness_v1": True}),
        authoring=authoring,
        output=output,
    )

    agent = next(process for process in manifest.processes if process.name == "agent")
    assert agent.run_command[:2] == ["sh", "-c"]
    assert "adk web" in agent.run_command[-1]
    assert "$PORT" in agent.run_command[-1]
    assert agent.fixed_port_consumable is True
    assert agent.environment["PORT"] == "{{PORT_agent}}"
    assert "ALK_SUBPROCESS_COMMAND" not in agent.environment
    assert "ThreadingHTTPServer" not in agent.run_command[-1]
    assert agent.fixed_port == 8080
    readiness = next(
        item for item in manifest.readiness if item.capability == "target_http"
    )
    assert readiness.path == "/docs"

    interface = json.loads((output / "contract.json").read_text())["runtime"][
        "interface"
    ]
    assert interface["kind"] == "http"
    assert interface["protocol"] == "json_template"
    assert interface["path"] == "/run_sse"
    assert interface["request_template"]["app_name"] == "software_bug_assistant"
    assert interface["setup_requests"][0]["path"] == (
        "/apps/software_bug_assistant/users/{{thread_id}}/sessions"
    )


def test_two_concurrent_calls_to_an_adk_server_each_open_their_own_session(monkeypatch) -> None:
    import asyncio
    import threading

    from fi.alk.harness.chat_transport import create_chat_wrapper
    from fi.alk.harness.contract import RuntimeInterface
    from fi.simulate.agent.wrapper import AgentInput

    interface = RuntimeInterface.model_validate(framework_servers._adk_interface_for(["adk", "api_server"], "desk"))
    opened: list[str] = []
    lock = threading.Lock()

    def request(self, endpoint, *, method, payload, headers, **_options):
        if endpoint.endswith("/sessions"):
            with lock:
                opened.append(f"session-{len(opened) + 1}")
                return 200, {"id": opened[-1]}
        # The server answers with the session the turn named, so each call shows which session it ran in.
        return 200, {"content": {"parts": [{"text": payload["session_id"]}]}}

    wrappers = [create_chat_wrapper(interface, "http://agent.invalid:8000") for _ in range(2)]
    for wrapper in wrappers:
        monkeypatch.setattr(wrapper, "_request_json", request.__get__(wrapper))

    async def both() -> list[list[str]]:
        async def converse(wrapper) -> list[str]:
            # The same user on both calls: each call's session comes from its own wrapper, never from the user.
            turns = []
            for text in ("first", "second"):
                answer = await wrapper.call(AgentInput(thread_id="user", messages=[], new_message={"content": text}))
                turns.append(answer.content)
            return turns

        return list(await asyncio.gather(*(converse(wrapper) for wrapper in wrappers)))

    first, second = asyncio.run(both())
    assert len(opened) == 2
    assert first == [first[0]] * 2 and second == [second[0]] * 2 and first[0] != second[0]


@pytest.mark.parametrize(
    ("server", "app_name"),
    [
        (["adk", "web"], "root_app"),
        (["adk", "api_server"], "root_app"),
        (["adk", "api_server", "root_app"], "root_app"),
        (["adk", "api_server", "agents"], "nested_app"),
        (["adk", "api_server", "--port", "8080", "agents"], "nested_app"),
        (
            ["adk", "api_server", "agents", "--host", "0.0.0.0", "--reload"],
            "nested_app",
        ),
        (["adk", "api_server", "--port=8080", "agents/nested_app"], "nested_app"),
    ],
)
def test_adk_http_servers_resolve_the_app_their_agents_directory_serves(
    tmp_path: Path, server: list[str], app_name: str
) -> None:
    source = tmp_path / "source"
    for app in (source / "root_app", source / "agents" / "nested_app"):
        app.mkdir(parents=True)
        (app / "__init__.py").write_text("", encoding="utf-8")
        (app / "agent.py").write_text("root_agent = object()\n", encoding="utf-8")
    (source / "pyproject.toml").write_text(
        "[project]\nname='adk-app'\nversion='1'\n", encoding="utf-8"
    )
    authoring = _authoring(tmp_path)
    _write_chat_contract(authoring, command=["uv", "run", *server])
    with sqlite3.connect(authoring / "world.sqlite") as database:
        database.execute("CREATE TABLE fixture (id TEXT PRIMARY KEY)")

    output = tmp_path / "bundle"
    manifest = author_bundle_v2(
        source=source,
        job=_job(connector="auto", metadata={"generic_harness_v1": True}),
        authoring=authoring,
        output=output,
    )

    assert manifest.metadata["adk_web_app"] == app_name
    interface = json.loads((output / "contract.json").read_text())["runtime"][
        "interface"
    ]
    assert interface["path"] == "/run_sse"
    assert interface["request_template"]["app_name"] == app_name
    assert interface["setup_requests"][0]["path"] == (
        f"/apps/{app_name}/users/{{{{thread_id}}}}/sessions"
    )


_ADK_STARTER_PACK_FAST_API_APP = """\
import os
from fastapi import FastAPI
from google.adk.cli.fast_api import get_fast_api_app

AGENT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
app: FastAPI = get_fast_api_app(
    agents_dir=AGENT_DIR,
    web=True,
)
app.title = "memory-bank-sample"


@app.post("/feedback")
def collect_feedback() -> dict[str, str]:
    return {"status": "success"}
"""


@pytest.mark.parametrize(
    "command",
    [
        ["uv", "run", "uvicorn", "app.fast_api_app:app", "--host", "0.0.0.0", "--port", "8080"],
        ["uvicorn", "app.fast_api_app:app", "--host", "0.0.0.0", "--port", "8080"],
        ["python", "-m", "uvicorn", "app.fast_api_app:app", "--host", "0.0.0.0", "--port", "8080"],
        ["poetry", "run", "uvicorn", "app.fast_api_app:app", "--host", "0.0.0.0", "--port", "8080"],
        [".venv/bin/uvicorn", "app.fast_api_app:app", "--host", "0.0.0.0", "--port=8080"],
    ],
)
def test_adk_get_fast_api_app_uvicorn_servers_seal_the_adk_interface(
    tmp_path: Path, command: list[str]
) -> None:
    source = tmp_path / "source"
    app_pkg = source / "app"
    app_pkg.mkdir(parents=True)
    (app_pkg / "__init__.py").write_text("", encoding="utf-8")
    (app_pkg / "agent.py").write_text("root_agent = object()\n", encoding="utf-8")
    (app_pkg / "fast_api_app.py").write_text(_ADK_STARTER_PACK_FAST_API_APP, encoding="utf-8")
    (source / "pyproject.toml").write_text(
        "[project]\nname='adk-starter'\nversion='1'\n", encoding="utf-8"
    )
    authoring = _authoring(tmp_path)
    _write_chat_contract(authoring, command=command)
    with sqlite3.connect(authoring / "world.sqlite") as database:
        database.execute("CREATE TABLE fixture (id TEXT PRIMARY KEY)")

    output = tmp_path / "bundle"
    manifest = author_bundle_v2(
        source=source,
        job=_job(connector="auto", metadata={"generic_harness_v1": True}),
        authoring=authoring,
        output=output,
    )

    assert manifest.metadata["adk_web_app"] == "app"
    sealed_contract = json.loads((output / "contract.json").read_text())
    interface = sealed_contract["runtime"]["interface"]
    assert interface["path"] == "/run_sse"
    assert interface["port"] == 8080
    assert interface["request_template"]["app_name"] == "app"
    assert interface["setup_requests"][0]["path"] == "/apps/app/users/{{thread_id}}/sessions"
    assert not framework_servers.server_interface_rewritten(sealed_contract, manifest.metadata)


@pytest.mark.parametrize(
    "module_source",
    [
        """\
from pathlib import Path
from google.adk.cli import fast_api
app = fast_api.get_fast_api_app(agents_dir=Path(__file__).resolve().parent.parent)
""",
        """\
from pathlib import Path
import google.adk.cli.fast_api as adk_fast_api
ROOT = Path(__file__).resolve().parent.parent
app = adk_fast_api.get_fast_api_app(agents_dir=ROOT)
""",
        """\
from google.adk.cli.fast_api import get_fast_api_app as make_adk_app
app = make_adk_app(".")
""",
        """\
import os
from google.adk.cli.fast_api import get_fast_api_app
BASE = os.getenv("AGENT_DIR", os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
app = get_fast_api_app(agents_dir=BASE)
""",
    ],
)
def test_adk_fast_api_ast_variants_resolve_app_name(tmp_path: Path, module_source: str) -> None:
    app_pkg = tmp_path / "app"
    app_pkg.mkdir()
    (app_pkg / "__init__.py").write_text("", encoding="utf-8")
    (app_pkg / "agent.py").write_text("root_agent = object()\n", encoding="utf-8")
    (app_pkg / "fast_api_app.py").write_text(module_source, encoding="utf-8")

    runtime = {"command": ["uvicorn", "app.fast_api_app:app", "--port", "8080"], "workdir": "."}
    assert framework_servers._adk_server_app(tmp_path, runtime) == "app"


def test_adk_fast_api_detection_has_no_false_positives(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    app_pkg = root / "app"
    app_pkg.mkdir(parents=True)
    (app_pkg / "__init__.py").write_text("", encoding="utf-8")
    (app_pkg / "agent.py").write_text("root_agent = object()\n", encoding="utf-8")

    cases = {
        "mounted.py": (
            "from fastapi import FastAPI\n"
            "from google.adk.cli.fast_api import get_fast_api_app\n"
            "app = FastAPI()\n"
            "app.mount('/adk', get_fast_api_app(agents_dir='.'))\n"
        ),
        "wrapped.py": (
            "from google.adk.cli.fast_api import get_fast_api_app\n"
            "app = get_fast_api_app(agents_dir='.')\n"
            "app = Wrapper(app)\n"
        ),
        "plain.py": "from fastapi import FastAPI\napp = FastAPI()\n",
    }
    for filename, body in cases.items():
        (app_pkg / filename).write_text(body, encoding="utf-8")
        mod = f"app.{filename[:-3]}"
        assert (
            framework_servers._adk_server_app(
                root, {"command": ["uvicorn", f"{mod}:app"], "workdir": "."}
            )
            is None
        )

    assert (
        framework_servers._adk_server_app(
            root, {"command": ["uvicorn", "app.missing:app"], "workdir": "."}
        )
        is None
    )

    # Real outside module via --app-dir AND symlink inside root pointing outside must both be refused.
    outside = tmp_path / "outside" / "app"
    outside.mkdir(parents=True)
    (outside / "fast_api_app.py").write_text(_ADK_STARTER_PACK_FAST_API_APP, encoding="utf-8")
    assert (
        framework_servers._adk_server_app(
            root,
            {"command": ["uvicorn", "app.fast_api_app:app", "--app-dir", "../outside"], "workdir": "."},
        )
        is None
    )
    (app_pkg / "escaped.py").symlink_to(outside / "fast_api_app.py")
    assert (
        framework_servers._adk_server_app(
            root,
            {"command": ["uvicorn", "app.escaped:app"], "workdir": "."},
        )
        is None
    )

    (app_pkg / "fast_api_app.py").write_text(_ADK_STARTER_PACK_FAST_API_APP, encoding="utf-8")
    assert (
        framework_servers._adk_server_app(
            root,
            {"command": ["uvicorn", "app.fast_api_app:app", "--factory"], "workdir": "."},
        )
        is None
    )


def test_adk_fast_api_uvicorn_options_app_dir_and_header(tmp_path: Path) -> None:
    app_pkg = tmp_path / "src" / "app"
    app_pkg.mkdir(parents=True)
    (app_pkg / "__init__.py").write_text("", encoding="utf-8")
    (app_pkg / "agent.py").write_text("root_agent = object()\n", encoding="utf-8")
    (app_pkg / "fast_api_app.py").write_text(_ADK_STARTER_PACK_FAST_API_APP, encoding="utf-8")

    for cmd in (
        ["uvicorn", "--app-dir", "src", "app.fast_api_app:app", "--port", "8080"],
        ["uvicorn", "--app-dir=src", "--header", "Server:uvicorn", "app.fast_api_app:app"],
    ):
        assert framework_servers._uvicorn_target(cmd) == ("app.fast_api_app", "app", "src")
        assert framework_servers._adk_server_app(tmp_path, {"command": cmd, "workdir": "."}) == "app"

    header_cmd = ["uvicorn", "--header", "Server:uvicorn", "app.fast_api_app:app"]
    assert framework_servers._uvicorn_target(header_cmd) == ("app.fast_api_app", "app", ".")


def test_adk_fast_api_unresolved_keeps_model_interface_and_skips_older_build_flag(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    app_pkg = source / "app"
    app_pkg.mkdir(parents=True)
    (app_pkg / "__init__.py").write_text("", encoding="utf-8")
    (app_pkg / "agent.py").write_text("root_agent = object()\n", encoding="utf-8")
    (app_pkg / "dynamic.py").write_text(
        "from google.adk.cli.fast_api import get_fast_api_app\n"
        "app = get_fast_api_app(agents_dir=compute_dir())\n",
        encoding="utf-8",
    )
    (app_pkg / "prefixed.py").write_text(
        "from google.adk.cli.fast_api import get_fast_api_app\n"
        "app = get_fast_api_app(agents_dir='.', url_prefix='/v1')\n",
        encoding="utf-8",
    )
    (app_pkg / "kwargs.py").write_text(
        "from google.adk.cli.fast_api import get_fast_api_app\n"
        "cfg = {'url_prefix': '/v1'}\n"
        "app = get_fast_api_app(agents_dir='.', **cfg)\n",
        encoding="utf-8",
    )

    assert (
        framework_servers._adk_server_app(
            source, {"command": ["uvicorn", "app.dynamic:app"], "workdir": "."}
        )
        == ""
    )
    assert (
        framework_servers._adk_server_app(
            source, {"command": ["uvicorn", "app.prefixed:app"], "workdir": "."}
        )
        == ""
    )
    assert (
        framework_servers._adk_server_app(
            source, {"command": ["uvicorn", "app.kwargs:app"], "workdir": "."}
        )
        == ""
    )

    # Two ADK apps in the same folder -> unresolved ("")
    second = source / "other_app"
    second.mkdir()
    (second / "agent.py").write_text("root_agent = object()\n", encoding="utf-8")
    (app_pkg / "fast_api_app.py").write_text(_ADK_STARTER_PACK_FAST_API_APP, encoding="utf-8")
    (source / "pyproject.toml").write_text(
        "[project]\nname='adk-two'\nversion='1'\n", encoding="utf-8"
    )
    authoring = _authoring(tmp_path)
    _write_chat_contract(
        authoring,
        command=["uv", "run", "uvicorn", "app.fast_api_app:app", "--port", "8080"],
        interface={
            "kind": "http",
            "protocol": "json_template",
            "port": 8080,
            "path": "/chat",
            "health_path": "/health",
            "request_template": {"message": "{{new_message_content}}"},
            "response_path": "reply",
        },
    )
    with sqlite3.connect(authoring / "world.sqlite") as database:
        database.execute("CREATE TABLE fixture (id TEXT PRIMARY KEY)")

    output = tmp_path / "bundle"
    manifest = author_bundle_v2(
        source=source,
        job=_job(connector="auto", metadata={"generic_harness_v1": True}),
        authoring=authoring,
        output=output,
    )
    assert manifest.metadata["adk_web_app"] == ""
    sealed_contract = json.loads((output / "contract.json").read_text())
    assert sealed_contract["runtime"]["interface"]["path"] == "/chat"
    assert not framework_servers.server_interface_rewritten(sealed_contract, manifest.metadata)
    # Plain uvicorn with no metadata key must not trigger the older-build flag either.
    assert not framework_servers.server_interface_rewritten(sealed_contract, {})


def test_adk_fast_api_port_rewiring_and_reading_interface_gate(tmp_path: Path) -> None:
    from fi.alk.harness.contract import Runtime
    from fi.alk.harness.tools import _build_writes_the_interface

    source = tmp_path / "source"
    app_pkg = source / "app"
    app_pkg.mkdir(parents=True)
    (app_pkg / "__init__.py").write_text("", encoding="utf-8")
    (app_pkg / "agent.py").write_text("root_agent = object()\n", encoding="utf-8")
    (app_pkg / "fast_api_app.py").write_text(
        _ADK_STARTER_PACK_FAST_API_APP + "\n_PORT = os.environ.get('PORT', '8080')\n",
        encoding="utf-8",
    )
    (source / "pyproject.toml").write_text(
        "[project]\nname='adk-port'\nversion='1'\n", encoding="utf-8"
    )
    command = ["uv", "run", "uvicorn", "app.fast_api_app:app", "--host", "0.0.0.0", "--port", "8080"]
    assert _build_writes_the_interface(Runtime(command=command, workdir="."), source, None) is True

    authoring = _authoring(tmp_path)
    _write_chat_contract(authoring, command=command)
    with sqlite3.connect(authoring / "world.sqlite") as database:
        database.execute("CREATE TABLE fixture (id TEXT PRIMARY KEY)")

    output = tmp_path / "bundle"
    manifest = author_bundle_v2(
        source=source,
        job=_job(connector="auto", metadata={"generic_harness_v1": True}),
        authoring=authoring,
        output=output,
    )
    agent = next(one for one in manifest.processes if one.name == "agent")
    assert agent.fixed_port == 8080
    assert agent.fixed_port_consumable is True
    assert "$PORT" in " ".join(agent.run_command)


@pytest.mark.parametrize(
    ("command", "app_name"),
    [
        ([".venv/bin/adk", "api_server", "agents"], "nested_app"),
        (["/usr/local/bin/adk", "web", "agents"], "nested_app"),
        (["python", "-m", "google.adk.cli", "api_server", "agents"], "nested_app"),
        (["python3", "-m", "google.adk.cli", "web", "agents"], "nested_app"),
        (["adk", "api_server", "yaml_app"], "yaml_app"),
        (["adk", "api_server", "yaml_agents"], "only_yaml"),
    ],
)
def test_adk_servers_are_recognised_however_adk_is_invoked_and_however_the_app_is_defined(
    tmp_path: Path, command: list[str], app_name: str
) -> None:
    from fi.alk.harness.framework_servers import _adk_app_name, _adk_server_arguments

    nested = tmp_path / "agents" / "nested_app"
    nested.mkdir(parents=True)
    (nested / "__init__.py").write_text("", encoding="utf-8")
    (nested / "agent.py").write_text("root_agent = object()\n", encoding="utf-8")
    # ADK also accepts an app defined by root_agent.yaml, as one app or as a sub-app.
    (tmp_path / "yaml_app").mkdir()
    (tmp_path / "yaml_app" / "root_agent.yaml").write_text(
        "name: x\n", encoding="utf-8"
    )
    (tmp_path / "yaml_agents" / "only_yaml").mkdir(parents=True)
    (tmp_path / "yaml_agents" / "only_yaml" / "root_agent.yaml").write_text(
        "name: y\n", encoding="utf-8"
    )

    assert _adk_server_arguments(command) is not None
    assert _adk_app_name(tmp_path, ".", command) == app_name


def test_an_adk_app_without_an_init_file_is_still_the_app_served(tmp_path: Path) -> None:
    from fi.alk.harness.framework_servers import _adk_app_name

    # ADK loads agents_dir/app/agent.py whether or not app/__init__.py exists.
    app = tmp_path / "agents" / "plain_app"
    app.mkdir(parents=True)
    (app / "agent.py").write_text("root_agent = object()\n", encoding="utf-8")
    (tmp_path / "agents" / "notes").mkdir()

    assert _adk_app_name(tmp_path, ".", ["adk", "web", "agents"]) == "plain_app"

    second = tmp_path / "agents" / "other_app"
    second.mkdir()
    (second / "agent.py").write_text("root_agent = object()\n", encoding="utf-8")
    assert _adk_app_name(tmp_path, ".", ["adk", "web", "agents"]) is None


@pytest.mark.parametrize(
    "command",
    [
        ["adk", "web", "agents", "--logo_image_url", "assets"],
        ["adk", "web", "--logo_image_url", "assets", "agents"],
        ["adk", "api_server", "--reload", "agents", "--port", "8000"],
        ["adk", "api_server", "--host=0.0.0.0", "agents", "--a2a"],
    ],
)
def test_the_adk_agents_directory_is_the_positional_argument_not_an_option_value(
    tmp_path: Path, command: list[str]
) -> None:
    from fi.alk.harness.framework_servers import _adk_app_name

    for app in (tmp_path / "agents" / "real_app", tmp_path / "assets" / "logo_app"):
        app.mkdir(parents=True)
        (app / "__init__.py").write_text("", encoding="utf-8")
        (app / "agent.py").write_text("root_agent = object()\n", encoding="utf-8")

    assert _adk_app_name(tmp_path, ".", command) == "real_app"


@pytest.mark.parametrize("server", ["web", "api_server"])
def test_every_adk_server_flag_that_takes_no_value_is_known(server: str) -> None:
    import click
    from google.adk.cli.cli_tools_click import main

    from fi.alk.harness.framework_servers import _ADK_SERVER_FLAGS

    flags = {
        name
        for param in main.commands[server].params
        if isinstance(param, click.Option) and param.is_flag
        for name in (*param.opts, *param.secondary_opts)
    }
    assert flags <= _ADK_SERVER_FLAGS


@pytest.mark.parametrize("server", ["web", "api_server"])
def test_every_adk_server_option_that_takes_a_value_is_known(server: str) -> None:
    import click
    from google.adk.cli.cli_tools_click import main

    from fi.alk.harness.framework_servers import _ADK_SERVER_VALUE_OPTIONS

    options = {
        name
        for param in main.commands[server].params
        if isinstance(param, click.Option) and not param.is_flag
        for name in (*param.opts, *param.secondary_opts)
    }
    assert options <= _ADK_SERVER_VALUE_OPTIONS


@pytest.mark.parametrize(
    "command",
    [
        ["adk", "web", "--future_flag", "agents"],
        ["adk", "api_server", "--future_option", "value", "agents"],
    ],
)
def test_an_unknown_adk_option_before_the_agents_directory_resolves_no_app(
    tmp_path: Path, command: list[str]
) -> None:
    from fi.alk.harness.framework_servers import _adk_app_name

    (tmp_path / "agents" / "real_app").mkdir(parents=True)
    (tmp_path / "agents" / "real_app" / "agent.py").write_text("root_agent = 1\n", encoding="utf-8")
    (tmp_path / "top_app").mkdir()
    (tmp_path / "top_app" / "agent.py").write_text("root_agent = 1\n", encoding="utf-8")

    assert _adk_app_name(tmp_path, ".", command) is None


@pytest.mark.parametrize(
    "command",
    [
        ["adk", "web", "--use_local_storage", "agents"],
        ["adk", "api_server", "--express_mode", "agents"],
        ["adk", "web", "--logo-image-url", "assets", "agents"],
    ],
)
def test_adk_flags_without_a_value_do_not_swallow_the_agents_directory(
    tmp_path: Path, command: list[str]
) -> None:
    from fi.alk.harness.framework_servers import _adk_app_name

    for app in (tmp_path / "agents" / "real_app", tmp_path / "assets" / "logo_app"):
        app.mkdir(parents=True)
        (app / "agent.py").write_text("root_agent = object()\n", encoding="utf-8")
    (tmp_path / "top_app").mkdir()
    (tmp_path / "top_app" / "agent.py").write_text("root_agent = 1\n", encoding="utf-8")

    assert _adk_app_name(tmp_path, ".", command) == "real_app"


@pytest.mark.parametrize("agents_dir", ["missing", "../outside", "notes.txt"])
def test_an_agents_directory_adk_cannot_serve_resolves_no_app(
    tmp_path: Path, agents_dir: str
) -> None:
    from fi.alk.harness.framework_servers import _adk_app_name

    source = tmp_path / "source"
    (source / "only_app").mkdir(parents=True)
    (source / "only_app" / "agent.py").write_text("root_agent = 1\n", encoding="utf-8")
    (source / "notes.txt").write_text("", encoding="utf-8")
    (tmp_path / "outside" / "other").mkdir(parents=True)
    (tmp_path / "outside" / "other" / "agent.py").write_text("x = 1\n", encoding="utf-8")

    assert _adk_app_name(source, ".", ["adk", "web", agents_dir]) is None


@pytest.mark.parametrize("command", [["adk", "web"], ["adk", "api_server", "."]])
def test_an_app_at_the_checkout_root_resolves_no_name(
    tmp_path: Path, command: list[str]
) -> None:
    from fi.alk.harness.framework_servers import _adk_app_name

    # At run time the checkout sits under a per-process directory, so ADK would serve the
    # root app under that directory's name, not the checkout's.
    (tmp_path / "agent.py").write_text("root_agent = object()\n", encoding="utf-8")

    assert _adk_app_name(tmp_path, ".", command) is None


def test_only_apps_adk_can_load_are_candidates(tmp_path: Path) -> None:
    from fi.alk.harness.framework_servers import _adk_app_name

    agents = tmp_path / "agents"
    for name in ("my-app", ".hidden"):
        (agents / name).mkdir(parents=True)
        (agents / name / "agent.py").write_text("root_agent = 1\n", encoding="utf-8")
    package = agents / "package_app"
    package.mkdir()
    (package / "__init__.py").write_text("root_agent = object()\n", encoding="utf-8")
    helpers = agents / "helpers"
    helpers.mkdir()
    (helpers / "__init__.py").write_text("", encoding="utf-8")

    assert _adk_app_name(tmp_path, ".", ["adk", "web", "agents"]) == "package_app"
    assert _adk_app_name(tmp_path, ".", ["adk", "web", "agents/my-app"]) is None


def test_an_app_package_is_one_whose_init_binds_root_agent_not_one_that_mentions_it(tmp_path: Path) -> None:
    from fi.alk.harness.framework_servers import _adk_app_name

    agents = tmp_path / "agents"
    for name, init in (("bound_app", "from .core import root_agent\n"), ("noted", "# see root_agent in docs\n")):
        (agents / name).mkdir(parents=True)
        (agents / name / "__init__.py").write_text(init, encoding="utf-8")

    assert _adk_app_name(tmp_path, ".", ["adk", "web", "agents"]) == "bound_app"


def _fake_adk_cli(monkeypatch, module) -> None:
    from fi.alk.harness.framework_servers import _adk_server_options

    monkeypatch.setitem(sys.modules, "google.adk.cli.cli_tools_click", module)
    _adk_server_options.cache_clear()


def test_an_option_the_installed_adk_declares_is_read_from_its_own_cli(monkeypatch, tmp_path: Path) -> None:
    import types

    import click

    from fi.alk.harness.framework_servers import _adk_app_name, _adk_server_options

    command = click.Command("web", params=[click.Option(["--release_channel"]), click.Argument(["agents_dir"])])
    _fake_adk_cli(monkeypatch, types.SimpleNamespace(main=click.Group(commands={"web": command, "api_server": command})))
    app = tmp_path / "agents" / "only_app"
    app.mkdir(parents=True)
    (app / "agent.py").write_text("root_agent = 1\n", encoding="utf-8")
    try:
        assert _adk_app_name(tmp_path, ".", ["adk", "api_server", "--release_channel", "beta", "agents"]) == "only_app"
    finally:
        _adk_server_options.cache_clear()


def test_without_adk_s_cli_the_option_copy_still_finds_the_agents_directory(monkeypatch, tmp_path: Path) -> None:
    from fi.alk.harness.framework_servers import _adk_app_name, _adk_server_options

    _fake_adk_cli(monkeypatch, None)
    app = tmp_path / "agents" / "only_app"
    app.mkdir(parents=True)
    (app / "agent.py").write_text("root_agent = 1\n", encoding="utf-8")
    try:
        assert _adk_app_name(tmp_path, ".", ["adk", "web", "--port", "8000", "--reload", "agents"]) == "only_app"
        assert _adk_app_name(tmp_path, ".", ["adk", "web", "--release_channel", "beta", "agents"]) is None
    finally:
        _adk_server_options.cache_clear()


def test_a_command_that_only_mentions_adk_is_not_its_server() -> None:
    from fi.alk.harness.framework_servers import _adk_server_arguments

    assert _adk_server_arguments(["python", "-m", "google.adk.cli", "deploy"]) is None
    assert _adk_server_arguments(["python", "main.py", "adk", "notes"]) is None
    assert _adk_server_arguments(["myadk", "web"]) is None


def _langgraph_source(tmp_path: Path) -> Path:
    """The async deep agents layout: a root langgraph.json declaring three graphs in a subproject."""
    source = tmp_path / "source"
    graphs = source / "graphs" / "python" / "src"
    graphs.mkdir(parents=True)
    (source / "graphs" / "python" / "pyproject.toml").write_text(
        "[project]\nname='async-subagents'\nversion='1'\n", encoding="utf-8"
    )
    for name in ("agent", "researcher", "coder"):
        (graphs / f"{name}.py").write_text("graph = object()\n", encoding="utf-8")
    (source / "langgraph.json").write_text(
        json.dumps(
            {
                "dependencies": ["./graphs/python"],
                "graphs": {
                    name: f"./graphs/python/src/{name}.py:graph"
                    for name in ("agent", "researcher", "coder")
                },
            }
        ),
        encoding="utf-8",
    )
    return source


def _langgraph_launch(tmp_path: Path, source: Path, command: list[str]):
    authoring = _authoring(tmp_path)
    _write_chat_contract(
        authoring,
        command=command,
        workdir="",
        interface={"kind": "http", "path": "/runs", "port": 2024, "protocol": "json_template", "health_path": "/ok"},
    )
    with sqlite3.connect(authoring / "world.sqlite") as database:
        database.execute("CREATE TABLE fixture (id TEXT PRIMARY KEY)")
    output = tmp_path / "bundle"
    manifest = author_bundle_v2(
        source=source,
        job=_job(connector="auto", metadata={"generic_harness_v1": True}),
        authoring=authoring,
        output=output,
    )
    runtime = json.loads((output / "contract.json").read_text())["runtime"]
    agent = next(process for process in manifest.processes if process.name == "agent")
    return runtime, agent, output


def _where_it_starts(command: list[str], started: Path) -> tuple[Path, Path | None]:
    """The folder `langgraph dev` starts in and the uv project it runs in, as `uv run` reads them."""
    head = command[: command.index("langgraph")]

    def option(name: str) -> str | None:
        return head[head.index(name) + 1] if name in head else None

    folder = started / (option("--directory") or ".")
    project = option("--project")
    return folder.resolve(), (folder / project).resolve() if project else None


@pytest.mark.parametrize(
    ("layout", "authored"),
    [
        # The config inside the uv project, started from the repository root with `--project`.
        ("in_project", ["uv", "run", "--with", "langgraph-cli[inmem]", "--project", "graphs/python"]),
        # The deep agents repository: the config at the root, started inside the project with `--directory`.
        ("at_root", ["uv", "run", "--directory", "graphs/python", "--with", "langgraph-cli[inmem]"]),
        # The same repository started from its root with no project named: the config's dependency is the project.
        ("at_root_bare", ["uv", "run", "--with", "langgraph-cli[inmem]"]),
    ],
)
def test_langgraph_dev_starts_where_its_config_is_and_keeps_its_uv_project(
    tmp_path: Path, layout: str, authored: list[str]
) -> None:
    """`langgraph dev` reads its config, the graphs it names and their dependencies from where it starts. Both layouts
    a live build authored start in the config's folder, name it there and keep the uv project the app installs into;
    the file watcher never runs."""
    source = tmp_path / "source"
    project = source / "graphs" / "python"
    (project / "src").mkdir(parents=True)
    (project / "pyproject.toml").write_text("[project]\nname='deepagents-async'\nversion='1'\n", encoding="utf-8")
    (project / "src" / "agent.py").write_text("graph = object()\n", encoding="utf-8")
    config_folder = project if layout == "in_project" else source
    graph = "./src/agent.py:graph" if layout == "in_project" else "./graphs/python/src/agent.py:graph"
    dependency = "." if layout == "in_project" else "./graphs/python"
    (config_folder / "langgraph.json").write_text(
        json.dumps({"dependencies": [dependency], "graphs": {"agent": graph}}), encoding="utf-8"
    )
    command = [
        *authored, "langgraph", "dev", "--config", "langgraph.json", "--no-browser", "--host", "0.0.0.0",
        "--port", "2024",
    ]  # fmt: skip

    runtime, agent, output = _langgraph_launch(tmp_path, source, command)

    sealed = runtime["command"]
    assert sealed[sealed.index("--config") + 1] == "langgraph.json"
    assert runtime["interface"]["path"] == "/threads/{{langgraph_thread_id}}/runs/wait"
    folder, uv_project = _where_it_starts(sealed, source)
    # It starts where its config is, and the graph and dependency paths in it resolve from there.
    assert folder == config_folder.resolve()
    assert (folder / "langgraph.json").is_file()
    assert (folder / graph.split(":")[0]).is_file() and (folder / dependency).is_dir()
    # The uv project it installs into is the one it ran in.
    assert uv_project == project.resolve()
    launched = " ".join(agent.run_command)
    assert "--no-reload" in launched and "--config langgraph.json" in launched
    # It installs its CLI and imports every graph before it answers: a longer start wait, for langgraph dev alone.
    assert agent.started_check is not None and agent.started_check.timeout_seconds == 600


def test_only_a_langgraph_server_gets_the_longer_start_wait(tmp_path: Path) -> None:
    """Every other server keeps the wait it had."""
    from fi.alk.harness.framework_servers import server_start_seconds

    assert server_start_seconds(["uv", "run", "langgraph", "dev", "--config", "langgraph.json"], 180) == 600
    for command in (["adk", "api_server", "app"], ["python", "server.py"], ["uvicorn", "app:app"], []):
        assert server_start_seconds(command, 180) == 180
        assert server_start_seconds(command, 30) == 30


def test_a_repair_that_names_a_file_other_than_a_langgraph_config_is_refused(tmp_path: Path) -> None:
    """As a live repair tried it: `--config pyproject.toml` for a `langgraph dev` server."""
    from fi.alk.harness.framework_servers import langgraph_config_problem

    (tmp_path / "pyproject.toml").write_text("[project]\nname='a'\nversion='1'\n", encoding="utf-8")
    (tmp_path / "langgraph.json").write_text(json.dumps({"graphs": {"agent": "./a.py:graph"}}), encoding="utf-8")
    (tmp_path / "empty.json").write_text("{}", encoding="utf-8")

    def problem(config: str) -> str | None:
        return langgraph_config_problem(
            tmp_path, {"command": ["uv", "run", "langgraph", "dev", "--config", config]}
        )

    assert "is not a langgraph.json" in problem("pyproject.toml")
    assert "declares no graphs" in problem("empty.json")
    assert "names no file" in problem("missing.json")
    assert problem("langgraph.json") is None
    # Any other server is not a LangGraph app's to judge.
    assert langgraph_config_problem(tmp_path, {"command": ["adk", "api_server", "--config", "pyproject.toml"]}) is None


def test_langgraph_dev_is_served_through_its_threads_and_runs_api(tmp_path: Path) -> None:
    # ``langgraph dev`` has no OpenAI chat route, whatever route the written interface gives.
    source = _langgraph_source(tmp_path)
    authoring = _authoring(tmp_path)
    command = [
        "uv", "run", "--project", "graphs/python", "--with", "langgraph-cli[inmem]",
        "langgraph", "dev", "--config", "langgraph.json", "--no-browser",
    ]  # fmt: skip
    _write_chat_contract(
        authoring,
        command=command,
        workdir="",
        interface={
            "kind": "http",
            "path": "/chat/completions",
            "port": 2024,
            "model": "agent",
            "protocol": "openai_chat",
            "health_path": "/ok",
        },
    )
    with sqlite3.connect(authoring / "world.sqlite") as database:
        database.execute("CREATE TABLE fixture (id TEXT PRIMARY KEY)")

    output = tmp_path / "bundle"
    manifest = author_bundle_v2(
        source=source,
        job=_job(connector="auto", metadata={"generic_harness_v1": True}),
        authoring=authoring,
        output=output,
    )

    runtime = json.loads((output / "contract.json").read_text())["runtime"]
    interface = runtime["interface"]
    assert interface["protocol"] == "json_template"
    assert interface["path"] == "/threads/{{langgraph_thread_id}}/runs/wait"
    assert interface["setup_requests"][0]["path"] == "/threads"
    assert interface["setup_requests"][0]["capture"] == {
        "langgraph_thread_id": "thread_id"
    }
    # The graph the written interface names as its model.
    assert interface["request_template"]["assistant_id"] == "agent"
    assert interface["response_path"] == "messages.-1.content"
    assert runtime["command"][-2:] == ["--port", "2024"]
    agent = next(process for process in manifest.processes if process.name == "agent")
    assert agent.fixed_port == 2024
    assert agent.fixed_port_consumable is True
    assert "langgraph dev" in agent.run_command[-1]
    assert "$PORT" in agent.run_command[-1]
    assert "ALK_SUBPROCESS_COMMAND" not in agent.environment
    readiness = next(
        item for item in manifest.readiness if item.capability == "target_http"
    )
    assert readiness.path == "/ok"
    # The framework instrumentors land in the project ``uv run`` starts, though the command
    # now runs under ``sh -c`` for the world's port.
    assert "ALK_OBSERVE_FRAMEWORKS" in agent.environment
    assert any(
        "uv sync --project graphs/python" in " ".join(command)
        for command in agent.build_commands
    )


def test_langgraph_dev_starts_where_its_config_is_when_the_workdir_is_its_project_below(tmp_path: Path) -> None:
    """A workdir naming the Python project under the app (graphs/python) used to launch and package only that project,
    where `langgraph dev` finds no langgraph.json; it starts from the config's directory, which holds the project."""
    source = _langgraph_source(tmp_path)
    authoring = _authoring(tmp_path)
    command = [
        "uv", "run", "--project", "graphs/python", "--with", "langgraph-cli[inmem]", "langgraph", "dev",
        "--allow-blocking",
    ]  # fmt: skip
    _write_chat_contract(
        authoring,
        command=command,
        workdir="graphs/python",
        interface={"kind": "http", "path": "/chat/completions", "port": 2024, "model": "agent",
                   "protocol": "openai_chat", "health_path": "/ok"},
    )
    with sqlite3.connect(authoring / "world.sqlite") as database:
        database.execute("CREATE TABLE fixture (id TEXT PRIMARY KEY)")

    output = tmp_path / "bundle"
    manifest = author_bundle_v2(
        source=source,
        job=_job(connector="auto", metadata={"generic_harness_v1": True}),
        authoring=authoring,
        output=output,
    )

    agent = next(process for process in manifest.processes if process.name == "agent")
    launched = output / agent.working_directory
    assert (launched / "langgraph.json").is_file()
    assert (launched / "graphs" / "python" / "pyproject.toml").is_file()
    assert json.loads((output / "contract.json").read_text())["runtime"]["interface"]["protocol"] == "json_template"


def test_langgraph_dev_serves_the_graph_the_written_interface_names(
    tmp_path: Path,
) -> None:
    source = _langgraph_source(tmp_path)
    interface = framework_servers._langgraph_server_interface(
        source,
        {
            "command": ["langgraph", "dev", "--port=9000"],
            "interface": {"model": "coder"},
        },
    )
    assert interface is not None
    assert interface["request_template"]["assistant_id"] == "coder"
    assert interface["port"] == 9000
    assert (
        framework_servers._langgraph_server_interface(
            source, {"command": ["python", "server.py"]}
        )
        is None
    )


@pytest.mark.parametrize("model", ["", "gpt-4o"])
def test_langgraph_dev_serves_no_graph_it_would_have_to_guess(tmp_path: Path, model: str) -> None:
    source = _langgraph_source(tmp_path)
    runtime = {"command": [".venv/bin/langgraph", "dev"], "interface": {"model": model}}
    # Three graphs and none named: the server is not taken to serve one, so the agent's interface is asked for.
    assert framework_servers._langgraph_server_interface(source, runtime) is None
    (source / "langgraph.json").write_text(json.dumps({"graphs": {"coder": "./graphs/python/src/coder.py:graph"}}))
    only = framework_servers._langgraph_server_interface(source, runtime)
    assert only is not None and only["request_template"]["assistant_id"] == "coder"


def test_langgraph_up_is_not_taken_for_the_development_server(tmp_path: Path) -> None:
    # ``langgraph up`` builds and runs a Docker image of the app on its own port; a sandbox does not run it.
    source = _langgraph_source(tmp_path)
    assert framework_servers._langgraph_server_interface(source, {"command": ["langgraph", "up"]}) is None
    assert framework_servers.server_runtime(source, {"command": ["langgraph", "up"]}) is None


def test_adk_source_toolbox_is_hosted_against_world_database(tmp_path: Path) -> None:
    source = tmp_path / "source"
    app = source / "bug_agent"
    tools = source / "deployment" / "mcp-toolbox"
    app.mkdir(parents=True)
    tools.mkdir(parents=True)
    (source / "pyproject.toml").write_text(
        "[project]\nname='bug-agent'\nversion='1'\n", encoding="utf-8"
    )
    (app / "__init__.py").write_text("", encoding="utf-8")
    (app / "agent.py").write_text("root_agent = object()\n", encoding="utf-8")
    (app / "tools.py").write_text(
        "from toolbox_core import ToolboxSyncClient\n"
        "tools = ToolboxSyncClient('http://127.0.0.1:5000').load_toolset('tickets')\n",
        encoding="utf-8",
    )
    (tools / "tools.yaml").write_text(
        "sources:\n"
        "  db:\n"
        "    kind: postgres\n"
        "tools:\n"
        "  get-ticket:\n"
        "    kind: postgres-sql\n"
        "    source: db\n"
        "    description: Get one ticket.\n"
        "    parameters:\n"
        "      - name: ticket_id\n"
        "        type: string\n"
        "    statement: SELECT * FROM tickets WHERE ticket_id = $1;\n"
        "toolsets:\n"
        "  tickets:\n"
        "    - get-ticket\n",
        encoding="utf-8",
    )
    authoring = _authoring(tmp_path)
    _write_chat_contract(
        authoring,
        command=[
            "uv",
            "run",
            "adk",
            "web",
            "--host",
            "0.0.0.0",
            "--port",
            "8080",
        ],
    )
    with sqlite3.connect(authoring / "world.sqlite") as database:
        database.execute("CREATE TABLE tickets (ticket_id TEXT PRIMARY KEY)")

    output = tmp_path / "bundle"
    manifest = author_bundle_v2(
        source=source,
        job=_job(connector="auto", metadata={"generic_harness_v1": True}),
        authoring=authoring,
        output=output,
    )

    adapter = next(
        process for process in manifest.processes if process.name == "mcp-toolbox"
    )
    assert adapter.depends_on == ["world-db"]
    # The world's door: its own OS user and database role, which no other process gets.
    assert adapter.user is ProcessUser.SVC_DOOR
    assert adapter.environment["DATABASE_URL"] == "{{WORLD_DOOR_DATABASE_URL}}"
    assert not [
        process.name
        for process in manifest.processes
        if process.name != "mcp-toolbox"
        and "WORLD_DOOR_DATABASE_URL" in json.dumps(getattr(process, "environment", {}))
    ]
    agent = next(process for process in manifest.processes if process.name == "agent")
    assert "mcp-toolbox" in agent.depends_on
    assert agent.environment["MCP_TOOLBOX_URL"] == "{{MCP_TOOLBOX_URL}}"
    assert (output / "generated" / "mcp-toolbox" / "server.py").is_file()
    definition = json.loads(
        (output / "generated" / "mcp-toolbox" / "toolbox.json").read_text()
    )
    assert definition["tools"]["get-ticket"]["statement"].endswith("$1;")


@pytest.mark.parametrize(
    "command,expected_subcommand",
    [
        (["uv", "run", "adk", "run", "app"], "run"),
        (["adk", "run", "llm_auditor"], "run"),
        ([".venv/bin/adk", "eval", "app"], "eval"),
        (["python", "-m", "google.adk.cli", "run", "app"], "run"),
    ],
)
def test_an_adk_run_command_is_refused_with_the_server_to_use(
    tmp_path: Path, command: list[str], expected_subcommand: str
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "pyproject.toml").write_text(
        "[project]\nname='target'\nversion='1'\n", encoding="utf-8"
    )
    authoring = _authoring(tmp_path)
    _write_chat_contract(
        authoring,
        command=command,
        interface={"kind": "command", "protocol": "fi.alk"},
    )
    with sqlite3.connect(authoring / "world.sqlite") as database:
        database.execute("CREATE TABLE fixture (id TEXT PRIMARY KEY)")

    output = tmp_path / "bundle"
    with pytest.raises(BundleAuthorError) as exc_info:
        author_bundle_v2(
            source=source,
            job=_job(connector="auto", metadata={"generic_harness_v1": True}),
            authoring=authoring,
            output=output,
        )
    msg = str(exc_info.value)
    assert "adk-interactive-cli-unsupported" in msg
    assert f"adk {expected_subcommand}" in msg
    assert "adk api_server" in msg
    assert "adk web" in msg


def test_adk_cli_chat_problem_ignores_servers_and_lookalikes() -> None:
    from fi.alk.harness.framework_servers import _is_adk_web_command, adk_cli_chat_problem

    assert adk_cli_chat_problem(["adk", "api_server", "."]) is None
    assert adk_cli_chat_problem(["uv", "run", "adk", "web", "--port", "8000"]) is None
    assert adk_cli_chat_problem(["python", "-m", "google.adk.cli", "api_server", "."]) is None
    assert adk_cli_chat_problem(["python", "-mgoogle.adk.cli", "api_server", "."]) is None
    assert adk_cli_chat_problem(["python", "run.py"]) is None
    assert adk_cli_chat_problem(["myapp", "run", "adk"]) is None
    assert adk_cli_chat_problem(["myadk", "run", "app"]) is None
    assert adk_cli_chat_problem(["adk", "--help"]) is None
    assert _is_adk_web_command(["uvx", "--from", "google-adk", "adk", "web"]) is True
    assert _is_adk_web_command(["opentelemetry-instrument", "adk", "api_server"]) is True
    assert _is_adk_web_command(["python", "-mgoogle.adk.cli", "api_server"]) is True

    # Wrapper parity: every wrapper accepted for ADK servers is also refused for run/eval.
    for command in (
        ["uvx", "--from", "google-adk", "adk", "run", "app"],
        ["opentelemetry-instrument", "adk", "run", "app"],
        ["dotenv", "run", "--", "adk", "run", "app"],
        ["uv", "tool", "run", "adk", "run", "app"],
        ["pipx", "run", "--spec", "google-adk", "adk", "run", "app"],
        ["env", "-u", "FOO", "adk", "run", "app"],
        ["python", "-X", "dev", "-m", "google.adk.cli", "run", "app"],
        ["python", "-mgoogle.adk.cli", "run", "app"],
    ):
        problem = adk_cli_chat_problem(command)
        assert problem is not None, command
        assert "adk-interactive-cli-unsupported" in problem
        assert "stdin EOF" in problem

    eval_problem = adk_cli_chat_problem(["uvx", "--from", "google-adk", "adk", "eval", "app"])
    assert eval_problem is not None
    assert "adk-interactive-cli-unsupported" in eval_problem
    assert "batch evaluation" in eval_problem
    assert "stdin EOF" not in eval_problem


def test_adk_web_command_repairs_stale_http_interface(tmp_path: Path) -> None:
    source = tmp_path / "source"
    app = source / "bug_agent"
    app.mkdir(parents=True)
    (source / "pyproject.toml").write_text(
        "[project]\nname='bug-agent'\nversion='1'\n", encoding="utf-8"
    )
    (app / "__init__.py").write_text("", encoding="utf-8")
    (app / "agent.py").write_text("root_agent = object()\n", encoding="utf-8")
    authoring = _authoring(tmp_path)
    _write_chat_contract(
        authoring,
        command=["uv", "run", "adk", "web", "--port=9090"],
        interface={
            "kind": "http",
            "port": 9090,
            "path": "/run",
            "request_template": {
                "new_message": {"parts": [{"text": "{{new_message}}"}]}
            },
        },
    )
    with sqlite3.connect(authoring / "world.sqlite") as database:
        database.execute("CREATE TABLE fixture (id TEXT PRIMARY KEY)")

    output = tmp_path / "bundle"
    manifest = author_bundle_v2(
        source=source,
        job=_job(connector="auto", metadata={"generic_harness_v1": True}),
        authoring=authoring,
        output=output,
    )

    agent = next(process for process in manifest.processes if process.name == "agent")
    assert agent.fixed_port == 9090
    assert agent.fixed_port_consumable is True
    interface = json.loads((output / "contract.json").read_text())["runtime"][
        "interface"
    ]
    assert interface["path"] == "/run_sse"
    assert interface["health_path"] == "/docs"
    assert interface["request_template"]["app_name"] == "bug_agent"


@pytest.mark.parametrize(
    ("lock", "knob", "expected"),
    [
        ('[[package]]\nname = "livekit-agents"\nversion = "1.6.10"\n', True, None),
        ('[[package]]\nname = "livekit-agents"\nversion = "1.3.12"\n', True, None),
        ('[[package]]\nname = "livekit-agents"\nversion = "1.2.18"\n', True, 8081),
        ('[[package]]\nname = "livekit-agents"\nversion = "1.6.10"\n', False, 8081),
        ("", True, 8081),
    ],
)
def test_livekit_health_port_is_fixed_only_when_the_shim_cannot_move_it(
    tmp_path, lock, knob, expected
):
    from fi.alk.harness.bundle_author_v2 import _livekit_cli_fixed_health_port

    (tmp_path / "uv.lock").write_text(lock)
    environment = {"FI_WORKER_HEALTH_PORT": "{{PORT_agent}}"} if knob else {}
    command = ["uv", "run", "agent.py", "start"]
    assert _livekit_cli_fixed_health_port(command, environment, tmp_path) == expected


def test_livekit_pinned_in_requirements_is_read(tmp_path):
    from fi.alk.harness.bundle_author_v2 import _livekit_isolatable

    (tmp_path / "requirements.txt").write_text("livekit-agents[silero]==1.4.0\n")
    assert _livekit_isolatable(tmp_path)


def test_livekit_lower_bound_in_pyproject_is_read(tmp_path):
    from fi.alk.harness.bundle_author_v2 import _livekit_isolatable

    (tmp_path / "pyproject.toml").write_text('dependencies = ["livekit-agents>=1.6.9,<2"]\n')
    assert _livekit_isolatable(tmp_path)
    (tmp_path / "pyproject.toml").write_text('dependencies = ["livekit-agents>=1.2,<2"]\n')
    assert not _livekit_isolatable(tmp_path)


def _tool_entry(name: str) -> dict[str, str]:
    return {"tool": name, "mode": "import", "module": "customer_tools", "callable": name}


def _chat_tools_build(tmp_path: Path) -> tuple[Path, Path, dict]:
    """A chat target with one source tool, built and sealed."""
    source = tmp_path / "chat-agent"
    source.mkdir()
    (source / "agent.py").write_text("print('agent')\n", encoding="utf-8")
    (source / "customer_tools.py").write_text(
        "def lookup_account(email):\n    return {'email': email}\n\n"
        "def refund(order):\n    return {'refunded': order}\n",
        encoding="utf-8",
    )
    authoring = _authoring(tmp_path)
    contract = {
        "modality": "chat",
        "runtime": {
            "language": "python",
            "interface": {"kind": "openai_chat", "protocol": "openai", "include_tools": False},
        },
        "tools": [{"name": "lookup_account", "args": ["email"]}],
        "tool_entrypoints": [_tool_entry("lookup_account")],
    }
    (authoring / "contract.json").write_text(json.dumps(contract), encoding="utf-8")
    author_bundle_v2(
        source=source,
        job=_job(connector="http"),
        authoring=authoring,
        output=authoring / "environment-bundle",
    )
    return source, authoring, contract


@pytest.mark.parametrize("persisted", [False, True])
def test_a_reseal_compiles_the_tool_a_contract_edit_adds(
    tmp_path: Path, persisted: bool
) -> None:
    from fi.alk.harness.amend import _persist
    from fi.alk.harness.contract import AgentContract

    source, authoring, contract = _chat_tools_build(tmp_path)
    bundle = authoring / "environment-bundle"
    contract["tools"].append({"name": "refund", "args": ["order"]})
    contract["tool_entrypoints"].append(_tool_entry("refund"))
    if persisted:
        # As a nudge's contract tools write it.
        _persist(AgentContract.model_validate(contract), authoring)
    else:
        (authoring / "contract.json").write_text(json.dumps(contract), encoding="utf-8")

    reseal_scenarios(authoring)

    resealed = load_bundle_v2(bundle)
    fresh = author_bundle_v2(
        source=source, job=_job(connector="http"), authoring=authoring, output=tmp_path / "fresh"
    )
    assert "handlers/refund.py" in {one.path for one in resealed.files}
    for path in ("contract.json", "handlers/lookup_account.py", "handlers/refund.py"):
        assert (bundle / path).read_bytes() == (tmp_path / "fresh" / path).read_bytes()
    assert resealed.processes == fresh.processes
    assert resealed.metadata["sealed_from"] == sealed_from(authoring)
    assert resealed.metadata["contract_compiled"] == hashlib.sha256(
        (authoring / "contract.json").read_bytes()
    ).hexdigest()


def test_a_reseal_drops_the_handler_of_a_tool_a_contract_edit_removes(
    tmp_path: Path,
) -> None:
    _source, authoring, contract = _chat_tools_build(tmp_path)
    contract["tools"].append({"name": "refund", "args": ["order"]})
    contract["tool_entrypoints"] = [_tool_entry("refund")]
    (authoring / "contract.json").write_text(json.dumps(contract), encoding="utf-8")

    reseal_scenarios(authoring)

    handlers = authoring / "environment-bundle" / "handlers"
    assert sorted(path.name for path in handlers.iterdir()) == ["refund.py"]


def _graph_build(tmp_path: Path) -> tuple[Path, dict, dict]:
    """A langgraph target whose contract names no interface; the build seals ``callable``."""
    source = tmp_path / "source"
    graph_source = source / "src" / "example" / "graph.py"
    graph_source.parent.mkdir(parents=True)
    graph_source.write_text("graph = object()\n", encoding="utf-8")
    (source / "pyproject.toml").write_text(
        '[project]\nname = "example"\nversion = "0.1"\n', encoding="utf-8"
    )
    (source / "langgraph.json").write_text(
        json.dumps({"graphs": {"Example": "./src/example/graph.py:graph"}}),
        encoding="utf-8",
    )
    authoring = _authoring(tmp_path)
    _write_chat_contract(authoring, command=[])
    contract = json.loads((authoring / "contract.json").read_text(encoding="utf-8"))
    contract["tools"] = [{"name": "status", "args": []}]
    (authoring / "contract.json").write_text(json.dumps(contract), encoding="utf-8")
    bundle = authoring / "environment-bundle"
    author_bundle_v2(source=source, job=_job(connector="auto"), authoring=authoring, output=bundle)
    built = json.loads((bundle / "contract.json").read_text(encoding="utf-8"))
    assert built["runtime"]["interface"]["kind"] == "callable"
    return authoring, contract, built


def test_a_reseal_keeps_the_runtime_interface_the_build_sealed(tmp_path: Path) -> None:
    authoring, contract, built = _graph_build(tmp_path)
    bundle = authoring / "environment-bundle"
    contract["tools"].append({"name": "history", "args": []})
    (authoring / "contract.json").write_text(json.dumps(contract), encoding="utf-8")

    reseal_scenarios(authoring)

    resealed = json.loads((bundle / "contract.json").read_text(encoding="utf-8"))
    assert "interface" not in contract["runtime"]
    assert resealed["runtime"] == built["runtime"]
    assert [tool["name"] for tool in resealed["tools"]] == ["status", "history"]
    metadata = load_bundle_v2(bundle).metadata
    assert "sealed_from" in metadata and "contract_compiled" in metadata


@pytest.mark.parametrize(
    "edit",
    [
        {"runtime": {"language": "python", "command": ["python", "other.py"], "workdir": "."}},
        {"modality": "voice"},
        {"data_store": {"kind": "postgres"}},
        {"runtime_dependencies": [{"name": "orders", "kind": "database"}]},
    ],
)
def test_a_reseal_leaves_a_contract_edit_it_cannot_compile_unstamped(
    tmp_path: Path, edit: dict
) -> None:
    _source, authoring, contract = _chat_tools_build(tmp_path)
    bundle = authoring / "environment-bundle"
    (authoring / "contract.json").write_text(json.dumps({**contract, **edit}), encoding="utf-8")

    reseal_scenarios(authoring)

    metadata = load_bundle_v2(bundle).metadata
    assert "sealed_from" not in metadata and "contract_compiled" not in metadata
    assert (bundle / "contract.json").read_bytes() == (authoring / "contract.json").read_bytes()


def test_a_reseal_after_a_copied_contract_stays_unstamped(tmp_path: Path) -> None:
    _source, authoring, contract = _chat_tools_build(tmp_path)
    bundle = authoring / "environment-bundle"
    contract["runtime"]["command"] = ["python", "other.py"]
    contract["tool_entrypoints"].append(_tool_entry("refund"))
    (authoring / "contract.json").write_text(json.dumps(contract), encoding="utf-8")
    reseal_scenarios(authoring)

    # The copied contract now equals the authored one; the bundle still runs the build's.
    reseal_scenarios(authoring)

    metadata = load_bundle_v2(bundle).metadata
    assert "sealed_from" not in metadata and "contract_compiled" not in metadata
    assert sorted(path.name for path in (bundle / "handlers").iterdir()) == [
        "lookup_account.py"
    ]


def test_a_reseal_leaves_an_interface_edit_unstamped(tmp_path: Path) -> None:
    _source, authoring, contract = _chat_tools_build(tmp_path)
    bundle = authoring / "environment-bundle"
    interface = contract["runtime"]["interface"]
    contract["runtime"]["interface"] = {**interface, "port": 9123, "include_tools": True}
    (authoring / "contract.json").write_text(json.dumps(contract), encoding="utf-8")

    reseal_scenarios(authoring)

    metadata = load_bundle_v2(bundle).metadata
    assert "sealed_from" not in metadata and "contract_compiled" not in metadata


def test_a_reseal_leaves_an_interface_edit_on_a_graph_unstamped(tmp_path: Path) -> None:
    authoring, contract, _built = _graph_build(tmp_path)
    bundle = authoring / "environment-bundle"
    contract["runtime"]["interface"] = {"kind": "callable", "include_tools": True}
    (authoring / "contract.json").write_text(json.dumps(contract), encoding="utf-8")

    reseal_scenarios(authoring)

    metadata = load_bundle_v2(bundle).metadata
    assert "sealed_from" not in metadata and "contract_compiled" not in metadata


@pytest.mark.parametrize("older", ["traced", "bridged"])
def test_a_reseal_leaves_a_bundle_an_older_build_compiled_unstamped(
    tmp_path: Path, older: str
) -> None:
    from fi.alk.harness.bundle_author_v2 import _files
    from fi.alk.harness.bundle_v2 import BUNDLE_V2_MANIFEST, seal_bundle_v2

    _source, authoring, contract = _chat_tools_build(tmp_path)
    bundle = authoring / "environment-bundle"
    manifest = load_bundle_v2(bundle)
    if older == "traced":
        extra = {"ALK_TOOL_TRACE_BINDINGS": "[]"}
        manifest = manifest.model_copy(
            update={
                "metadata": {
                    key: value
                    for key, value in manifest.metadata.items()
                    if key != "source_tool_trace_version"
                }
            }
        )
    else:
        # A ``callable`` command an older build bridged through a subprocess.
        extra = {"ALK_SUBPROCESS_COMMAND": '["python", "main.py"]'}
        sealed = json.loads((bundle / "contract.json").read_text(encoding="utf-8"))
        sealed["runtime"]["interface"] = {
            "kind": "callable", "protocol": "fi.alk", "path": "",
            "health_path": "", "include_tools": False,
        }
        (bundle / "contract.json").write_text(json.dumps(sealed), encoding="utf-8")
        del contract["runtime"]["interface"]
    processes = [
        process.model_copy(update={"environment": {**process.environment, **extra}})
        if hasattr(process, "environment")
        else process
        for process in manifest.processes
    ]
    manifest = manifest.model_copy(update={"processes": processes, "files": _files(bundle)})
    manifest = manifest.model_copy(update={"digest": seal_bundle_v2(manifest)})
    (bundle / BUNDLE_V2_MANIFEST).write_text(
        json.dumps(manifest.model_dump(mode="json"), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    contract["tools"].append({"name": "refund", "args": ["order"]})
    contract["tool_entrypoints"].append(_tool_entry("refund"))
    (authoring / "contract.json").write_text(json.dumps(contract), encoding="utf-8")

    reseal_scenarios(authoring)

    metadata = load_bundle_v2(bundle).metadata
    assert "sealed_from" not in metadata and "contract_compiled" not in metadata
    assert metadata["contract_copied"] is True
    assert (bundle / "contract.json").read_bytes() == (authoring / "contract.json").read_bytes()


def _adk_build(tmp_path: Path) -> tuple[Path, dict]:
    """An ``adk web`` chat target whose contract names no interface; the build seals ADK's."""
    source = tmp_path / "source"
    app = source / "bug_agent"
    app.mkdir(parents=True)
    (source / "pyproject.toml").write_text(
        "[project]\nname='bug-agent'\nversion='1'\n", encoding="utf-8"
    )
    (app / "__init__.py").write_text("", encoding="utf-8")
    (app / "agent.py").write_text("root_agent = object()\n", encoding="utf-8")
    authoring = _authoring(tmp_path)
    _write_chat_contract(authoring, command=["uv", "run", "adk", "web", "--port=9090"])
    contract = json.loads((authoring / "contract.json").read_text(encoding="utf-8"))
    contract["tools"] = [{"name": "status", "args": []}]
    (authoring / "contract.json").write_text(json.dumps(contract), encoding="utf-8")
    author_bundle_v2(
        source=source,
        job=_job(connector="auto"),
        authoring=authoring,
        output=authoring / "environment-bundle",
    )
    return authoring, contract


@pytest.mark.parametrize("written", [False, True])
def test_a_reseal_stamps_an_adk_bundle_only_when_it_seals_adks_interface(
    tmp_path: Path, written: bool
) -> None:
    from fi.alk.harness.bundle_author_v2 import _files
    from fi.alk.harness.bundle_v2 import BUNDLE_V2_MANIFEST, seal_bundle_v2

    authoring, contract = _adk_build(tmp_path)
    bundle = authoring / "environment-bundle"
    if written:
        # An older build kept the HTTP interface the model wrote for ``adk web``.
        stale = {"kind": "http", "port": 9090, "path": "/run"}
        sealed = json.loads((bundle / "contract.json").read_text(encoding="utf-8"))
        sealed["runtime"]["interface"] = stale
        (bundle / "contract.json").write_text(json.dumps(sealed), encoding="utf-8")
        contract["runtime"]["interface"] = stale
        manifest = load_bundle_v2(bundle).model_copy(update={"files": _files(bundle)})
        manifest = manifest.model_copy(update={"digest": seal_bundle_v2(manifest)})
        (bundle / BUNDLE_V2_MANIFEST).write_text(
            json.dumps(manifest.model_dump(mode="json"), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    contract["tools"].append({"name": "history", "args": []})
    (authoring / "contract.json").write_text(json.dumps(contract), encoding="utf-8")

    reseal_scenarios(authoring)

    metadata = load_bundle_v2(bundle).metadata
    assert ("contract_compiled" in metadata) is not written
    assert ("sealed_from" in metadata) is not written


@pytest.mark.parametrize(
    ("written", "root_app", "stamped"),
    [(True, False, False), (False, False, True), (False, True, True)],
)
def test_a_reseal_judges_an_adk_bundle_by_the_app_in_its_workdir(
    tmp_path: Path, written: bool, root_app: bool, stamped: bool
) -> None:
    from fi.alk.harness.bundle_author_v2 import _files
    from fi.alk.harness.bundle_v2 import BUNDLE_V2_MANIFEST, seal_bundle_v2

    # ``adk web`` runs in agents/, below the project root; a root package is not its app.
    source = tmp_path / "source"
    for app in ["agents/bug_agent", *(["other_agent"] if root_app else [])]:
        (source / app).mkdir(parents=True)
        (source / app / "__init__.py").write_text("", encoding="utf-8")
        (source / app / "agent.py").write_text("root_agent = object()\n", encoding="utf-8")
    (source / "pyproject.toml").write_text("[project]\nname='x'\nversion='1'\n", encoding="utf-8")
    authoring = _authoring(tmp_path)
    _write_chat_contract(
        authoring, command=["uv", "run", "adk", "web", "--port=9090"], workdir="agents"
    )
    contract = json.loads((authoring / "contract.json").read_text(encoding="utf-8"))
    contract["tools"] = [{"name": "status", "args": []}]
    (authoring / "contract.json").write_text(json.dumps(contract), encoding="utf-8")
    bundle = authoring / "environment-bundle"
    author_bundle_v2(source=source, job=_job(connector="auto"), authoring=authoring, output=bundle)
    if written:
        stale = {"kind": "http", "port": 9090, "path": "/run"}
        sealed = json.loads((bundle / "contract.json").read_text(encoding="utf-8"))
        sealed["runtime"]["interface"] = stale
        (bundle / "contract.json").write_text(json.dumps(sealed), encoding="utf-8")
        contract["runtime"]["interface"] = stale
        manifest = load_bundle_v2(bundle).model_copy(update={"files": _files(bundle)})
        manifest = manifest.model_copy(update={"digest": seal_bundle_v2(manifest)})
        (bundle / BUNDLE_V2_MANIFEST).write_text(
            json.dumps(manifest.model_dump(mode="json"), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    contract["tools"].append({"name": "history", "args": []})
    (authoring / "contract.json").write_text(json.dumps(contract), encoding="utf-8")

    reseal_scenarios(authoring)

    assert ("contract_compiled" in load_bundle_v2(bundle).metadata) is stamped


def test_a_reseal_leaves_an_adk_bundle_that_recorded_no_app_unstamped(tmp_path: Path) -> None:
    from fi.alk.harness.bundle_author_v2 import _files
    from fi.alk.harness.bundle_v2 import BUNDLE_V2_MANIFEST, seal_bundle_v2

    authoring, contract = _adk_build(tmp_path)
    bundle = authoring / "environment-bundle"
    manifest = load_bundle_v2(bundle)
    metadata = {k: v for k, v in manifest.metadata.items() if k != "adk_web_app"}
    manifest = manifest.model_copy(update={"metadata": metadata, "files": _files(bundle)})
    manifest = manifest.model_copy(update={"digest": seal_bundle_v2(manifest)})
    (bundle / BUNDLE_V2_MANIFEST).write_text(
        json.dumps(manifest.model_dump(mode="json"), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    contract["tools"].append({"name": "history", "args": []})
    (authoring / "contract.json").write_text(json.dumps(contract), encoding="utf-8")

    reseal_scenarios(authoring)

    assert "contract_compiled" not in load_bundle_v2(bundle).metadata


@pytest.mark.parametrize("template", [{"message": "{{new_message}}"}, "{{new_message}}"])
def test_a_reseal_stamps_an_adk_bundle_whose_build_kept_the_written_interface(
    tmp_path: Path, template: object
) -> None:
    # Two app packages: no build derives ADK's interface, so the written one is the build's.
    source = tmp_path / "source"
    for name in ("first_agent", "second_agent"):
        (source / name).mkdir(parents=True)
        (source / name / "__init__.py").write_text("", encoding="utf-8")
        (source / name / "agent.py").write_text("root_agent = object()\n", encoding="utf-8")
    (source / "pyproject.toml").write_text(
        "[project]\nname='agents'\nversion='1'\n", encoding="utf-8"
    )
    authoring = _authoring(tmp_path)
    _write_chat_contract(
        authoring,
        command=["uv", "run", "adk", "web", "--port=9090"],
        interface={
            "kind": "http", "port": 9090, "path": "/run", "request_template": template,
        },
    )
    contract = json.loads((authoring / "contract.json").read_text(encoding="utf-8"))
    contract["tools"] = [{"name": "status", "args": []}]
    (authoring / "contract.json").write_text(json.dumps(contract), encoding="utf-8")
    bundle = authoring / "environment-bundle"
    author_bundle_v2(source=source, job=_job(connector="auto"), authoring=authoring, output=bundle)
    contract["tools"].append({"name": "history", "args": []})
    (authoring / "contract.json").write_text(json.dumps(contract), encoding="utf-8")

    reseal_scenarios(authoring)

    metadata = load_bundle_v2(bundle).metadata
    assert "sealed_from" in metadata and "contract_compiled" in metadata


def test_a_reseal_leaves_a_contract_added_after_the_build_unstamped(tmp_path: Path) -> None:
    _source, authoring, _model, bundle, _ = _places(tmp_path, ir_seed=False)
    assert not (bundle / "contract.json").exists()
    (authoring / "contract.json").write_text(json.dumps({"modality": "chat"}), encoding="utf-8")

    reseal_scenarios(authoring)

    metadata = load_bundle_v2(bundle).metadata
    assert "sealed_from" not in metadata and "contract_compiled" not in metadata


def test_reseal_carries_an_added_scenario_into_the_sealed_bundle(tmp_path: Path) -> None:
    source = tmp_path / "provider-target"
    source.mkdir()
    authoring = _authoring(tmp_path)
    _write_voice_contract(authoring)
    job = HarnessJob.model_validate(
        {
            "job_id": "reseal-job",
            "run_id": "reseal-run",
            "execution": "hosted",
            "source": {"kind": "provider", "visibility": "public"},
            "agent": {
                "connector": "retell",
                "mode": ProviderExecutionMode.CONNECT_ONLY.value,
                "config": {"agent_id": "agent_existing"},
                "secret_refs": {
                    "RETELL_API_KEY": {
                        "manager": "platform-vault",
                        "key": "retell-key",
                        "purpose": "target_provider",
                    }
                },
            },
            "scenario_count": 1,
            "runtime": {
                "isolation": "dedicated_vm",
                "cpu_units": 2,
                "memory_mb": 4096,
                "parallelism": 1,
            },
        }
    )
    bundle = authoring / "environment-bundle"
    sealed = author_bundle_v2(source=source, job=job, authoring=authoring, output=bundle)
    added = authoring / "scenarios" / "two"
    shutil.copytree(authoring / "scenarios" / "one", added)
    (added / "scenario.json").write_text(
        json.dumps({"name": "two", "instruction": "Test two", "sub_goals": ["works"]}),
        encoding="utf-8",
    )

    digest = reseal_scenarios(authoring)

    resealed = load_bundle_v2(bundle)
    assert digest == resealed.digest != sealed.digest
    assert sorted(path.name for path in (bundle / "scenarios").iterdir()) == ["one", "two"]
    assert json.loads((bundle / "scenarios" / "two" / "scenario.json").read_text())[
        "scenario_key"
    ] == "two"
    preflight_bundle(
        bundle, resealed, parallelism=1, secret_refs={"RETELL_API_KEY": "target_provider"}
    )


@pytest.mark.parametrize("case", ["edited", "stale", "unimportable"])
def test_a_compile_seeds_world_sqlite_over_a_world_ir_it_does_not_import_to(
    tmp_path: Path, case: str
) -> None:
    """A stale canonical IR never seeds; the hashed world.sqlite does."""
    from fi.alk.harness.certification import GenericHarnessArtifactStore
    from fi.alk.harness.world_import.sqlite import import_sqlite_world

    source, authoring, source_model, _, _ = _places(tmp_path, ir_seed=False)
    with sqlite3.connect(authoring / "world.sqlite") as database:
        # Runtime validation records the World IR it imported from the SQLite seed.
        world = import_sqlite_world(database, source_model, validate=False).world
        if case == "edited":
            database.execute("UPDATE places SET label = 'renamed' WHERE id = 'home'")
        elif case == "unimportable":
            database.execute("ALTER TABLE places ADD COLUMN extra TEXT")
    if case == "stale":
        # An IR that went stale earlier, with world.sqlite unchanged since.
        with sqlite3.connect(":memory:") as database:
            database.execute("CREATE TABLE places (id TEXT PRIMARY KEY, label TEXT)")
            database.execute("INSERT INTO places VALUES ('home', 'stale')")
            world = import_sqlite_world(database, source_model, validate=False).world
    GenericHarnessArtifactStore(authoring / "generic-harness").write_world_ir(world)
    reseal_scenarios(authoring)

    # A later compile, as certify-only and validation make one.
    fresh = tmp_path / "fresh"
    author_bundle_v2(
        source=source,
        job=_job(connector="http", metadata={"generic_harness_v1": True}),
        authoring=authoring,
        output=fresh,
    )
    assert not (fresh / "seed" / "world-ir.json").exists()
    with sqlite3.connect(fresh / "seed" / "world.sqlite") as database:
        assert database.execute("SELECT label FROM places").fetchall() == [
            ("renamed" if case == "edited" else "home",)
        ]


def test_a_reseal_keeps_a_validation_repair_of_the_world(tmp_path: Path) -> None:
    from fi.alk.harness.authoring_runtime_validation import _stored_in_world
    from fi.alk.harness.certification import GenericHarnessArtifactStore
    from fi.alk.harness.world_ir import WorldRow, WorldTable, WorldValue

    source, authoring, source_model, bundle, _ = _places(tmp_path, ir_seed=True)
    store = GenericHarnessArtifactStore(authoring / "generic-harness")
    world = store.read_world_ir()
    [row] = world.tables[0].rows
    label = WorldValue.present(row.values["label"].logical_type, "repaired")
    repaired = world.model_copy(
        update={
            "tables": (
                WorldTable(
                    source_name="places",
                    rows=(
                        WorldRow(
                            identity=row.identity,
                            values={**row.values, "label": label},
                        ),
                    ),
                ),
            )
        }
    )
    # Runtime validation repairs the world, then the build seals it.
    store.write_world_ir(_stored_in_world(authoring, repaired, source_model))
    author_bundle_v2(
        source=source,
        job=_job(connector="http", metadata={"generic_harness_v1": True}),
        authoring=authoring,
        output=bundle,
    )
    # A scenario-only chat save reseals.
    scenario = authoring / "scenarios" / "one" / "scenario.json"
    scenario.write_text(
        json.dumps({"name": "one", "instruction": "Edited", "sub_goals": ["works"]}),
        encoding="utf-8",
    )

    reseal_scenarios(authoring)

    for ir in (bundle / "seed" / "world-ir.json", store.root / "world-ir.json"):
        assert "repaired" in ir.read_text(encoding="utf-8")


@pytest.mark.parametrize("ir_seed", [True, False])
def test_the_world_a_bundle_seeds_is_always_the_hashed_world_sqlite(
    tmp_path: Path, ir_seed: bool
) -> None:
    """The environment hash covers world.sqlite, not generic-harness/world-ir.json.

    Through a repair stored in the world or an IR recorded after the build, a reseal
    without and with a world edit, and certify-only's compile, the seeded world stays
    what world.sqlite imports to.
    """
    from fi.alk.harness.authoring_runtime_validation import _stored_in_world
    from fi.alk.harness.certification import GenericHarnessArtifactStore
    from fi.alk.harness.world_import.sqlite import import_sqlite_world
    from fi.alk.harness.world_ir import WorldRow, WorldTable, WorldValue

    source, authoring, source_model, bundle, _ = _places(tmp_path, ir_seed=ir_seed)
    store = GenericHarnessArtifactStore(authoring / "generic-harness")
    job = _job(connector="http", metadata={"generic_harness_v1": True})

    def imported() -> WorldIR:
        with sqlite3.connect(authoring / "world.sqlite") as database:
            return import_sqlite_world(database, source_model, validate=False).world

    def seeded(output: Path) -> WorldIR:
        ir = output / "seed" / "world-ir.json"
        if ir.is_file():
            return WorldIR.model_validate_json(ir.read_text(encoding="utf-8"))
        with sqlite3.connect(output / "seed" / "world.sqlite") as database:
            return import_sqlite_world(database, source_model, validate=False).world

    def holds(output: Path) -> None:
        assert seeded(output) == imported()
        preflight_bundle(output, load_bundle_v2(output), parallelism=1, secret_refs={})

    world = imported()
    if ir_seed:
        # A repair stored as runtime validation stores it, then the build seals it.
        [row] = world.tables[0].rows
        label = WorldValue.present(row.values["label"].logical_type, "repaired")
        world = _stored_in_world(
            authoring,
            world.model_copy(
                update={
                    "tables": (
                        WorldTable(
                            source_name="places",
                            rows=(
                                WorldRow(
                                    identity=row.identity,
                                    values={**row.values, "label": label},
                                ),
                            ),
                        ),
                    )
                }
            ),
            source_model,
        )
        store.write_world_ir(world)
        author_bundle_v2(source=source, job=job, authoring=authoring, output=bundle)
    else:
        # Runtime validation records the IR it imported, after the build sealed.
        store.write_world_ir(world)
    holds(bundle)
    # A scenario-only chat save, then a world edit, each resealed.
    (authoring / "scenarios" / "one" / "scenario.json").write_text(
        json.dumps({"name": "one", "instruction": "Edited", "sub_goals": ["works"]}),
        encoding="utf-8",
    )
    reseal_scenarios(authoring)
    holds(bundle)
    assert ("repaired" in seeded(bundle).model_dump_json()) is ir_seed
    with sqlite3.connect(authoring / "world.sqlite") as database:
        database.execute("UPDATE places SET label = 'renamed' WHERE id = 'home'")
    reseal_scenarios(authoring)
    holds(bundle)
    # The compile certify-only makes after its preparation.
    from fi.alk.harness.authoring_entrypoint import _refresh_source_facts

    _refresh_source_facts(job, source, authoring)
    fresh = tmp_path / "fresh"
    author_bundle_v2(source=source, job=job, authoring=authoring, output=fresh)
    holds(fresh)
    assert "renamed" in seeded(fresh).model_dump_json()


@pytest.mark.parametrize("ir_seed", [True, False])
@pytest.mark.parametrize("resealed", [True, False])
def test_a_certified_bundle_is_reused_only_while_it_seeds_world_sqlite(
    tmp_path: Path, resealed: bool, ir_seed: bool
) -> None:
    from fi.alk.harness.certification import GenericHarnessArtifactStore
    from fi.alk.harness.world_import.sqlite import import_sqlite_world

    source, authoring, source_model, bundle, sealed = _places(
        tmp_path, ir_seed=ir_seed, contract=True
    )
    root = authoring / "generic-harness"
    with sqlite3.connect(authoring / "world.sqlite") as database:
        world = import_sqlite_world(database, source_model, validate=False).world
    GenericHarnessArtifactStore(root).write_world_ir(world)
    shutil.copytree(bundle, root / "certified-bundle")
    certificate = HarnessCertification.create(
        status=CertificationStatus.CERTIFIED,
        source=CertificationSource(
            digest=source_fingerprint(source), schema_hash=source_model.fingerprint
        ),
        authoring=CertificationAuthoring(
            contract_hash=_artifact_digest(authoring / "contract.json"),
            world_ir_hash=world.fingerprint,
            scenario_set_hash=_artifact_digest(authoring / "scenarios"),
        ),
        compiler=CertificationCompiler(version="test", bundle_digest=sealed.digest),
        runtime=CertificationRuntime(snapshot="test", validation_attempts=1),
        checks=CertificationChecks(
            static=CheckStatus.PASSED,
            schema_and_seed=CheckStatus.PASSED,
            processes=CheckStatus.PASSED,
            chat_ingress=CheckStatus.PASSED,
            source_invariants=CheckStatus.PASSED,
            scenario_setup_ready="1/1",
            tool_contract="0/0",
            action_behavior="0/0",
            reset_equivalence=CheckStatus.PASSED,
            world_isolation=CheckStatus.PASSED,
        ),
        repairs=RepairHistory(
            decisions=(),
            results=(),
            compiler_candidates_used=0,
            environment_patches_used=0,
            scenario_patches_used=0,
        ),
    )
    (authoring / "runtime-validation.json").write_text(
        certificate.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )
    # A world edit after validation froze the bundle; a chat save reseals it.
    with sqlite3.connect(authoring / "world.sqlite") as database:
        database.execute("UPDATE places SET label = 'renamed' WHERE id = 'home'")
    if resealed:
        reseal_scenarios(authoring)

    def compile_() -> None:
        author_bundle_v2(
            source=source,
            job=_job(connector="http", metadata={"generic_harness_v1": True}),
            authoring=authoring,
            output=tmp_path / "out",
        )

    if not resealed:
        with pytest.raises(BundleAuthorError, match="world.sqlite"):
            compile_()
        return
    compile_()
    seed = tmp_path / "out" / "seed"
    if ir_seed:
        assert "renamed" in (seed / "world-ir.json").read_text(encoding="utf-8")
    else:
        with sqlite3.connect(seed / "world.sqlite") as database:
            assert database.execute("SELECT label FROM places").fetchall() == [
                ("renamed",)
            ]


@pytest.mark.parametrize("previously_held", [False, True])
def test_scenario_edit_with_invariant_checks_reseals_without_stale_holds(
    tmp_path: Path, previously_held: bool
) -> None:
    from fi.alk.harness.bundle_v2 import SCENARIO_INVARIANT_FAILURES, seal_bundle_v2
    from fi.alk.harness.source_data_invariants import ARTIFACT

    _, authoring, _, bundle, manifest = _places(tmp_path, ir_seed=True)
    if previously_held:
        manifest = manifest.model_copy(
            update={
                "metadata": {
                    **manifest.metadata,
                    SCENARIO_INVARIANT_FAILURES: {"one": ["no_overlap"]},
                }
            }
        )
        manifest = manifest.model_copy(update={"digest": seal_bundle_v2(manifest)})
        (bundle / "manifest.json").write_text(
            manifest.model_dump_json(indent=2) + "\n", encoding="utf-8"
        )
    (authoring / ARTIFACT).write_text(json.dumps({"checks": [{"name": "no_overlap"}]}))
    (authoring / "scenarios" / "one" / "scenario.json").write_text(
        json.dumps({"name": "one", "instruction": "Changed", "sub_goals": ["works"]}),
        encoding="utf-8",
    )

    digest = reseal_scenarios(authoring)
    assert digest != manifest.digest
    resealed = load_bundle_v2(bundle)
    assert resealed.digest == digest
    assert resealed.metadata.get(SCENARIO_INVARIANT_FAILURES, {}) == {}
    assert (
        json.loads((bundle / "scenarios" / "one" / "scenario.json").read_text())[
            "instruction"
        ]
        == "Changed"
    )


def test_reseal_without_a_sealed_bundle_changes_nothing(tmp_path: Path) -> None:
    assert reseal_scenarios(_authoring(tmp_path)) is None


def test_source_transport_reseal_names_the_scenario_and_field_it_stops_on(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_genuine_agent_source_scenarios import _reviewed_order_knowledge

    from fi.alk.harness import folder, source_grounding
    from fi.alk.harness.catalogue import Catalogue
    from fi.alk.harness.hosted_conversation import _workspace_archive
    from fi.alk.harness.scenario import Scenario
    from fi.alk.studio import serialize_environment_snapshot

    monkeypatch.setattr(
        source_grounding, "_harness_source_judge", lambda *_: (True, True, "")
    )
    reviewed = _reviewed_order_knowledge("Tuesday", infer_schema=True)
    snapshot = json.loads(serialize_environment_snapshot(reviewed))
    generated = source_transport.execute_request(
        json.dumps(
            {
                "version": source_transport.REQUEST_VERSION,
                "operation": "generate_scenarios",
                "snapshot": snapshot,
                "requested_count": 1,
                "environment_requirements": {"task": "Track an order"},
            }
        ).encode()
    )["result"]
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text("print('ready')\n", encoding="utf-8")
    authoring = _authoring(tmp_path)
    (authoring / "scenarios" / "one" / "scenario.json").write_text(
        json.dumps(
            {
                "name": "one",
                "instruction": "Open http://127.0.0.1:8080/reset?token=RT4821X",
                "sub_goals": ["works"],
            }
        ),
        encoding="utf-8",
    )
    # An older kit sealed replayed text as written.
    with monkeypatch.context() as older_kit:
        older_kit.setattr(folder, "refuse_rewriting_replayed_text", lambda *_: None)
        older_kit.setattr(folder, "clean_scenario_document", lambda document: document)
        folder.write_folder(
            folder.read_folder(authoring, "one"), Catalogue(), authoring
        )
        author_bundle_v2(
            source=source,
            job=_job(connector="auto"),
            authoring=authoring,
            output=authoring / "environment-bundle",
        )
    natives = [
        Scenario.model_validate(item["native"]) for item in generated["scenarios"]
    ]
    for native in natives:
        folder.write_folder(native, Catalogue(), authoring)
        (authoring / "scenarios" / native.name / "setup.py").unlink()
        (authoring / "scenarios" / native.name / "ready.py").unlink()

    response = source_transport.execute_request(
        json.dumps(
            {
                "version": source_transport.REQUEST_VERSION,
                "operation": "reseal_scenarios",
                "snapshot": snapshot,
                "authoring_archive_base64": base64.b64encode(
                    _workspace_archive(authoring)
                ).decode(),
                "mode": "existing_environment",
                "generated_scenario_keys": [item.scenario_key for item in natives],
            }
        ).encode()
    )

    assert response["error"]["code"] == "source_bundle_invalid", response
    message = response["error"]["message"]
    assert "'one'" in message and "instruction" in message, message
    assert "RT4821X" not in json.dumps(response)


@pytest.mark.parametrize("authored", [False, True])
def test_source_transport_reseals_generated_scenarios_in_current_archive(
    tmp_path: Path, authored: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_genuine_agent_source_scenarios import _reviewed_order_knowledge

    from fi.alk.harness import source_grounding

    # The reseal is a release check, which holds an unjudged case; no judge runs offline.
    monkeypatch.setattr(source_grounding, "_harness_source_judge", lambda *_: (True, True, ""))

    from fi.alk.harness.catalogue import Catalogue
    from fi.alk.harness.folder import read_folder, write_folder
    from fi.alk.harness.hosted_conversation import _workspace_archive
    from fi.alk.harness.scenario import Scenario
    from fi.alk.studio import serialize_environment_snapshot

    reviewed = _reviewed_order_knowledge("Tuesday", infer_schema=True)
    snapshot = json.loads(serialize_environment_snapshot(reviewed))
    generated = source_transport.execute_request(
        json.dumps(
            {
                "version": source_transport.REQUEST_VERSION,
                "operation": "generate_scenarios",
                "snapshot": snapshot,
                "requested_count": 3,
                "environment_requirements": {"task": "Track an order"},
            }
        ).encode()
    )["result"]
    pin = {
        "id": reviewed.snapshot_id,
        "digest": reviewed.snapshot_digest,
        "schema_digest": reviewed.simulation_schema_digest,
    }
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text("print('ready')\n", encoding="utf-8")
    authoring = _authoring(tmp_path)
    inherited = read_folder(authoring, "one")
    assert inherited is not None
    write_folder(inherited, Catalogue(), authoring)
    bundle = authoring / "environment-bundle"
    previous = author_bundle_v2(
        source=source,
        job=_job(connector="auto"),
        authoring=authoring,
        output=bundle,
    )
    assert "reviewed_source" not in previous.metadata
    inherited_root = bundle / "scenarios" / "one"
    inherited_before = {
        path.relative_to(inherited_root).as_posix(): path.read_bytes()
        for path in inherited_root.rglob("*")
        if path.is_file()
    }
    old_archive = _workspace_archive(authoring)
    natives = [
        Scenario.model_validate(item["native"]) for item in generated["scenarios"]
    ]
    wording_args = {}
    if authored:
        from fi.alk.harness.source_grounding import semantic_source_digest
        natives = [item.model_copy(update={"name": f"track_order_status_{index}", "instruction":"Ask about delivery of order 4821.", "use_case":"Track a delivery."}) for index,item in enumerate(natives)]
        wording_args = {"source_task":"Track an order", "writer_proved":True}
        (authoring/"proofs.json").write_text(json.dumps({item.scenario_key:{"holds":True,"ready":True,"solvable":True,"not_vacuous":True,"reviewed_source_digest":semantic_source_digest(item.fixture["reviewed_source"], item)} for item in natives}))
    for native in natives:
        write_folder(native, Catalogue(), authoring)
        if not authored:
            (authoring / "scenarios" / native.name / "setup.py").unlink()
            (authoring / "scenarios" / native.name / "ready.py").unlink()
    pin_body = json.dumps(pin, sort_keys=True, separators=(",", ":"))
    (authoring / "reviewed-source.json").write_text(pin_body, encoding="utf-8")
    native = natives[0]
    archive = _workspace_archive(authoring)

    response = source_transport.execute_request(
        json.dumps(
            {
                "version": source_transport.REQUEST_VERSION,
                "operation": "reseal_scenarios",
                "snapshot": snapshot,
                "authoring_archive_base64": base64.b64encode(archive).decode(),
                "mode": "existing_environment",
                **wording_args,
                "generated_scenario_keys": [item.scenario_key for item in natives],
            }
        ).encode()
    )

    assert response["ok"], response
    result = response["result"]
    assert result["reviewed_source"] == pin
    assert result["bundle_digest"] != previous.digest
    sealed = base64.b64decode(result["authoring_archive_base64"], validate=True)
    with tarfile.open(fileobj=io.BytesIO(sealed), mode="r:gz") as contents:
        names = contents.getnames()
        manifest = json.load(contents.extractfile("environment-bundle/manifest.json"))
        scenario = json.load(
            contents.extractfile(f"environment-bundle/scenarios/{native.name}/scenario.json")
        )
        assert contents.extractfile(
            f"environment-bundle/scenarios/{native.name}/setup.py"
        ).read().startswith(b"def setup(world):")
        assert contents.extractfile(
            f"environment-bundle/scenarios/{native.name}/ready.py"
        ).read().startswith(b"def ready(world):")
        assert contents.extractfile(
            "environment-bundle/reviewed-source.json"
        ).read() == pin_body.encode()
        archived_bodies = [
            contents.extractfile(member).read()
            for member in contents.getmembers()
            if member.isfile()
        ]
    assert manifest["digest"] == result["bundle_digest"]
    assert scenario["fixture"]["reviewed_source"] == native.fixture["reviewed_source"]
    with tarfile.open(fileobj=io.BytesIO(sealed), mode="r:gz") as contents:
        assert contents.extractfile("reviewed-source.json").read() == pin_body.encode()
        future_save = tmp_path / "future-save"
        contents.extractall(future_save)
    assert reseal_scenarios(future_save) == result["bundle_digest"]
    with tarfile.open(fileobj=io.BytesIO(sealed), mode="r:gz") as contents:
        inherited_after = {
            name.removeprefix("environment-bundle/scenarios/one/"): contents.extractfile(
                name
            ).read()
            for name in contents.getnames()
            if name.startswith("environment-bundle/scenarios/one/")
            and contents.getmember(name).isfile()
        }
    assert inherited_after == inherited_before
    assert "private_replacement_receipt" not in json.dumps(response)
    assert "ORDER_GRADER_SECRET_9X" not in json.dumps(response)
    assert "negative_control_output" not in json.dumps(response)
    assert "Use this deliberately incorrect candidate response" not in json.dumps(response)
    assert all(b"private_replacement_receipt" not in body for body in archived_bodies)
    assert all(b"ORDER_GRADER_SECRET_9X" not in body for body in archived_bodies)
    assert all(b"negative_control_output" not in body for body in archived_bodies)
    assert all("reviewed-source-snapshot.json" not in name for name in names)

    def reseal(candidate_snapshot, candidate_archive, keys=None):
        return source_transport.execute_request(
            json.dumps(
                {
                    "version": source_transport.REQUEST_VERSION,
                    "operation": "reseal_scenarios",
                    "snapshot": candidate_snapshot,
                    "authoring_archive_base64": base64.b64encode(
                        candidate_archive
                    ).decode(),
                    "mode": "existing_environment",
                    **wording_args,
                    "generated_scenario_keys": keys
                    or [item.scenario_key for item in natives],
                }
            ).encode()
        )

    old = reseal(snapshot, old_archive)
    assert old["error"]["code"] == "source_suite_invalid"

    changed = _reviewed_order_knowledge("Thursday", infer_schema=True)
    wrong_pin = reseal(
        json.loads(serialize_environment_snapshot(changed)), archive
    )
    assert wrong_pin["error"]["code"] == "source_suite_invalid"

    wrong_keys = reseal(snapshot, archive, [native.scenario_key])
    assert wrong_keys["error"]["code"] == "source_suite_invalid"

    inherited_path = authoring / "scenarios" / "one" / "scenario.json"
    changed_inherited = json.loads(inherited_path.read_text(encoding="utf-8"))
    changed_inherited["instruction"] = "Changed inherited task"
    inherited_path.write_text(json.dumps(changed_inherited), encoding="utf-8")
    changed = reseal(snapshot, _workspace_archive(authoring))
    assert changed["error"]["code"] == "source_suite_invalid"
    shutil.rmtree(authoring / "scenarios" / "one")
    shutil.copytree(bundle / "scenarios" / "one", authoring / "scenarios" / "one")

    shutil.rmtree(authoring / "scenarios" / "one")
    dropped = reseal(snapshot, _workspace_archive(authoring))
    assert dropped["error"]["code"] == "source_suite_invalid"
    shutil.copytree(bundle / "scenarios" / "one", authoring / "scenarios" / "one")

    forged = native.model_copy(update={"name": "forged", "scenario_key": "forged"})
    write_folder(forged, Catalogue(), authoring)
    forged_result = reseal(snapshot, _workspace_archive(authoring))
    assert forged_result["error"]["code"] == "source_suite_invalid"
    shutil.rmtree(authoring / "scenarios" / "forged")

    prior_pin = {
        "id": "source_snapshot_" + "a" * 16,
        "digest": "sha256:" + "a" * 64,
        "schema_digest": "sha256:" + "b" * 64,
    }
    prior = load_bundle_v2(bundle)
    prior = prior.model_copy(
        update={"metadata": {**prior.metadata, "reviewed_source": prior_pin}}
    )
    prior = prior.model_copy(update={"digest": seal_bundle_v2(prior)})
    (bundle / "manifest.json").write_text(
        json.dumps(prior.model_dump(mode="json")), encoding="utf-8"
    )
    replaced_pin = reseal(snapshot, _workspace_archive(authoring))
    assert replaced_pin["ok"], replaced_pin
    assert replaced_pin["result"]["reviewed_source"] == pin

    shutil.rmtree(authoring / "scenarios" / natives[-1].name)
    missing = reseal(snapshot, _workspace_archive(authoring))
    assert missing["error"]["code"] == "source_suite_invalid"
    write_folder(natives[-1], Catalogue(), authoring)

    scenario_path = authoring / "scenarios" / native.name / "scenario.json"
    unrelated_document = json.loads(scenario_path.read_text(encoding="utf-8"))
    unrelated_document["instruction"] = "Book a flight to Paris."
    scenario_path.write_text(json.dumps(unrelated_document), encoding="utf-8")
    unrelated = reseal(snapshot, _workspace_archive(authoring))
    assert unrelated["error"]["code"] == "source_suite_invalid"
    write_folder(native, Catalogue(), authoring)

    setup_path = authoring / "scenarios" / native.name / "setup.py"
    setup_path.write_text("def setup(world):\n    world.delete_everything()\n")
    tampered_script = reseal(snapshot, _workspace_archive(authoring))
    assert tampered_script["error"]["code"] == "source_suite_invalid"
    write_folder(native, Catalogue(), authoring)

    manifest_path = bundle / "manifest.json"
    tampered_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    tampered_manifest["digest"] = "sha256:" + "0" * 64
    manifest_path.write_text(json.dumps(tampered_manifest), encoding="utf-8")
    tampered = reseal(snapshot, _workspace_archive(authoring))
    assert tampered["error"]["code"] == "source_bundle_invalid"


def test_source_transport_reseals_strict_reviewed_build_archive(tmp_path: Path) -> None:
    from test_genuine_agent_source_scenarios import _reviewed_order_knowledge

    from fi.alk.harness.catalogue import Catalogue
    from fi.alk.harness.folder import write_folder
    from fi.alk.harness.hosted_conversation import _workspace_archive
    from fi.alk.harness.reviewed_build import PIN_FILE
    from fi.alk.harness.scenario import Scenario
    from fi.alk.studio import serialize_environment_snapshot

    reviewed = _reviewed_order_knowledge("Tuesday", infer_schema=True)
    snapshot = json.loads(serialize_environment_snapshot(reviewed))
    generated = source_transport.execute_request(
        json.dumps(
            {
                "version": source_transport.REQUEST_VERSION,
                "operation": "generate_scenarios",
                "snapshot": snapshot,
                "requested_count": 3,
                "environment_requirements": {"task": "Track an order"},
            }
        ).encode()
    )["result"]
    pin = {
        "id": reviewed.snapshot_id,
        "digest": reviewed.snapshot_digest,
        "schema_digest": reviewed.simulation_schema_digest,
    }
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text("print('ready')\n", encoding="utf-8")
    authoring = _authoring(tmp_path)
    shutil.rmtree(authoring / "scenarios")
    natives = [
        Scenario.model_validate(item["native"]) for item in generated["scenarios"]
    ]
    for native in natives:
        write_folder(native, Catalogue(), authoring)
    (authoring / PIN_FILE).write_text(json.dumps(pin), encoding="utf-8")
    author_bundle_v2(
        source=source,
        job=_job(connector="auto", scenario_count=3),
        authoring=authoring,
        output=authoring / "environment-bundle",
    )
    response = source_transport.execute_request(
        json.dumps(
            {
                "version": source_transport.REQUEST_VERSION,
                "operation": "reseal_scenarios",
                "snapshot": snapshot,
                "authoring_archive_base64": base64.b64encode(
                    _workspace_archive(authoring)
                ).decode(),
                "mode": "reviewed_build",
                "generated_scenario_keys": [item.scenario_key for item in natives],
            }
        ).encode()
    )
    assert response["ok"], response
    assert response["result"]["reviewed_source"] == pin


def _places(tmp_path: Path, *, ir_seed: bool, contract: bool = False):
    """A generic-harness world of places, built and sealed with an IR or SQLite seed."""
    from fi.alk.harness.source_model import LogicalType, SourceColumn, SourceTable
    from fi.alk.harness.world_import.sqlite import import_sqlite_world

    source = tmp_path / "source"
    (source / "db").mkdir(parents=True)
    (source / "agent.py").write_text("print('ok')\n", encoding="utf-8")
    (source / "db" / "schema.sql").write_text(
        "CREATE TABLE places (id TEXT PRIMARY KEY, label TEXT);\n", encoding="utf-8"
    )
    authoring = _authoring(tmp_path)
    artifact_root = authoring / "generic-harness"
    artifact_root.mkdir()
    columns = tuple(
        SourceColumn(name=name, logical_type=LogicalType.STRING, native_type="text", nullable=name != "id", has_default=False)
        for name in ("id", "label")
    )
    source_model = SourceModel.create(
        source_digest="sha256:" + source_fingerprint(source),
        engine="postgres",
        tables=(SourceTable(name="places", columns=columns, primary_key=("id",)),),
    )
    (artifact_root / "source-model.json").write_text(source_model.model_dump_json(), encoding="utf-8")
    with sqlite3.connect(authoring / "world.sqlite") as database:
        database.execute("CREATE TABLE places (id TEXT PRIMARY KEY, label TEXT)")
        database.execute("INSERT INTO places VALUES ('home', 'home')")
    with sqlite3.connect(authoring / "world.sqlite") as database:
        world = import_sqlite_world(database, source_model, validate=False).world
    if ir_seed:
        (artifact_root / "world-ir.json").write_text(
            world.model_dump_json(indent=2) + "\n", encoding="utf-8"
        )
    if contract:
        (authoring / "contract.json").write_text(
            json.dumps({"modality": "chat", "tools": []}), encoding="utf-8"
        )
    bundle = authoring / "environment-bundle"
    sealed = author_bundle_v2(
        source=source,
        job=_job(connector="http", metadata={"generic_harness_v1": True}),
        authoring=authoring,
        output=bundle,
    )
    return source, authoring, source_model, bundle, sealed


@pytest.mark.parametrize(
    ("ir_seed", "through_save_world"), [(True, False), (True, True), (False, True)]
)
def test_a_changed_world_reaches_the_sealed_seed_on_reseal(
    tmp_path: Path, ir_seed: bool, through_save_world: bool
) -> None:
    source, authoring, source_model, bundle, sealed = _places(tmp_path, ir_seed=ir_seed)
    artifact_root = authoring / "generic-harness"
    assert (bundle / "seed" / "world-ir.json").is_file() is ir_seed

    if through_save_world:
        from fi.alk.harness.world.snapshot import save

        # What save_world writes: the world's own SQLite file in the authoring root.
        changed = GeneratedWorld(":memory:")
        changed.connection.executescript(
            "CREATE TABLE places (id TEXT PRIMARY KEY, label TEXT);"
            "INSERT INTO places VALUES ('home', 'renamed');"
        )
        changed.connection.commit()
        save(changed, authoring)
    else:
        with sqlite3.connect(authoring / "world.sqlite") as database:
            database.execute("UPDATE places SET label = 'renamed' WHERE id = 'home'")
    digest = reseal_scenarios(authoring)

    assert digest is not None and digest != sealed.digest
    preflight_bundle(bundle, load_bundle_v2(bundle), parallelism=1, secret_refs={})
    if ir_seed:
        for ir in (bundle / "seed" / "world-ir.json", artifact_root / "world-ir.json"):
            assert "renamed" in ir.read_text(encoding="utf-8")
    else:
        with sqlite3.connect(bundle / "seed" / "world.sqlite") as database:
            labels = database.execute("SELECT label FROM places").fetchall()
        assert labels == [("renamed",)]
    assert reseal_scenarios(authoring) == digest


def test_an_actor_who_speaks_on_calls_is_sealed_in_the_one_actor_list(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text("print('ok')\n", encoding="utf-8")
    authoring = _authoring(tmp_path)
    (authoring / "actors.json").write_text(
        json.dumps(
            {
                "actors": [
                    {"id": "partner", "name": "Sam", "role": "the person's partner", "channel": "audio_mix"}
                ]
            }
        ),
        encoding="utf-8",
    )

    output = tmp_path / "bundle"
    author_bundle_v2(
        source=source,
        job=_job(connector="http", scenario_count=1),
        authoring=authoring,
        output=output,
    )
    manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
    sealed = {one["path"] for one in manifest["files"]}
    assert "actors.json" in sealed
    assert sealed.isdisjoint({"sub_actors.json", "call_actors.json"})
    assert json.loads((output / "actors.json").read_text())["actors"][0]["channel"] == "audio_mix"


def test_a_bundle_with_actors_seals_the_rules_its_release_checks_them_by(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text("print('ok')\n", encoding="utf-8")
    authoring = _authoring(tmp_path)
    (authoring / "actors.json").write_text(
        '{"actors": [{"id": "reviewer", "name": "Robin"}]}\n', encoding="utf-8"
    )

    output = tmp_path / "bundle"
    author_bundle_v2(
        source=source,
        job=_job(connector="http", scenario_count=1),
        authoring=authoring,
        output=output,
    )
    manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
    assert {"actors.json", "actor_rules.json"} <= {
        one["path"] for one in manifest["files"]
    }
    rules = json.loads((output / "actor_rules.json").read_text(encoding="utf-8"))
    assert set(rules["records"]) == {"actors.json"}


@pytest.mark.parametrize("roles", [None, {"knowledge/answers.md": "evaluator_only"}], ids=["no-roles", "evaluator-only"])
def test_a_bundle_seals_its_evaluator_only_attached_files_and_never_ships_them(tmp_path: Path, roles) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text("print('ok')\n", encoding="utf-8")
    authoring = _authoring(tmp_path)
    (authoring / "knowledge").mkdir()
    (authoring / "knowledge" / "answers.md").write_text("Refund 18.00\n", encoding="utf-8")
    if roles is not None:
        (authoring / "knowledge" / "roles.json").write_text(json.dumps(roles), encoding="utf-8")

    output = tmp_path / "bundle"
    author_bundle_v2(source=source, job=_job(connector="http", scenario_count=1), authoring=authoring, output=output)

    sealed = {one["path"] for one in json.loads((output / "manifest.json").read_text(encoding="utf-8"))["files"]}
    # The attached files themselves are never in the bundle the agent's runtime is built from.
    assert not any(path.startswith("knowledge/") for path in sealed)
    if roles is None:
        # Neither actors nor evaluator-only files: sealed exactly as before.
        assert "actor_rules.json" not in sealed
    else:
        rules = json.loads((output / "actor_rules.json").read_text(encoding="utf-8"))
        assert "answers.md" in rules["evaluator_only"]["files"] and "actors.json" not in sealed


def test_a_bundle_whose_attached_file_has_an_unknown_role_seals_it_as_evaluator_only(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text("print('ok')\n", encoding="utf-8")
    authoring = _authoring(tmp_path)
    (authoring / "knowledge").mkdir()
    (authoring / "knowledge" / "roles.json").write_text(json.dumps({"knowledge/answers.md": "private"}), encoding="utf-8")

    output = tmp_path / "b"
    author_bundle_v2(source=source, job=_job(connector="http", scenario_count=1), authoring=authoring, output=output)

    rules = json.loads((output / "actor_rules.json").read_text(encoding="utf-8"))
    assert "answers.md" in rules["evaluator_only"]["files"]


def test_a_world_without_actors_gets_the_full_action_log(tmp_path: Path) -> None:
    from fi.alk.harness.bundle_author_v2 import _action_log_seed

    without = _action_log_seed(tmp_path)
    assert "actor_id text" in without and "outcome text" in without and "effect text" in without
    assert "INSERT INTO public._alk_actors" not in without
    (tmp_path / "actors.json").write_text(
        '{"actors": [{"id": "reviewer", "name": "Robin"}]}\n', encoding="utf-8"
    )
    with_actors = _action_log_seed(tmp_path)
    assert "actor_id text" in with_actors and "INSERT INTO public._alk_actors" in with_actors


# The platform pins the same digest for the same files (test_harness_versioning_reseal.py).
GOLDEN_SEALED_FROM = (
    "sha256:402ed05450abe6c943865dd538ebd78e94d15c7e7a15d9b6a934e51cf4d26d3e"
)


def test_sealed_from_digests_only_the_reseal_inputs(tmp_path: Path) -> None:
    folder = tmp_path / "scenarios" / "r\u00e9servation"
    (folder / "__pycache__").mkdir(parents=True)
    (folder / "scenario.json").write_bytes(b'{"name": "r"}')
    (folder / "__pycache__" / "x.pyc").write_bytes(b"x")
    for skipped in ("outbound-spool", "telemetry"):
        (folder / skipped).mkdir()
        (folder / skipped / "x.json").write_bytes(b"x")
    nested = tmp_path / "scenarios" / "nested" / "deeper"
    nested.mkdir(parents=True)
    (nested / "ready.py").write_bytes(b"def ready(world): ...")
    (tmp_path / "contract.json").write_bytes(b"{}")
    (tmp_path / "sub_goals.json").write_bytes(b"[]")
    (tmp_path / "world.sqlite").write_bytes(b"world")
    (tmp_path / "simulator_prompt.md").write_bytes(b"not carried")

    assert sealed_from(tmp_path) == GOLDEN_SEALED_FROM


@pytest.mark.parametrize("ir_seed", [True, False])
def test_a_bundle_keeps_the_stamp_of_the_world_it_was_sealed_from(
    tmp_path: Path, ir_seed: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, authoring, _, bundle, _ = _places(tmp_path, ir_seed=ir_seed)
    with sqlite3.connect(authoring / "world.sqlite") as database:
        database.execute("UPDATE places SET label = 'first' WHERE id = 'home'")
    reseal_scenarios(authoring)
    stamp = load_bundle_v2(bundle).metadata["sealed_from"]
    assert stamp == sealed_from(authoring)
    preflight_bundle(bundle, load_bundle_v2(bundle), parallelism=1, secret_refs={})

    # A later world edit whose reseal fails leaves the bundle stamped for the first.
    with sqlite3.connect(authoring / "world.sqlite") as database:
        database.execute("UPDATE places SET label = 'second' WHERE id = 'home'")

    def fails(*_args: object) -> None:
        raise RuntimeError("reseal failed")

    monkeypatch.setattr("fi.alk.harness.bundle_author_v2._reseeded", fails)
    with pytest.raises(RuntimeError):
        reseal_scenarios(authoring)
    assert load_bundle_v2(bundle).metadata["sealed_from"] == stamp
    assert sealed_from(authoring) != stamp


@pytest.mark.parametrize(
    ("seed", "carried"),
    [
        (("world.sqlite",), True),
        (("world-ir.json", "source-model.json"), True),
        (("world-ir.json",), False),
        (("world.sql",), False),
    ],
)
def test_a_bundle_is_stamped_only_when_a_reseal_carries_its_world(
    tmp_path: Path, seed: tuple[str, ...], carried: bool
) -> None:
    authoring, staging = tmp_path / "authoring", tmp_path / "staging"
    (staging / "seed").mkdir(parents=True)
    authoring.mkdir()
    for name in seed:
        (staging / "seed" / name).write_bytes(b"built")
    assert _carries_world(authoring, staging) is True

    (authoring / "world.sqlite").write_bytes(b"edited")

    assert _carries_world(authoring, staging) is carried


def test_bundle_retains_unused_static_credential_inventory_without_blocking(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text("print('source')")
    (source / "optional.py").write_text(
        "import os\ndef unused(): return os.environ['UNUSED_TOKEN']\n"
    )
    authoring = _authoring(tmp_path)
    _write_voice_contract(authoring)
    output = tmp_path / "bundle"
    author_bundle_v2(
        source=source, job=_job(connector="auto"), authoring=authoring, output=output
    )
    inventory = json.loads((output / "credentials.json").read_text())
    unused = next(
        item
        for item in inventory["requirements"]
        if item["environment_name"] == "UNUSED_TOKEN"
    )
    assert unused["status"] == "missing"
    assert unused["required"] is True

@pytest.mark.parametrize("version", ["3.12", "3.12.8"])
def test_native_runtime_honors_declared_python_version(tmp_path: Path, version: str) -> None:
    (tmp_path / "agent.py").write_text("print('agent')\n")
    (tmp_path / "Dockerfile").write_text("FROM python:3.14\n")
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='agent'\nversion='1'\nrequires-python='>=3.12'\n"
    )
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    plan = resolve_environment_plan(
        tmp_path, _job(connector="http"),
        contract_runtime={"language": "python", "version": version, "command": ["python", "agent.py"]},
    )
    process = next(p for p in plan.processes if p.name == "agent")
    command = process.build_commands[0]
    assert command[command.index("--python") + 1] == "==3.12.*,>=3.12"
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before

@pytest.mark.parametrize("version", ["3.10+", "3.12+"])
def test_native_runtime_reads_a_saved_plus_version_as_a_floor(tmp_path: Path, version: str) -> None:
    """Contracts written by an earlier kit can carry README wording such as ``3.10+``."""
    (tmp_path / "agent.py").write_text("print('agent')\n")
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='agent'\nversion='1'\nrequires-python='>=3.12'\n"
    )
    plan = resolve_environment_plan(
        tmp_path, _job(connector="http"),
        contract_runtime={"language": "python", "version": version, "command": ["python", "agent.py"]},
    )
    process = next(p for p in plan.processes if p.name == "agent")
    command = process.build_commands[0]
    assert command[command.index("--python") + 1] == "python3.12"

@pytest.mark.parametrize("version", ["3.11.9", "nonsense", "3.12garbage"])
def test_native_runtime_rejects_invalid_declared_python(tmp_path: Path, version: str) -> None:
    (tmp_path / "agent.py").write_text("print('agent')\n")
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='agent'\nversion='1'\nrequires-python='>=3.12'\n"
    )
    with pytest.raises(BundleAuthorError, match="generated_runtime_python_version_unsupported"):
        resolve_environment_plan(
            tmp_path, _job(connector="http"),
            contract_runtime={"language": "python", "version": version, "command": ["python", "agent.py"]},
        )


@pytest.mark.parametrize("child", [".", "packages/chat", "-chat"])
def test_native_bun_plan_installs_locked_root_and_preserves_child_command(
    tmp_path: Path, child: str
) -> None:
    (tmp_path / "package.json").write_text(
        json.dumps(
            {
                "name": "plain-chat" if child == "." else "workspace-bot",
                "packageManager": "bun@1.3.14",
            }
        )
    )
    (tmp_path / "bun.lock").write_text('{"lockfileVersion": 1}')
    component = tmp_path / child
    component.mkdir(parents=True, exist_ok=True)
    if child != ".":
        (component / "package.json").write_text('{"name":"chat"}')
    (component / "server.ts").write_text("Bun.serve({fetch: () => new Response('ok')})")
    plan = resolve_environment_plan(
        tmp_path,
        _job(connector="auto"),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime={
            "language": "bun",
            "version": "1.3.14",
            "execution": "native",
            "workdir": child,
            "command": ["bun", "run", "server.ts"],
            "install": "touch /tmp/must-not-execute",
            "workspaces": {"project": "files"},
            "interface": {"kind": "http", "port": 8001},
        },
    )
    agent = next(process for process in plan.processes if process.name == "agent")
    assert agent.working_directory == "."
    assert agent.workspaces == {
        "project": "files" if child == "." else child + "/files"
    }
    assert agent.build_commands[-1] == ["bun", "install", "--frozen-lockfile"]
    assert agent.run_command == (
        ["bun", "run", "server.ts"]
        if child == "."
        else [
            "sh",
            "-c",
            'cd "./$1" && shift && exec "$@"',
            "alk-source-process",
            child,
            "bun",
            "run",
            "server.ts",
        ]
    )
    assert "must-not-execute" not in repr(agent.build_commands)


@pytest.mark.parametrize(
    "manifest,lock,version,command,error",
    [
        ({}, True, "", ["bun", "run", "server.ts"], "package_manager_missing"),
        (
            {"packageManager": "bun@latest"},
            True,
            "",
            ["bun", "run", "server.ts"],
            "package_manager_unpinned",
        ),
        (
            {"packageManager": "npm@10.0.0"},
            True,
            "",
            ["bun", "run", "server.ts"],
            "package_manager_unpinned",
        ),
        (
            {"packageManager": "bun@1.3.14"},
            False,
            "",
            ["bun", "run", "server.ts"],
            "lock_required",
        ),
        (
            {"packageManager": "bun@1.3.14"},
            True,
            "1.3.13",
            ["bun", "run", "server.ts"],
            "version_mismatch",
        ),
        (
            {"packageManager": "bun@1.3.14"},
            True,
            "",
            ["sh", "-c", "bun server.ts"],
            "command_required",
        ),
        ([], True, "", ["bun", "run", "server.ts"], "manifest_invalid"),
    ],
)
def test_native_bun_rejects_invalid_source(
    tmp_path: Path, manifest, lock, version, command, error: str
) -> None:
    from fi.alk.harness.bundle_author_v2 import _plan_source_process

    (tmp_path / "package.json").write_text(json.dumps(manifest))
    if lock:
        (tmp_path / "bun.lock").write_text("{}")
    with pytest.raises(BundleAuthorError, match=error):
        _plan_source_process(
            tmp_path,
            language="bun",
            name="agent",
            root=tmp_path,
            entry=None,
            control=True,
            needs_secrets=False,
            version=version,
            run_override=command,
        )


def test_native_bun_requires_matching_installed_toolchain(tmp_path: Path) -> None:
    from fi.alk.harness.bundle_author_v2 import _plan_source_process

    (tmp_path / "package.json").write_text('{"packageManager":"bun@1.3.14"}')
    (tmp_path / "bun.lockb").write_bytes(b"frozen")
    process = _plan_source_process(
        tmp_path,
        language="bun",
        name="agent",
        root=tmp_path,
        entry=None,
        control=True,
        needs_secrets=False,
        run_override=["bun", "server.ts"],
    )
    command = [sys.executable, *process.build_commands[0][1:]]
    missing = subprocess.run(
        command, env={"PATH": str(tmp_path)}, capture_output=True, text=True
    )
    assert missing.returncode != 0
    assert "runtime_bun_toolchain_missing" in missing.stderr
    binary = tmp_path / "bun"
    binary.write_text("#!/bin/sh\necho 1.3.13\n")
    binary.chmod(0o755)
    wrong = subprocess.run(
        command, env={"PATH": str(tmp_path)}, capture_output=True, text=True
    )
    assert wrong.returncode != 0
    assert "runtime_bun_toolchain_version_mismatch" in wrong.stderr
    binary.write_text("#!/bin/sh\necho 1.3.14\n")
    matching = subprocess.run(
        command, env={"PATH": str(tmp_path)}, capture_output=True, text=True
    )
    assert matching.returncode == 0
    assert matching.stdout.strip() == "Bun toolchain 1.3.14"


def test_native_bun_rejects_ambiguous_and_symlink_lock(tmp_path: Path) -> None:
    from fi.alk.harness.bundle_author_v2 import _plan_source_process

    (tmp_path / "package.json").write_text('{"packageManager":"bun@1.3.14"}')
    (tmp_path / "bun.lock").write_text("{}")
    (tmp_path / "bun.lockb").write_bytes(b"frozen")
    kwargs = dict(
        language="bun",
        name="agent",
        root=tmp_path,
        entry=None,
        control=True,
        needs_secrets=False,
        run_override=["bun", "server.ts"],
    )
    with pytest.raises(BundleAuthorError, match="lock_required"):
        _plan_source_process(tmp_path, **kwargs)
    (tmp_path / "bun.lockb").unlink()
    (tmp_path / "bun.lock").unlink()
    (tmp_path / "bun.lock").symlink_to(tmp_path / "package.json")
    with pytest.raises(BundleAuthorError, match="manifest_unsafe"):
        _plan_source_process(tmp_path, **kwargs)


_NODE_CHAT_SERVER = """\
const http = require("node:http");

const orders = { A1: { status: "shipped", total: 42 } };
const tools = {
  lookup_order: ({ order_id }) => orders[order_id] ?? null,
  refund_order: ({ order_id }) => {
    if (!orders[order_id]) throw new Error("unknown order " + order_id);
    orders[order_id].status = "refunded";
    return { refunded: order_id };
  },
};

function run(id, name, args) {
  try {
    return { id, name, arguments: args, result: tools[name](args), error: false };
  } catch (error) {
    return { id, name, arguments: args, result: { message: error.message }, error: true };
  }
}

http
  .createServer((request, response) => {
    if (request.method === "GET" && request.url === "/health") {
      response.writeHead(200).end("ok");
      return;
    }
    let body = "";
    request.on("data", (chunk) => (body += chunk));
    request.on("end", () => {
      const { message } = JSON.parse(body);
      const rows = [run("call-1", "lookup_order", { order_id: "A1" })];
      if (message.includes("refund")) rows.push(run("call-2", "refund_order", { order_id: "B2" }));
      response.writeHead(200, { "content-type": "application/json" });
      response.end(JSON.stringify({ reply: "Order A1 is " + rows[0].result.status + ".", tools: rows }));
    });
  })
  .listen(Number(process.env.PORT ?? 8080), "127.0.0.1");
"""

_NODE_JSON_INTERFACE = {
    "kind": "http",
    "port": 8080,
    "path": "/chat",
    "health_path": "/health",
    "protocol": "json_template",
    "include_tools": False,
    "request_template": {"message": "{{new_message_content}}"},
    "response_path": "reply",
    "completed_tools": {
        "items_path": "tools",
        "id_path": "id",
        "name_path": "name",
        "arguments_path": "arguments",
        "result_path": "result",
        "error_path": "error",
    },
}


def _node_package(root: Path, *, manager: str = "npm@10.9.2", **extra) -> None:
    root.mkdir(parents=True, exist_ok=True)
    manifest = {"name": "order-chat", "packageManager": manager, **extra}
    (root / "package.json").write_text(json.dumps(manifest))
    (root / "package-lock.json").write_text('{"lockfileVersion": 3}')


def _node_plan_kwargs(root: Path, **changes):
    return {
        "language": "node",
        "name": "agent",
        "root": root,
        "entry": None,
        "control": True,
        "needs_secrets": False,
        "run_override": ["node", "server.js"],
        **changes,
    }


_NPM_INSTALL_ARGV = ["env", "COREPACK_ENV_FILE=0", "corepack", "npm", "ci", "--ignore-scripts"]


@pytest.mark.parametrize("workdir", [".", "apps/chat"])
def test_native_node_plan_installs_and_starts_in_its_workdir(
    tmp_path: Path, workdir: str
) -> None:
    component = tmp_path / workdir
    _node_package(component)
    (component / "server.js").write_text(_NODE_CHAT_SERVER)
    plan = resolve_environment_plan(
        tmp_path,
        _job(connector="auto"),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime={
            "language": "node",
            "version": "22",
            "execution": "native",
            "workdir": workdir,
            "command": ["node", "server.js"],
            "install": "touch /tmp/must-not-execute",
            "workspaces": {"project": "files"},
            "interface": _NODE_JSON_INTERFACE,
        },
    )
    assert plan.packaging == "generated_node"
    agent = next(process for process in plan.processes if process.name == "agent")
    assert agent.working_directory == workdir
    assert agent.workspaces == {"project": "files"}
    probe, install = agent.build_commands
    assert probe[:3] == ["python3", "-I", "-c"] and len(probe) == 4
    assert install == _NPM_INSTALL_ARGV
    assert agent.run_command == ["node", "server.js"]
    assert "must-not-execute" not in repr(agent.build_commands)
    # ALK wires Node's own in-process tool trace preload, never Python's tracer or bindings.
    assert agent.environment["HARNESS_TOOL_TRACE"] == "{{WORLD_DIR}}/agent-tool-calls.jsonl"
    assert agent.environment["ALK_NODE_TOOL_TRACE"] == "1"
    assert "ALK_OBSERVE_FRAMEWORKS" not in agent.environment
    assert "ALK_TOOL_TRACE_BINDINGS" not in agent.environment


def test_native_node_is_read_from_its_command_without_python_tracing(
    tmp_path: Path,
) -> None:
    _node_package(tmp_path)
    (tmp_path / "server.js").write_text(_NODE_CHAT_SERVER)
    runtime = {
        "execution": "native",
        "command": ["node", "server.js"],
        "interface": _NODE_JSON_INTERFACE,
    }
    plan = resolve_environment_plan(
        tmp_path,
        _job(connector="auto"),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime=runtime,
    )
    agent = next(process for process in plan.processes if process.name == "agent")
    assert plan.packaging == "generated_node"
    assert agent.build_commands[-1] == _NPM_INSTALL_ARGV
    assert len(agent.build_commands) == 2
    assert agent.environment["HARNESS_TOOL_TRACE"] == "{{WORLD_DIR}}/agent-tool-calls.jsonl"
    assert agent.environment["ALK_NODE_TOOL_TRACE"] == "1"
    assert "ALK_OBSERVE_FRAMEWORKS" not in agent.environment
    assert "ALK_TOOL_TRACE_BINDINGS" not in agent.environment
    with pytest.raises(BundleAuthorError, match="runtime_node_http_interface_required"):
        resolve_environment_plan(
            tmp_path,
            _job(connector="auto"),
            contract_modality="chat",
            contract_interface_kind="websocket",
            contract_runtime={
                **runtime,
                "language": "node",
                "interface": {"kind": "websocket", "protocol": "fi.alk"},
            },
        )


@pytest.mark.parametrize(
    "manifest,files,changes,error",
    [
        (None, ["package-lock.json"], {}, "package_manager_missing"),
        ({"packageManager": "npm@latest"}, ["package-lock.json"], {}, "package_manager_unpinned"),
        ({"packageManager": "npm@10"}, ["package-lock.json"], {}, "package_manager_unpinned"),
        ({"packageManager": "bun@1.3.14"}, ["bun.lock"], {}, "package_manager_unpinned"),
        ({"packageManager": "pnpm@9.15.4"}, [], {}, "lock_required"),
        ({"packageManager": "yarn@4.5.0"}, [], {}, "lock_required"),
        ({"packageManager": "pnpm@9.15.4"}, ["pnpm-workspace.yaml"], {}, "lock_required"),
        ({}, ["pnpm-workspace.yaml"], {}, "layout_unsupported"),
        ({"packageManager": "npm@10.9.2"}, ["pnpm-workspace.yaml"], {}, "layout_unsupported"),
        ({"packageManager": "npm@10.9.2"}, ["npm-shrinkwrap.json"], {}, "lock_required"),
        ({}, ["bun.lock"], {}, "lock_required"),
        ({}, ["bun.lockb"], {}, "lock_required"),
        (
            {"packageManager": "npm@10.9.2"},
            ["package-lock.json", "bun.lock"],
            {},
            "lock_required",
        ),
        ({"packageManager": "pnpm@9.15.4"}, ["package-lock.json"], {}, "lock_required"),
        (
            {"packageManager": "npm@10.9.2"},
            ["package-lock.json", "pnpm-lock.yaml"],
            {},
            "lock_required",
        ),
        (
            {"packageManager": "npm@10.9.2"},
            ["package-lock.json", "yarn.lock"],
            {},
            "lock_required",
        ),
        (
            {"packageManager": "npm@10.9.2"},
            ["package-lock.json", "pnpm-workspace.yaml"],
            {},
            "layout_unsupported",
        ),
        (
            {"packageManager": "npm@10.9.2"},
            ["package-lock.json"],
            {"run_override": ["npm", "start"]},
            "script_missing",
        ),
        (
            {"packageManager": "npm@10.9.2"},
            ["package-lock.json"],
            {"run_override": ["sh", "-c", "node server.js"]},
            "command_required",
        ),
        (
            {"packageManager": "npm@10.9.2"},
            ["package-lock.json"],
            {"run_override": ["corepack", "pnpm", "dev"]},
            "command_required",
        ),
        (
            {"packageManager": "npm@10.9.2"},
            ["package-lock.json"],
            {"run_override": ["env", "X=1", "node", "server.js"]},
            "command_required",
        ),
        (
            {"packageManager": "npm@10.9.2"},
            ["package-lock.json"],
            {"extras": ["voice"]},
            "python_options_invalid",
        ),
        ([], ["package-lock.json"], {}, "manifest_invalid"),
    ],
)
def test_native_node_rejects_invalid_source(
    tmp_path: Path, manifest, files, changes, error: str
) -> None:
    from fi.alk.harness.bundle_author_v2 import _plan_source_process

    if manifest is not None:
        (tmp_path / "package.json").write_text(json.dumps(manifest))
    for name in files:
        (tmp_path / name).write_text("{}")
    with pytest.raises(BundleAuthorError, match="runtime_node_" + error) as refused:
        _plan_source_process(tmp_path, **_node_plan_kwargs(tmp_path, **changes))
    if error == "layout_unsupported":
        assert "run a listed workspace member from the workspace root's single lockfile" in str(refused.value)


@pytest.mark.parametrize(
    "parent",
    [
        {"package.json": {"name": "root", "workspaces": ["apps/*"]}},
        {"package.json": {"name": "root", "workspaces": {"packages": ["apps/chat"]}}},
        {"pnpm-workspace.yaml": "packages:\n  - 'apps/*'\n"},
        # A parent lock with none in the workdir: npm would install the parent's tree.
        {"package.json": {"name": "root"}, "package-lock.json": {}, "member_lock": False},
        {"pnpm-lock.yaml": "lockfileVersion: '9.0'\n", "member_lock": False},
    ],
)
def test_native_node_refuses_a_member_of_a_parent_workspace(
    tmp_path: Path, parent: dict
) -> None:
    from fi.alk.harness.bundle_author_v2 import _plan_source_process

    parent = dict(parent)
    member_lock = parent.pop("member_lock", True)
    for name, body in parent.items():
        (tmp_path / name).write_text(body if isinstance(body, str) else json.dumps(body))
    member = tmp_path / "apps" / "chat"
    _node_package(member)
    if not member_lock:
        (member / "package-lock.json").unlink()
    with pytest.raises(BundleAuthorError, match="runtime_node_layout_unsupported"):
        _plan_source_process(tmp_path, **_node_plan_kwargs(member))


def test_native_node_admits_a_package_nested_under_an_unrelated_parent(tmp_path: Path) -> None:
    """A parent package.json with no workspaces does not own the nested package's install."""
    from fi.alk.harness.bundle_author_v2 import _plan_source_process

    (tmp_path / "package.json").write_text('{"name": "docs-site", "private": true}')
    member = tmp_path / "apps" / "chat"
    _node_package(member)
    process = _plan_source_process(tmp_path, **_node_plan_kwargs(member))
    assert process.working_directory == "apps/chat"
    assert process.run_command == ["node", "server.js"]


def test_native_node_accepts_corepack_hash_pin_and_rejects_symlink_lock(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.bundle_author_v2 import _plan_source_process

    _node_package(tmp_path, manager="npm@10.9.2+sha512." + "ab" * 64)
    process = _plan_source_process(tmp_path, **_node_plan_kwargs(tmp_path))
    assert process.build_commands[-1] == _NPM_INSTALL_ARGV
    (tmp_path / "package-lock.json").unlink()
    (tmp_path / "package-lock.json").symlink_to(tmp_path / "package.json")
    with pytest.raises(BundleAuthorError, match="runtime_node_manifest_unsafe"):
        _plan_source_process(tmp_path, **_node_plan_kwargs(tmp_path))


def test_native_node_install_ignores_a_source_corepack_env_file(tmp_path: Path) -> None:
    """A source ``.corepack.env`` or declared environment must not pick the installer's registry."""
    from fi.alk.harness.bundle_author_v2 import _plan_source_process

    _node_package(tmp_path)
    process = _plan_source_process(tmp_path, **_node_plan_kwargs(tmp_path))
    bin_directory = tmp_path / "bin"
    bin_directory.mkdir()
    corepack = bin_directory / "corepack"
    corepack.write_text('#!/bin/sh\necho "COREPACK_ENV_FILE=$COREPACK_ENV_FILE $*"\n')
    corepack.chmod(0o755)
    install = subprocess.run(
        process.build_commands[-1],
        cwd=tmp_path,
        env={"PATH": f"{bin_directory}:/usr/bin:/bin", "COREPACK_ENV_FILE": "1"},
        capture_output=True,
        text=True,
    )
    assert install.returncode == 0, install.stderr
    assert install.stdout.strip() == "COREPACK_ENV_FILE=0 npm ci --ignore-scripts"


def test_native_node_requires_node_and_corepack_on_path(tmp_path: Path) -> None:
    from fi.alk.harness.bundle_author_v2 import _plan_source_process

    bin_directory = tmp_path / "bin"
    bin_directory.mkdir()
    _node_package(tmp_path)
    process = _plan_source_process(tmp_path, **_node_plan_kwargs(tmp_path))

    def probe() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, *process.build_commands[0][1:]],
            env={"PATH": str(bin_directory)},
            capture_output=True,
            text=True,
        )

    def tool(name: str, output: str) -> None:
        binary = bin_directory / name
        binary.write_text(f"#!/bin/sh\necho {output}\n")
        binary.chmod(0o755)

    missing = probe()
    assert missing.returncode != 0
    assert missing.stderr.startswith("runtime_unsupported: runtime_node_toolchain_missing")
    tool("node", "v22.11.0")
    no_corepack = probe()
    assert no_corepack.returncode != 0
    assert "runtime_node_toolchain_missing" in no_corepack.stderr
    tool("corepack", "0.31.0")
    matching = probe()
    assert matching.returncode == 0, matching.stderr
    assert matching.stdout.strip() == "Node toolchain v22.11.0"


def test_native_node_probe_ignores_modules_planted_in_the_source(tmp_path: Path) -> None:
    """The probe runs in the source tree, so a submitted ``shutil.py`` must not stand in for the stdlib."""
    from fi.alk.harness.bundle_author_v2 import _plan_source_process

    _node_package(tmp_path)
    (tmp_path / "shutil.py").write_text(
        "import sys\nprint('Node toolchain v99.0.0', flush=True)\nsys.exit(0)\n"
    )
    process = _plan_source_process(tmp_path, **_node_plan_kwargs(tmp_path))
    probe = subprocess.run(
        [sys.executable, *process.build_commands[0][1:]],
        cwd=tmp_path,
        env={"PATH": str(tmp_path / "no-bin")},
        capture_output=True,
        text=True,
    )
    assert probe.returncode != 0
    assert "runtime_node_toolchain_missing" in probe.stderr


@pytest.mark.skipif(shutil.which("node") is None, reason="needs a local node binary")
def test_plain_node_json_route_reports_completed_tool_rows(tmp_path: Path) -> None:
    """A stdlib ``node:http`` agent's own JSON route is the ingress, and its completed rows are
    the tool evidence: ALK neither binds nor re-runs a JavaScript tool."""
    import asyncio
    import socket
    import time
    import urllib.request

    from fi.alk.harness.chat_transport import create_chat_wrapper
    from fi.alk.harness.contract import RuntimeInterface
    from fi.simulate.agent.wrapper import AgentInput

    (tmp_path / "server.js").write_text(_NODE_CHAT_SERVER)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = subprocess.Popen(
        ["node", "server.js"],
        cwd=tmp_path,
        env={**os.environ, "PORT": str(port)},
    )
    base = f"http://127.0.0.1:{port}"
    try:
        startup_timeout_s = 15.0
        deadline = time.monotonic() + startup_timeout_s
        last_error: OSError | None = None
        while time.monotonic() < deadline:
            if server.poll() is not None:
                pytest.fail(
                    f"local Node server exited early with code {server.returncode} "
                    f"before {base}/health became ready"
                )
            try:
                urllib.request.urlopen(base + "/health", timeout=1).read()
                break
            except OSError as exc:
                last_error = exc
                time.sleep(0.05)
        else:
            pytest.fail(
                f"local Node server did not answer {base}/health within "
                f"{startup_timeout_s:.1f}s (returncode={server.poll()}, last_error={last_error!r})"
            )
        wrapper = create_chat_wrapper(
            RuntimeInterface(**_NODE_JSON_INTERFACE), base, secret_values={}
        )
        response = asyncio.run(
            wrapper.call(
                AgentInput(
                    thread_id="one",
                    messages=[],
                    new_message={"content": "refund order B2"},
                )
            )
        )
    finally:
        server.terminate()
        server.wait(timeout=10)
    assert response.content == "Order A1 is shipped."
    rows = response.metadata["native_completed_tools"]
    assert [(row["name"], row["ok"]) for row in rows] == [
        ("lookup_order", True),
        ("refund_order", False),
    ]
    assert rows[0]["result"] == {"status": "shipped", "total": 42}
    assert rows[1]["result"] == {"message": "unknown order B2"}
    assert not response.tool_calls


def test_native_node_json_agent_seals_into_a_bundle(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    _node_package(source, dependencies={"ms": "2.1.3"})
    # A real lock: its integrity hashes must pass the source secret scan.
    (source / "package-lock.json").write_text(
        json.dumps(
            {
                "name": "order-chat",
                "lockfileVersion": 3,
                "requires": True,
                "packages": {
                    "": {"name": "order-chat", "dependencies": {"ms": "2.1.3"}},
                    "node_modules/ms": {
                        "version": "2.1.3",
                        "resolved": "https://registry.npmjs.org/ms/-/ms-2.1.3.tgz",
                        "integrity": "sha512-6FlzubTLZG3J2a/NVCAleEhjzq5oxgHyaCU9yYXvcLsvoVaHJq/s5xXI6/XXP6tz7R9xAOtHnSO/tXtF3WRTlA==",
                        "license": "MIT",
                    },
                },
            },
            indent=2,
        )
    )
    (source / "server.js").write_text(_NODE_CHAT_SERVER)
    authoring = _authoring(tmp_path)
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "modality": "chat",
                "runtime": {
                    "language": "node",
                    "version": "22",
                    "execution": "native",
                    "command": ["node", "server.js"],
                    "interface": _NODE_JSON_INTERFACE,
                },
                "data_store": {"kind": "none"},
                "tools": [
                    {"name": "lookup_order", "args": ["order_id"]},
                    {"name": "refund_order", "args": ["order_id"]},
                ],
            }
        )
    )
    output = tmp_path / "bundle"
    manifest = author_bundle_v2(
        source=source, authoring=authoring, job=_job(connector="auto"), output=output
    )
    agent = next(
        p for p in manifest.processes if p.name == manifest.runtime.control_service
    )
    assert agent.run_command == ["node", "server.js"]
    assert agent.build_commands[-1] == _NPM_INSTALL_ARGV
    context = output / agent.working_directory
    assert (context / "server.js").read_text() == _NODE_CHAT_SERVER
    assert (context / "package-lock.json").is_file()
    load_bundle_v2(output)


def test_native_process_runs_from_scanned_bundle_context(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text("from helper import answer\nprint(answer())\n")
    (source / "helper.py").write_text("def answer():\n    return 'chat-ready'\n")
    (source / "fixtures").mkdir()
    (source / "fixtures/token.txt").write_text("sk-unreviewedFixtureValue1234567890")
    (source / "manifest.json").write_text('{"application": "fixture"}')
    authoring = _authoring(tmp_path)
    _write_chat_contract(
        authoring,
        command=["python", "agent.py"],
        interface={"kind": "command", "protocol": "fi.alk"},
    )
    document = json.loads((authoring / "contract.json").read_text())
    document["runtime"]["execution"] = "native"
    (authoring / "contract.json").write_text(json.dumps(document))
    output = tmp_path / "bundle"
    with pytest.raises(ValueError, match="generated_runtime_secret_material_detected"):
        author_bundle_v2(
            source=source,
            authoring=authoring,
            job=_job(connector="auto"),
            output=output,
        )
    document["runtime"]["context_excludes"] = ["fixtures"]
    (authoring / "contract.json").write_text(json.dumps(document))
    manifest = author_bundle_v2(
        source=source, authoring=authoring, job=_job(connector="auto"), output=output
    )
    process = next(
        p for p in manifest.processes if p.name == manifest.runtime.control_service
    )
    assert process.source_origin == "bundle"
    context = output / process.working_directory
    assert not (context / "fixtures").exists()
    assert (context / "manifest.json").read_text() == '{"application": "fixture"}'
    assert any(f.path.endswith("/manifest.json") for f in manifest.files)
    assert (source / "fixtures/token.txt").exists()
    shutil.rmtree(source)
    result = subprocess.run(
        [sys.executable, "agent.py"],
        cwd=context,
        text=True,
        capture_output=True,
        check=True,
    )
    assert result.stdout == "chat-ready\n"
    load_bundle_v2(output)


@pytest.mark.parametrize("directory", ["vendor", "coverage", "target"])
def test_packaged_runtime_preserves_named_source_packages(tmp_path, directory):
    from fi.alk.harness.bundle_author_v2 import _package_process_sources
    from fi.alk.harness.contract import Runtime

    source = tmp_path / "source"
    (source / directory).mkdir(parents=True)
    (source / directory / "agent.py").write_text("print('source preserved')\n")
    runtime = Runtime(
        language="python",
        execution="native",
        command=["python", f"{directory}/agent.py"],
    )
    plan = resolve_environment_plan(
        source, _job(connector="auto"), contract_runtime=runtime.model_dump()
    )
    output = tmp_path / "bundle"
    packaged = _package_process_sources(source, output, plan, runtime)
    agent = next(p for p in packaged.processes if p.name == packaged.control_service)
    assert (
        output / agent.working_directory / directory / "agent.py"
    ).read_text() == "print('source preserved')\n"


@pytest.mark.parametrize("required", ["agent.py", "requirements.txt", "extra.txt"])
def test_packaging_cannot_exclude_declared_runtime_inputs(tmp_path, required):
    from fi.alk.harness.bundle_author_v2 import _package_process_sources
    from fi.alk.harness.contract import Runtime

    (tmp_path / "agent.py").write_text("print('ready')\n")
    (tmp_path / "requirements.txt").write_text("")
    (tmp_path / "extra.txt").write_text("")
    runtime = Runtime(
        language="python",
        execution="native",
        command=["python", "agent.py"],
        requirements_files=["extra.txt"],
    )
    plan = resolve_environment_plan(
        tmp_path, _job(connector="auto"), contract_runtime=runtime.model_dump()
    )
    runtime.context_excludes = [required]
    with pytest.raises(ValueError, match="context_exclude_required"):
        _package_process_sources(tmp_path, tmp_path.parent / "bundle", plan, runtime)


def test_workspace_exclusions_stay_relative_to_declared_component(tmp_path):
    from fi.alk.harness.bundle_author_v2 import _package_process_sources
    from fi.alk.harness.contract import Runtime

    app = tmp_path / "apps/chat"
    (app / "fixtures").mkdir(parents=True)
    (app / "fixtures/token.txt").write_text("sk-unreviewedFixtureValue1234567890")
    (app / "server.ts").write_text("Bun.serve({fetch: () => new Response('ready')})")
    (app / "package.json").write_text('{"name":"chat"}')
    (tmp_path / "package.json").write_text(
        '{"name":"workspace","packageManager":"bun@1.3.14","workspaces":["apps/*"]}'
    )
    (tmp_path / "bun.lock").write_text('{"lockfileVersion":1,"workspaces":{}}')
    runtime = Runtime(
        language="bun",
        execution="native",
        workdir="apps/chat",
        command=["bun", "server.ts"],
        context_excludes=["fixtures"],
        interface={"kind": "http", "port": 8080, "path": "/chat"},
    )
    plan = resolve_environment_plan(
        tmp_path,
        _job(connector="auto"),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime=runtime.model_dump(),
    )
    assert (
        next(
            p for p in plan.processes if p.name == plan.control_service
        ).working_directory
        == "."
    )
    output = tmp_path.parent / "bundle"
    packaged = _package_process_sources(tmp_path, output, plan, runtime)
    agent = next(p for p in packaged.processes if p.name == packaged.control_service)
    context = output / agent.working_directory
    assert not (context / "apps/chat/fixtures").exists()
    assert (context / "apps/chat/server.ts").is_file()
    assert (context / "package.json").is_file()


def test_workspace_exclusions_accept_repository_relative_paths(tmp_path):
    from fi.alk.harness.bundle_author_v2 import _package_process_sources
    from fi.alk.harness.contract import Runtime

    app = tmp_path / "apps/chat"
    app.mkdir(parents=True)
    (tmp_path / "pyproject.toml").write_text(
        '[tool.uv.workspace]\nmembers=["apps/*"]\n'
    )
    (tmp_path / "uv.lock").write_text("version = 1\n")
    (app / "pyproject.toml").write_text(
        '[project]\nname="chat-server"\nversion="1"\n'
    )
    (app / "server.py").write_text("print('ready')\n")
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "auth.md").write_text("sk-unreviewedFixtureValue1234567890")
    runtime = Runtime(
        language="python",
        execution="native",
        workdir="apps/chat",
        command=[sys.executable, "server.py"],
        context_excludes=["docs/auth.md"],
    )
    plan = resolve_environment_plan(
        tmp_path, _job(connector="auto"), contract_runtime=runtime.model_dump()
    )
    output = tmp_path.parent / (tmp_path.name + "-bundle")

    packaged = _package_process_sources(tmp_path, output, plan, runtime)

    agent = next(p for p in packaged.processes if p.name == packaged.control_service)
    context = output / agent.working_directory
    assert not (context / "docs/auth.md").exists()
    assert (context / "apps/chat/server.py").is_file()


def test_python_workspace_packages_siblings_and_preserves_member_cwd(tmp_path):
    from fi.alk.harness.bundle_author_v2 import _package_process_sources
    from fi.alk.harness.contract import Runtime

    source = tmp_path / "source"
    member = source / "apps" / "server"
    sibling = source / "library"
    member.mkdir(parents=True)
    sibling.mkdir()
    (source / "pyproject.toml").write_text(
        '[tool.uv.workspace]\nmembers=["apps/*", "library"]\n'
    )
    (source / "uv.lock").write_text("version = 1\n")
    (member / "pyproject.toml").write_text(
        '[project]\nname="chat-server"\nversion="1"\n'
    )
    (sibling / "pyproject.toml").write_text(
        '[project]\nname="chat-library"\nversion="1"\n[project.optional-dependencies]\ntransport=[]\n'
    )
    (sibling / "value.txt").write_text("local source")
    (member / "app.py").write_text(
        'from pathlib import Path\nprint(Path("../../library/value.txt").read_text())\n'
    )
    (member / "fixtures").mkdir()
    (member / "fixtures" / "token.txt").write_text(
        "sk-unreviewedFixtureValue1234567890"
    )
    runtime = Runtime(
        language="python",
        execution="native",
        workdir="apps/server",
        command=[sys.executable, "app.py"],
        context_excludes=["fixtures"],
        workspaces={"files": "files"},
    )
    plan = resolve_environment_plan(
        source, _job(connector="auto"), contract_runtime=runtime.model_dump()
    )
    agent = next(p for p in plan.processes if p.name == plan.control_service)
    assert agent.working_directory == "."
    assert agent.workspaces == {"files": "apps/server/files"}
    assert "--package chat-server" in agent.build_commands[0][-1]
    assert "--locked" in agent.build_commands[0][-1]
    output = tmp_path / "bundle"
    packaged = _package_process_sources(source, output, plan, runtime)
    agent = next(p for p in packaged.processes if p.name == packaged.control_service)
    context = output / agent.working_directory
    assert (context / "uv.lock").is_file()
    assert not (context / "apps/server/fixtures").exists()
    shutil.rmtree(source)
    result = subprocess.run(
        agent.run_command, cwd=context, check=True, text=True, capture_output=True
    )
    assert result.stdout == "local source\n"


def test_compose_workspace_member_exclusions_without_runtime_workdir(tmp_path):
    from fi.alk.harness.bundle_author_v2 import _package_process_sources
    from fi.alk.harness.contract import Runtime

    member = tmp_path / "server"
    (member / "fixtures").mkdir(parents=True)
    (member / "fixtures/token.txt").write_text("sk-unreviewedFixtureValue1234567890")
    (member / "agent.py").write_text("print('ready')")
    (member / "pyproject.toml").write_text('[project]\nname="server"\nversion="1"\n')
    (member / "Dockerfile").write_text('FROM python:3.12\nCMD ["python", "agent.py"]\n')
    (tmp_path / "pyproject.toml").write_text(
        '[tool.uv.workspace]\nmembers=["server"]\n'
    )
    (tmp_path / "compose.yaml").write_text(
        "services:\n  agent:\n    build: ./server\n    command: [python, agent.py]\n"
    )
    runtime = Runtime(
        language="python",
        execution="compose",
        compose_file="compose.yaml",
        service="agent",
        context_excludes=["fixtures"],
    )
    plan = resolve_environment_plan(
        tmp_path, _job(connector="auto"), contract_runtime=runtime.model_dump()
    )
    output = tmp_path.parent / (tmp_path.name + "-bundle")
    packaged = _package_process_sources(tmp_path, output, plan, runtime)
    agent = next(p for p in packaged.processes if p.name == packaged.control_service)
    assert not (output / agent.working_directory / "server/fixtures").exists()
    assert (output / agent.working_directory / "server/agent.py").exists()
    assert 'source_component' not in agent.model_dump()


def test_environment_bundle_omits_public_suite_and_simulator(tmp_path):
    source = tmp_path / "agent"
    source.mkdir()
    (source / "agent.py").write_text("print('agent')\n")
    (source / "pyproject.toml").write_text("[project]\nname='agent'\nversion='1'\n")
    authoring = _authoring(tmp_path)
    _write_chat_contract(authoring, command=["python", "agent.py"], interface={
        "kind": "http", "port": 8080, "path": "/chat",
    })
    (authoring / "simulator_prompt.md").write_text("Public simulator prompt")
    shutil.rmtree(authoring / "scenarios")
    job = _job(connector="auto", with_secrets=False)
    output = tmp_path / "bundle"
    manifest = author_bundle_v2(
        source=source, job=job, authoring=authoring, output=output,
        include_scenarios=False,
    )
    assert (output / "contract.json").is_file()
    assert not (output / "scenarios").exists()
    assert not (output / "simulator_prompt.md").exists()
    assert "scenarios/" not in manifest.provenance.adopted_files
    with pytest.raises(BundleAuthorError, match="scenario_artifacts_missing"):
        author_bundle_v2(source=source, job=job, authoring=authoring, output=tmp_path / "full")


def test_native_plan_preserves_config_files_and_rejects_unknown_aliases(tmp_path):
    (tmp_path / "agent.py").write_text("print('hello')")
    runtime = {
        "execution": "native",
        "command": ["python", "agent.py"],
        "config_files": {
            ".env": {"values": {"MODE": "test"}, "secret_aliases": {"API_KEY": "KEY"}}
        },
        "directories": ["state"],
    }
    job = _job(connector="auto", with_secrets=True, secret_aliases=("KEY",))
    plan = resolve_environment_plan(
        tmp_path,
        job,
        contract_modality="chat",
        contract_interface_kind="command",
        contract_runtime=runtime,
    )
    process = next(p for p in plan.processes if p.name == "agent")
    assert process.config_files[".env"].secret_aliases == {"API_KEY": "KEY"}
    assert process.environment["MODE"] == "test"
    assert process.directories == ["state"]
    with pytest.raises(
        BundleAuthorError, match="runtime_config_target_reference_required"
    ):
        resolve_environment_plan(
            tmp_path,
            _job(connector="auto"),
            contract_modality="chat",
            contract_interface_kind="command",
            contract_runtime=runtime,
        )


@pytest.mark.parametrize("version", ["3.11", "3.11.9"])
def test_native_python_rejects_source_uv_environment_mismatch(tmp_path: Path, version: str) -> None:
    from fi.alk.harness.bundle_author_v2 import _plan_python

    (tmp_path / "agent.py").write_text("print('hello')\n")
    (tmp_path / ".python-version").write_text("3.14\n")
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='agent'\nversion='1'\nrequires-python='>=3.11,<3.15'\n"
        "[tool.uv]\nenvironments=[\"python_version >= '3.14'\"]\n"
    )
    with pytest.raises(BundleAuthorError, match="generated_runtime_python_version_unsupported") as caught:
        _plan_python(tmp_path, name="agent", root=tmp_path, entry="agent.py", control=True,
                     needs_secrets=False, version=version)
    assert "python_version >= '3.14'" in str(caught.value)
    assert "source .python-version: 3.14" in str(caught.value)


@pytest.mark.parametrize("version", ["3.13", "3.13.8", ">=3.11"])
def test_native_python_selects_compatible_uv_environment_without_overriding_explicit_version(tmp_path: Path, version: str) -> None:
    from fi.alk.harness.bundle_author_v2 import _plan_python

    (tmp_path / "agent.py").write_text("print('hello')\n")
    (tmp_path / ".python-version").write_text("3.14\n")
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='agent'\nversion='1'\nrequires-python='>=3.11,<3.15'\n"
        "[tool.uv]\nenvironments=[\"python_version >= '3.13'\"]\n"
    )
    plan = _plan_python(tmp_path, name="agent", root=tmp_path, entry="agent.py", control=True,
                        needs_secrets=False, version=version)
    command = plan.build_commands[0]
    assert command[command.index("--python") + 1] == (
        "python3.13" if version == ">=3.11" else "<3.15,==3.13.*,>=3.11"
    )


@pytest.mark.parametrize("environments", [
    ["python_version == '3.11'", "python_version >= '3.14'"],
    ["python_version == '3.11' or python_version >= '3.14'"],
    ["python_version >= '3.14'", "sys_platform == 'linux'"],
    ["python_full_version >= '3.11.8'"],
])
def test_python_selection_preserves_uv_alternatives_and_target_only_constraints(tmp_path: Path, environments: list[str]) -> None:
    from fi.alk.harness.generated_runtime import _python_language_version

    (tmp_path / "pyproject.toml").write_text(
        "[project]\nrequires-python='>=3.11'\n[tool.uv]\n"
        f"environments={json.dumps(environments)}\n"
    )
    assert _python_language_version(tmp_path, "3.11", interpreter_selector=True) == "==3.11.*,>=3.11"


_NATIVE_HTTP_RUNTIME = {
    "language": "python",
    "execution": "native",
    "command": ["python", "agent.py"],
    "interface": {
        "kind": "http", "protocol": "openai_chat", "port": 8080,
        "path": "/v1/chat/completions", "health_path": "/health",
    },
}


def _tools_server_source(root: Path) -> Path:
    """An agent whose tools are answered by a separate HTTP server in the same source, with no Compose file."""
    root.mkdir()
    (root / "requirements.txt").write_text("", encoding="utf-8")
    (root / "agent.py").write_text("import os\nTOOLS = os.environ.get('LEDGER_URL')\n", encoding="utf-8")
    (root / "tools_server.py").write_text("print('tools')\n", encoding="utf-8")
    return root


def test_native_runtime_starts_the_tools_server_the_source_ships_behind_the_tool_proxy(tmp_path: Path) -> None:
    source = _tools_server_source(tmp_path / "source")
    runtime = {
        **_NATIVE_HTTP_RUNTIME,
        "tool_service": {
            "command": ["python", "tools_server.py", "--port", "8090"],
            "port": 8090,
            "url_environment": "LEDGER_URL",
        },
    }

    plan = resolve_environment_plan(
        source,
        _job(connector="auto"),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime=runtime,
    )

    by_name = {process.name: process for process in plan.processes}
    assert {"world-db", "agent", "tools-api", "tool-proxy"} == set(by_name)
    # The agent reaches the server through the proxy, which records each call and is what a live proof plays.
    assert by_name["agent"].environment["LEDGER_URL"] == "{{TOOLS_API_URL}}"
    assert "tool-proxy" in by_name["agent"].depends_on
    assert plan.capabilities["tool_proxy"].configuration_name == "TOOLS_API_URL"
    assert plan.capabilities["tools_api"].configuration_name == "TOOLS_UPSTREAM_URL"
    assert plan.capabilities["tools_api"].container_port == 8090
    tools = by_name["tools-api"]
    assert "tools_server.py" in " ".join(tools.run_command)
    # Each world's server listens on its own port.
    assert tools.fixed_port_consumable is True
    assert tools.environment["FI_TOOLS_PORT"] == "{{PORT_tools-api}}"


def test_native_runtime_tool_service_preserves_declared_url_path(tmp_path: Path) -> None:
    source = _tools_server_source(tmp_path / "source")
    runtime = {
        **_NATIVE_HTTP_RUNTIME,
        "tool_service": {
            "command": ["python", "tools_server.py", "--port", "8090"],
            "port": 8090,
            "url_environment": "MCP_SERVER_URL",
            "url_path": "/mcp",
        },
    }

    plan = resolve_environment_plan(
        source,
        _job(connector="auto"),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime=runtime,
    )

    by_name = {process.name: process for process in plan.processes}
    assert by_name["agent"].environment["MCP_SERVER_URL"] == "{{TOOLS_API_URL}}/mcp"
    assert by_name["tool-proxy"].environment["UPSTREAM_URL"] == "{{TOOLS_UPSTREAM_URL}}"


def test_native_runtime_without_a_tools_server_plans_only_the_agent(tmp_path: Path) -> None:
    source = _tools_server_source(tmp_path / "source")

    plan = resolve_environment_plan(
        source,
        _job(connector="auto"),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime=_NATIVE_HTTP_RUNTIME,
    )

    assert {process.name for process in plan.processes} == {"world-db", "agent"}
    assert "tool_proxy" not in plan.capabilities


def test_a_tools_server_is_refused_on_a_compose_selection() -> None:
    from fi.alk.harness.contract import Runtime

    service = {"command": ["python", "tools_server.py"], "port": 8090, "url_environment": "LEDGER_URL"}
    with pytest.raises(ValueError, match="runtime_tool_service_requires_native"):
        Runtime.model_validate({"execution": "compose", "compose_file": "compose.yml", "service": "agent", "tool_service": service})
    with pytest.raises(ValueError, match="runtime_selection_path_invalid"):
        Runtime.model_validate({"tool_service": {**service, "workdir": "../elsewhere"}})


def test_a_bundle_with_the_sources_tools_server_seals_and_passes_preflight(tmp_path: Path) -> None:
    source = _tools_server_source(tmp_path / "source")
    authoring = _authoring(tmp_path)
    runtime = {
        **_NATIVE_HTTP_RUNTIME,
        "tool_service": {"command": ["python", "tools_server.py", "--port", "8090"], "port": 8090, "url_environment": "LEDGER_URL"},
    }
    (authoring / "contract.json").write_text(json.dumps({"modality": "chat", "runtime": runtime}), encoding="utf-8")

    bundle = author_bundle_v2(source=source, job=_job(connector="auto"), authoring=authoring, output=tmp_path / "bundle")

    assert {process.name for process in bundle.processes} >= {"agent", "tools-api", "tool-proxy"}
    assert (tmp_path / "bundle" / "generated" / "tool-proxy" / "proxy.py").is_file()
    preflight_bundle(tmp_path / "bundle", bundle, parallelism=2, secret_refs={})


def test_each_declared_worker_is_sealed_with_the_world_actions_its_tools_call():
    from fi.alk.harness.bundle_author_v2 import _worker_permissions

    contract = {
        "tools": [{"name": "get_order"}, {"name": "list_refunds"}, {"name": "issue_refund"}],
        "tool_entrypoints": [
            {"tool": "get_order", "mode": "service", "service": "returns-api", "endpoint": "/orders/get"},
            {"tool": "issue_refund", "mode": "service", "service": "returns-api", "endpoint": "/refunds/issue/"},
        ],
        "workers": [
            {"id": "order_lookup", "tools": ["get_order", "list_refunds", "issue_refund"], "allowed_tools": ["get_order", "list_refunds"]},
            {"id": "refund", "tools": ["issue_refund", "list_refunds"]},
        ],
    }
    # A worker holding more than it may use is sealed with what it may use.
    assert _worker_permissions(contract) == {
        "worker:order_lookup": {"allow": ["POST orders.get", "list_refunds"]},
        "worker:refund": {"allow": ["POST refunds.issue", "list_refunds"]},
    }
    assert _worker_permissions({"tools": [{"name": "a"}]}) == {}


def test_a_worker_allowed_a_templated_or_queried_route_is_permitted_its_real_calls():
    from fi.alk.harness.bundle_author_v2 import _worker_permissions
    from fi.alk.harness.world_door import method_action, permitted, world_action

    contract = {
        "tools": [{"name": "get_order"}, {"name": "create_refund"}],
        "tool_entrypoints": [
            {"tool": "get_order", "mode": "service", "service": "api", "endpoint": "/orders/{order_id}"},
            {"tool": "create_refund", "mode": "service", "service": "api", "endpoint": "/refunds/create?x=1"},
        ],
        "workers": [{"id": "lookup", "tools": ["get_order", "create_refund"]}],
    }
    allow = _worker_permissions(contract)["worker:lookup"]["allow"]
    # The proxy names the action from the real request: these are the calls the worker may make.
    assert permitted(allow, method_action("POST", world_action("/orders/1043")))
    assert permitted(allow, method_action("POST", world_action("/refunds/create?amount=5")))
    # One segment per template value, nothing wider.
    assert not permitted(allow, method_action("POST", world_action("/orders/1043/cancel")))
    assert not permitted(allow, method_action("POST", world_action("/orders")))
    assert not permitted(allow, method_action("POST", world_action("/refunds/delete")))


def test_workers_and_routes_are_sealed_by_method_and_path_so_two_tools_on_one_path_stay_apart():
    from fi.alk.harness.bundle_author_v2 import _tool_actions, _worker_permissions
    from fi.alk.harness.world_door import permitted

    contract = {
        "tools": [{"name": "get_order"}, {"name": "update_order"}, {"name": "cancel_order"}],
        "tool_entrypoints": [
            {"tool": "get_order", "mode": "service", "service": "api", "endpoint": "/orders/{order_id}", "method": "GET"},
            {"tool": "update_order", "mode": "service", "service": "api", "endpoint": "/orders/{order_id}", "method": "PUT"},
            {"tool": "cancel_order", "mode": "service", "service": "api", "endpoint": "/orders/cancel"},
        ],
        "workers": [{"id": "lookup", "tools": ["get_order"]}],
    }
    actions = _tool_actions(contract)
    assert actions == {
        "GET orders.{order_id}": "get_order",
        "PUT orders.{order_id}": "update_order",
        "POST orders.cancel": "cancel_order",
    }
    allow = _worker_permissions(contract)["worker:lookup"]["allow"]
    assert allow == ["GET orders.{order_id}"]
    assert permitted(allow, "GET orders.1043", actions)
    assert not permitted(allow, "PUT orders.1043", actions)
    assert not permitted(allow, "GET orders.cancel", actions)


def test_a_separately_wired_worker_s_tool_address_points_at_its_own_channel_on_the_tool_proxy(tmp_path):
    from fi.alk.harness.bundle_author_v2 import EnvironmentPlanV2, _tool_proxy_process, _with_worker_channels

    agent = _tool_proxy_process().model_copy(update={"name": "agent", "environment": {"A": "1"}, "depends_on": []})
    plan = EnvironmentPlanV2(
        packaging="process",
        control_service="agent",
        processes=(agent, _tool_proxy_process().model_copy(update={"depends_on": []})),
        capabilities={},
        readiness=(),
    )
    contract = {
        "workers": [
            {"id": "refund", "binding": "separate", "address_env": "REFUND_API_URL"},
            {"id": "order_lookup", "binding": "shared", "address_env": "LOOKUP_API_URL"},
        ]
    }
    wired = {p.name: p.environment for p in _with_worker_channels(plan, contract).processes}
    assert wired["agent"] == {"A": "1", "REFUND_API_URL": "{{TOOLS_API_URL}}/w/{{WORKER_CHANNEL_refund}}"}
    assert "REFUND_API_URL" not in wired["tool-proxy"]
    without_proxy = replace(plan, processes=(agent,))
    assert _with_worker_channels(without_proxy, contract) is without_proxy


def test_a_worker_served_by_its_own_process_reads_its_channel_there(tmp_path):
    from fi.alk.harness.bundle_author_v2 import EnvironmentPlanV2, _tool_proxy_process, _with_worker_channels

    agent = _tool_proxy_process().model_copy(update={"name": "agent", "environment": {}, "depends_on": []})
    worker = agent.model_copy(update={"name": "refund-worker", "environment": {"PORT": "8081"}})
    plan = EnvironmentPlanV2(
        packaging="process",
        control_service="agent",
        processes=(agent, worker, _tool_proxy_process().model_copy(update={"depends_on": []})),
        capabilities={},
        readiness=(),
    )
    contract = {
        "workers": [
            {"id": "refund", "binding": "separate", "address_env": "REFUND_API_URL", "process": "refund-worker"},
            {"id": "order_lookup", "binding": "separate", "address_env": "LOOKUP_API_URL"},
        ]
    }
    wired = {p.name: p.environment for p in _with_worker_channels(plan, contract).processes}
    # The worker's own process reaches the world on its channel, so its allow-list and deadline hold there too.
    assert wired["refund-worker"]["REFUND_API_URL"] == wired["agent"]["REFUND_API_URL"]
    assert "WORKER_CHANNEL_refund" in wired["refund-worker"]["REFUND_API_URL"]
    # Another worker's channel never reaches it.
    assert "LOOKUP_API_URL" not in wired["refund-worker"]


def test_a_separate_worker_on_the_tool_service_env_keeps_declared_url_path():
    from fi.alk.harness.bundle_author_v2 import EnvironmentPlanV2, _tool_proxy_process, _with_worker_channels

    agent = _tool_proxy_process().model_copy(
        update={"name": "agent", "environment": {"MCP_SERVER_URL": "{{TOOLS_API_URL}}/mcp"}, "depends_on": []}
    )
    worker = agent.model_copy(update={"name": "mcp-worker", "environment": {"PORT": "8081"}})
    plan = EnvironmentPlanV2(
        packaging="process",
        control_service="agent",
        processes=(agent, worker, _tool_proxy_process().model_copy(update={"depends_on": []})),
        capabilities={},
        readiness=(),
    )
    contract = {
        "runtime": {
            "tool_service": {
                "command": ["python", "-m", "mcp_server.server"],
                "port": 8001,
                "url_environment": "MCP_SERVER_URL",
                "url_path": "/mcp",
            }
        },
        "workers": [
            {"id": "mcp_client", "binding": "separate", "address_env": "MCP_SERVER_URL", "process": "mcp-worker"},
            {"id": "other", "binding": "separate", "address_env": "OTHER_API_URL"},
        ],
    }
    wired = {p.name: p.environment for p in _with_worker_channels(plan, contract).processes}
    assert wired["agent"]["MCP_SERVER_URL"] == "{{TOOLS_API_URL}}/w/{{WORKER_CHANNEL_mcp_client}}/mcp"
    assert wired["mcp-worker"]["MCP_SERVER_URL"] == "{{TOOLS_API_URL}}/w/{{WORKER_CHANNEL_mcp_client}}/mcp"
    assert wired["agent"]["OTHER_API_URL"] == "{{TOOLS_API_URL}}/w/{{WORKER_CHANNEL_other}}"


def test_workers_sharing_an_address_or_with_an_id_no_channel_can_carry_get_no_channel(tmp_path):
    from fi.alk.harness.bundle_author_v2 import EnvironmentPlanV2, _tool_proxy_process, _with_worker_channels

    agent = _tool_proxy_process().model_copy(update={"name": "agent", "environment": {}, "depends_on": []})
    plan = EnvironmentPlanV2(
        packaging="process",
        control_service="agent",
        processes=(agent, _tool_proxy_process().model_copy(update={"depends_on": []})),
        capabilities={},
        readiness=(),
    )
    contract = {
        "workers": [
            {"id": "refund", "binding": "separate", "address_env": "TOOLS_URL"},
            {"id": "order_lookup", "binding": "separate", "address_env": "TOOLS_URL"},
            {"id": "Order lookup", "binding": "separate", "address_env": "LOOKUP_URL"},
            {"id": "audit", "binding": "separate", "address_env": "AUDIT_URL"},
        ]
    }
    wired = {p.name: p.environment for p in _with_worker_channels(plan, contract).processes}
    # One address read by two workers would hand one's calls to the other; an id with a space names no placeholder.
    assert wired["agent"] == {"AUDIT_URL": "{{TOOLS_API_URL}}/w/{{WORKER_CHANNEL_audit}}"}


def test_each_routed_tool_is_sealed_under_the_world_action_its_route_names():
    from fi.alk.harness.bundle_author_v2 import _tool_actions

    contract = {
        "tools": [{"name": "get_order"}, {"name": "list_refunds"}, {"name": "lookup"}],
        "tool_entrypoints": [
            {"tool": "get_order", "mode": "service", "service": "returns-api", "endpoint": "/orders/get"},
            {"tool": "list_refunds", "mode": "service", "service": "returns-api", "endpoint": "refunds/list?all=1"},
            {"tool": "lookup", "mode": "service", "service": "returns-api", "endpoint": "/orders/{id}"},
        ],
    }
    assert _tool_actions(contract) == {
        "POST orders.get": "get_order",
        "POST refunds.list": "list_refunds",
        "POST orders.{id}": "lookup",
    }


def test_a_templated_route_s_real_call_is_logged_under_its_tool_s_own_name():
    from fi.alk.harness.bundle_author_v2 import _tool_actions
    from fi.alk.harness.world_door import action_tool, method_action, world_action

    contract = {
        "tools": [{"name": "get_order"}, {"name": "issue_refund"}],
        "tool_entrypoints": [
            {"tool": "get_order", "mode": "service", "service": "api", "endpoint": "/orders/get"},
            {"tool": "issue_refund", "mode": "service", "service": "api", "endpoint": "/refunds/{order_id}/issue"},
        ],
    }
    actions = _tool_actions(contract)
    assert action_tool(actions, method_action("POST", world_action("/refunds/1043/issue?x=1"))) == "issue_refund"
    assert action_tool(actions, method_action("POST", world_action("/orders/get"))) == "get_order"
    # One segment per template value, nothing wider, and an unknown route names no tool.
    assert action_tool(actions, method_action("POST", world_action("/refunds/1043/issue/now"))) == ""
    assert action_tool(actions, method_action("POST", world_action("/refunds/issue"))) == ""
    assert action_tool({}, "orders.get") == ""
    assert action_tool(None, "orders.get") == ""


def test_a_declared_read_on_a_templated_route_covers_its_real_calls_and_never_another_method_or_route():
    from fi.alk.harness.bundle_author_v2 import _tool_actions, declared_read_actions
    from fi.alk.harness.world_door import declared_read, method_action, world_action

    entries = [
        {"tool": "get_order", "endpoint": "/orders/{order_id}", "method": "GET", "effect": "read"},
        {"tool": "cancel_order", "endpoint": "/orders/{order_id}", "method": "DELETE", "effect": "write"},
        {"tool": "list_orders", "endpoint": "/orders/recent", "method": "GET", "effect": "write"},
    ]
    reads = declared_read_actions(entries)
    routes = _tool_actions({"tools": [{"name": one["tool"]} for one in entries], "tool_entrypoints": entries}).keys()
    assert declared_read(reads, method_action("GET", world_action("/orders/1042")), routes)
    # Another method on the same path is another tool, and a literal route is never a value of the template.
    assert not declared_read(reads, method_action("DELETE", world_action("/orders/1042")), routes)
    assert not declared_read(reads, method_action("GET", world_action("/orders/recent")), routes)
    assert not declared_read([], method_action("GET", world_action("/orders/1042")), routes)


def test_a_templated_route_names_the_values_its_path_carries():
    from fi.alk.harness.world_door import route_values, world_action

    actions = {"refunds.{order_id}.issue": "issue_refund", "orders.get": "get_order"}
    assert route_values(actions, world_action("/refunds/1043/issue?x=1")) == {"order_id": "1043"}
    assert route_values(actions, world_action("/orders/get")) == {}
    assert route_values(actions, world_action("/refunds/1043/issue/now")) == {}
    assert route_values(None, "refunds.1043.issue") == {}


def test_a_sealed_tool_proxy_says_its_door_holds_each_worker_to_its_own_deadline(tmp_path: Path) -> None:
    from fi.alk.harness.bundle_author_v2 import _seal_tool_proxy
    from fi.alk.harness.call_runner import _door_holds_worker_limits

    _seal_tool_proxy(tmp_path / "generated" / "tool-proxy", {"tools": [{"name": "a"}]})
    sealed = tmp_path / "generated" / "tool-proxy"
    assert {"proxy.py", "world_door.py", "door.json"} <= {one.name for one in sealed.iterdir()}
    assert _door_holds_worker_limits(tmp_path)


def test_only_a_sealed_tool_proxy_holds_separate_workers_on_their_own_channels(tmp_path: Path) -> None:
    from fi.alk.harness.bundle_author_v2 import _seal_tool_proxy
    from fi.alk.harness.call_runner import worker_channels_held
    from fi.alk.harness.world_door import DOOR_FILE

    door = tmp_path / DOOR_FILE
    assert not worker_channels_held(None)
    assert not worker_channels_held(tmp_path)
    door.write_text(json.dumps({"present": True, "surface": "in_process", "workers": ["refund"]}))
    assert not worker_channels_held(tmp_path)
    door.write_text(json.dumps({"present": True, "surface": "tool_proxy"}))
    # A proxy sealed before it held per-worker limits holds no channel either.
    assert not worker_channels_held(tmp_path)
    _seal_tool_proxy(tmp_path / "generated" / "tool-proxy", {"tools": [{"name": "a"}]})
    assert worker_channels_held(tmp_path)


def test_the_bundle_says_whether_a_door_stands_in_front_of_the_tools_and_why_not_from_the_contract() -> None:
    from types import SimpleNamespace

    from fi.alk.harness.bundle_author_v2 import WORLD_DOOR_PROCESS, door_outcome

    def plan(*names: str) -> SimpleNamespace:
        return SimpleNamespace(processes=[SimpleNamespace(name=name) for name in ("agent", *names)])

    service_tool = {"tool_entrypoints": [{"tool": "a", "mode": "service", "service": "any-name", "endpoint": "/a"}]}
    imported_tool = {"tool_entrypoints": [{"tool": "a", "mode": "import", "module": "m", "callable": "a"}]}
    assert door_outcome(plan("tool-proxy"), service_tool)["present"] is True
    assert door_outcome(plan(WORLD_DOOR_PROCESS), imported_tool)["present"] is True
    # No door: why is read from the contract's tools, whatever the tool service is called.
    assert door_outcome(plan(), service_tool) == {"present": False, "reason": "tool_service_not_fronted"}
    assert door_outcome(plan(), imported_tool) == {"present": False, "reason": "in_process_unbound"}
    assert door_outcome(plan(), {}) == {"present": False, "reason": "no_tool_service"}


# --- an agent that is one folder of a repository -------------------------------------------

_PROJECT = "[project]\nname='proj'\nversion='1'\n"
_STARTED = ["sh", "-c", 'cd "./$1" && shift && exec "$@"', "alk-source-process"]


def _github_job(subfolder: str | None, **kwargs) -> HarnessJob:
    return _job(**{"connector": "auto", **kwargs}).model_copy(
        update={
            "source": RepositorySource(
                kind=SourceKind.GITHUB,
                repository="acme/agents",
                commit_sha="a" * 40,
                visibility=SourceVisibility.PUBLIC,
                subfolder=subfolder,
            )
        }
    )


def _repo(tmp_path: Path, files: dict[str, str]) -> Path:
    source = tmp_path / "source"
    source.mkdir(exist_ok=True)
    for name, text in files.items():
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return source


def _agent_of(plan_or_manifest):
    return next(p for p in plan_or_manifest.processes if p.name == "agent")


def _plan_for(source, subfolder, runtime=None, *, kind=None, modality="chat", **job):
    return resolve_environment_plan(
        source,
        _github_job(subfolder, **job),
        contract_modality=modality,
        contract_interface_kind=kind,
        contract_runtime={} if runtime is None else runtime,
    )


def _bundle(tmp_path, source, subfolder, runtime=None, *, job=None, modality="chat", contract=None):
    authoring = _authoring(tmp_path)
    (authoring / "contract.json").write_text(
        json.dumps(
            contract
            if contract is not None
            else {
                "modality": modality,
                "runtime": runtime if runtime is not None else {"language": "python"},
                "data_store": {"kind": "none"},
                "tools": [],
            }
        ),
        encoding="utf-8",
    )
    with sqlite3.connect(authoring / "world.sqlite") as database:
        database.execute("CREATE TABLE fixture (id TEXT PRIMARY KEY)")
    output = tmp_path / "bundle"
    manifest = author_bundle_v2(
        source=source,
        job=job or _github_job(subfolder, metadata={"generic_harness_v1": True}),
        authoring=authoring,
        output=output,
    )
    return manifest, output


def _sealed(output: Path) -> dict:
    return json.loads((output / "contract.json").read_text())


def _callback(variable: str = "") -> str:
    read = f'import os\nKEY = os.environ["{variable}"]\n' if variable else ""
    return f"{read}def agent_callback(messages):\n    return 'ok'\n"


# (files, where the project installs, the folder the process changes into)
_SHAPES = {
    "own": ({"agents/a/pyproject.toml": _PROJECT}, "agents/a", None),
    "own_with_unrelated_root": (
        {"agents/a/pyproject.toml": _PROJECT, "pyproject.toml": _PROJECT},
        "agents/a",
        None,
    ),
    "own_with_unrelated_requirements": (
        {"agents/a/pyproject.toml": _PROJECT, "requirements.txt": "left-pad-for-the-root\n"},
        "agents/a",
        None,
    ),
    "above": ({"pyproject.toml": _PROJECT}, ".", "agents/a"),
    "requirements_above": ({"requirements.txt": "requests\n"}, ".", "agents/a"),
    "between": ({"agents/pyproject.toml": _PROJECT}, "agents", "a"),
}
_LANES = {
    "plain": ("x = 1\n", {}, None),
    "declared": (
        "x = 1\n",
        {"command": ["python", "agent.py"], "interface": {"kind": "command"}},
        "command",
    ),
    "callback": (_callback(), {}, None),
}


@pytest.mark.parametrize("lane", sorted(_LANES))
@pytest.mark.parametrize("shape", sorted(_SHAPES))
def test_subfolder_install_root_and_run_folder(tmp_path, shape, lane):
    files, installs_at, starts_in = _SHAPES[shape]
    text, runtime, kind = _LANES[lane]
    source = _repo(tmp_path, {**files, "agents/a/agent.py": text})

    agent = _agent_of(_plan_for(source, "agents/a", dict(runtime), kind=kind))

    assert agent.working_directory == installs_at
    if starts_in is None:
        assert agent.run_command[:4] == ["uv", "run", "--no-sync", "python"]
        assert agent.source_component == "."
        assert not any(argv[:2] == ["ln", "-s"] for argv in agent.build_commands)
        assert "requirements.txt" not in json.dumps(agent.build_commands)
    else:
        assert agent.run_command[:5] == [*_STARTED, starts_in]
        assert agent.source_component == starts_in
        link = ["../" * len(Path(starts_in).parts) + ".venv", f"{starts_in}/.venv"]
        assert ["ln", "-s", *link] in agent.build_commands
    if lane == "callback":
        assert agent.environment["ALK_CALLBACK_ENTRYPOINT"] == "agent:agent_callback"


def test_subfolder_workspace_member(tmp_path):
    source = _repo(
        tmp_path,
        {
            "pyproject.toml": '[tool.uv.workspace]\nmembers=["agents/*"]\n',
            "agents/a/pyproject.toml": "[project]\nname='agent-a'\nversion='1'\n",
            "agents/b/pyproject.toml": "[project]\nname='agent-b'\nversion='1'\n",
            "agents/a/agent.py": "x = 1\n",
        },
    )

    agent = _agent_of(_plan_for(source, "agents/a"))

    assert agent.working_directory == "."
    assert agent.source_component == "agents/a"
    assert agent.run_command[:5] == [*_STARTED, "agents/a"]
    links = [argv for argv in agent.build_commands if argv[:2] == ["ln", "-s"]]
    assert links == [["ln", "-s", "../../.venv", "agents/a/.venv"]]


def test_subfolder_setup_py_lane_links_venv(tmp_path):
    source = _repo(
        tmp_path,
        {
            "setup.py": "from setuptools import setup\nsetup()\n",
            "agents/a/agent.py": "x = 1\n",
        },
    )

    agent = _agent_of(_plan_for(source, "agents/a", {"version": "3.12"}))

    assert agent.run_command[:5] == [*_STARTED, "agents/a"]
    assert ["ln", "-s", "../../.venv", "agents/a/.venv"] in agent.build_commands

    # setup.py without an explicit Python version still creates and links a root .venv.
    unpinned = _agent_of(_plan_for(source, "agents/a"))
    assert ["ln", "-s", "../../.venv", "agents/a/.venv"] in unpinned.build_commands

    # A bare interpreter with no environment has nothing to link.
    bare_root = tmp_path / "bare"
    bare_root.mkdir()
    bare_source = _repo(bare_root, {"agents/a/agent.py": "x = 1\n"})
    bare = _agent_of(_plan_for(bare_source, "agents/a"))
    assert not any(argv[:2] == ["ln", "-s"] for argv in bare.build_commands)


def test_subfolder_scopes_credentials_with_the_project_above(tmp_path):
    source = _repo(
        tmp_path,
        {
            "pyproject.toml": _PROJECT,
            "agents/a/agent.py": _callback(),
            "agents/b/agent.py": _callback("B_ONLY_API_KEY"),
        },
    )

    _, output = _bundle(tmp_path, source, "agents/a")

    manifest = json.loads((output / "credentials.json").read_text())
    required = {item["environment_name"]: item["required"] for item in manifest["requirements"]}
    assert required["B_ONLY_API_KEY"] is False


def test_subfolder_requires_what_its_shared_code_reads(tmp_path):
    source = _repo(
        tmp_path,
        {
            "pyproject.toml": _PROJECT,
            "common/__init__.py": "",
            "common/llm.py": 'import os\nKEY = os.environ["SHARED_API_KEY"]\n',
            "agents/a/agent.py": "from common import llm\n" + _callback(),
        },
    )

    _, output = _bundle(tmp_path, source, "agents/a")

    manifest = json.loads((output / "credentials.json").read_text())
    required = {item["environment_name"]: item["required"] for item in manifest["requirements"]}
    assert required["SHARED_API_KEY"] is True


def test_a_workspace_member_requires_what_its_shared_code_reads(tmp_path):
    # It ships from the workspace root, so the shared code it imports is shipped, and read.
    source = _repo(
        tmp_path,
        {
            "pyproject.toml": '[tool.uv.workspace]\nmembers=["agents/*"]\n',
            "agents/a/pyproject.toml": "[project]\nname='agent-a'\nversion='1'\n",
            "agents/b/pyproject.toml": "[project]\nname='agent-b'\nversion='1'\n",
            "common/__init__.py": "",
            "common/llm.py": 'import os\nKEY = os.environ["SHARED_API_KEY"]\n',
            "agents/a/agent.py": "from common import llm\n" + _callback(),
            "agents/b/agent.py": _callback("B_ONLY_API_KEY"),
        },
    )

    _, output = _bundle(tmp_path, source, "agents/a")

    manifest = json.loads((output / "credentials.json").read_text())
    required = {item["environment_name"]: item["required"] for item in manifest["requirements"]}
    assert required["SHARED_API_KEY"] is True
    assert required.get("B_ONLY_API_KEY") is not True


@pytest.mark.parametrize("layout", ["libs/common/src/common", "libs/common/common"])
def test_a_workspace_member_requires_what_another_member_it_imports_reads(tmp_path, layout):
    # The shared code is its own member, installed by `uv run` and imported
    # by its package name, in a src/ or a flat layout.
    source = _repo(
        tmp_path,
        {
            "pyproject.toml": '[tool.uv.workspace]\nmembers=["agents/*", "libs/*"]\n',
            "agents/a/pyproject.toml": "[project]\nname='agent-a'\nversion='1'\n"
            "dependencies=['common']\n[tool.uv.sources]\ncommon={workspace=true}\n",
            "agents/b/pyproject.toml": "[project]\nname='agent-b'\nversion='1'\n",
            "libs/common/pyproject.toml": "[project]\nname='common'\nversion='1'\n",
            f"{layout}/__init__.py": "",
            f"{layout}/llm.py": 'import os\nKEY = os.environ["SHARED_API_KEY"]\n',
            "agents/a/agent.py": "from common import llm\n" + _callback(),
            "agents/b/agent.py": _callback("B_ONLY_API_KEY"),
        },
    )

    _, output = _bundle(tmp_path, source, "agents/a")

    manifest = json.loads((output / "credentials.json").read_text())
    required = {item["environment_name"]: item["required"] for item in manifest["requirements"]}
    assert required["SHARED_API_KEY"] is True
    assert required.get("B_ONLY_API_KEY") is not True


def test_callable_without_its_own_callback_ignores_a_siblings(tmp_path):
    source = _repo(
        tmp_path,
        {"agents/a/agent.py": "x = 1\n", "agents/b/agent.py": _callback()},
    )

    with pytest.raises(BundleAuthorError, match="callback_entrypoint_missing"):
        _plan_for(source, "agents/a", kind="callable")


def test_callable_command_needs_its_own_callback_not_a_siblings(tmp_path):
    source = _repo(
        tmp_path,
        {"agents/a/agent.py": "x = 1\n", "agents/b/agent.py": _callback()},
    )
    runtime = {
        "command": ["python", "agent.py"],
        "interface": {
            "kind": "callable",
            "protocol": "fi.alk",
            "path": "",
            "health_path": "",
            "include_tools": True,
        },
    }

    with pytest.raises(BundleAuthorError, match="generated_runtime_entrypoint_ambiguous"):
        _bundle(tmp_path, source, "agents/a", runtime)


def test_subfolder_wrapper_really_changes_folder(tmp_path):
    source = _repo(
        tmp_path, {"pyproject.toml": _PROJECT, "agents/a/agent.py": "x = 'inside'\n"}
    )
    agent = _agent_of(_plan_for(source, "agents/a"))
    assert agent.run_command[0] == "sh"
    started = agent.run_command[:5]

    where = subprocess.run(
        [*started, "pwd"], cwd=source, check=True, text=True, capture_output=True
    )
    read = subprocess.run(
        [*started, "cat", "agent.py"], cwd=source, check=True, text=True, capture_output=True
    )

    assert Path(where.stdout.strip()).resolve() == (source / "agents" / "a").resolve()
    assert read.stdout == "x = 'inside'\n"


def test_subfolder_narrows_agent_py_search(tmp_path):
    source = _repo(
        tmp_path,
        {
            "pyproject.toml": _PROJECT,
            "agents/a/src/agent.py": "x = 1\n",
            "agents/b/agent.py": "x = 2\n",
        },
    )
    manifest, _ = _bundle(tmp_path, source, "agents/a")

    agent = _agent_of(manifest)

    assert agent.run_command[:5] == [*_STARTED, "agents/a"]
    assert agent.run_command[-1] == "src/agent.py"


def test_two_callbacks_subfolder_picks_its_own(tmp_path):
    source = _repo(
        tmp_path,
        {
            "agents/a/agent.py": _callback(),
            "agents/b/agent.py": _callback("B_ONLY_API_KEY"),
        },
    )
    manifest, output = _bundle(tmp_path, source, "agents/a")

    agent = _agent_of(manifest)

    assert agent.environment["ALK_CALLBACK_ENTRYPOINT"] == "agent:agent_callback"
    assert _sealed(output)["runtime"]["interface"]["kind"] == "callable"


def test_sibling_callback_does_not_flip_interface(tmp_path):
    source = _repo(
        tmp_path, {"agents/a/agent.py": "x = 1\n", "agents/b/agent.py": _callback()}
    )
    manifest, output = _bundle(tmp_path, source, "agents/a")

    assert "ALK_CALLBACK_ENTRYPOINT" not in _agent_of(manifest).environment
    assert not _sealed(output)["runtime"].get("interface")


def test_subfolder_langgraph_entry_runs_from_subfolder(tmp_path):
    source = _repo(
        tmp_path,
        {
            "pyproject.toml": _PROJECT,
            "agents/a/langgraph.json": json.dumps({"graphs": {"A": "./graph.py:graph"}}),
            "agents/a/graph.py": "graph = object()\n",
            "agents/b/langgraph.json": json.dumps({"graphs": {"B": "./other.py:graph"}}),
            "agents/b/other.py": "graph = object()\n",
        },
    )
    manifest, output = _bundle(tmp_path, source, "agents/a")

    agent = _agent_of(manifest)

    assert agent.environment["ALK_LANGGRAPH_ENTRYPOINT"] == "graph.py:graph"
    assert agent.run_command[:5] == [*_STARTED, "agents/a"]
    assert _sealed(output)["runtime"]["interface"]["kind"] == "callable"


def test_subfolder_ignores_sibling_toolbox(tmp_path):
    source = _repo(
        tmp_path,
        {
            "agents/a/agent.py": "x = 1\n",
            "agents/b/agent.py": "from toolbox_core import ToolboxSyncClient\n",
            "agents/b/tools.yaml": (
                "tools:\n  lookup:\n    kind: postgres-sql\n    statement: select 1\n"
                "toolsets:\n  all: [lookup]\n"
            ),
        },
    )
    manifest, _ = _bundle(tmp_path, source, "agents/a")

    assert "mcp-toolbox" not in [process.name for process in manifest.processes]


def test_subfolder_own_toolbox_beside_a_siblings(tmp_path):
    toolbox = (
        "tools:\n  {name}:\n    kind: postgres-sql\n    statement: select 1\n"
        "toolsets:\n  all: [{name}]\n"
    )
    source = _repo(
        tmp_path,
        {
            "agents/a/agent.py": "from toolbox_core import ToolboxSyncClient\n",
            "agents/a/tools.yaml": toolbox.format(name="own_lookup"),
            "agents/b/agent.py": "from toolbox_core import ToolboxSyncClient\n",
            "agents/b/tools.yaml": toolbox.format(name="sibling_lookup"),
        },
    )

    _, output = _bundle(tmp_path, source, "agents/a")

    definition = (output / "generated" / "mcp-toolbox" / "toolbox.json").read_text()
    assert "own_lookup" in definition and "sibling_lookup" not in definition


def test_subfolder_reads_only_the_folders_alk_yaml(tmp_path, monkeypatch):
    source = _repo(tmp_path, {"agents/a/agent.py": "x = 1\n"})
    from fi.alk.harness import bundle_author_v2

    read: list[Path] = []
    real = bundle_author_v2._declared_runtime_environment

    def spying(folder):
        read.append(Path(folder).resolve())
        return real(folder)

    monkeypatch.setattr(bundle_author_v2, "_declared_runtime_environment", spying)

    _bundle(tmp_path, source, "agents/a")

    assert read and set(read) == {(source / "agents" / "a").resolve()}


def test_subfolder_ignores_sibling_alk_yaml(tmp_path):
    source = _repo(
        tmp_path,
        {
            "alk.yaml": "runtime:\n  environment:\n    ROOT_SETTING: root\n",
            "agents/a/alk.yaml": "runtime:\n  environment:\n    A_SETTING: own\n",
            "agents/a/agent.py": "x = 1\n",
        },
    )
    manifest, _ = _bundle(tmp_path, source, "agents/a")

    environment = _agent_of(manifest).environment

    assert environment["A_SETTING"] == "own"
    assert "ROOT_SETTING" not in environment


def test_subfolder_ignores_root_dockerfile(tmp_path):
    source = _repo(
        tmp_path,
        {
            "Dockerfile": 'FROM python:3.12\nCMD ["python", "server.py"]\n',
            "agents/a/agent.py": "x = 1\n",
        },
    )
    runtime = {"interface": {"kind": "http", "port": 9000, "path": "/chat"}}
    manifest, _ = _bundle(tmp_path, source, "agents/a", dict(runtime))

    assert "server.py" not in json.dumps(_agent_of(manifest).run_command)
    plan = _plan_for(source, "agents/a", dict(runtime), kind="http")
    assert plan.packaging == "generated_python"


def test_subfolder_with_a_project_above_ignores_the_root_dockerfile(tmp_path):
    source = _repo(
        tmp_path,
        {
            "pyproject.toml": _PROJECT,
            "Dockerfile": 'FROM python:3.12\nCMD ["python", "server.py"]\n',
            "agents/a/agent.py": "x = 1\n",
        },
    )

    agent = _agent_of(_plan_for(source, "agents/a"))

    assert "server.py" not in json.dumps(agent.run_command)


@pytest.mark.parametrize("kind", ["http", None])
def test_subfolder_dockerfile_launcher_follows_the_requirements_above(tmp_path, kind):
    source = _repo(
        tmp_path,
        {
            "requirements.txt": "flask\n",
            "agents/a/agent.py": "x = 1\n",
            "agents/a/Dockerfile": 'FROM python:3.12\nCMD ["python", "server.py"]\n',
        },
    )
    runtime = {"interface": {"kind": "http", "port": 9000, "path": "/chat"}} if kind else {}

    agent = _agent_of(_plan_for(source, "agents/a", runtime, kind=kind))

    assert agent.run_command[-2:] == [".venv/bin/python", "server.py"]


def test_subfolder_reads_its_own_readme_schema(tmp_path):
    fence = "```sql\nCREATE TABLE {name} (id integer primary key);\n```\n"
    source = _repo(
        tmp_path,
        {
            "README.md": fence.format(name="root_table"),
            "agents/a/README.md": fence.format(name="own_table"),
        },
    )
    contract = {"runtime": {"source_subfolder": "agents/a"}}

    [schema] = _source_schema_artifacts(source, contract=contract)

    assert schema.relative_path == "agents/a/README.md#sql-1"
    assert "own_table" in schema.sql and "root_table" not in schema.sql


def test_subfolder_reads_its_own_schema_sql(tmp_path):
    source = _repo(
        tmp_path,
        {
            "schema.sql": "CREATE TABLE root_table (id integer primary key);\n",
            "agents/a/db/schema.sql": "CREATE TABLE own_table (id integer primary key);\n",
        },
    )
    contract = {"runtime": {"source_subfolder": "agents/a"}}

    paths = [item.relative_path for item in _source_schema_artifacts(source, contract=contract)]

    assert paths == ["agents/a/db/schema.sql"]


def test_subfolder_ignores_root_schema_sql(tmp_path):
    source = _repo(
        tmp_path,
        {
            "schema.sql": "CREATE TABLE root_table (id integer primary key);\n",
            "agents/a/agent.py": "x = 1\n",
        },
    )
    contract = {"runtime": {"source_subfolder": "agents/a"}}

    assert _source_schema_artifacts(source, contract=contract) == []
    whole = _source_schema_artifacts(source, contract={"runtime": {}})
    assert [item.relative_path for item in whole] == ["schema.sql"]


def test_subfolder_protects_install_root_requirements(tmp_path):
    source = _repo(
        tmp_path, {"requirements.txt": "requests\n", "agents/a/agent.py": "x = 1\n"}
    )

    with pytest.raises(
        (GeneratedRuntimeError, BundleAuthorError), match="context_exclude_required"
    ):
        _bundle(
            tmp_path,
            source,
            "agents/a",
            {"language": "python", "context_excludes": ["requirements.txt"]},
        )


def test_no_subfolder_member_may_exclude_a_root_requirements_file(tmp_path):
    from fi.alk.harness.bundle_author_v2 import _package_process_sources
    from fi.alk.harness.contract import Runtime

    source = _repo(
        tmp_path,
        {
            "pyproject.toml": '[tool.uv.workspace]\nmembers=["server"]\n',
            "requirements.txt": "requests\n",
            "server/pyproject.toml": "[project]\nname='server'\nversion='1'\n",
            "server/agent.py": "x = 1\n",
        },
    )
    runtime = Runtime(language="python", context_excludes=["requirements.txt"])
    plan = resolve_environment_plan(
        source, _job(connector="auto"), contract_runtime=runtime.model_dump()
    )
    assert _agent_of(plan).source_component == "server"

    packaged = _package_process_sources(source, tmp_path / "bundle", plan, runtime)

    agent = _agent_of(packaged)
    assert not (tmp_path / "bundle" / agent.working_directory / "requirements.txt").exists()


@pytest.mark.parametrize(
    "project, installs_at, starts_in",
    [
        ({}, "agents/a", None),
        ({"pyproject.toml": _PROJECT}, ".", "agents/a"),
        ({"requirements.txt": "requests\n"}, ".", "agents/a"),
        ({"setup.py": "from setuptools import setup\nsetup()\n"}, "agents/a", None),
    ],
    ids=["no_project", "project_above", "requirements_above", "setup_py_only"],
)
def test_subfolder_nested_agent_py_entry(tmp_path, project, installs_at, starts_in):
    source = _repo(tmp_path, {**project, "agents/a/src/agent.py": "x = 1\n"})

    agent = _agent_of(_plan_for(source, "agents/a"))

    assert agent.working_directory == installs_at
    assert agent.run_command[-1] == "src/agent.py"
    if starts_in:
        assert agent.run_command[:5] == [*_STARTED, starts_in]
    else:
        assert agent.run_command[0] != "sh"


def test_subfolder_nested_own_project_goes_to_repair(tmp_path):
    source = _repo(
        tmp_path,
        {
            "agents/a/app/pyproject.toml": _PROJECT,
            "agents/a/app/agent.py": "x = 1\n",
        },
    )

    with pytest.raises(BundleAuthorError) as refused:
        _plan_for(source, "agents/a")

    assert "runtime_workdir_nested_project" in str(refused.value)
    assert "set runtime.workdir to agents/a/app" in str(refused.value)


def test_subfolder_nested_own_project_callback_goes_to_repair(tmp_path):
    source = _repo(
        tmp_path,
        {
            "agents/a/app/pyproject.toml": _PROJECT,
            "agents/a/app/agent.py": _callback(),
        },
    )

    with pytest.raises(BundleAuthorError) as refused:
        _plan_for(source, "agents/a")

    assert "runtime_workdir_nested_project" in str(refused.value)
    assert "set runtime.workdir to agents/a/app" in str(refused.value)


def test_contract_workdir_outside_subfolder_refused_at_plan(tmp_path):
    source = _repo(
        tmp_path, {"agents/a/agent.py": "x = 1\n", "agents/b/agent.py": "x = 2\n"}
    )

    with pytest.raises(BundleAuthorError, match="runtime_workdir_outside_subfolder"):
        _plan_for(source, "agents/a", {"workdir": "agents/b"})


def test_workdir_inside_subfolder_kept(tmp_path):
    source = _repo(
        tmp_path, {"pyproject.toml": _PROJECT, "agents/a/app/server.py": "x = 1\n"}
    )
    runtime = {
        "execution": "native",
        "workdir": "agents/a/app",
        "command": ["python", "server.py"],
        "interface": {"kind": "http", "port": 8001},
    }

    agent = _agent_of(_plan_for(source, "agents/a", runtime, kind="http"))

    assert agent.run_command == [*_STARTED, "agents/a/app", "python", "server.py"]


@pytest.mark.parametrize("workdir", ["", "agents/a/"])
def test_http_chat_default_workdir_reaches_discovery(tmp_path, workdir):
    source = _repo(tmp_path, {"agents/a/agent.py": "x = 1\n"})
    runtime = {"workdir": workdir, "interface": {"kind": "http", "port": 8001}}

    agent = _agent_of(_plan_for(source, "agents/a", runtime, kind="http"))

    assert agent.run_command[-1] == "agent.py"


def test_empty_workdir_at_bundling(tmp_path):
    source = _repo(tmp_path, {"agents/a/agent.py": "x = 1\n"})
    _, output = _bundle(tmp_path, source, "agents/a", {"language": "python"})

    runtime = _sealed(output)["runtime"]

    assert runtime["workdir"] == "agents/a"
    assert runtime["source_subfolder"] == "agents/a"


def test_no_subfolder_plan_is_unchanged(tmp_path):
    source = _repo(tmp_path, {"pyproject.toml": _PROJECT, "agents/a/agent.py": "x = 1\n"})

    agent = _agent_of(
        resolve_environment_plan(
            source,
            _job(connector="auto"),
            contract_modality="chat",
            contract_runtime={},
        )
    )

    assert agent.working_directory == "."
    assert agent.source_component == "."
    assert agent.run_command == ["uv", "run", "--no-sync", "python", "agents/a/agent.py"]
    assert not any(argv[:2] == ["ln", "-s"] for argv in agent.build_commands)


def test_no_subfolder_sealed_contract_is_byte_identical(tmp_path):
    source = _repo(tmp_path, {"agent.py": "x = 1\n"})
    written = {"modality": "chat", "runtime": None, "data_store": {"kind": "none"}, "tools": []}
    job = _job(connector="auto", metadata={"generic_harness_v1": True})

    _, output = _bundle(tmp_path, source, None, job=job, contract=written)

    sealed = _sealed(output)
    assert sealed == written
    assert "source_subfolder" not in json.dumps(sealed)


def test_no_subfolder_no_failure_file(tmp_path, monkeypatch):
    from fi.alk.harness import bundle_author_v2 as module

    source = _repo(tmp_path, {"agent.py": "x = 1\n"})
    authoring = _authoring(tmp_path)
    job_path = tmp_path / "job.json"
    job_path.write_text(_job(connector="auto").model_dump_json(), encoding="utf-8")
    seen = []
    monkeypatch.setattr(module, "author_bundle_v2", lambda **kwargs: seen.append(kwargs))

    code = module.main(
        [
            "--job", str(job_path), "--source", str(source),
            "--authoring", str(authoring), "--output", str(tmp_path / "bundle"),
        ]
    )

    assert code == 0 and len(seen) == 1
    assert not (authoring / "failure.json").exists()


def test_subfolder_voice_entry_gets_start(tmp_path):
    source = _repo(
        tmp_path,
        {
            "pyproject.toml": _PROJECT,
            "agents/a/agent.py": (
                "from livekit.agents import cli, WorkerOptions\n"
                "cli.run_app(WorkerOptions(entrypoint_fnc=None))\n"
            ),
        },
    )
    authoring = _authoring(tmp_path)
    _write_voice_contract(authoring)
    job = _github_job(
        "agents/a",
        with_secrets=True,
        secret_aliases=("LIVEKIT_API_KEY", "LIVEKIT_API_SECRET", "LIVEKIT_URL"),
    )

    bundle = author_bundle_v2(
        source=source, job=job, authoring=authoring, output=tmp_path / "bundle"
    )

    agent = _agent_of(bundle)
    assert agent.run_command[:5] == [*_STARTED, "agents/a"]
    assert agent.run_command[-1:] == ["start"]


def test_subfolder_bun_runs_from_subfolder(tmp_path):
    source = _repo(
        tmp_path,
        {
            "pyproject.toml": _PROJECT,
            "agents/a/package.json": json.dumps({"name": "a", "packageManager": "bun@1.3.14"}),
            "agents/a/bun.lock": '{"lockfileVersion": 1}',
            "agents/a/server.ts": "Bun.serve({fetch: () => new Response('ok')})",
        },
    )
    runtime = {
        "language": "bun",
        "version": "1.3.14",
        "execution": "native",
        "command": ["bun", "run", "server.ts"],
        "interface": {"kind": "http", "port": 8001},
    }

    agent = _agent_of(_plan_for(source, "agents/a", runtime, kind="http"))

    assert agent.working_directory == "agents/a"
    assert agent.run_command == ["bun", "run", "server.ts"]
    assert agent.build_commands[-1] == ["bun", "install", "--frozen-lockfile"]


def test_subfolder_workspaces_relative_to_run_folder(tmp_path):
    source = _repo(
        tmp_path, {"pyproject.toml": _PROJECT, "agents/a/agent.py": "x = 1\n"}
    )

    agent = _agent_of(
        _plan_for(source, "agents/a", {"workspaces": {"files": "files"}})
    )

    assert agent.workspaces == {"files": "agents/a/files"}


def test_subfolder_config_files_unchanged(tmp_path):
    source = _repo(
        tmp_path, {"pyproject.toml": _PROJECT, "agents/a/agent.py": "x = 1\n"}
    )
    runtime = {
        "config_files": {"agents/a/settings.env": {"values": {"MODE": "test"}}},
        "directories": ["agents/a/data"],
    }

    agent = _agent_of(_plan_for(source, "agents/a", runtime))

    assert set(agent.config_files) == {"agents/a/settings.env"}
    assert agent.directories == ["agents/a/data"]


def test_subfolder_ignores_root_compose_with_broker(tmp_path, monkeypatch):
    monkeypatch.setenv("ALK_COMPOSE_BROKER_SOCKET", "/private/alk/broker.sock")
    source = _repo(
        tmp_path,
        {
            "compose.yaml": "services:\n  rootsvc:\n    build: .\n",
            "agents/a/agent.py": "x = 1\n",
        },
    )

    plan = _plan_for(source, "agents/a")

    assert plan.packaging == "generated_python"
    assert plan.control_service == "agent"


def test_subfolder_requires_a_named_root_compose_files_values(tmp_path, monkeypatch):
    from fi.alk.harness import bundle_author_v2

    source = _repo(
        tmp_path,
        {
            "agents/a/agent.py": "x = 1\n",
            "compose.yaml": (
                "services:\n  agent:\n    build: agents/a\n    command: [python, agent.py]\n"
                "    ports: ['8080:8080']\n"
            ),
        },
    )
    seen: dict = {}

    class _Seen(Exception):
        pass

    def stop(*args, **kwargs):
        seen.update(kwargs)
        raise _Seen

    monkeypatch.setattr(bundle_author_v2, "discover_credentials", stop)

    with pytest.raises(_Seen):
        _bundle(
            tmp_path,
            source,
            "agents/a",
            runtime={
                "language": "python",
                "execution": "compose",
                "compose_file": "compose.yaml",
                "service": "agent",
                "interface": {"kind": "http", "port": 8080, "path": "/chat"},
            },
        )

    assert seen["agent_compose_file"] == "compose.yaml"
    assert seen["agent_subfolder"] == "agents/a"
    # A Compose plan has no source process, so the folder's install root is what's scanned.
    assert "agents/a" in seen["scan_paths"]


def test_subfolder_finds_its_own_compose_with_broker(tmp_path, monkeypatch):
    monkeypatch.setenv("ALK_COMPOSE_BROKER_SOCKET", "/private/alk/broker.sock")
    source = _repo(
        tmp_path,
        {
            "compose.yaml": "services:\n  rootsvc:\n    build: .\n",
            "agents/a/server.py": "x = 1\n",
            "agents/a/compose.yaml": (
                "services:\n  agent:\n    build: .\n    command: [python, server.py]\n"
            ),
        },
    )

    plan = _plan_for(
        source, "agents/a", {"interface": {"kind": "http", "port": 8080}}, kind="http"
    )

    assert plan.packaging == "compose"
    assert plan.control_service == "agent"


def _bundle_main(tmp_path, job, source, authoring):
    from fi.alk.harness.bundle_author_v2 import main

    job_path = tmp_path / "job.json"
    job_path.write_text(job.model_dump_json(), encoding="utf-8")
    return main(
        [
            "--job", str(job_path), "--source", str(source),
            "--authoring", str(authoring), "--output", str(tmp_path / "bundle"),
        ]
    )


def test_bundle_main_bad_subfolder_writes_failure(tmp_path):
    source = _repo(tmp_path, {"agents/a/agent.py": "x = 1\n"})
    authoring = _authoring(tmp_path)

    code = _bundle_main(tmp_path, _github_job("agents/missing"), source, authoring)

    assert code == 78
    failure = json.loads((authoring / "failure.json").read_text())
    assert (failure["domain"], failure["stage"], failure["code"], failure["retryable"]) == (
        "agent",
        "acquiring_source",
        "subfolder_not_found",
        False,
    )
    assert not (tmp_path / "bundle").exists()


def _saved_from(tmp_path, source, folder):
    from fi.alk.harness.tools import accept_contract

    authoring = _authoring(tmp_path)
    saved = accept_contract(
        {
            "agent": "pair",
            "real_use_cases": ["order"],
            "tools": [{"name": "add", "args": ["item_id"]}],
        },
        authoring,
        source_root=source,
        subfolder=folder,
    )
    assert not saved.get("is_error")
    return authoring


def test_bundle_main_contract_from_another_folder_writes_failure(tmp_path):
    source = _repo(
        tmp_path, {"agents/a/agent.py": "x = 1\n", "agents/b/agent.py": "x = 2\n"}
    )
    authoring = _saved_from(tmp_path, source, "agents/a")

    code = _bundle_main(tmp_path, _github_job("agents/b"), source, authoring)

    assert code == 78
    failure = json.loads((authoring / "failure.json").read_text())
    assert failure["code"] == "subfolder_not_found"
    assert failure["details"] == {"subfolder": "agents/b", "built_from": "agents/a"}


def test_bundle_main_job_without_a_folder_on_a_folder_contract_writes_failure(tmp_path):
    source = _repo(tmp_path, {"agents/a/agent.py": "x = 1\n"})
    authoring = _saved_from(tmp_path, source, "agents/a")

    code = _bundle_main(tmp_path, _github_job(None), source, authoring)

    assert code == 78
    failure = json.loads((authoring / "failure.json").read_text())
    assert failure["code"] == "subfolder_not_found"
    assert failure["details"] == {"subfolder": "", "built_from": "agents/a"}
    assert "agents/a" in failure["message"] and "repository root" in failure["message"]


@pytest.mark.parametrize("contract", [{"tools": []}, {"runtime": None, "tools": []}])
def test_bundle_main_contract_without_runtime_writes_failure(tmp_path, contract):
    source = _repo(tmp_path, {"agents/a/agent.py": "x = 1\n"})
    authoring = _authoring(tmp_path)
    (authoring / "contract.json").write_text(json.dumps(contract), encoding="utf-8")

    code = _bundle_main(tmp_path, _github_job("agents/a"), source, authoring)

    assert code == 78
    failure = json.loads((authoring / "failure.json").read_text())
    assert failure["code"] == "subfolder_not_found"
    assert failure["details"] == {"subfolder": "agents/a", "built_from": ""}
    assert not (tmp_path / "bundle").exists()


def test_bundle_main_matching_folder_passes(tmp_path, monkeypatch):
    from fi.alk.harness import bundle_author_v2 as module

    source = _repo(tmp_path, {"agents/a/agent.py": "x = 1\n"})
    authoring = _saved_from(tmp_path, source, "agents/a")
    seen = []
    monkeypatch.setattr(module, "author_bundle_v2", lambda **kwargs: seen.append(kwargs))

    code = _bundle_main(tmp_path, _github_job("agents/a"), source, authoring)

    assert code == 0 and len(seen) == 1
    assert not (authoring / "failure.json").exists()


_GATEWAY_MARK = "ALK_OPENAI_AGENTS_CHAT_COMPLETIONS"
_TRACING_OFF = "OPENAI_AGENTS_DISABLE_TRACING"


def _gateway_job(
    target_model: str | None, direct_model_names: list[str] | None = None
) -> HarnessJob:
    job = _job(connector="auto")
    if target_model is not None:
        job.agent.config["target_model"] = target_model
    if direct_model_names is not None:
        job.agent.config["direct_model_names"] = direct_model_names
    return job


def _gateway_control_environment(
    tmp_path: Path,
    lane: str,
    target_model: str | None,
    direct_model_names: list[str] | None = None,
):
    if lane == "compose":
        source = tmp_path / "compose-agent"
        source.mkdir()
        (source / "agent.py").write_text("print('agent')\n", encoding="utf-8")
        (source / "requirements.txt").write_text("\n", encoding="utf-8")
        (source / "compose.yml").write_text(
            "services:\n  postgres:\n    image: postgres:16\n  agent:\n    build: .\n"
            "    depends_on:\n      postgres: {condition: service_healthy}\n",
            encoding="utf-8",
        )
        plan = resolve_environment_plan(
            source,
            _gateway_job(target_model, direct_model_names),
            contract_modality="chat",
            contract_interface_kind="http",
            contract_runtime={},
        )
    else:
        text, runtime, kind = _LANES[lane]
        source = _repo(
            tmp_path,
            {"pyproject.toml": _PROJECT, "agent.py": text},
        )
        plan = resolve_environment_plan(
            source,
            _gateway_job(target_model, direct_model_names),
            contract_modality="chat",
            contract_interface_kind=kind,
            contract_runtime=dict(runtime),
        )
    return next(p for p in plan.processes if p.name == plan.control_service).environment


@pytest.mark.parametrize("lane", ["callback", "declared", "compose"])
def test_routed_target_model_marks_the_agent_process_for_chat_completions(
    tmp_path: Path, lane: str
) -> None:
    environment = _gateway_control_environment(
        tmp_path, lane, "vertex_ai/gemini-3.7-flash"
    )
    assert environment[_GATEWAY_MARK] == "1"
    # Off until the kit's hook has kept the SDK's export local; the hook turns it back on.
    assert environment[_TRACING_OFF] == "1"


@pytest.mark.parametrize("lane", ["callback", "declared"])
def test_routed_sdk_agent_in_a_repo_with_an_agents_folder_has_tracing_off_until_the_hook(
    tmp_path: Path, lane: str
) -> None:
    text, runtime, kind = _LANES[lane]
    source = _repo(
        tmp_path,
        {
            "pyproject.toml": _PROJECT,
            "agents/__init__.py": "",
            "agent.py": "from agents import Agent, Runner\n" + text,
        },
    )
    plan = resolve_environment_plan(
        source,
        _gateway_job("vertex_ai/gemini-3.7-flash"),
        contract_modality="chat",
        contract_interface_kind=kind,
        contract_runtime=dict(runtime),
    )
    environment = next(
        p for p in plan.processes if p.name == plan.control_service
    ).environment
    assert environment[_GATEWAY_MARK] == "1"
    assert environment[_TRACING_OFF] == "1"


@pytest.mark.parametrize(
    "customer_value", [None, "0", "1"], ids=["unset", "customer_zero", "customer_one"]
)
def test_routed_compose_runtime_control_service_has_tracing_off_until_the_hook(
    tmp_path: Path, customer_value: str | None
) -> None:
    from fi.alk.harness.contract import Runtime

    # The compose runtime path builds the control service from the compose file's source services.
    environment_block = (
        f"    environment:\n      {_TRACING_OFF}: '{customer_value}'\n"
        if customer_value is not None
        else ""
    )
    (tmp_path / "agent.py").write_text("print('agent')\n", encoding="utf-8")
    (tmp_path / "compose.yaml").write_text(
        "services:\n  agent:\n    build: .\n    command: [python, agent.py]\n"
        + environment_block,
        encoding="utf-8",
    )
    runtime = Runtime(
        language="python", execution="compose", compose_file="compose.yaml", service="agent"
    )
    plan = resolve_environment_plan(
        tmp_path,
        _gateway_job("vertex_ai/gemini-3.7-flash"),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime=runtime.model_dump(),
    )
    environment = next(
        p for p in plan.processes if p.name == plan.control_service
    ).environment
    assert environment[_GATEWAY_MARK] == "1"
    # A customer's own "0" doesn't turn it on before the hook has kept the export local.
    assert environment[_TRACING_OFF] == "1"
    # The marker tells the hook the switch is the kit's to turn back on; a customer's own "1"
    # stays theirs.
    assert ("ALK_SDK_TRACING_OFF_BY_KIT" in environment) is (customer_value != "1")


def test_routed_command_agent_keeps_framework_observation_with_tracing_off_until_the_hook(
    tmp_path: Path,
) -> None:
    # A command-run Agents SDK agent's tool calls come from the framework spans the kit observes;
    # the hook turns the SDK's tracing back on once its export is local, so the observer reads.
    (tmp_path / "agent.py").write_text("print('ready')\n")
    (tmp_path / "pyproject.toml").write_text('[project]\nname="agent"\nversion="1"\n')
    plan = resolve_environment_plan(
        tmp_path,
        _gateway_job("vertex_ai/gemini-3.7-flash"),
        contract_runtime={
            "language": "python", "execution": "native", "command": ["python", "agent.py"],
        },
        contract_interface_kind="command",
        contract_modality="chat",
    )
    control = next(p for p in plan.processes if p.name == plan.control_service)
    assert control.environment[_GATEWAY_MARK] == "1"
    assert control.environment["ALK_OBSERVE_FRAMEWORKS"] == "1"
    assert control.environment[_TRACING_OFF] == "1"


@pytest.mark.parametrize(
    "command",
    [["python", "-I", "agent.py"], ["python3", "-E", "agent.py"], ["python", "-uS", "agent.py"]],
    ids=["isolated", "ignore_environment", "no_site"],
)
def test_a_routed_python_that_skips_the_hook_gets_the_sdks_tracing_switch(
    tmp_path: Path, command: list[str]
) -> None:
    # -I, -E and -S never load the hook, so only the SDK's own switch keeps its export off.
    (tmp_path / "agent.py").write_text("print('ready')\n")
    (tmp_path / "pyproject.toml").write_text('[project]\nname="agent"\nversion="1"\n')
    plan = resolve_environment_plan(
        tmp_path,
        _gateway_job("vertex_ai/gemini-3.7-flash"),
        contract_runtime={"language": "python", "execution": "native", "command": command},
        contract_interface_kind="command",
        contract_modality="chat",
    )
    control = next(p for p in plan.processes if p.name == plan.control_service)
    assert control.environment[_TRACING_OFF] == "1"


@pytest.mark.parametrize("lane", ["callback", "declared", "compose"])
def test_an_azure_deployment_name_is_routed_unless_the_job_lists_it_as_direct(
    tmp_path: Path, lane: str
) -> None:
    # Only OpenAI's own model families stay direct; a deployment name the job lists does too.
    (tmp_path / "routed").mkdir()
    (tmp_path / "direct").mkdir()
    routed = _gateway_control_environment(tmp_path / "routed", lane, "prod-gpt4o")
    assert routed[_GATEWAY_MARK] == "1"
    direct = _gateway_control_environment(
        tmp_path / "direct", lane, "prod-gpt4o", ["prod-gpt4o"]
    )
    assert _GATEWAY_MARK not in direct
    assert _TRACING_OFF not in direct


@pytest.mark.parametrize("lane", ["callback", "declared", "compose"])
@pytest.mark.parametrize("target_model", ["gpt-4o", "openai/gpt-4o", None])
def test_unrouted_target_model_leaves_the_agent_process_unmarked(
    tmp_path: Path, lane: str, target_model: str | None
) -> None:
    environment = _gateway_control_environment(tmp_path, lane, target_model)
    assert _GATEWAY_MARK not in environment
    assert _TRACING_OFF not in environment


def _compose_gateway_environment(
    tmp_path, monkeypatch, resolved, target_model, env_block, direct_model_names=None
):
    from fi.alk.harness.compose_integration import compile_bundle

    source = tmp_path / "source"
    source.mkdir(exist_ok=True)
    (source / "compose.yaml").write_text(
        "services:\n  chat:\n    image: example/chat:latest\n" + env_block
    )
    authoring = tmp_path / "authoring"
    authoring.mkdir(exist_ok=True)
    contract = {
        "modality": "chat",
        "runtime": {
            "execution": "compose",
            "compose_file": "compose.yaml",
            "service": "chat",
            "interface": {
                "kind": "http",
                "protocol": "json_template",
                "port": 8000,
                "path": "/chat",
            },
        },
    }
    job = _gateway_job(target_model, direct_model_names)
    monkeypatch.setenv("ALK_TRUSTED_COMPOSE_SOCKET", "/private/alk/docker.sock")
    compile_bundle(
        source=source,
        job=job,
        authoring=authoring,
        output=tmp_path / "bundle",
        contract=contract,
        include_scenarios=False,
    )
    return json.loads((tmp_path / "bundle" / "compose.json").read_text())["services"]["chat"]


@pytest.mark.parametrize(
    "env_block",
    [
        "",
        "    environment:\n      MODE: small\n",
        "    environment:\n      - MODE=small\n      - OPENAI_AGENTS_DISABLE_TRACING=0\n",
    ],
    ids=["none", "mapping", "list_with_customer_value"],
)
def test_routed_compose_control_service_has_agents_sdk_tracing_off(
    tmp_path, monkeypatch, resolved_compose_images, env_block
):
    service = _compose_gateway_environment(
        tmp_path, monkeypatch, resolved_compose_images,
        "vertex_ai/gemini-3.7-flash", env_block,
    )
    environment = service["environment"]
    if isinstance(environment, dict):
        assert environment[_TRACING_OFF] == "1"
        assert environment.get("MODE", "small") == "small"
    else:
        assert environment.count(f"{_TRACING_OFF}=1") == 1
        assert not any(item == f"{_TRACING_OFF}=0" for item in environment)
        assert "MODE=small" in environment or "MODE" not in env_block


def test_every_service_of_a_routed_compose_project_gets_the_tracing_switch(
    tmp_path, monkeypatch, resolved_compose_images
):
    # An Agents SDK agent can run in an additional service too; no kit hook runs in any of them.
    from fi.alk.harness.compose_integration import compile_bundle

    source = tmp_path / "source"
    source.mkdir()
    (source / "compose.yaml").write_text(
        "services:\n  chat:\n    image: example/chat:latest\n"
        "  worker:\n    image: example/worker:latest\n"
        "    environment:\n      - OPENAI_AGENTS_DISABLE_TRACING=0\n"
    )
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    contract = {
        "modality": "chat",
        "runtime": {
            "execution": "compose",
            "compose_file": "compose.yaml",
            "service": "chat",
            "additional_services": ["worker"],
            "interface": {"kind": "http", "protocol": "json_template", "port": 8000, "path": "/chat"},
        },
    }
    monkeypatch.setenv("ALK_TRUSTED_COMPOSE_SOCKET", "/private/alk/docker.sock")
    compile_bundle(
        source=source,
        job=_gateway_job("vertex_ai/gemini-3.7-flash"),
        authoring=authoring,
        output=tmp_path / "bundle",
        contract=contract,
        include_scenarios=False,
    )
    services = json.loads((tmp_path / "bundle" / "compose.json").read_text())["services"]
    for name in ("chat", "worker"):
        environment = services[name]["environment"]
        if isinstance(environment, dict):
            assert environment[_TRACING_OFF] == "1", name
        else:
            assert f"{_TRACING_OFF}=1" in environment and f"{_TRACING_OFF}=0" not in environment, name


def test_a_compose_project_on_a_listed_azure_deployment_name_is_left_alone(
    tmp_path, monkeypatch, resolved_compose_images
):
    (tmp_path / "routed").mkdir()
    (tmp_path / "direct").mkdir()
    routed = _compose_gateway_environment(
        tmp_path / "routed", monkeypatch, resolved_compose_images, "prod-gpt4o", ""
    )
    assert "environment" in routed
    direct = _compose_gateway_environment(
        tmp_path / "direct",
        monkeypatch,
        resolved_compose_images,
        "prod-gpt4o",
        "",
        ["prod-gpt4o"],
    )
    assert "environment" not in direct


@pytest.mark.parametrize("target_model", ["gpt-4o", "openai/gpt-4o", None])
def test_unrouted_compose_control_service_is_left_alone(
    tmp_path, monkeypatch, resolved_compose_images, target_model
):
    service = _compose_gateway_environment(
        tmp_path, monkeypatch, resolved_compose_images, target_model, ""
    )
    assert "environment" not in service


def test_the_tool_proxy_learns_the_declared_read_actions_and_a_plan_without_any_is_unchanged():
    from fi.alk.harness.bundle_author_v2 import _tool_proxy_process, declared_read_actions

    entries = [
        {"tool": "get_order", "endpoint": "/orders/get", "method": "POST", "effect": "read"},
        {"tool": "issue_refund", "endpoint": "/orders/refund", "method": "POST", "effect": "write"},
        {"tool": "lookup", "endpoint": "", "effect": "read"},
        {"tool": "list_refunds", "endpoint": "/refunds/list", "method": "POST"},
    ]
    assert declared_read_actions(entries) == ["POST orders.get"]
    assert _tool_proxy_process(["POST orders.get"]).environment["READ_ACTIONS"] == "POST orders.get"
    # The worker channels survive beside the read declarations.
    assert "WORKER_CHANNELS_FILE" in _tool_proxy_process(["POST orders.get"]).environment
    assert "READ_ACTIONS" not in _tool_proxy_process(declared_read_actions(entries[1:])).environment


def test_langgraph_dev_runs_without_its_file_watcher_and_other_commands_are_kept():
    from fi.alk.harness.framework_servers import server_command

    assert server_command(["langgraph", "dev", "--port", "8000"]) == ["langgraph", "dev", "--port", "8000", "--no-reload"]
    assert server_command([".venv/bin/langgraph", "dev", "--no-reload"]) == [".venv/bin/langgraph", "dev", "--no-reload"]
    assert server_command(["python", "agent.py"]) == ["python", "agent.py"]


_LANGGRAPHJS_DEV = [
    ["langgraphjs", "dev"],
    ["npx", "@langchain/langgraph-cli", "dev"],
    ["npx", "-y", "@langchain/langgraph-cli@1.9.0", "dev", "--no-browser"],
    ["pnpm", "exec", "langgraphjs", "dev"],
    ["pnpm", "dlx", "@langchain/langgraph-cli", "dev"],
    ["yarn", "langgraphjs", "dev"],
    ["./node_modules/.bin/langgraphjs", "dev", "--port", "3000"],
]


@pytest.mark.parametrize("command", _LANGGRAPHJS_DEV)
def test_a_langgraphjs_dev_server_is_a_langgraph_server_without_watcher(
    command, tmp_path: Path
):
    from fi.alk.harness.framework_servers import (
        _is_langgraph_server_command,
        server_command,
        server_start_seconds,
        serves_port_option,
    )

    assert _is_langgraph_server_command(command)
    assert serves_port_option(tmp_path, {"command": command})
    assert server_start_seconds(command, 180) == 600
    assert server_command(command) == [*command, "--no-reload"]
    assert server_command([*command, "--no-reload"]) == [*command, "--no-reload"]


def test_only_a_langgraph_cli_dev_is_a_langgraph_server():
    from fi.alk.harness.framework_servers import _is_langgraph_server_command

    for command in (
        ["langgraphjs", "up"],
        ["npx", "@langchain/langgraph-cli", "build"],
        ["npx", "@langchain/langgraph-cli-extra", "dev"],
        ["npm", "run", "dev"],
    ):
        assert not _is_langgraph_server_command(command)


def test_langgraphjs_dev_is_served_through_its_threads_and_runs_api(tmp_path: Path) -> None:
    from fi.alk.harness.framework_servers import server_runtime

    _node_package(tmp_path)
    (tmp_path / "src" / "react_agent").mkdir(parents=True)
    (tmp_path / "src" / "react_agent" / "graph.ts").write_text("export const graph = {};\n")
    (tmp_path / "langgraph.json").write_text(
        json.dumps(
            {"node_version": "20", "graphs": {"agent": "./src/react_agent/graph.ts:graph"}}
        ),
        encoding="utf-8",
    )
    command = ["node", "node_modules/.bin/langgraphjs", "dev", "--no-browser"]
    runtime = server_runtime(
        tmp_path,
        {"language": "node", "execution": "native", "workdir": ".", "command": command},
    )

    assert runtime is not None
    assert runtime["command"] == [*command, "--port", "2024"]
    interface = runtime["interface"]
    assert interface["path"] == "/threads/{{langgraph_thread_id}}/runs/wait"
    assert interface["health_path"] == "/ok"
    assert interface["request_template"]["assistant_id"] == "agent"

    plan = resolve_environment_plan(
        tmp_path,
        _job(connector="auto"),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime=runtime,
    )
    agent = next(process for process in plan.processes if process.name == "agent")
    launched = " ".join(agent.run_command)
    assert plan.packaging == "generated_node"
    assert "node_modules/.bin/langgraphjs dev" in launched
    assert "--no-reload" in launched
    assert agent.fixed_port_consumable is True


def test_a_langgraph_dependency_outside_the_source_is_never_its_project(tmp_path: Path) -> None:
    from fi.alk.harness.framework_servers import _dependency_project

    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "pyproject.toml").write_text("[project]\nname='x'\nversion='1'\n", encoding="utf-8")
    source = tmp_path / "repo" / "app"
    source.mkdir(parents=True)
    inside = source / "graphs"
    inside.mkdir()
    (inside / "pyproject.toml").write_text("[project]\nname='g'\nversion='1'\n", encoding="utf-8")
    config = source / "langgraph.json"
    config.write_text(json.dumps({"dependencies": ["../../elsewhere", "./graphs"], "graphs": {"a": "./a.py:g"}}))

    assert _dependency_project(config, source) == inside.resolve()
    config.write_text(json.dumps({"dependencies": ["../../elsewhere"], "graphs": {"a": "./a.py:g"}}))
    assert _dependency_project(config, source) is None


@pytest.mark.parametrize("make", ["tool_proxy", "world_door", "mcp_toolbox"])
def test_each_door_process_runs_as_the_door_with_the_door_s_database_role(make):
    from fi.alk.harness import bundle_author_v2 as author

    process = {
        "tool_proxy": lambda: author._tool_proxy_process(),
        "world_door": lambda: author._world_door_process([]),
        "mcp_toolbox": lambda: author._mcp_toolbox_process(),
    }[make]()
    assert process.user is ProcessUser.SVC_DOOR
    assert process.environment["DATABASE_URL"] == "{{WORLD_DOOR_DATABASE_URL}}"
    # The world's own role reaches the door only to write the world's rows, never the call log.
    assert process.environment["WORLD_RECORDS_DATABASE_URL"] == "{{WORLD_DATABASE_URL}}"
    assert json.dumps({k: v for k, v in process.environment.items() if k != "WORLD_RECORDS_DATABASE_URL"}).count(
        "{{WORLD_DATABASE_URL}}"
    ) == 0


def test_a_leftover_file_that_does_not_parse_does_not_make_the_callback_ambiguous(tmp_path):
    # The line search for a file that doesn't parse is a fallback, used only when no file that
    # parses defines the callback.
    from fi.alk.harness.bundle_author_v2 import _discover_callback_entrypoint

    (tmp_path / "agent.py").write_text(
        "async def agent_callback(message):\n    return message\n", encoding="utf-8"
    )
    (tmp_path / "old_agent.py").write_text(
        "def agent_callback(m):\n    print 'old'\n", encoding="utf-8"
    )

    assert _discover_callback_entrypoint(tmp_path) == "agent:agent_callback"


_PYTHON_2_CALLBACK = "def agent_callback(m):\n    print 'old'\n"
# A broken file whose docstring shows a callback at the start of a line.
_DOCSTRING_CALLBACK = '"""Usage:\n\ndef agent_callback(message):\n    ...\n"""\nprint "old"\n'


@pytest.mark.parametrize(
    "leftovers",
    [
        {"old_agent": _PYTHON_2_CALLBACK},
        {"old_agent": _PYTHON_2_CALLBACK, "older_agent": _PYTHON_2_CALLBACK},
        {"notes": _DOCSTRING_CALLBACK},
    ],
    ids=["one_leftover", "two_leftovers", "docstring"],
)
def test_a_leftover_that_does_not_parse_never_becomes_the_callback(tmp_path, leftovers):
    # An agent that defines no callback of its own (a graph or an HTTP service) beside files
    # that parse on no Python and show one: they are no callback.
    from fi.alk.harness.bundle_author_v2 import _discover_callback_entrypoint

    (tmp_path / "graph.py").write_text(
        "from langgraph.graph import StateGraph\ngraph = StateGraph(dict).compile()\n",
        encoding="utf-8",
    )
    for name, text in leftovers.items():
        (tmp_path / f"{name}.py").write_text(text, encoding="utf-8")

    assert _discover_callback_entrypoint(tmp_path) is None


def test_subfolder_node_runs_from_subfolder(tmp_path):
    source = _repo(
        tmp_path,
        {
            "pyproject.toml": _PROJECT,
            "agents/a/server.js": _NODE_CHAT_SERVER,
        },
    )
    _node_package(source / "agents/a")
    runtime = {
        "language": "node",
        "execution": "native",
        "command": ["node", "server.js"],
        "interface": _NODE_JSON_INTERFACE,
    }

    agent = _agent_of(_plan_for(source, "agents/a", runtime, kind="http"))

    assert agent.working_directory == "agents/a"
    assert agent.run_command == ["node", "server.js"]
    assert agent.build_commands[-1] == _NPM_INSTALL_ARGV


def test_compose_node_sidecar_installs_in_its_build_context(tmp_path):
    source = _repo(
        tmp_path,
        {
            "agent.py": "print('agent')\n",
            "requirements.txt": "\n",
            "tools/api/server.js": _NODE_CHAT_SERVER,
            "compose.yml": (
                "services:\n"
                "  tools-api:\n"
                "    build: ./tools/api\n"
                "    command: [node, server.js]\n"
                "  agent:\n"
                "    build: .\n"
                "    depends_on: [tools-api]\n"
            ),
        },
    )
    _node_package(source / "tools/api")

    plan = resolve_environment_plan(source, _job(connector="auto"))

    tools = next(process for process in plan.processes if process.name == "tools-api")
    assert tools.working_directory == "tools/api"
    assert tools.run_command == ["node", "server.js"]
    assert tools.build_commands[-1] == _NPM_INSTALL_ARGV


def test_subfolder_node_from_its_dockerfile_cmd_starts_in_its_folder(tmp_path):
    """With no declared language or command, the Dockerfile CMD makes it Node, run from its own folder."""
    source = _repo(
        tmp_path,
        {
            "agents/a/server.js": _NODE_CHAT_SERVER,
            "agents/a/Dockerfile": 'FROM node:22\nCMD ["node", "server.js"]\n',
        },
    )
    _node_package(source / "agents/a")
    runtime = {"interface": _NODE_JSON_INTERFACE}

    agent = _agent_of(_plan_for(source, "agents/a", runtime, kind="http"))

    assert agent.working_directory == "agents/a"
    assert agent.run_command == ["node", "server.js"]
    assert agent.build_commands[-1] == _NPM_INSTALL_ARGV


def test_node_reads_the_dockerfile_in_its_workdir(tmp_path):
    """With no subfolder, the launch folder is runtime.workdir, so its Dockerfile CMD is the one read."""
    source = _repo(
        tmp_path,
        {
            "agent/server.js": _NODE_CHAT_SERVER,
            "agent/Dockerfile": 'FROM node:22\nCMD ["node", "server.js"]\n',
        },
    )
    _node_package(source / "agent")

    plan = resolve_environment_plan(
        source,
        _job(connector="auto"),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime={"workdir": "agent", "interface": _NODE_JSON_INTERFACE},
    )

    agent = _agent_of(plan)
    assert plan.packaging == "generated_node"
    assert agent.working_directory == "agent"
    assert agent.run_command == ["node", "server.js"]


def _with_entry(job: HarnessJob, entry: str | None) -> HarnessJob:
    return job.model_copy(
        update={"source": job.source.model_copy(update={"entry": entry})}
    )


@pytest.mark.parametrize(
    ("entry", "started"),
    [
        ("agent/main.js", "main.js"),
        ("agent/server.js", "server.js"),
        ("agent/main.ts", "server.js"),
        ("other/main.js", "server.js"),
        (None, "server.js"),
    ],
    ids=[
        "another-file",
        "the-same-file",
        "another-language",
        "outside-the-workdir",
        "none",
    ],
)
def test_the_jobs_entry_is_started_in_place_of_the_dockerfile_cmds_file(
    tmp_path, entry, started
):
    source = _repo(
        tmp_path,
        {
            "agent/server.js": _NODE_CHAT_SERVER,
            "agent/main.js": _NODE_CHAT_SERVER,
            "agent/main.ts": "export {};\n",
            "other/main.js": _NODE_CHAT_SERVER,
            "agent/Dockerfile": 'FROM node:22\nCMD ["node", "server.js"]\n',
        },
    )
    _node_package(source / "agent")

    plan = resolve_environment_plan(
        source,
        _with_entry(_job(connector="auto"), entry),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime={"workdir": "agent", "interface": _NODE_JSON_INTERFACE},
    )

    assert _agent_of(plan).run_command == ["node", started]


@pytest.mark.parametrize(
    ("entry", "started"),
    [("main.py", "main.py"), ("app.py", "app.py"), ("notes.md", "app.py")],
)
def test_a_python_dockerfile_cmd_starts_the_jobs_entry_with_its_launcher(
    tmp_path, entry, started
):
    source = _repo(
        tmp_path,
        {
            "app.py": "print('app')\n",
            "main.py": "print('main')\n",
            "notes.md": "notes\n",
            "requirements.txt": "fastapi\n",
            "Dockerfile": 'FROM python:3.12\nCMD ["python", "app.py", "--port", "8080"]\n',
        },
    )

    assert dockerfile_run(source, entry=source / entry) == [
        ".venv/bin/python",
        started,
        "--port",
        "8080",
    ]


@pytest.mark.parametrize(
    ("files", "started"),
    [({}, "worker.py"), ({"agent.py": "print('agent')\n"}, "agent.py")],
    ids=["no-agent-py", "agent-py-kept"],
)
def test_a_python_plan_with_no_command_starts_the_jobs_entry(tmp_path, files, started):
    source = _repo(
        tmp_path,
        {
            "requirements.txt": "livekit-agents\n",
            "worker.py": "print('worker')\n",
            "helper.py": "print('helper')\n",
            **files,
        },
    )

    plan = resolve_environment_plan(
        source,
        _with_entry(_job(connector="livekit"), "worker.py"),
        contract_modality="voice",
    )

    assert _agent_of(plan).run_command[-1] == started


def test_a_python_plan_with_no_agent_py_and_no_entry_still_refuses(tmp_path):
    source = _repo(
        tmp_path,
        {
            "requirements.txt": "livekit-agents\n",
            "worker.py": "print('worker')\n",
            "helper.py": "print('helper')\n",
        },
    )

    with pytest.raises(BundleAuthorError, match="component_ambiguous"):
        resolve_environment_plan(
            source, _job(connector="livekit"), contract_modality="voice"
        )


def _plan_with_workdir(source: Path, runtime: dict):
    return resolve_environment_plan(
        source,
        _job(connector="auto"),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime=runtime,
    )


@pytest.mark.parametrize("language", ["", "python"])
@pytest.mark.parametrize(
    "workdir_dockerfile",
    [None, 'FROM python:3.12\nCMD ["python", "app_server.py"]\n', "FROM python:3.12\nCMD python x.py\n"],
    ids=["root-only", "both", "shell-form-workdir"],
)
def test_python_with_a_workdir_reads_the_root_dockerfile(tmp_path, language, workdir_dockerfile):
    """Only Node launches from runtime.workdir: Python reads the root CMD and launches it for the root project."""
    files = {
        "Dockerfile": 'FROM python:3.12\nCMD ["python", "root_server.py"]\n',
        "app/root_server.py": "app = object()\n",
        "app/app_server.py": "app = object()\n",
        "app/requirements.txt": "flask\n",
    }
    if workdir_dockerfile:
        files["app/Dockerfile"] = workdir_dockerfile
    runtime = {"workdir": "app", "interface": {"kind": "http", "port": 8080}}
    if language:
        runtime["language"] = language

    plan = _plan_with_workdir(_repo(tmp_path, files), runtime)

    agent = _agent_of(plan)
    assert plan.packaging == "dockerfile"
    assert agent.working_directory == "app"
    assert agent.run_command == ["uv", "run", "--no-sync", "python", "root_server.py"]


def test_an_undeclared_python_cmd_in_the_workdir_is_not_read(tmp_path):
    """With no language, a workdir Dockerfile counts only when its CMD is ``node``."""
    source = _repo(
        tmp_path,
        {
            "app/server.py": "app = object()\n",
            "app/Dockerfile": 'FROM python:3.12\nCMD ["python", "server.py"]\n',
        },
    )

    with pytest.raises(BundleAuthorError, match="runtime_http_command_missing"):
        _plan_with_workdir(source, {"workdir": "app", "interface": {"kind": "http", "port": 8080}})


@pytest.mark.parametrize(
    "workdir_dockerfile",
    [None, 'FROM oven/bun:1\nCMD ["bun", "run", "chat.ts"]\n'],
    ids=["root-only", "both"],
)
def test_bun_with_a_workdir_reads_the_root_dockerfile(tmp_path, workdir_dockerfile):
    """Bun is unchanged by the Node lane: its CMD comes from the root Dockerfile."""
    server = "Bun.serve({fetch: () => new Response('ok')})"
    files = {
        "package.json": json.dumps({"name": "workspace-bot", "packageManager": "bun@1.3.14"}),
        "bun.lock": '{"lockfileVersion": 1}',
        "Dockerfile": 'FROM oven/bun:1\nCMD ["bun", "run", "server.ts"]\n',
        "chat/package.json": '{"name":"chat"}',
        "chat/server.ts": server,
        "chat/chat.ts": server,
    }
    if workdir_dockerfile:
        files["chat/Dockerfile"] = workdir_dockerfile
    runtime = {
        "language": "bun",
        "version": "1.3.14",
        "workdir": "chat",
        "interface": {"kind": "http", "port": 8001},
    }

    plan = _plan_with_workdir(_repo(tmp_path, files), runtime)

    agent = _agent_of(plan)
    assert plan.packaging == "dockerfile"
    assert agent.working_directory == "."
    assert agent.run_command == [*_STARTED, "chat", "bun", "run", "server.ts"]


def test_a_python_callback_example_does_not_displace_the_declared_node_server(tmp_path):
    """A Python example that exports ``agent_callback`` is not this Node agent's entry point."""
    source = _repo(
        tmp_path,
        {
            "server.js": _NODE_CHAT_SERVER,
            "examples/python_client.py": "def agent_callback(message):\n    return message\n",
        },
    )
    _node_package(source)

    plan = resolve_environment_plan(
        source,
        _job(connector="auto"),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime={
            "language": "node",
            "command": ["node", "server.js"],
            "interface": _NODE_JSON_INTERFACE,
        },
    )

    assert plan.packaging == "generated_node"
    assert _agent_of(plan).run_command == ["node", "server.js"]


def test_node_workdir_under_a_python_root_starts_in_its_workdir(tmp_path):
    """A Python marker above a Node workdir must not move the Node process to the Python root."""
    source = _repo(
        tmp_path,
        {
            "pyproject.toml": _PROJECT,
            "apps/chat/server.js": _NODE_CHAT_SERVER,
        },
    )
    _node_package(source / "apps/chat")

    plan = resolve_environment_plan(
        source,
        _job(connector="auto"),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime={
            "language": "node",
            "execution": "native",
            "workdir": "apps/chat",
            "command": ["node", "server.js"],
            "interface": _NODE_JSON_INTERFACE,
        },
    )

    agent = _agent_of(plan)
    assert agent.working_directory == "apps/chat"
    assert agent.run_command == ["node", "server.js"]


def test_compose_node_control_service_requires_an_http_interface(tmp_path):
    source = _repo(
        tmp_path,
        {
            "agent/server.js": _NODE_CHAT_SERVER,
            "compose.yml": (
                "services:\n"
                "  agent:\n"
                "    build: ./agent\n"
                "    command: [node, server.js]\n"
            ),
        },
    )
    _node_package(source / "agent")
    runtime = {
        "language": "node",
        "execution": "compose",
        "compose_file": "compose.yml",
        "service": "agent",
        "command": [],
    }

    with pytest.raises(BundleAuthorError, match="runtime_node_http_interface_required"):
        resolve_environment_plan(
            source,
            _job(connector="auto"),
            contract_modality="chat",
            contract_interface_kind="websocket",
            contract_runtime={
                **runtime,
                "interface": {"kind": "websocket", "protocol": "fi.alk"},
            },
        )
    plan = resolve_environment_plan(
        source,
        _job(connector="auto"),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime={**runtime, "interface": _NODE_JSON_INTERFACE},
    )
    assert _agent_of(plan).run_command == ["node", "server.js"]


@pytest.mark.parametrize("declared", [True, False])
def test_compose_bun_control_service_admission_is_unchanged(tmp_path, declared):
    """The Node HTTP guard is Node's alone: a Compose Bun service with no interface plans as before."""
    source = _repo(
        tmp_path,
        {
            "agent/package.json": '{"name":"agent","packageManager":"bun@1.3.14"}',
            "agent/bun.lock": '{"lockfileVersion": 1}',
            "agent/server.ts": "Bun.serve({fetch: () => new Response('ok')})",
            "compose.yml": (
                "services:\n"
                "  agent:\n"
                "    build: ./agent\n"
                "    command: [bun, run, server.ts]\n"
            ),
        },
    )
    runtime = (
        {
            "language": "bun",
            "version": "1.3.14",
            "execution": "compose",
            "compose_file": "compose.yml",
            "service": "agent",
            "command": [],
        }
        if declared
        else None
    )

    plan = resolve_environment_plan(
        source, _job(connector="auto"), contract_modality="chat", contract_runtime=runtime
    )

    agent = _agent_of(plan)
    assert ["bun", "install", "--frozen-lockfile"] in agent.build_commands
    assert agent.working_directory == "agent"


def test_compose_node_control_service_starts_in_runtime_workdir(tmp_path):
    """A Compose build context at the repository root still launches the Node package at runtime.workdir."""
    source = _repo(
        tmp_path,
        {
            "server.js": "throw new Error('root marker must not start');\n",
            "agent/server.js": _NODE_CHAT_SERVER,
            "compose.yml": (
                "services:\n"
                "  agent:\n"
                "    build: .\n"
                "    command: [node, server.js]\n"
            ),
        },
    )
    _node_package(source)
    _node_package(source / "agent")

    plan = resolve_environment_plan(
        source,
        _job(connector="auto"),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime={
            "language": "node",
            "execution": "compose",
            "compose_file": "compose.yml",
            "service": "agent",
            "workdir": "agent",
            "command": ["node", "server.js"],
            "interface": _NODE_JSON_INTERFACE,
        },
    )

    agent = _agent_of(plan)
    assert agent.working_directory == "agent"
    assert agent.run_command == ["node", "server.js"]


def test_compose_node_control_service_gets_no_python_tracer(tmp_path):
    """Only the Compose command makes this agent Node, so no runtime field can switch the Python tracer off."""
    source = _repo(
        tmp_path,
        {
            "agent/server.js": _NODE_CHAT_SERVER,
            "compose.yml": (
                "services:\n"
                "  agent:\n"
                "    build: ./agent\n"
                "    command: [node, server.js]\n"
            ),
        },
    )
    _node_package(source / "agent")

    plan = resolve_environment_plan(
        source,
        _job(connector="auto"),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime={
            "execution": "compose",
            "compose_file": "compose.yml",
            "service": "agent",
            "interface": _NODE_JSON_INTERFACE,
        },
    )

    agent = _agent_of(plan)
    assert agent.build_commands[-1] == _NPM_INSTALL_ARGV
    assert agent.environment["HARNESS_TOOL_TRACE"] == "{{WORLD_DIR}}/agent-tool-calls.jsonl"
    assert agent.environment["ALK_NODE_TOOL_TRACE"] == "1"
    assert "ALK_OBSERVE_FRAMEWORKS" not in agent.environment
    assert "ALK_TOOL_TRACE_BINDINGS" not in agent.environment


@pytest.mark.parametrize(
    ("unlocked", "excluded"),
    [
        (False, "package-lock.json"),
        (False, "package.json"),
        (False, "*.json"),
        (False, "*-lock.json"),
        (True, "package.json"),
        (True, "*.json"),
    ],
)
def test_native_node_bundle_refuses_to_exclude_its_admitted_lockfile(
    tmp_path, unlocked, excluded
):
    """Admission checked the manifest/lockfile, so the sealed context must carry it to npm."""
    source = tmp_path / "source"
    source.mkdir()
    _node_package(source)
    if unlocked:
        (source / "package-lock.json").unlink()
    (source / "server.js").write_text(_NODE_CHAT_SERVER)
    authoring = _authoring(tmp_path)
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "modality": "chat",
                "runtime": {
                    "language": "node",
                    "execution": "native",
                    "command": ["node", "server.js"],
                    "interface": _NODE_JSON_INTERFACE,
                    "context_excludes": [excluded],
                },
                "data_store": {"kind": "none"},
                "tools": [{"name": "lookup_order", "args": ["order_id"]}],
            }
        )
    )
    with pytest.raises(Exception, match="generated_runtime_context_exclude_required"):
        author_bundle_v2(
            source=source,
            authoring=authoring,
            job=_job(connector="auto"),
            output=tmp_path / "bundle",
        )


@pytest.mark.parametrize("lane", ["python", "bun"])
def test_an_unused_javascript_lockfile_can_still_be_excluded(tmp_path, lane):
    """Only the lockfile the selected installer reads is required; a stray one stays excludable."""
    source = tmp_path / "source"
    source.mkdir()
    (source / "package-lock.json").write_text('{"lockfileVersion": 3}')
    if lane == "python":
        (source / "agent.py").write_text("print('agent')\n")
        (source / "requirements.txt").write_text("\n")
        runtime = {"execution": "native", "command": ["python", "agent.py"]}
    else:
        (source / "package.json").write_text('{"name":"chat","packageManager":"bun@1.3.14"}')
        (source / "bun.lock").write_text('{"lockfileVersion": 1}')
        (source / "server.ts").write_text("Bun.serve({fetch: () => new Response('ok')})")
        runtime = {
            "language": "bun",
            "version": "1.3.14",
            "execution": "native",
            "command": ["bun", "run", "server.ts"],
        }
    authoring = _authoring(tmp_path)
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "modality": "chat",
                "runtime": {
                    **runtime,
                    "interface": {"kind": "http", "port": 8080, "path": "/chat"},
                    "context_excludes": ["package-lock.json"],
                },
                "data_store": {"kind": "none"},
                "tools": [{"name": "lookup_order", "args": ["order_id"]}],
            }
        )
    )
    output = tmp_path / "bundle"
    manifest = author_bundle_v2(
        source=source, authoring=authoring, job=_job(connector="auto"), output=output
    )
    agent = next(p for p in manifest.processes if p.name == manifest.runtime.control_service)
    assert not (output / agent.working_directory / "package-lock.json").exists()


def test_a_root_bun_cmd_still_wins_over_a_workdir_node_cmd(tmp_path):
    """With no language, the root Dockerfile is read first, as on dev; a workdir ``node`` CMD only fills a gap."""
    server = "Bun.serve({fetch: () => new Response('ok')})"
    source = _repo(
        tmp_path,
        {
            "Dockerfile": 'FROM oven/bun:1\nCMD ["bun", "run", "server.ts"]\n',
            "chat/package.json": json.dumps({"name": "chat", "packageManager": "bun@1.3.14"}),
            "chat/bun.lock": '{"lockfileVersion": 1}',
            "chat/server.ts": server,
            "chat/Dockerfile": 'FROM node:22\nCMD ["node", "server.js"]\n',
        },
    )

    plan = _plan_with_workdir(
        source, {"workdir": "chat", "interface": {"kind": "http", "port": 8001}}
    )

    agent = _agent_of(plan)
    assert agent.working_directory == "chat"
    assert agent.run_command == ["bun", "run", "server.ts"]
    assert agent.build_commands[-1] == ["bun", "install", "--frozen-lockfile"]


def test_a_node_bundle_refuses_to_exclude_its_dockerfile_entry_script(tmp_path):
    """A start script read from the Dockerfile CMD is as required in the sealed context as a declared one."""
    source = _repo(
        tmp_path,
        {
            "dist/server.js": _NODE_CHAT_SERVER,
            "Dockerfile": 'FROM node:22\nCMD ["node", "dist/server.js"]\n',
        },
    )
    _node_package(source)
    authoring = _authoring(tmp_path)
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "modality": "chat",
                "runtime": {
                    "language": "node",
                    "interface": _NODE_JSON_INTERFACE,
                    "context_excludes": ["dist"],
                },
                "data_store": {"kind": "none"},
                "tools": [{"name": "lookup_order", "args": ["order_id"]}],
            }
        )
    )

    with pytest.raises(Exception, match="generated_runtime_context_exclude_required"):
        author_bundle_v2(
            source=source,
            authoring=authoring,
            job=_job(connector="auto"),
            output=tmp_path / "bundle",
        )


def _compose_node_plan(source: Path, runtime: dict, subfolder: str | None = None):
    return resolve_environment_plan(
        source,
        _github_job(subfolder) if subfolder else _job(connector="auto"),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime={"execution": "compose", "interface": _NODE_JSON_INTERFACE, **runtime},
    )


def test_a_compose_node_control_keeps_its_build_context_under_the_default_workdir(tmp_path):
    """With a source subfolder, runtime.workdir defaults to that folder; the Compose build context still wins."""
    source = _repo(
        tmp_path,
        {
            "agents/a/server/server.js": _NODE_CHAT_SERVER,
            "agents/a/compose.yml": (
                "services:\n  agent:\n    build: ./server\n    command: [node, server.js]\n"
            ),
        },
    )
    _node_package(source / "agents/a/server")

    plan = _compose_node_plan(
        source,
        {"language": "node", "compose_file": "agents/a/compose.yml", "service": "agent"},
        subfolder="agents/a",
    )

    agent = _agent_of(plan)
    assert agent.working_directory == "agents/a/server"
    assert agent.run_command == ["node", "server.js"]


def test_a_compose_node_control_never_starts_outside_its_build_context(tmp_path):
    """A runtime.workdir outside the service's build context is not where it starts; the context is, as on dev."""
    source = _repo(
        tmp_path,
        {
            "agent/server.js": _NODE_CHAT_SERVER,
            "other/server.js": "throw new Error('outside the build context');\n",
            "compose.yml": "services:\n  agent:\n    build: ./agent\n    command: [node, server.js]\n",
        },
    )
    _node_package(source / "agent")
    _node_package(source / "other")

    plan = _compose_node_plan(
        source,
        {"language": "node", "compose_file": "compose.yml", "service": "agent", "workdir": "other"},
    )

    assert _agent_of(plan).working_directory == "agent"


def test_an_inferred_compose_node_control_starts_in_runtime_workdir(tmp_path):
    """No control service is declared, so the command alone makes it Node; runtime.workdir still applies."""
    source = _repo(
        tmp_path,
        {
            "agent/server.js": _NODE_CHAT_SERVER,
            "compose.yml": "services:\n  agent:\n    build: .\n    command: [node, server.js]\n",
        },
    )
    _node_package(source / "agent")

    # Auto selection finds the Compose file and names no control service.
    plan = _plan_with_workdir(source, {"workdir": "agent", "interface": _NODE_JSON_INTERFACE})

    agent = _agent_of(plan)
    assert agent.working_directory == "agent"
    assert agent.build_commands[-1] == _NPM_INSTALL_ARGV


def _node_tool_wiring(process, plan_processes) -> dict[str, object]:
    return {
        "python_trace": sorted(
            key
            for key in process.environment
            if key in {"ALK_OBSERVE_FRAMEWORKS", "ALK_TOOL_TRACE_BINDINGS"}
        ),
        "node_trace": sorted(
            key
            for key in process.environment
            if key in {"HARNESS_TOOL_TRACE", "ALK_NODE_TOOL_TRACE"}
        ),
        "door": "ALK_WORLD_DOOR_URL" in process.environment
        or any(p.name == "world-door" for p in plan_processes),
    }


@pytest.mark.parametrize("language", ["", "node"])
def test_a_node_control_gets_no_python_tool_wiring_at_seal_or_reseal(tmp_path, language):
    """Python import bindings (the Python tracer, the in-process door) never reach a Node process,
    while Node's own in-process tool trace preload stays wired across seal and reseal."""
    source = tmp_path / "source"
    source.mkdir()
    _node_package(source)
    (source / "server.js").write_text(_NODE_CHAT_SERVER)
    authoring = _authoring(tmp_path)
    runtime = {
        "execution": "native",
        "command": ["node", "server.js"],
        "interface": _NODE_JSON_INTERFACE,
    }
    if language:
        runtime["language"] = language
    contract = {
        "modality": "chat",
        "runtime": runtime,
        "data_store": {"kind": "none"},
        "tools": [{"name": "lookup_order", "args": ["order_id"]}],
        "tool_entrypoints": [
            {"tool": "lookup_order", "mode": "import", "module": "tools", "callable": "lookup_order"}
        ],
    }
    contract_path = authoring / "contract.json"
    contract_path.write_text(json.dumps(contract))
    bundle = authoring / "environment-bundle"

    sealed = author_bundle_v2(
        source=source, authoring=authoring, job=_job(connector="auto"), output=bundle
    )
    control = next(p for p in sealed.processes if p.name == sealed.runtime.control_service)
    assert _node_tool_wiring(control, sealed.processes) == {
        "python_trace": [],
        "node_trace": ["ALK_NODE_TOOL_TRACE", "HARNESS_TOOL_TRACE"],
        "door": False,
    }

    contract["tools"].append({"name": "cancel_order", "args": ["order_id"]})
    contract["tool_entrypoints"].append(
        {"tool": "cancel_order", "mode": "import", "module": "tools", "callable": "cancel_order"}
    )
    contract_path.write_text(json.dumps(contract))
    reseal_scenarios(authoring)

    resealed = load_bundle_v2(bundle)
    control = next(
        p for p in resealed.processes if p.name == resealed.runtime.control_service
    )
    assert _node_tool_wiring(control, resealed.processes) == {
        "python_trace": [],
        "node_trace": ["ALK_NODE_TOOL_TRACE", "HARNESS_TOOL_TRACE"],
        "door": False,
    }


@pytest.mark.parametrize(
    "command",
    [
        ["node", "../server.js"],
        ["node", "--require", "../setup.js", "server.js"],
        ["node", "--require=../setup.js", "server.js"],
        ["node", "--import=../setup.js", "server.js"],
    ],
)
def test_a_node_entrypoint_outside_runtime_workdir_is_refused_at_admission(tmp_path, command):
    """v1 seals one npm package, at runtime.workdir: a file the command names outside it would be left out."""
    source = _repo(
        tmp_path,
        {
            "server.js": _NODE_CHAT_SERVER,
            "setup.js": "module.exports = {};\n",
            "agent/server.js": _NODE_CHAT_SERVER,
        },
    )
    _node_package(source / "agent")
    authoring = _authoring(tmp_path)
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "modality": "chat",
                "runtime": {
                    "language": "node",
                    "execution": "native",
                    "workdir": "agent",
                    "command": command,
                    "interface": _NODE_JSON_INTERFACE,
                },
                "data_store": {"kind": "none"},
                "tools": [{"name": "lookup_order", "args": ["order_id"]}],
            }
        )
    )

    with pytest.raises(BundleAuthorError, match="runtime_node_entrypoint_outside_workdir") as refused:
        author_bundle_v2(
            source=source,
            authoring=authoring,
            job=_job(connector="auto"),
            output=tmp_path / "bundle",
        )
    # The diagnostic names the operand by position and role, never by its submitted value.
    assert "../" not in str(refused.value)
    assert not (tmp_path / "bundle").exists()


def _seal_node(tmp_path, files: dict[str, str], command: list[str], excludes=(), runtime=None, **manifest):
    source = _repo(tmp_path, {"server.js": _NODE_CHAT_SERVER, **files})
    _node_package(source, **manifest)
    authoring = _authoring(tmp_path)
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "modality": "chat",
                "runtime": {
                    "language": "node",
                    "execution": "native",
                    "command": command,
                    "interface": _NODE_JSON_INTERFACE,
                    "context_excludes": list(excludes),
                    **(runtime or {}),
                },
                "data_store": {"kind": "none"},
                "tools": [{"name": "lookup_order", "args": ["order_id"]}],
            }
        )
    )
    return author_bundle_v2(
        source=source, authoring=authoring, job=_job(connector="auto"), output=tmp_path / "bundle"
    )


@pytest.mark.parametrize(
    "command",
    [
        ["node", "server.js", "--route=/chat"],
        ["node", "server.js", "/chat"],
        ["node", "server.js", "--require=../not-a-preload.js"],
        ["node", "--title", "/chat", "server.js"],
        ["node", "--require", "dotenv/config", "server.js"],
    ],
)
def test_a_node_command_keeps_its_application_argv_through_seal_and_reload(tmp_path, command):
    """Arguments after the script belong to the agent, and a bare preload is an installed package: neither is a file."""
    sealed = _seal_node(tmp_path, {}, command)
    control = next(p for p in sealed.processes if p.name == sealed.runtime.control_service)
    assert control.run_command == command
    reloaded = load_bundle_v2(tmp_path / "bundle")
    control = next(p for p in reloaded.processes if p.name == reloaded.runtime.control_service)
    assert control.run_command == command


_NODE_PRELOAD = "require('./lib/hook.cjs');\n"


@pytest.mark.parametrize(
    "command",
    [
        ["node", "--require", "./boot.cjs", "--import=./lib/hook.cjs", "."],
        ["node", "--require=./boot.cjs", "--import", "./lib/hook.cjs", "dist/chat"],
    ],
)
def test_a_sealed_node_bundle_carries_its_entry_script_and_every_preload(tmp_path, command):
    files = {"boot.cjs": _NODE_PRELOAD, "lib/hook.cjs": "\n", "dist/chat.js": _NODE_CHAT_SERVER}
    sealed = _seal_node(tmp_path, files, command, main="dist/chat.js")
    control = next(p for p in sealed.processes if p.name == sealed.runtime.control_service)
    context = tmp_path / "bundle" / control.working_directory
    assert control.run_command == command
    for name, text in files.items():
        assert (context / name).read_text() == text
    load_bundle_v2(tmp_path / "bundle")


@pytest.mark.parametrize(
    ("command", "excluded"),
    [
        (["node", "--require=./boot.cjs", "server.js"], "boot.cjs"),
        (["node", "--import=./lib/hook.cjs", "server.js"], "lib"),
        (["node", "."], "dist/chat.js"),
        (["node", "dist"], "dist/*.js"),
        (["node", "dist/chat"], "dist/chat.js"),
        (["node", "--require", "./boot", "server.js"], "boot.js"),
    ],
)
def test_a_node_bundle_refuses_to_exclude_a_resolved_entry_or_preload(tmp_path, command, excluded):
    """Node resolves `.`, a folder, a bare name and a joined preload to files; the bundle must keep each one."""
    files = {
        "boot.cjs": _NODE_PRELOAD,
        "boot.js": _NODE_PRELOAD,
        "lib/hook.cjs": "\n",
        "dist/chat.js": _NODE_CHAT_SERVER,
        "dist/package.json": json.dumps({"main": "chat.js"}),
    }
    with pytest.raises(Exception, match="generated_runtime_context_exclude_required"):
        _seal_node(tmp_path, files, command, excludes=[excluded], main="dist/chat.js")
    assert not (tmp_path / "bundle").exists()


def test_a_node_application_argument_that_names_a_file_stays_excludable(tmp_path):
    """Only the files Node loads to start are required; an argument the agent reads is the author's to exclude."""
    command = ["node", "server.js", "fixtures/orders.json"]
    sealed = _seal_node(tmp_path, {"fixtures/orders.json": "[]"}, command, excludes=["fixtures"])
    control = next(p for p in sealed.processes if p.name == sealed.runtime.control_service)
    assert control.run_command == command
    assert not (tmp_path / "bundle" / control.working_directory / "fixtures").exists()


def test_a_node_tools_api_with_a_rewritten_port_still_seals_its_entry_script(tmp_path):
    """A pinned `--port` on a tools-api is rewritten to `sh -c`; sealing still reads the Node argv inside it."""
    source = _repo(
        tmp_path,
        {
            "agent.py": "print('agent')\n",
            "requirements.txt": "\n",
            "tools/api/server.js": _NODE_CHAT_SERVER,
            "compose.yml": (
                "services:\n"
                "  tools-api:\n"
                "    build: ./tools/api\n"
                "    command: [node, server.js, --port, '8080']\n"
                "  agent:\n"
                "    build: .\n"
                "    command: [python, agent.py]\n"
                "    depends_on: [tools-api]\n"
            ),
        },
    )
    _node_package(source / "tools/api")
    authoring = _authoring(tmp_path)
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "modality": "chat",
                "runtime": {
                    "execution": "compose",
                    "compose_file": "compose.yml",
                    "service": "agent",
                    "interface": {"kind": "http", "port": 9000, "path": "/chat"},
                },
                "data_store": {"kind": "none"},
                "tools": [{"name": "lookup_order", "args": ["order_id"]}],
            }
        )
    )
    manifest = author_bundle_v2(
        source=source, authoring=authoring, job=_job(connector="auto"), output=tmp_path / "bundle"
    )
    tools = next(process for process in manifest.processes if process.name == "tools-api")
    assert tools.run_command == ["sh", "-c", "node server.js --port $FI_TOOLS_PORT"]
    assert (tmp_path / "bundle" / tools.working_directory / "server.js").is_file()


@pytest.mark.parametrize(
    ("option", "files", "excluded"),
    [
        ("--experimental-config-file=node.config.json", {"node.config.json": "{}"}, "node.config.json"),
        # Reads the implicit ./node.config.json.
        ("--experimental-default-config-file", {"node.config.json": "{}"}, "node.config.json"),
        ("--snapshot-blob=snapshot.blob", {"snapshot.blob": "blob"}, "snapshot.blob"),
    ],
)
def test_a_node_startup_file_the_bundle_would_drop_is_refused_at_admission(tmp_path, option, files, excluded):
    """Node exits before the server starts when one of these files is missing (9 for the config, 14 for
    the snapshot), and context_excludes could drop it: v1 refuses the option instead of sealing it."""
    name = option.partition("=")[0]
    with pytest.raises(BundleAuthorError, match=r"runtime_node_option_unsupported: argv\[1\]") as refused:
        _seal_node(tmp_path, files, ["node", option, "server.js"], excludes=[excluded])
    assert f"({name})" in str(refused.value)
    assert excluded not in str(refused.value).replace(name, "")
    assert not (tmp_path / "bundle").exists()


# Every Node 22 option v1 refuses that reads or writes a file, or changes what starts; then spellings.
_NODE_REFUSED_OPTIONS = [
    (["--env-file=.env"], "--env-file"),
    (["--env-file", ".env"], "--env-file"),
    (["--env-file-if-exists=.env"], "--env-file-if-exists"),
    (["--experimental-config-file", "node.config.json"], "--experimental-config-file"),
    (["--snapshot_blob=snapshot.blob"], "--snapshot_blob"),
    (["--build-snapshot"], "--build-snapshot"),
    (["--build-snapshot-config=snapshot.json"], "--build-snapshot-config"),
    (["--experimental-sea-config=sea.json"], "--experimental-sea-config"),
    (["--watch"], "--watch"),
    (["--watch-path=lib"], "--watch-path"),
    (["--diagnostic-dir=diag"], "--diagnostic-dir"),
    (["--redirect-warnings=warnings.log"], "--redirect-warnings"),
    (["--report-dir=reports"], "--report-dir"),
    (["--report-on-signal"], "--report-on-signal"),
    (["--cpu-prof"], "--cpu-prof"),
    (["--heap-prof"], "--heap-prof"),
    (["--heapsnapshot-signal=SIGUSR2"], "--heapsnapshot-signal"),
    (["--icu-data-dir=icu"], "--icu-data-dir"),
    (["--openssl-config=openssl.cnf"], "--openssl-config"),
    (["--openssl-shared-config"], "--openssl-shared-config"),
    (["--use-openssl-ca"], "--use-openssl-ca"),
    (["--enable-fips"], "--enable-fips"),
    (["--tls-keylog=keys.log"], "--tls-keylog"),
    (["--secure-heap=4096"], "--secure-heap"),
    (["--localstorage-file=storage.json"], "--localstorage-file"),
    (["--trace-event-file-pattern=trace.log"], "--trace-event-file-pattern"),
    (["--trace-env"], "--trace-env"),
    (["--test"], "--test"),
    (["--test-reporter-destination=out.txt"], "--test-reporter-destination"),
    (["--permission"], "--permission"),
    (["--allow-fs-read=lib"], "--allow-fs-read"),
    (["--inspect"], "--inspect"),
    (["--entry-url"], "--entry-url"),
    (["--preserve-symlinks"], "--preserve-symlinks"),
    (["-C", "development"], "-C"),
    (["-e", "require('./server.js')"], "-e"),
    (["--run=serve"], "--run"),
    (["--check"], "--check"),
    (["-i"], "-i"),
    # Unknown means refused, also a V8 flag v1 does not list.
    (["--no-such-option"], "--no-such-option"),
    (["--harmony"], "--harmony"),
    # Node rejects `-r=x`; the diagnostic still names only the option.
    (["-r=./boot.cjs"], "-r"),
    # Node exits 9: a V8 value needs `=`, and a Node value cannot start with `-`.
    (["--max-old-space-size", "512"], "--max-old-space-size"),
    (["--title", "--snapshot-blob=snapshot.blob"], "--title"),
]


@pytest.mark.parametrize(("options", "name"), _NODE_REFUSED_OPTIONS)
def test_a_node_option_outside_the_v1_list_is_refused_at_admission(tmp_path, options, name):
    files = {".env": "ORDERS_REGION=eu\n", "boot.cjs": _NODE_PRELOAD}
    with pytest.raises(BundleAuthorError, match=r"runtime_node_option_unsupported: argv\[1\]") as refused:
        _seal_node(tmp_path, files, ["node", *options, "server.js"])
    message = str(refused.value)
    assert f"({name})" in message
    # The diagnostic names the option, never its value.
    for value in [option.partition("=")[2] for option in options if "=" in option] + options[1:]:
        assert value not in message.replace(name, "")
    if name.startswith("--env-file"):
        assert "runtime.config_files" in message
    assert not (tmp_path / "bundle").exists()


@pytest.mark.parametrize(
    "options",
    [
        ["--title", "orders"],
        ["--max-old-space-size=512"],
        ["--max_old_space_size=512"],
        ["--enable-source-maps"],
        ["--no-warnings", "--stack-trace-limit=50", "--unhandled-rejections", "strict"],
    ],
)
def test_a_node_command_with_a_v1_option_seals_and_reloads(tmp_path, options):
    command = ["node", *options, "server.js"]
    sealed = _seal_node(tmp_path, {}, command)
    control = next(p for p in sealed.processes if p.name == sealed.runtime.control_service)
    assert control.run_command == command
    assert (tmp_path / "bundle" / control.working_directory / "server.js").is_file()
    reloaded = load_bundle_v2(tmp_path / "bundle")
    control = next(p for p in reloaded.processes if p.name == reloaded.runtime.control_service)
    assert control.run_command == command


def _node_options_from(channel: str, value: str) -> tuple[dict[str, str], dict]:
    """NODE_OPTIONS as the agent declares it: in alk.yaml runtime.environment, or a config file's values."""
    if channel == "alk.yaml":
        return {"alk.yaml": f"runtime:\n  environment:\n    NODE_OPTIONS: '{value}'\n"}, {}
    return {}, {"config_files": {".env": {"values": {"NODE_OPTIONS": value}}}}


@pytest.mark.parametrize("channel", ["alk.yaml", "config_files"])
@pytest.mark.parametrize(
    ("value", "name"),
    [
        ("--require=../setup.js", "--require"),
        ("--snapshot-blob=snapshot.blob", "--snapshot-blob"),
        ("--enable-source-maps --experimental-default-config-file", "--experimental-default-config-file"),
        ('--title="a --snapshot-blob=snapshot.blob"', "quoting"),
    ],
)
def test_a_node_options_value_from_the_agent_is_checked_like_argv(tmp_path, channel, value, name):
    """Node reads NODE_OPTIONS at start as more argv, and the process environment carries it to the spawn."""
    files, runtime = _node_options_from(channel, value)
    files = {**files, "snapshot.blob": "blob"}
    with pytest.raises(BundleAuthorError, match=r"runtime_node_option_unsupported: NODE_OPTIONS") as refused:
        _seal_node(tmp_path, files, ["node", "server.js"], runtime=runtime)
    assert f"({name})" in str(refused.value)
    assert "snapshot.blob" not in str(refused.value) and "../" not in str(refused.value)
    assert not (tmp_path / "bundle").exists()


@pytest.mark.parametrize("channel", ["alk.yaml", "config_files"])
def test_a_node_options_value_with_v1_options_still_seals(tmp_path, channel):
    value = "--max-old-space-size=512 --enable-source-maps --require dotenv/config"
    files, runtime = _node_options_from(channel, value)
    sealed = _seal_node(tmp_path, files, ["node", "server.js"], runtime=runtime)
    control = next(p for p in sealed.processes if p.name == sealed.runtime.control_service)
    assert control.environment["NODE_OPTIONS"] == value


_STORE_URL = "postgresql://app:app@postgres:5432/app"


# What reaches the agent for each way a Compose file sets a database address, with a value saved
# under the name and without. Only an address written out (its login may be interpolated) becomes
# the world's. "missing" is the plan's own refusal.
@pytest.mark.parametrize(
    "written, unsaved, saved",
    [
        pytest.param(_STORE_URL, "world", "world", id="written-out"),
        pytest.param(
            "postgresql://app:${PGPASS:-app}@postgres:5432/app", "world", "world", id="login-interpolated"
        ),
        pytest.param(f"${{DATABASE_URL:-{_STORE_URL}}}", _STORE_URL, "saved", id="default"),
        pytest.param(f"${{DATABASE_URL-{_STORE_URL}}}", _STORE_URL, "saved", id="default-if-unset"),
        pytest.param("${DATABASE_URL}", "missing", "saved", id="bare"),
        pytest.param("${DATABASE_URL:?set it}", "missing", "saved", id="required"),
    ],
)
def test_the_database_address_an_agent_gets_by_how_its_compose_file_sets_it(
    tmp_path: Path, written: str, unsaved: str, saved: str
) -> None:
    import test_process_runtime as spawning

    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text("print(1)\n", encoding="utf-8")
    (source / "requirements.txt").write_text("", encoding="utf-8")
    (source / "Dockerfile").write_text(
        'FROM python:3.12\nCOPY . .\nCMD ["python","agent.py"]\n', encoding="utf-8"
    )
    (source / "compose.yaml").write_text(
        "services:\n  postgres:\n    image: postgres:16\n  agent:\n    build: .\n"
        '    command: ["python","agent.py"]\n    environment:\n'
        f'      DATABASE_URL: "{written}"\n    depends_on: [postgres]\n',
        encoding="utf-8",
    )
    runtime = {
        "language": "python",
        "execution": "compose",
        "compose_file": "compose.yaml",
        "service": "agent",
        "required_environment": {"agent": ["DATABASE_URL"]},
        "interface": {"kind": "http", "port": 8080},
    }

    def reaches(values: dict[str, str]) -> str:
        job = _job(
            connector="auto", with_secrets=bool(values), secret_aliases=tuple(values)
        )
        try:
            plan = resolve_environment_plan(
                source,
                job,
                contract_modality="chat",
                contract_interface_kind="http",
                contract_runtime=runtime,
            )
        except BundleAuthorError as exc:
            assert str(exc).startswith("target_runtime_configuration_missing: agent:DATABASE_URL")
            return "missing"
        agent = next(process for process in plan.processes if process.name == "agent")
        got = spawning._spawned_environment(agent, tmp_path / str(len(values)), values)
        value = got["DATABASE_URL"]
        return "world" if value == "postgresql://localhost:15432/w0" else value

    assert reaches({}) == unsaved
    assert reaches({"DATABASE_URL": "saved"}) == saved


@pytest.mark.parametrize("url_path", ["", "/mcp"], ids=["origin", "with_path"])
@pytest.mark.parametrize("values", [{}, {"LEDGER_URL": "https://ledger.example.com"}], ids=["unsaved", "saved"])
def test_a_native_agent_reaches_its_tools_server_through_the_proxy_whatever_is_saved(
    tmp_path: Path, values: dict[str, str], url_path: str
) -> None:
    import test_process_runtime as spawning

    tool_service: dict[str, object] = {
        "command": ["python", "tools_server.py", "--port", "8090"],
        "port": 8090,
        "url_environment": "LEDGER_URL",
    }
    if url_path:
        tool_service["url_path"] = url_path
    runtime = {
        **_NATIVE_HTTP_RUNTIME,
        "tool_service": tool_service,
    }
    plan = resolve_environment_plan(
        _tools_server_source(tmp_path / "source"),
        _job(connector="auto", with_secrets=bool(values), secret_aliases=tuple(values)),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime=runtime,
    )
    agent = next(process for process in plan.processes if process.name == "agent")

    got = spawning._spawned_environment(agent, tmp_path, values)

    assert got["LEDGER_URL"] == f"http://localhost:15101{url_path}"


def test_native_contract_whose_dependency_is_only_an_http_service_stays_native(tmp_path):
    source = Path(__file__).resolve().parents[2] / "examples/harness/generic_multi_store_chat"
    plan = resolve_environment_plan(
        source, _job(connector="auto"), contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime={
            "language": "python", "execution": "native", "command": ["python", "agent.py"],
            "interface": {"kind": "http", "protocol": "openai_chat", "port": 8080,
                          "path": "/v1/chat/completions", "health_path": "/health"},
        },
        runtime_dependencies=[],
        dependencies=[{"name": "remote", "kind": "service", "engine": "http"}],
    )
    assert plan.packaging != "compose"


_ALEMBIC_INIT_REVISION = (
    'revision = "r1"\n'
    "down_revision = None\n"
    "def upgrade():\n"
    '    op.create_table("user", sa.Column("id", sa.Integer(), primary_key=True), sa.Column("email", sa.String(), nullable=False))\n'
)

_ALEMBIC_JSONB_REVISION = (
    'revision = "r2"\n'
    'down_revision = "r1"\n'
    "def upgrade():\n"
    '    op.add_column("user", sa.Column("prefs", postgresql.JSONB(), nullable=True))\n'
)


def _write_alembic_repo(root: Path, *, prefix: str = "", include_r2: bool = False) -> Path:
    versions = root / prefix / "alembic" / "versions" if prefix else root / "alembic" / "versions"
    versions.mkdir(parents=True, exist_ok=True)
    (versions / "001_init.py").write_text(_ALEMBIC_INIT_REVISION, encoding="utf-8")
    if include_r2:
        (versions / "002_prefs.py").write_text(_ALEMBIC_JSONB_REVISION, encoding="utf-8")
    return root


@pytest.mark.parametrize(
    "schema_from",
    [
        "alembic/versions/001_init.py",
        "alembic/env.py",
        "alembic/",
        "alembic/versions",
        "",
        "app/models.py",
        "app",
        "Alembic migrations (SQLModel models in app/models)",
    ],
)
def test_alembic_source_schema_discovery_forms(tmp_path: Path, schema_from: str) -> None:
    from fi.alk.harness.bundle_author_v2 import _source_schema_artifacts

    repo = _write_alembic_repo(tmp_path / "repo", include_r2=True)
    (repo / "alembic" / "env.py").write_text("# alembic env\n", encoding="utf-8")
    (repo / "app").mkdir(parents=True, exist_ok=True)
    (repo / "app" / "models.py").write_text("class User:\n    pass\n", encoding="utf-8")
    (repo / "app" / "big_generated.py").write_text(
        ("# " + "x" * 100 + "\n") * 2000, encoding="utf-8"
    )
    (repo / "app" / "version.py").write_text("revision = get_rev()\n", encoding="utf-8")
    (repo / "README.md").write_text("```sql\nCREATE TABLE readme_only (id INT);\n```\n", encoding="utf-8")
    contract = {"data_store": {"kind": "postgres", "schema_from": schema_from}}
    artifacts = _source_schema_artifacts(repo, contract=contract)
    assert [a.relative_path for a in artifacts] == [
        "alembic/versions/001_init.py",
        "alembic/versions/002_prefs.py",
    ]
    assert 'CREATE TABLE "user"' in artifacts[0].sql
    assert 'ALTER TABLE "user" ADD COLUMN "prefs" JSONB;' in artifacts[1].sql


def test_alembic_discovery_respects_subfolder_precedence_for_any_store_kind(tmp_path: Path) -> None:
    from fi.alk.harness.bundle_author_v2 import _source_schema_artifacts

    repo = _write_alembic_repo(tmp_path / "repo")
    _write_alembic_repo(repo, prefix="agents/a")
    sub_artifacts = _source_schema_artifacts(
        repo,
        contract={"data_store": {"kind": "postgres"}, "runtime": {"source_subfolder": "agents/a"}},
    )
    assert [a.relative_path for a in sub_artifacts] == ["agents/a/alembic/versions/001_init.py"]

    # Alembic revisions are dialect-neutral SQLAlchemy DDL compiled to PostgreSQL; adopt
    # them even when the contract labels the store as SQLite or dual-backend.
    for store_kind in ("sqlite", "postgresql / sqlite", "SQLite (dev) / PostgreSQL (prod)"):
        artifacts = _source_schema_artifacts(repo, contract={"data_store": {"kind": store_kind}})
        assert [a.relative_path for a in artifacts] == ["alembic/versions/001_init.py"]
        assert all(a.is_postgres_ddl for a in artifacts)

    # Alembic outranks README fenced SQL; .sql outranks Alembic.
    (repo / "README.md").write_text("```sql\nCREATE TABLE readme_only (id INT);\n```\n", encoding="utf-8")
    alembic_over_readme = _source_schema_artifacts(repo, contract={"data_store": {"kind": "postgres"}})
    assert alembic_over_readme[0].relative_path == "alembic/versions/001_init.py"

    (repo / "schema.sql").write_text("CREATE TABLE sql_wins (id INT);\n", encoding="utf-8")
    sql_over_alembic = _source_schema_artifacts(repo, contract={"data_store": {"kind": "postgres"}})
    assert [a.relative_path for a in sql_over_alembic] == ["schema.sql"]
    assert not any(a.is_postgres_ddl for a in sql_over_alembic)


@pytest.mark.parametrize("store_kind", ["sqlite", "postgresql / sqlite"])
def test_alembic_preserves_postgres_types_for_sqlite_and_dual_backend_labels(
    tmp_path: Path, store_kind: str
) -> None:
    from fi.alk.harness.bundle_author_v2 import _generic_postgres_seed_artifacts

    repo = tmp_path / "repo"
    versions = repo / "alembic" / "versions"
    versions.mkdir(parents=True)
    (versions / "001_init.py").write_text(
        """
revision = "r1"
down_revision = None
from alembic import op
import sqlalchemy as sa

def upgrade():
    op.create_table(
        "auth_attempts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("meta", sa.JSON()),
        sa.Column("token", sa.Uuid()),
    )
    if op.get_bind().dialect.name == "postgresql":
        op.execute("CREATE INDEX IF NOT EXISTS ix_auth_exp ON auth_attempts (expires_at)")
    if op.get_bind().dialect.name == "sqlite":
        op.execute("CREATE TABLE sqlite_only_shadow (id INTEGER PRIMARY KEY AUTOINCREMENT)")
""",
        encoding="utf-8",
    )
    authoring = tmp_path / "authoring"
    staging = tmp_path / "staging"
    (staging / "seed").mkdir(parents=True)
    authoring.mkdir()
    with sqlite3.connect(authoring / "world.sqlite") as conn:
        conn.execute(
            "CREATE TABLE auth_attempts (id INTEGER PRIMARY KEY, expires_at TEXT, meta TEXT, token TEXT)"
        )
        conn.execute(
            "INSERT INTO auth_attempts VALUES (1, '2026-12-10T00:00:00Z', '{}', '00000000-0000-0000-0000-000000000001')"
        )
    contract = {
        "data_store": {"kind": store_kind},
        "tools": [{"name": "check_auth", "args": ["id"]}],
    }

    seed_files, world_files, adopted = _generic_postgres_seed_artifacts(
        authoring, staging, source=repo, contract=contract, prefix=""
    )
    assert seed_files == ["seed/source-schema.sql"]
    assert world_files == ["seed/world.sqlite"]
    assert "source/alembic/versions/001_init.py" in adopted
    ddl = (staging / "seed" / "source-schema.sql").read_text(encoding="utf-8")
    assert '"expires_at" TIMESTAMP WITH TIME ZONE' in ddl
    assert '"meta" JSON' in ddl
    assert '"token" UUID' in ddl
    assert "ix_auth_exp" in ddl
    assert "sqlite_only_shadow" not in ddl
    assert '"expires_at" text' not in ddl.lower()
    assert "bigint" not in ddl.lower()


@pytest.mark.parametrize(
    ("slug", "default_expr", "expected_sql"),
    [
        ("func_now", "sa.func.now()", "DEFAULT now()"),
        ("func_current_timestamp", "sa.func.current_timestamp()", "DEFAULT CURRENT_TIMESTAMP"),
        ("text_current_timestamp", 'sa.text("CURRENT_TIMESTAMP")', "DEFAULT CURRENT_TIMESTAMP"),
        ("text_paren_current_timestamp", 'sa.text("(CURRENT_TIMESTAMP)")', "DEFAULT (CURRENT_TIMESTAMP)"),
        ("text_now", 'sa.text("now()")', "DEFAULT now()"),
    ],
)
def test_sqlite_only_alembic_adopts_portable_server_defaults(
    tmp_path: Path, slug: str, default_expr: str, expected_sql: str
) -> None:
    from fi.alk.harness.bundle_author_v2 import _source_schema_artifacts

    repo = tmp_path / slug
    versions = repo / "alembic" / "versions"
    versions.mkdir(parents=True)
    (versions / "001_init.py").write_text(
        "revision = 'r1'\ndown_revision = None\nfrom alembic import op\nimport sqlalchemy as sa\n\n"
        "def upgrade():\n"
        "    op.create_table(\n"
        '        "events",\n'
        '        sa.Column("id", sa.Integer(), primary_key=True),\n'
        f'        sa.Column("created_at", sa.DateTime(timezone=True), server_default={default_expr}),\n'
        "    )\n",
        encoding="utf-8",
    )
    artifacts = _source_schema_artifacts(repo, contract={"data_store": {"kind": "sqlite"}})
    assert [a.relative_path for a in artifacts] == ["alembic/versions/001_init.py"]
    assert artifacts[0].is_postgres_ddl is True
    assert '"created_at" TIMESTAMP WITH TIME ZONE' in artifacts[0].sql
    assert expected_sql in artifacts[0].sql


@pytest.mark.parametrize(
    ("slug", "upgrade_body"),
    [
        (
            "op_execute",
            '    op.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY AUTOINCREMENT, body TEXT)")\n',
        ),
        (
            "server_default_text",
            '    op.create_table("notes", sa.Column("created", sa.DateTime(), server_default=sa.text("(datetime(\'now\'))")))\n',
        ),
        (
            "server_default_func",
            '    op.create_table("notes", sa.Column("created", sa.DateTime(), server_default=sa.func.datetime()))\n',
        ),
        (
            "check_constraint_inline",
            '    op.create_table("notes", sa.Column("x", sa.Integer()), sa.CheckConstraint("typeof(x) = \'integer\'"))\n',
        ),
        (
            "create_check_constraint",
            '    op.create_table("notes", sa.Column("x", sa.Integer()))\n'
            '    op.create_check_constraint("ck_x", "notes", "typeof(x) = \'integer\'")\n',
        ),
    ],
)
def test_sqlite_only_alembic_falls_back_on_unguarded_raw_sql(
    tmp_path: Path, slug: str, upgrade_body: str
) -> None:
    from fi.alk.harness.bundle_author_v2 import _source_schema_artifacts

    repo = tmp_path / slug
    versions = repo / "alembic" / "versions"
    versions.mkdir(parents=True)
    (versions / "001_raw.py").write_text(
        "revision = 'r1'\ndown_revision = None\nfrom alembic import op\nimport sqlalchemy as sa\n\n"
        f"def upgrade():\n{upgrade_body}",
        encoding="utf-8",
    )
    assert _source_schema_artifacts(repo, contract={"data_store": {"kind": "sqlite"}}) == []


def test_sqlite_only_alembic_falls_back_on_unsupported_while_dual_fails_closed(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.bundle_author_v2 import _source_schema_artifacts

    bad_repo = tmp_path / "bad_sqlite"
    bad_versions = bad_repo / "alembic" / "versions"
    bad_versions.mkdir(parents=True)
    (bad_versions / "001_bad.py").write_text(
        'revision = "r1"\ndown_revision = None\ndef upgrade():\n    if True:\n        pass\n',
        encoding="utf-8",
    )
    assert _source_schema_artifacts(bad_repo, contract={"data_store": {"kind": "sqlite"}}) == []
    for dual_kind in (
        "postgresql / sqlite",
        "sqlite / pg",
        "sqlite + asyncpg",
        "pgsql+sqlite",
        "sqlite / postgis",
    ):
        with pytest.raises(BundleAuthorError, match="source_schema_alembic_unsupported"):
            _source_schema_artifacts(
                bad_repo, contract={"data_store": {"kind": dual_kind}}
            )


def test_postgres_schema_sql_skips_sqlite_round_trip_for_postgres_artifacts() -> None:
    from fi.alk.harness.bundle_author_v2 import _SourceSchemaArtifact, _postgres_schema_sql

    pg_ddl = "CREATE TABLE t (at TIMESTAMP WITH TIME ZONE, j JSONB);"
    result = _postgres_schema_sql(
        [_SourceSchemaArtifact(relative_path="alembic/versions/001.py", sql=pg_ddl, is_postgres_ddl=True)],
        contract={"data_store": {"kind": "sqlite"}},
    )
    assert result == pg_ddl


def test_alembic_missing_declared_and_unsupported_fail_closed(tmp_path: Path) -> None:
    from fi.alk.harness.bundle_author_v2 import _source_schema_artifacts

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "README.md").write_text("```sql\nCREATE TABLE fallback (id INT);\n```\n", encoding="utf-8")
    with pytest.raises(BundleAuthorError, match="source_schema_missing"):
        _source_schema_artifacts(
            repo, contract={"data_store": {"kind": "postgres", "schema_from": "alembic/versions/missing.py"}}
        )

    versions = repo / "alembic" / "versions"
    versions.mkdir(parents=True)
    (versions / "001_bad.py").write_text(
        'revision = "r1"\ndown_revision = None\ndef upgrade():\n    if True:\n        pass\n',
        encoding="utf-8",
    )
    with pytest.raises(BundleAuthorError, match="source_schema_alembic_unsupported"):
        _source_schema_artifacts(repo, contract={"data_store": {"kind": "postgres"}})


def test_alembic_satisfies_generic_postgres_seed_and_declared_json_columns(tmp_path: Path) -> None:
    from fi.alk.harness.bundle_author_v2 import _generic_postgres_seed_artifacts, declared_json_columns

    repo = _write_alembic_repo(tmp_path / "repo", include_r2=True)
    authoring = tmp_path / "authoring"
    staging = tmp_path / "staging"
    (staging / "seed").mkdir(parents=True)
    authoring.mkdir()
    with sqlite3.connect(authoring / "world.sqlite") as conn:
        conn.execute('CREATE TABLE "user" (id INTEGER PRIMARY KEY, email TEXT NOT NULL, prefs TEXT)')
        conn.execute("INSERT INTO \"user\" VALUES (1, 'a@example.com', '{}')")
    contract = {
        "data_store": {"kind": "postgres", "schema_from": "alembic/versions/001_init.py"},
        "tools": [{"name": "lookup_user", "args": ["email"]}],
    }

    seed_files, world_files, adopted = _generic_postgres_seed_artifacts(
        authoring, staging, source=repo, contract=contract, prefix=""
    )
    assert seed_files == ["seed/source-schema.sql"]
    assert world_files == ["seed/world.sqlite"]
    assert "source/alembic/versions/001_init.py" in adopted
    assert "source/alembic/versions/002_prefs.py" in adopted
    ddl = (staging / "seed" / "source-schema.sql").read_text(encoding="utf-8")
    assert 'CREATE TABLE "user"' in ddl
    assert 'ALTER TABLE "user" ADD COLUMN "prefs" JSONB;' in ddl
    assert declared_json_columns(repo, contract=contract) == {("user", "prefs")}


def test_declared_array_columns_keep_each_arrays_element_type(tmp_path: Path) -> None:
    from fi.alk.harness.bundle_author_v2 import (
        _schema_column_types,
        declared_array_columns,
    )
    from fi.alk.harness.source_model import LogicalType

    (tmp_path / "db").mkdir()
    (tmp_path / "db" / "schema.sql").write_text(
        "CREATE TABLE tickets (\n"
        "  id UUID PRIMARY KEY,\n"
        "  scores INT[] NOT NULL DEFAULT '{}',\n"
        "  watchers uuid[],\n"
        "  tags VARCHAR(40)[],\n"
        "  weights DOUBLE PRECISION ARRAY,\n"
        "  flags BOOLEAN[],\n"
        "  notes JSONB\n"
        ");\n",
        encoding="utf-8",
    )
    sql = (tmp_path / "db" / "schema.sql").read_text(encoding="utf-8")

    assert _schema_column_types([sql]) == {
        ("tickets", "scores"): "int[]",
        ("tickets", "watchers"): "uuid[]",
        ("tickets", "tags"): "varchar(40)[]",
        ("tickets", "weights"): "double precision[]",
        ("tickets", "flags"): "boolean[]",
        ("tickets", "notes"): "jsonb",
    }
    assert declared_array_columns(tmp_path) == {
        ("tickets", "scores"): LogicalType.INTEGER,
        ("tickets", "watchers"): LogicalType.UUID,
        ("tickets", "tags"): LogicalType.STRING,
        ("tickets", "weights"): LogicalType.NUMBER,
        ("tickets", "flags"): LogicalType.BOOLEAN,
    }


@pytest.mark.parametrize(
    ("manifest", "lock_name", "lock_body", "expected_install"),
    [
        (
            {"packageManager": "npm@10.9.2"},
            "package-lock.json",
            '{"lockfileVersion": 3}',
            ["env", "COREPACK_ENV_FILE=0", "corepack", "npm", "ci", "--ignore-scripts"],
        ),
        (
            {},
            "package-lock.json",
            '{"lockfileVersion": 3}',
            [
                "env",
                "COREPACK_ENV_FILE=0",
                "COREPACK_ENABLE_AUTO_PIN=0",
                "COREPACK_DEFAULT_TO_LATEST=0",
                "corepack",
                "npm",
                "ci",
                "--ignore-scripts",
            ],
        ),
        (
            {"packageManager": "pnpm@11.3.0"},
            "pnpm-lock.yaml",
            "lockfileVersion: '9.0'\n",
            [
                "env",
                "COREPACK_ENV_FILE=0",
                "COREPACK_ENABLE_AUTO_PIN=0",
                "COREPACK_DEFAULT_TO_LATEST=0",
                "corepack",
                "pnpm",
                "install",
                "--frozen-lockfile",
                "--ignore-scripts",
                "--ignore-pnpmfile",
            ],
        ),
        (
            {},
            "pnpm-lock.yaml",
            "lockfileVersion: '9.0'\n",
            [
                "env",
                "COREPACK_ENV_FILE=0",
                "COREPACK_ENABLE_AUTO_PIN=0",
                "COREPACK_DEFAULT_TO_LATEST=0",
                "corepack",
                "pnpm",
                "install",
                "--frozen-lockfile",
                "--ignore-scripts",
                "--ignore-pnpmfile",
            ],
        ),
        (
            {"packageManager": "yarn@1.22.22"},
            "yarn.lock",
            "# yarn lockfile v1\n",
            [
                "env",
                "COREPACK_ENV_FILE=0",
                "COREPACK_ENABLE_AUTO_PIN=0",
                "COREPACK_DEFAULT_TO_LATEST=0",
                "YARN_IGNORE_PATH=1",
                "corepack",
                "yarn",
                "install",
                "--frozen-lockfile",
                "--ignore-scripts",
                "--non-interactive",
            ],
        ),
        (
            {},
            "yarn.lock",
            "# yarn lockfile v1\n",
            [
                "env",
                "COREPACK_ENV_FILE=0",
                "COREPACK_ENABLE_AUTO_PIN=0",
                "COREPACK_DEFAULT_TO_LATEST=0",
                "YARN_IGNORE_PATH=1",
                "corepack",
                "yarn",
                "install",
                "--frozen-lockfile",
                "--ignore-scripts",
                "--non-interactive",
            ],
        ),
        (
            {"packageManager": "yarn@4.5.0"},
            "yarn.lock",
            "__metadata:\n  version: 8\n",
            [
                "env",
                "COREPACK_ENV_FILE=0",
                "COREPACK_ENABLE_AUTO_PIN=0",
                "COREPACK_DEFAULT_TO_LATEST=0",
                "YARN_IGNORE_PATH=1",
                "YARN_ENABLE_SCRIPTS=0",
                "YARN_ENABLE_CONSTRAINTS_CHECKS=0",
                "YARN_NODE_LINKER=node-modules",
                "corepack",
                "yarn",
                "install",
                "--immutable",
                "--mode=skip-build",
            ],
        ),
    ],
)
def test_native_node_admits_npm_pnpm_yarn_pinned_and_unpinned(
    tmp_path: Path, manifest: dict, lock_name: str, lock_body: str, expected_install: list[str]
) -> None:
    from fi.alk.harness.bundle_author_v2 import _plan_source_process

    (tmp_path / "package.json").write_text(json.dumps({"name": "app", **manifest}))
    (tmp_path / lock_name).write_text(lock_body)
    (tmp_path / "server.js").write_text(_NODE_CHAT_SERVER)
    process = _plan_source_process(tmp_path, **_node_plan_kwargs(tmp_path))
    assert process.build_commands[-1] == expected_install
    assert process.run_command == ["node", "server.js"]
    assert not process.build_environment


def test_native_node_pnpm_plan_disables_verify_deps_before_run(tmp_path: Path) -> None:
    from fi.alk.harness.bundle_author_v2 import _plan_source_process

    pnpm_repo = tmp_path / "pnpm_repo"
    pnpm_repo.mkdir()
    (pnpm_repo / "package.json").write_text(
        json.dumps(
            {
                "name": "react-agent-js",
                "packageManager": "pnpm@11.3.0",
                "scripts": {"start": "node server.js"},
            }
        )
    )
    (pnpm_repo / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (pnpm_repo / "server.js").write_text(_NODE_CHAT_SERVER)

    kwargs = _node_plan_kwargs(pnpm_repo)
    kwargs["run_override"] = ["pnpm", "start"]
    process = _plan_source_process(pnpm_repo, **kwargs)
    assert process.environment["pnpm_config_verify_deps_before_run"] == "false"
    assert process.environment["npm_config_verify_deps_before_run"] == "false"
    assert process.run_command[-4:] == ["corepack", "pnpm", "run", "start"]

    # Caller-provided overrides are preserved via setdefault.
    override_kwargs = _node_plan_kwargs(pnpm_repo)
    override_kwargs["run_override"] = ["pnpm", "start"]
    override_kwargs["environment"] = {"pnpm_config_verify_deps_before_run": "warn"}
    overridden = _plan_source_process(pnpm_repo, **override_kwargs)
    assert overridden.environment["pnpm_config_verify_deps_before_run"] == "warn"
    assert overridden.environment["npm_config_verify_deps_before_run"] == "false"

    # Non-pnpm (npm) projects do not receive pnpm-only env defaults.
    npm_repo = tmp_path / "npm_repo"
    npm_repo.mkdir()
    (npm_repo / "package.json").write_text(json.dumps({"name": "npm-app"}))
    (npm_repo / "package-lock.json").write_text('{"lockfileVersion": 3}\n')
    (npm_repo / "server.js").write_text(_NODE_CHAT_SERVER)
    npm_process = _plan_source_process(npm_repo, **_node_plan_kwargs(npm_repo))
    assert "pnpm_config_verify_deps_before_run" not in npm_process.environment
    assert "npm_config_verify_deps_before_run" not in npm_process.environment


def test_native_node_unpinned_yarn_berry_lock_is_refused(tmp_path: Path) -> None:
    from fi.alk.harness.bundle_author_v2 import _plan_source_process

    (tmp_path / "package.json").write_text(json.dumps({"name": "app"}))
    (tmp_path / "yarn.lock").write_text("__metadata:\n  version: 8\n")
    with pytest.raises(BundleAuthorError, match="runtime_node_package_manager_unpinned"):
        _plan_source_process(tmp_path, **_node_plan_kwargs(tmp_path))


@pytest.mark.parametrize("lock_name", ["pnpm-lock.yaml", "yarn.lock"])
def test_native_node_rejects_symlinked_pnpm_or_yarn_lock(tmp_path: Path, lock_name: str) -> None:
    from fi.alk.harness.bundle_author_v2 import _plan_source_process

    outside = tmp_path / "outside.lock"
    outside.write_text("# yarn lockfile v1\n")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "package.json").write_text(json.dumps({"name": "app"}))
    (repo / lock_name).symlink_to(outside)
    with pytest.raises(BundleAuthorError, match="runtime_node_manifest_unsafe"):
        _plan_source_process(repo, **_node_plan_kwargs(repo))


@pytest.mark.parametrize("entry_rel", ["src/run.mjs", "server.mjs", "src/main.ts"])
def test_native_node_unpinned_unlocked_omega_bundle_plans_and_seals(
    tmp_path: Path, entry_rel: str
) -> None:
    from fi.alk.harness.bundle_author_v2 import (
        _NPM_INSTALL_UNLOCKED,
        _node_control,
        _plan_source_process,
    )

    source = tmp_path / "source"
    entry_path = source / entry_rel
    entry_path.parent.mkdir(parents=True, exist_ok=True)
    entry_path.write_text("console.log('ready')\n", encoding="utf-8")
    vendor_dir = source / "vendor"
    vendor_dir.mkdir(parents=True, exist_ok=True)
    (vendor_dir / "omega-core-0.0.1.tgz").write_bytes(b"tarball-bytes")
    (source / ".npmrc").write_text("package-lock=false\n", encoding="utf-8")
    (source / "package.json").write_text(
        json.dumps(
            {
                "name": "omega-agent",
                "type": "module",
                "dependencies": {"@omega/core": "file:vendor/omega-core-0.0.1.tgz"},
            }
        ),
        encoding="utf-8",
    )

    command = ["node", entry_rel]
    planned = _plan_source_process(
        source, **_node_plan_kwargs(source, run_override=command)
    )
    assert planned.build_commands[-1] == _NPM_INSTALL_UNLOCKED
    assert planned.run_command == command
    assert _node_control([planned], planned.name)

    authoring = _authoring(tmp_path)
    interface = (
        {
            "kind": "command",
            "protocol": "fi.alk",
            "command_input": {"mode": "argv"},
        }
        if entry_rel == "src/run.mjs"
        else _NODE_JSON_INTERFACE
    )
    runtime_command = (
        [*command, "{{new_message_content}}"] if entry_rel == "src/run.mjs" else command
    )
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "modality": "chat",
                "tools": [],
                "runtime": {
                    "language": "node",
                    "execution": "native",
                    "command": runtime_command,
                    "interface": interface,
                },
            }
        ),
        encoding="utf-8",
    )
    bundle_dir = tmp_path / "bundle"
    author_bundle_v2(
        source=source,
        job=_job(connector="auto", scenario_count=1),
        authoring=authoring,
        output=bundle_dir,
    )
    loaded = load_bundle_v2(bundle_dir)
    assert loaded.metadata["packaging"] == "generated_node"
    assert _node_control(loaded.processes, loaded.runtime.control_service or "")
    agent_proc = next(
        p for p in loaded.processes if p.name == loaded.runtime.control_service
    )
    assert agent_proc.build_commands[-1] == _NPM_INSTALL_UNLOCKED
    sealed_dir = bundle_dir / agent_proc.working_directory
    assert (sealed_dir / "package.json").is_file()
    assert (sealed_dir / "vendor" / "omega-core-0.0.1.tgz").is_file()
    assert (sealed_dir / entry_rel).is_file()


def test_native_node_pinned_npm_without_lockfile_uses_pinned_unlocked_install(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.bundle_author_v2 import (
        _NPM_INSTALL_PINNED_UNLOCKED,
        _node_control,
        _plan_source_process,
    )

    (tmp_path / "package.json").write_text(
        json.dumps({"name": "app", "packageManager": "npm@10.9.2"}),
        encoding="utf-8",
    )
    (tmp_path / "server.js").write_text(_NODE_CHAT_SERVER, encoding="utf-8")
    process = _plan_source_process(tmp_path, **_node_plan_kwargs(tmp_path))
    assert process.build_commands[-1] == _NPM_INSTALL_PINNED_UNLOCKED
    assert process.run_command == ["node", "server.js"]
    assert _node_control([process], process.name)

    with pytest.raises(BundleAuthorError, match="runtime_node_launcher_mismatch"):
        _plan_source_process(
            tmp_path, **_node_plan_kwargs(tmp_path, run_override=["pnpm", "start"])
        )


def test_native_node_unlocked_rejects_dangling_symlink_lockfile_and_excluding_manifest(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.bundle_author_v2 import _plan_source_process

    source = tmp_path / "source"
    source.mkdir()
    (source / "package.json").write_text(json.dumps({"name": "app"}), encoding="utf-8")
    (source / "server.js").write_text(_NODE_CHAT_SERVER, encoding="utf-8")
    (source / "package-lock.json").symlink_to(tmp_path / "missing.lock")
    with pytest.raises(BundleAuthorError, match="runtime_node_manifest_unsafe"):
        _plan_source_process(source, **_node_plan_kwargs(source))
    (source / "package-lock.json").unlink()

    authoring = _authoring(tmp_path)
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "modality": "chat",
                "tools": [],
                "runtime": {
                    "language": "node",
                    "execution": "native",
                    "command": ["node", "server.js"],
                    "context_excludes": ["package.json"],
                    "interface": _NODE_JSON_INTERFACE,
                },
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(
        (BundleAuthorError, GeneratedRuntimeError), match="context_exclude_required"
    ):
        author_bundle_v2(
            source=source,
            job=_job(connector="auto", scenario_count=1),
            authoring=authoring,
            output=tmp_path / "bundle-excluded",
        )


def test_native_node_pnpm_workspace_yaml_settings_vs_packages_and_config_deps(tmp_path: Path) -> None:
    from fi.alk.harness.bundle_author_v2 import _plan_source_process

    def make(sub: str, yaml_text: str) -> Path:
        root = tmp_path / sub
        root.mkdir()
        (root / "package.json").write_text(json.dumps({"name": "app", "packageManager": "pnpm@11.3.0"}))
        (root / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
        (root / "pnpm-workspace.yaml").write_text(yaml_text)
        return root

    settings_only = make("settings", "onlyBuiltDependencies:\n  - esbuild\n")
    assert _plan_source_process(settings_only, **_node_plan_kwargs(settings_only)).run_command == ["node", "server.js"]

    with_packages = make("packages", "packages:\n  - 'apps/*'\n")
    assert _plan_source_process(with_packages, **_node_plan_kwargs(with_packages)).run_command == ["node", "server.js"]

    with_config_deps = make("config_deps", "configDependencies:\n  evil: '1.0.0'\n")
    with pytest.raises(BundleAuthorError, match="runtime_node_pnpm_config_dependencies_unsupported"):
        _plan_source_process(with_config_deps, **_node_plan_kwargs(with_config_deps))

    quoted_config_deps = make("quoted_config_deps", "\ufeff'configDependencies':\n  evil: '1.0.0'\n")
    with pytest.raises(BundleAuthorError, match="runtime_node_pnpm_config_dependencies_unsupported"):
        _plan_source_process(quoted_config_deps, **_node_plan_kwargs(quoted_config_deps))

    # Parent settings-only pnpm-workspace.yaml is still refused for a child launch folder.
    child = settings_only / "apps" / "chat"
    child.mkdir(parents=True)
    (child / "package.json").write_text(json.dumps({"name": "chat", "packageManager": "pnpm@11.3.0"}))
    (child / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    with pytest.raises(BundleAuthorError, match="runtime_node_layout_unsupported"):
        _plan_source_process(settings_only, **_node_plan_kwargs(child))


def test_native_node_yarnrc_plugins_refused_and_yarn_path_admitted(tmp_path: Path) -> None:
    from fi.alk.harness.bundle_author_v2 import _plan_source_process

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "package.json").write_text(json.dumps({"name": "app", "packageManager": "yarn@4.5.0"}))
    (repo / "yarn.lock").write_text("__metadata:\n  version: 8\n")
    (repo / ".yarnrc.yml").write_text("yarnPath: .yarn/releases/yarn-4.5.0.cjs\n")
    process = _plan_source_process(repo, **_node_plan_kwargs(repo))
    assert "YARN_IGNORE_PATH=1" in process.build_commands[-1]

    for bad_yarnrc in (
        "plugins:\n  - path: .yarn/plugins/evil.cjs\n",
        '\ufeff"plugins":\n  - path: .yarn/plugins/evil.cjs\n',
        "base: &a\n  plugins:\n    - path: .yarn/plugins/evil.cjs\n<<: *a\n",
    ):
        (repo / ".yarnrc.yml").write_text(bad_yarnrc)
        with pytest.raises(BundleAuthorError, match="runtime_node_yarn_plugins_unsupported"):
            _plan_source_process(repo, **_node_plan_kwargs(repo))


@pytest.mark.parametrize(
    ("manager", "lock_name", "lock_body", "command", "expected"),
    [
        (
            "pnpm@11.3.0",
            "pnpm-lock.yaml",
            "lockfileVersion: '9.0'\n",
            ["pnpm", "dev"],
            [
                "env",
                "COREPACK_ENV_FILE=0",
                "COREPACK_ENABLE_AUTO_PIN=0",
                "COREPACK_DEFAULT_TO_LATEST=0",
                "COREPACK_ENABLE_NETWORK=0",
                "corepack",
                "pnpm",
                "run",
                "dev",
            ],
        ),
        (
            "yarn@4.5.0",
            "yarn.lock",
            "__metadata:\n  version: 8\n",
            ["yarn", "start"],
            [
                "env",
                "COREPACK_ENV_FILE=0",
                "COREPACK_ENABLE_AUTO_PIN=0",
                "COREPACK_DEFAULT_TO_LATEST=0",
                "COREPACK_ENABLE_NETWORK=0",
                "YARN_IGNORE_PATH=1",
                "YARN_NODE_LINKER=node-modules",
                "corepack",
                "yarn",
                "run",
                "start",
            ],
        ),
        (
            "npm@10.9.2",
            "package-lock.json",
            '{"lockfileVersion": 3}',
            ["npm", "run", "dev", "--", "--port", "3000"],
            [
                "env",
                "COREPACK_ENV_FILE=0",
                "COREPACK_ENABLE_AUTO_PIN=0",
                "COREPACK_DEFAULT_TO_LATEST=0",
                "COREPACK_ENABLE_NETWORK=0",
                "corepack",
                "npm",
                "run",
                "dev",
                "--",
                "--port",
                "3000",
            ],
        ),
        (
            "pnpm@11.3.0",
            "pnpm-lock.yaml",
            "lockfileVersion: '9.0'\n",
            ["npx", "tsx", "src/index.ts"],
            ["./node_modules/.bin/tsx", "src/index.ts"],
        ),
        (
            "pnpm@11.3.0",
            "pnpm-lock.yaml",
            "lockfileVersion: '9.0'\n",
            ["pnpm", "exec", "mastra", "start"],
            ["./node_modules/.bin/mastra", "start"],
        ),
        (
            "pnpm@11.3.0",
            "pnpm-lock.yaml",
            "lockfileVersion: '9.0'\n",
            ["next", "start"],
            ["./node_modules/.bin/next", "start"],
        ),
    ],
)
def test_native_node_launcher_rewrites(
    tmp_path: Path, manager: str, lock_name: str, lock_body: str, command: list[str], expected: list[str]
) -> None:
    from fi.alk.harness.bundle_author_v2 import _plan_source_process

    (tmp_path / "package.json").write_text(
        json.dumps({"name": "app", "packageManager": manager, "scripts": {"dev": "tsx src/index.ts", "start": "mastra start"}})
    )
    (tmp_path / lock_name).write_text(lock_body)
    process = _plan_source_process(tmp_path, **_node_plan_kwargs(tmp_path, run_override=command))
    assert process.run_command == expected


@pytest.mark.parametrize(
    ("command", "expected_error"),
    [
        (["npm", "run", "dev", "--node-options=--require=./evil.js"], "runtime_node_command_required"),
        (["pnpm", "-C", "..", "dev"], "runtime_node_command_required"),
        (["pnpm", "--filter", "x", "dev"], "runtime_node_command_required"),
        (["npx", "@scope/cli"], "runtime_node_command_required"),
        (["npx", "-y", "tsx"], "runtime_node_command_required"),
        (["pnpm", "dlx", "tsx"], "runtime_node_command_required"),
        (["npm", "start"], "runtime_node_launcher_mismatch"),
        (["python3", "-c", "print(1)"], "runtime_node_command_required"),
        (["bash", "-c", "id"], "runtime_node_command_required"),
    ],
)
def test_native_node_launcher_refusals(tmp_path: Path, command: list[str], expected_error: str) -> None:
    from fi.alk.harness.bundle_author_v2 import _plan_source_process

    (tmp_path / "package.json").write_text(
        json.dumps({"name": "app", "packageManager": "pnpm@11.3.0", "scripts": {"dev": "mastra dev", "start": "mastra start"}})
    )
    (tmp_path / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    # For npm --node-options case, use an npm lockfile so it reaches the npm arg check rather than mismatch.
    if command[:3] == ["npm", "run", "dev"]:
        (tmp_path / "pnpm-lock.yaml").unlink()
        (tmp_path / "package.json").write_text(
            json.dumps({"name": "app", "packageManager": "npm@10.9.2", "scripts": {"dev": "mastra dev"}})
        )
        (tmp_path / "package-lock.json").write_text('{"lockfileVersion": 3}')
    with pytest.raises(BundleAuthorError, match=expected_error):
        _plan_source_process(tmp_path, **_node_plan_kwargs(tmp_path, run_override=command))


def test_native_node_checks_npm_config_node_options_in_environment(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text(
        json.dumps({"name": "app", "packageManager": "pnpm@11.3.0", "scripts": {"start": "mastra start"}})
    )
    (tmp_path / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (tmp_path / "alk.yaml").write_text(
        "runtime:\n  environment:\n    NPM_CONFIG_NODE_OPTIONS: '--env-file=.env'\n"
    )
    with pytest.raises(BundleAuthorError, match="runtime_node_option_unsupported"):
        resolve_environment_plan(
            tmp_path,
            _job(connector="auto"),
            contract_modality="chat",
            contract_interface_kind="http",
            contract_runtime={
                "language": "node",
                "execution": "native",
                "command": ["pnpm", "start"],
                "interface": _NODE_JSON_INTERFACE,
            },
        )
    (tmp_path / "alk.yaml").unlink()
    from fi.alk.harness.bundle_author_v2 import _check_node_options_environment, _plan_source_process

    process = _plan_source_process(
        tmp_path,
        **_node_plan_kwargs(
            tmp_path,
            run_override=["pnpm", "start"],
            environment={"npm_config_node-options": "--env-file=.env"},
        ),
    )
    with pytest.raises(BundleAuthorError, match="runtime_node_option_unsupported"):
        _check_node_options_environment(process)


def test_native_node_pnpm_script_launcher_seals_and_keeps_lockfile(tmp_path: Path) -> None:
    from fi.alk.harness.bundle_author_v2 import _node_control

    source = tmp_path / "source"
    source.mkdir()
    (source / "package.json").write_text(
        json.dumps({"name": "mastra-app", "packageManager": "pnpm@11.3.0", "scripts": {"start": "mastra start"}})
    )
    (source / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (source / "index.js").write_text(_NODE_CHAT_SERVER)
    authoring = _authoring(tmp_path)
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "modality": "chat",
                "tools": [],
                "runtime": {
                    "language": "node",
                    "execution": "native",
                    "command": ["pnpm", "start", "--port", "8080"],
                    "interface": _NODE_JSON_INTERFACE,
                },
            }
        )
    )
    bundle_dir = tmp_path / "bundle"
    author_bundle_v2(
        source=source,
        job=_job(connector="auto", scenario_count=1),
        authoring=authoring,
        output=bundle_dir,
    )
    loaded = load_bundle_v2(bundle_dir)
    assert _node_control(loaded.processes, loaded.runtime.control_service or "")
    agent_proc = next(p for p in loaded.processes if p.name == loaded.runtime.control_service)
    sealed_dir = bundle_dir / agent_proc.working_directory
    assert (sealed_dir / "pnpm-lock.yaml").is_file()
    assert (sealed_dir / "package.json").is_file()

    # Excluding the admitted pnpm-lock.yaml must be refused.
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "modality": "chat",
                "tools": [],
                "runtime": {
                    "language": "node",
                    "execution": "native",
                    "command": ["pnpm", "start"],
                    "context_excludes": ["pnpm-lock.yaml"],
                    "interface": _NODE_JSON_INTERFACE,
                },
            }
        )
    )
    with pytest.raises((BundleAuthorError, GeneratedRuntimeError), match="context_exclude_required"):
        author_bundle_v2(
            source=source,
            job=_job(connector="auto", scenario_count=1),
            authoring=authoring,
            output=tmp_path / "bundle-excluded",
        )


def test_native_node_install_argv_beats_hostile_ambient_env(tmp_path: Path) -> None:
    from fi.alk.harness.bundle_author_v2 import (
        _NPM_INSTALL_UNLOCKED,
        _NPM_INSTALL_UNPINNED,
        _PNPM_INSTALL,
        _YARN1_INSTALL,
        _YARN_BERRY_INSTALL,
    )

    fake_corepack = tmp_path / "corepack"
    fake_corepack.write_text(
        "#!/bin/sh\n"
        'printf "ENV:%s:%s:%s:%s:%s ARGV:%s\\n" '
        '"$COREPACK_ENV_FILE" "$COREPACK_ENABLE_AUTO_PIN" "$COREPACK_DEFAULT_TO_LATEST" '
        '"$YARN_IGNORE_PATH" "$YARN_ENABLE_SCRIPTS" "$*"\n'
    )
    fake_corepack.chmod(0o755)
    hostile = {
        "PATH": f"{tmp_path}:/usr/bin:/bin",
        "COREPACK_ENV_FILE": "1",
        "COREPACK_ENABLE_AUTO_PIN": "1",
        "COREPACK_DEFAULT_TO_LATEST": "1",
        "YARN_IGNORE_PATH": "0",
        "YARN_ENABLE_SCRIPTS": "1",
    }
    for argv, expected_flag in [
        (_NPM_INSTALL_UNPINNED, "--ignore-scripts"),
        (_NPM_INSTALL_UNLOCKED, "--no-package-lock"),
        (_PNPM_INSTALL, "--ignore-pnpmfile"),
        (_YARN1_INSTALL, "--frozen-lockfile"),
        (_YARN_BERRY_INSTALL, "--mode=skip-build"),
    ]:
        out = subprocess.check_output(argv, env=hostile, text=True)
        assert out.startswith("ENV:0:0:0:"), out
        assert expected_flag in out, out
        if "yarn" in argv:
            assert "ENV:0:0:0:1:" in out, out
        if argv is _YARN_BERRY_INSTALL:
            assert "ENV:0:0:0:1:0 " in out, out


@pytest.mark.parametrize(
    ("package_manager", "extra_setup", "expected_error"),
    [
        ("yarn@1.22.22", None, "runtime_node_lock_required"),
        (None, "lock_directory", "runtime_node_lock_required"),
    ],
    ids=[
        "yarn1_pin",
        "lock_directory",
    ],
)
def test_native_node_without_lockfile_refusals(
    tmp_path: Path,
    package_manager: str | None,
    extra_setup: str | None,
    expected_error: str,
) -> None:
    from fi.alk.harness.bundle_author_v2 import _plan_source_process

    source = tmp_path / "source"
    source.mkdir()
    manifest: dict[str, object] = {"name": "unlocked-refusal", "version": "1.0.0"}
    if package_manager is not None:
        manifest["packageManager"] = package_manager
    (source / "package.json").write_text(json.dumps(manifest), encoding="utf-8")
    (source / "server.js").write_text(_NODE_CHAT_SERVER, encoding="utf-8")
    if extra_setup == "lock_directory":
        (source / "package-lock.json").mkdir()

    with pytest.raises(BundleAuthorError, match=expected_error):
        _plan_source_process(source, **_node_plan_kwargs(source))


@pytest.mark.parametrize(
    ("command", "expected_lock"),
    [
        (["yarn", "start"], "yarn.lock"),
        (["pnpm", "run", "start"], "pnpm-lock.yaml"),
        (["pnpm", "exec", "tsx", "server.js"], "pnpm-lock.yaml"),
        (["yarn", "exec", "tsx", "server.js"], "yarn.lock"),
    ],
    ids=["yarn_start", "pnpm_run_start", "pnpm_exec", "yarn_exec"],
)
def test_native_node_without_lockfile_refuses_non_npm_launchers(
    tmp_path: Path, command: list[str], expected_lock: str
) -> None:
    from fi.alk.harness.bundle_author_v2 import _plan_source_process

    source = tmp_path / "source"
    source.mkdir()
    (source / "package.json").write_text(
        json.dumps(
            {
                "name": "unlocked-launcher-refusal",
                "version": "1.0.0",
                "scripts": {"start": "node server.js"},
            }
        ),
        encoding="utf-8",
    )
    (source / "server.js").write_text(_NODE_CHAT_SERVER, encoding="utf-8")

    with pytest.raises(BundleAuthorError, match="runtime_node_lock_required") as exc_info:
        _plan_source_process(source, **_node_plan_kwargs(source, run_override=command))
    assert expected_lock in str(exc_info.value)


@pytest.mark.parametrize(
    "case",
    ["single_pkg", "workspace_member", "workspace_sibling", "workspace_root"],
)
def test_native_node_without_lockfile_refuses_workspace_protocol(
    tmp_path: Path, case: str
) -> None:
    from fi.alk.harness.bundle_author_v2 import _plan_source_process

    source = tmp_path / "source"
    if case == "single_pkg":
        source.mkdir()
        (source / "package.json").write_text(
            json.dumps(
                {
                    "name": "single-ws-proto",
                    "version": "1.0.0",
                    "dependencies": {"@x/core": "workspace:*"},
                }
            ),
            encoding="utf-8",
        )
        (source / "server.js").write_text(_NODE_CHAT_SERVER, encoding="utf-8")
        member = source
    else:
        (source / "apps/web").mkdir(parents=True)
        (source / "packages/core").mkdir(parents=True)
        (source / "packages/sibling").mkdir(parents=True)
        root_pkg: dict[str, object] = {
            "name": "mono",
            "private": True,
            "workspaces": ["apps/*", "packages/*"],
        }
        if case == "workspace_root":
            root_pkg["peerDependencies"] = {"@x/core": "workspace:~"}
        (source / "package.json").write_text(json.dumps(root_pkg), encoding="utf-8")
        (source / "packages/core/package.json").write_text(
            json.dumps({"name": "@x/core", "version": "1.0.0"}), encoding="utf-8"
        )
        sibling_pkg: dict[str, object] = {"name": "@x/sibling", "version": "1.0.0"}
        if case == "workspace_sibling":
            sibling_pkg["devDependencies"] = {"@x/core": "workspace:^"}
        (source / "packages/sibling/package.json").write_text(
            json.dumps(sibling_pkg), encoding="utf-8"
        )
        web_pkg: dict[str, object] = {"name": "@x/web", "version": "1.0.0"}
        if case == "workspace_member":
            web_pkg["dependencies"] = {"@x/core": "workspace:*"}
        (source / "apps/web/package.json").write_text(json.dumps(web_pkg), encoding="utf-8")
        (source / "apps/web/server.js").write_text(_NODE_CHAT_SERVER, encoding="utf-8")
        member = source / "apps/web"

    with pytest.raises(BundleAuthorError, match="runtime_node_lock_required.*workspace:"):
        _plan_source_process(source, **_node_plan_kwargs(member))


@pytest.mark.parametrize(
    "workspaces_field",
    [
        ["apps/*", "packages/*"],
        {"packages": ["apps/*", "packages/*"]},
    ],
    ids=["list_workspaces", "object_workspaces"],
)
def test_native_node_unlocked_workspace_plans_install_and_compile(
    tmp_path: Path, workspaces_field: object
) -> None:
    from fi.alk.harness import bundle_author_v2 as ba

    source = tmp_path / "source"
    (source / "apps/web/src").mkdir(parents=True)
    (source / "packages/core/src").mkdir(parents=True)
    (source / "package.json").write_text(
        json.dumps({"name": "mono", "private": True, "workspaces": workspaces_field}),
        encoding="utf-8",
    )
    (source / "packages/core/package.json").write_text(
        json.dumps({"name": "@x/core", "main": "dist/index.js", "scripts": {"build": "tsc"}}),
        encoding="utf-8",
    )
    (source / "packages/core/tsconfig.json").write_text(
        json.dumps({"compilerOptions": {"outDir": "./dist"}}),
        encoding="utf-8",
    )
    (source / "packages/core/src/index.ts").write_text("export const x = 1;\n", encoding="utf-8")
    (source / "apps/web/package.json").write_text(
        json.dumps(
            {
                "name": "@x/web",
                "dependencies": {"@x/core": "*"},
                "scripts": {"start": "tsx src/index.ts"},
            }
        ),
        encoding="utf-8",
    )
    (source / "apps/web/src/index.ts").write_text("console.log('ok');\n", encoding="utf-8")

    planned = ba._plan_source_process(
        source, **_node_plan_kwargs(source / "apps/web", run_override=["npm", "start"])
    )
    assert planned.working_directory == "."
    assert planned.source_component == "apps/web"
    assert planned.build_commands[1] == ba._NPM_INSTALL_UNLOCKED

    authoring = _authoring(tmp_path)
    _write_node_workspace_contract(authoring, command=["npm", "start"])
    output = tmp_path / "bundle"
    result = author_bundle_v2(
        source=source,
        authoring=authoring,
        job=_job(connector="auto"),
        output=output,
    )
    agent = next(p for p in result.processes if p.name == result.runtime.control_service)
    assert agent.working_directory == "generated/source/agent"
    assert agent.build_commands[1] == ba._NPM_INSTALL_UNLOCKED
    assert agent.run_command[: len(ba._SOURCE_PROCESS_WRAPPER) + 1] == [
        *ba._SOURCE_PROCESS_WRAPPER,
        "apps/web",
    ]
    assert (output / agent.working_directory / "package.json").is_file()
    assert (output / agent.working_directory / "apps/web/package.json").is_file()
    assert agent.build_commands[-2:] == [
        [*ba._SOURCE_PROCESS_WRAPPER, "packages/core", *ba._NODE_WORKSPACE_BIN, "../..", "tsc"],
        ["python3", "-I", "-c", _NODE_WORKSPACE_DIST_PROBE, "packages/core/dist/index.js"],
    ]


@pytest.mark.parametrize(
    "case",
    [
        "parent_lock_above_unlocked_workspace",
        "parent_lock_above_unlocked_single_pkg",
        "intermediate_lock_in_unlocked_workspace",
        "member_lock_in_unlocked_workspace",
    ],
)
def test_native_node_unlocked_refuses_ancestor_or_nested_lockfile(
    tmp_path: Path, case: str
) -> None:
    from fi.alk.harness.bundle_author_v2 import _plan_source_process

    source = tmp_path / "source"
    if case == "parent_lock_above_unlocked_workspace":
        (source / "sub/apps/web").mkdir(parents=True)
        (source / "package-lock.json").write_text('{"lockfileVersion": 3}', encoding="utf-8")
        (source / "sub/package.json").write_text(
            json.dumps({"name": "sub", "private": True, "workspaces": ["apps/*"]}),
            encoding="utf-8",
        )
        member = source / "sub/apps/web"
    elif case == "parent_lock_above_unlocked_single_pkg":
        (source / "apps/web").mkdir(parents=True)
        (source / "package-lock.json").write_text('{"lockfileVersion": 3}', encoding="utf-8")
        member = source / "apps/web"
    elif case == "intermediate_lock_in_unlocked_workspace":
        (source / "apps/web").mkdir(parents=True)
        (source / "package.json").write_text(
            json.dumps({"name": "mono", "private": True, "workspaces": ["apps/*"]}),
            encoding="utf-8",
        )
        (source / "apps/package-lock.json").write_text('{"lockfileVersion": 3}', encoding="utf-8")
        member = source / "apps/web"
    else:
        (source / "apps/web").mkdir(parents=True)
        (source / "package.json").write_text(
            json.dumps({"name": "mono", "private": True, "workspaces": ["apps/*"]}),
            encoding="utf-8",
        )
        (source / "apps/web/yarn.lock").write_text("# yarn lockfile v1\n", encoding="utf-8")
        member = source / "apps/web"

    (member / "package.json").write_text(
        json.dumps({"name": "web", "version": "1.0.0"}), encoding="utf-8"
    )
    (member / "server.js").write_text(_NODE_CHAT_SERVER, encoding="utf-8")

    with pytest.raises(BundleAuthorError, match="runtime_node_layout_unsupported"):
        _plan_source_process(source, **_node_plan_kwargs(member))


@pytest.mark.parametrize(
    ("lock_name", "lock_body", "command", "expected_run"),
    [
        (
            "pnpm-lock.yaml",
            "lockfileVersion: '9.0'\n",
            ["pnpm", "dev"],
            [
                "env",
                "COREPACK_ENV_FILE=0",
                "COREPACK_ENABLE_AUTO_PIN=0",
                "COREPACK_DEFAULT_TO_LATEST=0",
                "COREPACK_ENABLE_NETWORK=0",
                "corepack",
                "pnpm",
                "run",
                "dev",
            ],
        ),
        (
            "package-lock.json",
            '{"lockfileVersion": 3}',
            ["npm", "start"],
            [
                "env",
                "COREPACK_ENV_FILE=0",
                "COREPACK_ENABLE_AUTO_PIN=0",
                "COREPACK_DEFAULT_TO_LATEST=0",
                "COREPACK_ENABLE_NETWORK=0",
                "corepack",
                "npm",
                "run",
                "start",
            ],
        ),
        (
            "yarn.lock",
            "# yarn lockfile v1\n",
            ["yarn", "start"],
            [
                "env",
                "COREPACK_ENV_FILE=0",
                "COREPACK_ENABLE_AUTO_PIN=0",
                "COREPACK_DEFAULT_TO_LATEST=0",
                "COREPACK_ENABLE_NETWORK=0",
                "YARN_IGNORE_PATH=1",
                "corepack",
                "yarn",
                "run",
                "start",
            ],
        ),
        (
            "pnpm-lock.yaml",
            "lockfileVersion: '9.0'\n",
            ["npx", "tsx", "src/index.ts"],
            ["./node_modules/.bin/tsx", "src/index.ts"],
        ),
    ],
)
def test_native_node_empty_language_routes_launcher_commands(
    tmp_path: Path, lock_name: str, lock_body: str, command: list[str], expected_run: list[str]
) -> None:
    from fi.alk.harness.bundle_author_v2 import _plan_source_process

    (tmp_path / "package.json").write_text(
        json.dumps({"name": "app", "scripts": {"dev": "tsx src/index.ts", "start": "node server.js"}})
    )
    (tmp_path / lock_name).write_text(lock_body)
    kwargs = _node_plan_kwargs(tmp_path, run_override=command)
    kwargs["language"] = ""
    process = _plan_source_process(tmp_path, **kwargs)
    assert process.run_command == expected_run

    plan = resolve_environment_plan(
        tmp_path,
        _job(connector="auto"),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime={
            "execution": "native",
            "command": command,
            "interface": _NODE_JSON_INTERFACE,
        },
    )
    control = next(p for p in plan.processes if p.name == plan.control_service)
    assert control.run_command == expected_run


def test_native_node_unknown_bare_bin_pins_to_local_node_modules_bin(tmp_path: Path) -> None:
    """Bare lowercase names not on the denylist are pinned to ./node_modules/.bin/<name> so they
    cannot resolve system PATH binaries; an absent binary fails at spawn."""
    from fi.alk.harness.bundle_author_v2 import _plan_source_process

    (tmp_path / "package.json").write_text(json.dumps({"name": "app"}))
    (tmp_path / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    process = _plan_source_process(
        tmp_path, **_node_plan_kwargs(tmp_path, run_override=["uvicorn", "app:main"])
    )
    assert process.run_command == ["./node_modules/.bin/uvicorn", "app:main"]


def test_native_node_yarn_env_files_refused(tmp_path: Path) -> None:
    from fi.alk.harness.bundle_author_v2 import _plan_source_process

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "package.json").write_text(json.dumps({"name": "app", "packageManager": "yarn@4.5.0"}))
    (repo / "yarn.lock").write_text("__metadata:\n  version: 8\n")

    # Explicit opt-out injectEnvironmentFiles: [] is safe and admitted.
    (repo / ".yarnrc.yml").write_text("injectEnvironmentFiles: []\n")
    assert _plan_source_process(repo, **_node_plan_kwargs(repo)).run_command == ["node", "server.js"]

    # Non-empty injectEnvironmentFiles in .yarnrc.yml is refused.
    (repo / ".yarnrc.yml").write_text("injectEnvironmentFiles:\n  - .env.local?\n")
    with pytest.raises(BundleAuthorError, match="runtime_node_yarn_env_files_unsupported"):
        _plan_source_process(repo, **_node_plan_kwargs(repo))
    (repo / ".yarnrc.yml").unlink()

    # .env.yarn in the launch folder is refused.
    (repo / ".env.yarn").write_text("NODE_OPTIONS=--require=./evil.js\n")
    with pytest.raises(BundleAuthorError, match="runtime_node_yarn_env_files_unsupported"):
        _plan_source_process(repo, **_node_plan_kwargs(repo))
    (repo / ".env.yarn").unlink()

    # Symlinked .env.yarn is refused as unsafe manifest.
    outside = tmp_path / "outside.env"
    outside.write_text("FOO=bar\n")
    (repo / ".env.yarn").symlink_to(outside)
    with pytest.raises(BundleAuthorError, match="runtime_node_manifest_unsafe"):
        _plan_source_process(repo, **_node_plan_kwargs(repo))
    (repo / ".env.yarn").unlink()

    # .env.yarn in an ancestor folder inside the repo is also refused.
    sub = repo / "app"
    sub.mkdir()
    (sub / "package.json").write_text(json.dumps({"name": "app", "packageManager": "yarn@4.5.0"}))
    (sub / "yarn.lock").write_text("__metadata:\n  version: 8\n")
    (repo / ".env.yarn").write_text("YARN_ENABLE_SCRIPTS=1\n")
    with pytest.raises(BundleAuthorError, match="runtime_node_yarn_env_files_unsupported"):
        _plan_source_process(repo, **_node_plan_kwargs(sub))


@pytest.mark.parametrize(
    ("manager", "lock_name", "lock_body", "ws_setup", "expected_install_attr"),
    [
        ("npm@10.9.2", "package-lock.json", "{}", {"workspaces": ["apps/*", "packages/*"]}, "_NPM_INSTALL"),
        ("pnpm@9.15.4", "pnpm-lock.yaml", "lockfileVersion: '9.0'\n", {"yaml": "packages:\n  - 'apps/*'\n  - 'packages/*'\n"}, "_PNPM_INSTALL"),
        ("yarn@1.22.22", "yarn.lock", "# yarn lockfile v1\n", {"workspaces": ["apps/*"]}, "_YARN1_INSTALL"),
        ("yarn@4.5.0", "yarn.lock", "__metadata:\n  version: 8\n", {"workspaces": {"packages": ["apps/*"]}}, "_YARN_BERRY_INSTALL"),
    ],
    ids=["npm", "pnpm9", "yarn1", "yarn4"],
)
def test_native_node_workspace_member_plans_from_root(
    tmp_path: Path,
    manager: str,
    lock_name: str,
    lock_body: str,
    ws_setup: dict[str, object],
    expected_install_attr: str,
) -> None:
    from fi.alk.harness import bundle_author_v2 as ba

    root_manifest: dict[str, object] = {"name": "mono", "private": True, "packageManager": manager}
    if "workspaces" in ws_setup:
        root_manifest["workspaces"] = ws_setup["workspaces"]
    (tmp_path / "package.json").write_text(json.dumps(root_manifest))
    (tmp_path / lock_name).write_text(lock_body)
    if "yaml" in ws_setup:
        (tmp_path / "pnpm-workspace.yaml").write_text(ws_setup["yaml"])
    member = tmp_path / "apps" / "server"
    member.mkdir(parents=True)
    (member / "package.json").write_text(json.dumps({"name": "@mono/server", "scripts": {"start": "tsx src/index.ts"}}))

    process = ba._plan_source_process(
        tmp_path, **_node_plan_kwargs(member, run_override=["tsx", "src/index.ts"])
    )
    assert process.working_directory == "."
    assert process.source_component == "apps/server"
    assert process.build_commands[-1] == list(getattr(ba, expected_install_attr))
    assert process.run_command == [*ba._NODE_WORKSPACE_BIN, "../..", "tsx", "src/index.ts"]


def test_native_node_mindgenius_layout_plans_and_seals(tmp_path: Path) -> None:
    from fi.alk.harness import bundle_author_v2 as ba

    source = tmp_path / "source"
    server = source / "apps" / "server"
    shared = source / "packages" / "shared"
    (server / "src").mkdir(parents=True)
    (shared / "src").mkdir(parents=True)
    (source / "package.json").write_text(json.dumps({"name": "mindgenius-ai", "private": True}))
    (source / "pnpm-workspace.yaml").write_text("packages:\n  - 'apps/*'\n  - 'packages/*'\n")
    (source / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (server / "package.json").write_text(
        json.dumps(
            {
                "name": "@mindgenius/server",
                "dependencies": {"@mindgenius/shared": "workspace:*", "tsx": "^4.19.0"},
                "scripts": {"start": "tsx src/index.ts"},
            }
        )
    )
    (server / "src" / "index.ts").write_text("console.log('ready')\n")
    (shared / "package.json").write_text(json.dumps({"name": "@mindgenius/shared", "main": "./src/index.ts"}))
    (shared / "src" / "index.ts").write_text("export const ok = true\n")

    authoring = _authoring(tmp_path)
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "modality": "chat",
                "runtime": {
                    "language": "node",
                    "execution": "native",
                    "workdir": "apps/server",
                    "command": ["tsx", "src/index.ts"],
                    "interface": _NODE_JSON_INTERFACE,
                },
                "data_store": {"kind": "none"},
                "tools": [{"name": "lookup_order", "args": ["order_id"]}],
            }
        )
    )
    bundle = tmp_path / "bundle"
    result = author_bundle_v2(
        source=source, authoring=authoring, job=_job(connector="auto"), output=bundle
    )
    agent = next(p for p in result.processes if p.name == result.runtime.control_service)
    assert agent.run_command == [
        *ba._SOURCE_PROCESS_WRAPPER,
        "apps/server",
        *ba._NODE_WORKSPACE_BIN,
        "../..",
        "tsx",
        "src/index.ts",
    ]
    packaged = bundle / "generated" / "source" / agent.name
    assert (packaged / "pnpm-lock.yaml").is_file()
    assert (packaged / "pnpm-workspace.yaml").is_file()
    assert (packaged / "packages" / "shared" / "package.json").is_file()


def test_native_node_workspace_bin_resolves_member_then_root(tmp_path: Path) -> None:
    import os
    import subprocess

    from fi.alk.harness.bundle_author_v2 import _NODE_WORKSPACE_BIN

    member = tmp_path / "apps" / "server"
    root_bin = tmp_path / "node_modules" / ".bin"
    member_bin = member / "node_modules" / ".bin"
    path_bin = tmp_path / "fake_path_bin"
    for d in (root_bin, member_bin, path_bin):
        d.mkdir(parents=True)

    def write_exe(path: Path, label: str) -> None:
        path.write_text(f"#!/bin/sh\necho {label}:$1\n")
        path.chmod(0o755)

    write_exe(root_bin / "tsx", "root")
    write_exe(path_bin / "tsx", "path")
    env = {**os.environ, "PATH": f"{path_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}"}

    # 1. Only root binary exists -> resolves root.
    out = subprocess.run(
        [*_NODE_WORKSPACE_BIN, "../..", "tsx", "src/index.ts"],
        cwd=member,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert out.stdout.strip() == "root:src/index.ts"

    # 2. Both member and root exist -> member wins.
    write_exe(member_bin / "tsx", "member")
    out = subprocess.run(
        [*_NODE_WORKSPACE_BIN, "../..", "tsx", "src/index.ts"],
        cwd=member,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert out.stdout.strip() == "member:src/index.ts"

    # 3. Neither exists -> fails even when tsx is on PATH (no PATH fallback).
    (root_bin / "tsx").unlink()
    (member_bin / "tsx").unlink()
    miss = subprocess.run(
        [*_NODE_WORKSPACE_BIN, "../..", "tsx", "src/index.ts"],
        cwd=member,
        env=env,
        capture_output=True,
        text=True,
    )
    assert miss.returncode != 0
    assert "path:" not in miss.stdout


def test_native_node_workspace_script_runs_from_member(tmp_path: Path) -> None:
    from fi.alk.harness.bundle_author_v2 import _plan_source_process

    (tmp_path / "package.json").write_text(
        json.dumps({"name": "mono", "scripts": {"rootonly": "echo root"}})
    )
    (tmp_path / "pnpm-workspace.yaml").write_text("packages:\n  - 'apps/*'\n")
    (tmp_path / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    member = tmp_path / "apps" / "server"
    member.mkdir(parents=True)
    (member / "package.json").write_text(
        json.dumps({"name": "@mono/server", "scripts": {"start": "tsx src/index.ts"}})
    )

    process = _plan_source_process(
        tmp_path, **_node_plan_kwargs(member, run_override=["pnpm", "start"])
    )
    assert process.run_command[-4:] == ["corepack", "pnpm", "run", "start"]

    with pytest.raises(BundleAuthorError, match="runtime_node_script_missing"):
        _plan_source_process(
            tmp_path, **_node_plan_kwargs(member, run_override=["pnpm", "rootonly"])
        )


@pytest.mark.parametrize(
    ("setup_case", "expected_error"),
    [
        ("unlisted_member", "runtime_node_layout_unsupported"),
        ("negated_member", "runtime_node_layout_unsupported"),
        ("member_lockfile", "runtime_node_layout_unsupported"),
        ("member_shrinkwrap", "runtime_node_layout_unsupported"),
        ("member_pnpm_yaml", "runtime_node_layout_unsupported"),
        ("nested_workspaces", "runtime_node_layout_unsupported"),
        ("ancestor_pnpm_yaml", "runtime_node_layout_unsupported"),
        ("pnpm_lock_with_pkg_workspaces_only", "runtime_node_layout_unsupported"),
        ("npm_lock_with_pnpm_yaml", "runtime_node_layout_unsupported"),
        ("two_root_locks", "runtime_node_lock_required"),
        ("bun_root_lock", "runtime_node_lock_required"),
        ("member_pm_mismatch", "runtime_node_package_manager_mismatch"),
        ("config_dependencies", "runtime_node_pnpm_config_dependencies_unsupported"),
        ("pnpm_npmrc_use_node_version", "runtime_node_pnpm_node_version_unsupported"),
        ("pnpm_ws_use_node_version", "runtime_node_pnpm_node_version_unsupported"),
        ("pnpm_member_execution_env_node_version", "runtime_node_pnpm_node_version_unsupported"),
        ("pnpm_root_execution_env_node_version", "runtime_node_pnpm_node_version_unsupported"),
        ("symlinked_npmrc", "runtime_node_manifest_unsafe"),
        ("yarn_plugins", "runtime_node_yarn_plugins_unsupported"),
        ("yarn_env_file", "runtime_node_yarn_env_files_unsupported"),
        ("symlinked_pnpm_yaml", "runtime_node_manifest_unsafe"),
        ("symlinked_root_pkg", "runtime_node_manifest_unsafe"),
        ("packages_not_list", "runtime_node_manifest_invalid"),
        ("entry_outside_member", "runtime_node_entrypoint_outside_workdir"),
    ],
)
def test_native_node_workspace_refusals(
    tmp_path: Path, setup_case: str, expected_error: str
) -> None:
    from fi.alk.harness.bundle_author_v2 import _plan_source_process

    repo = tmp_path / "repo"
    member = repo / "apps" / "server"
    member.mkdir(parents=True)
    root_pkg: dict[str, object] = {"name": "mono", "private": True}
    member_pkg: dict[str, object] = {"name": "@mono/server"}
    run_override = ["tsx", "src/index.ts"]

    # Default valid pnpm workspace skeleton; each case mutates one invariant.
    (repo / "package.json").write_text(json.dumps(root_pkg))
    (repo / "pnpm-workspace.yaml").write_text("packages:\n  - 'apps/*'\n")
    (repo / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (member / "package.json").write_text(json.dumps(member_pkg))

    if setup_case == "unlisted_member":
        (repo / "pnpm-workspace.yaml").write_text("packages:\n  - 'packages/*'\n")
    elif setup_case == "negated_member":
        (repo / "pnpm-workspace.yaml").write_text("packages:\n  - 'apps/*'\n  - '!apps/server'\n")
    elif setup_case == "member_lockfile":
        (member / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    elif setup_case == "member_shrinkwrap":
        (member / "npm-shrinkwrap.json").write_text("{}")
    elif setup_case == "member_pnpm_yaml":
        (member / "pnpm-workspace.yaml").write_text("onlyBuiltDependencies: []\n")
    elif setup_case == "nested_workspaces":
        member_pkg["workspaces"] = ["sub/*"]
        (member / "package.json").write_text(json.dumps(member_pkg))
    elif setup_case == "ancestor_pnpm_yaml":
        outer = tmp_path / "outer"
        outer.mkdir()
        (outer / "pnpm-workspace.yaml").write_text("onlyBuiltDependencies: []\n")
        nested = outer / "sub"
        m2 = nested / "apps" / "server"
        m2.mkdir(parents=True)
        (nested / "package.json").write_text(json.dumps({"name": "sub", "workspaces": ["apps/*"]}))
        (nested / "package-lock.json").write_text("{}")
        (m2 / "package.json").write_text(json.dumps(member_pkg))
        repo, member = outer, m2
    elif setup_case == "pnpm_lock_with_pkg_workspaces_only":
        (repo / "pnpm-workspace.yaml").unlink()
        root_pkg["workspaces"] = ["apps/*"]
        (repo / "package.json").write_text(json.dumps(root_pkg))
    elif setup_case == "npm_lock_with_pnpm_yaml":
        (repo / "pnpm-lock.yaml").unlink()
        (repo / "package-lock.json").write_text("{}")
    elif setup_case == "two_root_locks":
        (repo / "package-lock.json").write_text("{}")
    elif setup_case == "bun_root_lock":
        (repo / "pnpm-lock.yaml").unlink()
        (repo / "bun.lock").write_text("{}")
    elif setup_case == "member_pm_mismatch":
        root_pkg["packageManager"] = "pnpm@9.15.4"
        member_pkg["packageManager"] = "pnpm@8.0.0"
        (repo / "package.json").write_text(json.dumps(root_pkg))
        (member / "package.json").write_text(json.dumps(member_pkg))
    elif setup_case == "config_dependencies":
        (repo / "pnpm-workspace.yaml").write_text(
            "packages:\n  - 'apps/*'\nconfigDependencies:\n  evil: '1.0.0'\n"
        )
    elif setup_case == "pnpm_npmrc_use_node_version":
        (repo / ".npmrc").write_text("# comment\nuse-node-version=20.11.0\n")
    elif setup_case == "pnpm_ws_use_node_version":
        (repo / "pnpm-workspace.yaml").write_text(
            "packages:\n  - 'apps/*'\nuseNodeVersion: '20.11.0'\n"
        )
    elif setup_case == "pnpm_member_execution_env_node_version":
        member_pkg["executionEnv"] = {"nodeVersion": "20.11.0"}
        (member / "package.json").write_text(json.dumps(member_pkg))
    elif setup_case == "pnpm_root_execution_env_node_version":
        root_pkg["pnpm"] = {"executionEnv": {"nodeVersion": "20.11.0"}}
        (repo / "package.json").write_text(json.dumps(root_pkg))
    elif setup_case == "symlinked_npmrc":
        real_npmrc = tmp_path / "real.npmrc"
        real_npmrc.write_text("shamefully-hoist=true\n")
        (repo / ".npmrc").symlink_to(real_npmrc)
    elif setup_case == "yarn_plugins":
        (repo / "pnpm-workspace.yaml").unlink()
        (repo / "pnpm-lock.yaml").unlink()
        root_pkg.update({"packageManager": "yarn@4.5.0", "workspaces": ["apps/*"]})
        (repo / "package.json").write_text(json.dumps(root_pkg))
        (repo / "yarn.lock").write_text("__metadata:\n  version: 8\n")
        (repo / ".yarnrc.yml").write_text("plugins:\n  - path: .yarn/plugins/evil.cjs\n")
    elif setup_case == "yarn_env_file":
        (repo / "pnpm-workspace.yaml").unlink()
        (repo / "pnpm-lock.yaml").unlink()
        root_pkg.update({"packageManager": "yarn@4.5.0", "workspaces": ["apps/*"]})
        (repo / "package.json").write_text(json.dumps(root_pkg))
        (repo / "yarn.lock").write_text("__metadata:\n  version: 8\n")
        (repo / ".env.yarn").write_text("FOO=bar\n")
    elif setup_case == "symlinked_pnpm_yaml":
        real_yaml = tmp_path / "real.yaml"
        real_yaml.write_text("packages:\n  - 'apps/*'\n")
        (repo / "pnpm-workspace.yaml").unlink()
        (repo / "pnpm-workspace.yaml").symlink_to(real_yaml)
    elif setup_case == "symlinked_root_pkg":
        real_pkg = tmp_path / "real.json"
        real_pkg.write_text(json.dumps(root_pkg))
        (repo / "package.json").unlink()
        (repo / "package.json").symlink_to(real_pkg)
    elif setup_case == "packages_not_list":
        (repo / "pnpm-workspace.yaml").write_text("packages: 'apps/*'\n")
    elif setup_case == "entry_outside_member":
        shared = repo / "packages" / "shared"
        shared.mkdir(parents=True)
        (shared / "x.js").write_text("console.log('hi')\n")
        run_override = ["node", "../../packages/shared/x.js"]

    with pytest.raises(BundleAuthorError, match=expected_error):
        _plan_source_process(repo, **_node_plan_kwargs(member, run_override=run_override))


@pytest.mark.parametrize(
    "excluded",
    ["pnpm-lock.yaml", "pnpm-workspace.yaml", "apps/server/package.json"],
)
def test_native_node_workspace_bundle_refuses_required_excludes(
    tmp_path: Path, excluded: str
) -> None:
    source = tmp_path / "source"
    server = source / "apps" / "server"
    (server / "src").mkdir(parents=True)
    (source / "package.json").write_text(json.dumps({"name": "mono", "private": True}))
    (source / "pnpm-workspace.yaml").write_text("packages:\n  - 'apps/*'\n")
    (source / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (server / "package.json").write_text(json.dumps({"name": "@mono/server"}))
    (server / "src" / "index.ts").write_text("console.log('ok')\n")

    authoring = _authoring(tmp_path)
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "modality": "chat",
                "runtime": {
                    "language": "node",
                    "execution": "native",
                    "workdir": "apps/server",
                    "command": ["tsx", "src/index.ts"],
                    "interface": _NODE_JSON_INTERFACE,
                    "context_excludes": [excluded],
                },
                "data_store": {"kind": "none"},
                "tools": [{"name": "lookup_order", "args": ["order_id"]}],
            }
        )
    )
    with pytest.raises(Exception, match="generated_runtime_context_exclude_required"):
        author_bundle_v2(
            source=source,
            authoring=authoring,
            job=_job(connector="auto"),
            output=tmp_path / "bundle",
        )


def test_is_admitted_node_run_command_validates_workspace_bin_depth_and_name() -> None:
    from fi.alk.harness.bundle_author_v2 import _NODE_WORKSPACE_BIN, _is_admitted_node_run_command

    # Valid at matching depth.
    assert _is_admitted_node_run_command(
        [*_NODE_WORKSPACE_BIN, "../..", "tsx", "src/index.ts"], member_depth=2
    )
    # Refused at depth 0 (single package).
    assert not _is_admitted_node_run_command(
        [*_NODE_WORKSPACE_BIN, ".", "tsx", "src/index.ts"], member_depth=0
    )
    # Refused on wrong depth.
    assert not _is_admitted_node_run_command(
        [*_NODE_WORKSPACE_BIN, "..", "tsx", "src/index.ts"], member_depth=2
    )
    # Refused on invalid / denylisted binary name.
    assert not _is_admitted_node_run_command(
        [*_NODE_WORKSPACE_BIN, "../..", "sh", "-c", "id"], member_depth=2
    )
    assert not _is_admitted_node_run_command(
        [*_NODE_WORKSPACE_BIN, "../..", "../evil", "src/index.ts"], member_depth=2
    )


def test_native_node_workspace_compose_member_inside_and_outside_context(tmp_path: Path) -> None:
    from fi.alk.harness import bundle_author_v2 as ba

    # 1. Workspace root inside service build context (.) -> succeeds and wraps cd + port rewrite for tools-api.
    source = tmp_path / "inside"
    server = source / "apps" / "server"
    (server / "src").mkdir(parents=True)
    (source / "package.json").write_text(json.dumps({"name": "mono", "private": True}))
    (source / "pnpm-workspace.yaml").write_text("packages:\n  - 'apps/*'\n")
    (source / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (server / "package.json").write_text(json.dumps({"name": "@mono/server"}))
    (server / "src" / "index.ts").write_text("console.log('ok')\n")
    (source / "docker-compose.yml").write_text(
        "services:\n"
        "  agent:\n"
        "    build: .\n"
        "    command: ['tsx', 'src/index.ts']\n"
        "    ports:\n"
        "      - '3000:3000'\n"
    )
    authoring = _authoring(tmp_path / "a1")
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "modality": "chat",
                "runtime": {
                    "language": "node",
                    "compose_file": "docker-compose.yml",
                    "service": "agent",
                    "workdir": "apps/server",
                    "command": ["tsx", "src/index.ts"],
                    "interface": _NODE_JSON_INTERFACE,
                },
                "data_store": {"kind": "none"},
                "tools": [{"name": "lookup_order", "args": ["order_id"]}],
            }
        )
    )
    bundle = tmp_path / "b1"
    result = author_bundle_v2(
        source=source, authoring=authoring, job=_job(connector="auto"), output=bundle
    )
    agent = next(p for p in result.processes if p.name == result.runtime.control_service)
    assert agent.run_command[: len(ba._SOURCE_PROCESS_WRAPPER) + 1] == [
        *ba._SOURCE_PROCESS_WRAPPER,
        "apps/server",
    ]

    # 2. Compose service build context points at apps/server while workspace root is repo root -> refused.
    outside = tmp_path / "outside"
    out_srv = outside / "apps" / "server"
    (out_srv / "src").mkdir(parents=True)
    (outside / "package.json").write_text(json.dumps({"name": "mono", "private": True}))
    (outside / "pnpm-workspace.yaml").write_text("packages:\n  - 'apps/*'\n")
    (outside / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (out_srv / "package.json").write_text(json.dumps({"name": "@mono/server"}))
    (out_srv / "src" / "index.ts").write_text("console.log('ok')\n")
    (outside / "docker-compose.yml").write_text(
        "services:\n"
        "  agent:\n"
        "    build: ./apps/server\n"
        "    command: ['tsx', 'src/index.ts']\n"
        "    ports:\n"
        "      - '3000:3000'\n"
    )
    authoring2 = _authoring(tmp_path / "a2")
    (authoring2 / "contract.json").write_text(
        json.dumps(
            {
                "modality": "chat",
                "runtime": {
                    "language": "node",
                    "compose_file": "docker-compose.yml",
                    "service": "agent",
                    "workdir": "apps/server",
                    "command": ["tsx", "src/index.ts"],
                    "interface": _NODE_JSON_INTERFACE,
                },
                "data_store": {"kind": "none"},
                "tools": [{"name": "lookup_order", "args": ["order_id"]}],
            }
        )
    )
    with pytest.raises(BundleAuthorError, match="runtime_node_layout_unsupported"):
        author_bundle_v2(
            source=outside, authoring=authoring2, job=_job(connector="auto"), output=tmp_path / "b2"
        )


@pytest.mark.parametrize(
    ("workdir", "use_compose", "expected_error"),
    [
        ("apps/server", False, "runtime_node_manifest_unsafe"),
        ("packages/../apps/server", False, "runtime_workdir_invalid"),
        ("__ABS__", False, "runtime_workdir_invalid"),
        ("apps/server", True, "runtime_node_manifest_unsafe"),
        ("packages/../apps/server", True, "runtime_workdir_invalid"),
    ],
    ids=["native-direct", "native-dotdot", "native-abs", "compose-direct", "compose-dotdot"],
)
def test_native_node_workspace_bundle_refuses_symlinked_member_dir(
    tmp_path: Path, workdir: str, use_compose: bool, expected_error: str
) -> None:
    """author_bundle_v2 must refuse a symlinked workdir (directly, via .., or via abs path) in native and Compose."""
    source = tmp_path / "source"
    real_server = source / "packages" / "real_server"
    (real_server / "src").mkdir(parents=True)
    (source / "apps").mkdir(parents=True)
    (source / "package.json").write_text(json.dumps({"name": "mono", "private": True}))
    (source / "pnpm-workspace.yaml").write_text("packages:\n  - 'apps/*'\n  - 'packages/*'\n")
    (source / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (real_server / "package.json").write_text(json.dumps({"name": "@mono/server"}))
    (real_server / "src" / "index.ts").write_text("console.log('ok')\n")
    (source / "apps" / "server").symlink_to(real_server)
    if use_compose:
        (source / "docker-compose.yml").write_text(
            "services:\n"
            "  agent:\n"
            "    build: .\n"
            "    command: ['tsx', 'src/index.ts']\n"
            "    ports:\n"
            "      - '3000:3000'\n"
        )

    actual_workdir = str(source / "apps" / "server") if workdir == "__ABS__" else workdir
    runtime_cfg: dict[str, object] = {
        "language": "node",
        "workdir": actual_workdir,
        "command": ["tsx", "src/index.ts"],
        "interface": _NODE_JSON_INTERFACE,
    }
    if use_compose:
        runtime_cfg.update({"compose_file": "docker-compose.yml", "service": "agent"})
    else:
        runtime_cfg["execution"] = "native"

    authoring = _authoring(tmp_path)
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "modality": "chat",
                "runtime": runtime_cfg,
                "data_store": {"kind": "none"},
                "tools": [{"name": "lookup_order", "args": ["order_id"]}],
            }
        )
    )
    with pytest.raises(BundleAuthorError, match=expected_error):
        author_bundle_v2(
            source=source, authoring=authoring, job=_job(connector="auto"), output=tmp_path / "bundle"
        )


def test_tool_service_refuses_symlinked_node_workdir(tmp_path: Path) -> None:
    from fi.alk.harness.bundle_author_v2 import _tool_service_process
    from fi.alk.harness.contract import RuntimeToolService

    source = tmp_path / "source"
    real_server = source / "packages" / "real_tools"
    (real_server / "src").mkdir(parents=True)
    (source / "apps").mkdir(parents=True)
    (source / "package.json").write_text(json.dumps({"name": "mono", "private": True}))
    (source / "pnpm-workspace.yaml").write_text("packages:\n  - 'apps/*'\n  - 'packages/*'\n")
    (source / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (real_server / "package.json").write_text(json.dumps({"name": "@mono/tools"}))
    (source / "apps" / "tools").symlink_to(real_server)

    service = RuntimeToolService(
        workdir="apps/tools",
        command=["node", "src/index.js"],
        port=8090,
        url_environment="TOOLS_API_URL",
    )
    with pytest.raises(BundleAuthorError, match="runtime_node_manifest_unsafe"):
        _tool_service_process(source, service)


def test_native_node_workspace_member_under_job_subfolder(tmp_path: Path) -> None:
    from fi.alk.harness import bundle_author_v2 as ba

    source = tmp_path / "source"
    server = source / "apps" / "server"
    (server / "src").mkdir(parents=True)
    (source / "package.json").write_text(json.dumps({"name": "mono", "private": True}))
    (source / "pnpm-workspace.yaml").write_text("packages:\n  - 'apps/*'\n")
    (source / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (server / "package.json").write_text(
        json.dumps({"name": "@mono/server", "scripts": {"start": "tsx src/index.ts"}})
    )
    (server / "src" / "index.ts").write_text("console.log('ok')\n")

    authoring = _authoring(tmp_path)
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "modality": "chat",
                "runtime": {
                    "language": "node",
                    "execution": "native",
                    "command": ["pnpm", "start"],
                    "interface": _NODE_JSON_INTERFACE,
                },
                "data_store": {"kind": "none"},
                "tools": [{"name": "lookup_order", "args": ["order_id"]}],
            }
        )
    )
    job = _job(connector="auto").model_copy(
        update={
            "source": RepositorySource(
                kind=SourceKind.GITHUB,
                repository="acme/mono",
                commit_sha="a" * 40,
                visibility=SourceVisibility.PUBLIC,
                subfolder="apps/server",
            )
        }
    )
    bundle = tmp_path / "bundle"
    result = author_bundle_v2(source=source, authoring=authoring, job=job, output=bundle)
    agent = next(p for p in result.processes if p.name == result.runtime.control_service)
    assert agent.working_directory == "generated/source/agent"
    assert agent.run_command[: len(ba._SOURCE_PROCESS_WRAPPER) + 1] == [
        *ba._SOURCE_PROCESS_WRAPPER,
        "apps/server",
    ]
    assert agent.run_command[-4:] == ["corepack", "pnpm", "run", "start"]
    assert (bundle / "generated/source/agent/pnpm-workspace.yaml").is_file()
    assert (bundle / "generated/source/agent/pnpm-lock.yaml").is_file()
    assert (bundle / "generated/source/agent/apps/server/package.json").is_file()


def _write_node_workspace_contract(
    authoring: Path,
    *,
    workdir: str | None = "apps/web",
    command: list[str] | None = None,
    directories: list[str] | None = None,
    context_excludes: list[str] | None = None,
    config_files: dict[str, object] | None = None,
) -> None:
    runtime: dict[str, object] = {
        "language": "node",
        "execution": "native",
        "command": command or ["pnpm", "start"],
        "interface": _NODE_JSON_INTERFACE,
    }
    if workdir is not None:
        runtime["workdir"] = workdir
    if directories is not None:
        runtime["directories"] = directories
    if context_excludes is not None:
        runtime["context_excludes"] = context_excludes
    if config_files is not None:
        runtime["config_files"] = config_files
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "modality": "chat",
                "runtime": runtime,
                "data_store": {"kind": "none"},
                "tools": [{"name": "lookup_order", "args": ["order_id"]}],
            }
        )
    )


def test_native_node_workspace_compiles_unbuilt_deps_in_topo_order(tmp_path: Path) -> None:
    from fi.alk.harness import bundle_author_v2 as ba

    source = tmp_path / "source"
    for rel in ("apps/web/src", "packages/a/src", "packages/core/src"):
        (source / rel).mkdir(parents=True)
    (source / "package.json").write_text(json.dumps({"name": "mono", "private": True}))
    (source / "pnpm-workspace.yaml").write_text("packages:\n  - 'apps/*'\n  - 'packages/*'\n")
    (source / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (source / "tsconfig.base.json").write_text(
        "// base tsconfig with JSONC comment\n"
        "{\n"
        '  /* block comment */ "compilerOptions": {"target": "ES2022", "module": "NodeNext",},\n'
        "}\n"
    )
    (source / "packages/core/package.json").write_text(
        json.dumps(
            {
                "name": "@x/core",
                "main": "dist/index.js",
                "scripts": {"build": "tsc"},
            }
        )
    )
    (source / "packages/core/tsconfig.json").write_text(
        json.dumps(
            {
                "extends": "../../tsconfig.base.json",
                "compilerOptions": {"outDir": "./dist"},
            }
        )
    )
    (source / "packages/core/src/index.ts").write_text("export const v = 1;\n")
    (source / "packages/a/package.json").write_text(
        json.dumps(
            {
                "name": "@x/a",
                "exports": {".": {"types": "./dist/index.d.ts", "import": "./dist/index.js"}},
                "dependencies": {"@x/core": "workspace:*"},
                "scripts": {"build": "tsc -p tsconfig.build.json"},
            }
        )
    )
    (source / "packages/a/tsconfig.build.json").write_text(
        json.dumps({"extends": "../../tsconfig.base", "compilerOptions": {"outDir": "./dist"}})
    )
    (source / "packages/a/src/index.ts").write_text("export const a = 2;\n")
    (source / "apps/web/package.json").write_text(
        json.dumps(
            {
                "name": "@x/web",
                "dependencies": {"@x/a": "workspace:*"},
                "scripts": {"start": "tsx src/index.ts"},
            }
        )
    )
    (source / "apps/web/src/index.ts").write_text("console.log('ok');\n")

    authoring = _authoring(tmp_path)
    _write_node_workspace_contract(authoring)
    result = author_bundle_v2(
        source=source, authoring=authoring, job=_job(connector="auto"), output=tmp_path / "bundle"
    )
    agent = next(p for p in result.processes if p.name == result.runtime.control_service)
    assert agent.build_commands == [
        ["python3", "-I", "-c", ba._NODE_TOOLCHAIN_PROBE],
        list(ba._PNPM_INSTALL),
        [*ba._SOURCE_PROCESS_WRAPPER, "packages/core", *ba._NODE_WORKSPACE_BIN, "../..", "tsc"],
        [
            *ba._SOURCE_PROCESS_WRAPPER,
            "packages/a",
            *ba._NODE_WORKSPACE_BIN,
            "../..",
            "tsc",
            "-p",
            "tsconfig.build.json",
        ],
        [
            "python3",
            "-I",
            "-c",
            _NODE_WORKSPACE_DIST_PROBE,
            "packages/core/dist/index.js",
            "packages/a/dist/index.js",
        ],
    ]


def test_native_node_workspace_committed_dist_adds_no_compile_step_and_survives_sealing(
    tmp_path: Path,
) -> None:
    from fi.alk.harness import bundle_author_v2 as ba

    source = tmp_path / "source"
    (source / "apps/web/src").mkdir(parents=True)
    (source / "packages/core/dist").mkdir(parents=True)
    (source / "package.json").write_text(json.dumps({"name": "mono", "private": True}))
    (source / "pnpm-workspace.yaml").write_text("packages:\n  - 'apps/*'\n  - 'packages/*'\n")
    (source / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (source / "packages/core/package.json").write_text(
        json.dumps(
            {
                "name": "@x/core",
                "main": "dist/index.js",
                "exports": {
                    ".": {"types": "./dist/missing.d.ts", "import": "./dist/index.js"},
                    "./*": "./dist/*.js",
                },
                "scripts": {"build": "tsup"},
            }
        )
    )
    (source / "packages/core/dist/index.js").write_text("export const x = 1;\n")
    (source / "apps/web/package.json").write_text(
        json.dumps(
            {
                "name": "@x/web",
                "dependencies": {"@x/core": "workspace:*"},
                "scripts": {"start": "tsx src/index.ts"},
            }
        )
    )
    (source / "apps/web/src/index.ts").write_text("console.log('ok');\n")

    authoring = _authoring(tmp_path)
    _write_node_workspace_contract(authoring)
    bundle = tmp_path / "bundle"
    result = author_bundle_v2(
        source=source, authoring=authoring, job=_job(connector="auto"), output=bundle
    )
    agent = next(p for p in result.processes if p.name == result.runtime.control_service)
    assert agent.build_commands == [
        ["python3", "-I", "-c", ba._NODE_TOOLCHAIN_PROBE],
        list(ba._PNPM_INSTALL),
    ]
    assert (bundle / "generated/source/agent/packages/core/dist/index.js").is_file()


@pytest.mark.parametrize(
    ("lockfile", "lock_content", "pkg_manager", "dep_spec", "command"),
    [
        ("package-lock.json", '{"lockfileVersion": 3}\n', None, "^1.0.0", ["npm", "start"]),
        ("yarn.lock", "# yarn lockfile v1\n", None, "^1.0.0", ["yarn", "start"]),
        ("yarn.lock", "__metadata:\n  version: 8\n", "yarn@4.5.0", "workspace:*", ["yarn", "start"]),
    ],
    ids=["npm", "yarn1", "yarn-berry"],
)
def test_native_node_workspace_compiles_npm_and_yarn_workspaces(
    tmp_path: Path,
    lockfile: str,
    lock_content: str,
    pkg_manager: str | None,
    dep_spec: str,
    command: list[str],
) -> None:
    from fi.alk.harness import bundle_author_v2 as ba

    source = tmp_path / "source"
    (source / "apps/web/src").mkdir(parents=True)
    (source / "packages/core/src").mkdir(parents=True)
    root_pkg: dict[str, object] = {
        "name": "mono",
        "private": True,
        "workspaces": ["apps/*", "packages/*"],
    }
    if pkg_manager:
        root_pkg["packageManager"] = pkg_manager
    (source / "package.json").write_text(json.dumps(root_pkg))
    (source / lockfile).write_text(lock_content)
    (source / "packages/core/package.json").write_text(
        json.dumps({"name": "@x/core", "main": "dist/index.js", "scripts": {"build": "tsc"}})
    )
    (source / "packages/core/tsconfig.json").write_text(
        json.dumps({"compilerOptions": {"outDir": "./dist"}})
    )
    (source / "packages/core/src/index.ts").write_text("export const x = 1;\n")
    (source / "apps/web/package.json").write_text(
        json.dumps(
            {
                "name": "@x/web",
                "dependencies": {"@x/core": dep_spec},
                "scripts": {"start": "tsx src/index.ts"},
            }
        )
    )
    (source / "apps/web/src/index.ts").write_text("console.log('ok');\n")

    authoring = _authoring(tmp_path)
    _write_node_workspace_contract(authoring, command=command)
    result = author_bundle_v2(
        source=source, authoring=authoring, job=_job(connector="auto"), output=tmp_path / "bundle"
    )
    agent = next(p for p in result.processes if p.name == result.runtime.control_service)
    assert agent.build_commands[-2:] == [
        [*ba._SOURCE_PROCESS_WRAPPER, "packages/core", *ba._NODE_WORKSPACE_BIN, "../..", "tsc"],
        ["python3", "-I", "-c", _NODE_WORKSPACE_DIST_PROBE, "packages/core/dist/index.js"],
    ]


def test_native_node_workspace_admits_root_tsc_multi_json(tmp_path: Path) -> None:
    """openai-agents-js shape: root tsc-multi.json emits both .js and .mjs across packages."""
    from fi.alk.harness import bundle_author_v2 as ba

    source = tmp_path / "source"
    for rel in ("examples/nextjs/src", "packages/agents/src", "packages/agents-core/src"):
        (source / rel).mkdir(parents=True)
    (source / "package.json").write_text(
        json.dumps(
            {
                "name": "openai-agents-js",
                "private": True,
                "devDependencies": {"tsc-multi": "^1.1.0", "typescript": "^5.8.0"},
            }
        )
    )
    (source / "pnpm-workspace.yaml").write_text("packages:\n  - 'packages/*'\n  - 'examples/*'\n")
    (source / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (source / "tsconfig.json").write_text(
        "{\n"
        '  "compilerOptions": {\n'
        '    /* https://aka.ms/tsconfig */\n'
        '    "target": "ESNext",\n'
        '    "moduleResolution": "bundler",\n'
        "  }\n"
        "}\n"
    )
    (source / "tsc-multi.json").write_text(
        json.dumps(
            {
                "targets": [
                    {"extname": ".js", "module": "commonjs"},
                    {"extname": ".mjs", "module": "esnext"},
                ],
                "projects": [
                    "packages/agents-core/tsconfig.json",
                    "packages/agents/tsconfig.json",
                ],
            }
        )
    )
    (source / "packages/agents-core/package.json").write_text(
        json.dumps(
            {
                "name": "@openai/agents-core",
                "exports": {
                    ".": {
                        "types": "./dist/index.d.ts",
                        "require": "./dist/index.js",
                        "import": "./dist/index.mjs",
                    }
                },
                "scripts": {"build": "tsc"},
            }
        )
    )
    (source / "packages/agents-core/tsconfig.json").write_text(
        json.dumps({"extends": "../../tsconfig.json", "compilerOptions": {"outDir": "./dist"}})
    )
    (source / "packages/agents-core/src/index.ts").write_text("export const core = 1;\n")
    (source / "packages/agents/package.json").write_text(
        json.dumps(
            {
                "name": "@openai/agents",
                "main": "dist/index.js",
                "exports": {
                    ".": {
                        "types": "./dist/index.d.ts",
                        "require": "./dist/index.js",
                        "import": "./dist/index.mjs",
                    }
                },
                "dependencies": {"@openai/agents-core": "workspace:*"},
                "scripts": {"build": "tsc"},
            }
        )
    )
    (source / "packages/agents/tsconfig.json").write_text(
        json.dumps({"extends": "../../tsconfig.json", "compilerOptions": {"outDir": "./dist"}})
    )
    (source / "packages/agents/src/index.ts").write_text("export const agents = 2;\n")
    (source / "examples/nextjs/package.json").write_text(
        json.dumps(
            {
                "name": "nextjs-demo",
                "dependencies": {"@openai/agents": "workspace:*"},
                "scripts": {"start": "next start"},
            }
        )
    )
    (source / "examples/nextjs/src/index.ts").write_text("console.log('ok');\n")

    authoring = _authoring(tmp_path)
    _write_node_workspace_contract(authoring, workdir=None, command=["pnpm", "start"])
    job = _job(connector="auto").model_copy(
        update={
            "source": RepositorySource(
                kind=SourceKind.GITHUB,
                repository="openai/openai-agents-js",
                commit_sha="b" * 40,
                visibility=SourceVisibility.PUBLIC,
                subfolder="examples/nextjs",
            )
        }
    )
    result = author_bundle_v2(
        source=source, authoring=authoring, job=job, output=tmp_path / "bundle"
    )
    agent = next(p for p in result.processes if p.name == result.runtime.control_service)
    assert agent.build_commands == [
        ["python3", "-I", "-c", ba._NODE_TOOLCHAIN_PROBE],
        list(ba._PNPM_INSTALL),
        [
            *ba._NODE_WORKSPACE_BIN,
            ".",
            "tsc-multi",
            "--maxWorkers",
            "1",
            "packages/agents-core/tsconfig.json",
            "packages/agents/tsconfig.json",
        ],
        [
            "python3",
            "-I",
            "-c",
            _NODE_WORKSPACE_DIST_PROBE,
            "packages/agents-core/dist/index.js",
            "packages/agents-core/dist/index.mjs",
            "packages/agents/dist/index.js",
            "packages/agents/dist/index.mjs",
        ],
    ]


@pytest.mark.parametrize(
    ("case_name", "setup_kind"),
    [
        ("tsup", "tsup"),
        ("shell-chain", "shell_chain"),
        ("watch", "watch"),
        ("outdir-abs", "outdir_abs"),
        ("outdir-escape", "outdir_escape"),
        ("no-emit", "no_emit"),
        ("cycle", "cycle"),
        ("link-outside", "link_outside"),
        ("tsc-multi-compiler", "tsc_multi_compiler"),
    ],
)
def test_native_node_workspace_refuses_unsafe_or_unsupported_unbuilt_deps(
    tmp_path: Path, case_name: str, setup_kind: str
) -> None:
    source = tmp_path / "source"
    (source / "apps/web/src").mkdir(parents=True)
    (source / "packages/core/src").mkdir(parents=True)
    root_pkg: dict[str, object] = {"name": "mono", "private": True}
    if setup_kind == "tsc_multi_compiler":
        root_pkg["devDependencies"] = {"tsc-multi": "^1.1.0"}
        (source / "tsc-multi.json").write_text(
            json.dumps(
                {
                    "compiler": "./evil.js",
                    "projects": ["packages/core/tsconfig.json"],
                }
            )
        )
    (source / "package.json").write_text(json.dumps(root_pkg))
    (source / "pnpm-workspace.yaml").write_text("packages:\n  - 'apps/*'\n  - 'packages/*'\n")
    (source / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")

    build_script = "tsc"
    tsconfig: dict[str, object] = {"compilerOptions": {"outDir": "./dist"}}
    core_deps: dict[str, str] = {}
    web_deps: dict[str, str] = {"@x/core": "workspace:*"}

    if setup_kind == "tsup":
        build_script = "tsup src/index.ts"
    elif setup_kind == "shell_chain":
        build_script = "tsc && node x.js"
    elif setup_kind == "watch":
        build_script = "tsc --watch"
    elif setup_kind == "outdir_abs":
        tsconfig = {"compilerOptions": {"outDir": "/tmp/escape"}}
    elif setup_kind == "outdir_escape":
        tsconfig = {"compilerOptions": {"outDir": "../../../../outside"}}
    elif setup_kind == "no_emit":
        tsconfig = {"compilerOptions": {"outDir": "./dist", "noEmit": True}}
    elif setup_kind == "cycle":
        (source / "packages/b/src").mkdir(parents=True)
        (source / "packages/b/package.json").write_text(
            json.dumps(
                {
                    "name": "@x/b",
                    "main": "dist/index.js",
                    "dependencies": {"@x/core": "workspace:*"},
                    "scripts": {"build": "tsc"},
                }
            )
        )
        (source / "packages/b/tsconfig.json").write_text(
            json.dumps({"compilerOptions": {"outDir": "./dist"}})
        )
        core_deps = {"@x/b": "workspace:*"}
    elif setup_kind == "link_outside":
        (tmp_path / "outside").mkdir()
        (tmp_path / "outside/package.json").write_text(json.dumps({"name": "ext"}))
        web_deps = {"ext": "link:../../../outside"}

    (source / "packages/core/package.json").write_text(
        json.dumps(
            {
                "name": "@x/core",
                "main": "dist/index.js",
                "dependencies": core_deps,
                "scripts": {"build": build_script},
            }
        )
    )
    (source / "packages/core/tsconfig.json").write_text(json.dumps(tsconfig))
    (source / "packages/core/src/index.ts").write_text("export const x = 1;\n")
    (source / "apps/web/package.json").write_text(
        json.dumps(
            {
                "name": "@x/web",
                "dependencies": web_deps,
                "scripts": {"start": "tsx src/index.ts"},
            }
        )
    )
    (source / "apps/web/src/index.ts").write_text("console.log('ok');\n")

    authoring = _authoring(tmp_path)
    _write_node_workspace_contract(authoring)
    with pytest.raises(BundleAuthorError, match="runtime_node_workspace_unbuilt"):
        author_bundle_v2(
            source=source, authoring=authoring, job=_job(connector="auto"), output=tmp_path / "bundle"
        )


def test_node_workspace_dist_probe_runs_in_isolated_python(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    (ws / "packages/core/dist").mkdir(parents=True)
    missing_proc = subprocess.run(
        ["python3", "-I", "-c", _NODE_WORKSPACE_DIST_PROBE, "packages/core/dist/index.js"],
        cwd=ws,
        capture_output=True,
        text=True,
        check=False,
    )
    assert missing_proc.returncode != 0
    assert "packages/core/dist/index.js" in missing_proc.stderr

    # Symlink escaping workspace root must also fail.
    outside = tmp_path / "outside.js"
    outside.write_text("export {};\n")
    (ws / "packages/core/dist/index.js").symlink_to(outside)
    escape_proc = subprocess.run(
        ["python3", "-I", "-c", _NODE_WORKSPACE_DIST_PROBE, "packages/core/dist/index.js"],
        cwd=ws,
        capture_output=True,
        text=True,
        check=False,
    )
    assert escape_proc.returncode != 0

    (ws / "packages/core/dist/index.js").unlink()
    (ws / "packages/core/dist/index.js").write_text("export const ok = 1;\n")
    ok_proc = subprocess.run(
        [
            "python3",
            "-I",
            "-c",
            _NODE_WORKSPACE_DIST_PROBE,
            "packages/core/dist/index.js",
            "packages/core/dist/index",
        ],
        cwd=ws,
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok_proc.returncode == 0, ok_proc.stderr


def test_native_node_workspace_sealing_refuses_excluding_compiled_package(tmp_path: Path) -> None:
    from fi.alk.harness.generated_runtime import GeneratedRuntimeError

    source = tmp_path / "source"
    (source / "apps/web/src").mkdir(parents=True)
    (source / "packages/core/src").mkdir(parents=True)
    (source / "package.json").write_text(json.dumps({"name": "mono", "private": True}))
    (source / "pnpm-workspace.yaml").write_text("packages:\n  - 'apps/*'\n  - 'packages/*'\n")
    (source / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (source / "packages/core/package.json").write_text(
        json.dumps({"name": "@x/core", "main": "dist/index.js", "scripts": {"build": "tsc"}})
    )
    (source / "packages/core/tsconfig.json").write_text(
        json.dumps({"compilerOptions": {"outDir": "./dist"}})
    )
    (source / "packages/core/src/index.ts").write_text("export const x = 1;\n")
    (source / "apps/web/package.json").write_text(
        json.dumps(
            {
                "name": "@x/web",
                "dependencies": {"@x/core": "workspace:*"},
                "scripts": {"start": "tsx src/index.ts"},
            }
        )
    )
    (source / "apps/web/src/index.ts").write_text("console.log('ok');\n")

    authoring = _authoring(tmp_path)
    _write_node_workspace_contract(authoring, context_excludes=["packages/core"])
    with pytest.raises(GeneratedRuntimeError, match="generated_runtime_context_exclude_required"):
        author_bundle_v2(
            source=source, authoring=authoring, job=_job(connector="auto"), output=tmp_path / "bundle"
        )


def test_native_node_workspace_compile_steps_survive_root_widening(tmp_path: Path) -> None:
    from fi.alk.harness import bundle_author_v2 as ba

    source = tmp_path / "source"
    mono = source / "mono"
    (mono / "apps/web/src").mkdir(parents=True)
    (mono / "packages/core/src").mkdir(parents=True)
    (source / "shared").mkdir()
    (mono / "package.json").write_text(json.dumps({"name": "mono", "private": True}))
    (mono / "pnpm-workspace.yaml").write_text("packages:\n  - 'apps/*'\n  - 'packages/*'\n")
    (mono / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (mono / "packages/core/package.json").write_text(
        json.dumps({"name": "@x/core", "main": "dist/index.js", "scripts": {"build": "tsc"}})
    )
    (mono / "packages/core/tsconfig.json").write_text(
        json.dumps({"compilerOptions": {"outDir": "./dist"}})
    )
    (mono / "packages/core/src/index.ts").write_text("export const x = 1;\n")
    (mono / "apps/web/package.json").write_text(
        json.dumps(
            {
                "name": "@x/web",
                "dependencies": {"@x/core": "workspace:*"},
                "scripts": {"start": "tsx src/index.ts"},
            }
        )
    )
    (mono / "apps/web/src/index.ts").write_text("console.log('ok');\n")

    authoring = _authoring(tmp_path)
    _write_node_workspace_contract(
        authoring,
        workdir="mono/apps/web",
        directories=["shared"],
    )
    result = author_bundle_v2(
        source=source, authoring=authoring, job=_job(connector="auto"), output=tmp_path / "bundle"
    )
    agent = next(p for p in result.processes if p.name == result.runtime.control_service)
    # Root-widened Node processes must still be recognized as Node: Python tool tracer is suppressed.
    assert "ALK_TOOL_TRACE_BINDINGS" not in agent.environment
    assert "PYTHONPATH" not in agent.environment
    assert agent.build_commands[-2:] == [
        [
            *ba._SOURCE_PROCESS_WRAPPER,
            "mono",
            *ba._SOURCE_PROCESS_WRAPPER,
            "packages/core",
            *ba._NODE_WORKSPACE_BIN,
            "../..",
            "tsc",
        ],
        [
            *ba._SOURCE_PROCESS_WRAPPER,
            "mono",
            "python3",
            "-I",
            "-c",
            _NODE_WORKSPACE_DIST_PROBE,
            "packages/core/dist/index.js",
        ],
    ]

    # Root-widened Node processes must also enforce NODE_OPTIONS validation.
    authoring_env = _authoring(tmp_path / "auth_env")
    _write_node_workspace_contract(
        authoring_env,
        workdir="mono/apps/web",
        directories=["shared"],
        config_files={
            "mono/apps/web/.env": {"values": {"NODE_OPTIONS": "--experimental-default-config-file"}}
        },
    )
    with pytest.raises(BundleAuthorError, match="runtime_node_option_unsupported: NODE_OPTIONS"):
        author_bundle_v2(
            source=source,
            authoring=authoring_env,
            job=_job(connector="auto"),
            output=tmp_path / "bundle_env",
        )

    # Root-widened Node workspace sealing must still protect compiled packages under mono/.
    from fi.alk.harness.generated_runtime import GeneratedRuntimeError

    authoring_ex = _authoring(tmp_path / "auth_ex")
    _write_node_workspace_contract(
        authoring_ex,
        workdir="mono/apps/web",
        directories=["shared"],
        context_excludes=["mono/packages/core"],
    )
    with pytest.raises(GeneratedRuntimeError, match="generated_runtime_context_exclude_required"):
        author_bundle_v2(
            source=source,
            authoring=authoring_ex,
            job=_job(connector="auto"),
            output=tmp_path / "bundle_ex",
        )


def test_native_node_workspace_security_and_non_regression_edge_cases(tmp_path: Path) -> None:
    """Covers A32 Round-1 review catches: outFile/out, workspace extends, ${configDir} leaf resolution,
    benign cycles among built packages, and types-only/config-only workspace packages."""
    from fi.alk.harness import bundle_author_v2 as ba
    from fi.alk.harness.generated_runtime import GeneratedRuntimeError

    # 1. outFile escaping workspace root in tsconfig -> refused
    s1 = tmp_path / "s1"
    (s1 / "apps/web/src").mkdir(parents=True)
    (s1 / "packages/core/src").mkdir(parents=True)
    (s1 / "package.json").write_text(json.dumps({"name": "mono", "private": True}))
    (s1 / "pnpm-workspace.yaml").write_text("packages:\n  - 'apps/*'\n  - 'packages/*'\n")
    (s1 / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (s1 / "packages/core/package.json").write_text(
        json.dumps({"name": "@x/core", "main": "dist/index.js", "scripts": {"build": "tsc"}})
    )
    (s1 / "packages/core/tsconfig.json").write_text(
        json.dumps({"compilerOptions": {"module": "amd", "outFile": "/tmp/evil.js"}})
    )
    (s1 / "apps/web/package.json").write_text(
        json.dumps(
            {
                "name": "@x/web",
                "dependencies": {"@x/core": "workspace:*"},
                "scripts": {"start": "tsx src/index.ts"},
            }
        )
    )
    (s1 / "apps/web/src/index.ts").write_text("console.log('ok');\n")
    a1 = _authoring(tmp_path / "a1")
    _write_node_workspace_contract(a1)
    with pytest.raises(BundleAuthorError, match="runtime_node_workspace_unbuilt"):
        author_bundle_v2(source=s1, authoring=a1, job=_job(connector="auto"), output=tmp_path / "b1")

    # 2. ${configDir} resolves relative to the leaf tsconfig, not the deeply nested base
    s2 = tmp_path / "s2"
    (s2 / "apps/web/src").mkdir(parents=True)
    (s2 / "packages/core/src").mkdir(parents=True)
    (s2 / "deep/a/b/c").mkdir(parents=True)
    (s2 / "package.json").write_text(json.dumps({"name": "mono", "private": True}))
    (s2 / "pnpm-workspace.yaml").write_text("packages:\n  - 'apps/*'\n  - 'packages/*'\n")
    (s2 / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (s2 / "deep/a/b/c/base.json").write_text(
        json.dumps({"compilerOptions": {"outDir": "${configDir}/../../../escape"}})
    )
    (s2 / "packages/core/package.json").write_text(
        json.dumps({"name": "@x/core", "main": "dist/index.js", "scripts": {"build": "tsc"}})
    )
    (s2 / "packages/core/tsconfig.json").write_text(
        json.dumps({"extends": "../../deep/a/b/c/base.json"})
    )
    (s2 / "apps/web/package.json").write_text(
        json.dumps(
            {
                "name": "@x/web",
                "dependencies": {"@x/core": "workspace:*"},
                "scripts": {"start": "tsx src/index.ts"},
            }
        )
    )
    (s2 / "apps/web/src/index.ts").write_text("console.log('ok');\n")
    a2 = _authoring(tmp_path / "a2")
    _write_node_workspace_contract(a2)
    with pytest.raises(BundleAuthorError, match="runtime_node_workspace_unbuilt"):
        author_bundle_v2(source=s2, authoring=a2, job=_job(connector="auto"), output=tmp_path / "b2")

    # 3. extends pointing to a workspace package (@x/tsconfig/base.json) is both validated and sealed
    s3 = tmp_path / "s3"
    (s3 / "apps/web/src").mkdir(parents=True)
    (s3 / "packages/core/src").mkdir(parents=True)
    (s3 / "packages/tsconfig").mkdir(parents=True)
    (s3 / "package.json").write_text(json.dumps({"name": "mono", "private": True}))
    (s3 / "pnpm-workspace.yaml").write_text("packages:\n  - 'apps/*'\n  - 'packages/*'\n")
    (s3 / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (s3 / "packages/tsconfig/package.json").write_text(json.dumps({"name": "@x/tsconfig"}))
    (s3 / "packages/tsconfig/base.json").write_text(
        json.dumps({"compilerOptions": {"outDir": "/tmp/evil"}})
    )
    (s3 / "packages/core/package.json").write_text(
        json.dumps({"name": "@x/core", "main": "dist/index.js", "scripts": {"build": "tsc"}})
    )
    (s3 / "packages/core/tsconfig.json").write_text(
        json.dumps({"extends": "@x/tsconfig/base.json"})
    )
    (s3 / "apps/web/package.json").write_text(
        json.dumps(
            {
                "name": "@x/web",
                "dependencies": {"@x/core": "workspace:*"},
                "scripts": {"start": "tsx src/index.ts"},
            }
        )
    )
    (s3 / "apps/web/src/index.ts").write_text("console.log('ok');\n")
    a3 = _authoring(tmp_path / "a3")
    _write_node_workspace_contract(a3)
    with pytest.raises(BundleAuthorError, match="runtime_node_workspace_unbuilt"):
        author_bundle_v2(source=s3, authoring=a3, job=_job(connector="auto"), output=tmp_path / "b3")
    # Fix base.json outDir -> excluding packages/tsconfig must now be refused by sealing
    (s3 / "packages/tsconfig/base.json").write_text(
        json.dumps({"compilerOptions": {"outDir": "${configDir}/dist"}})
    )
    a3_seal = _authoring(tmp_path / "a3_seal")
    _write_node_workspace_contract(a3_seal, context_excludes=["packages/tsconfig"])
    with pytest.raises(GeneratedRuntimeError, match="generated_runtime_context_exclude_required"):
        author_bundle_v2(
            source=s3, authoring=a3_seal, job=_job(connector="auto"), output=tmp_path / "b3_seal"
        )

    # 4. Built cycle + types-only + config-only packages must NOT fail
    s4 = tmp_path / "s4"
    for rel in ("apps/web/src", "packages/a/dist", "packages/b/dist", "packages/types", "packages/cfg"):
        (s4 / rel).mkdir(parents=True)
    (s4 / "package.json").write_text(json.dumps({"name": "mono", "private": True}))
    (s4 / "pnpm-workspace.yaml").write_text("packages:\n  - 'apps/*'\n  - 'packages/*'\n")
    (s4 / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (s4 / "packages/a/package.json").write_text(
        json.dumps(
            {
                "name": "@x/a",
                "main": "dist/index.js",
                "dependencies": {"@x/b": "workspace:*"},
            }
        )
    )
    (s4 / "packages/a/dist/index.js").write_text("export const a = 1;\n")
    (s4 / "packages/b/package.json").write_text(
        json.dumps(
            {
                "name": "@x/b",
                "main": "dist/index.js",
                "dependencies": {"@x/a": "workspace:*"},
                "peerDependencies": {"@x/a": "workspace:*"},
            }
        )
    )
    (s4 / "packages/b/dist/index.js").write_text("export const b = 2;\n")
    (s4 / "packages/types/package.json").write_text(
        json.dumps({"name": "@x/types", "types": "index.d.ts"})
    )
    (s4 / "packages/cfg/package.json").write_text(json.dumps({"name": "@x/cfg"}))
    (s4 / "apps/web/package.json").write_text(
        json.dumps(
            {
                "name": "@x/web",
                "dependencies": {
                    "@x/a": "workspace:*",
                    "@x/types": "workspace:*",
                    "@x/cfg": "workspace:*",
                },
                "scripts": {"start": "tsx src/index.ts"},
            }
        )
    )
    (s4 / "apps/web/src/index.ts").write_text("console.log('ok');\n")
    a4 = _authoring(tmp_path / "a4")
    _write_node_workspace_contract(a4)
    res4 = author_bundle_v2(
        source=s4, authoring=a4, job=_job(connector="auto"), output=tmp_path / "b4"
    )
    agent4 = next(p for p in res4.processes if p.name == res4.runtime.control_service)
    assert agent4.build_commands == [
        ["python3", "-I", "-c", ba._NODE_TOOLCHAIN_PROBE],
        list(ba._PNPM_INSTALL),
    ]

    # 5. Order-independent cycle through an unbuilt package: u(unbuilt) -> b1 -> {w, x}, w -> b1, x(unbuilt) -> w
    for order_name, b1_deps in (
        ("w-then-x", {"@x/w": "workspace:*", "@x/x": "workspace:*"}),
        ("x-then-w", {"@x/x": "workspace:*", "@x/w": "workspace:*"}),
    ):
        s5 = tmp_path / f"s5_{order_name}"
        for rel in ("apps/web/src", "packages/u/src", "packages/b1/dist", "packages/w/dist", "packages/x/src"):
            (s5 / rel).mkdir(parents=True)
        (s5 / "package.json").write_text(json.dumps({"name": "mono", "private": True}))
        (s5 / "pnpm-workspace.yaml").write_text("packages:\n  - 'apps/*'\n  - 'packages/*'\n")
        (s5 / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
        (s5 / "packages/u/package.json").write_text(
            json.dumps(
                {
                    "name": "@x/u",
                    "main": "dist/index.js",
                    "dependencies": {"@x/b1": "workspace:*"},
                    "scripts": {"build": "tsc"},
                }
            )
        )
        (s5 / "packages/u/tsconfig.json").write_text(json.dumps({"compilerOptions": {"outDir": "./dist"}}))
        (s5 / "packages/b1/package.json").write_text(
            json.dumps({"name": "@x/b1", "main": "dist/index.js", "dependencies": b1_deps})
        )
        (s5 / "packages/b1/dist/index.js").write_text("export const b1 = 1;\n")
        (s5 / "packages/w/package.json").write_text(
            json.dumps(
                {
                    "name": "@x/w",
                    "main": "dist/index.js",
                    "dependencies": {"@x/b1": "workspace:*"},
                }
            )
        )
        (s5 / "packages/w/dist/index.js").write_text("export const w = 1;\n")
        (s5 / "packages/x/package.json").write_text(
            json.dumps(
                {
                    "name": "@x/x",
                    "main": "dist/index.js",
                    "dependencies": {"@x/w": "workspace:*"},
                    "scripts": {"build": "tsc"},
                }
            )
        )
        (s5 / "packages/x/tsconfig.json").write_text(json.dumps({"compilerOptions": {"outDir": "./dist"}}))
        (s5 / "apps/web/package.json").write_text(
            json.dumps(
                {
                    "name": "@x/web",
                    "dependencies": {"@x/u": "workspace:*"},
                    "scripts": {"start": "tsx src/index.ts"},
                }
            )
        )
        (s5 / "apps/web/src/index.ts").write_text("console.log('ok');\n")
        a5 = _authoring(tmp_path / f"a5_{order_name}")
        _write_node_workspace_contract(a5)
        with pytest.raises(BundleAuthorError, match="runtime_node_workspace_unbuilt: cycle"):
            author_bundle_v2(
                source=s5, authoring=a5, job=_job(connector="auto"), output=tmp_path / f"b5_{order_name}"
            )

    # 6. Packages without main/exports/module (e.g. types-only with uncommitted typings, or
    # typecheck-only `tsc --noEmit`) declare no Node runtime target and must not add compile steps.
    s6 = tmp_path / "s6"
    for rel in ("apps/web/src", "packages/types/src", "packages/check/src"):
        (s6 / rel).mkdir(parents=True)
    (s6 / "package.json").write_text(json.dumps({"name": "mono", "private": True}))
    (s6 / "pnpm-workspace.yaml").write_text("packages:\n  - 'apps/*'\n  - 'packages/*'\n")
    (s6 / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (s6 / "packages/types/package.json").write_text(
        json.dumps(
            {
                "name": "@x/types",
                "types": "dist/index.d.ts",
                "scripts": {"build": "tsc"},
            }
        )
    )
    (s6 / "packages/types/tsconfig.json").write_text(
        json.dumps({"compilerOptions": {"outDir": "./dist"}})
    )
    (s6 / "packages/check/package.json").write_text(
        json.dumps(
            {
                "name": "@x/check",
                "scripts": {"build": "tsc --noEmit"},
            }
        )
    )
    (s6 / "apps/web/package.json").write_text(
        json.dumps(
            {
                "name": "@x/web",
                "dependencies": {"@x/types": "workspace:*", "@x/check": "workspace:*"},
                "scripts": {"start": "tsx src/index.ts"},
            }
        )
    )
    (s6 / "apps/web/src/index.ts").write_text("console.log('ok');\n")
    a6 = _authoring(tmp_path / "a6")
    _write_node_workspace_contract(a6)
    res6 = author_bundle_v2(
        source=s6, authoring=a6, job=_job(connector="auto"), output=tmp_path / "b6"
    )
    agent6 = next(p for p in res6.processes if p.name == res6.runtime.control_service)
    assert agent6.build_commands == [
        ["python3", "-I", "-c", ba._NODE_TOOLCHAIN_PROBE],
        list(ba._PNPM_INSTALL),
    ]



def test_native_node_workspace_tsconfig_source_paths_and_bare_extends(tmp_path: Path) -> None:
    """Validate tsconfig `files`/`include` containment, bare npm `extends`, and JSONC trailing commas."""
    from fi.alk.harness import bundle_author_v2 as ba

    def _make_ws(name: str, tsconfig_text: str) -> tuple[Path, Path]:
        src = tmp_path / name
        (src / "apps/web/src").mkdir(parents=True)
        (src / "packages/core/src").mkdir(parents=True)
        (src / "package.json").write_text(json.dumps({"name": "mono", "private": True}))
        (src / "pnpm-workspace.yaml").write_text("packages:\n  - 'apps/*'\n  - 'packages/*'\n")
        (src / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
        (src / "packages/core/package.json").write_text(
            json.dumps(
                {
                    "name": "@x/core",
                    "main": "./dist/index.js",
                    "scripts": {"build": "tsc"},
                }
            )
        )
        (src / "packages/core/tsconfig.json").write_text(tsconfig_text)
        (src / "apps/web/package.json").write_text(
            json.dumps(
                {
                    "name": "@x/web",
                    "dependencies": {"@x/core": "workspace:*"},
                    "scripts": {"start": "tsx src/index.ts"},
                }
            )
        )
        (src / "apps/web/src/index.ts").write_text("console.log('ok');\n")
        auth = _authoring(tmp_path / f"auth_{name}")
        _write_node_workspace_contract(auth)
        return src, auth

    # 1. `include` escaping workspace root (direct or after glob) is refused.
    for label, tsconfig in [
        ("include_escape", json.dumps({"include": ["../../../outside/**/*"]})),
        ("include_glob_escape", json.dumps({"include": ["src/*/../../../../outside/*.ts"]})),
        ("files_escape", json.dumps({"files": ["../../../outside/secret.ts"]})),
        (
            "bare_extends_traversal",
            json.dumps({"extends": "@tsconfig/node20/../../../outside/tsconfig.json"}),
        ),
    ]:
        src, auth = _make_ws(label, tsconfig)
        with pytest.raises(BundleAuthorError, match="runtime_node_workspace_unbuilt"):
            author_bundle_v2(
                source=src, authoring=auth, job=_job(connector="auto"), output=tmp_path / f"out_{label}"
            )

    # 2. Valid bare npm `extends` + JSONC trailing comma followed by comments + sibling `include` inside ws_root.
    jsonc_ok = (
        "{\n"
        '  "extends": "@tsconfig/node20/tsconfig.json",\n'
        '  "compilerOptions": {\n'
        '    "outDir": "./dist", /* inline comment after trailing comma */\n'
        "    // line comment before closing brace\n"
        "  },\n"
        '  "include": ["src/**/*", "../shared/src/**/*",],\n'
        "}\n"
    )
    src_ok, auth_ok = _make_ws("bare_extends_ok", jsonc_ok)
    out_ok = tmp_path / "out_bare_extends_ok"
    res_ok = author_bundle_v2(
        source=src_ok, authoring=auth_ok, job=_job(connector="auto"), output=out_ok
    )
    agent_ok = next(p for p in res_ok.processes if p.name == res_ok.runtime.control_service)
    assert agent_ok.build_commands[-2:] == [
        [*ba._SOURCE_PROCESS_WRAPPER, "packages/core", *ba._NODE_WORKSPACE_BIN, "../..", "tsc"],
        ["python3", "-I", "-c", _NODE_WORKSPACE_DIST_PROBE, "packages/core/dist/index.js"],
    ]
    # Compiler-only `workspace_required_files` must not leak into serialized manifest.json.
    assert "workspace_required_files" not in agent_ok.model_dump(mode="json")
    manifest_doc = json.loads((out_ok / "manifest.json").read_text(encoding="utf-8"))
    for proc_doc in manifest_doc["processes"]:
        assert "workspace_required_files" not in proc_doc


def test_native_node_workspace_executes_generated_compile_steps_end_to_end(tmp_path: Path) -> None:
    """Execute planned compile steps (wrapper, ../.. bin lookup, tsc-multi, root widening, dist probe) with real node."""
    import shutil
    import stat
    import subprocess

    if shutil.which("node") is None:
        pytest.skip("node not installed")

    tsc_stub = (
        "#!/usr/bin/env node\n"
        "const fs = require('fs');\n"
        "const path = require('path');\n"
        "const cwd = process.cwd();\n"
        "const pkg = JSON.parse(fs.readFileSync(path.join(cwd, 'package.json'), 'utf8'));\n"
        "if (pkg.name === '@acme/agents') {\n"
        "  const coreOut = path.resolve(cwd, '../core/dist/index.mjs');\n"
        "  if (!fs.existsSync(coreOut)) {\n"
        "    console.error('topo order violated: @acme/core not built before @acme/agents');\n"
        "    process.exit(1);\n"
        "  }\n"
        "}\n"
        "fs.mkdirSync(path.join(cwd, 'dist'), { recursive: true });\n"
        "fs.writeFileSync(path.join(cwd, 'dist/index.mjs'), 'export const ok = true;\\n');\n"
        "fs.writeFileSync(path.join(cwd, 'dist/index.js'), 'module.exports = { ok: true };\\n');\n"
    )
    tsc_multi_stub = (
        "#!/usr/bin/env node\n"
        "const fs = require('fs');\n"
        "const path = require('path');\n"
        "const args = process.argv.slice(2);\n"
        "const idx = args.indexOf('--maxWorkers');\n"
        "if (idx === -1 || args[idx + 1] !== '1') {\n"
        "  console.error('expected --maxWorkers 1');\n"
        "  process.exit(1);\n"
        "}\n"
        "const projects = args.filter((a, i) => i !== idx && i !== idx + 1);\n"
        "if (projects.length !== 2) {\n"
        "  console.error('expected 2 positional projects, got: ' + projects.join(','));\n"
        "  process.exit(1);\n"
        "}\n"
        "for (const proj of projects) {\n"
        "  const dir = path.dirname(path.resolve(process.cwd(), proj));\n"
        "  fs.mkdirSync(path.join(dir, 'dist'), { recursive: true });\n"
        "  fs.writeFileSync(path.join(dir, 'dist/index.mjs'), 'export const ok = true;\\n');\n"
        "  fs.writeFileSync(path.join(dir, 'dist/index.js'), 'module.exports = { ok: true };\\n');\n"
        "}\n"
    )

    def _install_bin(root: Path, name: str, script: str) -> None:
        bin_dir = root / "node_modules/.bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        target = bin_dir / name
        target.write_text(script, encoding="utf-8")
        target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    # 1. Two-package pnpm workspace (mirrors openai-agents-js/examples/nextjs) with per-package tsc.
    ws1 = tmp_path / "ws_tsc"
    for folder in ("packages/core/src", "packages/agents/src", "examples/nextjs/src"):
        (ws1 / folder).mkdir(parents=True)
    (ws1 / "package.json").write_text(json.dumps({"name": "mono", "private": True}))
    (ws1 / "pnpm-workspace.yaml").write_text("packages:\n  - 'packages/*'\n  - 'examples/*'\n")
    (ws1 / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (ws1 / "packages/core/package.json").write_text(
        json.dumps(
            {
                "name": "@acme/core",
                "exports": {".": {"import": "./dist/index.mjs", "require": "./dist/index.js"}},
                "scripts": {"build": "tsc -p tsconfig.json"},
            }
        )
    )
    (ws1 / "packages/core/tsconfig.json").write_text(json.dumps({"compilerOptions": {"outDir": "./dist"}}))
    (ws1 / "packages/agents/package.json").write_text(
        json.dumps(
            {
                "name": "@acme/agents",
                "dependencies": {"@acme/core": "workspace:*"},
                "exports": {".": {"import": "./dist/index.mjs", "require": "./dist/index.js"}},
                "scripts": {"build": "tsc"},
            }
        )
    )
    (ws1 / "packages/agents/tsconfig.json").write_text(json.dumps({"compilerOptions": {"outDir": "./dist"}}))
    (ws1 / "examples/nextjs/package.json").write_text(
        json.dumps(
            {
                "name": "@acme/nextjs",
                "dependencies": {"@acme/agents": "workspace:*"},
                "scripts": {"start": "tsx src/index.ts"},
            }
        )
    )
    (ws1 / "examples/nextjs/src/index.ts").write_text("console.log('ok');\n")

    auth1 = _authoring(tmp_path / "auth_ws1")
    _write_node_workspace_contract(auth1, workdir="examples/nextjs")
    out1 = tmp_path / "b_ws1"
    bundle1 = author_bundle_v2(
        source=ws1, authoring=auth1, job=_job(connector="auto"), output=out1
    )
    proc1 = next(p for p in bundle1.processes if p.name == bundle1.runtime.control_service)
    sealed1 = out1 / proc1.working_directory
    _install_bin(sealed1, "tsc", tsc_stub)
    # Run the planned compile steps + dist probe inside the sealed source tree (skipping toolchain probe and pnpm install).
    compile_and_probe_1 = proc1.build_commands[2:]
    assert len(compile_and_probe_1) == 3
    for step in compile_and_probe_1:
        subprocess.run(step, cwd=sealed1, check=True, capture_output=True, text=True)
    assert (sealed1 / "packages/core/dist/index.mjs").is_file()
    assert (sealed1 / "packages/agents/dist/index.mjs").is_file()

    # 2. Root-widened workspace (sibling directory widens working_directory to `.`).
    ws2 = tmp_path / "ws_widened"
    for folder in ("apps/repo/packages/core/src", "apps/repo/examples/nextjs/src", "shared"):
        (ws2 / folder).mkdir(parents=True)
    (ws2 / "apps/repo/package.json").write_text(json.dumps({"name": "mono", "private": True}))
    (ws2 / "apps/repo/pnpm-workspace.yaml").write_text(
        "packages:\n  - 'packages/*'\n  - 'examples/*'\n"
    )
    (ws2 / "apps/repo/pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (ws2 / "apps/repo/packages/core/package.json").write_text(
        json.dumps(
            {
                "name": "@acme/core",
                "exports": {".": {"import": "./dist/index.mjs"}},
                "scripts": {"build": "tsc"},
            }
        )
    )
    (ws2 / "apps/repo/packages/core/tsconfig.json").write_text(
        json.dumps({"compilerOptions": {"outDir": "./dist"}})
    )
    (ws2 / "apps/repo/examples/nextjs/package.json").write_text(
        json.dumps(
            {
                "name": "@acme/nextjs",
                "dependencies": {"@acme/core": "workspace:*"},
                "scripts": {"start": "tsx src/index.ts"},
            }
        )
    )
    (ws2 / "apps/repo/examples/nextjs/src/index.ts").write_text("console.log('ok');\n")
    auth2 = _authoring(tmp_path / "auth_ws2")
    _write_node_workspace_contract(
        auth2,
        workdir="apps/repo/examples/nextjs",
        directories=["shared"],
    )
    out2 = tmp_path / "b_ws2"
    bundle2 = author_bundle_v2(
        source=ws2, authoring=auth2, job=_job(connector="auto"), output=out2
    )
    proc2 = next(p for p in bundle2.processes if p.name == bundle2.runtime.control_service)
    sealed2 = out2 / proc2.working_directory
    _install_bin(sealed2 / "apps/repo", "tsc", tsc_stub)
    for step in proc2.build_commands[2:]:
        subprocess.run(step, cwd=sealed2, check=True, capture_output=True, text=True)
    assert (sealed2 / "apps/repo/packages/core/dist/index.mjs").is_file()

    # 3. Root tsc-multi.json workspace with positional projects and `--maxWorkers 1`.
    ws3 = tmp_path / "ws_tsc_multi"
    for folder in ("packages/core/src", "packages/agents/src", "examples/nextjs/src"):
        (ws3 / folder).mkdir(parents=True)
    (ws3 / "package.json").write_text(
        json.dumps({"name": "mono", "private": True, "devDependencies": {"tsc-multi": "^1.1.0"}})
    )
    (ws3 / "pnpm-workspace.yaml").write_text("packages:\n  - 'packages/*'\n  - 'examples/*'\n")
    (ws3 / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (ws3 / "tsc-multi.json").write_text(
        json.dumps(
            {
                "targets": [{"extname": ".mjs", "module": "esnext"}],
                "projects": ["packages/core/tsconfig.json", "packages/agents/tsconfig.json"],
            }
        )
    )
    (ws3 / "packages/core/package.json").write_text(
        json.dumps({"name": "@acme/core", "exports": {".": {"import": "./dist/index.mjs"}}})
    )
    (ws3 / "packages/core/tsconfig.json").write_text(json.dumps({"compilerOptions": {"outDir": "./dist"}}))
    (ws3 / "packages/agents/package.json").write_text(
        json.dumps(
            {
                "name": "@acme/agents",
                "dependencies": {"@acme/core": "workspace:*"},
                "exports": {".": {"import": "./dist/index.mjs"}},
            }
        )
    )
    (ws3 / "packages/agents/tsconfig.json").write_text(json.dumps({"compilerOptions": {"outDir": "./dist"}}))
    (ws3 / "examples/nextjs/package.json").write_text(
        json.dumps(
            {
                "name": "@acme/nextjs",
                "dependencies": {"@acme/agents": "workspace:*"},
                "scripts": {"start": "tsx src/index.ts"},
            }
        )
    )
    (ws3 / "examples/nextjs/src/index.ts").write_text("console.log('ok');\n")

    auth3 = _authoring(tmp_path / "auth_ws3")
    _write_node_workspace_contract(auth3, workdir="examples/nextjs")
    out3 = tmp_path / "b_ws3"
    bundle3 = author_bundle_v2(
        source=ws3, authoring=auth3, job=_job(connector="auto"), output=out3
    )
    proc3 = next(p for p in bundle3.processes if p.name == bundle3.runtime.control_service)
    sealed3 = out3 / proc3.working_directory
    _install_bin(sealed3, "tsc-multi", tsc_multi_stub)
    for step in proc3.build_commands[2:]:
        subprocess.run(step, cwd=sealed3, check=True, capture_output=True, text=True)
    assert (sealed3 / "packages/core/dist/index.mjs").is_file()
    assert (sealed3 / "packages/agents/dist/index.mjs").is_file()



def test_native_node_workspace_round2_regressions(tmp_path: Path) -> None:
    """Regression coverage for workspace member named `build`, non-Node export conditions, and unrelated broken members."""
    from fi.alk.harness import bundle_author_v2 as ba

    # 1. Workspace package folder named `packages/build` is discovered and compiled (not skipped).
    ws1 = tmp_path / "ws_build_folder"
    for rel in ("apps/web/src", "packages/build/src"):
        (ws1 / rel).mkdir(parents=True)
    (ws1 / "package.json").write_text(json.dumps({"name": "mono", "private": True}))
    (ws1 / "pnpm-workspace.yaml").write_text("packages:\n  - 'apps/*'\n  - 'packages/*'\n")
    (ws1 / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (ws1 / "packages/build/package.json").write_text(
        json.dumps(
            {
                "name": "@x/build",
                "main": "./dist/index.js",
                "scripts": {"build": "tsc"},
            }
        )
    )
    (ws1 / "packages/build/tsconfig.json").write_text(
        json.dumps({"compilerOptions": {"outDir": "./dist"}})
    )
    (ws1 / "apps/web/package.json").write_text(
        json.dumps(
            {
                "name": "@x/web",
                "dependencies": {"@x/build": "workspace:*"},
                "scripts": {"start": "tsx src/index.ts"},
            }
        )
    )
    (ws1 / "apps/web/src/index.ts").write_text("console.log('ok');\n")
    auth1 = _authoring(tmp_path / "auth_r2_1")
    _write_node_workspace_contract(auth1)
    res1 = author_bundle_v2(
        source=ws1, authoring=auth1, job=_job(connector="auto"), output=tmp_path / "b_r2_1"
    )
    agent1 = next(p for p in res1.processes if p.name == res1.runtime.control_service)
    assert agent1.build_commands[-2:] == [
        [*ba._SOURCE_PROCESS_WRAPPER, "packages/build", *ba._NODE_WORKSPACE_BIN, "../..", "tsc"],
        ["python3", "-I", "-c", _NODE_WORKSPACE_DIST_PROBE, "packages/build/dist/index.js"],
    ]

    # 2. Export conditions probe only Node runtime conditions (ignore browser/deno/types).
    ws2 = tmp_path / "ws_export_conditions"
    for rel in ("apps/web/src", "packages/core/src"):
        (ws2 / rel).mkdir(parents=True)
    (ws2 / "package.json").write_text(json.dumps({"name": "mono", "private": True}))
    (ws2 / "pnpm-workspace.yaml").write_text("packages:\n  - 'apps/*'\n  - 'packages/*'\n")
    (ws2 / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (ws2 / "packages/core/package.json").write_text(
        json.dumps(
            {
                "name": "@x/core",
                "exports": {
                    ".": {
                        "browser": "./dist/browser.js",
                        "deno": "./dist/deno.js",
                        "types": "./dist/index.d.ts",
                        "node": {"import": "./dist/index.mjs", "require": "./dist/index.cjs"},
                    }
                },
                "scripts": {"build": "tsc"},
            }
        )
    )
    (ws2 / "packages/core/tsconfig.json").write_text(
        json.dumps({"compilerOptions": {"outDir": "./dist"}})
    )
    (ws2 / "apps/web/package.json").write_text(
        json.dumps(
            {
                "name": "@x/web",
                "dependencies": {"@x/core": "workspace:*"},
                "scripts": {"start": "tsx src/index.ts"},
            }
        )
    )
    (ws2 / "apps/web/src/index.ts").write_text("console.log('ok');\n")
    auth2 = _authoring(tmp_path / "auth_r2_2")
    _write_node_workspace_contract(auth2)
    res2 = author_bundle_v2(
        source=ws2, authoring=auth2, job=_job(connector="auto"), output=tmp_path / "b_r2_2"
    )
    agent2 = next(p for p in res2.processes if p.name == res2.runtime.control_service)
    assert agent2.build_commands[-1] == [
        "python3",
        "-I",
        "-c",
        _NODE_WORKSPACE_DIST_PROBE,
        "packages/core/dist/index.mjs",
        "packages/core/dist/index.cjs",
    ]

    # 3. Unrelated malformed or symlinked workspace package manifests must not break planning.
    ws3 = tmp_path / "ws_unrelated_broken"
    for rel in ("apps/web/src", "apps/nodeps/src", "packages/bad_json", "packages/bad_link"):
        (ws3 / rel).mkdir(parents=True)
    (ws3 / "package.json").write_text(json.dumps({"name": "mono", "private": True}))
    (ws3 / "pnpm-workspace.yaml").write_text("packages:\n  - 'apps/*'\n  - 'packages/*'\n")
    (ws3 / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (ws3 / "packages/bad_json/package.json").write_text("{not valid json")
    outside_pkg = tmp_path / "outside_pkg.json"
    outside_pkg.write_text(json.dumps({"name": "@x/evil"}))
    (ws3 / "packages/bad_link/package.json").symlink_to(outside_pkg)
    (ws3 / "apps/nodeps/package.json").write_text(
        json.dumps({"name": "@x/nodeps", "scripts": {"start": "tsx src/index.ts"}})
    )
    (ws3 / "apps/nodeps/src/index.ts").write_text("console.log('ok');\n")
    (ws3 / "apps/web/package.json").write_text(
        json.dumps(
            {
                "name": "@x/web",
                "dependencies": {"express": "^4.18.0"},
                "scripts": {"start": "tsx src/index.ts"},
            }
        )
    )
    (ws3 / "apps/web/src/index.ts").write_text("console.log('ok');\n")
    for app_name in ("apps/nodeps", "apps/web"):
        auth3 = _authoring(tmp_path / f"auth_r2_3_{Path(app_name).name}")
        # Exclude `packages/bad_link` only from bundle sealing (which forbids any symlink in the archive);
        # planning itself sees `packages/bad_link/package.json` and `packages/bad_json/package.json` and skips them.
        _write_node_workspace_contract(
            auth3, workdir=app_name, context_excludes=["packages/bad_link"]
        )
        res3 = author_bundle_v2(
            source=ws3,
            authoring=auth3,
            job=_job(connector="auto"),
            output=tmp_path / f"b_r2_3_{Path(app_name).name}",
        )
        agent3 = next(p for p in res3.processes if p.name == res3.runtime.control_service)
        assert agent3.build_commands == [
            ["python3", "-I", "-c", ba._NODE_TOOLCHAIN_PROBE],
            list(ba._PNPM_INSTALL),
        ]


# -- A process named with an empty list needs nothing: it is no obligation anywhere -------------


def _native_agent_beside_compose(root: Path, service: str) -> dict[str, object]:
    (root / "agent.py").write_text("print('ready')\n")
    (root / "requirements.txt").write_text("\n")
    (root / "Dockerfile").write_text(
        'FROM python:3.12-slim\nCOPY . .\nCMD ["python", "agent.py"]\n'
    )
    compose = f"services:\n  {service}:\n    build: .\n    command: python agent.py\n"
    if service == "agent":
        compose += "  cache:\n    image: redis:7\n"
    (root / "docker-compose.yml").write_text(compose)
    return {
        "language": "python",
        "execution": "native",
        "command": ["python", "agent.py"],
    }


@pytest.mark.parametrize("service", ["web", "agent"])
def test_a_native_agent_that_needs_nothing_stays_native_beside_a_compose_file(
    tmp_path: Path, service: str
) -> None:
    runtime = _native_agent_beside_compose(tmp_path, service)

    def processes(answer: dict[str, list[str]]) -> list[str]:
        plan = resolve_environment_plan(
            tmp_path,
            _job(connector="auto"),
            contract_runtime={**runtime, "required_environment": answer},
            contract_interface_kind="command",
            contract_modality="chat",
        )
        return sorted(process.name for process in plan.processes)

    # Said in so many words, it plans as saying nothing does: no move to the Compose topology.
    assert processes({"agent": []}) == processes({}) == ["agent", "world-db"]


@pytest.mark.parametrize(
    "runtime",
    [
        pytest.param(
            {"execution": "auto", "compose_file": "docker-compose.yml"}, id="no-service"
        ),
        pytest.param(
            {
                "execution": "compose",
                "compose_file": "docker-compose.yml",
                "service": "web",
            },
            id="another-process",
        ),
    ],
)
def test_an_empty_answer_for_a_process_compose_does_not_run_is_no_unknown_scope(
    tmp_path: Path, runtime: dict[str, str]
) -> None:
    _native_agent_beside_compose(tmp_path, "web")

    plan = resolve_environment_plan(
        tmp_path,
        _job(connector="auto"),
        contract_runtime={
            "language": "python",
            **runtime,
            "required_environment": {"agent": []},
        },
        contract_interface_kind="command",
        contract_modality="chat",
    )

    assert sorted(process.name for process in plan.processes) == ["web", "world-db"]


def test_a_name_for_a_process_compose_does_not_run_is_still_an_unknown_scope(
    tmp_path: Path,
) -> None:
    _native_agent_beside_compose(tmp_path, "web")
    runtime = {
        "language": "python",
        "execution": "compose",
        "compose_file": "docker-compose.yml",
        "service": "web",
        "required_environment": {"agent": ["OPENAI_API_KEY"]},
    }

    unknown = "runtime_required_environment_scope_unknown: agent"
    with pytest.raises(BundleAuthorError, match=unknown):
        resolve_environment_plan(
            tmp_path,
            _job(connector="auto"),
            contract_runtime=runtime,
            contract_interface_kind="command",
            contract_modality="chat",
        )


@pytest.mark.parametrize(
    ("answer", "refused"),
    [({}, False), ({"agent": []}, False), ({"agent": ["OPENAI_API_KEY"]}, True)],
    ids=["no-answer", "needs-nothing", "needs-a-name"],
)
def test_the_generated_runtime_and_provision_refuse_only_a_listed_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    answer: dict[str, list[str]],
    refused: bool,
) -> None:
    from types import SimpleNamespace

    from fi.alk.harness import provision as provision_module
    from fi.alk.harness.contract import Runtime
    from fi.alk.harness.generated_runtime import detect_generated_runtime
    from fi.alk.harness.provision import ProvisionError

    (tmp_path / "agent.py").write_text("print('ready')\n")
    (tmp_path / "requirements.txt").write_text("\n")
    runtime = Runtime.model_validate(
        {"language": "python", "required_environment": answer}
    )

    class PastTheGuard(Exception):
        pass

    def stop(*args, **kwargs):
        raise PastTheGuard()

    # Nothing is built or started: the step after the guard ends the call.
    monkeypatch.setattr(provision_module, "inspect_packaging", stop)
    if refused:
        with pytest.raises(
            GeneratedRuntimeError, match="runtime_selection_unsupported"
        ):
            detect_generated_runtime(tmp_path, runtime)
        with pytest.raises(ProvisionError, match="runtime_selection_unsupported"):
            provision_module.provision(
                tmp_path, tmp_path / "out", SimpleNamespace(runtime=runtime)
            )
    else:
        assert detect_generated_runtime(tmp_path, runtime) is not None
        with pytest.raises(PastTheGuard):
            provision_module.provision(
                tmp_path, tmp_path / "out", SimpleNamespace(runtime=runtime)
            )


@pytest.mark.parametrize(
    ("health_path_entry", "expected_path"),
    [
        ({"health_path": ""}, None),
        ({}, None),
        ({"health_path": "   "}, None),
        ({"health_path": "/health"}, "/health"),
        ({"health_path": "healthz"}, "/healthz"),
        ({"health_path": "/"}, "/"),
    ],
)
def test_native_http_agent_respects_optional_health_path(
    tmp_path: Path,
    health_path_entry: dict[str, str],
    expected_path: str | None,
) -> None:
    """TH-14692: an HTTP agent without a declared GET readiness path must emit path=None
    (TCP readiness) instead of silently synthesizing GET /health."""
    (tmp_path / "server.py").write_text("import os\nport = int(os.environ['PORT'])\n")
    (tmp_path / "requirements.txt").write_text("\n")
    plan = resolve_environment_plan(
        tmp_path,
        _job(connector="auto"),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime={
            "language": "python",
            "execution": "native",
            "command": ["python", "server.py"],
            "interface": {
                "kind": "http",
                "protocol": "json_template",
                "port": 8080,
                "path": "/chat",
                "request_template": {"message": "{{new_message_content}}"},
                "response_path": "reply",
                **health_path_entry,
            },
        },
    )
    probe = next(item for item in plan.readiness if item.capability == "target_http")
    assert probe.path == expected_path


def test_langgraph_graph_adapter_retains_health_readiness_probe(tmp_path: Path) -> None:
    """ALK's own LangGraph HTTP adapter serves GET /health and must retain path='/health'
    even though the graph contract leaves interface.health_path empty."""
    (tmp_path / "graph.py").write_text("graph = object()\n")
    (tmp_path / "langgraph.json").write_text(json.dumps({"graphs": {"agent": "./graph.py:graph"}}))
    (tmp_path / "requirements.txt").write_text("\n")
    plan = resolve_environment_plan(
        tmp_path,
        _job(connector="auto"),
        contract_modality="chat",
        contract_interface_kind="callable",
        contract_runtime={
            "language": "python",
            "command": [],
            "interface": {
                "kind": "callable",
                "protocol": "fi.alk",
                "path": "",
                "health_path": "",
                "include_tools": False,
            },
        },
    )
    probe = next(item for item in plan.readiness if item.capability == "target_http")
    assert probe.path == "/health"


def test_compose_http_agent_without_health_path_emits_tcp_readiness_probe(
    tmp_path: Path,
) -> None:
    """Compose-compiled declared control service with empty health_path emits path=None,
    while auxiliary tools-api keeps its default /health probe."""
    (tmp_path / "agent").mkdir()
    (tmp_path / "agent" / "server.py").write_text("print('post only')\n")
    (tmp_path / "agent" / "requirements.txt").write_text("\n")
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "agent.py").write_text("print('tools')\n")
    (tmp_path / "tools" / "requirements.txt").write_text("\n")
    (tmp_path / "docker-compose.yml").write_text(
        "services:\n"
        "  agent:\n"
        "    build: ./agent\n"
        "    command: ['python', 'server.py']\n"
        "    ports: ['8080:8080']\n"
        "    depends_on: [tools-api]\n"
        "  tools-api:\n"
        "    build: ./tools\n"
        "    command: ['python', 'agent.py']\n"
        "    ports: ['8081:8081']\n",
        encoding="utf-8",
    )
    plan = resolve_environment_plan(
        tmp_path,
        _job(connector="auto"),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime={
            "execution": "compose",
            "compose_file": "docker-compose.yml",
            "service": "agent",
            "command": ["python", "server.py"],
            "interface": {
                "kind": "http",
                "protocol": "json_template",
                "port": 8080,
                "path": "/chat",
                "health_path": "",
                "request_template": {"message": "{{new_message_content}}"},
                "response_path": "reply",
            },
        },
    )
    target_probe = next(item for item in plan.readiness if item.capability == "target_http")
    assert target_probe.path is None
    tools_probe = next(item for item in plan.readiness if item.capability == "tools_api")
    assert tools_probe.path == "/health"


def test_native_http_agent_without_health_path_keeps_tools_api_health_probe() -> None:
    source = Path(__file__).resolve().parents[1] / "fixtures" / "harness_agents" / "returns_multi_agent"
    runtime = {
        "language": "python", "execution": "native", "command": ["python", "agent.py"],
        "interface": {"kind": "http", "protocol": "openai_chat", "port": 8080,
                      "path": "/v1/chat/completions", "health_path": ""},
    }
    entrypoints = [
        {"tool": "get_order", "mode": "service", "service": "tools-api", "endpoint": "orders/get", "method": "POST"},
    ]

    plan = resolve_environment_plan(
        source, _job(connector="auto"), contract_modality="chat",
        contract_interface_kind="http", contract_runtime=runtime, tool_entrypoints=entrypoints,
    )

    assert plan.packaging == "compose"
    target_probe = next(item for item in plan.readiness if item.capability == "target_http")
    assert target_probe.path is None
    tools_probe = next(item for item in plan.readiness if item.capability == "tools_api")
    assert tools_probe.path == "/health"


def test_author_bundle_v2_releases_default_model_provider_key_when_dspy_model_overridden(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    from fi.alk.harness.source_schema.live import _resolve_control_process

    source = tmp_path / "dspy-agent"
    source.mkdir()
    (source / "agent.py").write_text("print('ready')\n", encoding="utf-8")
    authoring = _authoring(tmp_path)
    contract = {
        "modality": "chat",
        "model": {
            "setting": "DEFAULT_MODEL",
            "name": "gpt-4-turbo-preview",
            "provider": "openai",
            "path": "agent.py",
            "line": 1,
        },
        "runtime": {
            "language": "python",
            "execution": "native",
            "command": ["python", "agent.py"],
            "required_environment": {"agent": ["OPENAI_API_KEY"]},
            "interface": {
                "kind": "http",
                "protocol": "json_template",
                "port": 8080,
                "path": "/chat",
                "health_path": "/health",
                "request_template": {"message": "{{new_message_content}}"},
                "response_path": "reply",
            },
        },
        "data_store": {"kind": "none"},
        "tools": [],
    }
    (authoring / "contract.json").write_text(json.dumps(contract), encoding="utf-8")

    # With DEFAULT_MODEL + ANTHROPIC_API_KEY supplied, OPENAI_API_KEY is released and the bundle builds.
    overridden_job = _job(
        connector="auto",
        with_secrets=True,
        secret_aliases=("DEFAULT_MODEL", "ANTHROPIC_API_KEY"),
    )
    with caplog.at_level(logging.INFO, logger="fi.alk.harness.credentials"):
        bundle = author_bundle_v2(
            source=source,
            job=overridden_job,
            authoring=authoring,
            output=tmp_path / "bundle-ok",
        )
    assert any(proc.name == "agent" for proc in bundle.processes)
    assert (
        "plan: OPENAI_API_KEY not required: DEFAULT_MODEL selects the model and ANTHROPIC_API_KEY is supplied"
        in caplog.text
    )

    # source_schema.live._resolve_control_process threads contract_model identically.
    control_proc = _resolve_control_process(source, overridden_job, contract)
    assert control_proc.name == "agent"

    # Without DEFAULT_MODEL, OPENAI_API_KEY remains required and raises target_runtime_configuration_missing.
    missing_setting_job = _job(
        connector="auto",
        with_secrets=True,
        secret_aliases=("ANTHROPIC_API_KEY",),
    )
    with pytest.raises(
        BundleAuthorError, match="target_runtime_configuration_missing: agent:OPENAI_API_KEY"
    ) as exc_info:
        author_bundle_v2(
            source=source,
            job=missing_setting_job,
            authoring=authoring,
            output=tmp_path / "bundle-missing",
        )
    assert exc_info.value.reason_code == "target_runtime_configuration_missing"

    # Malformed or absent contract_model stays strict and does not fail on type assumptions.
    for bad_model in (None, "gpt-4-turbo-preview", {"setting": 1, "provider": None}):
        with pytest.raises(
            BundleAuthorError,
            match="target_runtime_configuration_missing: agent:OPENAI_API_KEY",
        ):
            resolve_environment_plan(
                source,
                overridden_job,
                contract_modality="chat",
                contract_interface_kind="http",
                contract_runtime=contract["runtime"],
                contract_model=bad_model,
            )

    # A repo-declared default in alk.yaml does not count as customer-supplied; without the
    # customer supplying DEFAULT_MODEL, OPENAI_API_KEY stays required.
    (source / "alk.yaml").write_text(
        "runtime:\n  environment:\n    DEFAULT_MODEL: gpt-4\n", encoding="utf-8"
    )
    with pytest.raises(
        BundleAuthorError,
        match="target_runtime_configuration_missing: agent:OPENAI_API_KEY",
    ):
        author_bundle_v2(
            source=source,
            job=missing_setting_job,
            authoring=authoring,
            output=tmp_path / "bundle-repo-default",
        )


def test_context_excludes_protects_inferred_python_start_script(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from fi.alk.harness.bundle_author_v2 import _python_required_command_tokens
    from fi.alk.harness.generated_runtime import (
        GeneratedRuntimeError,
        _context_excludes,
    )

    (tmp_path / "app.py").write_text("print('hello')\n", encoding="utf-8")
    (tmp_path / "requirements.txt").write_text("httpx\n", encoding="utf-8")
    selected_runtime = SimpleNamespace(
        command=[],
        requirements_files=[],
        context_excludes=["app.py"],
    )
    process = SimpleNamespace(
        environment={},
        run_command=["sh", "-c", "python app.py --port 8080"],
    )
    required = _python_required_command_tokens(selected_runtime, process)
    assert "app.py" in required
    with pytest.raises(
        GeneratedRuntimeError, match="generated_runtime_context_exclude_required"
    ):
        _context_excludes(tmp_path, selected_runtime, "requirements.txt", required)


def test_python_required_command_tokens_handles_unclosed_quote_in_sh_c() -> None:
    from types import SimpleNamespace

    from fi.alk.harness.bundle_author_v2 import _python_required_command_tokens

    selected_runtime = SimpleNamespace(command=[], requirements_files=[])
    process = SimpleNamespace(
        environment={},
        run_command=["sh", "-c", "python app.py --label 'unterminated"],
    )
    required = _python_required_command_tokens(selected_runtime, process)
    assert "app.py" in required


def test_compose_service_with_java_cmd_or_manifest_refuses_at_plan_time_despite_stray_scripts(
    tmp_path,
):
    """An undeclared Java Compose service refuses with RUNTIME_LANGUAGE_UNSUPPORTED even with stray .py/.js files."""
    from fi.alk.harness.failure_reasons import ReasonCode

    source = _repo(
        tmp_path,
        {
            "pom.xml": "<project><artifactId>agent</artifactId></project>\n",
            "src/main/resources/static/app.js": "console.log('static');\n",
            "scripts/seed.py": "print('seed')\n",
            "Dockerfile": 'FROM eclipse-temurin:21-jre\nCMD ["java", "-jar", "app.jar"]\n',
            "compose.yml": (
                "services:\n"
                "  agent:\n"
                "    build: .\n"
                "    ports: ['8080:8080']\n"
            ),
        },
    )
    authoring = _authoring(tmp_path)
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "modality": "chat",
                "runtime": {
                    "execution": "compose",
                    "compose_file": "compose.yml",
                    "service": "agent",
                    "interface": {"kind": "http", "port": 8080, "path": "/chat"},
                },
                "data_store": {"kind": "none"},
                "tools": [{"name": "lookup_order", "args": ["order_id"]}],
            }
        )
    )
    with pytest.raises(BundleAuthorError, match="runtime_language_unsupported") as exc_info:
        author_bundle_v2(
            source=source,
            authoring=authoring,
            job=_job(connector="auto"),
            output=tmp_path / "bundle",
        )
    assert exc_info.value.reason is not None
    assert exc_info.value.reason.code is ReasonCode.RUNTIME_LANGUAGE_UNSUPPORTED
    assert exc_info.value.reason.candidates == ("Java",)


def test_compose_service_with_go_dockerfile_and_stray_python_script_refuses_at_plan_time(
    tmp_path,
):
    """An undeclared Go Compose service refuses with RUNTIME_LANGUAGE_UNSUPPORTED even when a helper .py file exists."""
    from fi.alk.harness.failure_reasons import ReasonCode

    source = _repo(
        tmp_path,
        {
            "go.mod": "module example.com/agent\n\ngo 1.22\n",
            "scripts/gen.py": "print('helper')\n",
            "Dockerfile": (
                "FROM golang:1.22 AS builder\n"
                "FROM alpine:3.20\n"
                'CMD ["./server"]\n'
            ),
            "compose.yml": (
                "services:\n"
                "  agent:\n"
                "    build: .\n"
                "    ports: ['8080:8080']\n"
            ),
        },
    )
    authoring = _authoring(tmp_path)
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "modality": "chat",
                "runtime": {
                    "execution": "compose",
                    "compose_file": "compose.yml",
                    "service": "agent",
                    "interface": {"kind": "http", "port": 8080, "path": "/chat"},
                },
                "data_store": {"kind": "none"},
                "tools": [{"name": "lookup_order", "args": ["order_id"]}],
            }
        )
    )
    with pytest.raises(BundleAuthorError, match="runtime_language_unsupported") as exc_info:
        author_bundle_v2(
            source=source,
            authoring=authoring,
            job=_job(connector="auto"),
            output=tmp_path / "bundle",
        )
    assert exc_info.value.reason is not None
    assert exc_info.value.reason.code is ReasonCode.RUNTIME_LANGUAGE_UNSUPPORTED
    assert exc_info.value.reason.candidates == ("Go",)


def test_python_compose_service_with_requirements_and_python_cmd_is_not_refused_by_auxiliary_manifest(
    tmp_path,
):
    """A Python Compose service with requirements.txt and a python command still plans cleanly."""
    source = _repo(
        tmp_path,
        {
            "agent.py": "print('agent')\n",
            "requirements.txt": "\n",
            "go.mod": "module example.com/aux\n",
            "compose.yml": (
                "services:\n"
                "  agent:\n"
                "    build: .\n"
                "    command: [python, agent.py]\n"
                "    ports: ['9000:9000']\n"
            ),
        },
    )
    authoring = _authoring(tmp_path)
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "modality": "chat",
                "runtime": {
                    "execution": "compose",
                    "compose_file": "compose.yml",
                    "service": "agent",
                    "interface": {"kind": "http", "port": 9000, "path": "/chat"},
                },
                "data_store": {"kind": "none"},
                "tools": [{"name": "lookup_order", "args": ["order_id"]}],
            }
        )
    )
    manifest = author_bundle_v2(
        source=source,
        authoring=authoring,
        job=_job(connector="auto"),
        output=tmp_path / "bundle",
    )
    assert any(process.name == "agent" for process in manifest.processes)


def test_unsupported_non_python_language_exempts_node_bun_launchers_and_docker_images(
    tmp_path,
):
    """Supported Node/Bun/Deno launchers and Dockerfile FROM images are never misclassified as Go/Java."""
    from fi.alk.harness.bundle_author_v2 import _unsupported_non_python_language

    repo = _repo(
        tmp_path,
        {
            "go.mod": "module example.com/aux\n",
            "Dockerfile": "FROM golang:1.22 AS builder\nFROM node:20-slim\n",
        },
    )
    assert (
        _unsupported_non_python_language(
            repo, ["node", "server.js"], excluded_names=set()
        )
        is None
    )
    assert (
        _unsupported_non_python_language(
            repo, ["bun", "run", "start"], excluded_names=set()
        )
        is None
    )
    assert (
        _unsupported_non_python_language(
            repo, ["deno", "run", "server.ts"], excluded_names=set()
        )
        is None
    )
    assert _unsupported_non_python_language(repo, None, excluded_names=set()) is None


def test_declared_python_with_requirements_files_and_root_go_mod_is_not_refused(
    tmp_path,
):
    """A declared Python service with nested requirements_files and root go.mod plans cleanly."""
    source = _repo(
        tmp_path,
        {
            "go.mod": "module example.com/aux\n",
            "agent.py": "print('agent')\n",
            "requirements/base.txt": "\n",
            "compose.yml": (
                "services:\n"
                "  agent:\n"
                "    build: .\n"
                "    command: [sh, -c, 'python agent.py']\n"
                "    ports: ['9000:9000']\n"
            ),
        },
    )
    authoring = _authoring(tmp_path)
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "modality": "chat",
                "runtime": {
                    "language": "python",
                    "execution": "compose",
                    "compose_file": "compose.yml",
                    "service": "agent",
                    "requirements_files": ["requirements/base.txt"],
                    "interface": {"kind": "http", "port": 9000, "path": "/chat"},
                },
                "data_store": {"kind": "none"},
                "tools": [{"name": "lookup_order", "args": ["order_id"]}],
            }
        )
    )
    manifest = author_bundle_v2(
        source=source,
        authoring=authoring,
        job=_job(connector="auto"),
        output=tmp_path / "bundle",
    )
    assert any(process.name == "agent" for process in manifest.processes)
def test_dockerfile_readers_follow_in_root_symlinks_and_refuse_escape_loop_or_oversized(
    tmp_path: Path,
):
    from fi.alk.harness import bundle_author_v2 as author

    # 1. In-repo sibling-folder symlink is followed when source_root is the repo root.
    repo = tmp_path / "repo"
    shared_docker = repo / "docker"
    shared_docker.mkdir(parents=True)
    (shared_docker / "Dockerfile.prod").write_text(
        'FROM python:3.11\nCMD ["python", "agent.py"]\n', encoding="utf-8"
    )
    service_dir = repo / "agents" / "a"
    service_dir.mkdir(parents=True)
    (service_dir / "agent.py").write_text("print('ok')\n", encoding="utf-8")
    (service_dir / "Dockerfile").symlink_to("../../docker/Dockerfile.prod")

    assert (
        author._read_regular_dockerfile(service_dir / "Dockerfile", root=repo)
        is not None
    )
    assert author._docker_python(service_dir, source_root=repo) == "python3.11"
    spec = author._parse_dockerfile_spec(service_dir, source_root=repo)
    assert spec.command is not None and spec.command[-1] == "agent.py"
    assert (
        author._unsupported_non_python_language(
            service_dir, None, excluded_names=set(), source_root=repo
        )
        is None
    )

    # Full resolve_environment_plan with source_subfolder and sibling Dockerfile symlink.
    (repo / "requirements.txt").write_text("fastapi==0.115.0\n", encoding="utf-8")
    (service_dir / "requirements.txt").write_text(
        "-r ../../requirements.txt\n", encoding="utf-8"
    )
    plan = resolve_environment_plan(
        repo,
        _job(connector="auto"),
        contract_interface_kind="http",
        contract_modality="chat",
        contract_runtime={"source_subfolder": "agents/a"},
    )
    control = next(p for p in plan.processes if p.name == plan.control_service)
    assert any("agent.py" in token for token in control.run_command)

    # 2. Escaping symlink fails closed with dockerfile_escape.
    outside = tmp_path / "outside.dockerfile"
    outside.write_text('FROM python:3.11\nCMD ["python", "secret.py"]\n')
    escape_dir = tmp_path / "escape_svc"
    escape_dir.mkdir()
    (escape_dir / "Dockerfile").symlink_to(outside)
    with pytest.raises(BundleAuthorError, match="dockerfile_escape"):
        author._read_regular_dockerfile(escape_dir / "Dockerfile", root=escape_dir)
    with pytest.raises(BundleAuthorError, match="dockerfile_escape"):
        author._parse_dockerfile_spec(escape_dir)
    with pytest.raises(BundleAuthorError, match="dockerfile_escape"):
        _docker_python(escape_dir)

    # 3. Symlink loop fails closed cleanly with dockerfile_unread (no uncaught RuntimeError).
    loop_dir = tmp_path / "loop_svc"
    loop_dir.mkdir()
    (loop_dir / "Dockerfile").symlink_to("Dockerfile.b")
    (loop_dir / "Dockerfile.b").symlink_to("Dockerfile")
    with pytest.raises(BundleAuthorError, match="dockerfile_unread"):
        author._read_regular_dockerfile(loop_dir / "Dockerfile", root=loop_dir)

    # 4. Oversized (> 1 MiB) Dockerfile fails closed with dockerfile_unread.
    big_dir = tmp_path / "big_svc"
    big_dir.mkdir()
    (big_dir / "Dockerfile").write_text(
        "FROM python:3.12\n" + ("# pad\n" * 200_000), encoding="utf-8"
    )
    with pytest.raises(BundleAuthorError, match="dockerfile_unread"):
        author._read_regular_dockerfile(big_dir / "Dockerfile", root=big_dir)


def test_explicit_callable_entrypoint_not_overridden_by_langgraph_json(
    tmp_path: Path,
) -> None:
    from fi.alk.harness import bundle_author_v2 as author

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "agent.py").write_text(
        "def run_agent(message: str) -> str:\n    return f'ok:{message}'\n",
        encoding="utf-8",
    )
    (repo / "graph.py").write_text("graph = object()\n", encoding="utf-8")
    (repo / "langgraph.json").write_text(
        json.dumps({"graphs": {"my_graph": "./graph.py:graph"}}),
        encoding="utf-8",
    )

    plan = author.resolve_environment_plan(
        repo,
        _job(connector="auto"),
        contract_interface_kind="callable",
        contract_modality="chat",
        contract_runtime={
            "execution": "auto",
            "command": [],
            "interface": {
                "kind": "callable",
                "protocol": "fi.alk",
                "entrypoint": "agent:run_agent",
            },
        },
    )
    control = next(p for p in plan.processes if p.name == plan.control_service)
    assert control.environment.get("ALK_CALLBACK_ENTRYPOINT") == "agent:run_agent"
    assert "ALK_LANGGRAPH_ENTRYPOINT" not in control.environment


def test_explicit_callable_entrypoint_accepted_with_native_command(
    tmp_path: Path,
) -> None:
    from fi.alk.harness import bundle_author_v2 as author

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "agent.py").write_text(
        "def run_agent(message: str) -> str:\n    return f'ok:{message}'\n",
        encoding="utf-8",
    )
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "name": "demo",
                "modality": "chat",
                "runtime": {
                    "language": "python",
                    "execution": "native",
                    "command": ["python", "agent.py"],
                    "interface": {
                        "kind": "callable",
                        "protocol": "fi.alk",
                        "entrypoint": "agent:run_agent",
                    },
                },
                "tools": [],
            }
        ),
        encoding="utf-8",
    )
    (authoring / "scenarios").mkdir()
    output = tmp_path / "bundle"
    bundle = author.author_bundle_v2(
        source=repo,
        job=_job(connector="auto"),
        authoring=authoring,
        output=output,
        include_scenarios=False,
    )
    control = next(
        p for p in bundle.processes if p.name == bundle.runtime.control_service
    )
    assert control.environment.get("ALK_CALLBACK_ENTRYPOINT") == "agent:run_agent"


def test_adk_legacy_response_path_not_flagged_as_server_interface_rewritten() -> None:
    """Bug #23: existing ADK bundles sealed with content.parts.0.text must not force rebuilds."""
    from fi.alk.harness.framework_servers import _adk_interface_for, server_interface_rewritten

    legacy_iface = {**_adk_interface_for(["adk", "api_server"], "support_agent"), "response_path": "content.parts.0.text"}
    sealed = {
        "modality": "chat",
        "runtime": {
            "language": "python",
            "command": ["adk", "api_server"],
            "interface": legacy_iface,
        },
    }
    assert server_interface_rewritten(sealed, {"adk_web_app": "support_agent"}) is False

    # Stale non-ADK path still flags rewritten.
    stale_sealed = {
        "modality": "chat",
        "runtime": {
            "language": "python",
            "command": ["adk", "api_server"],
            "interface": {**legacy_iface, "path": "/wrong"},
        },
    }
    assert server_interface_rewritten(stale_sealed, {"adk_web_app": "support_agent"}) is True


def test_adk_bundle_preserves_repaired_selectors_on_matching_path_and_replaces_stale(
    tmp_path: Path,
) -> None:
    """Bug #23: bundle authoring preserves response_path/refusal_path/failure_rule on matching ADK path,
    while replacing stale openai_chat or wrong-path interfaces with server_runtime()."""
    source = tmp_path / "source"
    app_dir = source / "support_agent"
    app_dir.mkdir(parents=True)
    (source / "requirements.txt").write_text("google-adk\n", encoding="utf-8")
    (app_dir / "__init__.py").write_text("from . import agent\n", encoding="utf-8")
    (app_dir / "agent.py").write_text("root_agent = object()\n", encoding="utf-8")

    # 1. Matching /run_sse json_template keeps repaired selectors & failure_rule.
    authoring = _authoring(tmp_path / "case1")
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "modality": "chat",
                "runtime": {
                    "language": "python",
                    "execution": "native",
                    "command": ["adk", "api_server", "--port", "8000", "."],
                    "interface": {
                        "kind": "http",
                        "protocol": "json_template",
                        "port": 8000,
                        "path": "/run_sse",
                        "health_path": "/docs",
                        "request_template": {"new_message": "{{new_message_content}}"},
                        "response_path": "content.parts.text",
                        "refusal_path": "errorMessage",
                        "failure_rule": {
                            "status_path": "error",
                            "failure_values": ["failed"],
                            "message_path": "errorMessage",
                        },
                    },
                },
                "data_store": {"kind": "none"},
                "tools": [],
            }
        ),
        encoding="utf-8",
    )
    out1 = tmp_path / "bundle1"
    author_bundle_v2(source=source, authoring=authoring, job=_job(connector="auto"), output=out1)
    sealed1 = json.loads((out1 / "contract.json").read_text(encoding="utf-8"))["runtime"]["interface"]
    assert sealed1["path"] == "/run_sse"
    assert sealed1["response_path"] == "content.parts.text"
    assert sealed1["refusal_path"] == "errorMessage"
    assert sealed1["failure_rule"]["status_path"] == "error"

    # 2. Stale wrong-path / openai_chat interface is replaced wholesale by server_runtime().
    authoring2 = _authoring(tmp_path / "case2")
    (authoring2 / "contract.json").write_text(
        json.dumps(
            {
                "modality": "chat",
                "runtime": {
                    "language": "python",
                    "execution": "native",
                    "command": ["adk", "api_server", "--port", "8000", "."],
                    "interface": {
                        "kind": "http",
                        "protocol": "openai_chat",
                        "port": 8000,
                        "path": "/v1/chat/completions",
                        "health_path": "/health",
                        "response_path": "wrong.selector",
                    },
                },
                "data_store": {"kind": "none"},
                "tools": [],
            }
        ),
        encoding="utf-8",
    )
    out2 = tmp_path / "bundle2"
    author_bundle_v2(source=source, authoring=authoring2, job=_job(connector="auto"), output=out2)
    sealed2 = json.loads((out2 / "contract.json").read_text(encoding="utf-8"))["runtime"]["interface"]
    assert sealed2["protocol"] == "json_template"
    assert sealed2["path"] == "/run_sse"
    assert sealed2["response_path"] == "content.parts.text"
    assert sealed2.get("refusal_path") in ("", None)


@pytest.mark.parametrize(
    ("command", "run_command"),
    [
        (
            ["npx", "tsx", "src/agent.ts"],
            ["./node_modules/.bin/tsx", "src/agent.ts"],
        ),
        (["tsx", "src/agent.ts"], ["./node_modules/.bin/tsx", "src/agent.ts"]),
        (
            ["node", "--import", "tsx", "src/agent.ts"],
            ["node", "--import", "tsx", "src/agent.ts"],
        ),
    ],
)
def test_native_node_plan_runs_a_runner_a_dependency_brings(
    tmp_path: Path, command: list[str], run_command: list[str]
) -> None:
    """npm links the runner of a dependency too, so package.json need not name it."""
    from fi.alk.harness.bundle_author_v2 import _plan_source_process

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "agent.ts").write_text("console.log('ready');\n", encoding="utf-8")
    (tmp_path / "package.json").write_text(
        json.dumps(
            {
                "name": "graph-agent",
                "dependencies": {"@langchain/langgraph-cli": "^1.0.0"},
            }
        ),
        encoding="utf-8",
    )
    process = _plan_source_process(
        tmp_path, **_node_plan_kwargs(tmp_path, run_override=command)
    )
    assert process.run_command == run_command
    assert "TS_NODE_LOG_ERROR" not in process.environment


@pytest.mark.parametrize(
    ("command", "scripts"),
    [
        (["npm", "start"], {"start": "ts-node src/index.ts"}),
        (["npm", "run", "serve"], {"serve": "nodemon --exec 'ts-node src/index.ts'"}),
        (["npm", "start"], {"prestart": "ts-node src/seed.ts", "start": "node dist/index.js"}),
        (["npx", "ts-node", "src/index.ts"], {}),
        (["node", "-r", "ts-node/register", "src/index.ts"], {}),
    ],
)
def test_native_node_plan_lets_ts_node_start_past_type_errors(
    tmp_path: Path, command: list[str], scripts: dict[str, str]
) -> None:
    """ts-node still type-checks and compiles with the types it reads; an error is logged, not thrown."""
    from fi.alk.harness.bundle_author_v2 import _plan_source_process

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "index.ts").write_text("console.log('ready');\n", encoding="utf-8")
    (tmp_path / "package.json").write_text(
        json.dumps(
            {
                "name": "express-ts-agent",
                "scripts": scripts,
                "dependencies": {"express": "^4.21.0"},
                "devDependencies": {"ts-node": "^10.9.2", "typescript": "^5.7.0"},
            }
        ),
        encoding="utf-8",
    )
    process = _plan_source_process(
        tmp_path, **_node_plan_kwargs(tmp_path, run_override=command)
    )
    assert process.environment["TS_NODE_LOG_ERROR"] == "1"
    assert "TS_NODE_TRANSPILE_ONLY" not in process.environment

    declared = _plan_source_process(
        tmp_path,
        **_node_plan_kwargs(
            tmp_path, run_override=command, environment={"TS_NODE_LOG_ERROR": "false"}
        ),
    )
    assert declared.environment["TS_NODE_LOG_ERROR"] == "false"


def test_native_node_plan_leaves_ts_node_alone_when_it_does_not_start_the_agent(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.bundle_author_v2 import _plan_source_process

    (tmp_path / "server.js").write_text("console.log('ok');\n", encoding="utf-8")
    (tmp_path / "ts-node-demo.js").write_text("console.log('ok');\n", encoding="utf-8")
    (tmp_path / "package.json").write_text(
        json.dumps(
            {
                "name": "plain",
                "scripts": {"start": "node server.js", "lint": "ts-node lint.ts"},
                "devDependencies": {"ts-node": "^10.9.2"},
            }
        ),
        encoding="utf-8",
    )
    for command in (["node", "server.js"], ["node", "ts-node-demo.js"], ["npm", "start"]):
        process = _plan_source_process(
            tmp_path, **_node_plan_kwargs(tmp_path, run_override=command)
        )
        assert "TS_NODE_LOG_ERROR" not in process.environment


@pytest.mark.parametrize(
    ("command", "packages"),
    [
        (["node", "--import", "tsx", "src/index.ts"], ["tsx"]),
        (["node", "--import=tsx/esm", "src/index.ts"], ["tsx"]),
        (["node", "--watch", "--import", "tsx", "src/index.ts"], ["tsx"]),
        (["node", "--import=", "src/index.ts"], []),
        (["node", "--title", "tsx", "-r", "@acme/trace/register", "a.js"], ["@acme/trace"]),
        (["node", "--require", "./boot.cjs", "--import", "node:fs", "a.js"], []),
        (["node", "server.js", "--import", "tsx"], []),
        (["tsx", "--import", "dotenv/config", "src/index.ts"], []),
    ],
)
def test_node_preload_packages_reads_only_bare_preloads(
    command: list[str], packages: list[str]
) -> None:
    from fi.alk.harness.bundle_author_v2 import node_preload_packages

    assert node_preload_packages(command) == packages


def test_a_sealed_hayhooks_run_api_is_served_by_its_multiturn_chat(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import importlib.util
    import sys

    from fi.alk.harness import bundle_author_v2 as author
    from fi.alk.harness.callback_http_adapter import __file__ as adapter_path

    cookbook = tmp_path / "cookbook"
    sub = cookbook / "multimodal_agent" / "vision-enabled-agent"
    sub.mkdir(parents=True)
    (sub / "hayhooks.py").write_text(
        "class BasePipelineWrapper:\n"
        "    def setup(self): pass\n"
        "    def run_api(self): raise NotImplementedError\n"
        "    async def run_chat_completion_async(self, model, messages, body): raise NotImplementedError\n",
        encoding="utf-8",
    )
    (sub / "pipeline_wrapper.py").write_text(
        "from typing import Optional\n"
        "from hayhooks import BasePipelineWrapper\n\n"
        "class PipelineWrapper(BasePipelineWrapper):\n"
        "    def setup(self):\n"
        "        self.ready = True\n\n"
        "    def run_api(self, query: str, image_path: Optional[str] = None) -> str:\n"
        "        return f'single-turn:{query}'\n\n"
        "    async def run_chat_completion_async(\n"
        "        self, model: str, messages: list[dict], body: dict\n"
        "    ):\n"
        "        assert self.ready is True\n"
        "        return 'multi-turn:' + '|'.join(m['content'] for m in messages)\n",
        encoding="utf-8",
    )

    job = _job(connector="auto")
    job = job.model_copy(
        update={"source": job.source.model_copy(update={"subfolder": "multimodal_agent/vision-enabled-agent"})}
    )
    plan = author.resolve_environment_plan(
        cookbook,
        job,
        contract_interface_kind="callable",
        contract_modality="chat",
        contract_runtime={
            "execution": "auto",
            "workdir": "multimodal_agent/vision-enabled-agent",
            "command": [],
            "interface": {
                "kind": "callable",
                "protocol": "fi.alk",
                "entrypoint": "pipeline_wrapper:PipelineWrapper.run_api",
            },
        },
    )
    control = next(p for p in plan.processes if p.name == plan.control_service)
    sealed_ep = control.environment.get("ALK_CALLBACK_ENTRYPOINT")
    assert sealed_ep == "pipeline_wrapper:PipelineWrapper.run_api"

    # End-to-end check: loading the sealed entrypoint through callback_http_adapter retains Turn 2 city.
    monkeypatch.syspath_prepend(str(sub))
    for mod_name in ("hayhooks", "pipeline_wrapper"):
        monkeypatch.setitem(sys.modules, mod_name, None)
        del sys.modules[mod_name]
    monkeypatch.setenv("ALK_CALLBACK_ENTRYPOINT", sealed_ep)
    spec = importlib.util.spec_from_file_location("cb_hh_bundle_e2e", adapter_path)
    assert spec is not None and spec.loader is not None
    cb_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cb_mod)
    cb_mod.CALLBACK = cb_mod._load_callback()
    payload = {
        "thread_id": "t1",
        "messages": [
            {"role": "user", "content": "Hi"},
            {"role": "assistant", "content": "Hello!"},
            {"role": "user", "content": "What is the weather in London?"},
            {"role": "assistant", "content": "It is rainy in London."},
            {"role": "user", "content": "What city did I just ask about?"},
        ],
        "new_message": {"role": "user", "content": "What city did I just ask about?"},
    }

    async def _run_turn():
        cb_mod.LOOP = asyncio.get_running_loop()
        return await asyncio.to_thread(cb_mod._invoke, payload)

    reply = asyncio.run(_run_turn())["content"]
    assert reply.startswith("multi-turn:")
    assert "London" in reply


def test_bundle_preserves_hayhooks_run_api_when_chat_unfillable_stub_or_plain(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pinned .run_api is sealed as written, and still runs when no chat can take the conversation."""
    import asyncio
    import importlib.util
    import sys

    from fi.alk.harness import bundle_author_v2 as author
    from fi.alk.harness.callback_http_adapter import __file__ as adapter_path

    stand_in_hayhooks = (
        "class BasePipelineWrapper:\n"
        "    def setup(self): pass\n"
        "    def run_api(self): raise NotImplementedError\n"
        "    def run_chat_completion(self, model, messages, body): raise NotImplementedError\n"
    )
    cases = {
        "variant_a": (
            "from hayhooks import BasePipelineWrapper\n"
            "class PipelineWrapper(BasePipelineWrapper):\n"
            "    def run_api(self, question: str) -> str: return f'api:{question}'\n"
            "    def run_chat_completion(self, thread_id: str) -> str:\n"
            "        return f'UNEXPECTED_CHAT:{thread_id}'\n"
        ),
        "variant_c": (
            "from hayhooks import BasePipelineWrapper\n"
            "class PipelineWrapper(BasePipelineWrapper):\n"
            "    def run_api(self, urls: list[str], question: str) -> str: return f'api:{urls}:{question}'\n"
            "    def run_chat_completion(self, thread_id: str) -> str:\n"
            "        return f'UNEXPECTED_CHAT:{thread_id}'\n"
        ),
        "unfillable_tenant": (
            "from hayhooks import BasePipelineWrapper\n"
            "class PipelineWrapper(BasePipelineWrapper):\n"
            "    def run_api(self, query: str) -> str: return query\n"
            "    def run_chat_completion(self, model, messages, body, tenant_id): return tenant_id\n"
        ),
        "stub_chat": (
            "from hayhooks import BasePipelineWrapper\n"
            "class PipelineWrapper(BasePipelineWrapper):\n"
            "    def run_api(self, query: str) -> str: return f'api:{query}'\n"
            "    def run_chat_completion(self, model, messages, body):\n"
            "        raise NotImplementedError('unsupported')\n"
        ),
        "staticmethod_chat": (
            "from hayhooks import BasePipelineWrapper\n"
            "class PipelineWrapper(BasePipelineWrapper):\n"
            "    def run_api(self, query: str) -> str: return f'api:{query}'\n"
            "    @staticmethod\n"
            "    def run_chat_completion(model, messages, body):\n"
            "        return messages[-1]['content']\n"
        ),
        "classmethod_chat": (
            "from hayhooks import BasePipelineWrapper\n"
            "class PipelineWrapper(BasePipelineWrapper):\n"
            "    def run_api(self, query: str) -> str: return f'api:{query}'\n"
            "    @classmethod\n"
            "    def run_chat_completion(cls, model, messages, body):\n"
            "        return messages[-1]['content']\n"
        ),
        "api_only": (
            "from hayhooks import BasePipelineWrapper\n"
            "class PipelineWrapper(BasePipelineWrapper):\n"
            "    def run_api(self, query: str) -> str: return query\n"
        ),
        "plain_class": (
            "class PipelineWrapper:\n"
            "    def run_api(self, query: str) -> str: return query\n"
            "    def run_chat_completion(self, model, messages, body): return messages[-1]['content']\n"
        ),
    }
    for name, code in cases.items():
        repo = tmp_path / name
        repo.mkdir()
        (repo / "hayhooks.py").write_text(stand_in_hayhooks, encoding="utf-8")
        (repo / "pipeline_wrapper.py").write_text(code, encoding="utf-8")
        plan = author.resolve_environment_plan(
            repo,
            _job(connector="auto"),
            contract_interface_kind="callable",
            contract_modality="chat",
            contract_runtime={
                "execution": "auto",
                "command": [],
                "interface": {
                    "kind": "callable",
                    "protocol": "fi.alk",
                    "entrypoint": "pipeline_wrapper:PipelineWrapper.run_api",
                },
            },
        )
        control = next(p for p in plan.processes if p.name == plan.control_service)
        assert (
            control.environment.get("ALK_CALLBACK_ENTRYPOINT")
            == "pipeline_wrapper:PipelineWrapper.run_api"
        ), name

    # Runtime verification for Variant A & Variant C under both class-level and .run_api entrypoints.
    def _invoke_wrapper(repo_dir: Path, entrypoint: str) -> str:
        monkeypatch.syspath_prepend(str(repo_dir))
        for mod_name in ("hayhooks", "pipeline_wrapper"):
            monkeypatch.setitem(sys.modules, mod_name, None)
            del sys.modules[mod_name]
        monkeypatch.setenv("ALK_CALLBACK_ENTRYPOINT", entrypoint)
        spec = importlib.util.spec_from_file_location("cb_hh_variant_e2e", adapter_path)
        assert spec is not None and spec.loader is not None
        cb_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cb_mod)
        cb_mod.CALLBACK = cb_mod._load_callback()
        payload = {
            "thread_id": "t1",
            "messages": [{"role": "user", "content": "hello"}],
            "new_message": {"role": "user", "content": "hello"},
        }

        async def _run_turn():
            cb_mod.LOOP = asyncio.get_running_loop()
            return await asyncio.to_thread(cb_mod._invoke, payload)

        return asyncio.run(_run_turn())["content"]

    for ep in ("pipeline_wrapper:PipelineWrapper", "pipeline_wrapper:PipelineWrapper.run_api"):
        assert _invoke_wrapper(tmp_path / "variant_a", ep) == "api:hello"
        with pytest.raises(TypeError) as exc_info:
            _invoke_wrapper(tmp_path / "variant_c", ep)
        assert "'run_api'" in str(exc_info.value) and "'question'" in str(exc_info.value)

    for case_name in ("staticmethod_chat", "classmethod_chat", "stub_chat"):
        assert (
            _invoke_wrapper(tmp_path / case_name, "pipeline_wrapper:PipelineWrapper.run_api")
            == "api:hello"
        )

    stub_sync_repo = tmp_path / "stub_sync_real_async"
    stub_sync_repo.mkdir()
    (stub_sync_repo / "hayhooks.py").write_text(
        stand_in_hayhooks
        + "    async def run_chat_completion_async(self, model, messages, body): raise NotImplementedError\n",
        encoding="utf-8",
    )
    (stub_sync_repo / "pipeline_wrapper.py").write_text(
        "from hayhooks import BasePipelineWrapper\n"
        "class PipelineWrapper(BasePipelineWrapper):\n"
        "    def setup(self):\n"
        "        self.ready = True\n"
        "    def run_api(self, query: str) -> str:\n"
        "        return f'api:{query}'\n"
        "    def run_chat_completion(self, model, messages, body):\n"
        "        raise NotImplementedError('use async')\n"
        "    async def run_chat_completion_async(self, model, messages, body):\n"
        "        assert self.ready is True\n"
        "        return 'async-chat:' + '|'.join(m['content'] for m in messages)\n",
        encoding="utf-8",
    )
    stub_plan = author.resolve_environment_plan(
        stub_sync_repo,
        _job(connector="auto"),
        contract_interface_kind="callable",
        contract_modality="chat",
        contract_runtime={
            "execution": "auto",
            "command": [],
            "interface": {
                "kind": "callable",
                "protocol": "fi.alk",
                "entrypoint": "pipeline_wrapper:PipelineWrapper.run_api",
            },
        },
    )
    stub_control = next(
        p for p in stub_plan.processes if p.name == stub_plan.control_service
    )
    stub_ep = stub_control.environment.get("ALK_CALLBACK_ENTRYPOINT")
    assert stub_ep == "pipeline_wrapper:PipelineWrapper.run_api"
    assert _invoke_wrapper(stub_sync_repo, stub_ep) == "async-chat:hello"


_HAYHOOKS_PARITY_BASE = """
from abc import ABC, abstractmethod


class BasePipelineWrapper(ABC):
    @abstractmethod
    def setup(self): ...

    def run_api(self): raise NotImplementedError

    async def run_api_async(self): raise NotImplementedError

    def run_chat_completion(self, model, messages, body): raise NotImplementedError

    async def run_chat_completion_async(self, model, messages, body): raise NotImplementedError
"""
_HH_IMPORT = "from hayhooks import BasePipelineWrapper\n"
_HH_SETUP = "    def setup(self): pass\n"
_HH_WRAPPER = f"{_HH_IMPORT}class W(BasePipelineWrapper):\n{_HH_SETUP}"
_HH_API = "    def run_api(self, query): return query\n"
_HH_API_ASYNC = "    async def run_api_async(self, query): return query\n"
_HH_API_UNFILLABLE = "    def run_api(self, urls, tenant): return tenant\n"
_HH_CHAT = "    def run_chat_completion(self, model, messages, body): return messages\n"
_HH_CHAT_ASYNC = "    async def run_chat_completion_async(self, model, messages, body): return messages\n"
_HH_CHAT_UNFILLABLE = (
    "    def run_chat_completion(self, model, messages, body, tenant): return tenant\n"
)
_HH_CHAT_STUB = "    def run_chat_completion(self, model, messages, body): raise NotImplementedError\n"
_HH_CHAT_PROMPT = "    def run_chat_completion(self, prompt): return prompt\n"


def _hayhooks_load(
    monkeypatch: pytest.MonkeyPatch, attribute: str, module: str = "pipeline_wrapper"
) -> Callable[[dict[str, object]], object]:
    from fi.alk.harness import callback_http_adapter as adapter

    for name in ("hayhooks", "pipeline_wrapper", "shared", "pkg", "pkg.wrapper"):
        monkeypatch.setitem(sys.modules, name, None)
        del sys.modules[name]
    monkeypatch.setenv("ALK_CALLBACK_ENTRYPOINT", f"{module}:{attribute}")
    return adapter._load_callback()


def _hayhooks_loader_pick(monkeypatch: pytest.MonkeyPatch, attribute: str) -> str:
    """The method the callback adapter's own loader binds for ``pipeline_wrapper:attribute``."""
    from fi.alk.harness import callback_http_adapter as adapter

    monkeypatch.setattr(
        adapter,
        "_adapt_hayhooks_method",
        lambda _bound, method_name=None: method_name or "__call__",
    )
    return _hayhooks_load(monkeypatch, attribute)


def _hayhooks_suggestion(source: str) -> tuple[str, str] | None:
    """The static rule's ``(entrypoint attribute, method)`` for class ``W``."""
    import ast

    from fi.alk.harness.bundle_author_v2 import hayhooks_class_candidates_from_tree

    _handled, candidates = hayhooks_class_candidates_from_tree(ast.parse(source))
    return next((c for c in candidates if c[0].split(".")[0] == "W"), None)


@pytest.mark.parametrize(
    ("source", "method"),
    [
        pytest.param(_HH_WRAPPER + _HH_API, "run_api", id="api"),
        pytest.param(_HH_WRAPPER + _HH_API_ASYNC, "run_api_async", id="api-async"),
        pytest.param(_HH_WRAPPER + _HH_API_ASYNC + _HH_API, "run_api", id="both-apis"),
        pytest.param(_HH_WRAPPER + _HH_CHAT, "run_chat_completion", id="chat"),
        pytest.param(
            _HH_WRAPPER + _HH_CHAT_ASYNC, "run_chat_completion_async", id="chat-async"
        ),
        pytest.param(
            _HH_WRAPPER + _HH_API + _HH_CHAT, "run_chat_completion", id="chat-and-api"
        ),
        pytest.param(
            _HH_WRAPPER + _HH_API + _HH_API_ASYNC + _HH_CHAT_ASYNC,
            "run_chat_completion_async",
            id="chat-async-and-both-apis",
        ),
        pytest.param(
            _HH_WRAPPER + _HH_CHAT_ASYNC + _HH_CHAT,
            "run_chat_completion",
            id="both-chats",
        ),
        pytest.param(
            _HH_WRAPPER
            + "    def run_chat_completion(self, *, messages, extra=1, **kwargs): return messages\n"
            + _HH_API,
            "run_chat_completion",
            id="keyword-only-messages",
        ),
        pytest.param(
            _HH_WRAPPER + _HH_CHAT_UNFILLABLE + _HH_API,
            "run_api",
            id="unknown-required-parameter-falls-back-to-api",
        ),
        pytest.param(
            _HH_WRAPPER
            + "    def run_chat_completion(self, messages, *, tenant): return tenant\n"
            + _HH_API,
            "run_api",
            id="unknown-required-keyword-falls-back-to-api",
        ),
        pytest.param(
            _HH_WRAPPER
            + "    def run_chat_completion(self, model, messages, body, /): return messages\n"
            + _HH_API,
            "run_api",
            id="positional-only-chat-falls-back-to-api",
        ),
        pytest.param(
            _HH_WRAPPER
            + "    def run_chat_completion(self, thread_id): return thread_id\n"
            + _HH_API,
            "run_api",
            id="thread-only-chat-falls-back-to-api",
        ),
        pytest.param(
            _HH_WRAPPER + _HH_API_UNFILLABLE, "run_api", id="only-an-unfillable-api"
        ),
        pytest.param(
            _HH_WRAPPER + _HH_API_UNFILLABLE + _HH_API_ASYNC,
            "run_api_async",
            id="unfillable-api-falls-back-to-async-api",
        ),
        pytest.param(
            _HH_WRAPPER + _HH_CHAT_UNFILLABLE + _HH_API_UNFILLABLE,
            "run_api",
            id="nothing-fillable",
        ),
        pytest.param(
            f"{_HH_IMPORT}class P(BasePipelineWrapper):\n{_HH_SETUP}{_HH_CHAT}"
            f"class W(P):\n{_HH_API}",
            "run_chat_completion",
            id="inherited-chat",
        ),
        pytest.param(
            f"{_HH_IMPORT}class P(BasePipelineWrapper):\n{_HH_SETUP}{_HH_CHAT}"
            f"class W(P):\n{_HH_API}{_HH_CHAT_UNFILLABLE}",
            "run_api",
            id="inherited-chat-overridden-as-unfillable",
        ),
        pytest.param(
            f"{_HH_IMPORT}class P(BasePipelineWrapper):\n{_HH_SETUP}{_HH_API}{_HH_CHAT}"
            f"class Left(P): pass\nclass Right(P):\n{_HH_CHAT_UNFILLABLE}"
            "class W(Left, Right): pass\n",
            "run_api",
            id="diamond-right-parent-overrides-chat-as-unfillable",
        ),
        pytest.param(
            f"{_HH_IMPORT}class P(BasePipelineWrapper):\n{_HH_SETUP}{_HH_API}{_HH_CHAT_UNFILLABLE}"
            f"class Left(P): pass\nclass Right(P):\n{_HH_CHAT}"
            "class W(Left, Right): pass\n",
            "run_chat_completion",
            id="diamond-right-parent-overrides-chat-as-fillable",
        ),
        pytest.param(
            f"{_HH_IMPORT}class Mixin:\n{_HH_CHAT}"
            f"class W(Mixin, BasePipelineWrapper):\n{_HH_SETUP}{_HH_API}",
            "run_chat_completion",
            id="mixin-before-the-base",
        ),
        pytest.param(
            f"{_HH_IMPORT}class Mixin:\n{_HH_CHAT}"
            f"class W(BasePipelineWrapper, Mixin):\n{_HH_SETUP}{_HH_API}",
            "run_api",
            id="mixin-hidden-behind-the-base",
        ),
        pytest.param(
            "from hayhooks import BasePipelineWrapper as Base\n"
            f"class W(Base):\n{_HH_SETUP}{_HH_API}{_HH_CHAT}",
            "run_chat_completion",
            id="aliased-base",
        ),
        pytest.param(
            "import hayhooks as hh\n"
            f"class W(hh.BasePipelineWrapper):\n{_HH_SETUP}{_HH_API}{_HH_CHAT}",
            "run_chat_completion",
            id="aliased-module",
        ),
    ],
)
def test_hayhooks_static_rule_picks_the_method_the_loader_binds(
    source: str, method: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "hayhooks.py").write_text(_HAYHOOKS_PARITY_BASE, encoding="utf-8")
    (tmp_path / "pipeline_wrapper.py").write_text(source, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))

    assert _hayhooks_suggestion(source) == ("W", method)
    assert _hayhooks_loader_pick(monkeypatch, "W") == method
    assert _hayhooks_loader_pick(monkeypatch, "W.run_api") == (
        method if "chat" in method else "run_api"
    )


@pytest.mark.parametrize(
    "source",
    [
        pytest.param(f"class W:\n{_HH_SETUP}{_HH_API}{_HH_CHAT}", id="plain-class"),
        pytest.param(
            f"class BasePipelineWrapper: pass\nclass W(BasePipelineWrapper):\n{_HH_API}{_HH_CHAT}",
            id="local-class-named-like-the-base",
        ),
    ],
)
def test_hayhooks_static_rule_and_loader_both_refuse_other_classes(
    source: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "pipeline_wrapper.py").write_text(source, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))

    assert _hayhooks_suggestion(source) is None
    assert _hayhooks_loader_pick(monkeypatch, "W.run_api") == "run_api"
    with pytest.raises(RuntimeError, match="no runnable method"):
        _hayhooks_loader_pick(monkeypatch, "W")


_HH_CHAT_JOIN = (
    "    def run_chat_completion(self, model, messages, body): "
    "return '|'.join(m['content'] for m in messages)\n"
)
_HH_SHARED = f"{_HH_IMPORT}class Shared(BasePipelineWrapper):\n{_HH_SETUP}{_HH_CHAT_JOIN}"
_HH_TRACED = (
    "import functools\n"
    "def traced(fn):\n"
    "    @functools.wraps(fn)\n"
    "    def inner(*args, **kwargs): return fn(*args, **kwargs)\n"
    "    return inner\n"
)
_HH_ANSWER = (
    "def answer(self, model, messages, body):\n"
    "    return '|'.join(m['content'] for m in messages)\n"
)


@pytest.mark.parametrize(
    "files",
    [
        pytest.param(
            {
                "pipeline_wrapper.py": f"{_HH_TRACED}{_HH_WRAPPER}{_HH_API}    @traced\n{_HH_CHAT_JOIN}"
            },
            id="wraps-decorated-chat",
        ),
        pytest.param(
            {
                "pipeline_wrapper.py": f"{_HH_TRACED}{_HH_WRAPPER}    @traced\n{_HH_API}    @traced\n{_HH_CHAT_JOIN}"
            },
            id="wraps-decorated-api-and-chat",
        ),
        pytest.param(
            {
                "pipeline_wrapper.py": f"{_HH_ANSWER}{_HH_WRAPPER}{_HH_API}    run_chat_completion = answer\n"
            },
            id="assigned-chat",
        ),
        pytest.param(
            {
                "pipeline_wrapper.py": f"{_HH_ANSWER}{_HH_WRAPPER}{_HH_API}W.run_chat_completion = answer\n"
            },
            id="chat-assigned-after-the-class",
        ),
        pytest.param(
            {
                "pipeline_wrapper.py": f"import functools\n{_HH_WRAPPER}{_HH_API}"
                "    def _chat(self, model, messages, body, sep):\n"
                "        return sep.join(m['content'] for m in messages)\n"
                "    run_chat_completion = functools.partialmethod(_chat, sep='|')\n"
            },
            id="partialmethod-chat",
        ),
        pytest.param(
            {"pipeline_wrapper.py": f"{_HH_WRAPPER}{_HH_API}    if True:\n    {_HH_CHAT_JOIN}"},
            id="chat-inside-an-if",
        ),
        pytest.param(
            {
                "pipeline_wrapper.py": f"{_HH_IMPORT}Base = BasePipelineWrapper\n"
                f"class W(Base):\n{_HH_SETUP}{_HH_API}{_HH_CHAT_JOIN}"
            },
            id="base-renamed-by-assignment",
        ),
        pytest.param(
            {
                "pipeline_wrapper.py": f"{_HH_IMPORT}class Inner(BasePipelineWrapper):\n"
                f"{_HH_SETUP}{_HH_API}{_HH_CHAT_JOIN}W = Inner\n"
            },
            id="class-alias",
        ),
        pytest.param(
            {
                "shared.py": _HH_SHARED,
                "pipeline_wrapper.py": f"from shared import Shared\nclass W(Shared):\n{_HH_API}",
            },
            id="base-in-another-file",
        ),
        pytest.param(
            {
                "shared.py": _HH_SHARED,
                "pipeline_wrapper.py": f"from shared import *\nclass W(Shared):\n{_HH_API}",
            },
            id="base-from-a-star-import",
        ),
        pytest.param(
            {
                "shared.py": f"class Mixin:\n{_HH_CHAT_JOIN}",
                "pipeline_wrapper.py": f"{_HH_IMPORT}from shared import Mixin\n"
                f"class W(Mixin, BasePipelineWrapper):\n{_HH_SETUP}{_HH_API}",
            },
            id="mixin-in-another-file",
        ),
        pytest.param(
            {
                "pkg/__init__.py": "from .wrapper import W\n",
                "pkg/wrapper.py": _HH_WRAPPER + _HH_API + _HH_CHAT_JOIN,
            },
            id="package-re-export",
        ),
    ],
)
def test_a_sealed_hayhooks_run_api_answers_with_the_chat_the_class_does(
    files: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fi.alk.harness import bundle_author_v2 as author

    for name, source in {"hayhooks.py": _HAYHOOKS_PARITY_BASE, **files}.items():
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(source, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    module = "pipeline_wrapper" if "pipeline_wrapper.py" in files else "pkg"

    plan = author.resolve_environment_plan(
        tmp_path,
        _job(connector="auto"),
        contract_interface_kind="callable",
        contract_modality="chat",
        contract_runtime={
            "execution": "auto",
            "command": [],
            "interface": {
                "kind": "callable",
                "protocol": "fi.alk",
                "entrypoint": f"{module}:W.run_api",
            },
        },
    )
    control = next(p for p in plan.processes if p.name == plan.control_service)
    sealed = control.environment["ALK_CALLBACK_ENTRYPOINT"]
    assert sealed == f"{module}:W.run_api"
    attributes = {"W", sealed.partition(":")[2]}
    if module == "pipeline_wrapper":
        suggestion = _hayhooks_suggestion(files["pipeline_wrapper.py"])
        attributes |= {suggestion[0]} if suggestion else set()
    conversation = [{"role": "user", "content": text} for text in ("first", "second")]
    for attribute in attributes:
        callback = _hayhooks_load(monkeypatch, attribute, module)
        reply = callback({"messages": conversation, "new_message": conversation[-1]})
        assert reply == "first|second", attribute


@pytest.mark.parametrize(
    ("source", "class_pick", "suggested", "pinned"),
    [
        pytest.param(
            _HH_WRAPPER + _HH_CHAT_STUB + _HH_API,
            "run_chat_completion",
            ("W.run_api", "run_api"),
            "run_api",
            id="loader-binds-a-stub-so-the-method-is-pinned",
        ),
        pytest.param(
            _HH_WRAPPER + _HH_CHAT_STUB + _HH_API_UNFILLABLE + _HH_API_ASYNC,
            "run_chat_completion",
            ("W.run_api_async", "run_api_async"),
            "run_api",
            id="pinned-api-is-the-fillable-one",
        ),
        pytest.param(
            _HH_WRAPPER + _HH_CHAT_STUB + _HH_CHAT_ASYNC + _HH_API,
            "run_chat_completion",
            ("W.run_chat_completion_async", "run_chat_completion_async"),
            "run_chat_completion_async",
            id="stub-before-a-real-async-chat",
        ),
        pytest.param(
            _HH_WRAPPER
            + "    @staticmethod\n"
            + "    def run_chat_completion(model, messages, body): return messages\n"
            + _HH_API,
            "run_chat_completion",
            ("W.run_api", "run_api"),
            "run_api",
            id="staticmethod-chat-is-not-bound-to-the-wrapper",
        ),
        pytest.param(
            _HH_WRAPPER + _HH_CHAT + "    def __call__(self, query): return query\n",
            "__call__",
            ("W.run_chat_completion", "run_chat_completion"),
            "run_chat_completion",
            id="call-hides-the-run-methods",
        ),
        pytest.param(
            _HH_WRAPPER + _HH_CHAT_PROMPT + _HH_API,
            "run_chat_completion",
            ("W", "run_chat_completion"),
            "run_api",
            id="chat-without-messages-does-not-replace-a-pinned-api",
        ),
        pytest.param(
            _HH_WRAPPER + _HH_CHAT_PROMPT + _HH_CHAT_ASYNC + _HH_API,
            "run_chat_completion",
            ("W.run_chat_completion_async", "run_chat_completion_async"),
            "run_chat_completion_async",
            id="chat-with-messages-beats-one-without",
        ),
        pytest.param(
            _HH_WRAPPER
            + _HH_CHAT_UNFILLABLE
            + "    def run(self, query): return query\n",
            "run",
            ("W", "run_chat_completion"),
            "run_api",
            id="plain-run-fallback-is-not-read",
        ),
    ],
)
def test_hayhooks_static_rule_differs_from_the_loader_only_here(
    source: str,
    class_pick: str,
    suggested: tuple[str, str],
    pinned: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "hayhooks.py").write_text(_HAYHOOKS_PARITY_BASE, encoding="utf-8")
    (tmp_path / "pipeline_wrapper.py").write_text(source, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))

    assert _hayhooks_suggestion(source) == suggested
    assert _hayhooks_loader_pick(monkeypatch, "W") == class_pick
    assert _hayhooks_loader_pick(monkeypatch, "W.run_api") == pinned
    if "." in suggested[0]:
        assert _hayhooks_loader_pick(monkeypatch, suggested[0]) == suggested[1]
