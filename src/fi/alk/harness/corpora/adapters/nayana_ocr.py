"""Nayana OCR corpus adapter — STRICTLY CODE-ONLY, BYO NON-COMMERCIAL (CC BY-NC 4.0).

Compliance boundary:
* ``commercial_use = False`` (``CC-BY-NC-4.0``, CognitiveLab).
* Sealing or registering with ``hosted=True`` is ALWAYS refused with ``corpus_license_not_hostable``.
* This repository contains ZERO Nayana data, ZERO Nayana manifests, and ZERO Nayana samples.
  Customers run ``prep``, ``index``, and ``seal --byo`` on their own infrastructure against
  their own bucket.
* Deterministic ``document-split-v1`` 80/10/10 split keeps all pages, languages, regions, and
  VQA questions of a document together in the same split.
* Unified upstream canonical families: ``section_ocr``, ``page_ocr``, ``mcq_vqa``,
  ``layout_detection``, and ``descriptive_vqa`` (group keys ``{lang}.{family}``).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from ....media import Media
from ..index import DraftTask, IndexedTask
from ..licenses import license_text_sha256
from ..manifest import CorpusLicense, RenderPolicy
from ..prep.nayana import (
    NAYANA_DOCUMENT_SPLIT_RULE,
    NAYANA_FAMILIES,
    descriptive_vqa_prompt,
    document_split_v1,
    layout_detection_prompt,
    mcq_vqa_prompt,
    page_ocr_prompt,
    section_ocr_prompt,
)
from ..render import render_crop, render_page
from . import CorpusAdapter

DOCUMENT_SPLIT_RULE = NAYANA_DOCUMENT_SPLIT_RULE
CANONICAL_OCR_FAMILIES: tuple[str, ...] = NAYANA_FAMILIES

_FAMILY_KINDS: dict[str, str] = {
    "section_ocr": "text",
    "page_ocr": "text",
    "mcq_vqa": "choice",
    "layout_detection": "boxes",
    "descriptive_vqa": "text",
}


class NayanaOcrAdapter(CorpusAdapter):
    name = "nayana_ocr"
    version = 2
    split_rule = DOCUMENT_SPLIT_RULE
    default_seed = 42
    META_COLUMNS = (
        "row_key",
        "page_id",
        "document_id",
        "split",
        "language",
        "family",
        "unit",
        "text",
        "prompt",
        "box",
        "region_id",
        "question",
        "options",
        "page_width",
        "page_height",
    )
    MEDIA_COLUMN = "image"
    ROW_KEY_COLUMN = "row_key"

    def license(self) -> CorpusLicense:
        return CorpusLicense(
            spdx="CC-BY-NC-4.0",
            commercial_use=False,
            text_sha256=license_text_sha256("CC-BY-NC-4.0"),
            attribution="CognitiveLab Nayana OCR (CC BY-NC 4.0 — non-commercial BYO only)",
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
        seed: int | None = None,
    ) -> tuple[list[DraftTask], dict[str, int]]:
        page_id = str(row.get("page_id") or "").strip()
        doc_id = str(row.get("document_id") or "").strip()
        if not doc_id and page_id:
            if "_page_" in page_id:
                doc_id = page_id.rsplit("_page_", 1)[0]
            else:
                doc_id = page_id.rsplit("_p", 1)[0]
        text = str(row.get("text") or "").strip()
        if not doc_id or not text:
            return [], {"missing_fields": 1}

        raw_split = str(row.get("split") or "").strip().lower()
        if raw_split == "val":
            raw_split = "validation"
        if raw_split in ("train", "validation", "test"):
            split = raw_split
        else:
            effective_seed = self.default_seed if seed is None else int(seed)
            split = document_split_v1(doc_id, seed=effective_seed)
        lang = str(row.get("language") or "und").strip()
        unit = str(row.get("unit") or row.get("region_id") or "0").strip()
        box = row.get("box")
        region = (
            {"box": [float(v) for v in box]}
            if isinstance(box, (list, tuple)) and len(box) == 4
            else None
        )

        raw_family = str(row.get("family") or "").strip()
        if raw_family:
            family = raw_family
        else:
            family = "section_ocr" if region is not None else "page_ocr"

        if family not in _FAMILY_KINDS:
            return [], {"unsupported_family": 1}

        row_key = str(
            row.get("row_key") or f"{page_id or doc_id}:{family}:{unit}:{row_group}:{row_offset}"
        )
        prompt = str(row.get("prompt") or "").strip()
        metadata: dict[str, Any] = {"normalization": "nfc-whitespace.v1"}

        page_width = row.get("page_width")
        page_height = row.get("page_height")
        width_int = int(page_width) if isinstance(page_width, int) and not isinstance(page_width, bool) else None
        height_int = int(page_height) if isinstance(page_height, int) and not isinstance(page_height, bool) else None

        if family == "section_ocr":
            if not prompt:
                prompt = section_ocr_prompt(lang)
        elif family == "page_ocr":
            region = None
            if not prompt:
                prompt = page_ocr_prompt(lang)
        elif family == "mcq_vqa":
            region = None
            question = str(row.get("question") or "").strip()
            raw_options = row.get("options")
            if isinstance(raw_options, str) and raw_options.strip():
                try:
                    opts = json.loads(raw_options)
                except ValueError:
                    opts = []
            elif isinstance(raw_options, list):
                opts = raw_options
            else:
                opts = []
            if question:
                metadata["question"] = question
            if isinstance(opts, list) and opts:
                metadata["options"] = [str(o) for o in opts]
            if not prompt:
                if not question or not isinstance(opts, list) or len(opts) < 2:
                    return [], {"invalid_mcq": 1}
                prompt = mcq_vqa_prompt(question, [str(o) for o in opts])
        elif family == "layout_detection":
            region = None
            if width_int is not None and height_int is not None:
                metadata["page_width"] = width_int
                metadata["page_height"] = height_int
                metadata["image_width"] = width_int
                metadata["image_height"] = height_int
            if not prompt:
                prompt = layout_detection_prompt(width_int, height_int)
        elif family == "descriptive_vqa":
            region = None
            question = str(row.get("question") or "").strip()
            if not prompt:
                if not question:
                    return [], {"invalid_descriptive_vqa": 1}
                prompt = descriptive_vqa_prompt(question, lang)
            metadata["question"] = question or prompt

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
            prompt=prompt,
            metadata=metadata,
            reference=text,
            kind=_FAMILY_KINDS[family],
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
    "CANONICAL_OCR_FAMILIES",
    "DOCUMENT_SPLIT_RULE",
    "NayanaOcrAdapter",
    "document_split_v1",
]
