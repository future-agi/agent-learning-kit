"""FLEURS ASR/LID/Translation corpus adapter (CC BY 4.0, attribution to Google).

* Document unit: sentence ``id`` (never split across train/validation/test).
* Three task families:
  1. ``transcription`` (grouped by ``<lang>.transcription``, ``error_unit`` CER for 7 unspaced scripts else WER).
  2. ``language_id`` (pooled group key ``"language_id"`` with NO language in group key or public labels,
     and hash-shuffled ordinals so file order cannot leak the language!).
  3. ``translation`` (when ``translation`` + ``target_lang`` are present).
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from typing import Any

from ....media import Media
from ..index import DraftTask, IndexedTask
from ..manifest import CorpusLicense, RenderPolicy
from ..render import render_audio
from ..verdict import error_unit_for
from . import CorpusAdapter

_CC_BY_4_TEXT_SHA = hashlib.sha256(b"CC-BY-4.0:FLEURS:Google").hexdigest()
_VALID_SPLITS = frozenset({"train", "validation", "test"})


class FleursAdapter(CorpusAdapter):
    name = "fleurs"
    version = 1
    split_rule = "published-sentence-id"
    META_COLUMNS = (
        "row_key",
        "id",
        "lang",
        "split",
        "transcription",
        "raw_transcription",
        "translation",
        "target_lang",
        "num_samples",
        "sample_rate",
    )
    MEDIA_COLUMN = "audio"
    ROW_KEY_COLUMN = "row_key"

    def license(self) -> CorpusLicense:
        return CorpusLicense(
            spdx="CC-BY-4.0",
            commercial_use=True,
            text_sha256=_CC_BY_4_TEXT_SHA,
            attribution="Google FLEURS dataset contributors (CC BY 4.0)",
        )

    def public_labels(self, family: str, row: Mapping[str, Any]) -> dict[str, str]:
        if family == "language_id":
            # Language is the answer: NEVER expose language in public labels or group key.
            return {"family": "language_id"}
        lang = str(row.get("lang") or "").strip()
        if family == "translation":
            target = str(row.get("target_lang") or "en_us").strip()
            return {"family": "translation", "language": lang, "target_language": target}
        return {"family": "transcription", "language": lang}

    def shuffle_ordinals(self, group_key: str) -> bool:
        return group_key == "language_id"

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
        skips: dict[str, int] = {}
        split = str(row.get("split") or "").strip().lower()
        if split == "dev":
            split = "validation"
        if split not in _VALID_SPLITS:
            return [], {"invalid_split": 1}

        lang = str(row.get("lang") or "").strip()
        sent_id = row.get("id")
        if not lang or sent_id is None or str(sent_id).strip() == "":
            return [], {"missing_identity": 1}

        doc_id = str(sent_id).strip()
        row_key = str(row.get("row_key") or f"{lang}:{doc_id}:{row_group}:{row_offset}")
        transcription = str(row.get("transcription") or row.get("raw_transcription") or "").strip()
        if not transcription:
            return [], {"empty_transcription": 1}

        unit = error_unit_for(lang)
        emitted: list[DraftTask] = [
            DraftTask(
                source_file=source_file,
                row_group=row_group,
                row_offset=row_offset,
                row_key=row_key,
                document_id=doc_id,
                split=split,
                family="transcription",
                language=lang,
                region=None,
                prompt=f"Transcribe the {lang} audio recording verbatim.",
                metadata={"error_unit": unit, "normalization": "fleurs-normalized.v1"},
                reference=transcription,
                kind="text",
                public_labels=self.public_labels("transcription", row),
                group_key=f"{lang}.transcription",
            ),
            DraftTask(
                source_file=source_file,
                row_group=row_group,
                row_offset=row_offset,
                row_key=row_key,
                document_id=doc_id,
                split=split,
                family="language_id",
                language=None,  # withheld from observation metadata; language IS the reference
                region=None,
                prompt="Identify the spoken language code of this audio recording.",
                metadata={"normalization": "nfc-whitespace.v1"},
                reference=lang,
                kind="label",
                public_labels=self.public_labels("language_id", row),
                group_key="language_id",
            ),
        ]

        translation = str(row.get("translation") or "").strip()
        target_lang = str(row.get("target_lang") or "").strip()
        if translation and target_lang:
            emitted.append(
                DraftTask(
                    source_file=source_file,
                    row_group=row_group,
                    row_offset=row_offset,
                    row_key=row_key,
                    document_id=doc_id,
                    split=split,
                    family="translation",
                    language=lang,
                    region=None,
                    prompt=f"Translate the spoken {lang} audio into {target_lang}.",
                    metadata={
                        "target_language": target_lang,
                        "error_unit": error_unit_for(target_lang),
                        "normalization": "nfc-whitespace.v1",
                    },
                    reference=translation,
                    kind="text",
                    public_labels=self.public_labels("translation", row),
                    group_key=f"{lang}.translation.{target_lang}",
                )
            )
        return emitted, skips

    def render_observation(
        self,
        task: IndexedTask,
        raw_media: bytes,
        policy: RenderPolicy,
    ) -> tuple[Media, tuple[int, int] | None]:
        sample_slice = None
        if isinstance(task.region, Mapping) and isinstance(task.region.get("samples"), list):
            s = task.region["samples"]
            if len(s) == 2:
                sample_slice = (int(s[0]), int(s[1]))
        return render_audio(raw_media, policy, sample_slice=sample_slice), None
