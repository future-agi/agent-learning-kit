"""Offline metadata-only SQLite sharded indexer, read-only shard reader, and Parquet repacker.

Key guarantees:
* **Zero media download during indexing:** :class:`MediaGuardFile` computes the byte ranges of
  every non-metadata Parquet column chunk from the footer and raises :class:`MediaReadViolationError`
  if any byte inside a media column chunk is read.
* **Separate ``answers`` table:** ``tasks`` and ``answers`` are separate ``WITHOUT ROWID`` tables.
  :meth:`ShardReader.read_task` only queries ``tasks`` (and succeeds even if ``answers`` is dropped).
  Only :meth:`ShardReader.read_answer` (called from ``grade``) reads ``answers``.
* **Strict isolation & label checks:** fails on any ``document_id`` appearing in >1 split
  (``HAVING COUNT(DISTINCT split) > 1``), fails if any public label value equals any reference in
  that group, and fails if any row group exceeds ``max_row_group_bytes``.
* **Deterministic & resumable:** gzip headers use ``mtime=0`` so two runs on identical sources yield
  byte-identical shards and the exact same ``CorpusDocument.snapshot``.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import re
import sqlite3
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..releases import ReleaseError
from .manifest import (
    DEFAULT_MAX_ROW_GROUP_BYTES,
    CorpusDocument,
    Group,
    IndexShard,
    RenderPolicy,
    SourceFile,
    compute_corpus_snapshot,
)
from .verdict import normalize_text

SHARD_SIZE = 20_000

_TASKS_DDL = """
CREATE TABLE tasks(
  ordinal INTEGER PRIMARY KEY,
  source_file INTEGER NOT NULL,
  row_group INTEGER NOT NULL,
  row_offset INTEGER NOT NULL,
  row_key TEXT NOT NULL,
  document_id TEXT NOT NULL,
  split TEXT NOT NULL,
  family TEXT NOT NULL,
  language TEXT,
  region TEXT,
  prompt TEXT NOT NULL,
  metadata TEXT NOT NULL
) WITHOUT ROWID;
"""

_ANSWERS_DDL = """
CREATE TABLE answers(
  ordinal INTEGER PRIMARY KEY,
  reference TEXT NOT NULL,
  kind TEXT NOT NULL
) WITHOUT ROWID;
"""


class MediaReadViolationError(RuntimeError):
    """Raised when an indexing read overlaps a Parquet media column byte range."""


class MediaGuardFile(io.RawIOBase):
    """Read-only file wrapper that raises ``MediaReadViolationError`` if any media byte is read."""

    def __init__(
        self,
        path: Path,
        *,
        forbidden_ranges: Sequence[tuple[int, int, str]],
    ) -> None:
        super().__init__()
        self._fp = path.open("rb")
        self._forbidden = sorted(forbidden_ranges, key=lambda r: r[0])
        self.bytes_read = 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._fp.tell()

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        return self._fp.seek(offset, whence)

    def _check_overlap(self, start: int, end: int) -> None:
        if end <= start:
            return
        for f_start, f_end, col_name in self._forbidden:
            if f_end <= start:
                continue
            if f_start >= end:
                break
            raise MediaReadViolationError(
                f"indexing read [{start}, {end}) overlapped media column {col_name!r} "
                f"byte range [{f_start}, {f_end})"
            )

    def read(self, size: int | None = -1) -> bytes:
        start = self._fp.tell()
        data = self._fp.read(-1 if size is None else size)
        self._check_overlap(start, start + len(data))
        self.bytes_read += len(data)
        return data

    def readinto(self, b: Any) -> int:
        start = self._fp.tell()
        n = self._fp.readinto(b)
        if n is None:
            return 0
        self._check_overlap(start, start + n)
        self.bytes_read += n
        return n

    def close(self) -> None:
        try:
            self._fp.close()
        finally:
            super().close()


def _parquet_media_ranges(
    path: Path, meta_columns: Sequence[str]
) -> tuple[Any, list[tuple[int, int, str]], int]:
    """Read Parquet footer ONLY and return ``(metadata, forbidden_media_byte_ranges, max_row_group_bytes)``."""
    import pyarrow.parquet as pq

    md = pq.read_metadata(path)
    meta_set = set(meta_columns)
    forbidden: list[tuple[int, int, str]] = []
    max_rg_bytes = 0
    for rg_idx in range(md.num_row_groups):
        rg = md.row_group(rg_idx)
        rg_bytes = int(rg.total_byte_size)
        max_rg_bytes = max(max_rg_bytes, rg_bytes)
        for col_idx in range(rg.num_columns):
            col = rg.column(col_idx)
            root_col = str(col.path_in_schema).split(".", 1)[0]
            if root_col in meta_set:
                continue
            offsets = [
                off
                for off in (col.dictionary_page_offset, col.data_page_offset)
                if off is not None and off > 0
            ]
            if not offsets:
                continue
            start = min(offsets)
            size = int(col.total_compressed_size)
            if size > 0:
                forbidden.append((start, start + size, root_col))
    return md, forbidden, max_rg_bytes


@dataclass(frozen=True)
class DraftTask:
    """One adapter-emitted task before shard assignment."""

    source_file: int
    row_group: int
    row_offset: int
    row_key: str
    document_id: str
    split: str
    family: str
    language: str | None
    region: dict[str, Any] | None
    prompt: str
    metadata: dict[str, Any]
    reference: Any = field(repr=False)
    kind: str = "text"
    public_labels: dict[str, str] = field(default_factory=dict)
    group_key: str = ""


@dataclass(frozen=True)
class IndexedTask:
    """Observation-side task row read from ``tasks`` table. Contains NO reference answer."""

    ordinal: int
    source_file: int
    row_group: int
    row_offset: int
    row_key: str
    document_id: str
    split: str
    family: str
    language: str | None
    region: dict[str, Any] | None
    prompt: str
    metadata: dict[str, Any]


@dataclass(frozen=True)
class IndexedAnswer:
    """Grading-side answer row read ONLY from ``answers`` table inside ``grade()``."""

    ordinal: int
    reference: Any = field(repr=False)
    kind: str = "text"


class ShardReader:
    """Read-only SQLite shard reader opened strictly with ``mode=ro&immutable=1``."""

    def __init__(self, sqlite_path: str | Path) -> None:
        self._path = Path(sqlite_path).resolve()
        self._uri = f"file:{self._path}?mode=ro&immutable=1"

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self._uri, uri=True, check_same_thread=False)

    def read_task(self, ordinal: int) -> IndexedTask:
        """Read observation metadata from ``tasks`` ONLY (never touches ``answers``)."""
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT ordinal, source_file, row_group, row_offset, row_key, document_id, "
                "split, family, language, region, prompt, metadata "
                "FROM tasks WHERE ordinal = ?",
                (int(ordinal),),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            raise KeyError(f"ordinal {ordinal} not found in shard {self._path.name}")
        return IndexedTask(
            ordinal=int(row[0]),
            source_file=int(row[1]),
            row_group=int(row[2]),
            row_offset=int(row[3]),
            row_key=str(row[4]),
            document_id=str(row[5]),
            split=str(row[6]),
            family=str(row[7]),
            language=str(row[8]) if row[8] is not None else None,
            region=json.loads(row[9]) if row[9] is not None else None,
            prompt=str(row[10]),
            metadata=json.loads(row[11]) if row[11] else {},
        )

    def read_answer(self, ordinal: int) -> IndexedAnswer:
        """Read held-out reference from ``answers`` table (called ONLY by ``grade``)."""
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT ordinal, reference, kind FROM answers WHERE ordinal = ?",
                (int(ordinal),),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            raise KeyError(f"answer for ordinal {ordinal} not found in shard {self._path.name}")
        raw_ref = str(row[1])
        try:
            ref = json.loads(raw_ref)
        except ValueError:
            ref = raw_ref
        return IndexedAnswer(ordinal=int(row[0]), reference=ref, kind=str(row[2]))


def _write_sqlite_shard_gz(tasks: Sequence[tuple[int, DraftTask]]) -> bytes:
    """Build a deterministic gzip-compressed SQLite shard from ``(ordinal, DraftTask)`` pairs."""
    with tempfile.TemporaryDirectory(prefix="alk-shard-build-") as td:
        db_path = Path(td) / "shard.sqlite"
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("PRAGMA page_size = 4096;")
            conn.execute("PRAGMA journal_mode = OFF;")
            conn.execute("PRAGMA synchronous = OFF;")
            conn.execute(_TASKS_DDL)
            conn.execute(_ANSWERS_DDL)
            conn.executemany(
                "INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                [
                    (
                        ordinal,
                        t.source_file,
                        t.row_group,
                        t.row_offset,
                        t.row_key,
                        t.document_id,
                        t.split,
                        t.family,
                        t.language,
                        json.dumps(t.region, sort_keys=True, separators=(",", ":"))
                        if t.region is not None
                        else None,
                        t.prompt,
                        json.dumps(t.metadata, sort_keys=True, separators=(",", ":")),
                    )
                    for ordinal, t in tasks
                ],
            )
            conn.executemany(
                "INSERT INTO answers VALUES (?,?,?)",
                [
                    (
                        ordinal,
                        json.dumps(t.reference, sort_keys=True, separators=(",", ":")),
                        t.kind,
                    )
                    for ordinal, t in tasks
                ],
            )
            conn.commit()
        finally:
            conn.close()
        raw = db_path.read_bytes()

    buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buf, mtime=0) as gz:
        gz.write(raw)
    return buf.getvalue()


def check_document_isolation(tasks: Sequence[DraftTask]) -> None:
    """Enforce ``SELECT document_id ... HAVING COUNT(DISTINCT split) > 1`` returns zero rows."""
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE doc_splits(document_id TEXT NOT NULL, split TEXT NOT NULL)")
        conn.executemany(
            "INSERT INTO doc_splits VALUES (?, ?)",
            [(t.document_id, t.split) for t in tasks],
        )
        leaked = [
            row[0]
            for row in conn.execute(
                "SELECT document_id FROM doc_splits GROUP BY document_id HAVING COUNT(DISTINCT split) > 1 ORDER BY document_id"
            ).fetchall()
        ]
    finally:
        conn.close()
    if leaked:
        sample = leaked[:10]
        raise ReleaseError(
            "corpus_split_leak",
            f"{len(leaked)} document_id(s) appear in more than one split (e.g. {sample})",
        )


def check_public_label_leakage(groups: Sequence[tuple[Group, list[DraftTask]]]) -> None:
    """Refuse sealing if any public label value equals any reference answer in that group."""
    for group, group_tasks in groups:
        if not group.labels:
            continue
        label_vals = {
            normalize_text(str(v), case_fold=True)
            for v in group.labels.values()
            if str(v).strip()
        }
        if not label_vals:
            continue
        for task in group_tasks:
            ref_str = (
                task.reference
                if isinstance(task.reference, str)
                else json.dumps(task.reference, sort_keys=True)
            )
            ref_norm = normalize_text(ref_str, case_fold=True)
            if ref_norm in label_vals:
                raise ReleaseError(
                    "corpus_label_leak",
                    f"group {group.key!r} public label value {ref_norm!r} matches a reference answer",
                )


def _sha256_file(path: Path) -> tuple[str, int]:
    h = hashlib.sha256()
    size = 0
    with path.open("rb") as fp:
        for chunk in iter(lambda: fp.read(1024 * 1024), b""):
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size


def _safe_filename(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", text)


@dataclass(frozen=True)
class IndexReport:
    """Result of running :func:`index_corpus`."""

    document: CorpusDocument
    total_tasks: int
    skipped_by_reason: dict[str, int]
    reused_shards: int
    written_shards: int
    media_bytes_read: int


def index_corpus(
    adapter: Any,
    root: str | Path,
    out_dir: str | Path,
    *,
    render_policy: RenderPolicy | None = None,
    shard_size: int = SHARD_SIZE,
    max_row_group_bytes: int = DEFAULT_MAX_ROW_GROUP_BYTES,
    seed: int | None = None,
) -> IndexReport:
    """Index a local Parquet corpus directory into deterministic, resumable 20k-task SQLite shards.

    Zero media bytes are read: every Parquet file is opened through :class:`MediaGuardFile`.
    """
    import pyarrow.parquet as pq

    effective_seed = int(getattr(adapter, "default_seed", 0)) if seed is None else int(seed)

    root_path = Path(root).resolve()
    out_path = Path(out_dir).resolve()
    shards_dir = out_path / "shards"
    shards_dir.mkdir(parents=True, exist_ok=True)

    parquet_files = sorted(
        p for p in root_path.rglob("*.parquet") if p.is_file() and not p.is_symlink()
    )
    if not parquet_files:
        raise ReleaseError("corpus_empty", f"no .parquet files found under {root_path}")

    sources: list[SourceFile] = []
    drafts: list[DraftTask] = []
    skipped: dict[str, int] = {}
    meta_cols = tuple(adapter.META_COLUMNS)

    for file_idx, pq_path in enumerate(parquet_files):
        rel_path = pq_path.relative_to(root_path).as_posix()
        sha256, size = _sha256_file(pq_path)
        md, forbidden_ranges, file_max_rg = _parquet_media_ranges(pq_path, meta_cols)
        if file_max_rg > max_row_group_bytes:
            raise ReleaseError(
                "corpus_row_group_too_large",
                f"{rel_path} has a row group of {file_max_rg} bytes (limit {max_row_group_bytes}); "
                "run `python -m fi.alk.harness.corpora repack --max-row-group-mb 16` first",
            )
        sources.append(SourceFile(path=rel_path, size=size, sha256=sha256))

        with MediaGuardFile(pq_path, forbidden_ranges=forbidden_ranges) as guard:
            pf = pq.ParquetFile(guard, metadata=md, pre_buffer=False)
            schema_names = set(pf.schema_arrow.names)
            present_cols = [c for c in meta_cols if c in schema_names]
            for rg_idx in range(pf.num_row_groups):
                table = pf.read_row_group(rg_idx, columns=present_cols)
                rows = table.to_pylist()
                for row_offset, row in enumerate(rows):
                    row_tasks, row_skips = adapter.tasks(
                        row,
                        source_file=file_idx,
                        row_group=rg_idx,
                        row_offset=row_offset,
                        seed=effective_seed,
                    )
                    drafts.extend(row_tasks)
                    for reason, count in row_skips.items():
                        skipped[reason] = skipped.get(reason, 0) + int(count)

    if not drafts:
        raise ReleaseError("corpus_empty", f"adapter {adapter.name!r} emitted zero tasks")

    # 1. Document isolation check across splits.
    check_document_isolation(drafts)

    # 2. Adapter-specific isolation checks (e.g. street_geolocation 1 km train/eval isolation).
    if hasattr(adapter, "check_isolation"):
        adapter.check_isolation(drafts)

    # 3. Bucket tasks by (split, group_key) in deterministic sorted order.
    by_group: dict[tuple[str, str], list[DraftTask]] = {}
    for task in drafts:
        key = task.group_key or task.family
        by_group.setdefault((task.split, key), []).append(task)

    split_order = {"train": 0, "validation": 1, "test": 2}
    ordered_keys = sorted(
        by_group.keys(), key=lambda pair: (split_order.get(pair[0], 99), pair[1])
    )

    groups_and_tasks: list[tuple[Group, list[DraftTask]]] = []
    for split, gkey in ordered_keys:
        g_tasks = by_group[(split, gkey)]
        if hasattr(adapter, "shuffle_ordinals") and adapter.shuffle_ordinals(gkey):
            # Hash-shuffled order (e.g. FLEURS language_id so file order cannot leak language).
            g_tasks.sort(
                key=lambda t: hashlib.sha256(f"{effective_seed}:{gkey}:{t.row_key}".encode()).hexdigest()
            )
        else:
            # Physical order (file, row_group, row_offset) for maximum row-group cache locality.
            g_tasks.sort(key=lambda t: (t.source_file, t.row_group, t.row_offset, t.row_key))
        labels = dict(g_tasks[0].public_labels)
        group = Group(key=gkey, split=split, labels=labels, count=len(g_tasks))  # type: ignore[arg-type]
        groups_and_tasks.append((group, g_tasks))

    # 4. Public-label leakage check (no label value may equal any reference in that group).
    check_public_label_leakage(groups_and_tasks)

    # 5. Write deterministic 20k-task SQLite shards (resumable: skip rewriting identical shards).
    shards: list[IndexShard] = []
    reused = 0
    written = 0
    for g_idx, (group, g_tasks) in enumerate(groups_and_tasks):
        for shard_num, first in enumerate(range(0, len(g_tasks), shard_size)):
            chunk = g_tasks[first : first + shard_size]
            numbered = [(first + offset, t) for offset, t in enumerate(chunk)]
            rel_shard = f"shards/{group.split}.{_safe_filename(group.key)}.s{shard_num:04d}.sqlite.gz"
            shard_path = out_path / rel_shard
            gz_bytes = _write_sqlite_shard_gz(numbered)
            shard_sha = hashlib.sha256(gz_bytes).hexdigest()
            if shard_path.is_file():
                existing_sha, existing_size = _sha256_file(shard_path)
                if existing_sha == shard_sha and existing_size == len(gz_bytes):
                    reused += 1
                else:
                    shard_path.write_bytes(gz_bytes)
                    written += 1
            else:
                shard_path.write_bytes(gz_bytes)
                written += 1
            shards.append(
                IndexShard(
                    group=g_idx,
                    first=first,
                    count=len(chunk),
                    path=rel_shard,
                    size=len(gz_bytes),
                    sha256=shard_sha,
                )
            )

    policy = render_policy or RenderPolicy()
    placeholder_snap = "0" * 64
    raw_doc = CorpusDocument(
        snapshot=placeholder_snap,
        adapter=adapter.name,
        adapter_version=int(adapter.version),
        split_rule=str(adapter.split_rule),
        render=policy,
        groups=[g for g, _ in groups_and_tasks],
        shards=shards,
        sources=sources,
    )
    snap = compute_corpus_snapshot(raw_doc)
    doc = raw_doc.model_copy(update={"snapshot": snap})
    (out_path / "corpus.json").write_text(
        json.dumps(doc.model_dump(mode="json"), indent=2) + "\n", encoding="utf-8"
    )
    return IndexReport(
        document=doc,
        total_tasks=len(drafts),
        skipped_by_reason=skipped,
        reused_shards=reused,
        written_shards=written,
        media_bytes_read=0,
    )


def repack_parquet(
    src_root: str | Path,
    dst_root: str | Path,
    *,
    max_row_group_mb: float = 16.0,
    media_column: str | None = None,
) -> list[dict[str, Any]]:
    """Rewrite Parquet files into small row groups and verify byte-identical media hashes."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    src = Path(src_root).resolve()
    dst = Path(dst_root).resolve()
    dst.mkdir(parents=True, exist_ok=True)
    target_bytes = max(1, int(max_row_group_mb * 1024 * 1024))
    summary: list[dict[str, Any]] = []

    for src_file in sorted(src.rglob("*.parquet")):
        rel = src_file.relative_to(src)
        out_file = dst / rel
        out_file.parent.mkdir(parents=True, exist_ok=True)
        table = pq.read_table(src_file)
        n_rows = table.num_rows
        if n_rows == 0:
            pq.write_table(table, out_file)
            summary.append({"path": rel.as_posix(), "rows": 0, "row_groups": 0})
            continue
        avg_row_bytes = max(1, table.nbytes // n_rows)
        rows_per_group = max(1, target_bytes // avg_row_bytes)
        with pq.ParquetWriter(out_file, table.schema) as writer:
            for start in range(0, n_rows, rows_per_group):
                writer.write_table(table.slice(start, min(rows_per_group, n_rows - start)))

        # Re-read and verify identical row count and per-row media SHA-256.
        re_read = pq.read_table(out_file)
        if re_read.num_rows != n_rows:
            raise ReleaseError("repack_row_count_mismatch", f"{rel}: {re_read.num_rows} != {n_rows}")
        check_cols = (
            [media_column]
            if media_column and media_column in table.column_names
            else [
                c
                for c in table.column_names
                if pa.types.is_binary(table.schema.field(c).type)
                or pa.types.is_large_binary(table.schema.field(c).type)
            ]
        )
        for col in check_cols:
            orig_vals = table[col].to_pylist()
            new_vals = re_read[col].to_pylist()
            for idx, (a, b) in enumerate(zip(orig_vals, new_vals, strict=True)):
                ha = hashlib.sha256(a).hexdigest() if isinstance(a, (bytes, bytearray)) else a
                hb = hashlib.sha256(b).hexdigest() if isinstance(b, (bytes, bytearray)) else b
                if ha != hb:
                    raise ReleaseError(
                        "repack_media_mismatch", f"{rel} row {idx} col {col!r} changed after repack"
                    )
        meta = pq.read_metadata(out_file)
        summary.append(
            {"path": rel.as_posix(), "rows": n_rows, "row_groups": meta.num_row_groups}
        )
    return summary


__all__ = [
    "SHARD_SIZE",
    "DraftTask",
    "IndexReport",
    "IndexedAnswer",
    "IndexedTask",
    "MediaGuardFile",
    "MediaReadViolationError",
    "ShardReader",
    "check_document_isolation",
    "check_public_label_leakage",
    "index_corpus",
    "repack_parquet",
]
