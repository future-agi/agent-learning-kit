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
import importlib
import inspect
import json
import logging
import sys
from collections.abc import Mapping
from contextlib import AsyncExitStack
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .bundle_v2 import _canonical_json
from .call_runner import (
    ArtifactUploader,
    CallRunnerContext,
    _clean_call_execution_id,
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
from .contract import AgentContract
from .hosted_scheduler import CallAborted, CallCancelled, CallOutcome, Scenario, World
from .outbound import ArtifactKind, format_rfc3339_millis
from .process_runtime import EnvironmentRuntime
from .releases import HOSTED_AGENT as CONNECTOR
from .releases import WORLD_MCP_CAPABILITY
from .run.conversation import Transcript, converse
from .usage import simulator_funding
from .world_door import CALL_EXECUTION_ID_HEADER
from .world_mcp import MCP_PATH

logger = logging.getLogger(__name__)

# Gateway names: the `vertex_ai/` prefix routes to Vertex; a bare name would go to the Gemini API.
Model = Literal["vertex_ai/gemini-3.7-flash", "vertex_ai/gemini-3.8-flash"]
MAX_TOOL_ROUNDS = 12
# Matches mcp's default 300s SSE stream read timeout so short tool timeouts do not drop idle streams.
_MCP_MIN_SSE_READ_TIMEOUT_SECONDS = 300.0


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


def _streamable_http_client() -> Any:
    """Resolve the Streamable HTTP client across mcp 1.x and 2.x."""
    from mcp.client import streamable_http

    for name in ("streamable_http_client", "streamablehttp_client"):
        client = getattr(streamable_http, name, None)
        if client is not None:
            return client
    raise ImportError(
        "mcp.client.streamable_http exposes neither streamable_http_client nor streamablehttp_client"
    )


def _tool_schema(tool: Any) -> Any:
    schema = getattr(tool, "input_schema", None)
    if schema is not None:
        return schema
    return tool.inputSchema


def _result_is_error(result: Any) -> bool:
    is_error = getattr(result, "is_error", None)
    if is_error is not None:
        return bool(is_error)
    return bool(getattr(result, "isError", False))


def _mcp_http_client(streamable_client: Any, timeout: float | None = None, headers: dict[str, str] | None = None) -> Any:
    """Build an async HTTP client matching the installed mcp transport's HTTP library."""
    streamable_mods = [
        mod
        for mod in (
            sys.modules.get("mcp.client.streamable_http"),
            inspect.getmodule(streamable_client),
        )
        if mod is not None
    ]
    factory = next(
        (
            candidate
            for mod in streamable_mods
            if callable(candidate := getattr(mod, "create_mcp_http_client", None))
        ),
        None,
    )
    if factory is None:
        try:
            from mcp.shared._httpx_utils import create_mcp_http_client as factory
        except ImportError:
            factory = None

    search_mods = [
        mod
        for mod in (
            *streamable_mods,
            sys.modules.get("mcp.shared._httpx_utils"),
            inspect.getmodule(factory) if callable(factory) else None,
        )
        if mod is not None
    ]
    http_mod = next(
        (
            candidate
            for mod in search_mods
            for attr in ("httpx2", "httpx")
            if (candidate := getattr(mod, attr, None)) is not None
        ),
        None,
    )
    timeout_cls = next(
        (
            candidate
            for mod in (http_mod, *search_mods)
            if mod is not None and callable(candidate := getattr(mod, "Timeout", None))
        ),
        None,
    )
    client_opts: dict[str, Any] = {}
    if timeout is not None:
        read_timeout = max(timeout, _MCP_MIN_SSE_READ_TIMEOUT_SECONDS)
        client_opts["timeout"] = (
            timeout_cls(timeout, read=read_timeout)
            if timeout_cls is not None
            else timeout
        )
    if headers:
        client_opts["headers"] = headers
    if callable(factory):
        return factory(**client_opts)

    client_cls = next(
        (
            candidate
            for mod in (http_mod, *search_mods)
            if mod is not None
            and callable(candidate := getattr(mod, "AsyncClient", None))
        ),
        None,
    )
    if client_cls is not None:
        return client_cls(follow_redirects=True, **client_opts)

    for pkg in ("httpx", "httpx2"):
        try:
            mod = importlib.import_module(pkg)
        except ImportError:
            continue
        fallback_opts: dict[str, Any] = {"follow_redirects": True}
        if timeout is not None:
            fallback_opts["timeout"] = mod.Timeout(timeout, read=max(timeout, _MCP_MIN_SSE_READ_TIMEOUT_SECONDS))
        if headers:
            fallback_opts["headers"] = headers
        return mod.AsyncClient(**fallback_opts)

    raise ImportError(
        "could not construct an async HTTP client for MCP streamable HTTP tool_timeout"
    )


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
        tool_timeout: float | None = None,
        call_execution_id: str | None = None,
    ) -> None:
        self._spec = spec
        self._url = mcp_url
        self._client = client
        self._tool_timeout = tool_timeout
        self._call_execution_id = _clean_call_execution_id(call_execution_id)
        self._stack = AsyncExitStack()
        self._session: Any = None
        self._tools: list[dict[str, Any]] = []
        self._messages: list[dict[str, Any]] = [
            {"role": "system", "content": spec.instructions}
        ]
        self.tokens = 0

    async def open(self) -> None:
        from mcp import ClientSession

        streamable_client = _streamable_http_client()
        try:
            client_kwargs: dict[str, Any] = {}
            params = inspect.signature(streamable_client).parameters
            has_var_kw = any(
                param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values()
            )
            extra_headers = (
                {CALL_EXECUTION_ID_HEADER: self._call_execution_id}
                if self._call_execution_id
                else None
            )
            need_http_client = False
            if self._tool_timeout is not None:
                if "timeout" in params or has_var_kw:
                    client_kwargs["timeout"] = self._tool_timeout
                elif "http_client" in params:
                    need_http_client = True
                else:
                    raise TypeError(
                        "streamable HTTP client accepts neither timeout nor http_client"
                    )
            if extra_headers:
                if ("headers" in params or has_var_kw) and not need_http_client:
                    client_kwargs["headers"] = extra_headers
                elif "http_client" in params:
                    need_http_client = True
            if need_http_client:
                http_client = await self._stack.enter_async_context(
                    _mcp_http_client(
                        streamable_client,
                        self._tool_timeout,
                        headers=extra_headers,
                    )
                )
                client_kwargs["http_client"] = http_client
            streams = await self._stack.enter_async_context(
                streamable_client(self._url, **client_kwargs)
            )
            if not isinstance(streams, tuple) or len(streams) not in (2, 3):
                raise TypeError(
                    f"expected 2- or 3-tuple from streamable HTTP client, got {type(streams).__name__}"
                )
            read, write = streams[0], streams[1]
            self._session = await self._stack.enter_async_context(
                ClientSession(read, write)
            )
            await self._session.initialize()
            listed = (await self._session.list_tools()).tools
        except Exception as exc:
            await self._stack.aclose()
            raise CallAborted(
                f"world_mcp_unavailable: {type(exc).__name__}", code="world_unavailable"
            ) from exc
        except BaseException:
            await self._stack.aclose()
            raise
        try:
            self._tools = [
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description or tool.name,
                        "parameters": _tool_schema(tool),
                    },
                }
                for tool in listed
            ]
        except BaseException:
            await self._stack.aclose()
            raise

    async def say(self, utterance: str) -> str:
        self._messages.append({"role": "user", "content": utterance})
        for _round in range(MAX_TOOL_ROUNDS + 1):
            create_kwargs: dict[str, Any] = {
                "model": self._spec.model,
                "messages": self._messages,
            }
            if self._tools:
                create_kwargs["tools"] = self._tools
            response = await self._client.chat.completions.create(**create_kwargs)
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
                            call.function.name, call.function.arguments
                        ),
                    }
                )
        raise RuntimeError(
            f"the agent asked for tools more than {MAX_TOOL_ROUNDS} times in one turn"
        )

    async def _call(self, name: str, raw: str) -> str:
        try:
            arguments = json.loads(raw or "{}")
        except ValueError:
            return "error: the arguments are not valid JSON"
        try:
            result = await self._session.call_tool(name, arguments)
        except CallAborted:
            raise
        except Exception as exc:  # noqa: BLE001 - world MCP transport failure is platform infra
            raise CallAborted(
                f"world_mcp_call_failed: {type(exc).__name__}: {exc}",
                code="call_failed",
            ) from exc
        return ("error: " if _result_is_error(result) else "") + _text(result)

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
        document = _with_scenario_edits(
            _scenario_document(self._context.bundle_dir, source_key),
            getattr(self._context.job, "metadata", None),
            source_key,
            scenario.scenario_key,
        )
        raw_instruction = document.get("instruction")
        if is_benchmark_world and not (
            isinstance(raw_instruction, str) and raw_instruction.strip()
        ):
            bench_obs = (runtime.metadata or {}).get("benchmark_observation")
            obs_prompt = ""
            if isinstance(bench_obs, Mapping):
                for key in ("prompt", "instruction"):
                    candidate = bench_obs.get(key)
                    if isinstance(candidate, str) and candidate.strip():
                        obs_prompt = candidate.strip()
                        break
            fallback_instruction = ""
            for key in ("prompt", "user_instruction"):
                candidate = document.get(key)
                if isinstance(candidate, str) and candidate.strip():
                    fallback_instruction = candidate.strip()
                    break
            fallback_instruction = fallback_instruction or obs_prompt
            if fallback_instruction:
                document = {**document, "instruction": fallback_instruction}
        conversation_scenario = _conversation_scenario(document)
        mcp_url = endpoint.address.rstrip("/")
        if not mcp_url.endswith(MCP_PATH):
            mcp_url = mcp_url + MCP_PATH
        call_execution_id = _clean_call_execution_id(
            getattr(scenario, "call_execution_id", None)
        )
        agent = McpAgent(
            self._spec, mcp_url, _client(), call_execution_id=call_execution_id
        )
        funding = simulator_funding()
        if world_db is not None:
            if call_execution_id:
                _clear_tool_trace_calls(
                    world_db.address, call_execution_id=call_execution_id
                )
            else:
                _clear_tool_trace_calls(world_db.address)
        started = datetime.now(timezone.utc)
        transcript: Transcript | None = None
        failure: CallAborted | None = None
        runtime_meta = runtime.metadata or {}
        bench_world_runtime = str(runtime_meta.get("world_runtime") or "")
        bench_obs = runtime_meta.get("benchmark_observation")
        direct_benchmark_runtimes = {
            "verifiable_reasoning_world",
            "function_calling_world",
            "env_package_world",
        }
        is_direct_benchmark = (
            is_benchmark_world
            and bench_world_runtime in direct_benchmark_runtimes
            and not (
                isinstance(bench_obs, Mapping)
                and str(bench_obs.get("mode") or "") == "multi_turn"
            )
        )
        try:
            if is_direct_benchmark:
                import time

                from .run.conversation import Exchange

                direct_prompt = conversation_scenario.instruction
                await agent.open()
                try:
                    t_user = time.time()
                    reply_text = await agent.say(direct_prompt)
                    t_agent = time.time()
                finally:
                    await agent.close()
                transcript = Transcript(
                    exchanges=[
                        Exchange(speaker="user", text=direct_prompt, at=t_user),
                        Exchange(
                            speaker="agent",
                            text=str(reply_text or ""),
                            at=t_agent,
                        ),
                    ],
                    ended="benchmark_single_turn",
                )
            else:
                transcript = await converse(
                    agent,
                    conversation_scenario,
                    self._contract,
                    world_root=self._context.bundle_dir,
                )
        except CallAborted as exc:
            # The call started: seal what it kept below, then raise.
            failure = exc
            transcript = getattr(exc, "partial_transcript", None) or Transcript()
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
            wrapped.__cause__ = exc
            partial = getattr(exc, "partial_transcript", None)
            if partial is not None:
                wrapped.partial_transcript = partial  # type: ignore[attr-defined]
            failure = wrapped
            transcript = partial or Transcript()
        finally:
            sealing.set()
            await _record_text_usage(
                self._context.usage_reporter,
                scenario_key=scenario.scenario_key,
                started=started,
                funding=funding,
                transcript=transcript,
                failure=failure,
                agent_tokens=agent.tokens,
            )
        if failure is not None and failure.code == "world_unavailable":
            # The world never opened, so there is no call: no transcript or trace to save.
            raise failure
        ended = datetime.now(timezone.utc)
        trace = (
            ()
            if (world_db is None and is_benchmark_world)
            else (
                _read_tool_trace(runtime, call_execution_id=call_execution_id)
                if call_execution_id
                else _read_tool_trace(runtime)
            )
        )
        calls = trace or ()
        transcript.calls = list(calls)
        transcript_id: str | None = None
        try:
            transcript_id = await self._adapter.upload_artifact(
                transcript.artifact(),
                kind=ArtifactKind.TRANSCRIPT,
                scenario_key=scenario.scenario_key,
            )
            await _upload_tool_trace(
                self._adapter,
                calls,
                scenario_key=scenario.scenario_key,
                binding=None,
                **({"call_execution_id": call_execution_id} if call_execution_id else {}),
            )
        except Exception:  # noqa: BLE001 - never mask the original call failure
            if failure is None:
                raise
            logger.warning(
                "hosted agent failure artifact upload failed; keeping original failure",
                exc_info=True,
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
        if failure is not None:
            if (
                failure.partial is None
                and failure.code != "world_unavailable"
                and (transcript.exchanges or agent.tokens > 0)
            ):
                failure.partial = outcome
            raise failure
        return outcome
