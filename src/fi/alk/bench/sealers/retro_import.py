"""RetroEnv (``LiteFold/RetroEnv``) snapshot importer and fail-closed sealer (C10).

Imports the published ``LiteFold/RetroEnv`` / ``LiteFold/RetroEnv-Curated`` data layout
under ``CC-BY-4.0`` (derived from PaRoutes v2 Zenodo 7341155 and Lowe's USPTO CC0-1.0
reactions) into Future AGI's sealed ``RetroSynthesisRunner`` bundle format.

Legal boundary:
    ``09-retroenv`` has no separate code license, so this module is an original
    Future AGI implementation that reads only the published data schemas/formats
    (JSON/JSONL/SMI) and never copies upstream code.

CLI usage::

    python -m fi.alk.bench.sealers.retro_import \\
        --release /path/to/LiteFold-RetroEnv \\
        --out dist/retro_env/ \\
        --strict-counts
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .._errors import BenchError
from ..runners.retro import (
    MIN_TEMPLATE_COUNT,
    ReactionRecord,
    RetroSynthesisRunner,
    _RetroTaskDefinition,
    canonical_smiles,
    free_key,
    rdkit_version,
    require_rdkit,
)

# Exact published LiteFold/RetroEnv & LiteFold/RetroEnv-Curated release counts (plan §4.7).
EXPECTED_TRAIN_VISIBLE_REACTIONS = 177_822
EXPECTED_TOTAL_REACTIONS = 343_665
EXPECTED_STOCK_MOLECULES = 102_915
EXPECTED_TEMPLATES = 28_619
EXPECTED_CURATED_SPLITS: Mapping[str, int] = {
    "train": 13_200,
    "validation": 150,
    "test": 150,
    "heldout": 300,
}
EXPECTED_CURATED_EVAL_TOTAL = 600  # validation (150) + test (150) + heldout (300)
EXPECTED_SOURCE_TOTAL = 78_505
EXPECTED_SOURCE_SPLITS: Mapping[str, int] = {
    "train": 75_224,
    "test_hard": 1_119,
    "test_id": 1_083,
    "dev": 1_079,
}

RETRO_DATA_LICENSE = "CC-BY-4.0"

ATTRIBUTION_TEMPLATE = """# Attribution & Data Disclaimers — RetroEnv

## Data License
- **Dataset:** `LiteFold/RetroEnv` and `LiteFold/RetroEnv-Curated`
- **License:** `CC-BY-4.0` (Creative Commons Attribution 4.0 International)
- **Code/Data Provenance Boundary:** This sealed bundle imports only the published RetroEnv
  data files under `CC-BY-4.0`. The Future AGI runner and sealer implementation are original
  ALK code; no source code from `09-retroenv` is redistributed here.

## Upstream Data Sources
1. **PaRoutes v2 Benchmark** (`CC-BY-4.0`):
   Genheden, S., & Bjerrum, E. J. (2022). *PaRoutes: towards a framework for benchmarking
   retrosynthesis route predictions*, *Digital Discovery*, 1, 527–539.
   Zenodo record: https://zenodo.org/records/7341155 (record `7341155`).
2. **Lowe's USPTO Chemical Reactions (1976–Sep 2016)** (`CC0-1.0`):
   Daniel M. Lowe, *Chemical reactions from US patents (1976–Sep2016)*,
   https://doi.org/10.6084/m9.figshare.5104873.v1.
3. **Quarantined Non-Commercial Sources Excluded:**
   Non-commercial and no-derivatives sources (CREED `CC-BY-NC-4.0`, AbSynth `CC-BY-NC-ND-4.0`)
   are excluded from this release.

## Commercial-Availability & Verifier Boundary Disclaimer (`RESEARCH.md:284`)
- **Stock commercial-availability disclaimer:** The stock list (`paroutes-archive-leaves.smi`)
  consists of archive route leaf molecules derived from PaRoutes v2 (not eMolecules or ZINC).
  **A stock identifier does NOT guarantee current commercial availability or price.**
- **Chemistry verifier boundary:** Verifier outcomes (`dataset_supported`, `template_supported`)
  check deterministic graph/SMILES/library consistency under the pinned RDKit build (`{rdkit_version}`).
  They do **not** claim reaction yield, selectivity, kinetics, mechanism, scale-up, safety,
  or laboratory feasibility, nor experimental validation.
"""


@dataclass(frozen=True)
class RetroSnapshotSummary:
    release_dir: Path
    total_reactions: int
    train_visible_reactions: int
    stock_molecules: int
    templates_count: int
    templates_visible_count: int
    reagents_count: int
    split_counts: Mapping[str, int]
    total_tasks: int
    rdkit_version: str


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _load_json(path: Path, *, label: str) -> Any:
    if not path.is_file():
        raise BenchError(f"retro_snapshot_missing_file: required {label} not found at {path}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BenchError(f"retro_snapshot_invalid_json: {label} ({path}): {exc}") from exc


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8") as fh:
            for line_no, raw in enumerate(fh, start=1):
                line = raw.strip()
                if not line:
                    continue
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise BenchError(
                        f"retro_snapshot_invalid_row: {path}:{line_no} expected JSON object"
                    )
                rows.append(row)
    except BenchError:
        raise
    except (OSError, json.JSONDecodeError) as exc:
        raise BenchError(f"retro_snapshot_invalid_jsonl: {path}: {exc}") from exc
    return rows


def _verify_snapshot_checksums(release_dir: Path, checksums_doc: Any) -> None:
    """Verify every file listed in ``checksums.json`` matches its recorded SHA-256 digest."""
    if not isinstance(checksums_doc, Mapping):
        raise BenchError("retro_snapshot_invalid_checksums: checksums.json must be a JSON object")
    entries = (
        checksums_doc["files"]
        if isinstance(checksums_doc.get("files"), Mapping)
        else checksums_doc
    )
    for rel_path, expected in entries.items():
        if rel_path in {"schema_version", "generated_at", "algorithm"}:
            continue
        if isinstance(expected, Mapping):
            expected_hex = str(expected.get("sha256") or "")
        else:
            expected_hex = str(expected or "")
        expected_hex = expected_hex.strip().lower().removeprefix("sha256:")
        if not expected_hex:
            continue
        target = (release_dir / rel_path).resolve()
        try:
            target.relative_to(release_dir.resolve())
        except ValueError as exc:
            raise BenchError(
                f"retro_snapshot_checksum_path_escape: {rel_path!r} escapes release directory"
            ) from exc
        if not target.is_file():
            raise BenchError(
                f"retro_snapshot_checksum_missing: {rel_path!r} listed in checksums.json is missing"
            )
        actual_hex = _sha256_file(target)
        if actual_hex != expected_hex:
            raise BenchError(
                f"retro_snapshot_checksum_mismatch: {rel_path!r} expected {expected_hex}, got {actual_hex}"
            )


def _extract_steps_from_route(route: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Normalize either flat ``{"steps": [...]}`` or PaRoutes tree routes into step dicts."""
    if isinstance(route.get("steps"), list):
        steps: list[dict[str, Any]] = []
        for step in route["steps"]:
            if not isinstance(step, Mapping):
                continue
            prod = str(step.get("product") or step.get("product_smiles") or "").strip()
            raw_reacts = step.get("reactants") or step.get("reactant_smiles") or ()
            if isinstance(raw_reacts, str):
                reacts = [p.strip() for p in raw_reacts.split(".") if p.strip()]
            else:
                reacts = [str(r).strip() for r in raw_reacts if str(r).strip()]
            if prod and reacts:
                steps.append({"product": prod, "reactants": reacts})
        return steps

    # Tree form: mol -> children (reaction nodes) -> children (mol nodes)
    out: list[dict[str, Any]] = []

    def _walk_mol(node: Mapping[str, Any]) -> None:
        prod_smiles = str(node.get("smiles") or "").strip()
        for child in node.get("children") or ():
            if not isinstance(child, Mapping):
                continue
            if child.get("type") == "reaction" or child.get("is_reaction"):
                reactant_nodes = [
                    gc for gc in (child.get("children") or ()) if isinstance(gc, Mapping)
                ]
                reacts = [
                    str(gc.get("smiles") or "").strip()
                    for gc in reactant_nodes
                    if str(gc.get("smiles") or "").strip()
                ]
                if prod_smiles and reacts:
                    out.append({"product": prod_smiles, "reactants": reacts})
                for gc in reactant_nodes:
                    _walk_mol(gc)
            else:
                _walk_mol(child)

    _walk_mol(route)
    return out


def _normalize_reference_routes(raw_routes: Any) -> tuple[dict[str, Any], ...]:
    if not isinstance(raw_routes, Sequence) or isinstance(raw_routes, (str, bytes)):
        return ()
    normalized: list[dict[str, Any]] = []
    for route in raw_routes:
        if not isinstance(route, Mapping):
            continue
        steps = _extract_steps_from_route(route)
        if steps:
            normalized.append({"steps": steps})
    return tuple(normalized)


def _parse_reaction_row(row: Mapping[str, Any]) -> ReactionRecord:
    prod = str(row.get("product_smiles") or row.get("product") or "").strip()
    raw_reacts = row.get("reactant_smiles")
    if raw_reacts is None:
        raw_reacts = row.get("reactants")
    if isinstance(raw_reacts, str):
        reactants = tuple(p.strip() for p in raw_reacts.split(".") if p.strip())
    elif isinstance(raw_reacts, Sequence):
        reactants = tuple(str(r).strip() for r in raw_reacts if str(r).strip())
    else:
        reactants = ()
    patents = row.get("patents")
    if isinstance(patents, Sequence) and not isinstance(patents, (str, bytes)):
        patent_id = str(patents[0]) if patents else ""
    else:
        patent_id = str(row.get("patent_id") or patents or "")
    reagents = row.get("reagents")
    if isinstance(reagents, Sequence) and not isinstance(reagents, (str, bytes)):
        conditions = str(row.get("conditions") or ", ".join(str(x) for x in reagents))
    else:
        conditions = str(row.get("conditions") or reagents or "")
    template_count_raw = row.get("template_count")
    if template_count_raw is None:
        routes_val = row.get("routes")
        if isinstance(routes_val, int) and routes_val > 0:
            template_count = max(MIN_TEMPLATE_COUNT, routes_val)
        else:
            template_count = MIN_TEMPLATE_COUNT
    else:
        template_count = int(template_count_raw)
    return ReactionRecord(
        product=prod,
        reactants=reactants,
        template=str(row.get("template") or ""),
        reaction_class=str(row.get("reaction_class") or "general"),
        conditions=conditions,
        patent_id=patent_id,
        scaffold_group_key=str(row.get("scaffold_group_key") or ""),
        literature_ref=str(row.get("literature_ref") or patent_id),
        visible=bool(row.get("visible", True)),
        template_count=template_count,
    )


def _load_reactions_gz(path: Path) -> list[ReactionRecord]:
    if not path.is_file():
        raise BenchError(f"retro_snapshot_missing_file: library reactions not found at {path}")
    records: list[ReactionRecord] = []
    try:
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            for line_no, raw in enumerate(fh, start=1):
                line = raw.strip()
                if not line:
                    continue
                row = json.loads(line)
                if not isinstance(row, Mapping):
                    raise BenchError(
                        f"retro_snapshot_invalid_reaction: {path}:{line_no} expected JSON object"
                    )
                rec = _parse_reaction_row(row)
                if not rec.product or not rec.reactants:
                    raise BenchError(
                        f"retro_snapshot_invalid_reaction: {path}:{line_no} missing product or reactants"
                    )
                records.append(rec)
    except BenchError:
        raise
    except (OSError, gzip.BadGzipFile, json.JSONDecodeError) as exc:
        raise BenchError(f"retro_snapshot_invalid_reactions_gz: {path}: {exc}") from exc
    return records


def _load_stock_smi(path: Path) -> list[str]:
    if not path.is_file():
        raise BenchError(f"retro_snapshot_missing_file: stock file not found at {path}")
    stock: list[str] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        smi = line.split()[0]
        if smi:
            stock.append(smi)
    return stock


def _count_collection(obj: Any) -> int:
    if isinstance(obj, Mapping):
        if "templates" in obj and isinstance(obj["templates"], (list, dict)):
            return len(obj["templates"])
        if "reagents" in obj and isinstance(obj["reagents"], (list, dict)):
            return len(obj["reagents"])
        return len(obj)
    if isinstance(obj, list):
        return len(obj)
    raise BenchError(f"retro_snapshot_invalid_collection: expected list or dict, got {type(obj).__name__}")


def _nested_int(doc: Mapping[str, Any], *path: str) -> int | None:
    cur: Any = doc
    for key in path:
        if not isinstance(cur, Mapping) or key not in cur:
            return None
        cur = cur[key]
    if isinstance(cur, bool) or not isinstance(cur, int):
        return None
    return cur


def validate_retro_manifest_counts(
    manifest: Mapping[str, Any],
    *,
    observed_total_reactions: int,
    observed_train_visible_reactions: int,
    observed_stock_molecules: int,
    observed_templates: int,
    observed_split_counts: Mapping[str, int],
    strict_counts: bool = True,
) -> None:
    """Assert exact upstream RetroEnv manifest counts (fail-closed refusal on mismatch)."""
    errors: list[str] = []

    if not strict_counts:
        if observed_total_reactions <= 0:
            errors.append("observed library.reactions must be > 0")
        if observed_stock_molecules <= 0:
            errors.append("observed stock.molecules must be > 0")
        if sum(observed_split_counts.values()) <= 0:
            errors.append("observed tasks must be > 0")
        if errors:
            raise BenchError("retro_manifest_count_mismatch: " + "; ".join(errors))
        return

    # 1. Check manifest declared counts against exact upstream figures.
    manifest_checks = [
        ("library.train_visible_reactions", ("library", "train_visible_reactions"), EXPECTED_TRAIN_VISIBLE_REACTIONS),
        ("library.reactions", ("library", "reactions"), EXPECTED_TOTAL_REACTIONS),
        ("stock.molecules", ("stock", "molecules"), EXPECTED_STOCK_MOLECULES),
        ("library.templates", ("library", "templates"), EXPECTED_TEMPLATES),
    ]
    for label, key_path, expected in manifest_checks:
        actual = _nested_int(manifest, *key_path)
        if actual != expected:
            errors.append(f"manifest {label}={actual!r} != expected {expected}")

    # 2. Check observed parsed files match exact upstream figures.
    observed_checks = [
        ("observed library.train_visible_reactions", observed_train_visible_reactions, EXPECTED_TRAIN_VISIBLE_REACTIONS),
        ("observed library.reactions", observed_total_reactions, EXPECTED_TOTAL_REACTIONS),
        ("observed stock.molecules", observed_stock_molecules, EXPECTED_STOCK_MOLECULES),
        ("observed library.templates", observed_templates, EXPECTED_TEMPLATES),
    ]
    for label, actual, expected in observed_checks:
        if actual != expected:
            errors.append(f"{label}={actual} != expected {expected}")

    # 3. Validate real upstream manifest schema fields when present:
    #    - `build_release.py` writes `source = {name, url, license, archive, archive_sha256,
    #      archive_routes}` (NO `source.total`) and optional `summary = {split: {variant: count}}`.
    #    - `build_curated.py` writes `curated = {source, selections: {split: {name, evalset_id}},
    #      note}`, `splits = {split: {tasks, tiers, use}}`, and `summary = {split: {variant: count}}`.
    curated_manifest = manifest.get("curated")
    is_curated_manifest = isinstance(curated_manifest, Mapping)
    if is_curated_manifest:
        selections = curated_manifest.get("selections")
        if not isinstance(selections, Mapping):
            errors.append(
                "manifest curated.selections must be a mapping of curated split selections"
            )
        else:
            missing_sel = sorted(set(EXPECTED_CURATED_SPLITS) - set(selections.keys()))
            if missing_sel:
                errors.append(
                    f"manifest curated.selections missing splits {missing_sel}"
                )

    splits_manifest = manifest.get("splits")
    if isinstance(splits_manifest, Mapping):
        declared_split_tasks: dict[str, int] = {}
        for split_name, entry in splits_manifest.items():
            if isinstance(entry, Mapping) and isinstance(entry.get("tasks"), int) and not isinstance(entry.get("tasks"), bool):
                declared_split_tasks[str(split_name)] = int(entry["tasks"])
        if declared_split_tasks:
            expected_splits = EXPECTED_CURATED_SPLITS if is_curated_manifest else EXPECTED_SOURCE_SPLITS
            for split_name, expected in expected_splits.items():
                actual = declared_split_tasks.get(split_name)
                if actual != expected:
                    errors.append(
                        f"manifest splits.{split_name}.tasks={actual!r} != expected {expected}"
                    )
                obs = observed_split_counts.get(split_name, 0)
                if actual is not None and obs != actual:
                    errors.append(
                        f"observed split {split_name}={obs} != manifest splits.{split_name}.tasks={actual}"
                    )

    summary_manifest = manifest.get("summary")
    if isinstance(summary_manifest, Mapping):
        for split_name, variant_counts in summary_manifest.items():
            if not isinstance(variant_counts, Mapping):
                continue
            explicit_tasks = variant_counts.get("tasks")
            if isinstance(explicit_tasks, int) and not isinstance(explicit_tasks, bool):
                obs_total = observed_split_counts.get(str(split_name), 0)
                if obs_total != explicit_tasks:
                    errors.append(
                        f"observed split {split_name}={obs_total} != manifest summary.{split_name}.tasks={explicit_tasks}"
                    )
                continue
            int_vals = [
                int(v)
                for v in variant_counts.values()
                if isinstance(v, int) and not isinstance(v, bool)
            ]
            if int_vals:
                declared_total = sum(int_vals)
                obs_total = observed_split_counts.get(str(split_name), 0)
                if obs_total != declared_total:
                    errors.append(
                        f"observed split {split_name}={obs_total} != manifest summary.{split_name} sum {declared_total}"
                    )

    # 4. Observed tasks (counted from actual tasks-public/*.jsonl & tasks-private/*.jsonl)
    #    must match either the curated split layout (13200/150/150/300 -> 600 eval)
    #    or the full source layout (78505 = 75224/1119/1083/1079).
    curated_match = all(
        observed_split_counts.get(k, 0) == v for k, v in EXPECTED_CURATED_SPLITS.items()
    ) and sum(observed_split_counts.values()) == sum(EXPECTED_CURATED_SPLITS.values())
    source_match = (
        sum(observed_split_counts.values()) == EXPECTED_SOURCE_TOTAL
        and all(observed_split_counts.get(k, 0) == v for k, v in EXPECTED_SOURCE_SPLITS.items())
    )
    if is_curated_manifest:
        if not curated_match:
            errors.append(
                f"curated release observed task splits {dict(observed_split_counts)} "
                f"!= expected curated {dict(EXPECTED_CURATED_SPLITS)} (600 eval)"
            )
    elif not (curated_match or source_match):
        errors.append(
            f"observed task splits {dict(observed_split_counts)} match neither curated "
            f"{dict(EXPECTED_CURATED_SPLITS)} (600 eval) nor source {dict(EXPECTED_SOURCE_SPLITS)} "
            f"(total {EXPECTED_SOURCE_TOTAL})"
        )

    if errors:
        raise BenchError("retro_manifest_count_mismatch: " + "; ".join(errors))


def _load_task_pair_files(release_dir: Path) -> tuple[list[_RetroTaskDefinition], dict[str, int]]:
    pub_dir = release_dir / "tasks-public"
    priv_dir = release_dir / "tasks-private"
    if not pub_dir.is_dir():
        raise BenchError(f"retro_snapshot_missing_dir: tasks-public not found at {pub_dir}")
    if not priv_dir.is_dir():
        raise BenchError(f"retro_snapshot_missing_dir: tasks-private not found at {priv_dir}")

    pub_files = sorted(pub_dir.glob("*.jsonl"))
    priv_files = sorted(priv_dir.glob("*.jsonl"))
    if not pub_files:
        raise BenchError(f"retro_snapshot_empty: no *.jsonl files in {pub_dir}")
    if not priv_files:
        raise BenchError(f"retro_snapshot_empty: no *.jsonl files in {priv_dir}")

    public_rows: dict[str, dict[str, Any]] = {}
    for pf in pub_files:
        default_split = pf.stem
        for row in _load_jsonl(pf):
            tid = str(row.get("task_id") or "").strip()
            if not tid:
                raise BenchError(f"retro_snapshot_invalid_task: missing task_id in {pf}")
            if "reference_routes" in row or "masked_reaction_keys" in row:
                raise BenchError(
                    f"retro_public_task_leakage: public task {tid!r} in {pf} contains held-out fields"
                )
            if tid in public_rows:
                raise BenchError(f"retro_snapshot_duplicate_task: duplicate public task_id {tid!r}")
            row_copy = dict(row)
            row_copy.setdefault("split", default_split)
            public_rows[tid] = row_copy

    private_rows: dict[str, dict[str, Any]] = {}
    for pf in priv_files:
        for row in _load_jsonl(pf):
            tid = str(row.get("task_id") or "").strip()
            if not tid:
                raise BenchError(f"retro_snapshot_invalid_task: missing task_id in {pf}")
            if tid in private_rows:
                raise BenchError(f"retro_snapshot_duplicate_task: duplicate private task_id {tid!r}")
            private_rows[tid] = row

    missing_private = sorted(set(public_rows) - set(private_rows))
    if missing_private:
        raise BenchError(
            f"retro_snapshot_missing_private_tasks: {len(missing_private)} public tasks lack private rows "
            f"(first: {missing_private[0]!r})"
        )
    orphan_private = sorted(set(private_rows) - set(public_rows))
    if orphan_private:
        raise BenchError(
            f"retro_snapshot_orphan_private_tasks: {len(orphan_private)} private tasks lack public rows "
            f"(first: {orphan_private[0]!r})"
        )

    tasks: list[_RetroTaskDefinition] = []
    split_counts: dict[str, int] = {}

    for tid in sorted(public_rows):
        pub = public_rows[tid]
        priv = private_rows[tid]
        split = str(pub.get("split") or priv.get("split") or "test").strip()
        target_smiles = str(pub.get("target_smiles") or "").strip()
        if not target_smiles:
            raise BenchError(f"retro_snapshot_invalid_task: task {tid!r} missing target_smiles")
        # Validate target SMILES under active RDKit runtime.
        if not canonical_smiles(target_smiles, use_rdkit=True, strip_stereo=True):
            raise BenchError(
                f"retro_snapshot_invalid_smiles: task {tid!r} has invalid target_smiles {target_smiles!r}"
            )

        constraints = dict(pub.get("constraints") or {})
        if pub.get("max_depth") is not None and "max_depth" not in constraints:
            constraints["max_depth"] = int(pub["max_depth"])
        if pub.get("min_routes") is not None and "min_routes" not in constraints:
            constraints["min_routes"] = int(pub["min_routes"])
        if pub.get("max_routes") is not None and "max_routes" not in constraints:
            constraints["max_routes"] = int(pub["max_routes"])

        reference_routes = _normalize_reference_routes(priv.get("reference_routes"))
        raw_mask_policy = str(priv.get("mask_policy") or "explicit").strip().lower()
        if raw_mask_policy not in {"explicit", "none"}:
            raise BenchError(
                f"retro_mask_policy_invalid: task {tid!r} has unsupported mask_policy={raw_mask_policy!r}"
            )
        mask_policy: Literal["explicit", "none"] = (
            "none" if raw_mask_policy == "none" else "explicit"
        )

        # Fail-closed leakage check (stronger than upstream R-9):
        # NEVER gate on split == "train"; refuse ANY task with mask_policy="none"
        # and non-empty reference_routes!
        if reference_routes and mask_policy == "none":
            raise BenchError(
                f"retro_masking_required: task {tid!r} (split={split!r}) has "
                f"{len(reference_routes)} reference_routes with mask_policy='none'"
            )

        # Re-derive masked_reaction_keys from private reference_routes using RDKit.
        derived_keys: set[str] = {
            str(k) for k in (priv.get("masked_reaction_keys") or ()) if str(k).strip()
        }
        for route in reference_routes:
            for step in route.get("steps") or ():
                prod = str(step.get("product") or "")
                reacts = [str(r) for r in (step.get("reactants") or ())]
                if prod and reacts:
                    derived_keys.add(free_key(prod, reacts, use_rdkit=True))

        raw_leakage = priv.get("leakage_keys") or ()
        leakage_keys = tuple(
            (str(pair[0]), str(pair[1]))
            for pair in raw_leakage
            if isinstance(pair, (list, tuple)) and len(pair) == 2
        )
        near_dups = tuple(
            str(s).strip()
            for s in (priv.get("near_duplicate_smiles") or ())
            if str(s).strip()
        )
        metadata: dict[str, Any] = {
            "variant": str(pub.get("variant") or "standard"),
            "stock_id": str(pub.get("stock_id") or "paroutes-archive-leaves"),
            "license": RETRO_DATA_LICENSE,
        }
        if priv.get("difficulty") is not None:
            metadata["difficulty"] = priv["difficulty"]

        tasks.append(
            _RetroTaskDefinition(
                task_id=tid,
                target_smiles=target_smiles,
                split=split,
                constraints=constraints,
                reference_routes=reference_routes,
                masked_reaction_keys=tuple(sorted(derived_keys)),
                mask_policy=mask_policy,
                leakage_keys=leakage_keys,
                near_duplicate_smiles=near_dups,
                known_failure=bool(priv.get("known_failure", False)),
                expected_verdict=str(priv.get("expected_verdict") or "pass"),
                metadata=metadata,
            )
        )
        split_counts[split] = split_counts.get(split, 0) + 1

    return tasks, split_counts


def _write_manifest_sha256(out_dir: Path) -> Path:
    """Write sorted LF-delimited ``manifest.sha256`` covering every file in ``out_dir``."""
    lines: list[str] = []
    for path in sorted(p for p in out_dir.rglob("*") if p.is_file()):
        rel = path.relative_to(out_dir).as_posix()
        if rel == "manifest.sha256":
            continue
        lines.append(f"{_sha256_file(path)}  {rel}")
    manifest_path = out_dir / "manifest.sha256"
    manifest_path.write_bytes(("\n".join(lines) + "\n").encode("utf-8"))
    return manifest_path


def seal_retro_snapshot(
    release_dir: str | Path,
    out_dir: str | Path,
    *,
    strict_counts: bool = True,
    upstream_revision: str | None = None,
    benchmark_id: str = "retro-env",
) -> dict[str, Any]:
    """Import a ``LiteFold/RetroEnv`` snapshot directory and write a sealed ALK release bundle.

    Requires RDKit at seal time, validates checksums and manifest counts (unless
    ``strict_counts=False`` for synthetic fixtures), enforces fail-closed route masking
    across all splits, seals ``environment_release.tar.gz`` and ``suite_release.tar.gz``,
    and writes ``ATTRIBUTION.md`` and ``manifest.sha256``.
    """
    require_rdkit()
    active_rdkit = rdkit_version() or "unknown"

    src = Path(release_dir).expanduser().resolve()
    dst = Path(out_dir).expanduser().resolve()
    if not src.is_dir():
        raise BenchError(f"retro_snapshot_missing_dir: release directory not found: {src}")

    manifest = _load_json(src / "manifest.json", label="manifest.json")
    audit = _load_json(src / "audit.json", label="audit.json")
    checksums = _load_json(src / "checksums.json", label="checksums.json")
    if not isinstance(manifest, Mapping):
        raise BenchError("retro_snapshot_invalid_manifest: manifest.json must be a JSON object")
    if not isinstance(audit, Mapping):
        raise BenchError("retro_snapshot_invalid_audit: audit.json must be a JSON object")
    _verify_snapshot_checksums(src, checksums)

    reactions = _load_reactions_gz(src / "library" / "reactions.jsonl.gz")
    templates = _load_json(src / "library" / "templates.json", label="library/templates.json")
    templates_visible = _load_json(
        src / "library" / "templates-visible.json", label="library/templates-visible.json"
    )
    reagents = _load_json(src / "library" / "reagents.json", label="library/reagents.json")
    stock = _load_stock_smi(src / "stocks" / "paroutes-archive-leaves.smi")

    templates_count = _count_collection(templates)
    templates_visible_count = _count_collection(templates_visible)
    reagents_count = _count_collection(reagents)
    train_visible_count = sum(1 for r in reactions if r.visible)

    tasks, split_counts = _load_task_pair_files(src)

    validate_retro_manifest_counts(
        manifest,
        observed_total_reactions=len(reactions),
        observed_train_visible_reactions=train_visible_count,
        observed_stock_molecules=len(stock),
        observed_templates=templates_count,
        observed_split_counts=split_counts,
        strict_counts=strict_counts,
    )

    resolved_rev = (
        upstream_revision
        or str(manifest.get("revision") or manifest.get("release_version") or "LiteFold/RetroEnv")
    )

    runner = RetroSynthesisRunner(
        benchmark_id=benchmark_id,
        upstream_revision=resolved_rev,
        require_rdkit_runtime=True,
        reactions=reactions,
        stock=stock,
        _tasks=tasks,
        _source_mode="litefold_retroenv_snapshot",
    )
    try:
        dst.mkdir(parents=True, exist_ok=True)
        seal_info = runner.seal_release_bundle(
            dst,
            upstream_revision=resolved_rev,
        )
    finally:
        runner.close()

    attribution_path = dst / "ATTRIBUTION.md"
    attribution_path.write_bytes(
        ATTRIBUTION_TEMPLATE.format(rdkit_version=active_rdkit).encode("utf-8")
    )

    seal_meta = {
        "schema_version": "futureagi.retro-import-seal.v1",
        "benchmark_id": benchmark_id,
        "license": RETRO_DATA_LICENSE,
        "upstream_revision": resolved_rev,
        "rdkit_version": active_rdkit,
        "strict_counts": bool(strict_counts),
        "counts": {
            "library_reactions": len(reactions),
            "library_train_visible_reactions": train_visible_count,
            "library_templates": templates_count,
            "library_templates_visible": templates_visible_count,
            "library_reagents": reagents_count,
            "stock_molecules": len(stock),
            "tasks_total": len(tasks),
            "splits": dict(sorted(split_counts.items())),
        },
        "environment_release_digest": seal_info["environment_release_digest"],
        "suite_release_digest": seal_info["suite_release_digest"],
        "audit_passed": bool(audit.get("passed", True)),
    }
    meta_path = dst / "retro_seal_metadata.json"
    meta_path.write_bytes(
        (json.dumps(seal_meta, indent=2, sort_keys=True) + "\n").encode("utf-8")
    )

    manifest_sha_path = _write_manifest_sha256(dst)
    return {
        **seal_info,
        "license": RETRO_DATA_LICENSE,
        "rdkit_version": active_rdkit,
        "attribution_path": str(attribution_path),
        "manifest_sha256": str(manifest_sha_path),
        "metadata_path": str(meta_path),
        "counts": seal_meta["counts"],
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Import and seal a LiteFold/RetroEnv snapshot into an ALK benchmark bundle."
    )
    parser.add_argument(
        "--release",
        required=True,
        help="Path to local LiteFold/RetroEnv snapshot directory.",
    )
    parser.add_argument(
        "--out",
        required=True,
        help="Output directory for sealed release archives, ATTRIBUTION.md, and manifest.sha256.",
    )
    count_group = parser.add_mutually_exclusive_group()
    count_group.add_argument(
        "--strict-counts",
        dest="strict_counts",
        action="store_true",
        default=True,
        help="Enforce exact upstream LiteFold/RetroEnv manifest counts (default).",
    )
    count_group.add_argument(
        "--allow-subset",
        dest="strict_counts",
        action="store_false",
        help="Allow synthetic/subset fixtures (disables exact upstream count checks).",
    )
    parser.add_argument(
        "--upstream-revision",
        default=None,
        help="Override upstream revision recorded in release metadata.",
    )
    parser.add_argument(
        "--benchmark-id",
        default="retro-env",
        help="Benchmark identifier recorded in sealed bundle (default: retro-env).",
    )
    args = parser.parse_args(argv)
    try:
        result = seal_retro_snapshot(
            args.release,
            args.out,
            strict_counts=bool(args.strict_counts),
            upstream_revision=args.upstream_revision,
            benchmark_id=args.benchmark_id,
        )
    except BenchError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "ATTRIBUTION_TEMPLATE",
    "EXPECTED_CURATED_EVAL_TOTAL",
    "EXPECTED_CURATED_SPLITS",
    "EXPECTED_SOURCE_SPLITS",
    "EXPECTED_SOURCE_TOTAL",
    "EXPECTED_STOCK_MOLECULES",
    "EXPECTED_TEMPLATES",
    "EXPECTED_TOTAL_REACTIONS",
    "EXPECTED_TRAIN_VISIBLE_REACTIONS",
    "RETRO_DATA_LICENSE",
    "RetroSnapshotSummary",
    "main",
    "seal_retro_snapshot",
    "validate_retro_manifest_counts",
]
