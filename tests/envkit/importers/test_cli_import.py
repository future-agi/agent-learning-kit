"""Tests for `alk env import` and `alk env fetch` CLI subcommands."""

from __future__ import annotations

import argparse
import json
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any, ClassVar

import httpx
import pytest

from fi.alk.envkit import hub
from fi.alk.envkit.importers import cli as importer_cli
from fi.alk.envkit.importers.contracts import (
    UPSTREAM_LOCK_FILENAME,
    Ecosystem,
    Fetcher,
    ImportErrorCode,
    ImportResult,
    StorageTier,
    UpstreamImportError,
    UpstreamProbe,
    UpstreamRef,
)
from fi.alk.envkit.importers.sidecar import build_pin_sidecar, write_pin_sidecar
from fi.alk.envkit.importers.tiers import classify_tier, require_byo_license_ack
from fi.alk.envkit.manifest import EnvPackageManifest

SHA_A = "a" * 40


def _build_test_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="alk env")
    sub = parser.add_subparsers(dest="subcommand")

    def add_local_only(p: argparse.ArgumentParser, *, is_subparser: bool = False) -> None:
        p.add_argument(
            "--local-only",
            action="store_true",
            default=argparse.SUPPRESS if is_subparser else False,
        )

    importer_cli.register_cli_subcommands(sub, add_local_only)
    return parser


class _DummyFetcher:
    def __init__(self, files: Mapping[str, bytes]) -> None:
        self._files = dict(files)

    def list_files(self, ref: UpstreamRef) -> Sequence[tuple[str, int]]:
        return tuple((k, len(v)) for k, v in sorted(self._files.items()))

    def read_bytes(
        self, ref: UpstreamRef, path: str, *, max_bytes: int = 64 * 1024 * 1024
    ) -> bytes:
        return self._files[path]

    def read_rows(
        self, ref: UpstreamRef, split: str, *, limit: int | None = None
    ) -> Iterator[Mapping[str, Any]]:
        return iter(())


class _DummyHarborImporter:
    ecosystem: ClassVar[Ecosystem] = Ecosystem.HARBOR

    def __init__(self, *, license_spdx: str = "Apache-2.0") -> None:
        self.license_spdx = license_spdx
        self.last_ack: str | None = None

    def detect(self, probe: UpstreamProbe) -> float:
        return 0.9 if "task.toml" in probe.file_paths else 0.0

    def materialize(
        self,
        ref: UpstreamRef,
        dest: Path,
        *,
        fetcher: Fetcher,
        license_ack: str | None = None,
        probe: UpstreamProbe | None = None,
    ) -> ImportResult:
        self.last_ack = license_ack
        tier, _ = classify_tier(self.license_spdx, featured=False)
        require_byo_license_ack(tier, self.license_spdx, license_ack)
        dest.mkdir(parents=True, exist_ok=True)
        pin = build_pin_sidecar(
            ref,
            license_spdx=self.license_spdx,
            tier=tier,
            imported_at="2026-12-28T09:00:00Z",
        )
        write_pin_sidecar(dest, pin)
        manifest = EnvPackageManifest.model_validate(
            {
                "schema": "futureagi.env-package.v1",
                "api": "1",
                "name": "@imported/sample-env",
                "version": "1.0.0",
                "kind": "harbor",
                "title": "Sample",
                "summary": "Imported sample",
                "domain": "terminal_ops",
                "modalities": ["shell", "text"],
                "answer_exposure": "withheld",
                "license": {"package": self.license_spdx},
                "harbor": {"root": "tasks"},
                "splits": {"train": 1, "test": 0},
            }
        )
        return ImportResult(
            package_dir=dest,
            manifest=manifest,
            pin=pin,
            certifiable=True,
            tier=tier,
            notes=("materialized",),
        )


def test_cli_registration_and_dispatch_unknown_returns_none() -> None:
    parser = _build_test_parser()
    parsed_import = parser.parse_args(
        [
            "import",
            f"hf://datasets/FineEnvs/sample@{SHA_A}",
            "--ecosystem",
            "harbor",
            "--dest",
            "/tmp/out",
            "--accept-license",
            "CC-BY-NC-4.0",
            "--json",
        ]
    )
    assert parsed_import.subcommand == "import"
    assert parsed_import.ecosystem == "harbor"
    assert parsed_import.accept_license == "CC-BY-NC-4.0"
    assert parsed_import.json_output is True

    parsed_fetch = parser.parse_args(
        [
            "fetch",
            "@acme/demo-env@1.0.0",
            "--base-url",
            "https://api.futureagi.com",
            "--dest",
            "/tmp/fetch-out",
            "--timeout",
            "45",
            "--json",
        ]
    )
    assert parsed_fetch.subcommand == "fetch"
    assert parsed_fetch.env_ref == "@acme/demo-env@1.0.0"
    assert parsed_fetch.timeout == 45.0
    assert parsed_fetch.json_output is True

    assert importer_cli.dispatch_cli_subcommand("other", argparse.Namespace()) is None


def test_cli_import_rejects_floating_ref_without_resolve() -> None:
    parser = _build_test_parser()
    parsed = parser.parse_args(["import", "hf://datasets/FineEnvs/sample@main"])
    with pytest.raises(UpstreamImportError) as exc_info:
        importer_cli.dispatch_cli_subcommand("import", parsed)
    assert exc_info.value.code is ImportErrorCode.FLOATING_REF
    assert exc_info.value.exit_code == 2


def test_cli_import_resolve_prints_pinned_ref(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    expected = f"hf://datasets/FineEnvs/sample@{SHA_A}"
    monkeypatch.setattr(importer_cli, "resolve_floating_ref", lambda raw: expected)

    parser = _build_test_parser()
    parsed = parser.parse_args(["import", "--resolve", "hf://datasets/FineEnvs/sample@main"])
    exit_code = importer_cli.dispatch_cli_subcommand("import", parsed)
    assert exit_code == 0
    assert capsys.readouterr().out.strip() == expected

    parsed_json = parser.parse_args(
        ["import", "--resolve", "hf://datasets/FineEnvs/sample@main", "--json"]
    )
    exit_code_json = importer_cli.dispatch_cli_subcommand("import", parsed_json)
    assert exit_code_json == 0
    decoded = json.loads(capsys.readouterr().out)
    assert decoded["pinned_ref"] == expected


def test_import_upstream_autodetects_and_enforces_byo_ack_without_persisting(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import fi.alk.envkit.importers as importers_pkg

    dummy = _DummyHarborImporter(license_spdx="CC-BY-NC-4.0")
    fake_registry: dict[Ecosystem, Any] = {Ecosystem.HARBOR: dummy}
    monkeypatch.setattr(importers_pkg, "load_builtin_importers", lambda: fake_registry)
    monkeypatch.setattr(importers_pkg, "IMPORTERS", fake_registry)

    fetcher = _DummyFetcher({"task.toml": b"[task]\n"})
    pinned_ref = f"hf://datasets/FineEnvs/sample@{SHA_A}"

    # Missing --accept-license fails closed for Tier 3 BYO
    with pytest.raises(UpstreamImportError) as exc_info:
        importer_cli.import_upstream(
            pinned_ref,
            dest=tmp_path / "pkg-fail",
            fetcher=fetcher,
        )
    assert exc_info.value.code is ImportErrorCode.LICENSE_ACK_REQUIRED

    # Exact case-sensitive --accept-license succeeds and NEVER persists ack
    dest_ok = tmp_path / "pkg-ok"
    result = importer_cli.import_upstream(
        pinned_ref,
        dest=dest_ok,
        accept_license="CC-BY-NC-4.0",
        fetcher=fetcher,
    )
    assert result.tier is StorageTier.BYO
    assert dummy.last_ack == "CC-BY-NC-4.0"
    sidecar_text = (dest_ok / UPSTREAM_LOCK_FILENAME).read_text(encoding="utf-8")
    assert "license_ack" not in sidecar_text
    assert "accept_license" not in sidecar_text


def test_cli_import_local_only_refused() -> None:
    parser = _build_test_parser()
    parsed = parser.parse_args(
        ["import", "--local-only", f"hf://datasets/FineEnvs/sample@{SHA_A}"]
    )
    with pytest.raises(UpstreamImportError) as exc_info:
        importer_cli.dispatch_cli_subcommand("import", parsed)
    assert exc_info.value.code is ImportErrorCode.FETCH_DENIED


def test_fetch_hub_environment_polls_prepare_then_delegates_to_pull_package(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    calls: list[tuple[str, str]] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if len(calls) == 1:
            return httpx.Response(
                202,
                headers={"Retry-After": "0.1"},
                json={"status": "materializing", "version": "1.2.3"},
            )
        if len(calls) == 2:
            return httpx.Response(
                200,
                json={"status": "certifying", "retry_after_seconds": 0.1},
            )
        return httpx.Response(
            200,
            json={"status": "ready", "version": "1.2.3"},
        )

    pull_calls: list[dict[str, Any]] = []

    def fake_pull_package(
        ref: str,
        destination: str | Path | None = None,
        **kwargs: Any,
    ) -> hub.PullResult:
        pull_calls.append({"ref": ref, "destination": destination, **kwargs})
        return hub.PullResult(
            status="pulled",
            source=hub.PullSource.HUB,
            ref=ref,
            handle="acme",
            name="demo-env",
            version="1.2.3",
            package_digest="sha256:" + ("a" * 64),
            archive_sha256="sha256:" + ("b" * 64),
            destination=tmp_path / "demo-env",
            files_unpacked=("alk-env.toml",),
        )

    monkeypatch.setattr(hub, "pull_package", fake_pull_package)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    result = importer_cli.fetch_hub_environment(
        "@acme/demo-env",
        base_url="https://api.futureagi.com",
        dest=tmp_path / "demo-env",
        timeout=30.0,
        environ={},
        client=client,
        sleep=sleeps.append,
    )
    client.close()

    assert calls == [
        ("POST", "/simulate/api/hub/environments/acme/demo-env/prepare/"),
        ("POST", "/simulate/api/hub/environments/acme/demo-env/prepare/"),
        ("POST", "/simulate/api/hub/environments/acme/demo-env/prepare/"),
    ]
    assert len(sleeps) == 2
    assert len(pull_calls) == 1
    assert pull_calls[0]["ref"] == "@acme/demo-env@1.2.3"
    assert pull_calls[0]["destination"] == tmp_path / "demo-env"
    assert result.status == "pulled"
    assert result.version == "1.2.3"


def test_fetch_hub_environment_handles_byo_and_timeout() -> None:
    byo_client = httpx.Client(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(
                200,
                json={
                    "status": "byo_only",
                    "canonical_ref": f"hf://datasets/org/restricted@{SHA_A}",
                },
            )
        )
    )
    with pytest.raises(UpstreamImportError) as exc_byo:
        importer_cli.fetch_hub_environment(
            "@acme/restricted-env",
            base_url="https://api.futureagi.com",
            environ={},
            client=byo_client,
        )
    byo_client.close()
    assert exc_byo.value.code is ImportErrorCode.LICENSE_ACK_REQUIRED

    # Timeout case
    timeout_client = httpx.Client(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(202, json={"status": "materializing"})
        )
    )
    with pytest.raises(UpstreamImportError) as exc_to:
        importer_cli.fetch_hub_environment(
            "@acme/slow-env",
            base_url="https://api.futureagi.com",
            timeout=0.05,
            environ={},
            client=timeout_client,
        )
    timeout_client.close()
    assert exc_to.value.code is ImportErrorCode.FETCH_DENIED


def test_fetch_hub_environment_sends_auth_headers_for_hub_token_or_api_key(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    captured_headers: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_headers.append(dict(request.headers))
        return httpx.Response(200, json={"status": "ready", "version": "1.0.0"})

    def fake_pull_package(
        ref: str,
        destination: str | Path | None = None,
        **kwargs: Any,
    ) -> hub.PullResult:
        return hub.PullResult(
            status="pulled",
            source=hub.PullSource.HUB,
            ref=ref,
            handle="acme",
            name="demo-env",
            version="1.0.0",
            package_digest="sha256:" + ("a" * 64),
            archive_sha256="sha256:" + ("b" * 64),
            destination=tmp_path / "demo-env",
            files_unpacked=("alk-env.toml",),
        )

    monkeypatch.setattr(hub, "pull_package", fake_pull_package)

    # 1. ALK_HUB_TOKEN sends X-Omega-Hub-Token
    client = httpx.Client(transport=httpx.MockTransport(handler))
    importer_cli.fetch_hub_environment(
        "@acme/demo-env",
        base_url="https://api.futureagi.com",
        environ={"ALK_HUB_TOKEN": "hub_tok_secret_123"},
        client=client,
    )
    assert captured_headers[-1].get("x-omega-hub-token") == "hub_tok_secret_123"
    assert "x-api-key" not in captured_headers[-1]

    # 2. FI_API_KEY alone sends X-Api-Key
    importer_cli.fetch_hub_environment(
        "@acme/demo-env",
        base_url="https://api.futureagi.com",
        environ={"FI_API_KEY": "fi_api_key_only_123"},
        client=client,
    )
    assert captured_headers[-1].get("x-api-key") == "fi_api_key_only_123"
    assert "x-secret-key" not in captured_headers[-1]

    # 3. FI_API_KEY + FI_SECRET_KEY sends both X-Api-Key and X-Secret-Key
    importer_cli.fetch_hub_environment(
        "@acme/demo-env",
        base_url="https://api.futureagi.com",
        environ={
            "FI_API_KEY": "fi_api_key_456",
            "FI_SECRET_KEY": "fi_secret_key_789",
        },
        client=client,
    )
    assert captured_headers[-1].get("x-api-key") == "fi_api_key_456"
    assert captured_headers[-1].get("x-secret-key") == "fi_secret_key_789"
    client.close()


def test_license_ack_hints_always_use_accept_license_flag(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import fi.alk.envkit.importers as importers_pkg

    # BYO error from /prepare/ uses --accept-license (never --license-ack)
    byo_client = httpx.Client(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(
                200,
                json={
                    "status": "byo_only",
                    "canonical_ref": f"hf://datasets/org/restricted@{SHA_A}",
                },
            )
        )
    )
    with pytest.raises(UpstreamImportError) as exc_byo:
        importer_cli.fetch_hub_environment(
            "@acme/restricted-env",
            base_url="https://api.futureagi.com",
            environ={},
            client=byo_client,
        )
    byo_client.close()
    assert "--accept-license" in exc_byo.value.next_step
    assert "--license-ack" not in exc_byo.value.next_step

    # Legacy importer hint with --license-ack is normalized to --accept-license
    class _LegacyHintImporter(_DummyHarborImporter):
        def materialize(
            self,
            ref: UpstreamRef,
            dest: Path,
            *,
            fetcher: Fetcher,
            license_ack: str | None = None,
            probe: UpstreamProbe | None = None,
        ) -> ImportResult:
            raise UpstreamImportError(
                ImportErrorCode.LICENSE_ACK_REQUIRED,
                "BYO license ack required.",
                "Re-run with '--license-ack CC-BY-NC-4.0'.",
            )

    fake_registry: dict[Ecosystem, Any] = {Ecosystem.HARBOR: _LegacyHintImporter()}
    monkeypatch.setattr(importers_pkg, "load_builtin_importers", lambda: fake_registry)
    monkeypatch.setattr(importers_pkg, "IMPORTERS", fake_registry)

    with pytest.raises(UpstreamImportError) as exc_imp:
        importer_cli.import_upstream(
            f"hf://datasets/FineEnvs/sample@{SHA_A}",
            ecosystem=Ecosystem.HARBOR,
            dest=tmp_path / "out",
            fetcher=_DummyFetcher({"task.toml": b"[task]\n"}),
        )
    assert exc_imp.value.code is ImportErrorCode.LICENSE_ACK_REQUIRED
    assert "--accept-license CC-BY-NC-4.0" in exc_imp.value.next_step
    assert "--license-ack" not in exc_imp.value.next_step


def test_fetch_handles_platform_http_409_byo_only_structured_hint(
    tmp_path: Path,
) -> None:
    """N-P2-2: alk env fetch maps Platform HTTP 409 BYO_ONLY to LICENSE_ACK_REQUIRED."""
    import httpx

    from fi.alk.envkit.importers.cli import fetch_hub_environment
    from fi.alk.envkit.importers.contracts import ImportErrorCode, UpstreamImportError

    def _handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            409,
            json={
                "code": "BYO_ONLY",
                "message": "Tier 3 BYO only",
                "cli_command": "alk env import hf://datasets/nvidia/nc-demo@" + ("a" * 40),
                "license_spdx": "CC-BY-NC-4.0",
            },
        )

    with pytest.raises(UpstreamImportError) as exc_info:
        fetch_hub_environment(
            "@upstream/nemo-gym-nc-demo",
            base_url="https://api.futureagi.com",
            dest=tmp_path / "out",
            client=httpx.Client(transport=httpx.MockTransport(_handler)),
        )
    assert exc_info.value.code is ImportErrorCode.LICENSE_ACK_REQUIRED
    assert "--accept-license CC-BY-NC-4.0" in exc_info.value.next_step
    assert "alk env import hf://datasets/nvidia/nc-demo@" in exc_info.value.next_step
