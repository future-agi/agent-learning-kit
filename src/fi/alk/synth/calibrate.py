"""Suite-level difficulty calibration for synthetic-modality environments.

Computes free, deterministic structural difficulty metrics per modality
(``procedural_sim``, ``ocr_document``, ``speech_asr``, ``multimodal_vqa``),
maps them to an ``estimated_tier`` (``"easy" | "medium" | "hard"``) and
``saturated`` flag, and optionally runs a bounded live probe loop
(``probe_fn`` + ``escalate_fn`` up to ``max_rounds``) before emitting a
deterministic ``calibration.json`` payload (zero raw ground-truth values: INV-2).
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

CALIBRATION_FILENAME = "calibration.json"

DifficultyTier = Literal["easy", "medium", "hard"]

SATURATED_PASS_RATE_THRESHOLD: float = 0.85
IMPOSSIBLE_PASS_RATE_THRESHOLD: float = 0.05
DEFAULT_PROBE_SAMPLE_CAP: int = 12

_DEFAULT_SNR_BY_PROFILE: dict[str, float] = {
    "clean": 35.0,
    "studio": 35.0,
    "office": 22.0,
    "telephony_8k": 14.0,
    "call_center": 10.0,
    "noisy_street": 6.0,
    "whisper_low_snr": 3.0,
}

_MULTI_HOP_QA_TYPES: dict[str, int] = {
    "value_readoff": 1,
    "count": 1,
    "legend_mapping": 1,
    "argmax": 2,
    "argmin": 2,
    "trend": 2,
    "difference": 2,
    "sum": 2,
    "ratio": 3,
    "cross_panel_diff": 3,
    "cross_panel_ratio": 3,
    "footnote_adjusted": 3,
    "multi_hop": 3,
}


@dataclass(frozen=True)
class CalibrationReport:
    """Deterministic calibration summary persisted as ``calibration.json``."""

    modality: str
    scenario_count: int
    metrics: dict[str, Any]
    estimated_tier: DifficultyTier
    saturated: bool
    probe_pass_rate: float | None = None
    rounds: int = 0
    escalated: bool = False
    status: str = "calibrated"
    target_band: tuple[float, float] = (0.15, 0.55)
    history: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "modality": self.modality,
            "scenario_count": int(self.scenario_count),
            "metrics": dict(self.metrics),
            "estimated_tier": self.estimated_tier,
            "saturated": bool(self.saturated),
            "probe_pass_rate": (
                round(float(self.probe_pass_rate), 4)
                if self.probe_pass_rate is not None
                else None
            ),
            "rounds": int(self.rounds),
            "escalated": bool(self.escalated),
            "status": self.status,
            "target_band": [
                round(float(self.target_band[0]), 4),
                round(float(self.target_band[1]), 4),
            ],
        }
        if self.history:
            payload["history"] = [dict(row) for row in self.history]
        return payload

    def write_json(self, path: str | Path) -> Path:
        dest = Path(path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(
            json.dumps(self.to_dict(), indent=2, sort_keys=True, ensure_ascii=False)
            + "\n",
            encoding="utf-8",
        )
        return dest


def _mean(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    return round(sum(float(v) for v in values) / float(len(values)), 4)


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        f = float(value)
        return f if math.isfinite(f) else None
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        try:
            f = float(cleaned)
        except ValueError:
            return None
        return f if math.isfinite(f) else None
    return None


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return int(round(value))
    return None


def _nested_mapping(scenario: Mapping[str, Any], *keys: str) -> Mapping[str, Any]:
    for key in keys:
        val = scenario.get(key)
        if isinstance(val, Mapping):
            return val
    return {}


def _spec_of(scenario: Mapping[str, Any]) -> Mapping[str, Any]:
    mat = scenario.get("materialization_spec")
    if isinstance(mat, Mapping) and isinstance(mat.get("spec"), Mapping):
        return mat["spec"]
    spec = scenario.get("spec")
    if isinstance(spec, Mapping):
        return spec
    return {}


def _gt_of(scenario: Mapping[str, Any]) -> Mapping[str, Any]:
    gt = scenario.get("ground_truth")
    if isinstance(gt, Mapping):
        return gt
    return {}


def _meta_of(scenario: Mapping[str, Any]) -> Mapping[str, Any]:
    meta = scenario.get("metadata")
    if isinstance(meta, Mapping):
        return meta
    return {}


def _detect_procedural_domain(scenario: Mapping[str, Any]) -> str:
    spec = _spec_of(scenario)
    meta = _meta_of(scenario)
    gt = _gt_of(scenario)
    verifier = str(scenario.get("verifier_id") or "").strip().lower()
    for candidate in (
        scenario.get("domain"),
        spec.get("domain"),
        meta.get("domain"),
        gt.get("domain"),
    ):
        if isinstance(candidate, str) and candidate.strip():
            norm = candidate.strip().lower()
            if norm in ("card_arithmetic", "cards"):
                return "cards"
            if norm in ("sqlfix", "sql_fix", "sql"):
                return "sqlfix"
            if norm in ("wordle", "portsim", "airops"):
                return norm
    if (
        "card" in verifier
        or "cards" in gt
        or "cards" in scenario
        or "card_values" in gt
        or "card_values" in scenario
        or "card_values" in meta
    ):
        return "cards"
    if (
        "sqlfix" in verifier
        or "buggy_sql" in gt
        or "bug_class" in gt
        or "bug_class" in meta
        or "bug_class" in spec
        or "buggy_baseline_score" in gt
        or "buggy_baseline_score" in meta
    ):
        return "sqlfix"
    if "wordle" in verifier or "target_word" in gt or "target_word" in scenario:
        return "wordle"
    if "portsim" in verifier:
        return "portsim"
    if "airops" in verifier:
        return "airops"
    if "naive_cost" in gt or "optimal_cost" in gt or "greedy_gap" in meta:
        return "portsim"
    return "unknown"


def _extract_card_ranks(
    cards_raw: Any,
    *,
    card_values_raw: Any = None,
) -> list[int] | None:
    """Extract integer card ranks from either ``[int, ...]`` or ``[{"rank": int, ...}, ...]``."""
    for raw in (card_values_raw, cards_raw):
        if not (isinstance(raw, Sequence) and not isinstance(raw, (str, bytes))):
            continue
        if not raw:
            continue
        ranks: list[int] = []
        ok = True
        for item in raw:
            rank_val = _as_int(item.get("rank")) if isinstance(item, Mapping) else _as_int(item)
            if rank_val is None:
                ok = False
                break
            ranks.append(rank_val)
        if ok and ranks:
            return ranks
    return None


def _compute_procedural_metrics(
    scenarios_data: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, Any], DifficultyTier, bool]:
    card_solution_counts: list[float] = []
    card_requires_fraction: list[float] = []
    card_counts: list[float] = []
    wordle_solve_rates: list[float] = []
    portsim_gaps: list[float] = []
    portsim_rel_gaps: list[float] = []
    airops_gaps: list[float] = []
    airops_rel_gaps: list[float] = []
    sqlfix_buggy_baselines: list[float] = []
    sqlfix_count = 0
    domains_seen: set[str] = set()

    for sc in scenarios_data:
        domain = _detect_procedural_domain(sc)
        if domain != "unknown":
            domains_seen.add(domain)
        spec = _spec_of(sc)
        gt = _gt_of(sc)
        meta = _meta_of(sc)

        if domain == "cards":
            cards_raw = (
                sc.get("cards")
                or gt.get("cards")
                or meta.get("cards")
                or spec.get("cards")
            )
            card_values_raw = (
                sc.get("card_values")
                or gt.get("card_values")
                or meta.get("card_values")
                or spec.get("card_values")
            )
            cards_int = _extract_card_ranks(cards_raw, card_values_raw=card_values_raw)
            target_raw = (
                sc.get("target")
                if sc.get("target") is not None
                else (
                    gt.get("target")
                    if gt.get("target") is not None
                    else (
                        meta.get("target")
                        if meta.get("target") is not None
                        else spec.get("target")
                    )
                )
            )
            if cards_int is not None:
                card_counts.append(float(len(cards_int)))
            elif isinstance(cards_raw, Sequence) and not isinstance(cards_raw, (str, bytes)):
                card_counts.append(float(len(cards_raw)))
            elif isinstance(spec.get("parameters"), Mapping):
                n_c = _as_int(spec["parameters"].get("n_cards"))
                if n_c is not None:
                    card_counts.append(float(n_c))

            sol_count = next(
                (
                    v
                    for v in (
                        _as_int(sc.get("solution_count")),
                        _as_int(meta.get("solution_count")),
                        _as_int(gt.get("solution_count")),
                        _as_int(spec.get("solution_count")),
                    )
                    if v is not None
                ),
                None,
            )

            req_frac = next(
                (
                    v
                    for v in (
                        sc.get("requires_fraction"),
                        meta.get("requires_fraction"),
                        gt.get("requires_fraction"),
                        spec.get("requires_fraction"),
                    )
                    if v is not None
                ),
                None,
            )

            if (
                (sol_count is None or req_frac is None)
                and cards_int is not None
                and target_raw is not None
                and _as_int(target_raw) is not None
            ):
                from ..bench.runners._cards.solver import (
                    count_solutions,
                    requires_fraction as solver_requires_fraction,
                )

                target_int = int(target_raw)
                if sol_count is None:
                    try:
                        sol_count = count_solutions(
                            cards_int, target_int, cap=50, time_limit=1.0
                        )
                    except Exception:  # noqa: BLE001
                        sol_count = 1
                if req_frac is None:
                    try:
                        req_frac = solver_requires_fraction(
                            cards_int, target_int, time_limit=1.0
                        )
                    except Exception:  # noqa: BLE001
                        req_frac = None

            if sol_count is not None:
                card_solution_counts.append(float(sol_count))
            if isinstance(req_frac, bool):
                card_requires_fraction.append(1.0 if req_frac else 0.0)
            elif (fval := _as_float(req_frac)) is not None:
                card_requires_fraction.append(max(0.0, min(1.0, fval)))

        elif domain == "wordle":
            solve_rate = _as_float(
                sc.get("greedy_hard_mode_solve_rate")
                if sc.get("greedy_hard_mode_solve_rate") is not None
                else meta.get("greedy_hard_mode_solve_rate")
            )
            if solve_rate is None:
                fail_rate = _as_float(
                    sc.get("greedy_hard_mode_failure_rate")
                    if sc.get("greedy_hard_mode_failure_rate") is not None
                    else (
                        meta.get("greedy_hard_mode_failure_rate")
                        if meta.get("greedy_hard_mode_failure_rate") is not None
                        else gt.get("greedy_hard_mode_failure_rate")
                    )
                )
                if fail_rate is not None:
                    solve_rate = max(0.0, min(1.0, 1.0 - fail_rate))
            if solve_rate is None:
                target_word = (
                    sc.get("target_word")
                    or gt.get("target_word")
                    or meta.get("target_word")
                    or (
                        spec.get("parameters", {}).get("target_word")
                        if isinstance(spec.get("parameters"), Mapping)
                        else None
                    )
                )
                if isinstance(target_word, str) and len(target_word.strip()) == 5:
                    from .procedural.wordle import greedy_hard_mode_failure_rate

                    try:
                        fail_rate = greedy_hard_mode_failure_rate(
                            target_word.strip().lower(), trials=10, seed=42
                        )
                        solve_rate = max(0.0, min(1.0, 1.0 - fail_rate))
                    except Exception:  # noqa: BLE001
                        solve_rate = 0.5
            if solve_rate is not None:
                wordle_solve_rates.append(float(solve_rate))

        elif domain in ("portsim", "airops"):
            naive_cost = _as_float(
                sc.get("naive_cost")
                if sc.get("naive_cost") is not None
                else (
                    gt.get("naive_cost")
                    if gt.get("naive_cost") is not None
                    else meta.get("naive_cost")
                )
            )
            optimal_cost = _as_float(
                sc.get("optimal_cost")
                if sc.get("optimal_cost") is not None
                else (
                    gt.get("optimal_cost")
                    if gt.get("optimal_cost") is not None
                    else meta.get("optimal_cost")
                )
            )
            explicit_gap = _as_float(
                sc.get("greedy_vs_optimal_gap")
                if sc.get("greedy_vs_optimal_gap") is not None
                else (
                    sc.get("greedy_gap")
                    if sc.get("greedy_gap") is not None
                    else (
                        meta.get("greedy_gap")
                        if meta.get("greedy_gap") is not None
                        else gt.get("greedy_gap")
                    )
                )
            )
            target_gaps = portsim_gaps if domain == "portsim" else airops_gaps
            target_rel_gaps = portsim_rel_gaps if domain == "portsim" else airops_rel_gaps
            if naive_cost is not None and optimal_cost is not None:
                gap = max(0.0, naive_cost - optimal_cost)
                rel = gap / max(1.0, abs(naive_cost))
                target_gaps.append(gap)
                target_rel_gaps.append(rel)
            elif explicit_gap is not None:
                target_gaps.append(max(0.0, explicit_gap))
                target_rel_gaps.append(
                    explicit_gap if 0.0 <= explicit_gap <= 1.0 else min(1.0, explicit_gap / 100.0)
                )

        elif domain == "sqlfix":
            sqlfix_count += 1
            buggy_score = _as_float(
                sc.get("buggy_baseline_score")
                if sc.get("buggy_baseline_score") is not None
                else (
                    meta.get("buggy_baseline_score")
                    if meta.get("buggy_baseline_score") is not None
                    else (
                        gt.get("buggy_baseline_score")
                        if gt.get("buggy_baseline_score") is not None
                        else spec.get("buggy_baseline_score")
                    )
                )
            )
            if buggy_score is not None:
                sqlfix_buggy_baselines.append(max(0.0, min(1.0, buggy_score)))

    metrics: dict[str, Any] = {
        "domains": sorted(domains_seen),
    }
    tier_votes: list[int] = []  # 0=easy, 1=medium, 2=hard
    domain_saturated: dict[str, bool] = {}

    if card_solution_counts or card_requires_fraction:
        mean_sols = _mean(card_solution_counts)
        frac_rate = _mean(card_requires_fraction)
        mean_cards = _mean(card_counts) if card_counts else 4.0
        metrics["solution_count"] = mean_sols
        metrics["requires_fraction"] = frac_rate
        metrics["avg_cards"] = mean_cards
        if mean_sols >= 5.0 and frac_rate == 0.0 and mean_cards <= 4.5:
            tier_votes.append(0)
            domain_saturated["cards"] = True
        elif mean_sols <= 2.0 or frac_rate >= 0.3 or mean_cards >= 6.0:
            tier_votes.append(2)
            domain_saturated["cards"] = False
        else:
            tier_votes.append(1)
            domain_saturated["cards"] = False

    if wordle_solve_rates:
        mean_solve = _mean(wordle_solve_rates)
        metrics["greedy_hard_mode_solve_rate"] = mean_solve
        if mean_solve >= 0.90:
            tier_votes.append(0)
            domain_saturated["wordle"] = True
        elif mean_solve < 0.60:
            tier_votes.append(2)
            domain_saturated["wordle"] = False
        else:
            tier_votes.append(1)
            domain_saturated["wordle"] = False

    all_ops_gaps = [*portsim_gaps, *airops_gaps]
    all_ops_rel_gaps = [*portsim_rel_gaps, *airops_rel_gaps]
    if all_ops_rel_gaps:
        metrics["greedy_vs_optimal_gap"] = _mean(all_ops_rel_gaps)
        metrics["greedy_gap_abs"] = _mean(all_ops_gaps)
    for ops_domain_key, dom_gaps, dom_rel_gaps in (
        ("portsim", portsim_gaps, portsim_rel_gaps),
        ("airops", airops_gaps, airops_rel_gaps),
    ):
        if not dom_rel_gaps:
            continue
        mean_dom_rel = _mean(dom_rel_gaps)
        metrics[f"{ops_domain_key}_greedy_vs_optimal_gap"] = mean_dom_rel
        metrics[f"{ops_domain_key}_greedy_gap_abs"] = _mean(dom_gaps)
        if mean_dom_rel < 0.05:
            tier_votes.append(0)
            domain_saturated[ops_domain_key] = True
        elif mean_dom_rel >= 0.20:
            tier_votes.append(2)
            domain_saturated[ops_domain_key] = False
        else:
            tier_votes.append(1)
            domain_saturated[ops_domain_key] = False

    if sqlfix_count > 0:
        metrics["sqlfix_count"] = sqlfix_count
        if sqlfix_buggy_baselines:
            mean_buggy = _mean(sqlfix_buggy_baselines)
            metrics["sqlfix_buggy_baseline_score"] = mean_buggy
            if mean_buggy >= 0.70:
                tier_votes.append(0)
                domain_saturated["sqlfix"] = True
            elif mean_buggy <= 0.25:
                tier_votes.append(2)
                domain_saturated["sqlfix"] = False
            else:
                tier_votes.append(1)
                domain_saturated["sqlfix"] = False
        else:
            tier_votes.append(1)
            domain_saturated["sqlfix"] = False

    if domain_saturated:
        metrics["domain_saturated"] = dict(sorted(domain_saturated.items()))
        metrics["saturated_domains"] = sorted(
            dom for dom, is_sat in domain_saturated.items() if is_sat
        )

    if not tier_votes:
        return metrics, "medium", False
    avg_vote = sum(tier_votes) / float(len(tier_votes))
    tier: DifficultyTier = (
        "easy" if avg_vote < 0.6 else ("hard" if avg_vote >= 1.5 else "medium")
    )
    # Require saturation checks per domain (any saturated domain flags suite saturation).
    saturated = any(domain_saturated.values())
    return metrics, tier, saturated


def _compute_ocr_metrics(
    scenarios_data: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, Any], DifficultyTier, bool]:
    field_counts: list[float] = []
    page_counts: list[float] = []
    damage_counts: list[float] = []
    occluded_counts: list[float] = []

    for sc in scenarios_data:
        spec = _spec_of(sc)
        gt = _gt_of(sc)
        meta = _meta_of(sc)

        fc = _as_int(sc.get("field_count"))
        if fc is None:
            fc = _as_int(meta.get("field_count"))
        if fc is None:
            fields = gt.get("fields")
            if isinstance(fields, Mapping):
                fc = len(fields)
            elif isinstance(spec.get("field_schema"), Mapping):
                fc = len(spec["field_schema"])
            else:
                fc = 0
        field_counts.append(float(fc))

        pc = _as_int(sc.get("page_count"))
        if pc is None:
            pc = _as_int(meta.get("page_count"))
        if pc is None:
            pages = gt.get("pages") or meta.get("pages")
            if isinstance(pages, Sequence) and not isinstance(pages, (str, bytes)):
                pc = max(1, len(pages))
            else:
                pc = 1
        page_counts.append(float(max(1, pc)))

        dc = _as_int(sc.get("damage_count"))
        if dc is None:
            dc = _as_int(meta.get("damage_count"))
        if dc is None:
            muts = (
                spec.get("mutations")
                or spec.get("visual_mutations")
                or meta.get("mutations")
                or ()
            )
            dc = len(muts) if isinstance(muts, Sequence) and not isinstance(muts, (str, bytes)) else 0
        damage_counts.append(float(dc))

        oc = _as_int(sc.get("occluded_count"))
        if oc is None:
            oc = _as_int(meta.get("occluded_count"))
        if oc is None:
            occ = gt.get("occluded_fields") or meta.get("occluded_fields") or ()
            oc = len(occ) if isinstance(occ, Sequence) and not isinstance(occ, (str, bytes)) else 0
        occluded_counts.append(float(oc))

    mean_fields = _mean(field_counts)
    mean_pages = _mean(page_counts) if page_counts else 1.0
    mean_damage = _mean(damage_counts)
    mean_occluded = _mean(occluded_counts)
    metrics = {
        "field_count": mean_fields,
        "page_count": mean_pages,
        "damage_count": mean_damage,
        "occluded_count": mean_occluded,
    }
    saturated = bool(scenarios_data) and (
        mean_damage == 0.0 and mean_pages <= 1.0 and mean_fields <= 3.0
    )
    if (mean_pages >= 2.0 or mean_fields >= 10.0) and (
        mean_damage >= 2.0 or mean_occluded >= 1.0
    ):
        tier: DifficultyTier = "hard"
    elif mean_damage >= 3.0 or (mean_damage >= 2.0 and mean_occluded >= 0.5):
        tier = "hard"
    elif mean_damage == 0.0 and mean_pages <= 1.0 and mean_fields <= 5.0:
        tier = "easy"
    else:
        tier = "medium"
    return metrics, tier, saturated


def _compute_speech_metrics(
    scenarios_data: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, Any], DifficultyTier, bool]:
    snrs: list[float] = []
    overlaps: list[float] = []
    entity_counts: list[float] = []
    durations: list[float] = []

    for sc in scenarios_data:
        spec = _spec_of(sc)
        gt = _gt_of(sc)
        meta = _meta_of(sc)
        quality = _nested_mapping(sc, "quality")

        snr = _as_float(sc.get("snr_db"))
        if snr is None:
            snr = _as_float(meta.get("snr_db"))
        if snr is None:
            snr = _as_float(quality.get("snr_db"))
        if snr is None:
            profile = str(
                spec.get("acoustic_profile")
                or spec.get("perturb_profile")
                or meta.get("acoustic_profile")
                or "clean"
            ).strip().lower()
            snr = _DEFAULT_SNR_BY_PROFILE.get(profile, 20.0)
        snrs.append(float(snr))

        ov = _as_float(sc.get("overlap_ratio"))
        if ov is None:
            ov = _as_float(meta.get("overlap_ratio"))
        if ov is None:
            ov = _as_float(quality.get("overlap_ratio"))
        overlaps.append(max(0.0, min(1.0, float(ov or 0.0))))

        ec = _as_int(sc.get("entity_count"))
        if ec is None:
            ec = _as_int(meta.get("entity_count"))
        if ec is None:
            ents = gt.get("entities") or gt.get("fields")
            if isinstance(ents, Mapping):
                ec = len(ents)
            elif isinstance(ents, Sequence) and not isinstance(ents, (str, bytes)):
                ec = len(ents)
            else:
                ec = 0
        entity_counts.append(float(ec))

        dur = _as_float(sc.get("duration_s"))
        if dur is None:
            dur = _as_float(meta.get("duration_s"))
        if dur is None:
            dur = _as_float(quality.get("duration_s"))
        durations.append(max(0.0, float(dur or 0.0)))

    mean_snr = _mean(snrs) if snrs else 25.0
    mean_overlap = _mean(overlaps)
    mean_entities = _mean(entity_counts)
    mean_duration = _mean(durations)
    metrics = {
        "snr_db": mean_snr,
        "overlap_ratio": mean_overlap,
        "entity_count": mean_entities,
        "duration_s": mean_duration,
    }
    saturated = bool(scenarios_data) and (
        mean_snr >= 28.0 and mean_overlap == 0.0 and mean_entities <= 1.0
    )
    if mean_snr <= 10.0 or mean_overlap >= 0.15 or (mean_snr <= 15.0 and mean_entities >= 3.0):
        tier: DifficultyTier = "hard"
    elif mean_snr >= 22.0 and mean_overlap == 0.0 and mean_entities <= 2.0:
        tier = "easy"
    else:
        tier = "medium"
    return metrics, tier, saturated


def _compute_vqa_metrics(
    scenarios_data: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, Any], DifficultyTier, bool]:
    panel_counts: list[float] = []
    hop_counts: list[float] = []
    task_counts: list[float] = []

    for sc in scenarios_data:
        spec = _spec_of(sc)
        gt = _gt_of(sc)
        meta = _meta_of(sc)

        pc = _as_int(sc.get("panel_count"))
        if pc is None:
            pc = _as_int(meta.get("panel_count"))
        if pc is None:
            panels = gt.get("panels") or spec.get("panels") or meta.get("panels")
            if isinstance(panels, Sequence) and not isinstance(panels, (str, bytes)):
                pc = max(1, len(panels))
            else:
                pc = 1
        panel_counts.append(float(max(1, pc)))

        tasks_seq = gt.get("tasks") or spec.get("qa_types") or spec.get("ui_task_types") or ()
        tc = _as_int(sc.get("task_count"))
        if tc is None:
            tc = _as_int(meta.get("task_count"))
        if tc is None:
            tc = (
                len(tasks_seq)
                if isinstance(tasks_seq, Sequence) and not isinstance(tasks_seq, (str, bytes))
                else 1
            )
        task_counts.append(float(max(0, tc)))

        hc = _as_int(sc.get("hop_count"))
        if hc is None:
            hc = _as_int(meta.get("hop_count"))
        if hc is None:
            if isinstance(tasks_seq, Sequence) and not isinstance(tasks_seq, (str, bytes)):
                inferred_hops = []
                for t in tasks_seq:
                    if isinstance(t, Mapping):
                        ev = t.get("evidence_panels")
                        if isinstance(ev, Sequence) and not isinstance(ev, (str, bytes)) and ev:
                            inferred_hops.append(len(ev))
                        else:
                            qtype = str(t.get("qa_type") or t.get("type") or "").lower()
                            inferred_hops.append(_MULTI_HOP_QA_TYPES.get(qtype, 1))
                    elif isinstance(t, str):
                        inferred_hops.append(_MULTI_HOP_QA_TYPES.get(t.lower(), 1))
                hc = max(inferred_hops) if inferred_hops else 1
            else:
                hc = 1
        hop_counts.append(float(max(1, hc)))

    mean_panels = _mean(panel_counts) if panel_counts else 1.0
    mean_hops = _mean(hop_counts) if hop_counts else 1.0
    mean_tasks = _mean(task_counts) if task_counts else 0.0
    metrics = {
        "panel_count": mean_panels,
        "hop_count": mean_hops,
        "task_count": mean_tasks,
    }
    saturated = bool(scenarios_data) and (
        mean_panels <= 1.0 and mean_hops <= 1.0 and mean_tasks <= 1.0
    )
    if mean_panels >= 4.0 or mean_hops >= 3.0 or (mean_panels >= 2.0 and mean_hops >= 2.0 and mean_tasks >= 3.0):
        tier: DifficultyTier = "hard"
    elif mean_panels <= 1.0 and mean_hops <= 1.0 and mean_tasks <= 2.0:
        tier = "easy"
    else:
        tier = "medium"
    return metrics, tier, saturated


def compute_structural_metrics(
    scenarios_data: Sequence[Mapping[str, Any]],
    *,
    modality: str,
) -> tuple[dict[str, Any], DifficultyTier, bool]:
    """Compute free structural difficulty metrics, estimated tier, and saturation flag."""
    norm_modality = str(modality or "").strip().lower()
    if norm_modality == "procedural_sim":
        return _compute_procedural_metrics(scenarios_data)
    if norm_modality == "ocr_document":
        return _compute_ocr_metrics(scenarios_data)
    if norm_modality == "speech_asr":
        return _compute_speech_metrics(scenarios_data)
    if norm_modality == "multimodal_vqa":
        return _compute_vqa_metrics(scenarios_data)
    raise ValueError(
        f"unsupported modality {modality!r} for calibration "
        "(expected procedural_sim, ocr_document, speech_asr, or multimodal_vqa)"
    )


def _extract_probe_pass_rate(raw: Any) -> float:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        val = float(raw)
    elif isinstance(raw, Mapping):
        if "pass_rate" in raw:
            val = float(raw["pass_rate"])
        elif "passed" in raw and "total" in raw and float(raw["total"]) > 0:
            val = float(raw["passed"]) / float(raw["total"])
        else:
            raise ValueError(
                f"probe_fn returned mapping without 'pass_rate' or 'passed'/'total': {raw!r}"
            )
    elif isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        if not raw:
            return 0.0
        val = sum(1.0 for item in raw if bool(item)) / float(len(raw))
    else:
        raise TypeError(f"probe_fn returned unsupported pass-rate payload: {type(raw).__name__}")
    if not math.isfinite(val):
        raise ValueError(f"probe_fn returned non-finite pass rate: {val!r}")
    return max(0.0, min(1.0, val))


def _default_oracle_solvable(
    scenarios_data: Sequence[Mapping[str, Any]],
    *,
    modality: str,
) -> bool:
    """Check whether sampled scenarios have valid oracle solvability markers."""
    if not scenarios_data:
        return False
    for sc in scenarios_data:
        gt = _gt_of(sc)
        if sc.get("oracle_solvable") is False or gt.get("oracle_solvable") is False:
            return False
        if modality == "procedural_sim":
            domain = _detect_procedural_domain(sc)
            if domain == "cards":
                meta = _meta_of(sc)
                spec = _spec_of(sc)
                cards_raw = (
                    sc.get("cards")
                    or gt.get("cards")
                    or meta.get("cards")
                    or spec.get("cards")
                )
                card_values_raw = (
                    sc.get("card_values")
                    or gt.get("card_values")
                    or meta.get("card_values")
                    or spec.get("card_values")
                )
                target_raw = next(
                    (
                        v
                        for v in (
                            sc.get("target"),
                            gt.get("target"),
                            meta.get("target"),
                            spec.get("target"),
                        )
                        if v is not None
                    ),
                    None,
                )
                cards_int = _extract_card_ranks(cards_raw, card_values_raw=card_values_raw)
                if cards_int is not None and _as_int(target_raw) is not None:
                    from ..bench.runners._cards.solver import solve

                    if solve(cards_int, int(target_raw), time_limit=1.0) is None:
                        return False
            elif domain in ("portsim", "airops"):
                if gt.get("proven_optimal") is False:
                    return False
        elif not gt and sc.get("solvable") is False:
            return False
    return True


def calibrate_suite(
    scenarios_data: Sequence[Mapping[str, Any]],
    *,
    modality: str,
    probe_fn: Callable[[Sequence[Mapping[str, Any]]], Any] | None = None,
    max_rounds: int = 2,
    target_band: tuple[float, float] = (0.15, 0.55),
    escalate_fn: Callable[[int], Sequence[Mapping[str, Any]] | None] | None = None,
    oracle_verify_fn: Callable[[Sequence[Mapping[str, Any]]], bool] | None = None,
) -> CalibrationReport:
    """Calibrate a synthetic suite using free structural metrics and an optional live probe.

    - Offline mode (``probe_fn is None``): computes free structural metrics, maps them to
      ``estimated_tier`` and ``saturated``, and returns with ``rounds=0`` and
      ``probe_pass_rate=None``.
    - Opt-in live probe mode (``probe_fn`` provided): evaluates ``k = min(12, n)`` scenarios.
      - If ``pass_rate > 0.85`` (saturated), flags saturation and invokes
        ``escalate_fn(round_idx)`` up to ``max_rounds`` times until the probe settles.
      - If ``pass_rate < 0.05``, verifies oracle solvability via ``oracle_verify_fn`` (or
        structural oracle check) before setting ``status="impossible"`` vs ``"deescalate"``.
    """
    low, high = float(target_band[0]), float(target_band[1])
    if not (0.0 <= low <= high <= 1.0):
        raise ValueError(f"target_band must satisfy 0 <= low <= high <= 1, got {target_band!r}")
    if max_rounds < 0:
        raise ValueError(f"max_rounds must be >= 0, got {max_rounds!r}")

    current = [dict(item) for item in scenarios_data]
    metrics, estimated_tier, structural_saturated = compute_structural_metrics(
        current, modality=modality
    )

    if not current:
        return CalibrationReport(
            modality=str(modality).strip().lower(),
            scenario_count=0,
            metrics=metrics,
            estimated_tier=estimated_tier,
            saturated=False,
            probe_pass_rate=None,
            rounds=0,
            escalated=False,
            status="empty",
            target_band=(low, high),
        )

    if probe_fn is None:
        return CalibrationReport(
            modality=str(modality).strip().lower(),
            scenario_count=len(current),
            metrics=metrics,
            estimated_tier=estimated_tier,
            saturated=structural_saturated,
            probe_pass_rate=None,
            rounds=0,
            escalated=False,
            status="unprobed",
            target_band=(low, high),
        )

    rounds = 0
    escalations_done = 0
    escalated = False
    saturated = structural_saturated
    last_pass_rate: float | None = None
    status = "calibrated"
    history: list[dict[str, Any]] = []

    while True:
        rounds += 1
        k = min(DEFAULT_PROBE_SAMPLE_CAP, len(current))
        sample = current[:k]
        pass_rate = _extract_probe_pass_rate(probe_fn(sample))
        last_pass_rate = pass_rate
        history.append(
            {
                "round": rounds,
                "sample_size": k,
                "probe_pass_rate": round(pass_rate, 4),
                "estimated_tier": estimated_tier,
                "saturated": pass_rate > SATURATED_PASS_RATE_THRESHOLD,
            }
        )

        if pass_rate > SATURATED_PASS_RATE_THRESHOLD:
            saturated = True
            if escalate_fn is not None and escalations_done < max_rounds:
                escalations_done += 1
                escalated = True
                updated = escalate_fn(escalations_done)
                if updated is not None:
                    current = [dict(item) for item in updated]
                    metrics, estimated_tier, _ = compute_structural_metrics(
                        current, modality=modality
                    )
                continue
            status = "saturated"
            break

        if pass_rate < IMPOSSIBLE_PASS_RATE_THRESHOLD:
            saturated = False
            solvable = (
                bool(oracle_verify_fn(sample))
                if oracle_verify_fn is not None
                else _default_oracle_solvable(sample, modality=modality)
            )
            status = "deescalate" if solvable else "impossible"
            break

        saturated = False
        if low <= pass_rate <= high:
            status = "in_band"
        elif pass_rate > high:
            status = "above_band"
        else:
            status = "below_band"
        break

    return CalibrationReport(
        modality=str(modality).strip().lower(),
        scenario_count=len(current),
        metrics=metrics,
        estimated_tier=estimated_tier,
        saturated=saturated,
        probe_pass_rate=last_pass_rate,
        rounds=rounds,
        escalated=escalated,
        status=status,
        target_band=(low, high),
        history=tuple(history),
    )


__all__ = [
    "CALIBRATION_FILENAME",
    "DEFAULT_PROBE_SAMPLE_CAP",
    "IMPOSSIBLE_PASS_RATE_THRESHOLD",
    "SATURATED_PASS_RATE_THRESHOLD",
    "CalibrationReport",
    "calibrate_suite",
    "compute_structural_metrics",
]
