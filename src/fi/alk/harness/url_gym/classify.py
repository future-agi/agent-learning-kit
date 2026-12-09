"""Track classifier for Lane 2 (URL-to-Gym): Replay vs Hybrid vs Full-Stack Clone."""

from __future__ import annotations

from dataclasses import dataclass

from .blueprint import SiteBlueprint, UrlGymMode, UrlGymTrack


@dataclass(frozen=True)
class TrackDecision:
    """Output of ``classify_track``."""

    track: UrlGymTrack
    reasons: tuple[str, ...] = ()
    mutation_endpoints: tuple[str, ...] = ()
    overlay_reads: tuple[str, ...] = ()
    api_miss_rate: float = 0.0
    csp_violations: int = 0


def classify_track(
    bp: SiteBlueprint,
    requested: UrlGymMode | str = UrlGymMode.AUTO,
) -> TrackDecision:
    """Classify a captured ``SiteBlueprint`` into ``replay``, ``hybrid``, or ``clone``."""
    raise NotImplementedError("classify_track implemented in Wave 4 W4-2")


__all__ = ["TrackDecision", "UrlGymMode", "UrlGymTrack", "classify_track"]
