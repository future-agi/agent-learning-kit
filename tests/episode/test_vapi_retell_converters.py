"""Tests for the built-in Vapi and Retell Episode converters."""

from __future__ import annotations

import json

import pytest

from fi.alk.episode import (
    VOICE_CAPABILITIES,
    EpisodeConversionError,
    check_conformance,
    convert_call,
    episode_from_json,
    episode_to_json,
    registered_providers,
)

ALL_CAPABILITIES = list(VOICE_CAPABILITIES)
CONTEXT = {
    "tenant_id": "0b7e6a52-3c1d-4f6e-9a61-2f1c5d8e9a10",
    "unit_id": "main",
    "declared_capabilities": ALL_CAPABILITIES,
}


def _vapi_record() -> dict:
    return {
        "id": "vapi-call-1",
        "type": "outboundPhoneCall",
        "status": "ended",
        "assistantId": "asst-123",
        "assistantVersion": "2",
        "startedAt": "2026-09-01T10:00:02.000Z",
        "endedAt": "2026-09-01T10:00:24.000Z",
        "endedReason": "customer-ended-call",
        "cost": 0.0834,
        "costBreakdown": {
            "stt": 0.012,
            "llm": 0.0312,
            "tts": 0.021,
            "vapi": 0.015,
            "transport": 0.0042,
            "llmPromptTokens": 420,
            "llmCachedPromptTokens": 1200,
            "llmCompletionTokens": 95,
        },
        "analysis": {
            "summary": "Booked Tuesday morning.",
            "successEvaluation": "true",
            "structuredData": {"slot": "Tuesday 09:00"},
        },
        "artifact": {
            "logUrl": "https://storage.example.com/logs/vapi-1.jsonl.gz",
            "recording": {
                "mono": {
                    "combinedUrl": "https://storage.example.com/vapi-1/mono.wav",
                    "assistantUrl": "https://storage.example.com/vapi-1/agent.wav",
                    "customerUrl": "https://storage.example.com/vapi-1/caller.wav",
                },
                "stereoUrl": "https://storage.example.com/vapi-1/stereo.wav",
            },
            "performanceMetrics": {
                "turnLatencyAverage": 850,
                "transcriberLatencyAverage": 110,
                "modelLatencyAverage": 380,
                "voiceLatencyAverage": 213.3,
                "endpointingLatencyAverage": 146.7,
            },
            "messages": [
                {"role": "system", "message": "Be polite.", "time": 1788256802000, "duration": 0},
                {
                    "role": "bot",
                    "message": "Hello, how can I help?",
                    "time": 1788256802800,
                    "endTime": 1788256805600,
                    "duration": 2800,
                },
                {
                    "role": "user",
                    "message": "Book Tuesday morning.",
                    "time": 1788256806500,
                    "endTime": 1788256809700,
                    "duration": 3200,
                },
                {
                    "role": "tool_calls",
                    "time": 1788256809800,
                    "toolCalls": [
                        {
                            "id": "tc-1",
                            "function": {
                                "name": "book_slot",
                                "arguments": '{"day": "Tuesday"}',
                            },
                        }
                    ],
                },
                {
                    "role": "tool_call_result",
                    "time": 1788256810100,
                    "toolCallId": "tc-1",
                    "result": {"confirmed": True},
                },
            ],
        },
    }


def _retell_record() -> dict:
    return {
        "call_id": "retell-call-1",
        "direction": "inbound",
        "call_status": "ended",
        "agent_id": "agent-99",
        "agent_version": 4,
        "start_timestamp": 1788256800000,
        "end_timestamp": 1788256820000,
        "disconnection_reason": "user_hangup",
        "public_log_url": "https://storage.example.com/logs/retell-1.txt",
        "recording_url": "https://storage.example.com/retell-1/mono.wav",
        "recording_multi_channel_url": "https://storage.example.com/retell-1/multi.wav",
        "call_cost": {
            "combined_cost": 4.25,
            "product_costs": [
                {"product": "elevenlabs_tts", "cost": 1.25},
                {"product": "gpt_4_1_llm", "cost": 3.0},
            ],
        },
        "latency": {
            "e2e": {"p50": 720, "p90": 950, "p99": 1100},
            "llm": {"p50": 310, "p90": 420},
            "tts": {"p50": 180},
        },
        "call_analysis": {
            "call_summary": "Resolved order inquiry.",
            "call_successful": True,
            "user_sentiment": "Positive",
            "custom_analysis_data": {"order_id": "ORD-7"},
        },
        "transcript_with_tool_calls": [
            {
                "role": "agent",
                "content": "Welcome to Support.",
                "words": [{"word": "Welcome", "start": 0.5, "end": 1.5}],
            },
            {
                "role": "user",
                "content": "Check order ORD-7.",
                "words": [{"word": "Check", "start": 2.0, "end": 3.2}],
            },
            {
                "role": "tool_call_invocation",
                "tool_call_id": "rt-1",
                "name": "lookup_order",
                "arguments": '{"order_id": "ORD-7"}',
                "time_sec": 4.2,
            },
            {
                "role": "tool_call_result",
                "tool_call_id": "rt-1",
                "content": "Shipped",
                "successful": True,
                "time_sec": 4.85,
            },
            {"role": "node_transition", "content": "support -> closing"},
        ],
    }


def test_builtin_converters_are_registered():
    assert registered_providers() == ("retell", "vapi")


@pytest.mark.parametrize(("provider", "factory"), [("vapi", _vapi_record), ("retell", _retell_record)])
def test_converters_pass_conformance_and_are_byte_deterministic(provider, factory):
    first = convert_call(provider, factory(), CONTEXT)
    second = convert_call(provider, factory(), CONTEXT)
    assert check_conformance(first, CONTEXT) == ()
    assert [entry["capability"] for entry in first["coverage"]] == ALL_CAPABILITIES
    assert episode_to_json(episode_from_json(json.dumps(first))) == episode_to_json(
        episode_from_json(json.dumps(second))
    )


def test_vapi_cost_excludes_token_counts_and_keeps_unknown_money_fields():
    rec = _vapi_record()
    rec.pop("cost")
    rec["costBreakdown"]["llmCachedPromptTokens"] = 1200
    rec["costBreakdown"]["voicemailDetectionCost"] = 0.002
    episode = convert_call("vapi", rec, CONTEXT)
    assert check_conformance(episode, CONTEXT) == ()
    labels = {line["label"] for line in episode["cost"]["breakdown"]}
    assert "llmCachedPromptTokens" not in labels
    assert "voicemailDetectionCost" in labels
    assert episode["cost"]["amount_micros"] == 85400


def test_vapi_started_at_is_null_when_only_created_at_is_present():
    rec = {
        "id": "vapi-unanswered",
        "status": "ended",
        "createdAt": "2026-09-01T10:00:00.000Z",
        "endedAt": "2026-09-01T10:00:40.000Z",
        "endedReason": "customer-did-not-answer",
    }
    episode = convert_call("vapi", rec, CONTEXT)
    assert check_conformance(episode, CONTEXT) == ()
    assert episode["started_at"] is None
    assert episode["ended_at"] == "2026-09-01T10:00:40Z"


def test_vapi_turn_duration_handles_seconds_milliseconds_and_endtime_fallback():
    rec = _vapi_record()
    rec["artifact"]["messages"] = [
        {
            "role": "bot",
            "message": "Seconds duration",
            "time": 1788256800000,
            "endTime": 1788256801700,
            "duration": 2.01,
        },
        {
            "role": "user",
            "message": "Milliseconds duration",
            "time": 1788256802000,
            "endTime": 1788256805140,
            "duration": 3140,
        },
        {
            "role": "bot",
            "message": "Derived from endTime",
            "time": 1788256806000,
            "endTime": 1788256807500,
        },
    ]
    episode = convert_call("vapi", rec, CONTEXT)
    assert check_conformance(episode, CONTEXT) == ()
    utterances = [ev for ev in episode["events"] if ev["type"] == "utterance"]
    assert [u["payload"]["duration_ms"] for u in utterances] == [2010, 3140, 1500]
    timing_cov = next(c for c in episode["coverage"] if c["capability"] == "turn_timing")
    assert timing_cov == {"capability": "turn_timing", "status": "observed", "reason": None}


def test_vapi_assistant_version_and_errored_statuses():
    episode = convert_call("vapi", _vapi_record(), CONTEXT)
    assert episode["provider_ref"] == {"provider": "vapi", "id": "asst-123", "version": "2"}
    ver_cov = next(c for c in episode["coverage"] if c["capability"] == "agent_version")
    assert ver_cov == {"capability": "agent_version", "status": "observed", "reason": None}

    for status_name in ("not-found", "deletion-failed"):
        err_ep = convert_call("vapi", {"id": f"v-{status_name}", "status": status_name}, CONTEXT)
        assert check_conformance(err_ep, CONTEXT) == ()
        assert err_ep["status"] == "errored"
        assert err_ep["events"][-1]["type"] == "episode.ended"


def test_retell_tool_time_sec_is_offset_from_started_at():
    episode = convert_call("retell", _retell_record(), CONTEXT)
    assert check_conformance(episode, CONTEXT) == ()
    started = next(ev for ev in episode["events"] if ev["type"] == "tool.started")
    completed = next(ev for ev in episode["events"] if ev["type"] == "tool.completed")
    assert started["wall_time"] == "2026-09-01T10:00:04.200000Z"
    assert completed["wall_time"] == "2026-09-01T10:00:04.850000Z"


def test_retell_not_connected_is_terminal_status():
    episode = convert_call(
        "retell",
        {
            "call_id": "retell-nc",
            "call_status": "not_connected",
            "disconnection_reason": "dial_no_answer",
        },
        CONTEXT,
    )
    assert check_conformance(episode, CONTEXT) == ()
    assert episode["status"] == "ended"
    assert episode["events"][-1]["type"] == "episode.ended"
    transcript_cov = next(c for c in episode["coverage"] if c["capability"] == "transcript")
    assert transcript_cov["reason"] == "not_in_record"


def test_retell_scrubbed_transcript_tts_cost_overflow_and_surrogates():
    rec = _retell_record()
    rec["scrubbed_transcript_with_tool_calls"] = rec.pop("transcript_with_tool_calls")
    rec["scrubbed_transcript_with_tool_calls"][0]["content"] = "Hello \ud800 world"
    rec["scrubbed_transcript_with_tool_calls"][0]["words"] = [
        {"word": "Hello", "start": 1e20, "end": 1e20 + 1}
    ]
    rec["call_cost"]["product_costs"] = [{"product": "elevenlabs_voice_model", "cost": 2.0}]
    episode = convert_call("retell", rec, CONTEXT)
    assert check_conformance(episode, CONTEXT) == ()
    utterances = [ev for ev in episode["events"] if ev["type"] == "utterance"]
    assert len(utterances) == 2
    assert utterances[0]["wall_time"] is None
    assert "\ufffd" in utterances[0]["payload"]["text"]
    assert episode["cost"]["breakdown"][0]["component"] == "tts"


@pytest.mark.parametrize(
    ("provider", "minimal"),
    [("vapi", {"id": "min-vapi"}), ("retell", {"call_id": "min-retell"})],
)
def test_minimal_record_converts_without_raising(provider, minimal):
    episode = convert_call(provider, minimal, CONTEXT)
    assert check_conformance(episode, CONTEXT) == ()
    assert episode["status"] == "in_progress"
    assert [ev["type"] for ev in episode["events"]] == ["episode.started"]
    assert all(
        entry["status"] == "unavailable" and entry["reason"] == "call_in_progress"
        for entry in episode["coverage"]
    )


@pytest.mark.parametrize("provider", ["vapi", "retell"])
def test_missing_call_id_raises_episode_conversion_error(provider):
    with pytest.raises(EpisodeConversionError) as raised:
        convert_call(provider, {}, CONTEXT)
    assert raised.value.code == "call_id_missing"


def test_unresolved_tool_call_emits_tool_unresolved_and_partial_coverage():
    rec = _vapi_record()
    rec["artifact"]["messages"] = [
        m for m in rec["artifact"]["messages"] if m.get("role") != "tool_call_result"
    ]
    episode = convert_call("vapi", rec, CONTEXT)
    assert check_conformance(episode, CONTEXT) == ()
    types = [ev["type"] for ev in episode["events"]]
    assert "tool.unresolved" in types
    tool_cov = next(c for c in episode["coverage"] if c["capability"] == "tool_calls")
    assert tool_cov == {"capability": "tool_calls", "status": "partial", "reason": "result_missing"}


def test_non_finite_values_in_structured_data_are_sanitized():
    rec = _retell_record()
    rec["call_analysis"]["custom_analysis_data"] = {"score": float("nan"), "ok": 1}
    episode = convert_call("retell", rec, CONTEXT)
    assert check_conformance(episode, CONTEXT) == ()
    assert episode["analysis"]["structured"] == {"score": None, "ok": 1}


def test_vapi_turn_duration_ratio_handles_large_span_discrepancy_and_edge_cases():
    rec = _vapi_record()
    rec["artifact"]["messages"] = [
        {
            "role": "user",
            "message": "Real 2024 payload turn (seconds > 2x span)",
            "time": 1720800610794.001,
            "endTime": 1720800611294.001,
            "duration": 3.7299995,
        },
        {
            "role": "bot",
            "message": "One second over 400ms span",
            "time": 1720800612000,
            "endTime": 1720800612400,
            "duration": 1.0,
        },
        {
            "role": "user",
            "message": "Zero span cannot disambiguate unit",
            "time": 1720800613000,
            "endTime": 1720800613000,
            "duration": 2.8,
        },
        {
            "role": "bot",
            "message": "Missing endTime does not guess unit",
            "time": 1720800614000,
            "duration": 2.8,
        },
        {
            "role": "user",
            "message": "Absurd float duration is ignored",
            "time": 1720800615000,
            "endTime": 1720800616000,
            "duration": 1e300,
        },
        {
            "role": "bot",
            "message": "Huge int duration falls back to span without error",
            "time": 1720800617000,
            "endTime": 1720800618200,
            "duration": 10**400,
        },
    ]
    episode = convert_call("vapi", rec, CONTEXT)
    assert check_conformance(episode, CONTEXT) == ()
    utterances = [ev for ev in episode["events"] if ev["type"] == "utterance"]
    assert [u["payload"]["duration_ms"] for u in utterances] == [
        3730,
        1000,
        None,
        None,
        None,
        1200,
    ]


def test_retell_huge_int_word_timestamps_do_not_raise():
    rec = _retell_record()
    rec["transcript_with_tool_calls"][0]["words"] = [
        {"word": "Hello", "start": 10**400, "end": 10**400 + 1}
    ]
    episode = convert_call("retell", rec, CONTEXT)
    assert check_conformance(episode, CONTEXT) == ()
    utterances = [ev for ev in episode["events"] if ev["type"] == "utterance"]
    assert utterances[0]["wall_time"] is None
    assert utterances[0]["payload"]["duration_ms"] is None
