"""Lean 4 Comparator output classifier, unpack safety checker, and replay trace builder.

Enforces upstream ``openai/math`` Harbor verifier semantics:
- Reward is ``1.0`` iff Comparator exits ``0`` AND ``"Your solution is okay!"`` is in output.
- Missing ``"Building Submission"`` in output yields ``None`` / ``Status.ERRORED`` (grading
  error — NEVER ``0.0``, INV-1), because the trusted challenge or toolchain failed before
  touching the agent's submission.
- Timeout-after-start, OOM (exit 137), out-of-disk, and kernel rejections score ``0.0``.
- Permitted axioms are strictly ``{"propext", "Quot.sound", "Classical.choice"}``.
  There is NO textual grep for ``sorry``: Comparator's Lean kernel axiom check rejects
  ``sorryAx``, ``admit``, sorry-expanding macros, ``native_decide``, and custom axioms.
- Submission unpack accepts only regular ``Submission.lean`` and ``Submission/**.lean``
  files with valid Lean identifier components (UTF-8 only, <= 20,000 files, <= 64 MiB/file,
  <= 768 MiB total, no symlinks, no hardlinks, no FIFOs, no duplicates).
- Emits a structured ``proof_trace`` dict for Platform replay that never includes reference
  proofs.

Portions adapted from FineEnvs 08-math-environments/openai-math (Apache-2.0).
"""

from __future__ import annotations

import os
import re
import stat
import tarfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ....harness.terminal_verdict import Decision, Status

SUCCESS_LINE = "Your solution is okay!"
BUILDING_SUBMISSION_MARKER = "Building Submission"
PERMITTED_AXIOMS: frozenset[str] = frozenset(
    {"propext", "Quot.sound", "Classical.choice"}
)

OOM_MARKERS: tuple[str, ...] = (
    "Lean exited with code 137",
    "Child exited with 137",
)

MAX_FILES = 20_000
MAX_FILE_BYTES = 64 << 20  # 64 MiB
MAX_TOTAL_BYTES = 768 << 20  # 768 MiB
MAX_ARCHIVE_BYTES = MAX_TOTAL_BYTES + (64 << 20)

# Lean identifier component: starts with letter or `_`, continues with letters, digits
# (including Unicode subscripts such as `₁`), `_`, `'`, `!`, `?`.
_COMPONENT = r"[^\W\d][\w'!?]*"
MEMBER_RE = re.compile(rf"^Submission(?:/{_COMPONENT})*\.lean\Z")
MEMBER_DIR_RE = re.compile(rf"^Submission(?:/{_COMPONENT})*/?\Z")

_AXIOM_REJECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsorryAx\b"),
    re.compile(r"not permitted", re.IGNORECASE),
    re.compile(r"unpermitted axiom|disallowed axiom|forbidden axiom", re.IGNORECASE),
    re.compile(r"uses? axiom", re.IGNORECASE),
)


class SubmissionRejected(Exception):
    """The submission archive or files violated unpack safety rules (reward 0.0)."""


class LeanGradingError(Exception):
    """The Lean grading setup broke before grading the submission (reward None / ERRORED)."""


def grade_timeout_seconds(reference_bytes: int) -> int:
    """Upstream openai/math per-task Comparator timeout: min(6h, 3h + 900 * ref_bytes / 1e6)."""
    return int(min(6 * 3600, 3 * 3600 + 900 * max(0, int(reference_bytes)) / 1e6))


def verifier_timeout_seconds(reference_bytes: int) -> int:
    """Upstream Harbor verifier timeout: ``grade_timeout + 900`` seconds."""
    return grade_timeout_seconds(reference_bytes) + 900


def validate_permitted_axioms(
    axioms: Iterable[str],
) -> tuple[bool, tuple[str, ...]]:
    """Verify that every configured axiom is in ``PERMITTED_AXIOMS``.

    Returns ``(all_permitted, disallowed_axioms)``.
    """
    disallowed = tuple(sorted({str(ax) for ax in axioms if str(ax) not in PERMITTED_AXIOMS}))
    return (len(disallowed) == 0), disallowed


def out_of_memory(output: str) -> bool:
    """Detect Lake/Comparator exit-137 OOM kills."""
    return any(marker in output for marker in OOM_MARKERS)


def out_of_disk(output: str) -> bool:
    """Detect ENOSPC / disk exhaustion during Lake builds."""
    return "no space left on device" in output.lower()


def unpack_lean_submission(
    archive_path: Path,
    dest: Path,
    *,
    max_files: int = MAX_FILES,
    max_file_bytes: int = MAX_FILE_BYTES,
    max_total_bytes: int = MAX_TOTAL_BYTES,
) -> dict[str, Any]:
    """Safely unpack a ``submission.tar`` containing only regular ``Submission*.lean`` files.

    Enforces every upstream unpack safety rule:
    - Archive itself must be a regular, non-symlink file within size bounds.
    - Entries must be regular files (no symlinks, hardlinks, FIFOs, devices) matching
      ``Submission.lean`` or ``Submission/**.lean`` (or matching ``Submission/...`` dirs).
    - Limits: ``<= max_files`` files, ``<= max_file_bytes`` per file, ``<= max_total_bytes``
      total bytes, no duplicate paths, valid UTF-8 only, and ``Submission.lean`` must exist.
    """
    try:
        st = archive_path.lstat()
    except FileNotFoundError as exc:
        raise SubmissionRejected(
            "no submission: /workspace/Submission.lean was not found after the agent finished"
        ) from exc

    max_archive_bytes = max_total_bytes + (64 << 20)
    if not stat.S_ISREG(st.st_mode) or archive_path.is_symlink() or st.st_size > max_archive_bytes:
        raise SubmissionRejected("submission archive is not a regular file of acceptable size")

    files: list[str] = []
    total = 0
    try:
        with tarfile.open(archive_path, "r:") as tar:
            for count, member in enumerate(tar):
                if count > max_files * 2:
                    raise SubmissionRejected(f"submission has more than {max_files} entries")
                name = member.name.removeprefix("./")
                if member.isdir():
                    if not MEMBER_DIR_RE.match(name):
                        raise SubmissionRejected(f"unexpected directory in submission: {name!r}")
                    continue
                if not member.isreg():
                    raise SubmissionRejected(
                        f"only regular .lean files are accepted, got {name!r}"
                    )
                if not MEMBER_RE.match(name):
                    raise SubmissionRejected(
                        f"unexpected file in submission: {name!r} "
                        "(only Submission.lean and Submission/**.lean)"
                    )
                if member.size > max_file_bytes:
                    raise SubmissionRejected(
                        f"{name} is larger than {max_file_bytes >> 20} MiB"
                    )
                if len(files) >= max_files:
                    raise SubmissionRejected("submission has too many files")
                extracted = tar.extractfile(member)
                if extracted is None:
                    raise SubmissionRejected(f"unable to read regular entry {name!r}")
                data = extracted.read(max_file_bytes + 1)
                if len(data) > max_file_bytes:
                    raise SubmissionRejected(
                        f"{name} is larger than {max_file_bytes >> 20} MiB"
                    )
                total += len(data)
                if total > max_total_bytes:
                    raise SubmissionRejected("submission is too large")
                try:
                    data.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise SubmissionRejected(f"{name} is not valid UTF-8") from exc

                target = dest / name
                if target.exists():
                    raise SubmissionRejected(f"duplicate entry {name!r}")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                target.chmod(0o644)
                files.append(name)
    except tarfile.TarError as exc:
        raise SubmissionRejected(f"submission archive is unreadable: {exc}") from exc

    if "Submission.lean" not in files:
        raise SubmissionRejected(
            "no submission: /workspace/Submission.lean was not found after the agent finished"
        )

    sub_dir = dest / "Submission"
    if sub_dir.exists():
        for p in [sub_dir, *sub_dir.rglob("*")]:
            if p.is_dir() and not p.is_symlink():
                p.chmod(0o755)

    return {"files": len(files), "bytes": total, "paths": files}


def validate_lean_workspace_submission(
    workspace_dir: Path,
    *,
    max_files: int = MAX_FILES,
    max_file_bytes: int = MAX_FILE_BYTES,
    max_total_bytes: int = MAX_TOTAL_BYTES,
) -> dict[str, Any]:
    """Validate ``Submission.lean`` and ``Submission/**.lean`` directly in a workspace dir.

    Rejects symlinks, non-regular files, invalid module paths, non-UTF-8 files, and size
    overflows without following any symlink.
    """
    root_file = workspace_dir / "Submission.lean"
    if root_file.is_symlink():
        raise SubmissionRejected("Submission.lean is a symlink")
    if not root_file.exists():
        raise SubmissionRejected(
            "no submission: /workspace/Submission.lean was not found after the agent finished"
        )

    candidates: list[tuple[str, Path]] = [("Submission.lean", root_file)]
    sub_dir = workspace_dir / "Submission"
    if sub_dir.is_symlink():
        raise SubmissionRejected("Submission/ is a symlink")
    if sub_dir.exists():
        if not sub_dir.is_dir():
            raise SubmissionRejected("Submission is not a directory")
        for dirpath, dirnames, filenames in os.walk(sub_dir, followlinks=False):
            rel_dir = Path(dirpath).relative_to(workspace_dir).as_posix()
            if not MEMBER_DIR_RE.match(rel_dir):
                raise SubmissionRejected(f"unexpected directory in submission: {rel_dir!r}")
            for dname in dirnames:
                dpath = Path(dirpath) / dname
                if dpath.is_symlink():
                    raise SubmissionRejected(
                        f"symlink not allowed in submission: {dpath.relative_to(workspace_dir).as_posix()!r}"
                    )
            for fname in sorted(filenames):
                fpath = Path(dirpath) / fname
                rel = fpath.relative_to(workspace_dir).as_posix()
                if fpath.is_symlink():
                    raise SubmissionRejected(f"only regular .lean files are accepted, got {rel!r}")
                if not MEMBER_RE.match(rel):
                    raise SubmissionRejected(
                        f"unexpected file in submission: {rel!r} "
                        "(only Submission.lean and Submission/**.lean)"
                    )
                candidates.append((rel, fpath))

    if len(candidates) > max_files:
        raise SubmissionRejected(f"submission has more than {max_files} files")

    total = 0
    paths: list[str] = []
    for rel, fpath in candidates:
        st = fpath.lstat()
        if not stat.S_ISREG(st.st_mode):
            raise SubmissionRejected(f"only regular .lean files are accepted, got {rel!r}")
        if st.st_size > max_file_bytes:
            raise SubmissionRejected(f"{rel} is larger than {max_file_bytes >> 20} MiB")
        total += st.st_size
        if total > max_total_bytes:
            raise SubmissionRejected("submission is too large")
        data = fpath.read_bytes()
        try:
            data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise SubmissionRejected(f"{rel} is not valid UTF-8") from exc
        paths.append(rel)

    return {"files": len(paths), "bytes": total, "paths": paths}


def classify_comparator_output(
    exit_code: int | None,
    output: str,
) -> tuple[float | None, str, str]:
    """Map Comparator's ``(exit_code, output)`` to ``(reward, outcome_kind, reason)``.

    Mirrors upstream ``openai-math/templates/tests/grade.py:classify``:
    - ``1.0`` iff ``exit_code == 0`` and ``"Your solution is okay!"`` in ``output``.
    - ``None`` (grading error, never 0) when ``"Building Submission"`` never appears.
    - ``0.0`` on timeout-after-start, out-of-disk, out-of-memory, or rejection.
    """
    if exit_code == 0 and SUCCESS_LINE in output:
        return (
            1.0,
            "accepted",
            "accepted: statements match, only permitted axioms, kernel replay passed",
        )
    if BUILDING_SUBMISSION_MARKER not in output:
        reason = (
            "timed out before the submission was built"
            if exit_code is None
            else "the trusted Challenge failed to build or export"
        )
        return None, "grading_error", reason
    if exit_code is None:
        return 0.0, "timeout", "timed out while building or checking the submission"

    tail = [
        line
        for line in output.splitlines()
        if line.strip() and "has local changes" not in line
    ][-25:]
    joined_tail = " | ".join(tail)
    if out_of_disk(output):
        return (
            0.0,
            "out_of_disk",
            "rejected: the build ran out of disk space (10 GB) | " + joined_tail[-3000:],
        )
    if out_of_memory(output):
        return (
            0.0,
            "out_of_memory",
            "rejected: the build was killed, most likely out of memory (8 GB) | "
            + joined_tail[-3000:],
        )
    return 0.0, "rejected", "rejected: " + joined_tail[-4000:]


def _infer_axiom_outcome(outcome_kind: str, output: str) -> str:
    """Classify the kernel axiom outcome solely from Comparator's output (never source grep)."""
    if outcome_kind == "accepted":
        return "permitted_only"
    if outcome_kind == "grading_error":
        return "not_reached"
    if any(pat.search(output) for pat in _AXIOM_REJECTION_PATTERNS):
        return "disallowed_axiom"
    return outcome_kind


@dataclass(frozen=True)
class LeanGradeResult:
    """Structured terminal verdict + replay trace for one Lean 4 Comparator grade."""

    decision: Decision
    reward: float | None
    outcome_kind: str
    reason: str
    proof_trace: dict[str, Any]


def grade_lean_comparator_result(
    *,
    exit_code: int | None,
    output: str,
    task_id: str = "",
    challenge_name: str = "",
    permitted_axioms: Sequence[str] = ("propext", "Quot.sound", "Classical.choice"),
    retried_single_thread: bool = False,
    submission_info: Mapping[str, Any] | None = None,
    rejected_reason: str | None = None,
) -> LeanGradeResult:
    """Produce a ``Decision`` and Platform ``proof_trace`` from Comparator's run.

    Never embeds reference proofs in ``proof_trace``; fails closed with ``Status.ERRORED``
    and ``score=None`` if ``permitted_axioms`` contains an unpermitted axiom or if
    Comparator failed before ``Building Submission``.
    """
    axioms_valid, disallowed = validate_permitted_axioms(permitted_axioms)
    if not axioms_valid:
        reason = f"grading error: comparator config allows unpermitted axioms {list(disallowed)}"
        decision = Decision(
            status=Status.ERRORED,
            failure_code="lean_invalid_axiom_config",
            failure_detail=reason,
            score=None,
        )
        trace: dict[str, Any] = {
            "kind": "openai_math_lean",
            "task_id": task_id,
            "challenge": challenge_name,
            "status": decision.status.value,
            "outcome": "grading_error",
            "verdict_line": reason,
            "comparator_exit_code": exit_code,
            "building_submission_reached": False,
            "kernel_replay_passed": False,
            "permitted_axioms": sorted(PERMITTED_AXIOMS),
            "axiom_check_passed": False,
            "axiom_outcome": "invalid_config",
            "retried_single_thread": retried_single_thread,
            "submission_files": int(submission_info.get("files", 0)) if submission_info else 0,
            "submission_bytes": int(submission_info.get("bytes", 0)) if submission_info else 0,
            "failure_code": decision.failure_code,
        }
        return LeanGradeResult(
            decision=decision,
            reward=None,
            outcome_kind="grading_error",
            reason=reason,
            proof_trace=trace,
        )

    if rejected_reason is not None:
        reason = f"rejected: {rejected_reason}"
        decision = Decision(status=Status.FAILED, score=0.0)
        trace = {
            "kind": "openai_math_lean",
            "task_id": task_id,
            "challenge": challenge_name,
            "status": decision.status.value,
            "outcome": "rejected_unpack",
            "verdict_line": reason,
            "comparator_exit_code": None,
            "building_submission_reached": False,
            "kernel_replay_passed": False,
            "permitted_axioms": sorted(PERMITTED_AXIOMS),
            "axiom_check_passed": False,
            "axiom_outcome": "not_reached",
            "retried_single_thread": False,
            "submission_files": 0,
            "submission_bytes": 0,
            "failure_code": None,
        }
        return LeanGradeResult(
            decision=decision,
            reward=0.0,
            outcome_kind="rejected_unpack",
            reason=reason,
            proof_trace=trace,
        )

    reward, outcome_kind, reason = classify_comparator_output(exit_code, output)
    if reward is None:
        decision = Decision(
            status=Status.ERRORED,
            failure_code="lean_grading_error",
            failure_detail=reason,
            score=None,
        )
    elif reward >= 1.0:
        decision = Decision(status=Status.PASSED, score=1.0)
    else:
        decision = Decision(status=Status.FAILED, score=0.0)

    axiom_outcome = _infer_axiom_outcome(outcome_kind, output)
    trace = {
        "kind": "openai_math_lean",
        "task_id": task_id,
        "challenge": challenge_name,
        "status": decision.status.value,
        "outcome": outcome_kind,
        "verdict_line": SUCCESS_LINE if outcome_kind == "accepted" else reason,
        "comparator_exit_code": exit_code,
        "building_submission_reached": BUILDING_SUBMISSION_MARKER in output,
        "kernel_replay_passed": outcome_kind == "accepted",
        "permitted_axioms": sorted(PERMITTED_AXIOMS),
        "axiom_check_passed": outcome_kind == "accepted",
        "axiom_outcome": axiom_outcome,
        "retried_single_thread": retried_single_thread,
        "submission_files": int(submission_info.get("files", 0)) if submission_info else 0,
        "submission_bytes": int(submission_info.get("bytes", 0)) if submission_info else 0,
        "failure_code": decision.failure_code,
    }
    return LeanGradeResult(
        decision=decision,
        reward=reward,
        outcome_kind=outcome_kind,
        reason=reason,
        proof_trace=trace,
    )


__all__ = [
    "BUILDING_SUBMISSION_MARKER",
    "MAX_ARCHIVE_BYTES",
    "MAX_FILES",
    "MAX_FILE_BYTES",
    "MAX_TOTAL_BYTES",
    "MEMBER_DIR_RE",
    "MEMBER_RE",
    "OOM_MARKERS",
    "PERMITTED_AXIOMS",
    "SUCCESS_LINE",
    "LeanGradeResult",
    "LeanGradingError",
    "SubmissionRejected",
    "classify_comparator_output",
    "grade_lean_comparator_result",
    "grade_timeout_seconds",
    "out_of_disk",
    "out_of_memory",
    "unpack_lean_submission",
    "validate_lean_workspace_submission",
    "validate_permitted_axioms",
    "verifier_timeout_seconds",
]
