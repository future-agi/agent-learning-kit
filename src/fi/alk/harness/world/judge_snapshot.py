"""Immutable read-only world snapshot seam for off-slot scenario judging.

Allows `HostedScheduler` to release a leased world back to `WorldPool` before async LLM
judging while keeping `inspect_world` and `query_world` 100% PostgreSQL-faithful:
- `ObservationWorld` passes through directly (no database; immutable `capabilities` only).
- Database-backed `HostedWorld` instances on a job-shared `template_database` Postgres
  engine fork a real read-only scratch database on the same Postgres server and drop it
  when judging finishes.
- Any world that cannot be snapshotted cleanly (browser/desktop surface worlds, per-world
  `datadir_copy` engines, or clone errors) returns `None` so the scheduler safely keeps the
  world slot held until judging completes.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .handle import HostedWorld
from .observation import ObservationWorld
from .stores.postgres import PostgresStore

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class JudgeWorldSnapshot:
    """Owned read-only world view for off-slot judging plus its explicit cleanup callback."""

    world: Any
    cleanup: Callable[[], None] | None = None


def capture_judge_world_snapshot(
    world: Any,
    check_handle: Any,
    *,
    allow_postgres_clone: bool = False,
) -> JudgeWorldSnapshot | None:
    """Return an isolated read-only world handle for off-slot judging, or `None` to hold the slot."""
    if isinstance(check_handle, ObservationWorld):
        return JudgeWorldSnapshot(world=check_handle, cleanup=None)

    if (
        allow_postgres_clone
        and isinstance(world, HostedWorld)
        and isinstance(getattr(world, "_store", None), PostgresStore)
    ):
        store: PostgresStore = world._store
        try:
            cloned_store, drop_snapshot = store.clone_readonly_snapshot()
        except Exception as exc:  # noqa: BLE001 - safe fallback to holding the world slot
            logger.warning(
                "postgres judge snapshot clone unavailable (%s: %s); keeping world slot held",
                type(exc).__name__,
                exc,
            )
            return None
        try:
            cloned_world = HostedWorld(
                cloned_store,
                world.world_index,
                world.rng,
                dict(world._baseline_row_counts),
                _validate_baseline=False,
                isolated=bool(getattr(world, "isolated", False)),
            )
            return JudgeWorldSnapshot(
                world=cloned_world.read_only(),
                cleanup=drop_snapshot,
            )
        except Exception as exc:  # noqa: BLE001 - never leak a freshly cloned DB
            try:
                drop_snapshot()
            except Exception:  # noqa: BLE001
                pass
            logger.warning(
                "failed wrapping cloned postgres world for judging (%s: %s); keeping world slot held",
                type(exc).__name__,
                exc,
            )
            return None

    custom_snapshot = getattr(world, "snapshot_for_judge", None)
    if callable(custom_snapshot):
        try:
            captured = custom_snapshot()
        except Exception as exc:  # noqa: BLE001 - safe fallback to holding the world slot
            logger.debug(
                "world.snapshot_for_judge failed (%s: %s); keeping world slot held",
                type(exc).__name__,
                exc,
            )
            return None
        if isinstance(captured, JudgeWorldSnapshot):
            return captured
        if isinstance(captured, tuple) and len(captured) == 2:
            return JudgeWorldSnapshot(world=captured[0], cleanup=captured[1])
        if captured is not None:
            return JudgeWorldSnapshot(world=captured, cleanup=None)

    return None
