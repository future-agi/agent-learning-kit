"""Candidate discovery and unified-diff splitting for ``alk bench from-repo``."""

from __future__ import annotations

import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from .._errors import BenchError
from ..runners._shell_exec import _run_subprocess_bounded
from ..runners.container_shell import _SAFE_GIT_ARGS

MAX_SOURCE_FILES = 25
MIN_PROBLEM_STATEMENT_CHARS = 10

_CI_ONLY_PREFIXES = (
    ".github/",
    ".circleci/",
    ".gitlab-ci",
    ".travis",
    "docs/",
)
_DIFF_HEADER_RE = re.compile(r"^diff --git a/(.+?) b/(.+?)$", re.MULTILINE)
_NEW_TEST_FUNC_RE = re.compile(r"^\+\s*(?:async\s+)?def\s+test_[A-Za-z0-9_]+\s*\(", re.MULTILINE)


@dataclass(frozen=True)
class RepoCandidate:
    """One discovered fix commit / PR candidate ready for oracle-vs-nop contrast."""

    candidate_id: str
    repo_path: Path
    base_commit: str
    fix_commit: str
    title: str
    problem_statement: str
    source_patch: str
    test_patch: str
    source_files: tuple[str, ...]
    test_files: tuple[str, ...]


def is_test_path(rel_path: str) -> bool:
    """Classify a repo-relative path as a test file using SWE-bench path heuristics."""
    norm = rel_path.replace("\\", "/").strip("/")
    parts = [p.lower() for p in norm.split("/") if p]
    if not parts:
        return False
    fname = parts[-1]
    if any(p in {"test", "tests", "__tests__", "spec", "specs"} for p in parts[:-1]):
        return True
    if fname == "conftest.py":
        return True
    return bool(fname.startswith("test_") or fname.endswith(("_test.py", ".test.py")))


def is_ci_or_doc_path(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/").lstrip("/")
    return any(norm.startswith(prefix) for prefix in _CI_ONLY_PREFIXES)


def split_patch_and_test_patch(
    unified_diff: str,
) -> tuple[str, str, tuple[str, ...], tuple[str, ...]]:
    """Split a unified git diff into ``(source_patch, test_patch, source_files, test_files)``."""
    matches = list(_DIFF_HEADER_RE.finditer(unified_diff))
    if not matches:
        return "", "", (), ()

    source_chunks: list[str] = []
    test_chunks: list[str] = []
    source_files: list[str] = []
    test_files: list[str] = []

    for idx, m in enumerate(matches):
        start = m.start()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(unified_diff)
        chunk = unified_diff[start:end]
        if not chunk.endswith("\n"):
            chunk += "\n"
        rel_path = m.group(2).strip()
        if is_test_path(rel_path):
            test_chunks.append(chunk)
            if rel_path not in test_files:
                test_files.append(rel_path)
        else:
            source_chunks.append(chunk)
            if rel_path not in source_files:
                source_files.append(rel_path)

    return (
        "".join(source_chunks),
        "".join(test_chunks),
        tuple(source_files),
        tuple(test_files),
    )


def _git_bin() -> str:
    git = shutil.which("git")
    if not git:
        raise BenchError("git executable not found on PATH")
    return git


def _run_git(repo_path: Path, args: list[str], *, timeout_seconds: float = 30.0) -> tuple[int, str, str]:
    rc, out, err, timed_out = _run_subprocess_bounded(
        [_git_bin(), *_SAFE_GIT_ARGS, *args],
        cwd=repo_path,
        env={"PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"},
        timeout_seconds=timeout_seconds,
    )
    if timed_out:
        return 124, out, "git command timed out"
    return rc, out, err


def discover_commit_candidates(
    repo_path: Path,
    *,
    ref: str = "HEAD",
    limit: int = 50,
    require_new_test_funcs: bool = False,
) -> tuple[list[RepoCandidate], dict[str, int]]:
    """Inspect local git commits reachable from ``ref`` and return valid candidates + skip histogram."""
    repo = Path(repo_path).expanduser().resolve()
    if not repo.is_dir():
        raise BenchError(f"repository directory does not exist: {repo}")

    skips: dict[str, int] = {}

    def _skip(reason: str) -> None:
        skips[reason] = skips.get(reason, 0) + 1

    rc, log_out, log_err = _run_git(
        repo,
        ["log", f"--max-count={max(1, int(limit))}", "--format=%H%x1f%P%x1f%s%x1f%b%x1e", ref],
    )
    if rc != 0:
        raise BenchError(f"git log failed for {repo} at {ref!r}: {log_err.strip()}")

    candidates: list[RepoCandidate] = []
    for raw_record in log_out.split("\x1e"):
        rec = raw_record.strip("\r\n")
        if not rec:
            continue
        fields = rec.split("\x1f")
        if len(fields) < 4:
            continue
        fix_sha = fields[0].strip()
        parents = [p for p in fields[1].strip().split() if p]
        subject = fields[2].strip()
        body = fields[3].strip()
        if not parents:
            # Root commit has no base commit to contrast against
            _skip("no_files")
            continue
        base_sha = parents[0]

        statement = f"{subject}\n\n{body}".strip() if body else subject
        if len(statement) < MIN_PROBLEM_STATEMENT_CHARS:
            _skip("problem_statement_too_short")
            continue

        rc_diff, diff_out, _ = _run_git(repo, ["diff", f"{base_sha}..{fix_sha}"])
        if rc_diff != 0:
            _skip("diff_fetch_failed")
            continue
        if not diff_out.strip():
            _skip("no_files")
            continue

        src_patch, test_patch, src_files, test_files = split_patch_and_test_patch(diff_out)
        if not src_files and not test_files:
            _skip("no_files")
            continue
        if not src_patch.strip():
            _skip("empty_source_patch")
            continue
        if src_files and all(is_ci_or_doc_path(p) for p in src_files):
            _skip("ci_only_patch")
            continue
        if not test_patch.strip():
            _skip("no_test_patch")
            continue
        if len(src_files) > MAX_SOURCE_FILES:
            _skip("too_many_source_files")
            continue
        if require_new_test_funcs and not _NEW_TEST_FUNC_RE.search(test_patch):
            _skip("no_new_test_funcs")
            continue

        slug_subject = re.sub(r"[^a-z0-9]+", "-", subject.lower()).strip("-")[:32] or "task"
        candidate_id = f"{repo.name}-{fix_sha[:8]}-{slug_subject}"
        candidates.append(
            RepoCandidate(
                candidate_id=candidate_id,
                repo_path=repo,
                base_commit=base_sha,
                fix_commit=fix_sha,
                title=subject,
                problem_statement=statement,
                source_patch=src_patch,
                test_patch=test_patch,
                source_files=src_files,
                test_files=test_files,
            )
        )
    return candidates, skips


__all__ = [
    "MAX_SOURCE_FILES",
    "MIN_PROBLEM_STATEMENT_CHARS",
    "RepoCandidate",
    "discover_commit_candidates",
    "is_ci_or_doc_path",
    "is_test_path",
    "split_patch_and_test_patch",
]
