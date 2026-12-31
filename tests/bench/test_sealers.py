"""Tests for Wave P2-3 unified ALK Sealer Registry, CLI, manifests, and fail-closed verification."""

from __future__ import annotations

import gzip
import hashlib
import json
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fi.alk import cli as alk_cli
from fi.alk.bench._errors import BenchError
from fi.alk.bench.runners._task_images import load_image_map
from fi.alk.bench.sealers import (
    ALL_BUNDLES,
    BUNDLE_SPECS,
    BYO_ONLY_BUNDLES,
    CATALOG_MANIFEST_SCHEMA,
    GCS_UPLOAD_MANIFEST_SCHEMA,
    HOSTED_BUNDLES,
    HOSTED_UPSTREAM_CEILING,
    SEALERS,
    SEALING_REPORT_SCHEMA,
    seal_all_bundles,
    seal_bundle,
    verify_all_bundles,
    verify_sealed_bundle,
)
from fi.alk.bench.sealers._catalog import _write_manifest_sha256
from fi.alk.bench.sealers._cli import main as sealers_cli_main
from fi.alk.harness.corpora.licenses import SPDX_TEXTS, license_text_sha256
from fi.alk.harness.corpora.manifest import COMMERCIAL_HOSTABLE_SPDX, is_corpus_bundle, load_corpus_suite


EXPECTED_HOSTED_BUNDLES: tuple[str, ...] = (
    "fleurs_asr",
    "sarvam_indic_ocr",
    "smoldataenvs",
    "retro_env",
    "scott_wu_math",
    "openai_math_lean",
    "latex_ocr_fixture",
    "street_geolocation",
    "portsim_barcelona",
    "airops_bts",
    "designworld",
    "wordle",
    "desktop_cua",
    "jupyter_agent",
    "watercolour",
)

EXPECTED_BYO_ONLY_BUNDLES: tuple[str, ...] = (
    "nayana_ocr",
    "fineproof",
    "mimo_v26_rl",
    "latex_ocr",
)

REQUIRED_CATALOG_ENTRY_KEYS: frozenset[str] = frozenset(
    {
        "name",
        "spdx",
        "commercial_use",
        "hosted_allowed",
        "sealed",
        "offline_fixture_used",
        "license_text_sha256",
        "attribution",
        "evaluation_only",
        "domain",
        "module",
        "split_counts",
        "backed_task_count",
        "upstream_total_tasks",
        "environment_digest",
        "suite_digest",
        "manifest_sha256",
        "adapter",
        "adapter_version",
        "verifier_id",
        "reward_unit",
        "cost_mode",
        "reward_shape",
        "alk_commit",
        "sealed_at",
    }
)


def test_sealers_module_imports_cleanly_without_pil_pyarrow_or_rdkit() -> None:
    """G3-P1-4: importing fi.alk.bench.sealers must succeed without PIL, pyarrow, or rdkit."""
    code = (
        "import sys; "
        "sys.modules['PIL'] = None; "
        "sys.modules['pyarrow'] = None; "
        "sys.modules['rdkit'] = None; "
        "import fi.alk.bench.sealers as s; "
        "assert len(s.HOSTED_BUNDLES) == 15 and len(s.BYO_ONLY_BUNDLES) == 4"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}"


def test_registry_covers_exact_15_hosted_and_4_byo_only_bundles() -> None:
    assert HOSTED_BUNDLES == EXPECTED_HOSTED_BUNDLES
    assert len(HOSTED_BUNDLES) == 15
    assert BYO_ONLY_BUNDLES == EXPECTED_BYO_ONLY_BUNDLES
    assert len(BYO_ONLY_BUNDLES) == 4
    assert len(ALL_BUNDLES) == 19
    assert set(BUNDLE_SPECS.keys()) == set(ALL_BUNDLES)
    assert set(SEALERS.keys()) == set(ALL_BUNDLES)

    # Every hosted bundle binds to a canonical SPDX text hash in corpora/licenses/
    for name in HOSTED_BUNDLES:
        spec = BUNDLE_SPECS[name]
        assert spec.hosted_allowed is True
        assert spec.commercial_use is True
        assert spec.spdx in COMMERCIAL_HOSTABLE_SPDX
        assert spec.spdx in SPDX_TEXTS
        assert spec.license_text_sha256 == license_text_sha256(spec.spdx)
        assert spec.attribution.strip()

    # Specific license / attribution contracts from §5.1 & §6 (plus N3, N7, N8)
    assert BUNDLE_SPECS["airops_bts"].spdx == "CC0-1.0"
    assert BUNDLE_SPECS["airops_bts"].license_text_sha256 == license_text_sha256("CC0-1.0")
    assert "17 U.S.C." in BUNDLE_SPECS["airops_bts"].attribution
    assert BUNDLE_SPECS["airops_bts"].offline_self_contained is False
    assert BUNDLE_SPECS["sarvam_indic_ocr"].evaluation_only is True
    assert BUNDLE_SPECS["sarvam_indic_ocr"].upstream_splits == {
        "train": 0,
        "validation": 1_173,
        "test": 6_908,
    }
    assert BUNDLE_SPECS["retro_env"].upstream_source == "huggingface.co/datasets/LiteFold/RetroEnv"
    assert BUNDLE_SPECS["retro_env"].upstream_total_tasks == 78_505
    assert BUNDLE_SPECS["retro_env"].upstream_splits == {
        "train": 75_224,
        "validation": 1_079,
        "test": 2_202,
    }
    assert BUNDLE_SPECS["openai_math_lean"].image_backed is True
    assert BUNDLE_SPECS["street_geolocation"].cost_mode == "multiply"
    assert BUNDLE_SPECS["street_geolocation"].reward_shape == "mixture"

    # All 4 BYO-only bundles are strictly commercial_use=False, hosted_allowed=False
    for name in BYO_ONLY_BUNDLES:
        spec = BUNDLE_SPECS[name]
        assert spec.hosted_allowed is False
        assert spec.commercial_use is False
        assert spec.byo_reason and spec.byo_reason.strip()
    assert BUNDLE_SPECS["nayana_ocr"].spdx == "CC-BY-NC-4.0"
    assert BUNDLE_SPECS["nayana_ocr"].license_text_sha256 == license_text_sha256("CC-BY-NC-4.0")
    for unverified in ("fineproof", "mimo_v26_rl", "latex_ocr"):
        assert BUNDLE_SPECS[unverified].spdx == "UNVERIFIED"
        assert BUNDLE_SPECS[unverified].license_text_sha256 is None

    # Honest hosted ceiling (~1.25M with full 78,505 RetroEnv), NEVER 12,172,041
    assert 1_200_000 <= HOSTED_UPSTREAM_CEILING <= 1_300_000
    assert HOSTED_UPSTREAM_CEILING != 12_172_041


@pytest.mark.parametrize("byo_bundle", EXPECTED_BYO_ONLY_BUNDLES)
def test_byo_only_bundles_are_refused_under_hosted_sealing(
    byo_bundle: str, tmp_path: Path
) -> None:
    with pytest.raises(BenchError, match="sealer_hosted_license_refused"):
        seal_bundle(byo_bundle, tmp_path / byo_bundle, hosted=True, offline_fixtures=True)

    with pytest.raises(BenchError, match="sealer_hosted_license_refused"):
        seal_all_bundles(
            tmp_path / "dist",
            bundles=[byo_bundle],
            hosted=True,
            offline_fixtures=True,
        )

    rc = sealers_cli_main(
        [
            "seal-all",
            "--out",
            str(tmp_path / "cli_dist"),
            "--bundles",
            byo_bundle,
            "--offline-fixtures",
        ]
    )
    assert rc == 2
    assert not (tmp_path / "cli_dist" / byo_bundle).exists()


def test_manifest_only_records_zero_backed_tasks_and_never_fakes_counts(tmp_path: Path) -> None:
    dist_dir = tmp_path / "dist_manifest_only"
    rc = sealers_cli_main(["seal-all", "--out", str(dist_dir), "--manifest-only"])
    assert rc == 0

    catalog_path = dist_dir / "catalog_manifest.json"
    gcs_path = dist_dir / "gcs_upload_manifest.json"
    assert catalog_path.is_file()
    assert gcs_path.is_file()

    raw_catalog = catalog_path.read_text(encoding="utf-8")
    assert "12172041" not in raw_catalog
    assert "12,172,041" not in raw_catalog

    catalog = json.loads(raw_catalog)
    assert catalog["schema_version"] == CATALOG_MANIFEST_SCHEMA
    assert catalog["hosted_bundle_count"] == 15
    assert catalog["byo_only_bundle_count"] == 4
    assert catalog["hosted_backed_task_total"] == 0
    assert len(catalog["bundles"]) == 19
    for entry in catalog["bundles"]:
        assert REQUIRED_CATALOG_ENTRY_KEYS.issubset(entry.keys())
        assert entry["sealed"] is False
        assert entry["backed_task_count"] == 0
        assert entry["split_counts"] == {"train": 0, "validation": 0, "test": 0}


def test_seal_all_offline_fixtures_and_verify_all_hosted_zero_cloud_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pytest.importorskip("PIL")
    pytest.importorskip("pyarrow")
    pytest.importorskip("rdkit")

    # Ensure ZERO cloud upload subprocess calls ever happen during sealing / manifest generation
    real_run = subprocess.run

    def _forbid_cloud_subprocess(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        cmd_str = " ".join(str(x) for x in cmd) if isinstance(cmd, (list, tuple)) else str(cmd)
        if any(tok in cmd_str for tok in ("gcloud", "gsutil", "aws ", "hf ")):
            raise AssertionError(f"forbidden cloud subprocess executed: {cmd_str}")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", _forbid_cloud_subprocess)

    dist_dir = tmp_path / "dist"
    bucket = "gs://futureagi-rl-catalog-staging"
    rc = alk_cli.main(
        [
            "bench",
            "seal-all",
            "--out",
            str(dist_dir),
            "--offline-fixtures",
            "--bucket",
            bucket,
        ]
    )
    assert rc == 0
    out_summary = json.loads(capsys.readouterr().out)
    assert set(out_summary["sealed_bundles"]) == set(EXPECTED_HOSTED_BUNDLES)
    assert out_summary["hosted_bundle_count"] == 15
    assert out_summary["byo_only_bundle_count"] == 4

    # 1. Inspect catalog_manifest.json
    catalog_raw = (dist_dir / "catalog_manifest.json").read_text(encoding="utf-8")
    assert "12172041" not in catalog_raw
    assert "12,172,041" not in catalog_raw
    catalog = json.loads(catalog_raw)
    assert catalog["schema_version"] == CATALOG_MANIFEST_SCHEMA
    by_name = {entry["name"]: entry for entry in catalog["bundles"]}
    assert set(by_name.keys()) == set(ALL_BUNDLES)

    # Exact full counts for all offline-self-contained packs (airops_bts requires real BTS/FAA
    # raw_dir per N3; latex_ocr_fixture requires Chromium+KaTeX for typeset math per N9).
    expected_full_counts = {
        "scott_wu_math": (3639, 0, 200),
        "watercolour": (60, 0, 12),
        "wordle": (40, 0, 10),
        "jupyter_agent": (36, 0, 10),
        "designworld": (9, 0, 3),
        "desktop_cua": (0, 0, 3),
    }
    for name, (tr, va, te) in expected_full_counts.items():
        entry = by_name[name]
        assert entry["sealed"] is True
        assert entry["offline_fixture_used"] is False
        assert entry["commercial_use"] is True
        assert entry["split_counts"] == {"train": tr, "validation": va, "test": te}
        assert entry["backed_task_count"] == tr + va + te
        assert entry["backed_task_count"] == entry["upstream_total_tasks"]

    # AirOps offline synthetic fallback seals 70 tasks but MUST flag offline_fixture_used=True (N3)
    airops_entry = by_name["airops_bts"]
    assert airops_entry["sealed"] is True
    assert airops_entry["offline_fixture_used"] is True
    assert airops_entry["split_counts"] == {"train": 44, "validation": 0, "test": 26}
    assert airops_entry["backed_task_count"] == 70

    # LaTeX fixture seals 240 tasks; flags offline_fixture_used=True if PIL fallback was used (N9)
    latex_entry = by_name["latex_ocr_fixture"]
    assert latex_entry["sealed"] is True
    assert latex_entry["split_counts"] == {"train": 200, "validation": 0, "test": 40}
    assert latex_entry["backed_task_count"] == 240

    # External-data bundles record ACTUAL offline-fixture counts, never inflated upstream counts
    for ext_name in ("fleurs_asr", "sarvam_indic_ocr", "street_geolocation", "smoldataenvs", "retro_env", "portsim_barcelona", "openai_math_lean"):
        entry = by_name[ext_name]
        assert entry["sealed"] is True
        assert entry["offline_fixture_used"] is True
        assert 0 < entry["backed_task_count"] < entry["upstream_total_tasks"]
        assert sum(entry["split_counts"].values()) == entry["backed_task_count"]

    # BYO-only bundles are listed with commercial_use=False, sealed=False, 0 backed, no dir on disk
    for byo_name in EXPECTED_BYO_ONLY_BUNDLES:
        entry = by_name[byo_name]
        assert entry["commercial_use"] is False
        assert entry["hosted_allowed"] is False
        assert entry["sealed"] is False
        assert entry["backed_task_count"] == 0
        assert not (dist_dir / byo_name).exists()

    # Hosted backed total equals exact sum of on-disk backed_task_count
    assert catalog["hosted_backed_task_total"] == sum(
        by_name[n]["backed_task_count"] for n in EXPECTED_HOSTED_BUNDLES
    )

    # Corpus bundles verify directly via load_corpus_suite(verify_hosted_license=True)
    for corpus_name in ("fleurs_asr", "sarvam_indic_ocr", "latex_ocr_fixture", "street_geolocation"):
        suite_dir = dist_dir / corpus_name / "suite"
        assert is_corpus_bundle(suite_dir)
        suite, _doc, blind = load_corpus_suite(suite_dir, verify_hosted_license=True)
        assert suite.corpus.license.commercial_use is True
        assert len(blind) > 0

    # Image-backed Lean 4 bundle in offline fixture mode NEVER fabricates a digest or certified_at
    lean_map_path = dist_dir / "openai_math_lean" / "environment" / "image_map.json"
    lean_map_raw = json.loads(lean_map_path.read_text(encoding="utf-8"))
    assert lean_map_raw["image_certified"] is False
    assert lean_map_raw["certified_at"] is None
    assert load_image_map(lean_map_path) == {}

    # UPSTREAM_LICENSE present where required; smoldataenvs uses FULL canonical MIT text (P2-4)
    smol_lic = (dist_dir / "smoldataenvs" / "UPSTREAM_LICENSE").read_text(encoding="utf-8")
    assert smol_lic == SPDX_TEXTS["MIT"].decode("utf-8").rstrip() + "\n"
    assert "Copyright (c)" in smol_lic
    assert 'THE SOFTWARE IS PROVIDED "AS IS"' in smol_lic
    assert (dist_dir / "sarvam_indic_ocr" / "UPSTREAM_LICENSE").is_file()

    # 2. Inspect gcs_upload_manifest.json (exact sha256 + bytes + one_command, executed=False)
    gcs_manifest = json.loads((dist_dir / "gcs_upload_manifest.json").read_text(encoding="utf-8"))
    assert gcs_manifest["schema_version"] == GCS_UPLOAD_MANIFEST_SCHEMA
    assert gcs_manifest["bucket"] == bucket
    assert gcs_manifest["executed"] is False
    assert gcs_manifest["one_command"].startswith("gcloud storage cp --recursive ")
    assert bucket in gcs_manifest["one_command"]
    assert gcs_manifest["object_count"] == len(gcs_manifest["objects"])
    assert gcs_manifest["object_count"] > 50

    seen_bytes = 0
    for obj in gcs_manifest["objects"]:
        local_file = dist_dir / obj["local_path"]
        assert local_file.is_file()
        raw = local_file.read_bytes()
        assert obj["bytes"] == len(raw)
        assert obj["sha256"] == hashlib.sha256(raw).hexdigest()
        assert obj["gcs_uri"].startswith(f"{bucket}/")
        assert obj["content_type"]
        assert obj["cache_control"]
        seen_bytes += len(raw)
    assert gcs_manifest["total_bytes"] == seen_bytes

    # 3a. Strict --hosted verification WITHOUT --allow-offline-fixtures MUST refuse fixture bundles (G3-P1-5)
    rc_strict = alk_cli.main(
        ["bench", "verify-seal", "--all", "--dist", str(dist_dir), "--hosted"]
    )
    assert rc_strict == 1
    strict_report = json.loads(capsys.readouterr().out)
    assert strict_report["ok"] is False
    expected_fixture_bundles = {
        "fleurs_asr",
        "sarvam_indic_ocr",
        "street_geolocation",
        "smoldataenvs",
        "retro_env",
        "portsim_barcelona",
        "airops_bts",
        "openai_math_lean",
    }
    assert expected_fixture_bundles.issubset(set(strict_report["failed_bundles"]))
    for row in strict_report["results"]:
        if row["name"] in expected_fixture_bundles:
            assert any("offline_fixture_not_allowed_for_hosted" in e for e in row["errors"])

    # 3b. Verify all 15 hosted bundles via CLI with explicit --allow-offline-fixtures (smoke mode)
    rc_verify = alk_cli.main(
        [
            "bench",
            "verify-seal",
            "--all",
            "--dist",
            str(dist_dir),
            "--hosted",
            "--allow-offline-fixtures",
        ]
    )
    assert rc_verify == 0
    report_cli = json.loads(capsys.readouterr().out)
    assert report_cli["schema_version"] == SEALING_REPORT_SCHEMA
    assert report_cli["ok"] is True
    assert report_cli["checked_bundles"] == 15
    assert set(report_cli["passed_bundles"]) == set(EXPECTED_HOSTED_BUNDLES)
    assert report_cli["failed_bundles"] == []
    assert set(report_cli["byo_only_verified"]) == set(EXPECTED_BYO_ONLY_BUNDLES)
    assert (dist_dir / "sealing_verification_report.json").is_file()

    # Single-bundle CLI verify on self-contained wordle passes WITHOUT --allow-offline-fixtures
    rc_single = alk_cli.main(
        ["bench", "verify-seal", "--bundle", str(dist_dir / "wordle"), "--hosted"]
    )
    assert rc_single == 0
    single_res = json.loads(capsys.readouterr().out)
    assert single_res["ok"] is True
    assert single_res["backed_task_count"] == 50
    assert single_res["offline_fixture_used"] is False


def test_verify_seal_detects_tampered_byte_bogus_spdx_and_count_mismatch(
    tmp_path: Path,
) -> None:
    dist_dir = tmp_path / "dist"
    res = seal_all_bundles(
        dist_dir,
        bundles=["wordle", "desktop_cua"],
        hosted=True,
    )
    catalog_entries = {e["name"]: e for e in res["catalog"]["bundles"]}

    # Baseline passes
    wordle_dir = dist_dir / "wordle"
    ok_res = verify_sealed_bundle(wordle_dir, hosted=True, catalog_entry=catalog_entries["wordle"])
    assert ok_res.ok is True

    # 1. Tamper a single byte in ATTRIBUTION.md -> manifest.sha256 check MUST fail
    attr_path = wordle_dir / "ATTRIBUTION.md"
    orig_attr = attr_path.read_bytes()
    attr_path.write_bytes(orig_attr + b" ")
    tampered_res = verify_sealed_bundle(
        wordle_dir, hosted=True, catalog_entry=catalog_entries["wordle"]
    )
    assert tampered_res.ok is False
    assert tampered_res.checks["manifest_sha256"] is False
    assert any("SHA-256 mismatch" in e for e in tampered_res.errors)
    attr_path.write_bytes(orig_attr)  # restore

    # 2. Plant an untracked file -> manifest.sha256 completeness check MUST fail
    rogue = wordle_dir / "ROGUE.txt"
    rogue.write_text("sneaky\n", encoding="utf-8")
    rogue_res = verify_sealed_bundle(wordle_dir, hosted=True)
    assert rogue_res.ok is False
    assert rogue_res.checks["manifest_sha256"] is False
    rogue.unlink()

    # 3. Count mismatch in catalog_manifest entry -> catalog_match check MUST fail
    bad_catalog_entry = dict(catalog_entries["wordle"], backed_task_count=999)
    mismatch_res = verify_sealed_bundle(wordle_dir, hosted=True, catalog_entry=bad_catalog_entry)
    assert mismatch_res.ok is False
    assert mismatch_res.checks["catalog_match"] is False
    assert any("backed_task_count mismatch" in e for e in mismatch_res.errors)

    # 4. Bogus SPDX hash in suite.json (even with manifest.sha256 re-signed!) -> license_spdx MUST fail
    suite_path = dist_dir / "desktop_cua" / "suite" / "suite.json"
    suite_doc = json.loads(suite_path.read_text(encoding="utf-8"))
    suite_doc["license"]["text_sha256"] = "a" * 64
    suite_path.write_text(json.dumps(suite_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    _write_manifest_sha256(dist_dir / "desktop_cua")

    bogus_spdx_res = verify_sealed_bundle(dist_dir / "desktop_cua", hosted=True)
    assert bogus_spdx_res.ok is False
    assert bogus_spdx_res.checks["manifest_sha256"] is True  # re-signed cleanly
    assert bogus_spdx_res.checks["license_spdx"] is False
    assert any("SPDX text SHA-256 mismatch" in e for e in bogus_spdx_res.errors)

    # 5. Non-commercial CC-BY-NC-4.0 license under --hosted -> MUST fail
    suite_doc["license"]["spdx"] = "CC-BY-NC-4.0"
    suite_doc["license"]["commercial_use"] = False
    suite_doc["license"]["text_sha256"] = license_text_sha256("CC-BY-NC-4.0")
    suite_path.write_text(json.dumps(suite_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    _write_manifest_sha256(dist_dir / "desktop_cua")

    nc_res = verify_sealed_bundle(dist_dir / "desktop_cua", hosted=True)
    assert nc_res.ok is False
    assert nc_res.checks["license_spdx"] is False

    # And verify_all_bundles reports overall failure and writes report
    report = verify_all_bundles(dist_dir, hosted=True, write_report=True)
    assert report["ok"] is False
    assert "desktop_cua" in report["failed_bundles"]
    assert (dist_dir / "sealing_verification_report.json").is_file()


def test_cli_seal_retro_wiring_on_synthetic_snapshot(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pytest.importorskip("rdkit")
    snap = tmp_path / "retro_snap"
    (snap / "library").mkdir(parents=True)
    (snap / "stocks").mkdir(parents=True)
    (snap / "tasks-public").mkdir(parents=True)
    (snap / "tasks-private").mkdir(parents=True)

    reaction_row = {
        "patents": ["US0000001"],
        "product": "CC(=O)Oc1ccccc1C(=O)O",
        "product_smiles": "CC(=O)Oc1ccccc1C(=O)O",
        "reactant_smiles": ["O=C(O)c1ccccc1O", "CC(=O)OC(C)=O"],
        "reactants": ["O=C(O)c1ccccc1O", "CC(=O)OC(C)=O"],
        "reaction_class": "acylation",
        "reagents": ["O"],
        "routes": ["route-1"],
        "template": "[O:1]>>[O:1]C(=O)C",
        "visible": True,
    }
    rxn_path = snap / "library" / "reactions.jsonl.gz"
    with gzip.open(rxn_path, "wt", encoding="utf-8") as fh:
        fh.write(json.dumps(reaction_row) + "\n")

    (snap / "library" / "templates.json").write_text(
        json.dumps(["[O:1]>>[O:1]C(=O)C"]) + "\n", encoding="utf-8"
    )
    (snap / "library" / "templates-visible.json").write_text(
        json.dumps(["[O:1]>>[O:1]C(=O)C"]) + "\n", encoding="utf-8"
    )
    (snap / "library" / "reagents.json").write_text(json.dumps(["O"]) + "\n", encoding="utf-8")
    (snap / "stocks" / "paroutes-archive-leaves.smi").write_text(
        "O=C(O)c1ccccc1O\nCC(=O)OC(C)=O\n", encoding="utf-8"
    )
    pub_task = {
        "schema": "retro-task-v2",
        "task_id": "retro-synth-test-1",
        "split": "test",
        "target_smiles": "CC(=O)Oc1ccccc1C(=O)O",
        "max_steps": 4,
    }
    priv_task = {
        "task_id": "retro-synth-test-1",
        "difficulty": "easy",
        "reference_routes": [
            {
                "reactions": [
                    {
                        "product": "CC(=O)Oc1ccccc1C(=O)O",
                        "reactants": ["O=C(O)c1ccccc1O", "CC(=O)OC(C)=O"],
                    }
                ]
            }
        ],
    }
    (snap / "tasks-public" / "test.jsonl").write_text(json.dumps(pub_task) + "\n", encoding="utf-8")
    (snap / "tasks-private" / "test.jsonl").write_text(json.dumps(priv_task) + "\n", encoding="utf-8")
    (snap / "manifest.json").write_text(
        json.dumps(
            {
                "revision": "synth-v1",
                "library": {
                    "reactions": 1,
                    "train_visible_reactions": 1,
                    "templates": 1,
                },
                "stock": {"molecules": 2},
                "splits": {"test": 1},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (snap / "audit.json").write_text(json.dumps({"passed": True}) + "\n", encoding="utf-8")

    # Compute checksums for all files in snap
    checksums: dict[str, str] = {}
    for p in sorted(snap.rglob("*")):
        if p.is_file():
            checksums[p.relative_to(snap).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
    (snap / "checksums.json").write_text(json.dumps(checksums, indent=2) + "\n", encoding="utf-8")

    out_retro = tmp_path / "dist_retro"
    rc = alk_cli.main(
        [
            "bench",
            "seal-retro",
            "--release",
            str(snap),
            "--out",
            str(out_retro),
            "--allow-subset",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["license"] == "CC-BY-4.0"
    assert (out_retro / "ATTRIBUTION.md").is_file()
    assert (out_retro / "manifest.sha256").is_file()


@pytest.mark.parametrize(
    "bundle_name",
    ("smoldataenvs", "openai_math_lean", "portsim_barcelona", "fleurs_asr"),
)
def test_mistyped_raw_dir_fails_loudly_never_falls_back_to_fixtures(
    bundle_name: str, tmp_path: Path
) -> None:
    """G3-P1-5: a non-existent --raw-dir must raise sealer_raw_dir_missing, never emit fixtures."""
    bogus_dir = tmp_path / "does_not_exist"
    with pytest.raises(BenchError, match="sealer_raw_dir_missing"):
        seal_bundle(
            bundle_name,
            tmp_path / "out" / bundle_name,
            hosted=True,
            raw_dir=bogus_dir,
            offline_fixtures=True,
        )
    with pytest.raises(BenchError, match="sealer_raw_dir_missing"):
        seal_all_bundles(
            tmp_path / "dist",
            bundles=[bundle_name],
            hosted=True,
            raw_dirs={bundle_name: bogus_dir},
            offline_fixtures=True,
        )


def test_openai_math_lean_requires_certified_image_manifest_and_honors_it(
    tmp_path: Path,
) -> None:
    """G3-P1-5: openai_math_lean never fabricates digests/certified_at; real --image-manifest certifies it."""
    raw_dir = tmp_path / "lean_raw"
    (raw_dir / "challenge-a").mkdir(parents=True)
    (raw_dir / "challenge-a" / "task.toml").write_text('name = "challenge-a"\n', encoding="utf-8")
    (raw_dir / "challenge-b").mkdir(parents=True)
    (raw_dir / "challenge-b" / "task.toml").write_text('name = "challenge-b"\n', encoding="utf-8")

    # Without --image-manifest and without --offline-fixtures -> refused
    with pytest.raises(BenchError, match="sealer_image_manifest_required"):
        seal_bundle(
            "openai_math_lean",
            tmp_path / "dist_no_manifest" / "openai_math_lean",
            hosted=True,
            raw_dir=raw_dir,
            offline_fixtures=False,
        )

    # With a real certified template release JSON -> image_certified=True, exact certified_at preserved
    cert_ts = "2026-12-16T18:30:00Z"
    real_digest = "sha256:" + ("ab" * 32)
    img_manifest = tmp_path / "lean4_certified.json"
    img_manifest.write_text(
        json.dumps(
            {
                "image_reference": f"futureagi/alk-lean4-mathlib@{real_digest}",
                "template_name": "alk-lean4-mathlib",
                "template_build_id": "bld-lean4-certified-001",
                "certified_at": cert_ts,
                "alk_commit": "0123456789abcdef0123456789abcdef01234567",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    dist_cert = tmp_path / "dist_cert"
    res = seal_all_bundles(
        dist_cert,
        bundles=["openai_math_lean"],
        hosted=True,
        raw_dirs={"openai_math_lean": raw_dir},
        image_manifest=img_manifest,
        sealed_at="2026-12-16T20:00:00Z",
    )
    entry = next(e for e in res["catalog"]["bundles"] if e["name"] == "openai_math_lean")
    assert entry["sealed"] is True
    assert entry["offline_fixture_used"] is False
    assert entry["backed_task_count"] == 2

    img_map_doc = json.loads(
        (dist_cert / "openai_math_lean" / "environment" / "image_map.json").read_text(encoding="utf-8")
    )
    assert img_map_doc["image_certified"] is True
    assert img_map_doc["certified_at"] == cert_ts  # NOT overwritten with sealed_at!
    assert f"futureagi/alk-lean4-mathlib@{real_digest}" in img_map_doc["images"]

    # Passes strict verify-seal --hosted WITHOUT --allow-offline-fixtures!
    v = verify_sealed_bundle(
        dist_cert / "openai_math_lean",
        hosted=True,
        catalog_entry=entry,
        allow_offline_fixtures=False,
    )
    assert v.ok is True, v.errors


def test_portsim_barcelona_honors_raw_dir_csv_via_berth_solver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2-13 + N1 + N2: portsim_barcelona fails closed without CP-SAT under hosted, solves at seal time, and round-trips via DiscreteEventOpsRunner."""
    from fi.alk.bench.runners.discrete_event import (
        FORBIDDEN_AGENT_REFERENCE_KEYS,
        DiscreteEventOpsRunner,
    )
    from fi.alk.bench.sealers import berth_solver

    raw_dir = tmp_path / "bcn_csv"
    raw_dir.mkdir()
    csv_text = (
        "call,quay,ship,imo,length_m,beam_m,draught_m,sections,eta_utc,etd_utc,from_port,to_port,ship_type,agent\n"
        "C001,36A,MSC ALPHA,9000001,290,40,12.5,4-10,2024-01-02T08:00:00Z,2024-01-02T20:00:00Z,VAL,GEN,container,MSC\n"
        "C002,36A,MAERSK BETA,9000002,220,32,11.0,12-17,2024-02-01T06:00:00Z,2024-02-01T18:00:00Z,ALG,MAR,container,MAERSK\n"
    )
    (raw_dir / "barcelona_2024.csv").write_text(csv_text, encoding="utf-8")

    # N2: Without OR-Tools CP-SAT installed, hosted sealing MUST fail closed (never stamp fake optima)
    def _raise_missing_ortools(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise BenchError("solve_reference requires optional 'bench-or' dependency (ortools)")

    monkeypatch.setattr(berth_solver, "solve_reference", _raise_missing_ortools)
    with pytest.raises(BenchError, match="sealer_solver_required"):
        seal_all_bundles(
            tmp_path / "dist_no_solver",
            bundles=["portsim_barcelona"],
            hosted=True,
            raw_dirs={"portsim_barcelona": raw_dir},
        )

    # N2: With CP-SAT reference solver available, every task gets verifier-side proven optimum
    solved_ids: list[str] = []

    def _stub_solve_reference(task: Any, **_kwargs: Any) -> dict[str, Any]:
        solved_ids.append(task.task_id)
        return {
            "naive_cost": 120,
            "naive_plan": [{"ship": s.id, "hour": s.arrival, "section": task.first_section} for s in task.ships],
            "optimal_cost": 15,
            "optimal_plan": [{"ship": s.id, "hour": s.arrival, "section": task.first_section} for s in task.ships],
            "lower_bound": 15,
            "proven_optimal": True,
            "solver": "ortools-cpsat",
            "ortools_version": "9.15.6755-stub",
        }

    monkeypatch.setattr(berth_solver, "solve_reference", _stub_solve_reference)

    dist_dir = tmp_path / "dist_portsim"
    res = seal_all_bundles(
        dist_dir,
        bundles=["portsim_barcelona"],
        hosted=True,
        raw_dirs={"portsim_barcelona": raw_dir},
    )
    assert sorted(solved_ids) == ["bcn-36A-w01", "bcn-36A-w05"]
    entry = next(e for e in res["catalog"]["bundles"] if e["name"] == "portsim_barcelona")
    assert entry["sealed"] is True
    assert entry["offline_fixture_used"] is False
    assert entry["backed_task_count"] == 2  # week 1 (train) + week 5 (held-out eval -> test)
    assert entry["split_counts"] == {"train": 1, "validation": 0, "test": 1}

    v = verify_sealed_bundle(
        dist_dir / "portsim_barcelona",
        hosted=True,
        catalog_entry=entry,
        allow_offline_fixtures=False,
    )
    assert v.ok is True, v.errors

    # N1: Round-trip via DiscreteEventOpsRunner.from_sealed_release serves the 2 sealed Barcelona tasks,
    # NOT the 3 built-ins, and keeps verifier-side optimum hidden from agent observations!
    runner = DiscreteEventOpsRunner.from_sealed_release(
        dist_dir / "portsim_barcelona" / "shards" / "environment_release.tar.gz",
        suite_archive=dist_dir / "portsim_barcelona" / "shards" / "suite_release.tar.gz",
    )
    try:
        all_specs = runner.list_tasks(split=None)
        assert sorted(t.task_id for t in all_specs) == ["bcn-36A-w01", "bcn-36A-w05"]
        assert [t.task_id for t in runner.list_tasks(split="train")] == ["bcn-36A-w01"]
        assert [t.task_id for t in runner.list_tasks(split="test")] == ["bcn-36A-w05"]
        assert [t.task_id for t in runner.list_tasks(split="eval")] == ["bcn-36A-w05"]

        # Verifier side carries the CP-SAT optimum & provenance
        vf_eval = runner._verifier_tasks["bcn-36A-w05"]
        assert vf_eval["optimal_objective"] == 15.0
        assert vf_eval["proven_optimal"] is True
        assert vf_eval["solver"] == "ortools-cpsat"

        # Agent episode sees Barcelona vessels & berths, NEVER verifier optimum/reference
        ep = runner.open_episode("bcn-36A-w05")
        try:
            st = json.loads(ep.call_tool("get_state", {}).output)
            kt = st["known_task"]
            assert not (FORBIDDEN_AGENT_REFERENCE_KEYS - {"reference"}).intersection(kt.keys())
            assert kt.get("reference") in (None, {})
            assert "optimal_plan" not in json.dumps(st)
            assert "15" != str(kt.get("optimal_cost"))
            berths = kt["berths"]
            vessels = kt["vessels"]
            assert len(vessels) == 1
            assign_step = ep.call_tool(
                "assign_berth",
                {
                    "vessel_id": vessels[0]["id"],
                    "berth_id": berths[0]["id"],
                    "start_hour": vessels[0]["eta"],
                    "cranes": 1,
                },
            )
            assert assign_step.error is False
            fin_step = ep.call_tool("finalize_schedule", {})
            assert fin_step.finished is True
            verdict = ep.grade()
            assert verdict["grading_status"] == "graded"
            assert verdict["passed"] is True
            assert verdict["reward"] is not None and verdict["reward"] >= 0.75
        finally:
            ep.close()
    finally:
        runner.close()

    # Also verify directory-level from_sealed_release(bundle_dir) works identically
    runner_dir = DiscreteEventOpsRunner.from_sealed_release(dist_dir / "portsim_barcelona")
    try:
        assert sorted(t.task_id for t in runner_dir.list_tasks(split=None)) == [
            "bcn-36A-w01",
            "bcn-36A-w05",
        ]
    finally:
        runner_dir.close()


def test_airops_bts_real_raw_dir_highs_solver_roundtrip_and_synthetic_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """N1 + N2 + N3: AirOps requires real BTS/FAA raw_dir + HiGHS under hosted, flags synthetic fixtures, and serves sealed packs."""
    from fi.alk.bench.runners.discrete_event import (
        FORBIDDEN_AGENT_REFERENCE_KEYS,
        DiscreteEventOpsRunner,
    )
    from fi.alk.bench.sealers import airops_solver

    # 1. N3: Without --raw-dir and without --offline-fixtures, airops_bts MUST fail closed
    with pytest.raises(BenchError, match="sealer_raw_dir_required"):
        seal_bundle(
            "airops_bts",
            tmp_path / "dist_no_raw" / "airops_bts",
            hosted=True,
            raw_dir=None,
            offline_fixtures=False,
        )

    # 2. N3 + N1: --offline-fixtures stamps offline_fixture_used=True + synthetic provenance,
    # fails strict hosted verify, and still serves all 70 pack tasks (NOT the 2 built-ins)
    synth_dist = tmp_path / "dist_synth"
    synth_res = seal_all_bundles(
        synth_dist,
        bundles=["airops_bts"],
        hosted=True,
        offline_fixtures=True,
    )
    synth_entry = next(e for e in synth_res["catalog"]["bundles"] if e["name"] == "airops_bts")
    assert synth_entry["offline_fixture_used"] is True
    assert synth_entry["backed_task_count"] == 70
    assert synth_entry["split_counts"] == {"train": 44, "validation": 0, "test": 26}
    synth_policy = json.loads(
        (synth_dist / "airops_bts" / "environment" / "policy.json").read_text(encoding="utf-8")
    )
    assert synth_policy["synthetic_fixture"] is True
    assert synth_policy["provenance"] == "synthetic_offline_fixture"
    assert "bts" not in synth_policy["sources"]

    strict_v = verify_sealed_bundle(
        synth_dist / "airops_bts",
        hosted=True,
        catalog_entry=synth_entry,
        allow_offline_fixtures=False,
    )
    assert strict_v.ok is False
    assert any("offline_fixture_not_allowed_for_hosted" in e for e in strict_v.errors)

    synth_runner = DiscreteEventOpsRunner.from_sealed_release(synth_dist / "airops_bts")
    try:
        assert len(synth_runner.list_tasks(split=None)) == 70
        assert len(synth_runner.list_tasks(split="train")) == 44
        assert len(synth_runner.list_tasks(split="test")) == 26
        assert "airops-recovery-1" not in synth_runner.available_task_ids()
    finally:
        synth_runner.close()

    # 3. N3 + N2 + N1: Real BTS On-Time CSV in --raw-dir (1 eval date + 1 train date)
    raw_dir = tmp_path / "bts_raw"
    (raw_dir / "bts").mkdir(parents=True)
    (raw_dir / "atcscc" / "2022-12-07").mkdir(parents=True)
    (raw_dir / "atcscc" / "2022-12-07" / "list.html").write_text(
        "<html><body>JFK GROUND DELAY PROGRAM AVG 45 MIN</body></html>\n",
        encoding="utf-8",
    )
    bts_csv = (
        "FlightDate,Reporting_Airline,Tail_Number,Flight_Number_Reporting_Airline,"
        "Origin,Dest,CRSDepTime,CRSArrTime,CRSElapsedTime,DepDelay,LateAircraftDelay,Cancelled,CancellationCode\n"
        "2022-12-07,B6,N501JB,101,JFK,BOS,0800,0915,75,45,0,0,\n"
        "2022-12-07,B6,N501JB,102,BOS,JFK,1030,1145,75,0,0,0,\n"
        "2023-06-24,B6,N201JB,201,JFK,FLL,0900,1145,165,30,0,0,\n"
        "2023-06-24,B6,N201JB,202,FLL,JFK,1300,1545,165,0,0,0,\n"
    )
    (raw_dir / "bts" / "ontime_sample.csv").write_text(bts_csv, encoding="utf-8")

    # Without HiGHS installed, hosted sealing MUST fail closed (N2)
    def _raise_missing_highs(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise BenchError("airops_highs_unavailable: install bench-or (highspy)")

    monkeypatch.setattr(airops_solver, "solve_airops_reference", _raise_missing_highs)
    with pytest.raises(BenchError, match="sealer_solver_required"):
        seal_all_bundles(
            tmp_path / "dist_bts_no_highs",
            bundles=["airops_bts"],
            hosted=True,
            raw_dirs={"airops_bts": raw_dir},
        )

    # With HiGHS reference solver available, seals cleanly with offline_fixture_used=False
    solved_airops: list[str] = []

    def _stub_highs_ref(task: Any, **_kwargs: Any) -> dict[str, Any]:
        solved_airops.append(str(task["task_id"]))
        return {
            "anchor_cost": 250,
            "floor_cost": 180,
            "lower_bound": 250.0,
            "proven_optimal": True,
            "optimal_deps": {f["id"]: f["earliest_dep_min"] for f in task["flights"]},
            "floor_deps": {f["id"]: f["earliest_dep_min"] for f in task["flights"]},
            "solver": "highs-mip",
            "highspy_version": "1.10.0-stub",
        }

    monkeypatch.setattr(airops_solver, "solve_airops_reference", _stub_highs_ref)
    real_dist = tmp_path / "dist_bts_real"
    real_res = seal_all_bundles(
        real_dist,
        bundles=["airops_bts"],
        hosted=True,
        raw_dirs={"airops_bts": raw_dir},
    )
    assert sorted(solved_airops) == ["b6-20221207-0400", "b6-20230624-0400"]
    real_entry = next(e for e in real_res["catalog"]["bundles"] if e["name"] == "airops_bts")
    assert real_entry["offline_fixture_used"] is False
    assert real_entry["backed_task_count"] == 2
    assert real_entry["split_counts"] == {"train": 1, "validation": 0, "test": 1}

    real_v = verify_sealed_bundle(
        real_dist / "airops_bts",
        hosted=True,
        catalog_entry=real_entry,
        allow_offline_fixtures=False,
    )
    assert real_v.ok is True, real_v.errors

    # Round-trip via DiscreteEventOpsRunner.from_sealed_release serves the 2 real BTS tasks
    real_runner = DiscreteEventOpsRunner.from_sealed_release(
        real_dist / "airops_bts" / "shards" / "environment_release.tar.gz",
        suite_archive=real_dist / "airops_bts" / "shards" / "suite_release.tar.gz",
    )
    try:
        assert sorted(t.task_id for t in real_runner.list_tasks(split=None)) == [
            "b6-20221207-0400",
            "b6-20230624-0400",
        ]
        vf_eval = real_runner._verifier_tasks["b6-20221207-0400"]
        assert vf_eval["anchor_cost"] == 250.0
        assert vf_eval["floor_cost"] == 180.0
        assert vf_eval["proven_optimal"] is True
        assert vf_eval["solver"] == "highs-mip"

        ep = real_runner.open_episode("b6-20221207-0400")
        try:
            st = json.loads(ep.call_tool("get_state", {}).output)
            kt = st["known_task"]
            assert not (FORBIDDEN_AGENT_REFERENCE_KEYS - {"reference"}).intersection(kt.keys())
            assert kt.get("reference") in (None, {})
            assert "optimal_deps" not in json.dumps(st)
            assert "anchor_cost" not in json.dumps(st)
            fin = ep.call_tool("finalize_schedule", {})
            assert fin.finished is True
            verdict = ep.grade()
            assert verdict["grading_status"] == "graded"
            assert verdict["reward"] is not None
        finally:
            ep.close()
    finally:
        real_runner.close()


def test_discrete_event_from_sealed_release_upgrades_legacy_pack_json_over_builtins(
    tmp_path: Path,
) -> None:
    """N1: If a legacy shards/ dir has built-in tarballs alongside a sealed pack JSON, from_sealed_release serves the pack."""
    from fi.alk.bench.runners.discrete_event import DiscreteEventOpsRunner

    shards = tmp_path / "legacy_portsim" / "shards"
    builtin_runner = DiscreteEventOpsRunner(benchmark_id="portsim")
    try:
        builtin_runner.seal_release_bundle(shards)
    finally:
        builtin_runner.close()

    pack_doc = {
        "pack": "portsim_barcelona_csv",
        "tasks": [
            {
                "task_id": f"bcn-36A-w{w:02d}",
                "split": "eval" if w == 5 else "train",
                "quay": "36A",
                "week": w,
                "task": {
                    "task_id": f"bcn-36A-w{w:02d}",
                    "split": "eval" if w == 5 else "train",
                    "quay": "36A",
                    "terminal": "BEST",
                    "first_section": 2,
                    "last_section": 6,
                    "section_m": 42.0,
                    "week": w,
                    "week_start_utc": "2024-01-01T00:00:00Z",
                    "ships": [
                        {
                            "id": 0,
                            "name": f"SHIP-{w}",
                            "imo": "9000001",
                            "length_m": 220.0,
                            "sections": 5,
                            "arrival": 10,
                            "handling": 8,
                            "planned_hour": 10,
                            "planned_section": 2,
                            "due": 18,
                        }
                    ],
                    "blocks": [],
                    "rules": {"reward": 3},
                },
            }
            for w in (1, 2, 3, 4, 5)
        ],
    }
    (shards / "portsim_barcelona_packs.json").write_text(json.dumps(pack_doc), encoding="utf-8")

    loaded = DiscreteEventOpsRunner.from_sealed_release(
        shards / "environment_release.tar.gz",
        suite_archive=shards / "suite_release.tar.gz",
    )
    try:
        ids = sorted(t.task_id for t in loaded.list_tasks(split=None))
        assert ids == [f"bcn-36A-w{w:02d}" for w in (1, 2, 3, 4, 5)]
        assert "portsim-standard-1" not in ids
    finally:
        loaded.close()


def test_latex_ocr_fixture_hosted_requires_chromium_katex_and_passes_when_available(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """N9: _seal_latex_ocr_fixture fails closed without Chromium+KaTeX under hosted, and seals typeset_math=True when present."""
    pytest.importorskip("PIL")
    pytest.importorskip("pyarrow")
    import importlib.util as _ilu

    repo_root = Path(__file__).resolve().parents[2]
    mint_script = repo_root / "scripts" / "mint_latex_fixture.py"

    # 1. Without Chromium/KaTeX and without --offline-fixtures -> hosted fails closed
    monkeypatch.setenv("ALK_CHROMIUM_BIN", "/nonexistent/chromium")
    monkeypatch.setenv("ALK_KATEX_DIR", "/nonexistent/katex")
    orig_which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda cmd: None if "chrom" in cmd else orig_which(cmd))
    with pytest.raises(BenchError, match="sealer_latex_typeset_unavailable"):
        seal_bundle(
            "latex_ocr_fixture",
            tmp_path / "dist_fail" / "latex_ocr_fixture",
            hosted=True,
            offline_fixtures=False,
        )

    # 2. With Chromium + KaTeX present (mocked render for fast CI) -> seals typeset_math=True, offline_fixture_used=False
    fake_katex = tmp_path / "opt_katex"
    fake_katex.mkdir()
    (fake_katex / "katex.min.js").write_text("// katex\n", encoding="utf-8")
    (fake_katex / "katex.min.css").write_text("/* katex */\n", encoding="utf-8")
    fake_chrome = tmp_path / "alk-chromium"
    fake_chrome.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

    real_exec = _ilu.spec_from_file_location

    def _patched_spec(name: str, location: Any, *a: Any, **kw: Any) -> Any:
        spec = real_exec(name, location, *a, **kw)
        if spec is not None and spec.loader is not None and Path(location) == mint_script:
            orig_exec_module = spec.loader.exec_module

            def _wrapped_exec(mod: Any) -> None:
                orig_exec_module(mod)
                mod.chromium_katex_available = lambda **_k: (str(fake_chrome), fake_katex)
                mod.render_expression_chromium = lambda latex, **_k: mod.render_expression_pillow(latex)

            spec.loader.exec_module = _wrapped_exec  # type: ignore[method-assign]
        return spec

    monkeypatch.setattr(_ilu, "spec_from_file_location", _patched_spec)
    dist_ok = tmp_path / "dist_typeset"
    res = seal_all_bundles(
        dist_ok,
        bundles=["latex_ocr_fixture"],
        hosted=True,
        offline_fixtures=False,
    )
    entry = next(e for e in res["catalog"]["bundles"] if e["name"] == "latex_ocr_fixture")
    assert entry["sealed"] is True
    assert entry["offline_fixture_used"] is False
    assert entry["backed_task_count"] == 240
    suite, _doc, _blind = load_corpus_suite(dist_ok / "latex_ocr_fixture" / "suite", verify_hosted_license=True)
    assert (suite.metadata or {}).get("typeset_math") is True
    assert (suite.metadata or {}).get("latex_renderer") == "chromium+katex"

    v_ok = verify_sealed_bundle(
        dist_ok / "latex_ocr_fixture",
        hosted=True,
        catalog_entry=entry,
        allow_offline_fixtures=False,
    )
    assert v_ok.ok is True, v_ok.errors


def test_verify_seal_catches_consistent_count_tamper_spdx_relabel_and_duplicate_manifest(
    tmp_path: Path,
) -> None:
    """P2-2: independent anchors defeat consistent count inflation, SPDX relabelling, and duplicate manifest lines."""
    dist_dir = tmp_path / "dist_tamper"
    res = seal_all_bundles(dist_dir, bundles=["wordle"], hosted=True)
    wordle_dir = dist_dir / "wordle"
    orig_entry = next(e for e in res["catalog"]["bundles"] if e["name"] == "wordle")

    # 1. Consistent tamper inflating wordle 50 -> 4010 across suite.json, corpus.json, manifest, AND catalog
    suite_path = wordle_dir / "suite" / "suite.json"
    orig_suite_bytes = suite_path.read_bytes()
    suite_doc = json.loads(orig_suite_bytes.decode("utf-8"))
    suite_doc["backed_task_count"] = 4010
    suite_doc["split_counts"] = {"train": 4000, "validation": 0, "test": 10}
    suite_path.write_text(json.dumps(suite_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    _, new_manifest_sha = _write_manifest_sha256(wordle_dir)
    inflated_cat = dict(
        orig_entry,
        backed_task_count=4010,
        split_counts={"train": 4000, "validation": 0, "test": 10},
        manifest_sha256=new_manifest_sha,
    )
    tamper_res = verify_sealed_bundle(wordle_dir, hosted=True, catalog_entry=inflated_cat)
    assert tamper_res.ok is False
    assert tamper_res.checks["suite_integrity"] is False
    assert any("independent task recount mismatch" in e for e in tamper_res.errors)

    # Restore suite.json
    suite_path.write_bytes(orig_suite_bytes)
    _write_manifest_sha256(wordle_dir)

    # 2. Consistent SPDX relabelling of wordle (Apache-2.0 -> CC-BY-SA-4.0 with real CC-BY-SA-4.0 hash)
    relabeled_doc = json.loads(orig_suite_bytes.decode("utf-8"))
    relabeled_doc["license"]["spdx"] = "CC-BY-SA-4.0"
    relabeled_doc["license"]["text_sha256"] = license_text_sha256("CC-BY-SA-4.0")
    suite_path.write_text(
        json.dumps(relabeled_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    _, relabel_manifest_sha = _write_manifest_sha256(wordle_dir)
    relabeled_cat = dict(
        orig_entry,
        spdx="CC-BY-SA-4.0",
        license_text_sha256=license_text_sha256("CC-BY-SA-4.0"),
        manifest_sha256=relabel_manifest_sha,
    )
    relabel_res = verify_sealed_bundle(wordle_dir, hosted=True, catalog_entry=relabeled_cat)
    assert relabel_res.ok is False
    assert relabel_res.checks["license_spdx"] is False
    assert any("canonical registry" in e for e in relabel_res.errors)

    # Restore clean wordle
    suite_path.write_bytes(orig_suite_bytes)
    _write_manifest_sha256(wordle_dir)

    # 3. Duplicate path line in manifest.sha256 (bogus first hash + real second hash) -> MUST fail
    manifest_path = wordle_dir / "manifest.sha256"
    orig_manifest_text = manifest_path.read_text(encoding="utf-8")
    first_line = orig_manifest_text.splitlines()[0]
    first_rel = first_line.split("  ", 1)[1]
    dup_manifest = f"{'0' * 64}  {first_rel}\n" + orig_manifest_text
    manifest_path.write_text(dup_manifest, encoding="utf-8")
    dup_res = verify_sealed_bundle(wordle_dir, hosted=True)
    assert dup_res.ok is False
    assert dup_res.checks["manifest_sha256"] is False
    assert any("duplicate path entry" in e for e in dup_res.errors)


def test_verify_all_bundles_catches_missing_sealed_dir_unexpected_dir_and_missing_dist(
    tmp_path: Path,
) -> None:
    """P2-2: verify_all_bundles fails on deleted sealed dir, uncatalogued dir, and handles missing dist cleanly."""
    # 1. Missing dist/ returns clean error report (no FileNotFoundError traceback)
    missing_report = verify_all_bundles(tmp_path / "nonexistent_dist", hosted=True, write_report=True)
    assert missing_report["ok"] is False
    assert any("does not exist" in e for e in missing_report["global_errors"])

    # 2. Unexpected uncatalogued directory under dist/ -> fails
    dist_dir = tmp_path / "dist_dirs"
    seal_all_bundles(dist_dir, bundles=["wordle", "desktop_cua"], hosted=True)
    assert verify_all_bundles(dist_dir, hosted=True)["ok"] is True

    stray_dir = dist_dir / "rogue_bundle"
    stray_dir.mkdir()
    (stray_dir / "junk.txt").write_text("hi\n", encoding="utf-8")
    stray_report = verify_all_bundles(dist_dir, hosted=True)
    assert stray_report["ok"] is False
    assert any("unexpected uncatalogued directory" in e for e in stray_report["global_errors"])
    shutil.rmtree(stray_dir)

    # 3. Deleting a sealed=True bundle directory -> fails
    shutil.rmtree(dist_dir / "desktop_cua")
    deleted_report = verify_all_bundles(dist_dir, hosted=True)
    assert deleted_report["ok"] is False
    assert any("sealed bundle directory missing on disk" in e for e in deleted_report["global_errors"])


def test_gcs_upload_manifest_excludes_stray_files_and_quotes_paths(tmp_path: Path) -> None:
    """P2-3: pre-existing .env and notes/private.txt are NEVER staged; one_command quotes paths safely."""
    dist_dir = tmp_path / "dist with spaces"
    dist_dir.mkdir(parents=True)
    (dist_dir / ".env").write_text("SECRET_KEY=do-not-upload\n", encoding="utf-8")
    (dist_dir / "notes").mkdir()
    (dist_dir / "notes" / "private.txt").write_text("private notes\n", encoding="utf-8")

    res = seal_all_bundles(dist_dir, bundles=["wordle"], hosted=True)
    gcs = res["gcs_upload_manifest"]
    staged_paths = {obj["local_path"] for obj in gcs["objects"]}

    assert ".env" not in staged_paths
    assert "notes/private.txt" not in staged_paths
    assert not any(p.startswith("notes/") for p in staged_paths)
    assert "catalog_manifest.json" in staged_paths
    assert "wordle/manifest.sha256" in staged_paths

    # one_command must quote spaces and must NOT glob root/*
    one_cmd = gcs["one_command"]
    assert "/*" not in one_cmd
    tokens = shlex.split(one_cmd)
    assert tokens[:4] == ["gcloud", "storage", "cp", "--recursive"]
    assert str(dist_dir / "wordle") in tokens
    assert str(dist_dir / "catalog_manifest.json") in tokens
    assert str(dist_dir / ".env") not in tokens
