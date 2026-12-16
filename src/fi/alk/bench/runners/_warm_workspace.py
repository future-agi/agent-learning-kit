"""Hydration-template cache for warm per-task workspace resets (W-1..W-7).

Eliminates repeated ``git init`` / ``git commit`` / ``sqlite3`` setup across
GRPO rollout groups of the same task while preserving strict episode isolation:

- W-1: Every episode still receives a fresh ``mkdtemp(0o700)`` directory; only
  the initial workspace contents are extracted from the cached template.
- W-2: Templates hold ONLY agent-visible ``world_init`` state (never verifier
  files, flags, or withheld solutions).
- W-3: Cache root is outside every workspace (``0o700``), templates are ``0o600``,
  and prefix ``alk_bench_wstmpl_`` is blocked by ``_VERIFIER_PATH_GUARD_PATTERNS``.
- W-4: Extraction always uses ``safe_extract_tar_gz``.
- W-5: Fail-open to cold hydration on any cache error.
- W-6: LRU bounded by ``max_tasks`` and ``max_bytes``; single templates exceeding
  ``max_bytes // 4`` are never cached.
- W-7: No concurrency or pool semantics change; ``RLock`` guards only the LRU map.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import stat
import tempfile
import threading
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..tau_world_sealing import _write_reproducible_tar_gz
from ..upstream_tau import safe_extract_tar_gz

logger = logging.getLogger(__name__)

ENV_CACHE_MAX_TASKS = "ALK_BENCH_WS_CACHE_MAX_TASKS"
ENV_CACHE_MAX_BYTES = "ALK_BENCH_WS_CACHE_MAX_BYTES"
ENV_CACHE_DISABLE = "ALK_BENCH_WS_CACHE_DISABLE"

DEFAULT_CACHE_MAX_TASKS = 32
DEFAULT_CACHE_MAX_BYTES = 512 * 1024 * 1024  # 512 MiB
TEMPLATE_DIR_PREFIX = "alk_bench_wstmpl_"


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
    if not path.exists():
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


def _collect_regular_files(root: Path) -> dict[str, bytes]:
    """Read all regular non-symlink files under ``root`` for reproducible tar capture."""
    files: dict[str, bytes] = {}
    root_resolved = root.resolve()
    for entry in sorted(root.rglob("*")):
        if entry.is_symlink() or not entry.is_file():
            continue
        rel = entry.resolve().relative_to(root_resolved).as_posix()
        files[rel] = entry.read_bytes()
    return files


@dataclass(frozen=True)
class _Template:
    key: str
    path: Path
    size_bytes: int


class WorkspaceTemplateCache:
    """Hydrate a task's workspace once; extract it per episode.

    Holds ONLY agent-visible ``world_init`` state. A verifier file, a held-out test,
    a flag digest, or a withheld solution never enters a template.
    """

    def __init__(
        self,
        *,
        max_tasks: int | None = None,
        max_bytes: int | None = None,
        enabled: bool | None = None,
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
        self._enabled = (not _is_disabled_env()) if enabled is None else bool(enabled)
        self._root: Path | None = None
        if self._enabled and self._max_tasks > 0 and self._max_bytes > 0:
            root = Path(tempfile.mkdtemp(prefix=TEMPLATE_DIR_PREFIX))
            os.chmod(root, 0o700)
            self._root = root
        self._lock = threading.RLock()
        self._entries: OrderedDict[str, _Template] = OrderedDict()
        self._total_bytes: int = 0
        self._closed: bool = False
        self.hits: int = 0
        self.misses: int = 0
        self.fallbacks: int = 0

    @property
    def root(self) -> Path | None:
        return self._root

    @property
    def enabled(self) -> bool:
        return (
            self._enabled
            and not self._closed
            and self._root is not None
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
        try:
            entry.path.unlink(missing_ok=True)
        except OSError:
            pass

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

        On a miss, hydrates a private scratch directory, archives it with
        ``_write_reproducible_tar_gz``, stores it if within budget (<= ``max_bytes // 4``),
        and extracts into ``workspace_dir`` via ``safe_extract_tar_gz``.
        Any cache error fails open to calling ``hydrate(workspace_dir)`` directly (W-5).
        """
        if not self.enabled:
            self.misses += 1
            hydrate(workspace_dir)
            return False

        cache_key = self.key(task_id, world_init)
        cached_path: Path | None = None
        with self._lock:
            entry = self._entries.get(cache_key)
            if entry is not None:
                self._entries.move_to_end(cache_key)
                cached_path = entry.path

        if cached_path is not None:
            try:
                safe_extract_tar_gz(cached_path, workspace_dir)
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
        assert self._root is not None
        scratch_dir: Path | None = None
        tmp_tar: Path | None = None
        try:
            scratch_dir = Path(tempfile.mkdtemp(prefix="stage_", dir=str(self._root)))
            os.chmod(scratch_dir, 0o700)
            hydrate(scratch_dir)
            files = _collect_regular_files(scratch_dir)
            tmp_tar = self._root / f".tmp_{cache_key}_{os.getpid()}_{threading.get_ident()}.tar.gz"
            _write_reproducible_tar_gz(tmp_tar, files)
            os.chmod(tmp_tar, 0o600)
            size_bytes = tmp_tar.stat().st_size

            # W-6: single templates larger than max_bytes // 4 are never cached.
            max_single = self._max_bytes // 4
            if size_bytes <= max_single:
                final_tar = self._root / f"{cache_key}.tar.gz"
                with self._lock:
                    if not self._closed:
                        self._evict_entry_locked(cache_key)
                        self._evict_for_budget_locked(size_bytes)
                        os.replace(tmp_tar, final_tar)
                        os.chmod(final_tar, 0o600)
                        tmp_tar = None
                        self._entries[cache_key] = _Template(
                            key=cache_key, path=final_tar, size_bytes=size_bytes
                        )
                        self._total_bytes += size_bytes
                safe_extract_tar_gz(final_tar, workspace_dir)
            else:
                safe_extract_tar_gz(tmp_tar, workspace_dir)
            return False
        except Exception as exc:  # noqa: BLE001 - W-5 fail open to cold hydration
            logger.warning(
                "warm workspace template build failed for %s (%s); falling back to cold hydration",
                task_id,
                exc,
            )
            _clear_directory_contents(workspace_dir)
            self.fallbacks += 1
            hydrate(workspace_dir)
            return False
        finally:
            if tmp_tar is not None:
                try:
                    tmp_tar.unlink(missing_ok=True)
                except OSError:
                    pass
            if scratch_dir is not None:
                _force_rmtree_local(scratch_dir)

    def close(self) -> None:
        """Delete the template cache root. Safe to call multiple times."""
        with self._lock:
            self._closed = True
            self._entries.clear()
            self._total_bytes = 0
            root = self._root
            self._root = None
        if root is not None:
            _force_rmtree_local(root)


__all__ = [
    "DEFAULT_CACHE_MAX_BYTES",
    "DEFAULT_CACHE_MAX_TASKS",
    "ENV_CACHE_DISABLE",
    "ENV_CACHE_MAX_BYTES",
    "ENV_CACHE_MAX_TASKS",
    "TEMPLATE_DIR_PREFIX",
    "WorkspaceTemplateCache",
]
