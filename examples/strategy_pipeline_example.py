"""Apply multi-round prompt evolution strategies to build resilience test cases."""

from __future__ import annotations

import json

from fi.evals.synthesizer import (
    EvolveComparative,
    EvolveConcretizing,
    EvolveConstrained,
    EvolveHypothetical,
    EvolveInBreadth,
    EvolveMulticontext,
    EvolveReasoning,
    SynthFromGoldens,
    SynthesisPipeline,
)


def _offline_evolver_llm(prompt: str) -> str:
    return json.dumps(
        {
            "input": f"Refined scenario prompt ({len(prompt)} chars of guidance).",
            "expected_output": "Provide a grounded, policy-compliant answer.",
        }
    )


def main() -> None:
    seed_goldens = [
        {
            "input": "Summarize the account closure checklist.",
            "expected_output": "Verify identity, settle balance, and confirm closure.",
        }
    ]
    strategies = [
        EvolveReasoning(),
        EvolveConcretizing(),
        EvolveConstrained(),
        EvolveComparative(),
        EvolveHypothetical(),
        EvolveInBreadth(),
        EvolveMulticontext(),
    ]
    pipeline = SynthesisPipeline(
        sources=[SynthFromGoldens(seed_goldens)],
        evolutions=strategies[:3],
        evolution_rounds=1,
    )
    result = pipeline.run(_offline_evolver_llm, count_per_source=1)
    print(f"Produced {len(result.cases)} cases across strategies: {result.evolution_counts}")
    print(SynthesisPipeline.export_jsonl(result).splitlines()[0])


if __name__ == "__main__":
    main()
