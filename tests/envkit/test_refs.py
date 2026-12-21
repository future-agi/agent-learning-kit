from __future__ import annotations

import pytest

from fi.alk.envkit import refs
from fi.alk.envkit.refs import (
    REF,
    SEMVER_RE,
    SLUG_RE,
    EnvRef,
    RefError,
    SemVer,
    format_ref,
    parse_ref,
    parse_semver,
    parse_versioned_ref,
    validate_slug,
)

# Shared vector table matching omega_hub.services.refs.REF (bare handle/name[@version],
# where envkit.refs additionally permits a single optional leading '@').
OMEGA_HUB_VALID_BARE_VECTORS: tuple[tuple[str, str, str, str | None], ...] = (
    ("futureagi/retail", "futureagi", "retail", None),
    ("futureagi/retail@1.0.0", "futureagi", "retail", "1.0.0"),
    ("futureagi/hr-operations@0.1.0", "futureagi", "hr-operations", "0.1.0"),
    ("futureagi/clinic-scheduling@2.3.4", "futureagi", "clinic-scheduling", "2.3.4"),
    ("acme/parcel-desk", "acme", "parcel-desk", None),
    ("acme/parcel-desk@1.0.0", "acme", "parcel-desk", "1.0.0"),
    ("acme/parcel-desk@1.0.0-rc.1", "acme", "parcel-desk", "1.0.0-rc.1"),
    ("acme/parcel-desk@1.0.0-alpha", "acme", "parcel-desk", "1.0.0-alpha"),
    ("acme/parcel-desk@1.0.0-alpha.1", "acme", "parcel-desk", "1.0.0-alpha.1"),
    ("acme/parcel-desk@1.0.0-0.3.7", "acme", "parcel-desk", "1.0.0-0.3.7"),
    ("acme/parcel-desk@1.0.0-x.7.z.92", "acme", "parcel-desk", "1.0.0-x.7.z.92"),
    ("acme/parcel-desk@0.0.0-alpha-1", "acme", "parcel-desk", "0.0.0-alpha-1"),
    ("acme/vault", "acme", "vault", None),
    ("acme/vault@1.0.0", "acme", "vault", "1.0.0"),
    ("acme/banking@1.1.0", "acme", "banking", "1.1.0"),
    ("abc/xyz", "abc", "xyz", None),
    ("a-1/b-2@0.0.1", "a-1", "b-2", "0.0.1"),
    ("123/456@10.20.30", "123", "456", "10.20.30"),
    (f"a{'b' * 38}c/d{'e' * 38}f", f"a{'b' * 38}c", f"d{'e' * 38}f", None),
)

OMEGA_HUB_INVALID_BARE_VECTORS: tuple[str, ...] = (
    "",
    "/",
    "acme",
    "acme/",
    "/parcel-desk",
    "acme/parcel/desk",
    "hr/retail",
    "futureagi/hr",
    "a/abc",
    "abc/a",
    f"a{'b' * 39}c/parcel-desk",
    f"acme/d{'e' * 39}f",
    "acme/clinic_scheduling",
    "my_org/parcel-desk",
    "acme/parcel.desk",
    "my.org/parcel-desk",
    "Acme/parcel-desk",
    "acme/Parcel-Desk",
    "-acme/parcel-desk",
    "acme-/parcel-desk",
    "acme/-parcel",
    "acme/parcel-",
    "acme/parcel-desk@",
    "acme/parcel-desk@@1.0.0",
    "acme/parcel-desk@1.0.0@2.0.0",
    "acme/parcel-desk@v1",
    "acme/parcel-desk@v1.0.0",
    "acme/parcel-desk@1.0",
    "acme/parcel-desk@1",
    "acme/parcel-desk@01.0.0",
    "acme/parcel-desk@1.02.0",
    "acme/parcel-desk@1.0.03",
    "acme/parcel-desk@1.0.0-01",
    "acme/parcel-desk@1.0.0-",
    "acme/parcel-desk@1.0.0+build.1",
    "acme/parcel-desk@latest",
    " acme/parcel-desk",
    "acme/parcel-desk ",
    "acme/parcel desk",
    "acmé/parcel-desk",
    "acme/parcel-desk@١.0.0",
)


@pytest.mark.parametrize(
    ("bare_spec", "expected_handle", "expected_name", "expected_version"),
    OMEGA_HUB_VALID_BARE_VECTORS,
)
def test_valid_ref_vectors_with_and_without_leading_at(
    bare_spec: str,
    expected_handle: str,
    expected_name: str,
    expected_version: str | None,
) -> None:
    for spec in (bare_spec, f"@{bare_spec}"):
        match = REF.fullmatch(spec)
        assert match is not None, f"REF should match {spec!r}"
        assert match.group("handle") == expected_handle
        assert match.group("name") == expected_name
        assert match.group("version") == expected_version

        parsed = parse_ref(spec)
        assert parsed == EnvRef(
            handle=expected_handle,
            name=expected_name,
            version=expected_version,
        )
        assert parsed.canonical == f"@{bare_spec}"
        assert parsed.bare == bare_spec
        assert parsed.unversioned == f"@{expected_handle}/{expected_name}"
        assert str(parsed) == f"@{bare_spec}"
        if expected_version is None:
            assert parsed.semver is None
        else:
            assert str(parsed.semver) == expected_version


@pytest.mark.parametrize("bare_spec", OMEGA_HUB_INVALID_BARE_VECTORS)
def test_invalid_ref_vectors_refused_with_and_without_leading_at(bare_spec: str) -> None:
    candidates = [bare_spec]
    if bare_spec:
        candidates.append(f"@{bare_spec}")
    for spec in candidates:
        assert REF.fullmatch(spec) is None, f"REF should reject {spec!r}"
        with pytest.raises(RefError):
            parse_ref(spec)


@pytest.mark.parametrize(
    "bad_at_spec",
    [
        "@",
        "@/",
        "@@acme/parcel-desk",
        "@@acme/parcel-desk@1.0.0",
        "@acme/parcel-desk@@1.0.0",
        "@acme/parcel-desk@@v1",
        " @acme/parcel-desk",
        "@acme/parcel-desk ",
    ],
)
def test_malformed_at_prefixes_refused(bad_at_spec: str) -> None:
    assert REF.fullmatch(bad_at_spec) is None
    with pytest.raises(RefError):
        parse_ref(bad_at_spec)


@pytest.mark.parametrize(
    ("bad_version", "expected_hint_fragment"),
    [
        ("v1", "1.0.0"),
        ("v1.0.0", "1.0.0"),
        ("V2.3.4", "2.3.4"),
        ("@v1", "1.0.0"),
        ("@1.0.0", "1.0.0"),
        ("1.0", "1.0.0"),
        ("1", "1.0.0"),
        ("01.0.0", "1.0.0"),
        ("1.02.0", "1.2.0"),
        ("1.0.03", "1.0.3"),
        ("1.0.0-01", "1.0.0"),
        ("latest", "1.0.0"),
        ("1.0.0+build.1", "1.0.0"),
    ],
)
def test_strict_semver_refusals_include_clear_hint(
    bad_version: str,
    expected_hint_fragment: str,
) -> None:
    assert SEMVER_RE.fullmatch(bad_version) is None
    with pytest.raises(RefError) as exc_info:
        parse_semver(bad_version)
    message = str(exc_info.value).lower()
    assert "semver" in message
    assert expected_hint_fragment in str(exc_info.value)


@pytest.mark.parametrize(
    "bad_ref",
    [
        "@acme/parcel-desk@v1",
        "acme/parcel-desk@v1",
        "@acme/parcel-desk@v1.0.0",
        "@acme/parcel-desk@1.0",
        "@acme/parcel-desk@01.0.0",
        "@acme/parcel-desk@latest",
    ],
)
def test_ref_with_invalid_version_surfaces_strict_semver_hint(bad_ref: str) -> None:
    with pytest.raises(RefError) as exc_info:
        parse_ref(bad_ref)
    message = str(exc_info.value)
    assert "semver" in message.lower()
    assert "1.0.0" in message


def test_semver_ordering_follows_semver_2_precedence() -> None:
    ordered = [
        "0.1.0",
        "1.0.0-alpha",
        "1.0.0-alpha.1",
        "1.0.0-alpha.beta",
        "1.0.0-beta",
        "1.0.0-beta.2",
        "1.0.0-beta.11",
        "1.0.0-rc.1",
        "1.0.0",
        "1.0.1",
        "1.1.0",
        "2.0.0",
    ]
    parsed = [parse_semver(version) for version in ordered]
    assert sorted(reversed(parsed)) == parsed
    for earlier, later in zip(parsed, parsed[1:]):
        assert earlier < later
        assert earlier <= later
        assert later > earlier
        assert later >= earlier
        assert earlier != later


def test_parse_versioned_ref_and_require_version() -> None:
    assert parse_versioned_ref("acme/banking@1.0.0") == ("acme", "banking", "1.0.0")
    assert parse_versioned_ref("@acme/banking@1.0.0") == ("acme", "banking", "1.0.0")
    assert parse_versioned_ref("acme/vault@1.0.0-rc.1") == ("acme", "vault", "1.0.0-rc.1")

    with pytest.raises(RefError):
        parse_versioned_ref("acme/banking")
    with pytest.raises(RefError):
        parse_versioned_ref("@acme/banking")
    with pytest.raises(RefError):
        parse_ref("acme/banking", require_version=True)
    with pytest.raises(RefError) as exc_info:
        parse_versioned_ref("acme/banking@v1")
    assert "1.0.0" in str(exc_info.value)
    assert issubclass(RefError, ValueError)


def test_format_ref_and_env_ref_validation() -> None:
    assert format_ref("acme", "parcel-desk") == "@acme/parcel-desk"
    assert format_ref("acme", "parcel-desk", "1.0.0") == "@acme/parcel-desk@1.0.0"
    assert (
        format_ref("acme", "parcel-desk", "1.0.0", with_at=False)
        == "acme/parcel-desk@1.0.0"
    )
    assert format_ref("acme", "parcel-desk", with_at=False) == "acme/parcel-desk"

    with pytest.raises(RefError):
        EnvRef(handle="hr", name="parcel-desk")
    with pytest.raises(RefError):
        EnvRef(handle="acme", name="clinic_scheduling")
    with pytest.raises(RefError):
        EnvRef(handle="acme", name="parcel-desk", version="v1")


def test_validate_slug_and_type_guards() -> None:
    assert validate_slug("acme", label="handle") == "acme"
    assert SLUG_RE.fullmatch("parcel-desk") is not None
    assert SLUG_RE.fullmatch("hr") is None

    with pytest.raises(RefError):
        validate_slug("hr", label="handle")
    with pytest.raises(RefError):
        validate_slug("clinic_scheduling", label="name")
    with pytest.raises(RefError):
        parse_ref(123)  # type: ignore[arg-type]
    with pytest.raises(RefError):
        parse_semver(123)  # type: ignore[arg-type]
    assert isinstance(parse_semver("1.2.3"), SemVer)
    assert hasattr(refs, "REF")
