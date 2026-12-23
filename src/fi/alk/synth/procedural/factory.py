"""Procedural environment factory and shared types for ALK synthetic simulations."""

from __future__ import annotations

import hashlib
import hmac
import inspect
import json
import math
import secrets
import shutil
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ...bench.tau_world_sealing import unpack_executable_benchmark_release
from ...harness.corpora.manifest import canonical_json_bytes
from ..materialize import (
    MaterializationResult,
    ProceduralTaskMaterializationSpec,
    compute_materialization_digest,
)
from ..quality import QualityStats
from ..rows import VALID_SPLITS, plan_doc_splits
from ..seal import seal_procedural_bundle
from ..spec import SynthDifficulty, SynthSpec

DIFFICULTY_TIERS: tuple[str, ...] = ("easy", "medium", "hard")
VALID_DIFFICULTIES: frozenset[str] = frozenset({"easy", "medium", "hard", "mixed"})
SUPPORTED_PROCEDURAL_DOMAINS: frozenset[str] = frozenset(
    {"portsim", "airops", "wordle", "cards", "card_arithmetic"}
)
PROCEDURAL_DOMAIN_PARAMETERS: dict[str, frozenset[str]] = {
    "portsim": frozenset(
        {
            "quays",
            "quay",
            "vessels",
            "congestion",
            "storm_windows",
            "urgent_cargo",
            "time_limit",
            "workers",
        }
    ),
    "airops": frozenset(
        {
            "capacity_drop",
            "delay_scale",
            "time_limit",
            "step",
        }
    ),
    "wordle": frozenset(
        {
            "target_word",
        }
    ),
    "cards": frozenset(
        {
            "level",
            "n_cards",
            "solver_time_limit",
        }
    ),
    "card_arithmetic": frozenset(
        {
            "level",
            "n_cards",
            "solver_time_limit",
        }
    ),
}
PROCEDURAL_SPLIT_RULE = "synthetic-procedural-split-v1"
PROCEDURAL_UPSTREAM_REVISION = "alk-synth-procedural-v1"
_MIN_SEAL_SECRET_BYTES = 16
_PORTSIM_URGENT_LOCK = threading.Lock()
_VALID_PROCEDURAL_VERIFIER_IDS: frozenset[str] = frozenset(
    {
        "portsim_berth.v1",
        "airops_recovery.v1",
        "wordle_exact.v1",
        "card_arithmetic.v1",
    }
)


def resolve_seal_secret(seal_secret: bytes | str | None = None) -> bytes:
    """Return a cryptographic per-seal secret (fresh 32 random bytes when omitted).

    Pass an explicit ``bytes`` (or hex ``str``) of at least 16 bytes for deterministic
    reproducibility tests; omit it for production seals so every build mixes fresh
    CSPRNG entropy into content generation and split assignment.
    """
    if seal_secret is None:
        return secrets.token_bytes(32)
    if isinstance(seal_secret, str):
        raw = bytes.fromhex(seal_secret)
    elif isinstance(seal_secret, (bytes, bytearray)):
        raw = bytes(seal_secret)
    else:
        raise TypeError(
            f"seal_secret must be bytes, hex str, or None; got {type(seal_secret).__name__}"
        )
    if len(raw) < _MIN_SEAL_SECRET_BYTES:
        raise ValueError(
            f"seal_secret must be at least {_MIN_SEAL_SECRET_BYTES} bytes, got {len(raw)}"
        )
    return raw


@dataclass
class ProceduralBatch:
    """In-memory batch of deterministically generated and verified procedural tasks."""

    domain: str
    benchmark_id: str
    seed: int
    difficulty: SynthDifficulty
    splits: tuple[float, float, float]
    tasks: list[Any]
    task_ids: list[str]
    split_by_task_id: dict[str, str]
    tier_by_task_id: dict[str, str]
    split_counts: dict[str, int]
    tier_counts: dict[str, int]
    difficulty_curve: dict[str, dict[str, Any]]
    proofs: dict[str, Any]
    quality_stats: QualityStats
    _runner_factory: Callable[[], Any] = field(repr=False)
    timing: dict[str, Any] = field(default_factory=dict)

    def build_runner(self) -> Any:
        """Instantiate the underlying ALK runner loaded with this batch."""
        return self._runner_factory()

    def seal_release_bundle(
        self,
        out_dir: str | Path,
        *,
        upstream_revision: str | None = None,
        extra_proofs: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Seal this batch via its native ALK runner (preserving INV-2 archive isolation)."""
        merged_proofs: dict[str, Any] = {}
        if extra_proofs:
            merged_proofs.update(extra_proofs)
        merged_proofs.update(self.proofs)
        runner = self.build_runner()
        try:
            return seal_procedural_bundle(
                runner,
                out_dir,
                proofs=merged_proofs,
                upstream_revision=upstream_revision or PROCEDURAL_UPSTREAM_REVISION,
            )
        finally:
            close_fn = getattr(runner, "close", None)
            if callable(close_fn):
                close_fn()


@dataclass(frozen=True)
class ProceduralSealResult:
    """Result returned by :func:`build_procedural_env`."""

    domain: str
    spec_digest: str
    out_dir: Path
    environment_dir: Path
    suite_dir: Path
    proofs_path: Path
    environment_release: Path
    suite_release: Path
    environment_release_digest: str
    suite_release_digest: str
    world_runtime: str
    split_counts: dict[str, int]
    difficulty_curve: dict[str, dict[str, Any]]
    proofs: dict[str, Any]
    batch: ProceduralBatch
    timing_path: Path | None = None


def derive_seed(
    base_seed: int,
    *parts: object,
    seal_secret: bytes | None = None,
) -> int:
    """Derive a deterministic 64-bit integer seed from ``base_seed``, ``parts``, and optional ``seal_secret``."""
    payload = canonical_json_bytes([int(base_seed), *[str(p) for p in parts]])
    if seal_secret is not None:
        digest = hmac.new(seal_secret, payload, hashlib.sha256).digest()
        return int.from_bytes(digest[:8], "big")
    return int(hashlib.sha256(payload).hexdigest()[:16], 16)


def normalize_difficulty(difficulty: str) -> SynthDifficulty:
    """Validate and normalize a procedural difficulty tier or ``mixed``."""
    cleaned = str(difficulty or "").strip().lower()
    if cleaned not in VALID_DIFFICULTIES:
        raise ValueError(
            f"invalid difficulty {difficulty!r}; expected one of {sorted(VALID_DIFFICULTIES)}"
        )
    return cleaned  # type: ignore[return-value]


def validate_count_and_splits(
    count: int, splits: Sequence[float]
) -> tuple[float, float, float]:
    """Validate task count and ``(train, validation, test)`` split fractions."""
    if isinstance(count, bool) or not isinstance(count, int) or count < 1:
        raise ValueError(f"count must be a positive integer, got {count!r}")
    if len(splits) != 3:
        raise ValueError("splits must be a 3-tuple of (train, validation, test)")
    train, val, test = (float(splits[0]), float(splits[1]), float(splits[2]))
    if not all(math.isfinite(x) for x in (train, val, test)):
        raise ValueError("splits values must be finite numbers")
    if train <= 0.0 or test <= 0.0 or val < 0.0:
        raise ValueError("splits require train > 0, test > 0, and validation >= 0")
    if any(x > 1.0 for x in (train, val, test)):
        raise ValueError("each split ratio must be <= 1.0")
    total = train + val + test
    if abs(total - 1.0) > 1e-6:
        raise ValueError(f"splits must sum to 1.0 (got {total:.6f})")
    return (train, val, test)


def plan_tier_sequence(count: int, difficulty: str) -> list[str]:
    """Return a deterministic list of per-task difficulty tiers of length ``count``."""
    eff = normalize_difficulty(difficulty)
    if eff != "mixed":
        return [eff] * count
    return [DIFFICULTY_TIERS[i % len(DIFFICULTY_TIERS)] for i in range(count)]


def plan_procedural_splits(
    task_ids: Sequence[str],
    splits: tuple[float, float, float],
    *,
    seed: int,
    seal_secret: bytes | None = None,
) -> dict[str, str]:
    """Deterministically partition unique ``task_ids`` into disjoint train/validation/test splits."""
    effective_seed = (
        derive_seed(seed, "split", PROCEDURAL_SPLIT_RULE, seal_secret=seal_secret)
        if seal_secret is not None
        else seed
    )
    mapping = plan_doc_splits(
        task_ids,
        splits,
        seed=effective_seed,
        rule=PROCEDURAL_SPLIT_RULE,
    )
    for tid, sp in mapping.items():
        if sp not in VALID_SPLITS:
            raise ValueError(f"invalid assigned split {sp!r} for task {tid!r}")
    return mapping


def count_splits(split_map: Mapping[str, str]) -> dict[str, int]:
    """Count tasks per canonical split in fixed key order."""
    counts = {"train": 0, "validation": 0, "test": 0}
    for sp in split_map.values():
        if sp in counts:
            counts[sp] += 1
    return counts


def count_tiers(tier_map: Mapping[str, str]) -> dict[str, int]:
    """Count tasks per difficulty tier in fixed key order."""
    counts = {"easy": 0, "medium": 0, "hard": 0}
    for tier in tier_map.values():
        if tier in counts:
            counts[tier] += 1
    return counts


def _extract_extra_kwargs(
    extra: Mapping[str, Any], allowed: Sequence[str]
) -> dict[str, Any]:
    return {k: extra[k] for k in allowed if k in extra and extra[k] is not None}


def build_procedural_env(
    spec: SynthSpec,
    out_dir: str | Path,
    *,
    seal_secret: bytes | str | None = None,
) -> ProceduralSealResult:
    """Generate, solver-verify, and INV-2-seal a procedural simulation environment.

    Dispatches ``spec.domain`` across ``portsim``, ``airops``, ``wordle``, ``cards``,
    and ``card_arithmetic``, writing:
    * ``out_dir/environment_release.tar.gz`` and unpacked ``out_dir/environment/``
    * ``out_dir/suite_release.tar.gz`` and unpacked ``out_dir/suite/``
    * ``out_dir/proofs.json`` (held-out: spec digest, ``seal_secret_hex``, difficulty curve,
      solver statuses, split counts; NEVER inside ``environment_release.tar.gz``)
    * ``out_dir/timing.json`` (unhashed wall-clock telemetry, outside sealed digests)
    """
    if spec.modality != "procedural_sim":
        raise ValueError(
            f"build_procedural_env requires spec.modality='procedural_sim', "
            f"got {spec.modality!r}"
        )

    domain_key = spec.domain.strip().lower()
    if domain_key not in SUPPORTED_PROCEDURAL_DOMAINS:
        raise ValueError(
            f"unsupported procedural_sim domain {spec.domain!r}; "
            f"expected one of {sorted(SUPPORTED_PROCEDURAL_DOMAINS)}"
        )

    eff_secret = resolve_seal_secret(seal_secret)
    extra = dict(spec.extra)
    if domain_key == "portsim":
        from . import portsim as portsim_mod  # noqa: PLC0415

        gen_fn = portsim_mod.generate_portsim_tasks
        portsim_kwargs = _extract_extra_kwargs(
            extra,
            (
                "quays",
                "vessels",
                "congestion",
                "storm_windows",
                "urgent_cargo",
                "time_limit",
                "workers",
            ),
        )
        sig_params = inspect.signature(gen_fn).parameters
        accepts_urgent = "urgent_cargo" in sig_params or any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in sig_params.values()
        )
        if "urgent_cargo" in portsim_kwargs and not accepts_urgent:
            urgent_flag = bool(portsim_kwargs.pop("urgent_cargo"))
            if urgent_flag:
                with _PORTSIM_URGENT_LOCK:
                    orig_builder = portsim_mod.build_procedural_portsim_task

                    def _urgent_builder(*args: Any, **kwargs: Any) -> Any:
                        built = orig_builder(*args, **kwargs)
                        if built.ships:
                            built.ships[0].weight = max(int(built.ships[0].weight), 4)
                        return built

                    portsim_mod.build_procedural_portsim_task = _urgent_builder  # type: ignore[assignment]
                    try:
                        batch = gen_fn(
                            spec.count,
                            seed=spec.seed,
                            difficulty=spec.difficulty,
                            splits=spec.splits,
                            seal_secret=eff_secret,
                            **portsim_kwargs,
                        )
                    finally:
                        portsim_mod.build_procedural_portsim_task = orig_builder  # type: ignore[assignment]
            else:
                batch = gen_fn(
                    spec.count,
                    seed=spec.seed,
                    difficulty=spec.difficulty,
                    splits=spec.splits,
                    seal_secret=eff_secret,
                    **portsim_kwargs,
                )
        else:
            batch = gen_fn(
                spec.count,
                seed=spec.seed,
                difficulty=spec.difficulty,
                splits=spec.splits,
                seal_secret=eff_secret,
                **portsim_kwargs,
            )
    elif domain_key == "airops":
        from .airops import generate_airops_tasks  # noqa: PLC0415

        batch = generate_airops_tasks(
            spec.count,
            seed=spec.seed,
            difficulty=spec.difficulty,
            splits=spec.splits,
            seal_secret=eff_secret,
            **_extract_extra_kwargs(
                extra,
                ("capacity_drop", "delay_scale", "time_limit", "step"),
            ),
        )
    elif domain_key == "wordle":
        from .wordle import generate_wordle_tasks  # noqa: PLC0415

        batch = generate_wordle_tasks(
            spec.count,
            seed=spec.seed,
            difficulty=spec.difficulty,
            splits=spec.splits,
            seal_secret=eff_secret,
            **_extract_extra_kwargs(extra, ("reward_shape",)),
        )
    else:
        from .cards import generate_card_tasks  # noqa: PLC0415

        batch = generate_card_tasks(
            spec.count,
            seed=spec.seed,
            difficulty=spec.difficulty,
            splits=spec.splits,
            seal_secret=eff_secret,
            **_extract_extra_kwargs(
                extra, ("n_cards", "reward_shape", "solver_time_limit")
            ),
        )

    out_path = Path(out_dir).expanduser().resolve()
    out_path.mkdir(parents=True, exist_ok=True)

    sealed = batch.seal_release_bundle(
        out_path,
        upstream_revision=PROCEDURAL_UPSTREAM_REVISION,
        extra_proofs={
            "spec_digest": spec.spec_digest,
            "spec": spec.model_dump(mode="json"),
        },
    )

    env_tar = Path(sealed["environment_release"])
    suite_tar = Path(sealed["suite_release"])
    env_dir = out_path / "environment"
    suite_dir = out_path / "suite"
    for target_dir, archive_path in ((env_dir, env_tar), (suite_dir, suite_tar)):
        if target_dir.exists():
            shutil.rmtree(target_dir)
        unpack_executable_benchmark_release(archive_path, target_dir)

    proofs_payload: dict[str, Any] = {
        "schema_version": "futureagi.procedural-proofs.v1",
        "spec_digest": spec.spec_digest,
        "spec": spec.model_dump(mode="json"),
        "seal_secret_hex": eff_secret.hex(),
        "domain": batch.domain,
        "benchmark_id": batch.benchmark_id,
        "world_runtime": str(sealed["world_runtime"]),
        "environment_release_digest": str(sealed["environment_release_digest"]),
        "suite_release_digest": str(sealed["suite_release_digest"]),
        "total_tasks": len(batch.task_ids),
        "split_counts": dict(batch.split_counts),
        "tier_counts": dict(batch.tier_counts),
        "difficulty_curve": dict(batch.difficulty_curve),
        "solver_statuses": dict(batch.proofs.get("solver_statuses") or {}),
        "quality_stats": batch.quality_stats.to_dict(),
        "domain_proofs": dict(batch.proofs),
    }
    proofs_path = out_path / "proofs.json"
    proofs_path.write_text(
        json.dumps(proofs_payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    timing_path: Path | None = None
    if batch.timing:
        timing_path = out_path / "timing.json"
        timing_path.write_text(
            json.dumps(
                {"domain": batch.domain, "timing": dict(batch.timing)},
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )

    return ProceduralSealResult(
        domain=batch.domain,
        spec_digest=spec.spec_digest,
        out_dir=out_path,
        environment_dir=env_dir,
        suite_dir=suite_dir,
        proofs_path=proofs_path,
        environment_release=env_tar,
        suite_release=suite_tar,
        environment_release_digest=str(sealed["environment_release_digest"]),
        suite_release_digest=str(sealed["suite_release_digest"]),
        world_runtime=str(sealed["world_runtime"]),
        split_counts=dict(batch.split_counts),
        difficulty_curve=dict(batch.difficulty_curve),
        proofs=proofs_payload,
        batch=batch,
        timing_path=timing_path,
    )


def _validate_procedural_materialization_gate(
    *,
    domain: str,
    prompt: Any,
    verifier_id: Any,
    ground_truth: Mapping[str, Any],
) -> dict[str, Any]:
    """Run real structural validation checks on a materialized procedural task."""
    reasons: list[str] = []

    if not isinstance(prompt, str) or not prompt.strip():
        reasons.append("empty_prompt")

    if not isinstance(verifier_id, str) or verifier_id not in _VALID_PROCEDURAL_VERIFIER_IDS:
        reasons.append("invalid_verifier_id")

    if not isinstance(ground_truth, Mapping) or ground_truth.get("verifier_id") != verifier_id:
        reasons.append("ground_truth_verifier_mismatch")

    norm_domain = str(domain or "").strip().lower()
    if norm_domain in ("cards", "card_arithmetic"):
        cards = ground_truth.get("cards")
        target = ground_truth.get("target")
        solution = ground_truth.get("solution")
        if (
            not isinstance(cards, Sequence)
            or isinstance(cards, (str, bytes))
            or len(cards) < 2
            or not all(
                isinstance(c, Mapping)
                and isinstance(c.get("rank"), int)
                and not isinstance(c.get("rank"), bool)
                for c in cards
            )
        ):
            reasons.append("invalid_cards")
        if not isinstance(target, int) or isinstance(target, bool):
            reasons.append("invalid_target")
        if not isinstance(solution, str) or not solution.strip():
            reasons.append("missing_solution")
    elif norm_domain == "wordle":
        target_word = ground_truth.get("target_word")
        ans_hash = ground_truth.get("answer_sha256")
        if not isinstance(target_word, str) or len(target_word) != 5 or not target_word.isalpha():
            reasons.append("invalid_target_word")
        elif hashlib.sha256(target_word.lower().encode("utf-8")).hexdigest() != ans_hash:
            reasons.append("answer_sha256_mismatch")
    elif norm_domain == "portsim":
        opt_cost = ground_truth.get("optimal_cost")
        if (
            isinstance(opt_cost, bool)
            or not isinstance(opt_cost, (int, float))
            or not math.isfinite(float(opt_cost))
            or float(opt_cost) < 0.0
        ):
            reasons.append("invalid_optimal_cost")
        if not isinstance(ground_truth.get("world_init"), Mapping) or not ground_truth.get("world_init"):
            reasons.append("missing_world_init")
        if not isinstance(ground_truth.get("verifier_payload"), Mapping) or not ground_truth.get("verifier_payload"):
            reasons.append("missing_verifier_payload")
        if not isinstance(ground_truth.get("optimal_plan"), Sequence) or not ground_truth.get("optimal_plan"):
            reasons.append("missing_optimal_plan")
    elif norm_domain == "airops":
        anchor = ground_truth.get("anchor_cost")
        floor = ground_truth.get("floor_cost")
        for key_name, val in (("anchor_cost", anchor), ("floor_cost", floor)):
            if (
                isinstance(val, bool)
                or not isinstance(val, (int, float))
                or not math.isfinite(float(val))
                or float(val) < 0.0
            ):
                reasons.append(f"invalid_{key_name}")
        if not isinstance(ground_truth.get("world_init"), Mapping) or not ground_truth.get("world_init"):
            reasons.append("missing_world_init")
        if not isinstance(ground_truth.get("verifier_payload"), Mapping) or not ground_truth.get("verifier_payload"):
            reasons.append("missing_verifier_payload")

    passed = len(reasons) == 0
    return {
        "gate": "procedural_structure_validation",
        "passed": passed,
        "reason": None if passed else ",".join(reasons),
        "metrics": {
            "domain": norm_domain,
            "verifier_id": str(verifier_id or ""),
            "check_failures": len(reasons),
        },
    }


def materialize_task(
    spec: ProceduralTaskMaterializationSpec | Mapping[str, Any],
    *,
    seed: int,
    split: str = "train",
) -> MaterializationResult:
    """Materialize a single certified procedural task (portsim, airops, wordle, or cards).

    Produces a deterministic task instance, runs the domain's exact solver/certificate
    verifier (CP-SAT / HiGHS / greedy Wordle / rational Cards solver), and returns a
    :class:`MaterializationResult` with ``media_kind='none'`` and ``sha256:...`` digest.
    """
    parsed = (
        spec
        if isinstance(spec, ProceduralTaskMaterializationSpec)
        else ProceduralTaskMaterializationSpec.model_validate(spec)
    )
    eff_split = str(split or "train").strip().lower() or "train"
    if eff_split in ("val", "dev"):
        eff_split = "validation"

    domain = parsed.domain
    tier = (
        ("easy", "medium", "hard")[int(seed) % 3]
        if parsed.difficulty_tier == "mixed"
        else parsed.difficulty_tier
    )
    params = dict(parsed.parameters or {})
    allowed_params = PROCEDURAL_DOMAIN_PARAMETERS.get(domain)
    if allowed_params is None:
        raise ValueError(
            f"unsupported procedural_sim domain {domain!r}; "
            f"expected one of {sorted(PROCEDURAL_DOMAIN_PARAMETERS)}"
        )
    unknown_params = sorted(k for k in params if k not in allowed_params)
    if unknown_params:
        raise ValueError(
            f"unknown procedural_sim parameter(s) for domain {domain!r}: "
            f"{', '.join(unknown_params)} (allowed: {', '.join(sorted(allowed_params))})"
        )
    task_id = parsed.task_id or f"{domain}-{tier}-{int(seed) & 0xFFFFFFFF:08x}"

    if domain == "portsim":
        from ...bench.runners.discrete_event import portsim_pack_entry_to_task_pair  # noqa: PLC0415
        from ...bench.sealers.berth_solver import QUAYS, unavoidable_cost  # noqa: PLC0415
        from .portsim import (  # noqa: PLC0415
            _solve_portsim_task,
            build_procedural_portsim_task,
            replay_portsim_plan_in_world,
        )

        quay_param = params.get("quays", params.get("quay"))
        if isinstance(quay_param, str):
            quay_code = quay_param.strip().upper()
        elif isinstance(quay_param, Sequence) and quay_param:
            quay_code = str(quay_param[0]).strip().upper()
        else:
            quay_list = sorted(QUAYS.keys())
            quay_code = quay_list[int(seed) % len(quay_list)]

        vessels = params.get("vessels")
        congestion = params.get("congestion")
        storm_windows = params.get("storm_windows")
        urgent_cargo = bool(params.get("urgent_cargo", False))
        time_limit = float(params.get("time_limit", 30.0))
        workers = int(params.get("workers", 1))

        task = build_procedural_portsim_task(
            task_id,
            split=eff_split,
            tier=tier,
            task_seed=int(seed),
            quay_code=quay_code,
            week=1 + (int(seed) % 52),
            vessels=vessels,
            congestion=congestion,
            storm_windows=storm_windows,
        )
        if urgent_cargo and task.ships:
            # Elevate priority weight on earliest vessel(s) for urgent medical/priority cargo scenarios.
            task.ships[0].weight = max(int(task.ships[0].weight), 4)

        ref = dict(_solve_portsim_task(task, time_limit=time_limit, workers=workers))
        ref["unavoidable_cost"] = int(unavoidable_cost(task))
        world_init, verifier_payload = portsim_pack_entry_to_task_pair(
            task.to_dict(public=True), reference=ref
        )
        charge, verdict = replay_portsim_plan_in_world(
            world_init, verifier_payload, ref.get("optimal_plan") or ()
        )
        parity_ok = bool(
            ref.get("proven_optimal")
            and charge.get("feasible")
            and abs(float(charge.get("charged_cost", -1.0)) - float(ref["optimal_cost"])) <= 1e-6
            and verdict.get("grading_status") == "graded"
            and verdict.get("passed")
        )
        default_brief = (
            f"PortSim Berth Allocation ({tier}, Quay {quay_code}): schedule {len(task.ships)} vessels "
            f"across discrete berths respecting {len(task.rules.get('no_moves') or ())} storm no-move "
            f"window(s) while minimizing weighted turnaround delay."
        )
        prompt = parsed.prompt or parsed.operational_brief or default_brief
        ground_truth: dict[str, Any] = {
            "task_id": task_id,
            "domain": "portsim",
            "difficulty_tier": tier,
            "proven_optimal": bool(ref.get("proven_optimal")),
            "optimal_cost": float(ref["optimal_cost"]),
            "naive_cost": float(ref["naive_cost"]),
            "unavoidable_cost": int(ref["unavoidable_cost"]),
            "optimal_plan": list(ref.get("optimal_plan") or ()),
            "solver": str(ref.get("solver") or "ortools-cpsat"),
            "world_init": world_init,
            "verifier_payload": verifier_payload,
            "verifier_id": "portsim_berth.v1",
        }
        gate_results = [
            {
                "gate": "cpsat_proven_optimal",
                "passed": bool(ref.get("proven_optimal")),
                "reason": None if ref.get("proven_optimal") else "not_proven_optimal",
                "metrics": {"optimal_cost": ref["optimal_cost"], "naive_cost": ref["naive_cost"]},
            },
            {
                "gate": "portsim_world_replay_parity",
                "passed": parity_ok,
                "reason": None if parity_ok else "world_replay_mismatch",
                "metrics": {"charged_cost": charge.get("charged_cost"), "feasible": charge.get("feasible")},
            },
        ]
        verifier_id = "portsim_berth.v1"
        meta = {
            "domain": "portsim",
            "task_id": task_id,
            "split": eff_split,
            "difficulty_tier": tier,
            "quay": quay_code,
            "vessels": len(task.ships),
            "storm_windows": len(task.rules.get("no_moves") or ()),
            "urgent_cargo": urgent_cargo,
            "seed": int(seed),
        }

    elif domain == "airops":
        from ...bench.runners.discrete_event import airops_pack_entry_to_task_pair  # noqa: PLC0415
        from .airops import (  # noqa: PLC0415
            _deterministic_mip_solution_dict,
            _solve_airops_task,
            airops_world_digest,
            build_procedural_airops_task,
            greedy_airops_objective,
        )

        cap_drop = params.get("capacity_drop")
        delay_scale = params.get("delay_scale")
        time_limit = float(params.get("time_limit", 30.0))
        step = int(params.get("step", 1))
        task = build_procedural_airops_task(
            task_id,
            split=eff_split,
            tier=tier,
            task_seed=int(seed),
            day_index=int(seed) % 365,
            capacity_drop=int(cap_drop) if cap_drop is not None else None,
            delay_scale=float(delay_scale) if delay_scale is not None else None,
        )
        anchor_sol, floor_sol = _solve_airops_task(task, time_limit=time_limit, step=step)
        greedy_obj = greedy_airops_objective(task)
        ref = {
            "anchor_cost": anchor_sol.objective,
            "floor_cost": floor_sol.objective,
            "lower_bound": anchor_sol.bound,
            "proven_optimal": bool(anchor_sol.proven and floor_sol.proven),
            "optimal_deps": dict(anchor_sol.deps),
            "floor_deps": dict(floor_sol.deps),
            "naive_cost": greedy_obj,
            "solver": "highs-mip",
            "anchor_solution": _deterministic_mip_solution_dict(anchor_sol),
            "floor_solution": _deterministic_mip_solution_dict(floor_sol),
        }
        world_init, verifier_payload = airops_pack_entry_to_task_pair(task, reference=ref)
        default_brief = (
            f"AirOps Storm Recovery ({tier}): recover {len(task['flights'])} flights across "
            f"{len(task['tails'])} aircraft tails under airport arrival/departure capacity drops "
            "while minimizing passenger delay and cancellation cost."
        )
        prompt = parsed.prompt or parsed.operational_brief or default_brief
        ground_truth = {
            "task_id": task_id,
            "domain": "airops",
            "difficulty_tier": tier,
            "proven_optimal": bool(anchor_sol.proven and floor_sol.proven),
            "anchor_cost": anchor_sol.objective,
            "floor_cost": floor_sol.objective,
            "naive_cost": greedy_obj,
            "solver": "highs-mip",
            "world_digest": airops_world_digest(task),
            "world_init": world_init,
            "verifier_payload": verifier_payload,
            "verifier_id": "airops_recovery.v1",
        }
        passed_opt = bool(anchor_sol.proven and floor_sol.proven)
        gate_results = [
            {
                "gate": "highs_mip_proven_optimal",
                "passed": passed_opt,
                "reason": None if passed_opt else f"status={anchor_sol.status}/{floor_sol.status}",
                "metrics": {
                    "anchor_cost": anchor_sol.objective,
                    "floor_cost": floor_sol.objective,
                    "naive_cost": greedy_obj,
                },
            }
        ]
        verifier_id = "airops_recovery.v1"
        meta = {
            "domain": "airops",
            "task_id": task_id,
            "split": eff_split,
            "difficulty_tier": tier,
            "flights": len(task["flights"]),
            "tails": len(task["tails"]),
            "seed": int(seed),
        }

    elif domain == "wordle":
        import random as _random  # noqa: PLC0415

        from ...bench.runners.game import WORDLE_MAX_GUESSES, WORDLE_WORD_LENGTH  # noqa: PLC0415
        from .wordle import (  # noqa: PLC0415
            load_enable5_words,
            partition_wordle_tiers,
            solve_wordle_greedy,
            word_difficulty_score,
        )

        vocab = load_enable5_words()
        buckets = partition_wordle_tiers()
        explicit_word = params.get("target_word")
        if explicit_word is not None and str(explicit_word).strip():
            target_word = str(explicit_word).strip().lower()
        else:
            pool = buckets[tier]
            rng = _random.Random(int(seed))
            target_word = str(rng.choice(pool))

        guesses_used, greedy_solved = solve_wordle_greedy(target_word, vocab)
        diff_score = word_difficulty_score(target_word)
        answer_sha256 = hashlib.sha256(target_word.encode("utf-8")).hexdigest()
        default_brief = (
            f"Play Wordle ({tier} tier)! Guess the secret {WORDLE_WORD_LENGTH}-letter English word "
            f"within {WORDLE_MAX_GUESSES} guesses using per-letter feedback."
        )
        prompt = parsed.prompt or parsed.operational_brief or default_brief
        ground_truth = {
            "task_id": task_id,
            "domain": "wordle",
            "difficulty_tier": tier,
            "target_word": target_word,
            "answer_sha256": answer_sha256,
            "difficulty_score": diff_score,
            "greedy_guesses": guesses_used,
            "greedy_solved": greedy_solved,
            "solver": "wordle-greedy-verifier",
            "verifier_id": "wordle_exact.v1",
        }
        valid_word = len(target_word) == WORDLE_WORD_LENGTH and target_word.isalpha()
        gate_results = [
            {
                "gate": "wordle_valid_target",
                "passed": valid_word,
                "reason": None if valid_word else "invalid_wordle_word",
                "metrics": {"difficulty_score": diff_score, "greedy_guesses": guesses_used},
            }
        ]
        verifier_id = "wordle_exact.v1"
        meta = {
            "domain": "wordle",
            "task_id": task_id,
            "split": eff_split,
            "difficulty_tier": tier,
            "seed": int(seed),
        }

    else:  # cards / card_arithmetic
        import random as _random  # noqa: PLC0415

        from ...bench.runners._cards.expr import check, steps, to_text  # noqa: PLC0415
        from ...bench.runners._cards.solver import solve  # noqa: PLC0415
        from ...bench.runners._cards.tasks import make_task  # noqa: PLC0415
        from .cards import CARDS_TIER_TO_LEVELS  # noqa: PLC0415

        level_choices = CARDS_TIER_TO_LEVELS[tier]
        level = str(params.get("level") or level_choices[int(seed) % len(level_choices)])
        n_cards = int(params["n_cards"]) if params.get("n_cards") is not None else None
        # Use unlimited exhaustive search (time_limit=None, matching bench/runners/_cards/tasks.py)
        # by default so identical seeds ALWAYS produce identical cards regardless of CPU load.
        raw_time_limit = params.get("solver_time_limit")
        solver_time_limit: float | None = (
            float(raw_time_limit) if raw_time_limit is not None else None
        )

        solved_raw: dict[str, Any] | None = None
        sol_text = ""
        sol_steps: list[str] = []
        for attempt in range(8):
            rng = _random.Random(int(seed) + attempt)
            try:
                cand = make_task(
                    rng,
                    level=level,
                    n_cards=n_cards,
                    task_id=task_id,
                    time_limit=solver_time_limit,
                )
                card_values = [int(c["rank"]) for c in cand["cards"]]
                target_val = int(cand["target"])
                tree = solve(card_values, target_val, time_limit=solver_time_limit)
                if tree is None:
                    continue
                cand_text = to_text(tree)
                chk = check(cand_text, card_values, target_val)
                if not chk.exact:
                    continue
                solved_raw = cand
                sol_text = cand_text
                sol_steps = list(steps(tree))
                break
            except Exception:
                continue

        if solved_raw is None:
            raise RuntimeError(f"failed to generate solvable card task {task_id!r} (tier={tier}, level={level})")

        cards_public = list(solved_raw["cards"])
        target_val = int(solved_raw["target"])
        card_ranks = [int(c["rank"]) for c in cards_public]
        default_brief = (
            f"Card Arithmetic ({tier}, level={level}): combine every card {card_ranks} exactly once "
            f"using +, -, *, / and parentheses to reach target {target_val}."
        )
        prompt = parsed.prompt or parsed.operational_brief or default_brief
        final_chk = check(sol_text, card_ranks, target_val) if sol_text and card_ranks else None
        card_solution_valid = bool(
            final_chk is not None
            and final_chk.exact
            and len(cards_public) >= 2
            and not isinstance(target_val, bool)
            and bool(sol_text.strip())
        )
        ground_truth = {
            "task_id": task_id,
            "domain": "card_arithmetic",
            "difficulty_tier": tier,
            "level": level,
            "cards": cards_public,
            "target": target_val,
            "solution": sol_text,
            "solution_steps": sol_steps,
            "proven_optimal": card_solution_valid,
            "solver": "card-rational-exact",
            "verifier_id": "card_arithmetic.v1",
        }
        gate_results = [
            {
                "gate": "card_exact_solution",
                "passed": card_solution_valid,
                "reason": None if card_solution_valid else "invalid_card_solution",
                "metrics": {
                    "target": target_val,
                    "n_cards": len(cards_public),
                    "solution_steps": len(sol_steps),
                },
            }
        ]
        verifier_id = "card_arithmetic.v1"
        meta = {
            "domain": "card_arithmetic",
            "task_id": task_id,
            "split": eff_split,
            "difficulty_tier": tier,
            "level": level,
            "seed": int(seed),
        }

    gate_results.append(
        _validate_procedural_materialization_gate(
            domain=domain,
            prompt=prompt,
            verifier_id=verifier_id,
            ground_truth=ground_truth,
        )
    )
    all_passed = all(bool(g["passed"]) for g in gate_results)
    digest = compute_materialization_digest(
        media_kind="none",
        media_mime=None,
        media_bytes=None,
        sample_rate=None,
        ground_truth=ground_truth,
        prompt=prompt,
        verifier_id=verifier_id,
    )
    return MaterializationResult(
        media_kind="none",
        media_mime=None,
        media_bytes=None,
        sample_rate=None,
        ground_truth=ground_truth,
        prompt=prompt,
        verifier_id=verifier_id,
        quality={"passed": all_passed, "gate_results": gate_results},
        digest=digest,
        metadata=meta,
    )


__all__ = [
    "DIFFICULTY_TIERS",
    "PROCEDURAL_DOMAIN_PARAMETERS",
    "PROCEDURAL_SPLIT_RULE",
    "PROCEDURAL_UPSTREAM_REVISION",
    "SUPPORTED_PROCEDURAL_DOMAINS",
    "VALID_DIFFICULTIES",
    "ProceduralBatch",
    "ProceduralSealResult",
    "build_procedural_env",
    "count_splits",
    "count_tiers",
    "derive_seed",
    "materialize_task",
    "normalize_difficulty",
    "plan_procedural_splits",
    "plan_tier_sequence",
    "resolve_seal_secret",
    "validate_count_and_splits",
]
