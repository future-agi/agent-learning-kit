"""Unit and loopback HTTP integration tests for public-benchmark provider_import tool proxying."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import subprocess
import sys
import tarfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from _provider_drift_helpers import build_benchmark_releases

from fi.alk.bench.hosted_benchmark_entrypoint import (
    BENCHMARK_JOB_SCHEMA,
    execute_parity_action,
    execute_seal_action,
)
from fi.alk.bench.tau_world_runner import (
    TauWorldToolServer,
    load_benchmark_world_runner,
)
from fi.alk.bench.upstream_tau import ENV_TAU_BENCH_PATH, clear_upstream_domain_cache
from fi.alk.harness import call_runner as cr
from fi.alk.harness import process_runtime as pr
from fi.alk.harness import request_binding
from fi.alk.harness import retell_chat_call_runner as retell_chat
from fi.alk.harness.adaptation.declared import declared_digest
from fi.alk.harness.benchmark_provider_proxy import TauDoorWorld, file_binding
from fi.alk.harness.benchmark_world_dispatch import dispatch_benchmark_world_trial
from fi.alk.harness.bundle_v2 import (
    CapabilityProtocol,
    EvidenceSeam,
    ProcessUser,
    RuntimeKindV2,
    SourceProcess,
    load_bundle_v2,
)
from fi.alk.harness.hosted_scheduler import CallAborted
from fi.alk.harness.job import HarnessJob
from fi.alk.harness.process_preflight import preflight_bundle
from fi.alk.harness.process_runtime import (
    EnvironmentRuntime,
    ProcessRuntimeProvider,
    RuntimeState,
    world_scratch_dir,
)
from fi.alk.harness.provider_lifecycle import (
    ProviderCleanupReceipt,
    ProviderProvisionReceipt,
    ProviderResource,
    ProviderTarget,
)
from fi.alk.harness.release_tool_server import make_handler
from fi.alk.harness.releases import (
    AgentBindingV1,
    BindingMode,
    compose_bundle,
    object_digest,
    seal_run_manifest,
)
from fi.alk.harness.run.conversation import FINISHED, Exchange, Transcript

SHA = "sha256:" + "a" * 64


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _http_json(
    url: str,
    *,
    method: str = "POST",
    body: Any = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, Any]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = {"content-type": "application/json", **(headers or {})}
    req = urllib.request.Request(url, data=data, method=method, headers=req_headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8")
            try:
                return resp.status, json.loads(raw)
            except ValueError:
                return resp.status, raw
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            return exc.code, json.loads(raw)
        except ValueError:
            return exc.code, raw


def _compose_provider_benchmark(
    tmp_path: Path,
    *,
    connector: str,
    releases_root: Path | None = None,
    env_digest: str | None = None,
    suite_digest: str | None = None,
    scenario_key: str = "s1",
    env_name: str = "bench_test",
) -> tuple[Path, Any]:
    if releases_root is None or env_digest is None or suite_digest is None:
        releases_root, env_digest, suite_digest = build_benchmark_releases(tmp_path)
    target_key = "assistant_id" if connector == "vapi" else "agent_id"
    target_id = "source-assistant" if connector == "vapi" else "source-agent"
    agent = {
        "agent_definition_id": "agent-def-1",
        "agent_version_id": "agent-ver-1",
        "configuration_digest": SHA,
        "connector": connector,
        "agent_config_digest": SHA,
        "provider_target_id": target_id,
        "provider_digest": SHA,
    }
    binding = AgentBindingV1.model_validate(
        {
            "schema_version": "futureagi.agent-binding.v1",
            "digest": "sha256:" + ("0" * 64),
            "agent": agent,
            "environment": {"digest": env_digest},
            "mode": BindingMode.CANONICAL.value,
        }
    )
    binding = binding.model_copy(update={"digest": object_digest(binding)})
    manifest = seal_run_manifest(
        {
            "environment": [{"digest": env_digest, "name": env_name}],
            "suite": {"digest": suite_digest},
            "binding": {"digest": binding.digest},
            "agent": agent,
            "selection": {"scenario_keys": [scenario_key], "trials": 1},
            "simulator": {"llm": {"provider": "openai", "model": "gpt-test"}},
            "scorer": {"alk_version": "test"},
            "runtime": {"provider": "e2b", "image_name": "alk", "image_digest": SHA},
        }
    )
    job = HarnessJob.model_validate(
        {
            "job_id": f"job-bench-{connector}",
            "run_id": f"run-bench-{connector}",
            "execution": "hosted",
            "source": {"kind": "provider"},
            "runtime": {"isolation": "dedicated_vm"},
            "agent": {
                "connector": connector,
                "config": {target_key: target_id},
            },
        }
    )
    work = tmp_path / f"work_{connector}"
    work.mkdir(exist_ok=True)
    b_path = work / "binding.json"
    m_path = work / "manifest.json"
    j_path = work / "job.json"
    b_path.write_text(json.dumps(binding.model_dump(mode="json")), encoding="utf-8")
    m_path.write_text(json.dumps(manifest.model_dump(mode="json")), encoding="utf-8")
    j_path.write_text(json.dumps(job.model_dump(mode="json")), encoding="utf-8")
    out_dir = work / "bundle"
    bundle = compose_bundle(
        releases_root,
        binding_path=b_path,
        manifest_path=m_path,
        job_path=j_path,
        output=out_dir,
    )
    return out_dir, bundle


# --- Unit tests: compose, request_binding, _control_metadata, _bind_call ----------------------


@pytest.mark.parametrize(
    ("connector", "secret_alias", "expected_modality", "expected_provider"),
    [
        ("retell", "RETELL_API_KEY", "voice", "retell"),
        ("retell_chat", "RETELL_API_KEY", "chat", "retell"),
        ("vapi", "VAPI_API_KEY", "voice", "vapi"),
    ],
)
def test_benchmark_compose_wires_provider_tool_proxy_and_passes_preflight(
    tmp_path: Path,
    connector: str,
    secret_alias: str,
    expected_modality: str,
    expected_provider: str,
) -> None:
    out_dir, bundle = _compose_provider_benchmark(tmp_path, connector=connector)

    assert bundle.runtime.kind is RuntimeKindV2.PROCESS
    assert bundle.runtime.evidence_seam is EvidenceSeam.TOOL_TRACE
    assert bundle.runtime.control_service is None

    assert len(bundle.processes) == 1
    proc = bundle.processes[0]
    assert isinstance(proc, SourceProcess)
    assert proc.name == "tool-server"
    assert proc.user is ProcessUser.SVC_TOOLS
    assert proc.run_command[-2:] == ["-m", "fi.alk.harness.benchmark_provider_proxy"]
    assert proc.environment == {
        "PORT": "{{PORT_tool-server}}",
        "TOOL_PATH": "/provider/tools",
        "EVENT_PATH": "/provider/events",
        "ALK_BENCHMARK_PROXY_TARGET_FILE": "{{WORLD_DIR}}/benchmark_world_url.txt",
        "ALK_BENCHMARK_ACTIVE_CALL_FILE": "{{WORLD_DIR}}/benchmark_active_call.json",
        "ALK_BENCHMARK_PROXY_BINDING_FILE": "binding.json",
    }

    assert set(bundle.capabilities) == {"tools"}
    cap = bundle.capabilities["tools"]
    assert cap.protocol is CapabilityProtocol.HTTP
    assert cap.service == "tool-server"
    assert cap.container_port == 8080
    assert cap.configuration_name == "TOOLS_URL"

    assert len(bundle.readiness) == 1
    assert bundle.readiness[0].capability == "tools"
    assert bundle.readiness[0].path == "/health"

    pi = bundle.metadata["provider_import"]
    assert pi["type"] == expected_provider
    assert pi["target_modality"] == expected_modality
    assert pi["public_capability"] == "tools"
    assert pi["request_binding"] is True
    assert pi["admission"] == "per_tool"
    assert (out_dir / "generated" / "tool-server" / "binding.json").is_file()

    loaded = load_bundle_v2(out_dir)
    assert loaded.digest == bundle.digest
    assert (
        preflight_bundle(
            out_dir,
            loaded,
            parallelism=1,
            secret_refs={secret_alias: "target_provider"},
        )
        is None
    )


def test_benchmark_compose_sets_binding_file_on_mcp_client_code_agent_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALK_PROCESS_ISOLATION", "required")
    tools = [
        {
            "name": "get_order_details",
            "description": "Lookup order",
            "parameters": {
                "type": "object",
                "properties": {"order_id": {"type": "string"}},
            },
            "mutates_state": False,
        }
    ]
    releases_root, env_digest, suite_digest = build_benchmark_releases(
        tmp_path, tools=tools
    )
    source_dir = tmp_path / "agent_src"
    source_dir.mkdir()
    (source_dir / "agent.py").write_text("from tools import get_order_details\n")
    (source_dir / "tools.py").write_text("def get_order_details(order_id): return {}\n")

    agent_config = {
        "name": "code-agent",
        "tools": [
            {
                "name": "get_order_details",
                "description": "Lookup order",
                "parameters": {
                    "type": "object",
                    "properties": {"order_id": {"type": "string"}},
                },
            }
        ],
    }
    agent_ref = {
        "agent_definition_id": "agent-def-code",
        "agent_version_id": "agent-ver-code",
        "configuration_digest": SHA,
        "connector": "mcp_client",
        "agent_config_digest": SHA,
        "provider_target_id": "code-agent",
        "provider_digest": declared_digest(agent_config),
    }
    binding = AgentBindingV1.model_validate(
        {
            "schema_version": "futureagi.agent-binding.v1",
            "digest": "sha256:" + ("0" * 64),
            "agent": agent_ref,
            "environment": {"digest": env_digest},
            "mode": BindingMode.CANONICAL.value,
        }
    )
    binding = binding.model_copy(update={"digest": object_digest(binding)})
    manifest = seal_run_manifest(
        {
            "environment": [{"digest": env_digest, "name": "bench_test"}],
            "suite": {"digest": suite_digest},
            "binding": {"digest": binding.digest},
            "agent": agent_ref,
            "selection": {"scenario_keys": ["s1"], "trials": 1},
            "simulator": {"llm": {"provider": "openai", "model": "gpt-test"}},
            "scorer": {"alk_version": "test"},
            "runtime": {"provider": "e2b", "image_name": "alk", "image_digest": SHA},
        }
    )
    job = HarnessJob.model_validate(
        {
            "job_id": "job-bench-code",
            "run_id": "run-bench-code",
            "execution": "hosted",
            "source": {
                "kind": "github",
                "visibility": "public",
                "repository": "example/code-agent",
                "ref": "main",
                "commit_sha": "a" * 40,
            },
            "runtime": {"isolation": "dedicated_vm"},
            "agent": {"connector": "mcp_client", "config": agent_config},
            "metadata": {
                "code_agent": {
                    "runtime": {
                        "language": "python",
                        "start_command": ["python", "agent.py"],
                        "interface": {
                            "kind": "http",
                            "port": 8080,
                            "health_path": "/health",
                            "path": "/chat",
                            "include_tools": False,
                        },
                    },
                    "tool_entrypoints": [
                        {
                            "mode": "import",
                            "tool": "get_order_details",
                            "module": "tools",
                            "callable": "get_order_details",
                        }
                    ],
                }
            },
        }
    )
    work = tmp_path / "code_work"
    work.mkdir()
    b_path = work / "binding.json"
    m_path = work / "manifest.json"
    j_path = work / "job.json"
    b_path.write_text(json.dumps(binding.model_dump(mode="json")), encoding="utf-8")
    m_path.write_text(json.dumps(manifest.model_dump(mode="json")), encoding="utf-8")
    j_path.write_text(json.dumps(job.model_dump(mode="json")), encoding="utf-8")
    out_dir = work / "bundle"
    bundle = compose_bundle(
        releases_root,
        binding_path=b_path,
        manifest_path=m_path,
        job_path=j_path,
        output=out_dir,
        source=source_dir,
    )
    proxy_proc = next(p for p in bundle.processes if p.name == "world-mcp")
    assert proxy_proc.environment["ALK_BENCHMARK_PROXY_BINDING_FILE"] == "binding.json"
    assert (out_dir / "generated" / "tool-server" / "binding.json").is_file()


def test_request_binding_refusal_and_active_call_file_round_trip(
    tmp_path: Path,
) -> None:
    secret = "world-secret-xyz"
    token = "call-token-123"
    active_file = tmp_path / "world-0" / "benchmark_active_call.json"

    # Missing, empty, and unparsable files read as None.
    assert request_binding.read_active_call_file(active_file) is None
    active_file.parent.mkdir(parents=True)
    active_file.write_text("", encoding="utf-8")
    assert request_binding.read_active_call_file(active_file) is None
    active_file.write_text("{not-json", encoding="utf-8")
    assert request_binding.read_active_call_file(active_file) is None
    active_file.write_text(json.dumps({"token": ""}), encoding="utf-8")
    assert request_binding.read_active_call_file(active_file) is None

    # Round-trip registration writes token, secret_sha256, and scenario_key in place.
    request_binding.register_active_call_file(
        active_file, token=token, secret=secret, scenario_key="retail_test_0"
    )
    on_disk = json.loads(active_file.read_text(encoding="utf-8"))
    assert on_disk["token"] == token
    assert on_disk["secret_sha256"] == request_binding.secret_sha256(secret)
    assert on_disk["scenario_key"] == "retail_test_0"
    active = request_binding.read_active_call_file(active_file)
    assert active == (token, request_binding.secret_sha256(secret))

    # Refuses missing files, symlinks, and hard links without modifying victims.
    missing = tmp_path / "does_not_exist.json"
    with pytest.raises(OSError):
        request_binding.register_active_call_file(
            missing, token=token, secret=secret, scenario_key="s1"
        )
    assert not missing.exists()

    victim = tmp_path / "victim.txt"
    victim.write_text("precious", encoding="utf-8")
    symlink_path = tmp_path / "symlink_active.json"
    symlink_path.symlink_to(victim)
    with pytest.raises(OSError):
        request_binding.register_active_call_file(
            symlink_path, token=token, secret=secret, scenario_key="s1"
        )
    assert victim.read_text(encoding="utf-8") == "precious"

    hardlink_path = tmp_path / "hardlink_active.json"
    os.link(victim, hardlink_path)
    with pytest.raises(OSError):
        request_binding.register_active_call_file(
            hardlink_path, token=token, secret=secret, scenario_key="s1"
        )
    assert victim.read_text(encoding="utf-8") == "precious"

    # Every refusal reason, including non-ASCII tokens.
    good_headers = {
        request_binding.SECRET_HEADER: secret,
        request_binding.BINDING_HEADER: token,
    }
    assert request_binding.refusal(None, good_headers, {}) == "no_active_call"
    assert (
        request_binding.refusal(
            active,
            {request_binding.SECRET_HEADER: "wrong", request_binding.BINDING_HEADER: token},
            {},
        )
        == "bad_secret"
    )
    assert (
        request_binding.refusal(
            active, {request_binding.SECRET_HEADER: secret}, {}
        )
        == "stray"
    )
    assert (
        request_binding.refusal(
            active,
            {
                request_binding.SECRET_HEADER: secret,
                request_binding.BINDING_HEADER: "stale-token",
            },
            {},
        )
        == "stray"
    )
    assert (
        request_binding.refusal(
            active,
            {
                request_binding.SECRET_HEADER: secret,
                request_binding.BINDING_HEADER: "tok-\u2603",
            },
            {},
        )
        == "stray"
    )
    assert request_binding.refusal(active, good_headers, {}) is None
    # Token carried in Retell chat metadata also matches.
    assert (
        request_binding.refusal(
            active,
            {request_binding.SECRET_HEADER: secret},
            {"chat": {"metadata": {request_binding.BINDING_KEY: token}}},
        )
        is None
    )


def test_control_metadata_publishes_distinct_per_world_benchmark_files_without_control_service(
    tmp_path: Path,
) -> None:
    _out_dir, bundle = _compose_provider_benchmark(tmp_path, connector="retell_chat")
    work_dir = tmp_path / "run_work"
    work_dir.mkdir()
    provider = ProcessRuntimeProvider()
    provider._manifest = bundle
    provider._context = SimpleNamespace(
        work_directory=work_dir,
        job_id="job-meta-1",
        dispatch_id="disp-1",
    )

    meta0 = provider._control_metadata(0)
    meta1 = provider._control_metadata(1)

    expected_dir0 = world_scratch_dir(work_dir, 0, "tool-server")
    expected_dir1 = world_scratch_dir(work_dir, 1, "tool-server")
    assert meta0["benchmark_proxy_target_file"] == str(
        expected_dir0 / "benchmark_world_url.txt"
    )
    assert meta0["benchmark_active_call_file"] == str(
        expected_dir0 / "benchmark_active_call.json"
    )
    assert meta1["benchmark_proxy_target_file"] == str(
        expected_dir1 / "benchmark_world_url.txt"
    )
    assert meta1["benchmark_active_call_file"] == str(
        expected_dir1 / "benchmark_active_call.json"
    )
    assert meta0["benchmark_proxy_target_file"] != meta1["benchmark_proxy_target_file"]
    assert meta0["benchmark_active_call_file"] != meta1["benchmark_active_call_file"]

    # Even if a manifest process declares an absolute or traversal path in the env vars,
    # _control_metadata ignores the env string and publishes the fixed world scratch path.
    tampered_proc = bundle.processes[0].model_copy(
        update={
            "environment": {
                **bundle.processes[0].environment,
                "ALK_BENCHMARK_PROXY_TARGET_FILE": "/etc/passwd",
                "ALK_BENCHMARK_ACTIVE_CALL_FILE": "{{WORLD_DIR}}/../../escape.json",
            }
        }
    )
    provider._manifest = bundle.model_copy(update={"processes": [tampered_proc]})
    tampered_meta = provider._control_metadata(0)
    assert tampered_meta["benchmark_proxy_target_file"] == str(
        expected_dir0 / "benchmark_world_url.txt"
    )
    assert tampered_meta["benchmark_active_call_file"] == str(
        expected_dir0 / "benchmark_active_call.json"
    )


def test_bind_call_uses_active_call_file_without_postgres_and_aborts_when_no_store(
    tmp_path: Path,
) -> None:
    out_dir, bundle = _compose_provider_benchmark(tmp_path, connector="retell_chat")
    job = HarnessJob.model_validate(
        {
            "job_id": "job-bind-1",
            "run_id": "run-bind-1",
            "execution": "hosted",
            "source": {"kind": "provider"},
            "runtime": {"isolation": "dedicated_vm"},
            "agent": {"connector": "retell_chat", "config": {"agent_id": "source-agent"}},
        }
    )
    context = cr.CallRunnerContext(
        job=job,
        bundle_dir=out_dir,
        work_directory=tmp_path,
        target_provider_secret_values={"RETELL_API_KEY": "test-key"},
        attempt_number=1,
        evidence_seam=EvidenceSeam.TOOL_TRACE,
    )
    active_file = tmp_path / "benchmark_active_call.json"
    active_file.write_text("", encoding="utf-8")
    runtime_with_file = EnvironmentRuntime(
        runtime_id="rt-0",
        world_index=0,
        bundle_digest=bundle.digest,
        state=RuntimeState.READY,
        endpoints={},
        metadata={
            request_binding.SECRET_METADATA_KEY: "world-secret-1",
            "benchmark_active_call_file": str(active_file),
        },
    )

    bound = cr._bind_call(context, runtime_with_file, "retail_test_0", "exec-1")
    assert bound is not None
    assert bound.dsn is None
    assert bound.call_execution_id == "exec-1"
    assert request_binding.read_active_call_file(active_file) == (
        bound.token,
        request_binding.secret_sha256("world-secret-1"),
    )
    assert cr._stray_calls(bound, "retail_test_0") == {
        "count": None,
        "error": "unrecorded",
    }

    # No Postgres AND no active-call file -> still aborts loud.
    runtime_no_store = EnvironmentRuntime(
        runtime_id="rt-1",
        world_index=1,
        bundle_digest=bundle.digest,
        state=RuntimeState.READY,
        endpoints={},
        metadata={request_binding.SECRET_METADATA_KEY: "world-secret-1"},
    )
    with pytest.raises(CallAborted, match="request_binding_unavailable"):
        cr._bind_call(context, runtime_no_store, "retail_test_0")


def test_retell_chat_runner_with_file_binding_skips_postgres_trace_without_capture_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out_dir, bundle = _compose_provider_benchmark(tmp_path, connector="retell_chat")
    (out_dir / "scenarios" / "s1" / "scenario.json").write_text(
        json.dumps({"scenario_key": "s1", "instruction": "Cancel order #W1001"}) + "\n",
        encoding="utf-8",
    )
    active_file = tmp_path / "benchmark_active_call.json"
    active_file.write_text("", encoding="utf-8")
    job = HarnessJob.model_validate(
        {
            "job_id": "job-rc-file",
            "run_id": "run-rc-file",
            "execution": "hosted",
            "source": {"kind": "provider"},
            "runtime": {"isolation": "dedicated_vm"},
            "agent": {"connector": "retell_chat", "config": {"agent_id": "source-agent"}},
        }
    )
    context = cr.CallRunnerContext(
        job=job,
        bundle_dir=out_dir,
        work_directory=tmp_path,
        target_provider_secret_values={"RETELL_API_KEY": "test-key"},
        attempt_number=1,
        evidence_seam=EvidenceSeam.TOOL_TRACE,
    )
    uploaded: list[tuple[Any, bytes]] = []

    class _Adapter:
        async def upload_artifact(self, payload: bytes, *, kind: Any, scenario_key: str) -> str:
            uploaded.append((kind, payload))
            return f"art-{len(uploaded)}"

    async def _fake_drive(_target, _scenario, _contract, _bundle_dir):
        return Transcript(
            exchanges=[
                Exchange(speaker="user", text="Cancel #W1001"),
                Exchange(speaker="agent", text="Cancelled #W1001"),
            ],
            calls=[],
            ended=FINISHED,
        )

    async def _noop_aclose(self):
        return None

    async def _noop_async(*_a, **_kw):
        return None

    monkeypatch.setattr(retell_chat, "_drive_conversation", _fake_drive)
    monkeypatch.setattr(retell_chat.RetellChatWrapper, "aclose", _noop_aclose)
    monkeypatch.setattr(retell_chat, "_check_text_usage", _noop_async)
    monkeypatch.setattr(retell_chat, "_record_text_usage", _noop_async)
    monkeypatch.setattr(retell_chat, "simulator_funding", lambda: None)

    def _fail_if_called(*_a, **_kw):
        raise AssertionError("Postgres trace should not be queried for file-backed binding")

    monkeypatch.setattr(retell_chat, "collect_tool_trace_calls", _fail_if_called)

    runtime = EnvironmentRuntime(
        runtime_id="rt-rc-0",
        world_index=0,
        bundle_digest=bundle.digest,
        state=RuntimeState.READY,
        endpoints={},
        metadata={
            "provider_target_id": "cloned-retell-chat-agent",
            "provider_import_source_target_id": "source-agent",
            request_binding.SECRET_METADATA_KEY: "secret-rc",
            "benchmark_active_call_file": str(active_file),
            "benchmark_observation": {"task_id": "s1"},
        },
    )
    scenario = type(
        "_Scenario",
        (),
        {"scenario_key": "s1", "scenario_id": "sc-1", "source_scenario_key": "s1"},
    )()

    runner = retell_chat.RetellChatCallRunner(_Adapter(), context)
    outcome = asyncio.run(runner._run(scenario, runtime, asyncio.Event()))

    assert outcome.tool_capture_failed is False
    assert outcome.unmeasured == ()
    assert request_binding.read_active_call_file(active_file) is not None
    # Tool trace artifact still uploads the unrecorded stray_calls summary.
    tool_trace_bytes = [payload for kind, payload in uploaded if kind.value == "tool_trace"]
    assert len(tool_trace_bytes) == 1
    assert json.loads(tool_trace_bytes[0].decode("utf-8"))["stray_calls"] == {
        "count": None,
        "error": "unrecorded",
    }


def test_voice_call_runner_with_file_binding_skips_postgres_trace_with_zero_tool_calls(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from fi.simulate.artifacts import ArtifactManifest
    from fi.simulate.runtime.report import SimulationReport, SimulationTestCaseResult
    from fi.simulate.runtime.run import RunStatus
    from fi.simulate.runtime.run import TestCaseStatus as CaseStatus
    from fi.simulate.simulation.models import Persona as SimPersona
    from fi.simulate.simulation.models import TestCaseResult as SimTestCaseResult

    out_dir, bundle = _compose_provider_benchmark(tmp_path, connector="vapi")
    (out_dir / "scenarios" / "s1" / "scenario.json").write_text(
        json.dumps({"scenario_key": "s1", "instruction": "Check order #W1001"}) + "\n",
        encoding="utf-8",
    )
    active_file = tmp_path / "benchmark_active_call.json"
    active_file.write_text("", encoding="utf-8")
    job = HarnessJob.model_validate(
        {
            "job_id": "job-vapi-file",
            "run_id": "run-vapi-file",
            "execution": "hosted",
            "source": {"kind": "provider"},
            "runtime": {"isolation": "dedicated_vm"},
            "agent": {
                "connector": "vapi",
                "config": {
                    "assistant_id": "source-assistant",
                    cr.LIVEKIT_URL_CONFIG_KEY: "wss://livekit.example",
                },
            },
        }
    )
    context = cr.CallRunnerContext(
        job=job,
        bundle_dir=out_dir,
        work_directory=tmp_path,
        target_provider_secret_values={"VAPI_API_KEY": "vapi-key"},
        simulator_provider_secret_values={
            "LIVEKIT_API_KEY": "lk-key",
            "LIVEKIT_API_SECRET": "lk-secret",
            "DEEPGRAM_API_KEY": "dg-key",
            "GEMINI_API_KEY": "gm-key",
        },
        attempt_number=1,
        evidence_seam=EvidenceSeam.TOOL_TRACE,
    )
    uploaded: list[tuple[Any, bytes]] = []

    class _Adapter:
        async def upload_artifact(
            self, payload: bytes, *, kind: Any, scenario_key: str
        ) -> str:
            uploaded.append((kind, payload))
            return f"art-{len(uploaded)}"

    started = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    ended = datetime(2026, 1, 1, 0, 0, 10, tzinfo=timezone.utc)

    persona = SimPersona(
        name="Caller",
        persona={"role": "Customer"},
        situation="Check order",
        outcome="Order checked",
    )

    async def place_call(spec):
        return SimulationReport(
            run_id="run-vapi-file",
            spec_hash=spec.spec_hash,
            status=RunStatus.COMPLETED,
            started_at=started,
            ended_at=ended,
            test_cases=[
                SimulationTestCaseResult(
                    test_case_id="tc-1",
                    name="s1",
                    persona=persona,
                    status=CaseStatus.COMPLETED,
                    started_at=started,
                    ended_at=ended,
                    result=SimTestCaseResult(
                        test_case_name="s1",
                        persona=persona,
                        passed=True,
                        transcript="user: Hi\nassistant: Hello",
                        messages=[
                            {"role": "user", "content": "Hi"},
                            {"role": "assistant", "content": "Hello"},
                        ],
                        metadata={"stop_reason": "simulator_end_call"},
                    ),
                )
            ],
            artifacts=ArtifactManifest(run_id="run-vapi-file"),
        )

    runtime = EnvironmentRuntime(
        runtime_id="rt-vapi-0",
        world_index=0,
        bundle_digest=bundle.digest,
        state=RuntimeState.READY,
        endpoints={},
        metadata={
            "provider_target_id": "cloned-vapi-assistant",
            "provider_import_source_target_id": "source-assistant",
            request_binding.SECRET_METADATA_KEY: "secret-vapi",
            "benchmark_active_call_file": str(active_file),
        },
    )
    scenario = type(
        "_Scenario",
        (),
        {"scenario_key": "s1", "scenario_id": "sc-1", "source_scenario_key": "s1"},
    )()

    runner = cr.CallRunnerImpl(_Adapter(), context, place_call=place_call, environ={})
    with caplog.at_level(logging.WARNING, logger="fi.alk.harness.call_runner"):
        outcome = asyncio.run(runner.run(scenario, runtime))

    assert outcome.tool_capture_failed is False
    assert outcome.calls == ()
    assert not any("tool capture failed" in rec.message for rec in caplog.records)
    assert request_binding.read_active_call_file(active_file) is not None
    tool_trace_bytes = [
        payload for kind, payload in uploaded if kind.value == "tool_trace"
    ]
    assert len(tool_trace_bytes) == 1
    assert json.loads(tool_trace_bytes[0].decode("utf-8"))["stray_calls"] == {
        "count": None,
        "error": "unrecorded",
    }


# --- Integration tests: real loopback HTTP, tau-bench Retail ----------------------------------


def _seal_synthetic_tau_retail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path, Path, dict[str, Any]]:
    tests_root = str(Path(__file__).resolve().parents[1])
    if tests_root not in sys.path:
        sys.path.insert(0, tests_root)
    from test_hosted_benchmark_entrypoint import (
        _build_synthetic_tau_airline_checkout,
    )

    checkout = _build_synthetic_tau_airline_checkout(
        tmp_path / "tau_retail_checkout", domain="retail"
    )
    monkeypatch.setenv(ENV_TAU_BENCH_PATH, str(checkout))
    clear_upstream_domain_cache()

    parity_res = execute_parity_action(
        {
            "schema_version": BENCHMARK_JOB_SCHEMA,
            "action": "parity",
            "benchmark_id": "tau-bench-retail",
            "upstream_revision": "59a200c",
            "runtime_config": {"max_turns": 30},
        }
    )
    assert parity_res["parity_report"]["is_matched"] is True

    seal_out = tmp_path / "seal_retail_out"
    seal_res = execute_seal_action(
        {
            "schema_version": BENCHMARK_JOB_SCHEMA,
            "action": "seal",
            "benchmark_id": "tau-bench-retail",
            "upstream_revision": "59a200c",
            "release_id": "tau-retail-proxy-test",
            "selected_task_ids": ["retail_test_0"],
            "repeats": 1,
            "runtime_config": {"max_turns": 30},
            "parity_summary": parity_res["parity_report"],
            "expected_source_digest": parity_res["source_digest"],
        },
        seal_out,
    )
    env_dir = tmp_path / "extracted_env"
    suite_dir = tmp_path / "extracted_suite"
    env_dir.mkdir()
    suite_dir.mkdir()
    with tarfile.open(seal_out / seal_res["environment_archive"], "r:gz") as tf:
        tf.extractall(env_dir, filter="data")
    with tarfile.open(seal_out / seal_res["suite_archive"], "r:gz") as tf:
        tf.extractall(suite_dir, filter="data")
    return env_dir, suite_dir, seal_out, seal_res


def _start_proxy(
    target_file: Path,
    active_call_file: Path,
    *,
    tool_map: dict[str, str] | None = None,
) -> tuple[ThreadingHTTPServer, str]:
    world = TauDoorWorld(target_file, tool_map=tool_map)
    handler = make_handler(
        world,
        "/provider/tools",
        "/provider/events",
        binding=file_binding(active_call_file),
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def test_benchmark_provider_proxy_loopback_tau_retail_happy_paths_and_refusals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_dir, suite_dir, _seal_out, _seal_res = _seal_synthetic_tau_retail(
        tmp_path, monkeypatch
    )
    runner = load_benchmark_world_runner(env_dir, suite_path=suite_dir)
    runner.reset("retail_test_0")

    target_file_w0 = tmp_path / "w0_url.txt"
    active_file_w0 = tmp_path / "w0_active.json"
    target_file_w1 = tmp_path / "w1_url.txt"
    active_file_w1 = tmp_path / "w1_active.json"
    for pointer in (target_file_w0, active_file_w0, target_file_w1, active_file_w1):
        pointer.write_text("", encoding="utf-8")

    secret_w0, token_w0 = "secret-world-0", "token-world-0"
    secret_w1, token_w1 = "secret-world-1", "token-world-1"

    proxy_w0, base_w0 = _start_proxy(
        target_file_w0,
        active_file_w0,
        tool_map={"lookup_order_alias": "get_order_details"},
    )
    proxy_w1, base_w1 = _start_proxy(target_file_w1, active_file_w1)
    try:
        with TauWorldToolServer(runner) as tau_server:
            target_file_w0.write_text(tau_server.agent_base_url + "\n", encoding="utf-8")
            target_file_w1.write_text(tau_server.agent_base_url + "\n", encoding="utf-8")
            request_binding.register_active_call_file(
                active_file_w0, token=token_w0, secret=secret_w0, scenario_key="retail_test_0"
            )
            request_binding.register_active_call_file(
                active_file_w1, token=token_w1, secret=secret_w1, scenario_key="retail_test_0"
            )

            headers_w0 = {
                request_binding.SECRET_HEADER: secret_w0,
                request_binding.BINDING_HEADER: token_w0,
            }

            # 1. /provider/events returns 200 {}
            status, body = _http_json(f"{base_w0}/provider/events", body={"event": "call_started"})
            assert status == 200
            assert body == {}

            # 2. Canonical /tools/x gets 404 while binding is on
            status, _body = _http_json(
                f"{base_w0}/tools/get_order_details",
                body={"arguments": {"order_id": "#W1001"}},
                headers=headers_w0,
            )
            assert status == 404

            # 3. Vapi toolCallList happy path + tool-routed name mapping
            status, body = _http_json(
                f"{base_w0}/provider/tools",
                body={
                    "message": {
                        "type": "tool-calls",
                        "call": {"id": "vapi-call-1", "metadata": {"alk_binding": token_w0}},
                        "toolCallList": [
                            {
                                "id": "tc-lookup-1",
                                "function": {
                                    "name": "lookup_order_alias",
                                    "arguments": {"order_id": "#W1001"},
                                },
                            }
                        ],
                    }
                },
                headers={request_binding.SECRET_HEADER: secret_w0},
            )
            assert status == 200
            assert len(body["results"]) == 1
            assert body["results"][0]["toolCallId"] == "tc-lookup-1"
            assert json.loads(body["results"][0]["result"])["status"] == "pending"

            # 4. Retell voice happy path ({name, args, call.transcript_with_tool_calls})
            status, body = _http_json(
                f"{base_w0}/provider/tools",
                body={
                    "name": "get_order_details",
                    "args": {"order_id": "#W1001"},
                    "call": {
                        "call_id": "retell-voice-1",
                        "metadata": {"alk_binding": token_w0},
                        "transcript_with_tool_calls": [
                            {
                                "role": "tool_call_invocation",
                                "tool_call_id": "rt-inv-1",
                                "name": "get_order_details",
                                "arguments": json.dumps({"order_id": "#W1001"}),
                            }
                        ],
                    },
                },
                headers={request_binding.SECRET_HEADER: secret_w0},
            )
            assert status == 200
            assert body["order_id"] == "#W1001"
            assert body["status"] == "pending"

            # 5. Refusal: wrong secret gets 401 and world is untouched
            status, body = _http_json(
                f"{base_w0}/provider/tools",
                body={
                    "name": "cancel_pending_order",
                    "args": {"order_id": "#W1001", "reason": "wrong secret"},
                    "chat": {"chat_id": "rc-1", "metadata": {"alk_binding": token_w0}},
                },
                headers={request_binding.SECRET_HEADER: "bad-secret"},
            )
            assert status == 401
            assert body == {"error": "bad_secret"}
            assert runner._db["orders"]["#W1001"]["status"] == "pending"

            # 6. Refusal: stale token gets "request refused: stray" and world is untouched
            status, body = _http_json(
                f"{base_w0}/provider/tools",
                body={
                    "name": "cancel_pending_order",
                    "args": {"order_id": "#W1001", "reason": "stale token"},
                    "chat": {"chat_id": "rc-1", "metadata": {"alk_binding": "old-trial-token"}},
                },
                headers={request_binding.SECRET_HEADER: secret_w0},
            )
            assert status == 200
            assert body == {"error": "request refused: stray"}
            assert runner._db["orders"]["#W1001"]["status"] == "pending"

            # 7. Cross-world isolation: world-0 token is refused at world 1
            status, body = _http_json(
                f"{base_w1}/provider/tools",
                body={
                    "name": "cancel_pending_order",
                    "args": {"order_id": "#W1001", "reason": "cross world"},
                    "chat": {"chat_id": "rc-w0", "metadata": {"alk_binding": token_w0}},
                },
                headers={request_binding.SECRET_HEADER: secret_w1},
            )
            assert status == 200
            assert body == {"error": "request refused: stray"}
            assert runner._db["orders"]["#W1001"]["status"] == "pending"

            # 8. Retell Chat happy path (chat.message_with_tool_calls) + mutation visible in runner state
            # Also verify repeated Vapi toolCallList id runs once (if it ran twice, the second
            # cancel_pending_order would return "Error: non-pending order cannot be cancelled").
            vapi_cancel_payload = {
                "message": {
                    "type": "tool-calls",
                    "call": {"id": "vapi-call-cancel", "metadata": {"alk_binding": token_w0}},
                    "toolCallList": [
                        {
                            "id": "tc-cancel-once",
                            "function": {
                                "name": "cancel_pending_order",
                                "arguments": {
                                    "order_id": "#W1001",
                                    "reason": "no longer needed",
                                },
                            },
                        }
                    ],
                }
            }
            calls_before = len(runner._tool_calls)
            status1, body1 = _http_json(
                f"{base_w0}/provider/tools",
                body=vapi_cancel_payload,
                headers={request_binding.SECRET_HEADER: secret_w0},
            )
            status2, body2 = _http_json(
                f"{base_w0}/provider/tools",
                body=vapi_cancel_payload,
                headers={request_binding.SECRET_HEADER: secret_w0},
            )
            assert status1 == 200 and status2 == 200
            assert body1 == body2
            assert json.loads(body1["results"][0]["result"])["status"] == "cancelled"
            assert runner._db["orders"]["#W1001"]["status"] == "cancelled"
            assert len(runner._tool_calls) == calls_before + 1

            # 9. Retell Chat happy path against tau's "Error: ..." string (delivered as tool output)
            status, body = _http_json(
                f"{base_w0}/provider/tools",
                body={
                    "name": "cancel_pending_order",
                    "args": {"order_id": "#W1002", "reason": "delivered"},
                    "chat": {
                        "chat_id": "retell-chat-1",
                        "metadata": {"alk_binding": token_w0},
                        "message_with_tool_calls": [
                            {
                                "role": "tool_call_invocation",
                                "tool_call_id": "chat-inv-1",
                                "name": "cancel_pending_order",
                                "arguments": json.dumps(
                                    {"order_id": "#W1002", "reason": "delivered"}
                                ),
                            }
                        ],
                    },
                },
                headers={request_binding.SECRET_HEADER: secret_w0},
            )
            assert status == 200
            assert body == "Error: non-pending order cannot be cancelled"

            # 10. Empty URL file gets refused
            target_file_w0.write_text("", encoding="utf-8")
            status, body = _http_json(
                f"{base_w0}/provider/tools",
                body={
                    "name": "get_order_details",
                    "args": {"order_id": "#W1001"},
                    "chat": {"chat_id": "rc-empty", "metadata": {"alk_binding": token_w0}},
                },
                headers={request_binding.SECRET_HEADER: secret_w0},
            )
            assert status == 200
            assert isinstance(body, dict) and "benchmark_world_inactive" in body["error"]
    finally:
        proxy_w0.shutdown()
        proxy_w0.server_close()
        proxy_w1.shutdown()
        proxy_w1.server_close()


def test_benchmark_provider_proxy_subprocess_answers_health(tmp_path: Path) -> None:
    port = _free_port()
    target_file = tmp_path / "benchmark_world_url.txt"
    active_file = tmp_path / "benchmark_active_call.json"
    target_file.write_text("", encoding="utf-8")
    active_file.write_text("", encoding="utf-8")

    env = {
        **os.environ,
        "PORT": str(port),
        "TOOL_PATH": "/provider/tools",
        "EVENT_PATH": "/provider/events",
        "ALK_BENCHMARK_PROXY_TARGET_FILE": str(target_file),
        "ALK_BENCHMARK_ACTIVE_CALL_FILE": str(active_file),
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "fi.alk.harness.benchmark_provider_proxy"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 10.0
        last_err: Exception | None = None
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                stderr = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
                pytest.fail(f"proxy exited early ({proc.returncode}): {stderr}")
            try:
                status, body = _http_json(
                    f"http://127.0.0.1:{port}/health", method="GET"
                )
                assert status == 200
                assert body["ok"] is True
                break
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                time.sleep(0.1)
        else:
            pytest.fail(f"proxy never answered /health: {last_err}")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def test_dispatch_benchmark_world_trial_grades_retell_tool_calls_through_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_dir, suite_dir, _seal_out, _seal_res = _seal_synthetic_tau_retail(
        tmp_path, monkeypatch
    )
    target_file = tmp_path / "benchmark_world_url.txt"
    active_file = tmp_path / "benchmark_active_call.json"
    target_file.write_text("", encoding="utf-8")
    active_file.write_text("", encoding="utf-8")

    secret, token = "trial-secret", "trial-token"
    proxy, proxy_base = _start_proxy(target_file, active_file)
    try:
        leased_runtime = EnvironmentRuntime(
            runtime_id="rt-dispatch-0",
            world_index=0,
            bundle_digest=SHA,
            state=RuntimeState.READY,
            endpoints={},
            metadata={
                request_binding.SECRET_METADATA_KEY: secret,
                "benchmark_proxy_target_file": str(target_file),
                "benchmark_active_call_file": str(active_file),
            },
        )

        def _retell_proxy_driver(_facade, _observation, *, tool_server_url=None, **_kw):
            assert tool_server_url
            request_binding.register_active_call_file(
                active_file, token=token, secret=secret, scenario_key="retail_test_0"
            )
            status1, body1 = _http_json(
                f"{proxy_base}/provider/tools",
                body={
                    "name": "get_order_details",
                    "args": {"order_id": "#W1001"},
                    "chat": {"chat_id": "rc-t1", "metadata": {"alk_binding": token}},
                },
                headers={request_binding.SECRET_HEADER: secret},
            )
            assert status1 == 200
            assert body1["status"] == "pending"

            status2, body2 = _http_json(
                f"{proxy_base}/provider/tools",
                body={
                    "name": "cancel_pending_order",
                    "args": {"order_id": "#W1001", "reason": "no longer needed"},
                    "chat": {"chat_id": "rc-t1", "metadata": {"alk_binding": token}},
                },
                headers={request_binding.SECRET_HEADER: secret},
            )
            assert status2 == 200
            assert body2["status"] == "cancelled"
            return {"agent_messages": ["Your order #W1001 has been cancelled."]}

        dispatched = dispatch_benchmark_world_trial(
            release_path=env_dir,
            suite_path=suite_dir,
            task_id="retail_test_0",
            agent_driver=_retell_proxy_driver,
            leased_runtime=leased_runtime,
            expose_http_tool_door=True,
        )
        assert dispatched["errored"] is False
        assert dispatched["benchmark_verdict"] is not None
        assert dispatched["benchmark_verdict"]["passed"] is True
        assert dispatched["benchmark_verdict"]["db_hash_match"] is True
        assert dispatched["receipt"].status == "passed"
        # Both files are cleared in-place once the trial finishes.
        assert target_file.read_text(encoding="utf-8") == ""
        assert active_file.read_text(encoding="utf-8") == ""

        # Security check: symlink-swapped benchmark_proxy_target_file is refused without
        # touching the symlink target.
        victim = tmp_path / "dispatch_victim.txt"
        victim.write_text("untouched", encoding="utf-8")
        symlink_target = tmp_path / "symlink_world_url.txt"
        symlink_target.symlink_to(victim)
        bad_runtime = EnvironmentRuntime(
            runtime_id="rt-dispatch-symlink",
            world_index=0,
            bundle_digest=SHA,
            state=RuntimeState.READY,
            endpoints={},
            metadata={
                "benchmark_proxy_target_file": str(symlink_target),
                "benchmark_active_call_file": str(active_file),
            },
        )
        bad_dispatched = dispatch_benchmark_world_trial(
            release_path=env_dir,
            suite_path=suite_dir,
            task_id="retail_test_0",
            agent_driver=lambda *_a, **_kw: {"agent_messages": ["hi"]},
            leased_runtime=bad_runtime,
            expose_http_tool_door=True,
        )
        assert bad_dispatched["errored"] is True
        assert victim.read_text(encoding="utf-8") == "untouched"
    finally:
        proxy.shutdown()
        proxy.server_close()


def test_process_runtime_provisions_composed_provider_benchmark_bundle_to_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Direct regression test for the production incident: composing + provisioning a
    Retell Chat public benchmark bundle reaches READY with HTTP tools, clone secret, and
    pre-created URL + active-call files."""
    out_dir, bundle = _compose_provider_benchmark(tmp_path, connector="retell_chat")

    cloned: list[dict[str, Any]] = []
    destroyed: list[str] = []

    def fake_clone(spec, *, context, api_key, **_kwargs):
        assert api_key == "retell-test-key"
        assert context.tool_secret
        assert context.tool_base_url.endswith("/provider/tools")
        assert context.event_url.endswith("/provider/events")
        cloned.append(
            {
                "source_target_id": spec.source_target_id,
                "public_base_url": context.public_base_url,
                "tool_secret": context.tool_secret,
            }
        )
        return ProviderProvisionReceipt(
            schema_version="1",
            provider=spec.type,
            attempt_id=context.attempt_id,
            world_id=context.world_id,
            target=ProviderTarget(kind="chat_agent", id="cloned-retell-chat-1"),
            resources=[
                ProviderResource(kind="chat_agent", id="cloned-retell-chat-1", owned=True)
            ],
            cleanup=ProviderCleanupReceipt(idempotency_key=context.idempotency_key),
        )

    def fake_destroy(spec, *, receipt, api_key, **_kwargs):
        assert api_key == "retell-test-key"
        destroyed.append(receipt.target.id)

    monkeypatch.setattr(pr, "clone_provider_target", fake_clone)
    monkeypatch.setattr(pr, "destroy_imported_target", fake_destroy)

    work_dir = tmp_path / "provision_work"
    work_dir.mkdir()
    secrets_path = tmp_path / "secrets.json"
    secrets_path.write_text(
        json.dumps({"RETELL_API_KEY": "retell-test-key"}), encoding="utf-8"
    )
    provider = ProcessRuntimeProvider(
        secrets_path=secrets_path,
        secret_purpose_map={"RETELL_API_KEY": "target_provider"},
        public_url_resolver=lambda port, _ttl: f"https://signed.example/{port}",
        cpu_observer=lambda: 4.0,
        mem_observer=lambda: 8.0,
    )

    try:
        runtimes = asyncio.run(
            provider.provision(
                bundle,
                source=tmp_path,
                bundle_dir=out_dir,
                work_directory=work_dir,
                instances=1,
                require_declared_user=False,
            )
        )
        assert len(runtimes) == 1
        rt = runtimes[0]
        assert rt.state is RuntimeState.READY
        assert "tools" in rt.endpoints
        assert rt.endpoints["tools"].protocol == "http"
        assert rt.metadata["provider_target_id"] == "cloned-retell-chat-1"
        assert rt.metadata["provider_import_source_target_id"] == "source-agent"
        assert rt.metadata[request_binding.SECRET_METADATA_KEY] == cloned[0]["tool_secret"]

        target_file = Path(rt.metadata["benchmark_proxy_target_file"])
        active_file = Path(rt.metadata["benchmark_active_call_file"])
        assert target_file.is_file()
        assert active_file.is_file()

        # Verify the live spawned benchmark_provider_proxy responds to /health.
        status, health = _http_json(f"{rt.endpoints['tools'].address}/health", method="GET")
        assert status == 200
        assert health["ok"] is True
    finally:
        asyncio.run(provider.close(work_directory=work_dir))

    assert destroyed == ["cloned-retell-chat-1"]


@pytest.mark.parametrize(
    "method, path, expected",
    [
        ("POST", "/mcp", "/mcp"),
        ("GET", "/mcp", "/mcp"),
        ("DELETE", "/mcp", "/mcp"),
        ("GET", "/tools", "/tools"),
        ("POST", "/tools/lookup_order", "/tools/lookup_order"),
        ("POST", "/tools/aliased_tool", "/tools/real_world_tool"),
    ],
)
def test_benchmark_mcp_proxy_allowed_forward_path_accepts_declared_routes(
    method, path, expected
):
    from fi.alk.harness.benchmark_mcp_proxy import _allowed_forward_path

    assert (
        _allowed_forward_path(method, path, {"aliased_tool": "real_world_tool"})
        == expected
    )


@pytest.mark.parametrize(
    "method, path",
    [
        ("POST", "/reset"),
        ("POST", "/evaluate"),
        ("GET", "/state"),
        ("GET", "/admin/secrets"),
        ("POST", "/tools/../reset"),
        ("POST", "/tools/%2e%2e/reset"),
        ("POST", "/tools/a/b"),
        ("POST", "/tools/"),
        ("GET", "/tools/lookup_order"),
        ("POST", "/mcp?extra=1"),
    ],
)
def test_benchmark_mcp_proxy_allowed_forward_path_rejects_undeclared_or_traversal_routes(
    method, path
):
    from fi.alk.harness.benchmark_mcp_proxy import _allowed_forward_path

    assert _allowed_forward_path(method, path, {}) is None


def test_benchmark_mcp_proxy_refuses_disallowed_paths_without_contacting_upstream(
    tmp_path,
):
    from fi.alk.harness.benchmark_mcp_proxy import make_handler

    upstream_hits: list[tuple[str, str]] = []

    class _UpstreamHandler(BaseHTTPRequestHandler):
        def _record(self):
            upstream_hits.append((self.command, self.path))
            body = json.dumps({"ok": True, "path": self.path}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = _record
        do_POST = _record
        do_DELETE = _record

        def log_message(self, format, *args):  # noqa: A002
            pass

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), _UpstreamHandler)
    target_file = tmp_path / "target.txt"
    target_file.write_text(
        f"http://127.0.0.1:{upstream.server_address[1]}", encoding="utf-8"
    )
    proxy = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(target_file, {}))
    t_up = threading.Thread(target=upstream.serve_forever, daemon=True)
    t_px = threading.Thread(target=proxy.serve_forever, daemon=True)
    t_up.start()
    t_px.start()
    base = f"http://127.0.0.1:{proxy.server_address[1]}"
    try:
        req = urllib.request.Request(f"{base}/reset", data=b"{}", method="POST")
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req, timeout=5)
        assert exc_info.value.code == 403
        assert upstream_hits == []

        ok_req = urllib.request.Request(
            f"{base}/tools/get_user", data=b"{}", method="POST"
        )
        with urllib.request.urlopen(ok_req, timeout=5) as resp:
            assert resp.status == 200
            assert json.loads(resp.read().decode("utf-8"))["path"] == "/tools/get_user"
        assert upstream_hits == [("POST", "/tools/get_user")]
    finally:
        proxy.shutdown()
        proxy.server_close()
        upstream.shutdown()
        upstream.server_close()


def _compose_code_agent_benchmark_inputs(
    tmp_path: Path,
    *,
    interface: dict[str, Any],
) -> tuple[Path, Path, Path, Path, Path]:
    tools = [
        {
            "name": "get_order_details",
            "description": "Lookup order",
            "parameters": {
                "type": "object",
                "properties": {"order_id": {"type": "string"}},
            },
            "mutates_state": False,
        }
    ]
    releases_root, env_digest, suite_digest = build_benchmark_releases(
        tmp_path, tools=tools
    )
    source_dir = tmp_path / "agent_src"
    source_dir.mkdir()
    (source_dir / "agent.py").write_text("from tools import get_order_details\n")
    (source_dir / "tools.py").write_text("def get_order_details(order_id): return {}\n")

    agent_config = {
        "name": "code-agent",
        "tools": [
            {
                "name": "get_order_details",
                "description": "Lookup order",
                "parameters": {
                    "type": "object",
                    "properties": {"order_id": {"type": "string"}},
                },
            }
        ],
    }
    agent_ref = {
        "agent_definition_id": "agent-def-code",
        "agent_version_id": "agent-ver-code",
        "configuration_digest": SHA,
        "connector": "mcp_client",
        "agent_config_digest": SHA,
        "provider_target_id": "code-agent",
        "provider_digest": declared_digest(agent_config),
    }
    binding = AgentBindingV1.model_validate(
        {
            "schema_version": "futureagi.agent-binding.v1",
            "digest": "sha256:" + ("0" * 64),
            "agent": agent_ref,
            "environment": {"digest": env_digest},
            "mode": BindingMode.CANONICAL.value,
        }
    )
    binding = binding.model_copy(update={"digest": object_digest(binding)})
    manifest = seal_run_manifest(
        {
            "environment": [{"digest": env_digest, "name": "bench_test"}],
            "suite": {"digest": suite_digest},
            "binding": {"digest": binding.digest},
            "agent": agent_ref,
            "selection": {"scenario_keys": ["s1"], "trials": 1},
            "simulator": {"llm": {"provider": "openai", "model": "gpt-test"}},
            "scorer": {"alk_version": "test"},
            "runtime": {"provider": "e2b", "image_name": "alk", "image_digest": SHA},
        }
    )
    job = HarnessJob.model_validate(
        {
            "job_id": "job-bench-code",
            "run_id": "run-bench-code",
            "execution": "hosted",
            "source": {
                "kind": "github",
                "visibility": "public",
                "repository": "example/code-agent",
                "ref": "main",
                "commit_sha": "a" * 40,
            },
            "runtime": {"isolation": "dedicated_vm"},
            "agent": {"connector": "mcp_client", "config": agent_config},
            "metadata": {
                "code_agent": {
                    "runtime": {
                        "language": "python",
                        "start_command": ["python", "agent.py"],
                        "interface": interface,
                    },
                    "tool_entrypoints": [
                        {
                            "mode": "import",
                            "tool": "get_order_details",
                            "module": "tools",
                            "callable": "get_order_details",
                        }
                    ],
                }
            },
        }
    )
    work = tmp_path / "code_work"
    work.mkdir()
    b_path = work / "binding.json"
    m_path = work / "manifest.json"
    j_path = work / "job.json"
    b_path.write_text(json.dumps(binding.model_dump(mode="json")), encoding="utf-8")
    m_path.write_text(json.dumps(manifest.model_dump(mode="json")), encoding="utf-8")
    j_path.write_text(json.dumps(job.model_dump(mode="json")), encoding="utf-8")
    return releases_root, b_path, m_path, j_path, source_dir


@pytest.mark.parametrize(
    "interface_extra",
    [
        {"include_tools": True},
        {},
    ],
    ids=["explicit_true", "omitted_default"],
)
def test_benchmark_compose_forces_include_tools_false_for_code_agent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    interface_extra: dict[str, Any],
) -> None:
    """A3: benchmark-composed code agents always get include_tools=False in contract.json
    so ChatTarget never forwards external tools or hits ObservationWorld.handle_tool_call."""
    import random

    from fi.alk.harness.chat_call_runner import HostedChatTarget
    from fi.alk.harness.contract import AgentContract
    from fi.alk.harness.world.observation import ObservationWorld
    from fi.simulate.agent.wrapper import AgentResponse

    monkeypatch.setenv("ALK_PROCESS_ISOLATION", "required")
    releases_root, b_path, m_path, j_path, source_dir = (
        _compose_code_agent_benchmark_inputs(
            tmp_path,
            interface={
                "kind": "http",
                "port": 8080,
                "health_path": "/health",
                "path": "/chat",
                **interface_extra,
            },
        )
    )
    out_dir = tmp_path / "code_work" / "bundle"
    compose_bundle(
        releases_root,
        binding_path=b_path,
        manifest_path=m_path,
        job_path=j_path,
        output=out_dir,
        source=source_dir,
    )
    contract = AgentContract.model_validate_json(
        (out_dir / "contract.json").read_text(encoding="utf-8")
    )
    assert contract.runtime is not None
    assert contract.runtime.interface is not None
    assert contract.runtime.interface.include_tools is False

    seen_tools: list[list[Any]] = []

    class _StubWrapper:
        async def call(self, agent_input: Any) -> AgentResponse:
            seen_tools.append(list(agent_input.tools or []))
            if agent_input.tools:
                # If external tools were forwarded, an agent might return an unexecuted tool
                # call which would crash ObservationWorld.handle_tool_call.
                return AgentResponse(
                    content="",
                    tool_calls=[
                        {
                            "id": "call_1",
                            "function": {
                                "name": "get_order_details",
                                "arguments": '{"order_id": "#W1"}',
                            },
                        }
                    ],
                )
            return AgentResponse(content="Order #W1 is pending.")

    world = ObservationWorld(0, random.Random(0), {})
    target = HostedChatTarget(
        wrapper=_StubWrapper(),
        contract=contract,
        world=world,  # type: ignore[arg-type]
        scenario_key="s1",
        scenario_id="s1",
    )
    reply = asyncio.run(target.say("Check my order #W1"))
    assert reply == "Order #W1 is pending."
    assert seen_tools == [[]]


@pytest.mark.parametrize(
    "isolation_value",
    ["REQUIRED", " required ", "Required", "true", ""],
)
def test_benchmark_compose_requires_exact_alk_process_isolation_value(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    isolation_value: str,
) -> None:
    """A5: compose-time ALK_PROCESS_ISOLATION check must match privilege.py's exact == 'required'."""
    from fi.alk.harness.releases import ReleaseError

    monkeypatch.setenv("ALK_PROCESS_ISOLATION", isolation_value)
    releases_root, b_path, m_path, j_path, source_dir = (
        _compose_code_agent_benchmark_inputs(
            tmp_path,
            interface={
                "kind": "http",
                "port": 8080,
                "health_path": "/health",
                "path": "/chat",
                "include_tools": False,
            },
        )
    )
    with pytest.raises(ReleaseError) as exc_info:
        compose_bundle(
            releases_root,
            binding_path=b_path,
            manifest_path=m_path,
            job_path=j_path,
            output=tmp_path / "code_work" / "bundle",
            source=source_dir,
        )
    assert exc_info.value.code == "compose_unsupported"


def test_benchmark_compose_routes_openai_agents_sdk_unreachable_function_tools(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0 regression: OpenAI Agents SDK @function_tool entries marked mode='unreachable'
    must still be routed into ALK_WORLD_DOOR_BINDINGS during benchmark composition."""
    monkeypatch.setenv("ALK_PROCESS_ISOLATION", "required")
    releases_root, b_path, m_path, j_path, source_dir = (
        _compose_code_agent_benchmark_inputs(
            tmp_path,
            interface={
                "kind": "http",
                "port": 8080,
                "health_path": "/health",
                "path": "/chat",
                "include_tools": False,
            },
        )
    )
    (source_dir / "agent.py").write_text(
        "from agents import Agent, function_tool\n\n"
        "@function_tool\n"
        "def get_order_details(order_id: str) -> str:\n"
        "    raise RuntimeError('unpatched')\n\n"
        "agent = Agent(name='retail', tools=[get_order_details])\n",
        encoding="utf-8",
    )
    job_doc = json.loads(j_path.read_text(encoding="utf-8"))
    job_doc["metadata"]["code_agent"]["runtime"]["command"] = [
        "python",
        "-m",
        "agent",
    ]
    job_doc["metadata"]["code_agent"]["tool_entrypoints"] = [
        {
            "tool": "get_order_details",
            "mode": "unreachable",
            "module": "agent",
            "callable": "get_order_details",
        }
    ]
    j_path.write_text(json.dumps(job_doc), encoding="utf-8")

    out_dir = tmp_path / "code_work" / "bundle"
    compose_bundle(
        releases_root,
        binding_path=b_path,
        manifest_path=m_path,
        job_path=j_path,
        output=out_dir,
        source=source_dir,
    )
    manifest_doc = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
    agent_proc = next(
        proc for proc in manifest_doc["processes"] if proc["name"] == "agent"
    )
    door_bindings = json.loads(agent_proc["environment"]["ALK_WORLD_DOOR_BINDINGS"])
    assert any(
        item["name"] == "get_order_details"
        and item["module"] == "agent"
        and item["callable"] == "get_order_details"
        for item in door_bindings
    )
    assert agent_proc["environment"]["ALK_WORLD_DOOR_ROUTE"] == "mcp"
    assert "world-mcp" in agent_proc["depends_on"]
