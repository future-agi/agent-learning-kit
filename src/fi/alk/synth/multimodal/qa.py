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

from .charts import PALETTES, ChartSpec, detect_colliding_value_labels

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
)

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
    """One exact ground-truth question/reference pair derived from a :class:`ChartSpec`."""

    qa_type: QAType
    prompt: str
    reference: Any
    kind: Literal["choice", "number"]
    verifier_id: Literal["mcq_vqa.v1", "numeric_answer.v1"]
    metadata: dict[str, Any] = field(default_factory=dict)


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
    # Scatter points without point labels cannot be referenced unambiguously by point ID.
    if chart.chart_type == "scatter" and not chart.data_labels_shown:
        return None

    colliding = _colliding_points(chart)

    if chart.chart_type == "scatter":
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
        point_labelled = chart.data_labels_shown and ((s_idx, c_idx) not in colliding)

    ser = chart.series[s_idx]
    cat = chart.categories[c_idx]
    val = ser.values[c_idx]

    span = _value_span(chart)
    if point_labelled:
        rel_tol = 0.01
        abs_tol = 1e-6
    else:
        rel_tol = 0.05
        abs_tol = max(1.0, round(0.02 * span, 4))

    unit_text = _unit_phrase(chart.unit)
    if len(chart.series) == 1:
        question = (
            f"From the chart '{chart.title}', what is the {chart.y_label}{unit_text} "
            f"for {cat}? Return only the numeric value."
        )
    else:
        question = (
            f"From the chart '{chart.title}', what is the {chart.y_label}{unit_text} "
            f"for series '{ser.name}' in {cat}? Return only the numeric value."
        )

    meta: dict[str, Any] = {
        "qa_type": "value_readoff",
        "abs_tol": abs_tol,
        "rel_tol": rel_tol,
        "data_labels_shown": point_labelled,
    }
    if chart.data_labels_shown and not point_labelled:
        meta["label_collided"] = True
    if chart.unit:
        meta["unit"] = chart.unit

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
) -> ChartQA | None:
    """Ask which category/series has the strictly highest or lowest value with clear margin."""
    if not chart.series or len(chart.categories) < 4:
        return None

    is_max = mode == "argmax"
    superlative = "highest" if is_max else "lowest"
    colliding = _colliding_points(chart)
    span = _value_span(chart)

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
        if not _has_clear_extremum_margin(
            totals,
            is_max=is_max,
            chart_type="stacked_bar",
            labels_readable=chart.data_labels_shown,
            value_span=totals_span,
        ):
            return None
        target_val = max(totals) if is_max else min(totals)
        winners = [cat for cat, v in pairs if abs(v - target_val) < 1e-9]
        if len(winners) != 1:
            return None
        winner = winners[0]
        distractors = [cat for cat, _ in pairs if cat != winner]
        rng.shuffle(distractors)
        q = (
            f"In the stacked bar chart '{chart.title}', which {chart.x_label.lower()} has the "
            f"{superlative} combined total {chart.y_label}?"
        )
        return _build_mcq(q, correct_text=winner, distractors=distractors, rng=rng, qa_type=mode)

    series_order = list(range(len(chart.series)))
    rng.shuffle(series_order)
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
        if chart.chart_type == "scatter" and (s_idx, best_idx) in colliding:
            continue
        labels_readable = (
            chart.data_labels_shown
            and ((s_idx, best_idx) not in colliding)
            and ((s_idx, second_idx) not in colliding)
        )
        if not _has_clear_extremum_margin(
            ser.values,
            is_max=is_max,
            chart_type=chart.chart_type,
            labels_readable=labels_readable,
            value_span=span,
        ):
            continue
        winner = chart.categories[best_idx]
        distractors = [cat for i, cat in enumerate(chart.categories) if i != best_idx]
        rng.shuffle(distractors)

        if len(chart.series) == 1:
            q = (
                f"In '{chart.title}', which {chart.x_label.lower()} has the {superlative} "
                f"{chart.y_label}?"
            )
        else:
            q = (
                f"In '{chart.title}', which {chart.x_label.lower()} has the {superlative} "
                f"{chart.y_label} for series '{ser.name}'?"
            )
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
    if chart.chart_type == "pie" and not chart.data_labels_shown and op in ("difference", "sum"):
        return None
    if chart.chart_type == "scatter" and not chart.data_labels_shown:
        return None

    colliding = _colliding_points(chart)
    s_idx = rng.randrange(len(chart.series))
    ser = chart.series[s_idx]
    span = _value_span(chart)
    unit_text = _unit_phrase(chart.unit)
    ser_clause = f" for series '{ser.name}'" if len(chart.series) > 1 else ""

    if op == "sum":
        if chart.chart_type in ("stacked_bar", "grouped_bar", "data_table") and len(chart.series) > 1:
            c_idx = rng.randrange(len(chart.categories))
            cat = chart.categories[c_idx]
            total = sum(s.values[c_idx] for s in chart.series)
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
                ser_clause = f" for series '{ser.name}'" if len(chart.series) > 1 else ""
            total = sum(ser.values)
            question = (
                f"In '{chart.title}', what is the total sum of {chart.y_label}{unit_text}"
                f"{ser_clause} across all categories? Return only the numeric value."
            )
            n_terms = len(ser.values)
            all_labelled = chart.data_labels_shown and all(
                (s_idx, ci) not in colliding for ci in range(len(ser.values))
            )
        rel_tol = 0.01 if all_labelled else 0.05
        abs_tol = 1e-4 if all_labelled else max(1.5, round(0.02 * span * n_terms, 4))
        meta: dict[str, Any] = {
            "qa_type": "sum",
            "abs_tol": abs_tol,
            "rel_tol": rel_tol,
            "data_labels_shown": all_labelled,
        }
        if chart.unit:
            meta["unit"] = chart.unit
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
    ser_clause = f" for series '{ser.name}'" if len(chart.series) > 1 else ""
    hi_cat, hi_val = chart.categories[hi_i], ser.values[hi_i]
    lo_cat, lo_val = chart.categories[lo_j], ser.values[lo_j]
    pair_labelled = (
        chart.data_labels_shown
        and ((s_idx, hi_i) not in colliding)
        and ((s_idx, lo_j) not in colliding)
    )

    if op == "difference":
        diff = hi_val - lo_val
        question = (
            f"In '{chart.title}', how much higher is {chart.y_label}{unit_text}{ser_clause} "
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
        if chart.unit:
            meta["unit"] = chart.unit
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
        f"In '{chart.title}', what is the ratio of {chart.y_label}{ser_clause} for {hi_cat} "
        f"divided by {lo_cat}? Return only the decimal number."
    )
    rel_tol = 0.02 if pair_labelled else 0.08
    abs_tol = 0.01 if pair_labelled else 0.05
    return ChartQA(
        qa_type="ratio",
        prompt=question,
        reference=_clean_number(ratio),
        kind="number",
        verifier_id="numeric_answer.v1",
        metadata={
            "qa_type": "ratio",
            "abs_tol": abs_tol,
            "rel_tol": rel_tol,
            "data_labels_shown": pair_labelled,
        },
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
    if chart.chart_type == "pie" and not chart.data_labels_shown:
        return None

    s_idx = rng.randrange(len(chart.series))
    ser = chart.series[s_idx]
    vals = sorted(ser.values)
    if len(vals) < 3:
        return None

    colliding = _colliding_points(chart)
    series_labelled = chart.data_labels_shown and all(
        (s_idx, ci) not in colliding for ci in range(len(ser.values))
    )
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
    unit_suffix = f" {chart.unit}" if chart.unit else ""
    item_noun = "points" if chart.chart_type == "scatter" else "categories"
    ser_clause = f" in series '{ser.name}'" if len(chart.series) > 1 else ""
    question = (
        f"In '{chart.title}', how many {item_noun}{ser_clause} have a {chart.y_label} "
        f"strictly greater than {_format_num(threshold)}{unit_suffix}? Return only an integer."
    )
    return ChartQA(
        qa_type="count",
        prompt=question,
        reference=int(count),
        kind="number",
        verifier_id="numeric_answer.v1",
        metadata={
            "qa_type": "count",
            "threshold": threshold,
            "epsilon": round(eps, 4),
            "abs_tol": 0.0,
            "rel_tol": 0.0,
        },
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


def _generate_one_qa(chart: ChartSpec, qa_type: QAType, rng: random.Random) -> ChartQA | None:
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
    return None


def generate_chart_qa(
    chart: ChartSpec,
    *,
    seed: int,
    qa_types: Sequence[str] | None = None,
    max_questions: int = 2,
) -> list[ChartQA]:
    """Deterministically generate up to ``max_questions`` exact Q&A pairs for ``chart``.

    When ``qa_types`` is omitted, alternates numeric and MCQ families so each chart
    produces balanced coverage across ``numeric_answer.v1`` and ``mcq_vqa.v1``.
    """
    rng = random.Random(int(seed))
    target = max(1, int(max_questions))

    if qa_types is not None:
        ordered: list[QAType] = [t for t in qa_types if t in ALL_QA_TYPES]  # type: ignore[misc]
    else:
        numeric_pool: list[QAType] = ["value_readoff", "difference", "sum", "ratio", "count"]
        mcq_pool: list[QAType] = ["argmax", "argmin", "trend", "legend_mapping"]
        rng.shuffle(numeric_pool)
        rng.shuffle(mcq_pool)
        # Interleave numeric and MCQ candidates deterministically.
        ordered = []
        start_with_mcq = bool(rng.randint(0, 1))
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


__all__ = [
    "ALL_QA_TYPES",
    "ChartQA",
    "QAType",
    "generate_chart_qa",
    "make_arithmetic_qa",
    "make_count_qa",
    "make_extremum_qa",
    "make_legend_mapping_qa",
    "make_trend_qa",
    "make_value_readoff_qa",
]
