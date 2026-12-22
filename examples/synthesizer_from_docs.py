"""Synthesize a test dataset from raw documents using SynthesisPipeline."""

from __future__ import annotations

import json

from fi.evals.synthesizer import (
    EvolveConstrained,
    EvolveReasoning,
    SynthFromDocs,
    SynthesisPipeline,
)


def _offline_demo_llm(prompt: str) -> str:
    return json.dumps(
        {
            "input": "What is the standard refund window for annual subscriptions?",
            "expected_output": "Annual subscriptions can be refunded within 30 days.",
            "context": [prompt[:120]],
        }
    )


def main() -> None:
    docs = [
        (
            "Refund Policy: Annual subscriptions are eligible for a full refund within "
            "30 days of purchase. Monthly plans can be cancelled before the next billing cycle."
        ),
        (
            "Support SLA: Priority support tickets receive a first response within 2 hours "
            "during business days."
        ),
    ]

    pipeline = SynthesisPipeline(
        sources=[SynthFromDocs(docs, chunk_size=400, overlap=50)],
        evolutions=[EvolveReasoning(), EvolveConstrained()],
        evolution_rounds=1,
    )
    result = pipeline.run(_offline_demo_llm, count_per_source=2)
    print(f"Generated {len(result.cases)} cases (errors={len(result.errors)})")
    for case in result.cases[:3]:
        print(f"- [{case.source}] {case.input}")


if __name__ == "__main__":
    main()
