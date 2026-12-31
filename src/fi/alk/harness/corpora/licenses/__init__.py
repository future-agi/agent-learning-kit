"""Canonical SPDX full license texts and SHA-256 digests for corpus manifests.

Every committed ``<SPDX>.txt`` file in this package is the verbatim canonical SPDX
license text (LF line endings, no trailing-whitespace normalisation) from
``spdx/license-list-data``. Corpus adapters MUST obtain ``CorpusLicense.text_sha256``
via :func:`license_text_sha256` rather than hashing placeholder strings, so Platform's
licence acknowledgement gate binds users to the real legal text.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType

SPDX_IDS: tuple[str, ...] = (
    "CC0-1.0",
    "CC-BY-4.0",
    "CC-BY-SA-4.0",
    "CC-BY-NC-4.0",
    "Apache-2.0",
    "MIT",
    "OFL-1.1",
)

_LICENSE_DIR = Path(__file__).resolve().parent


def _load_spdx_texts() -> dict[str, bytes]:
    texts: dict[str, bytes] = {}
    for spdx in SPDX_IDS:
        path = _LICENSE_DIR / f"{spdx}.txt"
        raw = path.read_bytes()
        if b"\r" in raw:
            raise ValueError(f"canonical SPDX text {path.name!r} must use LF line endings only")
        if not raw:
            raise ValueError(f"canonical SPDX text {path.name!r} is empty")
        texts[spdx] = raw
    return texts


_TEXTS: dict[str, bytes] = _load_spdx_texts()
SPDX_TEXTS: Mapping[str, bytes] = MappingProxyType(_TEXTS)
SPDX_SHA256: Mapping[str, str] = MappingProxyType(
    {spdx: hashlib.sha256(raw).hexdigest() for spdx, raw in _TEXTS.items()}
)


def license_text_sha256(spdx: str) -> str:
    """Return the lowercase 64-hex SHA-256 digest of the canonical SPDX license text.

    Raises :class:`KeyError` for unknown or unverified SPDX identifiers so adapters
    cannot ship fabricated hashes.
    """
    if not isinstance(spdx, str) or spdx not in SPDX_TEXTS:
        raise KeyError(
            f"Unknown SPDX license identifier {spdx!r}; supported: {sorted(SPDX_TEXTS)}"
        )
    return hashlib.sha256(SPDX_TEXTS[spdx]).hexdigest()


__all__ = [
    "SPDX_IDS",
    "SPDX_SHA256",
    "SPDX_TEXTS",
    "license_text_sha256",
]
