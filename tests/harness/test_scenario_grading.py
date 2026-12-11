"""Verify `scenario_grading` emission across all hosted call paths, pre-grading aborts,
immediate flush semantics, and best-effort handling when an older platform rejects it."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk.harness import call_runner as cr
from fi.alk.harness import chat_call_runner as chat
from fi.alk.harness import hosted_agent
from fi.alk.harness import hosted_entrypoint as he
from fi.alk.harness import hosted_scheduler as hs
from fi.alk.harness import outbound as ob
from fi.alk.harness import retell_chat_call_runner as retell
from fi.alk.harness.call_runner import CallRunnerContext, CallRunnerImpl
from fi.alk.harness.chat_worker import IsolatedChatCallRunner
from fi.alk.harness.job import (
    AgentConnection,
    ExecutionMode,
    HarnessJob,
    ProviderExecutionMode,
    RepositorySource,
    SourceKind,
    SourceVisibility,
)
from fi.alk.harness.local_certified_runtime import LocalCertifiedSink
from fi.alk.harness.process_runtime import (
    EnvironmentRuntime,
    RuntimeEndpoint,
    RuntimeState,
)
from fi.alk.harness.run.conversation import Exchange, FINISHED, Transcript
from fi.alk.harness.world.errors import WorldUnavailable
from fi.alk.harness.world.runtime import Call
from fi.simulate.agent.wrapper import AgentResponse
from fi.simulate.artifacts import ArtifactManifest
from fi.simulate.runtime.report import SimulationReport, SimulationTestCaseResult
from fi.simulate.runtime.run import RunStatus
from fi.simulate.runtime.run import TestCaseStatus as CaseStatus
from fi.simulate.runtime.spec import RuntimeIsolation, RuntimeRequirements
from fi.simulate.simulation.models import Persona as SimPersona
from fi.simulate.simulation.models import TestCaseResult as SimTestCaseResult

import test_hosted_entrypoint as entrypoint_tests
import test_hosted_scheduler as scheduler_tests


_VOICE_SECRETS = {
    "LIVEKIT_URL": "wss://example.livekit.cloud",
    "LIVEKIT_API_KEY": "lk-key",
    "LIVEKIT_API_SECRET": "lk-secret",
    "DEEPGRAM_API_KEY": "dg-key",
    "GEMINI_API_KEY": "gm-key",
    "VAPI_API_KEY": "vapi-key",
    "RETELL_API_KEY": "retell-key",
    "SIP_OUTBOUND_TRUNK_ID": "trunk-platform",
    "SIP_OUTBOUND_FROM_NUMBER": "+14155550000",
}


class _RecordingProvisioner:
    def __init__(self, runtime: EnvironmentRuntime) -> None:
        self._runtime = runtime

    async def provision(
        self,
        bundle: Any,
        *,
        source: Path,
        bundle_dir: Path,
        work_directory: Path,
        instances: int,
    ) -> list[EnvironmentRuntime]:
        del bundle, source, bundle_dir, work_directory
        return [
            self._runtime.model_copy(update={"world_index": index})
            for index in range(instances)
        ]

    async def reset(
        self, runtime: EnvironmentRuntime, *, work_directory: Path
    ) -> EnvironmentRuntime:
        del work_directory
        return runtime

    async def healthy(self, runtime: EnvironmentRuntime, *, work_directory: Path) -> bool:
        del runtime, work_directory
        return True

    async def close(self, *, work_directory: Path) -> None:
        del work_directory


def _single_world_pool(
    runtime: EnvironmentRuntime,
    *,
    outbound: Any,
    tmp_path: Path,
) -> hs.WorldPool:
    return hs.WorldPool(
        _RecordingProvisioner(runtime),
        bundle=SimpleNamespace(),
        source=tmp_path / "source",
        bundle_dir=tmp_path / "bundle",
        work_directory=tmp_path / "work",
        instances=1,
        outbound=outbound,
    )


def _write_scenario_bundle(
    tmp_path: Path,
    *,
    scenario_key: str,
    modality: str,
    include_http_interface: bool = False,
) -> Path:
    bundle = tmp_path / "bundle"
    scenario_dir = bundle / "scenarios" / scenario_key
    scenario_dir.mkdir(parents=True, exist_ok=True)
    contract: dict[str, Any] = {
        "agent": "demo-agent",
        "modality": modality,
        "tools": [{"name": "lookup_account", "args": []}],
    }
    if include_http_interface:
        contract["runtime"] = {
            "language": "python",
            "interface": {
                "kind": "http",
                "port": 18080,
                "path": "/chat",
                "protocol": "fi.alk",
            },
        }
    (bundle / "contract.json").write_text(json.dumps(contract), encoding="utf-8")
    (scenario_dir / "scenario.json").write_text(
        json.dumps(
            {
                "scenario_key": scenario_key,
                "name": scenario_key,
                "instruction": "Ask to check the account status.",
                "persona": {"name": "Caller"},
                "outcome": "Account status confirmed.",
            }
        ),
        encoding="utf-8",
    )
    return bundle


def _voice_job(connector: str) -> HarnessJob:
    source = RepositorySource(kind=SourceKind.PROVIDER)
    mode = ProviderExecutionMode.CONNECT_ONLY
    if connector == "livekit":
        config: dict[str, Any] = {
            cr.LIVEKIT_URL_CONFIG_KEY: "wss://example.livekit.cloud",
            "agent_name": "support-agent",
            "target_system_prompt": "You help callers check accounts.",
        }
    elif connector == "vapi":
        config = {
            cr.LIVEKIT_URL_CONFIG_KEY: "wss://example.livekit.cloud",
            "assistant_id": "asst-1",
        }
    elif connector == "retell":
        config = {
            cr.LIVEKIT_URL_CONFIG_KEY: "wss://example.livekit.cloud",
            "agent_id": "agent-1",
        }
    elif connector == "phone":
        config = {
            "phone_number": "+15550100100",
            "target_system_prompt": "You help callers check accounts.",
        }
    else:
        raise ValueError(f"unsupported voice connector: {connector}")
    return HarnessJob(
        job_id="job-voice-1",
        run_id="run-voice-1",
        execution=ExecutionMode.HOSTED,
        source=source,
        agent=AgentConnection(connector=connector, mode=mode, config=config),
        scenario_count=1,
        runtime=RuntimeRequirements(isolation=RuntimeIsolation.DEDICATED_VM, cpu_units=1),
        seed=1,
    )


def _voice_report() -> SimulationReport:
    started_at = datetime.now(timezone.utc)
    ended_at = started_at + timedelta(seconds=12)
    case = SimulationTestCaseResult(
        test_case_id="tc-1",
        status=CaseStatus.COMPLETED,
        persona=SimPersona(
            persona={"name": "Caller"}, situation="check account", outcome="confirmed"
        ),
        result=SimTestCaseResult(
            persona=SimPersona(
                persona={"name": "Caller"}, situation="check account", outcome="confirmed"
            ),
            transcript="caller: hi\nagent: checked",
            messages=[
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": "checked"},
            ],
            metadata={},
        ),
        started_at=started_at,
        ended_at=ended_at,
    )
    return SimulationReport(
        run_id="sim-run-1",
        spec_hash="hash-1",
        status=RunStatus.COMPLETED,
        started_at=started_at,
        ended_at=ended_at,
        test_cases=[case],
        artifacts=ArtifactManifest(run_id="sim-run-1"),
    )


class _ToolWorld:
    def handle_tool_call(self, call: dict[str, Any]) -> Any:
        return SimpleNamespace(content=json.dumps({"ok": True, "tool": call["name"]}))


async def _single_exchange(target: Any, scenario: Any, *_args: Any, **_kwargs: Any) -> Transcript:
    await target.open()
    try:
        answer = await target.say(scenario.instruction)
    finally:
        await target.close()
    return Transcript(
        exchanges=[
            Exchange("customer", scenario.instruction),
            Exchange("agent", answer),
        ],
        calls=[Call(name="lookup_account", arguments={}, result={"ok": True})],
        ended=FINISHED,
    )


@dataclass
class _ScenarioWithSourceKey:
    scenario_key: str
    scenario_id: str
    sub_goals: list[Any]
    source_scenario_key: str | None = None
    requires_tool_evidence: bool = True
    setup: Any = field(default=lambda world: None)
    ready: Any = field(default=lambda world: True)


def test_adapter_scenario_grading_flushes_immediately_with_v14_schema() -> None:
    transport = entrypoint_tests.FakeTransport()
    adapter = entrypoint_tests._build_adapter(transport)

    asyncio.run(adapter.scenario_grading(scenario_key="refund-eligible__t1"))

    assert len(transport.event_records) == 1
    event = transport.event_records[0]
    assert event["type"] == "scenario_grading"
    assert event["stage"] == "running"
    assert event["payload"] == {"scenario_key": "refund-eligible__t1"}
    assert event["digest"] == ob.event_payload_digest({"scenario_key": "refund-eligible__t1"})


@pytest.mark.parametrize(
    ("connector", "modality", "expected_runner_type"),
    [
        ("livekit", "voice", CallRunnerImpl),
        ("vapi", "voice", CallRunnerImpl),
        ("retell", "voice", CallRunnerImpl),
        ("phone", "voice", CallRunnerImpl),
        ("remote", "chat", IsolatedChatCallRunner),
        ("hosted_agent", "chat", IsolatedChatCallRunner),
        ("retell_chat", "chat", IsolatedChatCallRunner),
        ("mcp_client", "chat", IsolatedChatCallRunner),
    ],
)
def test_default_build_call_runner_routes_every_connector(
    tmp_path: Path,
    connector: str,
    modality: str,
    expected_runner_type: type[Any],
) -> None:
    bundle = _write_scenario_bundle(
        tmp_path,
        scenario_key="s1",
        modality=modality,
        include_http_interface=(modality == "chat"),
    )
    transport = entrypoint_tests.FakeTransport()
    adapter = entrypoint_tests._build_adapter(transport)
    if connector in {"livekit", "vapi", "retell", "phone"}:
        job = _voice_job(connector)
    elif connector == "retell_chat":
        job = HarnessJob(
            job_id="job-1",
            run_id="run-1",
            execution=ExecutionMode.HOSTED,
            source=RepositorySource(kind=SourceKind.PROVIDER),
            agent=AgentConnection(
                connector="retell_chat",
                mode=ProviderExecutionMode.CONNECT_ONLY,
                config={"agent_id": "retell-agent-1"},
            ),
            scenario_count=1,
            runtime=RuntimeRequirements(isolation=RuntimeIsolation.DEDICATED_VM, cpu_units=1),
        )
    else:
        job = HarnessJob(
            job_id="job-1",
            run_id="run-1",
            execution=ExecutionMode.HOSTED,
            source=RepositorySource(
                kind=SourceKind.GITHUB,
                repository="org/repo",
                visibility=SourceVisibility.PUBLIC,
                commit_sha="a" * 40,
            ),
            agent=AgentConnection(connector=connector, config={}),
            scenario_count=1,
            runtime=RuntimeRequirements(isolation=RuntimeIsolation.DEDICATED_VM, cpu_units=1),
        )
    context = CallRunnerContext(
        job=job,
        bundle_dir=bundle,
        work_directory=tmp_path / "work",
        evidence_seam=None,
        target_provider_secret_values=_VOICE_SECRETS,
        simulator_provider_secret_values=_VOICE_SECRETS,
        attempt_number=1,
    )
    runner = he._default_build_call_runner(adapter, context)
    assert isinstance(runner, expected_runner_type)


@pytest.mark.parametrize("connector", ["livekit", "vapi", "retell", "phone"])
def test_voice_call_paths_emit_and_flush_scenario_grading_before_grading(
    tmp_path: Path, connector: str
) -> None:
    source_key = "voice-check"
    execution_key = f"{source_key}__t2"
    bundle = _write_scenario_bundle(tmp_path, scenario_key=source_key, modality="voice")
    trace = tmp_path / "agent-tool-calls.jsonl"
    runtime = EnvironmentRuntime(
        runtime_id="rt-voice",
        world_index=0,
        bundle_digest="sha256:" + "a" * 64,
        state=RuntimeState.READY,
        metadata={
            "livekit_agent_name": "support-agent",
            "tool_trace_path": str(trace),
        },
    )
    transport = entrypoint_tests.FakeTransport()
    adapter = entrypoint_tests._build_adapter(transport)
    context = CallRunnerContext(
        job=_voice_job(connector),
        bundle_dir=bundle,
        work_directory=tmp_path / "work",
        evidence_seam=None,
        target_provider_secret_values=_VOICE_SECRETS,
        simulator_provider_secret_values=_VOICE_SECRETS,
        attempt_number=1,
    )
    timeline: list[str] = []

    async def place_call(_spec: Any) -> SimulationReport:
        timeline.append("call_executed")
        assert all(record["type"] != "scenario_grading" for record in transport.event_records)
        trace.write_text(
            json.dumps({"name": "lookup_account", "arguments": {}, "output": {"ok": True}}) + "\n",
            encoding="utf-8",
        )
        return _voice_report()

    runner = CallRunnerImpl(adapter, context, place_call=place_call, environ=_VOICE_SECRETS)
    events_during_check: list[tuple[str, dict[str, Any]]] = []

    def check(_world: Any, calls: Any) -> None:
        assert [call.name for call in calls] == ["lookup_account"]
        timeline.append("check_ran")
        events_during_check.extend(
            (record["type"], record["payload"]) for record in transport.event_records
        )

    async def run_trial() -> hs.RunResult:
        pool = _single_world_pool(runtime, outbound=adapter, tmp_path=tmp_path)
        await pool.start()
        try:
            scheduler = hs.HostedScheduler(
                pool=pool,
                world_factory=scheduler_tests.FakeWorldFactory(),
                call_runner=runner,
                outbound=adapter,
                job_seed=1,
            )
            scenario = _ScenarioWithSourceKey(
                scenario_key=execution_key,
                source_scenario_key=source_key,
                scenario_id="platform-voice-1",
                sub_goals=[scheduler_tests.FakeSubGoal("account_checked", check)],
            )
            return await scheduler.run([scenario])
        finally:
            await pool.close()

    result = asyncio.run(run_trial())
    assert result.receipts[0].status == "passed"
    assert timeline == ["call_executed", "check_ran"]
    assert ("scenario_grading", {"scenario_key": execution_key}) in events_during_check
    event_types = [record["type"] for record in transport.event_records]
    assert event_types.index("scenario_started") < event_types.index("scenario_grading")
    assert ("job-1", execution_key) in transport.receipts


@pytest.mark.parametrize("connector", ["remote", "mcp_client"])
def test_chat_and_mcp_call_paths_emit_and_flush_scenario_grading_before_grading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, connector: str
) -> None:
    source_key = "chat-check"
    execution_key = f"{source_key}__t1"
    bundle = _write_scenario_bundle(
        tmp_path, scenario_key=source_key, modality="chat", include_http_interface=True
    )
    runtime = EnvironmentRuntime(
        runtime_id="rt-chat",
        world_index=0,
        bundle_digest="sha256:" + "b" * 64,
        state=RuntimeState.READY,
        endpoints={
            "target_http": RuntimeEndpoint(
                capability="target_http",
                protocol="http",
                address="http://localhost:18080",
            )
        },
    )
    transport = entrypoint_tests.FakeTransport()
    adapter = entrypoint_tests._build_adapter(transport)

    class Wrapper:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        async def call(self, _request: Any) -> AgentResponse:
            assert all(record["type"] != "scenario_grading" for record in transport.event_records)
            return AgentResponse(content="Account is active.")

    monkeypatch.setattr(chat, "tool_world", lambda *_args: _ToolWorld())
    monkeypatch.setattr(chat, "_drive_conversation", _single_exchange)
    monkeypatch.setattr(chat, "HTTPAgentWrapper", Wrapper)

    job = HarnessJob(
        job_id="job-chat-1",
        run_id="run-chat-1",
        execution=ExecutionMode.HOSTED,
        source=RepositorySource(
            kind=SourceKind.GITHUB,
            repository="org/repo",
            visibility=SourceVisibility.PUBLIC,
            commit_sha="a" * 40,
        ),
        agent=AgentConnection(connector=connector, config={}),
        scenario_count=1,
        runtime=RuntimeRequirements(isolation=RuntimeIsolation.DEDICATED_VM, cpu_units=1),
    )
    context = CallRunnerContext(
        job=job,
        bundle_dir=bundle,
        work_directory=tmp_path / "work",
        evidence_seam=None,
        target_provider_secret_values={},
        attempt_number=1,
    )
    runner = chat.HostedChatCallRunner(adapter, context)
    events_during_check: list[tuple[str, dict[str, Any]]] = []

    def check(_world: Any, calls: Any) -> None:
        assert [call.name for call in calls] == ["lookup_account"]
        events_during_check.extend(
            (record["type"], record["payload"]) for record in transport.event_records
        )

    async def run_trial() -> hs.RunResult:
        pool = _single_world_pool(runtime, outbound=adapter, tmp_path=tmp_path)
        await pool.start()
        try:
            scheduler = hs.HostedScheduler(
                pool=pool,
                world_factory=scheduler_tests.FakeWorldFactory(),
                call_runner=runner,
                outbound=adapter,
                job_seed=1,
            )
            scenario = _ScenarioWithSourceKey(
                scenario_key=execution_key,
                source_scenario_key=source_key,
                scenario_id="platform-chat-1",
                sub_goals=[scheduler_tests.FakeSubGoal("account_checked", check)],
            )
            return await scheduler.run([scenario])
        finally:
            await pool.close()

    result = asyncio.run(run_trial())
    assert result.receipts[0].status == "passed"
    assert ("scenario_grading", {"scenario_key": execution_key}) in events_during_check
    assert ("job-1", execution_key) in transport.receipts


def test_hosted_agent_mcp_call_path_emits_and_flushes_scenario_grading_before_grading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_key = "hosted-agent-check"
    execution_key = f"{source_key}__t3"
    bundle = _write_scenario_bundle(tmp_path, scenario_key=source_key, modality="chat")
    runtime = EnvironmentRuntime(
        runtime_id="rt-hosted-agent",
        world_index=0,
        bundle_digest="sha256:" + "c" * 64,
        state=RuntimeState.READY,
        endpoints={
            hosted_agent.WORLD_MCP_CAPABILITY: RuntimeEndpoint(
                capability=hosted_agent.WORLD_MCP_CAPABILITY,
                protocol="http",
                address="http://127.0.0.1:18081",
                configuration_name=hosted_agent.WORLD_MCP_CAPABILITY,
            ),
            "world_db": RuntimeEndpoint(
                capability="world_db",
                protocol="postgres",
                address="postgresql://nowhere/w",
                configuration_name="world_db",
            ),
        },
    )
    transport = entrypoint_tests.FakeTransport()
    adapter = entrypoint_tests._build_adapter(transport)

    async def fake_converse(*_args: Any, **_kwargs: Any) -> Transcript:
        assert all(record["type"] != "scenario_grading" for record in transport.event_records)
        return Transcript(
            exchanges=[
                Exchange("customer", "Check my account"),
                Exchange("agent", "Done"),
            ],
            ended=FINISHED,
        )

    monkeypatch.setattr(hosted_agent, "_client", lambda: None)
    monkeypatch.setattr(hosted_agent, "_clear_tool_trace_calls", lambda _dsn: None)
    monkeypatch.setattr(
        hosted_agent,
        "_read_tool_trace",
        lambda _runtime: (Call(name="lookup_account", arguments={}, result={"ok": True}),),
    )
    monkeypatch.setattr(hosted_agent, "converse", fake_converse)

    job = HarnessJob.model_validate(
        {
            "job_id": "job-hosted-agent-1",
            "run_id": "run-hosted-agent-1",
            "execution": "hosted",
            "source": {"kind": "provider"},
            "agent": {
                "connector": "hosted_agent",
                "config": {"name": "assistant", "instructions": "help customers"},
            },
            "runtime": {"isolation": "dedicated_vm", "cpu_units": 1},
        }
    )
    context = CallRunnerContext(
        job=job,
        bundle_dir=bundle,
        work_directory=tmp_path / "work",
        evidence_seam=None,
        target_provider_secret_values={},
        attempt_number=1,
    )
    runner = hosted_agent.HostedAgentCallRunner(adapter, context)
    events_during_check: list[tuple[str, dict[str, Any]]] = []

    def check(_world: Any, calls: Any) -> None:
        assert [call.name for call in calls] == ["lookup_account"]
        events_during_check.extend(
            (record["type"], record["payload"]) for record in transport.event_records
        )

    async def run_trial() -> hs.RunResult:
        pool = _single_world_pool(runtime, outbound=adapter, tmp_path=tmp_path)
        await pool.start()
        try:
            scheduler = hs.HostedScheduler(
                pool=pool,
                world_factory=scheduler_tests.FakeWorldFactory(),
                call_runner=runner,
                outbound=adapter,
                job_seed=1,
            )
            scenario = _ScenarioWithSourceKey(
                scenario_key=execution_key,
                source_scenario_key=source_key,
                scenario_id="platform-hosted-agent-1",
                sub_goals=[scheduler_tests.FakeSubGoal("account_checked", check)],
            )
            return await scheduler.run([scenario])
        finally:
            await pool.close()

    result = asyncio.run(run_trial())
    assert result.receipts[0].status == "passed"
    assert ("scenario_grading", {"scenario_key": execution_key}) in events_during_check
    assert ("job-1", execution_key) in transport.receipts


def test_retell_chat_call_path_emits_and_flushes_scenario_grading_before_grading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_key = "retell-chat-check"
    execution_key = f"{source_key}__t2"
    bundle = _write_scenario_bundle(tmp_path, scenario_key=source_key, modality="chat")
    runtime = EnvironmentRuntime(
        runtime_id="rt-retell-chat",
        world_index=0,
        bundle_digest="sha256:" + "d" * 64,
        state=RuntimeState.READY,
    )
    transport = entrypoint_tests.FakeTransport()
    adapter = entrypoint_tests._build_adapter(transport)

    class Wrapper:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        async def call(self, _request: Any) -> AgentResponse:
            assert all(record["type"] != "scenario_grading" for record in transport.event_records)
            return AgentResponse(content="Account is active.")

        async def aclose(self) -> None:
            return

    monkeypatch.setattr(retell, "RetellChatWrapper", Wrapper)
    monkeypatch.setattr(retell, "tool_world", lambda *_args: _ToolWorld())
    monkeypatch.setattr(retell, "_drive_conversation", _single_exchange)

    job = HarnessJob(
        job_id="job-retell-chat-1",
        run_id="run-retell-chat-1",
        execution=ExecutionMode.HOSTED,
        source=RepositorySource(kind=SourceKind.PROVIDER),
        agent=AgentConnection(
            connector="retell_chat",
            mode=ProviderExecutionMode.CONNECT_ONLY,
            config={"agent_id": "retell-chat-agent-1"},
        ),
        scenario_count=1,
        runtime=RuntimeRequirements(isolation=RuntimeIsolation.DEDICATED_VM, cpu_units=1),
    )
    context = CallRunnerContext(
        job=job,
        bundle_dir=bundle,
        work_directory=tmp_path / "work",
        evidence_seam=None,
        target_provider_secret_values={"RETELL_API_KEY": "retell-key"},
        attempt_number=1,
    )
    runner = retell.RetellChatCallRunner(adapter, context)
    events_during_check: list[tuple[str, dict[str, Any]]] = []

    def check(_world: Any, calls: Any) -> None:
        assert [call.name for call in calls] == ["lookup_account"]
        events_during_check.extend(
            (record["type"], record["payload"]) for record in transport.event_records
        )

    async def run_trial() -> hs.RunResult:
        pool = _single_world_pool(runtime, outbound=adapter, tmp_path=tmp_path)
        await pool.start()
        try:
            scheduler = hs.HostedScheduler(
                pool=pool,
                world_factory=scheduler_tests.FakeWorldFactory(),
                call_runner=runner,
                outbound=adapter,
                job_seed=1,
            )
            scenario = _ScenarioWithSourceKey(
                scenario_key=execution_key,
                source_scenario_key=source_key,
                scenario_id="platform-retell-chat-1",
                sub_goals=[scheduler_tests.FakeSubGoal("account_checked", check)],
            )
            return await scheduler.run([scenario])
        finally:
            await pool.close()

    result = asyncio.run(run_trial())
    assert result.receipts[0].status == "passed"
    assert ("scenario_grading", {"scenario_key": execution_key}) in events_during_check
    assert ("job-1", execution_key) in transport.receipts


def test_run_job_flushes_scenario_grading_before_sub_goal_grading_runs() -> None:
    seen_during_check: list[tuple[str, dict[str, Any]]] = []
    harness: entrypoint_tests.Harness | None = None

    def check(_world: Any, _calls: Any) -> None:
        assert harness is not None
        seen_during_check.extend(
            (record["type"], record["payload"])
            for record in harness.transport.event_records
            if record["type"] in {"scenario_started", "scenario_grading"}
        )

    goal = scheduler_tests.FakeSubGoal("verified", check)
    scenario = entrypoint_tests.FakeScenario("trial-a__t2", "platform-trial-a__t2", [goal])
    harness = entrypoint_tests._build_harness(scenarios=[scenario])

    exit_code = entrypoint_tests._run(harness)

    assert exit_code == he.EXIT_OK
    assert seen_during_check == [
        (
            "scenario_started",
            {"scenario_key": "trial-a__t2", "world_index": 0, "scenario_attempt": 1},
        ),
        ("scenario_grading", {"scenario_key": "trial-a__t2"}),
    ]
    assert harness.transport.receipts[("job-1", "trial-a__t2")]["status"] == "passed"


def test_scenario_grading_is_flushed_before_llm_judge_runs(tmp_path: Path) -> None:
    transport = entrypoint_tests.FakeTransport()
    adapter = entrypoint_tests._build_adapter(transport)
    events_during_judge: list[tuple[str, dict[str, Any]]] = []

    async def judge(goal: Any, world: Any, calls: Any, **_kwargs: Any) -> tuple[bool, str]:
        del goal, world, calls
        events_during_judge.extend(
            (record["type"], record["payload"]) for record in transport.event_records
        )
        return True, "agent confirmed account status"

    async def run_trial() -> hs.RunResult:
        runtime = EnvironmentRuntime(
            runtime_id="rt-judge",
            world_index=0,
            bundle_digest="sha256:" + "f" * 64,
            state=RuntimeState.READY,
        )
        pool = _single_world_pool(runtime, outbound=adapter, tmp_path=tmp_path)
        await pool.start()
        try:
            runner = scheduler_tests.FakeCallRunner(
                {"judge-1__t1": scheduler_tests._call_outcome(calls=(hs.Call(name="x", arguments={}),))}
            )
            scheduler = hs.HostedScheduler(
                pool=pool,
                world_factory=scheduler_tests.FakeWorldFactory(),
                call_runner=runner,
                outbound=adapter,
                job_seed=1,
                judge=judge,
            )
            judged_goal = scheduler_tests.FakeSubGoal(
                "polite_confirmation",
                lambda _world, _calls: None,
                judged="Did the agent confirm the account status politely?",
            )
            return await scheduler.run(
                [
                    scheduler_tests.FakeScenario(
                        "judge-1__t1", "id-judge-1", sub_goals=[judged_goal]
                    )
                ]
            )
        finally:
            await pool.close()

    result = asyncio.run(run_trial())
    assert result.receipts[0].status == "passed"
    assert ("scenario_grading", {"scenario_key": "judge-1__t1"}) in events_during_judge
    assert transport.receipts[("job-1", "judge-1__t1")]["status"] == "passed"


@pytest.mark.parametrize(
    "abort_kind",
    [
        "setup_failed",
        "ready_not_ready",
        "canceled_before_call",
        "call_cancelled",
        "call_aborted",
        "call_crashed",
        "worker_limits_not_enforced",
        "zero_sub_goals",
    ],
)
def test_scenario_grading_is_skipped_when_trial_aborts_before_grading(
    abort_kind: str,
) -> None:
    async def scenario() -> None:
        outbound = scheduler_tests.FakeOutbound()
        pool, _ = scheduler_tests._pool(1, outbound=outbound)
        await pool.start()
        cancel_state = {"requested": False}
        def noop_setup(_world: Any) -> None:
            return None

        def always_ready(_world: Any) -> bool:
            return True

        def never_ready(_world: Any) -> bool:
            return False

        setup_fn: Any = noop_setup
        ready_fn: Any = always_ready
        sub_goals = [scheduler_tests.FakeSubGoal("goal", lambda _w, _c: None)]
        runner_script: dict[str, Any] = {
            "s1": scheduler_tests._call_outcome(calls=(hs.Call(name="x", arguments={}),))
        }

        if abort_kind == "setup_failed":
            def failing_setup(_world: Any) -> None:
                raise RuntimeError("seed failed")

            setup_fn = failing_setup
        elif abort_kind == "ready_not_ready":
            ready_fn = never_ready
        elif abort_kind == "canceled_before_call":
            def ready_then_cancel(_world: Any) -> bool:
                cancel_state["requested"] = True
                return True

            ready_fn = ready_then_cancel
        elif abort_kind == "call_cancelled":
            runner_script = {"s1": hs.CallCancelled("stopped mid-call")}
        elif abort_kind == "call_aborted":
            runner_script = {"s1": hs.CallAborted("provider failed", code="target_agent_failed")}
        elif abort_kind == "call_crashed":
            runner_script = {"s1": RuntimeError("unexpected runner crash")}
        elif abort_kind == "worker_limits_not_enforced":
            runner_script = {
                "s1": replace(
                    scheduler_tests._call_outcome(turns=0, calls=()),
                    notices=(
                        {"code": hs.WORKER_LIMITS_NOT_ENFORCED, "message": "limits unavailable"},
                    ),
                )
            }
        elif abort_kind == "zero_sub_goals":
            sub_goals = []

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=scheduler_tests.FakeWorldFactory(),
            call_runner=scheduler_tests.FakeCallRunner(runner_script),
            outbound=outbound,
            job_seed=1,
            cancel_requested=lambda: cancel_state["requested"],
        )
        fake_scenario = _ScenarioWithSourceKey(
            scenario_key="s1",
            scenario_id="id-1",
            setup=setup_fn,
            ready=ready_fn,
            sub_goals=sub_goals,
        )
        result = await scheduler.run([fake_scenario])
        assert result.receipts[0].status == "errored"
        grading_events = [
            payload for event_type, payload in outbound.events if event_type == "scenario_grading"
        ]
        assert grading_events == []
        await pool.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("retry_cause", ["world_unavailable", "evidence_missing"])
def test_scenario_grading_skipped_on_pre_grading_retry_and_emitted_once_on_graded_attempt(
    retry_cause: str,
) -> None:
    async def scenario() -> None:
        outbound = scheduler_tests.FakeOutbound()
        pool, _ = scheduler_tests._pool(2, outbound=outbound)
        await pool.start()
        attempts = {"count": 0}

        class RetryRunner:
            async def run(
                self, scenario_item: Any, runtime: EnvironmentRuntime
            ) -> hs.CallOutcome:
                del scenario_item, runtime
                attempts["count"] += 1
                if attempts["count"] == 1:
                    if retry_cause == "world_unavailable":
                        raise WorldUnavailable("world died mid-call")
                    return scheduler_tests._call_outcome(turns=1, calls=())
                return scheduler_tests._call_outcome(
                    turns=1, calls=(hs.Call(name="lookup_account", arguments={}),)
                )

        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=scheduler_tests.FakeWorldFactory(),
            call_runner=RetryRunner(),
            outbound=outbound,
            job_seed=1,
        )
        result = await scheduler.run(
            [
                scheduler_tests.FakeScenario(
                    "s1",
                    "id-1",
                    sub_goals=[scheduler_tests.FakeSubGoal("goal", lambda _w, _c: None)],
                )
            ]
        )
        assert result.receipts[0].status == "passed"
        assert result.receipts[0].scenario_attempt == 2
        event_names = [name for name, _ in outbound.events]
        assert event_names.count("scenario_grading") == 1
        assert event_names.index("scenario_retried") < event_names.index("scenario_grading")
        await pool.close()

    asyncio.run(scenario())


def test_older_platform_rejecting_scenario_grading_does_not_break_grading_or_receipt() -> None:
    class OlderPlatformTransport(entrypoint_tests.FakeTransport):
        def request(
            self,
            method: str,
            url: str,
            *,
            headers: dict[str, str],
            json_body: dict[str, Any] | None = None,
            data: bytes | Any | None = None,
            timeout: float = 30.0,
        ) -> ob.TransportResponse:
            if "/events/" in url and method == "POST":
                body_bytes = data if isinstance(data, (bytes, bytearray)) else b""
                body = json.loads(body_bytes.decode("utf-8")) if body_bytes else {"events": []}
                events = body.get("events", [])
                rejected: list[dict[str, Any]] = []
                for event in events:
                    if event.get("type") == "scenario_grading":
                        rejected.append(
                            {
                                "event_id": event["event_id"],
                                "sequence": event["sequence"],
                                "code": "event_type_unknown",
                                "message": "unknown event type: scenario_grading",
                            }
                        )
                    else:
                        self.event_records.append(event)
                watermark = max((event["sequence"] for event in events), default=0)
                return ob.TransportResponse(
                    200,
                    {"acked_through_sequence": watermark, "rejected": rejected},
                    {},
                )
            return super().request(
                method,
                url,
                headers=headers,
                json_body=json_body,
                data=data,
                timeout=timeout,
            )

    graded = {"called": False}

    def check(_world: Any, _calls: Any) -> None:
        graded["called"] = True

    harness = entrypoint_tests._build_harness(
        scenarios=[
            entrypoint_tests.FakeScenario(
                "compat-1",
                "platform-compat-1",
                [scheduler_tests.FakeSubGoal("holds", check)],
            )
        ]
    )
    older_transport = OlderPlatformTransport()
    harness.deps = entrypoint_tests.he.HostedEntrypointDeps(
        **{
            **harness.deps.__dict__,
            "build_transport": lambda: older_transport,
        }
    )

    exit_code = entrypoint_tests._run(harness)

    assert exit_code == he.EXIT_OK
    assert graded["called"] is True
    receipt = older_transport.receipts[("job-1", "compat-1")]
    assert receipt["status"] == "passed"
    assert any(
        record["type"] == "log"
        and "event_type_unknown" in record["payload"]["message"]
        for record in older_transport.event_records
    )
    assert len(older_transport.terminal_events()) == 1


def test_scenario_grading_flushes_past_more_than_one_batch_backlog_before_grading() -> None:
    batch_sizes: list[int] = []
    seen_during_check: list[tuple[str, dict[str, Any]]] = []
    harness: entrypoint_tests.Harness | None = None

    class BatchRecordingTransport(entrypoint_tests.FakeTransport):
        def request(
            self,
            method: str,
            url: str,
            *,
            headers: dict[str, str],
            json_body: dict[str, Any] | None = None,
            data: bytes | Any | None = None,
            timeout: float = 30.0,
        ) -> ob.TransportResponse:
            if "/events/" in url and method == "POST":
                body_bytes = data if isinstance(data, (bytes, bytearray)) else b""
                body = json.loads(body_bytes.decode("utf-8")) if body_bytes else {"events": []}
                batch_sizes.append(len(body.get("events", [])))
            return super().request(
                method,
                url,
                headers=headers,
                json_body=json_body,
                data=data,
                timeout=timeout,
            )

    class BacklogCallRunner(entrypoint_tests.FakeCallRunner):
        async def run(
            self, scenario: entrypoint_tests.FakeScenario, runtime: EnvironmentRuntime
        ) -> hs.CallOutcome:
            # Queue > EVENTS_MAX_BATCH events ahead of scenario_grading without flushing.
            for index in range(ob.EVENTS_MAX_BATCH + 25):
                await self._adapter.log(level="info", message=f"backlog-{index}")
            return await super().run(scenario, runtime)

    transport = BatchRecordingTransport()

    def check(_world: Any, _calls: Any) -> None:
        seen_during_check.extend(
            (record["type"], record["payload"])
            for record in transport.event_records
            if record["type"] == "scenario_grading"
        )

    scenario = entrypoint_tests.FakeScenario(
        "backlog-trial__t1",
        "platform-backlog-trial__t1",
        [scheduler_tests.FakeSubGoal("holds", check)],
    )
    harness = entrypoint_tests._build_harness(scenarios=[scenario])
    harness.deps = he.HostedEntrypointDeps(
        **{
            **harness.deps.__dict__,
            "build_transport": lambda: transport,
            "build_call_runner": lambda adapter, _ctx: BacklogCallRunner(adapter),
        }
    )

    exit_code = entrypoint_tests._run(harness)

    assert exit_code == he.EXIT_OK
    assert seen_during_check == [("scenario_grading", {"scenario_key": "backlog-trial__t1"})]
    assert all(1 <= size <= ob.EVENTS_MAX_BATCH for size in batch_sizes)
    assert any(size == ob.EVENTS_MAX_BATCH for size in batch_sizes)
    assert transport.receipts[("job-1", "backlog-trial__t1")]["status"] == "passed"


def test_scenario_grading_backlog_flush_stops_cleanly_on_non_progressing_error(
    tmp_path: Path,
) -> None:
    attempts = {"posts": 0}

    class FailingEventsTransport(entrypoint_tests.FakeTransport):
        def request(
            self,
            method: str,
            url: str,
            *,
            headers: dict[str, str],
            json_body: dict[str, Any] | None = None,
            data: bytes | Any | None = None,
            timeout: float = 30.0,
        ) -> ob.TransportResponse:
            if "/events/" in url and method == "POST":
                attempts["posts"] += 1
                return ob.TransportResponse(
                    500,
                    {"error": "server_error", "message": "down", "retryable": True},
                    {},
                )
            return super().request(
                method,
                url,
                headers=headers,
                json_body=json_body,
                data=data,
                timeout=timeout,
            )

    transport = FailingEventsTransport()
    capabilities = entrypoint_tests._capabilities()
    channel_state = ob.ChannelState()
    retry_policy = ob.RetryPolicy(max_attempts=1)
    spool = ob.OutboundSpool(tmp_path / "spool", "events", sequenced=True)
    adapter = he.OutboundAdapter(
        capabilities,
        events_spool=spool,
        events_client=ob.EventsClient(
            capabilities,
            spool,
            transport,
            retry_policy=retry_policy,
            sleep=lambda _s: None,
            channel_state=channel_state,
        ),
        results_client=ob.ResultsClient(
            capabilities,
            transport,
            retry_policy=retry_policy,
            sleep=lambda _s: None,
            channel_state=channel_state,
        ),
        artifacts_client=ob.ArtifactsClient(
            capabilities,
            transport,
            retry_policy=retry_policy,
            sleep=lambda _s: None,
            channel_state=channel_state,
        ),
        channel_state=channel_state,
    )

    async def run() -> None:
        for index in range(ob.EVENTS_MAX_BATCH + 10):
            await adapter.log(level="info", message=f"queued-{index}")
        await adapter.scenario_grading(scenario_key="stalled-net__t1")

    asyncio.run(run())
    assert attempts["posts"] == 1


@pytest.mark.parametrize("status_code", [422, 400])
def test_batch_4xx_on_scenario_grading_preserves_grading_receipt_and_terminal_delivery(
    status_code: int,
) -> None:
    rejected_batches = {"count": 0}

    class RejectingBatchTransport(entrypoint_tests.FakeTransport):
        def request(
            self,
            method: str,
            url: str,
            *,
            headers: dict[str, str],
            json_body: dict[str, Any] | None = None,
            data: bytes | Any | None = None,
            timeout: float = 30.0,
        ) -> ob.TransportResponse:
            if (
                "/events/" in url
                and method == "POST"
                and isinstance(data, (bytes, bytearray))
                and b'"type":"scenario_grading"' in bytes(data)
            ):
                rejected_batches["count"] += 1
                return ob.TransportResponse(
                    status_code,
                    {
                        "error": "event_type_unknown",
                        "message": "unknown event type: scenario_grading",
                        "retryable": False,
                    },
                    {},
                )
            return super().request(
                method,
                url,
                headers=headers,
                json_body=json_body,
                data=data,
                timeout=timeout,
            )

    transport = RejectingBatchTransport()
    graded = {"called": False}

    def check(_world: Any, _calls: Any) -> None:
        graded["called"] = True

    harness = entrypoint_tests._build_harness(
        scenarios=[
            entrypoint_tests.FakeScenario(
                "compat-422",
                "platform-compat-422",
                [scheduler_tests.FakeSubGoal("holds", check)],
            )
        ]
    )
    harness.deps = he.HostedEntrypointDeps(
        **{
            **harness.deps.__dict__,
            "build_transport": lambda: transport,
        }
    )

    exit_code = entrypoint_tests._run(harness)

    assert exit_code == he.EXIT_OK
    assert rejected_batches["count"] == 1
    assert graded["called"] is True
    assert transport.receipts[("job-1", "compat-422")]["status"] == "passed"
    assert len(transport.terminal_events()) == 1
    assert transport.terminal_events()[0]["payload"]["stage"] == "completed"
    assert any(
        record["type"] == "log"
        and "event_type_unknown" in record["payload"]["message"]
        for record in transport.event_records
    )
    assert not any(
        b'"type":"scenario_grading"' in payload
        for payload in transport.artifacts.values()
    )
    assert len(transport.manifests) == 1


def test_batch_422_on_mixed_batch_drops_only_scenario_grading_and_delivers_other_events(
    tmp_path: Path,
) -> None:
    delivered_batches: list[list[tuple[int, str]]] = []

    class MixedBatch422Transport:
        def request(
            self,
            method: str,
            url: str,
            *,
            headers: dict[str, str],
            json_body: dict[str, Any] | None = None,
            data: bytes | Any | None = None,
            timeout: float = 30.0,
        ) -> ob.TransportResponse:
            del method, url, headers, json_body, timeout
            body = json.loads(bytes(data).decode("utf-8"))
            events = body["events"]
            if any(event["type"] == "scenario_grading" for event in events):
                return ob.TransportResponse(
                    422,
                    {
                        "error": "event_type_unknown",
                        "message": "unknown event type: scenario_grading",
                        "retryable": False,
                    },
                    {},
                )
            delivered_batches.append([(event["sequence"], event["type"]) for event in events])
            watermark = max(event["sequence"] for event in events)
            return ob.TransportResponse(
                200,
                {"acked_through_sequence": watermark, "rejected": []},
                {},
            )

    capabilities = entrypoint_tests._capabilities()
    builder = capabilities.event_builder()
    spool = ob.OutboundSpool(tmp_path / "spool", "events", sequenced=True)
    now = datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc)
    spool.append(
        builder(
            event_id="event_1",
            emitted_at=now,
            stage=he.HarnessStage.RUNNING,
            type=ob.OutboundEventType.SCENARIO_STARTED,
            payload={"scenario_key": "s1", "world_index": 0, "scenario_attempt": 1},
        )
    )
    spool.append(
        builder(
            event_id="event_2",
            emitted_at=now,
            stage=he.HarnessStage.RUNNING,
            type=ob.OutboundEventType.SCENARIO_GRADING,
            payload={"scenario_key": "s1"},
        )
    )
    spool.append(
        builder(
            event_id="event_3",
            emitted_at=now,
            stage=he.HarnessStage.COMPLETED,
            type=ob.OutboundEventType.TERMINAL,
            payload={
                "stage": "completed",
                "reason": None,
                "failure": None,
                "scenario_counts": {"passed": 1, "failed": 0, "errored": 0, "skipped": 0},
            },
        )
    )
    client = ob.EventsClient(
        capabilities,
        spool,
        MixedBatch422Transport(),
        retry_policy=ob.RetryPolicy(max_attempts=1),
        sleep=lambda _s: None,
    )

    result = client.flush()

    assert result.error is None
    assert result.delivered_count == 2
    assert result.acked_through_sequence == 3
    assert [entry["sequence"] for entry in result.rejected] == [2]
    assert result.rejected[0]["code"] == "event_type_unknown"
    assert [record.sequence for record in result.dropped_records] == [2]
    assert delivered_batches == [[(1, "scenario_started"), (3, "terminal")]]
    assert spool.watermark() == 3
    assert spool.pending_since_watermark() == []


def test_batch_409_does_not_drop_scenario_grading(tmp_path: Path) -> None:
    class Conflict409Transport:
        def request(self, *args: Any, **kwargs: Any) -> ob.TransportResponse:
            del args, kwargs
            return ob.TransportResponse(
                409,
                {
                    "error": "attempt_superseded",
                    "message": "higher attempt registered",
                    "retryable": False,
                },
                {},
            )

    capabilities = entrypoint_tests._capabilities()
    builder = capabilities.event_builder()
    spool = ob.OutboundSpool(tmp_path / "spool", "events", sequenced=True)
    spool.append(
        builder(
            event_id="event_1",
            emitted_at=datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc),
            stage=he.HarnessStage.RUNNING,
            type=ob.OutboundEventType.SCENARIO_GRADING,
            payload={"scenario_key": "s1"},
        )
    )
    client = ob.EventsClient(
        capabilities,
        spool,
        Conflict409Transport(),
        retry_policy=ob.RetryPolicy(max_attempts=1),
        sleep=lambda _s: None,
    )

    result = client.flush()

    assert result.error is not None
    assert result.error.status_code == 409
    assert result.dropped_records == []
    assert [record.sequence for record in spool.pending_since_watermark()] == [1]


def test_batch_422_with_unrelated_failing_event_preserves_other_event_and_returns_error(
    tmp_path: Path,
) -> None:
    requests_seen: list[list[int]] = []

    class Always422Transport:
        def request(self, *args: Any, **kwargs: Any) -> ob.TransportResponse:
            del args
            body = json.loads(bytes(kwargs["data"]).decode("utf-8"))
            requests_seen.append([event["sequence"] for event in body["events"]])
            return ob.TransportResponse(
                422,
                {"error": "validation_error", "message": "bad batch", "retryable": False},
                {},
            )

    capabilities = entrypoint_tests._capabilities()
    builder = capabilities.event_builder()
    spool = ob.OutboundSpool(tmp_path / "spool", "events", sequenced=True)
    now = datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc)
    spool.append(
        builder(
            event_id="event_1",
            emitted_at=now,
            stage=he.HarnessStage.RUNNING,
            type=ob.OutboundEventType.LOG,
            payload={"level": "info", "message": "keep-me"},
        )
    )
    spool.append(
        builder(
            event_id="event_2",
            emitted_at=now,
            stage=he.HarnessStage.RUNNING,
            type=ob.OutboundEventType.SCENARIO_GRADING,
            payload={"scenario_key": "s1"},
        )
    )
    client = ob.EventsClient(
        capabilities,
        spool,
        Always422Transport(),
        retry_policy=ob.RetryPolicy(max_attempts=1),
        sleep=lambda _s: None,
    )

    result = client.flush()

    # Non-event_type_unknown 422 (e.g. validation_error / proxy 422) must NOT drop v1.4 records.
    assert requests_seen == [[1, 2]]
    assert result.error is not None
    assert result.error.status_code == 422
    assert result.dropped_records == []
    assert [record.sequence for record in spool.pending_since_watermark()] == [1, 2]
    assert spool.watermark() == 0


def test_scheduler_continues_grading_when_scenario_grading_emit_raises() -> None:
    async def scenario() -> None:
        outbound = scheduler_tests.FailingOutbound(fail_on={"scenario_grading"})
        pool, _ = scheduler_tests._pool(1, outbound=outbound)
        await pool.start()
        graded = {"called": False}

        def check(_world: Any, _calls: Any) -> None:
            graded["called"] = True

        runner = scheduler_tests.FakeCallRunner(
            {"s1": scheduler_tests._call_outcome(calls=(hs.Call(name="x", arguments={}),))}
        )
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=scheduler_tests.FakeWorldFactory(),
            call_runner=runner,
            outbound=outbound,
            job_seed=1,
        )
        result = await scheduler.run(
            [
                scheduler_tests.FakeScenario(
                    "s1",
                    "id-1",
                    sub_goals=[scheduler_tests.FakeSubGoal("goal", check)],
                )
            ]
        )
        assert graded["called"] is True
        assert result.receipts[0].status == "passed"
        assert any(
            event_type == "log" and "outbound.scenario_grading failed" in payload["message"]
            for event_type, payload in outbound.events
        )
        await pool.close()

    asyncio.run(scenario())


def test_fenced_error_from_scenario_grading_halts_subsequent_scenarios() -> None:
    async def scenario() -> None:
        class FencingOnGradingOutbound(scheduler_tests.FakeOutbound):
            async def scenario_grading(self, *, scenario_key: str) -> None:
                del scenario_key
                raise ob.HostedFencedError(
                    ob.ChannelError(
                        ob.ChannelOutcome.FENCED,
                        ob.FailureDomain.PLATFORM_SYNC,
                        "fenced",
                        "attempt superseded",
                        status_code=403,
                    )
                )

        outbound = FencingOnGradingOutbound()
        pool, _ = scheduler_tests._pool(1, outbound=outbound)
        await pool.start()
        runner = scheduler_tests.FakeCallRunner(
            {
                "s1": scheduler_tests._call_outcome(calls=(hs.Call(name="x", arguments={}),)),
                "s2": scheduler_tests._call_outcome(calls=(hs.Call(name="x", arguments={}),)),
            }
        )
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=scheduler_tests.FakeWorldFactory(),
            call_runner=runner,
            outbound=outbound,
            job_seed=1,
        )
        result = await asyncio.wait_for(
            scheduler.run(
                [
                    scheduler_tests.FakeScenario(
                        "s1",
                        "id-1",
                        sub_goals=[scheduler_tests.FakeSubGoal("goal", lambda _w, _c: None)],
                    ),
                    scheduler_tests.FakeScenario(
                        "s2",
                        "id-2",
                        sub_goals=[scheduler_tests.FakeSubGoal("goal", lambda _w, _c: None)],
                    ),
                ]
            ),
            timeout=5.0,
        )
        assert isinstance(result.fenced, ob.HostedFencedError)
        assert pool.fenced is not None
        assert [key for key, _ in runner.calls] == ["s1"]
        await pool.close()

    asyncio.run(scenario())


def test_local_certified_sink_records_scenario_grading(tmp_path: Path) -> None:
    async def scenario() -> None:
        sink = LocalCertifiedSink(tmp_path / "run-out")
        pool, _ = scheduler_tests._pool(1, outbound=sink)
        await pool.start()
        runner = scheduler_tests.FakeCallRunner(
            {"s1": scheduler_tests._call_outcome(calls=(hs.Call(name="x", arguments={}),))}
        )
        scheduler = hs.HostedScheduler(
            pool=pool,
            world_factory=scheduler_tests.FakeWorldFactory(),
            call_runner=runner,
            outbound=sink,
            job_seed=1,
        )
        result = await scheduler.run(
            [
                scheduler_tests.FakeScenario(
                    "s1",
                    "id-1",
                    sub_goals=[scheduler_tests.FakeSubGoal("goal", lambda _w, _c: None)],
                )
            ]
        )
        assert result.receipts[0].status == "passed"
        await pool.close()

    asyncio.run(scenario())
    records = [
        json.loads(line)
        for line in (tmp_path / "run-out" / "events.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert [record["type"] for record in records] == ["scenario_started", "scenario_grading"]
    assert records[1]["payload"] == {"scenario_key": "s1"}
