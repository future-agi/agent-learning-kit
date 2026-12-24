"""Deterministic pure-SVG synthetic chart generator and offline Chromium renderer.

Supports all 7 canonical chart types (``bar``, ``grouped_bar``, ``stacked_bar``, ``line``,
``scatter``, ``pie``, ``data_table``) with zero matplotlib/seaborn/plotly dependencies and
strictly disjoint color palettes and layout variants between ``train``/``validation`` and
held-out ``test`` splits.
"""

from __future__ import annotations

import html as html_lib
import math
import random
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from ...harness.page_render import RenderedPage, render_page
from ..spec import SynthSpec

ChartType = Literal[
    "bar",
    "grouped_bar",
    "stacked_bar",
    "line",
    "scatter",
    "pie",
    "data_table",
    "dual_axis",
    "waterfall",
    "heatmap",
    "scatter_regression",
    "annotated_timeseries",
]

CHART_TYPES: tuple[ChartType, ...] = (
    "bar",
    "grouped_bar",
    "stacked_bar",
    "line",
    "scatter",
    "pie",
    "data_table",
    "dual_axis",
    "waterfall",
    "heatmap",
    "scatter_regression",
    "annotated_timeseries",
)

TRAIN_PALETTES: tuple[str, ...] = ("corporate_blue", "warm_earth", "classic_light")
TEST_PALETTES: tuple[str, ...] = ("dark_slate", "editorial_serif", "minimal_mono")

TRAIN_LAYOUT_VARIANTS: tuple[str, ...] = ("standard_top_legend", "wide_right_legend")
TEST_LAYOUT_VARIANTS: tuple[str, ...] = ("compact_bottom_legend", "boxed_editorial")

_SANS_STACK = (
    '"DejaVu Sans", "Noto Sans", "Liberation Sans", '
    '-apple-system, BlinkMacSystemFont, "Helvetica Neue", Arial, sans-serif'
)
_SERIF_STACK = '"DejaVu Serif", "Noto Serif", Georgia, "Times New Roman", serif'
_MONO_STACK = '"DejaVu Sans Mono", "Noto Sans Mono", "Liberation Mono", Menlo, Consolas, monospace'


@dataclass(frozen=True)
class ChartPalette:
    """Visual theme and colorblind-friendly series palette for pure-SVG rendering."""

    palette_id: str
    bg: str
    plot_bg: str
    text: str
    muted_text: str
    grid: str
    axis: str
    border: str
    series_colors: tuple[str, ...]
    series_color_names: tuple[str, ...]
    font_family: str
    mono_font_family: str
    is_dark: bool
    table_header_bg: str
    table_header_text: str
    table_stripe_bg: str


PALETTES: dict[str, ChartPalette] = {
    # --- Train / validation palettes ---
    "corporate_blue": ChartPalette(
        palette_id="corporate_blue",
        bg="#ffffff",
        plot_bg="#f8fafc",
        text="#0f172a",
        muted_text="#475569",
        grid="#e2e8f0",
        axis="#64748b",
        border="#cbd5e1",
        series_colors=("#1d4ed8", "#0d9488", "#ea580c", "#7c3aed", "#be123c", "#ca8a04"),
        series_color_names=("Blue", "Teal", "Orange", "Purple", "Crimson", "Gold"),
        font_family=_SANS_STACK,
        mono_font_family=_MONO_STACK,
        is_dark=False,
        table_header_bg="#1e3a8a",
        table_header_text="#ffffff",
        table_stripe_bg="#f1f5f9",
    ),
    "warm_earth": ChartPalette(
        palette_id="warm_earth",
        bg="#fffdf8",
        plot_bg="#faf6ee",
        text="#292524",
        muted_text="#57534e",
        grid="#e7e0d3",
        axis="#78716c",
        border="#d6cdc0",
        series_colors=("#b45309", "#15803d", "#9f1239", "#0369a1", "#6d28d9", "#4d7c0f"),
        series_color_names=("Amber", "Forest Green", "Burgundy", "Ocean Blue", "Plum", "Olive"),
        font_family=_SANS_STACK,
        mono_font_family=_MONO_STACK,
        is_dark=False,
        table_header_bg="#78350f",
        table_header_text="#fffbeb",
        table_stripe_bg="#f5efe4",
    ),
    "classic_light": ChartPalette(
        palette_id="classic_light",
        bg="#f9fafb",
        plot_bg="#ffffff",
        text="#111827",
        muted_text="#4b5563",
        grid="#e5e7eb",
        axis="#6b7280",
        border="#d1d5db",
        series_colors=("#2563eb", "#dc2626", "#059669", "#d97706", "#7c3aed", "#0891b2"),
        series_color_names=("Royal Blue", "Red", "Emerald", "Gold", "Violet", "Cyan"),
        font_family=_SANS_STACK,
        mono_font_family=_MONO_STACK,
        is_dark=False,
        table_header_bg="#1f2937",
        table_header_text="#ffffff",
        table_stripe_bg="#f3f4f6",
    ),
    # --- Held-out test palettes (strictly disjoint from train/validation) ---
    "dark_slate": ChartPalette(
        palette_id="dark_slate",
        bg="#0f172a",
        plot_bg="#1e293b",
        text="#f8fafc",
        muted_text="#cbd5e1",
        grid="#334155",
        axis="#94a3b8",
        border="#475569",
        series_colors=("#38bdf8", "#fbbf24", "#34d399", "#f472b6", "#a78bfa", "#fb923c"),
        series_color_names=("Sky Blue", "Yellow", "Mint Green", "Pink", "Lavender", "Coral"),
        font_family=_SANS_STACK,
        mono_font_family=_MONO_STACK,
        is_dark=True,
        table_header_bg="#020617",
        table_header_text="#f8fafc",
        table_stripe_bg="#172236",
    ),
    "editorial_serif": ChartPalette(
        palette_id="editorial_serif",
        bg="#faf7f2",
        plot_bg="#ffffff",
        text="#1c1917",
        muted_text="#57534e",
        grid="#e6dfd5",
        axis="#44403c",
        border="#c7beb2",
        series_colors=("#1e3a5f", "#9b2226", "#2d6a4f", "#bb6b00", "#5a189a", "#006d77"),
        series_color_names=("Navy", "Brick Red", "Pine Green", "Ochre", "Indigo", "Deep Teal"),
        font_family=_SERIF_STACK,
        mono_font_family=_MONO_STACK,
        is_dark=False,
        table_header_bg="#2c2520",
        table_header_text="#faf7f2",
        table_stripe_bg="#f3ede4",
    ),
    "minimal_mono": ChartPalette(
        palette_id="minimal_mono",
        bg="#ffffff",
        plot_bg="#ffffff",
        text="#09090b",
        muted_text="#52525b",
        grid="#e4e4e7",
        axis="#27272a",
        border="#a1a1aa",
        series_colors=("#18181b", "#0f766e", "#71717a", "#9a3412", "#3f3f46", "#1d4ed8"),
        series_color_names=("Charcoal", "Slate Teal", "Medium Gray", "Rust", "Graphite", "Cobalt"),
        font_family=_MONO_STACK,
        mono_font_family=_MONO_STACK,
        is_dark=False,
        table_header_bg="#18181b",
        table_header_text="#ffffff",
        table_stripe_bg="#f4f4f5",
    ),
}


@dataclass(frozen=True)
class ChartSeries:
    """One named numeric series inside a :class:`ChartSpec`."""

    name: str
    values: tuple[float, ...]
    x_values: tuple[float, ...] = ()


@dataclass(frozen=True)
class ChartSpec:
    """Exact ground-truth data table and styling spec for a synthetic chart."""

    chart_type: ChartType
    title: str
    x_label: str
    y_label: str
    unit: str
    categories: tuple[str, ...]
    series: tuple[ChartSeries, ...]
    data_labels_shown: bool
    palette_id: str
    layout_variant: str
    topic: str = "sales"
    x_unit: str = ""
    trend_hint: str | None = None
    colliding_label_points: tuple[tuple[int, int], ...] = ()
    secondary_y_label: str = ""
    secondary_unit: str = ""
    secondary_series_indices: tuple[int, ...] = ()
    waterfall_roles: tuple[str, ...] = ()
    waterfall_cumulative: tuple[float, ...] = ()
    regression_stats: dict[str, Any] = field(default_factory=dict, hash=False)
    event_annotations: tuple[dict[str, Any], ...] = field(default=(), hash=False)
    regime_bands: tuple[dict[str, Any], ...] = field(default=(), hash=False)
    controlled_tie: bool = False
    tied_extremum_mode: Literal["argmax", "argmin"] | None = None


@dataclass(frozen=True)
class _TopicTemplate:
    topic: str
    titles: tuple[str, ...]
    x_label: str
    y_label: str
    unit: str
    x_unit: str
    categories_pool: tuple[tuple[str, ...], ...]
    time_categories: tuple[tuple[str, ...], ...]
    series_pool: tuple[str, ...]
    value_range: tuple[float, float]
    x_range: tuple[float, float]
    decimals: int


_TOPIC_TEMPLATES: dict[str, _TopicTemplate] = {
    "sales": _TopicTemplate(
        topic="sales",
        titles=(
            "Regional Unit Sales by Quarter",
            "Product Line Sales Volume",
            "Channel Sales Performance",
            "Quarterly Enterprise Deals Closed",
        ),
        x_label="Region",
        y_label="Units Sold",
        unit="units",
        x_unit="reps",
        categories_pool=(
            ("North", "South", "East", "West", "Central"),
            ("Direct", "Partner", "Online", "Retail", "Enterprise"),
            ("Cloud", "Edge", "Core", "Mobile", "Analytics"),
        ),
        time_categories=(
            ("Q1", "Q2", "Q3", "Q4", "Q5", "Q6"),
            ("Jan", "Feb", "Mar", "Apr", "May", "Jun"),
            ("2020", "2021", "2022", "2023", "2024", "2025"),
        ),
        series_pool=("FY2025", "FY2026", "Target", "Enterprise", "Mid-Market", "SMB"),
        value_range=(25.0, 240.0),
        x_range=(10.0, 95.0),
        decimals=0,
    ),
    "latency": _TopicTemplate(
        topic="latency",
        titles=(
            "API Endpoint P95 Latency",
            "Service Inference Latency Comparison",
            "Regional Gateway Response Time",
            "Cluster Query Latency Profile",
        ),
        x_label="Service",
        y_label="Latency",
        unit="ms",
        x_unit="qps",
        categories_pool=(
            ("Auth", "Search", "Billing", "Ingest", "Ranker"),
            ("US-East", "US-West", "EU-West", "AP-South", "EU-North"),
            ("Cache", "Index", "Router", "Worker", "Gateway"),
        ),
        time_categories=(
            ("W1", "W2", "W3", "W4", "W5", "W6"),
            ("00:00", "04:00", "08:00", "12:00", "16:00", "20:00"),
            ("v1.0", "v1.1", "v1.2", "v1.3", "v1.4", "v1.5"),
        ),
        series_pool=("P50", "P95", "P99", "Canary", "Baseline", "Optimized"),
        value_range=(12.0, 185.0),
        x_range=(50.0, 500.0),
        decimals=1,
    ),
    "revenue": _TopicTemplate(
        topic="revenue",
        titles=(
            "Annual Recurring Revenue by Segment",
            "Quarterly Net Revenue Breakdown",
            "Subscription Revenue Growth",
            "Product Tier Revenue Summary",
        ),
        x_label="Segment",
        y_label="Revenue",
        unit="USD K",
        x_unit="accounts",
        categories_pool=(
            ("Starter", "Growth", "Scale", "Enterprise", "Custom"),
            ("Americas", "EMEA", "APAC", "LATAM", "Nordics"),
            ("SaaS", "API", "Support", "Training", "Add-ons"),
        ),
        time_categories=(
            ("Q1", "Q2", "Q3", "Q4", "Q5", "Q6"),
            ("Jan", "Feb", "Mar", "Apr", "May", "Jun"),
            ("2021", "2022", "2023", "2024", "2025", "2026"),
        ),
        series_pool=("Recurring", "Services", "Expansion", "Net New", "Renewal", "Forecast"),
        value_range=(40.0, 480.0),
        x_range=(20.0, 180.0),
        decimals=1,
    ),
    "demographics": _TopicTemplate(
        topic="demographics",
        titles=(
            "Active User Share by Age Cohort",
            "Survey Respondents by Region",
            "Customer Base Distribution",
            "Developer Population by Experience",
        ),
        x_label="Cohort",
        y_label="Users",
        unit="K",
        x_unit="years",
        categories_pool=(
            ("18-24", "25-34", "35-44", "45-54", "55+"),
            ("Urban", "Suburban", "Metro", "Regional", "Rural"),
            ("Junior", "Mid", "Senior", "Staff", "Principal"),
        ),
        time_categories=(
            ("2020", "2021", "2022", "2023", "2024", "2025"),
            ("Wave 1", "Wave 2", "Wave 3", "Wave 4", "Wave 5", "Wave 6"),
        ),
        series_pool=("Web", "Mobile", "Desktop", "Verified", "Organic", "Paid"),
        value_range=(15.0, 160.0),
        x_range=(1.0, 25.0),
        decimals=1,
    ),
    "metrics": _TopicTemplate(
        topic="metrics",
        titles=(
            "Model Evaluation Accuracy Across Benchmarks",
            "Pipeline Throughput by Stage",
            "Monthly Retention Rate by Tier",
            "Operational Reliability Score",
        ),
        x_label="Benchmark",
        y_label="Score",
        unit="%",
        x_unit="params",
        categories_pool=(
            ("OCR", "VQA", "ASR", "Coding", "Tables"),
            ("Ingest", "Parse", "Embed", "Index", "Serve"),
            ("Alpha", "Beta", "Gamma", "Delta", "Omega"),
        ),
        time_categories=(
            ("Run 1", "Run 2", "Run 3", "Run 4", "Run 5", "Run 6"),
            ("Epoch 1", "Epoch 2", "Epoch 3", "Epoch 4", "Epoch 5", "Epoch 6"),
        ),
        series_pool=("Model A", "Model B", "Baseline", "Finetuned", "Distilled", "Ensemble"),
        value_range=(35.0, 96.0),
        x_range=(1.0, 70.0),
        decimals=1,
    ),
}

TOPICS: tuple[str, ...] = tuple(_TOPIC_TEMPLATES.keys())


def select_palette_for_split(split: str, rng: random.Random) -> ChartPalette:
    """Select a deterministic palette strictly disjoint between train/validation and test."""
    norm = split.strip().lower()
    pool = TEST_PALETTES if norm == "test" else TRAIN_PALETTES
    palette_id = rng.choice(pool)
    return PALETTES[palette_id]


def select_layout_variant_for_split(split: str, rng: random.Random) -> str:
    """Select a layout variant strictly disjoint between train/validation and test."""
    norm = split.strip().lower()
    pool = TEST_LAYOUT_VARIANTS if norm == "test" else TRAIN_LAYOUT_VARIANTS
    return rng.choice(pool)


def _round_val(val: float, decimals: int) -> float:
    if decimals <= 0:
        return float(round(val))
    return round(val, decimals)


def _format_num(val: float, decimals: int = 1) -> str:
    if abs(val - round(val)) < 1e-9:
        return str(int(round(val)))
    return f"{val:.{max(1, decimals)}f}".rstrip("0").rstrip(".")


def _ensure_unique_extrema(
    values: list[float],
    *,
    step: float,
    decimals: int,
    min_val: float,
) -> tuple[float, ...]:
    """Adjust duplicates at the maximum or minimum so both argmax and argmin are unique."""
    out = [max(min_val, _round_val(v, decimals)) for v in values]
    if len(out) < 2:
        return tuple(out)
    hi = max(out)
    hi_indices = [i for i, v in enumerate(out) if abs(v - hi) < 1e-9]
    if len(hi_indices) > 1:
        bump = max(step, 2.0 if decimals == 0 else 1.5)
        out[hi_indices[0]] = _round_val(out[hi_indices[0]] + bump, decimals)

    lo = min(out)
    lo_indices = [i for i, v in enumerate(out) if abs(v - lo) < 1e-9]
    if len(lo_indices) > 1:
        drop = max(step, 2.0 if decimals == 0 else 1.5)
        # Raise every tied min except the first to avoid violating min_val.
        for idx in lo_indices[1:]:
            out[idx] = _round_val(out[idx] + drop, decimals)

    # One final check for max uniqueness after raising tied mins.
    hi2 = max(out)
    hi2_indices = [i for i, v in enumerate(out) if abs(v - hi2) < 1e-9]
    if len(hi2_indices) > 1:
        bump = max(step, 2.0 if decimals == 0 else 1.5)
        out[hi2_indices[0]] = _round_val(out[hi2_indices[0]] + bump, decimals)
    return tuple(out)


def _inject_controlled_tie(
    values: Sequence[float],
    *,
    mode: Literal["argmax", "argmin"],
    step: float,
    decimals: int,
    min_val: float,
    rng: random.Random,
) -> tuple[float, ...]:
    """Create an intentional exact 2-way tie at the max or min with clear runner-up margin."""
    out = [max(min_val, _round_val(v, decimals)) for v in values]
    n = len(out)
    if n < 3:
        return tuple(out)
    span = max(10.0, max(out) - min(out))
    margin = max(step * 4.0, 0.14 * span, 4.0 if decimals == 0 else 2.5)
    pair = rng.sample(range(n), 2)
    if mode == "argmax":
        others_max = max(out[i] for i in range(n) if i not in pair)
        tie_val = _round_val(max(max(out), others_max + margin), decimals)
        out[pair[0]] = tie_val
        out[pair[1]] = tie_val
        # Keep argmin unique among non-tied elements.
        non_pair = [i for i in range(n) if i not in pair]
        lo = min(out[i] for i in non_pair)
        lo_idxs = [i for i in non_pair if abs(out[i] - lo) < 1e-9]
        if len(lo_idxs) > 1:
            bump = max(step, 2.0 if decimals == 0 else 1.5)
            for idx in lo_idxs[1:]:
                out[idx] = _round_val(min(tie_val - margin, out[idx] + bump), decimals)
    else:
        others_min = min(out[i] for i in range(n) if i not in pair)
        tie_val = _round_val(max(min_val, min(min(out), others_min - margin)), decimals)
        # Ensure all other entries sit cleanly above tie_val by at least margin.
        for i in range(n):
            if i in pair:
                out[i] = tie_val
            elif out[i] < tie_val + margin:
                out[i] = _round_val(tie_val + margin + rng.uniform(0.0, step * 3.0), decimals)
        # Keep argmax unique among non-tied elements.
        non_pair = [i for i in range(n) if i not in pair]
        hi = max(out[i] for i in non_pair)
        hi_idxs = [i for i in non_pair if abs(out[i] - hi) < 1e-9]
        if len(hi_idxs) > 1:
            bump = max(step, 2.0 if decimals == 0 else 1.5)
            out[hi_idxs[0]] = _round_val(out[hi_idxs[0]] + bump, decimals)
    return tuple(out)


def _compute_ols(xs: Sequence[float], ys: Sequence[float]) -> tuple[float, float, float]:
    """Compute exact ordinary least-squares ``(slope, intercept, r_squared)``."""
    n = len(xs)
    if n < 2 or len(ys) != n:
        return (0.0, float(ys[0]) if ys else 0.0, 0.0)
    mx = sum(xs) / n
    my = sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx <= 1e-12:
        return (0.0, my, 0.0)
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    slope = sxy / sxx
    intercept = my - slope * mx
    ss_tot = sum((y - my) ** 2 for y in ys)
    ss_res = sum((y - (slope * x + intercept)) ** 2 for x, y in zip(xs, ys))
    r2 = 1.0 - (ss_res / ss_tot) if ss_tot > 1e-12 else 1.0
    return (round(slope, 4), round(intercept, 4), round(max(0.0, min(1.0, r2)), 4))


def _compute_waterfall_cumulative(
    values: Sequence[float],
    roles: Sequence[str] | None = None,
    *,
    decimals: int = 1,
) -> tuple[tuple[str, ...], tuple[float, ...]]:
    """Derive canonical ``(roles, cumulative)`` tuples for a waterfall series."""
    n = len(values)
    if n == 0:
        return ((), ())
    if roles and len(roles) == n:
        eff_roles = tuple(str(r) for r in roles)
    elif n >= 2:
        eff_roles = ("total", *("delta" for _ in range(n - 2)), "total")
    else:
        eff_roles = ("total",)
    cum: list[float] = []
    running = 0.0
    for idx, (val, role) in enumerate(zip(values, eff_roles)):
        if role == "total":
            running = _round_val(val if idx == 0 else running, decimals)
            if idx == n - 1 and abs(val - running) > 1e-6:
                running = _round_val(val, decimals)
        else:
            running = _round_val(running + val, decimals)
        cum.append(running)
    return (eff_roles, tuple(cum))


def _hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    s = hex_color.strip().lstrip("#")
    if len(s) == 3:
        s = "".join(ch * 2 for ch in s)
    if len(s) != 6:
        return (37, 99, 235)
    return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))


def _lerp_color(c0: str, c1: str, t: float) -> str:
    t_c = max(0.0, min(1.0, float(t)))
    r0, g0, b0 = _hex_to_rgb(c0)
    r1, g1, b1 = _hex_to_rgb(c1)
    r = int(round(r0 + (r1 - r0) * t_c))
    g = int(round(g0 + (g1 - g0) * t_c))
    b = int(round(b0 + (b1 - b0) * t_c))
    return f"#{r:02x}{g:02x}{b:02x}"


def _contrast_text_color(hex_bg: str) -> str:
    r, g, b = _hex_to_rgb(hex_bg)
    luma = 0.299 * r + 0.587 * g + 0.114 * b
    return "#0f172a" if luma >= 145.0 else "#ffffff"


def _generate_trend_series(
    n: int,
    *,
    lo: float,
    hi: float,
    decimals: int,
    trend: str,
    rng: random.Random,
) -> tuple[float, ...]:
    """Generate a strictly monotonic or clear peak-middle series with large margin."""
    span = max(10.0, hi - lo)
    step_min = max(1.0 if decimals == 0 else 0.5, span / (n * 2.2))

    if trend == "increasing":
        cur = lo + rng.uniform(0.02, 0.14) * span
        vals = [cur]
        for _ in range(n - 1):
            cur += rng.uniform(step_min, step_min * 1.9)
            vals.append(cur)
    elif trend == "decreasing":
        cur = hi - rng.uniform(0.02, 0.14) * span
        vals = [cur]
        for _ in range(n - 1):
            cur = max(lo * 0.5, cur - rng.uniform(step_min, step_min * 1.9))
            vals.append(cur)
    else:
        # peak_middle: strictly rise to interior peak, strictly fall after
        peak_idx = rng.randint(1, max(1, n - 2))
        peak_val = lo + rng.uniform(0.75, 0.96) * span
        left_steps = peak_idx
        right_steps = n - 1 - peak_idx
        vals = [0.0] * n
        vals[peak_idx] = peak_val
        cur = peak_val
        for i in range(peak_idx - 1, -1, -1):
            cur = max(lo * 0.4, cur - rng.uniform(step_min * 0.9, step_min * 1.8) * (2.0 / max(1, left_steps)))
            vals[i] = cur
        cur = peak_val
        for i in range(peak_idx + 1, n):
            cur = max(lo * 0.4, cur - rng.uniform(step_min * 0.9, step_min * 1.8) * (2.0 / max(1, right_steps)))
            vals[i] = cur

    rounded = [_round_val(v, decimals) for v in vals]
    # Guarantee strict monotonicity along trend arms after rounding.
    min_inc = 1.0 if decimals == 0 else round(10.0 ** (-decimals), decimals)
    if trend == "increasing":
        for i in range(1, n):
            if rounded[i] <= rounded[i - 1]:
                rounded[i] = _round_val(rounded[i - 1] + min_inc, decimals)
    elif trend == "decreasing":
        for i in range(1, n):
            if rounded[i] >= rounded[i - 1]:
                rounded[i] = _round_val(rounded[i - 1] - min_inc, decimals)
    else:
        peak_idx = max(range(1, n - 1), key=lambda idx: rounded[idx])
        for i in range(peak_idx - 1, -1, -1):
            if rounded[i] >= rounded[i + 1]:
                rounded[i] = _round_val(rounded[i + 1] - min_inc, decimals)
        for i in range(peak_idx + 1, n):
            if rounded[i] >= rounded[i - 1]:
                rounded[i] = _round_val(rounded[i - 1] - min_inc, decimals)
        # Ensure endpoints are strictly distinct so argmin is also unique.
        if abs(rounded[0] - rounded[-1]) < 1e-9:
            rounded[-1] = _round_val(rounded[-1] + min_inc, decimals)
            if rounded[-1] >= rounded[-2]:
                rounded[-1] = _round_val(rounded[0] - min_inc, decimals)

    return tuple(rounded)


def generate_chart_spec(
    spec: SynthSpec,
    *,
    seed: int,
    split: str,
    chart_type: ChartType | None = None,
    topic: str | None = None,
) -> ChartSpec:
    """Deterministically generate one :class:`ChartSpec` from ``spec`` and ``seed``."""
    rng = random.Random(int(seed))
    extra = spec.extra or {}
    schema = spec.field_schema or {}

    allowed_types_raw = extra.get("chart_types")
    if chart_type is not None:
        chosen_type: ChartType = chart_type
    elif isinstance(allowed_types_raw, Sequence) and not isinstance(allowed_types_raw, str):
        valid = [t for t in allowed_types_raw if t in CHART_TYPES]
        chosen_type = rng.choice(valid) if valid else rng.choice(CHART_TYPES)
    else:
        chosen_type = rng.choice(CHART_TYPES)

    allowed_topics_raw = extra.get("topics")
    if topic is not None and topic in _TOPIC_TEMPLATES:
        tmpl = _TOPIC_TEMPLATES[topic]
    elif isinstance(allowed_topics_raw, Sequence) and not isinstance(allowed_topics_raw, str):
        valid_t = [t for t in allowed_topics_raw if t in _TOPIC_TEMPLATES]
        tmpl = _TOPIC_TEMPLATES[rng.choice(valid_t) if valid_t else rng.choice(TOPICS)]
    else:
        tmpl = _TOPIC_TEMPLATES[rng.choice(TOPICS)]

    palette = select_palette_for_split(split, rng)
    layout_variant = select_layout_variant_for_split(split, rng)

    # Determine whether exact numeric data labels are shown on the chart.
    if chosen_type == "data_table":
        data_labels_shown = True
    elif isinstance(extra.get("data_labels_shown"), bool):
        data_labels_shown = bool(extra["data_labels_shown"])
    elif spec.difficulty == "easy":
        data_labels_shown = True
    elif spec.difficulty == "hard":
        data_labels_shown = rng.random() < 0.45
    else:
        data_labels_shown = rng.random() < 0.72

    # Allow custom overrides via spec.field_schema.
    title = str(schema.get("title") or rng.choice(tmpl.titles))
    x_label = str(schema.get("x_label") or ("Period" if chosen_type == "line" else tmpl.x_label))
    y_label = str(schema.get("y_label") or tmpl.y_label)
    unit = str(schema.get("unit") if schema.get("unit") is not None else tmpl.unit)
    x_unit = str(schema.get("x_unit") if schema.get("x_unit") is not None else tmpl.x_unit)

    raw_cats = schema.get("categories")
    custom_cats: tuple[str, ...] | None = None
    if isinstance(raw_cats, Sequence) and not isinstance(raw_cats, str) and len(raw_cats) >= 4:
        custom_cats = tuple(str(c) for c in raw_cats[:8])

    raw_series_names = schema.get("series_names")
    custom_series_names: list[str] | None = None
    if (
        isinstance(raw_series_names, Sequence)
        and not isinstance(raw_series_names, str)
        and len(raw_series_names) >= 1
    ):
        custom_series_names = [str(s) for s in raw_series_names]

    lo, hi = tmpl.value_range
    decimals = tmpl.decimals
    step = 1.0 if decimals == 0 else 0.5
    trend_hint: str | None = None
    secondary_y_label = ""
    secondary_unit = ""
    secondary_series_indices: tuple[int, ...] = ()
    waterfall_roles: tuple[str, ...] = ()
    waterfall_cumulative: tuple[float, ...] = ()
    regression_stats: dict[str, Any] = {}
    event_annotations: tuple[dict[str, Any], ...] = ()
    regime_bands: tuple[dict[str, Any], ...] = ()
    controlled_tie = False
    tied_extremum_mode: Literal["argmax", "argmin"] | None = None

    allow_controlled_ties = bool(extra.get("allow_controlled_ties", True))
    tie_probability = float(extra.get("tie_probability", 0.10))
    force_tie_raw = extra.get("force_tie")
    requested_tie_mode: Literal["argmax", "argmin"] | None = None
    if force_tie_raw in ("argmax", "argmin"):
        requested_tie_mode = force_tie_raw
    elif force_tie_raw is True:
        requested_tie_mode = "argmax"

    if chosen_type == "bar":
        base_cats = custom_cats or rng.choice(tmpl.categories_pool)
        n_cats = min(len(base_cats), rng.randint(4, 5))
        categories = tuple(base_cats[:n_cats])
        raw_vals = [rng.uniform(lo, hi) for _ in range(n_cats)]
        vals = _ensure_unique_extrema(raw_vals, step=step, decimals=decimals, min_val=max(5.0, lo * 0.5))
        s_name = (custom_series_names[0] if custom_series_names else rng.choice(tmpl.series_pool))
        series = (ChartSeries(name=s_name, values=vals),)

    elif chosen_type in ("grouped_bar", "stacked_bar"):
        base_cats = custom_cats or rng.choice(tmpl.categories_pool)
        n_cats = min(len(base_cats), rng.randint(4, 5))
        categories = tuple(base_cats[:n_cats])
        if custom_series_names and len(custom_series_names) >= 2:
            chosen_names = list(custom_series_names[:5])
        else:
            n_series = rng.randint(2, 3)
            pool = list(tmpl.series_pool)
            rng.shuffle(pool)
            chosen_names = pool[:n_series]
        s_list: list[ChartSeries] = []
        scale = 0.65 if chosen_type == "stacked_bar" else 1.0
        for s_name in chosen_names:
            raw_vals = [rng.uniform(lo * scale, hi * scale) for _ in range(n_cats)]
            vals = _ensure_unique_extrema(
                raw_vals, step=step, decimals=decimals, min_val=max(5.0, lo * 0.35)
            )
            s_list.append(ChartSeries(name=s_name, values=vals))
        # For stacked_bar, guarantee unique strict max and min across stacked totals too.
        if chosen_type == "stacked_bar":
            totals = [sum(s.values[i] for s in s_list) for i in range(n_cats)]
            max_t = max(totals)
            max_idxs = [i for i, t in enumerate(totals) if abs(t - max_t) < 1e-9]
            if len(max_idxs) > 1:
                v0 = list(s_list[0].values)
                v0[max_idxs[0]] = _round_val(v0[max_idxs[0]] + max(5.0, step * 4), decimals)
                s_list[0] = ChartSeries(name=s_list[0].name, values=tuple(v0))
            totals = [sum(s.values[i] for s in s_list) for i in range(n_cats)]
            min_t = min(totals)
            min_idxs = [i for i, t in enumerate(totals) if abs(t - min_t) < 1e-9]
            if len(min_idxs) > 1:
                v0 = list(s_list[0].values)
                for idx in min_idxs[1:]:
                    v0[idx] = _round_val(v0[idx] + max(5.0, step * 4), decimals)
                s_list[0] = ChartSeries(name=s_list[0].name, values=tuple(v0))
        series = tuple(s_list)

    elif chosen_type == "line":
        base_cats = custom_cats or rng.choice(tmpl.time_categories)
        n_cats = min(len(base_cats), rng.randint(5, 6))
        categories = tuple(base_cats[:n_cats])
        if custom_series_names and len(custom_series_names) >= 1:
            chosen_names = list(custom_series_names[:4])
        else:
            n_series = rng.randint(2, 3)
            pool = list(tmpl.series_pool)
            rng.shuffle(pool)
            chosen_names = pool[:n_series]
        trends = ("increasing", "decreasing", "peak_middle")
        primary_trend = rng.choice(trends)
        trend_hint = primary_trend
        s_list = []
        for idx, s_name in enumerate(chosen_names):
            t_choice = primary_trend if idx == 0 else rng.choice(trends)
            vals = _generate_trend_series(
                n_cats, lo=lo, hi=hi, decimals=decimals, trend=t_choice, rng=rng
            )
            s_list.append(ChartSeries(name=s_name, values=vals))
        series = tuple(s_list)

    elif chosen_type == "scatter":
        n_pts = rng.randint(5, 6)
        categories = tuple(f"P{i + 1}" for i in range(n_pts))
        if custom_series_names and len(custom_series_names) >= 1:
            chosen_names = list(custom_series_names[:4])
        else:
            n_series = rng.randint(2, 3)
            pool = list(tmpl.series_pool)
            rng.shuffle(pool)
            chosen_names = pool[:n_series]
        x_lo, x_hi = tmpl.x_range
        s_list = []
        for s_idx, s_name in enumerate(chosen_names):
            # Spread x values cleanly across domain to avoid overlapping markers.
            x_step = (x_hi - x_lo) / (n_pts + 1)
            xs = tuple(
                _round_val(
                    x_lo + (i + 1) * x_step + rng.uniform(-0.22 * x_step, 0.22 * x_step) + s_idx * 1.5,
                    1 if x_hi < 100 else 0,
                )
                for i in range(n_pts)
            )
            raw_ys = [rng.uniform(lo, hi) for _ in range(n_pts)]
            ys = _ensure_unique_extrema(raw_ys, step=step, decimals=decimals, min_val=max(5.0, lo * 0.5))
            s_list.append(ChartSeries(name=s_name, values=ys, x_values=xs))
        series = tuple(s_list)
        if not schema.get("x_label"):
            x_label = f"Load ({x_unit})" if x_unit else "Input Load"

    elif chosen_type == "pie":
        base_cats = custom_cats or rng.choice(tmpl.categories_pool)
        n_cats = min(len(base_cats), rng.randint(4, 5))
        categories = tuple(base_cats[:n_cats])
        # Generate integer shares so every slice is >= 8% and max/min are strictly unique.
        weights = [rng.randint(12, 48) for _ in range(n_cats)]
        vals = _ensure_unique_extrema(
            [float(w) for w in weights], step=3.0, decimals=0, min_val=10.0
        )
        s_name = (custom_series_names[0] if custom_series_names else "Share")
        series = (ChartSeries(name=s_name, values=vals),)

    elif chosen_type == "dual_axis":
        base_cats = custom_cats or rng.choice(tmpl.time_categories)
        n_cats = min(len(base_cats), rng.randint(5, 6))
        categories = tuple(base_cats[:n_cats])
        if not schema.get("x_label"):
            x_label = "Month" if base_cats[0] in ("Jan", "Feb", "Mar") else "Period"
        if not schema.get("title"):
            title = f"{tmpl.y_label} vs Efficiency Rate by {x_label}"
        secondary_y_label = str(schema.get("secondary_y_label") or "Margin Rate")
        secondary_unit = str(
            schema.get("secondary_unit") if schema.get("secondary_unit") is not None else "%"
        )
        # Support 1+ bar series on the left axis plus 1 line series on the right axis.
        if custom_series_names and len(custom_series_names) >= 2:
            bar_names = list(custom_series_names[:-1])
            line_name = str(custom_series_names[-1])
        else:
            bar_names = [f"{tmpl.y_label} (Bar)"]
            line_name = f"{secondary_y_label} (Line)"
        s_list = []
        for b_name in bar_names:
            raw_b = [rng.uniform(lo, hi) for _ in range(n_cats)]
            b_vals = _ensure_unique_extrema(
                raw_b, step=step, decimals=decimals, min_val=max(10.0, lo * 0.5)
            )
            s_list.append(ChartSeries(name=b_name, values=b_vals))
        # Deliberately choose a different numeric scale (e.g. 8% - 44%) for the right axis!
        sec_lo, sec_hi = 8.0, 44.0
        raw_sec = [rng.uniform(sec_lo, sec_hi) for _ in range(n_cats)]
        sec_vals = _ensure_unique_extrema(raw_sec, step=1.0, decimals=1, min_val=4.0)
        # Ensure peak of right-axis line is distinct and well separated from runner-up.
        sec_sorted = sorted(range(n_cats), key=lambda idx: sec_vals[idx], reverse=True)
        if sec_vals[sec_sorted[0]] - sec_vals[sec_sorted[1]] < 4.0:
            sv = list(sec_vals)
            sv[sec_sorted[0]] = _round_val(sv[sec_sorted[0]] + 5.5, 1)
            sec_vals = tuple(sv)
        s_list.append(ChartSeries(name=line_name, values=sec_vals))
        series = tuple(s_list)
        secondary_series_indices = (len(series) - 1,)

    elif chosen_type == "waterfall":
        if custom_cats and len(custom_cats) >= 5:
            categories = tuple(custom_cats[:7])
        else:
            waterfall_pools = (
                ("FY25 Base", "New Logos", "Expansion", "FX Impact", "Churn", "FY26 Net"),
                ("Q1 Open", "Enterprise", "Mid-Market", "Discounts", "Refunds", "Q1 Close"),
                ("Baseline", "Cache Opt", "Batching", "Queueing", "Retries", "Current"),
            )
            categories = rng.choice(waterfall_pools)
        if not schema.get("title"):
            title = f"{tmpl.y_label} Bridge Analysis"
        if not schema.get("x_label"):
            x_label = "Bridge Component"
        n_steps = len(categories)
        base_val = _round_val(rng.uniform(max(80.0, lo * 1.6), hi * 0.85), decimals)
        deltas: list[float] = []
        running = base_val
        n_deltas = n_steps - 2
        for d_idx in range(n_deltas):
            # Mix positive and negative deltas while keeping cumulative positive & clear.
            sign = 1.0 if d_idx % 2 == 0 else -1.0
            mag = rng.uniform(max(8.0, base_val * 0.09), max(24.0, base_val * 0.28))
            if sign < 0 and running - mag < base_val * 0.35:
                mag = max(6.0, running * 0.22)
            dv = _round_val(sign * mag, decimals)
            if abs(dv) < 1.0:
                dv = sign * 5.0
            deltas.append(dv)
            running = _round_val(running + dv, decimals)
        closing_val = _round_val(base_val + sum(deltas), decimals)
        wf_vals = tuple([base_val, *deltas, closing_val])
        waterfall_roles, waterfall_cumulative = _compute_waterfall_cumulative(
            wf_vals, decimals=decimals
        )
        s_name = custom_series_names[0] if custom_series_names else "Bridge"
        series = (ChartSeries(name=s_name, values=wf_vals),)

    elif chosen_type == "heatmap":
        row_pool = custom_cats or rng.choice(tmpl.categories_pool)
        n_rows = min(len(row_pool), rng.randint(4, 5))
        categories = tuple(row_pool[:n_rows])
        if custom_series_names and len(custom_series_names) >= 3:
            col_names = list(custom_series_names[:5])
        else:
            col_names = list(rng.choice((("Q1", "Q2", "Q3", "Q4"), ("Tier A", "Tier B", "Tier C", "Tier D"))))
        if not schema.get("title"):
            title = f"{tmpl.y_label} Intensity Matrix"
        s_list = []
        for c_name in col_names:
            raw_vals = [rng.uniform(lo, hi) for _ in range(n_rows)]
            vals = _ensure_unique_extrema(
                raw_vals, step=step, decimals=decimals, min_val=max(5.0, lo * 0.4)
            )
            s_list.append(ChartSeries(name=c_name, values=vals))
        series = tuple(s_list)

    elif chosen_type == "scatter_regression":
        n_pts = rng.randint(8, 10)
        categories = tuple(f"P{i + 1}" for i in range(n_pts))
        if not schema.get("title"):
            title = f"{tmpl.y_label} vs Load with OLS Regression"
        if not schema.get("x_label"):
            x_label = f"Load ({x_unit})" if x_unit else "Input Load"
        x_lo, x_hi = tmpl.x_range
        x_step = (x_hi - x_lo) / (n_pts + 1)
        xs = tuple(
            _round_val(x_lo + (i + 1) * x_step + rng.uniform(-0.15 * x_step, 0.15 * x_step), 1)
            for i in range(n_pts)
        )
        span_y = hi - lo
        true_slope = rng.choice((1.0, -1.0)) * rng.uniform(0.55, 0.85) * (span_y / max(1.0, x_hi - x_lo))
        true_intercept = (lo + 0.18 * span_y - true_slope * x_lo) if true_slope > 0 else (hi - 0.18 * span_y - true_slope * x_lo)
        noise_amp = 0.045 * span_y
        ys_list = [
            _round_val(max(5.0, true_slope * xv + true_intercept + rng.uniform(-noise_amp, noise_amp)), decimals)
            for xv in xs
        ]
        # Inject 1 clear outlier with large residual (easy to identify visually & mathematically).
        outlier_idx = rng.randint(1, n_pts - 2)
        pred_out = true_slope * xs[outlier_idx] + true_intercept
        outlier_shift = 0.42 * span_y * (1.0 if pred_out < (lo + hi) / 2.0 else -1.0)
        ys_list[outlier_idx] = _round_val(max(5.0, pred_out + outlier_shift), decimals)
        ys = _ensure_unique_extrema(ys_list, step=step, decimals=decimals, min_val=5.0)
        # Re-check residual so outlier_idx remains strictly the largest OLS residual.
        slope, intercept, r_sq = _compute_ols(xs, ys)
        residuals = [abs(yv - (slope * xv + intercept)) for xv, yv in zip(xs, ys)]
        top_out_idx = max(range(n_pts), key=lambda idx: residuals[idx])
        regression_stats = {
            "slope": slope,
            "intercept": intercept,
            "r_squared": r_sq,
            "outlier_indices": [top_out_idx],
            "outlier_points": [
                {
                    "category": categories[top_out_idx],
                    "x": xs[top_out_idx],
                    "y": ys[top_out_idx],
                    "residual": round(residuals[top_out_idx], 4),
                }
            ],
        }
        s_name = custom_series_names[0] if custom_series_names else "Observed"
        series = (ChartSeries(name=s_name, values=ys, x_values=xs),)

    elif chosen_type == "annotated_timeseries":
        base_cats = custom_cats or ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug")
        n_cats = min(len(base_cats), rng.randint(6, 8))
        categories = tuple(base_cats[:n_cats])
        if not schema.get("x_label"):
            x_label = "Month"
        if not schema.get("title"):
            title = f"{tmpl.y_label} Trajectory & Regime Events"
        if custom_series_names and len(custom_series_names) >= 1:
            chosen_names = list(custom_series_names[:2])
        else:
            chosen_names = [tmpl.series_pool[0], tmpl.series_pool[1]]
        s_list = []
        for idx, s_name in enumerate(chosen_names):
            t_choice = "peak_middle" if idx == 0 else rng.choice(("increasing", "decreasing"))
            vals = _generate_trend_series(
                n_cats, lo=lo, hi=hi, decimals=decimals, trend=t_choice, rng=rng
            )
            s_list.append(ChartSeries(name=s_name, values=vals))
        series = tuple(s_list)
        # Place 1 shaded regime band and 1 event callout marker at clean interior indices.
        reg_start = max(1, n_cats // 3)
        reg_end = min(n_cats - 1, reg_start + 2)
        ev_idx = min(n_cats - 2, max(1, reg_start))
        regime_label = rng.choice(("Promo Window", "Peak Season", "Migration Phase", "Rate Hike"))
        event_label = rng.choice(("v2.4 Launch", "Pricing Change", "Cache Rollout", "Policy Cutover"))
        regime_bands = (
            {
                "label": regime_label,
                "start_idx": reg_start,
                "end_idx": reg_end,
                "start_category": categories[reg_start],
                "end_category": categories[reg_end],
            },
        )
        event_annotations = (
            {
                "label": event_label,
                "index": ev_idx,
                "category": categories[ev_idx],
                "series_idx": 0,
                "series": series[0].name,
                "value": series[0].values[ev_idx],
            },
        )

    else:  # data_table
        base_cats = custom_cats or rng.choice(tmpl.categories_pool)
        n_cats = min(len(base_cats), rng.randint(4, 5))
        categories = tuple(base_cats[:n_cats])
        if custom_series_names and len(custom_series_names) >= 2:
            chosen_names = list(custom_series_names[:4])
        else:
            n_cols = rng.randint(2, 4)
            pool = list(tmpl.series_pool)
            rng.shuffle(pool)
            chosen_names = pool[:n_cols]
        s_list = []
        for s_name in chosen_names:
            raw_vals = [rng.uniform(lo, hi) for _ in range(n_cats)]
            vals = _ensure_unique_extrema(raw_vals, step=step, decimals=decimals, min_val=max(5.0, lo * 0.5))
            s_list.append(ChartSeries(name=s_name, values=vals))
        series = tuple(s_list)

    # Controlled ~10% ties on categorical charts (or forced via extra['force_tie']).
    tie_eligible = chosen_type in (
        "bar",
        "grouped_bar",
        "stacked_bar",
        "pie",
        "data_table",
        "dual_axis",
        "heatmap",
    )
    if tie_eligible and len(categories) >= 4 and series:
        should_tie = False
        tie_mode: Literal["argmax", "argmin"] = "argmax"
        if requested_tie_mode is not None:
            should_tie = True
            tie_mode = requested_tie_mode
        elif allow_controlled_ties and tie_probability > 0.0 and rng.random() < tie_probability:
            should_tie = True
            tie_mode = rng.choice(("argmax", "argmin"))
        if should_tie:
            s0 = series[0]
            if chosen_type == "stacked_bar":
                # Create a clean 2-way tie in stacked totals by aligning two categories' totals.
                totals = [sum(s.values[i] for s in series) for i in range(len(categories))]
                tied_totals = _inject_controlled_tie(
                    totals,
                    mode=tie_mode,
                    step=step,
                    decimals=decimals,
                    min_val=max(10.0, lo),
                    rng=rng,
                )
                s0_vals = list(s0.values)
                for c_idx in range(len(categories)):
                    other_sum = sum(s.values[c_idx] for s in series[1:])
                    s0_vals[c_idx] = max(5.0, _round_val(tied_totals[c_idx] - other_sum, decimals))
                series = (ChartSeries(name=s0.name, values=tuple(s0_vals), x_values=s0.x_values), *series[1:])
            else:
                tied_vals = _inject_controlled_tie(
                    s0.values,
                    mode=tie_mode,
                    step=step,
                    decimals=decimals,
                    min_val=10.0 if chosen_type == "pie" else max(5.0, lo * 0.4),
                    rng=rng,
                )
                series = (ChartSeries(name=s0.name, values=tied_vals, x_values=s0.x_values), *series[1:])
            controlled_tie = True
            tied_extremum_mode = tie_mode

    chart = ChartSpec(
        chart_type=chosen_type,
        title=title,
        x_label=x_label,
        y_label=y_label,
        unit=unit,
        categories=categories,
        series=series,
        data_labels_shown=data_labels_shown,
        palette_id=palette.palette_id,
        layout_variant=layout_variant,
        topic=tmpl.topic,
        x_unit=x_unit,
        trend_hint=trend_hint,
        secondary_y_label=secondary_y_label,
        secondary_unit=secondary_unit,
        secondary_series_indices=secondary_series_indices,
        waterfall_roles=waterfall_roles,
        waterfall_cumulative=waterfall_cumulative,
        regression_stats=regression_stats,
        event_annotations=event_annotations,
        regime_bands=regime_bands,
        controlled_tie=controlled_tie,
        tied_extremum_mode=tied_extremum_mode,
    )
    colliding = tuple(sorted(detect_colliding_value_labels(chart)))
    if colliding:
        chart = replace(chart, colliding_label_points=colliding)
    return chart


def _nice_ticks(min_val: float, max_val: float, count: int = 5) -> list[float]:
    """Compute human-readable axis ticks spanning [min_val, max_val]."""
    if max_val <= min_val:
        max_val = min_val + 10.0
    span = max_val - min_val
    raw_step = span / max(1, count)
    mag = 10.0 ** math.floor(math.log10(raw_step))
    norm = raw_step / mag
    if norm <= 1.0:
        nice_step = 1.0 * mag
    elif norm <= 2.0:
        nice_step = 2.0 * mag
    elif norm <= 2.5:
        nice_step = 2.5 * mag
    elif norm <= 5.0:
        nice_step = 5.0 * mag
    else:
        nice_step = 10.0 * mag

    start = math.floor(min_val / nice_step) * nice_step
    end = math.ceil(max_val / nice_step) * nice_step
    ticks: list[float] = []
    cur = start
    guard = 0
    while cur <= end + nice_step * 1e-6 and guard < 20:
        ticks.append(round(cur, 6))
        cur += nice_step
        guard += 1
    if len(ticks) < 2:
        ticks = [round(min_val, 6), round(max_val, 6)]
    return ticks


def _esc(text: Any) -> str:
    return html_lib.escape(str(text), quote=True)


def _render_legend_svg(
    items: Sequence[tuple[str, str]],
    *,
    palette: ChartPalette,
    x: float,
    y: float,
    orientation: Literal["horizontal", "vertical"] = "horizontal",
) -> str:
    parts: list[str] = ['<g class="legend">']
    if orientation == "horizontal":
        cur_x = x
        for label, color in items:
            parts.append(
                f'<rect x="{cur_x:.1f}" y="{y - 10:.1f}" width="12" height="12" rx="2" fill="{color}" />'
            )
            parts.append(
                f'<text x="{cur_x + 18:.1f}" y="{y:.1f}" class="legend-text">{_esc(label)}</text>'
            )
            cur_x += max(96.0, len(label) * 7.8 + 38.0)
    else:
        cur_y = y
        for label, color in items:
            parts.append(
                f'<rect x="{x:.1f}" y="{cur_y - 10:.1f}" width="12" height="12" rx="2" fill="{color}" />'
            )
            parts.append(
                f'<text x="{x + 18:.1f}" y="{cur_y:.1f}" class="legend-text">{_esc(label)}</text>'
            )
            cur_y += 24.0
    parts.append("</g>")
    return "\n".join(parts)


def _cartesian_plot_bounds(
    chart: ChartSpec,
    *,
    width: int = 960,
    height: int = 560,
) -> tuple[float, float, float, float, bool, bool]:
    """Compute exact Cartesian plot box ``(plot_x, plot_y, plot_w, plot_h, right_legend, bottom_legend)``."""
    w = max(360, int(width))
    h = max(220, int(height))
    has_right_axis = chart.chart_type == "dual_axis"
    has_colorbar = chart.chart_type == "heatmap"
    right_legend = (
        not has_right_axis
        and not has_colorbar
        and chart.layout_variant == "wide_right_legend"
        and chart.chart_type
        in (
            "grouped_bar",
            "stacked_bar",
            "line",
            "scatter",
            "annotated_timeseries",
        )
    )
    bottom_legend = (
        chart.layout_variant == "compact_bottom_legend"
        and chart.chart_type
        in (
            "grouped_bar",
            "stacked_bar",
            "line",
            "scatter",
            "dual_axis",
            "annotated_timeseries",
        )
    )
    margin_left = 104.0 if chart.chart_type == "heatmap" else 88.0
    if right_legend:
        margin_right = 185.0
    elif has_right_axis:
        margin_right = 92.0
    elif has_colorbar:
        margin_right = 106.0
    else:
        margin_right = 40.0
    needs_top_legend = (
        not right_legend
        and not bottom_legend
        and not has_colorbar
        and len(chart.series) > 1
    )
    margin_top = 104.0 if needs_top_legend else 84.0
    if chart.chart_type == "annotated_timeseries":
        margin_top = max(margin_top, 112.0)
    margin_bottom = 96.0 if bottom_legend else 72.0
    return (
        margin_left,
        margin_top,
        max(120.0, w - margin_left - margin_right),
        max(90.0, h - margin_top - margin_bottom),
        right_legend,
        bottom_legend,
    )


def _boxes_overlap(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
    *,
    pad: float = 0.0,
) -> bool:
    """Return True if two axis-aligned 2D boxes overlap (optionally inflated by ``pad``)."""
    return not (
        a[2] + pad <= b[0]
        or b[2] + pad <= a[0]
        or a[3] + pad <= b[1]
        or b[3] + pad <= a[1]
    )


def _segment_intersects_box(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    box: tuple[float, float, float, float],
) -> bool:
    """Exact Liang-Barsky check for line segment ``(x1,y1)-(x2,y2)`` intersecting ``box``."""
    xmin, ymin, xmax, ymax = box
    dx = x2 - x1
    dy = y2 - y1
    t0, t1 = 0.0, 1.0
    for p, q in (
        (-dx, x1 - xmin),
        (dx, xmax - x1),
        (-dy, y1 - ymin),
        (dy, ymax - y1),
    ):
        if abs(p) < 1e-12:
            if q < 0.0:
                return False
        else:
            r = q / p
            if p < 0.0:
                if r > t1:
                    return False
                if r > t0:
                    t0 = r
            else:
                if r < t0:
                    return False
                if r < t1:
                    t1 = r
    return t0 <= t1


def _estimate_val_label_box(px: float, ly: float, text: str) -> tuple[float, float, float, float]:
    """Conservative 2D SVG bounding box for centered 11px monospace ``.val-label`` text.

    Digits and uppercase characters sit on the SVG baseline ``ly`` (no descenders) with
    ~9px cap height and ~6.8px monospace character advance.
    """
    width = max(12.0, len(text) * 7.0 + 3.0)
    half_w = width / 2.0
    return (px - half_w, ly - 9.5, px + half_w, ly + 1.0)


def detect_colliding_value_labels(
    chart: ChartSpec,
    *,
    width: int = 960,
    height: int = 560,
) -> frozenset[tuple[int, int]]:
    """Detect ``(series_idx, point_idx)`` value labels that collide or cannot be legibly rendered.

    Checks exact 2D SVG bounding boxes in the rendered coordinate space for ``line`` and
    ``scatter`` charts (label-vs-label overlap, label-vs-marker overlap, label-vs-other-series
    polyline crossing, and plot-boundary clipping) as well as suppressed narrow ``stacked_bar``
    segment labels.
    """
    if not chart.data_labels_shown or not chart.series or not chart.categories:
        return frozenset()

    if chart.chart_type not in (
        "line",
        "scatter",
        "stacked_bar",
        "scatter_regression",
        "annotated_timeseries",
        "dual_axis",
    ):
        return frozenset()

    plot_x, plot_y, plot_w, plot_h, _, _ = _cartesian_plot_bounds(
        chart, width=width, height=height
    )
    colliding: set[tuple[int, int]] = set()

    if chart.chart_type == "dual_axis":
        prim_idxs, sec_idxs = _dual_axis_split_indices(chart)
        prim_vals = [v for i in prim_idxs for v in chart.series[i].values]
        sec_vals = [v for i in sec_idxs for v in chart.series[i].values]

        l_ticks = _nice_ticks(0.0, (max(prim_vals) * 1.18) if prim_vals else 10.0, count=5)
        l_min, l_max = l_ticks[0], l_ticks[-1]
        l_span = max(1e-9, l_max - l_min)

        r_raw_min = min(sec_vals) if sec_vals else 0.0
        r_raw_max = max(sec_vals) if sec_vals else 100.0
        r_pad = max(2.0, (r_raw_max - r_raw_min) * 0.18)
        r_ticks = _nice_ticks(max(0.0, r_raw_min - r_pad), r_raw_max + r_pad, count=5)
        r_min, r_max = r_ticks[0], r_ticks[-1]
        r_span = max(1e-9, r_max - r_min)

        n_cats = len(chart.categories)
        slot = plot_w / max(1, n_cats)
        n_bar_ser = max(1, len(prim_idxs))
        group_w = min(slot * 0.64, 72.0 * n_bar_ser)
        gap = 3.0 if n_bar_ser > 1 else 0.0
        bar_w = max(8.0, (group_w - gap * (n_bar_ser - 1)) / n_bar_ser)
        show_bar_labels = dual_axis_bar_labels_shown(chart)

        label_boxes: list[tuple[int, int, tuple[float, float, float, float]]] = []
        marker_boxes: list[tuple[int, int, tuple[float, float, float, float]]] = []
        line_polylines: list[tuple[int, list[tuple[float, float]]]] = []

        if show_bar_labels:
            for c_idx in range(n_cats):
                cx = plot_x + (c_idx + 0.5) * slot
                g_left = cx - group_w / 2.0
                for b_pos, s_idx in enumerate(prim_idxs):
                    val = chart.series[s_idx].values[c_idx]
                    bx = g_left + b_pos * (bar_w + gap)
                    bh = max(1.0, ((val - l_min) / l_span) * plot_h)
                    by = plot_y + plot_h - bh
                    ly = min(plot_y + plot_h - 4.0, by + 14.0)
                    lbox = _estimate_val_label_box(bx + bar_w / 2.0, ly, _format_num(val))
                    if bh < 16.0:
                        colliding.add((s_idx, c_idx))
                    label_boxes.append((s_idx, c_idx, lbox))

        for s_idx in sec_idxs:
            ser = chart.series[s_idx]
            pts_xy: list[tuple[float, float]] = []
            for c_idx, val in enumerate(ser.values):
                px = plot_x + (c_idx + 0.5) * slot
                py = plot_y + plot_h - ((val - r_min) / r_span) * plot_h
                pts_xy.append((px, py))
                marker_boxes.append((s_idx, c_idx, (px - 5.5, py - 5.5, px + 5.5, py + 5.5)))
                ly = max(plot_y + 14.0, py - 10.0)
                label_boxes.append((s_idx, c_idx, _estimate_val_label_box(px, ly, _format_num(val))))
            line_polylines.append((s_idx, pts_xy))

        for i, (s_i, c_i, box_i) in enumerate(label_boxes):
            if (
                box_i[0] < plot_x + 1.0
                or box_i[2] > plot_x + plot_w - 1.0
                or box_i[1] < plot_y + 1.0
                or box_i[3] > plot_y + plot_h - 1.0
            ):
                colliding.add((s_i, c_i))
            for j in range(i + 1, len(label_boxes)):
                s_j, c_j, box_j = label_boxes[j]
                if _boxes_overlap(box_i, box_j, pad=1.5):
                    colliding.add((s_i, c_i))
                    colliding.add((s_j, c_j))
            for ms, mc, mbox in marker_boxes:
                pad_m = 0.0 if (ms == s_i and mc == c_i) else 1.0
                if _boxes_overlap(box_i, mbox, pad=pad_m):
                    colliding.add((s_i, c_i))
                    break
            if (s_i, c_i) not in colliding:
                for line_s, pts_xy in line_polylines:
                    if line_s == s_i:
                        continue
                    for seg_idx in range(len(pts_xy) - 1):
                        ax, ay = pts_xy[seg_idx]
                        bx, by = pts_xy[seg_idx + 1]
                        if _segment_intersects_box(ax, ay, bx, by, box_i):
                            colliding.add((s_i, c_i))
                            break
                    if (s_i, c_i) in colliding:
                        break
        return frozenset(colliding)

    if chart.chart_type == "stacked_bar":
        n_cats = len(chart.categories)
        totals = [sum(s.values[i] for s in chart.series) for i in range(n_cats)]
        y_max_raw = max(totals) * 1.15 if totals else 10.0
        ticks = _nice_ticks(0.0, y_max_raw, count=5)
        y_min, y_max = ticks[0], ticks[-1]
        span = max(1e-9, y_max - y_min)
        for c_idx in range(n_cats):
            cum = 0.0
            for s_idx, ser in enumerate(chart.series):
                val = ser.values[c_idx]
                y0 = plot_y + plot_h - ((cum - y_min) / span) * plot_h
                cum += val
                y1 = plot_y + plot_h - ((cum - y_min) / span) * plot_h
                seg_h = max(1.0, y0 - y1)
                if seg_h < 18.0:
                    colliding.add((s_idx, c_idx))
        return frozenset(colliding)

    if chart.chart_type in ("line", "annotated_timeseries"):
        all_vals = [v for s in chart.series for v in s.values]
        raw_min = min(all_vals) if all_vals else 0.0
        raw_max = max(all_vals) if all_vals else 10.0
        pad = max(5.0, (raw_max - raw_min) * 0.14)
        ticks = _nice_ticks(max(0.0, raw_min - pad), raw_max + pad, count=5)
        y_min, y_max = ticks[0], ticks[-1]
        n_cats = len(chart.categories)
        pad_x = 36.0
        usable_w = max(1.0, plot_w - 2.0 * pad_x)
        step_x = usable_w / max(1, n_cats - 1)
        span = max(1e-9, y_max - y_min)

        series_pts: list[list[tuple[float, float]]] = []
        marker_boxes: list[tuple[int, int, tuple[float, float, float, float]]] = []
        label_boxes: list[tuple[int, int, tuple[float, float, float, float]]] = []

        for s_idx, ser in enumerate(chart.series):
            pts_xy: list[tuple[float, float]] = []
            for c_idx, val in enumerate(ser.values):
                px = plot_x + pad_x + c_idx * step_x
                py = plot_y + plot_h - ((val - y_min) / span) * plot_h
                pts_xy.append((px, py))
                marker_boxes.append((s_idx, c_idx, (px - 5.5, py - 5.5, px + 5.5, py + 5.5)))
                dy = -10.0 if s_idx % 2 == 0 else 16.0
                ly = max(plot_y + 13.0, min(plot_y + plot_h - 6.0, py + dy))
                label_boxes.append((s_idx, c_idx, _estimate_val_label_box(px, ly, _format_num(val))))
            series_pts.append(pts_xy)

        for i, (s_i, c_i, box_i) in enumerate(label_boxes):
            # Plot boundary clip check.
            if (
                box_i[0] < plot_x + 1.0
                or box_i[2] > plot_x + plot_w - 1.0
                or box_i[1] < plot_y + 1.0
                or box_i[3] > plot_y + plot_h - 1.0
            ):
                colliding.add((s_i, c_i))
            # Label-vs-label overlap check.
            for j in range(i + 1, len(label_boxes)):
                s_j, c_j, box_j = label_boxes[j]
                if _boxes_overlap(box_i, box_j, pad=1.5):
                    colliding.add((s_i, c_i))
                    colliding.add((s_j, c_j))
            # Label-vs-marker overlap check (tight on own marker, padded on other markers).
            for ms, mc, mbox in marker_boxes:
                pad_m = 0.0 if (ms == s_i and mc == c_i) else 1.0
                if _boxes_overlap(box_i, mbox, pad=pad_m):
                    colliding.add((s_i, c_i))
                    break
            # Label-vs-other-series polyline segment check.
            if (s_i, c_i) not in colliding:
                for other_s, pts_xy in enumerate(series_pts):
                    if other_s == s_i:
                        continue
                    for seg_idx in range(len(pts_xy) - 1):
                        ax, ay = pts_xy[seg_idx]
                        bx, by = pts_xy[seg_idx + 1]
                        if _segment_intersects_box(ax, ay, bx, by, box_i):
                            colliding.add((s_i, c_i))
                            break
                    if (s_i, c_i) in colliding:
                        break
        return frozenset(colliding)

    # chart.chart_type == "scatter"
    all_x = [
        x
        for s in chart.series
        for x in (s.x_values or tuple(float(i + 1) for i in range(len(s.values))))
    ]
    all_y = [v for s in chart.series for v in s.values]
    x_pad = max(2.0, (max(all_x) - min(all_x)) * 0.12) if all_x else 1.0
    y_pad = max(5.0, (max(all_y) - min(all_y)) * 0.14) if all_y else 5.0
    x_ticks = _nice_ticks(max(0.0, min(all_x) - x_pad), max(all_x) + x_pad, count=5)
    y_ticks = _nice_ticks(max(0.0, min(all_y) - y_pad), max(all_y) + y_pad, count=5)
    x_min, x_max = x_ticks[0], x_ticks[-1]
    y_min, y_max = y_ticks[0], y_ticks[-1]
    x_span = max(1e-9, x_max - x_min)
    y_span = max(1e-9, y_max - y_min)

    marker_boxes = []
    label_boxes = []
    for s_idx, ser in enumerate(chart.series):
        xs = ser.x_values or tuple(float(i + 1) for i in range(len(ser.values)))
        for p_idx, (xv, yv) in enumerate(zip(xs, ser.values)):
            px = plot_x + ((xv - x_min) / x_span) * plot_w
            py = plot_y + plot_h - ((yv - y_min) / y_span) * plot_h
            marker_boxes.append((s_idx, p_idx, (px - 6.5, py - 6.5, px + 6.5, py + 6.5)))
            lbl = f"{chart.categories[p_idx]}:{_format_num(yv)}"
            ly = max(plot_y + 13.0, py - 9.0)
            label_boxes.append((s_idx, p_idx, _estimate_val_label_box(px, ly, lbl)))

    for i, (s_i, p_i, box_i) in enumerate(label_boxes):
        if (
            box_i[0] < plot_x + 1.0
            or box_i[2] > plot_x + plot_w - 1.0
            or box_i[1] < plot_y + 1.0
            or box_i[3] > plot_y + plot_h - 1.0
        ):
            colliding.add((s_i, p_i))
        for j in range(i + 1, len(label_boxes)):
            s_j, p_j, box_j = label_boxes[j]
            if _boxes_overlap(box_i, box_j, pad=1.5):
                colliding.add((s_i, p_i))
                colliding.add((s_j, p_j))
        for ms, mp, mbox in marker_boxes:
            pad_m = 0.0 if (ms == s_i and mp == p_i) else 1.0
            if _boxes_overlap(box_i, mbox, pad=pad_m):
                colliding.add((s_i, p_i))
                break

    return frozenset(colliding)


def render_chart_svg(
    chart: ChartSpec,
    *,
    width: int = 960,
    height: int = 560,
) -> str:
    """Render a :class:`ChartSpec` into a crisp, standalone pure-SVG string (zero network)."""
    palette = PALETTES.get(chart.palette_id, PALETTES["corporate_blue"])
    w = max(360, int(width))
    h = max(220, int(height))

    unit_suffix = f" ({chart.unit})" if chart.unit else ""
    y_axis_title = f"{chart.y_label}{unit_suffix}"

    boxed = chart.layout_variant == "boxed_editorial"
    plot_x, plot_y, plot_w, plot_h, right_legend, bottom_legend = _cartesian_plot_bounds(
        chart, width=w, height=h
    )
    colliding_labels = detect_colliding_value_labels(chart, width=w, height=h)
    dual_attr = ' data-dual-axis="true"' if chart.chart_type == "dual_axis" else ""

    svg: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}" data-chart-type="{_esc(chart.chart_type)}"{dual_attr}>',
        "<style>",
        f"  .title {{ font-family: {palette.font_family}; font-size: 20px; font-weight: 700; fill: {palette.text}; }}",
        f"  .subtitle {{ font-family: {palette.font_family}; font-size: 12px; fill: {palette.muted_text}; }}",
        f"  .axis-label {{ font-family: {palette.font_family}; font-size: 13px; font-weight: 600; fill: {palette.text}; }}",
        f"  .tick {{ font-family: {palette.font_family}; font-size: 12px; fill: {palette.muted_text}; }}",
        f"  .val-label {{ font-family: {palette.mono_font_family}; font-size: 11px; font-weight: 600; fill: {palette.text}; }}",
        f"  .val-label-inv {{ font-family: {palette.mono_font_family}; font-size: 11px; font-weight: 600; fill: #ffffff; }}",
        f"  .legend-text {{ font-family: {palette.font_family}; font-size: 12px; fill: {palette.text}; }}",
        f"  .tbl-hdr {{ font-family: {palette.font_family}; font-size: 13px; font-weight: 700; fill: {palette.table_header_text}; }}",
        f"  .tbl-cell {{ font-family: {palette.font_family}; font-size: 13px; fill: {palette.text}; }}",
        f"  .tbl-num {{ font-family: {palette.mono_font_family}; font-size: 13px; fill: {palette.text}; }}",
        f"  .annot-label {{ font-family: {palette.font_family}; font-size: 11px; font-weight: 700; fill: {palette.text}; }}",
        "</style>",
        f'<rect x="0" y="0" width="{w}" height="{h}" fill="{palette.bg}" />',
    ]

    if boxed:
        svg.append(
            f'<rect x="14" y="14" width="{w - 28}" height="{h - 28}" rx="8" '
            f'fill="none" stroke="{palette.border}" stroke-width="1.5" />'
        )

    # Title block
    svg.append(f'<text x="40" y="44" class="title">{_esc(chart.title)}</text>')
    if chart.chart_type == "dual_axis":
        sec_unit = f" ({chart.secondary_unit})" if chart.secondary_unit else ""
        sec_lbl = chart.secondary_y_label or "Secondary"
        subtitle = f"Left: {chart.y_label}{unit_suffix}  |  Right: {sec_lbl}{sec_unit}"
    elif chart.chart_type == "scatter_regression" and chart.regression_stats:
        rs = chart.regression_stats
        sign = "+" if float(rs.get("intercept", 0.0)) >= 0 else "-"
        subtitle = (
            f"OLS fit: y = {float(rs.get('slope', 0.0)):.3f}x {sign} "
            f"{abs(float(rs.get('intercept', 0.0))):.2f}  |  R² = {float(rs.get('r_squared', 0.0)):.3f}"
        )
    else:
        subtitle = f"{chart.y_label}{unit_suffix} by {chart.x_label}"
    svg.append(f'<text x="40" y="64" class="subtitle">{_esc(subtitle)}</text>')

    # Branch by chart type
    if chart.chart_type == "data_table":
        svg.append(_render_data_table_body(chart, palette, w=w, h=h))
    elif chart.chart_type == "pie":
        svg.append(_render_pie_body(chart, palette, w=w, h=h))
    else:
        svg.append(
            f'<rect x="{plot_x:.1f}" y="{plot_y:.1f}" width="{plot_w:.1f}" height="{plot_h:.1f}" '
            f'fill="{palette.plot_bg}" stroke="{palette.border}" stroke-width="1" />'
        )

        # Legend for multi-series Cartesian charts (heatmap uses numeric color-scale bar instead)
        if len(chart.series) > 1 and chart.chart_type != "heatmap":
            sec_set = set(chart.secondary_series_indices)
            legend_items = [
                (
                    f"{s.name} [Right]"
                    if (chart.chart_type == "dual_axis" and idx in sec_set)
                    else (
                        f"{s.name} [Left]"
                        if chart.chart_type == "dual_axis"
                        else s.name
                    ),
                    palette.series_colors[idx % len(palette.series_colors)],
                )
                for idx, s in enumerate(chart.series)
            ]
            if right_legend:
                svg.append(
                    _render_legend_svg(
                        legend_items,
                        palette=palette,
                        x=plot_x + plot_w + 18,
                        y=plot_y + 20,
                        orientation="vertical",
                    )
                )
            elif bottom_legend:
                svg.append(
                    _render_legend_svg(
                        legend_items,
                        palette=palette,
                        x=plot_x,
                        y=h - 24,
                        orientation="horizontal",
                    )
                )
            else:
                svg.append(
                    _render_legend_svg(
                        legend_items,
                        palette=palette,
                        x=plot_x,
                        y=88,
                        orientation="horizontal",
                    )
                )

        if chart.chart_type == "bar":
            svg.append(
                _render_bar_body(
                    chart, palette, plot_x, plot_y, plot_w, plot_h, y_axis_title=y_axis_title
                )
            )
        elif chart.chart_type == "grouped_bar":
            svg.append(
                _render_grouped_bar_body(
                    chart, palette, plot_x, plot_y, plot_w, plot_h, y_axis_title=y_axis_title
                )
            )
        elif chart.chart_type == "stacked_bar":
            svg.append(
                _render_stacked_bar_body(
                    chart, palette, plot_x, plot_y, plot_w, plot_h, y_axis_title=y_axis_title
                )
            )
        elif chart.chart_type == "line":
            svg.append(
                _render_line_body(
                    chart,
                    palette,
                    plot_x,
                    plot_y,
                    plot_w,
                    plot_h,
                    y_axis_title=y_axis_title,
                    colliding_labels=colliding_labels,
                )
            )
        elif chart.chart_type == "scatter":
            svg.append(
                _render_scatter_body(
                    chart,
                    palette,
                    plot_x,
                    plot_y,
                    plot_w,
                    plot_h,
                    y_axis_title=y_axis_title,
                    colliding_labels=colliding_labels,
                )
            )
        elif chart.chart_type == "dual_axis":
            svg.append(
                _render_dual_axis_body(
                    chart,
                    palette,
                    plot_x,
                    plot_y,
                    plot_w,
                    plot_h,
                    w=w,
                    y_axis_title=y_axis_title,
                )
            )
        elif chart.chart_type == "waterfall":
            svg.append(
                _render_waterfall_body(
                    chart, palette, plot_x, plot_y, plot_w, plot_h, y_axis_title=y_axis_title
                )
            )
        elif chart.chart_type == "heatmap":
            svg.append(
                _render_heatmap_body(
                    chart, palette, plot_x, plot_y, plot_w, plot_h, w=w
                )
            )
        elif chart.chart_type == "scatter_regression":
            svg.append(
                _render_scatter_regression_body(
                    chart,
                    palette,
                    plot_x,
                    plot_y,
                    plot_w,
                    plot_h,
                    y_axis_title=y_axis_title,
                    colliding_labels=colliding_labels,
                )
            )
        elif chart.chart_type == "annotated_timeseries":
            svg.append(
                _render_annotated_timeseries_body(
                    chart,
                    palette,
                    plot_x,
                    plot_y,
                    plot_w,
                    plot_h,
                    y_axis_title=y_axis_title,
                    colliding_labels=colliding_labels,
                )
            )

    svg.append("</svg>")
    return "\n".join(svg)


def _render_y_grid_and_axes(
    *,
    ticks: Sequence[float],
    plot_x: float,
    plot_y: float,
    plot_w: float,
    plot_h: float,
    y_min: float,
    y_max: float,
    palette: ChartPalette,
    y_axis_title: str,
    x_axis_title: str,
    x_title_y: float,
) -> list[str]:
    out: list[str] = []
    span = max(1e-9, y_max - y_min)
    for t in ticks:
        frac = (t - y_min) / span
        py = plot_y + plot_h - frac * plot_h
        out.append(
            f'<line x1="{plot_x:.1f}" y1="{py:.1f}" x2="{plot_x + plot_w:.1f}" y2="{py:.1f}" '
            f'stroke="{palette.grid}" stroke-width="1" />'
        )
        out.append(
            f'<text x="{plot_x - 10:.1f}" y="{py + 4:.1f}" text-anchor="end" class="tick">'
            f"{_esc(_format_num(t))}</text>"
        )
    # Axes spines
    out.append(
        f'<line x1="{plot_x:.1f}" y1="{plot_y:.1f}" x2="{plot_x:.1f}" y2="{plot_y + plot_h:.1f}" '
        f'stroke="{palette.axis}" stroke-width="1.5" />'
    )
    out.append(
        f'<line x1="{plot_x:.1f}" y1="{plot_y + plot_h:.1f}" x2="{plot_x + plot_w:.1f}" '
        f'y2="{plot_y + plot_h:.1f}" stroke="{palette.axis}" stroke-width="1.5" />'
    )
    # Axis titles
    cy = plot_y + plot_h / 2.0
    out.append(
        f'<text x="24" y="{cy:.1f}" text-anchor="middle" class="axis-label" '
        f'transform="rotate(-90 24 {cy:.1f})">{_esc(y_axis_title)}</text>'
    )
    out.append(
        f'<text x="{plot_x + plot_w / 2.0:.1f}" y="{x_title_y:.1f}" text-anchor="middle" '
        f'class="axis-label">{_esc(x_axis_title)}</text>'
    )
    return out


def _render_bar_body(
    chart: ChartSpec,
    palette: ChartPalette,
    plot_x: float,
    plot_y: float,
    plot_w: float,
    plot_h: float,
    *,
    y_axis_title: str,
) -> str:
    vals = chart.series[0].values
    y_max_raw = max(vals) * 1.15 if vals else 10.0
    ticks = _nice_ticks(0.0, y_max_raw, count=5)
    y_min, y_max = ticks[0], ticks[-1]
    parts = _render_y_grid_and_axes(
        ticks=ticks,
        plot_x=plot_x,
        plot_y=plot_y,
        plot_w=plot_w,
        plot_h=plot_h,
        y_min=y_min,
        y_max=y_max,
        palette=palette,
        y_axis_title=y_axis_title,
        x_axis_title=chart.x_label,
        x_title_y=plot_y + plot_h + 44,
    )
    n = len(chart.categories)
    slot = plot_w / max(1, n)
    bar_w = min(72.0, slot * 0.56)
    color = palette.series_colors[0]
    span = max(1e-9, y_max - y_min)

    for idx, (cat, val) in enumerate(zip(chart.categories, vals)):
        cx = plot_x + (idx + 0.5) * slot
        bx = cx - bar_w / 2.0
        bh = max(1.0, ((val - y_min) / span) * plot_h)
        by = plot_y + plot_h - bh
        parts.append(
            f'<rect x="{bx:.1f}" y="{by:.1f}" width="{bar_w:.1f}" height="{bh:.1f}" '
            f'rx="3" fill="{color}" />'
        )
        parts.append(
            f'<text x="{cx:.1f}" y="{plot_y + plot_h + 20:.1f}" text-anchor="middle" class="tick">'
            f"{_esc(cat)}</text>"
        )
        if chart.data_labels_shown:
            parts.append(
                f'<text x="{cx:.1f}" y="{max(plot_y + 14, by - 6):.1f}" text-anchor="middle" '
                f'class="val-label">{_esc(_format_num(val))}</text>'
            )
    return "\n".join(parts)


def _render_grouped_bar_body(
    chart: ChartSpec,
    palette: ChartPalette,
    plot_x: float,
    plot_y: float,
    plot_w: float,
    plot_h: float,
    *,
    y_axis_title: str,
) -> str:
    all_vals = [v for s in chart.series for v in s.values]
    y_max_raw = max(all_vals) * 1.15 if all_vals else 10.0
    ticks = _nice_ticks(0.0, y_max_raw, count=5)
    y_min, y_max = ticks[0], ticks[-1]
    parts = _render_y_grid_and_axes(
        ticks=ticks,
        plot_x=plot_x,
        plot_y=plot_y,
        plot_w=plot_w,
        plot_h=plot_h,
        y_min=y_min,
        y_max=y_max,
        palette=palette,
        y_axis_title=y_axis_title,
        x_axis_title=chart.x_label,
        x_title_y=plot_y + plot_h + 44,
    )
    n_cats = len(chart.categories)
    n_ser = len(chart.series)
    slot = plot_w / max(1, n_cats)
    group_w = slot * 0.72
    gap = 4.0
    bar_w = max(8.0, (group_w - gap * (n_ser - 1)) / max(1, n_ser))
    span = max(1e-9, y_max - y_min)

    for c_idx, cat in enumerate(chart.categories):
        g_left = plot_x + (c_idx + 0.5) * slot - group_w / 2.0
        parts.append(
            f'<text x="{plot_x + (c_idx + 0.5) * slot:.1f}" y="{plot_y + plot_h + 20:.1f}" '
            f'text-anchor="middle" class="tick">{_esc(cat)}</text>'
        )
        for s_idx, ser in enumerate(chart.series):
            val = ser.values[c_idx]
            bx = g_left + s_idx * (bar_w + gap)
            bh = max(1.0, ((val - y_min) / span) * plot_h)
            by = plot_y + plot_h - bh
            color = palette.series_colors[s_idx % len(palette.series_colors)]
            parts.append(
                f'<rect x="{bx:.1f}" y="{by:.1f}" width="{bar_w:.1f}" height="{bh:.1f}" '
                f'rx="2" fill="{color}" />'
            )
            if chart.data_labels_shown:
                parts.append(
                    f'<text x="{bx + bar_w / 2.0:.1f}" y="{max(plot_y + 13, by - 5):.1f}" '
                    f'text-anchor="middle" class="val-label">{_esc(_format_num(val))}</text>'
                )
    return "\n".join(parts)


def _render_stacked_bar_body(
    chart: ChartSpec,
    palette: ChartPalette,
    plot_x: float,
    plot_y: float,
    plot_w: float,
    plot_h: float,
    *,
    y_axis_title: str,
) -> str:
    n_cats = len(chart.categories)
    totals = [sum(s.values[i] for s in chart.series) for i in range(n_cats)]
    y_max_raw = max(totals) * 1.15 if totals else 10.0
    ticks = _nice_ticks(0.0, y_max_raw, count=5)
    y_min, y_max = ticks[0], ticks[-1]
    parts = _render_y_grid_and_axes(
        ticks=ticks,
        plot_x=plot_x,
        plot_y=plot_y,
        plot_w=plot_w,
        plot_h=plot_h,
        y_min=y_min,
        y_max=y_max,
        palette=palette,
        y_axis_title=y_axis_title,
        x_axis_title=chart.x_label,
        x_title_y=plot_y + plot_h + 44,
    )
    slot = plot_w / max(1, n_cats)
    bar_w = min(74.0, slot * 0.56)
    span = max(1e-9, y_max - y_min)

    for c_idx, cat in enumerate(chart.categories):
        cx = plot_x + (c_idx + 0.5) * slot
        bx = cx - bar_w / 2.0
        parts.append(
            f'<text x="{cx:.1f}" y="{plot_y + plot_h + 20:.1f}" text-anchor="middle" class="tick">'
            f"{_esc(cat)}</text>"
        )
        cum = 0.0
        for s_idx, ser in enumerate(chart.series):
            val = ser.values[c_idx]
            y0 = plot_y + plot_h - ((cum - y_min) / span) * plot_h
            cum += val
            y1 = plot_y + plot_h - ((cum - y_min) / span) * plot_h
            seg_h = max(1.0, y0 - y1)
            color = palette.series_colors[s_idx % len(palette.series_colors)]
            parts.append(
                f'<rect x="{bx:.1f}" y="{y1:.1f}" width="{bar_w:.1f}" height="{seg_h:.1f}" '
                f'fill="{color}" stroke="{palette.plot_bg}" stroke-width="0.8" />'
            )
            if chart.data_labels_shown and seg_h >= 18.0:
                parts.append(
                    f'<text x="{cx:.1f}" y="{y1 + seg_h / 2.0 + 4:.1f}" text-anchor="middle" '
                    f'class="val-label-inv">{_esc(_format_num(val))}</text>'
                )
        if chart.data_labels_shown:
            top_y = plot_y + plot_h - ((cum - y_min) / span) * plot_h
            parts.append(
                f'<text x="{cx:.1f}" y="{max(plot_y + 13, top_y - 6):.1f}" text-anchor="middle" '
                f'class="val-label">{_esc(_format_num(cum))}</text>'
            )
    return "\n".join(parts)


def _render_line_body(
    chart: ChartSpec,
    palette: ChartPalette,
    plot_x: float,
    plot_y: float,
    plot_w: float,
    plot_h: float,
    *,
    y_axis_title: str,
    colliding_labels: frozenset[tuple[int, int]] = frozenset(),
) -> str:
    all_vals = [v for s in chart.series for v in s.values]
    raw_min = min(all_vals) if all_vals else 0.0
    raw_max = max(all_vals) if all_vals else 10.0
    pad = max(5.0, (raw_max - raw_min) * 0.14)
    ticks = _nice_ticks(max(0.0, raw_min - pad), raw_max + pad, count=5)
    y_min, y_max = ticks[0], ticks[-1]
    parts = _render_y_grid_and_axes(
        ticks=ticks,
        plot_x=plot_x,
        plot_y=plot_y,
        plot_w=plot_w,
        plot_h=plot_h,
        y_min=y_min,
        y_max=y_max,
        palette=palette,
        y_axis_title=y_axis_title,
        x_axis_title=chart.x_label,
        x_title_y=plot_y + plot_h + 44,
    )
    n_cats = len(chart.categories)
    pad_x = 36.0
    usable_w = max(1.0, plot_w - 2.0 * pad_x)
    step_x = usable_w / max(1, n_cats - 1)
    span = max(1e-9, y_max - y_min)

    for c_idx, cat in enumerate(chart.categories):
        px = plot_x + pad_x + c_idx * step_x
        parts.append(
            f'<line x1="{px:.1f}" y1="{plot_y:.1f}" x2="{px:.1f}" y2="{plot_y + plot_h:.1f}" '
            f'stroke="{palette.grid}" stroke-width="0.8" stroke-dasharray="3,3" />'
        )
        parts.append(
            f'<text x="{px:.1f}" y="{plot_y + plot_h + 20:.1f}" text-anchor="middle" class="tick">'
            f"{_esc(cat)}</text>"
        )

    dash_styles = ("", "6,3", "2,3", "8,3,2,3")
    for s_idx, ser in enumerate(chart.series):
        color = palette.series_colors[s_idx % len(palette.series_colors)]
        pts: list[tuple[float, float, float]] = []
        for c_idx, val in enumerate(ser.values):
            px = plot_x + pad_x + c_idx * step_x
            py = plot_y + plot_h - ((val - y_min) / span) * plot_h
            pts.append((px, py, val))
        poly_str = " ".join(f"{px:.1f},{py:.1f}" for px, py, _ in pts)
        dash = dash_styles[s_idx % len(dash_styles)] if palette.palette_id == "minimal_mono" else ""
        dash_attr = f' stroke-dasharray="{dash}"' if dash else ""
        parts.append(
            f'<polyline fill="none" stroke="{color}" stroke-width="2.6"{dash_attr} points="{poly_str}" />'
        )
        for c_idx, (px, py, val) in enumerate(pts):
            if s_idx % 3 == 0:
                parts.append(
                    f'<circle cx="{px:.1f}" cy="{py:.1f}" r="4.5" fill="{color}" '
                    f'stroke="{palette.plot_bg}" stroke-width="1.5" />'
                )
            elif s_idx % 3 == 1:
                parts.append(
                    f'<rect x="{px - 4:.1f}" y="{py - 4:.1f}" width="8" height="8" fill="{color}" '
                    f'stroke="{palette.plot_bg}" stroke-width="1.5" />'
                )
            else:
                parts.append(
                    f'<polygon points="{px:.1f},{py - 5:.1f} {px + 5:.1f},{py:.1f} '
                    f'{px:.1f},{py + 5:.1f} {px - 5:.1f},{py:.1f}" fill="{color}" '
                    f'stroke="{palette.plot_bg}" stroke-width="1.5" />'
                )
            if chart.data_labels_shown and (s_idx, c_idx) not in colliding_labels:
                dy = -10.0 if s_idx % 2 == 0 else 16.0
                ly = max(plot_y + 13.0, min(plot_y + plot_h - 6.0, py + dy))
                parts.append(
                    f'<text x="{px:.1f}" y="{ly:.1f}" text-anchor="middle" class="val-label">'
                    f"{_esc(_format_num(val))}</text>"
                )
    return "\n".join(parts)


def _render_scatter_body(
    chart: ChartSpec,
    palette: ChartPalette,
    plot_x: float,
    plot_y: float,
    plot_w: float,
    plot_h: float,
    *,
    y_axis_title: str,
    colliding_labels: frozenset[tuple[int, int]] = frozenset(),
) -> str:
    all_x = [x for s in chart.series for x in (s.x_values or tuple(float(i + 1) for i in range(len(s.values))))]
    all_y = [v for s in chart.series for v in s.values]
    x_pad = max(2.0, (max(all_x) - min(all_x)) * 0.12) if all_x else 1.0
    y_pad = max(5.0, (max(all_y) - min(all_y)) * 0.14) if all_y else 5.0
    x_ticks = _nice_ticks(max(0.0, min(all_x) - x_pad), max(all_x) + x_pad, count=5)
    y_ticks = _nice_ticks(max(0.0, min(all_y) - y_pad), max(all_y) + y_pad, count=5)
    x_min, x_max = x_ticks[0], x_ticks[-1]
    y_min, y_max = y_ticks[0], y_ticks[-1]

    parts = _render_y_grid_and_axes(
        ticks=y_ticks,
        plot_x=plot_x,
        plot_y=plot_y,
        plot_w=plot_w,
        plot_h=plot_h,
        y_min=y_min,
        y_max=y_max,
        palette=palette,
        y_axis_title=y_axis_title,
        x_axis_title=chart.x_label,
        x_title_y=plot_y + plot_h + 44,
    )
    x_span = max(1e-9, x_max - x_min)
    y_span = max(1e-9, y_max - y_min)
    for xt in x_ticks:
        px = plot_x + ((xt - x_min) / x_span) * plot_w
        parts.append(
            f'<line x1="{px:.1f}" y1="{plot_y:.1f}" x2="{px:.1f}" y2="{plot_y + plot_h:.1f}" '
            f'stroke="{palette.grid}" stroke-width="1" />'
        )
        parts.append(
            f'<text x="{px:.1f}" y="{plot_y + plot_h + 20:.1f}" text-anchor="middle" class="tick">'
            f"{_esc(_format_num(xt))}</text>"
        )

    for s_idx, ser in enumerate(chart.series):
        color = palette.series_colors[s_idx % len(palette.series_colors)]
        xs = ser.x_values or tuple(float(i + 1) for i in range(len(ser.values)))
        for p_idx, (xv, yv) in enumerate(zip(xs, ser.values)):
            px = plot_x + ((xv - x_min) / x_span) * plot_w
            py = plot_y + plot_h - ((yv - y_min) / y_span) * plot_h
            if s_idx % 3 == 0:
                parts.append(
                    f'<circle cx="{px:.1f}" cy="{py:.1f}" r="5.5" fill="{color}" '
                    f'stroke="{palette.plot_bg}" stroke-width="1.4" />'
                )
            elif s_idx % 3 == 1:
                parts.append(
                    f'<rect x="{px - 5:.1f}" y="{py - 5:.1f}" width="10" height="10" fill="{color}" '
                    f'stroke="{palette.plot_bg}" stroke-width="1.4" />'
                )
            else:
                parts.append(
                    f'<polygon points="{px:.1f},{py - 6:.1f} {px + 6:.1f},{py + 5:.1f} '
                    f'{px - 6:.1f},{py + 5:.1f}" fill="{color}" '
                    f'stroke="{palette.plot_bg}" stroke-width="1.4" />'
                )
            if chart.data_labels_shown and (s_idx, p_idx) not in colliding_labels:
                lbl = f"{chart.categories[p_idx]}:{_format_num(yv)}"
                ly = max(plot_y + 13.0, py - 9.0)
                parts.append(
                    f'<text x="{px:.1f}" y="{ly:.1f}" text-anchor="middle" class="val-label">'
                    f"{_esc(lbl)}</text>"
                )
    return "\n".join(parts)


def _render_pie_body(chart: ChartSpec, palette: ChartPalette, *, w: int, h: int) -> str:
    vals = chart.series[0].values
    total = sum(vals) or 1.0
    cx = w * 0.36
    cy = h * 0.56
    radius = min(w * 0.24, h * 0.34)
    parts: list[str] = []

    angle = -math.pi / 2.0
    legend_items: list[tuple[str, str]] = []
    for idx, (cat, val) in enumerate(zip(chart.categories, vals)):
        frac = val / total
        sweep = frac * 2.0 * math.pi
        end_angle = angle + sweep
        x0 = cx + radius * math.cos(angle)
        y0 = cy + radius * math.sin(angle)
        x1 = cx + radius * math.cos(end_angle)
        y1 = cy + radius * math.sin(end_angle)
        large_arc = 1 if sweep > math.pi else 0
        color = palette.series_colors[idx % len(palette.series_colors)]
        d = (
            f"M {cx:.2f} {cy:.2f} "
            f"L {x0:.2f} {y0:.2f} "
            f"A {radius:.2f} {radius:.2f} 0 {large_arc} 1 {x1:.2f} {y1:.2f} Z"
        )
        parts.append(
            f'<path d="{d}" fill="{color}" stroke="{palette.bg}" stroke-width="2" />'
        )
        mid = angle + sweep / 2.0
        if chart.data_labels_shown:
            lx = cx + radius * 0.64 * math.cos(mid)
            ly = cy + radius * 0.64 * math.sin(mid)
            parts.append(
                f'<text x="{lx:.1f}" y="{ly + 4:.1f}" text-anchor="middle" class="val-label-inv">'
                f"{_esc(_format_num(val))}</text>"
            )
            pct = frac * 100.0
            legend_label = f"{cat}: {_format_num(val)} ({pct:.1f}%)"
        else:
            legend_label = cat
        legend_items.append((legend_label, color))
        angle = end_angle

    # Legend on the right side
    leg_x = cx + radius + 56.0
    leg_y = cy - (len(legend_items) * 28.0) / 2.0 + 14.0
    parts.append(
        _render_legend_svg(legend_items, palette=palette, x=leg_x, y=leg_y, orientation="vertical")
    )
    return "\n".join(parts)


def _render_data_table_body(chart: ChartSpec, palette: ChartPalette, *, w: int, h: int) -> str:
    left = 40.0
    top = 92.0
    table_w = w - 80.0
    n_rows = len(chart.categories)
    n_cols = 1 + len(chart.series)
    row_h = min(56.0, max(36.0, (h - top - 52.0) / (n_rows + 1)))
    col0_w = table_w * 0.28
    other_w = (table_w - col0_w) / max(1, n_cols - 1)

    parts: list[str] = []
    # Header background
    parts.append(
        f'<rect x="{left:.1f}" y="{top:.1f}" width="{table_w:.1f}" height="{row_h:.1f}" '
        f'rx="4" fill="{palette.table_header_bg}" />'
    )
    parts.append(
        f'<text x="{left + 16:.1f}" y="{top + row_h / 2.0 + 5:.1f}" class="tbl-hdr">'
        f"{_esc(chart.x_label)}</text>"
    )
    unit_tag = f" ({chart.unit})" if chart.unit else ""
    for s_idx, ser in enumerate(chart.series):
        col_right = left + col0_w + (s_idx + 1) * other_w - 16.0
        parts.append(
            f'<text x="{col_right:.1f}" y="{top + row_h / 2.0 + 5:.1f}" text-anchor="end" '
            f'class="tbl-hdr">{_esc(ser.name + unit_tag)}</text>'
        )

    for r_idx, cat in enumerate(chart.categories):
        ry = top + (r_idx + 1) * row_h
        bg = palette.table_stripe_bg if r_idx % 2 == 1 else palette.plot_bg
        parts.append(
            f'<rect x="{left:.1f}" y="{ry:.1f}" width="{table_w:.1f}" height="{row_h:.1f}" '
            f'fill="{bg}" stroke="{palette.border}" stroke-width="0.8" />'
        )
        parts.append(
            f'<text x="{left + 16:.1f}" y="{ry + row_h / 2.0 + 5:.1f}" class="tbl-cell">'
            f"{_esc(cat)}</text>"
        )
        for s_idx, ser in enumerate(chart.series):
            val = ser.values[r_idx]
            col_right = left + col0_w + (s_idx + 1) * other_w - 16.0
            parts.append(
                f'<text x="{col_right:.1f}" y="{ry + row_h / 2.0 + 5:.1f}" text-anchor="end" '
                f'class="tbl-num">{_esc(_format_num(val))}</text>'
            )

    # Outer table border
    total_h = row_h * (n_rows + 1)
    parts.append(
        f'<rect x="{left:.1f}" y="{top:.1f}" width="{table_w:.1f}" height="{total_h:.1f}" '
        f'rx="4" fill="none" stroke="{palette.border}" stroke-width="1.5" />'
    )
    return "\n".join(parts)


def _dual_axis_split_indices(chart: ChartSpec) -> tuple[list[int], list[int]]:
    n_ser = len(chart.series)
    if n_ser == 0:
        return ([], [])
    sec = [i for i in chart.secondary_series_indices if 0 <= i < n_ser]
    if not sec and n_ser >= 2:
        sec = [n_ser - 1]
    sec_set = set(sec)
    prim = [i for i in range(n_ser) if i not in sec_set]
    if not prim:
        prim = [0]
    return (prim, sec)


def dual_axis_bar_labels_shown(chart: ChartSpec) -> bool:
    """Return True iff primary bar series on a dual-axis chart actually render value labels."""
    if not chart.data_labels_shown:
        return False
    prim_idxs, _sec_idxs = _dual_axis_split_indices(chart)
    return len(prim_idxs) <= 2


def _render_dual_axis_body(
    chart: ChartSpec,
    palette: ChartPalette,
    plot_x: float,
    plot_y: float,
    plot_w: float,
    plot_h: float,
    *,
    w: int,
    y_axis_title: str,
) -> str:
    prim_idxs, sec_idxs = _dual_axis_split_indices(chart)
    prim_vals = [v for i in prim_idxs for v in chart.series[i].values]
    sec_vals = [v for i in sec_idxs for v in chart.series[i].values]

    l_ticks = _nice_ticks(0.0, (max(prim_vals) * 1.18) if prim_vals else 10.0, count=5)
    l_min, l_max = l_ticks[0], l_ticks[-1]
    l_span = max(1e-9, l_max - l_min)

    r_raw_min = min(sec_vals) if sec_vals else 0.0
    r_raw_max = max(sec_vals) if sec_vals else 100.0
    r_pad = max(2.0, (r_raw_max - r_raw_min) * 0.18)
    r_ticks = _nice_ticks(max(0.0, r_raw_min - r_pad), r_raw_max + r_pad, count=5)
    r_min, r_max = r_ticks[0], r_ticks[-1]
    r_span = max(1e-9, r_max - r_min)

    parts = _render_y_grid_and_axes(
        ticks=l_ticks,
        plot_x=plot_x,
        plot_y=plot_y,
        plot_w=plot_w,
        plot_h=plot_h,
        y_min=l_min,
        y_max=l_max,
        palette=palette,
        y_axis_title=y_axis_title,
        x_axis_title=chart.x_label,
        x_title_y=plot_y + plot_h + 44,
    )

    # Right Y-axis spine, ticks, and title (real independent scale!)
    rx_spine = plot_x + plot_w
    sec_color = palette.series_colors[
        (sec_idxs[0] if sec_idxs else 1) % len(palette.series_colors)
    ]
    parts.append(
        f'<line x1="{rx_spine:.1f}" y1="{plot_y:.1f}" x2="{rx_spine:.1f}" y2="{plot_y + plot_h:.1f}" '
        f'stroke="{sec_color}" stroke-width="1.8" data-axis="right" />'
    )
    for rt in r_ticks:
        frac = (rt - r_min) / r_span
        py = plot_y + plot_h - frac * plot_h
        parts.append(
            f'<line x1="{rx_spine:.1f}" y1="{py:.1f}" x2="{rx_spine + 5:.1f}" y2="{py:.1f}" '
            f'stroke="{sec_color}" stroke-width="1.2" data-axis="right" />'
        )
        parts.append(
            f'<text x="{rx_spine + 9:.1f}" y="{py + 4:.1f}" text-anchor="start" '
            f'class="tick" fill="{sec_color}" data-axis="right">{_esc(_format_num(rt))}</text>'
        )
    sec_unit_sfx = f" ({chart.secondary_unit})" if chart.secondary_unit else ""
    r_title = f"{chart.secondary_y_label or 'Secondary'}{sec_unit_sfx}"
    rcy = plot_y + plot_h / 2.0
    r_title_x = min(float(w) - 16.0, rx_spine + 68.0)
    parts.append(
        f'<text x="{r_title_x:.1f}" y="{rcy:.1f}" text-anchor="middle" class="axis-label" '
        f'fill="{sec_color}" data-axis="right" '
        f'transform="rotate(90 {r_title_x:.1f} {rcy:.1f})">{_esc(r_title)}</text>'
    )

    n_cats = len(chart.categories)
    slot = plot_w / max(1, n_cats)
    n_bar_ser = max(1, len(prim_idxs))
    group_w = min(slot * 0.64, 72.0 * n_bar_ser)
    gap = 3.0 if n_bar_ser > 1 else 0.0
    bar_w = max(8.0, (group_w - gap * (n_bar_ser - 1)) / n_bar_ser)

    for c_idx, cat in enumerate(chart.categories):
        cx = plot_x + (c_idx + 0.5) * slot
        g_left = cx - group_w / 2.0
        parts.append(
            f'<text x="{cx:.1f}" y="{plot_y + plot_h + 20:.1f}" text-anchor="middle" class="tick">'
            f"{_esc(cat)}</text>"
        )
        for b_pos, s_idx in enumerate(prim_idxs):
            val = chart.series[s_idx].values[c_idx]
            bx = g_left + b_pos * (bar_w + gap)
            bh = max(1.0, ((val - l_min) / l_span) * plot_h)
            by = plot_y + plot_h - bh
            color = palette.series_colors[s_idx % len(palette.series_colors)]
            parts.append(
                f'<rect x="{bx:.1f}" y="{by:.1f}" width="{bar_w:.1f}" height="{bh:.1f}" '
                f'rx="2" fill="{color}" fill-opacity="0.82" data-mark-id="bar_s{s_idx}_c{c_idx}" '
                f'data-axis="left" />'
            )
            if dual_axis_bar_labels_shown(chart):
                parts.append(
                    f'<text x="{bx + bar_w / 2.0:.1f}" y="{min(plot_y + plot_h - 4, by + 14):.1f}" '
                    f'text-anchor="middle" class="val-label-inv">{_esc(_format_num(val))}</text>'
                )

    for s_idx in sec_idxs:
        ser = chart.series[s_idx]
        color = palette.series_colors[s_idx % len(palette.series_colors)]
        pts: list[tuple[float, float, float]] = []
        for c_idx, val in enumerate(ser.values):
            px = plot_x + (c_idx + 0.5) * slot
            py = plot_y + plot_h - ((val - r_min) / r_span) * plot_h
            pts.append((px, py, val))
        poly = " ".join(f"{px:.1f},{py:.1f}" for px, py, _ in pts)
        parts.append(
            f'<polyline fill="none" stroke="{color}" stroke-width="2.8" '
            f'points="{poly}" data-axis="right" />'
        )
        for c_idx, (px, py, val) in enumerate(pts):
            parts.append(
                f'<circle cx="{px:.1f}" cy="{py:.1f}" r="5.0" fill="{color}" '
                f'stroke="{palette.plot_bg}" stroke-width="1.8" '
                f'data-mark-id="line_s{s_idx}_c{c_idx}" data-axis="right" />'
            )
            if chart.data_labels_shown:
                ly = max(plot_y + 14.0, py - 10.0)
                parts.append(
                    f'<text x="{px:.1f}" y="{ly:.1f}" text-anchor="middle" class="val-label" '
                    f'fill="{color}" data-axis="right">{_esc(_format_num(val))}</text>'
                )

    return "\n".join(parts)


def _render_waterfall_body(
    chart: ChartSpec,
    palette: ChartPalette,
    plot_x: float,
    plot_y: float,
    plot_w: float,
    plot_h: float,
    *,
    y_axis_title: str,
) -> str:
    vals = chart.series[0].values
    roles, cum = (
        (chart.waterfall_roles, chart.waterfall_cumulative)
        if len(chart.waterfall_roles) == len(vals) and len(chart.waterfall_cumulative) == len(vals)
        else _compute_waterfall_cumulative(vals)
    )
    # Compute bar [y_lo, y_hi] intervals for each step.
    intervals: list[tuple[float, float, str, float]] = []
    prev_cum = 0.0
    for idx, (val, role, c_val) in enumerate(zip(vals, roles, cum)):
        if role == "total":
            intervals.append((min(0.0, c_val), max(0.0, c_val), "total", c_val))
        else:
            lo_v = min(prev_cum, c_val)
            hi_v = max(prev_cum, c_val)
            intervals.append((lo_v, hi_v, "pos" if val >= 0 else "neg", val))
        prev_cum = c_val

    all_y = [0.0] + [v for lo_v, hi_v, _, _ in intervals for v in (lo_v, hi_v)]
    y_lo_raw = min(all_y)
    y_hi_raw = max(all_y) * 1.15
    ticks = _nice_ticks(min(0.0, y_lo_raw), max(10.0, y_hi_raw), count=5)
    y_min, y_max = ticks[0], ticks[-1]
    span = max(1e-9, y_max - y_min)

    parts = _render_y_grid_and_axes(
        ticks=ticks,
        plot_x=plot_x,
        plot_y=plot_y,
        plot_w=plot_w,
        plot_h=plot_h,
        y_min=y_min,
        y_max=y_max,
        palette=palette,
        y_axis_title=y_axis_title,
        x_axis_title=chart.x_label,
        x_title_y=plot_y + plot_h + 44,
    )

    n = len(chart.categories)
    slot = plot_w / max(1, n)
    bar_w = min(70.0, slot * 0.56)
    total_color = palette.series_colors[0]
    pos_color = "#15803d" if not palette.is_dark else "#34d399"
    neg_color = "#dc2626" if not palette.is_dark else "#f87171"

    prev_right_x: float | None = None
    prev_cum_y: float | None = None
    for idx, (cat, (lo_v, hi_v, kind, disp_val), c_val) in enumerate(
        zip(chart.categories, intervals, cum)
    ):
        cx = plot_x + (idx + 0.5) * slot
        bx = cx - bar_w / 2.0
        y_top = plot_y + plot_h - ((hi_v - y_min) / span) * plot_h
        y_bot = plot_y + plot_h - ((lo_v - y_min) / span) * plot_h
        bh = max(2.0, y_bot - y_top)
        fill = total_color if kind == "total" else (pos_color if kind == "pos" else neg_color)

        if prev_right_x is not None and prev_cum_y is not None:
            parts.append(
                f'<line x1="{prev_right_x:.1f}" y1="{prev_cum_y:.1f}" '
                f'x2="{bx:.1f}" y2="{prev_cum_y:.1f}" stroke="{palette.axis}" '
                f'stroke-width="1" stroke-dasharray="3,3" />'
            )

        parts.append(
            f'<rect x="{bx:.1f}" y="{y_top:.1f}" width="{bar_w:.1f}" height="{bh:.1f}" '
            f'rx="2" fill="{fill}" data-mark-id="wf_{idx}" />'
        )
        parts.append(
            f'<text x="{cx:.1f}" y="{plot_y + plot_h + 20:.1f}" text-anchor="middle" class="tick">'
            f"{_esc(cat)}</text>"
        )
        if chart.data_labels_shown:
            lbl = (
                _format_num(disp_val)
                if kind == "total"
                else (f"+{_format_num(disp_val)}" if disp_val >= 0 else _format_num(disp_val))
            )
            ly = max(plot_y + 13.0, y_top - 6.0)
            parts.append(
                f'<text x="{cx:.1f}" y="{ly:.1f}" text-anchor="middle" class="val-label">'
                f"{_esc(lbl)}</text>"
            )

        prev_right_x = bx + bar_w
        prev_cum_y = plot_y + plot_h - ((c_val - y_min) / span) * plot_h

    return "\n".join(parts)


def _render_heatmap_body(
    chart: ChartSpec,
    palette: ChartPalette,
    plot_x: float,
    plot_y: float,
    plot_w: float,
    plot_h: float,
    *,
    w: int,
) -> str:
    n_rows = len(chart.categories)
    n_cols = len(chart.series)
    all_vals = [v for s in chart.series for v in s.values]
    vmin = min(all_vals) if all_vals else 0.0
    vmax = max(all_vals) if all_vals else 100.0
    vspan = max(1e-9, vmax - vmin)

    low_col = "#1e293b" if palette.is_dark else "#eff6ff"
    high_col = palette.series_colors[0]
    cell_w = plot_w / max(1, n_cols)
    cell_h = plot_h / max(1, n_rows)

    parts: list[str] = [
        "<defs>",
        '  <linearGradient id="hm-scale-grad" x1="0" y1="1" x2="0" y2="0">',
        f'    <stop offset="0%" stop-color="{low_col}" />',
        f'    <stop offset="100%" stop-color="{high_col}" />',
        "  </linearGradient>",
        "</defs>",
    ]

    for r_idx, cat in enumerate(chart.categories):
        cy = plot_y + (r_idx + 0.5) * cell_h
        parts.append(
            f'<text x="{plot_x - 10:.1f}" y="{cy + 4:.1f}" text-anchor="end" class="tick">'
            f"{_esc(cat)}</text>"
        )
        for c_idx, ser in enumerate(chart.series):
            val = ser.values[r_idx]
            frac = (val - vmin) / vspan
            bg = _lerp_color(low_col, high_col, frac)
            fg = _contrast_text_color(bg)
            rx = plot_x + c_idx * cell_w
            ry = plot_y + r_idx * cell_h
            parts.append(
                f'<rect x="{rx + 1:.1f}" y="{ry + 1:.1f}" width="{max(1.0, cell_w - 2):.1f}" '
                f'height="{max(1.0, cell_h - 2):.1f}" rx="3" fill="{bg}" '
                f'stroke="{palette.bg}" stroke-width="1.2" '
                f'data-mark-id="hm_r{r_idx}_c{c_idx}" />'
            )
            if chart.data_labels_shown:
                parts.append(
                    f'<text x="{rx + cell_w / 2.0:.1f}" y="{ry + cell_h / 2.0 + 4:.1f}" '
                    f'text-anchor="middle" class="val-label" fill="{fg}">'
                    f"{_esc(_format_num(val))}</text>"
                )

    for c_idx, ser in enumerate(chart.series):
        cx = plot_x + (c_idx + 0.5) * cell_w
        parts.append(
            f'<text x="{cx:.1f}" y="{plot_y + plot_h + 20:.1f}" text-anchor="middle" class="tick">'
            f"{_esc(ser.name)}</text>"
        )

    parts.append(
        f'<text x="{plot_x + plot_w / 2.0:.1f}" y="{plot_y + plot_h + 44:.1f}" '
        f'text-anchor="middle" class="axis-label">{_esc(chart.x_label)}</text>'
    )

    # Numeric color-scale legend bar on right
    cb_x = plot_x + plot_w + 22.0
    cb_w = 18.0
    parts.append(
        f'<rect x="{cb_x:.1f}" y="{plot_y:.1f}" width="{cb_w:.1f}" height="{plot_h:.1f}" '
        f'rx="3" fill="url(#hm-scale-grad)" stroke="{palette.border}" stroke-width="1" '
        f'data-mark-id="hm_colorbar" />'
    )
    for k in range(5):
        frac = k / 4.0
        tval = vmin + frac * vspan
        ty = plot_y + plot_h - frac * plot_h
        parts.append(
            f'<line x1="{cb_x + cb_w:.1f}" y1="{ty:.1f}" x2="{cb_x + cb_w + 4:.1f}" y2="{ty:.1f}" '
            f'stroke="{palette.axis}" stroke-width="1" />'
        )
        parts.append(
            f'<text x="{min(float(w) - 4.0, cb_x + cb_w + 8):.1f}" y="{ty + 4:.1f}" '
            f'text-anchor="start" class="tick">{_esc(_format_num(tval))}</text>'
        )
    unit_lbl = chart.unit or chart.y_label
    parts.append(
        f'<text x="{cb_x + cb_w / 2.0:.1f}" y="{plot_y - 8:.1f}" text-anchor="middle" '
        f'class="tick">{_esc(unit_lbl)}</text>'
    )
    return "\n".join(parts)


def _render_scatter_regression_body(
    chart: ChartSpec,
    palette: ChartPalette,
    plot_x: float,
    plot_y: float,
    plot_w: float,
    plot_h: float,
    *,
    y_axis_title: str,
    colliding_labels: frozenset[tuple[int, int]] = frozenset(),
) -> str:
    ser = chart.series[0]
    xs = ser.x_values or tuple(float(i + 1) for i in range(len(ser.values)))
    ys = ser.values

    x_pad = max(2.0, (max(xs) - min(xs)) * 0.12) if xs else 1.0
    y_pad = max(5.0, (max(ys) - min(ys)) * 0.14) if ys else 5.0
    x_ticks = _nice_ticks(max(0.0, min(xs) - x_pad), max(xs) + x_pad, count=5)
    y_ticks = _nice_ticks(max(0.0, min(ys) - y_pad), max(ys) + y_pad, count=5)
    x_min, x_max = x_ticks[0], x_ticks[-1]
    y_min, y_max = y_ticks[0], y_ticks[-1]
    x_span = max(1e-9, x_max - x_min)
    y_span = max(1e-9, y_max - y_min)

    parts = _render_y_grid_and_axes(
        ticks=y_ticks,
        plot_x=plot_x,
        plot_y=plot_y,
        plot_w=plot_w,
        plot_h=plot_h,
        y_min=y_min,
        y_max=y_max,
        palette=palette,
        y_axis_title=y_axis_title,
        x_axis_title=chart.x_label,
        x_title_y=plot_y + plot_h + 44,
    )
    for xt in x_ticks:
        px = plot_x + ((xt - x_min) / x_span) * plot_w
        parts.append(
            f'<line x1="{px:.1f}" y1="{plot_y:.1f}" x2="{px:.1f}" y2="{plot_y + plot_h:.1f}" '
            f'stroke="{palette.grid}" stroke-width="1" />'
        )
        parts.append(
            f'<text x="{px:.1f}" y="{plot_y + plot_h + 20:.1f}" text-anchor="middle" class="tick">'
            f"{_esc(_format_num(xt))}</text>"
        )

    slope = float(chart.regression_stats.get("slope", 0.0))
    intercept = float(chart.regression_stats.get("intercept", 0.0))
    if not chart.regression_stats:
        slope, intercept, _ = _compute_ols(xs, ys)
    outlier_set = set(int(i) for i in chart.regression_stats.get("outlier_indices", ()))

    # Draw OLS regression line clamped cleanly to the plot area.
    rx0, rx1 = min(xs), max(xs)
    ry0 = max(y_min, min(y_max, slope * rx0 + intercept))
    ry1 = max(y_min, min(y_max, slope * rx1 + intercept))
    lx0 = plot_x + ((rx0 - x_min) / x_span) * plot_w
    ly0 = plot_y + plot_h - ((ry0 - y_min) / y_span) * plot_h
    lx1 = plot_x + ((rx1 - x_min) / x_span) * plot_w
    ly1 = plot_y + plot_h - ((ry1 - y_min) / y_span) * plot_h
    reg_color = palette.series_colors[1 % len(palette.series_colors)]
    parts.append(
        f'<line x1="{lx0:.1f}" y1="{ly0:.1f}" x2="{lx1:.1f}" y2="{ly1:.1f}" '
        f'stroke="{reg_color}" stroke-width="2.4" stroke-dasharray="6,4" '
        f'data-mark-id="ols_regression_line" />'
    )

    pt_color = palette.series_colors[0]
    outlier_color = "#dc2626" if not palette.is_dark else "#f87171"
    for p_idx, (xv, yv) in enumerate(zip(xs, ys)):
        px = plot_x + ((xv - x_min) / x_span) * plot_w
        py = plot_y + plot_h - ((yv - y_min) / y_span) * plot_h
        is_outlier = p_idx in outlier_set
        fill = outlier_color if is_outlier else pt_color
        parts.append(
            f'<circle cx="{px:.1f}" cy="{py:.1f}" r="{6.2 if is_outlier else 5.2:.1f}" '
            f'fill="{fill}" stroke="{palette.plot_bg}" stroke-width="1.5" '
            f'data-mark-id="pt_s0_c{p_idx}" />'
        )
        if is_outlier:
            parts.append(
                f'<circle cx="{px:.1f}" cy="{py:.1f}" r="10.5" fill="none" '
                f'stroke="{outlier_color}" stroke-width="1.8" stroke-dasharray="3,2" />'
            )
            ly = max(plot_y + 14.0, py - 14.0)
            lbl = f"{chart.categories[p_idx]} ({_format_num(xv)}, {_format_num(yv)})"
            parts.append(
                f'<text x="{px:.1f}" y="{ly:.1f}" text-anchor="middle" class="annot-label" '
                f'fill="{outlier_color}">{_esc(lbl)}</text>'
            )
        elif chart.data_labels_shown and (0, p_idx) not in colliding_labels:
            lbl = f"{chart.categories[p_idx]}:{_format_num(yv)}"
            ly = max(plot_y + 13.0, py - 9.0)
            parts.append(
                f'<text x="{px:.1f}" y="{ly:.1f}" text-anchor="middle" class="val-label">'
                f"{_esc(lbl)}</text>"
            )

    return "\n".join(parts)


def _render_annotated_timeseries_body(
    chart: ChartSpec,
    palette: ChartPalette,
    plot_x: float,
    plot_y: float,
    plot_w: float,
    plot_h: float,
    *,
    y_axis_title: str,
    colliding_labels: frozenset[tuple[int, int]] = frozenset(),
) -> str:
    n_cats = len(chart.categories)
    pad_x = 36.0
    usable_w = max(1.0, plot_w - 2.0 * pad_x)
    step_x = usable_w / max(1, n_cats - 1)

    parts: list[str] = []
    # 1. Shaded regime bands behind grid and series
    band_color = palette.series_colors[2 % len(palette.series_colors)]
    for b_idx, band in enumerate(chart.regime_bands):
        s_i = max(0, min(n_cats - 1, int(band.get("start_idx", 0))))
        e_i = max(s_i, min(n_cats - 1, int(band.get("end_idx", s_i))))
        bx0 = plot_x + pad_x + s_i * step_x - min(18.0, step_x * 0.25)
        bx1 = plot_x + pad_x + e_i * step_x + min(18.0, step_x * 0.25)
        bx0 = max(plot_x, bx0)
        bx1 = min(plot_x + plot_w, bx1)
        bw = max(6.0, bx1 - bx0)
        parts.append(
            f'<rect x="{bx0:.1f}" y="{plot_y:.1f}" width="{bw:.1f}" height="{plot_h:.1f}" '
            f'fill="{band_color}" fill-opacity="0.14" data-mark-id="regime_{b_idx}" />'
        )
        parts.append(
            f'<text x="{(bx0 + bx1) / 2.0:.1f}" y="{plot_y + 15.0:.1f}" text-anchor="middle" '
            f'class="annot-label" fill="{band_color}">{_esc(band.get("label", "Regime"))}</text>'
        )

    # 2. Core line chart body
    parts.append(
        _render_line_body(
            chart,
            palette,
            plot_x,
            plot_y,
            plot_w,
            plot_h,
            y_axis_title=y_axis_title,
            colliding_labels=colliding_labels,
        )
    )

    # 3. Event callout markers
    ev_color = "#dc2626" if not palette.is_dark else "#fbbf24"
    for e_idx, ev in enumerate(chart.event_annotations):
        idx = max(0, min(n_cats - 1, int(ev.get("index", 0))))
        ex = plot_x + pad_x + idx * step_x
        ev_label = str(ev.get("label") or "Event")
        parts.append(
            f'<line x1="{ex:.1f}" y1="{plot_y:.1f}" x2="{ex:.1f}" y2="{plot_y + plot_h:.1f}" '
            f'stroke="{ev_color}" stroke-width="1.6" stroke-dasharray="4,3" '
            f'data-mark-id="event_{e_idx}" />'
        )
        pill_w = max(72.0, len(ev_label) * 7.2 + 16.0)
        pill_x = max(plot_x + 4.0, min(plot_x + plot_w - pill_w - 4.0, ex - pill_w / 2.0))
        pill_y = plot_y - 24.0
        parts.append(
            f'<rect x="{pill_x:.1f}" y="{pill_y:.1f}" width="{pill_w:.1f}" height="20" rx="4" '
            f'fill="{ev_color}" />'
        )
        parts.append(
            f'<text x="{pill_x + pill_w / 2.0:.1f}" y="{pill_y + 14.0:.1f}" text-anchor="middle" '
            f'class="val-label-inv">{_esc(ev_label)}</text>'
        )

    return "\n".join(parts)


def compute_chart_mark_geometry(
    chart: ChartSpec,
    *,
    width: int = 960,
    height: int = 560,
) -> dict[str, Any]:
    """Return exact SVG pixel bounding boxes for every rendered mark & value label."""
    w = max(360, int(width))
    h = max(220, int(height))
    plot_x, plot_y, plot_w, plot_h, _, _ = _cartesian_plot_bounds(chart, width=w, height=h)
    colliding = detect_colliding_value_labels(chart, width=w, height=h)

    marks: list[dict[str, Any]] = []
    label_boxes: list[dict[str, Any]] = []

    def _rbox(x1: float, y1: float, x2: float, y2: float) -> list[float]:
        return [round(x1, 2), round(y1, 2), round(x2, 2), round(y2, 2)]

    n_cats = len(chart.categories)
    if chart.chart_type == "bar" and chart.series:
        vals = chart.series[0].values
        ticks = _nice_ticks(0.0, (max(vals) * 1.15) if vals else 10.0, count=5)
        y_min, y_max = ticks[0], ticks[-1]
        span = max(1e-9, y_max - y_min)
        slot = plot_w / max(1, n_cats)
        bar_w = min(72.0, slot * 0.56)
        for idx, (cat, val) in enumerate(zip(chart.categories, vals)):
            cx = plot_x + (idx + 0.5) * slot
            bx = cx - bar_w / 2.0
            bh = max(1.0, ((val - y_min) / span) * plot_h)
            by = plot_y + plot_h - bh
            marks.append(
                {
                    "mark_id": f"bar_s0_c{idx}",
                    "kind": "bar",
                    "series_idx": 0,
                    "category_idx": idx,
                    "series": chart.series[0].name,
                    "category": cat,
                    "value": val,
                    "axis": "left",
                    "bbox": _rbox(bx, by, bx + bar_w, by + bh),
                }
            )
            if chart.data_labels_shown:
                ly = max(plot_y + 14.0, by - 6.0)
                lb = _estimate_val_label_box(cx, ly, _format_num(val))
                label_boxes.append({"series_idx": 0, "category_idx": idx, "bbox": _rbox(*lb)})

    elif chart.chart_type == "grouped_bar" and chart.series:
        all_vals = [v for s in chart.series for v in s.values]
        ticks = _nice_ticks(0.0, (max(all_vals) * 1.15) if all_vals else 10.0, count=5)
        y_min, y_max = ticks[0], ticks[-1]
        span = max(1e-9, y_max - y_min)
        n_ser = len(chart.series)
        slot = plot_w / max(1, n_cats)
        group_w = slot * 0.72
        gap = 4.0
        bar_w = max(8.0, (group_w - gap * (n_ser - 1)) / max(1, n_ser))
        for c_idx, cat in enumerate(chart.categories):
            g_left = plot_x + (c_idx + 0.5) * slot - group_w / 2.0
            for s_idx, ser in enumerate(chart.series):
                val = ser.values[c_idx]
                bx = g_left + s_idx * (bar_w + gap)
                bh = max(1.0, ((val - y_min) / span) * plot_h)
                by = plot_y + plot_h - bh
                marks.append(
                    {
                        "mark_id": f"bar_s{s_idx}_c{c_idx}",
                        "kind": "bar",
                        "series_idx": s_idx,
                        "category_idx": c_idx,
                        "series": ser.name,
                        "category": cat,
                        "value": val,
                        "axis": "left",
                        "bbox": _rbox(bx, by, bx + bar_w, by + bh),
                    }
                )

    elif chart.chart_type == "stacked_bar" and chart.series:
        totals = [sum(s.values[i] for s in chart.series) for i in range(n_cats)]
        ticks = _nice_ticks(0.0, (max(totals) * 1.15) if totals else 10.0, count=5)
        y_min, y_max = ticks[0], ticks[-1]
        span = max(1e-9, y_max - y_min)
        slot = plot_w / max(1, n_cats)
        bar_w = min(74.0, slot * 0.56)
        for c_idx, cat in enumerate(chart.categories):
            cx = plot_x + (c_idx + 0.5) * slot
            bx = cx - bar_w / 2.0
            cum = 0.0
            for s_idx, ser in enumerate(chart.series):
                val = ser.values[c_idx]
                y0 = plot_y + plot_h - ((cum - y_min) / span) * plot_h
                cum += val
                y1 = plot_y + plot_h - ((cum - y_min) / span) * plot_h
                marks.append(
                    {
                        "mark_id": f"seg_s{s_idx}_c{c_idx}",
                        "kind": "bar",
                        "series_idx": s_idx,
                        "category_idx": c_idx,
                        "series": ser.name,
                        "category": cat,
                        "value": val,
                        "axis": "left",
                        "bbox": _rbox(bx, y1, bx + bar_w, max(y1 + 1.0, y0)),
                    }
                )

    elif chart.chart_type == "dual_axis" and chart.series:
        prim_idxs, sec_idxs = _dual_axis_split_indices(chart)
        prim_vals = [v for i in prim_idxs for v in chart.series[i].values]
        sec_vals = [v for i in sec_idxs for v in chart.series[i].values]
        l_ticks = _nice_ticks(0.0, (max(prim_vals) * 1.18) if prim_vals else 10.0, count=5)
        l_min, l_max = l_ticks[0], l_ticks[-1]
        l_span = max(1e-9, l_max - l_min)
        r_raw_min = min(sec_vals) if sec_vals else 0.0
        r_raw_max = max(sec_vals) if sec_vals else 100.0
        r_pad = max(2.0, (r_raw_max - r_raw_min) * 0.18)
        r_ticks = _nice_ticks(max(0.0, r_raw_min - r_pad), r_raw_max + r_pad, count=5)
        r_min, r_max = r_ticks[0], r_ticks[-1]
        r_span = max(1e-9, r_max - r_min)

        slot = plot_w / max(1, n_cats)
        n_bar_ser = max(1, len(prim_idxs))
        group_w = min(slot * 0.64, 72.0 * n_bar_ser)
        gap = 3.0 if n_bar_ser > 1 else 0.0
        bar_w = max(8.0, (group_w - gap * (n_bar_ser - 1)) / n_bar_ser)
        for c_idx, cat in enumerate(chart.categories):
            cx = plot_x + (c_idx + 0.5) * slot
            g_left = cx - group_w / 2.0
            for b_pos, s_idx in enumerate(prim_idxs):
                val = chart.series[s_idx].values[c_idx]
                bx = g_left + b_pos * (bar_w + gap)
                bh = max(1.0, ((val - l_min) / l_span) * plot_h)
                by = plot_y + plot_h - bh
                marks.append(
                    {
                        "mark_id": f"bar_s{s_idx}_c{c_idx}",
                        "kind": "bar",
                        "series_idx": s_idx,
                        "category_idx": c_idx,
                        "series": chart.series[s_idx].name,
                        "category": cat,
                        "value": val,
                        "axis": "left",
                        "bbox": _rbox(bx, by, bx + bar_w, by + bh),
                    }
                )
        for s_idx in sec_idxs:
            ser = chart.series[s_idx]
            for c_idx, val in enumerate(ser.values):
                px = plot_x + (c_idx + 0.5) * slot
                py = plot_y + plot_h - ((val - r_min) / r_span) * plot_h
                marks.append(
                    {
                        "mark_id": f"line_s{s_idx}_c{c_idx}",
                        "kind": "point",
                        "series_idx": s_idx,
                        "category_idx": c_idx,
                        "series": ser.name,
                        "category": chart.categories[c_idx],
                        "value": val,
                        "axis": "right",
                        "bbox": _rbox(px - 5.0, py - 5.0, px + 5.0, py + 5.0),
                    }
                )

    elif chart.chart_type == "waterfall" and chart.series:
        vals = chart.series[0].values
        roles, cum = (
            (chart.waterfall_roles, chart.waterfall_cumulative)
            if len(chart.waterfall_roles) == len(vals)
            and len(chart.waterfall_cumulative) == len(vals)
            else _compute_waterfall_cumulative(vals)
        )
        intervals: list[tuple[float, float]] = []
        prev_cum = 0.0
        for val, role, c_val in zip(vals, roles, cum):
            if role == "total":
                intervals.append((min(0.0, c_val), max(0.0, c_val)))
            else:
                intervals.append((min(prev_cum, c_val), max(prev_cum, c_val)))
            prev_cum = c_val
        all_y = [0.0] + [v for lo_v, hi_v in intervals for v in (lo_v, hi_v)]
        ticks = _nice_ticks(min(0.0, min(all_y)), max(10.0, max(all_y) * 1.15), count=5)
        y_min, y_max = ticks[0], ticks[-1]
        span = max(1e-9, y_max - y_min)
        slot = plot_w / max(1, n_cats)
        bar_w = min(70.0, slot * 0.56)
        for idx, (cat, (lo_v, hi_v), val, c_val) in enumerate(
            zip(chart.categories, intervals, vals, cum)
        ):
            cx = plot_x + (idx + 0.5) * slot
            bx = cx - bar_w / 2.0
            y_top = plot_y + plot_h - ((hi_v - y_min) / span) * plot_h
            y_bot = plot_y + plot_h - ((lo_v - y_min) / span) * plot_h
            marks.append(
                {
                    "mark_id": f"wf_{idx}",
                    "kind": "waterfall_bar",
                    "series_idx": 0,
                    "category_idx": idx,
                    "series": chart.series[0].name,
                    "category": cat,
                    "value": val,
                    "cumulative": c_val,
                    "role": roles[idx],
                    "axis": "left",
                    "bbox": _rbox(bx, y_top, bx + bar_w, max(y_top + 2.0, y_bot)),
                }
            )

    elif chart.chart_type == "heatmap" and chart.series:
        n_rows = len(chart.categories)
        n_cols = len(chart.series)
        cell_w = plot_w / max(1, n_cols)
        cell_h = plot_h / max(1, n_rows)
        for r_idx, cat in enumerate(chart.categories):
            for c_idx, ser in enumerate(chart.series):
                rx = plot_x + c_idx * cell_w
                ry = plot_y + r_idx * cell_h
                marks.append(
                    {
                        "mark_id": f"hm_r{r_idx}_c{c_idx}",
                        "kind": "cell",
                        "series_idx": c_idx,
                        "category_idx": r_idx,
                        "series": ser.name,
                        "category": cat,
                        "value": ser.values[r_idx],
                        "axis": "matrix",
                        "bbox": _rbox(rx + 1.0, ry + 1.0, rx + cell_w - 1.0, ry + cell_h - 1.0),
                    }
                )

    elif chart.chart_type in ("line", "annotated_timeseries") and chart.series:
        all_vals = [v for s in chart.series for v in s.values]
        raw_min = min(all_vals) if all_vals else 0.0
        raw_max = max(all_vals) if all_vals else 10.0
        pad = max(5.0, (raw_max - raw_min) * 0.14)
        ticks = _nice_ticks(max(0.0, raw_min - pad), raw_max + pad, count=5)
        y_min, y_max = ticks[0], ticks[-1]
        span = max(1e-9, y_max - y_min)
        pad_x = 36.0
        usable_w = max(1.0, plot_w - 2.0 * pad_x)
        step_x = usable_w / max(1, n_cats - 1)
        for s_idx, ser in enumerate(chart.series):
            for c_idx, val in enumerate(ser.values):
                px = plot_x + pad_x + c_idx * step_x
                py = plot_y + plot_h - ((val - y_min) / span) * plot_h
                marks.append(
                    {
                        "mark_id": f"pt_s{s_idx}_c{c_idx}",
                        "kind": "point",
                        "series_idx": s_idx,
                        "category_idx": c_idx,
                        "series": ser.name,
                        "category": chart.categories[c_idx],
                        "value": val,
                        "axis": "left",
                        "bbox": _rbox(px - 5.0, py - 5.0, px + 5.0, py + 5.0),
                    }
                )
                if chart.data_labels_shown and (s_idx, c_idx) not in colliding:
                    dy = -10.0 if s_idx % 2 == 0 else 16.0
                    ly = max(plot_y + 13.0, min(plot_y + plot_h - 6.0, py + dy))
                    lb = _estimate_val_label_box(px, ly, _format_num(val))
                    label_boxes.append({"series_idx": s_idx, "category_idx": c_idx, "bbox": _rbox(*lb)})

    elif chart.chart_type in ("scatter", "scatter_regression") and chart.series:
        all_x = [
            x
            for s in chart.series
            for x in (s.x_values or tuple(float(i + 1) for i in range(len(s.values))))
        ]
        all_y = [v for s in chart.series for v in s.values]
        x_pad = max(2.0, (max(all_x) - min(all_x)) * 0.12) if all_x else 1.0
        y_pad = max(5.0, (max(all_y) - min(all_y)) * 0.14) if all_y else 5.0
        x_ticks = _nice_ticks(max(0.0, min(all_x) - x_pad), max(all_x) + x_pad, count=5)
        y_ticks = _nice_ticks(max(0.0, min(all_y) - y_pad), max(all_y) + y_pad, count=5)
        x_min, x_max = x_ticks[0], x_ticks[-1]
        y_min, y_max = y_ticks[0], y_ticks[-1]
        x_span = max(1e-9, x_max - x_min)
        y_span = max(1e-9, y_max - y_min)
        outlier_set = set(int(i) for i in chart.regression_stats.get("outlier_indices", ()))
        for s_idx, ser in enumerate(chart.series):
            xs = ser.x_values or tuple(float(i + 1) for i in range(len(ser.values)))
            for p_idx, (xv, yv) in enumerate(zip(xs, ser.values)):
                px = plot_x + ((xv - x_min) / x_span) * plot_w
                py = plot_y + plot_h - ((yv - y_min) / y_span) * plot_h
                marks.append(
                    {
                        "mark_id": f"pt_s{s_idx}_c{p_idx}",
                        "kind": "point",
                        "series_idx": s_idx,
                        "category_idx": p_idx,
                        "series": ser.name,
                        "category": chart.categories[p_idx],
                        "x_value": xv,
                        "value": yv,
                        "is_outlier": p_idx in outlier_set,
                        "axis": "left",
                        "bbox": _rbox(px - 6.0, py - 6.0, px + 6.0, py + 6.0),
                    }
                )
                if chart.data_labels_shown and (s_idx, p_idx) not in colliding and p_idx not in outlier_set:
                    lbl = f"{chart.categories[p_idx]}:{_format_num(yv)}"
                    ly = max(plot_y + 13.0, py - 9.0)
                    lb = _estimate_val_label_box(px, ly, lbl)
                    label_boxes.append({"series_idx": s_idx, "category_idx": p_idx, "bbox": _rbox(*lb)})

    return {
        "width": w,
        "height": h,
        "plot_box": _rbox(plot_x, plot_y, plot_x + plot_w, plot_y + plot_h),
        "marks": marks,
        "label_boxes": label_boxes,
        "min_font_px": 11.0,
    }


def chart_to_html(
    chart: ChartSpec,
    *,
    width: int = 960,
    height: int = 560,
) -> str:
    """Wrap a pure-SVG chart inside minimal zero-network HTML for headless Chromium rendering."""
    palette = PALETTES.get(chart.palette_id, PALETTES["corporate_blue"])
    svg = render_chart_svg(chart, width=width, height=height)
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '<meta charset="utf-8" />\n'
        "<style>\n"
        "  html, body {\n"
        "    margin: 0; padding: 0; width: 100vw; height: 100vh;\n"
        f"    background: {palette.bg};\n"
        "    display: flex; align-items: center; justify-content: center;\n"
        "    overflow: hidden;\n"
        "  }\n"
        "  svg { display: block; max-width: 100%; max-height: 100%; }\n"
        "</style>\n"
        "</head>\n"
        f"<body>\n{svg}\n</body>\n"
        "</html>\n"
    )


def render_chart_png(
    chart: ChartSpec,
    *,
    width: int = 960,
    height: int = 560,
    viewport_width: int = 1024,
    viewport_height: int = 680,
    seed: int = 0,
    deadline_seconds: float = 45.0,
) -> RenderedPage:
    """Render a :class:`ChartSpec` to PNG bytes via isolated offline Chromium ``render_page``."""
    doc_html = chart_to_html(chart, width=width, height=height)
    return render_page(
        doc_html,
        width=viewport_width,
        height=viewport_height,
        seed=seed,
        deadline_seconds=deadline_seconds,
    )


def get_palette(palette_id: str) -> ChartPalette:
    """Return the :class:`ChartPalette` for ``palette_id``."""
    return PALETTES[palette_id]


def chart_summary_metadata(chart: ChartSpec) -> dict[str, Any]:
    """Return strictly non-leaking chart structural metadata for corpus rows."""
    out: dict[str, Any] = {
        "chart_type": chart.chart_type,
        "topic": chart.topic,
        "palette_id": chart.palette_id,
        "layout_variant": chart.layout_variant,
        "data_labels_shown": chart.data_labels_shown,
        "series_count": len(chart.series),
        "category_count": len(chart.categories),
        "unit": chart.unit,
    }
    if chart.secondary_y_label:
        out["secondary_y_label"] = chart.secondary_y_label
    if chart.secondary_unit:
        out["secondary_unit"] = chart.secondary_unit
    if chart.controlled_tie:
        out["controlled_tie"] = True
    return out


__all__ = [
    "CHART_TYPES",
    "PALETTES",
    "TEST_LAYOUT_VARIANTS",
    "TEST_PALETTES",
    "TOPICS",
    "TRAIN_LAYOUT_VARIANTS",
    "TRAIN_PALETTES",
    "ChartPalette",
    "ChartSeries",
    "ChartSpec",
    "ChartType",
    "chart_summary_metadata",
    "chart_to_html",
    "compute_chart_mark_geometry",
    "detect_colliding_value_labels",
    "dual_axis_bar_labels_shown",
    "generate_chart_spec",
    "get_palette",
    "render_chart_png",
    "render_chart_svg",
    "select_layout_variant_for_split",
    "select_palette_for_split",
]
