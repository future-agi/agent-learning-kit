"""Local implementation of the hosted ALK sandbox boundary.

The platform talks to this HTTP contract in development. Production can replace the
implementation with a Kubernetes or microVM service without changing platform job APIs.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import threading
from pathlib import Path
from pathlib import PurePosixPath
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit
import uuid

from contextlib import asynccontextmanager

from fastapi import (
    Depends,
    FastAPI,
    File,
    Form,
    Header,
    HTTPException,
    Request,
    UploadFile,
    status,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationError,
    model_validator,
)

from fi.simulate.runtime.spec import SecretRef

from ..providers.agent import _redact
from .bundle_v2 import SecretPurpose
from ._links import agent_overview_path, legacy_run_path
from .credentials import (
    CredentialManifest,
    CredentialRequirement,
    RequirementKind,
    RequirementStatus,
    discover_credentials,
)
from .executor import GitHubSourceAcquirer, SourceAcquisitionError
from .github import parse_github_location
from .isolated_process import _finish
from .job import (
    AgentConnection,
    ExecutionMode,
    HarnessArtifactPolicy,
    parse_execution_manifest,
    HarnessJob,
    HarnessJobStatus,
    HarnessStage,
    ProviderExecutionMode,
    RepositorySource,
    SourceKind,
    SourceVisibility,
    WebsiteSource,
    is_commit_sha,
)
from .refusals import (
    AGENT_FIELDS,
    SOURCE_FIELDS,
    JobRefused,
    Place,
    by_field,
    in_job,
    in_plan,
)
from .packaging import PackagingManifest, inspect_packaging
from .provision import ProvisionError, source_fingerprint, stop
from .world.snapshot import load_untestable_rules
from .secrets import (
    CONTROLLER_CONNECTION_NAMES,
    RUNNER_RESERVED_ENVIRONMENT as _RUNNER_RESERVED_ENVIRONMENT,  # noqa: F401
    RUNTIME_CONFIGURATION_NAMES_ENV,
    SecretResolutionError,
    TARGET_PROVIDER_ALIASES_ENV,
    agent_value_name_reserved,
    client_name_reserved,
    tool_credential_name,
    controller_name_reserved,
    resolve_worker_secrets,
    runner_name_reserved,
    worker_environment,
)
from .source_folder import SubfolderNotFound, agent_folder, subfolder_not_found


_CONTROLLER_TOKEN = uuid.uuid4().hex
_SANDBOX_JOB_PREFIX = "ALK_JOB_"
_SANDBOX_FILE_PREFIX = "ALK_SECRET_FILE_"


class LocalSandboxRequest(BaseModel):
    # A 422 must not echo a submitted value (a secret) back.
    model_config = ConfigDict(hide_input_in_errors=True)

    source_path: str | None = None
    source_id: str | None = None
    provider_only: bool = False
    website: WebsiteSource | dict[str, Any] | None = None
    github_repository: str | None = None
    github_ref: str | None = None
    github_commit_sha: str | None = None
    github_visibility: SourceVisibility = SourceVisibility.PUBLIC
    github_installation_id: str | None = None
    github_subfolder: str | None = None
    scenario_count: int = Field(default=10, ge=1, le=200)
    seed: int | None = None
    agent_name: str | None = None
    connector: str = "auto"
    connector_mode: ProviderExecutionMode | None = None
    connector_config: dict[str, Any] = Field(default_factory=dict)
    secret_refs: dict[str, SecretRef] = Field(default_factory=dict)
    environment_values: dict[str, SecretStr] = Field(default_factory=dict)
    platform_run_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _one_source(self) -> "LocalSandboxRequest":
        if (
            sum(
                bool(value)
                for value in (
                    self.source_path,
                    self.source_id,
                    self.github_repository,
                    self.provider_only,
                    self.website,
                )
            )
            != 1
        ):
            raise ValueError("exactly_one_source_required")
        if self.provider_only and (
            self.connector not in {"retell", "retell_chat", "vapi", "livekit"}
            or self.connector_mode is not ProviderExecutionMode.CONNECT_ONLY
        ):
            raise ValueError("provider_only_requires_connect_only_provider")
        if self.github_subfolder:
            if not self.github_repository:
                raise ValueError(
                    "A subfolder needs a GitHub repository to read it from."
                )
            # The older authoring path would ignore the folder without saying so.
            if self.metadata.get("generic_harness_v1") is not True:
                raise ValueError(
                    "A subfolder needs the generic harness, which this job didn't ask for."
                )
        _validate_environment_values(self.environment_values, self.secret_refs)
        _validate_controller_names(self.connector_config, self.secret_refs)
        if self.github_repository:
            self._check_commit_sha()
        return self

    def _check_commit_sha(self) -> None:
        """A GitHub job runs hosted, and the job refuses a hosted GitHub job without the commit
        it checks out, or with one that isn't 40 hex characters. Refuse it here, at the
        boundary, before submit claims any upload.

        Checked after the reserved names, so those are reported first, and only for a location
        that is a GitHub repository: submit refuses any other location for what it is (a 400),
        which would otherwise show only once a commit was added."""
        try:
            parse_github_location(self.github_repository or "")
        except ValueError:
            return
        if not self.github_commit_sha:
            raise ValueError("github_commit_sha_required")
        if not is_commit_sha(self.github_commit_sha):
            raise ValueError("github_commit_sha_invalid")


class SandboxPreflightRequest(BaseModel):
    # A 422 must not echo a submitted value (a secret) back.
    model_config = ConfigDict(hide_input_in_errors=True)

    source_path: str | None = None
    source_id: str | None = None
    website: WebsiteSource | dict[str, Any] | None = None
    github_repository: str | None = None
    github_visibility: SourceVisibility = SourceVisibility.PUBLIC
    github_installation_id: str | None = None
    connector_config: dict[str, Any] = Field(default_factory=dict)
    secret_refs: dict[str, SecretRef] = Field(default_factory=dict)
    environment_values: dict[str, SecretStr] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _one_source(self) -> "SandboxPreflightRequest":
        if (
            sum(
                bool(value)
                for value in (
                    self.source_path,
                    self.source_id,
                    self.github_repository,
                    self.website,
                )
            )
            != 1
        ):
            raise ValueError("exactly_one_source_required")
        _validate_environment_values(self.environment_values, self.secret_refs)
        _validate_controller_names(self.connector_config, self.secret_refs)
        return self


class SandboxRerunRequest(BaseModel):
    """Fresh credentials for replaying an already-built harness session.

    The saved contract, sealed environment bundle and scenarios are reused. Secret values are
    deliberately supplied again (or resolved from fresh references); they are never recovered
    from the completed job's persisted payload.
    """

    # A 422 must not echo a submitted value (a secret) back.
    model_config = ConfigDict(hide_input_in_errors=True)

    secret_refs: dict[str, SecretRef] = Field(default_factory=dict)
    environment_values: dict[str, SecretStr] = Field(default_factory=dict)
    only: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _valid_environment(self) -> "SandboxRerunRequest":
        _validate_environment_values(self.environment_values, self.secret_refs)
        # The same alias checks a submit runs: a rerun's refs reach docker compose's environment
        # under their own names just as a submit's do.
        _validate_controller_names({}, self.secret_refs)
        return self


class SandboxPreflightResponse(BaseModel):
    source_kind: SourceKind
    source_label: str
    ready_to_submit: bool
    can_submit_for_authoring: bool = False
    configuration_status: str = "selection_pending"
    checkout_required: bool = False
    credentials: CredentialManifest
    packaging: PackagingManifest | None = None
    notes: list[str] = Field(default_factory=list)


class SandboxJobResponse(BaseModel):
    job: HarnessJob
    status: HarnessJobStatus
    events: list[dict[str, Any]] = Field(default_factory=list)
    stage_outputs: list[dict[str, Any]] = Field(default_factory=list)
    artifact_path: str | None = None
    credentials: CredentialManifest | None = None
    stage_outputs: list[dict[str, Any]] = Field(default_factory=list)
    adjustments: list[dict[str, Any]] = Field(default_factory=list)


class SandboxAdjustmentRequest(BaseModel):
    instruction: str = Field(min_length=1, max_length=2_000)
    client_request_id: str | None = Field(default=None, max_length=128)
    target_stage: Literal["understand", "environment", "scenarios"] | None = None
    scenario_delta: int | None = Field(default=None, ge=1)


class UploadedSourceResponse(BaseModel):
    source_id: str
    name: str
    file_count: int
    total_bytes: int


class UploadedSecretFileResponse(BaseModel):
    """Opaque handle for a file that is materialized only at the worker boundary."""

    environment_name: str
    secret_ref: SecretRef
    size: int


# How a cancelled job's worker is stopped. Tests patch these on the module.
_STOP_GRACE_SECONDS = 10.0
_STOP_POLL_SECONDS = 0.05
_REAP_SECONDS = 5.0
_STOP_OUTPUT_SECONDS = 150
# How long a server stop waits for its jobs' cleanup. A deployment gives the service a stop grace
# above this (Compose's stop_grace_period, e.g. 180s) and an init, or docker kills the cleanup
# after its default 10 s.
_CANCEL_WAIT_SECONDS = 170
# How long a /cancel request waits for the job's cleanup before it answers; the platform's client
# reads /cancel with a 30 s timeout. The job's own task carries on with the cleanup.
_CANCEL_RESPONSE_SECONDS = 20


_ALLOWED_WORKER_MODULES: dict[str, str] = {
    "fi.alk.harness.cli": "fi.alk.harness.cli",
    "fi.alk.harness.sandbox_worker": "fi.alk.harness.sandbox_worker",
}


def _start_worker(
    command: list[str], *, log_handle: Any, env: dict[str, str]
) -> subprocess.Popen:
    """Start a worker in its own session. Synchronous, so a loop shutting down can't cancel it
    halfway: asyncio's own start can wait for good when the loop closes mid-start."""
    if (
        len(command) < 3
        or command[0] != sys.executable
        or command[1] != "-m"
        or command[2] not in _ALLOWED_WORKER_MODULES
    ):
        raise ValueError(f"disallowed worker command: {command[:3]!r}")
    module = _ALLOWED_WORKER_MODULES[command[2]]
    worker_args = [str(arg) for arg in command[3:]]
    return subprocess.Popen(
        [sys.executable, "-m", module, *worker_args],
        executable=sys.executable,
        shell=False,
        stdout=log_handle,
        stderr=subprocess.STDOUT,
        start_new_session=True,
        env=env,
    )


async def _worker_exit(process: subprocess.Popen) -> int:
    """The worker's exit code (`-signal` for a signal), polled so a cancel lands between polls."""
    while (code := process.poll()) is None:
        await asyncio.sleep(0.25)
    return code


def _signal_group(pgid: int, sig: signal.Signals) -> None:
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        # PermissionError is what macOS gives for a group whose leader exited unreaped.
        pass


def _stop_worker(process: subprocess.Popen) -> None:
    """Stop a worker and everything in its process group, then reap it. Safe to call twice."""
    if process.pid <= 1 or process.returncode is not None:
        # Already reaped before this call, so its pid may belong to someone else by now.
        return
    pgid = process.pid
    _signal_group(pgid, signal.SIGTERM)
    gone = False
    deadline = time.monotonic() + _STOP_GRACE_SECONDS
    while time.monotonic() < deadline:
        # Reap the leader as it exits: an unreaped leader still counts as a group member.
        process.poll()
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            gone = True
            break
        except PermissionError:
            # macOS: only an unreaped zombie is left.
            break
        time.sleep(_STOP_POLL_SECONDS)
    if not gone:
        # A group seen gone is never signalled again: its id could be reused.
        _signal_group(pgid, signal.SIGKILL)
    try:
        process.wait(timeout=_REAP_SECONDS)
    except subprocess.TimeoutExpired:
        logger.warning(
            "sandbox worker %s not reaped %ss after SIGKILL", pgid, _REAP_SECONDS
        )


class LocalSandbox:
    def __init__(
        self,
        root: Path,
        *,
        max_concurrency: int = 2,
        upload_root: Path | None = None,
        secret_file_root: Path | None = None,
    ) -> None:
        self.root = root.expanduser().resolve()
        self.jobs_root = self.root / "jobs"
        self.artifacts_root = self.root / "artifacts"
        self.uploads_root = (
            (
                upload_root
                or Path(
                    os.getenv("ALK_SANDBOX_UPLOAD_ROOT", str(self.root / "uploads"))
                )
            )
            .expanduser()
            .resolve()
        )
        self.jobs_root.mkdir(parents=True, exist_ok=True)
        self.artifacts_root.mkdir(parents=True, exist_ok=True)
        self.uploads_root.mkdir(parents=True, exist_ok=True)
        self.secret_files_root = (
            (
                secret_file_root
                or Path(
                    os.getenv(
                        "ALK_SANDBOX_SECRET_FILE_ROOT",
                        str(self.root / "secret-files"),
                    )
                )
            )
            .expanduser()
            .resolve()
        )
        # A sandbox-service restart orphans every in-flight worker. Secret files therefore have
        # no legitimate consumer after restart and must fail closed instead of lingering on disk.
        shutil.rmtree(self.secret_files_root, ignore_errors=True)
        for subdir in ("pending", "jobs"):
            path = self.secret_files_root / subdir
            path.mkdir(parents=True, mode=0o700, exist_ok=True)
            try:
                os.chmod(path, 0o700)
            except OSError:
                pass
        self._semaphore = asyncio.Semaphore(max(1, max_concurrency))
        self._tasks: dict[str, asyncio.Task[None]] = {}
        if sys.version_info < (3, 11):
            from weakref import WeakSet

            self._cancel_requested: WeakSet[asyncio.Task[None]] = WeakSet()
        # Values supplied through the platform's .env flow live only for the lifetime of the
        # job. Persisted job/state artifacts contain the opaque mounted references created below.
        self._ephemeral_secrets: dict[str, dict[str, str]] = {}
        self._ephemeral_secret_file_names: dict[str, set[str]] = {}
        # The aliases the caller sent as target_provider refs for the latest run of each job (a
        # rerun rebuilds them from its own refs). They never become controller variables.
        self._ephemeral_target_aliases: dict[str, frozenset[str]] = {}
        self._recover_orphans()

    async def upload_secret_file(
        self, uploaded: UploadFile, environment_name: str
    ) -> UploadedSecretFileResponse:
        """Stage one credential file and return a bearer-style opaque reference.

        Contents never enter a request JSON, job, bundle, event, log or artifact. The upload is
        claimed by exactly one job and removed at that job's terminal boundary.
        """
        name = str(environment_name).strip()
        if not _ENVIRONMENT_NAME.fullmatch(name):
            raise HTTPException(status_code=400, detail="environment_name is invalid")
        if _runner_owned(name) or client_name_reserved(name):
            raise HTTPException(status_code=400, detail="environment_name is reserved")
        self._purge_stale_secret_files()
        identifier = str(uuid.uuid4())
        name_digest = hashlib.sha256(name.encode()).hexdigest()[:12].upper()
        internal_key = (
            f"ALK_SECRET_FILE_{identifier.replace('-', '').upper()}_{name_digest}"
        )
        destination = self.secret_files_root / "pending" / identifier
        total = 0
        try:
            with destination.open("xb") as handle:
                while chunk := await uploaded.read(1024 * 1024):
                    total += len(chunk)
                    if total > 5 * 1024 * 1024:
                        raise HTTPException(
                            status_code=413,
                            detail="credential file may not exceed 5 MiB",
                        )
                    handle.write(chunk)
            destination.chmod(0o600)
            if total == 0:
                raise HTTPException(status_code=400, detail="credential file is empty")
            if name == "GOOGLE_APPLICATION_CREDENTIALS":
                try:
                    document = json.loads(destination.read_text(encoding="utf-8"))
                except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise HTTPException(
                        status_code=400,
                        detail="Google application credentials must be a valid JSON object",
                    ) from exc
                if not isinstance(document, dict) or not document:
                    raise HTTPException(
                        status_code=400,
                        detail="Google application credentials must be a valid JSON object",
                    )
        except Exception:
            destination.unlink(missing_ok=True)
            raise
        return UploadedSecretFileResponse(
            environment_name=name,
            secret_ref=SecretRef(
                manager="mounted",
                key=internal_key,
                # Credential files configure the submitted target process and therefore use
                # the same Bundle V2 admission purpose as text environment values.
                purpose="target_provider",
            ),
            size=total,
        )

    def _claim_secret_files(
        self, job_id: str, references: dict[str, SecretRef]
    ) -> tuple[dict[str, str], set[str]]:
        """Atomically move provider uploads into one job-private directory."""
        self._purge_stale_secret_files()
        candidates: list[tuple[str, str, Path]] = []
        for environment_name, reference in references.items():
            if reference.manager != "mounted" or not reference.key.startswith(
                "ALK_SECRET_FILE_"
            ):
                continue
            suffix = reference.key.removeprefix("ALK_SECRET_FILE_")
            match = re.fullmatch(r"([0-9A-F]{32})_([0-9A-F]{12})", suffix)
            expected_digest = (
                hashlib.sha256(environment_name.encode()).hexdigest()[:12].upper()
            )
            if match is None or match.group(2) != expected_digest:
                raise HTTPException(
                    status_code=400, detail="secret_file_reference_invalid"
                )
            identifier = str(uuid.UUID(hex=match.group(1).lower()))
            source = self.secret_files_root / "pending" / identifier
            if not source.is_file():
                raise HTTPException(
                    status_code=400,
                    detail="secret_file_reference_unavailable_or_consumed",
                )
            candidates.append((environment_name, reference.key, source))
        if not candidates:
            return {}, set()
        job_root = self.secret_files_root / "jobs" / job_id
        job_root.mkdir(mode=0o700)
        claimed: dict[str, str] = {}
        names: set[str] = set()
        try:
            for environment_name, internal_key, source in candidates:
                target = job_root / environment_name
                source.replace(target)
                target.chmod(0o400)
                claimed[internal_key] = str(target)
                names.add(environment_name)
        except Exception:
            shutil.rmtree(job_root, ignore_errors=True)
            raise
        return claimed, names

    def _return_job_secret_files(
        self, job_id: str, references: dict[str, SecretRef]
    ) -> None:
        """Undo ``_claim_secret_files`` for a job that was refused: each upload goes back to
        pending/ under its own id, so the caller can fix the request and send it again. The
        upload keeps its original age, so the pending TTL still applies."""
        job_root = self.secret_files_root / "jobs" / job_id
        for environment_name, reference in references.items():
            match = re.fullmatch(
                r"ALK_SECRET_FILE_([0-9A-F]{32})_[0-9A-F]{12}", reference.key
            )
            claimed = job_root / environment_name
            if reference.manager != "mounted" or match is None or not claimed.is_file():
                continue
            identifier = str(uuid.UUID(hex=match.group(1).lower()))
            pending = self.secret_files_root / "pending" / identifier
            claimed.chmod(0o600)
            claimed.replace(pending)

    def _delete_job_secret_files(self, job_id: str) -> None:
        shutil.rmtree(self.secret_files_root / "jobs" / job_id, ignore_errors=True)

    def _purge_stale_secret_files(self) -> None:
        ttl = max(60, int(os.getenv("ALK_SECRET_FILE_TTL_SECONDS", "900")))
        cutoff = time.time() - ttl
        for path in (self.secret_files_root / "pending").iterdir():
            try:
                if path.is_file() and path.stat().st_mtime < cutoff:
                    path.unlink()
            except FileNotFoundError:
                continue

    async def upload_source(
        self, files: list[UploadFile], paths: list[str], name: str
    ) -> UploadedSourceResponse:
        if not files or len(files) != len(paths):
            raise HTTPException(
                status_code=400, detail="one relative path is required per file"
            )
        if len(files) > 5_000:
            raise HTTPException(
                status_code=413, detail="source may contain at most 5000 files"
            )
        source_id = str(uuid.uuid4())
        staging = self.uploads_root / f".{source_id}.uploading"
        destination = self.uploads_root / source_id
        staging.mkdir(mode=0o700)
        total = 0
        seen: set[str] = set()
        try:
            for uploaded, raw_path in zip(files, paths, strict=True):
                relative = _safe_uploaded_path(raw_path)
                key = relative.as_posix()
                if key in seen:
                    raise HTTPException(
                        status_code=400, detail=f"duplicate source path: {key}"
                    )
                seen.add(key)
                target = staging.joinpath(*relative.parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                file_size = 0
                starts_with_shebang = False
                with target.open("xb") as handle:
                    while chunk := await uploaded.read(1024 * 1024):
                        if file_size == 0:
                            starts_with_shebang = chunk.startswith(b"#!")
                        file_size += len(chunk)
                        total += len(chunk)
                        if file_size > 50 * 1024 * 1024 or total > 200 * 1024 * 1024:
                            raise HTTPException(
                                status_code=413,
                                detail="source exceeds the 50 MiB file or 200 MiB bundle limit",
                            )
                        handle.write(chunk)
                target.chmod(0o755 if starts_with_shebang else 0o644)
            manifest = {
                "source_id": source_id,
                "name": (name or "uploaded-agent")[:255],
                "file_count": len(files),
                "total_bytes": total,
                "created_at": _now(),
            }
            staging.replace(destination)
            _write_json(
                self.uploads_root / f"{source_id}.json",
                manifest,
            )
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            shutil.rmtree(destination, ignore_errors=True)
            (self.uploads_root / f"{source_id}.json").unlink(missing_ok=True)
            raise
        return UploadedSourceResponse(
            source_id=source_id,
            name=(name or "uploaded-agent")[:255],
            file_count=len(files),
            total_bytes=total,
        )

    def uploaded_source(self, source_id: str) -> Path:
        if not re.fullmatch(r"[0-9a-f-]{36}", source_id):
            raise HTTPException(status_code=400, detail="source_id is invalid")
        source = (self.uploads_root / source_id).resolve()
        if source.parent != self.uploads_root or not source.is_dir():
            raise HTTPException(status_code=404, detail="uploaded source was not found")
        if not (self.uploads_root / f"{source_id}.json").is_file():
            raise HTTPException(status_code=400, detail="uploaded source is incomplete")
        return source

    def _recover_orphans(self) -> None:
        for path in self.jobs_root.glob("*/state.json"):
            state = _read_json(path)
            if state.get("stage") not in _TERMINAL_STAGES:
                controller_pid = int(state.get("controller_pid", 0) or 0)
                controller_identity = str(state.get("controller_identity") or "")
                controller_token = str(state.get("controller_token") or "")
                if (
                    controller_pid == os.getpid()
                    and controller_token == _CONTROLLER_TOKEN
                ) or (
                    controller_pid > 0
                    and controller_identity
                    and _process_identity(controller_pid) == controller_identity
                ):
                    # Another app object or health process may inspect the same provider root.
                    # It must not declare a job orphaned while the owning controller still exists.
                    continue
                state.update(
                    stage=HarnessStage.FAILED.value,
                    detail="sandbox service restarted while the job was running",
                    updated_at=_now(),
                )
                _write_json(path, state)

    def _job_secret_refs(
        self, identifier: str, request: LocalSandboxRequest, *, hosted: bool
    ) -> tuple[dict[str, SecretRef], dict[str, str], set[str]]:
        """Refs, values (keyed by internal key), and secret-file names for one new job."""
        # Job keys are public through GET /v1/jobs, so a sandbox prefix proves nothing about
        # who minted a key. Refusing every incoming ref that uses one, except an upload the
        # claim binds to its own alias, is what lets the resolver trust a prefixed vault key.
        for alias, reference in request.secret_refs.items():
            if reference.key.startswith(_SANDBOX_JOB_PREFIX) or (
                reference.key.startswith(_SANDBOX_FILE_PREFIX)
                and reference.manager != "mounted"
            ):
                raise HTTPException(
                    status_code=400,
                    detail=f"sandbox_secret_reference_refused: {alias}",
                )
            if hosted and reference.manager == "platform-vault":
                # The resolver answers only the vault keys this sandbox mints for the job, so an
                # incoming one could only fail later, after the job took a slot. Refuse it now,
                # with the code the resolver would give.
                raise HTTPException(
                    status_code=400,
                    detail=f"sandbox_vault_reference_unknown: {alias}",
                )
        claimed_files, secret_file_names = self._claim_secret_files(
            identifier, request.secret_refs
        )
        # Hosted jobs admit only vault refs. The sandbox stands in for the hosting side's
        # vault, and resolves these keys from this job's in-memory values only.
        manager = "platform-vault" if hosted else "mounted"
        refs = {
            alias: reference
            for alias, reference in request.secret_refs.items()
            if not reference.key.startswith((_SANDBOX_JOB_PREFIX, _SANDBOX_FILE_PREFIX))
        }
        website_auth_alias: str | None = None
        if isinstance(request.website, WebsiteSource):
            website_auth_alias = request.website.auth_secret_alias
        elif isinstance(request.website, Mapping):
            raw_alias = request.website.get("auth_secret_alias")
            if isinstance(raw_alias, str) and raw_alias.strip():
                website_auth_alias = raw_alias.strip()
        values: dict[str, str] = {}
        job_prefix = f"{_SANDBOX_JOB_PREFIX}{identifier.replace('-', '').upper()}_"
        for index, (name, value) in enumerate(request.environment_values.items()):
            internal_key = f"{job_prefix}{index}"
            refs[name] = SecretRef(
                manager=manager,
                key=internal_key,
                # Values entered for a run configure the submitted target runtime. Bundle V2
                # admits secrets by purpose, so a descriptive free-form purpose causes the
                # certified process provider to drop an otherwise valid value.
                purpose=(
                    SecretPurpose.TARGET_SITE_LOGIN.value
                    if website_auth_alias and name == website_auth_alias
                    else "target_provider"
                ),
            )
            values[internal_key] = value.get_secret_value()
        # Only an upload the claim bound to this alias is minted. The claim's digest check already
        # binds every mounted upload key to its alias, so this is a second guard behind it, not
        # the only one: nothing should rely on it alone.
        for alias, reference in request.secret_refs.items():
            if (
                reference.manager == "mounted"
                and reference.key.startswith(_SANDBOX_FILE_PREFIX)
                and alias in secret_file_names
            ):
                refs[alias] = SecretRef(
                    manager=manager, key=reference.key, purpose="target_provider"
                )
        values.update(claimed_files)
        return refs, values, secret_file_names

    def submit(self, request: LocalSandboxRequest) -> SandboxJobResponse:
        source = (
            _allowed_source(request.source_path)
            if request.source_path
            else self.uploaded_source(request.source_id)
            if request.source_id
            else None
        )
        identifier = str(uuid.uuid4())
        if request.provider_only:
            source = self.jobs_root / identifier / "provider-source"
        elif request.website:
            source = self.jobs_root / identifier / "website-source"
        run_id = f"harness-{identifier}"
        github_location = (
            _github_location(request.github_repository)
            if request.github_repository
            else None
        )
        github_repository = github_location.repository if github_location else None
        hosted = bool(request.source_id or request.github_repository or request.website)
        try:
            # Inside the try so a refusal or raise after the claim still deletes the claim.
            job_refs, mounted_values, secret_file_names = self._job_secret_refs(
                identifier, request, hosted=hosted
            )
            # The source, the agent, the artifact policy and the scenario plan are each judged
            # on their own and every refusal kept, so faults in any of them are heard at once.
            # The job's own checks run only once all of them pass, and stop at the first.
            refused: list[tuple[ValidationError, Place | None]] = []
            source_spec: RepositorySource | None = None
            agent: AgentConnection | None = None
            artifacts: HarnessArtifactPolicy | None = None
            try:
                source_spec = (
                    RepositorySource(kind=SourceKind.PROVIDER)
                    if request.provider_only
                    else RepositorySource(
                        kind=SourceKind.WEBSITE,
                        website=request.website,  # type: ignore[arg-type]
                    )
                    if request.website
                    else RepositorySource(
                        kind=SourceKind.ARCHIVE,
                        archive_artifact_id=request.source_id,
                    )
                    if request.source_id
                    else RepositorySource(
                        kind=SourceKind.LOCAL_REPOSITORY, local_path=str(source)
                    )
                    if source
                    else RepositorySource(
                        kind=SourceKind.GITHUB,
                        repository=github_repository,
                        ref=(github_location.ref if github_location else None)
                        or request.github_ref,
                        commit_sha=request.github_commit_sha,
                        visibility=request.github_visibility,
                        installation_id=request.github_installation_id,
                        subfolder=request.github_subfolder,
                    )
                )
            except ValidationError as exc:
                refused.append((exc, by_field(SOURCE_FIELDS)))
            try:
                agent = AgentConnection(
                    connector=request.connector,
                    mode=request.connector_mode,
                    config=request.connector_config,
                    secret_refs=job_refs,
                )
            except ValidationError as exc:
                refused.append((exc, by_field(AGENT_FIELDS)))
            try:
                artifacts = HarnessArtifactPolicy(
                    level="full", allow_bundle_download=True
                )
            except ValidationError as exc:
                # Submit chooses the policy: nothing the caller sent is at fault.
                refused.append((exc, None))
            manifest = request.metadata.get("execution_manifest")
            if manifest is not None:
                try:
                    parse_execution_manifest(manifest, request.scenario_count)
                except ValidationError as exc:
                    refused.append((exc, in_plan))
            if refused or source_spec is None or agent is None or artifacts is None:
                raise JobRefused(refused, job_id=identifier)
            try:
                job = HarnessJob(
                    job_id=identifier,
                    run_id=run_id,
                    execution=ExecutionMode.HOSTED if hosted else ExecutionMode.LOCAL,
                    source=source_spec,
                    agent=agent,
                    scenario_count=request.scenario_count,
                    seed=request.seed,
                    artifacts=artifacts,
                    platform_run_id=request.platform_run_id,
                    metadata={
                        **request.metadata,
                        "agent_name": request.agent_name
                        or (
                            _uploaded_source_name(source)
                            if request.source_id and source
                            else (
                                urlsplit(source_spec.website.url).hostname or "website"
                            )
                            if source_spec.website is not None
                            else source.name
                            if source
                            else str(github_repository).split("/")[-1]
                        ),
                        "source_kind": source_spec.kind.value,
                        # Both dotenv values and credential-file paths are runtime configuration. Only
                        # their names are persisted; values and provider-local paths remain ephemeral.
                        "environment_value_names": sorted(
                            {*request.environment_values, *secret_file_names}
                        ),
                        "secret_file_names": sorted(secret_file_names),
                    },
                )
            except ValidationError as exc:
                raise JobRefused([(exc, in_job)], job_id=identifier) from None
            directory = self.jobs_root / identifier
            directory.mkdir()
            if request.provider_only or request.website:
                assert source is not None
                source.mkdir()
            _write_json(directory / "job.json", job.model_dump(mode="json"))
            _write_json(
                directory / "state.json",
                {
                    "job_id": identifier,
                    "run_id": run_id,
                    "stage": HarnessStage.QUEUED.value,
                    "updated_at": _now(),
                    "detail": "waiting for a local sandbox slot",
                    "completed_scenarios": 0,
                    "total_scenarios": request.scenario_count,
                    "attempt": 1,
                    "controller_pid": os.getpid(),
                    "controller_identity": _process_identity(os.getpid()),
                    "controller_token": _CONTROLLER_TOKEN,
                },
            )
        except Exception as exc:
            try:
                if isinstance(exc, JobRefused):
                    # The caller fixes the request and sends it again, with the same uploads.
                    self._return_job_secret_files(identifier, request.secret_refs)
            except OSError:
                # The refusal still stands and is still answered; the uploads that could not go
                # back are deleted with the claim, so the caller uploads them again.
                logger.exception(
                    "job_refused_uploads_not_returned: job_id=%s", identifier
                )
            finally:
                self._delete_job_secret_files(identifier)
                shutil.rmtree(self.jobs_root / identifier, ignore_errors=True)
            raise
        if mounted_values:
            self._ephemeral_secrets[identifier] = mounted_values
        if secret_file_names:
            self._ephemeral_secret_file_names[identifier] = secret_file_names
        self._tasks[identifier] = asyncio.create_task(self._execute(job, source))
        return self.get(identifier)

    @staticmethod
    def _hosted_rerun_secrets(
        references: dict[str, SecretRef],
        claimed_files: dict[str, str],
        secret_file_names: set[str],
    ) -> dict[str, str]:
        """Resolve a hosted rerun's refs from the files it just claimed, and nothing else."""
        resolved: dict[str, str] = {}
        for alias, reference in references.items():
            # Any other ref would resolve from this server's environment, which holds the
            # runner's own credentials. Only an upload claimed under its own alias passes. The
            # last two conditions repeat what the claim's digest check guarantees: a second
            # guard behind it, not the only one.
            if (
                reference.manager != "mounted"
                or not reference.key.startswith(_SANDBOX_FILE_PREFIX)
                or reference.key not in claimed_files
                or alias not in secret_file_names
            ):
                raise HTTPException(
                    status_code=400,
                    detail=f"sandbox_rerun_secret_refused: {alias}",
                )
            resolved[str(alias)] = claimed_files[reference.key]
        return resolved

    def rerun(self, job_id: str, request: SandboxRerunRequest) -> SandboxJobResponse:
        response = self.get(job_id)
        if not response.status.stage.terminal:
            raise HTTPException(
                status_code=409, detail="harness job is already running"
            )
        task = self._tasks.get(job_id)
        if task is not None and not task.done():
            # A cancel answered before its cleanup ended: the job's state is terminal, but its
            # worker and environment are still being stopped.
            raise HTTPException(status_code=409, detail="harness job is still stopping")
        output = self.artifacts_root / response.job.run_id
        required = (
            output / "contract.json",
            output / "scenarios.json",
            output / "environment-bundle" / "manifest.json",
            output / "platform.json",
        )
        missing = [path.name for path in required if not path.is_file()]
        if missing:
            raise HTTPException(
                status_code=409,
                detail=(
                    "saved harness session cannot be rerun; missing "
                    + ", ".join(missing)
                ),
            )

        runtime_configuration = {
            name: value.get_secret_value()
            for name, value in request.environment_values.items()
        }
        claimed_files, secret_file_names = self._claim_secret_files(
            job_id, request.secret_refs
        )
        try:
            if response.job.execution is ExecutionMode.HOSTED:
                resolved = self._hosted_rerun_secrets(
                    request.secret_refs, claimed_files, secret_file_names
                )
            else:
                try:
                    resolved = _resolve_local_references(
                        request.secret_refs, claimed_files
                    )
                except SecretResolutionError as exc:
                    if str(exc).startswith("secret_reference_reserved"):
                        raise HTTPException(status_code=400, detail=str(exc)) from exc
                    raise
        except Exception:
            self._delete_job_secret_files(job_id)
            raise
        runtime_configuration.update(resolved)
        self._ephemeral_secrets[job_id] = dict(runtime_configuration)
        self._ephemeral_secret_file_names[job_id] = secret_file_names
        # Rebuilt from this request's own refs, not the submit's.
        self._ephemeral_target_aliases[job_id] = _caller_target_aliases(
            request.secret_refs, {*request.environment_values, *secret_file_names}
        )

        state_path = self.jobs_root / job_id / "state.json"
        state = _read_json(state_path)
        operation_started_at = _now()
        state.update(
            stage=HarnessStage.QUEUED.value,
            detail="waiting to restart the saved environment",
            failure=None,
            completed_scenarios=0,
            total_scenarios=(len(request.only) or response.job.scenario_count),
            operation="rerun",
            operation_started_at=operation_started_at,
            attempt=int(state.get("attempt", 0) or 0) + 1,
            updated_at=operation_started_at,
        )
        _write_json(state_path, state)
        self._tasks[job_id] = asyncio.create_task(
            self._execute_rerun(response.job, request.only)
        )
        return self.get(job_id)

    async def _cleanup_cancelled(
        self,
        job: HarnessJob,
        process: subprocess.Popen | None,
        output: Path,
        state_path: Path,
    ) -> None:
        """A cancelled job's cleanup: the state first, then the worker, then its environment.
        Each step's error is logged, so the next one still runs."""
        canceled = True
        try:
            state = _read_json(state_path)
            if state.get("stage") != HarnessStage.CANCELED.value:
                canceled = False
                state.update(
                    stage=HarnessStage.FAILED.value,
                    detail="sandbox service stopped while the job was running",
                    failure={
                        "domain": "infrastructure",
                        "stage": state.get("stage") or HarnessStage.RUNNING.value,
                        "code": "service_stopped",
                        "message": "sandbox service stopped while the job was running",
                        "retryable": False,
                    },
                    updated_at=_now(),
                )
                _write_json(state_path, state)
        except Exception:
            logger.exception("sandbox job %s: state not written on cancel", job.job_id)

        async def stop_worker() -> None:
            if process is None:
                return
            try:
                await asyncio.to_thread(_stop_worker, process)
            except Exception:
                logger.exception("sandbox job %s: worker not stopped", job.job_id)

        if canceled:
            await stop_worker()
            await self._stop_environment(job, output, state_path, canceled)
        else:
            # A service stop: docker kills the server when the worker's grace would end, so the
            # environment's cleanup starts beside the worker's, not after it.
            await asyncio.gather(
                stop_worker(), self._stop_environment(job, output, state_path, canceled)
            )

    async def _stop_environment(
        self, job: HarnessJob, output: Path, state_path: Path, canceled: bool
    ) -> None:
        try:
            await asyncio.wait_for(
                asyncio.to_thread(stop, output), timeout=_STOP_OUTPUT_SECONDS
            )
        except ProvisionError as exc:
            try:
                state = _read_json(state_path)
                state.update(
                    detail=(
                        f"{'canceled' if canceled else 'stopped'}; isolated environment "
                        f"cleanup failed: {exc}"
                    ),
                    updated_at=_now(),
                )
                _write_json(state_path, state)
            except Exception:
                logger.exception(
                    "sandbox job %s: state not written on cancel", job.job_id
                )
        except Exception:
            logger.exception("sandbox job %s: environment not stopped", job.job_id)

    async def _execute_rerun(self, job: HarnessJob, only: list[str]) -> None:
        """Run calls from immutable saved artifacts, with a fresh environment lifecycle."""

        directory = self.jobs_root / job.job_id
        state_path = directory / "state.json"
        output = self.artifacts_root / job.run_id
        # The local runner controls a host Docker daemon. Paths in Compose bind mounts are
        # therefore resolved by that daemon, not inside this service container. Artifacts live
        # on the runner's private volume, so replaying a bundle directly from ``output`` makes
        # repository seed/config files invisible to Docker. Materialize a disposable copy in
        # the provider's Docker-visible upload workspace. Hosted providers must offer the same
        # workspace guarantee even when their implementation is not a nested Docker daemon.
        replay_root = self.uploads_root / ".reruns" / job.job_id
        async with self._semaphore:
            state = _read_json(state_path)
            if state.get("stage") == HarnessStage.CANCELED.value:
                return
            state.update(
                stage=HarnessStage.RUNNING.value,
                detail="restarting the saved environment and running scenarios",
                updated_at=_now(),
            )
            _write_json(state_path, state)
            log_handle = (directory / "worker.log").open("ab")
            process: subprocess.Popen | None = None
            try:
                shutil.rmtree(replay_root, ignore_errors=True)
                replay_root.parent.mkdir(parents=True, exist_ok=True)
                shutil.copytree(output / "environment-bundle", replay_root)
                runtime_configuration = self._ephemeral_secrets.get(job.job_id, {})
                file_names = self._ephemeral_secret_file_names.get(job.job_id, set())
                target_aliases = self._rerun_target_aliases(job)
                child_environment = worker_environment(
                    {
                        name: value
                        for name, value in runtime_configuration.items()
                        if name in CONTROLLER_CONNECTION_NAMES
                        and name not in file_names
                        and name not in target_aliases
                    },
                    runtime_configuration=runtime_configuration,
                )
                child_environment[RUNTIME_CONFIGURATION_NAMES_ENV] = ",".join(
                    sorted(runtime_configuration)
                )
                child_environment[TARGET_PROVIDER_ALIASES_ENV] = ",".join(
                    sorted(target_aliases)
                )
                child_environment["ALK_RUNTIME_SECRET_FILE_NAMES"] = ",".join(
                    sorted(self._ephemeral_secret_file_names.get(job.job_id, set()))
                )
                child_environment["ALK_HOSTED_EXECUTION"] = (
                    "1" if job.execution is ExecutionMode.HOSTED else "0"
                )
                child_environment["ALK_HARNESS_JOB_ID"] = job.job_id

                async def run_stage(command: list[str]) -> int:
                    nonlocal process
                    process = _start_worker(
                        command, log_handle=log_handle, env=child_environment
                    )
                    return await _worker_exit(process)

                environment_up = [
                    sys.executable,
                    "-m",
                    "fi.alk.harness.cli",
                    "environment",
                    "up",
                    "--bundle",
                    str(replay_root),
                    "--out",
                    str(output),
                ]
                simulation = [
                    sys.executable,
                    "-m",
                    "fi.alk.harness.cli",
                    "simulate",
                    "--name",
                    str(job.metadata.get("agent_name") or job.run_id),
                    "--out",
                    str(output),
                ]
                if only:
                    simulation.extend(["--only", *only])
                environment_down = [
                    sys.executable,
                    "-m",
                    "fi.alk.harness.cli",
                    "environment",
                    "down",
                    "--out",
                    str(output),
                ]

                up_code = await run_stage(environment_up)
                simulation_code = 1
                cleanup_code = 0
                if up_code == 0:
                    cancelled = False
                    try:
                        simulation_code = await run_stage(simulation)
                    except asyncio.CancelledError:
                        # The cancel handler's stop(output) brings the environment down.
                        cancelled = True
                        raise
                    finally:
                        if not cancelled:
                            cleanup_code = await run_stage(environment_down)

                # Exit 2 is a completed suite whose submitted agent failed checks.
                successful_execution = (
                    up_code == 0 and simulation_code in (0, 2) and cleanup_code == 0
                )
                failed_stage = (
                    "environment_up"
                    if up_code != 0
                    else "environment_down"
                    if cleanup_code != 0
                    else "simulation"
                )
                failure_stage = (
                    HarnessStage.BUILDING_ENVIRONMENT.value
                    if up_code != 0
                    else HarnessStage.CLEANING_UP.value
                    if cleanup_code != 0
                    else HarnessStage.RUNNING.value
                )
                return_code = (
                    up_code
                    if up_code != 0
                    else cleanup_code
                    if cleanup_code != 0
                    else simulation_code
                )
                state = _read_json(state_path)
                if state.get("stage") != HarnessStage.CANCELED.value:
                    state.update(
                        stage=(
                            HarnessStage.COMPLETED.value
                            if successful_execution
                            else HarnessStage.FAILED.value
                        ),
                        detail=(
                            "saved harness session rerun completed"
                            if successful_execution
                            else f"saved harness session rerun exited {return_code}"
                        ),
                        completed_scenarios=(len(only) if only else job.scenario_count)
                        if successful_execution
                        else 0,
                        failure=None
                        if successful_execution
                        else {
                            "domain": "environment",
                            "stage": failure_stage,
                            "code": "saved_session_rerun_failed",
                            "message": f"{failed_stage} exited {return_code}",
                            "retryable": False,
                        },
                        updated_at=_now(),
                    )
                    _write_json(state_path, state)
            except asyncio.CancelledError:
                # One owner: the job's own task stops its worker and its environment, whoever
                # cancelled it, and no further cancel can cut that short.
                await _finish(
                    asyncio.create_task(
                        self._cleanup_cancelled(job, process, output, state_path)
                    )
                )
                raise
            except Exception as exc:
                state = _read_json(state_path)
                state.update(
                    stage=HarnessStage.FAILED.value,
                    detail=f"{type(exc).__name__}: {exc}",
                    failure={
                        "domain": "infrastructure",
                        "stage": HarnessStage.RUNNING.value,
                        "code": type(exc).__name__,
                        "message": str(exc),
                        "retryable": False,
                    },
                    updated_at=_now(),
                )
                _write_json(state_path, state)
            finally:
                log_handle.close()
                self._release_job(job.job_id)
                shutil.rmtree(replay_root, ignore_errors=True)

    def preflight(self, request: SandboxPreflightRequest) -> SandboxPreflightResponse:
        if request.source_path or request.source_id:
            source = (
                _allowed_source(request.source_path)
                if request.source_path
                else self.uploaded_source(request.source_id or "")
            )
            packaging = inspect_packaging(
                source,
                external_environment=bool(request.environment_values),
            )
            manifest = discover_credentials(
                source,
                secret_refs=request.secret_refs,
                provided_environment={
                    **request.connector_config,
                    **{
                        name: value.get_secret_value()
                        for name, value in request.environment_values.items()
                    },
                },
                template_secrets_required=(
                    request.metadata.get("generic_harness_v1") is not True
                ),
            )
            from .credentials import assess_configuration

            admission = assess_configuration()
            return SandboxPreflightResponse(
                configuration_status=admission.status,
                source_kind=(
                    SourceKind.ARCHIVE
                    if request.source_id
                    else SourceKind.LOCAL_REPOSITORY
                ),
                source_label=(
                    _uploaded_source_name(source) if request.source_id else str(source)
                ),
                ready_to_submit=(
                    manifest.ready
                    and packaging.ready
                    and (packaging.agent_runtime_packaged or not packaging.candidates)
                ),
                can_submit_for_authoring=True,
                notes=[
                    "Runtime selection and configuration validation continue after authoring. Packaging and credential findings are inventory."
                ],
                credentials=manifest,
                packaging=packaging,
            )
        if request.website:
            try:
                website_spec = (
                    request.website
                    if isinstance(request.website, WebsiteSource)
                    else WebsiteSource.model_validate(request.website)
                )
            except ValidationError as exc:
                safe_detail = [
                    {
                        "type": entry["type"],
                        "loc": ["body", "website", *entry["loc"]],
                        "msg": entry["msg"],
                    }
                    for entry in exc.errors(
                        include_url=False,
                        include_input=False,
                        include_context=False,
                    )
                ]
                raise HTTPException(status_code=422, detail=safe_detail) from None
            requirements: list[CredentialRequirement] = []
            if website_spec.auth_secret_alias:
                alias = website_spec.auth_secret_alias
                configured = (
                    alias in request.secret_refs
                    or alias in request.environment_values
                    or alias in request.connector_config
                )
                requirements.append(
                    CredentialRequirement(
                        id="website_auth",
                        environment_name=alias,
                        provider="website",
                        purpose="authenticate to target website during capture",
                        kind=RequirementKind.SECRET,
                        required=True,
                        status=(
                            RequirementStatus.CONFIGURED
                            if configured
                            else RequirementStatus.MISSING
                        ),
                    )
                )
            manifest = CredentialManifest(
                source_digest="0" * 64,
                detected_connectors=[],
                requirements=requirements,
                scanned_files=0,
            )
            return SandboxPreflightResponse(
                source_kind=SourceKind.WEBSITE,
                source_label=website_spec.url,
                ready_to_submit=manifest.ready,
                can_submit_for_authoring=manifest.ready,
                checkout_required=False,
                credentials=manifest,
                notes=[
                    "Website capture runs inside the sandbox without a source repository checkout."
                ],
            )
        location = _github_location(request.github_repository or "")
        repository = location.repository
        requirement = CredentialRequirement(
            id="github_installation",
            environment_name="GITHUB_INSTALLATION",
            provider="github",
            purpose="read private repository source",
            kind=RequirementKind.SECRET,
            required=request.github_visibility is SourceVisibility.PRIVATE,
            status=(
                RequirementStatus.CONFIGURED
                if request.github_installation_id
                else RequirementStatus.MISSING
                if request.github_visibility is SourceVisibility.PRIVATE
                else RequirementStatus.OPTIONAL
            ),
            accepted_secret_types=["github_app_installation"],
        )
        manifest = CredentialManifest(
            source_digest="0" * 64,
            detected_connectors=[],
            requirements=[requirement],
            scanned_files=0,
        )
        return SandboxPreflightResponse(
            source_kind=SourceKind.GITHUB,
            source_label=repository,
            ready_to_submit=manifest.ready,
            can_submit_for_authoring=manifest.ready,
            checkout_required=True,
            credentials=manifest,
            notes=[
                "Agent credential discovery continues inside the sandbox after checkout."
            ],
        )

    def _rerun_target_aliases(self, job: HarnessJob) -> frozenset[str]:
        """The aliases this rerun's own refs carried.

        If none are held, fails closed like ``target_provider_aliases``: every name the rerun
        holds is the agent's, so nothing is promoted to the controller.
        """
        held = self._ephemeral_target_aliases.get(job.job_id)
        if held is not None:
            return held
        return frozenset(self._ephemeral_secrets.get(job.job_id, {}))

    def _resolve_job_secrets(self, job: HarnessJob) -> dict[str, str]:
        """Resolve a job's refs; vault refs only from this job's own map."""
        # Read here rather than passed in, so no caller can hand the resolver a wider store.
        values = self._ephemeral_secrets.get(job.job_id, {})
        own_job_prefix = f"{_SANDBOX_JOB_PREFIX}{job.job_id.replace('-', '').upper()}_"
        resolved: dict[str, str] = {}
        others: dict[str, SecretRef] = {}
        for alias, reference in job.agent.secret_refs.items():
            if reference.manager != "platform-vault":
                others[alias] = reference
                continue
            # A vault ref never reads the process environment, which holds this server's own
            # credentials, and never another job's values.
            if reference.key.startswith(_SANDBOX_JOB_PREFIX):
                if not reference.key.startswith(own_job_prefix):
                    raise SecretResolutionError(
                        f"sandbox_vault_reference_unknown: {alias}"
                    )
            elif not reference.key.startswith(_SANDBOX_FILE_PREFIX):
                raise SecretResolutionError(f"sandbox_vault_reference_unknown: {alias}")
            value = values.get(reference.key)
            # Empty counts as missing, as it does for the other managers.
            if not value:
                raise SecretResolutionError(f"secret_reference_unavailable: {alias}")
            resolved[str(alias)] = value
        if others:
            resolved.update(_resolve_local_references(others, values))
        return resolved

    async def _execute(self, job: HarnessJob, source: Path | None) -> None:
        directory = self.jobs_root / job.job_id
        state_path = directory / "state.json"
        output = self.artifacts_root / job.run_id
        async with self._semaphore:
            state = _read_json(state_path)
            if state.get("stage") == HarnessStage.CANCELED.value:
                return
            state.update(
                stage=HarnessStage.ACQUIRING_SOURCE.value,
                detail="acquiring source inside the ALK runner",
                updated_at=_now(),
            )
            _write_json(state_path, state)
            log_handle = (directory / "worker.log").open("ab")
            process: subprocess.Popen | None = None
            try:
                if source is None:
                    workspace = directory / "workspace"
                    for attempt in range(1, job.retry.max_infrastructure_attempts + 1):
                        state.update(
                            attempt=attempt,
                            detail=f"cloning public GitHub source (attempt {attempt})",
                            updated_at=_now(),
                        )
                        _write_json(state_path, state)
                        try:
                            source = await GitHubSourceAcquirer(
                                _github_installation_token
                            ).acquire(job, workspace)
                            break
                        except SourceAcquisitionError:
                            checkout = workspace / "repository"
                            if checkout.exists():
                                shutil.rmtree(checkout)
                            if attempt >= job.retry.max_infrastructure_attempts:
                                raise
                            delay = min(
                                job.retry.max_backoff_seconds,
                                job.retry.initial_backoff_seconds
                                * (2 ** (attempt - 1)),
                            )
                            await asyncio.sleep(delay)
                    if source is None:
                        raise SourceAcquisitionError("github_checkout_missing")
                agent_folder(source, job.source.subfolder)
                packaging_manifest = inspect_packaging(
                    source,
                    external_environment=bool(
                        job.metadata.get("environment_value_names", [])
                    ),
                )
                # The import walk reads the agent's files at bundling's limits, seconds on a
                # crafted repository; off the loop, the server keeps answering meanwhile.
                credential_manifest = await asyncio.to_thread(
                    discover_credentials,
                    source,
                    secret_refs=job.agent.secret_refs,
                    provided_environment=job.agent.config,
                    agent_subfolder=job.source.subfolder,
                    template_secrets_required=(
                        job.metadata.get("generic_harness_v1") is not True
                    ),
                )
                _write_json(
                    directory / "packaging.json",
                    packaging_manifest.model_dump(mode="json"),
                )
                _write_json(
                    directory / "credentials.json",
                    credential_manifest.model_dump(mode="json"),
                )
                from .credentials import assess_configuration

                admission = assess_configuration()
                _write_json(
                    directory / "configuration-admission.json",
                    admission.model_dump(mode="json"),
                )
                resolved_secrets = self._resolve_job_secrets(job)
                submitted_source_digest = source_fingerprint(source)
                result: dict[str, Any] = {}
                return_code = 1
                for worker_attempt in range(
                    1, job.retry.max_infrastructure_attempts + 1
                ):
                    state.update(
                        attempt=worker_attempt,
                        detail=f"running isolated harness worker (attempt {worker_attempt})",
                        updated_at=_now(),
                    )
                    _write_json(state_path, state)
                    if worker_attempt > 1 and output.exists():
                        archived = directory / f"failed-attempt-{worker_attempt - 1}"
                        if archived.exists():
                            shutil.rmtree(archived)
                        output.replace(archived)
                    target_aliases = _job_target_aliases(job)
                    runtime_names = {
                        str(name)
                        for name in job.metadata.get("environment_value_names", [])
                    } | {
                        # The customer agent's own credentials: the agent's, never the controller's.
                        str(alias)
                        for alias, reference in job.agent.secret_refs.items()
                        if _target_alias(reference)
                    }
                    config_controller, config_runtime = _configuration_environment(
                        job.agent.config
                    )
                    child_environment = _worker_child_environment(
                        job=job,
                        output=output,
                        resolved_secrets=resolved_secrets,
                        runtime_names=runtime_names,
                        target_aliases=target_aliases,
                        config_controller=config_controller,
                        config_runtime=config_runtime,
                    )
                    child_environment["ALK_RUNTIME_SECRET_FILE_NAMES"] = ",".join(
                        sorted(self._ephemeral_secret_file_names.get(job.job_id, set()))
                    )
                    child_environment["ALK_HOSTED_EXECUTION"] = (
                        "1" if job.execution is ExecutionMode.HOSTED else "0"
                    )
                    child_environment["ALK_HARNESS_JOB_ID"] = job.job_id
                    process = _start_worker(
                        [
                            sys.executable,
                            "-m",
                            "fi.alk.harness.sandbox_worker",
                            str(directory / "job.json"),
                            "--source",
                            str(source),
                            "--output",
                            str(output),
                            "--status",
                            str(directory / "result.json"),
                            "--adjustments",
                            str(directory / "adjustments.jsonl"),
                        ],
                        log_handle=log_handle,
                        env=child_environment,
                    )
                    return_code = await _worker_exit(process)
                    result = _read_json(directory / "result.json")
                    if source_fingerprint(source) != submitted_source_digest:
                        return_code = 1
                        result = {
                            "stage": HarnessStage.FAILED.value,
                            "detail": "submitted source changed during isolated execution",
                            "failure": {
                                "domain": "infrastructure",
                                "stage": HarnessStage.CLEANING_UP.value,
                                "code": "source_mutation_detected",
                                "message": (
                                    "The runner detected writes to the read-only source tree"
                                ),
                                "retryable": False,
                            },
                        }
                    failure = result.get("failure") or {}
                    retryable = _worker_failure_retryable(
                        return_code,
                        failure,
                        job.retry.retryable_domains,
                    )
                    if (
                        not retryable
                        or worker_attempt >= job.retry.max_infrastructure_attempts
                    ):
                        break
                    delay = min(
                        job.retry.max_backoff_seconds,
                        job.retry.initial_backoff_seconds * (2 ** (worker_attempt - 1)),
                    )
                    state.update(
                        detail=(
                            f"retrying {failure.get('domain', 'infrastructure')} "
                            f"failure in {delay:g}s"
                        ),
                        updated_at=_now(),
                    )
                    _write_json(state_path, state)
                    await asyncio.sleep(delay)
                state = _read_json(state_path)
                if state.get("stage") != HarnessStage.CANCELED.value:
                    state.update(
                        stage=result.get(
                            "stage",
                            HarnessStage.COMPLETED.value
                            if return_code == 0
                            else HarnessStage.FAILED.value,
                        ),
                        detail=result.get("detail")
                        or (
                            None if return_code == 0 else f"worker exited {return_code}"
                        ),
                        completed_scenarios=result.get("completed_scenarios", 0),
                        failure=result.get("failure"),
                        attempt=state.get("attempt", 1),
                        updated_at=_now(),
                    )
                    _write_json(state_path, state)
            except asyncio.CancelledError:
                # One owner: the job's own task stops its worker and its environment, whoever
                # cancelled it, and no further cancel can cut that short.
                await _finish(
                    asyncio.create_task(
                        self._cleanup_cancelled(job, process, output, state_path)
                    )
                )
                raise
            except SubfolderNotFound as exc:
                state = _read_json(state_path)
                if state.get("stage") != HarnessStage.CANCELED.value:
                    failure = subfolder_not_found(exc.subfolder)
                    state.update(
                        stage=HarnessStage.FAILED.value,
                        detail=failure.message,
                        failure=failure.model_dump(mode="json"),
                        updated_at=_now(),
                    )
                    _write_json(state_path, state)
            except Exception as exc:
                state = _read_json(state_path)
                domain = (
                    "connectivity"
                    if isinstance(exc, SourceAcquisitionError)
                    else "infrastructure"
                )
                state.update(
                    stage=HarnessStage.FAILED.value,
                    detail=f"{type(exc).__name__}: {exc}",
                    failure={
                        "domain": domain,
                        "stage": HarnessStage.ACQUIRING_SOURCE.value,
                        "code": type(exc).__name__,
                        "message": str(exc),
                        "retryable": isinstance(exc, SourceAcquisitionError),
                    },
                    updated_at=_now(),
                )
                _write_json(state_path, state)
            finally:
                log_handle.close()
                self._release_job(job.job_id)

    def get(self, job_id: str) -> SandboxJobResponse:
        directory = self.jobs_root / job_id
        if not directory.is_dir():
            raise KeyError(job_id)
        job = HarnessJob.model_validate(_read_json(directory / "job.json"))
        raw_state = _read_json(directory / "state.json")
        events = _events(self.artifacts_root / job.run_id / "harness-events.jsonl")
        event_stage = _stage_from_events(events)
        if (
            raw_state.get("operation") == "rerun"
            and raw_state.get("stage") not in _TERMINAL_STAGES
        ):
            # Historic event streams end in ``completed``. During a rerun the current state is
            # authoritative until the new invocation emits/commits its terminal result.
            event_stage = None
        stage = event_stage or raw_state.get("stage", "queued")
        updated_at = raw_state.get("updated_at", _now())
        detail = raw_state.get("detail")
        if event_stage and events:
            # While the worker is alive, state.json is intentionally written only
            # at process boundaries.  The canonical event stream is the live
            # source of truth, so expose its timestamp and stage instead of making
            # a healthy long-running job look stale in the platform UI.
            updated_at = events[-1].get("wall_time") or updated_at
            detail = {
                HarnessStage.UNDERSTANDING_AGENT.value: "understanding agent source",
                HarnessStage.GENERATING_ENVIRONMENT.value: "provisioning and validating environment",
                HarnessStage.GENERATING_SCENARIOS.value: "generating and validating scenarios",
                HarnessStage.RUNNING.value: "running scenarios",
            }.get(event_stage, detail)
        if raw_state.get("stage") in _TERMINAL_STAGES:
            stage = raw_state["stage"]
            updated_at = raw_state.get("updated_at", updated_at)
            detail = raw_state.get("detail")
        scenario_index = _json_artifact(
            self.artifacts_root / job.run_id / "scenarios.json"
        )
        discovered_scenarios = (
            len(scenario_index) if isinstance(scenario_index, list) else 0
        )
        completed_scenarios = int(raw_state.get("completed_scenarios", 0) or 0)
        if stage == HarnessStage.RUNNING.value:
            # The worker writes state.json only at process boundaries, while each scenario result
            # is committed as soon as that scenario finishes. Derive live progress from the newest
            # campaign directory so a multi-call run does not remain at 0/N until finalization.
            # Only immediate scenario result files count; nested SDK/debug artifacts are ignored.
            runs_root = self.artifacts_root / job.run_id / "runs"
            campaigns = [path for path in runs_root.glob("run-*") if path.is_dir()]
            operation_started_at = str(
                raw_state.get("operation_started_at") or ""
            ).strip()
            if raw_state.get("operation") == "rerun" and operation_started_at:
                try:
                    started_ns = int(
                        datetime.fromisoformat(operation_started_at).timestamp()
                        * 1_000_000_000
                    )
                    campaigns = [
                        path
                        for path in campaigns
                        if path.stat().st_mtime_ns >= started_ns
                    ]
                except ValueError:
                    campaigns = []
            if campaigns:
                latest = max(campaigns, key=lambda path: path.stat().st_mtime_ns)
                committed = sum(
                    1
                    for scenario in latest.iterdir()
                    if scenario.is_dir() and (scenario / "result.json").is_file()
                )
                completed_scenarios = min(
                    raw_state.get("total_scenarios", job.scenario_count),
                    max(completed_scenarios, committed),
                )
        failure = raw_state.get("failure")
        if isinstance(failure, dict):
            legacy_stage = str(failure.get("stage") or "")
            normalized_stage = {
                "environment_up": HarnessStage.BUILDING_ENVIRONMENT.value,
                "environment_down": HarnessStage.CLEANING_UP.value,
                "simulation": HarnessStage.RUNNING.value,
            }.get(legacy_stage)
            if normalized_stage:
                failure = {**failure, "stage": normalized_stage}
        status_value = HarnessJobStatus(
            job_id=job.job_id,
            run_id=job.run_id,
            stage=stage,
            updated_at=updated_at,
            detail=detail,
            failure=failure,
            completed_scenarios=completed_scenarios,
            total_scenarios=max(
                raw_state.get("total_scenarios", job.scenario_count),
                discovered_scenarios,
            ),
            attempt=raw_state.get("attempt", 1),
        )
        return SandboxJobResponse(
            job=job,
            status=status_value,
            events=events,
            stage_outputs=_stage_outputs(self.artifacts_root / job.run_id),
            artifact_path=str(self.artifacts_root / job.run_id),
            credentials=(
                CredentialManifest.model_validate(
                    _read_json(directory / "credentials.json")
                )
                if (directory / "credentials.json").is_file()
                else None
            ),
            adjustments=_adjustments(directory),
        )

    def list(self) -> list[SandboxJobResponse]:
        responses = []
        for directory in sorted(
            self.jobs_root.iterdir(),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        ):
            if directory.is_dir():
                responses.append(self.get(directory.name))
        return responses

    async def cancel(self, job_id: str) -> SandboxJobResponse:
        response = self.get(job_id)
        if response.status.stage.terminal:
            return response
        state_path = self.jobs_root / job_id / "state.json"
        state = _read_json(state_path)
        state.update(
            stage=HarnessStage.CANCELED.value,
            detail="canceled by user",
            updated_at=_now(),
        )
        _write_json(state_path, state)
        task = self._tasks.get(job_id)
        if task and not task.done():
            # The job's own task stops its worker and environment (_cleanup_cancelled).
            # asyncio.wait neither raises the task's cancel into this request nor re-cancels it.
            if sys.version_info >= (3, 11):
                task.cancel()
            elif task.cancel():
                # Without Task.cancelling(), shutdown needs a record of this request.
                self._cancel_requested.add(task)
            await asyncio.wait({task}, timeout=_CANCEL_RESPONSE_SECONDS)
            # The job's task clears its secrets as it ends (_release_job), while it still holds
            # the job; clearing them here could take a rerun's that has already started.
            if not task.done():
                # Answer now; the task carries on with its cleanup.
                answer = self.get(job_id)
                return answer.model_copy(
                    update={
                        "status": answer.status.model_copy(
                            update={
                                "detail": "canceled; environment cleanup still running"
                            }
                        )
                    }
                )
            # A task that ended inside the wait cleared its secrets itself, unless it was cancelled
            # before its own try (queued for a slot). Clear them only while it is still the job's
            # task: a rerun that took the job in between keeps its own.
            if self._tasks.get(job_id) in (None, task):
                self._forget_job_secrets(job_id)
        else:
            # Not started, or already ended: nothing else will bring its environment down.
            output = self.artifacts_root / response.job.run_id
            try:
                await asyncio.to_thread(stop, output)
            except ProvisionError as exc:
                state.update(
                    detail=f"canceled; isolated environment cleanup failed: {exc}",
                    updated_at=_now(),
                )
                _write_json(state_path, state)
            # No task of the job is running, so these secrets are its last.
            self._forget_job_secrets(job_id)
        return self.get(job_id)

    def _release_job(self, job_id: str) -> None:
        """A job's task, ending: its entry and secrets go, unless a new run of the job (a rerun
        after a cancel answered early) already holds them."""
        holder = self._tasks.get(job_id)
        if holder is not None and holder is not asyncio.current_task():
            return
        self._tasks.pop(job_id, None)
        self._forget_job_secrets(job_id)

    def _forget_job_secrets(self, job_id: str) -> None:
        self._ephemeral_secrets.pop(job_id, None)
        self._ephemeral_secret_file_names.pop(job_id, None)
        self._ephemeral_target_aliases.pop(job_id, None)
        self._delete_job_secret_files(job_id)

    def adjust(
        self, job_id: str, request: SandboxAdjustmentRequest
    ) -> SandboxJobResponse:
        response = self.get(job_id)
        if response.status.stage.terminal:
            raise HTTPException(
                status_code=409, detail="a completed run cannot be adjusted"
            )
        if response.status.stage in {
            HarnessStage.CLEANING_UP,
            HarnessStage.UPLOADING_ARTIFACTS,
        }:
            raise HTTPException(
                status_code=409,
                detail="the run is already finalizing; start a follow-up run to change it",
            )
        instruction = request.instruction.strip()
        record = {
            "adjustment_id": str(uuid.uuid4()),
            "client_request_id": request.client_request_id,
            "instruction": instruction,
            "target_stage": request.target_stage
            or _adjustment_stage(response.status.stage.value),
            "scenario_delta": request.scenario_delta,
            "status": "pending",
            "created_at": _now(),
        }
        path = self.jobs_root / job_id / "adjustments.jsonl"
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, separators=(",", ":")) + "\n")
            stream.flush()
        return self.get(job_id)


def _configuration_environment(
    config: dict[str, Any],
) -> tuple[dict[str, str], dict[str, str]]:
    """Split explicit, non-secret connector configuration into (controller, runtime) values.

    Only the originators' connection names become controller variables. Every other upper-case
    key is the submitted agent's own configuration and travels in the runtime namespace.
    """
    controller: dict[str, str] = {}
    runtime: dict[str, str] = {}
    for name, value in config.items():
        if not re.fullmatch(r"[A-Z][A-Z0-9_]{2,}", str(name)):
            continue
        if isinstance(value, bool):
            text = "true" if value else "false"
        elif isinstance(value, (str, int, float)):
            text = str(value)
        else:
            continue
        target = controller if str(name) in CONTROLLER_CONNECTION_NAMES else runtime
        target[str(name)] = text
    return controller, runtime


_ENVIRONMENT_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _validate_secret_alias_shapes(references: dict[str, SecretRef]) -> None:
    for alias in references:
        if not _ENVIRONMENT_NAME.fullmatch(str(alias)):
            raise ValueError(f"secret_reference_name_invalid: {alias}")


def _runner_owned(name: str) -> bool:
    """A name the runner owns, in any case: its reserved environment and the ALK_ prefix."""
    return runner_name_reserved(name)


_RESERVED_HINT = (
    " (the name steers a process the runner starts, or is the runner's own; send the value "
    "under another name and read that name in the agent)"
)


def _validate_controller_names(
    config: dict[str, Any], references: dict[str, SecretRef]
) -> None:
    """Refuse the names of a job that would reach the controller's own environment."""
    for name in config:
        if _runner_owned(str(name)) or agent_value_name_reserved(str(name)):
            raise ValueError(f"connector_config_name_reserved: {name}{_RESERVED_HINT}")
    _validate_secret_alias_shapes(references)
    for alias, reference in references.items():
        # An upload alias becomes a runtime value, never a controller variable, but its name
        # reaches Compose with a path to the customer's bytes, so a client name is refused.
        if reference.manager == "mounted" and reference.key.startswith(
            _SANDBOX_FILE_PREFIX
        ):
            if _runner_owned(alias) or client_name_reserved(alias):
                raise ValueError(f"secret_alias_reserved: {alias}")
            continue
        if _target_alias(reference):
            # The customer agent's own credential (ANTHROPIC_API_KEY, GOOGLE_API_KEY): it reaches
            # only the agent's runtime namespace, so it takes the rule environment values take.
            # A client-steering name is refused here, but not a customer's credential under a
            # tool's prefix (GIT_TOKEN), which the value channels and the env file also take.
            if _runner_owned(alias) or (
                client_name_reserved(alias) and not tool_credential_name(alias)
            ):
                raise ValueError(f"secret_alias_reserved: {alias}{_RESERVED_HINT}")
            continue
        # A job-set base URL in the controller would steer the simulator's OpenAI client. Refused
        # here, for controller aliases only: controller_name_reserved also guards key reads.
        if (
            controller_name_reserved(alias)
            or str(alias).strip().upper() == "OPENAI_BASE_URL"
        ):
            raise ValueError(f"secret_alias_reserved: {alias}")


def _job_target_aliases(job: HarnessJob) -> frozenset[str]:
    """A submitted job's caller-sent target aliases, from its saved refs and value names."""
    return _caller_target_aliases(
        job.agent.secret_refs,
        {str(name) for name in job.metadata.get("environment_value_names", [])},
    )


def _caller_target_aliases(
    references: dict[str, SecretRef], environment_value_names: set[str]
) -> frozenset[str]:
    """The aliases the caller sent as target_provider refs.

    The server mints every environment value (and upload) as a target_provider ref too, so the
    caller's own refs are told apart by name: an alias in ``environment_value_names`` is an
    environment value, never one of these.
    """
    return frozenset(
        str(alias)
        for alias, reference in references.items()
        if _target_alias(reference) and str(alias) not in environment_value_names
    )


def _target_alias(reference: SecretRef) -> bool:
    """A ref the platform sends for the customer's agent, never for the controller."""
    return reference.purpose == "target_provider"


def _validate_environment_values(
    values: dict[str, SecretStr], references: dict[str, SecretRef]
) -> None:
    if len(values) > 256:
        raise ValueError("environment_values_limit_exceeded")
    if set(values) & set(references):
        raise ValueError("environment_value_conflicts_with_secret_reference")
    total = 0
    for name, secret in values.items():
        if not _ENVIRONMENT_NAME.fullmatch(name):
            raise ValueError(f"environment_name_invalid: {name}")
        if _runner_owned(name) or agent_value_name_reserved(name):
            raise ValueError(f"environment_name_reserved: {name}{_RESERVED_HINT}")
        value = secret.get_secret_value()
        if "\x00" in value:
            raise ValueError(f"environment_value_contains_nul: {name}")
        total += len(name.encode()) + len(value.encode())
    if total > 262_144:
        raise ValueError("environment_values_size_exceeded")


def _worker_failure_retryable(
    return_code: int, failure: dict[str, Any], retryable_domains: list[str]
) -> bool:
    """Retry infrastructure transport, never agent behavior or grading outcomes."""
    return (
        return_code != 0
        and failure.get("retryable") is True
        and failure.get("domain") in retryable_domains
    )


def _allowed_source(raw: str) -> Path:
    source_text = raw
    if "\x00" in source_text:
        raise HTTPException(
            status_code=400, detail="source_path contains invalid NUL byte"
        )
    for mapping in os.getenv("ALK_SANDBOX_PATH_MAP", "").split(os.pathsep):
        if "=" not in mapping:
            continue
        external, internal = mapping.split("=", 1)
        if source_text == external or source_text.startswith(
            external.rstrip("/") + "/"
        ):
            source_text = (
                internal.rstrip("/") + source_text[len(external.rstrip("/")) :]
            )
            break
    configured = os.getenv("ALK_SANDBOX_SOURCE_ROOTS")
    raw_roots = [
        item
        for item in (
            configured.split(os.pathsep) if configured else [str(Path.cwd().parent)]
        )
        if item
    ]
    resolved_roots = [Path(item).expanduser().resolve() for item in raw_roots]
    candidate = os.path.normpath(os.path.abspath(os.path.expanduser(source_text)))
    source: Path | None = None
    for item, resolved_root in zip(raw_roots, resolved_roots):
        norm_root = os.path.normpath(os.path.abspath(os.path.expanduser(item)))
        for root_str in dict.fromkeys((norm_root, str(resolved_root))):
            prefix = root_str if root_str.endswith(os.sep) else root_str + os.sep
            if candidate == root_str:
                source = resolved_root
                break
            if candidate.startswith(prefix):
                source = Path(candidate).resolve()
                break
        if source is not None:
            break
    if source is None or not any(source.is_relative_to(root) for root in resolved_roots):
        raise HTTPException(
            status_code=403, detail="source_path is outside allowed roots"
        )
    if not source.is_dir():
        raise HTTPException(
            status_code=400, detail="source_path must be an existing directory"
        )
    return source


def _safe_uploaded_path(raw: str) -> PurePosixPath:
    normalized = str(raw).replace("\\", "/").strip("/")
    relative = PurePosixPath(normalized)
    if (
        not normalized
        or len(normalized) > 1024
        or relative.is_absolute()
        or any(part in {"", ".", ".."} for part in relative.parts)
        or len(relative.parts) > 64
    ):
        raise HTTPException(status_code=400, detail=f"unsafe source path: {raw[:200]}")
    leaf = relative.name.lower()
    safe_environment_templates = {".env.example", ".env.sample", ".env.template"}
    if (
        leaf == ".env" or leaf.startswith(".env.")
    ) and leaf not in safe_environment_templates:
        raise HTTPException(
            status_code=400,
            detail=f"{relative.as_posix()} may contain secrets; upload it through the .env control",
        )
    return relative


def _uploaded_source_name(source: Path) -> str:
    manifest = _read_json(source.parent / f"{source.name}.json")
    return str(manifest.get("name") or "uploaded-agent")


def _github_location(raw: str):
    try:
        return parse_github_location(raw)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _github_installation_token(installation_id: str) -> str:
    """Local broker adapter; production exchanges the installation via its vault."""
    safe_id = re.sub(r"[^A-Za-z0-9_]", "_", installation_id)
    token = os.getenv(f"GITHUB_INSTALLATION_{safe_id}_TOKEN")
    if not token:
        raise SourceAcquisitionError(
            "github_installation_token_unavailable; authorize the GitHub App installation"
        )
    return token


def _events(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    result = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            result.append(json.loads(line))
        except ValueError:
            continue
    return result


def _json_artifact(path: Path, *, max_bytes: int = 1_000_000) -> Any | None:
    """Read a bounded, generated JSON artifact for control-plane presentation."""
    try:
        if not path.is_file() or path.stat().st_size > max_bytes:
            return None
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _presentation_value(value: Any, key: str = "") -> Any:
    lowered = key.lower()
    if any(marker in lowered for marker in ("password", "secret", "token", "api_key")):
        return "[redacted]"
    if isinstance(value, dict):
        return {
            str(item_key): _presentation_value(item, str(item_key))
            for item_key, item in value.items()
        }
    if isinstance(value, list):
        return [_presentation_value(item, key) for item in value]
    if isinstance(value, str) and "://" in value and "@" in value:
        scheme, remainder = value.split("://", 1)
        # Prose can contain an email before a later URL. Only redact when the URI
        # remainder itself contains userinfo.
        if "@" in remainder:
            return f"{scheme}://[redacted]@{remainder.split('@', 1)[1]}"
    return value


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            records.append(value)
    return records


def _adjustments(directory: Path) -> list[dict[str, Any]]:
    requested = _read_jsonl(directory / "adjustments.jsonl")
    acknowledgements = {
        item.get("adjustment_id"): item
        for item in _read_jsonl(directory / "adjustment-status.jsonl")
    }
    return [
        {**item, **acknowledgements.get(item.get("adjustment_id"), {})}
        for item in requested
    ]


def _adjustment_stage(current_stage: str) -> str:
    """The stage running now, for a change that does not name the stage it belongs to."""
    return {
        HarnessStage.UNDERSTANDING_AGENT.value: "understand",
        HarnessStage.GENERATING_ENVIRONMENT.value: "environment",
        HarnessStage.BUILDING_ENVIRONMENT.value: "environment",
        HarnessStage.VALIDATING_ENVIRONMENT.value: "environment",
        HarnessStage.GENERATING_SCENARIOS.value: "scenarios",
        HarnessStage.VALIDATING_SCENARIOS.value: "scenarios",
    }.get(current_stage, "scenarios")


def _stage_from_events(events: list[dict[str, Any]]) -> str | None:
    for event in reversed(events):
        stage = event.get("payload", {}).get("stage")
        if stage:
            aliases = {
                "understand": HarnessStage.UNDERSTANDING_AGENT.value,
                "environment": HarnessStage.GENERATING_ENVIRONMENT.value,
                "scenarios": HarnessStage.GENERATING_SCENARIOS.value,
                "run": HarnessStage.RUNNING.value,
                "calls": HarnessStage.RUNNING.value,
            }
            return aliases.get(
                stage, stage if stage in HarnessStage._value2member_map_ else None
            )
    return None


def _process_identity(pid: int) -> str:
    """Return a PID-reuse-safe Linux process identity for orphan ownership."""
    try:
        # Field 22 is process start time in clock ticks since boot. ``comm`` may contain spaces,
        # so split only after the final closing parenthesis instead of indexing the whole line.
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        fields = stat.rsplit(")", 1)[1].strip().split()
        start_ticks = fields[19]
        boot_id = (
            Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
        )
        return f"{boot_id}:{pid}:{start_ticks}"
    except (OSError, IndexError, ValueError):
        return ""


def _read_json(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _read_json_value(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _stage_outputs(run_root: Path) -> list[dict[str, Any]]:
    """Return bounded, secret-safe snapshots for the platform's live run UI."""
    outputs: list[dict[str, Any]] = []
    contract = _read_json_value(run_root / "contract.json")
    if isinstance(contract, dict):
        tools = [
            {"name": str(tool.get("name") or "")}
            for tool in contract.get("tools", [])
            if isinstance(tool, dict) and tool.get("name")
        ]
        # One call: a contract written before write_contract cleaned its prose is cleaned here.
        one_liner, *rules = _redact(
            [
                str(contract.get("one_liner") or ""),
                *(str(item) for item in contract.get("hard_constraints", [])),
            ]
        )
        data = {
            "one_liner": one_liner,
            "modality": str(contract.get("modality") or "unknown"),
            "runtime": _redact(contract.get("runtime") or {}, key="runtime"),
            "tools": tools,
            "hard_constraints": rules,
        }
        outputs.append(
            {
                "id": "contract",
                "kind": "contract",
                "title": "Agent contract",
                "summary": f"{len(tools)} tools · {data['modality']} modality",
                "data": data,
            }
        )

    environment = _read_json_value(run_root / "environment.json")
    if isinstance(environment, dict):
        services = [str(item) for item in environment.get("services", [])]
        # Endpoint values are useful operational feedback, but a credential under its name
        # or inside a URI must never reach the platform response.
        overrides = {
            str(name): _redact(str(value), key=str(name))
            for name, value in dict(environment.get("overrides") or {}).items()
        }
        # Names only: the job's settings the kit skipped because Compose
        # also reads them, so the owner can see their agent ran without them.
        skipped = sorted(
            str(name)
            for name in environment.get("skipped_setting_names") or []
            if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", str(name))
        )
        untestable = load_untestable_rules(run_root) or load_untestable_rules(
            run_root / "environment-bundle"
        )
        env_data: dict[str, Any] = {
            "services": services,
            "project": str(environment.get("project") or ""),
            "managed": bool(environment.get("managed")),
            "overrides": overrides,
            "skipped_settings": skipped,
        }
        if untestable:
            env_data["untestable_rules"] = _presentation_value(untestable)
        outputs.append(
            {
                "id": "environment",
                "kind": "environment",
                "title": "Execution environment",
                "summary": f"{len(services)} services ready"
                + (
                    f"; settings not passed to the agent: {', '.join(skipped)}"
                    if skipped
                    else ""
                )
                + (f"; {len(untestable)} untestable rule(s)" if untestable else ""),
                "data": env_data,
            }
        )

    scenarios = _read_json_value(run_root / "scenarios.json")
    if isinstance(scenarios, list):
        data = [
            {
                "name": str(item.get("name") or "scenario"),
                "instruction": str(item.get("instruction") or ""),
                "use_case": str(item.get("use_case") or ""),
            }
            for item in scenarios
            if isinstance(item, dict)
        ]
        outputs.append(
            {
                "id": "scenarios",
                "kind": "scenarios",
                "title": "Generated scenarios",
                "summary": f"{len(data)} grounded scenarios",
                "data": data,
            }
        )

    platform = _read_json_value(run_root / "platform.json")
    if isinstance(platform, dict):
        run_test_id = str(platform.get("run_test_id") or "").strip()
        execution_id = str(platform.get("test_execution_id") or "").strip()
        if run_test_id:
            # platform.json is not trusted: only a UUID-shaped agent id becomes part of a link,
            # and its stored "url" is never echoed.
            agent_link = agent_overview_path(
                str(platform.get("agent_definition_id") or "")
            )
            url = agent_link or legacy_run_path(run_test_id, execution_id)
            outputs.append(
                {
                    "id": "simulation",
                    "kind": "simulation",
                    "title": "Simulation results",
                    "summary": (
                        "Open the connected agent on the platform"
                        if agent_link
                        else "Open this run in the simulation view"
                    ),
                    "data": {
                        "url": url,
                        "run_test_id": run_test_id,
                        "test_execution_id": execution_id,
                    },
                }
            )
    return outputs


def _write_json(path: Path, value: dict[str, Any]) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(value, indent=2, default=str) + "\n", encoding="utf-8"
    )
    temporary.replace(path)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


_TERMINAL_STAGES = {
    HarnessStage.COMPLETED.value,
    HarnessStage.FAILED.value,
    HarnessStage.CANCELED.value,
}


logger = logging.getLogger(__name__)

_TOKEN_ENV = "ALK_SANDBOX_TOKEN"
_ALLOW_ENV = "ALK_SANDBOX_ALLOW_UNAUTHENTICATED"


def _sandbox_token() -> str | None:
    # Returned unstripped so the server compares exactly the bytes the platform sends.
    token = os.getenv(_TOKEN_ENV)
    if not token or not token.strip():
        return None
    try:
        # A value that isn't valid UTF-8 can never match a header; treating it as unset
        # keeps every request a clean refusal instead of a 500.
        token.encode()
    except UnicodeEncodeError:
        return None
    return token


def _unauthenticated_allowed() -> bool:
    # Only an exact "1": "0", "false" or an empty value must never open the server.
    return os.getenv(_ALLOW_ENV) == "1"


def _is_loopback(host: str) -> bool:
    # A name such as "localhost" can resolve anywhere, so only an IP literal counts.
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _dev_mode() -> bool:
    """True only on a developer's own laptop: no token, the flag, and a loopback address."""
    return (
        _sandbox_token() is None
        and _unauthenticated_allowed()
        and _is_loopback(os.getenv("ALK_SANDBOX_HOST", "127.0.0.1"))
    )


def _worker_child_environment(
    *,
    job: Any,
    output: Path,
    resolved_secrets: dict[str, str],
    runtime_names: set[str],
    target_aliases: set[str],
    config_controller: dict[str, str],
    config_runtime: dict[str, str],
    host_environment: dict[str, str] | None = None,
) -> dict[str, str]:
    """Compose the sandbox worker environment, isolating non-secret build inputs to runtime config.

    Non-secret build inputs are read directly from ``job.metadata["build_inputs"]`` (plus any
    pre-existing ``output/authoring/.futureagi/build-inputs.json``) and routed ONLY into
    ``runtime_configuration`` — never into ``controller_configuration`` or ``resolved_secrets``.
    """
    from .input_requests import load_build_input_env, non_secret_build_input_env

    build_input_runtime = {
        **non_secret_build_input_env(job),
        **load_build_input_env(output / "authoring"),
    }
    # The job's own values win over its connector configuration and build inputs.
    runtime_configuration = {
        **config_runtime,
        **build_input_runtime,
        **{
            name: value
            for name, value in resolved_secrets.items()
            if name in runtime_names
        },
    }
    metadata = getattr(job, "metadata", None) or {}
    file_names = {str(name) for name in metadata.get("secret_file_names", [])}
    controller_configuration = {
        **config_controller,
        # The job's own values for connection names are the controller's too.
        **{
            name: value
            for name, value in resolved_secrets.items()
            if name in runtime_names
            and name in CONTROLLER_CONNECTION_NAMES
            and name not in file_names
            and name not in target_aliases
        },
        **{
            name: value
            for name, value in resolved_secrets.items()
            if name not in runtime_names
        },
    }
    child_environment = worker_environment(
        controller_configuration,
        runtime_configuration=runtime_configuration,
        host_environment=host_environment,
    )
    # The provisioner must explicitly pass customer-provided values into
    # Dockerfile/generated runtime containers.  Persist names only; values stay
    # in this child process environment and never enter the job or bundle.
    child_environment[RUNTIME_CONFIGURATION_NAMES_ENV] = ",".join(
        sorted(runtime_configuration)
    )
    child_environment[TARGET_PROVIDER_ALIASES_ENV] = ",".join(sorted(target_aliases))
    return child_environment


def _resolve_local_references(
    references: dict[str, SecretRef], own_values: dict[str, str]
) -> dict[str, str]:
    """Resolve environment, mounted and futureagi refs.

    A key that is one of this job's own values (or a claimed upload) resolves from those values
    only. Any other key would read the server's own environment, which holds the runner's
    credentials, so that is allowed only in local development mode and never for a name the
    controller reserves.
    """
    resolved: dict[str, str] = {}
    own: dict[str, SecretRef] = {}
    for alias, reference in references.items():
        if reference.key in own_values:
            own[alias] = reference
            continue
        if reference.manager in {"environment", "futureagi", "mounted"} and (
            not _dev_mode()
            or controller_name_reserved(reference.key)
            or reference.key.upper().startswith("GITHUB_INSTALLATION_")
        ):
            raise SecretResolutionError(f"secret_reference_reserved: {alias}")
        resolved.update(
            resolve_worker_secrets({alias: reference}, environment=os.environ)
        )
    resolved.update(resolve_worker_secrets(own, environment=own_values))
    return resolved


def _startup_refusal(host: str, token: str | None, allow: bool) -> str | None:
    # A padded token would never match what the platform sends, so refuse it loudly
    # rather than start a server that rejects every job. These messages end up in
    # container logs, so they name variables, never values.
    if token:
        try:
            token.encode()
        except UnicodeEncodeError:
            return f"{_TOKEN_ENV} is not valid UTF-8. Set it to a plain text value."
    if token and token != token.strip():
        return (
            f"{_TOKEN_ENV} is blank or has leading or trailing whitespace. Set it "
            "without any, and the same value as ALK_HARNESS_SANDBOX_TOKEN for the "
            "platform."
        )
    if token:
        return None
    if not allow:
        return (
            f"{_TOKEN_ENV} is not set. Set {_TOKEN_ENV} on the sandbox, and the "
            "same value as ALK_HARNESS_SANDBOX_TOKEN for the platform. For a "
            f"development server on your own laptop only, set {_ALLOW_ENV}=1 with "
            "a loopback ALK_SANDBOX_HOST."
        )
    if not _is_loopback(host):
        return (
            f"{_ALLOW_ENV}=1 works only on a loopback address, and ALK_SANDBOX_HOST "
            f"is {host!r}. Use 127.0.0.1 or ::1 (not localhost), or set {_TOKEN_ENV}."
        )
    return None


def _authorize(authorization: str | None = Header(default=None)) -> None:
    token = _sandbox_token()
    if token is not None:
        # Bytes, so a missing or non-ASCII header is a 401 rather than a TypeError.
        if not hmac.compare_digest(
            (authorization or "").encode(), f"Bearer {token}".encode()
        ):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid token"
            )
        return
    if _unauthenticated_allowed():
        return
    # The operator, not the caller, has to fix this, so it is not a 401.
    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="sandbox_token_not_configured",
    )


def create_app(
    root: Path | None = None,
    releases: Any | None = None,
    serve_rl: bool | None = None,
    media_uploader: Any | None = None,
) -> FastAPI:
    """The sandbox app. With ``releases``, it also serves the external-trainer protocol.

    ``releases`` is passed in rather than discovered because only the caller standing this
    sandbox up knows whether it is holding a release a trainer may drive. A sandbox running an
    ordinary simulation gets none, and exposes no trainer surface at all.

    ``serve_rl`` (default: ``ALK_SANDBOX_RL_SERVE``) starts a sandbox that will be *told* what
    to serve: it adds ``POST /rl/serve``, through which Platform loads one locked environment
    after staging it, and the trainer routes answer as if no environment exists until then.
    """
    if serve_rl is None:
        serve_rl = os.getenv("ALK_SANDBOX_RL_SERVE", "").lower() in ("1", "true", "yes")
    # No schema or docs pages: they skip the token check, and a closed server shows nothing to
    # a caller without one.
    sandbox = LocalSandbox(
        root or Path(os.getenv("ALK_SANDBOX_ROOT", "./artifacts/sandbox")),
        max_concurrency=int(os.getenv("ALK_SANDBOX_MAX_CONCURRENCY", "2")),
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        sessions = getattr(_app.state, "rl_sessions", None)
        sweeper = (
            asyncio.create_task(_sweep_idle_sessions(sessions))
            if sessions is not None
            else None
        )
        yield
        if sweeper is not None:
            sweeper.cancel()
        # uvicorn runs this before it re-raises SIGTERM, so every running job stops its worker
        # and its environment before the server exits.
        tasks = [task for task in sandbox._tasks.values() if not task.done()]
        for task in tasks:
            if sys.version_info >= (3, 11):
                if not task.cancelling():
                    task.cancel()
            elif task not in sandbox._cancel_requested and task.cancel():
                sandbox._cancel_requested.add(task)
        if tasks:
            await asyncio.wait(tasks, timeout=_CANCEL_WAIT_SECONDS)

    app = FastAPI(
        title="ALK local sandbox",
        version="1",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.sandbox = sandbox

    @app.exception_handler(JobRefused)
    async def job_refused(_request, exc: JobRefused):
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})

    @app.exception_handler(RequestValidationError)
    async def validation_error(_request, exc: RequestValidationError):
        # FastAPI's default 422 carries each error's input: a submitted value, maybe a secret.
        # The location and message say what to fix; the value stays out.
        return JSONResponse(
            status_code=422,
            content={
                "detail": [
                    {key: error[key] for key in ("type", "loc", "msg") if key in error}
                    for error in exc.errors()
                ]
            },
        )

    @app.middleware("http")
    async def _reject_when_isolation_unavailable(request: Request, call_next):
        if request.url.path != "/health" and isolation_state() == "unavailable":
            return JSONResponse(
                status_code=503,
                content={
                    "detail": {
                        "error": "isolation_unavailable",
                        "message": "this sandbox cannot isolate the agent",
                    }
                },
            )
        return await call_next(request)

    @app.middleware("http")
    async def _stamp_ors_server_header(request: Request, call_next):
        response = await call_next(request)
        response.headers["X-ORS-Server"] = "alk"
        return response

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {
            "status": "ok",
            "provider": "local-process",
            "isolation": isolation_state(),
        }

    @app.post(
        "/v1/environment-sources",
        dependencies=[Depends(_authorize)],
    )
    async def environment_sources(request: Request) -> JSONResponse:
        from fi.alk.studio.environment_sources import (
            MAX_REQUEST_BYTES,
            execute_request,
            request_too_large_response,
        )

        content_length = request.headers.get("content-length")
        if content_length and content_length.isdecimal():
            if int(content_length) > MAX_REQUEST_BYTES:
                return JSONResponse(request_too_large_response())
        payload = bytearray()
        async for chunk in request.stream():
            if len(payload) + len(chunk) > MAX_REQUEST_BYTES:
                return JSONResponse(request_too_large_response())
            payload.extend(chunk)
        result = await asyncio.to_thread(execute_request, bytes(payload))
        return JSONResponse(result)

    @app.post(
        "/v1/sources",
        response_model=UploadedSourceResponse,
        dependencies=[Depends(_authorize)],
        status_code=status.HTTP_201_CREATED,
    )
    async def upload_source(
        files: list[UploadFile] = File(...),  # noqa: B008
        paths: list[str] = Form(...),  # noqa: B008
        name: str = Form(default="uploaded-agent"),  # noqa: B008
    ) -> UploadedSourceResponse:
        return await sandbox.upload_source(files, paths, name)

    @app.post(
        "/v1/secret-files",
        response_model=UploadedSecretFileResponse,
        dependencies=[Depends(_authorize)],
        status_code=status.HTTP_201_CREATED,
    )
    async def upload_secret_file(
        file: UploadFile = File(...),  # noqa: B008
        environment_name: str = Form(...),  # noqa: B008
    ) -> UploadedSecretFileResponse:
        return await sandbox.upload_secret_file(file, environment_name)

    @app.post(
        "/v1/preflight",
        response_model=SandboxPreflightResponse,
        dependencies=[Depends(_authorize)],
    )
    async def preflight(
        request: SandboxPreflightRequest,
    ) -> SandboxPreflightResponse:
        return sandbox.preflight(request)

    @app.post(
        "/v1/jobs",
        response_model=SandboxJobResponse,
        dependencies=[Depends(_authorize)],
    )
    async def submit(request: LocalSandboxRequest) -> SandboxJobResponse:
        return sandbox.submit(request)

    @app.get(
        "/v1/jobs",
        response_model=list[SandboxJobResponse],
        dependencies=[Depends(_authorize)],
    )
    async def list_jobs() -> list[SandboxJobResponse]:
        return sandbox.list()

    @app.get(
        "/v1/jobs/{job_id}",
        response_model=SandboxJobResponse,
        dependencies=[Depends(_authorize)],
    )
    async def get_job(job_id: str) -> SandboxJobResponse:
        try:
            return sandbox.get(job_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="job not found") from exc

    @app.post(
        "/v1/jobs/{job_id}/rerun",
        response_model=SandboxJobResponse,
        dependencies=[Depends(_authorize)],
    )
    async def rerun_job(
        job_id: str, request: SandboxRerunRequest
    ) -> SandboxJobResponse:
        try:
            return sandbox.rerun(job_id, request)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="job not found") from exc

    @app.post(
        "/v1/jobs/{job_id}/cancel",
        response_model=SandboxJobResponse,
        dependencies=[Depends(_authorize)],
    )
    async def cancel_job(job_id: str) -> SandboxJobResponse:
        try:
            return await sandbox.cancel(job_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="job not found") from exc

    @app.post(
        "/v1/jobs/{job_id}/adjust",
        response_model=SandboxJobResponse,
        dependencies=[Depends(_authorize)],
    )
    async def adjust_job(
        job_id: str, request: SandboxAdjustmentRequest
    ) -> SandboxJobResponse:
        try:
            return sandbox.adjust(job_id, request)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="job not found") from exc

    # The external-trainer protocol (T28), mounted only when this sandbox is holding releases
    # a trainer may drive. Behind the same `_authorize` as every other route: a second app
    # would mean a second port to open and a second auth story. Absent otherwise, so a sandbox
    # running an ordinary simulation exposes no trainer surface at all.
    if releases is None and serve_rl:
        releases = _ServedReleases(media_uploader=media_uploader)

        @app.post("/rl/serve", dependencies=[Depends(_authorize)])
        def serve_rl_environment(request: ServeRequest) -> dict[str, Any]:
            # A plain def: loading copies the world and splits the suite, so it runs off the loop.
            return releases.serve(sandbox.root, request)

    if releases is not None:
        from .ors_adapter import SessionStore
        from .ors_routes import ors_router

        # Held here so the sweep (`lifespan`) can reach what trainers' sessions hold.
        app.state.rl_sessions = SessionStore()
        app.include_router(
            ors_router(
                releases, store=app.state.rl_sessions, authorize=Depends(_authorize)
            )
        )

    return app


async def _sweep_idle_sessions(sessions: Any) -> None:
    """Give back what abandoned trainer sessions hold, a few times within the idle limit, so a trainer that crashed
    never keeps a runtime lane another is waiting for (`SessionStore.reap`; each create also reaps)."""
    every = max(0.1, min(60.0, sessions.idle_seconds / 4))
    while True:
        await asyncio.sleep(every)
        try:
            await asyncio.to_thread(sessions.reap)
        except Exception:  # noqa: BLE001 - one failed sweep must not end the next
            logger.exception("sweeping idle RL sessions failed")


class ServeSecret(BaseModel):
    """One secret an agent's processes need: the purpose a bundle process claims it under, and its value."""

    model_config = ConfigDict(extra="forbid")

    purpose: SecretPurpose
    value: SecretStr = Field(min_length=1)


class CorpusGrant(BaseModel):
    """Per-session read access grant for lazy corpus releases (no cloud SDK or bucket keys inside sandbox)."""

    model_config = ConfigDict(extra="forbid")

    urls: dict[str, SecretStr] = Field(default_factory=dict)
    base_url: str | None = None
    headers: dict[str, SecretStr] = Field(default_factory=dict)


    @model_validator(mode="after")
    def _validate_base_url(self) -> CorpusGrant:
        if self.base_url is not None:
            parsed = urlsplit(self.base_url)
            if parsed.scheme != "https" or not parsed.netloc:
                raise ValueError("CorpusGrant.base_url must be a valid https:// URL")
        return self


class ServeRequest(BaseModel):
    """What Platform tells an RL sandbox to serve: one locked environment, staged on disk.

    ``bundle_root`` holds the sealed releases as ``environment/`` and ``suite/``, or a built
    environment: the authoring tree with the sealed bundle in ``environment-bundle/`` and the
    agent's source in ``source/``. ``roster`` is the lock's split, scenario key to split name,
    which is authoritative over any computed one. ``lanes`` is how many runtime lanes a built
    environment is started on, so how many episodes it plays at once; the sandbox starts as many
    as it has room for.
    """

    model_config = ConfigDict(extra="forbid")

    environment: str = Field(min_length=1)
    bundle_root: str = Field(min_length=1)
    roster: dict[str, str]
    lanes: int = Field(default=1, ge=1)
    # Built environments only, and optional: what the agent's processes need to start (a model gateway's key and URL),
    # alias -> {"purpose": "target_provider", "value": "..."}. An alias is the process's environment variable name, and
    # a process gets the aliases whose purpose it claims; as in a hosted run, `target_provider` is the one an agent claims.
    secrets: dict[
        Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")], ServeSecret
    ] = Field(default_factory=dict)
    # Optional Browser/Desktop CUA surface config for serving CUA RL lanes on /rl/serve.
    surface: Literal["chat", "browser", "desktop"] | None = None
    browser_sites: list[str] | None = None
    desktop_environment: dict[str, Any] | bool | None = None
    # Optional corpus read grant for lazy CorpusReleases (signed URLs or public HTTPS base_url).
    corpus: CorpusGrant | None = None


_CUA_ENVIRONMENT_NEEDS = frozenset({"browser", "desktop"})


def _is_cua_bundle(meta: Mapping[str, Any] | None) -> bool:
    """Return True when bundle metadata declares a CUA (browser/desktop) surface."""
    if not isinstance(meta, Mapping):
        return False
    needs = meta.get("environment_needs")
    if isinstance(needs, (str, bytes)) or not isinstance(needs, Iterable):
        return False
    return any(
        isinstance(item, str) and item.strip().lower() in _CUA_ENVIRONMENT_NEEDS
        for item in needs
    )


def _lock_owner_only(path: Path, *, skip_names: frozenset[str] = frozenset()) -> None:
    """Force a staged bundle tree to owner-only modes (0o700 dirs, 0o600 files) without following symlinks."""
    if path.is_symlink() or not path.exists():
        return
    if path.is_dir():
        path.chmod(0o700)
        for root_dir, dirs, files in os.walk(path, followlinks=False):
            if root_dir == str(path) and skip_names:
                dirs[:] = [name for name in dirs if name not in skip_names]
            root_path = Path(root_dir)
            for name in dirs:
                sub = root_path / name
                if not sub.is_symlink():
                    sub.chmod(0o700)
            for name in files:
                item = root_path / name
                if not item.is_symlink():
                    mode = item.stat(follow_symlinks=False).st_mode
                    item.chmod(0o700 if (mode & 0o100) else 0o600)
    else:
        mode = path.stat(follow_symlinks=False).st_mode
        path.chmod(0o700 if (mode & 0o100) else 0o600)


def _open_source_tree(path: Path) -> None:
    """Ensure bundle/source is readable and traversable (a+rx dirs, a+r files, never group/world-writable)."""
    if path.is_symlink() or not path.is_dir():
        return
    mode = stat.S_IMODE(path.stat(follow_symlinks=False).st_mode)
    path.chmod((mode & ~0o022) | 0o555)
    for root_dir, dirs, files in os.walk(path, followlinks=False):
        root_path = Path(root_dir)
        for name in dirs:
            sub = root_path / name
            if not sub.is_symlink():
                sub_mode = stat.S_IMODE(sub.stat(follow_symlinks=False).st_mode)
                sub.chmod((sub_mode & ~0o022) | 0o555)
        for name in files:
            item = root_path / name
            if not item.is_symlink():
                item_mode = stat.S_IMODE(item.stat(follow_symlinks=False).st_mode)
                item.chmod((item_mode & ~0o022) | 0o444)


_RL_REQUIRES_CUA_ATTESTATION: Mapping[str, bool] = {
    "cua": True,
    "bench": False,
    "corpus": False,
    "standard": False,
}


class _ServedReleases:
    """The trainer protocol over whatever `/rl/serve` loaded: nothing until then, one after.

    Until something is served every environment is unknown, so the routes answer 404 and
    `/list_environments` is empty: an unloaded RL sandbox offers a trainer nothing to drive.
    """

    def __init__(self, *, media_uploader: Any | None = None) -> None:
        self._loaded: Any | None = None
        self._request: ServeRequest | None = None
        self._media_uploader: Any | None = media_uploader
        self._lock = threading.Lock()

    def serve(self, root: Path, request: ServeRequest) -> dict[str, Any]:
        from .bench_releases import BENCH_ENV_ARCHIVE, is_bench_release_dir
        from .episode_customer import customer_timeout
        from .lane_releases import BUNDLE
        from .releases import ReleaseError

        base = os.path.normpath(os.path.realpath(str(root)))
        norm_bundle = os.path.normpath(os.path.realpath(request.bundle_root))
        # Platform names a path inside this sandbox; nothing outside the sandbox root is loadable.
        if norm_bundle == base:
            bundle = Path(base)
        elif norm_bundle.startswith(base + os.sep):
            bundle = Path(norm_bundle)
        else:
            raise HTTPException(
                status_code=400, detail="bundle_root is outside the sandbox root"
            )
        try:
            customer_timeout()  # a malformed limit fails here, not as a 400 on a trainer's first create
        except ValueError as exc:
            raise HTTPException(
                status_code=500, detail=f"sandbox misconfigured: {exc}"
            ) from exc
        built = (bundle / BUNDLE).is_dir()
        bench = not built and is_bench_release_dir(bundle)
        if not built and not bench and not (
            (bundle / "environment").is_dir() and (bundle / "suite").is_dir()
        ):
            raise HTTPException(
                status_code=400,
                detail=f"bundle_root needs environment/ and suite/, {BENCH_ENV_ARCHIVE}, or {BUNDLE}/",
            )
        if ineligible_reason := self._rl_ineligible_reason(
            bundle, surface=getattr(request, "surface", None)
        ):
            raise HTTPException(
                status_code=409,
                detail=f"environment_rl_ineligible: {ineligible_reason}",
            )
        with self._lock:
            # One locked environment per sandbox, fixed once served, so a session cannot be
            # repointed at another release halfway through.
            if self._loaded is not None:
                if request == self._request:
                    return self._summary(
                        request.environment
                    )  # a retry after a lost response
                raise HTTPException(
                    status_code=409, detail="this sandbox is already serving"
                )
            try:
                loaded = (
                    self._lane_releases(bundle, Path(base), request)
                    if built
                    else self._bench_releases(bundle, request)
                    if bench
                    else self._bundle_releases(
                        bundle, request, media_uploader=self._media_uploader
                    )
                )
            except ReleaseError as exc:
                raise HTTPException(
                    status_code=400, detail=f"{exc.code}: {exc.detail}"
                ) from exc
            if loaded.environments() != [request.environment]:
                raise HTTPException(
                    status_code=400,
                    detail=f"bundle holds {loaded.environments()}, not {request.environment!r}",
                )
            self._loaded, self._request = loaded, request
        return self._summary(request.environment)

    def _summary(self, environment: str) -> dict[str, Any]:
        tasks = sum(
            len(self._loaded.task_handles(environment, split.name))
            for split in self._loaded.splits(environment)
        )
        served: dict[str, Any] = {"environment": environment, "tasks": tasks}
        if hasattr(
            self._loaded, "lane_count"
        ):  # a built environment: its lanes and what they cannot serve
            served |= {
                "lanes": self._loaded.lane_count,
                "unserved": self._loaded.unserved(environment),
            }
        elif hasattr(self._loaded, "unserved"):
            raw_unserved = self._loaded.unserved
            served["unserved"] = dict(
                raw_unserved(environment) if callable(raw_unserved) else raw_unserved
            )
        return served

    @staticmethod
    def _classify_release_kind(bundle: Path) -> str:
        """Classify a staged RL release root for table-driven RL eligibility checks.

        Returns one of ``"bench"``, ``"corpus"``, or ``"standard"`` (CUA overrides via
        manifest metadata, ``environment/release.json``, or explicit request ``surface``).
        """
        from ..bench.tau_world_sealing import BENCHMARK_WORLD_RUNTIMES
        from .bench_releases import is_bench_release_dir

        if is_bench_release_dir(bundle):
            return "bench"

        for env_meta in (
            bundle / "environment" / "manifest.json",
            bundle / "environment" / "world_config.json",
            bundle / "environment" / "world" / "world_config.json",
            bundle / "world" / "world_config.json",
        ):
            if not env_meta.is_file():
                continue
            try:
                doc = json.loads(env_meta.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(doc, Mapping):
                runtime = doc.get("world_runtime")
                if isinstance(runtime, str) and runtime in BENCHMARK_WORLD_RUNTIMES:
                    return "bench"

        suite_json = bundle / "suite" / "suite.json"
        if suite_json.is_file():
            try:
                suite_doc = json.loads(suite_json.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                suite_doc = None
            if isinstance(suite_doc, Mapping):
                source = str(suite_doc.get("source") or "").strip().lower()
                if source == "corpus":
                    return "corpus"
                if source == "public_benchmark":
                    return "bench"
        return "standard"

    @classmethod
    def _rl_ineligible_reason(
        cls, bundle: Path, *, surface: str | None = None
    ) -> str | None:
        """Table-driven RL eligibility gate for all release kinds (standard, bench, corpus, CUA).

        Rules:
        - Any explicit ``rl_eligible: False`` or non-empty ``rl_blocked_reason`` in a bundle-v2
          manifest blocks serving immediately.
        - CUA bundles (``environment_needs`` containing ``browser``/``desktop`` in either a
          bundle-v2 manifest or ``environment/release.json``) and CUA ``surface`` requests fail
          closed unless a manifest explicitly attests ``rl_eligible: True`` (otherwise
          ``cua_certification_missing``). Checked BEFORE release-kind classification so a bench
          or corpus marker can never bypass CUA attestation.
        - Unparseable bundle-v2 manifests fail closed with ``cua_certification_missing``.
        - Recognized sealed ``bench`` (``BENCHMARK_WORLD_RUNTIMES`` / ``public_benchmark``),
          ``corpus`` (``source == "corpus"``), and non-CUA ``standard`` releases are eligible
          unless blocked by the rules above.
        """
        from .bundle_v2 import BUNDLE_V2_MANIFEST
        from .lane_releases import BUNDLE

        candidates = (
            bundle / BUNDLE / BUNDLE_V2_MANIFEST,
            bundle / "generic-harness" / "certified-bundle" / BUNDLE_V2_MANIFEST,
            bundle / "certified-bundle" / BUNDLE_V2_MANIFEST,
            bundle / "environment" / BUNDLE_V2_MANIFEST,
            bundle / BUNDLE_V2_MANIFEST,
        )
        cua_requested = (
            isinstance(surface, str) and surface.strip().lower() in _CUA_ENVIRONMENT_NEEDS
        )
        cua_bundle = False
        cua_attested = False
        parsed_any = False
        found_any = False
        for manifest_path in candidates:
            if not manifest_path.is_file():
                continue
            found_any = True
            try:
                doc = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(doc, dict):
                continue
            parsed_any = True
            meta = doc.get("metadata")
            if not isinstance(meta, dict):
                continue
            if meta.get("rl_eligible") is False:
                reason = str(
                    meta.get("rl_blocked_reason") or "cua_certification_failed"
                ).strip()
                return reason or "cua_certification_failed"
            raw_reason = meta.get("rl_blocked_reason")
            if isinstance(raw_reason, str) and raw_reason.strip():
                return raw_reason.strip()
            if meta.get("rl_eligible") is True:
                cua_attested = True
            if _is_cua_bundle(meta):
                cua_bundle = True

        if found_any and not parsed_any:
            return "cua_certification_missing"

        # Read release.json CUA needs (unpacked environment/, bundle root, AND inside
        # environment_release.tar.gz) BEFORE classifying release kind so a bench or
        # corpus marker can never bypass CUA attestation (Wave 0 Opus N1 / P2-A1).
        if cls._release_needs_cua(bundle):
            cua_bundle = True

        release_kind = (
            "cua" if (cua_bundle or cua_requested) else cls._classify_release_kind(bundle)
        )
        if _RL_REQUIRES_CUA_ATTESTATION.get(release_kind, True) and not cua_attested:
            return "cua_certification_missing"
        return None

    @staticmethod
    def _release_needs_cua(bundle: Path) -> bool:
        """Inspect ``release.json`` at ``environment/``, bundle root, and inside ``environment_release.tar.gz``."""
        import tarfile

        max_release_json_bytes = 2 * 1024 * 1024
        for rel_path in (bundle / "environment" / "release.json", bundle / "release.json"):
            if not rel_path.is_file() or rel_path.is_symlink():
                continue
            try:
                with open(rel_path, "rb") as fp:
                    raw = fp.read(max_release_json_bytes + 1)
                if len(raw) > max_release_json_bytes:
                    continue
                rel_doc = json.loads(raw.decode("utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(rel_doc, Mapping) and _is_cua_bundle(rel_doc):
                return True

        env_tar = bundle / "environment_release.tar.gz"
        if env_tar.is_file() and not env_tar.is_symlink():
            try:
                with tarfile.open(env_tar, mode="r:gz") as tf:
                    checked = 0
                    for member in tf:
                        checked += 1
                        if checked > 5000:
                            break
                        norm = member.name.lstrip("./")
                        if norm not in {"release.json", "environment/release.json"}:
                            continue
                        if not member.isfile() or member.size < 0 or member.size > max_release_json_bytes:
                            continue
                        extracted = tf.extractfile(member)
                        if extracted is None:
                            continue
                        raw = extracted.read(max_release_json_bytes + 1)
                        if len(raw) > max_release_json_bytes:
                            continue
                        rel_doc = json.loads(raw.decode("utf-8"))
                        if isinstance(rel_doc, Mapping) and _is_cua_bundle(rel_doc):
                            return True
            except (OSError, tarfile.TarError, ValueError):
                pass
        return False

    @staticmethod
    def _bench_releases(bundle: Path, request: ServeRequest) -> Any:
        from .bench_releases import BenchReleases

        _lock_owner_only(bundle)
        return BenchReleases(bundle, roster=request.roster)

    @staticmethod
    def _default_hosted_media_uploader() -> Any | None:
        from .corpora.releases import hosted_media_uploader_for
        from .outbound import CAPABILITIES_PATH, ArtifactsClient, load_capabilities

        cap_path = Path(os.getenv("ALK_HOSTED_CAPABILITIES_PATH") or CAPABILITIES_PATH)
        if not cap_path.is_file():
            return None
        try:
            capabilities = load_capabilities(cap_path)
            client = ArtifactsClient(capabilities)
        except Exception:  # noqa: BLE001 - optional hosted uploader must never break /rl/serve
            logger.debug("hosted corpus media uploader unavailable at %s", cap_path)
            return None
        return hosted_media_uploader_for(client)

    @staticmethod
    def _bundle_releases(
        bundle: Path,
        request: ServeRequest,
        *,
        media_uploader: Any | None = None,
    ) -> Any:
        from .bundle_releases import BundleReleases
        from .corpora import CorpusReleases, is_corpus_bundle
        from .corpora.storage import CorpusAccess
        from .episode_customer import StageCustomer
        from .joint_judge import judge_sub_goals_jointly
        from .releases import ReleaseError

        env_dir = bundle / "environment"
        suite_dir = bundle / "suite"
        if is_corpus_bundle(suite_dir):
            if request.roster:
                raise ReleaseError(
                    "corpus_roster_nonempty",
                    "corpus releases compute task handles lazily and require an empty roster",
                )
            grant = request.corpus
            if grant is None:
                access = CorpusAccess(root=bundle)
            elif grant.urls:
                access = CorpusAccess(
                    urls={k: v.get_secret_value() for k, v in grant.urls.items()},
                    headers={k: v.get_secret_value() for k, v in grant.headers.items()},
                )
            elif grant.base_url:
                access = CorpusAccess(
                    base_url=grant.base_url,
                    headers={k: v.get_secret_value() for k, v in grant.headers.items()},
                )
            else:
                access = CorpusAccess(root=bundle)
            _lock_owner_only(bundle)
            effective_uploader = (
                media_uploader
                if media_uploader is not None
                else _ServedReleases._default_hosted_media_uploader()
            )
            return CorpusReleases(
                [(env_dir, suite_dir)],
                access=access,
                media_uploader=effective_uploader,
            )

        return BundleReleases(
            [(env_dir, suite_dir)],
            rosters={request.environment: request.roster},
            # The trainer's model is the agent; the person it serves is the hosted chat customer.
            customer=StageCustomer.for_scenario,
            joint_judge=judge_sub_goals_jointly,
        )

    @staticmethod
    def _lane_releases(bundle: Path, sandbox_root: Path, request: ServeRequest) -> Any:
        import asyncio
        import tempfile

        from .episode_customer import StageCustomer
        from .joint_judge import judge_sub_goals_jointly
        from .lane_releases import BUNDLE, LaneReleases, provision_lanes, redact
        from .process_runtime import ProcessRuntimeError
        from .releases import ReleaseError

        source = bundle / "source"
        if not source.is_dir():
            raise ReleaseError(
                "source_missing",
                "a built environment needs the agent's source in source/",
            )
        # Runtime children execute as svc-* users and must traverse sandbox_root (and bundle
        # when it holds source/) to reach their chowned trees and bundle/source; lock staged
        # bundles owner-only first so opening those parents to 0o711 never exposes held-out cases.
        staged_bundle = sandbox_root / "bundle"
        _lock_owner_only(staged_bundle, skip_names=frozenset({"source"}))
        _open_source_tree(staged_bundle / "source")
        if (staged_bundle / "source").is_dir():
            staged_bundle.chmod(0o711)
        if bundle != sandbox_root:
            if bundle != staged_bundle:
                _lock_owner_only(bundle, skip_names=frozenset({"source"}))
                _open_source_tree(bundle / "source")
            if (bundle / "source").is_dir():
                bundle.chmod(0o711)
        else:
            for name in (BUNDLE, "environment", "suite"):
                _lock_owner_only(bundle / name)
            _open_source_tree(bundle / "source")
        sandbox_root.chmod(0o711)
        work = Path(tempfile.mkdtemp(prefix="rl-lanes-", dir=sandbox_root))
        # Passed only when given, so a request without secrets starts lanes exactly as before.
        secrets = {
            alias: (one.purpose.value, one.value.get_secret_value())
            for alias, one in request.secrets.items()
        }
        try:
            lanes = asyncio.run(
                provision_lanes(
                    bundle,
                    source,
                    work,
                    instances=request.lanes,
                    **({"secrets": secrets} if secrets else {}),
                )
            )
        except ProcessRuntimeError as exc:
            # A process that failed to start may have printed what it was handed: its output is in the message.
            detail = redact(f"the runtime lanes could not be started: {exc}", secrets)
            raise HTTPException(status_code=502, detail=detail) from exc
        try:
            return LaneReleases(
                bundle,
                lanes,
                name=request.environment,
                source=source,
                roster=request.roster,
                customer=StageCustomer.for_scenario,
                joint_judge=judge_sub_goals_jointly,
            )
        except BaseException:
            # Nothing serves these lanes, so nothing else will stop what the runtime started.
            asyncio.run(lanes.provider.close(work_directory=work))
            raise

    def _served(self) -> Any:
        if self._loaded is None:
            raise KeyError("nothing is served yet")
        return self._loaded

    def environments(self) -> list[str]:
        return [] if self._loaded is None else self._loaded.environments()

    def splits(self, environment: str):
        return self._served().splits(environment)

    def tools(self, environment: str):
        return self._served().tools(environment)

    def task_handles(self, environment: str, split: str):
        return self._served().task_handles(environment, split)

    def open_episode(self, environment, *, split, index, task):
        return self._served().open_episode(
            environment, split=split, index=index, task=task
        )

    def grade(self, episode):
        return self._served().grade(episode)

    def terminal(self, environment: str):
        getter = getattr(self._served(), "terminal", None)
        return getter(environment) if callable(getter) else None

    def task_groups(self, environment: str, split: str):
        served = self._served()
        getter = getattr(served, "task_groups", None)
        if callable(getter):
            return getter(environment, split)
        handles = served.task_handles(environment, split)
        return [{"key": split, "labels": {}, "start": 0, "count": len(handles)}]

    def arm_weighted_reward(self, episode, **kwargs):
        arm = getattr(self._served(), "arm_weighted_reward", None)
        if callable(arm):
            return arm(episode, **kwargs)
        return None


def isolation_state() -> str:
    """per_user, fixed_user, or unavailable: isolation was required and not established."""
    from .privilege import ISOLATION_ENV, IsolationMode, isolation_mode

    if os.environ.get(ISOLATION_ENV) == "required" and isolation_mode() is not IsolationMode.PER_USER:
        return "unavailable"
    return isolation_mode().value


# No module-level app: creating one wipes and recreates the secret-file root (a restart's
# fail-closed sweep), which must happen when the server starts, never when a test, a tool or a
# second interpreter merely imports this module. `main` has uvicorn call `create_app` once.


def main() -> None:
    # One value for both the check and the bind, so the check sees the real host.
    host = os.getenv("ALK_SANDBOX_HOST", "127.0.0.1")
    refusal = _startup_refusal(host, os.getenv(_TOKEN_ENV), _unauthenticated_allowed())
    if refusal is not None:
        print(refusal, file=sys.stderr)
        sys.exit(2)
    if _sandbox_token() is None:
        logger.warning(
            "unauthenticated sandbox: for a developer's own laptop only; any container "
            "on this machine, including the agent under test, can submit jobs and read "
            "this server's values"
        )

    from .privilege import IsolationUnavailable, drop_ambient_capabilities, establish_isolation

    try:
        establish_isolation()
    except IsolationUnavailable as exc:
        # Serve /health only, so the platform learns why at once instead of timing out the boot. Clear the
        # ambient capability set first, as defence in depth for anything this server might still start.
        print(f"IsolationUnavailable: {exc}", file=sys.stderr)
        drop_ambient_capabilities()

    import uvicorn

    uvicorn.run(
        "fi.alk.harness.sandbox_server:create_app",
        factory=True,
        host=host,
        port=int(os.getenv("ALK_SANDBOX_PORT", "8788")),
    )


if __name__ == "__main__":
    main()
