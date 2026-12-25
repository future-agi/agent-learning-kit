"""FLEURS ASR/LID/Translation corpus adapter (CC BY 4.0, attribution to Google).

* Document unit: sentence ``id`` (never split across train/validation/test); per-recording identity
  in ``row_key`` uses ``recording_id(path)`` so distinct speakers reading the same sentence remain
  distinct rows.
* Canonical ASR task families:
  1. ``transcription`` (grouped by ``<lang>.transcription``, ``error_unit`` CER for 7 unspaced
     scripts else WER; normalized reference).
  2. ``verbatim_transcription`` (grouped by ``<lang>.verbatim_transcription``, reference
     ``raw_transcription`` preserving capitalization, punctuation, and numerals; NFKC-only).
  3. ``language_id`` (pooled group key ``"language_id"`` with NO language in group key or public
     labels, and hash-shuffled ordinals so file order cannot leak the language!).
  4. Optional ``translation`` (when ``translation`` + ``target_lang`` are present).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ....media import Media
from ..index import DraftTask, IndexedTask
from ..licenses import license_text_sha256
from ..manifest import CorpusLicense, RenderPolicy
from ..render import render_audio
from ..verdict import error_unit_for
from . import CorpusAdapter

_VALID_SPLITS = frozenset({"train", "validation", "test"})
CANONICAL_ASR_FAMILIES: tuple[str, ...] = (
    "transcription",
    "verbatim_transcription",
    "language_id",
)

TRANSCRIPTION_PROMPT_TEMPLATE = (
    "Transcribe this {name} speech. Return only the transcription, in {name}, "
    "lowercased and without punctuation."
)
VERBATIM_TRANSCRIPTION_PROMPT_TEMPLATE = (
    "Transcribe this {name} speech exactly as spoken, in {name}, preserving "
    "capitalization, punctuation, and numerals. Return only the transcription."
)
LANGUAGE_ID_PROMPT = (
    "Identify the language of this speech. Return only its FLEURS code, for "
    "example en_us or hi_in."
)


class FleursAdapter(CorpusAdapter):
    name = "fleurs"
    version = 2
    split_rule = "published-sentence-id"
    META_COLUMNS = (
        "row_key",
        "id",
        "recording_id",
        "path",
        "lang",
        "language",
        "language_name",
        "split",
        "transcription",
        "raw_transcription",
        "verbatim_transcription",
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
            text_sha256=license_text_sha256("CC-BY-4.0"),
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
        return {"family": family, "language": lang}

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

        sent_id_str = str(sent_id).strip()
        # Scope sentence-id split isolation per language: google/fleurs publishes independent
        # train/validation/test splits per language over the shared 0..2008 FLORES sentence IDs
        # (0 within-language leaks across all 102 languages; 407 cross-language split differences).
        doc_id = f"{lang}:{sent_id_str}"
        rec_id = str(row.get("recording_id") or "").strip()
        row_key = str(
            row.get("row_key")
            or (f"{lang}:{split}:{rec_id}" if rec_id else f"{lang}:{sent_id_str}:{row_group}:{row_offset}")
        )
        lang_name = str(row.get("language_name") or lang).strip()

        raw_transcription = str(
            row.get("raw_transcription") or row.get("verbatim_transcription") or ""
        ).strip()
        transcription = str(row.get("transcription") or raw_transcription or "").strip()
        if not transcription and not raw_transcription:
            return [], {"empty_transcription": 1}

        unit = error_unit_for(lang)
        emitted: list[DraftTask] = []

        if transcription:
            emitted.append(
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
                    prompt=TRANSCRIPTION_PROMPT_TEMPLATE.format(name=lang_name),
                    metadata={"error_unit": unit, "normalization": "fleurs-normalized.v1"},
                    reference=transcription,
                    kind="text",
                    public_labels=self.public_labels("transcription", row),
                    group_key=f"{lang}.transcription",
                )
            )

        if raw_transcription:
            emitted.append(
                DraftTask(
                    source_file=source_file,
                    row_group=row_group,
                    row_offset=row_offset,
                    row_key=row_key,
                    document_id=doc_id,
                    split=split,
                    family="verbatim_transcription",
                    language=lang,
                    region=None,
                    prompt=VERBATIM_TRANSCRIPTION_PROMPT_TEMPLATE.format(name=lang_name),
                    metadata={"error_unit": unit, "normalization": "fleurs-verbatim-nfkc.v1"},
                    reference=raw_transcription,
                    kind="text",
                    public_labels=self.public_labels("verbatim_transcription", row),
                    group_key=f"{lang}.verbatim_transcription",
                )
            )

        emitted.append(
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
                prompt=LANGUAGE_ID_PROMPT,
                metadata={"normalization": "nfc-whitespace.v1"},
                reference=lang,
                kind="label",
                public_labels=self.public_labels("language_id", row),
                group_key="language_id",
            )
        )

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


__all__ = [
    "CANONICAL_ASR_FAMILIES",
    "LANGUAGE_ID_PROMPT",
    "TRANSCRIPTION_PROMPT_TEMPLATE",
    "VERBATIM_TRANSCRIPTION_PROMPT_TEMPLATE",
    "FleursAdapter",
]
