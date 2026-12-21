from __future__ import annotations

import hashlib
import json
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from fi.alk.envkit.licenses import (
    LICENSE_TABLE,
    HostingPolicy,
    LicenseDecision,
    LicenseViolationError,
    evaluate_licenses,
    lookup_license,
    validate_fork_licenses,
)

VECTORS_PATH = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "fi"
    / "alk"
    / "envkit"
    / "env_license_vectors.json"
)
EXPECTED_VECTORS_SHA256 = (
    "58e0f1d994ad4c4d011ca64fd7aea5a41ebcebbc00f9406041cfa5698e3ae11c"
)


def _load_vectors_payload() -> dict[str, object]:
    return json.loads(VECTORS_PATH.read_text(encoding="utf-8"))


def _load_vectors() -> list[dict[str, object]]:
    payload = _load_vectors_payload()
    vectors = payload["vectors"]
    assert isinstance(vectors, list)
    return vectors


VECTORS = _load_vectors()


def _vector_id(vector: dict[str, object]) -> str:
    package = vector["package"]
    data = vector["data"]
    return f"{package!r}+{data!r}->{vector['hosting']}"


def test_vectors_file_byte_parity_sha256() -> None:
    digest = hashlib.sha256(VECTORS_PATH.read_bytes()).hexdigest()
    assert digest == EXPECTED_VECTORS_SHA256


def test_vectors_file_schema_and_count() -> None:
    payload = _load_vectors_payload()
    assert payload["schema"] == "futureagi.env-license-vectors.v1"
    assert len(VECTORS) == 25


@pytest.mark.parametrize("vector", VECTORS, ids=_vector_id)
def test_shared_license_vectors(vector: dict[str, object]) -> None:
    package_license = vector["package"]
    data_licenses = vector["data"]
    assert isinstance(package_license, str)
    assert isinstance(data_licenses, list)

    decision = evaluate_licenses(package_license, data_licenses)
    expected_hosting = HostingPolicy(vector["hosting"])

    assert decision.hosting is expected_hosting
    assert decision.notice_required is vector["notice_required"]
    assert decision.forks_keep_licence is vector["forks_keep_licence"]


def test_every_closed_table_spdx_identifier_has_vector_coverage() -> None:
    covered_identifiers: set[str] = set()
    for vector in VECTORS:
        package = vector["package"]
        data = vector["data"]
        assert isinstance(package, str)
        assert isinstance(data, list)
        covered_identifiers.add(package)
        covered_identifiers.update(data)

    missing_identifiers = set(LICENSE_TABLE) - covered_identifiers
    assert missing_identifiers == set()


@pytest.mark.parametrize(
    ("package_license", "data_licenses"),
    [
        ("CC-BY-ND-4.0", ()),
        ("MIT", ("CC-BY-ND-4.0",)),
        ("Apache-2.0", ("CC-BY-4.0", "CC-BY-ND-4.0")),
        ("LicenseRef-Proprietary", ("CC-BY-ND-4.0",)),
        ("CC-BY-NC-4.0", ("CC-BY-ND-4.0",)),
    ],
)
def test_cc_by_nd_is_refused_everywhere(
    package_license: str,
    data_licenses: tuple[str, ...],
) -> None:
    decision = evaluate_licenses(package_license, data_licenses)

    assert decision.hosting is HostingPolicy.REFUSED
    assert decision.notice_required is False
    assert decision.forks_keep_licence is False
    assert decision.allow_private_push is False
    assert decision.allow_public_push is False
    assert decision.allow_certify is False
    assert decision.allow_local is True
    assert decision.local_warning is True
    assert "CC-BY-ND-4.0" in decision.refused_licenses


@pytest.mark.parametrize(
    "invalid_spdx",
    [
        "UNVERIFIED",
        "NOASSERTION",
        "",
        " ",
        "\t\n",
        " MIT ",
        "mit",
        "apache-2.0",
        "GPL-3.0-only",
        "AGPL-3.0-only",
        "LGPL-2.1-only",
    ],
)
def test_unverified_noassertion_blank_and_unlisted_are_refused(
    invalid_spdx: str,
) -> None:
    package_decision = evaluate_licenses(invalid_spdx)
    assert package_decision.hosting is HostingPolicy.REFUSED
    assert package_decision.notice_required is False
    assert package_decision.forks_keep_licence is False
    assert package_decision.refused_licenses == (invalid_spdx,)

    data_decision = evaluate_licenses("MIT", (invalid_spdx,))
    assert data_decision.hosting is HostingPolicy.REFUSED
    assert data_decision.notice_required is False
    assert data_decision.forks_keep_licence is False
    assert data_decision.refused_licenses == (invalid_spdx,)


@pytest.mark.parametrize(
    ("package_license", "data_licenses", "expected_hosting", "expected_notice"),
    [
        ("MIT", ("CC-BY-4.0",), HostingPolicy.HOSTED, True),
        ("MIT", ("LicenseRef-Proprietary",), HostingPolicy.PRIVATE, True),
        ("LicenseRef-Proprietary", ("MIT",), HostingPolicy.PRIVATE, True),
        ("LicenseRef-Proprietary", (), HostingPolicy.PRIVATE, False),
        ("MIT", ("CC-BY-NC-4.0",), HostingPolicy.BYO_ONLY, True),
        ("LicenseRef-Proprietary", ("CC-BY-NC-4.0",), HostingPolicy.BYO_ONLY, True),
        ("CC-BY-NC-4.0", ("LicenseRef-Proprietary",), HostingPolicy.BYO_ONLY, True),
        ("CC-BY-NC-4.0", ("MIT",), HostingPolicy.BYO_ONLY, True),
        (
            "MIT",
            ("CC-BY-4.0", "LicenseRef-Proprietary", "CC-BY-NC-4.0"),
            HostingPolicy.BYO_ONLY,
            True,
        ),
        (
            "MIT",
            ("CC-BY-NC-4.0", "LicenseRef-Proprietary", "CC-BY-4.0"),
            HostingPolicy.BYO_ONLY,
            True,
        ),
        (
            "MIT",
            ("LicenseRef-Proprietary", "CC-BY-NC-4.0", "CC-BY-ND-4.0"),
            HostingPolicy.REFUSED,
            False,
        ),
        (
            "MIT",
            ("CC-BY-SA-4.0", "GPL-3.0-only"),
            HostingPolicy.REFUSED,
            False,
        ),
    ],
)
def test_strictest_hosting_precedence(
    package_license: str,
    data_licenses: tuple[str, ...],
    expected_hosting: HostingPolicy,
    expected_notice: bool,
) -> None:
    decision = evaluate_licenses(package_license, data_licenses)
    assert decision.hosting is expected_hosting
    assert decision.notice_required is expected_notice


@pytest.mark.parametrize(
    (
        "package_license",
        "data_licenses",
        "expected_hosting",
        "allow_local",
        "local_warning",
        "allow_certify",
        "allow_private_push",
        "allow_public_push",
    ),
    [
        ("Apache-2.0", (), HostingPolicy.HOSTED, True, False, True, True, True),
        ("MIT", ("CC-BY-SA-4.0",), HostingPolicy.HOSTED, True, False, True, True, True),
        (
            "LicenseRef-Proprietary",
            (),
            HostingPolicy.PRIVATE,
            True,
            False,
            True,
            True,
            False,
        ),
        (
            "MIT",
            ("CC-BY-NC-4.0",),
            HostingPolicy.BYO_ONLY,
            True,
            False,
            True,
            False,
            False,
        ),
        (
            "UNVERIFIED",
            (),
            HostingPolicy.REFUSED,
            True,
            True,
            False,
            False,
            False,
        ),
    ],
)
def test_capability_flags_by_hosting_policy(
    package_license: str,
    data_licenses: tuple[str, ...],
    expected_hosting: HostingPolicy,
    allow_local: bool,
    local_warning: bool,
    allow_certify: bool,
    allow_private_push: bool,
    allow_public_push: bool,
) -> None:
    decision = evaluate_licenses(package_license, data_licenses)

    assert decision.hosting is expected_hosting
    assert decision.allow_local is allow_local
    assert decision.local_warning is local_warning
    assert decision.allow_certify is allow_certify
    assert decision.allow_private_push is allow_private_push
    assert decision.allow_public_push is allow_public_push


@pytest.mark.parametrize(
    ("base_package", "base_data", "fork_package", "fork_data"),
    [
        ("CC-BY-SA-4.0", (), "MIT", ()),
        ("ODbL-1.0", (), "MIT", ()),
        ("CC-BY-SA-4.0", (), "Apache-2.0", ("CC-BY-SA-4.0",)),
        ("ODbL-1.0", (), "Apache-2.0", ("ODbL-1.0",)),
        ("MIT", ("CC-BY-SA-4.0",), "MIT", ()),
        ("MIT", ("CC-BY-SA-4.0",), "MIT", ("MIT",)),
        ("Apache-2.0", ("ODbL-1.0",), "MIT", ()),
        ("Apache-2.0", ("ODbL-1.0",), "MIT", ("CC-BY-4.0",)),
        ("MIT", ("CC-BY-4.0",), "MIT", ()),
        ("LicenseRef-Proprietary", (), "MIT", ()),
        ("CC-BY-NC-4.0", (), "MIT", ()),
        ("CC-BY-ND-4.0", (), "MIT", ()),
        ("UNVERIFIED", (), "MIT", ()),
        ("MIT", (), "GPL-3.0-only", ()),
        ("MIT", (), "MIT", ("UNVERIFIED",)),
    ],
)
def test_validate_fork_licenses_refuses_violations(
    base_package: str,
    base_data: tuple[str, ...],
    fork_package: str,
    fork_data: tuple[str, ...],
) -> None:
    with pytest.raises(LicenseViolationError):
        validate_fork_licenses(
            base_package_license=base_package,
            base_data_licenses=base_data,
            fork_package_license=fork_package,
            fork_data_licenses=fork_data,
        )


@pytest.mark.parametrize(
    (
        "base_package",
        "base_data",
        "fork_package",
        "fork_data",
        "expected_hosting",
        "expected_forks_keep_licence",
    ),
    [
        ("CC-BY-SA-4.0", (), "CC-BY-SA-4.0", (), HostingPolicy.HOSTED, True),
        ("ODbL-1.0", (), "ODbL-1.0", (), HostingPolicy.HOSTED, True),
        (
            "MIT",
            ("CC-BY-SA-4.0",),
            "MIT",
            ("CC-BY-SA-4.0",),
            HostingPolicy.HOSTED,
            True,
        ),
        (
            "MIT",
            ("CC-BY-SA-4.0",),
            "Apache-2.0",
            ("CC-BY-SA-4.0", "CC-BY-4.0"),
            HostingPolicy.HOSTED,
            True,
        ),
        (
            "Apache-2.0",
            ("ODbL-1.0",),
            "Apache-2.0",
            ("ODbL-1.0",),
            HostingPolicy.HOSTED,
            True,
        ),
        ("Apache-2.0", (), "MIT", (), HostingPolicy.HOSTED, False),
        (
            "Apache-2.0",
            (),
            "LicenseRef-Proprietary",
            (),
            HostingPolicy.PRIVATE,
            False,
        ),
        (
            "LicenseRef-Proprietary",
            (),
            "LicenseRef-Proprietary",
            ("CC-BY-4.0",),
            HostingPolicy.PRIVATE,
            False,
        ),
    ],
)
def test_validate_fork_licenses_allows_compliant_forks(
    base_package: str,
    base_data: tuple[str, ...],
    fork_package: str,
    fork_data: tuple[str, ...],
    expected_hosting: HostingPolicy,
    expected_forks_keep_licence: bool,
) -> None:
    decision = validate_fork_licenses(
        base_package_license=base_package,
        base_data_licenses=base_data,
        fork_package_license=fork_package,
        fork_data_licenses=fork_data,
    )
    assert isinstance(decision, LicenseDecision)
    assert decision.hosting is expected_hosting
    assert decision.forks_keep_licence is expected_forks_keep_licence


def test_lookup_license_and_immutability_and_type_guards() -> None:
    mit_rule = lookup_license("MIT")
    assert mit_rule.hosting is HostingPolicy.HOSTED
    assert mit_rule.notice_required is True
    assert mit_rule.forks_keep_licence is False

    unknown_rule = lookup_license("GPL-3.0-only")
    assert unknown_rule.hosting is HostingPolicy.REFUSED
    assert unknown_rule.notice_required is False
    assert unknown_rule.forks_keep_licence is False

    with pytest.raises(TypeError):
        LICENSE_TABLE["GPL-3.0-only"] = mit_rule  # type: ignore[index]

    decision = evaluate_licenses("MIT")
    with pytest.raises(FrozenInstanceError):
        decision.hosting = HostingPolicy.PRIVATE  # type: ignore[misc]

    with pytest.raises(TypeError):
        evaluate_licenses("MIT", "CC-BY-4.0")

    with pytest.raises(TypeError):
        evaluate_licenses(None)  # type: ignore[arg-type]

    with pytest.raises(TypeError):
        evaluate_licenses("MIT", [123])  # type: ignore[list-item]
