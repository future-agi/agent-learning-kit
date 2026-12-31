"""Deterministic, LLM-free ``alk bench from-repo`` Harbor task generator & sealer."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Literal

from .._errors import BenchError
from ._contrast import POST_FIX_RUNS, ContrastOutcome, verify_candidate
from ._discover import (
    RepoCandidate,
    discover_commit_candidates,
    is_test_path,
    split_patch_and_test_patch,
)
from ._emit import (
    BENCH_CONTRAST_PROOF_ENGINE,
    emit_harbor_task_bundle,
    seal_emitted_harbor_suite,
)
from ._repair import (
    MAX_REPAIRS_CAP,
    MAX_VERIFIER_TIMEOUT_CAP,
    PROTECTED_PATHS,
    RepairResult,
    assert_repair_path_allowed,
    bounded_deterministic_repair,
)

SKIP_REASONS: frozenset[str] = frozenset(
    {
        "draft",
        "not_merged",
        "no_files",
        "non_bug_pr",
        "no_linked_issue",
        "problem_statement_too_short",
        "diff_fetch_failed",
        "empty_source_patch",
        "no_test_patch",
        "ci_only_patch",
        "no_new_test_funcs",
        "too_many_source_files",
        "oracle_did_not_pass",
        "baseline_did_not_fail",
        "no_fail_to_pass",
        "flaky_only",
        "verifier_timeout_over_cap",
        "repair_exhausted",
        "infra_error",
        "candidate_error",
    }
)


@dataclass(frozen=True)
class RepoTaskRequest:
    repo: str
    out_dir: Path
    ref: str = "HEAD"
    strategy: Literal["pr", "commit", "cve"] = "commit"
    limit: int = 50
    max_repairs: int = 3
    contrast_runs: int = POST_FIX_RUNS
    validation_timeout_seconds: float = 120.0
    require_fail_to_pass: bool = True
    min_fail_to_pass: int = 1
    seal: bool = False
    benchmark_id: str = "repo2rlenv"

    def __post_init__(self) -> None:
        if not str(self.repo or "").strip():
            raise BenchError("repo must be a non-empty local path or URL")
        if self.strategy not in ("pr", "commit", "cve"):
            raise BenchError(f"unsupported strategy {self.strategy!r}")
        if self.max_repairs < 0 or self.max_repairs > MAX_REPAIRS_CAP:
            raise BenchError(
                f"max_repairs must be in 0..{MAX_REPAIRS_CAP}, got {self.max_repairs}"
            )
        if self.validation_timeout_seconds <= 0 or self.validation_timeout_seconds > MAX_VERIFIER_TIMEOUT_CAP:
            raise BenchError(
                f"validation_timeout_seconds must be in (0, {MAX_VERIFIER_TIMEOUT_CAP}]"
            )


@dataclass(frozen=True)
class RepoTaskResult:
    candidates: int
    emitted: int
    skipped: int
    skip_reasons: dict[str, int]
    out_dir: Path
    sealed: dict[str, Any] | None
    emitted_task_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidates": self.candidates,
            "emitted": self.emitted,
            "skipped": self.skipped,
            "skip_reasons": dict(self.skip_reasons),
            "out_dir": str(self.out_dir),
            "sealed": dict(self.sealed) if self.sealed is not None else None,
            "emitted_task_ids": list(self.emitted_task_ids),
        }


def _verify_emitted_oracle_test_sh(task_dir: Path, *, timeout_seconds: float) -> bool:
    """Run the emitted ``tests/test.sh`` once on the oracle repo before accepting a task.

    Drops any candidate whose emitted verifier fails on its own reference fix (e.g., due
    to shared-state mutation across canary/test invocations or incompatible pytest hooks).
    """
    test_sh = task_dir / "tests" / "test.sh"
    patch_file = task_dir / "solution" / "patch.diff"
    env_repo = task_dir / "environment" / "repo"
    if not test_sh.is_file() or not patch_file.is_file() or not env_repo.is_dir():
        return False
    with tempfile.TemporaryDirectory(prefix="alk_from_repo_oracle_check_") as td:
        td_path = Path(td)
        ws = td_path / "ws"
        repo_dst = ws / "repo"
        logs = td_path / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        shutil.copytree(env_repo, repo_dst, symlinks=True)
        apply_proc = subprocess.run(
            ["git", "apply", "--whitespace=nowarn", str(patch_file)],
            cwd=repo_dst,
            capture_output=True,
            text=True,
            timeout=30.0,
        )
        if apply_proc.returncode != 0:
            return False
        env = dict(os.environ)
        env["ALK_VERIFIER_LOG_DIR"] = str(logs)
        env["PYTHON"] = sys.executable
        # R5-P2-1: place both canaries first during oracle admission so stateful F2P tasks
        # fail deterministically instead of leaking past a lucky random canary order.
        # Grading environments NEVER set this variable.
        env["ALK_VERIFIER_CANARY_ORDER"] = "first"
        try:
            proc = subprocess.run(
                ["bash", str(test_sh)],
                cwd=ws,
                env=env,
                capture_output=True,
                text=True,
                timeout=max(10.0, float(timeout_seconds)),
            )
        except (subprocess.TimeoutExpired, OSError):
            return False
        if proc.returncode != 0:
            return False
        reward_txt = logs / "reward.txt"
        reward_json = logs / "reward-details.json"
        if not reward_txt.is_file() or not reward_json.is_file():
            return False
        try:
            reward_val = float(reward_txt.read_text(encoding="utf-8").strip())
            details = json.loads(reward_json.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        return (
            reward_val == 1.0
            and details.get("parse_status") == "ok"
            and details.get("tamper_check") == "passed"
        )


def generate_tasks(request: RepoTaskRequest, *, runner: Any = None) -> RepoTaskResult:
    """Discover candidates, prove oracle-pass/nop-fail contrast, emit Harbor bundles, and optionally seal."""
    out_dir = Path(request.out_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    if request.strategy in ("pr", "cve") and not Path(request.repo).exists():
        raise NotImplementedError(
            f"strategy={request.strategy!r} for remote repositories requires network/API integration; "
            "use strategy='commit' against a local git checkout in v1"
        )

    repo_path = Path(request.repo).expanduser().resolve()
    candidates, skip_reasons = discover_commit_candidates(
        repo_path, ref=request.ref, limit=request.limit
    )

    emitted_ids: list[str] = []
    all_flaky: list[str] = []
    skipped_count = sum(skip_reasons.values())

    for cand in candidates:
        try:
            initial = verify_candidate(
                cand,
                contrast_runs=request.contrast_runs,
                timeout_seconds=request.validation_timeout_seconds,
                min_fail_to_pass=request.min_fail_to_pass if request.require_fail_to_pass else 0,
                runner=runner,
            )
            repaired = bounded_deterministic_repair(
                cand,
                initial,
                max_repairs=request.max_repairs,
                contrast_runs=request.contrast_runs,
                timeout_seconds=request.validation_timeout_seconds,
                min_fail_to_pass=request.min_fail_to_pass if request.require_fail_to_pass else 0,
            )
            final = repaired.outcome
        except Exception:  # noqa: BLE001
            skip_reasons["candidate_error"] = skip_reasons.get("candidate_error", 0) + 1
            skipped_count += 1
            continue

        all_flaky.extend(final.flaky)
        if final.status != "verified":
            reason = final.reason if final.reason in SKIP_REASONS else "repair_exhausted"
            skip_reasons[reason] = skip_reasons.get(reason, 0) + 1
            skipped_count += 1
            continue

        task_dir = emit_harbor_task_bundle(
            cand,
            final,
            out_dir,
            benchmark_id=request.benchmark_id,
            verifier_timeout_seconds=repaired.effective_timeout_seconds,
        )
        # Test-only bypass (FF-6): unit tests that inject a mock `runner` skip the subprocess
        # oracle test.sh check; production callers leave runner=None so every task is verified.
        if runner is None and not _verify_emitted_oracle_test_sh(
            task_dir, timeout_seconds=repaired.effective_timeout_seconds
        ):
            shutil.rmtree(task_dir, ignore_errors=True)
            skip_reasons["oracle_did_not_pass"] = (
                skip_reasons.get("oracle_did_not_pass", 0) + 1
            )
            skipped_count += 1
            continue
        emitted_ids.append(cand.candidate_id)

    sealed_payload: dict[str, Any] | None = None
    if request.seal and emitted_ids:
        sealed_payload = seal_emitted_harbor_suite(
            out_dir,
            benchmark_id=request.benchmark_id,
            contrast_runs=request.contrast_runs,
            flaky_dropped=all_flaky,
        )

    return RepoTaskResult(
        candidates=len(candidates) + sum(v for k, v in skip_reasons.items() if k in {
            "no_files", "problem_statement_too_short", "diff_fetch_failed",
            "empty_source_patch", "no_test_patch", "ci_only_patch",
            "no_new_test_funcs", "too_many_source_files",
        }),
        emitted=len(emitted_ids),
        skipped=skipped_count,
        skip_reasons=skip_reasons,
        out_dir=out_dir,
        sealed=sealed_payload,
        emitted_task_ids=tuple(emitted_ids),
    )


__all__ = [
    "BENCH_CONTRAST_PROOF_ENGINE",
    "MAX_REPAIRS_CAP",
    "MAX_VERIFIER_TIMEOUT_CAP",
    "POST_FIX_RUNS",
    "PROTECTED_PATHS",
    "SKIP_REASONS",
    "ContrastOutcome",
    "RepairResult",
    "RepoCandidate",
    "RepoTaskRequest",
    "RepoTaskResult",
    "assert_repair_path_allowed",
    "bounded_deterministic_repair",
    "discover_commit_candidates",
    "emit_harbor_task_bundle",
    "generate_tasks",
    "is_test_path",
    "seal_emitted_harbor_suite",
    "split_patch_and_test_patch",
    "verify_candidate",
]
