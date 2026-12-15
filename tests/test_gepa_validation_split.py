import importlib
import logging
import sys
import types
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

import pytest

from fi.opt.base.base_generator import BaseGenerator
from fi.opt.datamappers.basic_mapper import BasicDataMapper
from fi.opt.optimizers.random_search import RandomSearchOptimizer
from fi.opt.types import EvaluationResult, OptimizationResult
from fi.opt.utils.early_stopping import EarlyStoppingConfig
from fi.opt.utils.splits import extract_row_ids, split_dataset


def _ensure_gepa_module():
    """Import fi.opt.optimizers.gepa, installing a minimal gepa stub only if absent."""
    if "gepa" not in sys.modules:
        try:
            importlib.import_module("gepa")
        except ImportError:
            gepa_pkg = types.ModuleType("gepa")
            gepa_core = types.ModuleType("gepa.core")
            gepa_adapter = types.ModuleType("gepa.core.adapter")

            class _FakeGEPAAdapter:
                def __class_getitem__(cls, _item):
                    return cls

            @dataclass
            class _FakeEvaluationBatch:
                outputs: List[Any]
                scores: List[float]
                trajectories: Optional[List[Any]] = None

            gepa_adapter.GEPAAdapter = _FakeGEPAAdapter
            gepa_adapter.EvaluationBatch = _FakeEvaluationBatch
            gepa_adapter.DataInst = Dict[str, Any]
            gepa_pkg.optimize = None
            gepa_pkg.core = gepa_core
            gepa_core.adapter = gepa_adapter

            sys.modules["gepa"] = gepa_pkg
            sys.modules["gepa.core"] = gepa_core
            sys.modules["gepa.core.adapter"] = gepa_adapter

    return importlib.import_module("fi.opt.optimizers.gepa")


class _StubGenerator(BaseGenerator):
    """Deterministic prompt generator requiring no external LLM calls."""

    def __init__(self, model: str = "stub-model", prompt_template: str = "seed"):
        self.model = model
        self._prompt = prompt_template

    def get_prompt_template(self) -> str:
        return self._prompt

    def set_prompt_template(self, prompt: str) -> None:
        self._prompt = prompt

    def generate(self, input_data: Dict[str, Any]) -> str:
        if "WINNER" in self._prompt:
            return input_data["expected"]
        if "OVERFIT_TRAIN" in self._prompt:
            return input_data["expected"] if str(input_data.get("id", "")).startswith("t") else "wrong"
        return "wrong"


class _ExactMatchEvaluator:
    """Deterministic evaluator that tracks every evaluated row id."""

    def __init__(self) -> None:
        self.evaluated_batches: List[List[Any]] = []

    def evaluate(self, eval_inputs: List[Dict[str, Any]]) -> List[EvaluationResult]:
        batch_ids = [item.get("id") for item in eval_inputs]
        self.evaluated_batches.append(batch_ids)
        results: List[EvaluationResult] = []
        for item in eval_inputs:
            ok = item.get("output") == item.get("expected")
            results.append(
                EvaluationResult(
                    score=1.0 if ok else 0.0,
                    reason="exact match" if ok else "mismatch",
                )
            )
        return results


class _FakeGEPAResult:
    def __init__(
        self,
        best_candidate: Dict[str, str],
        val_aggregate_scores: List[float],
        best_idx: int,
    ) -> None:
        self.best_candidate = best_candidate
        self.val_aggregate_scores = val_aggregate_scores
        self.best_idx = best_idx


def _make_rows(prefix: str, count: int) -> List[Dict[str, Any]]:
    return [
        {"id": f"{prefix}{i}", "input": f"q-{prefix}-{i}", "expected": f"a-{prefix}-{i}"}
        for i in range(1, count + 1)
    ]


def _make_mapper() -> BasicDataMapper:
    return BasicDataMapper(
        key_map={"output": "generated_output", "expected": "expected", "id": "id"}
    )


def test_gepa_with_explicit_valset_proposes_on_train_and_selects_on_val(monkeypatch):
    gepa_mod = _ensure_gepa_module()
    monkeypatch.setattr(gepa_mod, "LiteLLMGenerator", _StubGenerator)

    captured: Dict[str, Any] = {}

    def fake_gepa_optimize(
        *,
        seed_candidate,
        trainset,
        valset,
        adapter,
        reflection_lm,
        max_metric_calls,
        display_progress_bar,
    ):
        captured["trainset_ids"] = [r["id"] for r in trainset]
        captured["valset_ids"] = [r["id"] for r in valset]
        # Propose on train rows
        train_eval = adapter.evaluate(trainset, {"prompt": "OVERFIT_TRAIN"}, capture_traces=True)
        # Select on val rows only
        val_overfit = adapter.evaluate(valset, {"prompt": "OVERFIT_TRAIN"}, capture_traces=False)
        val_winner = adapter.evaluate(valset, {"prompt": "WINNER"}, capture_traces=False)
        captured["train_overfit_mean"] = sum(train_eval.scores) / len(train_eval.scores)
        val_scores = [
            sum(val_overfit.scores) / len(val_overfit.scores),
            sum(val_winner.scores) / len(val_winner.scores),
        ]
        return _FakeGEPAResult(
            best_candidate={"prompt": "WINNER"},
            val_aggregate_scores=val_scores,
            best_idx=1,
        )

    monkeypatch.setattr(gepa_mod.gepa, "optimize", fake_gepa_optimize)

    train_rows = _make_rows("t", 4)
    val_rows = _make_rows("v", 3)
    evaluator = _ExactMatchEvaluator()
    opt = gepa_mod.GEPAOptimizer(reflection_model="stub-refl", generator_model="stub-gen")

    result = opt.optimize(
        evaluator=evaluator,
        data_mapper=_make_mapper(),
        dataset=train_rows,
        valset=val_rows,
        initial_prompts=["SEED"],
    )

    assert captured["trainset_ids"] == ["t1", "t2", "t3", "t4"]
    assert captured["valset_ids"] == ["v1", "v2", "v3"]
    assert captured["train_overfit_mean"] == 1.0
    assert result.final_score == 1.0
    assert result.val_score == 1.0
    assert result.final_score_kind == "validation"
    assert result.metadata["is_in_sample"] is False
    assert result.metadata["final_score_kind"] == "validation"
    assert result.split_ids["train"] == ["t1", "t2", "t3", "t4"]
    assert result.split_ids["proposal"] == ["t1", "t2", "t3", "t4"]
    assert result.split_ids["val"] == ["v1", "v2", "v3"]
    assert result.split_ids["selection"] == ["v1", "v2", "v3"]
    assert "test" not in result.split_ids
    assert result.baseline_test_score is None
    assert result.test_score is None
    assert result.best_generator.get_prompt_template() == "WINNER"


def test_gepa_with_testset_keeps_test_rows_untouched_and_scores_baseline_and_winner(monkeypatch):
    gepa_mod = _ensure_gepa_module()
    monkeypatch.setattr(gepa_mod, "LiteLLMGenerator", _StubGenerator)

    seen_during_opt: List[Any] = []

    def fake_gepa_optimize(*, seed_candidate, trainset, valset, adapter, **_kwargs):
        seen_during_opt.extend(r["id"] for r in trainset)
        seen_during_opt.extend(r["id"] for r in valset)
        adapter.evaluate(trainset, seed_candidate, capture_traces=True)
        val_eval = adapter.evaluate(valset, {"prompt": "WINNER"}, capture_traces=False)
        return _FakeGEPAResult(
            best_candidate={"prompt": "WINNER"},
            val_aggregate_scores=[sum(val_eval.scores) / len(val_eval.scores)],
            best_idx=0,
        )

    monkeypatch.setattr(gepa_mod.gepa, "optimize", fake_gepa_optimize)

    train_rows = _make_rows("t", 4)
    val_rows = _make_rows("v", 3)
    test_rows = _make_rows("x", 3)
    evaluator = _ExactMatchEvaluator()
    opt = gepa_mod.GEPAOptimizer(reflection_model="stub-refl", generator_model="stub-gen")

    result = opt.optimize(
        evaluator=evaluator,
        data_mapper=_make_mapper(),
        dataset=train_rows,
        valset=val_rows,
        testset=test_rows,
        initial_prompts=["SEED"],
    )

    test_ids = {"x1", "x2", "x3"}
    assert test_ids.isdisjoint(set(seen_during_opt))
    # Last two evaluator batches are baseline and winner on untouched test rows
    assert evaluator.evaluated_batches[-2] == ["x1", "x2", "x3"]
    assert evaluator.evaluated_batches[-1] == ["x1", "x2", "x3"]
    # Earlier batches (during optimization) never touched any test row
    for earlier_batch in evaluator.evaluated_batches[:-2]:
        assert test_ids.isdisjoint(set(earlier_batch))

    assert result.baseline_test_score == 0.0
    assert result.test_score == 1.0
    assert result.split_ids["test"] == ["x1", "x2", "x3"]
    assert result.metadata["test_evaluation"]["baseline_score"] == 0.0
    assert result.metadata["test_evaluation"]["winner_score"] == 1.0
    assert result.metadata["test_evaluation"]["row_ids"] == ["x1", "x2", "x3"]
    assert "Untouched test split (3 rows)" in (result.score_note or "")


def test_gepa_without_split_labels_final_score_in_sample_and_warns(monkeypatch, caplog):
    gepa_mod = _ensure_gepa_module()
    monkeypatch.setattr(gepa_mod, "LiteLLMGenerator", _StubGenerator)

    def fake_gepa_optimize(*, seed_candidate, trainset, valset, adapter, **_kwargs):
        assert trainset is valset
        ev = adapter.evaluate(trainset, {"prompt": "WINNER"}, capture_traces=False)
        return _FakeGEPAResult(
            best_candidate={"prompt": "WINNER"},
            val_aggregate_scores=[sum(ev.scores) / len(ev.scores)],
            best_idx=0,
        )

    monkeypatch.setattr(gepa_mod.gepa, "optimize", fake_gepa_optimize)

    rows = _make_rows("t", 4)
    evaluator = _ExactMatchEvaluator()
    opt = gepa_mod.GEPAOptimizer(reflection_model="stub-refl", generator_model="stub-gen")

    with caplog.at_level(logging.WARNING, logger=gepa_mod.__name__):
        result = opt.optimize(
            evaluator=evaluator,
            data_mapper=_make_mapper(),
            dataset=rows,
            initial_prompts=["SEED"],
        )

    assert result.final_score == 1.0
    assert result.final_score_kind == "in_sample"
    assert result.val_score is None
    assert result.metadata["is_in_sample"] is True
    assert result.metadata["final_score_kind"] == "in_sample"
    assert result.score_note is not None
    assert "in-sample" in result.score_note.lower()
    assert result.split_ids["train"] == ["t1", "t2", "t3", "t4"]
    assert result.split_ids["val"] == ["t1", "t2", "t3", "t4"]
    assert any("in-sample" in rec.message.lower() for rec in caplog.records)
    # Docstring documents no-split in-sample behavior and held-out scoring
    doc = gepa_mod.GEPAOptimizer.optimize.__doc__ or ""
    assert "in-sample" in doc.lower()
    assert "valset" in doc
    assert "testset" in doc


def test_gepa_validation_split_creates_deterministic_disjoint_split(monkeypatch):
    gepa_mod = _ensure_gepa_module()
    monkeypatch.setattr(gepa_mod, "LiteLLMGenerator", _StubGenerator)

    seen_splits: List[tuple] = []

    def fake_gepa_optimize(*, seed_candidate, trainset, valset, adapter, **_kwargs):
        seen_splits.append(([r["id"] for r in trainset], [r["id"] for r in valset]))
        ev = adapter.evaluate(valset, {"prompt": "WINNER"}, capture_traces=False)
        return _FakeGEPAResult(
            best_candidate={"prompt": "WINNER"},
            val_aggregate_scores=[sum(ev.scores) / len(ev.scores)],
            best_idx=0,
        )

    monkeypatch.setattr(gepa_mod.gepa, "optimize", fake_gepa_optimize)

    rows = _make_rows("r", 10)
    opt = gepa_mod.GEPAOptimizer(reflection_model="stub-refl", generator_model="stub-gen")

    res1 = opt.optimize(
        evaluator=_ExactMatchEvaluator(),
        data_mapper=_make_mapper(),
        dataset=rows,
        initial_prompts=["SEED"],
        validation_split=0.3,
        split_seed=123,
    )
    res2 = opt.optimize(
        evaluator=_ExactMatchEvaluator(),
        data_mapper=_make_mapper(),
        dataset=rows,
        initial_prompts=["SEED"],
        validation_split=0.3,
        split_seed=123,
    )

    assert seen_splits[0] == seen_splits[1]
    train_ids, val_ids = seen_splits[0]
    assert len(train_ids) == 7
    assert len(val_ids) == 3
    assert set(train_ids).isdisjoint(set(val_ids))
    assert set(train_ids) | set(val_ids) == {f"r{i}" for i in range(1, 11)}
    assert res1.final_score_kind == "validation"
    assert res1.split_ids["train"] == train_ids
    assert res1.split_ids["val"] == val_ids
    assert res2.split_ids == res1.split_ids


def test_gepa_early_stopping_preserves_split_metadata_and_testset_scores(monkeypatch):
    gepa_mod = _ensure_gepa_module()
    monkeypatch.setattr(gepa_mod, "LiteLLMGenerator", _StubGenerator)

    def fake_gepa_optimize(*, seed_candidate, trainset, valset, adapter, **_kwargs):
        adapter.evaluate(valset, {"prompt": "WINNER"}, capture_traces=False)
        raise AssertionError("EarlyStoppingException should have been raised")

    monkeypatch.setattr(gepa_mod.gepa, "optimize", fake_gepa_optimize)

    opt = gepa_mod.GEPAOptimizer(reflection_model="stub-refl", generator_model="stub-gen")
    result = opt.optimize(
        evaluator=_ExactMatchEvaluator(),
        data_mapper=_make_mapper(),
        dataset=_make_rows("t", 3),
        valset=_make_rows("v", 2),
        testset=_make_rows("x", 2),
        initial_prompts=["SEED"],
        early_stopping=EarlyStoppingConfig(min_score_threshold=0.9),
    )

    assert result.early_stopped is True
    assert result.final_score_kind == "validation"
    assert result.val_score == 1.0
    assert result.baseline_test_score == 0.0
    assert result.test_score == 1.0
    assert result.split_ids["test"] == ["x1", "x2"]


def test_gepa_argument_validation():
    gepa_mod = _ensure_gepa_module()
    opt = gepa_mod.GEPAOptimizer(reflection_model="stub-refl", generator_model="stub-gen")
    rows = _make_rows("t", 4)
    evaluator = _ExactMatchEvaluator()
    mapper = _make_mapper()

    with pytest.raises(ValueError, match="not both"):
        opt.optimize(
            evaluator=evaluator,
            data_mapper=mapper,
            dataset=rows,
            initial_prompts=["SEED"],
            valset=_make_rows("v", 2),
            validation_split=0.25,
        )

    with pytest.raises(ValueError, match="valset cannot be empty"):
        opt.optimize(
            evaluator=evaluator,
            data_mapper=mapper,
            dataset=rows,
            initial_prompts=["SEED"],
            valset=[],
        )

    with pytest.raises(ValueError, match="testset cannot be empty"):
        opt.optimize(
            evaluator=evaluator,
            data_mapper=mapper,
            dataset=rows,
            initial_prompts=["SEED"],
            testset=[],
        )

    with pytest.raises(ValueError, match="validation_split"):
        split_dataset(rows, 1.0)

    with pytest.raises(ValueError, match="at least 2 rows"):
        split_dataset(rows[:1], 0.5)

    assert extract_row_ids([{"x": 1}, {"x": 2}], prefix="item") == ["item_0", "item_1"]


def test_random_search_optimizer_labels_in_sample_and_supports_valset_and_testset(monkeypatch):
    gen = _StubGenerator(prompt_template="SEED")
    opt = RandomSearchOptimizer(generator=gen, num_variations=2)
    monkeypatch.setattr(opt, "_generate_variations", lambda _p: ["OVERFIT_TRAIN", "WINNER"])

    train_rows = _make_rows("t", 3)
    val_rows = _make_rows("v", 3)
    test_rows = _make_rows("x", 3)
    mapper = _make_mapper()

    # Without valset: labelled in_sample
    res_in_sample = opt.optimize(
        evaluator=_ExactMatchEvaluator(),
        data_mapper=mapper,
        dataset=train_rows,
    )
    assert res_in_sample.final_score_kind == "in_sample"
    assert res_in_sample.val_score is None
    assert res_in_sample.metadata["is_in_sample"] is True
    assert "in-sample" in (res_in_sample.score_note or "").lower()

    # With valset + testset: selects WINNER (1.0 on val, vs OVERFIT_TRAIN 0.0 on val) and scores untouched testset
    gen.set_prompt_template("SEED")
    evaluator = _ExactMatchEvaluator()
    res_held_out = opt.optimize(
        evaluator=evaluator,
        data_mapper=mapper,
        dataset=train_rows,
        valset=val_rows,
        testset=test_rows,
    )
    assert res_held_out.final_score_kind == "validation"
    assert res_held_out.final_score == 1.0
    assert res_held_out.val_score == 1.0
    assert res_held_out.best_generator.get_prompt_template() == "WINNER"
    assert res_held_out.baseline_test_score == 0.0
    assert res_held_out.test_score == 1.0
    assert res_held_out.split_ids["val"] == ["v1", "v2", "v3"]
    assert res_held_out.split_ids["test"] == ["x1", "x2", "x3"]


def test_optimization_result_defaults_to_in_sample():
    res = OptimizationResult(best_generator=None, history=[], final_score=0.75)
    assert res.final_score_kind == "in_sample"
    assert res.val_score is None
    assert res.baseline_test_score is None
    assert res.test_score is None
    assert res.split_ids == {}
