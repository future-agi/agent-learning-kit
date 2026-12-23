"""Tests for C10: RetroEnv hard RDKit runtime dep, serving-index version rebuild, and snapshot importer."""

from __future__ import annotations

import gzip
import hashlib
import importlib
import json
import tarfile
from pathlib import Path
from typing import Any

import pytest

from fi.alk.bench._errors import BenchError
from fi.alk.bench.runners.retro import (
    KNOWN_REWARD_EXPLOIT_ADVISORY,
    RETRO_SERVING_INDEX_SCHEMA,
    RetroSynthesisRunner,
    _graded_path_guard,
    _score_retro_routes,
    _trigram_similarity,
    canonical_smiles,
    free_key,
    rdkit_version,
    tanimoto_similarity,
)
from fi.alk.bench.sealers.retro_import import (
    EXPECTED_CURATED_SPLITS,
    EXPECTED_SOURCE_SPLITS,
    EXPECTED_STOCK_MOLECULES,
    EXPECTED_TEMPLATES,
    EXPECTED_TOTAL_REACTIONS,
    EXPECTED_TRAIN_VISIBLE_REACTIONS,
    RETRO_DATA_LICENSE,
    main as retro_import_main,
    seal_retro_snapshot,
    validate_retro_manifest_counts,
)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_synthetic_retro_snapshot(
    root: Path,
    *,
    mask_policy: str = "explicit",
    split_name: str = "validation",
    leak_public: bool = False,
    corrupt_checksum: bool = False,
    use_tree_route: bool = False,
) -> Path:
    """Create a realistic synthetic LiteFold/RetroEnv snapshot on disk."""
    (root / "library").mkdir(parents=True, exist_ok=True)
    (root / "stocks").mkdir(parents=True, exist_ok=True)
    (root / "tasks-public").mkdir(parents=True, exist_ok=True)
    (root / "tasks-private").mkdir(parents=True, exist_ok=True)

    reactions = [
        {
            "product_smiles": "CC(=O)Oc1ccccc1C(=O)O",
            "reactant_smiles": "O=C(O)c1ccccc1O.CC(=O)OC(=O)C",
            "template": "esterification_anhydride",
            "reaction_class": "acylation",
            "reagents": ["H3PO4"],
            "patents": ["US-SYNTH-001"],
            "routes": 7,
            "visible": True,
        },
        {
            "product_smiles": "CC(=O)Nc1ccc(O)cc1",
            "reactant_smiles": "Nc1ccc(O)cc1.CC(=O)OC(=O)C",
            "template": "amide_acylation",
            "reaction_class": "amidation",
            "reagents": ["H2O"],
            "patents": ["US-SYNTH-002"],
            "routes": 6,
            "visible": True,
        },
        {
            "product_smiles": "CC(=O)Nc1ccc(O)cc1",
            "reactant_smiles": "Nc1ccc(O)cc1.CC(=O)O",
            "template": "direct_amidation_hidden",
            "reaction_class": "amidation",
            "reagents": ["EDCI", "HOBt"],
            "patents": ["US-HIDDEN-003"],
            "routes": 5,
            "visible": False,
        },
    ]
    rxn_path = root / "library" / "reactions.jsonl.gz"
    with gzip.open(rxn_path, "wt", encoding="utf-8") as fh:
        for row in reactions:
            fh.write(json.dumps(row) + "\n")

    (root / "library" / "templates.json").write_text(
        json.dumps(
            {
                "esterification_anhydride": {"count": 7},
                "amide_acylation": {"count": 6},
                "direct_amidation_hidden": {"count": 5},
            }
        ),
        encoding="utf-8",
    )
    (root / "library" / "templates-visible.json").write_text(
        json.dumps(
            {
                "esterification_anhydride": {"count": 7},
                "amide_acylation": {"count": 6},
            }
        ),
        encoding="utf-8",
    )
    (root / "library" / "reagents.json").write_text(
        json.dumps(["H3PO4", "H2O", "EDCI", "HOBt"]), encoding="utf-8"
    )
    (root / "stocks" / "paroutes-archive-leaves.smi").write_text(
        "\n".join(
            [
                "O=C(O)c1ccccc1O",
                "CC(=O)OC(=O)C",
                "Nc1ccc(O)cc1",
                "CC(=O)O",
                "CCO",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    pub_task: dict[str, Any] = {
        "task_id": "retro_synth_aspirin",
        "split": split_name,
        "variant": "standard",
        "target_smiles": "CC(=O)Oc1ccccc1C(=O)O",
        "max_depth": 3,
        "min_routes": 1,
        "max_routes": 3,
        "stock_id": "paroutes-archive-leaves",
        "constraints": {"forbidden_classes": [], "excluded_stock": []},
    }
    if leak_public:
        pub_task["reference_routes"] = [
            {
                "steps": [
                    {
                        "product": "CC(=O)Oc1ccccc1C(=O)O",
                        "reactants": ["O=C(O)c1ccccc1O", "CC(=O)OC(=O)C"],
                    }
                ]
            }
        ]

    if use_tree_route:
        ref_route: dict[str, Any] = {
            "type": "mol",
            "smiles": "CC(=O)Oc1ccccc1C(=O)O",
            "in_stock": False,
            "children": [
                {
                    "type": "reaction",
                    "is_reaction": True,
                    "children": [
                        {"type": "mol", "smiles": "O=C(O)c1ccccc1O", "in_stock": True, "children": []},
                        {"type": "mol", "smiles": "CC(=O)OC(=O)C", "in_stock": True, "children": []},
                    ],
                }
            ],
        }
    else:
        ref_route = {
            "steps": [
                {
                    "product": "CC(=O)Oc1ccccc1C(=O)O",
                    "reactants": ["O=C(O)c1ccccc1O", "CC(=O)OC(=O)C"],
                }
            ]
        }

    priv_task = {
        "task_id": "retro_synth_aspirin",
        "split": split_name,
        "difficulty": {"tier": "easy"},
        "reference_routes": [ref_route],
        "mask_policy": mask_policy,
    }

    (root / "tasks-public" / f"{split_name}.jsonl").write_text(
        json.dumps(pub_task) + "\n", encoding="utf-8"
    )
    (root / "tasks-private" / f"{split_name}.jsonl").write_text(
        json.dumps(priv_task) + "\n", encoding="utf-8"
    )

    manifest = {
        "schema_version": "retro-release-v2",
        "revision": "synth-v1",
        "license": "cc-by-4.0",
        "stock": {"id": "paroutes-archive-leaves", "molecules": 5},
        "library": {
            "reactions": 3,
            "train_visible_reactions": 2,
            "templates": 3,
        },
        "source": {"total": 1},
    }
    (root / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    (root / "audit.json").write_text(json.dumps({"passed": True}, indent=2) + "\n", encoding="utf-8")

    checksums = {
        "stocks/paroutes-archive-leaves.smi": (
            "0" * 64
            if corrupt_checksum
            else _sha256_bytes((root / "stocks" / "paroutes-archive-leaves.smi").read_bytes())
        ),
        "library/templates.json": _sha256_bytes((root / "library" / "templates.json").read_bytes()),
    }
    (root / "checksums.json").write_text(json.dumps(checksums, indent=2) + "\n", encoding="utf-8")
    return root


def _block_rdkit(monkeypatch: pytest.MonkeyPatch) -> None:
    orig_import = importlib.import_module

    def _no_rdkit(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "rdkit" or name.startswith("rdkit."):
            raise ImportError("No module named 'rdkit'")
        return orig_import(name, *args, **kwargs)

    monkeypatch.setattr(importlib, "import_module", _no_rdkit)


# --- 1. Hard RDKit runtime dependency & unreachable trigram fallback on graded paths ---


def test_retro_runner_requires_rdkit_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    _block_rdkit(monkeypatch)
    with pytest.raises(BenchError, match="bench-chem"):
        RetroSynthesisRunner(benchmark_id="retro-env")


def test_trigram_fallback_unreachable_on_graded_path(monkeypatch: pytest.MonkeyPatch) -> None:
    # Inside graded path, direct trigram fallback raises BenchError even if RDKit is installed.
    with _graded_path_guard():
        with pytest.raises(BenchError, match="retro_trigram_fallback_forbidden_on_graded_path"):
            _trigram_similarity("CCO", "CCC")

    # Inside graded path with RDKit missing, tanimoto_similarity & canonical_smiles & _score_retro_routes all refuse.
    _block_rdkit(monkeypatch)
    with _graded_path_guard():
        with pytest.raises(BenchError, match="bench-chem"):
            tanimoto_similarity("CCO", "CCC", use_rdkit=False)
        with pytest.raises(BenchError, match="bench-chem"):
            canonical_smiles("CCO", use_rdkit=False)

    # Outside graded path (seal-time/test caller), fallback still functions deterministically.
    sim = tanimoto_similarity("CCO", "CCC", use_rdkit=False)
    assert 0.0 < sim < 1.0
    assert canonical_smiles("C[C@H](O)C", use_rdkit=False, strip_stereo=True) == "C[CH](O)C"


def test_score_retro_routes_refuses_without_rdkit(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = RetroSynthesisRunner(benchmark_id="retro-env")
    try:
        _block_rdkit(monkeypatch)
        with pytest.raises(BenchError, match="bench-chem"):
            _score_retro_routes(
                [],
                target_smiles="CC(=O)Oc1ccccc1C(=O)O",
                stock_set=runner._stock_set,
                constraints={},
                grader_library=runner._library,
                reference_routes=(),
            )
    finally:
        runner.close()


# --- 2. Sealed rdkit_version tracking & automatic index rebuild on mismatch ---


def test_rdkit_version_pinned_in_bundle_and_rebuilds_on_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cur_ver = rdkit_version()
    assert cur_ver is not None and len(cur_ver) > 0

    seal_dir = tmp_path / "sealed_retro"
    runner = RetroSynthesisRunner(benchmark_id="retro-env")
    try:
        runner.seal_release_bundle(seal_dir)
    finally:
        runner.close()

    with tarfile.open(seal_dir / "environment_release.tar.gz", "r:gz") as tf:
        idx_fp = tf.extractfile("world/serving_index.json")
        assert idx_fp is not None
        idx_data = json.loads(idx_fp.read().decode("utf-8"))
        assert idx_data["schema_version"] == RETRO_SERVING_INDEX_SCHEMA
        assert idx_data["rdkit_version"] == cur_ver
        assert len(idx_data["visible_reaction_keys"]) > 0
        assert len(idx_data["stock_canonical"]) > 0

    # Matching RDKit version -> trusts sealed index without rebuild.
    loaded_match = RetroSynthesisRunner.from_sealed_release(
        seal_dir / "environment_release.tar.gz",
        suite_archive=seal_dir / "suite_release.tar.gz",
    )
    try:
        assert loaded_match.sealed_rdkit_version == cur_ver
        assert loaded_match.runtime_rdkit_version == cur_ver
        assert loaded_match.index_rebuilt is False
        assert loaded_match.index_rebuild_reason is None
    finally:
        loaded_match.close()

    # Differing serving RDKit version -> triggers index rebuild rather than trusting stale index.
    import fi.alk.bench.runners.retro as retro_mod

    monkeypatch.setattr(retro_mod, "rdkit_version", lambda: "2099.01.0-mock")
    loaded_mismatch = RetroSynthesisRunner.from_sealed_release(
        seal_dir / "environment_release.tar.gz",
        suite_archive=seal_dir / "suite_release.tar.gz",
    )
    try:
        assert loaded_mismatch.sealed_rdkit_version == cur_ver
        assert loaded_mismatch.runtime_rdkit_version == "2099.01.0-mock"
        assert loaded_mismatch.index_rebuilt is True
        assert loaded_mismatch.index_rebuild_reason is not None
        assert "rdkit_version_mismatch" in loaded_mismatch.index_rebuild_reason

        # Rebuilt runner still grades correctly and surfaces KNOWN_REWARD_EXPLOIT_ADVISORY.
        ep = loaded_mismatch.open_episode("retro-aspirin-1")
        ep.call_tool(
            "emit_routes",
            {
                "routes": [
                    {
                        "steps": [
                            {
                                "product": "CC(=O)Oc1ccccc1C(=O)O",
                                "reactants": ["O=C(O)c1ccccc1O", "CC(=O)OC(=O)C"],
                            }
                        ]
                    }
                ]
            },
        )
        verdict = ep.grade()
        ep.close()
        assert verdict["passed"] is True
        assert (
            verdict["world_state"]["episode"]["known_reward_exploit"]["stop_early_score"]
            == KNOWN_REWARD_EXPLOIT_ADVISORY["stop_early_score"]
        )
    finally:
        loaded_mismatch.close()


# --- 3. RetroEnv Importer: count-mismatch refusal, fail-closed masking, round-trip ---


def test_retro_import_strict_count_validation_and_mismatch_refusal(tmp_path: Path) -> None:
    # Real upstream `build_release.py` manifest schema (source has NO `total`, NO `curated`).
    source_manifest = {
        "schema_version": "retroenv-release-1",
        "task_schema": "retro-task-v2",
        "source": {
            "name": "PaRoutes v2",
            "url": "https://zenodo.org/records/7341155",
            "license": "CC-BY-4.0",
            "archive": "n1-routes.json.gz",
            "archive_sha256": "0" * 64,
            "archive_routes": 229_238,
        },
        "library": {
            "train_visible_reactions": EXPECTED_TRAIN_VISIBLE_REACTIONS,
            "reactions": EXPECTED_TOTAL_REACTIONS,
            "templates": EXPECTED_TEMPLATES,
        },
        "stock": {"id": "paroutes-archive-leaves", "molecules": EXPECTED_STOCK_MOLECULES},
        "summary": {split: {"standard": cnt} for split, cnt in EXPECTED_SOURCE_SPLITS.items()},
    }
    # Exact source release passes strict_counts=True!
    validate_retro_manifest_counts(
        source_manifest,
        observed_total_reactions=EXPECTED_TOTAL_REACTIONS,
        observed_train_visible_reactions=EXPECTED_TRAIN_VISIBLE_REACTIONS,
        observed_stock_molecules=EXPECTED_STOCK_MOLECULES,
        observed_templates=EXPECTED_TEMPLATES,
        observed_split_counts=EXPECTED_SOURCE_SPLITS,
        strict_counts=True,
    )

    # Real upstream `build_curated.py` manifest schema (`curated` has `{source, selections, note}`,
    # `splits` has `{split: {tasks, tiers, use}}`, `summary` has `{split: {variant: count}}`).
    curated_manifest = {
        "schema_version": "retroenv-release-1",
        "task_schema": "retro-task-v2",
        "source": source_manifest["source"],
        "library": source_manifest["library"],
        "stock": source_manifest["stock"],
        "curated": {
            "source": "LiteFold/RetroEnv",
            "selections": {
                split: {"name": f"eval-{split}", "evalset_id": f"id-{split}"}
                for split in EXPECTED_CURATED_SPLITS
            },
            "note": "task ids come from the frozen selections",
        },
        "splits": {
            split: {"tasks": cnt, "tiers": {}, "use": split}
            for split, cnt in EXPECTED_CURATED_SPLITS.items()
        },
        "summary": {split: {"standard": cnt} for split, cnt in EXPECTED_CURATED_SPLITS.items()},
    }
    # Exact curated release passes strict_counts=True!
    validate_retro_manifest_counts(
        curated_manifest,
        observed_total_reactions=EXPECTED_TOTAL_REACTIONS,
        observed_train_visible_reactions=EXPECTED_TRAIN_VISIBLE_REACTIONS,
        observed_stock_molecules=EXPECTED_STOCK_MOLECULES,
        observed_templates=EXPECTED_TEMPLATES,
        observed_split_counts=EXPECTED_CURATED_SPLITS,
        strict_counts=True,
    )

    # Curated manifest with missing selection split is refused!
    bad_curated = json.loads(json.dumps(curated_manifest))
    del bad_curated["curated"]["selections"]["heldout"]
    with pytest.raises(BenchError, match="retro_manifest_count_mismatch"):
        validate_retro_manifest_counts(
            bad_curated,
            observed_total_reactions=EXPECTED_TOTAL_REACTIONS,
            observed_train_visible_reactions=EXPECTED_TRAIN_VISIBLE_REACTIONS,
            observed_stock_molecules=EXPECTED_STOCK_MOLECULES,
            observed_templates=EXPECTED_TEMPLATES,
            observed_split_counts=EXPECTED_CURATED_SPLITS,
            strict_counts=True,
        )

    # Off-by-one reaction count is refused!
    with pytest.raises(BenchError, match="retro_manifest_count_mismatch"):
        validate_retro_manifest_counts(
            source_manifest,
            observed_total_reactions=EXPECTED_TOTAL_REACTIONS - 1,
            observed_train_visible_reactions=EXPECTED_TRAIN_VISIBLE_REACTIONS,
            observed_stock_molecules=EXPECTED_STOCK_MOLECULES,
            observed_templates=EXPECTED_TEMPLATES,
            observed_split_counts=EXPECTED_SOURCE_SPLITS,
            strict_counts=True,
        )

    # Strict seal on small synthetic snapshot refuses!
    snap = _write_synthetic_retro_snapshot(tmp_path / "snap_small")
    with pytest.raises(BenchError, match="retro_manifest_count_mismatch"):
        seal_retro_snapshot(snap, tmp_path / "out_strict", strict_counts=True)


def test_retro_import_refuses_unmasked_reference_routes_on_any_split(tmp_path: Path) -> None:
    # Stronger than upstream R-9: refuses mask_policy="none" even when split != "train"!
    snap = _write_synthetic_retro_snapshot(
        tmp_path / "snap_unmasked",
        mask_policy="none",
        split_name="custom_renamed_split",
    )
    with pytest.raises(BenchError, match="retro_masking_required"):
        seal_retro_snapshot(snap, tmp_path / "out_unmasked", strict_counts=False)


def test_retro_import_refuses_public_leakage_checksum_mismatch_and_missing_rdkit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snap_leak = _write_synthetic_retro_snapshot(tmp_path / "snap_leak", leak_public=True)
    with pytest.raises(BenchError, match="retro_public_task_leakage"):
        seal_retro_snapshot(snap_leak, tmp_path / "out_leak", strict_counts=False)

    snap_bad_ck = _write_synthetic_retro_snapshot(tmp_path / "snap_ck", corrupt_checksum=True)
    with pytest.raises(BenchError, match="retro_snapshot_checksum_mismatch"):
        seal_retro_snapshot(snap_bad_ck, tmp_path / "out_ck", strict_counts=False)

    snap_ok = _write_synthetic_retro_snapshot(tmp_path / "snap_ok")
    _block_rdkit(monkeypatch)
    with pytest.raises(BenchError, match="bench-chem"):
        seal_retro_snapshot(snap_ok, tmp_path / "out_no_rdkit", strict_counts=False)


def test_retro_import_synthetic_snapshot_seal_load_roundtrip_and_attribution(
    tmp_path: Path,
) -> None:
    snap = _write_synthetic_retro_snapshot(
        tmp_path / "snap_tree",
        mask_policy="explicit",
        split_name="validation",
        use_tree_route=True,
    )
    out_dir = tmp_path / "sealed_out"
    rc = retro_import_main(
        ["--release", str(snap), "--out", str(out_dir), "--allow-subset"]
    )
    assert rc == 0

    # Verify ATTRIBUTION.md contains CC-BY-4.0, PaRoutes v2 Zenodo 7341155, Lowe CC0-1.0,
    # and the RESEARCH.md:284 stock commercial-availability disclaimer.
    attr = (out_dir / "ATTRIBUTION.md").read_text(encoding="utf-8")
    assert RETRO_DATA_LICENSE in attr
    assert "7341155" in attr
    assert "CC0-1.0" in attr
    assert "RESEARCH.md:284" in attr
    assert "commercial availability" in attr.lower()

    # Verify manifest.sha256 covers every file with valid LF hashes.
    manifest_raw = (out_dir / "manifest.sha256").read_bytes()
    assert b"\r\n" not in manifest_raw
    lines = [ln for ln in manifest_raw.decode("utf-8").splitlines() if ln.strip()]
    listed_files: set[str] = set()
    for line in lines:
        digest, rel = line.split("  ", 1)
        listed_files.add(rel)
        actual = _sha256_bytes((out_dir / rel).read_bytes())
        assert digest == actual
    assert {
        "ATTRIBUTION.md",
        "environment_release.tar.gz",
        "suite_release.tar.gz",
        "retro_seal_metadata.json",
    }.issubset(listed_files)

    # Load sealed release via RetroSynthesisRunner and verify masking + grading round-trip.
    runner = RetroSynthesisRunner.from_sealed_release(
        out_dir / "environment_release.tar.gz",
        suite_archive=out_dir / "suite_release.tar.gz",
    )
    try:
        assert runner.index_rebuilt is False
        ep = runner.open_episode("retro_synth_aspirin")
        # Re-derived masked_reaction_keys from tree reference route hide the task's own disconnection.
        val = json.loads(
            ep.call_tool(
                "validate_disconnection",
                {
                    "product": "CC(=O)Oc1ccccc1C(=O)O",
                    "reactants": ["O=C(O)c1ccccc1O", "CC(=O)OC(=O)C"],
                },
            ).output
        )
        assert val["supported"] is False

        # Verify key derived via RDKit matches expected canonical free_key.
        expected_key = free_key(
            "CC(=O)Oc1ccccc1C(=O)O", ["O=C(O)c1ccccc1O", "CC(=O)OC(=O)C"], use_rdkit=True
        )
        assert expected_key in runner._active_masked_keys

        # Submitting valid route grades and passes.
        ep.call_tool(
            "emit_routes",
            {
                "routes": [
                    {
                        "steps": [
                            {
                                "product": "CC(=O)Oc1ccccc1C(=O)O",
                                "reactants": ["O=C(O)c1ccccc1O", "CC(=O)OC(=O)C"],
                            }
                        ]
                    }
                ]
            },
        )
        verdict = ep.grade()
        ep.close()
        assert verdict["passed"] is True
        assert verdict["reward"] >= 0.70
    finally:
        runner.close()


def test_retro_import_validates_real_upstream_mini_release_manifest() -> None:
    """G2-P1-6: Validate strict_counts=True against the REAL upstream mini-release/manifest.json
    when the read-only upstream clone is present beside the ALK checkout.
    """
    upstream_manifest_path = (
        Path(__file__).resolve().parents[3]
        / "fineenvs-upstream"
        / "09-retroenv"
        / "tests"
        / "fixtures"
        / "mini-release"
        / "manifest.json"
    )
    if upstream_manifest_path.is_file():
        manifest = json.loads(upstream_manifest_path.read_text(encoding="utf-8"))
    else:
        # Mirror the exact schema of upstream mini-release/manifest.json (Apache-2.0):
        # no `source` block and no flat `curated` int dict.
        manifest = {
            "schema_version": "retroenv-release-1",
            "task_schema": "retro-task-v2",
            "stock": {
                "id": "paroutes-archive-leaves",
                "molecules": EXPECTED_STOCK_MOLECULES,
            },
            "library": {
                "reactions": EXPECTED_TOTAL_REACTIONS,
                "templates": EXPECTED_TEMPLATES,
                "train_visible_reactions": EXPECTED_TRAIN_VISIBLE_REACTIONS,
            },
        }
    # Real upstream manifest.json has NO `source.total` and NO flat `curated` int dict;
    # strict_counts=True MUST accept it with either curated or source observed split counts!
    validate_retro_manifest_counts(
        manifest,
        observed_total_reactions=EXPECTED_TOTAL_REACTIONS,
        observed_train_visible_reactions=EXPECTED_TRAIN_VISIBLE_REACTIONS,
        observed_stock_molecules=EXPECTED_STOCK_MOLECULES,
        observed_templates=EXPECTED_TEMPLATES,
        observed_split_counts=EXPECTED_CURATED_SPLITS,
        strict_counts=True,
    )
    validate_retro_manifest_counts(
        manifest,
        observed_total_reactions=EXPECTED_TOTAL_REACTIONS,
        observed_train_visible_reactions=EXPECTED_TRAIN_VISIBLE_REACTIONS,
        observed_stock_molecules=EXPECTED_STOCK_MOLECULES,
        observed_templates=EXPECTED_TEMPLATES,
        observed_split_counts=EXPECTED_SOURCE_SPLITS,
        strict_counts=True,
    )

