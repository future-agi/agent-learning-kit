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
import os
import re
import sqlite3
import tempfile
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ..releases import ReleaseError
from .manifest import (
    DEFAULT_MAX_ROW_GROUP_BYTES,
    DEFAULT_REMOTE_MAX_ROW_GROUP_BYTES,
    CorpusDocument,
    Group,
    IndexShard,
    RenderPolicy,
    SourceFile,
    compute_corpus_snapshot,
)
from .storage import (
    DEFAULT_REQUEST_DEADLINE_SECONDS,
    FetcherFn,
    RangeFile,
    ResolverFn,
    _default_http_fetch,
    probe_remote_parquet,
)
from .verdict import normalize_text

SHARD_SIZE = 20_000
DEFAULT_REMOTE_MAX_WORKERS = 12
HF_FLEURS_PARQUET_API_URL = "https://huggingface.co/api/datasets/google/fleurs/parquet"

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
    """Read-only file wrapper that raises ``MediaReadViolationError`` if any media byte is read.

    Accepts either a local :class:`Path` / ``str`` (opened ``"rb"``) or any seekable binary
    file-like object such as :class:`RangeFile`. Overlap is checked **before** issuing the
    underlying read (when ``size > 0``) as well as after, so remote range readers never even
    request media column bytes over the network.
    """

    def __init__(
        self,
        path: Path | str | Any,
        *,
        forbidden_ranges: Sequence[tuple[int, int, str]],
        close_source: bool = True,
        strict: bool = True,
    ) -> None:
        super().__init__()
        if isinstance(path, (Path, str)):
            self._fp: Any = Path(path).open("rb")
            self._close_source = True
        else:
            self._fp = path
            self._close_source = bool(close_source)
        self._forbidden = sorted(forbidden_ranges, key=lambda r: r[0])
        self._strict = bool(strict)
        self.bytes_read = 0
        self.media_bytes_read = 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return int(self._fp.tell())

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        return int(self._fp.seek(offset, whence))

    def _overlap_bytes(self, start: int, end: int) -> int:
        if end <= start or not self._forbidden:
            return 0
        total = 0
        cursor = start
        for f_start, f_end, _col_name in self._forbidden:
            if f_end <= cursor:
                continue
            if f_start >= end:
                break
            ov_start = max(cursor, f_start)
            ov_end = min(end, f_end)
            if ov_end > ov_start:
                total += ov_end - ov_start
                cursor = ov_end
                if cursor >= end:
                    break
        return total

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
        start = self.tell()
        if self._strict and size is not None and size > 0:
            self._check_overlap(start, start + size)
        data = self._fp.read(-1 if size is None else size)
        end = start + len(data)
        self.bytes_read += len(data)
        overlap = self._overlap_bytes(start, end)
        if overlap > 0:
            self.media_bytes_read += overlap
            if self._strict:
                self._check_overlap(start, end)
        return data

    def readinto(self, b: Any) -> int:
        start = self.tell()
        if self._strict and len(b) > 0:
            self._check_overlap(start, start + len(b))
        n = self._fp.readinto(b)
        if n is None:
            return 0
        end = start + n
        self.bytes_read += n
        overlap = self._overlap_bytes(start, end)
        if overlap > 0:
            self.media_bytes_read += overlap
            if self._strict:
                self._check_overlap(start, end)
        return n

    def close(self) -> None:
        try:
            if self._close_source and hasattr(self._fp, "close"):
                self._fp.close()
        finally:
            super().close()


def _read_parquet_metadata_exact(fp: Any) -> Any:
    """Read ONLY the exact Parquet footer (last 8 bytes + ``footer_len``) with zero 64 KiB overshoot."""
    import struct

    import pyarrow.parquet as pq

    fp.seek(0, io.SEEK_END)
    file_size = int(fp.tell())
    if file_size < 12:
        raise ReleaseError("corpus_parquet_invalid", "parquet object smaller than 12 bytes")
    fp.seek(file_size - 8, io.SEEK_SET)
    tail8 = fp.read(8)
    if len(tail8) != 8 or tail8[4:] != b"PAR1":
        raise ReleaseError("corpus_parquet_invalid", "parquet object missing PAR1 footer magic")
    footer_len = int(struct.unpack("<I", tail8[:4])[0])
    if footer_len <= 0 or footer_len + 12 > file_size:
        raise ReleaseError("corpus_parquet_invalid", f"invalid parquet footer length {footer_len}")
    fp.seek(file_size - 8 - footer_len, io.SEEK_SET)
    footer_bytes = fp.read(footer_len)
    if len(footer_bytes) != footer_len:
        raise ReleaseError("corpus_parquet_invalid", "truncated parquet footer read")
    return pq.read_metadata(io.BytesIO(b"PAR1" + footer_bytes + tail8))


def _parquet_media_ranges(
    path: Path | str | Any, meta_columns: Sequence[str]
) -> tuple[Any, list[tuple[int, int, str]], int]:
    """Read Parquet footer ONLY and return ``(metadata, forbidden_media_byte_ranges, max_row_group_bytes)``."""
    import pyarrow.parquet as pq

    md = pq.read_metadata(path) if isinstance(path, (Path, str)) else _read_parquet_metadata_exact(path)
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


def find_document_overlap(tasks: Sequence[DraftTask]) -> list[str]:
    """Return sorted ``document_id`` values appearing in more than one split."""
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE doc_splits(document_id TEXT NOT NULL, split TEXT NOT NULL)")
        conn.executemany(
            "INSERT INTO doc_splits VALUES (?, ?)",
            [(t.document_id, t.split) for t in tasks],
        )
        return [
            row[0]
            for row in conn.execute(
                "SELECT document_id FROM doc_splits GROUP BY document_id HAVING COUNT(DISTINCT split) > 1 ORDER BY document_id"
            ).fetchall()
        ]
    finally:
        conn.close()


def check_document_isolation(tasks: Sequence[DraftTask]) -> int:
    """Enforce ``SELECT document_id ... HAVING COUNT(DISTINCT split) > 1`` returns zero rows."""
    leaked = find_document_overlap(tasks)
    if leaked:
        sample = leaked[:10]
        raise ReleaseError(
            "corpus_split_leak",
            f"{len(leaked)} document_id(s) appear in more than one split (e.g. {sample})",
        )
    return len(leaked)


def count_corpus_document_overlap(doc: CorpusDocument, index_dir: str | Path) -> int:
    """Count ``document_id`` values appearing in >1 split across all indexed SQLite shards."""
    root = Path(index_dir).resolve()
    splits_by_doc: dict[str, set[str]] = {}
    with tempfile.TemporaryDirectory(prefix="alk-overlap-check-") as td:
        td_path = Path(td)
        for idx, shard in enumerate(doc.shards):
            shard_file = root / shard.path
            if not shard_file.is_file():
                raise ReleaseError(
                    "corpus_shard_missing",
                    f"indexed shard {shard.path!r} not found under {root}",
                )
            tmp_db = td_path / f"shard_{idx}.sqlite"
            try:
                tmp_db.write_bytes(gzip.decompress(shard_file.read_bytes()))
                conn = sqlite3.connect(f"file:{tmp_db}?mode=ro", uri=True)
                try:
                    for doc_id, split in conn.execute(
                        "SELECT DISTINCT document_id, split FROM tasks"
                    ):
                        splits_by_doc.setdefault(str(doc_id), set()).add(str(split))
                finally:
                    conn.close()
            finally:
                tmp_db.unlink(missing_ok=True)
    return sum(1 for splits in splits_by_doc.values() if len(splits) > 1)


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
    document_overlap: int = 0


@dataclass(frozen=True)
class RemoteParquetSource:
    """One remote HTTPS Parquet file to index lazily via HTTP-206 Range requests."""

    path: str
    url: str
    size: int | None = None
    etag: str | None = None
    headers: Mapping[str, str] = field(default_factory=dict, repr=False)
    context: Mapping[str, Any] = field(default_factory=dict)


RowTransformFn = Callable[
    [Mapping[str, Any], RemoteParquetSource],
    tuple[Mapping[str, Any] | None, Mapping[str, int]],
]


def _finalize_index(
    adapter: Any,
    *,
    sources: list[SourceFile],
    drafts: list[DraftTask],
    skipped: dict[str, int],
    out_path: Path,
    render_policy: RenderPolicy | None,
    shard_size: int,
    effective_seed: int,
    media_bytes_read: int = 0,
) -> IndexReport:
    """Run isolation/leakage checks, build deterministic SQLite shards, and write ``corpus.json``."""
    if not drafts:
        raise ReleaseError("corpus_empty", f"adapter {adapter.name!r} emitted zero tasks")

    # 1. Document isolation check across splits.
    document_overlap = check_document_isolation(drafts)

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
    shards_dir = out_path / "shards"
    shards_dir.mkdir(parents=True, exist_ok=True)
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
        media_bytes_read=media_bytes_read,
        document_overlap=document_overlap,
    )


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
    (out_path / "shards").mkdir(parents=True, exist_ok=True)

    parquet_files = sorted(
        p for p in root_path.rglob("*.parquet") if p.is_file() and not p.is_symlink()
    )
    if not parquet_files:
        raise ReleaseError("corpus_empty", f"no .parquet files found under {root_path}")

    sources: list[SourceFile] = []
    drafts: list[DraftTask] = []
    skipped: dict[str, int] = {}
    meta_cols = tuple(adapter.META_COLUMNS)
    total_media_bytes = 0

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
            total_media_bytes += guard.media_bytes_read

    return _finalize_index(
        adapter,
        sources=sources,
        drafts=drafts,
        skipped=skipped,
        out_path=out_path,
        render_policy=render_policy,
        shard_size=shard_size,
        effective_seed=effective_seed,
        media_bytes_read=total_media_bytes,
    )


def index_remote_corpus(
    adapter: Any,
    remote_sources: Sequence[RemoteParquetSource],
    out_dir: str | Path,
    *,
    render_policy: RenderPolicy | None = None,
    shard_size: int = SHARD_SIZE,
    max_row_group_bytes: int = DEFAULT_REMOTE_MAX_ROW_GROUP_BYTES,
    seed: int | None = None,
    max_workers: int = DEFAULT_REMOTE_MAX_WORKERS,
    row_transform: RowTransformFn | None = None,
    meta_columns: Sequence[str] | None = None,
    dedupe_row_keys: bool = False,
    fetcher: FetcherFn | None = None,
    resolver: ResolverFn | None = None,
    timeout_seconds: float = DEFAULT_REQUEST_DEADLINE_SECONDS,
) -> IndexReport:
    """Index remote HTTPS Parquet URLs via HTTP-206 Range requests + :class:`MediaGuardFile`.

    Zero media bytes are downloaded: each remote Parquet file is probed once for size/ETag, its
    footer is read via :class:`RangeFile`, media byte ranges are locked out by
    :class:`MediaGuardFile`, and only metadata columns are read across a bounded thread pool.
    Results are collected in exact deterministic input order so shards and
    ``CorpusDocument.snapshot`` are 100% reproducible regardless of thread scheduling.
    """
    import pyarrow.parquet as pq

    if not remote_sources:
        raise ReleaseError("corpus_empty", "remote_sources is empty")

    effective_seed = int(getattr(adapter, "default_seed", 0)) if seed is None else int(seed)
    out_path = Path(out_dir).resolve()
    (out_path / "shards").mkdir(parents=True, exist_ok=True)
    effective_meta_cols = tuple(meta_columns) if meta_columns is not None else tuple(adapter.META_COLUMNS)
    worker_count = max(1, min(int(max_workers), len(remote_sources)))

    def _index_one(
        file_idx: int, spec: RemoteParquetSource
    ) -> tuple[SourceFile, list[DraftTask], dict[str, int], int]:
        parsed = urlparse(spec.url)
        if parsed.scheme.lower() != "https" or not parsed.hostname:
            raise ReleaseError(
                "corpus_remote_url_invalid",
                f"{spec.path}: remote_url must use https:// with a valid host",
            )

        if spec.size is not None and spec.etag:
            fetch_url = spec.url
            size = int(spec.size)
            etag = str(spec.etag)
        else:
            meta = probe_remote_parquet(
                spec.url,
                headers=spec.headers,
                fetcher=fetcher,
                resolver=resolver,
                timeout_seconds=timeout_seconds,
            )
            if not meta.etag:
                raise ReleaseError(
                    "corpus_remote_missing_etag",
                    f"{spec.path}: remote object did not provide an ETag to pin",
                )
            fetch_url = meta.final_url
            size = meta.size
            etag = meta.etag

        source_entry = SourceFile(
            path=spec.path,
            size=size,
            etag=etag,
            remote_url=spec.url,
        )

        # Forward caller headers only when talking to the original host (avoid leaking auth to CDN).
        orig_host = (parsed.hostname or "").lower()
        fetch_host = (urlparse(fetch_url).hostname or "").lower()
        range_headers = spec.headers if fetch_host == orig_host else {}

        rf = RangeFile(
            fetch_url,
            size=size,
            etag=etag,
            headers=range_headers,
            fetcher=fetcher,
            resolver=resolver,
            timeout_seconds=timeout_seconds,
        )
        file_drafts: list[DraftTask] = []
        file_skips: dict[str, int] = {}
        media_bytes = 0
        try:
            md, forbidden_ranges, file_max_rg = _parquet_media_ranges(rf, effective_meta_cols)
            if file_max_rg > max_row_group_bytes:
                raise ReleaseError(
                    "corpus_row_group_too_large",
                    f"{spec.path} has a row group of {file_max_rg} bytes (limit {max_row_group_bytes})",
                )
            with MediaGuardFile(rf, forbidden_ranges=forbidden_ranges, close_source=False) as guard:
                pf = pq.ParquetFile(guard, metadata=md, pre_buffer=False)
                schema_names = set(pf.schema_arrow.names)
                present_cols = [c for c in effective_meta_cols if c in schema_names]
                for rg_idx in range(pf.num_row_groups):
                    table = pf.read_row_group(rg_idx, columns=present_cols)
                    rows = table.to_pylist()
                    for row_offset, row in enumerate(rows):
                        effective_row: Mapping[str, Any] = row
                        if row_transform is not None:
                            transformed, xform_skips = row_transform(row, spec)
                            for reason, count in xform_skips.items():
                                file_skips[reason] = file_skips.get(reason, 0) + int(count)
                            if transformed is None:
                                continue
                            effective_row = transformed
                        row_tasks, row_skips = adapter.tasks(
                            effective_row,
                            source_file=file_idx,
                            row_group=rg_idx,
                            row_offset=row_offset,
                            seed=effective_seed,
                        )
                        file_drafts.extend(row_tasks)
                        for reason, count in row_skips.items():
                            file_skips[reason] = file_skips.get(reason, 0) + int(count)
                media_bytes = guard.media_bytes_read
        finally:
            rf.close()

        return source_entry, file_drafts, file_skips, media_bytes

    ordered_results: list[tuple[SourceFile, list[DraftTask], dict[str, int], int] | None] = [
        None
    ] * len(remote_sources)

    if worker_count == 1:
        for idx, spec in enumerate(remote_sources):
            ordered_results[idx] = _index_one(idx, spec)
    else:
        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            futures = {
                pool.submit(_index_one, idx, spec): idx
                for idx, spec in enumerate(remote_sources)
            }
            for fut in as_completed(futures):
                idx = futures[fut]
                ordered_results[idx] = fut.result()

    sources: list[SourceFile] = []
    drafts: list[DraftTask] = []
    skipped: dict[str, int] = {}
    total_media_bytes = 0
    seen_task_keys: set[tuple[str, str, str]] = set()

    for item in ordered_results:
        assert item is not None
        src_entry, file_drafts, file_skips, file_media_bytes = item
        sources.append(src_entry)
        total_media_bytes += file_media_bytes
        for reason, count in file_skips.items():
            skipped[reason] = skipped.get(reason, 0) + int(count)
        if dedupe_row_keys:
            for task in file_drafts:
                tkey = (task.split, task.family, task.row_key)
                if tkey in seen_task_keys:
                    skipped["duplicate_row_key"] = skipped.get("duplicate_row_key", 0) + 1
                    continue
                seen_task_keys.add(tkey)
                drafts.append(task)
        else:
            drafts.extend(file_drafts)

    return _finalize_index(
        adapter,
        sources=sources,
        drafts=drafts,
        skipped=skipped,
        out_path=out_path,
        render_policy=render_policy,
        shard_size=shard_size,
        effective_seed=effective_seed,
        media_bytes_read=total_media_bytes,
    )


def fleurs_remote_row_transform(
    row: Mapping[str, Any],
    spec: RemoteParquetSource,
) -> tuple[Mapping[str, Any] | None, dict[str, int]]:
    """Transform one raw Hugging Face ``google/fleurs`` metadata row for :class:`FleursAdapter`.

    Reuses :func:`~fi.alk.harness.corpora.prep.fleurs.convert_fleurs_row` with
    ``require_audio_bytes=False`` so zero audio bytes are required while strictly preserving
    duration ``[0.5, 60.0]`` s, 16 kHz sample rate, ``recording_id(path)``, and transcript checks.
    """
    from .prep.fleurs import convert_fleurs_row

    lang = str(spec.context.get("lang") or row.get("lang") or "").strip() or None
    split = str(spec.context.get("split") or row.get("split") or "").strip() or None

    # Already-prepared adapter-schema row (e.g. mirrored prepared FLEURS parquet)
    if row.get("row_key") and row.get("lang") and row.get("split") and row.get("recording_id"):
        if row.get("num_samples") is not None:
            try:
                dur = int(row["num_samples"]) / float(row.get("sample_rate") or 16_000)
            except (TypeError, ValueError, ZeroDivisionError):
                return None, {"duration_outside_policy": 1}
            if not (0.5 <= dur <= 60.0):
                return None, {"duration_outside_policy": 1}
        return row, {}

    return convert_fleurs_row(
        row,
        language=lang,
        split=split,
        require_audio_bytes=False,
    )


def discover_hf_fleurs_parquet_sources(
    *,
    languages: Sequence[str] | None = None,
    splits: Sequence[str] | None = None,
    api_url: str = HF_FLEURS_PARQUET_API_URL,
    hf_token: str | None = None,
    manifest_data: Mapping[str, Any] | None = None,
    fetcher: FetcherFn | None = None,
    resolver: ResolverFn | None = None,
    timeout_seconds: float = DEFAULT_REQUEST_DEADLINE_SECONDS,
) -> list[RemoteParquetSource]:
    """Discover per-language Hugging Face ``google/fleurs`` Parquet URLs in deterministic order.

    * Skips the aggregate ``"all"`` config so recordings are never double-counted.
    * Optionally filters to ``languages`` (failing loudly on unknown language codes) and ``splits``.
    * Returns :class:`RemoteParquetSource` entries sorted strictly by ``(lang, split_order, file_idx)``.
    """
    from .prep.fleurs import _normalize_split, language_code

    token = (
        hf_token
        or os.environ.get("HF_TOKEN")
        or os.environ.get("HUGGING_FACE_HUB_TOKEN")
        or ""
    ).strip()
    req_headers: dict[str, str] = {"Accept": "application/json"}
    source_headers: dict[str, str] = {}
    if token:
        req_headers["Authorization"] = f"Bearer {token}"
        source_headers["Authorization"] = f"Bearer {token}"

    if manifest_data is None:
        if fetcher is not None:
            resp = fetcher(api_url, req_headers)
            if resp.status != 200:
                raise ReleaseError(
                    "corpus_remote_discovery_failed",
                    f"HF parquet manifest request failed with status {resp.status}",
                )
            body = resp.body
        else:
            resp = _default_http_fetch(
                api_url,
                req_headers,
                expected_status=200,
                max_bytes=16 * 1024 * 1024,
                deadline_seconds=timeout_seconds,
                resolver=resolver,
            )
            body = resp.body
        try:
            loaded = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ReleaseError(
                "corpus_remote_discovery_failed",
                f"invalid JSON from HF parquet API: {exc}",
            ) from exc
        if not isinstance(loaded, Mapping):
            raise ReleaseError(
                "corpus_remote_discovery_failed",
                "expected JSON object from HF parquet API",
            )
        manifest_data = loaded

    available_langs = sorted(
        str(k)
        for k, v in manifest_data.items()
        if str(k) != "all" and isinstance(v, Mapping)
    )
    if not available_langs:
        raise ReleaseError("corpus_empty", "no per-language configs found in HF FLEURS manifest")

    if languages is not None:
        wanted_langs = sorted({language_code(lang) for lang in languages})
        missing = sorted(set(wanted_langs) - set(available_langs))
        if missing:
            raise ReleaseError(
                "corpus_unknown_language",
                f"unknown FLEURS language(s): {missing}",
            )
        selected_langs = wanted_langs
    else:
        selected_langs = available_langs

    wanted_splits: set[str] | None = None
    if splits is not None:
        wanted_splits = set()
        for raw_s in splits:
            norm = _normalize_split(raw_s)
            if norm is None:
                raise ReleaseError("corpus_unknown_split", f"unknown FLEURS split {raw_s!r}")
            wanted_splits.add(norm)

    split_order = {"train": 0, "validation": 1, "test": 2}
    sources: list[RemoteParquetSource] = []
    for lang in selected_langs:
        split_map = manifest_data.get(lang)
        if not isinstance(split_map, Mapping):
            continue
        # Normalize split keys (e.g. dev -> validation) and sort canonically.
        normalized_splits: list[tuple[int, str, list[str]]] = []
        for raw_split, raw_urls in split_map.items():
            norm_split = _normalize_split(raw_split)
            if norm_split is None:
                continue
            if wanted_splits is not None and norm_split not in wanted_splits:
                continue
            if not isinstance(raw_urls, Sequence) or isinstance(raw_urls, (str, bytes)):
                continue
            url_list = [str(u).strip() for u in raw_urls if str(u).strip()]
            normalized_splits.append((split_order.get(norm_split, 99), norm_split, url_list))
        normalized_splits.sort(key=lambda item: (item[0], item[1]))

        for _rank, norm_split, url_list in normalized_splits:
            for file_idx, url in enumerate(url_list):
                parsed = urlparse(url)
                if parsed.scheme.lower() != "https" or not parsed.hostname:
                    raise ReleaseError(
                        "corpus_remote_url_invalid",
                        f"discovered non-HTTPS URL for {lang}/{norm_split}/{file_idx}: {url!r}",
                    )
                sources.append(
                    RemoteParquetSource(
                        path=f"{lang}/{norm_split}/{file_idx}.parquet",
                        url=url,
                        headers=source_headers,
                        context={
                            "lang": lang,
                            "split": norm_split,
                            "file_idx": file_idx,
                        },
                    )
                )

    if not sources:
        raise ReleaseError("corpus_empty", "no remote FLEURS parquet files matched the filter")
    return sources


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
    "DEFAULT_REMOTE_MAX_WORKERS",
    "HF_FLEURS_PARQUET_API_URL",
    "SHARD_SIZE",
    "DraftTask",
    "IndexReport",
    "IndexedAnswer",
    "IndexedTask",
    "MediaGuardFile",
    "MediaReadViolationError",
    "RemoteParquetSource",
    "RowTransformFn",
    "ShardReader",
    "check_document_isolation",
    "check_public_label_leakage",
    "count_corpus_document_overlap",
    "discover_hf_fleurs_parquet_sources",
    "find_document_overlap",
    "fleurs_remote_row_transform",
    "index_corpus",
    "index_remote_corpus",
    "repack_parquet",
]
