"""Shared bounded subprocess execution and OS-user isolation primitives for bench runners.

Extracted from ``container_shell.py`` and ``repo_patch_swe.py`` so every shell/SWE/Harbor
runner shares one hardened subprocess executor:

- Own process session (``start_new_session=True``) + unconditional ``os.killpg(..., SIGKILL)``.
- POSIX resource limits (``RLIMIT_CPU``, ``RLIMIT_FSIZE``, ``RLIMIT_NOFILE``, Linux ``RLIMIT_NPROC``).
- Streaming 64 KiB output caps with immediate process-group termination on overflow.
- Optional distinct OS-user privilege drop via ``Popen(user=..., group=..., extra_groups=[])``
  using ``run_as_user`` (with backward-compatible ``grader_user`` alias).
- Scrubbed subprocess environment that never forwards ``ALK_*`` variables (including
  ``ALK_VERIFIER_CANARY_ORDER``) or verifier path variables into agent/grader subprocesses.
"""

from __future__ import annotations

import os
import resource
import signal
import subprocess
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .._errors import BenchError

ENV_BENCH_AGENT_USER = "ALK_BENCH_AGENT_USER"

MAX_TOOL_OUTPUT_BYTES = 65_536  # 64 KiB streaming cap per stdout/stderr stream
MAX_SUBPROCESS_FSIZE_BYTES = 64 * 1024 * 1024  # 64 MiB RLIMIT_FSIZE
MAX_SUBPROCESS_NOFILE = 256
MAX_SUBPROCESS_NPROC_LINUX = 512

_SCRUBBED_ENV_BLOCKED_KEYS: frozenset[str] = frozenset(
    {
        "PYTHONPATH",
        "PYTHONSTARTUP",
        "VIRTUAL_ENV",
        "VERIFIER_DIR",
        "TEST_DIR",
        "ALK_VERIFIER_CANARY_ORDER",
    }
)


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
    """Build a minimal deterministic child env that strips verifier and ``ALK_*`` keys.

    Explicitly strips ``ALK_VERIFIER_CANARY_ORDER`` (along with all ``ALK_*`` keys and
    Python/verifier path variables) so grading and agent subprocesses never inherit it.
    """
    venv_bin = str(Path(sys.executable).parent)
    py_bin = str(Path(sys.executable).resolve().parent)
    path_parts = [venv_bin]
    if py_bin != venv_bin:
        path_parts.append(py_bin)
    path_parts.extend(["/usr/local/bin", "/usr/bin", "/bin"])
    base_path = ":".join(path_parts)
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
            if key_str in _SCRUBBED_ENV_BLOCKED_KEYS or key_str.startswith("ALK_"):
                continue
            env[key_str] = str(v)
    env.pop("ALK_VERIFIER_CANARY_ORDER", None)
    return env


def _resolve_user_uid_gid(username: str) -> tuple[int, int]:
    """Resolve an OS username to ``(uid, gid)`` via ``pwd.getpwnam``."""
    import pwd

    pw = pwd.getpwnam(username)
    return int(pw.pw_uid), int(pw.pw_gid)


_resolve_grader_uid_gid = _resolve_user_uid_gid


def _resolve_configured_agent_user(
    env: Mapping[str, str] | None = None,
) -> tuple[str | None, int | None, int | None]:
    """Resolve ``ALK_BENCH_AGENT_USER`` once into ``(username, uid, gid)`` or ``(None, None, None)``.

    Fail-closed: raises :class:`BenchError` if ``ALK_BENCH_AGENT_USER`` is set to a user
    that cannot be resolved, rather than silently falling back to same-UID execution.
    """
    source = os.environ if env is None else env
    raw_user = str(source.get(ENV_BENCH_AGENT_USER, "") or "").strip()
    if not raw_user:
        return None, None, None
    try:
        uid, gid = _resolve_user_uid_gid(raw_user)
    except KeyError as exc:
        raise BenchError(
            f"{ENV_BENCH_AGENT_USER}={raw_user!r} could not be resolved via pwd.getpwnam"
        ) from exc
    return raw_user, uid, gid


def _chown_tree(root: Path, uid: int, gid: int) -> None:
    """Transfer a workspace, verifier tree, or single file to ``(uid, gid)`` without following symlinks."""
    if os.geteuid() == uid and os.getegid() == gid:
        return
    if root.is_symlink():
        return
    if not root.is_dir():
        os.lchown(root, uid, gid)
        return
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        os.lchown(dirpath, uid, gid)
        for name in dirnames:
            p = Path(dirpath) / name
            if not p.is_symlink():
                os.lchown(p, uid, gid)
        for name in filenames:
            p = Path(dirpath) / name
            if not p.is_symlink():
                os.lchown(p, uid, gid)


_chown_tree_for_grader = _chown_tree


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
    run_as_user: str | None = None,
    grader_user: str | None = None,
) -> tuple[int | None, str, str, bool]:
    """Run subprocess in its own session with rlimits, streaming output caps, and process-group SIGKILL cleanup.

    ``run_as_user`` drops privileges to the named OS user via ``Popen(user=, group=, extra_groups=[])``.
    ``grader_user`` is retained as a backward-compatible keyword alias for ``run_as_user``.
    """
    if (
        run_as_user is not None
        and grader_user is not None
        and run_as_user != grader_user
    ):
        raise ValueError(
            f"conflicting run_as_user={run_as_user!r} and grader_user={grader_user!r}"
        )
    effective_user = run_as_user if run_as_user is not None else grader_user

    popen_extra: dict[str, Any] = {}
    if effective_user is not None:
        uid, gid = _resolve_user_uid_gid(effective_user)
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
        # killpg cleans up the command process group (note: a fork()+setsid() child
        # can still escape killpg — tracked separately as R-11). When run_as_user is
        # configured to a distinct UID (e.g. svc-agent-0), agent commands run isolated
        # from control-owned 0o700 verifier directories.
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


__all__ = [
    "ENV_BENCH_AGENT_USER",
    "MAX_SUBPROCESS_FSIZE_BYTES",
    "MAX_SUBPROCESS_NOFILE",
    "MAX_SUBPROCESS_NPROC_LINUX",
    "MAX_TOOL_OUTPUT_BYTES",
    "_chown_tree",
    "_chown_tree_for_grader",
    "_kill_pgid",
    "_make_rlimit_preexec",
    "_resolve_configured_agent_user",
    "_resolve_grader_uid_gid",
    "_resolve_user_uid_gid",
    "_run_subprocess_bounded",
    "_scrubbed_env",
]
