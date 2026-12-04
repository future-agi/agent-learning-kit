"""Incremental trial-scoped tool-trace and multi-agent handoff streaming for `scenario_turn`.

Reads newly appended JSONL lines from a trial's `HARNESS_TOOL_TRACE` file (honoring the
per-trial `tool_trace_from` character cursor under per-user isolation) and newly inserted rows from the
world's Postgres `_alk_tool_trace` table in O(delta) per poll, mapping worker attribution and
multi-agent handoffs from `simulation_worker_events.py` into live `scenario_turn` payloads.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import re
import threading
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from .outbound import (
    SCENARIO_TURN_MAX_TOOL_CALLS,
    ScenarioTurnRole,
    ScenarioTurnToolCallStatus,
    _SHORTEST_REDACTABLE_SECRET,
    _USERINFO_PATTERN,
    _mask_userinfo,
)
from .simulation_worker_events import HAND_OFF_UNRECORDED
from .world.runtime import runtime_ids, tool_call_attribution
from .world_door import (
    AGENT,
    door_failure,
    is_attempt,
    logged_ok,
    logged_rows,
    own_tool,
    pinned_options,
)

logger = logging.getLogger(__name__)

_TRACE_FROM_KEY = "tool_trace_from"
_TOOL_TRACE_PATH_KEY = "tool_trace_path"
_TOOL_TRACE_TABLE = "_alk_tool_trace"
_SPAN_SOURCE = "otel"
_MAX_POLL_READ_BYTES = 1024 * 1024
_MAX_TRACE_LINE_BYTES = 256 * 1024
_MAX_DB_ROWS_PER_POLL = 200
_MAX_SEEN_IDS = 4096
_MAX_CONSECUTIVE_DB_ERRORS = 3
_MAX_EXPLICIT_GAP_CLAUSES = 32
_MAX_PENDING_DB_GAPS = 256
_MAX_SEEN_DB_ROW_IDS = 4096
_DB_KEEPALIVES_IDLE_SECONDS = 15
_DB_KEEPALIVES_INTERVAL_SECONDS = 5
_DB_KEEPALIVES_COUNT = 3
_SYNTHETIC_CALL_ID_RE = re.compile(r"^(?:call-\d+-\d+|tool-\d+|trace-\d+|db-seq-\d+)$")
_DB_CONNECT_TIMEOUT_SECONDS = 1
_DB_STATEMENT_TIMEOUT_MS = 500
DEFAULT_LIVE_TRACE_POLL_INTERVAL_SECONDS = 0.25



_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_COORDINATOR_ALIASES = frozenset({"agent", "coordinator"})


class TraceSource(str, Enum):
    FILE = "file"
    DB = "db"
    MCP = "mcp"


def _normalize_name_key(value: str) -> str:
    return _NON_ALNUM_RE.sub("", value.strip().lower())


def mask_local_text(value: str, secret_values: tuple[str, ...]) -> str:
    """Linear-time local secret and URL-userinfo masking without cutting strings.

    Never truncates strings before parent-side declared-secret redaction so secrets of any length
    crossing contract cut boundaries are always matched whole before final truncation.
    """
    cleaned = value
    for secret in secret_values:
        if len(secret) >= _SHORTEST_REDACTABLE_SECRET:
            cleaned = cleaned.replace(secret, "***")
    if "://" in cleaned:
        cleaned = _USERINFO_PATTERN.sub(_mask_userinfo, cleaned)
    return cleaned


def serialize_preview(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(
            value, sort_keys=True, separators=(",", ":"), default=str, ensure_ascii=False
        )
    except Exception:  # noqa: BLE001 - best-effort preview serialization
        return str(value)


def _structured_value(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    stripped = value.strip()
    if not stripped or stripped[0] not in "{[":
        return value
    try:
        return json.loads(stripped)
    except (ValueError, RecursionError):
        return value


def _unwrap_span_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    if set(arguments) == {"input"} and isinstance(arguments["input"], str):
        parsed = _structured_value(arguments["input"])
        if isinstance(parsed, dict):
            return parsed
    return arguments


def _unwrap_span_result(result: Any) -> Any:
    if isinstance(result, dict) and set(result) == {"output"}:
        return _structured_value(result["output"])
    return result


def _finite_float(value: Any) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return float(value)
    return 0.0


def _compute_latency_ms(
    *, started_at: float, ended_at: float, explicit_latency_ms: Any = None
) -> int | None:
    if (
        isinstance(explicit_latency_ms, (int, float))
        and not isinstance(explicit_latency_ms, bool)
        and math.isfinite(explicit_latency_ms)
        and explicit_latency_ms >= 0
    ):
        return int(round(float(explicit_latency_ms)))
    if started_at > 0 and ended_at >= started_at:
        return int(round((ended_at - started_at) * 1000.0))
    return None


def _resolve_participant_and_role(
    *,
    worker_id: str,
    worker_label: str,
    agent_name: str,
    worker_names: Mapping[str, str],
) -> tuple[ScenarioTurnRole, str]:
    coordinator_name = agent_name.strip() or "agent"
    coordinator_key = _normalize_name_key(coordinator_name)
    raw_label = worker_label.strip()
    raw_id = worker_id.strip()
    mapped_from_id = (worker_names.get(raw_id) or "").strip() if raw_id else ""
    resolved = raw_label or mapped_from_id or raw_id
    if not resolved:
        return ScenarioTurnRole.AGENT, coordinator_name
    resolved_key = _normalize_name_key(resolved)
    known_worker_keys = {
        _normalize_name_key(key) for key in worker_names if key.strip()
    } | {
        _normalize_name_key(val) for val in worker_names.values() if val.strip()
    }
    if resolved_key in known_worker_keys and resolved_key != coordinator_key:
        return ScenarioTurnRole.WORKER, resolved
    if resolved_key == coordinator_key or resolved_key in _COORDINATOR_ALIASES:
        return ScenarioTurnRole.AGENT, resolved
    return ScenarioTurnRole.WORKER, resolved


def _resolve_target_participant(raw_target: str, worker_names: Mapping[str, str]) -> str:
    cleaned = raw_target.strip()
    if not cleaned:
        return ""
    return (worker_names.get(cleaned) or cleaned).strip()


@dataclass(frozen=True)
class LiveTraceEvent:
    """One incrementally observed tool call, worker tool call, or handoff event."""

    call_id: str
    name: str
    status: ScenarioTurnToolCallStatus
    latency_ms: int | None = None
    arguments: Any = None
    result: Any = None
    error: str = ""
    role: ScenarioTurnRole = ScenarioTurnRole.AGENT
    participant: str = "agent"
    handoff_from: str = ""
    handoff_to: str = ""
    is_handoff_only: bool = False
    at: float = 0.0
    ended_at: float = 0.0
    source: TraceSource = TraceSource.FILE
    explicit_id: bool = False

    @property
    def has_handoff(self) -> bool:
        return bool(self.handoff_from and self.handoff_to)


def tool_call_dict_from_trace_event(
    event: LiveTraceEvent,
    *,
    secret_values: tuple[str, ...],
) -> dict[str, Any]:
    redacted_id = mask_local_text(event.call_id, secret_values).strip() or "tool-1"
    redacted_name = mask_local_text(event.name, secret_values).strip() or "tool"
    args_preview = mask_local_text(serialize_preview(event.arguments), secret_values)
    raw_result_value = (
        event.error
        if event.status is ScenarioTurnToolCallStatus.ERROR and event.error
        else event.result
    )
    result_preview = mask_local_text(serialize_preview(raw_result_value), secret_values)
    return {
        "id": redacted_id,
        "name": redacted_name,
        "status": event.status.value,
        "latency_ms": event.latency_ms,
        "args_preview": args_preview,
        "result_preview": result_preview,
    }


def _record_seen(
    seen: dict[str, ScenarioTurnToolCallStatus],
    key: str,
    status: ScenarioTurnToolCallStatus,
) -> None:
    if key in seen:
        del seen[key]
    elif len(seen) >= _MAX_SEEN_IDS:
        oldest = next(iter(seen))
        del seen[oldest]
    seen[key] = status


def _initial_byte_offset_for_char_cursor(path: Path, char_offset: int) -> int:
    try:
        if not path.is_file():
            return 0
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0
    if char_offset <= 0 or char_offset > len(text):
        return 0
    return len(text[:char_offset].encode("utf-8"))


class FileToolTraceTailer:
    """O(delta) trial-scoped incremental tailer for `HARNESS_TOOL_TRACE` JSONL files.

    Honors the per-trial `tool_trace_from` character offset when the trace file could not be unlinked
    under per-user isolation, handles missing files, file truncation/rotation, mid-write partial
    lines, malformed JSON lines, and `pending` -> `ok`/`error` updates without ever failing a trial.
    """

    def __init__(
        self,
        path: Path | None,
        *,
        initial_char_offset: int | None = None,
        agent_name: str = "agent",
        worker_names: Mapping[str, str] | None = None,
    ) -> None:
        self._path = path
        self._agent_name = agent_name.strip() or "agent"
        self._worker_names = dict(worker_names or {})
        self._byte_offset = 0
        self._inode: tuple[int, int] | None = None
        self._skip_until_newline = False
        self._seq = 0
        self._seen_status: dict[str, ScenarioTurnToolCallStatus] = {}
        self._emitted_handoff_ids: set[str] = set()

        if path is not None:
            try:
                if path.is_file():
                    stat = path.stat()
                    self._inode = (stat.st_dev, stat.st_ino)
                    if (
                        isinstance(initial_char_offset, int)
                        and not isinstance(initial_char_offset, bool)
                        and initial_char_offset > 0
                    ):
                        self._byte_offset = _initial_byte_offset_for_char_cursor(
                            path, initial_char_offset
                        )
            except OSError:
                self._byte_offset = 0
                self._inode = None

    @classmethod
    def from_runtime(
        cls,
        runtime: Any,
        *,
        agent_name: str = "agent",
        worker_names: Mapping[str, str] | None = None,
    ) -> FileToolTraceTailer:
        metadata = getattr(runtime, "metadata", None) or {}
        raw_path = metadata.get(_TOOL_TRACE_PATH_KEY)
        path = Path(raw_path) if isinstance(raw_path, str) and raw_path.strip() else None
        raw_start = metadata.get(_TRACE_FROM_KEY)
        start_chars = (
            raw_start
            if isinstance(raw_start, int) and not isinstance(raw_start, bool) and raw_start > 0
            else None
        )
        return cls(
            path,
            initial_char_offset=start_chars,
            agent_name=agent_name,
            worker_names=worker_names,
        )

    @property
    def configured(self) -> bool:
        return self._path is not None

    @property
    def byte_offset(self) -> int:
        return self._byte_offset

    def _next_call_id(self) -> str:
        self._seq += 1
        return f"trace-{self._seq}"

    def _parse_record(self, raw_line: str) -> LiveTraceEvent | None:
        stripped = raw_line.strip()
        if not stripped:
            return None
        try:
            record = json.loads(stripped)
        except (ValueError, RecursionError):
            return None
        if not isinstance(record, dict):
            return None
        kind = str(record.get("kind") or "").strip().lower()
        if kind == HAND_OFF_UNRECORDED:
            return None

        is_handoff_only = kind == "handoff"
        raw_name = record.get("name")
        name = raw_name.strip() if isinstance(raw_name, str) else ""
        attribution = tool_call_attribution(record)
        delegated_to = attribution.get("delegated_to") or ""
        if not name and not (is_handoff_only and delegated_to):
            return None

        ids = runtime_ids(record)
        stable_id = (
            ids.get("call_id")
            or ids.get("tool_call_id")
            or ids.get("event_id")
            or ""
        ).strip()
        explicit_id = bool(stable_id)
        call_id = stable_id or self._next_call_id()

        raw_arguments = record.get("arguments")
        if isinstance(raw_arguments, str):
            stripped_args = raw_arguments.strip()
            if not stripped_args:
                arguments: Any = {}
            else:
                try:
                    parsed_args = json.loads(stripped_args)
                except (ValueError, RecursionError):
                    parsed_args = {"raw": raw_arguments}
                arguments = parsed_args if isinstance(parsed_args, dict) else parsed_args
        elif isinstance(raw_arguments, Mapping):
            arguments = dict(raw_arguments)
        elif raw_arguments is None:
            arguments = {}
        else:
            arguments = raw_arguments

        output = record.get("output")
        structured_output = _structured_value(output)
        failed_door = door_failure(structured_output)
        is_error = bool(record.get("is_error", False)) or failed_door is not None
        result: Any = None if is_error else structured_output
        if record.get("source") == _SPAN_SOURCE:
            if isinstance(arguments, dict):
                if set(arguments) == {"input"} and isinstance(arguments["input"], str):
                    result = _unwrap_span_result(result)
                arguments = _unwrap_span_arguments(arguments)

        started_at = _finite_float(record.get("at"))
        ended_at = _finite_float(record.get("ended_at"))
        opened = record.get("opened") is True
        if opened and ended_at <= 0 and not is_error:
            status = ScenarioTurnToolCallStatus.PENDING
        elif is_error:
            status = ScenarioTurnToolCallStatus.ERROR
        else:
            status = ScenarioTurnToolCallStatus.OK

        if explicit_id:
            previous = self._seen_status.get(stable_id)
            if previous is not None:
                if previous is not ScenarioTurnToolCallStatus.PENDING:
                    return None
                if status is ScenarioTurnToolCallStatus.PENDING:
                    return None
            _record_seen(self._seen_status, stable_id, status)

        error_text = ""
        if is_error:
            if failed_door is not None:
                error_text = str(failed_door)
            elif record.get("error") not in (None, ""):
                error_text = str(record["error"])
            elif output is not None:
                error_text = str(output)

        role, participant = _resolve_participant_and_role(
            worker_id=attribution.get("worker_id") or "",
            worker_label=attribution.get("worker_label") or "",
            agent_name=self._agent_name,
            worker_names=self._worker_names,
        )

        handoff_from = ""
        handoff_to = ""
        raw_target = delegated_to or (name if is_handoff_only else "")
        resolved_target = (
            _resolve_target_participant(raw_target, self._worker_names) if raw_target else ""
        )
        if resolved_target and (not explicit_id or stable_id not in self._emitted_handoff_ids):
            if _normalize_name_key(participant) != _normalize_name_key(resolved_target):
                handoff_from = participant
                handoff_to = resolved_target
                if explicit_id:
                    if len(self._emitted_handoff_ids) >= _MAX_SEEN_IDS:
                        self._emitted_handoff_ids.clear()
                    self._emitted_handoff_ids.add(stable_id)

        latency_ms = _compute_latency_ms(
            started_at=started_at,
            ended_at=ended_at,
            explicit_latency_ms=record.get("latency_ms"),
        )
        return LiveTraceEvent(
            call_id=call_id,
            name=name or resolved_target,
            status=status,
            latency_ms=latency_ms,
            arguments=arguments,
            result=result,
            error=error_text,
            role=role,
            participant=participant,
            handoff_from=handoff_from,
            handoff_to=handoff_to,
            is_handoff_only=is_handoff_only,
            at=started_at,
            ended_at=ended_at,
            source=TraceSource.FILE,
            explicit_id=explicit_id,
        )

    def poll(self) -> list[LiveTraceEvent]:
        if self._path is None:
            return []
        try:
            if not self._path.is_file():
                self._byte_offset = 0
                self._inode = None
                self._skip_until_newline = False
                return []
            stat = self._path.stat()
            current_inode = (stat.st_dev, stat.st_ino)
            if (
                self._inode is not None and current_inode != self._inode
            ) or stat.st_size < self._byte_offset:
                self._byte_offset = 0
                self._skip_until_newline = False
            self._inode = current_inode
            if stat.st_size <= self._byte_offset:
                return []
            with self._path.open("rb") as handle:
                handle.seek(self._byte_offset)
                chunk = handle.read(_MAX_POLL_READ_BYTES)
        except OSError as exc:
            logger.debug("file_tool_trace_poll_failed: %s", type(exc).__name__)
            return []

        if not chunk:
            return []
        if self._skip_until_newline:
            newline_index = chunk.find(b"\n")
            if newline_index == -1:
                self._byte_offset += len(chunk)
                return []
            self._byte_offset += newline_index + 1
            chunk = chunk[newline_index + 1 :]
            self._skip_until_newline = False
            if not chunk:
                return []

        last_newline = chunk.rfind(b"\n")
        if last_newline == -1:
            if len(chunk) >= _MAX_TRACE_LINE_BYTES:
                self._byte_offset += len(chunk)
                self._skip_until_newline = True
            return []

        complete = chunk[: last_newline + 1]
        self._byte_offset += len(complete)
        events: list[LiveTraceEvent] = []
        for line in complete.decode("utf-8", errors="replace").splitlines():
            parsed = self._parse_record(line)
            if parsed is not None:
                events.append(parsed)
        return events


class DbToolTraceTailer:
    """O(delta) incremental tailer for the world's Postgres `_alk_tool_trace` table.

    Tracks the high-water `id` cursor plus sorted disjoint open gap intervals
    `(low_exclusive, high_exclusive)` without expiring or discarding unresolved gaps for the
    duration of the trial. When more than `_MAX_EXPLICIT_GAP_CLAUSES` gaps are open at once,
    gap polling compacts to a single bounded range excluding already-seen IDs while forward
    polling continues independently without `LIMIT` starvation.
    Strictly best-effort: connection/query failures never fail a trial and never log DSNs.
    """

    def __init__(
        self,
        dsn: str | None = None,
        *,
        agent_name: str = "agent",
        worker_names: Mapping[str, str] | None = None,
        row_reader: Callable[[int], Sequence[Mapping[str, Any]]] | None = None,
        start_after_id: int = 0,
        min_at: float | None = None,
    ) -> None:
        self._dsn = (dsn or "").strip() or None
        self._agent_name = agent_name.strip() or "agent"
        self._worker_names = dict(worker_names or {})
        self._row_reader = row_reader
        self._last_id = max(0, int(start_after_id))
        self._min_at = _finite_float(min_at)
        self._connection: Any = None
        self._closed = False
        self._consecutive_errors = 0
        self._disabled = False
        self._seq = 0
        self._seen_status: dict[str, ScenarioTurnToolCallStatus] = {}
        self._pending_ranges: list[tuple[int, int]] = []
        self._seen_row_ids: set[int] = set()
        self._gap_cap_logged = False

    @property
    def configured(self) -> bool:
        return self._row_reader is not None or self._dsn is not None

    def _prune_seen_row_ids(self) -> None:
        if not self._pending_ranges:
            self._seen_row_ids.clear()
            return
        active_floor = self._pending_ranges[0][0]
        if self._seen_row_ids:
            self._seen_row_ids = {
                row_id for row_id in self._seen_row_ids if row_id > active_floor
            }

    def _enforce_gap_caps(self) -> None:
        capped = False
        if len(self._pending_ranges) > _MAX_PENDING_DB_GAPS:
            self._pending_ranges = self._pending_ranges[-_MAX_PENDING_DB_GAPS:]
            self._prune_seen_row_ids()
            capped = True
        if len(self._seen_row_ids) > _MAX_SEEN_DB_ROW_IDS:
            capped = True
            while len(self._seen_row_ids) > _MAX_SEEN_DB_ROW_IDS and self._pending_ranges:
                self._pending_ranges.pop(0)
                self._prune_seen_row_ids()
            if len(self._seen_row_ids) > _MAX_SEEN_DB_ROW_IDS:
                self._pending_ranges.clear()
                self._seen_row_ids.clear()
        if capped and not self._gap_cap_logged:
            self._gap_cap_logged = True
            logger.warning(
                "db_tool_trace_gap_cap_reached max_gaps=%d max_seen_ids=%d pending_gaps=%d seen_ids=%d",
                _MAX_PENDING_DB_GAPS,
                _MAX_SEEN_DB_ROW_IDS,
                len(self._pending_ranges),
                len(self._seen_row_ids),
            )

    def _record_observed_row_id(self, row_id: int) -> bool:
        """Mark `row_id` as observed, updating sorted open gap intervals. Returns False if already seen."""
        if row_id in self._seen_row_ids:
            return False
        if row_id > self._last_id:
            if row_id > self._last_id + 1:
                self._pending_ranges.append((self._last_id, row_id))
            self._last_id = row_id
            if self._pending_ranges:
                self._seen_row_ids.add(row_id)
                self._enforce_gap_caps()
            return True

        # Row ID is <= high-water mark: accept only if it fills an open gap interval.
        matched = False
        updated_ranges: list[tuple[int, int]] = []
        for low_exclusive, high_exclusive in self._pending_ranges:
            if low_exclusive < row_id < high_exclusive:
                matched = True
                if row_id - low_exclusive > 1:
                    updated_ranges.append((low_exclusive, row_id))
                if high_exclusive - row_id > 1:
                    updated_ranges.append((row_id, high_exclusive))
            else:
                updated_ranges.append((low_exclusive, high_exclusive))
        if not matched:
            return False
        self._pending_ranges = updated_ranges
        if self._pending_ranges:
            self._seen_row_ids.add(row_id)
            self._enforce_gap_caps()
        else:
            self._seen_row_ids.clear()
        return True

    def _connect(self) -> Any:
        if self._closed:
            return None
        if self._connection is not None:
            return self._connection
        import psycopg

        options = (
            f"-c default_transaction_read_only=on -c statement_timeout={_DB_STATEMENT_TIMEOUT_MS}"
        )
        connection = psycopg.connect(
            self._dsn,
            autocommit=True,
            connect_timeout=_DB_CONNECT_TIMEOUT_SECONDS,
            keepalives=1,
            keepalives_idle=_DB_KEEPALIVES_IDLE_SECONDS,
            keepalives_interval=_DB_KEEPALIVES_INTERVAL_SECONDS,
            keepalives_count=_DB_KEEPALIVES_COUNT,
            options=pinned_options(options),
        )
        if self._closed:
            with contextlib.suppress(Exception):
                connection.close()
            return None
        self._connection = connection
        return self._connection

    def _fetch_rows_from_db(self) -> list[dict[str, Any]]:
        if self._closed:
            return []
        connection = self._connect()
        if connection is None:
            return []
        fetched: list[dict[str, Any]] = []
        if self._pending_ranges:
            if len(self._pending_ranges) <= _MAX_EXPLICIT_GAP_CLAUSES:
                clauses = " OR ".join(
                    "(id > %s AND id < %s)" for _ in self._pending_ranges
                )
                gap_params: list[Any] = []
                for low_exclusive, high_exclusive in self._pending_ranges:
                    gap_params.extend((low_exclusive, high_exclusive))
                gap_params.append(_MAX_DB_ROWS_PER_POLL)
                gap_cursor = connection.execute(
                    f'SELECT * FROM public."{_TOOL_TRACE_TABLE}" WHERE {clauses} ORDER BY id ASC LIMIT %s',  # noqa: S608 - fixed identifier and bounded clause count
                    tuple(gap_params),
                )
            else:
                min_low = self._pending_ranges[0][0]
                max_high = self._pending_ranges[-1][1]
                excluded_ids = sorted(
                    row_id for row_id in self._seen_row_ids if min_low < row_id < max_high
                )
                if excluded_ids:
                    gap_cursor = connection.execute(
                        f'SELECT * FROM public."{_TOOL_TRACE_TABLE}" '  # noqa: S608 - fixed identifier
                        "WHERE id > %s AND id < %s AND NOT (id = ANY(%s)) ORDER BY id ASC LIMIT %s",
                        (min_low, max_high, excluded_ids, _MAX_DB_ROWS_PER_POLL),
                    )
                else:
                    gap_cursor = connection.execute(
                        f'SELECT * FROM public."{_TOOL_TRACE_TABLE}" '  # noqa: S608 - fixed identifier
                        "WHERE id > %s AND id < %s ORDER BY id ASC LIMIT %s",
                        (min_low, max_high, _MAX_DB_ROWS_PER_POLL),
                    )
            gap_columns = [description[0] for description in gap_cursor.description or []]
            fetched.extend(
                logged_rows(
                    dict(zip(gap_columns, row, strict=True))
                    for row in gap_cursor.fetchall()
                )
            )
        cursor = connection.execute(
            f'SELECT * FROM public."{_TOOL_TRACE_TABLE}" WHERE id > %s ORDER BY id ASC LIMIT %s',  # noqa: S608 - fixed identifier
            (self._last_id, _MAX_DB_ROWS_PER_POLL),
        )
        columns = [description[0] for description in cursor.description or []]
        fetched.extend(
            logged_rows(
                dict(zip(columns, row, strict=True)) for row in cursor.fetchall()
            )
        )
        return fetched

    def _fetch_rows_from_reader(self) -> list[Mapping[str, Any]]:
        assert self._row_reader is not None
        if not self._pending_ranges:
            return list(self._row_reader(self._last_id))
        lowest_gap_floor = self._pending_ranges[0][0]
        fetched = list(self._row_reader(lowest_gap_floor))
        max_fetched_id = max(
            (
                row["id"]
                for row in fetched
                if isinstance(row, Mapping)
                and isinstance(row.get("id"), int)
                and not isinstance(row.get("id"), bool)
            ),
            default=lowest_gap_floor,
        )
        if max_fetched_id <= self._last_id:
            fetched.extend(self._row_reader(self._last_id))
        return fetched

    def mark_closed(self) -> None:
        self._closed = True
        connection = self._connection
        if connection is not None:
            cancel = getattr(connection, "cancel", None)
            if callable(cancel):
                with contextlib.suppress(Exception):
                    cancel()

    def _close_connection(self) -> None:
        connection = self._connection
        self._connection = None
        if connection is not None:
            with contextlib.suppress(Exception):
                connection.close()

    def close(self) -> None:
        self._closed = True
        self._close_connection()

    def _convert_row(self, row: Mapping[str, Any]) -> LiveTraceEvent | None:
        if (row.get("actor_id") or AGENT) != AGENT or not is_attempt(row):
            return None
        started_at = _finite_float(row.get("at"))
        if (
            self._min_at is not None
            and started_at is not None
            and started_at < self._min_at
        ):
            return None
        raw_name = own_tool(row) or row.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            return None
        name = raw_name.strip()

        raw_row_id = row.get("id")
        explicit_call_id = str(row.get("tool_call_id") or row.get("action_id") or "").strip()
        if explicit_call_id:
            call_id = explicit_call_id
            explicit_id = True
        elif isinstance(raw_row_id, int) and not isinstance(raw_row_id, bool):
            call_id = f"db-{raw_row_id}"
            explicit_id = True
        else:
            self._seq += 1
            call_id = f"db-seq-{self._seq}"
            explicit_id = False

        ok = logged_ok(row.get("ok", True))
        outcome = str(row.get("outcome") or "").strip().lower()
        error_text = str(row.get("error") or "").strip()
        refused = outcome == "refused" if outcome else not ok
        status = (
            ScenarioTurnToolCallStatus.ERROR
            if (not ok or refused or bool(error_text))
            else ScenarioTurnToolCallStatus.OK
        )

        if explicit_id:
            previous = self._seen_status.get(call_id)
            if previous is not None and previous is not ScenarioTurnToolCallStatus.PENDING:
                return None
            _record_seen(self._seen_status, call_id, status)

        raw_arguments = row.get("arguments")
        if isinstance(raw_arguments, str):
            arguments: Any = _structured_value(raw_arguments)
        elif isinstance(raw_arguments, Mapping):
            arguments = dict(raw_arguments)
        elif raw_arguments is None:
            arguments = {}
        else:
            arguments = raw_arguments

        result = None if status is ScenarioTurnToolCallStatus.ERROR else _structured_value(
            row.get("result")
        )
        worker_id = str(row.get("worker_id") or "").strip()
        role, participant = _resolve_participant_and_role(
            worker_id=worker_id,
            worker_label="",
            agent_name=self._agent_name,
            worker_names=self._worker_names,
        )
        ended_at = _finite_float(row.get("ended_at"))
        latency_ms = _compute_latency_ms(
            started_at=started_at,
            ended_at=ended_at,
            explicit_latency_ms=row.get("latency_ms"),
        )
        return LiveTraceEvent(
            call_id=call_id,
            name=name,
            status=status,
            latency_ms=latency_ms,
            arguments=arguments,
            result=result,
            error=error_text,
            role=role,
            participant=participant,
            at=started_at,
            ended_at=ended_at,
            source=TraceSource.DB,
            explicit_id=explicit_id,
        )

    def poll(self) -> list[LiveTraceEvent]:
        if self._closed or self._disabled or not self.configured:
            return []
        try:
            rows = (
                self._fetch_rows_from_reader()
                if self._row_reader is not None
                else self._fetch_rows_from_db()
            )
            self._consecutive_errors = 0
        except Exception as exc:  # noqa: BLE001 - best-effort telemetry, never log DSN
            self._close_connection()
            self._consecutive_errors += 1
            if self._consecutive_errors >= _MAX_CONSECUTIVE_DB_ERRORS:
                self._disabled = True
            logger.debug("db_tool_trace_poll_failed: %s", type(exc).__name__)
            return []

        # Process integer-ID rows in ascending ID order so gap intervals stay disjoint.
        int_rows: list[tuple[int, Mapping[str, Any]]] = []
        other_rows: list[Mapping[str, Any]] = []
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            raw_id = row.get("id")
            if isinstance(raw_id, int) and not isinstance(raw_id, bool):
                int_rows.append((raw_id, row))
            else:
                other_rows.append(row)
        int_rows.sort(key=lambda pair: pair[0])

        events: list[LiveTraceEvent] = []
        for row_id, row in int_rows:
            if not self._record_observed_row_id(row_id):
                continue
            converted = self._convert_row(row)
            if converted is not None:
                events.append(converted)
        for row in other_rows:
            converted = self._convert_row(row)
            if converted is not None:
                events.append(converted)
        self._prune_seen_row_ids()
        return events


class CompositeToolTraceTailer:
    """Combines file JSONL and Postgres `_alk_tool_trace` tailers with cross-source dedup."""

    def __init__(
        self,
        *,
        file_tailer: FileToolTraceTailer | None = None,
        db_tailer: DbToolTraceTailer | None = None,
    ) -> None:
        self._file_tailer = file_tailer
        self._db_tailer = db_tailer
        self._file_lock = threading.Lock()
        self._db_lock = threading.Lock()
        self._dedup_lock = threading.Lock()
        self._closed = False
        self._seen_explicit_status: dict[str, ScenarioTurnToolCallStatus] = {}
        self._seen_explicit_sources: dict[str, set[TraceSource]] = {}
        self._unmatched_unidentified: dict[
            TraceSource, dict[tuple[str, int, str, str], int]
        ] = {source: {} for source in TraceSource}
        self._unmatched_identified: dict[
            TraceSource, dict[tuple[str, int, str, str], list[str]]
        ] = {source: {} for source in TraceSource}
        self._identified_slot_index: dict[
            str, list[tuple[TraceSource, tuple[str, int, str, str]]]
        ] = {}

    @classmethod
    def from_runtime(
        cls,
        runtime: Any,
        *,
        agent_name: str = "agent",
        worker_names: Mapping[str, str] | None = None,
        enable_db_trace: bool = False,
        db_row_reader: Callable[[int], Sequence[Mapping[str, Any]]] | None = None,
        db_min_at: float | None = None,
    ) -> CompositeToolTraceTailer:
        file_tailer = FileToolTraceTailer.from_runtime(
            runtime,
            agent_name=agent_name,
            worker_names=worker_names,
        )
        db_dsn: str | None = None
        if enable_db_trace and db_row_reader is None and runtime is not None:
            endpoints = getattr(runtime, "endpoints", None) or {}
            for endpoint in endpoints.values():
                if getattr(endpoint, "protocol", None) == "postgres":
                    address = getattr(endpoint, "address", None)
                    if isinstance(address, str) and address.strip():
                        db_dsn = address.strip()
                        break
        db_tailer = (
            DbToolTraceTailer(
                db_dsn,
                agent_name=agent_name,
                worker_names=worker_names,
                row_reader=db_row_reader,
                min_at=db_min_at,
            )
            if (db_dsn is not None or db_row_reader is not None)
            else None
        )
        return cls(
            file_tailer=file_tailer if file_tailer.configured else None,
            db_tailer=db_tailer if (db_tailer is not None and db_tailer.configured) else None,
        )

    @property
    def has_sources(self) -> bool:
        return (self._file_tailer is not None and self._file_tailer.configured) or (
            self._db_tailer is not None and self._db_tailer.configured
        )

    @property
    def has_db_source(self) -> bool:
        return self._db_tailer is not None and self._db_tailer.configured

    def poll_file(self) -> list[LiveTraceEvent]:
        if self._closed or self._file_tailer is None:
            return []
        with self._file_lock:
            if self._closed:
                return []
            raw_events = self._file_tailer.poll()
        with self._dedup_lock:
            return self._deduplicate(raw_events)

    def poll_db(self) -> list[LiveTraceEvent]:
        if self._closed or self._db_tailer is None:
            return []
        with self._db_lock:
            if self._closed:
                self._db_tailer.close()
                return []
            try:
                raw_events = self._db_tailer.poll()
            finally:
                if self._closed:
                    self._db_tailer.close()
            if self._closed:
                return []
        with self._dedup_lock:
            return self._deduplicate(raw_events)

    def poll(self) -> list[LiveTraceEvent]:
        if self._closed:
            return []
        combined: list[LiveTraceEvent] = []
        if self._file_tailer is not None:
            with self._file_lock:
                file_events = [] if self._closed else self._file_tailer.poll()
            if file_events:
                with self._dedup_lock:
                    combined.extend(self._deduplicate(file_events))
        if not self._closed and self._db_tailer is not None:
            with self._db_lock:
                if self._closed:
                    self._db_tailer.close()
                    db_events = []
                else:
                    try:
                        db_events = self._db_tailer.poll()
                    finally:
                        if self._closed:
                            self._db_tailer.close()
                    if self._closed:
                        db_events = []
            if db_events:
                with self._dedup_lock:
                    combined.extend(self._deduplicate(db_events))
        return combined

    def _consume_cross_source_unidentified(
        self,
        event_source: TraceSource,
        fingerprint: tuple[str, int, str, str],
    ) -> bool:
        for other_source, counts in self._unmatched_unidentified.items():
            if other_source is event_source:
                continue
            available = counts.get(fingerprint, 0)
            if available > 0:
                if available == 1:
                    del counts[fingerprint]
                else:
                    counts[fingerprint] = available - 1
                return True
        return False

    def _increment_unidentified(
        self,
        event_source: TraceSource,
        fingerprint: tuple[str, int, str, str],
    ) -> None:
        counts = self._unmatched_unidentified[event_source]
        if fingerprint not in counts and len(counts) >= _MAX_SEEN_IDS:
            oldest = next(iter(counts))
            del counts[oldest]
        counts[fingerprint] = counts.get(fingerprint, 0) + 1

    def _add_identified_slot(
        self,
        call_id: str,
        event_source: TraceSource,
        fingerprint: tuple[str, int, str, str],
    ) -> None:
        source_map = self._unmatched_identified[event_source]
        if fingerprint not in source_map and len(source_map) >= _MAX_SEEN_IDS:
            oldest_fp = next(iter(source_map))
            evicted_ids = source_map.pop(oldest_fp)
            for evicted_id in evicted_ids:
                slots = self._identified_slot_index.get(evicted_id)
                if slots is not None:
                    try:
                        slots.remove((event_source, oldest_fp))
                    except ValueError:
                        pass
                    if not slots:
                        del self._identified_slot_index[evicted_id]
        source_map.setdefault(fingerprint, []).append(call_id)
        self._identified_slot_index.setdefault(call_id, []).append(
            (event_source, fingerprint)
        )

    def _consume_cross_source_identified(
        self,
        event_source: TraceSource,
        fingerprint: tuple[str, int, str, str],
    ) -> bool:
        for other_source, source_map in self._unmatched_identified.items():
            if other_source is event_source:
                continue
            call_ids = source_map.get(fingerprint)
            if not call_ids:
                continue
            matched_call_id = call_ids.pop(0)
            if not call_ids:
                del source_map[fingerprint]
            slots = self._identified_slot_index.get(matched_call_id)
            if slots is not None:
                try:
                    slots.remove((other_source, fingerprint))
                except ValueError:
                    pass
                if not slots:
                    del self._identified_slot_index[matched_call_id]
            return True
        return False

    def _retire_cross_source_identified(
        self,
        call_id: str,
        incoming_source: TraceSource,
    ) -> None:
        slots = self._identified_slot_index.get(call_id)
        if not slots:
            return
        remaining: list[tuple[TraceSource, tuple[str, int, str, str]]] = []
        for slot_source, slot_fp in slots:
            if slot_source is incoming_source:
                remaining.append((slot_source, slot_fp))
                continue
            source_map = self._unmatched_identified[slot_source]
            call_ids = source_map.get(slot_fp)
            if call_ids is not None:
                try:
                    call_ids.remove(call_id)
                except ValueError:
                    pass
                if not call_ids:
                    del source_map[slot_fp]
        if remaining:
            self._identified_slot_index[call_id] = remaining
        else:
            del self._identified_slot_index[call_id]

    def _record_explicit_source(self, call_id: str, event_source: TraceSource) -> int:
        if (
            call_id not in self._seen_explicit_sources
            and len(self._seen_explicit_sources) >= _MAX_SEEN_IDS
        ):
            oldest = next(iter(self._seen_explicit_sources))
            del self._seen_explicit_sources[oldest]
        sources = self._seen_explicit_sources.setdefault(call_id, set())
        sources.add(event_source)
        return len(sources)

    def _deduplicate(self, events: list[LiveTraceEvent]) -> list[LiveTraceEvent]:
        if not events:
            return []
        # Reserve cross-source matches for explicit IDs present in this batch before
        # running signature fallback so an earlier ID-less event cannot steal their slot.
        for event in events:
            if (
                event.explicit_id
                and has_reliable_call_id(event.call_id)
                and event.call_id in self._seen_explicit_status
            ):
                self._retire_cross_source_identified(event.call_id, event.source)

        accepted: list[LiveTraceEvent] = []
        for event in events:
            reliable_id = event.explicit_id and has_reliable_call_id(event.call_id)
            if reliable_id:
                previous = self._seen_explicit_status.get(event.call_id)
                if is_redundant_tool_status(previous, event.status):
                    # Explicit-ID cross-source match retires the other source's unmatched
                    # signature slot so a subsequent distinct ID-less call is never swallowed.
                    self._retire_cross_source_identified(event.call_id, event.source)
                    self._record_explicit_source(event.call_id, event.source)
                    continue

            fingerprint: tuple[str, int, str, str] | None = None
            if event.at > 0 and not event.is_handoff_only:
                args_text = _canonical_args_signature(serialize_preview(event.arguments))
                fingerprint = (
                    _normalize_name_key(event.name),
                    int(round(event.at * 1000.0)),
                    event.status.value,
                    args_text,
                )
                if reliable_id:
                    # Distinct reliable explicit IDs are never collapsed against each other;
                    # only match 1-to-1 against an earlier observation lacking reliable identity.
                    if self._consume_cross_source_unidentified(
                        event.source, fingerprint
                    ):
                        continue
                else:
                    if self._consume_cross_source_unidentified(
                        event.source, fingerprint
                    ) or self._consume_cross_source_identified(
                        event.source, fingerprint
                    ):
                        continue

            if reliable_id:
                self._retire_cross_source_identified(event.call_id, event.source)
                _record_seen(self._seen_explicit_status, event.call_id, event.status)
                seen_source_count = self._record_explicit_source(
                    event.call_id, event.source
                )
                if fingerprint is not None and seen_source_count == 1:
                    self._add_identified_slot(event.call_id, event.source, fingerprint)
            elif fingerprint is not None:
                self._increment_unidentified(event.source, fingerprint)
            accepted.append(event)
        return accepted

    def close(self) -> None:
        self._closed = True
        if self._db_tailer is None:
            return
        self._db_tailer.mark_closed()
        if self._db_lock.acquire(blocking=False):
            try:
                self._db_tailer.close()
            finally:
                self._db_lock.release()

    async def aclose(self) -> None:
        self.close()


def group_trace_events_for_turns(
    events: Sequence[LiveTraceEvent],
) -> list[tuple[ScenarioTurnRole, str, list[LiveTraceEvent], dict[str, str] | None]]:
    """Group trace events into ordered turn units while preserving handoffs and state updates.

    Each returned item is `(role, participant, tool_events, handoff)` ready to be materialized into
    a `scenario_turn` payload.
    """
    units: list[tuple[ScenarioTurnRole, str, list[LiveTraceEvent], dict[str, str] | None]] = []
    for event in events:
        if event.has_handoff:
            handoff = {"from": event.handoff_from, "to": event.handoff_to}
            tool_items = [] if event.is_handoff_only else [event]
            units.append((event.role, event.participant, tool_items, handoff))
            continue
        if event.is_handoff_only:
            continue
        if (
            units
            and units[-1][0] is event.role
            and units[-1][1] == event.participant
            and units[-1][3] is None
            and len(units[-1][2]) < SCENARIO_TURN_MAX_TOOL_CALLS
            and not any(existing.call_id == event.call_id for existing in units[-1][2])
        ):
            units[-1][2].append(event)
        else:
            units.append((event.role, event.participant, [event], None))
    return units


def build_trace_turn_payload(
    *,
    scenario_key: str,
    turn: int,
    role: ScenarioTurnRole,
    participant: str,
    start_ms: int,
    end_ms: int | None,
    events: Sequence[LiveTraceEvent],
    handoff: Mapping[str, str] | None,
    secret_values: tuple[str, ...],
) -> dict[str, Any]:
    truncated = len(events) > SCENARIO_TURN_MAX_TOOL_CALLS
    selected = list(events[:SCENARIO_TURN_MAX_TOOL_CALLS])
    tool_calls = [
        tool_call_dict_from_trace_event(event, secret_values=secret_values)
        for event in selected
    ]
    redacted_participant = mask_local_text(participant, secret_values)

    normalized_handoff: dict[str, str] | None = None
    if handoff is not None:
        redacted_from = mask_local_text(str(handoff.get("from") or ""), secret_values).strip()
        redacted_to = mask_local_text(str(handoff.get("to") or ""), secret_values).strip()
        if redacted_from and redacted_to:
            normalized_handoff = {"from": redacted_from, "to": redacted_to}

    return {
        "scenario_key": scenario_key,
        "turn": turn,
        "role": role.value,
        "participant": redacted_participant,
        "start_ms": start_ms,
        "end_ms": end_ms,
        "text": "",
        "truncated": truncated,
        "interrupted": False,
        "tool_calls": tool_calls,
        "handoff": normalized_handoff,
    }


def has_reliable_call_id(call_id: str) -> bool:
    """Return True when `call_id` carries an explicit provider/trace ID rather than a synthetic fallback."""
    normalized = call_id.strip()
    if not normalized:
        return False
    return _SYNTHETIC_CALL_ID_RE.match(normalized) is None


def parse_tool_call_status(raw: Any) -> ScenarioTurnToolCallStatus:
    text = str(raw or "").strip().lower()
    if text == ScenarioTurnToolCallStatus.PENDING.value:
        return ScenarioTurnToolCallStatus.PENDING
    if text == ScenarioTurnToolCallStatus.ERROR.value:
        return ScenarioTurnToolCallStatus.ERROR
    return ScenarioTurnToolCallStatus.OK


def is_redundant_tool_status(
    previous: ScenarioTurnToolCallStatus | None,
    incoming: ScenarioTurnToolCallStatus,
) -> bool:
    if previous is None:
        return False
    if previous is ScenarioTurnToolCallStatus.PENDING:
        return incoming is ScenarioTurnToolCallStatus.PENDING
    return True


def _canonical_args_signature(raw_args: str) -> str:
    stripped = raw_args.strip()
    if not stripped:
        return ""
    if stripped[0] in "{[":
        try:
            parsed = json.loads(stripped)
            return json.dumps(
                parsed, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            )
        except (ValueError, RecursionError):
            pass
    return stripped


def merge_voice_turn_tool_calls(
    existing_calls: Sequence[Mapping[str, Any]],
    trace_events: Sequence[LiveTraceEvent],
    *,
    secret_values: tuple[str, ...],
) -> tuple[list[dict[str, Any]], bool]:
    """Attach incrementally tailed coordinator tool calls onto an agent turn with identity-safe dedup.

    Calls with distinct reliable explicit IDs are always preserved even when they share identical
    names, statuses, and arguments. Signature matching is restricted to cross-source fallback when
    at least one side lacks a reliable explicit ID, matching at most one existing observation per
    signature so legitimate repeated calls never collapse.
    """
    merged: list[dict[str, Any]] = [
        dict(entry) for entry in existing_calls if isinstance(entry, Mapping)
    ]
    truncated = False
    if not trace_events:
        return merged, False

    index_by_id: dict[str, int] = {}
    open_identified_indices: dict[tuple[str, str, str], list[int]] = {}
    open_unidentified_indices: dict[tuple[str, str, str], list[int]] = {}
    existing_open_slot: dict[int, tuple[bool, tuple[str, str, str]]] = {}

    for idx, entry in enumerate(merged):
        call_id = str(entry.get("id") or "").strip()
        reliable = has_reliable_call_id(call_id)
        if reliable:
            index_by_id[call_id] = idx
        signature = (
            str(entry.get("name") or "").strip().lower(),
            str(entry.get("status") or "").strip().lower(),
            _canonical_args_signature(str(entry.get("args_preview") or "")),
        )
        existing_open_slot[idx] = (reliable, signature)
        target_map = open_identified_indices if reliable else open_unidentified_indices
        target_map.setdefault(signature, []).append(idx)

    def _retire_existing_index(idx: int) -> None:
        slot = existing_open_slot.pop(idx, None)
        if slot is None:
            return
        was_reliable, slot_sig = slot
        target_map = open_identified_indices if was_reliable else open_unidentified_indices
        bucket = target_map.get(slot_sig)
        if bucket is not None:
            try:
                bucket.remove(idx)
            except ValueError:
                pass
            if not bucket:
                del target_map[slot_sig]

    def _consume_signature(
        target_map: dict[tuple[str, str, str], list[int]],
        signature: tuple[str, str, str],
    ) -> bool:
        bucket = target_map.get(signature)
        if not bucket:
            return False
        matched_idx = bucket.pop(0)
        if not bucket:
            del target_map[signature]
        existing_open_slot.pop(matched_idx, None)
        return True

    prepared_events = [
        (
            event,
            tool_call_dict_from_trace_event(event, secret_values=secret_values),
        )
        for event in trace_events
    ]
    # Reserve existing slots that will match an explicit ID in this batch before
    # applying signature fallback so 1-to-1 matching is independent of batch order.
    for event, entry in prepared_events:
        entry_id = entry["id"]
        if event.explicit_id and has_reliable_call_id(entry_id) and entry_id in index_by_id:
            _retire_existing_index(index_by_id[entry_id])

    for event, entry in prepared_events:
        entry_id = entry["id"]
        entry_reliable = event.explicit_id and has_reliable_call_id(entry_id)
        if entry_reliable and entry_id in index_by_id:
            existing_idx = index_by_id[entry_id]
            _retire_existing_index(existing_idx)
            existing_status = parse_tool_call_status(merged[existing_idx].get("status"))
            if existing_status is ScenarioTurnToolCallStatus.PENDING and (
                event.status is not ScenarioTurnToolCallStatus.PENDING
            ):
                merged[existing_idx] = entry
            continue

        signature = (
            entry["name"].strip().lower(),
            entry["status"].strip().lower(),
            _canonical_args_signature(entry["args_preview"]),
        )
        if entry_reliable:
            if _consume_signature(open_unidentified_indices, signature):
                continue
        else:
            if _consume_signature(open_unidentified_indices, signature) or _consume_signature(
                open_identified_indices, signature
            ):
                continue

        if len(merged) >= SCENARIO_TURN_MAX_TOOL_CALLS:
            truncated = True
            continue
        if entry_reliable:
            index_by_id[entry_id] = len(merged)
        merged.append(entry)
    return merged, truncated


class VoiceTurnTraceCoordinator:
    """Parent-process coordinator combining LiveKit voice turns with incremental tool-trace events.

    Owns the single monotonic `turn` sequence for a voice trial so worker turns, handoffs, and
    mid-call tool traces interleave cleanly with spoken utterances without collisions or duplicates.
    """

    def __init__(
        self,
        *,
        scenario_key: str,
        emit: Callable[[Mapping[str, Any]], Awaitable[None]],
        trace_tailer: CompositeToolTraceTailer,
        secret_values: Sequence[str] = (),
        monotonic_clock: Callable[[], float] = time.monotonic,
        poll_interval_seconds: float | None = DEFAULT_LIVE_TRACE_POLL_INTERVAL_SECONDS,
    ) -> None:
        self._scenario_key = scenario_key
        self._emit = emit
        self._trace_tailer = trace_tailer
        self._secret_values = tuple(value for value in secret_values if value)
        self._monotonic_clock = monotonic_clock
        self._poll_interval_seconds = poll_interval_seconds
        try:
            self._started_monotonic = float(monotonic_clock())
        except Exception:  # noqa: BLE001
            self._started_monotonic = 0.0
        self._last_end_ms = 0
        self._next_turn = 0
        self._lock = asyncio.Lock()
        self._poll_task: asyncio.Task[None] | None = None
        self._closed = False
        self._emitted_tool_status: dict[str, ScenarioTurnToolCallStatus] = {}

    def _elapsed_ms(self) -> int:
        try:
            elapsed = max(0.0, float(self._monotonic_clock() - self._started_monotonic))
        except Exception:  # noqa: BLE001
            elapsed = 0.0
        return max(self._last_end_ms, int(round(elapsed * 1000.0)))

    async def _poll_trace_events(self) -> list[LiveTraceEvent]:
        if not self._trace_tailer.has_sources:
            return []
        if self._trace_tailer.has_db_source:
            return await asyncio.to_thread(self._trace_tailer.poll)
        return self._trace_tailer.poll_file()

    async def _emit_safe(self, payload: Mapping[str, Any]) -> None:
        try:
            await self._emit(payload)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - best-effort telemetry, never fails a call
            logger.warning(
                "voice_trace_turn_emit_failed scenario=%s turn=%s: %s",
                self._scenario_key,
                payload.get("turn"),
                type(exc).__name__,
            )

    def _record_emitted_tool_calls(self, tool_calls: Sequence[Any]) -> None:
        for call in tool_calls:
            if not isinstance(call, Mapping):
                continue
            call_id = str(call.get("id") or "").strip()
            if call_id:
                if has_reliable_call_id(call_id):
                    status = parse_tool_call_status(call.get("status"))
                    if not is_redundant_tool_status(
                        self._emitted_tool_status.get(call_id), status
                    ):
                        _record_seen(self._emitted_tool_status, call_id, status)

    def _filter_redundant_trace_events(
        self, events: Sequence[LiveTraceEvent]
    ) -> list[LiveTraceEvent]:
        filtered: list[LiveTraceEvent] = []
        for event in events:
            if (
                not event.is_handoff_only
                and not event.has_handoff
                and event.explicit_id
                and event.call_id
                and is_redundant_tool_status(
                    self._emitted_tool_status.get(event.call_id),
                    event.status,
                )
            ):
                continue
            filtered.append(event)
        return filtered

    def _filter_redundant_room_tool_calls(self, tool_calls: Sequence[Any]) -> list[Any]:
        filtered: list[Any] = []
        for call in tool_calls:
            if not isinstance(call, Mapping):
                filtered.append(call)
                continue
            call_id = str(call.get("id") or "").strip()
            if (
                call_id
                and has_reliable_call_id(call_id)
                and is_redundant_tool_status(
                    self._emitted_tool_status.get(call_id),
                    parse_tool_call_status(call.get("status")),
                )
            ):
                continue
            filtered.append(call)
        return filtered

    async def _emit_trace_units_locked(
        self,
        events: Sequence[LiveTraceEvent],
    ) -> None:
        filtered_events = self._filter_redundant_trace_events(events)
        if not filtered_events:
            return
        for role, participant, unit_events, handoff in group_trace_events_for_turns(filtered_events):
            now_ms = self._elapsed_ms()
            start_ms = self._last_end_ms
            end_ms = max(start_ms, now_ms)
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
            for event in unit_events:
                if event.explicit_id and event.call_id and not event.is_handoff_only:
                    _record_seen(self._emitted_tool_status, event.call_id, event.status)
            await self._emit_safe(payload)

    async def poll_once(self) -> None:
        if self._closed or not self._trace_tailer.has_sources:
            return
        async with self._lock:
            if self._closed:
                return
            events = await self._poll_trace_events()
            if events:
                await self._emit_trace_units_locked(events)

    async def _poll_loop(self) -> None:
        assert self._poll_interval_seconds is not None
        while not self._closed:
            await asyncio.sleep(self._poll_interval_seconds)
            if self._closed:
                return
            try:
                await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - best-effort telemetry
                logger.debug(
                    "voice_trace_poll_loop_error scenario=%s: %s",
                    self._scenario_key,
                    type(exc).__name__,
                )

    def start_polling(self) -> None:
        if (
            self._closed
            or self._poll_interval_seconds is None
            or self._poll_interval_seconds <= 0
            or not self._trace_tailer.has_sources
        ):
            return
        if self._poll_task is not None and not self._poll_task.done():
            return
        loop = asyncio.get_running_loop()
        self._poll_task = loop.create_task(self._poll_loop())

    async def on_voice_turn(self, payload: Mapping[str, Any]) -> None:
        async with self._lock:
            turn_payload = dict(payload)
            turn_payload["scenario_key"] = self._scenario_key
            role_text = str(turn_payload.get("role") or "").strip().lower()
            attach_events: list[LiveTraceEvent] = []
            if role_text == ScenarioTurnRole.AGENT.value and self._trace_tailer.has_sources:
                events = await self._poll_trace_events()
                if events:
                    separate_events: list[LiveTraceEvent] = []
                    for event in events:
                        if event.role is ScenarioTurnRole.WORKER or event.has_handoff or event.is_handoff_only:
                            separate_events.append(event)
                        else:
                            attach_events.append(event)
                    if separate_events:
                        await self._emit_trace_units_locked(separate_events)
                    attach_events = self._filter_redundant_trace_events(attach_events)

            raw_existing = turn_payload.get("tool_calls")
            has_existing = isinstance(raw_existing, Sequence) and not isinstance(
                raw_existing, (str, bytes)
            )
            filtered_existing = (
                self._filter_redundant_room_tool_calls(raw_existing) if has_existing else []
            )
            if attach_events:
                merged_calls, cut = merge_voice_turn_tool_calls(
                    filtered_existing,
                    attach_events,
                    secret_values=self._secret_values,
                )
                turn_payload["tool_calls"] = merged_calls
                if cut:
                    turn_payload["truncated"] = True
            elif has_existing:
                if filtered_existing:
                    turn_payload["tool_calls"] = filtered_existing
                else:
                    turn_payload.pop("tool_calls", None)

            final_tool_calls = turn_payload.get("tool_calls")
            if isinstance(final_tool_calls, Sequence) and not isinstance(
                final_tool_calls, (str, bytes)
            ):
                self._record_emitted_tool_calls(final_tool_calls)

            turn_payload["turn"] = self._next_turn
            self._next_turn += 1
            raw_end = turn_payload.get("end_ms")
            if isinstance(raw_end, int) and not isinstance(raw_end, bool) and raw_end > self._last_end_ms:
                self._last_end_ms = raw_end
            else:
                raw_start = turn_payload.get("start_ms")
                if (
                    isinstance(raw_start, int)
                    and not isinstance(raw_start, bool)
                    and raw_start > self._last_end_ms
                ):
                    self._last_end_ms = raw_start
            await self._emit_safe(turn_payload)

    async def stop_and_drain(self, *, skip_final_poll: bool = False) -> None:
        current = asyncio.current_task()
        cancelling = current is not None and getattr(current, "cancelling", lambda: 0)() > 0
        if self._poll_task is not None and not self._poll_task.done():
            self._poll_task.cancel()
            with contextlib.suppress(BaseException):
                await self._poll_task
        try:
            if not cancelling and not skip_final_poll and not self._closed:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(self.poll_once(), timeout=0.5)
        finally:
            self._closed = True
            self._trace_tailer.close()
