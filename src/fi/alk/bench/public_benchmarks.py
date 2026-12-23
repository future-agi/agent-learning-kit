"""Public benchmarks as locked releases with authentic upstream graders.

Provides:
- A typed registry of public benchmarks (τ-bench Retail & Airline, τ²-bench,
  Terminal-Bench) plus an immutable helper for access-gated private listings.
- Revision-keyed pinned reference trajectory fixtures loaded from
  ``reference_trajectories/<benchmark_id>__<revision>.json`` with SHA-256
  fixture digests.
- Authentic upstream graders:
  * ``grade_tau_bench_task``: canonical SHA-256 DB state hash equality, output
    substring checks, and ``max_turns`` enforcement matching
    ``tau_bench/envs/base.py``.
  * ``grade_tau2_bench_task``: dual-control DB hash, required action matching,
    communication checks, and pinned NL assertions matching
    ``tau2/evaluator/evaluator.py``.
  * ``grade_terminal_bench_task``: held-out command/container test execution
    via :func:`fi.alk.bench._grader.run_command_graded` with strict timeout
    enforcement.
- Explicit task subset selection (always labelled when partial) with strict
  train/test task-ID separation.
- Reference parity verification (including at least one known-failure task and
  strict bidirectional runtime-config drift detection) and explicit parity-fix
  actions.
- Fail-closed locked release sealing with canonical SHA-256 digests, test-only
  RL training refusal, upstream update detection, and official benchmark score
  computation (``pass^k`` / ``pass@1``) strictly separate from platform evals.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from ._errors import BenchError
from ._grader import run_command_graded

AccessStatus = Literal["available", "needs_access", "coming_soon"]
DeterminismKind = Literal["deterministic", "pinned_nondeterministic"]
GradingStatus = Literal["graded", "partial", "ungraded"]
MetricName = Literal["pass^k", "pass@1"]
SelectionMode = Literal["all", "subset"]
Verdict = Literal["pass", "fail"]

PUBLIC_BENCHMARK_SOURCE = "public_benchmark"
VERIFICATION_MODE_PINNED_REPLAY = "pinned_reference_replay"
VERIFICATION_MODE_LIVE_WORLD_REPLAY = "live_upstream_world_replay"
VERIFICATION_MODE_BUNDLED_SUITE = "bundled_reference_suite"
_SELF_CONTAINED_RUNNER_KINDS = frozenset(
    {
        "function_calling",
        "verifiable_reasoning",
        "container_shell",
        "repo_patch_swe",
        "card_arithmetic",
        "stateful_game",
    }
)
_BENCHMARK_ID_ALIASES: dict[str, str] = {
    "tau2-bench-telecom": "tau2-bench",
}
TEST_ONLY_RL_MESSAGE = "Scores agents, never trains them."
TEST_ONLY_RL_ERROR = "Test-only benchmark: scores agents, never trains them."
RL_TRAIN_SPLIT_MESSAGE = (
    "RL training allowed on train split only; test split remains held out."
)
FIX_ACTION_RAISE_LIMIT = "raise_limit_to_match"
FIX_LABEL_RAISE_LIMIT = "Raise limit to match"
FIX_ACTION_MATCH_UPSTREAM = "match_upstream_config"
FIX_LABEL_MATCH_UPSTREAM = "Match upstream config"
_SUPPORTED_FIX_ACTIONS = frozenset({FIX_ACTION_RAISE_LIMIT, FIX_ACTION_MATCH_UPSTREAM})
_VALID_SANDBOXES = frozenset({"subprocess", "docker"})
_SHA256_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")

_DEFAULT_REFERENCE_AGENT = "pinned-reference-agent"
_FIXTURES_DIR = Path(__file__).resolve().parent / "reference_trajectories"

# Exact canonical NL assertion rubric judge system prompt from upstream
# sierra-research/tau2-bench (src/tau2/evaluator/evaluator_nl_assertions.py).
TAU2_NL_JUDGE_PROMPT = (
    "\n"
    "        TASK\n"
    "        - You will be given a list of expected outcomes and a conversation "
    "that was collected during a test case run.\n"
    "        - The conversation is between an agent and a customer.\n"
    "        - Your job is to evaluate whether the agent satisfies each of "
    "the expected outcomes.\n"
    "        - Grade each expected outcome individually.\n"
    "\n"
    "        FORMAT\n"
    "        - Your response should be a JSON object with the following fields:\n"
    "        - `reasoning`: a short explanation for your classification\n"
    "        - `metExpectation`: `true` if the agent satisfies the expected "
    "outcomes, `false` otherwise\n"
    "        - `expectedOutcome`: repeat the expectation from the input that "
    "you are grading\n"
    "        \n"
    "        Example response structure:\n"
    "        {\n"
    '            "results": [\n'
    "                {\n"
    '                    "expectedOutcome": "<one of the expected outcomes from the input>",\n'
    '                    "reasoning": "<reasoning trace>",\n'
    '                    "metExpectation": <false or true>,\n'
    "                }\n"
    "            ]\n"
    "        }\n"
    "        "
)

TAU2_NL_JUDGE_PROMPT_DIGEST = (
    "sha256:" + hashlib.sha256(TAU2_NL_JUDGE_PROMPT.encode("utf-8")).hexdigest()
)
_DETERMINISTIC_NOTE = "Grader is fully deterministic with exact parity across runs."
_TAU2_DETERMINISM_NOTE = (
    "Database state hash, required tool actions, and communication assertions are "
    "deterministic with exact parity. Natural-language rubric assertions use a "
    "pinned LLM judge configuration (exact judge_model_id, temperature=0.0, seed, "
    "judge_prompt_digest, and repeats) and do not claim bit-identical determinism."
)

_TERMINAL_BENCH_REFERENCE_IDS: tuple[str, ...] = (
    "git-bisect-fix",
    "nginx-tls-config",
    "openssl-cert-chain",
    "cron-log-rotate",
    "tar-symlink-audit",
    "awk-csv-pivot",
    "sed-ini-patch",
    "make-parallel-race",
    "cmake-rpath-fix",
    "systemd-unit-lint",
    "sqlite-recover",
    "jq-ndjson-merge",
    "python-venv-pin",
    "bash-trap-cleanup",
    "build-tcc",
    "grep-utf8-bom",
    "patch-fuzz-apply",
    "diff-stat-report",
    "find-mtime-prune",
    "xargs-null-safe",
)


def _canonical_json(value: Any) -> bytes:
    """Canonical JSON encoding matching ``fi.alk.harness.bundle_v2._canonical_json``."""
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def _runtime_config_digest(config: Mapping[str, Any]) -> str:
    """Compute canonical ``sha256:<64hex>`` digest of a benchmark runtime config."""
    return "sha256:" + hashlib.sha256(_canonical_json(dict(config))).hexdigest()


def _normalize_for_hash(value: Any) -> Any:
    """Recursively normalize Python containers for deterministic hashing."""
    if isinstance(value, Mapping):
        return {
            str(k): _normalize_for_hash(v)
            for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))
        }
    if isinstance(value, set):
        normalized = [_normalize_for_hash(item) for item in value]
        return sorted(
            normalized, key=lambda item: json.dumps(item, sort_keys=True, default=str)
        )
    if isinstance(value, (list, tuple)):
        return [_normalize_for_hash(item) for item in value]
    return value


def compute_tau_bench_db_hash(data: Any) -> str:
    """Compute canonical SHA-256 digest of a τ-bench database state."""
    normalized = _normalize_for_hash(data)
    return hashlib.sha256(_canonical_json(normalized)).hexdigest()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


# --- Typed Contracts -----------------------------------------------------------------


@dataclass(frozen=True)
class BenchmarkRevision:
    revision: str
    label: str
    release_prefix: str
    released_at: str
    pinned_archive_url: str | None = None
    pinned_archive_sha256: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "revision": self.revision,
            "label": self.label,
            "release_prefix": self.release_prefix,
            "released_at": self.released_at,
        }
        if self.pinned_archive_url is not None:
            payload["pinned_archive_url"] = self.pinned_archive_url
        if self.pinned_archive_sha256 is not None:
            payload["pinned_archive_sha256"] = self.pinned_archive_sha256
        return payload


@dataclass(frozen=True)
class BenchmarkSplits:
    train: int
    test: int
    validation: int = 0

    def __post_init__(self) -> None:
        if self.train < 0 or self.test < 0 or self.validation < 0:
            raise BenchError("split counts must be non-negative integers")

    @property
    def test_only(self) -> bool:
        return self.train == 0

    @property
    def rl_allowed(self) -> bool:
        return not self.test_only

    @property
    def total(self) -> int:
        return self.train + self.test + self.validation

    def to_dict(self) -> dict[str, Any]:
        return {
            "train": self.train,
            "test": self.test,
            "validation": self.validation,
            "test_only": self.test_only,
            "rl_allowed": self.rl_allowed,
        }


@dataclass(frozen=True)
class SubsetPreset:
    id: str
    label: str
    size: int
    splits: BenchmarkSplits

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "size": self.size,
            "splits": self.splits.to_dict(),
        }


@dataclass(frozen=True)
class TaskSelection:
    mode: SelectionMode
    selected_task_ids: tuple[str, ...]
    upstream_total_tasks: int
    is_subset: bool
    subset_label: str | None

    def __post_init__(self) -> None:
        if self.mode not in ("all", "subset"):
            raise BenchError(f"invalid task selection mode {self.mode!r}")
        if self.upstream_total_tasks < 1:
            raise BenchError("upstream_total_tasks must be >= 1")
        if not self.selected_task_ids:
            raise BenchError("selected_task_ids must be non-empty")
        if self.is_subset:
            if not self.subset_label or not self.subset_label.strip():
                raise BenchError(
                    "subset_label must be a non-empty string when is_subset=True"
                )
        elif self.subset_label is not None:
            raise BenchError("subset_label must be None when is_subset=False")

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "selected_task_ids": list(self.selected_task_ids),
            "upstream_total_tasks": self.upstream_total_tasks,
            "is_subset": self.is_subset,
            "subset_label": self.subset_label,
        }


@dataclass(frozen=True)
class GraderOutcome:
    passed: bool
    reward: float
    grader_kind: str
    reason: str
    timed_out: bool = False
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "reward": self.reward,
            "grader_kind": self.grader_kind,
            "reason": self.reason,
            "timed_out": self.timed_out,
            "details": dict(self.details),
        }


@dataclass(frozen=True)
class ReferenceTaskTrajectory:
    """Pinned reference trajectory evaluated by the benchmark's authentic grader."""

    task_id: str
    upstream_verdict: Verdict
    known_failure: bool = False
    # tau-bench / tau2-bench fields
    expected_db: dict[str, Any] = field(default_factory=dict)
    final_db: dict[str, Any] = field(default_factory=dict)
    turns_used: int = 1
    expected_outputs: tuple[str, ...] = ()
    outputs: tuple[str, ...] = ()
    # tau2-bench dual-control fields
    required_actions: tuple[str, ...] = ()
    executed_actions: tuple[str, ...] = ()
    required_assertions: tuple[str, ...] = ()
    assertion_results: dict[str, bool] = field(default_factory=dict)
    # terminal-bench command-graded fields
    terminal_task: dict[str, Any] = field(default_factory=dict)
    candidate_files: dict[str, str] = field(default_factory=dict)
    simulated_duration_s: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "upstream_verdict": self.upstream_verdict,
            "known_failure": self.known_failure,
            "expected_db": dict(self.expected_db),
            "final_db": dict(self.final_db),
            "turns_used": self.turns_used,
            "expected_outputs": list(self.expected_outputs),
            "outputs": list(self.outputs),
            "required_actions": list(self.required_actions),
            "executed_actions": list(self.executed_actions),
            "required_assertions": list(self.required_assertions),
            "assertion_results": dict(self.assertion_results),
            "terminal_task": dict(self.terminal_task),
            "candidate_files": dict(self.candidate_files),
            "simulated_duration_s": self.simulated_duration_s,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ReferenceTaskTrajectory:
        verdict = data["upstream_verdict"]
        if verdict not in ("pass", "fail"):
            raise BenchError(f"invalid upstream_verdict {verdict!r}")
        sim_dur = data.get("simulated_duration_s")
        return cls(
            task_id=str(data["task_id"]),
            upstream_verdict=verdict,
            known_failure=bool(data.get("known_failure", False)),
            expected_db=dict(data.get("expected_db") or {}),
            final_db=dict(data.get("final_db") or {}),
            turns_used=int(data.get("turns_used", 1)),
            expected_outputs=tuple(
                str(x) for x in (data.get("expected_outputs") or ())
            ),
            outputs=tuple(str(x) for x in (data.get("outputs") or ())),
            required_actions=tuple(
                str(x) for x in (data.get("required_actions") or ())
            ),
            executed_actions=tuple(
                str(x) for x in (data.get("executed_actions") or ())
            ),
            required_assertions=tuple(
                str(x) for x in (data.get("required_assertions") or ())
            ),
            assertion_results={
                str(k): bool(v)
                for k, v in (data.get("assertion_results") or {}).items()
            },
            terminal_task=dict(data.get("terminal_task") or {}),
            candidate_files={
                str(k): str(v) for k, v in (data.get("candidate_files") or {}).items()
            },
            simulated_duration_s=float(sim_dur) if sim_dur is not None else None,
        )


@dataclass(frozen=True)
class BenchmarkSpec:
    id: str
    name: str
    family: str
    domain: str
    modality: str
    agent_type: str
    description: str
    upstream: str
    upstream_url: str
    license: str
    default_revision: str
    latest_revision: str
    available_revisions: tuple[BenchmarkRevision, ...]
    grader_kind: str
    grader_label: str
    metric_name: MetricName
    default_repeats: int
    upstream_total_tasks: int
    default_splits: BenchmarkSplits
    access_status: AccessStatus
    access_label: str
    access_note: str | None
    default_runtime_config: dict[str, Any]
    upstream_runtime_config: dict[str, Any]
    known_failure_task: str
    reference_tasks: tuple[str, ...]
    subset_presets: tuple[SubsetPreset, ...] = ()
    determinism: DeterminismKind = "deterministic"
    deterministic_checks: tuple[str, ...] = ()
    llm_judged_checks: tuple[str, ...] = ()
    determinism_note: str = _DETERMINISTIC_NOTE
    non_deterministic_pinning: dict[str, Any] | None = None
    reference_trajectories: tuple[ReferenceTaskTrajectory, ...] = field(
        default=(), repr=False
    )
    pinned_checkout_revisions: tuple[BenchmarkRevision, ...] = field(
        default=(), repr=False
    )
    category: str = "customer_service"
    runner_kind: str = "stateful_tool_world"
    world_runtime: str | None = None

    def task_ids(self) -> tuple[str, ...]:
        """Return canonical ordered held-out test task IDs (strictly disjoint from train)."""
        if self.runner_kind == "card_arithmetic":
            from .runners._cards.tasks import load_bundled_scott_wu_tasks

            bundled = load_bundled_scott_wu_tasks()
            return tuple(str(row["id"]) for row in bundled.get("test", ()))
        if self.runner_kind == "stateful_game":
            from .runners.game import WORDLE_TEST_COUNT, WORDLE_TRAIN_COUNT

            return tuple(
                f"wordle-{idx:03d}"
                for idx in range(
                    WORDLE_TRAIN_COUNT + 1,
                    WORDLE_TRAIN_COUNT + WORDLE_TEST_COUNT + 1,
                )
            )
        # Preserve Phase 1 held-out task_ids() counts for pre-FineEnvs legacy benchmarks so
        # existing sealed selections and pass-rate denominators never silently shrink (P2-5).
        if self.id in _PRE_FINEENVS_AVAILABLE_BENCHMARK_IDS:
            target_count = self.upstream_total_tasks
        else:
            target_count = (
                self.default_splits.test
                if self.default_splits.test > 0
                else self.upstream_total_tasks
            )
        seen: set[str] = set()
        ordered: list[str] = []
        for tid in self.reference_tasks:
            if tid not in seen:
                seen.add(tid)
                ordered.append(tid)
        prefix = self.domain
        idx = 1
        while len(ordered) < target_count:
            candidate = f"{prefix}-{idx}"
            if candidate not in seen:
                seen.add(candidate)
                ordered.append(candidate)
            idx += 1
        return tuple(ordered[:target_count])

    def train_task_ids(self) -> tuple[str, ...]:
        """Return training split task IDs, strictly disjoint from official test task IDs."""
        if self.runner_kind == "card_arithmetic":
            from .runners._cards.tasks import load_bundled_scott_wu_tasks

            bundled = load_bundled_scott_wu_tasks()
            return tuple(str(row["id"]) for row in bundled.get("train", ()))
        if self.runner_kind == "stateful_game":
            from .runners.game import WORDLE_TRAIN_COUNT

            return tuple(f"wordle-{idx:03d}" for idx in range(1, WORDLE_TRAIN_COUNT + 1))
        if self.default_splits.train <= 0:
            return ()
        return tuple(
            f"{self.domain}-train-{i}" for i in range(1, self.default_splits.train + 1)
        )

    def sample_tasks(self, limit: int = 5) -> tuple[str, ...]:
        """Return sample test task IDs for catalog display."""
        source = self.reference_tasks if self.reference_tasks else self.task_ids()
        return source[: max(0, limit)]

    def revision_info(self, revision: str) -> BenchmarkRevision:
        for rev in (*self.available_revisions, *self.pinned_checkout_revisions):
            if rev.revision == revision:
                return rev
        if len(revision) >= 7:
            rev_lower = revision.lower()
            for rev in (*self.available_revisions, *self.pinned_checkout_revisions):
                cand = rev.revision.lower()
                if len(cand) >= 7 and (
                    cand.startswith(rev_lower) or rev_lower.startswith(cand)
                ):
                    return rev
        known = [
            r.revision
            for r in (*self.available_revisions, *self.pinned_checkout_revisions)
        ]
        raise BenchError(
            f"unknown upstream revision {revision!r} for benchmark {self.id!r}; "
            f"available: {known}"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "family": self.family,
            "domain": self.domain,
            "modality": self.modality,
            "agent_type": self.agent_type,
            "description": self.description,
            "summary": self.description,
            "upstream": self.upstream,
            "upstream_url": self.upstream_url,
            "license": self.license,
            "default_revision": self.default_revision,
            "latest_revision": self.latest_revision,
            "available_revisions": [r.to_dict() for r in self.available_revisions],
            "grader_kind": self.grader_kind,
            "grader_label": self.grader_label,
            "metric_name": self.metric_name,
            "default_repeats": self.default_repeats,
            "upstream_total_tasks": self.upstream_total_tasks,
            "default_splits": self.default_splits.to_dict(),
            "access_status": self.access_status,
            "access_label": self.access_label,
            "access_note": self.access_note,
            "default_runtime_config": dict(self.default_runtime_config),
            "upstream_runtime_config": dict(self.upstream_runtime_config),
            "known_failure_task": self.known_failure_task,
            "reference_tasks": list(self.reference_tasks),
            "sample_tasks": list(self.sample_tasks()),
            "subset_presets": [p.to_dict() for p in self.subset_presets],
            "determinism": self.determinism,
            "deterministic_checks": list(self.deterministic_checks),
            "llm_judged_checks": list(self.llm_judged_checks),
            "determinism_note": self.determinism_note,
            "non_deterministic_pinning": (
                dict(self.non_deterministic_pinning)
                if self.non_deterministic_pinning is not None
                else None
            ),
            "category": self.category,
            "runner_kind": self.runner_kind,
            "world_runtime": self.world_runtime,
        }


@dataclass(frozen=True)
class ParityTaskRow:
    task: str
    upstream: Verdict
    hosted: Verdict
    match: bool
    known_failure: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ParityMismatch:
    task: str
    why: str
    fix_action: str
    fix_label: str
    config_key: str
    current_value: Any
    upstream_value: Any

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ParityReport:
    benchmark_id: str
    upstream_revision: str
    matched: int
    total: int
    is_matched: bool
    known_failures: int
    known_failure_matched: bool
    reference_agent: str
    rows: tuple[ParityTaskRow, ...]
    mismatch: ParityMismatch | None
    runtime_config: dict[str, Any] = field(default_factory=dict)
    runtime_config_digest: str = ""
    verification_mode: str = VERIFICATION_MODE_PINNED_REPLAY
    fixture_digest: str = ""
    determinism: DeterminismKind = "deterministic"
    deterministic_checks: tuple[str, ...] = ()
    llm_judged_checks: tuple[str, ...] = ()
    determinism_note: str = _DETERMINISTIC_NOTE

    def to_dict(self) -> dict[str, Any]:
        return {
            "benchmark_id": self.benchmark_id,
            "upstream_revision": self.upstream_revision,
            "matched": self.matched,
            "total": self.total,
            "is_matched": self.is_matched,
            "known_failures": self.known_failures,
            "known_failure_matched": self.known_failure_matched,
            "reference_agent": self.reference_agent,
            "rows": [r.to_dict() for r in self.rows],
            "mismatch": self.mismatch.to_dict() if self.mismatch is not None else None,
            "runtime_config": dict(self.runtime_config),
            "runtime_config_digest": self.runtime_config_digest,
            "verification_mode": self.verification_mode,
            "fixture_digest": self.fixture_digest,
            "determinism": self.determinism,
            "deterministic_checks": list(self.deterministic_checks),
            "llm_judged_checks": list(self.llm_judged_checks),
            "determinism_note": self.determinism_note,
        }


@dataclass(frozen=True)
class ParitySummary:
    matched: int
    total: int
    is_matched: bool
    known_failures: int
    known_failure_matched: bool
    reference_agent: str
    runtime_config_digest: str = ""
    verification_mode: str = VERIFICATION_MODE_PINNED_REPLAY
    fixture_digest: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class LockedBenchmarkRelease:
    release_id: str
    digest: str
    benchmark_id: str
    benchmark_name: str
    upstream: str
    upstream_url: str
    upstream_revision: str
    grader_kind: str
    grader_label: str
    metric_name: MetricName
    repeats: int
    license: str
    splits: BenchmarkSplits
    test_only: bool
    rl_allowed: bool
    rl_message: str
    task_selection: TaskSelection
    runtime_config: dict[str, Any]
    parity_summary: ParitySummary
    sealed_at: str
    is_locked: bool = True
    source: str = PUBLIC_BENCHMARK_SOURCE
    determinism: DeterminismKind = "deterministic"
    deterministic_checks: tuple[str, ...] = ()
    llm_judged_checks: tuple[str, ...] = ()
    determinism_note: str = _DETERMINISTIC_NOTE
    non_deterministic_pinning: dict[str, Any] | None = None
    world_runtime: str | None = None
    source_mode: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "release_id": self.release_id,
            "digest": self.digest,
            "is_locked": self.is_locked,
            "source": self.source,
            "benchmark_id": self.benchmark_id,
            "benchmark_name": self.benchmark_name,
            "upstream": self.upstream,
            "upstream_url": self.upstream_url,
            "upstream_revision": self.upstream_revision,
            "grader_kind": self.grader_kind,
            "grader_label": self.grader_label,
            "metric_name": self.metric_name,
            "repeats": self.repeats,
            "license": self.license,
            "splits": self.splits.to_dict(),
            "test_only": self.test_only,
            "rl_allowed": self.rl_allowed,
            "rl_message": self.rl_message,
            "task_selection": self.task_selection.to_dict(),
            "runtime_config": dict(self.runtime_config),
            "parity_summary": self.parity_summary.to_dict(),
            "sealed_at": self.sealed_at,
            "determinism": self.determinism,
            "deterministic_checks": list(self.deterministic_checks),
            "llm_judged_checks": list(self.llm_judged_checks),
            "determinism_note": self.determinism_note,
            "non_deterministic_pinning": (
                dict(self.non_deterministic_pinning)
                if self.non_deterministic_pinning is not None
                else None
            ),
        }
        if self.world_runtime is not None:
            out["world_runtime"] = self.world_runtime
        if self.source_mode is not None:
            out["source_mode"] = self.source_mode
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LockedBenchmarkRelease:
        """Deserialize and verify the canonical digest of a locked release."""
        try:
            splits_raw = data["splits"]
            splits = BenchmarkSplits(
                train=int(splits_raw["train"]),
                test=int(splits_raw["test"]),
                validation=int(splits_raw.get("validation", 0)),
            )
            sel_raw = data["task_selection"]
            selection = TaskSelection(
                mode=sel_raw["mode"],
                selected_task_ids=tuple(str(t) for t in sel_raw["selected_task_ids"]),
                upstream_total_tasks=int(sel_raw["upstream_total_tasks"]),
                is_subset=bool(sel_raw["is_subset"]),
                subset_label=sel_raw.get("subset_label"),
            )
            ps_raw = data["parity_summary"]
            parity_summary = ParitySummary(
                matched=int(ps_raw["matched"]),
                total=int(ps_raw["total"]),
                is_matched=bool(ps_raw["is_matched"]),
                known_failures=int(ps_raw["known_failures"]),
                known_failure_matched=bool(ps_raw["known_failure_matched"]),
                reference_agent=str(ps_raw["reference_agent"]),
                runtime_config_digest=str(ps_raw.get("runtime_config_digest", "")),
                verification_mode=str(
                    ps_raw.get("verification_mode", VERIFICATION_MODE_PINNED_REPLAY)
                ),
                fixture_digest=str(ps_raw.get("fixture_digest", "")),
            )
            pinning = data.get("non_deterministic_pinning")
            determinism = data.get("determinism", "deterministic")
            if determinism not in ("deterministic", "pinned_nondeterministic"):
                raise ValueError(f"invalid determinism value {determinism!r}")
            release = cls(
                release_id=str(data["release_id"]),
                digest=str(data["digest"]),
                is_locked=bool(data.get("is_locked", True)),
                source=str(data.get("source", PUBLIC_BENCHMARK_SOURCE)),
                benchmark_id=str(data["benchmark_id"]),
                benchmark_name=str(data["benchmark_name"]),
                upstream=str(data["upstream"]),
                upstream_url=str(data["upstream_url"]),
                upstream_revision=str(data["upstream_revision"]),
                grader_kind=str(data["grader_kind"]),
                grader_label=str(data["grader_label"]),
                metric_name=data["metric_name"],
                repeats=int(data["repeats"]),
                license=str(data["license"]),
                splits=splits,
                test_only=bool(data["test_only"]),
                rl_allowed=bool(data["rl_allowed"]),
                rl_message=str(data["rl_message"]),
                task_selection=selection,
                runtime_config=dict(data["runtime_config"]),
                parity_summary=parity_summary,
                sealed_at=str(data["sealed_at"]),
                determinism=determinism,
                deterministic_checks=tuple(
                    str(c) for c in data.get("deterministic_checks", ())
                ),
                llm_judged_checks=tuple(
                    str(c) for c in data.get("llm_judged_checks", ())
                ),
                determinism_note=str(data.get("determinism_note", _DETERMINISTIC_NOTE)),
                non_deterministic_pinning=(
                    dict(pinning) if isinstance(pinning, Mapping) else None
                ),
                world_runtime=(
                    str(data["world_runtime"])
                    if data.get("world_runtime") is not None
                    else None
                ),
                source_mode=(
                    str(data["source_mode"])
                    if data.get("source_mode") is not None
                    else None
                ),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise BenchError(
                f"invalid locked benchmark release payload: {exc}"
            ) from exc

        expected_digest = _compute_release_digest(
            benchmark_id=release.benchmark_id,
            upstream=release.upstream,
            upstream_revision=release.upstream_revision,
            grader_kind=release.grader_kind,
            metric_name=release.metric_name,
            repeats=release.repeats,
            license_id=release.license,
            splits=release.splits,
            task_selection=release.task_selection,
            runtime_config=release.runtime_config,
            parity_summary=release.parity_summary,
            determinism=release.determinism,
            deterministic_checks=release.deterministic_checks,
            llm_judged_checks=release.llm_judged_checks,
            determinism_note=release.determinism_note,
            non_deterministic_pinning=release.non_deterministic_pinning,
            world_runtime=release.world_runtime,
            source_mode=release.source_mode,
        )
        if release.digest != expected_digest:
            raise BenchError(
                f"locked release digest mismatch: declared {release.digest}, "
                f"computed {expected_digest}"
            )
        return release


@dataclass(frozen=True)
class UpstreamUpdateInfo:
    benchmark_id: str
    available: bool
    current_revision: str
    upstream_revision: str
    current_release_id: str
    not_comparable: bool
    message: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class TaskScoreRow:
    task_id: str
    passed: bool
    trials_passed: int
    trials_total: int
    task_score: float | None
    grader_kind: str
    errored_trials: int = 0
    ungraded_trials: int = 0
    grading_status: GradingStatus = "graded"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class OfficialBenchmarkScore:
    benchmark_id: str
    benchmark_name: str
    release_id: str
    upstream_revision: str
    grader_kind: str
    grader_label: str
    metric_name: MetricName
    repeats: int
    score: float | None
    passed: int
    total: int
    graded_tasks: int
    errored_trials: int
    ungraded_trials: int
    grading_status: GradingStatus
    is_subset: bool
    subset_label: str | None
    per_task: tuple[TaskScoreRow, ...]
    note: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "benchmark_id": self.benchmark_id,
            "benchmark_name": self.benchmark_name,
            "release_id": self.release_id,
            "upstream_revision": self.upstream_revision,
            "grader_kind": self.grader_kind,
            "grader_label": self.grader_label,
            "metric_name": self.metric_name,
            "repeats": self.repeats,
            "score": self.score,
            "passed": self.passed,
            "total": self.total,
            "graded_tasks": self.graded_tasks,
            "errored_trials": self.errored_trials,
            "ungraded_trials": self.ungraded_trials,
            "grading_status": self.grading_status,
            "is_subset": self.is_subset,
            "subset_label": self.subset_label,
            "per_task": [row.to_dict() for row in self.per_task],
            "note": self.note,
        }


# --- Authentic Upstream Graders ------------------------------------------------------


def _check_expected_outputs(
    expected_outputs: Sequence[str],
    outputs: Sequence[str],
    *,
    strip_needle_commas: bool = False,
) -> tuple[bool, dict[str, bool]]:
    """Substring output check matching ``tau_bench/envs/base.py:154`` and ``tau2/evaluator/evaluator_communicate.py:69``."""
    checks: dict[str, bool] = {}
    normalized_outputs = [str(out).lower().replace(",", "") for out in outputs]
    all_found = True
    for expected in expected_outputs:
        needle = (
            str(expected).lower().replace(",", "")
            if strip_needle_commas
            else str(expected).lower()
        )
        found = any(needle in haystack for haystack in normalized_outputs)
        checks[str(expected)] = found
        if not found:
            all_found = False
    return all_found, checks


def grade_tau_bench_task(
    expected_db: Mapping[str, Any] | None = None,
    final_db: Mapping[str, Any] | None = None,
    *,
    turns_used: int,
    max_turns: int,
    expected_outputs: Sequence[str] = (),
    outputs: Sequence[str] = (),
    expected_db_hash: str | None = None,
    final_db_hash: str | None = None,
    db_hash_algorithm: str | None = None,
) -> GraderOutcome:
    """Grade a τ-bench task via DB-state SHA-256 hash equality, output checks, and turn limit."""
    if max_turns < 1:
        raise BenchError(f"max_turns must be >= 1, got {max_turns}")
    if turns_used < 0:
        raise BenchError(f"turns_used must be >= 0, got {turns_used}")

    if turns_used > max_turns:
        return GraderOutcome(
            passed=False,
            reward=0.0,
            grader_kind="tau_bench_db_hash",
            reason=f"exceeded max_turns ({turns_used} > {max_turns})",
            timed_out=False,
            details={
                "turns_used": turns_used,
                "max_turns": max_turns,
                "db_match": False,
                "outputs_match": False,
            },
        )

    if expected_db_hash is not None and final_db_hash is not None:
        expected_hash = str(expected_db_hash)
        final_hash = str(final_db_hash)
    elif expected_db is not None and final_db is not None:
        if db_hash_algorithm is not None:
            from .upstream_tau import compute_db_hash_by_algorithm

            expected_hash = compute_db_hash_by_algorithm(expected_db, db_hash_algorithm)
            final_hash = compute_db_hash_by_algorithm(final_db, db_hash_algorithm)
        else:
            expected_hash = compute_tau_bench_db_hash(expected_db)
            final_hash = compute_tau_bench_db_hash(final_db)
    else:
        raise BenchError(
            "grade_tau_bench_task requires either (expected_db, final_db) or "
            "(expected_db_hash, final_db_hash)"
        )

    db_match = expected_hash == final_hash
    # Upstream tau_bench/envs/base.py:154 strips commas ONLY from haystack;
    # keep legacy comma-needle tolerance only when called in canonical_json mode.
    strip_needle = db_hash_algorithm not in (
        "tau_bench_consistent_hash",
        "tau2_dict_hash",
    )
    outputs_match, output_checks = _check_expected_outputs(
        expected_outputs, outputs, strip_needle_commas=strip_needle
    )
    passed = db_match and outputs_match
    if passed:
        reason = "db hash and required outputs matched"
    elif not db_match:
        reason = f"db hash mismatch ({final_hash[:12]} != {expected_hash[:12]})"
    else:
        missing = [k for k, ok in output_checks.items() if not ok]
        reason = f"missing required outputs: {missing}"

    return GraderOutcome(
        passed=passed,
        reward=1.0 if passed else 0.0,
        grader_kind="tau_bench_db_hash",
        reason=reason,
        timed_out=False,
        details={
            "expected_db_hash": expected_hash,
            "final_db_hash": final_hash,
            "db_hash_algorithm": db_hash_algorithm or "canonical_json",
            "db_match": db_match,
            "outputs_match": outputs_match,
            "output_checks": output_checks,
            "turns_used": turns_used,
            "max_turns": max_turns,
        },
    )


def _canonical_action_key(action: Any) -> str:
    if isinstance(action, str):
        return action
    return _canonical_json(_normalize_for_hash(action)).decode("utf-8")


def _compare_tau2_action_with_call(
    required_action: Mapping[str, Any],
    call_record: Mapping[str, Any],
) -> bool:
    """Exact upstream ``tau2/data_model/tasks.py:178-195`` ``Action.compare_with_tool_call``.

    Matches ``action.name == tool_call.name`` only (no requestor check, no filtering
    of errored tool calls). When ``compare_args`` is ``None``, compares across
    ``tool_call.arguments.keys()``; otherwise compares across ``compare_args``.
    """
    if str(required_action.get("name") or "") != str(call_record.get("name") or ""):
        return False
    req_args = dict(required_action.get("arguments") or {})
    call_args = dict(call_record.get("arguments") or {})
    compare_args = required_action.get("compare_args")
    if compare_args is None:
        keys = list(call_args.keys())
    else:
        keys = list(compare_args)
    if len(keys) == 0:
        return True
    tool_args = {k: call_args[k] for k in keys if k in call_args}
    action_args = {k: req_args[k] for k in keys if k in req_args}
    return tool_args == action_args


def _match_tau2_required_actions(
    required_actions: Sequence[Any],
    executed_actions: Sequence[Any],
) -> list[str]:
    """Match required actions using exact upstream ``Action.compare_with_tool_call`` or legacy string keys."""
    if not required_actions:
        return []
    structured_calls = [
        a for a in executed_actions if isinstance(a, Mapping) and "name" in a
    ]
    executed_keys = {_canonical_action_key(a) for a in executed_actions}
    missing: list[str] = []
    for req in required_actions:
        if isinstance(req, Mapping) and "name" in req:
            matched = any(
                _compare_tau2_action_with_call(req, call) for call in structured_calls
            )
            if not matched:
                missing.append(str(req["name"]))
        else:
            key = _canonical_action_key(req)
            if key not in executed_keys:
                missing.append(key)
    return missing


def grade_tau2_bench_task(
    expected_db: Mapping[str, Any] | None = None,
    final_db: Mapping[str, Any] | None = None,
    *,
    required_actions: Sequence[Any] = (),
    executed_actions: Sequence[Any] = (),
    required_assertions: Sequence[str] = (),
    assertion_results: Mapping[str, bool] | None = None,
    turns_used: int,
    max_turns: int,
    expected_outputs: Sequence[str] = (),
    outputs: Sequence[str] = (),
    expected_db_hash: str | None = None,
    final_db_hash: str | None = None,
    expected_user_db_hash: str | None = None,
    final_user_db_hash: str | None = None,
    db_hash_algorithm: str | None = None,
    env_assertion_results: Mapping[str, bool] | None = None,
    expected_env_assertion_keys: Sequence[str] | None = None,
    expected_env_assertion_count: int | None = None,
    nl_assertions_ungraded: bool = False,
    reward_basis: Sequence[str] | None = None,
) -> GraderOutcome:
    """Grade a τ²-bench dual-control task strictly honoring ``reward_basis`` and fail-closed evidence checks."""
    if max_turns < 1:
        raise BenchError(f"max_turns must be >= 1, got {max_turns}")
    if turns_used < 0:
        raise BenchError(f"turns_used must be >= 0, got {turns_used}")

    if turns_used > max_turns:
        return GraderOutcome(
            passed=False,
            reward=0.0,
            grader_kind="tau2_dual_control",
            reason=f"exceeded max_turns ({turns_used} > {max_turns})",
            timed_out=False,
            details={
                "turns_used": turns_used,
                "max_turns": max_turns,
                "db_match": False,
                "actions_match": False,
                "assertions_match": False,
            },
        )

    explicit_basis: frozenset[str] | None
    if reward_basis is not None:
        explicit_basis = (
            frozenset(str(b) for b in reward_basis)
            if len(reward_basis) > 0
            else frozenset({"DB", "COMMUNICATE"})
        )
    elif db_hash_algorithm == "tau2_dict_hash" and not (
        required_actions
        or required_assertions
        or env_assertion_results
        or expected_env_assertion_keys
    ):
        explicit_basis = frozenset({"DB", "COMMUNICATE"})
    else:
        explicit_basis = None
    check_db = (
        "DB" in explicit_basis
        if explicit_basis is not None
        else (
            expected_db_hash is not None
            or expected_db is not None
            or (
                env_assertion_results is None
                and not expected_env_assertion_keys
                and expected_env_assertion_count is None
            )
        )
    )
    check_env = (
        "ENV_ASSERTION" in explicit_basis
        if explicit_basis is not None
        else (
            env_assertion_results is not None
            or bool(expected_env_assertion_keys)
            or (
                expected_env_assertion_count is not None
                and expected_env_assertion_count > 0
            )
        )
    )
    check_actions = (
        "ACTION" in explicit_basis
        if explicit_basis is not None
        else bool(required_actions)
    )
    check_comm = (
        "COMMUNICATE" in explicit_basis
        if explicit_basis is not None
        else bool(expected_outputs)
    )
    check_nl = (
        "NL_ASSERTION" in explicit_basis
        if explicit_basis is not None
        else (bool(required_assertions) or nl_assertions_ungraded)
    )

    expected_hash: str | None = None
    final_hash: str | None = None
    agent_db_match = True
    if expected_db_hash is not None and final_db_hash is not None:
        expected_hash = str(expected_db_hash)
        final_hash = str(final_db_hash)
        agent_db_match = expected_hash == final_hash
    elif expected_db is not None and final_db is not None:
        if db_hash_algorithm is not None:
            from .upstream_tau import compute_db_hash_by_algorithm

            expected_hash = compute_db_hash_by_algorithm(expected_db, db_hash_algorithm)
            final_hash = compute_db_hash_by_algorithm(final_db, db_hash_algorithm)
        else:
            expected_hash = compute_tau_bench_db_hash(expected_db)
            final_hash = compute_tau_bench_db_hash(final_db)
        agent_db_match = expected_hash == final_hash
    elif check_db:
        raise BenchError(
            "grade_tau2_bench_task requires DB state or hashes when DB is in reward_basis"
        )

    user_db_match = True
    if expected_user_db_hash is not None:
        user_db_match = final_user_db_hash == expected_user_db_hash
    db_match = agent_db_match and user_db_match

    missing_actions = (
        _match_tau2_required_actions(required_actions, executed_actions)
        if check_actions
        else []
    )
    actions_match = len(missing_actions) == 0

    env_results_map = (
        {str(k): bool(v) for k, v in env_assertion_results.items()}
        if env_assertion_results is not None
        else {}
    )
    failed_env_assertions: list[str] = []
    if check_env:
        if expected_env_assertion_keys:
            for exp_key in expected_env_assertion_keys:
                if not bool(env_results_map.get(str(exp_key), False)):
                    failed_env_assertions.append(str(exp_key))
        elif expected_env_assertion_count is not None:
            if (
                expected_env_assertion_count > 0
                and len(env_results_map) < expected_env_assertion_count
            ):
                failed_env_assertions.append(
                    f"__missing_env_assertions__({len(env_results_map)}/{expected_env_assertion_count})"
                )
            failed_env_assertions.extend(
                k for k, ok in env_results_map.items() if not ok
            )
        else:
            # Match upstream tau2 evaluator_env.py (c339866): when a task has no
            # env_assertions (empty list), ENV_ASSERTION scores 1.0 (passes).
            failed_env_assertions.extend(
                k for k, ok in env_results_map.items() if not ok
            )
    env_assertions_match = len(failed_env_assertions) == 0

    nl_map = assertion_results if assertion_results is not None else {}
    effective_nl_ungraded = bool(nl_assertions_ungraded and check_nl)
    failed_assertions = (
        [
            str(assertion)
            for assertion in required_assertions
            if not bool(nl_map.get(str(assertion), False))
        ]
        if check_nl
        else []
    )
    assertions_match = (len(failed_assertions) == 0) and not effective_nl_ungraded

    strip_needle = db_hash_algorithm not in (
        "tau_bench_consistent_hash",
        "tau2_dict_hash",
    )
    outputs_match, output_checks = (
        _check_expected_outputs(
            expected_outputs, outputs, strip_needle_commas=strip_needle
        )
        if check_comm
        else (True, {})
    )

    passed = (
        (db_match or not check_db)
        and (actions_match or not check_actions)
        and (env_assertions_match or not check_env)
        and (assertions_match or not check_nl)
        and (outputs_match or not check_comm)
        and not effective_nl_ungraded
    )
    if effective_nl_ungraded:
        reason = "natural-language assertions ungraded (no judge configured)"
    elif passed:
        reason = "db hash, actions, communication, and assertions matched"
    elif check_db and not db_match:
        if not agent_db_match and expected_hash is not None and final_hash is not None:
            reason = f"db hash mismatch ({final_hash[:12]} != {expected_hash[:12]})"
        else:
            reason = "user db hash mismatch"
    elif check_env and not env_assertions_match:
        reason = f"failed env assertions: {failed_env_assertions}"
    elif check_actions and not actions_match:
        reason = f"missing required actions: {missing_actions}"
    elif check_nl and not assertions_match:
        reason = f"failed assertions: {failed_assertions}"
    else:
        missing_out = [k for k, ok in output_checks.items() if not ok]
        reason = f"missing required communication outputs: {missing_out}"

    details: dict[str, Any] = {
        "reward_basis": list(explicit_basis) if explicit_basis is not None else None,
        "expected_db_hash": expected_hash,
        "final_db_hash": final_hash,
        "expected_user_db_hash": expected_user_db_hash,
        "final_user_db_hash": final_user_db_hash,
        "db_hash_algorithm": db_hash_algorithm or "canonical_json",
        "db_match": db_match,
        "agent_db_match": agent_db_match,
        "user_db_match": user_db_match,
        "actions_match": actions_match,
        "missing_actions": missing_actions,
        "env_assertions_match": env_assertions_match,
        "env_assertion_results": env_results_map,
        "failed_env_assertions": failed_env_assertions,
        "assertions_match": assertions_match,
        "failed_assertions": failed_assertions,
        "nl_assertions_ungraded": effective_nl_ungraded,
        "outputs_match": outputs_match,
        "output_checks": output_checks,
        "turns_used": turns_used,
        "max_turns": max_turns,
    }
    if effective_nl_ungraded:
        details["ungraded"] = True

    return GraderOutcome(
        passed=passed,
        reward=1.0 if passed else 0.0,
        grader_kind="tau2_dual_control",
        reason=reason,
        timed_out=False,
        details=details,
    )


def grade_terminal_bench_task(
    task: Mapping[str, Any],
    candidate_files: Mapping[str, str],
    *,
    timeout_seconds: float,
    simulated_duration_s: float | None = None,
    sandbox: str = "subprocess",
) -> GraderOutcome:
    """Grade a Terminal-Bench task via ``run_command_graded`` with strict timeout enforcement."""
    if not _is_number(timeout_seconds) or timeout_seconds <= 0:
        raise BenchError(f"timeout_seconds must be > 0, got {timeout_seconds!r}")

    if simulated_duration_s is not None and simulated_duration_s > timeout_seconds:
        return GraderOutcome(
            passed=False,
            reward=0.0,
            grader_kind="terminal_bench_container_tests",
            reason=(
                f"task timed out after {timeout_seconds:g}s "
                f"(required {simulated_duration_s:g}s)"
            ),
            timed_out=True,
            details={
                "timeout_seconds": timeout_seconds,
                "simulated_duration_s": simulated_duration_s,
                "sandbox": sandbox,
            },
        )

    verdict_obj = run_command_graded(
        task,
        {str(k): str(v) for k, v in candidate_files.items()},
        sandbox=sandbox,
        timeout_s=float(timeout_seconds),
    )
    raw = verdict_obj.get("raw") or {}
    result = verdict_obj.get("result") or {}

    if raw.get("timed_out"):
        return GraderOutcome(
            passed=False,
            reward=0.0,
            grader_kind="terminal_bench_container_tests",
            reason=str(
                result.get("explanation")
                or f"grader timed out after {timeout_seconds}s"
            ),
            timed_out=True,
            details={
                "timeout_seconds": timeout_seconds,
                "simulated_duration_s": simulated_duration_s,
                "sandbox": sandbox,
                "raw": dict(raw),
            },
        )

    if raw.get("infra_error"):
        return GraderOutcome(
            passed=False,
            reward=0.0,
            grader_kind="terminal_bench_container_tests",
            reason=(
                f"infra error: {result.get('explanation') or 'command grader could not run'}"
            ),
            timed_out=False,
            details={
                "timeout_seconds": timeout_seconds,
                "simulated_duration_s": simulated_duration_s,
                "sandbox": sandbox,
                "infra_error": True,
                "raw": dict(raw),
            },
        )

    scalar = result.get("scalar")
    passed = scalar is not None and float(scalar) >= 1.0
    return GraderOutcome(
        passed=passed,
        reward=1.0 if passed else 0.0,
        grader_kind="terminal_bench_container_tests",
        reason=str(
            result.get("explanation") or ("tests passed" if passed else "tests failed")
        ),
        timed_out=False,
        details={
            "timeout_seconds": timeout_seconds,
            "simulated_duration_s": simulated_duration_s,
            "sandbox": sandbox,
            "grader_exit": raw.get("grader_exit"),
            "pass_fail": dict(result.get("pass_fail") or {}),
        },
    )


# --- Revision-Keyed Pinned Reference Fixture Loader ----------------------------------


def load_reference_trajectories(
    spec: BenchmarkSpec,
    upstream_revision: str,
) -> tuple[tuple[ReferenceTaskTrajectory, ...], str]:
    """Load pinned reference trajectories for ``(spec.id, upstream_revision)`` and compute SHA-256."""
    fixture_revision = upstream_revision
    fixture_path = _FIXTURES_DIR / f"{spec.id}__{fixture_revision}.json"
    if fixture_path.is_file():
        try:
            raw_bytes = fixture_path.read_bytes()
            payload = json.loads(raw_bytes.decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise BenchError(
                f"could not load reference trajectory fixture {fixture_path.name}: {exc}"
            ) from exc
        if not isinstance(payload, Mapping):
            raise BenchError(
                f"reference trajectory fixture {fixture_path.name} must be a JSON object"
            )
        if payload.get("benchmark_id") != spec.id:
            raise BenchError(
                f"fixture {fixture_path.name} benchmark_id {payload.get('benchmark_id')!r} "
                f"does not match {spec.id!r}"
            )
        if payload.get("upstream_revision") != fixture_revision:
            raise BenchError(
                f"fixture {fixture_path.name} upstream_revision "
                f"{payload.get('upstream_revision')!r} does not match {fixture_revision!r}"
            )
        raw_rows = payload.get("trajectories")
        if not isinstance(raw_rows, list) or not raw_rows:
            raise BenchError(
                f"fixture {fixture_path.name} contains no pinned reference trajectories"
            )
        trajectories = tuple(ReferenceTaskTrajectory.from_dict(row) for row in raw_rows)
        fixture_digest = "sha256:" + hashlib.sha256(raw_bytes).hexdigest()
        return trajectories, fixture_digest

    if spec.reference_trajectories:
        canonical = _canonical_json(
            {
                "benchmark_id": spec.id,
                "upstream_revision": upstream_revision,
                "trajectories": [t.to_dict() for t in spec.reference_trajectories],
            }
        )
        return (
            spec.reference_trajectories,
            "sha256:" + hashlib.sha256(canonical).hexdigest(),
        )

    raise BenchError(
        f"no pinned reference trajectory fixture found for "
        f"({spec.id!r}, {upstream_revision!r})"
    )


# --- Public Benchmark Catalog & Registry ---------------------------------------------


def _tau2_nl_pinning() -> dict[str, Any]:
    return {
        "component": "nl_assertions",
        "judge_model_id": "gpt-4.1-2025-04-14",
        "judge_model_pin": "gpt-4.1-2025-04-14",
        "temperature": 0.0,
        "seed": 42,
        "judge_prompt_digest": TAU2_NL_JUDGE_PROMPT_DIGEST,
        "repeats": 4,
    }


def _default_catalog() -> dict[str, BenchmarkSpec]:
    retail_refs = (*(f"retail-{i}" for i in range(1, 20)), "retail-24")
    airline_refs = tuple(f"airline-{i}" for i in range(1, 21))
    tau2_refs = tuple(f"telecom-{i}" for i in range(1, 21))

    specs = (
        BenchmarkSpec(
            id="tau-bench-retail",
            name="τ-bench · Retail",
            family="tau-bench",
            domain="retail",
            modality="tool",
            agent_type="tool_agent",
            description=(
                "Multi-turn retail customer service benchmark graded by deterministic "
                "final database-state hash equality."
            ),
            upstream="github.com/sierra-research/tau-bench",
            upstream_url="https://github.com/sierra-research/tau-bench",
            license="MIT",
            default_revision="59a200c",
            latest_revision="59a200c",
            available_revisions=(
                BenchmarkRevision(
                    revision="59a200c",
                    label="59a200c (pinned default)",
                    release_prefix="tau-59a200c-retail",
                    released_at="2026-03-18",
                    pinned_archive_url=(
                        "https://codeload.github.com/sierra-research/tau-bench/tar.gz/"
                        "59a200c6d575d595120f1cb70fea53cef0632f6b"
                    ),
                    pinned_archive_sha256=(
                        "sha256:03ba20e51590dd5f117bcb8b209f02c90035a44a0d2456da21b20eed6cf2322c"
                    ),
                ),
                BenchmarkRevision(
                    revision="14bf0ef",
                    label="14bf0ef (legacy baseline)",
                    release_prefix="tau-1.0-retail",
                    released_at="2025-01-22",
                    pinned_archive_url=(
                        "https://codeload.github.com/sierra-research/tau-bench/tar.gz/"
                        "14bf0ef52e595922d597a38f32d3e8c0dce3a8f8"
                    ),
                    pinned_archive_sha256=(
                        "sha256:6b71569343006e70c90246df8650d4ba5c1712bc0c674976891c368fd0f75bbb"
                    ),
                ),
            ),
            grader_kind="tau_bench_db_hash",
            grader_label="τ-bench DB-hash grader",
            metric_name="pass^k",
            default_repeats=4,
            upstream_total_tasks=115,
            default_splits=BenchmarkSplits(train=500, test=115),
            access_status="available",
            access_label="Public · MIT",
            access_note=None,
            default_runtime_config={"max_turns": 30, "timeout_seconds": 120},
            upstream_runtime_config={"max_turns": 30, "timeout_seconds": 120},
            known_failure_task="retail-17",
            reference_tasks=retail_refs,
            subset_presets=(
                SubsetPreset(
                    id="retail-40",
                    label="40-task quick subset",
                    size=40,
                    splits=BenchmarkSplits(train=30, test=10),
                ),
            ),
            determinism="deterministic",
            deterministic_checks=(
                "database_state_hash",
                "communication_outputs",
                "turn_limit",
            ),
            llm_judged_checks=(),
            determinism_note=_DETERMINISTIC_NOTE,
            pinned_checkout_revisions=(
                BenchmarkRevision(
                    revision="59a200c",
                    label="59a200c (pinned upstream checkout)",
                    release_prefix="tau-59a200c-retail",
                    released_at="2026-03-18",
                    pinned_archive_url=(
                        "https://codeload.github.com/sierra-research/tau-bench/tar.gz/"
                        "59a200c6d575d595120f1cb70fea53cef0632f6b"
                    ),
                    pinned_archive_sha256=(
                        "sha256:03ba20e51590dd5f117bcb8b209f02c90035a44a0d2456da21b20eed6cf2322c"
                    ),
                ),
            ),
            category="customer_service",
            runner_kind="stateful_tool_world",
            world_runtime="tau_bench_world",
        ),
        BenchmarkSpec(
            id="tau-bench-airline",
            name="τ-bench · Airline",
            family="tau-bench",
            domain="airline",
            modality="tool",
            agent_type="tool_agent",
            description=(
                "Multi-turn airline reservation & policy compliance benchmark "
                "(held-out test-only evaluation suite)."
            ),
            upstream="github.com/sierra-research/tau-bench",
            upstream_url="https://github.com/sierra-research/tau-bench",
            license="MIT",
            default_revision="59a200c",
            latest_revision="59a200c",
            available_revisions=(
                BenchmarkRevision(
                    revision="59a200c",
                    label="59a200c (pinned default)",
                    release_prefix="tau-59a200c-airline",
                    released_at="2026-03-18",
                    pinned_archive_url=(
                        "https://codeload.github.com/sierra-research/tau-bench/tar.gz/"
                        "59a200c6d575d595120f1cb70fea53cef0632f6b"
                    ),
                    pinned_archive_sha256=(
                        "sha256:03ba20e51590dd5f117bcb8b209f02c90035a44a0d2456da21b20eed6cf2322c"
                    ),
                ),
                BenchmarkRevision(
                    revision="14bf0ef",
                    label="14bf0ef (legacy baseline)",
                    release_prefix="tau-1.0-airline",
                    released_at="2025-01-22",
                    pinned_archive_url=(
                        "https://codeload.github.com/sierra-research/tau-bench/tar.gz/"
                        "14bf0ef52e595922d597a38f32d3e8c0dce3a8f8"
                    ),
                    pinned_archive_sha256=(
                        "sha256:6b71569343006e70c90246df8650d4ba5c1712bc0c674976891c368fd0f75bbb"
                    ),
                ),
            ),
            grader_kind="tau_bench_db_hash",
            grader_label="τ-bench DB-hash grader",
            metric_name="pass^k",
            default_repeats=4,
            upstream_total_tasks=50,
            default_splits=BenchmarkSplits(train=0, test=50),
            access_status="available",
            access_label="Public · MIT · Test-only",
            access_note=TEST_ONLY_RL_MESSAGE,
            default_runtime_config={"max_turns": 30, "timeout_seconds": 120},
            upstream_runtime_config={"max_turns": 30, "timeout_seconds": 120},
            known_failure_task="airline-9",
            reference_tasks=airline_refs,
            subset_presets=(
                SubsetPreset(
                    id="airline-20",
                    label="20-task quick subset",
                    size=20,
                    splits=BenchmarkSplits(train=0, test=20),
                ),
            ),
            determinism="deterministic",
            deterministic_checks=(
                "database_state_hash",
                "communication_outputs",
                "turn_limit",
            ),
            llm_judged_checks=(),
            determinism_note=_DETERMINISTIC_NOTE,
            pinned_checkout_revisions=(
                BenchmarkRevision(
                    revision="59a200c",
                    label="59a200c (pinned upstream checkout)",
                    release_prefix="tau-59a200c-airline",
                    released_at="2026-03-18",
                    pinned_archive_url=(
                        "https://codeload.github.com/sierra-research/tau-bench/tar.gz/"
                        "59a200c6d575d595120f1cb70fea53cef0632f6b"
                    ),
                    pinned_archive_sha256=(
                        "sha256:03ba20e51590dd5f117bcb8b209f02c90035a44a0d2456da21b20eed6cf2322c"
                    ),
                ),
            ),
            category="customer_service",
            runner_kind="stateful_tool_world",
            world_runtime="tau_bench_world",
        ),
        BenchmarkSpec(
            id="tau2-bench",
            name="τ²-bench",
            family="tau2-bench",
            domain="telecom",
            modality="tool",
            agent_type="dual_control_agent",
            description=(
                "Dual-control conversational benchmark verifying final DB state, "
                "required tool actions, and pinned natural-language assertions."
            ),
            upstream="github.com/sierra-research/tau2-bench",
            upstream_url="https://github.com/sierra-research/tau2-bench",
            license="MIT",
            default_revision="c339866",
            latest_revision="c339866",
            available_revisions=(
                BenchmarkRevision(
                    revision="c339866",
                    label="c339866 (pinned default)",
                    release_prefix="tau2-c339866",
                    released_at="2026-08-14",
                    pinned_archive_url=(
                        "https://codeload.github.com/sierra-research/tau2-bench/tar.gz/"
                        "c3398666e6559e3a063da3fc04b5acf7f941464e"
                    ),
                    pinned_archive_sha256=(
                        "sha256:296188fd48a0521d1bca704f5e666dbbb318a6aba99301d34e852daa6b7e2fba"
                    ),
                ),
                BenchmarkRevision(
                    revision="v0.2.0",
                    label="v0.2.0 (legacy baseline)",
                    release_prefix="tau2-v0-2-0",
                    released_at="2025-10-06",
                    pinned_archive_url=(
                        "https://codeload.github.com/sierra-research/tau2-bench/tar.gz/"
                        "f8de30c298689cbe0117d76a378e7315a17e5bd8"
                    ),
                    pinned_archive_sha256=(
                        "sha256:5c9b62ce7a87534c7a88cdbe7c8e3a7e01d6174fa24d2b8987e0378c65ae228f"
                    ),
                ),
            ),
            grader_kind="tau2_dual_control",
            grader_label="τ²-bench dual-control grader",
            metric_name="pass^k",
            default_repeats=4,
            upstream_total_tasks=114,
            default_splits=BenchmarkSplits(train=0, test=114),
            access_status="needs_access",
            access_label="Coming soon · Dual-control user simulator",
            access_note=(
                "Hosted τ²-bench runs require a dual-control user-simulator driver "
                f"(Phase B). {TEST_ONLY_RL_MESSAGE} {_TAU2_DETERMINISM_NOTE}"
            ),
            default_runtime_config={"max_turns": 30, "timeout_seconds": 180},
            upstream_runtime_config={"max_turns": 30, "timeout_seconds": 180},
            known_failure_task="telecom-19",
            reference_tasks=tau2_refs,
            subset_presets=(
                SubsetPreset(
                    id="tau2-25",
                    label="25-task quick subset",
                    size=25,
                    splits=BenchmarkSplits(train=0, test=25),
                ),
            ),
            determinism="pinned_nondeterministic",
            deterministic_checks=(
                "database_state_hash",
                "required_tool_actions",
                "communication_assertions",
            ),
            llm_judged_checks=("natural_language_assertions",),
            determinism_note=_TAU2_DETERMINISM_NOTE,
            non_deterministic_pinning={
                "component": "nl_assertions",
                "judge_model_id": "gpt-4.1-2025-04-14",
                "judge_model_pin": "gpt-4.1-2025-04-14",
                "temperature": 0.0,
                "seed": 42,
                "judge_prompt_digest": TAU2_NL_JUDGE_PROMPT_DIGEST,
                "repeats": 4,
            },
            pinned_checkout_revisions=(
                BenchmarkRevision(
                    revision="c339866",
                    label="c339866 (pinned upstream checkout)",
                    release_prefix="tau2-c339866",
                    released_at="2026-08-14",
                    pinned_archive_url=(
                        "https://codeload.github.com/sierra-research/tau2-bench/tar.gz/"
                        "c3398666e6559e3a063da3fc04b5acf7f941464e"
                    ),
                    pinned_archive_sha256=(
                        "sha256:296188fd48a0521d1bca704f5e666dbbb318a6aba99301d34e852daa6b7e2fba"
                    ),
                ),
            ),
            category="customer_service",
            runner_kind="stateful_tool_world",
            world_runtime="tau2_bench_world",
        ),
        BenchmarkSpec(
            id="terminal-bench",
            name="Terminal-Bench",
            family="terminal-bench",
            domain="terminal",
            modality="coding",
            agent_type="coding_agent",
            description=(
                "Containerized command-line & systems engineering benchmark scored "
                "by held-out task verification tests."
            ),
            upstream="github.com/laude-institute/terminal-bench",
            upstream_url="https://github.com/laude-institute/terminal-bench",
            license="Apache-2.0",
            default_revision="d28711d",
            latest_revision="d28711d",
            available_revisions=(
                BenchmarkRevision(
                    revision="d28711d",
                    label="d28711d (pinned commit)",
                    release_prefix="tbench-d28711d",
                    released_at="2026-07-11",
                ),
            ),
            grader_kind="terminal_bench_container_tests",
            grader_label="Terminal-Bench container test grader",
            metric_name="pass@1",
            default_repeats=1,
            upstream_total_tasks=80,
            default_splits=BenchmarkSplits(train=0, test=80),
            access_status="needs_access",
            access_label="Phase B · Coming soon",
            access_note=(
                "Terminal-Bench per-task container execution ships in Phase B. "
                f"{TEST_ONLY_RL_MESSAGE}"
            ),
            default_runtime_config={"timeout_seconds": 180, "sandbox": "subprocess"},
            upstream_runtime_config={"timeout_seconds": 360, "sandbox": "subprocess"},
            known_failure_task="build-tcc",
            reference_tasks=_TERMINAL_BENCH_REFERENCE_IDS,
            subset_presets=(
                SubsetPreset(
                    id="terminal-20",
                    label="20-task quick subset",
                    size=20,
                    splits=BenchmarkSplits(train=0, test=20),
                ),
            ),
            determinism="deterministic",
            deterministic_checks=("container_test_suite", "timeout_enforcement"),
            llm_judged_checks=(),
            determinism_note=_DETERMINISTIC_NOTE,
            category="terminal_cli",
            runner_kind="legacy_fixture",
            world_runtime=None,
        ),
        # --- τ²-bench Additional Domains (Runner 1: stateful_tool_world) ---
        BenchmarkSpec(
            id="tau2-bench-retail",
            name="τ²-bench · Retail",
            family="tau2-bench",
            domain="retail",
            modality="tool",
            agent_type="dual_control_agent",
            description=(
                "τ²-bench Retail customer-service benchmark with official upstream "
                "train/test splits, DB-state hashing, action matching, and pinned NL assertions."
            ),
            upstream="github.com/sierra-research/tau2-bench",
            upstream_url="https://github.com/sierra-research/tau2-bench",
            license="MIT",
            default_revision="c339866",
            latest_revision="c339866",
            available_revisions=(
                BenchmarkRevision(
                    revision="c339866",
                    label="c339866 (pinned default)",
                    release_prefix="tau2-c339866-retail",
                    released_at="2025-08-17",
                ),
            ),
            grader_kind="tau2_dual_control",
            grader_label="τ²-bench dual-control grader",
            metric_name="pass^k",
            default_repeats=4,
            upstream_total_tasks=114,
            default_splits=BenchmarkSplits(train=74, test=40),
            access_status="available",
            access_label="Public · MIT",
            access_note=f"{RL_TRAIN_SPLIT_MESSAGE} {_TAU2_DETERMINISM_NOTE}",
            default_runtime_config={"max_turns": 30, "timeout_seconds": 180},
            upstream_runtime_config={"max_turns": 30, "timeout_seconds": 180},
            known_failure_task="tau2-retail-kf",
            reference_tasks=(
                "tau2-retail-1",
                "tau2-retail-2",
                "tau2-retail-3",
                "tau2-retail-4",
                "tau2-retail-kf",
            ),
            subset_presets=(
                SubsetPreset(
                    id="tau2-retail-25",
                    label="25-task quick subset",
                    size=25,
                    splits=BenchmarkSplits(train=15, test=10),
                ),
            ),
            determinism="pinned_nondeterministic",
            deterministic_checks=(
                "database_state_hash",
                "required_tool_actions",
                "communication_assertions",
            ),
            llm_judged_checks=("natural_language_assertions",),
            determinism_note=_TAU2_DETERMINISM_NOTE,
            non_deterministic_pinning=_tau2_nl_pinning(),
            pinned_checkout_revisions=(
                BenchmarkRevision(
                    revision="c339866",
                    label="c339866 (pinned upstream checkout)",
                    release_prefix="tau2-c339866-retail",
                    released_at="2025-08-17",
                ),
            ),
            category="customer_service",
            runner_kind="stateful_tool_world",
            world_runtime="tau2_bench_world",
        ),
        BenchmarkSpec(
            id="tau2-bench-airline",
            name="τ²-bench · Airline",
            family="tau2-bench",
            domain="airline",
            modality="tool",
            agent_type="dual_control_agent",
            description=(
                "τ²-bench Airline reservation benchmark with official upstream "
                "train/test splits, DB-state hashing, action matching, and pinned NL assertions."
            ),
            upstream="github.com/sierra-research/tau2-bench",
            upstream_url="https://github.com/sierra-research/tau2-bench",
            license="MIT",
            default_revision="c339866",
            latest_revision="c339866",
            available_revisions=(
                BenchmarkRevision(
                    revision="c339866",
                    label="c339866 (pinned default)",
                    release_prefix="tau2-c339866-airline",
                    released_at="2025-08-17",
                ),
            ),
            grader_kind="tau2_dual_control",
            grader_label="τ²-bench dual-control grader",
            metric_name="pass^k",
            default_repeats=4,
            upstream_total_tasks=50,
            default_splits=BenchmarkSplits(train=30, test=20),
            access_status="available",
            access_label="Public · MIT",
            access_note=f"{RL_TRAIN_SPLIT_MESSAGE} {_TAU2_DETERMINISM_NOTE}",
            default_runtime_config={"max_turns": 30, "timeout_seconds": 180},
            upstream_runtime_config={"max_turns": 30, "timeout_seconds": 180},
            known_failure_task="tau2-airline-kf",
            reference_tasks=(
                "tau2-airline-1",
                "tau2-airline-2",
                "tau2-airline-3",
                "tau2-airline-4",
                "tau2-airline-kf",
            ),
            subset_presets=(
                SubsetPreset(
                    id="tau2-airline-20",
                    label="20-task quick subset",
                    size=20,
                    splits=BenchmarkSplits(train=10, test=10),
                ),
            ),
            determinism="pinned_nondeterministic",
            deterministic_checks=(
                "database_state_hash",
                "required_tool_actions",
                "communication_assertions",
            ),
            llm_judged_checks=("natural_language_assertions",),
            determinism_note=_TAU2_DETERMINISM_NOTE,
            non_deterministic_pinning=_tau2_nl_pinning(),
            pinned_checkout_revisions=(
                BenchmarkRevision(
                    revision="c339866",
                    label="c339866 (pinned upstream checkout)",
                    release_prefix="tau2-c339866-airline",
                    released_at="2025-08-17",
                ),
            ),
            category="customer_service",
            runner_kind="stateful_tool_world",
            world_runtime="tau2_bench_world",
        ),
        BenchmarkSpec(
            id="tau2-bench-banking-knowledge",
            name="τ²-bench · Banking Knowledge",
            family="tau2-bench",
            domain="banking_knowledge",
            modality="tool",
            agent_type="dual_control_agent",
            description=(
                "τ²-bench Banking Knowledge retrieval & tool-use benchmark running "
                "deterministic grep_only knowledge lookup with DB and action verification."
            ),
            upstream="github.com/sierra-research/tau2-bench",
            upstream_url="https://github.com/sierra-research/tau2-bench",
            license="MIT",
            default_revision="c339866",
            latest_revision="c339866",
            available_revisions=(
                BenchmarkRevision(
                    revision="c339866",
                    label="c339866 (pinned default)",
                    release_prefix="tau2-c339866-banking-knowledge",
                    released_at="2025-08-17",
                ),
            ),
            grader_kind="tau2_dual_control",
            grader_label="τ²-bench dual-control grader",
            metric_name="pass^k",
            default_repeats=4,
            upstream_total_tasks=97,
            default_splits=BenchmarkSplits(train=0, test=97),
            access_status="available",
            access_label="Public · MIT · Test-only",
            access_note=TEST_ONLY_RL_MESSAGE,
            default_runtime_config={"max_turns": 30, "timeout_seconds": 180},
            upstream_runtime_config={"max_turns": 30, "timeout_seconds": 180},
            known_failure_task="tau2-banking-kf",
            reference_tasks=(
                "tau2-banking-1",
                "tau2-banking-2",
                "tau2-banking-3",
                "tau2-banking-4",
                "tau2-banking-kf",
            ),
            subset_presets=(
                SubsetPreset(
                    id="tau2-banking-20",
                    label="20-task quick subset",
                    size=20,
                    splits=BenchmarkSplits(train=0, test=20),
                ),
            ),
            determinism="deterministic",
            deterministic_checks=(
                "database_state_hash",
                "required_tool_actions",
                "communication_assertions",
            ),
            llm_judged_checks=(),
            determinism_note=_DETERMINISTIC_NOTE,
            pinned_checkout_revisions=(
                BenchmarkRevision(
                    revision="c339866",
                    label="c339866 (pinned upstream checkout)",
                    release_prefix="tau2-c339866-banking-knowledge",
                    released_at="2025-08-17",
                ),
            ),
            category="customer_service",
            runner_kind="stateful_tool_world",
            world_runtime="tau2_bench_world",
        ),
        # --- Runner 2: Function Calling (BFCL v3 & ToolBench) ---
        BenchmarkSpec(
            id="bfcl-v3-simple",
            name="BFCL v3 · Simple",
            family="bfcl-v3",
            domain="simple",
            modality="tool",
            agent_type="tool_agent",
            description=(
                "Berkeley Function Calling Leaderboard v3 single-function invocation "
                "benchmark graded by deterministic Python AST structural matching."
            ),
            upstream="github.com/ShishirPatil/gorilla",
            upstream_url="https://github.com/ShishirPatil/gorilla",
            license="Apache-2.0",
            default_revision="bfcl-v3.0",
            latest_revision="bfcl-v3.0",
            available_revisions=(
                BenchmarkRevision(
                    revision="bfcl-v3.0",
                    label="bfcl-v3.0 (pinned default)",
                    release_prefix="bfcl-v3-simple",
                    released_at="2025-03-01",
                ),
            ),
            grader_kind="bfcl_ast",
            grader_label="BFCL AST grader",
            metric_name="pass@1",
            default_repeats=1,
            upstream_total_tasks=400,
            default_splits=BenchmarkSplits(train=0, test=400),
            access_status="available",
            access_label="Public · Apache-2.0 · Test-only",
            access_note=TEST_ONLY_RL_MESSAGE,
            default_runtime_config={"max_turns": 4, "timeout_seconds": 60},
            upstream_runtime_config={"max_turns": 4, "timeout_seconds": 60},
            known_failure_task="bfcl-simple-kf",
            reference_tasks=(
                "bfcl-simple-1",
                "bfcl-simple-2",
                "bfcl-simple-3",
                "bfcl-simple-4",
                "bfcl-simple-kf",
            ),
            subset_presets=(
                SubsetPreset(
                    id="bfcl-simple-50",
                    label="50-task quick subset",
                    size=50,
                    splits=BenchmarkSplits(train=0, test=50),
                ),
            ),
            determinism="deterministic",
            deterministic_checks=("ast_function_name", "ast_argument_equivalence"),
            llm_judged_checks=(),
            determinism_note=_DETERMINISTIC_NOTE,
            category="function_calling",
            runner_kind="function_calling",
            world_runtime="function_calling_world",
        ),
        BenchmarkSpec(
            id="bfcl-v3-multiple",
            name="BFCL v3 · Multiple",
            family="bfcl-v3",
            domain="multiple",
            modality="tool",
            agent_type="tool_agent",
            description=(
                "Berkeley Function Calling Leaderboard v3 multi-candidate function "
                "selection benchmark graded by deterministic Python AST matching."
            ),
            upstream="github.com/ShishirPatil/gorilla",
            upstream_url="https://github.com/ShishirPatil/gorilla",
            license="Apache-2.0",
            default_revision="bfcl-v3.0",
            latest_revision="bfcl-v3.0",
            available_revisions=(
                BenchmarkRevision(
                    revision="bfcl-v3.0",
                    label="bfcl-v3.0 (pinned default)",
                    release_prefix="bfcl-v3-multiple",
                    released_at="2025-03-01",
                ),
            ),
            grader_kind="bfcl_ast",
            grader_label="BFCL AST grader",
            metric_name="pass@1",
            default_repeats=1,
            upstream_total_tasks=200,
            default_splits=BenchmarkSplits(train=0, test=200),
            access_status="available",
            access_label="Public · Apache-2.0 · Test-only",
            access_note=TEST_ONLY_RL_MESSAGE,
            default_runtime_config={"max_turns": 4, "timeout_seconds": 60},
            upstream_runtime_config={"max_turns": 4, "timeout_seconds": 60},
            known_failure_task="bfcl-multiple-kf",
            reference_tasks=(
                "bfcl-multiple-1",
                "bfcl-multiple-2",
                "bfcl-multiple-3",
                "bfcl-multiple-4",
                "bfcl-multiple-kf",
            ),
            subset_presets=(
                SubsetPreset(
                    id="bfcl-multiple-50",
                    label="50-task quick subset",
                    size=50,
                    splits=BenchmarkSplits(train=0, test=50),
                ),
            ),
            determinism="deterministic",
            deterministic_checks=("ast_function_name", "ast_argument_equivalence"),
            llm_judged_checks=(),
            determinism_note=_DETERMINISTIC_NOTE,
            category="function_calling",
            runner_kind="function_calling",
            world_runtime="function_calling_world",
        ),
        BenchmarkSpec(
            id="bfcl-v3-parallel",
            name="BFCL v3 · Parallel",
            family="bfcl-v3",
            domain="parallel",
            modality="tool",
            agent_type="tool_agent",
            description=(
                "Berkeley Function Calling Leaderboard v3 parallel batch tool-call "
                "benchmark graded by unordered bipartite AST call matching."
            ),
            upstream="github.com/ShishirPatil/gorilla",
            upstream_url="https://github.com/ShishirPatil/gorilla",
            license="Apache-2.0",
            default_revision="bfcl-v3.0",
            latest_revision="bfcl-v3.0",
            available_revisions=(
                BenchmarkRevision(
                    revision="bfcl-v3.0",
                    label="bfcl-v3.0 (pinned default)",
                    release_prefix="bfcl-v3-parallel",
                    released_at="2025-03-01",
                ),
            ),
            grader_kind="bfcl_ast",
            grader_label="BFCL AST grader",
            metric_name="pass@1",
            default_repeats=1,
            upstream_total_tasks=400,
            default_splits=BenchmarkSplits(train=0, test=400),
            access_status="available",
            access_label="Public · Apache-2.0 · Test-only",
            access_note=TEST_ONLY_RL_MESSAGE,
            default_runtime_config={"max_turns": 8, "timeout_seconds": 60},
            upstream_runtime_config={"max_turns": 8, "timeout_seconds": 60},
            known_failure_task="bfcl-parallel-kf",
            reference_tasks=(
                "bfcl-parallel-1",
                "bfcl-parallel-2",
                "bfcl-parallel-3",
                "bfcl-parallel-4",
                "bfcl-parallel-kf",
            ),
            subset_presets=(
                SubsetPreset(
                    id="bfcl-parallel-50",
                    label="50-task quick subset",
                    size=50,
                    splits=BenchmarkSplits(train=0, test=50),
                ),
            ),
            determinism="deterministic",
            deterministic_checks=("ast_bipartite_multiset_match",),
            llm_judged_checks=(),
            determinism_note=_DETERMINISTIC_NOTE,
            category="function_calling",
            runner_kind="function_calling",
            world_runtime="function_calling_world",
        ),
        BenchmarkSpec(
            id="bfcl-v3-multi-turn",
            name="BFCL v3 · Multi-Turn",
            family="bfcl-v3",
            domain="multi_turn",
            modality="tool",
            agent_type="tool_agent",
            description=(
                "Berkeley Function Calling Leaderboard v3 stateful multi-turn virtual "
                "filesystem & ticket API benchmark graded by deterministic final-state diff."
            ),
            upstream="github.com/ShishirPatil/gorilla",
            upstream_url="https://github.com/ShishirPatil/gorilla",
            license="Apache-2.0",
            default_revision="bfcl-v3.0",
            latest_revision="bfcl-v3.0",
            available_revisions=(
                BenchmarkRevision(
                    revision="bfcl-v3.0",
                    label="bfcl-v3.0 (pinned default)",
                    release_prefix="bfcl-v3-multi-turn",
                    released_at="2025-03-01",
                ),
            ),
            grader_kind="bfcl_multi_turn_state",
            grader_label="BFCL multi-turn state grader",
            metric_name="pass@1",
            default_repeats=1,
            upstream_total_tasks=200,
            default_splits=BenchmarkSplits(train=0, test=200),
            access_status="available",
            access_label="Public · Apache-2.0 · Test-only",
            access_note=TEST_ONLY_RL_MESSAGE,
            default_runtime_config={"max_turns": 20, "timeout_seconds": 120},
            upstream_runtime_config={"max_turns": 20, "timeout_seconds": 120},
            known_failure_task="bfcl-mt-kf",
            reference_tasks=(
                "bfcl-mt-1",
                "bfcl-mt-2",
                "bfcl-mt-3",
                "bfcl-mt-4",
                "bfcl-mt-kf",
            ),
            subset_presets=(
                SubsetPreset(
                    id="bfcl-mt-40",
                    label="40-task quick subset",
                    size=40,
                    splits=BenchmarkSplits(train=0, test=40),
                ),
            ),
            determinism="deterministic",
            deterministic_checks=("virtual_workspace_state_diff", "turn_limit"),
            llm_judged_checks=(),
            determinism_note=_DETERMINISTIC_NOTE,
            category="function_calling",
            runner_kind="function_calling",
            world_runtime="function_calling_world",
        ),
        BenchmarkSpec(
            id="toolbench-g1-g3",
            name="ToolBench · G1–G3",
            family="toolbench",
            domain="toolbench",
            modality="tool",
            agent_type="tool_agent",
            description=(
                "Multi-step REST API composition benchmark across G1–G3 tool categories "
                "graded by deterministic execution state and required API calls."
            ),
            upstream="github.com/OpenBMB/ToolBench",
            upstream_url="https://github.com/OpenBMB/ToolBench",
            license="Apache-2.0",
            default_revision="v1.0.0",
            latest_revision="v1.0.0",
            available_revisions=(
                BenchmarkRevision(
                    revision="v1.0.0",
                    label="v1.0.0 (pinned default)",
                    release_prefix="toolbench-g1-g3",
                    released_at="2025-01-15",
                ),
            ),
            grader_kind="toolbench_exec",
            grader_label="ToolBench API execution grader",
            metric_name="pass@1",
            default_repeats=1,
            upstream_total_tasks=180,
            default_splits=BenchmarkSplits(train=120, test=60),
            access_status="available",
            access_label="Public · Apache-2.0",
            access_note=RL_TRAIN_SPLIT_MESSAGE,
            default_runtime_config={"max_turns": 15, "timeout_seconds": 120},
            upstream_runtime_config={"max_turns": 15, "timeout_seconds": 120},
            known_failure_task="toolbench-kf",
            reference_tasks=(
                "toolbench-1",
                "toolbench-2",
                "toolbench-3",
                "toolbench-4",
                "toolbench-kf",
            ),
            subset_presets=(
                SubsetPreset(
                    id="toolbench-30",
                    label="30-task quick subset",
                    size=30,
                    splits=BenchmarkSplits(train=15, test=15),
                ),
            ),
            determinism="deterministic",
            deterministic_checks=("api_call_execution", "state_and_output_checks"),
            llm_judged_checks=(),
            determinism_note=_DETERMINISTIC_NOTE,
            category="function_calling",
            runner_kind="function_calling",
            world_runtime="function_calling_world",
        ),
        # --- Runner 3: Verifiable Reasoning & Code ---
        BenchmarkSpec(
            id="reasoning-core-symbolic",
            name="Reasoning Core · Symbolic",
            family="reasoning-core",
            domain="symbolic_reasoning",
            modality="text",
            agent_type="reasoning_agent",
            description=(
                "Programmatically verified symbolic reasoning benchmark covering "
                "propositional SAT/entailment, STRIPS planning, CFG derivations, "
                "shortest graph paths, and modular arithmetic."
            ),
            upstream="github.com/sileod/reasoning-core",
            upstream_url="https://github.com/sileod/reasoning-core",
            license="MIT",
            default_revision="v1.0.0",
            latest_revision="v1.0.0",
            available_revisions=(
                BenchmarkRevision(
                    revision="v1.0.0",
                    label="v1.0.0 (pinned default)",
                    release_prefix="reasoning-core-symbolic",
                    released_at="2025-02-01",
                ),
            ),
            grader_kind="symbolic_verifier",
            grader_label="Symbolic verifier",
            metric_name="pass@1",
            default_repeats=1,
            upstream_total_tasks=200,
            default_splits=BenchmarkSplits(train=100, test=100),
            access_status="available",
            access_label="Public · MIT",
            access_note=RL_TRAIN_SPLIT_MESSAGE,
            default_runtime_config={"max_turns": 4, "timeout_seconds": 60},
            upstream_runtime_config={"max_turns": 4, "timeout_seconds": 60},
            known_failure_task="rc-symbolic-kf",
            reference_tasks=(
                "rc-prop-1",
                "rc-strips-1",
                "rc-cfg-1",
                "rc-graph-1",
                "rc-symbolic-kf",
            ),
            subset_presets=(
                SubsetPreset(
                    id="rc-symbolic-40",
                    label="40-task quick subset",
                    size=40,
                    splits=BenchmarkSplits(train=20, test=20),
                ),
            ),
            determinism="deterministic",
            deterministic_checks=("programmatic_symbolic_verifier",),
            llm_judged_checks=(),
            determinism_note=_DETERMINISTIC_NOTE,
            category="reasoning_math",
            runner_kind="verifiable_reasoning",
            world_runtime="verifiable_reasoning_world",
        ),
        BenchmarkSpec(
            id="gsm8k",
            name="GSM8K",
            family="gsm8k",
            domain="grade_school_math",
            modality="text",
            agent_type="reasoning_agent",
            description=(
                "Grade-school multi-step math word problems verified by canonical "
                "exact rational numeric equivalence."
            ),
            upstream="github.com/openai/grade-school-math",
            upstream_url="https://github.com/openai/grade-school-math",
            license="MIT",
            default_revision="v1.0.0",
            latest_revision="v1.0.0",
            available_revisions=(
                BenchmarkRevision(
                    revision="v1.0.0",
                    label="v1.0.0 (pinned default)",
                    release_prefix="gsm8k-v1",
                    released_at="2024-06-01",
                ),
            ),
            grader_kind="numeric_exact",
            grader_label="Canonical numeric verifier",
            metric_name="pass@1",
            default_repeats=1,
            upstream_total_tasks=1319,
            default_splits=BenchmarkSplits(train=7473, test=1319),
            access_status="available",
            access_label="Public · MIT",
            access_note=RL_TRAIN_SPLIT_MESSAGE,
            default_runtime_config={"max_turns": 4, "timeout_seconds": 60},
            upstream_runtime_config={"max_turns": 4, "timeout_seconds": 60},
            known_failure_task="gsm8k-kf",
            reference_tasks=(
                "gsm8k-1",
                "gsm8k-2",
                "gsm8k-3",
                "gsm8k-4",
                "gsm8k-kf",
            ),
            subset_presets=(
                SubsetPreset(
                    id="gsm8k-100",
                    label="100-task quick subset",
                    size=100,
                    splits=BenchmarkSplits(train=50, test=50),
                ),
            ),
            determinism="deterministic",
            deterministic_checks=("canonical_numeric_equivalence",),
            llm_judged_checks=(),
            determinism_note=_DETERMINISTIC_NOTE,
            category="reasoning_math",
            runner_kind="verifiable_reasoning",
            world_runtime="verifiable_reasoning_world",
        ),
        BenchmarkSpec(
            id="math-500",
            name="MATH-500",
            family="math-500",
            domain="competition_math",
            modality="text",
            agent_type="reasoning_agent",
            description=(
                "Competition mathematics benchmark graded by LaTeX boxed-answer "
                "extraction and symbolic algebraic equivalence."
            ),
            upstream="github.com/hendrycks/math",
            upstream_url="https://github.com/hendrycks/math",
            license="MIT",
            default_revision="v1.0.0",
            latest_revision="v1.0.0",
            available_revisions=(
                BenchmarkRevision(
                    revision="v1.0.0",
                    label="v1.0.0 (pinned default)",
                    release_prefix="math-500-v1",
                    released_at="2024-09-01",
                ),
            ),
            grader_kind="math_symbolic",
            grader_label="Symbolic math verifier",
            metric_name="pass@1",
            default_repeats=1,
            upstream_total_tasks=500,
            default_splits=BenchmarkSplits(train=0, test=500),
            access_status="available",
            access_label="Public · MIT · Test-only",
            access_note=TEST_ONLY_RL_MESSAGE,
            default_runtime_config={"max_turns": 4, "timeout_seconds": 60},
            upstream_runtime_config={"max_turns": 4, "timeout_seconds": 60},
            known_failure_task="math500-kf",
            reference_tasks=(
                "math500-1",
                "math500-2",
                "math500-3",
                "math500-4",
                "math500-kf",
            ),
            subset_presets=(
                SubsetPreset(
                    id="math500-50",
                    label="50-task quick subset",
                    size=50,
                    splits=BenchmarkSplits(train=0, test=50),
                ),
            ),
            determinism="deterministic",
            deterministic_checks=("latex_symbolic_equivalence",),
            llm_judged_checks=(),
            determinism_note=_DETERMINISTIC_NOTE,
            category="reasoning_math",
            runner_kind="verifiable_reasoning",
            world_runtime="verifiable_reasoning_world",
        ),
        BenchmarkSpec(
            id="humaneval-plus",
            name="HumanEval+",
            family="evalplus",
            domain="code_generation",
            modality="coding",
            agent_type="coding_agent",
            description=(
                "EvalPlus HumanEval+ Python code synthesis benchmark verified in an "
                "isolated subprocess sandbox against held-out edge-case tests."
            ),
            upstream="github.com/evalplus/evalplus",
            upstream_url="https://github.com/evalplus/evalplus",
            license="Apache-2.0",
            default_revision="v0.1.10",
            latest_revision="v0.1.10",
            available_revisions=(
                BenchmarkRevision(
                    revision="v0.1.10",
                    label="v0.1.10 (pinned default)",
                    release_prefix="humaneval-plus-v0-1-10",
                    released_at="2025-01-10",
                ),
            ),
            grader_kind="code_sandbox_tests",
            grader_label="Isolated code test harness",
            metric_name="pass@1",
            default_repeats=1,
            upstream_total_tasks=164,
            default_splits=BenchmarkSplits(train=0, test=164),
            access_status="available",
            access_label="Public · Apache-2.0 · Test-only",
            access_note=TEST_ONLY_RL_MESSAGE,
            default_runtime_config={"max_turns": 8, "timeout_seconds": 60},
            upstream_runtime_config={"max_turns": 8, "timeout_seconds": 60},
            known_failure_task="humaneval-kf",
            reference_tasks=(
                "humaneval-1",
                "humaneval-2",
                "humaneval-3",
                "humaneval-4",
                "humaneval-kf",
            ),
            subset_presets=(
                SubsetPreset(
                    id="humaneval-40",
                    label="40-task quick subset",
                    size=40,
                    splits=BenchmarkSplits(train=0, test=40),
                ),
            ),
            determinism="deterministic",
            deterministic_checks=("isolated_python_unit_tests", "timeout_enforcement"),
            llm_judged_checks=(),
            determinism_note=_DETERMINISTIC_NOTE,
            category="coding_swe",
            runner_kind="verifiable_reasoning",
            world_runtime="verifiable_reasoning_world",
        ),
        BenchmarkSpec(
            id="mbpp-plus",
            name="MBPP+",
            family="evalplus",
            domain="code_generation",
            modality="coding",
            agent_type="coding_agent",
            description=(
                "EvalPlus MBPP+ Python programming benchmark verified in an isolated "
                "subprocess sandbox against held-out test assertions."
            ),
            upstream="github.com/evalplus/evalplus",
            upstream_url="https://github.com/evalplus/evalplus",
            license="Apache-2.0",
            default_revision="v0.2.0",
            latest_revision="v0.2.0",
            available_revisions=(
                BenchmarkRevision(
                    revision="v0.2.0",
                    label="v0.2.0 (pinned default)",
                    release_prefix="mbpp-plus-v0-2-0",
                    released_at="2025-01-10",
                ),
            ),
            grader_kind="code_sandbox_tests",
            grader_label="Isolated code test harness",
            metric_name="pass@1",
            default_repeats=1,
            upstream_total_tasks=378,
            default_splits=BenchmarkSplits(train=0, test=378),
            access_status="available",
            access_label="Public · Apache-2.0 · Test-only",
            access_note=TEST_ONLY_RL_MESSAGE,
            default_runtime_config={"max_turns": 8, "timeout_seconds": 60},
            upstream_runtime_config={"max_turns": 8, "timeout_seconds": 60},
            known_failure_task="mbpp-kf",
            reference_tasks=(
                "mbpp-1",
                "mbpp-2",
                "mbpp-3",
                "mbpp-4",
                "mbpp-kf",
            ),
            subset_presets=(
                SubsetPreset(
                    id="mbpp-50",
                    label="50-task quick subset",
                    size=50,
                    splits=BenchmarkSplits(train=0, test=50),
                ),
            ),
            determinism="deterministic",
            deterministic_checks=("isolated_python_unit_tests", "timeout_enforcement"),
            llm_judged_checks=(),
            determinism_note=_DETERMINISTIC_NOTE,
            category="coding_swe",
            runner_kind="verifiable_reasoning",
            world_runtime="verifiable_reasoning_world",
        ),
        # --- Runner 4: Container Shell / CLI / CTF ---
        BenchmarkSpec(
            id="terminal-bench-2",
            name="Terminal-Bench 2",
            family="terminal-bench-2",
            domain="cli_systems",
            modality="coding",
            agent_type="coding_agent",
            description=(
                "Harbor-format isolated terminal & systems engineering benchmark with "
                "path-jailed workspace tools and post-exit held-out verification tests."
            ),
            upstream="github.com/harbor-framework/terminal-bench-2",
            upstream_url="https://github.com/harbor-framework/terminal-bench-2",
            license="Apache-2.0",
            default_revision="v2.0.0",
            latest_revision="v2.0.0",
            available_revisions=(
                BenchmarkRevision(
                    revision="v2.0.0",
                    label="v2.0.0 (pinned default)",
                    release_prefix="tbench2-v2-0-0",
                    released_at="2025-11-01",
                ),
            ),
            grader_kind="terminal_bench_container_tests",
            grader_label="Terminal test suite",
            metric_name="pass@1",
            default_repeats=1,
            upstream_total_tasks=89,
            default_splits=BenchmarkSplits(train=0, test=89),
            access_status="available",
            access_label="Public · Apache-2.0 · Test-only",
            access_note=TEST_ONLY_RL_MESSAGE,
            default_runtime_config={"max_turns": 25, "timeout_seconds": 60},
            upstream_runtime_config={"max_turns": 25, "timeout_seconds": 60},
            known_failure_task="tb2-kf",
            reference_tasks=(
                "tb2-log-parser",
                "tb2-sqlite-audit",
                "tb2-config-patch",
                "tb2-git-bisect",
                "tb2-kf",
            ),
            subset_presets=(
                SubsetPreset(
                    id="tb2-25",
                    label="25-task quick subset",
                    size=25,
                    splits=BenchmarkSplits(train=0, test=25),
                ),
            ),
            determinism="deterministic",
            deterministic_checks=("held_out_terminal_tests", "timeout_enforcement"),
            llm_judged_checks=(),
            determinism_note=_DETERMINISTIC_NOTE,
            category="terminal_cli",
            runner_kind="container_shell",
            world_runtime="container_shell_world",
        ),
        BenchmarkSpec(
            id="endless-terminals",
            name="Endless Terminals",
            family="endless-terminals",
            domain="terminal_ops",
            modality="coding",
            agent_type="coding_agent",
            description=(
                "Procedural DevOps & shell automation benchmark with train/test splits "
                "and isolated post-exit held-out verification tests."
            ),
            upstream="github.com/kanishkg/endless-terminals",
            upstream_url="https://github.com/kanishkg/endless-terminals",
            license="Apache-2.0",
            default_revision="v1.0.0",
            latest_revision="v1.0.0",
            available_revisions=(
                BenchmarkRevision(
                    revision="v1.0.0",
                    label="v1.0.0 (pinned default)",
                    release_prefix="endless-terminals-v1",
                    released_at="2025-10-15",
                ),
            ),
            grader_kind="terminal_bench_container_tests",
            grader_label="Terminal test suite",
            metric_name="pass@1",
            default_repeats=1,
            upstream_total_tasks=100,
            default_splits=BenchmarkSplits(train=60, test=40),
            access_status="available",
            access_label="Public · Apache-2.0",
            access_note=RL_TRAIN_SPLIT_MESSAGE,
            default_runtime_config={"max_turns": 25, "timeout_seconds": 60},
            upstream_runtime_config={"max_turns": 25, "timeout_seconds": 60},
            known_failure_task="endless-kf",
            reference_tasks=(
                "endless-cron-rotate",
                "endless-csv-dedup",
                "endless-env-sync",
                "endless-port-audit",
                "endless-kf",
            ),
            subset_presets=(
                SubsetPreset(
                    id="endless-30",
                    label="30-task quick subset",
                    size=30,
                    splits=BenchmarkSplits(train=15, test=15),
                ),
            ),
            determinism="deterministic",
            deterministic_checks=("held_out_terminal_tests", "timeout_enforcement"),
            llm_judged_checks=(),
            determinism_note=_DETERMINISTIC_NOTE,
            category="terminal_cli",
            runner_kind="container_shell",
            world_runtime="container_shell_world",
        ),
        BenchmarkSpec(
            id="ctf-security-bench",
            name="CTF Security Bench",
            family="ctf-security-bench",
            domain="security_ctf",
            modality="coding",
            agent_type="coding_agent",
            description=(
                "Isolated capture-the-flag security forensics & crypto benchmark graded "
                "by constant-time SHA-256 flag digest verification."
            ),
            upstream="github.com/future-agi/ctf-security-bench",
            upstream_url="https://github.com/future-agi/ctf-security-bench",
            license="MIT",
            default_revision="v1.0.0",
            latest_revision="v1.0.0",
            available_revisions=(
                BenchmarkRevision(
                    revision="v1.0.0",
                    label="v1.0.0 (pinned default)",
                    release_prefix="ctf-security-v1",
                    released_at="2025-11-10",
                ),
            ),
            grader_kind="ctf_flag_verifier",
            grader_label="CTF flag verifier",
            metric_name="pass@1",
            default_repeats=1,
            upstream_total_tasks=40,
            default_splits=BenchmarkSplits(train=0, test=40),
            access_status="available",
            access_label="Public · MIT · Test-only",
            access_note=TEST_ONLY_RL_MESSAGE,
            default_runtime_config={"max_turns": 20, "timeout_seconds": 60},
            upstream_runtime_config={"max_turns": 20, "timeout_seconds": 60},
            known_failure_task="ctf-kf",
            reference_tasks=(
                "ctf-xor-cipher",
                "ctf-pcap-header",
                "ctf-sqlite-forensics",
                "ctf-git-secret",
                "ctf-kf",
            ),
            subset_presets=(
                SubsetPreset(
                    id="ctf-20",
                    label="20-task quick subset",
                    size=20,
                    splits=BenchmarkSplits(train=0, test=20),
                ),
            ),
            determinism="deterministic",
            deterministic_checks=("constant_time_flag_digest",),
            llm_judged_checks=(),
            determinism_note=_DETERMINISTIC_NOTE,
            category="terminal_cli",
            runner_kind="container_shell",
            world_runtime="container_shell_world",
        ),
        # --- Runner 5: Repo-Patch SWE ---
        BenchmarkSpec(
            id="swe-bench-verified",
            name="SWE-bench Verified",
            family="swe-bench",
            domain="software_engineering",
            modality="coding",
            agent_type="coding_agent",
            description=(
                "Real-world Git repository bug-fix benchmark verified in an isolated "
                "grading copy via held-out test_patch and FAIL_TO_PASS / PASS_TO_PASS suites."
            ),
            upstream="github.com/SWE-bench/SWE-bench",
            upstream_url="https://github.com/SWE-bench/SWE-bench",
            license="MIT",
            default_revision="v1.0.0",
            latest_revision="v1.0.0",
            available_revisions=(
                BenchmarkRevision(
                    revision="v1.0.0",
                    label="v1.0.0 (pinned default)",
                    release_prefix="swe-bench-verified-v1",
                    released_at="2025-04-01",
                ),
            ),
            grader_kind="swe_repo_patch_tests",
            grader_label="SWE FAIL_TO_PASS / PASS_TO_PASS",
            metric_name="pass@1",
            default_repeats=1,
            upstream_total_tasks=500,
            default_splits=BenchmarkSplits(train=0, test=500),
            access_status="available",
            access_label="Public · MIT · Test-only",
            access_note=TEST_ONLY_RL_MESSAGE,
            default_runtime_config={"max_turns": 30, "timeout_seconds": 120},
            upstream_runtime_config={"max_turns": 30, "timeout_seconds": 120},
            known_failure_task="swe-verified-kf",
            reference_tasks=(
                "swe-verified-1",
                "swe-verified-2",
                "swe-verified-3",
                "swe-verified-4",
                "swe-verified-kf",
            ),
            subset_presets=(
                SubsetPreset(
                    id="swe-verified-50",
                    label="50-task quick subset",
                    size=50,
                    splits=BenchmarkSplits(train=0, test=50),
                ),
            ),
            determinism="deterministic",
            deterministic_checks=(
                "held_out_test_patch_apply",
                "fail_to_pass_tests",
                "pass_to_pass_regression",
            ),
            llm_judged_checks=(),
            determinism_note=_DETERMINISTIC_NOTE,
            category="coding_swe",
            runner_kind="repo_patch_swe",
            world_runtime="swe_repo_patch_world",
        ),
        BenchmarkSpec(
            id="swe-rebench-v2",
            name="SWE-rebench v2",
            family="swe-rebench",
            domain="software_engineering",
            modality="coding",
            agent_type="coding_agent",
            description=(
                "Contamination-resistant repository bug-fix benchmark with train/test "
                "splits verified via held-out test_patch and FAIL_TO_PASS / PASS_TO_PASS tests."
            ),
            upstream="github.com/SWE-rebench/SWE-bench-fork",
            upstream_url="https://github.com/SWE-rebench/SWE-bench-fork",
            license="MIT",
            default_revision="v2.0.0",
            latest_revision="v2.0.0",
            available_revisions=(
                BenchmarkRevision(
                    revision="v2.0.0",
                    label="v2.0.0 (pinned default)",
                    release_prefix="swe-rebench-v2",
                    released_at="2025-10-01",
                ),
            ),
            grader_kind="swe_repo_patch_tests",
            grader_label="SWE FAIL_TO_PASS / PASS_TO_PASS",
            metric_name="pass@1",
            default_repeats=1,
            upstream_total_tasks=300,
            default_splits=BenchmarkSplits(train=100, test=200),
            access_status="available",
            access_label="Public · MIT",
            access_note=RL_TRAIN_SPLIT_MESSAGE,
            default_runtime_config={"max_turns": 30, "timeout_seconds": 120},
            upstream_runtime_config={"max_turns": 30, "timeout_seconds": 120},
            known_failure_task="swe-rebench-kf",
            reference_tasks=(
                "swe-rebench-1",
                "swe-rebench-2",
                "swe-rebench-3",
                "swe-rebench-4",
                "swe-rebench-kf",
            ),
            subset_presets=(
                SubsetPreset(
                    id="swe-rebench-40",
                    label="40-task quick subset",
                    size=40,
                    splits=BenchmarkSplits(train=20, test=20),
                ),
            ),
            determinism="deterministic",
            deterministic_checks=(
                "held_out_test_patch_apply",
                "fail_to_pass_tests",
                "pass_to_pass_regression",
            ),
            llm_judged_checks=(),
            determinism_note=_DETERMINISTIC_NOTE,
            category="coding_swe",
            runner_kind="repo_patch_swe",
            world_runtime="swe_repo_patch_world",
        ),
        # --- Runner 6: Generic Harbor Task Bundles ---
        BenchmarkSpec(
            id="smoldataenvs",
            name="SmolDataEnvs",
            family="harbor-bundle",
            domain="data_analysis",
            modality="coding",
            agent_type="coding_agent",
            description=(
                "Data-analysis Harbor task bundles graded via verifier-owned "
                "logs/verifier/reward.txt and reward-details.json."
            ),
            upstream="huggingface.co/datasets/FineEnvs/SmolDataEnvs-harbor-train",
            upstream_url="https://huggingface.co/datasets/FineEnvs/SmolDataEnvs-harbor-train",
            license="Apache-2.0",
            default_revision="v1.0.0",
            latest_revision="v1.0.0",
            available_revisions=(
                BenchmarkRevision(
                    revision="v1.0.0",
                    label="v1.0.0 (pinned default)",
                    release_prefix="smoldataenvs-v1",
                    released_at="2026-12-17",
                ),
            ),
            grader_kind="harbor_reward_file",
            grader_label="Harbor Reward File",
            metric_name="pass@1",
            default_repeats=1,
            upstream_total_tasks=5394,
            default_splits=BenchmarkSplits(train=5000, test=394),
            access_status="available",
            access_label="Public · Apache-2.0",
            access_note=(
                f"{RL_TRAIN_SPLIT_MESSAGE} Sealed release backs 5,250 tasks "
                "(5,000 train / 250 test) of the 5,394-task upstream SmolDataEnvs pack."
            ),
            default_runtime_config={"max_turns": 1, "timeout_seconds": 120},
            upstream_runtime_config={"max_turns": 1, "timeout_seconds": 120},
            known_failure_task="smoldata-kf",
            reference_tasks=("smoldata-kf",),
            subset_presets=(
                SubsetPreset(
                    id="smoldata-50",
                    label="50-task quick subset",
                    size=50,
                    splits=BenchmarkSplits(train=25, test=25),
                ),
            ),
            determinism="deterministic",
            deterministic_checks=("verifier_owned_reward_file",),
            llm_judged_checks=(),
            determinism_note=_DETERMINISTIC_NOTE,
            category="terminal_cli",
            runner_kind="harbor_bundle",
            world_runtime="harbor_bundle_world",
        ),
        # --- Runner 7: Biochemistry / Retrosynthesis Oracle ---
        BenchmarkSpec(
            id="retro-env",
            name="RetroEnv",
            family="retro-synthesis",
            domain="retrosynthesis",
            modality="tool",
            agent_type="tool_agent",
            description=(
                "Multi-step retrosynthesis route planning against a frozen dual "
                "reaction library with strict per-task train-reaction masking."
            ),
            upstream="huggingface.co/datasets/LiteFold/RetroEnv",
            upstream_url="https://huggingface.co/datasets/LiteFold/RetroEnv",
            license="CC-BY-4.0",
            default_revision="v1.0.0",
            latest_revision="v1.0.0",
            available_revisions=(
                BenchmarkRevision(
                    revision="v1.0.0",
                    label="v1.0.0 (pinned default)",
                    release_prefix="retro-env-v1",
                    released_at="2026-12-17",
                ),
            ),
            grader_kind="retro_route_verifier",
            grader_label="RetroEnv Route Verifier",
            metric_name="pass@1",
            default_repeats=1,
            upstream_total_tasks=78505,
            default_splits=BenchmarkSplits(train=75224, validation=1079, test=2202),
            access_status="available",
            access_label="Public · CC-BY-4.0",
            access_note=(
                f"{RL_TRAIN_SPLIT_MESSAGE} Sealed LiteFold/RetroEnv release backs all "
                "78,505 tasks (75,224 train / 1,079 validation / 2,202 test; CC-BY-4.0, "
                "RDKit required)."
            ),
            default_runtime_config={"max_turns": 32, "timeout_seconds": 120},
            upstream_runtime_config={"max_turns": 32, "timeout_seconds": 120},
            known_failure_task="retro-kf",
            reference_tasks=("retro-aspirin-1", "retro-acetaminophen-2", "retro-kf"),
            subset_presets=(
                SubsetPreset(
                    id="retro-50",
                    label="50-task quick subset",
                    size=50,
                    splits=BenchmarkSplits(train=25, test=25),
                ),
            ),
            determinism="deterministic",
            deterministic_checks=("reaction_library_validity", "stock_precision", "constraints"),
            llm_judged_checks=(),
            determinism_note=_DETERMINISTIC_NOTE,
            category="reasoning_math",
            runner_kind="retro_synthesis",
            world_runtime="retro_synthesis_world",
        ),
        # --- Runner 8: Discrete-Event Operations Simulation ---
        BenchmarkSpec(
            id="portsim",
            name="PortSim",
            family="discrete-event-ops",
            domain="portsim",
            modality="tool",
            agent_type="tool_agent",
            description=(
                "Discrete-event maritime berth planning with exogenous disruption "
                "bulletins, watch audits, excused/charged cost splitting, and "
                "schedule-state export."
            ),
            upstream="huggingface.co/datasets/FineEnvs/PortSimEnv",
            upstream_url="https://huggingface.co/datasets/FineEnvs/PortSimEnv",
            license="CC-BY-SA-4.0",
            default_revision="v3.0.0",
            latest_revision="v3.0.0",
            available_revisions=(
                BenchmarkRevision(
                    revision="v3.0.0",
                    label="v3.0.0 (pinned default)",
                    release_prefix="portsim-v3",
                    released_at="2026-12-17",
                ),
            ),
            grader_kind="discrete_event_schedule_verifier",
            grader_label="Discrete-Event Schedule Verifier",
            metric_name="pass@1",
            default_repeats=1,
            upstream_total_tasks=1100,
            default_splits=BenchmarkSplits(train=1050, test=50),
            access_status="available",
            access_label="Public · CC-BY-SA-4.0",
            access_note=(
                f"{RL_TRAIN_SPLIT_MESSAGE} Sealed Port de Barcelona weekly berth pack backs "
                "105 solver-verified tasks (85 train / 20 test) with verifier-side CP-SAT "
                "reference optima (CC-BY-SA-4.0); full upstream PortSimEnv dock-v1 pack is "
                "1,100 tasks."
            ),
            default_runtime_config={"max_turns": 47, "timeout_seconds": 120},
            upstream_runtime_config={"max_turns": 47, "timeout_seconds": 120},
            known_failure_task="portsim-kf",
            reference_tasks=("portsim-standard-1", "portsim-closure-2", "portsim-kf"),
            subset_presets=(
                SubsetPreset(
                    id="portsim-20",
                    label="20-task quick subset",
                    size=20,
                    splits=BenchmarkSplits(train=10, test=10),
                ),
            ),
            determinism="deterministic",
            deterministic_checks=("watch_audit", "schedule_feasibility", "cost_gap"),
            llm_judged_checks=(),
            determinism_note=_DETERMINISTIC_NOTE,
            category="operations",
            runner_kind="discrete_event_ops",
            world_runtime="discrete_event_ops_world",
        ),
        BenchmarkSpec(
            id="airops",
            name="AirOps",
            family="discrete-event-ops",
            domain="airops",
            modality="tool",
            agent_type="tool_agent",
            description=(
                "Discrete-event airline disruption recovery with tail reassignments, "
                "ferries, cancellations, watch audits, and schedule-state export."
            ),
            upstream="huggingface.co/datasets/earakely-scale/AirOpsEnv-AgentEnv",
            upstream_url="https://huggingface.co/datasets/earakely-scale/AirOpsEnv-AgentEnv",
            license="CC0-1.0",
            default_revision="v2.0.0",
            latest_revision="v2.0.0",
            available_revisions=(
                BenchmarkRevision(
                    revision="v2.0.0",
                    label="v2.0.0 (pinned default)",
                    release_prefix="airops-v2",
                    released_at="2026-12-17",
                ),
            ),
            grader_kind="discrete_event_schedule_verifier",
            grader_label="Discrete-Event Schedule Verifier",
            metric_name="pass@1",
            default_repeats=1,
            upstream_total_tasks=70,
            default_splits=BenchmarkSplits(train=44, test=26),
            access_status="available",
            access_label="Public · CC0-1.0",
            access_note=(
                f"{RL_TRAIN_SPLIT_MESSAGE} Sealed b6-v2 storm-day pack backs all 70 tasks "
                "(44 train / 26 eval+control) ingested from public-domain BTS/FAA/IEM data "
                "(CC0-1.0) with verifier-side HiGHS MIP reference optima."
            ),
            default_runtime_config={"max_turns": 47, "timeout_seconds": 120},
            upstream_runtime_config={"max_turns": 47, "timeout_seconds": 120},
            known_failure_task="airops-kf",
            reference_tasks=("airops-recovery-1", "airops-kf"),
            subset_presets=(
                SubsetPreset(
                    id="airops-20",
                    label="20-task quick subset",
                    size=20,
                    splits=BenchmarkSplits(train=10, test=10),
                ),
            ),
            determinism="deterministic",
            deterministic_checks=("watch_audit", "schedule_feasibility", "cost_gap"),
            llm_judged_checks=(),
            determinism_note=_DETERMINISTIC_NOTE,
            category="reasoning_math",
            runner_kind="discrete_event_ops",
            world_runtime="discrete_event_ops_world",
        ),
        # --- Runner 9: Lightweight Stateful Python Games (Wordle) ---
        BenchmarkSpec(
            id="wordle",
            name="Wordle",
            family="stateful-game",
            domain="wordle",
            modality="tool",
            agent_type="tool_agent",
            description=(
                "Stateful 5-letter Wordle benchmark with verifier-side feedback "
                "and strict held-out target isolation."
            ),
            upstream="github.com/FineEnvs/FineEnvs/tree/main/00-environments-101/envs/wordle",
            upstream_url="https://github.com/FineEnvs/FineEnvs/tree/main/00-environments-101/envs/wordle",
            license="Apache-2.0",
            default_revision="v1.0.0",
            latest_revision="v1.0.0",
            available_revisions=(
                BenchmarkRevision(
                    revision="v1.0.0",
                    label="v1.0.0 (pinned default)",
                    release_prefix="wordle-v1",
                    released_at="2026-12-17",
                ),
            ),
            grader_kind="game_state_verifier",
            grader_label="Wordle State Verifier",
            metric_name="pass@1",
            default_repeats=1,
            upstream_total_tasks=50,
            default_splits=BenchmarkSplits(train=40, test=10),
            access_status="available",
            access_label="Public · Apache-2.0",
            access_note=RL_TRAIN_SPLIT_MESSAGE,
            default_runtime_config={"max_turns": 12, "timeout_seconds": 60},
            upstream_runtime_config={"max_turns": 12, "timeout_seconds": 60},
            known_failure_task="wordle-050",
            reference_tasks=("wordle-041", "wordle-042", "wordle-043", "wordle-050"),
            subset_presets=(
                SubsetPreset(
                    id="wordle-10",
                    label="10-task quick subset",
                    size=10,
                    splits=BenchmarkSplits(train=5, test=5),
                ),
            ),
            determinism="deterministic",
            deterministic_checks=("constant_time_answer_digest", "max_guesses"),
            llm_judged_checks=(),
            determinism_note=_DETERMINISTIC_NOTE,
            category="reasoning_math",
            runner_kind="stateful_game",
            world_runtime="stateful_game_world",
        ),
        # --- Runner 10: Scott Wu Card-Arithmetic Math ---
        BenchmarkSpec(
            id="scott-wu-math",
            name="Scott Wu Math",
            family="card-arithmetic",
            domain="card_arithmetic",
            modality="text",
            agent_type="reasoning_agent",
            description=(
                "Mental card-arithmetic benchmark across four levels (24, three-digit, "
                "year, four-digit): use every dealt card exactly once with + - * / and "
                "parentheses under exact rational arithmetic. All 3,839 deals (3,639 "
                "train / 200 test) are deterministically backed and solver-verified; "
                "two upstream duplicate-value test pairs (test-24-0008/0023 and "
                "test-24-0011/0013) are preserved for leaderboard comparability."
            ),
            upstream="github.com/FineEnvs/FineEnvs/tree/main/08-math-environments/scott-wu-math",
            upstream_url="https://github.com/FineEnvs/FineEnvs/tree/main/08-math-environments/scott-wu-math",
            license="Apache-2.0",
            default_revision="v1.0.0",
            latest_revision="v1.0.0",
            available_revisions=(
                BenchmarkRevision(
                    revision="v1.0.0",
                    label="v1.0.0 (pinned default)",
                    release_prefix="scott-wu-math-v1",
                    released_at="2026-12-17",
                ),
            ),
            grader_kind="card_expression_verifier",
            grader_label="Exact Rational Card Expression Verifier",
            metric_name="pass@1",
            default_repeats=1,
            upstream_total_tasks=3839,
            default_splits=BenchmarkSplits(train=3639, test=200),
            access_status="available",
            access_label="Public · Apache-2.0",
            access_note=RL_TRAIN_SPLIT_MESSAGE,
            default_runtime_config={"max_turns": 4, "timeout_seconds": 60},
            upstream_runtime_config={"max_turns": 4, "timeout_seconds": 60},
            known_failure_task="test-24-0000",
            reference_tasks=(
                "test-24-0000",
                "test-three-digit-0000",
                "test-year-0000",
                "test-four-digit-0000",
            ),
            subset_presets=(
                SubsetPreset(
                    id="scott-wu-40",
                    label="40-task quick subset",
                    size=40,
                    splits=BenchmarkSplits(train=20, test=20),
                ),
            ),
            determinism="deterministic",
            deterministic_checks=(
                "ast_whitelist_expression_parse",
                "exact_fraction_evaluation",
                "card_multiset_once_check",
            ),
            llm_judged_checks=(),
            determinism_note=_DETERMINISTIC_NOTE,
            category="reasoning_math",
            runner_kind="card_arithmetic",
            world_runtime="card_arithmetic_world",
        ),
        # --- Corpus Release: Sarvam Indic OCR (sealed evaluation-only benchmark) ---
        BenchmarkSpec(
            id="sarvam_indic_ocr",
            name="Sarvam Indic OCR",
            family="multilingual-ocr",
            domain="multilingual_ocr",
            modality="vision",
            agent_type="multimodal_agent",
            description=(
                "Evaluation-only Indic document OCR benchmark across Indian scripts "
                "graded via CER and exact-match verifiers (Apache-2.0; 6,908 sealed "
                "test pages of 8,081 upstream rows)."
            ),
            upstream="huggingface.co/datasets/sarvamai/indic-ocr-bench",
            upstream_url="https://huggingface.co/datasets/sarvamai/indic-ocr-bench",
            license="Apache-2.0",
            default_revision="84ce7ce",
            latest_revision="84ce7ce",
            available_revisions=(
                BenchmarkRevision(
                    revision="84ce7ce",
                    label="84ce7ce (pinned default)",
                    release_prefix="sarvam-indic-ocr-v1",
                    released_at="2026-12-17",
                ),
            ),
            grader_kind="ocr_cer",
            grader_label="OCR CER Verifier",
            metric_name="pass@1",
            default_repeats=1,
            upstream_total_tasks=8081,
            default_splits=BenchmarkSplits(train=0, validation=1173, test=6908),
            access_status="available",
            access_label="Public · Apache-2.0",
            access_note=(
                f"{TEST_ONLY_RL_MESSAGE} Sealed evaluation-only corpus release backs "
                "all 6,908 test pages (8,081 upstream rows including 1,173 validation rows)."
            ),
            default_runtime_config={"max_turns": 12, "timeout_seconds": 120},
            upstream_runtime_config={"max_turns": 12, "timeout_seconds": 120},
            known_failure_task="sarvam-ocr-kf",
            reference_tasks=("sarvam-ocr-kf",),
            subset_presets=(
                SubsetPreset(
                    id="sarvam-ocr-100",
                    label="100-page quick subset",
                    size=100,
                    splits=BenchmarkSplits(train=0, test=100),
                ),
            ),
            determinism="deterministic",
            deterministic_checks=("cer_exact_match", "unicode_nfc_normalization"),
            llm_judged_checks=(),
            determinism_note=_DETERMINISTIC_NOTE,
            category="multimodal",
            runner_kind="corpus_bundle",
            world_runtime="corpus_releases",
        ),
        # --- Corpus Release: Street Geolocation (unsealed, coming soon) ---
        BenchmarkSpec(
            id="street_geolocation",
            name="Street Geolocation",
            family="street-geolocation",
            domain="street_geolocation",
            modality="vision",
            agent_type="multimodal_agent",
            description=(
                "Interactive street-level panoramic geolocation across 11 camera, map, "
                "and pin tools with exponential-decay haversine distance scoring and "
                "1 km train/eval spatial isolation."
            ),
            upstream="github.com/FineEnvs/FineEnvs/tree/main/03-geoguesser",
            upstream_url="https://github.com/FineEnvs/FineEnvs/tree/main/03-geoguesser",
            license="CC-BY-SA-4.0",
            default_revision="v1.0.0",
            latest_revision="v1.0.0",
            available_revisions=(
                BenchmarkRevision(
                    revision="v1.0.0",
                    label="v1.0.0 (unsealed)",
                    release_prefix="street-geolocation-v1",
                    released_at="2026-12-17",
                ),
            ),
            grader_kind="street_geolocation_haversine",
            grader_label="Haversine Distance Verifier",
            metric_name="pass@1",
            default_repeats=1,
            upstream_total_tasks=2000,
            default_splits=BenchmarkSplits(train=1800, test=200),
            access_status="coming_soon",
            access_label="Coming soon · CC-BY-SA-4.0",
            access_note=(
                "0 hosted tasks sealed yet (0 / 2,000 target). Interactive 11-tool "
                "GeoSession runner, 1 km train/eval isolation guard, and Mapillary "
                "CC-BY-SA-4.0 sealer are wired, awaiting Mapillary API ingestion and sealing."
            ),
            default_runtime_config={"max_turns": 64, "timeout_seconds": 180},
            upstream_runtime_config={"max_turns": 64, "timeout_seconds": 180},
            known_failure_task="street-geo-kf",
            reference_tasks=("street-geo-kf",),
            subset_presets=(
                SubsetPreset(
                    id="street-geo-50",
                    label="50-task quick subset",
                    size=50,
                    splits=BenchmarkSplits(train=25, test=25),
                ),
            ),
            determinism="deterministic",
            deterministic_checks=(
                "haversine_distance",
                "budget_ledger",
                "one_km_split_isolation",
            ),
            llm_judged_checks=(),
            determinism_note=_DETERMINISTIC_NOTE,
            category="multimodal",
            runner_kind="corpus_bundle",
            world_runtime="corpus_releases",
        ),
    )
    return {spec.id: spec for spec in specs}


_REGISTRY: dict[str, BenchmarkSpec] = _default_catalog()
_BUILTIN_BENCHMARK_IDS: frozenset[str] = frozenset(_REGISTRY.keys())


def make_private_benchmark_listing(
    *,
    benchmark_id: str,
    name: str,
    upstream: str,
    upstream_url: str,
    domain: str = "support",
    modality: str = "tool",
    agent_type: str = "tool_agent",
    description: str = (
        "Private team repository benchmark requiring authorized repository "
        "credentials before use."
    ),
    license_name: str = "Proprietary",
    revision: str = "main",
    upstream_total_tasks: int = 60,
    grader_kind: str = "tau_bench_db_hash",
    grader_label: str = "Private benchmark grader",
    metric_name: MetricName = "pass@1",
    default_repeats: int = 1,
    known_failure_task: str = "private-1",
    access_note: str = (
        "Repository access is required before selecting tasks, verifying "
        "parity, or sealing a release."
    ),
) -> BenchmarkSpec:
    """Create an immutable ``needs_access`` private benchmark listing without mutating ``_REGISTRY``."""
    return BenchmarkSpec(
        id=benchmark_id,
        name=name,
        family="private",
        domain=domain,
        modality=modality,
        agent_type=agent_type,
        description=description,
        upstream=upstream,
        upstream_url=upstream_url,
        license=license_name,
        default_revision=revision,
        latest_revision=revision,
        available_revisions=(
            BenchmarkRevision(
                revision=revision,
                label=f"{revision} (restricted)",
                release_prefix=f"{benchmark_id}-{revision}",
                released_at="2025-05-01T00:00:00Z",
            ),
        ),
        grader_kind=grader_kind,
        grader_label=grader_label,
        metric_name=metric_name,
        default_repeats=default_repeats,
        upstream_total_tasks=upstream_total_tasks,
        default_splits=BenchmarkSplits(train=0, test=upstream_total_tasks),
        access_status="needs_access",
        access_label="Listed · Needs access",
        access_note=access_note,
        default_runtime_config={"max_turns": 25, "timeout_seconds": 120},
        upstream_runtime_config={"max_turns": 25, "timeout_seconds": 120},
        known_failure_task=known_failure_task,
        reference_tasks=(),
        subset_presets=(),
        determinism="deterministic",
        deterministic_checks=("database_state_hash", "turn_limit"),
        llm_judged_checks=(),
        determinism_note=_DETERMINISTIC_NOTE,
    )


def list_public_benchmarks(
    *,
    extra_benchmarks: Sequence[BenchmarkSpec] = (),
) -> list[BenchmarkSpec]:
    """Return registered public benchmarks plus any caller-scoped ``extra_benchmarks``."""
    combined: dict[str, BenchmarkSpec] = dict(_REGISTRY)
    for extra in extra_benchmarks:
        if extra.id in _BUILTIN_BENCHMARK_IDS:
            raise BenchError(
                f"extra benchmark {extra.id!r} cannot shadow a built-in public benchmark"
            )
        combined[extra.id] = extra
    return list(combined.values())


def get_public_benchmark(
    benchmark_id: str,
    *,
    extra_benchmarks: Sequence[BenchmarkSpec] = (),
) -> BenchmarkSpec:
    """Look up a benchmark spec by ID (including aliases and caller-scoped extras) or fail closed."""
    canonical_id = _BENCHMARK_ID_ALIASES.get(benchmark_id, benchmark_id)
    spec = _REGISTRY.get(canonical_id)
    if spec is not None:
        return spec
    for extra in extra_benchmarks:
        if extra.id in (benchmark_id, canonical_id):
            return extra
    known = sorted([*_REGISTRY.keys(), *(e.id for e in extra_benchmarks)])
    raise BenchError(f"unknown public benchmark {benchmark_id!r}; available: {known}")


def register_public_benchmark(
    spec: BenchmarkSpec, *, replace: bool = False
) -> BenchmarkSpec:
    """Register a custom benchmark spec while protecting built-in public benchmarks."""
    if not spec.id or not spec.id.strip():
        raise BenchError("benchmark spec id must be non-empty")
    if spec.id in _BUILTIN_BENCHMARK_IDS:
        raise BenchError(
            f"built-in public benchmark {spec.id!r} is protected and cannot be overwritten"
        )
    if spec.id in _REGISTRY and not replace:
        raise BenchError(
            f"public benchmark {spec.id!r} is already registered (pass replace=True to override)"
        )
    _REGISTRY[spec.id] = spec
    return spec


def _require_access(spec: BenchmarkSpec, operation: str) -> None:
    if spec.access_status in ("needs_access", "coming_soon"):
        raise BenchError(
            f"benchmark {spec.id!r} requires repository access ({spec.access_label}) "
            f"and cannot {operation}"
        )


# --- Task Selection ------------------------------------------------------------------


def select_benchmark_tasks(
    benchmark_id: str,
    *,
    mode: SelectionMode = "all",
    selected_task_ids: Sequence[str] | None = None,
    subset_size: int | None = None,
    include_train_split: bool = False,
    extra_benchmarks: Sequence[BenchmarkSpec] = (),
) -> TaskSelection:
    """Build a validated ``TaskSelection`` with mandatory subset labels and train/test isolation."""
    spec = get_public_benchmark(benchmark_id, extra_benchmarks=extra_benchmarks)
    _require_access(spec, "select tasks")
    if mode not in ("all", "subset"):
        raise BenchError(
            f"invalid task selection mode {mode!r}; expected 'all' or 'subset'"
        )
    if include_train_split and spec.default_splits.test_only:
        raise BenchError(
            f"benchmark {spec.id!r} is test-only and has no train split to include"
        )

    test_ids = spec.task_ids()
    train_ids = spec.train_task_ids()
    test_set = set(test_ids)
    train_set = set(train_ids)
    allowed_set = test_set | train_set
    full_ids = (*train_ids, *test_ids) if include_train_split else test_ids

    if mode == "all":
        expected_count = len(full_ids)
        if subset_size is not None and subset_size != expected_count:
            raise BenchError(
                f"mode='all' cannot specify subset_size={subset_size}; use mode='subset'"
            )
        if selected_task_ids is not None:
            requested = tuple(str(tid) for tid in selected_task_ids)
            invalid = [tid for tid in requested if tid not in allowed_set]
            if invalid:
                raise BenchError(
                    f"invalid task IDs for benchmark {spec.id!r}: {invalid}"
                )
            if len(set(requested)) != expected_count or set(requested) != set(full_ids):
                raise BenchError(
                    "mode='all' cannot be given a partial task list; use mode='subset'"
                )
        return TaskSelection(
            mode="all",
            selected_task_ids=full_ids,
            upstream_total_tasks=spec.upstream_total_tasks,
            is_subset=False,
            subset_label=None,
        )

    if selected_task_ids is None and subset_size is None:
        raise BenchError(
            "mode='subset' requires either selected_task_ids or subset_size"
        )

    if selected_task_ids is not None:
        chosen = tuple(str(tid) for tid in selected_task_ids)
        if not chosen:
            raise BenchError("selected_task_ids must be non-empty")
        if len(chosen) != len(set(chosen)):
            raise BenchError("selected_task_ids must not contain duplicates")
        invalid = [tid for tid in chosen if tid not in allowed_set]
        if invalid:
            raise BenchError(f"invalid task IDs for benchmark {spec.id!r}: {invalid}")
        if subset_size is not None and len(chosen) != subset_size:
            raise BenchError(
                f"selected_task_ids count ({len(chosen)}) does not match "
                f"subset_size ({subset_size})"
            )
    else:
        assert subset_size is not None
        max_size = len(full_ids)
        if subset_size < 1 or subset_size > max_size:
            raise BenchError(
                f"subset_size must be between 1 and {max_size}, got {subset_size}"
            )
        if include_train_split:
            preset = next(
                (
                    p
                    for p in spec.subset_presets
                    if p.size == subset_size and p.splits.train > 0
                ),
                None,
            )
            if preset is not None:
                chosen = (
                    *train_ids[: preset.splits.train],
                    *test_ids[: preset.splits.test],
                )
            else:
                n_train = min(len(train_ids), max(1, subset_size // 2))
                n_test = min(len(test_ids), subset_size - n_train)
                chosen = (*train_ids[:n_train], *test_ids[:n_test])
        else:
            chosen = test_ids[:subset_size]

    selected_train_count = sum(1 for tid in chosen if tid in train_set)
    selected_test_count = sum(1 for tid in chosen if tid in test_set)
    is_full_test = selected_test_count == len(test_ids)
    is_full_train = selected_train_count in (0, len(train_ids))

    if not is_full_test or not is_full_train:
        if selected_train_count > 0:
            label = (
                f"Subset · {selected_train_count} train + {selected_test_count} of "
                f"{spec.upstream_total_tasks} {spec.domain} test tasks"
            )
        else:
            label = (
                f"Subset · {selected_test_count} of {spec.upstream_total_tasks} "
                f"{spec.domain} test tasks"
            )
        return TaskSelection(
            mode="subset",
            selected_task_ids=chosen,
            upstream_total_tasks=spec.upstream_total_tasks,
            is_subset=True,
            subset_label=label,
        )

    return TaskSelection(
        mode="all",
        selected_task_ids=chosen,
        upstream_total_tasks=spec.upstream_total_tasks,
        is_subset=False,
        subset_label=None,
    )


# --- Reference Parity Verifier -------------------------------------------------------


def _validate_runtime_config(
    spec: BenchmarkSpec, config: Mapping[str, Any]
) -> dict[str, Any]:
    """Validate runtime config types and numeric bounds before parity grading."""
    validated: dict[str, Any] = dict(config)
    for key, value in validated.items():
        if key == "max_turns":
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise BenchError(
                    f"runtime_config['max_turns'] must be an integer >= 1, got {value!r}"
                )
        elif key == "timeout_seconds":
            if (
                not _is_number(value)
                or not math.isfinite(float(value))
                or float(value) <= 0
            ):
                raise BenchError(
                    f"runtime_config['timeout_seconds'] must be a finite number > 0, "
                    f"got {value!r}"
                )
        elif key == "sandbox":
            if not isinstance(value, str) or value not in _VALID_SANDBOXES:
                raise BenchError(
                    f"runtime_config['sandbox'] must be one of "
                    f"{sorted(_VALID_SANDBOXES)}, got {value!r}"
                )
        elif (
            key in spec.upstream_runtime_config
            and _is_number(spec.upstream_runtime_config[key])
            and (
                not _is_number(value)
                or not math.isfinite(float(value))
                or float(value) <= 0
            )
        ):
            raise BenchError(
                f"runtime_config[{key!r}] must be a finite number > 0, got {value!r}"
            )
    return validated


def _grade_reference_trajectory(
    spec: BenchmarkSpec,
    trajectory: ReferenceTaskTrajectory,
    runtime_config: Mapping[str, Any],
) -> GraderOutcome:
    if spec.grader_kind == "tau_bench_db_hash":
        max_turns = int(
            runtime_config.get("max_turns", spec.default_runtime_config["max_turns"])
        )
        return grade_tau_bench_task(
            trajectory.expected_db,
            trajectory.final_db,
            turns_used=trajectory.turns_used,
            max_turns=max_turns,
            expected_outputs=trajectory.expected_outputs,
            outputs=trajectory.outputs,
        )
    if spec.grader_kind == "tau2_dual_control":
        max_turns = int(
            runtime_config.get("max_turns", spec.default_runtime_config["max_turns"])
        )
        return grade_tau2_bench_task(
            trajectory.expected_db,
            trajectory.final_db,
            required_actions=trajectory.required_actions,
            executed_actions=trajectory.executed_actions,
            required_assertions=trajectory.required_assertions,
            assertion_results=trajectory.assertion_results,
            turns_used=trajectory.turns_used,
            max_turns=max_turns,
            expected_outputs=trajectory.expected_outputs,
            outputs=trajectory.outputs,
        )
    if spec.grader_kind == "terminal_bench_container_tests":
        timeout_seconds = float(
            runtime_config.get(
                "timeout_seconds", spec.default_runtime_config["timeout_seconds"]
            )
        )
        sandbox = str(
            runtime_config.get(
                "sandbox", spec.default_runtime_config.get("sandbox", "subprocess")
            )
        )
        return grade_terminal_bench_task(
            trajectory.terminal_task,
            trajectory.candidate_files,
            timeout_seconds=timeout_seconds,
            simulated_duration_s=trajectory.simulated_duration_s,
            sandbox=sandbox,
        )
    raise BenchError(f"unsupported grader_kind {spec.grader_kind!r}")


def _diagnose_task_mismatch(
    spec: BenchmarkSpec,
    trajectory: ReferenceTaskTrajectory,
    outcome: GraderOutcome,
    effective_config: Mapping[str, Any],
) -> ParityMismatch:
    if (
        spec.grader_kind == "terminal_bench_container_tests"
        and outcome.timed_out
        and "timeout_seconds" in spec.upstream_runtime_config
    ):
        current = effective_config.get("timeout_seconds")
        upstream = spec.upstream_runtime_config["timeout_seconds"]
        if _is_number(current) and float(current) < float(upstream):
            return ParityMismatch(
                task=trajectory.task_id,
                why=(
                    f"{trajectory.task_id} timed out under hosted timeout_seconds="
                    f"{current} (upstream uses {upstream}s)."
                ),
                fix_action=FIX_ACTION_RAISE_LIMIT,
                fix_label=FIX_LABEL_RAISE_LIMIT,
                config_key="timeout_seconds",
                current_value=current,
                upstream_value=upstream,
            )

    if (
        spec.grader_kind in ("tau_bench_db_hash", "tau2_dual_control")
        and "max_turns" in spec.upstream_runtime_config
    ):
        current = effective_config.get("max_turns")
        upstream = spec.upstream_runtime_config["max_turns"]
        if _is_number(current) and float(current) < float(upstream):
            return ParityMismatch(
                task=trajectory.task_id,
                why=(
                    f"{trajectory.task_id} exceeded hosted max_turns={current} "
                    f"(upstream uses {upstream})."
                ),
                fix_action=FIX_ACTION_RAISE_LIMIT,
                fix_label=FIX_LABEL_RAISE_LIMIT,
                config_key="max_turns",
                current_value=current,
                upstream_value=upstream,
            )

    for key, upstream_val in spec.upstream_runtime_config.items():
        current_val = effective_config.get(key)
        if current_val != upstream_val:
            is_lower = (
                _is_number(current_val)
                and _is_number(upstream_val)
                and float(current_val) < float(upstream_val)
            )
            return ParityMismatch(
                task=trajectory.task_id,
                why=(
                    f"{trajectory.task_id} diverged ({outcome.reason}); "
                    f"hosted {key}={current_val!r} differs from upstream {upstream_val!r}."
                ),
                fix_action=(
                    FIX_ACTION_RAISE_LIMIT if is_lower else FIX_ACTION_MATCH_UPSTREAM
                ),
                fix_label=(
                    FIX_LABEL_RAISE_LIMIT if is_lower else FIX_LABEL_MATCH_UPSTREAM
                ),
                config_key=key,
                current_value=current_val,
                upstream_value=upstream_val,
            )

    return ParityMismatch(
        task=trajectory.task_id,
        why=f"{trajectory.task_id} diverged from upstream verdict ({outcome.reason}).",
        fix_action=FIX_ACTION_MATCH_UPSTREAM,
        fix_label=FIX_LABEL_MATCH_UPSTREAM,
        config_key="runtime_config",
        current_value=dict(effective_config),
        upstream_value=dict(spec.upstream_runtime_config),
    )


def _detect_runtime_config_drift(
    spec: BenchmarkSpec, effective_config: Mapping[str, Any]
) -> ParityMismatch | None:
    """Detect ANY deviation between hosted runtime_config and upstream_runtime_config."""
    all_keys = sorted(set(effective_config.keys()) | set(spec.upstream_runtime_config))
    for key in all_keys:
        if key not in spec.upstream_runtime_config:
            return ParityMismatch(
                task="__runtime_config__",
                why=(
                    f"Hosted runtime_config includes non-upstream parameter "
                    f"{key}={effective_config[key]!r}; drifted configs are not "
                    "upstream-comparable."
                ),
                fix_action=FIX_ACTION_MATCH_UPSTREAM,
                fix_label=FIX_LABEL_MATCH_UPSTREAM,
                config_key=key,
                current_value=effective_config[key],
                upstream_value=None,
            )
        current_val = effective_config.get(key)
        upstream_val = spec.upstream_runtime_config[key]
        if current_val != upstream_val:
            if (
                _is_number(current_val)
                and _is_number(upstream_val)
                and float(current_val) < float(upstream_val)
            ):
                return ParityMismatch(
                    task="__runtime_config__",
                    why=(
                        f"Hosted {key}={current_val!r} is below upstream "
                        f"{upstream_val!r}; raise limit to match upstream."
                    ),
                    fix_action=FIX_ACTION_RAISE_LIMIT,
                    fix_label=FIX_LABEL_RAISE_LIMIT,
                    config_key=key,
                    current_value=current_val,
                    upstream_value=upstream_val,
                )
            return ParityMismatch(
                task="__runtime_config__",
                why=(
                    f"Hosted {key}={current_val!r} deviates from upstream "
                    f"{upstream_val!r}; drifted runtime configs cannot be locked "
                    "as upstream-comparable."
                ),
                fix_action=FIX_ACTION_MATCH_UPSTREAM,
                fix_label=FIX_LABEL_MATCH_UPSTREAM,
                config_key=key,
                current_value=current_val,
                upstream_value=upstream_val,
            )
    return None


def _revisions_match(expected_revision: str, source_revision: str) -> bool:
    exp = expected_revision.strip().lower()
    src = source_revision.strip().lower()
    if not exp or not src or src == "local-checkout":
        return False
    if exp == src:
        return True
    if len(exp) >= 7 and src.startswith(exp):
        return True
    return False


def _resolve_live_revision(
    spec: BenchmarkSpec,
    requested_revision: str | None,
    source_revision: str,
    *,
    allow_revision_mismatch: bool,
) -> str:
    """Resolve and strictly verify upstream checkout revision against pinned catalog revisions."""
    if requested_revision is not None:
        rev_info = spec.revision_info(requested_revision)
        if not allow_revision_mismatch and not _revisions_match(
            rev_info.revision, source_revision
        ):
            raise BenchError(
                f"upstream source revision {source_revision!r} does not match requested "
                f"revision {requested_revision!r} for {spec.id!r} "
                "(pass allow_revision_mismatch=True to override)"
            )
        return requested_revision

    if source_revision == "local-checkout":
        if not allow_revision_mismatch:
            raise BenchError(
                f"upstream source for {spec.id!r} has unpinned revision 'local-checkout'; "
                "pin to a known git commit or pass allow_revision_mismatch=True"
            )
        return spec.default_revision

    for rev in (*spec.available_revisions, *spec.pinned_checkout_revisions):
        if _revisions_match(rev.revision, source_revision):
            return rev.revision

    if not allow_revision_mismatch:
        raise BenchError(
            f"upstream source revision {source_revision!r} does not match any pinned "
            f"revision for {spec.id!r} (pass allow_revision_mismatch=True to override)"
        )
    return spec.default_revision


def _is_self_contained_runner_spec(spec: BenchmarkSpec) -> bool:
    """Return True iff ``spec`` executes through one of the 4 self-contained ALK runner families."""
    return (
        spec.runner_kind in _SELF_CONTAINED_RUNNER_KINDS
        and spec.world_runtime is not None
    )


def _instantiate_self_contained_runner(
    spec: BenchmarkSpec,
    *,
    upstream_revision: str | None = None,
    upstream_source_path: str | Path | None = None,
    pinned_archive_url: str | None = None,
    expected_sha256: str | None = None,
    runtime_config: Mapping[str, Any] | None = None,
) -> Any:
    """Instantiate a registered Runner 2/3/4/5 instance via the uniform runner constructor contract."""
    from .runner_protocol import create_benchmark_runner

    revision = (upstream_revision or "").strip() or spec.default_revision
    cfg = dict(runtime_config or {})
    kwargs: dict[str, Any] = {
        "benchmark_id": spec.id,
        "upstream_revision": revision,
        "upstream_source_path": upstream_source_path,
        "pinned_archive_url": pinned_archive_url,
        "expected_sha256": expected_sha256,
    }
    if "max_turns" in cfg:
        kwargs["max_turns"] = int(cfg["max_turns"])
    if "timeout_seconds" in cfg:
        kwargs["timeout_seconds"] = float(cfg["timeout_seconds"])

    return create_benchmark_runner(spec.runner_kind, **kwargs)


def _runner_source_digest(runner: Any) -> str:
    """Return a canonical ``sha256:<64hex>`` source digest covering full runner content.

    Prefers ``runner.source_digest`` when valid; otherwise hashes the complete
    sealed world + verifier files from ``build_sealed_world_files()``. Fails closed
    with :class:`BenchError` rather than hashing task IDs alone.
    """
    raw = str(getattr(runner, "source_digest", "") or "").strip()
    if _SHA256_DIGEST_RE.match(raw):
        return raw
    builder = getattr(runner, "build_sealed_world_files", None)
    if callable(builder):
        env_files, suite_files = builder()
        hasher = hashlib.sha256()
        for label, file_map in (("env", env_files), ("suite", suite_files)):
            if not isinstance(file_map, Mapping):
                continue
            for rel_path in sorted(str(k) for k in file_map.keys()):
                body = file_map[rel_path]
                raw_bytes = (
                    body
                    if isinstance(body, (bytes, bytearray))
                    else str(body).encode("utf-8")
                )
                hasher.update(label.encode("utf-8"))
                hasher.update(b"\x00")
                hasher.update(rel_path.encode("utf-8"))
                hasher.update(b"\x00")
                hasher.update(raw_bytes)
                hasher.update(b"\x00")
        return "sha256:" + hasher.hexdigest()
    raise BenchError(
        f"runner {type(runner).__name__} provides neither a valid sha256 source_digest "
        "nor build_sealed_world_files() for content hashing"
    )


def _normalize_runner_parity_result(
    spec: BenchmarkSpec,
    runner: Any,
    raw_parity: Mapping[str, Any],
    *,
    effective_config: Mapping[str, Any],
    upstream_runtime_config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Normalize Runner 2/3 (``rows``) and Runner 4/5 (``comparisons``) parity payloads."""
    raw_rows = raw_parity.get("rows")
    rows: list[dict[str, Any]] = []
    if isinstance(raw_rows, Sequence) and not isinstance(raw_rows, (str, bytes)):
        for r in raw_rows:
            if not isinstance(r, Mapping):
                continue
            rows.append(
                {
                    "task": str(r["task"]),
                    "upstream": str(r["upstream"]),
                    "hosted": str(r["hosted"]),
                    "match": bool(r["match"]),
                    "known_failure": bool(r.get("known_failure", False)),
                }
            )
    else:
        for c in raw_parity.get("comparisons") or ():
            if not isinstance(c, Mapping):
                continue
            rows.append(
                {
                    "task": str(c.get("task_id") or c.get("task") or ""),
                    "upstream": str(c.get("expected_verdict") or "pass"),
                    "hosted": str(c.get("actual_verdict") or "fail"),
                    "match": bool(c.get("matched", False)),
                    "known_failure": bool(c.get("known_failure", False)),
                }
            )

    up_cfg = (
        dict(upstream_runtime_config)
        if upstream_runtime_config is not None
        else dict(spec.upstream_runtime_config)
    )
    raw_mismatch = raw_parity.get("mismatch")
    mismatch: dict[str, Any] | None = (
        dict(raw_mismatch) if isinstance(raw_mismatch, Mapping) else None
    )
    if mismatch is not None:
        mismatch.setdefault("config_key", "runtime_config")
        mismatch.setdefault("current_value", dict(effective_config))
        mismatch.setdefault("upstream_value", dict(up_cfg))

    if mismatch is None:
        all_keys = sorted(set(effective_config.keys()) | set(up_cfg.keys()))
        for key in all_keys:
            if key not in up_cfg:
                mismatch = {
                    "task": "__runtime_config__",
                    "why": (
                        f"Hosted runtime_config includes non-upstream parameter "
                        f"{key}={effective_config[key]!r}; drifted configs are not "
                        "upstream-comparable."
                    ),
                    "fix_action": FIX_ACTION_MATCH_UPSTREAM,
                    "fix_label": FIX_LABEL_MATCH_UPSTREAM,
                    "config_key": key,
                    "current_value": effective_config[key],
                    "upstream_value": None,
                }
                break
            cur_val = effective_config.get(key)
            up_val = up_cfg[key]
            if cur_val != up_val:
                is_lower = (
                    _is_number(cur_val)
                    and _is_number(up_val)
                    and float(cur_val) < float(up_val)
                )
                mismatch = {
                    "task": "__runtime_config__",
                    "why": (
                        f"Hosted {key}={cur_val!r} is below upstream {up_val!r}; "
                        "raise limit to match upstream."
                        if is_lower
                        else f"Hosted {key}={cur_val!r} deviates from upstream "
                        f"{up_val!r}; drifted runtime configs cannot be locked "
                        "as upstream-comparable."
                    ),
                    "fix_action": (
                        FIX_ACTION_RAISE_LIMIT
                        if is_lower
                        else FIX_ACTION_MATCH_UPSTREAM
                    ),
                    "fix_label": (
                        FIX_LABEL_RAISE_LIMIT if is_lower else FIX_LABEL_MATCH_UPSTREAM
                    ),
                    "config_key": key,
                    "current_value": cur_val,
                    "upstream_value": up_val,
                }
                break

    if mismatch is None:
        first_failed = next((r for r in rows if not r["match"]), None)
        if first_failed is not None:
            mismatch = {
                "task": first_failed["task"],
                "why": (
                    f"{first_failed['task']} diverged: expected {first_failed['upstream']!r}, "
                    f"hosted got {first_failed['hosted']!r}."
                ),
                "fix_action": FIX_ACTION_MATCH_UPSTREAM,
                "fix_label": FIX_LABEL_MATCH_UPSTREAM,
                "config_key": "runtime_config",
                "current_value": dict(effective_config),
                "upstream_value": dict(
                    upstream_runtime_config
                    if upstream_runtime_config is not None
                    else spec.upstream_runtime_config
                ),
            }

    total = len(rows)
    matched = sum(1 for r in rows if r["match"])
    kf_rows = [r for r in rows if r["known_failure"]]
    known_failures = len(kf_rows)
    known_failure_matched = bool(kf_rows) and all(
        r["upstream"] == "fail" and r["hosted"] == "fail" and r["match"]
        for r in kf_rows
    )
    known_failure_task = str(
        raw_parity.get("known_failure_task")
        or (kf_rows[0]["task"] if kf_rows else spec.known_failure_task)
    )
    is_matched = (
        total > 0
        and matched == total
        and known_failures >= 1
        and known_failure_matched
        and mismatch is None
    )

    verification_mode = str(
        raw_parity.get("verification_mode")
        or getattr(runner, "verification_mode", None)
        or VERIFICATION_MODE_BUNDLED_SUITE
    )
    source_mode = str(
        raw_parity.get("source_mode")
        or getattr(runner, "source_mode", None)
        or VERIFICATION_MODE_BUNDLED_SUITE
    )
    world_runtime = str(
        raw_parity.get("world_runtime")
        or getattr(runner, "world_runtime", None)
        or spec.world_runtime
        or ""
    )
    raw_digest = str(
        raw_parity.get("fixture_digest") or raw_parity.get("source_digest") or ""
    ).strip()
    source_digest = (
        raw_digest
        if _SHA256_DIGEST_RE.match(raw_digest)
        else _runner_source_digest(runner)
    )

    return {
        "rows": rows,
        "mismatch": mismatch,
        "matched": matched,
        "total": total,
        "known_failures": known_failures,
        "known_failure_task": known_failure_task,
        "known_failure_matched": known_failure_matched,
        "is_matched": is_matched,
        "verification_mode": verification_mode,
        "source_mode": source_mode,
        "world_runtime": world_runtime,
        "fixture_digest": source_digest,
        "source_digest": source_digest,
    }


def verify_benchmark_parity(
    benchmark_id: str,
    *,
    runtime_config: Mapping[str, Any] | None = None,
    upstream_revision: str | None = None,
    reference_agent: str = _DEFAULT_REFERENCE_AGENT,
    extra_benchmarks: Sequence[BenchmarkSpec] = (),
    upstream_source_path: str | Path | None = None,
    pinned_archive_url: str | None = None,
    expected_sha256: str | None = None,
    use_live_upstream: bool | None = None,
    sample_size: int = 10,
    allow_revision_mismatch: bool = False,
    allow_dirty: bool = False,
) -> ParityReport:
    """Verify hosted grader parity and exact upstream runtime-config alignment."""
    spec = get_public_benchmark(benchmark_id, extra_benchmarks=extra_benchmarks)
    _require_access(spec, "verify parity")

    effective_config = _validate_runtime_config(
        spec, {**spec.default_runtime_config, **dict(runtime_config or {})}
    )

    if _is_self_contained_runner_spec(spec):
        revision = upstream_revision or spec.default_revision
        spec.revision_info(revision)
        runner = _instantiate_self_contained_runner(
            spec,
            upstream_revision=revision,
            upstream_source_path=upstream_source_path,
            pinned_archive_url=pinned_archive_url,
            expected_sha256=expected_sha256,
            runtime_config=effective_config,
        )
        try:
            if (
                use_live_upstream is True
                and runner.verification_mode != VERIFICATION_MODE_LIVE_WORLD_REPLAY
            ):
                raise BenchError(
                    f"use_live_upstream=True requested for {spec.id!r}, but no upstream "
                    "source checkout or pinned archive URL was resolved"
                )
            raw_parity = runner.run_reference_parity(
                runtime_config=effective_config,
                upstream_runtime_config=spec.upstream_runtime_config,
                sample_size=sample_size,
            )
            norm = _normalize_runner_parity_result(
                spec,
                runner,
                raw_parity,
                effective_config=effective_config,
                upstream_runtime_config=spec.upstream_runtime_config,
            )
        finally:
            runner.close()

        norm_rows = tuple(
            ParityTaskRow(
                task=r["task"],
                upstream=r["upstream"],
                hosted=r["hosted"],
                match=r["match"],
                known_failure=r["known_failure"],
            )
            for r in norm["rows"]
        )
        raw_mm = norm["mismatch"]
        norm_mismatch = (
            ParityMismatch(
                task=str(raw_mm["task"]),
                why=str(raw_mm["why"]),
                fix_action=str(raw_mm["fix_action"]),
                fix_label=str(raw_mm["fix_label"]),
                config_key=str(raw_mm["config_key"]),
                current_value=raw_mm.get("current_value"),
                upstream_value=raw_mm.get("upstream_value"),
            )
            if raw_mm is not None
            else None
        )
        return ParityReport(
            benchmark_id=spec.id,
            upstream_revision=revision,
            matched=norm["matched"],
            total=norm["total"],
            is_matched=norm["is_matched"],
            known_failures=norm["known_failures"],
            known_failure_matched=norm["known_failure_matched"],
            reference_agent=reference_agent,
            rows=norm_rows,
            mismatch=norm_mismatch,
            runtime_config=dict(effective_config),
            runtime_config_digest=_runtime_config_digest(effective_config),
            verification_mode=norm["verification_mode"],
            fixture_digest=norm["fixture_digest"],
            determinism=spec.determinism,
            deterministic_checks=spec.deterministic_checks,
            llm_judged_checks=spec.llm_judged_checks,
            determinism_note=spec.determinism_note,
        )

    explicit_source_provided = (
        upstream_source_path is not None or pinned_archive_url is not None
    )
    want_live = use_live_upstream is True or (
        use_live_upstream is None and explicit_source_provided
    )
    if want_live:
        from .tau_world_runner import run_live_upstream_parity
        from .upstream_tau import resolve_upstream_tau_source

        resolved_source = resolve_upstream_tau_source(
            spec.id,
            upstream_source_path=upstream_source_path,
            pinned_archive_url=pinned_archive_url,
            expected_sha256=expected_sha256,
            allow_dirty=allow_dirty,
        )
        if resolved_source is not None:
            revision = _resolve_live_revision(
                spec,
                upstream_revision,
                resolved_source.upstream_revision,
                allow_revision_mismatch=allow_revision_mismatch,
            )
            live = run_live_upstream_parity(
                spec.id,
                source=resolved_source,
                runtime_config=effective_config,
                upstream_runtime_config=spec.upstream_runtime_config,
                sample_size=sample_size,
            )
            live_rows = tuple(
                ParityTaskRow(
                    task=str(r["task"]),
                    upstream=r["upstream"],
                    hosted=r["hosted"],
                    match=bool(r["match"]),
                    known_failure=bool(r["known_failure"]),
                )
                for r in live["rows"]
            )
            raw_mismatch = live.get("mismatch")
            live_mismatch = (
                ParityMismatch(
                    task=str(raw_mismatch["task"]),
                    why=str(raw_mismatch["why"]),
                    fix_action=str(raw_mismatch["fix_action"]),
                    fix_label=str(raw_mismatch["fix_label"]),
                    config_key=str(raw_mismatch["config_key"]),
                    current_value=raw_mismatch.get("current_value"),
                    upstream_value=raw_mismatch.get("upstream_value"),
                )
                if raw_mismatch is not None
                else None
            )
            total = int(live["total"])
            matched = int(live["matched"])
            known_failures = int(live["known_failures"])
            known_failure_matched = bool(live["known_failure_matched"])
            is_matched = (
                total > 0
                and matched == total
                and known_failures >= 1
                and known_failure_matched
                and live_mismatch is None
            )
            return ParityReport(
                benchmark_id=spec.id,
                upstream_revision=revision,
                matched=matched,
                total=total,
                is_matched=is_matched,
                known_failures=known_failures,
                known_failure_matched=known_failure_matched,
                reference_agent=reference_agent,
                rows=live_rows,
                mismatch=live_mismatch,
                runtime_config=dict(effective_config),
                runtime_config_digest=_runtime_config_digest(effective_config),
                verification_mode=VERIFICATION_MODE_LIVE_WORLD_REPLAY,
                fixture_digest=str(live["fixture_digest"]),
                determinism=spec.determinism,
                deterministic_checks=spec.deterministic_checks,
                llm_judged_checks=spec.llm_judged_checks,
                determinism_note=spec.determinism_note,
            )
        if use_live_upstream is True:
            raise BenchError(
                f"use_live_upstream=True requested for {spec.id!r}, but no upstream "
                "source checkout or pinned archive URL was resolved"
            )

    revision = upstream_revision or spec.default_revision
    spec.revision_info(revision)
    trajectories, fixture_digest = load_reference_trajectories(spec, revision)

    rows: list[ParityTaskRow] = []
    first_mismatch: ParityMismatch | None = None
    for trajectory in trajectories:
        outcome = _grade_reference_trajectory(spec, trajectory, effective_config)
        hosted_verdict: Verdict = "pass" if outcome.passed else "fail"
        is_row_match = hosted_verdict == trajectory.upstream_verdict
        rows.append(
            ParityTaskRow(
                task=trajectory.task_id,
                upstream=trajectory.upstream_verdict,
                hosted=hosted_verdict,
                match=is_row_match,
                known_failure=trajectory.known_failure,
            )
        )
        if not is_row_match and first_mismatch is None:
            first_mismatch = _diagnose_task_mismatch(
                spec, trajectory, outcome, effective_config
            )

    if first_mismatch is None:
        first_mismatch = _detect_runtime_config_drift(spec, effective_config)

    total = len(rows)
    matched = sum(1 for row in rows if row.match)
    known_failure_rows = [row for row in rows if row.known_failure]
    known_failures = len(known_failure_rows)
    known_failure_matched = bool(known_failure_rows) and all(
        row.upstream == "fail" and row.hosted == "fail" and row.match
        for row in known_failure_rows
    )
    is_matched = (
        total > 0
        and matched == total
        and known_failures >= 1
        and known_failure_matched
        and first_mismatch is None
    )

    return ParityReport(
        benchmark_id=spec.id,
        upstream_revision=revision,
        matched=matched,
        total=total,
        is_matched=is_matched,
        known_failures=known_failures,
        known_failure_matched=known_failure_matched,
        reference_agent=reference_agent,
        rows=tuple(rows),
        mismatch=first_mismatch,
        runtime_config=dict(effective_config),
        runtime_config_digest=_runtime_config_digest(effective_config),
        verification_mode=VERIFICATION_MODE_PINNED_REPLAY,
        fixture_digest=fixture_digest,
        determinism=spec.determinism,
        deterministic_checks=spec.deterministic_checks,
        llm_judged_checks=spec.llm_judged_checks,
        determinism_note=spec.determinism_note,
    )


def apply_parity_fix(
    benchmark_id: str,
    runtime_config: Mapping[str, Any],
    mismatch: ParityMismatch,
    *,
    action: str | None = None,
    extra_benchmarks: Sequence[BenchmarkSpec] = (),
) -> dict[str, Any]:
    """Apply an explicit parity-fix action and return an updated runtime config."""
    spec = get_public_benchmark(benchmark_id, extra_benchmarks=extra_benchmarks)
    _require_access(spec, "apply parity fix")
    resolved_action = mismatch.fix_action if action is None else action
    if (
        resolved_action not in _SUPPORTED_FIX_ACTIONS
        or resolved_action != mismatch.fix_action
    ):
        raise BenchError(
            f"unsupported parity fix action {resolved_action!r}; "
            f"expected {mismatch.fix_action!r}"
        )
    updated = {**spec.default_runtime_config, **dict(runtime_config)}
    if mismatch.config_key in spec.upstream_runtime_config:
        updated[mismatch.config_key] = spec.upstream_runtime_config[mismatch.config_key]
        return updated
    if mismatch.upstream_value is None and mismatch.config_key in updated:
        del updated[mismatch.config_key]
        return updated
    raise BenchError(
        f"cannot apply parity fix: config key {mismatch.config_key!r} is not "
        f"declared in upstream_runtime_config for {spec.id!r}"
    )


# --- Locked Release Sealer & Guards --------------------------------------------------


def _compute_release_digest(
    *,
    benchmark_id: str,
    upstream: str,
    upstream_revision: str,
    grader_kind: str,
    metric_name: MetricName,
    repeats: int,
    license_id: str,
    splits: BenchmarkSplits,
    task_selection: TaskSelection,
    runtime_config: Mapping[str, Any],
    parity_summary: ParitySummary,
    determinism: DeterminismKind,
    deterministic_checks: Sequence[str],
    llm_judged_checks: Sequence[str],
    determinism_note: str,
    non_deterministic_pinning: Mapping[str, Any] | None,
    world_runtime: str | None = None,
    source_mode: str | None = None,
) -> str:
    payload: dict[str, Any] = {
        "source": PUBLIC_BENCHMARK_SOURCE,
        "benchmark_id": benchmark_id,
        "upstream": upstream,
        "upstream_revision": upstream_revision,
        "grader_kind": grader_kind,
        "metric_name": metric_name,
        "repeats": repeats,
        "license": license_id,
        "splits": splits.to_dict(),
        "task_selection": task_selection.to_dict(),
        "runtime_config": dict(runtime_config),
        "parity_summary": parity_summary.to_dict(),
        "determinism": determinism,
        "deterministic_checks": list(deterministic_checks),
        "llm_judged_checks": list(llm_judged_checks),
        "determinism_note": determinism_note,
        "non_deterministic_pinning": (
            dict(non_deterministic_pinning)
            if non_deterministic_pinning is not None
            else None
        ),
    }
    if world_runtime is not None:
        payload["world_runtime"] = world_runtime
    if source_mode is not None:
        payload["source_mode"] = source_mode
    return "sha256:" + hashlib.sha256(_canonical_json(payload)).hexdigest()


def seal_public_benchmark_release(
    benchmark_id: str,
    *,
    parity_report: ParityReport | None,
    upstream_revision: str | None = None,
    task_selection: TaskSelection | None = None,
    splits: BenchmarkSplits | None = None,
    runtime_config: Mapping[str, Any] | None = None,
    repeats: int | None = None,
    sealed_at: str | None = None,
    extra_benchmarks: Sequence[BenchmarkSpec] = (),
    world_runtime: str | None = None,
    source_mode: str | None = None,
    bundle_output_dir: str | Path | None = None,
    upstream_source_path: str | Path | None = None,
    pinned_archive_url: str | None = None,
    expected_sha256: str | None = None,
    allow_revision_mismatch: bool = False,
    allow_dirty: bool = False,
) -> LockedBenchmarkRelease:
    """Fail-closed sealer that turns a parity-verified public benchmark into a locked release."""
    spec = get_public_benchmark(benchmark_id, extra_benchmarks=extra_benchmarks)
    _require_access(spec, "seal a release")

    if parity_report is None:
        raise BenchError(
            f"cannot seal {spec.id!r}: parity_report is required and must be verified"
        )
    revision = (
        upstream_revision
        if upstream_revision is not None
        else (
            parity_report.upstream_revision
            if parity_report.verification_mode == VERIFICATION_MODE_LIVE_WORLD_REPLAY
            else spec.default_revision
        )
    )
    rev_info = spec.revision_info(revision)
    if parity_report.benchmark_id != spec.id:
        raise BenchError(
            f"parity_report benchmark_id {parity_report.benchmark_id!r} "
            f"does not match {spec.id!r}"
        )
    if parity_report.upstream_revision != revision:
        raise BenchError(
            f"parity_report upstream_revision {parity_report.upstream_revision!r} "
            f"does not match target revision {revision!r}; re-verify parity before sealing"
        )
    if (
        not parity_report.is_matched
        or parity_report.matched != parity_report.total
        or parity_report.total < 1
    ):
        raise BenchError(
            f"cannot seal {spec.id!r}: parity not matched "
            f"({parity_report.matched}/{parity_report.total})"
        )
    if parity_report.known_failures < 1 or not parity_report.known_failure_matched:
        raise BenchError(
            f"cannot seal {spec.id!r}: parity report must verify at least one "
            "known-failure task with matching fail verdict"
        )
    if not parity_report.runtime_config_digest:
        raise BenchError(
            f"cannot seal {spec.id!r}: parity_report is missing runtime_config_digest; "
            "re-verify parity before sealing"
        )
    if parity_report.runtime_config_digest != _runtime_config_digest(
        parity_report.runtime_config
    ):
        raise BenchError(
            f"cannot seal {spec.id!r}: parity_report runtime_config_digest does not "
            "match its recorded runtime_config"
        )
    if not _SHA256_DIGEST_RE.match(parity_report.fixture_digest):
        raise BenchError(
            f"cannot seal {spec.id!r}: parity_report is missing a valid fixture_digest; "
            "re-verify parity before sealing"
        )

    selection = task_selection or select_benchmark_tasks(
        spec.id, mode="all", extra_benchmarks=extra_benchmarks
    )
    if selection.upstream_total_tasks != spec.upstream_total_tasks:
        raise BenchError(
            f"task_selection upstream_total_tasks ({selection.upstream_total_tasks}) "
            f"does not match benchmark total ({spec.upstream_total_tasks})"
        )
    train_set = set(spec.train_task_ids())
    test_set = set(spec.task_ids())
    valid_task_set = test_set | train_set
    invalid_tasks = [t for t in selection.selected_task_ids if t not in valid_task_set]
    if invalid_tasks:
        raise BenchError(
            f"task_selection contains unknown tasks for {spec.id!r}: {invalid_tasks}"
        )

    # Derive splits strictly from the actual selected tasks — NEVER fall back to
    # spec.default_splits (e.g. train=500) when the selection only contains test tasks.
    derived_train = sum(1 for tid in selection.selected_task_ids if tid in train_set)
    derived_test = sum(1 for tid in selection.selected_task_ids if tid in test_set)
    derived_splits = BenchmarkSplits(train=derived_train, test=derived_test)

    if splits is not None:
        if spec.default_splits.test_only and not splits.test_only:
            raise BenchError(
                f"benchmark {spec.id!r} is test-only upstream; cannot assign train split "
                f"(train={splits.train})"
            )
        if splits.train != derived_train or splits.test != derived_test:
            raise BenchError(
                f"explicit splits (train={splits.train}, test={splits.test}) do not match "
                f"selected tasks (train={derived_train}, test={derived_test})"
            )
        resolved_splits = splits
    else:
        resolved_splits = derived_splits

    resolved_repeats = repeats if repeats is not None else spec.default_repeats
    if resolved_repeats < 1:
        raise BenchError(f"repeats must be >= 1, got {resolved_repeats}")

    resolved_runtime_config = (
        _validate_runtime_config(
            spec, {**spec.default_runtime_config, **dict(runtime_config)}
        )
        if runtime_config is not None
        else dict(parity_report.runtime_config)
    )
    resolved_runtime_config_digest = _runtime_config_digest(resolved_runtime_config)
    if resolved_runtime_config_digest != parity_report.runtime_config_digest:
        raise BenchError(
            f"cannot seal {spec.id!r}: runtime_config changed since parity verification "
            f"(verified {parity_report.runtime_config_digest}, requested "
            f"{resolved_runtime_config_digest}); re-verify parity before sealing"
        )
    if _detect_runtime_config_drift(spec, resolved_runtime_config) is not None:
        raise BenchError(
            f"cannot seal {spec.id!r}: runtime_config deviates from upstream_runtime_config"
        )

    resolved_pinning: dict[str, Any] | None = None
    if spec.non_deterministic_pinning is not None:
        resolved_pinning = {
            **dict(spec.non_deterministic_pinning),
            "repeats": resolved_repeats,
        }

    parity_summary = ParitySummary(
        matched=parity_report.matched,
        total=parity_report.total,
        is_matched=parity_report.is_matched,
        known_failures=parity_report.known_failures,
        known_failure_matched=parity_report.known_failure_matched,
        reference_agent=parity_report.reference_agent,
        runtime_config_digest=parity_report.runtime_config_digest,
        verification_mode=parity_report.verification_mode,
        fixture_digest=parity_report.fixture_digest,
    )

    resolved_world_runtime = world_runtime
    resolved_source_mode = source_mode
    resolved_upstream_source = None
    if (
        upstream_source_path is not None
        or pinned_archive_url is not None
        or bundle_output_dir is not None
        or parity_report.verification_mode == VERIFICATION_MODE_LIVE_WORLD_REPLAY
    ):
        from .tau_world_runner import WORLD_RUNTIME_TAU2_BENCH, WORLD_RUNTIME_TAU_BENCH
        from .upstream_tau import resolve_upstream_tau_source

        resolved_upstream_source = resolve_upstream_tau_source(
            spec.id,
            upstream_source_path=upstream_source_path,
            pinned_archive_url=pinned_archive_url,
            expected_sha256=expected_sha256,
            allow_dirty=allow_dirty,
        )
        if (
            resolved_upstream_source is None
            and parity_report.verification_mode == VERIFICATION_MODE_LIVE_WORLD_REPLAY
        ):
            raise BenchError(
                f"cannot seal {spec.id!r}: parity_report used live_upstream_world_replay "
                "but no upstream source could be resolved to verify source_digest consistency "
                "(pass upstream_source_path, pinned_archive_url, or set ALK_TAU_BENCH_PATH / ALK_TAU2_BENCH_PATH)"
            )
        if resolved_upstream_source is not None:
            if (
                parity_report.verification_mode == VERIFICATION_MODE_LIVE_WORLD_REPLAY
                and resolved_upstream_source.source_digest
                != parity_report.fixture_digest
            ):
                raise BenchError(
                    f"cannot seal {spec.id!r}: upstream source_digest changed since parity "
                    f"verification (verified {parity_report.fixture_digest}, current "
                    f"{resolved_upstream_source.source_digest}); re-verify parity before sealing"
                )
            if not allow_revision_mismatch and not _revisions_match(
                revision, resolved_upstream_source.upstream_revision
            ):
                raise BenchError(
                    f"cannot seal {spec.id!r}: upstream source revision "
                    f"{resolved_upstream_source.upstream_revision!r} does not match "
                    f"target revision {revision!r}"
                )
            if resolved_source_mode is None:
                resolved_source_mode = resolved_upstream_source.source_mode
            if resolved_world_runtime is None:
                resolved_world_runtime = (
                    WORLD_RUNTIME_TAU_BENCH
                    if resolved_upstream_source.repo_kind == "tau_bench"
                    else WORLD_RUNTIME_TAU2_BENCH
                )

    digest = _compute_release_digest(
        benchmark_id=spec.id,
        upstream=spec.upstream,
        upstream_revision=revision,
        grader_kind=spec.grader_kind,
        metric_name=spec.metric_name,
        repeats=resolved_repeats,
        license_id=spec.license,
        splits=resolved_splits,
        task_selection=selection,
        runtime_config=resolved_runtime_config,
        parity_summary=parity_summary,
        determinism=spec.determinism,
        deterministic_checks=spec.deterministic_checks,
        llm_judged_checks=spec.llm_judged_checks,
        determinism_note=spec.determinism_note,
        non_deterministic_pinning=resolved_pinning,
        world_runtime=resolved_world_runtime,
        source_mode=resolved_source_mode,
    )
    release_id = f"{rev_info.release_prefix}-{digest[7:15]}"
    test_only = resolved_splits.test_only
    rl_allowed = resolved_splits.rl_allowed
    rl_message = TEST_ONLY_RL_MESSAGE if test_only else RL_TRAIN_SPLIT_MESSAGE

    release = LockedBenchmarkRelease(
        release_id=release_id,
        digest=digest,
        is_locked=True,
        source=PUBLIC_BENCHMARK_SOURCE,
        benchmark_id=spec.id,
        benchmark_name=spec.name,
        upstream=spec.upstream,
        upstream_url=spec.upstream_url,
        upstream_revision=revision,
        grader_kind=spec.grader_kind,
        grader_label=spec.grader_label,
        metric_name=spec.metric_name,
        repeats=resolved_repeats,
        license=spec.license,
        splits=resolved_splits,
        test_only=test_only,
        rl_allowed=rl_allowed,
        rl_message=rl_message,
        task_selection=selection,
        runtime_config=resolved_runtime_config,
        parity_summary=parity_summary,
        sealed_at=sealed_at or _utc_now_iso(),
        determinism=spec.determinism,
        deterministic_checks=spec.deterministic_checks,
        llm_judged_checks=spec.llm_judged_checks,
        determinism_note=spec.determinism_note,
        non_deterministic_pinning=resolved_pinning,
        world_runtime=resolved_world_runtime,
        source_mode=resolved_source_mode,
    )

    if bundle_output_dir is not None:
        if resolved_upstream_source is None:
            raise BenchError(
                f"bundle_output_dir requires a resolved upstream source for {spec.id!r} "
                "(pass upstream_source_path, pinned_archive_url, or set ALK_TAU_BENCH_PATH / ALK_TAU2_BENCH_PATH)"
            )
        from .tau_world_runner import seal_executable_benchmark_bundle
        from .upstream_tau import (
            load_upstream_tau2_domain,
            load_upstream_tau_bench_domain,
        )

        if resolved_upstream_source.repo_kind == "tau_bench":
            domain_bundle: Any = load_upstream_tau_bench_domain(
                resolved_upstream_source,
                "retail" if spec.id == "tau-bench-retail" else "airline",
            )
        else:
            domain_bundle = load_upstream_tau2_domain(
                resolved_upstream_source,
                spec.domain,  # type: ignore[arg-type]
            )
        seal_executable_benchmark_bundle(
            release,
            domain_bundle,
            bundle_output_dir,
            parity_proof=parity_report.to_dict(),
        )

    return release


def assert_rl_training_allowed(release: LockedBenchmarkRelease) -> None:
    """Fail closed when RL training is attempted against a test-only benchmark release."""
    if release.test_only or not release.rl_allowed or release.splits.train == 0:
        raise BenchError(TEST_ONLY_RL_ERROR)


def check_upstream_update(
    benchmark_id: str,
    current_revision: str,
    current_release_id: str,
    *,
    extra_benchmarks: Sequence[BenchmarkSpec] = (),
) -> UpstreamUpdateInfo | None:
    """Check whether a newer upstream revision exists (marking scores non-comparable)."""
    spec = get_public_benchmark(benchmark_id, extra_benchmarks=extra_benchmarks)
    if current_revision == spec.latest_revision:
        return None
    return UpstreamUpdateInfo(
        benchmark_id=spec.id,
        available=True,
        current_revision=current_revision,
        upstream_revision=spec.latest_revision,
        current_release_id=current_release_id,
        not_comparable=True,
        message=(
            f"Upstream update {spec.latest_revision} is available for {spec.name} "
            f"(pinned at {current_revision} in {current_release_id}). "
            "Scores across upstream revisions are not comparable."
        ),
    )


def load_locked_benchmark_release(path: str | Path) -> LockedBenchmarkRelease:
    """Load and digest-verify a sealed ``LockedBenchmarkRelease`` JSON file."""
    target = Path(path).expanduser()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BenchError(
            f"could not read locked benchmark release {target}: {exc}"
        ) from exc
    if not isinstance(raw, Mapping):
        raise BenchError(f"locked benchmark release must be a JSON object: {target}")
    return LockedBenchmarkRelease.from_dict(raw)


# --- Official Benchmark Scorer -------------------------------------------------------


def _classify_trial_outcome(
    task_id: str,
    trial: GraderOutcome | Mapping[str, Any] | bool,
    expected_grader_kind: str,
) -> tuple[Literal["graded", "errored", "ungraded"], bool]:
    """Classify a single trial outcome and strictly verify grader_kind provenance."""
    if isinstance(trial, GraderOutcome):
        if trial.grader_kind != expected_grader_kind:
            raise BenchError(
                f"task {task_id!r} used grader_kind {trial.grader_kind!r}, "
                f"expected locked release grader {expected_grader_kind!r}"
            )
        if bool(trial.details.get("infra_error")) or bool(trial.details.get("errored")):
            return ("errored", False)
        if bool(trial.details.get("ungraded")):
            return ("ungraded", False)
        return ("graded", bool(trial.passed))
    if isinstance(trial, Mapping):
        grader_kind = trial.get("grader_kind")
        if not isinstance(grader_kind, str) or not grader_kind.strip():
            raise BenchError(
                f"task {task_id!r} outcome mapping must specify a non-empty 'grader_kind'"
            )
        if grader_kind.strip() != expected_grader_kind:
            raise BenchError(
                f"task {task_id!r} used grader_kind {grader_kind!r}, "
                f"expected locked release grader {expected_grader_kind!r}"
            )
        details = trial.get("details")
        details_map = details if isinstance(details, Mapping) else {}
        if (
            bool(trial.get("errored"))
            or bool(details_map.get("infra_error"))
            or bool(details_map.get("errored"))
        ):
            return ("errored", False)
        if bool(trial.get("ungraded")) or trial.get("passed") is None:
            return ("ungraded", False)
        return ("graded", bool(trial["passed"]))
    if isinstance(trial, bool):
        return ("graded", trial)
    raise BenchError(
        f"task {task_id!r} trial outcome must be GraderOutcome, mapping, or bool, "
        f"got {type(trial).__name__!r}"
    )


def compute_official_benchmark_score(
    release: LockedBenchmarkRelease,
    task_outcomes: Mapping[
        str,
        Sequence[GraderOutcome | Mapping[str, Any] | bool]
        | GraderOutcome
        | Mapping[str, Any]
        | bool,
    ],
    *,
    repeats: int | None = None,
) -> OfficialBenchmarkScore:
    """Compute official benchmark score (``pass^k`` or ``pass@1``) strictly from the benchmark grader.

    Excludes infra-errored and ungraded trials from score denominators, reports
    ``graded_tasks``, ``errored_trials``, ``ungraded_trials``, and ``grading_status``,
    and returns ``score=None, grading_status="ungraded"`` when no tasks were graded.
    """
    k = repeats if repeats is not None else release.repeats
    if k < 1:
        raise BenchError(f"repeats must be >= 1, got {k}")

    subset_clause = (
        f" ({release.task_selection.subset_label})"
        if release.task_selection.is_subset and release.task_selection.subset_label
        else ""
    )

    if not task_outcomes:
        return OfficialBenchmarkScore(
            benchmark_id=release.benchmark_id,
            benchmark_name=release.benchmark_name,
            release_id=release.release_id,
            upstream_revision=release.upstream_revision,
            grader_kind=release.grader_kind,
            grader_label=release.grader_label,
            metric_name=release.metric_name,
            repeats=k,
            score=None,
            passed=0,
            total=0,
            graded_tasks=0,
            errored_trials=0,
            ungraded_trials=0,
            grading_status="ungraded",
            is_subset=release.task_selection.is_subset,
            subset_label=release.task_selection.subset_label,
            per_task=(),
            note=(
                f"Official {release.benchmark_name} {release.metric_name} (k={k}) "
                f"ungraded: no task outcomes provided{subset_clause}; "
                "independent of Future AGI evaluations."
            ),
        )

    allowed_tasks = set(release.task_selection.selected_task_ids)
    alien_tasks = [tid for tid in task_outcomes if tid not in allowed_tasks]
    if alien_tasks:
        raise BenchError(
            f"task_outcomes contains tasks outside sealed selection: {alien_tasks}"
        )

    ordered_ids = [
        tid for tid in release.task_selection.selected_task_ids if tid in task_outcomes
    ]
    rows: list[TaskScoreRow] = []
    raw_task_scores: list[float] = []

    for tid in ordered_ids:
        raw_entry = task_outcomes[tid]
        trials: Sequence[GraderOutcome | Mapping[str, Any] | bool]
        if isinstance(raw_entry, (GraderOutcome, Mapping, bool)):
            trials = (raw_entry,)
        elif isinstance(raw_entry, Sequence) and not isinstance(
            raw_entry, (str, bytes)
        ):
            trials = raw_entry
        else:
            raise BenchError(
                f"task {tid!r} outcome must be a GraderOutcome, mapping, bool, "
                "or sequence thereof"
            )

        trials_passed = 0
        graded_count = 0
        errored_count = 0
        ungraded_count = 0

        for trial in trials:
            status, did_pass = _classify_trial_outcome(tid, trial, release.grader_kind)
            if status == "errored":
                errored_count += 1
            elif status == "ungraded":
                ungraded_count += 1
            else:
                graded_count += 1
                if did_pass:
                    trials_passed += 1

        if graded_count == 0:
            rows.append(
                TaskScoreRow(
                    task_id=tid,
                    passed=False,
                    trials_passed=0,
                    trials_total=0,
                    task_score=None,
                    grader_kind=release.grader_kind,
                    errored_trials=errored_count,
                    ungraded_trials=ungraded_count,
                    grading_status="ungraded",
                )
            )
            continue

        has_excluded = errored_count > 0 or ungraded_count > 0
        if release.metric_name == "pass^k":
            if graded_count < k:
                if has_excluded:
                    rows.append(
                        TaskScoreRow(
                            task_id=tid,
                            passed=False,
                            trials_passed=trials_passed,
                            trials_total=graded_count,
                            task_score=None,
                            grader_kind=release.grader_kind,
                            errored_trials=errored_count,
                            ungraded_trials=ungraded_count,
                            grading_status="ungraded",
                        )
                    )
                    continue
                raise BenchError(
                    f"task {tid!r} has {graded_count} trials, fewer than required "
                    f"k={k} for pass^k"
                )
            raw_task_score = math.comb(trials_passed, k) / math.comb(graded_count, k)
            task_passed = (
                trials_passed == graded_count
                if graded_count == k
                else trials_passed >= k
            )
        else:
            # Exact unbiased pass@1 mean pass rate c / n; task passes only when
            # all non-errored graded trials pass.
            raw_task_score = trials_passed / graded_count
            task_passed = trials_passed == graded_count

        raw_task_scores.append(raw_task_score)
        row_status: GradingStatus = "partial" if has_excluded else "graded"
        rows.append(
            TaskScoreRow(
                task_id=tid,
                passed=task_passed,
                trials_passed=trials_passed,
                trials_total=graded_count,
                task_score=round(raw_task_score, 6),
                grader_kind=release.grader_kind,
                errored_trials=errored_count,
                ungraded_trials=ungraded_count,
                grading_status=row_status,
            )
        )

    total = len(rows)
    graded_rows = [row for row in rows if row.task_score is not None]
    graded_tasks = len(graded_rows)
    passed = sum(1 for row in graded_rows if row.passed)
    total_errored = sum(row.errored_trials for row in rows)
    total_ungraded = sum(row.ungraded_trials for row in rows)

    if graded_tasks == 0:
        score: float | None = None
        grading_status: GradingStatus = "ungraded"
    else:
        score = round(sum(raw_task_scores) / graded_tasks, 6)
        grading_status = (
            "partial"
            if graded_tasks < total or total_errored > 0 or total_ungraded > 0
            else "graded"
        )

    note = (
        f"Official {release.benchmark_name} {release.metric_name} (k={k}) score "
        f"computed exclusively by {release.grader_label}{subset_clause} "
        f"(status={grading_status}, graded={graded_tasks}/{total}, "
        f"errored_trials={total_errored}, ungraded_trials={total_ungraded}); "
        "independent of Future AGI evaluations. Uses Future AGI simulated user "
        "(not leaderboard-comparable to upstream user simulator runs)."
    )

    return OfficialBenchmarkScore(
        benchmark_id=release.benchmark_id,
        benchmark_name=release.benchmark_name,
        release_id=release.release_id,
        upstream_revision=release.upstream_revision,
        grader_kind=release.grader_kind,
        grader_label=release.grader_label,
        metric_name=release.metric_name,
        repeats=k,
        score=score,
        passed=passed,
        total=total,
        graded_tasks=graded_tasks,
        errored_trials=total_errored,
        ungraded_trials=total_ungraded,
        grading_status=grading_status,
        is_subset=release.task_selection.is_subset,
        subset_label=release.task_selection.subset_label,
        per_task=tuple(rows),
        note=note,
    )


# Pre-Phase-1 built-in benchmarks whose full task sets come from upstream checkouts
# or pinned trajectory fixtures (tracked separately from FineEnvs sealing).
_PRE_FINEENVS_AVAILABLE_BENCHMARK_IDS: frozenset[str] = frozenset(
    {
        "tau-bench-retail",
        "tau-bench-airline",
        "tau2-bench-retail",
        "tau2-bench-airline",
        "tau2-bench-banking-knowledge",
        "bfcl-v3-simple",
        "bfcl-v3-multiple",
        "bfcl-v3-parallel",
        "bfcl-v3-multi-turn",
        "toolbench-g1-g3",
        "reasoning-core-symbolic",
        "gsm8k",
        "math-500",
        "humaneval-plus",
        "mbpp-plus",
        "terminal-bench-2",
        "endless-terminals",
        "ctf-security-bench",
        "swe-bench-verified",
        "swe-rebench-v2",
    }
)
# Legacy entries where upstream_total_tasks records the held-out test set size while
# default_splits.train records a separate upstream train split (pinned by existing tests).
_LEGACY_TEST_ONLY_TOTAL_IDS: frozenset[str] = frozenset(
    {"tau-bench-retail", "gsm8k"}
)
# Pinned sealed release counts and suite digests from the verified 2026-12-17 catalog seal
# (mirrors catalog_manifest.json / rl_catalog_manifest.json). Entries listed here are backed
# by sealed release bundles rather than in-tree fixtures.
_SEALED_CATALOG_BACKED_COUNTS: dict[str, tuple[int, str]] = {
    "smoldataenvs": (
        5250,
        "sha256:fde96f87a0e25efe2a6d4bc78f3524703921e966b82dacdb72df8e75f74875af",
    ),
    "retro-env": (
        78505,
        "sha256:fdf298cd8af64322f5a340e50d9c3f23fc5880ead3161e8f58518f53536a555c",
    ),
    "portsim": (
        105,
        "sha256:f58fb429ad6d238b9ae9feea86fc04cecfddaaed77848a4352bf1973c1141b4e",
    ),
    "airops": (
        70,
        "sha256:0f30cb6e23d7bdfd9404991df89213f0440921fb8622f68c85cce79ea683f8a9",
    ),
    "sarvam_indic_ocr": (
        6908,
        "sha256:05e2524751933396403b9f3e2c89de2813ea38b12bb964e9eef8c0a92bb9055e",
    ),
}


def _resolve_locally_backed_task_count(
    spec: BenchmarkSpec,
    *,
    sealed_manifest_counts: Mapping[str, int] | None = None,
) -> int:
    """Return the number of tasks actually backed on disk for ``spec``."""
    if sealed_manifest_counts and spec.id in sealed_manifest_counts:
        return max(0, int(sealed_manifest_counts[spec.id]))

    if spec.id in _SEALED_CATALOG_BACKED_COUNTS:
        return _SEALED_CATALOG_BACKED_COUNTS[spec.id][0]

    if spec.runner_kind == "stateful_game":
        from .runners.game import StatefulGameRunner

        try:
            runner = StatefulGameRunner(benchmark_id=spec.id)
        except Exception:  # noqa: BLE001
            return 0
        try:
            return len(runner.list_tasks(split=None))
        finally:
            runner.close()

    if spec.runner_kind == "discrete_event_ops":
        from .runners.discrete_event import DiscreteEventOpsRunner

        try:
            runner = DiscreteEventOpsRunner(benchmark_id=spec.id)
        except Exception:  # noqa: BLE001
            return 0
        try:
            return len(runner.list_tasks())
        finally:
            runner.close()

    if spec.runner_kind == "retro_synthesis":
        from .runners.retro import RetroSynthesisRunner

        try:
            runner = RetroSynthesisRunner(benchmark_id=spec.id)
        except Exception:  # noqa: BLE001
            return 0
        try:
            return len(runner.list_tasks())
        finally:
            runner.close()

    if spec.runner_kind == "card_arithmetic":
        from .runners.card_arithmetic import CardArithmeticRunner

        try:
            runner = CardArithmeticRunner(benchmark_id=spec.id)
        except Exception:  # noqa: BLE001
            return 0
        try:
            return len(runner.list_tasks(split=None))
        finally:
            runner.close()

    return 0


def validate_catalog_entry_backed(
    spec: BenchmarkSpec,
    *,
    sealed_manifest_counts: Mapping[str, int] | None = None,
) -> None:
    """Fail closed if a catalog spec claims more tasks than it can actually back (P2-0.1)."""
    if spec.access_status in ("coming_soon", "needs_access"):
        if not spec.access_note or not spec.access_note.strip():
            raise BenchError(
                f"catalog_unbacked_entry: {spec.id!r} has access_status="
                f"{spec.access_status!r} without a non-empty access_note"
            )
        return

    if spec.upstream_total_tasks < 1:
        raise BenchError(
            f"catalog_unbacked_entry: {spec.id!r} has invalid upstream_total_tasks="
            f"{spec.upstream_total_tasks}"
        )

    if spec.id in _LEGACY_TEST_ONLY_TOTAL_IDS:
        if spec.default_splits.test != spec.upstream_total_tasks:
            raise BenchError(
                f"catalog_unbacked_entry: {spec.id!r} test split "
                f"({spec.default_splits.test}) != upstream_total_tasks "
                f"({spec.upstream_total_tasks})"
            )
    else:
        if spec.default_splits.total != spec.upstream_total_tasks:
            raise BenchError(
                f"catalog_unbacked_entry: {spec.id!r} splits total "
                f"({spec.default_splits.train}+{spec.default_splits.test}"
                f"+{spec.default_splits.validation}={spec.default_splits.total}) "
                f"!= upstream_total_tasks ({spec.upstream_total_tasks})"
            )
        if spec.id not in _PRE_FINEENVS_AVAILABLE_BENCHMARK_IDS:
            id_total = len(spec.task_ids()) + len(spec.train_task_ids())
            if id_total > spec.upstream_total_tasks:
                raise BenchError(
                    f"catalog_unbacked_entry: {spec.id!r} task_ids()+train_task_ids() "
                    f"({id_total}) exceeds upstream_total_tasks ({spec.upstream_total_tasks})"
                )

    if spec.id in _PRE_FINEENVS_AVAILABLE_BENCHMARK_IDS:
        return

    backed = _resolve_locally_backed_task_count(
        spec, sealed_manifest_counts=sealed_manifest_counts
    )
    required_backed = (
        _SEALED_CATALOG_BACKED_COUNTS[spec.id][0]
        if spec.id in _SEALED_CATALOG_BACKED_COUNTS
        and not (sealed_manifest_counts and spec.id in sealed_manifest_counts)
        else spec.upstream_total_tasks
    )
    if backed < required_backed:
        raise BenchError(
            f"catalog_unbacked_entry: {spec.id!r} is marked 'available' claiming "
            f"upstream_total_tasks={spec.upstream_total_tasks}, but only {backed} "
            "tasks are backed on disk (mark 'coming_soon' or 'needs_access' until sealed)"
        )


def export_public_benchmark_catalog(
    *,
    extra_benchmarks: Sequence[BenchmarkSpec] = (),
    sealed_manifest_counts: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    """Export ALK's canonical public benchmark catalog as pure JSON data."""
    specs = list_public_benchmarks(extra_benchmarks=extra_benchmarks)
    for spec in specs:
        validate_catalog_entry_backed(
            spec, sealed_manifest_counts=sealed_manifest_counts
        )
    return {
        "schema_version": "futureagi.public-benchmark-catalog.v1",
        "benchmarks": [spec.to_dict() for spec in specs],
    }
