# Portions adapted from FineEnvs 01-latex-ocr (BSD-3-Clause, Meta Platforms, Inc. & Hugging Face, Inc.); see LICENSES/BSD-3-Clause-FineEnvs-latex-ocr.txt and NOTICE.
"""LaTeX OCR corpus adapters: BYO-only ``latex_ocr`` and hosted CC0 ``latex_ocr_fixture``.

Compliance boundary:
* Upstream ``unsloth/LaTeX_OCR`` carries no established data license (the upstream
  ``01-latex-ocr/envs/latex_ocr/LICENSE`` is BSD-3-Clause for the environment code only).
* :class:`LatexOcrAdapter` therefore defaults to ``spdx="UNVERIFIED"`` and
  ``commercial_use=False`` so hosted sealing is ALWAYS refused with
  ``corpus_license_unverified``. Zero upstream dataset bytes are shipped in this repo.
* :class:`LatexOcrFixtureAdapter` serves our self-minted 240-expression CC0-1.0 fixture pack
  (produced by ``scripts/mint_latex_fixture.py``), with ``commercial_use=True`` and the
  canonical ``CC0-1.0`` SPDX text digest so it can be sealed and hosted cleanly.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ....media import Media
from ...releases import ReleaseError
from ..index import DraftTask, IndexedTask
from ..licenses import license_text_sha256
from ..manifest import UNVERIFIED_SPDX, CorpusLicense, RenderPolicy
from ..render import render_page
from . import CorpusAdapter

# Verbatim prompt from FineEnvs 01-latex-ocr/envs/latex_ocr/server/latex_ocr_environment.py:62-66.
LATEX_OCR_PROMPT = (
    "Transcribe the mathematical expression in this image into LaTeX. "
    "Return only the LaTeX source, with no surrounding text or code fences."
)

LATEX_OCR_FAMILY = "image_to_latex"
_UNVERIFIED_SENTINEL_SHA256 = "0" * 64
_VALID_SPLITS = frozenset({"train", "validation", "test"})


class LatexOcrAdapter(CorpusAdapter):
    """BYO-only LaTeX OCR corpus adapter for ``unsloth/LaTeX_OCR``-shaped Parquet datasets.

    Defaults to ``spdx="UNVERIFIED"`` and ``commercial_use=False`` so hosted sealing is always
    refused. Customers bringing their own licensed dataset may pass an explicit verified
    ``license_info`` when constructing the adapter or sealing with ``hosted=False``.
    """

    name = "latex_ocr"
    version = 1
    split_rule = "published"
    META_COLUMNS = ("row_key", "id", "split", "text")
    MEDIA_COLUMN = "image"
    ROW_KEY_COLUMN = "row_key"
    evaluation_only = False
    byo_only: bool = True

    def __init__(self, *, license_info: CorpusLicense | None = None) -> None:
        self._license_override = license_info

    def validate_hosted_allowed(self, *, hosted: bool = True) -> None:
        """Enforce ``byo_only=True`` strictly so BYO-only adapters never seal for hosting."""
        if hosted and self.byo_only:
            raise ReleaseError(
                "corpus_byo_only",
                f"corpus adapter {self.name!r} is strictly BYO-only and cannot be sealed "
                "for hosted serving; use hosted=False for BYO or latex_ocr_fixture for hosted CC0.",
            )

    def license(self) -> CorpusLicense:
        if self._license_override is not None:
            if self.byo_only and self._license_override.commercial_use:
                # P2-L: Enforce byo_only=True even when a caller supplies a custom license_info
                # so validate_license(adapter.license(), hosted=True) always refuses hosted sealing.
                return self._license_override.model_copy(update={"commercial_use": False})
            return self._license_override
        return CorpusLicense(
            spdx=UNVERIFIED_SPDX,
            commercial_use=False,
            text_sha256=_UNVERIFIED_SENTINEL_SHA256,
            attribution=(
                "unsloth/LaTeX_OCR (upstream data license unestablished — "
                "BYO only; hosted sealing refused)"
            ),
        )

    def public_labels(self, family: str, row: Mapping[str, Any]) -> dict[str, str]:
        del row
        return {"family": family}

    def tasks(
        self,
        row: Mapping[str, Any],
        *,
        source_file: int,
        row_group: int,
        row_offset: int,
        seed: int = 0,
    ) -> tuple[list[DraftTask], dict[str, int]]:
        del seed
        split = str(row.get("split") or "").strip().lower()
        if split in ("dev", "val"):
            split = "validation"
        if split not in _VALID_SPLITS:
            return [], {"invalid_split": 1}

        text = str(row.get("text") or "").strip()
        if not text:
            return [], {"empty_text": 1}

        raw_id = row.get("id")
        doc_id = str(raw_id).strip() if raw_id is not None and str(raw_id).strip() else ""
        raw_key = row.get("row_key")
        row_key_str = str(raw_key).strip() if raw_key is not None and str(raw_key).strip() else ""
        if not doc_id:
            doc_id = row_key_str
        if not doc_id:
            return [], {"missing_identity": 1}

        row_key = row_key_str or f"{split}:{doc_id}:{row_group}:{row_offset}"
        task = DraftTask(
            source_file=source_file,
            row_group=row_group,
            row_offset=row_offset,
            row_key=row_key,
            document_id=doc_id,
            split=split,
            family=LATEX_OCR_FAMILY,
            language=None,
            region=None,
            prompt=LATEX_OCR_PROMPT,
            metadata={"normalization": "latex-ocr.v1", "error_unit": "cer"},
            reference=text,
            kind="text",
            public_labels=self.public_labels(LATEX_OCR_FAMILY, row),
            group_key=LATEX_OCR_FAMILY,
        )
        return [task], {}

    def render_observation(
        self,
        task: IndexedTask,
        raw_media: bytes,
        policy: RenderPolicy,
    ) -> tuple[Media, tuple[int, int] | None]:
        del task
        media, _scale, size = render_page(raw_media, policy)
        return media, size


class LatexOcrFixtureAdapter(LatexOcrAdapter):
    """Hosted CC0-1.0 adapter for the self-minted Future AGI LaTeX-OCR fixture pack."""

    name = "latex_ocr_fixture"
    version = 1
    split_rule = "published"
    byo_only: bool = False

    def license(self) -> CorpusLicense:
        return CorpusLicense(
            spdx="CC0-1.0",
            commercial_use=True,
            text_sha256=license_text_sha256("CC0-1.0"),
            attribution="Future AGI synthetic LaTeX-OCR fixture pack (CC0-1.0)",
        )


__all__ = [
    "LATEX_OCR_FAMILY",
    "LATEX_OCR_PROMPT",
    "LatexOcrAdapter",
    "LatexOcrFixtureAdapter",
]
