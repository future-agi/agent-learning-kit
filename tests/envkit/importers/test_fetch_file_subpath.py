"""Regression tests for single-file '#subpath' HF dataset resolution."""

from __future__ import annotations

from typing import Any

from fi.alk.envkit.importers.contracts import (
    Ecosystem,
    ImportErrorCode,
    UpstreamImportError,
)
from fi.alk.envkit.importers.fetch import HttpFetcher
from fi.alk.envkit.importers.pins import SourceKind, UpstreamRef


def test_list_hf_files_falls_back_to_parent_for_single_file_subpath() -> None:
    fetcher = HttpFetcher()
    ref = UpstreamRef(
        ecosystem=Ecosystem.MIMO,
        source_kind=SourceKind.HF_DATASET,
        repo="XiaomiMiMo/MiMo-V2.6-RL-oss",
        revision="e8e81e4945270b6212204bad99de1e598f7fb077",
        subpath="music.parquet",
    )
    requested_urls: list[str] = []

    def fake_get_json(
        url: str, *, source_kind: SourceKind
    ) -> tuple[Any, dict[str, str]]:
        del source_kind
        requested_urls.append(url)
        if url.endswith("/music.parquet?recursive=true"):
            raise UpstreamImportError(
                ImportErrorCode.UPSTREAM_GONE,
                "404 not found",
                "file subpath",
                exit_code=2,
            )
        return (
            [
                {"type": "file", "path": "music.parquet", "size": 1234},
                {"type": "file", "path": "other.parquet", "size": 5678},
            ],
            {},
        )

    fetcher._get_json = fake_get_json  # type: ignore[method-assign]
    files = fetcher._list_hf_files(ref)

    assert files == (("music.parquet", 1234),)
    assert len(requested_urls) == 2
    assert requested_urls[0].endswith("/tree/e8e81e4945270b6212204bad99de1e598f7fb077/music.parquet?recursive=true")
    assert requested_urls[1].endswith("/tree/e8e81e4945270b6212204bad99de1e598f7fb077")
    # Single-file subpath resolves directly to music.parquet (not music.parquet/music.parquet).
    _clean, url = fetcher._resolve_file_url(ref, "music.parquet")
    assert url.endswith("/resolve/e8e81e4945270b6212204bad99de1e598f7fb077/music.parquet")


def test_list_hf_files_extensionless_single_file_and_missing_subpath_error() -> None:
    import pytest

    # Extensionless single-file subpath (#LICENSE) resolves cleanly without dot heuristic.
    fetcher = HttpFetcher()
    ref_license = UpstreamRef(
        ecosystem=Ecosystem.MIMO,
        source_kind=SourceKind.HF_DATASET,
        repo="org/repo",
        revision="b" * 40,
        subpath="LICENSE",
    )

    def fake_get_json_license(
        url: str, *, source_kind: SourceKind
    ) -> tuple[Any, dict[str, str]]:
        del source_kind
        if url.endswith("/LICENSE?recursive=true"):
            raise UpstreamImportError(
                ImportErrorCode.UPSTREAM_GONE, "404", "file", exit_code=2
            )
        return ([{"type": "file", "path": "LICENSE", "size": 500}], {})

    fetcher._get_json = fake_get_json_license  # type: ignore[method-assign]
    assert fetcher._list_hf_files(ref_license) == (("LICENSE", 500),)
    _clean, resolved_url = fetcher._resolve_file_url(ref_license, "LICENSE")
    assert resolved_url.endswith(f"/resolve/{'b' * 40}/LICENSE")

    # Missing directory subpath under existing parent re-raises UPSTREAM_GONE (not empty list).
    fetcher2 = HttpFetcher()
    ref_missing = UpstreamRef(
        ecosystem=Ecosystem.MIMO,
        source_kind=SourceKind.HF_DATASET,
        repo="org/repo",
        revision="b" * 40,
        subpath="does-not-exist",
    )

    def fake_get_json_missing(
        url: str, *, source_kind: SourceKind
    ) -> tuple[Any, dict[str, str]]:
        del source_kind
        if "does-not-exist" in url:
            raise UpstreamImportError(
                ImportErrorCode.UPSTREAM_GONE, "404", "missing", exit_code=2
            )
        return ([{"type": "file", "path": "other.parquet", "size": 100}], {})

    fetcher2._get_json = fake_get_json_missing  # type: ignore[method-assign]
    with pytest.raises(UpstreamImportError) as exc_info:
        fetcher2._list_hf_files(ref_missing)
    assert exc_info.value.code is ImportErrorCode.UPSTREAM_GONE


def test_list_github_files_lists_tree_cleanly() -> None:
    fetcher = HttpFetcher()
    ref = UpstreamRef(
        ecosystem=Ecosystem.HARBOR,
        source_kind=SourceKind.GITHUB,
        repo="org/harbor-tasks",
        revision="c" * 40,
        subpath="tasks/alpha",
    )

    def fake_get_json(
        url: str, *, source_kind: SourceKind, extra_headers: Any = None
    ) -> tuple[Any, dict[str, str]]:
        del url, extra_headers
        assert source_kind is SourceKind.GITHUB
        return (
            {
                "truncated": False,
                "tree": [
                    {"type": "blob", "path": "tasks/alpha/task.toml", "size": 120},
                    {"type": "blob", "path": "tasks/beta/task.toml", "size": 99},
                ],
            },
            {},
        )

    fetcher._get_json = fake_get_json  # type: ignore[method-assign]
    assert fetcher.list_files(ref) == (("task.toml", 120),)


