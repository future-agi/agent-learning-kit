"""Shared Wave 0 contracts for external RL environment ecosystem importers."""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum, IntEnum
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, ClassVar, Final, Protocol

if TYPE_CHECKING:
    from fi.alk.envkit.manifest import EnvPackageManifest

__all__ = [
    "OCI_DIGEST_RE",
    "PIN_SCHEMA_ID",
    "PIN_SCHEMA_PATH",
    "REPO_RE",
    "SHA40_RE",
    "UPSTREAM_LOCK_FILENAME",
    "Ecosystem",
    "Fetcher",
    "ImportErrorCode",
    "ImportResult",
    "Importer",
    "SourceKind",
    "StorageTier",
    "UpstreamImportError",
    "UpstreamProbe",
    "UpstreamRef",
]

UPSTREAM_LOCK_FILENAME: Final[str] = "upstream.lock.json"
PIN_SCHEMA_ID: Final[str] = "futureagi.env-upstream-pin.v1"
PIN_SCHEMA_PATH: Final[Path] = Path(__file__).with_name(
    "env-upstream-pin.v1.schema.json"
)

SHA40_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{40}\Z", re.ASCII)
OCI_DIGEST_RE: Final[re.Pattern[str]] = re.compile(
    r"^sha256:[0-9a-f]{64}\Z", re.ASCII
)
REPO_RE: Final[re.Pattern[str]] = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*\Z", re.ASCII
)
_CONTROL_CHAR_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f\x7f]")


class Ecosystem(str, Enum):
    HARBOR = "harbor"
    MIMO = "mimo"
    NEMO_GYM = "nemo_gym"
    VERIFIERS = "verifiers"
    SKYRL_VERL = "skyrl_verl"


class StorageTier(IntEnum):
    FEATURED = 1
    LONG_TAIL = 2
    BYO = 3


class SourceKind(str, Enum):
    HF_DATASET = "hf_dataset"
    HF_SPACE = "hf_space"
    GITHUB = "github"


class ImportErrorCode(str, Enum):
    FLOATING_REF = "FLOATING_REF"
    DIGEST_REQUIRED = "DIGEST_REQUIRED"
    LICENSE_UNKNOWN = "LICENSE_UNKNOWN"
    LICENSE_REFUSED = "LICENSE_REFUSED"
    LICENSE_ACK_REQUIRED = "LICENSE_ACK_REQUIRED"
    TOKEN_REQUIRED = "TOKEN_REQUIRED"
    UPSTREAM_GONE = "UPSTREAM_GONE"
    UPSTREAM_MOVED = "UPSTREAM_MOVED"
    FETCH_DENIED = "FETCH_DENIED"
    PATH_UNSAFE = "PATH_UNSAFE"
    SIZE_LIMIT = "SIZE_LIMIT"
    FORMAT_UNRECOGNIZED = "FORMAT_UNRECOGNIZED"
    SPLIT_NOT_FOUND = "SPLIT_NOT_FOUND"
    NOT_CERTIFIABLE = "NOT_CERTIFIABLE"
    INTEGRITY_MISMATCH = "INTEGRITY_MISMATCH"


class UpstreamImportError(RuntimeError):
    """Structured fail-loud error matching EnvCliError rendering semantics."""

    def __init__(
        self,
        code: ImportErrorCode,
        what: str,
        next_step: str = "",
        *,
        exit_code: int = 2,
    ) -> None:
        super().__init__(f"{code.value}: {what}")
        self.code = code
        self.what = what
        self.next_step = next_step or "Check the upstream reference and retry."
        self.exit_code = exit_code


def _validate_subpath(subpath: str) -> str:
    if not subpath:
        return ""
    if (
        len(subpath) > 256
        or _CONTROL_CHAR_RE.search(subpath)
        or "\\" in subpath
        or subpath.startswith("/")
    ):
        raise UpstreamImportError(
            ImportErrorCode.PATH_UNSAFE,
            f"Unsafe upstream subpath: {subpath!r}.",
            "Provide a clean relative POSIX subpath without leading slashes or '..'.",
        )
    parts = PurePosixPath(subpath).parts
    if any(part in ("", ".", "..") for part in parts):
        raise UpstreamImportError(
            ImportErrorCode.PATH_UNSAFE,
            f"Unsafe upstream subpath traversal segment in {subpath!r}.",
            "Remove '.', '..', or empty path segments from the subpath.",
        )
    return "/".join(parts)


@dataclass(frozen=True)
class UpstreamRef:
    """Immutably pinned external upstream reference (fail-closed validation)."""

    ecosystem: Ecosystem
    source_kind: SourceKind
    repo: str
    revision: str
    subpath: str = ""
    oci_digests: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        if not isinstance(self.ecosystem, Ecosystem):
            object.__setattr__(self, "ecosystem", Ecosystem(self.ecosystem))
        if not isinstance(self.source_kind, SourceKind):
            object.__setattr__(self, "source_kind", SourceKind(self.source_kind))
        if not REPO_RE.fullmatch(self.repo) or ".." in self.repo:
            raise UpstreamImportError(
                ImportErrorCode.PATH_UNSAFE,
                f"Invalid upstream repository identifier: {self.repo!r}.",
                "Use '<owner>/<name>' without path traversal or URL schemes.",
            )
        if not SHA40_RE.fullmatch(self.revision):
            raise UpstreamImportError(
                ImportErrorCode.FLOATING_REF,
                f"Upstream revision {self.revision!r} is not a 40-char lowercase hex commit SHA.",
                "Run 'alk env import --resolve <ref>' first to resolve a floating ref to a commit SHA.",
            )
        clean_subpath = _validate_subpath(self.subpath)
        object.__setattr__(self, "subpath", clean_subpath)

        frozen_digests: dict[str, str] = {}
        for image, digest in sorted(self.oci_digests.items()):
            if not image or _CONTROL_CHAR_RE.search(image):
                raise UpstreamImportError(
                    ImportErrorCode.DIGEST_REQUIRED,
                    f"Invalid OCI image reference key: {image!r}.",
                    "Pin every container image with an explicit '@sha256:<64hex>' digest.",
                )
            if not OCI_DIGEST_RE.fullmatch(digest):
                raise UpstreamImportError(
                    ImportErrorCode.DIGEST_REQUIRED,
                    f"OCI image {image!r} has unpinned digest {digest!r}.",
                    "Every container image must be pinned to 'sha256:<64 lowercase hex>'.",
                )
            frozen_digests[image] = digest
        object.__setattr__(self, "oci_digests", MappingProxyType(frozen_digests))

    @property
    def upstream_url(self) -> str:
        if self.source_kind is SourceKind.HF_DATASET:
            base = f"https://huggingface.co/datasets/{self.repo}/tree/{self.revision}"
        elif self.source_kind is SourceKind.HF_SPACE:
            base = f"https://huggingface.co/spaces/{self.repo}/tree/{self.revision}"
        else:
            base = f"https://github.com/{self.repo}/tree/{self.revision}"
        return f"{base}/{self.subpath}" if self.subpath else base

    @property
    def canonical_ref(self) -> str:
        if self.source_kind is SourceKind.HF_DATASET:
            prefix = f"hf://datasets/{self.repo}@{self.revision}"
        elif self.source_kind is SourceKind.HF_SPACE:
            prefix = f"hf://spaces/{self.repo}@{self.revision}"
        else:
            prefix = f"gh://{self.repo}@{self.revision}"
        return f"{prefix}#{self.subpath}" if self.subpath else prefix


@dataclass(frozen=True)
class UpstreamProbe:
    """Metadata-only probe of an upstream repository (never contains task bytes)."""

    ref: UpstreamRef
    card_license: str | None = None
    tags: tuple[str, ...] = ()
    columns: tuple[str, ...] = ()
    split_counts: Mapping[str, int] = field(
        default_factory=lambda: MappingProxyType({})
    )
    gated: bool = False
    private: bool = False
    file_paths: tuple[str, ...] = ()
    readme_excerpt: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "tags", tuple(self.tags))
        object.__setattr__(self, "columns", tuple(self.columns))
        object.__setattr__(self, "file_paths", tuple(self.file_paths))
        object.__setattr__(
            self, "split_counts", MappingProxyType(dict(self.split_counts))
        )


@dataclass(frozen=True)
class ImportResult:
    """Output of materializing one pinned upstream ref into an envkit package."""

    package_dir: Path
    manifest: EnvPackageManifest
    pin: Mapping[str, Any]
    certifiable: bool
    tier: StorageTier
    notes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "notes", tuple(self.notes))


class Fetcher(Protocol):
    """Sole network surface for external importers (faked in fixture unit tests)."""

    def list_files(self, ref: UpstreamRef) -> Sequence[tuple[str, int]]: ...

    def read_bytes(
        self, ref: UpstreamRef, path: str, *, max_bytes: int = 64 * 1024 * 1024
    ) -> bytes: ...

    def read_rows(
        self, ref: UpstreamRef, split: str, *, limit: int | None = None
    ) -> Iterator[Mapping[str, Any]]:
        """Stream structured rows for ``split``.

        Implementations raise ``UpstreamImportError(ImportErrorCode.SPLIT_NOT_FOUND, ...)``
        when ``split`` has no matching data files in ``ref``.
        """
        ...


class Importer(Protocol):
    """Per-ecosystem detector and materializer emitting a valid envkit package."""

    ecosystem: ClassVar[Ecosystem]

    def detect(self, probe: UpstreamProbe) -> float: ...

    def materialize(
        self,
        ref: UpstreamRef,
        dest: Path,
        *,
        fetcher: Fetcher,
        license_ack: str | None = None,
        probe: UpstreamProbe | None = None,
    ) -> ImportResult: ...
