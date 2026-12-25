# Portions adapted from FineEnvs 03-geoguesser (BSD-3-Clause); see ALK/NOTICE.
"""Pure-Pillow offline minimap renderer for Street Geolocation.

Renders a deterministic 1020x390 two-panel PNG (world panel + zoomed panel at 1.55:1 width
ratio) using only Pillow and the bundled public-domain Natural Earth GeoJSON vectors.

Design & security guarantees:
* **Zero matplotlib, zero Overpass, zero network calls** — deterministic bytes across runs.
* **No ground-truth leak:** the truth marker and dashed error line are drawn ONLY when
  ``reveal_truth=True`` (exclusively after terminal scoring), NEVER during active episodes,
  even if a ``truth`` coordinate is passed with ``reveal_truth=False``.
"""

from __future__ import annotations

import io
import math
from collections.abc import Sequence
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from PIL import Image, ImageDraw, ImageFont

from .geo_places import city_records, country_rings

MAP_WIDTH = 1020
MAP_HEIGHT = 390
PANEL_WIDTH_RATIO = 1.55  # world : zoom panel width ratio (matches upstream gridspec [1.55, 1])

# Zoom span bounds for country labels (matches upstream TOWNS_MAX_SPAN_DEG < span <= 20.0).
COUNTRY_LABEL_MIN_SPAN_DEG = 4.0
COUNTRY_LABEL_MAX_SPAN_DEG = 20.0

# Palette matching upstream minimap.py.
_BG = (255, 255, 255)
_WATER = (207, 224, 234)  # #cfe0ea
_LAND = (233, 229, 221)  # #e9e5dd
_BORDER = (95, 90, 84)  # #5f5a54
_FRAME = (180, 185, 190)
_GRATICULE = (236, 243, 248)
_PIN = (196, 51, 42)  # #c4332a
_TRUTH = (63, 122, 85)  # #3f7a55
_INK = (43, 42, 40)  # #2b2a28
_LABEL = (85, 80, 74)  # #55504a
_CITY = (61, 56, 51)  # #3d3833
_TITLE = (51, 51, 51)  # #333333
_WHITE = (255, 255, 255)


def _load_font(size: int) -> ImageFont.ImageFont:
    from PIL import ImageFont

    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # Older Pillow without size kwarg
        return ImageFont.load_default()


def _project(
    lon: float,
    lat: float,
    *,
    lon_min: float,
    lon_max: float,
    lat_min: float,
    lat_max: float,
    width: int,
    height: int,
) -> tuple[float, float]:
    x = (lon - lon_min) / (lon_max - lon_min) * (width - 1)
    y = (lat_max - lat) / (lat_max - lat_min) * (height - 1)
    return x, y


def _draw_dashed_line(
    draw: ImageDraw.ImageDraw,
    p0: tuple[float, float],
    p1: tuple[float, float],
    *,
    color: tuple[int, int, int],
    width: int = 2,
    dash_px: float = 7.0,
    gap_px: float = 5.0,
) -> None:
    x0, y0 = p0
    x1, y1 = p1
    dist = math.hypot(x1 - x0, y1 - y0)
    if dist <= 1e-6:
        return
    dx = (x1 - x0) / dist
    dy = (y1 - y0) / dist
    pos = 0.0
    step = dash_px + gap_px
    while pos < dist:
        end = min(dist, pos + dash_px)
        draw.line(
            [(x0 + dx * pos, y0 + dy * pos), (x0 + dx * end, y0 + dy * end)],
            fill=color,
            width=width,
        )
        pos += step


def _draw_graticule(
    draw: ImageDraw.ImageDraw,
    *,
    lon_min: float,
    lon_max: float,
    lat_min: float,
    lat_max: float,
    width: int,
    height: int,
    lon_step: float,
    lat_step: float,
) -> None:
    start_lon = math.ceil(lon_min / lon_step) * lon_step
    lon = start_lon
    while lon <= lon_max + 1e-9:
        x, _ = _project(
            lon,
            0.0,
            lon_min=lon_min,
            lon_max=lon_max,
            lat_min=lat_min,
            lat_max=lat_max,
            width=width,
            height=height,
        )
        draw.line([(x, 0), (x, height - 1)], fill=_GRATICULE, width=1)
        lon += lon_step

    start_lat = math.ceil(lat_min / lat_step) * lat_step
    lat = start_lat
    while lat <= lat_max + 1e-9:
        _, y = _project(
            0.0,
            lat,
            lon_min=lon_min,
            lon_max=lon_max,
            lat_min=lat_min,
            lat_max=lat_max,
            width=width,
            height=height,
        )
        draw.line([(0, y), (width - 1, y)], fill=_GRATICULE, width=1)
        lat += lat_step


def _draw_land(
    draw: ImageDraw.ImageDraw,
    *,
    lon_min: float,
    lon_max: float,
    lat_min: float,
    lat_max: float,
    width: int,
    height: int,
    border_width: int = 1,
) -> None:
    for cr in country_rings():
        if (
            cr.max_lon < lon_min
            or cr.min_lon > lon_max
            or cr.max_lat < lat_min
            or cr.min_lat > lat_max
        ):
            continue
        pts = [
            _project(
                lon,
                lat,
                lon_min=lon_min,
                lon_max=lon_max,
                lat_min=lat_min,
                lat_max=lat_max,
                width=width,
                height=height,
            )
            for lon, lat in cr.ring
        ]
        if len(pts) >= 3:
            draw.polygon(pts, fill=_LAND, outline=_BORDER)
            if border_width > 1:
                draw.line(pts + [pts[0]], fill=_BORDER, width=border_width)


def _draw_country_labels(
    draw: ImageDraw.ImageDraw,
    *,
    focus_lat: float,
    focus_lon: float,
    span_deg: float,
    lon_min: float,
    lon_max: float,
    lat_min: float,
    lat_max: float,
    width: int,
    height: int,
    font: ImageFont.ImageFont,
) -> None:
    """Draw country names when ``4.0 < span_deg <= 20.0``, clipped to visible ring vertices."""
    labeled: set[str] = set()
    for cr in country_rings():
        if cr.name in labeled:
            continue
        if (
            cr.max_lon < lon_min
            or cr.min_lon > lon_max
            or cr.max_lat < lat_min
            or cr.min_lat > lat_max
        ):
            continue
        visible = [
            p
            for p in cr.ring
            if abs(p[0] - focus_lon) < span_deg and abs(p[1] - focus_lat) < span_deg
        ]
        if len(visible) <= 3:
            continue
        cx_lon = sum(p[0] for p in visible) / len(visible)
        cy_lat = sum(p[1] for p in visible) / len(visible)
        px, py = _project(
            cx_lon,
            cy_lat,
            lon_min=lon_min,
            lon_max=lon_max,
            lat_min=lat_min,
            lat_max=lat_max,
            width=width,
            height=height,
        )
        draw.text((px, py), cr.name, fill=_LABEL, font=font, anchor="mm")
        labeled.add(cr.name)


def _draw_cities(
    draw: ImageDraw.ImageDraw,
    *,
    lon_min: float,
    lon_max: float,
    lat_min: float,
    lat_max: float,
    width: int,
    height: int,
    font: ImageFont.ImageFont,
    max_cities: int = 18,
) -> None:
    """Draw bundled Natural Earth 50m populated places inside the zoom window (offline)."""
    shown = 0
    for name, city_lat, city_lon in city_records():
        if not (lon_min < city_lon < lon_max and lat_min < city_lat < lat_max):
            continue
        px, py = _project(
            city_lon,
            city_lat,
            lon_min=lon_min,
            lon_max=lon_max,
            lat_min=lat_min,
            lat_max=lat_max,
            width=width,
            height=height,
        )
        r = 2.2
        draw.ellipse([px - r, py - r, px + r, py + r], fill=_CITY)
        if name:
            draw.text((px, py - 6), name, fill=_CITY, font=font, anchor="mb")
        shown += 1
        if shown >= max_cities:
            break


def _draw_scale_bar(
    draw: ImageDraw.ImageDraw,
    *,
    focus_lat: float,
    span_deg: float,
    width: int,
    height: int,
    font: ImageFont.ImageFont,
) -> None:
    """Draw a geodesic scale bar in the lower-left of the zoom panel."""
    km_per_degree = 111.32 * max(0.05, math.cos(math.radians(focus_lat)))
    if span_deg > 20.0:
        unit = 2000
    elif span_deg > 5.0:
        unit = 500
    elif span_deg > 2.0:
        unit = 100
    elif span_deg > 0.5:
        unit = 20
    else:
        unit = 5
    bar_deg = unit / km_per_degree
    bar_px = max(16.0, min(width * 0.45, (bar_deg / (2.0 * span_deg)) * width))
    x0 = 14.0
    y0 = height - 16.0
    # Subtle white halo behind scale bar so it remains legible over borders.
    draw.rectangle(
        [x0 - 4, y0 - 16, x0 + bar_px + 6, y0 + 5],
        fill=(245, 245, 245),
        outline=_FRAME,
    )
    draw.line([(x0, y0), (x0 + bar_px, y0)], fill=_INK, width=2)
    draw.line([(x0, y0 - 3), (x0, y0 + 2)], fill=_INK, width=2)
    draw.line([(x0 + bar_px, y0 - 3), (x0 + bar_px, y0 + 2)], fill=_INK, width=2)
    draw.text((x0 + bar_px / 2.0, y0 - 4), f"{unit} km", fill=_INK, font=font, anchor="mb")


def _draw_pins(
    draw: ImageDraw.ImageDraw,
    pins: Sequence[tuple[float, float]],
    *,
    pin_labels: Sequence[str] | None,
    lon_min: float,
    lon_max: float,
    lat_min: float,
    lat_max: float,
    width: int,
    height: int,
    radius: float,
    font: ImageFont.ImageFont,
    label_font: ImageFont.ImageFont | None = None,
) -> None:
    for idx, (lat, lon) in enumerate(pins, start=1):
        px, py = _project(
            lon,
            lat,
            lon_min=lon_min,
            lon_max=lon_max,
            lat_min=lat_min,
            lat_max=lat_max,
            width=width,
            height=height,
        )
        if not (-radius * 2 <= px <= width + radius * 2 and -radius * 2 <= py <= height + radius * 2):
            continue
        # White outer halo + red pin fill + numbered marker.
        draw.ellipse(
            [px - radius - 1.5, py - radius - 1.5, px + radius + 1.5, py + radius + 1.5],
            fill=_WHITE,
        )
        draw.ellipse([px - radius, py - radius, px + radius, py + radius], fill=_PIN)
        draw.text((px, py), str(idx), fill=_WHITE, font=font, anchor="mm")
        if label_font is not None and pin_labels and idx - 1 < len(pin_labels):
            text = str(pin_labels[idx - 1] or "").strip()
            if text:
                draw.text(
                    (px, py + radius + 3),
                    text[:24],
                    fill=_INK,
                    font=label_font,
                    anchor="mt",
                )


def _draw_truth(
    draw: ImageDraw.ImageDraw,
    pins: Sequence[tuple[float, float]],
    truth: tuple[float, float],
    *,
    lon_min: float,
    lon_max: float,
    lat_min: float,
    lat_max: float,
    width: int,
    height: int,
    radius: float,
) -> None:
    """Draw the ground-truth green marker and dashed line from the last pin (guess)."""
    t_lat, t_lon = truth
    tp = _project(
        t_lon,
        t_lat,
        lon_min=lon_min,
        lon_max=lon_max,
        lat_min=lat_min,
        lat_max=lat_max,
        width=width,
        height=height,
    )
    if pins:
        g_lat, g_lon = pins[-1]
        gp = _project(
            g_lon,
            g_lat,
            lon_min=lon_min,
            lon_max=lon_max,
            lat_min=lat_min,
            lat_max=lat_max,
            width=width,
            height=height,
        )
        _draw_dashed_line(draw, gp, tp, color=_PIN, width=2)
    tx, ty = tp
    if -radius * 2 <= tx <= width + radius * 2 and -radius * 2 <= ty <= height + radius * 2:
        draw.ellipse(
            [tx - radius - 1.5, ty - radius - 1.5, tx + radius + 1.5, ty + radius + 1.5],
            fill=_WHITE,
        )
        draw.ellipse([tx - radius, ty - radius, tx + radius, ty + radius], fill=_TRUTH)


def render_map(
    pins: Sequence[tuple[float, float]],
    *,
    focus: tuple[float, float] | None = None,
    span_deg: float = 7.0,
    truth: tuple[float, float] | None = None,
    reveal_truth: bool = False,
    pin_labels: Sequence[str] | None = None,
) -> Image.Image:
    """Render a 1020x390 two-panel minimap (world + zoom) using pure Pillow.

    Args:
        pins: Sequence of ``(lat, lon)`` pins placed by the agent.
        focus: Optional ``(lat, lon)`` centre of the zoomed panel (defaults to last pin or ``(20, 0)``).
        span_deg: Half-width of the zoomed window in degrees (clamped to ``[0.02, 85.0]``).
        truth: Optional ``(lat, lon)`` ground truth coordinate.
        reveal_truth: **CRITICAL SECURITY GATE.** Truth is drawn ONLY when ``reveal_truth=True``
            (exclusively after terminal scoring). When ``reveal_truth=False``, ``truth`` is
            unconditionally ignored so active episode views can never leak the target.
        pin_labels: Optional labels corresponding to ``pins``, rendered on the zoom panel.

    Returns:
        ``PIL.Image.Image`` of exact size ``(1020, 390)`` in RGB mode.
    """
    effective_truth = truth if (reveal_truth and truth is not None) else None
    from PIL import Image, ImageDraw

    safe_span = max(0.02, min(85.0, float(span_deg)))

    pad = 12
    gap = 12
    header_h = 24
    usable_w = MAP_WIDTH - 2 * pad - gap
    world_w = round(usable_w * PANEL_WIDTH_RATIO / (PANEL_WIDTH_RATIO + 1.0))
    zoom_w = usable_w - world_w
    panel_h = MAP_HEIGHT - header_h - pad

    canvas = Image.new("RGB", (MAP_WIDTH, MAP_HEIGHT), _BG)
    canvas_draw = ImageDraw.Draw(canvas)

    title_font = _load_font(12)
    label_font = _load_font(10)
    pin_font_sm = _load_font(9)
    pin_font_lg = _load_font(10)

    # --- Panel 1: World overview ([-180, 180] x [-90, 90], graticule 60 deg / 30 deg) ---
    world_img = Image.new("RGB", (world_w, panel_h), _WATER)
    w_draw = ImageDraw.Draw(world_img)
    _draw_graticule(
        w_draw,
        lon_min=-180.0,
        lon_max=180.0,
        lat_min=-90.0,
        lat_max=90.0,
        width=world_w,
        height=panel_h,
        lon_step=60.0,
        lat_step=30.0,
    )
    _draw_land(
        w_draw,
        lon_min=-180.0,
        lon_max=180.0,
        lat_min=-90.0,
        lat_max=90.0,
        width=world_w,
        height=panel_h,
        border_width=1,
    )
    _draw_pins(
        w_draw,
        pins,
        pin_labels=None,
        lon_min=-180.0,
        lon_max=180.0,
        lat_min=-90.0,
        lat_max=90.0,
        width=world_w,
        height=panel_h,
        radius=6.0,
        font=pin_font_sm,
    )
    if effective_truth is not None:
        _draw_truth(
            w_draw,
            pins,
            effective_truth,
            lon_min=-180.0,
            lon_max=180.0,
            lat_min=-90.0,
            lat_max=90.0,
            width=world_w,
            height=panel_h,
            radius=6.0,
        )
    w_draw.rectangle([0, 0, world_w - 1, panel_h - 1], outline=_FRAME)
    canvas.paste(world_img, (pad, header_h))
    world_title = "guess and true location" if effective_truth is not None else "your pins - world"
    canvas_draw.text((pad, 6), world_title, fill=_TITLE, font=title_font)

    # --- Panel 2: Zoom panel centred on focus ---
    focus_lat, focus_lon = focus if focus is not None else (pins[-1] if pins else (20.0, 0.0))
    lon_min, lon_max = focus_lon - safe_span, focus_lon + safe_span
    lat_min, lat_max = focus_lat - safe_span, focus_lat + safe_span

    zoom_img = Image.new("RGB", (zoom_w, panel_h), _WATER)
    z_draw = ImageDraw.Draw(zoom_img)
    grat_step = 30.0 if safe_span > 25.0 else (10.0 if safe_span > 8.0 else (2.0 if safe_span > 2.0 else 0.5))
    _draw_graticule(
        z_draw,
        lon_min=lon_min,
        lon_max=lon_max,
        lat_min=lat_min,
        lat_max=lat_max,
        width=zoom_w,
        height=panel_h,
        lon_step=grat_step,
        lat_step=grat_step,
    )
    _draw_land(
        z_draw,
        lon_min=lon_min,
        lon_max=lon_max,
        lat_min=lat_min,
        lat_max=lat_max,
        width=zoom_w,
        height=panel_h,
        border_width=1,
    )
    if COUNTRY_LABEL_MIN_SPAN_DEG < safe_span <= COUNTRY_LABEL_MAX_SPAN_DEG:
        _draw_country_labels(
            z_draw,
            focus_lat=focus_lat,
            focus_lon=focus_lon,
            span_deg=safe_span,
            lon_min=lon_min,
            lon_max=lon_max,
            lat_min=lat_min,
            lat_max=lat_max,
            width=zoom_w,
            height=panel_h,
            font=label_font,
        )
    if safe_span <= 10.0:
        _draw_cities(
            z_draw,
            lon_min=lon_min,
            lon_max=lon_max,
            lat_min=lat_min,
            lat_max=lat_max,
            width=zoom_w,
            height=panel_h,
            font=label_font,
        )
    _draw_pins(
        z_draw,
        pins,
        pin_labels=pin_labels,
        lon_min=lon_min,
        lon_max=lon_max,
        lat_min=lat_min,
        lat_max=lat_max,
        width=zoom_w,
        height=panel_h,
        radius=7.5,
        font=pin_font_lg,
        label_font=label_font,
    )
    if effective_truth is not None:
        _draw_truth(
            z_draw,
            pins,
            effective_truth,
            lon_min=lon_min,
            lon_max=lon_max,
            lat_min=lat_min,
            lat_max=lat_max,
            width=zoom_w,
            height=panel_h,
            radius=7.5,
        )
    _draw_scale_bar(
        z_draw,
        focus_lat=focus_lat,
        span_deg=safe_span,
        width=zoom_w,
        height=panel_h,
        font=label_font,
    )
    z_draw.rectangle([0, 0, zoom_w - 1, panel_h - 1], outline=_FRAME)
    zoom_x = pad + world_w + gap
    canvas.paste(zoom_img, (zoom_x, header_h))

    width_deg = safe_span * 2.0
    zoom_title = f"{width_deg:.0f} deg view" if width_deg >= 1.0 else f"{width_deg * 111.0:.0f} km view"
    canvas_draw.text((zoom_x, 6), zoom_title, fill=_TITLE, font=title_font)

    return canvas


def render_map_png(
    pins: Sequence[tuple[float, float]],
    *,
    focus: tuple[float, float] | None = None,
    span_deg: float = 7.0,
    truth: tuple[float, float] | None = None,
    reveal_truth: bool = False,
    pin_labels: Sequence[str] | None = None,
) -> bytes:
    """Render the 1020x390 minimap and encode as deterministic metadata-stripped PNG bytes."""
    from PIL import Image

    img = render_map(
        pins,
        focus=focus,
        span_deg=span_deg,
        truth=truth,
        reveal_truth=reveal_truth,
        pin_labels=pin_labels,
    )
    fresh = Image.frombytes("RGB", img.size, img.tobytes())
    buf = io.BytesIO()
    fresh.save(buf, format="PNG", optimize=False)
    return buf.getvalue()


__all__ = [
    "COUNTRY_LABEL_MAX_SPAN_DEG",
    "COUNTRY_LABEL_MIN_SPAN_DEG",
    "MAP_HEIGHT",
    "MAP_WIDTH",
    "PANEL_WIDTH_RATIO",
    "render_map",
    "render_map_png",
]
