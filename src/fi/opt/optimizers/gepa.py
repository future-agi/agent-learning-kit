import logging
import time
from typing import Any, Dict, List, Optional

# Import GEPA's core components. A try/except block makes this a soft dependency.
try:
    import gepa
    from gepa.core.adapter import GEPAAdapter, EvaluationBatch, DataInst
except ImportError:
    raise ImportError(
        "To use GEPAOptimizer, please install the 'gepa' library with: pip install gepa"
    )

from ..base.base_optimizer import BaseOptimizer
from ..datamappers.basic_mapper import BasicDataMapper
from ..base.evaluator import Evaluator
from ..generators.litellm import LiteLLMGenerator
from ..types import OptimizationResult, IterationHistory
from ..utils.early_stopping import (
    EarlyStoppingConfig,
    EarlyStoppingChecker,
    EarlyStoppingException,
)
from ..utils.splits import (
    build_score_note,
    evaluate_prompt_on_dataset,
    extract_row_ids,
    split_dataset,
)

logger = logging.getLogger(__name__)


class _InternalGEPAAdapter(GEPAAdapter[DataInst, Dict[str, Any], Dict[str, Any]]):
    """
    An internal adapter that translates our framework's components (Evaluator,
    DataMapper) into the interface GEPA's optimization engine expects.
    """

    def __init__(
        self,
        generator_model: str,
        evaluator: Evaluator,
        data_mapper: BasicDataMapper,
        history_list: List[IterationHistory],
        early_stopping_checker: Optional[EarlyStoppingChecker] = None,
    ):
        self.generator_model = generator_model
        self.evaluator = evaluator
        self.data_mapper = data_mapper
        self.history_list = history_list
        self.early_stopping_checker = early_stopping_checker
        logger.info(f"Initialized with generator_model: {generator_model}")

    def evaluate(
        self,
        batch: List[Dict[str, Any]],
        candidate: Dict[str, str],
        capture_traces: bool = False,
    ) -> EvaluationBatch[Dict[str, Any], Dict[str, Any]]:
        """
        This method is called by GEPA during its optimization loop. It uses
        our framework's components to perform the evaluation.
        """
        eval_start_time = time.time()
        logger.info("Starting evaluation for a candidate prompt.")

        # GEPA provides the prompt as the first (and only) value in the candidate dict.
        prompt_text = next(iter(candidate.values()))
        logger.info(f"Evaluating prompt: '{prompt_text[:100]}...'")
        logger.info(f"Batch size: {len(batch)}")

        temp_generator = LiteLLMGenerator(
            model=self.generator_model, prompt_template=prompt_text
        )

        logger.info("Generating outputs...")
        gen_start_time = time.time()
        generated_outputs = [temp_generator.generate(example) for example in batch]
        gen_end_time = time.time()
        logger.info(
            f"Output generation finished in {gen_end_time - gen_start_time:.2f}s."
        )

        logger.info("Mapping evaluation inputs...")
        eval_inputs = [
            self.data_mapper.map(gen_out, ex)
            for gen_out, ex in zip(generated_outputs, batch)
        ]

        logger.info("Evaluating generated outputs...")
        evaluator_start_time = time.time()
        results = self.evaluator.evaluate(eval_inputs)
        evaluator_end_time = time.time()
        logger.info(
            f"Evaluation with framework evaluator finished in {evaluator_end_time - evaluator_start_time:.2f}s."
        )

        scores = [res.score for res in results]
        logger.info(f"Scores: {scores}")
        outputs = [
            {"generated_text": out, "full_result": res.model_dump()}
            for out, res in zip(generated_outputs, results)
        ]

        # capture iteration history
        avg_score = sum(scores) / len(scores) if scores else 0.0
        self.history_list.append(
            IterationHistory(
                prompt=prompt_text,
                average_score=avg_score,
                individual_results=results,
            )
        )

        # Check early stopping
        if self.early_stopping_checker:
            if self.early_stopping_checker.should_stop(avg_score, len(batch)):
                reason = self.early_stopping_checker.get_state()["stop_reason"]
                logger.info(f"Early stopping triggered: {reason}")
                raise EarlyStoppingException(reason)

        trajectories = []
        if capture_traces:
            logger.info("Capturing traces.")
            for i in range(len(batch)):
                trajectories.append(
                    {
                        "inputs": batch[i],
                        "generated_output": generated_outputs[i],
                        "evaluation_result": results[i].model_dump(),
                    }
                )

        eval_end_time = time.time()
        logger.info(f"Evaluation finished in {eval_end_time - eval_start_time:.2f}s.")
        return EvaluationBatch(
            outputs=outputs, scores=scores, trajectories=trajectories
        )

    def make_reflective_dataset(
        self,
        candidate: Dict[str, str],
        eval_batch: EvaluationBatch,
        components_to_update: List[str],
    ) -> Dict[str, List[Dict[str, Any]]]:
        """
        Creates the dataset for GEPA's reflective LLM to analyze.
        """
        logger.info("Creating reflective dataset.")
        reflective_data = {comp: [] for comp in components_to_update}

        if not eval_batch.trajectories:
            logger.warning("No trajectories found to create reflective dataset.")
            return reflective_data

        logger.info(f"Processing {len(eval_batch.trajectories)} trajectories.")
        for trajectory in eval_batch.trajectories:
            result = trajectory.get("evaluation_result", {})
            score = result.get("score", 0.0)
            reason = result.get("reason", "No reason provided.")

            if score >= 0.8:
                feedback = f"This output was successful (score={score:.2f}). The reasoning for this score was: {reason}"
            else:
                feedback = f"This output performed poorly (score={score:.2f}). The key reason for the failure was: {reason}. The prompt needs to be improved to avoid this specific failure mode."

            example = {
                "Inputs": trajectory.get("inputs", {}),
                "Generated Outputs": trajectory.get("generated_output", ""),
                "Feedback": feedback,
            }

            for comp in components_to_update:
                reflective_data[comp].append(example)

        logger.info(
            f"Reflective dataset created for components: {components_to_update}"
        )
        return reflective_data


class GEPAOptimizer(BaseOptimizer):
    """
    An adapter that integrates the powerful GEPA evolutionary optimization
    algorithm into the prompt-optimizer framework.
    """

    def __init__(self, reflection_model: str, generator_model: str = "gpt-4o-mini"):
        """
        Initializes the GEPA Optimizer wrapper.

        Args:
            reflection_model (str): The name of a powerful LLM (e.g., "gpt-4-turbo")
                that GEPA will use for its reflection and mutation steps.
            generator_model (str): The name of the model that will be used by the
                prompts being optimized (the "task language model").
        """
        self.reflection_model = reflection_model
        self.generator_model = generator_model
        logger.info(
            f"Initialized with reflection_model: {reflection_model}, generator_model: {generator_model}"
        )

    def optimize(
        self,
        evaluator: Evaluator,
        data_mapper: BasicDataMapper,
        dataset: List[Dict[str, Any]],
        initial_prompts: List[str],
        max_metric_calls: Optional[int] = 150,
        early_stopping: Optional[EarlyStoppingConfig] = None,
        valset: Optional[List[Dict[str, Any]]] = None,
        testset: Optional[List[Dict[str, Any]]] = None,
        validation_split: Optional[float] = None,
        split_seed: int = 42,
    ) -> OptimizationResult:
        """Optimize prompts using GEPA with optional held-out validation and test splits.

        By default (when neither ``valset`` nor ``validation_split`` is provided),
        GEPA evaluates candidates on ``dataset`` itself, so ``result.final_score``
        is an **in-sample** score (labelled ``result.final_score_kind == "in_sample"``
        with an explanatory note in ``result.score_note``).

        To obtain an unbiased held-out score, pass a separate ``valset`` (or
        ``validation_split``) for candidate selection and/or an untouched
        ``testset`` (never seen during proposal or selection) to compare the
        initial baseline prompt against the winning prompt. You can also score any
        returned generator on held-out rows directly in one expression::

            held_out_results = evaluator.evaluate(
                [data_mapper.map(res.best_generator.generate(r), r) for r in held_out]
            )

        Args:
            evaluator: Framework evaluator instance.
            data_mapper: Maps generated outputs and dataset rows into evaluator inputs.
            dataset: Training rows used by GEPA for reflective proposal (and
                selection when no separate validation split is provided).
            initial_prompts: Seed prompt list (must be non-empty; index 0 is the seed).
            max_metric_calls: Budget of metric calls forwarded to ``gepa.optimize``.
            early_stopping: Optional early-stopping configuration.
            valset: Optional separate validation rows passed as ``valset`` to
                ``gepa.optimize`` so candidate selection is performed off-train.
            testset: Optional untouched test rows never passed to ``gepa.optimize``.
                When provided, both ``initial_prompts[0]`` (baseline) and the
                winning prompt are scored on ``testset`` and reported via
                ``baseline_test_score`` and ``test_score``.
            validation_split: Optional fraction in ``(0.0, 1.0)`` to deterministically
                split ``dataset`` into disjoint ``(trainset, valset)`` lists. Mutually
                exclusive with ``valset``.
            split_seed: Random seed used when ``validation_split`` is set (default 42).

        Returns:
            ``OptimizationResult`` with ``final_score_kind``, ``score_note``,
            ``split_ids``, and (when configured) ``val_score``,
            ``baseline_test_score``, and ``test_score``.
        """
        opt_start_time = time.time()
        logger.info("--- Starting GEPA Prompt Optimization ---")
        logger.info(f"Dataset size: {len(dataset)}")
        logger.info(f"Initial prompts: {initial_prompts}")
        logger.info(f"Max metric calls: {max_metric_calls}")

        if not initial_prompts:
            raise ValueError("Initial prompts list cannot be empty for GEPAOptimizer.")
        if not dataset:
            raise ValueError("Dataset cannot be empty for GEPAOptimizer.")
        if valset is not None and validation_split is not None:
            raise ValueError("Specify either 'valset' or 'validation_split', not both.")
        if valset is not None and len(valset) == 0:
            raise ValueError("valset cannot be empty when provided.")
        if testset is not None and len(testset) == 0:
            raise ValueError("testset cannot be empty when provided.")

        if valset is not None:
            trainset = list(dataset)
            effective_valset = list(valset)
            has_separate_valset = True
        elif validation_split is not None:
            trainset, effective_valset = split_dataset(
                dataset, validation_split, seed=split_seed
            )
            has_separate_valset = True
        else:
            trainset = list(dataset)
            effective_valset = trainset
            has_separate_valset = False
            logger.warning(
                "GEPAOptimizer.optimize called without valset or validation_split; "
                "final_score will be in-sample on the training dataset."
            )

        proposal_ids = extract_row_ids(trainset, prefix="train")
        selection_ids = extract_row_ids(
            effective_valset, prefix="val" if has_separate_valset else "train"
        )
        split_ids: Dict[str, List[Any]] = {
            "train": proposal_ids,
            "proposal": proposal_ids,
            "val": selection_ids,
            "selection": selection_ids,
        }
        if testset is not None:
            split_ids["test"] = extract_row_ids(testset, prefix="test")

        # Initialize early stopping checker
        checker = None
        if early_stopping and early_stopping.is_enabled():
            checker = EarlyStoppingChecker(early_stopping)
            logger.info(f"Early stopping enabled: {early_stopping}")

        history: List[IterationHistory] = []
        # 1. Create the internal adapter that bridges our framework to GEPA
        logger.info("Creating internal GEPA adapter...")
        adapter = _InternalGEPAAdapter(
            generator_model=self.generator_model,
            evaluator=evaluator,
            data_mapper=data_mapper,
            history_list=history,
            early_stopping_checker=checker,
        )

        # 2. Prepare the inputs for gepa.optimize
        baseline_prompt = initial_prompts[0]
        seed_candidate = {"prompt": baseline_prompt}
        logger.info(f"Seed candidate for GEPA: {seed_candidate}")

        # 3. Call the external GEPA library's optimize function
        logger.info("Calling gepa.optimize...")
        gepa_start_time = time.time()

        early_stopped = False
        stop_reason: Optional[str] = None
        try:
            gepa_result = gepa.optimize(
                seed_candidate=seed_candidate,
                trainset=trainset,
                valset=effective_valset,
                adapter=adapter,
                reflection_lm=self.reflection_model,
                max_metric_calls=max_metric_calls,
                display_progress_bar=True,
            )
            gepa_end_time = time.time()
            logger.info(
                f"gepa.optimize finished in {gepa_end_time - gepa_start_time:.2f}s."
            )
            selection_score = gepa_result.val_aggregate_scores[gepa_result.best_idx]
            winning_prompt = gepa_result.best_candidate.get("prompt", "")
            logger.info(f"GEPA result best score: {selection_score}")
            logger.info(f"GEPA best candidate: {gepa_result.best_candidate}")
            logger.info(f"Captured {len(history)} iterations in history.")

        except EarlyStoppingException as e:
            gepa_end_time = time.time()
            logger.info(
                f"GEPA stopped early after {gepa_end_time - gepa_start_time:.2f}s: {e.reason}"
            )
            if not history:
                raise RuntimeError(
                    "Early stopping triggered before any evaluations completed"
                )
            best_history = max(history, key=lambda h: h.average_score)
            winning_prompt = best_history.prompt
            selection_score = best_history.average_score
            early_stopped = True
            stop_reason = e.reason

        # 4. Score baseline and winner on untouched test split (if provided)
        baseline_test_score: Optional[float] = None
        test_score: Optional[float] = None
        if testset is not None:
            baseline_gen = LiteLLMGenerator(
                model=self.generator_model, prompt_template=baseline_prompt
            )
            baseline_test_score, _ = evaluate_prompt_on_dataset(
                baseline_prompt,
                testset,
                evaluator,
                data_mapper,
                generator=baseline_gen,
            )
            winner_gen = LiteLLMGenerator(
                model=self.generator_model, prompt_template=winning_prompt
            )
            test_score, _ = evaluate_prompt_on_dataset(
                winning_prompt,
                testset,
                evaluator,
                data_mapper,
                generator=winner_gen,
            )

        final_score_kind = "validation" if has_separate_valset else "in_sample"
        val_score = selection_score if has_separate_valset else None
        score_note = build_score_note(
            optimizer_name="GEPAOptimizer",
            final_score_kind=final_score_kind,
            train_count=len(trainset),
            val_count=len(effective_valset) if has_separate_valset else 0,
            test_count=len(testset) if testset is not None else 0,
            baseline_test_score=baseline_test_score,
            test_score=test_score,
        )

        result_metadata: Dict[str, Any] = {
            "final_score_kind": final_score_kind,
            "is_in_sample": not has_separate_valset,
            "score_note": score_note,
            "split_ids": split_ids,
            "train_size": len(trainset),
            "val_size": len(effective_valset) if has_separate_valset else 0,
            "test_size": len(testset) if testset is not None else 0,
        }
        if val_score is not None:
            result_metadata["val_score"] = val_score
        if testset is not None:
            result_metadata["baseline_test_score"] = baseline_test_score
            result_metadata["test_score"] = test_score
            result_metadata["test_evaluation"] = {
                "baseline_prompt": baseline_prompt,
                "baseline_score": baseline_test_score,
                "winner_prompt": winning_prompt,
                "winner_score": test_score,
                "row_ids": split_ids["test"],
            }

        final_best_generator = LiteLLMGenerator(
            model=self.generator_model,
            prompt_template=winning_prompt,
        )

        result = OptimizationResult(
            best_generator=final_best_generator,
            history=history,
            final_score=selection_score,
            final_score_kind=final_score_kind,
            score_note=score_note,
            val_score=val_score,
            baseline_test_score=baseline_test_score,
            test_score=test_score,
            split_ids=split_ids,
            metadata=result_metadata,
            early_stopped=early_stopped,
            stop_reason=stop_reason,
            total_iterations=len(history),
            total_evaluations=(
                checker.get_state()["total_evaluations"]
                if checker
                else sum(len(h.individual_results) for h in history)
            ),
        )

        opt_end_time = time.time()
        logger.info(
            f"--- GEPA Prompt Optimization finished in {opt_end_time - opt_start_time:.2f}s ---"
        )
        logger.info(
            f"Final best score ({final_score_kind}): {result.final_score}"
        )

        return result
