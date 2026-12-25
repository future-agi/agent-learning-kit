"""Structured verifier evidence handoff envelope for the Rewards & Verifiers seam.

Pure data module: zero I/O, zero runtime imports outside stdlib + ``._errors``.
Every track's domain-specific episode evidence rides inside ``world_state`` on
``futureagi.benchmark-verdict.v1`` so the rewards core can compute graded or
domain-specific rewards without colliding with runner execution paths.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from ._errors import BenchError

WORLD_OBSERVATION_SCHEMA = "futureagi.world-observation.v1"
# Bounded well inside Platform's 8 MiB relay cap and RlSession.moves' 200 KiB budget.
MAX_WORLD_STATE_BYTES = 64 * 1024


@dataclass(frozen=True)
class WorldObservation:
    """Structured verifier evidence handed to the rewards core. Advisory, never authoritative.

    The reward a trainer reads stays ``verdict["reward"]``, decided by the binary
    fallback or the rewards owner's scorer. This envelope carries the scrubbed
    episode evidence a richer reward can be computed from.
    """

    world_runtime: str
    grader_kind: str
    raw_verifier: Mapping[str, Any] = field(default_factory=dict)
    episode: Mapping[str, Any] = field(default_factory=dict)
    oracle_result: Mapping[str, Any] | None = None
    components: Mapping[str, float] = field(default_factory=dict)
    notes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not str(self.world_runtime or "").strip():
            raise BenchError("WorldObservation requires a non-empty world_runtime")
        if not str(self.grader_kind or "").strip():
            raise BenchError("WorldObservation requires a non-empty grader_kind")

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": WORLD_OBSERVATION_SCHEMA,
            "world_runtime": str(self.world_runtime),
            "grader_kind": str(self.grader_kind),
            "raw_verifier": dict(self.raw_verifier),
            "episode": dict(self.episode),
            "components": {str(k): float(v) for k, v in self.components.items()},
            "notes": [str(n) for n in self.notes],
        }
        if self.oracle_result is not None:
            payload["oracle_result"] = dict(self.oracle_result)
        return payload


def bound_world_state(
    payload: Mapping[str, Any], *, max_bytes: int = MAX_WORLD_STATE_BYTES
) -> dict[str, Any]:
    """Ensure a serialised ``world_state`` dict fits within ``max_bytes`` UTF-8 JSON.

    Oversized payloads are replaced with a compact truncation sentinel preserving
    ``schema_version`` and the measured byte count so neither Platform's relay
    nor ``RlSession.moves`` silently truncates mid-payload.
    """
    data = dict(payload)
    encoded = json.dumps(data, separators=(",", ":"), default=str).encode("utf-8")
    if len(encoded) <= max_bytes:
        return data
    return {
        "schema_version": str(data.get("schema_version") or WORLD_OBSERVATION_SCHEMA),
        "truncated": True,
        "bytes": len(encoded),
    }


__all__ = [
    "MAX_WORLD_STATE_BYTES",
    "WORLD_OBSERVATION_SCHEMA",
    "WorldObservation",
    "bound_world_state",
]
