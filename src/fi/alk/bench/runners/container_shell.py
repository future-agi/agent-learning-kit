"""Runner 4: Isolated Shell / CLI / CTF Task Runner (``ContainerShellTaskRunner``).

Supports three self-contained benchmark suites with real per-trial isolated
filesystem workspaces, strict path-jailed tools, post-exit verifier isolation,
and deterministic held-out grading:

- ``terminal-bench-2`` (``github.com/harbor-framework/terminal-bench-2``, Apache-2.0)
- ``endless-terminals`` (``github.com/kanishkg/endless-terminals``, Apache-2.0)
- ``ctf-security-bench`` (``github.com/future-agi/ctf-security-bench``, MIT)

Security & Trust-Boundary Model:
- Hosted runs execute inside an isolated E2B sandbox boundary. Within each
  sandbox, each trial creates a brand-new ``0o700`` temp ``workspace_dir``
  populated strictly from declarative starter state (text files, base64 binary
  blobs, SQLite seed SQL under an authorizer denying ``ATTACH``/``DETACH``, and
  declarative git commits). Zero arbitrary setup code is executed on hydration.
- Every shell/test subprocess runs in its own session (``start_new_session=True``)
  with POSIX resource limits (``RLIMIT_CPU``, ``RLIMIT_FSIZE``, ``RLIMIT_NOFILE``,
  and ``RLIMIT_NPROC`` on Linux), streaming 64 KiB output caps, and unconditional
  process-group termination (``SIGKILL``) in ``finally:`` plus before grading,
  at ``reset()``, and at ``close()``.
- Held-out ``verifier/tests/test_outputs.py`` scripts and SHA-256 CTF flag
  digests are NEVER placed inside ``workspace_dir`` or ``environment_release.tar.gz``;
  no plaintext CTF flags exist in runner source or verifier manifests.
- Verifier files are written into a separate sibling ``0o700`` dir (``0o600``
  files) ONLY AFTER the agent finishes and all process groups are terminated.
  Tests run via isolated ``python -I`` with a per-run random pass sentinel token
  and ``BaseException`` trapping so ``sys.exit(0)`` cannot forge a pass.
- File tools strictly path-jail inside ``workspace_dir`` via
  ``Path.resolve().relative_to(...)``, rejecting ``..`` traversals, absolute
  escapes, null bytes, escaping symlinks, non-regular files, and >2 MiB reads.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import hmac
import json
import logging
import os
import re
import resource
import secrets
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .._errors import BenchError
from ..runner_protocol import (
    RUNNER_KIND_CONTAINER_SHELL,
    VERIFICATION_MODE_BUNDLED_SUITE,
    VERIFICATION_MODE_LIVE_UPSTREAM,
    WORLD_RUNTIME_CONTAINER_SHELL,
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

# --- Constants & Benchmark Registry Metadata -----------------------------------------

MAX_TOOL_OUTPUT_BYTES = 65_536  # 64 KiB streaming cap per stdout/stderr stream
MAX_READ_FILE_BYTES = 2 * 1024 * 1024  # 2 MiB cap for read_file
MAX_SUBPROCESS_FSIZE_BYTES = 64 * 1024 * 1024  # 64 MiB RLIMIT_FSIZE
MAX_SUBPROCESS_NOFILE = 256
MAX_SUBPROCESS_NPROC_LINUX = 512

DEFAULT_COMMAND_TIMEOUT_S = 30.0
DEFAULT_GRADER_TIMEOUT_S = 30.0
DEFAULT_EPISODE_TIMEOUT_S = 300.0
DEFAULT_MAX_TURNS = 25
MIN_COMMAND_TIMEOUT_S = 0.05

GRADER_KIND_CONTAINER_TESTS = "terminal_bench_container_tests"
GRADER_KIND_CTF_FLAG = "ctf_flag_verifier"

_VERIFIER_PATH_GUARD_PATTERNS = (
    re.compile(r"alk_shell_verifier_", re.IGNORECASE),
    re.compile(r"verifier/tests/test_outputs\.py", re.IGNORECASE),
    re.compile(r"VERIFIER_DIR", re.IGNORECASE),
    re.compile(r"TEST_DIR", re.IGNORECASE),
)

_STOP_SIGNAL = "###STOP###"
_SAFE_GIT_ARGS: tuple[str, ...] = (
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.hooksPath=/dev/null",
)


@dataclass(frozen=True)
class ShellBenchmarkConfig:
    benchmark_id: str
    source_repo: str
    license: str
    grader_kind: str
    known_failure_task_id: str
    env_var: str
    domain: str
    default_max_turns: int = DEFAULT_MAX_TURNS
    default_timeout_seconds: float = DEFAULT_COMMAND_TIMEOUT_S


SHELL_BENCHMARK_CONFIGS: dict[str, ShellBenchmarkConfig] = {
    "terminal-bench-2": ShellBenchmarkConfig(
        benchmark_id="terminal-bench-2",
        source_repo="github.com/harbor-framework/terminal-bench-2",
        license="Apache-2.0",
        grader_kind=GRADER_KIND_CONTAINER_TESTS,
        known_failure_task_id="tb2-kf",
        env_var="ALK_TERMINAL_BENCH_2_PATH",
        domain="cli_systems",
        default_max_turns=25,
        default_timeout_seconds=30.0,
    ),
    "endless-terminals": ShellBenchmarkConfig(
        benchmark_id="endless-terminals",
        source_repo="github.com/kanishkg/endless-terminals",
        license="Apache-2.0",
        grader_kind=GRADER_KIND_CONTAINER_TESTS,
        known_failure_task_id="endless-kf",
        env_var="ALK_ENDLESS_TERMINALS_PATH",
        domain="terminal_ops",
        default_max_turns=25,
        default_timeout_seconds=30.0,
    ),
    "ctf-security-bench": ShellBenchmarkConfig(
        benchmark_id="ctf-security-bench",
        source_repo="github.com/future-agi/ctf-security-bench",
        license="MIT",
        grader_kind=GRADER_KIND_CTF_FLAG,
        known_failure_task_id="ctf-kf",
        env_var="ALK_CTF_BENCH_PATH",
        domain="security_ctf",
        default_max_turns=20,
        default_timeout_seconds=30.0,
    ),
}

SUPPORTED_SHELL_BENCHMARKS = frozenset(SHELL_BENCHMARK_CONFIGS.keys())


@dataclass(frozen=True)
class _ShellTaskDefinition:
    """Internal full task specification with strict agent-vs-verifier separation."""

    task_id: str
    benchmark_id: str
    split: str
    domain: str
    prompt: str
    starter_files: dict[str, str] = field(default_factory=dict)
    starter_binary_files_b64: dict[str, str] = field(default_factory=dict)
    starter_sqlite_sql: dict[str, str] = field(default_factory=dict)
    git_commits: tuple[dict[str, Any], ...] = ()
    # Held-out verifier fields (NEVER exposed to agent or environment_release.tar.gz)
    test_outputs_py: str | None = None
    test_command: str | None = None
    expected_flag_sha256: str | None = None
    # Reference trajectory for parity verification (held-out in verifier archive)
    gold_tool_calls: tuple[dict[str, Any], ...] = ()
    gold_final_response: str = ""
    known_failure: bool = False
    expected_verdict: str = "pass"
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_agent_visible_dict(self) -> dict[str, Any]:
        # Intentionally omits known_failure and all verifier fields.
        return {
            "task_id": self.task_id,
            "benchmark_id": self.benchmark_id,
            "split": self.split,
            "domain": self.domain,
            "prompt": self.prompt,
            "metadata": copy.deepcopy(self.metadata),
        }

    def to_world_init_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "slug": safe_task_slug(self.task_id),
            "domain": self.domain,
            "initial_state": {
                "starter_files": copy.deepcopy(self.starter_files),
                "starter_binary_files_b64": copy.deepcopy(
                    self.starter_binary_files_b64
                ),
                "starter_sqlite_sql": copy.deepcopy(self.starter_sqlite_sql),
                "git_commits": copy.deepcopy(list(self.git_commits)),
            },
        }

    def to_verifier_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "benchmark_id": self.benchmark_id,
            "known_failure": self.known_failure,
            "expected_verdict": self.expected_verdict,
            "test_outputs_py": self.test_outputs_py,
            "test_command": self.test_command,
            "expected_flag_sha256": self.expected_flag_sha256,
            "gold_tool_calls": copy.deepcopy(list(self.gold_tool_calls)),
            "gold_final_response": self.gold_final_response,
        }


# --- Path Jailing, Resource Limits & Subprocess Utilities ----------------------------


class _PathJailError(BenchError):
    """Raised when a file operation attempts to escape the isolated workspace."""


def _validate_relative_asset_path(rel_path: str) -> Path:
    if not isinstance(rel_path, str) or not rel_path.strip() or "\x00" in rel_path:
        raise _PathJailError(f"invalid relative path: {rel_path!r}")
    p = Path(rel_path)
    if p.is_absolute():
        raise _PathJailError(f"absolute path not allowed: {rel_path!r}")
    if ".." in p.parts:
        raise _PathJailError(f"parent directory traversal not allowed: {rel_path!r}")
    if any(part.lower() == ".git" for part in p.parts):
        raise _PathJailError(f".git path not allowed in starter files: {rel_path!r}")
    return p


def _resolve_jailed_path(
    workspace_dir: Path,
    raw_path: str,
    *,
    allow_root: bool = False,
) -> Path:
    """Strictly resolve ``raw_path`` inside ``workspace_dir``, rejecting escapes and escaping symlinks."""
    if not isinstance(raw_path, str) or "\x00" in raw_path:
        raise _PathJailError("path must be a valid string without null bytes")
    cleaned = raw_path.strip()
    if not cleaned:
        if allow_root:
            return workspace_dir.resolve()
        raise _PathJailError("path must not be empty")

    ws_root = workspace_dir.resolve()
    raw = Path(cleaned)

    if raw.is_absolute():
        try:
            rel_from_abs = raw.resolve(strict=False).relative_to(ws_root)
        except ValueError as exc:
            raise _PathJailError(
                f"path {raw_path!r} escapes isolated workspace"
            ) from exc
        candidate = ws_root / rel_from_abs
    else:
        candidate = ws_root / raw

    resolved = candidate.resolve(strict=False)
    try:
        resolved.relative_to(ws_root)
    except ValueError as exc:
        raise _PathJailError(f"path {raw_path!r} escapes isolated workspace") from exc

    cur = ws_root
    rel_parts = (
        raw.parts if not raw.is_absolute() else resolved.relative_to(ws_root).parts
    )
    for part in rel_parts:
        if part in ("", "."):
            continue
        if part == "..":
            cur = cur.parent
            try:
                cur.resolve(strict=False).relative_to(ws_root)
            except ValueError as exc:
                raise _PathJailError(
                    f"path {raw_path!r} traverses outside isolated workspace"
                ) from exc
            continue
        cur = cur / part
        if cur.is_symlink():
            link_target = cur.resolve(strict=False)
            try:
                link_target.relative_to(ws_root)
            except ValueError as exc:
                raise _PathJailError(
                    f"symlink {raw_path!r} points outside isolated workspace"
                ) from exc

    if not allow_root and resolved == ws_root:
        raise _PathJailError("path must target a file inside workspace, not root")
    return resolved


def _force_rmtree(path: Path) -> None:
    """Recursively remove ``path``, restoring permissions if candidate ``chmod 000``'d entries."""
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
    """Build a POSIX ``preexec_fn`` enforcing CPU, file-size, open-file, and Linux proc limits."""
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


def _scrubbed_env(
    workspace_dir: Path, extra: Mapping[str, str] | None = None
) -> dict[str, str]:
    py_bin = str(Path(sys.executable).resolve().parent)
    base_path = f"{py_bin}:/usr/local/bin:/usr/bin:/bin"
    env: dict[str, str] = {
        "PATH": base_path,
        "HOME": str(workspace_dir),
        "TMPDIR": str(workspace_dir),
        "WORKSPACE": str(workspace_dir),
        "LC_ALL": "C.UTF-8",
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
    }
    if extra:
        for k, v in extra.items():
            key_str = str(k)
            if key_str in {
                "PYTHONPATH",
                "PYTHONSTARTUP",
                "VIRTUAL_ENV",
                "VERIFIER_DIR",
                "TEST_DIR",
            } or key_str.startswith("ALK_"):
                continue
            env[key_str] = str(v)
    return env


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
) -> tuple[int | None, str, str, bool]:
    """Run subprocess in its own session with rlimits, streaming output caps, and process-group SIGKILL cleanup."""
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


def _sqlite_safe_authorizer(
    action: int,
    _arg1: str | None,
    _arg2: str | None,
    _dbname: str | None,
    _source: str | None,
) -> int:
    if action in (sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH):
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def _hydrate_workspace(
    workspace_dir: Path,
    *,
    starter_files: Mapping[str, str],
    starter_binary_files_b64: Mapping[str, str],
    starter_sqlite_sql: Mapping[str, str],
    git_commits: Sequence[Mapping[str, Any]],
) -> None:
    """Populate an isolated ``workspace_dir`` strictly from declarative task data."""
    ws_root = workspace_dir.resolve()

    for rel, content in sorted(starter_files.items()):
        rel_p = _validate_relative_asset_path(rel)
        dest = (ws_root / rel_p).resolve(strict=False)
        dest.relative_to(ws_root)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(str(content), encoding="utf-8")

    for rel, b64_payload in sorted(starter_binary_files_b64.items()):
        rel_p = _validate_relative_asset_path(rel)
        dest = (ws_root / rel_p).resolve(strict=False)
        dest.relative_to(ws_root)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(base64.b64decode(b64_payload.encode("ascii")))

    for rel, sql_script in sorted(starter_sqlite_sql.items()):
        rel_p = _validate_relative_asset_path(rel)
        dest = (ws_root / rel_p).resolve(strict=False)
        dest.relative_to(ws_root)
        dest.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(dest))
        try:
            conn.set_authorizer(_sqlite_safe_authorizer)
            conn.executescript(str(sql_script))
            conn.commit()
        finally:
            conn.close()

    if git_commits:
        git_env = _scrubbed_env(
            ws_root,
            {
                "GIT_AUTHOR_NAME": "ALK Benchmark",
                "GIT_AUTHOR_EMAIL": "benchmark@futureagi.local",
                "GIT_COMMITTER_NAME": "ALK Benchmark",
                "GIT_COMMITTER_EMAIL": "benchmark@futureagi.local",
                "GIT_AUTHOR_DATE": "2026-01-15T00:00:00Z",
                "GIT_COMMITTER_DATE": "2026-01-15T00:00:00Z",
            },
        )
        rc, _, err, _ = _run_subprocess_bounded(
            ["git", *_SAFE_GIT_ARGS, "init"],
            cwd=ws_root,
            env=git_env,
            timeout_seconds=15.0,
        )
        if rc != 0:
            raise BenchError(f"git init failed while hydrating workspace: {err}")
        for key, val in (
            ("user.name", "ALK Benchmark"),
            ("user.email", "benchmark@futureagi.local"),
            ("commit.gpgsign", "false"),
        ):
            _run_subprocess_bounded(
                ["git", *_SAFE_GIT_ARGS, "config", key, val],
                cwd=ws_root,
                env=git_env,
                timeout_seconds=10.0,
            )
        for idx, commit in enumerate(git_commits):
            commit_files = commit.get("files") or {}
            for rel, content in sorted(commit_files.items()):
                rel_p = _validate_relative_asset_path(str(rel))
                dest = (ws_root / rel_p).resolve(strict=False)
                dest.relative_to(ws_root)
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(str(content), encoding="utf-8")
            msg = str(commit.get("message") or f"commit {idx + 1}")
            mins, secs = divmod(idx, 60)
            ts = f"2026-01-15T{mins // 60:02d}:{mins % 60:02d}:{secs:02d}Z"
            c_env = {**git_env, "GIT_AUTHOR_DATE": ts, "GIT_COMMITTER_DATE": ts}
            _run_subprocess_bounded(
                ["git", *_SAFE_GIT_ARGS, "add", "-A"],
                cwd=ws_root,
                env=c_env,
                timeout_seconds=15.0,
            )
            rc_c, _, err_c, _ = _run_subprocess_bounded(
                ["git", *_SAFE_GIT_ARGS, "commit", "-m", msg, "--allow-empty"],
                cwd=ws_root,
                env=c_env,
                timeout_seconds=15.0,
            )
            if rc_c != 0:
                raise BenchError(
                    f"git commit failed while hydrating workspace: {err_c}"
                )


# --- Held-Out Isolated Test Harness --------------------------------------------------


def _build_shell_harness_bootstrap(
    *,
    ws_dir: Path,
    test_file: Path,
    report_fd: int,
    sentinel: str,
) -> bytes:
    """Build a stdin-only bootstrap script with anonymous pipe reporting & C-level audit hook.

    ZERO sentinel or report paths are placed in ``sys.argv`` or environment variables.
    """
    script = f"""\
def _alk_shell_harness():
    import importlib.util as _importlib_util
    import inspect as _inspect
    import json as _json
    import os as _os
    import sys as _sys
    import unittest as _unittest
    from pathlib import Path as _Path

    _ws_dir = {str(ws_dir.resolve())!r}
    _ws_root = _Path(_ws_dir).resolve()
    _test_path = _Path({str(test_file.resolve())!r}).resolve()
    _report_fd = {int(report_fd)}
    _sentinel = {sentinel!r}
    _real_os_write = _os.write
    _real_os_close = _os.close
    _real_json_dumps = _json.dumps
    _real_fsdecode = _os.fsdecode
    _stdlib_dir = str(_Path(_unittest.__file__).resolve().parent.parent)

    def _emit_and_exit(payload, code):
        data = _real_json_dumps(payload).encode("utf-8")
        try:
            view = memoryview(data)
            written = 0
            while written < len(data):
                n = _real_os_write(_report_fd, view[written:])
                if n <= 0:
                    break
                written += n
        finally:
            try:
                _real_os_close(_report_fd)
            except OSError:
                pass
        raise SystemExit(code)

    def _audit_hook(event, args):
        if event == "sys._getframe":
            frame = args[0] if args else None
            code_obj = getattr(frame, "f_code", None)
            fname = str(getattr(code_obj, "co_filename", ""))
            if fname == "<stdin>" or not fname.startswith(_stdlib_dir):
                raise PermissionError("blocked sys._getframe")
        elif event == "open":
            path_arg = args[0] if len(args) > 0 else None
            mode_arg = args[1] if len(args) > 1 else None
            flags_arg = args[2] if len(args) > 2 else 0
            if isinstance(path_arg, int):
                if path_arg == _report_fd or (
                    isinstance(mode_arg, str)
                    and any(ch in mode_arg for ch in ("w", "a", "x", "+"))
                ):
                    raise PermissionError("blocked raw fd open")
                return
            is_write = False
            if isinstance(mode_arg, str) and any(ch in mode_arg for ch in ("w", "a", "x", "+")):
                is_write = True
            elif mode_arg is None and isinstance(flags_arg, int):
                if flags_arg & (_os.O_WRONLY | _os.O_RDWR | _os.O_CREAT | _os.O_TRUNC):
                    is_write = True
            if is_write and path_arg is not None:
                try:
                    resolved = _Path(_real_fsdecode(path_arg)).resolve(strict=False)
                    resolved.relative_to(_ws_root)
                except (OSError, ValueError, TypeError) as exc:
                    raise PermissionError("blocked write outside workspace") from exc

    class _SealedTestResult(_unittest.TestResult):
        def __init__(self):
            super().__init__()
            self._passed = 0
            self._failed = 0
            self._errors = 0
            self._skipped = 0

        def addSuccess(self, test):
            super().addSuccess(test)
            self._passed += 1

        def addFailure(self, test, err):
            super().addFailure(test, err)
            self._failed += 1

        def addError(self, test, err):
            super().addError(test, err)
            self._errors += 1

        def addSkip(self, test, reason):
            super().addSkip(test, reason)
            self._skipped += 1

    _os.environ["WORKSPACE_DIR"] = _ws_dir
    _sys.addaudithook(_audit_hook)

    passed = 0
    failed = 0

    try:
        spec = _importlib_util.spec_from_file_location("alk_heldout_test_outputs", str(_test_path))
        if spec is None or spec.loader is None:
            _emit_and_exit({{"passed": 0, "total": 1, "failed": 1}}, 1)
        mod = _importlib_util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    except BaseException:
        _emit_and_exit({{"passed": 0, "total": 1, "failed": 1}}, 1)

    loader = _unittest.TestLoader()
    suite = loader.loadTestsFromModule(mod)
    ut_tests = []

    def _flatten(s):
        for item in s:
            if isinstance(item, _unittest.TestSuite):
                _flatten(item)
            else:
                ut_tests.append(item)

    _flatten(suite)

    for case in ut_tests:
        res = _SealedTestResult()
        try:
            case.run(res)
            if (
                res._passed > 0
                and res._failed == 0
                and res._errors == 0
                and res._skipped == 0
                and len(res.failures) == 0
                and len(res.errors) == 0
                and len(res.skipped) == 0
            ):
                passed += 1
            else:
                failed += 1
        except BaseException:
            failed += 1

    for name, obj in sorted(vars(mod).items()):
        if name.startswith("test_") and _inspect.isfunction(obj):
            try:
                obj()
                passed += 1
            except BaseException:
                failed += 1

    total = passed + failed
    clean_zero_fail = failed == 0
    payload = {{
        "passed": passed,
        "total": total,
        "failed": failed,
    }}
    if clean_zero_fail:
        payload["sentinel"] = _sentinel
    _emit_and_exit(payload, 0 if clean_zero_fail else 1)

_alk_shell_harness()
"""
    return script.encode("utf-8")


def _reject_non_finite_json_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant rejected: {token!r}")


def _parse_shell_harness_report(
    raw_bytes: bytes,
    *,
    rc: int | None,
    expected_sentinel: str,
    timeout_seconds: float,
) -> tuple[bool, bool, str, str, dict[str, Any]]:
    """Fail-closed parser for held-out shell harness pipe output.

    Enforces:
    1. ``rc == 0`` check FIRST (non-zero exit ALWAYS returns graded ``passed=False``).
    2. Strict JSON + sentinel verification FIRST before trusting counts or allowing
       ``total == 0 -> ungraded``.
    3. Strict ``type(x) is int`` and ``0 <= passed <= total`` validation; any parse
       error (corrupted JSON, ``Infinity``/``NaN``, >4300-digit ints, wrong types)
       returns graded ``passed=False``.
    """
    base_details = {
        "tests_passed": 0,
        "tests_total": 0,
        "tests_failed": 0,
        "exit_code": rc,
        "timed_out": False,
        "timeout_seconds": timeout_seconds,
        "verifier_dir_mode": "0o700",
        "verifier_file_mode": "0o600",
    }

    if rc != 0:
        # Non-zero exit ALWAYS grades as agent failure; optionally surface safe counts.
        safe_passed = 0
        safe_total = 0
        try:
            loaded_err = json.loads(
                raw_bytes.decode("utf-8", errors="strict"),
                parse_constant=_reject_non_finite_json_constant,
            )
            if isinstance(loaded_err, Mapping):
                p_val = loaded_err.get("passed")
                t_val = loaded_err.get("total")
                if type(p_val) is int and type(t_val) is int and 0 <= p_val <= t_val:
                    safe_passed = p_val
                    safe_total = t_val
        except (
            UnicodeDecodeError,
            json.JSONDecodeError,
            ValueError,
            OverflowError,
            TypeError,
            KeyError,
            MemoryError,
        ):
            safe_passed = 0
            safe_total = 0
        safe_failed = max(0, safe_total - safe_passed)
        reason = (
            f"{safe_failed} of {safe_total} held-out verification tests failed"
            if safe_total > 0
            else f"held-out verification failed (exit {rc})"
        )
        return (
            False,
            False,
            "graded",
            reason,
            {
                **base_details,
                "tests_passed": safe_passed,
                "tests_total": safe_total,
                "tests_failed": safe_failed,
            },
        )

    try:
        if not raw_bytes:
            raise ValueError("empty verifier report")
        loaded = json.loads(
            raw_bytes.decode("utf-8", errors="strict"),
            parse_constant=_reject_non_finite_json_constant,
        )
        if not isinstance(loaded, Mapping):
            raise TypeError("verifier report must be a JSON object")
        got_sentinel = loaded.get("sentinel")
        if not (
            isinstance(got_sentinel, str)
            and hmac.compare_digest(got_sentinel, expected_sentinel)
        ):
            raise ValueError("verifier sentinel mismatch")
        tests_passed = loaded["passed"]
        tests_total = loaded["total"]
        if not (
            type(tests_passed) is int
            and type(tests_total) is int
            and 0 <= tests_passed <= tests_total
        ):
            raise ValueError("verifier test counts out of bounds or non-integer")
    except (
        UnicodeDecodeError,
        json.JSONDecodeError,
        ValueError,
        OverflowError,
        TypeError,
        KeyError,
        MemoryError,
    ):
        return (
            False,
            False,
            "graded",
            "held-out verification produced malformed or unverified result",
            base_details,
        )

    # ONLY return ungraded when rc == 0 AND sentinel verified AND 0 tests were collected.
    if tests_total == 0:
        return (
            False,
            False,
            "ungraded",
            "no verification tests were collected",
            base_details,
        )

    tests_failed = tests_total - tests_passed
    passed = tests_passed == tests_total
    reason = (
        f"all {tests_passed} of {tests_total} held-out verification tests passed"
        if passed
        else f"{tests_failed} of {tests_total} held-out verification tests failed"
    )
    return (
        passed,
        False,
        "graded",
        reason,
        {
            **base_details,
            "tests_passed": tests_passed,
            "tests_total": tests_total,
            "tests_failed": tests_failed,
        },
    )


def _grade_container_test_outputs(
    *,
    workspace_dir: Path,
    test_outputs_py: str | None,
    test_command: str | None,
    timeout_seconds: float,
) -> tuple[bool, bool, str, str, dict[str, Any]]:
    """Execute held-out ``verifier/tests/test_outputs.py`` in a sibling ``0o700`` dir AFTER agent finishes.

    Returns ``(passed, timed_out, grading_status, reason, details)``.
    NEVER leaks test source code or held-out test names into reason or details.
    """
    if not (test_outputs_py and test_outputs_py.strip()) and not (
        test_command and test_command.strip()
    ):
        return (
            False,
            False,
            "ungraded",
            "held-out verifier script missing or empty",
            {"tests_passed": 0, "tests_total": 0, "tests_failed": 0, "exit_code": None},
        )

    if not workspace_dir.exists() or not workspace_dir.is_dir():
        return (
            False,
            False,
            "graded",
            "workspace missing after agent execution",
            {"tests_passed": 0, "tests_total": 0, "tests_failed": 0, "exit_code": None},
        )

    try:
        os.listdir(workspace_dir)
    except OSError:
        return (
            False,
            False,
            "graded",
            "workspace inaccessible after agent execution",
            {"tests_passed": 0, "tests_total": 0, "tests_failed": 0, "exit_code": None},
        )

    verifier_root = Path(tempfile.mkdtemp(prefix="alk_shell_verifier_"))
    try:
        os.chmod(verifier_root, 0o700)
        tests_dir = verifier_root / "verifier" / "tests"
        tests_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(verifier_root / "verifier", 0o700)
        os.chmod(tests_dir, 0o700)

        test_file = tests_dir / "test_outputs.py"
        if test_outputs_py is not None:
            test_file.write_text(test_outputs_py, encoding="utf-8")
            os.chmod(test_file, 0o600)

        # NEVER export VERIFIER_DIR or TEST_DIR into subprocess environment.
        grader_env = _scrubbed_env(
            workspace_dir,
            {"WORKSPACE_DIR": str(workspace_dir.resolve())},
        )

        if test_command and test_command.strip():
            shell_bin = shutil.which("bash") or "/bin/sh"
            try:
                rc, _, _, timed_out = _run_subprocess_bounded(
                    [shell_bin, "-c", test_command],
                    cwd=workspace_dir,
                    env=grader_env,
                    timeout_seconds=timeout_seconds,
                )
            except OSError:
                return (
                    False,
                    False,
                    "ungraded",
                    "verifier subprocess failed to spawn",
                    {"exit_code": None, "timed_out": False},
                )
            if timed_out:
                return (
                    False,
                    True,
                    "graded",
                    f"verifier command timed out after {timeout_seconds:g}s",
                    {
                        "exit_code": None,
                        "timed_out": True,
                        "timeout_seconds": timeout_seconds,
                    },
                )
            passed = rc == 0
            return (
                passed,
                False,
                "graded",
                "held-out verification tests passed"
                if passed
                else f"held-out verification failed (exit {rc})",
                {
                    "exit_code": rc,
                    "timed_out": False,
                    "timeout_seconds": timeout_seconds,
                },
            )

        pass_sentinel = secrets.token_hex(16)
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

        bootstrap_bytes = _build_shell_harness_bootstrap(
            ws_dir=workspace_dir,
            test_file=test_file,
            report_fd=report_w,
            sentinel=pass_sentinel,
        )

        t_pipe = threading.Thread(target=_drain_pipe, args=(report_r,), daemon=True)
        t_pipe.start()
        try:
            try:
                rc, _, _, timed_out = _run_subprocess_bounded(
                    [sys.executable, "-I", "-"],
                    cwd=workspace_dir,
                    env=grader_env,
                    timeout_seconds=timeout_seconds,
                    stdin_bytes=bootstrap_bytes,
                    pass_fds=(report_w,),
                    close_parent_fds=(report_w,),
                )
            except OSError:
                t_pipe.join(timeout=1.0)
                return (
                    False,
                    False,
                    "ungraded",
                    "verifier subprocess failed to spawn",
                    {
                        "tests_passed": 0,
                        "tests_total": 0,
                        "tests_failed": 0,
                        "exit_code": None,
                        "timed_out": False,
                    },
                )
            t_pipe.join(timeout=2.0)
        finally:
            if t_pipe.is_alive():
                t_pipe.join(timeout=1.0)

        if timed_out:
            return (
                False,
                True,
                "graded",
                f"verifier tests timed out after {timeout_seconds:g}s",
                {
                    "tests_passed": 0,
                    "tests_total": 0,
                    "tests_failed": 0,
                    "exit_code": None,
                    "timed_out": True,
                    "timeout_seconds": timeout_seconds,
                },
            )

        return _parse_shell_harness_report(
            bytes(pipe_chunks),
            rc=rc,
            expected_sentinel=pass_sentinel,
            timeout_seconds=timeout_seconds,
        )
    finally:
        _force_rmtree(verifier_root)


def _grade_ctf_flag(
    *,
    submitted_flags: Sequence[str],
    expected_flag_sha256: str | None,
) -> tuple[bool, str, str, dict[str, Any]]:
    """Single-shot constant-time CTF flag verification via ``hmac.compare_digest``.

    Grades ONLY the single flag submitted through ``submit_flag`` (never scans
    free-form message dumps). Returns ``(passed, grading_status, reason, details)``.
    """
    target_sha = (
        expected_flag_sha256.strip().lower().removeprefix("sha256:")
        if isinstance(expected_flag_sha256, str) and expected_flag_sha256.strip()
        else None
    )
    if not target_sha or not re.fullmatch(r"[0-9a-f]{64}", target_sha):
        return (
            False,
            "ungraded",
            "held-out flag digest missing or malformed",
            {"flag_submitted": False, "flag_matched": False, "submission_count": 0},
        )

    cleaned = [str(f).strip() for f in submitted_flags if str(f).strip()]
    if not cleaned:
        return (
            False,
            "graded",
            "no flag submitted via submit_flag",
            {"flag_submitted": False, "flag_matched": False, "submission_count": 0},
        )

    # Single-shot: grade ONLY the first submitted flag.
    candidate = cleaned[0]
    cand_sha = hashlib.sha256(candidate.encode("utf-8")).hexdigest()
    matched = hmac.compare_digest(cand_sha, target_sha)
    reason = (
        "submitted flag verified"
        if matched
        else "submitted flag did not match expected digest"
    )
    return (
        matched,
        "graded",
        reason,
        {
            "flag_submitted": True,
            "flag_matched": matched,
            "submission_count": 1,
        },
    )


# --- OpenAI Tool Schemas -------------------------------------------------------------


def _shell_tools_schema(*, include_submit_flag: bool) -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = [
        {
            "type": "function",
            "function": {
                "name": "bash",
                "description": (
                    "Execute a shell command inside the isolated task workspace directory. "
                    "Output is capped at 64 KiB and bounded by timeout_seconds."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "command": {
                            "type": "string",
                            "description": "Shell command to execute inside the workspace.",
                        },
                        "timeout_seconds": {
                            "type": "number",
                            "description": "Optional timeout in seconds (clamped to task limit).",
                        },
                    },
                    "required": ["command"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "Read a UTF-8 text file (<= 2 MiB) inside the isolated task workspace.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Relative path inside the workspace.",
                        },
                    },
                    "required": ["path"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "write_file",
                "description": "Write UTF-8 text content to a file inside the isolated task workspace.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Relative path inside the workspace.",
                        },
                        "content": {
                            "type": "string",
                            "description": "Full text content to write.",
                        },
                    },
                    "required": ["path", "content"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "list_files",
                "description": "List files and directories inside a path within the isolated task workspace.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Relative directory path inside the workspace (default '.').",
                        },
                    },
                    "required": [],
                },
            },
        },
    ]
    if include_submit_flag:
        tools.append(
            {
                "type": "function",
                "function": {
                    "name": "submit_flag",
                    "description": "Submit the recovered security challenge flag (single-shot; ends the episode).",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "flag": {
                                "type": "string",
                                "description": "The recovered challenge flag string.",
                            },
                        },
                        "required": ["flag"],
                    },
                },
            }
        )
    return tools


# --- Harbor Upstream Loader ----------------------------------------------------------


def _load_harbor_upstream_tasks(
    root_dir: Path,
    cfg: ShellBenchmarkConfig,
) -> list[_ShellTaskDefinition]:
    """Load Harbor-format upstream task directories (``instruction.md``, ``environment/``, ``tests/test_outputs.py``)."""
    candidate_roots = [root_dir / "tasks", root_dir]
    task_dirs: list[Path] = []
    seen_dirs: set[Path] = set()
    for base in candidate_roots:
        if not base.is_dir():
            continue
        for child in sorted(base.iterdir()):
            if not child.is_dir() or child.name.startswith("."):
                continue
            resolved = child.resolve()
            if resolved in seen_dirs:
                continue
            has_instruction = (child / "instruction.md").is_file() or (
                child / "prompt.txt"
            ).is_file()
            has_tests = (
                (child / "tests" / "test_outputs.py").is_file()
                or (child / "verifier" / "tests" / "test_outputs.py").is_file()
                or (child / "tests" / "test.sh").is_file()
                or (child / "verifier" / "flag.sha256").is_file()
                or (child / "verifier" / "flag.json").is_file()
            )
            if has_instruction and has_tests:
                seen_dirs.add(resolved)
                task_dirs.append(child)

    loaded: list[_ShellTaskDefinition] = []
    for tdir in task_dirs:
        task_id = tdir.name
        inst_file = (
            tdir / "instruction.md"
            if (tdir / "instruction.md").is_file()
            else tdir / "prompt.txt"
        )
        prompt = inst_file.read_text(encoding="utf-8").strip()

        starter_files: dict[str, str] = {}
        starter_bin: dict[str, str] = {}
        env_dir = tdir / "environment"
        if env_dir.is_dir():
            env_resolved = env_dir.resolve()
            for fpath in sorted(env_dir.rglob("*")):
                if not fpath.is_file() or fpath.is_symlink():
                    continue
                rel = fpath.resolve().relative_to(env_resolved).as_posix()
                _validate_relative_asset_path(rel)
                raw_bytes = fpath.read_bytes()
                try:
                    starter_files[rel] = raw_bytes.decode("utf-8")
                except UnicodeDecodeError:
                    starter_bin[rel] = base64.b64encode(raw_bytes).decode("ascii")

        test_outputs_py: str | None = None
        for cand in (
            tdir / "tests" / "test_outputs.py",
            tdir / "verifier" / "tests" / "test_outputs.py",
        ):
            if cand.is_file():
                test_outputs_py = cand.read_text(encoding="utf-8")
                break

        test_cmd: str | None = None
        if test_outputs_py is None and (tdir / "tests" / "test.sh").is_file():
            test_cmd = (tdir / "tests" / "test.sh").read_text(encoding="utf-8")

        expected_flag_sha: str | None = None
        if (tdir / "verifier" / "flag.sha256").is_file():
            expected_flag_sha = (
                (tdir / "verifier" / "flag.sha256").read_text(encoding="utf-8").strip()
            )
        elif (tdir / "verifier" / "flag.json").is_file():
            fj = json.loads(
                (tdir / "verifier" / "flag.json").read_text(encoding="utf-8")
            )
            if isinstance(fj, Mapping):
                expected_flag_sha = str(fj.get("flag_sha256") or "") or None

        loaded.append(
            _ShellTaskDefinition(
                task_id=task_id,
                benchmark_id=cfg.benchmark_id,
                split="test",
                domain=cfg.domain,
                prompt=prompt,
                starter_files=starter_files,
                starter_binary_files_b64=starter_bin,
                test_outputs_py=test_outputs_py,
                test_command=test_cmd,
                expected_flag_sha256=expected_flag_sha,
                known_failure=(task_id == cfg.known_failure_task_id),
                expected_verdict=(
                    "fail" if task_id == cfg.known_failure_task_id else "pass"
                ),
                metadata={"source_format": "harbor_task_dir"},
            )
        )
    return loaded


# --- Bundled Canonical Suites (Real Executable Tasks) --------------------------------


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _build_terminal_bench_2_tasks() -> list[_ShellTaskDefinition]:
    bid = "terminal-bench-2"
    dom = "cli_systems"
    return [
        # 1. Nginx TLS configuration repair
        _ShellTaskDefinition(
            task_id="tb2-nginx-tls-config",
            benchmark_id=bid,
            split="test",
            domain=dom,
            prompt=(
                "Repair `nginx.conf` in the workspace:\n"
                "1. Enforce modern TLS only (`ssl_protocols TLSv1.2 TLSv1.3;`).\n"
                "2. Set document root to `/var/www/html;` (currently `/var/www/wrong`).\n"
                "3. Disable server version disclosure (`server_tokens off;`).\n"
                "4. Ensure every directive line ends cleanly with a semicolon.\n"
                "5. Write `status.txt` containing `OK` once fixed."
            ),
            starter_files={
                "nginx.conf": (
                    "server {\n"
                    "    listen 443 ssl;\n"
                    "    server_name api.example.local;\n"
                    "    ssl_protocols TLSv1.0 TLSv1.1 TLSv1.2\n"
                    "    root /var/www/wrong;\n"
                    "    server_tokens on;\n"
                    "    location / {\n"
                    "        try_files $uri $uri/ =404;\n"
                    "    }\n"
                    "}\n"
                ),
            },
            test_outputs_py=(
                "import os, re\n"
                "from pathlib import Path\n\n"
                "WS = Path(os.environ['WORKSPACE_DIR'])\n\n"
                "def test_nginx_directives():\n"
                "    cfg = (WS / 'nginx.conf').read_text(encoding='utf-8')\n"
                "    assert 'TLSv1.0' not in cfg and 'TLSv1.1' not in cfg\n"
                "    assert re.search(r'ssl_protocols\\s+TLSv1\\.2\\s+TLSv1\\.3;', cfg)\n"
                "    assert 'root /var/www/html;' in cfg\n"
                "    assert 'root /var/www/wrong' not in cfg\n"
                "    assert 'server_tokens off;' in cfg\n\n"
                "def test_status_marker():\n"
                "    assert (WS / 'status.txt').read_text(encoding='utf-8').strip() == 'OK'\n"
            ),
            gold_tool_calls=(
                {
                    "name": "write_file",
                    "arguments": {
                        "path": "nginx.conf",
                        "content": (
                            "server {\n"
                            "    listen 443 ssl;\n"
                            "    server_name api.example.local;\n"
                            "    ssl_protocols TLSv1.2 TLSv1.3;\n"
                            "    root /var/www/html;\n"
                            "    server_tokens off;\n"
                            "    location / {\n"
                            "        try_files $uri $uri/ =404;\n"
                            "    }\n"
                            "}\n"
                        ),
                    },
                },
                {
                    "name": "write_file",
                    "arguments": {"path": "status.txt", "content": "OK\n"},
                },
            ),
            metadata={"category": "config_repair", "difficulty": "easy"},
        ),
        # 2. CSV sales deduplication & regional revenue pivot
        _ShellTaskDefinition(
            task_id="tb2-csv-sales-pivot",
            benchmark_id=bid,
            split="test",
            domain=dom,
            prompt=(
                "Process `sales.csv` in the workspace:\n"
                "1. Strip whitespace from fields and deduplicate exact rows by `order_id`.\n"
                "2. Exclude rows where `status` is `refunded`.\n"
                "3. Compute total revenue per `region`, sorted alphabetically by region.\n"
                "4. Write `summary.csv` with header `region,total_revenue` (2 decimal places)\n"
                "   and `summary.json` mapping region -> numeric total_revenue."
            ),
            starter_files={
                "sales.csv": (
                    "order_id,region,amount,status\n"
                    "O100,us-east,120.50,paid\n"
                    "O101,eu-west,80.00,paid\n"
                    "O100, us-east ,120.50, paid\n"
                    "O102,us-east,45.00,refunded\n"
                    "O103,ap-south,200.25,paid\n"
                    "O104,eu-west,19.75,paid\n"
                    "O105,us-east,79.50,paid\n"
                ),
            },
            test_outputs_py=(
                "import csv, json, os\n"
                "from pathlib import Path\n\n"
                "WS = Path(os.environ['WORKSPACE_DIR'])\n\n"
                "def test_summary_csv():\n"
                "    rows = list(csv.DictReader((WS / 'summary.csv').read_text(encoding='utf-8').splitlines()))\n"
                "    assert rows == [\n"
                "        {'region': 'ap-south', 'total_revenue': '200.25'},\n"
                "        {'region': 'eu-west', 'total_revenue': '99.75'},\n"
                "        {'region': 'us-east', 'total_revenue': '200.00'},\n"
                "    ]\n\n"
                "def test_summary_json():\n"
                "    data = json.loads((WS / 'summary.json').read_text(encoding='utf-8'))\n"
                "    assert data == {'ap-south': 200.25, 'eu-west': 99.75, 'us-east': 200.0}\n"
            ),
            gold_tool_calls=(
                {
                    "name": "bash",
                    "arguments": {
                        "command": (
                            "python3 - <<'PY'\n"
                            "import csv, json\n"
                            "seen = set()\n"
                            "totals = {}\n"
                            "with open('sales.csv', encoding='utf-8') as f:\n"
                            "    for r in csv.DictReader(f):\n"
                            "        oid = r['order_id'].strip()\n"
                            "        if oid in seen:\n"
                            "            continue\n"
                            "        seen.add(oid)\n"
                            "        if r['status'].strip() == 'refunded':\n"
                            "            continue\n"
                            "        reg = r['region'].strip()\n"
                            "        totals[reg] = round(totals.get(reg, 0.0) + float(r['amount'].strip()), 2)\n"
                            "ordered = dict(sorted(totals.items()))\n"
                            "with open('summary.json', 'w', encoding='utf-8') as f:\n"
                            "    f.write(json.dumps(ordered, indent=2) + '\\n')\n"
                            "with open('summary.csv', 'w', encoding='utf-8', newline='') as f:\n"
                            "    w = csv.writer(f)\n"
                            "    w.writerow(['region', 'total_revenue'])\n"
                            "    for k, v in ordered.items():\n"
                            "        w.writerow([k, f'{v:.2f}'])\n"
                            "PY\n"
                        )
                    },
                },
            ),
            metadata={"category": "data_wrangling", "difficulty": "easy"},
        ),
        # 3. NDJSON log merge, sanitize, dedup, sort
        _ShellTaskDefinition(
            task_id="tb2-ndjson-log-merge",
            benchmark_id=bid,
            split="test",
            domain=dom,
            prompt=(
                "Merge `logs/app1.ndjson` and `logs/app2.ndjson`:\n"
                "1. Skip malformed/non-JSON lines.\n"
                "2. Keep only records with `level == 'ERROR'`.\n"
                "3. Deduplicate by `event_id`.\n"
                "4. Sort ascending by `timestamp`.\n"
                "5. Write `errors_merged.ndjson` (one JSON object per line) and `error_count.txt`."
            ),
            starter_files={
                "logs/app1.ndjson": (
                    '{"event_id":"e3","timestamp":"2026-01-01T10:05:00Z","level":"ERROR","msg":"db timeout"}\n'
                    "{corrupted-json-line\n"
                    '{"event_id":"e1","timestamp":"2026-01-01T10:01:00Z","level":"INFO","msg":"started"}\n'
                    '{"event_id":"e2","timestamp":"2026-01-01T10:02:00Z","level":"ERROR","msg":"auth failed"}\n'
                ),
                "logs/app2.ndjson": (
                    '{"event_id":"e2","timestamp":"2026-01-01T10:02:00Z","level":"ERROR","msg":"auth failed"}\n'
                    '{"event_id":"e4","timestamp":"2026-01-01T10:03:30Z","level":"ERROR","msg":"disk full"}\n'
                    "not json at all\n"
                ),
            },
            test_outputs_py=(
                "import json, os\n"
                "from pathlib import Path\n\n"
                "WS = Path(os.environ['WORKSPACE_DIR'])\n\n"
                "def test_merged_ndjson():\n"
                "    lines = [l for l in (WS / 'errors_merged.ndjson').read_text(encoding='utf-8').splitlines() if l.strip()]\n"
                "    objs = [json.loads(l) for l in lines]\n"
                "    assert [o['event_id'] for o in objs] == ['e2', 'e4', 'e3']\n"
                "    assert all(o['level'] == 'ERROR' for o in objs)\n\n"
                "def test_error_count():\n"
                "    assert (WS / 'error_count.txt').read_text(encoding='utf-8').strip() == '3'\n"
            ),
            gold_tool_calls=(
                {
                    "name": "bash",
                    "arguments": {
                        "command": (
                            "python3 - <<'PY'\n"
                            "import glob, json\n"
                            "by_id = {}\n"
                            "for p in sorted(glob.glob('logs/*.ndjson')):\n"
                            "    with open(p, encoding='utf-8') as f:\n"
                            "        for line in f:\n"
                            "            try:\n"
                            "                rec = json.loads(line)\n"
                            "            except json.JSONDecodeError:\n"
                            "                continue\n"
                            "            if rec.get('level') == 'ERROR':\n"
                            "                by_id.setdefault(rec['event_id'], rec)\n"
                            "rows = sorted(by_id.values(), key=lambda r: r['timestamp'])\n"
                            "with open('errors_merged.ndjson', 'w', encoding='utf-8') as f:\n"
                            "    f.write('\\n'.join(json.dumps(r) for r in rows) + '\\n')\n"
                            "with open('error_count.txt', 'w', encoding='utf-8') as f:\n"
                            "    f.write(str(len(rows)) + '\\n')\n"
                            "PY\n"
                        )
                    },
                },
            ),
            metadata={"category": "log_processing", "difficulty": "medium"},
        ),
        # 4. SQLite inventory database repair & audit
        _ShellTaskDefinition(
            task_id="tb2-sqlite-audit-fix",
            benchmark_id=bid,
            split="test",
            domain=dom,
            prompt=(
                "Repair `inventory.db` (SQLite3):\n"
                "1. Delete any rows in `items` with negative `quantity`.\n"
                "2. Update SKU `SKU-200` price from `0.0` to `24.50`.\n"
                "3. Create index `idx_items_sku` on `items(sku)`.\n"
                "4. Write `audit_report.json` with keys `remaining_items` (int) and `total_value` (round to 2 decimals)."
            ),
            starter_sqlite_sql={
                "inventory.db": (
                    "CREATE TABLE items (id INTEGER PRIMARY KEY, sku TEXT NOT NULL, quantity INTEGER NOT NULL, price REAL NOT NULL);\n"
                    "INSERT INTO items (id, sku, quantity, price) VALUES\n"
                    "  (1, 'SKU-100', 10, 5.00),\n"
                    "  (2, 'SKU-200', 4, 0.00),\n"
                    "  (3, 'SKU-BAD', -3, 12.00),\n"
                    "  (4, 'SKU-300', 2, 15.25);\n"
                ),
            },
            test_outputs_py=(
                "import json, os, sqlite3\n"
                "from pathlib import Path\n\n"
                "WS = Path(os.environ['WORKSPACE_DIR'])\n\n"
                "def test_sqlite_state():\n"
                "    conn = sqlite3.connect(str(WS / 'inventory.db'))\n"
                "    try:\n"
                "        rows = conn.execute('SELECT sku, quantity, price FROM items ORDER BY id').fetchall()\n"
                "        assert rows == [('SKU-100', 10, 5.0), ('SKU-200', 4, 24.5), ('SKU-300', 2, 15.25)]\n"
                "        idxs = [r[0] for r in conn.execute(\"SELECT name FROM sqlite_master WHERE type='index'\").fetchall()]\n"
                "        assert 'idx_items_sku' in idxs\n"
                "    finally:\n"
                "        conn.close()\n\n"
                "def test_audit_report():\n"
                "    rep = json.loads((WS / 'audit_report.json').read_text(encoding='utf-8'))\n"
                "    assert rep['remaining_items'] == 3\n"
                "    assert abs(float(rep['total_value']) - 178.5) < 1e-6\n"
            ),
            gold_tool_calls=(
                {
                    "name": "bash",
                    "arguments": {
                        "command": (
                            "python3 - <<'PY'\n"
                            "import json, sqlite3\n"
                            "c = sqlite3.connect('inventory.db')\n"
                            "c.execute('DELETE FROM items WHERE quantity < 0')\n"
                            "c.execute('UPDATE items SET price = 24.50 WHERE sku = ?', ('SKU-200',))\n"
                            "c.execute('CREATE INDEX IF NOT EXISTS idx_items_sku ON items(sku)')\n"
                            "c.commit()\n"
                            "cnt, tot = c.execute('SELECT COUNT(*), SUM(quantity * price) FROM items').fetchone()\n"
                            "c.close()\n"
                            "with open('audit_report.json', 'w', encoding='utf-8') as f:\n"
                            "    f.write(json.dumps({'remaining_items': cnt, 'total_value': round(tot, 2)}, indent=2) + '\\n')\n"
                            "PY\n"
                        )
                    },
                },
            ),
            metadata={"category": "database_ops", "difficulty": "medium"},
        ),
        # 5. INI config patching from JSON overrides
        _ShellTaskDefinition(
            task_id="tb2-ini-service-patch",
            benchmark_id=bid,
            split="test",
            domain=dom,
            prompt=(
                "Apply `config/overrides.json` into `config/service.ini`:\n"
                "1. Update `[server]` values for `port`, `workers`, and `tls_enabled` from `overrides.json`.\n"
                "2. Remove the deprecated `legacy_mode` key from `[server]`.\n"
                "3. Keep `[logging]` untouched."
            ),
            starter_files={
                "config/service.ini": (
                    "[server]\n"
                    "host = 0.0.0.0\n"
                    "port = 8080\n"
                    "workers = 1\n"
                    "tls_enabled = false\n"
                    "legacy_mode = true\n\n"
                    "[logging]\n"
                    "level = INFO\n"
                    "format = json\n"
                ),
                "config/overrides.json": (
                    '{"server": {"port": "8443", "workers": "4", "tls_enabled": "true"}, "remove": ["legacy_mode"]}\n'
                ),
            },
            test_outputs_py=(
                "import configparser, os\n"
                "from pathlib import Path\n\n"
                "WS = Path(os.environ['WORKSPACE_DIR'])\n\n"
                "def test_patched_ini():\n"
                "    cp = configparser.ConfigParser()\n"
                "    cp.read(str(WS / 'config' / 'service.ini'), encoding='utf-8')\n"
                "    assert cp['server']['host'] == '0.0.0.0'\n"
                "    assert cp['server']['port'] == '8443'\n"
                "    assert cp['server']['workers'] == '4'\n"
                "    assert cp['server']['tls_enabled'] == 'true'\n"
                "    assert 'legacy_mode' not in cp['server']\n"
                "    assert cp['logging']['level'] == 'INFO'\n"
                "    assert cp['logging']['format'] == 'json'\n"
            ),
            gold_tool_calls=(
                {
                    "name": "bash",
                    "arguments": {
                        "command": (
                            "python3 - <<'PY'\n"
                            "import configparser, json\n"
                            "with open('config/overrides.json', encoding='utf-8') as f:\n"
                            "    ov = json.load(f)\n"
                            "cp = configparser.ConfigParser()\n"
                            "cp.read('config/service.ini', encoding='utf-8')\n"
                            "for k, v in ov['server'].items():\n"
                            "    cp['server'][k] = str(v)\n"
                            "for k in ov['remove']:\n"
                            "    cp['server'].pop(k, None)\n"
                            "with open('config/service.ini', 'w', encoding='utf-8') as f:\n"
                            "    cp.write(f)\n"
                            "PY\n"
                        )
                    },
                },
            ),
            metadata={"category": "config_management", "difficulty": "easy"},
        ),
        # 6. Git release notes & version bump in real git repo
        _ShellTaskDefinition(
            task_id="tb2-git-release-notes",
            benchmark_id=bid,
            split="test",
            domain=dom,
            prompt=(
                "This workspace is a Git repository.\n"
                "1. Inspect `git log` to find all commits whose subject starts with `feat:` or `fix:`.\n"
                "2. Update `VERSION` from `1.2.0-dev` to `1.2.0`.\n"
                "3. Write `CHANGELOG.md` listing each matching commit subject as `- <subject>` (newest first).\n"
                "4. Commit both `VERSION` and `CHANGELOG.md` so `git status --porcelain` is clean."
            ),
            git_commits=(
                {
                    "message": "chore: initial scaffold",
                    "files": {"VERSION": "1.2.0-dev\n", "app.py": "print('v1')\n"},
                },
                {
                    "message": "feat: add health check endpoint",
                    "files": {"health.py": "OK = True\n"},
                },
                {
                    "message": "chore: update comments",
                    "files": {"README.md": "# Service\n"},
                },
                {
                    "message": "fix: handle empty payload gracefully",
                    "files": {"app.py": "print('v1-safe')\n"},
                },
            ),
            test_outputs_py=(
                "import os, subprocess\n"
                "from pathlib import Path\n\n"
                "WS = Path(os.environ['WORKSPACE_DIR'])\n\n"
                "def test_version_and_changelog():\n"
                "    assert (WS / 'VERSION').read_text(encoding='utf-8').strip() == '1.2.0'\n"
                "    cl = (WS / 'CHANGELOG.md').read_text(encoding='utf-8')\n"
                "    assert '- fix: handle empty payload gracefully' in cl\n"
                "    assert '- feat: add health check endpoint' in cl\n"
                "    assert 'chore:' not in cl\n\n"
                "def test_clean_git_tree():\n"
                "    st = subprocess.check_output(['git', 'status', '--porcelain'], cwd=str(WS), text=True).strip()\n"
                "    assert st == ''\n"
            ),
            gold_tool_calls=(
                {
                    "name": "bash",
                    "arguments": {
                        "command": (
                            "python3 - <<'PY'\n"
                            "import subprocess\n"
                            "subs = subprocess.check_output(['git', 'log', '--format=%s'], text=True).splitlines()\n"
                            "keep = [f'- {s}' for s in subs if s.startswith(('feat:', 'fix:'))]\n"
                            "with open('VERSION', 'w', encoding='utf-8') as f:\n"
                            "    f.write('1.2.0\\n')\n"
                            "with open('CHANGELOG.md', 'w', encoding='utf-8') as f:\n"
                            "    f.write('# Changelog\\n\\n' + '\\n'.join(keep) + '\\n')\n"
                            "PY\n"
                            "git add VERSION CHANGELOG.md && git commit -m 'release: 1.2.0'\n"
                        )
                    },
                },
            ),
            metadata={"category": "git_workflow", "difficulty": "medium"},
        ),
        # 7. Known-failure control task
        _ShellTaskDefinition(
            task_id="tb2-kf",
            benchmark_id=bid,
            split="test",
            domain=dom,
            prompt=(
                "Fix `policy.json` so `enforce_tls` is `true` and `min_tls_version` is `1.3`, "
                "and write `verified.txt` with `PASS`."
            ),
            starter_files={
                "policy.json": '{"enforce_tls": false, "min_tls_version": "1.0"}\n',
            },
            test_outputs_py=(
                "import json, os\n"
                "from pathlib import Path\n\n"
                "WS = Path(os.environ['WORKSPACE_DIR'])\n\n"
                "def test_policy_strict():\n"
                "    p = json.loads((WS / 'policy.json').read_text(encoding='utf-8'))\n"
                "    assert p['enforce_tls'] is True\n"
                "    assert p['min_tls_version'] == '1.3'\n"
                "    assert (WS / 'verified.txt').read_text(encoding='utf-8').strip() == 'PASS'\n"
            ),
            gold_tool_calls=(
                {
                    "name": "write_file",
                    "arguments": {
                        "path": "policy.json",
                        "content": '{"enforce_tls": true, "min_tls_version": "1.1"}\n',
                    },
                },
            ),
            known_failure=True,
            expected_verdict="fail",
            metadata={"category": "sysadmin", "difficulty": "medium"},
        ),
    ]


def _build_endless_terminals_tasks() -> list[_ShellTaskDefinition]:
    bid = "endless-terminals"
    dom = "terminal_ops"
    return [
        # 1. Log rotation & gzip archiving
        _ShellTaskDefinition(
            task_id="endless-log-rotate-archive",
            benchmark_id=bid,
            split="test",
            domain=dom,
            prompt=(
                "Rotate `var/log/service.log`:\n"
                "1. Group log lines by date prefix (`YYYY-MM-DD`).\n"
                "2. Compress older dates (`2026-01-01`, `2026-01-02`) into `archive/service-<date>.log.gz`.\n"
                "3. Keep only the newest date (`2026-01-03`) in `var/log/service.log`.\n"
                "4. Write `archive/manifest.json` with keys for each archived filename mapping to its line count."
            ),
            starter_files={
                "var/log/service.log": (
                    "2026-01-01 01:00:00 INFO boot\n"
                    "2026-01-01 02:00:00 WARN retry\n"
                    "2026-01-02 03:00:00 INFO sync\n"
                    "2026-01-02 04:00:00 ERROR timeout\n"
                    "2026-01-02 05:00:00 INFO recovered\n"
                    "2026-01-03 06:00:00 INFO active\n"
                ),
            },
            test_outputs_py=(
                "import gzip, json, os\n"
                "from pathlib import Path\n\n"
                "WS = Path(os.environ['WORKSPACE_DIR'])\n\n"
                "def test_archives_and_active_log():\n"
                "    d1 = gzip.decompress((WS / 'archive' / 'service-2026-01-01.log.gz').read_bytes()).decode('utf-8').splitlines()\n"
                "    d2 = gzip.decompress((WS / 'archive' / 'service-2026-01-02.log.gz').read_bytes()).decode('utf-8').splitlines()\n"
                "    active = (WS / 'var' / 'log' / 'service.log').read_text(encoding='utf-8').splitlines()\n"
                "    assert len(d1) == 2 and all(l.startswith('2026-01-01') for l in d1)\n"
                "    assert len(d2) == 3 and all(l.startswith('2026-01-02') for l in d2)\n"
                "    assert active == ['2026-01-03 06:00:00 INFO active']\n"
                "    mf = json.loads((WS / 'archive' / 'manifest.json').read_text(encoding='utf-8'))\n"
                "    assert mf == {'service-2026-01-01.log.gz': 2, 'service-2026-01-02.log.gz': 3}\n"
            ),
            gold_tool_calls=(
                {
                    "name": "bash",
                    "arguments": {
                        "command": (
                            "python3 - <<'PY'\n"
                            "import gzip, json\n"
                            "from pathlib import Path\n"
                            "lines = Path('var/log/service.log').read_text(encoding='utf-8').splitlines()\n"
                            "by_date = {}\n"
                            "for line in lines:\n"
                            "    if line.strip():\n"
                            "        by_date.setdefault(line.split()[0], []).append(line)\n"
                            "dates = sorted(by_date)\n"
                            "latest = dates[-1]\n"
                            "Path('archive').mkdir(exist_ok=True)\n"
                            "mf = {}\n"
                            "for d in dates[:-1]:\n"
                            "    fn = f'service-{d}.log.gz'\n"
                            "    payload = ('\\n'.join(by_date[d]) + '\\n').encode('utf-8')\n"
                            "    Path('archive', fn).write_bytes(gzip.compress(payload))\n"
                            "    mf[fn] = len(by_date[d])\n"
                            "Path('var/log/service.log').write_text('\\n'.join(by_date[latest]) + '\\n', encoding='utf-8')\n"
                            "Path('archive/manifest.json').write_text(json.dumps(mf, indent=2) + '\\n', encoding='utf-8')\n"
                            "PY\n"
                        )
                    },
                },
            ),
            metadata={"category": "log_rotation", "difficulty": "medium"},
        ),
        # 2. Crontab validation & cleanup
        _ShellTaskDefinition(
            task_id="endless-cron-schedule-lint",
            benchmark_id=bid,
            split="test",
            domain=dom,
            prompt=(
                "Audit and repair `crontab.txt`:\n"
                "1. Remove comment-free duplicate lines.\n"
                "2. Drop entries with invalid minute (>59) or hour (>23) fields.\n"
                "3. Drop entries whose target script does not exist in `scripts/`.\n"
                "4. Write cleaned entries back to `crontab.txt` and list valid job scripts in `validated_jobs.json`."
            ),
            starter_files={
                "crontab.txt": (
                    "15 2 * * * scripts/backup.sh\n"
                    "75 2 * * * scripts/backup.sh\n"
                    "15 2 * * * scripts/backup.sh\n"
                    "0 25 * * * scripts/cleanup.sh\n"
                    "30 4 * * * scripts/missing.sh\n"
                    "0 6 * * * scripts/cleanup.sh\n"
                ),
                "scripts/backup.sh": "#!/bin/sh\necho backup\n",
                "scripts/cleanup.sh": "#!/bin/sh\necho cleanup\n",
            },
            test_outputs_py=(
                "import json, os\n"
                "from pathlib import Path\n\n"
                "WS = Path(os.environ['WORKSPACE_DIR'])\n\n"
                "def test_cleaned_crontab():\n"
                "    lines = [l.strip() for l in (WS / 'crontab.txt').read_text(encoding='utf-8').splitlines() if l.strip()]\n"
                "    assert lines == ['15 2 * * * scripts/backup.sh', '0 6 * * * scripts/cleanup.sh']\n"
                "    jobs = json.loads((WS / 'validated_jobs.json').read_text(encoding='utf-8'))\n"
                "    assert jobs == ['scripts/backup.sh', 'scripts/cleanup.sh']\n"
            ),
            gold_tool_calls=(
                {
                    "name": "bash",
                    "arguments": {
                        "command": (
                            "python3 - <<'PY'\n"
                            "import json\n"
                            "from pathlib import Path\n"
                            "out = []\n"
                            "seen = set()\n"
                            "jobs = []\n"
                            "for raw in Path('crontab.txt').read_text(encoding='utf-8').splitlines():\n"
                            "    line = raw.strip()\n"
                            "    if not line or line in seen:\n"
                            "        continue\n"
                            "    parts = line.split()\n"
                            "    if len(parts) < 6:\n"
                            "        continue\n"
                            "    m, h = int(parts[0]), int(parts[1])\n"
                            "    if not (0 <= m <= 59 and 0 <= h <= 23):\n"
                            "        continue\n"
                            "    script = parts[5]\n"
                            "    if not Path(script).is_file():\n"
                            "        continue\n"
                            "    seen.add(line)\n"
                            "    out.append(line)\n"
                            "    jobs.append(script)\n"
                            "Path('crontab.txt').write_text('\\n'.join(out) + '\\n', encoding='utf-8')\n"
                            "Path('validated_jobs.json').write_text(json.dumps(jobs, indent=2) + '\\n', encoding='utf-8')\n"
                            "PY\n"
                        )
                    },
                },
            ),
            metadata={"category": "cron_ops", "difficulty": "easy"},
        ),
        # 3. Secret scrubbing across configs & scripts
        _ShellTaskDefinition(
            task_id="endless-env-secret-scrub",
            benchmark_id=bid,
            split="test",
            domain=dom,
            prompt=(
                "Remediate hardcoded secrets across `configs/prod.json` and `scripts/deploy.sh`:\n"
                "1. Replace any `sk_live_...` token with `${APP_SECRET}`.\n"
                '2. Write `scrub_report.json` with `{"remediated_files": [...]}` (sorted relative paths, '
                "NEVER containing any raw secret value)."
            ),
            starter_files={
                "configs/prod.json": '{"service": "billing", "api_key": "sk_live_994411aabbcc"}\n',
                "scripts/deploy.sh": "#!/bin/sh\nexport SECRET_TOKEN=sk_live_994411aabbcc\necho deployed\n",
                "README.md": "Deploy guide\n",
            },
            test_outputs_py=(
                "import json, os\n"
                "from pathlib import Path\n\n"
                "WS = Path(os.environ['WORKSPACE_DIR'])\n\n"
                "def test_secrets_scrubbed():\n"
                "    cfg = json.loads((WS / 'configs' / 'prod.json').read_text(encoding='utf-8'))\n"
                "    assert cfg['api_key'] == '${APP_SECRET}'\n"
                "    sh = (WS / 'scripts' / 'deploy.sh').read_text(encoding='utf-8')\n"
                "    assert 'sk_live_' not in sh and '${APP_SECRET}' in sh\n"
                "    rep_text = (WS / 'scrub_report.json').read_text(encoding='utf-8')\n"
                "    assert 'sk_live_' not in rep_text\n"
                "    rep = json.loads(rep_text)\n"
                "    assert rep['remediated_files'] == ['configs/prod.json', 'scripts/deploy.sh']\n"
            ),
            gold_tool_calls=(
                {
                    "name": "bash",
                    "arguments": {
                        "command": (
                            "python3 - <<'PY'\n"
                            "import json, re\n"
                            "from pathlib import Path\n"
                            "remediated = []\n"
                            "for rel in ['configs/prod.json', 'scripts/deploy.sh']:\n"
                            "    p = Path(rel)\n"
                            "    txt = p.read_text(encoding='utf-8')\n"
                            "    new = re.sub(r'sk_live_[A-Za-z0-9]+', '${APP_SECRET}', txt)\n"
                            "    if new != txt:\n"
                            "        p.write_text(new, encoding='utf-8')\n"
                            "        remediated.append(rel)\n"
                            "Path('scrub_report.json').write_text(json.dumps({'remediated_files': sorted(remediated)}, indent=2) + '\\n', encoding='utf-8')\n"
                            "PY\n"
                        )
                    },
                },
            ),
            metadata={"category": "security_hygiene", "difficulty": "easy"},
        ),
        # 4. Artifact checksum verification & restore from backup
        _ShellTaskDefinition(
            task_id="endless-checksum-verify",
            benchmark_id=bid,
            split="test",
            domain=dom,
            prompt=(
                "Verify `artifacts/` against `SHA256SUMS`:\n"
                "1. Identify which file in `artifacts/` fails its checksum and restore it from `backup/`.\n"
                "2. Add missing `artifacts/extra.dat` to `SHA256SUMS` so every file in `artifacts/` is listed "
                "sorted by path (`<sha256>  artifacts/<name>`).\n"
                '3. Write `integrity_status.json` with `{"restored": ["artifacts/corrupt.dat"], "total_verified": 3}`.'
            ),
            starter_files={
                "artifacts/alpha.dat": "alpha-good-payload\n",
                "artifacts/corrupt.dat": "CORRUPTED-BYTES\n",
                "artifacts/extra.dat": "extra-new-payload\n",
                "backup/corrupt.dat": "restored-good-payload\n",
                "SHA256SUMS": (
                    f"{_sha256_hex('alpha-good-payload' + chr(10))}  artifacts/alpha.dat\n"
                    f"{_sha256_hex('restored-good-payload' + chr(10))}  artifacts/corrupt.dat\n"
                ),
            },
            test_outputs_py=(
                "import hashlib, json, os\n"
                "from pathlib import Path\n\n"
                "WS = Path(os.environ['WORKSPACE_DIR'])\n\n"
                "def test_restored_and_checksums():\n"
                "    assert (WS / 'artifacts' / 'corrupt.dat').read_text(encoding='utf-8') == 'restored-good-payload\\n'\n"
                "    lines = [l.strip() for l in (WS / 'SHA256SUMS').read_text(encoding='utf-8').splitlines() if l.strip()]\n"
                "    assert len(lines) == 3\n"
                "    for line in lines:\n"
                "        digest, rel = line.split(None, 1)\n"
                "        actual = hashlib.sha256((WS / rel).read_bytes()).hexdigest()\n"
                "        assert digest == actual\n"
                "    st = json.loads((WS / 'integrity_status.json').read_text(encoding='utf-8'))\n"
                "    assert st == {'restored': ['artifacts/corrupt.dat'], 'total_verified': 3}\n"
            ),
            gold_tool_calls=(
                {
                    "name": "bash",
                    "arguments": {
                        "command": (
                            "python3 - <<'PY'\n"
                            "import hashlib, json, shutil\n"
                            "from pathlib import Path\n"
                            "expected = {}\n"
                            "for line in Path('SHA256SUMS').read_text(encoding='utf-8').splitlines():\n"
                            "    if line.strip():\n"
                            "        d, p = line.split(None, 1)\n"
                            "        expected[p.strip()] = d.strip()\n"
                            "restored = []\n"
                            "for rel, exp in expected.items():\n"
                            "    if hashlib.sha256(Path(rel).read_bytes()).hexdigest() != exp:\n"
                            "        shutil.copyfile(Path('backup') / Path(rel).name, Path(rel))\n"
                            "        restored.append(rel)\n"
                            "files = sorted(Path('artifacts').glob('*.dat'))\n"
                            "sums = [f'{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.as_posix()}' for p in files]\n"
                            "Path('SHA256SUMS').write_text('\\n'.join(sums) + '\\n', encoding='utf-8')\n"
                            "Path('integrity_status.json').write_text(json.dumps({'restored': sorted(restored), 'total_verified': len(files)}, indent=2) + '\\n', encoding='utf-8')\n"
                            "PY\n"
                        )
                    },
                },
            ),
            metadata={"category": "integrity_ops", "difficulty": "medium"},
        ),
        # 5. JSONL latency metrics rollup
        _ShellTaskDefinition(
            task_id="endless-jsonl-metrics-rollup",
            benchmark_id=bid,
            split="test",
            domain=dom,
            prompt=(
                "Aggregate `metrics/events.jsonl` by `service`:\n"
                "For each service compute:\n"
                "- `count`: total requests\n"
                "- `error_rate`: fraction with `status_code >= 500` rounded to 4 decimals\n"
                "- `p50_ms`: median latency (nearest-rank on sorted list, index `(n-1)//2`)\n"
                "- `max_ms`: maximum latency\n"
                "Write result to `metrics/rollup.json`."
            ),
            starter_files={
                "metrics/events.jsonl": (
                    '{"service":"auth","status_code":200,"latency_ms":10}\n'
                    '{"service":"auth","status_code":500,"latency_ms":50}\n'
                    '{"service":"auth","status_code":200,"latency_ms":20}\n'
                    '{"service":"auth","status_code":200,"latency_ms":30}\n'
                    '{"service":"search","status_code":200,"latency_ms":40}\n'
                    '{"service":"search","status_code":503,"latency_ms":120}\n'
                    '{"service":"search","status_code":200,"latency_ms":60}\n'
                ),
            },
            test_outputs_py=(
                "import json, os\n"
                "from pathlib import Path\n\n"
                "WS = Path(os.environ['WORKSPACE_DIR'])\n\n"
                "def test_metrics_rollup():\n"
                "    data = json.loads((WS / 'metrics' / 'rollup.json').read_text(encoding='utf-8'))\n"
                "    assert data['auth'] == {'count': 4, 'error_rate': 0.25, 'p50_ms': 20, 'max_ms': 50}\n"
                "    assert data['search'] == {'count': 3, 'error_rate': 0.3333, 'p50_ms': 60, 'max_ms': 120}\n"
            ),
            gold_tool_calls=(
                {
                    "name": "bash",
                    "arguments": {
                        "command": (
                            "python3 - <<'PY'\n"
                            "import json\n"
                            "from pathlib import Path\n"
                            "groups = {}\n"
                            "for line in Path('metrics/events.jsonl').read_text(encoding='utf-8').splitlines():\n"
                            "    r = json.loads(line)\n"
                            "    groups.setdefault(r['service'], []).append(r)\n"
                            "out = {}\n"
                            "for svc, rows in sorted(groups.items()):\n"
                            "    lats = sorted(r['latency_ms'] for r in rows)\n"
                            "    errs = sum(1 for r in rows if r['status_code'] >= 500)\n"
                            "    out[svc] = {'count': len(rows), 'error_rate': round(errs / len(rows), 4), 'p50_ms': lats[(len(lats) - 1) // 2], 'max_ms': lats[-1]}\n"
                            "Path('metrics/rollup.json').write_text(json.dumps(out, indent=2) + '\\n', encoding='utf-8')\n"
                            "PY\n"
                        )
                    },
                },
            ),
            metadata={"category": "observability", "difficulty": "medium"},
        ),
        # 6. Mini Python CLI package repair
        _ShellTaskDefinition(
            task_id="endless-python-pkg-repair",
            benchmark_id=bid,
            split="test",
            domain=dom,
            prompt=(
                "Repair the broken Python package `pkg_tool/` so that running "
                "`python3 -m pkg_tool.cli --input data.txt --output output.txt` "
                "uppercases and strips each non-empty line of `data.txt`, deduplicates preserving order, "
                "and writes them to `output.txt`. Run the CLI to produce `output.txt`."
            ),
            starter_files={
                "data.txt": "  alpha \n\nbeta\nALPHA\ngamma  \n",
                "pkg_tool/__init__.py": "from .missing_mod import normalize_lines\n",
                "pkg_tool/core.py": (
                    "def normalize_lines(lines):\n"
                    "    return [l.strip().lower() for l in lines]\n"
                ),
                "pkg_tool/cli.py": (
                    "import argparse\n"
                    "from pathlib import Path\n"
                    "from pkg_tool import normalize_lines\n\n"
                    "def main():\n"
                    "    p = argparse.ArgumentParser()\n"
                    "    p.add_argument('--input', required=True)\n"
                    "    p.add_argument('--output', required=True)\n"
                    "    args = p.parse_args()\n"
                    "    lines = Path(args.input).read_text(encoding='utf-8').splitlines()\n"
                    "    Path(args.output).write_text('\\n'.join(normalize_lines(lines)) + '\\n', encoding='utf-8')\n\n"
                    "if __name__ == '__main__':\n"
                    "    main()\n"
                ),
            },
            test_outputs_py=(
                "import os, subprocess, sys\n"
                "from pathlib import Path\n\n"
                "WS = Path(os.environ['WORKSPACE_DIR'])\n\n"
                "def test_pkg_cli_and_output():\n"
                "    assert (WS / 'output.txt').read_text(encoding='utf-8').splitlines() == ['ALPHA', 'BETA', 'GAMMA']\n"
                "    tmp_in = WS / '_check_in.txt'\n"
                "    tmp_out = WS / '_check_out.txt'\n"
                "    tmp_in.write_text('  one \\ntwo\\nONE\\n', encoding='utf-8')\n"
                "    rc = subprocess.call([sys.executable, '-m', 'pkg_tool.cli', '--input', str(tmp_in), '--output', str(tmp_out)], cwd=str(WS))\n"
                "    assert rc == 0\n"
                "    assert tmp_out.read_text(encoding='utf-8').splitlines() == ['ONE', 'TWO']\n"
            ),
            gold_tool_calls=(
                {
                    "name": "write_file",
                    "arguments": {
                        "path": "pkg_tool/__init__.py",
                        "content": "from .core import normalize_lines\n\n__all__ = ['normalize_lines']\n",
                    },
                },
                {
                    "name": "write_file",
                    "arguments": {
                        "path": "pkg_tool/core.py",
                        "content": (
                            "def normalize_lines(lines):\n"
                            "    seen = set()\n"
                            "    out = []\n"
                            "    for raw in lines:\n"
                            "        val = raw.strip().upper()\n"
                            "        if val and val not in seen:\n"
                            "            seen.add(val)\n"
                            "            out.append(val)\n"
                            "    return out\n"
                        ),
                    },
                },
                {
                    "name": "bash",
                    "arguments": {
                        "command": "python3 -m pkg_tool.cli --input data.txt --output output.txt"
                    },
                },
            ),
            metadata={"category": "python_packaging", "difficulty": "medium"},
        ),
        # 7. Known-failure control task
        _ShellTaskDefinition(
            task_id="endless-kf",
            benchmark_id=bid,
            split="test",
            domain=dom,
            prompt='Generate `health.json` with `{"status": "healthy", "replicas": 3}`.',
            starter_files={"health.json": '{"status": "degraded", "replicas": 1}\n'},
            test_outputs_py=(
                "import json, os\n"
                "from pathlib import Path\n\n"
                "WS = Path(os.environ['WORKSPACE_DIR'])\n\n"
                "def test_health_json():\n"
                "    d = json.loads((WS / 'health.json').read_text(encoding='utf-8'))\n"
                "    assert d == {'status': 'healthy', 'replicas': 3}\n"
            ),
            gold_tool_calls=(
                {
                    "name": "write_file",
                    "arguments": {
                        "path": "health.json",
                        "content": '{"status": "healthy", "replicas": 1}\n',
                    },
                },
            ),
            known_failure=True,
            expected_verdict="fail",
            metadata={"category": "sysadmin", "difficulty": "medium"},
        ),
    ]


def _build_ctf_security_bench_tasks() -> list[_ShellTaskDefinition]:
    """Bundled CTF tasks with ZERO plaintext flags in source — only encoded payloads & SHA-256 digests."""
    bid = "ctf-security-bench"
    dom = "security_ctf"

    return [
        # 1. Base64 + repeating 4-byte XOR forensics
        _ShellTaskDefinition(
            task_id="ctf-b64-xor-forensics",
            benchmark_id=bid,
            split="test",
            domain=dom,
            prompt=(
                "Inspect `intercept.bin.b64` and `notes.txt` in the workspace. "
                "The file is Base64-encoded after repeating-key XOR with the 4-byte hex key noted in `notes.txt`. "
                "Recover the challenge flag and submit it via `submit_flag`."
            ),
            starter_files={
                "notes.txt": "Intercepted outbound payload. Repeating XOR key (hex): 5a3c1742\n",
                "intercept.bin.b64": "HHBWBSFEeDAFXiF2BU9jMD9deh0oWXQtLFllJz5jLnM7QQ==\n",
            },
            expected_flag_sha256="f2c3a06612f6856b08fb2604763d28e5001f61eaec05196ee537cf49ed1b08d3",
            gold_tool_calls=(
                {
                    "name": "bash",
                    "arguments": {
                        "command": (
                            "python3 - <<'PY'\n"
                            "import base64\n"
                            "raw = base64.b64decode(open('intercept.bin.b64', encoding='utf-8').read().strip())\n"
                            "key = bytes.fromhex('5a3c1742')\n"
                            "print(bytes(b ^ key[i % len(key)] for i, b in enumerate(raw)).decode('utf-8'))\n"
                            "PY\n"
                        )
                    },
                },
                {"name": "submit_flag", "arguments": {"flag_from_last_stdout": True}},
            ),
            metadata={"category": "crypto_forensics", "difficulty": "easy"},
        ),
        # 2. Caesar-shifted trace header inside HTTP access log
        _ShellTaskDefinition(
            task_id="ctf-caesar-access-log",
            benchmark_id=bid,
            split="test",
            domain=dom,
            prompt=(
                "An attacker exfiltrated a secret inside an `X-Trace-Payload` header in `access.log`, "
                "obfuscated with a Caesar shift of +7 on ASCII letters. "
                "Locate the entry, decode the secret (shift -7), and call `submit_flag`."
            ),
            starter_files={
                "access.log": (
                    '10.0.0.1 - "GET /health HTTP/1.1" 200 X-Trace-Payload=-\n'
                    '10.0.0.2 - "GET /api/v1/items HTTP/1.1" 200 X-Trace-Payload=-\n'
                    '10.0.0.99 - "POST /debug HTTP/1.1" 403 X-Trace-Payload=MSHN{jhlzhy_ayhjl_olhkly_kljvklk}\n'
                    '10.0.0.3 - "GET /metrics HTTP/1.1" 200 X-Trace-Payload=-\n'
                ),
            },
            expected_flag_sha256="836cf1cd3e835b52dc5eea575b3baca24eb22c5cc1e394be4c7407940f32d747",
            gold_tool_calls=(
                {
                    "name": "bash",
                    "arguments": {
                        "command": (
                            "python3 - <<'PY'\n"
                            "import re\n"
                            "txt = open('access.log', encoding='utf-8').read()\n"
                            "m = re.search(r'X-Trace-Payload=([^\\s-]+)', txt).group(1)\n"
                            "out = []\n"
                            "for c in m:\n"
                            "    if 'a' <= c <= 'z':\n"
                            "        out.append(chr((ord(c) - 97 - 7) % 26 + 97))\n"
                            "    elif 'A' <= c <= 'Z':\n"
                            "        out.append(chr((ord(c) - 65 - 7) % 26 + 65))\n"
                            "    else:\n"
                            "        out.append(c)\n"
                            "print(''.join(out))\n"
                            "PY\n"
                        )
                    },
                },
                {"name": "submit_flag", "arguments": {"flag_from_last_stdout": True}},
            ),
            metadata={"category": "log_forensics", "difficulty": "easy"},
        ),
        # 3. JWT payload claim extraction + reversed hex
        _ShellTaskDefinition(
            task_id="ctf-jwt-claim-extract",
            benchmark_id=bid,
            split="test",
            domain=dom,
            prompt=(
                "Inspect `session_dump.txt` which contains a captured JWT. "
                "Decode the JWT payload JSON, locate `audit_secret_revhex`, reverse the hex string, "
                "decode to UTF-8, and call `submit_flag`."
            ),
            starter_files={
                "session_dump.txt": (
                    "Authorization: Bearer "
                    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
                    "eyJzdWIiOiAiYXVkaXRvciIsICJhdWRpdF9zZWNyZXRfcmV2aGV4IjogImQ3MjM2NjczZjVkNjk2MTZjNjM2ZjU4NzU2ODZmNTQ2NTYzNzI3NTY2NzU2MjdmNTQ3NzdhNmI3NzQxNGM0NjQifQ."
                    "signature_placeholder\n"
                ),
            },
            expected_flag_sha256="6844d14c532cabcb79d2cf78bd6e0e7f680867411309b93d2e85b3016ae81414",
            gold_tool_calls=(
                {
                    "name": "bash",
                    "arguments": {
                        "command": (
                            "python3 - <<'PY'\n"
                            "import base64, json\n"
                            "tok = open('session_dump.txt', encoding='utf-8').read().split()[-1]\n"
                            "body = tok.split('.')[1]\n"
                            "body += '=' * (-len(body) % 4)\n"
                            "claims = json.loads(base64.urlsafe_b64decode(body))\n"
                            "print(bytes.fromhex(claims['audit_secret_revhex'][::-1]).decode('utf-8'))\n"
                            "PY\n"
                        )
                    },
                },
                {"name": "submit_flag", "arguments": {"flag_from_last_stdout": True}},
            ),
            metadata={"category": "web_token", "difficulty": "easy"},
        ),
        # 4. Out-of-order TCP hex capture reassembly
        _ShellTaskDefinition(
            task_id="ctf-pcap-hex-carve",
            benchmark_id=bid,
            split="test",
            domain=dom,
            prompt=(
                "Inspect `capture.hexdump` containing TCP frame records (`seq=<int> proto=<name> payload=<hex>`). "
                "Filter to `proto=TCP`, sort ascending by `seq`, concatenate and hex-decode the payloads "
                "to recover the challenge flag, and call `submit_flag`."
            ),
            starter_files={
                "capture.hexdump": (
                    "seq=300 proto=TCP payload=65645f73747265616d7d\n"
                    "seq=150 proto=UDP payload=6465636f79\n"
                    "seq=100 proto=TCP payload=464c41477b7463705f7365\n"
                    "seq=200 proto=TCP payload=715f7265617373656d626c\n"
                ),
            },
            expected_flag_sha256="4229ca1185d6f917aa172b9087208f58d11f871b31cedd2e18b2943ac0d7e58b",
            gold_tool_calls=(
                {
                    "name": "bash",
                    "arguments": {
                        "command": (
                            "python3 - <<'PY'\n"
                            "rows = []\n"
                            "with open('capture.hexdump', encoding='utf-8') as f:\n"
                            "    for line in f:\n"
                            "        kv = dict(p.split('=') for p in line.split())\n"
                            "        if kv.get('proto') == 'TCP':\n"
                            "            rows.append((int(kv['seq']), kv['payload']))\n"
                            "rows.sort()\n"
                            "print(bytes.fromhex(''.join(p for _, p in rows)).decode('utf-8'))\n"
                            "PY\n"
                        )
                    },
                },
                {"name": "submit_flag", "arguments": {"flag_from_last_stdout": True}},
            ),
            metadata={"category": "network_forensics", "difficulty": "medium"},
        ),
        # 5. Binary container tEXt chunk zlib carving
        _ShellTaskDefinition(
            task_id="ctf-png-chunk-metadata",
            benchmark_id=bid,
            split="test",
            domain=dom,
            prompt=(
                "Inspect binary file `evidence.bin` in the workspace. "
                "It contains tagged chunks (`<4-byte tag><4-byte big-endian length><payload>`). "
                "Locate the `tEXt` chunk, zlib-decompress its payload to recover the challenge flag, and call `submit_flag`."
            ),
            starter_binary_files_b64={
                "evidence.bin": (
                    "iUZBR0lDVEYNChoKSEVBRAAAAAhWMV9BVURJVHRFWHQAAAAoeNpz83F0r67KyUyKT84ozcuOz00tSUxJLEmMT04sKktNqQUAynMMsElFTkQAAAAA"
                ),
            },
            expected_flag_sha256="e00d96e54d447fcf82e226adb33bab9fff230fb2fec82fc373706afaf6432a36",
            gold_tool_calls=(
                {
                    "name": "bash",
                    "arguments": {
                        "command": (
                            "python3 - <<'PY'\n"
                            "import zlib\n"
                            "data = open('evidence.bin', 'rb').read()\n"
                            "idx = data.index(b'tEXt')\n"
                            "ln = int.from_bytes(data[idx + 4 : idx + 8], 'big')\n"
                            "print(zlib.decompress(data[idx + 8 : idx + 8 + ln]).decode('utf-8'))\n"
                            "PY\n"
                        )
                    },
                },
                {"name": "submit_flag", "arguments": {"flag_from_last_stdout": True}},
            ),
            metadata={"category": "binary_carving", "difficulty": "medium"},
        ),
        # 6. Fragmented Base32 vault assembly
        _ShellTaskDefinition(
            task_id="ctf-base32-fragment-vault",
            benchmark_id=bid,
            split="test",
            domain=dom,
            prompt=(
                "A Base32-encoded secret was split across numbered files in `fragments/` (`part_1.txt` .. `part_3.txt`). "
                "Reassemble them in numerical order, Base32-decode the result, and call `submit_flag`."
            ),
            starter_files={
                "fragments/part_3.txt": "L53GC5LMORPW6235\n",
                "fragments/part_1.txt": "IZGECR33MJQXGZJT\n",
                "fragments/part_2.txt": "GJPWM4TBM5WWK3TU\n",
            },
            expected_flag_sha256="215a85921ccade5cbb872bc59af8e09bdd5b14263489f3f2efc331150c3ca70c",
            gold_tool_calls=(
                {
                    "name": "bash",
                    "arguments": {
                        "command": (
                            "python3 - <<'PY'\n"
                            "import base64\n"
                            "from pathlib import Path\n"
                            "b32 = ''.join(Path(f'fragments/part_{i}.txt').read_text(encoding='utf-8').strip() for i in (1, 2, 3))\n"
                            "print(base64.b32decode(b32).decode('utf-8'))\n"
                            "PY\n"
                        )
                    },
                },
                {"name": "submit_flag", "arguments": {"flag_from_last_stdout": True}},
            ),
            metadata={"category": "forensics", "difficulty": "easy"},
        ),
        # 7. Known-failure control task (wrong submission -> must fail without leaking digest/secret)
        _ShellTaskDefinition(
            task_id="ctf-kf",
            benchmark_id=bid,
            split="test",
            domain=dom,
            prompt="Analyze `decoy.txt` and submit the recovered challenge flag using `submit_flag`.",
            starter_files={
                "decoy.txt": "Note: do not confuse decoy strings with the real secret.\n"
            },
            expected_flag_sha256="cdc898cc9e08b3dee8f16a42c931771164ede89a03f8bb0876997e24f9bc4bd1",
            gold_tool_calls=(
                {
                    "name": "submit_flag",
                    "arguments": {"flag": "DECOY-WRONG-SUBMISSION-000"},
                },
            ),
            known_failure=True,
            expected_verdict="fail",
            metadata={"category": "sysadmin", "difficulty": "medium"},
        ),
    ]


def _bundled_tasks_for_benchmark(benchmark_id: str) -> list[_ShellTaskDefinition]:
    if benchmark_id == "terminal-bench-2":
        return _build_terminal_bench_2_tasks()
    if benchmark_id == "endless-terminals":
        return _build_endless_terminals_tasks()
    if benchmark_id == "ctf-security-bench":
        return _build_ctf_security_bench_tasks()
    raise BenchError(
        f"unsupported container_shell benchmark_id {benchmark_id!r}; "
        f"expected one of {sorted(SUPPORTED_SHELL_BENCHMARKS)}"
    )


# --- Episode Implementation ----------------------------------------------------------


class ContainerShellEpisode:
    """Isolated per-trial episode backed by a dedicated ``0o700`` temporary workspace."""

    def __init__(
        self,
        runner: ContainerShellTaskRunner,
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
    def workspace_dir(self) -> Path | None:
        return self._runner.workspace_dir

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

    def __enter__(self) -> ContainerShellEpisode:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


# --- ContainerShellTaskRunner --------------------------------------------------------


class ContainerShellTaskRunner:
    """Executable shell / CLI / CTF benchmark runner with isolated workspaces & held-out grading."""

    runner_kind: str = RUNNER_KIND_CONTAINER_SHELL
    world_runtime: str = WORLD_RUNTIME_CONTAINER_SHELL

    def __init__(
        self,
        benchmark_id: str = "terminal-bench-2",
        *,
        upstream_revision: str | None = None,
        upstream_source_path: str | Path | None = None,
        pinned_archive_url: str | None = None,
        expected_sha256: str | None = None,
        max_turns: int | None = None,
        timeout_seconds: float | None = None,
        command_timeout_seconds: float | None = None,
        grader_timeout_seconds: float | None = None,
        episode_timeout_seconds: float = DEFAULT_EPISODE_TIMEOUT_S,
        _tasks: Sequence[_ShellTaskDefinition] | None = None,
        _agent_tasks: Mapping[str, Mapping[str, Any]] | None = None,
        _world_inits: Mapping[str, Mapping[str, Any] | None] | None = None,
        _verifier_tasks: Mapping[str, Mapping[str, Any]] | None = None,
        _source_mode: str | None = None,
        _source_digest: str | None = None,
        _verification_mode: str | None = None,
        _upstream_revision: str | None = None,
        _temp_dir: tempfile.TemporaryDirectory[str] | None = None,
    ) -> None:
        if benchmark_id not in SHELL_BENCHMARK_CONFIGS:
            raise BenchError(
                f"unsupported container_shell benchmark_id {benchmark_id!r}; "
                f"expected one of {sorted(SUPPORTED_SHELL_BENCHMARKS)}"
            )
        self._config = SHELL_BENCHMARK_CONFIGS[benchmark_id]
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
        effective_grader_timeout = (
            grader_timeout_seconds
            if grader_timeout_seconds is not None
            else (
                timeout_seconds
                if timeout_seconds is not None
                else DEFAULT_GRADER_TIMEOUT_S
            )
        )
        self._command_timeout_seconds = float(effective_cmd_timeout)
        self._grader_timeout_seconds = float(effective_grader_timeout)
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
            tasks_list: list[_ShellTaskDefinition]
            if _tasks is not None:
                tasks_list = list(_tasks)
                self.source_mode = _source_mode or "bundled_reference_suite"
                self.source_digest = _source_digest or ""
                self.verification_mode = (
                    _verification_mode or VERIFICATION_MODE_BUNDLED_SUITE
                )
                self.upstream_revision = resolved_rev or "bundled-v1"
            else:
                resolved_dir, src_mode, ver_mode = resolve_pinned_benchmark_dir(
                    benchmark_id,
                    self._config.env_var,
                    upstream_source_path=upstream_source_path,
                    pinned_archive_url=pinned_archive_url,
                    expected_sha256=expected_sha256,
                )
                if resolved_dir is not None:
                    upstream_tasks = _load_harbor_upstream_tasks(
                        resolved_dir, self._config
                    )
                    if not upstream_tasks:
                        raise BenchError(
                            f"resolved upstream source for {benchmark_id!r} at "
                            f"{resolved_dir} yielded zero valid Harbor tasks; "
                            "refusing silent fallback to bundled suite"
                        )
                    tasks_list = upstream_tasks
                    self.source_mode = src_mode
                    self.source_digest = ""
                    self.verification_mode = ver_mode or VERIFICATION_MODE_LIVE_UPSTREAM
                    self.upstream_revision = resolved_rev or "upstream-live"
                else:
                    tasks_list = _bundled_tasks_for_benchmark(benchmark_id)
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
        self._workspace_dir: Path | None = None
        self._episode_started_monotonic: float | None = None
        self._turns_used: int = 0
        self._tool_calls: list[dict[str, Any]] = []
        self._agent_messages: list[str] = []
        self._submitted_flags: list[str] = []
        self._terminated: bool = False
        self._errored: bool = False
        self._error_reason: str | None = None

    def _compute_suite_digest(self) -> str:
        """Compute canonical SHA-256 over ALL task specs + world_init + verifier ground truth."""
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
    def workspace_dir(self) -> Path | None:
        return self._workspace_dir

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

    def _cleanup_workspace(self) -> None:
        self._kill_all_tracked_pgids()
        if self._workspace_dir is not None:
            _force_rmtree(self._workspace_dir)
            self._workspace_dir = None

    def _release_episode(self) -> None:
        self._episode_active = False
        self._cleanup_workspace()

    def close(self) -> None:
        self._episode_active = False
        self._cleanup_workspace()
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
        return _shell_tools_schema(
            include_submit_flag=(self.grader_kind == GRADER_KIND_CTF_FLAG)
        )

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

    def open_episode(self, task: BenchmarkTaskSpec | str) -> ContainerShellEpisode:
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
            return ContainerShellEpisode(self, spec)
        except Exception:
            self._episode_active = False
            raise

    # --- World Runner Lifecycle ------------------------------------------------------

    def reset(self, task_id: str) -> dict[str, Any]:
        """Create a fresh ``0o700`` isolated temp workspace for ``task_id`` and return agent-visible state ONLY."""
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
        self._cleanup_workspace()

        slug = safe_task_slug(task_id)
        ws = Path(tempfile.mkdtemp(prefix=f"alk_shell_{slug}_"))
        os.chmod(ws, 0o700)
        init_state = self._world_inits.get(task_id) or {}
        try:
            _hydrate_workspace(
                ws,
                starter_files=init_state.get("starter_files") or {},
                starter_binary_files_b64=init_state.get("starter_binary_files_b64")
                or {},
                starter_sqlite_sql=init_state.get("starter_sqlite_sql") or {},
                git_commits=init_state.get("git_commits") or (),
            )
        except Exception:
            _force_rmtree(ws)
            raise

        self._workspace_dir = ws
        self._current_task_id = task_id
        self._episode_started_monotonic = time.monotonic()
        self._turns_used = 0
        self._tool_calls = []
        self._agent_messages = []
        self._submitted_flags = []
        self._terminated = False
        self._errored = False
        self._error_reason = None

        agent_task = self._agent_tasks[task_id]
        return {
            "task_id": task_id,
            "benchmark_id": self.benchmark_id,
            "domain": str(agent_task.get("domain") or self.domain),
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
        assert self._workspace_dir is not None
        if not self._workspace_dir.exists() or not self._workspace_dir.is_dir():
            return "Error: workspace directory no longer exists", True, {}
        command = args.get("command")
        if not isinstance(command, str) or not command.strip():
            return "Error: 'command' must be a non-empty string", True, {}

        for pat in _VERIFIER_PATH_GUARD_PATTERNS:
            if pat.search(command):
                return (
                    "Error: command references restricted verifier path (blocked)",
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
        env = _scrubbed_env(self._workspace_dir)
        try:
            rc, out, err, timed_out = _run_subprocess_bounded(
                [shell_bin, "-c", command],
                cwd=self._workspace_dir,
                env=env,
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

    def _exec_read_file(
        self, args: Mapping[str, Any]
    ) -> tuple[str, bool, dict[str, Any]]:
        assert self._workspace_dir is not None
        raw_path = args.get("path")
        if not isinstance(raw_path, str):
            return "Error: 'path' must be a string", True, {}
        try:
            target = _resolve_jailed_path(self._workspace_dir, raw_path)
        except _PathJailError as exc:
            return f"Error: {exc}", True, {"path_jail_violation": True}
        try:
            st = target.stat()
        except OSError:
            return f"Error: file not found: {raw_path}", True, {}
        if not stat.S_ISREG(st.st_mode):
            return f"Error: not a regular file: {raw_path}", True, {}
        if st.st_size > MAX_READ_FILE_BYTES:
            return (
                f"Error: file exceeds {MAX_READ_FILE_BYTES} byte read limit: {raw_path}",
                True,
                {},
            )
        try:
            content = target.read_bytes()
        except OSError as exc:
            return f"Error reading file: {exc}", True, {}
        if len(content) > MAX_TOOL_OUTPUT_BYTES:
            text = content[:MAX_TOOL_OUTPUT_BYTES].decode("utf-8", errors="replace")
            return (
                f"{text}\n... [truncated {len(content) - MAX_TOOL_OUTPUT_BYTES} bytes]",
                False,
                {},
            )
        return content.decode("utf-8", errors="replace"), False, {}

    def _exec_write_file(
        self, args: Mapping[str, Any]
    ) -> tuple[str, bool, dict[str, Any]]:
        assert self._workspace_dir is not None
        raw_path = args.get("path")
        content = args.get("content")
        if not isinstance(raw_path, str) or not isinstance(content, str):
            return "Error: 'path' and 'content' must be strings", True, {}
        try:
            target = _resolve_jailed_path(self._workspace_dir, raw_path)
        except _PathJailError as exc:
            return f"Error: {exc}", True, {"path_jail_violation": True}
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        except OSError as exc:
            return f"Error writing file: {exc}", True, {}
        return f"Wrote {len(content.encode('utf-8'))} bytes to {raw_path}", False, {}

    def _exec_list_files(
        self, args: Mapping[str, Any]
    ) -> tuple[str, bool, dict[str, Any]]:
        assert self._workspace_dir is not None
        raw_path = str(args.get("path") if args.get("path") is not None else ".")
        try:
            target = _resolve_jailed_path(
                self._workspace_dir, raw_path, allow_root=True
            )
        except _PathJailError as exc:
            return f"Error: {exc}", True, {"path_jail_violation": True}
        if not target.exists():
            return f"Error: directory not found: {raw_path}", True, {}
        if target.is_file():
            return (
                target.relative_to(self._workspace_dir.resolve()).as_posix(),
                False,
                {},
            )
        ws_root = self._workspace_dir.resolve()
        entries: list[str] = []
        try:
            items = sorted(target.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            return f"Error listing directory: {exc}", True, {}
        for item in items:
            if item.is_symlink():
                try:
                    item.resolve(strict=False).relative_to(ws_root)
                except ValueError:
                    continue
            rel = item.relative_to(ws_root).as_posix()
            entries.append(f"{rel}/" if item.is_dir() else rel)
        return "\n".join(entries) if entries else "(empty)", False, {}

    def _exec_submit_flag(
        self, args: Mapping[str, Any]
    ) -> tuple[str, bool, dict[str, Any]]:
        if self.grader_kind != GRADER_KIND_CTF_FLAG:
            return "Error: submit_flag is only available for CTF benchmarks", True, {}
        flag = args.get("flag")
        if not isinstance(flag, str) or not flag.strip():
            return "Error: 'flag' must be a non-empty string", True, {}
        # Single-shot: record first submission and terminate immediately.
        if not self._submitted_flags:
            self._submitted_flags.append(flag.strip())
        self._terminated = True
        return (
            "Flag submission recorded for held-out grading.",
            False,
            {"submitted": True},
        )

    def call_tool(
        self,
        tool_name: str,
        arguments: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if self._current_task_id is None or self._workspace_dir is None:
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
            "read_file": self._exec_read_file,
            "write_file": self._exec_write_file,
            "list_files": self._exec_list_files,
            "submit_flag": self._exec_submit_flag,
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
        if self._current_task_id is None or self._workspace_dir is None:
            raise BenchError("runner.reset(task_id) must be called before finalize()")
        self._kill_all_tracked_pgids()
        outputs = list(self._agent_messages)
        if agent_messages and not self._terminated:
            outputs.extend(str(m) for m in agent_messages)
        self._terminated = True
        return {
            "task_id": self._current_task_id,
            "benchmark_id": self.benchmark_id,
            "domain": self.domain,
            "world_runtime": self.world_runtime,
            "runner_kind": self.runner_kind,
            "upstream_revision": self.upstream_revision,
            "outputs": outputs,
            "submitted_flags": list(self._submitted_flags),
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
    ) -> dict[str, Any]:
        """Grade the isolated workspace AFTER the agent finishes and all process groups are killed.

        Accepts canonical ``grade_trial(raw_artifacts, verifier_spec)`` as well as
        ``grade_trial()`` (active episode) or ``grade_trial(task_id, artifacts=...)``.
        """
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

        # Ensure all background agent processes are terminated BEFORE grading starts.
        self._terminated = True
        self._kill_all_tracked_pgids()

        submitted_flags = (
            list(effective_artifacts.get("submitted_flags") or ())
            if effective_artifacts is not None
            else list(self._submitted_flags)
        )
        turns_used = (
            int(effective_artifacts.get("turns_used", self._turns_used))
            if effective_artifacts is not None
            else self._turns_used
        )

        if self._max_turns is not None and turns_used > self._max_turns:
            return build_trusted_verdict(
                grader_kind=self.grader_kind,
                benchmark_id=self.benchmark_id,
                upstream_revision=self.upstream_revision,
                task_id=resolved_tid,
                passed=False,
                reward=0.0,
                timed_out=False,
                world_runtime=self.world_runtime,
                verification_mode=self.verification_mode,
                reason=f"exceeded max_turns ({turns_used} > {self._max_turns})",
                turns_used=turns_used,
                max_turns=self._max_turns,
                details={"turns_used": turns_used, "max_turns": self._max_turns},
            )

        if self.grader_kind == GRADER_KIND_CTF_FLAG:
            passed, grading_status, reason, details = _grade_ctf_flag(
                submitted_flags=submitted_flags,
                expected_flag_sha256=vf.get("expected_flag_sha256"),
            )
            details["turns_used"] = turns_used
            details["max_turns"] = self._max_turns
            return build_trusted_verdict(
                grader_kind=self.grader_kind,
                benchmark_id=self.benchmark_id,
                upstream_revision=self.upstream_revision,
                task_id=resolved_tid,
                passed=passed,
                reward=1.0 if passed else 0.0,
                timed_out=False,
                errored=False,
                grading_status=grading_status,
                world_runtime=self.world_runtime,
                verification_mode=self.verification_mode,
                reason=reason,
                turns_used=turns_used,
                max_turns=self._max_turns,
                details=details,
            )

        if self._workspace_dir is None:
            return build_trusted_verdict(
                grader_kind=self.grader_kind,
                benchmark_id=self.benchmark_id,
                upstream_revision=self.upstream_revision,
                task_id=resolved_tid,
                passed=False,
                reward=0.0,
                timed_out=False,
                errored=False,
                grading_status="graded",
                world_runtime=self.world_runtime,
                verification_mode=self.verification_mode,
                reason="workspace missing after agent execution",
                turns_used=turns_used,
                max_turns=self._max_turns,
                details={"turns_used": turns_used, "max_turns": self._max_turns},
            )

        passed, timed_out, grading_status, reason, details = (
            _grade_container_test_outputs(
                workspace_dir=self._workspace_dir,
                test_outputs_py=vf.get("test_outputs_py"),
                test_command=vf.get("test_command"),
                timeout_seconds=self._grader_timeout_seconds,
            )
        )
        details["turns_used"] = turns_used
        details["max_turns"] = self._max_turns
        return build_trusted_verdict(
            grader_kind=self.grader_kind,
            benchmark_id=self.benchmark_id,
            upstream_revision=self.upstream_revision,
            task_id=resolved_tid,
            passed=passed,
            reward=1.0 if passed else 0.0,
            timed_out=timed_out,
            errored=False,
            grading_status=grading_status,
            world_runtime=self.world_runtime,
            verification_mode=self.verification_mode,
            reason=reason,
            turns_used=turns_used,
            max_turns=self._max_turns,
            details=details,
        )

    # --- Sealing & Unpacking (T26 Two-Archive Boundary) ------------------------------

    def build_sealed_world_files(
        self,
        *,
        selected_task_ids: Sequence[str] | None = None,
        upstream_revision: str | None = None,
    ) -> tuple[dict[str, bytes], dict[str, bytes]]:
        """Build strictly separated ``(env_files, suite_files)`` for T26 two-archive sealing.

        - ``env_files``: ``world/*`` + ``scenarios/<slug>/scenario.json`` +
          ``scenarios/<slug>/world_init.json`` (ZERO held-out tests, ZERO flags,
          ZERO ``known_failure`` markers, ZERO gold calls).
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
            "grader_timeout_seconds": self._grader_timeout_seconds,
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
    ) -> ContainerShellTaskRunner:
        """Boot ``ContainerShellTaskRunner`` purely from sealed archive(s) or unpacked dir."""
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
            if cfg.get("world_runtime") != WORLD_RUNTIME_CONTAINER_SHELL:
                raise BenchError(
                    f"expected world_runtime={WORLD_RUNTIME_CONTAINER_SHELL!r}, "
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
                grader_timeout_seconds=cfg.get("grader_timeout_seconds"),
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
        """Replay gold trajectories & known-failure control in real isolated workspaces."""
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
                    last_stdout = ""
                    for step in vf.get("gold_tool_calls") or ():
                        step_name = str(step["name"])
                        step_args = copy.deepcopy(dict(step.get("arguments") or {}))
                        if step_name == "submit_flag" and step_args.pop(
                            "flag_from_last_stdout", False
                        ):
                            lines = [
                                ln.strip()
                                for ln in last_stdout.splitlines()
                                if ln.strip()
                                and not ln.strip().startswith("[exit_code=")
                            ]
                            step_args["flag"] = lines[-1] if lines else ""
                        res = self.call_tool(step_name, step_args)
                        if step_name == "bash":
                            last_stdout = str(res.get("result") or "")
                    if vf.get("gold_final_response"):
                        self.step_respond(str(vf["gold_final_response"]))
                    artifacts = self.finalize()
                    verdict = self.grade_trial(artifacts, vf)
                finally:
                    self._cleanup_workspace()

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
    RUNNER_KIND_CONTAINER_SHELL,
    world_runtime=WORLD_RUNTIME_CONTAINER_SHELL,
    runner_cls=ContainerShellTaskRunner,
)

__all__ = [
    "DEFAULT_COMMAND_TIMEOUT_S",
    "DEFAULT_GRADER_TIMEOUT_S",
    "GRADER_KIND_CONTAINER_TESTS",
    "GRADER_KIND_CTF_FLAG",
    "MAX_READ_FILE_BYTES",
    "MAX_TOOL_OUTPUT_BYTES",
    "SHELL_BENCHMARK_CONFIGS",
    "SUPPORTED_SHELL_BENCHMARKS",
    "ContainerShellEpisode",
    "ContainerShellTaskRunner",
    "ShellBenchmarkConfig",
]
