"""Per-turn `scenario_turn` emission for hosted chat call runners."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from .outbound import (
    SCENARIO_TURN_MAX_TOOL_CALLS,
    ScenarioTurnRole,
    ScenarioTurnToolCallStatus,
    _SHORTEST_REDACTABLE_SECRET,
    _USERINFO_PATTERN,
    _mask_userinfo,
)
from .run.conversation import Exchange
from .tool_trace_stream import (
    DEFAULT_LIVE_TRACE_POLL_INTERVAL_SECONDS,
    CompositeToolTraceTailer,
    LiveTraceEvent,
    _canonical_args_signature,
    _normalize_name_key,
    build_trace_turn_payload,
    group_trace_events_for_turns,
    has_reliable_call_id,
    is_redundant_tool_status,
    merge_voice_turn_tool_calls,
    parse_tool_call_status,
    serialize_preview,
)

if TYPE_CHECKING:
    from .call_runner import CallRunnerContext

logger = logging.getLogger(__name__)

_TURN_DRAIN_TIMEOUT_SECONDS = 5.0
_FINAL_TRACE_POLL_TIMEOUT_SECONDS = 0.5

_SPEAKER_TO_ROLE: dict[str, ScenarioTurnRole] = {
    "customer": ScenarioTurnRole.CALLER,
    "agent": ScenarioTurnRole.AGENT,
    "actor": ScenarioTurnRole.CALLER,
    "task": ScenarioTurnRole.SYSTEM,
}


def _mask_local_text(value: str, secret_values: tuple[str, ...]) -> str:
    """Linear-time local secret and URL-userinfo masking without cutting the string.

    Never truncates strings in the worker so full declared-secret redaction in the parent
    (`OutboundAdapter.scenario_turn` / `build_event_record`) always sees every secret whole.
    """
    cleaned = value
    for secret in secret_values:
        if len(secret) >= _SHORTEST_REDACTABLE_SECRET:
            cleaned = cleaned.replace(secret, "***")
    if "://" in cleaned:
        cleaned = _USERINFO_PATTERN.sub(_mask_userinfo, cleaned)
    return cleaned


def _serialize_preview(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, sort_keys=True, default=str, ensure_ascii=False)
    except Exception:  # noqa: BLE001 - best-effort preview serialization
        return str(value)


def _extract_explicit_call_id(call: Any) -> str:
    runtime_ids = getattr(call, "runtime_ids", None)
    if not isinstance(runtime_ids, Mapping):
        return ""
    return str(
        runtime_ids.get("call_id")
        or runtime_ids.get("tool_call_id")
        or runtime_ids.get("event_id")
        or runtime_ids.get("action_id")
        or ""
    ).strip()


def _call_status(call: Any) -> ScenarioTurnToolCallStatus:
    ok = getattr(call, "ok", True)
    refused = bool(getattr(call, "refused", False))
    error = str(getattr(call, "error", "") or "").strip()
    if ok is False or refused or error:
        return ScenarioTurnToolCallStatus.ERROR
    if ok is None:
        return ScenarioTurnToolCallStatus.PENDING
    return ScenarioTurnToolCallStatus.OK


def _tool_call_payload(
    call: Any,
    *,
    turn: int,
    index: int,
    secret_values: tuple[str, ...],
) -> dict[str, Any]:
    raw_id = _extract_explicit_call_id(call)
    call_id = _mask_local_text(raw_id or f"call-{turn}-{index}", secret_values)
    tool_name = _mask_local_text(
        str(getattr(call, "name", "") or "").strip() or "tool", secret_values
    )
    error = str(getattr(call, "error", "") or "").strip()
    status = _call_status(call)
    started_at = getattr(call, "at", 0.0)
    ended_at = getattr(call, "ended_at", 0.0)
    if (
        isinstance(started_at, (int, float))
        and not isinstance(started_at, bool)
        and isinstance(ended_at, (int, float))
        and not isinstance(ended_at, bool)
        and math.isfinite(started_at)
        and math.isfinite(ended_at)
        and started_at > 0
        and ended_at >= started_at
    ):
        latency_ms: int | None = int(round((ended_at - started_at) * 1000.0))
    else:
        latency_ms = None
    args_preview = _mask_local_text(
        _serialize_preview(getattr(call, "arguments", None)), secret_values
    )
    raw_result_value = (
        error
        if status is ScenarioTurnToolCallStatus.ERROR and error
        else getattr(call, "result", None)
    )
    result_preview = _mask_local_text(
        _serialize_preview(raw_result_value), secret_values
    )
    return {
        "id": call_id,
        "name": tool_name,
        "status": status.value,
        "latency_ms": latency_ms,
        "args_preview": args_preview,
        "result_preview": result_preview,
    }


class ChatTurnEmitter:
    """Best-effort, strictly-ordered per-turn `scenario_turn` emitter for chat runs.

    `on_exchange` is synchronous inside `converse`, so turn indices and monotonic offsets
    are captured immediately while async delivery runs sequentially on a queue worker.
    Strings are never truncated before parent declared-secret redaction so secrets of any
    length straddling contract cut boundaries never leak prefixes.
    """

    def __init__(
        self,
        *,
        scenario_key: str,
        emit: Callable[[Mapping[str, Any]], Awaitable[None]],
        agent_name: str = "agent",
        secret_values: Sequence[str] = (),
        world_calls: Sequence[Any] | None = None,
        monotonic_clock: Callable[[], float] = time.monotonic,
        drain_timeout_seconds: float = _TURN_DRAIN_TIMEOUT_SECONDS,
        trace_tailer: CompositeToolTraceTailer | None = None,
        poll_interval_seconds: float | None = DEFAULT_LIVE_TRACE_POLL_INTERVAL_SECONDS,
    ) -> None:
        self._scenario_key = scenario_key
        self._emit = emit
        self._agent_name = agent_name.strip() or "agent"
        self._secret_values = tuple(value for value in secret_values if value)
        self._world_calls = world_calls
        self._seen_calls = len(world_calls) if world_calls is not None else 0
        self._monotonic_clock = monotonic_clock
        try:
            self._started_monotonic = float(monotonic_clock())
        except Exception:  # noqa: BLE001 - best-effort telemetry clock
            self._started_monotonic = 0.0
        self._last_end_ms = 0
        self._next_turn = 0
        self._drain_timeout_seconds = drain_timeout_seconds
        self._trace_tailer = trace_tailer
        self._poll_interval_seconds = poll_interval_seconds
        self._poll_task: asyncio.Task[None] | None = None
        self._emitted_tool_status: dict[str, ScenarioTurnToolCallStatus] = {}
        self._pending_coordinator_trace_events: list[LiveTraceEvent] = []
        self._emitted_trace_signatures: Counter[tuple[str, str, str]] = Counter()
        self._emitted_world_signatures: Counter[tuple[str, str, str]] = Counter()
        self._queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self._worker: asyncio.Task[None] | None = None
        self._closed = False

    def _ensure_worker(self) -> None:
        if self._worker is not None and not self._worker.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._worker = loop.create_task(self._drain_loop())

    async def _drain_loop(self) -> None:
        while True:
            payload = await self._queue.get()
            try:
                if payload is None:
                    return
                await self._emit(payload)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - best-effort telemetry, never aborts a trial
                logger.warning(
                    "scenario_turn_emit_failed scenario=%s turn=%s: %s",
                    self._scenario_key,
                    payload.get("turn") if isinstance(payload, Mapping) else None,
                    type(exc).__name__,
                )
            finally:
                self._queue.task_done()

    def _resolve_role_and_participant(
        self, exchange: Exchange
    ) -> tuple[ScenarioTurnRole, str]:
        speaker = str(getattr(exchange, "speaker", "") or "").strip().lower()
        actor = getattr(exchange, "actor", None)
        if isinstance(actor, Mapping) and (actor.get("name") or actor.get("id")):
            participant = (
                str(actor.get("name") or actor.get("id") or "actor").strip() or "actor"
            )
            return ScenarioTurnRole.CALLER, participant
        role = _SPEAKER_TO_ROLE.get(speaker, ScenarioTurnRole.SYSTEM)
        if role is ScenarioTurnRole.AGENT:
            return role, self._agent_name
        if role is ScenarioTurnRole.CALLER:
            return role, "caller"
        return role, "system"

    def _record_emitted_status(
        self, call_id: str, status: ScenarioTurnToolCallStatus
    ) -> None:
        normalized = call_id.strip()
        if not normalized or not has_reliable_call_id(normalized):
            return
        if is_redundant_tool_status(self._emitted_tool_status.get(normalized), status):
            return
        if (
            normalized not in self._emitted_tool_status
            and len(self._emitted_tool_status) >= 4096
        ):
            oldest = next(iter(self._emitted_tool_status))
            del self._emitted_tool_status[oldest]
        self._emitted_tool_status[normalized] = status

    @staticmethod
    def _tool_signature(
        name: str, arguments: Any, status: ScenarioTurnToolCallStatus
    ) -> tuple[str, str, str] | None:
        if status is ScenarioTurnToolCallStatus.PENDING:
            return None
        normalized_name = _normalize_name_key(name)
        if not normalized_name:
            return None
        args_sig = _canonical_args_signature(serialize_preview(arguments))
        return (normalized_name, args_sig, status.value)

    @staticmethod
    def _increment_signature(
        bucket: Counter[tuple[str, str, str]], sig: tuple[str, str, str] | None
    ) -> None:
        if sig is None:
            return
        if sig not in bucket and len(bucket) >= 4096:
            oldest = next(iter(bucket))
            del bucket[oldest]
        bucket[sig] += 1

    @staticmethod
    def _consume_signature(
        bucket: Counter[tuple[str, str, str]], sig: tuple[str, str, str] | None
    ) -> bool:
        if sig is None:
            return False
        count = bucket.get(sig, 0)
        if count <= 0:
            return False
        if count == 1:
            del bucket[sig]
        else:
            bucket[sig] = count - 1
        return True

    def _filter_trace_events(
        self, events: Sequence[LiveTraceEvent]
    ) -> list[LiveTraceEvent]:
        filtered: list[LiveTraceEvent] = []
        batch_status: dict[str, ScenarioTurnToolCallStatus] = {}
        for event in events:
            reliable = (
                event.explicit_id
                and bool(event.call_id)
                and has_reliable_call_id(event.call_id)
            )
            if not event.is_handoff_only and not event.has_handoff and reliable:
                previous = batch_status.get(
                    event.call_id,
                    self._emitted_tool_status.get(event.call_id),
                )
                if is_redundant_tool_status(previous, event.status):
                    continue
                batch_status[event.call_id] = event.status
            elif (
                not event.is_handoff_only
                and not event.has_handoff
                and event.role is ScenarioTurnRole.AGENT
                and self._world_calls is not None
            ):
                sig = self._tool_signature(event.name, event.arguments, event.status)
                if self._consume_signature(self._emitted_world_signatures, sig):
                    continue
            filtered.append(event)
        return filtered

    def _collect_tool_calls(
        self, role: ScenarioTurnRole, turn: int
    ) -> tuple[
        list[dict[str, Any]],
        bool,
        list[tuple[str, ScenarioTurnToolCallStatus]],
        list[tuple[int, tuple[str, str, str]]],
    ]:
        if self._world_calls is None:
            return [], False, [], []
        total_calls = len(self._world_calls)
        if total_calls < self._seen_calls:
            self._seen_calls = total_calls
        if role is not ScenarioTurnRole.AGENT or total_calls <= self._seen_calls:
            return [], False, [], []
        raw_new_calls = self._world_calls[self._seen_calls : total_calls]
        self._seen_calls = total_calls
        new_calls: list[
            tuple[Any, str, ScenarioTurnToolCallStatus, tuple[str, str, str] | None]
        ] = []
        for call in raw_new_calls:
            explicit_id = _extract_explicit_call_id(call)
            call_status = _call_status(call)
            reliable = bool(explicit_id and has_reliable_call_id(explicit_id))
            if reliable and is_redundant_tool_status(
                self._emitted_tool_status.get(explicit_id),
                call_status,
            ):
                continue
            call_name = str(getattr(call, "name", "") or "").strip() or "tool"
            call_args = getattr(call, "arguments", None)
            sig = self._tool_signature(call_name, call_args, call_status)
            if not reliable and self._consume_signature(
                self._emitted_trace_signatures, sig
            ):
                continue
            new_calls.append(
                (call, explicit_id, call_status, None if reliable else sig)
            )
        if not new_calls:
            return [], False, [], []
        was_truncated = len(new_calls) > SCENARIO_TURN_MAX_TOOL_CALLS
        selected = new_calls[:SCENARIO_TURN_MAX_TOOL_CALLS]
        tool_calls = [
            _tool_call_payload(
                call,
                turn=turn,
                index=index,
                secret_values=self._secret_values,
            )
            for index, (call, _explicit_id, _status, _sig) in enumerate(selected)
        ]
        emitted_pairs = [
            (explicit_id, call_status)
            for _call, explicit_id, call_status, _sig in selected
            if explicit_id and has_reliable_call_id(explicit_id)
        ]
        unmatched_world_sigs = [
            (index, sig)
            for index, (_call, _explicit_id, _status, sig) in enumerate(selected)
            if sig is not None
        ]
        return tool_calls, was_truncated, emitted_pairs, unmatched_world_sigs

    def _elapsed_ms(self) -> int:
        try:
            elapsed = max(0.0, float(self._monotonic_clock() - self._started_monotonic))
        except Exception:  # noqa: BLE001 - best-effort telemetry clock
            elapsed = 0.0
        return int(round(elapsed * 1000.0))

    def emit_trace_events(self, events: Sequence[LiveTraceEvent]) -> None:
        """Enqueue incrementally observed trace, worker handoff, or MCP events in FIFO order."""
        if self._closed or not events:
            return
        try:
            filtered_events = self._filter_trace_events(events)
            if not filtered_events:
                return
            for role, participant, unit_events, handoff in group_trace_events_for_turns(filtered_events):
                elapsed_ms = self._elapsed_ms()
                start_ms = self._last_end_ms
                end_ms = max(start_ms, elapsed_ms)
                self._last_end_ms = end_ms
                turn_index = self._next_turn
                self._next_turn += 1
                payload = build_trace_turn_payload(
                    scenario_key=self._scenario_key,
                    turn=turn_index,
                    role=role,
                    participant=participant,
                    start_ms=start_ms,
                    end_ms=end_ms,
                    events=unit_events,
                    handoff=handoff,
                    secret_values=self._secret_values,
                )
                self._queue.put_nowait(payload)
                for event in unit_events:
                    if event.explicit_id and event.call_id and not event.is_handoff_only:
                        self._record_emitted_status(event.call_id, event.status)
                    if (
                        role is ScenarioTurnRole.AGENT
                        and not event.is_handoff_only
                        and not event.has_handoff
                    ):
                        self._increment_signature(
                            self._emitted_trace_signatures,
                            self._tool_signature(
                                event.name, event.arguments, event.status
                            ),
                        )
            self._ensure_worker()
        except Exception as exc:  # noqa: BLE001 - best-effort telemetry, never aborts a trial
            logger.warning(
                "scenario_turn_trace_emit_failed scenario=%s: %s",
                self._scenario_key,
                type(exc).__name__,
            )

    def record_mcp_tool_call(self, event: LiveTraceEvent) -> None:
        """Emit an incremental MCP client tool invocation (`pending` / `ok` / `error`) live."""
        self.emit_trace_events((event,))

    async def poll_trace_once(self) -> None:
        """Read newly appended file/DB `_alk_tool_trace` records and enqueue them live."""
        if self._closed or self._trace_tailer is None or not self._trace_tailer.has_sources:
            return
        try:
            if self._trace_tailer.has_db_source:
                events = await asyncio.to_thread(self._trace_tailer.poll)
            else:
                events = self._trace_tailer.poll_file()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - best-effort telemetry
            logger.debug(
                "scenario_turn_trace_poll_failed scenario=%s: %s",
                self._scenario_key,
                type(exc).__name__,
            )
            return
        if not events:
            return
        if self._world_calls is None:
            self.emit_trace_events(events)
            return
        emit_now: list[LiveTraceEvent] = []
        for event in events:
            reliable = (
                event.explicit_id
                and bool(event.call_id)
                and has_reliable_call_id(event.call_id)
            )
            if (
                event.role is ScenarioTurnRole.WORKER
                or event.has_handoff
                or event.is_handoff_only
                or reliable
            ):
                emit_now.append(event)
            else:
                if len(self._pending_coordinator_trace_events) < 4096:
                    self._pending_coordinator_trace_events.append(event)
        if emit_now:
            self.emit_trace_events(emit_now)

    async def _poll_loop(self) -> None:
        assert self._poll_interval_seconds is not None
        while not self._closed:
            await asyncio.sleep(self._poll_interval_seconds)
            if self._closed:
                return
            await self.poll_trace_once()

    def start_trace_polling(self) -> None:
        """Start periodic incremental tailing of file/DB tool traces while a trial is active."""
        if (
            self._closed
            or self._trace_tailer is None
            or not self._trace_tailer.has_sources
            or self._poll_interval_seconds is None
            or self._poll_interval_seconds <= 0
        ):
            return
        if self._poll_task is not None and not self._poll_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._poll_task = loop.create_task(self._poll_loop())

    def on_exchange(
        self, exchange: Exchange, *, skip_if_empty: bool = False
    ) -> None:
        if self._closed:
            return
        try:
            role, raw_participant = self._resolve_role_and_participant(exchange)
            coordinator_trace_events: list[LiveTraceEvent] = []
            if role is ScenarioTurnRole.AGENT:
                if self._pending_coordinator_trace_events:
                    coordinator_trace_events.extend(
                        self._pending_coordinator_trace_events
                    )
                    self._pending_coordinator_trace_events.clear()
                if (
                    self._trace_tailer is not None
                    and self._trace_tailer.has_sources
                ):
                    file_events = self._trace_tailer.poll_file()
                    separate_events: list[LiveTraceEvent] = []
                    for event in file_events:
                        if (
                            event.role is ScenarioTurnRole.WORKER
                            or event.has_handoff
                            or event.is_handoff_only
                        ):
                            separate_events.append(event)
                        else:
                            coordinator_trace_events.append(event)
                    if separate_events:
                        self.emit_trace_events(separate_events)
                if coordinator_trace_events:
                    coordinator_trace_events = self._filter_trace_events(
                        coordinator_trace_events
                    )

            redacted_text = _mask_local_text(
                str(getattr(exchange, "text", "") or ""), self._secret_values
            )
            turn_index = self._next_turn
            (
                tool_calls,
                truncated,
                emitted_world_ids,
                unmatched_world_sigs,
            ) = self._collect_tool_calls(role, turn_index)
            matched_existing_indices: set[int] = set()
            if coordinator_trace_events:
                tool_calls, trace_cut = merge_voice_turn_tool_calls(
                    tool_calls,
                    coordinator_trace_events,
                    secret_values=self._secret_values,
                    matched_existing_indices=matched_existing_indices,
                )
                truncated = truncated or trace_cut

            if skip_if_empty and not redacted_text and not tool_calls:
                return

            elapsed_ms = self._elapsed_ms()
            start_ms = self._last_end_ms
            end_ms = max(start_ms, elapsed_ms)
            self._last_end_ms = end_ms
            self._next_turn += 1

            for idx, sig in unmatched_world_sigs:
                if idx not in matched_existing_indices:
                    self._increment_signature(self._emitted_world_signatures, sig)
            for raw_id, status in emitted_world_ids:
                self._record_emitted_status(raw_id, status)
            for event in coordinator_trace_events:
                if event.explicit_id and event.call_id and not event.is_handoff_only:
                    self._record_emitted_status(event.call_id, event.status)
            for tool_call in tool_calls:
                call_id = str(tool_call.get("id") or "").strip()
                if call_id and has_reliable_call_id(call_id):
                    self._record_emitted_status(
                        call_id,
                        parse_tool_call_status(tool_call.get("status")),
                    )

            redacted_participant = _mask_local_text(
                raw_participant, self._secret_values
            )
            payload = {
                "scenario_key": self._scenario_key,
                "turn": turn_index,
                "role": role.value,
                "participant": redacted_participant,
                "start_ms": start_ms,
                "end_ms": end_ms,
                "text": redacted_text,
                "truncated": truncated,
                "interrupted": False,
                "tool_calls": tool_calls,
                "handoff": None,
            }
            self._queue.put_nowait(payload)
            self._ensure_worker()
        except Exception as exc:  # noqa: BLE001 - best-effort telemetry, never aborts a chat simulation
            logger.warning(
                "scenario_turn_callback_failed scenario=%s: %s",
                self._scenario_key,
                type(exc).__name__,
            )

    def _emit_trailing_tool_calls(self) -> None:
        if self._closed:
            return
        has_world_calls = (
            self._world_calls is not None
            and len(self._world_calls) > self._seen_calls
        )
        if not has_world_calls and not self._pending_coordinator_trace_events:
            return
        self.on_exchange(Exchange("agent", ""), skip_if_empty=True)

    async def _stop_poll_task(self) -> None:
        if self._poll_task is not None and not self._poll_task.done():
            self._poll_task.cancel()
            with contextlib.suppress(BaseException):
                await self._poll_task
        self._poll_task = None

    async def drain(self) -> None:
        """Deliver queued turns in order before the runner seals, bounded and best-effort."""
        current = asyncio.current_task()
        if current is not None and getattr(current, "cancelling", lambda: 0)() > 0:
            self._closed = True
            await self._stop_poll_task()
            if self._trace_tailer is not None:
                self._trace_tailer.close()
            if self._worker is not None and not self._worker.done():
                self._worker.cancel()
                with contextlib.suppress(BaseException):
                    await self._worker
            return
        try:
            await self._stop_poll_task()
            if self._trace_tailer is not None and self._trace_tailer.has_sources:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(
                        self.poll_trace_once(),
                        timeout=min(
                            _FINAL_TRACE_POLL_TIMEOUT_SECONDS, self._drain_timeout_seconds
                        ),
                    )
            self._emit_trailing_tool_calls()
            self._closed = True
            if self._worker is not None and self._worker.done():
                return
            if self._worker is None:
                if self._queue.empty():
                    return
                self._ensure_worker()
            if self._worker is None:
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
                    "scenario_turn_drain_failed scenario=%s: %s",
                    self._scenario_key,
                    type(exc).__name__,
                )
        finally:
            self._closed = True
            if self._trace_tailer is not None:
                self._trace_tailer.close()


def create_chat_turn_emitter(
    context: CallRunnerContext,
    *,
    scenario_key: str,
    agent_name: str,
    world_calls: Sequence[Any] | None = None,
    extra_secret_values: Sequence[str] = (),
    runtime: Any = None,
    worker_names: Mapping[str, str] | None = None,
    enable_db_trace: bool = False,
    db_trace_min_at: float | None = None,
    poll_interval_seconds: float | None = DEFAULT_LIVE_TRACE_POLL_INTERVAL_SECONDS,
) -> ChatTurnEmitter | None:
    """Build a `ChatTurnEmitter` when `context.scenario_turn` is wired, else `None`."""
    if context.scenario_turn is None:
        return None
    trace_tailer: CompositeToolTraceTailer | None = None
    if runtime is not None:
        candidate = CompositeToolTraceTailer.from_runtime(
            runtime,
            agent_name=agent_name,
            worker_names=worker_names,
            enable_db_trace=enable_db_trace,
            db_min_at=db_trace_min_at,
        )
        if candidate.has_sources:
            trace_tailer = candidate
    return ChatTurnEmitter(
        scenario_key=scenario_key,
        emit=context.scenario_turn,
        agent_name=agent_name,
        secret_values=(
            *context.target_provider_secret_values.values(),
            *extra_secret_values,
        ),
        world_calls=world_calls,
        monotonic_clock=context.monotonic_clock,
        trace_tailer=trace_tailer,
        poll_interval_seconds=poll_interval_seconds,
    )
