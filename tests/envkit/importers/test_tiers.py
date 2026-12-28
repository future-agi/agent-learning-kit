"""Tests for SPDX normalization, storage tier classification, and BYO license ack gate."""

from __future__ import annotations

import pytest

from fi.alk.envkit.importers.contracts import (
    ImportErrorCode,
    StorageTier,
    UpstreamImportError,
)
from fi.alk.envkit.importers.tiers import (
    classify_tier,
    normalize_spdx,
    require_byo_license_ack,
)
from fi.alk.envkit.licenses import HostingPolicy


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("apache-2.0", "Apache-2.0"),
        ("Apache-2.0", "Apache-2.0"),
        ("license:apache-2.0", "Apache-2.0"),
        ("mit", "MIT"),
        ("MIT", "MIT"),
        ("cc-by-4.0", "CC-BY-4.0"),
        ("cc-by-nc-4.0", "CC-BY-NC-4.0"),
        ("cc-by-nc-sa-4.0", "CC-BY-NC-SA-4.0"),
        ("cc-by-sa-4.0", "CC-BY-SA-4.0"),
        ("cc-by-nd-4.0", "CC-BY-ND-4.0"),
        ("bsd-3-clause", "BSD-3-Clause"),
        ("bsd-2-clause", "BSD-2-Clause"),
        ("isc", "ISC"),
        ("cc0-1.0", "CC0-1.0"),
        ("odc-by", "ODC-By-1.0"),
        ("odc-by-1.0", "ODC-By-1.0"),
        ("odbl", "ODbL-1.0"),
        ("odbl-1.0", "ODbL-1.0"),
        ("cdla-permissive-2.0", "CDLA-Permissive-2.0"),
        ("proprietary", "LicenseRef-Proprietary"),
        ("gpl-3.0", "GPL-3.0-only"),
    ],
)
def test_normalize_spdx(raw: str, expected: str) -> None:
    assert normalize_spdx(raw) == expected


@pytest.mark.parametrize("raw", [None, "", "   ", "unknown", "other", "NOASSERTION", "none", "license:other"])
def test_normalize_spdx_rejects_unknown(raw: str | None) -> None:
    with pytest.raises(UpstreamImportError) as exc_info:
        normalize_spdx(raw)
    assert exc_info.value.code is ImportErrorCode.LICENSE_UNKNOWN
    assert exc_info.value.exit_code == 2


def test_classify_tier_featured_and_long_tail() -> None:
    tier1, dec1 = classify_tier("apache-2.0", featured=True)
    assert tier1 is StorageTier.FEATURED
    assert dec1.hosting is HostingPolicy.HOSTED

    tier2, dec2 = classify_tier("mit", data_spdx=("cc-by-4.0",), featured=False)
    assert tier2 is StorageTier.LONG_TAIL
    assert dec2.hosting is HostingPolicy.HOSTED

    tier2_sa, dec_sa = classify_tier("cc-by-sa-4.0", featured=False)
    assert tier2_sa is StorageTier.LONG_TAIL
    assert dec_sa.forks_keep_licence is True


@pytest.mark.parametrize(
    ("pkg_spdx", "data_spdx", "featured", "gated", "private"),
    [
        ("cc-by-nc-4.0", (), True, False, False),
        ("cc-by-nc-sa-4.0", (), False, False, False),
        ("LicenseRef-Proprietary", (), True, False, False),
        ("apache-2.0", ("cc-by-nc-4.0",), True, False, False),
        ("apache-2.0", (), True, True, False),
        ("mit", (), True, False, True),
    ],
)
def test_classify_tier_byo(
    pkg_spdx: str,
    data_spdx: tuple[str, ...],
    featured: bool,
    gated: bool,
    private: bool,
) -> None:
    tier, _decision = classify_tier(
        pkg_spdx,
        data_spdx,
        featured=featured,
        gated=gated,
        private=private,
    )
    assert tier is StorageTier.BYO


@pytest.mark.parametrize(
    ("pkg_spdx", "data_spdx"),
    [
        ("cc-by-nd-4.0", ()),
        ("apache-2.0", ("cc-by-nd-4.0",)),
        ("gpl-3.0", ()),
        ("AGPL-3.0-only", ()),
        ("Custom-Unlisted-1.0", ()),
    ],
)
def test_classify_tier_refuses_disallowed_licenses(
    pkg_spdx: str,
    data_spdx: tuple[str, ...],
) -> None:
    with pytest.raises(UpstreamImportError) as exc_info:
        classify_tier(pkg_spdx, data_spdx)
    assert exc_info.value.code is ImportErrorCode.LICENSE_REFUSED
    assert exc_info.value.exit_code == 2


def test_require_byo_license_ack() -> None:
    # Tier 1 and Tier 2 do not require acknowledgement
    require_byo_license_ack(StorageTier.FEATURED, "Apache-2.0", None)
    require_byo_license_ack(StorageTier.LONG_TAIL, "MIT", None)

    # Tier 3 requires exact case-sensitive match after normalization
    require_byo_license_ack(StorageTier.BYO, "cc-by-nc-4.0", "CC-BY-NC-4.0")
    require_byo_license_ack(StorageTier.BYO, "CC-BY-NC-4.0", "CC-BY-NC-4.0")

    for bad_ack in (None, "", "yes", "true", "cc-by-nc-4.0", "Apache-2.0", "CC-BY-NC-4.0 "):
        with pytest.raises(UpstreamImportError) as exc_info:
            require_byo_license_ack(StorageTier.BYO, "CC-BY-NC-4.0", bad_ack)
        assert exc_info.value.code is ImportErrorCode.LICENSE_ACK_REQUIRED
        assert exc_info.value.exit_code == 2
