"""Exact ground-truth chart Q&A generator computed strictly from :class:`ChartSpec`.

Every question and answer is derived mathematically from the underlying data table
(NEVER from rendered pixels) with explicit tolerance, zero-tie extremum checks,
epsilon-separated threshold counting, and unambiguous trend margins.
"""

from __future__ import annotations

import math
import random
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from .charts import (
    PALETTES,
    ChartSpec,
    detect_colliding_value_labels,
    dual_axis_bar_labels_shown,
)

QAType = Literal[
    "value_readoff",
    "argmax",
    "argmin",
    "difference",
    "sum",
    "ratio",
    "trend",
    "count",
    "legend_mapping",
    "dual_axis_readoff",
    "dual_axis_peak_bar",
    "dual_axis_secondary_readoff",
    "waterfall_bridge",
    "waterfall_bridge_step",
    "heatmap_cell",
    "heatmap_cell_lookup",
    "outlier_identification",
    "event_value",
    "timeseries_event_value",
    "red_kpi_minus_table",
    "footnote_restatement",
    "table_footnote_restatement",
    "cross_panel_waterfall_table",
    "regional_growth_spread",
    "table_extraction",
]

ALL_QA_TYPES: tuple[QAType, ...] = (
    "value_readoff",
    "argmax",
    "argmin",
    "difference",
    "sum",
    "ratio",
    "trend",
    "count",
    "legend_mapping",
    "dual_axis_readoff",
    "dual_axis_peak_bar",
    "waterfall_bridge",
    "heatmap_cell",
    "outlier_identification",
    "event_value",
)

ALL_DASHBOARD_QA_TYPES: tuple[QAType, ...] = (
    "red_kpi_minus_table",
    "dual_axis_peak_bar",
    "dual_axis_secondary_readoff",
    "footnote_restatement",
    "table_footnote_restatement",
    "cross_panel_waterfall_table",
    "waterfall_bridge_step",
    "heatmap_cell_lookup",
    "timeseries_event_value",
    "regional_growth_spread",
    "table_extraction",
)

_DEFAULT_NUMERIC_DASHBOARD_QA_POOL: tuple[QAType, ...] = (
    "footnote_restatement",
    "red_kpi_minus_table",
    "dual_axis_peak_bar",
    "cross_panel_waterfall_table",
    "waterfall_bridge_step",
    "dual_axis_secondary_readoff",
    "heatmap_cell_lookup",
    "regional_growth_spread",
    "table_footnote_restatement",
    "timeseries_event_value",
)

_GENERIC_DASHBOARD_TITLES: frozenset[str] = frozenset(
    {
        "executive revenue & operations intelligence",
        "global commercial performance dashboard",
        "enterprise saas financial & telemetry cockpit",
        "quarterly margin, pipeline & cloud ops review",
    }
)

_ALL_KNOWN_QA_TYPES: frozenset[str] = frozenset(ALL_QA_TYPES) | frozenset(ALL_DASHBOARD_QA_TYPES)

_OPTION_LETTERS: tuple[str, ...] = ("A", "B", "C", "D")

_DISTRACTOR_SERIES_POOL: tuple[str, ...] = (
    "Projected",
    "Archived",
    "Legacy",
    "Experimental",
    "External",
    "Internal",
    "Wholesale",
    "Regional",
    "Direct",
    "Benchmark",
)


@dataclass(frozen=True)
class ChartQA:
    """One exact ground-truth question/reference pair derived from a chart or dashboard."""

    qa_type: QAType
    prompt: str
    reference: Any
    kind: Literal["choice", "number", "table"]
    verifier_id: Literal["mcq_vqa.v1", "numeric_answer.v1", "table_qa.v1"]
    metadata: dict[str, Any] = field(default_factory=dict)
    evidence_panels: tuple[str, ...] = ()


def _clean_number(val: float) -> int | float:
    if abs(val - round(val)) < 1e-9:
        return int(round(val))
    return round(val, 4)


def _format_num(val: float) -> str:
    if abs(val - round(val)) < 1e-9:
        return str(int(round(val)))
    return f"{val:.4f}".rstrip("0").rstrip(".")


def _unit_phrase(unit: str) -> str:
    return f" (in {unit})" if unit else ""


def _build_mcq(
    question: str,
    *,
    correct_text: str,
    distractors: Sequence[str],
    rng: random.Random,
    qa_type: QAType,
    extra_meta: dict[str, Any] | None = None,
) -> ChartQA | None:
    unique_distractors: list[str] = []
    seen = {correct_text.strip().casefold()}
    for d in distractors:
        key = d.strip().casefold()
        if d.strip() and key not in seen:
            seen.add(key)
            unique_distractors.append(d.strip())
        if len(unique_distractors) == 3:
            break
    if len(unique_distractors) < 3:
        return None

    options = [correct_text.strip(), *unique_distractors]
    rng.shuffle(options)
    correct_idx = options.index(correct_text.strip())
    correct_letter = _OPTION_LETTERS[correct_idx]

    lines = [
        question,
        "",
        *(f"{letter}) {opt}" for letter, opt in zip(_OPTION_LETTERS, options)),
        "",
        "Answer with a single uppercase letter (A, B, C, or D).",
    ]
    meta: dict[str, Any] = {
        "qa_type": qa_type,
        "options": dict(zip(_OPTION_LETTERS, options)),
    }
    if extra_meta:
        meta.update(extra_meta)

    return ChartQA(
        qa_type=qa_type,
        prompt="\n".join(lines),
        reference=correct_letter,
        kind="choice",
        verifier_id="mcq_vqa.v1",
        metadata=meta,
    )


def _value_span(chart: ChartSpec) -> float:
    all_vals = [v for s in chart.series for v in s.values]
    if not all_vals:
        return 10.0
    return max(1.0, max(all_vals) - min(all_vals))


def _colliding_points(chart: ChartSpec) -> frozenset[tuple[int, int]]:
    """Return all ``(series_idx, point_idx)`` points whose rendered value label collides."""
    if not chart.data_labels_shown:
        return frozenset()
    detected = detect_colliding_value_labels(chart)
    if chart.colliding_label_points:
        return detected | frozenset(chart.colliding_label_points)
    return detected


def _dual_axis_secondary_indices(chart: ChartSpec) -> set[int]:
    if chart.chart_type != "dual_axis" or not chart.series:
        return set()
    sec = [i for i in chart.secondary_series_indices if 0 <= i < len(chart.series)]
    if not sec and len(chart.series) >= 2:
        sec = [len(chart.series) - 1]
    return set(sec)


def _series_axis_info(chart: ChartSpec, s_idx: int) -> tuple[bool, str, str, float]:
    """Return ``(is_secondary, y_label, unit, span)`` for ``s_idx`` on ``chart``."""
    sec_set = _dual_axis_secondary_indices(chart)
    if s_idx in sec_set:
        ser = chart.series[s_idx]
        eff_label = chart.secondary_y_label or chart.y_label
        eff_unit = chart.secondary_unit
        vals = list(ser.values)
        span = max(1.0, max(vals) - min(vals)) if vals else 10.0
        return True, eff_label, eff_unit, span
    if chart.chart_type == "dual_axis":
        prim_vals = [
            v
            for idx, s in enumerate(chart.series)
            if idx not in sec_set
            for v in s.values
        ]
        span = max(1.0, max(prim_vals) - min(prim_vals)) if prim_vals else _value_span(chart)
        return False, chart.y_label, chart.unit, span
    return False, chart.y_label, chart.unit, _value_span(chart)


def _is_point_labelled(
    chart: ChartSpec,
    s_idx: int,
    c_idx: int,
    colliding: frozenset[tuple[int, int]],
) -> bool:
    """Return True iff ``(s_idx, c_idx)`` actually renders a non-colliding data label."""
    if not chart.data_labels_shown:
        return False
    if chart.chart_type == "dual_axis":
        sec_set = _dual_axis_secondary_indices(chart)
        if s_idx not in sec_set and not dual_axis_bar_labels_shown(chart):
            return False
    return (s_idx, c_idx) not in colliding


def _has_clear_extremum_margin(
    values: Sequence[float],
    *,
    is_max: bool,
    chart_type: str,
    labels_readable: bool,
    value_span: float,
) -> bool:
    """Return True iff the extremum is unique and visually unambiguous vs the runner-up."""
    if len(values) < 2:
        return False
    ordered = sorted(values, reverse=is_max)
    best = ordered[0]
    second = ordered[1]
    gap = (best - second) if is_max else (second - best)
    if gap <= 1e-9:
        return False
    if labels_readable:
        return True
    if chart_type == "pie":
        total = sum(abs(v) for v in values)
        if total <= 1e-9:
            return False
        return (gap / total) >= 0.04
    span = max(max(values) - min(values), value_span, 1e-9)
    min_margin = max(0.08 * span, 0.05 * abs(best))
    return gap >= min_margin


def make_value_readoff_qa(chart: ChartSpec, rng: random.Random) -> ChartQA | None:
    """Ask for a single value read-off with exact tolerance when cleanly labeled, or 5% tol."""
    if not chart.series or not chart.categories:
        return None
    # Pie charts without data labels only show relative angles, not absolute values.
    if chart.chart_type == "pie" and not chart.data_labels_shown:
        return None
    if chart.chart_type in ("scatter", "scatter_regression") and not chart.data_labels_shown:
        return None

    colliding = _colliding_points(chart)

    if chart.chart_type in ("scatter", "scatter_regression"):
        clean_pairs = [
            (si, ci)
            for si in range(len(chart.series))
            for ci in range(len(chart.categories))
            if (si, ci) not in colliding
        ]
        if not clean_pairs:
            return None
        s_idx, c_idx = rng.choice(clean_pairs)
        point_labelled = True
    else:
        s_idx = rng.randrange(len(chart.series))
        c_idx = rng.randrange(len(chart.categories))
        point_labelled = _is_point_labelled(chart, s_idx, c_idx, colliding)

    ser = chart.series[s_idx]
    cat = chart.categories[c_idx]
    val = ser.values[c_idx]

    is_secondary, eff_y_label, eff_unit, span = _series_axis_info(chart, s_idx)

    if point_labelled:
        rel_tol = 0.01
        abs_tol = 1e-6
    else:
        rel_tol = 0.05 if chart.chart_type != "heatmap" else 0.08
        abs_tol = max(1.0, round(0.02 * span, 4))

    unit_text = _unit_phrase(eff_unit)
    axis_clause = " (read from the right Y-axis)" if is_secondary else ""
    if chart.chart_type == "waterfall":
        is_total = (
            len(chart.waterfall_roles) == len(chart.categories)
            and chart.waterfall_roles[c_idx] == "total"
        )
        if is_total:
            question = (
                f"From the waterfall chart '{chart.title}', what is the total {eff_y_label}{unit_text} "
                f"for '{cat}'? Return only the numeric value."
            )
        else:
            question = (
                f"From the waterfall chart '{chart.title}', what is the signed change (delta) in "
                f"{eff_y_label}{unit_text} for step '{cat}'? Return only the numeric value."
            )
    elif len(chart.series) == 1:
        question = (
            f"From the chart '{chart.title}', what is the {eff_y_label}{unit_text} "
            f"for {cat}? Return only the numeric value."
        )
    else:
        question = (
            f"From the chart '{chart.title}', what is the {eff_y_label}{unit_text}{axis_clause} "
            f"for series '{ser.name}' in {cat}? Return only the numeric value."
        )

    meta: dict[str, Any] = {
        "qa_type": "value_readoff",
        "abs_tol": abs_tol,
        "rel_tol": rel_tol,
        "data_labels_shown": point_labelled,
        "axis": "right" if is_secondary else "left",
    }
    if (s_idx, c_idx) in colliding:
        meta["label_collided"] = True
    if eff_unit:
        meta["unit"] = eff_unit

    return ChartQA(
        qa_type="value_readoff",
        prompt=question,
        reference=_clean_number(val),
        kind="number",
        verifier_id="numeric_answer.v1",
        metadata=meta,
    )


def make_extremum_qa(
    chart: ChartSpec,
    rng: random.Random,
    *,
    mode: Literal["argmax", "argmin"] = "argmax",
    allow_tie: bool = False,
) -> ChartQA | None:
    """Ask which category/series has the highest or lowest value (supporting controlled ties)."""
    if not chart.series or len(chart.categories) < 4:
        return None
    if chart.chart_type == "waterfall":
        return None

    is_max = mode == "argmax"
    superlative = "highest" if is_max else "lowest"
    colliding = _colliding_points(chart)
    span = _value_span(chart)
    eff_allow_tie = bool(allow_tie or chart.controlled_tie)

    def _build_tie_mcq(
        q: str,
        *,
        all_cats: Sequence[str],
        tied_cats: Sequence[str],
    ) -> ChartQA | None:
        pool = list(all_cats)
        rng.shuffle(pool)
        # Include at least one tied category and distinct non-tied categories as distractors.
        distractors: list[str] = []
        for c in tied_cats:
            if c not in distractors and len(distractors) < 2:
                distractors.append(c)
        for c in pool:
            if c not in distractors and len(distractors) < 3:
                distractors.append(c)
        return _build_mcq(
            q,
            correct_text="Tie",
            distractors=distractors,
            rng=rng,
            qa_type=mode,
            extra_meta={"is_tie": True, "tied_categories": list(tied_cats)},
        )

    def _has_clear_tie_margin(values: Sequence[float], *, labels_readable: bool) -> bool:
        target_v = max(values) if is_max else min(values)
        non_tied = [v for v in values if abs(v - target_v) > 1e-9]
        if not non_tied:
            return False
        runner = max(non_tied) if is_max else min(non_tied)
        gap = (target_v - runner) if is_max else (runner - target_v)
        if gap <= 1e-9:
            return False
        if labels_readable:
            return True
        v_span = max(max(values) - min(values), span, 1e-9)
        return gap >= max(0.08 * v_span, 0.05 * abs(target_v))

    def _scatter_series_peak_qa() -> ChartQA | None:
        scores = [
            (s.name, max(s.values) if is_max else min(s.values))
            for s in chart.series
        ]
        if not _has_clear_extremum_margin(
            [v for _, v in scores],
            is_max=is_max,
            chart_type="scatter",
            labels_readable=False,
            value_span=span,
        ):
            return None
        target_val = max(v for _, v in scores) if is_max else min(v for _, v in scores)
        winners = [name for name, v in scores if abs(v - target_val) < 1e-9]
        if len(winners) != 1:
            return None
        winner = winners[0]
        distractors = [name for name, _ in scores if name != winner]
        for extra_name in _DISTRACTOR_SERIES_POOL:
            if len(distractors) >= 3:
                break
            if extra_name != winner and extra_name not in distractors:
                distractors.append(extra_name)
        q = (
            f"In the scatter plot '{chart.title}', which series reaches the {superlative} "
            f"{chart.y_label}?"
        )
        return _build_mcq(q, correct_text=winner, distractors=distractors, rng=rng, qa_type=mode)

    # For scatter without point labels, ask which series has the overall highest/lowest peak.
    if chart.chart_type == "scatter" and not chart.data_labels_shown:
        return _scatter_series_peak_qa()

    if chart.chart_type == "stacked_bar":
        pairs = [
            (cat, sum(s.values[i] for s in chart.series))
            for i, cat in enumerate(chart.categories)
        ]
        totals = [v for _, v in pairs]
        totals_span = max(1.0, max(totals) - min(totals))
        target_val = max(totals) if is_max else min(totals)
        winners = [cat for cat, v in pairs if abs(v - target_val) < 1e-9]
        q = (
            f"In the stacked bar chart '{chart.title}', which {chart.x_label.lower()} has the "
            f"{superlative} combined total {chart.y_label}?"
        )
        if len(winners) > 1:
            if eff_allow_tie and _has_clear_tie_margin(
                totals, labels_readable=chart.data_labels_shown
            ):
                return _build_tie_mcq(q, all_cats=chart.categories, tied_cats=winners)
            return None
        if not _has_clear_extremum_margin(
            totals,
            is_max=is_max,
            chart_type="stacked_bar",
            labels_readable=chart.data_labels_shown,
            value_span=totals_span,
        ):
            return None
        winner = winners[0]
        distractors = [cat for cat, _ in pairs if cat != winner]
        rng.shuffle(distractors)
        return _build_mcq(q, correct_text=winner, distractors=distractors, rng=rng, qa_type=mode)

    series_order = list(range(len(chart.series)))
    rng.shuffle(series_order)
    # If chart has an intentional controlled tie on series 0 for this mode, prioritize series 0.
    if chart.controlled_tie and chart.tied_extremum_mode == mode and 0 in series_order:
        series_order.remove(0)
        series_order.insert(0, 0)

    for s_idx in series_order:
        ser = chart.series[s_idx]
        if len(ser.values) < 4:
            continue
        ordered_idxs = sorted(
            range(len(ser.values)),
            key=lambda idx: ser.values[idx],
            reverse=is_max,
        )
        best_idx, second_idx = ordered_idxs[0], ordered_idxs[1]
        if chart.chart_type in ("scatter", "scatter_regression") and (s_idx, best_idx) in colliding:
            continue
        labels_readable = _is_point_labelled(
            chart, s_idx, best_idx, colliding
        ) and _is_point_labelled(chart, s_idx, second_idx, colliding)

        target_val = ser.values[best_idx]
        tied_idxs = [i for i, v in enumerate(ser.values) if abs(v - target_val) < 1e-9]
        _is_sec, eff_y_label, _eff_unit, series_span = _series_axis_info(chart, s_idx)
        if len(chart.series) == 1:
            q = (
                f"In '{chart.title}', which {chart.x_label.lower()} has the {superlative} "
                f"{eff_y_label}?"
            )
        else:
            q = (
                f"In '{chart.title}', which {chart.x_label.lower()} has the {superlative} "
                f"{eff_y_label} for series '{ser.name}'?"
            )

        if len(tied_idxs) > 1:
            if eff_allow_tie and _has_clear_tie_margin(
                ser.values, labels_readable=labels_readable
            ):
                tied_cats = [chart.categories[i] for i in tied_idxs]
                return _build_tie_mcq(q, all_cats=chart.categories, tied_cats=tied_cats)
            continue

        if not _has_clear_extremum_margin(
            ser.values,
            is_max=is_max,
            chart_type=chart.chart_type,
            labels_readable=labels_readable,
            value_span=series_span,
        ):
            continue
        winner = chart.categories[best_idx]
        distractors = [cat for i, cat in enumerate(chart.categories) if i != best_idx]
        rng.shuffle(distractors)
        return _build_mcq(q, correct_text=winner, distractors=distractors, rng=rng, qa_type=mode)

    if chart.chart_type == "scatter":
        return _scatter_series_peak_qa()
    return None


def make_arithmetic_qa(
    chart: ChartSpec,
    rng: random.Random,
    *,
    op: Literal["difference", "sum", "ratio"] = "difference",
) -> ChartQA | None:
    """Compute exact difference, sum, or ratio strictly from the underlying data table."""
    if not chart.series or len(chart.categories) < 2:
        return None
    if chart.chart_type == "waterfall":
        return None
    if chart.chart_type == "pie" and not chart.data_labels_shown and op in ("difference", "sum"):
        return None
    if chart.chart_type == "scatter" and not chart.data_labels_shown:
        return None

    colliding = _colliding_points(chart)
    s_idx = rng.randrange(len(chart.series))
    ser = chart.series[s_idx]

    if op == "sum":
        if chart.chart_type in ("stacked_bar", "grouped_bar", "data_table") and len(chart.series) > 1:
            c_idx = rng.randrange(len(chart.categories))
            cat = chart.categories[c_idx]
            total = sum(s.values[c_idx] for s in chart.series)
            span = _value_span(chart)
            eff_unit = chart.unit
            unit_text = _unit_phrase(eff_unit)
            is_secondary = False
            question = (
                f"In '{chart.title}', what is the sum of {chart.y_label}{unit_text} "
                f"across all series for {cat}? Return only the numeric value."
            )
            n_terms = len(chart.series)
            # Stacked bars print the combined total at the top when data_labels_shown is True.
            all_labelled = chart.data_labels_shown and (
                chart.chart_type == "stacked_bar"
                or all((si, c_idx) not in colliding for si in range(len(chart.series)))
            )
        else:
            if chart.chart_type == "scatter":
                clean_series = [
                    si
                    for si, s in enumerate(chart.series)
                    if all((si, ci) not in colliding for ci in range(len(s.values)))
                ]
                if not clean_series:
                    return None
                s_idx = rng.choice(clean_series)
                ser = chart.series[s_idx]
            is_secondary, eff_y_label, eff_unit, span = _series_axis_info(chart, s_idx)
            unit_text = _unit_phrase(eff_unit)
            axis_clause = " (read from the right Y-axis)" if is_secondary else ""
            ser_clause = f" for series '{ser.name}'" if len(chart.series) > 1 else ""
            total = sum(ser.values)
            question = (
                f"In '{chart.title}', what is the total sum of {eff_y_label}{unit_text}"
                f"{axis_clause}{ser_clause} across all categories? Return only the numeric value."
            )
            n_terms = len(ser.values)
            all_labelled = all(
                _is_point_labelled(chart, s_idx, ci, colliding) for ci in range(len(ser.values))
            )
        rel_tol = 0.01 if all_labelled else 0.05
        abs_tol = 1e-4 if all_labelled else max(1.5, round(0.02 * span * n_terms, 4))
        meta: dict[str, Any] = {
            "qa_type": "sum",
            "abs_tol": abs_tol,
            "rel_tol": rel_tol,
            "data_labels_shown": all_labelled,
        }
        if chart.chart_type == "dual_axis":
            meta["axis"] = "right" if is_secondary else "left"
        if eff_unit:
            meta["unit"] = eff_unit
        return ChartQA(
            qa_type="sum",
            prompt=question,
            reference=_clean_number(total),
            kind="number",
            verifier_id="numeric_answer.v1",
            metadata=meta,
        )

    # Pick two distinct categories with strictly different values.
    series_order = [s_idx, *(i for i in range(len(chart.series)) if i != s_idx)]
    chosen_pair: tuple[int, int, int] | None = None
    for cand_s_idx in series_order:
        cand_ser = chart.series[cand_s_idx]
        indexed = list(enumerate(cand_ser.values))
        candidates: list[tuple[int, int]] = []
        for i, vi in indexed:
            for j, vj in indexed:
                if i == j or not (vi > vj and vj > 0):
                    continue
                if chart.chart_type == "scatter" and (
                    (cand_s_idx, i) in colliding or (cand_s_idx, j) in colliding
                ):
                    continue
                candidates.append((i, j))
        if candidates:
            hi_i, lo_j = rng.choice(candidates)
            chosen_pair = (cand_s_idx, hi_i, lo_j)
            break
    if chosen_pair is None:
        return None
    s_idx, hi_i, lo_j = chosen_pair
    ser = chart.series[s_idx]
    is_secondary, eff_y_label, eff_unit, span = _series_axis_info(chart, s_idx)
    unit_text = _unit_phrase(eff_unit)
    axis_clause = " (read from the right Y-axis)" if is_secondary else ""
    ser_clause = f" for series '{ser.name}'" if len(chart.series) > 1 else ""
    hi_cat, hi_val = chart.categories[hi_i], ser.values[hi_i]
    lo_cat, lo_val = chart.categories[lo_j], ser.values[lo_j]
    pair_labelled = _is_point_labelled(chart, s_idx, hi_i, colliding) and _is_point_labelled(
        chart, s_idx, lo_j, colliding
    )

    if op == "difference":
        diff = hi_val - lo_val
        question = (
            f"In '{chart.title}', how much higher is {eff_y_label}{unit_text}{axis_clause}{ser_clause} "
            f"for {hi_cat} than for {lo_cat}? Return only the numeric value."
        )
        rel_tol = 0.01 if pair_labelled else 0.06
        abs_tol = 1e-4 if pair_labelled else max(1.5, round(0.03 * span, 4))
        meta = {
            "qa_type": "difference",
            "abs_tol": abs_tol,
            "rel_tol": rel_tol,
            "data_labels_shown": pair_labelled,
        }
        if chart.chart_type == "dual_axis":
            meta["axis"] = "right" if is_secondary else "left"
        if eff_unit:
            meta["unit"] = eff_unit
        return ChartQA(
            qa_type="difference",
            prompt=question,
            reference=_clean_number(diff),
            kind="number",
            verifier_id="numeric_answer.v1",
            metadata=meta,
        )

    # op == "ratio"
    ratio = round(hi_val / lo_val, 4)
    question = (
        f"In '{chart.title}', what is the ratio of {eff_y_label}{axis_clause}{ser_clause} for {hi_cat} "
        f"divided by {lo_cat}? Return only the decimal number."
    )
    rel_tol = 0.02 if pair_labelled else 0.08
    abs_tol = 0.01 if pair_labelled else 0.05
    ratio_meta: dict[str, Any] = {
        "qa_type": "ratio",
        "abs_tol": abs_tol,
        "rel_tol": rel_tol,
        "data_labels_shown": pair_labelled,
    }
    if chart.chart_type == "dual_axis":
        ratio_meta["axis"] = "right" if is_secondary else "left"
    return ChartQA(
        qa_type="ratio",
        prompt=question,
        reference=_clean_number(ratio),
        kind="number",
        verifier_id="numeric_answer.v1",
        metadata=ratio_meta,
    )


def _classify_unambiguous_trend(values: Sequence[float]) -> str | None:
    """Classify an unambiguous trend with strict monotonicity and >=15% margin."""
    n = len(values)
    if n < 4:
        return None
    max_abs = max(max(abs(v) for v in values), 1.0)
    if all(values[i + 1] > values[i] for i in range(n - 1)):
        if (values[-1] - values[0]) >= 0.15 * max_abs:
            return "increasing"
    if all(values[i + 1] < values[i] for i in range(n - 1)):
        if (values[0] - values[-1]) >= 0.15 * max_abs:
            return "decreasing"
    peak_idx = max(range(n), key=lambda idx: values[idx])
    if 0 < peak_idx < n - 1:
        rises = all(values[i + 1] > values[i] for i in range(peak_idx))
        falls = all(values[i + 1] < values[i] for i in range(peak_idx, n - 1))
        margin = values[peak_idx] - max(values[0], values[-1])
        if rises and falls and margin >= 0.15 * max_abs:
            return "peak_middle"
    return None


def make_trend_qa(chart: ChartSpec, rng: random.Random) -> ChartQA | None:
    """Ask about an unambiguous increasing / decreasing / peak_middle trend."""
    if chart.chart_type not in ("line", "bar"):
        return None

    trend_labels = {
        "increasing": "Steadily increasing",
        "decreasing": "Steadily decreasing",
        "peak_middle": "Peaks in the middle then declines",
        "flat": "Remains constant / flat",
    }

    candidates: list[tuple[int, str]] = []
    for idx, ser in enumerate(chart.series):
        detected = _classify_unambiguous_trend(ser.values)
        if detected is not None:
            candidates.append((idx, detected))
    if not candidates:
        return None

    s_idx, trend = rng.choice(candidates)
    ser = chart.series[s_idx]
    correct_text = trend_labels[trend]
    distractors = [txt for key, txt in trend_labels.items() if key != trend]

    if len(chart.series) == 1:
        q = (
            f"Which option best describes the overall trend of {chart.y_label} "
            f"across {chart.x_label.lower()} in '{chart.title}'?"
        )
    else:
        q = (
            f"In '{chart.title}', which option best describes the overall trend of "
            f"series '{ser.name}' from {chart.categories[0]} to {chart.categories[-1]}?"
        )
    return _build_mcq(
        q,
        correct_text=correct_text,
        distractors=distractors,
        rng=rng,
        qa_type="trend",
        extra_meta={"trend_class": trend},
    )


def make_count_qa(chart: ChartSpec, rng: random.Random) -> ChartQA | None:
    """Count categories/points strictly exceeding threshold T with zero values within epsilon."""
    if not chart.series:
        return None
    if chart.chart_type == "waterfall":
        return None
    if chart.chart_type == "pie" and not chart.data_labels_shown:
        return None

    s_idx = rng.randrange(len(chart.series))
    ser = chart.series[s_idx]
    vals = sorted(ser.values)
    if len(vals) < 3:
        return None

    colliding = _colliding_points(chart)
    series_labelled = all(
        _is_point_labelled(chart, s_idx, ci, colliding) for ci in range(len(ser.values))
    )
    is_secondary, eff_y_label, eff_unit, _axis_span = _series_axis_info(chart, s_idx)
    span = max(1.0, vals[-1] - vals[0])
    eps = max(1.0, 0.02 * span) if series_labelled else max(2.0, 0.05 * span)

    # Find gaps between consecutive sorted values large enough to place a clean threshold T
    # with ZERO points within eps of T.
    valid_thresholds: list[float] = []
    for i in range(len(vals) - 1):
        lo_v, hi_v = vals[i], vals[i + 1]
        if hi_v - lo_v < 2.0 * eps:
            continue
        mid = (lo_v + hi_v) / 2.0
        # Prefer a clean integer threshold if it still respects the epsilon margin.
        cand = float(round(mid))
        if not (cand - lo_v >= eps and hi_v - cand >= eps):
            cand = round(mid, 1)
        if all(abs(v - cand) >= eps for v in vals):
            valid_thresholds.append(cand)

    if not valid_thresholds:
        return None

    threshold = rng.choice(valid_thresholds)
    count = sum(1 for v in ser.values if v > threshold)
    unit_suffix = f" {eff_unit}" if eff_unit else ""
    item_noun = "points" if chart.chart_type == "scatter" else "categories"
    axis_clause = " (read from the right Y-axis)" if is_secondary else ""
    ser_clause = f" in series '{ser.name}'" if len(chart.series) > 1 else ""
    question = (
        f"In '{chart.title}', how many {item_noun}{ser_clause}{axis_clause} have a {eff_y_label} "
        f"strictly greater than {_format_num(threshold)}{unit_suffix}? Return only an integer."
    )
    count_meta: dict[str, Any] = {
        "qa_type": "count",
        "threshold": threshold,
        "epsilon": round(eps, 4),
        "abs_tol": 0.0,
        "rel_tol": 0.0,
    }
    if chart.chart_type == "dual_axis":
        count_meta["axis"] = "right" if is_secondary else "left"
    if eff_unit:
        count_meta["unit"] = eff_unit
    return ChartQA(
        qa_type="count",
        prompt=question,
        reference=int(count),
        kind="number",
        verifier_id="numeric_answer.v1",
        metadata=count_meta,
    )


def make_legend_mapping_qa(chart: ChartSpec, rng: random.Random) -> ChartQA | None:
    """Ask which legend entry corresponds to a specific color swatch."""
    palette = PALETTES.get(chart.palette_id, PALETTES["corporate_blue"])
    if chart.chart_type == "pie":
        entries = list(chart.categories)
        noun = "category"
    elif len(chart.series) >= 2 and chart.chart_type in (
        "grouped_bar",
        "stacked_bar",
        "line",
        "scatter",
    ):
        entries = [s.name for s in chart.series]
        noun = "series"
    else:
        return None

    if len(entries) < 2:
        return None
    target_idx = rng.randrange(len(entries))
    if target_idx >= len(palette.series_color_names):
        return None
    color_name = palette.series_color_names[target_idx]
    correct_entry = entries[target_idx]

    distractors = [e for e in entries if e != correct_entry]
    for extra_name in _DISTRACTOR_SERIES_POOL:
        if len(distractors) >= 3:
            break
        if extra_name != correct_entry and extra_name not in distractors:
            distractors.append(extra_name)

    q = (
        f"According to the legend in '{chart.title}', which {noun} is represented by "
        f"the {color_name} color?"
    )
    return _build_mcq(
        q,
        correct_text=correct_entry,
        distractors=distractors,
        rng=rng,
        qa_type="legend_mapping",
        extra_meta={"color_name": color_name},
    )


def make_dual_axis_readoff_qa(chart: ChartSpec, rng: random.Random) -> ChartQA | None:
    """Ask for an exact right-axis value read-off from the secondary series of a dual-axis chart."""
    if chart.chart_type != "dual_axis" or not chart.series or not chart.categories:
        return None
    sec_idxs = [i for i in chart.secondary_series_indices if 0 <= i < len(chart.series)]
    if not sec_idxs and len(chart.series) >= 2:
        sec_idxs = [len(chart.series) - 1]
    if not sec_idxs:
        return None
    s_idx = sec_idxs[0]
    ser = chart.series[s_idx]
    c_idx = rng.randrange(len(chart.categories))
    cat = chart.categories[c_idx]
    val = ser.values[c_idx]
    sec_label = chart.secondary_y_label or ser.name
    sec_unit = chart.secondary_unit
    unit_text = _unit_phrase(sec_unit)
    span = max(1.0, max(ser.values) - min(ser.values))
    colliding = _colliding_points(chart)
    point_labelled = _is_point_labelled(chart, s_idx, c_idx, colliding)
    rel_tol = 0.01 if point_labelled else 0.05
    abs_tol = 1e-6 if point_labelled else max(0.5, round(0.02 * span, 4))
    q = (
        f"In the dual-axis chart '{chart.title}', reading from the right-hand Y-axis, "
        f"what is the {sec_label}{unit_text} for '{ser.name}' in {cat}? "
        "Return only the numeric value."
    )
    meta: dict[str, Any] = {
        "qa_type": "dual_axis_readoff",
        "axis": "right",
        "series": ser.name,
        "category": cat,
        "abs_tol": abs_tol,
        "rel_tol": rel_tol,
        "data_labels_shown": point_labelled,
    }
    if (s_idx, c_idx) in colliding:
        meta["label_collided"] = True
    if sec_unit:
        meta["unit"] = sec_unit
    return ChartQA(
        qa_type="dual_axis_readoff",
        prompt=q,
        reference=_clean_number(val),
        kind="number",
        verifier_id="numeric_answer.v1",
        metadata=meta,
    )


def make_dual_axis_peak_bar_qa(chart: ChartSpec, rng: random.Random) -> ChartQA | None:
    """Multi-hop: find where the right-axis line peaks, then read the left-axis bar value there."""
    _ = rng
    if chart.chart_type != "dual_axis" or len(chart.series) < 2 or not chart.categories:
        return None
    sec_idxs = [i for i in chart.secondary_series_indices if 0 <= i < len(chart.series)]
    sec_idx = sec_idxs[0] if sec_idxs else len(chart.series) - 1
    sec_set = set(sec_idxs) if sec_idxs else {sec_idx}
    prim_idxs = [i for i in range(len(chart.series)) if i not in sec_set]
    if not prim_idxs:
        return None
    bar_idx = prim_idxs[0]
    bar_ser = chart.series[bar_idx]
    line_ser = chart.series[sec_idx]
    if len(line_ser.values) < 2:
        return None
    ordered = sorted(range(len(line_ser.values)), key=lambda idx: line_ser.values[idx], reverse=True)
    if abs(line_ser.values[ordered[0]] - line_ser.values[ordered[1]]) < 1e-9:
        return None
    peak_idx = ordered[0]
    bar_val = bar_ser.values[peak_idx]
    unit_text = _unit_phrase(chart.unit)
    bar_span = max(1.0, max(bar_ser.values) - min(bar_ser.values))
    colliding = _colliding_points(chart)
    bar_labelled = _is_point_labelled(chart, bar_idx, peak_idx, colliding)
    rel_tol = 0.01 if bar_labelled else 0.05
    abs_tol = 1e-6 if bar_labelled else max(1.0, round(0.02 * bar_span, 4))
    q = (
        f"In '{chart.title}', identify the {chart.x_label.lower()} in which the right-axis line "
        f"'{line_ser.name}' reaches its peak, and return the left-axis '{bar_ser.name}' bar value"
        f"{unit_text} for that same {chart.x_label.lower()}. Return only the numeric value."
    )
    meta: dict[str, Any] = {
        "qa_type": "dual_axis_peak_bar",
        "peak_category": chart.categories[peak_idx],
        "abs_tol": abs_tol,
        "rel_tol": rel_tol,
        "data_labels_shown": bar_labelled,
    }
    if dual_axis_bar_labels_shown(chart) and (bar_idx, peak_idx) in colliding:
        meta["label_collided"] = True
    if chart.unit:
        meta["unit"] = chart.unit
    return ChartQA(
        qa_type="dual_axis_peak_bar",
        prompt=q,
        reference=_clean_number(bar_val),
        kind="number",
        verifier_id="numeric_answer.v1",
        metadata=meta,
    )


def make_waterfall_bridge_qa(chart: ChartSpec, rng: random.Random) -> ChartQA | None:
    """Ask for the running cumulative total after a specific step in a waterfall bridge chart."""
    if chart.chart_type != "waterfall" or not chart.series or len(chart.categories) < 3:
        return None
    cum = chart.waterfall_cumulative
    if len(cum) != len(chart.categories):
        return None
    # Pick an interior delta step so the model must actually accumulate the bridge!
    step_idx = rng.randint(1, len(chart.categories) - 2)
    step_name = chart.categories[step_idx]
    val = cum[step_idx]
    unit_text = _unit_phrase(chart.unit)
    span = max(1.0, max(cum) - min(cum))
    rel_tol = 0.01 if chart.data_labels_shown else 0.05
    abs_tol = 0.05 if chart.data_labels_shown else max(1.0, round(0.02 * span, 4))
    q = (
        f"In the waterfall chart '{chart.title}', what is the cumulative {chart.y_label}{unit_text} "
        f"immediately after applying '{step_name}'? Return only the numeric value."
    )
    meta: dict[str, Any] = {
        "qa_type": "waterfall_bridge",
        "step_category": step_name,
        "abs_tol": abs_tol,
        "rel_tol": rel_tol,
    }
    if chart.unit:
        meta["unit"] = chart.unit
    return ChartQA(
        qa_type="waterfall_bridge",
        prompt=q,
        reference=_clean_number(val),
        kind="number",
        verifier_id="numeric_answer.v1",
        metadata=meta,
    )


def make_heatmap_cell_qa(chart: ChartSpec, rng: random.Random) -> ChartQA | None:
    """Ask for a specific cell value in a heatmap (annotated or color-scale read-off)."""
    if chart.chart_type != "heatmap" or not chart.series or not chart.categories:
        return None
    r_idx = rng.randrange(len(chart.categories))
    c_idx = rng.randrange(len(chart.series))
    row_name = chart.categories[r_idx]
    col_name = chart.series[c_idx].name
    val = chart.series[c_idx].values[r_idx]
    span = _value_span(chart)
    rel_tol = 0.01 if chart.data_labels_shown else 0.08
    abs_tol = 1e-6 if chart.data_labels_shown else max(2.0, round(0.05 * span, 4))
    unit_text = _unit_phrase(chart.unit)
    q = (
        f"In the heatmap '{chart.title}', what is the {chart.y_label}{unit_text} "
        f"at row '{row_name}' and column '{col_name}'? Return only the numeric value."
    )
    meta: dict[str, Any] = {
        "qa_type": "heatmap_cell",
        "row": row_name,
        "col": col_name,
        "abs_tol": abs_tol,
        "rel_tol": rel_tol,
        "data_labels_shown": chart.data_labels_shown,
    }
    if chart.unit:
        meta["unit"] = chart.unit
    return ChartQA(
        qa_type="heatmap_cell",
        prompt=q,
        reference=_clean_number(val),
        kind="number",
        verifier_id="numeric_answer.v1",
        metadata=meta,
    )


def make_outlier_identification_qa(chart: ChartSpec, rng: random.Random) -> ChartQA | None:
    """Ask which point is the highlighted OLS outlier in a scatter_regression chart."""
    if chart.chart_type != "scatter_regression" or not chart.regression_stats:
        return None
    outliers = chart.regression_stats.get("outlier_points") or []
    if not outliers:
        return None
    out_cat = str(outliers[0]["category"])
    distractors = [c for c in chart.categories if c != out_cat]
    rng.shuffle(distractors)
    q = (
        f"In '{chart.title}', which labeled data point is the primary outlier furthest "
        "from the OLS regression line?"
    )
    return _build_mcq(
        q,
        correct_text=out_cat,
        distractors=distractors,
        rng=rng,
        qa_type="outlier_identification",
        extra_meta={"outlier_x": outliers[0]["x"], "outlier_y": outliers[0]["y"]},
    )


def make_event_value_qa(chart: ChartSpec, rng: random.Random) -> ChartQA | None:
    """Ask for the series value at an annotated event callout in an annotated_timeseries chart."""
    if chart.chart_type != "annotated_timeseries" or not chart.event_annotations:
        return None
    ev = rng.choice(chart.event_annotations)
    ev_label = str(ev["label"])
    val = float(ev["value"])
    s_name = str(ev.get("series") or chart.series[0].name)
    unit_text = _unit_phrase(chart.unit)
    span = _value_span(chart)
    rel_tol = 0.01 if chart.data_labels_shown else 0.05
    abs_tol = 1e-6 if chart.data_labels_shown else max(1.0, round(0.02 * span, 4))
    q = (
        f"In '{chart.title}', what is the {chart.y_label}{unit_text} for series '{s_name}' "
        f"at the annotated event '{ev_label}'? Return only the numeric value."
    )
    meta: dict[str, Any] = {
        "qa_type": "event_value",
        "event_label": ev_label,
        "abs_tol": abs_tol,
        "rel_tol": rel_tol,
        "data_labels_shown": chart.data_labels_shown,
    }
    if chart.unit:
        meta["unit"] = chart.unit
    return ChartQA(
        qa_type="event_value",
        prompt=q,
        reference=_clean_number(val),
        kind="number",
        verifier_id="numeric_answer.v1",
        metadata=meta,
    )


def _generate_one_qa(chart: ChartSpec, qa_type: str, rng: random.Random) -> ChartQA | None:
    if qa_type not in _ALL_KNOWN_QA_TYPES:
        raise ValueError(f"Unknown QA type: {qa_type!r}; supported: {sorted(ALL_QA_TYPES)}")
    if qa_type == "value_readoff":
        return make_value_readoff_qa(chart, rng)
    if qa_type == "argmax":
        return make_extremum_qa(chart, rng, mode="argmax")
    if qa_type == "argmin":
        return make_extremum_qa(chart, rng, mode="argmin")
    if qa_type == "difference":
        return make_arithmetic_qa(chart, rng, op="difference")
    if qa_type == "sum":
        return make_arithmetic_qa(chart, rng, op="sum")
    if qa_type == "ratio":
        return make_arithmetic_qa(chart, rng, op="ratio")
    if qa_type == "trend":
        return make_trend_qa(chart, rng)
    if qa_type == "count":
        return make_count_qa(chart, rng)
    if qa_type == "legend_mapping":
        return make_legend_mapping_qa(chart, rng)
    if qa_type == "dual_axis_readoff":
        return make_dual_axis_readoff_qa(chart, rng)
    if qa_type == "dual_axis_peak_bar":
        return make_dual_axis_peak_bar_qa(chart, rng)
    if qa_type == "waterfall_bridge":
        return make_waterfall_bridge_qa(chart, rng)
    if qa_type == "heatmap_cell":
        return make_heatmap_cell_qa(chart, rng)
    if qa_type == "outlier_identification":
        return make_outlier_identification_qa(chart, rng)
    if qa_type == "event_value":
        return make_event_value_qa(chart, rng)
    return None


def generate_chart_qa(
    chart: ChartSpec,
    *,
    seed: int,
    qa_types: Sequence[str] | None = None,
    max_questions: int = 2,
) -> list[ChartQA]:
    """Deterministically generate up to ``max_questions`` exact Q&A pairs for ``chart``.

    Raises ``ValueError`` if ``qa_types`` contains any unknown QA type instead of silently
    dropping it. When ``qa_types`` is omitted, alternates numeric and MCQ families so each
    chart produces balanced coverage across ``numeric_answer.v1`` and ``mcq_vqa.v1``.
    """
    rng = random.Random(int(seed))
    target = max(1, int(max_questions))

    if qa_types is not None:
        unknown = [t for t in qa_types if t not in ALL_QA_TYPES]
        if unknown:
            raise ValueError(
                f"Unknown QA type: {unknown[0]!r}; supported: {sorted(ALL_QA_TYPES)}"
            )
        ordered: list[QAType] = [t for t in qa_types]  # type: ignore[misc]
    else:
        numeric_pool: list[QAType] = ["value_readoff", "difference", "sum", "ratio", "count"]
        mcq_pool: list[QAType] = ["argmax", "argmin", "trend", "legend_mapping"]
        if chart.chart_type == "dual_axis":
            numeric_pool = ["dual_axis_readoff", "dual_axis_peak_bar", *numeric_pool]
            tail = numeric_pool[2:]
            rng.shuffle(tail)
            numeric_pool[2:] = tail
        elif chart.chart_type == "waterfall":
            numeric_pool = ["waterfall_bridge", "value_readoff"]
            mcq_pool = []
        elif chart.chart_type == "heatmap":
            numeric_pool = ["heatmap_cell", *numeric_pool]
            tail = numeric_pool[1:]
            rng.shuffle(tail)
            numeric_pool[1:] = tail
        elif chart.chart_type == "scatter_regression":
            mcq_pool = ["outlier_identification", *mcq_pool]
            rng.shuffle(numeric_pool)
        elif chart.chart_type == "annotated_timeseries":
            numeric_pool = ["event_value", *numeric_pool]
            tail = numeric_pool[1:]
            rng.shuffle(tail)
            numeric_pool[1:] = tail
        else:
            rng.shuffle(numeric_pool)
        if chart.chart_type == "scatter_regression":
            mcq_tail = mcq_pool[1:]
            rng.shuffle(mcq_tail)
            mcq_pool[1:] = mcq_tail
        else:
            rng.shuffle(mcq_pool)
        # Interleave numeric and MCQ candidates deterministically.
        ordered = []
        start_with_mcq = bool(rng.randint(0, 1))
        if chart.chart_type in ("dual_axis", "waterfall", "heatmap", "annotated_timeseries"):
            start_with_mcq = False
        elif chart.chart_type == "scatter_regression":
            start_with_mcq = True
        first, second = (mcq_pool, numeric_pool) if start_with_mcq else (numeric_pool, mcq_pool)
        for i in range(max(len(first), len(second))):
            if i < len(first):
                ordered.append(first[i])
            if i < len(second):
                ordered.append(second[i])

    out: list[ChartQA] = []
    seen_prompts: set[str] = set()
    for q_type in ordered:
        if len(out) >= target:
            break
        qa = _generate_one_qa(chart, q_type, rng)
        if qa is None or qa.prompt in seen_prompts:
            continue
        if isinstance(qa.reference, float) and not math.isfinite(qa.reference):
            continue
        seen_prompts.add(qa.prompt)
        out.append(qa)
    return out


# ---------------------------------------------------------------------------
# Multi-hop cross-panel BI dashboard Q&A
# ---------------------------------------------------------------------------


def _extract_dashboard_brief_context(
    dashboard: Any,
    *,
    brief: str | None = None,
    spec: Any = None,
) -> tuple[str, list[str] | None]:
    """Collect scenario brief text and optional explicit question_types from ``brief``/``spec``."""
    parts: list[str] = []
    explicit_qtypes: list[str] | None = None

    if isinstance(brief, str) and brief.strip():
        parts.append(brief.strip())

    if spec is not None:
        if isinstance(spec, dict):
            extra = spec.get("extra") if isinstance(spec.get("extra"), dict) else {}
            for src in (spec, extra):
                for key in ("question_types", "qa_types"):
                    raw_qt = src.get(key)
                    if (
                        explicit_qtypes is None
                        and isinstance(raw_qt, Sequence)
                        and not isinstance(raw_qt, (str, bytes))
                        and len(raw_qt) > 0
                    ):
                        explicit_qtypes = [str(x).strip() for x in raw_qt if str(x).strip()]
                for tkey in ("brief", "prompt", "title", "scenario_name", "description"):
                    val = src.get(tkey)
                    if isinstance(val, str) and val.strip():
                        parts.append(val.strip())
        else:
            extra = getattr(spec, "extra", None)
            extra_d = extra if isinstance(extra, dict) else {}
            for src_val in (
                getattr(spec, "qa_types", None),
                getattr(spec, "question_types", None),
                extra_d.get("question_types"),
                extra_d.get("qa_types"),
            ):
                if (
                    explicit_qtypes is None
                    and isinstance(src_val, Sequence)
                    and not isinstance(src_val, (str, bytes))
                    and len(src_val) > 0
                ):
                    explicit_qtypes = [str(x).strip() for x in src_val if str(x).strip()]
            for attr in ("brief", "prompt", "title"):
                val = getattr(spec, attr, None)
                if isinstance(val, str) and val.strip():
                    parts.append(val.strip())
            for tkey in ("brief", "prompt", "title", "scenario_name", "description"):
                val = extra_d.get(tkey)
                if isinstance(val, str) and val.strip():
                    parts.append(val.strip())

    dash_title = str(getattr(dashboard, "title", "") or "").strip()
    if dash_title and dash_title.casefold() not in _GENERIC_DASHBOARD_TITLES:
        parts.append(dash_title)

    return " ".join(parts).casefold(), explicit_qtypes


def _select_dashboard_qa_order(
    dashboard: Any,
    *,
    rng: random.Random,
    brief: str | None = None,
    spec: Any = None,
) -> list[QAType]:
    """Select diverse, brief-aligned dashboard QA templates deterministically."""
    brief_low, explicit_qtypes = _extract_dashboard_brief_context(
        dashboard, brief=brief, spec=spec
    )
    if explicit_qtypes:
        unknown = [t for t in explicit_qtypes if t not in ALL_DASHBOARD_QA_TYPES]
        if unknown:
            raise ValueError(
                f"Unknown QA type: {unknown[0]!r}; supported: {sorted(ALL_DASHBOARD_QA_TYPES)}"
            )
        return [t for t in explicit_qtypes]  # type: ignore[misc]

    prioritized: list[QAType] = []

    def _add(qtype: QAType) -> None:
        if qtype not in prioritized:
            prioritized.append(qtype)

    if brief_low:
        # Dual-axis / secondary scale attribution
        if any(
            kw in brief_low
            for kw in (
                "dual-axis",
                "dual axis",
                "secondary axis",
                "secondary scale",
                "scale attribution",
                "right-axis",
                "right axis",
                "operating margin",
                "margin trend",
            )
        ):
            _add("dual_axis_peak_bar")
            _add("dual_axis_secondary_readoff")

        # Waterfall / EBITDA bridge / step delta
        if any(
            kw in brief_low
            for kw in (
                "waterfall",
                "ebitda",
                "bridge",
                "step delta",
                "net variance",
                "net movement",
            )
        ):
            _add("waterfall_bridge_step")
            _add("cross_panel_waterfall_table")

        # Heatmap / retention / cohort matrix
        if any(
            kw in brief_low
            for kw in (
                "heatmap",
                "retention",
                "cohort",
                "color scale",
                "color-scale",
            )
        ):
            _add("heatmap_cell_lookup")

        # Time-series / latency / release events / SLA
        if any(
            kw in brief_low
            for kw in (
                "timeseries",
                "time-series",
                "time series",
                "latency",
                "release event",
                "event marker",
                "annotated event",
            )
        ):
            _add("timeseries_event_value")

        # Footnotes / restatements / carve-outs / currency / rebates / provisions
        if any(
            kw in brief_low
            for kw in (
                "footnote",
                "restat",
                "carve-out",
                "carveout",
                "currency",
                "override",
                "provision",
                "rebate",
                "one-off",
                "one-time",
                "asterisk",
            )
        ):
            if any(
                kw in brief_low
                for kw in ("emea", "rebate", "currency", "one-off", "one-time", "recurring", "table")
            ):
                _add("table_footnote_restatement")
                _add("footnote_restatement")
            else:
                _add("footnote_restatement")
                _add("table_footnote_restatement")

        # Red KPI badge / negative KPI / ARR delta
        if any(
            kw in brief_low
            for kw in (
                "red kpi",
                "red delta",
                "red-badge",
                "red badge",
                "negative kpi",
                "negative margin",
                "arr delta",
                "underperforming",
            )
        ):
            _add("red_kpi_minus_table")

        # Regional table / growth spread / dense matrix / pagination
        if any(
            kw in brief_low
            for kw in (
                "regional breakdown",
                "regional table",
                "regional matrix",
                "regional growth",
                "paginat",
                "cell lookup",
                "cell extraction",
                "growth spread",
                "table cell",
                "cross-lookup",
            )
        ):
            _add("regional_growth_spread")
            _add("red_kpi_minus_table")

    # Fill remaining slots from a seed-shuffled numeric pool so distinct seeds vary cleanly.
    remaining: list[QAType] = [q for q in _DEFAULT_NUMERIC_DASHBOARD_QA_POOL if q not in prioritized]
    rng.shuffle(remaining)
    return [*prioritized, *remaining]


def generate_dashboard_qa(
    dashboard: Any,
    *,
    seed: int = 42,
    qa_types: Sequence[str] | None = None,
    max_questions: int = 3,
    brief: str | None = None,
    spec: Any = None,
) -> list[ChartQA]:
    """Generate multi-hop cross-panel Q&A with explicit ``evidence_panels`` for a BI dashboard.

    When ``qa_types`` is omitted, selects brief-aligned and seed-diverse templates across all
    6 dashboard panels (dual-axis, waterfall bridge, regional table, heatmap, annotated
    time-series, KPI cards, and answer-changing footnotes) while remaining 100% deterministic
    from ground-truth panel data. Raises ``ValueError`` on any unknown QA type.
    """
    rng = random.Random(int(seed))
    target = max(1, int(max_questions))

    if qa_types is not None:
        unknown = [t for t in qa_types if t not in ALL_DASHBOARD_QA_TYPES]
        if unknown:
            raise ValueError(
                f"Unknown QA type: {unknown[0]!r}; supported: {sorted(ALL_DASHBOARD_QA_TYPES)}"
            )
        ordered: list[QAType] = [t for t in qa_types]  # type: ignore[misc]
    else:
        ordered = _select_dashboard_qa_order(dashboard, rng=rng, brief=brief, spec=spec)

    panels_by_id = {p.panel_id: p for p in dashboard.panels}
    out: list[ChartQA] = []

    for q_type in ordered:
        if len(out) >= target:
            break
        qa: ChartQA | None = None

        if q_type == "red_kpi_minus_table":
            red_cards = [c for c in dashboard.kpi_cards if c.badge_color == "red"]
            if len(red_cards) == 1 and dashboard.table_rows:
                red_card = red_cards[0]
                row = rng.choice(dashboard.table_rows)
                reg = str(row["Region"])
                reg_growth = float(row["Growth (%)"])
                ans = round(float(red_card.delta_pct) - reg_growth, 2)
                ev_panels = ("kpi_panel", "table_panel")
                q = (
                    f"In '{dashboard.title}', find the KPI card with a red delta badge and take "
                    f"its percentage delta value, then subtract the 'Growth (%)' value for region "
                    f"'{reg}' in the Regional Financial Breakdown table. Return only the numeric value."
                )
                qa = ChartQA(
                    qa_type="red_kpi_minus_table",
                    prompt=q,
                    reference=_clean_number(ans),
                    kind="number",
                    verifier_id="numeric_answer.v1",
                    metadata={
                        "qa_type": "red_kpi_minus_table",
                        "evidence_panels": list(ev_panels),
                        "red_kpi_card_id": red_card.card_id,
                        "table_region": reg,
                        "abs_tol": 0.05,
                        "rel_tol": 0.01,
                    },
                    evidence_panels=ev_panels,
                )

        elif q_type == "dual_axis_peak_bar":
            dual_p = panels_by_id.get("dual_axis_panel")
            if dual_p is not None and dual_p.chart is not None:
                base = make_dual_axis_peak_bar_qa(dual_p.chart, rng)
                if base is not None:
                    ev_panels = ("dual_axis_panel",)
                    qa = ChartQA(
                        qa_type="dual_axis_peak_bar",
                        prompt=(
                            f"In the '{dual_p.title}' panel of '{dashboard.title}', which month "
                            f"does the right-axis '{dual_p.chart.series[1].name}' line peak, and "
                            f"what is the left-axis '{dual_p.chart.series[0].name}' bar value "
                            f"({dual_p.chart.unit}) in that month? Return only the numeric value."
                        ),
                        reference=base.reference,
                        kind="number",
                        verifier_id="numeric_answer.v1",
                        metadata={
                            **base.metadata,
                            "evidence_panels": list(ev_panels),
                        },
                        evidence_panels=ev_panels,
                    )

        elif q_type == "dual_axis_secondary_readoff":
            dual_p = panels_by_id.get("dual_axis_panel")
            if dual_p is not None and dual_p.chart is not None:
                base = make_dual_axis_readoff_qa(dual_p.chart, rng)
                if base is not None:
                    ev_panels = ("dual_axis_panel",)
                    cat = str(base.metadata.get("category") or "")
                    sec_ser = str(base.metadata.get("series") or dual_p.chart.series[1].name)
                    sec_unit = dual_p.chart.secondary_unit or "%"
                    qa = ChartQA(
                        qa_type="dual_axis_secondary_readoff",
                        prompt=(
                            f"In the '{dual_p.title}' dual-axis panel of '{dashboard.title}', "
                            f"reading strictly from the right-hand Y-axis ({sec_unit}), what is "
                            f"the '{sec_ser}' value in {cat}? Return only the numeric value."
                        ),
                        reference=base.reference,
                        kind="number",
                        verifier_id="numeric_answer.v1",
                        metadata={
                            **base.metadata,
                            "qa_type": "dual_axis_secondary_readoff",
                            "evidence_panels": list(ev_panels),
                        },
                        evidence_panels=ev_panels,
                    )

        elif q_type == "footnote_restatement":
            if dashboard.footnotes:
                fn = dashboard.footnotes[0]
                ev_panels = (fn.target_panel_id, "footnotes_panel")
                q = (
                    f"In '{dashboard.title}', accounting for footnote '{fn.marker}' at the bottom "
                    f"of the dashboard, what is the restated {fn.target_metric} Revenue "
                    f"(in {fn.unit})? Return only the numeric value."
                )
                qa = ChartQA(
                    qa_type="footnote_restatement",
                    prompt=q,
                    reference=_clean_number(fn.restated_value),
                    kind="number",
                    verifier_id="numeric_answer.v1",
                    metadata={
                        "qa_type": "footnote_restatement",
                        "evidence_panels": list(ev_panels),
                        "footnote_marker": fn.marker,
                        "raw_value": fn.raw_value,
                        "adjustment_amount": fn.adjustment_amount,
                        "restated_value": fn.restated_value,
                        "footnote_flipped_answer": abs(fn.restated_value - fn.raw_value) > 1e-6,
                        "unit": fn.unit,
                        "abs_tol": 0.05,
                        "rel_tol": 0.01,
                    },
                    evidence_panels=ev_panels,
                )

        elif q_type == "table_footnote_restatement":
            if len(dashboard.footnotes) >= 2:
                fn = dashboard.footnotes[1]
                ev_panels = (fn.target_panel_id, "footnotes_panel")
                q = (
                    f"In '{dashboard.title}', applying footnote '{fn.marker}' at the bottom of "
                    f"the dashboard to the Regional Financial Breakdown table, what is the "
                    f"restated recurring {fn.target_metric} Revenue (in {fn.unit})? "
                    "Return only the numeric value."
                )
                qa = ChartQA(
                    qa_type="table_footnote_restatement",
                    prompt=q,
                    reference=_clean_number(fn.restated_value),
                    kind="number",
                    verifier_id="numeric_answer.v1",
                    metadata={
                        "qa_type": "table_footnote_restatement",
                        "evidence_panels": list(ev_panels),
                        "footnote_marker": fn.marker,
                        "raw_value": fn.raw_value,
                        "adjustment_amount": fn.adjustment_amount,
                        "restated_value": fn.restated_value,
                        "footnote_flipped_answer": abs(fn.restated_value - fn.raw_value) > 1e-6,
                        "unit": fn.unit,
                        "abs_tol": 0.05,
                        "rel_tol": 0.01,
                    },
                    evidence_panels=ev_panels,
                )

        elif q_type == "cross_panel_waterfall_table":
            wf_p = panels_by_id.get("waterfall_panel")
            if wf_p is not None and wf_p.chart is not None and dashboard.table_rows:
                wf_close = float(wf_p.chart.series[0].values[-1])
                tbl_sum = round(sum(float(r["Revenue ($M)"]) for r in dashboard.table_rows), 2)
                diff = round(tbl_sum - wf_close, 2)
                ev_panels = ("waterfall_panel", "table_panel")
                q = (
                    f"In '{dashboard.title}', compute the sum of 'Revenue ($M)' across all rows "
                    f"shown on Page 1 of the Regional Financial Breakdown table, minus the final "
                    f"closing total '{wf_p.chart.categories[-1]}' in the '{wf_p.title}' waterfall "
                    "panel. Return only the numeric value."
                )
                qa = ChartQA(
                    qa_type="cross_panel_waterfall_table",
                    prompt=q,
                    reference=_clean_number(diff),
                    kind="number",
                    verifier_id="numeric_answer.v1",
                    metadata={
                        "qa_type": "cross_panel_waterfall_table",
                        "evidence_panels": list(ev_panels),
                        "table_revenue_sum": tbl_sum,
                        "waterfall_closing": wf_close,
                        "abs_tol": 0.1,
                        "rel_tol": 0.01,
                    },
                    evidence_panels=ev_panels,
                )

        elif q_type == "waterfall_bridge_step":
            wf_p = panels_by_id.get("waterfall_panel")
            if wf_p is not None and wf_p.chart is not None:
                base = make_waterfall_bridge_qa(wf_p.chart, rng)
                if base is not None:
                    ev_panels = ("waterfall_panel",)
                    step_name = str(base.metadata.get("step_category") or "")
                    unit_text = _unit_phrase(wf_p.chart.unit)
                    qa = ChartQA(
                        qa_type="waterfall_bridge_step",
                        prompt=(
                            f"In the '{wf_p.title}' waterfall panel of '{dashboard.title}', what "
                            f"is the cumulative {wf_p.chart.y_label}{unit_text} immediately after "
                            f"applying bridge step '{step_name}'? Return only the numeric value."
                        ),
                        reference=base.reference,
                        kind="number",
                        verifier_id="numeric_answer.v1",
                        metadata={
                            **base.metadata,
                            "qa_type": "waterfall_bridge_step",
                            "evidence_panels": list(ev_panels),
                        },
                        evidence_panels=ev_panels,
                    )

        elif q_type == "heatmap_cell_lookup":
            hm_p = panels_by_id.get("heatmap_panel")
            if hm_p is not None and hm_p.chart is not None:
                base = make_heatmap_cell_qa(hm_p.chart, rng)
                if base is not None:
                    ev_panels = ("heatmap_panel",)
                    row_name = str(base.metadata.get("row") or "")
                    col_name = str(base.metadata.get("col") or "")
                    unit_text = _unit_phrase(hm_p.chart.unit)
                    qa = ChartQA(
                        qa_type="heatmap_cell_lookup",
                        prompt=(
                            f"In the '{hm_p.title}' heatmap panel of '{dashboard.title}', what is "
                            f"the {hm_p.chart.y_label}{unit_text} at row '{row_name}' and column "
                            f"'{col_name}'? Return only the numeric value."
                        ),
                        reference=base.reference,
                        kind="number",
                        verifier_id="numeric_answer.v1",
                        metadata={
                            **base.metadata,
                            "qa_type": "heatmap_cell_lookup",
                            "evidence_panels": list(ev_panels),
                        },
                        evidence_panels=ev_panels,
                    )

        elif q_type == "timeseries_event_value":
            ts_p = panels_by_id.get("timeseries_panel")
            if ts_p is not None and ts_p.chart is not None:
                base = make_event_value_qa(ts_p.chart, rng)
                if base is not None:
                    ev_panels = ("timeseries_panel",)
                    ev_label = str(base.metadata.get("event_label") or "")
                    unit_text = _unit_phrase(ts_p.chart.unit)
                    qa = ChartQA(
                        qa_type="timeseries_event_value",
                        prompt=(
                            f"In the '{ts_p.title}' panel of '{dashboard.title}', what is the "
                            f"{ts_p.chart.y_label}{unit_text} at the annotated event '{ev_label}'? "
                            "Return only the numeric value."
                        ),
                        reference=base.reference,
                        kind="number",
                        verifier_id="numeric_answer.v1",
                        metadata={
                            **base.metadata,
                            "qa_type": "timeseries_event_value",
                            "evidence_panels": list(ev_panels),
                        },
                        evidence_panels=ev_panels,
                    )

        elif q_type == "regional_growth_spread":
            if len(dashboard.table_rows) >= 2:
                rows_sorted = sorted(
                    dashboard.table_rows,
                    key=lambda r: float(r["Growth (%)"]),
                )
                lo_row = rows_sorted[0]
                hi_row = rows_sorted[-1]
                lo_reg = str(lo_row["Region"])
                hi_reg = str(hi_row["Region"])
                spread = round(float(hi_row["Growth (%)"]) - float(lo_row["Growth (%)"]), 2)
                if lo_reg != hi_reg:
                    ev_panels = ("table_panel",)
                    q = (
                        f"In the Regional Financial Breakdown table of '{dashboard.title}', "
                        f"what is the spread in 'Growth (%)' between '{hi_reg}' and '{lo_reg}' "
                        f"('{hi_reg}' minus '{lo_reg}')? Return only the numeric value."
                    )
                    qa = ChartQA(
                        qa_type="regional_growth_spread",
                        prompt=q,
                        reference=_clean_number(spread),
                        kind="number",
                        verifier_id="numeric_answer.v1",
                        metadata={
                            "qa_type": "regional_growth_spread",
                            "evidence_panels": list(ev_panels),
                            "high_region": hi_reg,
                            "low_region": lo_reg,
                            "unit": "%",
                            "abs_tol": 0.05,
                            "rel_tol": 0.01,
                        },
                        evidence_panels=ev_panels,
                    )

        elif q_type == "table_extraction":
            if dashboard.table_cells:
                subset_rows = [r["Region"] for r in dashboard.table_rows[:3]]
                target_cols = ("Revenue ($M)", "Growth (%)")
                ref_cells = [
                    {"row": c["row"], "col": c["col"], "value": c["value"], "type": "decimal"}
                    for c in dashboard.table_cells
                    if c["row"] in subset_rows and c["col"] in target_cols
                ]
                ev_panels = ("table_panel",)
                q = (
                    f"From the Regional Financial Breakdown table in '{dashboard.title}', extract "
                    f"the cells for rows {subset_rows} and columns {list(target_cols)} as a JSON "
                    'array of {"row", "col", "value"} objects.'
                )
                qa = ChartQA(
                    qa_type="table_extraction",
                    prompt=q,
                    reference=ref_cells,
                    kind="table",
                    verifier_id="table_qa.v1",
                    metadata={
                        "qa_type": "table_extraction",
                        "evidence_panels": list(ev_panels),
                        "abs_tol": 0.05,
                        "rel_tol": 0.01,
                    },
                    evidence_panels=ev_panels,
                )

        if qa is not None:
            out.append(qa)

    return out


__all__ = [
    "ALL_DASHBOARD_QA_TYPES",
    "ALL_QA_TYPES",
    "ChartQA",
    "QAType",
    "generate_chart_qa",
    "generate_dashboard_qa",
    "make_arithmetic_qa",
    "make_count_qa",
    "make_dual_axis_peak_bar_qa",
    "make_dual_axis_readoff_qa",
    "make_event_value_qa",
    "make_extremum_qa",
    "make_heatmap_cell_qa",
    "make_legend_mapping_qa",
    "make_outlier_identification_qa",
    "make_trend_qa",
    "make_value_readoff_qa",
    "make_waterfall_bridge_qa",
]
