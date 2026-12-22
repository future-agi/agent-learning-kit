"""Procedural environment factory and shared types for ALK synthetic simulations."""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import secrets
import shutil
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ...bench.tau_world_sealing import unpack_executable_benchmark_release
from ...harness.corpora.manifest import canonical_json_bytes
from ..quality import QualityStats
from ..rows import VALID_SPLITS, plan_doc_splits
from ..seal import seal_procedural_bundle
from ..spec import SynthDifficulty, SynthSpec

DIFFICULTY_TIERS: tuple[str, ...] = ("easy", "medium", "hard")
VALID_DIFFICULTIES: frozenset[str] = frozenset({"easy", "medium", "hard", "mixed"})
SUPPORTED_PROCEDURAL_DOMAINS: frozenset[str] = frozenset(
    {"portsim", "airops", "wordle", "cards", "card_arithmetic"}
)
PROCEDURAL_SPLIT_RULE = "synthetic-procedural-split-v1"
PROCEDURAL_UPSTREAM_REVISION = "alk-synth-procedural-v1"
_MIN_SEAL_SECRET_BYTES = 16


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
        from .portsim import generate_portsim_tasks  # noqa: PLC0415

        batch = generate_portsim_tasks(
            spec.count,
            seed=spec.seed,
            difficulty=spec.difficulty,
            splits=spec.splits,
            seal_secret=eff_secret,
            **_extract_extra_kwargs(
                extra,
                ("quays", "vessels", "congestion", "storm_windows", "time_limit", "workers"),
            ),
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


__all__ = [
    "DIFFICULTY_TIERS",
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
    "normalize_difficulty",
    "plan_procedural_splits",
    "plan_tier_sequence",
    "resolve_seal_secret",
    "validate_count_and_splits",
]
