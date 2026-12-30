"""Tests for HTTP / OpenAI-compatible chat endpoint adaptation, composition, preflight, and runner."""

from __future__ import annotations

import asyncio
import json
import shutil
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from _provider_drift_helpers import stub_postgres_proof
from test_chat_call_runner import _context
from fi.alk import environments
from fi.alk.environments import designed
from fi.alk.harness.adaptation import auto
from fi.alk.harness.adaptation.errors import AdaptationFailure
from fi.alk.harness.adaptation.profile import (
    ADAPTABLE_CONNECTORS,
    http_chat_profile,
    profile_from_file,
    profile_from_job,
    provider_of,
)
from fi.alk.harness.adaptation.workbench import RESULT, Workbench
from fi.alk.harness.bundle_v2 import EvidenceSeam, load_bundle_v2
from fi.alk.harness.call_runner import CallRunnerContext
from fi.alk.harness.chat_worker import IsolatedChatCallRunner
from fi.alk.harness.contract import AgentContract
from fi.alk.harness.hosted_entrypoint import _default_build_call_runner
from fi.alk.harness.hosted_scheduler import CallAborted
from fi.alk.harness.http_chat_call_runner import HttpChatCallRunner
from fi.alk.harness.job import HarnessJob
from fi.alk.harness.outbound import ArtifactKind
from fi.alk.harness.process_preflight import preflight_bundle
from fi.alk.harness.process_runtime import EnvironmentRuntime, RuntimeEndpoint, RuntimeState
from fi.alk.harness.provider_import import provider_profile_digest
from fi.alk.harness.releases import (
    CHAT_CONNECTORS,
    RELEASES_ENVIRONMENT,
    RELEASES_SUITE,
    BindingMode,
    ReleaseError,
    compose_bundle,
    load_environment_release,
    load_suite_release,
    seal_agent_binding,
    seal_run_manifest,
)
from fi.alk.harness.run.conversation import FINISHED, Exchange, Transcript


class _MemoryAdapter:
    def __init__(self) -> None:
        self.uploads: list[tuple[ArtifactKind, bytes]] = []

    async def upload_artifact(
        self,
        data: bytes,
        *,
        kind: ArtifactKind,
        scenario_key: str,
        filename: str | None = None,
    ) -> str:
        del scenario_key, filename
        self.uploads.append((kind, data))
        return f"{kind.value}-{len(self.uploads)}"


class _FakeWorld:
    def __init__(self) -> None:
        self.calls: list[Any] = []

    def _record(self, call: Any) -> None:
        self.calls.append(call)


def _clinic_releases(tmp_path: Path) -> tuple[Path, Path, str, str, list[str]]:
    src = Path(environments.__file__).parent / "clinic_scheduling"
    releases = tmp_path / "releases"
    env_tmp = tmp_path / "env_build"
    suite_dir = releases / RELEASES_SUITE
    designed.build_environment(src, env_tmp)
    designed.build_suite(src, suite_dir, env_tmp)
    stub_postgres_proof(suite_dir)
    env_release = load_environment_release(env_tmp)
    env_dir = releases / RELEASES_ENVIRONMENT / env_release.digest.removeprefix("sha256:")
    env_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(env_tmp), str(env_dir))
    suite_release = load_suite_release(suite_dir)
    scenario_keys = [entry.key for entry in suite_release.scenarios]
    return releases, env_dir, env_release.digest, suite_release.digest, scenario_keys


def _agent_ref(connector: str, digest: str, url: str = "https://agent.example.com/v1/chat/completions") -> dict[str, Any]:
    return {
        "agent_definition_id": "def-1",
        "agent_version_id": "ver-1",
        "configuration_digest": digest,
        "agent_config_digest": digest,
        "connector": connector,
        "provider_target_id": url,
        "provider_digest": digest,
    }


def test_http_chat_connector_registered_across_adaptation_and_compose() -> None:
    assert "http" in ADAPTABLE_CONNECTORS
    assert "chat_endpoint" in ADAPTABLE_CONNECTORS
    assert {"http", "chat_endpoint"} <= CHAT_CONNECTORS
    assert provider_of("http") is None
    assert provider_of("chat_endpoint") is None


def test_http_chat_profile_from_file_and_job_redacts_secrets_and_validates_url() -> None:
    expected_digest = provider_profile_digest(
        http_chat_profile(
            {
                "url": "https://agent.example.com/v1/chat/completions",
                "model": "gpt-4o-mini",
                "instructions": "Be helpful.",
            }
        )
    )
    profile = profile_from_file(
        {
            "provider": "http",
            "url": "https://agent.example.com/v1/chat/completions",
            "model": "gpt-4o-mini",
            "instructions": "Be helpful.",
            "api_key": "should-never-appear-in-profile",
            "agent": _agent_ref("chat_endpoint", expected_digest),
        }
    )
    assert profile.connector == "chat_endpoint"
    assert profile.agent.provider_target_id == "https://agent.example.com/v1/chat/completions"
    assert "should-never-appear-in-profile" not in json.dumps(profile.target)
    assert profile.agent.provider_digest == expected_digest

    local_profile = profile_from_file(
        {
            "provider": "http",
            "url": "https://agent.example.com/v1/chat/completions",
        }
    )
    assert local_profile.connector == "http"

    job = HarnessJob.model_validate(
        {
            "job_id": "job-http-1",
            "run_id": "run-http-1",
            "execution": "hosted",
            "source": {"kind": "provider"},
            "runtime": {"isolation": "dedicated_vm"},
            "agent": {
                "connector": "chat_endpoint",
                "config": {
                    "url": "https://agent.example.com/v1/chat/completions",
                    "model": "gpt-4o-mini",
                    "target_system_prompt": "Be helpful.",
                },
            },
            "metadata": {"adaptation": {"agent": _agent_ref("chat_endpoint", expected_digest)}},
        }
    )
    job_profile = profile_from_job(job, credentials={})
    assert job_profile.agent.provider_digest == expected_digest

    bad_job = job.model_copy(
        update={
            "agent": job.agent.model_copy(update={"config": {"url": "ftp://invalid.local/chat"}})
        }
    )
    with pytest.raises(AdaptationFailure, match="adaptation_job_invalid"):
        profile_from_job(bad_job, credentials={})


def test_workbench_and_auto_adapt_complete_conversation_only_http_chat(
    tmp_path: Path, monkeypatch
) -> None:
    releases, env_dir, _env_digest, _suite_digest, _keys = _clinic_releases(tmp_path)
    cfg = {
        "url": "https://agent.example.com/v1/chat/completions",
        "model": "gpt-4o-mini",
        "instructions": "Follow clinic policy.",
    }
    digest = provider_profile_digest(http_chat_profile(cfg))
    profile = profile_from_file(
        {"provider": "http", **cfg, "agent": _agent_ref("chat_endpoint", digest)}
    )
    out = tmp_path / "adapt_out"
    workbench = Workbench(
        environments=[env_dir],
        suite_root=releases / RELEASES_SUITE,
        output=out,
        postgres_dsn="postgresql://unused/db",
        profile=profile,
    )
    assert workbench.mode is BindingMode.CONVERSATION_ONLY
    assert workbench.is_http_chat is True
    assert workbench.alignment["unscorable"] == []

    async def fake_complete(_messages):
        return json.dumps({"conflicts": []})

    monkeypatch.setattr(auto, "_complete", fake_complete)
    asyncio.run(auto.adapt(workbench))

    result = json.loads((out / RESULT).read_text(encoding="utf-8"))
    assert result["status"] == "completed"
    assert result["binding"]["mode"] == "conversation_only"
    assert result["alignment"]["unscorable"] == []
    approval = workbench.approval_data()
    assert approval["scorable"] == approval["total"] > 0
    assert (out / "binding.json").is_file()


@pytest.mark.parametrize("connector", ["http", "chat_endpoint"])
def test_compose_bundle_and_preflight_support_http_chat_conversation_only(
    tmp_path: Path, connector: str
) -> None:
    releases, env_dir, env_digest, suite_digest, scenario_keys = _clinic_releases(tmp_path)
    cfg = {
        "url": "https://agent.example.com/v1/chat/completions",
        "model": "gpt-4o-mini",
        "instructions": "Help patients book appointments.",
    }
    digest = provider_profile_digest(http_chat_profile(cfg))
    profile = profile_from_file(
        {"provider": "http", **cfg, "agent": _agent_ref(connector, digest)}
    )
    binding = seal_agent_binding(
        {"agent": profile.agent.model_dump(mode="json"), "mode": BindingMode.CONVERSATION_ONLY.value},
        environment_root=env_dir,
    )
    manifest = seal_run_manifest(
        {
            "environment": [{"digest": env_digest, "name": "clinic_scheduling"}],
            "suite": {"digest": suite_digest},
            "binding": {"digest": binding.digest},
            "agent": profile.agent.model_dump(mode="json"),
            "selection": {"scenario_keys": [scenario_keys[0]], "trials": 1},
            "simulator": {"llm": {"provider": "vertex", "model": "gemini-2.5-flash"}},
            "scorer": {"alk_version": "0.3.9"},
            "runtime": {"provider": "e2b", "image_name": "alk", "image_digest": "sha256:" + "1" * 64},
        }
    )
    job = HarnessJob.model_validate(
        {
            "job_id": f"job-{connector}",
            "run_id": f"run-{connector}",
            "execution": "hosted",
            "source": {"kind": "provider"},
            "runtime": {"isolation": "dedicated_vm"},
            "agent": {"connector": connector, "config": cfg},
        }
    )
    case_dir = tmp_path / f"case_{connector}"
    case_dir.mkdir()
    b_path, m_path, j_path = case_dir / "binding.json", case_dir / "manifest.json", case_dir / "job.json"
    b_path.write_text(json.dumps(binding.model_dump(mode="json")), encoding="utf-8")
    m_path.write_text(json.dumps(manifest.model_dump(mode="json")), encoding="utf-8")
    j_path.write_text(json.dumps(job.model_dump(mode="json")), encoding="utf-8")

    bundle_dir = case_dir / "bundle"
    bundle = compose_bundle(
        releases,
        binding_path=b_path,
        manifest_path=m_path,
        job_path=j_path,
        output=bundle_dir,
    )
    loaded = load_bundle_v2(bundle_dir)
    assert loaded.digest == bundle.digest
    assert "provider_import" not in bundle.metadata
    assert bundle.metadata["provider_connect_only"] == {"connector": connector}
    contract = AgentContract.model_validate_json((bundle_dir / "contract.json").read_text(encoding="utf-8"))
    assert contract.modality == "chat"
    assert len(contract.tools) > 0

    # Both with ALK_RUNNER_TARGET_API_KEY and with no API key pass preflight cleanly.
    preflight_bundle(
        bundle_dir,
        loaded,
        parallelism=1,
        secret_refs={"ALK_RUNNER_TARGET_API_KEY": "target_provider"},
    )
    preflight_bundle(bundle_dir, loaded, parallelism=1, secret_refs={})

    # Provider URL mismatch still fails closed.
    wrong_job_path = case_dir / "wrong_job.json"
    wrong_job = job.model_copy(
        update={
            "agent": job.agent.model_copy(
                update={"config": {**cfg, "url": "https://other.example.com/v1/chat/completions"}}
            )
        }
    )
    wrong_job_path.write_text(json.dumps(wrong_job.model_dump(mode="json")), encoding="utf-8")
    with pytest.raises(ReleaseError, match="run_inputs_mismatch"):
        compose_bundle(
            releases,
            binding_path=b_path,
            manifest_path=m_path,
            job_path=wrong_job_path,
            output=case_dir / "wrong_bundle",
        )


def test_compose_bundle_still_refuses_retell_chat_conversation_only(tmp_path: Path) -> None:
    releases, env_dir, env_digest, suite_digest, scenario_keys = _clinic_releases(tmp_path)
    agent = _agent_ref("retell_chat", "sha256:" + "a" * 64, url="agent-1")
    binding = seal_agent_binding(
        {"agent": agent, "mode": BindingMode.CONVERSATION_ONLY.value},
        environment_root=env_dir,
    )
    manifest = seal_run_manifest(
        {
            "environment": [{"digest": env_digest, "name": "clinic_scheduling"}],
            "suite": {"digest": suite_digest},
            "binding": {"digest": binding.digest},
            "agent": agent,
            "selection": {"scenario_keys": [scenario_keys[0]], "trials": 1},
            "simulator": {"llm": {"provider": "vertex", "model": "gemini-2.5-flash"}},
            "scorer": {"alk_version": "0.3.9"},
            "runtime": {"provider": "e2b", "image_name": "alk", "image_digest": "sha256:" + "1" * 64},
        }
    )
    job = HarnessJob.model_validate(
        {
            "job_id": "job-retell-conv",
            "run_id": "run-retell-conv",
            "execution": "hosted",
            "source": {"kind": "provider"},
            "runtime": {"isolation": "dedicated_vm"},
            "agent": {"connector": "retell_chat", "config": {"agent_id": "agent-1"}},
        }
    )
    b_path, m_path, j_path = tmp_path / "b.json", tmp_path / "m.json", tmp_path / "j.json"
    b_path.write_text(json.dumps(binding.model_dump(mode="json")), encoding="utf-8")
    m_path.write_text(json.dumps(manifest.model_dump(mode="json")), encoding="utf-8")
    j_path.write_text(json.dumps(job.model_dump(mode="json")), encoding="utf-8")

    with pytest.raises(ReleaseError) as caught:
        compose_bundle(
            releases,
            binding_path=b_path,
            manifest_path=m_path,
            job_path=j_path,
            output=tmp_path / "out",
        )
    assert caught.value.code == "compose_unsupported"


@pytest.mark.parametrize("connector", ["http", "chat_endpoint"])
def test_entrypoint_routes_http_chat_to_isolated_worker(
    tmp_path: Path, connector: str
) -> None:
    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir()
    (bundle_dir / "contract.json").write_text(
        json.dumps({"agent": "chat", "one_liner": "HTTP chat agent", "modality": "chat", "tools": []}),
        encoding="utf-8",
    )
    job = HarnessJob.model_validate(
        {
            "job_id": "job-route",
            "run_id": "run-route",
            "execution": "hosted",
            "source": {"kind": "provider"},
            "runtime": {"isolation": "dedicated_vm"},
            "agent": {"connector": connector, "config": {"url": "https://example.com/chat"}},
        }
    )
    context = CallRunnerContext(
        job=job,
        bundle_dir=bundle_dir,
        work_directory=tmp_path / "work",
        evidence_seam=EvidenceSeam.TOOL_TRACE,
        target_provider_secret_values={},
        attempt_number=1,
    )
    runner = _default_build_call_runner(SimpleNamespace(), context)
    assert isinstance(runner, IsolatedChatCallRunner)


def test_http_chat_call_runner_executes_openai_chat_turns_and_tool_calls(
    tmp_path: Path, monkeypatch
) -> None:
    import fi.alk.harness.http_chat_call_runner as runner_mod

    observed_requests: list[tuple[dict[str, str], dict[str, Any]]] = []

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            del format, args

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            headers = {k.lower(): v for k, v in self.headers.items()}
            observed_requests.append((headers, body))
            has_tool_result = any(m.get("role") == "tool" for m in body.get("messages") or [])
            if not has_tool_result:
                reply = {
                    "id": "chatcmpl-1",
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "tc-1",
                                        "type": "function",
                                        "function": {
                                            "name": "lookup_balance",
                                            "arguments": json.dumps({"account_id": "acc-42"}),
                                        },
                                    }
                                ],
                            }
                        }
                    ],
                }
            else:
                reply = {
                    "id": "chatcmpl-2",
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "Your balance for acc-42 is $420.",
                            }
                        }
                    ],
                }
            encoded = json.dumps(reply).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        endpoint = f"http://127.0.0.1:{server.server_port}/v1/chat/completions"
        bundle_dir = tmp_path / "bundle"
        (bundle_dir / "scenarios" / "check-balance").mkdir(parents=True)
        (bundle_dir / "contract.json").write_text(
            json.dumps(
                {
                    "agent": "banking-chat",
                    "one_liner": "Banking chat agent",
                    "modality": "chat",
                    "tools": [
                        {
                            "name": "lookup_balance",
                            "args": ["account_id"],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        (bundle_dir / "scenarios" / "check-balance" / "scenario.json").write_text(
            json.dumps(
                {
                    "scenario_key": "check-balance",
                    "scenario_id": "sc-1",
                    "instruction": "Check account acc-42 balance.",
                    "expected_outcome": "Agent tells customer the balance.",
                }
            ),
            encoding="utf-8",
        )

        job = HarnessJob.model_validate(
            {
                "job_id": "job-live-http",
                "run_id": "run-live-http",
                "execution": "hosted",
                "source": {"kind": "provider"},
                "runtime": {"isolation": "dedicated_vm"},
                "agent": {
                    "connector": "chat_endpoint",
                    "config": {
                        "url": endpoint,
                        "model": "gpt-4o-mini",
                        "target_system_prompt": "Always verify balances with lookup_balance.",
                        "headers": {"X-Custom-Tenant": "tenant-1"},
                    },
                },
            }
        )
        secret_token = "tok-super-secret-999"
        context = CallRunnerContext(
            job=job,
            bundle_dir=bundle_dir,
            work_directory=tmp_path / "work",
            evidence_seam=None,
            target_provider_secret_values={"ALK_RUNNER_TARGET_API_KEY": secret_token},
            attempt_number=1,
        )

        class _Door:
            def enter(self, tool_call):
                world.calls.append(
                    SimpleNamespace(
                        name=tool_call.name,
                        arguments=tool_call.arguments,
                        result={"balance": 420},
                        ok=True,
                        refused=False,
                        error=None,
                        at=0.0,
                        runtime_ids={},
                        source="agent",
                    )
                )
                return SimpleNamespace(
                    fault=None, answer=lambda: b'{"balance": 420}'
                )

        world = _FakeWorld()

        class _TargetDoorWorld:
            def __getattr__(self, name: str) -> Any:
                return getattr(world, name)

        async def _drive_once(target, scenario, _contract, _bundle):
            target._door = _Door()
            reply = await target.say("What is the balance for acc-42?")
            return Transcript(
                exchanges=[
                    Exchange("customer", scenario.instruction),
                    Exchange("agent", reply),
                ],
                calls=list(world.calls),
                ended=FINISHED,
            )

        monkeypatch.setattr(runner_mod, "tool_world", lambda *_args: world)
        monkeypatch.setattr(runner_mod, "_drive_conversation", _drive_once)
        adapter = _MemoryAdapter()
        runner = HttpChatCallRunner(adapter, context)
        runtime = EnvironmentRuntime(
            runtime_id="rt-http-1",
            world_index=0,
            bundle_digest="sha256:" + "b" * 64,
            state=RuntimeState.READY,
        )
        runner.started_before_setup(runtime, {"seed": "ok"})
        outcome = asyncio.run(
            runner.run(
                SimpleNamespace(
                    scenario_key="check-balance",
                    source_scenario_key="check-balance",
                    scenario_id="sc-1",
                ),
                runtime,
            )
        )
    finally:
        server.shutdown()
        server.server_close()

    assert len(observed_requests) == 2
    first_headers, first_body = observed_requests[0]
    assert first_headers["authorization"] == f"Bearer {secret_token}"
    assert first_headers["x-custom-tenant"] == "tenant-1"
    assert first_body["model"] == "gpt-4o-mini"
    assert first_body["tools"][0]["function"]["name"] == "lookup_balance"
    assert first_body["messages"][0] == {
        "role": "system",
        "content": "Always verify balances with lookup_balance.",
    }
    assert any(m.get("role") == "tool" and "420" in m.get("content", "") for m in observed_requests[1][1]["messages"])
    assert outcome.messages[-1]["content"] == "Your balance for acc-42 is $420."
    assert [c.name for c in outcome.calls] == ["lookup_balance"]


def test_http_chat_call_runner_sanitizes_secrets_on_http_error(
    tmp_path: Path, monkeypatch
) -> None:
    import fi.alk.harness.http_chat_call_runner as runner_mod

    secret = "sk-secret-do-not-leak-123"
    bundle_dir = tmp_path / "bundle"
    (bundle_dir / "scenarios" / "err").mkdir(parents=True)
    (bundle_dir / "contract.json").write_text(
        json.dumps({"agent": "chat", "one_liner": "HTTP chat agent", "modality": "chat", "tools": []}),
        encoding="utf-8",
    )
    (bundle_dir / "scenarios" / "err" / "scenario.json").write_text(
        json.dumps(
            {
                "scenario_key": "err",
                "scenario_id": "s-1",
                "instruction": "Hi",
                "expected_outcome": "Done",
            }
        ),
        encoding="utf-8",
    )
    job = HarnessJob.model_validate(
        {
            "job_id": "job-err",
            "run_id": "run-err",
            "execution": "hosted",
            "source": {"kind": "provider"},
            "runtime": {"isolation": "dedicated_vm"},
            "agent": {
                "connector": "chat_endpoint",
                "config": {"url": "https://example.com/v1/chat/completions"},
            },
        }
    )
    context = CallRunnerContext(
        job=job,
        bundle_dir=bundle_dir,
        work_directory=tmp_path / "work",
        evidence_seam=None,
        target_provider_secret_values={"ALK_RUNNER_TARGET_API_KEY": secret},
        attempt_number=1,
    )

    class _FailingWrapper:
        def __init__(self, **_kwargs):
            pass

        async def aclose(self):
            return

    async def _boom(*_args, **_kwargs):
        raise runner_mod.HTTPCallFailure(
            {"status_code": 503, "error": f"bad bearer {secret}"}
        )

    monkeypatch.setattr(runner_mod, "HTTPAgentWrapper", _FailingWrapper)
    monkeypatch.setattr(runner_mod, "tool_world", lambda *_args: _FakeWorld())
    monkeypatch.setattr(runner_mod, "_drive_conversation", _boom)

    runner = HttpChatCallRunner(_MemoryAdapter(), context)
    runtime = EnvironmentRuntime(
        runtime_id="rt-err",
        world_index=0,
        bundle_digest="sha256:" + "c" * 64,
        state=RuntimeState.READY,
    )
    with pytest.raises(CallAborted) as caught:
        asyncio.run(
            runner.run(
                SimpleNamespace(scenario_key="err", source_scenario_key="err", scenario_id="s-1"),
                runtime,
            )
        )
    assert caught.value.code == "call_failed"
    assert secret not in str(caught.value)


def _endpoint_runner(tmp_path: Path, config: dict[str, Any]) -> HttpChatCallRunner:
    bundle_dir = tmp_path / "bundle"
    (bundle_dir / "scenarios" / "one").mkdir(parents=True)
    (bundle_dir / "contract.json").write_text(
        json.dumps({"agent": "chat", "one_liner": "Chat agent", "modality": "chat", "tools": []}),
        encoding="utf-8",
    )
    (bundle_dir / "scenarios" / "one" / "scenario.json").write_text(
        json.dumps(
            {"scenario_key": "one", "scenario_id": "s-1", "instruction": "Hi", "expected_outcome": "Done"}
        ),
        encoding="utf-8",
    )
    job = HarnessJob.model_validate(
        {
            "job_id": "job-one",
            "run_id": "run-one",
            "execution": "hosted",
            "source": {"kind": "provider"},
            "runtime": {"isolation": "dedicated_vm"},
            "agent": {"connector": "chat_endpoint", "config": config},
        }
    )
    context = CallRunnerContext(
        job=job,
        bundle_dir=bundle_dir,
        work_directory=tmp_path / "work",
        evidence_seam=None,
        target_provider_secret_values={},
        attempt_number=1,
    )
    return HttpChatCallRunner(_MemoryAdapter(), context)


def _run_endpoint(runner: HttpChatCallRunner) -> None:
    runtime = EnvironmentRuntime(
        runtime_id="rt-one",
        world_index=0,
        bundle_digest="sha256:" + "c" * 64,
        state=RuntimeState.READY,
    )
    asyncio.run(
        runner.run(
            SimpleNamespace(scenario_key="one", source_scenario_key="one", scenario_id="s-1"),
            runtime,
        )
    )


@pytest.mark.parametrize(
    ("config", "code"),
    [
        ({"url": "https://agent.example.com/ws", "transport": "websocket"}, "websocket_url_invalid"),
        ({"url": "wss://agent.example.com/ws"}, "http_chat_url_invalid"),
        ({"transport": "process", "command": ["python", "agent.py"]}, "process_transport_requires_uploaded_code"),
    ],
)
def test_http_chat_call_runner_checks_the_url_against_the_transport(
    tmp_path: Path, config: dict[str, Any], code: str
) -> None:
    with pytest.raises(CallAborted, match=code):
        _run_endpoint(_endpoint_runner(tmp_path, config))


def _classify(tmp_path: Path, monkeypatch, config: dict[str, Any], trace: dict[str, Any]):
    import fi.alk.harness.http_chat_call_runner as runner_mod

    async def _failed(*_args, **_kwargs):
        raise runner_mod.HTTPCallFailure(trace)

    monkeypatch.setattr(runner_mod, "tool_world", lambda *_args: _FakeWorld())
    monkeypatch.setattr(runner_mod, "_drive_conversation", _failed)
    with pytest.raises(CallAborted) as caught:
        _run_endpoint(_endpoint_runner(tmp_path, config))
    return caught.value


_HTTP = {"url": "https://agent.example.com/chat"}
_SSE = {
    "url": "https://agent.example.com/stream",
    "transport": "sse",
    "request_template": {"text": "{{new_message_content}}"},
    "sse": {
        "completion": {"path": "data.type", "values": ["done"]},
        "text": [{"mode": "delta", "path": "data.text"}],
    },
}
_WS = {
    "url": "wss://agent.example.com/chat",
    "transport": "websocket",
    "request_template": {"t": "{{new_message_content}}"},
}


@pytest.mark.parametrize(
    ("config", "trace"),
    [
        # An HTTP turn the client timed out, as the HTTP wrapper reports it.
        (_HTTP, {"status_code": 0, "timeout_error": True, "network_error": True}),
        # An SSE stream that answered 200 and never sent its completion frame.
        (
            _SSE,
            {
                "status_code": 200,
                "timeout_error": True,
                "network_error": False,
                "stream_reason": "sse_deadline",
            },
        ),
        # A WebSocket reply that never completed.
        (_WS, {"status_code": 0, "timeout_error": True, "network_error": False}),
        # A wss:// endpoint whose TLS certificate failed: the socket did open.
        (_WS, {"status_code": 0, "timeout_error": False, "network_error": False}),
        # A socket that broke mid-conversation.
        (_WS, {"status_code": 0, "network_error": True, "connect_failed": False}),
    ],
)
def test_agent_timeouts_and_endpoint_errors_stay_the_agents_as_on_dev(
    tmp_path: Path, monkeypatch, config: dict[str, Any], trace: dict[str, Any]
) -> None:
    from fi.alk.harness.hosted_scheduler import _domain_for, _is_retryable
    from fi.alk.harness.job import FailureDomain

    failure = _classify(tmp_path, monkeypatch, config, {**trace, "error": "no reply"})
    # The code dev gives an HTTP or SSE timeout: the agent's, never retried as ours.
    assert failure.code == "target_agent_failed"
    assert failure.cause is None
    assert _domain_for(failure.code) is FailureDomain.AGENT
    assert _domain_for("target_timeout") is FailureDomain.AGENT
    assert not _is_retryable(failure.code)


@pytest.mark.parametrize("config", [_HTTP, _SSE, _WS])
def test_a_connection_that_never_opened_is_a_connection_problem(
    tmp_path: Path, monkeypatch, config: dict[str, Any]
) -> None:
    failure = _classify(
        tmp_path,
        monkeypatch,
        config,
        {"status_code": 0, "network_error": True, "connect_failed": True, "error": "refused"},
    )
    assert failure.code == "call_failed"
    assert failure.cause is not None and failure.cause.value == "chat_target_refused"


def test_real_transport_traces_flag_only_a_connection_that_never_opened() -> None:
    import socket
    import threading
    import time as _time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from fi.alk.harness.http_chat_call_runner import connection_problem
    from fi.simulate.agent.wrapper import AgentInput
    from fi.simulate.agent.wrappers.http import HTTPAgentWrapper
    from fi.simulate.agent.wrappers.websocket import WebSocketAgentWrapper

    message = {"role": "user", "content": "hi"}
    turn = AgentInput(thread_id="t", messages=[message], new_message=message)

    def trace_of(wrapper):
        response = asyncio.run(wrapper.call(turn))
        return response.metadata["external_agent"]

    closed = socket.socket()
    closed.bind(("127.0.0.1", 0))
    port = closed.getsockname()[1]
    closed.close()

    class Slow(BaseHTTPRequestHandler):
        def do_POST(self):
            _time.sleep(2)

        def log_message(self, *_args):
            pass

    slow = ThreadingHTTPServer(("127.0.0.1", 0), Slow)
    threading.Thread(target=slow.serve_forever, daemon=True).start()
    # A plain TCP server answering a wss:// client: its TLS handshake fails.
    plain = socket.create_server(("127.0.0.1", 0))

    def answer():
        connection, _ = plain.accept()
        connection.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")
        connection.close()

    threading.Thread(target=answer, daemon=True).start()
    # The same for an https:// client.
    plain_http = socket.create_server(("127.0.0.1", 0))

    def answer_http():
        connection, _ = plain_http.accept()
        connection.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")
        connection.close()

    threading.Thread(target=answer_http, daemon=True).start()
    try:
        tls_http = trace_of(
            HTTPAgentWrapper(
                endpoint=f"https://127.0.0.1:{plain_http.getsockname()[1]}/chat", timeout=2
            )
        )
        refused_http = trace_of(
            HTTPAgentWrapper(endpoint=f"http://127.0.0.1:{port}/chat", timeout=2)
        )
        timed_out_http = trace_of(
            HTTPAgentWrapper(
                endpoint=f"http://127.0.0.1:{slow.server_port}/chat", timeout=0.5
            )
        )
        refused_ws = trace_of(
            WebSocketAgentWrapper(
                endpoint=f"ws://127.0.0.1:{port}/chat",
                protocol="json_template",
                request_template={"t": "{{new_message_content}}"},
                timeout=2,
            )
        )
        tls_ws = trace_of(
            WebSocketAgentWrapper(
                endpoint=f"wss://127.0.0.1:{plain.getsockname()[1]}/chat",
                protocol="json_template",
                request_template={"t": "{{new_message_content}}"},
                timeout=2,
            )
        )
    finally:
        slow.shutdown()
        slow.server_close()
        plain.close()
        plain_http.close()
    assert tls_http["success"] is False
    assert tls_http["connect_failed"] is False
    assert connection_problem(tls_http) is None
    assert refused_http["connect_failed"] is True
    assert connection_problem(refused_http).value == "chat_target_refused"
    assert refused_ws["connect_failed"] is True
    assert connection_problem(refused_ws).value == "chat_target_refused"
    assert timed_out_http["timeout_error"] is True
    assert timed_out_http["connect_failed"] is False
    assert connection_problem(timed_out_http) is None
    assert tls_ws["success"] is False
    assert tls_ws["connect_failed"] is False
    assert tls_ws["network_error"] is False
    assert connection_problem(tls_ws) is None


def test_a_failed_tls_handshake_is_not_a_connection_that_never_opened() -> None:
    import ssl

    import httpx

    from fi.simulate.agent.wrappers.http import _never_connected

    def raised(cause: BaseException | None) -> httpx.ConnectError:
        try:
            raise httpx.ConnectError("connect failed") from cause
        except httpx.ConnectError as exc:
            return exc

    def wrapped(cause: BaseException) -> OSError:
        try:
            raise OSError("transport") from cause
        except OSError as exc:
            return exc

    assert _never_connected(raised(None)) is True
    assert _never_connected(raised(ConnectionRefusedError())) is True
    assert _never_connected(raised(ssl.SSLError("WRONG_VERSION_NUMBER"))) is False
    # httpx wraps httpcore's error, which wraps the ssl one.
    assert _never_connected(raised(wrapped(ssl.SSLCertVerificationError("bad cert")))) is False


def test_http_chat_call_runner_reports_an_agent_error_as_the_agents(
    tmp_path: Path, monkeypatch
) -> None:
    import fi.alk.harness.http_chat_call_runner as runner_mod

    async def _failed(*_args, **_kwargs):
        raise runner_mod.HTTPCallFailure({"status_code": 500, "error": "boom"})

    monkeypatch.setattr(runner_mod, "tool_world", lambda *_args: _FakeWorld())
    monkeypatch.setattr(runner_mod, "_drive_conversation", _failed)
    with pytest.raises(CallAborted) as caught:
        _run_endpoint(_endpoint_runner(tmp_path, {"url": "https://agent.example.com/chat"}))
    assert caught.value.code == "target_agent_failed"
    assert caught.value.cause is None


@pytest.mark.parametrize(
    ("status", "body", "code", "reported"),
    [
        (404, "no route for key {key}", "target_agent_failed", "status 404: no route for key <redacted>"),
        (404, "", "target_agent_failed", "status 404"),
        (422, "invalid key {key}", "target_agent_failed", "status 422: invalid key <redacted>"),
        (503, '{"error": "try later"}', "call_failed", "status 503: try later"),
    ],
)
def test_both_http_chat_runners_report_the_endpoint_error_once_without_its_key(
    tmp_path: Path, monkeypatch, status: int, body: str, code: str, reported: str
) -> None:
    import fi.alk.harness.chat_call_runner as hosted_mod
    import fi.alk.harness.http_chat_call_runner as runner_mod

    secret = "tok-super-secret-999"

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            del format, args

        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length") or "0"))
            encoded = body.replace("{key}", secret).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    async def _drive_once(target, *_args, **_kwargs):
        await target.say("Hi")

    for module in (runner_mod, hosted_mod):
        monkeypatch.setattr(module, "tool_world", lambda *_args: _FakeWorld())
        monkeypatch.setattr(module, "_drive_conversation", _drive_once)
    context = replace(
        _context(tmp_path),
        target_provider_secret_values={"ALK_RUNNER_TARGET_API_KEY": secret},
    )
    scenario = SimpleNamespace(scenario_key="one", source_scenario_key="one", scenario_id="scenario-1")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    endpoint_job = HarnessJob.model_validate(
        {
            "job_id": "job-error",
            "run_id": "run-error",
            "execution": "hosted",
            "source": {"kind": "provider"},
            "runtime": {"isolation": "dedicated_vm"},
            "agent": {
                "connector": "chat_endpoint",
                "config": {"url": f"{base}/v1/chat/completions"},
            },
        }
    )
    runtime = EnvironmentRuntime(
        runtime_id="rt-error",
        world_index=0,
        bundle_digest="sha256:" + "d" * 64,
        state=RuntimeState.READY,
        endpoints={
            "target_http": RuntimeEndpoint(capability="target_http", protocol="http", address=base)
        },
    )
    try:
        for prefix, runner_class, run_context in (
            ("http_chat_target_failed", HttpChatCallRunner, replace(context, job=endpoint_job)),
            ("chat_target_failed", hosted_mod.HostedChatCallRunner, context),
        ):
            adapter = _MemoryAdapter()
            with pytest.raises(CallAborted) as caught:
                asyncio.run(runner_class(adapter, run_context).run(scenario, runtime))
            assert caught.value.code == code
            assert str(caught.value) == f"{prefix}: HTTPCallFailure: HTTP target returned {reported}"
            (trace,) = [data.decode() for kind, data in adapter.uploads if kind is ArtifactKind.TRACE]
            assert json.loads(trace)["error"] == f"HTTP target returned {reported}"
            assert secret not in trace
    finally:
        server.shutdown()
        server.server_close()
