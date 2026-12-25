"""Run Ragas-style knowledge-graph multi-hop test case synthesis offline."""

from __future__ import annotations

import json

from fi.evals.synthesizer import (
    MultiHopAbstractSynthesizer,
    MultiHopSpecificSynthesizer,
    SingleHopSpecificSynthesizer,
    SynthesisPipeline,
    build_knowledge_graph,
)


def _offline_demo_llm(prompt: str) -> str:
    return json.dumps(
        {
            "input": "How do workspace roles interact with audit log retention?",
            "expected_output": "Workspace admins can export logs retained for 90 days.",
            "context": [prompt[:120]],
        }
    )


def main() -> None:
    chunks = [
        "Workspace roles include Admin, Editor, and Viewer. Admins manage billing and audit logs.",
        "Audit logs record API key creation and role changes with a 90-day retention window.",
        "API keys inherit the workspace scope of the project they are created under.",
    ]
    graph = build_knowledge_graph(chunks)
    print(f"Knowledge graph built: nodes={len(graph.nodes)}, edges={len(graph.edges)}")

    pipeline = SynthesisPipeline(
        sources=[
            SingleHopSpecificSynthesizer(graph),
            MultiHopSpecificSynthesizer(graph, hops=2),
            MultiHopAbstractSynthesizer(graph, hops=2),
        ]
    )
    result = pipeline.run(_offline_demo_llm, count_per_source=1)
    for case in result.cases:
        print(f"- [{case.source}] {case.input}")


if __name__ == "__main__":
    main()
