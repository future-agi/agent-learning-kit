"""Run a local RAG evaluation suite over retrieval and generation metrics."""

from __future__ import annotations

from fi.evals.metrics.rag import (
    ContextEntityRecall,
    ContextPrecision,
    ContextRecall,
    RAGScore,
)


def main() -> None:
    sample = [
        {
            "query": "Which city is the capital of France?",
            "response": "Paris is the capital of France.",
            "contexts": [
                "Paris is the capital and most populous city of France.",
                "Lyon is known for its culinary heritage.",
            ],
            "reference": "Paris is the capital of France.",
        }
    ]

    for metric in (ContextRecall(), ContextPrecision(), ContextEntityRecall(), RAGScore()):
        batch = metric.evaluate(sample)
        first = batch.eval_results[0]
        print(f"{metric.metric_name}: output={first.output} ({first.reason})")


if __name__ == "__main__":
    main()
