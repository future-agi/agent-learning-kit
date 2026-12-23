"""Shared harness-driven surface loop for model-only (`hosted_agent`) and remote (`cua_endpoint`) CUA agents.

Runs in-process inside the scheduler because `BrowserSession` owns Chromium over a private
`--remote-debugging-pipe` (`CdpPipeTransport`), which cannot be passed across the isolated
`chat_worker` subprocess boundary. Mediums (b) `EndpointSurfacePolicy` and (c) `ModelSurfacePolicy`
differ only in their `SurfacePolicy` implementation; both observe and act through the canonical
`SurfaceExecutor` in `world_door.py` and emit the same `CallOutcome`, visual artifacts, RLDS
trajectory, and grading evidence as medium (a).
"""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import logging
import re
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from . import world_snapshot
from .call_runner import (
    ArtifactUploader,
    CallRunnerContext,
    _clean_call_execution_id,
    _clear_tool_trace_calls,
    _find_postgres_endpoint,
    _read_tool_trace,
    _upload_tool_trace,
)
from .chat_call_runner import _duration_ms
from .cua_rl_lane import _snapshot_from_state
from .episode_driver import PublicTool
from .hosted_agent import (
    AgentSpec,
    _client,
    _conversation_scenario,
    _record_text_usage,
    _scenario_document,
    _sealed_through_stop,
    _stopped_call,
    _with_scenario_edits,
)
from .hosted_scheduler import CallAborted, CallCancelled, CallOutcome, Scenario, World
from .job import CUA_ENDPOINT
from .outbound import ArtifactKind, format_rfc3339_millis
from .process_runtime import EnvironmentRuntime
from .releases import HOSTED_AGENT
from .run.conversation import Exchange, Transcript
from .usage import simulator_funding
from .world.runtime import Call
from .world_door import BROWSER_CUA_TOOLS, DESKTOP_CUA_TOOLS, SurfaceExecutor

logger = logging.getLogger(__name__)

CUA_TURN_PROTOCOL = "alk.cua-turn.v1"
MAX_ACTIONS_PER_TURN = 10
MAX_RESPONSE_BYTES = 2 * 1024 * 1024  # 2 MiB streaming cap
MAX_MESSAGE_CHARS = 4000
DEFAULT_TURN_TIMEOUT_SECONDS = 60.0
DEFAULT_MAX_STEPS = 50
DEFAULT_DEADLINE_SECONDS = 300.0
MAX_HISTORY_SCREENSHOTS = 3
CUA_ENDPOINT_TOKEN_SECRET = "CUA_ENDPOINT_TOKEN"


@dataclass(frozen=True)
class PolicyTurn:
    """One decision returned by a `SurfacePolicy`."""

    actions: list[tuple[str, dict[str, Any]]]
    done: bool
    message: str = ""
    tokens: int = 0


class SurfacePolicy(Protocol):
    """Pluggable policy driving a browser or desktop surface one turn at a time."""

    async def act(
        self,
        observation: dict[str, Any],
        *,
        task: dict[str, Any],
        tools: Sequence[PublicTool],
    ) -> PolicyTurn: ...

    async def close(self) -> None: ...


@dataclass(frozen=True)
class SurfaceEpisodeResult:
    """Outcome of running one harness-driven surface episode."""

    status: str  # "completed" | "step_budget_exhausted" | "turn_budget_exhausted" | "deadline_exceeded" | "observe_timeout"
    steps: int
    turns: int
    tokens: int
    messages: list[dict[str, Any]]
    actions: list[dict[str, Any]]
    calls: list[Call]


async def run_surface_episode(
    policy: SurfacePolicy,
    executor: SurfaceExecutor,
    *,
    task: dict[str, Any],
    tools: Sequence[PublicTool],
    max_steps: int = DEFAULT_MAX_STEPS,
    max_turns: int | None = None,
    deadline_s: float = DEFAULT_DEADLINE_SECONDS,
    observe_timeout_s: float | None = None,
) -> SurfaceEpisodeResult:
    """Run one observe -> decide -> act loop against `SurfaceExecutor`.

    Action execution failures are fed back to the next observation as ``last_results[i]["error"]``
    rather than aborting the call. Policy transport/protocol violations raise typed `CallAborted`.
    """
    allowed_tools = {tool.name for tool in tools}
    last_results: list[dict[str, Any]] = []
    messages: list[dict[str, Any]] = []
    instruction = str(task.get("instruction") or "").strip()
    if instruction:
        messages.append({"role": "user", "content": instruction})
    actions_log: list[dict[str, Any]] = []
    calls: list[Call] = []
    total_tokens = 0
    steps_taken = 0
    turns_taken = 0
    deadline = time.monotonic() + float(deadline_s)
    status = "step_budget_exhausted"

    def _attach_spent(exc: CallAborted) -> CallAborted:
        exc.spent_tokens = max(  # type: ignore[attr-defined]
            total_tokens,
            int(getattr(policy, "tokens", 0) or 0),
            int(getattr(exc, "spent_tokens", 0) or 0),
        )
        # What the call did before it failed, so the runner can still report the call.
        if getattr(exc, "partial_episode", None) is None:
            exc.partial_episode = SurfaceEpisodeResult(  # type: ignore[attr-defined]
                status="aborted",
                steps=steps_taken,
                turns=turns_taken,
                tokens=exc.spent_tokens,  # type: ignore[attr-defined]
                messages=list(messages),
                actions=list(actions_log),
                calls=list(calls),
            )
        return exc

    try:
        while steps_taken < max_steps:
            if max_turns is not None and turns_taken >= max_turns:
                status = "turn_budget_exhausted"
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                status = "deadline_exceeded"
                break

            observe_budget = (
                min(remaining, float(observe_timeout_s))
                if observe_timeout_s is not None
                else remaining
            )
            try:
                obs = await asyncio.wait_for(
                    asyncio.to_thread(executor.observe),
                    timeout=observe_budget,
                )
            except (TimeoutError, asyncio.TimeoutError):
                status = (
                    "observe_timeout"
                    if turns_taken == 0 or observe_budget < remaining
                    else "deadline_exceeded"
                )
                break
            except CallAborted:
                raise
            except Exception as exc:  # noqa: BLE001 - sandbox observe failure is platform infra
                raise _attach_spent(
                    CallAborted(
                        f"surface_observe_failed: {type(exc).__name__}: {exc}",
                        code="call_failed",
                    )
                ) from exc

            turn_obs = {
                **dict(obs),
                "step": steps_taken,
                "last_results": list(last_results),
            }

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                status = "observe_timeout" if turns_taken == 0 else "deadline_exceeded"
                break

            try:
                turn = await asyncio.wait_for(
                    policy.act(turn_obs, task=task, tools=tools),
                    timeout=remaining,
                )
            except (TimeoutError, asyncio.TimeoutError):
                status = "deadline_exceeded"
                break
            except CallAborted as exc:
                raise _attach_spent(exc) from exc
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                raise _attach_spent(
                    CallAborted(
                        f"surface_policy_failed: {type(exc).__name__}: {exc}",
                        code="target_agent_failed",
                    )
                ) from exc

            turns_taken += 1
            total_tokens += max(0, int(getattr(turn, "tokens", 0) or 0))

            if len(turn.actions) > MAX_ACTIONS_PER_TURN:
                raise _attach_spent(
                    CallAborted(
                        f"policy returned {len(turn.actions)} actions (max {MAX_ACTIONS_PER_TURN})",
                        code="policy_protocol_error",
                    )
                )

            for tool_name, tool_args in turn.actions:
                if tool_name not in allowed_tools:
                    raise _attach_spent(
                        CallAborted(
                            f"policy requested disallowed tool {tool_name!r}",
                            code="policy_protocol_error",
                        )
                    )
                if not isinstance(tool_args, Mapping):
                    raise _attach_spent(
                        CallAborted(
                            f"policy arguments for {tool_name!r} must be an object",
                            code="policy_protocol_error",
                        )
                    )

            if turn.message:
                messages.append({"role": "assistant", "content": str(turn.message)})

            turn_results: list[dict[str, Any]] = []
            budget_hit = False
            for tool_name, tool_args in turn.actions:
                if steps_taken >= max_steps:
                    status = "step_budget_exhausted"
                    budget_hit = True
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    status = "deadline_exceeded"
                    budget_hit = True
                    break
                args_dict = dict(tool_args)
                at = time.time()
                try:
                    result = await asyncio.wait_for(
                        asyncio.to_thread(
                            executor.run_agent_action, tool_name, args_dict
                        ),
                        timeout=remaining,
                    )
                    entry_res: dict[str, Any] = {"ok": True}
                    calls.append(
                        Call(
                            name=tool_name,
                            arguments=args_dict,
                            result=result,
                            ok=True,
                            error="",
                            at=at,
                        )
                    )
                    actions_log.append(
                        {
                            "step": steps_taken + 1,
                            "tool": tool_name,
                            "arguments": args_dict,
                            "ok": True,
                            "result": result,
                        }
                    )
                except (TimeoutError, asyncio.TimeoutError):
                    status = "deadline_exceeded"
                    budget_hit = True
                    break
                except Exception as exc:  # noqa: BLE001 - fed back via last_results[i].error
                    err_msg = f"{type(exc).__name__}: {exc}"
                    entry_res = {"ok": False, "error": err_msg}
                    calls.append(
                        Call(
                            name=tool_name,
                            arguments=args_dict,
                            result=None,
                            ok=False,
                            error=err_msg,
                            at=at,
                        )
                    )
                    actions_log.append(
                        {
                            "step": steps_taken + 1,
                            "tool": tool_name,
                            "arguments": args_dict,
                            "ok": False,
                            "error": err_msg,
                        }
                    )
                turn_results.append(entry_res)
                steps_taken += 1

            last_results = turn_results
            if budget_hit:
                break
            if turn.done:
                status = "completed"
                break
            if max_turns is not None and turns_taken >= max_turns:
                status = "turn_budget_exhausted"
                break
    finally:
        await policy.close()

    total_tokens = max(total_tokens, int(getattr(policy, "tokens", 0) or 0))
    return SurfaceEpisodeResult(
        status=status,
        steps=steps_taken,
        turns=turns_taken,
        tokens=total_tokens,
        messages=messages,
        actions=actions_log,
        calls=calls,
    )


# --- Medium (c): Model-only vision/function-tool policy -----------------------------------------


def _public_tools_to_openai_functions(
    tools: Sequence[PublicTool],
) -> list[dict[str, Any]]:
    """Convert `PublicTool` specs into OpenAI function tool definitions (same shape as `McpAgent.open`)."""
    return [
        {
            "type": "function",
            "function": {
                "name": tool.name,
                "description": tool.description or tool.name,
                "parameters": dict(tool.input_schema),
            },
        }
        for tool in tools
    ]


def _extract_reference_plan(solution: Sequence[Any] | None) -> list[dict[str, Any]]:
    """Extract safe `[tool, arguments]` pairs from a scenario solution, NEVER leaking `environment_arguments`."""
    plan: list[dict[str, Any]] = []
    for step in solution or ():
        if isinstance(step, Mapping):
            tool = str(step.get("tool") or "").strip()
            arguments = (
                dict(step.get("arguments") or {})
                if isinstance(step.get("arguments"), Mapping)
                else {}
            )
        else:
            tool = str(getattr(step, "tool", "") or "").strip()
            raw_args = getattr(step, "arguments", None)
            arguments = dict(raw_args) if isinstance(raw_args, Mapping) else {}
        if tool:
            plan.append({"tool": tool, "arguments": arguments})
    return plan


class ModelSurfacePolicy:
    """Medium (c): drives a browser/desktop surface through a vision model and OpenAI function tools.

    Reuses `hosted_agent._client()` and `AgentSpec`. Keeps at most `MAX_HISTORY_SCREENSHOTS` (3)
    screenshot images in conversation history so token usage stays bounded across long episodes.
    When `reference_plan` is supplied (privileged `reference_solver` runs only), appends the
    backend-effect plan without ever exposing `environment_arguments`.
    """

    def __init__(
        self,
        spec: AgentSpec,
        client: Any = None,
        *,
        reference_plan: Sequence[Mapping[str, Any]] | None = None,
        max_history_screenshots: int = MAX_HISTORY_SCREENSHOTS,
        timeout_seconds: float = DEFAULT_TURN_TIMEOUT_SECONDS,
    ) -> None:
        self._spec = spec
        self._owns_client = client is None
        self._client = client
        self._reference_plan = (
            _extract_reference_plan(reference_plan) if reference_plan else None
        )
        self._max_history_screenshots = max(1, int(max_history_screenshots))
        self._timeout_seconds = float(timeout_seconds)
        self._messages: list[dict[str, Any]] = []
        self._pinned_images: set[tuple[int, int]] = set()
        self._pending_tool_call_ids: list[str] = []
        self._initialized = False
        self.tokens = 0

    def _build_system_prompt(self, task: Mapping[str, Any]) -> str:
        parts = [self._spec.instructions.strip()]
        instruction = str(task.get("instruction") or "").strip()
        if instruction:
            parts.append(f"Task: {instruction}")
        start_url = str(task.get("start_url") or "").strip()
        if start_url:
            parts.append(f"Start URL: {start_url}")
        surface = str(task.get("surface") or "").strip()
        if surface:
            parts.append(f"Surface: {surface}")
        if self._reference_plan:
            parts.append(
                "Reference plan (backend effects to achieve through the UI): "
                + json.dumps(self._reference_plan, sort_keys=True)
            )
        return "\n\n".join(p for p in parts if p)

    def _trim_screenshot_history(self) -> None:
        """Retain only the most recent `self._max_history_screenshots` non-pinned image parts."""
        image_positions: list[tuple[int, int]] = []
        for msg_idx, msg in enumerate(self._messages):
            content = msg.get("content")
            if isinstance(content, list):
                for part_idx, part in enumerate(content):
                    if (
                        isinstance(part, Mapping)
                        and part.get("type") == "image_url"
                        and (msg_idx, part_idx) not in self._pinned_images
                    ):
                        image_positions.append((msg_idx, part_idx))
        excess = len(image_positions) - self._max_history_screenshots
        if excess <= 0:
            return
        for msg_idx, part_idx in image_positions[:excess]:
            content = self._messages[msg_idx]["content"]
            if isinstance(content, list):
                content[part_idx] = {"type": "text", "text": "[screenshot omitted]"}

    async def act(
        self,
        observation: dict[str, Any],
        *,
        task: dict[str, Any],
        tools: Sequence[PublicTool],
    ) -> PolicyTurn:
        first_turn = not self._initialized
        if first_turn:
            self._messages.append(
                {"role": "system", "content": self._build_system_prompt(task)}
            )
            self._initialized = True

        # Pair previous tool calls with their execution results before sending the next observation.
        if self._pending_tool_call_ids:
            last_results = list(observation.get("last_results") or [])
            for idx, call_id in enumerate(self._pending_tool_call_ids):
                res = last_results[idx] if idx < len(last_results) else {"ok": True}
                self._messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": json.dumps(res, default=str),
                    }
                )
            self._pending_tool_call_ids = []

        screenshot_only = (
            str(task.get("observation") or "full").strip().lower() == "screenshot"
        )
        url = str(observation.get("url") or "")
        viewport = observation.get("viewport") or {}
        a11y_tree = [] if screenshot_only else (observation.get("a11y_tree") or [])
        summary_lines = [
            f"Step: {observation.get('step', 0)}",
            f"Viewport: {viewport.get('width', '?')}x{viewport.get('height', '?')}",
        ]
        if not screenshot_only:
            summary_lines.insert(1, f"URL: {url or '(none)'}")
        if a11y_tree:
            summary_lines.append(
                "Accessibility tree: " + json.dumps(a11y_tree[:100], default=str)[:4000]
            )
        content_parts: list[dict[str, Any]] = [
            {"type": "text", "text": "\n".join(summary_lines)}
        ]
        pinned_local_indices: list[int] = []
        if first_turn:
            ref_b64 = task.get("reference_png_b64")
            if not ref_b64 and isinstance(task.get("reference_png"), (bytes, bytearray)):
                ref_b64 = base64.b64encode(bytes(task["reference_png"])).decode("ascii")
            if isinstance(ref_b64, str) and ref_b64:
                pinned_local_indices.append(len(content_parts))
                content_parts.append(
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/png;base64,{ref_b64}"},
                    }
                )
        png = observation.get("screenshot_png")
        if isinstance(png, (bytes, bytearray)) and png:
            b64 = base64.b64encode(bytes(png)).decode("ascii")
            content_parts.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/png;base64,{b64}"},
                }
            )
        msg_idx = len(self._messages)
        for part_idx in pinned_local_indices:
            self._pinned_images.add((msg_idx, part_idx))
        self._messages.append({"role": "user", "content": content_parts})
        self._trim_screenshot_history()

        client = self._client if self._client is not None else _client()
        self._client = client
        openai_tools = _public_tools_to_openai_functions(tools)
        try:
            response = await asyncio.wait_for(
                client.chat.completions.create(
                    model=self._spec.model,
                    messages=self._messages,
                    tools=openai_tools,
                ),
                timeout=self._timeout_seconds,
            )
        except (TimeoutError, asyncio.TimeoutError) as exc:
            raise CallAborted(
                f"model_surface_policy turn timed out after {self._timeout_seconds}s",
                code="target_timeout",
            ) from exc
        turn_tokens = 0
        usage = getattr(response, "usage", None)
        if usage is not None:
            turn_tokens = int(getattr(usage, "prompt_tokens", 0) or 0) + int(
                getattr(usage, "completion_tokens", 0) or 0
            )
            self.tokens += turn_tokens

        message = response.choices[0].message
        tool_calls = getattr(message, "tool_calls", None) or []
        text = (getattr(message, "content", None) or "").strip()
        if not tool_calls:
            self._messages.append({"role": "assistant", "content": text})
            return PolicyTurn(actions=[], done=True, message=text, tokens=turn_tokens)

        parsed_actions: list[tuple[str, dict[str, Any]]] = []
        serialized_tool_calls: list[dict[str, Any]] = []
        pending_ids: list[str] = []
        for idx, call in enumerate(tool_calls):
            call_id = str(getattr(call, "id", None) or f"call_{idx}")
            fn = getattr(call, "function", None)
            name = str(getattr(fn, "name", "") or "")
            raw_args = getattr(fn, "arguments", "") or "{}"
            try:
                args = (
                    json.loads(raw_args)
                    if isinstance(raw_args, str)
                    else dict(raw_args)
                )
            except (ValueError, TypeError) as exc:
                raise CallAborted(
                    f"model returned non-JSON tool arguments for {name!r}: {exc}",
                    code="policy_protocol_error",
                ) from exc
            if not isinstance(args, dict):
                raise CallAborted(
                    f"model tool arguments for {name!r} must be a JSON object",
                    code="policy_protocol_error",
                )
            parsed_actions.append((name, args))
            pending_ids.append(call_id)
            serialized_tool_calls.append(
                {
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": name,
                        "arguments": raw_args
                        if isinstance(raw_args, str)
                        else json.dumps(args),
                    },
                }
            )

        if hasattr(message, "model_dump"):
            self._messages.append(message.model_dump(exclude_none=True))
        else:
            self._messages.append(
                {
                    "role": "assistant",
                    "content": text or None,
                    "tool_calls": serialized_tool_calls,
                }
            )
        self._pending_tool_call_ids = pending_ids
        return PolicyTurn(
            actions=parsed_actions,
            done=False,
            message=text,
            tokens=turn_tokens,
        )

    async def close(self) -> None:
        if self._owns_client and self._client is not None:
            close_fn = getattr(self._client, "close", None)
            if callable(close_fn):
                res = close_fn()
                if hasattr(res, "__await__"):
                    await res
            self._client = None


# --- Medium (b): Remote HTTPS endpoint policy (`alk.cua-turn.v1`) -------------------------------

_INTERNAL_HOST_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".localdomain",
    ".home.arpa",
)
_DNS_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$", re.ASCII)
_NUMERIC_LABEL_RE = re.compile(r"^(?:[0-9]+|0x[0-9a-f]*)$", re.IGNORECASE | re.ASCII)


def _format_validation_error(exc: ValidationError) -> str:
    """Summarize a Pydantic ``ValidationError`` without ever echoing raw ``input_value``."""
    parts = [
        f"{'.'.join(str(p) for p in err.get('loc', ()))}: {err.get('msg', 'invalid')}"
        for err in exc.errors(include_input=False, include_url=False)[:5]
    ]
    return "; ".join(parts) or "schema validation failed"


def _validate_endpoint_url(endpoint: str) -> str:
    """Validate that ``endpoint`` is an absolute ``https://`` URL targeting a public DNS hostname."""
    cleaned = str(endpoint or "").strip()
    if not cleaned or any(ord(ch) < 32 or ch.isspace() for ch in cleaned):
        raise CallAborted(
            "cua_endpoint_invalid_url: endpoint URL is empty or contains invalid characters",
            code="target_protocol_error",
        )
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise CallAborted(
            "cua_endpoint_invalid_url: endpoint must be an absolute https:// URL",
            code="target_protocol_error",
        )
    if parsed.username is not None or parsed.password is not None:
        raise CallAborted(
            "cua_endpoint_invalid_url: endpoint URL must not embed credentials",
            code="target_protocol_error",
        )
    host = parsed.hostname.strip().lower().rstrip(".")
    if not host or "." not in host:
        raise CallAborted(
            "cua_endpoint_invalid_url: endpoint host must be a public domain name",
            code="target_protocol_error",
        )
    if host == "localhost" or any(
        host.endswith(sfx) for sfx in _INTERNAL_HOST_SUFFIXES
    ):
        raise CallAborted(
            "cua_endpoint_invalid_url: endpoint host must not be a local or internal domain",
            code="target_protocol_error",
        )
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise CallAborted(
            "cua_endpoint_invalid_url: endpoint host must not be an IP literal",
            code="target_protocol_error",
        )
    labels = host.split(".")
    if _NUMERIC_LABEL_RE.fullmatch(labels[-1]) or not all(
        _DNS_LABEL_RE.fullmatch(label) is not None for label in labels
    ):
        raise CallAborted(
            "cua_endpoint_invalid_url: endpoint host is not a valid public DNS name",
            code="target_protocol_error",
        )
    return cleaned


class _TurnAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool: str = Field(min_length=1)
    arguments: dict[str, Any] = Field(default_factory=dict)


class TurnResponse(BaseModel):
    """Strict wire response schema for `alk.cua-turn.v1`."""

    model_config = ConfigDict(extra="forbid")

    actions: list[_TurnAction] = Field(
        default_factory=list, max_length=MAX_ACTIONS_PER_TURN
    )
    done: bool
    message: str = Field(default="", max_length=MAX_MESSAGE_CHARS)


class EndpointSurfacePolicy:
    """Medium (b): outbound HTTPS turn protocol (`alk.cua-turn.v1`).

    Nothing in the sandbox is exposed inbound. Each turn POSTs an observation (base64 PNG,
    URL, accessibility tree, viewport, last action results, tool specs) to the customer's
    HTTPS endpoint and validates up to 10 typed actions under a streaming 2 MiB response cap
    and 60 s wall-clock per-turn timeout.
    """

    def __init__(
        self,
        endpoint: str,
        *,
        token: str | None = None,
        episode_id: str | None = None,
        timeout_seconds: float = DEFAULT_TURN_TIMEOUT_SECONDS,
        max_response_bytes: int = MAX_RESPONSE_BYTES,
        client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._endpoint = _validate_endpoint_url(endpoint)
        self._token = str(token).strip() if token else None
        self._episode_id = episode_id or f"ep-{uuid.uuid4().hex}"
        self._timeout_seconds = float(timeout_seconds)
        self._max_response_bytes = int(max_response_bytes)
        self._owns_client = client is None
        self._client = (
            client
            if client is not None
            else httpx.AsyncClient(
                timeout=httpx.Timeout(self._timeout_seconds),
                transport=transport,
            )
        )

    async def act(
        self,
        observation: dict[str, Any],
        *,
        task: dict[str, Any],
        tools: Sequence[PublicTool],
    ) -> PolicyTurn:
        png = observation.get("screenshot_png")
        png_b64 = (
            base64.b64encode(bytes(png)).decode("ascii")
            if isinstance(png, (bytes, bytearray)) and png
            else ""
        )
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "X-FI-Episode-Id": self._episode_id,
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"

        step_num = int(observation.get("step", 0))
        screenshot_only = (
            str(task.get("observation") or "full").strip().lower() == "screenshot"
        )
        task_payload: dict[str, Any] = {
            "instruction": str(task.get("instruction") or ""),
            "start_url": task.get("start_url"),
            "surface": str(task.get("surface") or "browser"),
        }
        if step_num == 0:
            ref_b64 = task.get("reference_png_b64")
            if not ref_b64 and isinstance(task.get("reference_png"), (bytes, bytearray)):
                ref_b64 = base64.b64encode(bytes(task["reference_png"])).decode("ascii")
            if isinstance(ref_b64, str) and ref_b64:
                task_payload["reference_png_b64"] = ref_b64

        obs_payload: dict[str, Any] = {
            "screenshot_png_b64": png_b64,
            "a11y_tree": []
            if screenshot_only
            else list(observation.get("a11y_tree") or []),
            "viewport": dict(
                observation.get("viewport") or {"width": 1280, "height": 800}
            ),
        }
        if not screenshot_only:
            obs_payload["url"] = str(observation.get("url") or "")

        payload = {
            "protocol": CUA_TURN_PROTOCOL,
            "episode_id": self._episode_id,
            "step": step_num,
            "task": task_payload,
            "observation": obs_payload,
            "last_results": list(observation.get("last_results") or []),
            "tools": [
                {
                    "name": t.name,
                    "description": t.description,
                    "input_schema": dict(t.input_schema),
                }
                for t in tools
            ],
        }

        raw_body = await self._post_with_cap(headers=headers, payload=payload)
        try:
            decoded = json.loads(raw_body.decode("utf-8"))
            parsed = TurnResponse.model_validate(decoded)
        except ValidationError as exc:
            raise CallAborted(
                f"cua_endpoint response schema invalid: {_format_validation_error(exc)}",
                code="target_protocol_error",
            ) from exc
        except (UnicodeDecodeError, ValueError) as exc:
            raise CallAborted(
                f"cua_endpoint response JSON invalid: {type(exc).__name__}",
                code="target_protocol_error",
            ) from exc

        allowed = {tool.name for tool in tools}
        actions: list[tuple[str, dict[str, Any]]] = []
        for act in parsed.actions:
            if act.tool not in allowed:
                raise CallAborted(
                    f"cua_endpoint requested disallowed tool {act.tool!r}",
                    code="policy_protocol_error",
                )
            actions.append((act.tool, dict(act.arguments)))

        return PolicyTurn(
            actions=actions,
            done=parsed.done,
            message=parsed.message,
        )

    async def _post_with_cap(
        self, *, headers: Mapping[str, str], payload: Mapping[str, Any]
    ) -> bytes:
        try:
            return await asyncio.wait_for(
                self._post_with_cap_inner(headers=headers, payload=payload),
                timeout=self._timeout_seconds,
            )
        except (TimeoutError, asyncio.TimeoutError) as exc:
            raise CallAborted(
                f"cua_endpoint turn timed out after {self._timeout_seconds}s",
                code="target_timeout",
            ) from exc

    async def _post_with_cap_inner(
        self, *, headers: Mapping[str, str], payload: Mapping[str, Any]
    ) -> bytes:
        last_connect_exc: Exception | None = None
        for attempt in range(2):
            try:
                async with self._client.stream(
                    "POST",
                    self._endpoint,
                    headers=headers,
                    json=payload,
                    timeout=self._timeout_seconds,
                ) as response:
                    status = response.status_code
                    if status in (401, 403):
                        raise CallAborted(
                            f"cua_endpoint authentication failed (HTTP {status})",
                            code="target_auth_failed",
                        )
                    if status >= 400:
                        raise CallAborted(
                            f"cua_endpoint returned HTTP {status}",
                            code="target_agent_failed",
                        )
                    buf = bytearray()
                    async for chunk in response.aiter_bytes():
                        buf.extend(chunk)
                        if len(buf) > self._max_response_bytes:
                            raise CallAborted(
                                f"cua_endpoint response exceeded {self._max_response_bytes} bytes",
                                code="target_protocol_error",
                            )
                    return bytes(buf)
            except CallAborted:
                raise
            except httpx.ConnectError as exc:
                last_connect_exc = exc
                if attempt == 0:
                    continue
                raise CallAborted(
                    f"cua_endpoint connect failed: {exc}",
                    code="target_agent_failed",
                ) from exc
            except httpx.TimeoutException as exc:
                raise CallAborted(
                    f"cua_endpoint turn timed out after {self._timeout_seconds}s",
                    code="target_timeout",
                ) from exc
            except httpx.HTTPError as exc:
                raise CallAborted(
                    f"cua_endpoint HTTP error: {type(exc).__name__}: {exc}",
                    code="target_agent_failed",
                ) from exc
        raise CallAborted(
            f"cua_endpoint connect failed: {last_connect_exc}",
            code="target_agent_failed",
        )

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()


# --- Shared in-process CallRunner ---------------------------------------------------------------


def _surface_task_dict(
    scenario: Any,
    *,
    conversation_scenario: Any = None,
    has_desktop: bool = False,
    bundle_dir: Any = None,
) -> dict[str, Any]:
    raw_task = getattr(scenario, "surface_task", None)
    if raw_task is None and conversation_scenario is not None:
        raw_task = getattr(conversation_scenario, "surface_task", None)

    def _st_field(name: str, default: Any = None) -> Any:
        if raw_task is None:
            return default
        val = (
            raw_task.get(name, default)
            if isinstance(raw_task, Mapping)
            else getattr(raw_task, name, default)
        )
        return default if val is None else val

    start_url: str | None = _st_field("start_url", None)
    observation_mode = str(_st_field("observation", "full") or "full").strip().lower()
    max_steps = _st_field("max_steps", None)
    max_seconds = _st_field("max_seconds", None)
    reference_image = _st_field("reference_image", None)
    reference_png_b64: str | None = None
    if (
        isinstance(reference_image, str)
        and reference_image.strip()
        and bundle_dir is not None
    ):
        cleaned = reference_image.strip()
        if cleaned not in (".", "..") and not any(
            ch in cleaned for ch in ("/", "\\", "\0")
        ):
            from pathlib import Path

            base = Path(bundle_dir) / "scenarios"
            if base.is_dir():
                for key in (
                    getattr(scenario, "source_scenario_key", None),
                    getattr(scenario, "scenario_key", None),
                    getattr(scenario, "name", None),
                ):
                    if not isinstance(key, str) or not key.strip():
                        continue
                    folder = (base / key).resolve()
                    try:
                        folder.relative_to(base.resolve())
                    except ValueError:
                        continue
                    target = (folder / cleaned).resolve()
                    try:
                        target.relative_to(folder)
                    except ValueError:
                        continue
                    if target.is_file():
                        reference_png_b64 = base64.b64encode(
                            target.read_bytes()
                        ).decode("ascii")
                        break

    presented_fields = getattr(scenario, "presented_fields", None)
    presented_instruction = (
        presented_fields.get("instruction")
        if isinstance(presented_fields, Mapping)
        else None
    )
    candidates = (
        getattr(scenario, "instruction", None),
        getattr(conversation_scenario, "instruction", None)
        if conversation_scenario is not None
        else None,
        presented_instruction,
        getattr(conversation_scenario, "situation", None)
        if conversation_scenario is not None
        else None,
        getattr(conversation_scenario, "goal", None)
        if conversation_scenario is not None
        else None,
        getattr(conversation_scenario, "prompt", None)
        if conversation_scenario is not None
        else None,
        getattr(scenario, "situation", None),
        getattr(scenario, "goal", None),
        getattr(scenario, "prompt", None),
        getattr(scenario, "name", None),
        getattr(scenario, "scenario_key", None),
    )
    instruction = ""
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip():
            instruction = candidate.strip()
            break

    result: dict[str, Any] = {
        "instruction": instruction,
        "start_url": start_url,
        "surface": "desktop" if has_desktop else "browser",
        "observation": observation_mode,
    }
    if max_steps is not None:
        result["max_steps"] = int(max_steps)
    if max_seconds is not None:
        result["max_seconds"] = int(max_seconds)
    if reference_png_b64:
        result["reference_png_b64"] = reference_png_b64
    return result


def surface_tools(browser: Any, desktop: Any) -> Sequence[PublicTool]:
    """Return the public surface tools exposed for the attached browser/desktop surface(s)."""
    if desktop is not None and browser is not None:
        return DESKTOP_CUA_TOOLS + BROWSER_CUA_TOOLS
    if desktop is not None:
        return DESKTOP_CUA_TOOLS
    return BROWSER_CUA_TOOLS


def surface_task_for(
    bundle_dir: Path,
    scenario: Any,
    job_metadata: Mapping[str, Any] | None,
    *,
    has_desktop: bool,
) -> dict[str, Any]:
    """Build the ``task`` payload for a surface episode from bundle scenario docs and job metadata."""
    source_key = (
        getattr(scenario, "source_scenario_key", None) or scenario.scenario_key
    )
    conversation_scenario: Any = None
    if (bundle_dir / "scenarios").is_dir():
        try:
            doc = _scenario_document(bundle_dir, source_key)
            conversation_scenario = _conversation_scenario(
                _with_scenario_edits(
                    doc,
                    job_metadata,
                    source_key,
                )
            )
        except Exception:  # noqa: BLE001 - unit tests may pass synthetic scenarios without disk docs
            conversation_scenario = None
    return _surface_task_dict(
        scenario,
        conversation_scenario=conversation_scenario,
        has_desktop=has_desktop,
    )


async def probe_endpoint(
    job: Any,
    bundle_dir: Path,
    scenario: Scenario,
    world: World,
    *,
    token: str | None,
    deadline_s: float = 90.0,
) -> SurfaceEpisodeResult:
    """Run one ``alk.cua-turn.v1`` build-validation turn against a remote CUA endpoint."""
    browser = getattr(world, "browser_session", None) if world is not None else None
    desktop = getattr(world, "desktop_session", None) if world is not None else None
    if browser is None and desktop is None:
        raise CallAborted(
            "surface_unavailable: no browser/desktop attached",
            code="world_unavailable",
        )
    endpoint = str(getattr(getattr(job, "source", None), "endpoint", "") or "").strip()
    if not endpoint:
        raise CallAborted(
            "cua_endpoint_missing: source.endpoint is required for cua_endpoint",
            code="target_protocol_error",
        )
    policy = EndpointSurfacePolicy(
        endpoint,
        token=token,
        episode_id=f"validate-{uuid.uuid4().hex[:8]}",
    )
    executor = SurfaceExecutor(browser=browser, desktop=desktop, world=world)
    tools = surface_tools(browser, desktop)
    task = surface_task_for(
        bundle_dir,
        scenario,
        getattr(job, "metadata", None),
        has_desktop=desktop is not None,
    )
    # Reserve the full per-turn timeout for the endpoint when deadline_s permits (e.g. 30 s
    # observe + 60 s act for the default 90 s deadline) so a slow sandbox screenshot can never
    # starve the endpoint or be misattributed as a customer timeout.
    observe_timeout_s = (
        deadline_s - DEFAULT_TURN_TIMEOUT_SECONDS
        if deadline_s > DEFAULT_TURN_TIMEOUT_SECONDS
        else deadline_s * 0.5
    )
    return await run_surface_episode(
        policy,
        executor,
        task=task,
        tools=tools,
        max_steps=10,
        max_turns=1,
        deadline_s=deadline_s,
        observe_timeout_s=observe_timeout_s,
    )


def _episode_transcript(
    task: Mapping[str, Any],
    result: SurfaceEpisodeResult,
) -> Transcript:
    exchanges: list[Exchange] = []
    now = time.time()
    user_prompt = str(task.get("instruction") or "").strip()
    if user_prompt:
        exchanges.append(Exchange(speaker="caller", text=user_prompt, at=now))
    for msg in result.messages:
        if isinstance(msg, Mapping) and msg.get("role") == "assistant":
            text = str(msg.get("content") or "").strip()
            if text:
                exchanges.append(Exchange(speaker="agent", text=text, at=now))
    return Transcript(
        exchanges=exchanges,
        calls=list(result.calls),
        ended=result.status,
    )


class SurfaceAgentCallRunner:
    """In-process `CallRunner` driving a leased world's browser/desktop through a `SurfacePolicy`."""

    def __init__(
        self,
        adapter: ArtifactUploader,
        context: CallRunnerContext,
        policy_factory: Callable[[Scenario], SurfacePolicy],
        *,
        max_steps: int = DEFAULT_MAX_STEPS,
        deadline_s: float = DEFAULT_DEADLINE_SECONDS,
    ) -> None:
        self._adapter = adapter
        self._context = context
        self._policy_factory = policy_factory
        self._max_steps = int(max_steps)
        self._deadline_s = float(deadline_s)

    async def run(
        self,
        scenario: Scenario,
        runtime: EnvironmentRuntime,
        *,
        world: World | None = None,
    ) -> CallOutcome:
        return await _sealed_through_stop(
            self._context.stop_requested,
            lambda sealing: self._run(scenario, runtime, world, sealing),
        )

    async def _run(
        self,
        scenario: Scenario,
        runtime: EnvironmentRuntime,
        world: World | None,
        sealing: asyncio.Event,
    ) -> CallOutcome:
        browser = getattr(world, "browser_session", None) if world is not None else None
        desktop = getattr(world, "desktop_session", None) if world is not None else None
        if browser is None and desktop is None:
            raise CallAborted(
                "surface_unavailable: no browser/desktop attached",
                code="world_unavailable",
            )

        has_desktop = desktop is not None
        tools = surface_tools(browser, desktop)
        task = surface_task_for(
            self._context.bundle_dir,
            scenario,
            getattr(self._context.job, "metadata", None),
            has_desktop=has_desktop,
            bundle_dir=self._context.bundle_dir,
        )
        effective_max_steps = (
            int(task["max_steps"])
            if task.get("max_steps") is not None
            else self._max_steps
        )
        effective_deadline_s = (
            float(task["max_seconds"])
            if task.get("max_seconds") is not None
            else self._deadline_s
        )
        executor = SurfaceExecutor(browser=browser, desktop=desktop, world=world)
        policy = self._policy_factory(scenario)

        call_execution_id = _clean_call_execution_id(
            getattr(scenario, "call_execution_id", None)
        )
        world_db = _find_postgres_endpoint(runtime)
        if world_db is not None:
            if call_execution_id:
                _clear_tool_trace_calls(
                    world_db.address, call_execution_id=call_execution_id
                )
            else:
                _clear_tool_trace_calls(world_db.address)

        before_snap: world_snapshot.Snapshot | None = None
        if world is not None and hasattr(world, "state"):
            try:
                before_snap = _snapshot_from_state(await asyncio.to_thread(world.state))
            except Exception:  # noqa: BLE001
                before_snap = None

        funding = simulator_funding()
        started = datetime.now(timezone.utc)
        episode: SurfaceEpisodeResult | None = None
        transcript: Transcript | None = None
        failure: CallAborted | None = None

        try:
            episode = await run_surface_episode(
                policy,
                executor,
                task=task,
                tools=tools,
                max_steps=effective_max_steps,
                deadline_s=effective_deadline_s,
            )
            transcript = _episode_transcript(task, episode)
        except CallAborted as exc:
            # The call started: report what it kept (below), then raise.
            failure = exc
            episode = getattr(exc, "partial_episode", None)
        except asyncio.CancelledError as exc:
            if not self._context.stop_requested():
                raise
            failure, transcript = _stopped_call(exc)
        except Exception as exc:  # noqa: BLE001
            wrapped = CallAborted(
                f"surface_agent_failed: {type(exc).__name__}: {exc}",
                code="target_agent_failed",
            )
            wrapped.__cause__ = exc
            failure = wrapped
        finally:
            sealing.set()
            spent_tokens = (
                episode.tokens
                if episode is not None
                else max(
                    int(getattr(policy, "tokens", 0) or 0),
                    int(getattr(failure, "spent_tokens", 0) or 0),
                )
            )
            await _record_text_usage(
                self._context.usage_reporter,
                scenario_key=scenario.scenario_key,
                started=started,
                funding=funding,
                transcript=transcript,
                failure=failure,
                agent_tokens=spent_tokens,
            )

        ended = datetime.now(timezone.utc)
        after_snap: world_snapshot.Snapshot | None = None
        if world is not None and hasattr(world, "state"):
            try:
                after_snap = _snapshot_from_state(await asyncio.to_thread(world.state))
            except Exception:  # noqa: BLE001
                after_snap = None
        world_diff = (
            world_snapshot.diff(before_snap, after_snap)
            if before_snap is not None and after_snap is not None
            else None
        )

        trace = (
            (
                _read_tool_trace(runtime, call_execution_id=call_execution_id)
                if call_execution_id
                else _read_tool_trace(runtime)
            )
            if world_db is not None
            else ()
        )
        surface_calls = tuple(episode.calls) if episode is not None else ()
        all_calls = tuple(trace or ()) + surface_calls

        transcript_id: str | None = None
        if transcript is not None:
            transcript.calls = list(all_calls)
            if callable(getattr(self._adapter, "upload_artifact", None)):
                try:
                    transcript_id = await self._adapter.upload_artifact(
                        transcript.artifact(),
                        kind=ArtifactKind.TRANSCRIPT,
                        scenario_key=scenario.scenario_key,
                    )
                    await _upload_tool_trace(
                        self._adapter,
                        all_calls,
                        scenario_key=scenario.scenario_key,
                        binding=None,
                        **(
                            {"call_execution_id": call_execution_id}
                            if call_execution_id
                            else {}
                        ),
                    )
                except Exception:  # noqa: BLE001 - never mask the original call failure
                    if failure is None:
                        raise
                    logger.warning(
                        "surface failure artifact upload failed; keeping original failure",
                        exc_info=True,
                    )

        canonical_messages: tuple[Any, ...] = (
            tuple(episode.messages)
            if episode is not None
            else (
                tuple(transcript.canonical_messages()) if transcript is not None else ()
            )
        )
        outcome = CallOutcome(
            calls=all_calls,
            turns=episode.turns if episode is not None else 0,
            started_at=format_rfc3339_millis(started),
            ended_at=format_rfc3339_millis(ended),
            duration_ms=_duration_ms(started, ended),
            transcript_artifact=transcript_id,
            stop_reason=(
                episode.status if episode is not None and failure is None else None
            ),
            messages=canonical_messages,
            evidence_collected=trace is not None,
            tool_capture_failed=trace is None,
            world_diff=world_diff,
        )
        if isinstance(failure, CallCancelled):
            failure.partial = replace(outcome, stop_reason="user_canceled")
            raise failure
        if failure is not None:
            if failure.partial is None and failure.code != "world_unavailable":
                failure.partial = outcome
            raise failure
        return outcome


def _load_reference_plan_for_scenario(
    context: CallRunnerContext, scenario: Scenario
) -> list[dict[str, Any]] | None:
    """Return the safe reference solution plan ONLY when `metadata.reference_solver is True`."""
    meta = getattr(context.job, "metadata", None)
    if not isinstance(meta, Mapping) or meta.get("reference_solver") is not True:
        return None
    direct_solution = getattr(scenario, "solution", None)
    if direct_solution:
        return _extract_reference_plan(direct_solution)
    source_key = getattr(scenario, "source_scenario_key", None) or scenario.scenario_key
    try:
        doc = _scenario_document(context.bundle_dir, source_key)
    except Exception:  # noqa: BLE001
        return None
    raw_solution = (
        doc.get("solution")
        if isinstance(doc, Mapping)
        else getattr(doc, "solution", None)
    )
    plan = _extract_reference_plan(raw_solution)
    return plan or None


def build_surface_policy_factory(
    context: CallRunnerContext,
) -> Callable[[Scenario], SurfacePolicy]:
    """Construct a lazy per-scenario `SurfacePolicy` factory for `hosted_agent` or `cua_endpoint`.

    Validation happens lazily when a scenario runs so runner construction never aborts the
    worker process before terminal reporting; configuration errors surface as typed
    ``CallAborted(code="target_protocol_error")``.
    """

    def _make_policy(scenario: Scenario) -> SurfacePolicy:
        connector = (
            str(getattr(context.job.agent, "connector", "") or "").strip().lower()
        )
        if connector == CUA_ENDPOINT:
            endpoint = str(getattr(context.job.source, "endpoint", "") or "").strip()
            if not endpoint:
                raise CallAborted(
                    "cua_endpoint_missing: source.endpoint is required for cua_endpoint",
                    code="target_protocol_error",
                )
            token = (context.target_provider_secret_values or {}).get(
                CUA_ENDPOINT_TOKEN_SECRET
            )
            episode_id = (
                getattr(scenario, "call_execution_id", None)
                or f"{scenario.scenario_key}-{uuid.uuid4().hex[:8]}"
            )
            return EndpointSurfacePolicy(
                endpoint,
                token=token,
                episode_id=str(episode_id),
            )

        if connector == HOSTED_AGENT:
            try:
                spec = AgentSpec.from_config(context.job.agent.config)
            except ValidationError as exc:
                raise CallAborted(
                    f"hosted_agent_config_invalid: {_format_validation_error(exc)}",
                    code="target_protocol_error",
                ) from exc
            ref_plan = _load_reference_plan_for_scenario(context, scenario)
            return ModelSurfacePolicy(spec, reference_plan=ref_plan)

        raise CallAborted(
            f"unsupported_surface_connector: {connector!r}",
            code="target_protocol_error",
        )

    return _make_policy
