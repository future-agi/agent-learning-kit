"""Pure converter from a recorded Retell call object to a VoiceEpisode."""

from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import datetime
from typing import Any, Literal

from pydantic import JsonValue

from ..convert import ConvertContext, EpisodeConversionError
from ..models import (
    Cost,
    CostLine,
    Latency,
    ProviderAnalysis,
    ProviderRef,
    Recording,
    VoiceEpisode,
    money_to_micros,
    parse_record_time,
)
from ._common import (
    assemble_episode,
    clean_utf8_text,
    finite_int_ms,
    non_empty_str,
    offset_wall_time,
    parse_bool_flag,
    parse_tool_arguments,
    sanitize_json_dict,
    sanitize_json_value,
    version_to_str,
)

_RETELL_STATUS_MAP: dict[str, Literal["in_progress", "ended", "errored"]] = {
    "ended": "ended",
    "not_connected": "ended",
    "error": "errored",
    "registered": "in_progress",
    "ongoing": "in_progress",
}

_RETELL_LATENCY_MAP: tuple[
    tuple[str, Literal["e2e", "stt", "llm", "tts", "endpointing", "kb"]], ...
] = (
    ("e2e", "e2e"),
    ("stt", "stt"),
    ("asr", "stt"),
    ("llm", "llm"),
    ("tts", "tts"),
    ("endpointing", "endpointing"),
    ("knowledge_base", "kb"),
)

_RETELL_TRANSCRIPT_FIELDS: tuple[str, ...] = (
    "transcript_with_tool_calls",
    "scrubbed_transcript_with_tool_calls",
    "transcript_object",
    "scrubbed_transcript_object",
)


def _retell_direction(record: Mapping[str, Any]) -> Literal["inbound", "outbound", "unknown"]:
    raw = record.get("direction")
    if isinstance(raw, str):
        lowered = raw.strip().lower()
        if lowered == "inbound":
            return "inbound"
        if lowered == "outbound":
            return "outbound"
    return "unknown"


def _retell_status(
    record: Mapping[str, Any], ended_at: datetime | None
) -> Literal["in_progress", "ended", "errored"]:
    raw = record.get("call_status")
    if isinstance(raw, str):
        mapped = _RETELL_STATUS_MAP.get(raw.strip().lower())
        if mapped is not None:
            return mapped
    return "ended" if ended_at is not None else "in_progress"


def _retell_cost_component(
    product: str,
) -> Literal["stt", "llm", "tts", "platform", "transport", "other"]:
    lowered = product.lower()
    if any(tok in lowered for tok in ("stt", "transcrib", "deepgram", "asr")):
        return "stt"
    if any(tok in lowered for tok in ("tts", "elevenlabs", "cartesia", "voice", "playht")):
        return "tts"
    if any(tok in lowered for tok in ("llm", "gpt", "claude", "gemini", "model")):
        return "llm"
    if any(tok in lowered for tok in ("telephony", "twilio", "sip", "transport", "phone")):
        return "transport"
    if "retell" in lowered or "platform" in lowered:
        return "platform"
    return "other"


def _retell_cost(record: Mapping[str, Any]) -> Cost | None:
    raw = record.get("call_cost")
    if not isinstance(raw, Mapping):
        return None
    breakdown: list[CostLine] = []
    products = raw.get("product_costs")
    if isinstance(products, list):
        for item in products:
            if not isinstance(item, Mapping):
                continue
            micros = money_to_micros(item.get("cost"), in_cents=True)
            if micros is None:
                continue
            product_name = non_empty_str(item.get("product")) or "other"
            component = _retell_cost_component(product_name)
            breakdown.append(
                CostLine(
                    component=component,
                    label=product_name,
                    amount_micros=micros,
                    tokens_in=None,
                    tokens_out=None,
                )
            )
    total_micros = money_to_micros(raw.get("combined_cost"), in_cents=True)
    if total_micros is None:
        if not breakdown:
            return None
        total_micros = sum(line.amount_micros for line in breakdown)
    return Cost(amount_micros=total_micros, currency="USD", breakdown=tuple(breakdown))


def _retell_latency(record: Mapping[str, Any]) -> list[Latency]:
    raw = record.get("latency")
    if not isinstance(raw, Mapping):
        return []
    out: list[Latency] = []
    seen_metrics: set[str] = set()
    for key, metric in _RETELL_LATENCY_MAP:
        if metric in seen_metrics:
            continue
        bucket = raw.get(key)
        if not isinstance(bucket, Mapping):
            continue
        avg_ms = finite_int_ms(bucket.get("avg"))
        p50_ms = finite_int_ms(bucket.get("p50"))
        p90_ms = finite_int_ms(bucket.get("p90"))
        p99_ms = finite_int_ms(bucket.get("p99"))
        if (avg_ms, p50_ms, p90_ms, p99_ms) == (None, None, None, None):
            continue
        seen_metrics.add(metric)
        out.append(
            Latency(
                metric=metric,
                avg_ms=avg_ms,
                p50_ms=p50_ms,
                p90_ms=p90_ms,
                p99_ms=p99_ms,
            )
        )
    return out


def _retell_recordings(record: Mapping[str, Any]) -> list[Recording]:
    found: list[Recording] = []
    seen: set[tuple[str, str | None, str]] = set()

    def _add(
        kind: Literal["mono", "stereo", "multi_channel"],
        channel: Literal["combined", "agent", "caller"] | None,
        url: object,
    ) -> None:
        uri = non_empty_str(url)
        if uri is None:
            return
        key = (kind, channel, uri)
        if key not in seen:
            seen.add(key)
            found.append(Recording(kind=kind, channel=channel, uri=uri, expires_at=None))

    _add("mono", "combined", record.get("recording_url") or record.get("scrubbed_recording_url"))
    _add(
        "multi_channel",
        "combined",
        record.get("recording_multi_channel_url")
        or record.get("scrubbed_recording_multi_channel_url"),
    )
    return found


def _retell_analysis(record: Mapping[str, Any]) -> ProviderAnalysis | None:
    raw = record.get("call_analysis")
    if not isinstance(raw, Mapping):
        return None
    summary = non_empty_str(raw.get("call_summary"))
    success = parse_bool_flag(raw.get("call_successful"))
    sentiment = non_empty_str(raw.get("user_sentiment"))
    structured = sanitize_json_dict(raw.get("custom_analysis_data"))
    if summary is None and success is None and sentiment is None and structured is None:
        return None
    return ProviderAnalysis(
        summary=summary,
        success=success,
        sentiment=sentiment,
        structured=structured,
    )


def _word_timing(
    entry: Mapping[str, Any], started_at: datetime | None
) -> tuple[datetime | None, int | None]:
    words = entry.get("words")
    if not isinstance(words, list) or not words:
        return None, None
    starts: list[float] = []
    ends: list[float] = []
    for word in words:
        if not isinstance(word, Mapping):
            continue
        st = word.get("start")
        en = word.get("end")
        if (
            not isinstance(st, bool)
            and isinstance(st, (int, float))
            and math.isfinite(st)
            and st >= 0
        ):
            starts.append(float(st))
        if (
            not isinstance(en, bool)
            and isinstance(en, (int, float))
            and math.isfinite(en)
            and en >= 0
        ):
            ends.append(float(en))
    if not starts:
        return None, None
    first_start = starts[0]
    wall_time = offset_wall_time(started_at, first_start)
    duration_ms = None
    if ends and ends[-1] >= first_start:
        span_ms = (ends[-1] - first_start) * 1000.0
        if math.isfinite(span_ms):
            try:
                duration_ms = int(round(span_ms))
            except (OverflowError, ValueError):
                duration_ms = None
    return wall_time, duration_ms


def convert_retell_call(record: Mapping[str, Any], context: ConvertContext) -> VoiceEpisode:
    provider_call_id = non_empty_str(record.get("call_id"))
    if provider_call_id is None:
        raise EpisodeConversionError("call_id_missing")

    started_at = parse_record_time(record.get("start_timestamp"))
    ended_at = parse_record_time(record.get("end_timestamp"))
    status = _retell_status(record, ended_at)
    if status == "in_progress":
        ended_at = None

    agent_id = non_empty_str(record.get("agent_id"))
    version_str = version_to_str(record.get("agent_version"))
    provider_ref = (
        ProviderRef(provider="retell", id=agent_id, version=version_str)
        if agent_id is not None
        else None
    )

    entries_raw: Any = None
    source_field = _RETELL_TRANSCRIPT_FIELDS[0]
    for field_name in _RETELL_TRANSCRIPT_FIELDS:
        candidate = record.get(field_name)
        if isinstance(candidate, list):
            entries_raw = candidate
            source_field = field_name
            break

    body_events: list[tuple[str, datetime | None, dict[str, JsonValue], str | None]] = []
    unmapped: dict[str, int] = {}
    started_tool_ids: set[str] = set()
    open_tool_ids: list[str] = []

    if isinstance(entries_raw, list):
        for idx, entry in enumerate(entries_raw):
            if not isinstance(entry, Mapping):
                unmapped["non_object"] = unmapped.get("non_object", 0) + 1
                continue
            role = entry.get("role")
            role_key = clean_utf8_text(role) if isinstance(role, str) and role else "unknown"
            raw_ref = f"{source_field}[{idx}]"

            if role in ("agent", "user"):
                mapped_role: Literal["agent", "caller"] = "agent" if role == "agent" else "caller"
                text_raw = entry.get("content")
                text = clean_utf8_text(text_raw) if isinstance(text_raw, str) else ""
                wall_time, duration_ms = _word_timing(entry, started_at)
                body_events.append(
                    (
                        "utterance",
                        wall_time,
                        {"role": mapped_role, "text": text, "duration_ms": duration_ms},
                        raw_ref,
                    )
                )
            elif role == "tool_call_invocation":
                call_id = non_empty_str(entry.get("tool_call_id")) or f"retell_tool_{idx}"
                if call_id in started_tool_ids:
                    unmapped["duplicate_tool_call"] = unmapped.get("duplicate_tool_call", 0) + 1
                    continue
                wall_time = offset_wall_time(started_at, entry.get("time_sec"))
                started_tool_ids.add(call_id)
                open_tool_ids.append(call_id)
                body_events.append(
                    (
                        "tool.started",
                        wall_time,
                        {
                            "tool_call_id": call_id,
                            "name": non_empty_str(entry.get("name")),
                            "arguments": parse_tool_arguments(entry.get("arguments")),
                        },
                        raw_ref,
                    )
                )
            elif role == "tool_call_result":
                call_id = non_empty_str(entry.get("tool_call_id"))
                if call_id is None or call_id not in open_tool_ids:
                    unmapped[role_key] = unmapped.get(role_key, 0) + 1
                    continue
                open_tool_ids.remove(call_id)
                wall_time = offset_wall_time(started_at, entry.get("time_sec"))
                result_val = sanitize_json_value(entry.get("content"))
                err_msg = non_empty_str(entry.get("error"))
                failed = entry.get("successful") is False or err_msg is not None
                if failed:
                    body_events.append(
                        (
                            "tool.failed",
                            wall_time,
                            {
                                "tool_call_id": call_id,
                                "error": err_msg or "tool_call_failed",
                                "result": result_val,
                            },
                            raw_ref,
                        )
                    )
                else:
                    body_events.append(
                        (
                            "tool.completed",
                            wall_time,
                            {"tool_call_id": call_id, "result": result_val},
                            raw_ref,
                        )
                    )
            else:
                unmapped[role_key] = unmapped.get(role_key, 0) + 1

    return assemble_episode(
        provider="retell",
        provider_call_id=provider_call_id,
        context=context,
        provider_ref=provider_ref,
        status=status,
        started_at=started_at,
        ended_at=ended_at,
        direction=_retell_direction(record),
        end_reason=non_empty_str(record.get("disconnection_reason")),
        cost=_retell_cost(record),
        latency=_retell_latency(record),
        analysis=_retell_analysis(record),
        recordings=_retell_recordings(record),
        provider_log_url=non_empty_str(record.get("public_log_url")),
        body_events=body_events,
        open_tool_ids=open_tool_ids,
        unmapped_entries=unmapped,
    )
