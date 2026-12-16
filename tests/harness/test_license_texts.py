"""Tests pinning canonical SPDX license texts, byte counts, and SHA-256 digests (D2)."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from fi.alk.harness.corpora.adapters import ADAPTERS, get_adapter
from fi.alk.harness.corpora.licenses import (
    SPDX_IDS,
    SPDX_SHA256,
    SPDX_TEXTS,
    license_text_sha256,
)
from fi.alk.harness.corpora.manifest import UNVERIFIED_SPDX, validate_license
from fi.alk.harness.releases import ReleaseError

# Pinned canonical SPDX license texts (spdx/license-list-data, LF line endings).
# Any reflow, CRLF conversion, or whitespace edit MUST fail CI rather than silently
# altering legal acknowledgement hashes.
EXPECTED_SPDX: dict[str, tuple[int, str]] = {
    "CC0-1.0": (
        7048,
        "a2010f343487d3f7618affe54f789f5487602331c0a8d03f49e9a7c547cf0499",
    ),
    "CC-BY-4.0": (
        17023,
        "d557539df68e771cc1eedcc91d13f70fca930e508d11eedcafa4b15db49e3744",
    ),
    "CC-BY-SA-4.0": (
        18375,
        "cde7883b9050a1104f4ac19a1572aafd6e5d7323b68351aaf51fbf4beba54966",
    ),
    "CC-BY-NC-4.0": (
        17649,
        "cc97a2c4ff7723a1f25179dc7c18f676fa84191bbb36ea7d0061acaf3c102559",
    ),
    "Apache-2.0": (
        10280,
        "074e6e32c86a4c0ef8b3ed25b721ca23aca83df277cd88106ef7177c354615ff",
    ),
    "MIT": (
        1078,
        "b05785f9f18e6716bab63424b11454513b9943a222595b70411009202fc592b5",
    ),
    "OFL-1.1": (
        4016,
        "8eea8287e5876b539670cadb82e99f9a7afddec6f6730811be1daf25d2e9bcfd",
    ),
}

# Retired Phase 1 placeholder strings that must NEVER reappear in adapters or sources.
FORBIDDEN_PLACEHOLDERS: tuple[bytes, ...] = (
    b"CC-BY-4.0:FLEURS:Google",
    b"Apache-2.0:Sarvam-Indic-OCR:Sarvam-AI",
    b"CC-BY-NC-4.0:Nayana-OCR:CognitiveLab",
    b"CC-BY-SA-4.0:StreetGeolocation:Mapillary",
)

LICENSES_DIR = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "fi"
    / "alk"
    / "harness"
    / "corpora"
    / "licenses"
)


def test_spdx_package_exports_exact_seven_licenses() -> None:
    assert set(SPDX_IDS) == set(EXPECTED_SPDX.keys())
    assert len(SPDX_IDS) == 7
    assert set(SPDX_TEXTS.keys()) == set(EXPECTED_SPDX.keys())
    assert set(SPDX_SHA256.keys()) == set(EXPECTED_SPDX.keys())
    txt_files = sorted(p.name for p in LICENSES_DIR.glob("*.txt"))
    assert txt_files == sorted(f"{spdx}.txt" for spdx in EXPECTED_SPDX)


@pytest.mark.parametrize(
    ("spdx", "expected_size", "expected_sha256"),
    [(spdx, size, digest) for spdx, (size, digest) in EXPECTED_SPDX.items()],
)
def test_canonical_spdx_text_bytes_lf_and_sha256(
    spdx: str, expected_size: int, expected_sha256: str
) -> None:
    path = LICENSES_DIR / f"{spdx}.txt"
    raw = path.read_bytes()
    assert b"\r" not in raw, f"{path.name} contains CR bytes; must use LF line endings only"
    assert raw == SPDX_TEXTS[spdx]
    assert len(raw) == expected_size
    decoded = raw.decode("utf-8")
    assert len(decoded.splitlines()) >= 10

    computed = hashlib.sha256(raw).hexdigest()
    assert computed == expected_sha256
    assert license_text_sha256(spdx) == expected_sha256
    assert SPDX_SHA256[spdx] == expected_sha256


@pytest.mark.parametrize(
    "unknown_spdx",
    ["UNVERIFIED", "GPL-3.0", "cc-by-4.0", "Apache-2.0 ", "", "BSD-3-Clause"],
)
def test_unknown_spdx_raises_key_error(unknown_spdx: str) -> None:
    with pytest.raises(KeyError):
        license_text_sha256(unknown_spdx)


def test_sources_md_documents_all_seven_spdx_entries() -> None:
    sources_md = (LICENSES_DIR / "SOURCES.md").read_text(encoding="utf-8")
    for spdx, (size, digest) in EXPECTED_SPDX.items():
        assert spdx in sources_md
        assert f"https://spdx.org/licenses/{spdx}.html" in sources_md
        assert str(size) in sources_md
        assert digest in sources_md


def test_all_corpus_adapters_use_real_spdx_hashes_and_no_placeholders() -> None:
    expected_adapters = {
        "fleurs": "CC-BY-4.0",
        "sarvam_ocr": "Apache-2.0",
        "nayana_ocr": "CC-BY-NC-4.0",
        "street_geolocation": "CC-BY-SA-4.0",
    }
    forbidden_hashes = {hashlib.sha256(p).hexdigest() for p in FORBIDDEN_PLACEHOLDERS}

    for name, expected_spdx in expected_adapters.items():
        adapter = get_adapter(name)
        lic = adapter.license()
        assert lic.spdx == expected_spdx
        assert lic.text_sha256 == license_text_sha256(expected_spdx)
        assert lic.text_sha256 not in forbidden_hashes

    # Any future adapter registered in ADAPTERS must also match its real canonical SPDX digest
    # (or declare UNVERIFIED_SPDX with commercial_use=False so hosted sealing always refuses it).
    for name in ADAPTERS:
        lic = get_adapter(name).license()
        if lic.spdx == UNVERIFIED_SPDX:
            assert lic.commercial_use is False
            assert lic.text_sha256 == "0" * 64
            with pytest.raises(ReleaseError) as exc_info:
                validate_license(lic, hosted=True)
            assert exc_info.value.code == "corpus_license_unverified"
            continue
        assert lic.text_sha256 == license_text_sha256(lic.spdx)
        assert lic.text_sha256 not in forbidden_hashes

    # Source scan: zero placeholder strings or placeholder hashes anywhere in corpora/.
    corpora_dir = LICENSES_DIR.parent
    needles = [p.decode("ascii") for p in FORBIDDEN_PLACEHOLDERS] + list(forbidden_hashes)
    for py_file in corpora_dir.rglob("*.py"):
        content = py_file.read_text(encoding="utf-8")
        for needle in needles:
            assert needle not in content, f"placeholder license string/hash {needle!r} found in {py_file}"
