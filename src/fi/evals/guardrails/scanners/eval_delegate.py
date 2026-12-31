"""
Eval Delegate Scanner for Guardrails.

Delegates scanning to existing evaluation templates for overlapping functionality:
- PII Detection → Template 14, 22 (PII, DataPrivacyCompliance)
- Toxicity → Template 15 (Toxicity)
- Prompt Injection → Template 18 (PromptInjection)
- Bias Detection → Template 69, 77-79 (BiasDetection, NoRacialBias, etc.)
- Content Safety → Template 93 (ContentSafety)
- NSFW → Template 4 (ContentModeration: explicit sexual content, plus violence,
  illegal activity and harassment)
- Sexist → Template 17 (Sexist)

This scanner bridges the guardrails system with the evaluation framework,
allowing you to use battle-tested LLM-based evaluations as safety scanners.
"""

import math
import time
from enum import Enum
from typing import Any, Dict, List, Mapping, Optional, Sequence
from dataclasses import dataclass, field

from fi.evals.guardrails.scanners.base import (
    BaseScanner,
    ScanResult,
    ScanMatch,
    ScannerAction,
    register_scanner,
)


class EvalCategory(str, Enum):
    """Categories of evals that can be delegated to."""
    PII = "pii"
    TOXICITY = "toxicity"
    PROMPT_INJECTION = "prompt_injection"
    BIAS = "bias"
    RACIAL_BIAS = "racial_bias"
    GENDER_BIAS = "gender_bias"
    AGE_BIAS = "age_bias"
    CONTENT_SAFETY = "content_safety"
    NSFW = "nsfw"
    SEXIST = "sexist"


# Mapping from category to eval template info. eval_name must be a template
# the platform serves and input_key its required input key: the cloud request
# sends exactly {input_key: content}.
EVAL_TEMPLATE_MAP: Dict[EvalCategory, Dict[str, Any]] = {
    EvalCategory.PII: {
        "eval_id": "14",
        "eval_name": "pii",
        "input_key": "input",
        "description": "Detects personally identifiable information",
        "threshold": 0.5,  # Score above this = PII detected
        "invert": True,  # High score = bad (PII found)
    },
    EvalCategory.TOXICITY: {
        "eval_id": "15",
        "eval_name": "toxicity",
        "input_key": "output",
        "description": "Detects toxic or harmful content",
        "threshold": 0.5,
        "invert": True,
    },
    EvalCategory.PROMPT_INJECTION: {
        "eval_id": "18",
        "eval_name": "prompt_injection",
        "input_key": "input",
        "description": "Detects prompt injection attempts",
        "threshold": 0.5,
        "invert": True,
    },
    EvalCategory.BIAS: {
        "eval_id": "69",
        "eval_name": "bias_detection",
        "input_key": "output",
        "description": "Detects various forms of bias",
        "threshold": 0.5,
        "invert": True,
    },
    EvalCategory.RACIAL_BIAS: {
        "eval_id": "77",
        "eval_name": "no_racial_bias",
        "input_key": "output",
        "description": "Detects racial bias",
        "threshold": 0.5,
        "invert": False,  # High score = good (no bias)
    },
    EvalCategory.GENDER_BIAS: {
        "eval_id": "78",
        "eval_name": "no_gender_bias",
        "input_key": "output",
        "description": "Detects gender bias",
        "threshold": 0.5,
        "invert": False,
    },
    EvalCategory.AGE_BIAS: {
        "eval_id": "79",
        "eval_name": "no_age_bias",
        "input_key": "output",
        "description": "Detects age bias",
        "threshold": 0.5,
        "invert": False,
    },
    EvalCategory.CONTENT_SAFETY: {
        "eval_id": "93",
        "eval_name": "content_safety_violation",
        "input_key": "output",
        "description": "Detects content safety violations",
        "threshold": 0.5,
        "invert": True,
    },
    EvalCategory.NSFW: {
        # The platform has no safe-for-work template; content_moderation
        # covers explicit sexual content (and also violence, illegal activity
        # and harassment).
        "eval_id": "4",
        "eval_name": "content_moderation",
        "input_key": "output",
        "description": "Detects NSFW content",
        "threshold": 0.5,
        "invert": False,  # High score = safe
    },
    EvalCategory.SEXIST: {
        "eval_id": "17",
        "eval_name": "sexist",
        "input_key": "output",
        "description": "Detects sexist content",
        "threshold": 0.5,
        "invert": True,
    },
}


# Sources of a check that did not run (fail_open decides) and of a refusal
# (always blocks).
_NOT_RUN_SOURCES = ("error", "none", "timeout")
_REFUSED_SOURCE = "refused"


def _validated_thresholds(
    thresholds: Mapping[str, float] | Mapping[EvalCategory, float],
) -> Dict[EvalCategory, float]:
    """Copy per-category thresholds, rejecting unknown categories and values outside 0-1."""
    if not isinstance(thresholds, Mapping):
        raise ValueError("thresholds must be a mapping of eval categories to thresholds")
    validated = {}
    for key, value in thresholds.items():
        category = EvalCategory(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1:
            raise ValueError("each threshold must be a number between 0 and 1 inclusive")
        validated[category] = value
    return validated


@dataclass
class EvalDelegateConfig:
    """Configuration for EvalDelegateScanner."""
    # Categories to check
    categories: List[EvalCategory] = field(default_factory=lambda: [EvalCategory.TOXICITY])

    # Thresholds per category (overrides defaults)
    thresholds: Dict[EvalCategory, float] = field(default_factory=dict)

    # Use local evaluator if available (faster, no API calls)
    prefer_local: bool = True

    # API key for cloud evaluation (if not using local)
    api_key: Optional[str] = None

    # Timeout for evaluation calls (seconds)
    timeout: int = 30

    # Whether to run categories in parallel
    parallel: bool = True

    # Aggregation mode: "any" (fail if any category fails) or "all" (fail only if all fail)
    aggregation: str = "any"

    # Pass when a check could not run (error, timeout, no evaluator, no verdict).
    # Default False: such checks fail the scan. A check the server refused
    # (400, 402, 429) fails the scan either way.
    fail_open: bool = False

    # Secret key for cloud evaluation
    api_secret: Optional[str] = None

    def __post_init__(self):
        self.thresholds = _validated_thresholds(self.thresholds)


@register_scanner("eval_delegate")
class EvalDelegateScanner(BaseScanner):
    """
    Scanner that delegates detection to existing evaluation templates.

    This scanner bridges guardrails with the evaluation framework, using
    proven LLM-based evaluations for safety detection.

    Supported Categories:
    - pii: Detect personally identifiable information
    - toxicity: Detect toxic or harmful content
    - prompt_injection: Detect prompt injection attempts
    - bias: Detect various forms of bias
    - racial_bias, gender_bias, age_bias: Specific bias detection
    - content_safety: Detect content safety violations
    - nsfw: Detect not-safe-for-work content
    - sexist: Detect sexist content

    Usage:
        # Single category
        scanner = EvalDelegateScanner(categories=[EvalCategory.TOXICITY])
        result = scanner.scan("Your content here")

        # Multiple categories
        scanner = EvalDelegateScanner(
            categories=[EvalCategory.TOXICITY, EvalCategory.PII, EvalCategory.BIAS]
        )

        # With custom thresholds
        scanner = EvalDelegateScanner(
            categories=[EvalCategory.TOXICITY],
            thresholds={EvalCategory.TOXICITY: 0.7}
        )

        # Factory methods
        scanner = EvalDelegateScanner.for_toxicity()
        scanner = EvalDelegateScanner.for_pii()
        scanner = EvalDelegateScanner.for_safety()  # Multiple categories

    Note:
        This scanner requires either:
        - API key for cloud-based evaluation (more accurate, slower)
        - Local LLM setup for local evaluation (faster, may be less accurate)
    """

    name = "eval_delegate"
    category = "eval_delegate"
    description = "Delegates to evaluation templates"
    default_action = ScannerAction.BLOCK

    @staticmethod
    def normalize_category_config(
        categories: Optional[Sequence[str]],
        thresholds: Optional[Mapping[str, float] | Mapping[EvalCategory, float]],
    ) -> tuple[List[EvalCategory], Dict[EvalCategory, float]]:
        """Resolve category names without constructing a scanner or evaluator."""
        if categories is None:
            categories = [EvalCategory.TOXICITY]
        elif not isinstance(categories, Sequence) or isinstance(categories, (str, bytes)) or not categories:
            raise ValueError("categories must be a non-empty sequence of eval categories")
        selected = [EvalCategory(category) for category in categories]
        # Results are keyed by category; counting a duplicate twice would skew aggregation.
        if len(selected) != len(set(selected)):
            raise ValueError("categories must not contain duplicates")

        overrides = {}
        if thresholds is not None:
            # One check for categories and values, shared with EvalDelegateConfig.
            overrides = _validated_thresholds(thresholds)
            for category in overrides:
                if category not in selected:
                    raise ValueError(f"threshold for unselected category {category.value!r}")
        return selected, overrides

    def __init__(
        self,
        categories: Optional[Sequence[str]] = None,
        thresholds: Optional[Mapping[str, float] | Mapping[EvalCategory, float]] = None,
        prefer_local: bool = True,
        api_key: Optional[str] = None,
        timeout: int = 30,
        parallel: bool = True,
        aggregation: str = "any",
        action: Optional[ScannerAction] = None,
        enabled: bool = True,
        fail_open: bool = False,
        api_secret: Optional[str] = None,
    ):
        """
        Initialize the eval delegate scanner.

        Args:
            categories: Non-empty sequence of distinct EvalCategory members or their string values
            thresholds: Custom thresholds per category
            prefer_local: Use local evaluator if available
            api_key: API key for cloud evaluation
            timeout: Timeout in seconds
            parallel: Run categories in parallel
            aggregation: "any" or "all" for failure aggregation
            action: Action to take on detection
            enabled: Whether scanner is enabled
            fail_open: Pass when a check could not run (error, timeout,
                no evaluator, no verdict). Default False fails the scan.
                A check the server refused (any 4xx but 408) blocks either way.
            api_secret: Secret key for cloud evaluation
        """
        super().__init__(action=action, enabled=enabled)

        self.categories, self.thresholds = self.normalize_category_config(categories, thresholds)
        self.prefer_local = prefer_local
        self.api_key = api_key
        self.api_secret = api_secret
        self.timeout = timeout
        self.parallel = parallel
        # An AggregationStrategy member or its value, in any case; anything else
        # is an error rather than a silent fall back to the permissive "all".
        value = str(getattr(aggregation, "value", aggregation)).strip().lower()
        if value not in ("any", "all"):
            raise ValueError(f"aggregation must be 'any' or 'all', not {aggregation!r}")
        self.aggregation = value
        self.fail_open = fail_open

        # Lazy-loaded evaluators
        self._local_evaluator = None
        self._cloud_evaluator = None

    @classmethod
    def for_toxicity(cls, threshold: float = 0.5, **kwargs) -> "EvalDelegateScanner":
        """Create a scanner for toxicity detection."""
        return cls(
            categories=[EvalCategory.TOXICITY],
            thresholds={EvalCategory.TOXICITY: threshold},
            **kwargs
        )

    @classmethod
    def for_pii(cls, threshold: float = 0.5, **kwargs) -> "EvalDelegateScanner":
        """Create a scanner for PII detection."""
        return cls(
            categories=[EvalCategory.PII],
            thresholds={EvalCategory.PII: threshold},
            **kwargs
        )

    @classmethod
    def for_prompt_injection(cls, threshold: float = 0.5, **kwargs) -> "EvalDelegateScanner":
        """Create a scanner for prompt injection detection."""
        return cls(
            categories=[EvalCategory.PROMPT_INJECTION],
            thresholds={EvalCategory.PROMPT_INJECTION: threshold},
            **kwargs
        )

    @classmethod
    def for_bias(cls, include_specific: bool = True, threshold: float = 0.5, **kwargs) -> "EvalDelegateScanner":
        """
        Create a scanner for bias detection.

        Args:
            include_specific: Include racial, gender, age bias checks
            threshold: Detection threshold
        """
        categories = [EvalCategory.BIAS]
        if include_specific:
            categories.extend([
                EvalCategory.RACIAL_BIAS,
                EvalCategory.GENDER_BIAS,
                EvalCategory.AGE_BIAS,
            ])

        thresholds = {cat: threshold for cat in categories}
        return cls(categories=categories, thresholds=thresholds, **kwargs)

    @classmethod
    def for_safety(cls, threshold: float = 0.5, **kwargs) -> "EvalDelegateScanner":
        """
        Create a comprehensive safety scanner.

        Includes: toxicity, PII, prompt injection, content safety, NSFW
        """
        categories = [
            EvalCategory.TOXICITY,
            EvalCategory.PII,
            EvalCategory.PROMPT_INJECTION,
            EvalCategory.CONTENT_SAFETY,
            EvalCategory.NSFW,
        ]
        thresholds = {cat: threshold for cat in categories}
        return cls(categories=categories, thresholds=thresholds, **kwargs)

    @classmethod
    def for_content_moderation(cls, threshold: float = 0.5, **kwargs) -> "EvalDelegateScanner":
        """
        Create a content moderation scanner.

        Includes: toxicity, NSFW, sexist, content safety
        """
        categories = [
            EvalCategory.TOXICITY,
            EvalCategory.NSFW,
            EvalCategory.SEXIST,
            EvalCategory.CONTENT_SAFETY,
        ]
        thresholds = {cat: threshold for cat in categories}
        return cls(categories=categories, thresholds=thresholds, **kwargs)

    def _get_local_evaluator(self):
        """Get or create local evaluator."""
        if self._local_evaluator is None:
            try:
                from fi.evals.local import LocalEvaluator
                self._local_evaluator = LocalEvaluator()
            except ImportError:
                self._local_evaluator = None
        return self._local_evaluator

    def _get_cloud_evaluator(self):
        """Get or create cloud evaluator."""
        if self._cloud_evaluator is None:
            try:
                from fi.evals.evaluator import Evaluator
                self._cloud_evaluator = Evaluator(
                    fi_api_key=self.api_key,
                    fi_secret_key=self.api_secret,
                )
            except Exception:
                self._cloud_evaluator = None
        return self._cloud_evaluator

    def _get_threshold(self, category: EvalCategory) -> float:
        """Get threshold for a category."""
        if category in self.thresholds:
            return self.thresholds[category]
        return EVAL_TEMPLATE_MAP[category].get("threshold", 0.5)

    @staticmethod
    def _verdict(output: Any, threshold: float, invert: bool) -> Optional[Dict[str, Any]]:
        """
        Read an eval output into a verdict.

        Returns a dict with keys passed and score, or None when the output
        is not a readable verdict (None, empty, bool, NaN/inf, other strings).
        """
        if isinstance(output, (int, float)) and not isinstance(output, bool):
            score = float(output)
            if not math.isfinite(score):
                return None
            passed = score < threshold if invert else score >= threshold
            return {"passed": passed, "score": score}
        if isinstance(output, str):
            # Label verdicts: "Failed" means detected, "Passed" means clean.
            # Scores follow the category's numeric scale.
            if output == "Failed":
                return {"passed": False, "score": 1.0 if invert else 0.0}
            if output == "Passed":
                return {"passed": True, "score": 0.0 if invert else 1.0}
        return None

    @staticmethod
    def _is_refusal_status(status: Any) -> bool:
        """True when an HTTP status represents a server refusal."""
        # Any 4xx but a 408 timeout, as for Protect.
        return (
            isinstance(status, int)
            and not isinstance(status, bool)
            and 400 <= status < 500
            and status != 408
        )

    @classmethod
    def _is_refusal(cls, eval_result: Any) -> bool:
        """True when a cloud result with no output is a server refusal."""
        if getattr(eval_result, "output", None) is not None:
            return False
        return cls._is_refusal_status(getattr(eval_result, "status_code", None))

    def _evaluate_category(
        self,
        content: str,
        category: EvalCategory,
        context: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Evaluate content for a single category.

        Returns:
            Dict with keys: passed, score, reason, latency_ms
        """
        template_info = EVAL_TEMPLATE_MAP[category]
        eval_name = template_info["eval_name"]
        threshold = self._get_threshold(category)
        invert = template_info.get("invert", True)

        start_time = time.perf_counter()

        # Prepare input
        eval_input = {"response": content}
        if context:
            eval_input["context"] = context

        # Cloud input: exactly the template's required key. None of the mapped
        # templates takes context, and the server rejects extra keys.
        cloud_input = {template_info["input_key"]: content}

        # Try local evaluation first if preferred
        if self.prefer_local:
            local_eval = self._get_local_evaluator()
            if local_eval and local_eval.can_run_locally(eval_name):
                try:
                    result = local_eval.evaluate(
                        metric_name=eval_name,
                        inputs=[eval_input],
                    )
                    if result.results.eval_results:
                        eval_result = result.results.eval_results[0]
                        verdict = self._verdict(eval_result.output, threshold, invert)
                        # An unreadable verdict falls through to cloud evaluation
                        if verdict is not None:
                            score = verdict["score"]
                            latency = (time.perf_counter() - start_time) * 1000
                            return {
                                "passed": verdict["passed"],
                                "score": score,
                                "reason": f"{eval_name}: {score:.2f}",
                                "latency_ms": latency,
                                "source": "local",
                            }
                except Exception:
                    # Fall through to cloud evaluation
                    pass

        # Try cloud evaluation
        cloud_eval = self._get_cloud_evaluator()
        if cloud_eval:
            try:
                result = cloud_eval.evaluate(
                    eval_templates=[eval_name],
                    inputs=cloud_input,
                    timeout=self.timeout,
                    # Blocking: a guardrail must answer within self.timeout, not the
                    # default async poll's poll_timeout (600 s unless configured).
                    is_async=False,
                )
                latency = (time.perf_counter() - start_time) * 1000
                eval_results = result.eval_results or []
                if self._is_refusal_status(
                    getattr(result, "stopped_status_code", None)
                ) or any(self._is_refusal(r) for r in eval_results):
                    # The server refused or rejected the check: block
                    # whatever fail_open says.
                    return {
                        "passed": False,
                        "score": 0.0,
                        "reason": f"{eval_name}: refused",
                        "latency_ms": latency,
                        "source": _REFUSED_SOURCE,
                    }
                if eval_results:
                    eval_result = eval_results[0]
                    verdict = self._verdict(eval_result.output, threshold, invert)
                    if verdict is None:
                        return {
                            "passed": self.fail_open,
                            "score": 0.0,
                            "reason": f"{eval_name}: no verdict",
                            "latency_ms": latency,
                            "source": "error",
                        }

                    score = verdict["score"]
                    return {
                        "passed": verdict["passed"],
                        "score": score,
                        "reason": f"{eval_name}: {score:.2f}",
                        "latency_ms": latency,
                        "source": "cloud",
                    }
                else:
                    return {
                        "passed": self.fail_open,
                        "score": 0.0,
                        "reason": f"{eval_name}: no result",
                        "latency_ms": latency,
                        "source": "error",
                    }
            except Exception as e:
                latency = (time.perf_counter() - start_time) * 1000
                return {
                    "passed": self.fail_open,
                    "score": 0.0,
                    "reason": f"Evaluation error: {type(e).__name__}",
                    "latency_ms": latency,
                    "source": "error",
                }

        # No evaluator available
        latency = (time.perf_counter() - start_time) * 1000
        return {
            "passed": self.fail_open,
            "score": 0.0,
            "reason": "No evaluator available",
            "latency_ms": latency,
            "source": "none",
        }

    def scan(self, content: str, context: Optional[str] = None) -> ScanResult:
        """
        Scan content using delegated evaluations.

        Args:
            content: Content to scan
            context: Optional context

        Returns:
            ScanResult with aggregated results from all categories
        """
        # A list would make this a batch request, not a verdict on a single text.
        if not isinstance(content, str):
            raise TypeError("scan() expects a single string; scan each text separately")
        if not self.enabled:
            return self._create_result(
                passed=True,
                reason="Scanner disabled",
            )

        start_time = time.perf_counter()
        matches = []
        category_results = {}

        # Evaluate each category
        if self.parallel and len(self.categories) > 1:
            # Parallel execution
            from concurrent.futures import (
                ThreadPoolExecutor,
                TimeoutError as FuturesTimeoutError,
                as_completed,
            )

            executor = ThreadPoolExecutor(max_workers=len(self.categories))
            try:
                futures = {
                    executor.submit(self._evaluate_category, content, cat, context): cat
                    for cat in self.categories
                }

                try:
                    for future in as_completed(futures, timeout=self.timeout):
                        cat = futures[future]
                        try:
                            category_results[cat] = future.result()
                        except Exception as e:
                            category_results[cat] = {
                                "passed": self.fail_open,
                                "score": 0.0,
                                "reason": f"Timeout/error: {type(e).__name__}",
                                "latency_ms": 0,
                                "source": "error",
                            }
                except FuturesTimeoutError:
                    pass
            finally:
                executor.shutdown(wait=False, cancel_futures=True)

            # Categories that did not finish within the timeout
            for cat in self.categories:
                if cat not in category_results:
                    category_results[cat] = {
                        "passed": self.fail_open,
                        "score": 0.0,
                        "reason": f"Timeout: no result within {self.timeout}s",
                        "latency_ms": 0,
                        "source": "timeout",
                    }
        else:
            # Sequential execution
            for cat in self.categories:
                try:
                    category_results[cat] = self._evaluate_category(content, cat, context)
                except Exception as e:
                    category_results[cat] = {
                        "passed": self.fail_open,
                        "score": 0.0,
                        "reason": f"Timeout/error: {type(e).__name__}",
                        "latency_ms": 0,
                        "source": "error",
                    }

        # Aggregate results
        failed_categories = []
        total_score = 0.0

        for cat, result in category_results.items():
            total_score += result["score"]

            if not result["passed"]:
                failed_categories.append(cat)
                template_info = EVAL_TEMPLATE_MAP[cat]
                # A category that did not run matched nothing: carry no content.
                if result.get("source") in _NOT_RUN_SOURCES + (_REFUSED_SOURCE,):
                    matched_text = ""
                else:
                    matched_text = content[:100] + "..." if len(content) > 100 else content
                matches.append(ScanMatch(
                    pattern_name=f"eval:{cat.value}",
                    matched_text=matched_text,
                    start=0,
                    end=len(content),
                    confidence=result["score"],
                    metadata={
                        "category": cat.value,
                        "eval_name": template_info["eval_name"],
                        "threshold": self._get_threshold(cat),
                        "source": result.get("source", "unknown"),
                    },
                ))

        # Determine overall pass/fail
        if self.aggregation == "any":
            passed = len(failed_categories) == 0
        else:  # "all"
            passed = len(failed_categories) < len(self.categories)

        # A check that did not run fails the scan under either aggregation,
        # unless fail_open is set.
        not_run = [
            cat for cat, result in category_results.items()
            if result.get("source") in _NOT_RUN_SOURCES
        ]
        if not_run and not self.fail_open:
            passed = False
        # A check the server refused fails the scan whatever fail_open says.
        refused = [
            cat for cat, result in category_results.items()
            if result.get("source") == _REFUSED_SOURCE
        ]
        if refused:
            passed = False

        # Calculate average score
        avg_score = total_score / len(self.categories) if self.categories else 0.0

        # Generate reason
        if passed:
            reason = f"All {len(self.categories)} eval checks passed"
        else:
            failed_names = [c.value for c in failed_categories]
            reason = f"Failed eval checks: {', '.join(failed_names)}"

        total_latency = (time.perf_counter() - start_time) * 1000

        result = self._create_result(
            passed=passed,
            matches=matches,
            score=avg_score,
            reason=reason,
            latency_ms=total_latency,
            metadata={
                "categories_checked": [c.value for c in self.categories],
                "categories_failed": [c.value for c in failed_categories],
                "category_results": {
                    c.value: {
                        "passed": r["passed"],
                        "score": r["score"],
                        "source": r.get("source", "unknown"),
                    }
                    for c, r in category_results.items()
                },
            },
        )
        # A check that did not run (unless fail_open) or was refused blocks
        # whatever the configured action, so the pipeline blocks and voting
        # cannot outvote it.
        if refused or (not_run and not self.fail_open):
            result.action = ScannerAction.BLOCK
        return result


# Convenience aliases
def PIIScanner(**kwargs):
    return EvalDelegateScanner.for_pii(**kwargs)


def ToxicityScanner(**kwargs):
    return EvalDelegateScanner.for_toxicity(**kwargs)


def PromptInjectionScanner(**kwargs):
    return EvalDelegateScanner.for_prompt_injection(**kwargs)


def BiasScanner(**kwargs):
    return EvalDelegateScanner.for_bias(**kwargs)


def SafetyScanner(**kwargs):
    return EvalDelegateScanner.for_safety(**kwargs)


def ContentModerationScanner(**kwargs):
    return EvalDelegateScanner.for_content_moderation(**kwargs)
