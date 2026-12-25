"""Type definitions for AutoEval."""

import math
from collections.abc import Mapping
from enum import Enum
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, List, Dict, Any, NamedTuple, Optional

if TYPE_CHECKING:
    from fi.evals.framework.types import FrameworkEvalResult


class AppCategory(Enum):
    """Application category classifications."""

    CUSTOMER_SUPPORT = "customer_support"
    RAG_SYSTEM = "rag_system"
    CODE_ASSISTANT = "code_assistant"
    CONTENT_MODERATION = "content_moderation"
    AGENT_WORKFLOW = "agent_workflow"
    CHATBOT = "chatbot"
    SUMMARIZATION = "summarization"
    TRANSLATION = "translation"
    CREATIVE_WRITING = "creative_writing"
    DATA_EXTRACTION = "data_extraction"
    SEARCH = "search"
    QUESTION_ANSWERING = "question_answering"
    UNKNOWN = "unknown"


class RiskLevel(Enum):
    """Risk level for the application.

    Determines threshold strictness:
    - LOW: 0.6 threshold (internal tools, development)
    - MEDIUM: 0.7 threshold (general public-facing)
    - HIGH: 0.8 threshold (healthcare, finance, legal)
    - CRITICAL: 0.9 threshold (safety-critical systems)
    """

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class DomainSensitivity(Enum):
    """Domain sensitivity classification."""

    GENERAL = "general"
    PII_SENSITIVE = "pii_sensitive"
    FINANCIAL = "financial"
    HEALTHCARE = "healthcare"
    LEGAL = "legal"
    CHILDREN = "children"  # COPPA compliance
    GOVERNMENT = "government"


class ScannerAction(Enum):
    """Action to take when scanner detects an issue."""

    BLOCK = "block"
    FLAG = "flag"
    WARN = "warn"
    REDACT = "redact"


@dataclass
class AppRequirement:
    """A detected requirement from app analysis."""

    category: str
    importance: str  # "required", "recommended", "optional"
    reason: str
    suggested_evals: List[str] = field(default_factory=list)
    suggested_scanners: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary."""
        return {
            "category": self.category,
            "importance": self.importance,
            "reason": self.reason,
            "suggested_evals": self.suggested_evals,
            "suggested_scanners": self.suggested_scanners,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "AppRequirement":
        """Create from dictionary."""
        return cls(
            category=data.get("category", ""),
            importance=data.get("importance", "recommended"),
            reason=data.get("reason", ""),
            suggested_evals=data.get("suggested_evals", []),
            suggested_scanners=data.get("suggested_scanners", []),
        )


@dataclass
class AppAnalysis:
    """Result of analyzing an application description."""

    category: AppCategory
    risk_level: RiskLevel
    domain_sensitivity: DomainSensitivity
    requirements: List[AppRequirement]
    detected_features: List[str]  # e.g., ["tool_use", "rag", "multi_turn"]
    confidence: float  # 0.0 to 1.0
    explanation: str

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary."""
        return {
            "category": self.category.value,
            "risk_level": self.risk_level.value,
            "domain_sensitivity": self.domain_sensitivity.value,
            "requirements": [r.to_dict() for r in self.requirements],
            "detected_features": self.detected_features,
            "confidence": self.confidence,
            "explanation": self.explanation,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "AppAnalysis":
        """Create from dictionary."""
        return cls(
            category=AppCategory(data.get("category", "unknown")),
            risk_level=RiskLevel(data.get("risk_level", "medium")),
            domain_sensitivity=DomainSensitivity(
                data.get("domain_sensitivity", "general")
            ),
            requirements=[
                AppRequirement.from_dict(r) for r in data.get("requirements", [])
            ],
            detected_features=data.get("detected_features", []),
            confidence=data.get("confidence", 0.5),
            explanation=data.get("explanation", ""),
        )


class _FrameworkOutcome(NamedTuple):
    eval_name: str
    score: Optional[float]
    passed: Optional[bool]


def _framework_outcome(result: "FrameworkEvalResult", threshold: Optional[float]) -> _FrameworkOutcome:
    from fi.evals.core.result import EvalResult

    value = result.value
    if isinstance(value, Mapping):
        score, verdict = value.get("score"), value.get("passed")
        status = value.get("status", "completed")
    elif isinstance(value, bool):  # A bare verdict.
        score, verdict, status = None, value, "completed"
    elif type(value) is int or isinstance(value, float):  # A bare score.
        score, verdict, status = value, None, "completed"
    else:
        score = getattr(value, "score", None)
        verdict = value.explicit_passed if isinstance(value, EvalResult) else getattr(value, "passed", None)
        status = getattr(value, "status", "completed")

    passed = None
    if result.succeeded and status == "completed":
        if isinstance(verdict, bool):
            passed = verdict
        elif verdict is None and threshold is not None:
            if type(score) is int or (isinstance(score, float) and math.isfinite(score)):
                passed = score >= threshold
    return _FrameworkOutcome(result.eval_name, score, passed)


def _framework_pass_rate(outcomes: List[_FrameworkOutcome]) -> Optional[float]:
    """Count all attempts, but distinguish no verdict from a measured zero."""
    if not any(row.passed is not None for row in outcomes):
        return None
    return sum(row.passed is True for row in outcomes) / len(outcomes)


@dataclass
class AutoEvalResult:
    """Result of running an AutoEval pipeline."""

    passed: bool
    scan_result: Optional[Any] = None  # PipelineResult from scanners
    eval_result: Optional[Any] = None  # EvaluatorResult from evaluator
    metric_results: List[Any] = field(default_factory=list)  # Core EvalResults
    blocked_by_scanner: bool = False
    total_latency_ms: float = 0.0
    errors: List[str] = field(default_factory=list)
    _framework_thresholds: tuple[float, ...] = field(default=(), repr=False)

    def _framework_outcomes(self) -> List[_FrameworkOutcome]:
        batch = (
            self.eval_result.wait()
            if hasattr(self.eval_result, "wait") and self.eval_result.is_future
            else getattr(self.eval_result, "batch", None)
        )
        if batch is None:
            return []
        # Both evaluators return results in submission order, even for repeated names.
        return [
            _framework_outcome(r, self._framework_thresholds[i] if i < len(self._framework_thresholds) else None)
            for i, r in enumerate(batch.results)
        ]

    @property
    def summary(self) -> Dict[str, Any]:
        """Get a summary of the results."""
        from ..llm.usage import aggregate_usage

        summary: Dict[str, Any] = {
            "passed": self.passed,
            "blocked_by_scanner": self.blocked_by_scanner,
            "total_latency_ms": self.total_latency_ms,
        }

        if self.errors:
            summary["errors"] = list(self.errors)

        if self.scan_result:
            summary["scan_passed"] = self.scan_result.passed
            summary["scanners_triggered"] = (
                self.scan_result.blocked_by + self.scan_result.flagged_by
                if hasattr(self.scan_result, "blocked_by")
                else []
            )

        if self.metric_results:
            metric_summary: Dict[str, Dict[str, Any]] = {}
            for r in self.metric_results:
                entry: Dict[str, Any] = {
                    "score": getattr(r, "score", None),
                    "passed": getattr(r, "passed", None),
                    "status": getattr(r, "status", "completed"),
                }
                err = getattr(r, "error", None)
                if err:
                    entry["error"] = err
                usage = getattr(r, "usage", None)
                if isinstance(usage, dict) and usage:
                    entry["usage"] = dict(usage)
                metric_summary[getattr(r, "eval_name", "unknown")] = entry
            summary["metric_results"] = metric_summary
            agg_usage = aggregate_usage(
                getattr(r, "usage", None) for r in self.metric_results
            )
            if agg_usage is not None:
                summary["usage"] = agg_usage

        if self.eval_result:
            outcomes = self._framework_outcomes()
            summary["eval_success_rate"] = _framework_pass_rate(outcomes) or 0.0
            summary["eval_results"] = {
                row.eval_name: {"score": row.score, "passed": row.passed} for row in outcomes
            }

        return summary

    def explain(self) -> str:
        """Return a human-readable explanation of the results."""
        lines = [f"AutoEval Result: {'PASSED' if self.passed else 'FAILED'}"]
        lines.append(f"Total Latency: {self.total_latency_ms:.2f}ms")

        if self.blocked_by_scanner:
            lines.append("\nBlocked by scanner before evaluation.")

        if self.scan_result:
            lines.append(f"\nScanner Result: {'PASSED' if self.scan_result.passed else 'FAILED'}")
            if hasattr(self.scan_result, "blocked_by") and self.scan_result.blocked_by:
                lines.append(f"  Blocked by: {', '.join(self.scan_result.blocked_by)}")
            if hasattr(self.scan_result, "flagged_by") and self.scan_result.flagged_by:
                lines.append(f"  Flagged by: {', '.join(self.scan_result.flagged_by)}")

        if self.metric_results:
            lines.append(f"\nMetric Results ({len(self.metric_results)}):")
            for r in self.metric_results:
                r_status = getattr(r, "status", "completed")
                r_error = getattr(r, "error", None)
                status = (
                    "PASSED"
                    if (r_status == "completed" and getattr(r, "passed", False) is True)
                    else "FAILED"
                )
                score = getattr(r, "score", None)
                score_str = "N/A" if score is None else (
                    f"{score:.2f}" if isinstance(score, float) else str(score)
                )
                name = getattr(r, "eval_name", "unknown")
                detail = f" - {r_error}" if r_error else ""
                lines.append(f"  {name}: {status} (score: {score_str}){detail}")

        if self.errors:
            lines.append(f"\nErrors ({len(self.errors)}):")
            for err in self.errors:
                lines.append(f"  - {err}")

        if self.eval_result:
            outcomes = self._framework_outcomes()
            rate = _framework_pass_rate(outcomes) or 0.0
            lines.append(f"\nFramework Evaluation Result: {rate:.0%} passed")
            for row in outcomes:
                status = "PASSED" if row.passed is True else "FAILED"
                score = f"{row.score:.2f}" if isinstance(row.score, float) else row.score
                lines.append(f"  {row.eval_name}: {status} (score: {score})")

        return "\n".join(lines)
