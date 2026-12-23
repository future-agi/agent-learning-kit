"""Offline raw-Parquet preparation into ALK adapter-schema Parquet files (FLEURS, Nayana BYO)."""

from __future__ import annotations

from .fleurs import (
    FLEURS_FAMILIES,
    FLEURS_MAX_SECONDS,
    FLEURS_MIN_SECONDS,
    FLEURS_SAMPLING_RATE,
    FLEURS_SOURCE_LICENSE,
    convert_fleurs_row,
    language_code,
    prepare_fleurs,
    recording_id,
)
from .nayana import (
    NAYANA_DOCUMENT_SPLIT_RULE,
    NAYANA_FAMILIES,
    NAYANA_LAYOUT_LABELS,
    NAYANA_READING_ORDER,
    NAYANA_SOURCE_LICENSE,
    NAYANA_VALIDATION_COUNTERS,
    derive_nayana_page_rows,
    document_id,
    document_split_v1,
    ordered_regions,
    overlapping_regions,
    prepare_nayana,
    split_for_page,
)

PREP_ADAPTERS: dict[str, object] = {
    "fleurs": prepare_fleurs,
    "nayana_ocr": prepare_nayana,
}

__all__ = [
    "FLEURS_FAMILIES",
    "FLEURS_MAX_SECONDS",
    "FLEURS_MIN_SECONDS",
    "FLEURS_SAMPLING_RATE",
    "FLEURS_SOURCE_LICENSE",
    "NAYANA_DOCUMENT_SPLIT_RULE",
    "NAYANA_FAMILIES",
    "NAYANA_LAYOUT_LABELS",
    "NAYANA_READING_ORDER",
    "NAYANA_SOURCE_LICENSE",
    "NAYANA_VALIDATION_COUNTERS",
    "PREP_ADAPTERS",
    "convert_fleurs_row",
    "derive_nayana_page_rows",
    "document_id",
    "document_split_v1",
    "language_code",
    "ordered_regions",
    "overlapping_regions",
    "prepare_fleurs",
    "prepare_nayana",
    "recording_id",
    "split_for_page",
]
