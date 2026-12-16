"""Nayana OCR corpus adapter — STRICTLY CODE-ONLY, BYO NON-COMMERCIAL (CC BY-NC 4.0).

Compliance boundary:
* ``commercial_use = False`` (``CC-BY-NC-4.0``, CognitiveLab).
* Sealing or registering with ``hosted=True`` is ALWAYS refused with ``corpus_license_not_hostable``.
* This repository contains ZERO Nayana data, ZERO Nayana manifests, and ZERO Nayana samples.
  Customers run ``index`` and ``seal --byo`` on their own infrastructure against their own bucket.
* Deterministic ``document-split-v1`` 80/10/10 split keeps all pages and languages of a document
  together in the same split.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from typing import Any

from ....media import Media
from ..index import DraftTask, IndexedTask
from ..manifest import CorpusLicense, RenderPolicy
from ..render import render_crop, render_page
from . import CorpusAdapter

_CC_BY_NC_4_TEXT_SHA = hashlib.sha256(b"CC-BY-NC-4.0:Nayana-OCR:CognitiveLab").hexdigest()
DOCUMENT_SPLIT_RULE = "document-split-v1"


def document_split_v1(document_id: str, *, seed: int = 0) -> str:
    """Deterministic 80/10/10 split from ``sha256('document-split-v1:<seed>:<document_id>')``."""
    digest = hashlib.sha256(f"{DOCUMENT_SPLIT_RULE}:{seed}:{document_id}".encode()).digest()
    bucket = int.from_bytes(digest[:8], "big") % 100
    if bucket < 80:
        return "train"
    if bucket < 90:
        return "validation"
    return "test"


class NayanaOcrAdapter(CorpusAdapter):
    name = "nayana_ocr"
    version = 1
    split_rule = DOCUMENT_SPLIT_RULE
    META_COLUMNS = (
        "row_key",
        "page_id",
        "document_id",
        "language",
        "text",
        "box",
        "region_id",
    )
    MEDIA_COLUMN = "image"
    ROW_KEY_COLUMN = "row_key"

    def license(self) -> CorpusLicense:
        return CorpusLicense(
            spdx="CC-BY-NC-4.0",
            commercial_use=False,
            text_sha256=_CC_BY_NC_4_TEXT_SHA,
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
        seed: int = 0,
    ) -> tuple[list[DraftTask], dict[str, int]]:
        page_id = str(row.get("page_id") or "").strip()
        doc_id = str(row.get("document_id") or "").strip()
        if not doc_id and page_id:
            # Derive document part of page_id (e.g. "<doc>_p001" -> "<doc>").
            doc_id = page_id.rsplit("_p", 1)[0]
        text = str(row.get("text") or "").strip()
        if not doc_id or not text:
            return [], {"missing_fields": 1}

        split = document_split_v1(doc_id, seed=seed)
        lang = str(row.get("language") or "und").strip()
        region_id = str(row.get("region_id") or "0").strip()
        row_key = str(row.get("row_key") or f"{page_id or doc_id}:{region_id}:{row_group}:{row_offset}")
        box = row.get("box")
        region = {"box": [float(v) for v in box]} if isinstance(box, (list, tuple)) and len(box) == 4 else None
        family = "crop_ocr" if region is not None else "page_ocr"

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
            prompt=f"Transcribe all visible {lang} text in the image accurately.",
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
