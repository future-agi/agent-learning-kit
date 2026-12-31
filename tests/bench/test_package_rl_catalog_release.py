"""Unit tests for scripts/package_rl_catalog_release.py."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import tarfile
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "package_rl_catalog_release.py"


def _load_packager():
    spec = importlib.util.spec_from_file_location("package_rl_catalog_release", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_sealed_bundle(
    dist_root: Path,
    name: str,
    *,
    include_shards: bool = True,
    include_upstream_license: bool = False,
) -> None:
    bundle_dir = dist_root / name
    (bundle_dir / "environment").mkdir(parents=True, exist_ok=True)
    (bundle_dir / "suite").mkdir(parents=True, exist_ok=True)
    files: dict[str, bytes] = {
        "ATTRIBUTION.md": f"# Attribution for {name}\n".encode("utf-8"),
        "environment/release.json": json.dumps({"name": name, "version": 1}).encode("utf-8"),
        "suite/blind.json": json.dumps({"tasks": [{"id": f"{name}-1"}]}).encode("utf-8"),
    }
    if include_shards:
        (bundle_dir / "shards").mkdir(parents=True, exist_ok=True)
        files["shards/train.s0000.sqlite.gz"] = b"\x1f\x8b\x08\x00fake-shard-" + name.encode("utf-8")
    if include_upstream_license:
        files["UPSTREAM_LICENSE"] = b"Apache-2.0\n"

    manifest_lines: list[str] = []
    for rel, content in sorted(files.items()):
        target = bundle_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        manifest_lines.append(f"{hashlib.sha256(content).hexdigest()}  {rel}")
    (bundle_dir / "manifest.sha256").write_text(
        "\n".join(manifest_lines) + "\n", encoding="utf-8"
    )


def _sample_manifest() -> dict[str, Any]:
    return {
        "alk_commit": "deadbeef" * 5,
        "byo_only_bundle_count": 1,
        "hosted_backed_task_total": 15,
        "hosted_bundle_count": 3,
        "hosted_upstream_ceiling": 100,
        "schema_version": "futureagi.catalog-manifest.v1",
        "sealed_at": "2026-12-17T14:21:17Z",
        "bundles": [
            {
                "name": "wordle",
                "adapter": "stateful_game",
                "commercial_use": True,
                "hosted_allowed": True,
                "sealed": True,
                "backed_task_count": 10,
                "spdx": "Apache-2.0",
            },
            {
                "name": "designworld",
                "adapter": "designworld",
                "commercial_use": True,
                "hosted_allowed": True,
                "sealed": True,
                "backed_task_count": 5,
                "spdx": "Apache-2.0",
            },
            {
                "name": "street_geolocation",
                "adapter": "street_geolocation",
                "commercial_use": True,
                "hosted_allowed": True,
                "sealed": False,
                "backed_task_count": 0,
                "spdx": "CC-BY-SA-4.0",
            },
            {
                "name": "nayana_ocr",
                "adapter": "nayana_ocr",
                "commercial_use": False,
                "hosted_allowed": False,
                "sealed": False,
                "backed_task_count": 0,
                "spdx": "CC-BY-NC-4.0",
            },
        ],
    }


def _make_dist_tar(dist_parent: Path, tar_path: Path) -> None:
    with tarfile.open(tar_path, "w") as tar:
        tar.add(dist_parent / "dist_final", arcname="dist_final")


def test_package_release_from_tar_is_deterministic_and_preserves_manifest(tmp_path: Path) -> None:
    packager = _load_packager()

    dist_final = tmp_path / "src" / "dist_final"
    dist_final.mkdir(parents=True)
    _write_sealed_bundle(dist_final, "wordle", include_shards=True, include_upstream_license=True)
    _write_sealed_bundle(dist_final, "designworld", include_shards=False)
    manifest = _sample_manifest()
    (dist_final / "catalog_manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )

    dist_tar = tmp_path / "dist_final.tar"
    _make_dist_tar(tmp_path / "src", dist_tar)

    out1 = tmp_path / "out1"
    out2 = tmp_path / "out2"
    url = "https://github.com/future-agi/agent-learning-kit/releases/download/rl-catalog-v1"

    summary1 = packager.package_release(dist_tar=dist_tar, out_dir=out1, download_url=url)

    # Touch source mtimes and re-tar to verify determinism independent of filesystem mtimes.
    os.utime(dist_final / "wordle" / "ATTRIBUTION.md", (1_700_000_000, 1_700_000_000))
    dist_tar_2 = tmp_path / "dist_final_2.tar"
    _make_dist_tar(tmp_path / "src", dist_tar_2)

    summary2 = packager.package_release(dist_tar=dist_tar_2, out_dir=out2, download_url=url)

    assert summary1["archive_count"] == 2
    assert summary1["archives"] == summary2["archives"]

    for name in ("wordle", "designworld"):
        archive_name = f"rl-catalog-{name}.tar.gz"
        b1 = (out1 / archive_name).read_bytes()
        b2 = (out2 / archive_name).read_bytes()
        assert b1 == b2
        with tarfile.open(out1 / archive_name, "r:gz") as tar:
            members = tar.getmembers()
            assert [m.name for m in members] == sorted(m.name for m in members)
            for member in members:
                assert member.mtime == 0
                assert member.uid == 0
                assert member.gid == 0
                assert member.uname == ""
                assert member.gname == ""
            names = {m.name for m in members}
            assert {"ATTRIBUTION.md", "environment/release.json", "manifest.sha256", "suite/blind.json"} <= names
            if name == "wordle":
                assert "UPSTREAM_LICENSE" in names
                assert "shards/train.s0000.sqlite.gz" in names

    out_manifest = json.loads((out1 / "catalog_manifest.json").read_text(encoding="utf-8"))
    # Existing top-level keys preserved verbatim.
    for key, value in manifest.items():
        if key != "bundles":
            assert out_manifest[key] == value
    assert out_manifest["download_url"] == url + "/"

    by_name = {b["name"]: b for b in out_manifest["bundles"]}
    for hosted in ("wordle", "designworld"):
        entry = by_name[hosted]
        archive_path = out1 / f"rl-catalog-{hosted}.tar.gz"
        assert entry["archive"] == f"rl-catalog-{hosted}.tar.gz"
        assert entry["archive_size"] == archive_path.stat().st_size
        assert entry["archive_sha256"] == hashlib.sha256(archive_path.read_bytes()).hexdigest()

    # Unsealed and BYO bundles MUST NOT have archive metadata.
    for unarchived in ("street_geolocation", "nayana_ocr"):
        for key in ("archive", "archive_sha256", "archive_size"):
            assert key not in by_name[unarchived]

    # release_checksums.sha256 matches every file on disk.
    checksum_lines = (out1 / "release_checksums.sha256").read_text(encoding="utf-8").splitlines()
    assert len(checksum_lines) == 3
    for line in checksum_lines:
        expected_sha, fname = line.split("  ", 1)
        assert hashlib.sha256((out1 / fname).read_bytes()).hexdigest() == expected_sha


def test_package_release_refuses_non_commercial_byo_bundle_with_payload_or_archive(
    tmp_path: Path,
) -> None:
    packager = _load_packager()

    # Case 1: BYO bundle directory exists in dist_dir -> MUST refuse.
    dist_dir = tmp_path / "dist_with_byo"
    dist_dir.mkdir()
    _write_sealed_bundle(dist_dir, "wordle")
    _write_sealed_bundle(dist_dir, "designworld")
    _write_sealed_bundle(dist_dir, "nayana_ocr")
    manifest = _sample_manifest()
    (dist_dir / "catalog_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(ValueError, match="non-commercial/BYO bundle 'nayana_ocr'"):
        packager.package_release(dist_dir=dist_dir, out_dir=tmp_path / "out_byo_dir")

    # Case 2: BYO bundle carries pre-populated archive key in manifest -> MUST refuse.
    dist_dir_2 = tmp_path / "dist_with_byo_archive"
    dist_dir_2.mkdir()
    _write_sealed_bundle(dist_dir_2, "wordle")
    _write_sealed_bundle(dist_dir_2, "designworld")
    bad_manifest = _sample_manifest()
    bad_manifest["bundles"][-1]["archive"] = "rl-catalog-nayana_ocr.tar.gz"
    (dist_dir_2 / "catalog_manifest.json").write_text(json.dumps(bad_manifest), encoding="utf-8")

    with pytest.raises(ValueError, match="non-commercial/BYO bundle 'nayana_ocr'"):
        packager.package_release(dist_dir=dist_dir_2, out_dir=tmp_path / "out_byo_archive")


def test_package_release_detects_corrupted_bundle_manifest_sha256(tmp_path: Path) -> None:
    packager = _load_packager()

    dist_dir = tmp_path / "dist_corrupt"
    dist_dir.mkdir()
    _write_sealed_bundle(dist_dir, "wordle")
    _write_sealed_bundle(dist_dir, "designworld")
    (dist_dir / "wordle" / "ATTRIBUTION.md").write_text("tampered\n", encoding="utf-8")
    (dist_dir / "catalog_manifest.json").write_text(
        json.dumps(_sample_manifest()), encoding="utf-8"
    )

    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        packager.package_release(dist_dir=dist_dir, out_dir=tmp_path / "out_corrupt")


def test_cli_main_packages_dist_dir(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    packager = _load_packager()

    dist_dir = tmp_path / "dist_cli"
    dist_dir.mkdir()
    _write_sealed_bundle(dist_dir, "wordle")
    _write_sealed_bundle(dist_dir, "designworld")
    manifest_file = tmp_path / "custom_manifest.json"
    manifest_file.write_text(json.dumps(_sample_manifest()), encoding="utf-8")
    out_dir = tmp_path / "cli_out"

    rc = packager.main(
        [
            "--dist-dir",
            str(dist_dir),
            "--manifest",
            str(manifest_file),
            "--out-dir",
            str(out_dir),
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["archive_count"] == 2
    assert (out_dir / "rl-catalog-wordle.tar.gz").is_file()
    assert (out_dir / "rl-catalog-designworld.tar.gz").is_file()
    assert (out_dir / "catalog_manifest.json").is_file()
    assert (out_dir / "release_checksums.sha256").is_file()
