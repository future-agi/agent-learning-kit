"""Fork creation (`alk env fork`), `[base]` override materialization, and fork sealing."""

from __future__ import annotations

import argparse
import json
import os
import secrets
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

from fi.alk.environments import designed
from fi.alk.harness.backends.files import secret_text
from fi.alk.harness.public_material import inspect_public_file
from fi.alk.harness.releases import (
    ENVIRONMENT_MANIFEST,
    ENVIRONMENT_RELEASE_SCHEMA,
    POLICY,
    POLICY_TABLE,
    PROOFS,
    PROVISION,
    SCENARIOS,
    SPLITS,
    SUB_GOALS,
    SUITE_MANIFEST,
    SUITE_RELEASE_SCHEMA,
    TOOLS,
    WORLD,
    EnvironmentReleaseV1,
    Policy,
    ReleaseError,
    _check_extension,
    load_environment_release,
    load_policy,
    load_tools,
    seal_environment_release,
    world_tool_specs,
)
from fi.alk.harness.simulator import SIMULATOR
from fi.alk.harness.suite_splits import dump_splits, read_splits
from fi.alk.harness.world.snapshot import MANIFEST as WORLD_SNAPSHOT_MANIFEST
from fi.alk.harness.world.snapshot import WORLD_MODULE as WORLD_SNAPSHOT_MODULE
from fi.alk.harness.world.snapshot import _MODULE as WORLD_SNAPSHOT_MODULE_TEMPLATE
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
    PUBLIC_SUITE_RELEASE_ARCHIVE,
    SUITE_RELEASE_ARCHIVE,
    CertificationResult,
    CertificationStatus,
    CheckResult,
    CheckStatus,
    SampleSummary,
    _collect_base_held_out_keys,
    _license_release_metadata,
    _load_staged_base_package,
    _paths_overlap,
    _run_certification,
    _seal_python_wheel_environment,
    _slug_name,
    _validate_output_dir,
    test_package,
)
from .files import (
    SKIPPED_DIR_NAMES,
    SKIPPED_FILE_NAMES,
    SKIPPED_FILE_SUFFIXES,
    STRIPPED_FILE_NAMES,
    FileSelectionError,
    _compile_glob,
    _declared_withheld_entrypoints,
    _is_always_withheld_path,
    _is_appledouble,
    _is_harbor_tests_path,
    _matches_entrypoint_module,
    select,
)
from .host import (
    ChildTimeoutError,
    IsolationError,
    PackageHost,
    PackageHostError,
    PackagePayload,
    is_hosted_or_sandbox_process,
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
    PackageLock,
    build_lock,
    serialize_lock,
)
from .refs import RefError, parse_ref, parse_semver, validate_name
from .views import (
    PublicSuiteError,
    PublicSuiteLeakError,
    _commit_staged_directory,
    _copy_dir_no_symlinks,
    _load_suite_policy_profile,
    _narrow_policy_profile,
    extract_train_only_suite,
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
_PYTHON_WHEEL_PRESERVING_OVERRIDES: Final[frozenset[ForkOverride]] = frozenset(
    {
        ForkOverride.TASKS,
        ForkOverride.VERIFIER,
    }
)
_EXTRA_STRIPPED_BASE_FILES: Final[frozenset[str]] = frozenset(
    {
        ENVIRONMENT_RELEASE_ARCHIVE,
        SUITE_RELEASE_ARCHIVE,
        PUBLIC_SUITE_RELEASE_ARCHIVE,
    }
)
_LICENSE_ERROR_CODES: Final[frozenset[str]] = frozenset(
    {
        "license_fork_violation",
        "license_unverified",
        "license_byo_only",
        "base_license_missing",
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


def _ensure_destination_ready(destination: Path, *, overwrite: bool) -> Path:
    try:
        return hub._validate_destination_ready(destination, overwrite=overwrite)
    except hub.HubError as exc:
        code = "destination_exists" if exc.code == "destination_not_empty" else "destination_unsafe"
        raise ForkError(
            exc.what,
            exc.next_step,
            exit_code=EXIT_BAD_INPUT,
            code=code,
        ) from exc


def _copy_tree(source: Path, destination: Path) -> None:
    try:
        _copy_dir_no_symlinks(source, destination, skip_junk=True)
    except PublicSuiteError as exc:
        raise ForkError(
            str(exc),
            "remove symlinks and non-regular files from the directory and try again.",
            exit_code=EXIT_BAD_INPUT,
            code="package_unsafe_path",
        ) from exc


def _commit_directory(
    staged_dir: Path,
    destination: Path,
    *,
    overwrite: bool,
) -> tuple[str, ...]:
    resolved_dest = _ensure_destination_ready(destination, overwrite=overwrite)
    written_files = tuple(
        sorted(
            path.relative_to(staged_dir).as_posix()
            for path in staged_dir.rglob("*")
            if path.is_file() and not path.is_symlink()
        )
    )
    try:
        _commit_staged_directory(staged_dir, resolved_dest, overwrite=True)
    except (PublicSuiteError, OSError) as exc:
        raise ForkError(
            f"failed to write fork output to {resolved_dest}: {exc}",
            "check directory permissions and try again.",
            exit_code=EXIT_BAD_INPUT,
            code="destination_unsafe",
        ) from exc
    return written_files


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
                or filename in _EXTRA_STRIPPED_BASE_FILES
                or rel_posix == MANIFEST_FILENAME
            ):
                continue
            if (
                _is_always_withheld_path(rel_posix)
                or _is_harbor_tests_path(rel_posix, manifest)
                or any(regex.fullmatch(rel_posix) is not None for regex in compiled_withheld)
                or any(
                    _matches_entrypoint_module(rel_posix, module_path)
                    for _field, _ep, module_path in withheld_entrypoints
                )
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
    if manifest_file.is_symlink() or not manifest_file.is_file():
        return None, [], "", {}
    raw = json.loads(manifest_file.read_text(encoding="utf-8"))
    metadata = raw.get("metadata") if isinstance(raw, Mapping) else {}
    if not isinstance(metadata, Mapping):
        metadata = {}
    pkg_lic = (
        metadata.get("license_spdx")
        or metadata.get("license_package")
        or metadata.get("license")
    )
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


def _extract_train_suite_for_fork(
    source_suite_dir: Path,
    destination_suite_dir: Path,
    *,
    environment_root: Path | None = None,
    held_out_keys: Sequence[str] = (),
) -> list[str]:
    try:
        extracted = extract_train_only_suite(
            source_suite_dir,
            destination_suite_dir,
            environment_root=environment_root,
            held_out_keys=held_out_keys,
            require_train=False,
            write_policy_profile=True,
            scan_leaks=True,
        )
    except PublicSuiteLeakError as exc:
        raise ForkError(
            str(exc),
            "remove held-out task references from the base suite before forking.",
            exit_code=EXIT_REJECTED,
            code="withheld_leak",
        ) from exc
    except (PublicSuiteError, ReleaseError, ValidationError, json.JSONDecodeError, OSError) as exc:
        raise ForkError(
            f"failed to extract train-only suite from {source_suite_dir}: {exc}",
            "ensure the base suite declares valid splits.json with no symlinks.",
            exit_code=EXIT_BAD_INPUT,
            code="base_suite_invalid",
        ) from exc
    return list(extracted.train_keys)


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

    resolved_destination = _ensure_destination_ready(Path(destination), overwrite=overwrite)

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
            ledger_path=scratch / "pull_ledger.json",
        )

        base_manifest = pull_result.manifest
        base_env_digest = pull_result.environment_digest
        wheel_source_root = pulled_dir
        env_manifest_path = pulled_dir / "environment" / ENVIRONMENT_MANIFEST
        is_wheel_release = False

        if env_manifest_path.is_file() and not env_manifest_path.is_symlink():
            raw_env = json.loads(env_manifest_path.read_text(encoding="utf-8"))
            is_wheel_release = (
                isinstance(raw_env, Mapping)
                and raw_env.get("world_runtime") == ENV_PACKAGE_WORLD_RUNTIME
            )
            if is_wheel_release:
                pkg_inside = pulled_dir / "environment" / WORLD / "package"
                wheel_source_root = pkg_inside
                inside_manifest_file = pkg_inside / MANIFEST_FILENAME
                if inside_manifest_file.is_symlink():
                    raise ForkError(
                        f"symlink {MANIFEST_FILENAME} inside pulled environment is not allowed.",
                        "verify the published base environment.",
                        exit_code=EXIT_BAD_INPUT,
                        code="package_unsafe_path",
                    )
                if base_manifest is None and inside_manifest_file.is_file():
                    base_manifest = load_manifest(inside_manifest_file)

        if base_manifest is not None:
            base_kind = base_manifest.kind
            base_pkg_license = base_manifest.license.package
            base_data_entries = list(base_manifest.license.data)
            base_notice_text = merge_notices(
                pull_result.license_notice,
                _read_notice_text(wheel_source_root, base_manifest.license.notice),
            )
            base_domain = base_manifest.domain
            base_modalities = list(base_manifest.modalities)
            base_limits = base_manifest.limits
            base_answer_exposure = base_manifest.answer_exposure
            default_title = f"{base_manifest.title} (fork)"
            default_summary = f"Fork of {pull_result.ref}."
        elif env_manifest_path.is_file() and not env_manifest_path.is_symlink():
            if is_wheel_release:
                base_kind = PackageKind.PYTHON_WHEEL
            else:
                base_kind = PackageKind.RELEASE_PAIR
                loaded_env = load_environment_release(pulled_dir / "environment")
                base_env_digest = base_env_digest or loaded_env.digest
            meta_lic, meta_data, meta_notice, env_meta = _extract_release_metadata_licenses(
                pulled_dir / "environment"
            )
            base_pkg_license = pull_result.license_package or meta_lic or ""
            base_data_entries = list(meta_data)
            seen_data_spdx = {entry.spdx for entry in base_data_entries}
            for spdx in pull_result.license_data:
                if spdx not in seen_data_spdx:
                    base_data_entries.append(
                        DataLicenseEntry(
                            spdx=spdx,
                            holder=pull_result.handle,
                            source_url=f"https://hub.futureagi.com/{pull_result.handle}/{pull_result.name}",
                            attribution=f"Inherited from {pull_result.ref} ({spdx})",
                        )
                    )
                    seen_data_spdx.add(spdx)
            disk_notice = _read_notice_text(wheel_source_root, None)
            base_notice_text = merge_notices(
                merge_notices(pull_result.license_notice, meta_notice),
                disk_notice,
            )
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

        if base_kind not in (PackageKind.PYTHON_WHEEL, PackageKind.RELEASE_PAIR):
            raise ForkError(
                f"forking is not supported for package kind {base_kind.value!r}.",
                "alk env fork supports 'python_wheel' and 'release_pair' environments.",
                exit_code=EXIT_BAD_INPUT,
                code="kind_not_supported",
            )

        if not base_pkg_license:
            raise ForkLicenseError(
                f"pulled base {pull_result.ref} declares no package licence; refusing to fork without verifiable licence metadata.",
                "publish or pull a base environment with verified licence metadata and try again.",
                exit_code=EXIT_REJECTED,
                code="base_license_missing",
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

        if base_kind is PackageKind.PYTHON_WHEEL:
            public_files = _collect_public_base_files(wheel_source_root, base_manifest)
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
        else:
            rel_root_str = (
                base_manifest.release.root
                if base_manifest is not None and base_manifest.release is not None
                else "."
            )
            base_release_dir = (pulled_dir / rel_root_str).resolve()
            stage_release_dir = (fork_stage / rel_root_str).resolve()
            stage_release_dir.mkdir(parents=True, exist_ok=True)

            public_files = _collect_public_base_files(pulled_dir, base_manifest)
            suite_rel_prefix = (
                "suite/"
                if rel_root_str == "."
                else f"{rel_root_str.rstrip('/')}/suite/"
            )
            for rel_path, content in sorted(public_files.items()):
                if rel_path == _NOTICE_DEFAULT_FILENAME or rel_path.startswith(suite_rel_prefix):
                    continue
                target = fork_stage / rel_path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)

            env_for_answers: Path | None = None
            if (stage_release_dir / "environment" / ENVIRONMENT_MANIFEST).is_file():
                base_env_digest = (
                    base_env_digest
                    or load_environment_release(stage_release_dir / "environment").digest
                )
                env_for_answers = base_release_dir / "environment"

            base_suite_src = base_release_dir / "suite"
            kept_train_keys: list[str] = []
            if base_suite_src.is_dir():
                kept_train_keys = _extract_train_suite_for_fork(
                    base_suite_src,
                    stage_release_dir / "suite",
                    environment_root=env_for_answers,
                )
            release_cfg = ReleaseSourceConfig(root=rel_root_str)
            splits_cfg = SplitsConfig(train=max(1, len(kept_train_keys)), test=0)

        if merged_notice:
            (fork_stage / _NOTICE_DEFAULT_FILENAME).write_text(
                merged_notice, encoding="utf-8"
            )

        try:
            fork_manifest = EnvPackageManifest.model_validate(
                {
                    "schema": MANIFEST_SCHEMA_ID,
                    "api": MANIFEST_API_VERSION,
                    "name": fork_name,
                    "version": parsed_version,
                    "kind": base_kind,
                    "title": (title if title is not None else default_title)[:120],
                    "summary": (summary if summary is not None else default_summary)[:280],
                    "domain": base_domain,
                    "modalities": base_modalities,
                    "withheld": [],
                    "answer_exposure": base_answer_exposure,
                    "license": fork_license,
                    "entrypoints": entrypoints_cfg,
                    "release": release_cfg,
                    "splits": splits_cfg,
                    "limits": base_limits,
                    "base": base_config,
                }
            )
        except ValidationError as exc:
            raise ForkError(
                f"invalid fork manifest parameters: {exc}",
                "fix '--title', '--summary', or other manifest options and try again.",
                exit_code=EXIT_BAD_INPUT,
                code="manifest_invalid",
            ) from exc

        (fork_stage / MANIFEST_FILENAME).write_text(
            render_manifest_toml(fork_manifest),
            encoding="utf-8",
        )
        try:
            fork_lock = build_lock(select(fork_stage, fork_manifest), fork_manifest)
        except (FileSelectionError, OSError) as exc:
            raise ForkError(
                f"fork workspace failed safety validation: {exc}",
                "inspect the base package for symlinks or secret material.",
                exit_code=EXIT_BAD_INPUT,
                code="fork_package_invalid",
            ) from exc

        hub.record_pulled_package(
            resolved_destination,
            ref=pull_result.ref,
            handle=pull_result.handle,
            name=pull_result.name,
            version=pull_result.version,
            package_digest=fork_lock.digest,
            source=pull_result.source,
            locked=False,
            mutable=True,
            staging_dir=fork_stage,
            ledger_path=ledger_path,
            environ=environ,
        )
        files_written = _commit_directory(
            fork_stage, Path(destination), overwrite=overwrite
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
        _copy_tree(presealed_env, target_env_dir)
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
                **_license_release_metadata(base_manifest, base_release_root),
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


def _verify_sealed_base_digests(
    base_path: Path,
    base_stage: Path,
    expected_digest: str,
    *,
    environ: Mapping[str, str] | None = None,
    ledger_path: str | Path | None = None,
) -> tuple[str, dict[str, Any], bool, str]:
    """Cryptographically verify a sealed base directory against a non-mutable pull ledger record."""
    try:
        verified_env = hub._verify_sealed_release_dir(
            base_stage / "environment",
            ENVIRONMENT_MANIFEST,
            expected_schema=ENVIRONMENT_RELEASE_SCHEMA,
            is_suite=False,
            exit_code=EXIT_BAD_INPUT,
        )
    except hub.HubError as exc:
        raise ForkError(
            f"base environment release verification failed: {exc.what}",
            "pass an unmodified pulled base directory, locked package, or original archive.",
            exit_code=EXIT_BAD_INPUT,
            code="base_digest_mismatch",
        ) from exc

    try:
        ledger_record = hub.lookup_pulled_package(
            base_path,
            ledger_path=ledger_path,
            environ=environ,
        )
    except hub.HubError as exc:
        raise ForkError(
            f"cannot read pull ledger to verify sealed base directory: {exc.what}",
            "repair the pull ledger or pass a locked base package or original .tar.gz archive.",
            exit_code=EXIT_BAD_INPUT,
            code="base_digest_unverifiable",
        ) from exc

    if (
        ledger_record is None
        or ledger_record.mutable
        or not ledger_record.environment_digest
    ):
        raise ForkError(
            "sealed base directory has no trusted non-mutable pull ledger record; "
            "refusing self-asserted release metadata.",
            "pull the base with 'alk env pull', or pass a locked base directory or original .tar.gz archive.",
            exit_code=EXIT_BAD_INPUT,
            code="base_digest_unverifiable",
        )

    if not secrets.compare_digest(ledger_record.package_digest, expected_digest):
        raise ForkError(
            f"base pull ledger digest {ledger_record.package_digest} does not match "
            f"manifest base.digest {expected_digest}.",
            "pass the matching base release or update [base].digest.",
            exit_code=EXIT_BAD_INPUT,
            code="base_digest_mismatch",
        )

    if not secrets.compare_digest(verified_env.digest, ledger_record.environment_digest):
        raise ForkError(
            f"sealed base environment digest {verified_env.digest} does not match "
            f"pull ledger environment digest {ledger_record.environment_digest}.",
            "refusing modified or re-sealed base directory; re-pull the base cleanly.",
            exit_code=EXIT_BAD_INPUT,
            code="base_digest_mismatch",
        )

    raw_env = verified_env.raw_manifest
    env_meta = raw_env.get("metadata") if isinstance(raw_env, Mapping) else {}
    if not isinstance(env_meta, Mapping):
        env_meta = {}
    is_wheel_release = raw_env.get("world_runtime") == ENV_PACKAGE_WORLD_RUNTIME

    raw_env_pkg = env_meta.get("package_digest")
    if raw_env_pkg is not None:
        if not isinstance(raw_env_pkg, str) or not secrets.compare_digest(
            raw_env_pkg, ledger_record.package_digest
        ):
            raise ForkError(
                "base environment metadata.package_digest disagrees with pull ledger record.",
                "re-pull the base release cleanly.",
                exit_code=EXIT_BAD_INPUT,
                code="base_digest_mismatch",
            )

    verified_suites: dict[str, hub._VerifiedRelease] = {}
    for suite_dirname in ("suite", "public_suite"):
        suite_manifest_path = base_stage / suite_dirname / SUITE_MANIFEST
        if not suite_manifest_path.exists() and not suite_manifest_path.is_symlink():
            continue
        try:
            verified_suite = hub._verify_sealed_release_dir(
                base_stage / suite_dirname,
                SUITE_MANIFEST,
                expected_schema=SUITE_RELEASE_SCHEMA,
                is_suite=True,
                exit_code=EXIT_BAD_INPUT,
            )
        except hub.HubError as exc:
            raise ForkError(
                f"base {suite_dirname} verification failed: {exc.what}",
                "pass an unmodified pulled base directory.",
                exit_code=EXIT_BAD_INPUT,
                code="base_digest_mismatch",
            ) from exc
        if not secrets.compare_digest(verified_suite.environment_ref_digest, verified_env.digest):
            raise ForkError(
                f"base {suite_dirname} environment digest does not match environment/release.json.",
                "pass a consistent base release directory.",
                exit_code=EXIT_BAD_INPUT,
                code="base_digest_mismatch",
            )
        suite_meta = verified_suite.raw_manifest.get("metadata")
        if isinstance(suite_meta, Mapping) and suite_meta.get("package_digest") is not None:
            suite_pkg_digest = suite_meta.get("package_digest")
            if not isinstance(suite_pkg_digest, str) or not secrets.compare_digest(
                suite_pkg_digest, ledger_record.package_digest
            ):
                raise ForkError(
                    f"base {suite_dirname} metadata.package_digest disagrees with pull ledger record.",
                    "re-pull the base release cleanly.",
                    exit_code=EXIT_BAD_INPUT,
                    code="base_digest_mismatch",
                )
        verified_suites[suite_dirname] = verified_suite

    if "suite" in verified_suites and "public_suite" in verified_suites:
        if not ledger_record.suite_digest or not secrets.compare_digest(
            verified_suites["suite"].digest, ledger_record.suite_digest
        ):
            raise ForkError(
                "sealed base suite digest does not match pull ledger suite_digest.",
                "refusing modified or re-sealed base suite; re-pull the base cleanly.",
                exit_code=EXIT_BAD_INPUT,
                code="base_digest_mismatch",
            )
        if ledger_record.public_suite_digest and not secrets.compare_digest(
            verified_suites["public_suite"].digest, ledger_record.public_suite_digest
        ):
            raise ForkError(
                "sealed base public_suite digest does not match pull ledger public_suite_digest.",
                "refusing modified or re-sealed base public_suite; re-pull the base cleanly.",
                exit_code=EXIT_BAD_INPUT,
                code="base_digest_mismatch",
            )
    elif "suite" in verified_suites:
        expected_suite_digests = tuple(
            digest
            for digest in (ledger_record.suite_digest, ledger_record.public_suite_digest)
            if digest
        )
        if not expected_suite_digests or not any(
            secrets.compare_digest(verified_suites["suite"].digest, candidate)
            for candidate in expected_suite_digests
        ):
            raise ForkError(
                "sealed base suite digest does not match pull ledger record.",
                "refusing modified or re-sealed base suite; re-pull the base cleanly.",
                exit_code=EXIT_BAD_INPUT,
                code="base_digest_mismatch",
            )
    elif "public_suite" in verified_suites:
        if not ledger_record.public_suite_digest or not secrets.compare_digest(
            verified_suites["public_suite"].digest, ledger_record.public_suite_digest
        ):
            raise ForkError(
                "sealed base public_suite digest does not match pull ledger public_suite_digest.",
                "refusing modified or re-sealed base public_suite; re-pull the base cleanly.",
                exit_code=EXIT_BAD_INPUT,
                code="base_digest_mismatch",
            )
    elif ledger_record.suite_digest or ledger_record.public_suite_digest:
        raise ForkError(
            "sealed base directory is missing the suite recorded in the pull ledger.",
            "re-pull the base cleanly instead of removing suite files.",
            exit_code=EXIT_BAD_INPUT,
            code="base_digest_mismatch",
        )

    cert_file = base_stage / CERTIFICATE_FILENAME
    if cert_file.is_file() and not cert_file.is_symlink():
        try:
            raw_cert = json.loads(cert_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raw_cert = None
        if isinstance(raw_cert, Mapping) and isinstance(raw_cert.get("package"), Mapping):
            cert_digest = raw_cert["package"].get("digest")
            if (
                isinstance(cert_digest, str)
                and cert_digest
                and not secrets.compare_digest(cert_digest, ledger_record.package_digest)
            ):
                raise ForkError(
                    f"base certificate package digest {cert_digest} disagrees with pull ledger digest "
                    f"{ledger_record.package_digest}.",
                    "pass an unmodified pulled base directory.",
                    exit_code=EXIT_BAD_INPUT,
                    code="base_digest_mismatch",
                )

    return ledger_record.package_digest, dict(env_meta), is_wheel_release, ledger_record.ref


def _load_base_context(
    base_path: Path,
    fork_manifest: EnvPackageManifest,
    scratch: Path,
    *,
    extra_held_out_ids: Sequence[str] = (),
    hosted: bool = False,
    environ: Mapping[str, str] | None = None,
    ledger_path: str | Path | None = None,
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

    base_manifest: EnvPackageManifest | None = None
    base_package_digest: str
    base_ref: str
    base_python_env_dir: Path | None = None
    wheel_suite_dir: Path | None = None

    has_top_manifest = base_path.is_dir() and (
        (base_path / MANIFEST_FILENAME).is_file()
        or (base_path / MANIFEST_FILENAME).is_symlink()
    )
    if base_path.is_file() or has_top_manifest:
        loaded_base, err_code, err_detail, err_exit = _load_staged_base_package(
            base_path,
            fork_manifest,
            scratch,
            validate_licenses=False,
            collect_held_out=False,
            hosted=hosted,
            environ=environ,
        )
        if loaded_base is None:
            raise ForkError(
                err_detail,
                "verify '--base' matches [base].ref and [base].digest in alk-env.toml.",
                exit_code=err_exit,
                code=err_code,
            )
        base_stage = loaded_base.staged.work_dir
        base_manifest = loaded_base.staged.manifest
        base_package_digest = loaded_base.staged.package_digest
        base_ref = loaded_base.base_ref
        public_files_root = base_stage
    elif base_path.is_dir():
        env_manifest_candidate = base_path / "environment" / ENVIRONMENT_MANIFEST
        if env_manifest_candidate.is_symlink():
            raise ForkError(
                f"base environment/{ENVIRONMENT_MANIFEST} cannot be a symlink.",
                "replace the symlink with a regular release manifest.",
                exit_code=EXIT_BAD_INPUT,
                code="package_unsafe_path",
            )
        if not env_manifest_candidate.is_file():
            raise ForkError(
                f"base directory {base_path} contains neither {MANIFEST_FILENAME} nor environment/{ENVIRONMENT_MANIFEST}.",
                "pass a valid base environment package directory.",
                exit_code=EXIT_BAD_INPUT,
                code="base_manifest_missing",
            )
        base_stage = scratch / "staged_pkg"
        base_stage.mkdir(parents=True, exist_ok=True)
        _copy_tree(base_path, base_stage)
        (
            base_package_digest,
            _env_meta,
            is_wheel_release,
            inferred_ref,
        ) = _verify_sealed_base_digests(
            base_path,
            base_stage,
            fork_manifest.base.digest,
            environ=environ,
            ledger_path=ledger_path,
        )
        public_files_root = base_stage
        if is_wheel_release:
            base_python_env_dir = base_stage / "environment"
            pkg_inside = base_stage / "environment" / WORLD / "package"
            public_files_root = pkg_inside
            if (pkg_inside / MANIFEST_FILENAME).is_file():
                base_manifest = load_manifest(pkg_inside / MANIFEST_FILENAME)
            if (base_stage / "suite").is_dir():
                wheel_suite_dir = base_stage / "suite"
        base_ref = (
            base_manifest.ref.canonical
            if base_manifest is not None
            else inferred_ref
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
        meta_notice = (
            _extract_release_metadata_licenses(base_python_env_dir)[2]
            if base_python_env_dir is not None
            else ""
        )
        base_notice_text = merge_notices(
            meta_notice,
            _read_notice_text(public_files_root, base_manifest.license.notice),
        )
        public_files = _collect_public_base_files(public_files_root, base_manifest)
    else:
        base_kind = (
            PackageKind.PYTHON_WHEEL
            if base_python_env_dir is not None
            else PackageKind.RELEASE_PAIR
        )
        meta_lic, meta_data, meta_notice, _ = _extract_release_metadata_licenses(
            base_stage / "environment"
        )
        if not meta_lic:
            raise ForkLicenseError(
                f"base release {base_ref} declares no package licence in environment/{ENVIRONMENT_MANIFEST}; refusing to validate fork without verifiable base licence.",
                "use a base package or certified release containing verified licence metadata.",
                exit_code=EXIT_REJECTED,
                code="base_license_missing",
            )
        base_pkg_license = meta_lic
        base_data_entries = tuple(meta_data)
        base_notice_text = merge_notices(
            meta_notice, _read_notice_text(public_files_root, None)
        )
        public_files = _collect_public_base_files(public_files_root, None)

    if base_kind is not fork_manifest.kind:
        raise ForkError(
            f"fork kind {fork_manifest.kind.value!r} does not match base kind {base_kind.value!r}.",
            f"set kind = {base_kind.value!r} in alk-env.toml to match the base package.",
            exit_code=EXIT_BAD_INPUT,
            code="base_kind_mismatch",
        )

    base_env_dir: Path | None = None
    base_env_release: EnvironmentReleaseV1 | None = None
    base_suite_dir: Path | None = wheel_suite_dir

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

    held_out_keys, held_code, held_detail, held_exit = _collect_base_held_out_keys(
        kind=base_kind,
        base_dir=base_stage,
        base_manifest=base_manifest,
        base_suite_dir=base_suite_dir,
        extra_held_out_ids=extra_held_out_ids,
        hosted=hosted,
        environ=environ,
    )
    if held_code:
        if held_code == "isolation_unavailable":
            held_next_step = (
                "set ALK_HANDLER_ISOLATION=process (or namespace on Linux) and try again."
            )
        elif held_code == "task_load_timeout":
            held_next_step = "increase call timeout or inspect the base TaskSource."
        else:
            held_next_step = (
                "pass a base package with readable held-out splits or entrypoints.tasks."
            )
        raise ForkError(
            held_detail,
            held_next_step,
            exit_code=held_exit,
            code=held_code,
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
        root_dir=public_files_root,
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
    if kind is PackageKind.PYTHON_WHEEL and not (
        override_set <= _PYTHON_WHEEL_PRESERVING_OVERRIDES
    ):
        return ForkLineageMode.DERIVED_FROM
    return ForkLineageMode.PRESERVED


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
                escaped_table = table_name.replace('"', '""')
                count_row = conn.execute(
                    f'SELECT COUNT(*) FROM "{escaped_table}"'
                ).fetchone()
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


_FORBIDDEN_EXTENSION_SQL_KEYWORDS: Final[frozenset[str]] = frozenset(
    {
        "ATTACH",
        "DETACH",
        "PRAGMA",
        "VACUUM",
    }
)
_ALLOWED_EXTENSION_SQL_ACTIONS: Final[frozenset[int]] = frozenset(
    action
    for action in (
        getattr(sqlite3, "SQLITE_CREATE_INDEX", None),
        getattr(sqlite3, "SQLITE_CREATE_TABLE", None),
        getattr(sqlite3, "SQLITE_CREATE_TEMP_INDEX", None),
        getattr(sqlite3, "SQLITE_CREATE_TEMP_TABLE", None),
        getattr(sqlite3, "SQLITE_CREATE_TEMP_TRIGGER", None),
        getattr(sqlite3, "SQLITE_CREATE_TEMP_VIEW", None),
        getattr(sqlite3, "SQLITE_CREATE_TRIGGER", None),
        getattr(sqlite3, "SQLITE_CREATE_VIEW", None),
        getattr(sqlite3, "SQLITE_DELETE", None),
        getattr(sqlite3, "SQLITE_DROP_INDEX", None),
        getattr(sqlite3, "SQLITE_DROP_TABLE", None),
        getattr(sqlite3, "SQLITE_DROP_TEMP_INDEX", None),
        getattr(sqlite3, "SQLITE_DROP_TEMP_TABLE", None),
        getattr(sqlite3, "SQLITE_DROP_TEMP_TRIGGER", None),
        getattr(sqlite3, "SQLITE_DROP_TEMP_VIEW", None),
        getattr(sqlite3, "SQLITE_DROP_TRIGGER", None),
        getattr(sqlite3, "SQLITE_DROP_VIEW", None),
        getattr(sqlite3, "SQLITE_INSERT", None),
        getattr(sqlite3, "SQLITE_READ", None),
        getattr(sqlite3, "SQLITE_SELECT", None),
        getattr(sqlite3, "SQLITE_TRANSACTION", None),
        getattr(sqlite3, "SQLITE_UPDATE", None),
        getattr(sqlite3, "SQLITE_ALTER_TABLE", None),
        getattr(sqlite3, "SQLITE_REINDEX", None),
        getattr(sqlite3, "SQLITE_FUNCTION", None),
    )
    if isinstance(action, int)
)
_SQLITE_FUNCTION_ACTION: Final[int] = sqlite3.SQLITE_FUNCTION


def _validate_extension_sql(sql_text: str, filename: str) -> None:
    """Reject ATTACH, DETACH, PRAGMA, and VACUUM tokens outside comments and literals."""
    length = len(sql_text)
    index = 0
    while index < length:
        char = sql_text[index]
        next_char = sql_text[index + 1] if index + 1 < length else ""
        if char == "-" and next_char == "-":
            newline = sql_text.find("\n", index + 2)
            index = length if newline == -1 else newline + 1
            continue
        if char == "/" and next_char == "*":
            end_comment = sql_text.find("*/", index + 2)
            if end_comment == -1:
                raise ReleaseError(
                    "environment_extension_invalid",
                    f"unterminated block comment in extension SQL {filename}",
                )
            index = end_comment + 2
            continue
        if char in ("'", '"', "`"):
            quote = char
            index += 1
            while index < length:
                if sql_text[index] == quote:
                    if index + 1 < length and sql_text[index + 1] == quote:
                        index += 2
                        continue
                    index += 1
                    break
                index += 1
            continue
        if char == "[":
            end_bracket = sql_text.find("]", index + 1)
            index = length if end_bracket == -1 else end_bracket + 1
            continue
        if char in ("x", "X") and next_char == "'":
            index += 2
            while index < length and sql_text[index] != "'":
                index += 1
            if index < length:
                index += 1
            continue
        if char.isalpha() or char == "_":
            start = index
            index += 1
            while index < length and (
                sql_text[index].isalnum() or sql_text[index] in ("_", "$")
            ):
                index += 1
            keyword = sql_text[start:index].upper()
            if keyword in _FORBIDDEN_EXTENSION_SQL_KEYWORDS:
                raise ReleaseError(
                    "environment_extension_invalid",
                    f"disallowed SQL statement {keyword!r} in extension SQL {filename}",
                )
            continue
        index += 1


def _extension_sql_authorizer(
    action_code: int,
    _arg1: str | None,
    arg2: str | None,
    db_name: str | None,
    _trigger_name: str | None,
) -> int:
    if action_code not in _ALLOWED_EXTENSION_SQL_ACTIONS:
        return sqlite3.SQLITE_DENY
    if db_name is not None and db_name not in ("main", "temp"):
        return sqlite3.SQLITE_DENY
    if (
        action_code == _SQLITE_FUNCTION_ACTION
        and (arg2 or "").lower() == "load_extension"
    ):
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def _apply_extension_sql(db_path: Path, sql_file: Path) -> None:
    sql_text = sql_file.read_text(encoding="utf-8")
    _validate_extension_sql(sql_text, sql_file.name)
    conn = sqlite3.connect(db_path)
    try:
        conn.set_authorizer(_extension_sql_authorizer)
        with conn:
            conn.executescript(sql_text)
    except sqlite3.Error as exc:
        raise ReleaseError(
            "environment_extension_invalid",
            f"failed to apply extension SQL {sql_file.name}: {exc}",
        ) from exc
    finally:
        conn.close()


def _reject_symlink(path: Path, label: str) -> None:
    if path.is_symlink():
        raise ForkError(
            f"symlink is not allowed in fork package: {label!r}.",
            "replace symlinks with regular files and try again.",
            exit_code=EXIT_BAD_INPUT,
            code="package_unsafe_path",
        )


def _merge_release_pair_tools_extension(
    *,
    base_env_dir: Path,
    fork_release_root: Path,
    target_env_dir: Path,
) -> None:
    """Merge additive tools, handlers, SQL tables, and policy rules onto a copy of ``base_env_dir``."""
    _copy_tree(base_env_dir, target_env_dir)
    (target_env_dir / ENVIRONMENT_MANIFEST).unlink(missing_ok=True)

    base_tools = load_tools(base_env_dir)
    base_tools_by_name = {tool.name: tool for tool in base_tools}
    base_policy = load_policy(base_env_dir)
    base_rules_by_id = {rule.id: rule for rule in base_policy.rules}

    fork_env_dir = fork_release_root / "environment"
    _reject_symlink(fork_env_dir, "environment")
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
        _reject_symlink(fork_db, "environment/world/world.sqlite")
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

    tools_file = tools_source_dir / TOOLS
    _reject_symlink(tools_file, TOOLS)
    if tools_file.is_file():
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

    _reject_symlink(handlers_source_dir, "handlers")
    if handlers_source_dir.is_dir():
        target_handlers_dir = target_env_dir / WORLD / "handlers"
        target_handlers_dir.mkdir(parents=True, exist_ok=True)
        for handler_file in sorted(handlers_source_dir.glob("*.py")):
            _reject_symlink(handler_file, f"handlers/{handler_file.name}")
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

    policy_file = policy_source_dir / POLICY
    _reject_symlink(policy_file, POLICY)
    if policy_file.is_file():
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
        _reject_symlink(sql_file, sql_file.name)
        if sql_file.is_file():
            db_path = target_env_dir / WORLD / "world.sqlite"
            if db_path.is_file():
                _apply_extension_sql(db_path, sql_file)
            break

    _refresh_world_snapshot_metadata(target_env_dir)


def _merge_release_pair_suite(
    *,
    base_suite_dir: Path | None,
    base_env_dir: Path | None,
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
    if fork_scenarios_dir is not None:
        _reject_symlink(fork_scenarios_dir, f"suite/{SCENARIOS}")
    fork_has_scenarios = bool(
        fork_scenarios_dir is not None
        and fork_scenarios_dir.is_dir()
        and any(
            entry.is_dir() and not entry.is_symlink()
            for entry in fork_scenarios_dir.iterdir()
        )
    )
    fork_replaces_scenarios = fork_has_scenarios and (
        ForkOverride.TASKS in overrides
        or ForkOverride.WORLD in overrides
        or (
            fork_scenarios_dir is not None
            and any(
                (entry / "scenario.json").is_file()
                for entry in fork_scenarios_dir.iterdir()
                if entry.is_dir() and not entry.is_symlink()
            )
        )
    )

    if fork_replaces_scenarios:
        assert fork_suite_dir is not None
        _copy_tree(fork_suite_dir, target_suite_dir)
        for generated in (SUITE_MANIFEST, PROOFS, PROVISION):
            (target_suite_dir / generated).unlink(missing_ok=True)
        if base_suite_dir is not None:
            sim_src = base_suite_dir / SIMULATOR
            if not (target_suite_dir / SIMULATOR).is_file() and sim_src.is_file() and not sim_src.is_symlink():
                shutil.copyfile(sim_src, target_suite_dir / SIMULATOR)
            if not (target_suite_dir / _POLICY_PROFILE_FILENAME).is_file():
                base_profile = _load_suite_policy_profile(base_suite_dir, None)
                if base_profile is not None:
                    fork_sub_goals: list[Sequence[str]] = []
                    kept_goal_names: set[str] = set()
                    if (target_suite_dir / SCENARIOS).is_dir():
                        from fi.alk.harness.folder import read_folder

                        for folder in sorted((target_suite_dir / SCENARIOS).iterdir()):
                            if folder.is_dir() and not folder.is_symlink():
                                sc = read_folder(target_suite_dir, folder.name)
                                if sc is not None:
                                    fork_sub_goals.append(sc.sub_goals)
                                    kept_goal_names.update(sc.sub_goals)
                    narrowed = _narrow_policy_profile(
                        base_profile, fork_sub_goals, kept_goal_names
                    )
                    (target_suite_dir / _POLICY_PROFILE_FILENAME).write_text(
                        json.dumps(
                            narrowed.model_dump(mode="json"),
                            indent=2,
                            ensure_ascii=False,
                        )
                        + "\n",
                        encoding="utf-8",
                    )
    else:
        if base_suite_dir is not None:
            _extract_train_suite_for_fork(
                base_suite_dir,
                target_suite_dir,
                environment_root=base_env_dir,
                held_out_keys=sorted(base_held_out_keys),
            )
        if fork_suite_dir is not None and fork_suite_dir.is_dir():
            for top_name in (SIMULATOR, _POLICY_PROFILE_FILENAME, SUB_GOALS, _ACTORS_FILENAME, SPLITS):
                src_file = fork_suite_dir / top_name
                _reject_symlink(src_file, f"suite/{top_name}")
                if src_file.is_file():
                    shutil.copyfile(src_file, target_suite_dir / top_name)
            if fork_scenarios_dir is not None and fork_scenarios_dir.is_dir():
                for folder in sorted(
                    fork_scenarios_dir.iterdir(),
                    key=lambda entry: entry.name,
                ):
                    _reject_symlink(folder, f"suite/{SCENARIOS}/{folder.name}")
                    if not folder.is_dir():
                        continue
                    dest_folder = target_suite_dir / SCENARIOS / folder.name
                    dest_folder.mkdir(parents=True, exist_ok=True)
                    fork_checks = folder / "checks"
                    _reject_symlink(fork_checks, f"suite/{SCENARIOS}/{folder.name}/checks")
                    if fork_checks.is_dir():
                        dest_checks = dest_folder / "checks"
                        if dest_checks.exists():
                            shutil.rmtree(dest_checks)
                        _copy_tree(fork_checks, dest_checks)
                    for item in sorted(folder.iterdir(), key=lambda entry: entry.name):
                        if item.name == "checks":
                            continue
                        _reject_symlink(item, f"suite/{SCENARIOS}/{folder.name}/{item.name}")
                        if item.is_file():
                            shutil.copyfile(item, dest_folder / item.name)
                        elif item.is_dir():
                            _copy_tree(item, dest_folder / item.name)

    from fi.alk.harness.folder import read_folder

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
    fork_selection: Any,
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

    notice_skip_names = {
        name
        for name in (
            _NOTICE_DEFAULT_FILENAME,
            base_ctx.manifest.license.notice,
            fork_manifest.license.notice,
        )
        if name and _is_safe_relative_notice_path(name)
    }

    for rel_path, content in sorted(base_ctx.public_files.items()):
        if rel_path in notice_skip_names:
            continue
        dest = stage_dir / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content)

    for decision in fork_selection.suite_files:
        rel_path = decision.path
        if rel_path == MANIFEST_FILENAME or rel_path in notice_skip_names:
            continue
        fork_bytes = decision.source_path.read_bytes()
        if (
            ForkOverride.WORLD not in override_set
            and rel_path in base_ctx.public_files
            and fork_bytes != base_ctx.public_files[rel_path]
        ):
            raise ForkError(
                f"fork modifies base public file {rel_path!r} without declaring 'world' in [base].override.",
                "add 'world' to [base].override or leave base public files unchanged.",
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
        tasks=fork_ep.tasks,
        verifier=fork_ep.verifier,
        reference=fork_ep.reference,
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


def _prepare_preserved_python_wheel_env(
    base_ctx: _LoadedBaseContext,
    preserved_env_dir: Path | None,
    *,
    hosted: bool,
    environ: Mapping[str, str] | None,
) -> tuple[Path | None, dict[str, bytes]]:
    if base_ctx.base_python_env_dir is not None:
        pkg_inside = base_ctx.base_python_env_dir / WORLD / "package"
        world_files = {
            path.relative_to(pkg_inside).as_posix(): path.read_bytes()
            for path in sorted(pkg_inside.rglob("*"))
            if path.is_file() and not path.is_symlink()
        }
        if preserved_env_dir is not None:
            _copy_tree(base_ctx.base_python_env_dir, preserved_env_dir)
            return preserved_env_dir, world_files
        return None, world_files

    assert base_ctx.manifest is not None
    world_files = dict(base_ctx.public_files)
    manifest_file = base_ctx.root_dir / MANIFEST_FILENAME
    if manifest_file.is_file() and not manifest_file.is_symlink():
        world_files[MANIFEST_FILENAME] = manifest_file.read_bytes()

    if preserved_env_dir is None:
        return None, world_files

    payload = PackagePayload(
        manifest=base_ctx.manifest,
        world_files=world_files,
        verifier_files=world_files,
    )
    try:
        with PackageHost(payload, hosted=hosted, environ=environ) as host:
            with host.open_world() as world:
                world_tools = world.tools
    except (IsolationError, ChildTimeoutError, PackageHostError) as exc:
        raise ForkError(
            f"isolation_unavailable: failed to load base world: {exc}",
            "set ALK_HANDLER_ISOLATION=process (or namespace on Linux) and try again.",
            exit_code=EXIT_UNMEASURED,
            code="isolation_unavailable",
        ) from exc

    base_license_decision = evaluate_licenses(
        base_ctx.manifest.license.package,
        [entry.spdx for entry in base_ctx.manifest.license.data],
    )
    _seal_python_wheel_environment(
        manifest=base_ctx.manifest,
        package_digest=base_ctx.package_digest,
        environment_files=list(world_files.items()),
        world_tools=world_tools,
        license_decision=base_license_decision,
        package_root=base_ctx.root_dir,
        env_dir=preserved_env_dir,
    )
    return preserved_env_dir, world_files


def _materialize_fork_internal(
    fork_dir: str | Path,
    base: str | Path,
    destination: str | Path,
    *,
    preserved_env_dir: Path | None = None,
    base_held_out_ids: Sequence[str] = (),
    overwrite: bool = False,
    hosted: bool = False,
    environ: Mapping[str, str] | None = None,
) -> tuple[MaterializedFork, Path | None, Mapping[str, bytes] | None]:
    resolved_fork = Path(fork_dir).expanduser().resolve()
    resolved_base = Path(base).expanduser().resolve()
    resolved_dest = _ensure_destination_ready(Path(destination), overwrite=overwrite)

    if _paths_overlap(resolved_dest, resolved_fork) or _paths_overlap(
        resolved_dest, resolved_base
    ):
        raise ForkError(
            "materialization destination must not overlap fork_dir or base.",
            "choose a separate destination directory.",
            exit_code=EXIT_BAD_INPUT,
            code="output_dir_overlap",
        )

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

    # Validate symlinks and secrets across the entire fork directory before reading any files.
    try:
        fork_selection = select(resolved_fork, fork_manifest)
    except (FileSelectionError, OSError) as exc:
        code = (
            "package_unsafe_path"
            if "symlink" in str(exc).lower()
            else (
                "package_contains_secret"
                if "secret" in str(exc).lower()
                else "fork_package_invalid"
            )
        )
        raise ForkError(
            f"invalid fork package {resolved_fork}: {exc}",
            "remove symlinks/secrets and fix fork files before materializing.",
            exit_code=EXIT_BAD_INPUT,
            code=code,
        ) from exc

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

        # Validate fork's declared licences against base BEFORE unioning so stripped base data licences fail closed.
        license_decision = _validate_licenses_for_fork(
            base_package_license=base_ctx.package_license,
            fork_package_license=fork_manifest.license.package,
            base_data_licenses=[entry.spdx for entry in base_ctx.data_licenses],
            fork_data_licenses=[entry.spdx for entry in fork_manifest.license.data],
        )
        merged_data_entries = union_data_licenses(
            base_ctx.data_licenses, fork_manifest.license.data
        )

        fork_notice_text = _read_notice_text(
            resolved_fork, fork_manifest.license.notice
        )
        merged_notice = merge_notices(base_ctx.notice_text, fork_notice_text)
        if license_decision.notice_required and not merged_notice:
            merged_notice = f"Forked from {base_ctx.ref} ({base_ctx.package_license}).\n"
        if (
            fork_manifest.license.notice
            and _is_safe_relative_notice_path(fork_manifest.license.notice)
            and (resolved_fork / fork_manifest.license.notice).is_file()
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
        built_preserved_env: Path | None = None
        preserved_world_files: Mapping[str, bytes] | None = None

        if fork_manifest.kind is PackageKind.PYTHON_WHEEL:
            materialized_manifest = _merge_python_wheel_fork(
                fork_dir=resolved_fork,
                fork_manifest=fork_manifest,
                fork_selection=fork_selection,
                base_ctx=base_ctx,
                overrides=overrides,
                merged_data_entries=merged_data_entries,
                merged_notice=merged_notice,
                notice_filename=notice_filename,
                stage_dir=stage_dir,
            )
            base_env_digest = ""
            if lineage_mode is ForkLineageMode.PRESERVED:
                built_preserved_env, preserved_world_files = (
                    _prepare_preserved_python_wheel_env(
                        base_ctx,
                        preserved_env_dir,
                        hosted=hosted,
                        environ=environ,
                    )
                )
        elif fork_manifest.kind is PackageKind.RELEASE_PAIR:
            assert base_ctx.base_env_dir is not None
            assert base_ctx.base_env_release is not None
            assert fork_manifest.release is not None
            base_env_digest = base_ctx.base_env_release.digest
            fork_release_root = (resolved_fork / fork_manifest.release.root).resolve()
            env_dest = stage_dir / "environment"
            suite_dest = stage_dir / "suite"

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
            pkg_metadata: dict[str, Any] = {
                "source": ENV_PACKAGE_SOURCE,
                "package_name": fork_manifest.name,
                "package_version": fork_manifest.version,
                "forked_from": fork_manifest.base.ref,
                **_license_release_metadata(materialized_manifest, stage_dir),
            }
            try:
                if lineage_mode is ForkLineageMode.PRESERVED:
                    _copy_tree(base_ctx.base_env_dir, env_dest)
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
                    _merge_release_pair_tools_extension(
                        base_env_dir=base_ctx.base_env_dir,
                        fork_release_root=fork_release_root,
                        target_env_dir=env_dest,
                    )
                    _check_extension(
                        env_dest,
                        base_ctx.base_env_dir,
                        base_ctx.base_env_release.model_copy(update={"extends": None}),
                    )
                    sealed_env = seal_environment_release(
                        env_dest,
                        name=_slug_name(fork_manifest.package_name),
                        parent_root=None,
                        derived_from=fork_manifest.base.digest,
                        metadata=pkg_metadata,
                    )
                else:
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
                        _copy_tree(fork_release_root / "environment", env_dest)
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
                base_env_dir=base_ctx.base_env_dir,
                fork_suite_dir=fork_suite_src if fork_suite_src.is_dir() else None,
                overrides=overrides,
                fork_manifest=fork_manifest,
                base_held_out_keys=base_ctx.held_out_keys,
                target_suite_dir=suite_dest,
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

        files_written = _commit_directory(
            stage_dir, Path(destination), overwrite=overwrite
        )

    return (
        MaterializedFork(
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
        ),
        built_preserved_env,
        preserved_world_files,
    )


def _materialize_fork_for_certification(
    fork_dir: str | Path,
    base: str | Path,
    destination: str | Path,
    *,
    preserved_env_dir: Path | None = None,
    base_held_out_ids: Sequence[str] = (),
    hosted: bool = False,
    environ: Mapping[str, str] | None = None,
) -> tuple[MaterializedFork, Path | None, Mapping[str, bytes] | None]:
    return _materialize_fork_internal(
        fork_dir,
        base,
        destination,
        preserved_env_dir=preserved_env_dir,
        base_held_out_ids=base_held_out_ids,
        overwrite=True,
        hosted=hosted,
        environ=environ,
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
    materialized, _, _ = _materialize_fork_internal(
        fork_dir,
        base,
        destination,
        base_held_out_ids=base_held_out_ids,
        overwrite=overwrite,
        hosted=hosted,
        environ=environ,
    )
    return materialized


materialize_fork = apply_fork_overrides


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
    resolved_fork = Path(fork_dir).expanduser().resolve()
    resolved_base = Path(base).expanduser().resolve()
    resolved_out = Path(output_dir).expanduser().resolve()
    resolved_mat: Path | None = None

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

    if materialized_dir is not None:
        resolved_mat = _ensure_destination_ready(Path(materialized_dir), overwrite=False)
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

    fork_meta: dict[str, Any] = {}
    cert_result = _run_certification(
        resolved_fork,
        output_dir=resolved_out,
        base=resolved_base,
        hosted=hosted,
        max_sample=max_sample,
        reference_runs=reference_runs,
        postgres_dsn=postgres_dsn,
        environ=environ,
        expected_digest=None,
        bundle_certifier=None,
        test_mode=False,
        task_id=None,
        extra_base_held_out_ids=base_held_out_ids,
        materialized_out=resolved_mat,
        fork_meta_out=fork_meta,
    )

    if cert_result.exit_code != EXIT_CERTIFIED:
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
            failed_check.detail if failed_check is not None else "fork certification failed"
        )
        error_cls = ForkLicenseError if err_code in _LICENSE_ERROR_CODES else ForkError
        raise error_cls(
            f"{err_code}: {err_detail}" if err_code else err_detail,
            "fix the failing certification check and re-run sealing.",
            exit_code=cert_result.exit_code,
            code=err_code,
            payload=cert_result.certificate,
        )

    return SealForkResult(
        status=cert_result.status,
        exit_code=EXIT_CERTIFIED,
        lineage_mode=fork_meta["lineage_mode"],
        base_ref=fork_meta["base_ref"],
        base_digest=fork_meta["base_digest"],
        environment_digest=cert_result.releases.environment or "",
        suite_digest=cert_result.releases.suite or "",
        public_suite_digest=cert_result.releases.public_suite,
        package_digest=fork_meta["package_digest"],
        output_dir=resolved_out,
        certificate=cert_result.certificate,
        checks=cert_result.checks,
        sample=cert_result.sample,
        materialized_dir=resolved_mat,
        environment_archive_path=cert_result.environment_archive_path,
        suite_archive_path=cert_result.suite_archive_path,
        public_suite_archive_path=cert_result.public_suite_archive_path,
        preview_path=cert_result.preview_path,
        certificate_path=cert_result.certificate_path,
    )


def test_fork(
    fork_dir: str | Path,
    *,
    base: str | Path,
    task_id: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> CertificationResult:
    """Materialize `[base]` overrides in scratch and run fast checks C1-C5 without writing outputs."""
    return test_package(
        fork_dir,
        task_id=task_id,
        base=base,
        environ=environ,
    )


test_fork.__test__ = False  # type: ignore[attr-defined]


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
    if result.kind is PackageKind.PYTHON_WHEEL:
        next_hint = (
            "edit your overridden component(s), declare entrypoints.verifier and "
            f"entrypoints.reference in alk-env.toml, and run 'alk env test {parsed.dir} --base <base>'."
        )
    else:
        next_hint = (
            f"edit your overridden component(s) and run 'alk env test {parsed.dir} --base <base>'."
        )
    print(
        f"alk env fork: created {result.ref} from {result.base_ref} in {result.destination} "
        f"(override={overrides_label}, test=0). Next: {next_hint}",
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
