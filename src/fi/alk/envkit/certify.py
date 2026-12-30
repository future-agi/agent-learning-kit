"""Certification engine (checks C1 to C8) for ALK environment packages.

One entry point (`certify_package`) drives both local `alk env certify` and hosted
`python -m fi.alk.harness.env_certify`, while `test_package` runs fast local C1-C5
checks on up to 5 tasks without writing to disk. Never reads any model API key.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import random
import re
import shutil
import sys
import tempfile
import zipfile
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path, PurePosixPath
from typing import Any, Final

from pydantic import ValidationError

from fi.alk import __version__ as ALK_VERSION
from fi.alk.bench._errors import BenchError
from fi.alk.bench.runner_protocol import WORLD_RUNTIME_HARBOR_BUNDLE
from fi.alk.bench.runners import _shell_exec as harbor_shell_exec
from fi.alk.bench.runners._harbor_task import (
    WITHHELD_DIRS as HARBOR_WITHHELD_DIRS,
    HarborTaskError,
    HarborTaskSpec,
    load_harbor_suite,
    load_harbor_suite_with_errors,
)
from fi.alk.bench.runners.container_shell import _SAFE_GIT_ARGS, _force_rmtree
from fi.alk.bench.runners.harbor_bundle import (
    GRADER_KIND_CTF_FLAG,
    GRADER_KIND_HARBOR_REWARD_FILE,
    IMAGE_MAP_REL_PATH,
    HarborBundleTaskRunner,
    HarborSuiteConfig,
    looks_like_a_command,
)
from fi.alk.bench.tau_world_sealing import (
    _attach_world_checksums,
    _write_reproducible_tar_gz,
    safe_task_slug,
)
from fi.alk.environments import designed
from fi.alk.environments.gates import GateReport, gate_world
from fi.alk.extensions.contracts import FinishedRun, Task, ToolCall, ToolSpec
from fi.alk.harness.catalogue import load_catalogue
from fi.alk.harness.contract import AgentContract
from fi.alk.harness.corpora import (
    CorpusDocument,
    CorpusRoster,
    load_corpus_suite,
)
from fi.alk.harness.folder import read_folder
from fi.alk.harness.leaks import (
    SHINGLE,
    TextIndex,
    _check_literals,
    _tokens,
    leaks as scan_scenario_leaks,
)
from fi.alk.harness.public_material import inspect_public_file
from fi.alk.harness.releases import (
    ENVIRONMENT_MANIFEST,
    ENVIRONMENT_RELEASE_SCHEMA,
    POLICY,
    PROOFS,
    PROVISION,
    SCENARIOS,
    SPLITS,
    SUITE_MANIFEST,
    SUITE_RELEASE_SCHEMA,
    TOOLS,
    WORLD,
    HandlerMode,
    Policy,
    PolicyProfile,
    ReleaseError,
    SuiteScenario,
    _benchmark_release_digest,
    list_files,
    load_environment_release,
    load_suite_release,
    load_tools,
    seal_environment_release,
    seal_suite_release,
)
from fi.alk.harness.secrets import is_hosted_or_sandbox_process
from fi.alk.harness.suite_splits import dump_splits, read_splits
from fi.alk.harness.world import handler_host
from fi.alk.harness.world.snapshot import restore
from fi.alk.splits import TEST, TRAIN

from .files import (
    FileDecision,
    FileReason,
    FileSelection,
    FileSelectionError,
    SecretFileError,
    SymlinkError,
    UnmatchedEntrypointError,
    UnmatchedWithheldPatternError,
    select,
)
from .host import (
    ChildTimeoutError,
    GradingStatus,
    IsolationError,
    IsolationMode,
    PackageChildError,
    PackageHost,
    PackageHostError,
    PackagePayload,
    ReferenceChild,
    VerificationOutcome,
    VerifierChild,
    WorldChild,
    resolve_isolation_mode,
    strip_task_private,
)
from .licenses import (
    HostingPolicy,
    LicenseDecision,
    LicenseViolationError,
    evaluate_licenses,
    validate_fork_licenses,
)
from .manifest import (
    MANIFEST_FILENAME,
    AnswerExposure,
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
    PackageError,
    PackageIntegrityError,
    PackageSizeError,
    build_lock,
    read_package,
    verify_lock,
)
from .views import (
    MAX_PREVIEW_TASKS,
    MIN_LEAK_ANSWER_LENGTH,
    EnvPreview,
    PreviewLeakError,
    PreviewValidationError,
    PublicSuiteError,
    PublicSuiteLeakError,
    WithheldKind,
    _commit_staged_directory,
    _copy_dir_no_symlinks,
    _extract_suite_held_out_answers,
    _read_split_assignments,
    build_preview,
    build_python_wheel_preview,
    build_release_pair_preview,
    build_withheld_summary,
    public_suite,
    scan_directory_for_leaks,
    scan_texts_for_leaks,
    validate_preview,
)

__all__ = [
    "CERTIFICATE_FILENAME",
    "CERTIFICATION_SCHEMA_VERSION",
    "DEFAULT_REFERENCE_RUNS",
    "DEFAULT_TEST_MAX_TASKS",
    "ENVIRONMENT_RELEASE_ARCHIVE",
    "ENV_PACKAGE_PROOF_ENGINE",
    "ENV_PACKAGE_SOURCE",
    "ENV_PACKAGE_WORLD_RUNTIME",
    "EXIT_BAD_INPUT",
    "EXIT_CERTIFIED",
    "EXIT_REJECTED",
    "EXIT_UNMEASURED",
    "HARBOR_GRADER_USER_ENV",
    "HARBOR_WITHHELD_DIRS",
    "MAX_PACKAGE_TASKS",
    "MAX_SAMPLE_TASKS",
    "PREVIEW_FILENAME",
    "PUBLIC_SUITE_RELEASE_ARCHIVE",
    "SUITE_RELEASE_ARCHIVE",
    "CertificationResult",
    "CertificationStatus",
    "CheckId",
    "CheckResult",
    "CheckStatus",
    "ReleaseDigests",
    "RuntimeKind",
    "SampleSummary",
    "certify_package",
    "sample_task_ids",
    "scoped_handler_isolation",
    "test_package",
]

EXIT_CERTIFIED: Final[int] = 0
EXIT_REJECTED: Final[int] = 1
EXIT_BAD_INPUT: Final[int] = 2
EXIT_UNMEASURED: Final[int] = 3

CERTIFICATION_SCHEMA_VERSION: Final[str] = "futureagi.env-certification.v1"
ENV_PACKAGE_SOURCE: Final[str] = "env_package"
ENV_PACKAGE_WORLD_RUNTIME: Final[str] = "env_package_world"
ENV_PACKAGE_PROOF_ENGINE: Final[str] = "env_package_contrast"

MAX_SAMPLE_TASKS: Final[int] = 200
MAX_PACKAGE_TASKS: Final[int] = 5_000
DEFAULT_REFERENCE_RUNS: Final[int] = 3
DEFAULT_TEST_MAX_TASKS: Final[int] = 5

CERTIFICATE_FILENAME: Final[str] = "certificate.json"
PREVIEW_FILENAME: Final[str] = "preview.json"
ENVIRONMENT_RELEASE_ARCHIVE: Final[str] = "environment_release.tar.gz"
SUITE_RELEASE_ARCHIVE: Final[str] = "suite_release.tar.gz"
PUBLIC_SUITE_RELEASE_ARCHIVE: Final[str] = "public_suite_release.tar.gz"

_CERTIFIER_OUTPUT_FILES: Final[frozenset[str]] = frozenset(
    {
        CERTIFICATE_FILENAME,
        PREVIEW_FILENAME,
        ENVIRONMENT_RELEASE_ARCHIVE,
        SUITE_RELEASE_ARCHIVE,
        PUBLIC_SUITE_RELEASE_ARCHIVE,
    }
)
_CERTIFIER_OUTPUT_DIRS: Final[frozenset[str]] = frozenset(
    {"environment", "suite", "public_suite", "bundle"}
)
_CERTIFIER_OUTPUT_ENTRIES: Final[frozenset[str]] = (
    _CERTIFIER_OUTPUT_FILES | _CERTIFIER_OUTPUT_DIRS
)

_LICENSE_NOTE: Final[str] = "licence declared by the author"
_NATIVE_EXT_SUFFIXES: Final[tuple[str, ...]] = (".so", ".pyd", ".dylib", ".dll")
_SDIST_SUFFIXES: Final[tuple[str, ...]] = (".tar.gz", ".tgz", ".tar.bz2", ".tar.xz")
_ANSWER_DATA_KEYS: Final[frozenset[str]] = frozenset(
    {
        "answer",
        "answers",
        "expected_answer",
        "flag",
        "gold",
        "gold_answer",
        "reference_answer",
        "secret",
        "secret_answer",
        "secret_token",
        "solution",
        "solutions",
        "target_answer",
    }
)
_SLUG_SAFE_RE: Final[re.Pattern[str]] = re.compile(r"[^a-z0-9_]+")
_SHA256_DIGEST_RE: Final[re.Pattern[str]] = re.compile(r"^sha256:[0-9a-f]{64}$", re.ASCII)
_VALID_SPLITS: Final[tuple[str, ...]] = ("train", "validation", "test")

HARBOR_GRADER_USER_ENV: Final[str] = "ALK_HARBOR_GRADER_USER"
_DEFAULT_HOSTED_HARBOR_GRADER_USERS: Final[tuple[str, ...]] = (
    "svc-tools-0",
    "svc-tools",
)
_HARBOR_SOLUTION_SCRIPTS: Final[tuple[str, ...]] = ("solve.sh", "solution.sh")
_HARBOR_SOLUTION_PATCHES: Final[tuple[str, ...]] = (
    "patch.diff",
    "solution.diff",
    "fix.patch",
)
_HARBOR_SOLUTION_PY_SCRIPTS: Final[tuple[str, ...]] = ("solve.py",)
_HARBOR_MUTATING_TOOLS: Final[frozenset[str]] = frozenset(
    {"bash", "write_file", "submit_flag"}
)
_HARBOR_QUOTED_LITERAL_RE: Final[re.Pattern[str]] = re.compile(
    r"""(['"])((?:\\.|(?!\1)[^\\])+)\1"""
)
_HARBOR_HEREDOC_START_RE: Final[re.Pattern[str]] = re.compile(
    r"<<-?\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?"
)
_HARBOR_SHELL_BOILERPLATE: Final[frozenset[str]] = frozenset(
    {"set -e", "set -eu", "set -euo pipefail", "then", "else", "fi", "do", "done", "exit 0", "exit 1"}
)
_MAX_HARBOR_OBS_FILE_BYTES: Final[int] = 256 * 1024
_MAX_HARBOR_OBS_TOTAL_BYTES: Final[int] = 2 * 1024 * 1024


class CertificationStatus(str, Enum):
    CERTIFIED = "certified"
    REJECTED = "rejected"
    BAD_INPUT = "bad_input"
    UNMEASURED = "unmeasured"


class CheckId(str, Enum):
    C1 = "C1"
    C2 = "C2"
    C3 = "C3"
    C4 = "C4"
    C5 = "C5"
    C6 = "C6"
    C7 = "C7"
    C8 = "C8"


class CheckStatus(str, Enum):
    PASSED = "passed"
    FAILED = "failed"
    UNMEASURED = "unmeasured"
    NOT_CHECKED = "not_checked"
    SKIPPED = "skipped"


class RuntimeKind(str, Enum):
    ENV_PACKAGE_WORLD = "env_package_world"
    SEALED_RELEASE = "sealed_release"
    CORPUS = "corpus"
    PROCESS_BUNDLE = "process_bundle"
    HARBOR = WORLD_RUNTIME_HARBOR_BUNDLE


@dataclass(frozen=True)
class CheckResult:
    id: CheckId
    status: CheckStatus
    code: str = ""
    detail: str = ""
    not_checked: int = 0

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id.value,
            "status": self.status.value,
            "code": self.code,
            "detail": self.detail,
        }
        if self.not_checked > 0:
            payload["not_checked"] = self.not_checked
        return payload


@dataclass(frozen=True)
class SampleSummary:
    checked: int
    total: int
    seed: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "checked": self.checked,
            "total": self.total,
            "seed": self.seed,
        }


@dataclass(frozen=True)
class ReleaseDigests:
    environment: str | None = None
    suite: str | None = None
    public_suite: str | None = None

    def to_dict(self) -> dict[str, str | None]:
        return {
            "environment": self.environment,
            "suite": self.suite,
            "public_suite": self.public_suite,
        }


@dataclass(frozen=True)
class CertificationResult:
    status: CertificationStatus
    exit_code: int
    certificate: dict[str, Any]
    checks: tuple[CheckResult, ...]
    sample: SampleSummary
    releases: ReleaseDigests
    runtime_kind: str
    hosting: str
    answer_exposure: str
    preview: EnvPreview | None = None
    output_dir: Path | None = None
    certificate_path: Path | None = None
    preview_path: Path | None = None
    environment_archive_path: Path | None = None
    suite_archive_path: Path | None = None
    public_suite_archive_path: Path | None = None
    error_code: str = ""
    error_detail: str = ""


@dataclass(frozen=True)
class _StagedPackage:
    manifest: EnvPackageManifest
    package_digest: str
    selection: FileSelection
    work_dir: Path


@dataclass(frozen=True)
class _WheelTaskOutcome:
    task: Task
    verdict: str
    nop_passed: bool | None
    reference_runs: tuple[bool | None, ...]
    initial_state: Any
    final_state: Any
    reference_call_strings: frozenset[str]
    active_tools: tuple[str, ...]
    first_observation_texts: Mapping[str, str]
    observation_errors: tuple[str, ...] = ()
    detail: str = ""


@dataclass(frozen=True)
class _SealedReleaseDirs:
    environment_dir: Path
    environment_digest: str
    environment_archive: Path
    environment_archive_sha256: str
    suite_dir: Path
    suite_digest: str
    suite_archive: Path
    suite_archive_sha256: str
    public_suite_dir: Path | None
    public_suite_digest: str | None
    public_suite_archive: Path | None
    public_suite_archive_sha256: str | None


@contextmanager
def scoped_handler_isolation(mode: IsolationMode) -> Iterator[None]:
    """Set ``ALK_HANDLER_ISOLATION`` to ``mode.value`` for the scope and restore it on exit."""
    from fi.alk.harness.world import handler_host

    previous = os.environ.get("ALK_HANDLER_ISOLATION")
    os.environ["ALK_HANDLER_ISOLATION"] = mode.value
    try:
        if mode is IsolationMode.PROCESS:
            with handler_host.trusted_local_run():
                yield
        else:
            yield
    finally:
        if previous is None:
            os.environ.pop("ALK_HANDLER_ISOLATION", None)
        else:
            os.environ["ALK_HANDLER_ISOLATION"] = previous


def sample_task_ids(
    task_ids: Sequence[str],
    *,
    digest: str,
    max_sample: int = MAX_SAMPLE_TASKS,
) -> tuple[str, ...]:
    """Return all task ids up to ``max_sample``, else a deterministic sample seeded by ``digest``."""
    if max_sample < 1:
        raise ValueError(f"max_sample must be >= 1, got {max_sample}")
    ordered = tuple(task_ids)
    if len(ordered) <= max_sample:
        return ordered
    seed_int = int.from_bytes(hashlib.sha256(digest.encode("utf-8")).digest(), "big")
    rng = random.Random(seed_int)
    chosen_indices = sorted(rng.sample(range(len(ordered)), max_sample))
    return tuple(ordered[index] for index in chosen_indices)


def _runtime_kind_for(kind: PackageKind) -> RuntimeKind:
    mapping = {
        PackageKind.PYTHON_WHEEL: RuntimeKind.ENV_PACKAGE_WORLD,
        PackageKind.RELEASE_PAIR: RuntimeKind.SEALED_RELEASE,
        PackageKind.BUNDLE_V2: RuntimeKind.PROCESS_BUNDLE,
        PackageKind.HARBOR: RuntimeKind.HARBOR,
        PackageKind.CORPUS: RuntimeKind.CORPUS,
    }
    return mapping[kind]


def _slug_name(raw_name: str, *, suffix: str = "") -> str:
    cleaned = _SLUG_SAFE_RE.sub("_", raw_name.lower().replace("-", "_")).strip("_")
    if not cleaned or not cleaned[0].isalpha():
        cleaned = f"env_{cleaned}" if cleaned else "env_package"
    return f"{cleaned}{suffix}"


def _build_id(environ: Mapping[str, str] | None) -> str:
    source = os.environ if environ is None else environ
    template_id = source.get("ALK_E2B_TEMPLATE_BUILD_ID", "").strip()
    if template_id:
        return template_id
    return source.get("ALK_BUILD_ID", "").strip()


def _iter_strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for item in value.values():
            yield from _iter_strings(item)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            yield from _iter_strings(item)


def _iter_keyed_strings(value: Any, *, key_path: str = "") -> Iterable[tuple[str, str]]:
    if isinstance(value, str):
        yield key_path, value
    elif isinstance(value, Mapping):
        for key, item in value.items():
            key_text = str(key)
            next_path = f"{key_path}.{key_text}" if key_path else key_text
            yield from _iter_keyed_strings(item, key_path=next_path)
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            yield from _iter_keyed_strings(item, key_path=f"{key_path}[{index}]")


def _archive_directory(directory: Path, archive_path: Path) -> str:
    payload: dict[str, bytes] = {}
    resolved = directory.resolve()
    for file_path in sorted(resolved.rglob("*")):
        if file_path.is_symlink() or not file_path.is_file():
            continue
        rel = file_path.relative_to(resolved).as_posix()
        payload[rel] = file_path.read_bytes()
    return _write_reproducible_tar_gz(archive_path, payload)


def _unique_task_slugs(task_ids: Sequence[str]) -> dict[str, str]:
    used: set[str] = set()
    mapping: dict[str, str] = {}
    for task_id in task_ids:
        base = safe_task_slug(task_id)
        candidate = base
        if candidate in used:
            digest_suffix = hashlib.sha256(task_id.encode("utf-8")).hexdigest()[:8]
            candidate = f"{base}_{digest_suffix}"
        used.add(candidate)
        mapping[task_id] = candidate
    return mapping


def _build_certificate(
    *,
    manifest: EnvPackageManifest | None,
    package_digest: str,
    status: CertificationStatus,
    checks: Sequence[CheckResult],
    sample: SampleSummary,
    releases: ReleaseDigests,
    runtime_kind: str,
    hosting: str,
    answer_exposure: str,
    short_answers: int,
    judge_only_tasks: int,
    environ: Mapping[str, str] | None,
    error_code: str = "",
    error_detail: str = "",
) -> dict[str, Any]:
    package_block = (
        {
            "name": manifest.name,
            "version": manifest.version,
            "kind": manifest.kind.value,
            "digest": package_digest,
        }
        if manifest is not None
        else {
            "name": "",
            "version": "",
            "kind": "",
            "digest": package_digest,
        }
    )
    cert: dict[str, Any] = {
        "schema_version": CERTIFICATION_SCHEMA_VERSION,
        "package": package_block,
        "status": status.value,
        "checks": [check.to_dict() for check in checks],
        "sample": sample.to_dict(),
        "releases": releases.to_dict(),
        "runtime_kind": runtime_kind,
        "hosting": hosting,
        "answer_exposure": answer_exposure,
        "license_note": _LICENSE_NOTE,
        "not_checked": {
            "short_answers": short_answers,
            "judge_only_tasks": judge_only_tasks,
        },
        "alk": {
            "version": ALK_VERSION,
            "build_id": _build_id(environ),
        },
    }
    if error_code:
        cert["error"] = {"code": error_code, "detail": error_detail}
    return cert


def _paths_overlap(path_a: Path, path_b: Path) -> bool:
    return (
        path_a == path_b
        or path_a.is_relative_to(path_b)
        or path_b.is_relative_to(path_a)
    )


def _validate_output_dir(
    output_dir: Path | None,
    *,
    package_path: Path,
    base_path: Path | None,
) -> tuple[str, str]:
    """Validate destination type, input overlap, and ownership before writing or cleanup."""
    if output_dir is None:
        return "", ""

    try:
        if output_dir.is_symlink():
            return (
                "output_dir_invalid",
                f"Output directory must not be a symlink: {output_dir}",
            )
        if output_dir.exists():
            if not output_dir.is_dir():
                return (
                    "output_dir_invalid",
                    f"Output path exists and is not a directory: {output_dir}",
                )
        else:
            for ancestor in output_dir.parents:
                if ancestor.exists():
                    if not ancestor.is_dir():
                        return (
                            "output_dir_invalid",
                            f"Output directory parent is not a directory: {ancestor}",
                        )
                    break

        resolved_out = output_dir.resolve()
        abs_out = Path(os.path.abspath(output_dir))
    except OSError as exc:
        return "output_dir_invalid", f"Invalid output directory {output_dir}: {exc}"

    inputs: list[tuple[str, Path]] = [("package", package_path)]
    if base_path is not None:
        inputs.append(("base", base_path))
    for label, input_path in inputs:
        try:
            resolved_input = input_path.resolve()
            abs_input = Path(os.path.abspath(input_path))
        except OSError as exc:
            return (
                "output_dir_invalid",
                f"Could not resolve {label} path {input_path}: {exc}",
            )
        if _paths_overlap(resolved_out, resolved_input) or _paths_overlap(
            abs_out, abs_input
        ):
            return (
                "output_dir_overlap",
                f"Output directory {output_dir} overlaps {label} input path {input_path}",
            )

    if not resolved_out.exists():
        return "", ""

    try:
        entries = list(resolved_out.iterdir())
    except OSError as exc:
        return (
            "output_dir_invalid",
            f"Could not inspect output directory {output_dir}: {exc}",
        )
    if not entries:
        return "", ""

    for entry in entries:
        if entry.is_symlink():
            return (
                "output_dir_not_owned",
                f"Output directory contains symlink {entry.name!r} and cannot be overwritten",
            )
        if entry.name not in _CERTIFIER_OUTPUT_ENTRIES:
            return (
                "output_dir_not_owned",
                f"Output directory is non-empty and contains unrelated entry {entry.name!r}",
            )
        if entry.name in _CERTIFIER_OUTPUT_FILES and not entry.is_file():
            return (
                "output_dir_not_owned",
                f"Output directory entry {entry.name!r} is not a regular file",
            )
        if entry.name in _CERTIFIER_OUTPUT_DIRS and not entry.is_dir():
            return (
                "output_dir_not_owned",
                f"Output directory entry {entry.name!r} is not a directory",
            )

    cert_path = resolved_out / CERTIFICATE_FILENAME
    if not cert_path.is_file() or cert_path.is_symlink():
        return (
            "output_dir_not_owned",
            f"Non-empty output directory is missing {CERTIFICATE_FILENAME} "
            f"with schema {CERTIFICATION_SCHEMA_VERSION!r}",
        )
    try:
        existing_cert = json.loads(cert_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return (
            "output_dir_not_owned",
            f"Non-empty output directory {CERTIFICATE_FILENAME} is not valid JSON",
        )
    if (
        not isinstance(existing_cert, Mapping)
        or existing_cert.get("schema_version") != CERTIFICATION_SCHEMA_VERSION
    ):
        return (
            "output_dir_not_owned",
            f"Non-empty output directory {CERTIFICATE_FILENAME} does not match "
            f"schema {CERTIFICATION_SCHEMA_VERSION!r}",
        )
    return "", ""


def _write_certificate_only(
    output_dir: Path | None,
    certificate: Mapping[str, Any],
) -> Path | None:
    if output_dir is None or output_dir.is_symlink():
        return None
    resolved = output_dir.resolve()
    if resolved.exists():
        if not resolved.is_dir() or any(resolved.iterdir()):
            return None
    resolved.mkdir(parents=True, exist_ok=True)
    cert_path = resolved / CERTIFICATE_FILENAME
    fd, tmp_name = tempfile.mkstemp(prefix=f".{CERTIFICATE_FILENAME}.", dir=resolved)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(
                json.dumps(certificate, indent=2, sort_keys=True, ensure_ascii=False)
                + "\n"
            )
        tmp_path.replace(cert_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return cert_path


def _commit_certified_outputs(
    output_dir: Path | None,
    *,
    certificate: Mapping[str, Any],
    preview: EnvPreview | None,
    sealed: _SealedReleaseDirs | None,
    bundle_dir: Path | None = None,
) -> tuple[Path | None, Path | None, Path | None, Path | None, Path | None]:
    if output_dir is None:
        return None, None, None, None, None
    resolved = output_dir.resolve()
    resolved.parent.mkdir(parents=True, exist_ok=True)

    cert_path = resolved / CERTIFICATE_FILENAME
    preview_path: Path | None = None
    env_archive_path: Path | None = None
    suite_archive_path: Path | None = None
    public_suite_archive_path: Path | None = None

    stage_dir = Path(
        tempfile.mkdtemp(prefix=f".{resolved.name}.stage-", dir=resolved.parent)
    )
    backup_dir: Path | None = None
    try:
        if sealed is not None:
            shutil.copytree(sealed.environment_dir, stage_dir / "environment")
            shutil.copytree(sealed.suite_dir, stage_dir / "suite")
            env_archive_path = resolved / ENVIRONMENT_RELEASE_ARCHIVE
            suite_archive_path = resolved / SUITE_RELEASE_ARCHIVE
            shutil.copyfile(
                sealed.environment_archive, stage_dir / ENVIRONMENT_RELEASE_ARCHIVE
            )
            shutil.copyfile(sealed.suite_archive, stage_dir / SUITE_RELEASE_ARCHIVE)
            if (
                sealed.public_suite_dir is not None
                and sealed.public_suite_archive is not None
            ):
                shutil.copytree(sealed.public_suite_dir, stage_dir / "public_suite")
                public_suite_archive_path = resolved / PUBLIC_SUITE_RELEASE_ARCHIVE
                shutil.copyfile(
                    sealed.public_suite_archive,
                    stage_dir / PUBLIC_SUITE_RELEASE_ARCHIVE,
                )

        if bundle_dir is not None and bundle_dir.is_dir():
            shutil.copytree(bundle_dir, stage_dir / "bundle")

        if preview is not None:
            preview_path = resolved / PREVIEW_FILENAME
            (stage_dir / PREVIEW_FILENAME).write_text(
                json.dumps(preview, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )

        (stage_dir / CERTIFICATE_FILENAME).write_text(
            json.dumps(certificate, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

        if not resolved.exists():
            os.rename(stage_dir, resolved)
        else:
            backup_dir = Path(
                tempfile.mkdtemp(prefix=f".{resolved.name}.backup-", dir=resolved.parent)
            )
            backed_up: list[str] = []
            installed: list[str] = []
            try:
                for existing in sorted(resolved.iterdir(), key=lambda entry: entry.name):
                    if (
                        existing.is_symlink()
                        or existing.name not in _CERTIFIER_OUTPUT_ENTRIES
                    ):
                        raise OSError(
                            f"Refusing to overwrite unowned entry {existing.name!r} in {resolved}"
                        )
                    os.rename(existing, backup_dir / existing.name)
                    backed_up.append(existing.name)
                for staged_entry in sorted(
                    stage_dir.iterdir(), key=lambda entry: entry.name
                ):
                    os.rename(staged_entry, resolved / staged_entry.name)
                    installed.append(staged_entry.name)
            except BaseException:
                for name in reversed(installed):
                    target = resolved / name
                    if target.exists() or target.is_symlink():
                        os.rename(target, stage_dir / name)
                for name in reversed(backed_up):
                    previous = backup_dir / name
                    if previous.exists() or previous.is_symlink():
                        os.rename(previous, resolved / name)
                raise
            shutil.rmtree(backup_dir)
            backup_dir = None
            shutil.rmtree(stage_dir)
    except BaseException:
        if backup_dir is not None and backup_dir.exists():
            shutil.rmtree(backup_dir, ignore_errors=True)
        if stage_dir.exists():
            shutil.rmtree(stage_dir, ignore_errors=True)
        raise

    return (
        cert_path,
        preview_path,
        env_archive_path,
        suite_archive_path,
        public_suite_archive_path,
    )


def _error_result(
    *,
    status: CertificationStatus,
    exit_code: int,
    error_code: str,
    error_detail: str,
    manifest: EnvPackageManifest | None = None,
    package_digest: str = "",
    checks: Sequence[CheckResult] = (),
    sample: SampleSummary | None = None,
    releases: ReleaseDigests | None = None,
    hosting: str = "",
    short_answers: int = 0,
    judge_only_tasks: int = 0,
    output_dir: Path | None = None,
    environ: Mapping[str, str] | None = None,
    write_output: bool = True,
) -> CertificationResult:
    effective_sample = (
        sample if sample is not None else SampleSummary(checked=0, total=0, seed=package_digest)
    )
    effective_releases = releases if releases is not None else ReleaseDigests()
    runtime_kind = _runtime_kind_for(manifest.kind).value if manifest is not None else ""
    answer_exposure = manifest.answer_exposure.value if manifest is not None else ""
    certificate = _build_certificate(
        manifest=manifest,
        package_digest=package_digest,
        status=status,
        checks=checks,
        sample=effective_sample,
        releases=effective_releases,
        runtime_kind=runtime_kind,
        hosting=hosting,
        answer_exposure=answer_exposure,
        short_answers=short_answers,
        judge_only_tasks=judge_only_tasks,
        environ=environ,
        error_code=error_code,
        error_detail=error_detail,
    )
    cert_path = (
        _write_certificate_only(output_dir, certificate) if write_output else None
    )
    return CertificationResult(
        status=status,
        exit_code=exit_code,
        certificate=certificate,
        checks=tuple(checks),
        sample=effective_sample,
        releases=effective_releases,
        runtime_kind=runtime_kind,
        hosting=hosting,
        answer_exposure=answer_exposure,
        preview=None,
        output_dir=output_dir.resolve() if output_dir is not None else None,
        certificate_path=cert_path,
        error_code=error_code,
        error_detail=error_detail,
    )


def _stage_package_source(
    package_path: Path,
    scratch: Path,
    *,
    exclude_paths: Sequence[Path] = (),
    expected_digest: str | None = None,
) -> tuple[_StagedPackage | None, str, str]:
    """Load, verify, and stage a package directory or archive into ``scratch``."""
    if not package_path.exists():
        return None, "package_not_found", f"Package path not found: {package_path}"

    work_dir = scratch / "staged_pkg"
    work_dir.mkdir(parents=True, exist_ok=True)

    try:
        if package_path.is_file():
            loaded = read_package(package_path, expected_digest=expected_digest)
            for rel_path, content in loaded.files.items():
                target = work_dir / rel_path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
            selection = select(work_dir, loaded.manifest)
            return (
                _StagedPackage(
                    manifest=loaded.manifest,
                    package_digest=loaded.package_digest,
                    selection=selection,
                    work_dir=work_dir,
                ),
                "",
                "",
            )

        if not package_path.is_dir():
            return (
                None,
                "package_invalid",
                f"Package path must be a directory or archive: {package_path}",
            )

        manifest_file = package_path / MANIFEST_FILENAME
        if manifest_file.is_symlink():
            raise SymlinkError(
                f"Symlink is not allowed for {MANIFEST_FILENAME}",
                path=MANIFEST_FILENAME,
            )
        manifest = load_manifest(package_path)
        lock_file = package_path / LOCK_FILENAME
        if lock_file.is_symlink():
            raise SymlinkError(
                f"Symlink is not allowed for {LOCK_FILENAME}",
                path=LOCK_FILENAME,
            )
        if lock_file.is_file():
            lock = verify_lock(package_path, expected_digest=expected_digest)
            selection = select(package_path, lock.manifest, exclude_paths=exclude_paths)
        else:
            selection = select(package_path, manifest, exclude_paths=exclude_paths)
            member_count = len(selection.suite_files) + 1
            if member_count > MAX_ARCHIVE_MEMBERS:
                raise PackageSizeError(
                    f"Package file count ({member_count}) exceeds limit ({MAX_ARCHIVE_MEMBERS})"
                )
            unpacked_limit = (
                MAX_PYTHON_WHEEL_UNPACKED_BYTES
                if manifest.kind is PackageKind.PYTHON_WHEEL
                else MAX_UPLOAD_ARCHIVE_BYTES
            )
            total_bytes = sum(
                item.size if item.size is not None else item.source_path.stat().st_size
                for item in selection.suite_files
            )
            if total_bytes > unpacked_limit:
                raise PackageSizeError(
                    f"Unpacked package size ({total_bytes} bytes) exceeds limit ({unpacked_limit} bytes)"
                )
            lock = build_lock(selection, manifest)
            if expected_digest is not None and lock.digest != expected_digest:
                raise PackageIntegrityError(
                    f"Package digest mismatch: expected {expected_digest}, got {lock.digest}"
                )

        # Copy only shipped files into the clean staging dir so stripped artifacts never survive.
        for decision in selection.suite_files:
            target = work_dir / decision.path
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(decision.source_path, target)
        staged_selection = select(work_dir, lock.manifest)
        return (
            _StagedPackage(
                manifest=lock.manifest,
                package_digest=lock.digest,
                selection=staged_selection,
                work_dir=work_dir,
            ),
            "",
            "",
        )
    except FileNotFoundError as exc:
        return None, "manifest_missing", str(exc)
    except (ManifestError, ValidationError) as exc:
        return None, "manifest_invalid", str(exc)
    except SymlinkError as exc:
        return None, "package_unsafe_path", str(exc)
    except UnmatchedWithheldPatternError as exc:
        return None, "withheld_glob_invalid", str(exc)
    except UnmatchedEntrypointError as exc:
        return None, "entrypoint_missing", str(exc)
    except SecretFileError as exc:
        return None, "package_contains_secret", str(exc)
    except PackageSizeError as exc:
        return None, "package_too_large", str(exc)
    except (PackageIntegrityError, PackageError, FileSelectionError) as exc:
        return None, "package_integrity_error", str(exc)
    except OSError as exc:
        return None, "package_read_error", str(exc)


@dataclass(frozen=True)
class _LoadedBasePackage:
    staged: _StagedPackage
    base_ref: str
    base_suite_dir: Path | None
    held_out_keys: frozenset[str]


def _collect_base_held_out_keys(
    *,
    kind: PackageKind,
    base_dir: Path,
    base_manifest: EnvPackageManifest | None,
    base_suite_dir: Path | None,
    extra_held_out_ids: Sequence[str] = (),
    hosted: bool,
    environ: Mapping[str, str] | None,
    base_source_path: Path | None = None,
    scratch: Path | None = None,
) -> tuple[frozenset[str], str, str, int]:
    """Collect base held-out task IDs, failing closed with EXIT_UNMEASURED on load error."""
    held_out: set[str] = {
        key.strip()
        for key in extra_held_out_ids
        if isinstance(key, str) and key.strip()
    }
    has_suite_splits = False
    if base_suite_dir is not None:
        splits_path = base_suite_dir / SPLITS
        if splits_path.exists() or splits_path.is_symlink():
            try:
                _split_map, historical_held_out = _read_split_assignments(base_suite_dir)
            except (PublicSuiteError, ReleaseError, OSError, json.JSONDecodeError) as exc:
                return (
                    frozenset(),
                    "base_splits_unmeasurable",
                    f"Failed to read base held-out splits from {splits_path}: {exc}",
                    EXIT_UNMEASURED,
                )
            held_out.update(historical_held_out)
            has_suite_splits = True

    if (
        kind is PackageKind.PYTHON_WHEEL
        and not has_suite_splits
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
        except IsolationError as exc:
            return (
                frozenset(),
                "isolation_unavailable",
                f"isolation_unavailable: {exc}",
                EXIT_UNMEASURED,
            )
        except ChildTimeoutError as exc:
            return (
                frozenset(),
                "task_load_timeout",
                f"Timed out inspecting base held-out tasks: {exc}",
                EXIT_UNMEASURED,
            )
        except (PackageHostError, PackageError, FileSelectionError, OSError) as exc:
            return (
                frozenset(),
                "base_tasks_unmeasurable",
                f"Cannot load base entrypoints.tasks ({base_manifest.entrypoints.tasks!r}) "
                f"to verify held-out tasks: {exc}",
                EXIT_UNMEASURED,
            )
    elif (
        kind is PackageKind.HARBOR
        and base_manifest is not None
        and base_manifest.harbor is not None
    ):
        resolved_base_dir = base_dir.resolve()
        candidate_harbor_root = (
            resolved_base_dir / base_manifest.harbor.root
        ).resolve()
        try:
            candidate_harbor_root.relative_to(resolved_base_dir)
            base_harbor_root: Path | None = candidate_harbor_root
        except ValueError:
            base_harbor_root = None
        if base_harbor_root is not None and base_harbor_root.is_dir():
            splits_path = base_harbor_root / SPLITS
            if splits_path.exists() or splits_path.is_symlink():
                try:
                    _split_map, historical_held_out = _read_split_assignments(
                        base_harbor_root
                    )
                except (
                    PublicSuiteError,
                    ReleaseError,
                    OSError,
                    json.JSONDecodeError,
                ) as exc:
                    return (
                        frozenset(),
                        "base_splits_unmeasurable",
                        f"Failed to read base held-out splits from {splits_path}: {exc}",
                        EXIT_UNMEASURED,
                    )
                held_out.update(historical_held_out)
            try:
                base_specs = load_harbor_suite(
                    base_harbor_root,
                    benchmark_id=_slug_name(base_manifest.package_name),
                    domain=base_manifest.domain.value,
                    skip_invalid=True,
                )
            except (HarborTaskError, BenchError, OSError):
                base_specs = []
            for base_spec in base_specs:
                raw_split = base_spec.metadata.get("split")
                if isinstance(raw_split, str) and raw_split.strip() in {
                    "validation",
                    "test",
                }:
                    held_out.add(base_spec.task_id)
    elif (
        kind is PackageKind.CORPUS
        and base_manifest is not None
        and base_manifest.corpus is not None
    ):
        corpus_suite_dir, _base_env_dir, _err_code, _err_detail = (
            _resolve_corpus_paths(base_dir, base_manifest.corpus.release)
        )
        if corpus_suite_dir is not None:
            if scratch is not None:
                verify_scratch = scratch / "corpus_base_verify"
                temp_verify_dir: tempfile.TemporaryDirectory[str] | None = None
            else:
                temp_verify_dir = tempfile.TemporaryDirectory(
                    prefix="alk-corpus-base-verify-"
                )
                verify_scratch = Path(temp_verify_dir.name)
            try:
                verify_base_suite, prep_code, prep_detail = (
                    _prepare_corpus_verify_suite_dir(
                        corpus_suite_dir,
                        staged_work_dir=base_dir,
                        source_package_path=base_source_path,
                        scratch=verify_scratch,
                    )
                )
                if prep_code:
                    return frozenset(), prep_code, prep_detail, EXIT_BAD_INPUT
                if verify_base_suite is not None:
                    try:
                        _base_suite, _base_doc, base_blind = load_corpus_suite(
                            verify_base_suite, verify_hosted_license=False
                        )
                    except (ReleaseError, OSError):
                        base_blind = []
                    held_out.update(base_blind)
            finally:
                if temp_verify_dir is not None:
                    temp_verify_dir.cleanup()

    return frozenset(held_out), "", "", EXIT_CERTIFIED


def _load_staged_base_package(
    base_path: Path,
    fork_manifest: EnvPackageManifest,
    scratch: Path,
    *,
    validate_licenses: bool = True,
    collect_held_out: bool = True,
    extra_held_out_ids: Sequence[str] = (),
    hosted: bool = False,
    environ: Mapping[str, str] | None = None,
) -> tuple[_LoadedBasePackage | None, str, str, int]:
    """Load and verify a package-format ``--base`` (archive or manifest directory)."""
    if fork_manifest.base is None:
        return (
            None,
            "unexpected_base",
            "--base was provided, but alk-env.toml declares no [base] table",
            EXIT_BAD_INPUT,
        )

    if not base_path.exists():
        return (
            None,
            "base_not_found",
            f"Base package path not found: {base_path}",
            EXIT_BAD_INPUT,
        )

    staged_base, err_code, err_detail = _stage_package_source(base_path, scratch)
    if staged_base is None:
        if (
            base_path.is_dir()
            and not (base_path / LOCK_FILENAME).is_file()
            and err_code in ("withheld_glob_invalid", "entrypoint_missing")
        ):
            return (
                None,
                "base_digest_unverifiable",
                f"Cannot cryptographically verify base package digest at {base_path} "
                f"without {LOCK_FILENAME}: {err_detail}",
                EXIT_BAD_INPUT,
            )
        if err_code == "package_unsafe_path":
            mapped_code = "package_unsafe_path"
        elif "digest mismatch" in err_detail.lower() or "hash mismatch" in err_detail.lower():
            mapped_code = "base_digest_mismatch"
        else:
            mapped_code = f"base_{err_code}"
        return None, mapped_code, f"Invalid base package: {err_detail}", EXIT_BAD_INPUT

    base_ref = staged_base.manifest.ref.canonical
    if base_ref != fork_manifest.base.ref:
        return (
            None,
            "base_ref_mismatch",
            f"Base package ref {base_ref!r} does not match manifest base.ref "
            f"{fork_manifest.base.ref!r}",
            EXIT_BAD_INPUT,
        )
    if staged_base.package_digest != fork_manifest.base.digest:
        return (
            None,
            "base_digest_mismatch",
            f"Base package digest {staged_base.package_digest} does not match "
            f"manifest base.digest {fork_manifest.base.digest}",
            EXIT_BAD_INPUT,
        )

    if validate_licenses:
        try:
            validate_fork_licenses(
                base_package_license=staged_base.manifest.license.package,
                fork_package_license=fork_manifest.license.package,
                base_data_licenses=[
                    entry.spdx for entry in staged_base.manifest.license.data
                ],
                fork_data_licenses=[
                    entry.spdx for entry in fork_manifest.license.data
                ],
            )
        except LicenseViolationError as exc:
            return None, "license_fork_violation", str(exc), EXIT_REJECTED

    base_suite_dir: Path | None = None
    if staged_base.manifest.kind is PackageKind.RELEASE_PAIR and staged_base.manifest.release:
        candidate_suite = staged_base.work_dir / staged_base.manifest.release.root / "suite"
        if candidate_suite.is_dir():
            base_suite_dir = candidate_suite

    held_out_keys: frozenset[str] = frozenset()
    if collect_held_out:
        held_out_keys, held_code, held_detail, held_exit = _collect_base_held_out_keys(
            kind=staged_base.manifest.kind,
            base_dir=staged_base.work_dir,
            base_manifest=staged_base.manifest,
            base_suite_dir=base_suite_dir,
            extra_held_out_ids=extra_held_out_ids,
            hosted=hosted,
            environ=environ,
            base_source_path=base_path,
            scratch=scratch,
        )
        if held_code:
            return None, held_code, held_detail, held_exit

    return (
        _LoadedBasePackage(
            staged=staged_base,
            base_ref=base_ref,
            base_suite_dir=base_suite_dir,
            held_out_keys=held_out_keys,
        ),
        "",
        "",
        EXIT_CERTIFIED,
    )


def _validate_base_package(
    manifest: EnvPackageManifest,
    base_path: Path | None,
    scratch: Path,
    *,
    hosted: bool,
    environ: Mapping[str, str] | None,
) -> tuple[frozenset[str], str, str, int]:
    """Validate optional ``--base`` package against ``manifest.base`` and collect base held-out keys.

    Returns ``(base_held_out_keys, error_code, error_detail, error_exit_code)``.
    """
    if base_path is None:
        return frozenset(), "", "", EXIT_CERTIFIED

    base_scratch = scratch / "base_pkg"
    base_scratch.mkdir(parents=True, exist_ok=True)
    loaded_base, err_code, err_detail, err_exit = _load_staged_base_package(
        base_path,
        manifest,
        base_scratch,
        validate_licenses=True,
        collect_held_out=True,
        hosted=hosted,
        environ=environ,
    )
    if loaded_base is None:
        return frozenset(), err_code, err_detail, err_exit
    return loaded_base.held_out_keys, "", "", EXIT_CERTIFIED


def _check_license_policy(
    manifest: EnvPackageManifest,
    *,
    hosted: bool,
    enforce_certify_gate: bool,
) -> tuple[LicenseDecision, str, str]:
    decision = evaluate_licenses(
        manifest.license.package,
        [entry.spdx for entry in manifest.license.data],
    )
    if not enforce_certify_gate:
        return decision, "", ""
    if not decision.allow_certify:
        refused = ", ".join(decision.refused_licenses) or manifest.license.package
        return (
            decision,
            "license_unverified",
            f"Certification refused for unverified or disallowed licence(s): {refused}",
        )
    if hosted and decision.hosting is HostingPolicy.BYO_ONLY:
        return (
            decision,
            "license_byo_only",
            "Non-commercial (byo_only) licences cannot be certified in hosted mode",
        )
    return decision, "", ""


def _check_python_wheel_files(selection: FileSelection) -> tuple[str, str]:
    """Refuse sdists, setup.py, native binaries, and non-pure wheels."""
    for decision in selection.suite_files:
        rel_lower = decision.path.lower()
        name_lower = PurePosixPath(decision.path).name.lower()
        if name_lower == "setup.py" or any(
            rel_lower.endswith(suffix) for suffix in _SDIST_SUFFIXES
        ):
            return (
                "wheel_not_supported",
                f"Source distributions are not supported ({decision.path!r}); build a pure-Python wheel",
            )
        if any(rel_lower.endswith(suffix) for suffix in _NATIVE_EXT_SUFFIXES):
            return (
                "wheel_not_supported",
                f"Native extension is not supported in v1 ({decision.path!r})",
            )
        if rel_lower.endswith(".whl"):
            if not zipfile.is_zipfile(decision.source_path):
                return (
                    "wheel_not_supported",
                    f"Invalid wheel archive: {decision.path!r}",
                )
            with zipfile.ZipFile(decision.source_path, mode="r") as archive:
                for info in archive.infolist():
                    member_lower = info.filename.lower()
                    if any(
                        member_lower.endswith(suffix) for suffix in _NATIVE_EXT_SUFFIXES
                    ):
                        return (
                            "wheel_not_supported",
                            f"Wheel {decision.path!r} contains native extension {info.filename!r}",
                        )
    return "", ""


def _extract_non_task_withheld_grader_texts(
    staged: _StagedPackage,
) -> tuple[list[tuple[str, list[str]]], list[str]]:
    """Extract grader-only token streams and literal needles from withheld verifier/solution files."""
    tasks_module_path = ""
    if staged.manifest.entrypoints and staged.manifest.entrypoints.tasks:
        tasks_module_path = (
            staged.manifest.entrypoints.tasks.split(":", 1)[0].replace(".", "/")
        )

    shingle_sources: list[tuple[str, list[str]]] = []
    grader_literals: list[str] = []

    for decision in staged.selection.withheld_files:
        rel = decision.path
        if tasks_module_path and (
            rel == f"{tasks_module_path}.py"
            or rel.endswith(f"/{tasks_module_path}.py")
            or rel.startswith(f"{tasks_module_path}/")
            or f"/{tasks_module_path}/" in rel
        ):
            continue
        raw_text = decision.source_path.read_text(encoding="utf-8", errors="ignore")
        if not raw_text.strip():
            continue
        tokens = _tokens(raw_text)
        if len(tokens) >= SHINGLE:
            shingle_sources.append((f"withheld:{rel}", tokens))

        if rel.endswith(".py"):
            for literal in _check_literals(raw_text):
                grader_literals.append(literal)
            try:
                tree = ast.parse(raw_text)
            except SyntaxError:
                tree = None
            if tree is not None:
                for node in ast.walk(tree):
                    if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
                        if isinstance(node.value.value, str):
                            grader_literals.append(node.value.value)
        else:
            for line in raw_text.splitlines():
                cleaned = line.strip()
                if cleaned:
                    grader_literals.append(cleaned)

    return shingle_sources, grader_literals


def _find_shingle_overlap(
    visible_texts: Mapping[str, str],
    grader_sources: Sequence[tuple[str, list[str]]],
) -> str | None:
    if not grader_sources:
        return None
    for location, text in sorted(visible_texts.items()):
        tokens = _tokens(text)
        if len(tokens) < SHINGLE:
            continue
        visible_shingles = {
            tuple(tokens[idx : idx + SHINGLE])
            for idx in range(len(tokens) - SHINGLE + 1)
        }
        for grader_label, grader_tokens in grader_sources:
            for idx in range(len(grader_tokens) - SHINGLE + 1):
                if tuple(grader_tokens[idx : idx + SHINGLE]) in visible_shingles:
                    return f"{location} repeats withheld grader text from {grader_label}"
    return None


@dataclass(frozen=True)
class _RunContext:
    staged: _StagedPackage
    hosting: str
    output_dir: Path | None
    environ: Mapping[str, str] | None
    test_mode: bool

    def fail(
        self,
        status: CertificationStatus,
        exit_code: int,
        error_code: str,
        error_detail: str,
        *,
        checks: Sequence[CheckResult] = (),
        sample: SampleSummary | None = None,
    ) -> CertificationResult:
        return _error_result(
            status=status,
            exit_code=exit_code,
            error_code=error_code,
            error_detail=error_detail,
            manifest=self.staged.manifest,
            package_digest=self.staged.package_digest,
            checks=checks,
            sample=sample,
            hosting=self.hosting,
            output_dir=self.output_dir,
            environ=self.environ,
            write_output=not self.test_mode,
        )

    def finalize(
        self,
        *,
        checks: Sequence[CheckResult],
        sample: SampleSummary,
        runtime_kind: str,
        short_answers: int,
        judge_only_tasks: int,
        preview: EnvPreview | None,
        sealed: _SealedReleaseDirs | None,
        releases: ReleaseDigests | None = None,
    ) -> CertificationResult:
        status, exit_code, err_code, err_detail = _summarize_checks(checks)
        if status is not CertificationStatus.CERTIFIED:
            effective_releases = ReleaseDigests()
        elif releases is not None:
            effective_releases = releases
        elif sealed is not None:
            effective_releases = ReleaseDigests(
                environment=sealed.environment_digest,
                suite=sealed.suite_digest,
                public_suite=sealed.public_suite_digest,
            )
        else:
            effective_releases = ReleaseDigests()
        certificate = _build_certificate(
            manifest=self.staged.manifest,
            package_digest=self.staged.package_digest,
            status=status,
            checks=checks,
            sample=sample,
            releases=effective_releases,
            runtime_kind=runtime_kind,
            hosting=self.hosting,
            answer_exposure=self.staged.manifest.answer_exposure.value,
            short_answers=short_answers,
            judge_only_tasks=judge_only_tasks,
            environ=self.environ,
            error_code=err_code,
            error_detail=err_detail,
        )
        cert_path: Path | None = None
        preview_path: Path | None = None
        env_arch: Path | None = None
        suite_arch: Path | None = None
        pub_arch: Path | None = None
        if not self.test_mode:
            if status is CertificationStatus.CERTIFIED:
                cert_path, preview_path, env_arch, suite_arch, pub_arch = (
                    _commit_certified_outputs(
                        self.output_dir,
                        certificate=certificate,
                        preview=preview,
                        sealed=sealed,
                    )
                )
            else:
                cert_path = _write_certificate_only(self.output_dir, certificate)
        return CertificationResult(
            status=status,
            exit_code=exit_code,
            certificate=certificate,
            checks=tuple(checks),
            sample=sample,
            releases=effective_releases,
            runtime_kind=runtime_kind,
            hosting=self.hosting,
            answer_exposure=self.staged.manifest.answer_exposure.value,
            preview=preview if status is CertificationStatus.CERTIFIED else None,
            output_dir=(
                self.output_dir.resolve()
                if self.output_dir is not None and not self.test_mode
                else None
            ),
            certificate_path=cert_path,
            preview_path=preview_path,
            environment_archive_path=env_arch,
            suite_archive_path=suite_arch,
            public_suite_archive_path=pub_arch,
            error_code=err_code,
            error_detail=err_detail,
        )


def _format_sandbox_violation_detail(
    roles: Sequence[str],
    violations: Sequence[str],
) -> str:
    roles_label = ", ".join(dict.fromkeys(roles)) or "child"
    sample = ", ".join(list(dict.fromkeys(violations))[:5])
    if sample:
        return f"Isolated {roles_label} child violated sandbox policy: {sample}"
    return f"Isolated {roles_label} child violated sandbox policy"


def _grade_runs_in_verifier(
    host: PackageHost,
    runs: Sequence[FinishedRun | None],
) -> list[VerificationOutcome | None]:
    """Grade a batch of finished runs strictly after any world/reference child is dead."""
    results: list[VerificationOutcome | None] = []
    verifier: VerifierChild | None = None
    try:
        for run in runs:
            if run is None:
                results.append(None)
                continue
            if verifier is None or not verifier.is_alive:
                if verifier is not None:
                    verifier.close()
                verifier = host.open_verifier()
            outcome = verifier.verify(run)
            results.append(outcome)
            if not verifier.is_alive:
                verifier.close()
                verifier = None
    finally:
        if verifier is not None:
            verifier.close()
    return results


def _run_python_wheel_checks_c2_c3(
    host: PackageHost,
    sampled_tasks: Sequence[Task],
    *,
    reference_runs: int,
    has_persona: bool,
    has_events: bool,
) -> tuple[list[_WheelTaskOutcome], CheckResult, CheckResult, str | None, str | None]:
    """Run C2 (reference x N) and C3 (untouched/nop fails) in phase-batched isolated children.

    World and reference children are always completely terminated before any verifier child
    is started, preserving strict lifecycle separation while avoiding O(tasks) child spawns.
    """
    task_count = len(sampled_tasks)
    nop_runs: list[FinishedRun | None] = [None] * task_count
    initial_states: list[Any] = [None] * task_count
    active_tools_list: list[tuple[str, ...]] = [()] * task_count
    first_obs_list: list[dict[str, str]] = [{} for _ in range(task_count)]
    obs_errors_list: list[list[str]] = [[] for _ in range(task_count)]
    task_errors: list[str] = [""] * task_count

    def _infra_error(code: str, detail: str) -> tuple[
        list[_WheelTaskOutcome], CheckResult, CheckResult, str, str
    ]:
        return (
            [],
            CheckResult(CheckId.C2, CheckStatus.UNMEASURED, code, detail),
            CheckResult(CheckId.C3, CheckStatus.UNMEASURED, code, detail),
            code,
            detail,
        )

    # Phase 1: NOP world phase (one WorldChild across sampled tasks, reopened on crash/timeout).
    world: WorldChild | None = None
    try:
        for idx, task in enumerate(sampled_tasks):
            try:
                if world is None or not world.is_alive:
                    if world is not None:
                        world.close()
                    world = host.open_world()
                active_specs = world.reset(task, seed=0)
                initial_state = world.state()
                obs: dict[str, str] = {
                    f"task[{task.id}].initial_state": json.dumps(
                        initial_state, sort_keys=True, ensure_ascii=False
                    )
                }
                if has_persona:
                    try:
                        obs[f"task[{task.id}].persona_opening"] = world.persona_opening()
                    except (ChildTimeoutError, PackageChildError) as exc:
                        obs_errors_list[idx].append(
                            f"persona_opening failed for task {task.id!r}: {exc}"
                        )
                        if world is not None and not world.is_alive:
                            world.close()
                            world = None
                if has_events:
                    try:
                        if world is None or not world.is_alive:
                            if world is not None:
                                world.close()
                            world = host.open_world()
                            world.reset(task, seed=0)
                        events = world.events(task, seed=0)
                        if events:
                            obs[f"task[{task.id}].events"] = "\n".join(
                                event.text for event in events if event.text
                            )
                    except (ChildTimeoutError, PackageChildError) as exc:
                        obs_errors_list[idx].append(
                            f"events failed for task {task.id!r}: {exc}"
                        )
                        if world is not None and not world.is_alive:
                            world.close()
                            world = None
                initial_states[idx] = initial_state
                active_tools_list[idx] = tuple(spec.name for spec in active_specs)
                first_obs_list[idx] = obs
                nop_runs[idx] = FinishedRun(
                    task=task, state=initial_state, calls=(), messages=()
                )
            except IsolationError as exc:
                return _infra_error("isolation_unavailable", str(exc))
            except (ChildTimeoutError, PackageChildError) as exc:
                task_errors[idx] = f"nop error: {exc}"
                if world is not None and not world.is_alive:
                    world.close()
                    world = None
            except PackageHostError as exc:
                return _infra_error("isolation_unavailable", str(exc))
    finally:
        if world is not None:
            world.close()

    # Phase 2: Grade NOP runs in VerifierChild (world child is dead).
    try:
        nop_outcomes = _grade_runs_in_verifier(host, nop_runs)
    except (IsolationError, PackageHostError) as exc:
        return _infra_error("isolation_unavailable", str(exc))

    nop_sandbox_violations = host.sandbox_violations
    nop_sandbox_roles = host.sandbox_violation_roles
    nop_lingering = host.lingering_processes_detected
    ref_lingering = False
    ref_sandbox_violations: list[str] = []

    def _collect_reference_signals(ref_child: ReferenceChild) -> None:
        nonlocal ref_lingering
        if ref_child.lingering_processes_detected:
            ref_lingering = True
        for item in ref_child.sandbox_violations:
            if item not in ref_sandbox_violations:
                ref_sandbox_violations.append(item)

    nop_passed_list: list[bool | None] = []
    for idx, outcome in enumerate(nop_outcomes):
        if outcome is None:
            nop_passed_list.append(None)
        elif outcome.grading_status is GradingStatus.GRADED:
            nop_passed_list.append(bool(outcome.passed))
        else:
            nop_passed_list.append(None)
            if outcome.reason and not task_errors[idx]:
                task_errors[idx] = outcome.reason

    # Phase 3: Reference passes (reference_runs passes; world + reference dead before verifier).
    ref_results_by_task: list[list[bool | None]] = [[] for _ in range(task_count)]
    ref_call_strings_by_task: list[set[str]] = [set() for _ in range(task_count)]
    final_states: list[Any] = [None] * task_count

    for _ in range(reference_runs):
        pass_runs: list[FinishedRun | None] = [None] * task_count
        pass_ref_errors: list[str | None] = [None] * task_count
        world = None
        reference: ReferenceChild | None = None
        try:
            for idx, task in enumerate(sampled_tasks):
                calls: list[ToolCall] = []
                ref_error: str | None = None
                try:
                    if world is None or not world.is_alive:
                        if world is not None:
                            world.close()
                        world = host.open_world()
                    if reference is None or not reference.is_alive:
                        if reference is not None:
                            reference.close()
                            _collect_reference_signals(reference)
                        reference = ReferenceChild(
                            mode=host.isolation_mode,
                            payload=host.payload,
                        )
                    world.reset(task, seed=0)

                    def _forward_tool_call(
                        tool_name: str,
                        arguments: Mapping[str, Any],
                        *,
                        _world: WorldChild = world,
                        _calls: list[ToolCall] = calls,
                    ) -> Any:
                        try:
                            result = _world.call_tool(tool_name, arguments)
                        except PackageChildError as exc:
                            _calls.append(
                                ToolCall(
                                    name=tool_name,
                                    arguments=dict(arguments),
                                    result=None,
                                    error=str(exc),
                                )
                            )
                            raise
                        _calls.append(
                            ToolCall(
                                name=tool_name,
                                arguments=dict(arguments),
                                result=result,
                                error=None,
                            )
                        )
                        return result

                    try:
                        reference.solve(task, _forward_tool_call)
                    except (PackageChildError, ChildTimeoutError) as exc:
                        ref_error = str(exc)
                        _collect_reference_signals(reference)
                        if not reference.is_alive:
                            reference.close()
                            _collect_reference_signals(reference)
                            reference = None

                    if world.is_alive:
                        final_state = world.state()
                        final_states[idx] = final_state
                        for call in calls:
                            for value in _iter_strings(call.arguments):
                                ref_call_strings_by_task[idx].add(value)
                        pass_runs[idx] = FinishedRun(
                            task=task,
                            state=final_state,
                            calls=tuple(calls),
                            messages=(),
                        )
                        pass_ref_errors[idx] = ref_error
                    else:
                        world.close()
                        world = None
                        pass_ref_errors[idx] = ref_error or "world child crashed"
                except IsolationError as exc:
                    return _infra_error("isolation_unavailable", str(exc))
                except (ChildTimeoutError, PackageChildError) as exc:
                    task_errors[idx] = str(exc)
                    if world is not None and not world.is_alive:
                        world.close()
                        world = None
                    if reference is not None and not reference.is_alive:
                        reference.close()
                        _collect_reference_signals(reference)
                        reference = None
                except PackageHostError as exc:
                    return _infra_error("isolation_unavailable", str(exc))
        finally:
            if reference is not None:
                reference.close()
                _collect_reference_signals(reference)
            if world is not None:
                world.close()

        try:
            pass_outcomes = _grade_runs_in_verifier(host, pass_runs)
        except (IsolationError, PackageHostError) as exc:
            return _infra_error("isolation_unavailable", str(exc))

        for idx, outcome in enumerate(pass_outcomes):
            ref_err = pass_ref_errors[idx]
            if ref_err is not None:
                ref_results_by_task[idx].append(False)
                task_errors[idx] = ref_err
            elif outcome is None:
                ref_results_by_task[idx].append(None)
            elif outcome.grading_status is GradingStatus.GRADED:
                ref_results_by_task[idx].append(bool(outcome.passed))
                if not outcome.passed and outcome.reason:
                    task_errors[idx] = outcome.reason
            else:
                ref_results_by_task[idx].append(None)
                if outcome.reason:
                    task_errors[idx] = outcome.reason

    outcomes: list[_WheelTaskOutcome] = []
    for idx, task in enumerate(sampled_tasks):
        nop_passed = nop_passed_list[idx]
        ref_results = ref_results_by_task[idx]
        ref_detail = task_errors[idx]

        if nop_passed is True:
            verdict = "vacuous_nop"
        elif nop_passed is None:
            verdict = "unavailable"
            ref_detail = ref_detail or "nop unmeasured"
        elif all(value is None for value in ref_results):
            verdict = "unavailable"
        else:
            decided = [value for value in ref_results if value is not None]
            if not any(decided):
                verdict = "reference_fails"
            elif not all(decided):
                verdict = "flaky"
            elif len(decided) < reference_runs:
                verdict = "unavailable"
            else:
                verdict = "ok"

        outcomes.append(
            _WheelTaskOutcome(
                task=task,
                verdict=verdict,
                nop_passed=nop_passed,
                reference_runs=tuple(ref_results),
                initial_state=initial_states[idx],
                final_state=final_states[idx],
                reference_call_strings=frozenset(ref_call_strings_by_task[idx]),
                active_tools=active_tools_list[idx],
                first_observation_texts=first_obs_list[idx],
                observation_errors=tuple(obs_errors_list[idx]),
                detail=ref_detail,
            )
        )

    total_checked = len(outcomes)
    ok_count = sum(1 for item in outcomes if item.verdict == "ok")
    vacuous = [item for item in outcomes if item.verdict == "vacuous_nop"]
    ref_failed = [item for item in outcomes if item.verdict == "reference_fails"]
    flaky = [item for item in outcomes if item.verdict == "flaky"]
    unavailable = [item for item in outcomes if item.verdict == "unavailable"]

    if nop_sandbox_violations:
        c3 = CheckResult(
            CheckId.C3,
            CheckStatus.FAILED,
            "sandbox_violation",
            _format_sandbox_violation_detail(
                nop_sandbox_roles, nop_sandbox_violations
            ),
        )
    elif nop_lingering:
        c3 = CheckResult(
            CheckId.C3,
            CheckStatus.FAILED,
            "lingering_process",
            "Isolated child left lingering descendant process(es) or timed out on close during nop check",
        )
    elif vacuous:
        sample_ids = ", ".join(item.task.id for item in vacuous[:5])
        c3 = CheckResult(
            CheckId.C3,
            CheckStatus.FAILED,
            "vacuous_nop",
            f"Untouched/nop run passed on {len(vacuous)} task(s): {sample_ids}",
        )
    elif any(item.nop_passed is None for item in outcomes):
        unmeasured_ids = ", ".join(
            item.task.id for item in outcomes if item.nop_passed is None
        )
        c3 = CheckResult(
            CheckId.C3,
            CheckStatus.UNMEASURED,
            "nop_unmeasured",
            f"Untouched/nop could not be measured on: {unmeasured_ids}",
        )
    else:
        c3 = CheckResult(
            CheckId.C3,
            CheckStatus.PASSED,
            "",
            f"{total_checked} of {total_checked} tasks failed nop as expected",
        )

    all_sandbox_violations = list(
        dict.fromkeys([*host.sandbox_violations, *ref_sandbox_violations])
    )
    if all_sandbox_violations:
        sandbox_roles = list(host.sandbox_violation_roles)
        if ref_sandbox_violations and "reference" not in sandbox_roles:
            sandbox_roles.append("reference")
        c2 = CheckResult(
            CheckId.C2,
            CheckStatus.FAILED,
            "sandbox_violation",
            _format_sandbox_violation_detail(sandbox_roles, all_sandbox_violations),
        )
    elif host.lingering_processes_detected or ref_lingering:
        lingering_sources = list(host.lingering_roles)
        if ref_lingering and "reference" not in lingering_sources:
            lingering_sources.append("reference")
        roles_label = ", ".join(lingering_sources) or "child"
        c2 = CheckResult(
            CheckId.C2,
            CheckStatus.FAILED,
            "lingering_process",
            f"Isolated {roles_label} process left lingering descendant process(es) or timed out on close",
        )
    elif ref_failed:
        first_fail = ref_failed[0]
        c2 = CheckResult(
            CheckId.C2,
            CheckStatus.FAILED,
            "reference_fails",
            f"Reference failed on {len(ref_failed)} task(s) (e.g. {first_fail.task.id}: {first_fail.detail})",
        )
    elif flaky:
        sample_ids = ", ".join(item.task.id for item in flaky[:5])
        c2 = CheckResult(
            CheckId.C2,
            CheckStatus.FAILED,
            "flaky",
            f"Reference verdict was flaky across {reference_runs} runs on: {sample_ids}",
        )
    elif unavailable or ok_count < 1:
        reason = (
            f"{len(unavailable)} of {total_checked} tasks were unmeasured"
            if unavailable
            else "No settled tasks reached ok"
        )
        c2 = CheckResult(
            CheckId.C2,
            CheckStatus.UNMEASURED,
            "unavailable" if unavailable else "no_settled_tasks",
            reason,
        )
    else:
        c2 = CheckResult(
            CheckId.C2,
            CheckStatus.PASSED,
            "",
            f"{ok_count} of {total_checked} tasks, {reference_runs} run(s) each",
        )

    return outcomes, c2, c3, None, None


def _unchanged_world_strings_for_outcome(outcome: _WheelTaskOutcome) -> set[str]:
    data_strings = {s.strip() for s in _iter_strings(outcome.task.data) if s.strip()}
    initial_strings = (
        {s.strip() for s in _iter_strings(outcome.initial_state) if s.strip()}
        if outcome.initial_state is not None
        else set()
    )
    final_strings = (
        {s.strip() for s in _iter_strings(outcome.final_state) if s.strip()}
        if outcome.final_state is not None
        else set()
    )
    ref_call_strings = {
        s.strip() for s in outcome.reference_call_strings if s.strip()
    }
    return (data_strings & initial_strings & final_strings) - ref_call_strings


def _collect_unchanged_world_strings(
    outcomes: Sequence[_WheelTaskOutcome],
) -> tuple[dict[str, set[str]], set[str]]:
    per_task: dict[str, set[str]] = {}
    combined: set[str] = set()
    for outcome in outcomes:
        unchanged = _unchanged_world_strings_for_outcome(outcome)
        per_task[outcome.task.id] = unchanged
        combined.update(unchanged)
    return per_task, combined


def _run_python_wheel_c5(
    staged: _StagedPackage,
    all_tasks: Sequence[Task],
    outcomes: Sequence[_WheelTaskOutcome],
    world_tools: Sequence[ToolSpec],
    *,
    base_held_out_keys: frozenset[str] = frozenset(),
) -> tuple[CheckResult, int]:
    """Check C5 for ``python_wheel``: no held-out text in prompts, tool text, data, or first observations."""
    short_answers_seen: set[str] = set()
    outcome_by_id = {item.task.id: item for item in outcomes}
    per_task_unchanged, all_unchanged_world_strings = _collect_unchanged_world_strings(
        outcomes
    )

    def _collect_answers(values: Iterable[str]) -> list[str]:
        long_answers: list[str] = []
        for raw in values:
            cleaned = raw.strip()
            if not cleaned:
                continue
            if len(cleaned) < MIN_LEAK_ANSWER_LENGTH:
                short_answers_seen.add(cleaned)
            else:
                long_answers.append(cleaned)
        return list(dict.fromkeys(long_answers))

    # 1. Check tool definitions against all tasks' private answers and held-out keys.
    tool_texts: dict[str, str] = {}
    for spec in world_tools:
        tool_texts[f"tool:{spec.name}.description"] = spec.description
        tool_texts[f"tool:{spec.name}.parameters"] = json.dumps(
            spec.parameters, sort_keys=True, ensure_ascii=False
        )
        if spec.returns is not None:
            tool_texts[f"tool:{spec.name}.returns"] = json.dumps(
                spec.returns, sort_keys=True, ensure_ascii=False
            )

    held_out_keys = sorted(
        {task.id for task in all_tasks if task.split != TRAIN}
        | set(base_held_out_keys)
    )
    held_out_private_strings: list[str] = []
    all_private_strings: list[str] = []
    for task in all_tasks:
        strings = list(_iter_strings(task.private))
        all_private_strings.extend(strings)
        if task.split != TRAIN:
            held_out_private_strings.extend(strings)

    all_long_private = [
        candidate
        for candidate in _collect_answers(all_private_strings)
        if candidate not in all_unchanged_world_strings
    ]
    held_out_long_private = [
        candidate
        for candidate in _collect_answers(held_out_private_strings)
        if candidate not in all_unchanged_world_strings
    ]

    tool_scan = scan_texts_for_leaks(
        tool_texts,
        held_out_keys=held_out_keys,
        held_out_answers=all_long_private,
        min_answer_length=MIN_LEAK_ANSWER_LENGTH,
    )
    if tool_scan.hits:
        locs = ", ".join(sorted({hit.location for hit in tool_scan.hits}))
        return (
            CheckResult(
                CheckId.C5,
                CheckStatus.FAILED,
                "withheld_leak",
                f"Withheld answer leaked in tool specification: {locs}",
                not_checked=len(short_answers_seen),
            ),
            len(short_answers_seen),
        )

    # 2. Check cross-split leakage: held-out keys/answers in train prompts and train data.
    # For public_upstream benchmarks (e.g. olympiad math datasets with 1,000+ test answers),
    # coincidental mathematical terms like "Even integers" or "\(\frac{1+\sqrt{5}}{2}\)"
    # legitimately appear inside unrelated train problem statements. Always enforce held-out
    # task keys, withheld file absence, environment/tool answer absence, per-task private
    # isolation, and withheld grader code literals/shingles; scope only unrelated cross-split
    # answer substring matching on train surfaces to WITHHELD packages.
    cross_split_held_out_answers = (
        ()
        if staged.manifest.answer_exposure is AnswerExposure.PUBLIC_UPSTREAM
        else held_out_long_private
    )
    train_texts: dict[str, str] = {}
    for task in all_tasks:
        if task.split != TRAIN:
            continue
        train_texts[f"train[{task.id}].prompt"] = task.prompt
        train_texts[f"train[{task.id}].data"] = json.dumps(
            dict(task.data), sort_keys=True, ensure_ascii=False
        )
    if train_texts and (held_out_keys or cross_split_held_out_answers):
        cross_scan = scan_texts_for_leaks(
            train_texts,
            held_out_keys=held_out_keys,
            held_out_answers=cross_split_held_out_answers,
            min_answer_length=MIN_LEAK_ANSWER_LENGTH,
        )
        if cross_scan.hits:
            locs = ", ".join(sorted({hit.location for hit in cross_scan.hits}))
            return (
                CheckResult(
                    CheckId.C5,
                    CheckStatus.FAILED,
                    "withheld_leak",
                    f"Held-out task key or answer leaked into train surface: {locs}",
                    not_checked=len(short_answers_seen),
                ),
                len(short_answers_seen),
            )

    # 3. Check per-task leakage of task.private into task.data and first observations.
    for task in all_tasks:
        outcome = outcome_by_id.get(task.id)
        unchanged_world_strings = per_task_unchanged.get(task.id, set())

        # Inspect task.data for explicit answer keys or leaked private values.
        data_keyed = list(_iter_keyed_strings(task.data))
        task_private_long = _collect_answers(_iter_strings(task.private))
        private_needles_for_data = [
            candidate
            for candidate in task_private_long
            if candidate not in unchanged_world_strings
        ]

        for key_path, value in data_keyed:
            leaf_key = key_path.rsplit(".", 1)[-1].split("[", 1)[0].lower()
            cleaned = value.strip()
            if (
                leaf_key in _ANSWER_DATA_KEYS
                and len(cleaned) >= MIN_LEAK_ANSWER_LENGTH
                and cleaned in task_private_long
            ):
                return (
                    CheckResult(
                        CheckId.C5,
                        CheckStatus.FAILED,
                        "withheld_leak",
                        f"Private answer leaked in task.data[{key_path!r}] for task {task.id!r}",
                        not_checked=len(short_answers_seen),
                    ),
                    len(short_answers_seen),
                )

        if outcome is not None and private_needles_for_data:
            data_scan = scan_texts_for_leaks(
                {
                    f"task[{task.id}].data": json.dumps(
                        dict(task.data), sort_keys=True, ensure_ascii=False
                    )
                },
                held_out_answers=private_needles_for_data,
                min_answer_length=MIN_LEAK_ANSWER_LENGTH,
            )
            if data_scan.hits:
                return (
                    CheckResult(
                        CheckId.C5,
                        CheckStatus.FAILED,
                        "withheld_leak",
                        f"Private answer leaked into task.data for task {task.id!r}",
                        not_checked=len(short_answers_seen),
                    ),
                    len(short_answers_seen),
                )

        # Inspect first observations (initial world state, persona opening, events).
        if outcome is not None and outcome.first_observation_texts:
            if task.split != TRAIN:
                obs_needles = list(private_needles_for_data)
            else:
                obs_needles = list(
                    dict.fromkeys(
                        [*private_needles_for_data, *cross_split_held_out_answers]
                    )
                )
            obs_scan = scan_texts_for_leaks(
                outcome.first_observation_texts,
                held_out_keys=held_out_keys if task.split == TRAIN else (),
                held_out_answers=obs_needles,
                min_answer_length=MIN_LEAK_ANSWER_LENGTH,
            )
            if obs_scan.hits:
                locs = ", ".join(sorted({hit.location for hit in obs_scan.hits}))
                return (
                    CheckResult(
                        CheckId.C5,
                        CheckStatus.FAILED,
                        "withheld_leak",
                        f"Withheld answer leaked into first observation: {locs}",
                        not_checked=len(short_answers_seen),
                    ),
                    len(short_answers_seen),
                )

    # 4. Check withheld verifier/solution file literals and 8-word shingles against visible surfaces.
    grader_shingles, raw_grader_literals = _extract_non_task_withheld_grader_texts(staged)
    grader_long_literals = _collect_answers(raw_grader_literals)
    all_visible_texts: dict[str, str] = dict(tool_texts)
    for task in all_tasks:
        all_visible_texts[f"task[{task.id}].prompt"] = task.prompt
        all_visible_texts[f"task[{task.id}].data"] = json.dumps(
            dict(task.data), sort_keys=True, ensure_ascii=False
        )
        outcome = outcome_by_id.get(task.id)
        if outcome is not None:
            all_visible_texts.update(outcome.first_observation_texts)

    if grader_long_literals:
        grader_scan = scan_texts_for_leaks(
            all_visible_texts,
            held_out_answers=grader_long_literals,
            min_answer_length=MIN_LEAK_ANSWER_LENGTH,
        )
        if grader_scan.hits:
            locs = ", ".join(sorted({hit.location for hit in grader_scan.hits}))
            return (
                CheckResult(
                    CheckId.C5,
                    CheckStatus.FAILED,
                    "withheld_leak",
                    f"Withheld verifier/solution text leaked into visible surface: {locs}",
                    not_checked=len(short_answers_seen),
                ),
                len(short_answers_seen),
            )

    shingle_hit = _find_shingle_overlap(all_visible_texts, grader_shingles)
    if shingle_hit is not None:
        return (
            CheckResult(
                CheckId.C5,
                CheckStatus.FAILED,
                "withheld_leak",
                shingle_hit,
                not_checked=len(short_answers_seen),
            ),
            len(short_answers_seen),
        )

    observation_errors = [
        error for outcome in outcomes for error in outcome.observation_errors
    ]
    if observation_errors:
        summary = "; ".join(observation_errors[:5])
        if len(observation_errors) > 5:
            summary = f"{summary}; ... ({len(observation_errors)} total)"
        return (
            CheckResult(
                CheckId.C5,
                CheckStatus.UNMEASURED,
                "observation_collection_failed",
                f"Failed to collect first observations for leak check: {summary}",
                not_checked=len(short_answers_seen),
            ),
            len(short_answers_seen),
        )

    return (
        CheckResult(
            CheckId.C5,
            CheckStatus.PASSED,
            "",
            (
                f"No withheld text leaks found "
                f"({len(short_answers_seen)} short answer(s) under {MIN_LEAK_ANSWER_LENGTH} chars not checked)"
                if short_answers_seen
                else "No withheld text leaks found"
            ),
            not_checked=len(short_answers_seen),
        ),
        len(short_answers_seen),
    )


def _license_release_metadata(
    manifest: EnvPackageManifest,
    package_root: Path,
) -> dict[str, Any]:
    meta: dict[str, Any] = {"license_spdx": manifest.license.package}
    if manifest.license.data:
        meta["data_licenses"] = [
            entry.model_dump(mode="json") for entry in manifest.license.data
        ]
    notice_text = ""
    notice_field = manifest.license.notice
    if notice_field and notice_field.strip():
        cleaned = notice_field.strip()
        parts = PurePosixPath(cleaned).parts
        if (
            not cleaned.startswith("/")
            and "\\" not in cleaned
            and parts
            and ".." not in parts
            and cleaned != "."
        ):
            candidate = package_root / cleaned
            if candidate.is_file() and not candidate.is_symlink():
                notice_text = candidate.read_text(encoding="utf-8")
            else:
                notice_text = cleaned
        else:
            notice_text = cleaned
    else:
        default_notice = package_root / "NOTICE"
        if default_notice.is_file() and not default_notice.is_symlink():
            notice_text = default_notice.read_text(encoding="utf-8")
    if notice_text:
        meta["license_notice"] = notice_text
    return meta


def _seal_python_wheel_environment(
    *,
    manifest: EnvPackageManifest,
    package_digest: str,
    environment_files: Sequence[tuple[str, bytes]],
    world_tools: Sequence[ToolSpec],
    license_decision: LicenseDecision,
    package_root: Path,
    env_dir: Path,
) -> str:
    """Seal the world-safe environment release for a ``python_wheel`` package."""
    assert manifest.entrypoints is not None
    env_slug = _slug_name(manifest.package_name)
    env_dir.mkdir(parents=True, exist_ok=True)

    tools_payload = [spec.model_dump(mode="json") for spec in world_tools]
    (env_dir / TOOLS).write_text(
        json.dumps(tools_payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    policy_payload = Policy(rules=[]).model_dump(mode="json")
    (env_dir / POLICY).write_text(
        json.dumps(policy_payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    world_dir = env_dir / WORLD
    world_dir.mkdir(parents=True, exist_ok=True)
    world_entrypoints: dict[str, Any] = {
        "world": manifest.entrypoints.world,
        "tools": list(manifest.entrypoints.tools),
    }
    if manifest.entrypoints.events is not None:
        world_entrypoints["events"] = manifest.entrypoints.events
    if manifest.entrypoints.persona is not None:
        world_entrypoints["persona"] = manifest.entrypoints.persona

    world_config = {
        "entrypoints": world_entrypoints,
        "limits": manifest.limits.model_dump(mode="json"),
        "package_digest": package_digest,
        "package_name": manifest.name,
        "package_version": manifest.version,
        "world_runtime": ENV_PACKAGE_WORLD_RUNTIME,
    }
    (world_dir / "world_config.json").write_text(
        json.dumps(world_config, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    pkg_dest = world_dir / "package"
    for rel_path, content in sorted(environment_files):
        dest = pkg_dest / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content)

    env_manifest_raw: dict[str, Any] = {
        "schema_version": ENVIRONMENT_RELEASE_SCHEMA,
        "name": env_slug,
        "source": ENV_PACKAGE_SOURCE,
        "world_runtime": ENV_PACKAGE_WORLD_RUNTIME,
        "files": [
            record.model_dump() for record in list_files(env_dir, ENVIRONMENT_MANIFEST)
        ],
        "provenance": {
            "generator": "fi.alk.envkit.certify",
            "generator_version": "1",
            "derived_from": manifest.base.digest if manifest.base is not None else None,
        },
        "metadata": {
            "source": ENV_PACKAGE_SOURCE,
            "runtime_kind": RuntimeKind.ENV_PACKAGE_WORLD.value,
            "package_name": manifest.name,
            "package_version": manifest.version,
            "package_digest": package_digest,
            "domain": manifest.domain.value,
            "modalities": [item.value for item in manifest.modalities],
            "hosting": license_decision.hosting.value,
            "answer_exposure": manifest.answer_exposure.value,
            **_license_release_metadata(manifest, package_root),
        },
    }
    env_digest = _benchmark_release_digest(env_manifest_raw)
    env_manifest_raw["digest"] = env_digest
    (env_dir / ENVIRONMENT_MANIFEST).write_text(
        json.dumps(env_manifest_raw, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return env_digest


def _seal_python_wheel_releases(
    staged: _StagedPackage,
    *,
    all_tasks: Sequence[Task],
    outcomes: Sequence[_WheelTaskOutcome],
    world_tools: Sequence[ToolSpec],
    license_decision: LicenseDecision,
    sample: SampleSummary,
    reference_runs: int,
    target_root: Path,
    preserved_environment_dir: Path | None = None,
) -> _SealedReleaseDirs:
    """Seal deterministic environment, full suite, and train-only public suite releases."""
    manifest = staged.manifest
    assert manifest.entrypoints is not None
    env_dir = target_root / "environment"
    suite_dir = target_root / "suite"
    env_dir.mkdir(parents=True, exist_ok=True)
    suite_dir.mkdir(parents=True, exist_ok=True)

    # 1. Environment release: preserved base env or world-safe files only, ZERO withheld files.
    if preserved_environment_dir is not None:
        from . import hub as envkit_hub

        _copy_dir_no_symlinks(preserved_environment_dir, env_dir)
        verified_env = envkit_hub._verify_sealed_release_dir(
            env_dir,
            ENVIRONMENT_MANIFEST,
            expected_schema=ENVIRONMENT_RELEASE_SCHEMA,
            is_suite=False,
            exit_code=EXIT_BAD_INPUT,
        )
        env_digest = verified_env.digest
    else:
        env_digest = _seal_python_wheel_environment(
            manifest=manifest,
            package_digest=staged.package_digest,
            environment_files=[
                (decision.path, decision.source_path.read_bytes())
                for decision in staged.selection.environment_files
            ],
            world_tools=world_tools,
            license_decision=license_decision,
            package_root=staged.work_dir,
            env_dir=env_dir,
        )
    env_archive = target_root / ENVIRONMENT_RELEASE_ARCHIVE
    env_archive_sha = _archive_directory(env_dir, env_archive)

    # 2. Full suite release: all materialized tasks, verifier package, splits, and proofs.
    ordered_tasks = sorted(all_tasks, key=lambda item: (item.split, item.id))
    slug_map = _unique_task_slugs([item.id for item in ordered_tasks])
    outcome_by_id = {item.task.id: item for item in outcomes}

    suite_scenarios: list[dict[str, str]] = []
    suite_splits_map: dict[str, str] = {}
    split_counts: dict[str, int] = {}

    for task in ordered_tasks:
        slug = slug_map[task.id]
        scenario_dir = suite_dir / SCENARIOS / slug
        scenario_dir.mkdir(parents=True, exist_ok=True)
        (scenario_dir / "scenario.json").write_text(
            json.dumps(
                {
                    "id": task.id,
                    "scenario_key": task.id,
                    "task_id": task.id,
                    "split": task.split,
                    "prompt": task.prompt,
                    "data": dict(task.data),
                    "max_turns": task.max_turns,
                },
                indent=2,
                sort_keys=True,
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        verifier_task_path = suite_dir / "verifier" / "scenarios" / f"{slug}.json"
        verifier_task_path.parent.mkdir(parents=True, exist_ok=True)
        (verifier_task_path).write_text(
            json.dumps(
                {
                    "id": task.id,
                    "task_id": task.id,
                    "split": task.split,
                    "private": dict(task.private),
                },
                indent=2,
                sort_keys=True,
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        suite_scenarios.append(
            {"key": task.id, "path": f"{SCENARIOS}/{slug}", "origin": "base"}
        )
        suite_splits_map[task.id] = TRAIN if task.split == TRAIN else TEST
        split_counts[task.split] = split_counts.get(task.split, 0) + 1

    verifier_pkg_dest = suite_dir / "verifier" / "package"
    for decision in staged.selection.suite_files:
        dest = verifier_pkg_dest / decision.path
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(decision.source_path, dest)

    (suite_dir / SPLITS).write_bytes(dump_splits(suite_splits_map))
    full_personas = [
        {
            "scenario_key": task.id,
            "scenario_name": f"{manifest.title} · {task.id}",
            "name": manifest.title,
            "situation": (
                task.prompt[:500]
                if task.split == TRAIN and isinstance(task.prompt, str)
                else f"Held-out evaluation task ({task.id})"
                if task.split != TRAIN
                else f"Training task ({task.id})"
            ),
            "outcome": "Verified by sealed env_package verifier.",
        }
        for task in ordered_tasks
    ]
    (suite_dir / PROVISION).write_text(
        json.dumps({"personas": full_personas}, indent=2, sort_keys=True, ensure_ascii=False)
        + "\n",
        encoding="utf-8",
    )

    full_proof_scenarios = {
        item.task.id: {
            "nop_passed": item.nop_passed,
            "reference_runs": list(item.reference_runs),
            "verdict": item.verdict,
        }
        for item in sorted(outcomes, key=lambda entry: entry.task.id)
    }
    full_proofs = {
        "environment": env_digest,
        "source": ENV_PACKAGE_SOURCE,
        "world_runtime": ENV_PACKAGE_WORLD_RUNTIME,
        "parity_proof": {
            "engine": ENV_PACKAGE_PROOF_ENGINE,
            "fixture_digest": staged.package_digest,
            "parity_matched": True,
            "known_failure_matched": True,
            "checked_tasks": sample.checked,
            "total_tasks": sample.total,
            "reference_runs": reference_runs,
        },
        "scenarios": full_proof_scenarios,
    }
    (suite_dir / PROOFS).write_text(
        json.dumps(full_proofs, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    suite_manifest_raw: dict[str, Any] = {
        "schema_version": SUITE_RELEASE_SCHEMA,
        "name": _slug_name(manifest.package_name, suffix="_suite"),
        "source": ENV_PACKAGE_SOURCE,
        "world_runtime": ENV_PACKAGE_WORLD_RUNTIME,
        "environment": {"digest": env_digest},
        "parent": None,
        "scenarios": suite_scenarios,
        "files": [
            record.model_dump() for record in list_files(suite_dir, SUITE_MANIFEST)
        ],
        "provenance": {
            "generator": "fi.alk.envkit.certify",
            "generator_version": "1",
            "derived_from": manifest.base.digest if manifest.base is not None else None,
        },
        "metadata": {
            "source": ENV_PACKAGE_SOURCE,
            "runtime_kind": RuntimeKind.ENV_PACKAGE_WORLD.value,
            "package_name": manifest.name,
            "package_version": manifest.version,
            "package_digest": staged.package_digest,
            "data_source": "full",
            "task_count": len(ordered_tasks),
            "split_counts": split_counts,
            "sample": sample.to_dict(),
        },
    }
    suite_digest = _benchmark_release_digest(suite_manifest_raw)
    suite_manifest_raw["digest"] = suite_digest
    (suite_dir / SUITE_MANIFEST).write_text(
        json.dumps(suite_manifest_raw, indent=2, sort_keys=True, ensure_ascii=False)
        + "\n",
        encoding="utf-8",
    )
    suite_archive = target_root / SUITE_RELEASE_ARCHIVE
    suite_archive_sha = _archive_directory(suite_dir, suite_archive)

    # 3. Public suite release (train tasks only, derived_from=full_suite_digest, parent=None).
    train_tasks = [task for task in ordered_tasks if task.split == TRAIN]
    public_suite_dir: Path | None = None
    public_suite_digest: str | None = None
    public_suite_archive: Path | None = None
    public_suite_archive_sha: str | None = None

    if train_tasks:
        public_suite_dir = target_root / "public_suite"
        public_suite_dir.mkdir(parents=True, exist_ok=True)
        pub_scenarios: list[dict[str, str]] = []
        pub_splits_map: dict[str, str] = {}

        for task in train_tasks:
            slug = slug_map[task.id]
            scenario_dir = public_suite_dir / SCENARIOS / slug
            scenario_dir.mkdir(parents=True, exist_ok=True)
            (scenario_dir / "scenario.json").write_text(
                json.dumps(
                    {
                        "id": task.id,
                        "scenario_key": task.id,
                        "task_id": task.id,
                        "split": TRAIN,
                        "prompt": task.prompt,
                        "data": dict(task.data),
                        "max_turns": task.max_turns,
                    },
                    indent=2,
                    sort_keys=True,
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
            pub_scenarios.append(
                {"key": task.id, "path": f"{SCENARIOS}/{slug}", "origin": "base"}
            )
            pub_splits_map[task.id] = TRAIN

        (public_suite_dir / SPLITS).write_bytes(dump_splits(pub_splits_map))
        pub_personas = [
            {
                "scenario_key": task.id,
                "scenario_name": f"{manifest.title} · {task.id}",
                "name": manifest.title,
                "situation": (
                    task.prompt[:500]
                    if isinstance(task.prompt, str)
                    else f"Training task ({task.id})"
                ),
                "outcome": "Verified by sealed env_package verifier.",
            }
            for task in train_tasks
        ]
        (public_suite_dir / PROVISION).write_text(
            json.dumps({"personas": pub_personas}, indent=2, sort_keys=True, ensure_ascii=False)
            + "\n",
            encoding="utf-8",
        )

        pub_proof_scenarios = {
            task.id: {
                "nop_passed": outcome_by_id[task.id].nop_passed,
                "reference_runs": list(outcome_by_id[task.id].reference_runs),
                "verdict": outcome_by_id[task.id].verdict,
            }
            for task in train_tasks
            if task.id in outcome_by_id
        }
        pub_proofs = {
            "environment": env_digest,
            "source": ENV_PACKAGE_SOURCE,
            "world_runtime": ENV_PACKAGE_WORLD_RUNTIME,
            "parity_proof": {
                "engine": ENV_PACKAGE_PROOF_ENGINE,
                "fixture_digest": staged.package_digest,
                "parity_matched": True,
                "known_failure_matched": True,
                "checked_tasks": len(pub_proof_scenarios),
                "total_tasks": len(train_tasks),
                "reference_runs": reference_runs,
            },
            "scenarios": pub_proof_scenarios,
        }
        (public_suite_dir / PROOFS).write_text(
            json.dumps(pub_proofs, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

        pub_manifest_raw: dict[str, Any] = {
            "schema_version": SUITE_RELEASE_SCHEMA,
            "name": _slug_name(manifest.package_name, suffix="_suite_public"),
            "source": ENV_PACKAGE_SOURCE,
            "world_runtime": ENV_PACKAGE_WORLD_RUNTIME,
            "environment": {"digest": env_digest},
            "parent": None,
            "scenarios": pub_scenarios,
            "files": [
                record.model_dump()
                for record in list_files(public_suite_dir, SUITE_MANIFEST)
            ],
            "provenance": {
                "generator": "fi.alk.envkit.certify",
                "generator_version": "1",
                "derived_from": suite_digest,
            },
            "metadata": {
                "source": ENV_PACKAGE_SOURCE,
                "runtime_kind": RuntimeKind.ENV_PACKAGE_WORLD.value,
                "package_name": manifest.name,
                "package_version": manifest.version,
                "package_digest": staged.package_digest,
                "data_source": "full",
                "task_count": len(train_tasks),
                "split_counts": {TRAIN: len(train_tasks)},
            },
        }
        public_suite_digest = _benchmark_release_digest(pub_manifest_raw)
        pub_manifest_raw["digest"] = public_suite_digest
        (public_suite_dir / SUITE_MANIFEST).write_text(
            json.dumps(pub_manifest_raw, indent=2, sort_keys=True, ensure_ascii=False)
            + "\n",
            encoding="utf-8",
        )
        public_suite_archive = target_root / PUBLIC_SUITE_RELEASE_ARCHIVE
        public_suite_archive_sha = _archive_directory(
            public_suite_dir, public_suite_archive
        )

    return _SealedReleaseDirs(
        environment_dir=env_dir,
        environment_digest=env_digest,
        environment_archive=env_archive,
        environment_archive_sha256=env_archive_sha,
        suite_dir=suite_dir,
        suite_digest=suite_digest,
        suite_archive=suite_archive,
        suite_archive_sha256=suite_archive_sha,
        public_suite_dir=public_suite_dir,
        public_suite_digest=public_suite_digest,
        public_suite_archive=public_suite_archive,
        public_suite_archive_sha256=public_suite_archive_sha,
    )


def _check_withheld_absent(
    staged: _StagedPackage,
    *,
    environment_dir: Path | None,
    public_suite_dir: Path | None,
    held_out_keys: Sequence[str],
    held_out_answers: Sequence[str],
    public_suite_held_out_answers: Sequence[str] | None = None,
) -> CheckResult:
    """Check C4: no withheld file path or held-out key/answer in env archive or public suite."""
    withheld_paths = {decision.path for decision in staged.selection.withheld_files}

    if environment_dir is not None and environment_dir.is_dir():
        for file_path in sorted(environment_dir.rglob("*")):
            if not file_path.is_file():
                continue
            rel = file_path.relative_to(environment_dir).as_posix()
            stripped_rel = rel.removeprefix(f"{WORLD}/package/")
            if rel in withheld_paths or stripped_rel in withheld_paths:
                return CheckResult(
                    CheckId.C4,
                    CheckStatus.FAILED,
                    "withheld_file_present",
                    f"Withheld file {stripped_rel!r} present in environment archive",
                )
        env_scan = scan_directory_for_leaks(
            environment_dir,
            held_out_keys=held_out_keys,
            held_out_answers=held_out_answers,
            min_answer_length=MIN_LEAK_ANSWER_LENGTH,
        )
        if env_scan.hits:
            locs = ", ".join(sorted({hit.location for hit in env_scan.hits}))
            return CheckResult(
                CheckId.C4,
                CheckStatus.FAILED,
                "withheld_leak",
                f"Held-out material leaked into environment archive: {locs}",
            )

    if public_suite_dir is not None and public_suite_dir.is_dir():
        for file_path in sorted(public_suite_dir.rglob("*")):
            if not file_path.is_file():
                continue
            rel = file_path.relative_to(public_suite_dir).as_posix()
            if rel in withheld_paths:
                return CheckResult(
                    CheckId.C4,
                    CheckStatus.FAILED,
                    "withheld_file_present",
                    f"Withheld file {rel!r} present in public suite",
                )
        pub_answers = (
            held_out_answers
            if public_suite_held_out_answers is None
            else public_suite_held_out_answers
        )
        pub_scan = scan_directory_for_leaks(
            public_suite_dir,
            held_out_keys=held_out_keys,
            held_out_answers=pub_answers,
            min_answer_length=MIN_LEAK_ANSWER_LENGTH,
        )
        if pub_scan.hits:
            locs = ", ".join(sorted({hit.location for hit in pub_scan.hits}))
            return CheckResult(
                CheckId.C4,
                CheckStatus.FAILED,
                "withheld_leak",
                f"Held-out material leaked into public suite: {locs}",
            )

    # Also ensure selection never marked a withheld file as shipping to env or public suite.
    for decision in staged.selection.withheld_files:
        if decision.environment_archive or decision.public_suite or decision.preview:
            return CheckResult(
                CheckId.C4,
                CheckStatus.FAILED,
                "withheld_file_present",
                f"Withheld file {decision.path!r} selected for public output",
            )

    return CheckResult(
        CheckId.C4,
        CheckStatus.PASSED,
        "",
        f"{len(withheld_paths)} withheld file(s) absent from environment archive, public suite, and preview",
    )


def _certify_python_wheel(
    staged: _StagedPackage,
    *,
    license_decision: LicenseDecision,
    base_held_out_keys: frozenset[str],
    output_dir: Path | None,
    scratch: Path,
    hosted: bool,
    max_sample: int,
    reference_runs: int,
    environ: Mapping[str, str] | None,
    test_mode: bool,
    task_id: str | None,
    preserved_environment_dir: Path | None = None,
    world_files_override: Mapping[str, bytes] | None = None,
) -> CertificationResult:
    manifest = staged.manifest
    ctx = _RunContext(
        staged=staged,
        hosting=license_decision.hosting.value,
        output_dir=output_dir,
        environ=environ,
        test_mode=test_mode,
    )
    runtime_kind = RuntimeKind.ENV_PACKAGE_WORLD.value

    wheel_err_code, wheel_err_detail = _check_python_wheel_files(staged.selection)
    if wheel_err_code:
        return ctx.fail(
            CertificationStatus.REJECTED, EXIT_REJECTED, wheel_err_code, wheel_err_detail
        )

    effective_world_files = world_files_override
    if effective_world_files is None and preserved_environment_dir is not None:
        preserved_pkg_dir = preserved_environment_dir / WORLD / "package"
        if preserved_pkg_dir.is_dir():
            effective_world_files = {
                path.relative_to(preserved_pkg_dir).as_posix(): path.read_bytes()
                for path in sorted(preserved_pkg_dir.rglob("*"))
                if path.is_file() and not path.is_symlink()
            }

    try:
        if effective_world_files is not None:
            verifier_files = {
                decision.path: decision.source_path.read_bytes()
                for decision in staged.selection.suite_files
            }
            payload = PackagePayload(
                manifest=manifest,
                world_files=effective_world_files,
                verifier_files=verifier_files,
            )
        else:
            payload = PackagePayload.from_directory(staged.work_dir, manifest=manifest)
        host = PackageHost(payload, hosted=hosted, environ=environ)
    except IsolationError as exc:
        return ctx.fail(
            CertificationStatus.UNMEASURED,
            EXIT_UNMEASURED,
            "isolation_unavailable",
            str(exc),
        )
    except (PackageHostError, PackageError) as exc:
        return ctx.fail(
            CertificationStatus.BAD_INPUT, EXIT_BAD_INPUT, "package_invalid", str(exc)
        )

    with host:
        # C1: World child must load WITHOUT withheld files and expose valid tool schemas.
        world_tools: tuple[ToolSpec, ...] = ()
        try:
            with host.open_world() as world:
                declared_tools = world.tools
                served_tools = world.list_tools()
                if tuple(t.name for t in declared_tools) != tuple(t.name for t in served_tools):
                    c1 = CheckResult(
                        CheckId.C1,
                        CheckStatus.FAILED,
                        "tools_mismatch",
                        "Served tool list does not match declared world tools",
                    )
                    return ctx.fail(
                        CertificationStatus.REJECTED,
                        EXIT_REJECTED,
                        c1.code,
                        c1.detail,
                        checks=[c1],
                    )
                world_tools = declared_tools
        except IsolationError as exc:
            c1 = CheckResult(CheckId.C1, CheckStatus.UNMEASURED, "isolation_unavailable", str(exc))
            return ctx.fail(
                CertificationStatus.UNMEASURED,
                EXIT_UNMEASURED,
                "isolation_unavailable",
                str(exc),
                checks=[c1],
            )
        except ChildTimeoutError as exc:
            c1 = CheckResult(CheckId.C1, CheckStatus.UNMEASURED, "world_load_timeout", str(exc))
            return ctx.fail(
                CertificationStatus.UNMEASURED,
                EXIT_UNMEASURED,
                "world_load_timeout",
                str(exc),
                checks=[c1],
            )
        except PackageChildError as exc:
            if exc.code == "sandbox_violation" or host.sandbox_violations_detected:
                detail = _format_sandbox_violation_detail(
                    host.sandbox_violation_roles or ("world",),
                    host.sandbox_violations or (str(exc),),
                )
                c1 = CheckResult(CheckId.C1, CheckStatus.FAILED, "sandbox_violation", detail)
                return ctx.fail(
                    CertificationStatus.REJECTED,
                    EXIT_REJECTED,
                    "sandbox_violation",
                    detail,
                    checks=[c1],
                )
            code = (
                "world_imports_withheld"
                if exc.exception_type in {"ModuleNotFoundError", "ImportError", "FileNotFoundError"}
                else (exc.code or "world_load_failed")
            )
            c1 = CheckResult(CheckId.C1, CheckStatus.FAILED, code, str(exc))
            return ctx.fail(
                CertificationStatus.REJECTED, EXIT_REJECTED, code, str(exc), checks=[c1]
            )
        except PackageHostError as exc:
            c1 = CheckResult(CheckId.C1, CheckStatus.UNMEASURED, "isolation_unavailable", str(exc))
            return ctx.fail(
                CertificationStatus.UNMEASURED,
                EXIT_UNMEASURED,
                "isolation_unavailable",
                str(exc),
                checks=[c1],
            )

        if host.sandbox_violations_detected:
            detail = _format_sandbox_violation_detail(
                host.sandbox_violation_roles,
                host.sandbox_violations,
            )
            c1 = CheckResult(CheckId.C1, CheckStatus.FAILED, "sandbox_violation", detail)
            return ctx.fail(
                CertificationStatus.REJECTED,
                EXIT_REJECTED,
                "sandbox_violation",
                detail,
                checks=[c1],
            )

        if host.lingering_processes_detected:
            detail = (
                f"Isolated {', '.join(host.lingering_roles)} process left lingering "
                "descendant process(es) or timed out on close"
            )
            c1 = CheckResult(CheckId.C1, CheckStatus.FAILED, "lingering_process", detail)
            return ctx.fail(
                CertificationStatus.REJECTED,
                EXIT_REJECTED,
                "lingering_process",
                detail,
                checks=[c1],
            )

        c1 = CheckResult(
            CheckId.C1,
            CheckStatus.PASSED,
            "",
            f"World loaded without withheld files; {len(world_tools)} valid tool(s)",
        )

        # Load tasks from verifier child and evaluate C7 (splits).
        all_tasks: list[Task] = []
        c7_code = ""
        c7_detail = ""
        try:
            with host.open_verifier() as verifier:
                actual_splits = verifier.splits()
                expected_splits = {
                    "train": manifest.splits.train,
                    "test": manifest.splits.test,
                    "validation": manifest.splits.validation or 0,
                }
                total_actual = sum(actual_splits.values())
                if total_actual < 1 or total_actual > MAX_PACKAGE_TASKS:
                    c7_code = "split_count_invalid"
                    c7_detail = (
                        f"TaskSource returned {total_actual} tasks; expected 1..{MAX_PACKAGE_TASKS}"
                    )
                else:
                    for split_name in _VALID_SPLITS:
                        if actual_splits.get(split_name, 0) != expected_splits[split_name]:
                            c7_code = "splits_count_mismatch"
                            c7_detail = (
                                f"Split {split_name!r} count mismatch: manifest declares "
                                f"{expected_splits[split_name]}, TaskSource returned "
                                f"{actual_splits.get(split_name, 0)}"
                            )
                            break

                seen_ids: dict[str, str] = {}
                for split_name in _VALID_SPLITS:
                    count = actual_splits.get(split_name, 0)
                    for idx in range(count):
                        loaded_task = verifier.task(split_name, idx)
                        if loaded_task.split != split_name and not c7_code:
                            c7_code = "task_split_mismatch"
                            c7_detail = (
                                f"Task {loaded_task.id!r} fetched from split {split_name!r} "
                                f"declared split {loaded_task.split!r}"
                            )
                        if loaded_task.id in seen_ids and not c7_code:
                            c7_code = "splits_not_disjoint"
                            c7_detail = (
                                f"Duplicate task id {loaded_task.id!r} across splits "
                                f"{seen_ids[loaded_task.id]!r} and {split_name!r}"
                            )
                        seen_ids[loaded_task.id] = split_name
                        if (
                            split_name == TRAIN
                            and loaded_task.id in base_held_out_keys
                            and not c7_code
                        ):
                            c7_code = "fork_split_leak"
                            c7_detail = (
                                f"Base held-out task {loaded_task.id!r} cannot move into fork train split"
                            )
                        all_tasks.append(loaded_task)
        except IsolationError as exc:
            return ctx.fail(
                CertificationStatus.UNMEASURED,
                EXIT_UNMEASURED,
                "isolation_unavailable",
                str(exc),
                checks=[c1],
            )
        except ChildTimeoutError as exc:
            return ctx.fail(
                CertificationStatus.UNMEASURED,
                EXIT_UNMEASURED,
                "task_load_timeout",
                str(exc),
                checks=[c1],
            )
        except PackageChildError as exc:
            if exc.code == "sandbox_violation" or host.sandbox_violations_detected:
                detail = _format_sandbox_violation_detail(
                    host.sandbox_violation_roles or ("verifier",),
                    host.sandbox_violations or (str(exc),),
                )
                c7 = CheckResult(CheckId.C7, CheckStatus.FAILED, "sandbox_violation", detail)
                return ctx.fail(
                    CertificationStatus.REJECTED,
                    EXIT_REJECTED,
                    "sandbox_violation",
                    detail,
                    checks=[c1, c7],
                )
            c7 = CheckResult(CheckId.C7, CheckStatus.FAILED, "task_load_failed", str(exc))
            return ctx.fail(
                CertificationStatus.REJECTED,
                EXIT_REJECTED,
                "task_load_failed",
                str(exc),
                checks=[c1, c7],
            )
        except PackageHostError as exc:
            return ctx.fail(
                CertificationStatus.UNMEASURED,
                EXIT_UNMEASURED,
                "isolation_unavailable",
                str(exc),
                checks=[c1],
            )

        if host.sandbox_violations_detected:
            detail = _format_sandbox_violation_detail(
                host.sandbox_violation_roles,
                host.sandbox_violations,
            )
            c7 = CheckResult(CheckId.C7, CheckStatus.FAILED, "sandbox_violation", detail)
            return ctx.fail(
                CertificationStatus.REJECTED,
                EXIT_REJECTED,
                "sandbox_violation",
                detail,
                checks=[c1, c7],
            )

        if host.lingering_processes_detected:
            detail = (
                f"Isolated {', '.join(host.lingering_roles)} process left lingering "
                "descendant process(es) or timed out on close"
            )
            c7 = CheckResult(CheckId.C7, CheckStatus.FAILED, "lingering_process", detail)
            return ctx.fail(
                CertificationStatus.REJECTED,
                EXIT_REJECTED,
                "lingering_process",
                detail,
                checks=[c1, c7],
            )

        c7 = (
            CheckResult(CheckId.C7, CheckStatus.FAILED, c7_code, c7_detail)
            if c7_code
            else CheckResult(
                CheckId.C7,
                CheckStatus.PASSED,
                "",
                f"{len(all_tasks)} disjoint tasks matching declared splits",
            )
        )

        # Select tasks to run.
        if task_id is not None:
            matched = [item for item in all_tasks if item.id == task_id]
            if not matched:
                return ctx.fail(
                    CertificationStatus.BAD_INPUT,
                    EXIT_BAD_INPUT,
                    "task_not_found",
                    f"Task {task_id!r} not found in package",
                    checks=[c1],
                )
            sampled_tasks = matched
        else:
            unique_ordered_ids = list(dict.fromkeys(item.id for item in all_tasks))
            if test_mode:
                chosen_ids = set(unique_ordered_ids[:max_sample])
            else:
                chosen_ids = set(
                    sample_task_ids(
                        unique_ordered_ids,
                        digest=staged.package_digest,
                        max_sample=max_sample,
                    )
                )
            sampled_tasks = []
            seen_sample_ids: set[str] = set()
            for item in all_tasks:
                if item.id in chosen_ids and item.id not in seen_sample_ids:
                    seen_sample_ids.add(item.id)
                    sampled_tasks.append(item)

        sample_summary = SampleSummary(
            checked=len(sampled_tasks),
            total=len(all_tasks),
            seed=staged.package_digest,
        )

        # C2 and C3: Reference passes (N runs) and untouched/nop fails.
        has_persona = bool(manifest.entrypoints and manifest.entrypoints.persona)
        has_events = bool(manifest.entrypoints and manifest.entrypoints.events)
        outcomes, c2, c3, infra_code, infra_detail = _run_python_wheel_checks_c2_c3(
            host,
            sampled_tasks,
            reference_runs=reference_runs,
            has_persona=has_persona,
            has_events=has_events,
        )
        if infra_code is not None:
            return ctx.fail(
                CertificationStatus.UNMEASURED,
                EXIT_UNMEASURED,
                infra_code,
                infra_detail or "",
                checks=[c1, c2, c3],
                sample=sample_summary,
            )

        # C5: Leak check across prompts, tools, data, and first observations.
        c5, short_answers = _run_python_wheel_c5(
            staged,
            all_tasks,
            outcomes,
            world_tools,
            base_held_out_keys=base_held_out_keys,
        )

        _, all_unchanged_world_strings = _collect_unchanged_world_strings(outcomes)
        held_out_keys = sorted(
            {item.id for item in all_tasks if item.split != TRAIN}
            | set(base_held_out_keys)
        )
        held_out_answers = [
            cleaned
            for item in all_tasks
            if item.split != TRAIN
            for text in _iter_strings(item.private)
            if (cleaned := text.strip())
            and cleaned not in all_unchanged_world_strings
        ]

        if test_mode:
            c4 = _check_withheld_absent(
                staged,
                environment_dir=None,
                public_suite_dir=None,
                held_out_keys=held_out_keys,
                held_out_answers=held_out_answers,
            )
            return ctx.finalize(
                checks=(c1, c2, c3, c4, c5),
                sample=sample_summary,
                runtime_kind=runtime_kind,
                short_answers=short_answers,
                judge_only_tasks=0,
                preview=None,
                sealed=None,
            )

        # C8: Build and validate allowlisted preview.
        preview: EnvPreview | None = None
        per_task_tools = {
            item.task.id: item.active_tools for item in outcomes if item.active_tools
        }
        cross_split_answers: Sequence[str] = (
            ()
            if manifest.answer_exposure is AnswerExposure.PUBLIC_UPSTREAM
            else held_out_answers
        )
        try:
            preview = build_python_wheel_preview(
                [strip_task_private(item) for item in all_tasks],
                tools=[spec.name for spec in world_tools],
                per_task_tools=per_task_tools,
                modalities=manifest.modalities,
                category=manifest.domain.value,
                answer_exposure=manifest.answer_exposure,
                extra_held_out_keys=held_out_keys,
                extra_held_out_answers=cross_split_answers,
                min_answer_length=MIN_LEAK_ANSWER_LENGTH,
            )
            preview = validate_preview(
                preview,
                held_out_keys=held_out_keys,
                held_out_answers=cross_split_answers,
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

        # C6 + C4: Seal twice in two fresh directories and verify deterministic digests & reset.
        sealed_first = _seal_python_wheel_releases(
            staged,
            all_tasks=all_tasks,
            outcomes=outcomes,
            world_tools=world_tools,
            license_decision=license_decision,
            sample=sample_summary,
            reference_runs=reference_runs,
            target_root=scratch / "seal_1",
            preserved_environment_dir=preserved_environment_dir,
        )
        c4 = _check_withheld_absent(
            staged,
            environment_dir=sealed_first.environment_dir,
            public_suite_dir=sealed_first.public_suite_dir,
            held_out_keys=held_out_keys,
            held_out_answers=held_out_answers,
            public_suite_held_out_answers=cross_split_answers,
        )

        # Second independent pass: re-materialize tasks from a fresh verifier child and
        # re-check initial world state determinism on sampled tasks (catches clock-seeded reset).
        c6: CheckResult
        try:
            second_tasks: list[Task] = []
            with host.open_verifier() as second_verifier:
                second_splits = second_verifier.splits()
                for split_name in _VALID_SPLITS:
                    for idx in range(second_splits.get(split_name, 0)):
                        second_tasks.append(second_verifier.task(split_name, idx))

            world_nondet_task: str | None = None
            state_checks = [
                item
                for item in outcomes[: min(5, len(outcomes))]
                if item.initial_state is not None
            ]
            if state_checks:
                with host.open_world() as check_world:
                    for item in state_checks:
                        check_world.reset(item.task, seed=0)
                        second_state = check_world.state()
                        if second_state != item.initial_state:
                            world_nondet_task = item.task.id
                            break

            sealed_second = _seal_python_wheel_releases(
                staged,
                all_tasks=second_tasks,
                outcomes=outcomes,
                world_tools=world_tools,
                license_decision=license_decision,
                sample=sample_summary,
                reference_runs=reference_runs,
                target_root=scratch / "seal_2",
                preserved_environment_dir=preserved_environment_dir,
            )
            digests_equal = (
                sealed_first.environment_digest == sealed_second.environment_digest
                and sealed_first.environment_archive_sha256
                == sealed_second.environment_archive_sha256
                and sealed_first.suite_digest == sealed_second.suite_digest
                and sealed_first.suite_archive_sha256 == sealed_second.suite_archive_sha256
                and sealed_first.public_suite_digest == sealed_second.public_suite_digest
                and sealed_first.public_suite_archive_sha256
                == sealed_second.public_suite_archive_sha256
            )
            if host.sandbox_violations_detected:
                c6 = CheckResult(
                    CheckId.C6,
                    CheckStatus.FAILED,
                    "sandbox_violation",
                    _format_sandbox_violation_detail(
                        host.sandbox_violation_roles,
                        host.sandbox_violations,
                    ),
                )
            elif host.lingering_processes_detected:
                c6 = CheckResult(
                    CheckId.C6,
                    CheckStatus.FAILED,
                    "lingering_process",
                    f"Isolated {', '.join(host.lingering_roles)} process left lingering "
                    "descendant process(es) or timed out on close",
                )
            elif world_nondet_task is not None:
                c6 = CheckResult(
                    CheckId.C6,
                    CheckStatus.FAILED,
                    "digest_changed",
                    f"World.reset(task={world_nondet_task!r}, seed=0) produced different initial state across runs",
                )
            elif not digests_equal:
                c6 = CheckResult(
                    CheckId.C6,
                    CheckStatus.FAILED,
                    "digest_changed",
                    "Sealing twice produced different release digests",
                )
            else:
                c6 = CheckResult(
                    CheckId.C6,
                    CheckStatus.PASSED,
                    "",
                    "Sealing twice produced identical environment, suite, and public suite digests",
                )
        except (IsolationError, ChildTimeoutError, PackageHostError) as exc:
            c6 = CheckResult(CheckId.C6, CheckStatus.UNMEASURED, "reseal_unmeasured", str(exc))

    return ctx.finalize(
        checks=(c1, c2, c3, c4, c5, c6, c7, c8),
        sample=sample_summary,
        runtime_kind=runtime_kind,
        short_answers=short_answers,
        judge_only_tasks=0,
        preview=preview,
        sealed=sealed_first,
    )


def _seal_release_pair_once(
    release_root: Path,
    *,
    manifest: EnvPackageManifest,
    package_digest: str,
    target_root: Path,
    postgres_dsn: str | None,
    preserve_environment: bool = False,
    package_root: Path | None = None,
) -> tuple[_SealedReleaseDirs | None, str, str, int]:
    """Build/reseal environment, full suite, and public suite for a ``release_pair`` package."""
    env_dest = target_root / "environment"
    suite_dest = target_root / "suite"
    pub_dest = target_root / "public_suite"

    is_designed_source = (
        not preserve_environment
        and (release_root / designed.SPEC).is_file()
        and (release_root / designed.SUITE).is_dir()
    )
    has_sealed_env = (release_root / "environment" / ENVIRONMENT_MANIFEST).is_file()
    has_suite_dir = (release_root / "suite").is_dir()
    is_presealed = has_sealed_env and (release_root / "suite" / SUITE_MANIFEST).is_file()
    is_env_sealed_suite_unsealed = has_sealed_env and has_suite_dir and not is_presealed

    if not is_designed_source and not is_presealed and not is_env_sealed_suite_unsealed:
        return (
            None,
            "release_pair_invalid",
            f"Release root {release_root} must contain either designed source "
            f"(environment.json + suite/) or environment/release.json + suite/",
            EXIT_BAD_INPUT,
        )

    pkg_metadata = {
        "source": ENV_PACKAGE_SOURCE,
        "package_name": manifest.name,
        "package_version": manifest.version,
        "package_digest": package_digest,
    }
    env_metadata = {
        **pkg_metadata,
        **_license_release_metadata(manifest, package_root or release_root),
    }

    try:
        if is_designed_source:
            designed.build_environment(release_root, env_dest)
            built_env = load_environment_release(env_dest)
            env_release = seal_environment_release(
                env_dest,
                name=built_env.name,
                derived_from=built_env.provenance.derived_from,
                metadata={**built_env.metadata, **env_metadata},
            )
            suite_src = release_root / designed.SUITE
            shutil.copytree(
                suite_src,
                suite_dest,
                ignore=shutil.ignore_patterns(designed.POLICY_PROFILE, "__pycache__"),
            )
            policy_profile_path = suite_src / designed.POLICY_PROFILE
            policy_profile = (
                json.loads(policy_profile_path.read_text(encoding="utf-8"))
                if policy_profile_path.is_file()
                else {}
            )
            suite_release = seal_suite_release(
                suite_dest,
                name=f"{built_env.name}_base",
                environment_root=env_dest,
                policy_profile=policy_profile,
                derived_from=manifest.base.digest if manifest.base else None,
                metadata=pkg_metadata,
                postgres_dsn=postgres_dsn,
            )
        else:
            env_src = release_root / "environment"
            suite_src = release_root / "suite"
            raw_env = json.loads(
                (env_src / ENVIRONMENT_MANIFEST).read_text(encoding="utf-8")
            )
            raw_handlers = raw_env.get("handlers") if isinstance(raw_env, Mapping) else {}
            if raw_env.get("source") is not None or any(
                isinstance(entry, Mapping)
                and entry.get("mode") == HandlerMode.CUSTOMER_SOURCE.value
                for entry in (raw_handlers or {}).values()
            ):
                return (
                    None,
                    "package_contains_agent",
                    "Release pair cannot include customer_source handlers or agent source references",
                    EXIT_REJECTED,
                )

            loaded_env = load_environment_release(env_src)
            _copy_dir_no_symlinks(env_src, env_dest)
            if preserve_environment or loaded_env.extends is not None:
                env_release = load_environment_release(env_dest)
            else:
                (env_dest / ENVIRONMENT_MANIFEST).unlink(missing_ok=True)
                env_release = seal_environment_release(
                    env_dest,
                    name=loaded_env.name,
                    derived_from=loaded_env.provenance.derived_from,
                    metadata={**loaded_env.metadata, **env_metadata},
                )

            _copy_dir_no_symlinks(suite_src, suite_dest)
            if is_presealed:
                raw_suite = json.loads(
                    (suite_src / SUITE_MANIFEST).read_text(encoding="utf-8")
                )
                for generated_name in (SUITE_MANIFEST, PROOFS, PROVISION):
                    (suite_dest / generated_name).unlink(missing_ok=True)
                raw_profile = raw_suite.get("policy_profile") or {}
                profile = PolicyProfile.model_validate(raw_profile)
                raw_scenarios = raw_suite.get("scenarios") or []
                scenarios = [
                    SuiteScenario.model_validate(entry) for entry in raw_scenarios
                ] or None
                existing_suite_meta = (
                    dict(raw_suite.get("metadata") or {})
                    if isinstance(raw_suite.get("metadata"), Mapping)
                    else {}
                )
                suite_name = str(raw_suite.get("name") or f"{loaded_env.name}_base")
                derived_from = (
                    (raw_suite.get("provenance") or {}).get("derived_from")
                    if isinstance(raw_suite.get("provenance"), Mapping)
                    else None
                )
                suite_release = seal_suite_release(
                    suite_dest,
                    name=suite_name,
                    environment_root=env_dest,
                    scenarios=scenarios,
                    policy_profile=profile,
                    derived_from=derived_from
                    or (manifest.base.digest if manifest.base else None),
                    metadata={**existing_suite_meta, **pkg_metadata},
                    postgres_dsn=postgres_dsn,
                )
            else:
                for generated_name in (SUITE_MANIFEST, PROOFS, PROVISION):
                    (suite_dest / generated_name).unlink(missing_ok=True)
                profile_path = suite_dest / designed.POLICY_PROFILE
                raw_profile = (
                    json.loads(profile_path.read_text(encoding="utf-8"))
                    if profile_path.is_file()
                    else {}
                )
                profile_path.unlink(missing_ok=True)
                suite_release = seal_suite_release(
                    suite_dest,
                    name=_slug_name(manifest.package_name, suffix="_base"),
                    environment_root=env_dest,
                    policy_profile=PolicyProfile.model_validate(raw_profile),
                    derived_from=manifest.base.digest if manifest.base else None,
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

    # Seal train-only public suite if any train tasks exist.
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


def _certify_release_pair(
    staged: _StagedPackage,
    *,
    license_decision: LicenseDecision,
    base_held_out_keys: frozenset[str],
    output_dir: Path | None,
    scratch: Path,
    hosted: bool,
    max_sample: int,
    reference_runs: int,
    postgres_dsn: str | None,
    environ: Mapping[str, str] | None,
    test_mode: bool,
    task_id: str | None,
    preserve_environment: bool = False,
) -> CertificationResult:
    manifest = staged.manifest
    assert manifest.release is not None
    ctx = _RunContext(
        staged=staged,
        hosting=license_decision.hosting.value,
        output_dir=output_dir,
        environ=environ,
        test_mode=test_mode,
    )
    runtime_kind = RuntimeKind.SEALED_RELEASE.value

    try:
        isolation_mode = resolve_isolation_mode(hosted=hosted, environ=environ)
    except IsolationError as exc:
        return ctx.fail(
            CertificationStatus.UNMEASURED,
            EXIT_UNMEASURED,
            "isolation_unavailable",
            str(exc),
        )

    release_root = staged.work_dir / manifest.release.root
    with scoped_handler_isolation(isolation_mode):
        sealed_first, err_code, err_detail, err_exit = _seal_release_pair_once(
            release_root,
            manifest=manifest,
            package_digest=staged.package_digest,
            target_root=scratch / "rp_seal_1",
            postgres_dsn=postgres_dsn,
            preserve_environment=preserve_environment,
            package_root=staged.work_dir,
        )
        if sealed_first is None:
            if err_exit == EXIT_UNMEASURED:
                unmeasured_code = err_code or "isolation_unavailable"
                return ctx.fail(
                    CertificationStatus.UNMEASURED,
                    EXIT_UNMEASURED,
                    unmeasured_code,
                    err_detail,
                    checks=[
                        CheckResult(
                            CheckId.C1,
                            CheckStatus.UNMEASURED,
                            unmeasured_code,
                            err_detail,
                        )
                    ],
                )
            err_status = (
                CertificationStatus.BAD_INPUT
                if err_exit == EXIT_BAD_INPUT
                else CertificationStatus.REJECTED
            )
            c1_check = (
                [CheckResult(CheckId.C1, CheckStatus.FAILED, err_code, err_detail)]
                if err_exit == EXIT_REJECTED
                else []
            )
            return ctx.fail(err_status, err_exit, err_code, err_detail, checks=c1_check)

        # C1: Validate sealed environment, suite, and tool schemas.
        try:
            env_release = load_environment_release(sealed_first.environment_dir)
            suite_release = load_suite_release(sealed_first.suite_dir)
            env_tools = load_tools(sealed_first.environment_dir)
        except ReleaseError as exc:
            c1 = CheckResult(CheckId.C1, CheckStatus.FAILED, exc.code, exc.detail)
            return ctx.fail(
                CertificationStatus.REJECTED,
                EXIT_REJECTED,
                exc.code,
                exc.detail,
                checks=[c1],
            )

        c1 = CheckResult(
            CheckId.C1,
            CheckStatus.PASSED,
            "",
            f"Environment release validated ({len(env_tools)} tool(s))",
        )

        # C7: Splits disjoint and matching declared counts.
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
                c7_detail = (
                    f"Tasks missing split assignment: {', '.join(missing_splits[:5])}"
                )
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
                    key in base_held_out_keys and split_name == TRAIN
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

        # Select sample (all up to max_sample, else deterministic sample from package digest).
        if task_id is not None:
            if task_id not in scenario_keys:
                return ctx.fail(
                    CertificationStatus.BAD_INPUT,
                    EXIT_BAD_INPUT,
                    "task_not_found",
                    f"Task {task_id!r} not found in suite",
                    checks=[c1],
                )
            sampled_keys = (task_id,)
        elif test_mode:
            sampled_keys = tuple(scenario_keys[:max_sample])
        else:
            sampled_keys = sample_task_ids(
                scenario_keys, digest=staged.package_digest, max_sample=max_sample
            )

        sample_summary = SampleSummary(
            checked=len(sampled_keys),
            total=len(scenario_keys),
            seed=staged.package_digest,
        )
        roster = {key: split_map.get(key, TRAIN) for key in sampled_keys}

        # C2 & C3: Delegate directly to gates.gate_world with all model callers disabled.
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
            c2 = CheckResult(
                CheckId.C2, CheckStatus.UNMEASURED, "isolation_unavailable", str(exc)
            )
            c3 = CheckResult(
                CheckId.C3, CheckStatus.UNMEASURED, "isolation_unavailable", str(exc)
            )
            return ctx.fail(
                CertificationStatus.UNMEASURED,
                EXIT_UNMEASURED,
                "isolation_unavailable",
                str(exc),
                checks=[c1, c2, c3],
                sample=sample_summary,
            )
        except ReleaseError as exc:
            c2 = CheckResult(CheckId.C2, CheckStatus.FAILED, exc.code, exc.detail)
            c3 = CheckResult(CheckId.C3, CheckStatus.FAILED, exc.code, exc.detail)
            return ctx.fail(
                CertificationStatus.REJECTED,
                EXIT_REJECTED,
                exc.code,
                exc.detail,
                checks=[c1, c2, c3],
                sample=sample_summary,
            )
        except Exception as exc:
            c2 = CheckResult(
                CheckId.C2, CheckStatus.UNMEASURED, "gate_unavailable", str(exc)
            )
            c3 = CheckResult(
                CheckId.C3, CheckStatus.UNMEASURED, "gate_unavailable", str(exc)
            )
            return ctx.fail(
                CertificationStatus.UNMEASURED,
                EXIT_UNMEASURED,
                "gate_unavailable",
                str(exc),
                checks=[c1, c2, c3],
                sample=sample_summary,
            )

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
            first_vacuous = vacuous_tasks[0]
            c3 = CheckResult(
                CheckId.C3,
                CheckStatus.FAILED,
                first_vacuous.verdict,
                f"Baseline passed unexpectedly on {len(vacuous_tasks)} task(s) (e.g. {first_vacuous.task})",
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
            first_bad = ref_bad_tasks[0]
            c2 = CheckResult(
                CheckId.C2,
                CheckStatus.FAILED,
                first_bad.verdict,
                f"{first_bad.verdict} on {len(ref_bad_tasks)} task(s) (e.g. {first_bad.task})",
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
                f"{len(ok_tasks)} settled task(s), {reference_runs} run(s) each"
                + (
                    f" ({len(judge_only)} judge-only task(s) not checked)"
                    if judge_only
                    else ""
                ),
                not_checked=len(judge_only),
            )

        # C5: leaks.py token matcher over sampled scenarios + tool text + held-out answer check.
        catalogue = load_catalogue(sealed_first.suite_dir)
        world_root = sealed_first.environment_dir / WORLD
        held_out_keys = sorted(
            {key for key, split_name in split_map.items() if split_name != TRAIN}
            | set(base_held_out_keys)
        )
        held_out_entries = [
            entry
            for entry in suite_release.scenarios
            if split_map.get(entry.key) != TRAIN
        ]
        try:
            world = restore(world_root)
            try:
                world_state = world.state()
            finally:
                world.close()
            world_index = TextIndex.from_world_state(world_state)
            contract = AgentContract(agent=suite_release.name, modality="chat")
            actors_path = sealed_first.suite_dir / "actors.json"
            actors = []
            if actors_path.is_file():
                raw_actors = json.loads(actors_path.read_text(encoding="utf-8"))
                if isinstance(raw_actors, Mapping) and isinstance(
                    raw_actors.get("actors"), list
                ):
                    actors = raw_actors["actors"]

            scenario_leak_hits: list[str] = []
            train_prompt_texts: dict[str, str] = {}
            entry_by_key = {entry.key: entry for entry in suite_release.scenarios}
            for key in sampled_keys:
                entry = entry_by_key[key]
                scenario = read_folder(sealed_first.suite_dir, Path(entry.path).name)
                if scenario is None:
                    continue
                if split_map.get(key) == TRAIN:
                    opening = (
                        scenario.persona.initial_message
                        if scenario.persona is not None
                        else ""
                    )
                    train_prompt_texts[f"train[{key}].instruction"] = (
                        f"{scenario.instruction or ''}\n{opening or ''}"
                    )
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
        except handler_host.HandlerHostError as exc:
            c5 = CheckResult(
                CheckId.C5, CheckStatus.UNMEASURED, "isolation_unavailable", str(exc)
            )
            return ctx.fail(
                CertificationStatus.UNMEASURED,
                EXIT_UNMEASURED,
                "isolation_unavailable",
                str(exc),
                checks=[c1, c2, c3, c5],
                sample=sample_summary,
            )

        held_out_answers = [
            answer
            for answer in extracted_answers
            if len(answer) >= MIN_LEAK_ANSWER_LENGTH
        ]
        short_answers = sum(
            1
            for answer in extracted_answers
            if len(answer) < MIN_LEAK_ANSWER_LENGTH
        )

        scan_surface = {
            **{
                f"tool:{tool.name}": f"{tool.description}\n{json.dumps(tool.parameters, sort_keys=True)}"
                for tool in env_tools
            },
            **train_prompt_texts,
        }
        tool_scan = scan_texts_for_leaks(
            scan_surface,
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

        if test_mode:
            return ctx.finalize(
                checks=(c1, c2, c3, c4, c5),
                sample=sample_summary,
                runtime_kind=runtime_kind,
                short_answers=short_answers,
                judge_only_tasks=len(judge_only),
                preview=None,
                sealed=None,
            )

        # C8: Build and validate allowlisted preview via views.build_release_pair_preview.
        preview: EnvPreview | None = None
        try:
            preview = build_release_pair_preview(
                sealed_first.environment_dir,
                sealed_first.suite_dir,
                answer_exposure=manifest.answer_exposure,
                modalities=manifest.modalities,
                extra_held_out_keys=sorted(base_held_out_keys),
                min_answer_length=MIN_LEAK_ANSWER_LENGTH,
            )
            c8 = CheckResult(
                CheckId.C8,
                CheckStatus.PASSED,
                "",
                f"Allowlisted preview validated ({len(preview['tasks'])} train task card(s))",
            )
        except handler_host.HandlerHostError as exc:
            c8 = CheckResult(
                CheckId.C8, CheckStatus.UNMEASURED, "isolation_unavailable", str(exc)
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
            c8 = CheckResult(
                CheckId.C8, CheckStatus.FAILED, "preview_invalid", str(exc)
            )

        # C6: Reseal into a second fresh directory and verify identical digests & archives.
        sealed_second, err_code_2, err_detail_2, err_exit_2 = _seal_release_pair_once(
            release_root,
            manifest=manifest,
            package_digest=staged.package_digest,
            target_root=scratch / "rp_seal_2",
            postgres_dsn=postgres_dsn,
            preserve_environment=preserve_environment,
            package_root=staged.work_dir,
        )
        if sealed_second is None:
            c6 = CheckResult(
                CheckId.C6,
                CheckStatus.UNMEASURED
                if err_exit_2 == EXIT_UNMEASURED
                else CheckStatus.FAILED,
                err_code_2
                or (
                    "isolation_unavailable"
                    if err_exit_2 == EXIT_UNMEASURED
                    else "reseal_failed"
                ),
                err_detail_2 or "Second seal pass failed",
            )
        elif (
            sealed_first.environment_digest == sealed_second.environment_digest
            and sealed_first.environment_archive_sha256
            == sealed_second.environment_archive_sha256
            and sealed_first.suite_digest == sealed_second.suite_digest
            and sealed_first.suite_archive_sha256
            == sealed_second.suite_archive_sha256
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

    return ctx.finalize(
        checks=(c1, c2, c3, c4, c5, c6, c7, c8),
        sample=sample_summary,
        runtime_kind=runtime_kind,
        short_answers=short_answers,
        judge_only_tasks=len(judge_only),
        preview=preview,
        sealed=sealed_first,
    )


def _check_bundle_v2_withheld_absent(
    staged: _StagedPackage,
    bundle_out: Path,
) -> CheckResult:
    """Check C4 for ``bundle_v2``: no withheld package file survives into the sealed bundle."""
    manifest = staged.manifest
    assert manifest.bundle is not None
    bundle_root_rel = manifest.bundle.root.strip("/")
    withheld_candidates: set[str] = set()
    for decision in staged.selection.withheld_files:
        if decision.environment_archive or decision.public_suite or decision.preview:
            return CheckResult(
                CheckId.C4,
                CheckStatus.FAILED,
                "withheld_file_present",
                f"Withheld file {decision.path!r} selected for public output",
            )
        withheld_candidates.add(decision.path)
        if bundle_root_rel and bundle_root_rel != ".":
            prefix = f"{bundle_root_rel}/"
            if decision.path.startswith(prefix):
                trimmed = decision.path.removeprefix(prefix)
                if trimmed:
                    withheld_candidates.add(trimmed)
        if decision.path.startswith("source/"):
            trimmed_source = decision.path.removeprefix("source/")
            if trimmed_source:
                withheld_candidates.add(trimmed_source)

    if withheld_candidates and bundle_out.is_dir():
        for file_path in sorted(bundle_out.rglob("*")):
            if not file_path.is_file():
                continue
            rel = file_path.relative_to(bundle_out).as_posix()
            stripped_source = rel.removeprefix("source/")
            if rel in withheld_candidates or stripped_source in withheld_candidates:
                return CheckResult(
                    CheckId.C4,
                    CheckStatus.FAILED,
                    "withheld_file_present",
                    f"Withheld file {rel!r} present in sealed bundle",
                )

    return CheckResult(
        CheckId.C4,
        CheckStatus.PASSED,
        "",
        f"{len(staged.selection.withheld_files)} withheld file(s) absent from sealed bundle",
    )


def _measured_bundle_v2_scenario_count(
    staging_bundle_out: Path,
    job_path: Path,
    *,
    manifest_filename: str,
    initial_job_bytes: bytes | None,
) -> int | None:
    scenarios_dir = staging_bundle_out / "scenarios"
    if scenarios_dir.is_dir():
        return sum(
            1
            for entry in scenarios_dir.iterdir()
            if entry.is_dir() and not entry.is_symlink()
        )

    bundle_manifest_path = staging_bundle_out / manifest_filename
    if bundle_manifest_path.is_file():
        try:
            raw_bundle = json.loads(bundle_manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw_bundle = None
        if isinstance(raw_bundle, Mapping):
            files = raw_bundle.get("files")
            if isinstance(files, list):
                scenario_folders = {
                    parts[1]
                    for entry in files
                    if isinstance(entry, Mapping)
                    and isinstance(entry.get("path"), str)
                    and len(parts := PurePosixPath(entry["path"]).parts) >= 3
                    and parts[0] == "scenarios"
                    and parts[-1] == "scenario.json"
                }
                if scenario_folders:
                    return len(scenario_folders)

    if job_path.is_file():
        try:
            current_bytes = job_path.read_bytes()
        except OSError:
            current_bytes = None
        if current_bytes is not None and (
            initial_job_bytes is None or current_bytes != initial_job_bytes
        ):
            try:
                job_doc = json.loads(current_bytes.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                job_doc = None
            if isinstance(job_doc, Mapping):
                raw_count = job_doc.get("scenario_count")
                if (
                    isinstance(raw_count, int)
                    and not isinstance(raw_count, bool)
                    and raw_count > 0
                ):
                    return raw_count

    return None


def _certify_bundle_v2(
    staged: _StagedPackage,
    *,
    license_decision: LicenseDecision,
    output_dir: Path | None,
    scratch: Path,
    hosted: bool,
    environ: Mapping[str, str] | None,
    test_mode: bool,
    bundle_certifier: Callable[[list[str]], int] | None,
) -> CertificationResult:
    """Delegate ``bundle_v2`` certification directly to the existing certify-only path."""
    from fi.alk.harness import authoring_entrypoint, authoring_runtime_validation, outbound
    from fi.alk.harness.authoring_runtime_validation import RuntimeValidationError
    from fi.alk.harness.bundle_v2 import BUNDLE_V2_MANIFEST, load_bundle_v2
    from fi.alk.harness.input_requests import AwaitingInput, EXIT_AWAITING_INPUT
    from fi.alk.harness.job import (
        AgentConnection,
        ExecutionMode,
        HarnessJob,
        RepositorySource,
        SourceKind,
    )
    from fi.alk.harness.local_certified_runtime import local_runtime_requirements

    manifest = staged.manifest
    assert manifest.bundle is not None
    hosting = license_decision.hosting.value
    answer_exposure = manifest.answer_exposure.value
    runtime_kind = RuntimeKind.PROCESS_BUNDLE.value

    bundle_root = staged.work_dir / manifest.bundle.root
    if not bundle_root.is_dir():
        return _error_result(
            status=CertificationStatus.BAD_INPUT,
            exit_code=EXIT_BAD_INPUT,
            error_code="bundle_root_missing",
            error_detail=f"Bundle directory not found: {manifest.bundle.root!r}",
            manifest=manifest,
            package_digest=staged.package_digest,
            hosting=hosting,
            output_dir=output_dir,
            environ=environ,
            write_output=not test_mode,
        )

    isolation_mode: IsolationMode | None = None
    if bundle_certifier is None:
        try:
            isolation_mode = resolve_isolation_mode(hosted=hosted, environ=environ)
        except IsolationError as exc:
            return _error_result(
                status=CertificationStatus.UNMEASURED,
                exit_code=EXIT_UNMEASURED,
                error_code="isolation_unavailable",
                error_detail=str(exc),
                manifest=manifest,
                package_digest=staged.package_digest,
                hosting=hosting,
                output_dir=output_dir,
                environ=environ,
                write_output=not test_mode,
            )

    hosted_secrets_path = Path("/run/futureagi/secrets.json")
    hosted_capabilities_path = Path(outbound.CAPABILITIES_PATH)
    use_local_runtime = (
        bundle_certifier is None
        and not hosted
        and not (hosted_secrets_path.is_file() and hosted_capabilities_path.is_file())
    )

    with tempfile.TemporaryDirectory(prefix="alk-bundle-v2-") as bundle_work_str:
        bundle_work = Path(bundle_work_str)
        if use_local_runtime:
            # Local ProcessRuntimeProvider child processes drop to svc-* users and need
            # search permission on the workspace parent; local secrets stay mode 0600 inside scratch.
            bundle_work.chmod(0o755)
        staging_authoring = bundle_work / "bundle_authoring"
        staging_bundle_out = bundle_work / "bundle_out"
        shutil.copytree(bundle_root, staging_authoring)

        raw_source_dir = staged.work_dir / "source"
        if not raw_source_dir.is_dir():
            raw_source_dir = bundle_root / "source"
        if not raw_source_dir.is_dir():
            source_dir = staging_authoring
        elif use_local_runtime:
            source_dir = bundle_work / "source"
            shutil.copytree(raw_source_dir, source_dir)
        else:
            source_dir = raw_source_dir

        job_path = bundle_work / "certify_job.json"
        existing_job = staging_authoring / "job.json"
        if not existing_job.is_file():
            existing_job = staged.work_dir / "job.json"
        initial_job_bytes: bytes | None = None
        if existing_job.is_file():
            shutil.copyfile(existing_job, job_path)
        else:
            total_tasks = (
                manifest.splits.train
                + manifest.splits.test
                + (manifest.splits.validation or 0)
            )
            job_metadata: dict[str, Any] = {
                "generic_harness_v1": True,
                "source": ENV_PACKAGE_SOURCE,
            }
            provided_bundle_dir = staging_authoring / "environment-bundle"
            if provided_bundle_dir.is_dir():
                job_metadata["provided_bundle"] = True
                if (provided_bundle_dir / BUNDLE_V2_MANIFEST).is_file():
                    try:
                        provided_manifest = load_bundle_v2(provided_bundle_dir)
                    except Exception:
                        provided_manifest = None
                    if provided_manifest is not None:
                        job_metadata["bundle_digest"] = provided_manifest.digest
            default_job = HarnessJob(
                job_id=f"env-certify-{staged.package_digest[7:19]}",
                run_id=f"env-certify-{staged.package_digest[7:19]}",
                execution=ExecutionMode.HOSTED if hosted else ExecutionMode.LOCAL,
                source=RepositorySource(
                    kind=SourceKind.LOCAL_REPOSITORY,
                    local_path=str(source_dir),
                ),
                agent=AgentConnection(connector="auto"),
                scenario_count=max(1, total_tasks),
                runtime=local_runtime_requirements(),
                metadata=job_metadata,
            )
            job_path.write_text(
                default_job.model_dump_json(indent=2) + "\n", encoding="utf-8"
            )
            initial_job_bytes = job_path.read_bytes()

        argv = [
            str(job_path),
            "--source",
            str(source_dir),
            "--output",
            str(staging_authoring),
            "--certify-only",
            "--bundle-output",
            str(staging_bundle_out),
        ]
        runner = authoring_entrypoint.main if bundle_certifier is None else bundle_certifier
        total_declared = (
            manifest.splits.train
            + manifest.splits.test
            + (manifest.splits.validation or 0)
        )
        pre_sample_summary = SampleSummary(
            checked=0,
            total=total_declared,
            seed=staged.package_digest,
        )

        original_validate_once = authoring_runtime_validation.validate_once
        if use_local_runtime:
            local_secrets = scratch / "bundle_local_secrets.json"
            local_secrets.write_text("{}\n", encoding="utf-8")
            local_secrets.chmod(0o600)

            async def _local_validate_once(*args: Any, **kwargs: Any) -> Any:
                kwargs.setdefault("local_runtime", True)
                kwargs.setdefault("secrets_path", local_secrets)
                return await original_validate_once(*args, **kwargs)

            authoring_runtime_validation.validate_once = _local_validate_once

        try:
            if isolation_mode is not None:
                with scoped_handler_isolation(isolation_mode):
                    delegated_exit = runner(argv)
            else:
                delegated_exit = runner(argv)
        except AwaitingInput as exc:
            c1 = CheckResult(
                CheckId.C1, CheckStatus.UNMEASURED, "awaiting_input", str(exc)
            )
            return _error_result(
                status=CertificationStatus.UNMEASURED,
                exit_code=EXIT_UNMEASURED,
                error_code="awaiting_input",
                error_detail=str(exc),
                manifest=manifest,
                package_digest=staged.package_digest,
                checks=[c1],
                sample=pre_sample_summary,
                hosting=hosting,
                output_dir=output_dir,
                environ=environ,
                write_output=not test_mode,
            )
        except RuntimeValidationError as exc:
            c1 = CheckResult(
                CheckId.C1, CheckStatus.FAILED, "bundle_certify_failed", str(exc)
            )
            return _error_result(
                status=CertificationStatus.REJECTED,
                exit_code=EXIT_REJECTED,
                error_code="bundle_certify_failed",
                error_detail=str(exc),
                manifest=manifest,
                package_digest=staged.package_digest,
                checks=[c1],
                sample=pre_sample_summary,
                hosting=hosting,
                output_dir=output_dir,
                environ=environ,
                write_output=not test_mode,
            )
        finally:
            if use_local_runtime:
                authoring_runtime_validation.validate_once = original_validate_once

        if delegated_exit == EXIT_AWAITING_INPUT:
            c1 = CheckResult(
                CheckId.C1,
                CheckStatus.UNMEASURED,
                "awaiting_input",
                "Certify-only requires additional input",
            )
            return _error_result(
                status=CertificationStatus.UNMEASURED,
                exit_code=EXIT_UNMEASURED,
                error_code="awaiting_input",
                error_detail=c1.detail,
                manifest=manifest,
                package_digest=staged.package_digest,
                checks=[c1],
                sample=pre_sample_summary,
                hosting=hosting,
                output_dir=output_dir,
                environ=environ,
                write_output=not test_mode,
            )

        if delegated_exit != 0:
            c1 = CheckResult(
                CheckId.C1,
                CheckStatus.FAILED,
                "bundle_certify_failed",
                f"Certify-only exited with status {delegated_exit}",
            )
            return _error_result(
                status=CertificationStatus.REJECTED,
                exit_code=EXIT_REJECTED,
                error_code="bundle_certify_failed",
                error_detail=c1.detail,
                manifest=manifest,
                package_digest=staged.package_digest,
                checks=[c1],
                sample=pre_sample_summary,
                hosting=hosting,
                output_dir=output_dir,
                environ=environ,
                write_output=not test_mode,
            )

        measured_count = _measured_bundle_v2_scenario_count(
            staging_bundle_out,
            job_path,
            manifest_filename=BUNDLE_V2_MANIFEST,
            initial_job_bytes=initial_job_bytes,
        )
        actual_count = measured_count if measured_count is not None else 0
        sample_summary = SampleSummary(
            checked=actual_count,
            total=actual_count,
            seed=staged.package_digest,
        )

        c1 = CheckResult(
            CheckId.C1,
            CheckStatus.PASSED,
            "",
            "Bundle V2 certified through authoring_entrypoint --certify-only",
        )
        c4 = _check_bundle_v2_withheld_absent(staged, staging_bundle_out)
        if c4.status is CheckStatus.FAILED:
            return _error_result(
                status=CertificationStatus.REJECTED,
                exit_code=EXIT_REJECTED,
                error_code=c4.code,
                error_detail=c4.detail,
                manifest=manifest,
                package_digest=staged.package_digest,
                checks=[c1, c4],
                sample=sample_summary,
                hosting=hosting,
                output_dir=output_dir,
                environ=environ,
                write_output=not test_mode,
            )

        if measured_count is None or measured_count < 1:
            c7 = CheckResult(
                CheckId.C7,
                CheckStatus.FAILED,
                "splits_count_mismatch",
                f"Could not determine certified scenario count from bundle_v2 output "
                f"(declared splits total: {total_declared})",
            )
        elif measured_count != total_declared:
            c7 = CheckResult(
                CheckId.C7,
                CheckStatus.FAILED,
                "splits_count_mismatch",
                f"Declared splits total ({total_declared}) does not match certified "
                f"scenario count ({measured_count})",
            )
        else:
            c7 = CheckResult(
                CheckId.C7,
                CheckStatus.PASSED,
                "",
                f"{measured_count} certified scenario(s) matching declared splits",
            )

        if c7.status is CheckStatus.FAILED:
            return _error_result(
                status=CertificationStatus.REJECTED,
                exit_code=EXIT_REJECTED,
                error_code=c7.code,
                error_detail=c7.detail,
                manifest=manifest,
                package_digest=staged.package_digest,
                checks=[c1, c4, c7],
                sample=sample_summary,
                hosting=hosting,
                output_dir=output_dir,
                environ=environ,
                write_output=not test_mode,
            )

        bundle_digest: str | None = None
        bundle_manifest_path = staging_bundle_out / BUNDLE_V2_MANIFEST
        if bundle_manifest_path.is_file():
            try:
                raw_bundle = json.loads(bundle_manifest_path.read_text(encoding="utf-8"))
                if isinstance(raw_bundle, Mapping) and isinstance(
                    raw_bundle.get("digest"), str
                ):
                    bundle_digest = raw_bundle["digest"]
            except (OSError, ValueError):
                bundle_digest = None

        releases = ReleaseDigests(environment=bundle_digest)
        certificate = _build_certificate(
            manifest=manifest,
            package_digest=staged.package_digest,
            status=CertificationStatus.CERTIFIED,
            checks=[c1, c4, c7],
            sample=sample_summary,
            releases=releases,
            runtime_kind=runtime_kind,
            hosting=hosting,
            answer_exposure=answer_exposure,
            short_answers=0,
            judge_only_tasks=0,
            environ=environ,
        )
        cert_path: Path | None = None
        if not test_mode:
            cert_path, *_ = _commit_certified_outputs(
                output_dir,
                certificate=certificate,
                preview=None,
                sealed=None,
                bundle_dir=staging_bundle_out if staging_bundle_out.is_dir() else None,
            )
        return CertificationResult(
            status=CertificationStatus.CERTIFIED,
            exit_code=EXIT_CERTIFIED,
            certificate=certificate,
            checks=(c1, c4, c7),
            sample=sample_summary,
            releases=releases,
            runtime_kind=runtime_kind,
            hosting=hosting,
            answer_exposure=answer_exposure,
            output_dir=(
                output_dir.resolve()
                if output_dir is not None and not test_mode
                else None
            ),
            certificate_path=cert_path,
        )


@dataclass(frozen=True)
class _HarborTaskOutcome:
    spec: HarborTaskSpec
    split: str
    verdict: str
    nop_passed: bool | None
    reference_runs: tuple[bool | None, ...]
    first_observation_texts: Mapping[str, str]
    detail: str = ""
    unserved_reason: str = ""


def _resolve_harbor_grader_user(
    *,
    hosted: bool,
    grader_user: str | None,
    environ: Mapping[str, str] | None,
) -> tuple[str | None, str, str]:
    """Resolve OS user for Harbor grading (required in hosted mode; optional locally)."""
    source = os.environ if environ is None else environ
    explicit = (grader_user or "").strip()
    env_user = str(source.get(HARBOR_GRADER_USER_ENV, "") or "").strip()
    requested = explicit or env_user

    if requested:
        try:
            harbor_shell_exec._resolve_grader_uid_gid(requested)
        except (KeyError, OSError, ImportError):
            return (
                None,
                "grader_user_unavailable",
                f"Harbor grader_user {requested!r} could not be resolved",
            )
        return requested, "", ""

    if not hosted:
        return None, "", ""

    for candidate in _DEFAULT_HOSTED_HARBOR_GRADER_USERS:
        try:
            harbor_shell_exec._resolve_grader_uid_gid(candidate)
            return candidate, "", ""
        except (KeyError, OSError, ImportError):
            continue

    tried = ", ".join(_DEFAULT_HOSTED_HARBOR_GRADER_USERS)
    return (
        None,
        "grader_user_unavailable",
        f"Hosted Harbor certification requires a resolvable grader_user (tried: {tried})",
    )


def _find_harbor_task_dir(harbor_root: Path, task_id: str) -> Path | None:
    for base in (harbor_root / "tasks", harbor_root):
        candidate = base / task_id
        if candidate.is_dir() and not candidate.is_symlink():
            return candidate
    return None


def _harbor_notice_text(work_dir: Path, manifest: EnvPackageManifest) -> str:
    work_resolved = work_dir.resolve()
    notice_spec = (manifest.license.notice or "").strip()
    if notice_spec:
        candidate = (work_resolved / notice_spec).resolve()
        try:
            candidate.relative_to(work_resolved)
        except ValueError:
            candidate = None
        if candidate is not None and candidate.is_file() and not candidate.is_symlink():
            return candidate.read_text(encoding="utf-8", errors="replace").strip()
        if not any(sep in notice_spec for sep in ("/", "\\")):
            return notice_spec
    default_notice = work_resolved / "NOTICE"
    if default_notice.is_file() and not default_notice.is_symlink():
        return default_notice.read_text(encoding="utf-8", errors="replace").strip()
    return ""


def _harbor_grader_kind(specs: Sequence[HarborTaskSpec]) -> str:
    if specs and all(
        spec.test_script is None
        and spec.test_outputs_py is None
        and spec.expected_flag_sha256 is not None
        for spec in specs
    ):
        return GRADER_KIND_CTF_FLAG
    return GRADER_KIND_HARBOR_REWARD_FILE


def _build_harbor_runner(
    harbor_root: Path,
    specs: Sequence[HarborTaskSpec],
    manifest: EnvPackageManifest,
    work_dir: Path,
    *,
    benchmark_id: str,
) -> HarborBundleTaskRunner:
    image_map_path = harbor_root / IMAGE_MAP_REL_PATH
    image_map: Path | None = (
        image_map_path
        if image_map_path.is_file() and not image_map_path.is_symlink()
        else None
    )
    suite_config = HarborSuiteConfig(
        benchmark_id=benchmark_id,
        source_repo=manifest.license.source_url or "local",
        license=manifest.license.package,
        grader_kind=_harbor_grader_kind(specs),
        known_failure_task_id=f"{benchmark_id}__no_known_failure",
        env_var="",
        domain=manifest.domain.value,
        default_max_turns=manifest.limits.max_turns,
        default_timeout_seconds=float(manifest.limits.call_timeout_seconds),
        notice_text=_harbor_notice_text(work_dir, manifest),
    )
    return HarborBundleTaskRunner(
        benchmark_id=benchmark_id,
        suite_config=suite_config,
        max_turns=manifest.limits.max_turns,
        command_timeout_seconds=float(manifest.limits.call_timeout_seconds),
        grader_timeout_seconds=float(manifest.limits.call_timeout_seconds),
        image_map=image_map,
        _harbor_specs=specs,
    )


def _harbor_tool_definitions(
    openai_tools: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], tuple[str, ...]]:
    definitions: list[dict[str, Any]] = []
    names: list[str] = []
    for raw in openai_tools:
        fn = raw.get("function") if isinstance(raw.get("function"), Mapping) else raw
        name = str(fn.get("name") or "").strip()
        if not name:
            continue
        description = str(fn.get("description") or "").strip() or name
        raw_params = fn.get("parameters")
        params = (
            dict(raw_params)
            if isinstance(raw_params, Mapping)
            else {"type": "object", "properties": {}}
        )
        definitions.append(
            {
                "name": name,
                "description": description,
                "parameters": params,
                "mutates_state": name in _HARBOR_MUTATING_TOOLS,
            }
        )
        names.append(name)
    return definitions, tuple(names)


def _resolve_harbor_splits(
    harbor_root: Path,
    specs: Sequence[HarborTaskSpec],
    manifest: EnvPackageManifest,
    base_held_out_keys: frozenset[str],
) -> tuple[dict[str, str], CheckResult]:
    expected_splits = {
        "train": manifest.splits.train,
        "test": manifest.splits.test,
        "validation": manifest.splits.validation or 0,
    }
    nonzero_splits = [name for name, count in expected_splits.items() if count > 0]
    single_declared_split = nonzero_splits[0] if len(nonzero_splits) == 1 else None

    c7_code = ""
    c7_detail = ""
    splits_from_file: dict[str, str] = {}
    splits_path = harbor_root / SPLITS
    if splits_path.exists() or splits_path.is_symlink():
        if splits_path.is_symlink():
            c7_code = "splits_invalid"
            c7_detail = f"{SPLITS} must not be a symlink"
        else:
            try:
                parsed_splits = read_splits(harbor_root)
            except ReleaseError as exc:
                c7_code = "splits_invalid"
                c7_detail = exc.detail
                parsed_splits = None
            if parsed_splits is not None:
                splits_from_file = dict(parsed_splits[1])

    if not c7_code and (len(specs) < 1 or len(specs) > MAX_PACKAGE_TASKS):
        c7_code = "split_count_invalid"
        c7_detail = (
            f"Harbor suite loaded {len(specs)} task(s); expected 1..{MAX_PACKAGE_TASKS}"
        )

    split_map: dict[str, str] = {}
    for spec in specs:
        if spec.task_id in split_map and not c7_code:
            c7_code = "splits_not_disjoint"
            c7_detail = f"Duplicate Harbor task id {spec.task_id!r}"

        file_split = splits_from_file.get(spec.task_id)
        raw_meta_split = spec.metadata.get("split")
        meta_split: str | None = None
        if raw_meta_split is not None:
            if not isinstance(raw_meta_split, str) or raw_meta_split.strip() not in _VALID_SPLITS:
                if not c7_code:
                    c7_code = "task_split_invalid"
                    c7_detail = (
                        f"Task {spec.task_id!r} declared invalid metadata.split {raw_meta_split!r}"
                    )
            else:
                meta_split = raw_meta_split.strip()

        if file_split is not None and file_split not in _VALID_SPLITS and not c7_code:
            c7_code = "task_split_invalid"
            c7_detail = f"Task {spec.task_id!r} has invalid split {file_split!r} in {SPLITS}"

        if (
            file_split is not None
            and meta_split is not None
            and file_split != meta_split
            and not c7_code
        ):
            c7_code = "task_split_mismatch"
            c7_detail = (
                f"Task {spec.task_id!r} split mismatch: {SPLITS} says {file_split!r}, "
                f"task.toml metadata.split says {meta_split!r}"
            )

        resolved_split = file_split or meta_split or single_declared_split
        if resolved_split is None:
            if not c7_code:
                c7_code = "splits_incomplete"
                c7_detail = (
                    f"Task {spec.task_id!r} has no split assignment in {SPLITS} or task.toml [metadata].split"
                )
            resolved_split = TEST

        if resolved_split == TRAIN and spec.task_id in base_held_out_keys and not c7_code:
            c7_code = "fork_split_leak"
            c7_detail = (
                f"Base held-out task {spec.task_id!r} cannot move into fork train split"
            )
        split_map[spec.task_id] = resolved_split

    if not c7_code:
        actual_counts = {name: 0 for name in _VALID_SPLITS}
        for assigned in split_map.values():
            actual_counts[assigned] = actual_counts.get(assigned, 0) + 1
        for split_name in _VALID_SPLITS:
            if actual_counts[split_name] != expected_splits[split_name]:
                c7_code = "splits_count_mismatch"
                c7_detail = (
                    f"Split {split_name!r} count mismatch: manifest declares "
                    f"{expected_splits[split_name]}, Harbor suite has {actual_counts[split_name]}"
                )
                break

    c7 = (
        CheckResult(CheckId.C7, CheckStatus.FAILED, c7_code, c7_detail)
        if c7_code
        else CheckResult(
            CheckId.C7,
            CheckStatus.PASSED,
            "",
            f"{len(specs)} disjoint tasks matching declared splits",
        )
    )
    return split_map, c7


def _collect_harbor_workspace_observations(
    task_id: str,
    spec: HarborTaskSpec,
    workspace_dir: Path | None,
) -> dict[str, str]:
    observations: dict[str, str] = {}
    for rel, content in sorted(spec.starter_files.items()):
        observations[f"task[{task_id}].starter[{rel}]"] = content

    if workspace_dir is None or not workspace_dir.is_dir():
        return observations

    ws_resolved = workspace_dir.resolve()
    total_read = 0
    for entry in sorted(ws_resolved.rglob("*")):
        if entry.is_symlink() or not entry.is_file():
            continue
        rel = entry.relative_to(ws_resolved).as_posix()
        key = f"task[{task_id}].starter[{rel}]"
        if key in observations:
            continue
        try:
            size = entry.stat().st_size
        except OSError:
            continue
        if size > _MAX_HARBOR_OBS_FILE_BYTES or total_read + size > _MAX_HARBOR_OBS_TOTAL_BYTES:
            continue
        try:
            raw = entry.read_bytes()
            text = raw.decode("utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        total_read += len(raw)
        observations[key] = text
    return observations


def _copy_solution_tree(solution_dir: Path, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    for item in sorted(solution_dir.iterdir(), key=lambda entry: entry.name):
        if item.is_symlink():
            raise HarborTaskError(
                "harbor_symlink",
                f"symlink not allowed under solution/: {item.name}",
            )
        target = destination / item.name
        if item.is_dir():
            _copy_solution_tree(item, target)
        elif item.is_file():
            shutil.copyfile(item, target)


def _run_harbor_solution(
    task_dir: Path,
    workspace_dir: Path,
    *,
    timeout_seconds: float,
    grader_user: str | None,
) -> tuple[bool, bool, str]:
    """Apply a Harbor task's ``solution/`` artifact inside ``workspace_dir``.

    Returns ``(ok, missing_solution, detail)``.
    """
    solution_dir = task_dir / "solution"
    if solution_dir.is_symlink():
        return False, False, f"solution/ in {task_dir.name!r} must not be a symlink"
    if not solution_dir.is_dir():
        return (
            False,
            True,
            f"Harbor task {task_dir.name!r} has no solution/ directory",
        )

    script_name = next(
        (
            name
            for name in _HARBOR_SOLUTION_SCRIPTS
            if (solution_dir / name).is_file() and not (solution_dir / name).is_symlink()
        ),
        None,
    )
    patch_name = next(
        (
            name
            for name in _HARBOR_SOLUTION_PATCHES
            if (solution_dir / name).is_file() and not (solution_dir / name).is_symlink()
        ),
        None,
    )
    py_name = next(
        (
            name
            for name in _HARBOR_SOLUTION_PY_SCRIPTS
            if (solution_dir / name).is_file() and not (solution_dir / name).is_symlink()
        ),
        None,
    )
    if script_name is None and patch_name is None and py_name is None:
        return (
            False,
            True,
            f"Harbor task {task_dir.name!r} has no solve.sh, patch.diff, or solve.py in solution/",
        )

    sol_root = Path(tempfile.mkdtemp(prefix="alk_harbor_solution_"))
    try:
        os.chmod(sol_root, 0o700)
        try:
            _copy_solution_tree(solution_dir, sol_root)
        except HarborTaskError as exc:
            return False, False, exc.message

        if script_name is not None:
            os.chmod(sol_root / script_name, 0o700)

        if grader_user is not None:
            uid, gid = harbor_shell_exec._resolve_grader_uid_gid(grader_user)
            harbor_shell_exec._chown_tree_for_grader(workspace_dir, uid, gid)
            harbor_shell_exec._chown_tree_for_grader(sol_root, uid, gid)

        sol_env = harbor_shell_exec._scrubbed_env(
            workspace_dir,
            {
                "WORKSPACE_DIR": str(workspace_dir.resolve()),
                "SOLUTION_DIR": str(sol_root.resolve()),
            },
        )

        if script_name is not None:
            shell_bin = shutil.which("bash") or "/bin/sh"
            rc, _out, err, timed_out = harbor_shell_exec._run_subprocess_bounded(
                [shell_bin, str(sol_root / script_name)],
                cwd=workspace_dir,
                env=sol_env,
                timeout_seconds=timeout_seconds,
                run_as_user=grader_user,
            )
            if timed_out:
                return False, False, f"solution/{script_name} timed out after {timeout_seconds:g}s"
            if rc != 0:
                detail = err.strip().splitlines()[-1] if err.strip() else f"exit {rc}"
                return False, False, f"solution/{script_name} failed ({detail})"
            return True, False, ""

        if patch_name is not None:
            patch_bytes = (sol_root / patch_name).read_bytes()
            if not patch_bytes.strip():
                return True, False, ""
            git_bin = shutil.which("git") or "git"
            apply_cwd = workspace_dir
            repo_subdir = workspace_dir / "repo"
            if repo_subdir.is_dir():
                check_rc, _, _, check_to = harbor_shell_exec._run_subprocess_bounded(
                    [git_bin, *_SAFE_GIT_ARGS, "apply", "--check", "--whitespace=nowarn", "-"],
                    cwd=repo_subdir,
                    env=sol_env,
                    timeout_seconds=min(30.0, timeout_seconds),
                    stdin_bytes=patch_bytes,
                    run_as_user=grader_user,
                )
                if not check_to and check_rc == 0:
                    apply_cwd = repo_subdir
            rc, _out, err, timed_out = harbor_shell_exec._run_subprocess_bounded(
                [git_bin, *_SAFE_GIT_ARGS, "apply", "--whitespace=nowarn", "-"],
                cwd=apply_cwd,
                env=sol_env,
                timeout_seconds=timeout_seconds,
                stdin_bytes=patch_bytes,
                run_as_user=grader_user,
            )
            if timed_out:
                return False, False, f"solution/{patch_name} apply timed out"
            if rc != 0:
                detail = err.strip().splitlines()[-1] if err.strip() else f"exit {rc}"
                return False, False, f"solution/{patch_name} failed to apply ({detail})"
            return True, False, ""

        assert py_name is not None
        rc, _out, err, timed_out = harbor_shell_exec._run_subprocess_bounded(
            [sys.executable, "-I", str(sol_root / py_name)],
            cwd=workspace_dir,
            env=sol_env,
            timeout_seconds=timeout_seconds,
            run_as_user=grader_user,
        )
        if timed_out:
            return False, False, f"solution/{py_name} timed out after {timeout_seconds:g}s"
        if rc != 0:
            detail = err.strip().splitlines()[-1] if err.strip() else f"exit {rc}"
            return False, False, f"solution/{py_name} failed ({detail})"
        return True, False, ""
    finally:
        _force_rmtree(sol_root)


def _run_harbor_checks_c2_c3(
    runner: HarborBundleTaskRunner,
    harbor_root: Path,
    sampled_specs: Sequence[HarborTaskSpec],
    split_map: Mapping[str, str],
    *,
    reference_runs: int,
    grader_user: str | None,
) -> tuple[list[_HarborTaskOutcome], CheckResult, CheckResult, str | None, str | None]:
    """Run Harbor C3 (untouched/nop fails) and C2 (solution/ x N passes) via HarborBundleTaskRunner."""
    outcomes: list[_HarborTaskOutcome] = []
    unserved_map = runner.unserved_tasks

    def _infra_error(
        code: str, detail: str
    ) -> tuple[list[_HarborTaskOutcome], CheckResult, CheckResult, str, str]:
        return (
            [],
            CheckResult(CheckId.C2, CheckStatus.UNMEASURED, code, detail),
            CheckResult(CheckId.C3, CheckStatus.UNMEASURED, code, detail),
            code,
            detail,
        )

    for spec in sampled_specs:
        tid = spec.task_id
        assigned_split = split_map.get(tid, TEST)

        if tid in unserved_map:
            unserved_reason = unserved_map[tid]
            outcomes.append(
                _HarborTaskOutcome(
                    spec=spec,
                    split=assigned_split,
                    verdict="unavailable",
                    nop_passed=None,
                    reference_runs=tuple(None for _ in range(reference_runs)),
                    first_observation_texts=_collect_harbor_workspace_observations(
                        tid, spec, None
                    ),
                    detail=f"Task {tid!r} is unserved ({unserved_reason})",
                    unserved_reason=unserved_reason,
                )
            )
            continue

        task_dir = _find_harbor_task_dir(harbor_root, tid)
        nop_passed: bool | None = None
        ref_results: list[bool | None] = []
        first_obs: dict[str, str] = {}
        task_detail = ""
        missing_solution = False

        try:
            # C3: Run tests/ on the untouched starting workspace via HarborBundleTaskRunner.
            runner.reset(tid)
            first_obs = _collect_harbor_workspace_observations(
                tid, spec, runner.workspace_dir
            )
            nop_verdict = runner.grade_trial(task_id=tid, grader_user=grader_user)
            if nop_verdict.get("grading_status") == "graded":
                nop_passed = bool(nop_verdict.get("passed"))
            else:
                nop_passed = None
                task_detail = str(nop_verdict.get("reason") or "nop ungraded")
            runner._cleanup_workspace()

            # C2: Run solution/ then tests/ across reference_runs fresh workspaces.
            for _ in range(reference_runs):
                if task_dir is None:
                    missing_solution = True
                    task_detail = f"Harbor task directory missing for {tid!r}"
                    break
                runner.reset(tid)
                ws = runner.workspace_dir
                assert ws is not None
                sol_ok, sol_missing, sol_detail = _run_harbor_solution(
                    task_dir,
                    ws,
                    timeout_seconds=spec.agent_timeout_seconds,
                    grader_user=grader_user,
                )
                if sol_missing:
                    missing_solution = True
                    task_detail = sol_detail
                    runner._cleanup_workspace()
                    break
                if not sol_ok:
                    ref_results.append(False)
                    task_detail = sol_detail
                    runner._cleanup_workspace()
                    continue
                ref_verdict = runner.grade_trial(task_id=tid, grader_user=grader_user)
                if ref_verdict.get("grading_status") == "graded":
                    passed_flag = bool(ref_verdict.get("passed"))
                    ref_results.append(passed_flag)
                    if not passed_flag and ref_verdict.get("reason"):
                        task_detail = str(ref_verdict["reason"])
                else:
                    ref_results.append(None)
                    if ref_verdict.get("reason"):
                        task_detail = str(ref_verdict["reason"])
                runner._cleanup_workspace()
        except (KeyError, PermissionError) as exc:
            runner._cleanup_workspace()
            return _infra_error(
                "grader_user_unavailable",
                f"Failed to execute Harbor trial as grader_user={grader_user!r}: {exc}",
            )
        except (BenchError, OSError) as exc:
            runner._cleanup_workspace()
            return _infra_error("harbor_runner_error", str(exc))

        if nop_passed is True:
            verdict = "vacuous_nop"
        elif missing_solution:
            verdict = "no_reference"
        elif nop_passed is None:
            verdict = "unavailable"
            task_detail = task_detail or "nop unmeasured"
        elif not ref_results or all(value is None for value in ref_results):
            verdict = "unavailable"
        else:
            decided = [value for value in ref_results if value is not None]
            if not any(decided):
                verdict = "reference_fails"
            elif not all(decided):
                verdict = "flaky"
            elif len(decided) < reference_runs:
                verdict = "unavailable"
            else:
                verdict = "ok"

        outcomes.append(
            _HarborTaskOutcome(
                spec=spec,
                split=assigned_split,
                verdict=verdict,
                nop_passed=nop_passed,
                reference_runs=tuple(ref_results),
                first_observation_texts=first_obs,
                detail=task_detail,
            )
        )

    total_checked = len(outcomes)
    ok_count = sum(1 for item in outcomes if item.verdict == "ok")
    vacuous = [item for item in outcomes if item.verdict == "vacuous_nop"]
    no_ref = [item for item in outcomes if item.verdict == "no_reference"]
    ref_failed = [item for item in outcomes if item.verdict == "reference_fails"]
    flaky = [item for item in outcomes if item.verdict == "flaky"]
    unavailable = [item for item in outcomes if item.verdict == "unavailable"]
    unserved_items = [item for item in unavailable if item.unserved_reason]

    if vacuous:
        sample_ids = ", ".join(item.spec.task_id for item in vacuous[:5])
        c3 = CheckResult(
            CheckId.C3,
            CheckStatus.FAILED,
            "vacuous_nop",
            f"Untouched/nop run passed on {len(vacuous)} task(s): {sample_ids}",
        )
    elif unserved_items:
        first_unserved = unserved_items[0]
        c3 = CheckResult(
            CheckId.C3,
            CheckStatus.UNMEASURED,
            first_unserved.unserved_reason,
            first_unserved.detail,
        )
    elif any(item.nop_passed is None for item in outcomes):
        unmeasured_ids = ", ".join(
            item.spec.task_id for item in outcomes if item.nop_passed is None
        )
        c3 = CheckResult(
            CheckId.C3,
            CheckStatus.UNMEASURED,
            "nop_unmeasured",
            f"Untouched/nop could not be measured on: {unmeasured_ids}",
        )
    else:
        c3 = CheckResult(
            CheckId.C3,
            CheckStatus.PASSED,
            "",
            f"{total_checked} of {total_checked} tasks failed nop as expected",
        )

    if no_ref:
        first_missing = no_ref[0]
        c2 = CheckResult(
            CheckId.C2,
            CheckStatus.FAILED,
            "no_reference",
            first_missing.detail
            or f"Missing solution/ reference on {first_missing.spec.task_id!r}",
        )
    elif ref_failed:
        first_fail = ref_failed[0]
        c2 = CheckResult(
            CheckId.C2,
            CheckStatus.FAILED,
            "reference_fails",
            f"Reference failed on {len(ref_failed)} task(s) "
            f"(e.g. {first_fail.spec.task_id}: {first_fail.detail})",
        )
    elif flaky:
        sample_ids = ", ".join(item.spec.task_id for item in flaky[:5])
        c2 = CheckResult(
            CheckId.C2,
            CheckStatus.FAILED,
            "flaky",
            f"Reference verdict was flaky across {reference_runs} runs on: {sample_ids}",
        )
    elif unserved_items:
        first_unserved = unserved_items[0]
        c2 = CheckResult(
            CheckId.C2,
            CheckStatus.UNMEASURED,
            first_unserved.unserved_reason,
            first_unserved.detail,
        )
    elif unavailable or ok_count < 1:
        reason = (
            f"{len(unavailable)} of {total_checked} tasks were unmeasured"
            if unavailable
            else "No settled tasks reached ok"
        )
        c2 = CheckResult(
            CheckId.C2,
            CheckStatus.UNMEASURED,
            "unavailable" if unavailable else "no_settled_tasks",
            reason,
        )
    else:
        c2 = CheckResult(
            CheckId.C2,
            CheckStatus.PASSED,
            "",
            f"{ok_count} of {total_checked} tasks, {reference_runs} run(s) each",
        )

    return outcomes, c2, c3, None, None


def _harbor_path_task_and_withheld(
    rel_path: str,
    *,
    harbor_root_rel: str,
) -> tuple[str | None, bool]:
    """Return ``(owning_task_id, is_in_harbor_withheld_dir)`` using ``HARBOR_WITHHELD_DIRS``."""
    parts = PurePosixPath(rel_path).parts
    if not parts:
        return None, False

    if len(parts) > 1 and parts[0].lower() in HARBOR_WITHHELD_DIRS:
        return None, True

    root_parts = (
        ()
        if harbor_root_rel in ("", ".")
        else PurePosixPath(harbor_root_rel.strip("/")).parts
    )
    if root_parts and parts[: len(root_parts)] != root_parts:
        return None, False

    sub_parts = parts[len(root_parts) :]
    if not sub_parts:
        return None, False
    if sub_parts[0] == "tasks" and len(sub_parts) >= 2:
        sub_parts = sub_parts[1:]

    if len(sub_parts) < 2:
        return None, False

    task_id = sub_parts[0]
    if len(sub_parts) >= 3 and sub_parts[1].lower() in HARBOR_WITHHELD_DIRS:
        return task_id, True
    if (
        len(sub_parts) >= 4
        and sub_parts[1].lower() == "environment"
        and sub_parts[2].lower() in HARBOR_WITHHELD_DIRS
    ):
        return task_id, True
    return task_id, False


def _is_leakable_harbor_literal(candidate: str) -> bool:
    cleaned = candidate.strip()
    if not cleaned:
        return False
    if "/logs/verifier" in cleaned:
        return False
    if cleaned.lower() in _HARBOR_SHELL_BOILERPLATE:
        return False
    if looks_like_a_command(cleaned):
        return False
    return any(ch.isdigit() for ch in cleaned) or len(_tokens(cleaned)) >= 3


def _extract_python_withheld_literals(source: str) -> list[str]:
    extracted = [
        literal for literal in _check_literals(source) if _is_leakable_harbor_literal(literal)
    ]
    try:
        tree = ast.parse(source)
    except SyntaxError:
        tree = None
    if tree is not None:
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
                if isinstance(node.value.value, str) and _is_leakable_harbor_literal(
                    node.value.value
                ):
                    extracted.append(node.value.value)
    return extracted


def _extract_literals_from_harbor_file(rel_path: str, raw_text: str) -> list[str]:
    lowered = rel_path.lower()
    extracted: list[str] = []

    if lowered.endswith(".py"):
        return _extract_python_withheld_literals(raw_text)

    if lowered.endswith(".json"):
        try:
            parsed = json.loads(raw_text)
        except ValueError:
            parsed = None
        if parsed is not None:
            return [
                value for value in _iter_strings(parsed) if _is_leakable_harbor_literal(value)
            ]

    if lowered.endswith((".diff", ".patch")):
        for line in raw_text.splitlines():
            if not line.startswith("+") or line.startswith("+++"):
                continue
            added = line[1:].strip()
            for match in _HARBOR_QUOTED_LITERAL_RE.finditer(added):
                quoted = match.group(2).strip()
                if _is_leakable_harbor_literal(quoted):
                    extracted.append(quoted)
        return extracted

    if lowered.endswith(".sh"):
        lines = raw_text.splitlines()
        index = 0
        while index < len(lines):
            stripped = lines[index].strip()
            index += 1
            if not stripped or stripped.startswith("#!"):
                continue
            if stripped.startswith("#"):
                comment_body = stripped.lstrip("#").strip()
                if _is_leakable_harbor_literal(comment_body):
                    extracted.append(comment_body)
                continue

            heredoc_match = _HARBOR_HEREDOC_START_RE.search(stripped)
            if heredoc_match is not None:
                delimiter = heredoc_match.group(1)
                is_python_heredoc = "python" in stripped.lower()
                body_lines: list[str] = []
                while index < len(lines):
                    body_line = lines[index]
                    index += 1
                    if body_line.strip() == delimiter:
                        break
                    body_lines.append(body_line)
                body_text = "\n".join(body_lines)
                if is_python_heredoc:
                    extracted.extend(_extract_python_withheld_literals(body_text))
                else:
                    for item in body_lines:
                        cleaned = item.strip()
                        if _is_leakable_harbor_literal(cleaned):
                            extracted.append(cleaned)
                continue

            for match in _HARBOR_QUOTED_LITERAL_RE.finditer(stripped):
                quoted = match.group(2).strip()
                if not quoted:
                    continue
                if "python" in stripped.lower() and "-c" in stripped:
                    try:
                        ast.parse(quoted)
                    except SyntaxError:
                        pass
                    else:
                        extracted.extend(_extract_python_withheld_literals(quoted))
                        continue
                if _is_leakable_harbor_literal(quoted):
                    extracted.append(quoted)
        return extracted

    for line in raw_text.splitlines():
        cleaned = line.strip()
        if cleaned and _is_leakable_harbor_literal(cleaned):
            extracted.append(cleaned)
    return extracted


def _shingle_text_for_harbor_file(rel_path: str, raw_text: str) -> str:
    if rel_path.lower().endswith((".diff", ".patch")):
        return "\n".join(
            line[1:]
            for line in raw_text.splitlines()
            if line.startswith("+") and not line.startswith("+++")
        )
    return raw_text


def _harbor_withheld_decisions(
    staged: _StagedPackage,
    *,
    harbor_root_rel: str,
) -> tuple[list[tuple[FileDecision, str | None]], set[str]]:
    """Collect all Harbor withheld files using imported ``HARBOR_WITHHELD_DIRS`` and manifest rules."""
    withheld_entries: list[tuple[FileDecision, str | None]] = []
    manifest_withheld_paths: set[str] = set()
    for decision in staged.selection.suite_files:
        owning_task_id, in_harbor_withheld = _harbor_path_task_and_withheld(
            decision.path, harbor_root_rel=harbor_root_rel
        )
        is_manifest_or_always = decision.reason in (
            FileReason.ALWAYS_WITHHELD,
            FileReason.MANIFEST_WITHHELD,
        )
        if decision.reason is FileReason.MANIFEST_WITHHELD:
            manifest_withheld_paths.add(decision.path)
        if in_harbor_withheld or is_manifest_or_always:
            withheld_entries.append((decision, owning_task_id))
    return withheld_entries, manifest_withheld_paths


def _run_harbor_c5(
    staged: _StagedPackage,
    *,
    harbor_root_rel: str,
    specs: Sequence[HarborTaskSpec],
    split_map: Mapping[str, str],
    outcomes: Sequence[_HarborTaskOutcome],
    tool_definitions: Sequence[Mapping[str, Any]],
) -> tuple[CheckResult, int, list[str]]:
    """Check C5 for Harbor: no withheld text in prompts, tool schemas, or initial observations."""
    short_answers_seen: set[str] = set()
    outcome_by_id = {item.spec.task_id: item for item in outcomes}

    def _collect_long(values: Iterable[str]) -> list[str]:
        long_values: list[str] = []
        for raw in values:
            cleaned = raw.strip()
            if not cleaned:
                continue
            if len(cleaned) < MIN_LEAK_ANSWER_LENGTH:
                short_answers_seen.add(cleaned)
            else:
                long_values.append(cleaned)
        return list(dict.fromkeys(long_values))

    withheld_entries, _ = _harbor_withheld_decisions(
        staged, harbor_root_rel=harbor_root_rel
    )
    shingle_sources: list[tuple[str, list[str]]] = []
    per_task_literals: dict[str, list[str]] = {}
    global_literals: list[str] = []
    held_out_raw_literals: list[str] = []

    for decision, owning_task_id in withheld_entries:
        raw_text = decision.source_path.read_text(encoding="utf-8", errors="ignore")
        if not raw_text.strip():
            continue
        tokens = _tokens(_shingle_text_for_harbor_file(decision.path, raw_text))
        if len(tokens) >= SHINGLE:
            shingle_sources.append((f"withheld:{decision.path}", tokens))
        literals = _extract_literals_from_harbor_file(decision.path, raw_text)
        if owning_task_id is None:
            global_literals.extend(literals)
            held_out_raw_literals.extend(literals)
        else:
            per_task_literals.setdefault(owning_task_id, []).extend(literals)
            if split_map.get(owning_task_id) != TRAIN:
                held_out_raw_literals.extend(literals)

    held_out_keys = [
        spec.task_id for spec in specs if split_map.get(spec.task_id) != TRAIN
    ]
    held_out_long = _collect_long(held_out_raw_literals)
    all_withheld_long = _collect_long(
        [
            *global_literals,
            *(val for values in per_task_literals.values() for val in values),
        ]
    )

    # 1. Tool specifications against held-out keys and all withheld literals.
    tool_texts: dict[str, str] = {}
    for tool_def in tool_definitions:
        tool_name = str(tool_def["name"])
        tool_texts[f"tool:{tool_name}.description"] = str(tool_def["description"])
        tool_texts[f"tool:{tool_name}.parameters"] = json.dumps(
            tool_def["parameters"], sort_keys=True, ensure_ascii=False
        )
    tool_scan = scan_texts_for_leaks(
        tool_texts,
        held_out_keys=held_out_keys,
        held_out_answers=all_withheld_long,
        min_answer_length=MIN_LEAK_ANSWER_LENGTH,
    )
    if tool_scan.hits:
        locs = ", ".join(sorted({hit.location for hit in tool_scan.hits}))
        return (
            CheckResult(
                CheckId.C5,
                CheckStatus.FAILED,
                "withheld_leak",
                f"Withheld answer leaked in tool specification: {locs}",
                not_checked=len(short_answers_seen),
            ),
            len(short_answers_seen),
            held_out_long,
        )

    # 2. Cross-split check: held-out task keys and withheld answers must not appear in train surfaces.
    train_texts: dict[str, str] = {}
    for spec in specs:
        if split_map.get(spec.task_id) != TRAIN:
            continue
        train_texts[f"train[{spec.task_id}].instruction"] = spec.instruction
        outcome = outcome_by_id.get(spec.task_id)
        obs = (
            outcome.first_observation_texts
            if outcome is not None
            else _collect_harbor_workspace_observations(spec.task_id, spec, None)
        )
        train_texts.update(obs)
    if train_texts and (held_out_keys or held_out_long):
        cross_scan = scan_texts_for_leaks(
            train_texts,
            held_out_keys=held_out_keys,
            held_out_answers=held_out_long,
            min_answer_length=MIN_LEAK_ANSWER_LENGTH,
        )
        if cross_scan.hits:
            locs = ", ".join(sorted({hit.location for hit in cross_scan.hits}))
            return (
                CheckResult(
                    CheckId.C5,
                    CheckStatus.FAILED,
                    "withheld_leak",
                    f"Held-out task key or answer leaked into train surface: {locs}",
                    not_checked=len(short_answers_seen),
                ),
                len(short_answers_seen),
                held_out_long,
            )

    # 3. Per-task prompt & initial workspace observations against own withheld literals & 8-word shingles.
    all_visible_texts: dict[str, str] = dict(tool_texts)
    for spec in specs:
        starter_paths = set(spec.starter_files.keys())
        task_visible: dict[str, str] = {
            f"task[{spec.task_id}].instruction": spec.instruction
        }
        outcome = outcome_by_id.get(spec.task_id)
        obs = (
            outcome.first_observation_texts
            if outcome is not None
            else _collect_harbor_workspace_observations(spec.task_id, spec, None)
        )
        task_visible.update(obs)
        all_visible_texts.update(task_visible)

        task_needles = [
            candidate
            for candidate in _collect_long(
                [*global_literals, *per_task_literals.get(spec.task_id, ())]
            )
            if candidate not in starter_paths
        ]
        if task_needles:
            task_scan = scan_texts_for_leaks(
                task_visible,
                held_out_answers=task_needles,
                min_answer_length=MIN_LEAK_ANSWER_LENGTH,
            )
            if task_scan.hits:
                locs = ", ".join(sorted({hit.location for hit in task_scan.hits}))
                return (
                    CheckResult(
                        CheckId.C5,
                        CheckStatus.FAILED,
                        "withheld_leak",
                        f"Withheld solution/verifier text leaked into visible surface: {locs}",
                        not_checked=len(short_answers_seen),
                    ),
                    len(short_answers_seen),
                    held_out_long,
                )

    shingle_hit = _find_shingle_overlap(all_visible_texts, shingle_sources)
    if shingle_hit is not None:
        return (
            CheckResult(
                CheckId.C5,
                CheckStatus.FAILED,
                "withheld_leak",
                shingle_hit,
                not_checked=len(short_answers_seen),
            ),
            len(short_answers_seen),
            held_out_long,
        )

    return (
        CheckResult(
            CheckId.C5,
            CheckStatus.PASSED,
            "",
            (
                f"No withheld text leaks found "
                f"({len(short_answers_seen)} short answer(s) under {MIN_LEAK_ANSWER_LENGTH} chars not checked)"
                if short_answers_seen
                else "No withheld text leaks found"
            ),
            not_checked=len(short_answers_seen),
        ),
        len(short_answers_seen),
        held_out_long,
    )


def _seal_harbor_releases(
    staged: _StagedPackage,
    *,
    runner: HarborBundleTaskRunner,
    specs: Sequence[HarborTaskSpec],
    split_map: Mapping[str, str],
    outcomes: Sequence[_HarborTaskOutcome],
    tool_definitions: Sequence[Mapping[str, Any]],
    license_decision: LicenseDecision,
    sample: SampleSummary,
    reference_runs: int,
    target_root: Path,
) -> _SealedReleaseDirs:
    """Seal deterministic Harbor environment, full suite, and train-only public suite releases."""
    manifest = staged.manifest
    env_slug = _slug_name(manifest.package_name)
    ordered_specs = sorted(specs, key=lambda spec: (split_map.get(spec.task_id, TEST), spec.task_id))
    ordered_ids = [spec.task_id for spec in ordered_specs]
    held_out_id_set = {tid for tid in ordered_ids if split_map.get(tid) != TRAIN}
    train_specs = [spec for spec in ordered_specs if split_map.get(spec.task_id) == TRAIN]

    raw_env_files, raw_suite_files = runner.build_sealed_world_files(
        selected_task_ids=ordered_ids,
    )

    env_dir = target_root / "environment"
    suite_dir = target_root / "suite"
    env_dir.mkdir(parents=True, exist_ok=True)
    suite_dir.mkdir(parents=True, exist_ok=True)

    # 1. Environment release: world/*, tools.json, optional NOTICE & image_map (zero held-out keys/scenarios).
    env_world_files: dict[str, bytes] = {}
    scenario_files: dict[str, bytes] = {}
    for rel_path, content in sorted(raw_env_files.items()):
        if rel_path.startswith(f"{SCENARIOS}/"):
            scenario_files[rel_path] = content
        else:
            env_world_files[rel_path] = content

    if "world/world_config.json" in env_world_files:
        world_cfg = json.loads(env_world_files["world/world_config.json"].decode("utf-8"))
        if isinstance(world_cfg.get("harbor_tasks"), Mapping):
            world_cfg["harbor_tasks"] = {
                tid: meta
                for tid, meta in world_cfg["harbor_tasks"].items()
                if tid not in held_out_id_set
            }
        if isinstance(world_cfg.get("unserved_tasks"), Mapping):
            world_cfg["unserved_tasks"] = {
                tid: reason
                for tid, reason in world_cfg["unserved_tasks"].items()
                if tid not in held_out_id_set
            }
        env_world_files["world/world_config.json"] = (
            json.dumps(world_cfg, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
        ).encode("utf-8")
        env_world_files.pop("world/manifest_checksums.json", None)
        _attach_world_checksums(env_world_files)

    for rel_path, content in sorted(env_world_files.items()):
        dest = env_dir / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content)

    (env_dir / TOOLS).write_text(
        json.dumps(list(tool_definitions), indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    harbor_policy_payload = Policy(rules=[]).model_dump(mode="json")
    (env_dir / POLICY).write_text(
        json.dumps(harbor_policy_payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    env_manifest_raw: dict[str, Any] = {
        "schema_version": ENVIRONMENT_RELEASE_SCHEMA,
        "name": env_slug,
        "source": ENV_PACKAGE_SOURCE,
        "world_runtime": WORLD_RUNTIME_HARBOR_BUNDLE,
        "files": [
            record.model_dump() for record in list_files(env_dir, ENVIRONMENT_MANIFEST)
        ],
        "provenance": {
            "generator": "fi.alk.envkit.certify",
            "generator_version": "1",
            "derived_from": manifest.base.digest if manifest.base is not None else None,
        },
        "metadata": {
            "source": ENV_PACKAGE_SOURCE,
            "runtime_kind": RuntimeKind.HARBOR.value,
            "package_name": manifest.name,
            "package_version": manifest.version,
            "package_digest": staged.package_digest,
            "domain": manifest.domain.value,
            "modalities": [item.value for item in manifest.modalities],
            "hosting": license_decision.hosting.value,
            "answer_exposure": manifest.answer_exposure.value,
        },
    }
    env_digest = _benchmark_release_digest(env_manifest_raw)
    env_manifest_raw["digest"] = env_digest
    (env_dir / ENVIRONMENT_MANIFEST).write_text(
        json.dumps(env_manifest_raw, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    env_archive = target_root / ENVIRONMENT_RELEASE_ARCHIVE
    env_archive_sha = _archive_directory(env_dir, env_archive)

    # 2. Full suite release: all task scenarios, world_inits, held-out verifier files, splits, proofs.
    for rel_path, content in sorted(raw_suite_files.items()):
        dest = suite_dir / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content)

    suite_scenarios: list[dict[str, str]] = []
    suite_splits_map: dict[str, str] = {}
    split_counts: dict[str, int] = {}
    updated_scenario_payloads: dict[str, tuple[bytes, bytes | None]] = {}

    for spec in ordered_specs:
        tid = spec.task_id
        slug = safe_task_slug(tid)
        assigned_split = split_map.get(tid, TEST)
        sc_rel = f"{SCENARIOS}/{slug}/scenario.json"
        init_rel = f"{SCENARIOS}/{slug}/world_init.json"

        raw_sc = json.loads(scenario_files[sc_rel].decode("utf-8"))
        raw_sc["split"] = assigned_split
        raw_sc.setdefault("scenario_key", tid)
        raw_sc.setdefault("task_id", tid)
        sc_bytes = (
            json.dumps(raw_sc, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
        ).encode("utf-8")
        init_bytes = scenario_files.get(init_rel)
        updated_scenario_payloads[tid] = (sc_bytes, init_bytes)

        sc_dest = suite_dir / sc_rel
        sc_dest.parent.mkdir(parents=True, exist_ok=True)
        sc_dest.write_bytes(sc_bytes)
        if init_bytes is not None:
            (suite_dir / init_rel).write_bytes(init_bytes)

        suite_scenarios.append(
            {"key": tid, "path": f"{SCENARIOS}/{slug}", "origin": "base"}
        )
        suite_splits_map[tid] = TRAIN if assigned_split == TRAIN else TEST
        split_counts[assigned_split] = split_counts.get(assigned_split, 0) + 1

    suite_sc_index = {
        spec.task_id: f"{SCENARIOS}/{safe_task_slug(spec.task_id)}/scenario.json"
        for spec in ordered_specs
    }
    (suite_dir / SCENARIOS / "index.json").write_text(
        json.dumps(suite_sc_index, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    (suite_dir / SPLITS).write_bytes(dump_splits(suite_splits_map))
    harbor_full_personas = [
        {
            "scenario_key": spec.task_id,
            "scenario_name": f"{manifest.title} · {spec.task_id}",
            "name": manifest.title,
            "situation": (
                str(getattr(spec, "instruction", "") or spec.task_id)[:500]
                if suite_splits_map.get(spec.task_id) == TRAIN
                else f"Held-out evaluation task ({spec.task_id})"
            ),
            "outcome": "Verified by sealed harbor verifier.",
        }
        for spec in ordered_specs
    ]
    (suite_dir / PROVISION).write_text(
        json.dumps({"personas": harbor_full_personas}, indent=2, sort_keys=True, ensure_ascii=False)
        + "\n",
        encoding="utf-8",
    )

    outcome_by_id = {item.spec.task_id: item for item in outcomes}
    full_proof_scenarios = {
        item.spec.task_id: {
            "nop_passed": item.nop_passed,
            "reference_runs": list(item.reference_runs),
            "verdict": item.verdict,
        }
        for item in sorted(outcomes, key=lambda entry: entry.spec.task_id)
    }
    full_proofs = {
        "environment": env_digest,
        "source": ENV_PACKAGE_SOURCE,
        "world_runtime": WORLD_RUNTIME_HARBOR_BUNDLE,
        "parity_proof": {
            "engine": ENV_PACKAGE_PROOF_ENGINE,
            "fixture_digest": staged.package_digest,
            "parity_matched": True,
            "known_failure_matched": True,
            "checked_tasks": sample.checked,
            "total_tasks": sample.total,
            "reference_runs": reference_runs,
        },
        "scenarios": full_proof_scenarios,
    }
    (suite_dir / PROOFS).write_text(
        json.dumps(full_proofs, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    suite_manifest_raw: dict[str, Any] = {
        "schema_version": SUITE_RELEASE_SCHEMA,
        "name": _slug_name(manifest.package_name, suffix="_suite"),
        "source": ENV_PACKAGE_SOURCE,
        "world_runtime": WORLD_RUNTIME_HARBOR_BUNDLE,
        "environment": {"digest": env_digest},
        "parent": None,
        "scenarios": suite_scenarios,
        "files": [
            record.model_dump() for record in list_files(suite_dir, SUITE_MANIFEST)
        ],
        "provenance": {
            "generator": "fi.alk.envkit.certify",
            "generator_version": "1",
            "derived_from": manifest.base.digest if manifest.base is not None else None,
        },
        "metadata": {
            "source": ENV_PACKAGE_SOURCE,
            "runtime_kind": RuntimeKind.HARBOR.value,
            "package_name": manifest.name,
            "package_version": manifest.version,
            "package_digest": staged.package_digest,
            "data_source": "full",
            "task_count": len(ordered_specs),
            "split_counts": split_counts,
            "sample": sample.to_dict(),
        },
    }
    suite_digest = _benchmark_release_digest(suite_manifest_raw)
    suite_manifest_raw["digest"] = suite_digest
    (suite_dir / SUITE_MANIFEST).write_text(
        json.dumps(suite_manifest_raw, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    suite_archive = target_root / SUITE_RELEASE_ARCHIVE
    suite_archive_sha = _archive_directory(suite_dir, suite_archive)

    # 3. Public suite release (train tasks only, derived_from=full_suite_digest, zero verifier/withheld dirs).
    public_suite_dir: Path | None = None
    public_suite_digest: str | None = None
    public_suite_archive: Path | None = None
    public_suite_archive_sha: str | None = None

    if train_specs:
        public_suite_dir = target_root / "public_suite"
        public_suite_dir.mkdir(parents=True, exist_ok=True)
        pub_scenarios: list[dict[str, str]] = []
        pub_splits_map: dict[str, str] = {}
        pub_sc_index: dict[str, str] = {}

        for spec in train_specs:
            tid = spec.task_id
            slug = safe_task_slug(tid)
            sc_rel = f"{SCENARIOS}/{slug}/scenario.json"
            init_rel = f"{SCENARIOS}/{slug}/world_init.json"
            sc_bytes, init_bytes = updated_scenario_payloads[tid]

            sc_dest = public_suite_dir / sc_rel
            sc_dest.parent.mkdir(parents=True, exist_ok=True)
            sc_dest.write_bytes(sc_bytes)
            if init_bytes is not None:
                (public_suite_dir / init_rel).write_bytes(init_bytes)

            pub_sc_index[tid] = sc_rel
            pub_scenarios.append(
                {"key": tid, "path": f"{SCENARIOS}/{slug}", "origin": "base"}
            )
            pub_splits_map[tid] = TRAIN

        (public_suite_dir / SCENARIOS / "index.json").write_text(
            json.dumps(pub_sc_index, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        (public_suite_dir / SPLITS).write_bytes(dump_splits(pub_splits_map))
        harbor_pub_personas = [
            {
                "scenario_key": spec.task_id,
                "scenario_name": f"{manifest.title} · {spec.task_id}",
                "name": manifest.title,
                "situation": str(getattr(spec, "instruction", "") or spec.task_id)[:500],
                "outcome": "Verified by sealed harbor verifier.",
            }
            for spec in train_specs
        ]
        (public_suite_dir / PROVISION).write_text(
            json.dumps({"personas": harbor_pub_personas}, indent=2, sort_keys=True, ensure_ascii=False)
            + "\n",
            encoding="utf-8",
        )
        if "NOTICE" in env_world_files:
            (public_suite_dir / "NOTICE").write_bytes(env_world_files["NOTICE"])

        pub_proof_scenarios = {
            spec.task_id: {
                "nop_passed": outcome_by_id[spec.task_id].nop_passed,
                "reference_runs": list(outcome_by_id[spec.task_id].reference_runs),
                "verdict": outcome_by_id[spec.task_id].verdict,
            }
            for spec in train_specs
            if spec.task_id in outcome_by_id
        }
        pub_proofs = {
            "environment": env_digest,
            "source": ENV_PACKAGE_SOURCE,
            "world_runtime": WORLD_RUNTIME_HARBOR_BUNDLE,
            "parity_proof": {
                "engine": ENV_PACKAGE_PROOF_ENGINE,
                "fixture_digest": staged.package_digest,
                "parity_matched": True,
                "known_failure_matched": True,
                "checked_tasks": len(pub_proof_scenarios),
                "total_tasks": len(train_specs),
                "reference_runs": reference_runs,
            },
            "scenarios": pub_proof_scenarios,
        }
        (public_suite_dir / PROOFS).write_text(
            json.dumps(pub_proofs, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

        pub_manifest_raw: dict[str, Any] = {
            "schema_version": SUITE_RELEASE_SCHEMA,
            "name": _slug_name(manifest.package_name, suffix="_suite_public"),
            "source": ENV_PACKAGE_SOURCE,
            "world_runtime": WORLD_RUNTIME_HARBOR_BUNDLE,
            "environment": {"digest": env_digest},
            "parent": None,
            "scenarios": pub_scenarios,
            "files": [
                record.model_dump()
                for record in list_files(public_suite_dir, SUITE_MANIFEST)
            ],
            "provenance": {
                "generator": "fi.alk.envkit.certify",
                "generator_version": "1",
                "derived_from": suite_digest,
            },
            "metadata": {
                "source": ENV_PACKAGE_SOURCE,
                "runtime_kind": RuntimeKind.HARBOR.value,
                "package_name": manifest.name,
                "package_version": manifest.version,
                "package_digest": staged.package_digest,
                "data_source": "full",
                "task_count": len(train_specs),
                "split_counts": {TRAIN: len(train_specs)},
            },
        }
        public_suite_digest = _benchmark_release_digest(pub_manifest_raw)
        pub_manifest_raw["digest"] = public_suite_digest
        (public_suite_dir / SUITE_MANIFEST).write_text(
            json.dumps(pub_manifest_raw, indent=2, sort_keys=True, ensure_ascii=False)
            + "\n",
            encoding="utf-8",
        )
        public_suite_archive = target_root / PUBLIC_SUITE_RELEASE_ARCHIVE
        public_suite_archive_sha = _archive_directory(
            public_suite_dir, public_suite_archive
        )

    return _SealedReleaseDirs(
        environment_dir=env_dir,
        environment_digest=env_digest,
        environment_archive=env_archive,
        environment_archive_sha256=env_archive_sha,
        suite_dir=suite_dir,
        suite_digest=suite_digest,
        suite_archive=suite_archive,
        suite_archive_sha256=suite_archive_sha,
        public_suite_dir=public_suite_dir,
        public_suite_digest=public_suite_digest,
        public_suite_archive=public_suite_archive,
        public_suite_archive_sha256=public_suite_archive_sha,
    )


def _check_harbor_withheld_absent(
    staged: _StagedPackage,
    *,
    harbor_root: Path,
    harbor_root_rel: str,
    specs: Sequence[HarborTaskSpec],
    environment_dir: Path | None,
    public_suite_dir: Path | None,
    held_out_keys: Sequence[str],
    held_out_answers: Sequence[str],
) -> CheckResult:
    """Check C4 for Harbor using imported ``_harbor_task.WITHHELD_DIRS``."""
    withheld_entries, manifest_withheld_paths = _harbor_withheld_decisions(
        staged, harbor_root_rel=harbor_root_rel
    )
    withheld_paths = {decision.path for decision, _ in withheld_entries}
    work_resolved = staged.work_dir.resolve()

    # Verify no starter file inside any task's environment/ belongs to a withheld dir or manifest withheld pattern.
    for spec in specs:
        task_dir = _find_harbor_task_dir(harbor_root, spec.task_id)
        starter_keys = (*spec.starter_files.keys(), *spec.starter_binary_files_b64.keys())
        for starter_rel in starter_keys:
            starter_parts = PurePosixPath(starter_rel).parts
            if starter_parts and starter_parts[0].lower() in HARBOR_WITHHELD_DIRS:
                return CheckResult(
                    CheckId.C4,
                    CheckStatus.FAILED,
                    "withheld_file_present",
                    f"Withheld directory file {starter_rel!r} present in task {spec.task_id!r} environment/",
                )
            if task_dir is not None:
                pkg_rel = (task_dir / "environment" / starter_rel).resolve().relative_to(
                    work_resolved
                ).as_posix()
                if pkg_rel in manifest_withheld_paths:
                    return CheckResult(
                        CheckId.C4,
                        CheckStatus.FAILED,
                        "withheld_file_present",
                        f"Declared withheld file {pkg_rel!r} present in task environment/",
                    )

    for label, target_dir in (
        ("environment archive", environment_dir),
        ("public suite", public_suite_dir),
    ):
        if target_dir is None or not target_dir.is_dir():
            continue
        for file_path in sorted(target_dir.rglob("*")):
            if not file_path.is_file():
                continue
            rel = file_path.relative_to(target_dir).as_posix()
            dir_parts = PurePosixPath(rel).parts[:-1]
            if any(part.lower() in HARBOR_WITHHELD_DIRS for part in dir_parts):
                return CheckResult(
                    CheckId.C4,
                    CheckStatus.FAILED,
                    "withheld_file_present",
                    f"Withheld directory path {rel!r} present in {label}",
                )
            if rel in withheld_paths:
                return CheckResult(
                    CheckId.C4,
                    CheckStatus.FAILED,
                    "withheld_file_present",
                    f"Withheld file {rel!r} present in {label}",
                )
        dir_scan = scan_directory_for_leaks(
            target_dir,
            held_out_keys=held_out_keys,
            held_out_answers=held_out_answers,
            min_answer_length=MIN_LEAK_ANSWER_LENGTH,
        )
        if dir_scan.hits:
            locs = ", ".join(sorted({hit.location for hit in dir_scan.hits}))
            return CheckResult(
                CheckId.C4,
                CheckStatus.FAILED,
                "withheld_leak",
                f"Held-out material leaked into {label}: {locs}",
            )

    return CheckResult(
        CheckId.C4,
        CheckStatus.PASSED,
        "",
        f"{len(withheld_paths)} withheld file(s) absent from environment archive, public suite, and preview",
    )


def _certify_harbor(
    staged: _StagedPackage,
    *,
    license_decision: LicenseDecision,
    base_held_out_keys: frozenset[str],
    output_dir: Path | None,
    scratch: Path,
    hosted: bool,
    max_sample: int,
    reference_runs: int,
    environ: Mapping[str, str] | None,
    test_mode: bool,
    task_id: str | None,
    grader_user: str | None,
) -> CertificationResult:
    manifest = staged.manifest
    assert manifest.harbor is not None
    ctx = _RunContext(
        staged=staged,
        hosting=license_decision.hosting.value,
        output_dir=output_dir,
        environ=environ,
        test_mode=test_mode,
    )
    runtime_kind = RuntimeKind.HARBOR.value

    resolved_grader_user, grader_err_code, grader_err_detail = (
        _resolve_harbor_grader_user(
            hosted=hosted,
            grader_user=grader_user,
            environ=environ,
        )
    )
    if grader_err_code:
        return ctx.fail(
            CertificationStatus.UNMEASURED,
            EXIT_UNMEASURED,
            grader_err_code,
            grader_err_detail,
        )

    work_resolved = staged.work_dir.resolve()
    harbor_root = (work_resolved / manifest.harbor.root).resolve()
    try:
        harbor_root.relative_to(work_resolved)
    except ValueError:
        return ctx.fail(
            CertificationStatus.BAD_INPUT,
            EXIT_BAD_INPUT,
            "harbor_root_invalid",
            f"[harbor].root {manifest.harbor.root!r} escapes the package directory",
        )
    if not harbor_root.is_dir():
        return ctx.fail(
            CertificationStatus.BAD_INPUT,
            EXIT_BAD_INPUT,
            "harbor_root_missing",
            f"Harbor root directory not found: {manifest.harbor.root!r}",
        )

    benchmark_id = _slug_name(manifest.package_name)
    domain = manifest.domain.value
    harbor_root_rel = manifest.harbor.root.strip("/")

    # C1: Load Harbor tasks strictly through _harbor_task.load_harbor_suite.
    try:
        specs = load_harbor_suite(
            harbor_root,
            benchmark_id=benchmark_id,
            domain=domain,
        )
    except HarborTaskError as exc:
        c1 = CheckResult(CheckId.C1, CheckStatus.FAILED, exc.code, exc.message)
        return ctx.fail(
            CertificationStatus.REJECTED, EXIT_REJECTED, exc.code, exc.message, checks=[c1]
        )
    except BenchError as exc:
        c1 = CheckResult(CheckId.C1, CheckStatus.FAILED, "harbor_load_failed", str(exc))
        return ctx.fail(
            CertificationStatus.REJECTED,
            EXIT_REJECTED,
            "harbor_load_failed",
            str(exc),
            checks=[c1],
        )

    if not specs:
        _, load_errors = load_harbor_suite_with_errors(
            harbor_root,
            benchmark_id=benchmark_id,
            domain=domain,
        )
        if load_errors:
            first_tid, first_err = next(iter(sorted(load_errors.items())))
            err_code = first_err.split(":", 1)[0].strip() if ":" in first_err else "harbor_load_failed"
            c1 = CheckResult(
                CheckId.C1,
                CheckStatus.FAILED,
                err_code,
                f"Task {first_tid!r}: {first_err}",
            )
            return ctx.fail(
                CertificationStatus.REJECTED,
                EXIT_REJECTED,
                err_code,
                c1.detail,
                checks=[c1],
            )
        c1 = CheckResult(
            CheckId.C1,
            CheckStatus.FAILED,
            "harbor_no_tasks",
            f"No valid Harbor tasks found under {manifest.harbor.root!r}",
        )
        return ctx.fail(
            CertificationStatus.REJECTED,
            EXIT_REJECTED,
            c1.code,
            c1.detail,
            checks=[c1],
        )

    try:
        runner = _build_harbor_runner(
            harbor_root,
            specs,
            manifest,
            staged.work_dir,
            benchmark_id=benchmark_id,
        )
    except BenchError as exc:
        c1 = CheckResult(CheckId.C1, CheckStatus.FAILED, "harbor_runner_invalid", str(exc))
        return ctx.fail(
            CertificationStatus.REJECTED,
            EXIT_REJECTED,
            c1.code,
            c1.detail,
            checks=[c1],
        )

    try:
        tool_definitions, tool_names = _harbor_tool_definitions(runner.list_tools())
        if not tool_definitions:
            c1 = CheckResult(
                CheckId.C1,
                CheckStatus.FAILED,
                "tools_missing",
                "HarborBundleTaskRunner exposed zero tools",
            )
            return ctx.fail(
                CertificationStatus.REJECTED,
                EXIT_REJECTED,
                c1.code,
                c1.detail,
                checks=[c1],
            )
        c1 = CheckResult(
            CheckId.C1,
            CheckStatus.PASSED,
            "",
            f"Loaded {len(specs)} Harbor task(s); {len(tool_names)} valid tool(s)",
        )

        # C7: Resolve & validate disjoint splits matching declared manifest counts.
        split_map, c7 = _resolve_harbor_splits(
            harbor_root, specs, manifest, base_held_out_keys
        )

        # Select tasks to execute.
        spec_by_id = {spec.task_id: spec for spec in specs}
        ordered_ids = [spec.task_id for spec in specs]
        if task_id is not None:
            if task_id not in spec_by_id:
                return ctx.fail(
                    CertificationStatus.BAD_INPUT,
                    EXIT_BAD_INPUT,
                    "task_not_found",
                    f"Task {task_id!r} not found in Harbor package",
                    checks=[c1],
                )
            sampled_specs = [spec_by_id[task_id]]
        else:
            if test_mode:
                chosen_ids = ordered_ids[:max_sample]
            else:
                chosen_ids = list(
                    sample_task_ids(
                        ordered_ids,
                        digest=staged.package_digest,
                        max_sample=max_sample,
                    )
                )
            sampled_specs = [spec_by_id[tid] for tid in chosen_ids]

        sample_summary = SampleSummary(
            checked=len(sampled_specs),
            total=len(specs),
            seed=staged.package_digest,
        )

        # C2 and C3: Reference passes (N runs) and untouched/nop fails via HarborBundleTaskRunner.
        outcomes, c2, c3, infra_code, infra_detail = _run_harbor_checks_c2_c3(
            runner,
            harbor_root,
            sampled_specs,
            split_map,
            reference_runs=reference_runs,
            grader_user=resolved_grader_user,
        )
        if infra_code is not None:
            return ctx.fail(
                CertificationStatus.UNMEASURED,
                EXIT_UNMEASURED,
                infra_code,
                infra_detail or "",
                checks=[c1, c2, c3],
                sample=sample_summary,
            )

        # C5: Leak check across prompts, tools, and initial workspace observations.
        c5, short_answers, held_out_answers = _run_harbor_c5(
            staged,
            harbor_root_rel=harbor_root_rel,
            specs=specs,
            split_map=split_map,
            outcomes=outcomes,
            tool_definitions=tool_definitions,
        )
        held_out_keys = [
            spec.task_id for spec in specs if split_map.get(spec.task_id) != TRAIN
        ]

        if test_mode:
            c4 = _check_harbor_withheld_absent(
                staged,
                harbor_root=harbor_root,
                harbor_root_rel=harbor_root_rel,
                specs=specs,
                environment_dir=None,
                public_suite_dir=None,
                held_out_keys=held_out_keys,
                held_out_answers=held_out_answers,
            )
            return ctx.finalize(
                checks=(c1, c2, c3, c4, c5),
                sample=sample_summary,
                runtime_kind=runtime_kind,
                short_answers=short_answers,
                judge_only_tasks=0,
                preview=None,
                sealed=None,
            )

        # C8: Build and validate allowlisted train-only preview.
        preview: EnvPreview | None = None
        train_preview_inputs: list[dict[str, Any]] = []
        for spec in sorted(specs, key=lambda item: item.task_id):
            if split_map.get(spec.task_id) != TRAIN:
                continue
            raw_desc = spec.metadata.get("description")
            title = (
                str(raw_desc).strip()
                if isinstance(raw_desc, str) and raw_desc.strip()
                else spec.task_id.replace("-", " ").replace("_", " ").strip().capitalize()
            )
            raw_cat = spec.metadata.get("category")
            category = (
                str(raw_cat).strip()
                if isinstance(raw_cat, str) and raw_cat.strip()
                else manifest.domain.value
            )
            train_preview_inputs.append(
                {
                    "id": spec.task_id,
                    "title": title,
                    "split": TRAIN,
                    "instruction": spec.instruction,
                    "category": category,
                    "modalities": [item.value for item in manifest.modalities],
                    "tools": list(tool_names),
                }
            )
        withheld_kinds: list[WithheldKind] = []
        if held_out_keys:
            withheld_kinds.append(WithheldKind.HELD_OUT_TASKS)
        withheld_kinds.extend(
            (WithheldKind.VERIFIER_CODE, WithheldKind.REFERENCE_SOLUTIONS)
        )
        try:
            withheld_summary = build_withheld_summary(
                test_tasks=len(held_out_keys),
                kinds=withheld_kinds,
                answer_exposure=manifest.answer_exposure,
            )
            preview = build_preview(
                train_preview_inputs,
                withheld=withheld_summary,
                default_modalities=manifest.modalities,
                default_tools=tool_names,
                default_category=manifest.domain.value,
                held_out_keys=held_out_keys,
                held_out_answers=held_out_answers,
                min_answer_length=MIN_LEAK_ANSWER_LENGTH,
            )
            preview = validate_preview(
                preview,
                held_out_keys=held_out_keys,
                held_out_answers=held_out_answers,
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

        # Seal #1 + C4 (withheld dirs absent from env archive and public suite).
        try:
            sealed_first = _seal_harbor_releases(
                staged,
                runner=runner,
                specs=specs,
                split_map=split_map,
                outcomes=outcomes,
                tool_definitions=tool_definitions,
                license_decision=license_decision,
                sample=sample_summary,
                reference_runs=reference_runs,
                target_root=scratch / "harbor_seal_1",
            )
        except BenchError as exc:
            c6 = CheckResult(CheckId.C6, CheckStatus.FAILED, "harbor_seal_failed", str(exc))
            c4 = _check_harbor_withheld_absent(
                staged,
                harbor_root=harbor_root,
                harbor_root_rel=harbor_root_rel,
                specs=specs,
                environment_dir=None,
                public_suite_dir=None,
                held_out_keys=held_out_keys,
                held_out_answers=held_out_answers,
            )
            return ctx.finalize(
                checks=(c1, c2, c3, c4, c5, c6, c7, c8),
                sample=sample_summary,
                runtime_kind=runtime_kind,
                short_answers=short_answers,
                judge_only_tasks=0,
                preview=preview,
                sealed=None,
            )

        c4 = _check_harbor_withheld_absent(
            staged,
            harbor_root=harbor_root,
            harbor_root_rel=harbor_root_rel,
            specs=specs,
            environment_dir=sealed_first.environment_dir,
            public_suite_dir=sealed_first.public_suite_dir,
            held_out_keys=held_out_keys,
            held_out_answers=held_out_answers,
        )

        # C6: Reload and seal independently a second time; verify identical digests & archives.
        second_runner: HarborBundleTaskRunner | None = None
        try:
            second_specs = load_harbor_suite(
                harbor_root,
                benchmark_id=benchmark_id,
                domain=domain,
            )
            second_runner = _build_harbor_runner(
                harbor_root,
                second_specs,
                manifest,
                staged.work_dir,
                benchmark_id=benchmark_id,
            )
            sealed_second = _seal_harbor_releases(
                staged,
                runner=second_runner,
                specs=second_specs,
                split_map=split_map,
                outcomes=outcomes,
                tool_definitions=tool_definitions,
                license_decision=license_decision,
                sample=sample_summary,
                reference_runs=reference_runs,
                target_root=scratch / "harbor_seal_2",
            )
            digests_equal = (
                sealed_first.environment_digest == sealed_second.environment_digest
                and sealed_first.environment_archive_sha256
                == sealed_second.environment_archive_sha256
                and sealed_first.suite_digest == sealed_second.suite_digest
                and sealed_first.suite_archive_sha256 == sealed_second.suite_archive_sha256
                and sealed_first.public_suite_digest == sealed_second.public_suite_digest
                and sealed_first.public_suite_archive_sha256
                == sealed_second.public_suite_archive_sha256
            )
            if digests_equal:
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
        except (HarborTaskError, BenchError, OSError) as exc:
            c6 = CheckResult(CheckId.C6, CheckStatus.UNMEASURED, "reseal_unmeasured", str(exc))
        finally:
            if second_runner is not None:
                second_runner.close()
    finally:
        runner.close()

    return ctx.finalize(
        checks=(c1, c2, c3, c4, c5, c6, c7, c8),
        sample=sample_summary,
        runtime_kind=runtime_kind,
        short_answers=short_answers,
        judge_only_tasks=0,
        preview=preview,
        sealed=sealed_first,
    )


def _resolve_corpus_paths(
    staged_work_dir: Path,
    release_rel: str,
) -> tuple[Path | None, Path | None, str, str]:
    """Resolve sealed corpus ``(suite_dir, environment_dir)`` beneath ``staged_work_dir``."""
    resolved_work = staged_work_dir.resolve()
    release_root = (resolved_work / release_rel).resolve()
    if (
        release_root != resolved_work
        and resolved_work not in release_root.parents
    ) or not release_root.is_dir():
        return (
            None,
            None,
            "corpus_release_missing",
            f"Corpus release directory not found: {release_rel!r}",
        )

    nested_suite = release_root / "suite"
    if (nested_suite / SUITE_MANIFEST).is_file():
        nested_env = release_root / "environment"
        return (
            nested_suite,
            nested_env if nested_env.is_dir() else None,
            "",
            "",
        )
    if (release_root / SUITE_MANIFEST).is_file():
        return release_root, None, "", ""

    return (
        None,
        None,
        "corpus_suite_missing",
        f"No sealed corpus suite ({SUITE_MANIFEST}) found under {release_rel!r}",
    )


def _suite_manifest_lists_file(suite_dir: Path, filename: str) -> bool:
    manifest_path = suite_dir / SUITE_MANIFEST
    if not manifest_path.is_file():
        return False
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(raw, Mapping) or not isinstance(raw.get("files"), list):
        return False
    return any(
        isinstance(entry, Mapping) and entry.get("path") == filename
        for entry in raw["files"]
    )


def _prepare_corpus_verify_suite_dir(
    suite_dir: Path,
    *,
    staged_work_dir: Path,
    source_package_path: Path | None,
    scratch: Path,
) -> tuple[Path | None, str, str]:
    """Stage corpus suite directory for ``load_corpus_suite``.

    When certifying a directory produced directly by ``corpora seal``, ``files.select`` strips
    ``proofs.json`` from ``staged_work_dir`` even though ``suite.json`` hashes it in ``files``.
    Restore that regular, secret-checked ``proofs.json`` into an isolated verification directory
    so ``load_corpus_suite`` verifies its cryptographic hash without altering ``package_digest``.
    """
    if (
        source_package_path is None
        or not source_package_path.is_dir()
        or (suite_dir / PROOFS).exists()
        or not _suite_manifest_lists_file(suite_dir, PROOFS)
    ):
        return suite_dir, "", ""

    rel_suite = suite_dir.resolve().relative_to(staged_work_dir.resolve())
    orig_proofs = source_package_path.resolve() / rel_suite / PROOFS
    if orig_proofs.is_symlink():
        return (
            None,
            "package_unsafe_path",
            f"Symlink is not allowed in corpus suite: {(rel_suite / PROOFS).as_posix()!r}",
        )
    if not orig_proofs.is_file():
        return suite_dir, "", ""

    try:
        inspect_public_file(orig_proofs)
    except ValueError:
        return (
            None,
            "package_contains_secret",
            f"Secret material detected in file {(rel_suite / PROOFS).as_posix()!r}",
        )

    verify_dir = scratch
    if verify_dir.exists():
        shutil.rmtree(verify_dir)
    shutil.copytree(suite_dir, verify_dir)
    shutil.copyfile(orig_proofs, verify_dir / PROOFS)
    return verify_dir, "", ""


def _load_corpus_env_header_and_tools(
    env_dir: Path,
    *,
    expected_env_digest: str,
) -> tuple[str, tuple[str, ...], str, str]:
    """Validate corpus environment header against ``expected_env_digest`` and read tool names."""
    env_digest = ""
    try:
        loaded_env = load_environment_release(env_dir)
        env_digest = loaded_env.digest
    except ReleaseError:
        manifest_path = env_dir / ENVIRONMENT_MANIFEST
        if not manifest_path.is_file():
            return (
                "",
                (),
                "environment_release_invalid",
                f"Corpus environment is missing {ENVIRONMENT_MANIFEST}",
            )
        try:
            raw_env = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return (
                "",
                (),
                "environment_release_invalid",
                f"Invalid {ENVIRONMENT_MANIFEST}: {exc}",
            )
        if not isinstance(raw_env, Mapping):
            return (
                "",
                (),
                "environment_release_invalid",
                f"{ENVIRONMENT_MANIFEST} must be a JSON object",
            )
        schema_version = raw_env.get("schema_version")
        raw_name = raw_env.get("name")
        raw_digest = raw_env.get("digest")
        if (
            schema_version != ENVIRONMENT_RELEASE_SCHEMA
            or not isinstance(raw_name, str)
            or not raw_name.strip()
            or not isinstance(raw_digest, str)
            or _SHA256_DIGEST_RE.fullmatch(raw_digest) is None
        ):
            return (
                "",
                (),
                "environment_release_invalid",
                f"Corpus {ENVIRONMENT_MANIFEST} is missing required schema_version, name, or sha256 digest",
            )
        env_digest = raw_digest

    if env_digest != expected_env_digest:
        return (
            "",
            (),
            "suite_environment_mismatch",
            f"Corpus suite targets environment {expected_env_digest}, not {env_digest}",
        )

    tool_names: list[str] = []
    tools_path = env_dir / TOOLS
    if tools_path.is_file():
        try:
            raw_tools = json.loads(tools_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return (
                "",
                (),
                "environment_tools_invalid",
                f"Invalid corpus {TOOLS}: {exc}",
            )
        if not isinstance(raw_tools, list):
            return (
                "",
                (),
                "environment_tools_invalid",
                f"Corpus {TOOLS} must be a JSON list",
            )
        for index, entry in enumerate(raw_tools):
            if not isinstance(entry, Mapping) or not isinstance(entry.get("name"), str):
                return (
                    "",
                    (),
                    "environment_tools_invalid",
                    f"Corpus {TOOLS}[{index}] must be an object with a string 'name'",
                )
            tool_names.append(entry["name"])

    return env_digest, tuple(tool_names), "", ""


def _check_corpus_withheld_absent(
    staged: _StagedPackage,
    *,
    environment_dir: Path | None,
) -> CheckResult:
    """Check C4 for ``corpus``: withheld files, blind handles, and shards stay absent from env."""
    withheld_paths: set[str] = set()
    for decision in staged.selection.withheld_files:
        if decision.environment_archive or decision.public_suite or decision.preview:
            return CheckResult(
                CheckId.C4,
                CheckStatus.FAILED,
                "withheld_file_present",
                f"Withheld file {decision.path!r} selected for public output",
            )
        withheld_paths.add(decision.path)

    if environment_dir is not None and environment_dir.is_dir():
        resolved_work = staged.work_dir.resolve()
        resolved_env = environment_dir.resolve()
        for file_path in sorted(resolved_env.rglob("*")):
            if file_path.is_symlink() or not file_path.is_file():
                continue
            rel_work = file_path.relative_to(resolved_work).as_posix()
            rel_env = file_path.relative_to(resolved_env).as_posix()
            name_lower = file_path.name.lower()
            if (
                rel_work in withheld_paths
                or name_lower == "blind.json"
                or name_lower.endswith((".sqlite", ".sqlite.gz"))
            ):
                return CheckResult(
                    CheckId.C4,
                    CheckStatus.FAILED,
                    "withheld_file_present",
                    f"Withheld corpus file {rel_env!r} present in environment release",
                )

    return CheckResult(
        CheckId.C4,
        CheckStatus.PASSED,
        "",
        f"{len(withheld_paths)} withheld file(s) absent from corpus environment release",
    )


def _build_corpus_preview(
    manifest: EnvPackageManifest,
    doc: CorpusDocument,
    roster: CorpusRoster,
    *,
    blind_handles: Sequence[str],
    tool_names: Sequence[str],
) -> EnvPreview:
    """Build a bounded, allowlisted train-only preview without enumerating large rosters."""
    counts = roster.counts()
    held_out_count = counts.get("test", 0) + counts.get("validation", 0)

    train_cards: list[dict[str, Any]] = []
    remaining = MAX_PREVIEW_TASKS
    for group in doc.groups:
        if group.split != TRAIN or remaining <= 0:
            continue
        take = min(group.count, remaining)
        category = str(group.labels.get("family") or manifest.domain.value)
        for ordinal in range(take):
            handle = roster.format_handle(TRAIN, group.key, ordinal)
            train_cards.append(
                {
                    "id": handle,
                    "title": f"{group.key.replace('_', ' ').replace('-', ' ').strip().capitalize()} #{ordinal}",
                    "split": TRAIN,
                    "instruction": f"Corpus task {handle} ({doc.adapter}, group {group.key}).",
                    "category": category,
                    "modalities": [item.value for item in manifest.modalities],
                    "tools": list(tool_names),
                }
            )
        remaining -= take

    withheld_kinds: list[WithheldKind] = []
    if held_out_count > 0:
        withheld_kinds.append(WithheldKind.HELD_OUT_TASKS)
    withheld_kinds.append(WithheldKind.REFERENCE_SOLUTIONS)

    withheld_summary = build_withheld_summary(
        test_tasks=held_out_count,
        kinds=withheld_kinds,
        answer_exposure=manifest.answer_exposure,
    )
    preview = build_preview(
        train_cards,
        withheld=withheld_summary,
        default_modalities=manifest.modalities,
        default_tools=tool_names,
        default_category=manifest.domain.value,
        held_out_keys=blind_handles,
        min_answer_length=MIN_LEAK_ANSWER_LENGTH,
    )
    return validate_preview(
        preview,
        held_out_keys=blind_handles,
        min_answer_length=MIN_LEAK_ANSWER_LENGTH,
    )


def _archive_corpus_release_once(
    *,
    env_dir: Path,
    env_digest: str,
    suite_dir: Path,
    suite_digest: str,
    target_root: Path,
) -> _SealedReleaseDirs:
    target_root.mkdir(parents=True, exist_ok=True)
    staged_env = target_root / "environment"
    staged_suite = target_root / "suite"
    shutil.copytree(env_dir, staged_env)
    shutil.copytree(suite_dir, staged_suite)

    env_archive = target_root / ENVIRONMENT_RELEASE_ARCHIVE
    env_archive_sha = _archive_directory(staged_env, env_archive)
    suite_archive = target_root / SUITE_RELEASE_ARCHIVE
    suite_archive_sha = _archive_directory(staged_suite, suite_archive)

    return _SealedReleaseDirs(
        environment_dir=staged_env,
        environment_digest=env_digest,
        environment_archive=env_archive,
        environment_archive_sha256=env_archive_sha,
        suite_dir=staged_suite,
        suite_digest=suite_digest,
        suite_archive=suite_archive,
        suite_archive_sha256=suite_archive_sha,
        public_suite_dir=None,
        public_suite_digest=None,
        public_suite_archive=None,
        public_suite_archive_sha256=None,
    )


def _certify_corpus(
    staged: _StagedPackage,
    *,
    license_decision: LicenseDecision,
    base_held_out_keys: frozenset[str],
    source_package_path: Path | None,
    output_dir: Path | None,
    scratch: Path,
    hosted: bool,
    environ: Mapping[str, str] | None,
    test_mode: bool,
    task_id: str | None,
) -> CertificationResult:
    """Certify a ``corpus`` package through ``fi.alk.harness.corpora.load_corpus_suite``."""
    manifest = staged.manifest
    assert manifest.corpus is not None
    runtime_kind = RuntimeKind.CORPUS.value
    ctx = _RunContext(
        staged=staged,
        hosting=license_decision.hosting.value,
        output_dir=output_dir,
        environ=environ,
        test_mode=test_mode,
    )

    suite_dir, env_dir, path_code, path_detail = _resolve_corpus_paths(
        staged.work_dir, manifest.corpus.release
    )
    if suite_dir is None:
        return ctx.fail(
            CertificationStatus.BAD_INPUT,
            EXIT_BAD_INPUT,
            path_code,
            path_detail,
        )

    verify_suite_dir, prep_code, prep_detail = _prepare_corpus_verify_suite_dir(
        suite_dir,
        staged_work_dir=staged.work_dir,
        source_package_path=source_package_path,
        scratch=scratch / "corpus_verify_suite",
    )
    if verify_suite_dir is None:
        return ctx.fail(
            CertificationStatus.BAD_INPUT,
            EXIT_BAD_INPUT,
            prep_code,
            prep_detail,
        )

    # C1: Delegate corpus cryptographic & licence verification to load_corpus_suite.
    try:
        suite, doc, blind_handles = load_corpus_suite(
            verify_suite_dir,
            verify_hosted_license=hosted,
        )
    except ReleaseError as exc:
        c1 = CheckResult(CheckId.C1, CheckStatus.FAILED, exc.code, exc.detail)
        return ctx.fail(
            CertificationStatus.REJECTED,
            EXIT_REJECTED,
            exc.code,
            exc.detail,
            checks=[c1],
        )

    effective_license = evaluate_licenses(
        manifest.license.package,
        [*(entry.spdx for entry in manifest.license.data), suite.corpus.license.spdx],
    )
    ctx = _RunContext(
        staged=staged,
        hosting=effective_license.hosting.value,
        output_dir=output_dir,
        environ=environ,
        test_mode=test_mode,
    )
    if not test_mode:
        if not effective_license.allow_certify:
            c1 = CheckResult(
                CheckId.C1,
                CheckStatus.FAILED,
                "license_unverified",
                f"Corpus licence {suite.corpus.license.spdx!r} is not certifiable",
            )
            return ctx.fail(
                CertificationStatus.REJECTED,
                EXIT_REJECTED,
                c1.code,
                c1.detail,
                checks=[c1],
            )
        if hosted and effective_license.hosting is HostingPolicy.BYO_ONLY:
            c1 = CheckResult(
                CheckId.C1,
                CheckStatus.FAILED,
                "license_byo_only",
                f"Corpus licence {suite.corpus.license.spdx!r} is BYO-only and cannot be certified hosted",
            )
            return ctx.fail(
                CertificationStatus.REJECTED,
                EXIT_REJECTED,
                c1.code,
                c1.detail,
                checks=[c1],
            )

    tool_names: tuple[str, ...] = ()
    env_digest = suite.environment.digest
    if env_dir is not None:
        env_digest, tool_names, env_code, env_detail = _load_corpus_env_header_and_tools(
            env_dir,
            expected_env_digest=suite.environment.digest,
        )
        if env_code:
            c1 = CheckResult(CheckId.C1, CheckStatus.FAILED, env_code, env_detail)
            return ctx.fail(
                CertificationStatus.REJECTED,
                EXIT_REJECTED,
                env_code,
                env_detail,
                checks=[c1],
            )

    roster = CorpusRoster(doc.snapshot, doc.groups, blind_handles=blind_handles)
    total_tasks = len(roster)
    if total_tasks < 1:
        c1 = CheckResult(
            CheckId.C1,
            CheckStatus.FAILED,
            "corpus_empty",
            "Corpus roster contains zero tasks",
        )
        return ctx.fail(
            CertificationStatus.REJECTED,
            EXIT_REJECTED,
            c1.code,
            c1.detail,
            checks=[c1],
        )

    c1 = CheckResult(
        CheckId.C1,
        CheckStatus.PASSED,
        "",
        (
            f"Verified corpus suite {suite.name!r} "
            f"(adapter={doc.adapter}, license={suite.corpus.license.spdx}, "
            f"tasks={total_tasks}, blind={len(blind_handles)})"
        ),
    )

    if task_id is not None and task_id not in roster:
        return ctx.fail(
            CertificationStatus.BAD_INPUT,
            EXIT_BAD_INPUT,
            "task_not_found",
            f"Task {task_id!r} not found in corpus roster",
            checks=[c1],
        )

    sample_summary = SampleSummary(
        checked=1 if task_id is not None else total_tasks,
        total=total_tasks,
        seed=staged.package_digest,
    )

    # C7: Declared [splits] match the verified CorpusRoster counts and preserve fork splits.
    counts = roster.counts()
    actual_train = counts.get("train", 0)
    actual_val = counts.get("validation", 0)
    actual_test = counts.get("test", 0)
    expected_train = manifest.splits.train
    expected_val = manifest.splits.validation or 0
    expected_test = manifest.splits.test

    if (
        actual_train != expected_train
        or actual_val != expected_val
        or actual_test != expected_test
    ):
        c7 = CheckResult(
            CheckId.C7,
            CheckStatus.FAILED,
            "splits_count_mismatch",
            (
                f"Declared splits (train={expected_train}, validation={expected_val}, test={expected_test}) "
                f"do not match corpus roster (train={actual_train}, validation={actual_val}, test={actual_test})"
            ),
        )
    elif any(roster.get(key) == TRAIN for key in base_held_out_keys):
        c7 = CheckResult(
            CheckId.C7,
            CheckStatus.FAILED,
            "fork_split_leak",
            "Base held-out corpus handle cannot move into fork train split",
        )
    else:
        c7 = CheckResult(
            CheckId.C7,
            CheckStatus.PASSED,
            "",
            (
                f"{total_tasks} tasks across corpus splits matching declared counts "
                f"(train={actual_train}, validation={actual_val}, test={actual_test})"
            ),
        )

    # C4: Withheld files, blind.json, and shard files stay absent from environment release.
    c4 = _check_corpus_withheld_absent(staged, environment_dir=env_dir)

    # C5: Held-out blind handles must not leak into environment files or public group labels.
    leak_locations: list[str] = []
    if blind_handles:
        if env_dir is not None and env_dir.is_dir():
            env_scan = scan_directory_for_leaks(
                env_dir,
                held_out_keys=blind_handles,
                min_answer_length=MIN_LEAK_ANSWER_LENGTH,
            )
            leak_locations.extend(sorted({hit.location for hit in env_scan.hits}))
        label_texts = {
            f"group[{group.split}:{group.key}].labels": json.dumps(
                group.labels, sort_keys=True, ensure_ascii=False
            )
            for group in doc.groups
            if group.labels
        }
        if label_texts:
            label_scan = scan_texts_for_leaks(
                label_texts,
                held_out_keys=blind_handles,
                min_answer_length=MIN_LEAK_ANSWER_LENGTH,
            )
            leak_locations.extend(sorted({hit.location for hit in label_scan.hits}))

    if leak_locations:
        c5 = CheckResult(
            CheckId.C5,
            CheckStatus.FAILED,
            "withheld_leak",
            f"Held-out blind handle leaked into: {', '.join(leak_locations[:5])}",
        )
    else:
        c5 = CheckResult(
            CheckId.C5,
            CheckStatus.PASSED,
            "",
            "No blind handles leaked into corpus environment or public group labels",
        )

    if test_mode:
        return ctx.finalize(
            checks=(c1, c4, c5, c7),
            sample=sample_summary,
            runtime_kind=runtime_kind,
            short_answers=0,
            judge_only_tasks=0,
            preview=None,
            sealed=None,
        )

    # C8: Build and validate bounded, allowlisted train-only preview.
    preview: EnvPreview | None = None
    try:
        preview = _build_corpus_preview(
            manifest,
            doc,
            roster,
            blind_handles=blind_handles,
            tool_names=tool_names,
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
            c5 = CheckResult(CheckId.C5, CheckStatus.FAILED, "withheld_leak", str(exc))
    except PreviewValidationError as exc:
        c8 = CheckResult(CheckId.C8, CheckStatus.FAILED, "preview_invalid", str(exc))

    # C6: Independently re-verify via load_corpus_suite and archive twice for determinism.
    sealed_first: _SealedReleaseDirs | None = None
    if env_dir is not None:
        sealed_first = _archive_corpus_release_once(
            env_dir=env_dir,
            env_digest=env_digest,
            suite_dir=verify_suite_dir,
            suite_digest=suite.digest,
            target_root=scratch / "corpus_seal_1",
        )

    try:
        suite_second, doc_second, blind_second = load_corpus_suite(
            verify_suite_dir,
            verify_hosted_license=hosted,
        )
        deterministic = (
            suite_second.digest == suite.digest
            and doc_second.snapshot == doc.snapshot
            and blind_second == blind_handles
        )
        if deterministic and sealed_first is not None and env_dir is not None:
            sealed_second = _archive_corpus_release_once(
                env_dir=env_dir,
                env_digest=env_digest,
                suite_dir=verify_suite_dir,
                suite_digest=suite_second.digest,
                target_root=scratch / "corpus_seal_2",
            )
            deterministic = (
                sealed_first.environment_archive_sha256
                == sealed_second.environment_archive_sha256
                and sealed_first.suite_archive_sha256
                == sealed_second.suite_archive_sha256
            )
        if deterministic:
            c6 = CheckResult(
                CheckId.C6,
                CheckStatus.PASSED,
                "",
                "Verifying and archiving twice produced identical corpus release digests",
            )
        else:
            c6 = CheckResult(
                CheckId.C6,
                CheckStatus.FAILED,
                "digest_changed",
                "Verifying corpus release twice produced different digests or archives",
            )
    except ReleaseError as exc:
        c6 = CheckResult(CheckId.C6, CheckStatus.FAILED, exc.code, exc.detail)

    releases_override = (
        ReleaseDigests(environment=env_digest, suite=suite.digest)
        if sealed_first is None
        else None
    )
    return ctx.finalize(
        checks=(c1, c4, c5, c6, c7, c8),
        sample=sample_summary,
        runtime_kind=runtime_kind,
        short_answers=0,
        judge_only_tasks=0,
        preview=preview,
        sealed=sealed_first,
        releases=releases_override,
    )


def _summarize_checks(
    checks: Sequence[CheckResult],
) -> tuple[CertificationStatus, int, str, str]:
    failed = [check for check in checks if check.status is CheckStatus.FAILED]
    if failed:
        split_leak = next(
            (check for check in failed if check.code == "fork_split_leak"),
            None,
        )
        first = split_leak if split_leak is not None else failed[0]
        return (
            CertificationStatus.REJECTED,
            EXIT_REJECTED,
            first.code or f"{first.id.value.lower()}_failed",
            first.detail,
        )
    unmeasured = [check for check in checks if check.status is CheckStatus.UNMEASURED]
    if unmeasured:
        first = unmeasured[0]
        return (
            CertificationStatus.UNMEASURED,
            EXIT_UNMEASURED,
            first.code or f"{first.id.value.lower()}_unmeasured",
            first.detail,
        )
    return CertificationStatus.CERTIFIED, EXIT_CERTIFIED, "", ""


def _run_certification(
    package: str | Path,
    *,
    output_dir: str | Path | None,
    base: str | Path | None,
    hosted: bool,
    max_sample: int,
    reference_runs: int,
    postgres_dsn: str | None,
    environ: Mapping[str, str] | None,
    expected_digest: str | None,
    bundle_certifier: Callable[[list[str]], int] | None,
    test_mode: bool,
    task_id: str | None,
    extra_base_held_out_ids: Iterable[str] = (),
    materialized_out: Path | None = None,
    fork_meta_out: dict[str, Any] | None = None,
    preserved_pw_env_dir: Path | None = None,
    preserved_pw_world_files: Mapping[str, bytes] | None = None,
    preserve_rp_env: bool = False,
    base_preverified: bool = False,
    grader_user: str | None = None,
) -> CertificationResult:
    effective_hosted = bool(hosted) or is_hosted_or_sandbox_process(environ)
    package_path = Path(package)
    out_path = None if output_dir is None or test_mode else Path(output_dir)
    base_path = None if base is None else Path(base)

    out_err_code, out_err_detail = _validate_output_dir(
        out_path,
        package_path=package_path,
        base_path=base_path,
    )
    if out_err_code:
        return _error_result(
            status=CertificationStatus.BAD_INPUT,
            exit_code=EXIT_BAD_INPUT,
            error_code=out_err_code,
            error_detail=out_err_detail,
            output_dir=None,
            environ=environ,
            write_output=False,
        )

    if not test_mode and task_id is not None:
        return _error_result(
            status=CertificationStatus.BAD_INPUT,
            exit_code=EXIT_BAD_INPUT,
            error_code="invalid_task_id",
            error_detail="Single-task runs are reserved for test mode (use test_package)",
            output_dir=out_path,
            environ=environ,
            write_output=not test_mode,
        )
    if isinstance(max_sample, bool) or max_sample < 1 or (
        not test_mode and max_sample != MAX_SAMPLE_TASKS
    ):
        detail = (
            f"max_sample must be >= 1, got {max_sample}"
            if test_mode or isinstance(max_sample, bool) or max_sample < 1
            else (
                f"Certification requires max_sample == {MAX_SAMPLE_TASKS}, got {max_sample} "
                "(reduced sampling is reserved for test mode)"
            )
        )
        return _error_result(
            status=CertificationStatus.BAD_INPUT,
            exit_code=EXIT_BAD_INPUT,
            error_code="invalid_max_sample",
            error_detail=detail,
            output_dir=out_path,
            environ=environ,
            write_output=not test_mode,
        )
    if isinstance(reference_runs, bool) or reference_runs < 1 or (
        not test_mode and reference_runs < DEFAULT_REFERENCE_RUNS
    ):
        detail = (
            f"reference_runs must be >= 1, got {reference_runs}"
            if test_mode or isinstance(reference_runs, bool) or reference_runs < 1
            else (
                f"Certification requires reference_runs >= {DEFAULT_REFERENCE_RUNS}, "
                f"got {reference_runs} (reduced reference runs are reserved for test mode)"
            )
        )
        return _error_result(
            status=CertificationStatus.BAD_INPUT,
            exit_code=EXIT_BAD_INPUT,
            error_code="invalid_reference_runs",
            error_detail=detail,
            output_dir=out_path,
            environ=environ,
            write_output=not test_mode,
        )

    with tempfile.TemporaryDirectory(prefix="alk-env-certify-") as scratch_str:
        scratch = Path(scratch_str)
        staged, stage_code, stage_detail = _stage_package_source(
            package_path,
            scratch,
            expected_digest=expected_digest,
        )
        if staged is None:
            return _error_result(
                status=CertificationStatus.BAD_INPUT,
                exit_code=EXIT_BAD_INPUT,
                error_code=stage_code,
                error_detail=stage_detail,
                output_dir=out_path,
                environ=environ,
                write_output=not test_mode,
            )

        license_decision, lic_code, lic_detail = _check_license_policy(
            staged.manifest,
            hosted=effective_hosted,
            enforce_certify_gate=not test_mode,
        )
        if lic_code:
            return _error_result(
                status=CertificationStatus.REJECTED,
                exit_code=EXIT_REJECTED,
                error_code=lic_code,
                error_detail=lic_detail,
                manifest=staged.manifest,
                package_digest=staged.package_digest,
                hosting=license_decision.hosting.value,
                output_dir=out_path,
                environ=environ,
                write_output=not test_mode,
            )

        normalized_extra_held_out = tuple(
            sorted(
                {
                    key.strip()
                    for key in extra_base_held_out_ids
                    if isinstance(key, str) and key.strip()
                }
            )
        )
        base_held_out: frozenset[str] = frozenset(normalized_extra_held_out)
        active_preserved_pw_env_dir: Path | None = (
            Path(preserved_pw_env_dir) if preserved_pw_env_dir is not None else None
        )
        active_preserved_pw_world_files: Mapping[str, bytes] | None = (
            preserved_pw_world_files
        )
        active_preserve_rp_env = bool(preserve_rp_env)
        mat_dir_ready: Path | None = None

        if staged.manifest.base is None and base_path is not None:
            return _error_result(
                status=CertificationStatus.BAD_INPUT,
                exit_code=EXIT_BAD_INPUT,
                error_code="unexpected_base",
                error_detail="--base was provided, but alk-env.toml declares no [base] table",
                manifest=staged.manifest,
                package_digest=staged.package_digest,
                hosting=license_decision.hosting.value,
                output_dir=out_path,
                environ=environ,
                write_output=not test_mode,
            )

        if (
            staged.manifest.base is not None
            and base_path is None
            and not base_preverified
        ):
            return _error_result(
                status=CertificationStatus.BAD_INPUT,
                exit_code=EXIT_BAD_INPUT,
                error_code="base_required",
                error_detail=(
                    f"Package declares [base] ({staged.manifest.base.ref}); "
                    "pass --base <path> to verify base digest, licence, and held-out splits."
                ),
                manifest=staged.manifest,
                package_digest=staged.package_digest,
                hosting=license_decision.hosting.value,
                output_dir=out_path,
                environ=environ,
                write_output=not test_mode,
            )

        if (
            staged.manifest.base is not None
            and base_path is not None
            and staged.manifest.kind in (PackageKind.PYTHON_WHEEL, PackageKind.RELEASE_PAIR)
        ):
            from . import fork as envkit_fork

            mat_dir = scratch / "fork_materialized"
            preserved_out = None if test_mode else (scratch / "fork_preserved_env")
            try:
                (
                    materialized,
                    active_preserved_pw_env_dir,
                    active_preserved_pw_world_files,
                ) = envkit_fork._materialize_fork_for_certification(
                    staged.work_dir,
                    base_path,
                    mat_dir,
                    preserved_env_dir=preserved_out,
                    base_held_out_ids=normalized_extra_held_out,
                    hosted=effective_hosted,
                    environ=environ,
                )
            except envkit_fork.ForkError as exc:
                fork_status = (
                    CertificationStatus.BAD_INPUT
                    if exc.exit_code == EXIT_BAD_INPUT
                    else (
                        CertificationStatus.UNMEASURED
                        if exc.exit_code == EXIT_UNMEASURED
                        else CertificationStatus.REJECTED
                    )
                )
                return _error_result(
                    status=fork_status,
                    exit_code=exc.exit_code,
                    error_code=exc.code or "fork_invalid",
                    error_detail=exc.what,
                    manifest=staged.manifest,
                    package_digest=staged.package_digest,
                    hosting=license_decision.hosting.value,
                    output_dir=out_path,
                    environ=environ,
                    write_output=not test_mode,
                )

            if materialized.manifest.kind is PackageKind.PYTHON_WHEEL:
                assert materialized.manifest.entrypoints is not None
                for required_field in ("tasks", "verifier", "reference"):
                    if getattr(materialized.manifest.entrypoints, required_field) is None:
                        return _error_result(
                            status=CertificationStatus.BAD_INPUT,
                            exit_code=EXIT_BAD_INPUT,
                            error_code=f"fork_{required_field}_required",
                            error_detail=(
                                f"fork is missing entrypoints.{required_field}; "
                                f"a fork never inherits its base's withheld {required_field}."
                            ),
                            manifest=materialized.manifest,
                            package_digest=materialized.package_digest,
                            hosting=license_decision.hosting.value,
                            output_dir=out_path,
                            environ=environ,
                            write_output=not test_mode,
                        )

            license_decision, lic_code, lic_detail = _check_license_policy(
                materialized.manifest,
                hosted=effective_hosted,
                enforce_certify_gate=not test_mode,
            )
            if lic_code:
                return _error_result(
                    status=CertificationStatus.REJECTED,
                    exit_code=EXIT_REJECTED,
                    error_code=lic_code,
                    error_detail=lic_detail,
                    manifest=materialized.manifest,
                    package_digest=materialized.package_digest,
                    hosting=license_decision.hosting.value,
                    output_dir=out_path,
                    environ=environ,
                    write_output=not test_mode,
                )

            mat_selection = select(mat_dir, materialized.manifest)
            staged = _StagedPackage(
                manifest=materialized.manifest,
                package_digest=materialized.package_digest,
                selection=mat_selection,
                work_dir=mat_dir,
            )
            base_held_out = base_held_out | materialized.base_held_out_keys
            active_preserve_rp_env = (
                materialized.manifest.kind is PackageKind.RELEASE_PAIR
            )
            mat_dir_ready = mat_dir
            if fork_meta_out is not None:
                fork_meta_out["lineage_mode"] = materialized.lineage_mode
                fork_meta_out["base_ref"] = materialized.base_ref
                fork_meta_out["base_digest"] = materialized.base_digest
                fork_meta_out["package_digest"] = materialized.package_digest
        elif base_path is not None:
            validated_base_held_out, base_code, base_detail, base_exit = (
                _validate_base_package(
                    staged.manifest,
                    base_path,
                    scratch,
                    hosted=effective_hosted,
                    environ=environ,
                )
            )
            if base_code:
                base_status = (
                    CertificationStatus.BAD_INPUT
                    if base_exit == EXIT_BAD_INPUT
                    else (
                        CertificationStatus.UNMEASURED
                        if base_exit == EXIT_UNMEASURED
                        else CertificationStatus.REJECTED
                    )
                )
                return _error_result(
                    status=base_status,
                    exit_code=base_exit,
                    error_code=base_code,
                    error_detail=base_detail,
                    manifest=staged.manifest,
                    package_digest=staged.package_digest,
                    hosting=license_decision.hosting.value,
                    output_dir=out_path,
                    environ=environ,
                    write_output=not test_mode,
                )
            base_held_out = base_held_out | validated_base_held_out

        kind = staged.manifest.kind
        if kind is PackageKind.PYTHON_WHEEL:
            cert_res = _certify_python_wheel(
                staged,
                license_decision=license_decision,
                base_held_out_keys=base_held_out,
                output_dir=out_path,
                scratch=scratch,
                hosted=effective_hosted,
                max_sample=max_sample,
                reference_runs=reference_runs,
                environ=environ,
                test_mode=test_mode,
                task_id=task_id,
                preserved_environment_dir=active_preserved_pw_env_dir,
                world_files_override=active_preserved_pw_world_files,
            )
        elif kind is PackageKind.RELEASE_PAIR:
            cert_res = _certify_release_pair(
                staged,
                license_decision=license_decision,
                base_held_out_keys=base_held_out,
                output_dir=out_path,
                scratch=scratch,
                hosted=effective_hosted,
                max_sample=max_sample,
                reference_runs=reference_runs,
                postgres_dsn=postgres_dsn,
                environ=environ,
                test_mode=test_mode,
                task_id=task_id,
                preserve_environment=active_preserve_rp_env,
            )
        elif kind is PackageKind.BUNDLE_V2:
            cert_res = _certify_bundle_v2(
                staged,
                license_decision=license_decision,
                output_dir=out_path,
                scratch=scratch,
                hosted=effective_hosted,
                environ=environ,
                test_mode=test_mode,
                bundle_certifier=bundle_certifier,
            )
        elif kind is PackageKind.HARBOR:
            cert_res = _certify_harbor(
                staged,
                license_decision=license_decision,
                base_held_out_keys=base_held_out,
                output_dir=out_path,
                scratch=scratch,
                hosted=effective_hosted,
                max_sample=max_sample,
                reference_runs=reference_runs,
                environ=environ,
                test_mode=test_mode,
                task_id=task_id,
                grader_user=grader_user,
            )
        else:
            cert_res = _certify_corpus(
                staged,
                license_decision=license_decision,
                base_held_out_keys=base_held_out,
                source_package_path=package_path,
                output_dir=out_path,
                scratch=scratch,
                hosted=effective_hosted,
                environ=environ,
                test_mode=test_mode,
                task_id=task_id,
            )

        if (
            not test_mode
            and cert_res.status is CertificationStatus.CERTIFIED
            and materialized_out is not None
            and mat_dir_ready is not None
        ):
            _commit_staged_directory(mat_dir_ready, materialized_out, overwrite=True)

        return cert_res


def certify_package(
    package: str | Path,
    *,
    output_dir: str | Path | None = None,
    base: str | Path | None = None,
    hosted: bool = False,
    max_sample: int = MAX_SAMPLE_TASKS,
    reference_runs: int = DEFAULT_REFERENCE_RUNS,
    postgres_dsn: str | None = None,
    environ: Mapping[str, str] | None = None,
    expected_digest: str | None = None,
    bundle_certifier: Callable[[list[str]], int] | None = None,
    grader_user: str | None = None,
) -> CertificationResult:
    """Certify an ALK environment package (checks C1 to C8) locally or hosted."""
    return _run_certification(
        package,
        output_dir=output_dir,
        base=base,
        hosted=hosted,
        max_sample=max_sample,
        reference_runs=reference_runs,
        postgres_dsn=postgres_dsn,
        environ=environ,
        expected_digest=expected_digest,
        bundle_certifier=bundle_certifier,
        test_mode=False,
        task_id=None,
        grader_user=grader_user,
    )


def test_package(
    package: str | Path,
    *,
    task_id: str | None = None,
    base: str | Path | None = None,
    max_tasks: int = DEFAULT_TEST_MAX_TASKS,
    reference_runs: int = 1,
    environ: Mapping[str, str] | None = None,
    expected_digest: str | None = None,
    bundle_certifier: Callable[[list[str]], int] | None = None,
    grader_user: str | None = None,
) -> CertificationResult:
    """Run fast local checks C1 to C5 on up to ``max_tasks`` tasks without writing to disk."""
    return _run_certification(
        package,
        output_dir=None,
        base=base,
        hosted=False,
        max_sample=max_tasks,
        reference_runs=reference_runs,
        postgres_dsn=None,
        environ=environ,
        expected_digest=expected_digest,
        bundle_certifier=bundle_certifier,
        test_mode=True,
        task_id=task_id,
        grader_user=grader_user,
    )


test_package.__test__ = False  # type: ignore[attr-defined]
