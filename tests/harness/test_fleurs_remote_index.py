"""Tests for Option A (Remote Lazy Indexing) of ``google/fleurs`` and generic HTTPS Parquet corpora.

100% offline: uses mocked HTTP-206 ``RangeFile`` fetchers over in-memory Parquet bytes generated
with the exact raw Hugging Face ``google/fleurs`` schema (including ``audio: struct<bytes, path>``).
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import struct
import threading
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from pydantic import ValidationError

from fi.alk import cli as alk_cli
from fi.alk.bench._errors import BenchError
from fi.alk.bench.sealers import (
    seal_all_bundles,
    seal_bundle,
    verify_sealed_bundle,
)
from fi.alk.harness.corpora import (
    CorpusAccess,
    CorpusDocument,
    CorpusReleases,
    CorpusUnavailable,
    Group,
    MediaGuardFile,
    MediaReadViolationError,
    RangeFile,
    RangeResponse,
    RemoteParquetSource,
    SourceFile,
    discover_hf_fleurs_parquet_sources,
    fleurs_remote_row_transform,
    get_adapter,
    index_remote_corpus,
    probe_remote_parquet,
)
from fi.alk.harness.corpora.index import _parquet_media_ranges
from fi.alk.harness.corpora.licenses import license_text_sha256
from fi.alk.harness.corpora.manifest import compute_corpus_snapshot
from fi.alk.harness.corpora.storage import open_source_file
from fi.alk.harness.releases import ReleaseError
from fi.alk.harness.terminal_verdict import Status
from fi.alk.media import from_wire, parse_wav_mono_float32

_RANGE_HEADER_RE = re.compile(r"^bytes=(\d+)-(\d+)$")


def _public_resolver(host: str, port: int) -> list[str]:
    del host, port
    return ["93.184.216.34"]


def _make_float32_wav(*, sample_rate: int = 16_000, duration_s: float = 1.0) -> bytes:
    """Build a 32-bit IEEE float RIFF WAV (matching HF FLEURS audio bytes)."""
    n_frames = max(1, int(sample_rate * duration_s))
    t = np.linspace(0.0, duration_s, n_frames, dtype=np.float32)
    pcm = (0.2 * np.sin(2.0 * np.pi * 440.0 * t)).astype("<f4").tobytes()
    fmt = struct.pack("<4sIHHIIHH", b"fmt ", 16, 3, 1, sample_rate, sample_rate * 4, 4, 32)
    data = struct.pack("<4sI", b"data", len(pcm)) + pcm
    return struct.pack("<4sI4s", b"RIFF", 4 + len(fmt) + len(data), b"WAVE") + fmt + data


def _build_raw_hf_fleurs_parquet_bytes(
    rows: list[dict[str, Any]], *, row_group_size: int = 1000
) -> bytes:
    """Serialize rows using the exact raw Hugging Face ``google/fleurs`` Parquet schema."""
    audio_type = pa.struct([("bytes", pa.binary()), ("path", pa.string())])
    schema = pa.schema(
        [
            ("id", pa.int32()),
            ("num_samples", pa.int32()),
            ("path", pa.string()),
            ("audio", audio_type),
            ("transcription", pa.string()),
            ("raw_transcription", pa.string()),
            ("gender", pa.int64()),
            ("lang_id", pa.int64()),
            ("language", pa.string()),
            ("lang_group_id", pa.int64()),
        ]
    )
    table = pa.Table.from_pylist(rows, schema=schema)
    buf = io.BytesIO()
    pq.write_table(table, buf, row_group_size=row_group_size)
    return buf.getvalue()


class _MockRangeServer:
    """Thread-safe in-memory HTTP-206 Range server recording every byte range requested per URL."""

    def __init__(self, blobs: dict[str, bytes]) -> None:
        self._blobs = dict(blobs)
        self._etags = {
            url: f'"{hashlib.sha256(data).hexdigest()}"' for url, data in blobs.items()
        }
        self._lock = threading.Lock()
        self.requests: list[tuple[str, int, int]] = []
        self.if_match_headers: list[str | None] = []

    def etag(self, url: str) -> str:
        return self._etags[url]

    def size(self, url: str) -> int:
        return len(self._blobs[url])

    def fetch(self, url: str, headers: dict[str, str] | Any) -> RangeResponse:
        if url not in self._blobs:
            return RangeResponse(status=404, headers={}, body=b"not found")
        data = self._blobs[url]
        etag = self._etags[url]

        # Enforce If-Match when supplied.
        if_match = None
        for k, v in dict(headers).items():
            if k.lower() == "if-match":
                if_match = v
        if if_match is not None and if_match.strip().strip('"') != etag.strip('"'):
            return RangeResponse(status=412, headers={"ETag": etag}, body=b"precondition failed")

        range_hdr = None
        for k, v in dict(headers).items():
            if k.lower() == "range":
                range_hdr = v
        if not range_hdr:
            return RangeResponse(status=200, headers={"ETag": etag}, body=data)
        m = _RANGE_HEADER_RE.match(range_hdr.strip())
        if not m:
            return RangeResponse(status=416, headers={"ETag": etag}, body=b"bad range")
        start, end = int(m.group(1)), int(m.group(2))
        if start < 0 or end >= len(data) or start > end:
            return RangeResponse(status=416, headers={"ETag": etag}, body=b"out of range")
        with self._lock:
            self.requests.append((url, start, end))
            self.if_match_headers.append(if_match)
        chunk = data[start : end + 1]
        return RangeResponse(
            status=206,
            headers={
                "Content-Range": f"bytes {start}-{end}/{len(data)}",
                "Content-Length": str(len(chunk)),
                "Accept-Ranges": "bytes",
                "ETag": etag,
            },
            body=chunk,
        )


def _build_fleurs_mock_fixture() -> tuple[_MockRangeServer, dict[str, Any], dict[str, bytes]]:
    """Build a 2-language (kn_in, en_us) x 3-split raw HF FLEURS mock corpus + manifest JSON."""
    wav_1s = _make_float32_wav(duration_s=1.0)
    wav_long = _make_float32_wav(duration_s=0.6)  # payload small, num_samples marks >60s

    def _row(
        *,
        sent_id: int,
        rec_name: str,
        language_name: str,
        tx: str,
        raw_tx: str,
        num_samples: int = 16_000,
        wav: bytes = wav_1s,
        lang_id: int = 1,
    ) -> dict[str, Any]:
        return {
            "id": sent_id,
            "num_samples": num_samples,
            "path": f"/root/.cache/huggingface/datasets/downloads/extracted/abc/{rec_name}.wav",
            "audio": {"bytes": wav, "path": f"{rec_name}.wav"},
            "transcription": tx,
            "raw_transcription": raw_tx,
            "gender": 0,
            "lang_id": lang_id,
            "language": language_name,
            "lang_group_id": 0,
        }

    # Note: sentence IDs are disjoint across splits (train: 100..102, validation: 200..201, test: 300..302).
    # Includes one >60s utterance in kn_in/train that MUST be skipped by fleurs_remote_row_transform!
    blobs: dict[str, bytes] = {}
    manifest: dict[str, Any] = {
        "kn_in": {
            "train": ["https://huggingface.co/api/datasets/google/fleurs/parquet/kn_in/train/0.parquet"],
            "validation": [
                "https://huggingface.co/api/datasets/google/fleurs/parquet/kn_in/validation/0.parquet"
            ],
            "test": ["https://huggingface.co/api/datasets/google/fleurs/parquet/kn_in/test/0.parquet"],
        },
        "en_us": {
            "train": ["https://huggingface.co/api/datasets/google/fleurs/parquet/en_us/train/0.parquet"],
            "validation": [
                "https://huggingface.co/api/datasets/google/fleurs/parquet/en_us/validation/0.parquet"
            ],
            "test": ["https://huggingface.co/api/datasets/google/fleurs/parquet/en_us/test/0.parquet"],
        },
        # Aggregate "all" config MUST be skipped by discover_hf_fleurs_parquet_sources!
        "all": {
            "train": ["https://huggingface.co/api/datasets/google/fleurs/parquet/all/train/0.parquet"],
            "validation": [
                "https://huggingface.co/api/datasets/google/fleurs/parquet/all/validation/0.parquet"
            ],
            "test": ["https://huggingface.co/api/datasets/google/fleurs/parquet/all/test/0.parquet"],
        },
    }

    blobs[manifest["kn_in"]["train"][0]] = _build_raw_hf_fleurs_parquet_bytes(
        [
            _row(
                sent_id=100,
                rec_name="kn_train_100_a",
                language_name="Kannada",
                tx="ನಮಸ್ಕಾರ ಕರ್ನಾಟಕ",
                raw_tx="ನಮಸ್ಕಾರ, ಕರ್ನಾಟಕ!",
                lang_id=47,
            ),
            _row(
                sent_id=100,
                rec_name="kn_train_100_b",
                language_name="Kannada",
                tx="ನಮಸ್ಕಾರ ಕರ್ನಾಟಕ",
                raw_tx="ನಮಸ್ಕಾರ, ಕರ್ನಾಟಕ!",
                lang_id=47,
            ),
            _row(
                sent_id=101,
                rec_name="kn_train_101_too_long",
                language_name="Kannada",
                tx="ಇದು ತುಂಬಾ ಉದ್ದವಾಗಿದೆ",
                raw_tx="ಇದು ತುಂಬಾ ಉದ್ದವಾಗಿದೆ.",
                num_samples=16_000 * 65,  # 65s > 60s policy limit -> skipped!
                wav=wav_long,
                lang_id=47,
            ),
        ],
        row_group_size=2,
    )
    blobs[manifest["kn_in"]["validation"][0]] = _build_raw_hf_fleurs_parquet_bytes(
        [
            _row(
                sent_id=200,
                rec_name="kn_val_200",
                language_name="Kannada",
                tx="ಶುಭೋದಯ ಗೆಳೆಯ",
                raw_tx="ಶುಭೋದಯ, ಗೆಳೆಯ.",
                lang_id=47,
            ),
        ]
    )
    blobs[manifest["kn_in"]["test"][0]] = _build_raw_hf_fleurs_parquet_bytes(
        [
            _row(
                sent_id=300,
                rec_name="kn_test_300",
                language_name="Kannada",
                tx="ಕನ್ನಡ ಧ್ವನಿ ಪರೀಕ್ಷೆ",
                raw_tx="ಕನ್ನಡ ಧ್ವನಿ ಪರೀಕ್ಷೆ.",
                lang_id=47,
            ),
            _row(
                sent_id=301,
                rec_name="kn_test_301",
                language_name="Kannada",
                tx="ಬೆಂಗಳೂರು ಹವಾಮಾನ",
                raw_tx="ಬೆಂಗಳೂರು ಹವಾಮಾನ.",
                lang_id=47,
            ),
        ]
    )

    blobs[manifest["en_us"]["train"][0]] = _build_raw_hf_fleurs_parquet_bytes(
        [
            _row(
                sent_id=100,
                rec_name="en_train_100",
                language_name="English",
                tx="hello world",
                raw_tx="Hello, world!",
                lang_id=19,
            ),
            _row(
                sent_id=102,
                rec_name="en_train_102",
                language_name="English",
                tx="good evening everyone",
                raw_tx="Good evening, everyone.",
                lang_id=19,
            ),
        ]
    )
    blobs[manifest["en_us"]["validation"][0]] = _build_raw_hf_fleurs_parquet_bytes(
        [
            _row(
                sent_id=200,
                rec_name="en_val_200",
                language_name="English",
                tx="good morning friend",
                raw_tx="Good morning, friend.",
                lang_id=19,
            ),
        ]
    )
    blobs[manifest["en_us"]["test"][0]] = _build_raw_hf_fleurs_parquet_bytes(
        [
            _row(
                sent_id=300,
                rec_name="en_test_300",
                language_name="English",
                tx="speech recognition test",
                raw_tx="Speech recognition test.",
                lang_id=19,
            ),
            _row(
                sent_id=302,
                rec_name="en_test_302",
                language_name="English",
                tx="remote range indexing works",
                raw_tx="Remote range indexing works.",
                lang_id=19,
            ),
        ]
    )

    server = _MockRangeServer(blobs)
    return server, manifest, blobs


# ---------------------------------------------------------------------------
# 1. SourceFile.remote_url HTTPS-only validation & snapshot compatibility
# ---------------------------------------------------------------------------


def test_source_file_remote_url_validation_and_snapshot_compat() -> None:
    valid_url = "https://huggingface.co/api/datasets/google/fleurs/parquet/kn_in/test/0.parquet"
    src_remote = SourceFile(path="kn_in/test/0.parquet", size=1234, etag='"abc123"', remote_url=valid_url)
    assert src_remote.remote_url == valid_url

    # Non-HTTPS, local paths, empty/whitespace, and hostless URLs are strictly rejected.
    for bad_url in (
        "http://huggingface.co/api/datasets/google/fleurs/parquet/kn_in/test/0.parquet",
        "file:///etc/passwd",
        "/tmp/local.parquet",
        "relative/path.parquet",
        "ftp://example.com/data.parquet",
        "https://",
        "",
        "   ",
        " https://example.com/a.parquet",
        "https://example.com/a b.parquet",
    ):
        with pytest.raises(ValidationError):
            SourceFile(path="kn_in/test/0.parquet", size=1234, etag='"abc123"', remote_url=bad_url)

    # Local SourceFile without remote_url computes the exact legacy snapshot (omitting remote_url=None),
    # while setting remote_url cryptographically binds it into CorpusDocument.snapshot.
    sha = "a" * 64
    base_doc = CorpusDocument(
        snapshot="0" * 64,
        adapter="fleurs",
        adapter_version=2,
        split_rule="published-sentence-id",
        groups=[Group(key="en_us.transcription", split="test", labels={"language": "en_us"}, count=0)],
        shards=[],
        sources=[SourceFile(path="f.parquet", size=100, sha256=sha)],
    )
    legacy_dict = base_doc.model_dump(mode="json")
    legacy_dict["sources"][0].pop("remote_url", None)
    assert compute_corpus_snapshot(base_doc) == compute_corpus_snapshot(legacy_dict)

    remote_doc = base_doc.model_copy(
        update={
            "sources": [
                SourceFile(path="f.parquet", size=100, sha256=sha, remote_url=valid_url)
            ]
        }
    )
    assert compute_corpus_snapshot(remote_doc) != compute_corpus_snapshot(base_doc)


# ---------------------------------------------------------------------------
# 2. HF discovery: skips "all", deterministic ordering, language filter
# ---------------------------------------------------------------------------


def test_discover_hf_fleurs_skips_all_and_filters_languages() -> None:
    _, manifest, _ = _build_fleurs_mock_fixture()

    all_sources = discover_hf_fleurs_parquet_sources(manifest_data=manifest)
    paths = [s.path for s in all_sources]
    assert paths == [
        "en_us/train/0.parquet",
        "en_us/validation/0.parquet",
        "en_us/test/0.parquet",
        "kn_in/train/0.parquet",
        "kn_in/validation/0.parquet",
        "kn_in/test/0.parquet",
    ]
    assert all(not p.startswith("all/") for p in paths)

    kn_only = discover_hf_fleurs_parquet_sources(manifest_data=manifest, languages=["kn_in"])
    assert [s.path for s in kn_only] == [
        "kn_in/train/0.parquet",
        "kn_in/validation/0.parquet",
        "kn_in/test/0.parquet",
    ]

    with pytest.raises(ReleaseError, match="corpus_unknown_language"):
        discover_hf_fleurs_parquet_sources(manifest_data=manifest, languages=["zz_zz"])


# ---------------------------------------------------------------------------
# 3. MediaGuardFile + RangeFile: zero audio bytes read, hard block on media
# ---------------------------------------------------------------------------


def test_media_guard_blocks_remote_audio_read_before_network_call() -> None:
    server, manifest, _ = _build_fleurs_mock_fixture()
    url = manifest["kn_in"]["validation"][0]

    rf = RangeFile(
        url,
        size=server.size(url),
        etag=server.etag(url),
        fetcher=server.fetch,
        resolver=_public_resolver,
    )
    adapter = get_adapter("fleurs")
    md, forbidden, _ = _parquet_media_ranges(rf, adapter.META_COLUMNS)
    assert forbidden, "expected non-empty forbidden byte ranges for audio column"
    audio_ranges = [(s, e) for s, e, col in forbidden if col == "audio"]
    assert audio_ranges

    calls_before = len(server.requests)
    with MediaGuardFile(rf, forbidden_ranges=forbidden, close_source=False) as guard:
        pf = pq.ParquetFile(guard, metadata=md, pre_buffer=False)
        with pytest.raises(MediaReadViolationError, match="audio"):
            pf.read_row_group(0, columns=["audio"])
    # Pre-read overlap guard MUST stop before issuing any HTTP Range request into audio bytes!
    assert len(server.requests) == calls_before
    rf.close()


# ---------------------------------------------------------------------------
# 4. index_remote_corpus: zero media bytes, determinism across workers, max_rg
# ---------------------------------------------------------------------------


def test_index_remote_corpus_zero_media_bytes_and_deterministic_shards(tmp_path: Path) -> None:
    server, manifest, blobs = _build_fleurs_mock_fixture()
    sources = discover_hf_fleurs_parquet_sources(manifest_data=manifest)
    adapter = get_adapter("fleurs")

    # Compute exact forbidden audio byte ranges for every mock Parquet blob to independently
    # prove that NOT A SINGLE HTTP-206 request ever overlapped any audio byte range!
    forbidden_by_url: dict[str, list[tuple[int, int, str]]] = {}
    for url, blob in blobs.items():
        _, forb, _ = _parquet_media_ranges(io.BytesIO(blob), adapter.META_COLUMNS)
        forbidden_by_url[url] = forb
        assert any(col == "audio" for _, _, col in forb)

    idx1 = tmp_path / "idx_w1"
    rep1 = index_remote_corpus(
        adapter,
        sources,
        idx1,
        max_workers=1,
        row_transform=fleurs_remote_row_transform,
        dedupe_row_keys=True,
        fetcher=server.fetch,
        resolver=_public_resolver,
    )
    assert rep1.media_bytes_read == 0
    assert rep1.skipped_by_reason.get("duration_outside_policy") == 1
    # 10 valid recordings across kn_in (2 train + 1 val + 2 test) + en_us (2 train + 1 val + 2 test)
    # x 3 canonical families (transcription, verbatim_transcription, language_id) = 30 tasks!
    assert rep1.total_tasks == 30
    assert len(rep1.document.sources) == 6
    for src in rep1.document.sources:
        assert src.remote_url is not None and src.remote_url.startswith("https://")
        assert src.etag == server.etag(src.remote_url)
        assert src.size == server.size(src.remote_url)

    # Independent proof: ZERO HTTP-206 byte ranges requested overlapped ANY audio column chunk!
    assert server.requests, "expected HTTP-206 range requests for footers + metadata columns"
    for req_url, r_start, r_end in server.requests:
        r_end_excl = r_end + 1
        for f_start, f_end, col in forbidden_by_url[req_url]:
            if col == "audio":
                assert r_end_excl <= f_start or r_start >= f_end, (
                    f"HTTP-206 range [{r_start}, {r_end_excl}) overlapped {col} [{f_start}, {f_end}) on {req_url}"
                )

    # Parallel indexing (max_workers=4) MUST produce byte-identical shards & exact same snapshot!
    idx4 = tmp_path / "idx_w4"
    rep4 = index_remote_corpus(
        adapter,
        sources,
        idx4,
        max_workers=4,
        row_transform=fleurs_remote_row_transform,
        dedupe_row_keys=True,
        fetcher=server.fetch,
        resolver=_public_resolver,
    )
    assert rep4.document.snapshot == rep1.document.snapshot
    assert [s.sha256 for s in rep4.document.shards] == [s.sha256 for s in rep1.document.shards]
    assert [s.path for s in rep4.document.sources] == [s.path for s in rep1.document.sources]

    # Resumable re-run into idx4 reuses 100% of shards.
    rep_reuse = index_remote_corpus(
        adapter,
        sources,
        idx4,
        max_workers=4,
        row_transform=fleurs_remote_row_transform,
        dedupe_row_keys=True,
        fetcher=server.fetch,
        resolver=_public_resolver,
    )
    assert rep_reuse.written_shards == 0
    assert rep_reuse.reused_shards == len(rep4.document.shards)

    # Configurable max_row_group_bytes fails loudly when a remote row group exceeds limit.
    with pytest.raises(ReleaseError, match="corpus_row_group_too_large"):
        index_remote_corpus(
            adapter,
            sources[:1],
            tmp_path / "idx_small_rg",
            max_row_group_bytes=128,
            max_workers=1,
            row_transform=fleurs_remote_row_transform,
            fetcher=server.fetch,
            resolver=_public_resolver,
        )


# ---------------------------------------------------------------------------
# 5. End-to-end seal_bundle + verify_sealed_bundle(hosted=True) + GCS manifest
#    + CorpusReleases remote audio fetch via CorpusAccess
# ---------------------------------------------------------------------------


def test_seal_verify_gcs_manifest_and_remote_audio_serve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    server, manifest, _ = _build_fleurs_mock_fixture()
    sources = discover_hf_fleurs_parquet_sources(manifest_data=manifest)

    dist_dir = tmp_path / "dist"
    res = seal_all_bundles(
        dist_dir,
        bundles=["fleurs_asr"],
        hosted=True,
        remote_hf=True,
        remote_sources=sources,
        fetcher=server.fetch,
        resolver=_public_resolver,
        max_workers=4,
    )

    bundle_dir = dist_dir / "fleurs_asr"
    entry = next(e for e in res["catalog"]["bundles"] if e["name"] == "fleurs_asr")
    assert entry["sealed"] is True
    assert entry["offline_fixture_used"] is False
    assert entry["backed_task_count"] == 30
    assert entry["split_counts"] == {"train": 12, "validation": 6, "test": 12}
    assert entry["spdx"] == "CC-BY-4.0"
    assert entry["license_text_sha256"] == license_text_sha256("CC-BY-4.0")

    # Passes strict hosted verification WITHOUT --allow-offline-fixtures!
    v = verify_sealed_bundle(
        bundle_dir,
        hosted=True,
        catalog_entry=entry,
        allow_offline_fixtures=False,
    )
    assert v.ok is True, v.errors
    assert v.offline_fixture_used is False
    assert v.backed_task_count == 30
    assert v.blind_count == 4  # 4 distinct (lang, sentence_id) test docs across 2 languages

    # GCS upload manifest includes ONLY tiny sealed index/manifest files — ZERO .parquet files!
    gcs_manifest = res["gcs_upload_manifest"]
    staged_paths = [obj["local_path"] for obj in gcs_manifest["objects"]]
    assert staged_paths
    assert all(not p.endswith(".parquet") for p in staged_paths)
    assert any(p.startswith("fleurs_asr/shards/") and p.endswith(".sqlite.gz") for p in staged_paths)
    assert gcs_manifest["total_bytes"] < 2 * 1024 * 1024

    # Verify CLI `alk bench seal fleurs_asr --hosted --raw-dir hf://google/fleurs --languages kn_in`
    monkeypatch.setattr(
        "fi.alk.bench.sealers._catalog.discover_hf_fleurs_parquet_sources",
        lambda *, languages=None, resolver=None: discover_hf_fleurs_parquet_sources(
            manifest_data=manifest, languages=languages
        ),
    )
    monkeypatch.setattr(
        "fi.alk.harness.corpora.index.probe_remote_parquet",
        lambda url, **kw: probe_remote_parquet(url, fetcher=server.fetch, resolver=_public_resolver),
    )
    real_range_init = RangeFile.__init__

    def _patched_range_init(self: Any, url: str, *args: Any, **kwargs: Any) -> None:
        if kwargs.get("fetcher") is None:
            kwargs["fetcher"] = server.fetch
        if kwargs.get("resolver") is None:
            kwargs["resolver"] = _public_resolver
        real_range_init(self, url, *args, **kwargs)

    monkeypatch.setattr(RangeFile, "__init__", _patched_range_init)

    cli_dist = tmp_path / "cli_dist"
    rc = alk_cli.main(
        [
            "bench",
            "seal",
            "fleurs_asr",
            "--out",
            str(cli_dist),
            "--hosted",
            "--raw-dir",
            "hf://google/fleurs",
            "--languages",
            "kn_in",
        ]
    )
    assert rc == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["bundle"] == "fleurs_asr"
    assert cli_out["hosted_backed_task_total"] == 15  # kn_in: 5 valid rows * 3 families

    v_cli = verify_sealed_bundle(
        cli_dist / "fleurs_asr", hosted=True, allow_offline_fixtures=False
    )
    assert v_cli.ok is True, v_cli.errors

    # Serve the sealed remote-indexed bundle via CorpusReleases with CorpusAccess(root=bundle_dir):
    # local shards live under bundle_dir/shards/, NO local .parquet files exist, so audio is
    # fetched lazily on demand from source.remote_url via HTTP-206 RangeFile!
    assert not list(bundle_dir.rglob("*.parquet"))
    releases = CorpusReleases(
        [(bundle_dir / "environment", bundle_dir / "suite")],
        access=CorpusAccess(root=bundle_dir),
        verify_hosted_license=True,
        fetcher=server.fetch,
        resolver=_public_resolver,
    )
    try:
        server.requests.clear()
        ep = releases.open_episode("fleurs_asr", split="test", index=0, task=None)
        try:
            obs = ep.observe()
            assert len(obs.blocks) == 2
            decoded = from_wire(obs.blocks)
            media_obj = decoded[0]
            assert media_obj.kind == "audio"
            samples, sr, frames = parse_wav_mono_float32(media_obj.data)
            assert sr == 16_000 and frames == 16_000 and len(samples) == 16_000
            # Confirm RangeFile actually fetched remote audio bytes with pinned If-Match ETag.
            assert server.requests
            assert any(hdr is not None for hdr in server.if_match_headers)
            ep.set_answer("speech recognition test")
            decision = releases.grade(ep)
            assert decision.status in (Status.PASSED, Status.FAILED)
        finally:
            ep.close()
    finally:
        releases.close()

    # Remote-only CorpusAccess() also opens SourceFile.remote_url directly via RangeFile,
    # while CorpusAccess(root=bundle_dir, allow_remote_sources=False) refuses remote fallback.
    corpus_doc = CorpusDocument.model_validate(
        json.loads((bundle_dir / "suite" / "corpus.json").read_text(encoding="utf-8"))
    )
    src0 = corpus_doc.sources[0]
    rf_direct = open_source_file(
        CorpusAccess(), src0, fetcher=server.fetch, resolver=_public_resolver
    )
    assert isinstance(rf_direct, RangeFile)
    assert rf_direct.read(4) == b"PAR1"
    rf_direct.close()

    with pytest.raises(CorpusUnavailable, match="corpus object missing"):
        open_source_file(
            CorpusAccess(root=bundle_dir, allow_remote_sources=False),
            src0,
            fetcher=server.fetch,
            resolver=_public_resolver,
        )


def test_remote_hf_rejected_for_unsupported_bundle_and_bad_uri(tmp_path: Path) -> None:
    with pytest.raises(BenchError, match="sealer_remote_hf_unsupported"):
        seal_bundle("sarvam_indic_ocr", tmp_path / "s", hosted=True, remote_hf=True)

    with pytest.raises(BenchError, match="sealer_remote_hf_unsupported"):
        seal_bundle(
            "fleurs_asr", tmp_path / "f", hosted=True, raw_dir="hf://unknown/dataset"
        )
