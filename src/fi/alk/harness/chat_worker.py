"""Isolate chat model sessions and generated tool handlers from other leased worlds."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
import select
import socket
import sys
import threading
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from .backends import GOOGLE_ADK_APPROVAL_ENV
from .bundle_v2 import EvidenceSeam
from .call_runner import ArtifactUploader, CallRunnerContext
from .chat_call_runner import _check_text_usage, handler_child_for
from .handler_child import HandlerChannel
from fi.simulate.runtime.failures import PROVIDER_THROTTLE_STATUS_CODES

from .hosted_scheduler import (
    USER_CANCELED,
    CallAborted,
    CallCancelled,
    CallOutcome,
    ProviderRateLimitedError,
    ProviderThrottleCallback,
    Scenario,
    World,
    bind_provider_throttle_callback,
    call_sealed,
    current_provider_throttle_callback,
    notify_provider_throttled,
)
from .isolated_process import (
    CHANNEL_FD_ENV,
    MAX_CHANNEL_MESSAGE_BYTES,
    IsolatedWorkerError,
    encode_message,
    receive_message,
    run_json_worker,
    run_worker,
    send_message,
    stop_requested,
)
from .outbound import (
    SCENARIO_TURN_MAX_TOOL_CALLS,
    SCENARIO_TURN_PARTICIPANT_MAX_CHARS,
    ArtifactKind,
    ScenarioTurnRole,
    _LOG_TRUNCATION_MARKER,
)
from .privilege import IsolationMode, isolation_mode
from .process_runtime import EnvironmentRuntime, _allowlisted_ambient_env
from .usage import simulator_funding
from .world.runtime import Call

logger = logging.getLogger(__name__)

# Model configuration only: no platform callback capability or source-fetch credential.
_CHAT_ENV = frozenset(
    {
        # Platform-owned model gateway credentials are simulator configuration,
        # not target-agent or callback credentials.  The isolated worker needs
        # them when the Claude SDK wire protocol is routed to a non-Claude model.
        "AGENTCC_API_KEY",
        "AGENTCC_BASE_URL",
        "ALK_CLAUDE_GATEWAY_API_KEY",
        "ALK_CLAUDE_GATEWAY_URL",
        "ALK_HARNESS",
        GOOGLE_ADK_APPROVAL_ENV,
        "ALK_HARNESS_MODEL",
        "ALK_HARNESS_THINKING",
        "ALK_VERTEX_LOCATION",
        "ALK_CHAT_TARGET_TIMEOUT_SECONDS",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GOOGLE_CLOUD_PROJECT",
        "GOOGLE_CLOUD_LOCATION",
        "GOOGLE_GENAI_USE_VERTEXAI",
        "GOOGLE_API_KEY",
        "GEMINI_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_VERTEX_PROJECT_ID",
        "CLOUD_ML_REGION",
        "ALK_STAGE_IDLE_TIMEOUT_SECONDS",
        "ALK_STAGE_IDLE_RETRIES",
        # Not a credential: it tells the worker's usage records who pays for the simulator.
        "ALK_SIMULATOR_FUNDING",
    }
)


def _provider_throttle_server(
    on_throttled: ProviderThrottleCallback | None,
    loop: asyncio.AbstractEventLoop,
) -> Callable[[dict[str, Any]], dict[str, Any]] | None:
    if on_throttled is None:
        return None

    pending_tasks: set[asyncio.Task[None]] = set()

    async def _deliver(provider_name: str, status_code: int, retry_after_s: int) -> None:
        try:
            await on_throttled(provider_name, status_code, retry_after_s)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - pause stays armed on parent loop
            logger.warning(
                "provider_throttled_not_sent provider=%s: %s",
                provider_name,
                type(exc).__name__,
            )

    def _schedule(provider_name: str, status_code: int, retry_after_s: int) -> None:
        task = loop.create_task(_deliver(provider_name, status_code, retry_after_s))
        pending_tasks.add(task)
        task.add_done_callback(pending_tasks.discard)

    def serve(request: dict[str, Any]) -> dict[str, Any]:
        if request.get("op") != "provider_throttled":
            return {}
        provider = request.get("provider")
        status_code = request.get("status_code")
        retry_after_s = request.get("retry_after_s")
        if (
            not isinstance(provider, str)
            or not provider.strip()
            or isinstance(status_code, bool)
            or status_code not in PROVIDER_THROTTLE_STATUS_CODES
            or isinstance(retry_after_s, bool)
            or not isinstance(retry_after_s, int)
        ):
            return {}
        try:
            loop.call_soon_threadsafe(
                _schedule,
                provider.strip().lower(),
                status_code,
                retry_after_s,
            )
        except RuntimeError:
            pass
        return {}

    return serve


def _valid_rate_limit_payload(raw: Any) -> tuple[str, int, int] | None:
    if not isinstance(raw, dict):
        return None
    provider = raw.get("provider")
    status_code = raw.get("status_code")
    retry_after_s = raw.get("retry_after_s")
    if (
        isinstance(provider, str)
        and provider.strip()
        and not isinstance(status_code, bool)
        and status_code in PROVIDER_THROTTLE_STATUS_CODES
        and isinstance(retry_after_s, int)
        and not isinstance(retry_after_s, bool)
    ):
        return provider.strip().lower(), status_code, retry_after_s
    return None


_SCENARIO_TURN_DRAIN_SECONDS = 5.0
_CHAT_TURN_IPC_TIMEOUT_SECONDS = 7.0


class _ScenarioTurnBridge:
    """Non-blocking parent-side receiver for isolated chat worker turns.

    `isolated_process._serve` invokes `serve()` on the default thread executor.
    Handing off payloads with `call_soon_threadsafe` avoids holding an executor
    thread while waiting on `scenario_turn` (which itself spools via `to_thread`),
    eliminating nested-executor stalls under parallel isolated chat trials.
    """

    def __init__(
        self,
        scenario_turn: Callable[[Mapping[str, Any]], Awaitable[None]],
        scenario_key: str,
        loop: asyncio.AbstractEventLoop,
        *,
        drain_timeout_seconds: float = _SCENARIO_TURN_DRAIN_SECONDS,
    ) -> None:
        self._scenario_turn = scenario_turn
        self._scenario_key = scenario_key
        self._loop = loop
        self._drain_timeout_seconds = drain_timeout_seconds
        self._queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self._worker: asyncio.Task[None] | None = None
        self._closed = False

    def _enqueue_on_loop(self, payload: dict[str, Any]) -> None:
        if self._closed:
            return
        self._queue.put_nowait(payload)
        if self._worker is None or self._worker.done():
            self._worker = self._loop.create_task(self._drain_loop())

    async def _drain_loop(self) -> None:
        while True:
            payload = await self._queue.get()
            if payload is None:
                return
            try:
                await self._scenario_turn(payload)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - best-effort telemetry, never fails the call
                logger.warning(
                    "scenario_turn_not_sent scenario=%s: %s",
                    self._scenario_key,
                    type(exc).__name__,
                )

    def serve(self, request: dict[str, Any]) -> dict[str, Any]:
        seq = request.get("seq")
        reply: dict[str, Any] = {"seq": seq} if isinstance(seq, int) else {}
        payload = request.get("payload")
        if request.get("op") != "scenario_turn" or not isinstance(payload, dict):
            return reply
        # Pin scenario_key in the parent so a worker cannot emit turns for another trial.
        bound_payload = {**payload, "scenario_key": self._scenario_key}
        try:
            self._loop.call_soon_threadsafe(self._enqueue_on_loop, bound_payload)
        except RuntimeError:
            return reply
        return reply

    async def drain(self) -> None:
        current = asyncio.current_task()
        if current is not None and getattr(current, "cancelling", lambda: 0)() > 0:
            self._closed = True
            if self._worker is not None and not self._worker.done():
                self._worker.cancel()
                with contextlib.suppress(BaseException):
                    await self._worker
            return
        # Flush any `call_soon_threadsafe` enqueues scheduled just before the channel closed.
        await asyncio.sleep(0)
        self._closed = True
        if self._worker is None or self._worker.done():
            return
        self._queue.put_nowait(None)
        try:
            await asyncio.wait_for(self._worker, timeout=self._drain_timeout_seconds)
        except asyncio.CancelledError:
            if not self._worker.done():
                self._worker.cancel()
                with contextlib.suppress(BaseException):
                    await self._worker
            raise
        except Exception as exc:  # noqa: BLE001 - best-effort drain never fails a trial
            if not self._worker.done():
                self._worker.cancel()
                with contextlib.suppress(BaseException):
                    await self._worker
            logger.warning(
                "scenario_turn_bridge_drain_failed scenario=%s: %s",
                self._scenario_key,
                type(exc).__name__,
            )


_VALID_TURN_ROLES = frozenset(role.value for role in ScenarioTurnRole)
_TOOL_CALL_ID_MAX_CHARS = 128
_TOOL_CALL_NAME_MAX_CHARS = 255


def _encode_turn_frame(seq: int, payload: Mapping[str, Any]) -> bytes:
    return encode_message({"op": "scenario_turn", "seq": seq, "payload": dict(payload)})


def _json_str_bytes(value: str) -> int:
    return len(json.dumps(value))


def _fallback_participant(payload: Mapping[str, Any]) -> str:
    role = payload.get("role")
    if isinstance(role, str) and role in _VALID_TURN_ROLES:
        return role
    return ""


def _safe_turn_index(payload: Mapping[str, Any]) -> int:
    turn = payload.get("turn")
    if isinstance(turn, int) and not isinstance(turn, bool) and turn >= 0:
        return turn
    return 0


def _replace_oversized_metadata(
    bounded: dict[str, Any],
    tool_calls: list[Any],
    *,
    top_budget: int,
    call_id_budget: int,
    call_name_budget: int,
) -> bool:
    changed = False
    participant = bounded.get("participant")
    if isinstance(participant, str) and _json_str_bytes(participant) > top_budget:
        bounded["participant"] = _fallback_participant(bounded)
        changed = True
    handoff = bounded.get("handoff")
    if isinstance(handoff, Mapping):
        updated_handoff = dict(handoff)
        handoff_changed = False
        for key in ("from", "to"):
            party = updated_handoff.get(key)
            if isinstance(party, str) and _json_str_bytes(party) > top_budget:
                updated_handoff[key] = "unknown"
                handoff_changed = True
        if handoff_changed:
            bounded["handoff"] = updated_handoff
            changed = True
    turn_index = _safe_turn_index(bounded)
    for index, entry in enumerate(tool_calls):
        if not isinstance(entry, dict):
            continue
        call_id = entry.get("id")
        if isinstance(call_id, str) and _json_str_bytes(call_id) > call_id_budget:
            fallback_id = f"call-{turn_index}-{index}"
            entry["id"] = (
                fallback_id
                if len(fallback_id) <= _TOOL_CALL_ID_MAX_CHARS
                else f"call-{index}"
            )
            changed = True
        name = entry.get("name")
        if isinstance(name, str) and _json_str_bytes(name) > call_name_budget:
            entry["name"] = "tool"
            changed = True
    return changed


def _shrink_oversized_turn_payload(
    seq: int, payload: Mapping[str, Any], *, max_bytes: int
) -> bytes | None:
    """Fit an oversized turn into `max_bytes` using wholesale replacements only.

    Never slices unredacted strings mid-value so arbitrary-length parent-only secrets
    can never leak a prefix across an IPC boundary.
    """
    bounded: dict[str, Any] = dict(payload)
    bounded["truncated"] = True
    raw_tool_calls = bounded.get("tool_calls")
    if isinstance(raw_tool_calls, list):
        sliced_list = len(raw_tool_calls) > SCENARIO_TURN_MAX_TOOL_CALLS
        tool_calls: list[Any] = [
            dict(entry) if isinstance(entry, Mapping) else entry
            for entry in raw_tool_calls[:SCENARIO_TURN_MAX_TOOL_CALLS]
        ]
        bounded["tool_calls"] = tool_calls
        if sliced_list:
            encoded = _encode_turn_frame(seq, bounded)
            if len(encoded) <= max_bytes:
                return encoded
    else:
        tool_calls = []

    if tool_calls:
        per_preview_budget = max(256, max_bytes // (4 * len(tool_calls)))
        changed = False
        for entry in tool_calls:
            if not isinstance(entry, dict):
                continue
            for key in ("args_preview", "result_preview"):
                raw_preview = entry.get(key)
                if (
                    isinstance(raw_preview, str)
                    and raw_preview
                    and _json_str_bytes(raw_preview) > per_preview_budget
                ):
                    entry[key] = _LOG_TRUNCATION_MARKER
                    changed = True
        if changed:
            encoded = _encode_turn_frame(seq, bounded)
            if len(encoded) <= max_bytes:
                return encoded

    per_call_meta_budget = max(512, max_bytes // (8 * max(len(tool_calls), 1)))
    if _replace_oversized_metadata(
        bounded,
        tool_calls,
        top_budget=max(512, max_bytes // 16),
        call_id_budget=per_call_meta_budget,
        call_name_budget=per_call_meta_budget,
    ):
        encoded = _encode_turn_frame(seq, bounded)
        if len(encoded) <= max_bytes:
            return encoded

    text = bounded.get("text")
    text_budget = max(1024, max_bytes // 4)
    if isinstance(text, str) and text and _json_str_bytes(text) > text_budget:
        bounded["text"] = _LOG_TRUNCATION_MARKER
        encoded = _encode_turn_frame(seq, bounded)
        if len(encoded) <= max_bytes:
            return encoded

    if tool_calls:
        changed = False
        for entry in tool_calls:
            if not isinstance(entry, dict):
                continue
            for key in ("args_preview", "result_preview"):
                raw_preview = entry.get(key)
                if (
                    isinstance(raw_preview, str)
                    and raw_preview
                    and raw_preview != _LOG_TRUNCATION_MARKER
                ):
                    entry[key] = _LOG_TRUNCATION_MARKER
                    changed = True
        if changed:
            encoded = _encode_turn_frame(seq, bounded)
            if len(encoded) <= max_bytes:
                return encoded

    text = bounded.get("text")
    if isinstance(text, str) and text and text != _LOG_TRUNCATION_MARKER:
        bounded["text"] = _LOG_TRUNCATION_MARKER
        encoded = _encode_turn_frame(seq, bounded)
        if len(encoded) <= max_bytes:
            return encoded

    if _replace_oversized_metadata(
        bounded,
        tool_calls,
        top_budget=SCENARIO_TURN_PARTICIPANT_MAX_CHARS,
        call_id_budget=_TOOL_CALL_ID_MAX_CHARS,
        call_name_budget=_TOOL_CALL_NAME_MAX_CHARS,
    ):
        encoded = _encode_turn_frame(seq, bounded)
        if len(encoded) <= max_bytes:
            return encoded

    if tool_calls:
        for entry in tool_calls:
            if not isinstance(entry, dict):
                continue
            for key in ("args_preview", "result_preview"):
                if isinstance(entry.get(key), str):
                    entry[key] = ""
        encoded = _encode_turn_frame(seq, bounded)
        if len(encoded) <= max_bytes:
            return encoded

        low, high = 0, len(tool_calls)
        best_encoded: bytes | None = None
        best_prefix: list[Any] = []
        while low <= high:
            mid = (low + high) // 2
            candidate_calls = tool_calls[:mid]
            candidate_encoded = _encode_turn_frame(
                seq, {**bounded, "tool_calls": candidate_calls}
            )
            if len(candidate_encoded) <= max_bytes:
                best_prefix = candidate_calls
                best_encoded = candidate_encoded
                low = mid + 1
            else:
                high = mid - 1
        bounded["tool_calls"] = best_prefix
        if best_encoded is not None:
            return best_encoded

    if isinstance(bounded.get("text"), str) and bounded["text"]:
        bounded["text"] = ""
    if isinstance(bounded.get("participant"), str):
        bounded["participant"] = _fallback_participant(bounded)
    if isinstance(bounded.get("handoff"), Mapping):
        bounded["handoff"] = {"from": "unknown", "to": "unknown"}
    if isinstance(bounded.get("scenario_key"), str):
        bounded["scenario_key"] = ""
    encoded = _encode_turn_frame(seq, bounded)
    if len(encoded) <= max_bytes:
        return encoded
    return None


def _fit_turn_payload_for_ipc(
    seq: int,
    payload: Mapping[str, Any],
    *,
    max_bytes: int = MAX_CHANNEL_MESSAGE_BYTES,
) -> bytes | None:
    encoded = _encode_turn_frame(seq, payload)
    if len(encoded) <= max_bytes:
        return encoded
    original_bytes = len(encoded)
    fitted = _shrink_oversized_turn_payload(seq, payload, max_bytes=max_bytes)
    if fitted is None:
        logger.warning("chat_worker_turn_payload_too_large bytes=%s", original_bytes)
        return None
    logger.warning(
        "chat_worker_turn_payload_truncated_for_ipc original_bytes=%s fitted_bytes=%s",
        original_bytes,
        len(fitted),
    )
    return fitted


class _ChatTurnAnnouncer:
    """Forwards `scenario_turn` payloads from an isolated chat worker to its parent."""

    def __init__(
        self, fd: int, *, timeout_seconds: float = _CHAT_TURN_IPC_TIMEOUT_SECONDS
    ) -> None:
        self._channel = socket.socket(fileno=fd)
        self._channel.settimeout(timeout_seconds)
        self._timeout_seconds = timeout_seconds
        self._lock = threading.Lock()
        self._next_seq = 0
        self._broken = False

    def _wait_for_ack(self, expected_seq: int) -> None:
        deadline = time.monotonic() + self._timeout_seconds
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                logger.warning("chat_worker_turn_ack_timeout seq=%s", expected_seq)
                return
            readable, _, _ = select.select([self._channel], [], [], remaining)
            if not readable:
                logger.warning("chat_worker_turn_ack_timeout seq=%s", expected_seq)
                return
            reply = receive_message(self._channel, limit=MAX_CHANNEL_MESSAGE_BYTES)
            reply_seq = reply.get("seq")
            if not isinstance(reply_seq, int) or reply_seq >= expected_seq:
                return

    def _send_sync(self, payload: Mapping[str, Any]) -> None:
        with self._lock:
            if self._broken:
                return
            seq = self._next_seq
            self._next_seq += 1
            try:
                encoded = _fit_turn_payload_for_ipc(
                    seq, payload, max_bytes=MAX_CHANNEL_MESSAGE_BYTES
                )
            except Exception as exc:  # noqa: BLE001 - best-effort telemetry, never fails the call
                logger.warning(
                    "chat_worker_turn_encode_failed: %s", type(exc).__name__
                )
                return
            if encoded is None:
                return
            try:
                send_message(self._channel, encoded)
                self._wait_for_ack(seq)
            except Exception as exc:  # noqa: BLE001 - best-effort telemetry, never fails the call
                self._broken = True
                logger.warning(
                    "chat_worker_turn_channel_failed: %s", type(exc).__name__
                )

    async def __call__(self, payload: Mapping[str, Any]) -> None:
        if self._broken:
            return
        loop = asyncio.get_running_loop()
        answered: asyncio.Future[None] = loop.create_future()

        def settle() -> None:
            if not answered.done():
                answered.set_result(None)

        def run() -> None:
            try:
                self._send_sync(payload)
            finally:
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(settle)

        threading.Thread(target=run, name="chat-turn-announcer", daemon=True).start()
        await answered

    def _send_provider_throttled_sync(
        self, provider: str, status_code: int, retry_after_s: int
    ) -> None:
        with self._lock:
            if self._broken:
                return
            try:
                encoded = encode_message(
                    {
                        "op": "provider_throttled",
                        "provider": provider,
                        "status_code": status_code,
                        "retry_after_s": retry_after_s,
                    }
                )
                send_message(self._channel, encoded)
                deadline = time.monotonic() + self._timeout_seconds
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return
                    readable, _, _ = select.select([self._channel], [], [], remaining)
                    if not readable:
                        return
                    reply = receive_message(
                        self._channel, limit=MAX_CHANNEL_MESSAGE_BYTES
                    )
                    if not isinstance(reply.get("seq"), int):
                        return
            except Exception as exc:  # noqa: BLE001 - best-effort early signal
                self._broken = True
                logger.warning(
                    "chat_worker_throttle_channel_failed: %s", type(exc).__name__
                )

    async def send_provider_throttled(
        self, provider: str, status_code: int, retry_after_s: int
    ) -> None:
        if self._broken:
            return
        loop = asyncio.get_running_loop()
        answered: asyncio.Future[None] = loop.create_future()

        def settle() -> None:
            if not answered.done():
                answered.set_result(None)

        def run() -> None:
            try:
                self._send_provider_throttled_sync(provider, status_code, retry_after_s)
            finally:
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(settle)

        threading.Thread(
            target=run, name="chat-throttle-announcer", daemon=True
        ).start()
        await answered

    def close(self) -> None:
        self._broken = True
        with contextlib.suppress(OSError):
            self._channel.shutdown(socket.SHUT_RDWR)
        with self._lock:
            with contextlib.suppress(OSError):
                self._channel.close()



class IsolatedChatCallRunner:
    # A stop reaches the worker, which seals the call it cut; the scheduler gives it the seal bound to do so.
    stops_at_turn_boundary = True

    def __init__(self, adapter: ArtifactUploader, context: CallRunnerContext) -> None:
        from .call_runner import TrialRecords, is_site_bundle, sealed_seed

        self._adapter = adapter
        self._context = context
        self._is_site = is_site_bundle(
            context.bundle_dir, metadata=getattr(context.job, "metadata", None)
        )
        # Each trial runs in a worker of its own, so whether it started from the seed is read here, before its setup.
        self._records = TrialRecords(
            sealed_seed(context.work_directory),
            require_sealed_seed=self._is_site,
        )
        self._reset_ms: dict[int, int] = {}

    @property
    def provider(self) -> str | None:
        job_agent = getattr(self._context.job, "agent", None)
        connector = str(getattr(job_agent, "connector", None) or "").strip().lower()
        return "retell" if connector == "retell_chat" else None

    async def before_setup(
        self, runtime: EnvironmentRuntime, *, reset_ms: int | None = None
    ) -> dict[str, Any] | None:
        """Read the trial's start on its reset world, before the scenario's setup writes."""
        from .call_runner import record_before_setup

        return await record_before_setup(
            self._records, self._reset_ms, runtime, reset_ms=reset_ms
        )

    async def run(
        self,
        scenario: Scenario,
        runtime: EnvironmentRuntime,
        *,
        world: World | None = None,
    ) -> CallOutcome:
        context = self._context
        environ = _allowlisted_ambient_env(dict(os.environ))
        environ.update(
            {key: value for key, value in os.environ.items() if key in _CHAT_ENV}
        )
        environ.update(
            {
                key: value
                for key, value in context.simulator_provider_secret_values.items()
                if key in _CHAT_ENV
            }
        )
        # The reporter cannot cross into the worker: the plan is checked here, and what the
        # worker's call used is recorded here.
        funding = simulator_funding()
        await _check_text_usage(context.usage_reporter, funding)
        mode = isolation_mode()
        # Under per-user isolation the tool handlers, and the agent code they import, run in a
        # child of their own; the worker gets its socket and never the source.
        startup = asyncio.create_task(asyncio.to_thread(handler_child_for, context, runtime))
        try:
            handlers = await asyncio.shield(startup)
        except asyncio.CancelledError:
            # Cancelling this call cannot stop the thread. Retain ownership even if
            # another cancellation arrives while waiting to close its child.
            while not startup.done():
                try:
                    await asyncio.wait({startup})
                except asyncio.CancelledError:
                    continue
            if not startup.cancelled() and startup.exception() is None:
                handlers = startup.result()
                if handlers is not None:
                    handlers.close()
            raise
        early_throttle_signaled = False
        parent_on_throttled = current_provider_throttle_callback()

        async def forward_worker_throttle(
            provider: str, status_code: int, retry_after_s: int
        ) -> None:
            nonlocal early_throttle_signaled
            early_throttle_signaled = True
            assert parent_on_throttled is not None
            await parent_on_throttled(provider, status_code, retry_after_s)  # type: ignore[arg-type]

        loop = asyncio.get_running_loop()
        throttle_server = _provider_throttle_server(
            forward_worker_throttle if parent_on_throttled is not None else None,
            loop,
        )
        turn_bridge = (
            _ScenarioTurnBridge(
                context.scenario_turn,
                scenario.scenario_key,
                loop,
            )
            if context.scenario_turn is not None
            else None
        )
        try:
            handler_fd = handlers.sock.fileno() if handlers is not None else None
            worker_kwargs: dict[str, Any] = {
                "environ": environ,
                "work_directory": context.work_directory / "chat-workers",
                "stop_requested": context.stop_requested,
                "pass_fds": (handler_fd,) if handler_fd is not None else (),
            }
            if throttle_server is not None and turn_bridge is not None:

                def _combined_serve(request: dict[str, Any]) -> dict[str, Any]:
                    if request.get("op") == "provider_throttled":
                        return throttle_server(request)
                    return turn_bridge.serve(request)

                worker_kwargs["serve"] = _combined_serve
            elif throttle_server is not None:
                worker_kwargs["serve"] = throttle_server
            elif turn_bridge is not None:
                worker_kwargs["serve"] = turn_bridge.serve
            start_state = self._records.start_of(id(runtime))
            reset_ms = self._reset_ms.pop(id(runtime), None)
            if (
                isinstance(start_state, dict)
                and reset_ms is not None
                and "reset_ms" not in start_state
            ):
                start_state = {**start_state, "reset_ms": reset_ms}
            result = await run_json_worker(
                "fi.alk.harness.chat_worker",
                {
                    "job": context.job.model_dump(mode="json"),
                    "bundle_dir": str(context.bundle_dir),
                    "work_directory": str(context.work_directory),
                    "source_directory": str(context.source_directory)
                    if context.source_directory and mode is not IsolationMode.PER_USER
                    else None,
                    "process_isolation": mode.value,
                    "handler_fd": handler_fd,
                    "target_secrets": dict(context.target_provider_secret_values),
                    "local_auth_values": dict(runtime._local_auth_values),
                    "attempt_number": context.attempt_number,
                    "evidence_seam": context.evidence_seam.value if context.evidence_seam else None,
                    "runtime": runtime.model_dump(mode="json"),
                    "scenario_key": scenario.scenario_key,
                    "source_scenario_key": getattr(
                        scenario, "source_scenario_key", None
                    ),
                    "scenario_id": scenario.scenario_id,
                    "start": start_state,
                },
                **worker_kwargs,
            )
        except IsolatedWorkerError:
            if not context.stop_requested():
                raise
            # Stopped before the worker could seal anything: it was still starting, or failed on the way out.
            raise CallCancelled() from None
        finally:
            # This side's copy of the socket goes with the child, once the worker is done.
            if handlers is not None:
                handlers.close()
            if turn_bridge is not None:
                await turn_bridge.drain()
        # The worker sealed the call: what follows delivers it, and a stop no longer cuts that.
        call_sealed()
        if "error" in result and not early_throttle_signaled:
            fallback_rate_limit = _valid_rate_limit_payload(result.get("rate_limit"))
            if fallback_rate_limit is not None:
                provider_name, status_code, retry_after_s = fallback_rate_limit
                await notify_provider_throttled(
                    provider=provider_name,
                    status_code=status_code,  # type: ignore[arg-type]
                    retry_after_s=retry_after_s,
                )
        await _record_worker_usage(context.usage_reporter, result.get("usage") or [], funding)
        artifact_ids = {}
        artifacts = list(result.get("artifacts", []))
        # A transcript names the trial's end state by the worker's own id, so the end state is stored before it.
        ends = [one for one in artifacts if one["kind"] == ArtifactKind.WORLD_STATE.value]
        for artifact in ends + [one for one in artifacts if one not in ends]:
            data = base64.b64decode(artifact["data"], validate=True)
            if artifact["kind"] == "transcript":
                data = _with_stored_end_state(data, artifact_ids)
            artifact_ids[artifact["id"]] = await self._adapter.upload_artifact(
                data,
                kind=ArtifactKind(artifact["kind"]),
                scenario_key=scenario.scenario_key,
            )
        raw_outcome = result.get("partial") if "error" in result else result["outcome"]
        outcome = None
        if raw_outcome is not None:
            raw_outcome["calls"] = tuple(Call(**call) for call in raw_outcome["calls"])
            raw_outcome["recording_artifacts"] = tuple(
                artifact_ids[item]
                for item in raw_outcome.get("recording_artifacts", [])
            )
            raw_outcome["transcript_artifact"] = artifact_ids.get(
                raw_outcome["transcript_artifact"]
            )
            outcome = CallOutcome(**raw_outcome)
        if result.get("error_code") == USER_CANCELED:
            # The worker sealed the call the person stopped: what it kept goes with the stop.
            raise CallCancelled(partial=outcome)
        if "error" in result:
            rate_limit = _valid_rate_limit_payload(result.get("rate_limit"))
            if rate_limit is not None:
                provider_name, status_code, retry_after_s = rate_limit
                raise ProviderRateLimitedError(
                    f"chat_worker_failed: {result['error']}",
                    provider=provider_name,
                    status_code=status_code,  # type: ignore[arg-type]
                    retry_after_s=retry_after_s,
                    partial=outcome,
                )
            raise CallAborted(
                f"chat_worker_failed: {result['error']}",
                marker=result.get("error_marker"),
                code=result.get("error_code") or "call_failed",
                partial=outcome,
            )
        return outcome


def _with_stored_end_state(data: bytes, artifact_ids: dict[str, Any]) -> bytes:
    """A transcript whose World changes name the end state by the worker's id, naming it by the id it was stored
    under instead; any other transcript is returned as it was."""
    try:
        document = json.loads(data)
    except ValueError:
        return data
    world = document.get("world_actors") if isinstance(document, dict) else None
    local = world.get("end_state_artifact") if isinstance(world, dict) else None
    if local is None:
        return data
    stored = artifact_ids.get(str(local))
    if stored:
        world["end_state_artifact"] = stored
    else:
        world.pop("end_state_artifact", None)
    return json.dumps(document, sort_keys=True, default=str).encode("utf-8")


async def _record_worker_usage(
    reporter: Any, records: list[dict[str, Any]], funding: str
) -> None:
    """Record what the worker's call used, under the funding this process decided."""
    if reporter is None:
        return
    for facts in records:
        try:
            await asyncio.to_thread(
                reporter.record,
                **{
                    **facts,
                    "funding": funding,
                    "occurred_at": datetime.fromisoformat(facts["occurred_at"]),
                },
            )
        except Exception:  # noqa: BLE001 - a metering failure must not hide the call's result
            logger.exception(
                "Could not record hosted text usage for scenario %s",
                facts.get("scenario_key"),
            )


class _UsageCollector:
    """The worker's usage reporter: it keeps each record for the parent to make.

    The parent checked the plan before it started the worker, so ``check`` passes."""

    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    def check(self, _action: str) -> None:
        return

    def record(self, **facts: Any) -> None:
        self.records.append({**facts, "occurred_at": facts["occurred_at"].isoformat()})




class _ArtifactCollector:
    def __init__(self) -> None:
        self.artifacts: list[dict[str, Any]] = []

    async def upload_artifact(
        self, data: bytes, *, kind: ArtifactKind, **_kwargs: Any
    ) -> str:
        identifier = str(len(self.artifacts))
        self.artifacts.append(
            {
                "id": identifier,
                "kind": kind.value,
                "data": base64.b64encode(data).decode("ascii"),
            }
        )
        return identifier


async def main() -> None:
    from .chat_call_runner import HostedChatCallRunner
    from .hosted_agent import CONNECTOR as HOSTED_AGENT
    from .hosted_agent import HostedAgentCallRunner
    from .job import HarnessJob
    from .retell_chat_call_runner import RetellChatCallRunner

    payload = json.load(sys.stdin)
    collector = _ArtifactCollector()
    usage = _UsageCollector()
    announcer: _ChatTurnAnnouncer | None = None
    throttle_token = None
    if channel_fd_raw := os.environ.get(CHANNEL_FD_ENV):
        try:
            announcer = _ChatTurnAnnouncer(int(channel_fd_raw))
            throttle_token = bind_provider_throttle_callback(
                announcer.send_provider_throttled
            )
        except (ValueError, OSError) as exc:
            logger.warning("chat_worker_turn_channel_unavailable: %s", type(exc).__name__)
    try:
        isolated = payload.get("process_isolation") == IsolationMode.PER_USER.value
        runtime_meta = payload["runtime"].get("metadata", {})
        native = runtime_meta.get("observation_mode") == "native"
        # Public benchmark worlds execute all world tools in TauWorldToolServer /
        # benchmark_mcp_proxy (never inside this worker process), so no handler child exists.
        benchmark_world = isinstance(runtime_meta.get("benchmark_observation"), dict)
        if isolated and (
            payload.get("source_directory")
            or (payload.get("handler_fd") is None and not native and not benchmark_world)
        ):
            # The tool handlers, and the agent's code they import, run only in their handler
            # child; this process never runs them as the harness.
            raise CallAborted(
                "chat_worker_refused: per-user isolation runs tool handlers only in their child",
                code="call_failed",
            )
        handler_fd = payload.get("handler_fd")
        job = HarnessJob.model_validate(payload["job"])
        context = CallRunnerContext(
            job=job,
            bundle_dir=Path(payload["bundle_dir"]),
            work_directory=Path(payload["work_directory"]),
            evidence_seam=EvidenceSeam(payload["evidence_seam"]) if payload.get("evidence_seam") else None,
            target_provider_secret_values=payload["target_secrets"],
            attempt_number=payload["attempt_number"],
            source_directory=Path(payload["source_directory"])
            if payload["source_directory"]
            else None,
            usage_reporter=usage,  # type: ignore[arg-type]
            stop_requested=stop_requested,
            handler_channel=HandlerChannel(socket.socket(fileno=handler_fd))
            if handler_fd is not None
            else None,
            scenario_turn=announcer,
        )
        runner_type = {
            "retell_chat": RetellChatCallRunner,
            HOSTED_AGENT: HostedAgentCallRunner,
        }.get(job.agent.connector, HostedChatCallRunner)
        runtime = EnvironmentRuntime.model_validate(payload["runtime"])
        runtime._local_auth_values = dict(payload.get("local_auth_values", {}))
        runner = runner_type(collector, context)
        started = payload.get("start")
        if isinstance(started, dict) and isinstance(runner, HostedChatCallRunner):
            runner.started_before_setup(runtime, started)
        outcome = await runner.run(
            SimpleNamespace(
                scenario_key=payload["scenario_key"],
                source_scenario_key=payload.get("source_scenario_key"),
                scenario_id=payload["scenario_id"],
            ),
            runtime,
        )
        result = {"outcome": asdict(outcome), "artifacts": collector.artifacts}
    except CallAborted as exc:
        # CallAborted messages and structured failure fields are already designed for
        # result receipts. Preserve them across the worker boundary; returning only the
        # exception class made every chat failure indistinguishable and discarded useful
        # retry/attribution codes. Arbitrary exceptions remain type-only below.
        result = {
            "error": str(exc),
            "error_code": exc.code,
            "error_marker": exc.marker,
        }
        if isinstance(exc, ProviderRateLimitedError):
            result["rate_limit"] = {
                "provider": exc.provider,
                "status_code": exc.status_code,
                "retry_after_s": exc.retry_after_s,
            }
        if exc.partial is not None:
            result["partial"] = asdict(exc.partial)
        if collector.artifacts:
            result["artifacts"] = collector.artifacts
    except asyncio.CancelledError:
        if not stop_requested():
            raise
        # Stopped outside the conversation (before it began, or while sealing): nothing sealed to return.
        result = {"error": USER_CANCELED, "error_code": USER_CANCELED}
    except Exception as exc:  # noqa: BLE001 - return a secret-safe worker failure
        result = {"error": type(exc).__name__}
    finally:
        if throttle_token is not None:
            throttle_token.var.reset(throttle_token)
        if announcer is not None:
            announcer.close()
    result["usage"] = usage.records
    fd = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(result, stream, default=str)


if __name__ == "__main__":
    run_worker(main, cancel_on_stop=True)
