# Portions adapted from FineEnvs 03-geoguesser (BSD-3-Clause); see ALK/NOTICE.
"""Stateful Street Geolocation (GeoGuesser) episode session, 11 tools, single cost ledger & scoring.

Key design guarantees:
* **Single cost ledger:** All 11 published tools route exclusively through
  :meth:`GeoSession.apply`, fixing the upstream bug where ``list_pins``, ``clear_pins``, and MCP
  ``measure`` bypassed the counter.
* **Binding R-8 training defaults:** ``reward_shape = "mixture"`` and ``cost_mode = "multiply"``
  (upstream's ``subtract`` collapsed 77/200 measured episodes to exactly 0.0, destroying the GRPO
  group baseline). Both ``geoguessr`` and ``subtract`` remain supported for reporting/ablation.
* **No ground-truth or contributor leak:** ``hide_task_identity = True`` strips task identity and
  contributor attribution from every non-terminal observation (upstream measured contributor name
  alone reveals the country on 74% of training tasks), and active-episode minimaps always render
  with ``reveal_truth = False``.
* **Mandatory CC BY-SA 4.0 compliance:** Terminal observations and ``geo_replay`` ALWAYS include
  the Mapillary CC BY-SA 4.0 attribution object and rendered credit line.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from ...media import Media
from ..episode_driver import PublicTool
from ..terminal_verdict import Decision, Status, scored_decision
from .geo_map import MAP_HEIGHT, MAP_WIDTH, render_map_png
from .geo_places import (
    GEODATA_VERSION,
    describe_pin,
    haversine_km,
    locate,
    resolve_truth_place,
    reverse_geocode as _reverse_geocode_text,
)
from .manifest import RenderPolicy
from .render import render_panorama_view
from .verdict import PredictionRecord, verifier_id_of

STREET_GEOLOCATION_VERIFIER_ID = "street_geolocation_haversine.v1"

# --- Scoring & action-cost constants (exact upstream values) ---------------------------------

DECAY_KM = 1492.7
LONG_DECAY_KM = 5000.0
MIXTURE_SHORT_WEIGHT = 0.5

RewardShape = Literal["geoguessr", "mixture"]
REWARD_SHAPES: tuple[RewardShape, ...] = ("geoguessr", "mixture")
DEFAULT_REWARD_SHAPE: RewardShape = "mixture"  # Binding default per R-8.

CostMode = Literal["subtract", "multiply"]
COST_MODES: tuple[CostMode, ...] = ("subtract", "multiply")
DEFAULT_COST_MODE: CostMode = "multiply"  # Binding default per R-8.

COST_LOOK = 0.01
COST_MAP = 0.01
COST_PIN = 0.02
COST_MOVE = 0.05
MAX_COST_FRACTION = 0.5

WEIGHT_COUNTRY = 0.15
WEIGHT_REGION = 0.10

DEFAULT_MAX_STEPS = 24
DEFAULT_MAX_FREE_CALLS = 24
DEFAULT_PASS_DISTANCE_KM = 25.0

_LATLON_PAIR_RE = re.compile(r"(-?\d+(?:\.\d+)?)\s*[,;\s]\s*(-?\d+(?:\.\d+)?)")

# Canonical dispatch & charging policy for all 11 tools (single source of truth).
TOOL_LEDGER_POLICY: Mapping[str, str] = {
    "look": "n_looks",
    "pan": "n_looks",
    "zoom": "n_looks",
    "move": "n_moves",
    "place_pin": "n_pins",
    "view_map": "n_maps",
    "list_pins": "free",
    "clear_pins": "free",
    "measure": "free_then_map",
    "reverse_geocode": "free",
    "submit_guess": "terminal",
}


# --- Continuous reward & action cost ---------------------------------------------------------


def distance_score(distance_km: float, *, shape: RewardShape = DEFAULT_REWARD_SHAPE) -> float:
    """Map great-circle error (km) to ``[0.0, 1.0]``.

    * ``"geoguessr"``: ``exp(-km / 1492.7)``
    * ``"mixture"`` (binding default per R-8): ``0.5 * exp(-km / 1492.7) + 0.5 * exp(-km / 5000.0)``
    """
    km = float(distance_km)
    if km < 0.0 or math.isnan(km):
        raise ValueError(f"distance_km must be finite and non-negative, got {distance_km!r}")
    if shape not in REWARD_SHAPES:
        raise ValueError(f"shape must be one of {REWARD_SHAPES}, got {shape!r}")
    short = math.exp(-km / DECAY_KM)
    if shape == "geoguessr":
        return short
    long_term = math.exp(-km / LONG_DECAY_KM)
    return MIXTURE_SHORT_WEIGHT * short + (1.0 - MIXTURE_SHORT_WEIGHT) * long_term


def action_cost(
    *,
    n_looks: int = 0,
    n_maps: int = 0,
    n_pins: int = 0,
    n_moves: int = 0,
) -> float:
    """Accumulated information-gathering cost for an episode."""
    return (
        COST_LOOK * max(0, int(n_looks))
        + COST_MAP * max(0, int(n_maps))
        + COST_PIN * max(0, int(n_pins))
        + COST_MOVE * max(0, int(n_moves))
    )


def compute_reward(
    distance_km: float | None,
    *,
    cost: float = 0.0,
    country_hit: bool = False,
    region_hit: bool = False,
    hierarchical: bool = True,
    shape: RewardShape = DEFAULT_REWARD_SHAPE,
    cost_mode: CostMode = DEFAULT_COST_MODE,
) -> float:
    """Combine distance curve, optional country/region credit, and applied action cost.

    * ``cost_mode = "multiply"`` (binding default per R-8):
      ``reward = score * (1.0 - clamp(cost, 0.0, 0.5))``
    * ``cost_mode = "subtract"``:
      ``reward = max(0.0, score - cost)``
    """
    if cost_mode not in COST_MODES:
        raise ValueError(f"cost_mode must be one of {COST_MODES}, got {cost_mode!r}")
    if shape not in REWARD_SHAPES:
        raise ValueError(f"shape must be one of {REWARD_SHAPES}, got {shape!r}")
    if distance_km is None:
        return 0.0
    score = distance_score(distance_km, shape=shape)
    if hierarchical:
        score += WEIGHT_COUNTRY * float(bool(country_hit)) + WEIGHT_REGION * float(bool(region_hit))
    score = min(1.0, score)
    clamped_cost = max(0.0, float(cost))
    if cost_mode == "multiply":
        return score * (1.0 - min(clamped_cost, MAX_COST_FRACTION))
    return max(0.0, score - clamped_cost)


def verdict_label(distance_km: float) -> str:
    """Human-readable accuracy bucket matching upstream ``scoring.verdict``."""
    if distance_km < 0.025:
        return "Perfect"
    if distance_km < 25.0:
        return "Pinpoint"
    if distance_km < 200.0:
        return "Close"
    if distance_km < 1500.0:
        return "Right region"
    return "Wrong continent"


def normalize_attribution(attribution: Mapping[str, Any] | str | None) -> dict[str, str]:
    """Canonical Mapillary CC BY-SA 4.0 attribution object."""
    if isinstance(attribution, Mapping):
        username = str(
            attribution.get("creator_username")
            or attribution.get("contributor")
            or ""
        ).strip()
        creator_id = str(attribution.get("creator_id") or "").strip()
        licence = str(attribution.get("licence") or attribution.get("license") or "CC-BY-SA-4.0").strip()
        source = str(attribution.get("source") or "Mapillary").strip()
        return {
            "creator_username": username,
            "creator_id": creator_id,
            "licence": licence or "CC-BY-SA-4.0",
            "source": source or "Mapillary",
        }
    username = str(attribution or "").strip()
    return {
        "creator_username": username,
        "creator_id": "",
        "licence": "CC-BY-SA-4.0",
        "source": "Mapillary",
    }


def format_cc_by_sa_credit(attribution: Mapping[str, Any] | str | None) -> str:
    """Render the mandatory Mapillary CC BY-SA 4.0 credit line for terminal views & replays."""
    norm = normalize_attribution(attribution)
    who = norm["creator_username"] or "Mapillary contributors"
    source = norm["source"] or "Mapillary"
    return (
        f"Imagery by {who} via {source}, licensed under CC BY-SA 4.0 "
        "(https://creativecommons.org/licenses/by-sa/4.0/)."
    )


def _parse_latlon(value: Any) -> tuple[float, float] | None:
    if isinstance(value, Mapping):
        lat = value.get("lat", value.get("latitude"))
        lon = value.get("lon", value.get("lng", value.get("longitude")))
        if isinstance(lat, (int, float)) and isinstance(lon, (int, float)):
            lat_f, lon_f = float(lat), float(lon)
            if (
                math.isfinite(lat_f)
                and math.isfinite(lon_f)
                and -90.0 <= lat_f <= 90.0
                and -180.0 <= lon_f <= 180.0
            ):
                return lat_f, lon_f
        return None
    if isinstance(value, (list, tuple)) and len(value) == 2:
        try:
            lat_f, lon_f = float(value[0]), float(value[1])
        except (TypeError, ValueError):
            return None
        if (
            math.isfinite(lat_f)
            and math.isfinite(lon_f)
            and -90.0 <= lat_f <= 90.0
            and -180.0 <= lon_f <= 180.0
        ):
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


# --- Cost ledger & task/frame structures -----------------------------------------------------


@dataclass
class CostLedger:
    """Single episode ledger recording every tool call and its exact cost charge."""

    max_steps: int = DEFAULT_MAX_STEPS
    max_free_calls: int = DEFAULT_MAX_FREE_CALLS
    n_looks: int = 0
    n_maps: int = 0
    n_pins: int = 0
    n_moves: int = 0
    n_free_measure_calls: int = 0
    tool_counts: dict[str, int] = field(default_factory=dict)
    events: list[dict[str, Any]] = field(default_factory=list)

    @property
    def charged_steps(self) -> int:
        return self.n_looks + self.n_maps + self.n_pins + self.n_moves

    @property
    def steps_remaining(self) -> int:
        return max(0, self.max_steps - self.charged_steps)

    @property
    def total_cost(self) -> float:
        return action_cost(
            n_looks=self.n_looks,
            n_maps=self.n_maps,
            n_pins=self.n_pins,
            n_moves=self.n_moves,
        )

    @property
    def total_calls(self) -> int:
        return len(self.events)

    def record(self, tool: str, charge: str) -> None:
        self.tool_counts[tool] = self.tool_counts.get(tool, 0) + 1
        self.events.append(
            {
                "seq": len(self.events) + 1,
                "tool": tool,
                "charge": charge,
                "cost_after": round(self.total_cost, 6),
            }
        )

    def to_dict(
        self,
        *,
        cost_mode: CostMode = DEFAULT_COST_MODE,
        reward_shape: RewardShape = DEFAULT_REWARD_SHAPE,
    ) -> dict[str, Any]:
        return {
            "n_looks": self.n_looks,
            "n_maps": self.n_maps,
            "n_pins": self.n_pins,
            "n_moves": self.n_moves,
            "n_free_measure_calls": self.n_free_measure_calls,
            "max_steps": self.max_steps,
            "max_free_calls": self.max_free_calls,
            "charged_steps": self.charged_steps,
            "steps_remaining": self.steps_remaining,
            "total_calls": self.total_calls,
            "total_cost": round(self.total_cost, 6),
            "cost_mode": cost_mode,
            "reward_shape": reward_shape,
            "tool_counts": dict(sorted(self.tool_counts.items())),
            "events": [dict(ev) for ev in self.events],
        }


@dataclass(frozen=True)
class GeoFrame:
    """One equirectangular street-level panorama frame in a sequence."""

    image_id: str
    lat: float
    lon: float
    compass_angle: float = 0.0
    captured_at: str = ""
    raw_image: bytes | None = field(default=None, repr=False)


@dataclass(frozen=True)
class GeoTaskSpec:
    """Complete specification for one Street Geolocation episode.

    ``true_lat`` and ``true_lon`` may be ``None`` during served episodes where ``open_episode``
    must not read the ``answers`` table and grading is deferred to ``CorpusReleases.grade()``.
    """

    task_id: str
    sequence_id: str
    frames: tuple[GeoFrame, ...]
    true_lat: float | None = None
    true_lon: float | None = None
    start_frame: int = 0
    country: str | None = None
    attribution: Mapping[str, Any] = field(default_factory=dict)
    initial_heading_deg: float = 0.0
    split: str = "train"


@dataclass(frozen=True)
class GeoScoreResult:
    """Structured terminal scoring result + Platform replay payload."""

    decision: Decision
    distance_km: float
    base_score: float
    cost: float
    reward: float
    country_hit: bool
    region_hit: bool
    truth_country: str | None
    guess_country: str | None
    verdict: str
    credit_line: str
    reveal_map_png: bytes | None
    geo_replay: dict[str, Any]


@dataclass(frozen=True)
class GeoStepResult:
    """Result of one ``GeoSession.apply(...)`` or opening observation."""

    tool: str
    ok: bool
    done: bool
    feedback: str
    error: str | None = None
    media: Media | None = None
    image_kind: Literal["view", "map", "none"] = "none"
    metadata: dict[str, Any] = field(default_factory=dict)
    decision: Decision | None = None
    score: float | None = None
    reward: float | None = None
    distance_km: float | None = None
    geo_replay: dict[str, Any] | None = None


# --- Standalone scoring & verifier -----------------------------------------------------------


def _reveal_focus_and_span(
    guess_lat: float, guess_lon: float, true_lat: float, true_lon: float
) -> tuple[tuple[float, float], float]:
    separation = max(abs(guess_lat - true_lat), abs(guess_lon - true_lon))
    if separation > 25.0:
        return (true_lat, true_lon), 12.0
    focus = ((guess_lat + true_lat) / 2.0, (guess_lon + true_lon) / 2.0)
    span = max(0.05, separation * 0.75 + 0.4)
    return focus, span


def score_geoguessr(
    guess_lat: float,
    guess_lon: float,
    true_lat: float,
    true_lon: float,
    *,
    task_country: str | None = None,
    n_looks: int = 0,
    n_maps: int = 0,
    n_pins: int = 0,
    n_moves: int = 0,
    cost_ledger: CostLedger | Mapping[str, Any] | None = None,
    reward_shape: RewardShape = DEFAULT_REWARD_SHAPE,
    cost_mode: CostMode = DEFAULT_COST_MODE,
    hierarchical: bool = True,
    attribution: Mapping[str, Any] | str | None = None,
    pins: Sequence[Mapping[str, Any]] = (),
    confidence: float | None = None,
    reasoning: str | None = None,
    guess_country_hint: str | None = None,
    render_reveal_map: bool = True,
    pass_distance_km: float = DEFAULT_PASS_DISTANCE_KM,
) -> GeoScoreResult:
    """Compute continuous GeoGuesser reward, ``Decision``, reveal minimap, and ``geo_replay``."""
    if isinstance(cost_ledger, CostLedger):
        looks, maps, pins_n, moves = (
            cost_ledger.n_looks,
            cost_ledger.n_maps,
            cost_ledger.n_pins,
            cost_ledger.n_moves,
        )
        ledger_dict = cost_ledger.to_dict(cost_mode=cost_mode, reward_shape=reward_shape)
    elif isinstance(cost_ledger, Mapping):
        looks = int(cost_ledger.get("n_looks", n_looks))
        maps = int(cost_ledger.get("n_maps", n_maps))
        pins_n = int(cost_ledger.get("n_pins", n_pins))
        moves = int(cost_ledger.get("n_moves", n_moves))
        ledger_dict = {
            **dict(cost_ledger),
            "n_looks": looks,
            "n_maps": maps,
            "n_pins": pins_n,
            "n_moves": moves,
            "total_cost": round(
                action_cost(n_looks=looks, n_maps=maps, n_pins=pins_n, n_moves=moves), 6
            ),
            "cost_mode": cost_mode,
            "reward_shape": reward_shape,
        }
    else:
        looks, maps, pins_n, moves = int(n_looks), int(n_maps), int(n_pins), int(n_moves)
        ledger_dict = {
            "n_looks": looks,
            "n_maps": maps,
            "n_pins": pins_n,
            "n_moves": moves,
            "total_cost": round(
                action_cost(n_looks=looks, n_maps=maps, n_pins=pins_n, n_moves=moves), 6
            ),
            "cost_mode": cost_mode,
            "reward_shape": reward_shape,
        }

    dist_km = haversine_km(guess_lat, guess_lon, true_lat, true_lon)
    truth_place = resolve_truth_place(true_lat, true_lon, task_country=task_country)
    guess_place = locate(guess_lat, guess_lon)

    truth_country = truth_place.country
    guess_country = guess_place.country
    country_hit = bool(truth_country and guess_country and truth_country == guess_country)
    region_hit = bool(
        truth_place.subregion
        and guess_place.subregion
        and truth_place.subregion == guess_place.subregion
    )

    cost = action_cost(n_looks=looks, n_maps=maps, n_pins=pins_n, n_moves=moves)
    base_score = compute_reward(
        dist_km,
        cost=0.0,
        country_hit=country_hit,
        region_hit=region_hit,
        hierarchical=hierarchical,
        shape=reward_shape,
        cost_mode="subtract",
    )
    reward = compute_reward(
        dist_km,
        cost=cost,
        country_hit=country_hit,
        region_hit=region_hit,
        hierarchical=hierarchical,
        shape=reward_shape,
        cost_mode=cost_mode,
    )

    norm_attr = normalize_attribution(attribution)
    credit_line = format_cc_by_sa_credit(norm_attr)
    label = verdict_label(dist_km)

    reveal_png: bytes | None = None
    minimap_meta: dict[str, Any] | None = None
    if render_reveal_map:
        focus, span = _reveal_focus_and_span(guess_lat, guess_lon, true_lat, true_lon)
        reveal_png = render_map_png(
            [(guess_lat, guess_lon)],
            focus=focus,
            span_deg=span,
            truth=(true_lat, true_lon),
            reveal_truth=True,
        )
        minimap_meta = {
            "width": MAP_WIDTH,
            "height": MAP_HEIGHT,
            "mime_type": "image/png",
            "reveal_truth": True,
            "sha256": hashlib.sha256(reveal_png).hexdigest(),
            "png_base64": base64.b64encode(reveal_png).decode("ascii"),
        }

    decision = scored_decision(
        passed=(dist_km <= pass_distance_km),
        score=reward,
        verifier=STREET_GEOLOCATION_VERIFIER_ID,
    )

    geo_replay: dict[str, Any] = {
        "schema_version": "futureagi.geo-replay.v1",
        "geodata_version": GEODATA_VERSION,
        "pins": [dict(p) for p in pins],
        "guess": {
            "lat": float(guess_lat),
            "lon": float(guess_lon),
            "country": guess_country,
            "country_hint": guess_country_hint or None,
            "confidence": confidence,
            "reasoning": reasoning or None,
        },
        "truth": {
            "lat": float(true_lat),
            "lon": float(true_lon),
            "country": truth_country,
            "subregion": truth_place.subregion,
        },
        "distance_km": dist_km,
        "verdict": label,
        "country_hit": country_hit,
        "region_hit": region_hit,
        "base_score": base_score,
        "action_cost": cost,
        "reward": reward,
        "cost_ledger": ledger_dict,
        "minimap": minimap_meta,
        "attribution": {
            **norm_attr,
            "credit_line": credit_line,
        },
    }

    return GeoScoreResult(
        decision=decision,
        distance_km=dist_km,
        base_score=base_score,
        cost=cost,
        reward=reward,
        country_hit=country_hit,
        region_hit=region_hit,
        truth_country=truth_country,
        guess_country=guess_country,
        verdict=label,
        credit_line=credit_line,
        reveal_map_png=reveal_png,
        geo_replay=geo_replay,
    )


def score_geoguessr_from_record(
    record: PredictionRecord,
    *,
    render_reveal_map: bool = False,
) -> GeoScoreResult | None:
    """Score a :class:`PredictionRecord` into a full :class:`GeoScoreResult` (or ``None`` on invalid ref/pred)."""
    ref_ll = _parse_latlon(record.reference)
    if ref_ll is None:
        return None
    pred_ll = _parse_latlon(record.answer)
    if pred_ll is None:
        return None

    ref_map = record.reference if isinstance(record.reference, Mapping) else {}
    meta = record.metadata or {}

    task_country = ref_map.get("country") if isinstance(ref_map, Mapping) else None
    attribution = (
        ref_map.get("attribution")
        or ref_map.get("contributor")
        or meta.get("attribution")
    )
    ledger = meta.get("cost_ledger") if isinstance(meta.get("cost_ledger"), Mapping) else None
    reward_shape: RewardShape = str(meta.get("reward_shape") or DEFAULT_REWARD_SHAPE)  # type: ignore[assignment]
    cost_mode: CostMode = str(meta.get("cost_mode") or DEFAULT_COST_MODE)  # type: ignore[assignment]
    hierarchical = bool(meta.get("hierarchical", True))

    return score_geoguessr(
        pred_ll[0],
        pred_ll[1],
        ref_ll[0],
        ref_ll[1],
        task_country=str(task_country) if task_country else None,
        n_looks=int(meta.get("n_looks", 0)),
        n_maps=int(meta.get("n_maps", 0)),
        n_pins=int(meta.get("n_pins", 0)),
        n_moves=int(meta.get("n_moves", 0)),
        cost_ledger=ledger,
        reward_shape=reward_shape,
        cost_mode=cost_mode,
        hierarchical=hierarchical,
        attribution=attribution,
        pins=meta.get("pins") or (),
        render_reveal_map=render_reveal_map,
    )


def street_geolocation_verifier(record: PredictionRecord) -> Decision:
    """Graded Haversine + country/region + applied action-cost verifier for Street Geolocation.

    Uses binding R-8 defaults (``reward_shape="mixture"``, ``cost_mode="multiply"``) unless
    overridden in ``record.metadata``. Returns ``Status.ERRORED`` (ungraded, ``score=None``)
    when ``record.reference`` lacks valid coordinates, and ``Status.FAILED`` with ``score=0.0``
    on unparseable predictions.
    """
    ref_ll = _parse_latlon(record.reference)
    if ref_ll is None:
        return Decision(
            status=Status.ERRORED,
            failure_code="verifier_failed",
            failure_detail="the corpus verifier failed",
        )
    pred_ll = _parse_latlon(record.answer)
    if pred_ll is None:
        return scored_decision(
            passed=False,
            score=0.0,
            verifier=verifier_id_of(street_geolocation_verifier),
        )

    scored = score_geoguessr_from_record(record, render_reveal_map=False)
    if scored is None:
        return Decision(
            status=Status.ERRORED,
            failure_code="verifier_failed",
            failure_detail="the corpus verifier failed",
        )
    return scored.decision


street_geolocation_verifier.verifier_id = "street_geolocation_haversine.v1"  # type: ignore[attr-defined]


# --- All 11 PublicTool schemas ---------------------------------------------------------------


def _build_tool_schemas() -> tuple[PublicTool, ...]:
    return (
        PublicTool(
            name="look",
            description="Look in an absolute compass direction (0 = true north) with pitch and field of view.",
            input_schema={
                "type": "object",
                "properties": {
                    "heading_deg": {"type": "number", "description": "Absolute compass heading in degrees [0, 360)."},
                    "pitch_deg": {"type": "number", "default": 0.0, "description": "Vertical pitch angle [-60, 60]."},
                    "fov_deg": {"type": "number", "default": 90.0, "description": "Horizontal field of view [20, 120]."},
                },
                "required": ["heading_deg"],
            },
        ),
        PublicTool(
            name="pan",
            description="Turn relative to the current heading; positive turns right.",
            input_schema={
                "type": "object",
                "properties": {
                    "delta_deg": {"type": "number", "description": "Degrees to turn relative to current heading."},
                },
                "required": ["delta_deg"],
            },
        ),
        PublicTool(
            name="zoom",
            description="Change field of view without turning (smaller values zoom in, e.g. 30 reads distant signs).",
            input_schema={
                "type": "object",
                "properties": {
                    "fov_deg": {"type": "number", "description": "New horizontal field of view in degrees [20, 120]."},
                },
                "required": ["fov_deg"],
            },
        ),
        PublicTool(
            name="move",
            description="Walk along the captured street sequence ('forward' or 'backward') by a requested distance in metres.",
            input_schema={
                "type": "object",
                "properties": {
                    "direction": {
                        "type": "string",
                        "enum": ["forward", "backward"],
                        "default": "forward",
                        "description": "Direction along the captured road.",
                    },
                    "meters": {"type": "number", "default": 10.0, "description": "Requested distance in metres."},
                },
                "required": ["direction"],
            },
        ),
        PublicTool(
            name="place_pin",
            description=(
                "Pin a candidate coordinate and render the offline minimap. Describes only where "
                "you pointed; reveals nothing about the target."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "lat": {"type": "number", "description": "Latitude of the candidate [-90, 90]."},
                    "lon": {"type": "number", "description": "Longitude of the candidate [-180, 180]."},
                    "label": {"type": "string", "default": "", "description": "Optional note for this pin."},
                    "span_deg": {"type": "number", "default": 7.0, "description": "Half-width of zoomed map window in degrees."},
                },
                "required": ["lat", "lon"],
            },
        ),
        PublicTool(
            name="view_map",
            description="Pan and zoom the offline minimap without placing a pin.",
            input_schema={
                "type": "object",
                "properties": {
                    "lat": {"type": "number", "description": "Latitude at the centre of the view."},
                    "lon": {"type": "number", "description": "Longitude at the centre of the view."},
                    "span_deg": {"type": "number", "default": 7.0, "description": "Half-width of zoomed map window in degrees."},
                },
                "required": ["lat", "lon"],
            },
        ),
        PublicTool(
            name="list_pins",
            description="List all candidate pins placed so far. Free (recorded in ledger).",
            input_schema={"type": "object", "properties": {}},
        ),
        PublicTool(
            name="clear_pins",
            description="Remove all placed pins. Free (recorded in ledger).",
            input_schema={"type": "object", "properties": {}},
        ),
        PublicTool(
            name="measure",
            description=(
                "Compute great-circle distance in km between two coordinates of your choosing. "
                "Free up to 24 calls per episode, then charged as a map view."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "lat_a": {"type": "number", "description": "Latitude of the first point."},
                    "lon_a": {"type": "number", "description": "Longitude of the first point."},
                    "lat_b": {"type": "number", "description": "Latitude of the second point."},
                    "lon_b": {"type": "number", "description": "Longitude of the second point."},
                },
                "required": ["lat_a", "lon_a", "lat_b", "lon_b"],
            },
        ),
        PublicTool(
            name="reverse_geocode",
            description="Name the country and nearest major city at a coordinate using bundled Natural Earth vectors. Free.",
            input_schema={
                "type": "object",
                "properties": {
                    "lat": {"type": "number", "description": "Latitude in degrees."},
                    "lon": {"type": "number", "description": "Longitude in degrees."},
                },
                "required": ["lat", "lon"],
            },
        ),
        PublicTool(
            name="submit_guess",
            description="Commit your final geographic coordinates and end the episode.",
            input_schema={
                "type": "object",
                "properties": {
                    "lat": {"type": "number", "description": "Guessed latitude [-90, 90]."},
                    "lon": {"type": "number", "description": "Guessed longitude [-180, 180]."},
                    "country": {"type": "string", "default": "", "description": "Optional country name or ISO code."},
                    "confidence": {"type": "number", "default": -1.0, "description": "Optional self-reported confidence in [0, 1]."},
                    "reasoning": {"type": "string", "default": "", "description": "Optional rationale, recorded but not scored."},
                },
                "required": ["lat", "lon"],
            },
        ),
    )


GEO_TOOLS: tuple[PublicTool, ...] = _build_tool_schemas()


# --- Stateful GeoSession ---------------------------------------------------------------------


class GeoSession:
    """Per-episode stateful GeoGuesser session with all 11 tools routed through one ledger."""

    def __init__(
        self,
        task: GeoTaskSpec,
        *,
        frame_loader: Callable[[GeoFrame], bytes] | None = None,
        policy: RenderPolicy | None = None,
        max_steps: int = DEFAULT_MAX_STEPS,
        max_free_calls: int = DEFAULT_MAX_FREE_CALLS,
        reward_shape: RewardShape = DEFAULT_REWARD_SHAPE,
        cost_mode: CostMode = DEFAULT_COST_MODE,
        hierarchical: bool = True,
        hide_task_identity: bool = True,
        reveal_map: bool = True,
        out_size: tuple[int, int] = (512, 384),
    ) -> None:
        if not task.frames:
            raise ValueError("GeoTaskSpec must contain at least one frame")
        if reward_shape not in REWARD_SHAPES:
            raise ValueError(f"reward_shape must be one of {REWARD_SHAPES}, got {reward_shape!r}")
        if cost_mode not in COST_MODES:
            raise ValueError(f"cost_mode must be one of {COST_MODES}, got {cost_mode!r}")

        self._task = task
        self._frame_loader = frame_loader
        self._policy = policy or RenderPolicy()
        self._reward_shape: RewardShape = reward_shape
        self._cost_mode: CostMode = cost_mode
        self._hierarchical = bool(hierarchical)
        self._hide_task_identity = bool(hide_task_identity)
        self._reveal_map = bool(reveal_map)
        self._out_size = out_size

        self.frame_index: int = max(0, min(len(task.frames) - 1, int(task.start_frame)))
        self.heading_deg: float = float(task.initial_heading_deg) % 360.0
        self.pitch_deg: float = 0.0
        self.fov_deg: float = 90.0
        self.total_moved_meters: float = 0.0
        self.pins: list[dict[str, Any]] = []
        self.submitted: bool = False
        self.submitted_guess: dict[str, Any] | None = None
        self.ledger = CostLedger(max_steps=max_steps, max_free_calls=max_free_calls)
        self.terminal_result: GeoScoreResult | None = None

        # Single authoritative dispatch table: every published tool MUST appear here.
        self._dispatch: dict[str, Callable[[Mapping[str, Any]], GeoStepResult]] = {
            "look": self._handle_look,
            "pan": self._handle_pan,
            "zoom": self._handle_zoom,
            "move": self._handle_move,
            "place_pin": self._handle_place_pin,
            "view_map": self._handle_view_map,
            "list_pins": self._handle_list_pins,
            "clear_pins": self._handle_clear_pins,
            "measure": self._handle_measure,
            "reverse_geocode": self._handle_reverse_geocode,
            "submit_guess": self._handle_submit_guess,
        }

    @classmethod
    def tool_schemas(cls) -> tuple[PublicTool, ...]:
        """Return all 11 published ``PublicTool`` schemas."""
        return GEO_TOOLS

    @classmethod
    def ledger_dispatch_keys(cls) -> frozenset[str]:
        """Return the exact set of tool names enforced by the single cost ledger."""
        return frozenset(TOOL_LEDGER_POLICY.keys())

    # --- Internal helpers ----------------------------------------------------------------

    def _current_frame(self) -> GeoFrame:
        return self._task.frames[self.frame_index]

    def _load_frame_bytes(self, frame: GeoFrame) -> bytes:
        if frame.raw_image is not None:
            return frame.raw_image
        if self._frame_loader is not None:
            return self._frame_loader(frame)
        raise RuntimeError(
            f"no raw panorama bytes or frame_loader available for frame {frame.image_id!r}"
        )

    def _render_current_view(self) -> Media:
        frame = self._current_frame()
        raw = self._load_frame_bytes(frame)
        abs_heading = (self.heading_deg + frame.compass_angle) % 360.0
        return render_panorama_view(
            raw,
            heading_deg=abs_heading,
            pitch_deg=self.pitch_deg,
            fov_deg=self.fov_deg,
            policy=self._policy,
            out_size=self._out_size,
        )

    def _can_move(self, direction: str) -> bool:
        step = 1 if direction == "forward" else -1
        return 0 <= self.frame_index + step < len(self._task.frames)

    def _observation_metadata(self, *, terminal: bool = False) -> dict[str, Any]:
        """Build observation metadata, stripping all task identity & attribution until terminal."""
        base: dict[str, Any] = {
            "split": self._task.split,
            "heading_deg": round(self.heading_deg % 360.0, 4),
            "pitch_deg": round(self.pitch_deg, 4),
            "fov_deg": round(self.fov_deg, 4),
            "frame_index": self.frame_index,
            "total_moved_meters": round(self.total_moved_meters, 3),
            "can_move_forward": self._can_move("forward"),
            "can_move_backward": self._can_move("backward"),
            "steps_remaining": self.ledger.steps_remaining,
            "action_cost": round(self.ledger.total_cost, 6),
            "cost_mode": self._cost_mode,
            "reward_shape": self._reward_shape,
            "geodata_version": GEODATA_VERSION,
            "hide_task_identity": self._hide_task_identity,
        }
        if terminal or not self._hide_task_identity:
            norm_attr = normalize_attribution(self._task.attribution)
            base["task_id"] = self._task.task_id
            base["sequence_id"] = self._task.sequence_id
            base["attribution"] = norm_attr
            base["credit_line"] = format_cc_by_sa_credit(norm_attr)
        return base

    def initial_observation(self) -> GeoStepResult:
        """Render the opening street-level view (truth-free, identity-stripped when enabled)."""
        media = self._render_current_view()
        tool_list = ", ".join(t.name for t in GEO_TOOLS)
        prompt = (
            "You are dropped at an unknown street-level location somewhere in the world. "
            f"Available tools: {tool_list}. "
            f"You have {self.ledger.max_steps} charged actions. "
            "Placing a pin shows where that coordinate falls on the map and reveals nothing about "
            "the target. Commit your final location with submit_guess."
        )
        return GeoStepResult(
            tool="reset",
            ok=True,
            done=False,
            feedback=prompt,
            media=media,
            image_kind="view",
            metadata=self._observation_metadata(terminal=False),
        )

    # --- Single ledger entry point -------------------------------------------------------

    @staticmethod
    def _parse_finite_float(
        args: Mapping[str, Any],
        key: str,
        *,
        default: float | None = None,
        min_val: float | None = None,
        max_val: float | None = None,
        strictly_positive: bool = False,
    ) -> float:
        if key not in args or args[key] is None:
            if default is None:
                raise KeyError(f"missing required numeric argument {key!r}")
            raw: Any = default
        else:
            raw = args[key]
        if isinstance(raw, bool):
            raise TypeError(f"argument {key!r} must be a finite number, not bool")
        val = float(raw)
        if not math.isfinite(val):
            raise ValueError(f"argument {key!r} must be finite, got {raw!r}")
        if strictly_positive and val <= 0.0:
            raise ValueError(f"argument {key!r} must be > 0, got {val!r}")
        if min_val is not None and val < min_val:
            raise ValueError(f"argument {key!r} must be >= {min_val}, got {val!r}")
        if max_val is not None and val > max_val:
            raise ValueError(f"argument {key!r} must be <= {max_val}, got {val!r}")
        return val

    def apply(self, action_name: str, args: Mapping[str, Any] | None = None) -> GeoStepResult:
        """Execute ANY of the 11 GeoGuesser tools through the single cost ledger."""
        handler = self._dispatch.get(action_name)
        if handler is None:
            err_msg = (
                f"Unknown GeoGuesser tool {action_name!r}; "
                f"expected one of {sorted(self._dispatch)}"
            )
            return GeoStepResult(
                tool=str(action_name),
                ok=False,
                done=self.submitted,
                feedback=err_msg,
                error=err_msg,
                metadata=self._observation_metadata(terminal=self.submitted),
            )
        if args is not None and not isinstance(args, Mapping):
            err_msg = f"arguments for {action_name!r} must be a mapping"
            return GeoStepResult(
                tool=action_name,
                ok=False,
                done=self.submitted,
                feedback=err_msg,
                error=err_msg,
                metadata=self._observation_metadata(terminal=self.submitted),
            )
        call_args = dict(args or {})

        if self.submitted:
            self.ledger.record(action_name, "post_terminal")
            return GeoStepResult(
                tool=action_name,
                ok=False,
                done=True,
                feedback="The episode is over; the guess was already made.",
                error="episode already submitted",
                metadata=self._observation_metadata(terminal=True),
            )

        if action_name != "submit_guess" and self.ledger.steps_remaining <= 0:
            self.ledger.record(action_name, "budget_exhausted")
            return GeoStepResult(
                tool=action_name,
                ok=False,
                done=False,
                feedback="Out of actions. Call submit_guess with your best estimate.",
                error="budget_exhausted",
                metadata=self._observation_metadata(terminal=False),
            )

        try:
            return handler(call_args)
        except (KeyError, ValueError, TypeError) as exc:
            err_msg = str(exc)
            return GeoStepResult(
                tool=action_name,
                ok=False,
                done=False,
                feedback=f"Invalid arguments for {action_name}: {err_msg}",
                error=err_msg,
                metadata=self._observation_metadata(terminal=False),
            )

    # --- Per-tool handlers (called ONLY by apply) ----------------------------------------

    def _handle_look(self, args: Mapping[str, Any]) -> GeoStepResult:
        heading = self._parse_finite_float(args, "heading_deg") % 360.0
        pitch_raw = self._parse_finite_float(args, "pitch_deg", default=0.0)
        fov_raw = self._parse_finite_float(args, "fov_deg", default=90.0, strictly_positive=True)
        pitch = max(-60.0, min(60.0, pitch_raw))
        fov = max(20.0, min(120.0, fov_raw))
        self.heading_deg = heading
        self.pitch_deg = pitch
        self.fov_deg = fov
        self.ledger.n_looks += 1
        self.ledger.record("look", "n_looks")
        media = self._render_current_view()
        return GeoStepResult(
            tool="look",
            ok=True,
            done=False,
            feedback=(
                f"Facing {self.heading_deg:.0f} deg, pitch {self.pitch_deg:.0f} deg, "
                f"{self.fov_deg:.0f} deg field of view. {self.ledger.steps_remaining} actions left."
            ),
            media=media,
            image_kind="view",
            metadata=self._observation_metadata(terminal=False),
        )

    def _handle_pan(self, args: Mapping[str, Any]) -> GeoStepResult:
        delta = self._parse_finite_float(args, "delta_deg")
        self.heading_deg = (self.heading_deg + delta) % 360.0
        self.ledger.n_looks += 1
        self.ledger.record("pan", "n_looks")
        media = self._render_current_view()
        return GeoStepResult(
            tool="pan",
            ok=True,
            done=False,
            feedback=(
                f"Turned to {self.heading_deg:.0f} deg. "
                f"{self.ledger.steps_remaining} actions left."
            ),
            media=media,
            image_kind="view",
            metadata=self._observation_metadata(terminal=False),
        )

    def _handle_zoom(self, args: Mapping[str, Any]) -> GeoStepResult:
        fov_raw = self._parse_finite_float(args, "fov_deg", strictly_positive=True)
        fov = max(20.0, min(120.0, fov_raw))
        self.fov_deg = fov
        self.ledger.n_looks += 1
        self.ledger.record("zoom", "n_looks")
        media = self._render_current_view()
        return GeoStepResult(
            tool="zoom",
            ok=True,
            done=False,
            feedback=(
                f"Field of view now {self.fov_deg:.0f} deg. "
                f"{self.ledger.steps_remaining} actions left."
            ),
            media=media,
            image_kind="view",
            metadata=self._observation_metadata(terminal=False),
        )

    def _handle_move(self, args: Mapping[str, Any]) -> GeoStepResult:
        direction = str(args.get("direction", "forward")).strip().lower()
        if direction not in ("forward", "backward"):
            raise ValueError(f"move direction must be 'forward' or 'backward', got {direction!r}")
        meters = self._parse_finite_float(args, "meters", default=10.0, min_val=0.0)

        step = 1 if direction == "forward" else -1
        current = self.frame_index
        travelled = 0.0
        while travelled < meters:
            nxt = current + step
            if not 0 <= nxt < len(self._task.frames):
                break
            a, b = self._task.frames[current], self._task.frames[nxt]
            travelled += haversine_km(a.lat, a.lon, b.lat, b.lon) * 1000.0
            current = nxt

        self.ledger.n_moves += 1
        self.ledger.record("move", "n_moves")

        if current == self.frame_index:
            media = self._render_current_view()
            return GeoStepResult(
                tool="move",
                ok=True,
                done=False,
                feedback=(
                    f"Cannot go {direction} - the captured road ends here. "
                    f"{self.ledger.steps_remaining} actions left."
                ),
                media=media,
                image_kind="view",
                metadata={**self._observation_metadata(terminal=False), "moved_meters": 0.0},
            )

        self.frame_index = current
        self.total_moved_meters += travelled
        media = self._render_current_view()
        return GeoStepResult(
            tool="move",
            ok=True,
            done=False,
            feedback=(
                f"Moved {travelled:.0f} m {direction} "
                f"({self.total_moved_meters:.0f} m total). "
                f"{self.ledger.steps_remaining} actions left."
            ),
            media=media,
            image_kind="view",
            metadata={
                **self._observation_metadata(terminal=False),
                "moved_meters": round(travelled, 3),
            },
        )

    def _handle_place_pin(self, args: Mapping[str, Any]) -> GeoStepResult:
        lat = self._parse_finite_float(args, "lat", min_val=-90.0, max_val=90.0)
        lon = self._parse_finite_float(args, "lon", min_val=-180.0, max_val=180.0)
        label = str(args.get("label") or "")
        span_deg = self._parse_finite_float(args, "span_deg", default=7.0, strictly_positive=True)

        prev = (self.pins[-1]["lat"], self.pins[-1]["lon"]) if self.pins else None
        idx = len(self.pins) + 1
        desc = describe_pin(idx, lat, lon, previous=prev)
        self.pins.append(
            {
                "index": idx,
                "lat": lat,
                "lon": lon,
                "label": label,
                "description": desc,
            }
        )
        self.ledger.n_pins += 1
        self.ledger.record("place_pin", "n_pins")

        pin_coords = [(p["lat"], p["lon"]) for p in self.pins]
        pin_labels = [p.get("label", "") for p in self.pins]
        # CRITICAL SECURITY: reveal_truth is ALWAYS False during active episodes!
        png_bytes = render_map_png(
            pin_coords,
            focus=(lat, lon),
            span_deg=span_deg,
            truth=None,
            reveal_truth=False,
            pin_labels=pin_labels,
        )
        media = Media(kind="image", mime_type="image/png", data=png_bytes)
        return GeoStepResult(
            tool="place_pin",
            ok=True,
            done=False,
            feedback=f"{desc} {self.ledger.steps_remaining} actions left.",
            media=media,
            image_kind="map",
            metadata={
                **self._observation_metadata(terminal=False),
                "pin_count": len(self.pins),
                "reveal_truth": False,
            },
        )

    def _handle_view_map(self, args: Mapping[str, Any]) -> GeoStepResult:
        lat = self._parse_finite_float(args, "lat", min_val=-90.0, max_val=90.0)
        lon = self._parse_finite_float(args, "lon", min_val=-180.0, max_val=180.0)
        span_deg = self._parse_finite_float(args, "span_deg", default=7.0, strictly_positive=True)

        self.ledger.n_maps += 1
        self.ledger.record("view_map", "n_maps")

        pin_coords = [(p["lat"], p["lon"]) for p in self.pins]
        pin_labels = [p.get("label", "") for p in self.pins]
        # CRITICAL SECURITY: reveal_truth is ALWAYS False during active episodes!
        png_bytes = render_map_png(
            pin_coords,
            focus=(lat, lon),
            span_deg=span_deg,
            truth=None,
            reveal_truth=False,
            pin_labels=pin_labels,
        )
        media = Media(kind="image", mime_type="image/png", data=png_bytes)
        place = locate(lat, lon)
        return GeoStepResult(
            tool="view_map",
            ok=True,
            done=False,
            feedback=(
                f"Map centred on {lat:.3f}, {lon:.3f} "
                f"({place.country or 'open water'}), "
                f"{span_deg * 2.0:.0f} deg across. "
                f"{self.ledger.steps_remaining} actions left."
            ),
            media=media,
            image_kind="map",
            metadata={
                **self._observation_metadata(terminal=False),
                "reveal_truth": False,
            },
        )

    def _handle_list_pins(self, _args: Mapping[str, Any]) -> GeoStepResult:
        self.ledger.record("list_pins", "free")
        if not self.pins:
            feedback = "No pins placed yet."
        else:
            feedback = "\n".join(
                f"{i}. {p['lat']:.4f}, {p['lon']:.4f} - {p['description']}"
                for i, p in enumerate(self.pins, start=1)
            )
        return GeoStepResult(
            tool="list_pins",
            ok=True,
            done=False,
            feedback=feedback,
            metadata={
                **self._observation_metadata(terminal=False),
                "pins": [dict(p) for p in self.pins],
            },
        )

    def _handle_clear_pins(self, _args: Mapping[str, Any]) -> GeoStepResult:
        self.pins.clear()
        self.ledger.record("clear_pins", "free")
        return GeoStepResult(
            tool="clear_pins",
            ok=True,
            done=False,
            feedback="Pins cleared.",
            metadata={**self._observation_metadata(terminal=False), "pin_count": 0},
        )

    def _handle_measure(self, args: Mapping[str, Any]) -> GeoStepResult:
        lat_a = self._parse_finite_float(args, "lat_a", min_val=-90.0, max_val=90.0)
        lon_a = self._parse_finite_float(args, "lon_a", min_val=-180.0, max_val=180.0)
        lat_b = self._parse_finite_float(args, "lat_b", min_val=-90.0, max_val=90.0)
        lon_b = self._parse_finite_float(args, "lon_b", min_val=-180.0, max_val=180.0)

        if self.ledger.n_free_measure_calls < self.ledger.max_free_calls:
            self.ledger.n_free_measure_calls += 1
            charge = "free"
            over_budget = False
        else:
            self.ledger.n_maps += 1
            charge = "n_maps"
            over_budget = True
        self.ledger.record("measure", charge)

        km = haversine_km(lat_a, lon_a, lat_b, lon_b)
        feedback = f"{km:.0f} km between those two points."
        if over_budget:
            feedback += " Free-tool budget spent; this now costs."
        return GeoStepResult(
            tool="measure",
            ok=True,
            done=False,
            feedback=feedback,
            metadata={
                **self._observation_metadata(terminal=False),
                "measured_km": round(km, 4),
                "charged": over_budget,
                "free_measure_remaining": max(
                    0, self.ledger.max_free_calls - self.ledger.n_free_measure_calls
                ),
            },
        )

    def _handle_reverse_geocode(self, args: Mapping[str, Any]) -> GeoStepResult:
        lat = self._parse_finite_float(args, "lat", min_val=-90.0, max_val=90.0)
        lon = self._parse_finite_float(args, "lon", min_val=-180.0, max_val=180.0)
        self.ledger.record("reverse_geocode", "free")
        text = _reverse_geocode_text(lat, lon)
        return GeoStepResult(
            tool="reverse_geocode",
            ok=True,
            done=False,
            feedback=text,
            metadata=self._observation_metadata(terminal=False),
        )

    def _handle_submit_guess(self, args: Mapping[str, Any]) -> GeoStepResult:
        lat = self._parse_finite_float(args, "lat", min_val=-90.0, max_val=90.0)
        lon = self._parse_finite_float(args, "lon", min_val=-180.0, max_val=180.0)
        country_hint = str(args.get("country") or "")
        conf_raw = self._parse_finite_float(args, "confidence", default=-1.0)
        confidence = None if conf_raw < 0.0 else max(0.0, min(1.0, conf_raw))
        reasoning = str(args.get("reasoning") or "")

        self.submitted = True
        self.submitted_guess = {
            "lat": lat,
            "lon": lon,
            "country": country_hint,
            "confidence": confidence,
            "reasoning": reasoning,
        }
        self.ledger.record("submit_guess", "terminal")

        # Served episodes defer ground-truth reading to CorpusReleases.grade().
        if self._task.true_lat is None or self._task.true_lon is None:
            term_meta = {
                **self._observation_metadata(terminal=False),
                "guess": [lat, lon],
                "confidence": confidence,
                "reasoning": reasoning or None,
                "cost_ledger": self.ledger.to_dict(
                    cost_mode=self._cost_mode,
                    reward_shape=self._reward_shape,
                ),
                "submitted": True,
            }
            return GeoStepResult(
                tool="submit_guess",
                ok=True,
                done=True,
                feedback=f"Final guess recorded at {lat:.4f}, {lon:.4f}.",
                metadata=term_meta,
            )

        scored = score_geoguessr(
            lat,
            lon,
            self._task.true_lat,
            self._task.true_lon,
            task_country=self._task.country,
            cost_ledger=self.ledger,
            reward_shape=self._reward_shape,
            cost_mode=self._cost_mode,
            hierarchical=self._hierarchical,
            attribution=self._task.attribution,
            pins=self.pins,
            confidence=confidence,
            reasoning=reasoning,
            guess_country_hint=country_hint,
            render_reveal_map=self._reveal_map,
        )
        self.terminal_result = scored

        media: Media | None = None
        image_kind: Literal["view", "map", "none"] = "none"
        if scored.reveal_map_png is not None:
            media = Media(kind="image", mime_type="image/png", data=scored.reveal_map_png)
            image_kind = "map"

        if self._cost_mode == "multiply":
            cost_summary = (
                f"Score {scored.base_score:.3f} scaled by "
                f"{1.0 - min(scored.cost, MAX_COST_FRACTION):.2f} "
                f"action cost = {scored.reward:.3f}."
            )
        else:
            cost_summary = (
                f"Score {scored.base_score:.3f} minus {scored.cost:.2f} "
                f"action cost = {scored.reward:.3f}."
            )

        feedback = (
            f"{scored.verdict} - {scored.distance_km:.0f} km away. "
            f"True location {self._task.true_lat:.4f}, {self._task.true_lon:.4f} "
            f"({scored.truth_country or 'open water'}). "
            f"{cost_summary} {scored.credit_line}"
        )

        term_meta = {
            **self._observation_metadata(terminal=True),
            "true_lat": self._task.true_lat,
            "true_lon": self._task.true_lon,
            "country": scored.truth_country,
            "guess": [lat, lon],
            "guess_country": scored.guess_country,
            "distance_km": scored.distance_km,
            "verdict": scored.verdict,
            "country_hit": scored.country_hit,
            "region_hit": scored.region_hit,
            "score": scored.base_score,
            "reward": scored.reward,
            "confidence": confidence,
            "reasoning": reasoning or None,
            "cost_ledger": scored.geo_replay["cost_ledger"],
            "reveal_truth": self._reveal_map,
        }

        return GeoStepResult(
            tool="submit_guess",
            ok=True,
            done=True,
            feedback=feedback,
            media=media,
            image_kind=image_kind,
            metadata=term_meta,
            decision=scored.decision,
            score=scored.base_score,
            reward=scored.reward,
            distance_km=scored.distance_km,
            geo_replay=scored.geo_replay,
        )


__all__ = [
    "COST_LOOK",
    "COST_MAP",
    "COST_MODES",
    "COST_MOVE",
    "COST_PIN",
    "DECAY_KM",
    "DEFAULT_COST_MODE",
    "DEFAULT_MAX_FREE_CALLS",
    "DEFAULT_MAX_STEPS",
    "DEFAULT_PASS_DISTANCE_KM",
    "DEFAULT_REWARD_SHAPE",
    "GEO_TOOLS",
    "LONG_DECAY_KM",
    "MAX_COST_FRACTION",
    "MIXTURE_SHORT_WEIGHT",
    "REWARD_SHAPES",
    "TOOL_LEDGER_POLICY",
    "WEIGHT_COUNTRY",
    "WEIGHT_REGION",
    "CostLedger",
    "CostMode",
    "GeoFrame",
    "GeoScoreResult",
    "GeoSession",
    "GeoStepResult",
    "GeoTaskSpec",
    "RewardShape",
    "action_cost",
    "compute_reward",
    "distance_score",
    "format_cc_by_sa_credit",
    "normalize_attribution",
    "score_geoguessr",
    "score_geoguessr_from_record",
    "street_geolocation_verifier",
    "verdict_label",
]
