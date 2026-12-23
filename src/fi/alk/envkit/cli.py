from __future__ import annotations

import argparse
import importlib
import json
import os
import secrets
import shutil
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Dict, Final, List, Optional

from pydantic import ValidationError

from fi.alk import release_registry
from fi.alk.environments import designed
from fi.alk.extensions.discovery import discover_environments
from fi.alk.harness.releases import (
    ENVIRONMENT_MANIFEST,
    SUITE_MANIFEST,
    ReleaseError,
    load_environment_release,
    seal_environment_release,
    seal_suite_release,
)
from fi.alk.harness.world import handler_host

from . import fork, hub
from .certify import (
    EXIT_BAD_INPUT,
    EXIT_CERTIFIED,
    EXIT_UNMEASURED,
    CertificationResult,
    CheckStatus,
    certify_package,
    scoped_handler_isolation,
    test_package,
)
from .host import IsolationError, IsolationMode, resolve_isolation_mode
from .licenses import HostingPolicy, evaluate_licenses
from .manifest import (
    MANIFEST_FILENAME,
    EnvPackageManifest,
    ManifestError,
    PackageKind,
    load_manifest,
)

TEMPLATES_DIR: Final[Path] = Path(__file__).resolve().parent / "templates"
SKILL_PATH: Final[Path] = Path(__file__).resolve().parent / "skill" / "SKILL.md"
SKILL_DESTINATIONS: Final[tuple[Path, ...]] = (
    Path(".claude/skills/alk-env/SKILL.md"),
    Path("AGENTS.md"),
    Path(".cursor/rules/alk-env.mdc"),
)
LOOPBACK_HOST: Final[str] = "127.0.0.1"
DEFAULT_SERVE_PORT: Final[int] = 8788

_INIT_SKIP_DIRS: Final[frozenset[str]] = frozenset({"__pycache__"})
_INIT_SKIP_SUFFIXES: Final[tuple[str, ...]] = (".pyc", ".pyo")
_ARCHIVE_SUFFIXES: Final[tuple[str, ...]] = (
    ".tar.gz",
    ".tgz",
    ".tar.bz2",
    ".tar.xz",
    ".tar",
    ".zip",
)
_DEFAULT_CERTIFY_SUFFIX: Final[str] = ".certified"


class EnvCommand(str, Enum):
    INIT = "init"
    DOCTOR = "doctor"
    TEST = "test"
    CERTIFY = "certify"
    SERVE = "serve"
    LIST = "list"


class EnvTemplate(str, Enum):
    PYTHON = "python"
    HARBOR = "harbor"
    CORPUS = "corpus"
    CUA = "cua"
    AGENT = "agent"


class DoctorCheckStatus(str, Enum):
    PASSED = "passed"
    FAILED = "failed"


class EnvCliError(RuntimeError):
    """Actionable CLI error carrying what happened and what to run next."""

    def __init__(self, what: str, next_step: str, *, exit_code: int = EXIT_BAD_INPUT) -> None:
        super().__init__(what)
        self.what = what
        self.next_step = next_step
        self.exit_code = exit_code


class _EnvArgParseError(Exception):
    def __init__(self, message: str, *, prog: str) -> None:
        super().__init__(message)
        self.message = message
        self.prog = prog


class _EnvArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # type: ignore[override]
        raise _EnvArgParseError(message, prog=self.prog)


@dataclass
class ServeHandle:
    app: Any
    host: str
    port: int
    api_key: str
    secret_key: str
    environments: tuple[str, ...]
    _cleanup: Callable[[], None]
    _closed: bool = False

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._cleanup()


def _emit_error(prefix: str, what: str, next_step: str) -> None:
    print(f"{prefix}: {what}", file=sys.stderr)
    print(f"Next: {next_step}", file=sys.stderr)


def _isolation_next_step(target_label: str | None = None) -> str:
    doctor_command = f"alk env doctor {target_label}" if target_label else "alk env doctor"
    return (
        "set ALK_HANDLER_ISOLATION=process (or namespace on Linux) "
        f"and run '{doctor_command}'."
    )


def generate_throwaway_key_pair() -> tuple[str, str]:
    """Generate two distinct throwaway keys matching trainer._headers."""
    api_key = f"alk_local_key_{secrets.token_urlsafe(18)}"
    secret_key = f"alk_local_secret_{secrets.token_urlsafe(18)}"
    return api_key, secret_key


def _try_load_python_wheel_serve_backend() -> tuple[Any, Any] | None:
    try:
        runner_module = importlib.import_module("fi.alk.envkit.runner")
        bench_module = importlib.import_module("fi.alk.harness.bench_releases")
        runner_cls = getattr(runner_module, "PackageTaskRunner")
        bench_cls = getattr(bench_module, "BenchReleases")
    except (ImportError, AttributeError):
        return None
    return runner_cls, bench_cls


def _missing_python_wheel_serve_backend_error(package_dir: str | Path) -> EnvCliError:
    return EnvCliError(
        "serving python_wheel packages requires fi.alk.envkit.runner.PackageTaskRunner "
        "and fi.alk.harness.bench_releases.BenchReleases, which could not be loaded.",
        f"run 'alk env test {package_dir}' or 'alk env certify {package_dir}' locally, "
        "or serve a release_pair package.",
    )


def _safe_extract_archive(archive_path: Path, destination: Path) -> None:
    resolved_dest = destination.resolve()
    resolved_dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive_path, mode="r:gz") as archive:
        for member in archive.getmembers():
            if member.issym() or member.islnk() or member.isdev():
                raise EnvCliError(
                    f"refusing unsafe archive entry {member.name!r} while preparing local server.",
                    "re-certify the package with 'alk env certify' and try again.",
                )
            target = (resolved_dest / member.name).resolve()
            if target != resolved_dest and resolved_dest not in target.parents:
                raise EnvCliError(
                    f"refusing path-traversal archive entry {member.name!r}.",
                    "re-certify the package with 'alk env certify' and try again.",
                )
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            extracted = archive.extractfile(member)
            if extracted is not None:
                target.write_bytes(extracted.read())


def _load_release_pair_releases(
    package_dir: Path,
    manifest: EnvPackageManifest,
    *,
    isolation_mode: IsolationMode | None = None,
) -> tuple[Any, Callable[[], None]]:
    from fi.alk.harness.bundle_releases import BundleReleases

    if manifest.release is None:
        raise EnvCliError(
            "release_pair manifest is missing [release].root.",
            f"fix alk-env.toml and run 'alk env doctor {package_dir}'.",
        )
    package_root = package_dir.resolve()
    release_root = (package_root / manifest.release.root).resolve()
    if release_root != package_root and package_root not in release_root.parents:
        raise EnvCliError(
            f"[release].root {manifest.release.root!r} escapes the package directory.",
            f"set [release].root inside the package and run 'alk env doctor {package_dir}'.",
        )

    is_presealed = (
        (release_root / "environment" / ENVIRONMENT_MANIFEST).is_file()
        and (release_root / "suite" / SUITE_MANIFEST).is_file()
    )
    is_designed = (
        (release_root / designed.SPEC).is_file()
        and (release_root / designed.SUITE).is_dir()
    )

    scratch_dir: tempfile.TemporaryDirectory[str] | None = None
    try:
        resolved_mode = (
            resolve_isolation_mode(hosted=False)
            if isolation_mode is None
            else isolation_mode
        )
        with scoped_handler_isolation(resolved_mode):
            if is_presealed:
                env_dir = release_root / "environment"
                suite_dir = release_root / "suite"
            elif is_designed:
                scratch_dir = tempfile.TemporaryDirectory(prefix="alk-env-serve-")
                scratch_root = Path(scratch_dir.name)
                env_dir = scratch_root / "environment"
                suite_dir = scratch_root / "suite"
                designed.build_environment(release_root, env_dir)
                built_env = load_environment_release(env_dir)
                seal_environment_release(
                    env_dir,
                    name=built_env.name,
                    derived_from=built_env.provenance.derived_from,
                    metadata=built_env.metadata,
                )
                suite_src = release_root / designed.SUITE
                shutil.copytree(
                    suite_src,
                    suite_dir,
                    ignore=shutil.ignore_patterns(designed.POLICY_PROFILE, "__pycache__"),
                )
                profile_path = suite_src / designed.POLICY_PROFILE
                policy_profile = (
                    json.loads(profile_path.read_text(encoding="utf-8"))
                    if profile_path.is_file()
                    else {}
                )
                seal_suite_release(
                    suite_dir,
                    name=f"{built_env.name}_base",
                    environment_root=env_dir,
                    policy_profile=policy_profile,
                )
            else:
                raise EnvCliError(
                    f"release_pair directory {release_root} has neither presealed environment/suite "
                    f"releases nor designed source ({designed.SPEC} and {designed.SUITE}/).",
                    f"run 'alk env certify {package_dir}' or 'alk env doctor {package_dir}' to verify the release layout.",
                )

            releases = BundleReleases([(env_dir, suite_dir)])
    except EnvCliError:
        if scratch_dir is not None:
            scratch_dir.cleanup()
        raise
    except (IsolationError, handler_host.HandlerHostError) as exc:
        if scratch_dir is not None:
            scratch_dir.cleanup()
        raise EnvCliError(
            f"isolation_unavailable: failed to load release_pair from {release_root}: {exc}",
            _isolation_next_step(str(package_dir)),
            exit_code=EXIT_UNMEASURED,
        ) from exc
    except (ReleaseError, OSError, ValueError) as exc:
        if scratch_dir is not None:
            scratch_dir.cleanup()
        raise EnvCliError(
            f"failed to load release_pair from {release_root}: {exc}",
            f"run 'alk env certify {package_dir}' or 'alk env doctor {package_dir}' to diagnose the package.",
        ) from exc

    def _cleanup() -> None:
        releases.close()
        if scratch_dir is not None:
            scratch_dir.cleanup()

    return releases, _cleanup


def _load_python_wheel_releases(
    package_dir: Path,
    *,
    expected_digest: str | None = None,
) -> tuple[Any, Callable[[], None]]:
    backend = _try_load_python_wheel_serve_backend()
    if backend is None:
        raise _missing_python_wheel_serve_backend_error(package_dir)
    _, bench_releases_cls = backend
    scratch_dir = tempfile.TemporaryDirectory(prefix="alk-env-serve-wheel-")
    scratch_root = Path(scratch_dir.name)
    cert_out = scratch_root / "certified"
    bundle_root = scratch_root / "bundle"
    try:
        result = certify_package(
            package_dir,
            output_dir=cert_out,
            expected_digest=expected_digest,
        )
        if result.exit_code != EXIT_CERTIFIED:
            what, next_step = _certify_failure_message(
                result, str(package_dir), is_test=False
            )
            raise EnvCliError(
                f"cannot serve python_wheel before certification passes: {what}",
                next_step,
            )
        if (
            result.environment_archive_path is None
            or result.suite_archive_path is None
        ):
            raise EnvCliError(
                "certification did not produce environment and suite release archives.",
                f"run 'alk env certify {package_dir} --out <dir>' to inspect outputs.",
            )
        _safe_extract_archive(result.environment_archive_path, bundle_root / "environment")
        _safe_extract_archive(result.suite_archive_path, bundle_root / "suite")
        releases = bench_releases_cls(bundle_root)
    except EnvCliError:
        scratch_dir.cleanup()
        raise
    except (ReleaseError, OSError, ValueError) as exc:
        scratch_dir.cleanup()
        raise EnvCliError(
            f"failed to start python_wheel server from {package_dir}: {exc}",
            f"run 'alk env certify {package_dir}' to verify the package.",
        ) from exc

    def _cleanup() -> None:
        close_fn = getattr(releases, "close", None)
        if callable(close_fn):
            close_fn()
        scratch_dir.cleanup()

    return releases, _cleanup


def build_serve_app(
    package_dir: str | Path,
    *,
    host: str = LOOPBACK_HOST,
    port: int = DEFAULT_SERVE_PORT,
    expected_digest: str | None = None,
    trust: str | None = None,
) -> ServeHandle:
    """Build the local loopback FastAPI app backed by ``ors_router``."""
    if host != LOOPBACK_HOST:
        raise EnvCliError(
            f"refusing to bind alk env serve to non-loopback host {host!r}; "
            f"local serving listens on {LOOPBACK_HOST} only.",
            f"re-run with '--host {LOOPBACK_HOST}' or omit '--host'.",
        )
    if not 1 <= port <= 65535:
        raise EnvCliError(
            f"invalid port {port}; port must be between 1 and 65535.",
            f"pass a port between 1 and 65535 (default {DEFAULT_SERVE_PORT}).",
        )
    if expected_digest is not None and trust is not None and expected_digest != trust:
        raise EnvCliError(
            "conflicting expected_digest and trust digests provided to build_serve_app.",
            "pass one matching sha256:<hex> digest.",
        )

    target_dir = Path(package_dir).expanduser()
    if not target_dir.is_dir():
        raise EnvCliError(
            f"package directory not found: {package_dir}",
            "pass an existing environment directory or run 'alk env init <dir>' first.",
        )

    effective_trust = expected_digest if expected_digest is not None else trust
    verified_digest = hub.verify_execution_trust(target_dir, trust=effective_trust)

    manifest_path = target_dir / MANIFEST_FILENAME
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise EnvCliError(
            f"{MANIFEST_FILENAME} not found in {target_dir}.",
            f"run 'alk env doctor {package_dir}' or 'alk env init <dir>' to create a package.",
        )
    try:
        manifest = load_manifest(manifest_path)
    except (ManifestError, ValidationError, OSError) as exc:
        raise EnvCliError(
            f"invalid {MANIFEST_FILENAME} in {target_dir}: {exc}",
            f"fix {MANIFEST_FILENAME} and run 'alk env doctor {package_dir}'.",
        ) from exc

    if manifest.kind is PackageKind.PYTHON_WHEEL:
        if _try_load_python_wheel_serve_backend() is None:
            raise _missing_python_wheel_serve_backend_error(package_dir)
    elif manifest.kind is not PackageKind.RELEASE_PAIR:
        raise EnvCliError(
            f"local serving is not supported for '{manifest.kind.value}' packages yet.",
            f"run 'alk env test {package_dir}' or 'alk env certify {package_dir}' to validate this package.",
        )

    if not _doctor_module_available("fastapi"):
        raise EnvCliError(
            "alk env serve requires FastAPI from the 'env' extra.",
            "run \"pip install 'agent-learning-kit[env]'\" and try again.",
        )

    try:
        fastapi = importlib.import_module("fastapi")
        from fi.alk.harness.ors_adapter import SessionStore
        from fi.alk.harness.ors_routes import ors_router
    except ImportError as exc:
        raise EnvCliError(
            f"alk env serve requires the 'env' extra ({exc}).",
            "run \"pip install 'agent-learning-kit[env]'\" and try again.",
        ) from exc

    try:
        isolation_mode = resolve_isolation_mode(hosted=False)
    except IsolationError as exc:
        raise EnvCliError(
            f"isolation_unavailable: {exc}",
            _isolation_next_step(str(package_dir)),
            exit_code=EXIT_UNMEASURED,
        ) from exc

    if manifest.kind is PackageKind.RELEASE_PAIR:
        releases, cleanup = _load_release_pair_releases(
            target_dir,
            manifest,
            isolation_mode=isolation_mode,
        )
    else:
        releases, cleanup = _load_python_wheel_releases(
            target_dir,
            expected_digest=verified_digest,
        )

    api_key, secret_key = generate_throwaway_key_pair()
    sessions = SessionStore()

    def _authorize(
        x_api_key: str | None = fastapi.Header(default=None, alias="X-Api-Key"),
        x_secret_key: str | None = fastapi.Header(default=None, alias="X-Secret-Key"),
    ) -> None:
        if not (
            x_api_key
            and x_secret_key
            and secrets.compare_digest(x_api_key, api_key)
            and secrets.compare_digest(x_secret_key, secret_key)
        ):
            raise fastapi.HTTPException(
                status_code=401,
                detail="invalid local serve credentials",
            )

    @asynccontextmanager
    async def _lifespan(_app: Any):
        with scoped_handler_isolation(isolation_mode):
            try:
                yield
            finally:
                sessions.reap()

    app = fastapi.FastAPI(title=f"ALK Local Env ({manifest.name})", lifespan=_lifespan)
    app.state.rl_sessions = sessions
    app.state.releases = releases
    app.state.api_key = api_key
    app.state.secret_key = secret_key
    app.include_router(
        ors_router(
            releases,
            store=sessions,
            authorize=fastapi.Depends(_authorize),
        )
    )
    environments = tuple(releases.environments())
    return ServeHandle(
        app=app,
        host=LOOPBACK_HOST,
        port=port,
        api_key=api_key,
        secret_key=secret_key,
        environments=environments,
        _cleanup=cleanup,
    )


def _run_serve_server(handle: ServeHandle) -> None:
    if not _doctor_module_available("uvicorn"):
        raise EnvCliError(
            "alk env serve requires uvicorn from the 'env' extra.",
            "run \"pip install 'agent-learning-kit[env]'\" and try again.",
        )
    try:
        uvicorn = importlib.import_module("uvicorn")
    except ImportError as exc:
        raise EnvCliError(
            f"alk env serve requires uvicorn from the 'env' extra ({exc}).",
            "run \"pip install 'agent-learning-kit[env]'\" and try again.",
        ) from exc
    uvicorn.run(handle.app, host=LOOPBACK_HOST, port=handle.port)


def _certify_failure_message(
    result: CertificationResult,
    target_label: str,
    *,
    is_test: bool,
) -> tuple[str, str]:
    failed_check = next(
        (
            check
            for check in result.checks
            if check.status in (CheckStatus.FAILED, CheckStatus.UNMEASURED)
        ),
        None,
    )
    code = result.error_code or (failed_check.code if failed_check is not None else "")
    detail = result.error_detail or (
        failed_check.detail if failed_check is not None else ""
    )
    if failed_check is not None and not result.error_detail:
        what = (
            f"check {failed_check.id.value} {failed_check.status.value}"
            f"{f' ({code})' if code else ''}: {detail}"
        )
    elif code:
        what = f"{code}: {detail}" if detail else code
    else:
        what = detail or f"certification ended with status '{result.status.value}'."

    command_name = "test" if is_test else "certify"
    next_steps: dict[str, str] = {
        "license_unverified": (
            f"set a supported SPDX licence in alk-env.toml and run 'alk env doctor {target_label}'."
        ),
        "license_byo_only": (
            f"use a hosted-compatible licence or certify locally with 'alk env certify {target_label}'."
        ),
        "isolation_unavailable": _isolation_next_step(target_label),
        "task_not_found": (
            f"verify the task id and re-run 'alk env test {target_label}' without --task."
        ),
        "vacuous_nop": (
            f"tighten the verifier so an untouched run fails, then re-run 'alk env {command_name} {target_label}'."
        ),
        "reference_fails": (
            f"fix the reference solution or verifier, then re-run 'alk env {command_name} {target_label}'."
        ),
        "withheld_leak": (
            f"move answers into Task.private or a withheld file, then re-run 'alk env {command_name} {target_label}'."
        ),
        "digest_changed": (
            f"remove nondeterminism from reset/task generation, then re-run 'alk env certify {target_label}'."
        ),
        "package_not_found": (
            "check the path or run 'alk env init <dir>' to create a new environment package."
        ),
        "manifest_invalid": (
            f"fix alk-env.toml and run 'alk env doctor {target_label}'."
        ),
        "output_dir_not_owned": (
            f"choose an empty or new output directory with 'alk env certify {target_label} --out DIR'."
        ),
        "output_dir_overlap": (
            f"choose an output directory outside the package and base paths with 'alk env certify {target_label} --out DIR'."
        ),
        "output_dir_invalid": (
            f"pass a valid directory path with 'alk env certify {target_label} --out DIR'."
        ),
        "base_required": (
            f"pass '--base <base_path>' to 'alk env {command_name} {target_label}'."
        ),
        "license_fork_violation": (
            f"keep a base-compatible licence in alk-env.toml and re-run 'alk env {command_name} {target_label}'."
        ),
        "fork_split_leak": (
            f"remove base held-out task IDs from the fork train split and re-run 'alk env {command_name} {target_label}'."
        ),
    }
    next_step = next_steps.get(
        code,
        f"fix the reported issue and re-run 'alk env {command_name} {target_label}' "
        f"(or run 'alk env doctor {target_label}' for diagnostics).",
    )
    return what, next_step


def _copy_template_tree(template_dir: Path, destination: Path) -> list[str]:
    written: list[str] = []
    destination.mkdir(parents=True, exist_ok=True)
    for current_dir, dirnames, filenames in os.walk(
        template_dir, topdown=True, followlinks=False
    ):
        dirnames[:] = sorted(
            name for name in dirnames if name not in _INIT_SKIP_DIRS
        )
        current_path = Path(current_dir)
        for filename in sorted(filenames):
            if filename.endswith(_INIT_SKIP_SUFFIXES):
                continue
            source_file = current_path / filename
            if source_file.is_symlink():
                raise EnvCliError(
                    f"refusing symlink inside template: {source_file.relative_to(template_dir).as_posix()!r}.",
                    "remove symlinks from the template directory and re-run 'alk env init'.",
                )
            rel_path = source_file.relative_to(template_dir)
            target_file = destination / rel_path
            target_file.parent.mkdir(parents=True, exist_ok=True)
            target_file.write_bytes(source_file.read_bytes())
            shutil.copymode(source_file, target_file)
            written.append(rel_path.as_posix())
    return written


def _cmd_init(parsed: argparse.Namespace) -> int:
    template = EnvTemplate(parsed.template)
    template_dir = TEMPLATES_DIR / template.value
    if not template_dir.is_dir():
        available = (
            sorted(
                entry.name
                for entry in TEMPLATES_DIR.iterdir()
                if entry.is_dir() and not entry.name.startswith(".")
            )
            if TEMPLATES_DIR.is_dir()
            else []
        )
        available_hint = (
            f"available templates: {', '.join(available)}"
            if available
            else "no templates are installed in this build yet"
        )
        raise EnvCliError(
            f"template '{template.value}' was not found at {template_dir} ({available_hint}).",
            "choose an available template with 'alk env init <dir> --template <name>' or check 'alk env doctor'.",
        )

    target_dir = Path(parsed.dir).expanduser()
    if target_dir.exists():
        if not target_dir.is_dir():
            raise EnvCliError(
                f"target path is a file, not a directory: {parsed.dir}",
                f"choose a new directory path and run 'alk env init <new_dir> --template {template.value}'.",
            )
        if any(target_dir.iterdir()):
            raise EnvCliError(
                f"target directory is not empty: {parsed.dir}",
                f"choose an empty or new directory and run 'alk env init <new_dir> --template {template.value}'.",
            )

    try:
        files_written = _copy_template_tree(template_dir, target_dir)
        skill_files: list[str] = []
        if SKILL_PATH.is_file():
            skill_bytes = SKILL_PATH.read_bytes()
            for relative_dest in SKILL_DESTINATIONS:
                dest_file = target_dir / relative_dest
                dest_file.parent.mkdir(parents=True, exist_ok=True)
                dest_file.write_bytes(skill_bytes)
                skill_files.append(relative_dest.as_posix())
    except EnvCliError:
        raise
    except OSError as exc:
        raise EnvCliError(
            f"failed to write template files into {target_dir}: {exc}",
            "check directory permissions and re-run 'alk env init'.",
        ) from exc

    payload = {
        "status": "initialized",
        "template": template.value,
        "dir": str(target_dir.resolve()),
        "files_written": files_written,
        "skill_files": skill_files,
    }
    print(json.dumps(payload, indent=2, sort_keys=True))
    print(
        f"Initialized '{template.value}' environment in {parsed.dir}. "
        f"Next: run 'alk env test {parsed.dir}'.",
        file=sys.stderr,
    )
    return 0


def _cmd_doctor(parsed: argparse.Namespace) -> int:
    target_dir = Path(parsed.dir).expanduser()
    if not target_dir.is_dir():
        raise EnvCliError(
            f"environment directory not found: {parsed.dir}",
            "pass an existing directory or run 'alk env init <dir>' to create one.",
        )

    manifest_path = target_dir / MANIFEST_FILENAME
    manifest: EnvPackageManifest | None = None
    failures: list[tuple[str, str]] = []

    if manifest_path.is_symlink():
        manifest_check: dict[str, Any] = {
            "status": DoctorCheckStatus.FAILED.value,
            "detail": f"{MANIFEST_FILENAME} cannot be a symlink.",
        }
        failures.append(
            (
                manifest_check["detail"],
                f"replace {MANIFEST_FILENAME} with a regular file and run 'alk env doctor {parsed.dir}'.",
            )
        )
    elif not manifest_path.is_file():
        manifest_check = {
            "status": DoctorCheckStatus.FAILED.value,
            "detail": f"{MANIFEST_FILENAME} not found in {target_dir}.",
        }
        failures.append(
            (
                manifest_check["detail"],
                f"run 'alk env init {parsed.dir}' or create {MANIFEST_FILENAME} in the package root.",
            )
        )
    else:
        try:
            manifest = load_manifest(manifest_path)
            manifest_check = {
                "status": DoctorCheckStatus.PASSED.value,
                "name": manifest.name,
                "version": manifest.version,
                "kind": manifest.kind.value,
                "answer_exposure": manifest.answer_exposure.value,
            }
        except (ManifestError, ValidationError, OSError) as exc:
            manifest_check = {
                "status": DoctorCheckStatus.FAILED.value,
                "detail": str(exc),
            }
            failures.append(
                (
                    f"invalid {MANIFEST_FILENAME}: {exc}",
                    f"fix {MANIFEST_FILENAME} and re-run 'alk env doctor {parsed.dir}'.",
                )
            )

    if manifest is not None:
        license_decision = evaluate_licenses(
            manifest.license.package,
            [entry.spdx for entry in manifest.license.data],
        )
        license_failed = license_decision.hosting is HostingPolicy.REFUSED
        license_check: dict[str, Any] = {
            "status": (
                DoctorCheckStatus.FAILED.value
                if license_failed
                else DoctorCheckStatus.PASSED.value
            ),
            "hosting": license_decision.hosting.value,
            "package_license": license_decision.package_license,
            "data_licenses": list(license_decision.data_licenses),
            "refused_licenses": list(license_decision.refused_licenses),
            "notice_required": license_decision.notice_required,
            "allow_certify": license_decision.allow_certify,
        }
        if license_failed:
            refused_text = ", ".join(license_decision.refused_licenses) or manifest.license.package
            failures.append(
                (
                    f"refused or unverified licence(s): {refused_text}",
                    f"update [license] in {MANIFEST_FILENAME} to a supported SPDX identifier and re-run 'alk env doctor {parsed.dir}'.",
                )
            )
    else:
        license_check = {
            "status": DoctorCheckStatus.FAILED.value,
            "detail": f"skipped because {MANIFEST_FILENAME} could not be loaded.",
        }

    requirements = inspect_path_requirements(target_dir)
    requirements_gaps = requirements["gaps"]
    requirements_check: dict[str, Any] = {
        "status": (
            DoctorCheckStatus.FAILED.value
            if requirements_gaps
            else DoctorCheckStatus.PASSED.value
        ),
        "signals": requirements["signals"],
        "gaps": requirements_gaps,
    }
    if requirements_gaps:
        gap_summary = ", ".join(
            f"{gap['need']} ({gap['hint']})" for gap in requirements_gaps
        )
        failures.append(
            (
                f"missing {len(requirements_gaps)} requirement(s): {gap_summary}",
                f"install the missing dependencies listed above and re-run 'alk env doctor {parsed.dir}'.",
            )
        )

    try:
        isolation_mode = resolve_isolation_mode()
        isolation_check: dict[str, Any] = {
            "status": DoctorCheckStatus.PASSED.value,
            "mode": isolation_mode.value,
        }
    except IsolationError as exc:
        isolation_check = {
            "status": DoctorCheckStatus.FAILED.value,
            "detail": str(exc),
        }
        failures.append(
            (
                f"isolation check failed: {exc}",
                f"export ALK_HANDLER_ISOLATION=process (or namespace on Linux) and re-run 'alk env doctor {parsed.dir}'.",
            )
        )

    passed = not failures
    payload = {
        "status": (
            DoctorCheckStatus.PASSED.value
            if passed
            else DoctorCheckStatus.FAILED.value
        ),
        "exit_code": 0 if passed else 1,
        "path": str(target_dir.resolve()),
        "checks": {
            "manifest": manifest_check,
            "license": license_check,
            "requirements": requirements_check,
            "isolation": isolation_check,
        },
    }
    print(json.dumps(payload, indent=2, sort_keys=True))

    if not passed:
        what_lines = "; ".join(reason for reason, _ in failures)
        next_step = failures[0][1]
        _emit_error("alk env doctor", what_lines, next_step)
        return 1

    print(
        f"alk env doctor: passed (isolation={isolation_check['mode']}). "
        f"Next: run 'alk env test {parsed.dir}'.",
        file=sys.stderr,
    )
    return 0


def _verify_cli_execution_trust(
    target_path: Path,
    *,
    base_path: Path | None,
    trust: str | None,
    base_trust: str | None = None,
) -> str | None:
    return hub.verify_execution_trust_pair(
        target_path,
        base_path=base_path,
        trust=trust,
        base_trust=base_trust,
    )


def _cmd_test(parsed: argparse.Namespace) -> int:
    target_path = Path(parsed.dir).expanduser()
    if not target_path.exists():
        raise EnvCliError(
            f"package path not found: {parsed.dir}",
            "check the path or run 'alk env init <dir>' to create an environment package.",
        )
    base_path = Path(parsed.base).expanduser() if parsed.base is not None else None
    verified_digest = _verify_cli_execution_trust(
        target_path,
        base_path=base_path,
        trust=getattr(parsed, "trust", None),
        base_trust=getattr(parsed, "base_trust", None),
    )

    result = test_package(
        target_path,
        task_id=parsed.task,
        base=base_path,
        expected_digest=verified_digest,
    )
    print(json.dumps(result.certificate, indent=2, sort_keys=True))

    if result.exit_code != EXIT_CERTIFIED:
        what, next_step = _certify_failure_message(result, parsed.dir, is_test=True)
        _emit_error("alk env test", what, next_step)
        return result.exit_code

    print(
        f"alk env test: passed ({result.sample.checked}/{result.sample.total} tasks checked). "
        f"Next: run 'alk env certify {parsed.dir}'.",
        file=sys.stderr,
    )
    return EXIT_CERTIFIED


def _paths_overlap(path_a: Path, path_b: Path) -> bool:
    return (
        path_a == path_b
        or path_a.is_relative_to(path_b)
        or path_b.is_relative_to(path_a)
    )


def _normalize_path_pair(path: Path) -> tuple[Path, Path]:
    expanded = path.expanduser()
    absolute_path = Path(os.path.abspath(expanded))
    try:
        resolved_path = expanded.resolve()
    except (OSError, RuntimeError):
        resolved_path = absolute_path
    return resolved_path, absolute_path


def _candidate_path_pair(path: Path) -> tuple[Path, Path]:
    absolute_path = Path(os.path.abspath(path))
    try:
        resolved_parent = path.parent.resolve()
        resolved_path = resolved_parent / path.name if path.name else resolved_parent
    except (OSError, RuntimeError):
        resolved_path = absolute_path
    return resolved_path, absolute_path


def _certify_output_stem(path: Path) -> str:
    name = path.name
    if not path.is_dir():
        lower_name = name.lower()
        for suffix in _ARCHIVE_SUFFIXES:
            if lower_name.endswith(suffix):
                name = name[: -len(suffix)]
                break
    return name or "alk-env"


def default_certify_output_dir(
    target_path: str | Path,
    *,
    base_path: str | Path | None = None,
) -> Path:
    """Compute a safe default artifact directory outside ``target_path`` and ``base_path``."""
    resolved_target, absolute_target = _normalize_path_pair(Path(target_path))
    stem = _certify_output_stem(resolved_target)

    if resolved_target == resolved_target.parent or not resolved_target.name:
        parent_dir = Path(tempfile.gettempdir()).resolve()
    else:
        parent_dir = resolved_target.parent

    candidate = parent_dir / f"{stem}{_DEFAULT_CERTIFY_SUFFIX}"

    protected_paths: list[tuple[Path, Path]] = [(resolved_target, absolute_target)]
    resolved_base: Path | None = None
    if base_path is not None:
        resolved_base, absolute_base = _normalize_path_pair(Path(base_path))
        protected_paths.append((resolved_base, absolute_base))

    def _overlaps_protected(path: Path) -> bool:
        resolved_candidate, absolute_candidate = _candidate_path_pair(path)
        return any(
            _paths_overlap(resolved_candidate, protected_resolved)
            or _paths_overlap(absolute_candidate, protected_absolute)
            for protected_resolved, protected_absolute in protected_paths
        )

    if not _overlaps_protected(candidate):
        return candidate

    if resolved_base is not None and resolved_base != resolved_base.parent:
        base_sibling = resolved_base.parent / f"{stem}{_DEFAULT_CERTIFY_SUFFIX}"
        if not _overlaps_protected(base_sibling):
            return base_sibling
        fallback_parent = resolved_base.parent
    else:
        fallback_parent = parent_dir

    for index in range(1, 100):
        numbered = fallback_parent / f"{stem}{_DEFAULT_CERTIFY_SUFFIX}-{index}"
        if not _overlaps_protected(numbered):
            return numbered

    return candidate


def _cmd_certify(parsed: argparse.Namespace) -> int:
    target_path = Path(parsed.dir).expanduser()
    if not target_path.exists():
        raise EnvCliError(
            f"package path not found: {parsed.dir}",
            "check the path or run 'alk env init <dir>' to create an environment package.",
        )
    base_path = Path(parsed.base).expanduser() if parsed.base is not None else None
    verified_digest = _verify_cli_execution_trust(
        target_path,
        base_path=base_path,
        trust=getattr(parsed, "trust", None),
        base_trust=getattr(parsed, "base_trust", None),
    )

    output_dir = (
        Path(parsed.out).expanduser()
        if parsed.out is not None
        else default_certify_output_dir(target_path, base_path=base_path)
    )

    result = certify_package(
        target_path,
        output_dir=output_dir,
        base=base_path,
        expected_digest=verified_digest,
    )
    print(json.dumps(result.certificate, indent=2, sort_keys=True))

    if result.exit_code != EXIT_CERTIFIED:
        what, next_step = _certify_failure_message(result, parsed.dir, is_test=False)
        _emit_error("alk env certify", what, next_step)
        return result.exit_code

    artifact_dir = (
        result.output_dir if result.output_dir is not None else output_dir.resolve()
    )
    print(
        f"alk env certify: certified ({result.sample.checked}/{result.sample.total} tasks). "
        f"Outputs written to {artifact_dir}.",
        file=sys.stderr,
    )
    return EXIT_CERTIFIED


def _cmd_serve(parsed: argparse.Namespace) -> int:
    target_path = Path(parsed.dir).expanduser()
    verified_digest = hub.verify_execution_trust(
        target_path,
        trust=getattr(parsed, "trust", None),
    )
    handle = build_serve_app(
        parsed.dir,
        host=parsed.host,
        port=parsed.port,
        expected_digest=verified_digest,
    )
    try:
        envs_label = ", ".join(handle.environments) or "environment"
        print(f"Serving {envs_label} on http://{handle.host}:{handle.port}", flush=True)
        print("Export these throwaway credentials for local trainer runs:", flush=True)
        print(f"  export FI_API_KEY={handle.api_key}", flush=True)
        print(f"  export FI_SECRET_KEY={handle.secret_key}", flush=True)
        _run_serve_server(handle)
    finally:
        handle.close()
    return 0


def _discover_folder_registry(
    registry_dir: Path,
    *,
    viewer_owner: str | None,
    viewer_org: str | None,
    viewer_team: str | None,
) -> list[dict[str, Any]]:
    resolved = registry_dir.expanduser().resolve()
    if not resolved.is_dir():
        raise EnvCliError(
            f"registry directory not found: {registry_dir}",
            "pass an existing folder-registry path to '--registry DIR' or omit '--registry'.",
        )
    pairs: set[tuple[str, str]] = set()
    for manifest_path in sorted(resolved.glob("*/*/*/manifest.json")):
        try:
            rel_parts = manifest_path.relative_to(resolved).parts
        except ValueError:
            continue
        if len(rel_parts) == 4:
            pairs.add((rel_parts[0], rel_parts[1]))

    entries: list[dict[str, Any]] = []
    for owner, name in sorted(pairs):
        try:
            versions = release_registry.list_environment_versions(
                owner,
                name,
                registry_dir=resolved,
                viewer_owner=viewer_owner,
                viewer_org=viewer_org,
                viewer_team=viewer_team,
            )
        except ValueError:
            continue
        entries.extend(versions)
    return entries


def _cmd_list(parsed: argparse.Namespace) -> int:
    discovered = discover_environments()
    installed_packages: list[dict[str, Any]] = []
    for extension in discovered:
        manifest_data = extension.manifest if isinstance(extension.manifest, Mapping) else {}
        installed_packages.append(
            {
                "source": "installed_package",
                "name": str(manifest_data.get("name") or extension.name),
                "entry_point": extension.name,
                "value": extension.value,
                "distribution": extension.distribution,
                "version": str(manifest_data.get("version") or extension.version or ""),
                "kind": manifest_data.get("kind"),
                "title": manifest_data.get("title"),
                "manifest_path": (
                    str(extension.manifest_path) if extension.manifest_path else None
                ),
            }
        )

    registry_entries: list[dict[str, Any]] = []
    if parsed.registry is not None:
        registry_entries = _discover_folder_registry(
            Path(parsed.registry),
            viewer_owner=parsed.viewer_owner,
            viewer_org=parsed.org,
            viewer_team=parsed.team,
        )

    pulled_entries: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    resolved_install_dir: Path | None = None
    include_ledger_records = True
    if parsed.install_dir is not None:
        install_path = Path(parsed.install_dir).expanduser()
        if install_path.exists() and not install_path.is_dir():
            raise EnvCliError(
                f"install path is not a directory: {parsed.install_dir}",
                "pass a directory path to '--install-dir DIR' or omit '--install-dir'.",
            )
        if install_path.is_dir():
            resolved_install_dir = install_path.resolve()
            for item in release_registry.list_installed_environments(install_path):
                pulled_entries.append(item)
                raw_path = item.get("install_path")
                if isinstance(raw_path, str) and raw_path:
                    seen_paths.add(str(Path(raw_path).expanduser().resolve()))
        else:
            include_ledger_records = False

    if include_ledger_records:
        for record in hub.list_pulled_packages():
            destination_path = Path(record.destination).expanduser()
            try:
                if not destination_path.exists():
                    continue
                resolved_destination = destination_path.resolve()
            except OSError:
                continue
            if (
                resolved_install_dir is not None
                and not resolved_destination.is_relative_to(resolved_install_dir)
            ):
                continue
            resolved_destination_key = str(resolved_destination)
            if resolved_destination_key in seen_paths:
                continue
            seen_paths.add(resolved_destination_key)
            entry = record.to_dict()
            entry.setdefault("install_path", record.destination)
            pulled_entries.append(entry)

    payload = {
        "installed": installed_packages,
        "pulled": pulled_entries,
        "registry": registry_entries,
    }
    print(json.dumps(payload, indent=2, sort_keys=True, default=str))
    print(
        f"alk env list: {len(installed_packages)} installed package(s), "
        f"{len(pulled_entries)} pulled install(s), "
        f"{len(registry_entries)} folder-registry release(s).",
        file=sys.stderr,
    )
    return 0


def _add_local_only(parser: argparse.ArgumentParser, *, is_subparser: bool) -> None:
    parser.add_argument(
        "--local-only",
        action="store_true",
        default=argparse.SUPPRESS if is_subparser else False,
        help="Keep execution strictly local without remote calls.",
    )


def _build_env_parser() -> _EnvArgumentParser:
    parser = _EnvArgumentParser(
        prog="alk env",
        description="Build, check, certify, serve, and list ALK environment packages.",
    )
    _add_local_only(parser, is_subparser=False)
    sub = parser.add_subparsers(dest="subcommand")

    p_init = sub.add_parser(
        EnvCommand.INIT.value,
        help="Scaffold a new environment package from a template.",
    )
    _add_local_only(p_init, is_subparser=True)
    p_init.add_argument("dir", help="Target directory for the new environment package.")
    p_init.add_argument(
        "--template",
        choices=[template.value for template in EnvTemplate],
        default=EnvTemplate.PYTHON.value,
        help="Package template to initialize (default: python).",
    )

    p_doctor = sub.add_parser(
        EnvCommand.DOCTOR.value,
        help="Check manifest, licence, extras, host tools, and isolation mode.",
    )
    _add_local_only(p_doctor, is_subparser=True)
    p_doctor.add_argument(
        "dir",
        nargs="?",
        default=".",
        help="Environment package directory (default: current directory).",
    )

    p_test = sub.add_parser(
        EnvCommand.TEST.value,
        help="Run fast local checks C1-C5 on up to 5 tasks without writing to disk.",
    )
    _add_local_only(p_test, is_subparser=True)
    p_test.add_argument(
        "dir",
        nargs="?",
        default=".",
        help="Environment package directory or archive (default: current directory).",
    )
    p_test.add_argument(
        "--task",
        default=None,
        help="Run checks for a single task id only.",
    )
    p_test.add_argument(
        "--base",
        default=None,
        help="Optional base package path for forks.",
    )
    hub.add_trust_argument(p_test, include_base=True)

    p_certify = sub.add_parser(
        EnvCommand.CERTIFY.value,
        help="Run full certification checks C1-C8 and write sealed outputs, preview, and certificate.",
    )
    _add_local_only(p_certify, is_subparser=True)
    p_certify.add_argument(
        "dir",
        nargs="?",
        default=".",
        help="Environment package directory or archive (default: current directory).",
    )
    p_certify.add_argument(
        "--out",
        default=None,
        help="Artifact output directory for sealed archives, preview, and certificate (default: sibling '<name>.certified' directory).",
    )
    p_certify.add_argument(
        "--base",
        default=None,
        help="Optional base package path for forks.",
    )
    hub.add_trust_argument(p_certify, include_base=True)

    p_serve = sub.add_parser(
        EnvCommand.SERVE.value,
        help="Serve an environment package over ORS on 127.0.0.1 only.",
    )
    _add_local_only(p_serve, is_subparser=True)
    p_serve.add_argument(
        "dir",
        nargs="?",
        default=".",
        help="Environment package directory (default: current directory).",
    )
    p_serve.add_argument(
        "--port",
        type=int,
        default=DEFAULT_SERVE_PORT,
        help=f"Loopback TCP port to listen on (default: {DEFAULT_SERVE_PORT}).",
    )
    p_serve.add_argument(
        "--host",
        default=LOOPBACK_HOST,
        help=f"Bind address (restricted to {LOOPBACK_HOST} only).",
    )
    hub.add_trust_argument(p_serve)

    p_list = sub.add_parser(
        EnvCommand.LIST.value,
        help="List installed packages and local folder-registry releases.",
    )
    _add_local_only(p_list, is_subparser=True)
    p_list.add_argument(
        "--registry",
        default=None,
        help="Path to a local folder-registry directory.",
    )
    p_list.add_argument(
        "--install-dir",
        default=None,
        help="Path to a local side-by-side environment install directory.",
    )
    p_list.add_argument(
        "--viewer-owner",
        default=None,
        help="Caller owner slug for folder-registry visibility filtering.",
    )
    p_list.add_argument(
        "--org",
        default=None,
        help="Caller organization slug for folder-registry visibility filtering.",
    )
    p_list.add_argument(
        "--team",
        default=None,
        help="Caller team slug for folder-registry visibility filtering.",
    )

    hub.register_cli_subcommands(sub, _add_local_only)
    fork.register_cli_subcommands(sub, _add_local_only)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run one ``alk env`` subcommand."""
    args = list(argv) if argv is not None else sys.argv[1:]
    parser = _build_env_parser()
    try:
        parsed = parser.parse_args(args)
    except _EnvArgParseError as exc:
        _emit_error(
            exc.prog,
            exc.message,
            f"run '{exc.prog} --help' to see available commands and options.",
        )
        return EXIT_BAD_INPUT

    if not parsed.subcommand:
        _emit_error(
            "alk env",
            "no subcommand specified.",
            "run 'alk env --help' to see available commands (init, doctor, test, certify, serve, list, push, pull, fork).",
        )
        return EXIT_BAD_INPUT

    handlers: dict[EnvCommand, Callable[[argparse.Namespace], int]] = {
        EnvCommand.INIT: _cmd_init,
        EnvCommand.DOCTOR: _cmd_doctor,
        EnvCommand.TEST: _cmd_test,
        EnvCommand.CERTIFY: _cmd_certify,
        EnvCommand.SERVE: _cmd_serve,
        EnvCommand.LIST: _cmd_list,
    }
    try:
        hub_exit = hub.dispatch_cli_subcommand(parsed.subcommand, parsed)
        if hub_exit is not None:
            return hub_exit
        fork_exit = fork.dispatch_cli_subcommand(parsed.subcommand, parsed)
        if fork_exit is not None:
            return fork_exit
        subcommand = EnvCommand(parsed.subcommand)
        return handlers[subcommand](parsed)
    except (EnvCliError, hub.HubError, fork.ForkError) as exc:
        _emit_error(f"alk env {parsed.subcommand}", exc.what, exc.next_step)
        return exc.exit_code
    except (IsolationError, handler_host.HandlerHostError) as exc:
        target_label = getattr(parsed, "dir", None)
        _emit_error(
            f"alk env {parsed.subcommand}",
            f"isolation_unavailable: {exc}",
            _isolation_next_step(target_label),
        )
        return EXIT_UNMEASURED


def release_registry_cli(args: Sequence[str]) -> int:
    from fi.alk.envkit import refs as envkit_refs

    env_pointers = {
        "publish": "alk env push --registry DIR",
        "versions": "alk env list --registry DIR",
        "install": "alk env pull --registry DIR",
        "installed": "alk env list",
    }

    parser = argparse.ArgumentParser(
        prog="agent-learn release",
        description=(
            "Publish immutable private/team/org/public environment releases and "
            "install exact versions side by side ([@]owner/name@version)."
        ),
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    pub = sub.add_parser("publish", help="Publish an immutable versioned environment archive (private by default).")
    pub.add_argument("source_dir", help="Directory containing the environment files to archive.")
    pub.add_argument("--owner", required=True, help="Owner or org namespace slug.")
    pub.add_argument("--name", required=True, help="Environment slug.")
    pub.add_argument("--version", required=True, help="Semantic version (MAJOR.MINOR.PATCH).")
    pub.add_argument(
        "--visibility",
        choices=release_registry.ALLOWED_VISIBILITIES,
        default="private",
        help="Visibility scope (default: private).",
    )
    pub.add_argument("--org", default=None, help="Organization slug (defaults to --owner).")
    pub.add_argument("--team", default=None, help="Team slug (required when --visibility team).")
    pub.add_argument("--registry", required=True, help="Path to release registry root directory.")

    ver = sub.add_parser("versions", help="List all published versions visible to the caller.")
    ver.add_argument("target", help="Environment target in '[@]owner/name' format.")
    ver.add_argument("--registry", required=True, help="Path to release registry root directory.")
    ver.add_argument("--viewer-owner", default=None, help="Caller owner slug.")
    ver.add_argument("--org", default=None, help="Caller organization slug.")
    ver.add_argument("--team", default=None, help="Caller team slug.")

    inst = sub.add_parser("install", help="Install a specific '[@]owner/name@version' side by side.")
    inst.add_argument("spec", help="Versioned release reference '[@]owner/name@version'.")
    inst.add_argument("--registry", required=True, help="Path to release registry root directory.")
    inst.add_argument("--install-dir", required=True, help="Root directory for side-by-side version installs.")
    inst.add_argument("--viewer-owner", default=None, help="Caller owner slug.")
    inst.add_argument("--org", default=None, help="Caller organization slug.")
    inst.add_argument("--team", default=None, help="Caller team slug.")

    ls_inst = sub.add_parser("installed", help="List installed environment versions.")
    ls_inst.add_argument("--install-dir", required=True, help="Root directory for version installs.")

    parsed = parser.parse_args(list(args))
    pointer = env_pointers.get(parsed.subcommand)
    if pointer:
        print(
            f"Note: 'alk release {parsed.subcommand}' is deprecated; use '{pointer}' instead.",
            file=sys.stderr,
        )
    try:
        if parsed.subcommand == "publish":
            payload: Any = release_registry.publish_environment_release(
                parsed.source_dir,
                owner=parsed.owner,
                name=parsed.name,
                version=parsed.version,
                registry_dir=parsed.registry,
                visibility=parsed.visibility,
                org=parsed.org,
                team=parsed.team,
            )
        elif parsed.subcommand == "versions":
            target_ref = envkit_refs.parse_ref(parsed.target)
            if target_ref.version is not None:
                raise ValueError(
                    f"Expected unversioned target '[@]owner/name', got {parsed.target!r}."
                )
            payload = {
                "target": target_ref.bare,
                "versions": release_registry.list_environment_versions(
                    target_ref.handle,
                    target_ref.name,
                    registry_dir=parsed.registry,
                    viewer_owner=parsed.viewer_owner,
                    viewer_org=parsed.org,
                    viewer_team=parsed.team,
                ),
            }
        elif parsed.subcommand == "install":
            payload = release_registry.install_environment_version(
                parsed.spec,
                registry_dir=parsed.registry,
                install_root=parsed.install_dir,
                viewer_owner=parsed.viewer_owner,
                viewer_org=parsed.org,
                viewer_team=parsed.team,
            )
            install_path = Path(payload["install_path"])
            inspected = hub._inspect_target_for_trust(install_path)
            archive_sha = f"sha256:{payload['sha256']}"
            hub.record_pulled_package(
                install_path,
                ref=f"@{payload['owner']}/{payload['name']}@{payload['version']}",
                handle=str(payload["owner"]),
                name=str(payload["name"]),
                version=str(payload["version"]),
                package_digest=inspected.package_digest or archive_sha,
                archive_sha256=archive_sha,
                source=hub.PullSource.REGISTRY,
                environment_digest=inspected.environment_digest,
                public_suite_digest=inspected.public_suite_digest,
            )
        elif parsed.subcommand == "installed":
            payload = {
                "installed": release_registry.list_installed_environments(parsed.install_dir),
            }
        else:
            return 2
    except Exception as exc:
        print(f"agent-learn release: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(payload, indent=2, sort_keys=True, default=str))
    return 0


class _DoctorRequirementKind(str, Enum):
    EXTRA = "extra"
    BINARY = "binary"


class _DoctorSignal(str, Enum):
    POSTGRES = "postgres"
    REDIS = "redis"
    RABBITMQ = "rabbitmq"
    RETRO_SYNTHESIS_WORLD = "retro_synthesis_world"
    CORPUS = "corpus"
    ENV_SERVE = "alk env serve"
    PLATFORM = "platform"


class _DoctorExecutionTarget(str, Enum):
    LOCAL = "local"
    PLATFORM = "platform"


class _DoctorEnvCommand(str, Enum):
    SERVE = "serve"
    PUSH = "push"
    PULL = "pull"
    FORK = "fork"


_DOCTOR_REQUIREMENTS: tuple[tuple[_DoctorSignal, _DoctorRequirementKind, str, tuple[str, ...], str], ...] = (
    (_DoctorSignal.POSTGRES, _DoctorRequirementKind.EXTRA, "harness-stores", ("psycopg",), "pip install 'agent-learning-kit[harness-stores]'"),
    (_DoctorSignal.POSTGRES, _DoctorRequirementKind.BINARY, "postgres", ("postgres",), "install PostgreSQL (e.g. brew install postgresql) and add postgres to PATH"),
    (_DoctorSignal.POSTGRES, _DoctorRequirementKind.BINARY, "initdb", ("initdb",), "install PostgreSQL (e.g. brew install postgresql) and add initdb to PATH"),
    (_DoctorSignal.REDIS, _DoctorRequirementKind.BINARY, "redis-server", ("redis-server",), "install Redis (e.g. brew install redis) and add redis-server to PATH"),
    (_DoctorSignal.RABBITMQ, _DoctorRequirementKind.BINARY, "rabbitmq-server", ("rabbitmq-server",), "install RabbitMQ (e.g. brew install rabbitmq) and add rabbitmq-server to PATH"),
    (_DoctorSignal.RETRO_SYNTHESIS_WORLD, _DoctorRequirementKind.EXTRA, "bench-chem", ("rdkit",), "pip install 'agent-learning-kit[bench-chem]'"),
    (_DoctorSignal.CORPUS, _DoctorRequirementKind.EXTRA, "corpora", ("pyarrow", "numpy", "PIL"), "pip install 'agent-learning-kit[corpora]'"),
    (_DoctorSignal.ENV_SERVE, _DoctorRequirementKind.EXTRA, "env", ("fastapi", "uvicorn"), "pip install 'agent-learning-kit[env]'"),
    (_DoctorSignal.PLATFORM, _DoctorRequirementKind.EXTRA, "platform", ("fi.platform",), "pip install 'agent-learning-kit[platform]'"),
)

_DOCTOR_SKIP_DIRS = frozenset({
    ".git", ".hg", ".svn", ".venv", "venv", "node_modules", "__pycache__",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox", ".eggs", "dist", "build", "runs",
})
_DOCTOR_POSTGRES_PYTHON_DEPS = frozenset({
    "psycopg", "psycopg2", "psycopg2-binary", "psycopg-binary", "psycopg-c",
    "psycopg-pool", "asyncpg", "pg8000", "aiopg", "py-postgresql",
})
_DOCTOR_POSTGRES_NODE_DEPS = frozenset({
    "pg", "postgres", "pg-native", "pg-pool", "pg-promise",
    "slonik", "@vercel/postgres", "@neondatabase/serverless",
})
_DOCTOR_JSON_MANIFEST_NAMES = frozenset({
    "environment.json", "manifest.json", "release.json", "suite.json",
    "world.json", "config.json", "bundle.json",
})
_DOCTOR_MANAGED_ENGINE_SIGNALS = {
    "postgres": _DoctorSignal.POSTGRES,
    "redis": _DoctorSignal.REDIS,
    "rabbitmq": _DoctorSignal.RABBITMQ,
}
_DOCTOR_COMPOSE_RULES: tuple[tuple[_DoctorSignal, tuple[str, ...], tuple[str, ...], tuple[str, ...]], ...] = (
    (_DoctorSignal.POSTGRES, ("postgres", "postgis", "pgvector", "timescaledb"), ("postgres", "postgresql", "pg", "pgdb"), ("pgadmin",)),
    (_DoctorSignal.REDIS, ("redis", "valkey"), ("redis", "valkey"), ("redis-commander", "redisinsight")),
    (_DoctorSignal.RABBITMQ, ("rabbitmq",), ("rabbitmq",), ()),
)


def _doctor_module_available(module_name: str) -> bool:
    import importlib.util

    try:
        return importlib.util.find_spec(module_name) is not None
    except (ImportError, ValueError):
        return False


def _doctor_load_toml(file_path: Path) -> Optional[Mapping[str, Any]]:
    try:
        import tomllib
    except ModuleNotFoundError:  # pragma: no cover
        import tomli as tomllib  # type: ignore[no-redef]
    try:
        loaded = tomllib.loads(file_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return loaded if isinstance(loaded, Mapping) else None


def _doctor_load_json(file_path: Path) -> Optional[Mapping[str, Any]]:
    try:
        loaded = json.loads(file_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return loaded if isinstance(loaded, Mapping) else None


def _doctor_extract_python_dep_name(requirement_line: str) -> str:
    import re

    stripped = requirement_line.strip()
    if not stripped or stripped.startswith(("#", "-")):
        return ""
    match = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)", stripped)
    return re.sub(r"[._]+", "-", match.group(1).lower()) if match else ""


def _doctor_has_nested_value(node: Any, key: str, expected: str) -> bool:
    stack: List[Any] = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, Mapping):
            if current.get(key) == expected:
                return True
            stack.extend(current.values())
        elif isinstance(current, list):
            stack.extend(current)
    return False


def _doctor_scan_compose(
    file_path: Path,
    relative_label: str,
    record: Callable[[_DoctorSignal, str], None],
) -> None:
    import yaml

    try:
        document = yaml.safe_load(file_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return
    services = document.get("services") if isinstance(document, Mapping) else None
    if not isinstance(services, Mapping):
        return
    for service_name, service_config in services.items():
        name_lower = str(service_name).lower()
        image_lower = str(service_config.get("image") or "").lower() if isinstance(service_config, Mapping) else ""
        for doctor_signal, image_tokens, name_tokens, exclusions in _DOCTOR_COMPOSE_RULES:
            if any(excluded in name_lower or excluded in image_lower for excluded in exclusions):
                continue
            name_prefixes = tuple(f"{token}{sep}" for token in name_tokens for sep in ("-", "_"))
            if (
                any(token in image_lower for token in image_tokens)
                or name_lower in name_tokens
                or name_lower.startswith(name_prefixes)
            ):
                record(doctor_signal, relative_label)


def _doctor_has_postgres_dep(file_path: Path, filename_lower: str) -> bool:
    if filename_lower == "pyproject.toml":
        document = _doctor_load_toml(file_path)
        if not document:
            return False
        raw_deps: List[str] = []
        project = document.get("project")
        if isinstance(project, Mapping) and isinstance(project.get("dependencies"), list):
            raw_deps.extend(str(item) for item in project["dependencies"])
        poetry = document.get("tool", {}).get("poetry") if isinstance(document.get("tool"), Mapping) else None
        if isinstance(poetry, Mapping) and isinstance(poetry.get("dependencies"), Mapping):
            raw_deps.extend(str(name) for name in poetry["dependencies"])
        return any(_doctor_extract_python_dep_name(item) in _DOCTOR_POSTGRES_PYTHON_DEPS for item in raw_deps)

    if filename_lower.startswith("requirements") and filename_lower.endswith((".txt", ".in")):
        try:
            lines = file_path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            return False
        return any(_doctor_extract_python_dep_name(line) in _DOCTOR_POSTGRES_PYTHON_DEPS for line in lines)

    if filename_lower == "pipfile":
        document = _doctor_load_toml(file_path)
        packages = document.get("packages") if document else None
        return isinstance(packages, Mapping) and any(
            _doctor_extract_python_dep_name(str(name)) in _DOCTOR_POSTGRES_PYTHON_DEPS for name in packages
        )

    if filename_lower == "setup.cfg":
        import configparser

        parser = configparser.ConfigParser()
        try:
            parser.read(file_path, encoding="utf-8")
        except (OSError, UnicodeDecodeError, configparser.Error):
            return False
        return any(
            _doctor_extract_python_dep_name(line) in _DOCTOR_POSTGRES_PYTHON_DEPS
            for line in parser.get("options", "install_requires", fallback="").splitlines()
        )

    if filename_lower == "setup.py":
        import re

        try:
            source_text = file_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return False
        return any(
            _doctor_extract_python_dep_name(spec) in _DOCTOR_POSTGRES_PYTHON_DEPS
            for spec in re.findall(r"""["']([^"'\n]{1,120})["']""", source_text)
        )

    if filename_lower == "package.json":
        document = _doctor_load_json(file_path)
        if not document:
            return False
        return any(
            isinstance(document.get(section), Mapping)
            and any(str(name).lower() in _DOCTOR_POSTGRES_NODE_DEPS for name in document[section])
            for section in ("dependencies", "devDependencies")
        )
    return False


def _doctor_scan_manifests(
    file_path: Path,
    filename_lower: str,
    relative_label: str,
    record: Callable[[_DoctorSignal, str], None],
) -> None:
    if filename_lower == "alk-env.toml":
        record(_DoctorSignal.ENV_SERVE, relative_label)
        document = _doctor_load_toml(file_path)
        if not document:
            return
        if _doctor_has_nested_value(document, "world_runtime", "retro_synthesis_world"):
            record(_DoctorSignal.RETRO_SYNTHESIS_WORLD, relative_label)
        if document.get("kind") == "corpus":
            record(_DoctorSignal.CORPUS, relative_label)
        if isinstance(document.get("base"), Mapping) and document["base"]:
            record(_DoctorSignal.PLATFORM, relative_label)
        return

    if filename_lower == "corpus.json":
        record(_DoctorSignal.CORPUS, relative_label)
        return

    if filename_lower == "futureagi.json":
        document = _doctor_load_json(file_path)
        if document and (
            document.get("on") == _DoctorExecutionTarget.PLATFORM.value
            or document.get("execution") == _DoctorExecutionTarget.PLATFORM.value
            or document.get("platform") is True
        ):
            record(_DoctorSignal.PLATFORM, relative_label)
        return

    if filename_lower in _DOCTOR_JSON_MANIFEST_NAMES:
        document = _doctor_load_json(file_path)
        if not document:
            return
        if _doctor_has_nested_value(document, "world_runtime", "retro_synthesis_world"):
            record(_DoctorSignal.RETRO_SYNTHESIS_WORLD, relative_label)
        if document.get("kind") == "corpus":
            record(_DoctorSignal.CORPUS, relative_label)
        processes = document.get("processes")
        if isinstance(processes, list):
            for process in processes:
                if isinstance(process, Mapping) and process.get("kind") == "managed":
                    engine_signal = _DOCTOR_MANAGED_ENGINE_SIGNALS.get(str(process.get("engine") or "").lower())
                    if engine_signal is not None:
                        record(engine_signal, relative_label)


def inspect_path_requirements(
    path: Optional[Path] = None,
    *,
    on_platform: bool = False,
    commands: Sequence[str] = (),
) -> Dict[str, Any]:
    """Inspect a directory and invocation flags for missing extras and host binaries."""
    signals: Dict[_DoctorSignal, List[str]] = {}

    def record(doctor_signal: _DoctorSignal, source: str) -> None:
        evidence = signals.setdefault(doctor_signal, [])
        if source not in evidence:
            evidence.append(source)

    resolved_path: Optional[Path] = None
    if path is not None:
        resolved_path = path.expanduser().resolve()
        for current_dir, dirnames, filenames in os.walk(resolved_path, topdown=True, followlinks=False):
            current_path = Path(current_dir)
            if len(current_path.relative_to(resolved_path).parts) >= 3:
                dirnames.clear()
            else:
                dirnames[:] = sorted(
                    name for name in dirnames if name not in _DOCTOR_SKIP_DIRS and not name.startswith(".")
                )
            for filename in sorted(filenames):
                file_path = current_path / filename
                filename_lower = filename.lower()
                relative_label = file_path.relative_to(resolved_path).as_posix()
                if filename_lower.startswith(("compose.", "docker-compose.")) and filename_lower.endswith((".yml", ".yaml")):
                    _doctor_scan_compose(file_path, relative_label, record)
                else:
                    if _doctor_has_postgres_dep(file_path, filename_lower):
                        record(_DoctorSignal.POSTGRES, relative_label)
                    _doctor_scan_manifests(file_path, filename_lower, relative_label, record)

    if on_platform:
        record(_DoctorSignal.PLATFORM, "--on platform")
    for command_name in commands:
        if command_name == _DoctorEnvCommand.SERVE.value:
            record(_DoctorSignal.ENV_SERVE, "alk env serve")
        elif command_name in {
            _DoctorEnvCommand.PUSH.value,
            _DoctorEnvCommand.PULL.value,
            _DoctorEnvCommand.FORK.value,
        }:
            record(_DoctorSignal.PLATFORM, f"alk env {command_name}")

    gaps: List[Dict[str, Any]] = []
    for doctor_signal, kind, need, targets, hint in _DOCTOR_REQUIREMENTS:
        if doctor_signal not in signals:
            continue
        if kind is _DoctorRequirementKind.EXTRA:
            missing = [
                module_name
                for module_name in targets
                if not _doctor_module_available(module_name)
            ]
        elif doctor_signal is _DoctorSignal.POSTGRES:
            from fi.alk.harness import process_runtime

            missing = [
                binary_name
                for binary_name in targets
                if shutil.which(process_runtime._resolve_postgres_binary(binary_name)) is None
            ]
        else:
            missing = [
                binary_name for binary_name in targets if shutil.which(binary_name) is None
            ]
        if missing:
            gaps.append({
                "signal": doctor_signal.value,
                "kind": kind.value,
                "need": need,
                "missing": missing,
                "hint": hint,
                "evidence": signals[doctor_signal],
            })

    return {
        "status": "failed" if gaps else "passed",
        "exit_code": 1 if gaps else 0,
        "path": str(resolved_path) if resolved_path is not None else None,
        "signals": [doctor_signal.value for doctor_signal in signals],
        "gaps": gaps,
    }


_HOST_STORE_BINARIES: tuple[tuple[str, str], ...] = (
    (
        "postgres",
        "Install PostgreSQL (`brew install postgresql` or `apt install postgresql`).",
    ),
    (
        "initdb",
        "Ensure PostgreSQL server binaries (including `initdb`) are on PATH.",
    ),
    (
        "redis-server",
        "Install Redis (e.g. `brew install redis` or `apt-get install redis-server`).",
    ),
)


def _check_host_store_binaries() -> dict[str, dict[str, Any]]:
    checks: dict[str, dict[str, Any]] = {}
    for binary, hint in _HOST_STORE_BINARIES:
        resolved = shutil.which(binary)
        entry: dict[str, Any] = {
            "available": resolved is not None,
            "path": resolved,
        }
        if resolved is None:
            entry["install_hint"] = hint
        checks[binary] = entry
    return checks


def _check_docker_bind_mount(agent_path: Path | None) -> dict[str, Any]:
    docker_bin = shutil.which("docker")
    if agent_path is None:
        return {
            "status": "skipped",
            "docker_available": docker_bin is not None,
            "reason": "pass --agent-path to verify Docker bind-mount access",
        }
    target = agent_path.expanduser().resolve()
    if not target.exists():
        return {
            "status": "failed",
            "docker_available": docker_bin is not None,
            "path": str(target),
            "error": f"agent path does not exist: {target}",
        }
    if docker_bin is None:
        return {
            "status": "failed",
            "docker_available": False,
            "path": str(target),
            "error": "docker is not on PATH",
        }
    try:
        probe = subprocess.run(
            [
                docker_bin,
                "run",
                "--rm",
                "--mount",
                f"type=bind,source={target},target=/alk-check,readonly",
                "alpine:3.20",
                "test",
                "-r",
                "/alk-check",
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "status": "failed",
            "docker_available": True,
            "path": str(target),
            "error": str(exc),
        }
    if probe.returncode == 0:
        return {
            "status": "passed",
            "docker_available": True,
            "path": str(target),
        }
    detail = (probe.stderr or probe.stdout or "").strip() or f"exit {probe.returncode}"
    return {
        "status": "failed",
        "docker_available": True,
        "path": str(target),
        "error": f"Docker could not bind-mount {target}: {detail}",
    }


def _check_stray_containers(
    *, probe: bool = False, cleanup: bool = False
) -> dict[str, Any]:
    if not probe and not cleanup:
        return {
            "status": "skipped",
            "running": [],
            "removed": [],
            "reason": (
                "pass --strict-local, --agent-path, or --cleanup-strays to "
                "inspect stray alk-store-* containers"
            ),
        }
    if shutil.which("docker") is None:
        return {"status": "skipped", "running": [], "removed": []}
    from fi.alk.harness.world.stores import container as store_containers

    try:
        found = store_containers.strays()
        if cleanup and found:
            removed = store_containers.cleanup_strays(found)
            return {
                "status": "cleaned",
                "running": [],
                "removed": removed,
            }
        result: dict[str, Any] = {
            "status": "warning" if found else "clean",
            "running": found,
            "removed": [],
        }
        if found:
            result["hint"] = (
                "Run `agent-learn doctor --cleanup-strays` to remove stray "
                "alk-store-* containers."
            )
        return result
    except Exception as exc:  # noqa: BLE001 - doctor reports diagnostics only
        return {
            "status": "unavailable",
            "running": [],
            "removed": [],
            "error": str(exc),
        }


def _local_runtime_checks(
    *,
    agent_path: Path | None = None,
    cleanup_strays: bool = False,
    probe_strays: bool = False,
) -> dict[str, Any]:
    host_binaries = _check_host_store_binaries()
    docker_bind = _check_docker_bind_mount(agent_path)
    stray_info = _check_stray_containers(
        probe=probe_strays or agent_path is not None,
        cleanup=cleanup_strays,
    )
    missing_binaries = [
        name for name, info in host_binaries.items() if not info["available"]
    ]
    local_ok = not missing_binaries and docker_bind.get("status") != "failed"
    return {
        "status": "passed" if local_ok else "warning",
        "host_binaries": host_binaries,
        "missing_host_binaries": missing_binaries,
        "docker_bind_mount": docker_bind,
        "stray_containers": stray_info,
    }


def _emit_doctor_payload(payload: Dict[str, Any], parsed: argparse.Namespace) -> None:
    if parsed.output:
        output_path = Path(parsed.output).expanduser().resolve()
        output_path.parent.mkdir(parents=True, exist_ok=True)
        payload.setdefault("outputs_written", []).append(str(output_path))
        output_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if not parsed.quiet:
        print(json.dumps(payload, indent=2, sort_keys=True))


def doctor_cli(args: Sequence[str] = ()) -> int:
    parser = argparse.ArgumentParser(
        prog="agent-learn doctor",
        description="Verify the Agent Learning Kit trinity consolidation boundary.",
    )
    parser.add_argument(
        "--path",
        default=None,
        help="Inspect a source or environment directory for missing extras and host binaries.",
    )
    parser.add_argument(
        "--on",
        choices=[target.value for target in _DoctorExecutionTarget],
        default=None,
        help="Target execution mode to check requirements for.",
    )
    parser.add_argument(
        "--command",
        action="append",
        choices=[command.value for command in _DoctorEnvCommand],
        default=[],
        help="Check requirements for specific alk env commands.",
    )
    parser.add_argument(
        "-o",
        "--output",
        default=None,
        help="Write the doctor status JSON payload to this path.",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Do not print the status payload to stdout.",
    )
    parser.add_argument(
        "--agent-path",
        default=None,
        help="Optional agent folder to verify Docker bind-mount access.",
    )
    parser.add_argument(
        "--cleanup-strays",
        action="store_true",
        help="Force-remove any stray alk-store-* containers left by prior runs.",
    )
    parser.add_argument(
        "--strict-local",
        action="store_true",
        help=(
            "Return non-zero if local runtime checks (host postgres/initdb/"
            "redis-server or --agent-path Docker bind-mount) fail."
        ),
    )
    parsed = parser.parse_args(list(args))

    on_platform = parsed.on == _DoctorExecutionTarget.PLATFORM.value
    if parsed.path is not None or on_platform or parsed.command:
        target_path: Optional[Path] = None
        if parsed.path is not None:
            target_path = Path(parsed.path).expanduser()
            if not target_path.is_dir():
                print(
                    f"doctor: path does not exist or is not a directory: {parsed.path}",
                    file=sys.stderr,
                )
                return 2
        payload = inspect_path_requirements(
            target_path,
            on_platform=on_platform,
            commands=parsed.command,
        )
        _emit_doctor_payload(payload, parsed)
        gaps = payload["gaps"]
        if gaps:
            print(f"doctor: failed — {len(gaps)} missing requirement(s):", file=sys.stderr)
            for gap in gaps:
                print(f"  - {gap['need']} ({gap['signal']}): {gap['hint']}", file=sys.stderr)
            return 1
        print("doctor: passed — all detected requirements are available", file=sys.stderr)
        return 0

    from fi.alk import trinity

    payload = trinity.trinity_status()
    local_runtime = _local_runtime_checks(
        agent_path=Path(parsed.agent_path) if parsed.agent_path else None,
        cleanup_strays=bool(parsed.cleanup_strays),
        probe_strays=bool(parsed.strict_local),
    )
    payload["local_runtime"] = local_runtime
    _emit_doctor_payload(payload, parsed)
    summary = payload.get("summary") or {}
    status = str(payload.get("status", "unknown"))
    missing_public = len(summary.get("missing_public_modules") or [])
    missing_engine = len(summary.get("missing_engine_modules") or [])
    print(
        f"doctor: {status} — "
        f"missing public modules: {missing_public}, "
        f"missing engine modules: {missing_engine}",
        file=sys.stderr,
    )
    if status != "passed":
        return int(payload.get("exit_code") or 1)
    if parsed.strict_local and local_runtime["status"] != "passed":
        return 1
    return 0
