from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final

__all__ = [
    "REF",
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
    "validate_slug",
]

SLUG_PATTERN: Final[str] = r"[a-z0-9][a-z0-9-]{1,38}[a-z0-9]"
SLUG_RE: Final[re.Pattern[str]] = re.compile(rf"^{SLUG_PATTERN}$", re.ASCII)

_PRERELEASE_IDENT: Final[str] = r"(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
SEMVER_PATTERN: Final[str] = (
    rf"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
    rf"(?:-{_PRERELEASE_IDENT}(?:\.{_PRERELEASE_IDENT})*)?"
)
SEMVER_RE: Final[re.Pattern[str]] = re.compile(rf"^{SEMVER_PATTERN}$", re.ASCII)

REF: Final[re.Pattern[str]] = re.compile(
    rf"^@?(?P<handle>{SLUG_PATTERN})/(?P<name>{SLUG_PATTERN})"
    rf"(?:@(?P<version>{SEMVER_PATTERN}))?$",
    re.ASCII,
)

_ASCII_NUMERIC_SEGMENT_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9]+$", re.ASCII)


class RefError(ValueError):
    """Raised when an environment reference, slug, or semver string is invalid."""


def _suggest_semver(raw: str) -> str:
    cleaned = raw.strip().lstrip("@").lstrip("vV").split("+", 1)[0]
    if SEMVER_RE.fullmatch(cleaned):
        return cleaned
    core = cleaned.split("-", 1)[0]
    parts = core.split(".")
    if 1 <= len(parts) <= 3 and all(
        _ASCII_NUMERIC_SEGMENT_RE.fullmatch(part) for part in parts
    ):
        normalized = [str(int(part)) for part in parts]
        while len(normalized) < 3:
            normalized.append("0")
        return ".".join(normalized)
    return "1.0.0"


def _has_leading_zero_segment(raw: str) -> bool:
    core, _, prerelease = raw.partition("-")
    core_parts = core.split(".")
    if len(core_parts) == 3 and all(
        _ASCII_NUMERIC_SEGMENT_RE.fullmatch(part) for part in core_parts
    ):
        if any(len(part) > 1 and part.startswith("0") for part in core_parts):
            return True
    if prerelease:
        for identifier in prerelease.split("."):
            if (
                _ASCII_NUMERIC_SEGMENT_RE.fullmatch(identifier)
                and len(identifier) > 1
                and identifier.startswith("0")
            ):
                return True
    return False


def _semver_error_message(raw: str) -> str:
    suggestion = _suggest_semver(raw)
    if not raw:
        return "Version must be a non-empty strict semver string (hint: use '1.0.0')."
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
    if _has_leading_zero_segment(raw):
        return (
            f"Invalid version {raw!r}: strict semver forbids leading zeros in numeric "
            f"identifiers (hint: use '{suggestion}')."
        )
    return (
        f"Invalid version {raw!r}: strict semver MAJOR.MINOR.PATCH is required "
        f"(hint: use '{suggestion}')."
    )


@dataclass(frozen=True)
class SemVer:
    major: int
    minor: int
    patch: int
    prerelease: str | None = None

    @property
    def canonical(self) -> str:
        base = f"{self.major}.{self.minor}.{self.patch}"
        if self.prerelease is None:
            return base
        return f"{base}-{self.prerelease}"

    def __str__(self) -> str:
        return self.canonical

    def _comparison_key(
        self,
    ) -> tuple[int, int, int, int, tuple[tuple[int, int | str], ...]]:
        if self.prerelease is None:
            return (self.major, self.minor, self.patch, 1, ())
        identifiers = tuple(
            (0, int(ident)) if _ASCII_NUMERIC_SEGMENT_RE.fullmatch(ident) else (1, ident)
            for ident in self.prerelease.split(".")
        )
        return (self.major, self.minor, self.patch, 0, identifiers)

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self._comparison_key() < other._comparison_key()

    def __le__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self._comparison_key() <= other._comparison_key()

    def __gt__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self._comparison_key() > other._comparison_key()

    def __ge__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self._comparison_key() >= other._comparison_key()


def parse_semver(version: str) -> SemVer:
    """Parse a strict SemVer 2.0.0 string (no leading 'v', leading zeros, or build metadata)."""
    if not isinstance(version, str):
        raise RefError("Version must be a strict semver string (hint: use '1.0.0').")
    if SEMVER_RE.fullmatch(version) is None:
        raise RefError(_semver_error_message(version))
    core, separator, prerelease = version.partition("-")
    major_text, minor_text, patch_text = core.split(".")
    return SemVer(
        major=int(major_text),
        minor=int(minor_text),
        patch=int(patch_text),
        prerelease=prerelease if separator else None,
    )


def validate_slug(value: str, *, label: str = "slug") -> str:
    """Validate a handle or package name (3..40 lowercase letters, digits, hyphens)."""
    if not isinstance(value, str):
        raise RefError(f"Invalid {label}: expected a string.")
    if SLUG_RE.fullmatch(value) is None:
        raise RefError(
            f"Invalid {label} {value!r}: expected 3 to 40 lowercase ASCII letters, "
            "digits, or hyphens, starting and ending with a letter or digit."
        )
    return value


@dataclass(frozen=True)
class EnvRef:
    handle: str
    name: str
    version: str | None = None

    def __post_init__(self) -> None:
        validate_slug(self.handle, label="handle")
        validate_slug(self.name, label="name")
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
    validate_slug(handle, label="handle")
    validate_slug(name, label="name")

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
