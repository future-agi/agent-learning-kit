"""Evaluate a voice agent transcript with Tier 06 local math metrics."""

from __future__ import annotations

from fi.evals import (
    ConsistencyIndexEval,
    ContainmentRateEval,
    InterruptionRateEval,
    MonologueDetectionEval,
    RepromptRateEval,
    TalkListenRatioEval,
    TimeToFirstWordEval,
    TurnLatencyDistributionEval,
)


def main() -> None:
    transcript = [
        {"role": "user", "text": "Hi, can I check my order status?", "start_ms": 0, "end_ms": 1200},
        {
            "role": "assistant",
            "text": "Sure, please share your order number.",
            "start_ms": 1650,
            "end_ms": 2900,
        },
        {"role": "user", "text": "It is ORD-4021.", "start_ms": 3100, "end_ms": 3900},
        {
            "role": "assistant",
            "text": "Order ORD-4021 shipped today and arrives tomorrow.",
            "start_ms": 4300,
            "end_ms": 5800,
        },
    ]

    results = [
        TimeToFirstWordEval().evaluate(transcript=transcript),
        TurnLatencyDistributionEval().evaluate(transcript=transcript),
        InterruptionRateEval().evaluate(transcript=transcript),
        TalkListenRatioEval().evaluate(transcript=transcript),
        RepromptRateEval().evaluate(transcript=transcript),
        MonologueDetectionEval().evaluate(transcript=transcript),
        ContainmentRateEval().evaluate(sessions=[{"contained": True}, {"contained": True}]),
        ConsistencyIndexEval().evaluate(scores=[0.92, 0.94, 0.91]),
    ]
    for res in results:
        print(f"{res.eval_name}: score={res.score:.3f} ({res.reason})")


if __name__ == "__main__":
    main()
