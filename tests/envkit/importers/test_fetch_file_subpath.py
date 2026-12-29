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
