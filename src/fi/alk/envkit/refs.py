from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final

__all__ = [
    "HANDLE_PATTERN",
    "HANDLE_RE",
    "NAME_PATTERN",
    "NAME_RE",
    "REF",
    "SEMVER_PART_PATTERN",
    "SEMVER_PATTERN",
    "SEMVER_RE",
    "SLUG_PATTERN",
    "SLUG_RE",
    "EnvRef",
    "RefError",
    "SemVer",
    "format_ref",
    "parse_ref",
    "parse_semver",
    "parse_versioned_ref",
    "validate_handle",
    "validate_name",
    "validate_slug",
]

HANDLE_PATTERN: Final[str] = r"[a-z][a-z0-9-]{1,38}"
NAME_PATTERN: Final[str] = r"[a-z][a-z0-9-]{2,39}"
SEMVER_PART_PATTERN: Final[str] = r"(?:0|[1-9][0-9]{0,5})"
SEMVER_PATTERN: Final[str] = (
    rf"{SEMVER_PART_PATTERN}\.{SEMVER_PART_PATTERN}\.{SEMVER_PART_PATTERN}"
)

HANDLE_RE: Final[re.Pattern[str]] = re.compile(rf"^{HANDLE_PATTERN}\Z", re.ASCII)
NAME_RE: Final[re.Pattern[str]] = re.compile(rf"^{NAME_PATTERN}\Z", re.ASCII)
SEMVER_RE: Final[re.Pattern[str]] = re.compile(rf"^{SEMVER_PATTERN}\Z", re.ASCII)

REF: Final[re.Pattern[str]] = re.compile(
    rf"^@?(?P<handle>{HANDLE_PATTERN})/(?P<name>{NAME_PATTERN})"
    rf"(?:@(?P<version>{SEMVER_PATTERN}))?\Z",
    re.ASCII,
)

SLUG_PATTERN: Final[str] = NAME_PATTERN
SLUG_RE: Final[re.Pattern[str]] = NAME_RE

_MAX_SEMVER_PART: Final[int] = 999_999
_ASCII_NUMERIC_SEGMENT_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9]+\Z", re.ASCII)


class RefError(ValueError):
    """Raised when an environment reference, handle, name, or semver string is invalid."""


def _suggest_semver(raw: str) -> str:
    cleaned = raw.strip().lstrip("@").lstrip("vV").split("+", 1)[0].split("-", 1)[0]
    if SEMVER_RE.match(cleaned) is not None:
        return cleaned
    parts = cleaned.split(".")
    if 1 <= len(parts) <= 3 and all(
        _ASCII_NUMERIC_SEGMENT_RE.match(part) is not None for part in parts
    ):
        normalized = [str(int(part)) for part in parts]
        while len(normalized) < 3:
            normalized.append("0")
        candidate = ".".join(normalized)
        if SEMVER_RE.match(candidate) is not None:
            return candidate
    return "1.0.0"


def _has_leading_zero_segment(raw: str) -> bool:
    core_parts = raw.split(".")
    if len(core_parts) == 3 and all(
        _ASCII_NUMERIC_SEGMENT_RE.match(part) is not None for part in core_parts
    ):
        return any(len(part) > 1 and part.startswith("0") for part in core_parts)
    return False


def _has_oversized_segment(raw: str) -> bool:
    core_parts = raw.split(".")
    if len(core_parts) == 3 and all(
        _ASCII_NUMERIC_SEGMENT_RE.match(part) is not None for part in core_parts
    ):
        return any(int(part) > _MAX_SEMVER_PART for part in core_parts)
    return False


def _semver_error_message(raw: str) -> str:
    suggestion = _suggest_semver(raw)
    if not raw:
        return "Version must be a non-empty strict semver string (hint: use '1.0.0')."
    if raw != raw.strip():
        return (
            f"Invalid version {raw!r}: strict semver forbids leading or trailing "
            f"whitespace (hint: use '{suggestion}')."
        )
    if raw.startswith("@"):
        return (
            f"Invalid version {raw!r}: strict semver is required without a leading '@' "
            f"(hint: use '{suggestion}')."
        )
    if raw[0] in ("v", "V"):
        return (
            f"Invalid version {raw!r}: strict semver is required without a 'v' prefix "
            f"(hint: use '{suggestion}')."
        )
    if "+" in raw:
        return (
            f"Invalid version {raw!r}: strict semver build metadata ('+...') is not allowed "
            f"(hint: use '{suggestion}')."
        )
    if "-" in raw:
        return (
            f"Invalid version {raw!r}: strict semver prerelease suffixes ('-...') are not allowed "
            f"(hint: use '{suggestion}')."
        )
    if _has_leading_zero_segment(raw):
        return (
            f"Invalid version {raw!r}: strict semver forbids leading zeros in numeric "
            f"identifiers (hint: use '{suggestion}')."
        )
    if _has_oversized_segment(raw):
        return (
            f"Invalid version {raw!r}: strict semver parts must be at most 6 digits "
            f"(0..999999) (hint: use '{suggestion}')."
        )
    return (
        f"Invalid version {raw!r}: strict semver MAJOR.MINOR.PATCH is required "
        f"(hint: use '{suggestion}')."
    )


@dataclass(frozen=True, order=True)
class SemVer:
    major: int
    minor: int
    patch: int

    def __post_init__(self) -> None:
        for part_name, part_value in (
            ("major", self.major),
            ("minor", self.minor),
            ("patch", self.patch),
        ):
            if (
                isinstance(part_value, bool)
                or not isinstance(part_value, int)
                or not (0 <= part_value <= _MAX_SEMVER_PART)
            ):
                raise RefError(
                    f"Invalid semver {part_name} {part_value!r}: expected an integer "
                    "between 0 and 999999 (hint: use '1.0.0')."
                )

    @property
    def canonical(self) -> str:
        return f"{self.major}.{self.minor}.{self.patch}"

    @property
    def semver_key(self) -> str:
        return f"{self.major:06d}.{self.minor:06d}.{self.patch:06d}"

    def __str__(self) -> str:
        return self.canonical


def parse_semver(version: str) -> SemVer:
    """Parse a plain strict SemVer string (MAJOR.MINOR.PATCH, max 6 digits, no leading zeros)."""
    if not isinstance(version, str):
        raise RefError("Version must be a strict semver string (hint: use '1.0.0').")
    if SEMVER_RE.match(version) is None:
        raise RefError(_semver_error_message(version))
    major_text, minor_text, patch_text = version.split(".")
    return SemVer(
        major=int(major_text),
        minor=int(minor_text),
        patch=int(patch_text),
    )


def validate_handle(value: str, *, label: str = "handle") -> str:
    """Validate a publisher handle (2..39 lowercase ASCII letters, digits, or hyphens)."""
    if not isinstance(value, str):
        raise RefError(f"Invalid {label}: expected a string.")
    if HANDLE_RE.match(value) is None:
        raise RefError(
            f"Invalid {label} {value!r}: expected 2 to 39 lowercase ASCII letters, "
            "digits, or hyphens, starting with a lowercase letter."
        )
    return value


def validate_name(value: str, *, label: str = "name") -> str:
    """Validate a package name (3..40 lowercase ASCII letters, digits, or hyphens)."""
    if not isinstance(value, str):
        raise RefError(f"Invalid {label}: expected a string.")
    if NAME_RE.match(value) is None:
        raise RefError(
            f"Invalid {label} {value!r}: expected 3 to 40 lowercase ASCII letters, "
            "digits, or hyphens, starting with a lowercase letter."
        )
    return value


validate_slug = validate_name


@dataclass(frozen=True)
class EnvRef:
    handle: str
    name: str
    version: str | None = None

    def __post_init__(self) -> None:
        validate_handle(self.handle)
        validate_name(self.name)
        if self.version is not None:
            parse_semver(self.version)

    @property
    def unversioned(self) -> str:
        return f"@{self.handle}/{self.name}"

    @property
    def canonical(self) -> str:
        if self.version is None:
            return self.unversioned
        return f"@{self.handle}/{self.name}@{self.version}"

    @property
    def bare(self) -> str:
        if self.version is None:
            return f"{self.handle}/{self.name}"
        return f"{self.handle}/{self.name}@{self.version}"

    @property
    def semver(self) -> SemVer | None:
        if self.version is None:
            return None
        return parse_semver(self.version)

    def __str__(self) -> str:
        return self.canonical


def parse_ref(spec: str, *, require_version: bool = False) -> EnvRef:
    """Parse '@handle/name[@version]' (leading '@' optional) into a validated EnvRef."""
    if not isinstance(spec, str) or not spec:
        raise RefError("Reference must be a non-empty string in '@handle/name[@version]' form.")
    if spec != spec.strip():
        raise RefError(f"Invalid reference {spec!r}: leading or trailing whitespace is not allowed.")
    if spec.startswith("@@"):
        raise RefError(f"Invalid reference {spec!r}: expected at most one leading '@'.")

    body = spec[1:] if spec.startswith("@") else spec
    if body.count("@") > 1:
        raise RefError(f"Invalid reference {spec!r}: unexpected extra '@'.")

    raw_version: str | None = None
    if "@" in body:
        target, raw_version = body.split("@", 1)
    else:
        target = body

    if target.count("/") != 1:
        raise RefError(
            f"Invalid reference {spec!r}: expected '@handle/name' or '@handle/name@version'."
        )
    handle, name = target.split("/", 1)
    validate_handle(handle)
    validate_name(name)

    if raw_version is not None:
        parse_semver(raw_version)
    elif require_version:
        raise RefError(
            f"Invalid reference {spec!r}: a strict semver version is required "
            f"(hint: use '@{handle}/{name}@1.0.0')."
        )

    return EnvRef(handle=handle, name=name, version=raw_version)


def parse_versioned_ref(spec: str) -> tuple[str, str, str]:
    """Parse '[@]handle/name@version' into (handle, name, version)."""
    parsed = parse_ref(spec, require_version=True)
    assert parsed.version is not None
    return parsed.handle, parsed.name, parsed.version


def format_ref(
    handle: str,
    name: str,
    version: str | None = None,
    *,
    with_at: bool = True,
) -> str:
    """Format a validated reference as '@handle/name[@version]' or bare 'handle/name[@version]'."""
    parsed = EnvRef(handle=handle, name=name, version=version)
    return parsed.canonical if with_at else parsed.bare
