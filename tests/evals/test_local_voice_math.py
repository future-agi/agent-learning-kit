"""Unit tests for fi.evals.local.voice.math helpers."""

from __future__ import annotations

from fi.evals.local.voice import (
    extract_turns,
    latency_percentiles,
    overlap_count,
    talk_listen_durations,
    turn_latencies_ms,
    word_count,
)


def test_extract_turns_and_latencies_from_seconds_and_ms() -> None:
    transcript = [
        {"role": "customer", "text": "Hello there", "start": 0.0, "end": 1.0},
        {"role": "agent", "text": "Hi how can I help", "start": 1.4, "end": 2.6},
        {"role": "user", "content": "Check order", "start_ms": 3000, "end_ms": 3500},
        {"role": "assistant", "content": "Checking now", "start_ms": 4100, "end_ms": 4800},
    ]
    turns = extract_turns(transcript)
    assert [t["role"] for t in turns] == ["user", "assistant", "user", "assistant"]
    latencies = turn_latencies_ms(turns)
    assert latencies == [400.0, 600.0]

    stats = latency_percentiles(latencies)
    assert stats["count"] == 2.0
    assert stats["min"] == 400.0
    assert stats["max"] == 600.0
    assert stats["p50"] == 500.0


def test_talk_listen_durations_and_overlaps() -> None:
    turns = extract_turns(
        [
            {"role": "user", "text": "one two three", "start_ms": 0, "end_ms": 1000},
            {"role": "assistant", "text": "four five", "start_ms": 800, "end_ms": 2000},
            {"role": "user", "text": "wait", "interrupted": True},
        ]
    )
    agent_ms, user_ms = talk_listen_durations(turns)
    assert agent_ms == 1200.0
    assert user_ms == 1400.0  # 1000ms + 1 word * 400ms fallback
    assert overlap_count(turns) == 2
    assert word_count("a b c") == 3
    assert word_count(None) == 0


def test_empty_latency_percentiles() -> None:
    stats = latency_percentiles([])
    assert stats["count"] == 0.0
    assert stats["p95"] == 0.0
