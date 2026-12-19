"""Raw Nayana Parquet preparation into ALK adapter-schema Parquet files (BYO customer-sandbox only).

Compliance boundary:
* Strictly CODE-ONLY. ZERO Nayana data, fixtures, or manifests are committed to this repository.
* Customers run ``python -m fi.alk.harness.corpora prep --adapter nayana_ocr ...`` on their own
  infrastructure against their own CC-BY-NC-4.0 dataset copy.
* Deterministic 80/10/10 document-level split:
  ``int(sha256(canonical_json(["document-split-v1", seed, document_id]))[:16], 16) % 100``
  keeps every page, language, region, and VQA question of a document in the same split.
* Ports all 11 upstream validation counters one-for-one from FineEnvs
  ``06-multilingual/ocr/envs/nayana_ocr/data/{schema,tasks,reading_order}.py`` (Apache-2.0).
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import re
import unicodedata
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from PIL import Image

NAYANA_DOCUMENT_SPLIT_RULE = "document-split-v1"
NAYANA_SOURCE_LICENSE = "cc-by-nc-4.0"
NAYANA_READING_ORDER = "whitespace-columns-v1"
NAYANA_FAMILIES: tuple[str, ...] = (
    "section_ocr",
    "page_ocr",
    "mcq_vqa",
    "layout_detection",
    "descriptive_vqa",
)
NAYANA_LAYOUT_LABELS: tuple[str, ...] = (
    "text",
    "title",
    "caption",
    "table",
    "image",
    "formula",
)
NAYANA_VALIDATION_COUNTERS: tuple[str, ...] = (
    "duplicate_or_missing_region_id",
    "empty_region_text",
    "invalid_bbox",
    "invalid_descriptive_vqa",
    "descriptive_vqa_context_limit",
    "unsupported_vqa_type",
    "invalid_mcq",
    "ambiguous_mcq_answer",
    "page_ocr_incomplete_annotations",
    "page_ocr_overlapping_regions",
    "layout_incomplete_or_invalid_annotations",
)

_PAGE_ID_RE = re.compile(r"^(document_[0-9]+)_page_[0-9]+$")
_MAX_DESCRIPTIVE_VQA_CHARS = 8192
_MAX_LAYOUT_REGIONS = 512


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _normalize_ocr_text(text: str) -> str:
    return " ".join(unicodedata.normalize("NFC", text).split())


def document_id(page_id: str) -> str:
    """Extract the parent document identifier from an upstream Nayana ``page_id``."""
    match = _PAGE_ID_RE.fullmatch(str(page_id or ""))
    if not match:
        raise ValueError(f"Unrecognized page ID: {page_id!r}; cannot partition safely")
    return match.group(1)


def document_split_v1(doc_id: str, *, seed: int = 42) -> str:
    """Deterministic 80/10/10 document split matching FineEnvs ``06-multilingual/ocr`` exactly.

    Computes ``int(sha256(canonical_json(["document-split-v1", seed, doc_id]))[:16], 16) % 100``.
    """
    payload = _canonical_json([NAYANA_DOCUMENT_SPLIT_RULE, seed, doc_id]).encode("utf-8")
    bucket = int(hashlib.sha256(payload).hexdigest()[:16], 16) % 100
    if bucket < 80:
        return "train"
    if bucket < 90:
        return "validation"
    return "test"


def split_for_page(page_id: str, seed: int = 42) -> str:
    """Return ``'train'``, ``'validation'``, or ``'test'`` for one Nayana ``page_id``."""
    return document_split_v1(document_id(page_id), seed=seed)


# --- Geometric reading order (ported from upstream data/reading_order.py) --------------------


def ordered_regions(regions: Sequence[Mapping[str, Any]], *, rtl: bool = False) -> list[dict[str, Any]]:
    """Deterministic geometric reading order: spanning blocks -> vertical columns -> horizontal bands."""
    items = [dict(r) for r in regions]
    if len(items) < 2:
        return items
    span = max(r["bbox"][2] for r in items) - min(r["bbox"][0] for r in items)
    for region in sorted(items, key=lambda r: (r["bbox"][1], str(r["region_id"]))):
        box = region["bbox"]
        if box[2] - box[0] < 0.8 * span:
            continue
        others = [r for r in items if r is not region]
        above = [r for r in others if r["bbox"][3] <= box[1]]
        below = [r for r in others if r["bbox"][1] >= box[3]]
        if len(above) + len(below) == len(others):
            return (
                ordered_regions(above, rtl=rtl)
                + [region]
                + ordered_regions(below, rtl=rtl)
            )
    for axis in (0, 1):
        intervals = sorted((r["bbox"][axis], r["bbox"][axis + 2]) for r in items)
        end = intervals[0][1]
        gaps: list[tuple[float, float]] = []
        for start, stop in intervals[1:]:
            if start > end:
                gaps.append((start - end, (start + end) / 2.0))
            end = max(end, stop)
        if not gaps:
            continue
        _, cut = max(gaps, key=lambda gap: (gap[0], -gap[1]))
        before = [r for r in items if r["bbox"][axis + 2] <= cut]
        after = [r for r in items if r["bbox"][axis] >= cut]
        partitions = (after, before) if axis == 0 and rtl else (before, after)
        return [r for group in partitions for r in ordered_regions(group, rtl=rtl)]
    return sorted(
        items,
        key=lambda r: (
            r["bbox"][1],
            -r["bbox"][2] if rtl else r["bbox"][0],
            str(r["region_id"]),
        ),
    )


def overlapping_regions(regions: Sequence[Mapping[str, Any]]) -> bool:
    """True when any two region bounding boxes have strictly positive area overlap."""
    for idx, first in enumerate(regions):
        a = first["bbox"]
        for second in regions[idx + 1 :]:
            b = second["bbox"]
            if min(a[2], b[2]) > max(a[0], b[0]) and min(a[3], b[3]) > max(a[1], b[1]):
                return True
    return False


# --- Upstream prompt builders (verbatim) -----------------------------------------------------


def section_ocr_prompt(language: str) -> str:
    return (
        f"Transcribe the text in this cropped document region (language: {language}). "
        "Return only the text, preserving its language and punctuation."
    )


def page_ocr_prompt(language: str) -> str:
    direction = "right to left" if language == "ar" else "left to right"
    return (
        f"Transcribe all visible text on this full document page (language: {language}). "
        "Unannotated areas have been masked while preserving the page layout. "
        f"Read separate columns {direction}, and read text within each column from top to bottom. "
        "Read spanning headings before the body and spanning footers after it. "
        "Preserve language and punctuation. Separate regions with a blank line. "
        "Return only the transcription; do not describe images or reconstruct table formatting."
    )


def mcq_vqa_prompt(question: str, options: Sequence[str]) -> str:
    lettered = "\n".join(f"{chr(65 + i)}. {opt}" for i, opt in enumerate(options))
    return f"{question}\n\n{lettered}\n\nReturn only the single uppercase letter of the correct option."


def layout_detection_prompt(width: int | None = None, height: int | None = None) -> str:
    base = (
        "Detect the annotated document layout regions. Return only a JSON array of "
        '{"label":"text","bbox":[xmin,ymin,xmax,ymax]} objects. '
        "Use absolute pixel coordinates in the supplied image, with origin at its top left. "
        f"Allowed labels: {', '.join(NAYANA_LAYOUT_LABELS)}. Include every region once; no extra keys or prose. "
        "These labels describe document regions, not arbitrary objects."
    )
    if width is not None and height is not None:
        return f"{base} Coordinate canvas: width {width} pixels, height {height} pixels."
    return base


def descriptive_vqa_prompt(question: str, language: str) -> str:
    return f"{question}\n\nAnswer in {language}. Be concise and complete; do not add unsupported claims."


# --- Raw page -> adapter rows ----------------------------------------------------------------


def _parse_json_field(val: Any, default: Any) -> Any:
    if val is None:
        return default
    if isinstance(val, str):
        return json.loads(val)
    return val


def _extract_image_bytes(row: Mapping[str, Any]) -> bytes | None:
    jpg = row.get("jpg") if "jpg" in row else row.get("image")
    if isinstance(jpg, (bytes, bytearray)):
        return bytes(jpg)
    if isinstance(jpg, Mapping) and isinstance(jpg.get("bytes"), (bytes, bytearray)):
        return bytes(jpg["bytes"])
    return None


def derive_nayana_page_rows(
    row: Mapping[str, Any],
    *,
    language: str,
    split_seed: int = 42,
    max_pixels: int = 50_000_000,
    metadata_only: bool = False,
    require_jpeg: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Derive ALK adapter-schema rows from one raw Nayana Parquet page row.

    Emits rows across all 5 canonical families (``section_ocr``, ``page_ocr``, ``mcq_vqa``,
    ``layout_detection``, ``descriptive_vqa``) and populates all 11 upstream validation counters
    for skipped items.
    """
    page_id = str(row.get("image_id.txt") or row.get("page_id") or "")
    doc_id = document_id(page_id)
    split = document_split_v1(doc_id, seed=split_seed)

    raw_image: bytes | None = None
    image: Image.Image | None = None
    width: int | None = None
    height: int | None = None

    if not metadata_only:
        from PIL import Image

        raw_image = _extract_image_bytes(row)
        if not isinstance(raw_image, bytes) or not raw_image:
            raise ValueError("Expected embedded image bytes in raw page row")
        image = Image.open(io.BytesIO(raw_image))
        width, height = image.size
        if width * height > max_pixels:
            image.close()
            raise ValueError(f"{page_id}: {width}x{height} exceeds max_pixels={max_pixels}")
        if require_jpeg and image.format != "JPEG":
            fmt = image.format
            image.close()
            raise ValueError(f"{page_id}: expected native JPEG, got {fmt}")
    else:
        if row.get("page_width") is not None and row.get("page_height") is not None:
            width = int(row["page_width"])
            height = int(row["page_height"])

    rows_out: list[dict[str, Any]] = []
    skipped: Counter[str] = Counter()
    page_regions: list[dict[str, Any]] = []

    def _add(
        family: str,
        unit: Any,
        prompt: str,
        text: str,
        img_bytes: bytes | None,
        *,
        box: list[float] | None = None,
        question: str = "",
        options: list[str] | None = None,
    ) -> None:
        unit_str = str(unit)
        rows_out.append(
            {
                "row_key": f"{language}:{page_id}:{family}:{unit_str}",
                "page_id": page_id,
                "document_id": doc_id,
                "split": split,
                "language": language,
                "family": family,
                "unit": unit_str,
                "region_id": unit_str,
                "prompt": prompt,
                "text": text,
                "box": box,
                "question": question,
                "options": json.dumps(options, ensure_ascii=False) if options is not None else "",
                "page_width": width,
                "page_height": height,
                "image": img_bytes if img_bytes is not None else b"",
            }
        )

    try:
        regions = _parse_json_field(row.get("regions.json"), [])
        if not isinstance(regions, list):
            regions = []
        ids = [region.get("region_id") if isinstance(region, Mapping) else None for region in regions]

        for region in regions:
            if not isinstance(region, Mapping):
                skipped["duplicate_or_missing_region_id"] += 1
                continue
            unit = region.get("region_id")
            reference = region.get("english_text" if language == "en" else "translated_text")
            if unit is None or ids.count(unit) != 1:
                skipped["duplicate_or_missing_region_id"] += 1
                continue
            if not isinstance(reference, str) or not _normalize_ocr_text(reference):
                skipped["empty_region_text"] += 1
                continue
            box_raw = region.get("bbox")
            if not isinstance(box_raw, Mapping):
                skipped["invalid_bbox"] += 1
                continue
            coords = [box_raw.get(k) for k in ("xmin", "ymin", "xmax", "ymax")]
            if not all(
                type(v) in (int, float) and math.isfinite(v) for v in coords
            ):
                skipped["invalid_bbox"] += 1
                continue
            x0, y0, x1, y1 = coords
            if not (0 <= x0 < x1 and 0 <= y0 < y1) or (
                width is not None and height is not None and (x1 > width or y1 > height)
            ):
                skipped["invalid_bbox"] += 1
                continue
            bbox_int = [math.floor(x0), math.floor(y0), math.ceil(x1), math.ceil(y1)]
            page_regions.append({"region_id": unit, "bbox": bbox_int, "text": reference})
            _add(
                "section_ocr",
                unit,
                section_ocr_prompt(language),
                reference,
                raw_image,
                box=[float(v) for v in bbox_int],
            )

        vqa_obj = _parse_json_field(row.get("vqa.json"), {})
        questions = vqa_obj.get("questions", []) if isinstance(vqa_obj, Mapping) else []
        for idx, q in enumerate(questions):
            if not isinstance(q, Mapping):
                skipped["unsupported_vqa_type"] += 1
                continue
            qtype = q.get("type")
            if qtype == "descriptive":
                answer, query = q.get("answer"), q.get("question")
                if not all(
                    isinstance(v, str) and _normalize_ocr_text(v) for v in (answer, query)
                ):
                    skipped["invalid_descriptive_vqa"] += 1
                    continue
                if len(answer) > _MAX_DESCRIPTIVE_VQA_CHARS or len(query) > _MAX_DESCRIPTIVE_VQA_CHARS:
                    skipped["descriptive_vqa_context_limit"] += 1
                    continue
                _add(
                    "descriptive_vqa",
                    idx,
                    descriptive_vqa_prompt(query, language),
                    answer,
                    raw_image,
                    question=query,
                )
                continue
            if qtype != "mcq":
                skipped["unsupported_vqa_type"] += 1
                continue
            options = q.get("options")
            answer = q.get("answer")
            query = q.get("question")
            if (
                not isinstance(options, list)
                or not (2 <= len(options) <= 26)
                or not all(isinstance(opt, str) and _normalize_ocr_text(opt) for opt in options)
                or not isinstance(answer, str)
                or not isinstance(query, str)
                or not query
            ):
                skipped["invalid_mcq"] += 1
                continue
            normalized_opts = [_normalize_ocr_text(opt) for opt in options]
            target = _normalize_ocr_text(answer)
            if len(set(normalized_opts)) != len(options) or normalized_opts.count(target) != 1:
                skipped["ambiguous_mcq_answer"] += 1
                continue
            label = chr(65 + normalized_opts.index(target))
            _add(
                "mcq_vqa",
                idx,
                mcq_vqa_prompt(query, options),
                label,
                raw_image,
                question=query,
                options=list(options),
            )

        # Full-page OCR: require complete valid text regions and no overlapping boxes.
        if not regions or len(page_regions) != len(regions):
            skipped["page_ocr_incomplete_annotations"] += 1
        elif overlapping_regions(page_regions):
            skipped["page_ocr_overlapping_regions"] += 1
        else:
            rtl = language == "ar"
            ordered = ordered_regions(page_regions, rtl=rtl)
            masked_bytes: bytes | None = None
            if image is not None:
                from PIL import Image

                with Image.new("RGB", image.size, "white") as masked:
                    for reg in page_regions:
                        with image.crop(reg["bbox"]) as crop:
                            masked.paste(crop, tuple(reg["bbox"][:2]))
                    buf = io.BytesIO()
                    masked.save(buf, format="PNG")
                    masked_bytes = buf.getvalue()
            _add(
                "page_ocr",
                "page",
                page_ocr_prompt(language),
                "\n\n".join(reg["text"] for reg in ordered),
                masked_bytes,
            )

        # Layout detection: includes non-text regions, overlapping allowed, complete valid set required.
        layout: list[dict[str, Any]] = []
        for region in regions:
            if not isinstance(region, Mapping):
                break
            box_raw = region.get("bbox")
            if not isinstance(box_raw, Mapping):
                break
            coords = [box_raw.get(k) for k in ("xmin", "ymin", "xmax", "ymax")]
            if region.get("layout_type") not in NAYANA_LAYOUT_LABELS or not all(
                type(v) in (int, float) and math.isfinite(v) for v in coords
            ):
                break
            x0, y0, x1, y1 = coords
            if not (0 <= x0 < x1 and 0 <= y0 < y1) or (
                width is not None and height is not None and (x1 > width or y1 > height)
            ):
                break
            layout.append({"label": region["layout_type"], "bbox": coords})
        if regions and len(layout) == len(regions) and len(layout) <= _MAX_LAYOUT_REGIONS:
            _add(
                "layout_detection",
                "page",
                layout_detection_prompt(width, height),
                json.dumps(layout, ensure_ascii=False, separators=(",", ":")),
                raw_image,
            )
        else:
            skipped["layout_incomplete_or_invalid_annotations"] += 1
    finally:
        if image is not None:
            image.close()

    return rows_out, dict(skipped)


def prepare_nayana(
    raw_root: str | Path,
    out_dir: str | Path,
    *,
    languages: Sequence[str] | None = None,
    split_seed: int = 42,
    max_pixels: int = 50_000_000,
    row_group_size: int = 64,
    require_jpeg: bool = True,
) -> dict[str, Any]:
    """Convert raw Nayana Parquet files under ``raw_root`` to ALK adapter-schema Parquet files.

    Customer BYO sandbox path only (CC-BY-NC-4.0). Partitioned deterministically 80/10/10 at the
    document level via :func:`document_split_v1`.
    """
    import pyarrow as pa
    import pyarrow.parquet as pq

    raw_path = Path(raw_root).resolve()
    out_path = Path(out_dir).resolve()
    out_path.mkdir(parents=True, exist_ok=True)

    wanted_langs = {lang.strip().lower() for lang in languages} if languages else None
    parquet_files = sorted(
        p for p in raw_path.rglob("*.parquet") if p.is_file() and not p.is_symlink()
    )
    if not parquet_files:
        raise FileNotFoundError(f"No .parquet files found under {raw_path}")

    buckets: dict[str, list[dict[str, Any]]] = {}
    skipped: Counter[str] = Counter()
    counts_by_family: Counter[str] = Counter()
    counts_by_split: Counter[str] = Counter()

    for pq_file in parquet_files:
        parent_lang = pq_file.parent.name.strip().lower()
        table = pq.read_table(pq_file)
        for row in table.to_pylist():
            lang = str(row.get("language") or parent_lang or "en").strip().lower()
            if wanted_langs is not None and lang not in wanted_langs:
                continue
            derived, page_skips = derive_nayana_page_rows(
                row,
                language=lang,
                split_seed=split_seed,
                max_pixels=max_pixels,
                require_jpeg=require_jpeg,
            )
            skipped.update(page_skips)
            for item in derived:
                buckets.setdefault(lang, []).append(item)
                counts_by_family[item["family"]] += 1
                counts_by_split[item["split"]] += 1

    written_files: list[str] = []
    total_rows = 0
    for lang, rows in sorted(buckets.items()):
        rows.sort(key=lambda r: r["row_key"])
        target = out_path / f"nayana_{lang}.parquet"
        pq.write_table(
            pa.Table.from_pylist(rows),
            target,
            row_group_size=max(1, int(row_group_size)),
        )
        written_files.append(target.relative_to(out_path).as_posix())
        total_rows += len(rows)

    return {
        "adapter": "nayana_ocr",
        "source_license": NAYANA_SOURCE_LICENSE,
        "byo_only": True,
        "split_rule": NAYANA_DOCUMENT_SPLIT_RULE,
        "split_seed": split_seed,
        "languages": sorted(buckets.keys()),
        "rows_written": total_rows,
        "counts_by_split": dict(counts_by_split),
        "counts_by_family": dict(counts_by_family),
        "files": written_files,
        "skipped": dict(skipped),
    }


__all__ = [
    "NAYANA_DOCUMENT_SPLIT_RULE",
    "NAYANA_FAMILIES",
    "NAYANA_LAYOUT_LABELS",
    "NAYANA_READING_ORDER",
    "NAYANA_SOURCE_LICENSE",
    "NAYANA_VALIDATION_COUNTERS",
    "derive_nayana_page_rows",
    "descriptive_vqa_prompt",
    "document_id",
    "document_split_v1",
    "layout_detection_prompt",
    "mcq_vqa_prompt",
    "ordered_regions",
    "overlapping_regions",
    "page_ocr_prompt",
    "prepare_nayana",
    "section_ocr_prompt",
    "split_for_page",
]
