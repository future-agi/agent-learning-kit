"""Whether customer processes run as their own OS users, decided once per harness process.

A hosted platform that can grant it starts the harness as its own user holding the capabilities
below, and sets ``ALK_PROCESS_ISOLATION=required`` in the same step. The harness then clears its
ambient capability set, so nothing it executes inherits a capability, and every customer process
and build step runs as its declared user. A process that only holds the harness's files then
cannot read them, held-back cases included.

Per-user isolation also needs containment: every customer execution in a cgroup of its own, so
stopping it stops whatever it started (`containment.py`). It also needs a kernel that stops a
user from hard-linking a file it does not own (``fs.protected_hardlinks``), which the link-count
checks in `user_files.py` rely on. A host without both gets no per-user isolation.

Without the grant, every process runs as the harness's own user, as before. When the platform
asked for isolation and the capabilities, the containment or the hard-link protection did not
arrive, the harness refuses to start rather than run customer code next to the cases it must not
see.
"""

from __future__ import annotations

import ctypes
import logging
import os
import sys
from collections.abc import Callable, Mapping
from enum import Enum
from pathlib import Path

from . import containment

logger = logging.getLogger(__name__)

ISOLATION_ENV = "ALK_PROCESS_ISOLATION"

# chown, dac_override, fowner, kill, setgid, setuid: to start a process as its declared user,
# and to stop, re-mode and remove what that process owns afterwards.
_CAPABILITIES = (1 << 0) | (1 << 1) | (1 << 3) | (1 << 5) | (1 << 6) | (1 << 7)
_PR_CAP_AMBIENT = 47
_PR_CAP_AMBIENT_CLEAR_ALL = 4


class IsolationMode(str, Enum):
    """Process UID isolation mode for customer workloads.

    OS-enforced separation that prevents a running agent process from replacing
    staged startup hooks inside its world directory applies only under
    ``PER_USER`` isolation. Under ``FIXED_USER`` (default on hosts without
    per-user capabilities, including single-user containers), the harness and
    child processes share one UID; the harness therefore re-verifies hook file
    contents on spawn/reset and authenticates hook-written trace/mark records
    with a per-start secret key.
    """

    FIXED_USER = "fixed_user"
    PER_USER = "per_user"


class IsolationUnavailable(RuntimeError):
    """The platform asked for per-user isolation, and this process cannot provide it."""


_mode = IsolationMode.FIXED_USER


def isolation_mode() -> IsolationMode:
    """The mode ``establish_isolation`` chose; fixed-user until it runs."""
    return _mode


def establish_isolation(
    environ: Mapping[str, str] | None = None,
    *,
    status_path: Path = Path("/proc/self/status"),
    protected_hardlinks: Path = Path("/proc/sys/fs/protected_hardlinks"),
    contain: Callable[[], containment.Containment | None] = containment.probe,
) -> IsolationMode:
    """Choose this process's mode. Call once, before the harness starts any child."""
    global _mode
    values: Mapping[str, str] = os.environ if environ is None else environ
    required = values.get(ISOLATION_ENV) == "required"
    if _effective_capabilities(status_path) & _CAPABILITIES != _CAPABILITIES:
        return _unavailable(required, "this process does not hold the capabilities it needs")
    if not _hardlinks_protected(protected_hardlinks):
        # The harness checks a file's link count before it acts on a file in a user's folder.
        # That check holds only while a user cannot link a file it does not own.
        return _unavailable(
            required,
            "this kernel lets a user hard-link a file it does not own "
            "(fs.protected_hardlinks is not 1)",
            fallback="per-user isolation is off: fs.protected_hardlinks is not 1; "
            "every process runs as the harness's own user",
        )
    subtree = contain()
    if subtree is None:
        # A container that holds the capabilities but a read-only cgroupfs (a local Docker
        # harness): run as before, and say so, rather than isolate what it cannot stop.
        return _unavailable(
            required,
            "this host gives the harness no cgroup to contain each process in",
            fallback="per-user isolation is off: no writable cgroup to contain customer "
            "processes; every process runs as the harness's own user",
        )
    _clear_ambient_capabilities()
    # The harness's own files stay its own; a declared-user child gets the usual umask back.
    os.umask(0o077)
    containment.enable(subtree)
    _mode = IsolationMode.PER_USER
    return _mode


def _unavailable(required: bool, reason: str, *, fallback: str | None = None) -> IsolationMode:
    """Refuse to start when the platform asked for isolation; else run as before, and log
    ``fallback`` when there is one."""
    global _mode
    if required:
        raise IsolationUnavailable(
            "process_isolation_unavailable: the platform asked for per-user isolation, but "
            + reason
        )
    if fallback is not None:
        logger.warning(fallback)
    _mode = IsolationMode.FIXED_USER
    return _mode


def _hardlinks_protected(path: Path) -> bool:
    try:
        return path.read_text(encoding="ascii").strip() == "1"
    except OSError:
        return False


def _effective_capabilities(status_path: Path) -> int:
    try:
        text = status_path.read_text(encoding="utf-8")
    except OSError:
        return 0  # no /proc (macOS): no capabilities to use
    for line in text.splitlines():
        if line.startswith("CapEff:"):
            return int(line.split()[1], 16)
    return 0


def _clear_ambient_capabilities() -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(_PR_CAP_AMBIENT, _PR_CAP_AMBIENT_CLEAR_ALL, 0, 0, 0) != 0:
        raise IsolationUnavailable(
            "process_isolation_unavailable: could not clear the ambient capability set "
            f"(errno {ctypes.get_errno()})"
        )


def drop_ambient_capabilities() -> bool:
    """Best effort: clear the ambient capability set on a server that could not isolate and will serve only
    ``/health``, so nothing it might still start inherits a capability. True when cleared; never raises."""
    if not sys.platform.startswith("linux"):
        return False
    try:
        _clear_ambient_capabilities()
    except (IsolationUnavailable, OSError, AttributeError) as exc:
        logger.warning("could not clear the ambient capability set: %s", exc)
        return False
    return True


def writable_harness_source(roots: list[Path] | None = None) -> list[str]:
    """Every file and folder of the harness's own source (each `fi` package root) that the current user can write.
    The tested agent shares the harness's user under `fixed_user`, so a writable one is a grader it could rewrite;
    the image installs it root-owned without a write bit, and the template checks this stays empty."""
    if roots is None:
        import fi

        roots = [Path(one) for one in fi.__path__]
    found: list[str] = []
    for root in roots:
        for path in [root, *sorted(root.rglob("*"))]:
            if not path.is_symlink() and os.access(path, os.W_OK):
                found.append(str(path))
    return found


_PR_SET_DUMPABLE = 4
_PR_SET_NO_NEW_PRIVS = 38


def _load_prctl():
    if not sys.platform.startswith("linux"):
        return None, None
    import ctypes.util

    lib_name = ctypes.util.find_library("c")
    libc = (
        ctypes.CDLL(lib_name, use_errno=True)
        if lib_name
        else ctypes.CDLL(None, use_errno=True)
    )
    fn = libc.prctl
    fn.argtypes = [
        ctypes.c_int,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_ulong,
    ]
    fn.restype = ctypes.c_int
    return fn, ctypes.get_errno


# Loaded once at import time in the parent so preexec_fn never calls dlopen after fork().
_PRCTL_FN, _GET_ERRNO = _load_prctl()


def disable_dumpable() -> bool:
    """Set PR_SET_DUMPABLE=0 on Linux so same-UID child processes cannot read /proc/<pid>/environ or ptrace us."""
    if _PRCTL_FN is None or _GET_ERRNO is None:
        return False
    if _PRCTL_FN(_PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
        err = _GET_ERRNO()
        raise OSError(err, os.strerror(err), "prctl(PR_SET_DUMPABLE)")
    return True


def set_no_new_privs() -> None:
    """Lock PR_SET_NO_NEW_PRIVS on Linux so setuid/setgid binaries cannot elevate privileges."""
    if _PRCTL_FN is None or _GET_ERRNO is None:
        return
    if _PRCTL_FN(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        err = _GET_ERRNO()
        raise OSError(err, os.strerror(err), "prctl(PR_SET_NO_NEW_PRIVS)")
