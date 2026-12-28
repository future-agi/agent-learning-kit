"""Wave 0 contract tests for external RL environment importers."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import jsonschema
import pytest

from fi.alk.envkit import files as env_files
from fi.alk.envkit import package as env_package
from fi.alk.envkit.importers import (
    OCI_DIGEST_RE,
    PIN_SCHEMA_ID,
    PIN_SCHEMA_PATH,
    SHA40_RE,
    UPSTREAM_LOCK_FILENAME,
    Ecosystem,
    ImportErrorCode,
    SourceKind,
    StorageTier,
    UpstreamImportError,
    UpstreamProbe,
    UpstreamRef,
)
from fi.alk.envkit.importers.contracts import Fetcher

VALID_SHA = "a" * 40
VALID_DIGEST = "sha256:" + ("b" * 64)


def test_sha_and_oci_digest_regexes() -> None:
    assert SHA40_RE.fullmatch(VALID_SHA)
    assert not SHA40_RE.fullmatch("main")
    assert not SHA40_RE.fullmatch("A" * 40)
    assert not SHA40_RE.fullmatch("a" * 39)
    assert not SHA40_RE.fullmatch(VALID_SHA + "\n")

    assert OCI_DIGEST_RE.fullmatch(VALID_DIGEST)
    assert not OCI_DIGEST_RE.fullmatch("latest")
    assert not OCI_DIGEST_RE.fullmatch("sha256:" + ("b" * 63))
    assert not OCI_DIGEST_RE.fullmatch("sha256:" + ("B" * 64))


@pytest.mark.parametrize("bad_rev", ["main", "HEAD", "v1.0.0", "", "a" * 39, "g" * 40])
def test_upstream_ref_rejects_floating_revisions(bad_rev: str) -> None:
    with pytest.raises(UpstreamImportError) as exc_info:
        UpstreamRef(
            ecosystem=Ecosystem.HARBOR,
            source_kind=SourceKind.HF_DATASET,
            repo="FineEnvs/sample",
            revision=bad_rev,
        )
    assert exc_info.value.code is ImportErrorCode.FLOATING_REF
    assert exc_info.value.exit_code == 2


@pytest.mark.parametrize("bad_subpath", ["../escape", "/abs/path", "a/../b", "a\\b"])
def test_upstream_ref_rejects_unsafe_subpath(bad_subpath: str) -> None:
    with pytest.raises(UpstreamImportError) as exc_info:
        UpstreamRef(
            ecosystem=Ecosystem.HARBOR,
            source_kind=SourceKind.HF_DATASET,
            repo="FineEnvs/sample",
            revision=VALID_SHA,
            subpath=bad_subpath,
        )
    assert exc_info.value.code is ImportErrorCode.PATH_UNSAFE


def test_upstream_ref_rejects_unpinned_oci_digest() -> None:
    with pytest.raises(UpstreamImportError) as exc_info:
        UpstreamRef(
            ecosystem=Ecosystem.MIMO,
            source_kind=SourceKind.HF_DATASET,
            repo="XiaomiMiMo/MiMo-V2.6-RL-oss",
            revision=VALID_SHA,
            oci_digests={"ghcr.io/foo/bar": "latest"},
        )
    assert exc_info.value.code is ImportErrorCode.DIGEST_REQUIRED


def test_upstream_ref_urls_and_probe_immutability() -> None:
    ref = UpstreamRef(
        ecosystem=Ecosystem.HARBOR,
        source_kind=SourceKind.HF_DATASET,
        repo="FineEnvs/sample",
        revision=VALID_SHA,
        subpath="tasks/set1",
        oci_digests={"docker.io/library/python": VALID_DIGEST},
    )
    assert ref.upstream_url == (
        f"https://huggingface.co/datasets/FineEnvs/sample/tree/{VALID_SHA}/tasks/set1"
    )
    assert ref.canonical_ref == f"hf://datasets/FineEnvs/sample@{VALID_SHA}#tasks/set1"
    probe = UpstreamProbe(ref=ref, card_license="Apache-2.0", tags=("library:harbor",))
    assert probe.tags == ("library:harbor",)
    with pytest.raises(TypeError):
        probe.split_counts["train"] = 1  # type: ignore[index]


def test_pin_schema_round_trip() -> None:
    schema = json.loads(PIN_SCHEMA_PATH.read_text(encoding="utf-8"))
    payload = {
        "schema": PIN_SCHEMA_ID,
        "ecosystem": Ecosystem.HARBOR.value,
        "source_kind": SourceKind.HF_DATASET.value,
        "repo": "FineEnvs/sample",
        "revision": VALID_SHA,
        "subpath": "",
        "oci_digests": {"docker.io/library/python": VALID_DIGEST},
        "upstream_url": f"https://huggingface.co/datasets/FineEnvs/sample/tree/{VALID_SHA}",
        "license": {
            "spdx": "Apache-2.0",
            "source_url": f"https://huggingface.co/datasets/FineEnvs/sample/tree/{VALID_SHA}",
        },
        "tier": int(StorageTier.FEATURED),
        "imported_at": "2026-12-28T08:00:00Z",
        "alk_version": "0.1.0",
    }
    jsonschema.validate(instance=payload, schema=schema)

    bad = dict(payload, unexpected="nope")
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(instance=bad, schema=schema)


def test_sidecar_survives_select_and_pack_into_lockfile(tmp_path: Path) -> None:
    """Prove upstream.lock.json is treated as a public package file hashed into alk-env.lock.json."""
    template_dir = (
        Path(__file__).resolve().parents[3]
        / "src"
        / "fi"
        / "alk"
        / "envkit"
        / "templates"
        / "harbor"
    )
    pkg_dir = tmp_path / "pkg"
    shutil.copytree(template_dir, pkg_dir)

    sidecar_payload = {
        "schema": PIN_SCHEMA_ID,
        "ecosystem": Ecosystem.HARBOR.value,
        "source_kind": SourceKind.HF_DATASET.value,
        "repo": "FineEnvs/sample",
        "revision": VALID_SHA,
        "subpath": "",
        "oci_digests": {},
        "upstream_url": f"https://huggingface.co/datasets/FineEnvs/sample/tree/{VALID_SHA}",
        "license": {
            "spdx": "Apache-2.0",
            "source_url": f"https://huggingface.co/datasets/FineEnvs/sample/tree/{VALID_SHA}",
        },
        "tier": int(StorageTier.FEATURED),
        "imported_at": "2026-12-28T08:00:00Z",
        "alk_version": "0.1.0",
    }
    (pkg_dir / UPSTREAM_LOCK_FILENAME).write_text(
        json.dumps(sidecar_payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    selection = env_files.select(pkg_dir)
    env_paths = {d.path for d in selection.environment_files}
    assert UPSTREAM_LOCK_FILENAME in env_paths
    assert selection.by_path[UPSTREAM_LOCK_FILENAME].disposition is env_files.FileDisposition.PUBLIC

    packed = env_package.pack(pkg_dir, tmp_path / "out")
    lock_paths = {rec.path for rec in packed.lock.files}
    assert UPSTREAM_LOCK_FILENAME in lock_paths


def test_split_not_found_error_code_and_fetcher_docstring() -> None:
    assert ImportErrorCode.SPLIT_NOT_FOUND.value == "SPLIT_NOT_FOUND"
    doc = Fetcher.read_rows.__doc__ or ""
    assert "SPLIT_NOT_FOUND" in doc
