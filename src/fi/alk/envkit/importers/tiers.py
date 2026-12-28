"""SPDX license normalization, storage tier classification, and BYO acknowledgement gate."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Final

from fi.alk.envkit.licenses import (
    LICENSE_TABLE,
    HostingPolicy,
    LicenseDecision,
    evaluate_licenses,
)

from .contracts import ImportErrorCode, StorageTier, UpstreamImportError

__all__ = [
    "SPDX_ALIASES",
    "classify_tier",
    "normalize_spdx",
    "require_byo_license_ack",
]

_SPDX_ID_RE: Final[re.Pattern[str]] = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9.+-]{0,63}\Z", re.ASCII
)

_UNKNOWN_MARKERS: Final[frozenset[str]] = frozenset(
    {
        "",
        "unknown",
        "other",
        "noassertion",
        "none",
        "n/a",
        "unspecified",
    }
)

# Case-insensitive mapping from common Hugging Face, GitHub, and ecosystem
# licence tags to canonical SPDX identifiers.
SPDX_ALIASES: Final[dict[str, str]] = {
    **{spdx.lower(): spdx for spdx in LICENSE_TABLE},
    "apache-2.0": "Apache-2.0",
    "apache-2": "Apache-2.0",
    "apache2": "Apache-2.0",
    "apache2.0": "Apache-2.0",
    "apache 2.0": "Apache-2.0",
    "apache_2.0": "Apache-2.0",
    "apache license 2.0": "Apache-2.0",
    "apache software license 2.0": "Apache-2.0",
    "mit": "MIT",
    "mit-license": "MIT",
    "mit license": "MIT",
    "bsd-2-clause": "BSD-2-Clause",
    "bsd-2": "BSD-2-Clause",
    "bsd 2-clause": "BSD-2-Clause",
    "bsd_2_clause": "BSD-2-Clause",
    "bsd-3-clause": "BSD-3-Clause",
    "bsd-3": "BSD-3-Clause",
    "bsd 3-clause": "BSD-3-Clause",
    "bsd_3_clause": "BSD-3-Clause",
    "bsd": "BSD-3-Clause",
    "isc": "ISC",
    "isc-license": "ISC",
    "cc0-1.0": "CC0-1.0",
    "cc0": "CC0-1.0",
    "cc0 1.0": "CC0-1.0",
    "cc-by-4.0": "CC-BY-4.0",
    "cc-by-4": "CC-BY-4.0",
    "cc by 4.0": "CC-BY-4.0",
    "cc-by": "CC-BY-4.0",
    "cc-by-sa-4.0": "CC-BY-SA-4.0",
    "cc-by-sa-4": "CC-BY-SA-4.0",
    "cc by-sa 4.0": "CC-BY-SA-4.0",
    "cc-by-sa": "CC-BY-SA-4.0",
    "cc-by-nc-4.0": "CC-BY-NC-4.0",
    "cc-by-nc-4": "CC-BY-NC-4.0",
    "cc by-nc 4.0": "CC-BY-NC-4.0",
    "cc-by-nc": "CC-BY-NC-4.0",
    "cc-by-nc-sa-4.0": "CC-BY-NC-SA-4.0",
    "cc-by-nc-sa-4": "CC-BY-NC-SA-4.0",
    "cc by-nc-sa 4.0": "CC-BY-NC-SA-4.0",
    "cc-by-nc-sa": "CC-BY-NC-SA-4.0",
    "cc-by-nd-4.0": "CC-BY-ND-4.0",
    "cc-by-nd-4": "CC-BY-ND-4.0",
    "cc by-nd 4.0": "CC-BY-ND-4.0",
    "cc-by-nd": "CC-BY-ND-4.0",
    "cdla-permissive-2.0": "CDLA-Permissive-2.0",
    "cdla-permissive-2": "CDLA-Permissive-2.0",
    "odc-by": "ODC-By-1.0",
    "odc-by-1.0": "ODC-By-1.0",
    "odbl": "ODbL-1.0",
    "odbl-1.0": "ODbL-1.0",
    "odc-odbl-1.0": "ODbL-1.0",
    "licenseref-proprietary": "LicenseRef-Proprietary",
    "proprietary": "LicenseRef-Proprietary",
    "gpl-3.0": "GPL-3.0-only",
    "gpl-3.0-only": "GPL-3.0-only",
    "gpl-3.0-or-later": "GPL-3.0-or-later",
    "gplv3": "GPL-3.0-only",
    "gpl-2.0": "GPL-2.0-only",
    "gpl-2.0-only": "GPL-2.0-only",
    "gplv2": "GPL-2.0-only",
    "agpl-3.0": "AGPL-3.0-only",
    "agpl-3.0-only": "AGPL-3.0-only",
    "agplv3": "AGPL-3.0-only",
    "lgpl-3.0": "LGPL-3.0-only",
    "lgpl-3.0-only": "LGPL-3.0-only",
    "mpl-2.0": "MPL-2.0",
    "unlicense": "Unlicense",
    "wtfpl": "WTFPL",
}


def normalize_spdx(raw: str | None) -> str:
    """Normalize a Hugging Face / GitHub license tag to canonical SPDX form.

    Raises ``UpstreamImportError(ImportErrorCode.LICENSE_UNKNOWN)`` when the
    license is absent, empty, or marked unknown/other/noassertion.
    """
    if raw is None or not isinstance(raw, str):
        raise UpstreamImportError(
            ImportErrorCode.LICENSE_UNKNOWN,
            "Upstream license metadata is missing.",
            "Ensure the upstream repository declares a recognized SPDX license before importing.",
            exit_code=2,
        )

    cleaned = raw.strip()
    if cleaned.lower().startswith("license:"):
        cleaned = cleaned[len("license:") :].strip()

    key = " ".join(cleaned.lower().split())
    if key in _UNKNOWN_MARKERS:
        raise UpstreamImportError(
            ImportErrorCode.LICENSE_UNKNOWN,
            f"Upstream license {raw!r} is unknown or unspecified.",
            "Declare an explicit SPDX license identifier on the upstream repository.",
            exit_code=2,
        )

    canonical = SPDX_ALIASES.get(key)
    if canonical is not None:
        return canonical

    if _SPDX_ID_RE.fullmatch(cleaned):
        return cleaned

    raise UpstreamImportError(
        ImportErrorCode.LICENSE_UNKNOWN,
        f"Unrecognized upstream license identifier {raw!r}.",
        "Use a canonical SPDX identifier (for example 'Apache-2.0', 'MIT', or 'CC-BY-4.0').",
        exit_code=2,
    )


def classify_tier(
    package_spdx: str,
    data_spdx: Sequence[str] = (),
    *,
    featured: bool = False,
    gated: bool = False,
    private: bool = False,
) -> tuple[StorageTier, LicenseDecision]:
    """Classify an upstream environment into StorageTier (1/2/3) via ``evaluate_licenses``.

    - ``HostingPolicy.REFUSED`` -> raises ``UpstreamImportError(LICENSE_REFUSED)``
    - ``HostingPolicy.BYO_ONLY``, ``HostingPolicy.PRIVATE``, ``gated=True``, or ``private=True`` -> ``StorageTier.BYO``
    - ``HostingPolicy.HOSTED`` + ``featured=True`` -> ``StorageTier.FEATURED``
    - ``HostingPolicy.HOSTED`` + ``featured=False`` -> ``StorageTier.LONG_TAIL``
    """
    normalized_package = normalize_spdx(package_spdx)
    normalized_data = tuple(normalize_spdx(item) for item in data_spdx)
    decision = evaluate_licenses(normalized_package, normalized_data)

    if decision.hosting is HostingPolicy.REFUSED:
        refused = ", ".join(decision.refused_licenses) or normalized_package
        raise UpstreamImportError(
            ImportErrorCode.LICENSE_REFUSED,
            f"Upstream license(s) refused by hosting policy: {refused}.",
            "Only Future AGI supported SPDX licenses may be imported (see docs/env-import.md).",
            exit_code=2,
        )

    if (
        decision.hosting in (HostingPolicy.BYO_ONLY, HostingPolicy.PRIVATE)
        or gated
        or private
    ):
        return StorageTier.BYO, decision

    if featured:
        return StorageTier.FEATURED, decision
    return StorageTier.LONG_TAIL, decision


def require_byo_license_ack(
    tier: StorageTier,
    resolved_spdx: str,
    license_ack: str | None,
) -> None:
    """Enforce explicit case-sensitive SPDX acknowledgement for Tier 3 (BYO) imports.

    The acknowledgement is checked in-memory only and must NEVER be persisted.
    """
    normalized_spdx = normalize_spdx(resolved_spdx)
    if tier is not StorageTier.BYO:
        return

    if not isinstance(license_ack, str) or license_ack != normalized_spdx:
        raise UpstreamImportError(
            ImportErrorCode.LICENSE_ACK_REQUIRED,
            f"Tier 3 (BYO) upstream requires explicit license acknowledgement matching {normalized_spdx!r} exactly.",
            f"Re-run with '--accept-license {normalized_spdx}'.",
            exit_code=2,
        )
