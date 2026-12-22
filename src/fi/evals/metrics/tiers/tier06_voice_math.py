"""Tier 06: 11 pure-Python voice conversation math evaluations."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from typing import Any

from ...core.result import EvalResult
from ...local.voice.math import (
    extract_turns,
    latency_percentiles,
    overlap_count,
    talk_listen_durations,
    turn_latencies_ms,
    word_count,
)
from .base import BaseTierEval, clamp01

_REPROMPT_RE = re.compile(
    r"\b(sorry|pardon|repeat|say that again|didn\'t catch|did not catch|could you clarify)\b",
    re.IGNORECASE,
)


class TimeToFirstWordEval(BaseTierEval):
    """Score time-to-first-word latency against a target budget (ms)."""

    name = "time_to_first_word"
    required_keys = ["transcript"]
    output_type = "score"
    tier = "tier06"

    def _compute(
        self,
        transcript: Sequence[Mapping[str, Any]] | None = None,
        ttfw_ms: float | None = None,
        target_ms: float = 800.0,
        max_ms: float = 3000.0,
        **kwargs: Any,
    ) -> EvalResult:
        _ = kwargs
        measured = float(ttfw_ms) if ttfw_ms is not None else None
        if measured is None:
            turns = extract_turns(transcript)
            latencies = turn_latencies_ms(turns)
            if latencies:
                measured = latencies[0]
            else:
                first_agent = next((t for t in turns if t["role"] == "assistant"), None)
                if first_agent and first_agent["start_ms"] is not None:
                    measured = max(0.0, float(first_agent["start_ms"]))
        if measured is None:
            return EvalResult(
                eval_name=self.name,
                score=0.0,
                reason="No assistant first-word timestamp or latency provided.",
            )
        if measured <= target_ms:
            score = 1.0
        elif measured >= max_ms or max_ms <= target_ms:
            score = 0.0
        else:
            score = clamp01(1.0 - (measured - target_ms) / (max_ms - target_ms))
        return EvalResult(
            eval_name=self.name,
            score=round(score, 4),
            reason=f"TTFW={measured:.1f}ms (target<={target_ms:.0f}ms).",
            metadata={"ttfw_ms": round(measured, 2), "target_ms": target_ms, "max_ms": max_ms},
        )


class TurnLatencyDistributionEval(BaseTierEval):
    """Score p95 assistant turn latency across a voice conversation."""

    name = "turn_latency_distribution"
    required_keys = ["transcript"]
    output_type = "score"
    tier = "tier06"

    def _compute(
        self,
        transcript: Sequence[Mapping[str, Any]] | None = None,
        latencies_ms: Sequence[float] | None = None,
        target_p95_ms: float = 1200.0,
        max_p95_ms: float = 4000.0,
        **kwargs: Any,
    ) -> EvalResult:
        _ = kwargs
        vals = (
            list(latencies_ms)
            if latencies_ms is not None
            else turn_latencies_ms(extract_turns(transcript))
        )
        stats = latency_percentiles(vals)
        if stats["count"] == 0:
            return EvalResult(
                eval_name=self.name,
                score=1.0,
                reason="No assistant turn latencies available to penalize.",
                metadata=stats,
            )
        p95 = stats["p95"]
        if p95 <= target_p95_ms:
            score = 1.0
        elif p95 >= max_p95_ms or max_p95_ms <= target_p95_ms:
            score = 0.0
        else:
            score = clamp01(1.0 - (p95 - target_p95_ms) / (max_p95_ms - target_p95_ms))
        return EvalResult(
            eval_name=self.name,
            score=round(score, 4),
            reason=f"Turn latency p50={stats['p50']:.0f}ms, p95={p95:.0f}ms.",
            metadata=stats,
        )


class InterruptionRateEval(BaseTierEval):
    """Score interruption/barge-in rate (1.0 = no interruptions)."""

    name = "interruption_rate"
    required_keys = ["transcript"]
    output_type = "percentage"
    tier = "tier06"

    def _compute(
        self,
        transcript: Sequence[Mapping[str, Any]] | None = None,
        **kwargs: Any,
    ) -> EvalResult:
        _ = kwargs
        turns = extract_turns(transcript)
        if not turns:
            return EvalResult(
                eval_name=self.name,
                score=1.0,
                reason="Empty transcript; 0 interruptions.",
                metadata={"interruptions": 0, "turns": 0, "rate": 0.0},
            )
        overlaps = overlap_count(turns)
        rate = clamp01(overlaps / len(turns))
        score = clamp01(1.0 - rate)
        return EvalResult(
            eval_name=self.name,
            score=round(score, 4),
            reason=f"{overlaps}/{len(turns)} turns had interruptions (rate={rate:.2f}).",
            metadata={"interruptions": overlaps, "turns": len(turns), "rate": round(rate, 4)},
        )


class TalkListenRatioEval(BaseTierEval):
    """Score balance between assistant talk time and user listen time."""

    name = "talk_listen_ratio"
    required_keys = ["transcript"]
    output_type = "score"
    tier = "tier06"

    def _compute(
        self,
        transcript: Sequence[Mapping[str, Any]] | None = None,
        ideal_agent_share: float = 0.5,
        tolerance: float = 0.25,
        **kwargs: Any,
    ) -> EvalResult:
        _ = kwargs
        turns = extract_turns(transcript)
        agent_ms, user_ms = talk_listen_durations(turns)
        total = agent_ms + user_ms
        if total <= 0.0:
            return EvalResult(
                eval_name=self.name,
                score=0.0,
                reason="No measurable speech duration in transcript.",
                metadata={"agent_ms": 0.0, "user_ms": 0.0, "agent_share": 0.0},
            )
        share = agent_ms / total
        deviation = abs(share - ideal_agent_share)
        if deviation <= tolerance:
            score = 1.0
        else:
            max_dev = max(1e-6, max(ideal_agent_share, 1.0 - ideal_agent_share) - tolerance)
            score = clamp01(1.0 - (deviation - tolerance) / max_dev)
        return EvalResult(
            eval_name=self.name,
            score=round(score, 4),
            reason=f"Agent talk share={share:.2f} (ideal={ideal_agent_share:.2f}).",
            metadata={
                "agent_ms": round(agent_ms, 2),
                "user_ms": round(user_ms, 2),
                "agent_share": round(share, 4),
            },
        )


class RepromptRateEval(BaseTierEval):
    """Score frequency of assistant clarification/reprompt turns (1.0 = no reprompts)."""

    name = "reprompt_rate"
    required_keys = ["transcript"]
    output_type = "percentage"
    tier = "tier06"

    def _compute(
        self,
        transcript: Sequence[Mapping[str, Any]] | None = None,
        **kwargs: Any,
    ) -> EvalResult:
        _ = kwargs
        turns = [t for t in extract_turns(transcript) if t["role"] == "assistant"]
        if not turns:
            return EvalResult(
                eval_name=self.name,
                score=1.0,
                reason="No assistant turns; 0 reprompts.",
                metadata={"reprompts": 0, "assistant_turns": 0, "rate": 0.0},
            )
        reprompts = sum(1 for t in turns if _REPROMPT_RE.search(t["text"]))
        rate = clamp01(reprompts / len(turns))
        score = clamp01(1.0 - rate)
        return EvalResult(
            eval_name=self.name,
            score=round(score, 4),
            reason=f"{reprompts}/{len(turns)} assistant turns were reprompts.",
            metadata={
                "reprompts": reprompts,
                "assistant_turns": len(turns),
                "rate": round(rate, 4),
            },
        )


class TaskAbandonmentRateEval(BaseTierEval):
    """Score non-abandonment across calls/sessions (1.0 = 0% abandoned)."""

    name = "task_abandonment_rate"
    required_keys = ["sessions"]
    output_type = "percentage"
    tier = "tier06"

    def _compute(
        self,
        sessions: Sequence[Mapping[str, Any]] | None = None,
        abandoned: bool | None = None,
        **kwargs: Any,
    ) -> EvalResult:
        _ = kwargs
        if sessions is not None:
            items = [s for s in sessions if isinstance(s, Mapping)]
            if not items:
                return EvalResult(eval_name=self.name, score=1.0, reason="No sessions provided.")
            ab_count = sum(
                1
                for s in items
                if s.get("abandoned") or str(s.get("outcome") or "").lower() == "abandoned"
            )
            rate = clamp01(ab_count / len(items))
            return EvalResult(
                eval_name=self.name,
                score=round(1.0 - rate, 4),
                reason=f"{ab_count}/{len(items)} sessions abandoned (rate={rate:.2f}).",
                metadata={"abandoned": ab_count, "total": len(items), "rate": round(rate, 4)},
            )
        is_ab = bool(abandoned)
        return EvalResult(
            eval_name=self.name,
            score=0.0 if is_ab else 1.0,
            reason="Session abandoned." if is_ab else "Session completed without abandonment.",
            metadata={"abandoned": 1 if is_ab else 0, "total": 1, "rate": 1.0 if is_ab else 0.0},
        )


class ContainmentRateEval(BaseTierEval):
    """Score share of calls resolved without human transfer/escalation."""

    name = "containment_rate"
    required_keys = ["sessions"]
    output_type = "percentage"
    tier = "tier06"

    def _compute(
        self,
        sessions: Sequence[Mapping[str, Any]] | None = None,
        contained: bool | None = None,
        escalated: bool | None = None,
        **kwargs: Any,
    ) -> EvalResult:
        _ = kwargs
        if sessions is not None:
            items = [s for s in sessions if isinstance(s, Mapping)]
            if not items:
                return EvalResult(eval_name=self.name, score=0.0, reason="No sessions provided.")
            kept = sum(
                1
                for s in items
                if s.get("contained", not bool(s.get("escalated") or s.get("transferred")))
            )
            rate = clamp01(kept / len(items))
            return EvalResult(
                eval_name=self.name,
                score=round(rate, 4),
                reason=f"{kept}/{len(items)} sessions contained ({rate:.0%}).",
                metadata={"contained": kept, "total": len(items), "rate": round(rate, 4)},
            )
        is_contained = (
            bool(contained) if contained is not None else (not bool(escalated))
        )
        return EvalResult(
            eval_name=self.name,
            score=1.0 if is_contained else 0.0,
            reason="Session contained." if is_contained else "Session escalated.",
            metadata={"contained": 1 if is_contained else 0, "total": 1},
        )


class FirstContactResolutionEval(BaseTierEval):
    """Score share of sessions resolved on first contact without repeat follow-up."""

    name = "first_contact_resolution"
    required_keys = ["sessions"]
    output_type = "percentage"
    tier = "tier06"

    def _compute(
        self,
        sessions: Sequence[Mapping[str, Any]] | None = None,
        resolved: bool | None = None,
        repeat_contact: bool = False,
        **kwargs: Any,
    ) -> EvalResult:
        _ = kwargs
        if sessions is not None:
            items = [s for s in sessions if isinstance(s, Mapping)]
            if not items:
                return EvalResult(eval_name=self.name, score=0.0, reason="No sessions provided.")
            fcr = sum(
                1
                for s in items
                if bool(s.get("resolved")) and not bool(s.get("repeat_contact"))
            )
            rate = clamp01(fcr / len(items))
            return EvalResult(
                eval_name=self.name,
                score=round(rate, 4),
                reason=f"{fcr}/{len(items)} sessions resolved on first contact.",
                metadata={"fcr": fcr, "total": len(items), "rate": round(rate, 4)},
            )
        ok = bool(resolved) and not bool(repeat_contact)
        return EvalResult(
            eval_name=self.name,
            score=1.0 if ok else 0.0,
            reason="Resolved on first contact." if ok else "Not resolved on first contact.",
            metadata={"fcr": 1 if ok else 0, "total": 1},
        )


class MonologueDetectionEval(BaseTierEval):
    """Detect excessively long uninterrupted assistant turns (1.0 = no monologues)."""

    name = "monologue_detection"
    required_keys = ["transcript"]
    output_type = "score"
    tier = "tier06"

    def _compute(
        self,
        transcript: Sequence[Mapping[str, Any]] | None = None,
        max_words: int = 120,
        max_duration_ms: float = 45000.0,
        **kwargs: Any,
    ) -> EvalResult:
        _ = kwargs
        turns = [t for t in extract_turns(transcript) if t["role"] == "assistant"]
        if not turns:
            return EvalResult(
                eval_name=self.name,
                score=1.0,
                reason="No assistant turns; no monologues detected.",
                metadata={"monologue_turns": 0, "assistant_turns": 0},
            )
        monologues = 0
        for turn in turns:
            words = word_count(turn["text"])
            dur = turn.get("duration_ms")
            if words > max_words or (dur is not None and float(dur) > max_duration_ms):
                monologues += 1
        score = clamp01(1.0 - monologues / len(turns))
        return EvalResult(
            eval_name=self.name,
            score=round(score, 4),
            reason=f"{monologues}/{len(turns)} assistant turns exceeded monologue threshold.",
            metadata={"monologue_turns": monologues, "assistant_turns": len(turns)},
        )


class PacketLossAudioQualityEval(BaseTierEval):
    """Score audio stream quality from packet loss percentage and jitter (ms)."""

    name = "packet_loss_audio_quality"
    required_keys = ["packet_loss_pct"]
    output_type = "score"
    tier = "tier06"

    def _compute(
        self,
        packet_loss_pct: float = 0.0,
        jitter_ms: float = 0.0,
        max_loss_pct: float = 10.0,
        max_jitter_ms: float = 100.0,
        **kwargs: Any,
    ) -> EvalResult:
        _ = kwargs
        loss = max(0.0, float(packet_loss_pct))
        jitter = max(0.0, float(jitter_ms))
        loss_score = clamp01(1.0 - (loss / max(1e-6, max_loss_pct)))
        jitter_score = clamp01(1.0 - (jitter / max(1e-6, max_jitter_ms)))
        score = clamp01(0.7 * loss_score + 0.3 * jitter_score)
        return EvalResult(
            eval_name=self.name,
            score=round(score, 4),
            reason=f"Packet loss={loss:.2f}%, jitter={jitter:.1f}ms -> quality={score:.2f}.",
            metadata={"packet_loss_pct": loss, "jitter_ms": jitter},
        )


class ConsistencyIndexEval(BaseTierEval):
    """Score consistency across repeated runs of the same scenario (1.0 - normalized std)."""

    name = "consistency_index"
    required_keys = ["scores"]
    output_type = "score"
    tier = "tier06"

    def _compute(
        self,
        scores: Sequence[float] | None = None,
        **kwargs: Any,
    ) -> EvalResult:
        _ = kwargs
        vals = [
            float(s)
            for s in (scores or ())
            if s is not None and not isinstance(s, bool) and math.isfinite(float(s))
        ]
        if len(vals) <= 1:
            return EvalResult(
                eval_name=self.name,
                score=1.0,
                reason="Fewer than 2 runs; trivially consistent.",
                metadata={"count": len(vals), "std": 0.0},
            )
        mean = sum(vals) / len(vals)
        variance = sum((v - mean) ** 2 for v in vals) / len(vals)
        std = math.sqrt(variance)
        # For scores in [0, 1], max possible std is 0.5; normalize by 0.5.
        consistency = clamp01(1.0 - (std / 0.5))
        return EvalResult(
            eval_name=self.name,
            score=round(consistency, 4),
            reason=(
                f"Consistency={consistency:.2f} "
                f"(mean={mean:.2f}, std={std:.3f}, n={len(vals)})."
            ),
            metadata={"count": len(vals), "mean": round(mean, 4), "std": round(std, 4)},
        )
