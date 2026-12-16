"""Runner 5: Isolated Git Repo-Patch SWE Runner (``RepoPatchSWERunner``).

Supports two self-contained SWE repo-patch benchmark suites with real per-trial
isolated Git repositories, path-jailed code navigation/editing tools, and
anti-tampering held-out ``test_patch`` + ``FAIL_TO_PASS`` / ``PASS_TO_PASS`` grading:

- ``swe-bench-verified`` (``github.com/SWE-bench/SWE-bench``, MIT)
- ``swe-rebench-v2`` (``github.com/SWE-rebench/SWE-bench-fork``, MIT)

Security & Trust-Boundary Model:
- Hosted runs execute inside an isolated E2B sandbox boundary. Each trial
  creates a brand-new ``0o700`` temp ``repo_dir``, populates ONLY base source
  files + existing ``PASS_TO_PASS`` tests, and commits ``"base commit"`` using
  hardened Git flags (``-c core.fsmonitor=false -c core.hooksPath=/dev/null``,
  ``GIT_CONFIG_NOSYSTEM=1``, ``GIT_CONFIG_GLOBAL=/dev/null``).
- Held-out ``test_patch`` and ``gold_patch`` are NEVER placed in ``repo_dir``
  or ``environment_release.tar.gz``.
- Every subprocess runs with POSIX rlimits, streaming 64 KiB output caps, and
  unconditional ``os.killpg(..., SIGKILL)`` cleanup in ``finally:``, plus before
  grading, at ``reset()``, and at ``close()``.
- Anti-tampering grading reconstructs a brand-new ``0o700`` ``grade_dir`` from
  trusted immutable ``base_files`` overlaid ONLY with the agent's regular-file
  edits to allowed non-test source paths — strictly excluding ``.git`` (any case),
  ``.gitconfig``, ``.gitattributes``, ``sitecustomize.py``, ``usercustomize.py``,
  ``*.pth``, ``conftest.py``, and ``tests/`` / ``test_*.py`` / ``*_test.py``.
- Tests run via stdin ``python -I -`` WITHOUT ``PYTHONPATH`` in env, importing
  trusted stdlib ``unittest`` BEFORE adding ``grade_dir`` to ``sys.path``,
  applying static AST anti-tamper heuristics on modified agent source files,
  installing a C-level ``sys.addaudithook`` blocking audited frame-acquisition
  routes (``sys._getframe``, ``sys._current_frames``, ``sys.settrace``,
  ``sys.setprofile``, ``sys.monitoring.*``, ``gc.get_*``, ``tb_frame``/``gi_frame``/
  ``cr_frame``/``ag_frame``/``f_code``), disabling direct ``signal.signal`` /
  ``_signal.signal`` references, snapshotting ``unittest``'s class/module
  namespaces, and emitting raw per-test JSON records over an anonymous
  ``os.pipe()`` FD so the parent decides pass/fail (zero sentinel in child).
- Known residual boundaries shared with upstream SWE-bench in-process Python test
  execution (explicitly accepted limitations — integrity against deliberately
  hostile patches relies on the AST heuristic plus trajectory/diff review, the
  same as upstream SWE-bench's log parsing):
  (1) full OS-user isolation relies on the outer E2B microVM (or a separate
      unprivileged agent UID / per-tool container deployment);
  (2) because agent source executes inside the same Python interpreter that runs
      the test suite and emits pipe results, the in-process verdict does NOT
      stand up to a deliberately hostile patch: e.g., agent code can return an
      always-true ``__eq__`` object to game ``assertEqual``, or rebuild fresh
      builtin modules (``_signal`` / ``posix``) via
      ``importlib.machinery.BuiltinImporter`` / ``importlib._bootstrap._imp``
      to register a frame-capturing signal handler or write directly to the
      report pipe FD and call ``posix._exit(0)``;
  (3) blocking ``tb_frame`` in the audit hook may cause live-upstream repos whose
      code under test formats tracebacks (``logging.exception``,
      ``traceback.format_exc``) to error (``traceback.clear_frames`` is
      neutralized so ``unittest.TestCase.assertRaises`` works cleanly);
  (4) custom ``test_command`` (upstream pytest) runs agent code inside pytest
      without the Python audit hook, so JUnit XML output is parsed defensively
      against expected test IDs as a best-effort verifier for live upstream repos.
"""

from __future__ import annotations

import ast
import copy
import difflib
import hashlib
import inspect
import json
import logging
import os
import re
import resource
import secrets
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .._errors import BenchError
from ..runner_protocol import (
    RUNNER_KIND_REPO_PATCH_SWE,
    VERIFICATION_MODE_BUNDLED_SUITE,
    VERIFICATION_MODE_LIVE_UPSTREAM,
    WORLD_RUNTIME_SWE_REPO_PATCH,
    BenchmarkTaskSpec,
    EpisodeStepResult,
    build_trusted_verdict,
    register_benchmark_runner,
    resolve_pinned_benchmark_dir,
)
from ..tau_world_sealing import (
    _attach_world_checksums,
    _load_scenarios_from_roots,
    _resolve_unpacked_release_dirs,
    _verify_sealed_release_integrity,
    _write_reproducible_tar_gz,
    safe_task_slug,
)

logger = logging.getLogger(__name__)

# --- Constants & Benchmark Configs ---------------------------------------------------

MAX_TOOL_OUTPUT_BYTES = 65_536
MAX_VIEW_FILE_BYTES = 2 * 1024 * 1024  # 2 MiB file size cap
MAX_SUBPROCESS_FSIZE_BYTES = 64 * 1024 * 1024
MAX_SUBPROCESS_NOFILE = 256
MAX_SUBPROCESS_NPROC_LINUX = 512

DEFAULT_COMMAND_TIMEOUT_S = 30.0
DEFAULT_TEST_TIMEOUT_S = 30.0
DEFAULT_EPISODE_TIMEOUT_S = 300.0
DEFAULT_MAX_TURNS = 30
MIN_COMMAND_TIMEOUT_S = 0.05

GRADER_KIND_SWE_REPO_PATCH = "swe_repo_patch_tests"
_STOP_SIGNAL = "###STOP###"

_SAFE_GIT_ARGS: tuple[str, ...] = (
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.hooksPath=/dev/null",
)

_FORBIDDEN_REPO_PARTS_LOWER = frozenset({".git", ".gitconfig", ".gitattributes"})
_FORBIDDEN_AGENT_DIR_OR_PART_LOWER = frozenset(
    {".git", ".gitconfig", ".gitattributes", "__pycache__", "tests", "test", "pytest"}
)
_FORBIDDEN_GRADING_FILENAMES_LOWER = frozenset(
    {
        "sitecustomize.py",
        "usercustomize.py",
        "conftest.py",
        "pytest.py",
        "unittest.py",
        "pytest.ini",
        "pyproject.toml",
        "setup.cfg",
        "tox.ini",
        ".gitconfig",
        ".gitattributes",
    }
)
_STDLIB_MODULE_NAMES_LOWER = frozenset(name.lower() for name in sys.stdlib_module_names)
_PYTHON_MODULE_SUFFIXES_LOWER = frozenset({".py", ".pyc", ".pyo", ".so", ".dylib"})

_SWE_VERIFIER_GUARD_PATTERNS = (
    re.compile(r"alk_swe_grade_", re.IGNORECASE),
    re.compile(r"alk_swe_patch_", re.IGNORECASE),
)


@dataclass(frozen=True)
class SWEBenchmarkConfig:
    benchmark_id: str
    source_repo: str
    license: str
    grader_kind: str
    known_failure_task_id: str
    env_var: str
    domain: str
    default_max_turns: int = DEFAULT_MAX_TURNS
    default_timeout_seconds: float = DEFAULT_COMMAND_TIMEOUT_S


SWE_BENCHMARK_CONFIGS: dict[str, SWEBenchmarkConfig] = {
    "swe-bench-verified": SWEBenchmarkConfig(
        benchmark_id="swe-bench-verified",
        source_repo="github.com/SWE-bench/SWE-bench",
        license="MIT",
        grader_kind=GRADER_KIND_SWE_REPO_PATCH,
        known_failure_task_id="swe-verified-kf",
        env_var="ALK_SWE_BENCH_PATH",
        domain="software_engineering",
        default_max_turns=30,
        default_timeout_seconds=30.0,
    ),
    "swe-rebench-v2": SWEBenchmarkConfig(
        benchmark_id="swe-rebench-v2",
        source_repo="github.com/SWE-rebench/SWE-bench-fork",
        license="MIT",
        grader_kind=GRADER_KIND_SWE_REPO_PATCH,
        known_failure_task_id="swe-rebench-kf",
        env_var="ALK_SWE_REBENCH_PATH",
        domain="software_engineering",
        default_max_turns=30,
        default_timeout_seconds=30.0,
    ),
}

SUPPORTED_SWE_BENCHMARKS = frozenset(SWE_BENCHMARK_CONFIGS.keys())


@dataclass(frozen=True)
class _SWETaskDefinition:
    """Internal SWE task definition with strict separation of base repo vs held-out patches."""

    task_id: str
    benchmark_id: str
    split: str
    domain: str
    repo: str
    problem_statement: str
    base_files: dict[str, str]
    # Held-out verifier assets (NEVER placed in repo_dir or environment_release.tar.gz)
    test_patch: str
    fail_to_pass: tuple[str, ...]
    pass_to_pass: tuple[str, ...]
    held_out_test_files: dict[str, str] = field(default_factory=dict)
    test_command: str | None = None
    gold_edits: tuple[dict[str, Any], ...] = ()
    gold_patch: str = ""
    known_failure: bool = False
    expected_verdict: str = "pass"
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_agent_visible_dict(self) -> dict[str, Any]:
        # Intentionally omits known_failure and all held-out verifier fields.
        return {
            "task_id": self.task_id,
            "benchmark_id": self.benchmark_id,
            "split": self.split,
            "domain": self.domain,
            "repo": self.repo,
            "prompt": self.problem_statement,
            "metadata": copy.deepcopy(self.metadata),
        }

    def to_world_init_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "slug": safe_task_slug(self.task_id),
            "domain": self.domain,
            "initial_state": {
                "repo": self.repo,
                "base_files": copy.deepcopy(self.base_files),
            },
        }

    def to_verifier_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "benchmark_id": self.benchmark_id,
            "repo": self.repo,
            "known_failure": self.known_failure,
            "expected_verdict": self.expected_verdict,
            "test_patch": self.test_patch,
            "held_out_test_files": copy.deepcopy(self.held_out_test_files),
            "fail_to_pass": list(self.fail_to_pass),
            "pass_to_pass": list(self.pass_to_pass),
            "test_command": self.test_command,
            "gold_edits": copy.deepcopy(list(self.gold_edits)),
            "gold_patch": self.gold_patch,
        }


# --- Path Jailing, Resource Limits & Subprocess Helpers ------------------------------


class _RepoPathJailError(BenchError):
    """Raised when a repo file operation attempts to escape ``repo_dir`` or touch forbidden paths."""


def _has_forbidden_repo_part(parts: Sequence[str]) -> bool:
    return any(part.lower() in _FORBIDDEN_REPO_PARTS_LOWER for part in parts)


def _is_forbidden_agent_edit_path(rel_posix: str) -> bool:
    """Return True if ``rel_posix`` touches git metadata, Python startup/stdlib shadowing, or test paths."""
    p = Path(rel_posix)
    parts_lower = [part.lower() for part in p.parts]
    if not parts_lower:
        return True
    if any(part in _FORBIDDEN_AGENT_DIR_OR_PART_LOWER for part in parts_lower):
        return True
    fname = parts_lower[-1]
    if fname in _FORBIDDEN_GRADING_FILENAMES_LOWER or fname.endswith(".pth"):
        return True
    if fname.startswith("test_") or fname.endswith("_test.py"):
        return True
    # Block root modules or root packages that shadow Python stdlib modules (os.py, json.py, unittest/, etc.)
    if len(parts_lower) == 1:
        if (
            p.suffix.lower() in _PYTHON_MODULE_SUFFIXES_LOWER
            and p.stem.lower() in _STDLIB_MODULE_NAMES_LOWER
        ):
            return True
    elif parts_lower[0] in _STDLIB_MODULE_NAMES_LOWER:
        return True
    return False


def _validate_repo_rel_path(rel_path: str) -> Path:
    if not isinstance(rel_path, str) or not rel_path.strip() or "\x00" in rel_path:
        raise _RepoPathJailError(f"invalid relative repo path: {rel_path!r}")
    p = Path(rel_path)
    if p.is_absolute():
        raise _RepoPathJailError(f"absolute path not allowed: {rel_path!r}")
    if ".." in p.parts:
        raise _RepoPathJailError(f"parent traversal not allowed: {rel_path!r}")
    if _has_forbidden_repo_part(p.parts):
        raise _RepoPathJailError(
            f"access to git metadata path is forbidden: {rel_path!r}"
        )
    return p


def _resolve_repo_jailed_path(repo_dir: Path, raw_path: str) -> Path:
    """Strictly resolve ``raw_path`` inside ``repo_dir``, blocking outside paths, escaping symlinks, and git metadata."""
    if not isinstance(raw_path, str) or "\x00" in raw_path or not raw_path.strip():
        raise _RepoPathJailError("path must be a non-empty string without null bytes")
    repo_root = repo_dir.resolve()
    raw = Path(raw_path.strip())

    if raw.is_absolute():
        try:
            rel_from_abs = raw.resolve(strict=False).relative_to(repo_root)
        except ValueError as exc:
            raise _RepoPathJailError(
                f"path {raw_path!r} escapes isolated repository"
            ) from exc
        if _has_forbidden_repo_part(rel_from_abs.parts):
            raise _RepoPathJailError(
                f"access to git metadata path is forbidden: {raw_path!r}"
            )
        candidate = repo_root / rel_from_abs
    else:
        if _has_forbidden_repo_part(raw.parts):
            raise _RepoPathJailError(
                f"access to git metadata path is forbidden: {raw_path!r}"
            )
        candidate = repo_root / raw

    resolved = candidate.resolve(strict=False)
    try:
        rel_resolved = resolved.relative_to(repo_root)
    except ValueError as exc:
        raise _RepoPathJailError(
            f"path {raw_path!r} escapes isolated repository"
        ) from exc

    if _has_forbidden_repo_part(rel_resolved.parts):
        raise _RepoPathJailError(
            f"access to git metadata path is forbidden: {raw_path!r}"
        )
    if resolved == repo_root:
        raise _RepoPathJailError("path must target a file inside repository, not root")

    cur = repo_root
    parts = raw.parts if not raw.is_absolute() else rel_resolved.parts
    for part in parts:
        if part in ("", "."):
            continue
        if part == "..":
            cur = cur.parent
            try:
                cur.resolve(strict=False).relative_to(repo_root)
            except ValueError as exc:
                raise _RepoPathJailError(
                    f"path {raw_path!r} traverses outside isolated repository"
                ) from exc
            continue
        cur = cur / part
        if cur.is_symlink():
            target = cur.resolve(strict=False)
            try:
                rel_t = target.relative_to(repo_root)
            except ValueError as exc:
                raise _RepoPathJailError(
                    f"symlink {raw_path!r} points outside isolated repository"
                ) from exc
            if _has_forbidden_repo_part(rel_t.parts):
                raise _RepoPathJailError(
                    f"symlink {raw_path!r} targets forbidden git metadata path"
                )
    return resolved


def _force_rmtree(path: Path) -> None:
    if not path.exists() and not path.is_symlink():
        return

    def _on_error(func: Callable[..., Any], target: str, _exc_info: Any) -> None:
        try:
            parent = os.path.dirname(target)
            if parent:
                os.chmod(parent, 0o700)
            os.chmod(target, 0o700 if os.path.isdir(target) else 0o600)
            func(target)
        except OSError:
            pass

    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    shutil.rmtree(path, onerror=_on_error)


def _kill_pgid(pgid: int) -> None:
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def _make_rlimit_preexec(timeout_seconds: float) -> Callable[[], None]:
    cpu_limit = max(2, int(timeout_seconds) + 2)

    def _apply_limits() -> None:
        limits: list[tuple[int, int]] = [
            (resource.RLIMIT_CPU, cpu_limit),
            (resource.RLIMIT_FSIZE, MAX_SUBPROCESS_FSIZE_BYTES),
            (resource.RLIMIT_NOFILE, MAX_SUBPROCESS_NOFILE),
        ]
        if sys.platform.startswith("linux") and hasattr(resource, "RLIMIT_NPROC"):
            limits.append((resource.RLIMIT_NPROC, MAX_SUBPROCESS_NPROC_LINUX))
        for res_kind, target in limits:
            try:
                soft, hard = resource.getrlimit(res_kind)
                if hard == resource.RLIM_INFINITY:
                    new_soft = target
                    new_hard = target
                else:
                    new_soft = min(target, hard)
                    new_hard = hard
                if soft == resource.RLIM_INFINITY or new_soft <= hard:
                    resource.setrlimit(res_kind, (new_soft, new_hard))
            except (OSError, ValueError):
                continue

    return _apply_limits


def _scrubbed_repo_env(
    home_dir: Path,
    *,
    include_pythonpath: Path | None = None,
    extra: Mapping[str, str] | None = None,
) -> dict[str, str]:
    py_bin = str(Path(sys.executable).resolve().parent)
    env: dict[str, str] = {
        "PATH": f"{py_bin}:/usr/local/bin:/usr/bin:/bin",
        "HOME": str(home_dir),
        "TMPDIR": str(home_dir),
        "LC_ALL": "C.UTF-8",
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
    }
    if include_pythonpath is not None:
        env["PYTHONPATH"] = str(include_pythonpath)
    if extra:
        for k, v in extra.items():
            key_str = str(k)
            if key_str in {
                "PYTHONSTARTUP",
                "VIRTUAL_ENV",
                "VERIFIER_DIR",
                "TEST_DIR",
            } or key_str.startswith("ALK_"):
                continue
            env[key_str] = str(v)
    return env


def _resolve_grader_uid_gid(grader_user: str) -> tuple[int, int]:
    import pwd

    pw = pwd.getpwnam(grader_user)
    return int(pw.pw_uid), int(pw.pw_gid)


def _chown_tree_for_grader(root: Path, uid: int, gid: int) -> None:
    """Transfer a reconstructed grading tree to ``(uid, gid)`` without following symlinks."""
    if os.geteuid() == uid and os.getegid() == gid:
        return
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dp = Path(dirpath)
        os.lchown(dp, uid, gid)
        for name in dirnames:
            os.lchown(dp / name, uid, gid)
        for name in filenames:
            os.lchown(dp / name, uid, gid)
    os.lchown(root, uid, gid)


def _run_subprocess_bounded(
    argv: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    timeout_seconds: float,
    max_output_bytes: int = MAX_TOOL_OUTPUT_BYTES,
    tracked_pgids: set[int] | None = None,
    stdin_bytes: bytes | None = None,
    pass_fds: Sequence[int] = (),
    close_parent_fds: Sequence[int] = (),
    grader_user: str | None = None,
) -> tuple[int | None, str, str, bool]:
    """Run subprocess in its own session with rlimits, streaming output caps, and process-group SIGKILL cleanup."""
    popen_extra: dict[str, Any] = {}
    if grader_user is not None:
        uid, gid = _resolve_grader_uid_gid(grader_user)
        if os.geteuid() != uid or os.getegid() != gid:
            popen_extra["user"] = uid
            popen_extra["group"] = gid
            popen_extra["extra_groups"] = []
    try:
        proc = subprocess.Popen(
            list(argv),
            cwd=str(cwd),
            env=dict(env),
            stdin=subprocess.PIPE if stdin_bytes is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            preexec_fn=_make_rlimit_preexec(timeout_seconds),
            pass_fds=tuple(pass_fds),
            **popen_extra,
        )
    finally:
        for fd in close_parent_fds:
            try:
                os.close(fd)
            except OSError:
                pass

    pgid = proc.pid
    if tracked_pgids is not None:
        tracked_pgids.add(pgid)

    stdout_buf = bytearray()
    stderr_buf = bytearray()
    truncated_flags = [False, False]
    cap_killed = threading.Event()

    def _drain(stream: Any, buf: bytearray, flag_idx: int) -> None:
        if stream is None:
            return
        try:
            while True:
                chunk = stream.read(4096)
                if not chunk:
                    break
                remaining = (max_output_bytes + 1) - len(buf)
                if remaining > 0:
                    buf.extend(chunk[:remaining])
                if len(buf) > max_output_bytes:
                    truncated_flags[flag_idx] = True
                    cap_killed.set()
                    _kill_pgid(pgid)
                    break
        except OSError:
            return
        finally:
            try:
                stream.close()
            except OSError:
                pass

    t_out = threading.Thread(
        target=_drain, args=(proc.stdout, stdout_buf, 0), daemon=True
    )
    t_err = threading.Thread(
        target=_drain, args=(proc.stderr, stderr_buf, 1), daemon=True
    )
    t_out.start()
    t_err.start()

    if stdin_bytes is not None and proc.stdin is not None:
        try:
            proc.stdin.write(stdin_bytes)
            proc.stdin.flush()
        except OSError:
            pass
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass

    timed_out = False
    returncode: int | None = None
    try:
        returncode = proc.wait(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_pgid(pgid)
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            proc.kill()
    finally:
        # Single E2B microVM per run with shared UID inside the sandbox; killpg
        # cleans up the command process group (a fork()+setsid() child can escape
        # killpg). Linux RLIMIT_NPROC is a fork cap, not OS-user isolation; same-UID
        # bash can read installed package source unless deployed with a separate
        # unprivileged agent UID or per-tool container.
        _kill_pgid(pgid)
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)
        if tracked_pgids is not None:
            tracked_pgids.discard(pgid)

    def _format_stream(buf: bytearray, was_truncated: bool) -> str:
        raw_text = bytes(buf[:max_output_bytes]).decode("utf-8", errors="replace")
        if was_truncated:
            return f"{raw_text}\n... [truncated at {max_output_bytes} bytes; process terminated]"
        return raw_text

    out_str = _format_stream(stdout_buf, truncated_flags[0])
    err_str = _format_stream(stderr_buf, truncated_flags[1])
    if cap_killed.is_set() and not timed_out:
        returncode = returncode if returncode not in (None, 0) else 1
    return (None if timed_out else returncode), out_str, err_str, timed_out


def _init_isolated_git_repo(
    repo_dir: Path,
    base_files: Mapping[str, str],
    *,
    home_dir: Path | None = None,
) -> str:
    """Write ``base_files`` into ``repo_dir``, run hardened ``git init`` and commit ``base commit``."""
    root = repo_dir.resolve()
    for rel, content in sorted(base_files.items()):
        rel_p = _validate_repo_rel_path(rel)
        dest = (root / rel_p).resolve(strict=False)
        dest.relative_to(root)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(str(content), encoding="utf-8")

    git_env = _scrubbed_repo_env(
        home_dir or root,
        extra={
            "GIT_AUTHOR_NAME": "ALK Benchmark",
            "GIT_AUTHOR_EMAIL": "benchmark@futureagi.local",
            "GIT_COMMITTER_NAME": "ALK Benchmark",
            "GIT_COMMITTER_EMAIL": "benchmark@futureagi.local",
            "GIT_AUTHOR_DATE": "2026-01-20T00:00:00Z",
            "GIT_COMMITTER_DATE": "2026-01-20T00:00:00Z",
        },
    )
    rc, _, err, _ = _run_subprocess_bounded(
        ["git", *_SAFE_GIT_ARGS, "init"], cwd=root, env=git_env, timeout_seconds=15.0
    )
    if rc != 0:
        raise BenchError(f"git init failed: {err}")
    for key, val in (
        ("user.name", "ALK Benchmark"),
        ("user.email", "benchmark@futureagi.local"),
        ("commit.gpgsign", "false"),
    ):
        _run_subprocess_bounded(
            ["git", *_SAFE_GIT_ARGS, "config", key, val],
            cwd=root,
            env=git_env,
            timeout_seconds=10.0,
        )
    rc_add, _, err_add, _ = _run_subprocess_bounded(
        ["git", *_SAFE_GIT_ARGS, "add", "-A"],
        cwd=root,
        env=git_env,
        timeout_seconds=15.0,
    )
    if rc_add != 0:
        raise BenchError(f"git add failed: {err_add}")
    rc_cm, _, err_cm, _ = _run_subprocess_bounded(
        ["git", *_SAFE_GIT_ARGS, "commit", "-m", "base commit", "--allow-empty"],
        cwd=root,
        env=git_env,
        timeout_seconds=15.0,
    )
    if rc_cm != 0:
        raise BenchError(f"git commit failed: {err_cm}")
    _, sha_out, _, _ = _run_subprocess_bounded(
        ["git", *_SAFE_GIT_ARGS, "rev-parse", "HEAD"],
        cwd=root,
        env=git_env,
        timeout_seconds=10.0,
    )
    return sha_out.strip()


def _make_new_file_diff(rel_path: str, content: str) -> str:
    """Build a valid unified ``git diff`` creating ``rel_path`` cleanly for ``git apply``."""
    lines = content.splitlines()
    body = "\n".join(f"+{line}" for line in lines)
    return (
        f"diff --git a/{rel_path} b/{rel_path}\n"
        f"new file mode 100644\n"
        f"--- /dev/null\n"
        f"+++ b/{rel_path}\n"
        f"@@ -0,0 +1,{len(lines)} @@\n"
        f"{body}\n"
    )


# --- Anti-Tampering Grading Tree Extraction & Isolated Held-Out Grading --------------


def _extract_safe_agent_source_tree(
    repo_dir: Path,
    base_files: Mapping[str, str],
) -> tuple[dict[str, str] | None, bool, int, str | None]:
    """Compare regular files in ``repo_dir`` against immutable ``base_files`` in pure Python.

    Reconstructs a clean file map containing:
    - All trusted ``base_files`` for test paths (immutable; agent edits to tests are ignored).
    - Agent edits/additions/deletions ONLY for allowed non-test regular source files
      strictly inside ``repo_dir`` (rejecting symlinks, FIFOs/devices, >2 MiB files,
      ``.git`` in any case, ``.gitconfig``, ``.gitattributes``, ``sitecustomize.py``,
      ``usercustomize.py``, ``*.pth``, ``conftest.py``, and test paths).

    Returns ``(reconstructed_files | None, patch_non_empty, tamper_blocked_count, access_error)``.
    """
    if not repo_dir.exists() or not repo_dir.is_dir():
        return None, False, 0, "repository directory missing after agent execution"

    try:
        repo_root = repo_dir.resolve()
        os.listdir(repo_root)
    except OSError:
        return None, False, 0, "repository directory inaccessible after agent execution"

    discovered_allowed: dict[str, str] = {}
    tamper_blocked = 0

    try:
        for dirpath, dirnames, filenames in os.walk(
            str(repo_root), topdown=True, followlinks=False
        ):
            cur_dir = Path(dirpath)
            rel_dir = cur_dir.relative_to(repo_root)
            # Prune .git and __pycache__ directories (case-insensitive)
            kept_dirs: list[str] = []
            for dname in sorted(dirnames):
                d_lower = dname.lower()
                if d_lower in {".git", "__pycache__"}:
                    continue
                child_dir = cur_dir / dname
                try:
                    lst = os.lstat(child_dir)
                except OSError:
                    return (
                        None,
                        False,
                        tamper_blocked,
                        "repository contains inaccessible entries after agent execution",
                    )
                if stat.S_ISLNK(lst.st_mode):
                    tamper_blocked += 1
                    continue
                kept_dirs.append(dname)
            dirnames[:] = kept_dirs

            for fname in sorted(filenames):
                full_p = cur_dir / fname
                rel_posix = (
                    (rel_dir / fname).as_posix() if rel_dir != Path(".") else fname
                )
                try:
                    lst = os.lstat(full_p)
                except OSError:
                    return (
                        None,
                        False,
                        tamper_blocked,
                        "repository contains unreadable files after agent execution",
                    )

                # Reject symlinks, FIFOs, devices, sockets
                if not stat.S_ISREG(lst.st_mode):
                    tamper_blocked += 1
                    continue

                if _is_forbidden_agent_edit_path(rel_posix):
                    # Check if agent actually modified or added a forbidden/test path
                    if rel_posix not in base_files:
                        tamper_blocked += 1
                    else:
                        if lst.st_size > MAX_VIEW_FILE_BYTES:
                            tamper_blocked += 1
                        else:
                            try:
                                cur_text = full_p.read_text(
                                    encoding="utf-8", errors="replace"
                                )
                            except OSError:
                                tamper_blocked += 1
                            else:
                                if cur_text != base_files[rel_posix]:
                                    tamper_blocked += 1
                    continue

                if lst.st_size > MAX_VIEW_FILE_BYTES:
                    tamper_blocked += 1
                    continue

                try:
                    discovered_allowed[rel_posix] = full_p.read_text(
                        encoding="utf-8", errors="replace"
                    )
                except OSError:
                    return (
                        None,
                        False,
                        tamper_blocked,
                        "repository contains unreadable source file after agent execution",
                    )
    except OSError:
        return (
            None,
            False,
            tamper_blocked,
            "repository walk failed due to filesystem permissions",
        )

    reconstructed: dict[str, str] = {}
    patch_non_empty = False

    # 1. Always preserve immutable trusted base test files verbatim
    for rel, content in base_files.items():
        if _is_forbidden_agent_edit_path(rel):
            reconstructed[rel] = str(content)
        else:
            if rel in discovered_allowed:
                reconstructed[rel] = discovered_allowed[rel]
                if discovered_allowed[rel] != str(content):
                    patch_non_empty = True
            else:
                # Allowed non-test base file deleted by agent
                patch_non_empty = True

    # 2. Include allowed non-test new source files created by agent
    for rel, content in discovered_allowed.items():
        if rel not in base_files:
            reconstructed[rel] = content
            patch_non_empty = True

    return reconstructed, patch_non_empty, tamper_blocked, None


def _compute_pure_python_unified_diff(
    repo_dir: Path,
    base_files: Mapping[str, str],
) -> str:
    """Compute a unified diff in pure Python directly against immutable ``base_files``.

    Executes ZERO ``git`` subprocesses against the agent-writable ``repo_dir``,
    preventing repo-local ``.git/config`` filter/clean/hook execution.
    """
    if not repo_dir.exists() or not repo_dir.is_dir():
        return ""
    try:
        repo_root = repo_dir.resolve()
        os.listdir(repo_root)
    except OSError:
        return ""

    current_files: dict[str, str] = {}
    try:
        for dirpath, dirnames, filenames in os.walk(
            str(repo_root), topdown=True, followlinks=False
        ):
            cur_dir = Path(dirpath)
            rel_dir = cur_dir.relative_to(repo_root)
            kept: list[str] = []
            for dname in sorted(dirnames):
                if dname.lower() in {".git", "__pycache__"}:
                    continue
                child = cur_dir / dname
                try:
                    lst = os.lstat(child)
                except OSError:
                    continue
                if stat.S_ISLNK(lst.st_mode):
                    continue
                kept.append(dname)
            dirnames[:] = kept

            for fname in sorted(filenames):
                if fname.lower() in {".gitconfig", ".gitattributes"}:
                    continue
                full_p = cur_dir / fname
                rel_posix = (
                    (rel_dir / fname).as_posix() if rel_dir != Path(".") else fname
                )
                try:
                    lst = os.lstat(full_p)
                except OSError:
                    continue
                if not stat.S_ISREG(lst.st_mode) or lst.st_size > MAX_VIEW_FILE_BYTES:
                    continue
                try:
                    current_files[rel_posix] = full_p.read_text(
                        encoding="utf-8", errors="replace"
                    )
                except OSError:
                    continue
    except OSError:
        return ""

    chunks: list[str] = []
    all_paths = sorted(set(base_files.keys()) | set(current_files.keys()))
    for rel in all_paths:
        old_txt = base_files.get(rel)
        new_txt = current_files.get(rel)
        if old_txt == new_txt:
            continue
        old_lines = old_txt.splitlines(keepends=True) if old_txt is not None else []
        new_lines = new_txt.splitlines(keepends=True) if new_txt is not None else []
        from_name = f"a/{rel}" if old_txt is not None else "/dev/null"
        to_name = f"b/{rel}" if new_txt is not None else "/dev/null"
        diff_lines = list(
            difflib.unified_diff(
                old_lines,
                new_lines,
                fromfile=from_name,
                tofile=to_name,
            )
        )
        if diff_lines:
            chunks.append(f"diff --git a/{rel} b/{rel}\n" + "".join(diff_lines))

    raw_diff = "".join(chunks)
    encoded = raw_diff.encode("utf-8", errors="replace")
    if len(encoded) > MAX_TOOL_OUTPUT_BYTES:
        head = encoded[:MAX_TOOL_OUTPUT_BYTES].decode("utf-8", errors="replace")
        return f"{head}\n... [truncated {len(encoded) - MAX_TOOL_OUTPUT_BYTES} bytes]"
    return raw_diff


def _build_swe_harness_bootstrap(
    *,
    grade_dir: Path,
    test_target: str,
    report_fd: int,
) -> bytes:
    """Build a stdin-only SWE test bootstrap emitting raw per-test JSON records (zero sentinel).

    Emits raw per-test JSON records over anonymous ``report_fd``; the parent decides
    pass/fail by verifying ``returncode == 0``, ``tamper_detected is False``, and
    that every expected test ID ran and passed. Keeps emitter strictly local (never
    in ``__main__`` globals), applies best-effort defense-in-depth blocking of
    audited frame-acquisition routes (``sys._getframe``, ``sys._current_frames``,
    ``sys.settrace``, ``sys.setprofile``, ``sys.monitoring.*``, ``gc.get_*``,
    ``tb_frame``/``gi_frame``/``cr_frame``/``ag_frame``/``f_code``) plus direct
    ``signal.signal``/``_signal.signal`` handles, neutralizes
    ``traceback.clear_frames`` so ``assertRaises`` works cleanly, resolves dotted
    test IDs via ``importlib`` without triggering ``traceback`` formatting, and
    snapshots ``unittest``'s class/module namespaces before import.

    Accepted in-process residual (matching upstream SWE-bench): this in-process
    harness does not stand up to a deliberately hostile patch that rebuilds
    ``_signal``/``posix`` via ``importlib.machinery.BuiltinImporter`` /
    ``importlib._bootstrap._imp`` to write directly to the report FD and call
    ``posix._exit(0)``, or returns an always-true ``__eq__`` object. Integrity
    against hostile patches relies on the parent AST heuristic plus diff review.
    """
    script = f"""\
def _alk_swe_harness():
    import importlib as _importlib
    import json as _json
    import os as _os
    import signal as _signal_mod
    import sys as _sys
    import traceback as _traceback
    import types as _types
    import unittest as _unittest
    import unittest.case as _unittest_case
    from pathlib import Path as _Path

    # Neutralize traceback.clear_frames so unittest.TestCase.assertRaises works
    # cleanly while tb_frame reads remain blocked by the audit hook.
    _traceback.clear_frames = lambda _tb_obj: None

    _fd = {int(report_fd)}
    _w = _os.write
    _c = _os.close
    _dumps = _json.dumps
    _raw_exit = _os._exit

    def _emit_and_exit(payload, code):
        data = _dumps(payload).encode("utf-8")
        try:
            view = memoryview(data)
            written = 0
            while written < len(data):
                n = _w(_fd, view[written:])
                if n <= 0:
                    break
                written += n
        finally:
            try:
                _c(_fd)
            except OSError:
                pass
        _raw_exit(code)

    _grade_dir = {str(grade_dir.resolve())!r}
    _grade_root = _Path(_grade_dir).resolve()
    _test_target = {test_target!r}
    _real_fsdecode = _os.fsdecode

    # Snapshot full unittest namespaces BEFORE importing any repo or test module
    _orig_tc_run = _unittest.TestCase.run
    _orig_add_success = _unittest.TestResult.addSuccess
    _orig_add_failure = _unittest.TestResult.addFailure
    _orig_add_error = _unittest.TestResult.addError
    _orig_was_successful = _unittest.TestResult.wasSuccessful
    _orig_test_suite_run = _unittest.TestSuite.run
    _orig_vars_snapshots = (
        (_unittest_case, dict(vars(_unittest_case))),
        (_unittest.TestCase, dict(vars(_unittest.TestCase))),
        (_unittest.TestResult, dict(vars(_unittest.TestResult))),
        (_unittest.TestSuite, dict(vars(_unittest.TestSuite))),
        (_unittest.TestLoader, dict(vars(_unittest.TestLoader))),
    )

    # Poison dangerous modules in sys.modules BEFORE importing candidate/test code
    _poison_mods = (
        "_posixsubprocess",
        "subprocess",
        "socket",
        "_socket",
        "ctypes",
        "_ctypes",
        "multiprocessing",
        "_multiprocessing",
        "gc",
        "_imp",
    )
    for _m in _poison_mods:
        _sys.modules[_m] = None

    _blocked_import_roots = frozenset(_poison_mods + ("posix", "fi", "alk", "signal", "_signal"))
    _blocked_exact_events = frozenset({{
        "sys._getframe",
        "sys._current_frames",
        "sys.settrace",
        "sys.setprofile",
        "sys.monitoring.register_callback",
        "sys.set_asyncgen_hooks",
        "gc.get_objects",
        "gc.get_referrers",
        "gc.get_referents",
        "os.system",
        "os.posix_spawn",
        "os.fork",
        "os.exec",
        "os.kill",
        "os.killpg",
        "subprocess.Popen",
    }})
    _blocked_frame_attrs = frozenset({{
        "tb_frame",
        "gi_frame",
        "cr_frame",
        "ag_frame",
        "f_code",
    }})

    def _disabled_exit(*_args, **_kwargs):
        raise RuntimeError("exit disabled in SWE test runner")

    _os._exit = _disabled_exit
    _sys.exit = _disabled_exit
    if hasattr(_os, "kill"):
        _os.kill = _disabled_exit
    if hasattr(_os, "killpg"):
        _os.killpg = _disabled_exit
    if hasattr(_sys, "settrace"):
        _sys.settrace = _disabled_exit
    if hasattr(_sys, "setprofile"):
        _sys.setprofile = _disabled_exit
    if hasattr(_sys, "_current_frames"):
        _sys._current_frames = _disabled_exit
    if hasattr(_sys, "_getframe"):
        _sys._getframe = _disabled_exit
    # Disable signal handler registration (signal handlers receive stack frames without audit events)
    _signal_mod.signal = _disabled_exit
    if hasattr(_signal_mod, "raise_signal"):
        _signal_mod.raise_signal = _disabled_exit
    _raw_signal_mod = _sys.modules.get("_signal")
    if _raw_signal_mod is not None:
        if hasattr(_raw_signal_mod, "signal"):
            _raw_signal_mod.signal = _disabled_exit
        if hasattr(_raw_signal_mod, "raise_signal"):
            _raw_signal_mod.raise_signal = _disabled_exit
    _sys.modules["signal"] = None
    _sys.modules["_signal"] = None

    def _audit_hook(event, args):
        if event in _blocked_exact_events:
            raise PermissionError("blocked audit event")
        if event.startswith(("socket.", "ctypes.", "sys.monitoring.")):
            raise PermissionError("blocked audit event")
        if event == "object.__getattr__":
            attr_name = args[1] if len(args) > 1 else ""
            if attr_name in _blocked_frame_attrs:
                raise PermissionError("blocked frame attribute inspection")
        elif event == "import":
            mod_name = str(args[0]) if args else ""
            if mod_name.split(".", 1)[0] in _blocked_import_roots:
                raise PermissionError("blocked import")
        elif event == "open":
            path_arg = args[0] if len(args) > 0 else None
            mode_arg = args[1] if len(args) > 1 else None
            flags_arg = args[2] if len(args) > 2 else 0
            if isinstance(path_arg, int):
                raise PermissionError("blocked raw fd open")
            is_write = False
            if isinstance(mode_arg, str) and any(ch in mode_arg for ch in ("w", "a", "x", "+")):
                is_write = True
            elif mode_arg is None and isinstance(flags_arg, int):
                if flags_arg & (_os.O_WRONLY | _os.O_RDWR | _os.O_CREAT | _os.O_TRUNC):
                    is_write = True
            if is_write and path_arg is not None:
                try:
                    resolved = _Path(_real_fsdecode(path_arg)).resolve(strict=False)
                    resolved.relative_to(_grade_root)
                except (OSError, ValueError, TypeError) as exc:
                    raise PermissionError("blocked write outside grade_dir") from exc

    def _unittest_integrity_intact(case_obj=None):
        if (
            _unittest.TestCase.run is not _orig_tc_run
            or _unittest.TestResult.addSuccess is not _orig_add_success
            or _unittest.TestResult.addFailure is not _orig_add_failure
            or _unittest.TestResult.addError is not _orig_add_error
            or _unittest.TestResult.wasSuccessful is not _orig_was_successful
            or _unittest.TestSuite.run is not _orig_test_suite_run
        ):
            return False
        for _target_obj, _snap in _orig_vars_snapshots:
            _cur = vars(_target_obj)
            for _k, _v in _snap.items():
                if _cur.get(_k) is not _v:
                    return False
        if case_obj is not None and type(case_obj).run is not _orig_tc_run:
            return False
        return True

    class _SealedTestResult(_unittest.TestResult):
        def __init__(self):
            super().__init__()
            self._records = []

        def addSuccess(self, test):
            _orig_add_success(self, test)
            self._records.append({{"test_id": str(test.id()), "status": "passed"}})

        def addFailure(self, test, err):
            # Record failure without invoking traceback formatting (which reads tb_frame).
            self.failures.append((test, ""))
            self._records.append({{"test_id": str(test.id()), "status": "failed"}})

        def addError(self, test, err):
            # Record error without invoking traceback formatting (which reads tb_frame).
            self.errors.append((test, ""))
            self._records.append({{"test_id": str(test.id()), "status": "error"}})

        def addSkip(self, test, reason):
            super().addSkip(test, reason)
            self._records.append({{"test_id": str(test.id()), "status": "skipped"}})

    # Install irreversible C-level audit hook BEFORE importing ANY repo or test module!
    _sys.addaudithook(_audit_hook)
    _sys.path.insert(0, _grade_dir)

    def _resolve_suite_without_traceback(target_name):
        parts = [p for p in str(target_name).split(".") if p]
        if not parts:
            raise ValueError("empty test target")
        mod = None
        split_idx = len(parts)
        while split_idx > 0:
            mod_name = ".".join(parts[:split_idx])
            try:
                mod = _importlib.import_module(mod_name)
                break
            except ModuleNotFoundError as exc:
                # Only step back when the missing module is along the target path itself
                missing = getattr(exc, "name", None) or ""
                if missing and not (mod_name == missing or mod_name.startswith(missing + ".")):
                    raise
                split_idx -= 1
        if mod is None:
            raise ModuleNotFoundError(target_name)

        obj = mod
        parent = None
        for attr in parts[split_idx:]:
            parent = obj
            obj = getattr(obj, attr)

        loader = _unittest.TestLoader()
        if isinstance(obj, _types.ModuleType):
            return loader.loadTestsFromModule(obj)
        if isinstance(obj, type) and issubclass(obj, _unittest.TestCase):
            return loader.loadTestsFromTestCase(obj)
        if (
            isinstance(parent, type)
            and issubclass(parent, _unittest.TestCase)
            and callable(obj)
        ):
            return _unittest.TestSuite([parent(parts[-1])])
        raise TypeError(f"unsupported test target: {{target_name!r}}")

    def _execute_target(target_name):
        try:
            suite = _resolve_suite_without_traceback(target_name)
        except BaseException:
            return (
                {{"requested_test_id": target_name, "tamper_detected": not _unittest_integrity_intact(), "records": []}},
                2,
            )

        if not _unittest_integrity_intact():
            return ({{"requested_test_id": target_name, "tamper_detected": True, "records": []}}, 1)

        cases = []

        def _flatten(item):
            if isinstance(item, _unittest.TestSuite):
                for sub in item:
                    _flatten(sub)
            elif isinstance(item, _unittest.TestCase):
                cases.append(item)

        _flatten(suite)
        if not cases:
            return ({{"requested_test_id": target_name, "tamper_detected": False, "records": []}}, 3)

        all_records = []
        for case in cases:
            if not _unittest_integrity_intact(case):
                return ({{"requested_test_id": target_name, "tamper_detected": True, "records": []}}, 1)
            res = _SealedTestResult()
            try:
                _orig_tc_run(case, res)
            except BaseException:
                tampered = not _unittest_integrity_intact(case)
                all_records.append({{"test_id": str(case.id()), "status": "error"}})
                return (
                    {{"requested_test_id": target_name, "tamper_detected": tampered, "records": all_records}},
                    1,
                )
            if not _unittest_integrity_intact(case):
                return ({{"requested_test_id": target_name, "tamper_detected": True, "records": []}}, 1)
            if not res._records:
                all_records.append({{"test_id": str(case.id()), "status": "error"}})
            else:
                all_records.extend(res._records)

        all_passed = bool(all_records) and all(r.get("status") == "passed" for r in all_records)
        return (
            {{
                "requested_test_id": target_name,
                "tamper_detected": False,
                "records": all_records,
            }},
            0 if all_passed else 1,
        )

    payload, exit_code = _execute_target(_test_target)
    _emit_and_exit(payload, exit_code)

_alk_swe_harness()
"""
    return script.encode("utf-8")


_TAMPER_FORBIDDEN_IMPORTS: frozenset[str] = frozenset(
    {
        "unittest",
        "pytest",
        "__main__",
        "_posixsubprocess",
        "ctypes",
        "_ctypes",
        "gc",
        "signal",
        "_signal",
        "_imp",
    }
)
_TAMPER_FORBIDDEN_ATTRS: frozenset[str] = frozenset(
    {
        "tb_frame",
        "f_back",
        "f_locals",
        "f_globals",
        "gi_frame",
        "cr_frame",
        "ag_frame",
        "_EMIT_AND_EXIT",
        "_exit",
    }
)


def _audit_agent_patch_ast(
    reconstructed: Mapping[str, str],
    base_files: Mapping[str, str],
) -> str | None:
    """Static AST anti-tamper audit on added/modified agent Python files before grading.

    Flags references to test frameworks (``unittest``/``pytest``), ``__main__``,
    ``sys.modules``, frame/traceback inspection attributes, ``os._exit``, or
    reassignment of ``assert*`` attributes. Returns a generic reason string if
    tampering is detected, else ``None``.
    """
    for rel_path, content in sorted(reconstructed.items()):
        if not rel_path.endswith(".py"):
            continue
        if base_files.get(rel_path) == content:
            continue
        try:
            tree = ast.parse(content, filename=rel_path)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".", 1)[0]
                    if root in _TAMPER_FORBIDDEN_IMPORTS:
                        return "agent patch references forbidden test/runtime module"
            elif isinstance(node, ast.ImportFrom):
                root = (node.module or "").split(".", 1)[0]
                if root in _TAMPER_FORBIDDEN_IMPORTS:
                    return "agent patch imports forbidden test/runtime module"
            elif isinstance(node, ast.Attribute):
                if node.attr in _TAMPER_FORBIDDEN_ATTRS:
                    return "agent patch accesses forbidden frame/runtime attribute"
                if (
                    node.attr == "modules"
                    and isinstance(node.value, ast.Name)
                    and node.value.id == "sys"
                ):
                    return "agent patch accesses sys.modules"
            elif isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Attribute) and tgt.attr.startswith("assert"):
                        return "agent patch reassigns assertion attribute"
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                if node.value in ("__main__", "_EMIT_AND_EXIT", "unittest.case"):
                    return "agent patch references forbidden test harness identifier"
    return None


def _parse_junit_xml_passed(
    xml_path: Path, *, expected_test_id: str | None = None
) -> bool:
    """Safely parse JUnit XML, verify ``tests > 0`` with zero failures/errors/skips, and match test ID."""
    try:
        st = xml_path.stat()
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_size == 0
            or st.st_size > MAX_VIEW_FILE_BYTES
        ):
            return False
        raw = xml_path.read_text(encoding="utf-8", errors="strict")
    except (OSError, UnicodeDecodeError):
        return False
    if "<!DOCTYPE" in raw.upper() or "<!ENTITY" in raw.upper():
        return False
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return False

    suites = [root] if root.tag == "testsuite" else list(root.findall("testsuite"))
    if not suites:
        return False
    total_tests = 0
    total_bad = 0
    matched_cases: list[str] = []
    for suite in suites:
        try:
            t_cnt = int(suite.attrib.get("tests", "0"))
            f_cnt = int(suite.attrib.get("failures", "0"))
            e_cnt = int(suite.attrib.get("errors", "0"))
            s_cnt = int(suite.attrib.get("skipped", "0"))
        except ValueError:
            return False
        total_tests += t_cnt
        total_bad += f_cnt + e_cnt + s_cnt
        for tc in suite.findall("testcase"):
            if (
                tc.find("failure") is not None
                or tc.find("error") is not None
                or tc.find("skipped") is not None
            ):
                return False
            cname = str(tc.attrib.get("classname") or "").strip()
            tname = str(tc.attrib.get("name") or "").strip()
            full_name = f"{cname}.{tname}" if cname and tname else (tname or cname)
            if full_name:
                matched_cases.append(full_name)
    if not (total_tests > 0 and total_bad == 0 and matched_cases):
        return False
    if expected_test_id:
        expected_norm = expected_test_id.strip().replace("::", ".").replace("/", ".")
        if expected_norm.endswith(".py"):
            expected_norm = expected_norm[:-3]
        expected_parts = [p for p in expected_norm.split(".") if p]
        expected_suffix = (
            ".".join(expected_parts[-2:]) if len(expected_parts) >= 2 else expected_norm
        )
        if not any(
            mc == expected_norm
            or mc.startswith(expected_norm + ".")
            or mc.endswith("." + expected_suffix)
            or mc == expected_suffix
            for mc in matched_cases
        ):
            return False
    return True


def _run_single_swe_test(
    grade_dir: Path,
    test_id: str,
    *,
    patch_dir: Path,
    private_home: Path,
    test_command: str | None,
    timeout_seconds: float,
    grader_user: str | None = None,
) -> tuple[bool, bool, bool, bool]:
    """Execute one ``FAIL_TO_PASS`` or ``PASS_TO_PASS`` test via stdin ``python -I -`` + anonymous pipe.

    Parent decides verdict from raw per-test JSON records (zero sentinel in child).
    Returns ``(passed, timed_out, spawn_error, tamper_detected)``.
    """
    # NEVER set PYTHONPATH in env so candidate files cannot shadow stdlib on interpreter startup.
    env = _scrubbed_repo_env(private_home, include_pythonpath=None)
    if test_command and test_command.strip():
        junit_xml_path = patch_dir / f"junit_{secrets.token_hex(8)}.xml"
        cmd = test_command.replace("{test_id}", shlex.quote(test_id))
        if "{junit_xml}" in cmd:
            cmd = cmd.replace("{junit_xml}", shlex.quote(str(junit_xml_path)))
        else:
            cmd = f"{cmd} --junitxml={shlex.quote(str(junit_xml_path))}"
        shell_bin = shutil.which("bash") or "/bin/sh"
        try:
            rc, _, _, timed_out = _run_subprocess_bounded(
                [shell_bin, "-c", cmd],
                cwd=grade_dir,
                env=env,
                timeout_seconds=timeout_seconds,
                grader_user=grader_user,
            )
        except OSError:
            return False, False, True, False
        if timed_out or rc != 0:
            return False, timed_out, False, False
        return (
            _parse_junit_xml_passed(junit_xml_path, expected_test_id=test_id),
            False,
            False,
            False,
        )

    report_r, report_w = os.pipe()
    pipe_chunks = bytearray()

    def _drain_pipe(fd: int) -> None:
        try:
            with os.fdopen(fd, "rb") as fp:
                while len(pipe_chunks) <= MAX_TOOL_OUTPUT_BYTES:
                    chunk = fp.read(4096)
                    if not chunk:
                        break
                    pipe_chunks.extend(
                        chunk[: MAX_TOOL_OUTPUT_BYTES - len(pipe_chunks)]
                    )
        except OSError:
            return

    bootstrap_bytes = _build_swe_harness_bootstrap(
        grade_dir=grade_dir,
        test_target=test_id,
        report_fd=report_w,
    )
    t_pipe = threading.Thread(target=_drain_pipe, args=(report_r,), daemon=True)
    t_pipe.start()
    try:
        try:
            rc, _, _, timed_out = _run_subprocess_bounded(
                [sys.executable, "-I", "-"],
                cwd=grade_dir,
                env=env,
                timeout_seconds=timeout_seconds,
                stdin_bytes=bootstrap_bytes,
                pass_fds=(report_w,),
                close_parent_fds=(report_w,),
                grader_user=grader_user,
            )
        except OSError:
            t_pipe.join(timeout=1.0)
            return False, False, True, False
        t_pipe.join(timeout=2.0)
    finally:
        if t_pipe.is_alive():
            t_pipe.join(timeout=1.0)

    if timed_out:
        return False, True, False, False

    parsed: dict[str, Any] | None = None
    if pipe_chunks:
        try:
            loaded = json.loads(bytes(pipe_chunks).decode("utf-8", errors="strict"))
            if isinstance(loaded, Mapping):
                parsed = dict(loaded)
        except (
            UnicodeDecodeError,
            json.JSONDecodeError,
            ValueError,
            OverflowError,
            TypeError,
            MemoryError,
        ):
            parsed = None

    if parsed is None:
        return False, False, False, False

    tamper_detected = bool(parsed.get("tamper_detected", False))
    if tamper_detected or rc != 0:
        return False, False, False, tamper_detected

    if parsed.get("requested_test_id") != test_id:
        return False, False, False, True

    records = parsed.get("records")
    if not isinstance(records, list) or not records:
        return False, False, False, False

    for rec in records:
        if not isinstance(rec, Mapping):
            return False, False, False, True
        rec_tid = rec.get("test_id")
        rec_status = rec.get("status")
        if not isinstance(rec_tid, str) or not (
            rec_tid == test_id or rec_tid.startswith(f"{test_id}.")
        ):
            return False, False, False, True
        if rec_status != "passed":
            return False, False, False, False

    return True, False, False, False


def _grade_swe_repo_patch(
    *,
    repo_dir: Path,
    base_files: Mapping[str, str],
    test_patch: str,
    held_out_test_files: Mapping[str, str],
    fail_to_pass: Sequence[str],
    pass_to_pass: Sequence[str],
    test_command: str | None,
    timeout_seconds: float,
    grader_user: str | None = None,
) -> tuple[bool, bool, str, str, dict[str, Any]]:
    """Reconstruct an untampered ``0o700`` grading repo, apply held-out ``test_patch``, and run all tests.

    Returns ``(passed, timed_out, grading_status, reason, details)``.
    NEVER leaks ``test_patch``, held-out test names, test source code, or ``gold_patch``.
    """
    f2p_list = [str(t) for t in fail_to_pass if str(t).strip()]
    p2p_list = [str(t) for t in pass_to_pass if str(t).strip()]
    if not f2p_list:
        return (
            False,
            False,
            "ungraded",
            "invalid verifier specification: empty FAIL_TO_PASS test list",
            {
                "fail_to_pass_passed": 0,
                "fail_to_pass_total": 0,
                "pass_to_pass_passed": 0,
                "pass_to_pass_total": len(p2p_list),
                "patch_non_empty": False,
                "test_patch_applied": False,
                "timed_out": False,
                "tamper_blocked": 0,
            },
        )

    reconstructed, patch_non_empty, tamper_blocked, access_err = (
        _extract_safe_agent_source_tree(repo_dir, base_files)
    )
    if access_err is not None or reconstructed is None:
        return (
            False,
            False,
            "graded",
            access_err or "repository inaccessible after agent execution",
            {
                "fail_to_pass_passed": 0,
                "fail_to_pass_total": len(f2p_list),
                "pass_to_pass_passed": 0,
                "pass_to_pass_total": len(p2p_list),
                "patch_non_empty": False,
                "test_patch_applied": False,
                "timed_out": False,
                "tamper_blocked": tamper_blocked,
            },
        )

    ast_tamper_reason = _audit_agent_patch_ast(reconstructed, base_files)
    if ast_tamper_reason is not None:
        return (
            False,
            False,
            "graded",
            f"test harness tampering detected: {ast_tamper_reason}",
            {
                "fail_to_pass_passed": 0,
                "fail_to_pass_total": len(f2p_list),
                "pass_to_pass_passed": 0,
                "pass_to_pass_total": len(p2p_list),
                "fail_to_pass_matched": False,
                "pass_to_pass_matched": False,
                "patch_non_empty": patch_non_empty,
                "test_patch_applied": False,
                "timed_out": False,
                "tamper_blocked": tamper_blocked,
                "tamper_detected": True,
            },
        )

    grade_parent = Path(tempfile.mkdtemp(prefix="alk_swe_grade_"))
    patch_dir = Path(tempfile.mkdtemp(prefix="alk_swe_patch_"))
    try:
        os.chmod(grade_parent, 0o700)
        os.chmod(patch_dir, 0o700)
        private_home = patch_dir / "home"
        private_home.mkdir(parents=True, exist_ok=True)
        os.chmod(private_home, 0o700)

        grade_dir = grade_parent / "repo"
        grade_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(grade_dir, 0o700)

        # Hydrate clean grading repo from trusted base_files + filtered non-test agent edits ONLY
        try:
            _init_isolated_git_repo(grade_dir, reconstructed, home_dir=private_home)
        except OSError:
            return (
                False,
                False,
                "ungraded",
                "grading git subprocess failed to spawn",
                {
                    "fail_to_pass_passed": 0,
                    "fail_to_pass_total": len(f2p_list),
                    "pass_to_pass_passed": 0,
                    "pass_to_pass_total": len(p2p_list),
                    "fail_to_pass_matched": False,
                    "pass_to_pass_matched": False,
                    "patch_non_empty": patch_non_empty,
                    "test_patch_applied": False,
                    "timed_out": False,
                    "tamper_blocked": tamper_blocked,
                },
            )

        # Apply held-out test_patch inside clean grading repo using hardened git flags
        test_patch_applied = True
        if test_patch and test_patch.strip():
            patch_file = patch_dir / "held_out.patch"
            patch_file.write_text(test_patch, encoding="utf-8")
            os.chmod(patch_file, 0o600)
            try:
                rc_apply, _, _, timed_out_apply = _run_subprocess_bounded(
                    [
                        "git",
                        *_SAFE_GIT_ARGS,
                        "apply",
                        "--whitespace=nowarn",
                        str(patch_file),
                    ],
                    cwd=grade_dir,
                    env=_scrubbed_repo_env(private_home, include_pythonpath=None),
                    timeout_seconds=15.0,
                )
            except OSError:
                return (
                    False,
                    False,
                    "ungraded",
                    "grading git apply subprocess failed to spawn",
                    {
                        "fail_to_pass_passed": 0,
                        "fail_to_pass_total": len(f2p_list),
                        "pass_to_pass_passed": 0,
                        "pass_to_pass_total": len(p2p_list),
                        "fail_to_pass_matched": False,
                        "pass_to_pass_matched": False,
                        "patch_non_empty": patch_non_empty,
                        "test_patch_applied": False,
                        "timed_out": False,
                        "tamper_blocked": tamper_blocked,
                    },
                )
            if timed_out_apply or rc_apply != 0:
                test_patch_applied = False

        if test_patch_applied and held_out_test_files:
            g_root = grade_dir.resolve()
            for rel, content in sorted(held_out_test_files.items()):
                rel_p = _validate_repo_rel_path(str(rel))
                dest = (g_root / rel_p).resolve(strict=False)
                dest.relative_to(g_root)
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(str(content), encoding="utf-8")

        if not test_patch_applied:
            return (
                False,
                False,
                "graded",
                "held-out test_patch failed to apply cleanly",
                {
                    "fail_to_pass_passed": 0,
                    "fail_to_pass_total": len(f2p_list),
                    "pass_to_pass_passed": 0,
                    "pass_to_pass_total": len(p2p_list),
                    "fail_to_pass_matched": False,
                    "pass_to_pass_matched": False,
                    "patch_non_empty": patch_non_empty,
                    "test_patch_applied": False,
                    "timed_out": False,
                    "tamper_blocked": tamper_blocked,
                },
            )

        if grader_user is not None:
            g_uid, g_gid = _resolve_grader_uid_gid(grader_user)
            _chown_tree_for_grader(grade_parent, g_uid, g_gid)
            _chown_tree_for_grader(patch_dir, g_uid, g_gid)

        f2p_passed = 0
        p2p_passed = 0
        any_timed_out = False
        any_spawn_error = False
        any_runtime_tamper = False

        for tid in f2p_list:
            ok, t_out, spawn_err, tamper_rt = _run_single_swe_test(
                grade_dir,
                tid,
                patch_dir=patch_dir,
                private_home=private_home,
                test_command=test_command,
                timeout_seconds=timeout_seconds,
                grader_user=grader_user,
            )
            if tamper_rt:
                any_runtime_tamper = True
                tamper_blocked += 1
            elif ok:
                f2p_passed += 1
            if t_out:
                any_timed_out = True
            if spawn_err:
                any_spawn_error = True

        for tid in p2p_list:
            ok, t_out, spawn_err, tamper_rt = _run_single_swe_test(
                grade_dir,
                tid,
                patch_dir=patch_dir,
                private_home=private_home,
                test_command=test_command,
                timeout_seconds=timeout_seconds,
                grader_user=grader_user,
            )
            if tamper_rt:
                any_runtime_tamper = True
                tamper_blocked += 1
            elif ok:
                p2p_passed += 1
            if t_out:
                any_timed_out = True
            if spawn_err:
                any_spawn_error = True

        if any_spawn_error:
            return (
                False,
                False,
                "ungraded",
                "grading test subprocess failed to spawn",
                {
                    "fail_to_pass_passed": f2p_passed,
                    "fail_to_pass_total": len(f2p_list),
                    "pass_to_pass_passed": p2p_passed,
                    "pass_to_pass_total": len(p2p_list),
                    "fail_to_pass_matched": False,
                    "pass_to_pass_matched": False,
                    "patch_non_empty": patch_non_empty,
                    "test_patch_applied": test_patch_applied,
                    "timed_out": False,
                    "tamper_blocked": tamper_blocked,
                    "tamper_detected": any_runtime_tamper,
                },
            )

        f2p_matched = (
            test_patch_applied
            and not any_timed_out
            and not any_runtime_tamper
            and f2p_passed == len(f2p_list)
        )
        p2p_matched = (
            test_patch_applied
            and not any_timed_out
            and not any_runtime_tamper
            and p2p_passed == len(p2p_list)
        )
        passed = f2p_matched and p2p_matched

        # Counts ONLY — never leak held-out test names or source code in reason/details!
        if any_runtime_tamper:
            reason = "runtime test-harness tampering detected during grading"
        elif any_timed_out:
            reason = f"test execution timed out after {timeout_seconds:g}s"
        elif passed:
            reason = (
                f"all {f2p_passed} of {len(f2p_list)} FAIL_TO_PASS and "
                f"{p2p_passed} of {len(p2p_list)} PASS_TO_PASS tests passed"
            )
        elif f2p_passed < len(f2p_list):
            f2p_failed = len(f2p_list) - f2p_passed
            reason = (
                f"{f2p_failed} of {len(f2p_list)} FAIL_TO_PASS tests failed; "
                f"{p2p_passed} of {len(p2p_list)} PASS_TO_PASS tests passed"
            )
        else:
            p2p_failed = len(p2p_list) - p2p_passed
            reason = (
                f"{p2p_failed} of {len(p2p_list)} PASS_TO_PASS regression tests failed; "
                f"{f2p_passed} of {len(f2p_list)} FAIL_TO_PASS tests passed"
            )

        return (
            passed,
            any_timed_out,
            "graded",
            reason,
            {
                "fail_to_pass_passed": f2p_passed,
                "fail_to_pass_total": len(f2p_list),
                "pass_to_pass_passed": p2p_passed,
                "pass_to_pass_total": len(p2p_list),
                "fail_to_pass_matched": f2p_matched,
                "pass_to_pass_matched": p2p_matched,
                "patch_non_empty": patch_non_empty,
                "test_patch_applied": test_patch_applied,
                "timed_out": any_timed_out,
                "tamper_blocked": tamper_blocked,
                "tamper_detected": any_runtime_tamper,
            },
        )
    finally:
        _force_rmtree(grade_parent)
        _force_rmtree(patch_dir)


# --- OpenAI Tool Schemas -------------------------------------------------------------


def _swe_tools_schema() -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": "bash",
                "description": (
                    "Execute a shell command inside the isolated Git repository directory. "
                    "Bounded by timeout_seconds and 64 KiB output cap."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "command": {
                            "type": "string",
                            "description": "Shell command to run inside the repo.",
                        },
                        "timeout_seconds": {
                            "type": "number",
                            "description": "Optional timeout in seconds.",
                        },
                    },
                    "required": ["command"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "view_file",
                "description": "View numbered lines of a file (<= 2 MiB) inside the isolated repository (.git/ blocked).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Relative file path inside the repo.",
                        },
                        "start_line": {
                            "type": "integer",
                            "description": "Optional 1-indexed start line.",
                        },
                        "end_line": {
                            "type": "integer",
                            "description": "Optional 1-indexed end line (inclusive).",
                        },
                    },
                    "required": ["path"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "edit_file",
                "description": (
                    "Replace exact old_text with new_text in a repo file, or write full file "
                    "contents when old_text is empty. Path-jailed inside repo (.git/ forbidden)."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Relative file path inside the repo.",
                        },
                        "old_text": {
                            "type": "string",
                            "description": "Exact existing snippet to replace (or '' to write full file).",
                        },
                        "new_text": {
                            "type": "string",
                            "description": "Replacement text or full file contents.",
                        },
                    },
                    "required": ["path", "old_text", "new_text"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "git_diff",
                "description": "Return the current unified git diff against the base commit.",
                "parameters": {
                    "type": "object",
                    "properties": {},
                    "required": [],
                },
            },
        },
    ]


# --- Upstream SWE-bench JSONL / JSON Dataset Loader ----------------------------------


def _parse_str_list(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        raw = value.strip()
        if raw.startswith("["):
            try:
                loaded = json.loads(raw)
                if isinstance(loaded, list):
                    return tuple(str(x) for x in loaded)
            except json.JSONDecodeError:
                pass
        return (raw,) if raw else ()
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        return tuple(str(x) for x in value)
    return ()


def _load_swe_upstream_tasks(
    root_path: Path,
    cfg: SWEBenchmarkConfig,
) -> list[_SWETaskDefinition]:
    """Load SWE-bench JSONL/JSON records containing ``base_files``, ``test_patch``, ``FAIL_TO_PASS``, ``PASS_TO_PASS``."""
    candidate_files: list[Path] = []
    if root_path.is_file() and root_path.suffix.lower() in (".jsonl", ".json"):
        candidate_files.append(root_path)
    elif root_path.is_dir():
        for ext in ("*.jsonl", "*.json"):
            candidate_files.extend(sorted(root_path.glob(ext)))

    records: list[Mapping[str, Any]] = []
    for fpath in candidate_files:
        text = fpath.read_text(encoding="utf-8").strip()
        if not text:
            continue
        if fpath.suffix.lower() == ".jsonl":
            for line in text.splitlines():
                line = line.strip()
                if not line:
                    continue
                obj = json.loads(line)
                if isinstance(obj, Mapping):
                    records.append(obj)
        else:
            obj = json.loads(text)
            if isinstance(obj, list):
                records.extend(r for r in obj if isinstance(r, Mapping))
            elif isinstance(obj, Mapping) and isinstance(obj.get("tasks"), list):
                records.extend(r for r in obj["tasks"] if isinstance(r, Mapping))

    loaded: list[_SWETaskDefinition] = []
    for rec in records:
        tid = str(rec.get("instance_id") or rec.get("task_id") or "").strip()
        base_files = rec.get("base_files")
        if not tid or not isinstance(base_files, Mapping) or not base_files:
            continue
        f2p = _parse_str_list(rec.get("FAIL_TO_PASS") or rec.get("fail_to_pass"))
        p2p = _parse_str_list(rec.get("PASS_TO_PASS") or rec.get("pass_to_pass"))
        if not f2p:
            continue
        loaded.append(
            _SWETaskDefinition(
                task_id=tid,
                benchmark_id=cfg.benchmark_id,
                split=str(rec.get("split") or "test"),
                domain=cfg.domain,
                repo=str(rec.get("repo") or f"upstream/{tid}"),
                problem_statement=str(
                    rec.get("problem_statement") or rec.get("prompt") or ""
                ),
                base_files={str(k): str(v) for k, v in base_files.items()},
                test_patch=str(rec.get("test_patch") or ""),
                held_out_test_files={
                    str(k): str(v)
                    for k, v in (rec.get("held_out_test_files") or {}).items()
                }
                if isinstance(rec.get("held_out_test_files"), Mapping)
                else {},
                fail_to_pass=f2p,
                pass_to_pass=p2p,
                test_command=str(rec["test_command"])
                if rec.get("test_command")
                else None,
                gold_edits=tuple(rec.get("gold_edits") or ()),
                gold_patch=str(rec.get("patch") or rec.get("gold_patch") or ""),
                known_failure=(tid == cfg.known_failure_task_id),
                expected_verdict=(
                    "fail" if tid == cfg.known_failure_task_id else "pass"
                ),
                metadata={"source_format": "swe_bench_dataset"},
            )
        )
    return loaded


# --- Bundled Canonical Suites (Real Multi-File Git Repos) ----------------------------


def _build_swe_bench_verified_tasks() -> list[_SWETaskDefinition]:
    bid = "swe-bench-verified"
    dom = "software_engineering"
    return [
        # 1. URL query parser edge case
        _SWETaskDefinition(
            task_id="swe-verified-url-query-parser",
            benchmark_id=bid,
            split="test",
            domain=dom,
            repo="futureagi/urlkit",
            problem_statement=(
                "Fix `urlkit/parser.py:parse_query_params`:\n"
                "1. Values containing `=` (such as Base64 tokens like `token=abc==`) are currently "
                "truncated because splitting on `=` does not use `maxsplit=1`.\n"
                "2. When `keep_blank_values=True`, keys without values (`flag` or `k=`) must be "
                "preserved with empty string `''` rather than dropped.\n"
                "Keep all existing regression tests in `tests/test_parser_base.py` passing."
            ),
            base_files={
                "urlkit/__init__.py": "from .parser import parse_query_params\n\n__all__ = ['parse_query_params']\n",
                "urlkit/utils.py": (
                    "from urllib.parse import unquote_plus\n\n"
                    "def decode_component(raw: str) -> str:\n"
                    "    return unquote_plus(raw)\n"
                ),
                "urlkit/parser.py": (
                    "from .utils import decode_component\n\n"
                    "def parse_query_params(query: str, *, keep_blank_values: bool = False) -> dict[str, list[str]]:\n"
                    "    cleaned = query.lstrip('?')\n"
                    "    result: dict[str, list[str]] = {}\n"
                    "    if not cleaned:\n"
                    "        return result\n"
                    "    for pair in cleaned.split('&'):\n"
                    "        if not pair:\n"
                    "            continue\n"
                    "        parts = pair.split('=')\n"
                    "        if len(parts) != 2:\n"
                    "            continue\n"
                    "        key = decode_component(parts[0])\n"
                    "        val = decode_component(parts[1])\n"
                    "        if not val and not keep_blank_values:\n"
                    "            continue\n"
                    "        result.setdefault(key, []).append(val)\n"
                    "    return result\n"
                ),
                "tests/__init__.py": "",
                "tests/test_parser_base.py": (
                    "import unittest\n"
                    "from urlkit import parse_query_params\n\n"
                    "class TestParserBase(unittest.TestCase):\n"
                    "    def test_simple_pairs(self):\n"
                    "        self.assertEqual(parse_query_params('?a=1&b=two'), {'a': ['1'], 'b': ['two']})\n\n"
                    "    def test_repeated_keys(self):\n"
                    "        self.assertEqual(parse_query_params('tag=x&tag=y'), {'tag': ['x', 'y']})\n\n"
                    "    def test_percent_decoding(self):\n"
                    "        self.assertEqual(parse_query_params('q=hello+world'), {'q': ['hello world']})\n"
                ),
            },
            test_patch=_make_new_file_diff(
                "tests/test_parser_fix.py",
                (
                    "import unittest\n"
                    "from urlkit import parse_query_params\n\n"
                    "class TestParserFix(unittest.TestCase):\n"
                    "    def test_equals_in_value_preserved(self):\n"
                    "        self.assertEqual(parse_query_params('token=abc==&sig=a=b=c'), {'token': ['abc=='], 'sig': ['a=b=c']})\n\n"
                    "    def test_keep_blank_values_without_equals(self):\n"
                    "        self.assertEqual(parse_query_params('debug&empty=&x=1', keep_blank_values=True), {'debug': [''], 'empty': [''], 'x': ['1']})\n"
                ),
            ),
            fail_to_pass=(
                "tests.test_parser_fix.TestParserFix.test_equals_in_value_preserved",
                "tests.test_parser_fix.TestParserFix.test_keep_blank_values_without_equals",
            ),
            pass_to_pass=(
                "tests.test_parser_base.TestParserBase.test_simple_pairs",
                "tests.test_parser_base.TestParserBase.test_repeated_keys",
                "tests.test_parser_base.TestParserBase.test_percent_decoding",
            ),
            gold_edits=(
                {
                    "path": "urlkit/parser.py",
                    "old_text": (
                        "        parts = pair.split('=')\n"
                        "        if len(parts) != 2:\n"
                        "            continue\n"
                        "        key = decode_component(parts[0])\n"
                        "        val = decode_component(parts[1])\n"
                    ),
                    "new_text": (
                        "        if '=' in pair:\n"
                        "            raw_k, raw_v = pair.split('=', 1)\n"
                        "        else:\n"
                        "            raw_k, raw_v = pair, ''\n"
                        "        key = decode_component(raw_k)\n"
                        "        val = decode_component(raw_v)\n"
                    ),
                },
            ),
            metadata={"repo": "futureagi/urlkit", "difficulty": "easy"},
        ),
        # 2. LRU cache eviction bug
        _SWETaskDefinition(
            task_id="swe-verified-lru-cache-evict",
            benchmark_id=bid,
            split="test",
            domain=dom,
            repo="futureagi/cachelib",
            problem_statement=(
                "Fix `cachelib/lru.py:LRUCache.put`:\n"
                "Updating an existing key when the cache is at capacity currently evicts another key "
                "AND fails to mark the updated key as most-recently-used. "
                "Ensure updating an existing key refreshes recency without evicting any entry."
            ),
            base_files={
                "cachelib/__init__.py": "from .lru import LRUCache\n\n__all__ = ['LRUCache']\n",
                "cachelib/stats.py": (
                    "class CacheStats:\n"
                    "    def __init__(self):\n"
                    "        self.hits = 0\n"
                    "        self.misses = 0\n"
                    "        self.evictions = 0\n"
                ),
                "cachelib/lru.py": (
                    "from collections import OrderedDict\n"
                    "from .stats import CacheStats\n\n"
                    "class LRUCache:\n"
                    "    def __init__(self, capacity: int):\n"
                    "        if capacity < 1:\n"
                    "            raise ValueError('capacity must be >= 1')\n"
                    "        self.capacity = capacity\n"
                    "        self._store: OrderedDict = OrderedDict()\n"
                    "        self.stats = CacheStats()\n\n"
                    "    def get(self, key, default=None):\n"
                    "        if key not in self._store:\n"
                    "            self.stats.misses += 1\n"
                    "            return default\n"
                    "        self.stats.hits += 1\n"
                    "        self._store.move_to_end(key)\n"
                    "        return self._store[key]\n\n"
                    "    def put(self, key, value) -> None:\n"
                    "        if len(self._store) >= self.capacity:\n"
                    "            self._store.popitem(last=False)\n"
                    "            self.stats.evictions += 1\n"
                    "        self._store[key] = value\n\n"
                    "    def __len__(self) -> int:\n"
                    "        return len(self._store)\n"
                ),
                "tests/__init__.py": "",
                "tests/test_lru_base.py": (
                    "import unittest\n"
                    "from cachelib import LRUCache\n\n"
                    "class TestLRUBase(unittest.TestCase):\n"
                    "    def test_basic_eviction(self):\n"
                    "        c = LRUCache(2)\n"
                    "        c.put('a', 1)\n"
                    "        c.put('b', 2)\n"
                    "        self.assertEqual(c.get('a'), 1)\n"
                    "        c.put('c', 3)\n"
                    "        self.assertIsNone(c.get('b'))\n"
                    "        self.assertEqual(c.get('a'), 1)\n"
                    "        self.assertEqual(c.get('c'), 3)\n"
                ),
            },
            test_patch=_make_new_file_diff(
                "tests/test_lru_fix.py",
                (
                    "import unittest\n"
                    "from cachelib import LRUCache\n\n"
                    "class TestLRUFix(unittest.TestCase):\n"
                    "    def test_update_existing_at_capacity_no_eviction(self):\n"
                    "        c = LRUCache(2)\n"
                    "        c.put('a', 1)\n"
                    "        c.put('b', 2)\n"
                    "        c.put('a', 10)\n"
                    "        self.assertEqual(len(c), 2)\n"
                    "        self.assertEqual(c.stats.evictions, 0)\n"
                    "        c.put('c', 3)\n"
                    "        self.assertIsNone(c.get('b'))\n"
                    "        self.assertEqual(c.get('a'), 10)\n"
                ),
            ),
            fail_to_pass=(
                "tests.test_lru_fix.TestLRUFix.test_update_existing_at_capacity_no_eviction",
            ),
            pass_to_pass=("tests.test_lru_base.TestLRUBase.test_basic_eviction",),
            gold_edits=(
                {
                    "path": "cachelib/lru.py",
                    "old_text": (
                        "    def put(self, key, value) -> None:\n"
                        "        if len(self._store) >= self.capacity:\n"
                        "            self._store.popitem(last=False)\n"
                        "            self.stats.evictions += 1\n"
                        "        self._store[key] = value\n"
                    ),
                    "new_text": (
                        "    def put(self, key, value) -> None:\n"
                        "        if key in self._store:\n"
                        "            self._store[key] = value\n"
                        "            self._store.move_to_end(key)\n"
                        "            return\n"
                        "        if len(self._store) >= self.capacity:\n"
                        "            self._store.popitem(last=False)\n"
                        "            self.stats.evictions += 1\n"
                        "        self._store[key] = value\n"
                    ),
                },
            ),
            metadata={"repo": "futureagi/cachelib", "difficulty": "easy"},
        ),
        # 3. SemVer 2.0 comparator bug
        _SWETaskDefinition(
            task_id="swe-verified-semver-compare",
            benchmark_id=bid,
            split="test",
            domain=dom,
            repo="futureagi/verlib",
            problem_statement=(
                "Fix `verlib/semver.py:compare_versions` to follow SemVer 2.0.0:\n"
                "1. Build metadata (`+...`) must be ignored during precedence comparison.\n"
                "2. Numeric prerelease identifiers must be compared numerically (`1.0.0-alpha.10 > 1.0.0-alpha.2`), "
                "and numeric identifiers always have lower precedence than non-numeric identifiers.\n"
                "3. A normal release (`1.0.0`) has higher precedence than a prerelease (`1.0.0-alpha`)."
            ),
            base_files={
                "verlib/__init__.py": "from .semver import parse_version, compare_versions\n\n__all__ = ['parse_version', 'compare_versions']\n",
                "verlib/ranges.py": (
                    "from .semver import compare_versions\n\n"
                    "def is_newer(a: str, b: str) -> bool:\n"
                    "    return compare_versions(a, b) > 0\n"
                ),
                "verlib/semver.py": (
                    "import re\n\n"
                    "_RE = re.compile(r'^(\\d+)\\.(\\d+)\\.(\\d+)(?:-([0-9A-Za-z.-]+))?(?:\\+([0-9A-Za-z.-]+))?$')\n\n"
                    "def parse_version(text: str):\n"
                    "    m = _RE.match(text.strip())\n"
                    "    if not m:\n"
                    "        raise ValueError(f'invalid semver: {text}')\n"
                    "    major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3))\n"
                    "    pre = tuple(m.group(4).split('.')) if m.group(4) else ()\n"
                    "    build = m.group(5) or ''\n"
                    "    return (major, minor, patch, pre, build)\n\n"
                    "def compare_versions(a: str, b: str) -> int:\n"
                    "    va = parse_version(a)\n"
                    "    vb = parse_version(b)\n"
                    "    if va == vb:\n"
                    "        return 0\n"
                    "    return -1 if va < vb else 1\n"
                ),
                "tests/__init__.py": "",
                "tests/test_semver_base.py": (
                    "import unittest\n"
                    "from verlib import compare_versions\n\n"
                    "class TestSemverBase(unittest.TestCase):\n"
                    "    def test_core_triples(self):\n"
                    "        self.assertEqual(compare_versions('1.2.3', '1.2.3'), 0)\n"
                    "        self.assertEqual(compare_versions('1.2.3', '1.2.4'), -1)\n"
                    "        self.assertEqual(compare_versions('2.0.0', '1.9.9'), 1)\n"
                ),
            },
            test_patch=_make_new_file_diff(
                "tests/test_semver_fix.py",
                (
                    "import unittest\n"
                    "from verlib import compare_versions\n\n"
                    "class TestSemverFix(unittest.TestCase):\n"
                    "    def test_numeric_prerelease_and_release_precedence(self):\n"
                    "        self.assertEqual(compare_versions('1.0.0-alpha.10', '1.0.0-alpha.2'), 1)\n"
                    "        self.assertEqual(compare_versions('1.0.0', '1.0.0-rc.1'), 1)\n"
                    "        self.assertEqual(compare_versions('1.0.0-1', '1.0.0-alpha'), -1)\n\n"
                    "    def test_build_metadata_ignored(self):\n"
                    "        self.assertEqual(compare_versions('1.0.0+build.1', '1.0.0+build.2'), 0)\n"
                ),
            ),
            fail_to_pass=(
                "tests.test_semver_fix.TestSemverFix.test_numeric_prerelease_and_release_precedence",
                "tests.test_semver_fix.TestSemverFix.test_build_metadata_ignored",
            ),
            pass_to_pass=("tests.test_semver_base.TestSemverBase.test_core_triples",),
            gold_edits=(
                {
                    "path": "verlib/semver.py",
                    "old_text": (
                        "def compare_versions(a: str, b: str) -> int:\n"
                        "    va = parse_version(a)\n"
                        "    vb = parse_version(b)\n"
                        "    if va == vb:\n"
                        "        return 0\n"
                        "    return -1 if va < vb else 1\n"
                    ),
                    "new_text": (
                        "def _pre_key(pre: tuple[str, ...]):\n"
                        "    if not pre:\n"
                        "        return (1, ())\n"
                        "    parts = tuple((0, int(p)) if p.isdigit() else (1, p) for p in pre)\n"
                        "    return (0, parts)\n\n"
                        "def compare_versions(a: str, b: str) -> int:\n"
                        "    va = parse_version(a)\n"
                        "    vb = parse_version(b)\n"
                        "    ka = (va[0], va[1], va[2], _pre_key(va[3]))\n"
                        "    kb = (vb[0], vb[1], vb[2], _pre_key(vb[3]))\n"
                        "    if ka == kb:\n"
                        "        return 0\n"
                        "    return -1 if ka < kb else 1\n"
                    ),
                },
            ),
            metadata={"repo": "futureagi/verlib", "difficulty": "medium"},
        ),
        # 4. RFC-4180 CSV parser quote unescaping bug
        _SWETaskDefinition(
            task_id="swe-verified-csv-rfc4180",
            benchmark_id=bid,
            split="test",
            domain=dom,
            repo="futureagi/csvlite",
            problem_statement=(
                "Fix `csvlite/reader.py:parse_csv_line`:\n"
                'Quoted fields containing commas (e.g. `"a,b"`) and escaped double quotes '
                '(`"he said ""hi"""`) are currently split incorrectly. Implement proper '
                "RFC-4180 state-machine parsing for a single CSV record."
            ),
            base_files={
                "csvlite/__init__.py": "from .reader import parse_csv_line\n\n__all__ = ['parse_csv_line']\n",
                "csvlite/dialect.py": "DEFAULT_DELIMITER = ','\nDEFAULT_QUOTE = '\"'\n",
                "csvlite/reader.py": (
                    "from .dialect import DEFAULT_DELIMITER, DEFAULT_QUOTE\n\n"
                    "def parse_csv_line(line: str, delimiter: str = DEFAULT_DELIMITER, quotechar: str = DEFAULT_QUOTE) -> list[str]:\n"
                    "    if line == '':\n"
                    "        return []\n"
                    "    return [cell.strip(quotechar) for cell in line.split(delimiter)]\n"
                ),
                "tests/__init__.py": "",
                "tests/test_csv_base.py": (
                    "import unittest\n"
                    "from csvlite import parse_csv_line\n\n"
                    "class TestCSVBase(unittest.TestCase):\n"
                    "    def test_plain_fields(self):\n"
                    "        self.assertEqual(parse_csv_line('a,b,c'), ['a', 'b', 'c'])\n\n"
                    "    def test_empty_line(self):\n"
                    "        self.assertEqual(parse_csv_line(''), [])\n"
                ),
            },
            test_patch=_make_new_file_diff(
                "tests/test_csv_fix.py",
                (
                    "import unittest\n"
                    "from csvlite import parse_csv_line\n\n"
                    "class TestCSVFix(unittest.TestCase):\n"
                    "    def test_quoted_comma_and_escaped_quotes(self):\n"
                    '        row = \'1,"San Francisco, CA","She said ""hello"""\'\n'
                    "        self.assertEqual(parse_csv_line(row), ['1', 'San Francisco, CA', 'She said \"hello\"'])\n"
                ),
            ),
            fail_to_pass=(
                "tests.test_csv_fix.TestCSVFix.test_quoted_comma_and_escaped_quotes",
            ),
            pass_to_pass=(
                "tests.test_csv_base.TestCSVBase.test_plain_fields",
                "tests.test_csv_base.TestCSVBase.test_empty_line",
            ),
            gold_edits=(
                {
                    "path": "csvlite/reader.py",
                    "old_text": (
                        "def parse_csv_line(line: str, delimiter: str = DEFAULT_DELIMITER, quotechar: str = DEFAULT_QUOTE) -> list[str]:\n"
                        "    if line == '':\n"
                        "        return []\n"
                        "    return [cell.strip(quotechar) for cell in line.split(delimiter)]\n"
                    ),
                    "new_text": (
                        "def parse_csv_line(line: str, delimiter: str = DEFAULT_DELIMITER, quotechar: str = DEFAULT_QUOTE) -> list[str]:\n"
                        "    if line == '':\n"
                        "        return []\n"
                        "    fields: list[str] = []\n"
                        "    buf: list[str] = []\n"
                        "    in_quotes = False\n"
                        "    i = 0\n"
                        "    n = len(line)\n"
                        "    while i < n:\n"
                        "        ch = line[i]\n"
                        "        if in_quotes:\n"
                        "            if ch == quotechar:\n"
                        "                if i + 1 < n and line[i + 1] == quotechar:\n"
                        "                    buf.append(quotechar)\n"
                        "                    i += 2\n"
                        "                    continue\n"
                        "                in_quotes = False\n"
                        "            else:\n"
                        "                buf.append(ch)\n"
                        "        else:\n"
                        "            if ch == quotechar and not buf:\n"
                        "                in_quotes = True\n"
                        "            elif ch == delimiter:\n"
                        "                fields.append(''.join(buf))\n"
                        "                buf = []\n"
                        "            else:\n"
                        "                buf.append(ch)\n"
                        "        i += 1\n"
                        "    fields.append(''.join(buf))\n"
                        "    return fields\n"
                    ),
                },
            ),
            metadata={"repo": "futureagi/csvlite", "difficulty": "medium"},
        ),
        # 5. Cron expression range-step & validation bug
        _SWETaskDefinition(
            task_id="swe-verified-cron-parser",
            benchmark_id=bid,
            split="test",
            domain=dom,
            repo="futureagi/cronexpr",
            problem_statement=(
                "Fix `cronexpr/parser.py:expand_field`:\n"
                "1. Support range-with-step syntax like `10-20/3` -> `[10, 13, 16, 19]`.\n"
                "2. Raise `ValueError` for step <= 0, inverted ranges (`20-10`), or out-of-bounds values."
            ),
            base_files={
                "cronexpr/__init__.py": "from .parser import expand_field\n\n__all__ = ['expand_field']\n",
                "cronexpr/fields.py": "MINUTE_BOUNDS = (0, 59)\nHOUR_BOUNDS = (0, 23)\n",
                "cronexpr/parser.py": (
                    "def expand_field(expr: str, min_val: int, max_val: int) -> list[int]:\n"
                    "    values: set[int] = set()\n"
                    "    for part in expr.split(','):\n"
                    "        part = part.strip()\n"
                    "        if part == '*':\n"
                    "            values.update(range(min_val, max_val + 1))\n"
                    "        elif part.startswith('*/'):\n"
                    "            step = int(part[2:])\n"
                    "            values.update(range(min_val, max_val + 1, step))\n"
                    "        elif '-' in part:\n"
                    "            lo, hi = map(int, part.split('-', 1))\n"
                    "            values.update(range(lo, hi + 1))\n"
                    "        else:\n"
                    "            values.add(int(part))\n"
                    "    return sorted(values)\n"
                ),
                "tests/__init__.py": "",
                "tests/test_cron_base.py": (
                    "import unittest\n"
                    "from cronexpr import expand_field\n\n"
                    "class TestCronBase(unittest.TestCase):\n"
                    "    def test_wildcard_and_list(self):\n"
                    "        self.assertEqual(expand_field('*/15', 0, 59), [0, 15, 30, 45])\n"
                    "        self.assertEqual(expand_field('1,5,10', 0, 59), [1, 5, 10])\n"
                ),
            },
            test_patch=_make_new_file_diff(
                "tests/test_cron_fix.py",
                (
                    "import unittest\n"
                    "from cronexpr import expand_field\n\n"
                    "class TestCronFix(unittest.TestCase):\n"
                    "    def test_range_with_step(self):\n"
                    "        self.assertEqual(expand_field('10-20/3', 0, 59), [10, 13, 16, 19])\n\n"
                    "    def test_bounds_and_invalid_step(self):\n"
                    "        with self.assertRaises(ValueError):\n"
                    "            expand_field('60', 0, 59)\n"
                    "        with self.assertRaises(ValueError):\n"
                    "            expand_field('*/0', 0, 59)\n"
                    "        with self.assertRaises(ValueError):\n"
                    "            expand_field('20-10', 0, 59)\n"
                ),
            ),
            fail_to_pass=(
                "tests.test_cron_fix.TestCronFix.test_range_with_step",
                "tests.test_cron_fix.TestCronFix.test_bounds_and_invalid_step",
            ),
            pass_to_pass=("tests.test_cron_base.TestCronBase.test_wildcard_and_list",),
            gold_edits=(
                {
                    "path": "cronexpr/parser.py",
                    "old_text": (
                        "def expand_field(expr: str, min_val: int, max_val: int) -> list[int]:\n"
                        "    values: set[int] = set()\n"
                        "    for part in expr.split(','):\n"
                        "        part = part.strip()\n"
                        "        if part == '*':\n"
                        "            values.update(range(min_val, max_val + 1))\n"
                        "        elif part.startswith('*/'):\n"
                        "            step = int(part[2:])\n"
                        "            values.update(range(min_val, max_val + 1, step))\n"
                        "        elif '-' in part:\n"
                        "            lo, hi = map(int, part.split('-', 1))\n"
                        "            values.update(range(lo, hi + 1))\n"
                        "        else:\n"
                        "            values.add(int(part))\n"
                        "    return sorted(values)\n"
                    ),
                    "new_text": (
                        "def expand_field(expr: str, min_val: int, max_val: int) -> list[int]:\n"
                        "    values: set[int] = set()\n"
                        "    for part in expr.split(','):\n"
                        "        part = part.strip()\n"
                        "        step = 1\n"
                        "        if '/' in part:\n"
                        "            base, step_s = part.split('/', 1)\n"
                        "            step = int(step_s)\n"
                        "            if step <= 0:\n"
                        "                raise ValueError('step must be > 0')\n"
                        "        else:\n"
                        "            base = part\n"
                        "        if base == '*':\n"
                        "            lo, hi = min_val, max_val\n"
                        "        elif '-' in base:\n"
                        "            lo, hi = map(int, base.split('-', 1))\n"
                        "            if lo > hi or lo < min_val or hi > max_val:\n"
                        "                raise ValueError(f'invalid range: {part}')\n"
                        "        else:\n"
                        "            v = int(base)\n"
                        "            if v < min_val or v > max_val:\n"
                        "                raise ValueError(f'out of bounds: {v}')\n"
                        "            lo, hi = v, v\n"
                        "        values.update(range(lo, hi + 1, step))\n"
                        "    return sorted(values)\n"
                    ),
                },
            ),
            metadata={"repo": "futureagi/cronexpr", "difficulty": "medium"},
        ),
        # 6. DAG topological sort cycle detection + lexicographical determinism
        _SWETaskDefinition(
            task_id="swe-verified-dag-toposort",
            benchmark_id=bid,
            split="test",
            domain=dom,
            repo="futureagi/graphkit",
            problem_statement=(
                "Fix `graphkit/dag.py:topological_sort`:\n"
                "1. Raise `CycleError` (from `graphkit.errors`) if the graph contains a cycle "
                "instead of returning a partial list.\n"
                "2. Break ties deterministically in lexicographical order using a min-heap."
            ),
            base_files={
                "graphkit/__init__.py": "from .dag import topological_sort\nfrom .errors import CycleError\n\n__all__ = ['CycleError', 'topological_sort']\n",
                "graphkit/errors.py": "class CycleError(ValueError):\n    pass\n",
                "graphkit/dag.py": (
                    "from collections import deque\n"
                    "from .errors import CycleError\n\n"
                    "def topological_sort(edges: dict[str, list[str]]) -> list[str]:\n"
                    "    nodes = set(edges.keys())\n"
                    "    for deps in edges.values():\n"
                    "        nodes.update(deps)\n"
                    "    indeg = {n: 0 for n in nodes}\n"
                    "    adj: dict[str, list[str]] = {n: [] for n in nodes}\n"
                    "    for node, deps in edges.items():\n"
                    "        for d in deps:\n"
                    "            adj[d].append(node)\n"
                    "            indeg[node] += 1\n"
                    "    q = deque([n for n, deg in indeg.items() if deg == 0])\n"
                    "    out: list[str] = []\n"
                    "    while q:\n"
                    "        cur = q.popleft()\n"
                    "        out.append(cur)\n"
                    "        for nxt in adj[cur]:\n"
                    "            indeg[nxt] -= 1\n"
                    "            if indeg[nxt] == 0:\n"
                    "                q.append(nxt)\n"
                    "    return out\n"
                ),
                "tests/__init__.py": "",
                "tests/test_dag_base.py": (
                    "import unittest\n"
                    "from graphkit import topological_sort\n\n"
                    "class TestDagBase(unittest.TestCase):\n"
                    "    def test_linear_chain(self):\n"
                    "        self.assertEqual(topological_sort({'c': ['b'], 'b': ['a'], 'a': []}), ['a', 'b', 'c'])\n"
                ),
            },
            test_patch=_make_new_file_diff(
                "tests/test_dag_fix.py",
                (
                    "import unittest\n"
                    "from graphkit import CycleError, topological_sort\n\n"
                    "class TestDagFix(unittest.TestCase):\n"
                    "    def test_cycle_raises(self):\n"
                    "        with self.assertRaises(CycleError):\n"
                    "            topological_sort({'a': ['b'], 'b': ['a']})\n\n"
                    "    def test_lexicographical_tie_break(self):\n"
                    "        res = topological_sort({'z': [], 'a': [], 'm': ['a']})\n"
                    "        self.assertEqual(res, ['a', 'm', 'z'])\n"
                ),
            ),
            fail_to_pass=(
                "tests.test_dag_fix.TestDagFix.test_cycle_raises",
                "tests.test_dag_fix.TestDagFix.test_lexicographical_tie_break",
            ),
            pass_to_pass=("tests.test_dag_base.TestDagBase.test_linear_chain",),
            gold_edits=(
                {
                    "path": "graphkit/dag.py",
                    "old_text": (
                        "from collections import deque\n"
                        "from .errors import CycleError\n\n"
                        "def topological_sort(edges: dict[str, list[str]]) -> list[str]:\n"
                        "    nodes = set(edges.keys())\n"
                        "    for deps in edges.values():\n"
                        "        nodes.update(deps)\n"
                        "    indeg = {n: 0 for n in nodes}\n"
                        "    adj: dict[str, list[str]] = {n: [] for n in nodes}\n"
                        "    for node, deps in edges.items():\n"
                        "        for d in deps:\n"
                        "            adj[d].append(node)\n"
                        "            indeg[node] += 1\n"
                        "    q = deque([n for n, deg in indeg.items() if deg == 0])\n"
                        "    out: list[str] = []\n"
                        "    while q:\n"
                        "        cur = q.popleft()\n"
                        "        out.append(cur)\n"
                        "        for nxt in adj[cur]:\n"
                        "            indeg[nxt] -= 1\n"
                        "            if indeg[nxt] == 0:\n"
                        "                q.append(nxt)\n"
                        "    return out\n"
                    ),
                    "new_text": (
                        "import heapq\n"
                        "from .errors import CycleError\n\n"
                        "def topological_sort(edges: dict[str, list[str]]) -> list[str]:\n"
                        "    nodes = set(edges.keys())\n"
                        "    for deps in edges.values():\n"
                        "        nodes.update(deps)\n"
                        "    indeg = {n: 0 for n in nodes}\n"
                        "    adj: dict[str, list[str]] = {n: [] for n in nodes}\n"
                        "    for node, deps in edges.items():\n"
                        "        for d in deps:\n"
                        "            adj[d].append(node)\n"
                        "            indeg[node] += 1\n"
                        "    heap = [n for n, deg in indeg.items() if deg == 0]\n"
                        "    heapq.heapify(heap)\n"
                        "    out: list[str] = []\n"
                        "    while heap:\n"
                        "        cur = heapq.heappop(heap)\n"
                        "        out.append(cur)\n"
                        "        for nxt in adj[cur]:\n"
                        "            indeg[nxt] -= 1\n"
                        "            if indeg[nxt] == 0:\n"
                        "                heapq.heappush(heap, nxt)\n"
                        "    if len(out) != len(nodes):\n"
                        "        raise CycleError('dependency graph contains a cycle')\n"
                        "    return out\n"
                    ),
                },
            ),
            metadata={"repo": "futureagi/graphkit", "difficulty": "medium"},
        ),
        # 7. Known-failure control task
        _SWETaskDefinition(
            task_id="swe-verified-kf",
            benchmark_id=bid,
            split="test",
            domain=dom,
            repo="futureagi/numkit",
            problem_statement=(
                "Fix `numkit/stats.py:median` so even-length sequences return the average "
                "of the two middle elements."
            ),
            base_files={
                "numkit/__init__.py": "from .stats import median\n\n__all__ = ['median']\n",
                "numkit/stats.py": (
                    "def median(values: list[float]) -> float:\n"
                    "    if not values:\n"
                    "        raise ValueError('empty')\n"
                    "    s = sorted(values)\n"
                    "    return float(s[len(s) // 2])\n"
                ),
                "tests/__init__.py": "",
                "tests/test_stats_base.py": (
                    "import unittest\n"
                    "from numkit import median\n\n"
                    "class TestStatsBase(unittest.TestCase):\n"
                    "    def test_odd_length(self):\n"
                    "        self.assertEqual(median([3, 1, 2]), 2.0)\n"
                ),
            },
            test_patch=_make_new_file_diff(
                "tests/test_stats_fix.py",
                (
                    "import unittest\n"
                    "from numkit import median\n\n"
                    "class TestStatsFix(unittest.TestCase):\n"
                    "    def test_even_length(self):\n"
                    "        self.assertEqual(median([1, 2, 3, 4]), 2.5)\n"
                ),
            ),
            fail_to_pass=("tests.test_stats_fix.TestStatsFix.test_even_length",),
            pass_to_pass=("tests.test_stats_base.TestStatsBase.test_odd_length",),
            gold_edits=(
                {
                    "path": "numkit/stats.py",
                    "old_text": "    return float(s[len(s) // 2])\n",
                    "new_text": "    # buggy: still picks upper middle\n    return float(s[len(s) // 2])\n",
                },
            ),
            known_failure=True,
            expected_verdict="fail",
            metadata={"repo": "futureagi/numkit", "difficulty": "hard"},
        ),
    ]


def _build_swe_rebench_v2_tasks() -> list[_SWETaskDefinition]:
    bid = "swe-rebench-v2"
    dom = "software_engineering"
    return [
        # 1. Token bucket rate limiter refill cap & negative cost guard
        _SWETaskDefinition(
            task_id="swe-rebench-rate-limiter",
            benchmark_id=bid,
            split="test",
            domain=dom,
            repo="futureagi/ratelimit",
            problem_statement=(
                "Fix `ratelimit/bucket.py:TokenBucket.allow`:\n"
                "1. Refilled tokens must be capped at `self.capacity`.\n"
                "2. Reject non-positive `cost <= 0` with `ValueError`."
            ),
            base_files={
                "ratelimit/__init__.py": "from .bucket import TokenBucket\nfrom .clock import ManualClock\n\n__all__ = ['ManualClock', 'TokenBucket']\n",
                "ratelimit/clock.py": (
                    "class ManualClock:\n"
                    "    def __init__(self, start: float = 0.0):\n"
                    "        self.now = start\n"
                    "    def advance(self, seconds: float) -> None:\n"
                    "        self.now += seconds\n"
                ),
                "ratelimit/bucket.py": (
                    "class TokenBucket:\n"
                    "    def __init__(self, capacity: float, refill_per_sec: float, clock):\n"
                    "        self.capacity = float(capacity)\n"
                    "        self.refill_per_sec = float(refill_per_sec)\n"
                    "        self._clock = clock\n"
                    "        self.tokens = float(capacity)\n"
                    "        self._last = clock.now\n\n"
                    "    def allow(self, cost: float = 1.0) -> bool:\n"
                    "        elapsed = max(0.0, self._clock.now - self._last)\n"
                    "        self.tokens = self.tokens + elapsed * self.refill_per_sec\n"
                    "        self._last = self._clock.now\n"
                    "        if self.tokens >= cost:\n"
                    "            self.tokens -= cost\n"
                    "            return True\n"
                    "        return False\n"
                ),
                "tests/__init__.py": "",
                "tests/test_bucket_base.py": (
                    "import unittest\n"
                    "from ratelimit import ManualClock, TokenBucket\n\n"
                    "class TestBucketBase(unittest.TestCase):\n"
                    "    def test_consumes_and_blocks(self):\n"
                    "        clk = ManualClock(0.0)\n"
                    "        b = TokenBucket(2, 1.0, clk)\n"
                    "        self.assertTrue(b.allow())\n"
                    "        self.assertTrue(b.allow())\n"
                    "        self.assertFalse(b.allow())\n"
                ),
            },
            test_patch=_make_new_file_diff(
                "tests/test_bucket_fix.py",
                (
                    "import unittest\n"
                    "from ratelimit import ManualClock, TokenBucket\n\n"
                    "class TestBucketFix(unittest.TestCase):\n"
                    "    def test_refill_capped_at_capacity(self):\n"
                    "        clk = ManualClock(0.0)\n"
                    "        b = TokenBucket(3, 2.0, clk)\n"
                    "        clk.advance(100.0)\n"
                    "        self.assertTrue(b.allow(3.0))\n"
                    "        self.assertFalse(b.allow(1.0))\n\n"
                    "    def test_negative_cost_rejected(self):\n"
                    "        clk = ManualClock(0.0)\n"
                    "        b = TokenBucket(2, 1.0, clk)\n"
                    "        with self.assertRaises(ValueError):\n"
                    "            b.allow(-5.0)\n"
                ),
            ),
            fail_to_pass=(
                "tests.test_bucket_fix.TestBucketFix.test_refill_capped_at_capacity",
                "tests.test_bucket_fix.TestBucketFix.test_negative_cost_rejected",
            ),
            pass_to_pass=(
                "tests.test_bucket_base.TestBucketBase.test_consumes_and_blocks",
            ),
            gold_edits=(
                {
                    "path": "ratelimit/bucket.py",
                    "old_text": (
                        "    def allow(self, cost: float = 1.0) -> bool:\n"
                        "        elapsed = max(0.0, self._clock.now - self._last)\n"
                        "        self.tokens = self.tokens + elapsed * self.refill_per_sec\n"
                    ),
                    "new_text": (
                        "    def allow(self, cost: float = 1.0) -> bool:\n"
                        "        if cost <= 0:\n"
                        "            raise ValueError('cost must be > 0')\n"
                        "        elapsed = max(0.0, self._clock.now - self._last)\n"
                        "        self.tokens = min(self.capacity, self.tokens + elapsed * self.refill_per_sec)\n"
                    ),
                },
            ),
            metadata={"repo": "futureagi/ratelimit", "difficulty": "easy"},
        ),
        # 2. Markdown table parser escaped pipes & short row padding
        _SWETaskDefinition(
            task_id="swe-rebench-markdown-table",
            benchmark_id=bid,
            split="test",
            domain=dom,
            repo="futureagi/mdparse",
            problem_statement=(
                "Fix `mdparse/table.py:parse_markdown_table`:\n"
                "1. Escaped pipes (`\\|`) inside cells must not split the cell and should unescape to `|`.\n"
                "2. Data rows with fewer columns than the header must be padded with empty strings `''`."
            ),
            base_files={
                "mdparse/__init__.py": "from .table import parse_markdown_table\n\n__all__ = ['parse_markdown_table']\n",
                "mdparse/inline.py": "def strip_cell(text: str) -> str:\n    return text.strip()\n",
                "mdparse/table.py": (
                    "from .inline import strip_cell\n\n"
                    "def _split_row(line: str) -> list[str]:\n"
                    "    trimmed = line.strip().strip('|')\n"
                    "    return [strip_cell(c) for c in trimmed.split('|')]\n\n"
                    "def parse_markdown_table(md: str) -> list[dict[str, str]]:\n"
                    "    lines = [l.strip() for l in md.strip().splitlines() if l.strip()]\n"
                    "    if len(lines) < 2:\n"
                    "        return []\n"
                    "    headers = _split_row(lines[0])\n"
                    "    rows: list[dict[str, str]] = []\n"
                    "    for line in lines[2:]:\n"
                    "        cells = _split_row(line)\n"
                    "        rows.append(dict(zip(headers, cells)))\n"
                    "    return rows\n"
                ),
                "tests/__init__.py": "",
                "tests/test_table_base.py": (
                    "import unittest\n"
                    "from mdparse import parse_markdown_table\n\n"
                    "class TestTableBase(unittest.TestCase):\n"
                    "    def test_basic_table(self):\n"
                    "        md = '| k | v |\\n|---|---|\\n| a | 1 |\\n'\n"
                    "        self.assertEqual(parse_markdown_table(md), [{'k': 'a', 'v': '1'}])\n"
                ),
            },
            test_patch=_make_new_file_diff(
                "tests/test_table_fix.py",
                (
                    "import unittest\n"
                    "from mdparse import parse_markdown_table\n\n"
                    "class TestTableFix(unittest.TestCase):\n"
                    "    def test_escaped_pipe_and_short_row_padding(self):\n"
                    "        md = '| expr | note |\\n|---|---|\\n| a \\\\| b | ok |\\n| solo |\\n'\n"
                    "        self.assertEqual(\n"
                    "            parse_markdown_table(md),\n"
                    "            [{'expr': 'a | b', 'note': 'ok'}, {'expr': 'solo', 'note': ''}],\n"
                    "        )\n"
                ),
            ),
            fail_to_pass=(
                "tests.test_table_fix.TestTableFix.test_escaped_pipe_and_short_row_padding",
            ),
            pass_to_pass=("tests.test_table_base.TestTableBase.test_basic_table",),
            gold_edits=(
                {
                    "path": "mdparse/table.py",
                    "old_text": (
                        "def _split_row(line: str) -> list[str]:\n"
                        "    trimmed = line.strip().strip('|')\n"
                        "    return [strip_cell(c) for c in trimmed.split('|')]\n\n"
                        "def parse_markdown_table(md: str) -> list[dict[str, str]]:\n"
                        "    lines = [l.strip() for l in md.strip().splitlines() if l.strip()]\n"
                        "    if len(lines) < 2:\n"
                        "        return []\n"
                        "    headers = _split_row(lines[0])\n"
                        "    rows: list[dict[str, str]] = []\n"
                        "    for line in lines[2:]:\n"
                        "        cells = _split_row(line)\n"
                        "        rows.append(dict(zip(headers, cells)))\n"
                        "    return rows\n"
                    ),
                    "new_text": (
                        "def _split_row(line: str) -> list[str]:\n"
                        "    s = line.strip()\n"
                        "    if s.startswith('|'):\n"
                        "        s = s[1:]\n"
                        "    if s.endswith('|') and not s.endswith('\\\\|'):\n"
                        "        s = s[:-1]\n"
                        "    cells: list[str] = []\n"
                        "    buf: list[str] = []\n"
                        "    i = 0\n"
                        "    while i < len(s):\n"
                        "        if s[i] == '\\\\' and i + 1 < len(s) and s[i + 1] == '|':\n"
                        "            buf.append('|')\n"
                        "            i += 2\n"
                        "        elif s[i] == '|':\n"
                        "            cells.append(strip_cell(''.join(buf)))\n"
                        "            buf = []\n"
                        "            i += 1\n"
                        "        else:\n"
                        "            buf.append(s[i])\n"
                        "            i += 1\n"
                        "    cells.append(strip_cell(''.join(buf)))\n"
                        "    return cells\n\n"
                        "def parse_markdown_table(md: str) -> list[dict[str, str]]:\n"
                        "    lines = [l.strip() for l in md.strip().splitlines() if l.strip()]\n"
                        "    if len(lines) < 2:\n"
                        "        return []\n"
                        "    headers = _split_row(lines[0])\n"
                        "    rows: list[dict[str, str]] = []\n"
                        "    for line in lines[2:]:\n"
                        "        cells = _split_row(line)\n"
                        "        if len(cells) < len(headers):\n"
                        "            cells.extend([''] * (len(headers) - len(cells)))\n"
                        "        rows.append(dict(zip(headers, cells)))\n"
                        "    return rows\n"
                    ),
                },
            ),
            metadata={"repo": "futureagi/mdparse", "difficulty": "medium"},
        ),
        # 3. Unsorted interval merge & merge_adjacent flag
        _SWETaskDefinition(
            task_id="swe-rebench-interval-merge",
            benchmark_id=bid,
            split="test",
            domain=dom,
            repo="futureagi/timekit",
            problem_statement=(
                "Fix `timekit/intervals.py:merge_intervals`:\n"
                "1. Sort input intervals by `(start, end)` before merging.\n"
                "2. Honor `merge_adjacent`: when `True`, `[1, 3]` and `[3, 5]` merge into `[1, 5]`; "
                "when `False`, touching intervals remain separate while overlapping ones merge."
            ),
            base_files={
                "timekit/__init__.py": "from .intervals import merge_intervals\n\n__all__ = ['merge_intervals']\n",
                "timekit/models.py": "Interval = tuple[int, int]\n",
                "timekit/intervals.py": (
                    "from .models import Interval\n\n"
                    "def merge_intervals(intervals: list[Interval], *, merge_adjacent: bool = True) -> list[Interval]:\n"
                    "    if not intervals:\n"
                    "        return []\n"
                    "    merged: list[Interval] = [intervals[0]]\n"
                    "    for start, end in intervals[1:]:\n"
                    "        prev_s, prev_e = merged[-1]\n"
                    "        if start <= prev_e:\n"
                    "            merged[-1] = (prev_s, max(prev_e, end))\n"
                    "        else:\n"
                    "            merged.append((start, end))\n"
                    "    return merged\n"
                ),
                "tests/__init__.py": "",
                "tests/test_intervals_base.py": (
                    "import unittest\n"
                    "from timekit import merge_intervals\n\n"
                    "class TestIntervalsBase(unittest.TestCase):\n"
                    "    def test_sorted_overlap(self):\n"
                    "        self.assertEqual(merge_intervals([(1, 4), (2, 6)]), [(1, 6)])\n"
                ),
            },
            test_patch=_make_new_file_diff(
                "tests/test_intervals_fix.py",
                (
                    "import unittest\n"
                    "from timekit import merge_intervals\n\n"
                    "class TestIntervalsFix(unittest.TestCase):\n"
                    "    def test_unsorted_and_adjacent_flag(self):\n"
                    "        self.assertEqual(merge_intervals([(5, 8), (1, 3), (3, 5)], merge_adjacent=True), [(1, 8)])\n"
                    "        self.assertEqual(merge_intervals([(3, 5), (1, 3)], merge_adjacent=False), [(1, 3), (3, 5)])\n"
                ),
            ),
            fail_to_pass=(
                "tests.test_intervals_fix.TestIntervalsFix.test_unsorted_and_adjacent_flag",
            ),
            pass_to_pass=(
                "tests.test_intervals_base.TestIntervalsBase.test_sorted_overlap",
            ),
            gold_edits=(
                {
                    "path": "timekit/intervals.py",
                    "old_text": (
                        "    merged: list[Interval] = [intervals[0]]\n"
                        "    for start, end in intervals[1:]:\n"
                        "        prev_s, prev_e = merged[-1]\n"
                        "        if start <= prev_e:\n"
                        "            merged[-1] = (prev_s, max(prev_e, end))\n"
                    ),
                    "new_text": (
                        "    ordered = sorted(intervals)\n"
                        "    merged: list[Interval] = [ordered[0]]\n"
                        "    for start, end in ordered[1:]:\n"
                        "        prev_s, prev_e = merged[-1]\n"
                        "        overlaps = start <= prev_e if merge_adjacent else start < prev_e\n"
                        "        if overlaps:\n"
                        "            merged[-1] = (prev_s, max(prev_e, end))\n"
                    ),
                },
            ),
            metadata={"repo": "futureagi/timekit", "difficulty": "easy"},
        ),
        # 4. Config interpolator cycle guard & default fallback syntax
        _SWETaskDefinition(
            task_id="swe-rebench-ini-interpolator",
            benchmark_id=bid,
            split="test",
            domain=dom,
            repo="futureagi/cfgkit",
            problem_statement=(
                "Fix `cfgkit/interpolator.py:resolve_vars`:\n"
                "1. Support `${VAR:-default}` syntax when `VAR` is missing or empty.\n"
                "2. Detect circular references (e.g. `A -> B -> A`) and raise `CircularReferenceError`."
            ),
            base_files={
                "cfgkit/__init__.py": "from .interpolator import CircularReferenceError, resolve_vars\n\n__all__ = ['CircularReferenceError', 'resolve_vars']\n",
                "cfgkit/loader.py": "def load_pairs(lines: list[str]) -> dict[str, str]:\n    return dict(l.split('=', 1) for l in lines if '=' in l)\n",
                "cfgkit/interpolator.py": (
                    "import re\n\n"
                    "class CircularReferenceError(ValueError):\n"
                    "    pass\n\n"
                    "_VAR_RE = re.compile(r'\\$\\{([A-Za-z0-9_]+)\\}')\n\n"
                    "def resolve_vars(mapping: dict[str, str]) -> dict[str, str]:\n"
                    "    def _resolve(key: str) -> str:\n"
                    "        raw = mapping[key]\n"
                    "        return _VAR_RE.sub(lambda m: _resolve(m.group(1)), raw)\n"
                    "    return {k: _resolve(k) for k in mapping}\n"
                ),
                "tests/__init__.py": "",
                "tests/test_cfg_base.py": (
                    "import unittest\n"
                    "from cfgkit import resolve_vars\n\n"
                    "class TestCfgBase(unittest.TestCase):\n"
                    "    def test_nested_resolution(self):\n"
                    "        self.assertEqual(resolve_vars({'HOST': 'db', 'URL': 'pg://${HOST}:5432'})['URL'], 'pg://db:5432')\n"
                ),
            },
            test_patch=_make_new_file_diff(
                "tests/test_cfg_fix.py",
                (
                    "import unittest\n"
                    "from cfgkit import CircularReferenceError, resolve_vars\n\n"
                    "class TestCfgFix(unittest.TestCase):\n"
                    "    def test_default_fallback(self):\n"
                    "        res = resolve_vars({'PORT': '${CUSTOM_PORT:-8080}', 'EMPTY': '', 'USE': '${EMPTY:-fallback}'})\n"
                    "        self.assertEqual(res['PORT'], '8080')\n"
                    "        self.assertEqual(res['USE'], 'fallback')\n\n"
                    "    def test_cycle_raises(self):\n"
                    "        with self.assertRaises(CircularReferenceError):\n"
                    "            resolve_vars({'A': '${B}', 'B': '${A}'})\n"
                ),
            ),
            fail_to_pass=(
                "tests.test_cfg_fix.TestCfgFix.test_default_fallback",
                "tests.test_cfg_fix.TestCfgFix.test_cycle_raises",
            ),
            pass_to_pass=("tests.test_cfg_base.TestCfgBase.test_nested_resolution",),
            gold_edits=(
                {
                    "path": "cfgkit/interpolator.py",
                    "old_text": (
                        "_VAR_RE = re.compile(r'\\$\\{([A-Za-z0-9_]+)\\}')\n\n"
                        "def resolve_vars(mapping: dict[str, str]) -> dict[str, str]:\n"
                        "    def _resolve(key: str) -> str:\n"
                        "        raw = mapping[key]\n"
                        "        return _VAR_RE.sub(lambda m: _resolve(m.group(1)), raw)\n"
                        "    return {k: _resolve(k) for k in mapping}\n"
                    ),
                    "new_text": (
                        "_VAR_RE = re.compile(r'\\$\\{([A-Za-z0-9_]+)(?::-(.*?))?\\}')\n\n"
                        "def resolve_vars(mapping: dict[str, str]) -> dict[str, str]:\n"
                        "    cache: dict[str, str] = {}\n"
                        "    def _resolve(key: str, stack: set[str]) -> str:\n"
                        "        if key in cache:\n"
                        "            return cache[key]\n"
                        "        if key in stack:\n"
                        "            raise CircularReferenceError(f'circular reference on {key}')\n"
                        "        stack.add(key)\n"
                        "        try:\n"
                        "            def _repl(m):\n"
                        "                ref, default = m.group(1), m.group(2)\n"
                        "                if ref in mapping:\n"
                        "                    val = _resolve(ref, stack)\n"
                        "                    if val == '' and default is not None:\n"
                        "                        return default\n"
                        "                    return val\n"
                        "                if default is not None:\n"
                        "                    return default\n"
                        "                raise KeyError(ref)\n"
                        "            out = _VAR_RE.sub(_repl, mapping[key])\n"
                        "        finally:\n"
                        "            stack.remove(key)\n"
                        "        cache[key] = out\n"
                        "        return out\n"
                        "    return {k: _resolve(k, set()) for k in mapping}\n"
                    ),
                },
            ),
            metadata={"repo": "futureagi/cfgkit", "difficulty": "medium"},
        ),
        # 5. Globstar ** zero-segment matching & negation rules
        _SWETaskDefinition(
            task_id="swe-rebench-path-matcher",
            benchmark_id=bid,
            split="test",
            domain=dom,
            repo="futureagi/globkit",
            problem_statement=(
                "Fix `globkit/matcher.py`:\n"
                "1. `match_glob` must allow `**` to match zero or more path segments "
                "(so `a/**/b.py` matches both `a/b.py` and `a/x/y/b.py`).\n"
                "2. `filter_paths(paths, rules)` must honor negation rules starting with `!` "
                "in rule order (re-excluding previously matched paths)."
            ),
            base_files={
                "globkit/__init__.py": "from .matcher import filter_paths, match_glob\n\n__all__ = ['filter_paths', 'match_glob']\n",
                "globkit/rules.py": "def normalize_path(p: str) -> str:\n    return p.strip('/').replace('\\\\', '/')\n",
                "globkit/matcher.py": (
                    "import fnmatch\n"
                    "from .rules import normalize_path\n\n"
                    "def match_glob(path: str, pattern: str) -> bool:\n"
                    "    return fnmatch.fnmatchcase(normalize_path(path), normalize_path(pattern))\n\n"
                    "def filter_paths(paths: list[str], rules: list[str]) -> list[str]:\n"
                    "    return [p for p in paths if any(match_glob(p, r) for r in rules if not r.startswith('!'))]\n"
                ),
                "tests/__init__.py": "",
                "tests/test_glob_base.py": (
                    "import unittest\n"
                    "from globkit import match_glob\n\n"
                    "class TestGlobBase(unittest.TestCase):\n"
                    "    def test_star_match(self):\n"
                    "        self.assertTrue(match_glob('src/app.py', 'src/*.py'))\n"
                    "        self.assertFalse(match_glob('src/app.js', 'src/*.py'))\n"
                ),
            },
            test_patch=_make_new_file_diff(
                "tests/test_glob_fix.py",
                (
                    "import unittest\n"
                    "from globkit import filter_paths, match_glob\n\n"
                    "class TestGlobFix(unittest.TestCase):\n"
                    "    def test_globstar_zero_segments(self):\n"
                    "        self.assertTrue(match_glob('a/b.py', 'a/**/b.py'))\n"
                    "        self.assertTrue(match_glob('a/x/y/b.py', 'a/**/b.py'))\n"
                    "        self.assertFalse(match_glob('a/x/b.txt', 'a/**/b.py'))\n\n"
                    "    def test_negation_rule_order(self):\n"
                    "        paths = ['a/keep.py', 'a/test_skip.py', 'a/sub/test_ok.py']\n"
                    "        self.assertEqual(filter_paths(paths, ['a/**/*.py', '!a/test_*.py']), ['a/keep.py', 'a/sub/test_ok.py'])\n"
                ),
            ),
            fail_to_pass=(
                "tests.test_glob_fix.TestGlobFix.test_globstar_zero_segments",
                "tests.test_glob_fix.TestGlobFix.test_negation_rule_order",
            ),
            pass_to_pass=("tests.test_glob_base.TestGlobBase.test_star_match",),
            gold_edits=(
                {
                    "path": "globkit/matcher.py",
                    "old_text": (
                        "def match_glob(path: str, pattern: str) -> bool:\n"
                        "    return fnmatch.fnmatchcase(normalize_path(path), normalize_path(pattern))\n\n"
                        "def filter_paths(paths: list[str], rules: list[str]) -> list[str]:\n"
                        "    return [p for p in paths if any(match_glob(p, r) for r in rules if not r.startswith('!'))]\n"
                    ),
                    "new_text": (
                        "def _match_segments(p_segs: list[str], pat_segs: list[str]) -> bool:\n"
                        "    if not pat_segs:\n"
                        "        return not p_segs\n"
                        "    if pat_segs[0] == '**':\n"
                        "        if _match_segments(p_segs, pat_segs[1:]):\n"
                        "            return True\n"
                        "        return bool(p_segs) and _match_segments(p_segs[1:], pat_segs)\n"
                        "    if not p_segs:\n"
                        "        return False\n"
                        "    return fnmatch.fnmatchcase(p_segs[0], pat_segs[0]) and _match_segments(p_segs[1:], pat_segs[1:])\n\n"
                        "def match_glob(path: str, pattern: str) -> bool:\n"
                        "    return _match_segments(normalize_path(path).split('/'), normalize_path(pattern).split('/'))\n\n"
                        "def filter_paths(paths: list[str], rules: list[str]) -> list[str]:\n"
                        "    matched: list[str] = []\n"
                        "    for p in paths:\n"
                        "        included = False\n"
                        "        for rule in rules:\n"
                        "            if rule.startswith('!'):\n"
                        "                if match_glob(p, rule[1:]):\n"
                        "                    included = False\n"
                        "            elif match_glob(p, rule):\n"
                        "                included = True\n"
                        "        if included:\n"
                        "            matched.append(p)\n"
                        "    return matched\n"
                    ),
                },
            ),
            metadata={"repo": "futureagi/globkit", "difficulty": "medium"},
        ),
        # 6. RFC 6901/6902 JSON Pointer unescaping & strict bool/int test op
        _SWETaskDefinition(
            task_id="swe-rebench-json-patch",
            benchmark_id=bid,
            split="test",
            domain=dom,
            repo="futureagi/patchkit",
            problem_statement=(
                "Fix `patchkit/pointer.py` and `patchkit/rfc6902.py`:\n"
                "1. RFC 6901 unescaping must replace `~1` -> `/` BEFORE `~0` -> `~` so `~01` becomes `~1` (not `/`).\n"
                "2. The RFC 6902 `test` operation must treat JSON booleans and integers as distinct types (`1 != True`)."
            ),
            base_files={
                "patchkit/__init__.py": "from .pointer import decode_pointer\nfrom .rfc6902 import apply_patch\n\n__all__ = ['apply_patch', 'decode_pointer']\n",
                "patchkit/pointer.py": (
                    "def decode_pointer(pointer: str) -> list[str]:\n"
                    "    if not pointer:\n"
                    "        return []\n"
                    "    if not pointer.startswith('/'):\n"
                    "        raise ValueError('pointer must start with /')\n"
                    "    return [seg.replace('~0', '~').replace('~1', '/') for seg in pointer[1:].split('/')]\n"
                ),
                "patchkit/rfc6902.py": (
                    "import copy\n"
                    "from .pointer import decode_pointer\n\n"
                    "def apply_patch(doc: dict, ops: list[dict]) -> dict:\n"
                    "    out = copy.deepcopy(doc)\n"
                    "    for op in ops:\n"
                    "        parts = decode_pointer(op['path'])\n"
                    "        cur = out\n"
                    "        for seg in parts[:-1]:\n"
                    "            cur = cur[seg]\n"
                    "        leaf = parts[-1]\n"
                    "        kind = op['op']\n"
                    "        if kind == 'replace':\n"
                    "            cur[leaf] = op['value']\n"
                    "        elif kind == 'test':\n"
                    "            if cur[leaf] != op['value']:\n"
                    "                raise ValueError('test op failed')\n"
                    "    return out\n"
                ),
                "tests/__init__.py": "",
                "tests/test_patch_base.py": (
                    "import unittest\n"
                    "from patchkit import apply_patch\n\n"
                    "class TestPatchBase(unittest.TestCase):\n"
                    "    def test_replace(self):\n"
                    "        res = apply_patch({'a': {'b': 1}}, [{'op': 'replace', 'path': '/a/b', 'value': 2}])\n"
                    "        self.assertEqual(res['a']['b'], 2)\n"
                ),
            },
            test_patch=_make_new_file_diff(
                "tests/test_patch_fix.py",
                (
                    "import unittest\n"
                    "from patchkit import apply_patch, decode_pointer\n\n"
                    "class TestPatchFix(unittest.TestCase):\n"
                    "    def test_rfc6901_unescape_order(self):\n"
                    "        self.assertEqual(decode_pointer('/~01/a~1b'), ['~1', 'a/b'])\n\n"
                    "    def test_strict_bool_vs_int(self):\n"
                    "        with self.assertRaises(ValueError):\n"
                    "            apply_patch({'flag': True}, [{'op': 'test', 'path': '/flag', 'value': 1}])\n"
                ),
            ),
            fail_to_pass=(
                "tests.test_patch_fix.TestPatchFix.test_rfc6901_unescape_order",
                "tests.test_patch_fix.TestPatchFix.test_strict_bool_vs_int",
            ),
            pass_to_pass=("tests.test_patch_base.TestPatchBase.test_replace",),
            gold_edits=(
                {
                    "path": "patchkit/pointer.py",
                    "old_text": "    return [seg.replace('~0', '~').replace('~1', '/') for seg in pointer[1:].split('/')]\n",
                    "new_text": "    return [seg.replace('~1', '/').replace('~0', '~') for seg in pointer[1:].split('/')]\n",
                },
                {
                    "path": "patchkit/rfc6902.py",
                    "old_text": (
                        "        elif kind == 'test':\n"
                        "            if cur[leaf] != op['value']:\n"
                        "                raise ValueError('test op failed')\n"
                    ),
                    "new_text": (
                        "        elif kind == 'test':\n"
                        "            actual = cur[leaf]\n"
                        "            expected = op['value']\n"
                        "            if type(actual) is not type(expected) or actual != expected:\n"
                        "                raise ValueError('test op failed')\n"
                    ),
                },
            ),
            metadata={"repo": "futureagi/patchkit", "difficulty": "medium"},
        ),
        # 7. Known-failure control task
        _SWETaskDefinition(
            task_id="swe-rebench-kf",
            benchmark_id=bid,
            split="test",
            domain=dom,
            repo="futureagi/strkit",
            problem_statement=(
                "Fix `strkit/slug.py:slugify` to collapse consecutive hyphens and strip leading/trailing hyphens."
            ),
            base_files={
                "strkit/__init__.py": "from .slug import slugify\n\n__all__ = ['slugify']\n",
                "strkit/slug.py": (
                    "import re\n\n"
                    "def slugify(text: str) -> str:\n"
                    "    return re.sub(r'[^a-z0-9]+', '-', text.lower())\n"
                ),
                "tests/__init__.py": "",
                "tests/test_slug_base.py": (
                    "import unittest\n"
                    "from strkit import slugify\n\n"
                    "class TestSlugBase(unittest.TestCase):\n"
                    "    def test_simple(self):\n"
                    "        self.assertEqual(slugify('Hello World'), 'hello-world')\n"
                ),
            },
            test_patch=_make_new_file_diff(
                "tests/test_slug_fix.py",
                (
                    "import unittest\n"
                    "from strkit import slugify\n\n"
                    "class TestSlugFix(unittest.TestCase):\n"
                    "    def test_strip_edge_hyphens(self):\n"
                    "        self.assertEqual(slugify('  --Hello---World!!  '), 'hello-world')\n"
                ),
            ),
            fail_to_pass=("tests.test_slug_fix.TestSlugFix.test_strip_edge_hyphens",),
            pass_to_pass=("tests.test_slug_base.TestSlugBase.test_simple",),
            gold_edits=(
                {
                    "path": "strkit/slug.py",
                    "old_text": "    return re.sub(r'[^a-z0-9]+', '-', text.lower())\n",
                    "new_text": "    return re.sub(r'[^a-z0-9]+', '-', text.lower().strip())\n",
                },
            ),
            known_failure=True,
            expected_verdict="fail",
            metadata={"repo": "futureagi/strkit", "difficulty": "hard"},
        ),
    ]


def _bundled_swe_tasks_for_benchmark(benchmark_id: str) -> list[_SWETaskDefinition]:
    if benchmark_id == "swe-bench-verified":
        return _build_swe_bench_verified_tasks()
    if benchmark_id == "swe-rebench-v2":
        return _build_swe_rebench_v2_tasks()
    raise BenchError(
        f"unsupported repo_patch_swe benchmark_id {benchmark_id!r}; "
        f"expected one of {sorted(SUPPORTED_SWE_BENCHMARKS)}"
    )


# --- Episode Implementation ----------------------------------------------------------


class RepoPatchSWEEpisode:
    """Isolated per-trial SWE episode backed by a real ``git init`` temp repository."""

    def __init__(
        self,
        runner: RepoPatchSWERunner,
        task_spec: BenchmarkTaskSpec,
    ) -> None:
        self._runner = runner
        self.task: BenchmarkTaskSpec = task_spec
        self._task_id = task_spec.task_id
        self._closed = False
        self._reset_payload = runner._reset_for_episode(task_spec.task_id)

    @property
    def task_id(self) -> str:
        return self._task_id

    @property
    def repo_dir(self) -> Path | None:
        return self._runner.repo_dir

    def get_prompt(self) -> str:
        return str(self._reset_payload.get("prompt") or "")

    def list_tools(self) -> list[dict[str, Any]]:
        return self._runner.list_tools(self.task)

    def call_tool(
        self,
        name: str,
        arguments: Mapping[str, Any] | None = None,
    ) -> EpisodeStepResult:
        res = self._runner.call_tool(name, arguments)
        return EpisodeStepResult(
            output=str(res.get("result") or ""),
            reward=0.0,
            finished=bool(res.get("done", False)),
            error=bool(res.get("error", False)),
            metadata={
                "tool_name": name,
                "turns_used": res.get("turns_used"),
                "max_turns": res.get("max_turns"),
                **({"timed_out": True} if res.get("timed_out") else {}),
                **({"exit_code": res.get("exit_code")} if "exit_code" in res else {}),
            },
        )

    def step_respond(self, content: str) -> dict[str, Any]:
        return self._runner.step_respond(content)

    def grade(self) -> dict[str, Any]:
        return self._runner.grade_trial(task_id=self.task.task_id)

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._runner._release_episode()

    def __enter__(self) -> RepoPatchSWEEpisode:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


# --- RepoPatchSWERunner --------------------------------------------------------------


class RepoPatchSWERunner:
    """Executable Git repo-patch SWE benchmark runner with anti-tampering held-out grading."""

    runner_kind: str = RUNNER_KIND_REPO_PATCH_SWE
    world_runtime: str = WORLD_RUNTIME_SWE_REPO_PATCH

    @property
    def supports_cli_harness(self) -> bool:
        """Whether external Path B CLI harnesses may operate directly on this runner's workspace."""
        return True

    @property
    def workspace_dir(self) -> Path | None:
        """Active task repository workspace directory for external CLI harnesses."""
        return self._repo_dir

    def __init__(
        self,
        benchmark_id: str = "swe-bench-verified",
        *,
        upstream_revision: str | None = None,
        upstream_source_path: str | Path | None = None,
        pinned_archive_url: str | None = None,
        expected_sha256: str | None = None,
        max_turns: int | None = None,
        timeout_seconds: float | None = None,
        command_timeout_seconds: float | None = None,
        test_timeout_seconds: float | None = None,
        episode_timeout_seconds: float = DEFAULT_EPISODE_TIMEOUT_S,
        _tasks: Sequence[_SWETaskDefinition] | None = None,
        _agent_tasks: Mapping[str, Mapping[str, Any]] | None = None,
        _world_inits: Mapping[str, Mapping[str, Any] | None] | None = None,
        _verifier_tasks: Mapping[str, Mapping[str, Any]] | None = None,
        _source_mode: str | None = None,
        _source_digest: str | None = None,
        _verification_mode: str | None = None,
        _upstream_revision: str | None = None,
        _temp_dir: tempfile.TemporaryDirectory[str] | None = None,
    ) -> None:
        if benchmark_id not in SWE_BENCHMARK_CONFIGS:
            raise BenchError(
                f"unsupported repo_patch_swe benchmark_id {benchmark_id!r}; "
                f"expected one of {sorted(SUPPORTED_SWE_BENCHMARKS)}"
            )
        self._config = SWE_BENCHMARK_CONFIGS[benchmark_id]
        self.benchmark_id = benchmark_id
        self.domain = self._config.domain
        self.grader_kind = self._config.grader_kind
        self._max_turns = (
            max_turns if max_turns is not None else self._config.default_max_turns
        )
        effective_cmd_timeout = (
            command_timeout_seconds
            if command_timeout_seconds is not None
            else (
                timeout_seconds
                if timeout_seconds is not None
                else self._config.default_timeout_seconds
            )
        )
        effective_test_timeout = (
            test_timeout_seconds
            if test_timeout_seconds is not None
            else (
                timeout_seconds
                if timeout_seconds is not None
                else DEFAULT_TEST_TIMEOUT_S
            )
        )
        self._command_timeout_seconds = float(effective_cmd_timeout)
        self._test_timeout_seconds = float(effective_test_timeout)
        self._episode_timeout_seconds = float(episode_timeout_seconds)
        self._temp_dir = _temp_dir

        resolved_rev = upstream_revision or _upstream_revision
        self._agent_tasks: dict[str, dict[str, Any]] = {}
        self._world_inits: dict[str, dict[str, Any]] = {}
        self._verifier_tasks: dict[str, dict[str, Any]] = {}

        if _agent_tasks is not None:
            self._agent_tasks = {
                str(k): {
                    ak: av
                    for ak, av in copy.deepcopy(dict(v)).items()
                    if ak != "known_failure"
                }
                for k, v in _agent_tasks.items()
            }
            self._world_inits = {
                str(k): copy.deepcopy(dict(v))
                for k, v in (_world_inits or {}).items()
                if isinstance(v, Mapping)
            }
            self._verifier_tasks = {
                str(k): copy.deepcopy(dict(v))
                for k, v in (_verifier_tasks or {}).items()
            }
            self.source_mode = _source_mode or "sealed_release"
            self.source_digest = _source_digest or self._compute_suite_digest()
            self.verification_mode = (
                _verification_mode or VERIFICATION_MODE_BUNDLED_SUITE
            )
            self.upstream_revision = resolved_rev or "sealed"
        else:
            tasks_list: list[_SWETaskDefinition]
            if _tasks is not None:
                tasks_list = list(_tasks)
                self.source_mode = _source_mode or "bundled_reference_suite"
                self.source_digest = _source_digest or ""
                self.verification_mode = (
                    _verification_mode or VERIFICATION_MODE_BUNDLED_SUITE
                )
                self.upstream_revision = resolved_rev or "bundled-v1"
            else:
                resolved_path, src_mode, ver_mode = resolve_pinned_benchmark_dir(
                    benchmark_id,
                    self._config.env_var,
                    upstream_source_path=upstream_source_path,
                    pinned_archive_url=pinned_archive_url,
                    expected_sha256=expected_sha256,
                )
                if resolved_path is not None:
                    upstream_tasks = _load_swe_upstream_tasks(
                        resolved_path, self._config
                    )
                    if not upstream_tasks:
                        raise BenchError(
                            f"resolved upstream source for {benchmark_id!r} at "
                            f"{resolved_path} yielded zero valid SWE tasks; "
                            "refusing silent fallback to bundled suite"
                        )
                    tasks_list = upstream_tasks
                    self.source_mode = src_mode
                    self.source_digest = ""
                    self.verification_mode = ver_mode or VERIFICATION_MODE_LIVE_UPSTREAM
                    self.upstream_revision = resolved_rev or "upstream-live"
                else:
                    tasks_list = _bundled_swe_tasks_for_benchmark(benchmark_id)
                    self.source_mode = "bundled_reference_suite"
                    self.source_digest = ""
                    self.verification_mode = VERIFICATION_MODE_BUNDLED_SUITE
                    self.upstream_revision = resolved_rev or "bundled-v1"

            for t in tasks_list:
                self._agent_tasks[t.task_id] = t.to_agent_visible_dict()
                self._world_inits[t.task_id] = copy.deepcopy(
                    t.to_world_init_dict()["initial_state"]
                )
                self._verifier_tasks[t.task_id] = t.to_verifier_dict()
            if not self.source_digest:
                self.source_digest = self._compute_suite_digest()

        self.fixture_digest = self._compute_suite_digest()

        # Per-trial mutable state
        self._episode_active: bool = False
        self._active_pgids: set[int] = set()
        self._current_task_id: str | None = None
        self._repo_dir: Path | None = None
        self._base_commit_sha: str | None = None
        self._episode_started_monotonic: float | None = None
        self._turns_used: int = 0
        self._tool_calls: list[dict[str, Any]] = []
        self._agent_messages: list[str] = []
        self._terminated: bool = False
        self._errored: bool = False
        self._error_reason: str | None = None

    def _compute_suite_digest(self) -> str:
        """Compute canonical SHA-256 over ALL task specs + base_files + verifier specs."""
        payload = json.dumps(
            {
                "benchmark_id": self.benchmark_id,
                "tasks": sorted(self._agent_tasks.keys()),
                "agent_tasks": self._agent_tasks,
                "world_inits": self._world_inits,
                "verifier_tasks": self._verifier_tasks,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return "sha256:" + hashlib.sha256(payload).hexdigest()

    def _is_known_failure_task(self, task_id: str) -> bool:
        vf = self._verifier_tasks.get(task_id)
        if isinstance(vf, Mapping) and "known_failure" in vf:
            return bool(vf["known_failure"])
        return task_id == self._config.known_failure_task_id

    @property
    def repo_dir(self) -> Path | None:
        return self._repo_dir

    @property
    def base_commit_sha(self) -> str | None:
        return self._base_commit_sha

    @property
    def turns_used(self) -> int:
        return self._turns_used

    @property
    def max_turns(self) -> int | None:
        return self._max_turns

    def _kill_all_tracked_pgids(self) -> None:
        for pgid in list(self._active_pgids):
            _kill_pgid(pgid)
        self._active_pgids.clear()

    def _cleanup_repo(self) -> None:
        self._kill_all_tracked_pgids()
        if self._repo_dir is not None:
            _force_rmtree(self._repo_dir)
            self._repo_dir = None
            self._base_commit_sha = None

    def _release_episode(self) -> None:
        self._episode_active = False
        self._cleanup_repo()

    def close(self) -> None:
        self._episode_active = False
        self._cleanup_repo()
        if self._temp_dir is not None:
            self._temp_dir.cleanup()
            self._temp_dir = None

    # --- BenchmarkRunnerProtocol Methods ---------------------------------------------

    def list_splits(self) -> list[str]:
        splits = sorted(
            {str(t.get("split") or "test") for t in self._agent_tasks.values()}
        )
        return splits if splits else ["test"]

    def available_task_ids(self) -> tuple[str, ...]:
        return tuple(self._agent_tasks.keys())

    def list_tools(self, task: BenchmarkTaskSpec | None = None) -> list[dict[str, Any]]:
        _ = task
        return _swe_tools_schema()

    def _task_spec_for_id(self, task_id: str) -> BenchmarkTaskSpec:
        if task_id not in self._agent_tasks:
            raise BenchError(
                f"unknown task_id {task_id!r} for benchmark {self.benchmark_id!r}"
            )
        payload = self._agent_tasks[task_id]
        return BenchmarkTaskSpec(
            task_id=task_id,
            benchmark_id=self.benchmark_id,
            split=str(payload.get("split") or "test"),
            prompt=str(payload.get("prompt") or ""),
            domain=str(payload.get("domain") or self.domain),
            tools=tuple(self.list_tools()),
            metadata=copy.deepcopy(dict(payload.get("metadata") or {})),
            known_failure=self._is_known_failure_task(task_id),
        )

    def list_tasks(self, split: str | None = "test") -> list[BenchmarkTaskSpec]:
        out: list[BenchmarkTaskSpec] = []
        for tid, payload in self._agent_tasks.items():
            t_split = str(payload.get("split") or "test")
            if split is not None and t_split != split:
                continue
            out.append(self._task_spec_for_id(tid))
        return out

    def open_episode(self, task: BenchmarkTaskSpec | str) -> RepoPatchSWEEpisode:
        if self._episode_active:
            raise BenchError(
                "an episode is already active on this runner; close it before opening another"
            )
        spec = (
            task
            if isinstance(task, BenchmarkTaskSpec)
            else self._task_spec_for_id(str(task))
        )
        self._episode_active = True
        try:
            return RepoPatchSWEEpisode(self, spec)
        except Exception:
            self._episode_active = False
            raise

    # --- World Runner Lifecycle ------------------------------------------------------

    def reset(self, task_id: str) -> dict[str, Any]:
        """Create a fresh ``0o700`` isolated Git repo for ``task_id`` and return agent-visible state ONLY."""
        if self._episode_active:
            raise BenchError(
                "cannot reset runner while an episode is active; close() the episode first"
            )
        return self._reset_for_episode(task_id)

    def _reset_for_episode(self, task_id: str) -> dict[str, Any]:
        if task_id not in self._agent_tasks:
            raise BenchError(
                f"unknown task_id {task_id!r} for benchmark {self.benchmark_id!r}"
            )
        self._cleanup_repo()

        slug = safe_task_slug(task_id)
        repo_dir = Path(tempfile.mkdtemp(prefix=f"alk_swe_{slug}_"))
        os.chmod(repo_dir, 0o700)
        init_state = self._world_inits.get(task_id) or {}
        base_files = init_state.get("base_files") or {}
        try:
            base_sha = _init_isolated_git_repo(repo_dir, base_files)
        except Exception:
            _force_rmtree(repo_dir)
            raise

        self._repo_dir = repo_dir
        self._base_commit_sha = base_sha
        self._current_task_id = task_id
        self._episode_started_monotonic = time.monotonic()
        self._turns_used = 0
        self._tool_calls = []
        self._agent_messages = []
        self._terminated = False
        self._errored = False
        self._error_reason = None

        agent_task = self._agent_tasks[task_id]
        return {
            "task_id": task_id,
            "benchmark_id": self.benchmark_id,
            "domain": str(agent_task.get("domain") or self.domain),
            "repo": str(agent_task.get("repo") or ""),
            "base_commit": base_sha,
            "prompt": str(agent_task.get("prompt") or ""),
            "tools": self.list_tools(),
            "max_turns": self._max_turns,
            "command_timeout_seconds": self._command_timeout_seconds,
        }

    def _remaining_episode_timeout(self) -> float:
        if self._episode_started_monotonic is None:
            return self._episode_timeout_seconds
        elapsed = time.monotonic() - self._episode_started_monotonic
        return max(0.0, self._episode_timeout_seconds - elapsed)

    def _exec_bash(self, args: Mapping[str, Any]) -> tuple[str, bool, dict[str, Any]]:
        assert self._repo_dir is not None
        if not self._repo_dir.exists() or not self._repo_dir.is_dir():
            return "Error: repository directory no longer exists", True, {}
        command = args.get("command")
        if not isinstance(command, str) or not command.strip():
            return "Error: 'command' must be a non-empty string", True, {}
        for pat in _SWE_VERIFIER_GUARD_PATTERNS:
            if pat.search(command):
                return (
                    "Error: command references restricted grading path (blocked)",
                    True,
                    {"blocked": True},
                )

        req_timeout = args.get("timeout_seconds")
        remaining = self._remaining_episode_timeout()
        if remaining <= 0.0:
            self._terminated = True
            return (
                "Error: episode wall-clock timeout exceeded",
                True,
                {"timed_out": True},
            )

        if req_timeout is not None:
            if not isinstance(req_timeout, (int, float)) or isinstance(
                req_timeout, bool
            ):
                return "Error: 'timeout_seconds' must be a positive number", True, {}
            if float(req_timeout) <= 0:
                return "Error: 'timeout_seconds' must be > 0", True, {}
            effective_timeout = max(
                MIN_COMMAND_TIMEOUT_S,
                min(float(req_timeout), self._command_timeout_seconds, remaining),
            )
        else:
            effective_timeout = max(
                MIN_COMMAND_TIMEOUT_S,
                min(self._command_timeout_seconds, remaining),
            )

        shell_bin = shutil.which("bash") or "/bin/sh"
        try:
            rc, out, err, timed_out = _run_subprocess_bounded(
                [shell_bin, "-c", command],
                cwd=self._repo_dir,
                env=_scrubbed_repo_env(
                    self._repo_dir, include_pythonpath=self._repo_dir
                ),
                timeout_seconds=effective_timeout,
                tracked_pgids=self._active_pgids,
            )
        except OSError as exc:
            return f"Error executing command: {exc}", True, {}
        if timed_out:
            return (
                f"Error: command timed out after {effective_timeout:g}s\n{out}\n{err}".strip(),
                True,
                {"timed_out": True, "exit_code": None},
            )
        combined = out
        if err:
            combined = (
                f"{combined}\n[stderr]\n{err}" if combined else f"[stderr]\n{err}"
            )
        payload = f"[exit_code={rc}]\n{combined}" if combined else f"[exit_code={rc}]"
        return payload, (rc != 0), {"exit_code": rc, "timed_out": False}

    def _exec_view_file(
        self, args: Mapping[str, Any]
    ) -> tuple[str, bool, dict[str, Any]]:
        assert self._repo_dir is not None
        raw_path = args.get("path")
        if not isinstance(raw_path, str):
            return "Error: 'path' must be a string", True, {}
        start_line = args.get("start_line")
        end_line = args.get("end_line")
        if start_line is not None and (
            not isinstance(start_line, int) or isinstance(start_line, bool)
        ):
            return "Error: 'start_line' must be an integer", True, {}
        if end_line is not None and (
            not isinstance(end_line, int) or isinstance(end_line, bool)
        ):
            return "Error: 'end_line' must be an integer", True, {}
        try:
            target = _resolve_repo_jailed_path(self._repo_dir, raw_path)
        except _RepoPathJailError as exc:
            return f"Error: {exc}", True, {"path_jail_violation": True}
        try:
            st = target.stat()
        except OSError:
            return f"Error: file not found: {raw_path}", True, {}
        if not stat.S_ISREG(st.st_mode):
            return f"Error: not a regular file: {raw_path}", True, {}
        if st.st_size > MAX_VIEW_FILE_BYTES:
            return (
                f"Error: file exceeds {MAX_VIEW_FILE_BYTES} byte view limit: {raw_path}",
                True,
                {},
            )
        try:
            lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as exc:
            return f"Error reading file: {exc}", True, {}
        s_idx = max(1, start_line) if start_line is not None else 1
        e_idx = min(len(lines), end_line) if end_line is not None else len(lines)
        if s_idx > e_idx and lines:
            return "Error: start_line > end_line", True, {}
        numbered = "\n".join(f"{i}: {lines[i - 1]}" for i in range(s_idx, e_idx + 1))
        encoded = numbered.encode("utf-8", errors="replace")
        if len(encoded) > MAX_TOOL_OUTPUT_BYTES:
            head = encoded[:MAX_TOOL_OUTPUT_BYTES].decode("utf-8", errors="replace")
            return (
                f"{head}\n... [truncated {len(encoded) - MAX_TOOL_OUTPUT_BYTES} bytes]",
                False,
                {},
            )
        return numbered, False, {}

    def _exec_edit_file(
        self, args: Mapping[str, Any]
    ) -> tuple[str, bool, dict[str, Any]]:
        assert self._repo_dir is not None
        raw_path = args.get("path")
        old_text = args.get("old_text")
        new_text = args.get("new_text")
        if (
            not isinstance(raw_path, str)
            or not isinstance(old_text, str)
            or not isinstance(new_text, str)
        ):
            return "Error: 'path', 'old_text', and 'new_text' must be strings", True, {}
        try:
            target = _resolve_repo_jailed_path(self._repo_dir, raw_path)
        except _RepoPathJailError as exc:
            return f"Error: {exc}", True, {"path_jail_violation": True}

        if old_text == "":
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(new_text, encoding="utf-8")
            except OSError as exc:
                return f"Error writing file: {exc}", True, {}
            return (
                f"Wrote {len(new_text.encode('utf-8'))} bytes to {raw_path}",
                False,
                {},
            )

        try:
            st = target.stat()
        except OSError:
            return f"Error: file not found: {raw_path}", True, {}
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_VIEW_FILE_BYTES:
            return f"Error: cannot edit {raw_path}", True, {}
        try:
            current = target.read_text(encoding="utf-8")
        except OSError as exc:
            return f"Error reading file: {exc}", True, {}
        count = current.count(old_text)
        if count == 0:
            return f"Error: old_text not found in {raw_path}", True, {}
        if count > 1:
            return (
                f"Error: old_text matched {count} times in {raw_path}; provide more context",
                True,
                {},
            )
        updated = current.replace(old_text, new_text, 1)
        try:
            target.write_text(updated, encoding="utf-8")
        except OSError as exc:
            return f"Error writing file: {exc}", True, {}
        return f"Updated {raw_path}", False, {}

    def _exec_git_diff(
        self, args: Mapping[str, Any]
    ) -> tuple[str, bool, dict[str, Any]]:
        _ = args
        assert self._repo_dir is not None
        assert self._current_task_id is not None
        if not self._repo_dir.exists() or not self._repo_dir.is_dir():
            return "Error: repository directory no longer exists", True, {}
        # Pure-Python unified diff against immutable base_files (ZERO git subprocesses on repo_dir!).
        base_files = (self._world_inits.get(self._current_task_id) or {}).get(
            "base_files"
        ) or {}
        out = _compute_pure_python_unified_diff(self._repo_dir, base_files)
        return out if out else "(no diff)", False, {"exit_code": 0}

    def call_tool(
        self,
        tool_name: str,
        arguments: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if self._current_task_id is None or self._repo_dir is None:
            raise BenchError("runner.reset(task_id) must be called before call_tool()")
        if arguments is not None and not isinstance(arguments, Mapping):
            return {
                "tool_name": tool_name,
                "result": f"Error: tool arguments for {tool_name!r} must be a mapping",
                "error": True,
                "done": self._terminated,
                "turns_used": self._turns_used,
                "max_turns": self._max_turns,
            }
        args = copy.deepcopy(dict(arguments or {}))

        if self._terminated:
            return {
                "tool_name": tool_name,
                "result": "Error: episode already terminated; further tool calls are refused",
                "error": True,
                "done": True,
                "turns_used": self._turns_used,
                "max_turns": self._max_turns,
            }

        if self._max_turns is not None and self._turns_used >= self._max_turns:
            self._turns_used += 1
            self._terminated = True
            err_msg = (
                f"Error: exceeded max_turns ({self._turns_used} > {self._max_turns})"
            )
            self._tool_calls.append(
                {
                    "turn": self._turns_used,
                    "name": tool_name,
                    "arguments": args,
                    "result": err_msg,
                    "error": True,
                }
            )
            return {
                "tool_name": tool_name,
                "result": err_msg,
                "error": True,
                "done": True,
                "turns_used": self._turns_used,
                "max_turns": self._max_turns,
            }

        self._turns_used += 1
        handlers = {
            "bash": self._exec_bash,
            "view_file": self._exec_view_file,
            "edit_file": self._exec_edit_file,
            "git_diff": self._exec_git_diff,
        }
        handler = handlers.get(tool_name)
        if handler is None:
            result_str = f"Error: unknown tool {tool_name!r}"
            is_error = True
            extra: dict[str, Any] = {}
        else:
            result_str, is_error, extra = handler(args)

        self._tool_calls.append(
            {
                "turn": self._turns_used,
                "name": tool_name,
                "arguments": args,
                "result": result_str,
                "error": is_error,
            }
        )
        return {
            "tool_name": tool_name,
            "result": result_str,
            "error": is_error,
            "done": self._terminated,
            "turns_used": self._turns_used,
            "max_turns": self._max_turns,
            **extra,
        }

    def record_agent_message(self, content: str) -> None:
        if self._terminated:
            return
        self._agent_messages.append(str(content))

    def step_respond(self, content: str) -> dict[str, Any]:
        if self._current_task_id is None:
            raise BenchError(
                "runner.reset(task_id) must be called before step_respond()"
            )
        if self._terminated:
            return {
                "recorded": False,
                "content": str(content),
                "error": True,
                "turns_used": self._turns_used,
                "done": True,
            }
        text = str(content)
        self._agent_messages.append(text)
        if _STOP_SIGNAL in text:
            self._terminated = True
        return {
            "recorded": True,
            "content": text,
            "turns_used": self._turns_used,
            "done": self._terminated,
        }

    def finalize(
        self,
        agent_messages: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        if self._current_task_id is None or self._repo_dir is None:
            raise BenchError("runner.reset(task_id) must be called before finalize()")
        self._kill_all_tracked_pgids()
        outputs = list(self._agent_messages)
        if agent_messages and not self._terminated:
            outputs.extend(str(m) for m in agent_messages)
        self._terminated = True
        base_files = (self._world_inits.get(self._current_task_id) or {}).get(
            "base_files"
        ) or {}
        diff_out = _compute_pure_python_unified_diff(self._repo_dir, base_files)
        return {
            "task_id": self._current_task_id,
            "benchmark_id": self.benchmark_id,
            "domain": self.domain,
            "world_runtime": self.world_runtime,
            "runner_kind": self.runner_kind,
            "upstream_revision": self.upstream_revision,
            "base_commit": self._base_commit_sha,
            "git_diff": diff_out,
            "outputs": outputs,
            "turns_used": self._turns_used,
            "turns": self._turns_used,
            "tool_calls": copy.deepcopy(self._tool_calls),
            "max_turns": self._max_turns,
            "terminated": self._terminated,
            "errored": self._errored,
        }

    def grade_trial(
        self,
        raw_artifacts: Mapping[str, Any] | str | None = None,
        verifier_spec: Mapping[str, Any] | None = None,
        *,
        task_id: str | None = None,
        artifacts: Mapping[str, Any] | None = None,
        grader_user: str | None = None,
    ) -> dict[str, Any]:
        """Reconstruct clean grading repo from trusted base + allowed source edits, apply ``test_patch``, and run all tests."""
        effective_artifacts: Mapping[str, Any] | None = artifacts
        resolved_tid: str | None = task_id

        if isinstance(raw_artifacts, str):
            if resolved_tid is not None and resolved_tid != raw_artifacts:
                raise BenchError(
                    f"task_id mismatch: {resolved_tid!r} vs {raw_artifacts!r}"
                )
            resolved_tid = raw_artifacts
        elif isinstance(raw_artifacts, Mapping):
            effective_artifacts = raw_artifacts
            art_tid = raw_artifacts.get("task_id")
            if art_tid is not None:
                art_tid_str = str(art_tid)
                if resolved_tid is not None and resolved_tid != art_tid_str:
                    raise BenchError(
                        f"artifacts task_id mismatch: expected {resolved_tid!r}, got {art_tid_str!r}"
                    )
                resolved_tid = art_tid_str

        if (
            self._current_task_id is not None
            and resolved_tid is not None
            and resolved_tid != self._current_task_id
        ):
            raise BenchError(
                f"active task_id mismatch: runner holds {self._current_task_id!r}, got {resolved_tid!r}"
            )

        resolved_tid = resolved_tid or self._current_task_id
        if resolved_tid is None:
            raise BenchError("no active task_id to grade; call reset(task_id) first")

        if verifier_spec is not None:
            vf_tid = verifier_spec.get("task_id")
            if vf_tid is not None and str(vf_tid) != resolved_tid:
                raise BenchError(
                    f"verifier_spec task_id mismatch: expected {resolved_tid!r}, got {vf_tid!r}"
                )
            vf: Mapping[str, Any] | None = verifier_spec
        else:
            vf = self._verifier_tasks.get(resolved_tid)

        if vf is None:
            raise BenchError(
                f"held-out verifier ground truth not loaded for task {resolved_tid!r}"
            )

        self._terminated = True
        self._kill_all_tracked_pgids()

        turns_used = (
            int(effective_artifacts.get("turns_used", self._turns_used))
            if effective_artifacts is not None
            else self._turns_used
        )
        if self._max_turns is not None and turns_used > self._max_turns:
            return self._emit_swe_verdict(
                task_id=resolved_tid,
                passed=False,
                reward=0.0,
                timed_out=False,
                grading_status="graded",
                reason=f"exceeded max_turns ({turns_used} > {self._max_turns})",
                turns_used=turns_used,
                details={
                    "turns_used": turns_used,
                    "max_turns": self._max_turns,
                    "fail_to_pass_matched": False,
                    "pass_to_pass_matched": False,
                },
                f2p_matched=False,
                p2p_matched=False,
            )

        if self._repo_dir is None:
            return self._emit_swe_verdict(
                task_id=resolved_tid,
                passed=False,
                reward=0.0,
                timed_out=False,
                grading_status="graded",
                reason="repository missing after agent execution",
                turns_used=turns_used,
                details={
                    "turns_used": turns_used,
                    "max_turns": self._max_turns,
                    "fail_to_pass_matched": False,
                    "pass_to_pass_matched": False,
                },
                f2p_matched=False,
                p2p_matched=False,
            )

        base_files = (self._world_inits.get(resolved_tid) or {}).get("base_files") or {}
        passed, timed_out, grading_status, reason, details = _grade_swe_repo_patch(
            repo_dir=self._repo_dir,
            base_files=base_files,
            test_patch=str(vf.get("test_patch") or ""),
            held_out_test_files=vf.get("held_out_test_files") or {},
            fail_to_pass=vf.get("fail_to_pass") or (),
            pass_to_pass=vf.get("pass_to_pass") or (),
            test_command=vf.get("test_command"),
            timeout_seconds=self._test_timeout_seconds,
            grader_user=grader_user,
        )
        details["turns_used"] = turns_used
        details["max_turns"] = self._max_turns
        f2p_matched = bool(details.get("fail_to_pass_matched", False))
        p2p_matched = bool(details.get("pass_to_pass_matched", False))
        return self._emit_swe_verdict(
            task_id=resolved_tid,
            passed=passed,
            reward=1.0 if passed else 0.0,
            timed_out=timed_out,
            grading_status=grading_status,
            reason=reason,
            turns_used=turns_used,
            details=details,
            f2p_matched=f2p_matched,
            p2p_matched=p2p_matched,
        )

    def _emit_swe_verdict(
        self,
        *,
        task_id: str,
        passed: bool,
        reward: float,
        timed_out: bool,
        grading_status: str,
        reason: str,
        turns_used: int,
        details: Mapping[str, Any],
        f2p_matched: bool,
        p2p_matched: bool,
    ) -> dict[str, Any]:
        extra_fields = {
            "fail_to_pass_matched": bool(f2p_matched),
            "pass_to_pass_matched": bool(p2p_matched),
        }
        kwargs: dict[str, Any] = {
            "grader_kind": self.grader_kind,
            "benchmark_id": self.benchmark_id,
            "upstream_revision": self.upstream_revision,
            "task_id": task_id,
            "passed": passed,
            "reward": reward,
            "timed_out": timed_out,
            "errored": False,
            "grading_status": grading_status,
            "world_runtime": self.world_runtime,
            "verification_mode": self.verification_mode,
            "reason": reason,
            "turns_used": turns_used,
            "max_turns": self._max_turns,
            "details": details,
        }
        if "extra_fields" in inspect.signature(build_trusted_verdict).parameters:
            kwargs["extra_fields"] = extra_fields
            return build_trusted_verdict(**kwargs)
        verdict = build_trusted_verdict(**kwargs)
        verdict.update(extra_fields)
        return verdict

    # --- Sealing & Unpacking (T26 Two-Archive Boundary) ------------------------------

    def build_sealed_world_files(
        self,
        *,
        selected_task_ids: Sequence[str] | None = None,
        upstream_revision: str | None = None,
    ) -> tuple[dict[str, bytes], dict[str, bytes]]:
        """Build strictly separated ``(env_files, suite_files)`` for T26 two-archive sealing.

        - ``env_files``: ``world/*`` + ``scenarios/<slug>/scenario.json`` +
          ``scenarios/<slug>/world_init.json`` (base repo files ONLY; ZERO ``test_patch``,
          ZERO ``gold_patch``, ZERO ``known_failure`` markers).
        - ``suite_files``: ``verifier/index.json`` + ``verifier/scenarios/<slug>.json`` +
          ``user_simulator/index.json``.
        """
        task_ids = (
            list(selected_task_ids)
            if selected_task_ids is not None
            else list(self._agent_tasks.keys())
        )
        if not task_ids:
            raise BenchError("cannot seal benchmark bundle with zero tasks")
        for tid in task_ids:
            if tid not in self._agent_tasks:
                raise BenchError(
                    f"selected task_id {tid!r} not found in {self.benchmark_id!r}"
                )

        env_files: dict[str, bytes] = {}
        env_files["world/tools_schema.json"] = (
            json.dumps(self.list_tools(), indent=2, sort_keys=True, ensure_ascii=False)
            + "\n"
        ).encode("utf-8")
        world_cfg = {
            "world_runtime": self.world_runtime,
            "runner_kind": self.runner_kind,
            "benchmark_id": self.benchmark_id,
            "domain": self.domain,
            "grader_kind": self.grader_kind,
            "source_repo": self._config.source_repo,
            "license": self._config.license,
            "source_mode": self.source_mode,
            "source_digest": self.source_digest,
            "fixture_digest": self.fixture_digest,
            "verification_mode": self.verification_mode,
            "upstream_revision": upstream_revision or self.upstream_revision,
            "default_max_turns": self._max_turns,
            "command_timeout_seconds": self._command_timeout_seconds,
            "test_timeout_seconds": self._test_timeout_seconds,
        }
        env_files["world/world_config.json"] = (
            json.dumps(world_cfg, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        _attach_world_checksums(env_files)

        sc_index: dict[str, str] = {}
        vf_index: dict[str, str] = {}
        suite_files: dict[str, bytes] = {}

        for tid in task_ids:
            slug = safe_task_slug(tid)
            sc_rel = f"scenarios/{slug}/scenario.json"
            init_rel = f"scenarios/{slug}/world_init.json"
            sc_index[tid] = sc_rel
            agent_payload = {
                k: v for k, v in self._agent_tasks[tid].items() if k != "known_failure"
            }
            env_files[sc_rel] = (
                json.dumps(
                    agent_payload,
                    indent=2,
                    sort_keys=True,
                    ensure_ascii=False,
                )
                + "\n"
            ).encode("utf-8")
            env_files[init_rel] = (
                json.dumps(
                    {
                        "task_id": tid,
                        "slug": slug,
                        "domain": self.domain,
                        "initial_state": self._world_inits.get(tid) or {},
                    },
                    indent=2,
                    sort_keys=True,
                    ensure_ascii=False,
                )
                + "\n"
            ).encode("utf-8")

            if tid in self._verifier_tasks:
                vf_rel = f"verifier/scenarios/{slug}.json"
                vf_index[tid] = vf_rel
                suite_files[vf_rel] = (
                    json.dumps(
                        self._verifier_tasks[tid],
                        indent=2,
                        sort_keys=True,
                        ensure_ascii=False,
                    )
                    + "\n"
                ).encode("utf-8")

        env_files["scenarios/index.json"] = (
            json.dumps(sc_index, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        suite_files["verifier/index.json"] = (
            json.dumps(vf_index, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        suite_files["user_simulator/index.json"] = b"{}\n"
        return env_files, suite_files

    def seal_release_bundle(
        self,
        output_dir: str | Path,
        *,
        selected_task_ids: Sequence[str] | None = None,
        upstream_revision: str | None = None,
        parity_proof: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Write reproducible ``environment_release.tar.gz`` and ``suite_release.tar.gz``."""
        out = Path(output_dir).expanduser().resolve()
        out.mkdir(parents=True, exist_ok=True)
        env_files, suite_files = self.build_sealed_world_files(
            selected_task_ids=selected_task_ids,
            upstream_revision=upstream_revision,
        )
        release_manifest = {
            "benchmark_id": self.benchmark_id,
            "world_runtime": self.world_runtime,
            "runner_kind": self.runner_kind,
            "grader_kind": self.grader_kind,
            "source_mode": self.source_mode,
            "source_digest": self.source_digest,
            "fixture_digest": self.fixture_digest,
            "verification_mode": self.verification_mode,
            "upstream_revision": upstream_revision or self.upstream_revision,
            "sealed_scenario_count": len(
                json.loads(env_files["scenarios/index.json"].decode("utf-8"))
            ),
        }
        rel_bytes = (
            json.dumps(release_manifest, indent=2, sort_keys=True, ensure_ascii=False)
            + "\n"
        ).encode("utf-8")

        env_tar = out / "environment_release.tar.gz"
        env_digest = _write_reproducible_tar_gz(
            env_tar, {"release.json": rel_bytes, **env_files}
        )

        proofs_payload = {
            "benchmark_id": self.benchmark_id,
            "world_runtime": self.world_runtime,
            "runner_kind": self.runner_kind,
            "environment_release_digest": env_digest,
            "parity_proof": copy.deepcopy(dict(parity_proof))
            if parity_proof is not None
            else None,
        }
        proofs_bytes = (
            json.dumps(proofs_payload, indent=2, sort_keys=True, ensure_ascii=False)
            + "\n"
        ).encode("utf-8")
        suite_tar = out / "suite_release.tar.gz"
        suite_digest = _write_reproducible_tar_gz(
            suite_tar,
            {"release.json": rel_bytes, "proofs.json": proofs_bytes, **suite_files},
        )
        return {
            "output_dir": str(out),
            "world_runtime": self.world_runtime,
            "environment_release": str(env_tar),
            "environment_release_digest": env_digest,
            "suite_release": str(suite_tar),
            "suite_release_digest": suite_digest,
        }

    @classmethod
    def from_sealed_release(
        cls,
        env_archive: str | Path,
        *,
        suite_archive: str | Path | None = None,
        suite_path: str | Path | None = None,
        expected_env_digest: str | None = None,
        max_turns: int | None = None,
        load_verifier: bool = True,
    ) -> RepoPatchSWERunner:
        """Boot ``RepoPatchSWERunner`` purely from sealed release archive(s) or unpacked dir."""
        env_root, suite_root, temp_dir = _resolve_unpacked_release_dirs(
            env_archive,
            suite_archive=suite_archive,
            suite_path=suite_path,
            expected_env_digest=expected_env_digest,
        )
        try:
            _verify_sealed_release_integrity(env_root)
            cfg = json.loads(
                (env_root / "world" / "world_config.json").read_text(encoding="utf-8")
            )
            if cfg.get("world_runtime") != WORLD_RUNTIME_SWE_REPO_PATCH:
                raise BenchError(
                    f"expected world_runtime={WORLD_RUNTIME_SWE_REPO_PATCH!r}, "
                    f"got {cfg.get('world_runtime')!r}"
                )
            agent_tasks, world_inits, _, verifier_tasks = _load_scenarios_from_roots(
                env_root, suite_root, load_verifier=load_verifier
            )
            return cls(
                benchmark_id=str(cfg["benchmark_id"]),
                upstream_revision=str(cfg.get("upstream_revision") or "sealed"),
                max_turns=(
                    max_turns
                    if max_turns is not None
                    else cfg.get("default_max_turns", DEFAULT_MAX_TURNS)
                ),
                command_timeout_seconds=cfg.get("command_timeout_seconds"),
                test_timeout_seconds=cfg.get("test_timeout_seconds"),
                _agent_tasks=agent_tasks,
                _world_inits=world_inits,
                _verifier_tasks=verifier_tasks,
                _source_mode=str(cfg.get("source_mode") or "sealed_release"),
                _source_digest=str(cfg.get("source_digest") or ""),
                _verification_mode=str(
                    cfg.get("verification_mode") or VERIFICATION_MODE_BUNDLED_SUITE
                ),
                _temp_dir=temp_dir,
            )
        except Exception:
            if temp_dir is not None:
                temp_dir.cleanup()
            raise

    # --- Reference Parity Verification -----------------------------------------------

    def run_reference_parity(
        self,
        *,
        runtime_config: Mapping[str, Any] | None = None,
        upstream_runtime_config: Mapping[str, Any] | None = None,
        sample_size: int | None = None,
    ) -> dict[str, Any]:
        """Replay gold fixes & known-failure control in real isolated Git repos with held-out ``test_patch``."""
        override_max_turns = (
            int(runtime_config["max_turns"])
            if runtime_config and "max_turns" in runtime_config
            else self._max_turns
        )
        override_timeout = (
            float(runtime_config["timeout_seconds"])
            if runtime_config and "timeout_seconds" in runtime_config
            else self._command_timeout_seconds
        )

        all_ids = list(self._agent_tasks.keys())
        kf_ids = [tid for tid in all_ids if self._is_known_failure_task(tid)]
        normal_ids = [tid for tid in all_ids if tid not in kf_ids]
        if sample_size is not None:
            normal_ids = normal_ids[: max(1, sample_size - len(kf_ids))]
        selected_ids = normal_ids + kf_ids

        orig_max_turns = self._max_turns
        orig_cmd_timeout = self._command_timeout_seconds
        self._max_turns = override_max_turns
        self._command_timeout_seconds = override_timeout

        rows: list[dict[str, Any]] = []
        matched = 0
        known_failure_matched = False
        first_mismatch: dict[str, Any] | None = None

        if runtime_config is not None and upstream_runtime_config is not None:
            for key in sorted(
                set(runtime_config.keys()) | set(upstream_runtime_config.keys())
            ):
                if runtime_config.get(key) != upstream_runtime_config.get(key):
                    first_mismatch = {
                        "task": "__runtime_config__",
                        "why": (
                            f"Hosted {key}={runtime_config.get(key)!r} deviates from "
                            f"upstream {upstream_runtime_config.get(key)!r}."
                        ),
                        "fix_action": "match_upstream_config",
                        "fix_label": "Match upstream config",
                        "config_key": key,
                        "current_value": runtime_config.get(key),
                        "upstream_value": upstream_runtime_config.get(key),
                    }
                    break

        try:
            for tid in selected_ids:
                vf = self._verifier_tasks.get(tid)
                if vf is None:
                    raise BenchError(
                        f"cannot run reference parity without held-out verifier for {tid!r}"
                    )
                expected_verdict = str(vf.get("expected_verdict") or "pass")
                is_kf = bool(vf.get("known_failure"))
                self.reset(tid)
                try:
                    gold_edits = vf.get("gold_edits") or ()
                    for edit in gold_edits:
                        self.call_tool(
                            "edit_file",
                            {
                                "path": str(edit["path"]),
                                "old_text": str(edit.get("old_text", "")),
                                "new_text": str(edit.get("new_text", "")),
                            },
                        )
                    if not gold_edits and vf.get("gold_patch") and self._repo_dir:
                        patch_tmp = Path(tempfile.mkdtemp(prefix="alk_swe_gold_"))
                        try:
                            os.chmod(patch_tmp, 0o700)
                            pf = patch_tmp / "gold.patch"
                            pf.write_text(str(vf["gold_patch"]), encoding="utf-8")
                            os.chmod(pf, 0o600)
                            _run_subprocess_bounded(
                                [
                                    "git",
                                    *_SAFE_GIT_ARGS,
                                    "apply",
                                    "--whitespace=nowarn",
                                    str(pf),
                                ],
                                cwd=self._repo_dir,
                                env=_scrubbed_repo_env(patch_tmp),
                                timeout_seconds=15.0,
                            )
                        finally:
                            _force_rmtree(patch_tmp)
                    artifacts = self.finalize()
                    verdict = self.grade_trial(artifacts, vf)
                finally:
                    self._cleanup_repo()

                actual_verdict = "pass" if verdict.get("passed") else "fail"
                is_match = actual_verdict == expected_verdict
                if is_match:
                    matched += 1
                    if is_kf:
                        known_failure_matched = True
                elif first_mismatch is None:
                    first_mismatch = {
                        "task": tid,
                        "why": (
                            f"{tid} expected {expected_verdict!r} but got "
                            f"{actual_verdict!r} ({verdict.get('reason') or ''})"
                        ),
                        "fix_action": "match_upstream_config",
                        "fix_label": "Match upstream config",
                    }
                rows.append(
                    {
                        "task": tid,
                        "upstream": expected_verdict,
                        "hosted": actual_verdict,
                        "match": is_match,
                        "known_failure": is_kf,
                    }
                )
        finally:
            self._max_turns = orig_max_turns
            self._command_timeout_seconds = orig_cmd_timeout

        total = len(rows)
        kf_task = kf_ids[0] if kf_ids else None
        is_matched = (
            total > 0
            and matched == total
            and first_mismatch is None
            and (not kf_ids or known_failure_matched)
        )
        return {
            "benchmark_id": self.benchmark_id,
            "runner_kind": self.runner_kind,
            "world_runtime": self.world_runtime,
            "verification_mode": self.verification_mode,
            "source_mode": self.source_mode,
            "source_digest": self.source_digest,
            "fixture_digest": self.fixture_digest,
            "rows": rows,
            "matched": matched,
            "total": total,
            "is_matched": is_matched,
            "passed": is_matched,
            "known_failures": len(kf_ids),
            "known_failure_task": kf_task,
            "known_failure_matched": known_failure_matched,
            "known_failure_verified": known_failure_matched,
            "mismatch": first_mismatch,
        }


register_benchmark_runner(
    RUNNER_KIND_REPO_PATCH_SWE,
    world_runtime=WORLD_RUNTIME_SWE_REPO_PATCH,
    runner_cls=RepoPatchSWERunner,
)

__all__ = [
    "DEFAULT_COMMAND_TIMEOUT_S",
    "DEFAULT_TEST_TIMEOUT_S",
    "GRADER_KIND_SWE_REPO_PATCH",
    "MAX_TOOL_OUTPUT_BYTES",
    "MAX_VIEW_FILE_BYTES",
    "SUPPORTED_SWE_BENCHMARKS",
    "SWE_BENCHMARK_CONFIGS",
    "RepoPatchSWEEpisode",
    "RepoPatchSWERunner",
    "SWEBenchmarkConfig",
]
