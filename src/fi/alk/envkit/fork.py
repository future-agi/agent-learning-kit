"""Fork creation (`alk env fork`), `[base]` override materialization, and fork sealing."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path, PurePosixPath
from typing import Any, Final

from pydantic import ValidationError

from fi.alk.bench.tau_world_sealing import _write_reproducible_tar_gz
from fi.alk.environments import designed
from fi.alk.environments.gates import GateReport, gate_world
from fi.alk.extensions.contracts import Task, ToolSpec
from fi.alk.harness.backends.files import secret_text
from fi.alk.harness.catalogue import load_catalogue
from fi.alk.harness.contract import AgentContract
from fi.alk.harness.folder import read_folder
from fi.alk.harness.leaks import TextIndex
from fi.alk.harness.leaks import leaks as scan_scenario_leaks
from fi.alk.harness.public_material import inspect_public_file
from fi.alk.harness.releases import (
    ATTACHED,
    ENVIRONMENT_MANIFEST,
    ENVIRONMENT_RELEASE_SCHEMA,
    POLICY,
    POLICY_TABLE,
    PROOFS,
    PROVISION,
    SCENARIOS,
    SERVERS,
    SPLITS,
    SUB_GOALS,
    SUITE_MANIFEST,
    TOOLS,
    WORLD,
    EnvironmentReleaseV1,
    Policy,
    PolicyProfile,
    ReleaseError,
    SuiteReleaseV1,
    _attached_files,
    _benchmark_release_digest,
    _parent_tables,
    _table_rows,
    list_files,
    load_environment_release,
    load_policy,
    load_servers,
    load_suite_release,
    load_tools,
    seal_environment_release,
    seal_suite_release,
    world_tool_specs,
)
from fi.alk.harness.simulator import SIMULATOR
from fi.alk.harness.suite_splits import dump_splits, read_splits
from fi.alk.harness.world import handler_host
from fi.alk.harness.world.snapshot import MANIFEST as WORLD_SNAPSHOT_MANIFEST
from fi.alk.harness.world.snapshot import WORLD_MODULE as WORLD_SNAPSHOT_MODULE
from fi.alk.harness.world.snapshot import _MODULE as WORLD_SNAPSHOT_MODULE_TEMPLATE
from fi.alk.harness.world.snapshot import restore as restore_world
from fi.alk.splits import TRAIN

from . import hub
from .certify import (
    CERTIFICATE_FILENAME,
    DEFAULT_REFERENCE_RUNS,
    ENV_PACKAGE_SOURCE,
    ENV_PACKAGE_WORLD_RUNTIME,
    ENVIRONMENT_RELEASE_ARCHIVE,
    EXIT_BAD_INPUT,
    EXIT_CERTIFIED,
    EXIT_REJECTED,
    EXIT_UNMEASURED,
    MAX_SAMPLE_TASKS,
    MIN_LEAK_ANSWER_LENGTH,
    PREVIEW_FILENAME,
    PUBLIC_SUITE_RELEASE_ARCHIVE,
    SUITE_RELEASE_ARCHIVE,
    CertificationResult,
    CertificationStatus,
    CheckId,
    CheckResult,
    CheckStatus,
    ReleaseDigests,
    RuntimeKind,
    SampleSummary,
    _build_certificate,
    _check_withheld_absent,
    _commit_certified_outputs,
    _extract_suite_held_out_answers,
    _paths_overlap,
    _SealedReleaseDirs,
    _slug_name,
    _StagedPackage,
    _summarize_checks,
    _validate_output_dir,
    _write_certificate_only,
    certify_package,
    sample_task_ids,
    scoped_handler_isolation,
    test_package,
)
from .files import (
    SKIPPED_DIR_NAMES,
    SKIPPED_FILE_NAMES,
    SKIPPED_FILE_SUFFIXES,
    STRIPPED_FILE_NAMES,
    FileSelectionError,
    UnmatchedEntrypointError,
    UnmatchedWithheldPatternError,
    _compile_glob,
    _declared_withheld_entrypoints,
    _is_always_withheld_path,
    _is_appledouble,
    _is_harbor_tests_path,
    _matches_entrypoint_module,
    select,
)
from .host import (
    IsolationError,
    PackageHost,
    PackageHostError,
    PackagePayload,
    is_hosted_or_sandbox_process,
    resolve_isolation_mode,
)
from .licenses import (
    LicenseDecision,
    LicenseViolationError,
    evaluate_licenses,
    validate_fork_licenses,
)
from .manifest import (
    MANIFEST_API_VERSION,
    MANIFEST_FILENAME,
    MANIFEST_SCHEMA_ID,
    AnswerExposure,
    BaseForkConfig,
    DataLicenseEntry,
    EntrypointsConfig,
    EnvDomain,
    EnvModality,
    EnvPackageManifest,
    ForkOverride,
    LicenseConfig,
    LimitsConfig,
    ManifestError,
    PackageKind,
    ReleaseSourceConfig,
    SplitsConfig,
    load_manifest,
    load_manifest_toml,
)
from .package import (
    LOCK_FILENAME,
    PackageError,
    PackageLock,
    build_lock,
    read_package,
    serialize_lock,
    verify_lock,
)
from .refs import RefError, parse_ref, parse_semver, validate_name
from .views import (
    EnvPreview,
    PreviewLeakError,
    PreviewValidationError,
    PublicSuiteError,
    PublicSuiteLeakError,
    _filter_actors_file,
    build_release_pair_preview,
    public_suite,
    scan_texts_for_leaks,
)

__all__ = [
    "DEFAULT_FORK_OVERRIDES",
    "DEFAULT_FORK_VERSION",
    "ENVIRONMENT_PRESERVING_OVERRIDES",
    "ForkCommand",
    "ForkError",
    "ForkLicenseError",
    "ForkLineageMode",
    "ForkResult",
    "MaterializedFork",
    "SealForkResult",
    "apply_fork_overrides",
    "dispatch_cli_subcommand",
    "fork_package",
    "materialize_fork",
    "merge_notices",
    "register_cli_subcommands",
    "render_manifest_toml",
    "seal_fork",
    "test_fork",
    "union_data_licenses",
]

DEFAULT_FORK_VERSION: Final[str] = "1.0.0"
DEFAULT_FORK_OVERRIDES: Final[tuple[ForkOverride, ...]] = (ForkOverride.TASKS,)
ENVIRONMENT_PRESERVING_OVERRIDES: Final[frozenset[ForkOverride]] = frozenset(
    {
        ForkOverride.TASKS,
        ForkOverride.EVENTS,
        ForkOverride.PERSONA,
        ForkOverride.VERIFIER,
    }
)

_NOTICE_DEFAULT_FILENAME: Final[str] = "NOTICE"
_ACTORS_FILENAME: Final[str] = "actors.json"
_POLICY_PROFILE_FILENAME: Final[str] = "policy_profile.json"
_MAX_PACKAGE_NAME_LEN: Final[int] = 40


class ForkCommand(str, Enum):
    FORK = "fork"


class ForkLineageMode(str, Enum):
    PRESERVED = "preserved"
    EXTENDS = "extends"
    TOOL_PACK = "tool_pack"
    DERIVED_FROM = "derived_from"


class ForkError(RuntimeError):
    """Actionable fork operation error carrying what happened and what to run next."""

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


class ForkLicenseError(ForkError, LicenseViolationError):
    """Raised when a fork violates base licence or share-alike obligations."""


@dataclass(frozen=True)
class ForkResult:
    status: str
    ref: str
    version: str
    kind: PackageKind
    destination: Path
    base_ref: str
    base_digest: str
    overrides: tuple[ForkOverride, ...]
    package_license: str
    data_licenses: tuple[str, ...]
    notice_file: str | None
    files_written: tuple[str, ...]
    pull_source: hub.PullSource
    base_environment_digest: str = ""
    warnings: tuple[str, ...] = ()
    manifest: EnvPackageManifest | None = None

    def to_dict(self) -> dict[str, Any]:
        document: dict[str, Any] = {
            "status": self.status,
            "ref": self.ref,
            "version": self.version,
            "kind": self.kind.value,
            "destination": str(self.destination),
            "base_ref": self.base_ref,
            "base_digest": self.base_digest,
            "overrides": [item.value for item in self.overrides],
            "package_license": self.package_license,
            "data_licenses": list(self.data_licenses),
            "notice_file": self.notice_file,
            "files_written": list(self.files_written),
            "pull_source": self.pull_source.value,
            "base_environment_digest": self.base_environment_digest,
            "warnings": list(self.warnings),
        }
        if self.manifest is not None:
            document["manifest"] = self.manifest.model_dump(
                mode="json", by_alias=True, exclude_none=True
            )
        return document


@dataclass(frozen=True)
class MaterializedFork:
    destination: Path
    manifest: EnvPackageManifest
    package_digest: str
    lineage_mode: ForkLineageMode
    base_ref: str
    base_digest: str
    base_environment_digest: str
    overrides: tuple[ForkOverride, ...]
    base_held_out_keys: frozenset[str]
    data_licenses: tuple[str, ...]
    notice_file: str | None
    files_written: tuple[str, ...]
    environment_digest: str = ""


@dataclass(frozen=True)
class SealForkResult:
    status: CertificationStatus
    exit_code: int
    lineage_mode: ForkLineageMode
    base_ref: str
    base_digest: str
    environment_digest: str
    suite_digest: str
    public_suite_digest: str | None
    package_digest: str
    output_dir: Path
    certificate: dict[str, Any]
    checks: tuple[CheckResult, ...]
    sample: SampleSummary
    materialized_dir: Path | None = None
    environment_archive_path: Path | None = None
    suite_archive_path: Path | None = None
    public_suite_archive_path: Path | None = None
    preview_path: Path | None = None
    certificate_path: Path | None = None


@dataclass(frozen=True)
class _LoadedBaseContext:
    kind: PackageKind
    ref: str
    package_digest: str
    manifest: EnvPackageManifest | None
    package_license: str
    data_licenses: tuple[DataLicenseEntry, ...]
    notice_text: str
    public_files: Mapping[str, bytes]
    held_out_keys: frozenset[str]
    root_dir: Path
    base_env_dir: Path | None = None
    base_env_release: EnvironmentReleaseV1 | None = None
    base_suite_dir: Path | None = None
    base_python_env_dir: Path | None = None


# ---------------------------------------------------------------------------
# Licence, notice, TOML, and path utilities
# ---------------------------------------------------------------------------


def union_data_licenses(
    base_entries: Sequence[DataLicenseEntry],
    fork_entries: Sequence[DataLicenseEntry],
) -> tuple[DataLicenseEntry, ...]:
    """Return the deduplicated union of base and fork data licence entries."""
    combined: list[DataLicenseEntry] = []
    seen: set[tuple[str, str, str, str]] = set()
    for entry in (*base_entries, *fork_entries):
        key = (entry.spdx, entry.holder, entry.source_url, entry.attribution)
        if key not in seen:
            seen.add(key)
            combined.append(entry)
    return tuple(combined)


def merge_notices(base_notice: str, fork_notice: str) -> str:
    """Return the deduplicated union of base and fork attribution notices."""
    paragraphs: list[str] = []
    seen: set[str] = set()
    for block in (base_notice, fork_notice):
        normalized = block.replace("\r\n", "\n").strip()
        if not normalized:
            continue
        for paragraph in normalized.split("\n\n"):
            cleaned = paragraph.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                paragraphs.append(cleaned)
    if not paragraphs:
        return ""
    return "\n\n".join(paragraphs) + "\n"


def _is_safe_relative_notice_path(value: str) -> bool:
    if not value or value != value.strip() or "\n" in value or "\r" in value:
        return False
    if value.startswith("/") or "\\" in value:
        return False
    parts = PurePosixPath(value).parts
    return bool(parts) and ".." not in parts and value != "."


def _read_notice_text(root: Path | None, notice_field: str | None) -> str:
    if root is not None:
        if notice_field is None:
            default_path = root / _NOTICE_DEFAULT_FILENAME
            if default_path.is_file() and not default_path.is_symlink():
                return default_path.read_text(encoding="utf-8")
            return ""
        if _is_safe_relative_notice_path(notice_field):
            candidate = root / notice_field
            if candidate.is_symlink():
                raise ForkError(
                    f"notice file {notice_field!r} cannot be a symlink.",
                    "replace the symlink with a regular NOTICE file and try again.",
                    exit_code=EXIT_BAD_INPUT,
                    code="package_unsafe_path",
                )
            if candidate.is_file():
                return candidate.read_text(encoding="utf-8")
    return notice_field or ""


def _resolve_notice_cli_input(raw_notice: str | None) -> str:
    if raw_notice is None:
        return ""
    if "\n" not in raw_notice and "\r" not in raw_notice:
        candidate = Path(raw_notice).expanduser()
        if candidate.is_file():
            return candidate.read_text(encoding="utf-8")
    return raw_notice


def _validate_licenses_for_fork(
    *,
    base_package_license: str,
    fork_package_license: str,
    base_data_licenses: Sequence[str],
    fork_data_licenses: Sequence[str],
) -> LicenseDecision:
    try:
        return validate_fork_licenses(
            base_package_license=base_package_license,
            fork_package_license=fork_package_license,
            base_data_licenses=base_data_licenses,
            fork_data_licenses=fork_data_licenses,
        )
    except LicenseViolationError as exc:
        raise ForkLicenseError(
            str(exc),
            f"use a compatible licence (for share-alike bases, keep '--license {base_package_license}').",
            exit_code=EXIT_REJECTED,
            code="license_fork_violation",
        ) from exc


def _toml_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _toml_str_list(values: Sequence[str]) -> str:
    return "[" + ", ".join(_toml_str(item) for item in values) + "]"


def render_manifest_toml(manifest: EnvPackageManifest) -> str:
    """Render an ``EnvPackageManifest`` deterministically to validated TOML."""
    lines: list[str] = [
        f"schema = {_toml_str(manifest.schema_id)}",
        f"api = {_toml_str(manifest.api)}",
        f"name = {_toml_str(manifest.name)}",
        f"version = {_toml_str(manifest.version)}",
        f"kind = {_toml_str(manifest.kind.value)}",
        f"title = {_toml_str(manifest.title)}",
        f"summary = {_toml_str(manifest.summary)}",
        f"domain = {_toml_str(manifest.domain.value)}",
        f"modalities = {_toml_str_list([item.value for item in manifest.modalities])}",
    ]
    if manifest.withheld:
        lines.append(f"withheld = {_toml_str_list(manifest.withheld)}")
    lines.append(f"answer_exposure = {_toml_str(manifest.answer_exposure.value)}")

    lines.extend(["", "[license]", f"package = {_toml_str(manifest.license.package)}"])
    if manifest.license.holder is not None:
        lines.append(f"holder = {_toml_str(manifest.license.holder)}")
    if manifest.license.source_url is not None:
        lines.append(f"source_url = {_toml_str(manifest.license.source_url)}")
    if manifest.license.notice is not None:
        lines.append(f"notice = {_toml_str(manifest.license.notice)}")

    for data_entry in manifest.license.data:
        lines.extend(
            [
                "",
                "[[license.data]]",
                f"spdx = {_toml_str(data_entry.spdx)}",
                f"holder = {_toml_str(data_entry.holder)}",
                f"source_url = {_toml_str(data_entry.source_url)}",
                f"attribution = {_toml_str(data_entry.attribution)}",
            ]
        )

    if manifest.entrypoints is not None:
        lines.extend(["", "[entrypoints]"])
        for field_name in ("world", "tasks", "verifier", "reference"):
            field_val = getattr(manifest.entrypoints, field_name)
            if field_val is not None:
                lines.append(f"{field_name} = {_toml_str(field_val)}")
        if manifest.entrypoints.tools:
            lines.append(f"tools = {_toml_str_list(manifest.entrypoints.tools)}")
        for field_name in ("events", "persona"):
            field_val = getattr(manifest.entrypoints, field_name)
            if field_val is not None:
                lines.append(f"{field_name} = {_toml_str(field_val)}")
    elif manifest.release is not None:
        lines.extend(["", "[release]", f"root = {_toml_str(manifest.release.root)}"])
    elif manifest.harbor is not None:
        lines.extend(["", "[harbor]", f"root = {_toml_str(manifest.harbor.root)}"])
    elif manifest.corpus is not None:
        lines.extend(["", "[corpus]", f"release = {_toml_str(manifest.corpus.release)}"])
    elif manifest.bundle is not None:
        lines.extend(["", "[bundle]", f"root = {_toml_str(manifest.bundle.root)}"])

    lines.extend(
        [
            "",
            "[splits]",
            f"train = {manifest.splits.train}",
            f"test = {manifest.splits.test}",
        ]
    )
    if manifest.splits.validation is not None:
        lines.append(f"validation = {manifest.splits.validation}")

    lines.extend(
        [
            "",
            "[limits]",
            f"max_turns = {manifest.limits.max_turns}",
            f"call_timeout_seconds = {manifest.limits.call_timeout_seconds}",
            f"memory_mb = {manifest.limits.memory_mb}",
        ]
    )

    if manifest.base is not None:
        lines.extend(
            [
                "",
                "[base]",
                f"ref = {_toml_str(manifest.base.ref)}",
                f"digest = {_toml_str(manifest.base.digest)}",
                f"override = {_toml_str_list([item.value for item in manifest.base.override])}",
            ]
        )

    rendered = "\n".join(lines) + "\n"
    load_manifest_toml(rendered)
    return rendered


def _parse_overrides(
    raw_overrides: Sequence[ForkOverride | str] | None,
) -> tuple[ForkOverride, ...]:
    items = DEFAULT_FORK_OVERRIDES if not raw_overrides else raw_overrides
    parsed: list[ForkOverride] = []
    seen: set[ForkOverride] = set()
    for item in items:
        try:
            override = item if isinstance(item, ForkOverride) else ForkOverride(str(item))
        except ValueError as exc:
            valid = ", ".join(entry.value for entry in ForkOverride)
            raise ForkError(
                f"invalid override {item!r}; expected one of: {valid}.",
                f"pass '--override' with one of: {valid}.",
                exit_code=EXIT_BAD_INPUT,
                code="invalid_override",
            ) from exc
        if override not in seen:
            seen.add(override)
            parsed.append(override)
    return tuple(parsed)


def _default_fork_name(base_handle: str, base_name: str) -> str:
    suffix = "-fork"
    max_prefix = _MAX_PACKAGE_NAME_LEN - len(suffix)
    prefix = base_name[:max_prefix].rstrip("-")
    candidate = f"{prefix}{suffix}"
    validate_name(candidate)
    return f"@{base_handle}/{candidate}"


def _fork_python_module_name(package_name: str, existing_roots: set[str]) -> str:
    base_mod = package_name.replace("-", "_")
    if not base_mod[0].isalpha():
        base_mod = f"env_{base_mod}"
    candidate = base_mod
    counter = 1
    while candidate in existing_roots:
        candidate = f"{base_mod}_fork" if counter == 1 else f"{base_mod}_fork_{counter}"
        counter += 1
    return candidate


def _validate_destination_ready(destination: Path, *, overwrite: bool) -> None:
    if destination.is_symlink():
        raise ForkError(
            f"refusing symlink destination {destination}.",
            "choose a regular directory path and try again.",
            exit_code=EXIT_BAD_INPUT,
            code="destination_unsafe",
        )
    if destination.exists():
        if not destination.is_dir():
            raise ForkError(
                f"destination path exists and is not a directory: {destination}.",
                "choose a new directory path and try again.",
                exit_code=EXIT_BAD_INPUT,
                code="destination_exists",
            )
        if any(destination.iterdir()) and not overwrite:
            raise ForkError(
                f"destination directory is not empty: {destination}.",
                "choose a new directory or pass '--overwrite' to replace it.",
                exit_code=EXIT_BAD_INPUT,
                code="destination_exists",
            )


def _commit_directory_atomically(
    staged_dir: Path,
    destination: Path,
    *,
    overwrite: bool,
) -> tuple[str, ...]:
    resolved_dest = destination.expanduser().resolve()
    _validate_destination_ready(resolved_dest, overwrite=overwrite)
    resolved_dest.parent.mkdir(parents=True, exist_ok=True)

    staging_sibling = Path(
        tempfile.mkdtemp(prefix=f".{resolved_dest.name}.fork-stage-", dir=resolved_dest.parent)
    )
    backup_dir: Path | None = None
    try:
        shutil.copytree(staged_dir, staging_sibling, dirs_exist_ok=True)
        written_files = tuple(
            sorted(
                path.relative_to(staging_sibling).as_posix()
                for path in staging_sibling.rglob("*")
                if path.is_file() and not path.is_symlink()
            )
        )
        if resolved_dest.exists():
            backup_dir = Path(
                tempfile.mkdtemp(
                    prefix=f".{resolved_dest.name}.fork-backup-",
                    dir=resolved_dest.parent,
                )
            )
            os.rmdir(backup_dir)
            os.rename(resolved_dest, backup_dir)
        os.rename(staging_sibling, resolved_dest)
    except BaseException:
        if backup_dir is not None and backup_dir.exists() and not resolved_dest.exists():
            os.rename(backup_dir, resolved_dest)
        shutil.rmtree(staging_sibling, ignore_errors=True)
        raise
    else:
        if backup_dir is not None and backup_dir.exists():
            shutil.rmtree(backup_dir, ignore_errors=True)
    return written_files


def _copy_tree_no_symlinks(source: Path, destination: Path) -> None:
    resolved_src = source.resolve()
    destination.mkdir(parents=True, exist_ok=True)
    for current_dir, dirnames, filenames in os.walk(
        resolved_src, topdown=True, followlinks=False
    ):
        current_path = Path(current_dir)
        kept_dirs: list[str] = []
        for dirname in sorted(dirnames):
            dir_path = current_path / dirname
            if dir_path.is_symlink():
                raise ForkError(
                    f"symlink is not allowed in package: {dir_path.relative_to(resolved_src).as_posix()!r}.",
                    "remove symlinks from the directory and try again.",
                    exit_code=EXIT_BAD_INPUT,
                    code="package_unsafe_path",
                )
            if dirname in SKIPPED_DIR_NAMES:
                continue
            kept_dirs.append(dirname)
        dirnames[:] = kept_dirs
        for filename in sorted(filenames):
            src_file = current_path / filename
            rel_posix = src_file.relative_to(resolved_src).as_posix()
            if src_file.is_symlink():
                raise ForkError(
                    f"symlink is not allowed in package: {rel_posix!r}.",
                    "remove symlinks from the directory and try again.",
                    exit_code=EXIT_BAD_INPUT,
                    code="package_unsafe_path",
                )
            if (
                filename in SKIPPED_FILE_NAMES
                or filename.endswith(SKIPPED_FILE_SUFFIXES)
                or _is_appledouble(src_file)
            ):
                continue
            dst_file = destination / rel_posix
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src_file, dst_file)


def _collect_public_base_files(
    root: Path,
    manifest: EnvPackageManifest | None,
) -> dict[str, bytes]:
    """Read ONLY non-withheld, non-secret, non-symlink files from a base directory."""
    resolved_root = root.resolve()
    compiled_withheld = tuple(
        _compile_glob(pattern)
        for pattern in (manifest.withheld if manifest is not None else ())
    )
    withheld_entrypoints = _declared_withheld_entrypoints(manifest)

    collected: dict[str, bytes] = {}

    def _visit(directory: Path, prefix: str) -> None:
        with os.scandir(directory) as listing:
            entries = sorted(listing, key=lambda entry: entry.name)
        for entry in entries:
            rel_posix = f"{prefix}/{entry.name}" if prefix else entry.name
            entry_path = Path(entry.path)
            if entry.is_symlink():
                raise ForkError(
                    f"symlink is not allowed in base package: {rel_posix!r}.",
                    "remove symlinks from the base package and try again.",
                    exit_code=EXIT_BAD_INPUT,
                    code="package_unsafe_path",
                )
            if entry.is_dir(follow_symlinks=False):
                if entry.name in SKIPPED_DIR_NAMES or secret_text(rel_posix):
                    continue
                _visit(entry_path, rel_posix)
                continue
            if not entry.is_file(follow_symlinks=False):
                raise ForkError(
                    f"unsupported non-regular file in base package: {rel_posix!r}.",
                    "remove non-regular files from the base package.",
                    exit_code=EXIT_BAD_INPUT,
                    code="package_unsafe_path",
                )
            filename = PurePosixPath(rel_posix).name
            if (
                filename in SKIPPED_FILE_NAMES
                or filename.endswith(SKIPPED_FILE_SUFFIXES)
                or _is_appledouble(entry_path)
                or secret_text(rel_posix)
                or filename in STRIPPED_FILE_NAMES
                or rel_posix == MANIFEST_FILENAME
            ):
                continue
            if _is_always_withheld_path(rel_posix):
                continue
            if _is_harbor_tests_path(rel_posix, manifest):
                continue
            if any(regex.fullmatch(rel_posix) is not None for regex in compiled_withheld):
                continue
            if any(
                _matches_entrypoint_module(rel_posix, module_path)
                for _field, _ep, module_path in withheld_entrypoints
            ):
                continue
            try:
                inspect_public_file(entry_path)
            except ValueError:
                raise ForkError(
                    f"secret material detected in base file {rel_posix!r}.",
                    "remove secrets before forking.",
                    exit_code=EXIT_BAD_INPUT,
                    code="package_contains_secret",
                ) from None
            collected[rel_posix] = entry_path.read_bytes()

    _visit(resolved_root, "")
    return collected


def _extract_train_only_suite(
    source_suite_dir: Path,
    destination_suite_dir: Path,
) -> list[str]:
    """Copy ONLY train scenarios and narrowed sub-goals from a base suite; zero held-out files."""
    destination_suite_dir.mkdir(parents=True, exist_ok=True)
    declared_splits: dict[str, str] | None = None
    if (source_suite_dir / SPLITS).is_file():
        parsed_splits = read_splits(source_suite_dir)
        if parsed_splits is not None:
            declared_splits = parsed_splits[1]

    scenarios_src = source_suite_dir / SCENARIOS
    kept_train_keys: list[str] = []
    kept_scenarios = []
    referenced_actor_ids: set[str] = set()

    if scenarios_src.is_dir():
        for folder in sorted(
            (entry for entry in scenarios_src.iterdir() if entry.is_dir()),
            key=lambda entry: entry.name,
        ):
            if folder.is_symlink():
                raise ForkError(
                    f"symlink scenario directory is not allowed: {folder.name!r}.",
                    "remove symlinks from the base suite.",
                    exit_code=EXIT_BAD_INPUT,
                    code="package_unsafe_path",
                )
            scenario = read_folder(source_suite_dir, folder.name)
            if scenario is None:
                continue
            if declared_splits is not None:
                assigned_split = declared_splits.get(scenario.scenario_key)
                if assigned_split != TRAIN:
                    continue
            _copy_tree_no_symlinks(folder, destination_suite_dir / SCENARIOS / folder.name)
            kept_train_keys.append(scenario.scenario_key)
            kept_scenarios.append(scenario)
            for actor in getattr(scenario, "actors", None) or ():
                actor_id = getattr(actor, "id", None)
                if actor_id:
                    referenced_actor_ids.add(str(actor_id))
            starts_with = getattr(scenario, "starts_with", None)
            if starts_with is not None and getattr(starts_with, "actor", None):
                referenced_actor_ids.add(str(starts_with.actor))

    for support_name in (SIMULATOR, _POLICY_PROFILE_FILENAME):
        src_support = source_suite_dir / support_name
        if src_support.is_file() and not src_support.is_symlink():
            shutil.copyfile(src_support, destination_suite_dir / support_name)

    actors_src = source_suite_dir / _ACTORS_FILENAME
    if actors_src.is_file() and not actors_src.is_symlink():
        _filter_actors_file(
            actors_src, destination_suite_dir / _ACTORS_FILENAME, referenced_actor_ids
        )

    sub_goals_src = source_suite_dir / SUB_GOALS
    if sub_goals_src.is_file() and not sub_goals_src.is_symlink():
        raw_catalogue = json.loads(sub_goals_src.read_text(encoding="utf-8"))
        train_goal_names = {
            goal_name for scenario in kept_scenarios for goal_name in scenario.sub_goals
        }
        filtered_catalogue = dict(raw_catalogue)
        filtered_catalogue["sub_goals"] = [
            goal
            for goal in (raw_catalogue.get("sub_goals") or [])
            if isinstance(goal, Mapping) and goal.get("name") in train_goal_names
        ]
        (destination_suite_dir / SUB_GOALS).write_text(
            json.dumps(filtered_catalogue, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    if kept_train_keys:
        (destination_suite_dir / SPLITS).write_bytes(
            dump_splits({key: TRAIN for key in sorted(kept_train_keys)})
        )
    return sorted(kept_train_keys)


def _scaffold_python_override_files(
    stage_dir: Path,
    fork_module: str,
    overrides: Sequence[ForkOverride],
) -> EntrypointsConfig:
    pkg_dir = stage_dir / "src" / fork_module
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")

    world_ep: str | None = None
    tasks_ep: str | None = None
    verifier_ep: str | None = None
    tools_eps: list[str] = []
    events_ep: str | None = None
    persona_ep: str | None = None

    if ForkOverride.WORLD in overrides:
        (pkg_dir / "world.py").write_text(
            'from __future__ import annotations\n\n'
            'from fi.alk.extensions import Task, World, tool\n\n\n'
            'class ForkWorld(World):\n'
            '    def reset(self, task: Task, seed: int) -> None:\n'
            '        self.values = dict(task.data)\n\n'
            '    @tool(writes=True)\n'
            '    def update_value(self, key: str, value: str) -> dict:\n'
            '        """Update one state key."""\n'
            '        self.values[key] = value\n'
            '        return {"key": key, "value": value}\n\n'
            '    def state(self) -> dict:\n'
            '        return {"values": self.values}\n',
            encoding="utf-8",
        )
        world_ep = f"{fork_module}.world:ForkWorld"

    if ForkOverride.TASKS in overrides:
        (pkg_dir / "tasks.py").write_text(
            'from __future__ import annotations\n\n'
            'from fi.alk.extensions import Task, TaskSource\n\n\n'
            'class ForkTasks(TaskSource):\n'
            '    def splits(self) -> dict[str, int]:\n'
            '        return {"train": 1, "test": 0}\n\n'
            '    def task(self, split: str, index: int) -> Task:\n'
            '        return Task(\n'
            '            id=f"fork-{split}-{index:03d}",\n'
            '            split=split,\n'
            '            prompt="Replace this stub with your forked task prompt.",\n'
            '            data={},\n'
            '            private={},\n'
            '        )\n',
            encoding="utf-8",
        )
        tasks_ep = f"{fork_module}.tasks:ForkTasks"

    if ForkOverride.VERIFIER in overrides:
        (pkg_dir / "verifier.py").write_text(
            'from __future__ import annotations\n\n'
            'from fi.alk.extensions import Evidence, EvidenceVerifier, FinishedRun\n\n\n'
            'class ForkVerifier(EvidenceVerifier):\n'
            '    def verify(self, run: FinishedRun) -> Evidence:\n'
            '        return Evidence(passed=False, world_state=run.state)\n',
            encoding="utf-8",
        )
        verifier_ep = f"{fork_module}.verifier:ForkVerifier"

    if ForkOverride.TOOLS in overrides:
        (pkg_dir / "tools.py").write_text(
            'from __future__ import annotations\n\n'
            'from fi.alk.extensions import ToolPack, tool\n\n\n'
            'class ForkToolPack(ToolPack):\n'
            '    @tool\n'
            '    def inspect_state(self) -> dict:\n'
            '        """Return a summary of the current world state."""\n'
            '        return {"state": self.world.state()}\n',
            encoding="utf-8",
        )
        tools_eps = [f"{fork_module}.tools:ForkToolPack"]

    if ForkOverride.EVENTS in overrides:
        (pkg_dir / "events.py").write_text(
            'from __future__ import annotations\n\n'
            'from fi.alk.extensions import Event, EventSource, Task\n\n\n'
            'class ForkEvents(EventSource):\n'
            '    def events(self, task: Task, seed: int) -> list[Event]:\n'
            '        return []\n',
            encoding="utf-8",
        )
        events_ep = f"{fork_module}.events:ForkEvents"

    if ForkOverride.PERSONA in overrides:
        (pkg_dir / "persona.py").write_text(
            'from __future__ import annotations\n\n'
            'from fi.alk.extensions import Persona\n\n\n'
            'class ForkPersona(Persona):\n'
            '    def opening(self) -> str:\n'
            '        return "Hello, I have a request."\n\n'
            '    def reply(self, agent_text: str) -> str:\n'
            '        return "Please continue."\n',
            encoding="utf-8",
        )
        persona_ep = f"{fork_module}.persona:ForkPersona"

    return EntrypointsConfig(
        world=world_ep,
        tasks=tasks_ep,
        verifier=verifier_ep,
        tools=tools_eps,
        events=events_ep,
        persona=persona_ep,
    )


def _extract_release_metadata_licenses(
    env_dir: Path,
) -> tuple[str | None, list[DataLicenseEntry], str, dict[str, Any]]:
    manifest_file = env_dir / ENVIRONMENT_MANIFEST
    if not manifest_file.is_file():
        return None, [], "", {}
    raw = json.loads(manifest_file.read_text(encoding="utf-8"))
    metadata = raw.get("metadata") if isinstance(raw, Mapping) else {}
    if not isinstance(metadata, Mapping):
        metadata = {}
    pkg_lic = metadata.get("license_spdx") or metadata.get("license")
    pkg_lic_str = str(pkg_lic).strip() if isinstance(pkg_lic, str) and pkg_lic.strip() else None
    raw_data = metadata.get("data_licenses")
    data_entries: list[DataLicenseEntry] = []
    if isinstance(raw_data, list):
        for entry in raw_data:
            if isinstance(entry, Mapping):
                try:
                    data_entries.append(DataLicenseEntry.model_validate(entry))
                except ValidationError:
                    continue
    notice_val = metadata.get("license_notice")
    notice_str = str(notice_val) if isinstance(notice_val, str) else ""
    return pkg_lic_str, data_entries, notice_str, dict(metadata)


# ---------------------------------------------------------------------------
# 1. `fork_package`: `alk env fork` (pull + `[base]` manifest, zero withheld files)
# ---------------------------------------------------------------------------


def fork_package(
    base_ref: str,
    destination: str | Path,
    *,
    overrides: Sequence[ForkOverride | str] = DEFAULT_FORK_OVERRIDES,
    name: str | None = None,
    version: str = DEFAULT_FORK_VERSION,
    package_license: str | None = None,
    data_licenses: Sequence[DataLicenseEntry | Mapping[str, Any]] = (),
    notice_text: str | None = None,
    title: str | None = None,
    summary: str | None = None,
    local_only: bool = False,
    registry_dir: str | Path | None = None,
    viewer_owner: str | None = None,
    org: str | None = None,
    team: str | None = None,
    base_url: str | None = None,
    overwrite: bool = False,
    environ: Mapping[str, str] | None = None,
    ledger_path: str | Path | None = None,
) -> ForkResult:
    """Pull a base environment (without executing code) and scaffold a clean fork workspace."""
    parsed_overrides = _parse_overrides(overrides)
    try:
        parsed_version = parse_semver(version).canonical
    except RefError as exc:
        raise ForkError(
            f"invalid fork version {version!r}: {exc}",
            "pass a strict semver version with '--version 1.0.0'.",
            exit_code=EXIT_BAD_INPUT,
            code="invalid_version",
        ) from exc

    normalized_fork_name: str | None = None
    if name is not None:
        try:
            parsed_name = parse_ref(name)
        except RefError as exc:
            raise ForkError(
                f"invalid fork name {name!r}: {exc}",
                "pass '--name @handle/name' without a version suffix.",
                exit_code=EXIT_BAD_INPUT,
                code="invalid_name",
            ) from exc
        if parsed_name.version is not None:
            raise ForkError(
                f"fork name {name!r} must not include a version suffix.",
                "pass the version separately with '--version 1.0.0'.",
                exit_code=EXIT_BAD_INPUT,
                code="invalid_name",
            )
        normalized_fork_name = parsed_name.unversioned

    extra_data_entries: list[DataLicenseEntry] = []
    for raw_entry in data_licenses:
        try:
            extra_data_entries.append(
                raw_entry
                if isinstance(raw_entry, DataLicenseEntry)
                else DataLicenseEntry.model_validate(raw_entry)
            )
        except ValidationError as exc:
            raise ForkError(
                f"invalid data licence entry: {exc}",
                "provide valid spdx, holder, source_url, and attribution fields.",
                exit_code=EXIT_BAD_INPUT,
                code="invalid_data_license",
            ) from exc

    resolved_destination = Path(destination).expanduser().resolve()
    _validate_destination_ready(resolved_destination, overwrite=overwrite)

    try:
        parse_ref(base_ref)
    except RefError as exc:
        raise ForkError(
            f"invalid base reference {base_ref!r}: {exc}",
            "pass a base reference in '@handle/name' or '@handle/name@1.0.0' form.",
            exit_code=EXIT_BAD_INPUT,
            code="invalid_ref",
        ) from exc

    with tempfile.TemporaryDirectory(prefix="alk-env-fork-") as tmp_str:
        scratch = Path(tmp_str)
        pulled_dir = scratch / "pulled_base"
        effective_ledger = (
            ledger_path if ledger_path is not None else scratch / "pull_ledger.json"
        )
        pull_result = hub.pull_package(
            base_ref,
            pulled_dir,
            local_only=local_only,
            registry_dir=registry_dir,
            viewer_owner=viewer_owner,
            org=org,
            team=team,
            base_url=base_url,
            overwrite=False,
            environ=environ,
            ledger_path=effective_ledger,
        )

        base_manifest = pull_result.manifest
        base_env_digest = pull_result.environment_digest
        if base_manifest is not None:
            base_kind = base_manifest.kind
            base_pkg_license = base_manifest.license.package
            base_data_entries = list(base_manifest.license.data)
            base_notice_text = _read_notice_text(pulled_dir, base_manifest.license.notice)
            base_domain = base_manifest.domain
            base_modalities = list(base_manifest.modalities)
            base_limits = base_manifest.limits
            base_answer_exposure = base_manifest.answer_exposure
            default_title = f"{base_manifest.title} (fork)"
            default_summary = f"Fork of {pull_result.ref}."
        elif (pulled_dir / "environment" / ENVIRONMENT_MANIFEST).is_file():
            base_kind = PackageKind.RELEASE_PAIR
            loaded_env = load_environment_release(pulled_dir / "environment")
            base_env_digest = base_env_digest or loaded_env.digest
            meta_lic, meta_data, meta_notice, env_meta = _extract_release_metadata_licenses(
                pulled_dir / "environment"
            )
            base_pkg_license = meta_lic or package_license or "Apache-2.0"
            base_data_entries = meta_data
            disk_notice = _read_notice_text(pulled_dir, None)
            base_notice_text = merge_notices(meta_notice, disk_notice)
            raw_domain = env_meta.get("domain")
            try:
                base_domain = EnvDomain(str(raw_domain)) if raw_domain else EnvDomain.GENERAL
            except ValueError:
                base_domain = EnvDomain.GENERAL
            raw_modalities = env_meta.get("modalities")
            parsed_modalities: list[EnvModality] = []
            if isinstance(raw_modalities, list):
                for item in raw_modalities:
                    try:
                        parsed_modalities.append(EnvModality(str(item)))
                    except ValueError:
                        continue
            base_modalities = parsed_modalities or [EnvModality.TEXT, EnvModality.TOOL]
            base_limits = LimitsConfig()
            base_answer_exposure = AnswerExposure.WITHHELD
            default_title = f"{pull_result.name} fork"
            default_summary = f"Fork of {pull_result.ref}."
        else:
            raise ForkError(
                f"pulled base {pull_result.ref} has neither {MANIFEST_FILENAME} nor a sealed environment release.",
                "ensure the base environment was published as an ALK environment package.",
                exit_code=EXIT_REJECTED,
                code="base_invalid",
            )

        fork_pkg_license = (
            package_license if package_license is not None else base_pkg_license
        )
        merged_data_entries = union_data_licenses(base_data_entries, extra_data_entries)
        license_decision = _validate_licenses_for_fork(
            base_package_license=base_pkg_license,
            fork_package_license=fork_pkg_license,
            base_data_licenses=[entry.spdx for entry in base_data_entries],
            fork_data_licenses=[entry.spdx for entry in merged_data_entries],
        )

        merged_notice = merge_notices(base_notice_text, notice_text or "")
        if license_decision.notice_required and not merged_notice:
            merged_notice = f"Forked from {pull_result.ref} ({base_pkg_license}).\n"
        notice_filename = _NOTICE_DEFAULT_FILENAME if merged_notice else None

        fork_name = normalized_fork_name or _default_fork_name(
            pull_result.handle, pull_result.name
        )
        fork_ref_obj = parse_ref(fork_name)
        fork_stage = scratch / "fork_stage"
        fork_stage.mkdir(parents=True, exist_ok=True)

        base_config = BaseForkConfig(
            ref=pull_result.ref,
            digest=pull_result.package_digest,
            override=list(parsed_overrides),
        )
        fork_license = LicenseConfig(
            package=fork_pkg_license,
            notice=notice_filename,
            data=list(merged_data_entries),
        )

        entrypoints_cfg: EntrypointsConfig | None = None
        release_cfg: ReleaseSourceConfig | None = None
        harbor_cfg = base_manifest.harbor if base_manifest is not None else None
        corpus_cfg = base_manifest.corpus if base_manifest is not None else None
        bundle_cfg = base_manifest.bundle if base_manifest is not None else None

        if base_kind is PackageKind.PYTHON_WHEEL:
            public_files = _collect_public_base_files(pulled_dir, base_manifest)
            existing_pkg_roots: set[str] = set()
            for rel_path, content in sorted(public_files.items()):
                if rel_path == _NOTICE_DEFAULT_FILENAME:
                    continue
                target = fork_stage / rel_path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
                parts = PurePosixPath(rel_path).parts
                if len(parts) >= 2 and parts[0] == "src":
                    existing_pkg_roots.add(parts[1])
                elif parts:
                    existing_pkg_roots.add(parts[0].removesuffix(".py"))

            fork_module = _fork_python_module_name(
                fork_ref_obj.name, existing_pkg_roots
            )
            entrypoints_cfg = _scaffold_python_override_files(
                fork_stage, fork_module, parsed_overrides
            )
            splits_cfg = SplitsConfig(train=1, test=0)
        elif base_kind is PackageKind.RELEASE_PAIR:
            rel_root_str = (
                base_manifest.release.root
                if base_manifest is not None and base_manifest.release is not None
                else "."
            )
            base_release_dir = (pulled_dir / rel_root_str).resolve()
            stage_release_dir = (fork_stage / rel_root_str).resolve()
            stage_release_dir.mkdir(parents=True, exist_ok=True)

            # Copy non-withheld files outside suite/, keeping presealed environment/ intact.
            public_files = _collect_public_base_files(pulled_dir, base_manifest)
            suite_rel_prefix = (
                "suite/"
                if rel_root_str == "."
                else f"{rel_root_str.rstrip('/')}/suite/"
            )
            for rel_path, content in sorted(public_files.items()):
                if rel_path == _NOTICE_DEFAULT_FILENAME:
                    continue
                if rel_path.startswith(suite_rel_prefix):
                    continue
                target = fork_stage / rel_path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)

            if (stage_release_dir / "environment" / ENVIRONMENT_MANIFEST).is_file():
                base_env_digest = (
                    base_env_digest
                    or load_environment_release(stage_release_dir / "environment").digest
                )

            base_suite_src = base_release_dir / "suite"
            kept_train_keys: list[str] = []
            if base_suite_src.is_dir():
                kept_train_keys = _extract_train_only_suite(
                    base_suite_src, stage_release_dir / "suite"
                )
            release_cfg = ReleaseSourceConfig(root=rel_root_str)
            splits_cfg = SplitsConfig(train=max(1, len(kept_train_keys)), test=0)
        else:
            public_files = _collect_public_base_files(pulled_dir, base_manifest)
            for rel_path, content in sorted(public_files.items()):
                if rel_path == _NOTICE_DEFAULT_FILENAME:
                    continue
                target = fork_stage / rel_path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
            train_count = (
                max(1, base_manifest.splits.train) if base_manifest is not None else 1
            )
            splits_cfg = SplitsConfig(train=train_count, test=0)

        if merged_notice:
            (fork_stage / _NOTICE_DEFAULT_FILENAME).write_text(
                merged_notice, encoding="utf-8"
            )

        fork_manifest = EnvPackageManifest.model_validate(
            {
                "schema": MANIFEST_SCHEMA_ID,
                "api": MANIFEST_API_VERSION,
                "name": fork_name,
                "version": parsed_version,
                "kind": base_kind,
                "title": (title or default_title)[:120],
                "summary": (summary or default_summary)[:280],
                "domain": base_domain,
                "modalities": base_modalities,
                "withheld": [],
                "answer_exposure": base_answer_exposure,
                "license": fork_license,
                "entrypoints": entrypoints_cfg,
                "release": release_cfg,
                "harbor": harbor_cfg,
                "corpus": corpus_cfg,
                "bundle": bundle_cfg,
                "splits": splits_cfg,
                "limits": base_limits,
                "base": base_config,
            }
        )
        (fork_stage / MANIFEST_FILENAME).write_text(
            render_manifest_toml(fork_manifest),
            encoding="utf-8",
        )

        files_written = _commit_directory_atomically(
            fork_stage, resolved_destination, overwrite=overwrite
        )

    return ForkResult(
        status="forked",
        ref=fork_manifest.ref.canonical,
        version=fork_manifest.version,
        kind=fork_manifest.kind,
        destination=resolved_destination,
        base_ref=base_config.ref,
        base_digest=base_config.digest,
        overrides=parsed_overrides,
        package_license=fork_manifest.license.package,
        data_licenses=tuple(entry.spdx for entry in fork_manifest.license.data),
        notice_file=fork_manifest.license.notice,
        files_written=files_written,
        pull_source=pull_result.source,
        base_environment_digest=base_env_digest,
        warnings=pull_result.warnings,
        manifest=fork_manifest,
    )


# ---------------------------------------------------------------------------
# 2. Loading base context, applying `[base]` overrides, and sealing forks
# ---------------------------------------------------------------------------


def _build_base_release_pair_env(
    base_release_root: Path,
    *,
    base_manifest: EnvPackageManifest | None,
    base_package_digest: str,
    target_env_dir: Path,
) -> EnvironmentReleaseV1:
    """Resolve a sealed EnvironmentReleaseV1 for a release_pair base (verbatim if presealed)."""
    presealed_env = base_release_root / "environment"
    if (presealed_env / ENVIRONMENT_MANIFEST).is_file():
        load_environment_release(presealed_env)
        _copy_tree_no_symlinks(presealed_env, target_env_dir)
        return load_environment_release(target_env_dir)

    if (base_release_root / designed.SPEC).is_file():
        designed.build_environment(base_release_root, target_env_dir)
        built = load_environment_release(target_env_dir)
        extra_meta: dict[str, Any] = {}
        if base_manifest is not None:
            extra_meta = {
                "source": ENV_PACKAGE_SOURCE,
                "package_name": base_manifest.name,
                "package_version": base_manifest.version,
                "package_digest": base_package_digest,
            }
        return seal_environment_release(
            target_env_dir,
            name=built.name,
            derived_from=built.provenance.derived_from,
            metadata={**built.metadata, **extra_meta},
        )

    raise ForkError(
        f"base release_pair at {base_release_root} has neither sealed environment/release.json "
        f"nor designed source ({designed.SPEC}).",
        "pass a valid release_pair base package directory or certified output directory.",
        exit_code=EXIT_BAD_INPUT,
        code="base_release_invalid",
    )


def _collect_base_held_out_keys(
    *,
    kind: PackageKind,
    base_dir: Path,
    base_manifest: EnvPackageManifest | None,
    base_suite_dir: Path | None,
    extra_held_out_ids: Sequence[str],
    hosted: bool,
    environ: Mapping[str, str] | None,
) -> frozenset[str]:
    held_out: set[str] = {
        key.strip() for key in extra_held_out_ids if isinstance(key, str) and key.strip()
    }
    if kind is PackageKind.RELEASE_PAIR and base_suite_dir is not None:
        if (base_suite_dir / SPLITS).is_file():
            try:
                parsed = read_splits(base_suite_dir)
            except ReleaseError:
                parsed = None
            if parsed is not None:
                held_out.update(
                    key for key, split_name in parsed[1].items() if split_name != TRAIN
                )
    elif (
        kind is PackageKind.PYTHON_WHEEL
        and base_manifest is not None
        and base_manifest.entrypoints is not None
        and base_manifest.entrypoints.tasks is not None
    ):
        try:
            with PackageHost.from_directory(
                base_dir,
                manifest=base_manifest,
                hosted=hosted,
                environ=environ,
            ) as base_host:
                with base_host.open_verifier() as base_verifier:
                    base_splits = base_verifier.splits()
                    for split_name in ("validation", "test"):
                        for idx in range(base_splits.get(split_name, 0)):
                            held_out.add(base_verifier.task(split_name, idx).id)
        except (PackageHostError, PackageError, FileSelectionError, OSError):
            # A pulled base without withheld files has no local tasks entrypoint to inspect.
            pass
    return frozenset(held_out)


def _load_base_context(
    base_path: Path,
    fork_manifest: EnvPackageManifest,
    scratch: Path,
    *,
    extra_held_out_ids: Sequence[str] = (),
    hosted: bool = False,
    environ: Mapping[str, str] | None = None,
) -> _LoadedBaseContext:
    if fork_manifest.base is None:
        raise ForkError(
            "fork manifest declares no [base] table.",
            "add a [base] section with ref, digest, and override to alk-env.toml.",
            exit_code=EXIT_BAD_INPUT,
            code="missing_base_config",
        )
    if not base_path.exists():
        raise ForkError(
            f"base package path not found: {base_path}.",
            "pass a valid '--base' package directory or archive.",
            exit_code=EXIT_BAD_INPUT,
            code="base_not_found",
        )

    base_stage = scratch / "staged_pkg"
    base_stage.mkdir(parents=True, exist_ok=True)
    base_manifest: EnvPackageManifest | None = None
    base_package_digest: str
    base_ref: str
    base_python_env_dir: Path | None = None

    if base_path.is_file():
        try:
            loaded = read_package(base_path, expected_digest=fork_manifest.base.digest)
        except (PackageError, FileSelectionError, OSError) as exc:
            code = (
                "base_digest_mismatch"
                if "digest mismatch" in str(exc).lower()
                else "base_package_invalid"
            )
            raise ForkError(
                f"invalid base archive {base_path}: {exc}",
                "verify the base archive and [base].digest in alk-env.toml.",
                exit_code=EXIT_BAD_INPUT,
                code=code,
            ) from exc
        for rel_path, content in loaded.files.items():
            dest = base_stage / rel_path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content)
        base_manifest = loaded.manifest
        base_package_digest = loaded.package_digest
        base_ref = base_manifest.ref.canonical
    elif base_path.is_dir():
        manifest_file = base_path / MANIFEST_FILENAME
        if manifest_file.is_symlink():
            raise ForkError(
                f"base {MANIFEST_FILENAME} cannot be a symlink.",
                "replace the symlink with a regular manifest file.",
                exit_code=EXIT_BAD_INPUT,
                code="package_unsafe_path",
            )
        if manifest_file.is_file():
            try:
                base_manifest = load_manifest(manifest_file)
            except (ManifestError, ValidationError, OSError) as exc:
                raise ForkError(
                    f"invalid base {MANIFEST_FILENAME}: {exc}",
                    "fix the base manifest and try again.",
                    exit_code=EXIT_BAD_INPUT,
                    code="base_manifest_invalid",
                ) from exc
            base_ref = base_manifest.ref.canonical
            if base_ref != fork_manifest.base.ref:
                raise ForkError(
                    f"base package ref {base_ref!r} does not match manifest base.ref "
                    f"{fork_manifest.base.ref!r}.",
                    "pass the matching base package or update [base].ref in alk-env.toml.",
                    exit_code=EXIT_BAD_INPUT,
                    code="base_ref_mismatch",
                )

            lock_file = base_path / LOCK_FILENAME
            if lock_file.is_file():
                try:
                    lock = verify_lock(base_path, expected_digest=fork_manifest.base.digest)
                except (PackageError, FileSelectionError) as exc:
                    code = (
                        "base_digest_mismatch"
                        if "digest mismatch" in str(exc).lower()
                        else "base_package_invalid"
                    )
                    raise ForkError(
                        f"base lock verification failed: {exc}",
                        "ensure '--base' matches [base].digest in alk-env.toml.",
                        exit_code=EXIT_BAD_INPUT,
                        code=code,
                    ) from exc
                base_package_digest = lock.digest
                _copy_tree_no_symlinks(base_path, base_stage)
            else:
                try:
                    full_selection = select(base_path, base_manifest)
                except (UnmatchedWithheldPatternError, UnmatchedEntrypointError):
                    # Base is a pulled base whose withheld files were already stripped.
                    base_package_digest = fork_manifest.base.digest
                    _copy_tree_no_symlinks(base_path, base_stage)
                except (FileSelectionError, OSError) as exc:
                    raise ForkError(
                        f"invalid base package {base_path}: {exc}",
                        "fix the base package and try again.",
                        exit_code=EXIT_BAD_INPUT,
                        code="base_package_invalid",
                    ) from exc
                else:
                    computed_lock = build_lock(full_selection, base_manifest)
                    if computed_lock.digest != fork_manifest.base.digest:
                        raise ForkError(
                            f"base package digest {computed_lock.digest} does not match "
                            f"manifest base.digest {fork_manifest.base.digest}.",
                            "re-pin [base].digest or pass the exact base version.",
                            exit_code=EXIT_BAD_INPUT,
                            code="base_digest_mismatch",
                        )
                    base_package_digest = computed_lock.digest
                    _copy_tree_no_symlinks(base_path, base_stage)
        elif (base_path / "environment" / ENVIRONMENT_MANIFEST).is_file():
            # Sealed output or Hub release_pair pull directory without alk-env.toml.
            _copy_tree_no_symlinks(base_path, base_stage)
            raw_env = json.loads(
                (base_stage / "environment" / ENVIRONMENT_MANIFEST).read_text(encoding="utf-8")
            )
            env_meta = raw_env.get("metadata") if isinstance(raw_env, Mapping) else {}
            if not isinstance(env_meta, Mapping):
                env_meta = {}
            is_wheel_release = raw_env.get("world_runtime") == ENV_PACKAGE_WORLD_RUNTIME
            if is_wheel_release:
                base_python_env_dir = base_stage / "environment"
                pkg_inside = base_stage / "environment" / WORLD / "package"
                if (pkg_inside / MANIFEST_FILENAME).is_file():
                    base_manifest = load_manifest(pkg_inside / MANIFEST_FILENAME)
            cert_file = base_stage / CERTIFICATE_FILENAME
            cert_pkg: Mapping[str, Any] = {}
            if cert_file.is_file():
                try:
                    raw_cert = json.loads(cert_file.read_text(encoding="utf-8"))
                    if isinstance(raw_cert, Mapping) and isinstance(
                        raw_cert.get("package"), Mapping
                    ):
                        cert_pkg = raw_cert["package"]
                except (OSError, json.JSONDecodeError):
                    cert_pkg = {}
            base_package_digest = str(
                cert_pkg.get("digest")
                or env_meta.get("package_digest")
                or fork_manifest.base.digest
            )
            if base_package_digest != fork_manifest.base.digest:
                raise ForkError(
                    f"base package digest {base_package_digest} does not match "
                    f"manifest base.digest {fork_manifest.base.digest}.",
                    "pass the matching base release or update [base].digest.",
                    exit_code=EXIT_BAD_INPUT,
                    code="base_digest_mismatch",
                )
            if cert_pkg.get("name") and cert_pkg.get("version"):
                base_ref = f"{cert_pkg['name']}@{cert_pkg['version']}"
            elif env_meta.get("package_name") and env_meta.get("package_version"):
                base_ref = f"{env_meta['package_name']}@{env_meta['package_version']}"
            else:
                base_ref = fork_manifest.base.ref
        else:
            raise ForkError(
                f"base directory {base_path} contains neither {MANIFEST_FILENAME} nor environment/{ENVIRONMENT_MANIFEST}.",
                "pass a valid base environment package directory.",
                exit_code=EXIT_BAD_INPUT,
                code="base_manifest_missing",
            )
    else:
        raise ForkError(
            f"base path must be a directory or archive: {base_path}.",
            "pass a valid base directory or .tar.gz package archive.",
            exit_code=EXIT_BAD_INPUT,
            code="base_package_invalid",
        )

    if base_ref != fork_manifest.base.ref:
        raise ForkError(
            f"base package ref {base_ref!r} does not match manifest base.ref "
            f"{fork_manifest.base.ref!r}.",
            "pass the matching base package or update [base].ref in alk-env.toml.",
            exit_code=EXIT_BAD_INPUT,
            code="base_ref_mismatch",
        )

    if base_manifest is not None:
        base_kind = base_manifest.kind
        base_pkg_license = base_manifest.license.package
        base_data_entries = tuple(base_manifest.license.data)
        base_notice_text = _read_notice_text(base_stage, base_manifest.license.notice)
        public_files = _collect_public_base_files(base_stage, base_manifest)
    else:
        base_kind = (
            PackageKind.PYTHON_WHEEL
            if base_python_env_dir is not None
            else PackageKind.RELEASE_PAIR
        )
        meta_lic, meta_data, meta_notice, _ = _extract_release_metadata_licenses(
            base_stage / "environment"
        )
        base_pkg_license = meta_lic or fork_manifest.license.package
        base_data_entries = tuple(meta_data)
        base_notice_text = merge_notices(meta_notice, _read_notice_text(base_stage, None))
        public_files = _collect_public_base_files(base_stage, None)

    if base_kind is not fork_manifest.kind:
        raise ForkError(
            f"fork kind {fork_manifest.kind.value!r} does not match base kind {base_kind.value!r}.",
            f"set kind = {base_kind.value!r} in alk-env.toml to match the base package.",
            exit_code=EXIT_BAD_INPUT,
            code="base_kind_mismatch",
        )

    base_env_dir: Path | None = None
    base_env_release: EnvironmentReleaseV1 | None = None
    base_suite_dir: Path | None = None

    if base_kind is PackageKind.RELEASE_PAIR:
        rel_root_str = (
            base_manifest.release.root
            if base_manifest is not None and base_manifest.release is not None
            else "."
        )
        base_release_root = (base_stage / rel_root_str).resolve()
        base_env_dir = scratch / "base_env_sealed"
        try:
            base_env_release = _build_base_release_pair_env(
                base_release_root,
                base_manifest=base_manifest,
                base_package_digest=base_package_digest,
                target_env_dir=base_env_dir,
            )
        except ReleaseError as exc:
            raise ForkError(
                f"base environment release is invalid ({exc.code}): {exc.detail}",
                "verify the base environment release and try again.",
                exit_code=EXIT_BAD_INPUT,
                code=f"base_{exc.code}",
            ) from exc
        candidate_suite = base_release_root / "suite"
        if candidate_suite.is_dir():
            base_suite_dir = candidate_suite

    held_out_keys = _collect_base_held_out_keys(
        kind=base_kind,
        base_dir=base_stage,
        base_manifest=base_manifest,
        base_suite_dir=base_suite_dir,
        extra_held_out_ids=extra_held_out_ids,
        hosted=hosted,
        environ=environ,
    )

    return _LoadedBaseContext(
        kind=base_kind,
        ref=base_ref,
        package_digest=base_package_digest,
        manifest=base_manifest,
        package_license=base_pkg_license,
        data_licenses=base_data_entries,
        notice_text=base_notice_text,
        public_files=public_files,
        held_out_keys=held_out_keys,
        root_dir=base_stage,
        base_env_dir=base_env_dir,
        base_env_release=base_env_release,
        base_suite_dir=base_suite_dir,
        base_python_env_dir=base_python_env_dir,
    )


def _determine_lineage_mode(
    kind: PackageKind,
    overrides: Sequence[ForkOverride],
    base_ctx: _LoadedBaseContext,
) -> ForkLineageMode:
    override_set = set(overrides)
    if ForkOverride.WORLD in override_set:
        return ForkLineageMode.DERIVED_FROM
    if ForkOverride.TOOLS in override_set:
        if kind is PackageKind.PYTHON_WHEEL:
            return ForkLineageMode.TOOL_PACK
        if kind is PackageKind.RELEASE_PAIR:
            if (
                base_ctx.base_env_release is not None
                and base_ctx.base_env_release.extends is not None
            ):
                return ForkLineageMode.DERIVED_FROM
            return ForkLineageMode.EXTENDS
    return ForkLineageMode.PRESERVED


def _verify_additive_extension_invariants(
    child_root: Path,
    parent_root: Path,
) -> None:
    """Verify additive-only extension invariants without the single-level depth restriction."""
    problems: list[str] = []
    child_tools = {tool.name: tool for tool in load_tools(child_root)}
    for tool in load_tools(parent_root):
        if child_tools.get(tool.name) != tool:
            problems.append(f"tool {tool.name} removed or redefined")
            continue
        handler = Path(WORLD) / "handlers" / f"{tool.name}.py"
        if (child_root / handler).read_bytes() != (parent_root / handler).read_bytes():
            problems.append(f"handler {tool.name} changed")
    child_rules = {rule.id: rule for rule in load_policy(child_root).rules}
    for rule in load_policy(parent_root).rules:
        if child_rules.get(rule.id) != rule:
            problems.append(f"rule {rule.id} removed or changed")
    if load_servers(child_root) != load_servers(parent_root):
        problems.append(f"{SERVERS} changed; attached servers belong to the base release")
    if _attached_files(child_root) != _attached_files(parent_root):
        problems.append(f"{ATTACHED}/ changed; attached folders belong to the base release")
    parent_db = parent_root / WORLD / "world.sqlite"
    child_db = child_root / WORLD / "world.sqlite"
    if parent_db.is_file():
        if not child_db.is_file():
            problems.append("world store removed")
        else:
            child_schema = _parent_tables(child_db)
            for table, sql in _parent_tables(parent_db).items():
                if child_schema.get(table) != sql:
                    problems.append(f"table {table} altered")
                elif table != POLICY_TABLE and _table_rows(
                    child_db, table
                ) != _table_rows(parent_db, table):
                    problems.append(f"table {table} rows changed")
    if problems:
        raise ReleaseError("environment_extension_invalid", "; ".join(problems))


def _refresh_world_snapshot_metadata(env_dir: Path) -> None:
    """Sync ``world/manifest.json`` and ``world/world.py`` after additive tool/table merges."""
    world_dir = env_dir / WORLD
    manifest_path = world_dir / WORLD_SNAPSHOT_MANIFEST
    world_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    all_tools = load_tools(env_dir)
    tool_names = sorted(tool.name for tool in all_tools)
    specs = world_tool_specs(env_dir)
    world_manifest["tools"] = tool_names
    world_manifest["tool_specs"] = list(specs)

    db_path = world_dir / "world.sqlite"
    if db_path.is_file():
        conn = sqlite3.connect(db_path)
        try:
            tables: dict[str, int] = {}
            for (table_name,) in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
            ).fetchall():
                if table_name.startswith("sqlite_") or table_name == POLICY_TABLE:
                    continue
                count_row = conn.execute(f'SELECT COUNT(*) FROM "{table_name}"').fetchone()
                tables[table_name] = int(count_row[0]) if count_row else 0
            world_manifest["tables"] = tables
        finally:
            conn.close()

    manifest_path.write_text(
        json.dumps(world_manifest, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    (world_dir / WORLD_SNAPSHOT_MODULE).write_text(
        WORLD_SNAPSHOT_MODULE_TEMPLATE.format(
            agent=str(world_manifest.get("agent") or "environment"),
            notes=str(world_manifest.get("notes") or "Extended environment world."),
            tools=json.dumps(list(specs), indent=4),
            handler_names=json.dumps(tool_names),
        ),
        encoding="utf-8",
    )


def _merge_release_pair_tools_extension(
    *,
    base_env_dir: Path,
    fork_release_root: Path,
    target_env_dir: Path,
) -> None:
    """Merge additive tools, handlers, SQL tables, and policy rules onto a copy of ``base_env_dir``."""
    _copy_tree_no_symlinks(base_env_dir, target_env_dir)
    (target_env_dir / ENVIRONMENT_MANIFEST).unlink(missing_ok=True)

    base_tools = load_tools(base_env_dir)
    base_tools_by_name = {tool.name: tool for tool in base_tools}
    base_policy = load_policy(base_env_dir)
    base_rules_by_id = {rule.id: rule for rule in base_policy.rules}

    fork_env_dir = fork_release_root / "environment"
    if fork_env_dir.is_dir():
        tools_source_dir = fork_env_dir
        handlers_source_dir = fork_env_dir / WORLD / "handlers"
        policy_source_dir = fork_env_dir
        sql_candidates = (
            fork_env_dir / "world.sql",
            fork_release_root / "world.sql",
            fork_release_root / "world_extra.sql",
        )
        fork_db = fork_env_dir / WORLD / "world.sqlite"
        if fork_db.is_file() and fork_db.read_bytes() != (base_env_dir / WORLD / "world.sqlite").read_bytes():
            shutil.copyfile(fork_db, target_env_dir / WORLD / "world.sqlite")
    else:
        tools_source_dir = fork_release_root
        handlers_source_dir = fork_release_root / "handlers"
        policy_source_dir = fork_release_root
        sql_candidates = (
            fork_release_root / "world.sql",
            fork_release_root / "world_extra.sql",
        )

    if (tools_source_dir / TOOLS).is_file():
        fork_tools = load_tools(tools_source_dir)
        merged_tools = list(base_tools)
        for tool in fork_tools:
            if tool.name in base_tools_by_name:
                if tool != base_tools_by_name[tool.name]:
                    raise ReleaseError(
                        "environment_extension_invalid",
                        f"tool {tool.name} redefined by fork",
                    )
            else:
                merged_tools.append(tool)
        (target_env_dir / TOOLS).write_text(
            json.dumps(
                [tool.model_dump(mode="json") for tool in merged_tools],
                indent=2,
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )

    if handlers_source_dir.is_dir():
        target_handlers_dir = target_env_dir / WORLD / "handlers"
        target_handlers_dir.mkdir(parents=True, exist_ok=True)
        for handler_file in sorted(handlers_source_dir.glob("*.py")):
            if handler_file.is_symlink():
                raise ForkError(
                    f"symlink handler is not allowed: {handler_file.name!r}.",
                    "replace the symlink with a regular Python file.",
                    exit_code=EXIT_BAD_INPUT,
                    code="package_unsafe_path",
                )
            tool_name = handler_file.stem
            target_handler = target_handlers_dir / handler_file.name
            if tool_name in base_tools_by_name and target_handler.is_file():
                if handler_file.read_bytes() != target_handler.read_bytes():
                    raise ReleaseError(
                        "environment_extension_invalid",
                        f"handler {tool_name} modified by fork",
                    )
            else:
                shutil.copyfile(handler_file, target_handler)

    if (policy_source_dir / POLICY).is_file():
        fork_policy = load_policy(policy_source_dir)
        merged_rules = list(base_policy.rules)
        for rule in fork_policy.rules:
            if rule.id in base_rules_by_id:
                if rule != base_rules_by_id[rule.id]:
                    raise ReleaseError(
                        "environment_extension_invalid",
                        f"rule {rule.id} modified by fork",
                    )
            else:
                merged_rules.append(rule)
        merged_policy = Policy(rules=merged_rules)
        (target_env_dir / POLICY).write_text(
            json.dumps(merged_policy.model_dump(mode="json"), indent=2, ensure_ascii=False)
            + "\n",
            encoding="utf-8",
        )
        new_defaults = merged_policy.parameters()
        if new_defaults and (target_env_dir / WORLD / "world.sqlite").is_file():
            conn = sqlite3.connect(target_env_dir / WORLD / "world.sqlite")
            try:
                with conn:
                    conn.execute(
                        f"CREATE TABLE IF NOT EXISTS {POLICY_TABLE} "
                        "(name TEXT PRIMARY KEY, value TEXT NOT NULL)"
                    )
                    for param_name, param in new_defaults.items():
                        conn.execute(
                            f"INSERT OR IGNORE INTO {POLICY_TABLE} (name, value) VALUES (?, ?)",
                            (param_name, json.dumps(param.default)),
                        )
            finally:
                conn.close()

    for sql_file in sql_candidates:
        if sql_file.is_file() and not sql_file.is_symlink():
            db_path = target_env_dir / WORLD / "world.sqlite"
            if db_path.is_file():
                conn = sqlite3.connect(db_path)
                try:
                    with conn:
                        conn.executescript(sql_file.read_text(encoding="utf-8"))
                except sqlite3.Error as exc:
                    raise ReleaseError(
                        "environment_extension_invalid",
                        f"failed to apply extension SQL {sql_file.name}: {exc}",
                    ) from exc
                finally:
                    conn.close()
            break

    _refresh_world_snapshot_metadata(target_env_dir)


def _merge_release_pair_suite(
    *,
    base_suite_dir: Path | None,
    fork_suite_dir: Path | None,
    overrides: Sequence[ForkOverride],
    fork_manifest: EnvPackageManifest,
    base_held_out_keys: frozenset[str],
    target_suite_dir: Path,
) -> None:
    """Assemble the fork's suite directory cleanly without copying any base held-out files."""
    target_suite_dir.mkdir(parents=True, exist_ok=True)
    fork_scenarios_dir = (
        fork_suite_dir / SCENARIOS if fork_suite_dir is not None else None
    )
    fork_has_scenarios = bool(
        fork_scenarios_dir is not None
        and fork_scenarios_dir.is_dir()
        and any(entry.is_dir() for entry in fork_scenarios_dir.iterdir())
    )
    fork_replaces_scenarios = fork_has_scenarios and (
        ForkOverride.TASKS in overrides
        or ForkOverride.WORLD in overrides
        or (
            fork_scenarios_dir is not None
            and any(
                (entry / "scenario.json").is_file()
                for entry in fork_scenarios_dir.iterdir()
                if entry.is_dir()
            )
        )
    )

    if fork_replaces_scenarios:
        assert fork_suite_dir is not None
        _copy_tree_no_symlinks(fork_suite_dir, target_suite_dir)
        for generated in (SUITE_MANIFEST, PROOFS, PROVISION):
            (target_suite_dir / generated).unlink(missing_ok=True)
        # Inherit missing suite support files from base (never held-out scenarios!).
        if base_suite_dir is not None:
            for support_name in (SIMULATOR, _POLICY_PROFILE_FILENAME):
                if not (target_suite_dir / support_name).is_file():
                    src_support = base_suite_dir / support_name
                    if src_support.is_file() and not src_support.is_symlink():
                        shutil.copyfile(src_support, target_suite_dir / support_name)
    else:
        # Start from base's train-only suite (zero held-out tasks/answers), then overlay fork edits.
        if base_suite_dir is not None:
            _extract_train_only_suite(base_suite_dir, target_suite_dir)
        if fork_suite_dir is not None and fork_suite_dir.is_dir():
            for top_name in (SIMULATOR, _POLICY_PROFILE_FILENAME, SUB_GOALS, _ACTORS_FILENAME, SPLITS):
                src_file = fork_suite_dir / top_name
                if src_file.is_file() and not src_file.is_symlink():
                    shutil.copyfile(src_file, target_suite_dir / top_name)
            if fork_scenarios_dir is not None and fork_scenarios_dir.is_dir():
                for folder in sorted(
                    (entry for entry in fork_scenarios_dir.iterdir() if entry.is_dir()),
                    key=lambda entry: entry.name,
                ):
                    dest_folder = target_suite_dir / SCENARIOS / folder.name
                    dest_folder.mkdir(parents=True, exist_ok=True)
                    fork_checks = folder / "checks"
                    if fork_checks.is_dir():
                        dest_checks = dest_folder / "checks"
                        if dest_checks.exists():
                            shutil.rmtree(dest_checks)
                        _copy_tree_no_symlinks(fork_checks, dest_checks)
                    for item in sorted(folder.iterdir(), key=lambda entry: entry.name):
                        if item.name == "checks":
                            continue
                        if item.is_symlink():
                            raise ForkError(
                                f"symlink is not allowed in suite: {item.name!r}.",
                                "remove symlinks from the suite directory.",
                                exit_code=EXIT_BAD_INPUT,
                                code="package_unsafe_path",
                            )
                        if item.is_file():
                            shutil.copyfile(item, dest_folder / item.name)
                        elif item.is_dir():
                            _copy_tree_no_symlinks(item, dest_folder / item.name)

    # Discover scenario keys present in target_suite_dir.
    scenario_keys: list[str] = []
    if (target_suite_dir / SCENARIOS).is_dir():
        for folder in sorted(
            (entry for entry in (target_suite_dir / SCENARIOS).iterdir() if entry.is_dir()),
            key=lambda entry: entry.name,
        ):
            scenario = read_folder(target_suite_dir, folder.name)
            if scenario is not None:
                scenario_keys.append(scenario.scenario_key)

    if (target_suite_dir / SPLITS).is_file():
        parsed_splits = read_splits(target_suite_dir)
        split_map = parsed_splits[1] if parsed_splits is not None else {}
    else:
        if (
            fork_manifest.splits.test == 0
            and (fork_manifest.splits.validation or 0) == 0
            and scenario_keys
        ):
            split_map = {key: TRAIN for key in sorted(scenario_keys)}
            (target_suite_dir / SPLITS).write_bytes(dump_splits(split_map))
        else:
            split_map = {}

    leaked_keys = sorted(
        key
        for key, split_name in split_map.items()
        if split_name == TRAIN and key in base_held_out_keys
    )
    if leaked_keys:
        raise ForkError(
            f"Base held-out task {leaked_keys[0]!r} cannot move into fork train split.",
            "remove base held-out task IDs from the fork's train split and try again.",
            exit_code=EXIT_REJECTED,
            code="fork_split_leak",
        )


def _merge_python_wheel_fork(
    *,
    fork_dir: Path,
    fork_manifest: EnvPackageManifest,
    base_ctx: _LoadedBaseContext,
    overrides: Sequence[ForkOverride],
    merged_data_entries: Sequence[DataLicenseEntry],
    merged_notice: str,
    notice_filename: str | None,
    stage_dir: Path,
) -> EnvPackageManifest:
    assert fork_manifest.entrypoints is not None
    assert base_ctx.manifest is not None and base_ctx.manifest.entrypoints is not None
    base_ep = base_ctx.manifest.entrypoints
    fork_ep = fork_manifest.entrypoints
    override_set = set(overrides)

    # Validate undeclared entrypoint overrides.
    if ForkOverride.WORLD in override_set:
        resolved_world = fork_ep.world
    else:
        if fork_ep.world is not None and fork_ep.world != base_ep.world:
            raise ForkError(
                f"fork overrides entrypoints.world ({fork_ep.world!r} != {base_ep.world!r}) "
                "without declaring 'world' in [base].override.",
                "add 'world' to [base].override or inherit the base world entrypoint.",
                exit_code=EXIT_REJECTED,
                code="undeclared_world_override",
            )
        resolved_world = base_ep.world

    if ForkOverride.TOOLS in override_set:
        resolved_tools = list(dict.fromkeys([*base_ep.tools, *fork_ep.tools]))
    else:
        extra_tools = [tool for tool in fork_ep.tools if tool not in base_ep.tools]
        if extra_tools:
            raise ForkError(
                f"fork adds entrypoints.tools ({extra_tools!r}) without declaring 'tools' in [base].override.",
                "add 'tools' to [base].override or remove extra tool entrypoints.",
                exit_code=EXIT_REJECTED,
                code="undeclared_tools_override",
            )
        resolved_tools = list(base_ep.tools)

    if ForkOverride.EVENTS in override_set:
        resolved_events = fork_ep.events
    else:
        if fork_ep.events is not None and fork_ep.events != base_ep.events:
            raise ForkError(
                "fork overrides entrypoints.events without declaring 'events' in [base].override.",
                "add 'events' to [base].override or inherit the base events entrypoint.",
                exit_code=EXIT_REJECTED,
                code="undeclared_events_override",
            )
        resolved_events = base_ep.events

    if ForkOverride.PERSONA in override_set:
        resolved_persona = fork_ep.persona
    else:
        if fork_ep.persona is not None and fork_ep.persona != base_ep.persona:
            raise ForkError(
                "fork overrides entrypoints.persona without declaring 'persona' in [base].override.",
                "add 'persona' to [base].override or inherit the base persona entrypoint.",
                exit_code=EXIT_REJECTED,
                code="undeclared_persona_override",
            )
        resolved_persona = base_ep.persona

    # A fork never receives base's withheld tasks/verifier/reference.
    resolved_tasks = fork_ep.tasks
    resolved_verifier = fork_ep.verifier
    resolved_reference = fork_ep.reference

    # Copy non-withheld base files first.
    notice_skip_names = {
        name
        for name in (
            _NOTICE_DEFAULT_FILENAME,
            base_ctx.manifest.license.notice,
            fork_manifest.license.notice,
        )
        if name and _is_safe_relative_notice_path(name)
    }
    base_world_module = (
        base_ep.world.split(":", 1)[0].replace(".", "/") if base_ep.world else ""
    )

    for rel_path, content in sorted(base_ctx.public_files.items()):
        if rel_path in notice_skip_names:
            continue
        dest = stage_dir / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content)

    # Copy fork's files (both public and fork's own withheld files), refusing undeclared world edits.
    try:
        fork_selection = select(fork_dir, fork_manifest)
    except (FileSelectionError, OSError) as exc:
        raise ForkError(
            f"invalid fork package {fork_dir}: {exc}",
            "fix the fork package files and try again.",
            exit_code=EXIT_BAD_INPUT,
            code="fork_package_invalid",
        ) from exc

    for decision in fork_selection.suite_files:
        rel_path = decision.path
        if rel_path == MANIFEST_FILENAME or rel_path in notice_skip_names:
            continue
        fork_bytes = decision.source_path.read_bytes()
        if (
            ForkOverride.WORLD not in override_set
            and base_world_module
            and _matches_entrypoint_module(rel_path, base_world_module)
            and rel_path in base_ctx.public_files
            and fork_bytes != base_ctx.public_files[rel_path]
        ):
            raise ForkError(
                f"fork modifies base world file {rel_path!r} without declaring 'world' in [base].override.",
                "add 'world' to [base].override or leave the base world file unchanged.",
                exit_code=EXIT_REJECTED,
                code="undeclared_world_override",
            )
        dest = stage_dir / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(fork_bytes)

    if merged_notice and notice_filename:
        notice_path = stage_dir / notice_filename
        notice_path.parent.mkdir(parents=True, exist_ok=True)
        notice_path.write_text(merged_notice, encoding="utf-8")

    merged_entrypoints = EntrypointsConfig(
        world=resolved_world,
        tasks=resolved_tasks,
        verifier=resolved_verifier,
        reference=resolved_reference,
        tools=resolved_tools,
        events=resolved_events,
        persona=resolved_persona,
    )
    merged_license = LicenseConfig(
        package=fork_manifest.license.package,
        holder=fork_manifest.license.holder,
        source_url=fork_manifest.license.source_url,
        notice=notice_filename,
        data=list(merged_data_entries),
    )
    return fork_manifest.model_copy(
        update={
            "entrypoints": merged_entrypoints,
            "license": merged_license,
        }
    )


def apply_fork_overrides(
    fork_dir: str | Path,
    base: str | Path,
    destination: str | Path,
    *,
    base_held_out_ids: Sequence[str] = (),
    overwrite: bool = False,
    hosted: bool = False,
    environ: Mapping[str, str] | None = None,
) -> MaterializedFork:
    """Apply `[base]` overrides onto a copy of non-withheld base files to build a self-contained fork."""
    resolved_fork = Path(fork_dir).expanduser().resolve()
    resolved_base = Path(base).expanduser().resolve()
    resolved_dest = Path(destination).expanduser().resolve()

    if _paths_overlap(resolved_dest, resolved_fork) or _paths_overlap(
        resolved_dest, resolved_base
    ):
        raise ForkError(
            "materialization destination must not overlap fork_dir or base.",
            "choose a separate destination directory.",
            exit_code=EXIT_BAD_INPUT,
            code="output_dir_overlap",
        )
    _validate_destination_ready(resolved_dest, overwrite=overwrite)

    if not resolved_fork.is_dir():
        raise ForkError(
            f"fork directory not found: {fork_dir}.",
            "pass an existing fork package directory.",
            exit_code=EXIT_BAD_INPUT,
            code="fork_not_found",
        )
    manifest_path = resolved_fork / MANIFEST_FILENAME
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise ForkError(
            f"{MANIFEST_FILENAME} not found in fork directory {resolved_fork}.",
            "run 'alk env fork' or create alk-env.toml with a [base] section.",
            exit_code=EXIT_BAD_INPUT,
            code="manifest_missing",
        )
    try:
        fork_manifest = load_manifest(manifest_path)
    except (ManifestError, ValidationError, OSError) as exc:
        raise ForkError(
            f"invalid fork {MANIFEST_FILENAME}: {exc}",
            "fix alk-env.toml in the fork directory and try again.",
            exit_code=EXIT_BAD_INPUT,
            code="manifest_invalid",
        ) from exc

    if fork_manifest.base is None:
        raise ForkError(
            f"{MANIFEST_FILENAME} in {resolved_fork} has no [base] section.",
            "add [base] with ref, digest, and override to alk-env.toml.",
            exit_code=EXIT_BAD_INPUT,
            code="missing_base_config",
        )

    overrides = tuple(fork_manifest.base.override)

    with tempfile.TemporaryDirectory(prefix="alk-env-materialize-") as tmp_str:
        scratch = Path(tmp_str)
        base_ctx = _load_base_context(
            resolved_base,
            fork_manifest,
            scratch,
            extra_held_out_ids=base_held_out_ids,
            hosted=hosted,
            environ=environ,
        )

        merged_data_entries = union_data_licenses(
            base_ctx.data_licenses, fork_manifest.license.data
        )
        license_decision = _validate_licenses_for_fork(
            base_package_license=base_ctx.package_license,
            fork_package_license=fork_manifest.license.package,
            base_data_licenses=[entry.spdx for entry in base_ctx.data_licenses],
            fork_data_licenses=[entry.spdx for entry in merged_data_entries],
        )

        fork_notice_text = _read_notice_text(
            resolved_fork, fork_manifest.license.notice
        )
        merged_notice = merge_notices(base_ctx.notice_text, fork_notice_text)
        if license_decision.notice_required and not merged_notice:
            merged_notice = f"Forked from {base_ctx.ref} ({base_ctx.package_license}).\n"
        if fork_manifest.license.notice and _is_safe_relative_notice_path(
            fork_manifest.license.notice
        ):
            notice_filename: str | None = fork_manifest.license.notice
        else:
            notice_filename = _NOTICE_DEFAULT_FILENAME if merged_notice else None

        lineage_mode = _determine_lineage_mode(
            fork_manifest.kind, overrides, base_ctx
        )

        stage_dir = scratch / "materialized_stage"
        stage_dir.mkdir(parents=True, exist_ok=True)
        sealed_env_digest = ""

        if fork_manifest.kind is PackageKind.PYTHON_WHEEL:
            materialized_manifest = _merge_python_wheel_fork(
                fork_dir=resolved_fork,
                fork_manifest=fork_manifest,
                base_ctx=base_ctx,
                overrides=overrides,
                merged_data_entries=merged_data_entries,
                merged_notice=merged_notice,
                notice_filename=notice_filename,
                stage_dir=stage_dir,
            )
            base_env_digest = ""
        elif fork_manifest.kind is PackageKind.RELEASE_PAIR:
            assert base_ctx.base_env_dir is not None
            assert base_ctx.base_env_release is not None
            assert fork_manifest.release is not None
            base_env_digest = base_ctx.base_env_release.digest
            fork_release_root = (resolved_fork / fork_manifest.release.root).resolve()
            env_dest = stage_dir / "environment"
            suite_dest = stage_dir / "suite"

            pkg_metadata: dict[str, Any] = {
                "source": ENV_PACKAGE_SOURCE,
                "package_name": fork_manifest.name,
                "package_version": fork_manifest.version,
                "forked_from": fork_manifest.base.ref,
            }
            try:
                if lineage_mode is ForkLineageMode.PRESERVED:
                    _copy_tree_no_symlinks(base_ctx.base_env_dir, env_dest)
                    sealed_env = load_environment_release(env_dest)
                elif lineage_mode is ForkLineageMode.EXTENDS:
                    _merge_release_pair_tools_extension(
                        base_env_dir=base_ctx.base_env_dir,
                        fork_release_root=fork_release_root,
                        target_env_dir=env_dest,
                    )
                    sealed_env = seal_environment_release(
                        env_dest,
                        name=_slug_name(fork_manifest.package_name),
                        parent_root=base_ctx.base_env_dir,
                        derived_from=fork_manifest.base.digest,
                        metadata=pkg_metadata,
                    )
                elif ForkOverride.TOOLS in overrides and ForkOverride.WORLD not in overrides:
                    # Fork-of-a-fork tools override: parent is already an extension, use derived_from.
                    _merge_release_pair_tools_extension(
                        base_env_dir=base_ctx.base_env_dir,
                        fork_release_root=fork_release_root,
                        target_env_dir=env_dest,
                    )
                    _verify_additive_extension_invariants(env_dest, base_ctx.base_env_dir)
                    sealed_env = seal_environment_release(
                        env_dest,
                        name=_slug_name(fork_manifest.package_name),
                        parent_root=None,
                        derived_from=fork_manifest.base.digest,
                        metadata=pkg_metadata,
                    )
                else:
                    # World override: new root environment with derived_from=<base digest>.
                    if (fork_release_root / designed.SPEC).is_file():
                        designed.build_environment(fork_release_root, env_dest)
                        built_env = load_environment_release(env_dest)
                        sealed_env = seal_environment_release(
                            env_dest,
                            name=built_env.name,
                            parent_root=None,
                            derived_from=fork_manifest.base.digest,
                            metadata={**built_env.metadata, **pkg_metadata},
                        )
                    elif (fork_release_root / "environment" / ENVIRONMENT_MANIFEST).is_file():
                        _copy_tree_no_symlinks(fork_release_root / "environment", env_dest)
                        loaded_fork_env = load_environment_release(env_dest)
                        (env_dest / ENVIRONMENT_MANIFEST).unlink(missing_ok=True)
                        sealed_env = seal_environment_release(
                            env_dest,
                            name=loaded_fork_env.name,
                            parent_root=None,
                            derived_from=fork_manifest.base.digest,
                            metadata={**loaded_fork_env.metadata, **pkg_metadata},
                        )
                    else:
                        raise ForkError(
                            f"world override requires designed source ({designed.SPEC}) or "
                            f"environment/{ENVIRONMENT_MANIFEST} in {fork_release_root}.",
                            "provide the replacement environment files in the fork directory.",
                            exit_code=EXIT_BAD_INPUT,
                            code="world_override_missing",
                        )
            except ReleaseError as exc:
                raise ForkError(
                    f"failed to seal fork environment ({exc.code}): {exc.detail}",
                    "fix the fork environment overrides and try again.",
                    exit_code=EXIT_REJECTED,
                    code=exc.code,
                ) from exc

            sealed_env_digest = sealed_env.digest
            fork_suite_src = fork_release_root / "suite"
            _merge_release_pair_suite(
                base_suite_dir=base_ctx.base_suite_dir,
                fork_suite_dir=fork_suite_src if fork_suite_src.is_dir() else None,
                overrides=overrides,
                fork_manifest=fork_manifest,
                base_held_out_keys=base_ctx.held_out_keys,
                target_suite_dir=suite_dest,
            )

            if merged_notice and notice_filename:
                notice_path = stage_dir / notice_filename
                notice_path.parent.mkdir(parents=True, exist_ok=True)
                notice_path.write_text(merged_notice, encoding="utf-8")

            merged_license = LicenseConfig(
                package=fork_manifest.license.package,
                holder=fork_manifest.license.holder,
                source_url=fork_manifest.license.source_url,
                notice=notice_filename,
                data=list(merged_data_entries),
            )
            materialized_manifest = fork_manifest.model_copy(
                update={
                    "release": ReleaseSourceConfig(root="."),
                    "license": merged_license,
                }
            )
        else:
            raise ForkError(
                f"fork override materialization is not supported for kind {fork_manifest.kind.value!r}.",
                "fork materialization supports 'python_wheel' and 'release_pair' packages.",
                exit_code=EXIT_BAD_INPUT,
                code="kind_not_supported",
            )

        (stage_dir / MANIFEST_FILENAME).write_text(
            render_manifest_toml(materialized_manifest),
            encoding="utf-8",
        )
        try:
            stage_selection = select(stage_dir, materialized_manifest)
        except (FileSelectionError, OSError) as exc:
            raise ForkError(
                f"materialized fork failed file selection: {exc}",
                "verify withheld patterns, entrypoints, and package files in alk-env.toml.",
                exit_code=EXIT_BAD_INPUT,
                code="materialized_invalid",
            ) from exc

        lock: PackageLock = build_lock(stage_selection, materialized_manifest)
        (stage_dir / LOCK_FILENAME).write_bytes(serialize_lock(lock))

        files_written = _commit_directory_atomically(
            stage_dir, resolved_dest, overwrite=overwrite
        )

    return MaterializedFork(
        destination=resolved_dest,
        manifest=materialized_manifest,
        package_digest=lock.digest,
        lineage_mode=lineage_mode,
        base_ref=base_ctx.ref,
        base_digest=base_ctx.package_digest,
        base_environment_digest=base_env_digest,
        overrides=overrides,
        base_held_out_keys=base_ctx.held_out_keys,
        data_licenses=tuple(entry.spdx for entry in materialized_manifest.license.data),
        notice_file=materialized_manifest.license.notice,
        files_written=files_written,
        environment_digest=sealed_env_digest,
    )


materialize_fork = apply_fork_overrides


# ---------------------------------------------------------------------------
# Helpers for `seal_fork`
# ---------------------------------------------------------------------------


def _archive_directory(directory: Path, archive_path: Path) -> str:
    payload = {
        file_path.relative_to(directory).as_posix(): file_path.read_bytes()
        for file_path in sorted(directory.rglob("*"))
        if file_path.is_file() and not file_path.is_symlink()
    }
    return _write_reproducible_tar_gz(archive_path, payload)


def _build_base_python_wheel_env_release(
    base_ctx: _LoadedBaseContext,
    target_env_dir: Path,
    *,
    hosted: bool,
    environ: Mapping[str, str] | None,
) -> tuple[str, tuple[ToolSpec, ...]]:
    """Build (or copy) the exact sealed environment release for a python_wheel base."""
    if base_ctx.base_python_env_dir is not None and (
        base_ctx.base_python_env_dir / ENVIRONMENT_MANIFEST
    ).is_file():
        _copy_tree_no_symlinks(base_ctx.base_python_env_dir, target_env_dir)
        raw = json.loads(
            (target_env_dir / ENVIRONMENT_MANIFEST).read_text(encoding="utf-8")
        )
        raw_tools = json.loads((target_env_dir / TOOLS).read_text(encoding="utf-8"))
        tools = tuple(ToolSpec.model_validate(item) for item in raw_tools)
        return str(raw["digest"]), tools

    assert base_ctx.manifest is not None and base_ctx.manifest.entrypoints is not None
    base_manifest = base_ctx.manifest
    base_ep = base_manifest.entrypoints
    base_license_decision = evaluate_licenses(
        base_manifest.license.package,
        [entry.spdx for entry in base_manifest.license.data],
    )

    world_files = dict(base_ctx.public_files)
    manifest_file = base_ctx.root_dir / MANIFEST_FILENAME
    if manifest_file.is_file():
        world_files[MANIFEST_FILENAME] = manifest_file.read_bytes()

    payload = PackagePayload(
        manifest=base_manifest,
        world_files=world_files,
        verifier_files=world_files,
    )
    try:
        with PackageHost(payload, hosted=hosted, environ=environ) as host:
            with host.open_world() as world:
                world_tools = world.tools
    except (IsolationError, PackageHostError) as exc:
        raise ForkError(
            f"isolation_unavailable: failed to load base world: {exc}",
            "set ALK_HANDLER_ISOLATION=process (or namespace on Linux) and try again.",
            exit_code=EXIT_UNMEASURED,
            code="isolation_unavailable",
        ) from exc

    target_env_dir.mkdir(parents=True, exist_ok=True)
    tools_payload = [spec.model_dump(mode="json") for spec in world_tools]
    (target_env_dir / TOOLS).write_text(
        json.dumps(tools_payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    world_dir = target_env_dir / WORLD
    world_dir.mkdir(parents=True, exist_ok=True)
    world_entrypoints: dict[str, Any] = {
        "world": base_ep.world,
        "tools": list(base_ep.tools),
    }
    if base_ep.events is not None:
        world_entrypoints["events"] = base_ep.events
    if base_ep.persona is not None:
        world_entrypoints["persona"] = base_ep.persona

    world_config = {
        "entrypoints": world_entrypoints,
        "limits": base_manifest.limits.model_dump(mode="json"),
        "package_digest": base_ctx.package_digest,
        "package_name": base_manifest.name,
        "package_version": base_manifest.version,
        "world_runtime": ENV_PACKAGE_WORLD_RUNTIME,
    }
    (world_dir / "world_config.json").write_text(
        json.dumps(world_config, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    pkg_dest = world_dir / "package"
    for rel_path, content in sorted(world_files.items()):
        dest = pkg_dest / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content)

    env_manifest_raw: dict[str, Any] = {
        "schema_version": ENVIRONMENT_RELEASE_SCHEMA,
        "name": _slug_name(base_manifest.package_name),
        "source": ENV_PACKAGE_SOURCE,
        "world_runtime": ENV_PACKAGE_WORLD_RUNTIME,
        "files": [
            record.model_dump()
            for record in list_files(target_env_dir, ENVIRONMENT_MANIFEST)
        ],
        "provenance": {
            "generator": "fi.alk.envkit.certify",
            "generator_version": "1",
            "derived_from": (
                base_manifest.base.digest if base_manifest.base is not None else None
            ),
        },
        "metadata": {
            "source": ENV_PACKAGE_SOURCE,
            "runtime_kind": RuntimeKind.ENV_PACKAGE_WORLD.value,
            "package_name": base_manifest.name,
            "package_version": base_manifest.version,
            "package_digest": base_ctx.package_digest,
            "domain": base_manifest.domain.value,
            "modalities": [item.value for item in base_manifest.modalities],
            "hosting": base_license_decision.hosting.value,
            "answer_exposure": base_manifest.answer_exposure.value,
        },
    }
    env_digest = _benchmark_release_digest(env_manifest_raw)
    env_manifest_raw["digest"] = env_digest
    (target_env_dir / ENVIRONMENT_MANIFEST).write_text(
        json.dumps(env_manifest_raw, indent=2, sort_keys=True, ensure_ascii=False)
        + "\n",
        encoding="utf-8",
    )
    return env_digest, world_tools


def _rebind_python_wheel_suite_environment(
    suite_dir: Path,
    *,
    env_digest: str,
    derived_from: str | None = None,
) -> str:
    """Re-bind a sealed python_wheel suite directory to ``env_digest`` and recompute its digest."""
    proofs_path = suite_dir / PROOFS
    if proofs_path.is_file():
        proofs_doc = json.loads(proofs_path.read_text(encoding="utf-8"))
        proofs_doc["environment"] = env_digest
        proofs_path.write_text(
            json.dumps(proofs_doc, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    manifest_path = suite_dir / SUITE_MANIFEST
    suite_doc = json.loads(manifest_path.read_text(encoding="utf-8"))
    suite_doc["environment"] = {"digest": env_digest}
    if derived_from is not None:
        provenance = dict(suite_doc.get("provenance") or {})
        provenance["derived_from"] = derived_from
        suite_doc["provenance"] = provenance
    suite_doc.pop("digest", None)
    suite_doc["files"] = [
        record.model_dump() for record in list_files(suite_dir, SUITE_MANIFEST)
    ]
    new_digest = _benchmark_release_digest(suite_doc)
    suite_doc["digest"] = new_digest
    manifest_path.write_text(
        json.dumps(suite_doc, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return new_digest


def _check_python_wheel_fork_split_leak(
    materialized_dir: Path,
    manifest: EnvPackageManifest,
    base_held_out_keys: frozenset[str],
    *,
    hosted: bool,
    environ: Mapping[str, str] | None,
) -> None:
    if not base_held_out_keys:
        return
    try:
        with PackageHost.from_directory(
            materialized_dir,
            manifest=manifest,
            hosted=hosted,
            environ=environ,
        ) as host:
            with host.open_verifier() as verifier:
                splits = verifier.splits()
                for idx in range(splits.get(TRAIN, 0)):
                    task: Task = verifier.task(TRAIN, idx)
                    if task.id in base_held_out_keys:
                        raise ForkError(
                            f"Base held-out task {task.id!r} cannot move into fork train split.",
                            "remove base held-out task IDs from the fork's train split and try again.",
                            exit_code=EXIT_REJECTED,
                            code="fork_split_leak",
                        )
    except ForkError:
        raise
    except IsolationError as exc:
        raise ForkError(
            f"isolation_unavailable: {exc}",
            "set ALK_HANDLER_ISOLATION=process (or namespace on Linux) and try again.",
            exit_code=EXIT_UNMEASURED,
            code="isolation_unavailable",
        ) from exc
    except (PackageHostError, PackageError) as exc:
        raise ForkError(
            f"failed to inspect fork tasks: {exc}",
            "verify entrypoints.tasks in alk-env.toml and try again.",
            exit_code=EXIT_REJECTED,
            code="task_load_failed",
        ) from exc


def _seal_release_pair_fork_once(
    *,
    env_source_dir: Path,
    suite_source_dir: Path,
    manifest: EnvPackageManifest,
    package_digest: str,
    target_root: Path,
    postgres_dsn: str | None,
) -> tuple[_SealedReleaseDirs | None, str, str, int]:
    """Seal suite + public_suite against the already-sealed fork environment release."""
    env_dest = target_root / "environment"
    suite_dest = target_root / "suite"
    pub_dest = target_root / "public_suite"

    pkg_metadata: dict[str, Any] = {
        "source": ENV_PACKAGE_SOURCE,
        "package_name": manifest.name,
        "package_version": manifest.version,
        "package_digest": package_digest,
    }

    try:
        _copy_tree_no_symlinks(env_source_dir, env_dest)
        env_release = load_environment_release(env_dest)
        _copy_tree_no_symlinks(suite_source_dir, suite_dest)
        for generated_name in (SUITE_MANIFEST, PROOFS, PROVISION):
            (suite_dest / generated_name).unlink(missing_ok=True)

        profile_path = suite_dest / _POLICY_PROFILE_FILENAME
        policy_profile = (
            json.loads(profile_path.read_text(encoding="utf-8"))
            if profile_path.is_file()
            else {}
        )
        profile_path.unlink(missing_ok=True)

        suite_release = seal_suite_release(
            suite_dest,
            name=_slug_name(manifest.package_name, suffix="_base"),
            environment_root=env_dest,
            policy_profile=PolicyProfile.model_validate(policy_profile),
            derived_from=manifest.base.digest if manifest.base is not None else None,
            metadata=pkg_metadata,
            postgres_dsn=postgres_dsn,
        )
    except handler_host.HandlerHostError as exc:
        return None, "isolation_unavailable", str(exc), EXIT_UNMEASURED
    except ReleaseError as exc:
        return None, exc.code, exc.detail, EXIT_REJECTED
    except (OSError, ValueError, ValidationError) as exc:
        return None, "release_pair_invalid", str(exc), EXIT_BAD_INPUT

    env_archive = target_root / ENVIRONMENT_RELEASE_ARCHIVE
    env_archive_sha = _archive_directory(env_dest, env_archive)
    suite_archive = target_root / SUITE_RELEASE_ARCHIVE
    suite_archive_sha = _archive_directory(suite_dest, suite_archive)

    declared_splits = read_splits(suite_dest)
    has_train = declared_splits is not None and any(
        split_name == TRAIN for split_name in declared_splits[1].values()
    )
    pub_dir_out: Path | None = None
    pub_digest_out: str | None = None
    pub_archive_out: Path | None = None
    pub_archive_sha_out: str | None = None

    if has_train:
        try:
            pub_res = public_suite(
                env_dest,
                suite_dest,
                pub_dest,
                metadata=pkg_metadata,
                postgres_dsn=postgres_dsn,
                overwrite=True,
            )
        except handler_host.HandlerHostError as exc:
            return None, "isolation_unavailable", str(exc), EXIT_UNMEASURED
        except PublicSuiteLeakError as exc:
            return None, "withheld_leak", str(exc), EXIT_REJECTED
        except PublicSuiteError as exc:
            return None, "public_suite_invalid", str(exc), EXIT_REJECTED
        pub_dir_out = pub_res.destination
        pub_digest_out = pub_res.digest
        pub_archive_out = target_root / PUBLIC_SUITE_RELEASE_ARCHIVE
        pub_archive_sha_out = _archive_directory(pub_dir_out, pub_archive_out)

    return (
        _SealedReleaseDirs(
            environment_dir=env_dest,
            environment_digest=env_release.digest,
            environment_archive=env_archive,
            environment_archive_sha256=env_archive_sha,
            suite_dir=suite_dest,
            suite_digest=suite_release.digest,
            suite_archive=suite_archive,
            suite_archive_sha256=suite_archive_sha,
            public_suite_dir=pub_dir_out,
            public_suite_digest=pub_digest_out,
            public_suite_archive=pub_archive_out,
            public_suite_archive_sha256=pub_archive_sha_out,
        ),
        "",
        "",
        EXIT_CERTIFIED,
    )


def _seal_and_certify_release_pair_fork(
    *,
    materialized: MaterializedFork,
    output_dir: Path,
    materialized_dir: Path | None,
    scratch: Path,
    hosted: bool,
    max_sample: int,
    reference_runs: int,
    postgres_dsn: str | None,
    environ: Mapping[str, str] | None,
) -> SealForkResult:
    manifest = materialized.manifest
    license_decision = evaluate_licenses(
        manifest.license.package,
        [entry.spdx for entry in manifest.license.data],
    )
    if not license_decision.allow_certify:
        refused = ", ".join(license_decision.refused_licenses) or manifest.license.package
        raise ForkLicenseError(
            f"Certification refused for unverified or disallowed licence(s): {refused}",
            "set a supported SPDX licence in alk-env.toml and try again.",
            exit_code=EXIT_REJECTED,
            code="license_unverified",
        )
    if hosted and license_decision.hosting.value == "byo_only":
        raise ForkLicenseError(
            "Non-commercial (byo_only) licences cannot be certified in hosted mode.",
            "certify locally or use a hosted-compatible licence.",
            exit_code=EXIT_REJECTED,
            code="license_byo_only",
        )

    try:
        isolation_mode = resolve_isolation_mode(hosted=hosted, environ=environ)
    except IsolationError as exc:
        raise ForkError(
            f"isolation_unavailable: {exc}",
            "set ALK_HANDLER_ISOLATION=process (or namespace on Linux) and try again.",
            exit_code=EXIT_UNMEASURED,
            code="isolation_unavailable",
        ) from exc

    env_source_dir = materialized.destination / "environment"
    suite_source_dir = materialized.destination / "suite"
    staged_selection = select(materialized.destination, manifest)
    staged = _StagedPackage(
        manifest=manifest,
        package_digest=materialized.package_digest,
        selection=staged_selection,
        work_dir=materialized.destination,
    )
    runtime_kind = RuntimeKind.SEALED_RELEASE.value

    with scoped_handler_isolation(isolation_mode):
        sealed_first, err_code, err_detail, err_exit = _seal_release_pair_fork_once(
            env_source_dir=env_source_dir,
            suite_source_dir=suite_source_dir,
            manifest=manifest,
            package_digest=materialized.package_digest,
            target_root=scratch / "rp_fork_seal_1",
            postgres_dsn=postgres_dsn,
        )
        if sealed_first is None:
            raise ForkError(
                f"{err_code}: {err_detail}",
                "fix the reported release_pair issue and try again.",
                exit_code=err_exit,
                code=err_code,
            )

        try:
            env_release = load_environment_release(sealed_first.environment_dir)
            suite_release: SuiteReleaseV1 = load_suite_release(sealed_first.suite_dir)
            env_tools = load_tools(sealed_first.environment_dir)
        except ReleaseError as exc:
            raise ForkError(
                f"{exc.code}: {exc.detail}",
                "verify the sealed environment and suite releases.",
                exit_code=EXIT_REJECTED,
                code=exc.code,
            ) from exc

        c1 = CheckResult(
            CheckId.C1,
            CheckStatus.PASSED,
            "",
            f"Environment release validated ({len(env_tools)} tool(s))",
        )

        # C7: Splits disjoint, matching declared counts, zero base held-out tasks in train.
        declared_splits = read_splits(sealed_first.suite_dir)
        scenario_keys = sorted(entry.key for entry in suite_release.scenarios)
        split_map: dict[str, str] = {}
        c7_code = ""
        c7_detail = ""
        if declared_splits is None:
            c7_code = "splits_missing"
            c7_detail = f"Suite is missing {SPLITS}"
        else:
            split_map = {
                key: declared_splits[1][key]
                for key in scenario_keys
                if key in declared_splits[1]
            }
            missing_splits = [key for key in scenario_keys if key not in split_map]
            if missing_splits:
                c7_code = "splits_incomplete"
                c7_detail = f"Tasks missing split assignment: {', '.join(missing_splits[:5])}"
            else:
                train_actual = sum(1 for val in split_map.values() if val == TRAIN)
                test_actual = sum(1 for val in split_map.values() if val != TRAIN)
                expected_test = manifest.splits.test + (manifest.splits.validation or 0)
                if train_actual != manifest.splits.train or test_actual != expected_test:
                    c7_code = "splits_count_mismatch"
                    c7_detail = (
                        f"Declared splits (train={manifest.splits.train}, test={expected_test}) "
                        f"do not match suite (train={train_actual}, test={test_actual})"
                    )
                elif any(
                    key in materialized.base_held_out_keys and split_name == TRAIN
                    for key, split_name in split_map.items()
                ):
                    c7_code = "fork_split_leak"
                    c7_detail = "Base held-out task cannot move into fork train split"

        c7 = (
            CheckResult(CheckId.C7, CheckStatus.FAILED, c7_code, c7_detail)
            if c7_code
            else CheckResult(
                CheckId.C7,
                CheckStatus.PASSED,
                "",
                f"{len(scenario_keys)} disjoint tasks matching declared splits",
            )
        )

        sampled_keys = sample_task_ids(
            scenario_keys, digest=materialized.package_digest, max_sample=max_sample
        )
        sample_summary = SampleSummary(
            checked=len(sampled_keys),
            total=len(scenario_keys),
            seed=materialized.package_digest,
        )
        roster = {key: split_map.get(key, TRAIN) for key in sampled_keys}

        # C2 & C3: gate_world with all model callers disabled.
        try:
            report: GateReport = gate_world(
                sealed_first.environment_dir,
                sealed_first.suite_dir,
                env_release.name,
                runs=reference_runs,
                roster=roster,
                customer_factory=None,
                judge=None,
                joint_judge=None,
                unavailable_retries=0,
                retry_backoff_seconds=0.0,
            )
        except handler_host.HandlerHostError as exc:
            raise ForkError(
                f"isolation_unavailable: {exc}",
                "set ALK_HANDLER_ISOLATION=process (or namespace on Linux) and try again.",
                exit_code=EXIT_UNMEASURED,
                code="isolation_unavailable",
            ) from exc
        except ReleaseError as exc:
            raise ForkError(
                f"{exc.code}: {exc.detail}",
                "fix the failing scenarios and try again.",
                exit_code=EXIT_REJECTED,
                code=exc.code,
            ) from exc

        ok_tasks = [item for item in report.tasks if item.verdict == "ok"]
        judge_only = [item for item in report.tasks if item.verdict == "not_settleable"]
        vacuous_tasks = [
            item
            for item in report.tasks
            if item.verdict in {"vacuous_untouched", "vacuous_nop", "vacuous_nop_weighted"}
        ]
        ref_bad_tasks = [
            item
            for item in report.tasks
            if item.verdict
            in {
                "reference_fails",
                "flaky",
                "check_broken",
                "no_reference",
                "trainer_unsolvable",
            }
        ]
        unavailable_tasks = [
            item for item in report.tasks if item.verdict == "unavailable"
        ]

        if vacuous_tasks:
            c3 = CheckResult(
                CheckId.C3,
                CheckStatus.FAILED,
                vacuous_tasks[0].verdict,
                f"Baseline passed unexpectedly on {len(vacuous_tasks)} task(s)",
            )
        elif unavailable_tasks and any(
            item.untouched is None or item.nop is None for item in unavailable_tasks
        ):
            c3 = CheckResult(
                CheckId.C3,
                CheckStatus.UNMEASURED,
                "baseline_unmeasured",
                f"Baseline could not be measured on {len(unavailable_tasks)} task(s)",
            )
        else:
            c3 = CheckResult(
                CheckId.C3,
                CheckStatus.PASSED,
                "",
                f"Untouched and nop baselines failed on {len(report.tasks)} checked task(s)",
            )

        if ref_bad_tasks:
            c2 = CheckResult(
                CheckId.C2,
                CheckStatus.FAILED,
                ref_bad_tasks[0].verdict,
                f"{ref_bad_tasks[0].verdict} on {len(ref_bad_tasks)} task(s)",
                not_checked=len(judge_only),
            )
        elif unavailable_tasks:
            c2 = CheckResult(
                CheckId.C2,
                CheckStatus.UNMEASURED,
                "unavailable",
                f"{len(unavailable_tasks)} task(s) could not be measured",
                not_checked=len(judge_only),
            )
        elif not ok_tasks:
            c2 = CheckResult(
                CheckId.C2,
                CheckStatus.UNMEASURED,
                "no_settled_tasks",
                f"0 settled tasks ({len(judge_only)} judge-only task(s) not checked)",
                not_checked=len(judge_only),
            )
        else:
            c2 = CheckResult(
                CheckId.C2,
                CheckStatus.PASSED,
                "",
                f"{len(ok_tasks)} settled task(s), {reference_runs} run(s) each",
                not_checked=len(judge_only),
            )

        # C5 & C4: leaks and withheld checks.
        catalogue = load_catalogue(sealed_first.suite_dir)
        world_root = sealed_first.environment_dir / WORLD
        held_out_keys = sorted(
            set(materialized.base_held_out_keys)
            | {key for key, split_name in split_map.items() if split_name != TRAIN}
        )
        held_out_entries = [
            entry for entry in suite_release.scenarios if split_map.get(entry.key) != TRAIN
        ]
        world = restore_world(world_root)
        try:
            world_state = world.state()
        finally:
            world.close()
        world_index = TextIndex.from_world_state(world_state)
        contract = AgentContract(agent=suite_release.name, modality="chat")
        actors_path = sealed_first.suite_dir / _ACTORS_FILENAME
        actors = []
        if actors_path.is_file():
            raw_actors = json.loads(actors_path.read_text(encoding="utf-8"))
            if isinstance(raw_actors, Mapping) and isinstance(
                raw_actors.get("actors"), list
            ):
                actors = raw_actors["actors"]

        scenario_leak_hits: list[str] = []
        entry_by_key = {entry.key: entry for entry in suite_release.scenarios}
        for key in sampled_keys:
            entry = entry_by_key[key]
            scenario = read_folder(sealed_first.suite_dir, Path(entry.path).name)
            if scenario is None:
                continue
            found = scan_scenario_leaks(
                scenario,
                catalogue,
                contract,
                world_state,
                actors,
                world_root=world_root,
                world_index=world_index,
            )
            for leak in found:
                scenario_leak_hits.append(f"{key}:{leak.field}->{leak.grader_field}")

        extracted_answers = _extract_suite_held_out_answers(
            sealed_first.environment_dir,
            sealed_first.suite_dir,
            held_out_entries,
        )
        held_out_answers = [
            answer for answer in extracted_answers if len(answer) >= MIN_LEAK_ANSWER_LENGTH
        ]
        short_answers = sum(
            1 for answer in extracted_answers if len(answer) < MIN_LEAK_ANSWER_LENGTH
        )
        tool_texts = {
            f"tool:{tool.name}": f"{tool.description}\n{json.dumps(tool.parameters, sort_keys=True)}"
            for tool in env_tools
        }
        tool_scan = scan_texts_for_leaks(
            tool_texts,
            held_out_keys=held_out_keys,
            held_out_answers=held_out_answers,
            min_answer_length=MIN_LEAK_ANSWER_LENGTH,
        )
        if scenario_leak_hits or tool_scan.hits:
            details = scenario_leak_hits[:3] + [
                f"{hit.location} ({hit.kind.value})" for hit in tool_scan.hits[:3]
            ]
            c5 = CheckResult(
                CheckId.C5,
                CheckStatus.FAILED,
                "withheld_leak",
                f"Leak detected: {'; '.join(details)}",
                not_checked=short_answers,
            )
        else:
            c5 = CheckResult(
                CheckId.C5,
                CheckStatus.PASSED,
                "",
                "No leaks detected in prompts, tool schemas, or world observations",
                not_checked=short_answers,
            )

        c4 = _check_withheld_absent(
            staged,
            environment_dir=sealed_first.environment_dir,
            public_suite_dir=sealed_first.public_suite_dir,
            held_out_keys=held_out_keys,
            held_out_answers=held_out_answers,
        )

        # C8: Allowlisted preview.
        preview: EnvPreview | None = None
        try:
            preview = build_release_pair_preview(
                sealed_first.environment_dir,
                sealed_first.suite_dir,
                answer_exposure=manifest.answer_exposure,
                modalities=manifest.modalities,
                min_answer_length=MIN_LEAK_ANSWER_LENGTH,
            )
            c8 = CheckResult(
                CheckId.C8,
                CheckStatus.PASSED,
                "",
                f"Allowlisted preview validated ({len(preview['tasks'])} train task card(s))",
            )
        except PreviewLeakError as exc:
            c8 = CheckResult(CheckId.C8, CheckStatus.FAILED, "withheld_leak", str(exc))
            if c5.status is CheckStatus.PASSED:
                c5 = CheckResult(
                    CheckId.C5,
                    CheckStatus.FAILED,
                    "withheld_leak",
                    str(exc),
                    not_checked=short_answers,
                )
        except PreviewValidationError as exc:
            c8 = CheckResult(CheckId.C8, CheckStatus.FAILED, "preview_invalid", str(exc))

        # C6: Second independent seal pass verifies identical digests & archive hashes.
        sealed_second, err_code_2, err_detail_2, err_exit_2 = _seal_release_pair_fork_once(
            env_source_dir=env_source_dir,
            suite_source_dir=suite_source_dir,
            manifest=manifest,
            package_digest=materialized.package_digest,
            target_root=scratch / "rp_fork_seal_2",
            postgres_dsn=postgres_dsn,
        )
        if sealed_second is None:
            c6 = CheckResult(
                CheckId.C6,
                CheckStatus.UNMEASURED if err_exit_2 == EXIT_UNMEASURED else CheckStatus.FAILED,
                err_code_2 or "reseal_failed",
                err_detail_2 or "Second seal pass failed",
            )
        elif (
            sealed_first.environment_digest == sealed_second.environment_digest
            and sealed_first.environment_archive_sha256
            == sealed_second.environment_archive_sha256
            and sealed_first.suite_digest == sealed_second.suite_digest
            and sealed_first.suite_archive_sha256 == sealed_second.suite_archive_sha256
            and sealed_first.public_suite_digest == sealed_second.public_suite_digest
            and sealed_first.public_suite_archive_sha256
            == sealed_second.public_suite_archive_sha256
        ):
            c6 = CheckResult(
                CheckId.C6,
                CheckStatus.PASSED,
                "",
                "Sealing twice produced identical environment, suite, and public suite digests",
            )
        else:
            c6 = CheckResult(
                CheckId.C6,
                CheckStatus.FAILED,
                "digest_changed",
                "Sealing twice produced different release digests",
            )

    ordered_checks = (c1, c2, c3, c4, c5, c6, c7, c8)
    status, exit_code, err_code, err_detail = _summarize_checks(ordered_checks)
    releases = (
        ReleaseDigests(
            environment=sealed_first.environment_digest,
            suite=sealed_first.suite_digest,
            public_suite=sealed_first.public_suite_digest,
        )
        if status is CertificationStatus.CERTIFIED
        else ReleaseDigests()
    )
    certificate = _build_certificate(
        status=status,
        checks=ordered_checks,
        sample=sample_summary,
        releases=releases,
        manifest=manifest,
        package_digest=materialized.package_digest,
        runtime_kind=runtime_kind,
        hosting=license_decision.hosting.value,
        answer_exposure=manifest.answer_exposure.value,
        short_answers=short_answers,
        judge_only_tasks=len(judge_only),
        error_code=err_code,
        error_detail=err_detail,
        environ=environ,
    )

    if status is not CertificationStatus.CERTIFIED:
        _write_certificate_only(output_dir, certificate)
        raise ForkError(
            f"{err_code}: {err_detail}" if err_code else err_detail,
            "fix the failing certification check and re-run sealing.",
            exit_code=exit_code,
            code=err_code,
            payload=certificate,
        )

    cert_path, prev_path, env_arch, suite_arch, pub_arch = _commit_certified_outputs(
        output_dir,
        certificate=certificate,
        preview=preview,
        sealed=sealed_first,
    )

    final_mat_dir: Path | None = None
    if materialized_dir is not None:
        mat_stage = scratch / "rp_self_contained_pkg"
        _copy_tree_no_symlinks(materialized.destination, mat_stage)
        # Include sealed suite.json (without stripped proofs.json/provision.json) so certify_package works standalone.
        shutil.copyfile(
            sealed_first.suite_dir / SUITE_MANIFEST,
            mat_stage / "suite" / SUITE_MANIFEST,
        )
        for strip_name in (PROOFS, PROVISION):
            (mat_stage / "suite" / strip_name).unlink(missing_ok=True)
        (mat_stage / LOCK_FILENAME).unlink(missing_ok=True)
        mat_selection = select(mat_stage, manifest)
        mat_lock = build_lock(mat_selection, manifest)
        (mat_stage / LOCK_FILENAME).write_bytes(serialize_lock(mat_lock))
        _commit_directory_atomically(mat_stage, materialized_dir, overwrite=True)
        final_mat_dir = materialized_dir.resolve()

    return SealForkResult(
        status=status,
        exit_code=EXIT_CERTIFIED,
        lineage_mode=materialized.lineage_mode,
        base_ref=materialized.base_ref,
        base_digest=materialized.base_digest,
        environment_digest=sealed_first.environment_digest,
        suite_digest=sealed_first.suite_digest,
        public_suite_digest=sealed_first.public_suite_digest,
        package_digest=materialized.package_digest,
        output_dir=output_dir.resolve(),
        certificate=certificate,
        checks=ordered_checks,
        sample=sample_summary,
        materialized_dir=final_mat_dir,
        environment_archive_path=env_arch,
        suite_archive_path=suite_arch,
        public_suite_archive_path=pub_arch,
        preview_path=prev_path,
        certificate_path=cert_path,
    )


def seal_fork(
    fork_dir: str | Path,
    *,
    base: str | Path,
    output_dir: str | Path,
    materialized_dir: str | Path | None = None,
    base_held_out_ids: Sequence[str] = (),
    hosted: bool = False,
    max_sample: int = MAX_SAMPLE_TASKS,
    reference_runs: int = DEFAULT_REFERENCE_RUNS,
    postgres_dsn: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> SealForkResult:
    """Materialize `[base]` overrides, enforce fork invariants, certify C1-C8, and seal self-contained outputs."""
    effective_hosted = bool(hosted) or is_hosted_or_sandbox_process(environ)
    resolved_fork = Path(fork_dir).expanduser().resolve()
    resolved_base = Path(base).expanduser().resolve()
    resolved_out = Path(output_dir).expanduser().resolve()
    resolved_mat = (
        Path(materialized_dir).expanduser().resolve()
        if materialized_dir is not None
        else None
    )

    out_err_code, out_err_detail = _validate_output_dir(
        resolved_out,
        package_path=resolved_fork,
        base_path=resolved_base,
    )
    if out_err_code:
        raise ForkError(
            out_err_detail,
            "choose an empty or dedicated output directory outside the fork and base paths.",
            exit_code=EXIT_BAD_INPUT,
            code=out_err_code,
        )

    if resolved_mat is not None:
        if (
            _paths_overlap(resolved_mat, resolved_fork)
            or _paths_overlap(resolved_mat, resolved_base)
            or _paths_overlap(resolved_mat, resolved_out)
        ):
            raise ForkError(
                "materialized_dir must not overlap fork_dir, base, or output_dir.",
                "choose a separate directory for materialized_dir.",
                exit_code=EXIT_BAD_INPUT,
                code="output_dir_overlap",
            )
        _validate_destination_ready(resolved_mat, overwrite=False)

    with tempfile.TemporaryDirectory(prefix="alk-env-seal-fork-") as tmp_str:
        scratch = Path(tmp_str)
        mat_stage_dir = scratch / "materialized"
        materialized = apply_fork_overrides(
            resolved_fork,
            resolved_base,
            mat_stage_dir,
            base_held_out_ids=base_held_out_ids,
            overwrite=True,
            hosted=effective_hosted,
            environ=environ,
        )

        if materialized.manifest.kind is PackageKind.RELEASE_PAIR:
            return _seal_and_certify_release_pair_fork(
                materialized=materialized,
                output_dir=resolved_out,
                materialized_dir=resolved_mat,
                scratch=scratch,
                hosted=effective_hosted,
                max_sample=max_sample,
                reference_runs=reference_runs,
                postgres_dsn=postgres_dsn,
                environ=environ,
            )

        # python_wheel fork: require fork's own tasks/verifier/reference (base withheld files are never copied).
        assert materialized.manifest.entrypoints is not None
        for required_field in ("tasks", "verifier", "reference"):
            if getattr(materialized.manifest.entrypoints, required_field) is None:
                raise ForkError(
                    f"fork is missing entrypoints.{required_field}; a fork never inherits its base's withheld {required_field}.",
                    f"declare entrypoints.{required_field} in alk-env.toml and try again.",
                    exit_code=EXIT_BAD_INPUT,
                    code=f"fork_{required_field}_required",
                )

        # Enforce fork_split_leak before certifying so base test tasks can never enter train.
        _check_python_wheel_fork_split_leak(
            mat_stage_dir,
            materialized.manifest,
            materialized.base_held_out_keys,
            hosted=effective_hosted,
            environ=environ,
        )

        cert_scratch_out = scratch / "cert_out"
        cert_result: CertificationResult = certify_package(
            mat_stage_dir,
            output_dir=cert_scratch_out,
            base=None,
            hosted=effective_hosted,
            max_sample=max_sample,
            reference_runs=reference_runs,
            environ=environ,
        )
        if cert_result.exit_code != EXIT_CERTIFIED:
            _write_certificate_only(resolved_out, cert_result.certificate)
            failed_check = next(
                (
                    item
                    for item in cert_result.checks
                    if item.status in (CheckStatus.FAILED, CheckStatus.UNMEASURED)
                ),
                None,
            )
            err_code = cert_result.error_code or (
                failed_check.code if failed_check is not None else "certification_failed"
            )
            err_detail = cert_result.error_detail or (
                failed_check.detail
                if failed_check is not None
                else "fork certification failed"
            )
            raise ForkError(
                f"{err_code}: {err_detail}",
                "fix the failing certification check and re-run sealing.",
                exit_code=cert_result.exit_code,
                code=err_code,
                payload=cert_result.certificate,
            )

        final_env_digest = cert_result.releases.environment or ""
        final_suite_digest = cert_result.releases.suite or ""
        final_pub_digest = cert_result.releases.public_suite
        certificate = dict(cert_result.certificate)

        if materialized.lineage_mode is ForkLineageMode.PRESERVED:
            base_ctx = _load_base_context(
                resolved_base,
                materialized.manifest,
                scratch / "preserve_base",
                hosted=effective_hosted,
                environ=environ,
            )
            preserved_env_dir = scratch / "preserved_env"
            preserved_env_digest, _ = _build_base_python_wheel_env_release(
                base_ctx,
                preserved_env_dir,
                hosted=effective_hosted,
                environ=environ,
            )
            shutil.rmtree(cert_scratch_out / "environment")
            _copy_tree_no_symlinks(preserved_env_dir, cert_scratch_out / "environment")
            _archive_directory(
                cert_scratch_out / "environment",
                cert_scratch_out / ENVIRONMENT_RELEASE_ARCHIVE,
            )

            final_env_digest = preserved_env_digest
            final_suite_digest = _rebind_python_wheel_suite_environment(
                cert_scratch_out / "suite",
                env_digest=preserved_env_digest,
                derived_from=materialized.base_digest,
            )
            _archive_directory(
                cert_scratch_out / "suite",
                cert_scratch_out / SUITE_RELEASE_ARCHIVE,
            )

            pub_dir = cert_scratch_out / "public_suite"
            if pub_dir.is_dir():
                final_pub_digest = _rebind_python_wheel_suite_environment(
                    pub_dir,
                    env_digest=preserved_env_digest,
                    derived_from=final_suite_digest,
                )
                _archive_directory(
                    pub_dir,
                    cert_scratch_out / PUBLIC_SUITE_RELEASE_ARCHIVE,
                )

            releases_doc = dict(certificate.get("releases") or {})
            releases_doc["environment"] = final_env_digest
            releases_doc["suite"] = final_suite_digest
            if final_pub_digest is not None:
                releases_doc["public_suite"] = final_pub_digest
            certificate["releases"] = releases_doc
            (cert_scratch_out / CERTIFICATE_FILENAME).write_text(
                json.dumps(certificate, indent=2, sort_keys=True, ensure_ascii=False)
                + "\n",
                encoding="utf-8",
            )

        # Commit certified outputs atomically into resolved_out.
        sealed_dirs = _SealedReleaseDirs(
            environment_dir=cert_scratch_out / "environment",
            environment_digest=final_env_digest,
            environment_archive=cert_scratch_out / ENVIRONMENT_RELEASE_ARCHIVE,
            environment_archive_sha256="sha256:"
            + hashlib.sha256(
                (cert_scratch_out / ENVIRONMENT_RELEASE_ARCHIVE).read_bytes()
            ).hexdigest(),
            suite_dir=cert_scratch_out / "suite",
            suite_digest=final_suite_digest,
            suite_archive=cert_scratch_out / SUITE_RELEASE_ARCHIVE,
            suite_archive_sha256="sha256:"
            + hashlib.sha256(
                (cert_scratch_out / SUITE_RELEASE_ARCHIVE).read_bytes()
            ).hexdigest(),
            public_suite_dir=(
                cert_scratch_out / "public_suite"
                if (cert_scratch_out / "public_suite").is_dir()
                else None
            ),
            public_suite_digest=final_pub_digest,
            public_suite_archive=(
                cert_scratch_out / PUBLIC_SUITE_RELEASE_ARCHIVE
                if (cert_scratch_out / PUBLIC_SUITE_RELEASE_ARCHIVE).is_file()
                else None
            ),
            public_suite_archive_sha256=(
                "sha256:"
                + hashlib.sha256(
                    (cert_scratch_out / PUBLIC_SUITE_RELEASE_ARCHIVE).read_bytes()
                ).hexdigest()
                if (cert_scratch_out / PUBLIC_SUITE_RELEASE_ARCHIVE).is_file()
                else None
            ),
        )
        preview_obj = (
            json.loads((cert_scratch_out / PREVIEW_FILENAME).read_text(encoding="utf-8"))
            if (cert_scratch_out / PREVIEW_FILENAME).is_file()
            else None
        )
        cert_path, prev_path, env_arch, suite_arch, pub_arch = _commit_certified_outputs(
            resolved_out,
            certificate=certificate,
            preview=preview_obj,
            sealed=sealed_dirs,
        )

        final_mat_dir: Path | None = None
        if resolved_mat is not None:
            _commit_directory_atomically(mat_stage_dir, resolved_mat, overwrite=True)
            final_mat_dir = resolved_mat

        return SealForkResult(
            status=CertificationStatus.CERTIFIED,
            exit_code=EXIT_CERTIFIED,
            lineage_mode=materialized.lineage_mode,
            base_ref=materialized.base_ref,
            base_digest=materialized.base_digest,
            environment_digest=final_env_digest,
            suite_digest=final_suite_digest,
            public_suite_digest=final_pub_digest,
            package_digest=materialized.package_digest,
            output_dir=resolved_out,
            certificate=certificate,
            checks=cert_result.checks,
            sample=cert_result.sample,
            materialized_dir=final_mat_dir,
            environment_archive_path=env_arch,
            suite_archive_path=suite_arch,
            public_suite_archive_path=pub_arch,
            preview_path=prev_path,
            certificate_path=cert_path,
        )


def test_fork(
    fork_dir: str | Path,
    *,
    base: str | Path,
    task_id: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> CertificationResult:
    """Materialize `[base]` overrides in memory/scratch and run fast checks C1-C5 without writing outputs."""
    with tempfile.TemporaryDirectory(prefix="alk-env-test-fork-") as tmp_str:
        scratch = Path(tmp_str)
        mat_dir = scratch / "materialized"
        materialized = apply_fork_overrides(
            fork_dir,
            base,
            mat_dir,
            overwrite=True,
            hosted=False,
            environ=environ,
        )
        if materialized.manifest.kind is PackageKind.PYTHON_WHEEL:
            _check_python_wheel_fork_split_leak(
                mat_dir,
                materialized.manifest,
                materialized.base_held_out_keys,
                hosted=False,
                environ=environ,
            )
            return test_package(mat_dir, task_id=task_id, base=None, environ=environ)

        if materialized.manifest.kind is PackageKind.RELEASE_PAIR:
            try:
                isolation_mode = resolve_isolation_mode(hosted=False, environ=environ)
            except IsolationError as exc:
                raise ForkError(
                    f"isolation_unavailable: {exc}",
                    "set ALK_HANDLER_ISOLATION=process (or namespace on Linux) and try again.",
                    exit_code=EXIT_UNMEASURED,
                    code="isolation_unavailable",
                ) from exc
            with scoped_handler_isolation(isolation_mode):
                suite_dir = mat_dir / "suite"
                profile_path = suite_dir / _POLICY_PROFILE_FILENAME
                policy_profile = (
                    json.loads(profile_path.read_text(encoding="utf-8"))
                    if profile_path.is_file()
                    else {}
                )
                profile_path.unlink(missing_ok=True)
                try:
                    seal_suite_release(
                        suite_dir,
                        name=_slug_name(materialized.manifest.package_name, suffix="_base"),
                        environment_root=mat_dir / "environment",
                        policy_profile=PolicyProfile.model_validate(policy_profile),
                        derived_from=materialized.base_digest,
                    )
                except ReleaseError as exc:
                    raise ForkError(
                        f"{exc.code}: {exc.detail}",
                        "fix the failing scenarios and re-run 'alk env test'.",
                        exit_code=EXIT_REJECTED,
                        code=exc.code,
                    ) from exc
                for strip_name in (PROOFS, PROVISION):
                    (suite_dir / strip_name).unlink(missing_ok=True)
                (mat_dir / LOCK_FILENAME).unlink(missing_ok=True)
                mat_selection = select(mat_dir, materialized.manifest)
                (mat_dir / LOCK_FILENAME).write_bytes(
                    serialize_lock(build_lock(mat_selection, materialized.manifest))
                )
            return test_package(mat_dir, task_id=task_id, base=None, environ=environ)

        return test_package(fork_dir, task_id=task_id, base=base, environ=environ)


# ---------------------------------------------------------------------------
# 3. CLI subcommand registration & dispatch hooks
# ---------------------------------------------------------------------------


def _cmd_fork(parsed: argparse.Namespace) -> int:
    overrides = parsed.override if parsed.override else list(DEFAULT_FORK_OVERRIDES)
    notice_input = _resolve_notice_cli_input(parsed.notice)
    result = fork_package(
        parsed.ref,
        parsed.dir,
        overrides=overrides,
        name=parsed.name,
        version=parsed.version,
        package_license=parsed.package_license,
        notice_text=notice_input or None,
        local_only=bool(getattr(parsed, "local_only", False)),
        registry_dir=parsed.registry,
        viewer_owner=parsed.viewer_owner,
        org=parsed.org,
        team=parsed.team,
        base_url=parsed.base_url,
        overwrite=bool(parsed.overwrite),
    )
    print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    overrides_label = ",".join(item.value for item in result.overrides)
    print(
        f"alk env fork: created {result.ref} from {result.base_ref} in {result.destination} "
        f"(override={overrides_label}, test=0). Next: edit your overridden component(s) and "
        f"run 'alk env test {parsed.dir}'.",
        file=sys.stderr,
    )
    return EXIT_CERTIFIED


def register_cli_subcommands(
    subparsers: Any,
    add_local_only: Callable[..., None],
) -> None:
    """Register the ``fork`` subcommand on ``alk env``."""
    p_fork = subparsers.add_parser(
        ForkCommand.FORK.value,
        help="Pull a base environment and scaffold a clean fork with [base] overrides.",
    )
    add_local_only(p_fork, is_subparser=True)
    p_fork.add_argument(
        "ref",
        metavar="@handle/name[@version]",
        help="Base environment reference to fork ('@handle/name' or '@handle/name@version'; leading '@' optional).",
    )
    p_fork.add_argument(
        "dir",
        metavar="DIR",
        help="Target directory for the new fork workspace.",
    )
    p_fork.add_argument(
        "--override",
        action="append",
        choices=[item.value for item in ForkOverride],
        default=None,
        help="Component(s) to override (repeatable; default: tasks).",
    )
    p_fork.add_argument(
        "--name",
        default=None,
        metavar="@handle/name",
        help="Fork package name in '@handle/name' format (default: '@<base_handle>/<base_name>-fork').",
    )
    p_fork.add_argument(
        "--version",
        default=DEFAULT_FORK_VERSION,
        help=f"Strict semver version for the fork (default: {DEFAULT_FORK_VERSION}).",
    )
    p_fork.add_argument(
        "--license",
        dest="package_license",
        default=None,
        help="SPDX package licence for the fork (default: inherit from base; share-alike bases must keep their licence).",
    )
    p_fork.add_argument(
        "--notice",
        default=None,
        help="Optional fork attribution notice text or path to a notice file (merged with base NOTICE).",
    )
    p_fork.add_argument(
        "--registry",
        default=None,
        help="Pull the base environment from a local folder registry directory instead of the remote Hub.",
    )
    p_fork.add_argument(
        "--viewer-owner",
        default=None,
        help="Caller owner slug for folder-registry visibility checks.",
    )
    p_fork.add_argument(
        "--org",
        default=None,
        help="Caller organization slug for folder-registry visibility checks.",
    )
    p_fork.add_argument(
        "--team",
        default=None,
        help="Caller team slug for folder-registry visibility checks.",
    )
    p_fork.add_argument(
        "--base-url",
        default=None,
        help="Optional Hub API base URL override (defaults to HARNESS_PLATFORM_URL / FI_BASE_URL).",
    )
    p_fork.add_argument(
        "--overwrite",
        action="store_true",
        help="Allow replacing an existing non-empty destination directory.",
    )


def dispatch_cli_subcommand(
    subcommand_name: str,
    parsed: argparse.Namespace,
) -> int | None:
    """Dispatch the ``fork`` subcommand; return ``None`` for other subcommands."""
    if subcommand_name == ForkCommand.FORK.value:
        return _cmd_fork(parsed)
    return None
