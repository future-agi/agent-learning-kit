"""Unit tests for SSRF-validated HTTP 206 Range streaming of large Parquet splits."""

from __future__ import annotations

import socket

import httpx
import pytest

from fi.alk.envkit.importers.contracts import (
    Ecosystem,
    ImportErrorCode,
    SourceKind,
    UpstreamImportError,
    UpstreamRef,
)
from fi.alk.envkit.importers.fetch import HttpFetcher, _HttpRangeFile, _RangeNotSupportedError

_SHA = "a" * 40


def _public_dns(host: str, port: int) -> list[tuple[object, ...]]:
    del host
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("104.18.32.7", port))]


def _make_ref() -> UpstreamRef:
    return UpstreamRef(
        ecosystem=Ecosystem.SKYRL_VERL,
        source_kind=SourceKind.HF_DATASET,
        repo="BytedTsinghua-SIA/DAPO-Math-17k",
        revision=_SHA,
        subpath="",
    )


def test_http_range_file_prefetches_tail_and_slices_without_full_download() -> None:
    payload = bytes(range(256)) * 2048  # 512 KiB synthetic file
    calls: list[tuple[int, int]] = []

    def fetch_range(start: int, end: int) -> bytes:
        calls.append((start, end))
        return payload[start : end + 1]

    rf = _HttpRangeFile(
        size=len(payload),
        fetch_range=fetch_range,
        tail_prefetch=65536,
        chunk_size=65536,
    )
    # Seek near EOF twice (simulating Parquet magic + footer read): should do ONLY 1 tail HTTP call.
    rf.seek(-8, 2)
    assert rf.read(8) == payload[-8:]
    rf.seek(-1024, 2)
    assert rf.read(1016) == payload[-1024:-8]
    assert len(calls) == 1
    assert calls[0] == (len(payload) - 65536, len(payload) - 1)

    # Read from start: populates 1 chunk buffer and serves subsequent reads from memory.
    rf.seek(0)
    assert rf.read(16) == payload[:16]
    assert rf.read(32) == payload[16:48]
    assert len(calls) == 2


def test_fetch_range_bytes_strips_token_on_cross_host_redirect_and_enforces_206() -> None:
    seen_auth: list[tuple[str, str | None]] = []
    body = b"0123456789abcdef"

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append((request.url.host, request.headers.get("authorization")))
        if request.url.host == "huggingface.co":
            return httpx.Response(
                302,
                headers={
                    "Location": "https://cdn-lfs.huggingface.co/objects/shard.parquet"
                },
            )
        assert request.headers.get("range") == "bytes=4-11"
        return httpx.Response(
            206,
            content=body[4:12],
            headers={"Content-Range": f"bytes 4-11/{len(body)}"},
        )

    fetcher = HttpFetcher(
        token="hf_secret_token_12345",
        transport=httpx.MockTransport(handler),
        dns_resolver=_public_dns,
    )
    url = f"https://huggingface.co/datasets/org/repo/resolve/{_SHA}/data/train.parquet"
    chunk = fetcher._fetch_range_bytes(
        url,
        source_kind=SourceKind.HF_DATASET,
        start=4,
        end=11,
        expected_total_size=len(body),
    )
    assert chunk == b"456789ab"
    assert seen_auth[0] == ("huggingface.co", "Bearer hf_secret_token_12345")
    assert seen_auth[1] == ("cdn-lfs.huggingface.co", None)


def test_fetch_range_bytes_rejects_200_and_size_mismatch_and_total_cap() -> None:
    def handler_200(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, content=b"full-file-ignored-range")

    fetcher = HttpFetcher(
        transport=httpx.MockTransport(handler_200),
        dns_resolver=_public_dns,
    )
    url = f"https://huggingface.co/datasets/org/repo/resolve/{_SHA}/data/train.parquet"
    with pytest.raises(_RangeNotSupportedError):
        fetcher._fetch_range_bytes(
            url,
            source_kind=SourceKind.HF_DATASET,
            start=0,
            end=7,
            expected_total_size=100,
        )

    def handler_wrong_total(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            206,
            content=b"01234567",
            headers={"Content-Range": "bytes 0-7/999"},
        )

    fetcher2 = HttpFetcher(
        transport=httpx.MockTransport(handler_wrong_total),
        dns_resolver=_public_dns,
    )
    with pytest.raises(UpstreamImportError) as exc_mismatch:
        fetcher2._fetch_range_bytes(
            url,
            source_kind=SourceKind.HF_DATASET,
            start=0,
            end=7,
            expected_total_size=100,
        )
    assert exc_mismatch.value.code is ImportErrorCode.INTEGRITY_MISMATCH

    fetcher3 = HttpFetcher(
        max_total_bytes=4,
        transport=httpx.MockTransport(handler_wrong_total),
        dns_resolver=_public_dns,
    )
    with pytest.raises(UpstreamImportError) as exc_cap:
        fetcher3._fetch_range_bytes(
            url,
            source_kind=SourceKind.HF_DATASET,
            start=0,
            end=7,
            expected_total_size=999,
        )
    assert exc_cap.value.code is ImportErrorCode.SIZE_LIMIT

    # HTTP 206 without Content-Range MUST be rejected as _RangeNotSupportedError.
    def handler_missing_cr(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(206, content=b"01234567")

    fetcher4 = HttpFetcher(
        transport=httpx.MockTransport(handler_missing_cr),
        dns_resolver=_public_dns,
    )
    with pytest.raises(_RangeNotSupportedError):
        fetcher4._fetch_range_bytes(
            url,
            source_kind=SourceKind.HF_DATASET,
            start=0,
            end=7,
            expected_total_size=100,
        )


def test_read_rows_refuses_mid_file_range_drop_without_duplicate_rows() -> None:
    """If Range fails AFTER yielding rows, read_rows must fail-closed instead of duplicating from row 0."""
    fetcher = HttpFetcher(dns_resolver=_public_dns)
    ref = _make_ref()
    fetcher.list_files = lambda _ref: (("data/train.parquet", 250 * 1024 * 1024),)  # type: ignore[method-assign]

    def partial_then_drop(*_args: object, **_kwargs: object):
        yield {"prompt": "q1"}
        yield {"prompt": "q2"}
        raise _RangeNotSupportedError("server stopped honoring Range")

    fetcher._stream_parquet_rows = partial_then_drop  # type: ignore[method-assign]

    collected: list[dict[str, object]] = []
    with pytest.raises(UpstreamImportError) as exc_info:
        for row in fetcher.read_rows(ref, "train", limit=10):
            collected.append(dict(row))
    assert exc_info.value.code is ImportErrorCode.FETCH_DENIED
    assert len(collected) == 2


def test_read_rows_keeps_sha256_read_bytes_for_64_to_200mb_full_parquet() -> None:
    """When limit=None and a 100 MiB shard fits inside max_total_bytes, use read_bytes (SHA-256 verified)."""
    fetcher = HttpFetcher(dns_resolver=_public_dns)
    ref = _make_ref()
    shard_size = 100 * 1024 * 1024
    fetcher.list_files = lambda _ref: (("data/train.parquet", shard_size),)  # type: ignore[method-assign]

    called: list[str] = []

    def fail_if_streamed(*_args: object, **_kwargs: object):
        called.append("stream")
        yield {"prompt": "unexpected"}

    def fake_read_bytes(*_args: object, **_kwargs: object) -> bytes:
        called.append("read_bytes")
        raise UpstreamImportError(
            ImportErrorCode.INTEGRITY_MISMATCH,
            "sha256 checked",
            "sentinel",
            exit_code=2,
        )

    fetcher._stream_parquet_rows = fail_if_streamed  # type: ignore[method-assign]
    fetcher.read_bytes = fake_read_bytes  # type: ignore[method-assign]

    with pytest.raises(UpstreamImportError) as exc_info:
        list(fetcher.read_rows(ref, "train", limit=None))
    assert exc_info.value.code is ImportErrorCode.INTEGRITY_MISMATCH
    assert called == ["read_bytes"]

