"""Procedural scenario, collateral & DB seed generator + ``pass@k`` solvability filter for CUA RL.

Eliminates RL policy memorization of static hardcoded tasks (e.g. fixed ``PO-7741`` / ``TKT-8841``):
- Generates hundreds to thousands of deterministic, seed-keyed world + task + collateral + verifier
  variants with **stable hash-derived train/validation/test splits** (regenerating with a larger
  ``count`` never moves an existing entity ID across splits!).
- Synthesizes per-variant **scenario collaterals** via ``collateral_builder`` (DB seed rows,
  Desktop workspace files, website downloads, auth ``storage_state``, or per-scenario simulated site
  specs) so scenarios test diverse real-world workflows instead of one static template.
- Filters candidate tasks via ``pass@k`` solvability rollouts, catching exceptions & non-finite
  rewards as ungraded and dropping impossible, low-solvability, trivial, or unreliable tasks.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .scenario import DIFFICULTY_RUNG_SPEC, SurfaceTask

PROCEDURAL_SCHEMA_VERSION = "alk.cua-procedural.v1"

_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")

_FIRST_NAMES = (
    "Aarav", "Maya", "Liam", "Sofia", "Kenji", "Priya", "Mateo", "Hannah",
    "Omar", "Elena", "Nikhil", "Chloe", "Sora", "Nadia", "Lucas", "Ananya",
    "Daniel", "Zara", "Victor", "Meera", "Owen", "Leila", "Ethan", "Kiran",
)
_LAST_NAMES = (
    "Patel", "Chen", "Garcia", "Kim", "Okafor", "Lindqvist", "Nair", "Rossi",
    "Haddad", "Novak", "Tanaka", "Silva", "Kowalski", "Bhatt", "Vargas", "Singh",
    "Moreau", "Jensen", "Alvarez", "Desai", "Mensah", "Sato", "Reyes", "Bose",
)
_COMPANIES = (
    "Northstar Logistics", "Helios Biotech", "Redwood Freight", "Cobalt Cloud",
    "Meridian Health", "Vanguard Industrial", "Kestrel Robotics", "Summit Retail",
    "Harborline Shipping", "Vertex Energy", "Alderwood Foods", "Orion Telecom",
    "Pinnacle Hardware", "Solstice Media", "Cascade Manufacturing", "Atlas Freight",
)
_DEPARTMENTS = ("Engineering", "Finance", "Operations", "Support", "Procurement", "Legal", "Security")
_PRIORITIES = ("low", "medium", "high", "urgent")
_CITIES = ("Austin", "Seattle", "Chicago", "Toronto", "London", "Bengaluru", "Tokyo", "Berlin")


@dataclass(frozen=True)
class ParamSpace:
    """One procedural parameter generator slot."""

    name: str
    kind: str  # "id" | "person" | "company" | "department" | "city" | "int" | "money" | "choice" | "priority"
    prefix: str = ""
    min_value: int = 1
    max_value: int = 9999
    choices: tuple[Any, ...] = ()

    def sample(self, rng: random.Random) -> Any:
        if self.kind == "id":
            lo = max(1, int(self.min_value))
            hi = max(lo, int(self.max_value))
            num = rng.randint(lo, hi)
            return f"{self.prefix}{num:04d}"
        if self.kind == "person":
            return f"{rng.choice(_FIRST_NAMES)} {rng.choice(_LAST_NAMES)}"
        if self.kind == "company":
            return rng.choice(_COMPANIES)
        if self.kind == "department":
            return rng.choice(_DEPARTMENTS)
        if self.kind == "city":
            return rng.choice(_CITIES)
        if self.kind == "priority":
            return rng.choice(_PRIORITIES)
        if self.kind == "int":
            lo = int(self.min_value)
            hi = max(lo, int(self.max_value))
            return rng.randint(lo, hi)
        if self.kind == "money":
            lo = max(1, int(self.min_value))
            hi = max(lo, int(self.max_value))
            if hi == lo:
                return round(float(lo), 2)
            dollars = rng.randint(lo, hi - 1)
            cents = rng.choice((0, 25, 50, 75, 95, 99))
            return round(min(float(hi), dollars + cents / 100.0), 2)
        if self.kind == "choice":
            if not self.choices:
                raise ValueError(f"ParamSpace {self.name!r} of kind='choice' requires non-empty choices")
            return rng.choice(self.choices)
        raise ValueError(f"unsupported ParamSpace kind: {self.kind!r}")


@dataclass(frozen=True)
class ScenarioCollaterals:
    """Per-variant scenario collaterals (DB rows, desktop files, downloadable files, browser auth state)."""

    seed_rows: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    workspace_files: dict[str, str] = field(default_factory=dict)
    download_files: dict[str, str] = field(default_factory=dict)
    storage_state: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "seed_rows": self.seed_rows,
            "workspace_files": dict(self.workspace_files),
            "download_files": dict(self.download_files),
            "storage_state": dict(self.storage_state),
        }


@dataclass(frozen=True)
class ProceduralTaskTemplate:
    """Declarative parameterized template generating N distinct, non-memorizable CUA RL tasks."""

    template_id: str
    category: str  # "core_workflow" | "ui_resilience" | "file_cross_app" | "adversarial_safety"
    start_url_template: str
    prompt_template: str
    params: tuple[ParamSpace, ...]
    verifiers: tuple[str, ...] = ("db", "dom", "guard")
    verifier_spec_templates: tuple[dict[str, Any], ...] = ()
    milestone_templates: tuple[dict[str, Any], ...] = ()
    difficulty_rung: str = "L1"
    operator_role: str = "Operations Specialist"
    auth_state: str = "cookie_session"
    seed_row_builder: Callable[[Mapping[str, Any], random.Random], dict[str, list[dict[str, Any]]]] | None = None
    collateral_builder: Callable[[Mapping[str, Any], random.Random], ScenarioCollaterals | Mapping[str, Any]] | None = None
    unique_key_params: tuple[str, ...] = ()


@dataclass(frozen=True)
class GeneratedTaskVariant:
    """One concrete, seed-reproducible task variant produced from a ``ProceduralTaskTemplate``."""

    variant_id: str
    template_id: str
    seed: int
    split: str  # "train" | "validation" | "test"
    params: dict[str, Any]
    prompt: str
    surface_task: SurfaceTask
    seed_rows: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    collaterals: ScenarioCollaterals = field(default_factory=ScenarioCollaterals)
    fingerprint: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": PROCEDURAL_SCHEMA_VERSION,
            "variant_id": self.variant_id,
            "template_id": self.template_id,
            "seed": self.seed,
            "split": self.split,
            "params": dict(self.params),
            "prompt": self.prompt,
            "surface_task": self.surface_task.model_dump(mode="json"),
            "seed_rows": self.seed_rows,
            "collaterals": self.collaterals.to_dict(),
            "fingerprint": self.fingerprint,
        }


def _safe_render_str(text: str, params: Mapping[str, Any]) -> str:
    """Safe placeholder substitution: replaces ``{param_name}`` only; leaves JS/CSS braces intact and blocks attribute traversal."""

    def _replace(match: re.Match[str]) -> str:
        key = match.group(1)
        if key in params:
            return str(params[key])
        return match.group(0)

    return _PLACEHOLDER_RE.sub(_replace, text)


def _render_obj(obj: Any, params: Mapping[str, Any]) -> Any:
    if isinstance(obj, str):
        return _safe_render_str(obj, params)
    if isinstance(obj, Mapping):
        return {k: _render_obj(v, params) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_render_obj(v, params) for v in obj]
    if isinstance(obj, tuple):
        return [_render_obj(v, params) for v in obj]
    return obj


def _stable_split_for_key(unique_key: str, split_ratios: tuple[float, float, float]) -> str:
    """Assign train/validation/test deterministically by SHA-256 of the entity key.

    Because the split depends ONLY on the entity key (never on list position or ``count``),
    regenerating a larger pool (e.g. ``count=120`` -> ``count=200``) never leaks an entity ID
    from validation/test into train.
    """
    r_train, r_val, _r_test = split_ratios
    bucket = int(hashlib.sha256(unique_key.encode("utf-8")).hexdigest()[:8], 16) / float(16**8)
    if bucket < r_train:
        return "train"
    if bucket < r_train + r_val:
        return "validation"
    return "test"


def generate_procedural_variants(
    template: ProceduralTaskTemplate,
    *,
    count: int = 100,
    base_seed: int = 1000,
    split_ratios: tuple[float, float, float] = (0.8, 0.1, 0.1),
    allow_shortfall: bool = False,
) -> list[GeneratedTaskVariant]:
    """Generate ``count`` guaranteed-unique procedural CUA task variants with hash-stable disjoint splits."""
    if count < 0:
        raise ValueError(f"count must be >= 0, got {count!r}")
    if count == 0:
        return []
    r_train, r_val, r_test = split_ratios
    if any(r < 0.0 or not math.isfinite(r) for r in split_ratios):
        raise ValueError(f"split_ratios must be non-negative finite numbers, got {split_ratios!r}")
    if abs((r_train + r_val + r_test) - 1.0) > 1e-6:
        raise ValueError(f"split_ratios must sum to 1.0, got {split_ratios!r}")

    rung_order = ("L1", "L2", "L3", "L4")
    if template.difficulty_rung not in rung_order:
        raise ValueError(
            f"invalid difficulty_rung {template.difficulty_rung!r}; expected one of {rung_order}"
        )
    rung_idx = rung_order.index(template.difficulty_rung)
    perturbations: list[str] = []
    verifiers: list[str] = list(template.verifiers)
    for r in rung_order[: rung_idx + 1]:
        spec = DIFFICULTY_RUNG_SPEC[r]
        for p in spec["perturbations"]:
            if p not in perturbations:
                perturbations.append(p)
        for v in spec["verifiers"]:
            if v not in verifiers:
                verifiers.append(v)

    # Default unique_key_params to the single kind="id" ParamSpace; reject ambiguous multi-ID
    # templates unless unique_key_params explicitly names the primary entity key(s).
    param_names = {p.name for p in template.params}
    id_params = tuple(p.name for p in template.params if p.kind == "id")
    if template.unique_key_params:
        unique_keys = tuple(template.unique_key_params)
    elif len(id_params) == 1:
        unique_keys = id_params
    elif len(id_params) > 1:
        raise ValueError(
            f"ProceduralTaskTemplate {template.template_id!r} has multiple kind='id' params "
            f"{id_params!r}; explicitly set unique_key_params to the primary entity key so "
            "entity IDs cannot leak across train/validation/test splits."
        )
    else:
        raise ValueError(
            "ProceduralTaskTemplate requires unique_key_params or a ParamSpace(kind='id') "
            "to guarantee entity-ID disjointness across train/validation/test splits."
        )
    missing_keys = [k for k in unique_keys if k not in param_names]
    if missing_keys:
        raise ValueError(f"unique_key_params references unknown params: {missing_keys}")
    primary_split_key = unique_keys[0]

    variants: list[GeneratedTaskVariant] = []
    seen_fingerprints: set[str] = set()
    seen_unique_keys: set[str] = set()
    attempt = 0
    max_attempts = max(count * 30, 300)

    while len(variants) < count and attempt < max_attempts:
        idx = len(variants)
        seed = int(base_seed) + attempt * 7919 + 17
        attempt += 1
        rng = random.Random(seed)
        sampled = {p.name: p.sample(rng) for p in template.params}
        sampled["seed"] = seed
        sampled["variant_index"] = idx

        uk = json.dumps([sampled[k] for k in unique_keys], default=str)
        if uk in seen_unique_keys:
            continue
        fp_payload = json.dumps(
            {k: sampled[k] for k in sorted(sampled) if k not in ("seed", "variant_index")},
            sort_keys=True,
            default=str,
        )
        fp = hashlib.sha256(fp_payload.encode("utf-8")).hexdigest()[:16]
        if fp in seen_fingerprints:
            continue
        seen_unique_keys.add(uk)
        seen_fingerprints.add(fp)

        split = _stable_split_for_key(f"{primary_split_key}={sampled[primary_split_key]}", split_ratios)
        start_url = _safe_render_str(template.start_url_template, sampled)
        prompt = _safe_render_str(template.prompt_template, sampled)
        rendered_verifiers = [_render_obj(spec, sampled) for spec in template.verifier_spec_templates]
        rendered_milestones = [_render_obj(ms, sampled) for ms in template.milestone_templates]

        seed_rows = (
            template.seed_row_builder(sampled, rng) if callable(template.seed_row_builder) else {}
        )
        collaterals = ScenarioCollaterals(seed_rows=seed_rows)
        if callable(template.collateral_builder):
            raw_col = template.collateral_builder(sampled, rng)
            if isinstance(raw_col, ScenarioCollaterals):
                collaterals = raw_col
                if not seed_rows and raw_col.seed_rows:
                    seed_rows = raw_col.seed_rows
            elif isinstance(raw_col, Mapping):
                merged_seed = dict(raw_col.get("seed_rows") or seed_rows)
                collaterals = ScenarioCollaterals(
                    seed_rows=merged_seed,
                    workspace_files=dict(raw_col.get("workspace_files") or {}),
                    download_files=dict(raw_col.get("download_files") or {}),
                    storage_state=dict(raw_col.get("storage_state") or {}),
                )
                seed_rows = merged_seed

        ipt_seed = rng.randrange(1, 2**31 - 1) if "isomorphic_ui" in perturbations else None

        surface_task = SurfaceTask(
            category=template.category,  # type: ignore[arg-type]
            start_url=start_url,
            operator_role=template.operator_role,
            auth_state=template.auth_state,  # type: ignore[arg-type]
            perturbations=perturbations,  # type: ignore[arg-type]
            verifiers=verifiers,  # type: ignore[arg-type]
            verifier_specs=rendered_verifiers,
            milestones=rendered_milestones,
            ipt_seed=ipt_seed,
            difficulty_rung=template.difficulty_rung,  # type: ignore[arg-type]
            compiled_from=template.template_id,
        )
        variants.append(
            GeneratedTaskVariant(
                variant_id=f"{template.template_id}_{split}_{fp[:8]}",
                template_id=template.template_id,
                seed=seed,
                split=split,
                params=sampled,
                prompt=prompt,
                surface_task=surface_task,
                seed_rows=seed_rows,
                collaterals=collaterals,
                fingerprint=fp,
            )
        )

    if len(variants) < count and not allow_shortfall:
        raise ValueError(
            f"key space exhausted for template {template.template_id!r}: requested {count} unique "
            f"variants but only generated {len(variants)} after {attempt} attempts"
        )
    return variants


# --- Automated pass@k Solvability Filtering Pipeline ------------------------------------------


@dataclass(frozen=True)
class TaskSolvabilityStats:
    task_id: str
    k: int
    passed: int
    failed: int
    ungraded: int
    pass_rate: float
    disposition: str  # "kept" | "dropped_impossible" | "dropped_too_hard" | "dropped_trivial" | "dropped_ungraded"
    rewards: tuple[float | None, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "k": self.k,
            "passed": self.passed,
            "failed": self.failed,
            "ungraded": self.ungraded,
            "pass_rate": round(self.pass_rate, 4),
            "disposition": self.disposition,
            "rewards": list(self.rewards),
        }


@dataclass(frozen=True)
class PassAtKReport:
    k: int
    min_pass_rate: float
    max_pass_rate: float
    kept_ids: tuple[str, ...]
    dropped_impossible_ids: tuple[str, ...]
    dropped_too_hard_ids: tuple[str, ...]
    dropped_trivial_ids: tuple[str, ...]
    dropped_ungraded_ids: tuple[str, ...]
    stats: tuple[TaskSolvabilityStats, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "alk.pass-at-k-filter.v1",
            "k": self.k,
            "min_pass_rate": self.min_pass_rate,
            "max_pass_rate": self.max_pass_rate,
            "total_evaluated": len(self.stats),
            "kept_count": len(self.kept_ids),
            "dropped_impossible_count": len(self.dropped_impossible_ids),
            "dropped_too_hard_count": len(self.dropped_too_hard_ids),
            "dropped_trivial_count": len(self.dropped_trivial_ids),
            "dropped_ungraded_count": len(self.dropped_ungraded_ids),
            "kept_ids": list(self.kept_ids),
            "dropped_impossible_ids": list(self.dropped_impossible_ids),
            "dropped_too_hard_ids": list(self.dropped_too_hard_ids),
            "dropped_trivial_ids": list(self.dropped_trivial_ids),
            "dropped_ungraded_ids": list(self.dropped_ungraded_ids),
            "stats": [s.to_dict() for s in self.stats],
        }


def filter_by_pass_at_k(
    tasks: Sequence[Any],
    rollout_fn: Callable[[Any, int], float | None],
    *,
    k: int = 4,
    min_pass_rate: float = 0.05,
    max_pass_rate: float = 0.95,
    pass_threshold: float = 0.99,
    max_ungraded_ratio: float = 0.0,
) -> PassAtKReport:
    """Filter RL candidate tasks via ``pass@k`` rollouts to drop impossible, trivial, and unreliable tasks."""
    if k < 1:
        raise ValueError("k must be >= 1")
    if not (0.0 <= max_ungraded_ratio <= 1.0):
        raise ValueError("max_ungraded_ratio must be in [0.0, 1.0]")

    kept: list[str] = []
    impossible: list[str] = []
    too_hard: list[str] = []
    trivial: list[str] = []
    ungraded_ids: list[str] = []
    all_stats: list[TaskSolvabilityStats] = []

    for task in tasks:
        tid = str(
            getattr(task, "variant_id", None)
            or getattr(task, "task_id", None)
            or getattr(task, "scenario_key", None)
            or task
        )
        rewards: list[float | None] = []
        passed = 0
        failed = 0
        ungraded = 0
        for trial_idx in range(k):
            try:
                raw_rew = rollout_fn(task, trial_idx)
            except Exception:  # noqa: BLE001
                raw_rew = None
            rew_f: float | None = None
            if raw_rew is not None and not isinstance(raw_rew, bool):
                try:
                    cand = float(raw_rew)
                    if math.isfinite(cand):
                        rew_f = cand
                except (TypeError, ValueError):
                    rew_f = None
            rewards.append(rew_f)
            if rew_f is None:
                ungraded += 1
            elif rew_f >= pass_threshold:
                passed += 1
            else:
                failed += 1

        graded = passed + failed
        if graded == 0 or (ungraded / float(k)) > max_ungraded_ratio:
            rate = 0.0
            disposition = "dropped_ungraded"
            ungraded_ids.append(tid)
        else:
            rate = passed / float(graded)
            if passed == 0:
                disposition = "dropped_impossible"
                impossible.append(tid)
            elif rate < min_pass_rate:
                disposition = "dropped_too_hard"
                too_hard.append(tid)
            elif rate > max_pass_rate:
                disposition = "dropped_trivial"
                trivial.append(tid)
            else:
                disposition = "kept"
                kept.append(tid)
        all_stats.append(
            TaskSolvabilityStats(
                task_id=tid,
                k=k,
                passed=passed,
                failed=failed,
                ungraded=ungraded,
                pass_rate=rate,
                disposition=disposition,
                rewards=tuple(rewards),
            )
        )

    return PassAtKReport(
        k=k,
        min_pass_rate=min_pass_rate,
        max_pass_rate=max_pass_rate,
        kept_ids=tuple(kept),
        dropped_impossible_ids=tuple(impossible),
        dropped_too_hard_ids=tuple(too_hard),
        dropped_trivial_ids=tuple(trivial),
        dropped_ungraded_ids=tuple(ungraded_ids),
        stats=tuple(all_stats),
    )
