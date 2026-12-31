# Portions adapted from FineEnvs 03-geoguesser (BSD-3-Clause); see ALK/NOTICE.
"""Offline Natural Earth country, subregion, and populated-place lookup.

Uses bundled public-domain Natural Earth vectors (``ne_110m_admin_0_countries.geojson`` and
``ne_50m_populated_places.geojson``) with pure-Python ray-casting point-in-ring tests and
Haversine nearest-city lookup. Zero matplotlib, zero network calls.
"""

from __future__ import annotations

import functools
import json
import math
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Version of the bundled Natural Earth geodata. Any change alters reverse-geocode text
# and country/region partial credit, so eval records cite this string.
GEODATA_VERSION = "natural-earth-110m+50m/2024.1"

EARTH_RADIUS_KM = 6371.0088

GEO_DIR = Path(__file__).resolve().parent / "data" / "geo"
COUNTRIES_FILE = GEO_DIR / "ne_110m_admin_0_countries.geojson"
CITIES_FILE = GEO_DIR / "ne_50m_populated_places.geojson"

_COMPASS = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")


@dataclass(frozen=True)
class Place:
    """Geographic context for a WGS-84 coordinate, computed offline."""

    country: str | None
    continent: str | None
    subregion: str | None
    nearest_city: str
    city_distance_km: float
    city_bearing: str


@dataclass(frozen=True)
class CountryRing:
    """One exterior polygon ring for an admin-0 country with a precomputed lon/lat bbox."""

    admin: str
    name: str
    continent: str | None
    subregion: str | None
    ring: tuple[tuple[float, float], ...]
    min_lon: float
    min_lat: float
    max_lon: float
    max_lat: float


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in kilometres between two WGS-84 coordinates."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lam = math.radians(lon2 - lon1)
    h = (
        math.sin(d_phi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(d_lam / 2.0) ** 2
    )
    return 2.0 * EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(max(0.0, h))))


def compass_bearing(from_lat: float, from_lon: float, to_lat: float, to_lon: float) -> str:
    """Eight-point compass direction from ``(from_lat, from_lon)`` to ``(to_lat, to_lon)``."""
    d_lon = math.radians(to_lon - from_lon)
    lat_a = math.radians(from_lat)
    lat_b = math.radians(to_lat)
    y = math.sin(d_lon) * math.cos(lat_b)
    x = math.cos(lat_a) * math.sin(lat_b) - math.sin(lat_a) * math.cos(lat_b) * math.cos(d_lon)
    deg = (math.degrees(math.atan2(y, x)) + 360.0) % 360.0
    return _COMPASS[int(deg / 45.0 + 0.5) % 8]


def _exterior_rings(geometry: dict[str, Any]) -> list[list[list[float]]]:
    gtype = geometry.get("type")
    coords = geometry.get("coordinates") or []
    if gtype == "Polygon" and coords:
        return [coords[0]]
    if gtype == "MultiPolygon":
        return [poly[0] for poly in coords if poly]
    return []


def _point_in_ring(lon: float, lat: float, ring: Sequence[tuple[float, float]]) -> bool:
    """Pure-Python even-odd ray-casting point-in-polygon test on ``(lon, lat)``."""
    n = len(ring)
    if n < 3:
        return False
    inside = False
    x1, y1 = ring[-1]
    for x2, y2 in ring:
        if (y1 > lat) != (y2 > lat):
            # Compute x-coordinate of intersection of edge with horizontal ray y = lat.
            x_intersect = x1 + (lat - y1) * (x2 - x1) / (y2 - y1)
            if lon < x_intersect:
                inside = not inside
        x1, y1 = x2, y2
    return inside


@functools.lru_cache(maxsize=1)
def country_features() -> tuple[dict[str, Any], ...]:
    """Load the 177 Natural Earth 110m admin-0 country features once."""
    data = json.loads(COUNTRIES_FILE.read_text(encoding="utf-8"))
    return tuple(data["features"])


@functools.lru_cache(maxsize=1)
def country_rings() -> tuple[CountryRing, ...]:
    """Flatten all 177 admin-0 country polygons into bbox-indexed exterior rings."""
    rings: list[CountryRing] = []
    for feature in country_features():
        props = feature.get("properties") or {}
        admin = str(props.get("ADMIN") or "")
        name = str(props.get("NAME") or admin)
        continent = str(props["CONTINENT"]) if props.get("CONTINENT") else None
        subregion = str(props["SUBREGION"]) if props.get("SUBREGION") else None
        for raw_ring in _exterior_rings(feature.get("geometry") or {}):
            pts = tuple((float(p[0]), float(p[1])) for p in raw_ring)
            if len(pts) < 3:
                continue
            lons = [p[0] for p in pts]
            lats = [p[1] for p in pts]
            rings.append(
                CountryRing(
                    admin=admin,
                    name=name,
                    continent=continent,
                    subregion=subregion,
                    ring=pts,
                    min_lon=min(lons),
                    min_lat=min(lats),
                    max_lon=max(lons),
                    max_lat=max(lats),
                )
            )
    return tuple(rings)


@functools.lru_cache(maxsize=1)
def _country_admin_metadata() -> dict[str, tuple[str | None, str | None]]:
    """Map casefolded ADMIN/NAME country strings to ``(continent, subregion)``."""
    out: dict[str, tuple[str | None, str | None]] = {}
    for feature in country_features():
        props = feature.get("properties") or {}
        continent = str(props["CONTINENT"]) if props.get("CONTINENT") else None
        subregion = str(props["SUBREGION"]) if props.get("SUBREGION") else None
        for key in ("ADMIN", "NAME"):
            val = str(props.get(key) or "").strip()
            if val:
                out[val.casefold()] = (continent, subregion)
    return out


@functools.lru_cache(maxsize=1)
def city_records() -> tuple[tuple[str, float, float], ...]:
    """Load the 1,251 Natural Earth 50m populated places as ``(name, lat, lon)``."""
    data = json.loads(CITIES_FILE.read_text(encoding="utf-8"))
    out: list[tuple[str, float, float]] = []
    for feature in data["features"]:
        lon, lat = feature["geometry"]["coordinates"]
        props = feature.get("properties") or {}
        name = str(props.get("name") or props.get("NAME") or "")
        out.append((name, float(lat), float(lon)))
    return tuple(out)


def country_of(lat: float, lon: float) -> str | None:
    """Return the Natural Earth ``ADMIN`` country name containing ``(lat, lon)``, or ``None``."""
    for cr in country_rings():
        if lon < cr.min_lon or lon > cr.max_lon or lat < cr.min_lat or lat > cr.max_lat:
            continue
        if _point_in_ring(lon, lat, cr.ring):
            return cr.admin or None
    return None


def locate(lat: float, lon: float) -> Place:
    """Describe a coordinate using only the bundled Natural Earth vectors.

    Returns administrative names (``ADMIN``, ``CONTINENT``, ``SUBREGION``) from
    ``ne_110m_admin_0_countries.geojson`` and the nearest populated place from
    ``ne_50m_populated_places.geojson`` with Haversine distance and compass bearing.
    """
    country: str | None = None
    continent: str | None = None
    subregion: str | None = None
    for cr in country_rings():
        if lon < cr.min_lon or lon > cr.max_lon or lat < cr.min_lat or lat > cr.max_lat:
            continue
        if _point_in_ring(lon, lat, cr.ring):
            country = cr.admin or None
            continent = cr.continent
            subregion = cr.subregion
            break

    best_name = ""
    best_km = float("inf")
    best_bearing = "N"
    for name, city_lat, city_lon in city_records():
        km = haversine_km(lat, lon, city_lat, city_lon)
        if km < best_km:
            best_name = name
            best_km = km
            best_bearing = compass_bearing(city_lat, city_lon, lat, lon)

    return Place(
        country=country,
        continent=continent,
        subregion=subregion,
        nearest_city=best_name,
        city_distance_km=best_km,
        city_bearing=best_bearing,
    )


def resolve_truth_place(
    lat: float,
    lon: float,
    *,
    task_country: str | None = None,
) -> Place:
    """Resolve ground-truth place, honouring the sealed task's ``country`` label.

    Ports upstream's offshore caveat (``geoguesser_environment.py:944-949``):
    Natural Earth 110m resolves ``None`` for points a few metres offshore (e.g. coastal
    roads or small islands), so a non-empty sealed ``task_country`` label always wins
    over the 110m geometry lookup and recovers continent/subregion metadata when missing.
    """
    place = locate(lat, lon)
    cleaned_label = str(task_country).strip() if task_country else ""
    if not cleaned_label:
        return place
    continent = place.continent
    subregion = place.subregion
    if continent is None or subregion is None:
        meta = _country_admin_metadata().get(cleaned_label.casefold())
        if meta is not None:
            continent = continent or meta[0]
            subregion = subregion or meta[1]
    return Place(
        country=cleaned_label,
        continent=continent,
        subregion=subregion,
        nearest_city=place.nearest_city,
        city_distance_km=place.city_distance_km,
        city_bearing=place.city_bearing,
    )


def reverse_geocode(lat: float, lon: float) -> str:
    """Format a human-readable country and nearest-city summary for ``(lat, lon)``."""
    place = locate(lat, lon)
    where = place.country or "open water"
    return (
        f"{lat:.4f}, {lon:.4f} is in {where}. Nearest major city: "
        f"{place.nearest_city}, ~{place.city_distance_km:.0f} km "
        f"{place.city_bearing}."
    )


def describe_pin(
    index: int,
    lat: float,
    lon: float,
    previous: tuple[float, float] | None = None,
) -> str:
    """One-line pin feedback describing ONLY where the agent pointed (zero truth signal)."""
    place = locate(lat, lon)
    where = (
        f"{place.country} ({place.subregion})"
        if place.country
        else "open water - no landmass at this coordinate"
    )
    line = (
        f"Pin {index} placed at {lat:.4f}, {lon:.4f} - {where}. "
        f"Nearest major city: {place.nearest_city}, "
        f"~{place.city_distance_km:.0f} km {place.city_bearing}."
    )
    if previous is not None:
        km = haversine_km(lat, lon, previous[0], previous[1])
        line += f" Distance from pin {index - 1}: {km:.0f} km."
    return line


__all__ = [
    "CITIES_FILE",
    "COUNTRIES_FILE",
    "EARTH_RADIUS_KM",
    "GEODATA_VERSION",
    "GEO_DIR",
    "CountryRing",
    "Place",
    "city_records",
    "compass_bearing",
    "country_features",
    "country_of",
    "country_rings",
    "describe_pin",
    "haversine_km",
    "locate",
    "resolve_truth_place",
    "reverse_geocode",
]
