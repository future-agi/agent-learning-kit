"""Unit tests for real-world importer fetcher resilience fixes.

Covers:
1. GitHub codeload.github.com tar.gz fallback on api.github.com 403 rate limits
   plus probe_upstream raw.githubusercontent.com LICENSE fallback.
2. Large HF repo list_top_level_files() and read_rows() SIZE_LIMIT fallback
   while keeping list_files() strictly enforcing MAX_FILES.
3. Single-file HF datasets with non-standard split filenames + incremental
   streaming of large JSON arrays (_stream_json_array_rows).
"""

from __future__ import annotations

import io
import json
import socket
import tarfile
from collections.abc import Iterator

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
    _PARQUET_RANGE_THRESHOLD_BYTES,
    HttpFetcher,
    probe_upstream,
)

SHA_A = "a" * 40


def _public_dns(hostname: str, port: int) -> list[tuple[object, ...]]:
    del hostname
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("140.82.121.10", port))]


def _make_gh_ref(subpath: str = "") -> UpstreamRef:
    return UpstreamRef(
        ecosystem=Ecosystem.HARBOR,
        source_kind=SourceKind.GITHUB,
        repo="harborframework/terminal-bench-2.0",
        revision=SHA_A,
        subpath=subpath,
    )


def _make_hf_ref(repo: str = "NovaSky-AI/Sky-T1_data_17k", subpath: str = "") -> UpstreamRef:
    return UpstreamRef(
        ecosystem=Ecosystem.SKYRL_VERL,
        source_kind=SourceKind.HF_DATASET,
        repo=repo,
        revision=SHA_A,
        subpath=subpath,
    )


def _make_github_codeload_tar_gz(
    entries: dict[str, bytes],
    *,
    prefix: str = f"terminal-bench-2.0-{SHA_A}",
    symlink_name: str | None = None,
    raw_traversal_name: str | None = None,
) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        root_dir = tarfile.TarInfo(name=f"{prefix}/")
        root_dir.type = tarfile.DIRTYPE
        tf.addfile(root_dir)
        for rel_path, content in entries.items():
            info = tarfile.TarInfo(name=f"{prefix}/{rel_path}")
            info.size = len(content)
            tf.addfile(info, io.BytesIO(content))
        if symlink_name is not None:
            sym = tarfile.TarInfo(name=f"{prefix}/{symlink_name}")
            sym.type = tarfile.SYMTYPE
            sym.linkname = "/etc/passwd"
            tf.addfile(sym)
        if raw_traversal_name is not None:
            bad = tarfile.TarInfo(name=raw_traversal_name)
            bad.size = 4
            tf.addfile(bad, io.BytesIO(b"evil"))
    return buf.getvalue()


# ---------------------------------------------------------------------------
# 1. GitHub codeload.github.com tar.gz fallback + probe_upstream fallback
# ---------------------------------------------------------------------------


def test_github_codeload_tar_fallback_lists_caches_and_serves_without_extra_http() -> None:
    apache_license = b"Apache License\nVersion 2.0, January 2004\n"
    tar_bytes = _make_github_codeload_tar_gz(
        {
            "LICENSE": apache_license,
            "NOTICE": b"Upstream notice text\n",
            "README.md": b"# Terminal Bench\n",
            "tasks/alpha/task.toml": b'version = "1.0"\n',
            "tasks/alpha/instruction.md": b"Solve alpha.\n",
            "tasks/beta/task.toml": b'version = "1.0"\n',
        }
    )
    seen_requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(str(request.url))
        if request.url.host == "api.github.com":
            return httpx.Response(403, json={"message": "API rate limit exceeded"})
        if request.url.host == "codeload.github.com":
            assert request.url.path == f"/harborframework/terminal-bench-2.0/tar.gz/{SHA_A}"
            return httpx.Response(200, content=tar_bytes)
        if request.url.host == "raw.githubusercontent.com":
            raise AssertionError(
                f"Expected cached file read without raw.githubusercontent.com request: {request.url}"
            )
        return httpx.Response(404)

    ref = _make_gh_ref(subpath="tasks/alpha")
    fetcher = HttpFetcher(
        environ={},
        transport=httpx.MockTransport(handler),
        dns_resolver=_public_dns,
    )
    files = fetcher.list_files(ref)
    assert files == (
        ("instruction.md", len(b"Solve alpha.\n")),
        ("task.toml", len(b'version = "1.0"\n')),
    )
    # Matched subpath files and root LICENSE/NOTICE are cached and served with zero extra HTTP calls.
    assert fetcher.read_bytes(ref, "task.toml") == b'version = "1.0"\n'
    assert fetcher.read_bytes(ref, "instruction.md") == b"Solve alpha.\n"
    assert fetcher.read_bytes(ref, "LICENSE") == apache_license
    assert fetcher.read_bytes(ref, "NOTICE") == b"Upstream notice text\n"
    assert len(seen_requests) == 2
    assert seen_requests[0].startswith("https://api.github.com/repos/")
    assert seen_requests[1].startswith("https://codeload.github.com/")


def test_github_codeload_tar_rejects_symlinks_traversal_and_private_repos() -> None:
    # 1. Symlink rejected as PATH_UNSAFE
    sym_tar = _make_github_codeload_tar_gz(
        {"tasks/a/task.toml": b'version = "1.0"\n'},
        symlink_name="tasks/a/evil_link",
    )

    def sym_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.github.com":
            return httpx.Response(403)
        return httpx.Response(200, content=sym_tar)

    fetcher_sym = HttpFetcher(
        environ={},
        transport=httpx.MockTransport(sym_handler),
        dns_resolver=_public_dns,
    )
    with pytest.raises(UpstreamImportError) as exc_sym:
        fetcher_sym.list_files(_make_gh_ref())
    assert exc_sym.value.code is ImportErrorCode.PATH_UNSAFE

    # 2. Traversal rejected as PATH_UNSAFE
    trav_tar = _make_github_codeload_tar_gz(
        {"tasks/a/task.toml": b'version = "1.0"\n'},
        raw_traversal_name="repo-sha/../../etc/passwd",
    )

    def trav_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.github.com":
            return httpx.Response(403)
        return httpx.Response(200, content=trav_tar)

    fetcher_trav = HttpFetcher(
        environ={},
        transport=httpx.MockTransport(trav_handler),
        dns_resolver=_public_dns,
    )
    with pytest.raises(UpstreamImportError) as exc_trav:
        fetcher_trav.list_files(_make_gh_ref())
    assert exc_trav.value.code is ImportErrorCode.PATH_UNSAFE

    # 3. Private repo where both api.github.com (403) and codeload (404) fail -> TOKEN_REQUIRED
    def private_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.github.com":
            return httpx.Response(403)
        return httpx.Response(404)

    fetcher_priv = HttpFetcher(
        environ={},
        transport=httpx.MockTransport(private_handler),
        dns_resolver=_public_dns,
    )
    with pytest.raises(UpstreamImportError) as exc_priv:
        fetcher_priv.list_files(_make_gh_ref())
    assert exc_priv.value.code is ImportErrorCode.TOKEN_REQUIRED


def test_probe_upstream_github_403_falls_back_to_raw_license_and_codeload() -> None:
    apache_license = b"Apache License\nVersion 2.0, January 2004\n"
    tar_bytes = _make_github_codeload_tar_gz(
        {
            "LICENSE": apache_license,
            "README.md": b"# Terminal Bench 2.0\n",
            "tasks/alpha/task.toml": b'version = "1.0"\n',
        }
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.github.com":
            return httpx.Response(403, json={"message": "rate limit exceeded"})
        if request.url.host == "raw.githubusercontent.com":
            if request.url.path.endswith("/LICENSE"):
                return httpx.Response(200, content=apache_license)
            return httpx.Response(404)
        if request.url.host == "codeload.github.com":
            return httpx.Response(200, content=tar_bytes)
        return httpx.Response(404)

    fetcher = HttpFetcher(
        environ={},
        transport=httpx.MockTransport(handler),
        dns_resolver=_public_dns,
    )
    probe = probe_upstream(_make_gh_ref(), fetcher=fetcher)
    assert probe.card_license == "Apache-2.0"
    assert "tasks/alpha/task.toml" in probe.file_paths
    assert probe.readme_excerpt == "# Terminal Bench 2.0\n"


def test_probe_upstream_github_403_leaves_card_license_none_when_no_license_file() -> None:
    tar_bytes = _make_github_codeload_tar_gz(
        {"tasks/alpha/task.toml": b'version = "1.0"\n'}
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.github.com":
            return httpx.Response(403)
        if request.url.host == "raw.githubusercontent.com":
            return httpx.Response(404)
        if request.url.host == "codeload.github.com":
            return httpx.Response(200, content=tar_bytes)
        return httpx.Response(404)

    fetcher = HttpFetcher(
        environ={},
        transport=httpx.MockTransport(handler),
        dns_resolver=_public_dns,
    )
    probe = probe_upstream(_make_gh_ref(), fetcher=fetcher)
    assert probe.card_license is None
    assert probe.file_paths == ("tasks/alpha/task.toml",)


# ---------------------------------------------------------------------------
# 2. Large HF repos: list_top_level_files() & read_rows() SIZE_LIMIT fallback
# ---------------------------------------------------------------------------


def test_hf_list_top_level_files_queries_non_recursive_and_read_rows_falls_back() -> None:
    seen_urls: list[str] = []
    jsonl_payload = (
        json.dumps({"id": "c1", "prompt": "fix bug"})
        + "\n"
        + json.dumps({"id": "c2", "prompt": "write test"})
        + "\n"
    ).encode("utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        if "/api/datasets/" in request.url.path and "recursive=true" in str(request.url):
            # Exceed max_files=3 on recursive tree query
            return httpx.Response(
                200,
                json=[{"type": "file", "path": f"envs/t{i}/a.txt", "size": 10} for i in range(6)],
            )
        if "/api/datasets/" in request.url.path:
            # Non-recursive top-level tree returns top-level split files + directory entries
            return httpx.Response(
                200,
                json=[
                    {"type": "directory", "path": "envs"},
                    {"type": "file", "path": "code.jsonl", "size": len(jsonl_payload)},
                    {"type": "file", "path": "music.parquet", "size": 500},
                ],
            )
        if request.url.path.endswith("/code.jsonl"):
            return httpx.Response(200, content=jsonl_payload)
        return httpx.Response(404)

    ref = _make_hf_ref(repo="XiaomiMiMo/MiMo-V2.6-RL-oss")
    fetcher = HttpFetcher(
        max_files=3,
        transport=httpx.MockTransport(handler),
        dns_resolver=_public_dns,
    )

    # list_files() strictly enforces max_files -> SIZE_LIMIT
    with pytest.raises(UpstreamImportError) as exc_info:
        fetcher.list_files(ref)
    assert exc_info.value.code is ImportErrorCode.SIZE_LIMIT

    # list_top_level_files() queries without ?recursive=true in 1 API call
    seen_urls.clear()
    top_level = fetcher.list_top_level_files(ref)
    assert top_level == (("code.jsonl", len(jsonl_payload)), ("music.parquet", 500))
    assert len(seen_urls) == 1
    assert "recursive=true" not in seen_urls[0]

    # read_rows() recovers from list_files SIZE_LIMIT using list_top_level_files()
    rows = list(fetcher.read_rows(ref, "code", limit=1))
    assert rows == [{"id": "c1", "prompt": "fix bug"}]


# ---------------------------------------------------------------------------
# 3. Single-file HF non-standard filenames + streaming large JSON arrays
# ---------------------------------------------------------------------------


def test_select_split_files_nonstandard_single_file_fallback_and_exclusions() -> None:
    fetcher = HttpFetcher(dns_resolver=_public_dns)

    # Non-standard data file selected for "train" when no standard splits exist;
    # metadata/config/metrics/rollouts/materialized_inputs files are excluded.
    files = [
        ("README.md", 100),
        ("Sky-T1_data_17k.json", 268_000_000),
        ("dataset_infos.json", 500),
        ("dataset_dict.json", 100),
        ("state.json", 100),
        ("config.json", 100),
        ("manifest.json", 100),
        ("package.json", 100),
        ("tsconfig.json", 100),
        ("images.lock.json", 100),
        ("upstream.lock.json", 100),
        ("parity_experiment.json", 100),
        ("eval_metrics.json", 100),
        ("run_rollouts.jsonl", 100),
        ("bench_materialized_inputs.json", 100),
    ]
    assert fetcher._select_split_files(files, "train") == ["Sky-T1_data_17k.json"]
    # Non-"train" split does NOT fall back to arbitrary filenames.
    assert fetcher._select_split_files(files, "test") == []

    # When an explicit "test" or "validation" file exists, "train" does NOT fall back.
    files_with_test = [
        ("Sky-T1_data_17k.json", 268_000_000),
        ("data/test.parquet", 1000),
    ]
    assert fetcher._select_split_files(files_with_test, "train") == []
    assert fetcher._select_split_files(files_with_test, "test") == ["data/test.parquet"]


def test_stream_json_array_rows_handles_large_content_length_utf8_chunks_and_early_stop() -> None:
    # Build a ~400 KiB JSON array with multi-byte UTF-8 math symbols and nested braces/quotes
    # spanning multiple 64 KiB response.iter_bytes() chunks (including a UTF-8 char across 65536).
    pad = "a" * 65_500
    records = [
        {"id": "r0", "prompt": f"{pad} ∑ x ≤ 0 with {{braces}} and \"quotes\"", "idx": 0},
        *[
            {
                "id": f"r{i}",
                "prompt": f"Solve ∑ x ≤ {i} with {{braces}} and \"quotes\" {'b' * 1500}",
                "idx": i,
            }
            for i in range(1, 200)
        ],
    ]
    raw_json = json.dumps(records, ensure_ascii=False, indent=2).encode("utf-8")
    assert len(raw_json) > 300 * 1024

    bytes_sent = 0

    class _ChunkedStream(httpx.SyncByteStream):
        def __iter__(self) -> Iterator[bytes]:
            nonlocal bytes_sent
            step = 16_384
            for offset in range(0, len(raw_json), step):
                chunk = raw_json[offset : offset + step]
                bytes_sent += len(chunk)
                yield chunk

    def handler(request: httpx.Request) -> httpx.Response:
        if "/api/datasets/" in request.url.path:
            return httpx.Response(
                200,
                json=[
                    {
                        "type": "file",
                        "path": "Sky-T1_data_17k.json",
                        "size": 268 * 1024 * 1024,  # Declared 268 MiB > MAX_TOTAL_BYTES
                    }
                ],
            )
        assert request.url.path.endswith("/Sky-T1_data_17k.json")
        return httpx.Response(
            200,
            headers={"Content-Length": str(268 * 1024 * 1024)},
            stream=_ChunkedStream(),
        )

    fetcher = HttpFetcher(
        max_file_bytes=128 * 1024,
        max_total_bytes=256 * 1024,
        transport=httpx.MockTransport(handler),
        dns_resolver=_public_dns,
    )
    rows = list(fetcher.read_rows(_make_hf_ref(), "train", limit=3))
    assert rows == records[:3]
    # Stopped after the first two 64 KiB chunks, well before streaming all ~400 KiB!
    assert bytes_sent < len(raw_json) // 2
    assert fetcher.total_bytes_read < len(raw_json) // 2


def test_stream_json_array_rows_enforces_total_cap_and_rejects_bad_json() -> None:
    # 1. Consumed bytes exceeding max_total_bytes raises SIZE_LIMIT
    big_records = [{"id": i, "payload": "x" * 200} for i in range(10)]
    big_bytes = json.dumps(big_records).encode("utf-8")

    def cap_handler(request: httpx.Request) -> httpx.Response:
        if "/api/datasets/" in request.url.path:
            return httpx.Response(
                200,
                json=[
                    {
                        "type": "file",
                        "path": "big.json",
                        "size": _PARQUET_RANGE_THRESHOLD_BYTES + 1,
                    }
                ],
            )
        return httpx.Response(200, content=big_bytes)

    fetcher_cap = HttpFetcher(
        max_total_bytes=300,
        transport=httpx.MockTransport(cap_handler),
        dns_resolver=_public_dns,
    )
    with pytest.raises(UpstreamImportError) as exc_cap:
        list(fetcher_cap.read_rows(_make_hf_ref(), "train", limit=10))
    assert exc_cap.value.code is ImportErrorCode.SIZE_LIMIT

    # 2. Non-object array element raises FORMAT_UNRECOGNIZED
    def bad_elem_handler(request: httpx.Request) -> httpx.Response:
        if "/api/datasets/" in request.url.path:
            return httpx.Response(
                200,
                json=[{"type": "file", "path": "bad.json", "size": 0}],
            )
        return httpx.Response(200, content=b'[1, 2, 3]')

    fetcher_bad = HttpFetcher(
        transport=httpx.MockTransport(bad_elem_handler),
        dns_resolver=_public_dns,
    )
    with pytest.raises(UpstreamImportError) as exc_bad:
        list(fetcher_bad.read_rows(_make_hf_ref(), "train", limit=2))
    assert exc_bad.value.code is ImportErrorCode.FORMAT_UNRECOGNIZED


def test_github_codeload_ignores_symlinks_outside_subpath_but_rejects_inside() -> None:
    # 1. Symlink OUTSIDE ref.subpath (root CLAUDE.md) is ignored when subpath is set.
    tar_outside = _make_github_codeload_tar_gz(
        {
            "LICENSE": b"MIT\n",
            "environments/arc/pyproject.toml": b'[project]\nname = "arc"\n',
            "environments/arc/arc.py": b"print('ok')\n",
        },
        symlink_name="CLAUDE.md",
    )

    def handler_outside(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.github.com":
            return httpx.Response(403)
        return httpx.Response(200, content=tar_outside)

    ref_sub = UpstreamRef(
        ecosystem=Ecosystem.VERIFIERS,
        source_kind=SourceKind.GITHUB,
        repo="PrimeIntellect-ai/prime-environments",
        revision=SHA_A,
        subpath="environments/arc",
    )
    fetcher_out = HttpFetcher(
        environ={},
        transport=httpx.MockTransport(handler_outside),
        dns_resolver=_public_dns,
    )
    files = fetcher_out.list_files(ref_sub)
    assert files == (
        ("arc.py", len(b"print('ok')\n")),
        ("pyproject.toml", len(b'[project]\nname = "arc"\n')),
    )

    # 2. Symlink INSIDE ref.subpath is STILL rejected with PATH_UNSAFE.
    tar_inside = _make_github_codeload_tar_gz(
        {"environments/arc/arc.py": b"print('ok')\n"},
        symlink_name="environments/arc/bad_link",
    )

    def handler_inside(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.github.com":
            return httpx.Response(403)
        return httpx.Response(200, content=tar_inside)

    fetcher_in = HttpFetcher(
        environ={},
        transport=httpx.MockTransport(handler_inside),
        dns_resolver=_public_dns,
    )
    with pytest.raises(UpstreamImportError) as exc_in:
        fetcher_in.list_files(ref_sub)
    assert exc_in.value.code is ImportErrorCode.PATH_UNSAFE


def test_github_large_monorepo_codeload_size_limit_falls_back_to_raw_subpath_probe() -> None:
    example_jsonl = (
        json.dumps({"id": "m1", "prompt": "What is 2+2?", "expected_answer": "4"}) + "\n"
    ).encode("utf-8")
    readme = b"# math_with_judge\n"
    codeload_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal codeload_calls
        if request.url.host == "api.github.com":
            return httpx.Response(403, json={"message": "API rate limit exceeded"})
        if request.url.host == "codeload.github.com":
            codeload_calls += 1
            return httpx.Response(
                200,
                headers={"Content-Length": str(200 * 1024 * 1024)},
                content=b"",
            )
        if request.url.host == "raw.githubusercontent.com":
            path = request.url.path
            if path.endswith("/resources_servers/math_with_judge/data/example.jsonl"):
                if request.method == "HEAD":
                    return httpx.Response(200, headers={"Content-Length": str(len(example_jsonl))})
                return httpx.Response(200, content=example_jsonl)
            if path.endswith("/resources_servers/math_with_judge/README.md"):
                if request.method == "HEAD":
                    return httpx.Response(200, headers={"Content-Length": str(len(readme))})
                return httpx.Response(200, content=readme)
            return httpx.Response(404)
        return httpx.Response(404)

    ref = UpstreamRef(
        ecosystem=Ecosystem.NEMO_GYM,
        source_kind=SourceKind.GITHUB,
        repo="NVIDIA-NeMo/Gym",
        revision=SHA_A,
        subpath="resources_servers/math_with_judge",
    )
    fetcher = HttpFetcher(
        environ={},
        transport=httpx.MockTransport(handler),
        dns_resolver=_public_dns,
    )
    listed = fetcher.list_files(ref)
    assert listed == (
        ("README.md", len(readme)),
        ("data/example.jsonl", len(example_jsonl)),
    )
    rows = list(fetcher.read_rows(ref, "train", limit=5))
    assert rows == [{"id": "m1", "prompt": "What is 2+2?", "expected_answer": "4"}]
    assert codeload_calls == 1

