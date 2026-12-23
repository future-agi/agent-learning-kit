"""Raw ``google/fleurs`` Parquet preparation into ALK adapter-schema Parquet files.

Ported from FineEnvs ``06-multilingual/asr/envs/multilingual_asr/data/{schema,tasks,prepare}.py``
(Apache-2.0):

* Utterance identity is ``recording_id(path)`` (filename stem/name from ``path``), **never**
  sentence ``id`` — FLEURS' ``id`` is shared by multiple speakers reading the same sentence
  (e.g. ``hi_in`` test has 418 rows under 265 sentence ids).
* Sample rate is strictly 16,000 Hz; utterances outside ``[0.5, 60.0]`` seconds are dropped.
* ``source_license`` is pinned to ``"cc-by-4.0"``.
* Produces both ``transcription`` (normalized) and ``verbatim_transcription`` /
  ``raw_transcription`` fields for :class:`~fi.alk.harness.corpora.adapters.fleurs.FleursAdapter`.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

FLEURS_SAMPLING_RATE = 16_000
FLEURS_MIN_SECONDS = 0.5
FLEURS_MAX_SECONDS = 60.0
FLEURS_SOURCE_LICENSE = "cc-by-4.0"
FLEURS_SPLITS: tuple[str, ...] = ("train", "validation", "test")
FLEURS_FAMILIES: tuple[str, ...] = ("transcription", "verbatim_transcription", "language_id")

_LANG_CODE_RE = re.compile(r"^[a-z]{2,4}(_[A-Za-z0-9]+)+$")
_SPLIT_PREFIX_RE = re.compile(r"^(train|validation|dev|test)(?:[-_.]|$)", re.IGNORECASE)


def language_code(language: str) -> str:
    """Validate a FLEURS language code such as ``en_us``, ``hi_in``, ``ja_jp``, or ``es_419``."""
    if not isinstance(language, str) or not _LANG_CODE_RE.fullmatch(language.strip()):
        raise ValueError(f"Unrecognized FLEURS language code: {language!r}")
    return language.strip()


def recording_id(path: Any) -> str:
    """Return the per-recording identifier from a FLEURS ``path`` column.

    FLEURS' ``id`` column is a sentence id shared across speakers (``hi_in`` test has 418 rows
    under 265 ids). Keying on ``id`` collapses distinct recordings; ``path`` is unique per
    recording and its basename is the stable identifier.
    """
    if not isinstance(path, str) or not path.strip():
        raise ValueError("Utterance has no source path to identify it by")
    return path.replace("\\", "/").rsplit("/", 1)[-1].strip()


def _normalize_split(raw_split: Any) -> str | None:
    if raw_split is None:
        return None
    s = str(raw_split).strip().lower()
    if s == "dev":
        return "validation"
    if s in FLEURS_SPLITS:
        return s
    return None


def _normalize_transcript_for_check(text: str, *, verbatim: bool) -> str:
    out = unicodedata.normalize("NFKC", text)
    if not verbatim:
        out = "".join(" " if unicodedata.category(ch).startswith("P") else ch for ch in out)
        out = out.casefold()
    return " ".join(out.split())


def _extract_audio_bytes_and_rate(row: Mapping[str, Any]) -> tuple[bytes | None, int | None]:
    audio = row.get("audio")
    rate_val = row.get("sample_rate")
    if rate_val is None:
        rate_val = row.get("sampling_rate")
    raw_bytes: bytes | None = None
    if isinstance(audio, (bytes, bytearray)):
        raw_bytes = bytes(audio)
    elif isinstance(audio, Mapping):
        maybe_bytes = audio.get("bytes")
        if isinstance(maybe_bytes, (bytes, bytearray)):
            raw_bytes = bytes(maybe_bytes)
        if rate_val is None and audio.get("sampling_rate") is not None:
            rate_val = audio.get("sampling_rate")
    parsed_rate: int | None = None
    if rate_val is not None:
        try:
            parsed_rate = int(rate_val)
        except (TypeError, ValueError):
            parsed_rate = -1
    return raw_bytes, parsed_rate


def _infer_lang_and_split_from_path(pq_path: Path) -> tuple[str | None, str | None]:
    lang: str | None = None
    parent_name = pq_path.parent.name
    if _LANG_CODE_RE.fullmatch(parent_name):
        lang = parent_name
    split: str | None = None
    m = _SPLIT_PREFIX_RE.match(pq_path.stem)
    if m:
        split = _normalize_split(m.group(1))
    return lang, split


def convert_fleurs_row(
    row: Mapping[str, Any],
    *,
    language: str | None = None,
    split: str | None = None,
    require_audio_bytes: bool = True,
) -> tuple[dict[str, Any] | None, dict[str, int]]:
    """Validate and convert one raw ``google/fleurs`` row into an ALK adapter row.

    Returns ``(adapter_row_or_none, skipped_counts)``.
    """
    skipped: dict[str, int] = {}

    def _skip(reason: str) -> tuple[None, dict[str, int]]:
        skipped[reason] = skipped.get(reason, 0) + 1
        return None, skipped

    resolved_split = _normalize_split(row.get("split") if row.get("split") is not None else split)
    if resolved_split is None:
        return _skip("invalid_split")

    raw_lang = row.get("lang") or language
    if not isinstance(raw_lang, str) or not _LANG_CODE_RE.fullmatch(raw_lang.strip()):
        return _skip("invalid_language")
    resolved_lang = raw_lang.strip()

    sample_id = row.get("id")
    if sample_id is None or str(sample_id).strip() == "":
        return _skip("missing_id")

    # Prefer `path` for recording_id; fall back to `audio["path"]` when HF Arrow puts it there.
    raw_path = row.get("path")
    if (not isinstance(raw_path, str) or not raw_path.strip()) and isinstance(
        row.get("audio"), Mapping
    ):
        raw_path = row["audio"].get("path")
    try:
        rec_id = recording_id(raw_path)
    except ValueError:
        return _skip("missing_path")

    audio_bytes, sample_rate = _extract_audio_bytes_and_rate(row)
    effective_rate = FLEURS_SAMPLING_RATE if sample_rate is None else sample_rate
    if effective_rate != FLEURS_SAMPLING_RATE:
        return _skip("invalid_sample_rate")

    raw_num_samples = row.get("num_samples")
    try:
        num_samples = int(raw_num_samples) if raw_num_samples is not None else 0
    except (TypeError, ValueError):
        num_samples = 0
    duration = num_samples / FLEURS_SAMPLING_RATE
    if not (FLEURS_MIN_SECONDS <= duration <= FLEURS_MAX_SECONDS):
        return _skip("duration_outside_policy")

    if require_audio_bytes and (not isinstance(audio_bytes, bytes) or not audio_bytes):
        return _skip("missing_audio_bytes")

    transcription = str(row.get("transcription") or "").strip()
    raw_transcription = str(
        row.get("raw_transcription") or row.get("verbatim_transcription") or ""
    ).strip()

    tx_valid = bool(transcription) and bool(
        _normalize_transcript_for_check(transcription, verbatim=False)
    )
    verbatim_valid = bool(raw_transcription) and bool(
        _normalize_transcript_for_check(raw_transcription, verbatim=True)
    )
    if not tx_valid:
        if transcription:
            skipped["unscorable_transcription_reference"] = (
                skipped.get("unscorable_transcription_reference", 0) + 1
            )
        else:
            skipped["empty_transcription_reference"] = (
                skipped.get("empty_transcription_reference", 0) + 1
            )
        transcription = ""
    if not verbatim_valid:
        if raw_transcription:
            skipped["unscorable_verbatim_transcription_reference"] = (
                skipped.get("unscorable_verbatim_transcription_reference", 0) + 1
            )
        else:
            skipped["empty_verbatim_transcription_reference"] = (
                skipped.get("empty_verbatim_transcription_reference", 0) + 1
            )
        raw_transcription = ""

    if not transcription and not raw_transcription:
        return None, skipped

    language_name = str(row.get("language") or row.get("language_name") or resolved_lang).strip()
    adapter_row: dict[str, Any] = {
        "row_key": f"{resolved_lang}:{resolved_split}:{rec_id}",
        "id": str(sample_id).strip(),
        "recording_id": rec_id,
        "lang": resolved_lang,
        "language_name": language_name,
        "split": resolved_split,
        "transcription": transcription,
        "raw_transcription": raw_transcription,
        "verbatim_transcription": raw_transcription,
        "translation": str(row.get("translation") or "").strip(),
        "target_lang": str(row.get("target_lang") or "").strip(),
        "num_samples": num_samples,
        "sample_rate": FLEURS_SAMPLING_RATE,
        "duration_seconds": round(duration, 3),
        "source_license": FLEURS_SOURCE_LICENSE,
        "audio": audio_bytes if audio_bytes is not None else b"",
    }
    return adapter_row, skipped


def prepare_fleurs(
    raw_root: str | Path,
    out_dir: str | Path,
    *,
    languages: Sequence[str] | None = None,
    splits: Sequence[str] | None = None,
    row_group_size: int = 64,
    require_audio_bytes: bool = True,
) -> dict[str, Any]:
    """Convert raw ``google/fleurs`` Parquet files under ``raw_root`` to ALK adapter Parquet files.

    * Deduplicates strictly by ``(lang, split, recording_id(path))`` (NEVER by sentence ``id``).
    * Enforces 16 kHz sample rate and ``[0.5, 60.0]`` s duration bounds.
    * Filters to ``languages`` (e.g. ``["hi_in", "kn_in"]``) and ``splits`` when provided.
    * Pins ``source_license="cc-by-4.0"`` in the returned summary and prepared rows.
    """
    import pyarrow as pa
    import pyarrow.parquet as pq

    raw_path = Path(raw_root).resolve()
    out_path = Path(out_dir).resolve()
    out_path.mkdir(parents=True, exist_ok=True)

    wanted_langs = {language_code(lang) for lang in languages} if languages else None
    wanted_splits = (
        {s for raw in splits if (s := _normalize_split(raw)) is not None} if splits else None
    )

    parquet_files = sorted(
        p for p in raw_path.rglob("*.parquet") if p.is_file() and not p.is_symlink()
    )
    if not parquet_files:
        raise FileNotFoundError(f"No .parquet files found under {raw_path}")

    buckets: dict[tuple[str, str], list[dict[str, Any]]] = {}
    seen_recordings: set[tuple[str, str, str]] = set()
    skipped: dict[str, int] = {}

    for pq_file in parquet_files:
        inferred_lang, inferred_split = _infer_lang_and_split_from_path(pq_file)
        if wanted_langs is not None and inferred_lang is not None and inferred_lang not in wanted_langs:
            continue
        if (
            wanted_splits is not None
            and inferred_split is not None
            and inferred_split not in wanted_splits
        ):
            continue

        table = pq.read_table(pq_file)
        for row in table.to_pylist():
            row_lang = row.get("lang") or inferred_lang
            if wanted_langs is not None and row_lang not in wanted_langs:
                continue
            row_split = _normalize_split(
                row.get("split") if row.get("split") is not None else inferred_split
            )
            if wanted_splits is not None and row_split not in wanted_splits:
                continue

            converted, row_skips = convert_fleurs_row(
                row,
                language=inferred_lang,
                split=inferred_split,
                require_audio_bytes=require_audio_bytes,
            )
            for reason, count in row_skips.items():
                skipped[reason] = skipped.get(reason, 0) + count
            if converted is None:
                continue

            rec_key = (converted["lang"], converted["split"], converted["recording_id"])
            if rec_key in seen_recordings:
                skipped["duplicate_recording_id"] = skipped.get("duplicate_recording_id", 0) + 1
                continue
            seen_recordings.add(rec_key)
            buckets.setdefault((converted["lang"], converted["split"]), []).append(converted)

    written_files: list[str] = []
    counts_by_split: dict[str, int] = {}
    langs_written: set[str] = set()
    total_rows = 0

    for (lang, split), rows in sorted(buckets.items()):
        rows.sort(key=lambda r: r["recording_id"])
        target = out_path / f"fleurs_{lang}_{split}.parquet"
        pq.write_table(
            pa.Table.from_pylist(rows),
            target,
            row_group_size=max(1, int(row_group_size)),
        )
        written_files.append(target.relative_to(out_path).as_posix())
        counts_by_split[split] = counts_by_split.get(split, 0) + len(rows)
        langs_written.add(lang)
        total_rows += len(rows)

    return {
        "adapter": "fleurs",
        "source_license": FLEURS_SOURCE_LICENSE,
        "sample_rate": FLEURS_SAMPLING_RATE,
        "min_seconds": FLEURS_MIN_SECONDS,
        "max_seconds": FLEURS_MAX_SECONDS,
        "languages": sorted(langs_written),
        "rows_written": total_rows,
        "counts_by_split": counts_by_split,
        "files": written_files,
        "skipped": skipped,
    }


__all__ = [
    "FLEURS_FAMILIES",
    "FLEURS_MAX_SECONDS",
    "FLEURS_MIN_SECONDS",
    "FLEURS_SAMPLING_RATE",
    "FLEURS_SOURCE_LICENSE",
    "FLEURS_SPLITS",
    "convert_fleurs_row",
    "language_code",
    "prepare_fleurs",
    "recording_id",
]
