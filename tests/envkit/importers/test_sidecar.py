"""Tests for upstream.lock.json sidecar builder, validator, and atomic I/O."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fi.alk.envkit.importers.contracts import (
    PIN_SCHEMA_ID,
    UPSTREAM_LOCK_FILENAME,
    Ecosystem,
    ImportErrorCode,
    SourceKind,
    StorageTier,
    UpstreamImportError,
    UpstreamRef,
)
from fi.alk.envkit.importers.sidecar import (
    build_pin_sidecar,
    read_pin_sidecar,
    validate_pin_sidecar,
    write_pin_sidecar,
)

VALID_SHA = "a" * 40
OTHER_SHA = "b" * 40
VALID_DIGEST = "sha256:" + ("c" * 64)


def _sample_ref() -> UpstreamRef:
    return UpstreamRef(
        ecosystem=Ecosystem.HARBOR,
        source_kind=SourceKind.HF_DATASET,
        repo="FineEnvs/sample",
        revision=VALID_SHA,
        subpath="tasks/set1",
        oci_digests={"docker.io/library/python": VALID_DIGEST},
    )


def test_build_validate_write_and_read_roundtrip(tmp_path: Path) -> None:
    ref = _sample_ref()
    payload = build_pin_sidecar(
        ref,
        license_spdx="Apache-2.0",
        tier=StorageTier.FEATURED,
        alk_version="0.3.8",
        imported_at="2026-12-28T09:00:00Z",
    )
    assert payload["schema"] == PIN_SCHEMA_ID
    assert payload["ecosystem"] == "harbor"
    assert payload["source_kind"] == "hf_dataset"
    assert payload["repo"] == "FineEnvs/sample"
    assert payload["revision"] == VALID_SHA
    assert payload["subpath"] == "tasks/set1"
    assert payload["oci_digests"] == {"docker.io/library/python": VALID_DIGEST}
    assert VALID_SHA in payload["upstream_url"]
    assert VALID_SHA in payload["license"]["source_url"]
    assert payload["tier"] == 1
    assert payload["alk_version"] == "0.3.8"

    written = write_pin_sidecar(tmp_path, payload)
    assert written == tmp_path / UPSTREAM_LOCK_FILENAME
    assert written.is_file()

    loaded = read_pin_sidecar(tmp_path)
    assert loaded == payload
    assert read_pin_sidecar(written) == payload


def test_validate_pin_sidecar_rejects_mismatched_urls() -> None:
    ref = _sample_ref()
    base = build_pin_sidecar(
        ref,
        license_spdx="MIT",
        tier=StorageTier.LONG_TAIL,
        imported_at="2026-12-28T09:00:00Z",
    )

    bad_upstream = dict(base, upstream_url=f"https://huggingface.co/datasets/FineEnvs/sample/tree/{OTHER_SHA}")
    with pytest.raises(UpstreamImportError) as exc_info:
        validate_pin_sidecar(bad_upstream)
    assert exc_info.value.code is ImportErrorCode.INTEGRITY_MISMATCH

    bad_license_url = dict(
        base,
        license={
            "spdx": "MIT",
            "source_url": "https://huggingface.co/datasets/FineEnvs/sample/tree/main",
        },
    )
    with pytest.raises(UpstreamImportError) as exc_info2:
        validate_pin_sidecar(bad_license_url)
    assert exc_info2.value.code is ImportErrorCode.INTEGRITY_MISMATCH


def test_validate_pin_sidecar_rejects_extra_fields_floating_rev_and_bad_timestamp() -> None:
    ref = _sample_ref()
    base = build_pin_sidecar(
        ref,
        license_spdx="Apache-2.0",
        tier=StorageTier.FEATURED,
        imported_at="2026-12-28T09:00:00Z",
    )

    # Extra property forbidden by schema (e.g. accidental license_ack persistence)
    extra = dict(base, license_ack="CC-BY-NC-4.0")
    with pytest.raises(UpstreamImportError) as exc_extra:
        validate_pin_sidecar(extra)
    assert exc_extra.value.code is ImportErrorCode.INTEGRITY_MISMATCH

    # Floating revision
    floating = dict(base, revision="main")
    with pytest.raises(UpstreamImportError) as exc_float:
        validate_pin_sidecar(floating)
    assert exc_float.value.code is ImportErrorCode.FLOATING_REF

    # Unpinned OCI digest
    bad_oci = dict(base, oci_digests={"python": "latest"})
    with pytest.raises(UpstreamImportError) as exc_oci:
        validate_pin_sidecar(bad_oci)
    assert exc_oci.value.code is ImportErrorCode.DIGEST_REQUIRED

    # Unsafe subpath
    bad_subpath = dict(base, subpath="../escape")
    with pytest.raises(UpstreamImportError) as exc_sub:
        validate_pin_sidecar(bad_subpath)
    assert exc_sub.value.code is ImportErrorCode.PATH_UNSAFE

    # Naive timestamp without timezone
    bad_ts = dict(base, imported_at="2026-12-28T09:00:00")
    with pytest.raises(UpstreamImportError) as exc_ts:
        validate_pin_sidecar(bad_ts)
    assert exc_ts.value.code is ImportErrorCode.INTEGRITY_MISMATCH


def test_read_and_write_pin_sidecar_error_cases(tmp_path: Path) -> None:
    # Missing file
    with pytest.raises(UpstreamImportError) as exc_missing:
        read_pin_sidecar(tmp_path)
    assert exc_missing.value.code is ImportErrorCode.INTEGRITY_MISMATCH

    # Malformed JSON
    (tmp_path / UPSTREAM_LOCK_FILENAME).write_text("{not-json", encoding="utf-8")
    with pytest.raises(UpstreamImportError) as exc_bad_json:
        read_pin_sidecar(tmp_path)
    assert exc_bad_json.value.code is ImportErrorCode.INTEGRITY_MISMATCH

    # Symlink refusal on read and write
    other = tmp_path / "elsewhere.json"
    other.write_text(json.dumps({}), encoding="utf-8")
    link_dir = tmp_path / "linkpkg"
    link_dir.mkdir()
    (link_dir / UPSTREAM_LOCK_FILENAME).symlink_to(other)

    with pytest.raises(UpstreamImportError) as exc_sym_read:
        read_pin_sidecar(link_dir)
    assert exc_sym_read.value.code is ImportErrorCode.PATH_UNSAFE

    payload = build_pin_sidecar(
        _sample_ref(),
        license_spdx="Apache-2.0",
        tier=StorageTier.FEATURED,
    )
    with pytest.raises(UpstreamImportError) as exc_sym_write:
        write_pin_sidecar(link_dir, payload)
    assert exc_sym_write.value.code is ImportErrorCode.PATH_UNSAFE
