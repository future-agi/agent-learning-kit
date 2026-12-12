import random
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..base.base_generator import BaseGenerator
from ..base.evaluator import Evaluator
from ..datamappers.basic_mapper import BasicDataMapper
from ..generators.litellm import LiteLLMGenerator
from ..types import EvaluationResult

_ID_CANDIDATE_KEYS = ("id", "row_id", "example_id", "sample_id", "case_id")


def extract_row_ids(
    rows: Sequence[Dict[str, Any]],
    *,
    prefix: str = "row",
) -> List[Any]:
    """Return stable row identifiers for a dataset split.

    Uses the first present non-None identifier field from
    ``("id", "row_id", "example_id", "sample_id", "case_id")`` and falls back
    to ``f"{prefix}_{index}"`` when rows have no explicit id key.
    """
    ids: List[Any] = []
    for idx, row in enumerate(rows):
        row_id = None
        if isinstance(row, dict):
            for key in _ID_CANDIDATE_KEYS:
                if key in row and row[key] is not None:
                    row_id = row[key]
                    break
        ids.append(row_id if row_id is not None else f"{prefix}_{idx}")
    return ids


def split_dataset(
    dataset: Sequence[Dict[str, Any]],
    validation_split: float,
    *,
    seed: int = 42,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Deterministically split ``dataset`` into disjoint ``(trainset, valset)`` lists.

    Raises:
        ValueError: If ``validation_split`` is not strictly between 0 and 1, or
            if ``dataset`` has fewer than 2 rows.
    """
    if not (0.0 < validation_split < 1.0):
        raise ValueError(
            f"validation_split must be strictly between 0.0 and 1.0, got {validation_split!r}."
        )
    total = len(dataset)
    if total < 2:
        raise ValueError(
            f"dataset must contain at least 2 rows to perform a validation split, got {total}."
        )
    val_count = max(1, min(total - 1, round(total * validation_split)))
    indices = list(range(total))
    rng = random.Random(seed)
    rng.shuffle(indices)
    val_index_set = set(indices[:val_count])
    trainset = [dataset[i] for i in range(total) if i not in val_index_set]
    valset = [dataset[i] for i in range(total) if i in val_index_set]
    return trainset, valset


def evaluate_prompt_on_dataset(
    prompt_text: str,
    dataset: Sequence[Dict[str, Any]],
    evaluator: Evaluator,
    data_mapper: BasicDataMapper,
    *,
    generator_model: Optional[str] = None,
    generator: Optional[BaseGenerator] = None,
) -> Tuple[float, List[EvaluationResult]]:
    """Evaluate a single prompt template on ``dataset`` without mutating optimization state."""
    if generator is not None:
        previous_prompt = generator.get_prompt_template()
        try:
            generator.set_prompt_template(prompt_text)
            generated_outputs = [generator.generate(example) for example in dataset]
        finally:
            generator.set_prompt_template(previous_prompt)
    else:
        if not generator_model:
            raise ValueError(
                "Either generator or generator_model must be provided to evaluate_prompt_on_dataset."
            )
        temp_generator = LiteLLMGenerator(
            model=generator_model, prompt_template=prompt_text
        )
        generated_outputs = [temp_generator.generate(example) for example in dataset]

    eval_inputs = [
        data_mapper.map(gen_out, ex)
        for gen_out, ex in zip(generated_outputs, dataset)
    ]
    results = evaluator.evaluate(eval_inputs)
    scores = [res.score for res in results]
    avg_score = sum(scores) / len(scores) if scores else 0.0
    return avg_score, results


def build_score_note(
    *,
    optimizer_name: str,
    final_score_kind: str,
    train_count: int,
    val_count: int,
    test_count: int = 0,
    baseline_test_score: Optional[float] = None,
    test_score: Optional[float] = None,
) -> str:
    """Build a concise human-readable note describing how final_score was evaluated."""
    if final_score_kind == "in_sample":
        base = (
            f"{optimizer_name} final_score is in-sample (evaluated on the same "
            f"{train_count} training rows used for optimization; no separate valset was provided). "
            "Pass valset=... (or validation_split=...) and/or testset=... to evaluate on held-out rows."
        )
    else:
        base = (
            f"{optimizer_name} final_score was selected on a held-out validation split "
            f"(train={train_count} rows, val={val_count} rows)."
        )
    if test_count > 0 and baseline_test_score is not None and test_score is not None:
        base += (
            f" Untouched test split ({test_count} rows): "
            f"baseline={baseline_test_score:.4f}, winner={test_score:.4f}."
        )
    return base
