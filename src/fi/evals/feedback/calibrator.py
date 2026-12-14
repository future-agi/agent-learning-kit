"""Statistical threshold calibration and run-grader alignment against human labels.

Optimizes pass/fail thresholds by computing confusion matrices, agreement rate,
Cohen's kappa, failure catch rate, and constant-answer baseline accuracy against
developer-provided labels. Supports loading JSON, JSONL, and CSV label files,
applying human verdict overrides to saved simulation/suite run artifacts, and
re-scoring labelled calls with a revised grader.
"""

from __future__ import annotations

import csv
import importlib
import json
import logging
import math
from pathlib import Path
from typing import (
    Any,
    Callable,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    Union,
)

from .store import FeedbackStore
from .types import CalibrationProfile, FeedbackEntry

logger = logging.getLogger(__name__)

_TRUTHY_VERDICTS = {"yes", "y", "pass", "passed", "true", "1", "correct", "ok"}
_FALSY_VERDICTS = {"no", "n", "fail", "failed", "false", "0", "incorrect"}
_NA_VERDICTS = {"n/a", "na", "skip", "skipped", "none", "null", ""}


def normalize_human_verdict(value: Any) -> Optional[bool]:
    """Normalize a human verdict value (Yes/No/N/A, bool, or numeric) to True/False/None."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        if math.isnan(value):
            return None
        return value >= 0.5
    text = str(value).strip().lower()
    if text in _NA_VERDICTS:
        return None
    if text in _TRUTHY_VERDICTS:
        return True
    if text in _FALSY_VERDICTS:
        return False
    try:
        numeric = float(text)
    except ValueError as exc:
        raise ValueError(
            f"Unrecognized human verdict {value!r}; expected yes/no/n/a, pass/fail, boolean, or numeric score."
        ) from exc
    return numeric >= 0.5


def compute_cohens_kappa(tp: int, fp: int, tn: int, fn: int) -> float:
    """Compute binary Cohen's kappa from confusion matrix counts."""
    total = tp + fp + tn + fn
    if total == 0:
        return 0.0
    p_o = (tp + tn) / total
    p_pred_pos = (tp + fp) / total
    p_pred_neg = (tn + fn) / total
    p_actual_pos = (tp + fn) / total
    p_actual_neg = (tn + fp) / total
    p_e = (p_pred_pos * p_actual_pos) + (p_pred_neg * p_actual_neg)
    denom = 1.0 - p_e
    if abs(denom) < 1e-12:
        return 1.0 if abs(p_o - 1.0) < 1e-12 else 0.0
    return (p_o - p_e) / denom


def compute_confusion_metrics(tp: int, fp: int, tn: int, fn: int) -> Dict[str, float]:
    """Compute agreement rate, Cohen's kappa, catch rate, precision, recall, F1, and constant baseline."""
    total = tp + fp + tn + fn
    if total == 0:
        return {
            "accuracy": 0.0,
            "cohens_kappa": 0.0,
            "catch_rate": 0.0,
            "precision": 0.0,
            "recall": 0.0,
            "f1_score": 0.0,
            "constant_baseline_accuracy": 0.0,
        }
    accuracy = (tp + tn) / total
    precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
    recall = tp / (tp + fn) if (tp + fn) > 0 else 0.0
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0
    # Failure catch rate (specificity): share of human-flagged failures caught by the grader.
    catch_rate = tn / (tn + fp) if (tn + fp) > 0 else 0.0
    actual_pos = tp + fn
    actual_neg = tn + fp
    constant_baseline = max(actual_pos, actual_neg) / total
    kappa = compute_cohens_kappa(tp, fp, tn, fn)
    return {
        "accuracy": round(accuracy, 4),
        "cohens_kappa": round(kappa, 4),
        "catch_rate": round(catch_rate, 4),
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "f1_score": round(f1, 4),
        "constant_baseline_accuracy": round(constant_baseline, 4),
    }


def _optional_float(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def load_human_labels_file(path: Union[str, Path]) -> List[Dict[str, Any]]:
    """Load human verdict override rows from a JSON, JSONL, or CSV file.

    Accepted columns/fields per row:
    - call_id / case_id / scenario_id / id
    - grader / metric / eval_name (default: "default")
    - human_verdict / verdict / label / override / correct_passed (Yes/No/N/A, bool, or score)
    - correct_score (optional numeric)
    - original_passed / grader_passed / predicted_passed (optional when calibrating without a run artifact)
    - original_score / grader_score / score (optional numeric)
    - note / reason (optional reviewer comment)
    """
    src = Path(path).expanduser().resolve()
    if not src.exists():
        raise FileNotFoundError(f"Human labels file not found: {src}")

    suffix = src.suffix.lower()
    raw_rows: List[Mapping[str, Any]] = []
    text = src.read_text(encoding="utf-8")

    if suffix == ".csv":
        reader = csv.DictReader(text.splitlines())
        raw_rows = [dict(row) for row in reader]
    elif suffix == ".jsonl":
        for lineno, line in enumerate(text.splitlines(), 1):
            stripped = line.strip()
            if not stripped:
                continue
            item = json.loads(stripped)
            if not isinstance(item, Mapping):
                raise ValueError(f"Line {lineno} in {src} must be a JSON object.")
            raw_rows.append(item)
    else:
        parsed = json.loads(text)
        if isinstance(parsed, list):
            raw_rows = parsed
        elif isinstance(parsed, Mapping):
            for key in ("labels", "overrides", "rows", "items"):
                if isinstance(parsed.get(key), list):
                    raw_rows = parsed[key]
                    break
            else:
                raise ValueError(
                    f"JSON labels file {src} must contain a list or an object with a 'labels' list."
                )
        else:
            raise ValueError(f"Unsupported labels payload in {src}.")

    normalized: List[Dict[str, Any]] = []
    for idx, row in enumerate(raw_rows):
        if not isinstance(row, Mapping):
            raise ValueError(f"Label row {idx} in {src} must be a mapping.")
        call_id = str(
            row.get("call_id")
            or row.get("case_id")
            or row.get("scenario_id")
            or row.get("id")
            or f"row-{idx}"
        )
        grader = str(
            row.get("grader")
            or row.get("metric")
            or row.get("eval_name")
            or row.get("evaluator")
            or "default"
        )
        verdict_raw = None
        for key in ("human_verdict", "verdict", "override", "label", "correct_passed", "correct_score"):
            if key in row and row[key] is not None and str(row[key]).strip() != "":
                verdict_raw = row[key]
                break
        human_passed = normalize_human_verdict(verdict_raw)
        correct_score = _optional_float(row.get("correct_score"))
        original_score = _optional_float(
            row.get("original_score")
            if row.get("original_score") is not None
            else (row.get("grader_score") if row.get("grader_score") is not None else row.get("score"))
        )
        orig_passed_raw = None
        for key in ("original_passed", "grader_passed", "predicted_passed", "passed"):
            if key in row and row[key] is not None and str(row[key]).strip() != "":
                orig_passed_raw = row[key]
                break
        original_passed = (
            normalize_human_verdict(orig_passed_raw)
            if orig_passed_raw is not None
            else (original_score >= 0.5 if original_score is not None else None)
        )
        normalized.append(
            {
                "call_id": call_id,
                "grader": grader,
                "human_verdict": "n/a" if human_passed is None else ("yes" if human_passed else "no"),
                "human_passed": human_passed,
                "correct_score": correct_score,
                "original_score": original_score,
                "original_passed": original_passed,
                "note": str(row.get("note") or row.get("reason") or ""),
                "inputs": dict(row.get("inputs") or {}) if isinstance(row.get("inputs"), Mapping) else {},
                "output": row.get("output"),
            }
        )
    return normalized


def _extract_run_grader_records(run_payload: Mapping[str, Any]) -> Dict[Tuple[str, str], Dict[str, Any]]:
    """Extract (call_id, grader_name) -> record from a simulation, eval, or suite run payload."""
    records: Dict[Tuple[str, str], Dict[str, Any]] = {}

    def _register(call_id: str, grader: str, score: Optional[float], passed: Optional[bool], call_obj: Mapping[str, Any]) -> None:
        resolved_passed = passed if passed is not None else (score >= 0.5 if score is not None else None)
        records[(call_id, grader)] = {
            "call_id": call_id,
            "grader": grader,
            "original_score": score,
            "original_passed": resolved_passed,
            "call": dict(call_obj),
        }

    def _walk_items(items: Iterable[Any], prefix: str = "") -> None:
        for idx, item in enumerate(items):
            if not isinstance(item, Mapping):
                continue
            call_id = str(
                item.get("call_id")
                or item.get("case_id")
                or item.get("scenario_id")
                or item.get("id")
                or f"{prefix}call-{idx}"
            )
            # Case A: nested per-grader dict/list under graders / metrics / scores / evaluations
            found_nested = False
            for container_key in ("graders", "metrics", "scores", "evaluations", "checks"):
                container = item.get(container_key)
                if isinstance(container, Mapping):
                    found_nested = True
                    for gname, gval in container.items():
                        if isinstance(gval, Mapping):
                            gscore = _optional_float(gval.get("score"))
                            gpassed = (
                                normalize_human_verdict(gval.get("passed"))
                                if gval.get("passed") is not None
                                else (
                                    normalize_human_verdict(gval.get("verdict"))
                                    if gval.get("verdict") is not None
                                    else None
                                )
                            )
                        elif isinstance(gval, bool):
                            gscore = 1.0 if gval else 0.0
                            gpassed = gval
                        else:
                            gscore = _optional_float(gval)
                            gpassed = None
                        _register(call_id, str(gname), gscore, gpassed, item)
                elif isinstance(container, list):
                    found_nested = True
                    for gidx, gentry in enumerate(container):
                        if not isinstance(gentry, Mapping):
                            continue
                        gname = str(
                            gentry.get("grader")
                            or gentry.get("metric")
                            or gentry.get("name")
                            or gentry.get("key")
                            or f"grader-{gidx}"
                        )
                        gscore = _optional_float(gentry.get("score"))
                        gpassed = (
                            normalize_human_verdict(gentry.get("passed"))
                            if gentry.get("passed") is not None
                            else (
                                normalize_human_verdict(gentry.get("verdict"))
                                if gentry.get("verdict") is not None
                                else None
                            )
                        )
                        _register(call_id, gname, gscore, gpassed, item)
            # Case B: flat record with grader/metric/score/passed
            if not found_nested:
                gname = str(item.get("grader") or item.get("metric") or item.get("eval_name") or "default")
                gscore = _optional_float(item.get("score") if item.get("score") is not None else item.get("original_score"))
                gpassed_raw = item.get("passed") if item.get("passed") is not None else item.get("verdict")
                gpassed = normalize_human_verdict(gpassed_raw) if gpassed_raw is not None else None
                if gscore is not None or gpassed is not None:
                    _register(call_id, gname, gscore, gpassed, item)

    for key in ("calls", "results", "cases", "scenarios", "items"):
        val = run_payload.get(key)
        if isinstance(val, list):
            _walk_items(val)

    jobs = run_payload.get("jobs")
    if isinstance(jobs, list):
        for jidx, job in enumerate(jobs):
            if not isinstance(job, Mapping):
                continue
            job_prefix = f"{job.get('id') or job.get('name') or f'job-{jidx}'}:"
            for key in ("calls", "results", "cases", "scenarios"):
                val = job.get(key)
                if isinstance(val, list):
                    _walk_items(val, prefix=job_prefix)
            payload = job.get("payload")
            if isinstance(payload, Mapping):
                for key in ("calls", "results", "cases", "scenarios"):
                    val = payload.get(key)
                    if isinstance(val, list):
                        _walk_items(val, prefix=job_prefix)

    return records


def _resolve_revised_grader(
    spec: Union[Callable[..., Any], Mapping[str, Any], str],
) -> Callable[[Mapping[str, Any]], Tuple[Optional[bool], Optional[float]]]:
    """Resolve a revised grader callable, threshold spec, or 'module:attr' import path."""
    if isinstance(spec, Mapping) and "threshold" in spec:
        threshold = float(spec["threshold"])

        def _threshold_grader(record: Mapping[str, Any]) -> Tuple[Optional[bool], Optional[float]]:
            score = _optional_float(record.get("original_score"))
            if score is None:
                return record.get("original_passed"), None
            return score >= threshold, score

        return _threshold_grader

    fn: Callable[..., Any]
    if isinstance(spec, str):
        if ":" not in spec:
            raise ValueError(f"Revised grader spec {spec!r} must use 'module:callable' format.")
        mod_name, attr_name = spec.split(":", 1)
        mod = importlib.import_module(mod_name)
        fn = getattr(mod, attr_name)
    elif callable(spec):
        fn = spec
    else:
        raise TypeError("revised_grader must be a callable, 'module:callable' string, or {'threshold': float}.")

    def _wrapped(record: Mapping[str, Any]) -> Tuple[Optional[bool], Optional[float]]:
        result = fn(record)
        if isinstance(result, Mapping):
            rscore = _optional_float(result.get("score"))
            rpassed = (
                normalize_human_verdict(result.get("passed"))
                if result.get("passed") is not None
                else (rscore >= 0.5 if rscore is not None else None)
            )
            return rpassed, rscore
        if isinstance(result, bool):
            return result, 1.0 if result else 0.0
        rscore = _optional_float(result)
        return (rscore >= 0.5 if rscore is not None else None), rscore

    return _wrapped


def calibrate_run_graders(
    run_payload: Optional[Mapping[str, Any]],
    labels: Sequence[Mapping[str, Any]],
    *,
    threshold_range: Tuple[float, float] = (0.3, 0.9),
    steps: int = 13,
    optimize_for: str = "accuracy",
    revised_grader: Optional[Union[Callable[..., Any], Mapping[str, Any], str]] = None,
    grader_filter: Optional[str] = None,
) -> Dict[str, Any]:
    """Align run grader verdicts against human overrides and optionally test a revised grader.

    Args:
        run_payload: Optional saved run/suite JSON dictionary containing call-level grader scores/verdicts.
        labels: Sequence of normalized human label overrides (from `load_human_labels_file` or inline dicts).
        threshold_range: Min/max threshold range when searching for an optimal threshold.
        steps: Number of evenly-spaced thresholds to evaluate.
        optimize_for: Metric to optimize ("accuracy", "f1", or "kappa").
        revised_grader: Optional callable, `module:attr` string, or `{"threshold": float}` to re-run
            on the exact same labelled calls and compare before/after agreement and Cohen's kappa.
        grader_filter: Optional grader name to restrict calibration to a single grader.

    Returns:
        Dictionary with `kind`, `overall`, `graders` (per-grader agreement, Cohen's kappa, catch rate,
        constant-answer baseline, confusion matrix, optimal threshold, optional `revised` comparison),
        and `overrides` (per-call applied overrides).
    """
    run_records = _extract_run_grader_records(run_payload) if run_payload else {}
    revised_fn = _resolve_revised_grader(revised_grader) if revised_grader is not None else None

    per_grader_rows: Dict[str, List[Dict[str, Any]]] = {}
    skipped_na_by_grader: Dict[str, int] = {}
    applied_overrides: List[Dict[str, Any]] = []

    for idx, raw in enumerate(labels):
        call_id = str(raw.get("call_id") or raw.get("case_id") or raw.get("scenario_id") or f"row-{idx}")
        grader = str(raw.get("grader") or raw.get("metric") or raw.get("eval_name") or "default")
        if grader_filter and grader != grader_filter:
            continue

        if "human_passed" in raw:
            human_passed = raw["human_passed"]
        else:
            verdict_raw = raw.get("human_verdict", raw.get("verdict", raw.get("override", raw.get("label"))))
            human_passed = normalize_human_verdict(verdict_raw)

        run_rec = run_records.get((call_id, grader)) or run_records.get((call_id, "default"))
        orig_score = _optional_float(raw.get("original_score"))
        if orig_score is None and run_rec is not None:
            orig_score = run_rec.get("original_score")

        orig_passed = raw.get("original_passed")
        if orig_passed is None and run_rec is not None:
            orig_passed = run_rec.get("original_passed")
        if orig_passed is None and orig_score is not None:
            orig_passed = orig_score >= 0.5

        override_entry = {
            "call_id": call_id,
            "grader": grader,
            "original_passed": orig_passed,
            "original_score": orig_score,
            "human_verdict": "n/a" if human_passed is None else ("yes" if human_passed else "no"),
            "human_passed": human_passed,
            "overridden": (orig_passed is not None and human_passed is not None and orig_passed != human_passed),
            "note": str(raw.get("note") or raw.get("reason") or ""),
        }
        applied_overrides.append(override_entry)

        if human_passed is None:
            skipped_na_by_grader[grader] = skipped_na_by_grader.get(grader, 0) + 1
            continue
        if orig_passed is None:
            continue

        call_context = dict(run_rec["call"]) if run_rec and isinstance(run_rec.get("call"), Mapping) else {}
        if raw.get("inputs") and "inputs" not in call_context:
            call_context["inputs"] = dict(raw["inputs"])
        if raw.get("output") is not None and "output" not in call_context:
            call_context["output"] = raw["output"]

        per_grader_rows.setdefault(grader, []).append(
            {
                "call_id": call_id,
                "grader": grader,
                "original_score": orig_score,
                "original_passed": bool(orig_passed),
                "human_passed": bool(human_passed),
                "correct_score": _optional_float(raw.get("correct_score")),
                "call": call_context,
            }
        )

    all_graders = sorted(set(per_grader_rows.keys()) | set(skipped_na_by_grader.keys()))
    graders_report: Dict[str, Any] = {}
    tot_tp = tot_fp = tot_tn = tot_fn = 0
    tot_skipped_na = sum(skipped_na_by_grader.values())

    for grader in all_graders:
        rows = per_grader_rows.get(grader, [])
        tp = sum(1 for r in rows if r["original_passed"] and r["human_passed"])
        fp = sum(1 for r in rows if r["original_passed"] and not r["human_passed"])
        tn = sum(1 for r in rows if not r["original_passed"] and not r["human_passed"])
        fn = sum(1 for r in rows if not r["original_passed"] and r["human_passed"])
        tot_tp += tp
        tot_fp += fp
        tot_tn += tn
        tot_fn += fn

        metrics = compute_confusion_metrics(tp, fp, tn, fn)
        entry: Dict[str, Any] = {
            "n": len(rows),
            "skipped_na": skipped_na_by_grader.get(grader, 0),
            "agreement_rate": metrics["accuracy"],
            "cohens_kappa": metrics["cohens_kappa"],
            "catch_rate": metrics["catch_rate"],
            "precision": metrics["precision"],
            "recall": metrics["recall"],
            "f1_score": metrics["f1_score"],
            "constant_baseline_accuracy": metrics["constant_baseline_accuracy"],
            "confusion_matrix": {"tp": tp, "fp": fp, "tn": tn, "fn": fn},
        }

        scored = [r for r in rows if r["original_score"] is not None]
        if scored:
            min_t, max_t = threshold_range
            best_obj = -2.0
            best_t = 0.5
            best_metrics = metrics
            best_cm = (tp, fp, tn, fn)
            for i in range(max(1, steps)):
                t = min_t + (max_t - min_t) * i / (steps - 1) if steps > 1 else (min_t + max_t) / 2
                stp = sum(1 for r in scored if r["original_score"] >= t and r["human_passed"])
                sfp = sum(1 for r in scored if r["original_score"] >= t and not r["human_passed"])
                stn = sum(1 for r in scored if r["original_score"] < t and not r["human_passed"])
                sfn = sum(1 for r in scored if r["original_score"] < t and r["human_passed"])
                sm = compute_confusion_metrics(stp, sfp, stn, sfn)
                obj = sm["f1_score"] if optimize_for == "f1" else (sm["cohens_kappa"] if optimize_for == "kappa" else sm["accuracy"])
                if obj > best_obj:
                    best_obj = obj
                    best_t = t
                    best_metrics = sm
                    best_cm = (stp, sfp, stn, sfn)
            entry["optimal_threshold"] = round(best_t, 3)
            entry["optimized_metrics"] = {
                **best_metrics,
                "confusion_matrix": {"tp": best_cm[0], "fp": best_cm[1], "tn": best_cm[2], "fn": best_cm[3]},
            }

        if revised_fn is not None and rows:
            rtp = rfp = rtn = rfn = 0
            evaluated = 0
            for r in rows:
                rpassed, _rscore = revised_fn(r)
                if rpassed is None:
                    continue
                evaluated += 1
                if rpassed and r["human_passed"]:
                    rtp += 1
                elif rpassed and not r["human_passed"]:
                    rfp += 1
                elif not rpassed and not r["human_passed"]:
                    rtn += 1
                else:
                    rfn += 1
            rm = compute_confusion_metrics(rtp, rfp, rtn, rfn)
            entry["revised"] = {
                "n": evaluated,
                "agreement_rate": rm["accuracy"],
                "cohens_kappa": rm["cohens_kappa"],
                "catch_rate": rm["catch_rate"],
                "precision": rm["precision"],
                "recall": rm["recall"],
                "f1_score": rm["f1_score"],
                "confusion_matrix": {"tp": rtp, "fp": rfp, "tn": rtn, "fn": rfn},
                "agreement_delta": round(rm["accuracy"] - metrics["accuracy"], 4),
                "kappa_delta": round(rm["cohens_kappa"] - metrics["cohens_kappa"], 4),
            }

        graders_report[grader] = entry

    overall_metrics = compute_confusion_metrics(tot_tp, tot_fp, tot_tn, tot_fn)
    return {
        "kind": "agent-learning.suite-calibration.v1",
        "overall": {
            "n": tot_tp + tot_fp + tot_tn + tot_fn,
            "skipped_na": tot_skipped_na,
            "agreement_rate": overall_metrics["accuracy"],
            "cohens_kappa": overall_metrics["cohens_kappa"],
            "catch_rate": overall_metrics["catch_rate"],
            "precision": overall_metrics["precision"],
            "recall": overall_metrics["recall"],
            "f1_score": overall_metrics["f1_score"],
            "constant_baseline_accuracy": overall_metrics["constant_baseline_accuracy"],
            "confusion_matrix": {"tp": tot_tp, "fp": tot_fp, "tn": tot_tn, "fn": tot_fn},
        },
        "graders": graders_report,
        "overrides": applied_overrides,
    }


class ThresholdCalibrator:
    """Optimizes pass/fail thresholds based on accumulated feedback.

    For each candidate threshold, computes a confusion matrix against
    the developer's correct_passed labels, and selects the threshold
    that maximizes agreement (accuracy), F1 score, or Cohen's kappa.

    Args:
        store: FeedbackStore containing feedback entries.
        optimize_for: Metric to optimize. "accuracy" (default), "f1", or "kappa".
    """

    def __init__(
        self,
        store: FeedbackStore,
        optimize_for: str = "accuracy",
    ):
        self.store = store
        self.optimize_for = optimize_for

    def calibrate(
        self,
        metric_name: str,
        threshold_range: Tuple[float, float] = (0.3, 0.9),
        steps: int = 13,
    ) -> CalibrationProfile:
        """Find the optimal pass/fail threshold for a metric.

        Args:
            metric_name: The metric to calibrate.
            threshold_range: (min_threshold, max_threshold) to search.
            steps: Number of evenly-spaced thresholds to try.

        Returns:
            CalibrationProfile with the optimal threshold, agreement, Cohen's kappa,
            catch rate, constant-answer baseline, and confusion matrix.

        Raises:
            ValueError: If insufficient feedback (< 5 entries with corrections).
        """
        entries = self.store.get_by_metric(metric_name)

        # Filter to entries with both a correct label (score or passed) and an original score
        usable = [
            e for e in entries
            if e.original_score is not None
            and (e.correct_score is not None or e.correct_passed is not None)
        ]

        if len(usable) < 5:
            raise ValueError(
                f"Need at least 5 feedback entries with corrections to calibrate "
                f"'{metric_name}', but only {len(usable)} found. Submit more feedback first."
            )

        # Derive correct_passed from numeric label if not explicitly set
        for e in usable:
            if e.correct_passed is None and e.correct_score is not None:
                e.correct_passed = e.correct_score >= 0.5

        # Search over threshold space
        min_t, max_t = threshold_range
        best_score = -2.0
        best_threshold = 0.5
        best_matrix = (0, 0, 0, 0)

        for i in range(max(1, steps)):
            t = min_t + (max_t - min_t) * i / (steps - 1) if steps > 1 else (min_t + max_t) / 2
            tp, fp, tn, fn = self._confusion_matrix(usable, t)

            if self.optimize_for == "f1":
                score = self._f1(tp, fp, fn)
            elif self.optimize_for == "kappa":
                score = compute_cohens_kappa(tp, fp, tn, fn)
            else:
                total = tp + fp + tn + fn
                score = (tp + tn) / total if total > 0 else 0.0

            if score > best_score:
                best_score = score
                best_threshold = t
                best_matrix = (tp, fp, tn, fn)

        # Compute score statistics (numeric scores when provided, else 1.0/0.0 from boolean labels)
        scores = [
            e.correct_score if e.correct_score is not None else (1.0 if e.correct_passed else 0.0)
            for e in usable
        ]
        mean = sum(scores) / len(scores) if scores else 0.0
        variance = sum((s - mean) ** 2 for s in scores) / len(scores) if scores else 0.0

        tp, fp, tn, fn = best_matrix
        cm_metrics = compute_confusion_metrics(tp, fp, tn, fn)
        true_f1 = self._f1(tp, fp, fn)

        profile = CalibrationProfile(
            eval_name=metric_name,
            optimal_threshold=round(best_threshold, 3),
            sample_size=len(usable),
            accuracy_at_threshold=cm_metrics["accuracy"],
            optimize_for=self.optimize_for,
            objective_score=best_score,
            f1_at_threshold=true_f1,
            score_mean=round(mean, 4),
            score_std=round(math.sqrt(variance), 4),
            true_positives=tp,
            false_positives=fp,
            true_negatives=tn,
            false_negatives=fn,
            cohens_kappa=cm_metrics["cohens_kappa"],
            catch_rate=cm_metrics["catch_rate"],
            precision=cm_metrics["precision"],
            recall=cm_metrics["recall"],
            f1_score=cm_metrics["f1_score"],
            constant_baseline_accuracy=cm_metrics["constant_baseline_accuracy"],
        )

        logger.info(
            f"Calibrated '{metric_name}': threshold={profile.optimal_threshold} "
            f"accuracy={profile.accuracy_at_threshold:.1%} f1={profile.f1_at_threshold:.1%} "
            f"kappa={profile.cohens_kappa:.3f} optimize_for={profile.optimize_for} "
            f"(n={profile.sample_size})"
        )

        return profile

    @staticmethod
    def _confusion_matrix(
        entries: List[FeedbackEntry],
        threshold: float,
    ) -> Tuple[int, int, int, int]:
        """Compute confusion matrix at a given threshold.

        Predicted positive = original_score >= threshold
        Actual positive = correct_passed is True

        Returns:
            (true_positives, false_positives, true_negatives, false_negatives)
        """
        tp = fp = tn = fn = 0
        for e in entries:
            predicted_pass = e.original_score >= threshold
            actual_pass = bool(e.correct_passed)

            if predicted_pass and actual_pass:
                tp += 1
            elif predicted_pass and not actual_pass:
                fp += 1
            elif not predicted_pass and not actual_pass:
                tn += 1
            else:
                fn += 1

        return tp, fp, tn, fn

    @staticmethod
    def _f1(tp: int, fp: int, fn: int) -> float:
        """Compute F1 score from confusion matrix components."""
        precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
        recall = tp / (tp + fn) if (tp + fn) > 0 else 0.0
        if precision + recall == 0:
            return 0.0
        return 2 * precision * recall / (precision + recall)
