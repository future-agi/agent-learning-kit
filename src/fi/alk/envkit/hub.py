"""Hub client for `alk env push`, `alk env pull`, and execution trust verification."""

from __future__ import annotations

import argparse
import asyncio
import base64
import bz2
import gzip
import hashlib
import json
import lzma
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import zipfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from email.parser import BytesParser
from email.policy import default as email_default_policy
from enum import Enum
from pathlib import Path, PurePosixPath
from typing import Any, Final
from urllib.parse import urlsplit, urlunsplit

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX
    fcntl = None  # type: ignore[assignment]

import httpx
from pydantic import ValidationError

from fi.alk import _mode, release_registry
from fi.alk._user_agent import with_alk_user_agent
from fi.alk.harness import outbound
from fi.alk.harness import platform as harness_platform
from fi.alk.harness import submit as harness_submit
from fi.alk.harness.backends.files import secret_text
from fi.alk.harness.public_material import SECRET_CONTENT_PATTERNS
from fi.alk.harness.releases import (
    ENVIRONMENT_MANIFEST,
    ENVIRONMENT_RELEASE_SCHEMA,
    SUITE_MANIFEST,
    SUITE_RELEASE_SCHEMA,
    BundleFileV2,
    HandlerMode,
    ReleaseError,
    _benchmark_release_digest,
    _verify_files,
    load_environment_release,
    load_suite_release,
)
from fi.alk.harness.secrets import (
    RUNTIME_CONFIGURATION_NAMES_ENV,
    is_hosted_or_sandbox_process,
)
from fi.alk.harness.submit_secrets import SecretPlan

from .certify import (
    DEFAULT_REFERENCE_RUNS,
    EXIT_BAD_INPUT,
    EXIT_CERTIFIED,
    EXIT_REJECTED,
    EXIT_UNMEASURED,
    MAX_SAMPLE_TASKS,
    CertificationResult,
    CheckStatus,
    _run_certification,
    certify_package,
)
from .files import (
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
    load_manifest_toml,
)
from .package import (
    _DIGEST_RE,
    LOCK_FILENAME,
    MAX_ARCHIVE_MEMBERS,
    MAX_PYTHON_WHEEL_UNPACKED_BYTES,
    MAX_UPLOAD_ARCHIVE_BYTES,
    PACKAGE_ARCHIVE_FILENAME,
    PackageError,
    PackageIntegrityError,
    PackageSizeError,
    PackedPackage,
    _read_bounded_member,
    _validate_safe_member_path,
    build_lock,
    pack,
    read_package,
    serialize_lock,
    verify_lock,
)
from .refs import EnvRef, RefError, parse_ref, parse_semver

__all__ = [
    "DEPENDENCY_WHEELS_SUBDIR",
    "HUB_TOKEN_ENV_VAR",
    "PULL_ENDPOINT_TEMPLATE",
    "REQUIREMENTS_LOCK_FILENAME",
    "SUBMISSIONS_ENDPOINT",
    "TRUST_LEDGER_ENV_VAR",
    "TRUST_LEDGER_SCHEMA_VERSION",
    "WHEELS_DIRNAME",
    "HubCommand",
    "HubError",
    "PinnedRequirement",
    "PullResult",
    "PullSource",
    "PulledPackageRecord",
    "PushResult",
    "PushStatus",
    "PushVisibility",
    "ReviewStatus",
    "SubmissionStatus",
    "WheelLicenseReport",
    "WheelLicenseStatus",
    "add_trust_argument",
    "dispatch_cli_subcommand",
    "inspect_wheel_license",
    "list_pulled_packages",
    "lookup_pulled_package",
    "parse_requirements_lock",
    "pull_package",
    "push_package",
    "record_pulled_package",
    "register_cli_subcommands",
    "validate_pure_python_wheel",
    "verify_execution_trust",
    "verify_execution_trust_pair",
]

SUBMISSIONS_ENDPOINT: Final[str] = "/simulate/api/hub/submissions/"
PULL_ENDPOINT_TEMPLATE: Final[str] = "/simulate/api/hub/environments/{handle}/{name}/pull/"
HUB_TOKEN_ENV_VAR: Final[str] = "ALK_HUB_TOKEN"
TRUST_LEDGER_ENV_VAR: Final[str] = "ALK_ENV_TRUST_LEDGER"
TRUST_LEDGER_SCHEMA_VERSION: Final[str] = "futureagi.env-trust-ledger.v1"
REQUIREMENTS_LOCK_FILENAME: Final[str] = "requirements.lock"
WHEELS_DIRNAME: Final[str] = "wheels"
DEPENDENCY_WHEELS_SUBDIR: Final[str] = "wheels/deps"

_SAFE_LABEL_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_-]{0,63}\Z", re.ASCII)
_ENTRY_NOT_FOUND_CODES: Final[frozenset[str]] = frozenset(
    {
        "not_found",
        "entry_not_found",
        "environment_not_found",
        "version_not_found",
        "publisher_not_found",
        "submission_not_found",
    }
)
_FEATURE_DISABLED_CODES: Final[frozenset[str]] = frozenset(
    {"feature_not_enabled", "feature_disabled", "not_enabled"}
)
_PRIVATE_NAME_CONFLICT_CODES: Final[frozenset[str]] = frozenset(
    {
        "name_exists_privately",
        "private_entry_exists",
        "private_name_conflict",
        "entry_exists_privately",
        "visibility_conflict",
        "entry_visibility_conflict",
        "cannot_make_public",
    }
)
_ORG_KEY_REFUSAL_CODES: Final[frozenset[str]] = frozenset(
    {
        "org_key_not_allowed",
        "organization_key_not_allowed",
        "system_key_not_allowed",
        "hub_token_required",
        "auth_method_not_allowed",
    }
)
_SPDX_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9][A-Za-z0-9.+-]*", re.ASCII)
_UMBRELLA_OSI_CLASSIFIER: Final[str] = "license :: osi approved"
_BUILD_ENV_EXACT: Final[frozenset[str]] = frozenset(
    {"PATH", "HOME", "TMPDIR", "TEMP", "TMP", "LANG", "VIRTUAL_ENV", "SYSTEMROOT"}
)
_BUILD_ENV_PREFIXES: Final[tuple[str, ...]] = ("LC_", "PYTHON")
_PIP_ENV_EXACT: Final[frozenset[str]] = frozenset(
    {
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
    }
)
_PIP_ENV_PREFIXES: Final[tuple[str, ...]] = ("PIP_", "SSL_")
_TAR_DECOMPRESS_HEADROOM_PER_MEMBER: Final[int] = 4096
_TAR_DECOMPRESS_BASE_HEADROOM: Final[int] = 65536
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
    PULL = "pull"


class PullSource(str, Enum):
    HUB = "hub"
    REGISTRY = "registry"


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


class PushStatus(str, Enum):
    CERTIFIED = "certified"
    WAITING_FOR_REVIEW = "waiting_for_review"
    REJECTED = "rejected"
    PUBLISHED = "published"


class ReviewStatus(str, Enum):
    PENDING = "pending"
    WAITING = "waiting"
    WAITING_FOR_REVIEW = "waiting_for_review"
    PENDING_REVIEW = "pending_review"
    IN_REVIEW = "in_review"
    APPROVED = "approved"
    REJECTED = "rejected"
    NOT_REQUIRED = "not_required"


_WAITING_REVIEW_STATUSES: Final[frozenset[ReviewStatus]] = frozenset(
    {
        ReviewStatus.PENDING,
        ReviewStatus.WAITING,
        ReviewStatus.WAITING_FOR_REVIEW,
        ReviewStatus.PENDING_REVIEW,
        ReviewStatus.IN_REVIEW,
    }
)
_APPROVED_REVIEW_STATUSES: Final[frozenset[ReviewStatus]] = frozenset(
    {
        ReviewStatus.APPROVED,
        ReviewStatus.NOT_REQUIRED,
    }
)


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
class PulledPackageRecord:
    ref: str
    handle: str
    name: str
    version: str
    package_digest: str
    archive_sha256: str
    destination: str
    source: PullSource
    pulled_at: str
    environment_digest: str = ""
    suite_digest: str = ""
    public_suite_digest: str = ""
    locked: bool = False
    tree_digest: str = ""
    mutable: bool = False

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ref": self.ref,
            "handle": self.handle,
            "name": self.name,
            "version": self.version,
            "package_digest": self.package_digest,
            "archive_sha256": self.archive_sha256,
            "destination": self.destination,
            "source": self.source.value,
            "pulled_at": self.pulled_at,
            "environment_digest": self.environment_digest,
            "suite_digest": self.suite_digest,
            "public_suite_digest": self.public_suite_digest,
            "locked": self.locked,
        }
        if self.tree_digest:
            payload["tree_digest"] = self.tree_digest
        if self.mutable:
            payload["mutable"] = True
        return payload

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> PulledPackageRecord:
        if not isinstance(raw, Mapping):
            raise ValueError("pulled package record must be an object")
        ref = str(raw["ref"])
        handle = str(raw["handle"])
        name = str(raw["name"])
        version = str(raw["version"])
        package_digest = str(raw["package_digest"])
        archive_sha256 = str(raw.get("archive_sha256") or "")
        destination = str(raw["destination"])
        source = PullSource(str(raw["source"]))
        pulled_at = str(raw["pulled_at"])
        environment_digest = str(raw.get("environment_digest") or "")
        suite_digest = str(raw.get("suite_digest") or "")
        public_suite_digest = str(raw.get("public_suite_digest") or "")
        tree_digest = str(raw.get("tree_digest") or "")
        locked = bool(raw.get("locked", False))
        mutable = bool(raw.get("mutable", False))
        if not _is_valid_digest(package_digest):
            raise ValueError(f"invalid package_digest in trust ledger: {package_digest!r}")
        for field_name, field_value in (
            ("archive_sha256", archive_sha256),
            ("environment_digest", environment_digest),
            ("suite_digest", suite_digest),
            ("public_suite_digest", public_suite_digest),
            ("tree_digest", tree_digest),
        ):
            if field_value and not _is_valid_digest(field_value):
                raise ValueError(f"invalid {field_name} in trust ledger: {field_value!r}")
        parse_ref(ref, require_version=True)
        return cls(
            ref=ref,
            handle=handle,
            name=name,
            version=version,
            package_digest=package_digest,
            archive_sha256=archive_sha256,
            destination=destination,
            source=source,
            pulled_at=pulled_at,
            environment_digest=environment_digest,
            suite_digest=suite_digest,
            public_suite_digest=public_suite_digest,
            locked=locked,
            tree_digest=tree_digest,
            mutable=mutable,
        )


@dataclass(frozen=True)
class PullResult:
    status: str
    source: PullSource
    ref: str
    handle: str
    name: str
    version: str
    package_digest: str
    archive_sha256: str
    destination: Path
    files_unpacked: tuple[str, ...]
    manifest: EnvPackageManifest | None = None
    environment_digest: str = ""
    suite_digest: str = ""
    public_suite_digest: str = ""
    license_package: str = ""
    license_data: tuple[str, ...] = ()
    license_notice: str = ""
    warnings: tuple[str, ...] = ()
    yanked: bool = False
    yanked_reason: str = ""
    install_record: Mapping[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        document: dict[str, Any] = {
            "status": self.status,
            "source": self.source.value,
            "ref": self.ref,
            "handle": self.handle,
            "name": self.name,
            "version": self.version,
            "package_digest": self.package_digest,
            "archive_sha256": self.archive_sha256,
            "destination": str(self.destination),
            "files_unpacked": list(self.files_unpacked),
            "environment_digest": self.environment_digest,
            "suite_digest": self.suite_digest,
            "public_suite_digest": self.public_suite_digest,
            "license_package": self.license_package,
            "license_data": list(self.license_data),
            "license_notice": self.license_notice,
            "warnings": list(self.warnings),
            "yanked": self.yanked,
        }
        if self.yanked_reason:
            document["yanked_reason"] = self.yanked_reason
        if self.manifest is not None:
            document["manifest"] = self.manifest.model_dump(
                mode="json", by_alias=True, exclude_none=True
            )
        if self.install_record is not None:
            document["install_record"] = dict(self.install_record)
        return document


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


def _is_valid_digest(value: Any) -> bool:
    return (
        isinstance(value, str)
        and "\n" not in value
        and _DIGEST_RE.fullmatch(value) is not None
    )


def _format_byte_size(byte_count: int) -> str:
    if byte_count < 1024:
        return f"{byte_count} B"
    if byte_count < 1024 * 1024:
        return f"{byte_count / 1024:.1f} KiB"
    return f"{byte_count / (1024 * 1024):.2f} MiB"


def _safe_archive_member_path(
    raw_path: str,
    *,
    allow_trailing_slash: bool = False,
    exit_code: int = EXIT_BAD_INPUT,
) -> str:
    candidate = raw_path.rstrip("/") if allow_trailing_slash else raw_path
    while candidate.startswith("./"):
        candidate = candidate[2:]
    try:
        return _validate_safe_member_path(candidate)
    except PackageIntegrityError as exc:
        raise HubError(
            f"unsafe archive member path {raw_path!r}: {exc}",
            "rebuild the package with relative POSIX paths only.",
            exit_code=exit_code,
            code="package_unsafe_path",
        ) from exc


def _read_bounded_stream(
    stream: Any,
    *,
    remaining_budget: int,
    limit_bytes: int,
    member_name: str,
    exit_code: int = EXIT_BAD_INPUT,
) -> bytes:
    try:
        return _read_bounded_member(
            stream,
            remaining_budget=remaining_budget,
            member_name=member_name,
            limit_bytes=limit_bytes,
        )
    except PackageSizeError as exc:
        raise HubError(
            str(exc),
            "reduce unpacked package size and try again.",
            exit_code=exit_code,
            code="package_too_large",
        ) from exc


class _BoundedDecompressStream:
    """Byte-counting forward stream wrapper that aborts gzip/tar bombs before full decompression."""

    def __init__(
        self,
        wrapped: Any,
        *,
        max_unpacked_bytes: int,
        label: str,
        exit_code: int,
    ) -> None:
        self._wrapped = wrapped
        self._max_unpacked_bytes = max_unpacked_bytes
        self._label = label
        self._exit_code = exit_code
        self.total_read = 0
        self.seen_members = 0

    def _check_budget(self) -> None:
        ceiling = (
            self._max_unpacked_bytes
            + (self.seen_members + 1) * _TAR_DECOMPRESS_HEADROOM_PER_MEMBER
            + _TAR_DECOMPRESS_BASE_HEADROOM
        )
        if self.total_read > ceiling:
            raise HubError(
                f"unpacked {self._label} size exceeds maximum limit "
                f"({_format_byte_size(self._max_unpacked_bytes)}).",
                "refuse oversized archives and verify package contents.",
                exit_code=self._exit_code,
                code="package_too_large",
            )

    def read(self, size: int = -1) -> bytes:
        to_read = 65536 if size is None or size < 0 else min(size, 65536)
        chunk = self._wrapped.read(to_read)
        if chunk:
            self.total_read += len(chunk)
            self._check_budget()
        return chunk


def _open_decompressed_stream(raw_fh: Any, *, require_gzip: bool) -> Any:
    magic = raw_fh.read(6)
    raw_fh.seek(0)
    if magic.startswith(b"\x1f\x8b"):
        return gzip.GzipFile(fileobj=raw_fh, mode="rb")
    if require_gzip:
        raise tarfile.ReadError("archive is not a valid gzip stream")
    if magic.startswith(b"BZh"):
        return bz2.BZ2File(raw_fh, mode="rb")
    if magic.startswith(b"\xfd7zXZ\x00"):
        return lzma.LZMAFile(raw_fh, mode="rb")
    return raw_fh


def _read_tar_entries(
    archive_path: Path,
    *,
    max_archive_bytes: int,
    max_unpacked_bytes: int,
    max_members: int = MAX_ARCHIVE_MEMBERS,
    label: str = "archive",
    require_gzip: bool = False,
    exit_code: int = EXIT_REJECTED,
    invalid_code: str = "package_integrity_error",
) -> dict[str, bytes]:
    """Stream-read a tar archive with strict member-count, path, type, and decompression bounds."""
    archive_size = archive_path.stat().st_size
    if archive_size > max_archive_bytes:
        raise HubError(
            f"{label} size ({_format_byte_size(archive_size)}) exceeds the "
            f"{_format_byte_size(max_archive_bytes)} limit.",
            "reduce package size below limits and try again.",
            exit_code=exit_code,
            code="package_too_large",
        )

    entries: dict[str, bytes] = {}
    total_unpacked = 0
    member_count = 0
    try:
        with archive_path.open("rb") as raw_fh:
            decompressed = _open_decompressed_stream(raw_fh, require_gzip=require_gzip)
            try:
                bounded = _BoundedDecompressStream(
                    decompressed,
                    max_unpacked_bytes=max_unpacked_bytes,
                    label=label,
                    exit_code=exit_code,
                )
                with tarfile.open(fileobj=bounded, mode="r|") as archive:
                    while True:
                        member = archive.next()
                        if member is None:
                            break
                        member_count += 1
                        bounded.seen_members = member_count
                        if member_count > max_members:
                            raise HubError(
                                f"{label} member count exceeds limit ({max_members}).",
                                "reduce file count in the archive and try again.",
                                exit_code=exit_code,
                                code="package_too_large",
                            )
                        if member.issym() or member.islnk():
                            raise HubError(
                                f"refusing symlink or hardlink entry {member.name!r} in {label}.",
                                "archives must contain regular files only.",
                                exit_code=exit_code,
                                code="package_unsafe_path",
                            )
                        if member.isdev() or member.ischr() or member.isblk() or member.isfifo():
                            raise HubError(
                                f"refusing device or FIFO entry {member.name!r} in {label}.",
                                "archives must contain regular files only.",
                                exit_code=exit_code,
                                code="package_unsafe_path",
                            )
                        if member.isdir():
                            raw_dir = member.name.rstrip("/")
                            if raw_dir and raw_dir != ".":
                                _safe_archive_member_path(
                                    raw_dir,
                                    allow_trailing_slash=True,
                                    exit_code=exit_code,
                                )
                            continue
                        if not member.isreg():
                            raise HubError(
                                f"refusing unsupported entry type {member.name!r} in {label}.",
                                "archives must contain regular files only.",
                                exit_code=exit_code,
                                code="package_unsafe_path",
                            )
                        rel_path = _safe_archive_member_path(
                            member.name,
                            exit_code=exit_code,
                        )
                        if rel_path in entries:
                            raise HubError(
                                f"refusing duplicate entry {rel_path!r} in {label}.",
                                "archives must not contain duplicate member paths.",
                                exit_code=exit_code,
                                code="package_unsafe_path",
                            )
                        if member.size < 0 or total_unpacked + member.size > max_unpacked_bytes:
                            raise HubError(
                                f"unpacked {label} size exceeds maximum limit "
                                f"({_format_byte_size(max_unpacked_bytes)}).",
                                "reduce package size below limits and try again.",
                                exit_code=exit_code,
                                code="package_too_large",
                            )
                        extracted = archive.extractfile(member)
                        if extracted is None:
                            raise HubError(
                                f"failed to read entry {rel_path!r} from {label}.",
                                "re-create or re-download a clean archive.",
                                exit_code=exit_code,
                                code=invalid_code,
                            )
                        with extracted:
                            data = _read_bounded_stream(
                                extracted,
                                remaining_budget=max_unpacked_bytes - total_unpacked,
                                limit_bytes=max_unpacked_bytes,
                                member_name=rel_path,
                                exit_code=exit_code,
                            )
                        total_unpacked += len(data)
                        entries[rel_path] = data
            finally:
                if decompressed is not raw_fh:
                    decompressed.close()
    except HubError:
        raise
    except (tarfile.TarError, gzip.BadGzipFile, lzma.LZMAError, EOFError, OSError) as exc:
        raise HubError(
            f"could not read {label} tar archive: {exc}",
            "pass or download a valid tar archive and try again.",
            exit_code=exit_code,
            code=invalid_code,
        ) from exc

    return entries


def _is_zip_symlink(info: zipfile.ZipInfo) -> bool:
    return stat.S_ISLNK(info.external_attr >> 16)


def _is_loopback_url(url: str) -> bool:
    try:
        hostname = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    return hostname in {"127.0.0.1", "localhost", "::1"}


_DEFAULT_PLATFORM_BASE_URL: Final[str] = "https://api.futureagi.com"
_PLATFORM_CREDENTIAL_LOCK = threading.Lock()
_ENV_MISSING: Final[object] = object()
_PLATFORM_CREDENTIAL_ENV_VARS: Final[tuple[str, ...]] = (
    *harness_platform.BASE_URL,
    *harness_platform.API_KEY,
    *harness_platform.SECRET_KEY,
)
_PLATFORM_RESOLVE_ENV_VARS: Final[tuple[str, ...]] = (
    *_PLATFORM_CREDENTIAL_ENV_VARS,
    "ALK_HOSTED_EXECUTION",
    RUNTIME_CONFIGURATION_NAMES_ENV,
)


def _excluded_repository_env_names(environ: Mapping[str, str]) -> set[str]:
    return {
        name.strip()
        for name in environ.get("ALK_REPOSITORY_ENV_NAMES", "").split(",")
        if name.strip()
    }


def _any_platform_key_set(environ: Mapping[str, str], excluded: set[str]) -> bool:
    return any(
        name not in excluded and bool(environ.get(name, "").strip())
        for name in _mode.PLATFORM_KEY_NAMES
    )


def _is_malformed_header_token(raw_token: str) -> bool:
    return any(
        char.isspace() or ord(char) < 0x21 or ord(char) > 0x7E
        for char in raw_token
    )


def _validate_platform_base_url(resolved_url: str) -> str:
    try:
        parsed = urlsplit(resolved_url)
    except ValueError:
        parsed = None
    if parsed is None or parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise HubError(
            f"invalid platform base URL {resolved_url!r}.",
            f"set {harness_platform.BASE_URL[0]} or {harness_platform.BASE_URL[1]} to a valid http(s) URL.",
            exit_code=EXIT_BAD_INPUT,
            code="invalid_base_url",
        )
    return resolved_url.rstrip("/")


def _resolve_public_base_url(
    base_url: str | None,
    environ: Mapping[str, str],
) -> str:
    excluded = _excluded_repository_env_names(environ)
    hosted_process = is_hosted_or_sandbox_process(environ)
    platform_url_name, fi_url_name = harness_platform.BASE_URL
    platform_url = (
        "" if platform_url_name in excluded else environ.get(platform_url_name, "").strip()
    )
    fi_url = "" if fi_url_name in excluded else environ.get(fi_url_name, "").strip()

    explicit_base_url = (base_url or "").strip()
    if explicit_base_url:
        resolved_url = explicit_base_url
    elif platform_url:
        resolved_url = platform_url
    elif hosted_process:
        resolved_url = ""
    elif fi_url:
        resolved_url = fi_url
    else:
        resolved_url = _DEFAULT_PLATFORM_BASE_URL

    if not resolved_url:
        raise HubError(
            f"missing Future AGI platform URL ({platform_url_name}).",
            f"export {platform_url_name} (or pass '--base-url URL' / '--registry DIR').",
            exit_code=EXIT_BAD_INPUT,
            code="missing_credentials",
        )

    return _validate_platform_base_url(resolved_url)


def _resolve_hub_token(environ: Mapping[str, str]) -> str:
    excluded = _excluded_repository_env_names(environ)
    token_excluded = HUB_TOKEN_ENV_VAR in excluded
    raw_token = None if token_excluded else environ.get(HUB_TOKEN_ENV_VAR)

    if raw_token is not None and raw_token != "":
        has_control = any(ord(char) < 0x20 or ord(char) == 0x7F for char in raw_token)
        if has_control or raw_token.strip() != "":
            if _is_malformed_header_token(raw_token):
                raise HubError(
                    f"{HUB_TOKEN_ENV_VAR} is malformed (must not contain whitespace, "
                    "newlines, or control characters).",
                    f"export only the raw omega_hub Hub token in {HUB_TOKEN_ENV_VAR} "
                    "and re-run 'alk env push --public'.",
                    exit_code=EXIT_BAD_INPUT,
                    code="invalid_hub_token",
                )
            return raw_token

    if _any_platform_key_set(environ, excluded):
        raise HubError(
            "organization API keys cannot be used for public push because an organization "
            "key acts as the organization's first user; public push requires an omega_hub "
            f"Hub token in {HUB_TOKEN_ENV_VAR}.",
            f"create an omega_hub Hub token, run 'export {HUB_TOKEN_ENV_VAR}=<token>', "
            "and re-run 'alk env push --public'.",
            exit_code=EXIT_BAD_INPUT,
            code="org_key_not_allowed",
        )

    if token_excluded and environ.get(HUB_TOKEN_ENV_VAR, "").strip():
        raise HubError(
            f"{HUB_TOKEN_ENV_VAR} came from the repository environment and cannot be used "
            "for public push.",
            f"export your omega_hub Hub token directly in your shell "
            f"('export {HUB_TOKEN_ENV_VAR}=<token>') and re-run 'alk env push --public'.",
            exit_code=EXIT_BAD_INPUT,
            code="missing_hub_token",
        )

    raise HubError(
        f"public push requires an omega_hub Hub token in {HUB_TOKEN_ENV_VAR}.",
        f"create an omega_hub Hub token, run 'export {HUB_TOKEN_ENV_VAR}=<token>', "
        "and re-run 'alk env push --public' (or publish locally with '--registry DIR').",
        exit_code=EXIT_BAD_INPUT,
        code="missing_hub_token",
    )


def _hub_token_headers(hub_token: str) -> dict[str, str]:
    return with_alk_user_agent(
        {
            "Authorization": f"Bearer {hub_token}",
            "Accept": "application/json",
        }
    )


def _resolve_platform_credentials(
    base_url: str | None,
    environ: Mapping[str, str],
) -> tuple[str, str, str]:
    excluded = _excluded_repository_env_names(environ)
    excluded_credential_vars = excluded.intersection(_PLATFORM_CREDENTIAL_ENV_VARS)

    with _PLATFORM_CREDENTIAL_LOCK:
        if environ is os.environ and not excluded_credential_vars:
            env_url, api_key, secret_key = harness_platform._platform_credentials()
        else:
            saved: dict[str, str | object] = {}
            try:
                for name in _PLATFORM_RESOLVE_ENV_VARS:
                    saved[name] = os.environ.get(name, _ENV_MISSING)
                    if name in excluded_credential_vars or name not in environ:
                        os.environ.pop(name, None)
                    else:
                        os.environ[name] = environ[name]
                env_url, api_key, secret_key = harness_platform._platform_credentials()
            finally:
                for name, previous in saved.items():
                    if previous is _ENV_MISSING:
                        os.environ.pop(name, None)
                    else:
                        os.environ[name] = str(previous)

    platform_family_active = is_hosted_or_sandbox_process(environ) or any(
        name not in excluded_credential_vars and bool(environ.get(name, "").strip())
        for name in (
            harness_platform.BASE_URL[0],
            harness_platform.API_KEY[0],
            harness_platform.SECRET_KEY[0],
        )
    )

    explicit_base_url = (base_url or "").strip()
    if explicit_base_url:
        resolved_url = explicit_base_url
    elif env_url:
        resolved_url = env_url
    elif platform_family_active:
        resolved_url = ""
    else:
        resolved_url = _DEFAULT_PLATFORM_BASE_URL

    if resolved_url:
        resolved_url = _validate_platform_base_url(resolved_url)

    if not api_key or not secret_key:
        if platform_family_active:
            key_names = (
                f"{harness_platform.API_KEY[0]} and {harness_platform.SECRET_KEY[0]}"
            )
            raise HubError(
                f"missing Future AGI platform credentials ({key_names}).",
                f"export {harness_platform.BASE_URL[0]}, {harness_platform.API_KEY[0]}, and "
                f"{harness_platform.SECRET_KEY[0]} (or use '--registry DIR').",
                exit_code=EXIT_BAD_INPUT,
                code="missing_credentials",
            )
        key_names = f"{harness_platform.API_KEY[1]} and {harness_platform.SECRET_KEY[1]}"
        raise HubError(
            f"missing Future AGI platform credentials ({key_names}).",
            f"export {key_names} (or use '--registry DIR').",
            exit_code=EXIT_BAD_INPUT,
            code="missing_credentials",
        )

    if not resolved_url:
        raise HubError(
            f"missing Future AGI platform URL ({harness_platform.BASE_URL[0]}).",
            f"export {harness_platform.BASE_URL[0]} (or pass '--base-url URL' / '--registry DIR').",
            exit_code=EXIT_BAD_INPUT,
            code="missing_credentials",
        )

    return resolved_url, api_key, secret_key


def _platform_headers(
    api_key: str,
    secret_key: str,
    environ: Mapping[str, str],
) -> dict[str, str]:
    headers: dict[str, str] = {
        "X-Api-Key": api_key,
        "X-Secret-Key": secret_key,
        "Accept": "application/json",
    }
    workspace_id = environ.get(harness_platform.WORKSPACE_ID, "").strip()
    if workspace_id:
        headers["X-Workspace-Id"] = workspace_id
    return with_alk_user_agent(headers)


def _scrubbed_build_env(
    environ: Mapping[str, str],
    *,
    allow_pip: bool = False,
) -> dict[str, str]:
    scrubbed: dict[str, str] = {}
    for key, value in environ.items():
        if key.startswith(_mode.NEVER_UPLOADED_PREFIXES):
            continue
        allowed = key in _BUILD_ENV_EXACT or key.startswith(_BUILD_ENV_PREFIXES)
        if not allowed and allow_pip:
            allowed = key in _PIP_ENV_EXACT or key.startswith(_PIP_ENV_PREFIXES)
        if allowed:
            scrubbed[key] = value
    return scrubbed


def _redact_text_with_secrets(text: str, secret_values: Sequence[str] = ()) -> str:
    ordered = tuple(sorted({value for value in secret_values if value}, key=len, reverse=True))
    cleaned = text
    for secret in ordered:
        cleaned = cleaned.replace(secret, "***")
    return outbound.redact_outbound_text(cleaned, ordered)


def _redact_json_value(value: Any, secret_values: Sequence[str]) -> Any:
    if isinstance(value, str):
        return _redact_text_with_secrets(value, secret_values)
    if isinstance(value, Mapping):
        return {
            key: _redact_json_value(item, secret_values)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_json_value(item, secret_values) for item in value]
    if isinstance(value, tuple):
        return [_redact_json_value(item, secret_values) for item in value]
    return value


def _classify_404_is_feature_disabled(http_err: _HubHttpError) -> bool:
    err_code = (getattr(http_err, "code", "") or "").strip().lower()
    raw_msg = (
        str(http_err.body.get("message") or "").strip().lower()
        if isinstance(getattr(http_err, "body", None), Mapping)
        else ""
    )
    if err_code in _FEATURE_DISABLED_CODES or "not enabled" in raw_msg:
        return True
    if (
        err_code in _ENTRY_NOT_FOUND_CODES
        or err_code.endswith("_not_found")
        or any(
            keyword in raw_msg
            for keyword in ("environment", "entry", "version", "package", "publisher", "submission")
        )
    ):
        return False
    return True


def _auth_secret_plan(
    api_key: str = "",
    secret_key: str = "",
    *,
    hub_token: str = "",
) -> SecretPlan:
    values: dict[str, str] = {}
    if api_key:
        values["FI_API_KEY"] = api_key
    if secret_key:
        values["FI_SECRET_KEY"] = secret_key
    if hub_token:
        values[HUB_TOKEN_ENV_VAR] = hub_token
    return SecretPlan(values=values, files={}, skipped=[])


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
# External pull provenance ledger and execution trust gate
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _VerifiedRelease:
    digest: str
    raw_manifest: Mapping[str, Any]
    environment_ref_digest: str = ""


@dataclass(frozen=True)
class _TargetInspection:
    exists: bool
    resolved_path: Path
    package_digest: str = ""
    environment_digest: str = ""
    public_suite_digest: str = ""
    archive_sha256: str = ""
    tree_digest: str = ""
    has_lockfile: bool = False
    is_release_pair: bool = False
    unverified_digests: frozenset[str] = frozenset()
    tamper_error: str = ""


def _is_ci_env(environ: Mapping[str, str]) -> bool:
    return environ.get("CI", "").strip().lower() in {"1", "true", "yes"}


def _verify_sealed_release_dir(
    release_dir: Path,
    manifest_filename: str,
    *,
    expected_schema: str,
    is_suite: bool,
    exit_code: int = EXIT_REJECTED,
) -> _VerifiedRelease:
    """Verify a sealed environment or suite release (GeneratedWorld, env_package_world, or public_benchmark)."""
    manifest_path = release_dir / manifest_filename
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise HubError(
            f"missing required {manifest_filename} in {release_dir}.",
            "re-run 'alk env pull' or verify the published release.",
            exit_code=exit_code,
            code="package_integrity_error",
        )
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HubError(
            f"could not read {manifest_filename}: {exc}",
            "re-run 'alk env pull' or verify the published release.",
            exit_code=exit_code,
            code="package_integrity_error",
        ) from exc
    if not isinstance(raw, Mapping) or raw.get("schema_version") != expected_schema:
        raise HubError(
            f"invalid {manifest_filename}: schema_version must be {expected_schema!r}.",
            "verify server compatibility and re-run 'alk env pull'.",
            exit_code=exit_code,
            code="package_integrity_error",
        )

    is_runtime_or_benchmark = bool(raw.get("world_runtime")) or raw.get("source") in {
        "env_package",
        "public_benchmark",
    }
    if is_runtime_or_benchmark:
        raw_files = raw.get("files")
        if not isinstance(raw_files, list):
            raise HubError(
                f"invalid {manifest_filename}: files must be a list.",
                "re-run 'alk env pull' or verify the published release.",
                exit_code=exit_code,
                code="package_integrity_error",
            )
        try:
            validated_files = [BundleFileV2.model_validate(item) for item in raw_files]
            _verify_files(release_dir, manifest_filename, validated_files)
        except (ValidationError, ReleaseError) as exc:
            raise HubError(
                f"pulled release file verification failed ({manifest_filename}): {exc}",
                "re-run 'alk env pull' or verify the published version on the Hub.",
                exit_code=exit_code,
                code="package_digest_mismatch",
            ) from exc

        declared_digest = raw.get("digest")
        if not _is_valid_digest(declared_digest):
            raise HubError(
                f"invalid digest in {manifest_filename}: {declared_digest!r}.",
                "re-run 'alk env pull' or verify the published release.",
                exit_code=exit_code,
                code="package_digest_mismatch",
            )
        computed_digest = _benchmark_release_digest(raw)
        if not secrets.compare_digest(computed_digest, declared_digest):
            raise HubError(
                f"{manifest_filename} digest mismatch: declared {declared_digest}, computed {computed_digest}.",
                "refusing corrupted or substituted release.",
                exit_code=exit_code,
                code="package_digest_mismatch",
            )

        env_ref_digest = ""
        if is_suite:
            env_ref = raw.get("environment")
            if not isinstance(env_ref, Mapping) or not _is_valid_digest(env_ref.get("digest")):
                raise HubError(
                    f"invalid environment digest reference in {manifest_filename}.",
                    "re-run 'alk env pull' or verify the published release.",
                    exit_code=exit_code,
                    code="package_integrity_error",
                )
            env_ref_digest = str(env_ref["digest"])

        return _VerifiedRelease(
            digest=computed_digest,
            raw_manifest=raw,
            environment_ref_digest=env_ref_digest,
        )

    try:
        if is_suite:
            loaded_suite = load_suite_release(release_dir)
            return _VerifiedRelease(
                digest=loaded_suite.digest,
                raw_manifest=raw,
                environment_ref_digest=loaded_suite.environment.digest,
            )
        loaded_env = load_environment_release(release_dir)
        return _VerifiedRelease(
            digest=loaded_env.digest,
            raw_manifest=raw,
        )
    except ReleaseError as exc:
        raise HubError(
            f"pulled release verification failed ({manifest_filename}): {exc}",
            "re-run 'alk env pull' or verify the published version on the Hub.",
            exit_code=exit_code,
            code="package_digest_mismatch",
        ) from exc


def _extract_manifest_package_digest(
    env_manifest: Mapping[str, Any],
    pub_manifest: Mapping[str, Any] | None,
    *,
    exit_code: int = EXIT_REJECTED,
) -> str:
    env_meta = env_manifest.get("metadata")
    pub_meta = pub_manifest.get("metadata") if pub_manifest is not None else None
    env_pkg = (
        _validate_digest_field(
            env_meta.get("package_digest"),
            label="environment.metadata.package_digest",
            required=False,
        )
        if isinstance(env_meta, Mapping)
        else ""
    )
    pub_pkg = (
        _validate_digest_field(
            pub_meta.get("package_digest"),
            label="public_suite.metadata.package_digest",
            required=False,
        )
        if isinstance(pub_meta, Mapping)
        else ""
    )
    if env_pkg and pub_pkg and not secrets.compare_digest(env_pkg, pub_pkg):
        raise HubError(
            "environment and public_suite manifests disagree on metadata.package_digest.",
            "refusing inconsistent release pair.",
            exit_code=exit_code,
            code="package_digest_mismatch",
        )
    return env_pkg or pub_pkg


def _compute_directory_tree_digest(root: Path) -> str:
    """Deterministic SHA-256 digest over all regular files beneath ``root`` (refusing symlinks)."""
    records: list[dict[str, Any]] = []
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            raise HubError(
                f"symlink not allowed in pulled package directory: {rel!r}.",
                "remove symlinks and re-pull the package cleanly.",
                exit_code=EXIT_BAD_INPUT,
                code="trust_digest_mismatch",
            )
        if path.is_dir():
            continue
        if path.is_file():
            records.append(
                {
                    "path": rel,
                    "sha256": release_registry._sha256_file(path),
                    "size": path.stat().st_size,
                }
            )
    return _benchmark_release_digest({"files": records})


def _read_unverified_json_digests(path: Path) -> set[str]:
    found: set[str] = set()
    if path.is_symlink() or not path.is_file():
        return found
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return found
    if not isinstance(raw, Mapping):
        return found
    for candidate in (raw.get("digest"),):
        if _is_valid_digest(candidate):
            found.add(str(candidate))
    metadata = raw.get("metadata")
    if isinstance(metadata, Mapping) and _is_valid_digest(metadata.get("package_digest")):
        found.add(str(metadata["package_digest"]))
    return found


def _inspect_single_release_dir(
    resolved: Path,
    manifest_filename: str,
    *,
    expected_schema: str,
    is_suite: bool,
) -> _TargetInspection:
    unverified = _read_unverified_json_digests(resolved / manifest_filename)
    try:
        verified = _verify_sealed_release_dir(
            resolved,
            manifest_filename,
            expected_schema=expected_schema,
            is_suite=is_suite,
            exit_code=EXIT_BAD_INPUT,
        )
    except HubError as exc:
        return _TargetInspection(
            exists=True,
            resolved_path=resolved,
            is_release_pair=True,
            unverified_digests=frozenset(unverified),
            tamper_error=exc.what,
        )
    manifest_pkg = _extract_manifest_package_digest(
        verified.raw_manifest, None, exit_code=EXIT_BAD_INPUT
    )
    return _TargetInspection(
        exists=True,
        resolved_path=resolved,
        package_digest=manifest_pkg or verified.digest,
        environment_digest="" if is_suite else verified.digest,
        public_suite_digest=verified.digest if is_suite else "",
        is_release_pair=True,
    )


def _inspect_target_for_trust(target_path: Path) -> _TargetInspection:
    expanded = target_path.expanduser()
    if not expanded.exists():
        return _TargetInspection(exists=False, resolved_path=expanded.resolve())

    resolved = expanded.resolve()

    if resolved.is_file():
        archive_sha = f"sha256:{release_registry._sha256_file(resolved)}"
        if not resolved.name.lower().endswith((".tar.gz", ".tgz")):
            return _TargetInspection(exists=True, resolved_path=resolved, archive_sha256=archive_sha)
        try:
            has_lock = _archive_has_package_lock(resolved, max_archive_bytes=MAX_UPLOAD_ARCHIVE_BYTES)
        except HubError as exc:
            return _TargetInspection(exists=True, resolved_path=resolved, archive_sha256=archive_sha, tamper_error=exc.what)
        if not has_lock:
            return _TargetInspection(exists=True, resolved_path=resolved, archive_sha256=archive_sha)
        unverified: set[str] = set()
        try:
            entries = _read_tar_entries(
                resolved,
                max_archive_bytes=MAX_UPLOAD_ARCHIVE_BYTES,
                max_unpacked_bytes=MAX_UPLOAD_ARCHIVE_BYTES,
                label=resolved.name,
                require_gzip=True,
                exit_code=EXIT_BAD_INPUT,
                invalid_code="trust_digest_mismatch",
            )
            lock_raw = entries.get(LOCK_FILENAME)
            if lock_raw is not None:
                try:
                    lock_doc = json.loads(lock_raw.decode("utf-8"))
                    if isinstance(lock_doc, Mapping) and _is_valid_digest(lock_doc.get("digest")):
                        unverified.add(str(lock_doc["digest"]))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    pass
            loaded = read_package(resolved)
        except (HubError, PackageError, SecretFileError, OSError) as exc:
            return _TargetInspection(
                exists=True,
                resolved_path=resolved,
                archive_sha256=archive_sha,
                has_lockfile=True,
                unverified_digests=frozenset(unverified),
                tamper_error=str(exc),
            )
        return _TargetInspection(
            exists=True,
            resolved_path=resolved,
            package_digest=loaded.package_digest,
            archive_sha256=archive_sha,
            has_lockfile=True,
        )

    if not resolved.is_dir():
        return _TargetInspection(exists=True, resolved_path=resolved)

    manifest_file = resolved / MANIFEST_FILENAME
    lock_file = resolved / LOCK_FILENAME
    if manifest_file.exists() or manifest_file.is_symlink():
        if manifest_file.is_symlink() or not manifest_file.is_file():
            return _TargetInspection(exists=True, resolved_path=resolved, tamper_error=f"{MANIFEST_FILENAME} is not a regular file")
        if lock_file.is_symlink():
            return _TargetInspection(exists=True, resolved_path=resolved, tamper_error=f"{LOCK_FILENAME} is a symlink")
        if lock_file.is_file():
            unverified = _read_unverified_json_digests(lock_file)
            try:
                lock = verify_lock(resolved)
            except (PackageError, FileSelectionError, ManifestError, ValidationError, OSError) as exc:
                return _TargetInspection(
                    exists=True,
                    resolved_path=resolved,
                    has_lockfile=True,
                    unverified_digests=frozenset(unverified),
                    tamper_error=str(exc),
                )
            return _TargetInspection(exists=True, resolved_path=resolved, package_digest=lock.digest, has_lockfile=True)

        try:
            manifest = load_manifest(manifest_file)
            lock = build_lock(select(resolved, manifest), manifest)
        except (UnmatchedWithheldPatternError, UnmatchedEntrypointError):
            try:
                return _TargetInspection(exists=True, resolved_path=resolved, tree_digest=_compute_directory_tree_digest(resolved))
            except HubError as exc:
                return _TargetInspection(exists=True, resolved_path=resolved, tamper_error=exc.what)
        except (FileSelectionError, ManifestError, ValidationError, OSError) as exc:
            return _TargetInspection(exists=True, resolved_path=resolved, tamper_error=str(exc))
        return _TargetInspection(exists=True, resolved_path=resolved, package_digest=lock.digest)

    env_dir = resolved / "environment"
    suite_dir = resolved / "suite"
    if env_dir.is_dir() and suite_dir.is_dir():
        unverified = _read_unverified_json_digests(env_dir / ENVIRONMENT_MANIFEST) | _read_unverified_json_digests(suite_dir / SUITE_MANIFEST)
        try:
            verified_env = _verify_sealed_release_dir(
                env_dir, ENVIRONMENT_MANIFEST, expected_schema=ENVIRONMENT_RELEASE_SCHEMA, is_suite=False, exit_code=EXIT_BAD_INPUT
            )
            verified_suite = _verify_sealed_release_dir(
                suite_dir, SUITE_MANIFEST, expected_schema=SUITE_RELEASE_SCHEMA, is_suite=True, exit_code=EXIT_BAD_INPUT
            )
            if not secrets.compare_digest(verified_suite.environment_ref_digest, verified_env.digest):
                raise HubError("suite.json environment digest does not match environment/release.json.", "re-pull the release pair cleanly.", exit_code=EXIT_BAD_INPUT, code="trust_digest_mismatch")
            manifest_pkg_digest = _extract_manifest_package_digest(verified_env.raw_manifest, verified_suite.raw_manifest, exit_code=EXIT_BAD_INPUT)
            pkg_digest = manifest_pkg_digest or _benchmark_release_digest(
                {"environment_digest": verified_env.digest, "public_suite_digest": verified_suite.digest}
            )
        except HubError as exc:
            return _TargetInspection(exists=True, resolved_path=resolved, is_release_pair=True, unverified_digests=frozenset(unverified), tamper_error=exc.what)
        return _TargetInspection(
            exists=True,
            resolved_path=resolved,
            package_digest=pkg_digest,
            environment_digest=verified_env.digest,
            public_suite_digest=verified_suite.digest,
            is_release_pair=True,
        )

    for fname, schema, is_suite in (
        (ENVIRONMENT_MANIFEST, ENVIRONMENT_RELEASE_SCHEMA, False),
        (SUITE_MANIFEST, SUITE_RELEASE_SCHEMA, True),
    ):
        if (resolved / fname).exists() or (resolved / fname).is_symlink():
            return _inspect_single_release_dir(resolved, fname, expected_schema=schema, is_suite=is_suite)

    return _TargetInspection(exists=True, resolved_path=resolved)


def _resolve_trust_ledger_path(
    ledger_path: str | Path | None,
    environ: Mapping[str, str],
) -> Path:
    if ledger_path is not None:
        return Path(ledger_path).expanduser().resolve()
    env_override = environ.get(TRUST_LEDGER_ENV_VAR, "").strip()
    if env_override:
        return Path(env_override).expanduser().resolve()
    xdg_state_home = environ.get("XDG_STATE_HOME", "").strip()
    if xdg_state_home:
        return Path(xdg_state_home).expanduser() / "alk" / "pulled_packages.json"
    return Path.home() / ".local" / "state" / "alk" / "pulled_packages.json"


@contextmanager
def _file_lock(lock_file: Path, *, exclusive: bool) -> Iterator[None]:
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    with lock_file.open("a+", encoding="utf-8") as handle:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _write_json_atomic(path: Path, payload: Mapping[str, Any], *, prefix: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=prefix, suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _load_trust_ledger_unlocked(ledger_file: Path) -> dict[str, PulledPackageRecord]:
    if not ledger_file.exists():
        return {}
    if ledger_file.is_symlink() or not ledger_file.is_file():
        raise HubError(
            f"execution trust ledger is not a regular file: {ledger_file}.",
            f"remove or repair the trust ledger at {ledger_file} before running packages.",
            exit_code=EXIT_BAD_INPUT,
            code="trust_ledger_corrupt",
        )
    try:
        raw = json.loads(ledger_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HubError(
            f"could not read execution trust ledger {ledger_file}: {exc}",
            f"repair or remove the corrupt trust ledger at {ledger_file} and re-pull packages.",
            exit_code=EXIT_BAD_INPUT,
            code="trust_ledger_corrupt",
        ) from exc

    if (
        not isinstance(raw, Mapping)
        or raw.get("schema_version") != TRUST_LEDGER_SCHEMA_VERSION
        or not isinstance(raw.get("packages"), Mapping)
    ):
        raise HubError(
            f"execution trust ledger {ledger_file} has an invalid schema.",
            f"remove the corrupt trust ledger at {ledger_file} and re-pull packages.",
            exit_code=EXIT_BAD_INPUT,
            code="trust_ledger_corrupt",
        )

    records: dict[str, PulledPackageRecord] = {}
    for dest_key, item in raw["packages"].items():
        if not isinstance(dest_key, str) or not dest_key:
            raise HubError(
                f"execution trust ledger {ledger_file} contains an invalid path key.",
                f"remove the corrupt trust ledger at {ledger_file} and re-pull packages.",
                exit_code=EXIT_BAD_INPUT,
                code="trust_ledger_corrupt",
            )
        try:
            record = PulledPackageRecord.from_dict(item)
        except (KeyError, TypeError, ValueError, RefError) as exc:
            raise HubError(
                f"execution trust ledger {ledger_file} contains an invalid entry for {dest_key!r}: {exc}",
                f"remove the corrupt trust ledger at {ledger_file} and re-pull packages.",
                exit_code=EXIT_BAD_INPUT,
                code="trust_ledger_corrupt",
            ) from exc
        records[str(Path(record.destination).expanduser().resolve())] = record
    return records


def _load_trust_ledger(ledger_file: Path) -> dict[str, PulledPackageRecord]:
    if not ledger_file.exists() and not ledger_file.is_symlink():
        return {}
    with _file_lock(ledger_file.parent / ".pulled_packages.lock", exclusive=False):
        return _load_trust_ledger_unlocked(ledger_file)


def _write_trust_ledger_record(
    record: PulledPackageRecord,
    *,
    ledger_path: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path:
    active_env = os.environ if environ is None else environ
    ledger_file = _resolve_trust_ledger_path(ledger_path, active_env)
    normalized_dest = str(Path(record.destination).expanduser().resolve())
    try:
        with _file_lock(ledger_file.parent / ".pulled_packages.lock", exclusive=True):
            existing = _load_trust_ledger_unlocked(ledger_file)
            existing[normalized_dest] = record
            payload = {
                "schema_version": TRUST_LEDGER_SCHEMA_VERSION,
                "packages": {key: existing[key].to_dict() for key in sorted(existing)},
            }
            _write_json_atomic(ledger_file, payload, prefix=".pulled-packages-")
    except OSError as exc:
        raise HubError(
            f"could not write execution trust ledger {ledger_file}: {exc}",
            f"ensure {ledger_file.parent} is writable or set {TRUST_LEDGER_ENV_VAR} to a writable path.",
            exit_code=EXIT_BAD_INPUT,
            code="trust_ledger_unwritable",
        ) from exc
    return ledger_file


def _record_pulled_package(
    record: PulledPackageRecord,
    *,
    ledger_path: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path:
    return _write_trust_ledger_record(
        record,
        ledger_path=ledger_path,
        environ=environ,
    )


def record_pulled_package(
    destination: Path | str,
    *,
    ref: str,
    handle: str,
    name: str,
    version: str,
    package_digest: str,
    archive_sha256: str = "",
    source: str | PullSource = "hub",
    environment_digest: str = "",
    public_suite_digest: str = "",
    suite_digest: str = "",
    locked: bool | None = None,
    tree_digest: str = "",
    mutable: bool = False,
    staging_dir: Path | str | None = None,
    ledger_path: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
) -> PulledPackageRecord:
    """Record a pulled or installed package in the execution trust ledger."""
    parse_ref(ref, require_version=True)
    if not _is_valid_digest(package_digest):
        raise ValueError(f"invalid package_digest: {package_digest!r}")
    for field_name, field_value in (
        ("archive_sha256", archive_sha256),
        ("environment_digest", environment_digest),
        ("suite_digest", suite_digest),
        ("public_suite_digest", public_suite_digest),
        ("tree_digest", tree_digest),
    ):
        if field_value and not _is_valid_digest(field_value):
            raise ValueError(f"invalid {field_name}: {field_value!r}")

    resolved_dest = Path(destination).expanduser().resolve()
    inspect_dir = (
        Path(staging_dir).expanduser().resolve()
        if staging_dir is not None
        else resolved_dest
    )
    pull_source = source if isinstance(source, PullSource) else PullSource(str(source))
    lock_file = inspect_dir / LOCK_FILENAME
    effective_locked = (
        bool(locked)
        if locked is not None
        else (inspect_dir.is_dir() and lock_file.is_file() and not lock_file.is_symlink())
    )
    effective_tree_digest = tree_digest
    if (
        not effective_tree_digest
        and inspect_dir.is_dir()
        and not effective_locked
        and (
            (inspect_dir / MANIFEST_FILENAME).is_file()
            or not (inspect_dir / "environment" / ENVIRONMENT_MANIFEST).is_file()
        )
    ):
        effective_tree_digest = _compute_directory_tree_digest(inspect_dir)

    record = PulledPackageRecord(
        ref=ref,
        handle=handle,
        name=name,
        version=version,
        package_digest=package_digest,
        archive_sha256=archive_sha256,
        destination=str(resolved_dest),
        source=pull_source,
        pulled_at=release_registry._now_iso(),
        environment_digest=environment_digest,
        suite_digest=suite_digest,
        public_suite_digest=public_suite_digest,
        locked=effective_locked,
        tree_digest=effective_tree_digest,
        mutable=bool(mutable),
    )
    _write_trust_ledger_record(record, ledger_path=ledger_path, environ=environ)
    return record


def list_pulled_packages(
    *,
    ledger_path: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[PulledPackageRecord, ...]:
    """Return all pulled-package records stored in the execution trust ledger."""
    active_env = os.environ if environ is None else environ
    ledger_file = _resolve_trust_ledger_path(ledger_path, active_env)
    records = _load_trust_ledger(ledger_file)
    return tuple(records[key] for key in sorted(records))


def _match_ledger_record(
    records: Mapping[str, PulledPackageRecord],
    inspection: _TargetInspection,
) -> PulledPackageRecord | None:
    if not records:
        return None

    exact = records.get(str(inspection.resolved_path))
    if exact is not None:
        return exact

    candidate_digests: set[str] = set(inspection.unverified_digests)
    for digest in (
        inspection.package_digest,
        inspection.environment_digest,
        inspection.public_suite_digest,
        inspection.archive_sha256,
        inspection.tree_digest,
    ):
        if digest:
            candidate_digests.add(digest)

    if not candidate_digests:
        return None

    for key in sorted(records):
        record = records[key]
        record_digests = {
            value
            for value in (
                record.package_digest,
                record.environment_digest,
                record.public_suite_digest,
                record.archive_sha256,
                record.tree_digest,
            )
            if value
        }
        if candidate_digests & record_digests:
            return record
    return None


def lookup_pulled_package(
    target_path: str | Path,
    *,
    ledger_path: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> PulledPackageRecord | None:
    """Return the pulled-package ledger record matching ``target_path`` by exact path or digest."""
    active_env = os.environ if environ is None else environ
    ledger_file = _resolve_trust_ledger_path(ledger_path, active_env)
    records = _load_trust_ledger(ledger_file)
    if not records:
        return None
    inspection = _inspect_target_for_trust(Path(target_path))
    return _match_ledger_record(records, inspection)


def add_trust_argument(
    parser: argparse.ArgumentParser,
    *,
    include_base: bool = False,
) -> None:
    """Register ``--trust sha256:<hex>`` (and optional ``--base-trust``) on execution parsers."""
    parser.add_argument(
        "--trust",
        default=None,
        metavar="sha256:<hex>",
        help="Trust a pulled package with this exact sha256:<hex> digest for non-interactive runs.",
    )
    if include_base:
        parser.add_argument(
            "--base-trust",
            dest="base_trust",
            default=None,
            metavar="sha256:<hex>",
            help="Trust a pulled --base package with this exact sha256:<hex> digest for non-interactive runs.",
        )


def verify_execution_trust(
    target_path: str | Path,
    *,
    trust: str | None = None,
    interactive: bool | None = None,
    prompt_fn: Callable[[str], str] | None = None,
    ledger_path: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> str | None:
    """Validate ``--trust`` against on-disk package bytes and enforce the execution trust gate."""
    if trust is not None and not _is_valid_digest(trust):
        raise HubError(
            f"invalid --trust digest {trust!r}: expected 'sha256:<64 lowercase hex characters>'.",
            "pass the exact package digest as '--trust sha256:<hex>' or omit '--trust'.",
            exit_code=EXIT_BAD_INPUT,
            code="invalid_trust_digest",
        )

    active_env = os.environ if environ is None else environ
    ledger_file = _resolve_trust_ledger_path(ledger_path, active_env)
    records = _load_trust_ledger(ledger_file)

    if not records and trust is None:
        return None

    inspection = _inspect_target_for_trust(Path(target_path))
    record = _match_ledger_record(records, inspection)

    if record is None:
        if trust is None:
            return None
        if not inspection.exists:
            raise HubError(
                f"package path not found: {target_path}",
                "verify the package path and try again.",
                exit_code=EXIT_BAD_INPUT,
                code="package_not_found",
            )
        if inspection.tamper_error:
            raise HubError(
                f"cannot verify --trust {trust} for {target_path}: {inspection.tamper_error}",
                "repair or re-pull the package and re-run with its verified digest.",
                exit_code=EXIT_BAD_INPUT,
                code="trust_digest_mismatch",
            )
        actual_digest = inspection.package_digest or inspection.archive_sha256
        if not actual_digest or not secrets.compare_digest(trust, actual_digest):
            raise HubError(
                f"--trust digest {trust} does not match on-disk package at {target_path} "
                f"(computed {actual_digest or 'none'}).",
                f"inspect the package and re-run with '--trust {actual_digest}'."
                if actual_digest
                else "pass a valid package directory, sealed release pair, or packed archive.",
                exit_code=EXIT_BAD_INPUT,
                code="trust_digest_mismatch",
            )
        return trust

    # Matched a pulled-package record: verify on-disk integrity before trusting or prompting.
    if inspection.tamper_error:
        raise HubError(
            f"pulled package {record.ref} failed on-disk integrity verification: {inspection.tamper_error}",
            f"the pulled package may have been modified on disk; re-pull {record.ref} cleanly.",
            exit_code=EXIT_BAD_INPUT,
            code="trust_digest_mismatch",
        )
    if record.locked and not inspection.has_lockfile:
        raise HubError(
            f"pulled package {record.ref} is missing required {LOCK_FILENAME}.",
            f"re-pull {record.ref} cleanly instead of executing a modified copy.",
            exit_code=EXIT_BAD_INPUT,
            code="trust_digest_mismatch",
        )
    if record.mutable:
        if not inspection.exists:
            raise HubError(
                f"package path not found: {target_path}",
                "verify the package path and try again.",
                exit_code=EXIT_BAD_INPUT,
                code="package_not_found",
            )
        if inspection.package_digest:
            verified_digest = inspection.package_digest
        elif inspection.tree_digest:
            verified_digest = inspection.tree_digest
        elif inspection.resolved_path.is_dir():
            verified_digest = _compute_directory_tree_digest(inspection.resolved_path)
        else:
            raise HubError(
                f"could not compute on-disk digest of forked package from {record.ref}.",
                "verify the fork directory contents and try again.",
                exit_code=EXIT_BAD_INPUT,
                code="trust_digest_mismatch",
            )
    else:
        if inspection.package_digest:
            if not secrets.compare_digest(inspection.package_digest, record.package_digest):
                raise HubError(
                    f"on-disk digest of pulled package {record.ref} ({inspection.package_digest}) "
                    f"does not match recorded digest {record.package_digest}.",
                    f"the pulled package was modified on disk; re-pull {record.ref} cleanly.",
                    exit_code=EXIT_BAD_INPUT,
                    code="trust_digest_mismatch",
                )
        elif record.tree_digest:
            actual_tree = inspection.tree_digest or _compute_directory_tree_digest(
                inspection.resolved_path
            )
            if not secrets.compare_digest(actual_tree, record.tree_digest):
                raise HubError(
                    f"pulled package {record.ref} was modified on disk after pull.",
                    f"re-pull {record.ref} cleanly before executing.",
                    exit_code=EXIT_BAD_INPUT,
                    code="trust_digest_mismatch",
                )
        else:
            raise HubError(
                f"could not verify on-disk integrity of pulled package {record.ref}.",
                f"re-pull {record.ref} cleanly before executing.",
                exit_code=EXIT_BAD_INPUT,
                code="trust_digest_mismatch",
            )

        if (
            record.environment_digest
            and inspection.environment_digest
            and not secrets.compare_digest(inspection.environment_digest, record.environment_digest)
        ):
            raise HubError(
                f"on-disk environment digest of pulled package {record.ref} does not match recorded digest.",
                f"re-pull {record.ref} cleanly before executing.",
                exit_code=EXIT_BAD_INPUT,
                code="trust_digest_mismatch",
            )
        if (
            record.public_suite_digest
            and inspection.public_suite_digest
            and not secrets.compare_digest(inspection.public_suite_digest, record.public_suite_digest)
        ):
            raise HubError(
                f"on-disk public suite digest of pulled package {record.ref} does not match recorded digest.",
                f"re-pull {record.ref} cleanly before executing.",
                exit_code=EXIT_BAD_INPUT,
                code="trust_digest_mismatch",
            )

        verified_digest = inspection.package_digest or record.package_digest

    if trust is not None:
        if secrets.compare_digest(trust, verified_digest):
            return trust
        raise HubError(
            f"--trust digest {trust} does not match pulled package {record.ref} "
            f"(expected {verified_digest}).",
            f"inspect the pulled package and re-run with '--trust {verified_digest}'.",
            exit_code=EXIT_BAD_INPUT,
            code="trust_digest_mismatch",
        )

    ci_active = _is_ci_env(active_env)
    is_interactive = (
        (not ci_active) and sys.stdin.isatty()
        if interactive is None
        else (bool(interactive) and not ci_active)
    )
    if not is_interactive:
        raise HubError(
            f"refusing to run pulled package {record.ref} without --trust in non-interactive mode.",
            f"inspect the pulled package and re-run with '--trust {verified_digest}'.",
            exit_code=EXIT_BAD_INPUT,
            code="trust_required",
        )

    if record.mutable:
        prompt_text = (
            f"This runs code forked from @{record.handle}/{record.name} "
            f"({verified_digest}) on your machine, "
            "with access to your files and network. Continue? [y/N] "
        )
    else:
        prompt_text = (
            f"This runs code from @{record.handle}/{record.name} on your machine, "
            "with access to your files and network. Continue? [y/N] "
        )
    reader = input if prompt_fn is None else prompt_fn
    try:
        answer = reader(prompt_text).strip().lower()
    except EOFError:
        answer = ""
    if answer not in {"y", "yes"}:
        raise HubError(
            f"execution of pulled package {record.ref} cancelled.",
            f"inspect the pulled package and re-run with '--trust {verified_digest}' or answer 'y'.",
            exit_code=EXIT_BAD_INPUT,
            code="trust_declined",
        )
    return verified_digest


def _extract_pinned_base_digest(target_path: Path) -> str | None:
    """Return validated ``[base].digest`` from a verified fork directory or packed archive."""
    resolved = target_path.expanduser().resolve()
    manifest: EnvPackageManifest | None = None
    if resolved.is_dir():
        manifest_file = resolved / MANIFEST_FILENAME
        if manifest_file.is_file() and not manifest_file.is_symlink():
            try:
                manifest = load_manifest(manifest_file)
            except (ManifestError, ValidationError, OSError):
                return None
    elif resolved.is_file() and resolved.name.lower().endswith((".tar.gz", ".tgz")):
        try:
            entries = _read_tar_entries(
                resolved,
                max_archive_bytes=MAX_UPLOAD_ARCHIVE_BYTES,
                max_unpacked_bytes=MAX_UPLOAD_ARCHIVE_BYTES,
                label=resolved.name,
                require_gzip=True,
                exit_code=EXIT_BAD_INPUT,
                invalid_code="trust_digest_mismatch",
            )
            raw_manifest = entries.get(MANIFEST_FILENAME)
            if raw_manifest is None:
                top_dirs = {
                    PurePosixPath(member_path).parts[0]
                    for member_path in entries
                    if len(PurePosixPath(member_path).parts) >= 2
                }
                if len(top_dirs) == 1:
                    only_top = next(iter(top_dirs))
                    raw_manifest = entries.get(f"{only_top}/{MANIFEST_FILENAME}")
            if raw_manifest is not None:
                manifest = load_manifest_toml(raw_manifest.decode("utf-8"))
        except (HubError, ManifestError, ValidationError, UnicodeDecodeError, OSError):
            return None
    if manifest is None or manifest.base is None:
        return None
    digest = manifest.base.digest
    return digest if _is_valid_digest(digest) else None


def verify_execution_trust_pair(
    target_path: str | Path,
    *,
    base_path: str | Path | None = None,
    trust: str | None = None,
    base_trust: str | None = None,
    interactive: bool | None = None,
    prompt_fn: Callable[[str], str] | None = None,
    ledger_path: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> str | None:
    """Enforce execution trust for a package target and an optional ``--base`` path."""
    if trust is not None and not _is_valid_digest(trust):
        raise HubError(
            f"invalid --trust digest {trust!r}: expected 'sha256:<64 lowercase hex characters>'.",
            "pass the exact package digest as '--trust sha256:<hex>' or omit '--trust'.",
            exit_code=EXIT_BAD_INPUT,
            code="invalid_trust_digest",
        )
    if base_trust is not None and not _is_valid_digest(base_trust):
        raise HubError(
            f"invalid --base-trust digest {base_trust!r}: expected 'sha256:<64 lowercase hex characters>'.",
            "pass the exact base package digest as '--base-trust sha256:<hex>' or omit '--base-trust'.",
            exit_code=EXIT_BAD_INPUT,
            code="invalid_trust_digest",
        )
    if base_path is None:
        if base_trust is not None:
            raise HubError(
                "--base-trust requires --base.",
                "pass '--base <path>' alongside '--base-trust' or omit '--base-trust'.",
                exit_code=EXIT_BAD_INPUT,
                code="invalid_arguments",
            )
        return verify_execution_trust(
            target_path,
            trust=trust,
            interactive=interactive,
            prompt_fn=prompt_fn,
            ledger_path=ledger_path,
            environ=environ,
        )

    trust_kwargs: dict[str, Any] = {
        "interactive": interactive,
        "prompt_fn": prompt_fn,
        "ledger_path": ledger_path,
        "environ": environ,
    }
    if base_trust is not None:
        verified_target = verify_execution_trust(target_path, trust=trust, **trust_kwargs)
        verify_execution_trust(base_path, trust=base_trust, **trust_kwargs)
        return verified_target

    target_pulled = lookup_pulled_package(
        target_path, ledger_path=ledger_path, environ=environ
    )
    base_pulled = lookup_pulled_package(
        base_path, ledger_path=ledger_path, environ=environ
    )
    if target_pulled is None and base_pulled is not None:
        verified_target = verify_execution_trust(target_path, trust=None, **trust_kwargs)
        verify_execution_trust(base_path, trust=trust, **trust_kwargs)
        return verified_target

    verified_target = verify_execution_trust(target_path, trust=trust, **trust_kwargs)
    pinned_base_digest = (
        _extract_pinned_base_digest(Path(target_path))
        if base_pulled is not None and trust is not None and verified_target is not None
        else None
    )
    verify_execution_trust(base_path, trust=pinned_base_digest, **trust_kwargs)
    return verified_target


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
            member_path = _safe_archive_member_path(info.filename)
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
                member_bytes = _read_bounded_stream(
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


def _extract_metadata_license_candidates(metadata_bytes: bytes) -> list[str]:
    headers = BytesParser(policy=email_default_policy).parsebytes(metadata_bytes)
    candidates: list[str] = []
    for field_name in ("License-Expression", "License"):
        for raw_value in headers.get_all(field_name, []):
            cleaned = " ".join(str(raw_value).split()).strip()
            if cleaned and cleaned.upper() not in _UNSPECIFIED_LICENSES:
                candidates.append(cleaned)

    for raw_classifier in headers.get_all("Classifier", []):
        stripped = str(raw_classifier).strip()
        lowered = stripped.lower()
        mapped = _OSI_CLASSIFIER_SPDX.get(lowered)
        if mapped:
            candidates.append(mapped)
        elif lowered.startswith("license ::") and lowered != _UMBRELLA_OSI_CLASSIFIER:
            candidates.append(stripped)
    return candidates


def inspect_wheel_license(wheel_path: Path) -> WheelLicenseReport:
    """Read wheel ``.dist-info/METADATA`` and classify its declared licence fail-closed."""
    metadata_blobs: list[bytes] = []
    try:
        with zipfile.ZipFile(wheel_path, mode="r") as archive:
            for info in archive.infolist():
                parts = PurePosixPath(info.filename).parts
                if (
                    len(parts) == 2
                    and parts[0].endswith(".dist-info")
                    and parts[1] == "METADATA"
                ):
                    metadata_blobs.append(archive.read(info))
    except (zipfile.BadZipFile, OSError):
        return WheelLicenseReport(
            wheel_name=wheel_path.name,
            status=WheelLicenseStatus.UNLISTED,
            declared_license="",
            warning=f"bundled wheel {wheel_path.name!r} could not be read for licence metadata",
        )

    if not metadata_blobs:
        return WheelLicenseReport(
            wheel_name=wheel_path.name,
            status=WheelLicenseStatus.UNLISTED,
            declared_license="",
            warning=(
                f"bundled wheel {wheel_path.name!r} has no .dist-info/METADATA licence declaration"
            ),
        )

    candidates: list[str] = []
    missing_in_any_metadata = False
    for blob in metadata_blobs:
        blob_candidates = _extract_metadata_license_candidates(blob)
        if not blob_candidates:
            missing_in_any_metadata = True
        candidates.extend(blob_candidates)

    if not candidates:
        return WheelLicenseReport(
            wheel_name=wheel_path.name,
            status=WheelLicenseStatus.UNLISTED,
            declared_license="",
            warning=(
                f"bundled wheel {wheel_path.name!r} has missing or unspecified licence metadata"
            ),
        )

    refused_hit: tuple[str, HostingPolicy] | None = None
    unlisted_candidate: str | None = None
    private_candidate: str | None = None
    hosted_candidate: str | None = None

    for candidate in candidates:
        rule = LICENSE_TABLE.get(candidate)
        if rule is not None:
            if rule.hosting is HostingPolicy.REFUSED:
                refused_hit = (candidate, HostingPolicy.REFUSED)
            elif rule.hosting is HostingPolicy.BYO_ONLY:
                if refused_hit is None or refused_hit[1] is not HostingPolicy.REFUSED:
                    refused_hit = (candidate, HostingPolicy.BYO_ONLY)
            elif rule.hosting is HostingPolicy.PRIVATE:
                if private_candidate is None:
                    private_candidate = candidate
            elif hosted_candidate is None:
                hosted_candidate = candidate
            continue

        # Compound expressions or free text: check for explicitly refused/byo_only tokens.
        token_refused: tuple[str, HostingPolicy] | None = None
        for token in _SPDX_TOKEN_RE.findall(candidate):
            token_rule = LICENSE_TABLE.get(token)
            if token_rule is None:
                continue
            if token_rule.hosting is HostingPolicy.REFUSED:
                token_refused = (token, HostingPolicy.REFUSED)
                break
            if token_rule.hosting is HostingPolicy.BYO_ONLY and token_refused is None:
                token_refused = (token, HostingPolicy.BYO_ONLY)

        if token_refused is not None:
            if refused_hit is None or (
                token_refused[1] is HostingPolicy.REFUSED
                and refused_hit[1] is not HostingPolicy.REFUSED
            ):
                refused_hit = token_refused
        elif unlisted_candidate is None:
            unlisted_candidate = candidate

    if refused_hit is not None:
        return WheelLicenseReport(
            wheel_name=wheel_path.name,
            status=WheelLicenseStatus.REFUSED,
            declared_license=refused_hit[0],
            hosting=refused_hit[1],
        )

    if unlisted_candidate is not None:
        return WheelLicenseReport(
            wheel_name=wheel_path.name,
            status=WheelLicenseStatus.UNLISTED,
            declared_license=unlisted_candidate,
            warning=(
                f"bundled wheel {wheel_path.name!r} declares unlisted licence {unlisted_candidate!r}"
            ),
        )

    if missing_in_any_metadata or len(metadata_blobs) > 1:
        return WheelLicenseReport(
            wheel_name=wheel_path.name,
            status=WheelLicenseStatus.UNLISTED,
            declared_license="",
            warning=(
                f"bundled wheel {wheel_path.name!r} has ambiguous or incomplete .dist-info/METADATA"
            ),
        )

    if private_candidate is not None:
        return WheelLicenseReport(
            wheel_name=wheel_path.name,
            status=WheelLicenseStatus.ALLOWED,
            declared_license=private_candidate,
            hosting=HostingPolicy.PRIVATE,
        )

    assert hosted_candidate is not None
    return WheelLicenseReport(
        wheel_name=wheel_path.name,
        status=WheelLicenseStatus.ALLOWED,
        declared_license=hosted_candidate,
        hosting=HostingPolicy.HOSTED,
    )


def _enforce_wheel_license(
    wheel_path: Path,
    *,
    visibility: PushVisibility,
    role: str,
) -> str | None:
    license_report = inspect_wheel_license(wheel_path)
    if license_report.status is WheelLicenseStatus.REFUSED:
        error_code = (
            "license_byo_only"
            if license_report.hosting is HostingPolicy.BYO_ONLY
            else "license_unverified"
        )
        raise HubError(
            f"bundled {role} wheel {wheel_path.name!r} has disallowed licence "
            f"{license_report.declared_license!r} for push.",
            "replace or update the wheel with a hosted-compatible SPDX licence.",
            exit_code=EXIT_BAD_INPUT,
            code=error_code,
        )
    if (
        license_report.status is WheelLicenseStatus.ALLOWED
        and visibility is PushVisibility.PUBLIC
        and license_report.hosting is not HostingPolicy.HOSTED
    ):
        hosting_label = (
            license_report.hosting.value if license_report.hosting is not None else "non-hosted"
        )
        raise HubError(
            f"bundled {role} wheel {wheel_path.name!r} declares licence "
            f"{license_report.declared_license!r} ({hosting_label}), which is not allowed for public push.",
            "use a hosted-compatible SPDX licence in wheel metadata or push privately.",
            exit_code=EXIT_BAD_INPUT,
            code="license_unverified",
        )
    if (
        license_report.status is WheelLicenseStatus.UNLISTED
        and visibility is PushVisibility.PUBLIC
    ):
        declared = license_report.declared_license or "unspecified"
        raise HubError(
            f"bundled {role} wheel {wheel_path.name!r} has unlisted or missing licence metadata "
            f"({declared}), which is not allowed for public push.",
            "declare a hosted-compatible SPDX licence in wheel metadata (e.g. pyproject.toml [project].license) "
            "or push privately.",
            exit_code=EXIT_BAD_INPUT,
            code="license_unverified",
        )
    return license_report.warning


def _download_wheels_with_pip(
    requirements_lock_path: Path,
    dest_dir: Path,
    *,
    environ: Mapping[str, str] | None = None,
) -> list[Path]:
    active_env = os.environ if environ is None else environ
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
            env=_scrubbed_build_env(active_env, allow_pip=True),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise HubError(
            f"failed to download hash-pinned wheels with pip: {outbound.redact_outbound_text(str(exc))}",
            "ensure pip is installed or pass '--wheelhouse DIR' for offline wheels.",
            exit_code=EXIT_BAD_INPUT,
            code="dependency_download_failed",
        ) from exc
    if completed.returncode != 0:
        raw_detail = " ".join((completed.stderr or completed.stdout).split())
        detail = outbound.redact_outbound_text(raw_detail)[:300]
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
            (wheel_file, release_registry._sha256_file(wheel_file))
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
    visibility: PushVisibility = PushVisibility.PRIVATE,
    allow_network: bool = True,
    offline_code: str = "local_only",
    environ: Mapping[str, str] | None = None,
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
        elif not allow_network:
            if offline_code == "local_only":
                raise HubError(
                    f"refusing to download {REQUIREMENTS_LOCK_FILENAME} dependencies over the network under --local-only.",
                    "pass '--wheelhouse DIR' with pre-downloaded pure-Python wheels or remove '--local-only'.",
                    exit_code=EXIT_BAD_INPUT,
                    code="local_only",
                )
            raise HubError(
                f"refusing to download {REQUIREMENTS_LOCK_FILENAME} dependencies over the network while {_mode.KILL_SWITCH} is off.",
                f"pass '--wheelhouse DIR' with pre-downloaded pure-Python wheels or unset {_mode.KILL_SWITCH}.",
                exit_code=EXIT_BAD_INPUT,
                code="telemetry_off",
            )
        else:
            raw_downloaded = _download_wheels_with_pip(
                requirements_lock_path,
                download_dir,
                environ=environ,
            )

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
            actual_sha = release_registry._sha256_file(candidate)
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
            wheel_warning = _enforce_wheel_license(
                candidate,
                visibility=visibility,
                role="dependency",
            )
            if wheel_warning is not None:
                warnings.append(wheel_warning)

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


def _write_deterministic_wheel(
    dest_wheel_path: Path,
    entries: Mapping[str, bytes],
    *,
    record_path: str | None,
) -> None:
    payload = dict(entries)
    if record_path is not None:
        record_lines: list[str] = []
        for member_path, data in sorted(payload.items()):
            digest = (
                base64.urlsafe_b64encode(hashlib.sha256(data).digest())
                .rstrip(b"=")
                .decode("ascii")
            )
            record_lines.append(f"{member_path},sha256={digest},{len(data)}")
        record_lines.append(f"{record_path},,")
        payload[record_path] = ("\n".join(record_lines) + "\n").encode("utf-8")

    dest_wheel_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(
        dest_wheel_path, mode="w", compression=zipfile.ZIP_DEFLATED
    ) as archive:
        for member_path, data in sorted(payload.items()):
            info = zipfile.ZipInfo(member_path, date_time=_FIXED_ZIP_TIME)
            archive.writestr(info, data)


def _build_wheel_directly(
    source_root: Path,
    manifest: EnvPackageManifest,
    selection: FileSelection,
    out_dir: Path,
) -> Path:
    """Assemble a deterministic PEP 427 pure-Python wheel when no build config exists."""
    del source_root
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
    _write_deterministic_wheel(wheel_path, entries, record_path=f"{dist_info}/RECORD")
    return wheel_path


def _copy_for_wheel_build(selection: FileSelection, dest_dir: Path) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    for decision in selection.suite_files:
        if decision.path.lower().endswith(".whl"):
            continue
        target_file = dest_dir / decision.path
        target_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(decision.source_path, target_file)


def _build_local_wheel(
    source_root: Path,
    manifest: EnvPackageManifest,
    selection: FileSelection,
    out_dir: Path,
    *,
    wheel_builder: Callable[[Path, Path], Path] | None,
    environ: Mapping[str, str] | None = None,
) -> Path:
    active_env = os.environ if environ is None else environ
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
        _copy_for_wheel_build(selection, build_copy)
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
                env=_scrubbed_build_env(active_env, allow_pip=False),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise HubError(
                f"local wheel build failed: {outbound.redact_outbound_text(str(exc))}",
                "install 'build' and your declared build backend, then re-run 'alk env push'.",
                exit_code=EXIT_BAD_INPUT,
                code="wheel_build_failed",
            ) from exc

        if completed.returncode != 0:
            raw_detail = " ".join((completed.stderr or completed.stdout).split())
            detail = outbound.redact_outbound_text(raw_detail)[:300]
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
    public_paths: set[str] = set()
    public_hashes: set[str] = set()
    for decision in selection.environment_files:
        parts = PurePosixPath(decision.path).parts
        public_paths.add(decision.path)
        for index in range(1, max(1, len(parts) - 1)):
            public_paths.add("/".join(parts[index:]))
        digest = (
            decision.sha256
            if decision.sha256 is not None
            else release_registry._sha256_file(decision.source_path)
        )
        public_hashes.add(digest)

    withheld_paths: set[str] = set()
    withheld_suffixes: set[str] = set()
    withheld_content_hashes: set[str] = set()
    for decision in selection.withheld_files:
        withheld_paths.add(decision.path)
        parts = PurePosixPath(decision.path).parts
        for prefix in ("src/", "lib/"):
            if decision.path.startswith(prefix):
                withheld_paths.add(decision.path[len(prefix) :])
        for index in range(1, max(1, len(parts) - 1)):
            suffix = "/".join(parts[index:])
            if suffix not in public_paths:
                withheld_suffixes.add(suffix)
        size = (
            decision.size
            if decision.size is not None
            else decision.source_path.stat().st_size
        )
        if size > 0:
            digest = (
                decision.sha256
                if decision.sha256 is not None
                else release_registry._sha256_file(decision.source_path)
            )
            if digest not in public_hashes:
                withheld_content_hashes.add(digest)

    compiled_withheld = tuple(_compile_glob(pattern) for pattern in manifest.withheld)
    withheld_entrypoints = _declared_withheld_entrypoints(manifest)

    def _is_excluded_member(member_path: str) -> bool:
        filename = PurePosixPath(member_path).name
        if filename in STRIPPED_FILE_NAMES or secret_text(member_path):
            return True
        if member_path in withheld_paths or member_path in withheld_suffixes:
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
            member_path = _safe_archive_member_path(info.filename)
            parts = PurePosixPath(member_path).parts
            is_dist_info = len(parts) == 2 and parts[0].endswith(".dist-info")
            if is_dist_info:
                dist_info_dir = parts[0]
                if parts[1] == "RECORD":
                    record_path = member_path
                    continue
            if _is_excluded_member(member_path):
                continue
            data = source_zip.read(info)
            if (
                not is_dist_info
                and data
                and hashlib.sha256(data).hexdigest() in withheld_content_hashes
            ):
                continue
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
    _write_deterministic_wheel(dest_wheel_path, kept_entries, record_path=record_path)


# ---------------------------------------------------------------------------
# Input extraction (directory, packed archive, or sdist .tar.gz/.zip)
# ---------------------------------------------------------------------------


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
                member_path = _safe_archive_member_path(info.filename)
                if member_path in seen_members:
                    raise HubError(
                        f"sdist archive contains duplicate entry {member_path!r}.",
                        "recreate the source archive without duplicate paths.",
                        exit_code=EXIT_BAD_INPUT,
                        code="package_unsafe_path",
                    )
                seen_members.add(member_path)
                with archive.open(info, mode="r") as stream:
                    data = _read_bounded_stream(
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
        entries = _read_tar_entries(
            archive_path,
            max_archive_bytes=max_archive_bytes,
            max_unpacked_bytes=max_archive_bytes,
            max_members=MAX_ARCHIVE_MEMBERS,
            label=archive_path.name,
            require_gzip=False,
            exit_code=EXIT_BAD_INPUT,
            invalid_code="package_invalid",
        )
        _write_entries_to_directory(entries, extract_dir)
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


def _archive_has_package_lock(
    archive_path: Path,
    *,
    max_archive_bytes: int = MAX_UPLOAD_ARCHIVE_BYTES,
    max_members: int = MAX_ARCHIVE_MEMBERS,
) -> bool:
    if not archive_path.name.lower().endswith((".tar.gz", ".tgz")):
        return False
    member_count = 0
    try:
        with archive_path.open("rb") as raw_fh:
            with _open_decompressed_stream(raw_fh, require_gzip=True) as decompressed:
                bounded = _BoundedDecompressStream(
                    decompressed,
                    max_unpacked_bytes=max_archive_bytes,
                    label=archive_path.name,
                    exit_code=EXIT_BAD_INPUT,
                )
                with tarfile.open(fileobj=bounded, mode="r|") as archive:
                    while True:
                        member = archive.next()
                        if member is None:
                            break
                        member_count += 1
                        bounded.seen_members = member_count
                        if member_count > max_members:
                            raise HubError(
                                f"archive member count exceeds limit ({max_members}).",
                                "reduce file count in the archive and try again.",
                                exit_code=EXIT_BAD_INPUT,
                                code="package_too_large",
                            )
                        cleaned = member.name
                        while cleaned.startswith("./"):
                            cleaned = cleaned[2:]
                        if cleaned == LOCK_FILENAME:
                            return True
    except HubError:
        raise
    except (tarfile.TarError, gzip.BadGzipFile, EOFError, OSError):
        return False
    return False


def _read_verified_package(
    archive_path: Path,
    *,
    expected_digest: str | None = None,
    expected_archive_sha256: str | None = None,
    max_unpacked_bytes: int | None = None,
    max_archive_bytes: int = MAX_UPLOAD_ARCHIVE_BYTES,
    exit_code: int = EXIT_REJECTED,
    invalid_code: str = "package_integrity_error",
) -> Any:
    streaming_unpacked_limit = (
        max_unpacked_bytes
        if max_unpacked_bytes is not None
        else MAX_UPLOAD_ARCHIVE_BYTES
    )
    _read_tar_entries(
        archive_path,
        max_archive_bytes=max_archive_bytes,
        max_unpacked_bytes=streaming_unpacked_limit,
        max_members=MAX_ARCHIVE_MEMBERS,
        label=archive_path.name,
        require_gzip=True,
        exit_code=exit_code,
        invalid_code=invalid_code,
    )
    try:
        return read_package(
            archive_path,
            expected_digest=expected_digest,
            expected_archive_sha256=expected_archive_sha256,
            max_unpacked_bytes=max_unpacked_bytes,
            max_archive_bytes=max_archive_bytes,
        )
    except PackageSizeError as exc:
        raise HubError(
            str(exc),
            "reduce or verify package size below limits and try again.",
            exit_code=exit_code,
            code="package_too_large",
        ) from exc
    except SecretFileError as exc:
        raise HubError(
            str(exc),
            "refusing package archive containing secret material.",
            exit_code=exit_code,
            code="package_contains_secret",
        ) from exc
    except PackageIntegrityError as exc:
        if exit_code == EXIT_REJECTED:
            raise _map_package_integrity_error(exc) from exc
        raise HubError(
            str(exc),
            "fix package integrity issues and re-pack before pushing.",
            exit_code=exit_code,
            code=invalid_code,
        ) from exc
    except PackageError as exc:
        raise HubError(
            f"package archive verification failed: {exc}",
            "re-pack, re-pull, or verify the published version.",
            exit_code=exit_code,
            code=invalid_code,
        ) from exc


def _materialize_input_source(
    source_path: Path,
    scratch: Path,
    *,
    max_archive_bytes: int,
    max_unpacked_bytes: int | None = None,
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

    archive_size = source_path.stat().st_size
    if archive_size > max_archive_bytes:
        raise HubError(
            f"archive size ({_format_byte_size(archive_size)}) exceeds the "
            f"{_format_byte_size(max_archive_bytes)} upload limit.",
            "reduce package size below 200 MiB and try again.",
            exit_code=EXIT_BAD_INPUT,
            code="package_too_large",
        )

    if _archive_has_package_lock(source_path, max_archive_bytes=max_archive_bytes):
        loaded = _read_verified_package(
            source_path,
            max_unpacked_bytes=max_unpacked_bytes,
            max_archive_bytes=max_archive_bytes,
            exit_code=EXIT_BAD_INPUT,
            invalid_code="package_invalid",
        )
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
    visibility: PushVisibility = PushVisibility.PRIVATE,
    allow_network: bool = True,
    offline_code: str = "local_only",
    environ: Mapping[str, str] | None = None,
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
            if visibility is PushVisibility.PUBLIC and decision.path.lower().endswith(".whl"):
                wheel_warning = _enforce_wheel_license(
                    dest,
                    visibility=visibility,
                    role="bundled",
                )
                if wheel_warning is not None:
                    warnings.append(wheel_warning)
        return warnings

    unpacked_limit = (
        max_unpacked_bytes
        if max_unpacked_bytes is not None
        else MAX_PYTHON_WHEEL_UNPACKED_BYTES
    )

    prebuilt_package_wheels: list[Path] = []
    source_dep_wheels: list[tuple[str, Path]] = []
    for decision in selection.suite_files:
        parts = PurePosixPath(decision.path).parts
        name_lower = parts[-1].lower()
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
        if rel_lower.endswith(".whl"):
            if len(parts) == 3 and parts[0] == WHEELS_DIRNAME and parts[1] == "deps":
                source_dep_wheels.append((decision.path, decision.source_path))
                continue
            if len(parts) == 2 and parts[0] == WHEELS_DIRNAME:
                prebuilt_package_wheels.append(decision.source_path)
                continue
            raise HubError(
                f"unexpected wheel file {decision.path!r} outside '{WHEELS_DIRNAME}/' or '{DEPENDENCY_WHEELS_SUBDIR}/'.",
                "remove stray .whl files from the package directory and pin dependencies in requirements.lock.",
                exit_code=EXIT_BAD_INPUT,
                code="wheel_not_supported",
            )
        dest = staged_dir / decision.path
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(decision.source_path, dest)

    requirements_lock_path = source_root / REQUIREMENTS_LOCK_FILENAME
    if source_dep_wheels:
        if not requirements_lock_path.is_file():
            raise HubError(
                f"unpinned dependency wheel {source_dep_wheels[0][0]!r} is not allowed without {REQUIREMENTS_LOCK_FILENAME}.",
                f"remove pre-existing wheels under '{DEPENDENCY_WHEELS_SUBDIR}/' or pin them in {REQUIREMENTS_LOCK_FILENAME}.",
                exit_code=EXIT_BAD_INPUT,
                code="dependency_unpinned",
            )
        pinned_by_key = {
            (req.normalized_name, req.version): req
            for req in parse_requirements_lock(requirements_lock_path)
        }
        for rel_path, dep_wheel_path in source_dep_wheels:
            dist_name, dist_version = _parse_wheel_filename(dep_wheel_path.name)
            requirement = pinned_by_key.get((dist_name, dist_version))
            if requirement is None:
                raise HubError(
                    f"pre-existing dependency wheel {rel_path!r} is not pinned in {REQUIREMENTS_LOCK_FILENAME}.",
                    f"remove {rel_path!r} or pin it with '--hash=sha256:...' in {REQUIREMENTS_LOCK_FILENAME}.",
                    exit_code=EXIT_BAD_INPUT,
                    code="dependency_unpinned",
                )
            actual_sha = release_registry._sha256_file(dep_wheel_path)
            if actual_sha not in requirement.sha256_hashes:
                raise HubError(
                    f"sha256 hash mismatch for pre-existing dependency wheel {rel_path!r}.",
                    f"replace {rel_path!r} or update its '--hash=sha256:...' pin in {REQUIREMENTS_LOCK_FILENAME}.",
                    exit_code=EXIT_BAD_INPUT,
                    code="dependency_hash_mismatch",
                )

    has_build_config = (
        (source_root / "pyproject.toml").is_file()
        or (source_root / "setup.py").is_file()
    )
    if wheel_builder is not None or has_build_config or not prebuilt_package_wheels:
        with tempfile.TemporaryDirectory(prefix="alk-wheel-out-") as wheel_out_tmp:
            built_wheel = _build_local_wheel(
                source_root,
                manifest,
                selection,
                Path(wheel_out_tmp),
                wheel_builder=wheel_builder,
                environ=environ,
            )
            validate_pure_python_wheel(built_wheel, max_unpacked_bytes=unpacked_limit)
            target_wheel = staged_dir / WHEELS_DIRNAME / built_wheel.name
            _sanitize_built_wheel(built_wheel, target_wheel, manifest, selection)
    elif len(prebuilt_package_wheels) == 1:
        prebuilt_wheel = prebuilt_package_wheels[0]
        validate_pure_python_wheel(prebuilt_wheel, max_unpacked_bytes=unpacked_limit)
        target_wheel = staged_dir / WHEELS_DIRNAME / prebuilt_wheel.name
        _sanitize_built_wheel(prebuilt_wheel, target_wheel, manifest, selection)
    else:
        raise HubError(
            f"found {len(prebuilt_package_wheels)} pre-built wheels under '{WHEELS_DIRNAME}/' without build configuration.",
            "keep at most one pre-built package wheel under 'wheels/' or add pyproject.toml.",
            exit_code=EXIT_BAD_INPUT,
            code="wheel_not_supported",
        )

    pkg_wheel_warning = _enforce_wheel_license(
        target_wheel,
        visibility=visibility,
        role="package",
    )
    if pkg_wheel_warning is not None:
        warnings.append(pkg_wheel_warning)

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
            visibility=visibility,
            allow_network=allow_network,
            offline_code=offline_code,
            environ=environ,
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
        try:
            response = self._client.get(url, headers=self._headers)
        except httpx.TimeoutException as exc:
            raise TimeoutError(str(exc)) from exc
        except (httpx.NetworkError, httpx.RemoteProtocolError) as exc:
            raise ConnectionError(str(exc)) from exc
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


def _is_private_name_conflict(
    http_err: _HubHttpError,
    *,
    visibility: PushVisibility,
) -> bool:
    if visibility is not PushVisibility.PUBLIC or http_err.status_code not in (400, 409):
        return False
    err_code = (getattr(http_err, "code", "") or "").strip().lower()
    if err_code in _PRIVATE_NAME_CONFLICT_CODES:
        return True
    if http_err.status_code == 409 and err_code != "version_exists":
        raw_msg = (
            str(http_err.body.get("message") or "").strip().lower()
            if isinstance(getattr(http_err, "body", None), Mapping)
            else ""
        )
        if "private" in raw_msg and any(
            keyword in raw_msg
            for keyword in ("entry", "name", "exist", "public", "visibility")
        ):
            return True
    return False


def _is_org_key_auth_refusal(
    http_err: _HubHttpError,
    *,
    visibility: PushVisibility,
) -> bool:
    if visibility is not PushVisibility.PUBLIC or http_err.status_code not in (401, 403):
        return False
    err_code = (getattr(http_err, "code", "") or "").strip().lower()
    if err_code in _ORG_KEY_REFUSAL_CODES:
        return True
    raw_msg = (
        str(http_err.body.get("message") or "").strip().lower()
        if isinstance(getattr(http_err, "body", None), Mapping)
        else ""
    )
    return any(
        phrase in raw_msg
        for phrase in (
            "organization key",
            "organization api key",
            "org key",
            "system key",
            "hubtoken",
            "hub token",
        )
    )


def _classify_public_review_status(submission: Mapping[str, Any]) -> ReviewStatus:
    raw_review = submission.get("review_status")
    if not isinstance(raw_review, str) or not raw_review.strip():
        raw_review = submission.get("review_state")
    if isinstance(raw_review, str) and raw_review.strip():
        normalized = raw_review.strip().lower()
        try:
            parsed = ReviewStatus(normalized)
        except ValueError:
            if any(token in normalized for token in ("wait", "pending", "review")):
                return ReviewStatus.WAITING_FOR_REVIEW
            return ReviewStatus.APPROVED
        if parsed in _WAITING_REVIEW_STATUSES:
            return ReviewStatus.WAITING_FOR_REVIEW
        if parsed is ReviewStatus.REJECTED:
            return ReviewStatus.REJECTED
        if parsed in _APPROVED_REVIEW_STATUSES:
            return ReviewStatus.APPROVED

    if "published_at" in submission and submission.get("published_at") is None:
        return ReviewStatus.WAITING_FOR_REVIEW
    return ReviewStatus.APPROVED


def _upload_and_wait_submission(
    *,
    packed: PackedPackage,
    manifest: EnvPackageManifest,
    visibility: PushVisibility,
    base_url: str,
    api_key: str = "",
    secret_key: str = "",
    hub_token: str = "",
    environ: Mapping[str, str],
    files_sent: tuple[str, ...],
    warnings: tuple[str, ...],
    local_certificate: Mapping[str, Any],
) -> PushResult:
    if visibility is PushVisibility.PUBLIC:
        secret_plan = _auth_secret_plan(hub_token=hub_token)
        headers = _hub_token_headers(hub_token)
    else:
        secret_plan = _auth_secret_plan(api_key, secret_key)
        headers = _platform_headers(api_key, secret_key, environ)
    declared_secrets = tuple(
        value for value in secret_plan.values.values() if isinstance(value, str) and value
    )
    push_cmd = "alk env push --public" if visibility is PushVisibility.PUBLIC else "alk env push"
    submissions_url = f"{base_url}{SUBMISSIONS_ENDPOINT}"
    timeout = httpx.Timeout(harness_submit.BUNDLE_UPLOAD_TIMEOUT, connect=30.0)

    try:
        with httpx.Client(
            timeout=timeout,
            trust_env=not _is_loopback_url(base_url),
        ) as client:
            with packed.archive_path.open("rb") as archive_stream:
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
                            archive_stream,
                            "application/gzip",
                        )
                    },
                )
            if response.status_code == 404:
                http_err = _extract_error_from_response(response)
                if _classify_404_is_feature_disabled(http_err):
                    if visibility is PushVisibility.PUBLIC:
                        raise HubError(
                            "public community publishing is not enabled for this deployment (HTTP 404).",
                            "ask your deployment administrator to enable ENV_HUB_PUBLIC_PUBLISH "
                            "or publish locally with '--registry DIR'.",
                            exit_code=EXIT_REJECTED,
                            code="feature_not_enabled",
                        )
                    raise HubError(
                        "private registry is not enabled for this deployment (HTTP 404).",
                        "ask your deployment administrator to enable ENV_HUB_PRIVATE_PUBLISH "
                        "or publish locally with '--registry DIR'.",
                        exit_code=EXIT_REJECTED,
                        code="feature_not_enabled",
                    )
                reason = _redact_text_with_secrets(
                    harness_submit._platform_reason(http_err, secret_plan),
                    declared_secrets,
                )
                err_code = (getattr(http_err, "code", "") or "").strip().lower() or "not_found"
                raise HubError(
                    f"hub submission failed: {reason or 'HTTP 404'}",
                    "verify the publisher handle and access permissions, or publish locally with '--registry DIR'.",
                    exit_code=EXIT_REJECTED,
                    code=err_code,
                )
            if response.status_code < 200 or response.status_code >= 300:
                http_err = _extract_error_from_response(response)
                reason = _redact_text_with_secrets(
                    harness_submit._platform_reason(http_err, secret_plan),
                    declared_secrets,
                )
                detail = reason or f"HTTP {response.status_code}"
                err_code = (getattr(http_err, "code", "") or "").strip().lower()
                if _is_org_key_auth_refusal(http_err, visibility=visibility):
                    raise HubError(
                        f"organization API keys cannot be used for public push ({detail}); "
                        f"use an omega_hub Hub token in {HUB_TOKEN_ENV_VAR}.",
                        f"create an omega_hub Hub token, export {HUB_TOKEN_ENV_VAR}, "
                        "and re-run 'alk env push --public'.",
                        exit_code=EXIT_REJECTED,
                        code=err_code or "org_key_not_allowed",
                    )
                if _is_private_name_conflict(http_err, visibility=visibility):
                    raise HubError(
                        f"{manifest.name} already exists privately; a public push needs a "
                        f"different name ({detail}).",
                        f"choose a different 'name' in {MANIFEST_FILENAME} and re-run '{push_cmd}'.",
                        exit_code=EXIT_REJECTED,
                        code=err_code or "name_exists_privately",
                    )
                if response.status_code == 409:
                    next_step = (
                        f"bump 'version' in {MANIFEST_FILENAME} and re-run '{push_cmd}'."
                    )
                elif visibility is PushVisibility.PUBLIC and response.status_code == 401:
                    next_step = (
                        f"verify or rotate your omega_hub Hub token in {HUB_TOKEN_ENV_VAR} "
                        "and re-run 'alk env push --public'."
                    )
                else:
                    next_step = f"fix the reported issue and re-run '{push_cmd}'."
                raise HubError(
                    f"hub submission failed: {detail}",
                    next_step,
                    exit_code=EXIT_REJECTED,
                    code=err_code or f"http_{response.status_code}",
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
        reason = _redact_text_with_secrets(
            harness_submit._platform_reason(exc, secret_plan),
            declared_secrets,
        )
        raise HubError(
            f"hosted certification polling failed: {reason or f'HTTP {exc.status_code}'}",
            "check submission status on the platform and try again.",
            exit_code=EXIT_REJECTED,
            code=getattr(exc, "code", "") or f"http_{exc.status_code}",
        ) from None
    except (httpx.HTTPError, ConnectionError, TimeoutError) as exc:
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

    submission_body = _redact_json_value(terminal_document["submission"], declared_secrets)
    terminal_state = terminal_document["status"]["state"]
    if terminal_state != "completed":
        reason = _redact_text_with_secrets(
            _extract_hosted_rejection_reason(submission_body, secret_plan),
            declared_secrets,
        )
        rejected_result = PushResult(
            status=PushStatus.REJECTED.value,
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

    if visibility is PushVisibility.PUBLIC:
        review_outcome = _classify_public_review_status(submission_body)
        if review_outcome is ReviewStatus.REJECTED:
            raw_note = submission_body.get("review_note")
            note_text = (
                _redact_text_with_secrets(str(raw_note), declared_secrets).strip()
                if isinstance(raw_note, str) and raw_note.strip()
                else ""
            )
            reason = note_text or _redact_text_with_secrets(
                _extract_hosted_rejection_reason(submission_body, secret_plan),
                declared_secrets,
            )
            rejected_result = PushResult(
                status=PushStatus.REJECTED.value,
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
                f"public review rejected {manifest.ref.canonical}: {reason}",
                f"address the review feedback, bump 'version' in {MANIFEST_FILENAME}, "
                "and re-run 'alk env push --public'.",
                exit_code=EXIT_REJECTED,
                code="review_rejected",
                payload=rejected_result.to_dict(),
            )
        if review_outcome is ReviewStatus.WAITING_FOR_REVIEW:
            return PushResult(
                status=PushStatus.WAITING_FOR_REVIEW.value,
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

    return PushResult(
        status=PushStatus.CERTIFIED.value,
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
    if visibility is PushVisibility.PUBLIC and manifest.kind is PackageKind.BUNDLE_V2:
        raise HubError(
            "bundle_v2 packages contain agent source and cannot be pushed with public visibility.",
            "push bundle_v2 packages privately (or with team/org visibility) instead.",
            exit_code=EXIT_BAD_INPUT,
            code="package_contains_agent",
        )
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


def _check_public_agent_free(
    source_root: Path,
    manifest: EnvPackageManifest,
    *,
    visibility: PushVisibility,
) -> None:
    if visibility is not PushVisibility.PUBLIC:
        return
    if manifest.kind is PackageKind.BUNDLE_V2:
        raise HubError(
            "bundle_v2 packages contain agent source and cannot be pushed with public visibility.",
            "push bundle_v2 packages privately (or with team/org visibility) instead.",
            exit_code=EXIT_BAD_INPUT,
            code="package_contains_agent",
        )
    if manifest.kind is not PackageKind.RELEASE_PAIR or manifest.release is None:
        return

    resolved_root = source_root.resolve()
    release_root = (resolved_root / manifest.release.root).resolve()
    if release_root != resolved_root and resolved_root not in release_root.parents:
        raise HubError(
            f"[release].root {manifest.release.root!r} escapes the package directory.",
            "set [release].root inside the package and run 'alk env doctor'.",
            exit_code=EXIT_BAD_INPUT,
            code="manifest_invalid",
        )

    manifest_candidates = (
        release_root / "environment" / ENVIRONMENT_MANIFEST,
        release_root / ENVIRONMENT_MANIFEST,
        release_root / "environment.json",
        release_root / "environment" / "environment.json",
    )
    for candidate in manifest_candidates:
        if candidate.is_symlink() or not candidate.is_file():
            continue
        try:
            raw = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(raw, Mapping):
            continue
        rel_label = candidate.relative_to(resolved_root).as_posix()
        if raw.get("source") is not None:
            raise HubError(
                f"release_pair manifest {rel_label!r} declares an agent 'source' reference, "
                "which is not allowed for public push.",
                "remove agent source references from the environment release or push privately.",
                exit_code=EXIT_BAD_INPUT,
                code="package_contains_agent",
            )
        raw_handlers = raw.get("handlers")
        has_customer_source = False
        if isinstance(raw_handlers, Mapping):
            has_customer_source = any(
                entry == HandlerMode.CUSTOMER_SOURCE.value
                or (
                    isinstance(entry, Mapping)
                    and entry.get("mode") == HandlerMode.CUSTOMER_SOURCE.value
                )
                for entry in raw_handlers.values()
            )
        elif isinstance(raw_handlers, list):
            has_customer_source = any(
                entry == HandlerMode.CUSTOMER_SOURCE.value
                or (
                    isinstance(entry, Mapping)
                    and entry.get("mode") == HandlerMode.CUSTOMER_SOURCE.value
                )
                for entry in raw_handlers
            )
        if has_customer_source:
            raise HubError(
                f"release_pair manifest {rel_label!r} declares '{HandlerMode.CUSTOMER_SOURCE.value}' "
                "handlers, which are not allowed for public push.",
                "remove customer_source handlers from the environment release or push privately.",
                exit_code=EXIT_BAD_INPUT,
                code="package_contains_agent",
            )

    for world_meta in (
        release_root / "environment" / "world" / "world.json",
        release_root / "world" / "world.json",
    ):
        if world_meta.is_symlink() or not world_meta.is_file():
            continue
        try:
            raw_world = json.loads(world_meta.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if isinstance(raw_world, Mapping) and raw_world.get("source_root"):
            rel_label = world_meta.relative_to(resolved_root).as_posix()
            raise HubError(
                f"release_pair world metadata {rel_label!r} declares 'source_root', "
                "which is not allowed for public push.",
                "remove agent source references from the world snapshot or push privately.",
                exit_code=EXIT_BAD_INPUT,
                code="package_contains_agent",
            )


def _resolve_push_visibility(
    *,
    visibility: PushVisibility | None,
    public: bool,
) -> PushVisibility:
    if visibility is None:
        return PushVisibility.PUBLIC if public else PushVisibility.PRIVATE
    if public and visibility is not PushVisibility.PUBLIC:
        raise HubError(
            f"cannot combine '--public' with '--visibility {visibility.value}'.",
            "pass either '--public' or '--visibility ...', not both.",
            exit_code=EXIT_BAD_INPUT,
            code="invalid_arguments",
        )
    return visibility


def push_package(
    source: str | Path = ".",
    *,
    expected_ref: str | None = None,
    yes: bool = False,
    local_only: bool = False,
    registry_dir: str | Path | None = None,
    visibility: PushVisibility | None = None,
    public: bool = False,
    org: str | None = None,
    team: str | None = None,
    base: str | Path | None = None,
    base_url: str | None = None,
    wheelhouse: str | Path | None = None,
    trust: str | None = None,
    base_trust: str | None = None,
    interactive: bool | None = None,
    prompt_fn: Callable[[str], str] | None = None,
    ledger_path: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
    max_archive_bytes: int = MAX_UPLOAD_ARCHIVE_BYTES,
    max_unpacked_bytes: int | None = None,
    wheel_builder: Callable[[Path, Path], Path] | None = None,
    wheel_downloader: Callable[[Path, Path], Sequence[Path]] | None = None,
) -> PushResult:
    """Build, certify locally, confirm, and publish an environment package to the Hub or a folder registry."""
    active_env = os.environ if environ is None else environ
    resolved_visibility = _resolve_push_visibility(visibility=visibility, public=public)
    is_remote = registry_dir is None
    kill_switch_active = _mode.kill_switch_set(active_env)
    allow_network = not (local_only or kill_switch_active)
    offline_code = "local_only" if local_only else "telemetry_off"

    resolved_base_url = ""
    api_key = ""
    secret_key = ""
    if is_remote:
        if resolved_visibility not in (PushVisibility.PRIVATE, PushVisibility.PUBLIC):
            raise HubError(
                f"remote visibility {resolved_visibility.value!r} is not supported for Hub push.",
                "push privately (default), publicly with '--public', or specify '--registry DIR' "
                "for folder-registry visibility.",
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
        if kill_switch_active:
            raise HubError(
                f"remote push is refused while {_mode.KILL_SWITCH} is off.",
                f"unset {_mode.KILL_SWITCH} to upload remotely, or pass '--registry DIR' for a local folder registry.",
                exit_code=EXIT_BAD_INPUT,
                code="telemetry_off",
            )

    source_path = Path(source).expanduser()
    base_path = Path(base).expanduser() if base is not None else None
    wheelhouse_path = Path(wheelhouse).expanduser() if wheelhouse is not None else None

    verify_execution_trust_pair(
        source_path,
        base_path=base_path,
        trust=trust,
        base_trust=base_trust,
        interactive=interactive,
        prompt_fn=prompt_fn,
        ledger_path=ledger_path,
        environ=active_env,
    )

    if is_remote:
        if resolved_visibility is PushVisibility.PUBLIC:
            resolved_base_url = _resolve_public_base_url(base_url, active_env)
        else:
            resolved_base_url, api_key, secret_key = _resolve_platform_credentials(
                base_url, active_env
            )

    with tempfile.TemporaryDirectory(prefix="alk-env-push-") as push_tmp:
        scratch = Path(push_tmp)
        source_root, _ = _materialize_input_source(
            source_path,
            scratch,
            max_archive_bytes=max_archive_bytes,
            max_unpacked_bytes=max_unpacked_bytes,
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
        _check_public_agent_free(source_root, manifest, visibility=resolved_visibility)
        license_decision = _check_push_license(manifest, visibility=resolved_visibility)

        resolved_hub_token = ""
        if is_remote and resolved_visibility is PushVisibility.PUBLIC:
            resolved_hub_token = _resolve_hub_token(active_env)

        if manifest.base is not None and base_path is None:
            raise HubError(
                f"package declares [base] ({manifest.base.ref}); "
                "pass --base <path> to verify base digest, licence, and held-out splits.",
                "re-run 'alk env push <dir> --base <base-path>' with the base package path.",
                exit_code=EXIT_BAD_INPUT,
                code="base_required",
            )

        cert_base_path: Path | None = base_path
        fork_prematerialized = False
        fork_base_held_out_keys: tuple[str, ...] = ()
        preserved_pw_env_dir: Path | None = None
        preserved_pw_world_files: Mapping[str, bytes] | None = None
        preserve_rp_env = False
        if (
            base_path is not None
            and manifest.base is not None
            and manifest.kind in (PackageKind.PYTHON_WHEEL, PackageKind.RELEASE_PAIR)
        ):
            from . import fork as envkit_fork

            materialized_dir = scratch / "materialized_fork"
            effective_hosted = envkit_fork.is_hosted_or_sandbox_process(active_env)
            try:
                (
                    materialized,
                    preserved_pw_env_dir,
                    preserved_pw_world_files,
                ) = envkit_fork._materialize_fork_for_certification(
                    source_root,
                    base_path,
                    materialized_dir,
                    preserved_env_dir=scratch / "fork_preserved_env",
                    hosted=effective_hosted,
                    environ=active_env,
                )
            except envkit_fork.ForkError as exc:
                raise HubError(
                    exc.what,
                    exc.next_step,
                    exit_code=exc.exit_code,
                    code=exc.code,
                    payload=exc.payload,
                ) from exc

            if materialized.manifest.kind is PackageKind.PYTHON_WHEEL:
                assert materialized.manifest.entrypoints is not None
                for required_field in ("tasks", "verifier", "reference"):
                    if getattr(materialized.manifest.entrypoints, required_field) is None:
                        raise HubError(
                            f"fork is missing entrypoints.{required_field}; "
                            f"a fork never inherits its base's withheld {required_field}.",
                            f"declare entrypoints.{required_field} in {MANIFEST_FILENAME} and try again.",
                            exit_code=EXIT_BAD_INPUT,
                            code=f"fork_{required_field}_required",
                        )

            source_root = materialized.destination
            manifest = materialized.manifest
            _check_public_agent_free(source_root, manifest, visibility=resolved_visibility)
            license_decision = _check_push_license(manifest, visibility=resolved_visibility)
            fork_base_held_out_keys = tuple(sorted(materialized.base_held_out_keys))
            preserve_rp_env = manifest.kind is PackageKind.RELEASE_PAIR
            fork_prematerialized = True
            cert_base_path = None

        staged_dir = scratch / "staged"
        warnings = _stage_package_for_push(
            source_root,
            manifest,
            staged_dir,
            wheelhouse=wheelhouse_path,
            wheel_builder=wheel_builder,
            wheel_downloader=wheel_downloader,
            max_unpacked_bytes=max_unpacked_bytes,
            visibility=resolved_visibility,
            allow_network=allow_network,
            offline_code=offline_code,
            environ=active_env,
        )

        # Certify the exact staged package locally before asking to upload or publish.
        if fork_prematerialized:
            cert_result = _run_certification(
                staged_dir,
                output_dir=scratch / "local_cert",
                base=None,
                hosted=False,
                max_sample=MAX_SAMPLE_TASKS,
                reference_runs=DEFAULT_REFERENCE_RUNS,
                postgres_dsn=None,
                environ=active_env,
                expected_digest=None,
                bundle_certifier=None,
                test_mode=False,
                task_id=None,
                extra_base_held_out_ids=fork_base_held_out_keys,
                preserved_pw_env_dir=preserved_pw_env_dir,
                preserved_pw_world_files=preserved_pw_world_files,
                preserve_rp_env=preserve_rp_env,
                base_preverified=True,
            )
        else:
            cert_result = certify_package(
                staged_dir,
                output_dir=scratch / "local_cert",
                base=cert_base_path,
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
            registry_metadata: dict[str, Any] = {
                "package_digest": packed.package_digest,
                "kind": manifest.kind.value,
                "hosting": license_decision.hosting.value,
                "license_spdx": manifest.license.package,
            }
            notice_text = _read_manifest_notice_text(staged_dir, manifest.license.notice)
            if not notice_text:
                default_notice = staged_dir / "NOTICE"
                if default_notice.is_file() and not default_notice.is_symlink():
                    try:
                        notice_text = default_notice.read_text(encoding="utf-8")
                    except (OSError, UnicodeDecodeError):
                        notice_text = ""
            if notice_text:
                registry_metadata["license_notice"] = notice_text
            try:
                release_manifest = release_registry.publish_environment_release(
                    staged_dir,
                    owner=manifest.handle,
                    name=manifest.package_name,
                    version=manifest.version,
                    registry_dir=registry_dir,
                    visibility=resolved_visibility.value,
                    org=org,
                    team=team,
                    metadata=registry_metadata,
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
                status=PushStatus.PUBLISHED.value,
                ref=manifest.ref.canonical,
                version=manifest.version,
                visibility=resolved_visibility.value,
                package_digest=packed.package_digest,
                archive_sha256=f"sha256:{release_manifest['sha256']}",
                files_sent=tuple(path for path, _ in registry_files),
                warnings=tuple(warnings),
                release=release_manifest,
                local_certificate=cert_result.certificate,
            )

        archive_entries = sorted(
            [
                *((record.path, record.size) for record in packed.lock.files),
                (LOCK_FILENAME, packed.lock_path.stat().st_size),
            ],
            key=lambda item: item[0],
        )
        destination_label = f"{resolved_visibility.value} -> {resolved_base_url}"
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
            visibility=resolved_visibility,
            base_url=resolved_base_url,
            api_key=api_key,
            secret_key=secret_key,
            hub_token=resolved_hub_token,
            environ=active_env,
            files_sent=tuple(path for path, _ in archive_entries),
            warnings=tuple(warnings),
            local_certificate=cert_result.certificate,
        )


# ---------------------------------------------------------------------------
# Pull: safe signed download, verification, extraction, and folder registry
# ---------------------------------------------------------------------------


def _sanitize_url_for_error(raw_url: str) -> str:
    try:
        parts = urlsplit(raw_url)
    except ValueError:
        return "<invalid-url>"
    host = parts.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{parts.port}" if parts.port is not None else host
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def _validate_download_url(raw_url: Any, *, label: str) -> str:
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise HubError(
            f"hub pull response is missing a valid signed URL for {label}.",
            "try pulling again or check server compatibility.",
            exit_code=EXIT_REJECTED,
            code="invalid_response",
        )
    cleaned = raw_url.strip()
    parsed = urlsplit(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise HubError(
            f"hub pull response returned an unsupported URL scheme for {label}.",
            "only http(s) signed download URLs are accepted.",
            exit_code=EXIT_REJECTED,
            code="invalid_response",
        )
    return cleaned


def _validate_digest_field(
    raw_value: Any,
    *,
    label: str,
    required: bool,
) -> str:
    if raw_value is None or raw_value == "":
        if required:
            raise HubError(
                f"hub pull response is missing required {label}.",
                "verify server compatibility and try again.",
                exit_code=EXIT_REJECTED,
                code="invalid_response",
            )
        return ""
    if not _is_valid_digest(raw_value):
        raise HubError(
            f"hub pull response returned an invalid {label}: {raw_value!r}.",
            "expected 'sha256:<64 lowercase hex characters>'.",
            exit_code=EXIT_REJECTED,
            code="invalid_response",
        )
    return raw_value


def _resolve_non_symlink_destination(destination: Path) -> Path:
    expanded = destination.expanduser()
    if expanded.is_symlink():
        raise HubError(
            f"pull destination is a symlink: {destination}.",
            "choose a non-symlink directory path and re-run 'alk env pull'.",
            exit_code=EXIT_BAD_INPUT,
            code="destination_invalid",
        )
    return expanded.resolve()


def _validate_destination_ready(destination: Path, *, overwrite: bool) -> Path:
    resolved = _resolve_non_symlink_destination(destination)
    if not resolved.exists():
        return resolved
    if not resolved.is_dir():
        raise HubError(
            f"pull destination exists and is not a directory: {destination}.",
            "choose a new directory path and re-run 'alk env pull'.",
            exit_code=EXIT_BAD_INPUT,
            code="destination_invalid",
        )
    if any(resolved.iterdir()) and not overwrite:
        raise HubError(
            f"pull destination directory is not empty: {destination}.",
            "choose a new directory or pass '--overwrite' to replace it.",
            exit_code=EXIT_BAD_INPUT,
            code="destination_not_empty",
        )
    return resolved


def _download_signed_archive(
    download_url: str,
    dest_file: Path,
    *,
    expected_sha256: str,
    max_archive_bytes: int,
    label: str,
) -> str:
    timeout = httpx.Timeout(harness_submit.BUNDLE_UPLOAD_TIMEOUT, connect=30.0)
    safe_label_url = _sanitize_url_for_error(download_url)
    hasher = hashlib.sha256()
    bytes_written = 0

    try:
        with httpx.Client(
            timeout=timeout,
            trust_env=not _is_loopback_url(download_url),
            follow_redirects=True,
        ) as download_client:
            with download_client.stream("GET", download_url) as response:
                if response.url.scheme not in {"http", "https"}:
                    raise HubError(
                        f"refusing redirect to non-http(s) URL while downloading {label}.",
                        "try pulling again or contact your deployment administrator.",
                        exit_code=EXIT_REJECTED,
                        code="download_failed",
                    )
                if response.status_code < 200 or response.status_code >= 300:
                    raise HubError(
                        f"failed to download {label} from {safe_label_url} (HTTP {response.status_code}).",
                        "re-run 'alk env pull' to obtain a fresh signed download URL.",
                        exit_code=EXIT_REJECTED,
                        code="download_failed",
                    )
                content_length_raw = response.headers.get("Content-Length")
                if content_length_raw is not None:
                    try:
                        declared_size = int(content_length_raw)
                    except ValueError:
                        declared_size = -1
                    if declared_size > max_archive_bytes:
                        raise HubError(
                            f"downloaded {label} archive ({_format_byte_size(declared_size)}) exceeds "
                            f"the {_format_byte_size(max_archive_bytes)} limit.",
                            "refuse oversized archives; verify the package on the Hub.",
                            exit_code=EXIT_REJECTED,
                            code="package_too_large",
                        )

                with dest_file.open("wb") as stream:
                    for chunk in response.iter_bytes(chunk_size=65536):
                        if not chunk:
                            continue
                        bytes_written += len(chunk)
                        if bytes_written > max_archive_bytes:
                            raise HubError(
                                f"downloaded {label} archive exceeds the "
                                f"{_format_byte_size(max_archive_bytes)} limit.",
                                "refuse oversized archives; verify the package on the Hub.",
                                exit_code=EXIT_REJECTED,
                                code="package_too_large",
                            )
                        hasher.update(chunk)
                        stream.write(chunk)
    except HubError:
        dest_file.unlink(missing_ok=True)
        raise
    except httpx.HTTPError as exc:
        dest_file.unlink(missing_ok=True)
        raise HubError(
            f"failed to download {label} from {safe_label_url} ({type(exc).__name__}).",
            "verify network connectivity and re-run 'alk env pull'.",
            exit_code=EXIT_REJECTED,
            code="download_failed",
        ) from None

    actual_sha256 = f"sha256:{hasher.hexdigest()}"
    if not secrets.compare_digest(actual_sha256, expected_sha256):
        dest_file.unlink(missing_ok=True)
        raise HubError(
            f"archive_sha256 mismatch for {label}: expected {expected_sha256}, got {actual_sha256}.",
            "the download may have been corrupted or tampered with; re-run 'alk env pull'.",
            exit_code=EXIT_REJECTED,
            code="archive_sha256_mismatch",
        )
    return actual_sha256


def _write_entries_to_directory(entries: Mapping[str, bytes], target_dir: Path) -> None:
    resolved_root = target_dir.resolve()
    resolved_root.mkdir(parents=True, exist_ok=True)
    for rel_path in sorted(entries):
        safe_path = _safe_archive_member_path(rel_path, exit_code=EXIT_REJECTED)
        file_target = (resolved_root / safe_path).resolve()
        if resolved_root not in file_target.parents:
            raise HubError(
                f"refusing path-traversal entry {rel_path!r} while unpacking.",
                "aborting unpack to protect files outside destination.",
                exit_code=EXIT_REJECTED,
                code="package_unsafe_path",
            )
        file_target.parent.mkdir(parents=True, exist_ok=True)
        file_target.write_bytes(entries[rel_path])


def _commit_entries_atomically(
    entries: Mapping[str, bytes],
    destination: Path,
    *,
    overwrite: bool,
) -> tuple[str, ...]:
    resolved_dest = _validate_destination_ready(destination, overwrite=overwrite)
    resolved_dest.parent.mkdir(parents=True, exist_ok=True)

    sibling_staging = Path(
        tempfile.mkdtemp(prefix=f".{resolved_dest.name}-pull-", dir=resolved_dest.parent)
    )
    backup_dir: Path | None = None
    try:
        _write_entries_to_directory(entries, sibling_staging)
        if resolved_dest.exists():
            if not any(resolved_dest.iterdir()):
                resolved_dest.rmdir()
            else:
                backup_dir = Path(
                    tempfile.mkdtemp(
                        prefix=f".{resolved_dest.name}-old-",
                        dir=resolved_dest.parent,
                    )
                )
                backup_dir.rmdir()
                os.replace(resolved_dest, backup_dir)
        os.replace(sibling_staging, resolved_dest)
    except BaseException:
        if sibling_staging.exists():
            shutil.rmtree(sibling_staging, ignore_errors=True)
        if backup_dir is not None and backup_dir.exists() and not resolved_dest.exists():
            os.replace(backup_dir, resolved_dest)
        raise
    else:
        if backup_dir is not None and backup_dir.exists():
            shutil.rmtree(backup_dir, ignore_errors=True)

    return tuple(sorted(entries))


def _record_installed_environment(
    install_root: Path,
    *,
    resolved_ref: EnvRef,
    install_path: Path,
    archive_sha256: str,
    file_count: int,
    visibility: str | None = None,
) -> dict[str, Any]:
    resolved_root = install_root.expanduser().resolve()
    resolved_root.mkdir(parents=True, exist_ok=True)
    index_path = resolved_root / "installed.json"
    install_record: dict[str, Any] = {
        "ref": f"{resolved_ref.handle}/{resolved_ref.name}@{resolved_ref.version}",
        "owner": resolved_ref.handle,
        "name": resolved_ref.name,
        "version": resolved_ref.version,
        "visibility": visibility,
        "sha256": archive_sha256.removeprefix("sha256:"),
        "install_path": str(install_path),
        "file_count": file_count,
        "installed_at": release_registry._now_iso(),
    }

    with _file_lock(resolved_root / ".installed.lock", exclusive=True):
        lock_data: dict[str, Any] = {"version": 1, "installs": {}}
        if index_path.exists() and not index_path.is_symlink():
            try:
                loaded = json.loads(index_path.read_text(encoding="utf-8"))
                if isinstance(loaded, Mapping):
                    lock_data = dict(loaded)
            except (OSError, json.JSONDecodeError):
                pass
        installs = dict(lock_data.get("installs") or {})
        installs[install_record["ref"]] = install_record
        _write_json_atomic(
            index_path,
            {"version": 1, "installs": installs},
            prefix=".installed-",
        )
    return install_record


def _extract_license_data_spdx(raw_data: Any) -> tuple[str, ...]:
    if not isinstance(raw_data, Sequence) or isinstance(raw_data, (str, bytes)):
        return ()
    out: list[str] = []
    for item in raw_data:
        if isinstance(item, str) and item.strip():
            out.append(item.strip())
        elif isinstance(item, Mapping):
            spdx = item.get("spdx")
            if isinstance(spdx, str) and spdx.strip():
                out.append(spdx.strip())
    return tuple(dict.fromkeys(out))


def _read_manifest_notice_text(package_root: Path | None, notice_field: str | None) -> str:
    if not notice_field or not notice_field.strip():
        return ""
    cleaned = notice_field.strip()
    if (
        package_root is not None
        and not cleaned.startswith("/")
        and "\\" not in cleaned
        and ".." not in PurePosixPath(cleaned).parts
    ):
        candidate = package_root / cleaned
        if candidate.is_file() and not candidate.is_symlink():
            try:
                return candidate.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                return cleaned
    return cleaned


def _extract_pull_licenses(
    *,
    manifest: EnvPackageManifest | None,
    manifest_root: Path | None,
    release_metadata: Mapping[str, Any] | None = None,
    hub_body: Mapping[str, Any] | None = None,
) -> tuple[str, tuple[str, ...], str]:
    """Extract package licence, data licences, and notice without fabricating defaults."""
    license_package = ""
    license_data: tuple[str, ...] = ()
    license_notice = ""

    if manifest is not None:
        license_package = manifest.license.package
        license_data = tuple(entry.spdx for entry in manifest.license.data)
        license_notice = _read_manifest_notice_text(manifest_root, manifest.license.notice)

    if isinstance(release_metadata, Mapping):
        if not license_package:
            raw_pkg = (
                release_metadata.get("license_spdx")
                or release_metadata.get("license_package")
                or release_metadata.get("license")
            )
            if isinstance(raw_pkg, str) and raw_pkg.strip():
                license_package = raw_pkg.strip()
        if not license_data:
            license_data = _extract_license_data_spdx(
                release_metadata.get("data_licenses")
                or release_metadata.get("license_data")
            )
        if not license_notice:
            raw_notice = release_metadata.get("license_notice")
            if isinstance(raw_notice, str) and raw_notice.strip():
                license_notice = raw_notice

    if isinstance(hub_body, Mapping):
        body_lic = hub_body.get("license")
        if not license_package:
            raw_pkg = (
                hub_body.get("license_package")
                or hub_body.get("license_spdx")
                or (
                    body_lic.get("package") or body_lic.get("spdx")
                    if isinstance(body_lic, Mapping)
                    else body_lic
                    if isinstance(body_lic, str)
                    else ""
                )
            )
            if isinstance(raw_pkg, str) and raw_pkg.strip():
                license_package = raw_pkg.strip()
        if not license_data:
            license_data = _extract_license_data_spdx(
                hub_body.get("license_data")
                or hub_body.get("data_licenses")
                or (body_lic.get("data") if isinstance(body_lic, Mapping) else ())
            )
        if not license_notice:
            raw_notice = hub_body.get("license_notice") or (
                body_lic.get("notice") if isinstance(body_lic, Mapping) else ""
            )
            if isinstance(raw_notice, str) and raw_notice.strip():
                license_notice = raw_notice

    return license_package, license_data, license_notice


def _load_manifest_if_present(package_dir: Path) -> EnvPackageManifest | None:
    manifest_file = package_dir / MANIFEST_FILENAME
    if manifest_file.is_symlink() or not manifest_file.is_file():
        return None
    try:
        return load_manifest(manifest_file)
    except (ManifestError, ValidationError, OSError):
        return None


def _raise_pull_http_error(
    response: httpx.Response,
    parsed_ref: EnvRef,
    secret_plan: SecretPlan,
) -> None:
    http_err = _extract_error_from_response(response)
    reason = harness_submit._platform_reason(http_err, secret_plan)
    raw_body: Any = None
    try:
        raw_body = response.json()
    except ValueError:
        raw_body = None

    err_code = (getattr(http_err, "code", "") or "").strip().lower()

    if response.status_code == 404:
        if not _classify_404_is_feature_disabled(http_err):
            detail_suffix = f": {reason}" if reason else " (HTTP 404)"
            raise HubError(
                f"environment {parsed_ref.canonical} was not found{detail_suffix}.",
                "verify the '@handle/name[@version]' reference and organization access, "
                "or pull locally with '--registry DIR'.",
                exit_code=EXIT_REJECTED,
                code=err_code or "not_found",
            )
        raise HubError(
            "private registry pull is not enabled for this deployment (HTTP 404).",
            "ask your deployment administrator to enable ENV_HUB_PRIVATE_PUBLISH "
            "or pull locally with '--registry DIR'.",
            exit_code=EXIT_REJECTED,
            code="feature_not_enabled",
        )

    if response.status_code == 409:
        if err_code == "evaluation_only":
            raise HubError(
                f"cannot pull {parsed_ref.canonical}: evaluation_only — this is a test-only "
                "environment with no public train suite.",
                "run evaluations against this environment on the platform instead of pulling locally.",
                exit_code=EXIT_REJECTED,
                code="evaluation_only",
            )
        raise HubError(
            f"hub pull refused for {parsed_ref.canonical}: {reason or 'HTTP 409'}.",
            "check the environment status and try again.",
            exit_code=EXIT_REJECTED,
            code=err_code or "http_409",
        )

    if response.status_code == 410:
        entry_state = "removed"
        category = ""
        if isinstance(raw_body, Mapping):
            raw_status = str(raw_body.get("status") or err_code or "").strip().lower()
            if raw_status in {"quarantined", "removed"}:
                entry_state = raw_status
            raw_category = str(
                raw_body.get("category") or raw_body.get("reason_category") or ""
            ).strip().lower()
            if _SAFE_LABEL_RE.fullmatch(raw_category) is not None:
                category = raw_category
        category_part = f" (category: {category})" if category else ""
        reason_part = f": {reason}" if reason else " (HTTP 410)"
        raise HubError(
            f"cannot pull {parsed_ref.canonical}: entry is {entry_state}{category_part}{reason_part}.",
            "quarantined or removed entries cannot be pulled; contact the publisher or hub maintainers.",
            exit_code=EXIT_REJECTED,
            code=entry_state,
        )

    raise HubError(
        f"hub pull failed for {parsed_ref.canonical}: {reason or f'HTTP {response.status_code}'}.",
        "verify credentials, reference, and platform status, then try again.",
        exit_code=EXIT_REJECTED,
        code=err_code or f"http_{response.status_code}",
    )


def _map_package_integrity_error(exc: PackageIntegrityError) -> HubError:
    message = str(exc)
    lowered = message.lower()
    if "archive sha256 mismatch" in lowered:
        code = "archive_sha256_mismatch"
    elif "package digest mismatch" in lowered or "digest mismatch" in lowered:
        code = "package_digest_mismatch"
    elif any(
        token in lowered
        for token in ("symlink", "hardlink", "device", "fifo", "unsafe package file path")
    ):
        code = "package_unsafe_path"
    else:
        code = "package_integrity_error"
    return HubError(
        f"pulled package verification failed: {message}",
        "aborting unpack; re-run 'alk env pull' or verify the published version on the Hub.",
        exit_code=EXIT_REJECTED,
        code=code,
    )


def _pull_from_hub(
    parsed_ref: EnvRef,
    destination: Path | None,
    *,
    install_dir: Path | None,
    base_url: str | None,
    overwrite: bool,
    environ: Mapping[str, str],
    ledger_path: str | Path | None,
    max_archive_bytes: int,
    max_unpacked_bytes: int | None,
) -> PullResult:
    resolved_base_url, api_key, secret_key = _resolve_platform_credentials(
        base_url, environ
    )
    secret_plan = _auth_secret_plan(api_key, secret_key)

    if destination is not None:
        _validate_destination_ready(destination, overwrite=overwrite)

    headers = _platform_headers(api_key, secret_key, environ)
    pull_path = PULL_ENDPOINT_TEMPLATE.format(
        handle=parsed_ref.handle,
        name=parsed_ref.name,
    )
    pull_url = f"{resolved_base_url}{pull_path}"
    request_body: dict[str, Any] = (
        {"version": parsed_ref.version} if parsed_ref.version is not None else {}
    )
    timeout = httpx.Timeout(harness_submit.BUNDLE_UPLOAD_TIMEOUT, connect=30.0)

    try:
        with httpx.Client(
            timeout=timeout,
            trust_env=not _is_loopback_url(resolved_base_url),
        ) as client:
            response = client.post(pull_url, headers=headers, json=request_body)
    except httpx.HTTPError as exc:
        raise HubError(
            f"could not reach hub pull endpoint ({type(exc).__name__}).",
            "verify network connectivity and HARNESS_PLATFORM_URL, or pull locally with '--registry DIR'.",
            exit_code=EXIT_REJECTED,
            code="connection_error",
        ) from None

    if response.status_code < 200 or response.status_code >= 300:
        _raise_pull_http_error(response, parsed_ref, secret_plan)

    try:
        body = response.json()
    except ValueError as exc:
        raise HubError(
            "hub pull returned malformed JSON.",
            "verify HARNESS_PLATFORM_URL and server compatibility, then try again.",
            exit_code=EXIT_REJECTED,
            code="invalid_response",
        ) from exc
    if not isinstance(body, Mapping):
        raise HubError(
            "hub pull response must be a JSON object.",
            "verify server compatibility and try again.",
            exit_code=EXIT_REJECTED,
            code="invalid_response",
        )

    resp_handle = str(body.get("handle") or parsed_ref.handle).strip()
    resp_name = str(body.get("name") or parsed_ref.name).strip()
    raw_version = body.get("version")
    if not isinstance(raw_version, str) or not raw_version.strip():
        raise HubError(
            "hub pull response is missing a version string.",
            "verify server compatibility and try again.",
            exit_code=EXIT_REJECTED,
            code="invalid_response",
        )
    try:
        resolved_version = parse_semver(raw_version.strip()).canonical
        resolved_ref = EnvRef(handle=resp_handle, name=resp_name, version=resolved_version)
    except RefError as exc:
        raise HubError(
            f"hub pull response returned an invalid reference or version: {exc}",
            "verify server compatibility and try again.",
            exit_code=EXIT_REJECTED,
            code="invalid_response",
        ) from exc

    if resolved_ref.handle != parsed_ref.handle or resolved_ref.name != parsed_ref.name:
        raise HubError(
            f"hub pull response returned {resolved_ref.unversioned!r}, expected {parsed_ref.unversioned!r}.",
            "refusing mismatched package metadata.",
            exit_code=EXIT_REJECTED,
            code="ref_mismatch",
        )
    if parsed_ref.version is not None and resolved_ref.version != parsed_ref.version:
        raise HubError(
            f"hub pull response returned version {resolved_ref.version!r}, expected {parsed_ref.version!r}.",
            "refusing mismatched package version.",
            exit_code=EXIT_REJECTED,
            code="version_mismatch",
        )

    if destination is not None:
        raw_destination = destination
    elif install_dir is not None:
        raw_destination = (
            install_dir.expanduser().resolve()
            / resolved_ref.handle
            / resolved_ref.name
            / resolved_ref.version
        )
    else:
        raw_destination = Path.cwd() / resolved_ref.name
    final_destination = _validate_destination_ready(raw_destination, overwrite=overwrite)

    downloads = body.get("downloads")
    if not isinstance(downloads, Mapping) or not downloads:
        raise HubError(
            "hub pull response did not include any signed download URLs.",
            "verify server compatibility and try again.",
            exit_code=EXIT_REJECTED,
            code="invalid_response",
        )

    environment_digest = _validate_digest_field(
        body.get("environment_digest"),
        label="environment_digest",
        required=False,
    )
    suite_digest = _validate_digest_field(
        body.get("suite_digest"),
        label="suite_digest",
        required=False,
    )
    public_suite_digest = _validate_digest_field(
        body.get("public_suite_digest"),
        label="public_suite_digest",
        required=False,
    )
    yanked = bool(body.get("yanked", False))
    yanked_reason = str(body.get("yanked_reason") or "").strip()
    warnings: list[str] = []
    if yanked:
        reason_suffix = f": {yanked_reason}" if yanked_reason else ""
        warning_text = f"{resolved_ref.canonical} is yanked{reason_suffix}"
        warnings.append(warning_text)
        print(f"warning: {warning_text}", file=sys.stderr)

    package_download = downloads.get("package")
    release_metadata: Mapping[str, Any] | None = None
    manifest_root: Path | None = None

    with tempfile.TemporaryDirectory(prefix="alk-env-pull-") as pull_tmp:
        scratch = Path(pull_tmp)
        manifest_obj: EnvPackageManifest | None = None

        if isinstance(package_download, Mapping):
            expected_package_digest = _validate_digest_field(
                body.get("package_digest"),
                label="package_digest",
                required=True,
            )
            top_archive_sha = _validate_digest_field(
                body.get("archive_sha256"),
                label="archive_sha256",
                required=False,
            )
            slot_archive_sha = _validate_digest_field(
                package_download.get("sha256"),
                label="downloads.package.sha256",
                required=not bool(top_archive_sha),
            )
            if (
                top_archive_sha
                and slot_archive_sha
                and not secrets.compare_digest(top_archive_sha, slot_archive_sha)
            ):
                raise HubError(
                    "hub pull response has conflicting archive_sha256 values.",
                    "refusing inconsistent digest metadata; try pulling again.",
                    exit_code=EXIT_REJECTED,
                    code="archive_sha256_mismatch",
                )
            expected_archive_sha = slot_archive_sha or top_archive_sha
            package_url = _validate_download_url(
                package_download.get("url"),
                label="package",
            )
            tmp_archive = scratch / PACKAGE_ARCHIVE_FILENAME
            verified_archive_sha = _download_signed_archive(
                package_url,
                tmp_archive,
                expected_sha256=expected_archive_sha,
                max_archive_bytes=max_archive_bytes,
                label="package",
            )

            loaded = _read_verified_package(
                tmp_archive,
                expected_digest=expected_package_digest,
                expected_archive_sha256=verified_archive_sha,
                max_unpacked_bytes=max_unpacked_bytes,
                max_archive_bytes=max_archive_bytes,
                exit_code=EXIT_REJECTED,
            )

            if (
                loaded.manifest.handle != resolved_ref.handle
                or loaded.manifest.package_name != resolved_ref.name
                or loaded.manifest.version != resolved_ref.version
            ):
                raise HubError(
                    f"pulled package manifest declares {loaded.manifest.ref.canonical!r}, "
                    f"expected {resolved_ref.canonical!r}.",
                    "refusing substituted package archive.",
                    exit_code=EXIT_REJECTED,
                    code="ref_mismatch",
                )

            unpacked_entries: dict[str, bytes] = dict(loaded.files)
            unpacked_entries[LOCK_FILENAME] = serialize_lock(loaded.lock)
            verified_package_digest = loaded.package_digest
            manifest_obj = loaded.manifest
            manifest_root = final_destination
            record_pulled_package(
                final_destination,
                ref=resolved_ref.canonical,
                handle=resolved_ref.handle,
                name=resolved_ref.name,
                version=resolved_ref.version,
                package_digest=verified_package_digest,
                archive_sha256=verified_archive_sha,
                source=PullSource.HUB,
                environment_digest=environment_digest,
                public_suite_digest=public_suite_digest,
                suite_digest=suite_digest,
                locked=True,
                ledger_path=ledger_path,
                environ=environ,
            )
            files_unpacked = _commit_entries_atomically(
                unpacked_entries,
                raw_destination,
                overwrite=overwrite,
            )
        else:
            env_download = downloads.get("environment")
            pub_suite_download = downloads.get("public_suite")
            if not isinstance(env_download, Mapping) or not isinstance(pub_suite_download, Mapping):
                raise HubError(
                    "hub pull response must include either downloads.package or both "
                    "downloads.environment and downloads.public_suite.",
                    "verify server compatibility and try again.",
                    exit_code=EXIT_REJECTED,
                    code="invalid_response",
                )

            env_url = _validate_download_url(env_download.get("url"), label="environment")
            env_archive_sha = _validate_digest_field(
                env_download.get("sha256"),
                label="downloads.environment.sha256",
                required=True,
            )
            pub_url = _validate_download_url(pub_suite_download.get("url"), label="public_suite")
            pub_archive_sha = _validate_digest_field(
                pub_suite_download.get("sha256"),
                label="downloads.public_suite.sha256",
                required=True,
            )

            slot_env_digest = _validate_digest_field(
                env_download.get("digest"),
                label="downloads.environment.digest",
                required=False,
            )
            if environment_digest and slot_env_digest and environment_digest != slot_env_digest:
                raise HubError(
                    "hub pull response has conflicting environment_digest values.",
                    "refusing inconsistent digest metadata; try pulling again.",
                    exit_code=EXIT_REJECTED,
                    code="package_digest_mismatch",
                )
            expected_env_digest = environment_digest or slot_env_digest
            if not expected_env_digest:
                raise HubError(
                    "hub pull response is missing required environment_digest.",
                    "verify server compatibility and try again.",
                    exit_code=EXIT_REJECTED,
                    code="invalid_response",
                )

            slot_pub_digest = _validate_digest_field(
                pub_suite_download.get("digest"),
                label="downloads.public_suite.digest",
                required=False,
            )
            if public_suite_digest and slot_pub_digest and public_suite_digest != slot_pub_digest:
                raise HubError(
                    "hub pull response has conflicting public_suite_digest values.",
                    "refusing inconsistent digest metadata; try pulling again.",
                    exit_code=EXIT_REJECTED,
                    code="package_digest_mismatch",
                )
            expected_pub_digest = public_suite_digest or slot_pub_digest
            if not expected_pub_digest:
                raise HubError(
                    "hub pull response is missing required public_suite_digest.",
                    "verify server compatibility and try again.",
                    exit_code=EXIT_REJECTED,
                    code="invalid_response",
                )

            env_archive_path = scratch / "environment.tar.gz"
            pub_archive_path = scratch / "public_suite.tar.gz"
            verified_env_sha = _download_signed_archive(
                env_url,
                env_archive_path,
                expected_sha256=env_archive_sha,
                max_archive_bytes=max_archive_bytes,
                label="environment",
            )
            _download_signed_archive(
                pub_url,
                pub_archive_path,
                expected_sha256=pub_archive_sha,
                max_archive_bytes=max_archive_bytes,
                label="public_suite",
            )

            top_archive_sha = _validate_digest_field(
                body.get("archive_sha256"),
                label="archive_sha256",
                required=False,
            )
            if top_archive_sha and not secrets.compare_digest(top_archive_sha, verified_env_sha):
                raise HubError(
                    "hub pull response archive_sha256 does not match verified environment archive.",
                    "refusing inconsistent archive digest metadata; try pulling again.",
                    exit_code=EXIT_REJECTED,
                    code="archive_sha256_mismatch",
                )
            verified_archive_sha = verified_env_sha

            unpacked_budget = (
                max_unpacked_bytes
                if max_unpacked_bytes is not None
                else MAX_UPLOAD_ARCHIVE_BYTES
            )
            env_entries = _read_tar_entries(
                env_archive_path,
                max_archive_bytes=max_archive_bytes,
                max_unpacked_bytes=unpacked_budget,
                label="environment",
                require_gzip=True,
                exit_code=EXIT_REJECTED,
                invalid_code="package_integrity_error",
            )
            env_bytes_used = sum(len(content) for content in env_entries.values())
            pub_entries = _read_tar_entries(
                pub_archive_path,
                max_archive_bytes=max_archive_bytes,
                max_unpacked_bytes=max(0, unpacked_budget - env_bytes_used),
                label="public_suite",
                require_gzip=True,
                exit_code=EXIT_REJECTED,
                invalid_code="package_integrity_error",
            )

            verify_root = scratch / "verify_release_pair"
            verify_env_dir = verify_root / "environment"
            verify_suite_dir = verify_root / "suite"
            _write_entries_to_directory(env_entries, verify_env_dir)
            _write_entries_to_directory(pub_entries, verify_suite_dir)

            verified_env = _verify_sealed_release_dir(
                verify_env_dir,
                ENVIRONMENT_MANIFEST,
                expected_schema=ENVIRONMENT_RELEASE_SCHEMA,
                is_suite=False,
                exit_code=EXIT_REJECTED,
            )
            if not secrets.compare_digest(verified_env.digest, expected_env_digest):
                raise HubError(
                    f"environment_digest mismatch: expected {expected_env_digest}, "
                    f"got {verified_env.digest}.",
                    "refusing corrupted or substituted environment release.",
                    exit_code=EXIT_REJECTED,
                    code="package_digest_mismatch",
                )

            verified_pub = _verify_sealed_release_dir(
                verify_suite_dir,
                SUITE_MANIFEST,
                expected_schema=SUITE_RELEASE_SCHEMA,
                is_suite=True,
                exit_code=EXIT_REJECTED,
            )
            if not secrets.compare_digest(verified_pub.digest, expected_pub_digest):
                raise HubError(
                    f"public_suite_digest mismatch: expected {expected_pub_digest}, "
                    f"got {verified_pub.digest}.",
                    "refusing corrupted or substituted public suite release.",
                    exit_code=EXIT_REJECTED,
                    code="package_digest_mismatch",
                )
            if not secrets.compare_digest(verified_pub.environment_ref_digest, verified_env.digest):
                raise HubError(
                    "public_suite release targets a different environment digest than downloaded.",
                    "refusing mismatched environment and public_suite pair.",
                    exit_code=EXIT_REJECTED,
                    code="package_digest_mismatch",
                )

            environment_digest = verified_env.digest
            public_suite_digest = verified_pub.digest
            env_meta = verified_env.raw_manifest.get("metadata")
            release_metadata = env_meta if isinstance(env_meta, Mapping) else None

            if isinstance(release_metadata, Mapping):
                meta_pkg_name = release_metadata.get("package_name")
                if isinstance(meta_pkg_name, str) and meta_pkg_name.strip():
                    if meta_pkg_name.strip() != resolved_ref.unversioned:
                        raise HubError(
                            f"environment manifest package_name {meta_pkg_name!r} does not match "
                            f"{resolved_ref.unversioned!r}.",
                            "refusing substituted environment release.",
                            exit_code=EXIT_REJECTED,
                            code="ref_mismatch",
                        )
                meta_pkg_version = release_metadata.get("package_version")
                if isinstance(meta_pkg_version, str) and meta_pkg_version.strip():
                    if meta_pkg_version.strip() != resolved_ref.version:
                        raise HubError(
                            f"environment manifest package_version {meta_pkg_version!r} does not match "
                            f"{resolved_ref.version!r}.",
                            "refusing substituted environment release.",
                            exit_code=EXIT_REJECTED,
                            code="version_mismatch",
                        )

            manifest_pkg_digest = _extract_manifest_package_digest(
                verified_env.raw_manifest,
                verified_pub.raw_manifest,
                exit_code=EXIT_REJECTED,
            )
            response_pkg_digest = _validate_digest_field(
                body.get("package_digest"),
                label="package_digest",
                required=False,
            )
            if response_pkg_digest:
                if not manifest_pkg_digest or not secrets.compare_digest(
                    response_pkg_digest, manifest_pkg_digest
                ):
                    raise HubError(
                        "hub pull response package_digest does not match verified release manifest metadata.",
                        "refusing forged or inconsistent package_digest metadata.",
                        exit_code=EXIT_REJECTED,
                        code="package_digest_mismatch",
                    )
                verified_package_digest = manifest_pkg_digest
            elif manifest_pkg_digest:
                verified_package_digest = manifest_pkg_digest
            else:
                verified_package_digest = _benchmark_release_digest(
                    {
                        "environment_digest": environment_digest,
                        "public_suite_digest": public_suite_digest,
                    }
                )

            embedded_pkg_dir = verify_env_dir / "world" / "package"
            embedded_manifest_path = embedded_pkg_dir / MANIFEST_FILENAME
            if embedded_manifest_path.exists() or embedded_manifest_path.is_symlink():
                if embedded_manifest_path.is_symlink() or not embedded_manifest_path.is_file():
                    raise HubError(
                        f"embedded {MANIFEST_FILENAME} is not a regular file.",
                        "refusing corrupted environment release.",
                        exit_code=EXIT_REJECTED,
                        code="package_integrity_error",
                    )
                try:
                    embedded_manifest = load_manifest(embedded_manifest_path)
                except (ManifestError, ValidationError, OSError) as exc:
                    raise HubError(
                        f"invalid embedded {MANIFEST_FILENAME}: {exc}",
                        "refusing corrupted environment release.",
                        exit_code=EXIT_REJECTED,
                        code="package_integrity_error",
                    ) from exc
                if (
                    embedded_manifest.handle != resolved_ref.handle
                    or embedded_manifest.package_name != resolved_ref.name
                    or embedded_manifest.version != resolved_ref.version
                ):
                    raise HubError(
                        f"embedded package manifest declares {embedded_manifest.ref.canonical!r}, "
                        f"expected {resolved_ref.canonical!r}.",
                        "refusing substituted environment release.",
                        exit_code=EXIT_REJECTED,
                        code="ref_mismatch",
                    )
                manifest_obj = embedded_manifest

            combined_entries: dict[str, bytes] = {}
            for rel_path, content in env_entries.items():
                combined_entries[f"environment/{rel_path}"] = content
            for rel_path, content in pub_entries.items():
                combined_entries[f"suite/{rel_path}"] = content

            record_pulled_package(
                final_destination,
                ref=resolved_ref.canonical,
                handle=resolved_ref.handle,
                name=resolved_ref.name,
                version=resolved_ref.version,
                package_digest=verified_package_digest,
                archive_sha256=verified_archive_sha,
                source=PullSource.HUB,
                environment_digest=environment_digest,
                public_suite_digest=public_suite_digest,
                suite_digest=suite_digest,
                locked=False,
                staging_dir=verify_root,
                ledger_path=ledger_path,
                environ=environ,
            )
            files_unpacked = _commit_entries_atomically(
                combined_entries,
                raw_destination,
                overwrite=overwrite,
            )
            if manifest_obj is not None:
                manifest_root = final_destination / "environment" / "world" / "package"
            else:
                manifest_obj = _load_manifest_if_present(final_destination)
                if manifest_obj is not None:
                    manifest_root = final_destination

    license_package, license_data, license_notice = _extract_pull_licenses(
        manifest=manifest_obj,
        manifest_root=manifest_root,
        release_metadata=release_metadata,
        hub_body=body,
    )

    install_record: dict[str, Any] | None = None
    if install_dir is not None:
        install_record = _record_installed_environment(
            install_dir,
            resolved_ref=resolved_ref,
            install_path=final_destination,
            archive_sha256=verified_archive_sha,
            file_count=len(files_unpacked),
            visibility=str(body.get("visibility") or "private"),
        )

    return PullResult(
        status="pulled",
        source=PullSource.HUB,
        ref=resolved_ref.canonical,
        handle=resolved_ref.handle,
        name=resolved_ref.name,
        version=resolved_ref.version,
        package_digest=verified_package_digest,
        archive_sha256=verified_archive_sha,
        destination=final_destination,
        files_unpacked=files_unpacked,
        manifest=manifest_obj,
        environment_digest=environment_digest,
        suite_digest=suite_digest,
        public_suite_digest=public_suite_digest,
        license_package=license_package,
        license_data=license_data,
        license_notice=license_notice,
        warnings=tuple(warnings),
        yanked=yanked,
        yanked_reason=yanked_reason,
        install_record=install_record,
    )


def _pull_from_registry(
    parsed_ref: EnvRef,
    destination: Path | None,
    *,
    registry_dir: Path,
    install_dir: Path | None,
    viewer_owner: str | None,
    org: str | None,
    team: str | None,
    overwrite: bool,
    environ: Mapping[str, str],
    ledger_path: str | Path | None,
    max_archive_bytes: int,
    max_unpacked_bytes: int | None,
) -> PullResult:
    resolved_registry = registry_dir.expanduser().resolve()
    if not resolved_registry.is_dir():
        raise HubError(
            f"registry directory not found: {registry_dir}",
            "pass an existing folder-registry directory to '--registry DIR'.",
            exit_code=EXIT_BAD_INPUT,
            code="registry_not_found",
        )

    if parsed_ref.version is None:
        versions = release_registry.list_environment_versions(
            parsed_ref.handle,
            parsed_ref.name,
            registry_dir=resolved_registry,
            viewer_owner=viewer_owner,
            viewer_org=org,
            viewer_team=team,
        )
        if not versions:
            raise HubError(
                f"no visible versions found for {parsed_ref.unversioned} in registry {resolved_registry}.",
                "verify the reference and '--viewer-owner' / '--org' / '--team' options.",
                exit_code=EXIT_REJECTED,
                code="not_found",
            )
        try:
            resolved_version = parse_semver(str(versions[0].get("version") or "")).canonical
        except RefError as exc:
            raise HubError(
                f"registry contains an invalid version entry: {exc}",
                "verify the folder registry manifest.",
                exit_code=EXIT_REJECTED,
                code="registry_invalid",
            ) from exc
    else:
        resolved_version = parsed_ref.version

    resolved_ref = EnvRef(
        handle=parsed_ref.handle,
        name=parsed_ref.name,
        version=resolved_version,
    )
    version_dir = (
        resolved_registry / resolved_ref.handle / resolved_ref.name / resolved_ref.version
    )
    manifest_path = version_dir / "manifest.json"
    archive_path = version_dir / "release.tar.gz"
    if manifest_path.is_symlink() or archive_path.is_symlink():
        raise HubError(
            f"refusing symlink in registry release {resolved_ref.canonical}.",
            "registry manifest.json and release.tar.gz must be regular files.",
            exit_code=EXIT_REJECTED,
            code="package_unsafe_path",
        )
    if not manifest_path.is_file() or not archive_path.is_file():
        raise HubError(
            f"release {resolved_ref.canonical} not found in registry {resolved_registry}.",
            f"run 'alk env list --registry {registry_dir}' to view available releases.",
            exit_code=EXIT_REJECTED,
            code="not_found",
        )

    try:
        reg_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HubError(
            f"could not read registry manifest for {resolved_ref.canonical}: {exc}",
            "verify the folder registry integrity and try again.",
            exit_code=EXIT_REJECTED,
            code="registry_invalid",
        ) from exc
    if not isinstance(reg_manifest, Mapping):
        raise HubError(
            f"registry manifest for {resolved_ref.canonical} must be a JSON object.",
            "verify the folder registry integrity and try again.",
            exit_code=EXIT_REJECTED,
            code="registry_invalid",
        )

    if not release_registry._can_view(
        reg_manifest,
        viewer_owner=viewer_owner,
        viewer_org=org,
        viewer_team=team,
    ):
        raise HubError(
            f"access denied to {reg_manifest.get('visibility', 'private')} release {resolved_ref.canonical}.",
            "pass matching '--viewer-owner', '--org', or '--team' credentials for this registry release.",
            exit_code=EXIT_REJECTED,
            code="access_denied",
        )

    archive_size = archive_path.stat().st_size
    if archive_size > max_archive_bytes:
        raise HubError(
            f"registry archive size ({_format_byte_size(archive_size)}) exceeds the "
            f"{_format_byte_size(max_archive_bytes)} limit.",
            "refuse oversized archives and verify the folder registry.",
            exit_code=EXIT_REJECTED,
            code="package_too_large",
        )

    expected_sha_hex = str(reg_manifest.get("sha256") or "")
    actual_sha_hex = release_registry._sha256_file(archive_path)
    if not expected_sha_hex or not secrets.compare_digest(actual_sha_hex, expected_sha_hex):
        raise HubError(
            f"archive sha256 mismatch for {resolved_ref.canonical}: "
            f"expected sha256:{expected_sha_hex}, got sha256:{actual_sha_hex}.",
            "the registry archive may be corrupted; re-publish the release.",
            exit_code=EXIT_REJECTED,
            code="archive_sha256_mismatch",
        )

    unpacked_budget = (
        max_unpacked_bytes
        if max_unpacked_bytes is not None
        else MAX_UPLOAD_ARCHIVE_BYTES
    )
    verified_entries = _read_tar_entries(
        archive_path,
        max_archive_bytes=max_archive_bytes,
        max_unpacked_bytes=unpacked_budget,
        label=resolved_ref.canonical,
        require_gzip=True,
        exit_code=EXIT_REJECTED,
        invalid_code="package_integrity_error",
    )

    metadata = reg_manifest.get("metadata")
    metadata_pkg_digest = (
        str(metadata.get("package_digest") or "")
        if isinstance(metadata, Mapping)
        else ""
    )
    if metadata_pkg_digest and not _is_valid_digest(metadata_pkg_digest):
        raise HubError(
            f"registry metadata contains invalid package_digest {metadata_pkg_digest!r}.",
            "re-publish the release to the folder registry.",
            exit_code=EXIT_REJECTED,
            code="package_digest_mismatch",
        )

    verified_archive_sha = f"sha256:{actual_sha_hex}"
    is_locked_package = False
    manifest_obj: EnvPackageManifest | None = None

    if LOCK_FILENAME in verified_entries:
        loaded = _read_verified_package(
            archive_path,
            expected_digest=metadata_pkg_digest or None,
            expected_archive_sha256=verified_archive_sha,
            max_unpacked_bytes=max_unpacked_bytes,
            max_archive_bytes=max_archive_bytes,
            exit_code=EXIT_REJECTED,
        )
        verified_package_digest = loaded.package_digest
        manifest_obj = loaded.manifest
        is_locked_package = True
    elif metadata_pkg_digest:
        verified_package_digest = metadata_pkg_digest
    else:
        verified_package_digest = verified_archive_sha

    if install_dir is not None:
        raw_destination = (
            install_dir.expanduser().resolve()
            / resolved_ref.handle
            / resolved_ref.name
            / resolved_ref.version
        )
    elif destination is not None:
        raw_destination = destination
    else:
        raw_destination = Path.cwd() / resolved_ref.name

    final_destination = _validate_destination_ready(raw_destination, overwrite=overwrite)
    with tempfile.TemporaryDirectory(prefix="alk-env-reg-pull-") as reg_tmp:
        staged_unpacked = Path(reg_tmp) / "unpacked"
        _write_entries_to_directory(verified_entries, staged_unpacked)
        if manifest_obj is None:
            manifest_obj = _load_manifest_if_present(staged_unpacked)
        inspected = _inspect_target_for_trust(staged_unpacked)
        recorded_package_digest = (
            verified_package_digest
            if is_locked_package
            else (inspected.package_digest or verified_package_digest)
        )
        record_pulled_package(
            final_destination,
            ref=resolved_ref.canonical,
            handle=resolved_ref.handle,
            name=resolved_ref.name,
            version=resolved_ref.version,
            package_digest=recorded_package_digest,
            archive_sha256=verified_archive_sha,
            source=PullSource.REGISTRY,
            environment_digest=inspected.environment_digest,
            public_suite_digest=inspected.public_suite_digest,
            locked=is_locked_package,
            tree_digest=inspected.tree_digest,
            staging_dir=staged_unpacked,
            ledger_path=ledger_path,
            environ=environ,
        )

    files_unpacked = _commit_entries_atomically(
        verified_entries,
        raw_destination,
        overwrite=overwrite,
    )

    if install_dir is not None:
        install_record = _record_installed_environment(
            install_dir,
            resolved_ref=resolved_ref,
            install_path=final_destination,
            archive_sha256=verified_archive_sha,
            file_count=len(files_unpacked),
            visibility=reg_manifest.get("visibility"),
        )
    else:
        install_record = {
            "ref": f"{resolved_ref.handle}/{resolved_ref.name}@{resolved_ref.version}",
            "owner": resolved_ref.handle,
            "name": resolved_ref.name,
            "version": resolved_ref.version,
            "visibility": reg_manifest.get("visibility"),
            "sha256": actual_sha_hex,
            "install_path": str(final_destination),
            "file_count": len(files_unpacked),
            "installed_at": release_registry._now_iso(),
        }

    license_package, license_data, license_notice = _extract_pull_licenses(
        manifest=manifest_obj,
        manifest_root=final_destination if manifest_obj is not None else None,
        release_metadata=metadata if isinstance(metadata, Mapping) else None,
    )

    return PullResult(
        status="pulled",
        source=PullSource.REGISTRY,
        ref=resolved_ref.canonical,
        handle=resolved_ref.handle,
        name=resolved_ref.name,
        version=resolved_ref.version,
        package_digest=recorded_package_digest,
        archive_sha256=verified_archive_sha,
        destination=final_destination,
        files_unpacked=files_unpacked,
        manifest=manifest_obj,
        environment_digest=inspected.environment_digest,
        public_suite_digest=inspected.public_suite_digest,
        license_package=license_package,
        license_data=license_data,
        license_notice=license_notice,
        install_record=install_record,
    )


def pull_package(
    ref: str,
    destination: str | Path | None = None,
    *,
    local_only: bool = False,
    registry_dir: str | Path | None = None,
    install_dir: str | Path | None = None,
    viewer_owner: str | None = None,
    org: str | None = None,
    team: str | None = None,
    base_url: str | None = None,
    overwrite: bool = False,
    environ: Mapping[str, str] | None = None,
    ledger_path: str | Path | None = None,
    max_archive_bytes: int = MAX_UPLOAD_ARCHIVE_BYTES,
    max_unpacked_bytes: int | None = None,
) -> PullResult:
    """Download, verify digests, and safely unpack an environment package without executing code."""
    active_env = os.environ if environ is None else environ
    is_remote = registry_dir is None

    if destination is not None and install_dir is not None:
        raise HubError(
            "cannot specify both a destination directory and '--install-dir'.",
            "pass either an explicit destination directory or '--install-dir DIR', not both.",
            exit_code=EXIT_BAD_INPUT,
            code="invalid_arguments",
        )

    if is_remote:
        if local_only:
            raise HubError(
                "remote pull is refused under --local-only.",
                "remove '--local-only' to download from the Hub, or pass '--registry DIR' for a local folder registry.",
                exit_code=EXIT_BAD_INPUT,
                code="local_only",
            )
        if _mode.kill_switch_set(active_env):
            raise HubError(
                f"remote pull is refused while {_mode.KILL_SWITCH} is off.",
                f"unset {_mode.KILL_SWITCH} to download remotely, or pass '--registry DIR' for a local folder registry.",
                exit_code=EXIT_BAD_INPUT,
                code="telemetry_off",
            )

    try:
        parsed_ref = parse_ref(ref)
    except RefError as exc:
        raise HubError(
            f"invalid pull reference {ref!r}: {exc}",
            "pass a reference in '@handle/name' or '@handle/name@1.0.0' form.",
            exit_code=EXIT_BAD_INPUT,
            code="invalid_ref",
        ) from exc

    dest_path = Path(destination) if destination is not None else None
    install_path = Path(install_dir) if install_dir is not None else None

    if not is_remote:
        assert registry_dir is not None
        return _pull_from_registry(
            parsed_ref,
            dest_path,
            registry_dir=Path(registry_dir),
            install_dir=install_path,
            viewer_owner=viewer_owner,
            org=org,
            team=team,
            overwrite=overwrite,
            environ=active_env,
            ledger_path=ledger_path,
            max_archive_bytes=max_archive_bytes,
            max_unpacked_bytes=max_unpacked_bytes,
        )

    return _pull_from_hub(
        parsed_ref,
        dest_path,
        install_dir=install_path,
        base_url=base_url,
        overwrite=overwrite,
        environ=active_env,
        ledger_path=ledger_path,
        max_archive_bytes=max_archive_bytes,
        max_unpacked_bytes=max_unpacked_bytes,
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
    visibility = (
        PushVisibility(parsed.visibility) if parsed.visibility is not None else None
    )
    try:
        result = push_package(
            source,
            expected_ref=expected_ref,
            yes=bool(parsed.yes),
            local_only=bool(getattr(parsed, "local_only", False)),
            registry_dir=parsed.registry,
            visibility=visibility,
            public=bool(getattr(parsed, "public", False)),
            org=parsed.org,
            team=parsed.team,
            base=parsed.base,
            base_url=parsed.base_url,
            wheelhouse=parsed.wheelhouse,
            trust=getattr(parsed, "trust", None),
            base_trust=getattr(parsed, "base_trust", None),
        )
    except HubError as exc:
        if exc.payload is not None:
            print(json.dumps(exc.payload, indent=2, sort_keys=True))
        raise

    print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    if result.submission_id is not None:
        if result.status == PushStatus.WAITING_FOR_REVIEW.value:
            print(
                f"alk env push: certified {result.ref} — waiting for review "
                f"(submission {result.submission_id}).",
                file=sys.stderr,
            )
        else:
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


def _cmd_pull(parsed: argparse.Namespace) -> int:
    if parsed.dir is not None and parsed.out is not None:
        raise HubError(
            "cannot pass both positional DIR and '--out DIR'.",
            "provide either positional DIR or '--out DIR', not both.",
            exit_code=EXIT_BAD_INPUT,
            code="invalid_arguments",
        )
    destination = parsed.out if parsed.out is not None else parsed.dir
    result = pull_package(
        parsed.ref,
        destination,
        local_only=bool(getattr(parsed, "local_only", False)),
        registry_dir=parsed.registry,
        install_dir=parsed.install_dir,
        viewer_owner=parsed.viewer_owner,
        org=parsed.org,
        team=parsed.team,
        base_url=parsed.base_url,
        overwrite=bool(parsed.overwrite),
    )
    print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    print(
        f"alk env pull: unpacked {result.ref} into {result.destination} "
        f"(package_digest={result.package_digest}).",
        file=sys.stderr,
    )
    return EXIT_CERTIFIED


def register_cli_subcommands(
    subparsers: Any,
    add_local_only: Callable[..., None],
) -> None:
    """Register Hub subcommands (``push`` and ``pull``) on ``alk env``."""
    p_push = subparsers.add_parser(
        HubCommand.PUSH.value,
        help="Build, certify locally, and push an environment package privately, publicly, or to a folder registry.",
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
        "--public",
        action="store_true",
        help=f"Push publicly to the community Hub (requires an omega_hub Hub token in {HUB_TOKEN_ENV_VAR}).",
    )
    p_push.add_argument(
        "--registry",
        default=None,
        help="Publish to a local folder registry directory instead of the remote Hub.",
    )
    p_push.add_argument(
        "--visibility",
        choices=[item.value for item in PushVisibility],
        default=None,
        help="Visibility scope (private or public for remote push; private/team/org/public for --registry).",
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
    add_trust_argument(p_push, include_base=True)

    p_pull = subparsers.add_parser(
        HubCommand.PULL.value,
        help="Download, verify digests, and safely unpack an environment package without executing code.",
    )
    add_local_only(p_pull, is_subparser=True)
    p_pull.add_argument(
        "ref",
        metavar="@handle/name[@version]",
        help="Environment reference to pull ('@handle/name' or '@handle/name@version'; leading '@' optional).",
    )
    p_pull.add_argument(
        "dir",
        nargs="?",
        default=None,
        metavar="DIR",
        help="Destination directory to unpack into (default: './<name>').",
    )
    p_pull.add_argument(
        "--out",
        default=None,
        metavar="DIR",
        help="Destination directory to unpack into (alternative to positional DIR).",
    )
    p_pull.add_argument(
        "--registry",
        default=None,
        help="Pull from a local folder registry directory instead of the remote Hub.",
    )
    p_pull.add_argument(
        "--install-dir",
        default=None,
        help="Root directory for side-by-side versioned installs (e.g. with --registry DIR).",
    )
    p_pull.add_argument(
        "--viewer-owner",
        default=None,
        help="Caller owner slug for folder-registry visibility checks.",
    )
    p_pull.add_argument(
        "--org",
        default=None,
        help="Caller organization slug for folder-registry visibility checks.",
    )
    p_pull.add_argument(
        "--team",
        default=None,
        help="Caller team slug for folder-registry visibility checks.",
    )
    p_pull.add_argument(
        "--base-url",
        default=None,
        help="Optional Hub API base URL override (defaults to HARNESS_PLATFORM_URL / FI_BASE_URL).",
    )
    p_pull.add_argument(
        "--overwrite",
        action="store_true",
        help="Allow replacing an existing non-empty destination directory.",
    )


def dispatch_cli_subcommand(
    subcommand_name: str,
    parsed: argparse.Namespace,
) -> int | None:
    """Dispatch Hub subcommands; return ``None`` if ``subcommand_name`` is not a Hub command."""
    if subcommand_name == HubCommand.PUSH.value:
        return _cmd_push(parsed)
    if subcommand_name == HubCommand.PULL.value:
        return _cmd_pull(parsed)
    return None
