from __future__ import annotations

import copy
import hashlib
import json
import sys
import types
from pathlib import Path
from typing import Any

import jsonschema
import pytest
from pydantic import ValidationError

import fi.alk.envkit as envkit
from fi.alk.envkit import manifest as manifest_module
from fi.alk.envkit.manifest import (
    MANIFEST_API_VERSION,
    MANIFEST_FILENAME,
    MANIFEST_SCHEMA_ID,
    SCHEMA_PATH,
    AnswerExposure,
    BaseForkConfig,
    EnvDomain,
    EnvModality,
    EnvPackageManifest,
    ForkOverride,
    ManifestError,
    PackageKind,
    export_json_schema,
    export_json_schema_json,
    load_manifest,
    load_manifest_toml,
    schema_sha256,
)
from fi.alk.envkit.refs import EnvRef

# Pinned SHA-256 of src/fi/alk/envkit/alk-env.schema.json for cross-repo parity.
PINNED_SCHEMA_SHA256 = "eb40a3a89a6fdb7c8ccbdef8a369b13925806f4f53ef2f9ff65e0e2453816b5d"

SAMPLE_DIGEST = "sha256:" + ("a" * 64)

PYTHON_WHEEL_TOML = """\
schema = "futureagi.env-package.v1"
api = "1"
name = "@acme/parcel-desk"
version = "1.0.0"
kind = "python_wheel"
title = "Parcel desk"
summary = "Reroute parcels without breaking delivery rules."
domain = "operations_simulation"
modalities = ["text", "tool"]
withheld = ["src/parcel_desk/held/**"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
holder = "Acme Corp"
source_url = "https://acme.example/parcel-desk"
notice = "NOTICE"

[[license.data]]
spdx = "CC-BY-4.0"
holder = "Example Corp"
source_url = "https://example.com/data"
attribution = "Parcel data by Example Corp, CC BY 4.0"

[entrypoints]
world = "parcel_desk.world:ParcelDesk"
tasks = "parcel_desk.held.tasks:Tasks"
verifier = "parcel_desk.held.verify:Held"
reference = "parcel_desk.held.verify:Solve"
tools = ["parcel_desk.extra_tools:ShippingTools"]
events = "parcel_desk.events:Events"
persona = "parcel_desk.persona:Customer"

[splits]
train = 40
test = 10

[limits]
max_turns = 20
call_timeout_seconds = 30
memory_mb = 1024
"""


def _base_manifest_dict(kind: PackageKind = PackageKind.PYTHON_WHEEL) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema": MANIFEST_SCHEMA_ID,
        "api": MANIFEST_API_VERSION,
        "name": "@acme/parcel-desk",
        "version": "1.0.0",
        "kind": kind.value,
        "title": "Parcel desk",
        "summary": "Reroute parcels without breaking delivery rules.",
        "domain": EnvDomain.OPERATIONS_SIMULATION.value,
        "modalities": [EnvModality.TEXT.value, EnvModality.TOOL.value],
        "withheld": ["src/parcel_desk/held/**"],
        "answer_exposure": AnswerExposure.WITHHELD.value,
        "license": {
            "package": "Apache-2.0",
            "holder": "Acme Corp",
            "source_url": "https://acme.example/parcel-desk",
            "notice": "NOTICE",
            "data": [
                {
                    "spdx": "CC-BY-4.0",
                    "holder": "Example Corp",
                    "source_url": "https://example.com/data",
                    "attribution": "Parcel data by Example Corp, CC BY 4.0",
                }
            ],
        },
        "splits": {"train": 40, "test": 10},
        "limits": {
            "max_turns": 20,
            "call_timeout_seconds": 30,
            "memory_mb": 1024,
        },
    }
    if kind is PackageKind.PYTHON_WHEEL:
        payload["entrypoints"] = {
            "world": "parcel_desk.world:ParcelDesk",
            "tasks": "parcel_desk.held.tasks:Tasks",
            "verifier": "parcel_desk.held.verify:Held",
            "reference": "parcel_desk.held.verify:Solve",
        }
    elif kind is PackageKind.RELEASE_PAIR:
        payload["release"] = {"root": "."}
    elif kind is PackageKind.HARBOR:
        payload["harbor"] = {"root": "tasks"}
    elif kind is PackageKind.CORPUS:
        payload["corpus"] = {"release": "release"}
    elif kind is PackageKind.BUNDLE_V2:
        payload["bundle"] = {"root": "authoring"}
        payload["license"] = {"package": "LicenseRef-Proprietary"}
    return payload


@pytest.mark.parametrize("kind", list(PackageKind))
def test_valid_manifests_for_all_five_kinds(kind: PackageKind) -> None:
    raw = _base_manifest_dict(kind)
    parsed = EnvPackageManifest.model_validate(raw)

    assert parsed.schema_id == MANIFEST_SCHEMA_ID
    assert parsed.api == MANIFEST_API_VERSION
    assert parsed.kind is kind
    assert parsed.domain is EnvDomain.OPERATIONS_SIMULATION
    assert parsed.modalities == [EnvModality.TEXT, EnvModality.TOOL]
    assert parsed.answer_exposure is AnswerExposure.WITHHELD
    assert parsed.ref == EnvRef(handle="acme", name="parcel-desk", version="1.0.0")
    assert parsed.handle == "acme"
    assert parsed.package_name == "parcel-desk"

    dumped = parsed.model_dump(mode="json", exclude_none=True)
    assert dumped["schema"] == MANIFEST_SCHEMA_ID
    assert "schema_id" not in dumped

    validator = jsonschema.Draft202012Validator(export_json_schema())
    validator.validate(raw)
    validator.validate(dumped)


def test_python_wheel_toml_parsing_with_all_fields() -> None:
    parsed = load_manifest_toml(PYTHON_WHEEL_TOML)
    assert parsed.kind is PackageKind.PYTHON_WHEEL
    assert parsed.license.package == "Apache-2.0"
    assert parsed.license.holder == "Acme Corp"
    assert parsed.license.source_url == "https://acme.example/parcel-desk"
    assert parsed.license.notice == "NOTICE"
    assert len(parsed.license.data) == 1
    assert parsed.license.data[0].spdx == "CC-BY-4.0"
    assert parsed.entrypoints is not None
    assert parsed.entrypoints.tools == ["parcel_desk.extra_tools:ShippingTools"]
    assert parsed.entrypoints.events == "parcel_desk.events:Events"
    assert parsed.entrypoints.persona == "parcel_desk.persona:Customer"
    assert parsed.splits.train == 40
    assert parsed.splits.test == 10
    assert parsed.limits.max_turns == 20
    assert parsed.limits.call_timeout_seconds == 30
    assert parsed.limits.memory_mb == 1024


def test_license_holder_and_source_url_optional_and_validated() -> None:
    raw = _base_manifest_dict(PackageKind.RELEASE_PAIR)
    raw["license"] = {"package": "MIT"}
    parsed = EnvPackageManifest.model_validate(raw)
    assert parsed.license.package == "MIT"
    assert parsed.license.holder is None
    assert parsed.license.source_url is None
    assert parsed.license.notice is None
    assert parsed.license.data == []

    bad_url = _base_manifest_dict(PackageKind.RELEASE_PAIR)
    bad_url["license"]["source_url"] = "ftp://example.com/data"
    with pytest.raises(ValidationError):
        EnvPackageManifest.model_validate(bad_url)

    bad_data_url = _base_manifest_dict(PackageKind.RELEASE_PAIR)
    bad_data_url["license"]["data"][0]["source_url"] = "not-a-url"
    with pytest.raises(ValidationError):
        EnvPackageManifest.model_validate(bad_data_url)


def test_base_fork_config_supported_for_release_pair_and_python_wheel() -> None:
    raw_release_fork = _base_manifest_dict(PackageKind.RELEASE_PAIR)
    raw_release_fork["splits"] = {"train": 25, "test": 0}
    raw_release_fork["base"] = {
        "ref": "@futureagi/retail@1.0.0",
        "digest": SAMPLE_DIGEST,
        "override": [ForkOverride.TASKS.value],
    }
    parsed_release_fork = EnvPackageManifest.model_validate(raw_release_fork)
    assert parsed_release_fork.base == BaseForkConfig(
        ref="@futureagi/retail@1.0.0",
        digest=SAMPLE_DIGEST,
        override=[ForkOverride.TASKS],
    )
    jsonschema.Draft202012Validator(export_json_schema()).validate(raw_release_fork)

    # A python_wheel fork overriding only tasks needs only the overridden entrypoint.
    raw_wheel_fork = _base_manifest_dict(PackageKind.PYTHON_WHEEL)
    raw_wheel_fork["splits"] = {"train": 20, "test": 0}
    raw_wheel_fork["base"] = {
        "ref": "@acme/parcel-desk@1.0.0",
        "digest": SAMPLE_DIGEST,
        "override": [ForkOverride.TASKS.value],
    }
    raw_wheel_fork["entrypoints"] = {"tasks": "parcel_fork.tasks:Tasks"}
    parsed_wheel_fork = EnvPackageManifest.model_validate(raw_wheel_fork)
    assert parsed_wheel_fork.entrypoints is not None
    assert parsed_wheel_fork.entrypoints.tasks == "parcel_fork.tasks:Tasks"
    assert parsed_wheel_fork.entrypoints.world is None
    jsonschema.Draft202012Validator(export_json_schema()).validate(raw_wheel_fork)


@pytest.mark.parametrize(
    "bad_base",
    [
        {"ref": "@futureagi/retail", "digest": SAMPLE_DIGEST, "override": ["tasks"]},
        {"ref": "futureagi/retail@1.0.0", "digest": SAMPLE_DIGEST, "override": ["tasks"]},
        {"ref": "@futureagi/retail@v1", "digest": SAMPLE_DIGEST, "override": ["tasks"]},
        {"ref": "@futureagi/retail@1.0.0-rc.1", "digest": SAMPLE_DIGEST, "override": ["tasks"]},
        {"ref": "@futureagi/retail@1.0.0", "digest": "md5:1234", "override": ["tasks"]},
        {"ref": "@futureagi/retail@1.0.0", "digest": "sha256:short", "override": ["tasks"]},
        {"ref": "@futureagi/retail@1.0.0", "digest": SAMPLE_DIGEST, "override": []},
        {"ref": "@futureagi/retail@1.0.0", "digest": SAMPLE_DIGEST, "override": ["runtime"]},
        {"ref": "@futureagi/retail@1.0.0", "digest": SAMPLE_DIGEST, "override": ["tasks", "tasks"]},
    ],
)
def test_invalid_base_fork_config_refused(bad_base: dict[str, Any]) -> None:
    raw = _base_manifest_dict(PackageKind.RELEASE_PAIR)
    raw["base"] = bad_base
    with pytest.raises(ValidationError):
        EnvPackageManifest.model_validate(raw)


def test_python_wheel_fork_must_declare_overridden_entrypoint() -> None:
    raw = _base_manifest_dict(PackageKind.PYTHON_WHEEL)
    raw["base"] = {
        "ref": "@acme/parcel-desk@1.0.0",
        "digest": SAMPLE_DIGEST,
        "override": [ForkOverride.TASKS.value, ForkOverride.VERIFIER.value],
    }
    raw["entrypoints"] = {"tasks": "parcel_fork.tasks:Tasks"}
    with pytest.raises(ValidationError, match="verifier"):
        EnvPackageManifest.model_validate(raw)


@pytest.mark.parametrize(
    ("kind", "table_key"),
    [
        (PackageKind.PYTHON_WHEEL, "entrypoints"),
        (PackageKind.RELEASE_PAIR, "release"),
        (PackageKind.HARBOR, "harbor"),
        (PackageKind.CORPUS, "corpus"),
        (PackageKind.BUNDLE_V2, "bundle"),
    ],
)
def test_missing_kind_table_refused(kind: PackageKind, table_key: str) -> None:
    raw = _base_manifest_dict(kind)
    del raw[table_key]
    with pytest.raises(ValidationError):
        EnvPackageManifest.model_validate(raw)

    validator = jsonschema.Draft202012Validator(export_json_schema())
    assert list(validator.iter_errors(raw)), f"JSON Schema must reject missing {table_key}"


@pytest.mark.parametrize(
    ("kind", "extra_table", "extra_value"),
    [
        (PackageKind.PYTHON_WHEEL, "release", {"root": "."}),
        (PackageKind.PYTHON_WHEEL, "harbor", {"root": "tasks"}),
        (PackageKind.RELEASE_PAIR, "entrypoints", {
            "world": "pkg.w:W",
            "tasks": "pkg.t:T",
            "verifier": "pkg.v:V",
            "reference": "pkg.r:R",
        }),
        (PackageKind.HARBOR, "corpus", {"release": "release"}),
        (PackageKind.CORPUS, "bundle", {"root": "authoring"}),
        (PackageKind.BUNDLE_V2, "harbor", {"root": "tasks"}),
    ],
)
def test_mismatched_kind_table_refused(
    kind: PackageKind,
    extra_table: str,
    extra_value: dict[str, Any],
) -> None:
    raw = _base_manifest_dict(kind)
    raw[extra_table] = extra_value
    with pytest.raises(ValidationError):
        EnvPackageManifest.model_validate(raw)

    validator = jsonschema.Draft202012Validator(export_json_schema())
    assert list(validator.iter_errors(raw)), f"JSON Schema must reject extra {extra_table}"


@pytest.mark.parametrize("missing_entrypoint", ["world", "tasks", "verifier", "reference"])
def test_non_fork_python_wheel_requires_all_core_entrypoints(
    missing_entrypoint: str,
) -> None:
    raw = _base_manifest_dict(PackageKind.PYTHON_WHEEL)
    del raw["entrypoints"][missing_entrypoint]
    with pytest.raises(ValidationError):
        EnvPackageManifest.model_validate(raw)

    validator = jsonschema.Draft202012Validator(export_json_schema())
    assert list(validator.iter_errors(raw))


@pytest.mark.parametrize(
    "bad_entrypoint",
    [
        "fi.alk.evil:World",
        "fi:World",
        "parcel_desk.world",
        ":ParcelDesk",
        "parcel_desk.world:",
        "123bad.world:ParcelDesk",
        "parcel-desk.world:ParcelDesk",
    ],
)
def test_invalid_or_fi_namespace_entrypoints_refused(bad_entrypoint: str) -> None:
    raw = _base_manifest_dict(PackageKind.PYTHON_WHEEL)
    raw["entrypoints"]["world"] = bad_entrypoint
    with pytest.raises(ValidationError):
        EnvPackageManifest.model_validate(raw)


@pytest.mark.parametrize(
    ("forbidden_key", "forbidden_value"),
    [
        ("network", True),
        ("network", "allow"),
        ("gpu", True),
        ("gpu", "a100"),
        ("image", "python:3.12"),
        ("docker_image", "ubuntu:22.04"),
        ("base_image", "ghcr.io/example/img:latest"),
        ("runtime_kind", "env_package_world"),
        ("hosting", "hosted"),
        ("schema_id", MANIFEST_SCHEMA_ID),
        ("unknown_top_level", "surprise"),
    ],
)
def test_unknown_and_forbidden_top_level_keys_refused(
    forbidden_key: str,
    forbidden_value: Any,
) -> None:
    raw = _base_manifest_dict(PackageKind.PYTHON_WHEEL)
    raw[forbidden_key] = forbidden_value
    with pytest.raises(ValidationError):
        EnvPackageManifest.model_validate(raw)

    validator = jsonschema.Draft202012Validator(export_json_schema())
    assert list(validator.iter_errors(raw)), f"JSON Schema must reject {forbidden_key}"


@pytest.mark.parametrize(
    ("section", "extra_key", "extra_value"),
    [
        ("license", "hosting", "hosted"),
        ("license", "extra", "nope"),
        ("entrypoints", "network", True),
        ("splits", "gpu", 1),
        ("limits", "gpu", True),
        ("limits", "network", True),
        ("limits", "image", "python:3.12"),
        ("release", "runtime_kind", "sealed_release"),
        ("harbor", "image", "ubuntu:22.04"),
        ("corpus", "extra", "nope"),
        ("bundle", "extra", "nope"),
    ],
)
def test_unknown_nested_keys_refused(
    section: str,
    extra_key: str,
    extra_value: Any,
) -> None:
    kind_for_section = {
        "license": PackageKind.PYTHON_WHEEL,
        "entrypoints": PackageKind.PYTHON_WHEEL,
        "splits": PackageKind.PYTHON_WHEEL,
        "limits": PackageKind.PYTHON_WHEEL,
        "release": PackageKind.RELEASE_PAIR,
        "harbor": PackageKind.HARBOR,
        "corpus": PackageKind.CORPUS,
        "bundle": PackageKind.BUNDLE_V2,
    }[section]
    raw = _base_manifest_dict(kind_for_section)
    raw[section][extra_key] = extra_value
    with pytest.raises(ValidationError):
        EnvPackageManifest.model_validate(raw)

    validator = jsonschema.Draft202012Validator(export_json_schema())
    assert list(validator.iter_errors(raw))


@pytest.mark.parametrize(
    "bad_version",
    [
        "v1",
        "@v1",
        "v1.0.0",
        "1.0",
        "01.0.0",
        "latest",
        "1.0.0+build.1",
        "1.0.0-rc.1",
        "1000000.0.0",
    ],
)
def test_manifest_version_enforces_strict_semver_with_hint(bad_version: str) -> None:
    raw = _base_manifest_dict(PackageKind.PYTHON_WHEEL)
    raw["version"] = bad_version
    with pytest.raises(ValidationError) as exc_info:
        EnvPackageManifest.model_validate(raw)
    message = str(exc_info.value)
    assert "semver" in message.lower()
    assert "1.0.0" in message

    validator = jsonschema.Draft202012Validator(export_json_schema())
    assert list(validator.iter_errors(raw))


@pytest.mark.parametrize(
    "bad_name",
    [
        "acme/parcel-desk",
        "@acme/parcel-desk@1.0.0",
        "@a/parcel-desk",
        "@1acme/parcel-desk",
        "@acme/hr",
        "@acme/1desk",
        "@acme/clinic_scheduling",
        "@Acme/parcel-desk",
        "@@acme/parcel-desk",
    ],
)
def test_manifest_name_requires_canonical_unversioned_ref(bad_name: str) -> None:
    raw = _base_manifest_dict(PackageKind.PYTHON_WHEEL)
    raw["name"] = bad_name
    with pytest.raises(ValidationError):
        EnvPackageManifest.model_validate(raw)

    validator = jsonschema.Draft202012Validator(export_json_schema())
    assert list(validator.iter_errors(raw))


def test_manifest_accepts_two_char_handle() -> None:
    raw = _base_manifest_dict(PackageKind.PYTHON_WHEEL)
    raw["name"] = "@hr/parcel-desk"
    parsed = EnvPackageManifest.model_validate(raw)
    assert parsed.handle == "hr"
    assert parsed.package_name == "parcel-desk"
    jsonschema.Draft202012Validator(export_json_schema()).validate(raw)


def test_schema_and_api_constants_enforced() -> None:
    wrong_schema = _base_manifest_dict()
    wrong_schema["schema"] = "futureagi.env-package.v2"
    with pytest.raises(ValidationError):
        EnvPackageManifest.model_validate(wrong_schema)

    wrong_api = _base_manifest_dict()
    wrong_api["api"] = "2"
    with pytest.raises(ValidationError):
        EnvPackageManifest.model_validate(wrong_api)


def test_closed_enums_and_domain_length_invariant() -> None:
    # Platform EnvHubVersion.domain is CharField(max_length=32).
    for domain in EnvDomain:
        assert len(domain.value) <= 32, f"Domain {domain.value!r} exceeds 32 chars"

    assert {
        EnvDomain.OPERATIONS_SIMULATION,
        EnvDomain.CUSTOMER_SUPPORT,
        EnvDomain.CODING,
    }.issubset(set(EnvDomain))
    assert {
        EnvModality.TEXT,
        EnvModality.TOOL,
        EnvModality.TOOLS,
        EnvModality.CODE,
        EnvModality.BROWSER,
        EnvModality.VISION,
        EnvModality.IMAGE,
        EnvModality.AUDIO,
        EnvModality.SPEECH,
        EnvModality.DOCUMENT,
        EnvModality.COMPUTER_USE,
        EnvModality.SHELL,
    }.issubset(set(EnvModality))

    bad_domain = _base_manifest_dict()
    bad_domain["domain"] = "invented_domain"
    with pytest.raises(ValidationError):
        EnvPackageManifest.model_validate(bad_domain)

    bad_modality = _base_manifest_dict()
    bad_modality["modalities"] = ["text", "hologram"]
    with pytest.raises(ValidationError):
        EnvPackageManifest.model_validate(bad_modality)

    dup_modality = _base_manifest_dict()
    dup_modality["modalities"] = ["text", "text"]
    with pytest.raises(ValidationError):
        EnvPackageManifest.model_validate(dup_modality)

    empty_modality = _base_manifest_dict()
    empty_modality["modalities"] = []
    with pytest.raises(ValidationError):
        EnvPackageManifest.model_validate(empty_modality)

    bad_exposure = _base_manifest_dict()
    bad_exposure["answer_exposure"] = "secret"
    with pytest.raises(ValidationError):
        EnvPackageManifest.model_validate(bad_exposure)


def test_splits_limits_and_path_validation() -> None:
    eval_only = _base_manifest_dict(PackageKind.RELEASE_PAIR)
    eval_only["splits"] = {"train": 0, "test": 10}
    parsed = EnvPackageManifest.model_validate(eval_only)
    assert parsed.splits.train == 0
    assert parsed.splits.test == 10

    no_limits = _base_manifest_dict(PackageKind.RELEASE_PAIR)
    del no_limits["limits"]
    parsed_defaults = EnvPackageManifest.model_validate(no_limits)
    assert parsed_defaults.limits.max_turns == 20
    assert parsed_defaults.limits.call_timeout_seconds == 30
    assert parsed_defaults.limits.memory_mb == 1024

    zero_splits = _base_manifest_dict(PackageKind.RELEASE_PAIR)
    zero_splits["splits"] = {"train": 0, "test": 0}
    with pytest.raises(ValidationError):
        EnvPackageManifest.model_validate(zero_splits)

    traversal_withheld = _base_manifest_dict(PackageKind.RELEASE_PAIR)
    traversal_withheld["withheld"] = ["../secret/**"]
    with pytest.raises(ValidationError):
        EnvPackageManifest.model_validate(traversal_withheld)

    abs_root = _base_manifest_dict(PackageKind.RELEASE_PAIR)
    abs_root["release"] = {"root": "/etc"}
    with pytest.raises(ValidationError):
        EnvPackageManifest.model_validate(abs_root)


def test_load_manifest_from_file_dir_string_and_tomli_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parsed_from_str = load_manifest_toml(PYTHON_WHEEL_TOML)

    manifest_file = tmp_path / MANIFEST_FILENAME
    manifest_file.write_text(PYTHON_WHEEL_TOML, encoding="utf-8")

    parsed_from_file = load_manifest(manifest_file)
    parsed_from_dir = load_manifest(tmp_path)
    assert parsed_from_file == parsed_from_str
    assert parsed_from_dir == parsed_from_str

    with pytest.raises(FileNotFoundError):
        load_manifest(tmp_path / "missing" / MANIFEST_FILENAME)

    with pytest.raises(ManifestError):
        load_manifest_toml("this is = [not valid toml")

    # Verify Python 3.10 fallback path when stdlib tomllib is unavailable.
    real_toml = manifest_module._load_toml_module()
    calls: list[str] = []
    fake_tomli = types.ModuleType("tomli")

    class _FakeDecodeError(ValueError):
        pass

    def _fake_loads(text: str) -> dict[str, Any]:
        calls.append(text)
        try:
            return real_toml.loads(text)
        except Exception as exc:
            raise _FakeDecodeError(str(exc)) from exc

    fake_tomli.loads = _fake_loads  # type: ignore[attr-defined]
    fake_tomli.TOMLDecodeError = _FakeDecodeError  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "tomllib", None)
    monkeypatch.setitem(sys.modules, "tomli", fake_tomli)

    parsed_via_tomli = load_manifest(manifest_file)
    assert parsed_via_tomli == parsed_from_str
    assert len(calls) == 1

    with pytest.raises(ManifestError):
        load_manifest_toml("broken = [")


def _assert_all_objects_closed(node: Any, path: str = "$") -> None:
    if isinstance(node, dict):
        if node.get("type") == "object":
            assert node.get("additionalProperties") is False, (
                f"Schema object at {path} must forbid additionalProperties"
            )
        for key, value in node.items():
            _assert_all_objects_closed(value, f"{path}.{key}")
    elif isinstance(node, list):
        for index, item in enumerate(node):
            _assert_all_objects_closed(item, f"{path}[{index}]")


def test_committed_json_schema_has_no_drift_and_matches_pinned_sha256() -> None:
    assert SCHEMA_PATH.is_file(), f"Committed schema missing at {SCHEMA_PATH}"

    generated_dict = export_json_schema()
    jsonschema.Draft202012Validator.check_schema(generated_dict)
    _assert_all_objects_closed(generated_dict)

    # Verify closed enum definitions are preserved in the exported JSON schema.
    defs = generated_dict["$defs"]
    assert defs["PackageKind"]["enum"] == [item.value for item in PackageKind]
    assert defs["AnswerExposure"]["enum"] == [item.value for item in AnswerExposure]
    assert defs["EnvDomain"]["enum"] == [item.value for item in EnvDomain]
    assert defs["EnvModality"]["enum"] == [item.value for item in EnvModality]
    assert defs["ForkOverride"]["enum"] == [item.value for item in ForkOverride]

    expected_text = json.dumps(generated_dict, indent=2, sort_keys=True) + "\n"
    assert export_json_schema_json() == expected_text

    expected_bytes = expected_text.encode("utf-8")
    committed_bytes = SCHEMA_PATH.read_bytes()
    assert committed_bytes == expected_bytes, (
        "Committed alk-env.schema.json drifted from export_json_schema(); regenerate it."
    )

    actual_sha256 = hashlib.sha256(committed_bytes).hexdigest()
    assert schema_sha256() == actual_sha256
    assert actual_sha256 == PINNED_SCHEMA_SHA256


def test_envkit_init_exports_manifest_and_refs_without_coupling_licenses() -> None:
    expected_symbols = {
        "EnvPackageManifest",
        "EnvRef",
        "HANDLE_PATTERN",
        "HANDLE_RE",
        "NAME_PATTERN",
        "NAME_RE",
        "PackageKind",
        "export_json_schema",
        "load_manifest",
        "parse_ref",
        "parse_versioned_ref",
        "validate_handle",
        "validate_name",
    }
    assert expected_symbols.issubset(set(envkit.__all__))
    assert "LICENSE_TABLE" not in envkit.__all__
    assert "evaluate_licenses" not in envkit.__all__

    # Verify manifest objects are immutable so sealed digests cannot be mutated in place.
    parsed = load_manifest_toml(PYTHON_WHEEL_TOML)
    snapshot = copy.deepcopy(parsed.model_dump(mode="json"))
    with pytest.raises(ValidationError):
        parsed.title = "Mutated"  # type: ignore[misc]
    assert parsed.model_dump(mode="json") == snapshot
