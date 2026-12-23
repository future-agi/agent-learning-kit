"""Synthetic corpus row schema, deterministic split assignment, and bounded-row-group Parquet writer."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..harness.corpora.manifest import canonical_json_bytes
from .spec import SynthSpec

SYNTH_SPLIT_RULE = "synthetic-doc-hash-v1"
DEFAULT_SYNTH_MAX_ROW_GROUP_BYTES = 16 * 1024 * 1024  # 16 MiB (well under 256 MiB corpus cap)
VALID_SPLITS: frozenset[str] = frozenset({"train", "validation", "test"})
_SPLIT_ORDER: dict[str, int] = {"train": 0, "validation": 1, "test": 2}

SYNTH_PARQUET_COLUMNS: tuple[str, ...] = (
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
    "media_bytes",
    "media_mime",
    "sample_rate",
)


@dataclass(frozen=True)
class SynthRow:
    """One synthetic corpus task row destined for bounded-row-group Parquet storage."""

    row_key: str
    doc_id: str
    split: str
    family: str
    language: str
    script: str
    prompt: str
    reference_json: str
    kind: str
    verifier_id: str
    error_unit: str
    labels_json: str
    metadata_json: str
    media_kind: str
    media_bytes: bytes
    media_mime: str
    sample_rate: int | None = None

    def to_record(self) -> dict[str, Any]:
        return {
            "row_key": self.row_key,
            "doc_id": self.doc_id,
            "split": self.split,
            "family": self.family,
            "language": self.language,
            "script": self.script,
            "prompt": self.prompt,
            "reference_json": self.reference_json,
            "kind": self.kind,
            "verifier_id": self.verifier_id,
            "error_unit": self.error_unit,
            "labels_json": self.labels_json,
            "metadata_json": self.metadata_json,
            "media_kind": self.media_kind,
            "media_bytes": self.media_bytes,
            "media_mime": self.media_mime,
            "sample_rate": self.sample_rate,
        }

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> SynthRow:
        raw_sr = data.get("sample_rate")
        sample_rate = int(raw_sr) if raw_sr is not None else None
        raw_media = data.get("media_bytes")
        if not isinstance(raw_media, (bytes, bytearray)):
            raise TypeError(f"SynthRow.media_bytes must be bytes, got {type(raw_media).__name__}")
        return cls(
            row_key=str(data["row_key"]),
            doc_id=str(data["doc_id"]),
            split=str(data.get("split") or ""),
            family=str(data["family"]),
            language=str(data.get("language") or ""),
            script=str(data.get("script") or ""),
            prompt=str(data["prompt"]),
            reference_json=str(data["reference_json"]),
            kind=str(data.get("kind") or "text"),
            verifier_id=str(data.get("verifier_id") or ""),
            error_unit=str(data.get("error_unit") or ""),
            labels_json=str(data.get("labels_json") or "{}"),
            metadata_json=str(data.get("metadata_json") or "{}"),
            media_kind=str(data.get("media_kind") or "image"),
            media_bytes=bytes(raw_media),
            media_mime=str(data.get("media_mime") or "image/png"),
            sample_rate=sample_rate,
        )


def assign_split(
    doc_id: str,
    splits: tuple[float, float, float] = (0.8, 0.1, 0.1),
    *,
    seed: int = 42,
    rule: str = SYNTH_SPLIT_RULE,
) -> str:
    """Deterministically assign one ``doc_id`` to ``train``, ``validation``, or ``test``.

    Every row sharing ``doc_id`` is guaranteed to receive the exact same split.
    Uses 10,000-bucket integer basis-point hashing so split thresholds are exact and
    platform-independent across CPU architectures.
    """
    doc = str(doc_id).strip()
    if not doc:
        raise ValueError("doc_id must be a non-empty string")
    train_frac, val_frac, test_frac = splits
    total = train_frac + val_frac + test_frac
    if abs(total - 1.0) > 1e-6 or train_frac <= 0.0 or test_frac <= 0.0 or val_frac < 0.0:
        raise ValueError(f"invalid splits {splits!r}")

    payload = canonical_json_bytes([rule, int(seed), doc])
    bucket = int(hashlib.sha256(payload).hexdigest()[:16], 16) % 10_000
    train_cut = max(1, min(9_999, round(train_frac * 10_000)))
    val_cut = min(9_999, train_cut + round(val_frac * 10_000))
    if bucket < train_cut:
        return "train"
    if val_frac > 0.0 and bucket < val_cut:
        return "validation"
    return "test"


def plan_doc_splits(
    doc_ids: Sequence[str],
    splits: tuple[float, float, float] = (0.8, 0.1, 0.1),
    *,
    seed: int = 42,
    rule: str = SYNTH_SPLIT_RULE,
) -> dict[str, str]:
    """Deterministically partition a finite collection of unique ``doc_id`` values by exact ratios.

    Hash-orders unique document IDs before slicing into ``(train, validation, test)`` so:
    * Zero ``doc_id`` values ever cross splits.
    * Split proportions respect ``splits`` even for small corpora (guaranteeing >=1 train and
      >=1 test document whenever at least 2 unique documents are provided).
    """
    unique_docs = sorted({str(d).strip() for d in doc_ids if str(d).strip()})
    if not unique_docs:
        return {}
    train_frac, val_frac, test_frac = splits
    total = train_frac + val_frac + test_frac
    if abs(total - 1.0) > 1e-6 or train_frac <= 0.0 or test_frac <= 0.0 or val_frac < 0.0:
        raise ValueError(f"invalid splits {splits!r}")

    ordered = sorted(
        unique_docs,
        key=lambda d: hashlib.sha256(canonical_json_bytes([rule, int(seed), d])).hexdigest(),
    )
    n = len(ordered)
    if n == 1:
        return {ordered[0]: "train"}

    n_test = max(1, round(n * test_frac))
    n_val = round(n * val_frac) if val_frac > 0.0 else 0
    if n_test + n_val >= n:
        # Preserve at least 1 train and 1 test document.
        n_val = max(0, n - 2) if val_frac > 0.0 else 0
        n_test = max(1, min(n_test, n - 1 - n_val))
    n_train = n - n_val - n_test

    mapping: dict[str, str] = {}
    for idx, doc in enumerate(ordered):
        if idx < n_train:
            mapping[doc] = "train"
        elif idx < n_train + n_val:
            mapping[doc] = "validation"
        else:
            mapping[doc] = "test"
    return mapping


def _arrow_schema() -> Any:
    import pyarrow as pa

    return pa.schema(
        [
            pa.field("row_key", pa.string(), nullable=False),
            pa.field("doc_id", pa.string(), nullable=False),
            pa.field("split", pa.string(), nullable=False),
            pa.field("family", pa.string(), nullable=False),
            pa.field("language", pa.string(), nullable=False),
            pa.field("script", pa.string(), nullable=False),
            pa.field("prompt", pa.string(), nullable=False),
            pa.field("reference_json", pa.string(), nullable=False),
            pa.field("kind", pa.string(), nullable=False),
            pa.field("verifier_id", pa.string(), nullable=False),
            pa.field("error_unit", pa.string(), nullable=False),
            pa.field("labels_json", pa.string(), nullable=False),
            pa.field("metadata_json", pa.string(), nullable=False),
            pa.field("media_kind", pa.string(), nullable=False),
            pa.field("media_bytes", pa.binary(), nullable=False),
            pa.field("media_mime", pa.string(), nullable=False),
            pa.field("sample_rate", pa.int32(), nullable=True),
        ]
    )


def _estimate_row_bytes(row: SynthRow) -> int:
    return (
        len(row.media_bytes)
        + len(row.row_key.encode("utf-8"))
        + len(row.doc_id.encode("utf-8"))
        + len(row.split.encode("utf-8"))
        + len(row.family.encode("utf-8"))
        + len(row.language.encode("utf-8"))
        + len(row.script.encode("utf-8"))
        + len(row.prompt.encode("utf-8"))
        + len(row.reference_json.encode("utf-8"))
        + len(row.kind.encode("utf-8"))
        + len(row.verifier_id.encode("utf-8"))
        + len(row.error_unit.encode("utf-8"))
        + len(row.labels_json.encode("utf-8"))
        + len(row.metadata_json.encode("utf-8"))
        + len(row.media_kind.encode("utf-8"))
        + len(row.media_mime.encode("utf-8"))
        + 256
    )


def _normalize_and_validate_rows(
    rows: Sequence[SynthRow | Mapping[str, Any]],
    *,
    spec: SynthSpec | None = None,
) -> list[SynthRow]:
    if not rows:
        raise ValueError("cannot write empty synthetic row list")

    normalized: list[SynthRow] = []
    seen_keys: set[str] = set()
    doc_splits: dict[str, str] = {}

    for item in rows:
        row = item if isinstance(item, SynthRow) else SynthRow.from_mapping(item)
        if not row.row_key.strip():
            raise ValueError("SynthRow.row_key must be non-empty")
        if not row.doc_id.strip():
            raise ValueError(f"SynthRow {row.row_key!r} has empty doc_id")
        if row.row_key in seen_keys:
            raise ValueError(f"duplicate SynthRow.row_key {row.row_key!r}")
        seen_keys.add(row.row_key)

        split = row.split.strip().lower()
        if split in ("val", "dev"):
            split = "validation"
        if not split:
            if spec is None:
                raise ValueError(f"SynthRow {row.row_key!r} is missing split and no spec was provided")
            split = assign_split(row.doc_id, spec.splits, seed=spec.seed)
        if split not in VALID_SPLITS:
            raise ValueError(f"SynthRow {row.row_key!r} has invalid split {row.split!r}")

        prev_split = doc_splits.get(row.doc_id)
        if prev_split is not None and prev_split != split:
            raise ValueError(
                f"split isolation violation: doc_id {row.doc_id!r} appears in both "
                f"{prev_split!r} and {split!r}"
            )
        doc_splits[row.doc_id] = split

        # Verify JSON columns are valid JSON before persisting.
        try:
            json.loads(row.reference_json)
        except ValueError as exc:
            raise ValueError(f"SynthRow {row.row_key!r} has invalid reference_json") from exc
        for col_name, raw_json in (("labels_json", row.labels_json), ("metadata_json", row.metadata_json)):
            try:
                parsed = json.loads(raw_json)
            except ValueError as exc:
                raise ValueError(f"SynthRow {row.row_key!r} has invalid {col_name}") from exc
            if not isinstance(parsed, Mapping):
                raise ValueError(f"SynthRow {row.row_key!r} {col_name} must decode to a JSON object")

        if split != row.split:
            row = SynthRow(
                row_key=row.row_key,
                doc_id=row.doc_id,
                split=split,
                family=row.family,
                language=row.language,
                script=row.script,
                prompt=row.prompt,
                reference_json=row.reference_json,
                kind=row.kind,
                verifier_id=row.verifier_id,
                error_unit=row.error_unit,
                labels_json=row.labels_json,
                metadata_json=row.metadata_json,
                media_kind=row.media_kind,
                media_bytes=row.media_bytes,
                media_mime=row.media_mime,
                sample_rate=row.sample_rate,
            )
        normalized.append(row)

    return normalized


def write_synth_parquet(
    rows: Sequence[SynthRow | Mapping[str, Any]],
    out_dir: str | Path,
    *,
    max_row_group_bytes: int = DEFAULT_SYNTH_MAX_ROW_GROUP_BYTES,
    spec: SynthSpec | None = None,
) -> list[Path]:
    """Write ``SynthRow`` records to deterministic per-split Parquet files with bounded row groups.

    * Enforces strict document split isolation (zero ``doc_id`` overlap across splits).
    * Enforces unique ``row_key`` values and valid JSON metadata/reference/label payloads.
    * Writes separate ``train.parquet``, ``validation.parquet``, and ``test.parquet`` files
      so train and held-out test rows never share a Parquet file or row group.
    * Guarantees every written row group satisfies ``total_byte_size <= max_row_group_bytes``.
    """
    import pyarrow as pa
    import pyarrow.parquet as pq

    if max_row_group_bytes <= 0:
        raise ValueError(f"max_row_group_bytes must be positive, got {max_row_group_bytes}")

    normalized = _normalize_and_validate_rows(rows, spec=spec)
    out_path = Path(out_dir).resolve()
    out_path.mkdir(parents=True, exist_ok=True)

    by_split: dict[str, list[SynthRow]] = {}
    for row in normalized:
        by_split.setdefault(row.split, []).append(row)

    schema = _arrow_schema()
    # Keep ~10% headroom under max_row_group_bytes for Parquet page/header overhead.
    target_batch_bytes = max(1024, int(max_row_group_bytes * 0.90))
    written: list[Path] = []

    for split in sorted(by_split.keys(), key=lambda s: _SPLIT_ORDER.get(s, 99)):
        split_rows = sorted(
            by_split[split],
            key=lambda r: (r.family, r.language, r.doc_id, r.row_key),
        )
        pq_path = out_path / f"{split}.parquet"
        batches: list[list[SynthRow]] = []
        current: list[SynthRow] = []
        current_bytes = 0

        for row in split_rows:
            est = _estimate_row_bytes(row)
            if est > max_row_group_bytes:
                raise ValueError(
                    f"single row {row.row_key!r} estimated size {est} exceeds "
                    f"max_row_group_bytes={max_row_group_bytes}"
                )
            if current and current_bytes + est > target_batch_bytes:
                batches.append(current)
                current = [row]
                current_bytes = est
            else:
                current.append(row)
                current_bytes += est
        if current:
            batches.append(current)

        with pq.ParquetWriter(pq_path, schema, compression="snappy", use_dictionary=False) as writer:
            for batch in batches:
                columns = {
                    col: [getattr(r, col) for r in batch]
                    for col in SYNTH_PARQUET_COLUMNS
                }
                table = pa.Table.from_pydict(columns, schema=schema)
                writer.write_table(table)

        md = pq.read_metadata(pq_path)
        for rg_idx in range(md.num_row_groups):
            rg_bytes = int(md.row_group(rg_idx).total_byte_size)
            if rg_bytes > max_row_group_bytes:
                raise ValueError(
                    f"{pq_path.name} row group {rg_idx} size {rg_bytes} exceeded "
                    f"max_row_group_bytes={max_row_group_bytes}"
                )
        written.append(pq_path)

    return written


__all__ = [
    "DEFAULT_SYNTH_MAX_ROW_GROUP_BYTES",
    "SYNTH_PARQUET_COLUMNS",
    "SYNTH_SPLIT_RULE",
    "VALID_SPLITS",
    "SynthRow",
    "assign_split",
    "plan_doc_splits",
    "write_synth_parquet",
]
