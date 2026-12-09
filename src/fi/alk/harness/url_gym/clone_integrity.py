"""URL-to-Gym ``clone_integrity`` pre-check for ``cua_certification.certify_surface``."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..cua_certification import CertificationCheckResult

URL_GYM_PRE_CHECK_NAMES = ("clone_integrity",)


@dataclass(frozen=True)
class CloneIntegrityContext:
    """Inputs supplied to ``check_clone_integrity``."""

    bundle_root: Path
    track: str
    world: Any = None
    executor: Any = None
    scenarios: Sequence[Any] = ()
    blueprint_root: Path | None = None
    secret_values: tuple[str, ...] = ()
    metadata: Mapping[str, Any] = ()  # type: ignore[assignment]


def check_clone_integrity(ctx: Any) -> CertificationCheckResult:
    """Verify URL-to-Gym sealed bundle integrity before the 4 standard CUA checks."""
    raise NotImplementedError("check_clone_integrity implemented in Wave 4 W4-4")


__all__ = [
    "CloneIntegrityContext",
    "URL_GYM_PRE_CHECK_NAMES",
    "check_clone_integrity",
]
