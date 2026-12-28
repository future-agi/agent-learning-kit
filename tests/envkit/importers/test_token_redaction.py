"""Token-canary redaction tests asserting zero token bytes leak anywhere."""

from __future__ import annotations

import logging
import socket
from pathlib import Path
from typing import Any

import httpx
import pytest

from fi.alk.envkit.importers.cli import fetch_hub_environment
from fi.alk.envkit.importers.contracts import (
    Ecosystem,
    ImportErrorCode,
    SourceKind,
    StorageTier,
    UpstreamImportError,
    UpstreamRef,
)
from fi.alk.envkit.importers.fetch import HttpFetcher, redact_text
from fi.alk.envkit.importers.sidecar import build_pin_sidecar, write_pin_sidecar

SHA_A = "a" * 40
CANARY_HF = "hf_CANARY_TOKEN_9876543210abcdef"
CANARY_GH = "ghp_CANARYGITHUBTOKEN1234567890abcd"
CANARY_SHORT = "tok_42"
CANARY_HUB = "omega_hub_canary_secret_value_xyz"


def _public_dns(hostname: str, port: int) -> list[Any]:
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("52.84.10.1", port))]


def _sample_ref() -> UpstreamRef:
    return UpstreamRef(
        ecosystem=Ecosystem.HARBOR,
        source_kind=SourceKind.HF_DATASET,
        repo="FineEnvs/sample",
        revision=SHA_A,
    )


def test_redact_text_scrubs_explicit_env_short_and_pattern_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HF_TOKEN", CANARY_HF)
    monkeypatch.setenv("GITHUB_TOKEN", CANARY_GH)

    raw = (
        f"Failed with Authorization: Bearer {CANARY_HF} and {CANARY_GH} "
        f"and short={CANARY_SHORT} and https://user:{CANARY_HF}@huggingface.co/x"
    )
    cleaned = redact_text(raw, (CANARY_SHORT,))
    for secret in (CANARY_HF, CANARY_GH, CANARY_SHORT):
        assert secret not in cleaned
    assert "***" in cleaned


def test_http_error_and_logs_never_leak_token_canary(
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def failing_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(
            f"connection error carrying {CANARY_HF} and Authorization: Bearer {CANARY_HF}",
            request=request,
        )

    fetcher = HttpFetcher(
        token=CANARY_HF,
        transport=httpx.MockTransport(failing_handler),
        dns_resolver=_public_dns,
    )
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(UpstreamImportError) as exc_info:
            fetcher.read_bytes(_sample_ref(), "README.md")

    assert exc_info.value.code is ImportErrorCode.FETCH_DENIED
    captured = capsys.readouterr()

    for surface in (
        str(exc_info.value),
        exc_info.value.what,
        exc_info.value.next_step,
        caplog.text,
        captured.out,
        captured.err,
    ):
        assert CANARY_HF not in surface


def test_http_401_and_403_never_leak_env_token_canary(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("HF_TOKEN", CANARY_HF)
    fetcher = HttpFetcher(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(401, text=f"bad token {CANARY_HF}")
        ),
        dns_resolver=_public_dns,
    )
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(UpstreamImportError) as exc_info:
            fetcher.read_bytes(_sample_ref(), "README.md")

    assert exc_info.value.code is ImportErrorCode.TOKEN_REQUIRED
    captured = capsys.readouterr()
    for surface in (
        str(exc_info.value),
        exc_info.value.what,
        exc_info.value.next_step,
        caplog.text,
        captured.out,
        captured.err,
    ):
        assert CANARY_HF not in surface


def test_fetch_hub_prepare_error_never_leaks_hub_token_canary() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            500,
            json={"message": f"upstream failure echoing {CANARY_HUB}"},
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(UpstreamImportError) as exc_info:
        fetch_hub_environment(
            "@acme/demo-env",
            base_url="https://api.futureagi.com",
            environ={"ALK_HUB_TOKEN": CANARY_HUB},
            client=client,
        )
    client.close()
    assert CANARY_HUB not in str(exc_info.value)
    assert CANARY_HUB not in exc_info.value.what
    assert CANARY_HUB not in exc_info.value.next_step


def test_sidecar_file_contains_zero_token_or_ack_bytes(tmp_path: Path) -> None:
    payload = build_pin_sidecar(
        _sample_ref(),
        license_spdx="CC-BY-NC-4.0",
        tier=StorageTier.BYO,
    )
    path = write_pin_sidecar(tmp_path, payload)
    raw_bytes = path.read_bytes()
    assert CANARY_HF.encode() not in raw_bytes
    assert CANARY_GH.encode() not in raw_bytes
    assert b"license_ack" not in raw_bytes
    assert b"accept_license" not in raw_bytes
