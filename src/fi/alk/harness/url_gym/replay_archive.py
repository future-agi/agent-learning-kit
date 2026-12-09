"""Immutable offline replay archive writer and read-only reader.

Wave 3 contract stub — implemented by Worker W3-4.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

REPLAY_ARCHIVE_SCHEMA = "alk.replay-archive.v1"
REPLAY_MAX_BYTES = 768 * 1024 * 1024


def validate_replay_aliases(
    aliases: Mapping[str, str],
    canonical_host: str,
    *,
    manifest_origins: set[str] | frozenset[str] | None = None,
) -> dict[str, str]:
    """Validate ``site_host_aliases`` for a replay archive (implemented by W3-4)."""
    raise NotImplementedError


class ArchiveWriter:
    """Deterministic builder for ``replay/{manifest.json,index.sqlite,blobs.pack}``."""

    def __init__(self, root: Path) -> None:
        raise NotImplementedError


class ReplayArchive:
    """Read-only mmap-backed replay archive reader implementing ``ReplayStore``."""

    @classmethod
    def open(cls, root: Path) -> "ReplayArchive":
        raise NotImplementedError
