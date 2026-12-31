"""Sarvam Indic OCR corpus adapter (Apache-2.0, ``evaluation_only=True``).

Sarvam has no train split; it ships strictly for held-out evaluation. Missing-image rows are
counted and skipped at index time; JPEG crops stored under PNG extensions are decoded safely by PIL
and re-encoded cleanly through :func:`render_crop` or :func:`render_page`.

Unified family naming (C9): publishes ``section_ocr`` (matching upstream ``indic_ocr_bench.py``
and :class:`~fi.alk.harness.corpora.adapters.nayana_ocr.NayanaOcrAdapter`) with group keys
``{lang}.section_ocr``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ....media import Media
from ..index import DraftTask, IndexedTask
from ..licenses import license_text_sha256
from ..manifest import CorpusLicense, RenderPolicy
from ..prep.nayana import section_ocr_prompt
from ..render import render_crop, render_page
from . import CorpusAdapter

SARVAM_CANONICAL_FAMILY = "section_ocr"


class SarvamOcrAdapter(CorpusAdapter):
    name = "sarvam_ocr"
    version = 2
    split_rule = "published-eval-only"
    META_COLUMNS = (
        "row_key",
        "sample_id",
        "document_id",
        "split",
        "language",
        "text",
        "box",
        "has_image",
    )
    MEDIA_COLUMN = "image"
    ROW_KEY_COLUMN = "row_key"
    evaluation_only = True

    def license(self) -> CorpusLicense:
        return CorpusLicense(
            spdx="Apache-2.0",
            commercial_use=True,
            text_sha256=license_text_sha256("Apache-2.0"),
            attribution="Sarvam AI Indic OCR benchmark (Apache-2.0)",
        )

    def public_labels(self, family: str, row: Mapping[str, Any]) -> dict[str, str]:
        lang = str(row.get("language") or "und").strip()
        return {"family": family, "language": lang}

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
        if row.get("has_image") is False:
            return [], {"missing_image": 1}
        split = str(row.get("split") or "test").strip().lower()
        if split == "small":
            split = "validation"
        if split not in ("validation", "test"):
            return [], {"non_eval_split": 1}

        sample_id = str(row.get("sample_id") or "").strip()
        doc_id = str(row.get("document_id") or sample_id).strip()
        text = str(row.get("text") or "").strip()
        if not doc_id or not text:
            return [], {"missing_fields": 1}

        lang = str(row.get("language") or "und").strip()
        row_key = str(row.get("row_key") or sample_id or f"{doc_id}:{row_group}:{row_offset}")
        box = row.get("box")
        region = (
            {"box": [float(v) for v in box]}
            if isinstance(box, (list, tuple)) and len(box) == 4
            else None
        )
        family = SARVAM_CANONICAL_FAMILY
        task = DraftTask(
            source_file=source_file,
            row_group=row_group,
            row_offset=row_offset,
            row_key=row_key,
            document_id=doc_id,
            split=split,
            family=family,
            language=lang,
            region=region,
            prompt=section_ocr_prompt(lang),
            metadata={"normalization": "nfc-whitespace.v1"},
            reference=text,
            kind="text",
            public_labels=self.public_labels(family, row),
            group_key=f"{lang}.{family}",
        )
        return [task], {}

    def render_observation(
        self,
        task: IndexedTask,
        raw_media: bytes,
        policy: RenderPolicy,
    ) -> tuple[Media, tuple[int, int] | None]:
        if isinstance(task.region, Mapping) and isinstance(task.region.get("box"), list):
            return render_crop(raw_media, task.region["box"], policy)
        media, _scale, size = render_page(raw_media, policy)
        return media, size


__all__ = [
    "SARVAM_CANONICAL_FAMILY",
    "SarvamOcrAdapter",
]
