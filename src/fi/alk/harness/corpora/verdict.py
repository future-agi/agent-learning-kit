"""Corpus verifier handoff seam: ``PredictionRecord``, ``Verifier`` protocol, and ``exact_match``.

Track C never edits ``terminal_verdict.py``. It builds a :class:`PredictionRecord`, calls a
:data:`Verifier` returning a :class:`~fi.alk.harness.terminal_verdict.Decision`, and attaches a
reference-free :class:`~fi.alk.bench.world_observation.WorldObservation` payload for the rewards
owner. ``PredictionRecord.reference`` is NEVER logged or serialised.
"""

from __future__ import annotations

import json
import math
import re
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from ...bench.world_observation import WorldObservation
from ..terminal_verdict import Decision, Status

# Seven FLEURS languages written without spaces between words (plan_track_c.md §5).
CER_LANGUAGES: frozenset[str] = frozenset(
    {
        "cmn_hans_cn",
        "yue_hant_hk",
        "jpn_jp",
        "th_th",
        "lo_la",
        "my_mm",
        "km_kh",
    }
)

_WHITESPACE_RE = re.compile(r"\s+")
_LATLON_PAIR_RE = re.compile(r"(-?\d+(?:\.\d+)?)\s*[,;\s]\s*(-?\d+(?:\.\d+)?)")
DEFAULT_LATLON_PASS_KM = 25.0


def error_unit_for(language: str | None) -> Literal["cer", "wer"]:
    """Return ``'cer'`` for the seven unspaced scripts, else ``'wer'``."""
    if language and language.strip().lower() in CER_LANGUAGES:
        return "cer"
    return "wer"


def normalize_text(text: str, *, case_fold: bool = False) -> str:
    """Unicode NFC + collapse whitespace + strip (``nfc-whitespace.v1``)."""
    out = _WHITESPACE_RE.sub(" ", unicodedata.normalize("NFC", text)).strip()
    return out.casefold() if case_fold else out


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in kilometres between two WGS-84 coordinates."""
    r = 6371.0088
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = (
        math.sin(dphi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2.0) ** 2
    )
    return 2.0 * r * math.asin(min(1.0, math.sqrt(max(0.0, a))))


def _parse_latlon(value: Any) -> tuple[float, float] | None:
    if isinstance(value, Mapping):
        lat = value.get("lat", value.get("latitude"))
        lon = value.get("lon", value.get("lng", value.get("longitude")))
        if isinstance(lat, (int, float)) and isinstance(lon, (int, float)):
            lat_f, lon_f = float(lat), float(lon)
            if -90.0 <= lat_f <= 90.0 and -180.0 <= lon_f <= 180.0:
                return lat_f, lon_f
        return None
    if isinstance(value, (list, tuple)) and len(value) == 2:
        try:
            lat_f, lon_f = float(value[0]), float(value[1])
        except (TypeError, ValueError):
            return None
        if -90.0 <= lat_f <= 90.0 and -180.0 <= lon_f <= 180.0:
            return lat_f, lon_f
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.startswith(("{", "[")):
            try:
                return _parse_latlon(json.loads(text))
            except ValueError:
                pass
        match = _LATLON_PAIR_RE.search(text)
        if match:
            lat_f, lon_f = float(match.group(1)), float(match.group(2))
            if -90.0 <= lat_f <= 90.0 and -180.0 <= lon_f <= 180.0:
                return lat_f, lon_f
    return None


@dataclass(frozen=True)
class PredictionRecord:
    """Grader input for one corpus episode.

    ``reference`` is ``repr=False`` and MUST NEVER be serialised into public output, logs,
    or ``world_state``.
    """

    task: str
    family: str
    language: str | None
    script: str | None
    answer: str
    kind: Literal["text", "choice", "label", "boxes", "latlon"]
    reference: Any = field(repr=False)
    error_unit: Literal["cer", "wer"] | None = None
    normalization: str = "nfc-whitespace.v1"
    image_size: tuple[int, int] | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def to_public_episode_dict(self) -> dict[str, Any]:
        """Serialisable episode payload for ``world_state.episode`` — NEVER includes ``reference``."""
        payload: dict[str, Any] = {
            "task": self.task,
            "family": self.family,
            "language": self.language,
            "script": self.script,
            "answer": self.answer,
            "kind": self.kind,
            "error_unit": self.error_unit,
            "normalization": self.normalization,
        }
        if self.image_size is not None:
            payload["image_size"] = [int(self.image_size[0]), int(self.image_size[1])]
        return payload

    def to_world_observation(self, *, grader_kind: str = "corpus_verifier") -> WorldObservation:
        """Build the Rewards-handoff ``WorldObservation`` envelope (reference strictly excluded)."""
        return WorldObservation(
            world_runtime="corpus_world",
            grader_kind=grader_kind,
            episode=self.to_public_episode_dict(),
        )


Verifier = Callable[[PredictionRecord], Decision]


def exact_match(record: PredictionRecord) -> Decision:
    """Default corpus verifier: NFC + whitespace normalisation, case-folding for choice/label.

    ``latlon`` passes within 25 km (placeholder until the verifier owner ships graded verifiers).
    """
    if record.kind == "latlon":
        pred_ll = _parse_latlon(record.answer)
        ref_ll = _parse_latlon(record.reference)
        if ref_ll is None:
            return Decision(
                status=Status.ERRORED,
                failure_code="verifier_failed",
                failure_detail="the corpus verifier failed",
            )
        if pred_ll is None:
            return Decision(status=Status.FAILED)
        dist_km = haversine_km(pred_ll[0], pred_ll[1], ref_ll[0], ref_ll[1])
        return Decision(
            status=Status.PASSED if dist_km <= DEFAULT_LATLON_PASS_KM else Status.FAILED
        )

    if record.kind == "boxes":
        if record.reference is None:
            return Decision(
                status=Status.ERRORED,
                failure_code="verifier_failed",
                failure_detail="the corpus verifier failed",
            )
        try:
            ref_obj = (
                json.loads(record.reference)
                if isinstance(record.reference, str)
                else record.reference
            )
        except (ValueError, TypeError):
            return Decision(
                status=Status.ERRORED,
                failure_code="verifier_failed",
                failure_detail="the corpus verifier failed",
            )
        if not isinstance(ref_obj, (list, dict)):
            return Decision(
                status=Status.ERRORED,
                failure_code="verifier_failed",
                failure_detail="the corpus verifier failed",
            )
        try:
            pred_obj = json.loads(record.answer)
        except (ValueError, TypeError):
            return Decision(status=Status.FAILED)
        return Decision(status=Status.PASSED if pred_obj == ref_obj else Status.FAILED)

    if record.reference is None:
        return Decision(
            status=Status.ERRORED,
            failure_code="verifier_failed",
            failure_detail="the corpus verifier failed",
        )
    fold = record.kind in ("choice", "label")
    pred_norm = normalize_text(str(record.answer or ""), case_fold=fold)
    ref_norm = normalize_text(str(record.reference), case_fold=fold)
    return Decision(status=Status.PASSED if pred_norm == ref_norm else Status.FAILED)


exact_match.verifier_id = "exact_match.v1"  # type: ignore[attr-defined]


def verifier_id_of(verifier: Verifier) -> str:
    return str(getattr(verifier, "verifier_id", None) or getattr(verifier, "__name__", "custom"))


__all__ = [
    "CER_LANGUAGES",
    "DEFAULT_LATLON_PASS_KM",
    "PredictionRecord",
    "Verifier",
    "error_unit_for",
    "exact_match",
    "haversine_km",
    "normalize_text",
    "verifier_id_of",
]
