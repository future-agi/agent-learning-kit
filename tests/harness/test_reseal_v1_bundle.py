"""Regression tests for resealing scenarios in version 1 environment bundles."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fi.alk.harness.bundle import (
    BUNDLE_SCHEMA_VERSION,
    BundleProvenance,
    BundleRuntime,
    EnvironmentBundle,
    RuntimeKind,
    load_bundle,
    seal_bundle,
)
from fi.alk.harness.bundle_author_v2 import BundleAuthorError, reseal_scenarios
from fi.alk.harness.bundle_v2 import BundleV2Error
from fi.alk.harness.reviewed_build import PIN_FILE


def _write_scenario(root: Path, name: str, prompt: str) -> None:
    folder = root / "scenarios" / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "scenario.json").write_text(
        json.dumps(
            {
                "name": name,
                "scenario_key": name,
                "prompt": prompt,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )


def _make_v1_authoring(tmp_path: Path, *, pin: dict[str, str] | None = None) -> Path:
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
        name="demo-v1-env",
        digest="sha256:" + "0" * 64,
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


def test_reseal_scenarios_supports_v1_bundle(tmp_path: Path) -> None:
    authoring = _make_v1_authoring(tmp_path)
    bundle = authoring / "environment-bundle"
    before = load_bundle(bundle, verify=True)

    _write_scenario(authoring, "case-1", "Updated prompt")
    _write_scenario(authoring, "case-2", "Added scenario")
    _write_scenario(authoring, "case-skip", "Skipped scenario")

    new_digest = reseal_scenarios(authoring, skip=("case-skip",))

    assert new_digest is not None
    assert new_digest != before.digest
    after = load_bundle(bundle, verify=True)
    assert after.schema_version == BUNDLE_SCHEMA_VERSION
    assert after.digest == new_digest
    case1 = json.loads(
        (bundle / "scenarios" / "case-1" / "scenario.json").read_text(encoding="utf-8")
    )
    assert case1["prompt"] == "Updated prompt"
    assert (bundle / "scenarios" / "case-2" / "scenario.json").is_file()
    assert not (bundle / "scenarios" / "case-skip").exists()


def test_reseal_scenarios_v1_enforces_reviewed_source_pin(tmp_path: Path) -> None:
    digest_a = "sha256:" + "1" * 64
    digest_b = "sha256:" + "2" * 64
    pin_a = {
        "id": "source_snapshot_" + digest_a[7:23],
        "digest": digest_a,
        "schema_digest": digest_a,
    }
    pin_b = {
        "id": "source_snapshot_" + digest_b[7:23],
        "digest": digest_b,
        "schema_digest": digest_b,
    }
    authoring = _make_v1_authoring(tmp_path, pin=pin_a)

    (authoring / PIN_FILE).write_text(
        json.dumps(pin_b, sort_keys=True, separators=(",", ":")),
        encoding="utf-8",
    )
    with pytest.raises(BundleAuthorError, match="source_snapshot_changed"):
        reseal_scenarios(authoring)

    digest = reseal_scenarios(authoring, reviewed_source_pin=pin_b)
    assert digest is not None
    after = load_bundle(authoring / "environment-bundle", verify=True)
    assert after.digest == digest
    assert after.metadata["reviewed_source"] == pin_b


def test_reseal_scenarios_still_rejects_unknown_schema_version(tmp_path: Path) -> None:
    authoring = tmp_path / "authoring"
    bundle = authoring / "environment-bundle"
    bundle.mkdir(parents=True)
    (bundle / "manifest.json").write_text(
        json.dumps({"schema_version": "futureagi.environment-bundle.v99"}),
        encoding="utf-8",
    )
    with pytest.raises(BundleV2Error, match="bundle_schema_unsupported"):
        reseal_scenarios(authoring)
