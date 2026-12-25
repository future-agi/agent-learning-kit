"""Unit tests for the `environment reseal` CLI subcommand."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from fi.alk.harness.bundle import (
    BUNDLE_SCHEMA_VERSION,
    BundleProvenance,
    BundleRuntime,
    EnvironmentBundle,
    RuntimeKind,
    load_bundle,
    seal_bundle,
)
from fi.alk.harness.cli import build_parser
from fi.alk.harness.reviewed_build import PIN_FILE


def _write_scenario(root: Path, name: str, prompt: str) -> None:
    folder = root / "scenarios" / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "scenario.json").write_text(
        json.dumps(
            {"name": name, "scenario_key": name, "prompt": prompt},
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )


def _make_sealed_authoring(
    tmp_path: Path, *, pin: dict[str, str] | None = None
) -> Path:
    authoring = tmp_path / "authoring"
    bundle = authoring / "environment-bundle"
    bundle.mkdir(parents=True)
    _write_scenario(authoring, "case-1", "Original prompt")
    _write_scenario(bundle, "case-1", "Original prompt")
    metadata: dict[str, object] = {}
    if pin is not None:
        metadata["reviewed_source"] = pin
        (authoring / PIN_FILE).write_text(
            json.dumps(pin, sort_keys=True, separators=(",", ":")),
            encoding="utf-8",
        )
    manifest = EnvironmentBundle(
        schema_version=BUNDLE_SCHEMA_VERSION,
        digest="sha256:" + "0" * 64,
        name="demo",
        runtime=BundleRuntime(kind=RuntimeKind.EXTERNAL),
        provenance=BundleProvenance(
            source_kind="repository",
            repository="demo/repo",
            source_digest="sha256:" + "a" * 64,
        ),
        metadata=metadata,
    )
    seal_bundle(bundle, manifest)
    return authoring


def test_environment_reseal_updates_sealed_bundle_and_returns_zero(
    tmp_path, capsys
):
    authoring = _make_sealed_authoring(tmp_path)
    before = load_bundle(authoring / "environment-bundle").digest

    _write_scenario(authoring, "case-1", "Updated prompt")
    _write_scenario(authoring, "case-2", "Added scenario")

    args = build_parser().parse_args(
        ["environment", "reseal", "--out", str(authoring)]
    )
    exit_code = asyncio.run(args.run(args))
    captured = capsys.readouterr()

    assert exit_code == 0, captured.err
    after = load_bundle(authoring / "environment-bundle").digest
    assert after != before
    assert after in captured.out
    assert (
        authoring / "environment-bundle" / "scenarios" / "case-2" / "scenario.json"
    ).is_file()


def test_environment_reseal_returns_error_when_bundle_missing(tmp_path, capsys):
    authoring = tmp_path / "empty-authoring"
    authoring.mkdir()

    args = build_parser().parse_args(
        ["environment", "reseal", "--out", str(authoring)]
    )
    exit_code = asyncio.run(args.run(args))
    captured = capsys.readouterr()

    assert exit_code == 1
    assert "No sealed environment bundle found" in captured.err


def test_environment_reseal_returns_error_when_source_pin_changed(
    tmp_path, capsys
):
    original_pin = {
        "id": "source_snapshot_" + "1" * 16,
        "digest": "sha256:" + "1" * 64,
        "schema_digest": "sha256:" + "2" * 64,
    }
    authoring = _make_sealed_authoring(tmp_path, pin=original_pin)
    drifted_pin = {**original_pin, "digest": "sha256:" + "3" * 64}
    (authoring / PIN_FILE).write_text(
        json.dumps(drifted_pin, sort_keys=True, separators=(",", ":")),
        encoding="utf-8",
    )

    args = build_parser().parse_args(
        ["environment", "reseal", "--out", str(authoring)]
    )
    exit_code = asyncio.run(args.run(args))
    captured = capsys.readouterr()

    assert exit_code == 1
    assert "Environment reseal failed" in captured.err


def test_environment_reseal_returns_error_when_pin_file_malformed(
    tmp_path, capsys
):
    authoring = _make_sealed_authoring(tmp_path)
    (authoring / PIN_FILE).write_text("{not valid json", encoding="utf-8")

    args = build_parser().parse_args(
        ["environment", "reseal", "--out", str(authoring)]
    )
    exit_code = asyncio.run(args.run(args))
    captured = capsys.readouterr()

    assert exit_code == 1
    assert "Environment reseal failed" in captured.err
