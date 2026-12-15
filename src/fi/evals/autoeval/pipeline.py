"""AutoEval Pipeline - Main API for automatic evaluation pipelines.

Provides the core AutoEvalPipeline class for creating and running
evaluation pipelines from natural language descriptions or templates.
"""

import inspect
import logging
import math
import time
from dataclasses import replace
from types import SimpleNamespace
from typing import Dict, Any, List, Optional, Type, Union

from .types import AutoEvalResult, AppAnalysis, _framework_pass_rate
from .config import AutoEvalConfig, EvalConfig, ScannerConfig
from .analyzer import AppAnalyzer
from .recommender import EvalRecommender
from .templates import get_template, list_templates

logger = logging.getLogger(__name__)


# Registry for eval/scanner class lookups
_EVAL_CLASS_REGISTRY: Dict[str, Type] = {}
_SCANNER_CLASS_REGISTRY: Dict[str, Type] = {}


def register_eval_class(name: str, cls: Type) -> None:
    """Register an evaluation class for AutoEval lookup."""
    _EVAL_CLASS_REGISTRY[name] = cls


def register_scanner_class(name: str, cls: Type) -> None:
    """Register a scanner class for AutoEval lookup."""
    _SCANNER_CLASS_REGISTRY[name] = cls


def _get_eval_class(name: str) -> Optional[Type]:
    """Get evaluation class by name."""
    # Try direct registry lookup first
    if name in _EVAL_CLASS_REGISTRY:
        return _EVAL_CLASS_REGISTRY[name]

    # Try to import from framework
    try:
        from fi.evals.framework import EvalRegistry

        if EvalRegistry.is_registered(name):
            return EvalRegistry.get(name)
    except (ImportError, ValueError):
        pass

    # Try to import from evals module
    try:
        from fi.evals import templates as eval_templates

        if hasattr(eval_templates, name):
            return getattr(eval_templates, name)
    except ImportError:
        pass

    return None


def _scanner_classes() -> Dict[str, Type]:
    """The scanners a configuration may name: the exported scanner classes and scanner
    factories (such as ``PIIScanner``), then registered ones.

    Only names ending in ``Scanner`` that are scanner classes or plain functions count,
    never another attribute of the scanners package (a submodule such as ``jailbreak`` or
    a helper such as ``create_default_pipeline``). What a factory returns is checked when
    the pipeline is built.
    """
    classes: Dict[str, Type] = {}
    try:
        from fi.evals.guardrails import scanners as scanner_module
        from fi.evals.guardrails.scanners.base import BaseScanner

        for name in getattr(scanner_module, "__all__", ()):
            obj = getattr(scanner_module, name, None)
            is_class = isinstance(obj, type) and issubclass(obj, BaseScanner) and obj is not BaseScanner
            if name.endswith("Scanner") and (is_class or inspect.isfunction(obj)):
                classes[name] = obj
    except ImportError:
        pass
    classes.update(_SCANNER_CLASS_REGISTRY)
    return classes


def _scanner_names() -> List[str]:
    """The scanner names a configuration may use."""
    return sorted(_scanner_classes())


def _get_scanner_class(name: str) -> Optional[Type]:
    """Get scanner class by name; None for anything that is not a known scanner."""
    return _scanner_classes().get(name)


def _validate_delegate_categories(scanner: ScannerConfig) -> None:
    """Check category names without instantiating the scanner or evaluator."""
    if not {"categories", "thresholds"}.intersection(scanner.params or {}):
        return
    from fi.evals.guardrails.scanners.eval_delegate import EvalDelegateScanner

    cls = _get_scanner_class(scanner.name)
    # Subclasses inheriting this constructor accept the same category settings.
    # Factories and custom constructors may interpret their parameters differently.
    if isinstance(cls, type) and cls.__init__ is EvalDelegateScanner.__init__:
        cls.normalize_category_config(
            scanner.params.get("categories"), scanner.params.get("thresholds")
        )


class AutoEvalPipeline:
    """
    Automatic evaluation pipeline builder.

    Creates evaluation pipelines from natural language descriptions,
    pre-built templates, or manual configuration.

    Example:
        # From natural language description
        pipeline = AutoEvalPipeline.from_description(
            "A RAG-based customer support chatbot for healthcare. "
            "Retrieves patient records and answers questions about appointments."
        )

        # From pre-built template
        pipeline = AutoEvalPipeline.from_template("rag_system")

        # Run evaluation
        result = pipeline.evaluate({
            "query": "When is my appointment?",
            "response": "Your appointment is Monday at 2pm.",
            "context": "Patient has appointment on 2024-01-15 14:00",
        })

        print(result.passed)  # True/False
        print(result.explain())  # Detailed breakdown

        # Export configuration
        pipeline.export_yaml("eval_config.yaml")
    """

    def __init__(
        self,
        config: AutoEvalConfig,
        analysis: Optional[AppAnalysis] = None,
    ):
        """
        Initialize the pipeline with configuration.

        Args:
            config: AutoEvalConfig with evaluations and scanners
            analysis: Optional AppAnalysis for explanation context
        """
        for scanner in config.scanners:
            if scanner.enabled:
                _validate_delegate_categories(scanner)

        self.config = config
        self.analysis = analysis
        self._evaluator = None
        self._built_class_specs: Optional[list[tuple[str, dict[str, Any]]]] = None
        self._scanner_pipeline = None
        self._eval_configs: List[EvalConfig] = []
        self._scanner_instances: List[Any] = []

    @classmethod
    def from_description(
        cls,
        description: str,
        llm_provider: Optional[Any] = None,
        name: Optional[str] = None,
    ) -> "AutoEvalPipeline":
        """
        Create pipeline from natural language description.

        Uses LLM-powered analysis when available, falls back to
        rule-based analysis otherwise.

        Args:
            description: Natural language application description
            llm_provider: Optional LLM provider for intelligent analysis
            name: Optional name for the pipeline

        Returns:
            Configured AutoEvalPipeline

        Example:
            pipeline = AutoEvalPipeline.from_description(
                "A customer support chatbot for a healthcare company. "
                "It retrieves patient information and answers questions."
            )
        """
        # Analyze the description
        analyzer = AppAnalyzer(llm_provider=llm_provider)
        analysis = analyzer.analyze(description)

        # Generate recommendations
        recommender = EvalRecommender()
        evals, scanners = recommender.recommend(analysis)

        # Build config
        config = AutoEvalConfig(
            name=name or f"autoeval_{analysis.category.value}",
            description=description[:200] if len(description) > 200 else description,
            app_category=analysis.category.value,
            risk_level=analysis.risk_level.value,
            domain_sensitivity=analysis.domain_sensitivity.value,
            evaluations=evals,
            scanners=scanners,
        )

        return cls(config, analysis)

    @classmethod
    def from_template(cls, template_name: str) -> "AutoEvalPipeline":
        """
        Create pipeline from pre-built template.

        Available templates:
        - customer_support: Customer service chatbots
        - rag_system: RAG-based document Q&A
        - code_assistant: Code generation and review
        - content_moderation: Content filtering and safety
        - agent_workflow: Autonomous agents with tool use
        - healthcare: Healthcare applications (HIPAA)
        - financial: Financial services

        Args:
            template_name: Name of the template to use

        Returns:
            Configured AutoEvalPipeline

        Raises:
            ValueError: If template not found

        Example:
            pipeline = AutoEvalPipeline.from_template("rag_system")
        """
        config = get_template(template_name)
        if config is None:
            available = list(list_templates().keys())
            raise ValueError(
                f"Template '{template_name}' not found. "
                f"Available templates: {available}"
            )
        return cls(config)

    @classmethod
    def from_config(cls, config: AutoEvalConfig) -> "AutoEvalPipeline":
        """
        Create pipeline from existing configuration.

        Args:
            config: AutoEvalConfig instance

        Returns:
            Configured AutoEvalPipeline
        """
        return cls(config)

    @classmethod
    def from_yaml(cls, path: str) -> "AutoEvalPipeline":
        """
        Load pipeline from YAML file.

        Args:
            path: Path to YAML configuration file

        Returns:
            Configured AutoEvalPipeline
        """
        from .export import load_config

        config = load_config(path)
        return cls(config)

    def _is_core_metric(self, name: str) -> bool:
        """Check if a name corresponds to a core metric in the local registry."""
        try:
            from fi.evals.local.registry import get_registry
            return get_registry().is_registered(name)
        except ImportError:
            return False

    def _get_metric_configs(self) -> List[EvalConfig]:
        """Get eval configs that are core metrics (routed through evaluate())."""
        return [
            e for e in self.config.evaluations
            if e.enabled and self._is_core_metric(e.name)
        ]

    def _get_class_configs(self) -> List[EvalConfig]:
        """Get eval configs that are framework classes (routed through Evaluator)."""
        return [
            e for e in self.config.evaluations
            if e.enabled and not self._is_core_metric(e.name)
        ]

    @staticmethod
    def _is_valid_score(score: Any) -> bool:
        return (
            isinstance(score, (int, float))
            and not isinstance(score, bool)
            and math.isfinite(float(score))
        )

    def _run_core_metrics(
        self,
        inputs: Dict[str, Any],
        feedback_store: Optional[Any] = None,
    ) -> List[Any]:
        """Run core metrics via evaluate() API and return EvalResults."""
        from fi.evals import evaluate as core_evaluate
        from fi.evals.core.result import EvalResult

        metric_configs = self._get_metric_configs()
        if not metric_configs:
            return []

        results = []
        for eval_config in metric_configs:
            try:
                result = core_evaluate(
                    eval_config.name,
                    model=eval_config.model,
                    augment=eval_config.augment,
                    feedback_store=feedback_store,
                    **inputs,
                )
            except (ImportError, KeyError, TypeError, ValueError) as e:
                # Local metrics are built on first use; do not score a partial set.
                raise ValueError(
                    f"Core metric {eval_config.name!r} could not run: {type(e).__name__}"
                ) from e
            except Exception as e:
                logger.warning(f"Core metric '{eval_config.name}' failed: {e}")
                results.append(
                    SimpleNamespace(
                        eval_name=eval_config.name,
                        score=None,
                        status="failed",
                        explicit_passed=False,
                        error=str(e),
                    )
                )
                continue
            if result.score is not None and not math.isfinite(result.score):
                # Drop the score and any verdict derived from it: explicit passed=False.
                result = replace(
                    result, score=None, passed=False, status="failed",
                    error="Core metric returned a non-finite score",
                )
            results.append(result)
        return results

    def _build_evaluator(self) -> None:
        """Build the evaluator with framework-class evaluations only."""
        # The public config can change without going through this pipeline's add/remove
        # (another pipeline may share it), so compare it with what was built last time.
        class_configs = self._get_class_configs()
        class_specs = [(c.name, c.params) for c in class_configs]
        if self._evaluator is not None:
            try:
                if class_specs == self._built_class_specs:
                    return
            except Exception:
                pass  # A value that cannot be compared counts as changed.

        from fi.evals.framework import Evaluator, ExecutionMode

        self._evaluator = None
        self._eval_instances = []
        self._eval_configs = []
        for eval_config in class_configs:
            eval_class = _get_eval_class(eval_config.name)
            if eval_class is None:
                raise ValueError(f"unknown evaluation {eval_config.name!r}")

            try:
                instance = eval_class(**eval_config.params)
                if not callable(getattr(instance, "evaluate", None)):
                    raise TypeError("expected an evaluation with an evaluate method")
            except Exception as e:
                raise ValueError(
                    f"Evaluation {eval_config.name!r} could not be built: {type(e).__name__}"
                ) from e
            # Appended together, after the checks, so the two lists stay index-aligned.
            self._eval_instances.append(instance)
            self._eval_configs.append(eval_config)

        if self._eval_instances:
            mode = (
                ExecutionMode.NON_BLOCKING
                if self.config.execution_mode == "non_blocking"
                else ExecutionMode.BLOCKING
            )
            self._evaluator = Evaluator(
                evaluations=self._eval_instances,
                mode=mode,
                max_workers=self.config.parallel_workers,
                fail_fast=self.config.fail_fast,
            )
            # Copy only the outer params dicts: values are compared by identity first,
            # so an uncopyable or heavy constructor argument does not force a rebuild.
            self._built_class_specs = [
                (name, dict(params) if isinstance(params, dict) else params)
                for name, params in class_specs
            ]

    def _build_scanner_pipeline(self) -> None:
        """Build the scanner pipeline with configured scanners."""
        if self._scanner_pipeline is not None:
            return

        from fi.evals.guardrails.scanners import ScannerPipeline

        # Instantiate scanner classes
        self._scanner_instances = []
        for scanner_config in self.config.scanners:
            if not scanner_config.enabled:
                continue

            scanner_class = _get_scanner_class(scanner_config.name)
            if scanner_class is None:
                # An unknown scanner must not be skipped: content would pass unscanned.
                raise ValueError(
                    f"unknown scanner {scanner_config.name!r}; valid: {', '.join(_scanner_names())}"
                )

            try:
                instance = scanner_class(**scanner_config.params)
                from fi.evals.guardrails.scanners.base import BaseScanner

                if not isinstance(instance, BaseScanner):
                    raise TypeError(f"{scanner_config.name} did not return a scanner")
                from fi.evals.guardrails.scanners.regex import RegexScanner

                if isinstance(instance, RegexScanner) and not instance.patterns:
                    raise ValueError(
                        "RegexScanner requires at least one configured pattern"
                    )
                # Set threshold and action if the scanner supports them
                if hasattr(instance, "threshold"):
                    instance.threshold = scanner_config.threshold
                if hasattr(instance, "action"):
                    from fi.evals.guardrails.scanners.base import ScannerAction

                    instance.action = ScannerAction(scanner_config.action)
                self._scanner_instances.append(instance)
            except Exception as e:
                # A configured scanner that cannot be built must not be skipped:
                # content would then pass unscanned.
                raise ValueError(
                    f"Scanner {scanner_config.name} could not be built: {type(e).__name__}"
                ) from e

        if self._scanner_instances:
            self._scanner_pipeline = ScannerPipeline(
                scanners=self._scanner_instances,
                parallel=True,
                fail_fast=self.config.fail_fast,
            )

    def evaluate(
        self,
        inputs: Dict[str, Any],
        scan_content: Optional[str] = None,
        feedback_store: Optional[Any] = None,
    ) -> AutoEvalResult:
        """
        Run the full evaluation pipeline.

        Executes scanners first (fast), then evaluations.
        If scanners block, evaluations may be skipped.

        Args:
            inputs: Input data for evaluations (e.g., query, response, context)
            scan_content: Content to scan (defaults to response from inputs)

        Returns:
            AutoEvalResult with combined results

        Example:
            result = pipeline.evaluate({
                "query": "What is the patient's blood type?",
                "response": "The patient's blood type is O+.",
                "context": "Medical record: Blood type O+",
            })

            if result.passed:
                print("Evaluation passed!")
            else:
                print(f"Failed: {result.explain()}")
        """
        start_time = time.perf_counter()
        required_rate = self.config.global_pass_rate
        if not 0 <= required_rate <= 1:
            raise ValueError("global_pass_rate must be between 0 and 1 inclusive")

        if not isinstance(inputs, dict):
            raise TypeError("evaluate() expects one input dictionary; evaluate each case separately")

        # Build components lazily
        self._build_evaluator()
        # The evaluator was just checked against (or rebuilt from) these configs, in
        # this order, so their thresholds line up with its results. A replaced config
        # with the same name and params reuses the evaluator but brings its own threshold.
        framework_configs = self._get_class_configs()
        self._build_scanner_pipeline()

        scan_result = None
        eval_result = None
        metric_results: List[Any] = []
        blocked_by_scanner = False
        errors: List[str] = []

        # Run scanners first (fast)
        if self._scanner_pipeline:
            content = inputs.get("response") if scan_content is None else scan_content
            context = inputs.get("context")
            scan_result = self._scanner_pipeline.scan(content, context)
            blocked_by_scanner = not scan_result.passed

        enabled_metric_configs = self._get_metric_configs()
        enabled_class_configs = self._get_class_configs()

        # Run evaluations if not blocked
        if not blocked_by_scanner:
            # Core metrics via evaluate() API
            metric_results = self._run_core_metrics(inputs, feedback_store=feedback_store)

            # Framework class evals via Evaluator
            if self._evaluator:
                eval_result = self._evaluator.run(inputs)

        # Determine overall pass/fail
        passed = True
        if scan_result and not scan_result.passed:
            passed = False

        # Count core metric verdicts, using configured thresholds for score-only results.
        if metric_results:
            metric_configs = {e.name: e for e in self._get_metric_configs()}
            passed_count = 0
            has_verdict = False
            for r in metric_results:
                # A failed lookup can also arrive as a result instead of an exception.
                if r.status != "completed":
                    passed = False
                    continue
                verdict = r.explicit_passed
                if verdict is None and r.score is not None:
                    config = metric_configs.get(getattr(r, "eval_name", ""))
                    threshold = config.threshold if config else 0.5
                    verdict = r.score >= threshold
                if isinstance(verdict, bool):
                    has_verdict = True
                    passed_count += int(verdict)
            if not has_verdict or passed_count / len(metric_results) < required_rate:
                passed = False

        result = AutoEvalResult(
            passed=passed,
            scan_result=scan_result,
            eval_result=eval_result,
            metric_results=metric_results,
            blocked_by_scanner=blocked_by_scanner,
            # Read thresholds now, as core metrics do, so a changed threshold applies.
            _framework_thresholds=tuple(c.threshold for c in framework_configs),
        )
        if eval_result is not None:
            rate = _framework_pass_rate(result._framework_outcomes())
            if rate is None or rate < required_rate:
                result.passed = False

        result.total_latency_ms = (time.perf_counter() - start_time) * 1000
        return result

    def _score_core_metric_results(
        self,
        metric_results: List[Any],
        enabled_metric_configs: List[EvalConfig],
        errors: List[str],
    ) -> bool:
        """Validate core metric results against execution status and thresholds."""
        metric_configs = {e.name: e for e in enabled_metric_configs}
        completed_valid_count = 0
        threshold_passed_count = 0
        has_execution_failure = False

        for idx, r in enumerate(metric_results):
            name = getattr(r, "eval_name", None) or (
                enabled_metric_configs[idx].name
                if idx < len(enabled_metric_configs)
                else "unknown"
            )
            status = getattr(r, "status", "completed")
            error = getattr(r, "error", None)
            score = getattr(r, "score", None)
            if status != "completed" or error or not self._is_valid_score(score):
                has_execution_failure = True
                detail = error or getattr(r, "reason", None) or (
                    f"status={status}" if status != "completed" else "missing score"
                )
                errors.append(f"Metric '{name}' failed: {detail}")
                continue

            completed_valid_count += 1
            config = (
                enabled_metric_configs[idx]
                if idx < len(enabled_metric_configs)
                and enabled_metric_configs[idx].name == name
                else metric_configs.get(name)
            )
            threshold = config.threshold if config else 0.5
            if float(score) >= threshold:
                threshold_passed_count += 1

        if len(metric_results) < len(enabled_metric_configs):
            has_execution_failure = True
            errors.append(
                f"Expected {len(enabled_metric_configs)} core metric results, "
                f"got {len(metric_results)}"
            )

        if has_execution_failure or completed_valid_count == 0:
            if not errors:
                errors.append(
                    "All configured core metrics failed to produce a valid score"
                )
            return False

        success_rate = threshold_passed_count / len(metric_results)
        return success_rate >= self.config.global_pass_rate

    def _score_framework_results(
        self,
        eval_result: Any,
        enabled_class_configs: List[EvalConfig],
        errors: List[str],
    ) -> bool:
        """Validate framework evaluation results against build/run failures and thresholds."""
        passed = True
        if self._eval_build_errors:
            passed = False
            errors.extend(self._eval_build_errors)

        if eval_result is None:
            if not self._eval_build_errors:
                errors.append("Configured framework evaluations did not run")
            return False

        batch = eval_result.wait() if eval_result.is_future else eval_result.batch
        if batch is None:
            errors.append("Framework evaluation returned no batch result")
            return False

        if not self._eval_build_errors and len(batch.results) < len(enabled_class_configs):
            passed = False
            errors.append(
                f"Expected {len(enabled_class_configs)} framework evaluation "
                f"results, got {len(batch.results)}"
            )

        fw_completed = 0
        fw_passed = 0
        fw_exec_failure = False
        class_configs_by_name = {e.name: e for e in enabled_class_configs}

        for fw_res in batch.results:
            if not getattr(fw_res, "succeeded", True):
                fw_exec_failure = True
                fw_err = getattr(fw_res, "error", None) or getattr(
                    getattr(fw_res, "status", None), "value", "failed"
                )
                errors.append(f"Evaluation '{fw_res.eval_name}' failed: {fw_err}")
                continue
            val = getattr(fw_res, "value", None)
            val_status = (
                val.get("status", "completed")
                if isinstance(val, dict)
                else getattr(val, "status", "completed")
            )
            val_err = (
                val.get("error")
                if isinstance(val, dict)
                else getattr(val, "error", None)
            )
            if val_status != "completed" or val_err:
                fw_exec_failure = True
                errors.append(
                    f"Evaluation '{fw_res.eval_name}' failed: {val_err or val_status}"
                )
                continue
            val_score = (
                val.get("score")
                if isinstance(val, dict)
                else (val if self._is_valid_score(val) else getattr(val, "score", None))
            )
            val_passed = (
                val.get("passed")
                if isinstance(val, dict)
                else (val if isinstance(val, bool) else getattr(val, "passed", None))
            )
            if val_score is None and not isinstance(val_passed, bool):
                fw_exec_failure = True
                errors.append(f"Evaluation '{fw_res.eval_name}' produced no valid score")
                continue
            if val_score is not None and not self._is_valid_score(val_score):
                fw_exec_failure = True
                errors.append(
                    f"Evaluation '{fw_res.eval_name}' returned a non-finite score"
                )
                continue
            fw_completed += 1
            cfg = class_configs_by_name.get(fw_res.eval_name)
            if isinstance(val_passed, bool):
                if val_passed:
                    fw_passed += 1
            elif val_score is not None:
                threshold = cfg.threshold if cfg else 0.5
                if float(val_score) >= threshold:
                    fw_passed += 1

        if fw_exec_failure or (batch.results and fw_completed == 0):
            return False
        if batch.results:
            if batch.success_rate < self.config.global_pass_rate:
                passed = False
            if fw_passed / len(batch.results) < self.config.global_pass_rate:
                passed = False
        return passed

    def add(self, item: Union[EvalConfig, ScannerConfig]) -> "AutoEvalPipeline":
        """
        Add an evaluation or scanner to the pipeline.

        Args:
            item: EvalConfig or ScannerConfig to add

        Returns:
            Self for chaining

        Example:
            pipeline.add(EvalConfig("CustomEval", threshold=0.8))
            pipeline.add(ScannerConfig("CustomScanner", action="flag"))
        """
        if isinstance(item, EvalConfig):
            self.config.evaluations.append(item)
            self._evaluator = None  # Reset to rebuild
            self._eval_build_errors = []
        elif isinstance(item, ScannerConfig):
            if item.enabled:
                _validate_delegate_categories(item)
            self.config.scanners.append(item)
            self._scanner_pipeline = None  # Reset to rebuild
        else:
            # Anything else (a dict, or another package's ScannerConfig) would
            # otherwise be dropped and the content left unscanned.
            raise TypeError(
                f"add() takes an autoeval EvalConfig or ScannerConfig, not {type(item).__name__}"
            )
        return self

    def remove(self, name: str) -> "AutoEvalPipeline":
        """
        Remove an evaluation or scanner by name.

        Args:
            name: Name of the evaluation or scanner to remove

        Returns:
            Self for chaining

        Example:
            pipeline.remove("CoherenceEval")
        """
        # Try to remove from evaluations
        original_count = len(self.config.evaluations)
        self.config.evaluations = [
            e for e in self.config.evaluations if e.name != name
        ]
        if len(self.config.evaluations) < original_count:
            self._evaluator = None
            self._eval_build_errors = []

        # Try to remove from scanners
        original_count = len(self.config.scanners)
        self.config.scanners = [s for s in self.config.scanners if s.name != name]
        if len(self.config.scanners) < original_count:
            self._scanner_pipeline = None

        return self

    def set_threshold(self, name: str, threshold: float) -> "AutoEvalPipeline":
        """
        Set threshold for an evaluation or scanner.

        Args:
            name: Name of the evaluation or scanner
            threshold: New threshold value (0.0-1.0)

        Returns:
            Self for chaining

        Example:
            pipeline.set_threshold("CoherenceEval", 0.9)
        """
        for e in self.config.evaluations:
            if e.name == name:
                e.threshold = threshold
                self._evaluator = None
                self._eval_build_errors = []

        for s in self.config.scanners:
            if s.name == name:
                s.threshold = threshold
                self._scanner_pipeline = None

        return self

    def enable(self, name: str) -> "AutoEvalPipeline":
        """Enable an evaluation or scanner."""
        # Validate all matches first so a bad entry cannot leave others enabled.
        for scanner in self.config.scanners:
            if scanner.name == name:
                _validate_delegate_categories(scanner)

        for e in self.config.evaluations:
            if e.name == name:
                e.enabled = True
                self._evaluator = None
                self._eval_build_errors = []

        for s in self.config.scanners:
            if s.name == name:
                s.enabled = True
                self._scanner_pipeline = None

        return self

    def disable(self, name: str) -> "AutoEvalPipeline":
        """Disable an evaluation or scanner."""
        for e in self.config.evaluations:
            if e.name == name:
                e.enabled = False
                self._evaluator = None
                self._eval_build_errors = []

        for s in self.config.scanners:
            if s.name == name:
                s.enabled = False
                self._scanner_pipeline = None

        return self

    def export_yaml(self, path: str) -> None:
        """
        Export pipeline configuration to YAML file.

        Args:
            path: Path to write YAML file

        Example:
            pipeline.export_yaml("eval_config.yaml")
        """
        from .export import export_yaml

        export_yaml(self.config, path)

    def export_json(self, path: str) -> None:
        """
        Export pipeline configuration to JSON file.

        Args:
            path: Path to write JSON file
        """
        from .export import export_json

        export_json(self.config, path)

    def explain(self) -> str:
        """
        Get human-readable explanation of the pipeline.

        Returns:
            Detailed explanation string

        Example:
            print(pipeline.explain())
        """
        lines = [self.config.summary()]

        if self.analysis:
            lines.append("")
            lines.append("Analysis Details:")
            lines.append(f"  Confidence: {self.analysis.confidence:.0%}")
            lines.append(f"  Explanation: {self.analysis.explanation}")
            if self.analysis.detected_features:
                lines.append(f"  Detected Features: {', '.join(self.analysis.detected_features)}")

        return "\n".join(lines)

    def summary(self) -> str:
        """Get brief summary of the pipeline."""
        return (
            f"AutoEvalPipeline: {self.config.name}\n"
            f"  Evaluations: {len(self.config.evaluations)}\n"
            f"  Scanners: {len(self.config.scanners)}\n"
            f"  Risk Level: {self.config.risk_level}"
        )

    def __repr__(self) -> str:
        return (
            f"AutoEvalPipeline(name={self.config.name!r}, "
            f"evaluations={len(self.config.evaluations)}, "
            f"scanners={len(self.config.scanners)})"
        )
