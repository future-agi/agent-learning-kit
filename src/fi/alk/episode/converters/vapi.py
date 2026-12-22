"""Pure converter from a recorded Vapi call object to a VoiceEpisode."""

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
    parse_bool_flag,
    parse_tool_arguments,
    sanitize_json_dict,
    sanitize_json_value,
    version_to_str,
)

_VAPI_STATUS_MAP: dict[str, Literal["in_progress", "ended", "errored"]] = {
    "ended": "ended",
    "failed": "errored",
    "error": "errored",
    "not-found": "errored",
    "deletion-failed": "errored",
    "queued": "in_progress",
    "ringing": "in_progress",
    "in-progress": "in_progress",
    "forwarding": "in_progress",
}

_VAPI_COST_COMPONENTS: dict[str, Literal["stt", "llm", "tts", "platform", "transport", "other"]] = {
    "stt": "stt",
    "llm": "llm",
    "tts": "tts",
    "vapi": "platform",
    "transport": "transport",
}

_VAPI_LATENCY_METRICS: tuple[tuple[str, Literal["e2e", "stt", "llm", "tts", "endpointing"]], ...] = (
    ("turnLatencyAverage", "e2e"),
    ("transcriberLatencyAverage", "stt"),
    ("modelLatencyAverage", "llm"),
    ("voiceLatencyAverage", "tts"),
    ("endpointingLatencyAverage", "endpointing"),
)


def _vapi_direction(record: Mapping[str, Any]) -> Literal["inbound", "outbound", "unknown"]:
    call_type = record.get("type")
    if call_type == "inboundPhoneCall":
        return "inbound"
    if call_type == "outboundPhoneCall":
        return "outbound"
    return "unknown"


def _vapi_status(
    record: Mapping[str, Any], ended_at: datetime | None
) -> Literal["in_progress", "ended", "errored"]:
    raw = record.get("status")
    if isinstance(raw, str):
        mapped = _VAPI_STATUS_MAP.get(raw.strip().lower())
        if mapped is not None:
            return mapped
    return "ended" if ended_at is not None else "in_progress"


def _vapi_turn_duration_ms(entry: Mapping[str, Any], wall_time: datetime | None) -> int | None:
    end_time = parse_record_time(entry.get("endTime"))
    span_ms: int | None = None
    if wall_time is not None and end_time is not None:
        diff_ms = (end_time - wall_time).total_seconds() * 1000.0
        if math.isfinite(diff_ms) and diff_ms >= 0:
            span_ms = int(round(diff_ms))

    raw_dur = entry.get("duration")
    if (
        not isinstance(raw_dur, bool)
        and isinstance(raw_dur, (int, float))
        and (not isinstance(raw_dur, float) or math.isfinite(raw_dur))
        and raw_dur >= 0
    ):
        if raw_dur == 0:
            return 0
        if span_ms is not None:
            as_sec_ms = float(raw_dur) * 1000.0
            as_ms = float(raw_dur)
            if abs(as_sec_ms - span_ms) < abs(as_ms - span_ms):
                return int(round(as_sec_ms))
            return int(round(as_ms))
        if isinstance(raw_dur, float):
            return int(round(raw_dur * 1000.0))
        return int(raw_dur)

    return span_ms


def _vapi_cost(record: Mapping[str, Any]) -> Cost | None:
    breakdown_raw = record.get("costBreakdown")
    breakdown: list[CostLine] = []
    if isinstance(breakdown_raw, Mapping):
        for key in sorted(breakdown_raw):
            key_str = str(key)
            if key_str == "total" or key_str.endswith(("Tokens", "Characters")):
                continue
            micros = money_to_micros(breakdown_raw[key], in_cents=False)
            if micros is None:
                continue
            component = _VAPI_COST_COMPONENTS.get(key_str, "other")
            label = None if component != "other" else clean_utf8_text(key_str)
            tokens_in = None
            tokens_out = None
            if component == "llm":
                raw_in = breakdown_raw.get("llmPromptTokens")
                raw_out = breakdown_raw.get("llmCompletionTokens")
                if isinstance(raw_in, int) and not isinstance(raw_in, bool) and raw_in >= 0:
                    tokens_in = raw_in
                if isinstance(raw_out, int) and not isinstance(raw_out, bool) and raw_out >= 0:
                    tokens_out = raw_out
            breakdown.append(
                CostLine(
                    component=component,
                    label=label,
                    amount_micros=micros,
                    tokens_in=tokens_in,
                    tokens_out=tokens_out,
                )
            )
    total_raw = record.get("cost")
    if total_raw is None and isinstance(breakdown_raw, Mapping):
        total_raw = breakdown_raw.get("total")
    total_micros = money_to_micros(total_raw, in_cents=False)
    if total_micros is None:
        if not breakdown:
            return None
        total_micros = sum(line.amount_micros for line in breakdown)
    return Cost(amount_micros=total_micros, currency="USD", breakdown=tuple(breakdown))


def _vapi_latency(artifact: Mapping[str, Any]) -> list[Latency]:
    metrics = artifact.get("performanceMetrics")
    if not isinstance(metrics, Mapping):
        return []
    out: list[Latency] = []
    for field_name, metric_name in _VAPI_LATENCY_METRICS:
        avg_ms = finite_int_ms(metrics.get(field_name))
        if avg_ms is not None:
            out.append(
                Latency(
                    metric=metric_name,
                    avg_ms=avg_ms,
                    p50_ms=None,
                    p90_ms=None,
                    p99_ms=None,
                )
            )
    return out


def _vapi_recordings(record: Mapping[str, Any], artifact: Mapping[str, Any]) -> list[Recording]:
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

    recording_obj = artifact.get("recording")
    if isinstance(recording_obj, Mapping):
        mono = recording_obj.get("mono")
        if isinstance(mono, Mapping):
            _add("mono", "combined", mono.get("combinedUrl"))
            _add("mono", "agent", mono.get("assistantUrl"))
            _add("mono", "caller", mono.get("customerUrl"))
        _add("stereo", None, recording_obj.get("stereoUrl"))

    _add("mono", "combined", artifact.get("recordingUrl") or record.get("recordingUrl"))
    _add(
        "stereo",
        None,
        artifact.get("stereoRecordingUrl") or record.get("stereoRecordingUrl"),
    )
    return found


def _vapi_analysis(record: Mapping[str, Any]) -> ProviderAnalysis | None:
    raw = record.get("analysis")
    if not isinstance(raw, Mapping):
        return None
    summary = non_empty_str(raw.get("summary"))
    success = parse_bool_flag(raw.get("successEvaluation"))
    structured = sanitize_json_dict(raw.get("structuredData"))
    if summary is None and success is None and structured is None:
        return None
    return ProviderAnalysis(
        summary=summary,
        success=success,
        sentiment=None,
        structured=structured,
    )


def convert_vapi_call(record: Mapping[str, Any], context: ConvertContext) -> VoiceEpisode:
    provider_call_id = non_empty_str(record.get("id"))
    if provider_call_id is None:
        raise EpisodeConversionError("call_id_missing")

    artifact = record.get("artifact")
    artifact_map: Mapping[str, Any] = artifact if isinstance(artifact, Mapping) else {}

    started_at = parse_record_time(record.get("startedAt"))
    ended_at = parse_record_time(record.get("endedAt"))
    status = _vapi_status(record, ended_at)
    if status == "in_progress":
        ended_at = None

    assistant_id = non_empty_str(record.get("assistantId"))
    assistant_version = version_to_str(record.get("assistantVersion"))
    provider_ref = (
        ProviderRef(provider="vapi", id=assistant_id, version=assistant_version)
        if assistant_id is not None
        else None
    )

    messages_raw = artifact_map.get("messages")
    if not isinstance(messages_raw, list):
        messages_raw = record.get("messages")

    body_events: list[tuple[str, datetime | None, dict[str, JsonValue], str | None]] = []
    unmapped: dict[str, int] = {}
    started_tool_ids: set[str] = set()
    open_tool_ids: list[str] = []

    if isinstance(messages_raw, list):
        for idx, entry in enumerate(messages_raw):
            if not isinstance(entry, Mapping):
                unmapped["non_object"] = unmapped.get("non_object", 0) + 1
                continue
            role = entry.get("role")
            role_key = clean_utf8_text(role) if isinstance(role, str) and role else "unknown"
            wall_time = parse_record_time(entry.get("time"))
            raw_ref = f"artifact.messages[{idx}]"

            if role in ("bot", "assistant", "user", "customer"):
                mapped_role: Literal["agent", "caller"] = (
                    "agent" if role in ("bot", "assistant") else "caller"
                )
                text_raw = entry.get("message")
                if not isinstance(text_raw, str):
                    text_raw = entry.get("content") if isinstance(entry.get("content"), str) else ""
                text = clean_utf8_text(text_raw)
                duration_ms = _vapi_turn_duration_ms(entry, wall_time)
                body_events.append(
                    (
                        "utterance",
                        wall_time,
                        {"role": mapped_role, "text": text, "duration_ms": duration_ms},
                        raw_ref,
                    )
                )
            elif role in ("tool_calls", "tool-calls"):
                calls = entry.get("toolCalls")
                if not isinstance(calls, list):
                    calls = entry.get("tool_calls")
                if not isinstance(calls, list) or not calls:
                    unmapped[role_key] = unmapped.get(role_key, 0) + 1
                    continue
                for call_idx, call in enumerate(calls):
                    if not isinstance(call, Mapping):
                        unmapped[role_key] = unmapped.get(role_key, 0) + 1
                        continue
                    call_id = non_empty_str(call.get("id")) or f"vapi_tool_{idx}_{call_idx}"
                    if call_id in started_tool_ids:
                        unmapped["duplicate_tool_call"] = (
                            unmapped.get("duplicate_tool_call", 0) + 1
                        )
                        continue
                    fn = call.get("function")
                    fn_map: Mapping[str, Any] = fn if isinstance(fn, Mapping) else {}
                    name = non_empty_str(fn_map.get("name")) or non_empty_str(call.get("name"))
                    raw_args = (
                        fn_map.get("arguments")
                        if "arguments" in fn_map
                        else call.get("arguments")
                    )
                    started_tool_ids.add(call_id)
                    open_tool_ids.append(call_id)
                    body_events.append(
                        (
                            "tool.started",
                            wall_time,
                            {
                                "tool_call_id": call_id,
                                "name": name,
                                "arguments": parse_tool_arguments(raw_args),
                            },
                            f"{raw_ref}.toolCalls[{call_idx}]",
                        )
                    )
            elif role in ("tool_call_result", "tool-call-result"):
                call_id = non_empty_str(entry.get("toolCallId")) or non_empty_str(
                    entry.get("tool_call_id")
                )
                if call_id is None or call_id not in open_tool_ids:
                    unmapped[role_key] = unmapped.get(role_key, 0) + 1
                    continue
                open_tool_ids.remove(call_id)
                err_msg = non_empty_str(entry.get("error"))
                result_val = sanitize_json_value(entry.get("result"))
                if err_msg is not None:
                    body_events.append(
                        (
                            "tool.failed",
                            wall_time,
                            {"tool_call_id": call_id, "error": err_msg, "result": result_val},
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
        provider="vapi",
        provider_call_id=provider_call_id,
        context=context,
        provider_ref=provider_ref,
        status=status,
        started_at=started_at,
        ended_at=ended_at,
        direction=_vapi_direction(record),
        end_reason=non_empty_str(record.get("endedReason")),
        cost=_vapi_cost(record),
        latency=_vapi_latency(artifact_map),
        analysis=_vapi_analysis(record),
        recordings=_vapi_recordings(record, artifact_map),
        provider_log_url=non_empty_str(artifact_map.get("logUrl")),
        body_events=body_events,
        open_tool_ids=open_tool_ids,
        unmapped_entries=unmapped,
    )
