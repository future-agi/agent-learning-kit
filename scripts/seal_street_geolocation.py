#!/usr/bin/env python3
# Portions adapted from FineEnvs 03-geoguesser (BSD-3-Clause); see ALK/NOTICE.
"""Three-stage Mapillary Graph API sealing pipeline for the Street Geolocation corpus.

Stages (Mapillary Graph API only — zero vector tiles, zero Overpass):
1. **Harvest sequences:** Probe ``/images`` around deterministic seed points from bundled
   Natural Earth populated places (``ne_50m_populated_places.geojson``) for spherical
   360-degree panoramas.
2. **Sample & fetch frames:** Apply OSV-5M local density weighting (``density ** -0.75``) with
   ``--per-country`` and ``--per-creator`` caps before fetching sequence frames
   (``id,geometry,computed_geometry,compass_angle,captured_at,is_pano,camera_type,
   quality_score,creator,make,model,width,height``) and mirroring JPEGs with per-frame SHA-256.
3. **Isolate & seal:** Split into ``train`` / ``test`` with zero shared ``sequence_id`` and a
   >= 1.0 km Haversine buffer enforced via ``StreetGeolocationAdapter.check_isolation``, write
   Parquet sources, index SQLite shards, seal ``environment/`` + ``suite/`` under
   ``CC-BY-SA-4.0``, and emit ``ATTRIBUTION.md`` (with share-alike notice) + ``manifest.sha256``.

Usage:
    # Deterministic offline CI / local fixture round-trip (zero network calls):
    python scripts/seal_street_geolocation.py --offline-fixture --out dist/street_geolocation_fixture

    # Full VM-3 Mapillary Graph API sealing (requires MAPILLARY_API_KEY_TRAIN or MAPILLARY_API_KEY):
    python scripts/seal_street_geolocation.py --out dist/street_geolocation \\
        --target-tasks 2000 --frames-per-task 24 --per-country 60 --per-creator 25
"""

from __future__ import annotations

import argparse
import collections
import concurrent.futures
import hashlib
import io
import json
import logging
import os
import random
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

# Ensure local checkout `src/` is importable when run directly as a script.
_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_DIR = _REPO_ROOT / "src"
if _SRC_DIR.is_dir() and str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from PIL import Image, ImageDraw  # noqa: E402

from fi.alk.harness.corpora.__main__ import _write_minimal_corpus_environment  # noqa: E402
from fi.alk.harness.corpora.adapters.street_geolocation import (  # noqa: E402
    MIN_TRAIN_EVAL_DISTANCE_KM,
    StreetGeolocationAdapter,
)
from fi.alk.harness.corpora.geo_places import (  # noqa: E402
    GEODATA_VERSION,
    city_records,
    country_of,
    haversine_km,
)
from fi.alk.harness.corpora.geo_session import (  # noqa: E402
    DEFAULT_COST_MODE,
    DEFAULT_REWARD_SHAPE,
    normalize_attribution,
    street_geolocation_verifier,
)
from fi.alk.harness.corpora.index import count_corpus_document_overlap, index_corpus  # noqa: E402
from fi.alk.harness.corpora.manifest import MAX_BLIND_TASKS, seal_corpus_suite  # noqa: E402
from fi.alk.harness.corpora.releases import (  # noqa: E402
    select_blind_handles,
    verify_blind_handles_load,
)

logger = logging.getLogger("seal_street_geolocation")

GRAPH_API = "https://graph.mapillary.com"
PROBE_HALF_DEG = 0.0004
TIMEOUT_S = 30.0
SEARCH_FIELDS = "id,is_pano,camera_type,sequence,quality_score,creator"
FRAME_FIELDS = (
    "id,geometry,computed_geometry,compass_angle,computed_compass_angle,"
    "captured_at,is_pano,camera_type,quality_score,creator,make,model,width,height"
)
DEFAULT_DENSITY_EXPONENT = -0.75
DEFAULT_TARGET_TASKS = 2000
DEFAULT_FRAMES_PER_TASK = 24
DEFAULT_PER_COUNTRY = 60
DEFAULT_PER_CREATOR = 25

# Real inland anchors (verified inside Natural Earth 110m admin-0 polygons) for offline fixtures.
_OFFLINE_ANCHORS: tuple[tuple[str, float, float], ...] = (
    ("France", 48.8566, 2.3522),
    ("France", 45.7640, 4.8357),
    ("Germany", 52.5200, 13.4050),
    ("Germany", 48.1351, 11.5820),
    ("Spain", 40.4168, -3.7038),
    ("Italy", 41.9028, 12.4964),
    ("United States of America", 39.7392, -104.9903),
    ("United States of America", 41.8781, -87.6298),
    ("Canada", 45.4215, -75.6972),
    ("Brazil", -15.7975, -47.8919),
    ("Brazil", -23.5505, -46.6333),
    ("Argentina", -34.6037, -58.3816),
    ("Japan", 35.6762, 139.6503),
    ("India", 28.6139, 77.2090),
    ("India", 12.9716, 77.5946),
    ("Australia", -35.2809, 149.1300),
    ("Australia", -37.8136, 144.9631),
    ("Kenya", -1.2921, 36.8219),
    ("South Africa", -26.2041, 28.0473),
    ("Mexico", 19.4326, -99.1332),
    ("Poland", 52.2297, 21.0122),
    ("Sweden", 59.3293, 18.0686),
    ("Turkey", 39.9334, 32.8597),
    ("Thailand", 13.7563, 100.5018),
)


# --- Stage 1: Harvest sequences (Mapillary Graph API) ----------------------------------------


def _mapillary_token() -> str:
    for name in ("MAPILLARY_API_KEY_TRAIN", "MAPILLARY_API_KEY"):
        val = os.environ.get(name, "").strip()
        if val:
            return val
    raise SystemExit(
        "No Mapillary API key found. Set MAPILLARY_API_KEY_TRAIN or MAPILLARY_API_KEY "
        "(or pass --offline-fixture for deterministic offline sealing)."
    )


def _graph_get(token: str, path: str, **params: Any) -> dict[str, Any]:
    params["access_token"] = token
    url = f"{GRAPH_API}/{path}?" + urllib.parse.urlencode(params)
    try:
        with urllib.request.urlopen(url, timeout=TIMEOUT_S) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return {"__error": exc.code, "__body": exc.read().decode("utf-8", errors="ignore")[:160]}
    except Exception as exc:  # noqa: BLE001
        return {"__error": -1, "__body": repr(exc)[:160]}


def _format_month(captured_at_ms: int | None) -> str:
    if not captured_at_ms:
        return ""
    return time.strftime("%Y-%m", time.gmtime(captured_at_ms / 1000.0))


def seed_probe_points(count: int, *, seed: int = 7) -> list[tuple[str, float, float]]:
    """Generate deterministic jittered probe points from bundled Natural Earth cities."""
    rng = random.Random(seed)
    cities = list(city_records())
    rng.shuffle(cities)
    points: list[tuple[str, float, float]] = []
    while len(points) < count:
        for name, lat, lon in cities:
            if len(points) >= count:
                break
            spread = 0.01 + 0.02 * (len(points) // max(1, len(cities)))
            points.append(
                (name, lat + rng.uniform(-spread, spread), lon + rng.uniform(-spread, spread))
            )
    return points


def harvest_sequences(
    token: str,
    *,
    n_probes: int,
    workers: int = 8,
    seed: int = 7,
) -> list[dict[str, Any]]:
    """Stage 1: probe Mapillary Graph API ``/images`` for spherical panorama sequences."""
    points = seed_probe_points(n_probes, seed=seed)

    def _probe(pt: tuple[str, float, float]) -> dict[str, Any] | None:
        name, lat, lon = pt
        d = PROBE_HALF_DEG
        bbox = f"{lon - d},{lat - d},{lon + d},{lat + d}"
        res = _graph_get(token, "images", bbox=bbox, fields=SEARCH_FIELDS)
        if "__error" in res:
            return None
        panos = [
            img
            for img in res.get("data", [])
            if img.get("is_pano") and img.get("camera_type") == "spherical" and img.get("sequence")
        ]
        if not panos:
            return None
        best = max(panos, key=lambda img: float(img.get("quality_score") or 0.0))
        return {
            "sequence_id": str(best["sequence"]),
            "image_id": str(best["id"]),
            "lat": lat,
            "lon": lon,
            "quality_score": best.get("quality_score"),
            "creator_id": str(best.get("creator_id") or ""),
            "seed_name": name,
        }

    seen_seq: set[str] = set()
    pool: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        for hit in ex.map(_probe, points):
            if hit is None or hit["sequence_id"] in seen_seq:
                continue
            seen_seq.add(hit["sequence_id"])
            pool.append(hit)
    return pool


# --- Stage 2: OSV-5M density^-0.75 sampling, caps, & frame fetch -----------------------------


def choose_candidates(
    pool: Sequence[Mapping[str, Any]],
    *,
    wanted: int,
    per_country: int = DEFAULT_PER_COUNTRY,
    per_creator: int = DEFAULT_PER_CREATOR,
    density_exponent: float = DEFAULT_DENSITY_EXPONENT,
    seed: int = 7,
) -> list[dict[str, Any]]:
    """Select balanced candidates with OSV-5M ``density ** -0.75`` weighting & country/creator caps."""
    rng = random.Random(seed)
    cells = collections.Counter(
        (round(float(row["lat"])), round(float(row["lon"]))) for row in pool
    )
    weighted: list[tuple[float, dict[str, Any]]] = []
    for row in pool:
        cell = (round(float(row["lat"])), round(float(row["lon"])))
        weight = float(cells[cell]) ** float(density_exponent)
        score = rng.expovariate(1.0) / max(weight, 1e-9)
        weighted.append((score, dict(row)))
    weighted.sort(key=lambda pair: pair[0])

    country_counts: collections.Counter[str] = collections.Counter()
    creator_counts: collections.Counter[str] = collections.Counter()
    chosen: list[dict[str, Any]] = []
    for _, row in weighted:
        if len(chosen) >= wanted:
            break
        country = country_of(float(row["lat"]), float(row["lon"]))
        if country is None:
            continue
        creator = str(row.get("creator_id") or "").strip()
        if country_counts[country] >= per_country:
            continue
        if creator and creator_counts[creator] >= per_creator:
            continue
        country_counts[country] += 1
        if creator:
            creator_counts[creator] += 1
        row["__country"] = country
        chosen.append(row)
    return chosen


def fetch_sequence_frames(
    token: str,
    candidate: Mapping[str, Any],
    *,
    frames_per_task: int,
    min_frames: int,
    cache_dir: Path,
    frame_workers: int = 6,
) -> dict[str, Any] | None:
    """Stage 2 (live): fetch frame metadata + mirror 2048px JPEGs with per-frame SHA-256."""
    sequence_id = str(candidate["sequence_id"])
    seq_res = _graph_get(token, "image_ids", sequence_id=sequence_id)
    if "__error" in seq_res:
        return None
    ids = [str(row["id"]) for row in seq_res.get("data", [])]
    if len(ids) < min_frames:
        return None

    anchor_id = str(candidate.get("image_id") or "")
    pos = ids.index(anchor_id) if anchor_id in ids else len(ids) // 2
    lo = max(0, pos - frames_per_task // 2)
    window = ids[lo : lo + frames_per_task]

    def _detail(img_id: str) -> dict[str, Any] | None:
        r = _graph_get(token, img_id, fields=FRAME_FIELDS)
        return None if "__error" in r else r

    with concurrent.futures.ThreadPoolExecutor(max_workers=frame_workers) as ex:
        details = list(ex.map(_detail, window))

    frames: list[dict[str, Any]] = []
    for d in details:
        if not d or not d.get("is_pano"):
            continue
        geom = d.get("computed_geometry") or d.get("geometry")
        if not geom or not geom.get("coordinates"):
            continue
        lon, lat = float(geom["coordinates"][0]), float(geom["coordinates"][1])
        captured = _format_month(d.get("captured_at"))
        if captured and captured[:4] < "2010":
            continue
        frames.append(
            {
                "image_id": str(d["id"]),
                "lat": lat,
                "lon": lon,
                "compass_angle": float(d.get("computed_compass_angle") or d.get("compass_angle") or 0.0),
                "captured_at": captured,
                "is_pano": True,
            }
        )
    if len(frames) < min_frames:
        return None

    start = min(len(frames) // 2, len(frames) - 1)
    start_frame = frames[start]
    anchor_detail = next((d for d in details if d and str(d["id"]) == start_frame["image_id"]), {})

    cache_dir.mkdir(parents=True, exist_ok=True)
    checksums: dict[str, str] = {}

    def _mirror_one(img_id: str) -> tuple[str, str | None]:
        dst = cache_dir / f"{img_id}.jpg"
        if not dst.exists():
            meta = _graph_get(token, img_id, fields="thumb_2048_url")
            url = meta.get("thumb_2048_url") if "__error" not in meta else None
            if not url:
                return img_id, None
            try:
                with urllib.request.urlopen(url, timeout=TIMEOUT_S) as resp:
                    dst.write_bytes(resp.read())
            except Exception:  # noqa: BLE001
                return img_id, None
        return img_id, hashlib.sha256(dst.read_bytes()).hexdigest()

    with concurrent.futures.ThreadPoolExecutor(max_workers=frame_workers) as ex:
        for img_id, digest in ex.map(_mirror_one, [f["image_id"] for f in frames]):
            if digest:
                checksums[img_id] = digest

    if start_frame["image_id"] not in checksums:
        return None

    creator = anchor_detail.get("creator") or {}
    attribution = normalize_attribution(
        {
            "creator_username": str(creator.get("username") or ""),
            "creator_id": str(creator.get("id") or candidate.get("creator_id") or ""),
            "licence": "CC-BY-SA-4.0",
            "source": "Mapillary",
        }
    )
    return {
        "country": str(candidate["__country"]),
        "sequence_id": sequence_id,
        "provider": "mapillary",
        "start_frame": start,
        "frames": frames,
        "attribution": attribution,
        "meta": {
            "camera_make": str(anchor_detail.get("make") or ""),
            "camera_model": str(anchor_detail.get("model") or ""),
            "quality_score": anchor_detail.get("quality_score") or candidate.get("quality_score"),
            "sha256": checksums,
            "mirrored_frames": len(checksums),
            "offline_ready": len(checksums) >= len(frames),
        },
        "start_image_bytes": (cache_dir / f"{start_frame['image_id']}.jpg").read_bytes(),
    }


# --- Offline deterministic fixture generator (zero network calls) ----------------------------


def _make_synthetic_pano_jpeg(seed_int: int, *, width: int = 256, height: int = 128) -> bytes:
    """Render a deterministic synthetic equirectangular JPEG with zero EXIF."""
    rng = random.Random(seed_int)
    sky = (rng.randint(110, 190), rng.randint(160, 220), rng.randint(210, 250))
    ground = (rng.randint(60, 150), rng.randint(70, 140), rng.randint(50, 120))
    img = Image.new("RGB", (width, height), sky)
    draw = ImageDraw.Draw(img)
    horizon = height // 2
    draw.rectangle([0, horizon, width, height], fill=ground)
    # Deterministic landmarks along compass headings so look/pan/zoom/move produce distinct crops.
    for band in range(6):
        x0 = (band * width) // 6 + rng.randint(2, 10)
        bar_w = rng.randint(8, 22)
        bar_h = rng.randint(14, 38)
        col = (rng.randint(30, 230), rng.randint(30, 230), rng.randint(30, 230))
        draw.rectangle([x0, horizon - bar_h, x0 + bar_w, horizon + 6], fill=col)
    fresh = Image.frombytes("RGB", img.size, img.tobytes())
    buf = io.BytesIO()
    fresh.save(buf, format="JPEG", quality=88, subsampling="4:2:0")
    return buf.getvalue()


def _generate_offline_pool(
    *,
    pool_size: int,
    seed: int,
) -> list[dict[str, Any]]:
    """Build a synthetic harvested sequence pool spanning real Natural Earth countries."""
    rng = random.Random(seed)
    creators = [f"creator-{i:03d}" for i in range(1, max(8, pool_size // 2) + 1)]
    pool: list[dict[str, Any]] = []
    for idx in range(pool_size):
        _label, base_lat, base_lon = _OFFLINE_ANCHORS[idx % len(_OFFLINE_ANCHORS)]
        # Offset by >= 0.05 deg (~5.5 km) per replica so distinct sequences stay well-separated.
        ring = idx // len(_OFFLINE_ANCHORS)
        lat = base_lat + (ring * 0.06) + rng.uniform(-0.015, 0.015)
        lon = base_lon + (ring * 0.06) + rng.uniform(-0.015, 0.015)
        creator = creators[idx % len(creators)]
        pool.append(
            {
                "sequence_id": f"fixture-seq-{idx:05d}",
                "image_id": f"fixture-img-{idx:05d}-00",
                "lat": round(lat, 6),
                "lon": round(lon, 6),
                "quality_score": round(0.75 + (idx % 20) * 0.01, 2),
                "creator_id": creator,
                "creator_username": f"mapper_{creator}",
            }
        )
    return pool


def _assemble_offline_task(
    candidate: Mapping[str, Any],
    *,
    frames_per_task: int,
    cache_dir: Path,
    task_idx: int,
    seed: int,
) -> dict[str, Any]:
    """Assemble one offline fixture task with ``frames_per_task`` panoramas & per-frame SHA-256."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    seq_id = str(candidate["sequence_id"])
    base_lat = float(candidate["lat"])
    base_lon = float(candidate["lon"])
    frames: list[dict[str, Any]] = []
    checksums: dict[str, str] = {}
    for f_idx in range(frames_per_task):
        img_id = f"{seq_id}-f{f_idx:02d}"
        # ~10 m north per step (~0.00009 deg latitude).
        f_lat = round(base_lat + f_idx * 0.00009, 6)
        f_lon = round(base_lon, 6)
        jpg = _make_synthetic_pano_jpeg(seed * 100003 + task_idx * 997 + f_idx)
        (cache_dir / f"{img_id}.jpg").write_bytes(jpg)
        checksums[img_id] = hashlib.sha256(jpg).hexdigest()
        frames.append(
            {
                "image_id": img_id,
                "lat": f_lat,
                "lon": f_lon,
                "compass_angle": float((task_idx * 37) % 360),
                "captured_at": "2024-06",
                "is_pano": True,
            }
        )
    start = frames_per_task // 2
    start_id = frames[start]["image_id"]
    attribution = normalize_attribution(
        {
            "creator_username": str(candidate.get("creator_username") or "fixture_mapper"),
            "creator_id": str(candidate.get("creator_id") or ""),
            "licence": "CC-BY-SA-4.0",
            "source": "Mapillary",
        }
    )
    return {
        "country": str(candidate["__country"]),
        "sequence_id": seq_id,
        "provider": "mapillary",
        "start_frame": start,
        "frames": frames,
        "attribution": attribution,
        "meta": {
            "camera_make": "FixtureCam",
            "camera_model": "Equirect360",
            "quality_score": candidate.get("quality_score", 0.9),
            "sha256": checksums,
            "mirrored_frames": len(checksums),
            "offline_ready": True,
        },
        "start_image_bytes": (cache_dir / f"{start_id}.jpg").read_bytes(),
    }


# --- Stage 3: 1 km eval split, Parquet write, index, seal, ATTRIBUTION.md --------------------


def assign_splits_with_buffer(
    tasks: Sequence[dict[str, Any]],
    *,
    eval_count: int,
    min_buffer_km: float = MIN_TRAIN_EVAL_DISTANCE_KM,
    seed: int = 7,
) -> list[dict[str, Any]]:
    """Assign ``test`` (eval) and ``train`` splits enforcing sequence isolation + >= 1.0 km buffer."""
    rng = random.Random(seed)
    ordered = [dict(t) for t in tasks]
    rng.shuffle(ordered)

    target_eval = max(1, min(int(eval_count), max(1, len(ordered) - 1)))
    eval_tasks: list[dict[str, Any]] = []
    train_tasks: list[dict[str, Any]] = []
    seen_eval_seqs: set[str] = set()

    # First pick eval tasks spaced apart; then admit train tasks >= min_buffer_km from all eval tasks.
    for t in ordered:
        start_f = t["frames"][int(t["start_frame"])]
        lat, lon = float(start_f["lat"]), float(start_f["lon"])
        if len(eval_tasks) < target_eval and t["sequence_id"] not in seen_eval_seqs:
            t["split"] = "test"
            eval_tasks.append(t)
            seen_eval_seqs.add(t["sequence_id"])
            continue
        too_close = any(
            haversine_km(
                lat,
                lon,
                float(ev["frames"][int(ev["start_frame"])]["lat"]),
                float(ev["frames"][int(ev["start_frame"])]["lon"]),
            )
            < min_buffer_km
            for ev in eval_tasks
        )
        if too_close or t["sequence_id"] in seen_eval_seqs:
            continue
        t["split"] = "train"
        train_tasks.append(t)

    combined = train_tasks + eval_tasks
    for idx, t in enumerate(combined):
        t["task_index"] = idx
        t["task_id"] = f"mly-{idx:05d}"
    return combined


def _render_attribution_markdown(
    adapter: StreetGeolocationAdapter,
    tasks: Sequence[Mapping[str, Any]],
) -> str:
    """Build CC-BY-SA-4.0 share-alike ATTRIBUTION.md citing Mapillary, Natural Earth, and creators."""
    base = adapter.attribution_markdown().rstrip()
    creators = sorted(
        {
            (
                str((t.get("attribution") or {}).get("creator_username") or "Mapillary contributors"),
                str((t.get("attribution") or {}).get("creator_id") or ""),
            )
            for t in tasks
        }
    )
    lines = [
        base,
        "",
        "## Share-Alike Compliance",
        "",
        "- Every task in this release carries per-task `attribution` metadata "
        "(`creator_username`, `creator_id`, `licence: \"CC-BY-SA-4.0\"`, `source: \"Mapillary\"`).",
        "- Contributor attribution is stripped from non-terminal observations (`hide_task_identity=true`) "
        "to prevent country leakage during RL training, and is ALWAYS rendered on terminal "
        "observations and replay artifacts.",
        f"- Bundled Natural Earth geodata version: `{GEODATA_VERSION}` (Public Domain).",
        "",
        f"## Mapillary Contributors ({len(creators)})",
        "",
    ]
    for username, cid in creators:
        suffix = f" (id: `{cid}`)" if cid else ""
        lines.append(f"- {username}{suffix} — Mapillary, CC BY-SA 4.0")
    return "\n".join(lines) + "\n"


def _write_manifest_sha256(out_dir: Path) -> Path:
    manifest_path = out_dir / "manifest.sha256"
    entries: list[str] = []
    for path in sorted(out_dir.rglob("*")):
        if not path.is_file() or path == manifest_path:
            continue
        rel = path.relative_to(out_dir).as_posix()
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        entries.append(f"{digest}  {rel}")
    manifest_path.write_text("\n".join(entries) + "\n", encoding="utf-8")
    return manifest_path


def seal_tasks(
    tasks: Sequence[dict[str, Any]],
    *,
    out_dir: Path,
    name: str = "street_geolocation",
    max_blind: int = MAX_BLIND_TASKS,
    seed: int = 7,
) -> dict[str, Any]:
    """Stage 3: enforce 1 km isolation, write Parquet, index shards, seal suite + ATTRIBUTION.md."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    out_dir = out_dir.resolve()
    sources_dir = out_dir / "sources"
    index_dir = out_dir / "index"
    sources_dir.mkdir(parents=True, exist_ok=True)
    index_dir.mkdir(parents=True, exist_ok=True)

    adapter = StreetGeolocationAdapter()
    rows: list[dict[str, Any]] = []
    jsonl_lines: list[str] = []

    for task in tasks:
        start_idx = int(task["start_frame"])
        start_f = task["frames"][start_idx]
        attr = normalize_attribution(task.get("attribution"))
        raw_jpg = bytes(task["start_image_bytes"])
        rows.append(
            {
                "row_key": str(task["task_id"]),
                "task_id": str(task["task_id"]),
                "sequence_id": str(task["sequence_id"]),
                "split": str(task["split"]),
                "lat": float(start_f["lat"]),
                "lon": float(start_f["lon"]),
                "initial_heading_deg": float(start_f.get("compass_angle", 0.0)) % 360.0,
                "contributor": attr["creator_username"] or "Mapillary contributors",
                "creator_id": attr["creator_id"],
                "country": str(task.get("country") or ""),
                "start_frame": start_idx,
                "captured_at": str(start_f.get("captured_at") or ""),
                "frames_meta": json.dumps(task["frames"], separators=(",", ":")),
                "image": raw_jpg,
            }
        )
        serializable = {k: v for k, v in task.items() if k != "start_image_bytes"}
        jsonl_lines.append(json.dumps(serializable, sort_keys=True))

    pq_path = sources_dir / f"{name}.parquet"
    pq.write_table(pa.Table.from_pylist(rows), pq_path, row_group_size=min(256, max(1, len(rows))))
    (out_dir / "tasks.jsonl").write_text("\n".join(jsonl_lines) + "\n", encoding="utf-8")

    # Index via CorpusIndexer — enforces BOTH check_document_isolation AND StreetGeolocationAdapter.check_isolation (1 km)!
    report = index_corpus(adapter, sources_dir, index_dir, seed=seed)

    # Copy shards to top-level `shards/` for standard sealed bundle layout.
    shards_out = out_dir / "shards"
    shards_out.mkdir(parents=True, exist_ok=True)
    for shard_file in sorted((index_dir / "shards").glob("*.sqlite.gz")):
        (shards_out / shard_file.name).write_bytes(shard_file.read_bytes())

    env_digest = _write_minimal_corpus_environment(
        out_dir / "environment",
        name=name,
        adapter_name=adapter.name,
    )
    blind_handles, replaced = select_blind_handles(
        report.document,
        index_dir=index_dir,
        source_root=sources_dir,
        adapter=adapter,
        max_blind=max_blind,
    )
    attribution_md = _render_attribution_markdown(adapter, tasks)
    (out_dir / "ATTRIBUTION.md").write_text(attribution_md, encoding="utf-8")

    doc_overlap = count_corpus_document_overlap(report.document, index_dir)
    blind_load_failures = verify_blind_handles_load(
        report.document,
        blind_handles,
        index_dir=index_dir,
        source_root=sources_dir,
        adapter=adapter,
        verify_render=True,
    )
    if doc_overlap != 0 or blind_load_failures != 0:
        raise RuntimeError(
            f"street_geolocation proof verification failed "
            f"(document_overlap={doc_overlap}, blind_load_failures={blind_load_failures})"
        )
    split_counts = dict(collections.Counter(str(t["split"]) for t in tasks))
    country_counts = dict(collections.Counter(str(t.get("country") or "") for t in tasks))
    proofs = {
        "engine": "seal_street_geolocation",
        "snapshot": report.document.snapshot,
        "document_overlap": doc_overlap,
        "min_train_eval_distance_km": MIN_TRAIN_EVAL_DISTANCE_KM,
        "blind_load_failures": blind_load_failures,
        "blind_replaced_candidates": replaced,
        "blind_count": len(blind_handles),
        "media_bytes_read": report.media_bytes_read,
        "geodata_version": GEODATA_VERSION,
        "cost_mode": DEFAULT_COST_MODE,
        "reward_shape": DEFAULT_REWARD_SHAPE,
    }
    sealed = seal_corpus_suite(
        out_dir / "suite",
        name=name,
        environment_digest=env_digest,
        corpus_doc=report.document,
        license_info=adapter.license(),
        verifier_id=street_geolocation_verifier.verifier_id,  # type: ignore[attr-defined]
        blind_handles=blind_handles,
        proofs=proofs,
        attribution_text=attribution_md,
        hosted=True,
        evaluation_only=False,
        cost_mode=adapter.cost_mode,
        hide_task_identity=adapter.hide_task_identity,
        metadata={
            "reward_shape": DEFAULT_REWARD_SHAPE,
            "geodata_version": GEODATA_VERSION,
            "split_counts": split_counts,
        },
    )
    manifest_path = _write_manifest_sha256(out_dir)
    return {
        "name": sealed.name,
        "digest": sealed.digest,
        "snapshot": sealed.corpus.snapshot,
        "total_tasks": report.total_tasks,
        "split_counts": split_counts,
        "countries": len(country_counts),
        "blind_count": sealed.corpus.blind_count,
        "attribution_path": str(out_dir / "ATTRIBUTION.md"),
        "manifest_sha256": str(manifest_path),
    }


def run_pipeline(args: argparse.Namespace) -> dict[str, Any]:
    out_dir = Path(args.out).resolve()
    cache_dir = Path(args.cache).resolve() if args.cache else (out_dir / "panos")

    if args.offline_fixture:
        target_tasks = args.target_tasks if args.target_tasks is not None else 12
        frames_per_task = args.frames_per_task if args.frames_per_task is not None else 4
        per_country = args.per_country
        per_creator = args.per_creator
        pool = _generate_offline_pool(pool_size=max(target_tasks * 3, 24), seed=args.seed)
        candidates = choose_candidates(
            pool,
            wanted=target_tasks,
            per_country=per_country,
            per_creator=per_creator,
            density_exponent=args.density_exponent,
            seed=args.seed,
        )
        assembled = [
            _assemble_offline_task(
                cand,
                frames_per_task=frames_per_task,
                cache_dir=cache_dir,
                task_idx=i,
                seed=args.seed,
            )
            for i, cand in enumerate(candidates)
        ]
    else:
        target_tasks = args.target_tasks if args.target_tasks is not None else DEFAULT_TARGET_TASKS
        frames_per_task = (
            args.frames_per_task if args.frames_per_task is not None else DEFAULT_FRAMES_PER_TASK
        )
        token = _mapillary_token()
        n_probes = args.probes if args.probes is not None else max(target_tasks * 4, 200)
        pool = harvest_sequences(token, n_probes=n_probes, workers=args.workers, seed=args.seed)
        candidates = choose_candidates(
            pool,
            wanted=int(target_tasks * 2),
            per_country=args.per_country,
            per_creator=args.per_creator,
            density_exponent=args.density_exponent,
            seed=args.seed,
        )
        assembled = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as ex:
            for item in ex.map(
                lambda c: fetch_sequence_frames(
                    token,
                    c,
                    frames_per_task=frames_per_task,
                    min_frames=args.min_frames,
                    cache_dir=cache_dir,
                    frame_workers=args.frame_workers,
                ),
                candidates,
            ):
                if item is None:
                    continue
                assembled.append(item)
                if len(assembled) >= target_tasks:
                    break

    if len(assembled) < 2:
        raise RuntimeError(f"expected at least 2 assembled tasks to form train+test splits, got {len(assembled)}")

    eval_count = args.eval_count if args.eval_count is not None else max(1, round(len(assembled) * 0.1))
    split_tasks = assign_splits_with_buffer(
        assembled,
        eval_count=eval_count,
        min_buffer_km=MIN_TRAIN_EVAL_DISTANCE_KM,
        seed=args.seed,
    )
    return seal_tasks(
        split_tasks,
        out_dir=out_dir,
        name=args.name,
        max_blind=args.max_blind,
        seed=args.seed,
    )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Three-stage Mapillary Graph API sealing pipeline for Street Geolocation (CC BY-SA 4.0)."
    )
    parser.add_argument("--out", required=True, help="Output directory for sealed bundle.")
    parser.add_argument("--cache", default=None, help="Panorama JPEG cache directory (default: <out>/panos).")
    parser.add_argument("--name", default="street_geolocation", help="Sealed release slug.")
    parser.add_argument(
        "--target-tasks",
        type=int,
        default=None,
        help="Target task count (default: 2000 live, 12 under --offline-fixture).",
    )
    parser.add_argument(
        "--frames-per-task",
        type=int,
        default=None,
        help="Panorama frames per sequence task (default: 24 live, 4 under --offline-fixture).",
    )
    parser.add_argument("--min-frames", type=int, default=8, help="Minimum frames required per live sequence.")
    parser.add_argument("--per-country", type=int, default=DEFAULT_PER_COUNTRY, help="Maximum tasks per country.")
    parser.add_argument("--per-creator", type=int, default=DEFAULT_PER_CREATOR, help="Maximum tasks per creator.")
    parser.add_argument(
        "--density-exponent",
        type=float,
        default=DEFAULT_DENSITY_EXPONENT,
        help="OSV-5M local density exponent (default: -0.75).",
    )
    parser.add_argument("--eval-count", type=int, default=None, help="Eval/test split count (default: 10%%).")
    parser.add_argument("--probes", type=int, default=None, help="Stage 1 Graph API probe count (live mode).")
    parser.add_argument("--workers", type=int, default=8, help="Concurrent worker count (live mode).")
    parser.add_argument("--frame-workers", type=int, default=6, help="Concurrent frame fetches per task.")
    parser.add_argument("--max-blind", type=int, default=MAX_BLIND_TASKS, help="Maximum blind test handles.")
    parser.add_argument("--seed", type=int, default=7, help="Deterministic RNG seed.")
    parser.add_argument(
        "--offline-fixture",
        action="store_true",
        help="Run deterministically with synthetic offline panoramas (zero network calls).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    args = build_arg_parser().parse_args(list(argv) if argv is not None else None)
    summary = run_pipeline(args)
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
