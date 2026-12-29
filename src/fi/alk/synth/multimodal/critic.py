"""Automated VQA realism, visibility, and ground-truth integrity critic.

Implements pure validation checks ``critique_vqa(artifact_gt, ...) -> list[str]``
suitable for the rejection-sampling loop in ``fi.alk.synth.quality``.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from typing import Any

from ..quality import QualityGateResult

_NUM_RE = re.compile(r"^[+-]?(?:\d+(?:,\d{3})*(?:\.\d+)?|\.\d+)$")


def _parse_option_number(text: Any) -> float | None:
    if isinstance(text, bool) or text is None:
        return None
    if isinstance(text, (int, float)):
        v = float(text)
        return v if math.isfinite(v) else None
    s = str(text).strip()
    if not s:
        return None
    # Strip common currency/percent adornments for numeric distractor range checks.
    cleaned = s.lstrip("$€£₹").rstrip("%").strip()
    if cleaned.endswith(("M", "K", "B")) and len(cleaned) > 1:
        cleaned = cleaned[:-1].strip()
    if not _NUM_RE.fullmatch(cleaned):
        return None
    try:
        v = float(cleaned.replace(",", ""))
    except ValueError:
        return None
    return v if math.isfinite(v) else None


def _coerce_box(raw: Any) -> tuple[float, float, float, float] | None:
    if isinstance(raw, Mapping):
        if all(k in raw for k in ("x1", "y1", "x2", "y2")):
            return (float(raw["x1"]), float(raw["y1"]), float(raw["x2"]), float(raw["y2"]))
        if all(k in raw for k in ("x", "y", "width", "height")):
            x, y = float(raw["x"]), float(raw["y"])
            return (x, y, x + float(raw["width"]), y + float(raw["height"]))
        return None
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)) and len(raw) == 4:
        return (float(raw[0]), float(raw[1]), float(raw[2]), float(raw[3]))
    return None


def _boxes_overlap(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
    *,
    pad: float = 0.0,
) -> bool:
    return not (
        a[2] + pad <= b[0]
        or b[2] + pad <= a[0]
        or a[3] + pad <= b[1]
        or b[3] + pad <= a[1]
    )


def _box_inside(
    inner: tuple[float, float, float, float],
    outer: tuple[float, float, float, float],
    *,
    tol: float = 4.0,
) -> bool:
    return (
        inner[0] >= outer[0] - tol
        and inner[1] >= outer[1] - tol
        and inner[2] <= outer[2] + tol
        and inner[3] <= outer[3] + tol
    )


def critique_vqa(
    artifact_gt: Mapping[str, Any],
    *,
    prompt: str | None = None,
    min_panels: int = 4,
    min_text_px: float = 10.0,
) -> list[str]:
    """Validate a VQA artifact's ground truth and return a list of failure reasons (empty = pass).

    Checks:
    1. Dashboard panel count >= ``min_panels`` (default 4).
    2. Every ``evidence_panels`` panel & its marks are visible and unoccluded.
    3. Rendered value label boxes do not collide pairwise.
    4. MCQ distractors are distinct from the answer and (for numeric options) within 0.5x–2.0x.
    5. Minimum visible text height >= ``min_text_px`` (default 10px).
    6. Grounding targets have unique ``data-gt-id`` values and center hits via ``elementFromPoint``.
    7. Footnote restatement math matches ``raw_value +/- adjustment_amount``.
    8. Every required task in ``tasks`` has its prompt explicitly present in ``prompt``
       (zero hidden unprompted graded tasks), multi-task prompts specify the ``answers`` JSON
       contract with all ``task_id`` keys, and non-fields scenarios never get a fields-JSON
       key contract appended.
    """
    issues: list[str] = []

    # 1. Dashboard panel count check
    is_dashboard = artifact_gt.get("domain") == "dashboard" or "panels" in artifact_gt
    panels_raw = artifact_gt.get("panels")
    aux_panels_raw = artifact_gt.get("auxiliary_panels") or []
    panel_map: dict[str, Mapping[str, Any]] = {}

    if is_dashboard:
        if not isinstance(panels_raw, Sequence) or isinstance(panels_raw, (str, bytes)):
            issues.append("dashboard_missing_panels")
        else:
            if len(panels_raw) < int(min_panels):
                issues.append(f"dashboard_panel_count_lt_{min_panels}:{len(panels_raw)}")
            for p in panels_raw:
                if isinstance(p, Mapping) and p.get("panel_id"):
                    panel_map[str(p["panel_id"])] = p
        if isinstance(aux_panels_raw, Sequence):
            for ap in aux_panels_raw:
                if isinstance(ap, Mapping) and ap.get("panel_id"):
                    panel_map[str(ap["panel_id"])] = ap

    # 2. Evidence panels & mark visibility/occlusion check
    evidence_ids: list[str] = []
    top_ev = artifact_gt.get("evidence_panels")
    if isinstance(top_ev, Sequence) and not isinstance(top_ev, (str, bytes)):
        evidence_ids.extend(str(pid) for pid in top_ev)

    all_tasks: list[Mapping[str, Any]] = []
    for key in ("tasks", "qa_pairs"):
        seq = artifact_gt.get(key)
        if isinstance(seq, Sequence) and not isinstance(seq, (str, bytes)):
            for item in seq:
                if isinstance(item, Mapping):
                    all_tasks.append(item)
                    ev = item.get("evidence_panels")
                    if not ev and isinstance(item.get("metadata"), Mapping):
                        ev = item["metadata"].get("evidence_panels")
                    if isinstance(ev, Sequence) and not isinstance(ev, (str, bytes)):
                        evidence_ids.extend(str(pid) for pid in ev)

    marks_raw = artifact_gt.get("marks")
    marks_by_panel: dict[str, list[Mapping[str, Any]]] = {}
    if isinstance(marks_raw, Sequence) and not isinstance(marks_raw, (str, bytes)):
        for m in marks_raw:
            if isinstance(m, Mapping):
                pid = str(m.get("panel_id") or "")
                marks_by_panel.setdefault(pid, []).append(m)

    checked_ev: set[str] = set()
    for pid in evidence_ids:
        if not pid or pid in checked_ev:
            continue
        checked_ev.add(pid)
        if panel_map:
            panel = panel_map.get(pid)
            if panel is None:
                issues.append(f"missing_evidence_panel:{pid}")
                continue
            if not panel.get("visible", True):
                issues.append(f"hidden_evidence_panel:{pid}")
            if panel.get("occluded", False):
                issues.append(f"occluded_evidence_panel:{pid}")
            p_box = _coerce_box(panel.get("bbox"))
            for m in marks_by_panel.get(pid, ()):
                if not m.get("visible", True) or m.get("occluded", False):
                    issues.append(f"occluded_evidence_mark:{pid}:{m.get('mark_id', '?')}")
                m_box = _coerce_box(m.get("bbox"))
                if p_box is not None and m_box is not None and not _box_inside(m_box, p_box, tol=6.0):
                    issues.append(f"evidence_mark_outside_panel:{pid}:{m.get('mark_id', '?')}")

    # 3. Label box pairwise collision check (scoped per panel_id when present)
    label_boxes_raw = artifact_gt.get("label_boxes")
    if isinstance(label_boxes_raw, Sequence) and not isinstance(label_boxes_raw, (str, bytes)):
        grouped_labels: dict[str, list[tuple[int, tuple[float, float, float, float]]]] = {}
        for idx, item in enumerate(label_boxes_raw):
            if isinstance(item, Mapping):
                box = _coerce_box(item.get("bbox") or item)
                pid = str(item.get("panel_id") or "")
            else:
                box = _coerce_box(item)
                pid = ""
            if box is not None:
                grouped_labels.setdefault(pid, []).append((idx, box))
        for pid, items in grouped_labels.items():
            for i in range(len(items)):
                idx_i, box_i = items[i]
                for j in range(i + 1, len(items)):
                    idx_j, box_j = items[j]
                    if _boxes_overlap(box_i, box_j, pad=0.0):
                        prefix = f"{pid}:" if pid else ""
                        issues.append(f"label_collision:{prefix}{idx_i}_{idx_j}")

    # 4. MCQ distractor plausibility (0.5x–2.0x for numeric options) and uniqueness
    for t_idx, task in enumerate(all_tasks):
        meta = task.get("metadata") if isinstance(task.get("metadata"), Mapping) else {}
        options = task.get("options") or meta.get("options")
        ref = task.get("reference") if task.get("reference") is not None else task.get("expected")
        is_mcq = task.get("verifier_id") == "mcq_vqa.v1" or task.get("kind") == "choice"
        if not is_mcq or not isinstance(options, Mapping):
            continue
        opt_items = [(str(k), str(v).strip()) for k, v in options.items()]
        seen_norm: set[str] = set()
        for letter, opt_text in opt_items:
            if not opt_text:
                issues.append(f"mcq_empty_option:{t_idx}:{letter}")
                continue
            key = opt_text.casefold()
            if key in seen_norm:
                issues.append(f"mcq_duplicate_option:{t_idx}:{letter}")
            seen_norm.add(key)

        ref_key = str(ref).strip() if ref is not None else ""
        if ref_key in options:
            ans_text = str(options[ref_key]).strip()
            ans_num = _parse_option_number(ans_text)
            if ans_num is not None and abs(ans_num) > 1e-9:
                lo_bound = 0.5 * abs(ans_num)
                hi_bound = 2.0 * abs(ans_num)
                for letter, opt_text in opt_items:
                    if letter == ref_key:
                        continue
                    dist_num = _parse_option_number(opt_text)
                    if dist_num is None:
                        continue
                    if abs(dist_num - ans_num) <= 1e-9:
                        issues.append(f"mcq_distractor_equals_answer:{t_idx}:{letter}")
                    elif not (lo_bound <= abs(dist_num) <= hi_bound):
                        issues.append(f"mcq_distractor_out_of_range:{t_idx}:{letter}")

    # 5. Minimum text height >= min_text_px
    raw_min_px = artifact_gt.get("min_text_px")
    if isinstance(raw_min_px, (int, float)) and not isinstance(raw_min_px, bool):
        if float(raw_min_px) < float(min_text_px):
            issues.append(f"min_text_height_below_{min_text_px:g}px:{float(raw_min_px):.1f}")
    raw_elements = artifact_gt.get("elements")
    if isinstance(raw_elements, Sequence) and not isinstance(raw_elements, (str, bytes)):
        for el in raw_elements:
            if not isinstance(el, Mapping) or not el.get("visible", True):
                continue
            fs = el.get("fontSizePx")
            if isinstance(fs, (int, float)) and not isinstance(fs, bool) and float(fs) > 0:
                if float(fs) < float(min_text_px):
                    eid = el.get("gt_id") or el.get("key") or "unknown"
                    issues.append(f"text_too_small:{eid}:{float(fs):.1f}px")

    # 6. Grounding target uniqueness & elementFromPoint center hit
    interactive = artifact_gt.get("interactive_elements")
    if isinstance(interactive, Sequence) and not isinstance(interactive, (str, bytes)):
        seen_gt_ids: set[str] = set()
        for idx, el in enumerate(interactive):
            if not isinstance(el, Mapping):
                continue
            gt_id = str(el.get("gt_id") or "").strip()
            if not gt_id:
                issues.append(f"interactive_missing_gt_id:{idx}")
                continue
            if gt_id in seen_gt_ids:
                issues.append(f"duplicate_gt_id:{gt_id}")
            seen_gt_ids.add(gt_id)

    grounding_targets = artifact_gt.get("grounding_targets")
    if isinstance(grounding_targets, Sequence) and not isinstance(grounding_targets, (str, bytes)):
        seen_target_ids: set[str] = set()
        for idx, tgt in enumerate(grounding_targets):
            if not isinstance(tgt, Mapping):
                continue
            gt_id = str(tgt.get("gt_id") or "").strip()
            if not gt_id:
                issues.append(f"grounding_target_missing_gt_id:{idx}")
            elif gt_id in seen_target_ids:
                issues.append(f"duplicate_grounding_gt_id:{gt_id}")
            else:
                seen_target_ids.add(gt_id)
            if tgt.get("occluded", False):
                issues.append(f"occluded_grounding_target:{gt_id or idx}")
            if not tgt.get("center_hit", True):
                issues.append(f"grounding_target_center_miss:{gt_id or idx}")
            if not tgt.get("clickable", True):
                issues.append(f"unclickable_grounding_target:{gt_id or idx}")

    # 7. Footnote consistency check
    footnotes = artifact_gt.get("footnotes")
    if isinstance(footnotes, Sequence) and not isinstance(footnotes, (str, bytes)):
        for f_idx, fn in enumerate(footnotes):
            if not isinstance(fn, Mapping):
                continue
            raw_v = fn.get("raw_value")
            adj = fn.get("adjustment_amount")
            restated = fn.get("restated_value")
            op = str(fn.get("adjustment_op") or "")
            if all(isinstance(x, (int, float)) for x in (raw_v, adj, restated)):
                expected = (
                    float(raw_v) + float(adj)
                    if op == "add"
                    else (float(raw_v) - float(adj) if op == "subtract" else float(restated))
                )
                if abs(expected - float(restated)) > 1e-3:
                    issues.append(f"footnote_math_mismatch:{f_idx}")

    # 8. Prompt task-coverage check: reject any hidden unprompted required tasks
    eff_prompt = prompt if prompt is not None else artifact_gt.get("prompt")
    if isinstance(eff_prompt, str):
        tasks_seq = artifact_gt.get("tasks")
        if isinstance(tasks_seq, Sequence) and not isinstance(tasks_seq, (str, bytes)):
            required_tasks = [
                (idx, t)
                for idx, t in enumerate(tasks_seq)
                if isinstance(t, Mapping) and bool(t.get("required", True))
            ]
            for idx, t in required_tasks:
                t_prompt = str(t.get("prompt") or "").strip()
                tid = str(t.get("task_id") or f"task_{idx}")
                if not t_prompt:
                    issues.append(f"required_task_missing_prompt:{tid}")
                elif t_prompt not in eff_prompt:
                    issues.append(f"unprompted_required_task:{tid}")
            if len(required_tasks) > 1:
                if '"answers"' not in eff_prompt and "'answers'" not in eff_prompt:
                    issues.append("multitask_prompt_missing_answers_contract")
                for idx, t in required_tasks:
                    tid = str(t.get("task_id") or f"task_{idx}")
                    if tid not in eff_prompt:
                        issues.append(f"multitask_prompt_missing_task_id:{tid}")
            if required_tasks:
                has_fields_task = any(
                    str(t.get("verifier_id") or "") == "document_fields.v1"
                    or str(t.get("task_kind") or "") == "fields"
                    for _idx, t in required_tasks
                )
                if (
                    not has_fields_task
                    and "Return a single JSON object with exact keys:" in eff_prompt
                ):
                    issues.append("non_fields_task_has_fields_contract")

    return issues


def check_vqa_quality(
    artifact_gt: Mapping[str, Any],
    *,
    prompt: str | None = None,
    min_panels: int = 4,
    min_text_px: float = 10.0,
) -> QualityGateResult:
    """Wrap :func:`critique_vqa` into a :class:`QualityGateResult` for rejection loops."""
    issues = critique_vqa(
        artifact_gt,
        prompt=prompt,
        min_panels=min_panels,
        min_text_px=min_text_px,
    )
    if issues:
        return QualityGateResult.reject(issues[0], issue_count=len(issues), issues=issues)
    return QualityGateResult.ok(issue_count=0)


__all__ = [
    "check_vqa_quality",
    "critique_vqa",
]
