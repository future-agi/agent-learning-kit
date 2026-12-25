from __future__ import annotations

import re

import pytest

from fi.alk.envkit import refs
from fi.alk.envkit.refs import (
    HANDLE_PATTERN,
    HANDLE_RE,
    NAME_PATTERN,
    NAME_RE,
    REF,
    SEMVER_PATTERN,
    SEMVER_RE,
    SLUG_PATTERN,
    SLUG_RE,
    EnvRef,
    RefError,
    SemVer,
    format_ref,
    parse_ref,
    parse_semver,
    parse_versioned_ref,
    validate_handle,
    validate_name,
    validate_slug,
)

# Reference grammar copied from omega_hub.semver and omega_hub.services.refs.
OMEGA_HUB_SEMVER_PART = r"(0|[1-9][0-9]{0,5})"
OMEGA_HUB_SEMVER_PATTERN = (
    rf"{OMEGA_HUB_SEMVER_PART}\.{OMEGA_HUB_SEMVER_PART}\.{OMEGA_HUB_SEMVER_PART}"
)
OMEGA_HUB_SEMVER = re.compile(rf"^{OMEGA_HUB_SEMVER_PATTERN}\Z")
OMEGA_HUB_REF = re.compile(
    rf"^([a-z][a-z0-9-]{{1,38}})/([a-z][a-z0-9-]{{2,39}})(?:@({OMEGA_HUB_SEMVER_PATTERN}))?\Z"
)

# SemVer vectors copied from omega_hub/tests/test_semver.py.
OMEGA_HUB_STRICT_SEMVER: tuple[str, ...] = (
    "0.0.0",
    "1.0.0",
    "1.10.0",
    "10.20.30",
    "999999.0.1",
)
OMEGA_HUB_LOOSE_SEMVER: tuple[str, ...] = (
    "1.0.03",
    "01.0.9",
    "1.00.0",
    "1.0.0000001",
    "1000000.0.0",
    "1.0",
    "1.0.0-rc.1",
    "1.0.0\n",
    " 1.0.0",
    "v1.0.0",
)

OMEGA_HUB_VALID_BARE_VECTORS: tuple[tuple[str, str, str, str | None], ...] = (
    ("future-agi/first-agent", "future-agi", "first-agent", None),
    ("future-agi/first-agent@1.0.0", "future-agi", "first-agent", "1.0.0"),
    ("future-agi/first-agent@0.0.0", "future-agi", "first-agent", "0.0.0"),
    ("future-agi/first-agent@1.10.0", "future-agi", "first-agent", "1.10.0"),
    ("future-agi/first-agent@10.20.30", "future-agi", "first-agent", "10.20.30"),
    ("future-agi/first-agent@999999.0.1", "future-agi", "first-agent", "999999.0.1"),
    ("futureagi/retail", "futureagi", "retail", None),
    ("futureagi/retail@1.0.0", "futureagi", "retail", "1.0.0"),
    ("futureagi/hr-operations@0.1.0", "futureagi", "hr-operations", "0.1.0"),
    ("futureagi/clinic-scheduling@2.3.4", "futureagi", "clinic-scheduling", "2.3.4"),
    ("acme/parcel-desk", "acme", "parcel-desk", None),
    ("acme/parcel-desk@1.0.0", "acme", "parcel-desk", "1.0.0"),
    ("acme/vault", "acme", "vault", None),
    ("acme/vault@1.0.0", "acme", "vault", "1.0.0"),
    ("acme/banking@1.1.0", "acme", "banking", "1.1.0"),
    ("hr/retail", "hr", "retail", None),
    ("a0/abc@0.0.1", "a0", "abc", "0.0.1"),
    ("abc/xyz", "abc", "xyz", None),
    ("a-1/b-2@0.0.1", "a-1", "b-2", "0.0.1"),
    ("acme-/parcel-desk", "acme-", "parcel-desk", None),
    ("acme/parcel-", "acme", "parcel-", None),
    ("a-/ab-@1.2.3", "a-", "ab-", "1.2.3"),
    (f"a{'b' * 38}/parcel-desk", f"a{'b' * 38}", "parcel-desk", None),
    (f"acme/d{'e' * 39}", "acme", f"d{'e' * 39}", None),
    (
        f"a{'b' * 38}/d{'e' * 39}@999999.999999.999999",
        f"a{'b' * 38}",
        f"d{'e' * 39}",
        "999999.999999.999999",
    ),
)

OMEGA_HUB_INVALID_BARE_VECTORS: tuple[str, ...] = (
    "",
    "/",
    "acme",
    "acme/",
    "/parcel-desk",
    "acme/parcel/desk",
    "a/abc",
    "a/parcel-desk",
    "hr/ab",
    "futureagi/hr",
    "abc/a",
    f"a{'b' * 39}/parcel-desk",
    f"acme/d{'e' * 40}",
    "1acme/parcel-desk",
    "123/456@10.20.30",
    "acme/1desk",
    "acme/0ab",
    "-acme/parcel-desk",
    "acme/-parcel",
    "acme/clinic_scheduling",
    "my_org/parcel-desk",
    "acme/parcel.desk",
    "my.org/parcel-desk",
    "Acme/parcel-desk",
    "acme/Parcel-Desk",
    "acmé/parcel-desk",
    "acme/parcel-desk@١.0.0",
    "acme/parcel-desk\n",
    "acme/parcel-desk@1.0.0\n",
    "future-agi/first-agent@1.0.0\n",
    " acme/parcel-desk",
    "acme/parcel-desk ",
    "acme/parcel desk",
    "acme/parcel-desk@ 1.0.0",
    "future-agi/first-agent@1.0.03",
    "future-agi/first-agent@01.0.0",
    "future-agi/first-agent@01.0.9",
    "future-agi/first-agent@1.00.0",
    "future-agi/first-agent@1.0.0000001",
    "future-agi/first-agent@1000000.0.0",
    "future-agi/first-agent@1.0",
    "future-agi/first-agent@1.0.0-rc.1",
    "future-agi/first-agent@v1.0.0",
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
    "acme/parcel-desk@1.0.0-alpha",
    "acme/parcel-desk@1.0.0-01",
    "acme/parcel-desk@1.0.0-",
    "acme/parcel-desk@1.0.0+build.1",
    "acme/parcel-desk@latest",
)

ALL_BARE_PARITY_VECTORS: tuple[str, ...] = (
    tuple(bare for bare, _, _, _ in OMEGA_HUB_VALID_BARE_VECTORS)
    + OMEGA_HUB_INVALID_BARE_VECTORS
)


@pytest.mark.parametrize("bare_spec", ALL_BARE_PARITY_VECTORS)
def test_exact_parity_with_omega_hub_ref(bare_spec: str) -> None:
    omega_matches = bool(OMEGA_HUB_REF.match(bare_spec))
    bare_matches = bool(REF.match(bare_spec))
    at_matches = bool(REF.match(f"@{bare_spec}"))

    assert bare_matches is omega_matches, f"REF parity mismatch for {bare_spec!r}"
    assert at_matches is omega_matches, f"@REF parity mismatch for {bare_spec!r}"
    assert bool(REF.fullmatch(bare_spec)) is omega_matches
    assert bool(REF.fullmatch(f"@{bare_spec}")) is omega_matches

    for candidate in (bare_spec, f"@{bare_spec}"):
        if omega_matches:
            parsed = parse_ref(candidate)
            omega_match = OMEGA_HUB_REF.match(bare_spec)
            assert omega_match is not None
            assert (parsed.handle, parsed.name, parsed.version) == omega_match.groups()[:3]
        else:
            with pytest.raises(RefError):
                parse_ref(candidate)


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
    assert OMEGA_HUB_REF.match(bare_spec) is not None
    for spec in (bare_spec, f"@{bare_spec}"):
        match = REF.match(spec)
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
    assert OMEGA_HUB_REF.match(bare_spec) is None
    for spec in (bare_spec, f"@{bare_spec}"):
        assert REF.match(spec) is None, f"REF should reject {spec!r}"
        assert REF.fullmatch(spec) is None, f"REF.fullmatch should reject {spec!r}"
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
        "@acme/parcel-desk\n",
        "@acme/parcel-desk@1.0.0\n",
    ],
)
def test_malformed_at_prefixes_refused(bad_at_spec: str) -> None:
    assert REF.match(bad_at_spec) is None
    assert REF.fullmatch(bad_at_spec) is None
    with pytest.raises(RefError):
        parse_ref(bad_at_spec)


@pytest.mark.parametrize("version", OMEGA_HUB_STRICT_SEMVER)
def test_omega_hub_strict_semver_vectors_accepted(version: str) -> None:
    assert OMEGA_HUB_SEMVER.match(version) is not None
    assert SEMVER_RE.match(version) is not None
    assert SEMVER_RE.fullmatch(version) is not None

    parsed = parse_semver(version)
    assert parsed.canonical == version
    assert str(parsed) == version


@pytest.mark.parametrize("version", OMEGA_HUB_LOOSE_SEMVER)
def test_omega_hub_loose_semver_vectors_refused(version: str) -> None:
    assert OMEGA_HUB_SEMVER.match(version) is None
    assert SEMVER_RE.match(version) is None
    assert SEMVER_RE.fullmatch(version) is None

    with pytest.raises(RefError) as exc_info:
        parse_semver(version)
    assert "semver" in str(exc_info.value).lower()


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
        ("01.0.9", "1.0.9"),
        ("1.00.0", "1.0.0"),
        ("1.02.0", "1.2.0"),
        ("1.0.03", "1.0.3"),
        ("1.0.0000001", "1.0.1"),
        ("1000000.0.0", "1.0.0"),
        ("1.0.0-rc.1", "1.0.0"),
        ("1.0.0-01", "1.0.0"),
        ("1.0.0\n", "1.0.0"),
        (" 1.0.0", "1.0.0"),
        ("latest", "1.0.0"),
        ("1.0.0+build.1", "1.0.0"),
        ("", "1.0.0"),
    ],
)
def test_strict_semver_refusals_include_clear_hint(
    bad_version: str,
    expected_hint_fragment: str,
) -> None:
    assert SEMVER_RE.match(bad_version) is None
    assert SEMVER_RE.fullmatch(bad_version) is None
    with pytest.raises(RefError) as exc_info:
        parse_semver(bad_version)
    message = str(exc_info.value)
    assert "semver" in message.lower()
    assert expected_hint_fragment in message


@pytest.mark.parametrize(
    "bad_ref",
    [
        "@acme/parcel-desk@v1",
        "acme/parcel-desk@v1",
        "@acme/parcel-desk@v1.0.0",
        "@acme/parcel-desk@1.0",
        "@acme/parcel-desk@01.0.0",
        "@acme/parcel-desk@1.0.0-rc.1",
        "@acme/parcel-desk@1000000.0.0",
        "@acme/parcel-desk@latest",
    ],
)
def test_ref_with_invalid_version_surfaces_strict_semver_hint(bad_ref: str) -> None:
    with pytest.raises(RefError) as exc_info:
        parse_ref(bad_ref)
    message = str(exc_info.value)
    assert "semver" in message.lower()
    assert "1.0.0" in message


def test_semver_ordering_and_sort_keys() -> None:
    ordered = ["0.0.0", "0.1.0", "1.0.9", "1.0.10", "1.2.0", "10.0.0", "999999.0.1"]
    parsed = [parse_semver(version) for version in ordered]
    assert sorted(reversed(parsed)) == parsed

    keys = [version.semver_key for version in parsed]
    assert keys == sorted(keys)
    assert len(set(keys)) == len(ordered)
    assert parse_semver("1.0.9").semver_key == "000001.000000.000009"
    assert parse_semver("999999.0.1").semver_key == "999999.000000.000001"

    for earlier, later in zip(parsed, parsed[1:]):
        assert earlier < later
        assert earlier <= later
        assert later > earlier
        assert later >= earlier
        assert earlier != later

    with pytest.raises(RefError):
        SemVer(major=1_000_000, minor=0, patch=0)
    with pytest.raises(RefError):
        SemVer(major=-1, minor=0, patch=0)


def test_parse_versioned_ref_and_require_version() -> None:
    assert parse_versioned_ref("acme/banking@1.0.0") == ("acme", "banking", "1.0.0")
    assert parse_versioned_ref("@acme/banking@1.0.0") == ("acme", "banking", "1.0.0")
    assert parse_versioned_ref("hr/vault@999999.0.1") == ("hr", "vault", "999999.0.1")

    with pytest.raises(RefError):
        parse_versioned_ref("acme/banking")
    with pytest.raises(RefError):
        parse_versioned_ref("@acme/banking")
    with pytest.raises(RefError):
        parse_ref("acme/banking", require_version=True)
    with pytest.raises(RefError):
        parse_versioned_ref("acme/vault@1.0.0-rc.1")
    with pytest.raises(RefError) as exc_info:
        parse_versioned_ref("acme/banking@v1")
    assert "1.0.0" in str(exc_info.value)
    assert issubclass(RefError, ValueError)


def test_format_ref_and_env_ref_validation() -> None:
    assert format_ref("acme", "parcel-desk") == "@acme/parcel-desk"
    assert format_ref("hr", "parcel-desk") == "@hr/parcel-desk"
    assert format_ref("acme", "parcel-desk", "1.0.0") == "@acme/parcel-desk@1.0.0"
    assert (
        format_ref("acme", "parcel-desk", "1.0.0", with_at=False)
        == "acme/parcel-desk@1.0.0"
    )
    assert format_ref("acme", "parcel-desk", with_at=False) == "acme/parcel-desk"

    with pytest.raises(RefError):
        EnvRef(handle="a", name="parcel-desk")
    with pytest.raises(RefError):
        EnvRef(handle="1acme", name="parcel-desk")
    with pytest.raises(RefError):
        EnvRef(handle="acme", name="hr")
    with pytest.raises(RefError):
        EnvRef(handle="acme", name="clinic_scheduling")
    with pytest.raises(RefError):
        EnvRef(handle="acme", name="parcel-desk", version="v1")
    with pytest.raises(RefError):
        EnvRef(handle="acme", name="parcel-desk", version="1.0.0-rc.1")


def test_handle_name_validators_and_aliases() -> None:
    assert HANDLE_RE.match("hr") is not None
    assert HANDLE_RE.match("hr\n") is None
    assert HANDLE_RE.match("a") is None
    assert HANDLE_RE.match("1a") is None
    assert HANDLE_RE.match(f"a{'b' * 38}") is not None
    assert HANDLE_RE.match(f"a{'b' * 39}") is None

    assert NAME_RE.match("abc") is not None
    assert NAME_RE.match("abc\n") is None
    assert NAME_RE.match("hr") is None
    assert NAME_RE.match("1ab") is None
    assert NAME_RE.match(f"a{'b' * 39}") is not None
    assert NAME_RE.match(f"a{'b' * 40}") is None

    assert validate_handle("hr") == "hr"
    assert validate_name("parcel-desk") == "parcel-desk"
    assert validate_slug("parcel-desk", label="name") == "parcel-desk"
    assert SLUG_PATTERN == NAME_PATTERN
    assert SLUG_RE is NAME_RE
    assert validate_slug is validate_name
    assert HANDLE_PATTERN == r"[a-z][a-z0-9-]{1,38}"
    assert NAME_PATTERN == r"[a-z][a-z0-9-]{2,39}"
    assert SEMVER_PATTERN == r"(?:0|[1-9][0-9]{0,5})\.(?:0|[1-9][0-9]{0,5})\.(?:0|[1-9][0-9]{0,5})"

    with pytest.raises(RefError):
        validate_handle("a")
    with pytest.raises(RefError):
        validate_handle("hr\n")
    with pytest.raises(RefError):
        validate_name("hr")
    with pytest.raises(RefError):
        validate_name("clinic_scheduling")
    with pytest.raises(RefError):
        validate_name("parcel-desk\n")
    with pytest.raises(RefError):
        parse_ref(123)  # type: ignore[arg-type]
    with pytest.raises(RefError):
        parse_semver(123)  # type: ignore[arg-type]
    assert isinstance(parse_semver("1.2.3"), SemVer)
    assert hasattr(refs, "REF")
