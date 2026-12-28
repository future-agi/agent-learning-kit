"""Pure-Python transcript timing, latency, and turn-taking math helpers."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any

_AGENT_ROLES = frozenset({"assistant", "agent", "bot", "system_agent", "ai"})
_USER_ROLES = frozenset({"user", "customer", "caller", "human"})
_MS_PER_WORD = 400.0  # ~150 words per minute fallback when timestamps are absent.


def word_count(text: Any) -> int:
    """Count whitespace-delimited words in ``text``."""
    if not isinstance(text, str):
        return 0
    return len(text.split())


def _normalize_role(raw: Any) -> str:
    role = str(raw or "").strip().lower()
    if role in _AGENT_ROLES:
        return "assistant"
    if role in _USER_ROLES:
        return "user"
    return role or "unknown"


def _to_ms(value: Any, *, is_seconds: bool = False) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(num) or math.isinf(num):
        return None
    return num * 1000.0 if is_seconds else num


def extract_turns(transcript: Sequence[Mapping[str, Any]] | None) -> list[dict[str, Any]]:
    """Normalize heterogeneous voice transcript turns into a uniform list of dicts.

    Supports ``start_ms``/``end_ms`` (milliseconds) as well as ``start``/``end`` or
    ``start_time``/``end_time`` (seconds).
    """
    turns: list[dict[str, Any]] = []
    for raw in transcript or ():
        if not isinstance(raw, Mapping):
            continue
        role = _normalize_role(raw.get("role") or raw.get("speaker"))
        text = str(raw.get("text") or raw.get("content") or "")

        start_ms = _to_ms(raw.get("start_ms"))
        if start_ms is None:
            start_ms = _to_ms(raw.get("start"), is_seconds=True)
        if start_ms is None:
            start_ms = _to_ms(raw.get("start_time"), is_seconds=True)

        end_ms = _to_ms(raw.get("end_ms"))
        if end_ms is None:
            end_ms = _to_ms(raw.get("end"), is_seconds=True)
        if end_ms is None:
            end_ms = _to_ms(raw.get("end_time"), is_seconds=True)

        duration_ms = _to_ms(raw.get("duration_ms"))
        if duration_ms is None:
            duration_ms = _to_ms(raw.get("duration"), is_seconds=True)
        if duration_ms is None and start_ms is not None and end_ms is not None:
            duration_ms = max(0.0, end_ms - start_ms)

        latency_ms = _to_ms(raw.get("latency_ms"))
        if latency_ms is None:
            latency_ms = _to_ms(raw.get("response_latency_ms"))

        turns.append(
            {
                "role": role,
                "text": text,
                "start_ms": start_ms,
                "end_ms": end_ms,
                "duration_ms": duration_ms,
                "latency_ms": latency_ms,
                "interrupted": bool(raw.get("interrupted") or raw.get("barge_in")),
            }
        )
    return turns


def turn_latencies_ms(turns: Sequence[Mapping[str, Any]]) -> list[float]:
    """Compute assistant turn-response latencies in milliseconds."""
    latencies: list[float] = []
    prev_user_end: float | None = None
    for turn in turns:
        role = turn.get("role")
        if role == "user":
            if turn.get("end_ms") is not None:
                prev_user_end = float(turn["end_ms"])
            elif turn.get("start_ms") is not None and turn.get("duration_ms") is not None:
                prev_user_end = float(turn["start_ms"]) + float(turn["duration_ms"])
        elif role == "assistant":
            explicit = turn.get("latency_ms")
            if explicit is not None:
                latencies.append(max(0.0, float(explicit)))
            elif prev_user_end is not None and turn.get("start_ms") is not None:
                latencies.append(max(0.0, float(turn["start_ms"]) - prev_user_end))
            prev_user_end = None
    return latencies


def _percentile(sorted_vals: Sequence[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    pos = (pct / 100.0) * (len(sorted_vals) - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(sorted_vals[lo])
    frac = pos - lo
    return float(sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * frac)


def latency_percentiles(values: Sequence[float]) -> dict[str, float]:
    """Return summary latency statistics (min, max, mean, p50, p90, p95, p99)."""
    cleaned = sorted(
        float(v)
        for v in values
        if v is not None and not isinstance(v, bool) and math.isfinite(float(v))
    )
    if not cleaned:
        return {
            "count": 0.0,
            "min": 0.0,
            "max": 0.0,
            "mean": 0.0,
            "p50": 0.0,
            "p90": 0.0,
            "p95": 0.0,
            "p99": 0.0,
        }
    return {
        "count": float(len(cleaned)),
        "min": cleaned[0],
        "max": cleaned[-1],
        "mean": sum(cleaned) / len(cleaned),
        "p50": _percentile(cleaned, 50.0),
        "p90": _percentile(cleaned, 90.0),
        "p95": _percentile(cleaned, 95.0),
        "p99": _percentile(cleaned, 99.0),
    }


def talk_listen_durations(turns: Sequence[Mapping[str, Any]]) -> tuple[float, float]:
    """Return ``(assistant_ms, user_ms)`` estimated from timestamps or word counts."""
    agent_ms = 0.0
    user_ms = 0.0
    for turn in turns:
        dur = turn.get("duration_ms")
        if dur is None:
            dur = word_count(turn.get("text")) * _MS_PER_WORD
        dur_val = max(0.0, float(dur))
        if turn.get("role") == "assistant":
            agent_ms += dur_val
        elif turn.get("role") == "user":
            user_ms += dur_val
    return (agent_ms, user_ms)


def overlap_count(turns: Sequence[Mapping[str, Any]]) -> int:
    """Count turns that overlap or interrupt the preceding speaker."""
    overlaps = 0
    prev_end: float | None = None
    prev_role: str | None = None
    for turn in turns:
        role = str(turn.get("role") or "")
        start = turn.get("start_ms")
        end = turn.get("end_ms")
        if turn.get("interrupted"):
            overlaps += 1
        elif (
            prev_end is not None
            and prev_role
            and role
            and role != prev_role
            and start is not None
            and float(start) < prev_end
        ):
            overlaps += 1
        if end is not None:
            prev_end = float(end)
        elif start is not None and turn.get("duration_ms") is not None:
            prev_end = float(start) + float(turn["duration_ms"])
        else:
            prev_end = None
        prev_role = role
    return overlaps
