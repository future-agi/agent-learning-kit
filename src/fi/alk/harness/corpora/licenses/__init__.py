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

SYNTHETIC_LICENSE_SPDX = "LicenseRef-FutureAGI-Synthetic"
_SYNTHETIC_LICENSE_TEXT: bytes = (
    "Future AGI Synthetic Corpus License (LicenseRef-FutureAGI-Synthetic)\n"
    "\n"
    "Copyright (c) Future AGI, Inc.\n"
    "\n"
    "1. Scope. This license applies to synthetic evaluation and training corpora\n"
    "   generated programmatically by the Future AGI Agent Learning Kit (ALK)\n"
    "   Synthetic Modality Engine.\n"
    "2. Commercial Hosting & Use. Subject to Section 3, Future AGI and licensed\n"
    "   customers may host, reproduce, evaluate, and train models on synthetic\n"
    "   corpora generated solely from permissive assets and local generators.\n"
    "3. Cloud TTS Restriction. Any synthetic audio corpus generated using a\n"
    "   third-party cloud text-to-speech provider (including Vertex, Gemini,\n"
    "   Cartesia, or OpenAI) is marked evaluation_only=true by default and may\n"
    "   not be used for model training unless the customer has explicitly opted\n"
    "   in under applicable enterprise provider terms.\n"
    "4. Attribution & Provenance. Sealed corpus bundles MUST retain proofs.json\n"
    "   recording the SynthSpec digest, generator versions, fonts, and TTS\n"
    "   backend provenance.\n"
).encode("utf-8")

_CUSTOM_TEXTS: dict[str, bytes] = {
    SYNTHETIC_LICENSE_SPDX: _SYNTHETIC_LICENSE_TEXT,
}
CUSTOM_LICENSE_TEXTS: Mapping[str, bytes] = MappingProxyType(_CUSTOM_TEXTS)
CUSTOM_LICENSE_SHA256: Mapping[str, str] = MappingProxyType(
    {spdx: hashlib.sha256(raw).hexdigest() for spdx, raw in _CUSTOM_TEXTS.items()}
)


def license_text_sha256(spdx: str) -> str:
    """Return the lowercase 64-hex SHA-256 digest of the canonical SPDX or LicenseRef text.

    Raises :class:`KeyError` for unknown or unverified SPDX identifiers so adapters
    cannot ship fabricated hashes.
    """
    if isinstance(spdx, str):
        if spdx in SPDX_TEXTS:
            return hashlib.sha256(SPDX_TEXTS[spdx]).hexdigest()
        if spdx in CUSTOM_LICENSE_TEXTS:
            return hashlib.sha256(CUSTOM_LICENSE_TEXTS[spdx]).hexdigest()
    supported = sorted(set(SPDX_TEXTS) | set(CUSTOM_LICENSE_TEXTS))
    raise KeyError(
        f"Unknown SPDX license identifier {spdx!r}; supported: {supported}"
    )


__all__ = [
    "CUSTOM_LICENSE_SHA256",
    "CUSTOM_LICENSE_TEXTS",
    "SPDX_IDS",
    "SPDX_SHA256",
    "SPDX_TEXTS",
    "SYNTHETIC_LICENSE_SPDX",
    "license_text_sha256",
]
