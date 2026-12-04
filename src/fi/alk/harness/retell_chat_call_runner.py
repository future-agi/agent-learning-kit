"""Native Retell API-chat execution for hosted RL Environment runs."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import urllib.error
import urllib.request
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Mapping

from fi.simulate.agent.wrapper import (
    AgentInput,
    AgentResponse,
    AgentWrapper,
    SimulationEvent,
)

from .call_runner import (
    ArtifactUploader,
    CallRunnerContext,
    RETELL_API_KEY_ALIAS,
    ToolCaptureFailed,
    WORLD_RAN_NONE,
    _bind_call,
    _clear_tool_trace_calls,
    collect_tool_trace_calls,
    _find_postgres_endpoint,
    _served_tools,
    _upload_tool_trace,
    expects_provider_clone,
    graded_calls,
    provider_clone_id,
)
from .chat_call_runner import (
    HostedChatTarget,
    _check_text_usage,
    _conversation_scenario,
    _drive_conversation,
    _duration_ms,
    _record_text_usage,
    _scenario_document,
    _sealed_through_stop,
    _stopped_call,
    tool_world,
    _within_stop_bound,
)
from .chat_turns import create_chat_turn_emitter
from .contract import AgentContract
from fi.simulate.runtime.failures import (
    PROVIDER_THROTTLE_STATUS_CODES,
    parse_retry_after_seconds,
    resolve_provider_retry_after_seconds,
)

from .hosted_scheduler import (
    PROVIDER_RATE_LIMITED,
    CallAborted,
    CallCancelled,
    CallOutcome,
    ProviderRateLimitedError,
    Scenario,
    World,
    notify_provider_throttled,
)
from .run.conversation import Transcript
from .outbound import ArtifactKind, format_rfc3339_millis
from .process_runtime import EnvironmentRuntime
from .usage import simulator_funding

logger = logging.getLogger(__name__)


class RetellChatError(RuntimeError):
    """A bounded, credential-safe Retell Chat API error."""

    provider = "retell"

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        retry_after_s: int | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.retry_after_s = resolve_provider_retry_after_seconds(
            status=status,
            retry_after_s=retry_after_s,
        )

    @property
    def retryable(self) -> bool:
        return self.status is not None and (self.status == 429 or self.status >= 500)


def _find_retell_rate_limit(exc: BaseException) -> RetellChatError | None:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if (
            isinstance(current, RetellChatError)
            and current.retryable
            and current.status in PROVIDER_THROTTLE_STATUS_CODES
        ):
            return current
        current = current.__cause__ or current.__context__
    return None


class RetellChatEnded(Exception):
    """Retell reports that the remote chat reached a normal terminal state."""


def _arguments(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            return {"_raw": value}
        return dict(parsed) if isinstance(parsed, Mapping) else {"_raw": value}
    return {}


def _completion_messages(
    messages: Any,
) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
    if not isinstance(messages, list):
        raise RetellChatError("retell_chat_completion_messages_invalid")
    answer = ""
    calls: list[dict[str, Any]] = []
    responses: list[dict[str, Any]] = []
    for item in messages:
        if not isinstance(item, Mapping):
            continue
        role = str(item.get("role") or "")
        if role == "agent" and str(item.get("content") or "").strip():
            answer = str(item["content"]).strip()
        elif role == "tool_call_invocation":
            calls.append(
                {
                    "id": str(item.get("tool_call_id") or item.get("message_id") or ""),
                    "name": str(item.get("name") or ""),
                    "arguments": _arguments(item.get("arguments")),
                }
            )
        elif role == "tool_call_result":
            responses.append(_tool_result(item))
    return answer, calls, responses


_HTTP_STATUS = re.compile(
    r"^\s*(?:HTTP|response status:)\s*(\d{3})\b", re.IGNORECASE | re.MULTILINE
)
_ERROR_LIMIT = 200


def _failed_status(content: Any) -> int | None:
    if not isinstance(content, str):
        return None
    for match in _HTTP_STATUS.finditer(content):
        status = int(match.group(1))
        if status >= 400:
            return status
    return None


def _tool_result(item: Mapping[str, Any]) -> dict[str, Any]:
    content = item.get("content")
    reported = item.get("error")
    status = _failed_status(content)
    failed = bool(reported) or item.get("successful") is False or status is not None
    error = ""
    if reported:
        error = str(reported)
    elif status is not None:
        first = str(content).strip().splitlines()[0]
        error = first if first.upper().startswith("HTTP") else f"HTTP {status}"
    elif failed:
        error = "tool call failed"
    return {
        "tool_call_id": str(item.get("tool_call_id") or ""),
        "content": content,
        "success": not failed,
        "error": " ".join(error.split())[:_ERROR_LIMIT] if failed else None,
        **({"status": status} if status is not None else {}),
    }


class RetellChatWrapper(AgentWrapper):
    def __init__(
        self,
        *,
        api_key: str,
        agent_id: str,
        agent_version: int | None = None,
        dynamic_variables: Mapping[str, Any] | None = None,
        metadata: Mapping[str, str] | None = None,
        api_base_url: str = "https://api.retellai.com",
    ) -> None:
        if not api_key:
            raise RetellChatError("retell_chat_api_key_missing")
        if not agent_id:
            raise RetellChatError("retell_chat_agent_id_missing")
        self._api_key = api_key
        self._agent_id = agent_id
        self._agent_version = agent_version
        self._dynamic_variables = {
            str(key): str(value) for key, value in dict(dynamic_variables or {}).items()
        }
        self._metadata = dict(metadata or {})
        self._base = api_base_url.rstrip("/")
        self._chat_id: str | None = None

    def _request(
        self, method: str, path: str, payload: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        body = None if payload is None else json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            self._base + path,
            data=body,
            method=method,
            headers={
                "Authorization": f"Bearer {self._api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "FutureAGI-ALK/1.0",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=120) as response:  # noqa: S310
                raw = response.read()
        except urllib.error.HTTPError as exc:
            detail = " ".join(exc.read(512).decode("utf-8", errors="replace").split())
            if exc.code == 400 and "chat already ended" in detail.lower():
                raise RetellChatEnded from exc
            raise RetellChatError(
                f"retell_chat_api_error: {method} returned HTTP {exc.code}"
                + (f": {detail}" if detail else ""),
                status=exc.code,
                retry_after_s=parse_retry_after_seconds(exc.headers),
            ) from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            raise RetellChatError(
                f"retell_chat_api_unavailable: {type(exc).__name__}"
            ) from exc
        if not raw:
            return {}
        try:
            value = json.loads(raw)
        except ValueError as exc:
            raise RetellChatError("retell_chat_api_response_invalid_json") from exc
        if not isinstance(value, dict):
            raise RetellChatError("retell_chat_api_response_must_be_object")
        return value

    def _is_ended(self) -> bool:
        if self._chat_id is None:
            return False
        result = self._request("GET", f"/get-chat/{self._chat_id}")
        return str(result.get("chat_status") or "").strip().lower() == "ended"

    def _ended_response(
        self,
        *,
        answer: str = "",
        calls: list[dict[str, Any]] | None = None,
        responses: list[dict[str, Any]] | None = None,
    ) -> AgentResponse:
        return AgentResponse(
            content=answer,
            tool_calls=calls or [],
            tool_responses=responses or [],
            events=[
                SimulationEvent(
                    type="external_agent",
                    name="retell_chat_ended",
                    payload={"provider": "retell", "chat_id": self._chat_id},
                )
            ],
            metadata={
                "external_agent": {"success": True},
                "retell_chat_id": self._chat_id,
                "conversation_ended": True,
            },
        )

    def _complete(self, content: str) -> AgentResponse:
        if self._chat_id is None:
            create: dict[str, Any] = {
                "agent_id": self._agent_id,
                "metadata": {"source": "futureagi-rl-environment", **self._metadata},
            }
            if self._agent_version is not None:
                create["agent_version"] = self._agent_version
            if self._dynamic_variables:
                create["retell_llm_dynamic_variables"] = self._dynamic_variables
            result = self._request("POST", "/create-chat", create)
            self._chat_id = str(result.get("chat_id") or "").strip()
            if not self._chat_id:
                raise RetellChatError("retell_chat_create_missing_chat_id")
        try:
            result = self._request(
                "POST",
                "/create-chat-completion",
                {"chat_id": self._chat_id, "content": content},
            )
        except RetellChatEnded:
            return self._ended_response()
        answer, calls, responses = _completion_messages(result.get("messages"))
        explicitly_ended = (
            bool(result.get("call_ended"))
            or str(result.get("chat_status") or "").strip().lower() == "ended"
        )
        if not answer:
            if explicitly_ended or self._is_ended():
                return self._ended_response(calls=calls, responses=responses)
            raise RetellChatError("retell_chat_completion_missing_agent_message")
        if explicitly_ended:
            return self._ended_response(answer=answer, calls=calls, responses=responses)
        event = SimulationEvent(
            type="external_agent",
            name="retell_chat_completion",
            payload={
                "provider": "retell",
                "chat_id": self._chat_id,
                "tool_call_count": len(calls),
            },
        )
        return AgentResponse(
            content=answer,
            tool_calls=calls,
            tool_responses=responses,
            events=[event],
            metadata={
                "external_agent": {"success": True},
                "retell_chat_id": self._chat_id,
            },
        )

    async def call(self, input: AgentInput) -> AgentResponse:
        content = str((input.new_message or {}).get("content") or "").strip()
        if not content:
            raise RetellChatError("retell_chat_user_message_missing")
        return await asyncio.to_thread(self._complete, content)

    async def aclose(self) -> None:
        if self._chat_id is None:
            return
        chat_id, self._chat_id = self._chat_id, None
        try:
            await asyncio.to_thread(self._request, "PATCH", f"/end-chat/{chat_id}")
        except (RetellChatError, RetellChatEnded):
            # Closing is idempotent. A chat may have ended as part of its final
            # completion, in which case Retell rejects the redundant PATCH with
            # "Chat already ended". Cleanup must never replace a valid call
            # outcome with that harmless terminal response.
            return


class RetellChatCallRunner:
    """Drive multi-turn scenarios directly through Retell's native Chat API."""

    def __init__(self, adapter: ArtifactUploader, context: CallRunnerContext) -> None:
        self._adapter = adapter
        self._context = context
        path = context.bundle_dir / "contract.json"
        self._contract = (
            AgentContract.model_validate_json(path.read_text())
            if path.is_file()
            else None
        )

    @property
    def provider(self) -> str:
        return "retell"

    async def run(
        self,
        scenario: Scenario,
        runtime: EnvironmentRuntime,
        *,
        world: World | None = None,
    ) -> CallOutcome:
        del world
        return await _sealed_through_stop(
            self._context.stop_requested, lambda sealing: self._run(scenario, runtime, sealing)
        )

    async def _run(self, scenario: Scenario, runtime: EnvironmentRuntime, sealing: asyncio.Event) -> CallOutcome:
        if self._contract is None:
            raise CallAborted(
                "chat_contract_unavailable: bundle/contract.json is absent"
            )
        # A world with its own copy of the agent chats with that copy only: the
        # agent_id in the job's config is the source it was copied from.
        if expects_provider_clone(self._context, runtime):
            agent_id = provider_clone_id(self._context, runtime)
        else:
            agent_id = str(self._context.job.agent.config.get("agent_id") or "").strip()
        api_key = self._context.target_provider_secret_values.get(
            RETELL_API_KEY_ALIAS, ""
        )
        config = self._context.job.agent.config
        raw_dynamic = config.get("dynamic_variables")
        dynamic_variables = (
            dict(raw_dynamic) if isinstance(raw_dynamic, Mapping) else {}
        )
        version_value = config.get("agent_version")
        agent_version = int(version_value) if version_value not in (None, "") else None
        binding = _bind_call(self._context, runtime, scenario.scenario_key)
        bound = binding.call_values() if binding else {}
        # A request-bound world's tool server runs the agent's calls and traces them as the
        # environment's own tools; that trace, not the names Retell reports, is what checks read.
        # Only a release bundle binds requests, and its seam is the tool trace, so the binding
        # decides.
        traced = binding is not None
        if traced:
            endpoint = _find_postgres_endpoint(runtime)
            if endpoint is not None:
                _clear_tool_trace_calls(endpoint.address)
        dynamic_variables.update(bound)
        wrapper = RetellChatWrapper(
            api_key=api_key,
            agent_id=agent_id,
            agent_version=agent_version,
            dynamic_variables=dynamic_variables,
            metadata=bound,
            api_base_url=str(
                config.get("provider_api_base_url") or "https://api.retellai.com"
            ),
        )
        document = _scenario_document(
            self._context.bundle_dir,
            getattr(scenario, "source_scenario_key", None) or scenario.scenario_key,
        )
        conversation_scenario = _conversation_scenario(document)
        target_world = tool_world(
            self._context.bundle_dir,
            self._contract,
            runtime,
            self._context.source_directory,
            self._context.handler_channel,
        )
        target = HostedChatTarget(
            wrapper=wrapper,
            contract=self._contract,
            world=target_world,
            scenario_key=scenario.scenario_key,
            scenario_id=scenario.scenario_id,
        )
        funding = simulator_funding()
        await _check_text_usage(self._context.usage_reporter, funding)
        started = datetime.now(timezone.utc)
        transcript: Transcript | None = None
        failure: CallAborted | None = None
        turn_emitter = create_chat_turn_emitter(
            self._context,
            scenario_key=scenario.scenario_key,
            agent_name=(self._contract.agent or "").strip() or "agent",
            world_calls=getattr(target_world, "calls", None),
            runtime=runtime,
            enable_db_trace=traced,
            db_trace_min_at=started.timestamp(),
        )
        if turn_emitter is not None:
            turn_emitter.start_trace_polling()
        try:
            transcript = await _drive_conversation(
                target,
                conversation_scenario,
                self._contract,
                self._context.bundle_dir,
                **(
                    {"on_exchange": turn_emitter.on_exchange}
                    if turn_emitter is not None
                    else {}
                ),
            )
        except CallAborted as exc:
            if isinstance(exc, ProviderRateLimitedError):
                await notify_provider_throttled(
                    provider=exc.provider,
                    status_code=exc.status_code,
                    retry_after_s=exc.retry_after_s,
                )
            failure = exc
            raise
        except asyncio.CancelledError as exc:
            if not self._context.stop_requested():
                raise
            # The person stopped the run: seal what the call kept below, then raise.
            failure, transcript = _stopped_call(exc)
        except Exception as exc:
            rate_limit_exc = _find_retell_rate_limit(exc)
            if rate_limit_exc is not None and rate_limit_exc.status in PROVIDER_THROTTLE_STATUS_CODES:
                retry_after_s = resolve_provider_retry_after_seconds(
                    status=rate_limit_exc.status,
                    retry_after_s=rate_limit_exc.retry_after_s,
                )
                assert retry_after_s is not None
                await notify_provider_throttled(
                    provider="retell",
                    status_code=rate_limit_exc.status,  # type: ignore[arg-type]
                    retry_after_s=retry_after_s,
                )
                wrapped: CallAborted = ProviderRateLimitedError(
                    f"{PROVIDER_RATE_LIMITED}: retell returned HTTP {rate_limit_exc.status} "
                    f"(retry_after_s={retry_after_s}): {rate_limit_exc}",
                    provider="retell",
                    status_code=rate_limit_exc.status,  # type: ignore[arg-type]
                    retry_after_s=retry_after_s,
                )
            else:
                wrapped = CallAborted(
                    f"retell_chat_target_failed: {type(exc).__name__}: {exc}"
                )
            partial = getattr(exc, "partial_transcript", None)
            if partial is not None:
                setattr(wrapped, "partial_transcript", partial)
            failure = wrapped
            raise wrapped from exc
        finally:
            sealing.set()
            try:
                try:
                    await _within_stop_bound(self._context.stop_requested, wrapper.aclose())
                finally:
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
                )
        ended = datetime.now(timezone.utc)
        transcript_id = await self._adapter.upload_artifact(
            transcript.artifact(),
            kind=ArtifactKind.TRANSCRIPT,
            scenario_key=scenario.scenario_key,
        )
        calls = tuple(transcript.calls)
        capture_failed = False
        unmeasured: tuple[str, ...] = ()
        if traced:
            # Retell names the agent's own tools, which a `tool_routed` binding maps onto the
            # environment's: graded as they are, a correct call reads as one never made. A trace
            # that could not be read leaves the trial unmeasured, never graded on those names.
            try:
                world_calls = collect_tool_trace_calls(runtime, strict=True)
            except ToolCaptureFailed as exc:
                logger.warning(
                    "tool capture failed for %s: %s", scenario.scenario_key, exc
                )
                calls, capture_failed = tuple(exc.calls), True
            else:
                if graded_calls(world_calls):
                    calls = world_calls
                else:
                    # The platform's own actions (ending the chat, a transfer) never reach the
                    # tool server.
                    served = _served_tools(
                        self._context.bundle_dir, self._contract.model_dump()
                    )
                    own = tuple(call for call in calls if call.name not in served)
                    if own != calls:
                        capture_failed = True
                        unmeasured = (WORLD_RAN_NONE,)
                    calls = own
        await _upload_tool_trace(
            self._adapter, calls, scenario_key=scenario.scenario_key, binding=binding
        )
        outcome = CallOutcome(
            calls=calls,
            tool_capture_failed=capture_failed,
            unmeasured=unmeasured,
            evidence_collected=traced and not capture_failed,
            turns=len(transcript.exchanges),
            started_at=format_rfc3339_millis(started),
            ended_at=format_rfc3339_millis(ended),
            duration_ms=_duration_ms(started, ended),
            transcript_artifact=transcript_id,
            messages=tuple(transcript.canonical_messages()),
        )
        if isinstance(failure, CallCancelled):
            failure.partial = replace(outcome, stop_reason="user_canceled")
            raise failure
        return outcome


__all__ = [
    "RetellChatCallRunner",
    "RetellChatEnded",
    "RetellChatError",
    "RetellChatWrapper",
]
