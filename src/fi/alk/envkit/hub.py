"""Hub client for `alk env push` (private registry, wheel building, and folder registry)."""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from email.parser import BytesParser
from email.policy import default as email_default_policy
from enum import Enum
from pathlib import Path, PurePosixPath
from typing import Any, Final
from urllib.parse import urlsplit

import httpx
from pydantic import ValidationError

from fi.alk import _mode, release_registry
from fi.alk.harness import submit as harness_submit
from fi.alk.harness.backends.files import secret_text
from fi.alk.harness.public_material import SECRET_CONTENT_PATTERNS
from fi.alk.harness.submit_secrets import SecretPlan

from .certify import (
    EXIT_BAD_INPUT,
    EXIT_CERTIFIED,
    EXIT_REJECTED,
    EXIT_UNMEASURED,
    CertificationResult,
    CheckStatus,
    certify_package,
)
from .files import (
    SKIPPED_DIR_NAMES,
    STRIPPED_FILE_NAMES,
    FileSelection,
    FileSelectionError,
    SecretFileError,
    SymlinkError,
    UnmatchedEntrypointError,
    UnmatchedWithheldPatternError,
    _compile_glob,
    _declared_withheld_entrypoints,
    _is_always_withheld_path,
    _matches_entrypoint_module,
    select,
)
from .licenses import (
    LICENSE_TABLE,
    HostingPolicy,
    LicenseDecision,
    evaluate_licenses,
)
from .manifest import (
    MANIFEST_FILENAME,
    EnvPackageManifest,
    ManifestError,
    PackageKind,
    load_manifest,
)
from .package import (
    LOCK_FILENAME,
    MAX_ARCHIVE_MEMBERS,
    MAX_PYTHON_WHEEL_UNPACKED_BYTES,
    MAX_UPLOAD_ARCHIVE_BYTES,
    PACKAGE_ARCHIVE_FILENAME,
    PackageError,
    PackageIntegrityError,
    PackageSizeError,
    PackedPackage,
    pack,
    read_package,
)
from .refs import EnvRef, RefError, parse_ref

__all__ = [
    "DEPENDENCY_WHEELS_SUBDIR",
    "REQUIREMENTS_LOCK_FILENAME",
    "SUBMISSIONS_ENDPOINT",
    "WHEELS_DIRNAME",
    "HubCommand",
    "HubError",
    "PinnedRequirement",
    "PushResult",
    "PushVisibility",
    "SubmissionStatus",
    "WheelLicenseReport",
    "WheelLicenseStatus",
    "add_trust_argument",
    "dispatch_cli_subcommand",
    "inspect_wheel_license",
    "parse_requirements_lock",
    "push_package",
    "register_cli_subcommands",
    "validate_pure_python_wheel",
    "verify_execution_trust",
]

SUBMISSIONS_ENDPOINT: Final[str] = "/simulate/api/hub/submissions/"
REQUIREMENTS_LOCK_FILENAME: Final[str] = "requirements.lock"
WHEELS_DIRNAME: Final[str] = "wheels"
DEPENDENCY_WHEELS_SUBDIR: Final[str] = "wheels/deps"

_TRUST_DIGEST_RE: Final[re.Pattern[str]] = re.compile(r"^sha256:[0-9a-f]{64}\Z", re.ASCII)
_SUBMISSION_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_-]{1,128}\Z", re.ASCII)
_SHA256_HASH_FLAG_RE: Final[re.Pattern[str]] = re.compile(
    r"^--hash=sha256:([0-9a-f]{64})\Z", re.ASCII
)
_PINNED_SPEC_RE: Final[re.Pattern[str]] = re.compile(
    r"^([A-Za-z0-9][A-Za-z0-9._-]*)(?:==)([A-Za-z0-9][A-Za-z0-9.+!_-]*)\Z", re.ASCII
)
_NORMALIZE_DIST_RE: Final[re.Pattern[str]] = re.compile(r"[-_.]+")
_NATIVE_EXT_SUFFIXES: Final[tuple[str, ...]] = (".so", ".pyd", ".dylib", ".dll")
_SDIST_TAR_SUFFIXES: Final[tuple[str, ...]] = (".tar.gz", ".tgz", ".tar.bz2", ".tar.xz", ".tar")
_SDIST_ARCHIVE_SUFFIXES: Final[tuple[str, ...]] = (*_SDIST_TAR_SUFFIXES, ".zip")
_FIXED_ZIP_TIME: Final[tuple[int, int, int, int, int, int]] = (1980, 1, 1, 0, 0, 0)
_UNSPECIFIED_LICENSES: Final[frozenset[str]] = frozenset(
    {"", "UNKNOWN", "NOASSERTION", "NONE"}
)
_OSI_CLASSIFIER_SPDX: Final[dict[str, str]] = {
    "license :: osi approved :: apache software license": "Apache-2.0",
    "license :: osi approved :: mit license": "MIT",
    "license :: osi approved :: bsd license": "BSD-3-Clause",
    "license :: osi approved :: isc license (iscl)": "ISC",
    "license :: cc0 1.0 universal (cc0 1.0) public domain dedication": "CC0-1.0",
}
_WHEEL_BUILD_TIMEOUT_SECONDS: Final[float] = 300.0
_PIP_DOWNLOAD_TIMEOUT_SECONDS: Final[float] = 300.0


class HubCommand(str, Enum):
    PUSH = "push"


class PushVisibility(str, Enum):
    PRIVATE = "private"
    TEAM = "team"
    ORG = "org"
    PUBLIC = "public"


class SubmissionStatus(str, Enum):
    PENDING = "pending"
    CERTIFYING = "certifying"
    CERTIFIED = "certified"
    REJECTED = "rejected"


class WheelLicenseStatus(str, Enum):
    ALLOWED = "allowed"
    UNLISTED = "unlisted"
    REFUSED = "refused"


class HubError(RuntimeError):
    """Actionable Hub operation error carrying what happened and what to run next."""

    def __init__(
        self,
        what: str,
        next_step: str,
        *,
        exit_code: int = EXIT_BAD_INPUT,
        code: str = "",
        payload: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(what)
        self.what = what
        self.next_step = next_step
        self.exit_code = exit_code
        self.code = code
        self.payload = payload


class _HubHttpError(Exception):
    """Structured HTTP error compatible with ``fi.alk.harness.submit._platform_reason``."""

    def __init__(
        self,
        *,
        status_code: int,
        code: str | None = None,
        body: Any = None,
    ) -> None:
        super().__init__(f"HTTP {status_code}")
        self.status_code = status_code
        if code is not None:
            self.code = code
        if body is not None:
            self.body = body


@dataclass(frozen=True)
class PinnedRequirement:
    name: str
    normalized_name: str
    version: str
    sha256_hashes: tuple[str, ...]


@dataclass(frozen=True)
class WheelLicenseReport:
    wheel_name: str
    status: WheelLicenseStatus
    declared_license: str
    hosting: HostingPolicy | None = None
    warning: str | None = None


@dataclass(frozen=True)
class PushResult:
    status: str
    ref: str
    version: str
    visibility: str
    package_digest: str
    archive_sha256: str
    files_sent: tuple[str, ...]
    warnings: tuple[str, ...] = ()
    submission_id: str | None = None
    submission: Mapping[str, Any] | None = None
    release: Mapping[str, Any] | None = None
    local_certificate: Mapping[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        document: dict[str, Any] = {
            "status": self.status,
            "ref": self.ref,
            "version": self.version,
            "visibility": self.visibility,
            "package_digest": self.package_digest,
            "archive_sha256": self.archive_sha256,
            "files_sent": list(self.files_sent),
            "warnings": list(self.warnings),
        }
        if self.submission_id is not None:
            document["submission_id"] = self.submission_id
        if self.submission is not None:
            document["submission"] = dict(self.submission)
        if self.release is not None:
            document["release"] = dict(self.release)
        if self.local_certificate is not None:
            document["local_certificate"] = dict(self.local_certificate)
        return document


def _normalize_dist_name(name: str) -> str:
    return _NORMALIZE_DIST_RE.sub("_", name.strip().lower())


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _format_byte_size(byte_count: int) -> str:
    if byte_count < 1024:
        return f"{byte_count} B"
    if byte_count < 1024 * 1024:
        return f"{byte_count / 1024:.1f} KiB"
    return f"{byte_count / (1024 * 1024):.2f} MiB"


def _validate_safe_zip_member(raw_path: str) -> str:
    if not raw_path or any(ord(char) < 32 for char in raw_path):
        raise HubError(
            f"unsafe archive member path {raw_path!r}.",
            "rebuild the package without control characters or absolute paths.",
            exit_code=EXIT_BAD_INPUT,
            code="package_unsafe_path",
        )
    if raw_path.startswith("/") or "\\" in raw_path:
        raise HubError(
            f"unsafe archive member path {raw_path!r}.",
            "rebuild the package with relative POSIX paths only.",
            exit_code=EXIT_BAD_INPUT,
            code="package_unsafe_path",
        )
    cleaned = raw_path.rstrip("/")
    if not cleaned:
        raise HubError(
            f"unsafe archive member path {raw_path!r}.",
            "rebuild the package with valid relative paths.",
            exit_code=EXIT_BAD_INPUT,
            code="package_unsafe_path",
        )
    parsed = PurePosixPath(cleaned)
    if parsed.is_absolute() or not parsed.parts or ".." in parsed.parts:
        raise HubError(
            f"path-traversal entry {raw_path!r} is not allowed in package archives.",
            "remove path-traversal entries and try again.",
            exit_code=EXIT_BAD_INPUT,
            code="package_unsafe_path",
        )
    return parsed.as_posix()


def _is_zip_symlink(info: zipfile.ZipInfo) -> bool:
    return stat.S_ISLNK(info.external_attr >> 16)


def _is_loopback_url(url: str) -> bool:
    try:
        hostname = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    return hostname in {"127.0.0.1", "localhost", "::1"}


def _resolve_base_url(
    base_url: str | None,
    environ: Mapping[str, str],
) -> str:
    resolved = (
        base_url
        or environ.get("HARNESS_PLATFORM_URL")
        or environ.get("FI_BASE_URL")
        or "https://api.futureagi.com"
    ).strip()
    parsed = urlsplit(resolved)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise HubError(
            f"invalid platform base URL {resolved!r}.",
            "set HARNESS_PLATFORM_URL or FI_BASE_URL to a valid http(s) URL.",
            exit_code=EXIT_BAD_INPUT,
            code="invalid_base_url",
        )
    return resolved.rstrip("/")


def _resolve_platform_keys(
    environ: Mapping[str, str],
) -> tuple[str, str]:
    excluded = {
        name.strip()
        for name in environ.get("ALK_REPOSITORY_ENV_NAMES", "").split(",")
        if name.strip()
    }
    api_key = next(
        (
            environ[name].strip()
            for name in _mode.PLATFORM_KEY_NAMES[::2]
            if name not in excluded and environ.get(name, "").strip()
        ),
        "",
    )
    secret_key = next(
        (
            environ[name].strip()
            for name in _mode.PLATFORM_KEY_NAMES[1::2]
            if name not in excluded and environ.get(name, "").strip()
        ),
        "",
    )
    if not api_key or not secret_key:
        raise HubError(
            "missing Future AGI platform credentials (FI_API_KEY and FI_SECRET_KEY).",
            "export FI_API_KEY and FI_SECRET_KEY (or publish locally with '--registry DIR').",
            exit_code=EXIT_BAD_INPUT,
            code="missing_credentials",
        )
    return api_key, secret_key


def _auth_secret_plan(api_key: str, secret_key: str) -> SecretPlan:
    return SecretPlan(
        values={"FI_API_KEY": api_key, "FI_SECRET_KEY": secret_key},
        files={},
        skipped=[],
    )


def _extract_error_from_response(response: httpx.Response) -> _HubHttpError:
    raw_body: Any = None
    code: str | None = None
    normalized_body: dict[str, Any] | None = None
    try:
        raw_body = response.json()
    except ValueError:
        raw_body = None

    if isinstance(raw_body, Mapping):
        error_block = raw_body.get("error")
        if isinstance(raw_body.get("code"), str):
            code = raw_body["code"]
        elif isinstance(error_block, Mapping) and isinstance(error_block.get("code"), str):
            code = error_block["code"]

        message: str | None = None
        if isinstance(raw_body.get("message"), str):
            message = raw_body["message"]
        elif isinstance(error_block, Mapping) and isinstance(error_block.get("message"), str):
            message = error_block["message"]
        elif isinstance(error_block, Mapping) and isinstance(error_block.get("detail"), str):
            message = error_block["detail"]
        elif isinstance(raw_body.get("detail"), str):
            message = raw_body["detail"]

        if message is not None:
            normalized_body = {"message": message}

    return _HubHttpError(
        status_code=response.status_code,
        code=code,
        body=normalized_body,
    )


# ---------------------------------------------------------------------------
# Execution trust hook (wired into test, certify, serve)
# ---------------------------------------------------------------------------


def add_trust_argument(parser: argparse.ArgumentParser) -> None:
    """Register ``--trust sha256:<hex>`` on execution subcommand parsers."""
    parser.add_argument(
        "--trust",
        default=None,
        metavar="sha256:<hex>",
        help="Trust a pulled package with this exact sha256:<hex> digest for non-interactive runs.",
    )


def verify_execution_trust(
    target_path: str | Path,
    *,
    trust: str | None = None,
) -> str | None:
    """Validate ``--trust`` syntax before running package code."""
    del target_path
    if trust is None:
        return None
    if not isinstance(trust, str) or _TRUST_DIGEST_RE.fullmatch(trust) is None:
        raise HubError(
            f"invalid --trust digest {trust!r}: expected 'sha256:<64 lowercase hex characters>'.",
            "pass the exact package digest as '--trust sha256:<hex>' or omit '--trust'.",
            exit_code=EXIT_BAD_INPUT,
            code="invalid_trust_digest",
        )
    return trust


# ---------------------------------------------------------------------------
# Requirements lock parsing, wheel validation, wheel building, and bundling
# ---------------------------------------------------------------------------


def parse_requirements_lock(lock_path: Path) -> tuple[PinnedRequirement, ...]:
    """Parse a hash-pinned ``requirements.lock`` file, refusing unpinned or unsafe entries."""
    try:
        raw_text = lock_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise HubError(
            f"could not read {REQUIREMENTS_LOCK_FILENAME}: {exc}",
            f"ensure {REQUIREMENTS_LOCK_FILENAME} is valid UTF-8 text.",
            exit_code=EXIT_BAD_INPUT,
            code="requirements_lock_invalid",
        ) from exc

    logical_lines: list[str] = []
    buffer = ""
    for raw_line in raw_text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            if buffer:
                logical_lines.append(buffer.strip())
                buffer = ""
            continue
        comment_stripped = raw_line.split("#", 1)[0].rstrip()
        if not comment_stripped.strip():
            continue
        if comment_stripped.endswith("\\"):
            buffer = f"{buffer} {comment_stripped[:-1].strip()}".strip()
        else:
            buffer = f"{buffer} {comment_stripped.strip()}".strip()
            logical_lines.append(buffer)
            buffer = ""
    if buffer:
        logical_lines.append(buffer.strip())

    requirements: list[PinnedRequirement] = []
    seen_names: set[str] = set()
    for line in logical_lines:
        tokens = line.split()
        if not tokens:
            continue
        spec_token = tokens[0]
        if spec_token.startswith("-") or "://" in spec_token or spec_token.startswith((".", "/")):
            raise HubError(
                f"unsupported option or direct reference in {REQUIREMENTS_LOCK_FILENAME}: {spec_token!r}.",
                f"list only exact 'package==version --hash=sha256:<hex>' entries in {REQUIREMENTS_LOCK_FILENAME}.",
                exit_code=EXIT_BAD_INPUT,
                code="requirements_lock_invalid",
            )
        spec_match = _PINNED_SPEC_RE.fullmatch(spec_token)
        if spec_match is None:
            raise HubError(
                f"unpinned requirement in {REQUIREMENTS_LOCK_FILENAME}: {spec_token!r}.",
                "pin every dependency to an exact version ('name==version') with '--hash=sha256:<hex>'.",
                exit_code=EXIT_BAD_INPUT,
                code="requirements_lock_invalid",
            )
        dist_name, dist_version = spec_match.group(1), spec_match.group(2)
        hashes: list[str] = []
        for flag in tokens[1:]:
            hash_match = _SHA256_HASH_FLAG_RE.fullmatch(flag)
            if hash_match is None:
                raise HubError(
                    f"invalid hash option in {REQUIREMENTS_LOCK_FILENAME} for {dist_name!r}: {flag!r}.",
                    "pin every dependency with '--hash=sha256:<64 lowercase hex characters>'.",
                    exit_code=EXIT_BAD_INPUT,
                    code="requirements_lock_invalid",
                )
            hashes.append(hash_match.group(1))
        if not hashes:
            raise HubError(
                f"missing '--hash=sha256:...' pin for {dist_name}=={dist_version} in {REQUIREMENTS_LOCK_FILENAME}.",
                f"add at least one '--hash=sha256:<hex>' entry for {dist_name}=={dist_version}.",
                exit_code=EXIT_BAD_INPUT,
                code="requirements_lock_invalid",
            )
        normalized = _normalize_dist_name(dist_name)
        if normalized in seen_names:
            raise HubError(
                f"duplicate dependency {dist_name!r} in {REQUIREMENTS_LOCK_FILENAME}.",
                f"keep one pinned entry per dependency in {REQUIREMENTS_LOCK_FILENAME}.",
                exit_code=EXIT_BAD_INPUT,
                code="requirements_lock_invalid",
            )
        seen_names.add(normalized)
        requirements.append(
            PinnedRequirement(
                name=dist_name,
                normalized_name=normalized,
                version=dist_version,
                sha256_hashes=tuple(dict.fromkeys(hashes)),
            )
        )
    return tuple(requirements)


def _parse_wheel_filename(filename: str) -> tuple[str, str]:
    if not filename.endswith(".whl"):
        raise HubError(
            f"expected a .whl file, got {filename!r}.",
            "provide pure-Python wheels only.",
            exit_code=EXIT_BAD_INPUT,
            code="wheel_not_supported",
        )
    stem = filename[:-4]
    parts = stem.split("-")
    if len(parts) < 5:
        raise HubError(
            f"invalid wheel filename {filename!r}.",
            "build a standard PEP 427 pure-Python wheel.",
            exit_code=EXIT_BAD_INPUT,
            code="wheel_not_supported",
        )
    dist_name = _normalize_dist_name(parts[0])
    version = parts[1]
    abi_tag = parts[-2]
    platform_tag = parts[-1]
    if abi_tag != "none" or platform_tag != "any":
        raise HubError(
            f"non-pure-Python wheel {filename!r} (tags {abi_tag}-{platform_tag}) is not supported.",
            "use pure-Python '-none-any.whl' wheels without native extensions.",
            exit_code=EXIT_BAD_INPUT,
            code="wheel_not_supported",
        )
    return dist_name, version


def validate_pure_python_wheel(
    wheel_path: Path,
    *,
    max_unpacked_bytes: int = MAX_PYTHON_WHEEL_UNPACKED_BYTES,
) -> int:
    """Verify a wheel is pure Python, safe, free of native code or ``fi/`` files, and return unpacked bytes."""
    _parse_wheel_filename(wheel_path.name)
    if not zipfile.is_zipfile(wheel_path):
        raise HubError(
            f"invalid wheel archive {wheel_path.name!r}.",
            "rebuild or re-download the wheel archive.",
            exit_code=EXIT_BAD_INPUT,
            code="wheel_not_supported",
        )

    uncompressed_total = 0
    wheel_meta_bytes: bytes | None = None
    seen_members: set[str] = set()
    with zipfile.ZipFile(wheel_path, mode="r") as archive:
        infos = archive.infolist()
        if len(infos) > MAX_ARCHIVE_MEMBERS:
            raise HubError(
                f"wheel {wheel_path.name!r} has {len(infos)} entries, exceeding limit ({MAX_ARCHIVE_MEMBERS}).",
                "reduce wheel file count and try again.",
                exit_code=EXIT_BAD_INPUT,
                code="package_too_large",
            )
        for info in infos:
            if _is_zip_symlink(info):
                raise HubError(
                    f"wheel {wheel_path.name!r} contains symlink {info.filename!r}.",
                    "remove symlinks from the wheel and try again.",
                    exit_code=EXIT_BAD_INPUT,
                    code="package_unsafe_path",
                )
            if info.is_dir():
                continue
            member_path = _validate_safe_zip_member(info.filename)
            if member_path in seen_members:
                raise HubError(
                    f"wheel {wheel_path.name!r} contains duplicate entry {member_path!r}.",
                    "rebuild the wheel without duplicate entries.",
                    exit_code=EXIT_BAD_INPUT,
                    code="wheel_not_supported",
                )
            seen_members.add(member_path)
            parts = PurePosixPath(member_path).parts
            if parts[0] == "fi":
                raise HubError(
                    f"wheel {wheel_path.name!r} installs into reserved 'fi' namespace ({member_path!r}).",
                    "move package modules out of the 'fi' namespace and try again.",
                    exit_code=EXIT_BAD_INPUT,
                    code="wheel_not_supported",
                )
            lowered = member_path.lower()
            if any(lowered.endswith(suffix) for suffix in _NATIVE_EXT_SUFFIXES):
                raise HubError(
                    f"wheel {wheel_path.name!r} contains native extension {member_path!r}.",
                    "only pure-Python wheels without native extensions are supported.",
                    exit_code=EXIT_BAD_INPUT,
                    code="wheel_not_supported",
                )
            with archive.open(info, mode="r") as member_stream:
                member_bytes = _read_bounded_bytes(
                    member_stream,
                    remaining_budget=max_unpacked_bytes - uncompressed_total,
                    limit_bytes=max_unpacked_bytes,
                    member_name=f"{wheel_path.name}:{member_path}",
                )
            uncompressed_total += len(member_bytes)
            if len(parts) == 2 and parts[0].endswith(".dist-info") and parts[1] == "WHEEL":
                wheel_meta_bytes = member_bytes

    if wheel_meta_bytes is None:
        raise HubError(
            f"wheel {wheel_path.name!r} is missing .dist-info/WHEEL metadata.",
            "rebuild the wheel with a standard PEP 427 builder.",
            exit_code=EXIT_BAD_INPUT,
            code="wheel_not_supported",
        )

    wheel_headers = BytesParser(policy=email_default_policy).parsebytes(wheel_meta_bytes)
    root_is_purelib = str(wheel_headers.get("Root-Is-Purelib") or "").strip().lower()
    if root_is_purelib != "true":
        raise HubError(
            f"wheel {wheel_path.name!r} declares Root-Is-Purelib={root_is_purelib or 'missing'!r}; "
            "only pure-Python wheels are supported.",
            "use a pure-Python wheel (Root-Is-Purelib: true).",
            exit_code=EXIT_BAD_INPUT,
            code="wheel_not_supported",
        )
    return uncompressed_total


def inspect_wheel_license(wheel_path: Path) -> WheelLicenseReport:
    """Read wheel ``.dist-info/METADATA`` and classify its declared licence."""
    metadata_bytes: bytes | None = None
    with zipfile.ZipFile(wheel_path, mode="r") as archive:
        for info in archive.infolist():
            parts = PurePosixPath(info.filename).parts
            if len(parts) == 2 and parts[0].endswith(".dist-info") and parts[1] == "METADATA":
                metadata_bytes = archive.read(info)
                break

    if metadata_bytes is None:
        return WheelLicenseReport(
            wheel_name=wheel_path.name,
            status=WheelLicenseStatus.UNLISTED,
            declared_license="",
            warning=(
                f"bundled wheel {wheel_path.name!r} has no .dist-info/METADATA licence declaration"
            ),
        )

    headers = BytesParser(policy=email_default_policy).parsebytes(metadata_bytes)
    candidates: list[str] = []
    for field_name in ("License-Expression", "License"):
        raw_value = headers.get(field_name)
        if raw_value is not None:
            cleaned = " ".join(str(raw_value).split()).strip()
            if cleaned and cleaned.upper() not in _UNSPECIFIED_LICENSES:
                candidates.append(cleaned)

    for classifier in headers.get_all("Classifier", []):
        mapped = _OSI_CLASSIFIER_SPDX.get(str(classifier).strip().lower())
        if mapped:
            candidates.append(mapped)

    if not candidates:
        return WheelLicenseReport(
            wheel_name=wheel_path.name,
            status=WheelLicenseStatus.UNLISTED,
            declared_license="",
            warning=(
                f"bundled wheel {wheel_path.name!r} has missing or unspecified licence metadata"
            ),
        )

    for spdx in candidates:
        rule = LICENSE_TABLE.get(spdx)
        if rule is not None:
            if rule.hosting in (HostingPolicy.HOSTED, HostingPolicy.PRIVATE):
                return WheelLicenseReport(
                    wheel_name=wheel_path.name,
                    status=WheelLicenseStatus.ALLOWED,
                    declared_license=spdx,
                    hosting=rule.hosting,
                )
            return WheelLicenseReport(
                wheel_name=wheel_path.name,
                status=WheelLicenseStatus.REFUSED,
                declared_license=spdx,
                hosting=rule.hosting,
            )

    primary = candidates[0]
    return WheelLicenseReport(
        wheel_name=wheel_path.name,
        status=WheelLicenseStatus.UNLISTED,
        declared_license=primary,
        warning=(
            f"bundled wheel {wheel_path.name!r} declares unlisted licence {primary!r}"
        ),
    )


def _download_wheels_with_pip(
    requirements_lock_path: Path,
    dest_dir: Path,
) -> list[Path]:
    command = [
        sys.executable,
        "-m",
        "pip",
        "download",
        "--only-binary",
        ":all:",
        "--require-hashes",
        "-r",
        str(requirements_lock_path),
        "-d",
        str(dest_dir),
    ]
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=False,
            timeout=_PIP_DOWNLOAD_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise HubError(
            f"failed to download hash-pinned wheels with pip: {exc}",
            "ensure pip is installed or pass '--wheelhouse DIR' for offline wheels.",
            exit_code=EXIT_BAD_INPUT,
            code="dependency_download_failed",
        ) from exc
    if completed.returncode != 0:
        detail = " ".join((completed.stderr or completed.stdout).split())[:300]
        raise HubError(
            f"pip download failed for {REQUIREMENTS_LOCK_FILENAME}: {detail or f'exit {completed.returncode}'}",
            "verify requirements.lock hashes and network access, or pass '--wheelhouse DIR'.",
            exit_code=EXIT_BAD_INPUT,
            code="dependency_download_failed",
        )
    return sorted(dest_dir.glob("*"))


def _resolve_wheels_from_wheelhouse(
    requirements: Sequence[PinnedRequirement],
    wheelhouse_dir: Path,
    dest_dir: Path,
) -> list[Path]:
    resolved_house = wheelhouse_dir.expanduser().resolve()
    if not resolved_house.is_dir():
        raise HubError(
            f"wheelhouse directory not found: {wheelhouse_dir}",
            "pass an existing directory containing pure-Python .whl files to '--wheelhouse DIR'.",
            exit_code=EXIT_BAD_INPUT,
            code="wheelhouse_not_found",
        )

    candidates_by_key: dict[tuple[str, str], list[tuple[Path, str]]] = {}
    for wheel_file in sorted(resolved_house.glob("*.whl")):
        if not wheel_file.is_file() or wheel_file.is_symlink():
            continue
        stem_parts = wheel_file.name[:-4].split("-")
        if len(stem_parts) < 5:
            continue
        key = (_normalize_dist_name(stem_parts[0]), stem_parts[1])
        candidates_by_key.setdefault(key, []).append(
            (wheel_file, _sha256_bytes(wheel_file.read_bytes()))
        )

    copied: list[Path] = []
    for requirement in requirements:
        matches = candidates_by_key.get((requirement.normalized_name, requirement.version), [])
        chosen = next(
            (
                wheel_file
                for wheel_file, digest in matches
                if digest in requirement.sha256_hashes
            ),
            None,
        )
        if chosen is None:
            if matches:
                raise HubError(
                    f"hash mismatch for {requirement.name}=={requirement.version} in wheelhouse {wheelhouse_dir}.",
                    f"update {REQUIREMENTS_LOCK_FILENAME} or place the exact hash-pinned wheel in {wheelhouse_dir}.",
                    exit_code=EXIT_BAD_INPUT,
                    code="dependency_hash_mismatch",
                )
            raise HubError(
                f"wheel for {requirement.name}=={requirement.version} not found in wheelhouse {wheelhouse_dir}.",
                f"add {requirement.name}=={requirement.version} wheel to {wheelhouse_dir}.",
                exit_code=EXIT_BAD_INPUT,
                code="dependency_missing",
            )
        target = dest_dir / chosen.name
        shutil.copyfile(chosen, target)
        copied.append(target)
    return copied


def _bundle_locked_dependencies(
    requirements_lock_path: Path,
    staged_dir: Path,
    *,
    wheelhouse: Path | None,
    wheel_downloader: Callable[[Path, Path], Sequence[Path]] | None,
    max_unpacked_bytes: int,
) -> tuple[list[Path], list[str]]:
    requirements = parse_requirements_lock(requirements_lock_path)
    if not requirements:
        return [], []

    with tempfile.TemporaryDirectory(prefix="alk-env-deps-") as deps_tmp:
        download_dir = Path(deps_tmp)
        if wheel_downloader is not None:
            raw_downloaded = list(wheel_downloader(requirements_lock_path, download_dir))
            if not raw_downloaded:
                raw_downloaded = sorted(download_dir.glob("*"))
        elif wheelhouse is not None:
            raw_downloaded = _resolve_wheels_from_wheelhouse(
                requirements, wheelhouse, download_dir
            )
        else:
            raw_downloaded = _download_wheels_with_pip(requirements_lock_path, download_dir)

        if not raw_downloaded:
            raise HubError(
                f"no wheels were downloaded for {REQUIREMENTS_LOCK_FILENAME}.",
                "check requirements.lock entries or pass '--wheelhouse DIR'.",
                exit_code=EXIT_BAD_INPUT,
                code="dependency_missing",
            )

        by_key: dict[tuple[str, str], PinnedRequirement] = {
            (req.normalized_name, req.version): req for req in requirements
        }
        matched_keys: set[tuple[str, str]] = set()
        bundled_paths: list[Path] = []
        warnings: list[str] = []

        deps_dest_dir = staged_dir / DEPENDENCY_WHEELS_SUBDIR
        deps_dest_dir.mkdir(parents=True, exist_ok=True)

        for candidate in sorted(raw_downloaded, key=lambda path: path.name):
            if not candidate.is_file() or candidate.is_symlink():
                raise HubError(
                    f"invalid downloaded dependency entry {candidate.name!r}.",
                    "ensure only regular pure-Python .whl files are downloaded.",
                    exit_code=EXIT_BAD_INPUT,
                    code="wheel_not_supported",
                )
            dist_name, dist_version = _parse_wheel_filename(candidate.name)
            requirement = by_key.get((dist_name, dist_version))
            if requirement is None:
                raise HubError(
                    f"downloaded wheel {candidate.name!r} is not pinned in {REQUIREMENTS_LOCK_FILENAME}.",
                    f"pin every transitive dependency in {REQUIREMENTS_LOCK_FILENAME} with '--hash=sha256:...'.",
                    exit_code=EXIT_BAD_INPUT,
                    code="dependency_unpinned",
                )
            actual_sha = _sha256_bytes(candidate.read_bytes())
            if actual_sha not in requirement.sha256_hashes:
                raise HubError(
                    f"sha256 hash mismatch for dependency wheel {candidate.name!r} "
                    f"(got {actual_sha}).",
                    f"verify the '--hash=sha256:...' pin for {requirement.name}=={requirement.version} "
                    f"in {REQUIREMENTS_LOCK_FILENAME}.",
                    exit_code=EXIT_BAD_INPUT,
                    code="dependency_hash_mismatch",
                )

            validate_pure_python_wheel(candidate, max_unpacked_bytes=max_unpacked_bytes)
            license_report = inspect_wheel_license(candidate)
            if license_report.status is WheelLicenseStatus.REFUSED:
                error_code = (
                    "license_byo_only"
                    if license_report.hosting is HostingPolicy.BYO_ONLY
                    else "license_unverified"
                )
                raise HubError(
                    f"bundled dependency wheel {candidate.name!r} has disallowed licence "
                    f"{license_report.declared_license!r} for push.",
                    "replace the dependency with a hosted-compatible pure-Python package.",
                    exit_code=EXIT_BAD_INPUT,
                    code=error_code,
                )
            if license_report.warning is not None:
                warnings.append(license_report.warning)

            matched_keys.add((dist_name, dist_version))
            dest_wheel = deps_dest_dir / candidate.name
            shutil.copyfile(candidate, dest_wheel)
            bundled_paths.append(dest_wheel)

        missing = [
            f"{req.name}=={req.version}"
            for req in requirements
            if (req.normalized_name, req.version) not in matched_keys
        ]
        if missing:
            raise HubError(
                f"missing wheel(s) for pinned requirement(s): {', '.join(missing)}.",
                "ensure every requirement in requirements.lock resolves to a pure-Python wheel.",
                exit_code=EXIT_BAD_INPUT,
                code="dependency_missing",
            )

    return bundled_paths, warnings


def _build_wheel_directly(
    source_root: Path,
    manifest: EnvPackageManifest,
    selection: FileSelection,
    out_dir: Path,
) -> Path:
    """Assemble a deterministic PEP 427 pure-Python wheel when no build config exists."""
    dist_name = _normalize_dist_name(manifest.package_name)
    wheel_name = f"{dist_name}-{manifest.version}-py3-none-any.whl"
    wheel_path = out_dir / wheel_name
    dist_info = f"{dist_name}-{manifest.version}.dist-info"

    entries: dict[str, bytes] = {}
    has_src_layout = any(
        decision.path.startswith("src/") for decision in selection.environment_files
    )
    for decision in selection.environment_files:
        rel_path = decision.path
        if rel_path in {MANIFEST_FILENAME, REQUIREMENTS_LOCK_FILENAME, "pyproject.toml"}:
            continue
        if rel_path.endswith(".whl"):
            continue
        target_path = rel_path[4:] if has_src_layout and rel_path.startswith("src/") else rel_path
        entries[target_path] = decision.source_path.read_bytes()

    metadata_text = "\n".join(
        [
            "Metadata-Version: 2.1",
            f"Name: {manifest.package_name}",
            f"Version: {manifest.version}",
            f"Summary: {manifest.summary}",
            f"License: {manifest.license.package}",
            "",
        ]
    )
    wheel_text = "\n".join(
        [
            "Wheel-Version: 1.0",
            "Generator: fi-alk-envkit",
            "Root-Is-Purelib: true",
            "Tag: py3-none-any",
            "",
        ]
    )
    entries[f"{dist_info}/METADATA"] = metadata_text.encode("utf-8")
    entries[f"{dist_info}/WHEEL"] = wheel_text.encode("utf-8")

    record_lines: list[str] = []
    for member_path, data in sorted(entries.items()):
        digest = (
            base64.urlsafe_b64encode(hashlib.sha256(data).digest())
            .rstrip(b"=")
            .decode("ascii")
        )
        record_lines.append(f"{member_path},sha256={digest},{len(data)}")
    record_path = f"{dist_info}/RECORD"
    record_lines.append(f"{record_path},,")
    entries[record_path] = ("\n".join(record_lines) + "\n").encode("utf-8")

    with zipfile.ZipFile(wheel_path, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
        for member_path, data in sorted(entries.items()):
            info = zipfile.ZipInfo(member_path, date_time=_FIXED_ZIP_TIME)
            archive.writestr(info, data)
    return wheel_path


def _copy_for_wheel_build(source_root: Path, dest_dir: Path) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    for current_dir, dirnames, filenames in os.walk(
        source_root, topdown=True, followlinks=False
    ):
        dirnames[:] = sorted(
            name for name in dirnames if name not in SKIPPED_DIR_NAMES
        )
        current_path = Path(current_dir)
        for filename in sorted(filenames):
            source_file = current_path / filename
            if source_file.is_symlink() or not source_file.is_file():
                continue
            rel = source_file.relative_to(source_root)
            if secret_text(rel.as_posix()):
                continue
            target_file = dest_dir / rel
            target_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source_file, target_file)


def _build_local_wheel(
    source_root: Path,
    manifest: EnvPackageManifest,
    selection: FileSelection,
    out_dir: Path,
    *,
    wheel_builder: Callable[[Path, Path], Path] | None,
) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    if wheel_builder is not None:
        built_path = Path(wheel_builder(source_root, out_dir))
        if not built_path.is_file():
            raise HubError(
                f"wheel builder did not produce a wheel file at {built_path}.",
                "fix the package build configuration and try again.",
                exit_code=EXIT_BAD_INPUT,
                code="wheel_build_failed",
            )
        return built_path

    has_pyproject = (source_root / "pyproject.toml").is_file()
    has_setup_py = (source_root / "setup.py").is_file()
    if not has_pyproject and not has_setup_py:
        return _build_wheel_directly(source_root, manifest, selection, out_dir)

    with tempfile.TemporaryDirectory(prefix="alk-wheel-build-") as build_tmp:
        build_copy = Path(build_tmp) / "source"
        _copy_for_wheel_build(source_root, build_copy)
        command = [
            sys.executable,
            "-m",
            "build",
            "--wheel",
            "--no-isolation",
            "--outdir",
            str(out_dir),
            str(build_copy),
        ]
        try:
            completed = subprocess.run(
                command,
                capture_output=True,
                text=True,
                check=False,
                timeout=_WHEEL_BUILD_TIMEOUT_SECONDS,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise HubError(
                f"local wheel build failed: {exc}",
                "install 'build' and your declared build backend, then re-run 'alk env push'.",
                exit_code=EXIT_BAD_INPUT,
                code="wheel_build_failed",
            ) from exc

        if completed.returncode != 0:
            detail = " ".join((completed.stderr or completed.stdout).split())[:300]
            hint = (
                "add a PEP 517 pyproject.toml (e.g. hatchling) or install setuptools and wheel."
                if has_setup_py and not has_pyproject
                else "check pyproject.toml and ensure the build backend is installed locally."
            )
            raise HubError(
                f"local wheel build failed: {detail or f'exit {completed.returncode}'}",
                hint,
                exit_code=EXIT_BAD_INPUT,
                code="wheel_build_failed",
            )

    built_wheels = sorted(out_dir.glob("*.whl"))
    if len(built_wheels) != 1:
        raise HubError(
            f"expected exactly one built wheel, found {len(built_wheels)}.",
            "ensure pyproject.toml builds a single pure-Python wheel.",
            exit_code=EXIT_BAD_INPUT,
            code="wheel_build_failed",
        )
    return built_wheels[0]


def _sanitize_built_wheel(
    built_wheel_path: Path,
    dest_wheel_path: Path,
    manifest: EnvPackageManifest,
    selection: FileSelection,
) -> None:
    """Write a deterministic pure-Python wheel with withheld and secret files stripped."""
    withheld_paths: set[str] = set()
    for decision in selection.withheld_files:
        withheld_paths.add(decision.path)
        for prefix in ("src/", "lib/"):
            if decision.path.startswith(prefix):
                withheld_paths.add(decision.path[len(prefix) :])

    compiled_withheld = tuple(_compile_glob(pattern) for pattern in manifest.withheld)
    withheld_entrypoints = _declared_withheld_entrypoints(manifest)

    def _is_excluded_member(member_path: str) -> bool:
        filename = PurePosixPath(member_path).name
        if filename in STRIPPED_FILE_NAMES or secret_text(member_path):
            return True
        if member_path in withheld_paths:
            return True
        if _is_always_withheld_path(member_path):
            return True
        for _field_name, _entrypoint, module_path in withheld_entrypoints:
            if _matches_entrypoint_module(member_path, module_path):
                return True
        for regex in compiled_withheld:
            if (
                regex.fullmatch(member_path) is not None
                or regex.fullmatch(f"src/{member_path}") is not None
                or regex.fullmatch(f"lib/{member_path}") is not None
            ):
                return True
        return False

    kept_entries: dict[str, bytes] = {}
    record_path: str | None = None
    dist_info_dir: str | None = None

    with zipfile.ZipFile(built_wheel_path, mode="r") as source_zip:
        for info in source_zip.infolist():
            if info.is_dir():
                continue
            member_path = _validate_safe_zip_member(info.filename)
            parts = PurePosixPath(member_path).parts
            if len(parts) == 2 and parts[0].endswith(".dist-info"):
                dist_info_dir = parts[0]
                if parts[1] == "RECORD":
                    record_path = member_path
                    continue
            if _is_excluded_member(member_path):
                continue
            data = source_zip.read(info)
            if any(pattern.search(data) for pattern in SECRET_CONTENT_PATTERNS):
                raise HubError(
                    f"secret material detected in built wheel member {member_path!r}.",
                    "remove secrets from package files before pushing.",
                    exit_code=EXIT_BAD_INPUT,
                    code="package_contains_secret",
                )
            kept_entries[member_path] = data

    if record_path is None and dist_info_dir is not None:
        record_path = f"{dist_info_dir}/RECORD"
    if record_path is not None:
        record_lines: list[str] = []
        for member_path, data in sorted(kept_entries.items()):
            digest = (
                base64.urlsafe_b64encode(hashlib.sha256(data).digest())
                .rstrip(b"=")
                .decode("ascii")
            )
            record_lines.append(f"{member_path},sha256={digest},{len(data)}")
        record_lines.append(f"{record_path},,")
        kept_entries[record_path] = ("\n".join(record_lines) + "\n").encode("utf-8")

    dest_wheel_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(
        dest_wheel_path, mode="w", compression=zipfile.ZIP_DEFLATED
    ) as dest_zip:
        for member_path, data in sorted(kept_entries.items()):
            info = zipfile.ZipInfo(member_path, date_time=_FIXED_ZIP_TIME)
            dest_zip.writestr(info, data)


# ---------------------------------------------------------------------------
# Input extraction (directory, packed archive, or sdist .tar.gz/.zip)
# ---------------------------------------------------------------------------


def _read_bounded_bytes(
    stream: Any,
    *,
    remaining_budget: int,
    limit_bytes: int,
    member_name: str,
) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = stream.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > remaining_budget:
            raise HubError(
                f"unpacked archive exceeds maximum size ({_format_byte_size(limit_bytes)}) "
                f"while extracting {member_name!r}.",
                "reduce unpacked package size and try again.",
                exit_code=EXIT_BAD_INPUT,
                code="package_too_large",
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _extract_sdist_archive(
    archive_path: Path,
    extract_dir: Path,
    *,
    max_archive_bytes: int,
) -> Path:
    archive_size = archive_path.stat().st_size
    if archive_size > max_archive_bytes:
        raise HubError(
            f"archive size ({_format_byte_size(archive_size)}) exceeds the "
            f"{_format_byte_size(max_archive_bytes)} upload limit.",
            "reduce package size below 200 MiB and try again.",
            exit_code=EXIT_BAD_INPUT,
            code="package_too_large",
        )

    lower_name = archive_path.name.lower()
    extract_dir.mkdir(parents=True, exist_ok=True)
    total_extracted = 0
    seen_members: set[str] = set()

    if lower_name.endswith(".zip"):
        if not zipfile.is_zipfile(archive_path):
            raise HubError(
                f"invalid zip archive: {archive_path}",
                "pass a valid source directory or sdist archive (.tar.gz or .zip).",
                exit_code=EXIT_BAD_INPUT,
                code="package_invalid",
            )
        with zipfile.ZipFile(archive_path, mode="r") as archive:
            infos = archive.infolist()
            if len(infos) > MAX_ARCHIVE_MEMBERS:
                raise HubError(
                    f"archive member count ({len(infos)}) exceeds limit ({MAX_ARCHIVE_MEMBERS}).",
                    "reduce file count in the archive and try again.",
                    exit_code=EXIT_BAD_INPUT,
                    code="package_too_large",
                )
            for info in infos:
                if _is_zip_symlink(info):
                    raise HubError(
                        f"refusing symlink entry {info.filename!r} in sdist archive.",
                        "remove symlinks from the source archive and try again.",
                        exit_code=EXIT_BAD_INPUT,
                        code="package_unsafe_path",
                    )
                if info.is_dir():
                    continue
                member_path = _validate_safe_zip_member(info.filename)
                if member_path in seen_members:
                    raise HubError(
                        f"sdist archive contains duplicate entry {member_path!r}.",
                        "recreate the source archive without duplicate paths.",
                        exit_code=EXIT_BAD_INPUT,
                        code="package_unsafe_path",
                    )
                seen_members.add(member_path)
                with archive.open(info, mode="r") as stream:
                    data = _read_bounded_bytes(
                        stream,
                        remaining_budget=max_archive_bytes - total_extracted,
                        limit_bytes=max_archive_bytes,
                        member_name=member_path,
                    )
                total_extracted += len(data)
                target = extract_dir / member_path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
    elif any(lower_name.endswith(suffix) for suffix in _SDIST_TAR_SUFFIXES):
        try:
            with tarfile.open(archive_path, mode="r:*") as archive:
                members = archive.getmembers()
                if len(members) > MAX_ARCHIVE_MEMBERS:
                    raise HubError(
                        f"archive member count ({len(members)}) exceeds limit ({MAX_ARCHIVE_MEMBERS}).",
                        "reduce file count in the archive and try again.",
                        exit_code=EXIT_BAD_INPUT,
                        code="package_too_large",
                    )
                for member in members:
                    if member.issym() or member.islnk() or member.isdev() or member.isfifo():
                        raise HubError(
                            f"refusing unsafe tar entry {member.name!r} in sdist archive.",
                            "remove symlinks, hardlinks, and special files from the archive.",
                            exit_code=EXIT_BAD_INPUT,
                            code="package_unsafe_path",
                        )
                    if member.isdir():
                        continue
                    if not member.isreg():
                        raise HubError(
                            f"unsupported tar entry type for {member.name!r}.",
                            "include regular files only in the source archive.",
                            exit_code=EXIT_BAD_INPUT,
                            code="package_unsafe_path",
                        )
                    member_path = _validate_safe_zip_member(member.name)
                    if member_path in seen_members:
                        raise HubError(
                            f"sdist archive contains duplicate entry {member_path!r}.",
                            "recreate the source archive without duplicate paths.",
                            exit_code=EXIT_BAD_INPUT,
                            code="package_unsafe_path",
                        )
                    seen_members.add(member_path)
                    extracted = archive.extractfile(member)
                    if extracted is None:
                        continue
                    with extracted:
                        data = _read_bounded_bytes(
                            extracted,
                            remaining_budget=max_archive_bytes - total_extracted,
                            limit_bytes=max_archive_bytes,
                            member_name=member_path,
                        )
                    total_extracted += len(data)
                    target = extract_dir / member_path
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(data)
        except HubError:
            raise
        except (tarfile.TarError, OSError) as exc:
            raise HubError(
                f"could not read source archive {archive_path}: {exc}",
                "pass a valid source directory or sdist archive (.tar.gz or .zip).",
                exit_code=EXIT_BAD_INPUT,
                code="package_invalid",
            ) from exc
    else:
        raise HubError(
            f"unsupported package input file {archive_path.name!r}.",
            "pass a package directory or an sdist archive (.tar.gz or .zip).",
            exit_code=EXIT_BAD_INPUT,
            code="package_invalid",
        )

    if (extract_dir / MANIFEST_FILENAME).is_file():
        return extract_dir
    top_entries = [entry for entry in sorted(extract_dir.iterdir()) if entry.is_dir()]
    if len(top_entries) == 1 and (top_entries[0] / MANIFEST_FILENAME).is_file():
        return top_entries[0]
    raise HubError(
        f"archive {archive_path.name!r} does not contain {MANIFEST_FILENAME} "
        "at its root or single top-level directory.",
        f"include {MANIFEST_FILENAME} at the package root and re-create the archive.",
        exit_code=EXIT_BAD_INPUT,
        code="manifest_missing",
    )


def _archive_has_package_lock(archive_path: Path) -> bool:
    if not archive_path.name.lower().endswith((".tar.gz", ".tgz")):
        return False
    try:
        with tarfile.open(archive_path, mode="r:gz") as archive:
            return LOCK_FILENAME in set(archive.getnames())
    except (tarfile.TarError, OSError):
        return False


def _materialize_input_source(
    source_path: Path,
    scratch: Path,
    *,
    max_archive_bytes: int,
) -> tuple[Path, bool]:
    """Return ``(source_root, from_packed_archive)`` for a directory, sdist, or packed archive."""
    if not source_path.exists():
        raise HubError(
            f"package path not found: {source_path}",
            "pass an existing package directory or sdist archive, or run 'alk env init <dir>'.",
            exit_code=EXIT_BAD_INPUT,
            code="package_not_found",
        )
    if source_path.is_dir():
        return source_path.resolve(), False

    if not source_path.is_file():
        raise HubError(
            f"package path must be a directory or archive file: {source_path}",
            "pass a package directory or sdist archive (.tar.gz or .zip).",
            exit_code=EXIT_BAD_INPUT,
            code="package_invalid",
        )

    if _archive_has_package_lock(source_path):
        try:
            loaded = read_package(source_path, max_archive_bytes=max_archive_bytes)
        except PackageSizeError as exc:
            raise HubError(
                str(exc),
                "reduce package size below limits and try again.",
                exit_code=EXIT_BAD_INPUT,
                code="package_too_large",
            ) from exc
        except (PackageIntegrityError, PackageError, SecretFileError) as exc:
            raise HubError(
                str(exc),
                "fix package integrity issues and re-pack before pushing.",
                exit_code=EXIT_BAD_INPUT,
                code="package_invalid",
            ) from exc
        unpacked_dir = scratch / "packed_input"
        unpacked_dir.mkdir(parents=True, exist_ok=True)
        for rel_path, content in loaded.files.items():
            target = unpacked_dir / rel_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        return unpacked_dir, True

    return (
        _extract_sdist_archive(
            source_path,
            scratch / "sdist_input",
            max_archive_bytes=max_archive_bytes,
        ),
        False,
    )


def _stage_package_for_push(
    source_root: Path,
    manifest: EnvPackageManifest,
    staged_dir: Path,
    *,
    wheelhouse: Path | None,
    wheel_builder: Callable[[Path, Path], Path] | None,
    wheel_downloader: Callable[[Path, Path], Sequence[Path]] | None,
    max_unpacked_bytes: int | None,
    max_archive_bytes: int,
) -> list[str]:
    """Build wheels, bundle hash-pinned dependencies, and verify unpacked size budgets."""
    try:
        selection = select(source_root, manifest)
    except SymlinkError as exc:
        raise HubError(
            str(exc),
            "remove symlinks from the package directory and try again.",
            exit_code=EXIT_BAD_INPUT,
            code="package_unsafe_path",
        ) from exc
    except SecretFileError as exc:
        raise HubError(
            str(exc),
            "remove secret material from the reported file and try again.",
            exit_code=EXIT_BAD_INPUT,
            code="package_contains_secret",
        ) from exc
    except (UnmatchedWithheldPatternError, UnmatchedEntrypointError, FileSelectionError) as exc:
        raise HubError(
            str(exc),
            "fix alk-env.toml withheld patterns or entrypoints and run 'alk env doctor'.",
            exit_code=EXIT_BAD_INPUT,
            code="manifest_invalid",
        ) from exc

    staged_dir.mkdir(parents=True, exist_ok=True)
    warnings: list[str] = []

    if manifest.kind is not PackageKind.PYTHON_WHEEL:
        for decision in selection.suite_files:
            dest = staged_dir / decision.path
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(decision.source_path, dest)
        return warnings

    unpacked_limit = (
        max_unpacked_bytes
        if max_unpacked_bytes is not None
        else MAX_PYTHON_WHEEL_UNPACKED_BYTES
    )

    existing_wheels: list[Path] = []
    for decision in selection.suite_files:
        name_lower = PurePosixPath(decision.path).name.lower()
        rel_lower = decision.path.lower()
        # Raw setup.py is replaced by the locally built pure-Python wheel.
        if name_lower == "setup.py":
            continue
        if any(rel_lower.endswith(suffix) for suffix in _SDIST_ARCHIVE_SUFFIXES):
            raise HubError(
                f"sdist archive {decision.path!r} cannot be bundled inside a python_wheel package.",
                "remove nested source archives from the package directory and try again.",
                exit_code=EXIT_BAD_INPUT,
                code="wheel_not_supported",
            )
        if any(rel_lower.endswith(suffix) for suffix in _NATIVE_EXT_SUFFIXES):
            raise HubError(
                f"native extension {decision.path!r} is not supported in python_wheel packages.",
                "remove native binaries and use pure Python only.",
                exit_code=EXIT_BAD_INPUT,
                code="wheel_not_supported",
            )
        dest = staged_dir / decision.path
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(decision.source_path, dest)
        if rel_lower.endswith(".whl"):
            existing_wheels.append(dest)

    has_build_config = (
        (source_root / "pyproject.toml").is_file()
        or (source_root / "setup.py").is_file()
    )
    if wheel_builder is not None or has_build_config or not existing_wheels:
        with tempfile.TemporaryDirectory(prefix="alk-wheel-out-") as wheel_out_tmp:
            built_wheel = _build_local_wheel(
                source_root,
                manifest,
                selection,
                Path(wheel_out_tmp),
                wheel_builder=wheel_builder,
            )
            validate_pure_python_wheel(built_wheel, max_unpacked_bytes=unpacked_limit)
            target_wheel = staged_dir / WHEELS_DIRNAME / built_wheel.name
            _sanitize_built_wheel(built_wheel, target_wheel, manifest, selection)
    else:
        for existing_wheel in existing_wheels:
            validate_pure_python_wheel(existing_wheel, max_unpacked_bytes=unpacked_limit)

    requirements_lock_path = source_root / REQUIREMENTS_LOCK_FILENAME
    if requirements_lock_path.is_file():
        bundled_deps_dir = source_root / DEPENDENCY_WHEELS_SUBDIR
        effective_wheelhouse = (
            wheelhouse
            if wheelhouse is not None
            else (
                bundled_deps_dir
                if wheel_downloader is None and bundled_deps_dir.is_dir()
                else None
            )
        )
        _, dep_warnings = _bundle_locked_dependencies(
            requirements_lock_path,
            staged_dir,
            wheelhouse=effective_wheelhouse,
            wheel_downloader=wheel_downloader,
            max_unpacked_bytes=unpacked_limit,
        )
        warnings.extend(dep_warnings)

    # Enforce the 64 MiB unpacked limit across all staged files plus uncompressed wheel contents.
    staged_selection = select(staged_dir, manifest)
    staged_bytes = sum(
        decision.size if decision.size is not None else decision.source_path.stat().st_size
        for decision in staged_selection.suite_files
    )
    wheel_uncompressed_bytes = 0
    for decision in staged_selection.suite_files:
        if decision.path.lower().endswith(".whl"):
            wheel_uncompressed_bytes += validate_pure_python_wheel(
                decision.source_path, max_unpacked_bytes=unpacked_limit
            )
    total_unpacked = staged_bytes + wheel_uncompressed_bytes
    if total_unpacked > unpacked_limit:
        raise HubError(
            f"unpacked python_wheel package size ({_format_byte_size(total_unpacked)}) "
            f"exceeds the {_format_byte_size(unpacked_limit)} limit (64 MiB cap including dependencies).",
            "reduce package or dependency wheel size and try again.",
            exit_code=EXIT_BAD_INPUT,
            code="package_too_large",
        )
    if staged_bytes > max_archive_bytes and total_unpacked > max_archive_bytes:
        raise HubError(
            f"package size exceeds the {_format_byte_size(max_archive_bytes)} limit.",
            "reduce package size below 200 MiB and try again.",
            exit_code=EXIT_BAD_INPUT,
            code="package_too_large",
        )
    return warnings


# ---------------------------------------------------------------------------
# Confirmation prompt and file listing
# ---------------------------------------------------------------------------


def _print_files_to_send(
    manifest: EnvPackageManifest,
    destination_label: str,
    file_entries: Sequence[tuple[str, int]],
    *,
    archive_size_bytes: int | None = None,
) -> None:
    total_bytes = (
        archive_size_bytes
        if archive_size_bytes is not None
        else sum(size for _, size in file_entries)
    )
    print(
        f"Files to send for {manifest.ref.canonical} "
        f"({destination_label}, {len(file_entries)} file(s), {_format_byte_size(total_bytes)}):",
        file=sys.stderr,
    )
    for rel_path, size in file_entries:
        print(f"  - {rel_path} ({_format_byte_size(size)})", file=sys.stderr)


def _confirm_push(
    manifest: EnvPackageManifest,
    destination_label: str,
    *,
    yes: bool,
    interactive: bool | None,
) -> None:
    if yes:
        return
    is_interactive = sys.stdin.isatty() if interactive is None else interactive
    if not is_interactive:
        raise HubError(
            "push requires confirmation before uploading files in non-interactive mode.",
            "review the file list above and re-run with '--yes'.",
            exit_code=EXIT_BAD_INPUT,
            code="confirmation_required",
        )
    try:
        answer = input(
            f"Push {manifest.ref.canonical} ({destination_label})? [y/N] "
        ).strip().lower()
    except EOFError:
        answer = ""
    if answer not in {"y", "yes"}:
        raise HubError(
            "push cancelled; nothing was uploaded.",
            "re-run 'alk env push' when ready to publish.",
            exit_code=EXIT_BAD_INPUT,
            code="push_cancelled",
        )


# ---------------------------------------------------------------------------
# Remote HTTP submission and _until_terminal polling adapter
# ---------------------------------------------------------------------------


class _SubmissionPollAdapter:
    """Adapter bridging ``GET /simulate/api/hub/submissions/{id}/`` to ``submit._until_terminal``."""

    def __init__(
        self,
        client: httpx.Client,
        base_url: str,
        headers: Mapping[str, str],
    ) -> None:
        self._client = client
        self._base_url = base_url
        self._headers = dict(headers)

    def get(self, submission_id: str) -> dict[str, Any]:
        url = f"{self._base_url}{SUBMISSIONS_ENDPOINT}{submission_id}/"
        response = self._client.get(url, headers=self._headers)
        if response.status_code < 200 or response.status_code >= 300:
            raise _extract_error_from_response(response)
        try:
            body = response.json()
        except ValueError as exc:
            raise _HubHttpError(status_code=response.status_code, code="invalid_response") from exc
        if not isinstance(body, Mapping):
            raise _HubHttpError(status_code=response.status_code, code="invalid_response")

        raw_state = str(body.get("certification_status") or "").strip().lower()
        try:
            parsed_status = SubmissionStatus(raw_state)
        except ValueError as exc:
            raise _HubHttpError(
                status_code=response.status_code,
                code="invalid_submission_status",
            ) from exc

        if parsed_status is SubmissionStatus.CERTIFIED:
            terminal_state = "completed"
        elif parsed_status is SubmissionStatus.REJECTED:
            terminal_state = "failed"
        else:
            terminal_state = "running"

        return {
            "status": {"state": terminal_state},
            "submission": dict(body),
        }


def _extract_hosted_rejection_reason(
    submission: Mapping[str, Any],
    secret_plan: SecretPlan,
) -> str:
    error_block = submission.get("error")
    if isinstance(error_block, Mapping):
        synthetic = _HubHttpError(
            status_code=400,
            code=error_block.get("code") if isinstance(error_block.get("code"), str) else None,
            body={"message": error_block.get("message") or error_block.get("detail")},
        )
        reason = harness_submit._platform_reason(synthetic, secret_plan)
        if reason:
            return reason.removesuffix(" (HTTP 400)")

    checks = submission.get("checks")
    if isinstance(checks, Sequence):
        for check in checks:
            if not isinstance(check, Mapping):
                continue
            if str(check.get("status") or "").lower() in {"failed", "unmeasured"}:
                synthetic = _HubHttpError(
                    status_code=400,
                    code=check.get("code") if isinstance(check.get("code"), str) else None,
                    body={"message": check.get("detail")},
                )
                reason = harness_submit._platform_reason(synthetic, secret_plan)
                if reason:
                    return reason.removesuffix(" (HTTP 400)")
    return "hosted certification rejected the package"


def _upload_and_wait_submission(
    *,
    packed: PackedPackage,
    manifest: EnvPackageManifest,
    visibility: PushVisibility,
    base_url: str,
    api_key: str,
    secret_key: str,
    files_sent: tuple[str, ...],
    warnings: tuple[str, ...],
    local_certificate: Mapping[str, Any],
) -> PushResult:
    secret_plan = _auth_secret_plan(api_key, secret_key)
    headers = {
        "X-Api-Key": api_key,
        "X-Secret-Key": secret_key,
        "Accept": "application/json",
    }
    archive_bytes = packed.archive_path.read_bytes()
    submissions_url = f"{base_url}{SUBMISSIONS_ENDPOINT}"
    timeout = httpx.Timeout(harness_submit.BUNDLE_UPLOAD_TIMEOUT, connect=30.0)

    try:
        with httpx.Client(
            timeout=timeout,
            trust_env=not _is_loopback_url(base_url),
        ) as client:
            response = client.post(
                submissions_url,
                headers=headers,
                data={
                    "visibility": visibility.value,
                    "ref": manifest.ref.canonical,
                    "package_digest": packed.package_digest,
                    "archive_sha256": packed.archive_sha256,
                },
                files={
                    "file": (
                        PACKAGE_ARCHIVE_FILENAME,
                        archive_bytes,
                        "application/gzip",
                    )
                },
            )
            if response.status_code == 404:
                raise HubError(
                    "private registry is not enabled for this deployment (HTTP 404).",
                    "ask your deployment administrator to enable ENV_HUB_PRIVATE_PUBLISH "
                    "or publish locally with '--registry DIR'.",
                    exit_code=EXIT_REJECTED,
                    code="feature_not_enabled",
                )
            if response.status_code < 200 or response.status_code >= 300:
                http_err = _extract_error_from_response(response)
                reason = harness_submit._platform_reason(http_err, secret_plan)
                detail = reason or f"HTTP {response.status_code}"
                next_step = (
                    "bump 'version' in alk-env.toml and re-run 'alk env push'."
                    if response.status_code == 409
                    else "fix the reported issue and re-run 'alk env push'."
                )
                raise HubError(
                    f"hub submission failed: {detail}",
                    next_step,
                    exit_code=EXIT_REJECTED,
                    code=getattr(http_err, "code", "") or f"http_{response.status_code}",
                )

            try:
                created = response.json()
            except ValueError as exc:
                raise HubError(
                    "hub submission returned malformed JSON.",
                    "verify HARNESS_PLATFORM_URL and try again.",
                    exit_code=EXIT_REJECTED,
                    code="invalid_response",
                ) from exc

            submission_id = created.get("id") if isinstance(created, Mapping) else None
            if not isinstance(submission_id, str) or _SUBMISSION_ID_RE.fullmatch(submission_id) is None:
                raise HubError(
                    "hub submission response did not include a valid submission id.",
                    "verify server compatibility and try again.",
                    exit_code=EXIT_REJECTED,
                    code="invalid_response",
                )

            adapter = _SubmissionPollAdapter(client, base_url, headers)
            terminal_document = asyncio.run(
                harness_submit._until_terminal(adapter, submission_id)
            )
    except HubError:
        raise
    except _HubHttpError as exc:
        reason = harness_submit._platform_reason(exc, secret_plan)
        raise HubError(
            f"hosted certification polling failed: {reason or f'HTTP {exc.status_code}'}",
            "check submission status on the platform and try again.",
            exit_code=EXIT_REJECTED,
            code=getattr(exc, "code", "") or f"http_{exc.status_code}",
        ) from None
    except httpx.HTTPError as exc:
        raise HubError(
            f"could not reach hub endpoint ({type(exc).__name__}).",
            "verify network connectivity and HARNESS_PLATFORM_URL, or use '--registry DIR'.",
            exit_code=EXIT_REJECTED,
            code="connection_error",
        ) from None

    if terminal_document is None:
        raise HubError(
            f"hosted certification timed out waiting for submission {submission_id}.",
            f"check submission status at {base_url}{SUBMISSIONS_ENDPOINT}{submission_id}/.",
            exit_code=EXIT_UNMEASURED,
            code="submission_timeout",
        )

    submission_body = terminal_document["submission"]
    terminal_state = terminal_document["status"]["state"]
    if terminal_state != "completed":
        reason = _extract_hosted_rejection_reason(submission_body, secret_plan)
        rejected_result = PushResult(
            status=SubmissionStatus.REJECTED.value,
            ref=manifest.ref.canonical,
            version=manifest.version,
            visibility=visibility.value,
            package_digest=packed.package_digest,
            archive_sha256=packed.archive_sha256,
            files_sent=files_sent,
            warnings=warnings,
            submission_id=submission_id,
            submission=submission_body,
            local_certificate=local_certificate,
        )
        raise HubError(
            f"hosted certification rejected {manifest.ref.canonical}: {reason}",
            "fix the reported certification checks, re-run 'alk env certify', and push again.",
            exit_code=EXIT_REJECTED,
            code="hosted_certification_rejected",
            payload=rejected_result.to_dict(),
        )

    return PushResult(
        status=SubmissionStatus.CERTIFIED.value,
        ref=manifest.ref.canonical,
        version=manifest.version,
        visibility=visibility.value,
        package_digest=packed.package_digest,
        archive_sha256=packed.archive_sha256,
        files_sent=files_sent,
        warnings=warnings,
        submission_id=submission_id,
        submission=submission_body,
        local_certificate=local_certificate,
    )


# ---------------------------------------------------------------------------
# Public push orchestration
# ---------------------------------------------------------------------------


def _verify_expected_ref(manifest: EnvPackageManifest, expected_ref: str | None) -> None:
    if expected_ref is None:
        return
    try:
        parsed_arg: EnvRef = parse_ref(expected_ref)
    except RefError as exc:
        raise HubError(
            f"invalid push reference {expected_ref!r}: {exc}",
            f"pass '{manifest.name}' or omit the reference argument.",
            exit_code=EXIT_BAD_INPUT,
            code="invalid_ref",
        ) from exc

    if parsed_arg.unversioned != manifest.name:
        raise HubError(
            f"push argument {expected_ref!r} differs from manifest name {manifest.name!r}; "
            "alk env push never overrides alk-env.toml.",
            f"update 'name' in {MANIFEST_FILENAME} or run 'alk env push {manifest.name}'.",
            exit_code=EXIT_BAD_INPUT,
            code="ref_mismatch",
        )
    if parsed_arg.version is not None and parsed_arg.version != manifest.version:
        raise HubError(
            f"push argument version {parsed_arg.version!r} differs from manifest version {manifest.version!r}.",
            f"update 'version' in {MANIFEST_FILENAME} or run 'alk env push {manifest.name}'.",
            exit_code=EXIT_BAD_INPUT,
            code="ref_mismatch",
        )


def _check_push_license(
    manifest: EnvPackageManifest,
    *,
    visibility: PushVisibility,
) -> LicenseDecision:
    decision = evaluate_licenses(
        manifest.license.package,
        [entry.spdx for entry in manifest.license.data],
    )
    if visibility is PushVisibility.PUBLIC:
        if not decision.allow_public_push:
            code = (
                "license_byo_only"
                if decision.hosting is HostingPolicy.BYO_ONLY
                else "license_unverified"
            )
            raise HubError(
                f"licence policy '{decision.hosting.value}' is not allowed for public push.",
                "use a hosted-compatible SPDX licence or push privately.",
                exit_code=EXIT_BAD_INPUT,
                code=code,
            )
        return decision

    if not decision.allow_private_push:
        if decision.hosting is HostingPolicy.BYO_ONLY:
            raise HubError(
                f"non-commercial (byo_only) licence cannot be pushed ({manifest.license.package!r}).",
                "keep non-commercial packages local or replace the licence with a hosted-compatible SPDX identifier.",
                exit_code=EXIT_BAD_INPUT,
                code="license_byo_only",
            )
        refused = ", ".join(decision.refused_licenses) or manifest.license.package
        raise HubError(
            f"refused or unverified licence(s) cannot be pushed: {refused}.",
            f"set a supported SPDX identifier in {MANIFEST_FILENAME} and run 'alk env doctor'.",
            exit_code=EXIT_BAD_INPUT,
            code="license_unverified",
        )
    return decision


def _local_cert_failure_detail(result: CertificationResult) -> str:
    failed_check = next(
        (
            check
            for check in result.checks
            if check.status in (CheckStatus.FAILED, CheckStatus.UNMEASURED)
        ),
        None,
    )
    if result.error_code and result.error_detail:
        return f"{result.error_code}: {result.error_detail}"
    if failed_check is not None:
        code_suffix = f" ({failed_check.code})" if failed_check.code else ""
        return f"check {failed_check.id.value} {failed_check.status.value}{code_suffix}: {failed_check.detail}"
    return result.error_detail or f"local certification ended with status '{result.status.value}'"


def push_package(
    source: str | Path = ".",
    *,
    expected_ref: str | None = None,
    yes: bool = False,
    local_only: bool = False,
    registry_dir: str | Path | None = None,
    visibility: PushVisibility = PushVisibility.PRIVATE,
    org: str | None = None,
    team: str | None = None,
    base: str | Path | None = None,
    base_url: str | None = None,
    wheelhouse: str | Path | None = None,
    interactive: bool | None = None,
    environ: Mapping[str, str] | None = None,
    max_archive_bytes: int = MAX_UPLOAD_ARCHIVE_BYTES,
    max_unpacked_bytes: int | None = None,
    wheel_builder: Callable[[Path, Path], Path] | None = None,
    wheel_downloader: Callable[[Path, Path], Sequence[Path]] | None = None,
) -> PushResult:
    """Build, certify locally, confirm, and publish an environment package privately or to a folder registry."""
    active_env = os.environ if environ is None else environ
    is_remote = registry_dir is None

    if is_remote:
        if visibility is not PushVisibility.PRIVATE:
            raise HubError(
                f"remote visibility {visibility.value!r} is not enabled for private push.",
                "push privately (default) or specify '--registry DIR' for folder-registry visibility.",
                exit_code=EXIT_BAD_INPUT,
                code="visibility_not_supported",
            )
        if local_only:
            raise HubError(
                "remote push is refused under --local-only.",
                "remove '--local-only' to upload to the Hub, or pass '--registry DIR' for a local folder registry.",
                exit_code=EXIT_BAD_INPUT,
                code="local_only",
            )
        if _mode.kill_switch_set(active_env):
            raise HubError(
                f"remote push is refused while {_mode.KILL_SWITCH} is off.",
                f"unset {_mode.KILL_SWITCH} to upload remotely, or pass '--registry DIR' for a local folder registry.",
                exit_code=EXIT_BAD_INPUT,
                code="telemetry_off",
            )

    source_path = Path(source).expanduser()
    base_path = Path(base).expanduser() if base is not None else None
    wheelhouse_path = Path(wheelhouse).expanduser() if wheelhouse is not None else None

    with tempfile.TemporaryDirectory(prefix="alk-env-push-") as push_tmp:
        scratch = Path(push_tmp)
        source_root, _ = _materialize_input_source(
            source_path,
            scratch,
            max_archive_bytes=max_archive_bytes,
        )

        manifest_path = source_root / MANIFEST_FILENAME
        if manifest_path.is_symlink() or not manifest_path.is_file():
            raise HubError(
                f"{MANIFEST_FILENAME} not found in {source_root}.",
                "run 'alk env init <dir>' or add alk-env.toml at the package root.",
                exit_code=EXIT_BAD_INPUT,
                code="manifest_missing",
            )
        try:
            manifest = load_manifest(manifest_path)
        except (ManifestError, ValidationError, OSError) as exc:
            raise HubError(
                f"invalid {MANIFEST_FILENAME}: {exc}",
                f"fix {MANIFEST_FILENAME} and run 'alk env doctor'.",
                exit_code=EXIT_BAD_INPUT,
                code="manifest_invalid",
            ) from exc

        _verify_expected_ref(manifest, expected_ref)
        license_decision = _check_push_license(manifest, visibility=visibility)

        staged_dir = scratch / "staged"
        warnings = _stage_package_for_push(
            source_root,
            manifest,
            staged_dir,
            wheelhouse=wheelhouse_path,
            wheel_builder=wheel_builder,
            wheel_downloader=wheel_downloader,
            max_unpacked_bytes=max_unpacked_bytes,
            max_archive_bytes=max_archive_bytes,
        )

        # Certify the exact staged package locally before asking to upload or publish.
        cert_result = certify_package(
            staged_dir,
            output_dir=scratch / "local_cert",
            base=base_path,
            environ=active_env,
        )
        if cert_result.exit_code != EXIT_CERTIFIED:
            detail = _local_cert_failure_detail(cert_result)
            raise HubError(
                f"refusing push because local certification failed: {detail}",
                "fix the failing checks and verify with 'alk env certify' before pushing.",
                exit_code=cert_result.exit_code,
                code=cert_result.error_code or "local_certification_failed",
                payload=cert_result.certificate,
            )

        effective_unpacked_limit = (
            max_unpacked_bytes
            if max_unpacked_bytes is not None
            else (
                MAX_PYTHON_WHEEL_UNPACKED_BYTES
                if manifest.kind is PackageKind.PYTHON_WHEEL
                else MAX_UPLOAD_ARCHIVE_BYTES
            )
        )
        try:
            packed = pack(
                staged_dir,
                scratch / "packed",
                manifest=manifest,
                include_environment_archive=False,
                max_unpacked_bytes=effective_unpacked_limit,
                max_archive_bytes=max_archive_bytes,
            )
        except PackageSizeError as exc:
            raise HubError(
                str(exc),
                "reduce package size below the 200 MiB archive / 64 MiB python_wheel limits.",
                exit_code=EXIT_BAD_INPUT,
                code="package_too_large",
            ) from exc
        except (PackageError, FileSelectionError) as exc:
            raise HubError(
                f"failed to pack package archive: {exc}",
                "run 'alk env doctor' and 'alk env certify' to diagnose the package.",
                exit_code=EXIT_BAD_INPUT,
                code="package_invalid",
            ) from exc

        for warning_text in warnings:
            print(f"warning: {warning_text}", file=sys.stderr)

        if not is_remote:
            assert registry_dir is not None
            registry_files = [
                (
                    decision.path,
                    decision.size
                    if decision.size is not None
                    else decision.source_path.stat().st_size,
                )
                for decision in packed.selection.environment_files
            ]
            destination_label = f"folder registry {Path(registry_dir).expanduser()}"
            _print_files_to_send(manifest, destination_label, registry_files)
            _confirm_push(
                manifest,
                destination_label,
                yes=yes,
                interactive=interactive,
            )
            try:
                release_manifest = release_registry.publish_environment_release(
                    staged_dir,
                    owner=manifest.handle,
                    name=manifest.package_name,
                    version=manifest.version,
                    registry_dir=registry_dir,
                    visibility=visibility.value,
                    org=org,
                    team=team,
                    metadata={
                        "package_digest": packed.package_digest,
                        "kind": manifest.kind.value,
                        "hosting": license_decision.hosting.value,
                    },
                )
            except FileExistsError as exc:
                raise HubError(
                    str(exc),
                    f"bump 'version' in {MANIFEST_FILENAME} and push again.",
                    exit_code=EXIT_BAD_INPUT,
                    code="version_exists",
                ) from exc
            except (ValueError, OSError, FileSelectionError) as exc:
                raise HubError(
                    f"folder-registry publish failed: {exc}",
                    "check '--registry', '--visibility', and package contents.",
                    exit_code=EXIT_BAD_INPUT,
                    code="registry_publish_failed",
                ) from exc

            return PushResult(
                status="published",
                ref=manifest.ref.canonical,
                version=manifest.version,
                visibility=visibility.value,
                package_digest=packed.package_digest,
                archive_sha256=f"sha256:{release_manifest['sha256']}",
                files_sent=tuple(path for path, _ in registry_files),
                warnings=tuple(warnings),
                release=release_manifest,
                local_certificate=cert_result.certificate,
            )

        resolved_base_url = _resolve_base_url(base_url, active_env)
        api_key, secret_key = _resolve_platform_keys(active_env)

        archive_entries = sorted(
            [
                *((record.path, record.size) for record in packed.lock.files),
                (LOCK_FILENAME, packed.lock_path.stat().st_size),
            ],
            key=lambda item: item[0],
        )
        destination_label = f"{visibility.value} -> {resolved_base_url}"
        _print_files_to_send(
            manifest,
            destination_label,
            archive_entries,
            archive_size_bytes=packed.archive_path.stat().st_size,
        )
        _confirm_push(
            manifest,
            destination_label,
            yes=yes,
            interactive=interactive,
        )

        return _upload_and_wait_submission(
            packed=packed,
            manifest=manifest,
            visibility=visibility,
            base_url=resolved_base_url,
            api_key=api_key,
            secret_key=secret_key,
            files_sent=tuple(path for path, _ in archive_entries),
            warnings=tuple(warnings),
            local_certificate=cert_result.certificate,
        )


# ---------------------------------------------------------------------------
# CLI subcommand registration & dispatch hooks
# ---------------------------------------------------------------------------


def _resolve_push_targets(targets: Sequence[str]) -> tuple[str | None, str]:
    if not targets:
        return None, "."
    if len(targets) == 1:
        only = targets[0]
        if only.startswith("@"):
            return only, "."
        return None, only
    if len(targets) == 2:
        first, second = targets
        if first.startswith("@") and second.startswith("@"):
            raise HubError(
                f"received two reference arguments ({first!r} and {second!r}).",
                "run 'alk env push [@handle/name] [DIR]'.",
                exit_code=EXIT_BAD_INPUT,
                code="invalid_arguments",
            )
        if first.startswith("@"):
            return first, second
        if second.startswith("@"):
            return second, first
        first_exists = Path(first).expanduser().exists()
        second_exists = Path(second).expanduser().exists()
        if not first_exists and second_exists:
            return first, second
        if first_exists and not second_exists:
            return second, first
        return first, second
    raise HubError(
        f"expected at most 2 positional arguments ([@handle/name] [DIR]), got {len(targets)}.",
        "run 'alk env push [@handle/name] [DIR]'.",
        exit_code=EXIT_BAD_INPUT,
        code="invalid_arguments",
    )


def _cmd_push(parsed: argparse.Namespace) -> int:
    expected_ref, source = _resolve_push_targets(parsed.targets)
    visibility = PushVisibility(parsed.visibility)
    try:
        result = push_package(
            source,
            expected_ref=expected_ref,
            yes=bool(parsed.yes),
            local_only=bool(getattr(parsed, "local_only", False)),
            registry_dir=parsed.registry,
            visibility=visibility,
            org=parsed.org,
            team=parsed.team,
            base=parsed.base,
            base_url=parsed.base_url,
            wheelhouse=parsed.wheelhouse,
        )
    except HubError as exc:
        if exc.payload is not None:
            print(json.dumps(exc.payload, indent=2, sort_keys=True))
        raise

    print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    if result.submission_id is not None:
        print(
            f"alk env push: {result.status} {result.ref} (submission {result.submission_id}).",
            file=sys.stderr,
        )
    else:
        print(
            f"alk env push: published {result.ref} to folder registry {parsed.registry}.",
            file=sys.stderr,
        )
    return EXIT_CERTIFIED


def register_cli_subcommands(
    subparsers: Any,
    add_local_only: Callable[..., None],
) -> None:
    """Register Hub subcommands (``push``, and later ``pull``) on ``alk env``."""
    p_push = subparsers.add_parser(
        HubCommand.PUSH.value,
        help="Build, certify locally, and push an environment package privately or to a folder registry.",
    )
    add_local_only(p_push, is_subparser=True)
    p_push.add_argument(
        "targets",
        nargs="*",
        metavar="[@handle/name] [DIR]",
        help="Optional '@handle/name' ref check and/or package directory or sdist path (default: '.').",
    )
    p_push.add_argument(
        "--yes",
        "-y",
        action="store_true",
        help="Skip the interactive upload confirmation prompt (for CI).",
    )
    p_push.add_argument(
        "--registry",
        default=None,
        help="Publish to a local folder registry directory instead of the remote Hub.",
    )
    p_push.add_argument(
        "--visibility",
        choices=[item.value for item in PushVisibility],
        default=PushVisibility.PRIVATE.value,
        help="Visibility scope (private for remote push; private/team/org/public for --registry).",
    )
    p_push.add_argument(
        "--org",
        default=None,
        help="Organization slug when publishing to --registry DIR.",
    )
    p_push.add_argument(
        "--team",
        default=None,
        help="Team slug when publishing with --visibility team to --registry DIR.",
    )
    p_push.add_argument(
        "--base",
        default=None,
        help="Optional base package path when certifying a fork before pushing.",
    )
    p_push.add_argument(
        "--base-url",
        default=None,
        help="Optional Hub API base URL override (defaults to HARNESS_PLATFORM_URL / FI_BASE_URL).",
    )
    p_push.add_argument(
        "--wheelhouse",
        default=None,
        help="Local directory of pure-Python wheels to satisfy requirements.lock offline.",
    )


def dispatch_cli_subcommand(
    subcommand_name: str,
    parsed: argparse.Namespace,
) -> int | None:
    """Dispatch Hub subcommands; return ``None`` if ``subcommand_name`` is not a Hub command."""
    if subcommand_name == HubCommand.PUSH.value:
        return _cmd_push(parsed)
    return None
