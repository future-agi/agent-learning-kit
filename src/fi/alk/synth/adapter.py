"""``SyntheticCorpusAdapter``: single ``CorpusAdapter`` serving all ALK synthetic Parquet corpora."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

from ..harness.corpora.adapters import CorpusAdapter
from ..harness.corpora.index import DraftTask, IndexedTask
from ..harness.corpora.licenses import SYNTHETIC_LICENSE_SPDX, license_text_sha256
from ..harness.corpora.manifest import CorpusLicense, RenderPolicy
from ..harness.corpora.render import render_audio, render_crop, render_page
from ..media import Media
from .rows import SYNTH_SPLIT_RULE, VALID_SPLITS, assign_split

_FORBIDDEN_LEAK_KEYS: frozenset[str] = frozenset(
    {
        "reference",
        "reference_json",
        "answer",
        "answers",
        "ground_truth",
        "expected",
        "expected_answer",
        "target",
        "written_form",
        "transcript",
        "solution",
        "target_word",
    }
)
_GROUP_KEY_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")
_VALID_MEDIA_KINDS: frozenset[str] = frozenset({"image", "audio"})


def _parse_json_object(raw: Any) -> dict[str, Any] | None:
    if raw is None:
        return {}
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return {}
        try:
            parsed = json.loads(stripped)
        except ValueError:
            return None
        return dict(parsed) if isinstance(parsed, Mapping) else None
    return None


def _is_forbidden_key(key: str) -> bool:
    lowered = key.strip().lower()
    return (
        lowered in _FORBIDDEN_LEAK_KEYS
        or lowered.startswith("reference_")
        or lowered.startswith("answer_")
        or lowered.startswith("ground_truth")
        or lowered.startswith("written_form")
        or lowered.startswith("transcript_")
        or lowered.startswith("solution_")
        or lowered.startswith("target_word")
    )


def _strip_forbidden_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return _strip_forbidden(value)
    if isinstance(value, list):
        return [_strip_forbidden_value(item) for item in value]
    return value


def _strip_forbidden(mapping: Mapping[str, Any]) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}
    for k, v in mapping.items():
        key = str(k).strip()
        if not key or _is_forbidden_key(key):
            continue
        cleaned[key] = _strip_forbidden_value(v)
    return cleaned


def _sanitize_group_key(parts: list[str]) -> str:
    joined = ".".join(p for p in parts if p)
    sanitized = _GROUP_KEY_SAFE_RE.sub("_", joined).strip("._-")
    if not sanitized:
        sanitized = "synthetic"
    if not sanitized[0].isalnum():
        sanitized = f"g{sanitized}"
    return sanitized[:128]


class SyntheticCorpusAdapter(CorpusAdapter):
    """CorpusAdapter for synthetic OCR, speech ASR, and multimodal VQA Parquet datasets.

    * Reads ONLY metadata columns during indexing (``media_bytes`` is strictly guarded by
      :class:`~fi.alk.harness.corpora.index.MediaGuardFile`).
    * Parses ``reference_json`` strictly into ``DraftTask.reference`` (stored ONLY in the
      ``answers`` SQLite table, never exposed in ``tasks``, ``public_labels``, ``prompt``,
      or ``row_key``).
    * Delegates observation rendering to :func:`render_page` / :func:`render_crop` /
      :func:`render_audio` so EXIF/GPS tags and WAV LIST/INFO chunks are always stripped.
    """

    name = "synthetic"
    version = 1
    split_rule = SYNTH_SPLIT_RULE
    META_COLUMNS = (
        "row_key",
        "doc_id",
        "split",
        "family",
        "language",
        "script",
        "prompt",
        "reference_json",
        "kind",
        "verifier_id",
        "error_unit",
        "labels_json",
        "metadata_json",
        "media_kind",
        "media_mime",
        "sample_rate",
    )
    MEDIA_COLUMN = "media_bytes"
    ROW_KEY_COLUMN = "row_key"
    evaluation_only = False
    default_seed = 42

    def license(self) -> CorpusLicense:
        return CorpusLicense(
            spdx=SYNTHETIC_LICENSE_SPDX,
            commercial_use=True,
            text_sha256=license_text_sha256(SYNTHETIC_LICENSE_SPDX),
            attribution=(
                "Future AGI Synthetic Modality Engine "
                f"({SYNTHETIC_LICENSE_SPDX})"
            ),
        )

    def attribution_markdown(self) -> str:
        lic = self.license()
        return (
            f"# Attribution — {self.name}\n\n"
            f"- License: {lic.spdx}\n"
            f"- Attribution: {lic.attribution}\n"
            "- Provenance: Generated programmatically by the Future AGI ALK Synthetic Modality Engine. "
            "See `proofs.json` for exact spec digest, generator versions, fonts, and TTS provenance.\n"
        )

    def public_labels(self, family: str, row: Mapping[str, Any]) -> dict[str, str]:
        labels: dict[str, str] = {"family": family}
        lang = str(row.get("language") or "").strip()
        if lang:
            labels["language"] = lang

        parsed = _parse_json_object(row.get("labels_json"))
        if parsed:
            for k, v in _strip_forbidden(parsed).items():
                val = str(v).strip()
                if val:
                    labels[k] = val
        return labels

    def tasks(
        self,
        row: Mapping[str, Any],
        *,
        source_file: int,
        row_group: int,
        row_offset: int,
        seed: int = 42,
    ) -> tuple[list[DraftTask], dict[str, int]]:
        doc_id = str(row.get("doc_id") or "").strip()
        family = str(row.get("family") or "").strip()
        prompt = str(row.get("prompt") or "").strip()
        if not doc_id or not family or not prompt:
            return [], {"missing_fields": 1}

        raw_split = str(row.get("split") or "").strip().lower()
        if raw_split in ("val", "dev"):
            raw_split = "validation"
        if not raw_split:
            split = assign_split(doc_id, seed=int(seed))
        elif raw_split in VALID_SPLITS:
            split = raw_split
        else:
            return [], {"invalid_split": 1}

        raw_ref = row.get("reference_json")
        if raw_ref is None or (isinstance(raw_ref, str) and not raw_ref.strip()):
            return [], {"empty_reference": 1}
        try:
            reference = json.loads(raw_ref) if isinstance(raw_ref, str) else raw_ref
        except ValueError:
            return [], {"invalid_reference_json": 1}
        if reference is None or (isinstance(reference, str) and not reference.strip()):
            return [], {"empty_reference": 1}

        media_kind = str(row.get("media_kind") or "image").strip().lower()
        if media_kind not in _VALID_MEDIA_KINDS:
            return [], {"invalid_media_kind": 1}

        raw_labels = _parse_json_object(row.get("labels_json"))
        if raw_labels is None:
            return [], {"invalid_labels_json": 1}
        raw_meta = _parse_json_object(row.get("metadata_json"))
        if raw_meta is None:
            return [], {"invalid_metadata_json": 1}

        safe_meta = _strip_forbidden(raw_meta)
        region_val = safe_meta.pop("region", None)
        region: dict[str, Any] | None = (
            dict(region_val) if isinstance(region_val, Mapping) else None
        )

        lang = str(row.get("language") or "").strip() or None
        script = str(row.get("script") or "").strip()
        kind = str(row.get("kind") or "text").strip() or "text"
        verifier_id = str(row.get("verifier_id") or "").strip()
        error_unit = str(row.get("error_unit") or "").strip().lower()
        media_mime = str(row.get("media_mime") or "").strip()
        sample_rate = row.get("sample_rate")

        safe_meta["media_kind"] = media_kind
        if media_mime:
            safe_meta["media_mime"] = media_mime
        if isinstance(sample_rate, int) and not isinstance(sample_rate, bool) and sample_rate > 0:
            safe_meta["sample_rate"] = sample_rate
        if script:
            safe_meta["script"] = script
        if verifier_id:
            safe_meta["verifier_id"] = verifier_id
        if error_unit in ("cer", "wer"):
            safe_meta["error_unit"] = error_unit
        safe_meta.setdefault("normalization", "nfc-whitespace.v1")

        pub_labels = self.public_labels(family, row)
        safe_facets = {
            k: str(v).strip()
            for k, v in _strip_forbidden(raw_labels).items()
            if str(v).strip()
        }
        if safe_facets:
            safe_meta["facets"] = safe_facets

        row_key = str(row.get("row_key") or f"{doc_id}:{family}:{row_group}:{row_offset}").strip()

        key_parts = [p for p in (lang or "", family, pub_labels.get("difficulty", "")) if p]
        group_key = _sanitize_group_key(key_parts)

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
            metadata=safe_meta,
            reference=reference,
            kind=kind,
            public_labels=pub_labels,
            group_key=group_key,
        )
        return [task], {}

    def render_observation(
        self,
        task: IndexedTask,
        raw_media: bytes,
        policy: RenderPolicy,
    ) -> tuple[Media, tuple[int, int] | None]:
        media_kind = str(task.metadata.get("media_kind") or "image").strip().lower()
        if media_kind == "audio":
            sample_slice: tuple[int, int] | None = None
            if isinstance(task.region, Mapping) and isinstance(task.region.get("samples"), list):
                s = task.region["samples"]
                if len(s) == 2:
                    sample_slice = (int(s[0]), int(s[1]))
            return render_audio(raw_media, policy, sample_slice=sample_slice), None

        if isinstance(task.region, Mapping) and isinstance(task.region.get("box"), list):
            box = task.region["box"]
            if len(box) == 4:
                return render_crop(raw_media, box, policy)
        media, _scale, size = render_page(raw_media, policy)
        return media, size

    def post_grade_metadata(self, task: IndexedTask) -> dict[str, Any]:
        """Return strictly non-leaking facets only."""
        out: dict[str, Any] = {
            "family": task.family,
            "split": task.split,
            "media_kind": str(task.metadata.get("media_kind") or "image"),
        }
        if task.language:
            out["language"] = task.language
        script = task.metadata.get("script")
        if isinstance(script, str) and script.strip():
            out["script"] = script.strip()
        tts_backend = task.metadata.get("tts_backend")
        if isinstance(tts_backend, str) and tts_backend.strip():
            out["tts_backend"] = tts_backend.strip()
        facets = task.metadata.get("facets")
        if isinstance(facets, Mapping):
            cleaned_facets = {
                str(k): str(v)
                for k, v in _strip_forbidden(facets).items()
                if str(v).strip()
            }
            if cleaned_facets:
                out["facets"] = cleaned_facets
        return out


__all__ = ["SyntheticCorpusAdapter"]
