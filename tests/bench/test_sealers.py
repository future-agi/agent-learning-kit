"""Tests for Wave P2-3 unified ALK Sealer Registry, CLI, manifests, and fail-closed verification."""

from __future__ import annotations

import gzip
import hashlib
import json
import subprocess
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

    # Specific license / attribution contracts from §5.1 & §6
    assert BUNDLE_SPECS["airops_bts"].spdx == "CC0-1.0"
    assert BUNDLE_SPECS["airops_bts"].license_text_sha256 == license_text_sha256("CC0-1.0")
    assert "17 U.S.C." in BUNDLE_SPECS["airops_bts"].attribution
    assert BUNDLE_SPECS["sarvam_indic_ocr"].evaluation_only is True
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

    # Honest hosted ceiling (~1.18M), NEVER 12,172,041
    assert 1_100_000 <= HOSTED_UPSTREAM_CEILING <= 1_250_000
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

    # Exact full counts for all offline-self-contained packs
    expected_full_counts = {
        "scott_wu_math": (3639, 0, 200),
        "latex_ocr_fixture": (200, 0, 40),
        "watercolour": (60, 0, 12),
        "airops_bts": (44, 0, 26),
        "wordle": (40, 0, 10),
        "jupyter_agent": (36, 0, 10),
        "designworld": (9, 0, 3),
        "desktop_cua": (0, 0, 3),
    }
    for name, (tr, va, te) in expected_full_counts.items():
        entry = by_name[name]
        assert entry["sealed"] is True
        assert entry["commercial_use"] is True
        assert entry["split_counts"] == {"train": tr, "validation": va, "test": te}
        assert entry["backed_task_count"] == tr + va + te
        assert entry["backed_task_count"] == entry["upstream_total_tasks"]

    # External-data bundles record ACTUAL offline-fixture counts, never inflated upstream counts
    for ext_name in ("fleurs_asr", "sarvam_indic_ocr", "street_geolocation", "smoldataenvs", "retro_env", "portsim_barcelona", "openai_math_lean"):
        entry = by_name[ext_name]
        assert entry["sealed"] is True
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

    # Image-backed Lean 4 bundle has digest-pinned image_map.json
    lean_map = load_image_map(dist_dir / "openai_math_lean" / "environment" / "image_map.json")
    assert len(lean_map) == 1

    # UPSTREAM_LICENSE present where required
    assert (dist_dir / "smoldataenvs" / "UPSTREAM_LICENSE").is_file()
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

    # 3. Verify all 15 hosted bundles via CLI `alk bench verify-seal --all --dist ... --hosted`
    rc_verify = alk_cli.main(
        ["bench", "verify-seal", "--all", "--dist", str(dist_dir), "--hosted"]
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

    # Single-bundle CLI verify also passes
    rc_single = alk_cli.main(
        ["bench", "verify-seal", "--bundle", str(dist_dir / "wordle"), "--hosted"]
    )
    assert rc_single == 0
    single_res = json.loads(capsys.readouterr().out)
    assert single_res["ok"] is True
    assert single_res["backed_task_count"] == 50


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
