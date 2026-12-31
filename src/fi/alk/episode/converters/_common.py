"""Pure helpers shared by voice call converters."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _package_version
from typing import Any, Literal

from pydantic import JsonValue

from ..convert import ConvertContext
from ..coverage import CoverageFacts, build_coverage
from ..events import EVENT_SCHEMA_VERSION, EpisodeEvent
from ..ids import derive_episode_event_id, derive_episode_id
from ..models import (
    EPISODE_SCHEMA_VERSION,
    Cost,
    EpisodeVersion,
    Latency,
    ProviderAnalysis,
    ProviderRef,
    Recording,
    VoiceEpisode,
)

_SYNTHETIC_EVENT_TYPES = ("episode.started", "tool.unresolved", "episode.ended")

try:
    SDK_VERSION = _package_version("agent-learning-kit")
except PackageNotFoundError:  # pragma: no cover - source tree without install
    SDK_VERSION = "0.0.0+unknown"


def clean_utf8_text(value: str) -> str:
    """Replace lone UTF-16 surrogates so JSON serialization always succeeds."""
    try:
        value.encode("utf-8")
        return value
    except UnicodeEncodeError:
        return "".join("\ufffd" if 0xD800 <= ord(ch) <= 0xDFFF else ch for ch in value)


def non_empty_str(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return clean_utf8_text(value)
    return None


def version_to_str(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return clean_utf8_text(value.strip())
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return None


def finite_int_ms(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if value < 0:
        return None
    return int(round(value))


MAX_DURATION_MS = 86_400_000 * 365


def finite_nonneg_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        converted = float(value)
    except OverflowError:
        return None
    if not math.isfinite(converted) or converted < 0:
        return None
    return converted


def offset_wall_time(started_at: datetime | None, offset_sec: object) -> datetime | None:
    if started_at is None:
        return None
    seconds = finite_nonneg_float(offset_sec)
    if seconds is None:
        return None
    try:
        return started_at + timedelta(seconds=seconds)
    except (OverflowError, ValueError):
        return None


def sanitize_json_value(value: object) -> JsonValue:
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, str):
        return clean_utf8_text(value)
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Mapping):
        return {clean_utf8_text(str(k)): sanitize_json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [sanitize_json_value(item) for item in value]
    return clean_utf8_text(str(value))


def sanitize_json_dict(value: object) -> dict[str, JsonValue] | None:
    if not isinstance(value, Mapping):
        return None
    return {clean_utf8_text(str(k)): sanitize_json_value(v) for k, v in value.items()}


def parse_tool_arguments(raw: object) -> dict[str, JsonValue] | None:
    if isinstance(raw, Mapping):
        return sanitize_json_dict(raw)
    if isinstance(raw, str):
        text = clean_utf8_text(raw).strip()
        if not text:
            return None
        try:
            parsed = json.loads(text)
        except ValueError:
            return {"raw": text}
        if isinstance(parsed, Mapping):
            return sanitize_json_dict(parsed)
        return {"value": sanitize_json_value(parsed)}
    return None


def parse_bool_flag(value: object) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered == "true":
            return True
        if lowered == "false":
            return False
    return None


def assemble_episode(
    *,
    provider: str,
    provider_call_id: str,
    context: ConvertContext,
    provider_ref: ProviderRef | None,
    status: Literal["in_progress", "ended", "errored"],
    started_at: datetime | None,
    ended_at: datetime | None,
    direction: Literal["inbound", "outbound", "unknown"],
    end_reason: str | None,
    cost: Cost | None,
    latency: Sequence[Latency],
    analysis: ProviderAnalysis | None,
    recordings: Sequence[Recording],
    provider_log_url: str | None,
    body_events: Sequence[tuple[str, datetime | None, dict[str, JsonValue], str | None]],
    open_tool_ids: Sequence[str],
    unmapped_entries: Mapping[str, int],
) -> VoiceEpisode:
    episode_id = derive_episode_id(context.tenant_id, provider, provider_call_id)
    unit_id = context.unit_id

    raw_events: list[tuple[str, datetime | None, dict[str, JsonValue], str | None]] = [
        ("episode.started", started_at, {}, None),
        *body_events,
    ]
    for call_id in open_tool_ids:
        raw_events.append(
            (
                "tool.unresolved",
                ended_at,
                {"tool_call_id": call_id, "reason": "no_result_in_record"},
                None,
            )
        )
    if status != "in_progress":
        raw_events.append(("episode.ended", ended_at, {}, None))

    events = tuple(
        EpisodeEvent(
            schema_version=EVENT_SCHEMA_VERSION,
            event_id=derive_episode_event_id(episode_id, provider, seq),
            episode_id=episode_id,
            seq=seq,
            type=ev_type,
            source=provider,
            unit_id=unit_id,
            wall_time=wall_time,
            payload=payload,
            provider_raw_ref=raw_ref,
        )
        for seq, (ev_type, wall_time, payload, raw_ref) in enumerate(raw_events)
    )

    utterances = [ev for ev in events if ev.type == "utterance"]
    unmapped = {clean_utf8_text(k): v for k, v in sorted(unmapped_entries.items()) if v > 0}
    analysis_set = analysis is not None and any(
        value is not None
        for value in (
            analysis.summary,
            analysis.success,
            analysis.sentiment,
            analysis.structured,
        )
    )
    facts = CoverageFacts(
        status=status,
        utterance_count=len(utterances),
        fully_timed_utterance_count=sum(
            1
            for u in utterances
            if u.wall_time is not None and u.payload.get("duration_ms") is not None
        ),
        utterances_with_wall_time=sum(1 for u in utterances if u.wall_time is not None),
        entry_list_found=bool(unmapped)
        or any(ev.type not in _SYNTHETIC_EVENT_TYPES for ev in events),
        unresolved_tool_count=sum(1 for ev in events if ev.type == "tool.unresolved"),
        latency_count=len(latency),
        cost_total_present=cost is not None,
        cost_line_count=len(cost.breakdown) if cost is not None else 0,
        recording_count=len(recordings),
        provider_ref=provider_ref,
        end_reason=end_reason,
        direction=direction,
        analysis_field_set=analysis_set,
        provider_log_url=provider_log_url,
    )
    coverage = build_coverage(context.declared_capabilities, facts)

    return VoiceEpisode(
        schema_version=EPISODE_SCHEMA_VERSION,
        type="voice",
        sdk_version=SDK_VERSION,
        id=episode_id,
        version=EpisodeVersion(ended=ended_at is not None, event_count=len(events)),
        provider=provider,
        provider_call_id=provider_call_id,
        provider_ref=provider_ref,
        status=status,
        started_at=started_at,
        ended_at=ended_at,
        direction=direction,
        end_reason=end_reason,
        cost=cost,
        latency=tuple(latency),
        analysis=analysis,
        recordings=tuple(recordings),
        provider_log_url=provider_log_url,
        coverage=coverage,
        unmapped_entries=unmapped,
        events=events,
    )
