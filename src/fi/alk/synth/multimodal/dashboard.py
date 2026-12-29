"""Dense 1440x900 multi-panel BI dashboard generator with exact ground truth.

Generates a 2x3 (6-panel) executive BI dashboard combining:
* KPI summary cards with explicit red/green delta badges
* Real embedded SVG dual-axis combo chart (bar + line, independent left/right scales)
* Real embedded SVG waterfall bridge chart
* Paginated financial/operations data table with cell-level GT
* Real embedded SVG heatmap with numeric color-scale legend
* Real embedded SVG annotated time-series with event markers & shaded regime bands
* Answer-changing footnotes that mathematically restate reported values
"""

from __future__ import annotations

import html as html_lib
import random
from dataclasses import dataclass
from typing import Any, Literal

from ...harness.page_render import (
    DOM_GT_READBACK_JS,
    RenderedPage,
    extract_dom_gt_readback,
)
from ..spec import SynthSpec
from .charts import (
    ChartPalette,
    ChartSeries,
    ChartSpec,
    compute_chart_mark_geometry,
    generate_chart_spec,
    render_chart_svg,
    select_palette_for_split,
)

DASHBOARD_WIDTH = 1440
DASHBOARD_HEIGHT = 900

_DASHBOARD_TITLES: tuple[str, ...] = (
    "Executive Revenue & Operations Intelligence",
    "Global Commercial Performance Dashboard",
    "Enterprise SaaS Financial & Telemetry Cockpit",
    "Quarterly Margin, Pipeline & Cloud Ops Review",
)
_PERIODS: tuple[str, ...] = ("FY2026 Q3", "FY2026 Q2", "FY2026 Q4", "FY2026 Q1")
_REGIONS: tuple[str, ...] = ("Americas", "EMEA", "APAC", "LATAM", "Nordics")


@dataclass(frozen=True)
class KPICardSpec:
    """One KPI tile inside the dashboard KPI panel."""

    card_id: str
    panel_id: str
    label: str
    value: float
    formatted_value: str
    delta_pct: float
    formatted_delta: str
    badge_color: Literal["green", "red"]
    unit: str
    linked_panel_id: str


@dataclass(frozen=True)
class DashboardFootnote:
    """An answer-changing footnote that mathematically alters a visible metric."""

    marker: str
    text: str
    target_panel_id: str
    target_metric: str
    raw_value: float
    adjustment_op: Literal["add", "subtract"]
    adjustment_amount: float
    restated_value: float
    unit: str


@dataclass(frozen=True)
class DashboardPanelSpec:
    """Specification and analytic layout box for one dashboard panel."""

    panel_id: str
    title: str
    panel_type: Literal["kpi", "dual_axis", "waterfall", "table", "heatmap", "timeseries"]
    grid_row: int
    grid_col: int
    bbox: tuple[float, float, float, float]
    chart: ChartSpec | None = None
    mark_geometry: dict[str, Any] | None = None


@dataclass(frozen=True)
class DashboardSpec:
    """Complete deterministic specification for a 1440x900 6-panel BI dashboard."""

    title: str
    period: str
    split: str
    palette_id: str
    viewport_width: int
    viewport_height: int
    panels: tuple[DashboardPanelSpec, ...]
    kpi_cards: tuple[KPICardSpec, ...]
    table_headers: tuple[str, ...]
    table_rows: tuple[dict[str, Any], ...]
    table_cells: tuple[dict[str, Any], ...]
    table_page: int
    table_total_pages: int
    table_total_rows: int
    footnotes: tuple[DashboardFootnote, ...]
    html: str


@dataclass(frozen=True)
class RenderedDashboard:
    """Rendered 1440x900 BI dashboard PNG + DOM readback + exact ground truth."""

    spec: DashboardSpec
    png: bytes
    image_width: int
    image_height: int
    readback: dict[str, Any]
    ground_truth: dict[str, Any]


def _esc(val: Any) -> str:
    return html_lib.escape(str(val), quote=True)


def _fmt_num(val: float, decimals: int = 1) -> str:
    if abs(val - round(val)) < 1e-9:
        return str(int(round(val)))
    return f"{val:.{decimals}f}".rstrip("0").rstrip(".")


def _translate_mark_geometry(
    geom: dict[str, Any],
    *,
    panel_id: str,
    offset_x: float,
    offset_y: float,
    scale_x: float,
    scale_y: float,
) -> dict[str, Any]:
    """Map SVG-local mark & label boxes into 1440x900 dashboard canvas pixels."""

    def _xf(box: list[float]) -> list[float]:
        return [
            round(offset_x + box[0] * scale_x, 2),
            round(offset_y + box[1] * scale_y, 2),
            round(offset_x + box[2] * scale_x, 2),
            round(offset_y + box[3] * scale_y, 2),
        ]

    marks_out = [
        {
            **m,
            "panel_id": panel_id,
            "visible": True,
            "occluded": False,
            "bbox": _xf(m["bbox"]),
        }
        for m in geom.get("marks", [])
    ]
    labels_out = [
        {
            **lb,
            "panel_id": panel_id,
            "bbox": _xf(lb["bbox"]),
        }
        for lb in geom.get("label_boxes", [])
    ]
    return {
        "panel_id": panel_id,
        "plot_box": _xf(geom["plot_box"]),
        "marks": marks_out,
        "label_boxes": labels_out,
        "min_font_px": float(geom.get("min_font_px", 11.0)),
    }


def generate_dashboard_spec(
    spec: SynthSpec | None = None,
    *,
    seed: int = 42,
    split: str = "train",
    viewport_width: int = DASHBOARD_WIDTH,
    viewport_height: int = DASHBOARD_HEIGHT,
) -> DashboardSpec:
    """Deterministically build a 6-panel 1440x900 BI dashboard with answer-changing footnotes."""
    rng = random.Random(int(seed))
    norm_split = str(split or "train").strip().lower() or "train"
    palette: ChartPalette = select_palette_for_split(norm_split, rng)

    extra_cfg = dict(spec.extra or {}) if spec is not None else {}
    field_schema_cfg = dict(spec.field_schema or {}) if spec is not None else {}
    custom_title = str(
        extra_cfg.get("title") or field_schema_cfg.get("title") or ""
    ).strip()
    title = custom_title or rng.choice(_DASHBOARD_TITLES)
    period = rng.choice(_PERIODS)

    base_synth = spec or SynthSpec(
        modality="multimodal_vqa",
        domain="charts",
        count=1,
        seed=int(seed),
        extra={"data_labels_shown": True, "allow_controlled_ties": False},
    )
    chart_synth = SynthSpec(
        modality="multimodal_vqa",
        domain="charts",
        count=1,
        seed=int(seed),
        languages=list(base_synth.languages),
        difficulty=base_synth.difficulty,
        extra={"data_labels_shown": True, "allow_controlled_ties": False},
    )

    # 1. Dual-axis panel chart (Monthly Revenue $M vs Operating Margin %)
    months = ("Jan", "Feb", "Mar", "Apr", "May", "Jun")
    rev_raw = [round(rng.uniform(42.0, 96.0), 1) for _ in months]
    peak_r_idx = rng.randrange(len(months))
    rev_raw[peak_r_idx] = round(max(rev_raw) + 6.3, 1)
    rev_vals = tuple(rev_raw)
    # Guarantee unique argmax on both series
    margin_raw = [round(rng.uniform(14.0, 36.0), 1) for _ in months]
    peak_m_idx = rng.randrange(len(months))
    margin_raw[peak_m_idx] = round(max(margin_raw) + 5.4, 1)
    raw_series_names = field_schema_cfg.get("series_names") or extra_cfg.get("series_names")
    dual_left_name = "Revenue"
    dual_right_name = "Margin"
    if isinstance(raw_series_names, (list, tuple)) and len(raw_series_names) >= 2:
        s0 = str(raw_series_names[0]).strip()
        s1 = str(raw_series_names[1]).strip()
        if s0:
            dual_left_name = s0
        if s1:
            dual_right_name = s1
    dual_chart = ChartSpec(
        chart_type="dual_axis",
        title="Monthly Revenue vs Operating Margin",
        x_label="Month",
        y_label=dual_left_name,
        unit="$M",
        categories=months,
        series=(
            ChartSeries(name=dual_left_name, values=rev_vals),
            ChartSeries(name=dual_right_name, values=tuple(margin_raw)),
        ),
        data_labels_shown=True,
        palette_id=palette.palette_id,
        layout_variant="standard_top_legend",
        topic="revenue",
        secondary_y_label=dual_right_name,
        secondary_unit="%",
        secondary_series_indices=(1,),
    )

    # 2. Waterfall bridge panel chart
    wf_chart = generate_chart_spec(
        chart_synth,
        seed=int(seed) ^ 0x102030,
        split=norm_split,
        chart_type="waterfall",
        topic="revenue",
    )
    wf_chart = ChartSpec(
        chart_type="waterfall",
        title="Quarterly EBITDA Bridge",
        x_label="Component",
        y_label="EBITDA",
        unit="$M",
        categories=wf_chart.categories,
        series=wf_chart.series,
        data_labels_shown=True,
        palette_id=palette.palette_id,
        layout_variant="standard_top_legend",
        topic="revenue",
        waterfall_roles=wf_chart.waterfall_roles,
        waterfall_cumulative=wf_chart.waterfall_cumulative,
    )

    # 3. Heatmap panel chart
    hm_chart = generate_chart_spec(
        chart_synth,
        seed=int(seed) ^ 0x405060,
        split=norm_split,
        chart_type="heatmap",
        topic="metrics",
    )
    hm_chart = ChartSpec(
        chart_type="heatmap",
        title="Regional Retention Matrix",
        x_label="Quarter",
        y_label="Retention",
        unit="%",
        categories=hm_chart.categories,
        series=hm_chart.series,
        data_labels_shown=True,
        palette_id=palette.palette_id,
        layout_variant="standard_top_legend",
        topic="metrics",
    )

    # 4. Annotated time-series panel chart
    ts_chart = generate_chart_spec(
        chart_synth,
        seed=int(seed) ^ 0x708090,
        split=norm_split,
        chart_type="annotated_timeseries",
        topic="latency",
    )
    ts_chart = ChartSpec(
        chart_type="annotated_timeseries",
        title="Platform Latency & Release Events",
        x_label="Month",
        y_label="Latency",
        unit="ms",
        categories=ts_chart.categories,
        series=ts_chart.series[:1],
        data_labels_shown=True,
        palette_id=palette.palette_id,
        layout_variant="standard_top_legend",
        topic="latency",
        event_annotations=ts_chart.event_annotations,
        regime_bands=ts_chart.regime_bands,
    )

    # 5. Paginated financial/ops regional breakdown table (Page 1 of 3, 5 rows shown)
    table_headers = ("Region", "Revenue ($M)", "OpEx ($M)", "Growth (%)", "Margin (%)")
    table_rows_list: list[dict[str, Any]] = []
    table_cells_list: list[dict[str, Any]] = []
    for reg in _REGIONS:
        reg_rev = round(rng.uniform(18.0, 74.0), 1)
        reg_opex = round(rng.uniform(9.0, min(reg_rev * 0.75, 48.0)), 1)
        reg_growth = round(rng.uniform(-4.5, 24.5), 1)
        reg_margin = round(((reg_rev - reg_opex) / max(1.0, reg_rev)) * 100.0, 1)
        row_obj = {
            "Region": reg,
            "Revenue ($M)": reg_rev,
            "OpEx ($M)": reg_opex,
            "Growth (%)": reg_growth,
            "Margin (%)": reg_margin,
        }
        table_rows_list.append(row_obj)
        for col_name in table_headers[1:]:
            table_cells_list.append(
                {
                    "row": reg,
                    "col": col_name,
                    "value": row_obj[col_name],
                    "type": "decimal",
                }
            )
    table_rows = tuple(table_rows_list)
    table_cells = tuple(table_cells_list)
    table_page = 1
    table_total_pages = 3
    table_total_rows = len(table_rows) * table_total_pages

    # 6. KPI summary panel (4 cards; strictly ONE card has a red delta badge!)
    red_card_idx = rng.randrange(4)
    kpi_defs = (
        ("kpi_net_arr", "Net ARR Growth", round(rng.uniform(118.0, 240.0), 1), "$M", "dual_axis_panel"),
        ("kpi_ebitda", "EBITDA Run-Rate", float(wf_chart.series[0].values[-1]), "$M", "waterfall_panel"),
        ("kpi_retention", "Net Dollar Retention", round(rng.uniform(104.0, 128.0), 1), "%", "heatmap_panel"),
        ("kpi_sla", "SLA Compliance", round(rng.uniform(97.2, 99.8), 1), "%", "timeseries_panel"),
    )
    kpi_cards_list: list[KPICardSpec] = []
    for idx, (cid, lbl, val, unit, linked) in enumerate(kpi_defs):
        is_red = idx == red_card_idx
        delta = (
            -round(rng.uniform(2.4, 9.8), 1)
            if is_red
            else round(rng.uniform(3.2, 16.5), 1)
        )
        fmt_val = f"${_fmt_num(val)}M" if unit == "$M" else f"{_fmt_num(val)}{unit}"
        fmt_delta = f"{delta:+.1f}%"
        kpi_cards_list.append(
            KPICardSpec(
                card_id=cid,
                panel_id="kpi_panel",
                label=lbl,
                value=val,
                formatted_value=fmt_val,
                delta_pct=delta,
                formatted_delta=fmt_delta,
                badge_color="red" if is_red else "green",
                unit=unit,
                linked_panel_id=linked,
            )
        )
    kpi_cards = tuple(kpi_cards_list)

    # 7. Answer-changing footnotes (mathematically alter visible panel values!)
    fn1_month_idx = 2  # "Mar"
    fn1_month = months[fn1_month_idx]
    fn1_raw = float(rev_vals[fn1_month_idx])
    fn1_adj = round(rng.uniform(8.5, 19.5), 1)
    fn1_restated = round(fn1_raw + fn1_adj, 1)
    fn1 = DashboardFootnote(
        marker="*",
        text=(
            f"*{fn1_month} Revenue in Monthly Revenue vs Operating Margin excludes APAC "
            f"(${fn1_adj:.1f}M); restated FY comparison adds ${fn1_adj:.1f}M."
        ),
        target_panel_id="dual_axis_panel",
        target_metric=fn1_month,
        raw_value=fn1_raw,
        adjustment_op="add",
        adjustment_amount=fn1_adj,
        restated_value=fn1_restated,
        unit="$M",
    )

    fn2_row = table_rows[1]  # EMEA
    fn2_reg = str(fn2_row["Region"])
    fn2_raw = float(fn2_row["Revenue ($M)"])
    fn2_adj = round(rng.uniform(3.2, 8.8), 1)
    fn2_restated = round(fn2_raw - fn2_adj, 1)
    fn2 = DashboardFootnote(
        marker="†",
        text=(
            f"†{fn2_reg} table Revenue includes a one-time ${fn2_adj:.1f}M rebate credit; "
            f"restated recurring {fn2_reg} Revenue subtracts ${fn2_adj:.1f}M."
        ),
        target_panel_id="table_panel",
        target_metric=fn2_reg,
        raw_value=fn2_raw,
        adjustment_op="subtract",
        adjustment_amount=fn2_adj,
        restated_value=fn2_restated,
        unit="$M",
    )
    footnotes = (fn1, fn2)

    # Compute exact 1440x900 layout geometry (header=56px, 2x3 grid=756px, footnotes=64px, margins=12px)
    pad = 16.0
    gap = 12.0
    header_h = 54.0
    footer_h = 62.0
    grid_top = pad + header_h + gap
    grid_h = float(viewport_height) - grid_top - footer_h - gap - pad
    grid_w = float(viewport_width) - 2.0 * pad
    col_w = (grid_w - 2.0 * gap) / 3.0
    row_h = (grid_h - gap) / 2.0

    def _cell_box(r: int, c: int) -> tuple[float, float, float, float]:
        x1 = pad + c * (col_w + gap)
        y1 = grid_top + r * (row_h + gap)
        return (round(x1, 2), round(y1, 2), round(x1 + col_w, 2), round(y1 + row_h, 2))

    svg_w, svg_h = 520, 340
    chart_inner_w = col_w - 16.0
    chart_inner_h = row_h - 44.0
    sx = chart_inner_w / float(svg_w)
    sy = chart_inner_h / float(svg_h)

    dual_box = _cell_box(0, 1)
    wf_box = _cell_box(0, 2)
    hm_box = _cell_box(1, 1)
    ts_box = _cell_box(1, 2)

    dual_geom = _translate_mark_geometry(
        compute_chart_mark_geometry(dual_chart, width=svg_w, height=svg_h),
        panel_id="dual_axis_panel",
        offset_x=dual_box[0] + 8.0,
        offset_y=dual_box[1] + 34.0,
        scale_x=sx,
        scale_y=sy,
    )
    wf_geom = _translate_mark_geometry(
        compute_chart_mark_geometry(wf_chart, width=svg_w, height=svg_h),
        panel_id="waterfall_panel",
        offset_x=wf_box[0] + 8.0,
        offset_y=wf_box[1] + 34.0,
        scale_x=sx,
        scale_y=sy,
    )
    hm_geom = _translate_mark_geometry(
        compute_chart_mark_geometry(hm_chart, width=svg_w, height=svg_h),
        panel_id="heatmap_panel",
        offset_x=hm_box[0] + 8.0,
        offset_y=hm_box[1] + 34.0,
        scale_x=sx,
        scale_y=sy,
    )
    ts_geom = _translate_mark_geometry(
        compute_chart_mark_geometry(ts_chart, width=svg_w, height=svg_h),
        panel_id="timeseries_panel",
        offset_x=ts_box[0] + 8.0,
        offset_y=ts_box[1] + 34.0,
        scale_x=sx,
        scale_y=sy,
    )

    panels = (
        DashboardPanelSpec(
            panel_id="kpi_panel",
            title="Executive KPI Summary",
            panel_type="kpi",
            grid_row=0,
            grid_col=0,
            bbox=_cell_box(0, 0),
        ),
        DashboardPanelSpec(
            panel_id="dual_axis_panel",
            title=f"{dual_chart.title}*",
            panel_type="dual_axis",
            grid_row=0,
            grid_col=1,
            bbox=dual_box,
            chart=dual_chart,
            mark_geometry=dual_geom,
        ),
        DashboardPanelSpec(
            panel_id="waterfall_panel",
            title=wf_chart.title,
            panel_type="waterfall",
            grid_row=0,
            grid_col=2,
            bbox=wf_box,
            chart=wf_chart,
            mark_geometry=wf_geom,
        ),
        DashboardPanelSpec(
            panel_id="table_panel",
            title="Regional Financial Breakdown†",
            panel_type="table",
            grid_row=1,
            grid_col=0,
            bbox=_cell_box(1, 0),
        ),
        DashboardPanelSpec(
            panel_id="heatmap_panel",
            title=hm_chart.title,
            panel_type="heatmap",
            grid_row=1,
            grid_col=1,
            bbox=hm_box,
            chart=hm_chart,
            mark_geometry=hm_geom,
        ),
        DashboardPanelSpec(
            panel_id="timeseries_panel",
            title=ts_chart.title,
            panel_type="timeseries",
            grid_row=1,
            grid_col=2,
            bbox=ts_box,
            chart=ts_chart,
            mark_geometry=ts_geom,
        ),
    )

    html = _render_dashboard_html(
        title=title,
        period=period,
        palette=palette,
        viewport_width=viewport_width,
        viewport_height=viewport_height,
        panels=panels,
        kpi_cards=kpi_cards,
        table_headers=table_headers,
        table_rows=table_rows,
        table_page=table_page,
        table_total_pages=table_total_pages,
        table_total_rows=table_total_rows,
        footnotes=footnotes,
        svg_w=svg_w,
        svg_h=svg_h,
    )

    return DashboardSpec(
        title=title,
        period=period,
        split=norm_split,
        palette_id=palette.palette_id,
        viewport_width=viewport_width,
        viewport_height=viewport_height,
        panels=panels,
        kpi_cards=kpi_cards,
        table_headers=table_headers,
        table_rows=table_rows,
        table_cells=table_cells,
        table_page=table_page,
        table_total_pages=table_total_pages,
        table_total_rows=table_total_rows,
        footnotes=footnotes,
        html=html,
    )


def _render_dashboard_html(
    *,
    title: str,
    period: str,
    palette: ChartPalette,
    viewport_width: int,
    viewport_height: int,
    panels: tuple[DashboardPanelSpec, ...],
    kpi_cards: tuple[KPICardSpec, ...],
    table_headers: tuple[str, ...],
    table_rows: tuple[dict[str, Any], ...],
    table_page: int,
    table_total_pages: int,
    table_total_rows: int,
    footnotes: tuple[DashboardFootnote, ...],
    svg_w: int,
    svg_h: int,
) -> str:
    page_bg = "#0b1120" if palette.is_dark else "#f1f5f9"
    card_bg = palette.plot_bg if palette.is_dark else "#ffffff"
    green_bg = "#064e3b" if palette.is_dark else "#dcfce7"
    green_fg = "#6ee7b7" if palette.is_dark else "#166534"
    red_bg = "#7f1d1d" if palette.is_dark else "#fee2e2"
    red_fg = "#fca5a5" if palette.is_dark else "#991b1b"

    kpi_tiles_html = []
    for card in kpi_cards:
        badge_cls = "delta-red" if card.badge_color == "red" else "delta-green"
        kpi_tiles_html.append(
            f'<div class="kpi-tile" data-gt="{_esc(card.card_id)}" '
            f'data-gt-id="{_esc(card.card_id)}" data-gt-role="kpi_card" '
            f'data-badge-color="{_esc(card.badge_color)}">'
            f'<div class="kpi-label">{_esc(card.label)}</div>'
            f'<div class="kpi-val">{_esc(card.formatted_value)}</div>'
            f'<span class="delta-badge {badge_cls}" data-gt="{_esc(card.card_id)}_delta" '
            f'data-gt-id="{_esc(card.card_id)}_delta">{_esc(card.formatted_delta)}</span>'
            f"</div>"
        )

    th_html = "".join(
        f'<th class="{"num" if idx > 0 else ""}">{_esc(h)}</th>'
        for idx, h in enumerate(table_headers)
    )
    tr_html_parts: list[str] = []
    for r_idx, row in enumerate(table_rows):
        reg = str(row["Region"])
        tds: list[str] = [
            f'<td data-gt="tbl_r{r_idx}_c0" data-gt-id="tbl_r{r_idx}_c0">{_esc(reg)}</td>'
        ]
        for c_idx, col_name in enumerate(table_headers[1:], start=1):
            val = row[col_name]
            cell_id = f"tbl_r{r_idx}_c{c_idx}"
            tds.append(
                f'<td class="num" data-gt="{cell_id}" data-gt-id="{cell_id}">'
                f"{_esc(_fmt_num(float(val)))}</td>"
            )
        tr_html_parts.append(f"<tr>{''.join(tds)}</tr>")

    panel_cards_html: list[str] = []
    for p in panels:
        if p.panel_type == "kpi":
            inner = f'<div class="kpi-grid">{"".join(kpi_tiles_html)}</div>'
        elif p.panel_type == "table":
            inner = (
                f'<div class="table-wrap">'
                f'<table data-gt="financial_table" data-gt-id="financial_table" data-gt-role="table">'
                f"<thead><tr>{th_html}</tr></thead>"
                f"<tbody>{''.join(tr_html_parts)}</tbody>"
                f"</table>"
                f'<div class="pagination-bar" data-gt="table_pagination" data-gt-id="table_pagination">'
                f"<span>Showing 1–{len(table_rows)} of {table_total_rows} rows (Page {table_page} of {table_total_pages})</span>"
                f'<div class="pager-btns">'
                f'<button type="button" class="pager-btn" disabled data-gt="pager_prev" data-gt-id="pager_prev">Prev</button>'
                f'<button type="button" class="pager-btn active" data-gt="pager_p1" data-gt-id="pager_p1">1</button>'
                f'<button type="button" class="pager-btn" data-gt="pager_next" data-gt-id="pager_next">Next</button>'
                f"</div></div></div>"
            )
        else:
            assert p.chart is not None
            svg_markup = render_chart_svg(p.chart, width=svg_w, height=svg_h)
            inner = f'<div class="chart-wrap">{svg_markup}</div>'

        panel_cards_html.append(
            f'<section class="panel" data-gt="{_esc(p.panel_id)}" '
            f'data-gt-id="{_esc(p.panel_id)}" data-gt-role="panel" '
            f'data-panel-type="{_esc(p.panel_type)}">'
            f'<div class="panel-hdr">{_esc(p.title)}</div>'
            f"{inner}"
            f"</section>"
        )

    fn_lines = "".join(
        f'<div class="footnote-line" data-gt="footnote_{idx}" data-gt-id="footnote_{idx}">'
        f"{_esc(fn.text)}</div>"
        for idx, fn in enumerate(footnotes)
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<title>{_esc(title)}</title>
<style>
  * {{ box-sizing: border-box; }}
  html, body {{
    margin: 0; padding: 0;
    width: 100%; height: 100%;
    background: {page_bg}; color: {palette.text};
    font-family: {palette.font_family}; font-size: 12px;
    overflow: hidden;
  }}
  .dash-root {{
    width: 100%; height: 100%;
    padding: 16px;
    display: flex; flex-direction: column; gap: 12px;
    overflow: hidden;
  }}
  .dash-header {{
    height: 54px; flex-shrink: 0;
    background: {card_bg}; border: 1px solid {palette.border}; border-radius: 8px;
    padding: 0 18px;
    display: flex; align-items: center; justify-content: space-between;
  }}
  .dash-title {{ font-size: 18px; font-weight: 700; margin: 0; }}
  .dash-meta {{ display: flex; gap: 10px; align-items: center; font-size: 12px; color: {palette.muted_text}; }}
  .chip {{
    padding: 4px 10px; border-radius: 6px; font-weight: 600; font-size: 11px;
    border: 1px solid {palette.border}; background: {page_bg}; color: {palette.text};
  }}
  .dash-grid {{
    flex: 1; min-height: 0;
    display: grid;
    grid-template-columns: repeat(3, 1fr);
    grid-template-rows: repeat(2, 1fr);
    gap: 12px;
  }}
  .panel {{
    background: {card_bg}; border: 1px solid {palette.border}; border-radius: 8px;
    padding: 8px 10px; display: flex; flex-direction: column; min-height: 0; overflow: hidden;
  }}
  .panel-hdr {{
    font-size: 13px; font-weight: 700; color: {palette.text};
    padding-bottom: 6px; margin-bottom: 4px; border-bottom: 1px solid {palette.grid};
    flex-shrink: 0;
  }}
  .chart-wrap {{
    flex: 1; min-height: 0; display: flex; align-items: center; justify-content: center;
    overflow: hidden;
  }}
  .chart-wrap svg {{ width: 100%; height: 100%; display: block; }}
  .kpi-grid {{
    flex: 1; display: grid; grid-template-columns: 1fr 1fr; grid-template-rows: 1fr 1fr;
    gap: 10px; padding: 6px 2px;
  }}
  .kpi-tile {{
    background: {page_bg}; border: 1px solid {palette.border}; border-radius: 6px;
    padding: 12px 14px; display: flex; flex-direction: column; justify-content: space-between;
  }}
  .kpi-label {{ font-size: 11px; font-weight: 600; color: {palette.muted_text}; text-transform: uppercase; }}
  .kpi-val {{ font-size: 24px; font-weight: 700; font-family: {palette.mono_font_family}; color: {palette.text}; }}
  .delta-badge {{
    display: inline-block; align-self: flex-start;
    padding: 3px 8px; border-radius: 999px; font-size: 11px; font-weight: 700;
    font-family: {palette.mono_font_family};
  }}
  .delta-green {{ background: {green_bg}; color: {green_fg}; }}
  .delta-red {{ background: {red_bg}; color: {red_fg}; }}
  .table-wrap {{
    flex: 1; display: flex; flex-direction: column; justify-content: space-between;
    overflow: hidden;
  }}
  table {{ width: 100%; border-collapse: collapse; }}
  th, td {{
    padding: 7px 8px; font-size: 12px; border-bottom: 1px solid {palette.grid};
    text-align: left;
  }}
  th {{ font-size: 11px; font-weight: 700; color: {palette.muted_text}; background: {page_bg}; }}
  th.num, td.num {{ text-align: right; font-family: {palette.mono_font_family}; }}
  .pagination-bar {{
    display: flex; align-items: center; justify-content: space-between;
    padding-top: 8px; font-size: 11px; color: {palette.muted_text};
  }}
  .pager-btns {{ display: flex; gap: 4px; }}
  .pager-btn {{
    padding: 3px 8px; font-size: 11px; border: 1px solid {palette.border};
    border-radius: 4px; background: {card_bg}; color: {palette.text};
  }}
  .pager-btn.active {{ background: {palette.series_colors[0]}; color: #ffffff; border-color: {palette.series_colors[0]}; }}
  .pager-btn:disabled {{ opacity: 0.45; }}
  .footnotes-bar {{
    height: 62px; flex-shrink: 0;
    background: {card_bg}; border: 1px solid {palette.border}; border-radius: 8px;
    padding: 8px 16px; display: flex; flex-direction: column; justify-content: center; gap: 4px;
  }}
  .footnote-line {{ font-size: 11px; color: {palette.text}; line-height: 1.35; }}
</style>
</head>
<body>
  <div class="dash-root">
    <header class="dash-header" data-gt="dashboard_header" data-gt-id="dashboard_header">
      <h1 class="dash-title" data-gt="dashboard_title" data-gt-id="dashboard_title">{_esc(title)}</h1>
      <div class="dash-meta">
        <span class="chip" data-gt="filter_period" data-gt-id="filter_period">{_esc(period)}</span>
        <span class="chip" data-gt="filter_scope" data-gt-id="filter_scope">All Regions</span>
        <span class="chip" data-gt="filter_currency" data-gt-id="filter_currency">USD ($M)</span>
      </div>
    </header>
    <div class="dash-grid">
      {"".join(panel_cards_html)}
    </div>
    <footer class="footnotes-bar" data-gt="footnotes_panel" data-gt-id="footnotes_panel" data-gt-role="panel">
      {fn_lines}
    </footer>
  </div>
</body>
</html>
"""


def dashboard_to_ground_truth(
    spec: DashboardSpec,
    *,
    readback: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Assemble exact structured ground truth (panels, marks, KPIs, table, footnotes) for QA & critic."""
    rb_by_key: dict[str, dict[str, Any]] = {}
    min_text_px = 11.0
    if readback and isinstance(readback.get("elements"), list):
        font_sizes: list[float] = []
        for el in readback["elements"]:
            k = str(el.get("gt_id") or el.get("key") or "")
            if k:
                rb_by_key[k] = el
            if el.get("visible") and isinstance(el.get("fontSizePx"), (int, float)):
                fs = float(el["fontSizePx"])
                if fs > 0:
                    font_sizes.append(fs)
        if font_sizes:
            min_text_px = min(min_text_px, min(font_sizes))

    panels_gt: list[dict[str, Any]] = []
    all_marks: list[dict[str, Any]] = []
    all_label_boxes: list[dict[str, Any]] = []

    for p in spec.panels:
        rb_el = rb_by_key.get(p.panel_id)
        if rb_el and isinstance(rb_el.get("rect"), dict):
            r = rb_el["rect"]
            p_bbox = [
                round(float(r["x"]), 2),
                round(float(r["y"]), 2),
                round(float(r["x"]) + float(r["width"]), 2),
                round(float(r["y"]) + float(r["height"]), 2),
            ]
            p_visible = bool(rb_el.get("visible", True))
            p_occluded = bool(rb_el.get("occluded", False))
        else:
            p_bbox = list(p.bbox)
            p_visible = True
            p_occluded = False

        entry: dict[str, Any] = {
            "panel_id": p.panel_id,
            "title": p.title,
            "panel_type": p.panel_type,
            "grid_row": p.grid_row,
            "grid_col": p.grid_col,
            "bbox": p_bbox,
            "visible": p_visible,
            "occluded": p_occluded,
        }
        if p.mark_geometry:
            entry["plot_box"] = p.mark_geometry["plot_box"]
            entry["mark_count"] = len(p.mark_geometry["marks"])
            all_marks.extend(p.mark_geometry["marks"])
            all_label_boxes.extend(p.mark_geometry["label_boxes"])
        panels_gt.append(entry)

    # Also record footnotes panel so evidence_panels=["footnotes_panel"] resolves cleanly.
    fn_el = rb_by_key.get("footnotes_panel")
    if fn_el and isinstance(fn_el.get("rect"), dict):
        fr = fn_el["rect"]
        fn_bbox = [
            round(float(fr["x"]), 2),
            round(float(fr["y"]), 2),
            round(float(fr["x"]) + float(fr["width"]), 2),
            round(float(fr["y"]) + float(fr["height"]), 2),
        ]
        fn_visible = bool(fn_el.get("visible", True))
        fn_occluded = bool(fn_el.get("occluded", False))
    else:
        fn_bbox = [16.0, float(spec.viewport_height - 78), float(spec.viewport_width - 16), float(spec.viewport_height - 16)]
        fn_visible = True
        fn_occluded = False

    footnotes_panel_entry = {
        "panel_id": "footnotes_panel",
        "title": "Footnotes",
        "panel_type": "footnotes",
        "bbox": fn_bbox,
        "visible": fn_visible,
        "occluded": fn_occluded,
    }

    series_names: list[str] = []
    for p in spec.panels:
        if p.chart is not None:
            for s in p.chart.series:
                if s.name and s.name not in series_names:
                    series_names.append(s.name)

    return {
        "domain": "dashboard",
        "is_dashboard": True,
        "title": spec.title,
        "period": spec.period,
        "palette_id": spec.palette_id,
        "panel_count": len(panels_gt),
        "canvas_width": spec.viewport_width,
        "canvas_height": spec.viewport_height,
        "has_footnote": bool(spec.footnotes),
        "series_names": series_names,
        "viewport": {"width": spec.viewport_width, "height": spec.viewport_height},
        "panels": panels_gt,
        "auxiliary_panels": [footnotes_panel_entry],
        "marks": all_marks,
        "label_boxes": all_label_boxes,
        "min_text_px": round(min_text_px, 2),
        "kpi_cards": [
            {
                "card_id": c.card_id,
                "panel_id": c.panel_id,
                "label": c.label,
                "value": c.value,
                "formatted_value": c.formatted_value,
                "delta_pct": c.delta_pct,
                "formatted_delta": c.formatted_delta,
                "badge_color": c.badge_color,
                "unit": c.unit,
                "linked_panel_id": c.linked_panel_id,
            }
            for c in spec.kpi_cards
        ],
        "table": {
            "panel_id": "table_panel",
            "headers": list(spec.table_headers),
            "rows": [dict(r) for r in spec.table_rows],
            "cells": [dict(c) for c in spec.table_cells],
            "page": spec.table_page,
            "total_pages": spec.table_total_pages,
            "total_rows": spec.table_total_rows,
        },
        "footnotes": [
            {
                "marker": fn.marker,
                "text": fn.text,
                "target_panel_id": fn.target_panel_id,
                "target_metric": fn.target_metric,
                "raw_value": fn.raw_value,
                "adjustment_op": fn.adjustment_op,
                "adjustment_amount": fn.adjustment_amount,
                "restated_value": fn.restated_value,
                "unit": fn.unit,
            }
            for fn in spec.footnotes
        ],
    }


def render_dashboard(
    spec: DashboardSpec,
    *,
    seed: int = 0,
    deadline_seconds: float = 45.0,
    renderer: Any = None,
) -> tuple[RenderedDashboard | None, str | None]:
    """Render a 1440x900 :class:`DashboardSpec` via offline Chromium with DOM GT readback."""
    if renderer is not None and hasattr(renderer, "render_page"):
        rendered: RenderedPage = renderer.render_page(
            spec.html,
            width=spec.viewport_width,
            height=spec.viewport_height,
            seed=seed,
            deadline_seconds=deadline_seconds,
            readback=DOM_GT_READBACK_JS,
        )
    elif callable(renderer):
        rendered = renderer(
            spec.html,
            width=spec.viewport_width,
            height=spec.viewport_height,
            seed=seed,
            deadline_seconds=deadline_seconds,
            readback=DOM_GT_READBACK_JS,
        )
    else:
        from ..document.render import ChromiumPagePool  # noqa: PLC0415

        with ChromiumPagePool() as pool:
            rendered = pool.render_page(
                spec.html,
                width=spec.viewport_width,
                height=spec.viewport_height,
                seed=seed,
                deadline_seconds=deadline_seconds,
                readback=DOM_GT_READBACK_JS,
            )

    if rendered.unavailable:
        return None, "browser_unavailable"
    if not rendered.finished or rendered.errors or not rendered.png:
        return None, "dashboard_render_failed"

    readback = extract_dom_gt_readback(rendered)
    vp = readback["viewport"]
    if float(vp["scrollWidth"]) > float(vp["width"]) + 2.0 or float(vp["scrollHeight"]) > float(vp["height"]) + 2.0:
        return None, "dashboard_viewport_overflow"

    gt = dashboard_to_ground_truth(spec, readback=readback)
    return (
        RenderedDashboard(
            spec=spec,
            png=rendered.png,
            image_width=spec.viewport_width,
            image_height=spec.viewport_height,
            readback=readback,
            ground_truth=gt,
        ),
        None,
    )


__all__ = [
    "DASHBOARD_HEIGHT",
    "DASHBOARD_WIDTH",
    "DashboardFootnote",
    "DashboardPanelSpec",
    "DashboardSpec",
    "KPICardSpec",
    "RenderedDashboard",
    "dashboard_to_ground_truth",
    "generate_dashboard_spec",
    "render_dashboard",
]
