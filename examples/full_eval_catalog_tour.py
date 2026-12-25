"""Tour every registered tier evaluation in fi.evals.manager._EVAL_REGISTRY."""

from __future__ import annotations

from fi.evals import (
    CostEfficiencyEval,
    CsvValidityEval,
    DivergentRepetitionDosEval,
    PerplexityScoreEval,
    RegressionDetectionEval,
    ScenarioPassRateEval,
    ToolCallF1Eval,
    ToolCallSchemaValidityEval,
    TrajectoryQualityEval,
    VoiceAgentQualityEval,
    manager,
)


def main() -> None:
    all_evals = manager.list_registered_evals()
    code_evals = manager.list_code_tier_evals()
    agent_evals = manager.list_agent_tier_evals()
    print(
        f"Registered catalog: total={len(all_evals)} "
        f"(code={len(code_evals)}, agent={len(agent_evals)})"
    )

    samples = [
        TrajectoryQualityEval().evaluate(
            trajectory=[{"action": "click", "selector": "#ok"}],
            expected_trajectory=[{"action": "click", "selector": "#ok"}],
        ),
        CostEfficiencyEval().evaluate(actual_cost=0.25, budget=1.0),
        ToolCallF1Eval().evaluate(
            predicted_calls=[{"name": "lookup", "arguments": {"id": "1"}}],
            expected_calls=[{"name": "lookup", "arguments": {"id": "1"}}],
        ),
        ScenarioPassRateEval().evaluate(scenarios=[{"passed": True}, {"passed": True}]),
        CsvValidityEval().evaluate(response="a,b\n1,2", expected_headers=["a", "b"]),
        RegressionDetectionEval().evaluate(
            baseline_scores={"acc": 0.9}, candidate_scores={"acc": 0.91}
        ),
        ToolCallSchemaValidityEval().evaluate(
            tool_calls=[{"name": "lookup", "arguments": {"id": "1"}}],
            schemas={
                "lookup": {
                    "type": "object",
                    "required": ["id"],
                    "properties": {"id": {"type": "string"}},
                }
            },
        ),
        DivergentRepetitionDosEval().evaluate(response="Concise unique response text."),
        PerplexityScoreEval().evaluate(logprobs=[-0.2, -0.3, -0.1]),
        VoiceAgentQualityEval(
            backend_caller=lambda tid, _p: {"score": 0.95, "passed": True, "reason": tid}
        ).evaluate(transcript=[{"role": "assistant", "text": "Hello"}], call_metrics={}),
    ]
    for res in samples:
        print(f"- {res.eval_name}: score={res.score} passed={res.passed}")


if __name__ == "__main__":
    main()
