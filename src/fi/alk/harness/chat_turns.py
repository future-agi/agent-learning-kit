"""Per-turn `scenario_turn` emission for hosted chat call runners."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import time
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

if TYPE_CHECKING:
    from .call_runner import CallRunnerContext

logger = logging.getLogger(__name__)

_TURN_DRAIN_TIMEOUT_SECONDS = 5.0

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


def _tool_call_payload(
    call: Any,
    *,
    turn: int,
    index: int,
    secret_values: tuple[str, ...],
) -> dict[str, Any]:
    runtime_ids = getattr(call, "runtime_ids", None)
    raw_id = ""
    if isinstance(runtime_ids, Mapping):
        raw_id = str(
            runtime_ids.get("call_id") or runtime_ids.get("tool_call_id") or ""
        ).strip()
    call_id = _mask_local_text(raw_id or f"call-{turn}-{index}", secret_values)
    tool_name = _mask_local_text(
        str(getattr(call, "name", "") or "").strip() or "tool", secret_values
    )
    ok = getattr(call, "ok", True)
    refused = bool(getattr(call, "refused", False))
    error = str(getattr(call, "error", "") or "").strip()
    if ok is False or refused or error:
        status = ScenarioTurnToolCallStatus.ERROR
    elif ok is None:
        status = ScenarioTurnToolCallStatus.PENDING
    else:
        status = ScenarioTurnToolCallStatus.OK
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
            if payload is None:
                return
            try:
                await self._emit(payload)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - best-effort telemetry, never aborts a trial
                logger.warning(
                    "scenario_turn_emit_failed scenario=%s turn=%s: %s",
                    self._scenario_key,
                    payload.get("turn"),
                    type(exc).__name__,
                )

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

    def _collect_tool_calls(
        self, role: ScenarioTurnRole, turn: int
    ) -> tuple[list[dict[str, Any]], bool]:
        if self._world_calls is None:
            return [], False
        total_calls = len(self._world_calls)
        if total_calls < self._seen_calls:
            self._seen_calls = total_calls
        if role is not ScenarioTurnRole.AGENT or total_calls <= self._seen_calls:
            return [], False
        new_calls = self._world_calls[self._seen_calls : total_calls]
        self._seen_calls = total_calls
        was_truncated = len(new_calls) > SCENARIO_TURN_MAX_TOOL_CALLS
        selected = new_calls[:SCENARIO_TURN_MAX_TOOL_CALLS]
        tool_calls = [
            _tool_call_payload(
                call,
                turn=turn,
                index=index,
                secret_values=self._secret_values,
            )
            for index, call in enumerate(selected)
        ]
        return tool_calls, was_truncated

    def on_exchange(self, exchange: Exchange) -> None:
        if self._closed:
            return
        try:
            elapsed_ms = int(
                round(
                    max(0.0, float(self._monotonic_clock() - self._started_monotonic))
                    * 1000.0
                )
            )
            start_ms = self._last_end_ms
            end_ms = max(start_ms, elapsed_ms)
            self._last_end_ms = end_ms
            turn_index = self._next_turn
            self._next_turn += 1

            role, raw_participant = self._resolve_role_and_participant(exchange)
            tool_calls, truncated = self._collect_tool_calls(role, turn_index)

            redacted_text = _mask_local_text(
                str(getattr(exchange, "text", "") or ""), self._secret_values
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
        if (
            self._closed
            or self._world_calls is None
            or len(self._world_calls) <= self._seen_calls
        ):
            return
        self.on_exchange(Exchange("agent", ""))

    async def drain(self) -> None:
        """Deliver queued turns in order before the runner seals, bounded and best-effort."""
        current = asyncio.current_task()
        if current is not None and getattr(current, "cancelling", lambda: 0)() > 0:
            self._closed = True
            if self._worker is not None and not self._worker.done():
                self._worker.cancel()
                with contextlib.suppress(BaseException):
                    await self._worker
            return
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


def create_chat_turn_emitter(
    context: CallRunnerContext,
    *,
    scenario_key: str,
    agent_name: str,
    world_calls: Sequence[Any] | None = None,
    extra_secret_values: Sequence[str] = (),
) -> ChatTurnEmitter | None:
    """Build a `ChatTurnEmitter` when `context.scenario_turn` is wired, else `None`."""
    if context.scenario_turn is None:
        return None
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
    )
