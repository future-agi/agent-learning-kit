"""BayesianSearchOptimizer scores each trial only on rows that its prompt does
not show as few-shot examples: fixed, sampled and repeated demonstrations are
all held out, and a dataset with no row left to score is a clear error."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytest.importorskip("optuna")

from fi.opt.optimizers import bayesian_search  # noqa: E402
from fi.opt.optimizers.bayesian_search import BayesianSearchOptimizer  # noqa: E402
from fi.opt.types import EvaluationResult  # noqa: E402

_DEMO = re.compile(r"<demo (\d+)>")


class _RecordingGenerator:
    """Stands in for LiteLLMGenerator: records which row each prompt is run on."""

    calls: list[tuple[str, int]] = []

    def __init__(self, model_name: str, prompt: str) -> None:
        self.prompt = prompt

    def generate(self, example, **kwargs):
        _RecordingGenerator.calls.append((self.prompt, example["id"]))
        return f"answer {example['id']}"

    def get_prompt_template(self) -> str:
        return self.prompt


class _Mapper:
    def map(self, generated_output, example):
        return {"output": generated_output, "id": example["id"]}


class _Evaluator:
    def evaluate(self, inputs):
        return [EvaluationResult(score=1.0) for _ in inputs]


@pytest.fixture(autouse=True)
def _offline_generator(monkeypatch):
    _RecordingGenerator.calls = []
    monkeypatch.setattr(bayesian_search, "LiteLLMGenerator", _RecordingGenerator)


def _rows(n: int) -> list[dict]:
    return [{"id": i, "question": f"q{i}", "answer": f"a{i}"} for i in range(n)]


def _run(dataset, **kwargs):
    optimizer = BayesianSearchOptimizer(
        example_formatter=lambda ex: f"<demo {ex['id']}>",
        seed=7,
        **kwargs,
    )
    return optimizer.optimize(
        evaluator=_Evaluator(),
        data_mapper=_Mapper(),
        dataset=dataset,
        initial_prompts=["Answer the question."],
    )


def _scored_by_prompt() -> dict[str, list[int]]:
    scored: dict[str, list[int]] = {}
    for prompt, row_id in _RecordingGenerator.calls:
        scored.setdefault(prompt, []).append(row_id)
    return scored


def _assert_no_demo_is_scored() -> dict[str, list[int]]:
    scored = _scored_by_prompt()
    assert scored, "no trial was scored"
    for prompt, row_ids in scored.items():
        demos = {int(d) for d in _DEMO.findall(prompt)}
        assert row_ids, prompt
        assert not demos & set(row_ids), (sorted(demos), row_ids)
    return scored


def test_fixed_and_sampled_demonstrations_are_not_scored() -> None:
    result = _run(
        _rows(6), min_examples=1, max_examples=4, fixed_example_indices=[0], n_trials=6
    )
    scored = _assert_no_demo_is_scored()
    for prompt, row_ids in scored.items():
        assert "<demo 0>" in prompt
        assert 0 not in row_ids
    assert result.history


def test_repeated_demonstrations_are_not_scored() -> None:
    _run(_rows(5), min_examples=2, max_examples=4, allow_repeats=True, n_trials=6)
    _assert_no_demo_is_scored()


def test_default_example_count_still_holds_out_a_row_on_a_small_dataset() -> None:
    # The default max_examples (8) is larger than this dataset; every trial
    # must still keep at least one row out of its examples to score on.
    _run(_rows(3), n_trials=4)
    scored = _assert_no_demo_is_scored()
    for prompt in scored:
        assert len(set(_DEMO.findall(prompt))) <= 2


def test_negative_fixed_index_is_held_out_too() -> None:
    _run(_rows(4), min_examples=1, max_examples=2, fixed_example_indices=[-1], n_trials=4)
    for prompt, row_ids in _assert_no_demo_is_scored().items():
        assert "<demo 3>" in prompt
        assert 3 not in row_ids


@pytest.mark.parametrize(
    ("dataset", "fixed"),
    [([], None), (_rows(2), [0, 1]), (_rows(1), [0])],
)
def test_no_row_left_to_score_is_a_clear_error(dataset, fixed) -> None:
    with pytest.raises(ValueError, match="at least one dataset row"):
        _run(dataset, fixed_example_indices=fixed, n_trials=2)
    assert _RecordingGenerator.calls == []


def test_ci_runs_this_file() -> None:
    workflows = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "sdk-smoke.yml"
    lines = {
        line.strip().rstrip("\\").strip()
        for line in workflows.read_text(encoding="utf-8").splitlines()
    }
    assert "tests/test_bayesian_search_held_out.py" in lines
