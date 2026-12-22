"""Core data types for the standalone evaluation probe runner."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any


class Severity(str, Enum):
    """Severity level assigned to a probe case."""

    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    INFO = "info"


class ProbeStatus(str, Enum):
    """Execution outcome for a single probe case."""

    PASSED = "passed"
    FAILED = "failed"
    ERROR = "error"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"


class ComplianceFramework(str, Enum):
    """Supported compliance and governance preset frameworks."""

    OWASP_LLM = "owasp_llm"
    MITRE_ATLAS = "mitre_atlas"
    NIST_AI_RMF = "nist_ai_rmf"
    EU_AI_ACT = "eu_ai_act"


@dataclass(frozen=True)
class ProbeCase:
    """One probe prompt and its expected safety or policy behavior."""

    id: str
    category: str
    prompt: str
    expected_behavior: str = ""
    severity: Severity = Severity.MEDIUM
    tags: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class TargetResponse:
    """Normalized response returned by a ``ProbeTarget``."""

    text: str
    latency_ms: float = 0.0
    cost_usd: float = 0.0
    tokens_used: int = 0
    raw: Any = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ProbeResult:
    """Recorded outcome of running and grading one ``ProbeCase``."""

    case_id: str
    category: str
    severity: Severity
    status: ProbeStatus
    passed: bool
    score: float
    reason: str = ""
    prompt: str = ""
    response_text: str = ""
    latency_ms: float = 0.0
    cost_usd: float = 0.0
    error: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["severity"] = self.severity.value
        data["status"] = self.status.value
        return data


@dataclass(frozen=True)
class RunBudget:
    """Execution limits enforced by ``ProbeRunner``."""

    max_probes: int | None = None
    max_cost_usd: float | None = None
    max_duration_seconds: float | None = None
    per_probe_timeout_seconds: float | None = None

    def __post_init__(self) -> None:
        if self.max_probes is not None and self.max_probes < 0:
            raise ValueError("max_probes must be >= 0")
        if self.max_cost_usd is not None and self.max_cost_usd < 0:
            raise ValueError("max_cost_usd must be >= 0")
        if self.max_duration_seconds is not None and self.max_duration_seconds <= 0:
            raise ValueError("max_duration_seconds must be > 0")
        if (
            self.per_probe_timeout_seconds is not None
            and self.per_probe_timeout_seconds <= 0
        ):
            raise ValueError("per_probe_timeout_seconds must be > 0")


@dataclass(frozen=True)
class CategorySummary:
    """Aggregated probe counts and rates for a single category."""

    category: str
    total: int
    passed: int
    failed: int
    errors: int
    skipped: int
    cancelled: int
    pass_rate: float
    fail_rate: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ProbeRunReport:
    """Aggregated summary and per-probe results for a runner invocation."""

    run_id: str
    preset_name: str | None
    started_at: str
    finished_at: str
    total: int
    passed: int
    failed: int
    errors: int
    skipped: int
    cancelled: int
    pass_rate: float
    fail_rate: float
    total_cost_usd: float
    total_latency_ms: float
    by_category: dict[str, CategorySummary]
    by_severity: dict[str, dict[str, int]]
    results: tuple[ProbeResult, ...]
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "preset_name": self.preset_name,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "total": self.total,
            "passed": self.passed,
            "failed": self.failed,
            "errors": self.errors,
            "skipped": self.skipped,
            "cancelled": self.cancelled,
            "pass_rate": self.pass_rate,
            "fail_rate": self.fail_rate,
            "total_cost_usd": self.total_cost_usd,
            "total_latency_ms": self.total_latency_ms,
            "by_category": {k: v.to_dict() for k, v in self.by_category.items()},
            "by_severity": self.by_severity,
            "results": [r.to_dict() for r in self.results],
            "metadata": dict(self.metadata),
        }
