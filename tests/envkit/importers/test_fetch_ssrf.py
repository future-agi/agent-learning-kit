"""SSRF, redirect, size-cap, integrity, and path-safety tests for HttpFetcher."""

from __future__ import annotations

import hashlib
import json
import socket
import sys
import types
from typing import Any

import httpx
import pytest

from fi.alk.envkit.importers.contracts import (
    Ecosystem,
    ImportErrorCode,
    SourceKind,
    UpstreamImportError,
    UpstreamRef,
)
from fi.alk.envkit.importers.fetch import (
    HttpFetcher,
    probe_upstream,
    resolve_floating_ref,
    validate_fetch_url,
    validate_safe_relpath,
)

SHA_A = "a" * 40
SHA_B = "b" * 40


def _fake_dns(ip_map: dict[str, list[str]]) -> Any:
    def _resolver(hostname: str, port: int) -> list[Any]:
        ips = ip_map.get(hostname)
        if not ips:
            raise socket.gaierror(f"no mock DNS for {hostname}")
        out: list[Any] = []
        for ip in ips:
            family = socket.AF_INET6 if ":" in ip else socket.AF_INET
            sockaddr = (ip, port, 0, 0) if family == socket.AF_INET6 else (ip, port)
            out.append((family, socket.SOCK_STREAM, 6, "", sockaddr))
        return out

    return _resolver


PUBLIC_DNS = _fake_dns(
    {
        "huggingface.co": ["52.84.10.1"],
        "cas-bridge.xethub.hf.co": ["52.84.10.2"],
        "cdn-lfs.huggingface.co": ["52.84.10.3"],
        "cdn-lfs-us-1.huggingface.co": ["52.84.10.4"],
        "cdn-lfs-eu-1.huggingface.co": ["52.84.10.5"],
        "github.com": ["140.82.121.4"],
        "api.github.com": ["140.82.121.6"],
        "raw.githubusercontent.com": ["185.199.108.133"],
        "codeload.github.com": ["140.82.121.10"],
        "objects.githubusercontent.com": ["185.199.108.133"],
        "media.githubusercontent.com": ["185.199.108.133"],
        "mirror.futureagi.com": ["34.120.1.5"],
    }
)


def _sample_ref(
    source_kind: SourceKind = SourceKind.HF_DATASET,
    subpath: str = "",
) -> UpstreamRef:
    return UpstreamRef(
        ecosystem=Ecosystem.HARBOR,
        source_kind=source_kind,
        repo="FineEnvs/sample",
        revision=SHA_A,
        subpath=subpath,
    )


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://huggingface.co/datasets/org/repo/resolve/abc/README.md",
        "file:///etc/passwd",
        "ftp://huggingface.co/file",
        "gopher://huggingface.co/1",
        "https://user:pass@huggingface.co/datasets/org/repo",
        "https://token@api.github.com/repos/org/repo",
        "https://huggingface.co:8443/datasets/org/repo",
        "https://evil.example.com/datasets/org/repo",
        "https://evil-hf.co/file",
        "https://huggingface.co.evil.com/file",
        "https://169.254.169.254/latest/meta-data/",
        "https://127.0.0.1/admin",
    ],
)
def test_validate_fetch_url_rejects_bad_scheme_host_userinfo_port(bad_url: str) -> None:
    with pytest.raises(UpstreamImportError) as exc_info:
        validate_fetch_url(bad_url, dns_resolver=PUBLIC_DNS)
    assert exc_info.value.code is ImportErrorCode.FETCH_DENIED
    assert exc_info.value.exit_code == 2


@pytest.mark.parametrize(
    "forbidden_ip",
    [
        "169.254.169.254",
        "127.0.0.1",
        "127.255.255.254",
        "10.0.0.1",
        "172.16.0.1",
        "172.31.255.254",
        "192.168.1.1",
        "0.0.0.0",
        "224.0.0.1",
        "100.64.0.1",
        "::1",
        "fc00::1",
        "fd12:3456::1",
        "fe80::1",
        "::",
        "ff02::1",
        "::ffff:127.0.0.1",
        "::ffff:169.254.169.254",
        "::ffff:10.0.0.5",
    ],
)
def test_validate_fetch_url_blocks_private_and_special_dns_ips(forbidden_ip: str) -> None:
    bad_dns = _fake_dns({"huggingface.co": [forbidden_ip]})
    with pytest.raises(UpstreamImportError) as exc_info:
        validate_fetch_url(
            "https://huggingface.co/datasets/FineEnvs/sample/resolve/a/README.md",
            dns_resolver=bad_dns,
        )
    assert exc_info.value.code is ImportErrorCode.FETCH_DENIED


def test_validate_fetch_url_rejects_mixed_public_and_private_dns_records() -> None:
    mixed_dns = _fake_dns({"huggingface.co": ["52.84.10.1", "169.254.169.254"]})
    with pytest.raises(UpstreamImportError) as exc_info:
        validate_fetch_url(
            "https://huggingface.co/datasets/FineEnvs/sample",
            dns_resolver=mixed_dns,
        )
    assert exc_info.value.code is ImportErrorCode.FETCH_DENIED


def test_validate_fetch_url_allows_hf_subdomains_and_configured_mirror() -> None:
    url, host = validate_fetch_url(
        "https://cas-bridge.xethub.hf.co/blob/123",
        dns_resolver=PUBLIC_DNS,
    )
    assert host == "cas-bridge.xethub.hf.co"
    assert url.startswith("https://")

    mirror_url, mirror_host = validate_fetch_url(
        "https://mirror.futureagi.com/v2/blobs/sha256:abc",
        extra_allowed_hosts=("mirror.futureagi.com",),
        dns_resolver=PUBLIC_DNS,
    )
    assert mirror_host == "mirror.futureagi.com"
    assert "mirror.futureagi.com" in mirror_url


def test_redirect_to_metadata_ip_blocked() -> None:
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        return httpx.Response(
            302,
            headers={"Location": "http://169.254.169.254/latest/meta-data/iam/security-credentials/"},
        )

    fetcher = HttpFetcher(
        transport=httpx.MockTransport(handler),
        dns_resolver=PUBLIC_DNS,
    )
    with pytest.raises(UpstreamImportError) as exc_info:
        fetcher.read_bytes(_sample_ref(), "README.md")
    assert exc_info.value.code is ImportErrorCode.FETCH_DENIED
    assert len(seen_urls) == 1  # Never followed redirect to 169.254.169.254


def test_redirect_to_https_metadata_ip_blocked() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "https://169.254.169.254/latest/meta-data/"})

    fetcher = HttpFetcher(
        transport=httpx.MockTransport(handler),
        dns_resolver=PUBLIC_DNS,
    )
    with pytest.raises(UpstreamImportError) as exc_info:
        fetcher.read_bytes(_sample_ref(), "README.md")
    assert exc_info.value.code is ImportErrorCode.FETCH_DENIED


def test_redirect_to_dns_rebinding_private_ip_blocked() -> None:
    rebind_dns = _fake_dns(
        {
            "huggingface.co": ["52.84.10.1"],
            "cdn-lfs.huggingface.co": ["169.254.169.254"],
        }
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "huggingface.co":
            return httpx.Response(
                302,
                headers={"Location": "https://cdn-lfs.huggingface.co/objects/123"},
            )
        raise AssertionError("Must never issue request to forbidden redirect IP")

    fetcher = HttpFetcher(
        transport=httpx.MockTransport(handler),
        dns_resolver=rebind_dns,
    )
    with pytest.raises(UpstreamImportError) as exc_info:
        fetcher.read_bytes(_sample_ref(), "data.bin")
    assert exc_info.value.code is ImportErrorCode.FETCH_DENIED


def test_redirect_max_hops_enforced() -> None:
    hop = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal hop
        hop += 1
        return httpx.Response(
            302,
            headers={"Location": f"https://huggingface.co/datasets/FineEnvs/sample/resolve/{SHA_A}/hop{hop}"},
        )

    fetcher = HttpFetcher(
        max_redirects=5,
        transport=httpx.MockTransport(handler),
        dns_resolver=PUBLIC_DNS,
    )
    with pytest.raises(UpstreamImportError) as exc_info:
        fetcher.read_bytes(_sample_ref(), "README.md")
    assert exc_info.value.code is ImportErrorCode.FETCH_DENIED
    assert hop == 6  # initial + 5 hops, 6th redirect rejected


def test_cross_host_redirect_strips_authorization_header() -> None:
    captured_auth: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_auth.append((request.url.host, request.headers.get("authorization")))
        if request.url.host == "huggingface.co":
            return httpx.Response(
                302,
                headers={"Location": "https://cas-bridge.xethub.hf.co/presigned/blob"},
            )
        return httpx.Response(200, content=b"hello-world")

    fetcher = HttpFetcher(
        token="hf_supersecret_token_value_12345",
        transport=httpx.MockTransport(handler),
        dns_resolver=PUBLIC_DNS,
    )
    data = fetcher.read_bytes(_sample_ref(), "README.md")
    assert data == b"hello-world"
    assert captured_auth == [
        ("huggingface.co", "Bearer hf_supersecret_token_value_12345"),
        ("cas-bridge.xethub.hf.co", None),
    ]


def test_size_caps_file_total_and_file_count() -> None:
    # Per-file cap
    fetcher_file = HttpFetcher(
        max_file_bytes=16,
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=b"x" * 32)),
        dns_resolver=PUBLIC_DNS,
    )
    with pytest.raises(UpstreamImportError) as exc_file:
        fetcher_file.read_bytes(_sample_ref(), "big.bin")
    assert exc_file.value.code is ImportErrorCode.SIZE_LIMIT

    # Cumulative total cap across multiple files
    fetcher_total = HttpFetcher(
        max_file_bytes=16,
        max_total_bytes=20,
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=b"a" * 12)),
        dns_resolver=PUBLIC_DNS,
    )
    assert len(fetcher_total.read_bytes(_sample_ref(), "one.bin")) == 12
    with pytest.raises(UpstreamImportError) as exc_total:
        fetcher_total.read_bytes(_sample_ref(), "two.bin")
    assert exc_total.value.code is ImportErrorCode.SIZE_LIMIT

    # File count cap
    tree_items = [
        {"type": "file", "path": f"f{i}.txt", "size": 1}
        for i in range(5)
    ]
    fetcher_count = HttpFetcher(
        max_files=3,
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=tree_items)),
        dns_resolver=PUBLIC_DNS,
    )
    with pytest.raises(UpstreamImportError) as exc_count:
        fetcher_count.list_files(_sample_ref())
    assert exc_count.value.code is ImportErrorCode.SIZE_LIMIT


def test_integrity_sha256_explicit_and_lfs_oid() -> None:
    payload = b"verified-content"
    good_sha = hashlib.sha256(payload).hexdigest()
    bad_sha = "0" * 64

    def handler(request: httpx.Request) -> httpx.Response:
        if "/api/datasets/" in request.url.path:
            return httpx.Response(
                200,
                json=[
                    {
                        "type": "file",
                        "path": "data.bin",
                        "size": len(payload),
                        "lfs": {"oid": good_sha},
                    }
                ],
            )
        return httpx.Response(200, content=payload)

    fetcher = HttpFetcher(
        transport=httpx.MockTransport(handler),
        dns_resolver=PUBLIC_DNS,
    )
    ref = _sample_ref()
    assert fetcher.list_files(ref) == (("data.bin", len(payload)),)
    assert fetcher.read_bytes(ref, "data.bin") == payload
    assert fetcher.read_bytes(ref, "data.bin", expected_sha256=f"sha256:{good_sha}") == payload

    with pytest.raises(UpstreamImportError) as exc_info:
        fetcher.read_bytes(ref, "data.bin", expected_sha256=bad_sha)
    assert exc_info.value.code is ImportErrorCode.INTEGRITY_MISMATCH


@pytest.mark.parametrize(
    "unsafe_path",
    [
        "",
        "/etc/passwd",
        "../secret",
        "a/../b",
        "a/./b",
        "a//b",
        "a\\b",
        "C:foo/bar",
        "dir/C:foo",
        "bad\x00name",
        "bad\nname",
        "trailing/",
    ],
)
def test_validate_safe_relpath_rejects_unsafe(unsafe_path: str) -> None:
    with pytest.raises(UpstreamImportError) as exc_info:
        validate_safe_relpath(unsafe_path)
    assert exc_info.value.code is ImportErrorCode.PATH_UNSAFE


def test_resolve_floating_ref_and_probe_and_read_rows() -> None:
    jsonl_body = "\n".join(
        [
            json.dumps({"id": "t1", "prompt": "hi"}),
            json.dumps({"id": "t2", "prompt": "bye"}),
        ]
    ).encode("utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/datasets/FineEnvs/sample/revision/main":
            return httpx.Response(200, json={"sha": SHA_A})
        if path == f"/api/datasets/FineEnvs/sample/revision/{SHA_A}":
            return httpx.Response(
                200,
                json={
                    "sha": SHA_A,
                    "gated": False,
                    "private": False,
                    "tags": ["library:harbor", "license:apache-2.0"],
                    "cardData": {
                        "license": "apache-2.0",
                        "dataset_info": {
                            "features": [{"name": "id"}, {"name": "prompt"}],
                            "splits": [{"name": "train", "num_examples": 2}],
                        },
                    },
                },
            )
        if path.startswith(f"/api/datasets/FineEnvs/sample/tree/{SHA_A}"):
            return httpx.Response(
                200,
                json=[
                    {"type": "file", "path": "README.md", "size": 12},
                    {"type": "file", "path": "data/train.jsonl", "size": len(jsonl_body)},
                ],
            )
        if path.endswith("/README.md"):
            return httpx.Response(200, content=b"# Sample Env")
        if path.endswith("/data/train.jsonl"):
            return httpx.Response(200, content=jsonl_body)
        if path == "/repos/future-agi/sample/commits/HEAD":
            return httpx.Response(200, json={"sha": SHA_B})
        return httpx.Response(404)

    fetcher = HttpFetcher(
        transport=httpx.MockTransport(handler),
        dns_resolver=PUBLIC_DNS,
    )

    pinned_hf = resolve_floating_ref("hf://datasets/FineEnvs/sample@main#tasks/a", fetcher=fetcher)
    assert pinned_hf == f"hf://datasets/FineEnvs/sample@{SHA_A}#tasks/a"

    pinned_gh = resolve_floating_ref("gh://future-agi/sample", fetcher=fetcher)
    assert pinned_gh == f"gh://future-agi/sample@{SHA_B}"

    ref = _sample_ref()
    probe = probe_upstream(ref, fetcher=fetcher)
    assert probe.card_license == "apache-2.0"
    assert probe.columns == ("id", "prompt")
    assert dict(probe.split_counts) == {"train": 2}
    assert probe.file_paths == ("README.md", "data/train.jsonl")
    assert probe.readme_excerpt == "# Sample Env"

    rows = list(fetcher.read_rows(ref, "train", limit=1))
    assert rows == [{"id": "t1", "prompt": "hi"}]


def test_validate_fetch_url_allows_media_githubusercontent() -> None:
    url, host = validate_fetch_url(
        "https://media.githubusercontent.com/media/org/repo/main/data.bin",
        dns_resolver=PUBLIC_DNS,
    )
    assert host == "media.githubusercontent.com"
    assert url.startswith("https://media.githubusercontent.com/")


def test_provider_scoped_token_separation() -> None:
    seen_headers: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append((request.url.host, request.headers.get("authorization")))
        return httpx.Response(200, content=b"ok")

    hf_ref = _sample_ref(SourceKind.HF_DATASET)
    gh_ref = _sample_ref(SourceKind.GITHUB)

    # HF_TOKEN must ONLY be sent to HF hosts, NEVER to GitHub hosts.
    fetcher_hf_only = HttpFetcher(
        environ={"HF_TOKEN": "hf_only_secret_123456"},
        transport=httpx.MockTransport(handler),
        dns_resolver=PUBLIC_DNS,
    )
    fetcher_hf_only.read_bytes(hf_ref, "README.md")
    fetcher_hf_only.read_bytes(gh_ref, "README.md")
    assert seen_headers == [
        ("huggingface.co", "Bearer hf_only_secret_123456"),
        ("raw.githubusercontent.com", None),
    ]

    # GITHUB_TOKEN must ONLY be sent to GitHub hosts, NEVER to HF hosts.
    seen_headers.clear()
    fetcher_gh_only = HttpFetcher(
        environ={"GITHUB_TOKEN": "ghp_only_secret_123456"},
        transport=httpx.MockTransport(handler),
        dns_resolver=PUBLIC_DNS,
    )
    fetcher_gh_only.read_bytes(hf_ref, "README.md")
    fetcher_gh_only.read_bytes(gh_ref, "README.md")
    assert seen_headers == [
        ("huggingface.co", None),
        ("raw.githubusercontent.com", "Bearer ghp_only_secret_123456"),
    ]

    # Both tokens set: each host only receives its own provider token.
    seen_headers.clear()
    fetcher_both = HttpFetcher(
        environ={
            "HF_TOKEN": "hf_secret_11111111",
            "GITHUB_TOKEN": "ghp_secret_22222222",
        },
        transport=httpx.MockTransport(handler),
        dns_resolver=PUBLIC_DNS,
    )
    fetcher_both.read_bytes(hf_ref, "README.md")
    fetcher_both.read_bytes(gh_ref, "README.md")
    fetcher_both._get_bytes_with_headers(
        "https://media.githubusercontent.com/media/FineEnvs/sample/main/blob.bin",
        source_kind=SourceKind.GITHUB,
    )
    assert seen_headers == [
        ("huggingface.co", "Bearer hf_secret_11111111"),
        ("raw.githubusercontent.com", "Bearer ghp_secret_22222222"),
        ("media.githubusercontent.com", "Bearer ghp_secret_22222222"),
    ]

    # ALK_UPSTREAM_TOKEN is only sent to hosts matching the requested SourceKind.
    seen_headers.clear()
    fetcher_shared = HttpFetcher(
        environ={"ALK_UPSTREAM_TOKEN": "shared_upstream_tok_999"},
        transport=httpx.MockTransport(handler),
        dns_resolver=PUBLIC_DNS,
    )
    fetcher_shared._get_bytes_with_headers(
        "https://huggingface.co/datasets/FineEnvs/sample/resolve/a/README.md",
        source_kind=SourceKind.HF_DATASET,
    )
    fetcher_shared._get_bytes_with_headers(
        "https://api.github.com/repos/FineEnvs/sample",
        source_kind=SourceKind.HF_DATASET,
    )
    fetcher_shared._get_bytes_with_headers(
        "https://huggingface.co/datasets/FineEnvs/sample/resolve/a/README.md",
        source_kind=SourceKind.GITHUB,
    )
    fetcher_shared._get_bytes_with_headers(
        "https://huggingface.co/datasets/FineEnvs/sample/resolve/a/README.md",
        source_kind=None,
    )
    assert seen_headers == [
        ("huggingface.co", "Bearer shared_upstream_tok_999"),
        ("api.github.com", None),
        ("huggingface.co", None),
        ("huggingface.co", None),
    ]


def test_read_rows_split_not_found_and_strict_split_matching() -> None:
    files = [
        ("README.md", 10),
        ("data/train-00000-of-00001.parquet", 100),
        ("train_sft-00000.parquet", 100),
        ("data/train_sft-00001.parquet", 100),
        ("data/train-sft-00002.parquet", 100),
    ]
    fetcher = HttpFetcher(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(
                200,
                json=[{"type": "file", "path": "train_sft-00000.parquet", "size": 100}],
            )
        ),
        dns_resolver=PUBLIC_DNS,
    )
    assert fetcher._select_split_files(files, "train") == ["data/train-00000-of-00001.parquet"]
    assert fetcher._select_split_files(
        [("train_sft-00000.parquet", 100), ("data/train-sft-00001.parquet", 100)],
        "train",
    ) == []
    assert fetcher._select_split_files(
        [("train/part-0.jsonl", 50), ("train_sft-00000.parquet", 100)],
        "train",
    ) == ["train/part-0.jsonl"]

    with pytest.raises(UpstreamImportError) as exc_info:
        list(fetcher.read_rows(_sample_ref(), "train"))
    assert exc_info.value.code is ImportErrorCode.SPLIT_NOT_FOUND


def test_read_rows_streams_parquet_with_iter_batches_and_respects_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed_batch_sizes: list[int] = []
    batches_yielded = 0

    class _FakeBatch:
        def __init__(self, rows: list[dict[str, Any]]) -> None:
            self._rows = rows

        def to_pylist(self) -> list[dict[str, Any]]:
            return list(self._rows)

    class _FakeParquetFile:
        def __init__(self, buf: Any) -> None:
            self._buf = buf

        def iter_batches(self, *, batch_size: int = 65536) -> Any:
            nonlocal batches_yielded
            observed_batch_sizes.append(batch_size)
            for idx in range(5):
                batches_yielded += 1
                yield _FakeBatch([{"id": f"row-{idx}", "prompt": f"p-{idx}"}])

    fake_pq = types.ModuleType("pyarrow.parquet")
    fake_pq.ParquetFile = _FakeParquetFile  # type: ignore[attr-defined]

    def _forbid_read_table(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("read_table must not be called; use ParquetFile.iter_batches")

    fake_pq.read_table = _forbid_read_table  # type: ignore[attr-defined]
    fake_pa = types.ModuleType("pyarrow")
    fake_pa.parquet = fake_pq  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pyarrow", fake_pa)
    monkeypatch.setitem(sys.modules, "pyarrow.parquet", fake_pq)

    def handler(request: httpx.Request) -> httpx.Response:
        if "/tree/" in request.url.path:
            return httpx.Response(
                200,
                json=[{"type": "file", "path": "data/train-00000-of-00001.parquet", "size": 16}],
            )
        return httpx.Response(200, content=b"PAR1fakebytesPAR1")

    fetcher = HttpFetcher(
        transport=httpx.MockTransport(handler),
        dns_resolver=PUBLIC_DNS,
    )
    rows_limited = list(fetcher.read_rows(_sample_ref(), "train", limit=1))
    assert rows_limited == [{"id": "row-0", "prompt": "p-0"}]
    assert observed_batch_sizes == [1]
    assert batches_yielded == 1

    batches_yielded = 0
    rows_all = list(fetcher.read_rows(_sample_ref(), "train", limit=None))
    assert len(rows_all) == 5
    assert observed_batch_sizes == [1, 512]


@pytest.mark.parametrize(
    ("filename", "payload"),
    [
        ("data/train.jsonl", b"{not valid json}\n"),
        ("data/train.jsonl", b"\xff\xfe\xfd"),
        ("data/train.json", b"{broken"),
        ("data/train.json", b"\x80\x81\x82"),
    ],
)
def test_read_rows_invalid_json_or_utf8_raises_format_unrecognized(
    filename: str,
    payload: bytes,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if "/tree/" in request.url.path:
            return httpx.Response(
                200,
                json=[{"type": "file", "path": filename, "size": len(payload)}],
            )
        return httpx.Response(200, content=payload)

    fetcher = HttpFetcher(
        transport=httpx.MockTransport(handler),
        dns_resolver=PUBLIC_DNS,
    )
    with pytest.raises(UpstreamImportError) as exc_info:
        list(fetcher.read_rows(_sample_ref(), "train"))
    assert exc_info.value.code is ImportErrorCode.FORMAT_UNRECOGNIZED


def test_probe_upstream_falls_back_to_first_row_when_dataset_info_missing() -> None:
    jsonl_body = (
        json.dumps({"prompt": "2+2?", "reward_model": {"ground_truth": "4"}, "data_source": "math"})
        + "\n"
    ).encode("utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == f"/api/datasets/FineEnvs/sample/revision/{SHA_A}":
            return httpx.Response(
                200,
                json={
                    "sha": SHA_A,
                    "gated": False,
                    "private": False,
                    "tags": ["license:mit"],
                    "cardData": {"license": "mit"},
                },
            )
        if path.startswith(f"/api/datasets/FineEnvs/sample/tree/{SHA_A}"):
            return httpx.Response(
                200,
                json=[
                    {"type": "file", "path": "README.md", "size": 8},
                    {"type": "file", "path": "data/test.jsonl", "size": len(jsonl_body)},
                ],
            )
        if path.endswith("/README.md"):
            return httpx.Response(200, content=b"# Sample")
        if path.endswith("/data/test.jsonl"):
            return httpx.Response(200, content=jsonl_body)
        return httpx.Response(404)

    fetcher = HttpFetcher(
        transport=httpx.MockTransport(handler),
        dns_resolver=PUBLIC_DNS,
    )
    probe = probe_upstream(_sample_ref(), fetcher=fetcher)
    assert probe.columns == ("prompt", "reward_model", "data_source")


def test_probe_upstream_falls_back_to_parquet_schema_for_nonstandard_shard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeSchema:
        names = ["responses_create_params", "verifier_id"]

    class _FakeParquetFile:
        schema_arrow = _FakeSchema()

        def __init__(self, _buf: Any) -> None:
            pass

        def iter_batches(self, *, batch_size: int = 65536) -> Any:
            return iter(())

    fake_pq = types.ModuleType("pyarrow.parquet")
    fake_pq.ParquetFile = _FakeParquetFile  # type: ignore[attr-defined]
    fake_pa = types.ModuleType("pyarrow")
    fake_pa.parquet = fake_pq  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pyarrow", fake_pa)
    monkeypatch.setitem(sys.modules, "pyarrow.parquet", fake_pq)

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == f"/api/datasets/FineEnvs/sample/revision/{SHA_A}":
            return httpx.Response(
                200,
                json={
                    "sha": SHA_A,
                    "tags": ["license:apache-2.0"],
                    "cardData": {"license": "apache-2.0"},
                },
            )
        if path.startswith(f"/api/datasets/FineEnvs/sample/tree/{SHA_A}"):
            return httpx.Response(
                200,
                json=[{"type": "file", "path": "tasks.parquet", "size": 16}],
            )
        if path.endswith("/tasks.parquet"):
            return httpx.Response(200, content=b"PAR1fakePAR1")
        return httpx.Response(404)

    fetcher = HttpFetcher(
        transport=httpx.MockTransport(handler),
        dns_resolver=PUBLIC_DNS,
    )
    probe = probe_upstream(_sample_ref(), fetcher=fetcher)
    assert probe.columns == ("responses_create_params", "verifier_id")
