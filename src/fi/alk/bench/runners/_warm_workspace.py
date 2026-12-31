"""Hydration-template cache for warm per-task workspace resets (W-1..W-7).

Eliminates repeated ``git init`` / ``git commit`` / ``sqlite3`` setup across
GRPO rollout groups of the same task while preserving strict episode isolation:

- W-1: Every episode still receives a fresh ``mkdtemp(0o700)`` directory; only
  the initial workspace contents are extracted from the cached in-memory template.
- W-2: Templates hold ONLY agent-visible ``world_init`` state (never verifier
  files, flags, or withheld solutions).
- W-3: Template tarballs are stored strictly in process memory (never written to
  the shared tmpdir), their SHA-256 digest is verified before every extract, and
  caching is ONLY enabled when agent commands run under a distinct OS UID from
  the runner (``isolated_agent_uid=True``). Under same-UID local execution, warm
  caching defaults OFF and bypasses cache population so a sibling agent reaching
  an in-flight ``alk_shell_*`` workspace can never poison later episodes.
- W-4: Extraction validates every member (path confinement, bounded member count
  and bytes, no hardlinks/devices/FIFOs, only workspace-confined relative symlinks)
  while preserving empty directories, safe relative symlinks, and POSIX file modes.
- W-5: Fail-open to cold hydration on any cache or digest error.
- W-6: LRU bounded by ``max_tasks`` and ``max_bytes``; single templates exceeding
  ``max_bytes // 4`` are never cached.
- W-7: No concurrency or pool semantics change; ``RLock`` guards only the LRU map.
"""

from __future__ import annotations

import gzip
import hashlib
import hmac
import io
import json
import logging
import os
import posixpath
import shutil
import stat
import tarfile
import threading
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .._errors import BenchError
from ..upstream_tau import (
    MAX_ARCHIVE_MEMBERS,
    MAX_ARCHIVE_TOTAL_BYTES,
    _stream_copy_bounded,
    _validate_archive_member_path,
)

logger = logging.getLogger(__name__)

ENV_CACHE_MAX_TASKS = "ALK_BENCH_WS_CACHE_MAX_TASKS"
ENV_CACHE_MAX_BYTES = "ALK_BENCH_WS_CACHE_MAX_BYTES"
ENV_CACHE_DISABLE = "ALK_BENCH_WS_CACHE_DISABLE"

DEFAULT_CACHE_MAX_TASKS = 32
DEFAULT_CACHE_MAX_BYTES = 512 * 1024 * 1024  # 512 MiB


def is_isolated_agent_uid(agent_uid: int | None = None) -> bool:
    """Return True ONLY when agent commands execute under a concrete OS UID != runner UID.

    Never inferred from environment variables such as ``ALK_PROCESS_ISOLATION`` because
    ``ContainerShellTaskRunner`` runs agent bash commands under the runner's own UID unless
    a concrete ``agent_uid`` is explicitly wired (e.g. via ``ALK_BENCH_AGENT_USER``) and
    differs from ``os.getuid()``.
    """
    if agent_uid is None or isinstance(agent_uid, bool):
        return False
    uid = int(agent_uid)
    return uid >= 0 and uid != os.getuid()


def _parse_int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
        return val if val >= 0 else default
    except ValueError:
        return default


def _is_disabled_env() -> bool:
    return os.environ.get(ENV_CACHE_DISABLE, "").strip().lower() in {"1", "true", "yes"}


def _force_rmtree_local(path: Path) -> None:
    if not path.exists() and not path.is_symlink():
        return

    def _on_err(func: Any, target: str, _exc: Any) -> None:
        try:
            os.chmod(target, stat.S_IRWXU)
            func(target)
        except OSError:
            pass

    shutil.rmtree(path, onerror=_on_err)


def _clear_directory_contents(directory: Path) -> None:
    if not directory.is_dir():
        return
    for child in list(directory.iterdir()):
        if child.is_dir() and not child.is_symlink():
            _force_rmtree_local(child)
        else:
            try:
                child.unlink()
            except OSError:
                try:
                    os.chmod(child, stat.S_IRWXU)
                    child.unlink()
                except OSError:
                    pass


def _is_safe_relative_symlink(rel_member_posix: str, linkname: str) -> bool:
    """Return True iff ``linkname`` is a relative symlink that stays within workspace root."""
    if not linkname or "\x00" in linkname:
        return False
    if linkname.startswith("/") or os.path.isabs(linkname):
        return False
    parent = posixpath.dirname(rel_member_posix)
    joined = posixpath.normpath(posixpath.join(parent, linkname)) if parent else posixpath.normpath(linkname)
    if joined == ".." or joined.startswith("../") or joined.startswith("/"):
        return False
    return True


def _build_workspace_tar_gz_bytes(root: Path) -> bytes:
    """Archive ``root`` into deterministic gzipped tar bytes in memory.

    Preserves empty directories, safe workspace-confined relative symlinks, and
    POSIX file/directory permission bits so warm extraction matches cold hydration.
    """
    entries: list[tuple[str, str, Path, os.stat_result]] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dp = Path(dirpath)
        dirnames.sort()
        filenames.sort()
        for dname in list(dirnames):
            entry = dp / dname
            rel = entry.relative_to(root).as_posix()
            st = os.lstat(entry)
            if stat.S_ISLNK(st.st_mode):
                entries.append((rel, "sym", entry, st))
                dirnames.remove(dname)
            elif stat.S_ISDIR(st.st_mode):
                entries.append((rel, "dir", entry, st))
        for fname in filenames:
            entry = dp / fname
            rel = entry.relative_to(root).as_posix()
            st = os.lstat(entry)
            if stat.S_ISLNK(st.st_mode):
                entries.append((rel, "sym", entry, st))
            elif stat.S_ISREG(st.st_mode):
                entries.append((rel, "reg", entry, st))

    entries.sort(key=lambda item: item[0])

    buf = io.BytesIO()
    with (
        gzip.GzipFile(filename="", mode="wb", fileobj=buf, mtime=0) as gz_fp,
        tarfile.open(fileobj=gz_fp, mode="w", format=tarfile.PAX_FORMAT) as tf,
    ):
        for rel, kind, entry, st in entries:
            mode = stat.S_IMODE(st.st_mode)
            if kind == "dir":
                info = tarfile.TarInfo(name=rel)
                info.type = tarfile.DIRTYPE
                info.mode = mode
                info.mtime = 0
                info.uid = 0
                info.gid = 0
                info.uname = ""
                info.gname = ""
                tf.addfile(info)
            elif kind == "sym":
                linkname = os.readlink(entry)
                if not _is_safe_relative_symlink(rel, linkname):
                    raise BenchError(
                        f"unsafe symlink in workspace template {rel!r} -> {linkname!r}"
                    )
                info = tarfile.TarInfo(name=rel)
                info.type = tarfile.SYMTYPE
                info.linkname = linkname
                info.mode = 0o777
                info.mtime = 0
                info.uid = 0
                info.gid = 0
                info.uname = ""
                info.gname = ""
                tf.addfile(info)
            elif kind == "reg":
                data = entry.read_bytes()
                info = tarfile.TarInfo(name=rel)
                info.type = tarfile.REGTYPE
                info.size = len(data)
                info.mode = mode
                info.mtime = 0
                info.uid = 0
                info.gid = 0
                info.uname = ""
                info.gname = ""
                tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _safe_extract_workspace_tar_gz_bytes(
    raw_bytes: bytes,
    dest_dir: Path,
    *,
    max_members: int = MAX_ARCHIVE_MEMBERS,
    max_total_bytes: int = MAX_ARCHIVE_TOTAL_BYTES,
) -> Path:
    """Safely extract an in-memory workspace template preserving dirs, modes, and safe relative symlinks."""
    dest = Path(dest_dir).expanduser().resolve()
    dest.mkdir(parents=True, exist_ok=True)

    try:
        with tarfile.open(fileobj=io.BytesIO(raw_bytes), mode="r:gz") as tf:
            members = tf.getmembers()
            if len(members) > max_members:
                raise BenchError(
                    f"workspace template member count ({len(members)}) exceeds limit ({max_members})"
                )

            validated: list[tuple[tarfile.TarInfo, Path]] = []
            declared_total = 0
            for member in members:
                if member.islnk():
                    raise BenchError(
                        f"workspace template member {member.name!r} is a hardlink (rejected)"
                    )
                if member.isdev() or member.ischr() or member.isblk() or member.isfifo():
                    raise BenchError(
                        f"workspace template member {member.name!r} is a device/fifo node (rejected)"
                    )
                if not (member.isreg() or member.isdir() or member.issym()):
                    raise BenchError(
                        f"workspace template member {member.name!r} has unsupported type (rejected)"
                    )
                target = _validate_archive_member_path(member.name, dest)
                if member.issym():
                    rel_norm = target.relative_to(dest).as_posix()
                    if not _is_safe_relative_symlink(rel_norm, member.linkname):
                        raise BenchError(
                            f"workspace template symlink {member.name!r} -> {member.linkname!r} escapes workspace"
                        )
                elif member.isreg():
                    if member.size < 0 or member.size > max_total_bytes:
                        raise BenchError(
                            f"workspace template member {member.name!r} has invalid size {member.size}"
                        )
                    declared_total += member.size
                    if declared_total > max_total_bytes:
                        raise BenchError(
                            f"workspace template declared size ({declared_total}) exceeds limit ({max_total_bytes})"
                        )
                validated.append((member, target))

            bytes_written = 0
            dir_modes: list[tuple[Path, int]] = []
            symlinks: list[tuple[Path, str]] = []

            for member, target in validated:
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    os.chmod(target, (member.mode & 0o777) | 0o700)
                    dir_modes.append((target, member.mode & 0o777))
                elif member.isreg():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    extracted = tf.extractfile(member)
                    if extracted is None:
                        raise BenchError(f"failed to read workspace template member {member.name!r}")
                    with extracted, open(target, "wb") as out_fp:
                        bytes_written += _stream_copy_bounded(
                            extracted,
                            out_fp,
                            remaining_budget=max_total_bytes - bytes_written,
                            member_name=member.name,
                        )
                    os.chmod(target, member.mode & 0o777)
                elif member.issym():
                    symlinks.append((target, member.linkname))

            for target, linkname in symlinks:
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.exists() or target.is_symlink():
                    target.unlink()
                os.symlink(linkname, target)

            # Restore recorded directory modes deepest-first so read-only dirs still populate cleanly.
            for dpath, mode in sorted(dir_modes, key=lambda item: len(item[0].parts), reverse=True):
                os.chmod(dpath, mode)
    except BenchError:
        raise
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise BenchError(f"failed to extract workspace template: {exc}") from exc
    return dest


@dataclass(frozen=True)
class _Template:
    key: str
    tar_bytes: bytes
    sha256: str
    size_bytes: int


class WorkspaceTemplateCache:
    """Hydrate a task's workspace once; hold gzipped tar bytes in memory and extract per episode.

    Holds ONLY agent-visible ``world_init`` state. A verifier file, a held-out test,
    a flag digest, or a withheld solution never enters a template.
    Templates are NEVER written to the shared tmpdir, eliminating same-UID template poisoning.
    """

    def __init__(
        self,
        *,
        max_tasks: int | None = None,
        max_bytes: int | None = None,
        enabled: bool | None = None,
        isolated_agent_uid: bool = False,
    ) -> None:
        self._max_tasks = (
            _parse_int_env(ENV_CACHE_MAX_TASKS, DEFAULT_CACHE_MAX_TASKS)
            if max_tasks is None
            else max(0, int(max_tasks))
        )
        self._max_bytes = (
            _parse_int_env(ENV_CACHE_MAX_BYTES, DEFAULT_CACHE_MAX_BYTES)
            if max_bytes is None
            else max(0, int(max_bytes))
        )
        self._isolated_agent_uid = bool(isolated_agent_uid)
        self._enabled = (not _is_disabled_env()) if enabled is None else bool(enabled)
        self._lock = threading.RLock()
        self._entries: OrderedDict[str, _Template] = OrderedDict()
        self._total_bytes: int = 0
        self._closed: bool = False
        self.hits: int = 0
        self.misses: int = 0
        self.fallbacks: int = 0

    @property
    def root(self) -> Path | None:
        """Always ``None``: templates are stored strictly in memory, never on disk."""
        return None

    @property
    def isolated_agent_uid(self) -> bool:
        return self._isolated_agent_uid

    @property
    def enabled(self) -> bool:
        return (
            self._enabled
            and self._isolated_agent_uid
            and not self._closed
            and self._max_tasks > 0
            and self._max_bytes > 0
        )

    @property
    def total_bytes(self) -> int:
        with self._lock:
            return self._total_bytes

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    @staticmethod
    def key(task_id: str, world_init: Mapping[str, Any]) -> str:
        """Compute ``sha256`` over ``(task_id, canonical-json(world_init))``."""
        canonical = json.dumps(
            {"task_id": str(task_id), "world_init": dict(world_init)},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            default=str,
        ).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()

    def _evict_entry_locked(self, cache_key: str) -> None:
        entry = self._entries.pop(cache_key, None)
        if entry is None:
            return
        self._total_bytes = max(0, self._total_bytes - entry.size_bytes)

    def _evict_for_budget_locked(self, incoming_bytes: int) -> None:
        while self._entries and (
            len(self._entries) >= self._max_tasks
            or self._total_bytes + incoming_bytes > self._max_bytes
        ):
            oldest_key = next(iter(self._entries))
            self._evict_entry_locked(oldest_key)

    def materialize(
        self,
        workspace_dir: Path,
        *,
        task_id: str,
        world_init: Mapping[str, Any],
        hydrate: Callable[[Path], None],
    ) -> bool:
        """Populate ``workspace_dir``. Returns ``True`` on a warm template hit.

        Only populates or serves cached templates when ``isolated_agent_uid=True``
        (agent commands run under a distinct OS UID from the runner). Under same-UID
        local execution, bypasses cache population and hydrates cold every episode.
        On an isolated-UID miss, hydrates directly into the brand-new ``workspace_dir``,
        archives ``workspace_dir`` into in-memory gzipped tar bytes with a SHA-256
        digest, and stores it in the LRU cache if within budget (<= ``max_bytes // 4``).
        Before every extract on a hit, verifies the SHA-256 digest of the in-memory
        bytes. Any cache/archive error fails open (W-5).
        """
        if not self.enabled:
            self.misses += 1
            hydrate(workspace_dir)
            return False

        cache_key = self.key(task_id, world_init)
        cached_entry: _Template | None = None
        with self._lock:
            entry = self._entries.get(cache_key)
            if entry is not None:
                self._entries.move_to_end(cache_key)
                cached_entry = entry

        if cached_entry is not None:
            try:
                actual_sha = hashlib.sha256(cached_entry.tar_bytes).hexdigest()
                if not hmac.compare_digest(actual_sha, cached_entry.sha256):
                    raise BenchError("warm workspace template SHA-256 mismatch")
                _safe_extract_workspace_tar_gz_bytes(cached_entry.tar_bytes, workspace_dir)
                self.hits += 1
                return True
            except Exception as exc:  # noqa: BLE001 - W-5 fail open to cold hydration
                logger.warning(
                    "warm workspace template hit failed for %s (%s); falling back to cold hydration",
                    task_id,
                    exc,
                )
                with self._lock:
                    self._evict_entry_locked(cache_key)
                _clear_directory_contents(workspace_dir)
                self.fallbacks += 1
                hydrate(workspace_dir)
                return False

        self.misses += 1
        # R2-P1-1: hydrate directly into the episode's brand-new workspace_dir
        # (not yet handed to any agent), then snapshot into in-memory tar bytes.
        hydrate(workspace_dir)
        try:
            tar_bytes = _build_workspace_tar_gz_bytes(workspace_dir)
            size_bytes = len(tar_bytes)
            digest = hashlib.sha256(tar_bytes).hexdigest()

            # W-6: single templates larger than max_bytes // 4 are never cached.
            max_single = self._max_bytes // 4
            if size_bytes <= max_single:
                with self._lock:
                    if not self._closed:
                        self._evict_entry_locked(cache_key)
                        self._evict_for_budget_locked(size_bytes)
                        self._entries[cache_key] = _Template(
                            key=cache_key,
                            tar_bytes=tar_bytes,
                            sha256=digest,
                            size_bytes=size_bytes,
                        )
                        self._total_bytes += size_bytes
            return False
        except Exception as exc:  # noqa: BLE001 - W-5 fail open; workspace_dir is already hydrated
            logger.warning(
                "warm workspace template capture failed for %s (%s); keeping cold-hydrated workspace",
                task_id,
                exc,
            )
            self.fallbacks += 1
            return False

    def close(self) -> None:
        """Clear in-memory templates. Safe to call multiple times."""
        with self._lock:
            self._closed = True
            self._entries.clear()
            self._total_bytes = 0


__all__ = [
    "DEFAULT_CACHE_MAX_BYTES",
    "DEFAULT_CACHE_MAX_TASKS",
    "ENV_CACHE_DISABLE",
    "ENV_CACHE_MAX_BYTES",
    "ENV_CACHE_MAX_TASKS",
    "WorkspaceTemplateCache",
    "is_isolated_agent_uid",
]
