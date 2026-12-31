"""Comprehensive unit & offline E2E tests for C5 GeoGuesser (Street Geolocation).

Covers:
* All 11 tools routed through ONE ``GeoSession.apply`` cost ledger (zero transport bypass)
* ``measure`` 24 free calls then charged as ``n_maps``
* Pure-Pillow 1020x390 minimap rendering + critical security gate (``reveal_truth=False`` never draws truth)
* Natural Earth 110m/50m country/subregion/city lookup + offshore sealed ``task_country`` fallback
* Binding R-8 defaults (``mixture`` + ``multiply``) vs ``geoguessr`` / ``subtract`` + ``street_geolocation_verifier``
* ``hide_task_identity=True`` stripping attribution mid-episode + mandatory Mapillary CC BY-SA 4.0 credit at terminal
* ``scripts/seal_street_geolocation.py --offline-fixture`` full round-trip (zero network calls)
* Static + runtime verification of zero matplotlib, zero Overpass, zero network in serve modules
"""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import io
import json
import math
import socket
import urllib.request
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from PIL import Image

from fi.alk.harness.corpora.adapters.street_geolocation import (
    MIN_TRAIN_EVAL_DISTANCE_KM,
    StreetGeolocationAdapter,
)
from fi.alk.harness.corpora.geo_map import (
    MAP_HEIGHT,
    MAP_WIDTH,
    _TRUTH,
    render_map,
    render_map_png,
)
from fi.alk.harness.corpora.geo_places import (
    CITIES_FILE,
    COUNTRIES_FILE,
    GEO_DIR,
    GEODATA_VERSION,
    city_records,
    country_features,
    country_of,
    haversine_km,
    locate,
    resolve_truth_place,
    reverse_geocode,
)
from fi.alk.harness.corpora.geo_session import (
    DEFAULT_COST_MODE,
    DEFAULT_REWARD_SHAPE,
    GEO_TOOLS,
    TOOL_LEDGER_POLICY,
    GeoFrame,
    GeoSession,
    GeoTaskSpec,
    action_cost,
    compute_reward,
    distance_score,
    score_geoguessr,
    street_geolocation_verifier,
)
from fi.alk.harness.corpora.licenses import license_text_sha256
from fi.alk.harness.corpora.manifest import load_corpus_suite
from fi.alk.harness.corpora.verdict import PredictionRecord
from fi.alk.harness.terminal_verdict import Status, reward_for

REPO_ROOT = Path(__file__).resolve().parents[2]
CORPORA_DIR = REPO_ROOT / "src" / "fi" / "alk" / "harness" / "corpora"


def _make_pano_with_gps_exif(seed: int = 7, *, secret: str = "EXIF_SECRET_48.8566_2.3522") -> bytes:
    rng = np.random.default_rng(seed)
    arr = rng.integers(0, 255, size=(128, 256, 3), dtype=np.uint8)
    img = Image.fromarray(arr, mode="RGB")
    exif = Image.Exif()
    exif[0x010E] = secret
    exif[0x8825] = {1: "N", 2: (48.0, 51.0, 24.0), 3: "E", 4: (2.0, 21.0, 8.0)}
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90, exif=exif.tobytes())
    raw = buf.getvalue()
    assert secret.encode("ascii") in raw
    return raw


def _make_paris_task() -> GeoTaskSpec:
    # Three street frames walking ~10 m north each near Paris, France.
    frames = tuple(
        GeoFrame(
            image_id=f"paris-f{i}",
            lat=48.8566 + i * 0.00009,
            lon=2.3522,
            compass_angle=15.0,
            captured_at="2024-06",
            raw_image=_make_pano_with_gps_exif(seed=100 + i),
        )
        for i in range(3)
    )
    return GeoTaskSpec(
        task_id="secret-task-paris-001",
        sequence_id="secret-seq-paris-001",
        frames=frames,
        start_frame=1,
        true_lat=frames[1].lat,
        true_lon=frames[1].lon,
        country="France",
        attribution={
            "creator_username": "SECRET_MAPPER_PARIS_77",
            "creator_id": "secret-uid-9991",
            "licence": "CC-BY-SA-4.0",
            "source": "Mapillary",
        },
        initial_heading_deg=30.0,
        split="test",
    )


def _count_color_pixels(img: Image.Image, rgb: tuple[int, int, int], tol: int = 4) -> int:
    arr = np.asarray(img.convert("RGB"), dtype=np.int16)
    target = np.array(rgb, dtype=np.int16)
    mask = np.all(np.abs(arr - target) <= tol, axis=-1)
    return int(mask.sum())


def _load_sealer_module() -> Any:
    script_path = REPO_ROOT / "scripts" / "seal_street_geolocation.py"
    spec = importlib.util.spec_from_file_location("seal_street_geolocation", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# --- 1. Single cost ledger covering all 11 tools ---------------------------------------------


def test_every_tool_charges_through_one_ledger() -> None:
    adapter = StreetGeolocationAdapter()
    adapter_tool_names = [t.name for t in adapter.tools()]
    session_tool_names = [t.name for t in GeoSession.tool_schemas()]

    expected_11 = {
        "look",
        "pan",
        "zoom",
        "move",
        "place_pin",
        "view_map",
        "list_pins",
        "clear_pins",
        "measure",
        "reverse_geocode",
        "submit_guess",
    }
    assert len(adapter_tool_names) == 11
    assert set(adapter_tool_names) == expected_11
    assert GeoSession.tool_schemas() == GEO_TOOLS
    assert session_tool_names == adapter_tool_names
    assert GeoSession.ledger_dispatch_keys() == expected_11
    assert set(TOOL_LEDGER_POLICY.keys()) == expected_11

    session = GeoSession(_make_paris_task())
    assert set(session._dispatch.keys()) == expected_11

    # Invoke every one of the 11 tools through GeoSession.apply and assert ledger records all 11.
    calls: list[tuple[str, dict[str, Any]]] = [
        ("look", {"heading_deg": 90.0, "pitch_deg": 5.0, "fov_deg": 80.0}),
        ("pan", {"delta_deg": 45.0}),
        ("zoom", {"fov_deg": 40.0}),
        ("move", {"direction": "forward", "meters": 10.0}),
        ("place_pin", {"lat": 48.85, "lon": 2.35, "label": "Paris?", "span_deg": 7.0}),
        ("view_map", {"lat": 48.85, "lon": 2.35, "span_deg": 10.0}),
        ("list_pins", {}),
        ("clear_pins", {}),
        ("measure", {"lat_a": 48.8566, "lon_a": 2.3522, "lat_b": 51.5074, "lon_b": -0.1278}),
        ("reverse_geocode", {"lat": 48.8566, "lon": 2.3522}),
        ("submit_guess", {"lat": 48.8566, "lon": 2.3522, "country": "France", "confidence": 0.9}),
    ]
    for name, args in calls:
        res = session.apply(name, args)
        assert res.ok is True, f"tool {name} failed: {res.feedback}"

    assert set(session.ledger.tool_counts.keys()) == expected_11
    assert all(session.ledger.tool_counts[t] == 1 for t in expected_11)
    assert len(session.ledger.events) == 11
    assert [ev["tool"] for ev in session.ledger.events] == [c[0] for c in calls]

    # Exact charge counts: 3 looks (look+pan+zoom), 1 move, 1 pin, 1 map; free tools recorded at 0 cost.
    assert session.ledger.n_looks == 3
    assert session.ledger.n_moves == 1
    assert session.ledger.n_pins == 1
    assert session.ledger.n_maps == 1
    assert session.ledger.n_free_measure_calls == 1
    expected_cost = 0.01 * 3 + 0.01 * 1 + 0.02 * 1 + 0.05 * 1
    assert session.ledger.total_cost == pytest.approx(expected_cost)

    # Post-terminal call is refused cleanly and does not mutate reward or cost.
    after = session.apply("look", {"heading_deg": 0.0})
    assert after.done is True and after.ok is False
    assert session.ledger.n_looks == 3


def test_measure_24_free_then_charged_as_map() -> None:
    session = GeoSession(_make_paris_task(), max_steps=24, max_free_calls=24)
    args = {"lat_a": 48.8566, "lon_a": 2.3522, "lat_b": 35.6762, "lon_b": 139.6503}

    for i in range(24):
        res = session.apply("measure", args)
        assert res.ok is True
        assert res.metadata["charged"] is False
        assert session.ledger.n_maps == 0
        assert session.ledger.n_free_measure_calls == i + 1
        assert session.ledger.total_cost == 0.0
        assert "Free-tool budget spent" not in res.feedback

    # 25th call must charge n_maps (+1) and cost +0.01!
    res25 = session.apply("measure", args)
    assert res25.ok is True
    assert res25.metadata["charged"] is True
    assert "Free-tool budget spent; this now costs." in res25.feedback
    assert session.ledger.n_free_measure_calls == 24
    assert session.ledger.n_maps == 1
    assert session.ledger.total_cost == pytest.approx(0.01)

    # 26th call charges n_maps again (+1 -> 2).
    res26 = session.apply("measure", args)
    assert res26.metadata["charged"] is True
    assert session.ledger.n_maps == 2
    assert session.ledger.total_cost == pytest.approx(0.02)
    assert session.ledger.tool_counts["measure"] == 26


# --- 2. All 11 tools execution, EXIF stripping, and navigation -------------------------------


def test_all_11_tools_execution_exif_stripping_and_movement() -> None:
    session = GeoSession(_make_paris_task())

    init = session.initial_observation()
    assert init.image_kind == "view" and init.media is not None
    assert b"EXIF_SECRET" not in init.media.data
    assert len(Image.open(io.BytesIO(init.media.data)).getexif()) == 0

    # look / pan / zoom
    r_look = session.apply("look", {"heading_deg": 350.0, "pitch_deg": -10.0, "fov_deg": 75.0})
    assert r_look.media is not None and b"EXIF_SECRET" not in r_look.media.data
    assert session.heading_deg == pytest.approx(350.0)
    assert session.pitch_deg == pytest.approx(-10.0)
    assert session.fov_deg == pytest.approx(75.0)

    r_pan = session.apply("pan", {"delta_deg": 25.0})
    assert session.heading_deg == pytest.approx(15.0)
    assert r_pan.media is not None and b"EXIF_SECRET" not in r_pan.media.data

    r_zoom = session.apply("zoom", {"fov_deg": 30.0})
    assert session.fov_deg == pytest.approx(30.0)
    assert r_zoom.media is not None and b"EXIF_SECRET" not in r_zoom.media.data

    # move forward from frame 1 -> frame 2 (~10 m), then hit dead end forward, then move backward
    r_fwd = session.apply("move", {"direction": "forward", "meters": 10.0})
    assert session.frame_index == 2
    assert session.total_moved_meters > 5.0
    assert r_fwd.media is not None and b"EXIF_SECRET" not in r_fwd.media.data

    r_dead = session.apply("move", {"direction": "forward", "meters": 10.0})
    assert session.frame_index == 2
    assert "road ends here" in r_dead.feedback

    r_back = session.apply("move", {"direction": "backward", "meters": 25.0})
    assert session.frame_index == 0
    assert r_back.metadata["moved_meters"] > 15.0

    # place_pin, list_pins, view_map, clear_pins
    r_pin = session.apply("place_pin", {"lat": 48.8566, "lon": 2.3522, "label": "Eiffel", "span_deg": 8.0})
    assert r_pin.image_kind == "map" and r_pin.media is not None
    assert "France" in r_pin.feedback
    assert r_pin.metadata["reveal_truth"] is False

    r_list = session.apply("list_pins")
    assert "48.8566, 2.3522" in r_list.feedback

    r_map = session.apply("view_map", {"lat": 48.8566, "lon": 2.3522, "span_deg": 6.0})
    assert r_map.image_kind == "map" and r_map.media is not None
    assert "France" in r_map.feedback
    assert r_map.metadata["reveal_truth"] is False

    r_clear = session.apply("clear_pins")
    assert r_clear.feedback == "Pins cleared."
    assert session.apply("list_pins").feedback == "No pins placed yet."

    # reverse_geocode
    r_rg = session.apply("reverse_geocode", {"lat": 35.6762, "lon": 139.6503})
    assert "Japan" in r_rg.feedback and "Tokyo" in r_rg.feedback

    # submit_guess -> terminal
    r_fin = session.apply(
        "submit_guess",
        {"lat": 48.8566, "lon": 2.3522, "country": "France", "confidence": 0.95, "reasoning": "Paris signs"},
    )
    assert r_fin.done is True
    assert r_fin.decision is not None
    assert r_fin.decision.status is Status.PASSED
    assert r_fin.decision.score == pytest.approx(r_fin.reward)
    assert r_fin.geo_replay is not None
    assert r_fin.geo_replay["country_hit"] is True
    assert r_fin.geo_replay["region_hit"] is True
    assert r_fin.geo_replay["minimap"]["reveal_truth"] is True
    assert r_fin.geo_replay["minimap"]["width"] == MAP_WIDTH
    assert r_fin.geo_replay["minimap"]["height"] == MAP_HEIGHT


# --- 3. Pillow minimap rendering & critical truth-reveal security gate -----------------------


def test_pillow_minimap_dimensions_labels_and_truth_gate() -> None:
    pins = [(48.8566, 2.3522)]
    truth = (52.5200, 13.4050)

    # 1. Exact dimensions 1020x390 and deterministic bytes.
    png_no_truth = render_map_png(pins, focus=(48.8566, 2.3522), span_deg=10.0, truth=None, reveal_truth=False)
    png_no_truth_2 = render_map_png(pins, focus=(48.8566, 2.3522), span_deg=10.0, truth=None, reveal_truth=False)
    assert png_no_truth == png_no_truth_2
    img_hidden = Image.open(io.BytesIO(png_no_truth))
    assert img_hidden.size == (1020, 390)

    # 2. CRITICAL SECURITY: passing truth with reveal_truth=False MUST yield byte-identical output
    #    with ZERO green truth marker pixels!
    png_blocked_truth = render_map_png(
        pins, focus=(48.8566, 2.3522), span_deg=10.0, truth=truth, reveal_truth=False
    )
    assert png_blocked_truth == png_no_truth
    assert _count_color_pixels(img_hidden, _TRUTH) == 0

    # 3. With reveal_truth=True (post-terminal ONLY), green truth marker IS drawn on both panels!
    png_revealed = render_map_png(
        pins, focus=(50.5, 8.0), span_deg=10.0, truth=truth, reveal_truth=True
    )
    img_revealed = Image.open(io.BytesIO(png_revealed))
    assert img_revealed.size == (1020, 390)
    assert _count_color_pixels(img_revealed, _TRUTH) > 100

    # 4. Active session place_pin / view_map NEVER draw truth pixels; terminal submit_guess DOES!
    session = GeoSession(_make_paris_task())
    pin_res = session.apply("place_pin", {"lat": 48.0, "lon": 2.0, "span_deg": 8.0})
    assert pin_res.media is not None
    assert _count_color_pixels(Image.open(io.BytesIO(pin_res.media.data)), _TRUTH) == 0

    map_res = session.apply("view_map", {"lat": 48.8566, "lon": 2.3522, "span_deg": 8.0})
    assert map_res.media is not None
    assert _count_color_pixels(Image.open(io.BytesIO(map_res.media.data)), _TRUTH) == 0

    fin_res = session.apply("submit_guess", {"lat": 48.0, "lon": 2.0})
    assert fin_res.media is not None
    assert _count_color_pixels(Image.open(io.BytesIO(fin_res.media.data)), _TRUTH) > 100

    # 5. Country labels render in (4, 20] span and not above 20 deg.
    img_with_labels = render_map(pins, focus=(48.8566, 2.3522), span_deg=12.0, reveal_truth=False)
    img_wide = render_map(pins, focus=(48.8566, 2.3522), span_deg=25.0, reveal_truth=False)
    assert img_with_labels.size == (1020, 390) and img_wide.size == (1020, 390)
    assert img_with_labels.tobytes() != img_wide.tobytes()


# --- 4. Natural Earth geodata + offshore task-label fallback ---------------------------------


def test_natural_earth_geodata_and_offshore_task_label_fallback() -> None:
    assert GEODATA_VERSION == "natural-earth-110m+50m/2024.1"
    assert len(country_features()) == 177
    assert len(city_records()) == 1251

    source_md = (GEO_DIR / "SOURCE.md").read_text(encoding="utf-8")
    assert "public domain" in source_md.lower()
    assert GEODATA_VERSION in source_md
    assert hashlib.sha256(COUNTRIES_FILE.read_bytes()).hexdigest() in source_md
    assert hashlib.sha256(CITIES_FILE.read_bytes()).hexdigest() in source_md

    paris = locate(48.8566, 2.3522)
    assert paris.country == "France"
    assert paris.continent == "Europe"
    assert paris.subregion == "Western Europe"
    assert paris.nearest_city == "Paris"
    assert paris.city_distance_km < 5.0

    tokyo = locate(35.6762, 139.6503)
    assert tokyo.country == "Japan"
    assert tokyo.subregion == "Eastern Asia"
    assert country_of(35.6762, 139.6503) == "Japan"
    assert "Japan" in reverse_geocode(35.6762, 139.6503)

    # Offshore point where NE-110m resolves None (a few km off Tokyo Bay / Chiba coast):
    offshore_lat, offshore_lon = 35.10, 140.50
    raw_offshore = locate(offshore_lat, offshore_lon)
    assert raw_offshore.country is None
    assert "open water" in reverse_geocode(offshore_lat, offshore_lon)

    # Ported upstream offshore caveat: sealed task's `country` label wins over NE-110m None!
    resolved = resolve_truth_place(offshore_lat, offshore_lon, task_country="Japan")
    assert resolved.country == "Japan"
    assert resolved.continent == "Asia"
    assert resolved.subregion == "Eastern Asia"

    scored = score_geoguessr(
        35.6762,
        139.6503,
        offshore_lat,
        offshore_lon,
        task_country="Japan",
        render_reveal_map=False,
    )
    assert scored.truth_country == "Japan"
    assert scored.country_hit is True
    assert scored.region_hit is True


# --- 5. Continuous reward, R-8 binding defaults, & verifier ----------------------------------


def test_reward_formulas_r8_binding_defaults_and_verifier() -> None:
    assert DEFAULT_REWARD_SHAPE == "mixture"
    assert DEFAULT_COST_MODE == "multiply"

    # Exact formula checks at 1000 km:
    km = 1000.0
    short = math.exp(-km / 1492.7)
    mix = 0.5 * short + 0.5 * math.exp(-km / 5000.0)
    assert distance_score(km, shape="geoguessr") == pytest.approx(short)
    assert distance_score(km, shape="mixture") == pytest.approx(mix)
    assert distance_score(km) == pytest.approx(mix)  # mixture is default

    # Action cost formula & multiply cap at 0.5:
    c = action_cost(n_looks=3, n_maps=2, n_pins=4, n_moves=2)
    assert c == pytest.approx(0.01 * 3 + 0.01 * 2 + 0.02 * 4 + 0.05 * 2)

    r_mult = compute_reward(km, cost=c, country_hit=True, region_hit=True, hierarchical=True)
    expected_score = min(1.0, mix + 0.15 + 0.10)
    assert r_mult == pytest.approx(expected_score * (1.0 - c))

    # Cost clamp at 0.5 under multiply:
    r_clamped = compute_reward(0.0, cost=0.95, hierarchical=False, shape="geoguessr", cost_mode="multiply")
    assert r_clamped == pytest.approx(0.5)

    # R-8 proof: wrong-continent misses (8,000 km vs 14,000 km) with cost=0.13:
    # `geoguessr + subtract` collapses BOTH to 0.0 (zero GRPO variance!),
    # whereas binding default `mixture + multiply` preserves strict positive ordering!
    sub_8k = compute_reward(8000.0, cost=0.13, hierarchical=False, shape="geoguessr", cost_mode="subtract")
    sub_14k = compute_reward(14000.0, cost=0.13, hierarchical=False, shape="geoguessr", cost_mode="subtract")
    assert sub_8k == 0.0 and sub_14k == 0.0

    mix_8k = compute_reward(8000.0, cost=0.13, hierarchical=False)
    mix_14k = compute_reward(14000.0, cost=0.13, hierarchical=False)
    assert mix_8k > mix_14k > 0.0

    # street_geolocation_verifier + binary v2 reward_for + continuous weighted_block integration:
    from dataclasses import replace

    from fi.alk.harness.ors_adapter import weighted_block
    from fi.alk.harness.reward_weighting import WEIGHTED_REWARD_DEFINITION, scored_reward

    assert street_geolocation_verifier.verifier_id == "street_geolocation_haversine.v1"
    rec_good = PredictionRecord(
        task="t1",
        family="street_geolocation",
        language=None,
        script=None,
        answer="48.8566, 2.3522",
        kind="latlon",
        reference={"lat": 48.8566, "lon": 2.3522, "country": "France"},
        metadata={"n_looks": 2, "n_pins": 1},  # cost = 0.04
    )
    dec_good = street_geolocation_verifier(rec_good)
    assert dec_good.status is Status.PASSED
    assert dec_good.score == pytest.approx(1.0 * (1.0 - 0.04))
    assert dec_good.score_verifier == "street_geolocation_haversine.v1"
    assert reward_for(dec_good) == 1.0
    assert weighted_block(
        WEIGHTED_REWARD_DEFINITION,
        replace(dec_good, provenance={**(dec_good.provenance or {}), "split": "train"}),
    ) == scored_reward(
        passed=True, score=dec_good.score, verifier="street_geolocation_haversine.v1"
    )

    rec_far = PredictionRecord(
        task="t2",
        family="street_geolocation",
        language=None,
        script=None,
        answer="35.6762, 139.6503",
        kind="latlon",
        reference={"lat": 48.8566, "lon": 2.3522, "country": "France"},
        metadata={"n_looks": 1},
    )
    dec_far = street_geolocation_verifier(rec_far)
    assert dec_far.status is Status.FAILED
    assert dec_far.score is not None and 0.0 < dec_far.score < 0.2
    assert reward_for(dec_far) == 0.0
    assert weighted_block(
        WEIGHTED_REWARD_DEFINITION,
        replace(dec_far, provenance={**(dec_far.provenance or {}), "split": "train"}),
    ) == scored_reward(
        passed=False, score=dec_far.score, verifier="street_geolocation_haversine.v1"
    )

    rec_bad_pred = PredictionRecord(
        task="t3",
        family="street_geolocation",
        language=None,
        script=None,
        answer="not coordinates",
        kind="latlon",
        reference={"lat": 48.8566, "lon": 2.3522},
    )
    dec_bad_pred = street_geolocation_verifier(rec_bad_pred)
    assert dec_bad_pred.status is Status.FAILED and dec_bad_pred.score == 0.0

    rec_bad_ref = PredictionRecord(
        task="t4",
        family="street_geolocation",
        language=None,
        script=None,
        answer="48.8566, 2.3522",
        kind="latlon",
        reference=None,
    )
    dec_bad_ref = street_geolocation_verifier(rec_bad_ref)
    assert dec_bad_ref.status is Status.ERRORED and dec_bad_ref.score is None
    assert reward_for(dec_bad_ref) is None


# --- 6. hide_task_identity & mandatory CC BY-SA 4.0 credit line ------------------------------


def test_hide_task_identity_strips_mid_episode_and_renders_credit_at_terminal() -> None:
    task = _make_paris_task()
    session = GeoSession(task, hide_task_identity=True)

    forbidden_tokens = (
        "SECRET_MAPPER_PARIS_77",
        "secret-uid-9991",
        "secret-task-paris-001",
        "secret-seq-paris-001",
    )

    # Opening observation + non-terminal steps MUST NOT leak attribution or task identity!
    non_terminal = [
        session.initial_observation(),
        session.apply("look", {"heading_deg": 45.0}),
        session.apply("place_pin", {"lat": 48.0, "lon": 2.0}),
        session.apply("view_map", {"lat": 48.0, "lon": 2.0}),
        session.apply("list_pins"),
        session.apply("measure", {"lat_a": 0.0, "lon_a": 0.0, "lat_b": 1.0, "lon_b": 1.0}),
        session.apply("reverse_geocode", {"lat": 48.8566, "lon": 2.3522}),
    ]
    for obs in non_terminal:
        assert obs.done is False
        assert "attribution" not in obs.metadata
        assert "credit_line" not in obs.metadata
        assert "task_id" not in obs.metadata
        assert "sequence_id" not in obs.metadata
        blob = obs.feedback + json.dumps(obs.metadata)
        for secret in forbidden_tokens:
            assert secret not in blob, f"leaked {secret!r} in non-terminal step {obs.tool}"

    # Terminal submit_guess MUST restore attribution AND render mandatory CC BY-SA 4.0 credit line!
    term = session.apply("submit_guess", {"lat": 48.8566, "lon": 2.3522})
    assert term.done is True
    assert "Mapillary" in term.feedback
    assert "CC BY-SA 4.0" in term.feedback
    assert "SECRET_MAPPER_PARIS_77" in term.feedback
    assert term.metadata["attribution"]["creator_username"] == "SECRET_MAPPER_PARIS_77"
    assert term.metadata["attribution"]["licence"] == "CC-BY-SA-4.0"
    assert term.metadata["attribution"]["source"] == "Mapillary"
    assert "Mapillary" in term.metadata["credit_line"]
    assert "CC BY-SA 4.0" in term.metadata["credit_line"]

    assert term.geo_replay is not None
    replay_attr = term.geo_replay["attribution"]
    assert replay_attr["creator_username"] == "SECRET_MAPPER_PARIS_77"
    assert replay_attr["licence"] == "CC-BY-SA-4.0"
    assert "Mapillary" in replay_attr["credit_line"]
    assert "CC BY-SA 4.0" in replay_attr["credit_line"]


# --- 7. seal_street_geolocation.py --offline-fixture round-trip (zero network) ---------------


def test_seal_street_geolocation_offline_fixture_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _no_network(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("network access is strictly forbidden in --offline-fixture tests")

    monkeypatch.setattr(urllib.request, "urlopen", _no_network)
    monkeypatch.setattr(socket, "create_connection", _no_network)

    sealer = _load_sealer_module()
    # P2-7: live Mapillary SEARCH_FIELDS must include `creator` so --per-creator cap functions.
    assert "creator" in sealer.SEARCH_FIELDS.split(",")
    out_dir = tmp_path / "sealed_geo"
    rc = sealer.main(
        [
            "--offline-fixture",
            "--out",
            str(out_dir),
            "--target-tasks",
            "10",
            "--frames-per-task",
            "4",
            "--per-country",
            "2",
            "--per-creator",
            "3",
            "--eval-count",
            "2",
            "--seed",
            "11",
        ]
    )
    assert rc == 0

    # Verify sealed corpus suite passes hosted CC-BY-SA-4.0 verification & real SPDX hash.
    suite, doc, blind = load_corpus_suite(out_dir / "suite", verify_hosted_license=True)
    assert suite.corpus.license.spdx == "CC-BY-SA-4.0"
    assert suite.corpus.license.text_sha256 == license_text_sha256("CC-BY-SA-4.0")
    assert suite.corpus.cost_mode == "multiply"
    assert suite.corpus.hide_task_identity is True
    assert suite.corpus.verifier_id == street_geolocation_verifier.verifier_id
    assert len(blind) >= 1
    assert sum(g.count for g in doc.groups) == 10

    # Verify tasks.jsonl per-frame SHA-256, caps, and >= 1.0 km train/eval isolation.
    tasks = [json.loads(line) for line in (out_dir / "tasks.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(tasks) == 10
    country_counts: dict[str, int] = {}
    creator_counts: dict[str, int] = {}
    train_pts: list[tuple[float, float]] = []
    eval_pts: list[tuple[float, float]] = []
    for t in tasks:
        assert len(t["frames"]) == 4
        assert len(t["meta"]["sha256"]) == 4
        assert t["meta"]["offline_ready"] is True
        country_counts[t["country"]] = country_counts.get(t["country"], 0) + 1
        cid = t["attribution"]["creator_id"]
        creator_counts[cid] = creator_counts.get(cid, 0) + 1
        sf = t["frames"][t["start_frame"]]
        pt = (sf["lat"], sf["lon"])
        if t["split"] == "train":
            train_pts.append(pt)
        else:
            eval_pts.append(pt)
    assert max(country_counts.values()) <= 2
    assert max(creator_counts.values()) <= 3
    assert len(train_pts) == 8 and len(eval_pts) == 2
    for tr_lat, tr_lon in train_pts:
        for ev_lat, ev_lon in eval_pts:
            assert haversine_km(tr_lat, tr_lon, ev_lat, ev_lon) >= MIN_TRAIN_EVAL_DISTANCE_KM

    # Verify ATTRIBUTION.md has CC BY-SA 4.0 share-alike + Mapillary + Natural Earth.
    attr_md = (out_dir / "ATTRIBUTION.md").read_text(encoding="utf-8")
    assert "CC BY-SA 4.0" in attr_md
    assert "Share-Alike" in attr_md or "share-alike" in attr_md.lower()
    assert "Mapillary" in attr_md
    assert GEODATA_VERSION in attr_md

    # Verify manifest.sha256 matches every file on disk.
    manifest_lines = [
        line for line in (out_dir / "manifest.sha256").read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    assert len(manifest_lines) >= 6
    for line in manifest_lines:
        digest, rel = line.split("  ", 1)
        assert hashlib.sha256((out_dir / rel).read_bytes()).hexdigest() == digest

    # Verify assign_splits_with_buffer drops train tasks within 1.0 km of eval tasks!
    close_tasks = [
        {
            "sequence_id": "s-a",
            "start_frame": 0,
            "frames": [{"image_id": "a", "lat": 48.8566, "lon": 2.3522}],
            "country": "France",
        },
        {
            "sequence_id": "s-b",
            "start_frame": 0,
            "frames": [{"image_id": "b", "lat": 48.8570, "lon": 2.3522}],  # ~44 m from s-a!
            "country": "France",
        },
        {
            "sequence_id": "s-c",
            "start_frame": 0,
            "frames": [{"image_id": "c", "lat": 35.6762, "lon": 139.6503}],  # Tokyo (~9,700 km)
            "country": "Japan",
        },
    ]
    buffered = sealer.assign_splits_with_buffer(close_tasks, eval_count=1, min_buffer_km=1.0, seed=0)
    b_train = [t for t in buffered if t["split"] == "train"]
    b_eval = [t for t in buffered if t["split"] == "test"]
    for tr in b_train:
        for ev in b_eval:
            assert (
                haversine_km(
                    tr["frames"][0]["lat"],
                    tr["frames"][0]["lon"],
                    ev["frames"][0]["lat"],
                    ev["frames"][0]["lon"],
                )
                >= 1.0
            )

    # Verify StreetGeolocationAdapter.create_session plays an episode from sealed shard!
    from fi.alk.harness.corpora.index import ShardReader
    import gzip

    shard_gz = next((out_dir / "shards").glob("*.sqlite.gz"))
    shard_db = tmp_path / "unpacked.sqlite"
    shard_db.write_bytes(gzip.decompress(shard_gz.read_bytes()))
    reader = ShardReader(shard_db)
    indexed_task = reader.read_task(0)
    indexed_answer = reader.read_answer(0)

    adapter = StreetGeolocationAdapter()
    first_pano = next((out_dir / "panos").glob("*.jpg")).read_bytes()
    bound_session = adapter.create_session(indexed_task, first_pano, reference=indexed_answer.reference)
    step1 = bound_session.apply("look", {"heading_deg": 180.0})
    assert step1.ok is True and step1.media is not None
    step2 = bound_session.apply("move", {"direction": "forward", "meters": 10.0})
    assert step2.ok is True
    fin = bound_session.apply(
        "submit_guess",
        {"lat": indexed_answer.reference["lat"], "lon": indexed_answer.reference["lon"]},
    )
    assert fin.done is True and fin.decision is not None and fin.decision.status is Status.PASSED


# --- 8. Zero matplotlib, zero Overpass, zero network in serve modules ------------------------


def test_zero_matplotlib_zero_overpass_zero_network_in_serve_modules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    serve_files = (
        CORPORA_DIR / "geo_places.py",
        CORPORA_DIR / "geo_map.py",
        CORPORA_DIR / "geo_session.py",
        CORPORA_DIR / "adapters" / "street_geolocation.py",
    )
    forbidden_imports = {"matplotlib", "urllib", "requests", "httpx", "aiohttp", "socket"}
    for path in serve_files:
        src = path.read_text(encoding="utf-8")
        # Ignore comments/docstrings when scanning for Overpass URLs/endpoints, and assert no Overpass endpoint string.
        assert "overpass-api" not in src.lower(), f"Overpass API reference found in {path}"
        tree = ast.parse(src, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root_pkg = alias.name.split(".", 1)[0]
                    assert root_pkg not in forbidden_imports, f"forbidden import {alias.name!r} in {path}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                root_pkg = node.module.split(".", 1)[0]
                assert root_pkg not in forbidden_imports, f"forbidden import from {node.module!r} in {path}"

    # Runtime check: full episode runs with socket & urllib completely blocked.
    def _fail_net(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("serve-time GeoGuesser attempted a network call")

    monkeypatch.setattr(urllib.request, "urlopen", _fail_net)
    monkeypatch.setattr(socket, "create_connection", _fail_net)

    session = GeoSession(_make_paris_task())
    session.initial_observation()
    session.apply("look", {"heading_deg": 0.0})
    session.apply("place_pin", {"lat": 48.8566, "lon": 2.3522, "span_deg": 0.1})
    session.apply("view_map", {"lat": 48.8566, "lon": 2.3522, "span_deg": 0.05})
    session.apply("reverse_geocode", {"lat": 48.8566, "lon": 2.3522})
    fin = session.apply("submit_guess", {"lat": 48.8566, "lon": 2.3522})
    assert fin.done is True and fin.reward is not None and fin.reward > 0.9


# --- 9. Gate G2 transport-level tests: served _CorpusDoor + GeoSession + P2-8 robustness -----


def test_served_corpus_door_routes_all_11_tools_through_geo_session_and_grades(
    tmp_path: Path,
) -> None:
    """G2-P1-1: CorpusReleases binds GeoSession per episode, routes all 11 tools through one
    ledger, handles default pitch/fov on look, and auto-resolves street_geolocation_haversine.v1.
    """
    from fi.alk.harness.corpora import CorpusAccess, CorpusReleases
    from fi.alk.harness.world_door import ToolCall

    sealer = _load_sealer_module()
    out_dir = tmp_path / "sealed_geo_served"
    rc = sealer.main(
        [
            "--offline-fixture",
            "--out",
            str(out_dir),
            "--target-tasks",
            "6",
            "--frames-per-task",
            "2",
            "--per-country",
            "2",
            "--per-creator",
            "3",
            "--eval-count",
            "2",
            "--seed",
            "17",
        ]
    )
    assert rc == 0

    # Stage served root combining sources/*.parquet + shards/*.sqlite.gz.
    served_root = tmp_path / "served_root"
    served_root.mkdir()
    for p in (out_dir / "sources").glob("*.parquet"):
        (served_root / p.name).write_bytes(p.read_bytes())
    (served_root / "shards").mkdir()
    for p in (out_dir / "shards").glob("*.sqlite.gz"):
        (served_root / "shards" / p.name).write_bytes(p.read_bytes())

    # Construct CorpusReleases WITHOUT explicit verifier -> must auto-resolve street_geolocation_haversine.v1!
    env_name = json.loads((out_dir / "environment" / "release.json").read_text(encoding="utf-8"))["name"]
    releases = CorpusReleases(
        [(out_dir / "environment", out_dir / "suite")],
        access=CorpusAccess(root=served_root),
        verify_hosted_license=True,
    )
    try:
        ep = releases.open_episode(env_name, split="test", index=0, task=None)
        door = ep.door
        assert door.geo_session is not None

        # Read the sealed truth only from tasks.jsonl so the test can submit an accurate guess.
        tasks_by_key = {
            t["task_id"]: t
            for t in (
                json.loads(line)
                for line in (out_dir / "tasks.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            )
        }
        true_task = tasks_by_key[door.task.row_key]
        sf = true_task["frames"][true_task["start_frame"]]
        true_lat, true_lon = float(sf["lat"]), float(sf["lon"])

        # Drive ALL 11 tools through the REAL served door (including schema-minimal `look {"heading_deg": 90}`!).
        all_11_calls: list[tuple[str, dict[str, Any]]] = [
            ("look", {"heading_deg": 90}),
            ("pan", {"delta_deg": 30.0}),
            ("zoom", {"fov_deg": 60.0}),
            ("move", {"direction": "forward", "meters": 10.0}),
            ("place_pin", {"lat": true_lat, "lon": true_lon, "label": "cand"}),
            ("view_map", {"lat": true_lat, "lon": true_lon}),
            ("list_pins", {}),
            ("clear_pins", {}),
            ("measure", {"lat_a": true_lat, "lon_a": true_lon, "lat_b": 0.0, "lon_b": 0.0}),
            ("reverse_geocode", {"lat": true_lat, "lon": true_lon}),
            ("submit_guess", {"lat": true_lat, "lon": true_lon}),
        ]
        for idx, (tool_name, args) in enumerate(all_11_calls):
            # Alternate ToolCall and (tool_name, args) signatures.
            if idx % 2 == 0:
                outcome = door.enter(
                    ToolCall(
                        action=f"corpus.{tool_name}",
                        name=tool_name,
                        tool=tool_name,
                        arguments=args,
                    )
                )
            else:
                outcome = door.enter(tool_name, args)
            assert outcome.outcome == "committed", f"{tool_name} refused: {outcome}"
            assert outcome.status == 200

        # Verify ONE ledger recorded all 11 tools with exact cost charges.
        ledger = door.geo_session.ledger
        assert set(ledger.tool_counts.keys()) == {name for name, _ in all_11_calls}
        assert ledger.n_looks == 3  # look + pan + zoom
        assert ledger.n_moves == 1
        assert ledger.n_pins == 1
        assert ledger.n_maps == 1
        assert ledger.n_free_measure_calls == 1
        expected_cost = 0.01 * 3 + 0.01 * 1 + 0.02 * 1 + 0.05 * 1
        assert ledger.total_cost == pytest.approx(expected_cost)

        # Post-terminal call on door must be refused without mutating ledger cost.
        post_out = door.enter("look", {"heading_deg": 0})
        assert post_out.outcome == "refused"
        assert ledger.n_looks == 3

        # Grade WITHOUT setting ep.set_answer -> must read submit_guess + cost ledger + auto-resolved verifier!
        decision = releases.grade(ep)
        assert decision.status is Status.PASSED
        assert decision.provenance["verifier"] == "street_geolocation_haversine.v1"
        assert decision.score is not None
        # Exact location with multiply cost_mode -> 1.0 * (1.0 - expected_cost).
        from dataclasses import replace

        from fi.alk.harness.ors_adapter import weighted_block
        from fi.alk.harness.reward_weighting import (
            TRAIN_ONLY,
            WEIGHTED_REWARD_DEFINITION,
            scored_reward,
        )

        assert decision.score == pytest.approx(1.0 * (1.0 - expected_cost))
        assert decision.score_verifier == "street_geolocation_haversine.v1"
        assert reward_for(decision) == 1.0
        # Test split stays train_only; train split delivers continuous scored_reward.
        assert weighted_block(WEIGHTED_REWARD_DEFINITION, decision) == {
            "definition": WEIGHTED_REWARD_DEFINITION,
            "value": None,
            "reason": TRAIN_ONLY,
        }
        assert weighted_block(
            WEIGHTED_REWARD_DEFINITION,
            replace(decision, provenance={**(decision.provenance or {}), "split": "train"}),
        ) == scored_reward(
            passed=True, score=decision.score, verifier="street_geolocation_haversine.v1"
        )
        assert "attribution" in decision.provenance
        ep.close()
    finally:
        releases.close()


def test_geo_session_robustness_rejects_bad_args_without_charging() -> None:
    """P2-8: GeoSession.apply catches KeyError/ValueError/TypeError and rejects NaN/inf/negative
    span/fov/meters BEFORE charging the ledger.
    """
    session = GeoSession(_make_paris_task())

    bad_calls: list[tuple[str, dict[str, Any]]] = [
        ("look", {}),  # missing heading_deg (KeyError)
        ("look", {"heading_deg": float("nan")}),
        ("look", {"heading_deg": float("inf")}),
        ("look", {"heading_deg": 90.0, "fov_deg": -10.0}),
        ("look", {"heading_deg": 90.0, "fov_deg": 0.0}),
        ("zoom", {"fov_deg": -5.0}),
        ("zoom", {"fov_deg": float("nan")}),
        ("move", {"direction": "forward", "meters": -10.0}),
        ("move", {"direction": "forward", "meters": float("inf")}),
        ("move", {"direction": "sideways"}),
        ("place_pin", {"lat": 48.8, "lon": 2.3, "span_deg": -1.0}),
        ("place_pin", {"lat": 48.8, "lon": 2.3, "span_deg": float("nan")}),
        ("place_pin", {"lat": float("nan"), "lon": 2.3}),
        ("view_map", {"lat": 48.8, "lon": 2.3, "span_deg": 0.0}),
        ("view_map", {"lat": 95.0, "lon": 2.3}),
        ("measure", {"lat_a": float("nan"), "lon_a": 0.0, "lat_b": 1.0, "lon_b": 1.0}),
        ("reverse_geocode", {"lat": True, "lon": 0.0}),  # bool rejected
        ("submit_guess", {"lat": float("inf"), "lon": 0.0}),
        ("nonexistent_tool", {}),
    ]
    for tool_name, args in bad_calls:
        res = session.apply(tool_name, args)
        assert res.ok is False, f"{tool_name}({args}) should have failed"
        assert res.error is not None and len(res.error) > 0

    # Zero ledger charges incurred by any rejected call!
    assert session.ledger.charged_steps == 0
    assert session.ledger.total_cost == 0.0
    assert session.ledger.n_free_measure_calls == 0
    assert session.submitted is False

