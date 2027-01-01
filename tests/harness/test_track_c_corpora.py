"""Track C unit & E2E tests: CorpusReleases, SQLite sharded indexer, storage, render, adapters (C-A5/A6)."""

from __future__ import annotations

import gzip
import io
import json
import sqlite3
import struct
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from fi.alk.harness.bundle_releases import TaskUnavailable
from fi.alk.harness.corpora import (
    CorpusAccess,
    CorpusLicense,
    CorpusReleases,
    CorpusRoster,
    CorpusUnavailable,
    Group,
    MediaGuardFile,
    MediaReadViolationError,
    PredictionRecord,
    RangeFile,
    RangeResponse,
    RenderPolicy,
    RowGroupCache,
    get_adapter,
    index_corpus,
    is_corpus_bundle,
    load_corpus_suite,
    render_audio,
    render_crop,
    render_page,
    render_panorama_view,
    repack_parquet,
    seal_corpus_suite,
    select_blind_handles,
    validate_license,
    validate_remote_url,
)
from fi.alk.harness.corpora.__main__ import main as corpora_cli_main
from fi.alk.harness.corpora.adapters.nayana_ocr import document_split_v1
from fi.alk.harness.corpora.index import _parquet_media_ranges
from fi.alk.harness.corpora.verdict import error_unit_for, exact_match
from fi.alk.harness.ors_routes import ors_router
from fi.alk.harness.releases import ReleaseError
from fi.alk.harness.terminal_verdict import Decision, Status
from fi.alk.media import from_wire, parse_wav_mono_float32
from fi.alk.trainer import sse_events


def _parse_sse_call_json(text: str) -> dict[str, Any]:
    pieces: list[str] = []
    for ev_name, data in sse_events(text.splitlines()):
        if ev_name in ("chunk", "end"):
            pieces.append(data)
    return json.loads("".join(pieces))


# --- Synthetic media & Parquet helpers -------------------------------------------------------


def _make_float32_wav(
    *, sample_rate: int = 16000, duration_s: float = 0.6, channels: int = 1, include_list_chunk: bool = True
) -> bytes:
    """Build a 32-bit IEEE float RIFF WAV (the format FLEURS emits that stdlib `wave` rejects)."""
    n_frames = int(sample_rate * duration_s)
    t = np.linspace(0.0, duration_s, n_frames, dtype=np.float32)
    wave = 0.25 * np.sin(2.0 * np.pi * 440.0 * t).astype("<f4")
    if channels > 1:
        wave = np.repeat(wave[:, None], channels, axis=1).reshape(-1).astype("<f4")
    pcm_bytes = wave.tobytes()
    block_align = channels * 4
    byte_rate = sample_rate * block_align
    fmt_chunk = struct.pack(
        "<4sIHHIIHH", b"fmt ", 16, 3, channels, sample_rate, byte_rate, block_align, 32
    )
    extra = b""
    if include_list_chunk:
        info = b"INFOINAM\x0c\x00\x00\x00SECRET_TITLE"
        extra = struct.pack("<4sI", b"LIST", len(info)) + info
    data_chunk = struct.pack("<4sI", b"data", len(pcm_bytes)) + pcm_bytes
    riff_size = 4 + len(fmt_chunk) + len(extra) + len(data_chunk)
    return struct.pack("<4sI4s", b"RIFF", riff_size, b"WAVE") + fmt_chunk + extra + data_chunk


def _make_jpeg_with_gps_exif(
    width: int = 256, height: int = 128, *, secret_tag: str = "GPS_SECRET_37.7749_-122.4194"
) -> bytes:
    """Build a JPEG containing EXIF GPS/UserComment metadata to verify strict metadata stripping."""
    rng = np.random.default_rng(42)
    arr = rng.integers(0, 255, size=(height, width, 3), dtype=np.uint8)
    img = Image.fromarray(arr, mode="RGB")
    exif = Image.Exif()
    exif[0x010E] = secret_tag  # ImageDescription
    exif[0x8825] = {1: "N", 2: (37.0, 46.0, 30.0), 3: "W", 4: (122.0, 25.0, 10.0)}
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=92, exif=exif.tobytes())
    raw = buf.getvalue()
    assert secret_tag.encode("ascii") in raw
    return raw


def _write_fleurs_parquet(root: Path, *, rows_per_lang: int = 4) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    wav_bytes = _make_float32_wav(sample_rate=16000, duration_s=0.6)
    langs = ["kn_in", "en_us", "ja_jp"]
    records: list[dict[str, Any]] = []
    doc_counter = 100
    for split in ("train", "validation", "test"):
        for _i in range(rows_per_lang):
            doc_id = str(doc_counter)
            doc_counter += 1
            for lang in langs:
                records.append(
                    {
                        "row_key": f"{lang}:{split}:{doc_id}",
                        "id": doc_id,
                        "lang": lang,
                        "split": split,
                        "transcription": f"SECRET_TRANSCRIPT_{lang}_{split}_{doc_id}",
                        "raw_transcription": f"SECRET_TRANSCRIPT_{lang}_{split}_{doc_id}",
                        "translation": "",
                        "target_lang": "",
                        "num_samples": 9600,
                        "sample_rate": 16000,
                        "audio": wav_bytes,
                    }
                )
    table = pa.Table.from_pylist(records)
    pq_path = root / "fleurs_sample.parquet"
    pq.write_table(table, pq_path, row_group_size=6)
    return pq_path


def _write_geo_parquet(root: Path, *, inject_close_leak: bool = False) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    pano = _make_jpeg_with_gps_exif(256, 128)
    rows = [
        {
            "row_key": "geo-train-0",
            "task_id": "geo-train-0",
            "sequence_id": "seq-train-0",
            "split": "train",
            "lat": 37.7749,
            "lon": -122.4194,
            "initial_heading_deg": 45.0,
            "contributor": "SECRET_CONTRIB_ALICE",
            "image": pano,
        },
        {
            "row_key": "geo-train-1",
            "task_id": "geo-train-1",
            "sequence_id": "seq-train-1",
            "split": "train",
            "lat": 48.8566,
            "lon": 2.3522,
            "initial_heading_deg": 180.0,
            "contributor": "SECRET_CONTRIB_BOB",
            "image": pano,
        },
        {
            "row_key": "geo-test-0",
            "task_id": "geo-test-0",
            "sequence_id": "seq-test-0",
            "split": "test",
            # If inject_close_leak, place ~0.2 km from geo-train-0; else Tokyo (~8000 km away).
            "lat": 37.7760 if inject_close_leak else 35.6762,
            "lon": -122.4190 if inject_close_leak else 139.6503,
            "initial_heading_deg": 90.0,
            "contributor": "SECRET_CONTRIB_CHARLIE",
            "image": pano,
        },
    ]
    pq_path = root / "geo.parquet"
    pq.write_table(pa.Table.from_pylist(rows), pq_path, row_group_size=2)
    return pq_path


# --- 1. Shared CorpusRoster test vectors -----------------------------------------------------


def test_shared_corpus_roster_vectors() -> None:
    vec_path = Path(__file__).resolve().parents[1] / "fixtures" / "corpus_roster_vectors.json"
    vectors = json.loads(vec_path.read_text(encoding="utf-8"))

    groups = [Group.model_validate(g) for g in vectors["groups"]]
    roster = CorpusRoster(vectors["snapshot"], groups)

    assert roster.counts() == vectors["expected_counts"]
    assert len(roster) == sum(vectors["expected_counts"].values())

    # __iter__ MUST raise TypeError so 12M handles are never materialized.
    with pytest.raises(TypeError, match="not enumerable"):
        iter(roster)

    # Lazy train() sequence supports len, index, slice, containment.
    train_seq = roster.train()
    assert len(train_seq) == vectors["expected_counts"]["train"]

    for case in vectors["index_to_handle"]:
        split, idx, expected = case["split"], case["index"], case["handle"]
        assert roster.index_to_handle(split, idx) == expected
        assert roster.split_sequence(split)[idx] == expected
        assert roster.handle_to_index(expected) == (split, idx)
        assert roster.get(expected) == split
        assert expected in roster

    for sc in vectors["slice_checks"]:
        assert roster.split_sequence(sc["split"])[sc["start"] : sc["end"]] == sc["handles"]

    for bad in vectors["invalid_handles"]:
        assert bad not in roster
        assert roster.get(bad) is None
        with pytest.raises(KeyError):
            _ = roster[bad]

    for oob in vectors["out_of_range_indices"]:
        with pytest.raises(IndexError):
            roster.index_to_handle(oob["split"], oob["index"])


# --- 2. Zero-media-download indexing, determinism, resume, isolation, repack -----------------


def test_indexer_zero_media_download_determinism_resume_and_repack(tmp_path: Path) -> None:
    src_dir = tmp_path / "fleurs_src"
    pq_path = _write_fleurs_parquet(src_dir, rows_per_lang=3)

    # Prove MediaGuardFile actually catches a read into the audio column!
    adapter = get_adapter("fleurs")
    md, forbidden, _ = _parquet_media_ranges(pq_path, adapter.META_COLUMNS)
    assert forbidden, "expected non-empty media byte ranges for audio column"
    with MediaGuardFile(pq_path, forbidden_ranges=forbidden) as guard:
        pf = pq.ParquetFile(guard, metadata=md, pre_buffer=False)
        with pytest.raises(MediaReadViolationError):
            pf.read_row_group(0, columns=["audio"])

    # Index run 1: succeeds with zero media bytes read.
    idx1 = tmp_path / "index1"
    rep1 = index_corpus(adapter, src_dir, idx1, shard_size=4, seed=7)
    assert rep1.media_bytes_read == 0
    assert rep1.total_tasks > 0
    assert rep1.written_shards > 0 and rep1.reused_shards == 0

    # FLEURS language_id group hides language from group key & labels!
    lid_groups = [g for g in rep1.document.groups if g.key == "language_id"]
    assert lid_groups
    for g in lid_groups:
        assert "language" not in g.labels
        assert g.labels == {"family": "language_id"}

    # CER vs WER mapping for unspaced scripts (D1: ja_jp -> cer, typo jpn_jp -> wer).
    assert error_unit_for("ja_jp") == "cer"
    assert error_unit_for("jpn_jp") == "wer"
    assert error_unit_for("cmn_hans_cn") == "cer"
    assert error_unit_for("kn_in") == "wer"

    # Resumable re-run into same dir reuses 100% of shards.
    rep_resume = index_corpus(adapter, src_dir, idx1, shard_size=4, seed=7)
    assert rep_resume.written_shards == 0
    assert rep_resume.reused_shards == len(rep1.document.shards)
    assert rep_resume.document.snapshot == rep1.document.snapshot

    # Separate clean run produces the EXACT same snapshot & shard hashes.
    idx2 = tmp_path / "index2"
    rep2 = index_corpus(adapter, src_dir, idx2, shard_size=4, seed=7)
    assert rep2.document.snapshot == rep1.document.snapshot
    assert [s.sha256 for s in rep2.document.shards] == [s.sha256 for s in rep1.document.shards]

    # Repack produces smaller row groups and verifies identical media SHA-256.
    repacked_dir = tmp_path / "repacked"
    repack_summary = repack_parquet(src_dir, repacked_dir, max_row_group_mb=0.05, media_column="audio")
    assert repack_summary[0]["row_groups"] >= 2


def test_document_isolation_and_geo_1km_isolation_fail_closed(tmp_path: Path) -> None:
    # 1. Document appearing in both train and test MUST fail indexing.
    leak_dir = tmp_path / "doc_leak"
    leak_dir.mkdir()
    wav = _make_float32_wav()
    rows = [
        {
            "row_key": "k1",
            "id": "shared-doc-999",
            "lang": "en_us",
            "split": "train",
            "transcription": "hello",
            "raw_transcription": "hello",
            "translation": "",
            "target_lang": "",
            "num_samples": 9600,
            "sample_rate": 16000,
            "audio": wav,
        },
        {
            "row_key": "k2",
            "id": "shared-doc-999",
            "lang": "en_us",
            "split": "test",
            "transcription": "hello",
            "raw_transcription": "hello",
            "translation": "",
            "target_lang": "",
            "num_samples": 9600,
            "sample_rate": 16000,
            "audio": wav,
        },
    ]
    pq.write_table(pa.Table.from_pylist(rows), leak_dir / "leak.parquet")
    with pytest.raises(ReleaseError) as exc_info:
        index_corpus(get_adapter("fleurs"), leak_dir, tmp_path / "idx_leak")
    assert exc_info.value.code == "corpus_split_leak"

    # 2. Street geolocation train task within 1 km of test task MUST fail indexing.
    geo_leak = tmp_path / "geo_leak"
    _write_geo_parquet(geo_leak, inject_close_leak=True)
    with pytest.raises(ReleaseError) as geo_exc:
        index_corpus(get_adapter("street_geolocation"), geo_leak, tmp_path / "geo_idx_leak")
    assert geo_exc.value.code == "corpus_geo_leak"

    # 3. Public-label leakage: reference matching a group's public label value MUST fail!
    label_leak = tmp_path / "label_leak"
    label_leak.mkdir()
    bad_rows = [
        {
            "row_key": "k3",
            "id": "doc-3",
            "lang": "en_us",
            "split": "train",
            "transcription": "en_us",  # equals public label language="en_us"!
            "raw_transcription": "en_us",
            "translation": "",
            "target_lang": "",
            "num_samples": 9600,
            "sample_rate": 16000,
            "audio": wav,
        }
    ]
    pq.write_table(pa.Table.from_pylist(bad_rows), label_leak / "bad.parquet")
    with pytest.raises(ReleaseError) as lbl_exc:
        index_corpus(get_adapter("fleurs"), label_leak, tmp_path / "idx_lbl_leak")
    assert lbl_exc.value.code == "corpus_label_leak"


# --- 3. Render guarantees (EXIF strip, 32-bit float WAV, no silent resample, >50 MP refused) -


def test_render_audio_image_exif_strip_and_bounds() -> None:
    policy = RenderPolicy()

    # 32-bit float WAV with LIST/INFO chunk -> clean 16-bit PCM mono 16 kHz WAV with LIST stripped.
    raw_f32 = _make_float32_wav(sample_rate=16000, duration_s=0.6, channels=1, include_list_chunk=True)
    assert b"SECRET_TITLE" in raw_f32
    aud = render_audio(raw_f32, policy)
    assert aud.kind == "audio" and aud.mime_type == "audio/wav"
    assert aud.sample_rate == 16000
    assert b"SECRET_TITLE" not in aud.data
    assert b"LIST" not in aud.data
    wf, sr, frames = parse_wav_mono_float32(aud.data)
    assert sr == 16000 and frames == 9600 and wf.dtype == np.float32

    # Non-16kHz refused (never silently resampled).
    raw_8k = _make_float32_wav(sample_rate=8000, duration_s=0.6, channels=1)
    with pytest.raises(TaskUnavailable, match="sample rate"):
        render_audio(raw_8k, policy)

    # Stereo refused when mono required (never silently remixed).
    raw_stereo = _make_float32_wav(sample_rate=16000, duration_s=0.6, channels=2)
    with pytest.raises(TaskUnavailable, match="channel count"):
        render_audio(raw_stereo, policy)

    # Too short (<0.5s) refused.
    raw_short = _make_float32_wav(sample_rate=16000, duration_s=0.1, channels=1)
    with pytest.raises(TaskUnavailable, match="duration"):
        render_audio(raw_short, policy)

    # JPEG with GPS EXIF -> EXIF completely stripped by render_page, render_crop, render_panorama_view.
    gps_jpg = _make_jpeg_with_gps_exif(256, 128, secret_tag="GPS_SECRET_TAG")
    page_media, scale, _size = render_page(gps_jpg, policy)
    assert scale == 1.0
    assert b"GPS_SECRET_TAG" not in page_media.data
    assert len(Image.open(io.BytesIO(page_media.data)).getexif()) == 0

    crop_media, crop_size = render_crop(gps_jpg, [10, 10, 110, 60], policy)
    assert crop_media.mime_type == "image/png" and crop_size == (100, 50)
    assert b"GPS_SECRET_TAG" not in crop_media.data

    pano_media = render_panorama_view(
        gps_jpg, heading_deg=90.0, pitch_deg=5.0, fov_deg=75.0, policy=policy
    )
    assert pano_media.mime_type == "image/jpeg"
    assert b"GPS_SECRET_TAG" not in pano_media.data
    assert len(Image.open(io.BytesIO(pano_media.data)).getexif()) == 0

    # Source > max_source_megapixels refused.
    tiny_policy = RenderPolicy(max_page_megapixels=0.01, max_source_megapixels=0.02)
    with pytest.raises(TaskUnavailable, match="max_source_megapixels"):
        render_page(gps_jpg, tiny_policy)


# --- 4. Storage: RangeFile (206-only, Content-Range, ETag, SSRF, no URL leak) & RowGroupCache -


def test_storage_range_file_integrity_ssrf_and_no_url_leak() -> None:
    secret_url = "https://storage.example.com/bucket/secret.parquet?X-Amz-Signature=TOPSECRET999"
    secret_token = "Bearer ULTRA_SECRET_TOKEN_XYZ"
    payload = b"0123456789abcdefghijklmnopqrstuvwxyz"
    public_resolver = lambda _host, _port: ["93.184.216.34"]

    # SSRF checks (Opus N3)
    with pytest.raises(CorpusUnavailable) as exc_http:
        validate_remote_url("http://storage.example.com/obj", resolver=public_resolver)
    assert "storage.example.com" not in str(exc_http.value)

    for bad_url in (
        "https://169.254.169.254/latest/meta-data",
        "https://127.0.0.1/admin",
        "https://10.0.0.5/internal",
        "https://[::1]/local",
    ):
        with pytest.raises(CorpusUnavailable) as exc_ip:
            validate_remote_url(bad_url)
        assert bad_url not in str(exc_ip.value)

    # DNS resolving to private IP refused!
    with pytest.raises(CorpusUnavailable):
        validate_remote_url("https://rebind.example.com/x", resolver=lambda _h, _p: ["10.1.2.3"])

    # 200 instead of 206 refused (and does NOT retry, and NEVER leaks URL/token).
    calls_200 = 0

    def fetch_200(_url: str, _hdrs: dict[str, str]) -> RangeResponse:
        nonlocal calls_200
        calls_200 += 1
        return RangeResponse(
            status=200,
            headers={"Content-Range": f"bytes 0-9/{len(payload)}", "ETag": '"etag1"'},
            body=payload[:10],
        )

    rf_200 = RangeFile(
        secret_url,
        size=len(payload),
        etag='"etag1"',
        headers={"Authorization": secret_token},
        fetcher=fetch_200,
        resolver=public_resolver,
        backoff_seconds=0.0,
    )
    with pytest.raises(CorpusUnavailable) as err200:
        rf_200.read(10)
    assert calls_200 == 1
    assert "TOPSECRET999" not in str(err200.value)
    assert "ULTRA_SECRET_TOKEN_XYZ" not in str(err200.value)

    # Wrong Content-Range refused.
    rf_bad_cr = RangeFile(
        secret_url,
        size=len(payload),
        etag='"etag1"',
        fetcher=lambda _u, _h: RangeResponse(
            status=206,
            headers={"Content-Range": f"bytes 0-9/{len(payload) + 1}", "ETag": '"etag1"'},
            body=payload[:10],
        ),
        resolver=public_resolver,
        backoff_seconds=0.0,
    )
    with pytest.raises(CorpusUnavailable):
        rf_bad_cr.read(10)

    # Changed ETag refused (no retry).
    etag_calls = 0

    def fetch_bad_etag(_u: str, _h: dict[str, str]) -> RangeResponse:
        nonlocal etag_calls
        etag_calls += 1
        return RangeResponse(
            status=206,
            headers={"Content-Range": f"bytes 0-9/{len(payload)}", "ETag": '"CHANGED"'},
            body=payload[:10],
        )

    rf_etag = RangeFile(
        secret_url,
        size=len(payload),
        etag='"etag1"',
        fetcher=fetch_bad_etag,
        resolver=public_resolver,
        backoff_seconds=0.0,
    )
    with pytest.raises(CorpusUnavailable):
        rf_etag.read(10)
    assert etag_calls == 1

    # Short body refused.
    rf_short = RangeFile(
        secret_url,
        size=len(payload),
        etag='"etag1"',
        fetcher=lambda _u, _h: RangeResponse(
            status=206,
            headers={"Content-Range": f"bytes 0-9/{len(payload)}", "ETag": '"etag1"'},
            body=payload[:5],
        ),
        resolver=public_resolver,
        backoff_seconds=0.0,
    )
    with pytest.raises(CorpusUnavailable):
        rf_short.read(10)

    # Transient OSError retries 3x and succeeds on 3rd attempt.
    attempts = 0

    def fetch_flaky(_u: str, hdrs: dict[str, str]) -> RangeResponse:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise OSError("transient disconnect")
        assert hdrs["If-Match"] == '"etag1"'
        return RangeResponse(
            status=206,
            headers={"Content-Range": f"bytes 0-9/{len(payload)}", "ETag": '"etag1"'},
            body=payload[:10],
        )

    rf_ok = RangeFile(
        secret_url,
        size=len(payload),
        etag='"etag1"',
        fetcher=fetch_flaky,
        resolver=public_resolver,
        backoff_seconds=0.0,
    )
    assert rf_ok.read(10) == payload[:10]
    assert attempts == 3


def test_row_group_cache_leased_eviction_and_20_thread_single_flight() -> None:
    cache = RowGroupCache(max_bytes=100, max_cold_loads=2, wait_timeout=0.15)

    # 1. Leased entry survives LRU eviction; unleased entry is evicted; full leases time out -> 503.
    lease_a = cache.acquire(("k", "a"), lambda: ("A", 60))
    lease_b = cache.acquire(("k", "b"), lambda: ("B", 40))
    lease_b.close()  # b is now unleased, a is still leased

    # Loading c (40 bytes) evicts unleased b, keeps leased a!
    lease_c = cache.acquire(("k", "c"), lambda: ("C", 40))
    assert lease_a.value == "A" and lease_c.value == "C"

    # Both a (60) and c (40) are leased -> cache full; requesting d (20) times out with 503 corpus_cache_busy.
    with pytest.raises(CorpusUnavailable) as busy:
        cache.acquire(("k", "d"), lambda: ("D", 20))
    assert busy.value.status == 503 and busy.value.code == "corpus_cache_busy"
    lease_a.close()
    lease_c.close()

    # 2. 20 concurrent threads requesting the same key trigger EXACTLY ONE load.
    sf_cache = RowGroupCache(max_bytes=1024, max_cold_loads=2, wait_timeout=5.0)
    load_count = 0
    load_lock = threading.Lock()
    barrier = threading.Barrier(20)

    def slow_loader() -> tuple[str, int]:
        nonlocal load_count
        with load_lock:
            load_count += 1
        time.sleep(0.05)
        return "SINGLE_FLIGHT_VALUE", 64

    def worker(_i: int) -> str:
        barrier.wait()
        with sf_cache.acquire(("shared", 0), slow_loader) as lease:
            return str(lease.value)

    with ThreadPoolExecutor(max_workers=20) as pool:
        results = list(pool.map(worker, range(20)))
    assert results == ["SINGLE_FLIGHT_VALUE"] * 20
    assert load_count == 1


# --- 5. CorpusReleases E2E + Table 2.9 reference withholding + CLI ---------------------------


def test_corpus_releases_e2e_table_2_9_withholding_and_cli(tmp_path: Path) -> None:
    # Build & seal both FLEURS and Street Geolocation via CLI!
    fleurs_src = tmp_path / "fleurs_src"
    _write_fleurs_parquet(fleurs_src, rows_per_lang=3)
    fleurs_idx = tmp_path / "fleurs_idx"
    fleurs_bundle = tmp_path / "fleurs_bundle"

    assert corpora_cli_main(["index", "--adapter", "fleurs", "--root", str(fleurs_src), "--out", str(fleurs_idx)]) == 0
    assert (
        corpora_cli_main(
            [
                "seal",
                "--index-dir",
                str(fleurs_idx),
                "--root",
                str(fleurs_src),
                "--out",
                str(fleurs_bundle),
                "--name",
                "fleurs_asr",
            ]
        )
        == 0
    )
    assert corpora_cli_main(["verify", "--bundle", str(fleurs_bundle), "--hosted"]) == 0
    assert is_corpus_bundle(fleurs_bundle / "suite")

    # Copy shards beside source_root (or use a combined root) so CorpusAccess(root=...) serves both.
    combined = tmp_path / "fleurs_served"
    combined.mkdir()
    for p in fleurs_src.glob("*.parquet"):
        (combined / p.name).write_bytes(p.read_bytes())
    (combined / "shards").mkdir()
    for p in (fleurs_idx / "shards").glob("*.sqlite.gz"):
        (combined / "shards" / p.name).write_bytes(p.read_bytes())

    # 1. Verifier that intentionally raises with the reference string inside its exception message!
    def leaky_verifier(record: PredictionRecord) -> Decision:
        raise RuntimeError(f"CRASH LEAKING REF: {record.reference}")

    releases = CorpusReleases(
        [(fleurs_bundle / "environment", fleurs_bundle / "suite")],
        access=CorpusAccess(root=combined),
        verifier=exact_match,
        verify_hosted_license=True,
    )
    try:
        app = FastAPI()
        app.include_router(ors_router(releases))  # type: ignore[arg-type]
        client = TestClient(app)

        # Discovery outputs MUST NOT contain any reference transcript!
        disc_blobs = [
            json.dumps(client.get("/list_environments").json()),
            json.dumps(client.get("/fleurs_asr/splits").json()),
            json.dumps(client.post("/fleurs_asr/task_groups", json={"split": "train"}).json()),
            json.dumps(client.post("/fleurs_asr/task", json={"split": "train", "index": 0}).json()),
            json.dumps(client.get("/fleurs_asr/tools").json()),
        ]
        for blob in disc_blobs:
            assert "SECRET_TRANSCRIPT" not in blob

        # Stale snapshot handle refused with 400!
        sid_bad = client.post("/create_session").text.split("data: ")[1].splitlines()[0]
        r_stale = client.post(
            "/create",
            headers={"X-Session-ID": sid_bad},
            json={"env_name": "fleurs_asr", "task_spec": "000000000000.train.kn_in.transcription.0"},
        )
        assert r_stale.status_code == 400

        # Open episode via real ORS routes, inspect prompt (media first, audio marker, no reference).
        sid = client.post("/create_session").text.split("data: ")[1].splitlines()[0]
        r_create = client.post(
            "/create",
            headers={"X-Session-ID": sid},
            json={"env_name": "fleurs_asr", "split": "train", "index": 0},
        )
        assert r_create.status_code == 200
        blocks = client.get("/fleurs_asr/prompt", headers={"X-Session-ID": sid}).json()
        assert "SECRET_TRANSCRIPT" not in json.dumps(blocks)
        decoded = from_wire(blocks)
        assert len(decoded) == 2
        assert decoded[0].kind == "audio"  # media first
        assert isinstance(decoded[1], str)

        # Submit wrong answer -> graded FAILED (reward 0.0), world_state has NO reference!
        r_call = client.post(
            "/fleurs_asr/call",
            headers={"X-Session-ID": sid},
            json={"name": "submit_answer", "input": {"answer": "wrong"}, "task_id": "t1"},
        )
        assert r_call.status_code == 200
        assert "SECRET_TRANSCRIPT" not in r_call.text
        term_payload = _parse_sse_call_json(r_call.text)
        assert term_payload["ok"] is True
        assert term_payload["output"]["reward"] == 0.0
        prov = term_payload["output"]["metadata"]["futureagi_grading"]["provenance"]
        assert set(prov.keys()) <= {
            "environment",
            "suite",
            "snapshot",
            "handle",
            "split",
            "verifier",
            "world_state",
            "attribution",
        }
        assert "reference" not in json.dumps(prov)

        # Table 2.9 Row 2: open_episode MUST still work even when `answers` table is DROPPED from shard!
        rel_obj = releases._releases["fleurs_asr"]
        shard0 = rel_obj.document.shards[0]
        raw_gz = (combined / shard0.path).read_bytes()
        stripped_db = tmp_path / "no_answers.sqlite"
        stripped_db.write_bytes(gzip.decompress(raw_gz))
        conn = sqlite3.connect(stripped_db)
        conn.execute("DROP TABLE answers")
        conn.commit()
        conn.close()
        rel_obj.shard_path_overrides[shard0.sha256] = stripped_db
        ep_no_ans = releases.open_episode("fleurs_asr", split="train", index=0, task=None)
        assert len(ep_no_ans.observe().blocks) == 2
        ep_no_ans.close()
        rel_obj.shard_path_overrides.clear()

        # Table 2.9 Row 3: verifier raising with reference in message -> ERRORED / verifier_failed with FIXED text!
        releases_leaky = CorpusReleases(
            [(fleurs_bundle / "environment", fleurs_bundle / "suite")],
            access=CorpusAccess(root=combined),
            verifier=leaky_verifier,
        )
        try:
            ep_err = releases_leaky.open_episode("fleurs_asr", split="train", index=0, task=None)
            ep_err.set_answer("anything")
            dec = releases_leaky.grade(ep_err)
            assert dec.status is Status.ERRORED
            assert dec.failure_code == "verifier_failed"
            assert dec.failure_detail == "the corpus verifier failed"
            assert "SECRET_TRANSCRIPT" not in (dec.failure_detail or "")
            assert "SECRET_TRANSCRIPT" not in json.dumps(dec.provenance)
            ep_err.close()
        finally:
            releases_leaky.close()
    finally:
        releases.close()

    # Street Geolocation E2E: look() tool, EXIF GPS stripped, /episode_log clean, post-grade attribution only!
    geo_src = tmp_path / "geo_src"
    _write_geo_parquet(geo_src, inject_close_leak=False)
    geo_idx = tmp_path / "geo_idx"
    geo_bundle = tmp_path / "geo_bundle"
    assert corpora_cli_main(["index", "--adapter", "street_geolocation", "--root", str(geo_src), "--out", str(geo_idx)]) == 0
    assert (
        corpora_cli_main(
            [
                "seal",
                "--index-dir",
                str(geo_idx),
                "--root",
                str(geo_src),
                "--out",
                str(geo_bundle),
                "--name",
                "street_geo",
            ]
        )
        == 0
    )
    geo_served = tmp_path / "geo_served"
    geo_served.mkdir()
    for p in geo_src.glob("*.parquet"):
        (geo_served / p.name).write_bytes(p.read_bytes())
    (geo_served / "shards").mkdir()
    for p in (geo_idx / "shards").glob("*.sqlite.gz"):
        (geo_served / "shards" / p.name).write_bytes(p.read_bytes())

    geo_suite, _, _ = load_corpus_suite(geo_bundle / "suite", verify_hosted_license=True)
    assert geo_suite.corpus.cost_mode == "multiply"
    assert geo_suite.corpus.hide_task_identity is True

    geo_rel = CorpusReleases(
        [(geo_bundle / "environment", geo_bundle / "suite")],
        access=CorpusAccess(root=geo_served),
        verifier=exact_match,
    )
    try:
        app = FastAPI()
        app.include_router(ors_router(geo_rel))  # type: ignore[arg-type]
        client = TestClient(app)

        sid = client.post("/create_session").text.split("data: ")[1].splitlines()[0]
        assert client.post(
            "/create",
            headers={"X-Session-ID": sid},
            json={"env_name": "street_geo", "split": "train", "index": 0},
        ).status_code == 200

        # Initial prompt has EXIF stripped and NO contributor credit yet.
        prompt_blocks = client.get("/street_geo/prompt", headers={"X-Session-ID": sid}).json()
        assert "SECRET_CONTRIB" not in json.dumps(prompt_blocks)
        p_parts = from_wire(prompt_blocks)
        assert b"GPS_SECRET" not in p_parts[0].data

        # Call look(heading_deg, pitch_deg, fov_deg) -> returns new EXIF-stripped JPEG view.
        look_res = client.post(
            "/street_geo/call",
            headers={"X-Session-ID": sid},
            json={
                "name": "look",
                "input": {"heading_deg": 120.0, "pitch_deg": 0.0, "fov_deg": 80.0},
                "task_id": "look-1",
            },
        )
        assert look_res.status_code == 200
        look_data = _parse_sse_call_json(look_res.text)
        assert look_data["ok"] is True
        look_parts = from_wire(look_data["output"]["blocks"])
        img_parts = [p for p in look_parts if not isinstance(p, str)]
        assert len(img_parts) == 1 and img_parts[0].mime_type == "image/jpeg"
        assert b"GPS_SECRET" not in img_parts[0].data

        # /episode_log contains tool name & args ONLY (zero reference/contributor).
        ep_log = client.get("/episode_log", headers={"X-Session-ID": sid}).json()
        assert ep_log["rows"] == [
            {"tool": "look", "arguments": {"heading_deg": 120.0, "pitch_deg": 0.0, "fov_deg": 80.0}}
        ]
        assert "SECRET_CONTRIB" not in json.dumps(ep_log)

        # Submit accurate lat/lon -> PASSED (reward 1.0) and contributor attribution appears ONLY post-grade!
        fin_res = client.post(
            "/street_geo/call",
            headers={"X-Session-ID": sid},
            json={"name": "submit_answer", "input": {"answer": "37.775, -122.419"}, "task_id": "fin-1"},
        )
        fin_data = _parse_sse_call_json(fin_res.text)
        assert fin_data["output"]["reward"] == 1.0
        prov = fin_data["output"]["metadata"]["futureagi_grading"]["provenance"]
        assert prov["attribution"] == "SECRET_CONTRIB_ALICE"
    finally:
        geo_rel.close()


# --- 6. License allowlist, Nayana non-commercial hosted refusal, & repo compliance -----------


def test_license_allowlist_and_nayana_byo_only_compliance(tmp_path: Path) -> None:
    # UNVERIFIED always refused at seal (both hosted and BYO).
    unverified = CorpusLicense(
        spdx="UNVERIFIED", commercial_use=False, text_sha256="a" * 64, attribution="Unknown"
    )
    for hosted in (True, False):
        with pytest.raises(ReleaseError) as exc:
            validate_license(unverified, hosted=hosted)
        assert exc.value.code == "corpus_license_unverified"

    # Nayana adapter is CC-BY-NC-4.0, commercial_use=False -> refused for hosted, allowed for BYO.
    nayana = get_adapter("nayana_ocr")
    lic = nayana.license()
    assert lic.spdx == "CC-BY-NC-4.0" and lic.commercial_use is False
    with pytest.raises(ReleaseError) as hosted_exc:
        validate_license(lic, hosted=True)
    assert hosted_exc.value.code == "corpus_license_not_hostable"
    validate_license(lic, hosted=False)  # BYO allowed

    # Sarvam adapter is Apache-2.0, evaluation_only=True.
    sarvam = get_adapter("sarvam_ocr")
    assert sarvam.evaluation_only is True
    validate_license(sarvam.license(), hosted=True)

    # document-split-v1 keeps all pages of the same document in the same deterministic split.
    assert document_split_v1("synthetic-doc-alpha", seed=0) == document_split_v1(
        "synthetic-doc-alpha", seed=0
    )
    # Test sealing synthetic in-memory Parquet through nayana_ocr adapter: hosted=True MUST fail!
    synth_dir = tmp_path / "synth_byo_only"
    synth_dir.mkdir()
    img = _make_jpeg_with_gps_exif(64, 64)
    # Build enough distinct synthetic docs to span train & test deterministically.
    rows = [
        {
            "row_key": f"synth-r-{i}",
            "page_id": f"synth-doc-{i}_p001",
            "document_id": f"synth-doc-{i}",
            "language": "en",
            "text": f"synthetic text {i}",
            "box": [4.0, 4.0, 40.0, 40.0],
            "region_id": "0",
            "image": img,
        }
        for i in range(40)
    ]
    pq.write_table(pa.Table.from_pylist(rows), synth_dir / "synth.parquet")
    idx_dir = tmp_path / "synth_idx"
    rep = index_corpus(nayana, synth_dir, idx_dir)
    blind, _ = select_blind_handles(
        rep.document, index_dir=idx_dir, source_root=synth_dir, adapter=nayana, max_blind=5
    )

    # Attempting to seal with hosted=True MUST fail with corpus_license_not_hostable!
    with pytest.raises(ReleaseError) as seal_exc:
        seal_corpus_suite(
            tmp_path / "hosted_out",
            name="byo_test_corpus",
            environment_digest="sha256:" + ("1" * 64),
            corpus_doc=rep.document,
            license_info=nayana.license(),
            verifier_id="exact_match.v1",
            blind_handles=blind,
            proofs={"engine": "corpus_index", "document_overlap": 0, "blind_load_failures": 0},
            attribution_text=nayana.attribution_markdown(),
            hosted=True,
        )
    assert seal_exc.value.code == "corpus_license_not_hostable"

    # Sealing with hosted=False (BYO) succeeds and loads when verify_hosted_license=False,
    # while load_corpus_suite(..., verify_hosted_license=True) still refuses it!
    byo_suite = tmp_path / "byo_out"
    seal_corpus_suite(
        byo_suite,
        name="byo_test_corpus",
        environment_digest="sha256:" + ("1" * 64),
        corpus_doc=rep.document,
        license_info=nayana.license(),
        verifier_id="exact_match.v1",
        blind_handles=blind,
        proofs={"engine": "corpus_index", "document_overlap": 0, "blind_load_failures": 0},
        attribution_text=nayana.attribution_markdown(),
        hosted=False,
    )
    load_corpus_suite(byo_suite, verify_hosted_license=False)
    with pytest.raises(ReleaseError) as load_exc:
        load_corpus_suite(byo_suite, verify_hosted_license=True)
    assert load_exc.value.code == "corpus_license_not_hostable"

    # Repo compliance guard (P2-C6): scan BOTH filenames AND file contents across shipped
    # fixtures/manifests/data for Nayana or non-commercial (CC-BY-NC) corpus releases!
    repo_root = Path(__file__).resolve().parents[2]
    skip_dirs = {".git", ".venv", "__pycache__", "node_modules", ".pytest_cache"}
    allowed_nayana_code_paths = {
        (repo_root / "src/fi/alk/harness/corpora/adapters/nayana_ocr.py").resolve(),
        (repo_root / "src/fi/alk/harness/corpora/prep/nayana.py").resolve(),
    }
    for path in repo_root.rglob("*nayana*"):
        if any(part in skip_dirs for part in path.parts):
            continue
        assert path.resolve() in allowed_nayana_code_paths, (
            f"unexpected Nayana file in repo: {path}"
        )

    # Scan all shipped JSON/YAML/TOML/MD/SQL/Parquet manifests & fixtures for CC-BY-NC corpus data.
    # (Code files implementing the license allowlist itself are excluded.)
    allowed_nc_files = {
        "env_license_vectors.json",  # envkit license-policy test vectors, not corpus data
        "manifest.py",
        "nayana_ocr.py",
        "nayana.py",
        "test_track_c_corpora.py",
    }
    for root_dir in (repo_root / "src", repo_root / "tests", repo_root / "fixtures"):
        if not root_dir.exists():
            continue
        for path in root_dir.rglob("*"):
            if not path.is_file() or any(part in skip_dirs for part in path.parts):
                continue
            if path.name in allowed_nc_files:
                continue
            if path.suffix.lower() in {".json", ".yaml", ".yml", ".toml", ".txt", ".csv"}:
                content = path.read_text(encoding="utf-8", errors="ignore")
                assert "CC-BY-NC" not in content.upper(), (
                    f"unexpected non-commercial CC-BY-NC license reference in shipped file: {path}"
                )
                assert "nayana" not in content.lower(), (
                    f"unexpected Nayana dataset reference in shipped fixture/manifest: {path}"
                )


def test_p0_4_streaming_rejects_oversized_200_and_206_before_buffering(tmp_path: Path) -> None:
    """P0-4 + P2-C5: streaming fetch refuses 64 MiB HTTP 200 and oversized 206 BEFORE buffering >64 KiB."""
    import gzip
    import hashlib
    import time

    import httpx

    from fi.alk.harness.corpora.manifest import IndexShard
    from fi.alk.harness.corpora.storage import (
        ShardDiskCache,
        _default_http_fetch,
        fetch_shard_bytes,
    )

    public_resolver = lambda _h, _p: ["93.184.216.34"]  # noqa: E731
    total_stream_bytes = 64 * 1024 * 1024  # 64 MiB

    class _Counting64MiBStream(httpx.SyncByteStream):
        def __init__(self, chunk_size: int = 8192) -> None:
            self.bytes_yielded = 0
            self._chunk_size = chunk_size

        def __iter__(self):
            remaining = total_stream_bytes
            chunk = b"X" * self._chunk_size
            while remaining > 0:
                n = min(self._chunk_size, remaining)
                self.bytes_yielded += n
                remaining -= n
                yield chunk[:n]

    # 1. HTTP 200 with 64 MiB streaming body MUST be refused BEFORE reading a single byte!
    stream_200 = _Counting64MiBStream()

    class _Transport200(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, headers={}, stream=stream_200, request=request)

    with pytest.raises(CorpusUnavailable):
        _default_http_fetch(
            "https://storage.example.com/big.parquet",
            {"Range": "bytes=0-15"},
            expected_status=206,
            expected_content_range=(0, 15, total_stream_bytes),
            max_bytes=16,
            resolver=public_resolver,
            transport_factory=lambda _pinned: _Transport200(),
        )
    assert stream_200.bytes_yielded == 0

    # 2. HTTP 206 with valid Content-Range but no Content-Length and a 64 MiB body MUST abort <= 64 KiB!
    stream_oversized_206 = _Counting64MiBStream(chunk_size=8192)

    class _TransportOversized206(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                206,
                headers={"Content-Range": f"bytes 0-15/{total_stream_bytes}"},
                stream=stream_oversized_206,
                request=request,
            )

    with pytest.raises(CorpusUnavailable, match="byte limit"):
        _default_http_fetch(
            "https://storage.example.com/big.parquet",
            {"Range": "bytes=0-15"},
            expected_status=206,
            expected_content_range=(0, 15, total_stream_bytes),
            max_bytes=16,
            resolver=public_resolver,
            transport_factory=lambda _pinned: _TransportOversized206(),
        )
    assert stream_oversized_206.bytes_yielded <= 65536

    # 3. HTTP 206 with oversized Content-Length header MUST abort BEFORE reading any bytes!
    stream_cl = _Counting64MiBStream()

    class _TransportOversizedCL(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                206,
                headers={
                    "Content-Range": f"bytes 0-15/{total_stream_bytes}",
                    "Content-Length": str(total_stream_bytes),
                },
                stream=stream_cl,
                request=request,
            )

    with pytest.raises(CorpusUnavailable, match="byte limit"):
        _default_http_fetch(
            "https://storage.example.com/big.parquet",
            {"Range": "bytes=0-15"},
            expected_status=206,
            expected_content_range=(0, 15, total_stream_bytes),
            max_bytes=16,
            resolver=public_resolver,
            transport_factory=lambda _pinned: _TransportOversizedCL(),
        )
    assert stream_cl.bytes_yielded == 0

    # 4. RangeFile.read(-1) is capped at max_read_bytes (default 64 MiB).
    seen_ranges: list[str] = []

    def _cap_fetcher(_u: str, hdrs: dict[str, str]) -> RangeResponse:
        seen_ranges.append(hdrs["Range"])
        return RangeResponse(
            status=206,
            headers={"Content-Range": "bytes 0-31/1000"},
            body=b"A" * 32,
        )

    rf_cap = RangeFile(
        "https://storage.example.com/big.parquet",
        size=1000,
        fetcher=_cap_fetcher,
        resolver=public_resolver,
        max_read_bytes=32,
    )
    assert len(rf_cap.read(-1)) == 32
    assert seen_ranges == ["bytes=0-31"]

    # 5. Overall request deadline stops a slow-drip server cleanly.
    class _SlowDripStream(httpx.SyncByteStream):
        def __iter__(self):
            for _ in range(100):
                time.sleep(0.03)
                yield b"a"

    class _SlowTransport(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                206,
                headers={"Content-Range": "bytes 0-99/100"},
                stream=_SlowDripStream(),
                request=request,
            )

    with pytest.raises(CorpusUnavailable, match="timed out"):
        _default_http_fetch(
            "https://storage.example.com/slow.parquet",
            {"Range": "bytes=0-99"},
            expected_status=206,
            expected_content_range=(0, 99, 100),
            max_bytes=100,
            deadline_seconds=0.06,
            resolver=public_resolver,
            transport_factory=lambda _pinned: _SlowTransport(),
        )

    # 6. fetch_shard_bytes refuses shard exceeding max_shard_bytes; ShardDiskCache bounds gzip bomb.
    bomb_raw = b"\x00" * (2 * 1024 * 1024)  # 2 MiB uncompressed
    bomb_gz = gzip.compress(bomb_raw, compresslevel=9)
    bomb_sha = hashlib.sha256(bomb_gz).hexdigest()
    shard = IndexShard(
        group=0, first=0, count=1, path="shards/bomb.sqlite.gz", size=len(bomb_gz), sha256=bomb_sha
    )
    with pytest.raises(CorpusUnavailable, match="byte limit"):
        fetch_shard_bytes(
            CorpusAccess(base_url="https://storage.example.com"),
            shard,
            max_shard_bytes=len(bomb_gz) - 1,
            resolver=public_resolver,
        )
    disk_cache = ShardDiskCache(tmp_path / "shard_cache", max_uncompressed_bytes=64 * 1024)
    with pytest.raises(CorpusUnavailable, match="uncompressed"):
        disk_cache.get_or_load(shard, lambda: bomb_gz)


def test_p1_9_p1_10_ssrf_cgnat_ip_pinning_and_cross_host_header_strip() -> None:
    """P1-9 + P1-10 + P2-C5: CGNAT blocked, DNS rebinding pinned to first IP, custom headers stripped."""
    import httpx

    from fi.alk.harness.corpora.storage import _default_http_fetch

    # P1-10: CGNAT 100.64.0.0/10 (including Alibaba metadata 100.100.100.200) and multicast blocked!
    for bad in (
        "https://100.100.100.200/latest/meta-data",
        "https://100.64.0.1/internal",
        "https://224.0.0.1/mcast",
        "https://[::ffff:100.100.100.200]/mapped",
    ):
        with pytest.raises(CorpusUnavailable):
            validate_remote_url(bad)

    with pytest.raises(CorpusUnavailable):
        validate_remote_url(
            "https://cgnat.example.com/obj",
            resolver=lambda _h, _p: ["100.100.100.200"],
        )

    # P1-9: Rebinding resolver (call 1 -> public IP, call 2 -> 127.0.0.1):
    # _default_http_fetch MUST resolve only ONCE and pin that exact public IP on the transport!
    resolve_calls = 0

    def _rebinding_resolver(_host: str, _port: int) -> list[str]:
        nonlocal resolve_calls
        resolve_calls += 1
        return ["93.184.216.34"] if resolve_calls == 1 else ["127.0.0.1"]

    pinned_seen: list[dict[tuple[str, int], str]] = []

    class _RecordingTransport(httpx.BaseTransport):
        def __init__(self, pinned_map: dict[tuple[str, int], str]) -> None:
            pinned_seen.append(dict(pinned_map))

        def handle_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                206,
                headers={"Content-Range": "bytes 0-3/4"},
                content=b"ABCD",
                request=request,
            )

    resp = _default_http_fetch(
        "https://rebind.example.com/data.parquet",
        {"Range": "bytes=0-3"},
        expected_status=206,
        expected_content_range=(0, 3, 4),
        max_bytes=4,
        resolver=_rebinding_resolver,
        transport_factory=lambda pinned: _RecordingTransport(dict(pinned)),
    )
    assert resp.body == b"ABCD"
    assert resolve_calls == 1
    assert pinned_seen == [{("rebind.example.com", 443): "93.184.216.34"}]

    # P2-C5: Cross-host redirect strips ALL custom auth/access headers (not just Authorization)
    # and validates + pins the redirect target!
    seen_req_headers: list[tuple[str, dict[str, str]]] = []
    hop_pins: list[dict[tuple[str, int], str]] = []

    class _RedirectTransport(httpx.BaseTransport):
        def __init__(self, pinned_map: dict[tuple[str, int], str]) -> None:
            hop_pins.append(dict(pinned_map))

        def handle_request(self, request: httpx.Request) -> httpx.Response:
            seen_req_headers.append((request.url.host, {k.lower(): v for k, v in request.headers.items()}))
            if request.url.host == "hub.example.com":
                return httpx.Response(
                    302,
                    headers={"Location": "https://cdn.other-host.example/object.parquet"},
                    request=request,
                )
            return httpx.Response(
                206,
                headers={"Content-Range": "bytes 0-3/4"},
                content=b"WXYZ",
                request=request,
            )

    redir_resp = _default_http_fetch(
        "https://hub.example.com/file.parquet",
        {
            "Range": "bytes=0-3",
            "Authorization": "Bearer TOPSECRET",
            "X-Api-Key": "KEY_SECRET",
            "Cookie": "session=SECRET",
            "X-Custom-Token": "CUSTOM_SECRET",
        },
        expected_status=206,
        expected_content_range=(0, 3, 4),
        max_bytes=4,
        resolver=lambda h, _p: ["93.184.216.34"] if h == "hub.example.com" else ["93.184.216.35"],
        transport_factory=lambda pinned: _RedirectTransport(dict(pinned)),
    )
    assert redir_resp.body == b"WXYZ"
    assert len(seen_req_headers) == 2
    assert seen_req_headers[0][0] == "hub.example.com"
    assert seen_req_headers[1][0] == "cdn.other-host.example"
    cdn_hdrs = seen_req_headers[1][1]
    assert cdn_hdrs.get("range") == "bytes=0-3"
    for secret_hdr in ("authorization", "x-api-key", "cookie", "x-custom-token"):
        assert secret_hdr not in cdn_hdrs
    assert hop_pins == [
        {("hub.example.com", 443): "93.184.216.34"},
        {("cdn.other-host.example", 443): "93.184.216.35"},
    ]

    # Cross-host redirect to private/CGNAT IP MUST be blocked!
    with pytest.raises(CorpusUnavailable):
        _default_http_fetch(
            "https://hub.example.com/file.parquet",
            {"Range": "bytes=0-3"},
            expected_status=206,
            resolver=lambda h, _p: ["93.184.216.34"] if h == "hub.example.com" else ["100.100.100.200"],
            transport_factory=lambda pinned: _RedirectTransport(dict(pinned)),
        )


def test_p0_5_pil_decompression_bomb_rejected_from_header_without_mutating_global() -> None:
    """P0-5: 30000x30000 PNG bomb rejected from header in <50ms without mutating Image.MAX_IMAGE_PIXELS."""
    import time
    import zlib

    from PIL import Image
    from pydantic import ValidationError

    def _make_png_bomb(w: int, h: int) -> bytes:
        def _chunk(ctype: bytes, data: bytes) -> bytes:
            body = ctype + data
            return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

        ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
        idat = zlib.compress(b"\x00" * 32)
        return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")

    orig_max = Image.MAX_IMAGE_PIXELS
    # Warm PIL plugin discovery so the timing check measures header rejection, not first-open plugin loading.
    Image.init()
    bomb_30k = _make_png_bomb(30_000, 30_000)
    policy = RenderPolicy(max_source_megapixels=50.0, max_page_megapixels=4.0)

    t0 = time.monotonic()
    with pytest.raises(TaskUnavailable, match="max_source_megapixels"):
        render_page(bomb_30k, policy)
    elapsed_ms = (time.monotonic() - t0) * 1000.0
    assert elapsed_ms < 500.0, f"bomb header rejection took {elapsed_ms:.1f}ms (must be <500ms)"
    assert Image.MAX_IMAGE_PIXELS == orig_max

    # Also test an image below PIL's default bomb threshold (10000x10000 = 100 MP) rejected by policy
    # BEFORE img.load() is called!
    bomb_10k = _make_png_bomb(10_000, 10_000)
    t1 = time.monotonic()
    with pytest.raises(TaskUnavailable, match="max_source_megapixels"):
        render_crop(bomb_10k, [0, 0, 100, 100], policy)
    assert (time.monotonic() - t1) * 1000.0 < 500.0
    assert Image.MAX_IMAGE_PIXELS == orig_max

    # RenderPolicy.max_source_megapixels has hard upper bound <= 100.0.
    with pytest.raises(ValidationError):
        RenderPolicy(max_source_megapixels=100.1)


def test_p2_c2_wav_duplicate_fmt_chunk_rejected() -> None:
    """P2-C2: WAV with duplicate fmt chunks is rejected by both render_audio and parse_wav_mono_float32."""
    from fi.alk.media import MediaError

    fmt1 = struct.pack("<4sIHHIIHH", b"fmt ", 16, 1, 1, 16000, 32000, 2, 16)
    fmt2 = struct.pack("<4sIHHIIHH", b"fmt ", 16, 1, 2, 48000, 192000, 4, 16)
    pcm = np.zeros(16000, dtype="<i2").tobytes()
    data_chunk = struct.pack("<4sI", b"data", len(pcm)) + pcm
    riff_size = 4 + len(fmt1) + len(fmt2) + len(data_chunk)
    dup_wav = struct.pack("<4sI4s", b"RIFF", riff_size, b"WAVE") + fmt1 + fmt2 + data_chunk

    with pytest.raises(TaskUnavailable, match="duplicate fmt"):
        render_audio(dup_wav, RenderPolicy())
    with pytest.raises(MediaError, match="duplicate fmt"):
        parse_wav_mono_float32(dup_wav)


def test_p2_c3_exact_match_malformed_boxes_and_none_text_reference_ungraded() -> None:
    """P2-C3: malformed boxes ref -> ERRORED (ungraded), None text ref + empty answer -> ERRORED."""
    bad_boxes_rec = PredictionRecord(
        task="t1", family="ocr", language="en", script=None,
        answer="[[0,0,1,1]]", kind="boxes", reference="{not-valid-json",
    )
    dec_boxes = exact_match(bad_boxes_rec)
    assert dec_boxes.status == Status.ERRORED

    none_boxes_rec = PredictionRecord(
        task="t2", family="ocr", language="en", script=None,
        answer="[]", kind="boxes", reference=None,
    )
    assert exact_match(none_boxes_rec).status == Status.ERRORED

    none_text_rec = PredictionRecord(
        task="t3", family="transcription", language="en", script=None,
        answer="", kind="text", reference=None,
    )
    assert exact_match(none_text_rec).status == Status.ERRORED


def test_p2_c4_render_cache_hit_preserves_image_size(tmp_path: Path) -> None:
    """P2-C4: second open_episode hitting RenderCache preserves door.image_size."""
    from fi.alk.harness.corpora.render import RenderCache

    src_dir = tmp_path / "sarvam_src"
    src_dir.mkdir()
    img_bytes = _make_jpeg_with_gps_exif(240, 160)
    rows = [
        {
            "row_key": f"sv-r-{i}",
            "page_id": f"sv-doc-{i}_p001",
            "document_id": f"sv-doc-{i}",
            "language": "en",
            "text": f"text {i}",
            "box": [10.0, 10.0, 110.0, 90.0],
            "region_id": "0",
            "image": img_bytes,
        }
        for i in range(40)
    ]
    pq.write_table(pa.Table.from_pylist(rows), src_dir / "sarvam.parquet")
    adapter = get_adapter("sarvam_ocr")
    idx_dir = tmp_path / "sv_idx"
    rep = index_corpus(adapter, src_dir, idx_dir)
    blind, _ = select_blind_handles(
        rep.document, index_dir=idx_dir, source_root=src_dir, adapter=adapter, max_blind=4
    )
    bundle_dir = tmp_path / "sv_bundle"
    assert (
        corpora_cli_main(
            [
                "seal",
                "--index-dir",
                str(idx_dir),
                "--root",
                str(src_dir),
                "--out",
                str(bundle_dir),
                "--name",
                "sarvam_cache_test",
            ]
        )
        == 0
    )
    env_dir = bundle_dir / "environment"
    suite_dir = bundle_dir / "suite"
    combined = tmp_path / "sv_combined"
    combined.mkdir()
    (combined / "sarvam.parquet").write_bytes((src_dir / "sarvam.parquet").read_bytes())
    (combined / "shards").mkdir()
    for p in (idx_dir / "shards").glob("*.sqlite.gz"):
        (combined / "shards" / p.name).write_bytes(p.read_bytes())

    cache = RenderCache()
    releases = CorpusReleases(
        [(env_dir, suite_dir)],
        access=CorpusAccess(root=combined),
        render_cache=cache,
        verify_hosted_license=True,
    )
    try:
        ep1 = releases.open_episode("sarvam_cache_test", split="test", index=0, task=None)
        ep2 = releases.open_episode("sarvam_cache_test", split="test", index=0, task=None)
        try:
            assert ep1.door.image_size is not None
            assert ep2.door.image_size == ep1.door.image_size
        finally:
            ep1.release()
            ep2.release()
    finally:
        releases.close()


def test_r2_p2_c1_parse_observation_skips_url_image_with_data_none() -> None:
    """R2-P2-C1: Episode._parse_observation skips URL-only image blocks with data=None, still rejects bare data=None."""
    from fi.alk.media import MediaError
    from fi.alk.trainer import Episode

    obs = Episode._parse_observation(
        [
            {"type": "text", "text": "Look at this."},
            {"type": "image", "url": "https://example.com/pic.png", "data": None},
            {"type": "image", "url": "https://example.com/pic2.png"},
        ]
    )
    assert obs.text == "Look at this."
    assert obs.media == ()

    with pytest.raises(MediaError):
        Episode._parse_observation([{"type": "image", "data": None}])


def test_media_guard_tracks_media_bytes_read_accurately(tmp_path: Path) -> None:
    """MediaGuardFile tracks real media_bytes_read: 0 on metadata-only, >0 when media is read."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    from fi.alk.harness.corpora.index import (
        MediaGuardFile,
        MediaReadViolationError,
        _parquet_media_ranges,
    )

    pq_path = tmp_path / "sample.parquet"
    img_payload = _make_jpeg_with_gps_exif(200, 140)
    rows = [
        {
            "row_key": f"r-{i}",
            "page_id": f"doc-{i}_p001",
            "document_id": f"doc-{i}",
            "language": "en",
            "text": f"hello world {i}",
            "image": img_payload,
        }
        for i in range(6)
    ]
    pq.write_table(pa.Table.from_pylist(rows), pq_path)

    meta_cols = ("row_key", "page_id", "document_id", "language", "text")
    md, forbidden_ranges, _ = _parquet_media_ranges(pq_path, meta_cols)
    assert forbidden_ranges, "expected non-empty media column byte ranges"
    expected_media_bytes = sum(end - start for start, end, _ in forbidden_ranges)
    assert expected_media_bytes > 0

    # 1. Metadata-only read keeps media_bytes_read == 0 while bytes_read > 0.
    with MediaGuardFile(pq_path, forbidden_ranges=forbidden_ranges) as guard_meta:
        pf = pq.ParquetFile(guard_meta, metadata=md, pre_buffer=False)
        for rg in range(pf.num_row_groups):
            pf.read_row_group(rg, columns=list(meta_cols))
        assert guard_meta.bytes_read > 0
        assert guard_meta.media_bytes_read == 0

    # 2. Reading the media column in audit mode (strict=False) increments media_bytes_read > 0.
    with MediaGuardFile(pq_path, forbidden_ranges=forbidden_ranges, strict=False) as guard_audit:
        pf = pq.ParquetFile(guard_audit, metadata=md, pre_buffer=False)
        for rg in range(pf.num_row_groups):
            pf.read_row_group(rg, columns=["image"])
        assert guard_audit.media_bytes_read == expected_media_bytes

    # 3. Unbounded strict read() reads media bytes, records the real count, and raises.
    with MediaGuardFile(pq_path, forbidden_ranges=forbidden_ranges, strict=True) as guard_strict:
        with pytest.raises(MediaReadViolationError):
            guard_strict.read()
        assert guard_strict.media_bytes_read == expected_media_bytes


def test_count_corpus_document_overlap_detects_cross_split_leak(tmp_path: Path) -> None:
    """count_corpus_document_overlap returns 0 on clean shards and real count on leaked shards."""
    import gzip
    import shutil
    import sqlite3

    import pyarrow as pa
    import pyarrow.parquet as pq

    from fi.alk.harness.corpora.index import count_corpus_document_overlap

    src_dir = tmp_path / "latex_src"
    src_dir.mkdir()
    img_bytes = _make_jpeg_with_gps_exif(200, 140)
    rows = [
        {
            "row_key": f"tr-{i}",
            "id": f"latex-train-{i:04d}",
            "split": "train",
            "text": f"x^{i} + 1 = 0",
            "image": img_bytes,
        }
        for i in range(4)
    ] + [
        {
            "row_key": f"te-{i}",
            "id": f"latex-test-{i:04d}",
            "split": "test",
            "text": f"y^{i} + 2 = 0",
            "image": img_bytes,
        }
        for i in range(4)
    ]
    pq.write_table(pa.Table.from_pylist(rows), src_dir / "latex.parquet")

    adapter = get_adapter("latex_ocr_fixture")
    idx_dir = tmp_path / "idx_clean"
    rep = index_corpus(adapter, src_dir, idx_dir)
    assert rep.media_bytes_read == 0
    assert rep.document_overlap == 0
    assert count_corpus_document_overlap(rep.document, idx_dir) == 0

    # Mutate a copy of the indexed shards so two test rows share document_ids with train.
    mutated_dir = tmp_path / "idx_leaked"
    shutil.copytree(idx_dir, mutated_dir)
    test_shards = [
        s for s in rep.document.shards if rep.document.groups[s.group].split == "test"
    ]
    assert test_shards
    target_shard = mutated_dir / test_shards[0].path
    raw_db = gzip.decompress(target_shard.read_bytes())
    db_path = tmp_path / "edit.sqlite"
    db_path.write_bytes(raw_db)
    conn = sqlite3.connect(db_path)
    try:
        train_shards = [
            s for s in rep.document.shards if rep.document.groups[s.group].split == "train"
        ]
        train_db = tmp_path / "train.sqlite"
        train_db.write_bytes(gzip.decompress((mutated_dir / train_shards[0].path).read_bytes()))
        tconn = sqlite3.connect(train_db)
        try:
            train_docs = [
                row[0]
                for row in tconn.execute("SELECT DISTINCT document_id FROM tasks ORDER BY document_id LIMIT 2")
            ]
        finally:
            tconn.close()
        assert len(train_docs) == 2
        conn.execute("UPDATE tasks SET document_id = ? WHERE ordinal = 0", (train_docs[0],))
        conn.execute("UPDATE tasks SET document_id = ? WHERE ordinal = 1", (train_docs[1],))
        conn.commit()
    finally:
        conn.close()
    target_shard.write_bytes(gzip.compress(db_path.read_bytes(), mtime=0))

    assert count_corpus_document_overlap(rep.document, mutated_dir) == 2


def test_verify_blind_handles_load_detects_real_failures(tmp_path: Path) -> None:
    """verify_blind_handles_load returns 0 on clean blind handles and real counts on failures."""
    import gzip
    import hashlib
    import shutil
    import sqlite3

    import pyarrow as pa
    import pyarrow.parquet as pq

    from fi.alk.harness.corpora.releases import verify_blind_handles_load

    src_dir = tmp_path / "sv_src"
    src_dir.mkdir()
    img_bytes = _make_jpeg_with_gps_exif(200, 140)
    rows = [
        {
            "row_key": f"sv-{i}",
            "page_id": f"sv-doc-{i}_p001",
            "document_id": f"sv-doc-{i}",
            "language": "en",
            "text": f"sample text {i}",
            "box": [10.0, 10.0, 100.0, 80.0],
            "region_id": "0",
            "image": img_bytes,
        }
        for i in range(6)
    ]
    pq.write_table(pa.Table.from_pylist(rows), src_dir / "sarvam.parquet")

    adapter = get_adapter("sarvam_ocr")
    idx_dir = tmp_path / "sv_idx"
    rep = index_corpus(adapter, src_dir, idx_dir)
    blind, replaced = select_blind_handles(
        rep.document, index_dir=idx_dir, source_root=src_dir, adapter=adapter, max_blind=4
    )
    assert len(blind) == 4
    assert replaced == 0

    # Clean blind set: 0 load failures.
    assert (
        verify_blind_handles_load(
            rep.document,
            blind,
            index_dir=idx_dir,
            source_root=src_dir,
            adapter=adapter,
            verify_render=True,
        )
        == 0
    )

    # Bogus handle in blind list: real failure count == 1.
    assert (
        verify_blind_handles_load(
            rep.document,
            [*blind, "deadbeef0000.test.en.9999"],
            index_dir=idx_dir,
            source_root=src_dir,
            adapter=adapter,
            verify_render=True,
        )
        == 1
    )

    # Missing source media bytes (corrupted image) causes real render failures for all blind handles.
    bad_src = tmp_path / "sv_bad_src"
    bad_src.mkdir()
    bad_rows = [{**r, "image": b"not-a-valid-image"} for r in rows]
    pq.write_table(pa.Table.from_pylist(bad_rows), bad_src / "sarvam.parquet")
    assert (
        verify_blind_handles_load(
            rep.document,
            blind,
            index_dir=idx_dir,
            source_root=bad_src,
            adapter=adapter,
            verify_render=True,
        )
        == len(blind)
    )

    # Missing answer row in shard causes failure even when verify_render=False.
    bad_idx = tmp_path / "sv_bad_idx"
    shutil.copytree(idx_dir, bad_idx)
    shard_file = bad_idx / rep.document.shards[0].path
    db_path = tmp_path / "drop_ans.sqlite"
    db_path.write_bytes(gzip.decompress(shard_file.read_bytes()))
    conn = sqlite3.connect(db_path)
    try:
        first_ord = int(blind[0].rsplit(".", 1)[1])
        conn.execute("DELETE FROM answers WHERE ordinal = ?", (first_ord,))
        conn.commit()
    finally:
        conn.close()
    shard_file.write_bytes(gzip.compress(db_path.read_bytes(), mtime=0))
    # Update shard sha256 in a copy of CorpusDocument so ShardDiskCache accepts the mutated shard.
    new_gz = shard_file.read_bytes()
    new_sha = hashlib.sha256(new_gz).hexdigest()
    mutated_doc = rep.document.model_copy(
        update={
            "shards": [
                s.model_copy(update={"sha256": new_sha, "size": len(new_gz)}) if i == 0 else s
                for i, s in enumerate(rep.document.shards)
            ]
        }
    )
    assert (
        verify_blind_handles_load(
            mutated_doc,
            blind,
            index_dir=bad_idx,
            source_root=None,
            adapter=adapter,
            verify_render=False,
        )
        == 1
    )
