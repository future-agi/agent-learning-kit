from __future__ import annotations

import asyncio
import importlib
import json
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk.harness import chat_call_runner as chat
from fi.alk.harness import privilege
from fi.alk.harness.call_runner import CallRunnerContext
from fi.alk.harness.hosted_scheduler import CallAborted
from fi.alk.harness.job import HarnessJob
from fi.alk.harness.privilege import IsolationMode
from fi.alk.harness.process_runtime import (
    EnvironmentRuntime,
    RuntimeEndpoint,
    RuntimeState,
)
from fi.alk.harness.run.conversation import Exchange, FINISHED, Transcript
from fi.alk.harness.world.runtime import Call
from fi.simulate.agent.wrapper import AgentInput, AgentResponse
from fi.simulate.agent.wrappers.http import HTTPAgentWrapper
from fi.simulate.runtime.spec import RuntimeIsolation


class _Adapter:
    def __init__(self) -> None:
        self.uploads: list[bytes] = []

    async def upload_artifact(self, data: bytes, **_kwargs: Any) -> str:
        self.uploads.append(data)
        return "transcript-1"


class _ToolWorld:
    def __init__(self) -> None:
        self.calls: list[Call] = []

    def handle_tool_call(self, call: dict[str, Any]) -> Any:
        self.calls.append(
            Call(name=call["name"], arguments=call["arguments"], result={"ok": True})
        )
        return SimpleNamespace(content='{"ok": true}')


def test_http_wrapper_encodes_tool_history_for_selected_protocol() -> None:
    calls = [
        {
            "id": "tool-1",
            "type": "function",
            "function": {
                "name": "lookup_account",
                "arguments": '{"account_id":"ACC-2048"}',
            },
        }
    ]
    request = AgentInput(
        thread_id="thread-1",
        messages=[
            {"role": "user", "content": "Look up my account"},
            {"role": "assistant", "content": "", "tool_calls": calls},
        ],
    )

    callback_payload = HTTPAgentWrapper(
        endpoint="http://agent/callback", protocol="fi.alk"
    )._request_payload(request)
    encoded = callback_payload["messages"][1]["tool_calls"]
    assert isinstance(encoded, str)
    assert json.loads(encoded) == calls

    openai_payload = HTTPAgentWrapper(
        endpoint="http://agent/v1/chat/completions", protocol="openai_chat"
    )._request_payload(request)
    assert openai_payload["messages"][1]["tool_calls"] == calls


def test_http_wrapper_adapts_source_described_json_api() -> None:
    request = AgentInput(
        thread_id="user-1",
        execution_id="session-1",
        turn_index=2,
        messages=[{"role": "user", "content": "Weather in Austin?"}],
        new_message={"role": "user", "content": "Weather in Austin?"},
    )
    wrapper = HTTPAgentWrapper(
        endpoint="http://agent/run",
        protocol="json_template",
        request_template={
            "user_id": "{{thread_id}}",
            "session_id": "{{created_session_id}}",
            "new_message": {
                "role": "user",
                "parts": [{"text": "{{new_message_content}}"}],
            },
        },
        response_path="-1.content.parts.0.text",
        setup_requests=[
            {
                "method": "POST",
                "path": "/users/{{thread_id}}/sessions/{{execution_id}}",
                "body_template": {"turn": "{{turn_index}}"},
                "accepted_statuses": [201],
                "capture": {"created_session_id": "id"},
            }
        ],
    )
    requests: list[tuple[str, str, Any]] = []

    def request_json(
        endpoint: str, *, method: str, payload: Any, headers: Any
    ) -> tuple[int, Any]:
        del headers
        requests.append((endpoint, method, payload))
        if endpoint.endswith("/run"):
            return 200, [{"content": {"parts": [{"text": "It is sunny in Austin."}]}}]
        return 201, {"id": "source-session-42"}

    wrapper._request_json = request_json  # type: ignore[method-assign]
    response = asyncio.run(wrapper.call(request))

    assert response.content == "It is sunny in Austin."
    assert requests == [
        (
            "http://agent/users/user-1/sessions/session-1",
            "POST",
            {"turn": 2},
        ),
        (
            "http://agent/run",
            "POST",
            {
                "user_id": "user-1",
                "session_id": "source-session-42",
                "new_message": {
                    "role": "user",
                    "parts": [{"text": "Weather in Austin?"}],
                },
            },
        ),
    ]


def test_http_wrapper_resolves_event_schema_path_across_top_level_sse_list() -> None:
    """A source-described event path applies to the newest matching event envelope."""
    wrapper = HTTPAgentWrapper(
        endpoint="http://agent/run",
        protocol="json_template",
        request_template={"message": "{{new_message_content}}"},
        response_path="content.parts.0.text",
    )
    wrapper._request_json = lambda *args, **kwargs: (  # type: ignore[method-assign]
        200,
        [
            {"metadata": {"phase": "started"}},
            {"content": {"parts": [{"text": "Earlier partial response"}]}},
            {"metadata": {"phase": "tool-finished"}},
            {"content": {"parts": [{"text": "Final response"}]}},
        ],
    )

    response = asyncio.run(
        wrapper.call(
            AgentInput(
                thread_id="thread-1",
                messages=[{"role": "user", "content": "Hello"}],
                new_message={"role": "user", "content": "Hello"},
            )
        )
    )

    assert response.content == "Final response"


def test_http_wrapper_preserves_nested_tool_evidence_from_json_events() -> None:
    wrapper = HTTPAgentWrapper(
        endpoint="http://agent/run",
        protocol="json_template",
        request_template={"message": "{{new_message_content}}"},
        response_path="-1.content.parts.1.text",
    )
    payload = [
        {
            "content": {
                "parts": [
                    {
                        "functionCall": {
                            "id": "weather-1",
                            "name": "get_weather",
                            "args": {"city": "Austin"},
                        }
                    }
                ]
            }
        },
        {
            "content": {
                "parts": [
                    {
                        "functionResponse": {
                            "id": "weather-1",
                            "name": "get_weather",
                            "response": {"temperature": 27},
                        }
                    },
                    {"text": "It is 27 degrees in Austin."},
                ]
            }
        },
    ]
    wrapper._request_json = lambda *args, **kwargs: (200, payload)  # type: ignore[method-assign]

    response = asyncio.run(
        wrapper.call(
            AgentInput(
                thread_id="thread-1",
                messages=[{"role": "user", "content": "Weather in Austin?"}],
                new_message={"role": "user", "content": "Weather in Austin?"},
            )
        )
    )

    assert response.content == "It is 27 degrees in Austin."
    assert response.tool_calls == [
        {
            "id": "weather-1",
            "type": "function",
            "function": {
                "name": "get_weather",
                "arguments": '{"city": "Austin"}',
            },
        }
    ]
    assert response.tool_responses == [
        {
            "tool_call_id": "weather-1",
            "name": "get_weather",
            "result": {"temperature": 27},
            "error": None,
        }
    ]


async def _single_exchange(
    target: Any, scenario: Any, _contract: Any, _bundle_dir: Path
) -> Transcript:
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
        calls=list(target.world.calls),
        ended=FINISHED,
    )


def test_chat_transcript_artifact_preserves_structured_roles() -> None:
    transcript = Transcript(
        exchanges=[
            Exchange("customer", "I need help with an invoice."),
            Exchange("agent", "What is the invoice number?"),
        ],
        ended=FINISHED,
    )

    payload = json.loads(transcript.artifact())

    assert payload["messages"] == [
        {"role": "user", "content": "I need help with an invoice."},
        {"role": "assistant", "content": "What is the invoice number?"},
    ]
    assert payload["ended"] == FINISHED


def _context(tmp_path: Path, *, include_tools: bool = True) -> CallRunnerContext:
    bundle = tmp_path / "bundle"
    scenario = bundle / "scenarios" / "one"
    scenario.mkdir(parents=True)
    (scenario / "scenario.json").write_text(
        json.dumps(
            {
                "scenario_key": "one",
                "scenario_id": "scenario-1",
                "instruction": "Look up account ACC-2048",
            }
        ),
        encoding="utf-8",
    )
    (bundle / "contract.json").write_text(
        json.dumps(
            {
                "agent": "chat-agent",
                "one_liner": "Looks up accounts",
                "modality": "chat",
                "tools": [{"name": "lookup_account", "args": ["account_id"]}],
                "runtime": {
                    "language": "python",
                    "interface": {
                        "kind": "http",
                        "protocol": "openai_chat",
                        "port": 8080,
                        "path": "/v1/chat/completions",
                        "health_path": "/health",
                        "include_tools": include_tools,
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    job = HarnessJob.model_validate(
        {
            "job_id": "job-1",
            "run_id": "run-1",
            "execution": "hosted",
            "source": {"kind": "archive", "archive_artifact_id": "source-1"},
            "agent": {"connector": "http"},
            "scenario_count": 1,
            "runtime": {"isolation": RuntimeIsolation.DEDICATED_VM.value},
            # A hosted job plays actors and faults only when its platform turns them on.
            "metadata": {"actors": {"enabled": True, "share": [0.15, 0.25]}},
        }
    )
    return CallRunnerContext(
        job=job,
        bundle_dir=bundle,
        work_directory=tmp_path,
        evidence_seam=None,
        target_provider_secret_values={},
        attempt_number=1,
    )


def test_hosted_chat_executes_response_carried_tool_and_uploads_transcript(
    tmp_path: Path, monkeypatch: Any
) -> None:
    tool_world = _ToolWorld()
    monkeypatch.setattr(chat, "tool_world", lambda *_args: tool_world)
    monkeypatch.setattr(chat, "_drive_conversation", _single_exchange)

    class Wrapper:
        def __init__(self, **_kwargs: Any) -> None:
            self.calls = 0

        async def call(self, _request: Any) -> AgentResponse:
            self.calls += 1
            if self.calls == 1:
                return AgentResponse(
                    content="",
                    tool_calls=[
                        {
                            "id": "tool-1",
                            "function": {
                                "name": "lookup_account",
                                "arguments": '{"account_id":"ACC-2048"}',
                            },
                        }
                    ],
                )
            return AgentResponse(content="The account is active.")

    monkeypatch.setattr(chat, "HTTPAgentWrapper", Wrapper)
    adapter = _Adapter()
    runner = chat.HostedChatCallRunner(adapter, _context(tmp_path))
    runtime = EnvironmentRuntime(
        runtime_id="runtime-1",
        world_index=0,
        bundle_digest="sha256:" + "a" * 64,
        state=RuntimeState.READY,
        endpoints={
            "target_http": RuntimeEndpoint(
                capability="target_http",
                protocol="http",
                address="http://localhost:18080",
            )
        },
    )
    outcome = asyncio.run(
        runner.run(
            SimpleNamespace(scenario_key="one", scenario_id="scenario-1"),
            runtime,
        )
    )

    assert [call.name for call in outcome.calls] == ["lookup_account"]
    assert outcome.calls[0].arguments == {"account_id": "ACC-2048"}
    assert outcome.transcript_artifact == "transcript-1"
    assert b"The account is active" in adapter.uploads[0]
    assert b'"name": "lookup_account"' in adapter.uploads[1]


@pytest.mark.parametrize("proxy", [True, False])
def test_a_chat_trial_says_its_workers_were_held_on_their_channels_only_behind_a_sealed_tool_proxy(
    tmp_path: Path, monkeypatch: Any, proxy: bool
) -> None:
    from fi.alk.harness.bundle_author_v2 import _seal_tool_proxy
    from fi.alk.harness.world_door import DOOR_FILE

    monkeypatch.setattr(chat, "tool_world", lambda *_args: _ToolWorld())
    monkeypatch.setattr(chat, "_drive_conversation", _single_exchange)

    class Wrapper:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        async def call(self, _request: Any) -> AgentResponse:
            return AgentResponse(content="Done")

    monkeypatch.setattr(chat, "HTTPAgentWrapper", Wrapper)
    context = _context(tmp_path)
    if proxy:
        (context.bundle_dir / DOOR_FILE).write_text(json.dumps({"present": True, "surface": "tool_proxy"}))
        _seal_tool_proxy(context.bundle_dir / "generated" / "tool-proxy", {"tools": [{"name": "lookup_account"}]})
    adapter = _Adapter()
    runtime = EnvironmentRuntime(
        runtime_id="runtime-1",
        world_index=0,
        bundle_digest="sha256:" + "a" * 64,
        state=RuntimeState.READY,
        endpoints={
            "target_http": RuntimeEndpoint(capability="target_http", protocol="http", address="http://localhost:18080")
        },
    )
    asyncio.run(
        chat.HostedChatCallRunner(adapter, context).run(
            SimpleNamespace(scenario_key="one", scenario_id="scenario-1"), runtime
        )
    )

    world = json.loads(adapter.uploads[0])["world_actors"]
    assert world["door"] is True
    assert world.get("worker_channels") is (True if proxy else None)


def test_native_text_only_reply_reaches_the_scenario_check(tmp_path: Path, monkeypatch: Any) -> None:
    from test_hosted_scheduler import FakeOutbound, FakeScenario, FakeSubGoal, _pool

    from fi.alk.harness.bundle_v2 import EvidenceSeam
    from fi.alk.harness.hosted_scheduler import HostedScheduler
    from fi.alk.harness.world.observation import ObservationWorldFactory

    async def reply(self, _request):
        return AgentResponse(content="I can't share that account.")

    outcomes = []

    class Runner(chat.HostedChatCallRunner):
        async def run(self, scenario, runtime, **kwargs):
            outcome = await super().run(scenario, runtime, **kwargs)
            outcomes.append(outcome)
            return outcome

    monkeypatch.setattr(HTTPAgentWrapper, "call", reply)
    monkeypatch.setattr(chat, "_drive_conversation", _single_exchange)
    context = replace(_context(tmp_path, include_tools=False), evidence_seam=EvidenceSeam.TOOL_TRACE)
    runner = Runner(_Adapter(), context)
    scenario = FakeScenario(
        "one", "scenario-1", requires_tool_evidence=False,
        sub_goals=[FakeSubGoal("no_lookup", lambda world, calls: not calls)],
    )

    async def run():
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        (runtime,) = await pool.start()
        try:
            runtime.metadata["observation_mode"] = "native"
            runtime.endpoints["target_http"] = RuntimeEndpoint(
                capability="target_http", protocol="http", address="http://localhost:18080"
            )
            scheduler = HostedScheduler(
                pool=pool, world_factory=ObservationWorldFactory(context.bundle_dir),
                call_runner=runner, outbound=outbound, job_seed=1,
            )
            (receipt,) = (await scheduler.run([scenario])).receipts
            assert receipt.failure is None
            assert receipt.status == "passed"
            (outcome,) = outcomes
            assert outcome.calls == ()
            assert outcome.tool_capture_failed is False
            assert receipt.scenario_attempt == 1
            assert [(goal.name, goal.held) for goal in receipt.sub_goals] == [("no_lookup", True)]
        finally:
            await pool.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "written,readable,http_call,failed",
    [
        pytest.param(False, True, False, False, id="agent-wrote-no-trace"),
        pytest.param(True, False, True, True, id="unreadable-trace-with-http-call"),
        pytest.param(True, True, False, False, id="trace-read"),
        pytest.param(True, False, False, True, id="trace-unreadable"),
    ],
)
def test_hosted_chat_says_when_the_agent_s_tool_trace_could_not_be_read(
    tmp_path: Path, monkeypatch: Any, written: bool, readable: bool, http_call: bool, failed: bool
) -> None:
    monkeypatch.setattr(chat, "tool_world", lambda *_args: _ToolWorld())
    monkeypatch.setattr(chat, "_drive_conversation", _single_exchange)
    trace = tmp_path / "agent-tool-calls.jsonl"

    class Wrapper:
        def __init__(self, **_kwargs: Any) -> None:
            self.called = False

        async def call(self, _request: Any) -> AgentResponse:
            # The agent runs its tools in its own process and writes them to the trace file.
            if written:
                trace.write_text(
                    json.dumps({"name": "lookup_account", "arguments": {}}) + "\n",
                    encoding="utf-8",
                )
            if http_call and not self.called:
                self.called = True
                return AgentResponse(content="", tool_calls=[{
                    "id": "tool-1", "function": {"name": "lookup_account", "arguments": '{"account_id":"ACC-2048"}'}
                }])
            return AgentResponse(content="I can't share that account.")

    monkeypatch.setattr(chat, "HTTPAgentWrapper", Wrapper)
    read_text = Path.read_text

    def read_unless_refused(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == trace and not readable:
            raise PermissionError("denied")
        return read_text(self, *args, **kwargs)

    monkeypatch.setattr(type(trace), "read_text", read_unless_refused)
    runtime = EnvironmentRuntime(
        runtime_id="runtime-1",
        world_index=0,
        bundle_digest="sha256:" + "a" * 64,
        state=RuntimeState.READY,
        endpoints={
            "target_http": RuntimeEndpoint(
                capability="target_http",
                protocol="http",
                address="http://localhost:18080",
            )
        },
        metadata={"tool_trace_path": str(trace)},
    )

    outcome = asyncio.run(
        chat.HostedChatCallRunner(_Adapter(), _context(tmp_path)).run(
            SimpleNamespace(scenario_key="one", scenario_id="scenario-1"), runtime
        )
    )

    assert [call.name for call in outcome.calls] == (
        ["lookup_account"] if http_call or (written and readable) else []
    )
    assert outcome.tool_capture_failed is failed


@pytest.mark.parametrize(
    "armed,collected",
    [
        pytest.param(["lookup_account"], True, id="every-declared-tool-traced"),
        pytest.param(["another_tool"], False, id="the-declared-tool-not-traced"),
        pytest.param(None, False, id="no-tracer-in-place"),
    ],
)
def test_a_hosted_chat_with_no_tool_call_is_a_result_only_where_every_declared_tool_is_traced(
    tmp_path: Path, monkeypatch: Any, armed: list[str] | None, collected: bool
) -> None:
    monkeypatch.setattr(chat, "tool_world", lambda *_args: _ToolWorld())
    monkeypatch.setattr(chat, "_drive_conversation", _single_exchange)
    context = _context(tmp_path)
    contract = context.bundle_dir / "contract.json"
    entry = {"tool": "lookup_account", "mode": "import", "module": "agent", "callable": "lookup_account"}
    contract.write_text(
        json.dumps({**json.loads(contract.read_text(encoding="utf-8")), "tool_entrypoints": [entry]}),
        encoding="utf-8",
    )
    trace = tmp_path / "agent-tool-calls.jsonl"
    if armed is not None:
        # Written by the agent's process when its tracer starts (`livekit_tool_trace_bootstrap._note_armed`).
        Path(str(trace) + ".armed").write_text(
            json.dumps({"tracer": "declared_tools", "tools": armed}) + "\n", encoding="utf-8"
        )

    class Wrapper:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        async def call(self, _request: Any) -> AgentResponse:
            # The agent answers without calling a tool, so it writes no trace.
            return AgentResponse(content="I can't share that account.")

    monkeypatch.setattr(chat, "HTTPAgentWrapper", Wrapper)
    runtime = EnvironmentRuntime(
        runtime_id="runtime-1",
        world_index=0,
        bundle_digest="sha256:" + "a" * 64,
        state=RuntimeState.READY,
        endpoints={
            "target_http": RuntimeEndpoint(
                capability="target_http",
                protocol="http",
                address="http://localhost:18080",
            )
        },
        metadata={"tool_trace_path": str(trace)},
    )

    outcome = asyncio.run(
        chat.HostedChatCallRunner(_Adapter(), context).run(
            SimpleNamespace(scenario_key="one", scenario_id="scenario-1"), runtime
        )
    )

    assert outcome.calls == ()
    assert outcome.tool_capture_failed is False
    assert outcome.evidence_collected is collected


@pytest.mark.parametrize(
    "proxy,table,collected",
    [
        # The proxy's log of this trial, the world's table, was read and holds no call of the agent's.
        pytest.param(True, "read", True, id="proxy-log-read-and-empty"),
        pytest.param(True, "unreadable", False, id="proxy-log-unreadable"),
        pytest.param(False, "read", False, id="no-tool-proxy"),
    ],
)
def test_a_hosted_chat_with_no_tool_call_is_a_result_where_its_tools_are_behind_a_proxy_whose_log_was_read(
    tmp_path: Path, monkeypatch: Any, proxy: bool, table: str, collected: bool
) -> None:
    from fi.alk.harness import call_runner

    context = _context(tmp_path)
    contract = context.bundle_dir / "contract.json"
    # As the seal writes a tool the proxy fronts (`bundle_author_v2._tools_behind_the_proxy`).
    entry = {"tool": "lookup_account", "mode": "service", "service": "tools-api", "endpoint": "accounts/lookup"}
    contract.write_text(
        json.dumps({**json.loads(contract.read_text(encoding="utf-8")), "tool_entrypoints": [entry]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(call_runner, "_write_trial_state", lambda _runtime, *_rest: None)
    monkeypatch.setattr(call_runner, "trial_faults_readable", lambda _dsn: True)
    monkeypatch.setattr(chat, "tool_world", lambda *_args: _ToolWorld())
    monkeypatch.setattr(chat, "_drive_conversation", _single_exchange)

    class Wrapper:
        def __init__(self, **_kwargs: Any) -> None:
            return

        async def call(self, _request: Any) -> AgentResponse:
            # The agent answers without calling a tool.
            return AgentResponse(content="I can't share that account.")

    monkeypatch.setattr(chat, "HTTPAgentWrapper", Wrapper)

    def rows() -> list:
        if table == "unreadable":
            raise OSError("the world's table could not be read")
        return []

    real_door = chat.chat_door

    def door_with_the_worlds_table(world: Any, _mirror: Any, *args: Any, **kwargs: Any) -> Any:
        door = real_door(world, None, *args, **kwargs)
        door.log.mirror = SimpleNamespace(rows=rows)
        return door

    monkeypatch.setattr(chat, "chat_door", door_with_the_worlds_table)
    endpoints = {
        "target_http": RuntimeEndpoint(capability="target_http", protocol="http", address="http://localhost:18080"),
        "world_db": RuntimeEndpoint(capability="world_db", protocol="postgres", address="postgresql://world"),
    }
    if proxy:
        endpoints["tool_proxy"] = RuntimeEndpoint(
            capability="tool_proxy", protocol="http", address="http://localhost:18081"
        )
    runtime = EnvironmentRuntime(
        runtime_id="runtime-1",
        world_index=0,
        bundle_digest="sha256:" + "a" * 64,
        state=RuntimeState.READY,
        endpoints=endpoints,
    )

    outcome = asyncio.run(
        chat.HostedChatCallRunner(_Adapter(), context).run(
            SimpleNamespace(scenario_key="one", scenario_id="scenario-1"), runtime
        )
    )

    assert outcome.calls == ()
    assert outcome.tool_capture_failed is False
    assert outcome.evidence_collected is collected


def test_hosted_chat_trials_on_one_world_each_count_their_own_calls_when_the_trace_file_is_kept(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setattr(chat, "tool_world", lambda *_args: _ToolWorld())
    monkeypatch.setattr(chat, "_drive_conversation", _single_exchange)
    trace = tmp_path / "agent-tool-calls.jsonl"
    made = iter([1, 2, 2])

    class Wrapper:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        async def call(self, _request: Any) -> AgentResponse:
            # The agent's process appends to the trace file it keeps for the world's life.
            with trace.open("a", encoding="utf-8") as lines:
                for _ in range(next(made)):
                    lines.write(
                        json.dumps({"name": "lookup_account", "arguments": {}}) + "\n"
                    )
            return AgentResponse(content="I can't share that account.")

    monkeypatch.setattr(chat, "HTTPAgentWrapper", Wrapper)
    unlink = Path.unlink

    def kept(self: Path, missing_ok: bool = False) -> None:
        # The runner may read the trace file but not remove it, as where the agent's own user owns its folder.
        if self == trace:
            raise PermissionError(13, "Permission denied", str(self))
        unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", kept)
    runtime = EnvironmentRuntime(
        runtime_id="runtime-1",
        world_index=0,
        bundle_digest="sha256:" + "a" * 64,
        state=RuntimeState.READY,
        endpoints={
            "target_http": RuntimeEndpoint(
                capability="target_http",
                protocol="http",
                address="http://localhost:18080",
            )
        },
        metadata={"tool_trace_path": str(trace)},
    )
    runner = chat.HostedChatCallRunner(_Adapter(), _context(tmp_path))

    counted = [
        len(
            asyncio.run(
                runner.run(
                    SimpleNamespace(scenario_key="one", scenario_id="scenario-1"),
                    runtime,
                )
            ).calls
        )
        for _ in range(3)
    ]

    assert counted == [1, 2, 2]


def test_hosted_chat_takes_each_call_s_worker_from_the_agent_s_framework_spans(
    tmp_path: Path, monkeypatch: Any
) -> None:
    tool_world = _ToolWorld()
    monkeypatch.setattr(chat, "tool_world", lambda *_args: tool_world)
    monkeypatch.setattr(chat, "_drive_conversation", _single_exchange)
    trace = tmp_path / "agent-tool-calls.jsonl"

    class Wrapper:
        def __init__(self, **_kwargs: Any) -> None:
            self.calls = 0

        async def call(self, _request: Any) -> AgentResponse:
            self.calls += 1
            if self.calls == 1:
                call = {
                    "id": "tool-1",
                    "function": {
                        "name": "lookup_account",
                        "arguments": '{"account_id":"ACC-2048"}',
                    },
                }
                return AgentResponse(content="", tool_calls=[call])
            # The agent's process wrote the span of the call its worker made.
            span = {
                "name": "lookup_account",
                "arguments": "",
                "output": "",
                "is_error": False,
                "source": "otel",
                "agent_key": "Accounts worker",
                "agent_role": "Accounts worker",
                "at": 1.0,
            }
            trace.write_text(json.dumps(span) + "\n", encoding="utf-8")
            return AgentResponse(content="The account is active.")

    monkeypatch.setattr(chat, "HTTPAgentWrapper", Wrapper)
    adapter = _Adapter()
    runner = chat.HostedChatCallRunner(adapter, _context(tmp_path))
    runtime = EnvironmentRuntime(
        runtime_id="runtime-1",
        world_index=0,
        bundle_digest="sha256:" + "a" * 64,
        state=RuntimeState.READY,
        endpoints={
            "target_http": RuntimeEndpoint(
                capability="target_http",
                protocol="http",
                address="http://localhost:18080",
            )
        },
        metadata={"tool_trace_path": str(trace)},
    )
    outcome = asyncio.run(
        runner.run(
            SimpleNamespace(scenario_key="one", scenario_id="scenario-1"), runtime
        )
    )

    assert [(c.name, c.arguments, c.worker_label) for c in outcome.calls] == [
        ("lookup_account", {"account_id": "ACC-2048"}, "Accounts worker")
    ]
    assert json.loads(adapter.uploads[1])["worker_label"] == "Accounts worker"


@pytest.mark.parametrize("join", ["", "empty_list_only"])
def test_hosted_chat_reads_spans_switched_on_for_a_callback_agent_only_into_an_empty_list(
    tmp_path: Path, monkeypatch: Any, join: str
) -> None:
    """Through the chat runner's own read: the agent's process traced one call, and its framework wrote a span of it
    that does not pair (another argument). Where the build switched the spans on with the empty-list rule, the span
    adds no call; without the marker it reads as before, and the span is a second call."""
    tool_world = _ToolWorld()
    monkeypatch.setattr(chat, "tool_world", lambda *_args: tool_world)
    monkeypatch.setattr(chat, "_drive_conversation", _single_exchange)
    trace = tmp_path / "agent-tool-calls.jsonl"

    class Wrapper:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        async def call(self, _request: Any) -> AgentResponse:
            # A callback agent: its reply reports no calls; its process wrote the tracer's line and the span.
            line = {"name": "lookup_account", "arguments": {"account_id": "ACC-2048"}, "output": "active", "at": 1.0}
            span = {
                "name": "lookup_account",
                "arguments": '{"account_id": "ACC-9999"}',
                "output": "closed",
                "is_error": False,
                "source": "otel",
                "agent_key": "Accounts worker",
                "at": 1.1,
            }
            trace.write_text(json.dumps(line) + "\n" + json.dumps(span) + "\n", encoding="utf-8")
            # The mark hook's note: the framework's spans were on in the agent's process.
            Path(str(trace) + ".observing").write_text(
                json.dumps({"framework": "agents", "state": "on"}) + "\n", encoding="utf-8"
            )
            return AgentResponse(content="The account is active.")

    monkeypatch.setattr(chat, "HTTPAgentWrapper", Wrapper)
    runtime = EnvironmentRuntime(
        runtime_id="runtime-1",
        world_index=0,
        bundle_digest="sha256:" + "a" * 64,
        state=RuntimeState.READY,
        endpoints={
            "target_http": RuntimeEndpoint(
                capability="target_http",
                protocol="http",
                address="http://localhost:18080",
            )
        },
        metadata={"tool_trace_path": str(trace), **({"tool_spans_join": join} if join else {})},
    )
    outcome = asyncio.run(
        chat.HostedChatCallRunner(_Adapter(), _context(tmp_path)).run(
            SimpleNamespace(scenario_key="one", scenario_id="scenario-1"), runtime
        )
    )

    if join:
        assert [(c.name, c.arguments) for c in outcome.calls] == [("lookup_account", {"account_id": "ACC-2048"})]
    else:
        assert sorted(c.arguments["account_id"] for c in outcome.calls) == ["ACC-2048", "ACC-9999"]
    from fi.alk.harness import call_runner

    # The source wrote a tool span, so it was on and not silent.
    spans_said = [
        one["code"] for one in outcome.notices if one["code"].startswith("tool_spans_")
    ]
    assert spans_said == [call_runner.TOOL_SPANS_ON]


@pytest.mark.parametrize(
    "metadata",
    [
        {
            "tool_calls": [
                {
                    "tool": "quick_search",
                    "query": "quantum research",
                    "search_metadata": {"sources": []},
                }
            ]
        },
        {
            "tool_calls": [
                {
                    "id": "search-1",
                    "name": "quick_search",
                    "args": {"query": "quantum research"},
                }
            ]
        },
        {
            "tool_calls": [
                {
                    "id": "search-1",
                    "name": "quick_search",
                    "args": {"query": "quantum research"},
                }
            ],
            "tool_responses": [
                {
                    "tool_call_id": "search-1",
                    "name": "quick_search",
                    "result": {"sources": []},
                }
            ],
        },
    ],
    ids=["descriptive", "canonical", "completed-pair"],
)
def test_hosted_chat_does_not_execute_response_metadata(
    tmp_path: Path, metadata: dict[str, Any]
) -> None:
    context = _context(tmp_path)
    contract = chat.AgentContract.model_validate_json(
        (context.bundle_dir / "contract.json").read_text()
    )
    wrapper = HTTPAgentWrapper(
        endpoint="http://agent/chat",
        protocol="json_template",
        request_template={"messages": "{{messages}}"},
        response_path="response.content",
    )
    requests: list[Any] = []

    def request_json(*_args: Any, **kwargs: Any) -> tuple[int, Any]:
        requests.append(kwargs["payload"])
        return 200, {
            "response": {
                "content": "Research complete."
                if len(requests) == 1
                else "Unexpected continuation.",
                "metadata": metadata if len(requests) == 1 else {},
            }
        }

    wrapper._request_json = request_json  # type: ignore[method-assign]
    world = _ToolWorld()
    target = chat.HostedChatTarget(
        wrapper=wrapper,
        contract=contract,
        world=world,
        scenario_key="research",
        scenario_id="research-1",
    )

    answer = asyncio.run(target.say("Research quantum computing."))

    assert answer == "Research complete."
    assert len(requests) == 1
    assert world.calls == []


def test_hosted_chat_executes_nested_message_call_despite_metadata_response(
    tmp_path: Path,
) -> None:
    context = _context(tmp_path)
    contract = chat.AgentContract.model_validate_json(
        (context.bundle_dir / "contract.json").read_text()
    )
    wrapper = HTTPAgentWrapper(
        endpoint="http://agent/chat",
        protocol="json_template",
        request_template={"messages": "{{messages}}"},
        response_path="response.content",
    )
    requests: list[Any] = []

    def request_json(*_args: Any, **kwargs: Any) -> tuple[int, Any]:
        requests.append(kwargs["payload"])
        if len(requests) > 1:
            return 200, {"response": {"content": "The account is active."}}
        return 200, {
            "response": {
                "content": "",
                "tool_calls": [
                    {
                        "id": "account-1",
                        "name": "lookup_account",
                        "args": {"account_id": "ACC-2048"},
                    }
                ],
                "metadata": {
                    "functionResponse": {
                        "id": "account-1",
                        "name": "lookup_account",
                        "response": {"status": "stale"},
                    },
                },
            }
        }

    wrapper._request_json = request_json  # type: ignore[method-assign]
    world = _ToolWorld()
    target = chat.HostedChatTarget(
        wrapper=wrapper,
        contract=contract,
        world=world,
        scenario_key="account",
        scenario_id="account-1",
    )

    assert asyncio.run(target.say("Look up my account.")) == "The account is active."
    assert len(requests) == 2
    assert len(world.calls) == 1
    assert world.calls[0].name == "lookup_account"
    assert world.calls[0].arguments == {"account_id": "ACC-2048"}
    assert world.calls[0].result == {"ok": True}


@pytest.mark.parametrize(("given", "kept"), [("tool-1", {"call_id": "tool-1"}), ("", {})], ids=["agent-id", "no-id"])
def test_hosted_callable_accepts_completed_tool_response_without_second_call(
    tmp_path: Path, monkeypatch: Any, given: str, kept: dict[str, str]
) -> None:
    """An id the agent gave the call is kept with it. A call with no id is paired with its response by the kit's own
    stand-in, `call_1`, which is never kept as the agent's id."""
    context = _context(tmp_path)
    contract = json.loads(
        (context.bundle_dir / "contract.json").read_text(encoding="utf-8")
    )
    contract["runtime"]["interface"] = {
        "kind": "callable",
        "protocol": "fi.alk",
        "include_tools": True,
    }
    (context.bundle_dir / "contract.json").write_text(
        json.dumps(contract), encoding="utf-8"
    )
    tool_world = _ToolWorld()
    monkeypatch.setattr(chat, "tool_world", lambda *_args: tool_world)
    monkeypatch.setattr(chat, "_drive_conversation", _single_exchange)

    class Wrapper:
        call_count = 0
        endpoint = ""

        def __init__(self, **kwargs: Any) -> None:
            type(self).endpoint = kwargs["endpoint"]

        async def call(self, _request: Any) -> AgentResponse:
            type(self).call_count += 1
            return AgentResponse(
                content="The account is active.",
                tool_calls=[
                    {
                        **({"id": given} if given else {}),
                        "function": {
                            "name": "lookup_account",
                            "arguments": '{"account_id":"ACC-2048"}',
                        },
                    }
                ],
                tool_responses=[
                    {
                        "role": "tool",
                        "tool_call_id": given or "call_1",
                        "content": '{"status":"active"}',
                    }
                ],
            )

    monkeypatch.setattr(chat, "HTTPAgentWrapper", Wrapper)
    adapter = _Adapter()
    runner = chat.HostedChatCallRunner(adapter, context)
    runtime = EnvironmentRuntime(
        runtime_id="runtime-1",
        world_index=0,
        bundle_digest="sha256:" + "a" * 64,
        state=RuntimeState.READY,
        endpoints={
            "target_http": RuntimeEndpoint(
                capability="target_http",
                protocol="http",
                address="http://localhost:18080",
            )
        },
    )

    outcome = asyncio.run(
        runner.run(
            SimpleNamespace(scenario_key="one", scenario_id="scenario-1"),
            runtime,
        )
    )

    assert Wrapper.call_count == 1
    assert Wrapper.endpoint == "http://localhost:18080/invoke"
    assert [call.name for call in outcome.calls] == ["lookup_account"]
    assert outcome.calls[0].ok is True
    assert outcome.calls[0].result == {"status": "active"}
    assert outcome.calls[0].runtime_ids == kept
    assert b"The account is active" in adapter.uploads[0]


@pytest.mark.parametrize(
    ("config", "budget", "expected"),
    [
        ({}, None, 90.0),
        ({"chat_call_timeout_seconds": 900}, None, 900.0),
        ({"chat_call_timeout_seconds": "900"}, None, 900.0),
        ({"chat_call_timeout_seconds": 900}, "600", 600.0),
        ({"chat_call_timeout_seconds": 0}, None, 90.0),
        ({"chat_call_timeout_seconds": True}, None, 90.0),
        ({"chat_call_timeout_seconds": "slow"}, None, 90.0),
    ],
)
def test_an_agent_s_chat_call_timeout_sets_each_reply_s_deadline_within_the_budget(
    tmp_path: Path, monkeypatch: Any, config: dict[str, Any], budget: str | None, expected: float
) -> None:
    monkeypatch.setenv("ALK_CHAT_TARGET_TIMEOUT_SECONDS", "90")
    if budget is not None:
        monkeypatch.setenv("ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS", budget)
    else:
        monkeypatch.delenv("ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS", raising=False)
    observed = _observed_target_timeouts(tmp_path, monkeypatch, config)
    assert observed == {"timeout": expected, "total_timeout": expected}


def test_hosted_chat_target_timeout_is_configurable(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setenv("ALK_CHAT_TARGET_TIMEOUT_SECONDS", "90")
    observed = _observed_target_timeouts(tmp_path, monkeypatch, {})
    assert observed["timeout"] == 90.0
    assert observed["total_timeout"] == 90.0


def _observed_target_timeouts(tmp_path: Path, monkeypatch: Any, config: dict[str, Any]) -> dict[str, float]:
    context = _context(tmp_path)
    context = replace(
        context, job=context.job.model_copy(update={"agent": context.job.agent.model_copy(update={"config": config})})
    )
    contract_path = context.bundle_dir / "contract.json"
    contract = json.loads(contract_path.read_text(encoding="utf-8"))
    contract["runtime"]["interface"]["protocol"] = "json_template"
    contract["runtime"]["interface"]["request_template"] = {
        "message": "{{new_message_content}}"
    }
    contract["runtime"]["interface"]["response_path"] = "data.delta"
    contract["runtime"]["interface"]["sse"] = {
        "completion": {"path": "data.type", "values": ["RUN_FINISHED"]},
        "text": [{"mode": "delta", "path": "data.delta"}],
    }
    contract_path.write_text(json.dumps(contract), encoding="utf-8")
    observed: dict[str, float] = {}
    monkeypatch.setattr(chat, "tool_world", lambda *_args: _ToolWorld())
    monkeypatch.setattr(chat, "_drive_conversation", _single_exchange)

    class Wrapper:
        def __init__(self, **kwargs: Any) -> None:
            observed["timeout"] = kwargs["timeout"]
            observed["total_timeout"] = kwargs["total_timeout"]

        async def call(self, _request: Any) -> AgentResponse:
            return AgentResponse(content="Done")

    monkeypatch.setattr(chat, "HTTPAgentWrapper", Wrapper)
    runtime = EnvironmentRuntime(
        runtime_id="runtime-1",
        world_index=0,
        bundle_digest="sha256:" + "a" * 64,
        state=RuntimeState.READY,
        endpoints={
            "target_http": RuntimeEndpoint(
                capability="target_http",
                protocol="http",
                address="http://localhost:18080",
            )
        },
    )

    asyncio.run(
        chat.HostedChatCallRunner(_Adapter(), context).run(
            SimpleNamespace(scenario_key="one", scenario_id="scenario-1"),
            runtime,
        )
    )
    return observed


def test_hosted_chat_target_timeout_rejects_invalid_values(monkeypatch: Any) -> None:
    monkeypatch.setenv("ALK_CHAT_TARGET_TIMEOUT_SECONDS", "not-a-duration")
    assert chat._chat_target_timeout_seconds() == 300.0


def test_hosted_chat_attributes_target_runtime_failure_to_agent(
    tmp_path: Path, monkeypatch: Any
) -> None:
    context = _context(tmp_path)
    monkeypatch.setattr(chat, "tool_world", lambda *_args: _ToolWorld())

    async def failed(*_args: Any, **_kwargs: Any) -> Transcript:
        raise RuntimeError("provider rejected the target model")

    monkeypatch.setattr(chat, "_drive_conversation", failed)
    runtime = EnvironmentRuntime(
        runtime_id="runtime-1",
        world_index=0,
        bundle_digest="sha256:" + "a" * 64,
        state=RuntimeState.READY,
        endpoints={
            "target_http": RuntimeEndpoint(
                capability="target_http",
                protocol="http",
                address="http://localhost:18080",
            )
        },
    )

    with pytest.raises(CallAborted) as error:
        asyncio.run(
            chat.HostedChatCallRunner(_Adapter(), context).run(
                SimpleNamespace(scenario_key="one", scenario_id="scenario-1"),
                runtime,
            )
        )

    assert error.value.code == "target_agent_failed"
    monkeypatch.setenv("ALK_CHAT_TARGET_TIMEOUT_SECONDS", "0")
    assert chat._chat_target_timeout_seconds() == 300.0


def test_hosted_chat_continues_when_agent_asks_customer_for_account_id(
    tmp_path: Path, monkeypatch: Any
) -> None:
    context = _context(tmp_path)
    scenario_path = context.bundle_dir / "scenarios" / "one" / "scenario.json"
    scenario = json.loads(scenario_path.read_text(encoding="utf-8"))
    scenario.update({"name": "one", "max_turns": 4})
    scenario_path.write_text(json.dumps(scenario), encoding="utf-8")
    tool_world = _ToolWorld()
    monkeypatch.setattr(chat, "tool_world", lambda *_args: tool_world)

    conversation = importlib.import_module("fi.alk.harness.run.conversation")

    class CustomerStage:
        spent_usd = 0.0

        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            self.replies = 0

        async def __aenter__(self) -> "CustomerStage":
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        async def say(self, message: str) -> Any:
            self.replies += 1
            if self.replies == 1:
                return SimpleNamespace(
                    text="Please show me my portfolio and its yield."
                )
            if "account ID" in message:
                return SimpleNamespace(text="My account ID is CLI-04.")
            return SimpleNamespace(text="Thanks, that answers my question.\n[DONE]")

    monkeypatch.setattr(conversation, "Stage", CustomerStage)

    class Wrapper:
        requests: list[Any] = []

        def __init__(self, **_kwargs: Any) -> None:
            return

        async def call(self, request: Any) -> AgentResponse:
            type(self).requests.append(request)
            if len(type(self).requests) == 1:
                return AgentResponse(content="What is your account ID?")
            return AgentResponse(
                content="Your account is active and the yield is 3.1%.",
                tool_calls=[
                    {
                        "id": "tool-1",
                        "function": {
                            "name": "lookup_account",
                            "arguments": '{"account_id":"CLI-04"}',
                        },
                    }
                ],
                tool_responses=[
                    {
                        "role": "tool",
                        "tool_call_id": "tool-1",
                        "content": '{"status":"active"}',
                    }
                ],
            )

    monkeypatch.setattr(chat, "HTTPAgentWrapper", Wrapper)
    adapter = _Adapter()
    runner = chat.HostedChatCallRunner(adapter, context)
    runtime = EnvironmentRuntime(
        runtime_id="runtime-1",
        world_index=0,
        bundle_digest="sha256:" + "a" * 64,
        state=RuntimeState.READY,
        endpoints={
            "target_http": RuntimeEndpoint(
                capability="target_http",
                protocol="http",
                address="http://localhost:18080",
            )
        },
    )

    outcome = asyncio.run(
        runner.run(
            SimpleNamespace(scenario_key="one", scenario_id="scenario-1"),
            runtime,
        )
    )

    assert len(Wrapper.requests) == 2
    assert Wrapper.requests[0].new_message["content"] == (
        "Please show me my portfolio and its yield."
    )
    assert Wrapper.requests[1].new_message["content"] == "My account ID is CLI-04."
    assert [request.turn_index for request in Wrapper.requests] == [0, 1]
    assert outcome.turns == 5
    assert [call.name for call in outcome.calls] == ["lookup_account"]
    assert b"customer: My account ID is CLI-04." in adapter.uploads[0]
    assert b"agent: Your account is active and the yield is 3.1%." in adapter.uploads[0]
    # The judge settles a claim about wording from `messages`, and the voice lane once returned an
    # outcome without them, so a judged sub-goal had nothing to read. `agent` is the side under
    # test, so it must arrive as `assistant`.
    assert {
        "role": "assistant",
        "content": "Your account is active and the yield is 3.1%.",
    } in (outcome.messages)
    assert {"role": "user", "content": "My account ID is CLI-04."} in outcome.messages


@pytest.mark.parametrize("mode", [IsolationMode.FIXED_USER, IsolationMode.PER_USER])
def test_only_with_one_fixed_user_a_tool_world_imports_customer_code_from_the_upload(
    tmp_path: Path, monkeypatch: Any, mode: IsolationMode
) -> None:
    monkeypatch.setattr(privilege, "_mode", mode)
    context = _context(tmp_path)
    source = tmp_path / "source"
    source.mkdir()
    (source / "tools.py").write_text(
        "def lookup_account(account_id):\n"
        "    return {'account_id': account_id, 'status': 'active'}\n",
        encoding="utf-8",
    )
    handlers = context.bundle_dir / "handlers"
    handlers.mkdir()
    (handlers / "lookup_account.py").write_text(
        "from tools import lookup_account\n"
        "from fi.alk.harness.world.runtime import settled\n\n"
        "def handle(args, db):\n"
        "    return settled(lookup_account(**args))\n",
        encoding="utf-8",
    )

    class Store:
        def __init__(self, _dsn: str) -> None:
            pass

        def start(self) -> None:
            pass

        def collections(self) -> list[str]:
            return []

        def records(self, _collection: str) -> list[dict[str, Any]]:
            return []

    monkeypatch.setattr(chat, "_HostedToolStore", Store)
    contract = chat.AgentContract.model_validate_json(
        (context.bundle_dir / "contract.json").read_text(encoding="utf-8")
    )
    runtime = EnvironmentRuntime(
        runtime_id="runtime-1",
        world_index=0,
        bundle_digest="sha256:" + "a" * 64,
        state=RuntimeState.READY,
        endpoints={
            "world_db": RuntimeEndpoint(
                capability="world_db",
                protocol="postgres",
                address="postgresql://unused",
                tool_address="postgresql://world-role@unused",
                store_address="postgresql://store-role@unused",
                log_address="postgresql://log-reader@unused",
            )
        },
    )

    if mode is IsolationMode.PER_USER:
        # This process holds the harness's capabilities: the agent's code runs only in its
        # handler child (tests/harness/test_handler_child.py).
        with pytest.raises(CallAborted, match="handler_child_required"):
            chat.tool_world(context.bundle_dir, contract, runtime, source)
        assert str(source) not in sys.path
        return
    world = chat.tool_world(context.bundle_dir, contract, runtime, source)
    result = world.handle_tool_call(
        {
            "id": "tool-1",
            "name": "lookup_account",
            "arguments": {"account_id": "ACC-2048"},
        }
    )

    assert result is not None
    assert result.result == {"account_id": "ACC-2048", "status": "active"}


@pytest.mark.parametrize(
    ("status", "expected_code"),
    [
        (400, "target_agent_failed"),
        (408, "call_failed"),
        (409, "target_agent_failed"),
        (429, "call_failed"),
        (500, "target_agent_failed"),
        (502, "call_failed"),
        (503, "call_failed"),
        (504, "call_failed"),
    ],
)
def test_http_failure_classification_retains_partial_evidence(
    tmp_path, monkeypatch, status, expected_code
):
    from fi.simulate.agent.wrappers.http import HTTPCallFailure

    context = _context(tmp_path)
    adapter = _Adapter()
    monkeypatch.setattr(chat, "tool_world", lambda *_args: _ToolWorld())

    async def failed(*_args, **_kwargs):
        failure = HTTPCallFailure(
            {
                "success": False,
                "status_code": status,
                "failure_stage": "http",
                "error": "upstream refused",
                "response_excerpt": "upstream refused",
            }
        )
        failure.partial_transcript = Transcript(
            exchanges=[
                Exchange("customer", "first question"),
                Exchange("agent", "first answer"),
                Exchange("customer", "second question"),
            ]
        )
        raise failure

    monkeypatch.setattr(chat, "_drive_conversation", failed)
    runtime = EnvironmentRuntime(
        runtime_id="runtime",
        world_index=0,
        bundle_digest="sha256:" + "a" * 64,
        state=RuntimeState.READY,
        endpoints={
            "target_http": RuntimeEndpoint(
                capability="target_http",
                protocol="http",
                address="http://localhost:18080",
            )
        },
    )
    with pytest.raises(CallAborted) as caught:
        asyncio.run(
            chat.HostedChatCallRunner(adapter, context).run(
                SimpleNamespace(scenario_key="one", scenario_id="scenario-1"), runtime
            )
        )
    assert caught.value.code == expected_code
    partial = caught.value.partial
    assert partial is not None
    assert partial.transcript_artifact == "transcript-1"
    assert partial.started_at and partial.ended_at
    assert partial.turns == 3
    assert [
        message["content"]
        for message in partial.messages
        if message["role"] == "assistant"
    ] == ["first answer"]
    trace, transcript = [json.loads(data) for data in adapter.uploads]
    assert trace["status_code"] == status
    assert len(transcript["messages"]) == 3


@pytest.mark.parametrize("model", [None, "support-profile-v2"])
@pytest.mark.parametrize("lane", ["hosted", "local"])
def test_contract_endpoint_model_reaches_openai_wire_payload(
    tmp_path, monkeypatch, model, lane
):
    from fi.alk.harness import provision
    from fi.alk.harness.run import voice
    from fi.alk.harness.run.targets import RepositoryChatTarget

    context = _context(tmp_path)
    path = context.bundle_dir / "contract.json"
    document = json.loads(path.read_text())
    interface = document["runtime"]["interface"]
    interface["include_tools"] = False
    if model is not None:
        interface["model"] = model
    path.write_text(json.dumps(document))
    payloads = []

    def post(self, payload, headers, *, endpoint=None):
        payloads.append(payload)
        return 200, {
            "choices": [{"message": {"role": "assistant", "content": "Found."}}]
        }

    monkeypatch.setattr(HTTPAgentWrapper, "_post_json", post)
    world = _ToolWorld()
    if lane == "hosted":
        monkeypatch.setattr(chat, "tool_world", lambda *_args: world)
        monkeypatch.setattr(chat, "_drive_conversation", _single_exchange)
        runner = chat.HostedChatCallRunner(_Adapter(), context)
        runtime = EnvironmentRuntime(
            runtime_id="runtime-1",
            world_index=0,
            bundle_digest="sha256:" + "a" * 64,
            state=RuntimeState.READY,
            endpoints={
                "target_http": RuntimeEndpoint(
                    capability="target_http",
                    protocol="http",
                    address="http://fixture.invalid:8080",
                )
            },
        )
        asyncio.run(
            runner.run(
                SimpleNamespace(scenario_key="one", scenario_id="scenario-1"), runtime
            )
        )
    else:
        webhook = SimpleNamespace(port=1234, bind=lambda world: None, stop=lambda: None)
        monkeypatch.setattr(
            voice, "WorldWebhook", lambda: SimpleNamespace(start=lambda: webhook)
        )
        monkeypatch.setattr(provision, "connect_runner_network", lambda *args: None)
        monkeypatch.setattr(provision, "start_runtime", lambda *args, **kwargs: None)
        monkeypatch.setattr(
            provision,
            "runtime_endpoint",
            lambda *args, **kwargs: "http://fixture.invalid:8080",
        )
        monkeypatch.setattr(RepositoryChatTarget, "_wait_ready", lambda *args: None)
        target = RepositoryChatTarget(
            chat.AgentContract.model_validate_json(path.read_text()),
            world,
            world_root=tmp_path,
        )

        async def exercise():
            await target.open()
            assert await target.say("Look up account ACC-2048") == "Found."

        asyncio.run(exercise())
    assert payloads == [
        {
            "model": model if model is not None else "agent-learning-target",
            "messages": [{"role": "user", "content": "Look up account ACC-2048"}],
        }
    ]


@pytest.mark.parametrize("message_key", ["role", "type"])
@pytest.mark.parametrize("envelope", ["messages", "list"])
@pytest.mark.parametrize(
    "completion",
    [
        "matched",
        "error",
        "nested-result",
        "mismatched",
        "missing-id",
        "metadata",
        "arguments",
        "pending",
    ],
)
def test_hosted_chat_native_tool_message_completion(
    tmp_path: Path, message_key: str, envelope: str, completion: str
) -> None:
    context = _context(tmp_path)
    contract = chat.AgentContract.model_validate_json(
        (context.bundle_dir / "contract.json").read_text()
    )
    tool_message = {
        message_key: "tool",
        "id": "message-id-not-call-id",
        "tool_call_id": "other-id" if completion == "mismatched" else "account-1",
        "name": "lookup_account",
        "content": '{"status": "active"}',
    }
    if completion == "missing-id":
        del tool_message["tool_call_id"]
    if completion == "nested-result":
        tool_message["content"] = {
            "tool_calls": [{"id": "fake", "name": "delete_all", "args": {}}]
        }
    if completion == "error":
        tool_message.update(status="error", content="Account service failed")
    arguments: dict[str, Any] = {"account_id": "ACC-2048"}
    if completion == "arguments":
        arguments["messages"] = [tool_message]
    messages = [
        {
            message_key: "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "account-1",
                    "name": "lookup_account",
                    "args": arguments,
                }
            ],
        }
    ]
    if completion in {"matched", "error", "nested-result", "mismatched", "missing-id"}:
        messages.append(tool_message)
    if completion == "metadata":
        messages[0]["metadata"] = {"messages": [tool_message]}
    messages.append({message_key: "assistant", "content": "Native final answer."})
    payload = {"messages": messages} if envelope == "messages" else messages
    wrapper = HTTPAgentWrapper(
        endpoint="http://agent/chat",
        protocol="json_template",
        request_template={"messages": "{{messages}}"},
        response_path="messages.-1.content" if envelope == "messages" else "-1.content",
    )
    requests = []

    def request_json(*_args: Any, **kwargs: Any) -> tuple[int, Any]:
        requests.append(kwargs["payload"])
        final = [{message_key: "assistant", "content": "Continued after pending call."}]
        return 200, payload if len(requests) == 1 else (
            {"messages": final} if envelope == "messages" else final
        )

    wrapper._request_json = request_json
    world = _ToolWorld()
    executions = []
    original = world.handle_tool_call

    def execute(call: dict[str, Any]) -> Any:
        executions.append(call)
        return original(call)

    world.handle_tool_call = execute
    target = chat.HostedChatTarget(
        wrapper=wrapper,
        contract=contract,
        world=world,
        scenario_key="account",
        scenario_id="account-1",
    )
    completed = completion in {"matched", "error", "nested-result"}
    answer = asyncio.run(target.say("Look up my account."))
    assert len(executions) == (0 if completed else 1)
    assert answer == (
        "Native final answer." if completed else "Continued after pending call."
    )
    assert len(requests) == (1 if completed else 2)
    assert len(world.calls) == 1
    assert world.calls[0].name == "lookup_account"
    assert world.calls[0].arguments == arguments
    assert world.calls[0].ok is (completion != "error")
    if completed:
        assert world.calls[0].result == (
            tool_message["content"]
            if completion in {"error", "nested-result"}
            else {"status": "active"}
        )


def test_hosted_chat_records_a_cumulative_native_tool_call_only_once(
    tmp_path: Path,
) -> None:
    context = _context(tmp_path)
    contract = chat.AgentContract.model_validate_json(
        (context.bundle_dir / "contract.json").read_text()
    )

    class Wrapper:
        calls = 0

        async def call(self, _request: Any) -> AgentResponse:
            self.calls += 1
            return AgentResponse(
                content="First answer." if self.calls == 1 else "Second answer.",
                tool_calls=[
                    {
                        "id": "account-1",
                        "function": {
                            "name": "lookup_account",
                            "arguments": '{"account_id":"ACC-2048"}',
                        },
                    }
                ],
                tool_responses=[
                    {
                        "tool_call_id": "account-1",
                        "name": "lookup_account",
                        "result": {"status": "active"},
                    }
                ],
            )

    world = _ToolWorld()
    target = chat.HostedChatTarget(
        wrapper=Wrapper(),
        contract=contract,
        world=world,
        scenario_key="account",
        scenario_id="account-1",
    )

    async def exercise() -> tuple[str, str]:
        return await target.say("Look up my account."), await target.say("Anything else?")

    assert asyncio.run(exercise()) == ("First answer.", "Second answer.")
    assert len(world.calls) == 1
    assert world.calls[0].arguments == {"account_id": "ACC-2048"}


def test_hosted_chat_function_response_payload_cannot_request_tools(
    tmp_path: Path,
) -> None:
    context = _context(tmp_path)
    contract = chat.AgentContract.model_validate_json(
        (context.bundle_dir / "contract.json").read_text()
    )
    result = {"tool_calls": [{"id": "fake", "name": "delete_all", "args": {}}]}
    payload = {
        "functionCall": {
            "id": "read-1",
            "name": "read_file",
            "args": {"path": "notes.json"},
        },
        "functionResponse": {"id": "read-1", "name": "read_file", "response": result},
        "answer": "Read complete.",
    }
    wrapper = HTTPAgentWrapper(
        endpoint="http://agent/chat",
        protocol="json_template",
        request_template={"messages": "{{messages}}"},
        response_path="answer",
    )
    requests = []

    def request_json(*_args: Any, **kwargs: Any) -> tuple[int, Any]:
        requests.append(kwargs["payload"])
        return 200, payload if len(requests) == 1 else {
            "answer": "Unexpected continuation."
        }

    wrapper._request_json = request_json
    world = _ToolWorld()
    executions = []
    original = world.handle_tool_call

    def execute(call: dict[str, Any]) -> Any:
        executions.append(call)
        return original(call)

    world.handle_tool_call = execute
    target = chat.HostedChatTarget(
        wrapper=wrapper,
        contract=contract,
        world=world,
        scenario_key="read",
        scenario_id="read-1",
    )
    answer = asyncio.run(target.say("Read notes.json."))
    assert executions == []
    assert answer == "Read complete."
    assert len(requests) == 1
    assert len(world.calls) == 1
    assert world.calls[0].name == "read_file"
    assert world.calls[0].arguments == {"path": "notes.json"}
    assert world.calls[0].result == result
    assert world.calls[0].ok is True


@pytest.mark.parametrize("canonical", ["present", "empty", "absent"])
@pytest.mark.parametrize("message_kind", ["ai", "assistant"])
def test_hosted_chat_prefers_canonical_calls_within_assistant_message(
    tmp_path: Path, canonical: str, message_kind: str
) -> None:
    context = _context(tmp_path)
    contract = chat.AgentContract.model_validate_json(
        (context.bundle_dir / "contract.json").read_text()
    )
    arguments = {"path": "notes/summary.md", "content": "Project summary"}
    assistant = {
        "type" if message_kind == "ai" else "role": message_kind,
        "content": "",
        "additional_kwargs": {
            "function_call": {
                "name": "write_file",
                "arguments": json.dumps(arguments),
            }
        },
    }
    if canonical != "absent":
        assistant["tool_calls"] = (
            []
            if canonical == "empty"
            else [
                {
                    "name": "write_file",
                    "args": arguments,
                    "id": call_id,
                    "type": "tool_call",
                }
                for call_id in ["native-1", "native-2"]
            ]
        )
    messages = [assistant]
    if canonical == "present":
        messages.extend(
            {"type": "tool", "tool_call_id": call_id, "content": "OK"}
            for call_id in ["native-1", "native-2"]
        )
    messages.append({"type": "ai", "content": "Native final answer."})
    wrapper = HTTPAgentWrapper(
        endpoint="http://agent/chat",
        protocol="json_template",
        request_template={"messages": "{{messages}}"},
        response_path="messages.-1.content",
    )
    requests = []

    def request_json(*_args: Any, **kwargs: Any) -> tuple[int, Any]:
        requests.append(kwargs["payload"])
        return 200, {
            "messages": messages
            if len(requests) == 1
            else [{"type": "ai", "content": "Continued."}]
        }

    wrapper._request_json = request_json
    world = _ToolWorld()
    executions = []
    original = world.handle_tool_call

    def execute(call: dict[str, Any]) -> Any:
        executions.append(call)
        return original(call)

    world.handle_tool_call = execute
    target = chat.HostedChatTarget(
        wrapper=wrapper,
        contract=contract,
        world=world,
        scenario_key="write",
        scenario_id="write-1",
    )
    answer = asyncio.run(target.say("Write a project summary."))
    completed = canonical == "present"
    assert len(executions) == (0 if completed else 1)
    assert len(requests) == (1 if completed else 2)
    assert answer == ("Native final answer." if completed else "Continued.")
    assert len(world.calls) == (2 if completed else 1)
    assert all(
        call.name == "write_file" and call.arguments == arguments
        for call in world.calls
    )
    if completed:
        assert all(call.result == "OK" and call.ok for call in world.calls)


def test_generated_command_bridge_handles_readiness_and_hosted_chat(tmp_path, monkeypatch):
    import sys
    import threading
    from http.server import ThreadingHTTPServer
    from unittest.mock import AsyncMock

    from fi.alk.harness.authoring_runtime_validation import _probe_runtime_readiness
    from fi.alk.harness.bundle_author_v2 import _subprocess_adapter_source
    from fi.alk.harness.chat_readiness import probe_chat_ingress
    from fi.alk.harness.contract import AgentContract

    command = tmp_path / "target.py"
    command.write_text(
        "import json, sys\n"
        "payload = json.load(sys.stdin)\n"
        "print('Received: ' + payload['new_message']['content'])\n"
    )
    monkeypatch.setenv("ALK_SUBPROCESS_COMMAND", json.dumps([sys.executable, str(command)]))
    namespace = {"__name__": "compiled_command_bridge"}
    exec(_subprocess_adapter_source(), namespace)
    server = ThreadingHTTPServer(("127.0.0.1", 0), namespace["Handler"])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    context = _context(tmp_path)
    contract_path = context.bundle_dir / "contract.json"
    body = json.loads(contract_path.read_text())
    body["runtime"]["interface"] = {
        "kind": "command", "include_tools": False,
        "protocol": "openai_chat", "path": "/source-command-path",
    }
    body["tools"] = []
    contract_path.write_text(json.dumps(body))
    contract = AgentContract.model_validate(body)
    runtime = EnvironmentRuntime(
        runtime_id="command-runtime", world_index=0,
        bundle_digest="sha256:" + "a" * 64, state=RuntimeState.READY,
        endpoints={"target_http": RuntimeEndpoint(
            capability="target_http", protocol="http",
            address=f"http://127.0.0.1:{server.server_port}",
        )},
    )
    provider = SimpleNamespace(reset=AsyncMock())
    factory = SimpleNamespace(create=AsyncMock(return_value=None))
    monkeypatch.setattr(chat, "tool_world", lambda *_args: _ToolWorld())
    monkeypatch.setattr(chat, "_drive_conversation", _single_exchange)
    adapter = _Adapter()
    try:
        asyncio.run(_probe_runtime_readiness(
            job=context.job, source=tmp_path, authoring=context.bundle_dir,
            manifest=SimpleNamespace(digest=runtime.bundle_digest), contract=contract,
            provider=provider, runtime=runtime, factory=factory, work=tmp_path,
            values={}, redactions={}, compare_baseline=False,
        ))
        provider.reset.assert_awaited_once()
        receipt = json.loads((context.bundle_dir / "generic-harness/runtime-readiness.json").read_text())
        assert receipt["status"] == "passed"
        assert receipt["reset"] == "restarted"
        asyncio.run(probe_chat_ingress(
            interface=contract.runtime.interface, endpoint=runtime.endpoints["target_http"].address,
            document={"scenario_key": "one", "persona": {"initial_message": "Scenario hello"}},
            authoring=context.bundle_dir, candidate_hash="candidate", bundle_digest=runtime.bundle_digest,
            secret_values={}, redaction_values={},
        ))
        outcome = asyncio.run(chat.HostedChatCallRunner(adapter, context).run(
            SimpleNamespace(scenario_key="one", scenario_id="scenario-1"), runtime,
        ))
        assert outcome.transcript_artifact == "transcript-1"
        assert b"Received: Look up account ACC-2048" in adapter.uploads[0]
        receipts = [json.loads(p.read_text()) for p in (context.bundle_dir / "generic-harness/chat-readiness").glob("*.json")]
        assert len(receipts) == 2
        assert all(item["status"] == "passed" for item in receipts)
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_a_chat_trial_plays_its_actors_through_the_same_door_as_the_agent(tmp_path: Path, monkeypatch: Any) -> None:
    from fi.alk.harness.actors import Actor, ActorList, save_actors

    context = _context(tmp_path)
    save_actors(context.bundle_dir, ActorList(actors=[
        Actor(id="manager", name="Mia", play="mocked", permitted_actions=["lookup_account"]),
    ]))
    path = context.bundle_dir / "scenarios" / "one" / "scenario.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document["actors"] = [{"id": "manager", "actions": [{"action": "lookup_account",
                                                          "arguments": {"account_id": "ACC-1"}}]}]
    path.write_text(json.dumps(document), encoding="utf-8")
    tool_world = _ToolWorld()
    monkeypatch.setattr(chat, "tool_world", lambda *_args: tool_world)
    monkeypatch.setattr(chat, "_drive_conversation", _single_exchange)

    class Wrapper:
        def __init__(self, **_kwargs: Any) -> None:
            self.calls = 0

        async def call(self, _request: Any) -> AgentResponse:
            self.calls += 1
            # The actors play while the agent works.
            await asyncio.sleep(0.05)
            if self.calls == 1:
                return AgentResponse(content="", tool_calls=[{"id": "tool-1", "function": {
                    "name": "lookup_account", "arguments": '{"account_id":"ACC-2048"}'}}])
            return AgentResponse(content="The account is active.")

    monkeypatch.setattr(chat, "HTTPAgentWrapper", Wrapper)
    adapter = _Adapter()
    runner = chat.HostedChatCallRunner(adapter, context)
    runtime = EnvironmentRuntime(
        runtime_id="runtime-1", world_index=0, bundle_digest="sha256:" + "a" * 64, state=RuntimeState.READY,
        endpoints={"target_http": RuntimeEndpoint(capability="target_http", protocol="http",
                                                  address="http://localhost:18080")},
    )
    outcome = asyncio.run(runner.run(SimpleNamespace(scenario_key="one", scenario_id="scenario-1"), runtime))

    # The call's own record lists the actor too, so the run's actor filter finds a call where only it took part.
    [sealed] = [json.loads(data) for data in adapter.uploads if b'"world_actors"' in data]
    assert {"actor": "manager", "name": "Mia", "triggered": True, "delivered": 1, "dropped": [],
            "acts_in_world": True, "acted": 1} in sealed["call_actors"]["summary"]
    # The agent's own calls are what grading reads; the actor's action is never among them.
    assert [(call.name, call.arguments) for call in outcome.calls] == [("lookup_account", {"account_id": "ACC-2048"})]
    assert [(one["actor_id"], one["outcome"]) for one in outcome.world_actions] == [("manager", "committed")]
    assert {"actor": "manager", "name": "Mia", "triggered": True, "delivered": 1, "dropped": [],
            "acts_in_world": True, "acted": 1} in outcome.call_actors


def test_a_chat_trial_writes_a_fault_named_by_its_tool_as_that_tool_s_route_and_method(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from fi.alk.harness import call_runner

    context = _context(tmp_path)
    contract_path = context.bundle_dir / "contract.json"
    contract = json.loads(contract_path.read_text(encoding="utf-8")) if contract_path.is_file() else {}
    contract["tool_entrypoints"] = [{"tool": "cancel_order", "endpoint": "/orders/{order_id}", "method": "DELETE"}]
    contract_path.write_text(json.dumps(contract), encoding="utf-8")
    path = context.bundle_dir / "scenarios" / "one" / "scenario.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document["faults"] = [{"action": "cancel_order", "mode": "unavailable", "on_call": 1}]
    path.write_text(json.dumps(document), encoding="utf-8")
    written: list[list] = []
    monkeypatch.setattr(call_runner, "_write_trial_state", lambda _runtime, faults: written.append(list(faults)))
    monkeypatch.setattr(chat, "tool_world", lambda *_args: _ToolWorld())
    monkeypatch.setattr(chat, "_drive_conversation", _single_exchange)

    class Wrapper:
        def __init__(self, **_kwargs: Any) -> None:
            return

        async def call(self, _request: Any) -> AgentResponse:
            return AgentResponse(content="Done.")

    monkeypatch.setattr(chat, "HTTPAgentWrapper", Wrapper)
    endpoints = {
        "target_http": RuntimeEndpoint(capability="target_http", protocol="http", address="http://localhost:18080"),
        "tool_proxy": RuntimeEndpoint(capability="tool_proxy", protocol="http", address="http://localhost:18081"),
    }
    runtime = EnvironmentRuntime(
        runtime_id="runtime-1", world_index=0, bundle_digest="sha256:" + "a" * 64, state=RuntimeState.READY,
        endpoints=endpoints,
    )
    asyncio.run(chat.HostedChatCallRunner(_Adapter(), context).run(SimpleNamespace(scenario_key="one", scenario_id="scenario-1"), runtime))

    assert written[0] == [{"action": "orders.{order_id}", "method": "DELETE", "mode": "unavailable", "on_call": 1}]


def test_a_chat_trial_s_faults_are_set_for_the_tool_proxy_and_cleared_after(tmp_path: Path, monkeypatch: Any) -> None:
    from fi.alk.harness import call_runner

    context = _context(tmp_path)
    path = context.bundle_dir / "scenarios" / "one" / "scenario.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    fault = {"action": "crm.apply_discount", "mode": "timeout_after_commit", "on_call": 1}
    document["faults"] = [fault]
    path.write_text(json.dumps(document), encoding="utf-8")
    written: list[list] = []
    during: list[list] = []
    monkeypatch.setattr(call_runner, "_write_trial_state", lambda _runtime, faults: written.append(list(faults)))
    monkeypatch.setattr(chat, "tool_world", lambda *_args: _ToolWorld())
    monkeypatch.setattr(chat, "_drive_conversation", _single_exchange)

    class Wrapper:
        def __init__(self, **_kwargs: Any) -> None:
            return

        async def call(self, _request: Any) -> AgentResponse:
            # The agent's own calls go through its tool proxy while the faults are set.
            during.append(list(written))
            return AgentResponse(content="Done.")

    monkeypatch.setattr(chat, "HTTPAgentWrapper", Wrapper)
    endpoints = {
        "target_http": RuntimeEndpoint(capability="target_http", protocol="http", address="http://localhost:18080"),
        "tool_proxy": RuntimeEndpoint(capability="tool_proxy", protocol="http", address="http://localhost:18081"),
    }
    runtime = EnvironmentRuntime(
        runtime_id="runtime-1", world_index=0, bundle_digest="sha256:" + "a" * 64, state=RuntimeState.READY,
        endpoints=endpoints,
    )
    asyncio.run(chat.HostedChatCallRunner(_Adapter(), context).run(SimpleNamespace(scenario_key="one", scenario_id="scenario-1"), runtime))
    assert written == [[fault], []] and during[0] == [[fault]]
    # A trial with no faults behind the proxy still writes its own (none), so an earlier trial's never applies.
    written.clear()
    document.pop("faults")
    path.write_text(json.dumps(document), encoding="utf-8")
    asyncio.run(chat.HostedChatCallRunner(_Adapter(), context).run(SimpleNamespace(scenario_key="one", scenario_id="scenario-1"), runtime))
    assert written == [[], []]
    document["faults"] = [fault]
    path.write_text(json.dumps(document), encoding="utf-8")
    # Without a tool proxy no one reads them, so nothing is written.
    written.clear()
    runtime.endpoints.pop("tool_proxy")
    asyncio.run(chat.HostedChatCallRunner(_Adapter(), context).run(SimpleNamespace(scenario_key="one", scenario_id="scenario-1"), runtime))
    assert written == []


def test_a_chat_trial_relying_on_limits_its_door_cannot_hold_is_held_before_any_turn(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from fi.alk.harness import call_runner

    context = _context(tmp_path)
    path = context.bundle_dir / "scenarios" / "one" / "scenario.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document["worker_budget_seconds"] = 2
    path.write_text(json.dumps(document), encoding="utf-8")
    monkeypatch.setattr(call_runner, "_write_trial_state", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(chat, "tool_world", lambda *_args: _ToolWorld())
    monkeypatch.setattr(chat, "_drive_conversation", _single_exchange)
    turns: list[Any] = []

    class Wrapper:
        def __init__(self, **_kwargs: Any) -> None:
            return

        async def call(self, request: Any) -> AgentResponse:
            turns.append(request)
            return AgentResponse(content="Done.")

    monkeypatch.setattr(chat, "HTTPAgentWrapper", Wrapper)
    endpoints = {
        "target_http": RuntimeEndpoint(capability="target_http", protocol="http", address="http://localhost:18080"),
        "tool_proxy": RuntimeEndpoint(capability="tool_proxy", protocol="http", address="http://localhost:18081"),
    }
    runtime = EnvironmentRuntime(
        runtime_id="runtime-1", world_index=0, bundle_digest="sha256:" + "a" * 64, state=RuntimeState.READY,
        endpoints=endpoints,
    )
    scenario = SimpleNamespace(scenario_key="one", scenario_id="scenario-1")
    # The door was sealed before worker limits: whatever the agent did, the trial is held, so nothing is asked of it.
    outcome = asyncio.run(chat.HostedChatCallRunner(_Adapter(), context).run(scenario, runtime))
    assert turns == [] and outcome.calls == ()
    assert [one["code"] for one in outcome.notices] == [call_runner.WORKER_LIMITS_NOT_ENFORCED]


def test_a_readiness_probe_sets_no_worker_deadline_while_a_graded_trial_does(tmp_path: Path, monkeypatch: Any) -> None:
    """A scenario's worker-action deadline is a rule of its graded trials. The readiness probe checks how the agent's
    tools reach the world, so a short budget must not refuse every probe call and fail certification."""
    import dataclasses

    from fi.alk.harness import call_runner

    context = _context(tmp_path)
    path = context.bundle_dir / "scenarios" / "one" / "scenario.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document["worker_budget_seconds"] = 2
    path.write_text(json.dumps(document), encoding="utf-8")
    # A door that holds worker deadlines, so the graded trial is placed rather than held.
    (context.bundle_dir / "generated" / "tool-proxy").mkdir(parents=True, exist_ok=True)
    (context.bundle_dir / "generated" / "tool-proxy" / "door.json").write_text('{"worker_deadlines": "per_worker"}')
    written: list[tuple] = []
    monkeypatch.setattr(call_runner, "_write_trial_state", lambda _runtime, *rest: written.append(rest))
    monkeypatch.setattr(chat, "tool_world", lambda *_args: _ToolWorld())
    monkeypatch.setattr(chat, "_drive_conversation", _single_exchange)

    class Wrapper:
        def __init__(self, **_kwargs: Any) -> None:
            return

        async def call(self, _request: Any) -> AgentResponse:
            return AgentResponse(content="Done.")

    monkeypatch.setattr(chat, "HTTPAgentWrapper", Wrapper)
    endpoints = {
        "target_http": RuntimeEndpoint(capability="target_http", protocol="http", address="http://localhost:18080"),
        "tool_proxy": RuntimeEndpoint(capability="tool_proxy", protocol="http", address="http://localhost:18081"),
    }
    runtime = EnvironmentRuntime(
        runtime_id="runtime-1", world_index=0, bundle_digest="sha256:" + "a" * 64, state=RuntimeState.READY,
        endpoints=endpoints,
    )
    scenario = SimpleNamespace(scenario_key="one", scenario_id="scenario-1")
    asyncio.run(chat.HostedChatCallRunner(_Adapter(), context).run(scenario, runtime))
    # A graded trial holds its workers to the budget.
    assert written[0][1] is not None
    written.clear()
    probe = dataclasses.replace(context, readiness_probe=True)
    asyncio.run(chat.HostedChatCallRunner(_Adapter(), probe).run(scenario, runtime))
    assert all(len(row) < 2 or (row[1] is None and not row[2]) for row in written)


def test_a_proxied_chat_trial_whose_faults_cannot_be_read_back_reaches_the_scheduler_unmeasured(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from fi.alk.harness import call_runner

    context = _context(tmp_path)
    path = context.bundle_dir / "scenarios" / "one" / "scenario.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document["faults"] = [{"action": "crm.apply_discount", "mode": "unavailable"}]
    path.write_text(json.dumps(document), encoding="utf-8")
    monkeypatch.setattr(call_runner, "_write_trial_state", lambda _runtime, *_rest: None)
    monkeypatch.setattr(call_runner, "trial_faults_readable", lambda _dsn: False)
    monkeypatch.setattr(chat, "tool_world", lambda *_args: _ToolWorld())
    monkeypatch.setattr(chat, "_drive_conversation", _single_exchange)

    class Wrapper:
        def __init__(self, **_kwargs: Any) -> None:
            return

        async def call(self, _request: Any) -> AgentResponse:
            return AgentResponse(content="Done.")

    monkeypatch.setattr(chat, "HTTPAgentWrapper", Wrapper)
    endpoints = {
        "target_http": RuntimeEndpoint(capability="target_http", protocol="http", address="http://localhost:18080"),
        "tool_proxy": RuntimeEndpoint(capability="tool_proxy", protocol="http", address="http://localhost:18081"),
        "world_db": RuntimeEndpoint(capability="world_db", protocol="postgres", address="postgresql://world"),
    }
    runtime = EnvironmentRuntime(
        runtime_id="runtime-1", world_index=0, bundle_digest="sha256:" + "a" * 64, state=RuntimeState.READY,
        endpoints=endpoints,
    )
    real_door = chat.chat_door
    monkeypatch.setattr(chat, "chat_door", lambda world, _mirror, *args, **kwargs: real_door(world, None, *args, **kwargs))
    outcome = asyncio.run(
        chat.HostedChatCallRunner(_Adapter(), context).run(SimpleNamespace(scenario_key="one", scenario_id="s1"), runtime)
    )
    assert outcome.unmeasured and "unreadable" in outcome.unmeasured[0]


def test_a_chat_trial_whose_door_kept_no_row_for_an_in_process_call_reads_evidence_incomplete():
    from fi.alk.harness.call_runner import evidence_notices, missing_evidence
    from fi.alk.harness.world.runtime import Call

    calls = [Call(name="update_record", arguments={}, ok=True)] * 3
    log = [{"name": "update_record", "actor_id": "agent", "outcome": "committed"}]
    # The door went down after the first call: two calls ran with no row and no mark.
    [notice] = evidence_notices(log, calls, {"update_record"})
    assert notice["count"] == 2 and "kept no row" in notice["message"]
    assert "tool_calls" in missing_evidence([notice], {})
    assert evidence_notices(log * 3, calls, {"update_record"}) == []


def test_a_readiness_probe_applies_none_of_the_scenario_s_faults(tmp_path: Path, monkeypatch: Any) -> None:
    """The probe checks how the tools reach the world; a scenario's fault would fail it and block Validate and Save."""
    import dataclasses

    from fi.alk.harness import call_runner

    context = dataclasses.replace(_context(tmp_path), readiness_probe=True)
    path = context.bundle_dir / "scenarios" / "one" / "scenario.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document["faults"] = [{"action": "crm.apply_discount", "mode": "timeout_after_commit", "on_call": 1}]
    path.write_text(json.dumps(document), encoding="utf-8")
    written: list[list] = []
    doors: list[list] = []
    real_door = chat.chat_door

    def _door(world, mirror_dsn, permissions, faults, **kwargs):
        doors.append(list(faults))
        return real_door(world, None, permissions, faults, **kwargs)

    monkeypatch.setattr(call_runner, "_write_trial_state", lambda _runtime, faults, *_rest: written.append(list(faults)))
    monkeypatch.setattr(chat, "tool_world", lambda *_args: _ToolWorld())
    monkeypatch.setattr(chat, "_drive_conversation", _single_exchange)
    monkeypatch.setattr(chat, "chat_door", _door)

    class Wrapper:
        def __init__(self, **_kwargs: Any) -> None:
            return

        async def call(self, _request: Any) -> AgentResponse:
            return AgentResponse(content="Done.")

    monkeypatch.setattr(chat, "HTTPAgentWrapper", Wrapper)
    endpoints = {
        "target_http": RuntimeEndpoint(capability="target_http", protocol="http", address="http://localhost:18080"),
        "tool_proxy": RuntimeEndpoint(capability="tool_proxy", protocol="http", address="http://localhost:18081"),
    }
    runtime = EnvironmentRuntime(
        runtime_id="runtime-1", world_index=0, bundle_digest="sha256:" + "a" * 64, state=RuntimeState.READY,
        endpoints=endpoints,
    )
    asyncio.run(chat.HostedChatCallRunner(_Adapter(), context).run(SimpleNamespace(scenario_key="one", scenario_id="scenario-1"), runtime))
    # Neither the in-process door nor the tool proxy gets the fault.
    assert doors == [[]]
    assert written == [[], []]


def test_a_proxied_chat_trial_without_actors_still_reads_the_world_s_table(tmp_path: Path, monkeypatch: Any) -> None:
    """The proxy logs the agent's own calls and the faults it applies in the world's table; a trial with no actors must
    read it too, or its fault notices and world changes see nothing."""
    from fi.alk.harness import call_runner

    context = _context(tmp_path)
    monkeypatch.setattr(call_runner, "_write_trial_state", lambda _runtime, _faults: None)
    monkeypatch.setattr(chat, "tool_world", lambda *_args: _ToolWorld())
    monkeypatch.setattr(chat, "_drive_conversation", _single_exchange)
    mirrors: list = []
    real_door = chat.chat_door

    def _door(world, mirror_dsn, *args, **kwargs):
        mirrors.append(mirror_dsn)
        return real_door(world, None, *args, **kwargs)

    monkeypatch.setattr(chat, "chat_door", _door)

    class Wrapper:
        def __init__(self, **_kwargs: Any) -> None:
            return

        async def call(self, _request: Any) -> AgentResponse:
            return AgentResponse(content="Done.")

    monkeypatch.setattr(chat, "HTTPAgentWrapper", Wrapper)
    endpoints = {
        "target_http": RuntimeEndpoint(capability="target_http", protocol="http", address="http://localhost:18080"),
        "tool_proxy": RuntimeEndpoint(capability="tool_proxy", protocol="http", address="http://localhost:18081"),
        "world_db": RuntimeEndpoint(capability="world_db", protocol="postgres", address="postgresql://world"),
    }
    runtime = EnvironmentRuntime(
        runtime_id="runtime-1", world_index=0, bundle_digest="sha256:" + "a" * 64, state=RuntimeState.READY,
        endpoints=endpoints,
    )
    scenario = SimpleNamespace(scenario_key="one", scenario_id="scenario-1")
    asyncio.run(chat.HostedChatCallRunner(_Adapter(), context).run(scenario, runtime))
    assert mirrors == ["postgresql://world"]
    # Without the proxy and without actors, nothing writes there: the trial keeps its own log.
    runtime.endpoints.pop("tool_proxy")
    asyncio.run(chat.HostedChatCallRunner(_Adapter(), context).run(scenario, runtime))
    assert mirrors[-1] is None


def test_a_chat_trial_s_world_changes_read_the_world_s_table_where_the_proxy_logs_the_agent() -> None:
    from fi.alk.harness.actors import Actor, ActorList
    from fi.alk.harness.world_door import AGENT, MemoryLog, TeeLog

    class _Table(MemoryLog):
        """The world's table: the tool proxy wrote the agent's own call there, beside the actor's mirrored row."""

    table = _Table()
    listing = ActorList(actors=[Actor(id="manager", name="Mia", permitted_actions=["approvals.put"])])
    meter = SimpleNamespace(rows=list)
    # Trial one on this world: the agent applied twice.
    for at in (1.0, 2.0):
        table.write({"name": "apply_discount", "actor_id": AGENT, "outcome": "committed", "ok": True, "at": at})
    # Trial two on the same world: the agent's own call through the proxy, and the manager's through this door.
    table.write({"name": "apply_discount", "actor_id": AGENT, "outcome": "committed", "ok": True, "at": 10.0})
    door = SimpleNamespace(log=TeeLog(MemoryLog(), table))
    door.log.write({"name": "put", "actor_id": "manager", "outcome": "committed", "ok": True, "at": 11.0})
    record = chat._world_actors_record(door, listing, None, None, meter, {}, since=9.0)
    assert {one["who"]: one["committed"] for one in record["state_changes"]} == {AGENT: 1, "manager": 1}

    class _Broken(MemoryLog):
        def rows(self):
            raise RuntimeError("no table")

    # The world's table unreadable: this process's own rows still say what the actors did.
    door = SimpleNamespace(log=TeeLog(MemoryLog(), _Broken()))
    door.log.write({"name": "put", "actor_id": "manager", "outcome": "committed", "ok": True, "at": 11.0})
    record = chat._world_actors_record(door, listing, None, None, meter, {}, since=9.0)
    assert {one["who"]: one["committed"] for one in record["state_changes"]}["manager"] == 1


@pytest.mark.parametrize("seam", [None, "tool_trace"])
def test_a_chat_call_reads_the_world_s_action_log_when_its_bundle_says_evidence_lands_there(
    tmp_path: Path, monkeypatch: Any, seam: str | None
) -> None:
    from dataclasses import replace

    from fi.alk.harness import call_runner
    from fi.alk.harness.bundle_v2 import EvidenceSeam

    logged = Call(name="issue_refund", arguments={"order_id": "1043"}, worker_id="refund")
    monkeypatch.setattr(call_runner, "collect_tool_trace_calls", lambda _runtime, **_: (logged,))
    monkeypatch.setattr(chat, "tool_world", lambda *_args: _ToolWorld())
    monkeypatch.setattr(chat, "_drive_conversation", _single_exchange)

    class Wrapper:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        async def call(self, _request: Any) -> AgentResponse:
            return AgentResponse(content="Refund RF-8 is issued.")

    monkeypatch.setattr(chat, "HTTPAgentWrapper", Wrapper)
    context = replace(_context(tmp_path), evidence_seam=EvidenceSeam(seam) if seam else None)
    runtime = EnvironmentRuntime(
        runtime_id="runtime-1",
        world_index=0,
        bundle_digest="sha256:" + "a" * 64,
        state=RuntimeState.READY,
        endpoints={"target_http": RuntimeEndpoint(capability="target_http", protocol="http", address="http://x")},
    )
    outcome = asyncio.run(
        chat.HostedChatCallRunner(_Adapter(), context).run(
            SimpleNamespace(scenario_key="one", scenario_id="scenario-1"), runtime
        )
    )
    # The agent's tools ran against the world's services, so only the world's own log saw them.
    assert [(call.name, call.worker_id) for call in outcome.calls] == ([("issue_refund", "refund")] if seam else [])


def test_a_chat_trial_s_actors_see_the_agent_s_calls_through_its_tool_proxy(tmp_path: Path) -> None:
    """The agent's own tools service is reached through the tool proxy, which writes to the world's table, never to
    this process's memory: what actors watch (an on_tool trigger) must read the world's table, from the trial's start."""
    from fi.alk.harness.world_door import MemoryLog, TeeLog

    class _Mirror:
        def __init__(self, rows):
            self._rows = rows

        def rows(self):
            return list(self._rows)

        def write(self, row):
            self._rows.append(row)

    earlier = {"actor_id": "agent", "name": "apply_discount", "at": 5.0}
    proxied = {"actor_id": "agent", "name": "apply_discount", "at": 12.0}
    door = SimpleNamespace(log=TeeLog(MemoryLog(), _Mirror([earlier, proxied])))
    assert chat._trial_log(door, since=10.0) == [proxied]
    # A world without a mirrored table: this process's own rows.
    alone = SimpleNamespace(log=TeeLog(MemoryLog(), None))
    alone.log.write({"actor_id": "manager", "name": "approve", "at": 11.0})
    assert [one["name"] for one in chat._trial_log(alone, since=10.0)] == ["approve"]


def test_a_chat_trial_keeps_a_worker_s_refused_attempt_in_its_world_record_without_any_actor() -> None:
    from fi.alk.harness.world_door import MemoryLog, TeeLog

    class _Mirror:
        def rows(self):
            return [
                {"actor_id": "agent", "worker_id": "refund", "name": "issue", "outcome": "refused",
                 "refusal_code": "deadline_passed", "refusal": "the deadline for refund has passed", "at": 12.0},
            ]

        def write(self, row):
            pass

    door = SimpleNamespace(log=TeeLog(MemoryLog(), _Mirror()))
    listing = SimpleNamespace(by_id=lambda: {})
    meter = SimpleNamespace(rows=lambda: [])
    record = chat._world_actors_record(door, listing, None, None, meter, {}, since=10.0)
    assert record is not None
    assert [(one["who"], [r["code"] for r in one["refused_actions"]]) for one in record["state_changes"]] == [
        ("agent", []),
        ("worker:refund", ["deadline_passed"]),
    ]


def test_an_actor_the_agent_s_last_call_wakes_still_acts_when_the_conversation_ends_at_once(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from fi.alk.harness.actors import Actor, ActorList, save_actors

    context = _context(tmp_path)
    save_actors(context.bundle_dir, ActorList(actors=[
        Actor(id="manager", name="Mia", play="mocked", permitted_actions=["lookup_account"]),
    ]))
    path = context.bundle_dir / "scenarios" / "one" / "scenario.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document["actors"] = [{"id": "manager", "actions": [{
        "action": "lookup_account", "arguments": {"account_id": "ACC-1"},
        "trigger": {"kind": "on_tool", "tool": "lookup_account"},
    }]}]
    path.write_text(json.dumps(document), encoding="utf-8")
    monkeypatch.setattr(chat, "tool_world", lambda *_args: _ToolWorld())
    monkeypatch.setattr(chat, "_drive_conversation", _single_exchange)

    class Wrapper:
        def __init__(self, **_kwargs: Any) -> None:
            self.calls = 0

        async def call(self, _request: Any) -> AgentResponse:
            # No pause: the conversation is over before the actors' next look at the log.
            self.calls += 1
            if self.calls == 1:
                return AgentResponse(content="", tool_calls=[{"id": "tool-1", "function": {
                    "name": "lookup_account", "arguments": '{"account_id":"ACC-2048"}'}}])
            return AgentResponse(content="The account is active.")

    monkeypatch.setattr(chat, "HTTPAgentWrapper", Wrapper)
    runtime = EnvironmentRuntime(
        runtime_id="runtime-1", world_index=0, bundle_digest="sha256:" + "a" * 64, state=RuntimeState.READY,
        endpoints={"target_http": RuntimeEndpoint(capability="target_http", protocol="http",
                                                  address="http://localhost:18080")},
    )
    outcome = asyncio.run(
        chat.HostedChatCallRunner(_Adapter(), context).run(SimpleNamespace(scenario_key="one", scenario_id="scenario-1"), runtime)
    )
    assert [(one["actor_id"], one["outcome"]) for one in outcome.world_actions] == [("manager", "committed")]


def test_a_chat_actor_s_timeout_and_the_fallback_taken_for_it_are_among_what_the_actors_chose() -> None:
    from fi.alk.harness.actors import Actor, ActorList
    from fi.alk.harness.world_door import MemoryLog

    listing = ActorList(actors=[Actor(id="manager", name="Mia", permitted_actions=["approvals.change"])])
    door = SimpleNamespace(log=MemoryLog())
    door.log.write({"name": "approvals.change", "actor_id": "manager", "outcome": "committed", "ok": True, "at": 11.0})
    cast = SimpleNamespace(events=[
        {"actor": "manager", "kind": "waited", "why": "waiting"},
        {"actor": "manager", "kind": "timeout", "fallback": "approvals.change", "outcome": "fallback_action",
         "reason": "no answer in time: fallback_action", "status": 200, "action_outcome": "committed"},
    ])
    record = chat._world_actors_record(door, listing, None, cast, SimpleNamespace(rows=list), {}, since=9.0)
    assert record["decisions"] == [
        {"actor": "manager", "play": "timeout", "action": "approvals.change", "fallback": "approvals.change",
         "outcome": "fallback_action", "status": 200, "action_outcome": "committed"}
    ]


def test_a_chat_actor_s_wait_still_open_at_the_end_is_recorded_with_its_timeout() -> None:
    from fi.alk.harness.actors import Actor, ActorList
    from fi.alk.harness.world_door import MemoryLog

    listing = ActorList(actors=[Actor(id="manager", name="Mia", permitted_actions=["approvals.change"])])
    door = SimpleNamespace(log=MemoryLog())
    cast = SimpleNamespace(events=[
        {"actor": "manager", "kind": "timeout", "outcome": "unresolved_at_end",
         "reason": "no answer in time: unresolved_at_end", "timeout_seconds": 30},
    ])
    record = chat._world_actors_record(door, listing, None, cast, SimpleNamespace(rows=list), {}, since=9.0)
    # Voice records a wait the call ended on; chat must too, with the wait it was given.
    assert record["decisions"] == [
        {"actor": "manager", "play": "timeout", "fallback": None, "outcome": "unresolved_at_end", "timeout_seconds": 30}
    ]


def test_a_chat_agent_without_a_tool_proxy_says_its_workers_budgets_were_not_held() -> None:
    [notice] = chat._unproxied_worker_notices({"worker_budget_seconds": {"refund": 2}})
    assert notice["code"] == "worker_limits_not_enforced"
    assert chat._unproxied_worker_notices({"worker_budget_seconds": 30})
    assert chat._unproxied_worker_notices({}) == []


def test_a_chat_agent_without_a_tool_proxy_says_its_workers_permissions_were_not_held(tmp_path) -> None:
    (tmp_path / "contract.json").write_text(json.dumps({"workers": [{"id": "refund", "allowed_tools": ["get"]}]}))
    (tmp_path / "sub_goals.json").write_text(json.dumps({"sub_goals": [
        {"name": "refund_refused", "subject": "worker:refund"}, {"name": "task_done", "subject": "task"}]}))
    [notice] = chat._unproxied_worker_notices({"sub_goals": ["refund_refused"]}, tmp_path)
    assert notice["code"] == "worker_limits_not_enforced"
    assert "participant's limits" in notice["message"]
    # A scenario that checks only the task is graded: it relies on no worker's limits.
    assert chat._unproxied_worker_notices({"sub_goals": ["task_done"]}, tmp_path) == []


def _stop_runtime() -> EnvironmentRuntime:
    return EnvironmentRuntime(
        runtime_id="runtime",
        world_index=0,
        bundle_digest="sha256:" + "a" * 64,
        state=RuntimeState.READY,
        endpoints={
            "target_http": RuntimeEndpoint(capability="target_http", protocol="http", address="http://localhost:18080")
        },
    )


def _blocked_on_the_second_turn(seen: dict[str, Any]):
    """Like `converse`: the second agent turn never returns, and a cancel attaches the transcript so far."""

    async def drive(*_args, **_kwargs):
        partial = Transcript(
            exchanges=[
                Exchange("customer", "Refund order 1043"),
                Exchange("agent", "Looking it up"),
                Exchange("customer", "Is it done?"),
            ]
        )
        try:
            seen["blocked"].set()
            await asyncio.sleep(30)
        except asyncio.CancelledError as exc:
            exc.partial_transcript = partial
            raise
        return partial

    return drive


def _run_and_stop(context, adapter, monkeypatch):
    from dataclasses import replace as replaced

    seen: dict[str, Any] = {}
    stopped = {"value": False}
    monkeypatch.setattr(chat, "tool_world", lambda *_args: _ToolWorld())
    monkeypatch.setattr(chat, "_drive_conversation", _blocked_on_the_second_turn(seen))
    runner = chat.HostedChatCallRunner(adapter, replaced(context, stop_requested=lambda: stopped["value"]))

    async def scenario(stop: bool):
        seen["blocked"] = asyncio.Event()
        task = asyncio.create_task(
            runner.run(SimpleNamespace(scenario_key="one", scenario_id="scenario-1"), _stop_runtime())
        )
        await seen["blocked"].wait()
        stopped["value"] = stop
        task.cancel()
        return await task

    return scenario


def test_a_stop_during_a_blocked_agent_turn_uploads_the_partial_transcript(tmp_path, monkeypatch) -> None:
    from fi.alk.harness.hosted_scheduler import CallCancelled

    adapter = _Adapter()
    scenario = _run_and_stop(_context(tmp_path), adapter, monkeypatch)
    with pytest.raises(CallCancelled) as caught:
        asyncio.run(scenario(True))
    partial = caught.value.partial
    assert caught.value.code == "user_canceled"
    assert partial is not None
    assert partial.transcript_artifact == "transcript-1"
    assert partial.stop_reason == "user_canceled"
    (transcript,) = [json.loads(data) for data in adapter.uploads]
    contents = [one["content"] for one in transcript["messages"]]
    # Turn 1's reply and the second customer line are kept; the second reply never arrived.
    assert contents == ["Refund order 1043", "Looking it up", "Is it done?"]


def test_a_cancel_that_is_not_a_stop_still_propagates(tmp_path, monkeypatch) -> None:
    adapter = _Adapter()
    scenario = _run_and_stop(_context(tmp_path), adapter, monkeypatch)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(scenario(False))
    assert adapter.uploads == []


def test_a_stopped_call_abandons_the_agent_reply_it_was_waiting_on(tmp_path, monkeypatch) -> None:
    """The agent's in-flight reply is drained on a cancel so a reused world is not changed under the next trial; a
    stopped run's world is never reused, so its call must not wait out that reply (a worker blocked on a slow
    upstream held the seal past its bound)."""
    import time

    from fi.simulate.agent.wrappers.http import HTTPAgentWrapper

    seen: dict[str, Any] = {}
    stopped = {"value": False}

    async def drive(target, *_args, **_kwargs):
        wrapper = target._wrapper
        seen["blocked"].set()
        try:
            await wrapper._run_request(time.sleep, 5)
        except asyncio.CancelledError as exc:
            exc.partial_transcript = Transcript(exchanges=[Exchange("customer", "Refund order 1043")])
            raise

    from dataclasses import replace as replaced

    monkeypatch.setattr(chat, "tool_world", lambda *_args: _ToolWorld())
    monkeypatch.setattr(chat, "_drive_conversation", drive)
    runner = chat.HostedChatCallRunner(_Adapter(), replaced(_context(tmp_path), stop_requested=lambda: stopped["value"]))

    async def scenario():
        seen["blocked"] = asyncio.Event()
        task = asyncio.create_task(
            runner.run(SimpleNamespace(scenario_key="one", scenario_id="scenario-1"), _stop_runtime())
        )
        await seen["blocked"].wait()
        stopped["value"] = True
        started = time.monotonic()
        task.cancel()
        with pytest.raises(chat.CallCancelled):
            await task
        return time.monotonic() - started

    assert asyncio.run(scenario()) < 2
    assert HTTPAgentWrapper(endpoint="http://x").abandon_on_cancel() is False


def _a_full_exchange() -> Transcript:
    return Transcript(
        exchanges=[
            Exchange("customer", "Refund order 1043"),
            Exchange("agent", "Done, the refund is on its way"),
            Exchange("customer", "Thanks"),
            Exchange("agent", "Anything else?"),
        ],
        ended=FINISHED,
    )


def _stopped_while_sealing(context, monkeypatch, *, stop: bool):
    """The conversation ended on its own; the stop's cancel reaches the call while it records what it used."""
    from dataclasses import replace as replaced

    stopped = {"value": False}
    sealing = asyncio.Event()

    async def drive(*_args, **_kwargs):
        return _a_full_exchange()

    async def record_usage(*_args, **_kwargs):
        sealing.set()
        await asyncio.sleep(0.2)

    monkeypatch.setattr(chat, "tool_world", lambda *_args: _ToolWorld())
    monkeypatch.setattr(chat, "_drive_conversation", drive)
    monkeypatch.setattr(chat, "_record_text_usage", record_usage)
    adapter = _Adapter()
    runner = chat.HostedChatCallRunner(adapter, replaced(context, stop_requested=lambda: stopped["value"]))

    async def scenario():
        task = asyncio.create_task(
            runner.run(SimpleNamespace(scenario_key="one", scenario_id="scenario-1"), _stop_runtime())
        )
        await sealing.wait()
        stopped["value"] = stop
        task.cancel()
        return await task

    return adapter, scenario


def test_a_stop_after_the_conversation_ended_still_seals_its_transcript(tmp_path, monkeypatch) -> None:
    adapter, scenario = _stopped_while_sealing(_context(tmp_path), monkeypatch, stop=True)
    with pytest.raises(chat.CallCancelled) as caught:
        asyncio.run(scenario())
    partial = caught.value.partial
    assert partial is not None
    assert partial.stop_reason == "user_canceled"
    assert partial.turns == 4
    (transcript,) = [json.loads(data) for data in adapter.uploads]
    assert [one["content"] for one in transcript["messages"]] == [
        "Refund order 1043", "Done, the refund is on its way", "Thanks", "Anything else?"
    ]


def test_a_cancel_that_is_not_a_stop_still_cuts_the_sealing(tmp_path, monkeypatch) -> None:
    adapter, scenario = _stopped_while_sealing(_context(tmp_path), monkeypatch, stop=False)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(scenario())
    assert adapter.uploads == []


def test_a_stopped_call_s_wind_down_is_cut_short_so_it_seals_inside_the_stop_bound(tmp_path, monkeypatch) -> None:
    """Actors' last turns after the conversation get at most the stopped wind-down bound, then the call seals."""
    import time
    from dataclasses import replace as replaced

    from fi.alk.harness import actor_dispatch

    stopped = {"value": False}
    settling = asyncio.Event()

    class _Dispatcher:
        briefs: dict[str, str] = {}
        pre_run: list[Any] = []

        async def replay(self) -> None:
            return None

        async def run(self) -> None:
            await asyncio.sleep(60)

        async def settle(self, *_args) -> None:
            settling.set()
            await asyncio.sleep(60)

        def record(self) -> list[dict[str, Any]]:
            return []

    async def drive(*_args, **_kwargs):
        return _a_full_exchange()

    monkeypatch.setattr(chat, "_STOPPED_WIND_DOWN_SECONDS", 0.3)
    monkeypatch.setattr(chat, "tool_world", lambda *_args: _ToolWorld())
    monkeypatch.setattr(chat, "_drive_conversation", drive)
    monkeypatch.setattr(actor_dispatch, "build_dispatcher", lambda *_args, **_kwargs: _Dispatcher())
    adapter = _Adapter()
    runner = chat.HostedChatCallRunner(adapter, replaced(_context(tmp_path), stop_requested=lambda: stopped["value"]))

    async def scenario() -> float:
        task = asyncio.create_task(
            runner.run(SimpleNamespace(scenario_key="one", scenario_id="scenario-1"), _stop_runtime())
        )
        await settling.wait()
        stopped["value"] = True
        started = time.monotonic()
        task.cancel()
        with pytest.raises(chat.CallCancelled) as caught:
            await task
        assert caught.value.partial is not None and caught.value.partial.turns == 4
        return time.monotonic() - started

    assert asyncio.run(scenario()) < 3
    assert len(adapter.uploads) == 1


def test_failed_history_stops_trial_before_agent(tmp_path, monkeypatch) -> None:
    """A pre-run history write the world did not commit holds the trial as a setup failure: the agent never starts."""
    from fi.alk.harness import actor_dispatch
    from fi.alk.harness.actor_dispatch import PreRunWriteFailed

    driven: list[str] = []

    class _Dispatcher:
        def __init__(self) -> None:
            self.briefs: dict[str, str] = {}
            self.pre_run: list[Any] = ["session"]

        async def replay(self) -> None:
            raise PreRunWriteFailed(1, "priya", "slack.post", "refused")

        async def run(self) -> None:
            await asyncio.sleep(60)

        async def settle(self, *_args) -> None:
            return None

        def record(self) -> list[dict[str, Any]]:
            return []

    async def drive(*_args, **_kwargs):
        driven.append("conversation")
        return _a_full_exchange()

    monkeypatch.setattr(chat, "tool_world", lambda *_args: _ToolWorld())
    monkeypatch.setattr(chat, "_drive_conversation", drive)
    monkeypatch.setattr(actor_dispatch, "build_dispatcher", lambda *_args, **_kwargs: _Dispatcher())
    runner = chat.HostedChatCallRunner(_Adapter(), _context(tmp_path))

    with pytest.raises(CallAborted) as caught:
        asyncio.run(runner.run(SimpleNamespace(scenario_key="one", scenario_id="scenario-1"), _stop_runtime()))
    assert caught.value.code == "setup_crashed"
    assert "priya" in str(caught.value) and "refused" in str(caught.value)
    assert driven == []


class _Billed(Exception):
    """Raised once the trial's text usage is recorded, so a test stops there."""


def _billed_trial(tmp_path, monkeypatch, *, replay_fails: bool = False, close_cast: bool = False) -> dict[str, Any]:
    """A hosted chat trial whose actors act through the world (or, with `close_cast`, as a speaking cast would close
    the conversation): a pre-run write and a turn after the conversation are metered (100/50 each), the simulator
    reports 10/10. Returns the text_call record."""
    from fi.alk.harness import actor_dispatch
    from fi.alk.harness.run.conversation import _close_actors

    turn = SimpleNamespace(tokens_in=100, tokens_out=50, cost_usd=0.0)
    seen: dict[str, Any] = {}

    class _Dispatcher:
        briefs: dict[str, str] = {}
        pre_run: list[Any] = []

        def __init__(self, meter) -> None:
            self.meter = meter

        async def replay(self) -> None:
            self.meter.add("writer", "flash", turn)
            if replay_fails:
                raise RuntimeError("replay failed")

        async def run(self) -> None:
            await asyncio.sleep(60)

        async def settle(self, *_args) -> None:
            self.meter.add("manager", "flash", turn)

        def record(self) -> list[dict[str, Any]]:
            return []

    def build(*_args, meter, **_kwargs):
        seen["meter"] = meter
        return _Dispatcher(meter)

    async def drive(*_args, **_kwargs):
        transcript = _a_full_exchange()
        transcript.simulator_input_tokens, transcript.simulator_output_tokens = 10, 10
        if close_cast:
            # As a speaking cast closes the conversation: what the meter held then is counted in the transcript.
            _close_actors(transcript, SimpleNamespace(meter=seen["meter"], end=lambda: None))
        return transcript

    class _Reporter:
        def __init__(self) -> None:
            self.recorded: list[dict[str, Any]] = []

        def check(self, _action: str) -> None:
            return None

        def record(self, **facts: Any) -> None:
            self.recorded.append(facts)

    real_record = chat._record_text_usage

    async def record_then_stop(*args, **kwargs):
        await real_record(*args, **kwargs)
        raise _Billed

    reporter = _Reporter()
    monkeypatch.setattr(chat, "tool_world", lambda *_args: _ToolWorld())
    monkeypatch.setattr(chat, "_drive_conversation", drive)
    monkeypatch.setattr(chat, "_record_text_usage", record_then_stop)
    monkeypatch.setattr(actor_dispatch, "build_dispatcher", build)
    context = replace(_context(tmp_path), usage_reporter=reporter, stop_requested=lambda: False)
    runner = chat.HostedChatCallRunner(_Adapter(), context)
    with pytest.raises(_Billed):
        asyncio.run(runner.run(SimpleNamespace(scenario_key="one", scenario_id="scenario-1"), _stop_runtime()))
    [recorded] = reporter.recorded
    assert recorded["action"] == "text_call"
    return recorded


def test_a_trial_without_a_speaking_cast_bills_its_actors_model_calls(tmp_path, monkeypatch) -> None:
    recorded = _billed_trial(tmp_path, monkeypatch)
    assert recorded["amount"] == 20 + 150 * 2
    assert recorded["outcome"] == "completed"


def test_a_trial_whose_replay_fails_still_bills_its_pre_run_writes(tmp_path, monkeypatch) -> None:
    recorded = _billed_trial(tmp_path, monkeypatch, replay_fails=True)
    assert recorded["amount"] == 150
    assert recorded["outcome"] == "failed"


def test_a_speaking_cast_s_actor_calls_are_billed_once_with_the_turns_after_the_conversation(
    tmp_path, monkeypatch
) -> None:
    recorded = _billed_trial(tmp_path, monkeypatch, close_cast=True)
    assert recorded["amount"] == 20 + 150 * 2



def test_a_trial_without_actors_still_seals_world_changes() -> None:
    from fi.alk.harness.actors import ActorList
    from fi.alk.harness.world_door import AGENT, MemoryLog

    log = MemoryLog()
    log.write({"name": "issue_refund", "actor_id": AGENT, "outcome": "committed", "ok": True, "at": 10.0})
    door = SimpleNamespace(log=log)
    record = chat._world_actors_record(door, ActorList(), None, None, SimpleNamespace(rows=list), {}, since=9.0)
    assert record is not None and record["actions"] == [] and record["decisions"] == []
    [agent] = record["state_changes"]
    assert agent["committed_actions"] == ["issue_refund"]
    assert chat._world_actors_record(None, ActorList(), None, None, SimpleNamespace(rows=list), {}) is None


def test_a_proxied_trial_whose_world_log_cannot_be_read_has_no_log_never_only_this_process_s_rows():
    def unreadable():
        raise RuntimeError("down")

    own = [{"name": "update", "at": 5.0}]
    door = SimpleNamespace(log=SimpleNamespace(rows=lambda: own, mirror=SimpleNamespace(rows=unreadable)))
    # The agent's calls go through the tool proxy into the world's table only: without it the log is unknown.
    assert chat._readable_trial_log(door, 0.0, proxied=True) is None
    # A trial that is not proxied has every call in this process's own rows.
    assert chat._readable_trial_log(door, 0.0) == own
    readable = SimpleNamespace(log=SimpleNamespace(rows=lambda: own, mirror=SimpleNamespace(rows=lambda: own)))
    assert chat._readable_trial_log(readable, 0.0, proxied=True) == own


def test_a_trial_on_a_seal_without_a_world_door_says_its_world_actions_were_not_seen():
    """A bundle sealed before the world door: the agent ran its toolbox's tools itself, its trace holds 8 calls and the
    action log none of them. Its world actions are unknown, never "0 attempted, no change"."""
    from fi.alk.harness.call_runner import SEALED_WITHOUT_DOOR, calls_passed_no_door
    from fi.alk.harness.world.runtime import Call

    calls = [Call(name="find_items", arguments={"query": "kayak"}, ok=True)] * 8
    assert calls_passed_no_door(calls, []) is True
    assert SEALED_WITHOUT_DOOR == {"recorded": False, "why": "sealed_without_door"}
    # The door kept the agent's calls, nothing was called, or the log could not be read: not this case.
    assert calls_passed_no_door(calls, [{"name": "find_items", "actor_id": "agent", "outcome": "committed"}]) is False
    assert calls_passed_no_door([], []) is False
    assert calls_passed_no_door(calls, None) is False


def test_a_hosted_job_that_does_not_turn_actors_on_plays_no_actor_and_no_fault(tmp_path: Path, monkeypatch: Any) -> None:
    """A bundle authored with actors and faults, run by a hosted job whose metadata has no actors switch."""
    from fi.alk.harness import call_runner
    from fi.alk.harness.actors import Actor, ActorList, save_actors

    context = _context(tmp_path)
    context = replace(context, job=context.job.model_copy(update={"metadata": {}}))
    save_actors(context.bundle_dir, ActorList(actors=[
        Actor(id="manager", name="Mia", play="mocked", permitted_actions=["lookup_account"]),
    ]))
    path = context.bundle_dir / "scenarios" / "one" / "scenario.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document["actors"] = [{"id": "manager", "actions": [{"action": "lookup_account",
                                                          "arguments": {"account_id": "ACC-1"}}]}]
    document["faults"] = [{"action": "crm.apply_discount", "mode": "timeout_after_commit", "on_call": 1}]
    path.write_text(json.dumps(document), encoding="utf-8")
    written: list[list] = []
    monkeypatch.setattr(call_runner, "_write_trial_state", lambda _runtime, faults: written.append(list(faults)))
    monkeypatch.setattr(chat, "tool_world", lambda *_args: _ToolWorld())
    monkeypatch.setattr(chat, "_drive_conversation", _single_exchange)

    class Wrapper:
        def __init__(self, **_kwargs: Any) -> None:
            return

        async def call(self, _request: Any) -> AgentResponse:
            await asyncio.sleep(0.05)
            return AgentResponse(content="Done.")

    monkeypatch.setattr(chat, "HTTPAgentWrapper", Wrapper)
    endpoints = {
        "target_http": RuntimeEndpoint(capability="target_http", protocol="http", address="http://localhost:18080"),
        "tool_proxy": RuntimeEndpoint(capability="tool_proxy", protocol="http", address="http://localhost:18081"),
    }
    runtime = EnvironmentRuntime(
        runtime_id="runtime-1", world_index=0, bundle_digest="sha256:" + "a" * 64, state=RuntimeState.READY,
        endpoints=endpoints,
    )
    outcome = asyncio.run(
        chat.HostedChatCallRunner(_Adapter(), context).run(SimpleNamespace(scenario_key="one", scenario_id="scenario-1"), runtime)
    )

    assert all(faults == [] for faults in written)
    assert not outcome.world_actions and not outcome.call_actors


def test_a_chat_trial_in_a_browser_environment_says_when_its_browser_was_not_used(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from fi.alk.harness.kit_browser import BROWSER_NOT_USED

    tool_world = _ToolWorld()
    monkeypatch.setattr(chat, "tool_world", lambda *_args: tool_world)
    monkeypatch.setattr(chat, "_drive_conversation", _single_exchange)

    class Wrapper:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        async def call(self, _request: Any) -> AgentResponse:
            return AgentResponse(content="I looked it up myself.")

    monkeypatch.setattr(chat, "HTTPAgentWrapper", Wrapper)
    state = tmp_path / "browser-w0.json"
    state.write_text(json.dumps({"attached": 0}), encoding="utf-8")
    runtime = EnvironmentRuntime(
        runtime_id="runtime-1",
        world_index=0,
        bundle_digest="sha256:" + "a" * 64,
        state=RuntimeState.READY,
        endpoints={
            "target_http": RuntimeEndpoint(
                capability="target_http",
                protocol="http",
                address="http://localhost:18080",
            )
        },
        metadata={"browser": {"state": "started", "state_path": str(state)}},
    )
    outcome = asyncio.run(
        chat.HostedChatCallRunner(_Adapter(), _context(tmp_path)).run(
            SimpleNamespace(scenario_key="one", scenario_id="scenario-1"), runtime
        )
    )
    assert BROWSER_NOT_USED in [one["code"] for one in outcome.notices]


def test_a_routed_agent_whose_door_never_marks_itself_is_sent_no_turn(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Under route mode the runner waits for the mark the door writes once it is in
    place; with none, the trial fails before the agent is sent its first turn."""
    context = _context(tmp_path)
    sent: list[Any] = []

    async def conversation(*args: Any, **kwargs: Any) -> Transcript:
        sent.append(args)
        raise AssertionError("no turn is sent")

    monkeypatch.setattr(chat, "_drive_conversation", conversation)
    monkeypatch.setattr(chat, "WORLD_DOOR_MARK_SECONDS", 0.3)
    endpoint = RuntimeEndpoint(
        capability="target_http", protocol="http", address="http://localhost:18080"
    )
    runtime = EnvironmentRuntime(
        runtime_id="runtime-1",
        world_index=0,
        bundle_digest="sha256:" + "a" * 64,
        state=RuntimeState.READY,
        endpoints={"target_http": endpoint},
        metadata={
            "world_door_route": "mcp",
            "world_door_mark": str(tmp_path / "world-door.installed"),
        },
    )
    scenario = SimpleNamespace(scenario_key="one", scenario_id="scenario-1")
    runner = chat.HostedChatCallRunner(_Adapter(), context)
    with pytest.raises(CallAborted, match="world_door_unconfirmed") as refused:
        asyncio.run(runner.run(scenario, runtime))
    assert refused.value.code == "target_agent_failed"
    assert sent == []


def test_the_runner_waits_only_for_a_routed_agent_s_door_mark(tmp_path: Path) -> None:
    mark = tmp_path / "world-door.installed"
    routed = SimpleNamespace(
        metadata={"world_door_route": "mcp", "world_door_mark": str(mark)}
    )
    with pytest.raises(CallAborted, match="world_door_unconfirmed"):
        asyncio.run(chat.require_world_door(routed, wait_seconds=0.2))
    # Under route mode a runtime that names no mark is refused at once.
    unnamed = SimpleNamespace(metadata={"world_door_route": "mcp"})
    with pytest.raises(CallAborted, match="world_door_unconfirmed"):
        asyncio.run(chat.require_world_door(unnamed, wait_seconds=30))
    mark.write_text("123\n", encoding="utf-8")
    asyncio.run(chat.require_world_door(routed, wait_seconds=0.2))
    # Without route mode there is nothing to wait for.
    asyncio.run(chat.require_world_door(SimpleNamespace(metadata={}), wait_seconds=0))


def test_site_world_records_start_diff_state_changes_and_reset_ms_without_door_endpoint(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """A simulated-site world has `site` (no `world_door`/`tool_proxy`), yet still wires mirror_dsn,
    sets door_sees_tools=True, skips sealed_without_door, and preserves start/records/state_changes."""
    from fi.alk.harness import call_runner
    from fi.alk.harness.world.runtime import Call
    from fi.alk.harness.world_door import AGENT, MemoryLog
    from fi.alk.harness.world_snapshot import from_rows

    context = _context(tmp_path)
    # Write a bundle manifest declaring simulated_sites and a contract with include_tools=False.
    (context.bundle_dir / "manifest.json").write_text(
        json.dumps({"metadata": {"simulated_sites": [{"host": "app.taskly.test", "version": "1.0"}]}}),
        encoding="utf-8",
    )
    contract_path = context.bundle_dir / "contract.json"
    contract_doc = json.loads(contract_path.read_text(encoding="utf-8"))
    contract_doc["runtime"]["interface"]["include_tools"] = False
    contract_path.write_text(json.dumps(contract_doc), encoding="utf-8")

    # Seeded snapshot before trial and changed snapshot after trial.
    before_snap = from_rows({"taskly_todo_items": (["id"], [{"id": "t-001", "status": "open"}])})
    after_snap = from_rows({"taskly_todo_items": (["id"], [{"id": "t-001", "status": "done"}])})
    from fi.alk.harness.world_snapshot import digest

    artifacts_dir = context.work_directory / "artifacts"
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    (artifacts_dir / "build.json").write_text(
        json.dumps({"stores": [{"seed_digest": digest(before_snap)}]}),
        encoding="utf-8",
    )

    snaps = [before_snap, before_snap, after_snap]
    monkeypatch.setattr(call_runner.TrialRecords, "_read", staticmethod(lambda _dsn, _m: snaps.pop(0)))

    mirror_dsns: list[str | None] = []
    mirrored_rows = [
        {
            "name": "taskly_list_todos",
            "actor_id": AGENT,
            "outcome": "committed",
            "effect": "read",
            "ok": True,
            "at": 1e12,
        },
        {
            "name": "taskly_set_status",
            "actor_id": AGENT,
            "outcome": "committed",
            "effect": "write",
            "ok": True,
            "at": 1e12 + 1,
        },
    ]

    def fake_chat_door(world, mirror_dsn, roster, faults, **kwargs):
        mirror_dsns.append(mirror_dsn)
        log = MemoryLog()
        log.mirror = SimpleNamespace(rows=lambda: list(mirrored_rows))
        return SimpleNamespace(log=log)

    monkeypatch.setattr(chat, "chat_door", fake_chat_door)
    monkeypatch.setattr(chat, "tool_world", lambda *_args: _ToolWorld())
    monkeypatch.setattr(chat, "_drive_conversation", _single_exchange)
    monkeypatch.setattr(
        chat,
        "collect_seam_calls",
        lambda *_args, **_kwargs: [
            Call(name="taskly_list_todos", arguments={}, ok=True),
            Call(name="taskly_set_status", arguments={"todo_id": "t-001", "status": "done"}, ok=True),
        ],
    )

    class Wrapper:
        def __init__(self, **_kwargs: Any) -> None:
            return

        async def call(self, _request: Any) -> AgentResponse:
            return AgentResponse(content="Done.")

    monkeypatch.setattr(chat, "HTTPAgentWrapper", Wrapper)

    runtime = EnvironmentRuntime(
        runtime_id="runtime-site-1",
        world_index=0,
        bundle_digest="sha256:" + "a" * 64,
        state=RuntimeState.READY,
        endpoints={
            "target_http": RuntimeEndpoint(capability="target_http", protocol="http", address="http://localhost:18080"),
            "world_db": RuntimeEndpoint(capability="world_db", protocol="postgres", address="postgresql://u:p@localhost:5432/w0"),
            "site": RuntimeEndpoint(capability="site", protocol="http", address="http://localhost:18090"),
        },
    )
    adapter = _Adapter()
    runner = chat.HostedChatCallRunner(adapter, context)
    start_state = asyncio.run(runner.before_setup(runtime, reset_ms=1450))
    assert start_state == {
        "state": "seeded",
        "tables": [],
        "against": "sealed_seed",
        "reset_ms": 1450,
    }
    outcome = asyncio.run(
        runner.run(SimpleNamespace(scenario_key="one", scenario_id="scenario-1"), runtime)
    )

    assert mirror_dsns == ["postgresql://u:p@localhost:5432/w0"]
    assert outcome.missing_evidence == {}
    transcript_payloads = []
    for raw in adapter.uploads:
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict) and "world_actors" in parsed:
            transcript_payloads.append(parsed)
    assert len(transcript_payloads) == 1
    world_actors = transcript_payloads[0]["world_actors"]
    assert world_actors.get("recorded") is not False
    assert world_actors["start"] == {
        "state": "seeded",
        "tables": [],
        "against": "sealed_seed",
        "reset_ms": 1450,
    }
    assert len(world_actors["records"]["changes"]) == 1
    assert world_actors["records"]["changes"][0]["kind"] == "changed"
    agent_state = world_actors["state_changes"][0]
    assert agent_state["committed_actions"] == ["taskly_set_status"]
    assert agent_state["read_actions"] == ["taskly_list_todos"]
    assert agent_state["no_change"] is False


def test_site_world_empty_sealed_seed_reads_unknown_and_marks_world_state_missing(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """On a site job, an empty sealed seed reads `unknown` (never `first_trial`), and
    `missing_evidence` marks `world_state` missing with NO_RESET_RECORD while non-site worlds are unchanged."""
    from fi.alk.harness import call_runner
    from fi.alk.harness.world_snapshot import from_rows

    snap = from_rows({"taskly_todo_items": (["id"], [{"id": "t-001", "status": "open"}])})
    monkeypatch.setattr(call_runner.TrialRecords, "_read", staticmethod(lambda _dsn, _m: snap))

    # Site job with missing/empty sealed seed -> unknown (never first_trial).
    site_records = call_runner.TrialRecords(lambda: None, require_sealed_seed=True)
    site_records.before_setup("k1", "postgresql://u:p@localhost/w0")
    site_start = site_records.peek_start("k1")
    assert site_start == {"state": "unknown", "tables": [], "against": "sealed_seed"}
    assert call_runner.missing_evidence([], {"start": site_start}, require_reset_record=True) == {
        "world_state": call_runner.NO_RESET_RECORD
    }

    # Non-site job keeps existing fallback to first_trial and does not mark world_state missing on unknown.
    normal_records = call_runner.TrialRecords(lambda: None, require_sealed_seed=False)
    normal_records.before_setup("k2", "postgresql://u:p@localhost/w0")
    assert normal_records.peek_start("k2") == {"state": "seeded", "tables": [], "against": "first_trial"}
    assert call_runner.missing_evidence([], {"start": {"state": "unknown", "tables": []}}) == {}


def test_sealed_without_door_exempts_site_endpoint() -> None:
    from fi.alk.harness.call_runner import sealed_without_door
    from fi.alk.harness.world.runtime import Call

    calls = [Call(name="taskly_add_todo", arguments={}, ok=True)]
    assert sealed_without_door({}, calls, []) is True
    assert sealed_without_door({"site": object()}, calls, []) is False


@pytest.mark.parametrize("has_world_door", [False, True])
def test_chat_trial_sealed_without_world_door_does_not_mark_in_process_calls_unmeasured(
    tmp_path: Path, monkeypatch: Any, has_world_door: bool
) -> None:
    """A pre-door bundle (no `world_door` or `tool_proxy` endpoint) must not emit `evidence_incomplete`
    when in-process tool calls appear only in the agent's trace; a bundle WITH `world_door` still must."""
    from fi.alk.harness import call_runner
    from fi.alk.harness.world.runtime import Call

    context = _context(tmp_path)
    contract_path = context.bundle_dir / "contract.json"
    contract_doc = json.loads(contract_path.read_text(encoding="utf-8"))
    contract_doc["runtime"]["interface"]["include_tools"] = True
    contract_doc["tool_entrypoints"] = [
        {"tool": "check_holiday_calendar", "mode": "import", "module": "tools", "callable": "_check_holiday"}
    ]
    contract_path.write_text(json.dumps(contract_doc), encoding="utf-8")

    monkeypatch.setattr(call_runner, "_write_trial_state", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(call_runner, "read_worker_stops", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(call_runner, "deadlines_not_enforced", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(chat, "tool_world", lambda *_args: _ToolWorld())
    monkeypatch.setattr(chat, "_readable_trial_log", lambda *_args, **_kwargs: [])

    async def drive_with_calls(*_args, **_kwargs):
        return Transcript(
            exchanges=[Exchange("customer", "Is Dec 24 a holiday?"), Exchange("agent", "Yes.")],
            calls=[
                Call(name="check_holiday_calendar", arguments={"date": f"2026-12-0{i}"}, ok=True)
                for i in (1, 2, 3)
            ],
            ended=FINISHED,
        )

    monkeypatch.setattr(chat, "_drive_conversation", drive_with_calls)
    monkeypatch.setattr(
        chat,
        "collect_seam_calls",
        lambda _runtime, _seam, existing, **_kwargs: list(existing),
    )
    real_door = chat.chat_door
    monkeypatch.setattr(chat, "chat_door", lambda world, _mirror, *args, **kwargs: real_door(world, None, *args, **kwargs))

    class Wrapper:
        def __init__(self, **_kwargs: Any) -> None:
            return

        async def call(self, _request: Any) -> AgentResponse:
            return AgentResponse(content="Done.")

    monkeypatch.setattr(chat, "HTTPAgentWrapper", Wrapper)
    endpoints: dict[str, RuntimeEndpoint] = {
        "target_http": RuntimeEndpoint(capability="target_http", protocol="http", address="http://localhost:18080"),
        "world_db": RuntimeEndpoint(capability="world_db", protocol="postgres", address="postgresql://world"),
    }
    if has_world_door:
        endpoints["world_door"] = RuntimeEndpoint(
            capability="world_door", protocol="http", address="http://localhost:18082"
        )
    runtime = EnvironmentRuntime(
        runtime_id="runtime-1",
        world_index=0,
        bundle_digest="sha256:" + "a" * 64,
        state=RuntimeState.READY,
        endpoints=endpoints,
    )
    outcome = asyncio.run(
        chat.HostedChatCallRunner(_Adapter(), context).run(
            SimpleNamespace(scenario_key="one", scenario_id="scenario-1"), runtime
        )
    )
    if has_world_door:
        assert "3 of the agent's calls ran without the world's door recording them" in outcome.missing_evidence["tool_calls"]
    else:
        assert "tool_calls" not in outcome.missing_evidence
        assert not any(n.get("code") == "evidence_incomplete" for n in outcome.notices)


def test_hosted_chat_simulator_error_is_unmeasured_and_keeps_other_notices(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """W1.1 regression: notices attached by converse() (simulator_failed) survive chat_call_runner assembly
    alongside other notices and mark CallOutcome.unmeasured."""
    from fi.alk.harness.run.conversation import SIMULATOR_FAILED

    async def _drive(*_args: Any, **_kwargs: Any) -> Transcript:
        return Transcript(
            exchanges=[],
            ended=SIMULATOR_FAILED,
            notices=[
                {
                    "code": "simulator_failed",
                    "message": "The simulated customer's model failed (403), so this trial cannot be graded.",
                }
            ],
        )

    monkeypatch.setattr(chat, "tool_world", lambda *_args: _ToolWorld())
    monkeypatch.setattr(chat, "_drive_conversation", _drive)
    monkeypatch.setattr(
        chat,
        "browser_notices",
        lambda _rt: [{"code": "browser_unused", "message": "Browser was not used."}],
    )
    adapter = _Adapter()
    runner = chat.HostedChatCallRunner(adapter, _context(tmp_path))
    outcome = asyncio.run(
        runner.run(
            SimpleNamespace(scenario_key="one", scenario_id="scenario-1"),
            _stop_runtime(),
        )
    )
    notice_codes = [n.get("code") for n in outcome.notices]
    assert "simulator_failed" in notice_codes
    assert "browser_unused" in notice_codes
    assert outcome.unmeasured
    assert any("403" in reason for reason in outcome.unmeasured)
    transcript_doc = json.loads(adapter.uploads[0].decode("utf-8"))
    assert transcript_doc["ended"] == SIMULATOR_FAILED
    assert any(n.get("code") == "simulator_failed" for n in transcript_doc["notices"])
