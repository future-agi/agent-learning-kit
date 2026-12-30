"""OpenAI-compatible / HTTP chat execution for hosted and ready environment runs."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any

from fi._diagnostics import sanitize_diagnostic
from fi.simulate.agent.wrappers.http import HTTPAgentWrapper, HTTPCallFailure

from .call_runner import (
    ArtifactUploader,
    CallRunnerContext,
    ToolCaptureFailed,
    TrialRecords,
    _clean_call_execution_id,
    _clear_tool_trace_calls,
    _find_postgres_endpoint,
    _upload_tool_trace,
    collect_tool_trace_calls,
    is_site_bundle,
    sealed_seed,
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
    _within_stop_bound,
    _with_scenario_edits,
    agent_chat_timeout_seconds,
    tool_world,
)
from .contract import AgentContract
from .hosted_scheduler import CallAborted, CallCancelled, CallOutcome, Scenario, World
from .outbound import ArtifactKind, format_rfc3339_millis
from .process_runtime import EnvironmentRuntime
from .run.conversation import Transcript
from .usage import simulator_funding

logger = logging.getLogger(__name__)

_DEFAULT_TARGET_API_KEY_ALIAS = "ALK_RUNNER_TARGET_API_KEY"


def _resolve_target_api_key(
    config: Mapping[str, Any], secret_values: Mapping[str, str]
) -> str | None:
    env_name = str(config.get("api_key_env") or "").strip()
    candidates = [env_name] if env_name else []
    candidates.extend([_DEFAULT_TARGET_API_KEY_ALIAS, "API_KEY"])
    for key in candidates:
        value = str(secret_values.get(key) or "").strip()
        if value:
            return value
    return None


def _extract_headers(config: Mapping[str, Any]) -> dict[str, str]:
    raw = config.get("headers")
    if not isinstance(raw, Mapping):
        return {}
    return {
        str(key): str(value)
        for key, value in raw.items()
        if isinstance(key, str) and value is not None
    }


def _sanitized_secrets(
    context: CallRunnerContext, runtime: EnvironmentRuntime
) -> dict[str, str]:
    from .process_diagnostics import filter_harness_diagnostic_redactions

    filtered_target = (
        filter_harness_diagnostic_redactions(
            context.target_provider_secret_values, target_only=True
        )
        or {}
    )
    return {
        **filtered_target,
        **dict(getattr(runtime, "_local_auth_values", {}) or {}),
    }


class HttpChatCallRunner:
    """Drive multi-turn scenarios directly against an external HTTP / OpenAI-compatible chat endpoint."""

    def __init__(self, adapter: ArtifactUploader, context: CallRunnerContext) -> None:
        self._adapter = adapter
        self._context = context
        path = context.bundle_dir / "contract.json"
        self._contract = (
            AgentContract.model_validate_json(path.read_text(encoding="utf-8"))
            if path.is_file()
            else None
        )
        self._is_site = is_site_bundle(
            context.bundle_dir, metadata=getattr(context.job, "metadata", None)
        )
        self._records = TrialRecords(
            sealed_seed(context.work_directory),
            require_sealed_seed=self._is_site,
        )
        self._reset_ms: dict[int, int] = {}

    async def before_setup(
        self, runtime: EnvironmentRuntime, *, reset_ms: int | None = None
    ) -> dict[str, Any] | None:
        """Read the trial's start on its reset world before scenario setup writes."""
        from .call_runner import record_before_setup

        return await record_before_setup(
            self._records, self._reset_ms, runtime, reset_ms=reset_ms
        )

    def started_before_setup(
        self, runtime: EnvironmentRuntime, state: dict[str, Any]
    ) -> None:
        """Record the sealed seed state observed prior to scenario setup."""
        self._records.started(id(runtime), state)

    async def run(
        self,
        scenario: Scenario,
        runtime: EnvironmentRuntime,
        *,
        world: World | None = None,
    ) -> CallOutcome:
        del world
        return await _sealed_through_stop(
            self._context.stop_requested,
            lambda sealing: self._run(scenario, runtime, sealing),
        )

    async def _run(
        self,
        scenario: Scenario,
        runtime: EnvironmentRuntime,
        sealing: asyncio.Event,
    ) -> CallOutcome:
        if self._contract is None:
            raise CallAborted(
                "chat_contract_unavailable: bundle/contract.json is absent"
            )
        config = dict(self._context.job.agent.config or {})
        url = str(config.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            raise CallAborted(
                "http_chat_url_invalid: agent.config.url must be an http:// or https:// URL"
            )
        api_key = _resolve_target_api_key(
            config, self._context.target_provider_secret_values or {}
        )
        headers = _extract_headers(config)
        if api_key:
            headers = {
                k: v for k, v in headers.items() if k.lower() != "authorization"
            }
        model = str(config.get("model") or "").strip() or None
        system_prompt = (
            str(
                config.get("target_system_prompt")
                or config.get("instructions")
                or ""
            ).strip()
            or None
        )
        protocol = str(config.get("protocol") or "openai_chat").strip() or "openai_chat"
        include_tools = bool(
            config.get("include_tools", bool(self._contract.tools))
        )
        timeout = agent_chat_timeout_seconds(self._context.job) or 120.0

        source_key = (
            getattr(scenario, "source_scenario_key", None) or scenario.scenario_key
        )
        document = _with_scenario_edits(
            _scenario_document(self._context.bundle_dir, source_key),
            getattr(self._context.job, "metadata", None),
            source_key,
        )
        runtime_meta = runtime.metadata or {}
        bench_world_runtime = str(runtime_meta.get("world_runtime") or "")
        bench_obs = runtime_meta.get("benchmark_observation")
        raw_instruction = document.get("instruction")
        if bench_world_runtime and not (
            isinstance(raw_instruction, str) and raw_instruction.strip()
        ):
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

        call_execution_id = _clean_call_execution_id(
            getattr(scenario, "call_execution_id", None)
        )
        pg_endpoint = _find_postgres_endpoint(runtime)
        if pg_endpoint is not None:
            if call_execution_id:
                _clear_tool_trace_calls(
                    pg_endpoint.address, call_execution_id=call_execution_id
                )
            else:
                _clear_tool_trace_calls(pg_endpoint.address)

        wrapper = HTTPAgentWrapper(
            endpoint=url,
            protocol=protocol,
            model=model,
            api_key=api_key,
            headers=headers,
            timeout=timeout,
            include_tools=include_tools,
            system_prompt=system_prompt,
            metadata={
                "target": "http_chat_endpoint",
                "scenario": scenario.scenario_key,
                **(
                    {"call_execution_id": call_execution_id}
                    if call_execution_id
                    else {}
                ),
            },
        )
        if hasattr(wrapper, "abandon_on_cancel"):
            wrapper.abandon_on_cancel = self._context.stop_requested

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
            scenario_variables=document.get("variables")
            if isinstance(document.get("variables"), Mapping)
            else None,
            call_execution_id=call_execution_id,
            include_tools=include_tools,
        )

        funding = simulator_funding()
        await _check_text_usage(self._context.usage_reporter, funding)
        started = datetime.now(timezone.utc)
        transcript: Transcript | None = None
        failure: CallAborted | None = None
        secrets = _sanitized_secrets(self._context, runtime)

        direct_benchmark_runtimes = {
            "verifiable_reasoning_world",
            "function_calling_world",
            "env_package_world",
        }
        is_direct_benchmark = (
            bench_world_runtime in direct_benchmark_runtimes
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
                t_user = time.time()
                reply_text = await target.say(direct_prompt)
                t_agent = time.time()
                transcript = Transcript(
                    exchanges=[
                        Exchange(speaker="user", text=direct_prompt, at=t_user),
                        Exchange(
                            speaker="agent",
                            text=str(reply_text or ""),
                            at=t_agent,
                        ),
                    ],
                    calls=list(target.received),
                    ended="benchmark_single_turn",
                )
            else:
                transcript = await _drive_conversation(
                    target,
                    conversation_scenario,
                    self._contract,
                    self._context.bundle_dir,
                )
        except CallAborted as exc:
            failure = exc
            raise
        except asyncio.CancelledError as exc:
            if not self._context.stop_requested():
                raise
            failure, transcript = _stopped_call(exc)
        except Exception as exc:  # noqa: BLE001 - wrap transport errors in sanitized CallAborted
            status = (
                exc.trace.get("status_code")
                if isinstance(exc, HTTPCallFailure)
                else None
            )
            detail = sanitize_diagnostic(str(exc), secrets)
            wrapped = CallAborted(
                f"http_chat_target_failed: {type(exc).__name__}: {detail}",
                code=(
                    "call_failed"
                    if isinstance(status, int) and status in {408, 429, 502, 503, 504}
                    else "target_agent_failed"
                ),
            )
            partial = getattr(exc, "partial_transcript", None)
            if partial is not None:
                setattr(wrapped, "partial_transcript", partial)
            failure = wrapped
            trace = getattr(exc, "trace", None)
            if trace is not None:
                await self._adapter.upload_artifact(
                    json.dumps(trace, sort_keys=True, default=str).encode("utf-8"),
                    kind=ArtifactKind.TRACE,
                    scenario_key=scenario.scenario_key,
                )
            raise wrapped from exc
        finally:
            sealing.set()
            try:
                if hasattr(wrapper, "aclose"):
                    await _within_stop_bound(
                        self._context.stop_requested, wrapper.aclose()
                    )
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
        calls = tuple(transcript.calls) or tuple(target.received)
        capture_failed = False
        if pg_endpoint is not None:
            try:
                world_calls = (
                    collect_tool_trace_calls(
                        runtime, strict=True, call_execution_id=call_execution_id
                    )
                    if call_execution_id
                    else collect_tool_trace_calls(runtime, strict=True)
                )
            except ToolCaptureFailed as exc:
                logger.warning(
                    "http chat tool capture failed for %s: %s", scenario.scenario_key, exc
                )
                if exc.calls:
                    calls = tuple(exc.calls)
                elif calls:
                    capture_failed = True
            else:
                if world_calls:
                    calls = world_calls

        await _upload_tool_trace(
            self._adapter,
            calls,
            scenario_key=scenario.scenario_key,
            binding=None,
            **({"call_execution_id": call_execution_id} if call_execution_id else {}),
        )
        outcome = CallOutcome(
            calls=calls,
            tool_capture_failed=capture_failed,
            unmeasured=(),
            evidence_collected=not capture_failed,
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


__all__ = ["HttpChatCallRunner"]
