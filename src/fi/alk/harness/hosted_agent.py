"""Our own agent (connector `hosted_agent`): instructions and a model, reaching a world over MCP.

It runs in the trusted chat worker, never in the sandbox's bundle processes, because it calls the
model through Agent Command Center on the platform's key. Each turn is an OpenAI-compatible tool
loop: the model answers or asks for tools, the tools run through the world's `/mcp` endpoint one
at a time (Gemini ignores `parallel_tool_calls`), and tool-call ids go back unchanged (Gemini 3
keeps its thought signature in them). The agent reports nothing about its calls: the world's
`_alk_tool_trace`, written by `WorldTools`, is the evidence.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections.abc import Callable
from contextlib import AsyncExitStack
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .bundle_v2 import _canonical_json
from .call_runner import (
    ArtifactUploader,
    CallRunnerContext,
    _clear_tool_trace_calls,
    _find_postgres_endpoint,
    _read_tool_trace,
    _upload_tool_trace,
)
from .chat_call_runner import (
    _conversation_scenario,
    _duration_ms,
    _record_text_usage,
    _scenario_document,
    _sealed_through_stop,
    _stopped_call,
    _with_scenario_edits,
)
from .chat_turns import create_chat_turn_emitter
from .contract import AgentContract
from .hosted_scheduler import CallAborted, CallCancelled, CallOutcome, Scenario, World
from .outbound import (
    ArtifactKind,
    ScenarioTurnRole,
    ScenarioTurnToolCallStatus,
    format_rfc3339_millis,
)
from .tool_trace_stream import LiveTraceEvent, TraceSource
from .process_runtime import EnvironmentRuntime
from .releases import HOSTED_AGENT as CONNECTOR
from .releases import WORLD_MCP_CAPABILITY
from .run.conversation import Transcript, converse
from .usage import simulator_funding
from .world_mcp import MCP_PATH

# Gateway names: the `vertex_ai/` prefix routes to Vertex; a bare name would go to the Gemini API.
Model = Literal["vertex_ai/gemini-3.7-flash", "vertex_ai/gemini-3.8-flash"]
MAX_TOOL_ROUNDS = 12


class AgentSpec(BaseModel):
    """What one of our agents is. Its digest is the agent's identity in a binding. A job carries
    it as its agent's config (`name`, `instructions`, `model`), which holds only scalars."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    instructions: str = Field(min_length=1)
    model: Model = "vertex_ai/gemini-3.7-flash"

    @classmethod
    def from_config(cls, config: dict[str, Any]) -> AgentSpec:
        return cls.model_validate(
            {name: config[name] for name in cls.model_fields if name in config}
        )

    def digest(self) -> str:
        return (
            "sha256:" + hashlib.sha256(_canonical_json(self.model_dump())).hexdigest()
        )


# Fixed, versioned host specification used when evaluating bare MCP servers through ALK's
# reference MCP host (`chat_call_runner.mcp_driver == "reference_host"`). Its digest is recorded
# on the call outcome so results are attributed to the server+host pair.
REFERENCE_MCP_HOST_SPEC = AgentSpec(
    name="alk-reference-mcp-host",
    instructions=(
        "You are a neutral MCP host driving an MCP server on behalf of the user. "
        "Use the server's declared tools to fulfill the user's requests accurately, "
        "passing tool outputs between steps as needed, and report the server's actual "
        "results or errors without fabricating outcomes."
    ),
)


def _text(result: Any) -> str:
    return "\n".join(
        part.text for part in result.content if getattr(part, "type", "") == "text"
    )


logger = logging.getLogger(__name__)


class McpAgent:
    """The conversation target `converse` drives: one agent, one world, one conversation."""

    key = CONNECTOR
    spent_usd = 0.0

    def __init__(
        self,
        spec: AgentSpec,
        mcp_url: str,
        client: Any,
        *,
        on_tool_call: Callable[[LiveTraceEvent], None] | None = None,
        monotonic_clock: Callable[[], float] = time.monotonic,
        tool_timeout: float | None = None,
    ) -> None:
        self._spec = spec
        self._url = mcp_url
        self._client = client
        self._on_tool_call = on_tool_call
        self._monotonic_clock = monotonic_clock
        self._tool_call_seq = 0
        self._tool_timeout = tool_timeout
        self._stack = AsyncExitStack()
        self._session: Any = None
        self._tools: list[dict[str, Any]] = []
        self._messages: list[dict[str, Any]] = [
            {"role": "system", "content": spec.instructions}
        ]
        self.tokens = 0

    async def open(self) -> None:
        from mcp import ClientSession
        from mcp.client.streamable_http import streamablehttp_client

        try:
            client_kwargs: dict[str, Any] = {}
            if self._tool_timeout is not None:
                client_kwargs["timeout"] = self._tool_timeout
            read, write, _ = await self._stack.enter_async_context(
                streamablehttp_client(self._url, **client_kwargs)
            )
            self._session = await self._stack.enter_async_context(
                ClientSession(read, write)
            )
            await self._session.initialize()
            listed = (await self._session.list_tools()).tools
        except Exception as exc:
            raise CallAborted(
                f"world_mcp_unavailable: {type(exc).__name__}", code="world_unavailable"
            ) from exc
        self._tools = [
            {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description or tool.name,
                    "parameters": tool.inputSchema,
                },
            }
            for tool in listed
        ]

    async def say(self, utterance: str) -> str:
        self._messages.append({"role": "user", "content": utterance})
        for _round in range(MAX_TOOL_ROUNDS + 1):
            response = await self._client.chat.completions.create(
                model=self._spec.model,
                messages=self._messages,
                tools=self._tools,
            )
            if response.usage is not None:
                self.tokens += (response.usage.prompt_tokens or 0) + (
                    response.usage.completion_tokens or 0
                )
            message = response.choices[0].message
            if not message.tool_calls:
                answer = (message.content or "").strip()
                self._messages.append({"role": "assistant", "content": answer})
                return answer
            self._messages.append(message.model_dump(exclude_none=True))
            for call in message.tool_calls:
                self._messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.id,
                        "content": await self._call(
                            call.function.name,
                            call.function.arguments,
                            call_id=str(getattr(call, "id", "") or ""),
                        ),
                    }
                )
        raise RuntimeError(
            f"the agent asked for tools more than {MAX_TOOL_ROUNDS} times in one turn"
        )

    def _emit_tool_event(self, event: LiveTraceEvent) -> None:
        if self._on_tool_call is None:
            return
        try:
            self._on_tool_call(event)
        except Exception as exc:  # noqa: BLE001 - best-effort telemetry, never fails MCP call
            logger.warning("mcp_tool_call_event_failed: %s", type(exc).__name__)

    async def _call(self, name: str, raw: str, *, call_id: str = "") -> str:
        self._tool_call_seq += 1
        resolved_id = call_id.strip() or f"mcp-{self._tool_call_seq}"
        participant = self._spec.name.strip() or "agent"
        try:
            arguments = json.loads(raw or "{}")
        except ValueError:
            invalid_message = "error: the arguments are not valid JSON"
            self._emit_tool_event(
                LiveTraceEvent(
                    call_id=resolved_id,
                    name=name,
                    status=ScenarioTurnToolCallStatus.ERROR,
                    latency_ms=0,
                    arguments=raw,
                    result=None,
                    error=invalid_message,
                    role=ScenarioTurnRole.AGENT,
                    participant=participant,
                    source=TraceSource.MCP,
                    explicit_id=True,
                )
            )
            return invalid_message

        started_mono = self._monotonic_clock()
        started_epoch = time.time()
        self._emit_tool_event(
            LiveTraceEvent(
                call_id=resolved_id,
                name=name,
                status=ScenarioTurnToolCallStatus.PENDING,
                latency_ms=None,
                arguments=arguments,
                result=None,
                error="",
                role=ScenarioTurnRole.AGENT,
                participant=participant,
                at=started_epoch,
                source=TraceSource.MCP,
                explicit_id=True,
            )
        )
        try:
            result = await self._session.call_tool(name, arguments)
        except Exception as exc:
            elapsed_ms = max(
                0, int(round((self._monotonic_clock() - started_mono) * 1000.0))
            )
            self._emit_tool_event(
                LiveTraceEvent(
                    call_id=resolved_id,
                    name=name,
                    status=ScenarioTurnToolCallStatus.ERROR,
                    latency_ms=elapsed_ms,
                    arguments=arguments,
                    result=None,
                    error=type(exc).__name__,
                    role=ScenarioTurnRole.AGENT,
                    participant=participant,
                    at=started_epoch,
                    ended_at=time.time(),
                    source=TraceSource.MCP,
                    explicit_id=True,
                )
            )
            raise
        elapsed_ms = max(0, int(round((self._monotonic_clock() - started_mono) * 1000.0)))
        output_text = _text(result)
        is_error = bool(result.isError)
        self._emit_tool_event(
            LiveTraceEvent(
                call_id=resolved_id,
                name=name,
                status=(
                    ScenarioTurnToolCallStatus.ERROR
                    if is_error
                    else ScenarioTurnToolCallStatus.OK
                ),
                latency_ms=elapsed_ms,
                arguments=arguments,
                result=None if is_error else output_text,
                error=output_text if is_error else "",
                role=ScenarioTurnRole.AGENT,
                participant=participant,
                at=started_epoch,
                ended_at=time.time(),
                source=TraceSource.MCP,
                explicit_id=True,
            )
        )
        return ("error: " if is_error else "") + output_text

    async def close(self) -> None:
        await self._stack.aclose()


def _client() -> Any:
    from openai import AsyncOpenAI

    from fi.agentcc import gateway

    configured = gateway()
    if configured is None:
        raise CallAborted(
            "hosted_agent_model_unavailable: AGENTCC_API_KEY is not set",
            code="hosted_agent_model_unavailable",
        )
    return AsyncOpenAI(base_url=configured.openai_base_url, api_key=configured.api_key)


class HostedAgentCallRunner:
    """Run one scenario's conversation with our agent in its leased world."""

    def __init__(self, adapter: ArtifactUploader, context: CallRunnerContext) -> None:
        self._adapter = adapter
        self._context = context
        self._spec = AgentSpec.from_config(context.job.agent.config)
        self._contract = AgentContract.model_validate_json(
            (context.bundle_dir / "contract.json").read_text(encoding="utf-8")
        )

    async def run(
        self,
        scenario: Scenario,
        runtime: EnvironmentRuntime,
        *,
        world: World | None = None,
    ) -> CallOutcome:
        del world  # The agent reaches the leased world through its MCP endpoint.
        return await _sealed_through_stop(
            self._context.stop_requested,
            lambda sealing: self._run(scenario, runtime, sealing),
        )

    async def _run(
        self, scenario: Scenario, runtime: EnvironmentRuntime, sealing: asyncio.Event
    ) -> CallOutcome:
        endpoint = runtime.endpoints.get(WORLD_MCP_CAPABILITY)
        world_db = _find_postgres_endpoint(runtime)
        is_benchmark_world = bool((runtime.metadata or {}).get("world_runtime")) or (
            "world_door" in runtime.endpoints
        )
        if endpoint is None or (world_db is None and not is_benchmark_world):
            raise CallAborted(
                "hosted_agent_world_unavailable: world_mcp or world_db endpoint is absent",
                code="world_unavailable",
            )
        source_key = (
            getattr(scenario, "source_scenario_key", None) or scenario.scenario_key
        )
        conversation_scenario = _conversation_scenario(
            _with_scenario_edits(
                _scenario_document(self._context.bundle_dir, source_key),
                getattr(self._context.job, "metadata", None),
                source_key,
            )
        )
        mcp_url = endpoint.address.rstrip("/")
        if not mcp_url.endswith(MCP_PATH):
            mcp_url = mcp_url + MCP_PATH
        funding = simulator_funding()
        if world_db is not None:
            _clear_tool_trace_calls(world_db.address)
        started = datetime.now(timezone.utc)
        transcript: Transcript | None = None
        failure: CallAborted | None = None
        turn_emitter = create_chat_turn_emitter(
            self._context,
            scenario_key=scenario.scenario_key,
            agent_name=(
                self._spec.name.strip()
                or (self._contract.agent or "").strip()
                or "agent"
            ),
        )
        agent = McpAgent(
            self._spec,
            mcp_url,
            _client(),
            on_tool_call=(
                turn_emitter.record_mcp_tool_call if turn_emitter is not None else None
            ),
            monotonic_clock=self._context.monotonic_clock,
        )
        try:
            transcript = await converse(
                agent,
                conversation_scenario,
                self._contract,
                world_root=self._context.bundle_dir,
                on_exchange=(
                    turn_emitter.on_exchange if turn_emitter is not None else None
                ),
            )
        except CallAborted as exc:
            failure = exc
            raise
        except asyncio.CancelledError as exc:
            if not self._context.stop_requested():
                raise
            # The person stopped the run: seal what the call kept below, then raise.
            failure, transcript = _stopped_call(exc)
        except Exception as exc:  # the agent's or the model's failure is the call's
            wrapped = CallAborted(
                f"hosted_agent_failed: {type(exc).__name__}: {exc}",
                code="target_agent_failed",
            )
            partial = getattr(exc, "partial_transcript", None)
            if partial is not None:
                wrapped.partial_transcript = partial  # type: ignore[attr-defined]
            failure = wrapped
            raise wrapped from exc
        finally:
            sealing.set()
            try:
                if turn_emitter is not None:
                    await turn_emitter.drain()
            finally:
                await _record_text_usage(
                    self._context.usage_reporter,
                    scenario_key=scenario.scenario_key,
                    started=started,
                    funding=funding,
                    transcript=transcript,
                    failure=failure,
                    agent_tokens=agent.tokens,
                )
        ended = datetime.now(timezone.utc)
        trace = (
            ()
            if (world_db is None and is_benchmark_world)
            else _read_tool_trace(runtime)
        )
        calls = trace or ()
        transcript.calls = list(calls)
        transcript_id = await self._adapter.upload_artifact(
            transcript.artifact(),
            kind=ArtifactKind.TRANSCRIPT,
            scenario_key=scenario.scenario_key,
        )
        await _upload_tool_trace(
            self._adapter, calls, scenario_key=scenario.scenario_key, binding=None
        )
        outcome = CallOutcome(
            calls=calls,
            turns=len(transcript.exchanges),
            started_at=format_rfc3339_millis(started),
            ended_at=format_rfc3339_millis(ended),
            duration_ms=_duration_ms(started, ended),
            transcript_artifact=transcript_id,
            messages=tuple(transcript.canonical_messages()),
            evidence_collected=trace is not None,
            # An unread or incomplete trace is a failed capture, whatever the scenario requires.
            tool_capture_failed=trace is None,
        )
        if isinstance(failure, CallCancelled):
            failure.partial = replace(outcome, stop_reason="user_canceled")
            raise failure
        return outcome
