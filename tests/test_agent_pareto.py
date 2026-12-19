from optuna.samplers import GridSampler

from fi.opt.optimizers.agent_pareto import AgentParetoOptimizer
from fi.opt.targets import AgentCandidate, CandidateEvaluation, OptimizationTarget


def test_best_candidate_is_on_the_pareto_front():
    target = OptimizationTarget(
        name="example",
        base_config={"depth": 1},
        search_space={"depth": [1, 2]},
    )

    def evaluate(candidate: AgentCandidate) -> CandidateEvaluation:
        seed = candidate.get_path("depth") == 1
        return CandidateEvaluation(
            candidate=candidate,
            score=0.82 if seed else 0.80,
            metadata={"objectives": {"quality": 0.7 if seed else 0.9, "cost": 2 if seed else 1}},
        )

    result = AgentParetoOptimizer(
        target=target,
        objective_names=["quality", "cost"],
        objective_directions=["maximize", "minimize"],
        evaluate_candidate=evaluate,
        sampler=GridSampler({"depth": [0, 1]}),
        auto_diagnose=False,
        n_trials=2,
    ).optimize()

    assert result.best_candidate.get_path("depth") == 2
    assert result.metadata["best_candidate_id"] == result.best_candidate.id
    assert result.metadata["pareto_front_candidate_ids"] == [result.best_candidate.id]
    assert result.final_score == 0.80
