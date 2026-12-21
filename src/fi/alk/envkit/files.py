from __future__ import annotations

import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import Final

from fi.alk.harness.backends.files import secret_text
from fi.alk.harness.public_material import inspect_public_file

from .manifest import EnvPackageManifest, PackageKind

__all__ = [
    "ALWAYS_WITHHELD_DIRS",
    "ALWAYS_WITHHELD_PREFIXES",
    "SKIPPED_DIR_NAMES",
    "SKIPPED_FILE_NAMES",
    "SKIPPED_FILE_SUFFIXES",
    "STRIPPED_FILE_NAMES",
    "FileDecision",
    "FileDisposition",
    "FileReason",
    "FileSelection",
    "FileSelectionError",
    "SecretFileError",
    "SymlinkError",
    "UnmatchedEntrypointError",
    "UnmatchedWithheldPatternError",
    "select",
]

SKIPPED_DIR_NAMES: Final[frozenset[str]] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".venv",
        "node_modules",
    }
)

SKIPPED_FILE_NAMES: Final[frozenset[str]] = frozenset({".DS_Store"})

SKIPPED_FILE_SUFFIXES: Final[tuple[str, ...]] = (".pyc", ".pyo")

STRIPPED_FILE_NAMES: Final[frozenset[str]] = frozenset(
    {
        "certificate.json",
        "proofs.json",
        "runtime-validation.json",
        "scenario-proofs.json",
        "coverage.json",
        "preview.json",
        "alk-env.lock.json",
        "package.tar.gz",
        "environment.tar.gz",
    }
)

ALWAYS_WITHHELD_DIRS: Final[frozenset[str]] = frozenset(
    {"solution", "solutions", "verifier"}
)

ALWAYS_WITHHELD_PREFIXES: Final[tuple[str, ...]] = ("reference", "answers")

_APPLEDOUBLE_MAGIC: Final[bytes] = b"\x00\x05\x16\x07"
_ENTRYPOINT_MODULE_SUFFIXES: Final[tuple[str, ...]] = (".py", ".pyi")


class FileDisposition(str, Enum):
    PUBLIC = "public"
    WITHHELD = "withheld"
    SKIPPED = "skipped"
    STRIPPED = "stripped"


class FileReason(str, Enum):
    PUBLIC = "public"
    ALWAYS_WITHHELD = "always_withheld"
    ENTRYPOINT_WITHHELD = "entrypoint_withheld"
    HARBOR_TESTS_WITHHELD = "harbor_tests_withheld"
    MANIFEST_WITHHELD = "manifest_withheld"
    SKIPPED_JUNK = "skipped_junk"
    SKIPPED_SECRET_NAME = "skipped_secret_name"
    STRIPPED_ARTIFACT = "stripped_artifact"


class FileSelectionError(ValueError):
    """Base error raised when package file selection fails closed."""


class SymlinkError(FileSelectionError):
    """Raised when a symlink is encountered inside a package directory."""

    def __init__(self, message: str, *, path: str) -> None:
        super().__init__(message)
        self.path = path


class UnmatchedWithheldPatternError(FileSelectionError):
    """Raised when one or more declared withheld patterns match no package files."""

    def __init__(self, patterns: Sequence[str]) -> None:
        self.patterns = tuple(patterns)
        rendered = ", ".join(repr(pattern) for pattern in self.patterns)
        super().__init__(
            f"Declared withheld pattern(s) matched no files: {rendered}"
        )


class UnmatchedEntrypointError(FileSelectionError):
    """Raised when one or more declared withheld entrypoints match no package files."""

    def __init__(self, entrypoints: Sequence[tuple[str, str]]) -> None:
        self.entrypoints = tuple(entrypoints)
        rendered = ", ".join(
            f"{field_name}={entrypoint!r}"
            for field_name, entrypoint in self.entrypoints
        )
        super().__init__(
            f"Declared withheld entrypoint(s) matched no files: {rendered}"
        )


class SecretFileError(FileSelectionError):
    """Raised when secret material is detected; names only the relative path."""

    def __init__(self, message: str, *, path: str) -> None:
        super().__init__(message)
        self.path = path


@dataclass(frozen=True)
class FileDecision:
    path: str
    source_path: Path
    disposition: FileDisposition
    reason: FileReason
    environment_archive: bool
    suite_archive: bool
    public_suite: bool
    preview: bool
    sha256: str | None = None
    size: int | None = None


@dataclass(frozen=True)
class FileSelection:
    root: Path
    decisions: tuple[FileDecision, ...]
    skipped_dirs: tuple[str, ...] = ()

    @property
    def by_path(self) -> Mapping[str, FileDecision]:
        return MappingProxyType({item.path: item for item in self.decisions})

    @property
    def environment_files(self) -> tuple[FileDecision, ...]:
        return tuple(item for item in self.decisions if item.environment_archive)

    @property
    def suite_files(self) -> tuple[FileDecision, ...]:
        return tuple(item for item in self.decisions if item.suite_archive)

    @property
    def public_suite_files(self) -> tuple[FileDecision, ...]:
        return tuple(item for item in self.decisions if item.public_suite)

    @property
    def preview_files(self) -> tuple[FileDecision, ...]:
        return tuple(item for item in self.decisions if item.preview)

    @property
    def withheld_files(self) -> tuple[FileDecision, ...]:
        return tuple(
            item
            for item in self.decisions
            if item.disposition is FileDisposition.WITHHELD
        )

    @property
    def skipped_files(self) -> tuple[FileDecision, ...]:
        return tuple(
            item
            for item in self.decisions
            if item.disposition is FileDisposition.SKIPPED
        )

    @property
    def stripped_files(self) -> tuple[FileDecision, ...]:
        return tuple(
            item
            for item in self.decisions
            if item.disposition is FileDisposition.STRIPPED
        )


def _validate_glob_pattern(pattern: str) -> str:
    if not pattern or pattern != pattern.strip():
        raise FileSelectionError(
            f"Withheld pattern must be a non-empty relative path: {pattern!r}"
        )
    if "\\" in pattern or pattern.startswith("/"):
        raise FileSelectionError(
            f"Withheld pattern must be a relative POSIX glob: {pattern!r}"
        )
    segments = [segment for segment in pattern.split("/") if segment]
    if not segments or ".." in segments or pattern == ".":
        raise FileSelectionError(
            f"Withheld pattern must stay beneath the package root: {pattern!r}"
        )
    return pattern


def _segment_to_regex(segment: str) -> str:
    tokens: list[str] = []
    index = 0
    length = len(segment)
    while index < length:
        char = segment[index]
        if char == "*":
            tokens.append("[^/]*")
            index += 1
        elif char == "?":
            tokens.append("[^/]")
            index += 1
        elif char == "[":
            close = index + 1
            if close < length and segment[close] in ("!", "^"):
                close += 1
            if close < length and segment[close] == "]":
                close += 1
            while close < length and segment[close] != "]":
                close += 1
            if close >= length:
                tokens.append(re.escape(char))
                index += 1
            else:
                body = segment[index + 1 : close]
                if body.startswith("!"):
                    body = "^" + body[1:]
                body = body.replace("\\", "\\\\")
                tokens.append(f"(?!/)[{body}]")
                index = close + 1
        else:
            tokens.append(re.escape(char))
            index += 1
    return "".join(tokens)


def _compile_glob(pattern: str) -> re.Pattern[str]:
    normalized = _validate_glob_pattern(pattern)
    while normalized.startswith("./"):
        normalized = normalized[2:]
    if normalized.endswith("/"):
        normalized += "**"

    raw_segments = [segment for segment in normalized.split("/") if segment]
    segments: list[str] = []
    for segment in raw_segments:
        if segment == "**" and segments and segments[-1] == "**":
            continue
        segments.append(segment)

    parts: list[str] = ["^"]
    for index, segment in enumerate(segments):
        is_last = index == len(segments) - 1
        if segment == "**":
            parts.append(".+" if is_last else "(?:.+/)?")
        else:
            parts.append(_segment_to_regex(segment))
            if not is_last:
                parts.append("/")
    parts.append("$")
    return re.compile("".join(parts))


def _declared_withheld_entrypoints(
    manifest: EnvPackageManifest | None,
) -> tuple[tuple[str, str, str], ...]:
    if (
        manifest is None
        or manifest.kind is not PackageKind.PYTHON_WHEEL
        or manifest.entrypoints is None
    ):
        return ()
    declared: list[tuple[str, str, str]] = []
    for field_name, entrypoint in (
        ("tasks", manifest.entrypoints.tasks),
        ("verifier", manifest.entrypoints.verifier),
        ("reference", manifest.entrypoints.reference),
    ):
        if not entrypoint:
            continue
        module_path = entrypoint.split(":", 1)[0].replace(".", "/")
        declared.append((field_name, entrypoint, module_path))
    return tuple(declared)


def _matches_entrypoint_module(
    relative: str,
    module_path: str,
) -> bool:
    if any(
        relative == f"{module_path}{suffix}"
        or relative.endswith(f"/{module_path}{suffix}")
        for suffix in _ENTRYPOINT_MODULE_SUFFIXES
    ):
        return True
    return (
        relative.startswith(f"{module_path}/")
        or f"/{module_path}/" in relative
    )


def _is_always_withheld_path(relative: str) -> bool:
    parts = PurePosixPath(relative).parts
    lowered_parts = tuple(part.lower() for part in parts)
    if any(part in ALWAYS_WITHHELD_DIRS for part in lowered_parts[:-1]):
        return True
    return any(
        part.startswith(ALWAYS_WITHHELD_PREFIXES) for part in lowered_parts
    )


def _is_harbor_tests_path(
    relative: str,
    manifest: EnvPackageManifest | None,
) -> bool:
    if manifest is None or manifest.kind is not PackageKind.HARBOR:
        return False
    directory_parts = PurePosixPath(relative).parts[:-1]
    return any(part.lower() == "tests" for part in directory_parts)


def _is_appledouble(path: Path) -> bool:
    if not path.name.startswith("._"):
        return False
    with path.open("rb") as stream:
        return stream.read(len(_APPLEDOUBLE_MAGIC)) == _APPLEDOUBLE_MAGIC


def _is_junk_file(path: Path) -> bool:
    name = path.name
    if name in SKIPPED_FILE_NAMES or name.endswith(SKIPPED_FILE_SUFFIXES):
        return True
    return _is_appledouble(path)


def _walk_entries(
    root: Path,
    *,
    excluded: frozenset[Path],
    refuse_secret_names: bool,
) -> tuple[list[tuple[str, Path]], list[str]]:
    regular_files: list[tuple[str, Path]] = []
    skipped_dirs: list[str] = []

    def _visit(directory: Path, prefix: str) -> None:
        with os.scandir(directory) as listing:
            entries = sorted(listing, key=lambda item: item.name)
        for entry in entries:
            rel_posix = f"{prefix}/{entry.name}" if prefix else entry.name
            entry_path = Path(entry.path)
            if entry.is_symlink():
                raise SymlinkError(
                    f"Symlink is not allowed in package: {rel_posix!r}",
                    path=rel_posix,
                )
            if excluded and entry_path.resolve() in excluded:
                continue
            if entry.is_dir(follow_symlinks=False):
                if entry.name in SKIPPED_DIR_NAMES:
                    skipped_dirs.append(rel_posix)
                    continue
                if secret_text(rel_posix):
                    if refuse_secret_names:
                        raise SecretFileError(
                            f"Secret directory is not allowed in package: {rel_posix!r}",
                            path=rel_posix,
                        )
                    skipped_dirs.append(rel_posix)
                    continue
                _visit(entry_path, rel_posix)
            elif entry.is_file(follow_symlinks=False):
                regular_files.append((rel_posix, entry_path))
            else:
                raise FileSelectionError(
                    f"Unsupported non-regular file in package: {rel_posix!r}"
                )

    _visit(root, "")
    regular_files.sort(key=lambda pair: pair[0])
    skipped_dirs.sort()
    return regular_files, skipped_dirs


def select(
    root: str | Path,
    manifest: EnvPackageManifest | None = None,
    *,
    refuse_secret_names: bool = False,
    extra_withheld: Sequence[str] = (),
    exclude_paths: Sequence[str | Path] = (),
) -> FileSelection:
    """Decide per-file shipping destinations across archives, public suite, and preview."""
    root_path = Path(root)
    if not root_path.exists():
        raise FileNotFoundError(f"Package directory not found: {root_path}")
    if not root_path.is_dir():
        raise NotADirectoryError(f"Package root is not a directory: {root_path}")
    resolved_root = root_path.resolve()

    excluded = frozenset(Path(path).resolve() for path in exclude_paths)
    declared_patterns = tuple(
        [*(manifest.withheld if manifest is not None else ()), *extra_withheld]
    )
    compiled_patterns = tuple(
        (pattern, _compile_glob(pattern)) for pattern in declared_patterns
    )
    matched_patterns: set[str] = set()
    declared_entrypoints = _declared_withheld_entrypoints(manifest)
    matched_entrypoints: set[tuple[str, str]] = set()

    walked_files, skipped_dirs = _walk_entries(
        resolved_root,
        excluded=excluded,
        refuse_secret_names=refuse_secret_names,
    )

    decisions: list[FileDecision] = []
    for relative, source_path in walked_files:
        filename = PurePosixPath(relative).name

        if _is_junk_file(source_path):
            decisions.append(
                FileDecision(
                    path=relative,
                    source_path=source_path,
                    disposition=FileDisposition.SKIPPED,
                    reason=FileReason.SKIPPED_JUNK,
                    environment_archive=False,
                    suite_archive=False,
                    public_suite=False,
                    preview=False,
                )
            )
            continue

        if secret_text(relative):
            if refuse_secret_names:
                raise SecretFileError(
                    f"Secret file is not allowed in package: {relative!r}",
                    path=relative,
                )
            decisions.append(
                FileDecision(
                    path=relative,
                    source_path=source_path,
                    disposition=FileDisposition.SKIPPED,
                    reason=FileReason.SKIPPED_SECRET_NAME,
                    environment_archive=False,
                    suite_archive=False,
                    public_suite=False,
                    preview=False,
                )
            )
            continue

        if filename in STRIPPED_FILE_NAMES:
            decisions.append(
                FileDecision(
                    path=relative,
                    source_path=source_path,
                    disposition=FileDisposition.STRIPPED,
                    reason=FileReason.STRIPPED_ARTIFACT,
                    environment_archive=False,
                    suite_archive=False,
                    public_suite=False,
                    preview=False,
                )
            )
            continue

        try:
            sha256_hex, size = inspect_public_file(source_path)
        except ValueError:
            raise SecretFileError(
                f"Secret material detected in file {relative!r}; remove it before packaging",
                path=relative,
            ) from None

        pattern_matched = False
        for pattern, regex in compiled_patterns:
            if regex.fullmatch(relative) is not None:
                matched_patterns.add(pattern)
                pattern_matched = True

        entrypoint_matched = False
        for field_name, entrypoint, module_path in declared_entrypoints:
            if _matches_entrypoint_module(relative, module_path):
                matched_entrypoints.add((field_name, entrypoint))
                entrypoint_matched = True

        withheld_reason: FileReason | None = None
        if entrypoint_matched:
            withheld_reason = FileReason.ENTRYPOINT_WITHHELD
        elif _is_always_withheld_path(relative):
            withheld_reason = FileReason.ALWAYS_WITHHELD
        elif _is_harbor_tests_path(relative, manifest):
            withheld_reason = FileReason.HARBOR_TESTS_WITHHELD
        elif pattern_matched:
            withheld_reason = FileReason.MANIFEST_WITHHELD

        if withheld_reason is not None:
            decisions.append(
                FileDecision(
                    path=relative,
                    source_path=source_path,
                    disposition=FileDisposition.WITHHELD,
                    reason=withheld_reason,
                    environment_archive=False,
                    suite_archive=True,
                    public_suite=False,
                    preview=False,
                    sha256=sha256_hex,
                    size=size,
                )
            )
        else:
            decisions.append(
                FileDecision(
                    path=relative,
                    source_path=source_path,
                    disposition=FileDisposition.PUBLIC,
                    reason=FileReason.PUBLIC,
                    environment_archive=True,
                    suite_archive=True,
                    public_suite=True,
                    preview=True,
                    sha256=sha256_hex,
                    size=size,
                )
            )

    unmatched = [
        pattern
        for pattern in declared_patterns
        if pattern not in matched_patterns
    ]
    if unmatched:
        raise UnmatchedWithheldPatternError(unmatched)

    unmatched_entrypoints = [
        (field_name, entrypoint)
        for field_name, entrypoint, _module_path in declared_entrypoints
        if (field_name, entrypoint) not in matched_entrypoints
    ]
    if unmatched_entrypoints:
        raise UnmatchedEntrypointError(unmatched_entrypoints)

    return FileSelection(
        root=resolved_root,
        decisions=tuple(decisions),
        skipped_dirs=tuple(skipped_dirs),
    )
