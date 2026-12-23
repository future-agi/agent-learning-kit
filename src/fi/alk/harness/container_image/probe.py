"""Isolated container image probing, canonical SourceModel extraction, and local fixture probing."""

from __future__ import annotations

import copy
import json
import logging
import math
import os
import re
import shlex
import shutil
import socket
import ssl
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import uuid
from collections import defaultdict
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import IO, Any, Literal, Protocol
from urllib.parse import urlparse

from ..releases import ToolDefinition
from ..source_model import (
    CheckConstraint,
    ForeignKey,
    LogicalType,
    SourceAction,
    SourceColumn,
    SourceModel,
    SourceTable,
)
from ..source_schema.sqlite import _logical_type as sqlite_logical_type
from . import ddl_introspect, sqlite_introspect
from .models import (
    AUTO_RUNTIME,
    SUPPORTED_RUNTIMES_TEXT,
    TRUSTED_PROBE_SOURCES,
    AgentContractCandidate,
    ArtifactOrigin,
    ArtifactSourceKey,
    ContainerImageError,
    ContainerImageInspection,
    ContainerImagePurpose,
    ContainerResourceLimits,
    ContainerRuntime,
    ImageProbeOutput,
    InspectionStageId,
    ProbeErrorItem,
    ProbeSource,
    RegistryAuth,
    build_completed_stages,
    build_failed_stages,
    default_artifact_sources,
    default_not_read_items,
    strip_example_values,
    validate_inspect_image_ref,
    validate_inspect_runtime,
    validate_pinned_image_ref,
    validate_runtime,
)
from .oci import (
    DEFAULT_OCI_DEADLINE_SECONDS,
    MAX_COMPRESSED_BYTES,
    MAX_LAYERS,
    MAX_MANIFEST_BYTES,
    OciRegistryClient,
)
from .parsers import (
    _resolve_ref,
    merge_discovered_tools,
    parse_mcp_tools,
    parse_openapi_tools,
)
from .pii import detect_personal_data

_DEFAULT_MAX_OUTPUT_BYTES = 10 * 1024 * 1024  # 10 MiB
_MAX_STDERR_BYTES = 65_536
_READ_CHUNK_BYTES = 16_384
_CONTAINER_CLEANUP_TIMEOUT_SECONDS = 10.0

_EXPORT_DENYLIST_ROOTS = (
    "/var/lib/postgresql",
    "/var/lib/mysql",
    "/proc",
    "/sys",
)
_EXPORT_ALLOWLIST_EXACT = frozenset(
    {
        "openapi.json",
        "openapi.yaml",
        "openapi.yml",
        "swagger.json",
        "swagger.yaml",
        "swagger.yml",
        "mcp_tools.json",
        "alk_runtime.json",
        "runtime.json",
    }
)
_EXPORT_DB_SUFFIXES = (".sqlite", ".sqlite3", ".db")
_EXPORT_TEXT_SUFFIXES = (".sql",)
_MAX_EXPORT_DB_FILE_BYTES = 512 * 1024 * 1024  # 512 MiB
_MAX_EXPORT_TEXT_FILE_BYTES = 5 * 1024 * 1024  # 5 MiB
_MAX_EXPORT_TOTAL_BYTES = 600 * 1024 * 1024  # 600 MiB
_MAX_EXPORT_FILES = 500
_MAX_EXPORT_SCANNED_ENTRIES = 50_000
_MAX_EXPORT_SCANNED_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB
_OCI_MAX_SCANNED_ENTRIES = 1_000_000
_OCI_MAX_SCANNED_BYTES = 10 * 1024 * 1024 * 1024  # 10 GiB
_RUNTIME_LABEL_KEY = "ai.futureagi.alk.runtime"

_CP_NOT_FOUND_PATTERNS = (
    "could not find the file",
    "no such container:path",
    "no such file or directory",
    "lstat",
)
_PLATFORM_MISMATCH_PATTERNS = (
    "no matching manifest",
    "no match for platform",
)
_FALLBACK_PULL_PLATFORMS = ("linux/arm64", "linux/amd64")

logger = logging.getLogger(__name__)

_AUTH_ERROR_PATTERNS = (
    "unauthorized",
    "authentication required",
    "pull access denied",
    "denied: requested access",
    "no basic auth credentials",
    "access denied",
    "credentials required",
)
_REGISTRY_NOT_FOUND_PATTERNS = (
    "manifest unknown",
    "no such image",
    "not found",
    "name unknown",
    "does not exist",
)
_NETWORK_REFUSED_PATTERNS = (
    "network is unreachable",
    "network unreachable",
    "egress blocked",
    "temporary failure in name resolution",
    "name or service not known",
    "nodename nor servname provided",
    "cannot assign requested address",
    "network_refused",
)


def _host_total_memory_mb() -> int | None:
    """Detect total host memory in MiB using stdlib POSIX/procfs interfaces."""
    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        try:
            for line in meminfo.read_text(encoding="utf-8").splitlines():
                if line.startswith("MemTotal:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return max(1, int(parts[1]) // 1024)
        except (OSError, ValueError):
            pass
    try:
        pages = os.sysconf("SC_PHYS_PAGES")
        page_size = os.sysconf("SC_PAGE_SIZE")
        if (
            isinstance(pages, int)
            and isinstance(page_size, int)
            and pages > 0
            and page_size > 0
        ):
            return max(1, (pages * page_size) // (1024 * 1024))
    except (AttributeError, OSError, ValueError):
        pass
    return None


def _env_int(name: str) -> int | None:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return None
    try:
        val = int(raw.strip())
    except ValueError:
        return None
    return val if val > 0 else None


def _env_float(name: str) -> float | None:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return None
    try:
        val = float(raw.strip())
    except ValueError:
        return None
    return val if val > 0 else None


def derive_container_limits(
    *,
    memory_mb: int | None = None,
    cpus: float | None = None,
    pids_limit: int | None = None,
    timeout_seconds: float | None = None,
) -> ContainerResourceLimits:
    """Derive bounded container inspection limits from host capacity with explicit/env overrides."""
    host_cpus = max(1, os.cpu_count() or 1)
    host_mem_mb = _host_total_memory_mb()

    default_cpus = float(max(1, min(2, host_cpus // 2 or 1)))
    default_memory_mb = (
        max(256, min(2048, host_mem_mb // 8)) if host_mem_mb is not None else 512
    )
    default_pids = max(128, min(512, int(default_cpus) * 128))
    default_timeout = 60.0 if host_cpus >= 4 else 90.0

    resolved_cpus = (
        float(cpus)
        if cpus is not None
        else (_env_float("ALK_CONTAINER_INSPECT_CPUS") or default_cpus)
    )
    resolved_memory = (
        int(memory_mb)
        if memory_mb is not None
        else (_env_int("ALK_CONTAINER_INSPECT_MEMORY_MB") or default_memory_mb)
    )
    resolved_pids = (
        int(pids_limit)
        if pids_limit is not None
        else (_env_int("ALK_CONTAINER_INSPECT_PIDS_LIMIT") or default_pids)
    )
    resolved_timeout = (
        float(timeout_seconds)
        if timeout_seconds is not None
        else (_env_float("ALK_CONTAINER_INSPECT_TIMEOUT_SECONDS") or default_timeout)
    )
    return ContainerResourceLimits(
        memory_mb=max(64, resolved_memory),
        cpus=max(0.25, resolved_cpus),
        pids_limit=max(32, resolved_pids),
        timeout_seconds=max(1.0, resolved_timeout),
    )


def build_introspect_script() -> str:
    """Compose the self-contained stdlib-only in-container introspection script."""
    ddl_src = Path(ddl_introspect.__file__).read_text(encoding="utf-8")
    sqlite_src = Path(sqlite_introspect.__file__).read_text(encoding="utf-8")
    sqlite_lines = [
        line
        for line in sqlite_src.splitlines()
        if line.strip() != "from __future__ import annotations"
    ]
    return ddl_src.rstrip() + "\n\n" + "\n".join(sqlite_lines) + "\n"


_INTROSPECT_SOURCE = build_introspect_script()


def extract_registry_host(image_ref: str) -> str:
    """Extract the OCI registry host key for Docker ``config.json`` ``auths``."""
    name_part = image_ref.split("@", 1)[0]
    first = name_part.split("/", 1)[0]
    if "/" in name_part and ("." in first or ":" in first or first == "localhost"):
        return first
    return "https://index.docker.io/v1/"


def _scrub_secret(text: str, registry_auth: RegistryAuth | None) -> str:
    """Remove any raw or base64-encoded registry credential from captured text."""
    if not text or registry_auth is None:
        return text
    cleaned = text
    secrets: list[str] = [registry_auth.token, registry_auth.docker_auth_b64()]
    if len(registry_auth.username) >= 3:
        secrets.append(registry_auth.username)
    for secret in secrets:
        if secret:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    return cleaned


@contextmanager
def _ephemeral_docker_config(
    image_ref: str, registry_auth: RegistryAuth
) -> Iterator[Path]:
    """Create a 0700 temp ``DOCKER_CONFIG`` dir with 0600 ``config.json``; always delete it."""
    tmp_dir = Path(tempfile.mkdtemp(prefix="alk-docker-auth-"))
    try:
        os.chmod(tmp_dir, 0o700)
        host = extract_registry_host(image_ref)
        auth_entry = {"auth": registry_auth.docker_auth_b64()}
        auths: dict[str, dict[str, str]] = {host: auth_entry}
        if host in ("docker.io", "registry-1.docker.io"):
            auths["https://index.docker.io/v1/"] = auth_entry
        payload = json.dumps({"auths": auths}).encode("utf-8")
        config_path = tmp_dir / "config.json"
        fd = os.open(
            config_path,
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
            0o600,
        )
        try:
            os.write(fd, payload)
        finally:
            os.close(fd)
        yield tmp_dir
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _classify_registry_failure(
    detail: str,
    *,
    default_stage: InspectionStageId,
    default_code: str = "image_probe_failed",
) -> tuple[str, InspectionStageId]:
    """Classify Docker pull / image inspect stderr into structured registry error codes."""
    lowered = detail.lower()
    if any(pat in lowered for pat in _AUTH_ERROR_PATTERNS):
        return "private_registry_auth_required", "verify_access"
    if any(pat in lowered for pat in _REGISTRY_NOT_FOUND_PATTERNS):
        return "image_not_found", "resolve_digest"
    if any(pat in lowered for pat in _NETWORK_REFUSED_PATTERNS):
        return "network_refused", default_stage
    return default_code, default_stage


def _force_remove_container(container_name: str) -> None:
    """Stop and remove a named container and its anonymous volumes."""
    try:
        result = subprocess.run(  # nosec B603 - strict list-args only
            ["docker", "rm", "-f", "-v", container_name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            timeout=_CONTAINER_CLEANUP_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning(
            "Failed to force-remove inspection container %s: %s",
            container_name,
            exc,
        )
        return
    if result.returncode != 0:
        err = (result.stderr or "").strip()
        if "no such container" not in err.lower():
            logger.warning(
                "docker rm -f -v %s exited %d: %s",
                container_name,
                result.returncode,
                err,
            )


def _run_capped_subprocess(
    cmd: list[str],
    *,
    timeout_seconds: float,
    max_stdout_bytes: int,
    max_stderr_bytes: int = _MAX_STDERR_BYTES,
    label: str = "container inspection",
    env: Mapping[str, str] | None = None,
    cwd: str | Path | None = None,
    preexec_fn: Callable[[], None] | None = None,
    stage: InspectionStageId = "inspect_schema",
    registry_auth: RegistryAuth | None = None,
    on_cleanup: Callable[[], None] | None = None,
) -> tuple[int, str, str]:
    """Run ``cmd`` via ``Popen`` with streaming byte caps and guaranteed cleanup."""
    popen_kwargs: dict[str, Any] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
    }
    if env is not None:
        popen_kwargs["env"] = dict(env)
    if cwd is not None:
        popen_kwargs["cwd"] = str(cwd)
    if preexec_fn is not None:
        popen_kwargs["preexec_fn"] = preexec_fn

    try:
        proc = subprocess.Popen(  # nosec B603 - strict list-args only, never shell=True
            cmd,
            **popen_kwargs,
        )
    except FileNotFoundError as exc:
        tool_name = cmd[0] if cmd else "docker"
        detail = (
            "docker CLI is not available on PATH"
            if tool_name == "docker"
            else f"{tool_name} is not available on PATH"
        )
        raise ContainerImageError(
            "image_probe_failed",
            detail,
            failed_stage=stage,
            stages=build_failed_stages(stage, detail),
        ) from exc

    stdout_buf = bytearray()
    stderr_buf = bytearray()
    overflow = threading.Event()

    def _drain_stdout(stream: IO[bytes] | None) -> None:
        if stream is None:
            return
        try:
            while True:
                chunk = stream.read(_READ_CHUNK_BYTES)
                if not chunk:
                    break
                if len(stdout_buf) + len(chunk) > max_stdout_bytes:
                    overflow.set()
                    proc.kill()
                    break
                stdout_buf.extend(chunk)
        finally:
            stream.close()

    def _drain_stderr(stream: IO[bytes] | None) -> None:
        if stream is None:
            return
        try:
            while True:
                chunk = stream.read(_READ_CHUNK_BYTES)
                if not chunk:
                    break
                remaining = max_stderr_bytes - len(stderr_buf)
                if remaining > 0:
                    stderr_buf.extend(chunk[:remaining])
        finally:
            stream.close()

    t_out = threading.Thread(target=_drain_stdout, args=(proc.stdout,), daemon=True)
    t_err = threading.Thread(target=_drain_stderr, args=(proc.stderr,), daemon=True)
    t_out.start()
    t_err.start()

    try:
        try:
            returncode = proc.wait(timeout=timeout_seconds)
        except subprocess.TimeoutExpired as exc:
            proc.kill()
            proc.wait()
            t_out.join(timeout=2.0)
            t_err.join(timeout=2.0)
            detail = f"{label} timed out after {timeout_seconds}s"
            raise ContainerImageError(
                "inspection_timeout",
                detail,
                retryable=True,
                failed_stage=stage,
                stages=build_failed_stages(stage, detail),
            ) from exc

        t_out.join(timeout=5.0)
        t_err.join(timeout=5.0)

        if overflow.is_set():
            detail = f"{label} stdout exceeded cap (> {max_stdout_bytes} bytes)"
            raise ContainerImageError(
                "image_probe_failed",
                detail,
                failed_stage=stage,
                stages=build_failed_stages(stage, detail),
            )

        return (
            returncode,
            _scrub_secret(stdout_buf.decode("utf-8", errors="replace"), registry_auth),
            _scrub_secret(stderr_buf.decode("utf-8", errors="replace"), registry_auth),
        )
    finally:
        if on_cleanup is not None:
            on_cleanup()


def _raw_tables_to_source_tables(
    raw_tables: Sequence[Mapping[str, Any]],
    raw_relationships: Sequence[Mapping[str, Any]],
) -> tuple[list[SourceTable], dict[str, int]]:
    """Convert raw introspector dicts into canonical ``SourceTable`` objects + row counts."""
    fks_by_table: dict[str, list[ForeignKey]] = defaultdict(list)
    seen_fks: set[tuple[str, str, str, str]] = set()
    for rel in raw_relationships:
        from_table = str(rel["from_table"])
        from_col = str(rel["from_column"])
        to_table = str(rel["to_table"])
        to_col = str(rel["to_column"])
        key = (from_table, from_col, to_table, to_col)
        if key in seen_fks:
            continue
        seen_fks.add(key)
        fks_by_table[from_table].append(
            ForeignKey(
                columns=(from_col,),
                referenced_table=to_table,
                referenced_columns=(to_col,),
            )
        )

    tables: list[SourceTable] = []
    row_counts: dict[str, int] = {}
    for item in raw_tables:
        table_name = str(item["name"])
        row_counts[table_name] = max(0, int(item.get("row_count", 0)))
        columns: list[SourceColumn] = []
        pk_entries: list[tuple[int, str]] = []
        for idx, col in enumerate(item.get("columns") or ()):
            col_name = str(col["name"])
            native_type = str(col.get("type") or "")
            raw_enums = col.get("enum_values") or ()
            enum_values = tuple(str(v) for v in raw_enums if v is not None)
            if enum_values:
                logical_type = LogicalType.ENUM
                element_type = None
            else:
                logical_type, element_type = sqlite_logical_type(native_type)
            default_val = col.get("default")
            has_default = default_val is not None
            is_pk = bool(col.get("primary_key"))
            if is_pk:
                pk_order = int(col.get("pk_order") or (idx + 1))
                pk_entries.append((pk_order, col_name))
            columns.append(
                SourceColumn(
                    name=col_name,
                    logical_type=logical_type,
                    native_type=native_type,
                    nullable=bool(col.get("nullable", True)) and not is_pk,
                    has_default=has_default,
                    default_expression=str(default_val) if has_default else None,
                    enum_values=enum_values,
                    element_type=element_type,
                )
            )
        pk_entries.sort(key=lambda pair: pair[0])
        pk_tuple = tuple(name for _, name in pk_entries)

        unique_keys = tuple(
            sorted(
                {
                    tuple(str(c) for c in key)
                    for key in (item.get("unique_keys") or ())
                    if key
                }
            )
        )
        raw_checks = item.get("check_constraints") or ()
        checks_by_name: dict[str, CheckConstraint] = {}
        for ck in raw_checks:
            ck_name = str(ck["name"])
            checks_by_name[ck_name] = CheckConstraint(
                name=ck_name, expression=str(ck["expression"])
            )
        check_constraints = tuple(checks_by_name[k] for k in sorted(checks_by_name))

        col_name_set = {c.name for c in columns}
        table_fks = tuple(
            fk
            for fk in fks_by_table.get(table_name, ())
            if all(c in col_name_set for c in fk.columns)
        )
        tables.append(
            SourceTable(
                name=table_name,
                columns=tuple(columns),
                primary_key=pk_tuple,
                unique_keys=unique_keys,
                foreign_keys=table_fks,
                check_constraints=check_constraints,
            )
        )

    tables.sort(key=lambda t: t.name)
    return tables, row_counts


def extract_sqlite_schema(
    db_path: Path,
) -> tuple[list[SourceTable], dict[str, int], str]:
    """Read SQLite metadata into canonical ``SourceTable`` objects read-only with ``immutable=1``."""
    try:
        raw = sqlite_introspect.introspect_sqlite_file(Path(db_path))
    except (FileNotFoundError, OSError, ValueError, sqlite3.Error) as exc:
        detail = f"failed reading SQLite schema from {db_path}: {exc}"
        raise ContainerImageError(
            "image_schema_invalid",
            detail,
            failed_stage="inspect_schema",
            stages=build_failed_stages("inspect_schema", detail),
        ) from exc

    tables, row_counts = _raw_tables_to_source_tables(
        raw["tables"], raw["relationships"]
    )
    return tables, row_counts, str(raw["schema_sql"])


def extract_ddl_schema(
    *,
    ddl_path: Path | Sequence[Path] | None = None,
    ddl_sql: str | None = None,
    explicit_row_counts: Mapping[str, int] | None = None,
) -> tuple[list[SourceTable], dict[str, int], str]:
    """Parse Postgres/MySQL DDL files or SQL text into canonical ``SourceTable`` objects."""
    try:
        if ddl_path is not None:
            paths = (
                [Path(ddl_path)]
                if isinstance(ddl_path, (str, Path))
                else [Path(p) for p in ddl_path]
            )
            raw = ddl_introspect.introspect_ddl_files(
                paths, explicit_row_counts=explicit_row_counts
            )
        elif ddl_sql is not None:
            raw = ddl_introspect.introspect_ddl_sql(
                ddl_sql, explicit_row_counts=explicit_row_counts
            )
        else:
            raise ValueError("ddl_path or ddl_sql must be provided")
    except (FileNotFoundError, OSError, ValueError) as exc:
        detail = f"failed parsing SQL DDL schema: {exc}"
        raise ContainerImageError(
            "image_schema_invalid",
            detail,
            failed_stage="inspect_schema",
            stages=build_failed_stages("inspect_schema", detail),
        ) from exc

    tables, row_counts = _raw_tables_to_source_tables(
        raw["tables"], raw["relationships"]
    )
    return tables, row_counts, str(raw["schema_sql"])


@dataclass
class _ExportBudget:
    total_bytes: int = 0
    file_count: int = 0
    scanned_entries: int = 0
    scanned_bytes: int = 0


def _docker_pull_with_platform_fallback(
    ref: str,
    *,
    timeout_seconds: float,
    env: Mapping[str, str] | None,
    stage: InspectionStageId,
    registry_auth: RegistryAuth | None,
) -> tuple[int, str, str, str | None]:
    """Run ``docker pull`` and retry with alternate OCI platforms on single-arch manifest mismatch.

    Returns ``(returncode, stdout, stderr, resolved_platform)``. Because inspection never
    executes container binaries, pulling an arm64-only image on an amd64 worker is safe.
    """
    rc, out, err = _run_capped_subprocess(
        ["docker", "pull", ref],
        timeout_seconds=timeout_seconds,
        max_stdout_bytes=_DEFAULT_MAX_OUTPUT_BYTES,
        label="docker pull",
        env=env,
        stage=stage,
        registry_auth=registry_auth,
    )
    if rc == 0:
        return rc, out, err, None
    lowered = (err or out or "").lower()
    if not any(pat in lowered for pat in _PLATFORM_MISMATCH_PATTERNS):
        return rc, out, err, None
    for platform in _FALLBACK_PULL_PLATFORMS:
        retry_rc, retry_out, retry_err = _run_capped_subprocess(
            ["docker", "pull", "--platform", platform, ref],
            timeout_seconds=timeout_seconds,
            max_stdout_bytes=_DEFAULT_MAX_OUTPUT_BYTES,
            label=f"docker pull ({platform})",
            env=env,
            stage=stage,
            registry_auth=registry_auth,
        )
        if retry_rc == 0:
            return retry_rc, retry_out, retry_err, platform
    return rc, out, err, None


def _is_denylisted_image_path(posix_path: str) -> bool:
    """Return True if ``posix_path`` targets a denylisted database data or procfs directory."""
    cleaned = "/" + posix_path.strip().lstrip("/")
    normalized = str(PurePosixPath(cleaned))
    for prefix in _EXPORT_DENYLIST_ROOTS:
        if normalized == prefix or normalized.startswith(prefix + "/"):
            return True
    return False


def _normalize_image_path(raw: str | None, *, allow_root: bool = False) -> str | None:
    """Normalize a container POSIX path, returning None if unsafe, empty, or denylisted."""
    if not isinstance(raw, str):
        return None
    stripped = raw.strip()
    if not stripped or "\x00" in stripped or "\\" in stripped:
        return None
    if not stripped.startswith("/"):
        stripped = "/" + stripped
    pure = PurePosixPath(stripped)
    if ".." in pure.parts:
        return None
    normalized = str(pure)
    if not allow_root and normalized == "/":
        return None
    if _is_denylisted_image_path(normalized):
        return None
    return normalized


def _path_in_allowed_dirs(
    image_path: str,
    prefixes: Sequence[str],
    extra_allow: frozenset[str],
) -> bool:
    if image_path in extra_allow:
        return True
    return any(
        image_path == prefix or image_path.startswith(prefix + "/")
        for prefix in prefixes
    )


def _whiteout_affects_scope(
    target_path: str,
    prefixes: Sequence[str],
    extra_allow: frozenset[str],
) -> bool:
    if target_path == "/":
        return True
    if _path_in_allowed_dirs(target_path, prefixes, extra_allow):
        return True
    prefix_with_slash = target_path.rstrip("/") + "/"
    return any(p.startswith(prefix_with_slash) for p in prefixes) or any(
        p.startswith(prefix_with_slash) for p in extra_allow
    )


def _preserved_ancestors(
    preserve_paths: frozenset[Path], resolved_dest: Path
) -> set[Path]:
    ancestors: set[Path] = set()
    for item in preserve_paths:
        cur = item.parent
        while cur != resolved_dest and cur != cur.parent:
            ancestors.add(cur)
            cur = cur.parent
    return ancestors


def _clear_directory_children(
    target_dir: Path,
    resolved_dest: Path,
    *,
    preserve_paths: frozenset[Path] = frozenset(),
) -> None:
    if not target_dir.exists() or not target_dir.is_dir() or target_dir.is_symlink():
        return
    resolved_dir = target_dir.resolve()
    try:
        resolved_dir.relative_to(resolved_dest)
    except ValueError:
        return
    ancestors = _preserved_ancestors(preserve_paths, resolved_dest)
    for child in list(resolved_dir.iterdir()):
        resolved_child = child.resolve() if not child.is_symlink() else child
        if resolved_child in preserve_paths:
            continue
        if child.is_dir() and not child.is_symlink():
            if resolved_child in ancestors:
                _clear_directory_children(
                    resolved_child, resolved_dest, preserve_paths=preserve_paths
                )
            else:
                shutil.rmtree(child)
        else:
            child.unlink(missing_ok=True)


def _extract_allowlisted(
    tar_stream: IO[bytes],
    dest_root: Path,
    *,
    image_root: str = "/",
    extra_allow_image_paths: frozenset[str] = frozenset(),
    extra_db_image_paths: frozenset[str] = frozenset(),
    allowed_dir_prefixes: Sequence[str] | None = None,
    apply_whiteouts: bool = False,
    budget: _ExportBudget | None = None,
    max_db_file_bytes: int = _MAX_EXPORT_DB_FILE_BYTES,
    max_text_file_bytes: int = _MAX_EXPORT_TEXT_FILE_BYTES,
    max_total_bytes: int = _MAX_EXPORT_TOTAL_BYTES,
    max_files: int = _MAX_EXPORT_FILES,
    max_scanned_entries: int = _MAX_EXPORT_SCANNED_ENTRIES,
    max_scanned_bytes: int = _MAX_EXPORT_SCANNED_BYTES,
) -> list[Path]:
    """Stream-extract allowlisted regular files from a tar stream with strict caps.

    Skips symlinks, hardlinks, devices, directories, vendor dirs, denylisted DB data dirs,
    down-migrations, and any member with absolute or ``..`` paths. Bounds both extracted
    and skipped entries/bytes and drops ``TarInfo`` records as it streams.

    When ``allowed_dir_prefixes`` is provided, only members inside those directories (or
    explicitly listed in ``extra_allow_image_paths``) are extracted. When
    ``apply_whiteouts`` is True, OCI/Docker whiteout markers (``.wh..wh..opq`` and
    ``.wh.<name>``) are applied in layer order to previously extracted entries.
    """
    active_budget = budget if budget is not None else _ExportBudget()
    resolved_dest = dest_root.resolve()
    extracted: list[Path] = []
    written_in_layer: set[Path] = set()
    open_flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)

    with tarfile.open(fileobj=tar_stream, mode="r|") as archive:
        for member in archive:
            archive.members = []
            active_budget.scanned_entries += 1
            if active_budget.scanned_entries > max_scanned_entries:
                detail = (
                    f"container export exceeded scanned entry cap "
                    f"({max_scanned_entries} entries)"
                )
                raise ContainerImageError(
                    "image_export_too_large",
                    detail,
                    failed_stage="inspect_schema",
                    stages=build_failed_stages("inspect_schema", detail),
                )
            if member.size > 0:
                active_budget.scanned_bytes += member.size
                if active_budget.scanned_bytes > max_scanned_bytes:
                    detail = (
                        f"container export exceeded scanned byte cap "
                        f"({max_scanned_bytes} bytes)"
                    )
                    raise ContainerImageError(
                        "image_export_too_large",
                        detail,
                        failed_stage="inspect_schema",
                        stages=build_failed_stages("inspect_schema", detail),
                    )
            if not member.isfile():
                continue
            raw_name = member.name
            if not raw_name or "\x00" in raw_name or "\\" in raw_name:
                continue
            norm = raw_name
            while norm.startswith("./"):
                norm = norm[2:]
            if not norm or norm.startswith("/"):
                continue
            rel_pure = PurePosixPath(norm)
            if ".." in rel_pure.parts or any(p in ("", ".") for p in rel_pure.parts):
                continue

            image_pure = PurePosixPath(image_root) / rel_pure
            image_path = str(image_pure)
            if _is_denylisted_image_path(image_path):
                continue
            if any(
                part in ddl_introspect.VENDOR_DIR_NAMES for part in image_pure.parts
            ):
                continue

            if apply_whiteouts and rel_pure.name.startswith(".wh."):
                if rel_pure.name == ".wh..wh..opq":
                    parent_image_path = str(image_pure.parent)
                    if allowed_dir_prefixes is None or _whiteout_affects_scope(
                        parent_image_path,
                        allowed_dir_prefixes,
                        extra_allow_image_paths,
                    ):
                        rel_parent = parent_image_path.lstrip("/")
                        target_dir = (
                            resolved_dest / rel_parent if rel_parent else resolved_dest
                        )
                        _clear_directory_children(
                            target_dir,
                            resolved_dest,
                            preserve_paths=frozenset(written_in_layer),
                        )
                    continue
                if rel_pure.name.startswith(".wh..wh."):
                    continue
                deleted_name = rel_pure.name[4:]
                if (
                    not deleted_name
                    or deleted_name in (".", "..")
                    or "/" in deleted_name
                    or "\\" in deleted_name
                    or "\x00" in deleted_name
                ):
                    continue
                deleted_image_path = str(image_pure.parent / deleted_name)
                if _is_denylisted_image_path(deleted_image_path):
                    continue
                if allowed_dir_prefixes is None or _whiteout_affects_scope(
                    deleted_image_path,
                    allowed_dir_prefixes,
                    extra_allow_image_paths,
                ):
                    rel_victim = deleted_image_path.lstrip("/")
                    if rel_victim:
                        victim = (resolved_dest / rel_victim).resolve()
                        try:
                            victim.relative_to(resolved_dest)
                        except ValueError:
                            continue
                        if victim != resolved_dest and victim not in written_in_layer:
                            if victim.is_dir() and not victim.is_symlink():
                                preserved = frozenset(written_in_layer)
                                if victim in _preserved_ancestors(
                                    preserved, resolved_dest
                                ):
                                    _clear_directory_children(
                                        victim, resolved_dest, preserve_paths=preserved
                                    )
                                else:
                                    shutil.rmtree(victim)
                            elif victim.exists() or victim.is_symlink():
                                victim.unlink(missing_ok=True)
                continue

            if allowed_dir_prefixes is not None and not _path_in_allowed_dirs(
                image_path, allowed_dir_prefixes, extra_allow_image_paths
            ):
                continue

            filename_lower = rel_pure.name.lower()
            is_explicit = image_path in extra_allow_image_paths
            is_db = (
                filename_lower.endswith(_EXPORT_DB_SUFFIXES)
                or image_path in extra_db_image_paths
            )
            is_sql = filename_lower.endswith(_EXPORT_TEXT_SUFFIXES)
            is_exact = filename_lower in _EXPORT_ALLOWLIST_EXACT
            if not (is_explicit or is_db or is_sql or is_exact):
                continue
            if (
                is_sql
                and not is_explicit
                and ddl_introspect.is_down_migration_file(Path(rel_pure.name))
            ):
                continue

            per_file_cap = max_db_file_bytes if is_db else max_text_file_bytes
            if member.size < 0 or member.size > per_file_cap:
                detail = (
                    f"exported file {image_path} ({member.size} bytes) exceeds "
                    f"per-file cap ({per_file_cap} bytes)"
                )
                raise ContainerImageError(
                    "image_export_too_large",
                    detail,
                    failed_stage="inspect_schema",
                    stages=build_failed_stages("inspect_schema", detail),
                )
            if active_budget.file_count + 1 > max_files:
                detail = f"exported file count exceeds cap ({max_files} files)"
                raise ContainerImageError(
                    "image_export_too_large",
                    detail,
                    failed_stage="inspect_schema",
                    stages=build_failed_stages("inspect_schema", detail),
                )
            if active_budget.total_bytes + member.size > max_total_bytes:
                detail = f"total exported size exceeds cap ({max_total_bytes} bytes)"
                raise ContainerImageError(
                    "image_export_too_large",
                    detail,
                    failed_stage="inspect_schema",
                    stages=build_failed_stages("inspect_schema", detail),
                )

            rel_dest = image_path.lstrip("/")
            if not rel_dest:
                continue
            target = (resolved_dest / rel_dest).resolve()
            try:
                target.relative_to(resolved_dest)
            except ValueError:
                continue

            src = archive.extractfile(member)
            if src is None:
                continue
            if apply_whiteouts and target.is_dir() and not target.is_symlink():
                shutil.rmtree(target)
            target.parent.mkdir(parents=True, exist_ok=True)
            written = 0
            fd = os.open(
                target,
                open_flags,
                0o600,
            )
            try:
                while True:
                    chunk = src.read(_READ_CHUNK_BYTES)
                    if not chunk:
                        break
                    written += len(chunk)
                    if (
                        written > per_file_cap
                        or active_budget.total_bytes + written > max_total_bytes
                    ):
                        detail = f"exported file {image_path} exceeded size cap while streaming"
                        raise ContainerImageError(
                            "image_export_too_large",
                            detail,
                            failed_stage="inspect_schema",
                            stages=build_failed_stages("inspect_schema", detail),
                        )
                    os.write(fd, chunk)
            except Exception:
                os.close(fd)
                target.unlink(missing_ok=True)
                raise
            else:
                os.close(fd)

            active_budget.file_count += 1
            active_budget.total_bytes += written
            if apply_whiteouts:
                written_in_layer.add(target)
            extracted.append(target)

    return extracted


def _rewrite_export_paths(text: str, export_dir: Path) -> str:
    """Rewrite host temp export paths back to container-relative image paths."""
    if not text:
        return text
    out = text
    prefixes = sorted(
        {str(export_dir.resolve()), str(export_dir)},
        key=len,
        reverse=True,
    )
    for prefix in prefixes:
        if prefix:
            out = out.replace(prefix + "/", "/")
            out = out.replace(prefix, "/")
    return out


def _make_child_rlimit_preexec(
    memory_mb: int, timeout_seconds: float
) -> Callable[[], None] | None:
    """Build a POSIX ``preexec_fn`` capping virtual memory and CPU time of the parser child."""
    if os.name != "posix":
        return None
    mem_bytes = max(2048, int(memory_mb)) * 1024 * 1024
    cpu_seconds = max(5, int(math.ceil(timeout_seconds)))
    is_darwin = sys.platform == "darwin"

    def _apply() -> None:
        import resource

        try:
            soft, hard = resource.getrlimit(resource.RLIMIT_AS)
            capped_mem = (
                min(mem_bytes, hard) if hard != resource.RLIM_INFINITY else mem_bytes
            )
            resource.setrlimit(resource.RLIMIT_AS, (capped_mem, capped_mem))
        except (ValueError, OSError) as exc:
            if not is_darwin:
                sys.stderr.write(f"warning: failed setting RLIMIT_AS: {exc}\n")
        try:
            soft_cpu, hard_cpu = resource.getrlimit(resource.RLIMIT_CPU)
            capped_cpu = (
                min(cpu_seconds, hard_cpu)
                if hard_cpu != resource.RLIM_INFINITY
                else cpu_seconds
            )
            resource.setrlimit(resource.RLIMIT_CPU, (capped_cpu, capped_cpu))
        except (ValueError, OSError) as exc:
            sys.stderr.write(f"warning: failed setting RLIMIT_CPU: {exc}\n")

    return _apply


def _rebase_image_path(export_dir: Path, image_path: str) -> str:
    """Rebase a container POSIX path onto the local export directory."""
    normalized = _normalize_image_path(image_path, allow_root=False)
    if normalized is None:
        detail = f"disallowed or invalid container path: {image_path!r}"
        raise ContainerImageError(
            "probe_config_invalid",
            detail,
            failed_stage="inspect_schema",
            stages=build_failed_stages("inspect_schema", detail),
        )
    return str(export_dir / normalized.lstrip("/"))


def _strip_oci_tag(ref_without_digest: str) -> str:
    """Remove an optional ``:tag`` suffix without stripping a registry ``host:port``."""
    last_slash = ref_without_digest.rfind("/")
    last_colon = ref_without_digest.rfind(":")
    if last_colon > last_slash:
        return ref_without_digest[:last_colon]
    return ref_without_digest


def _normalize_docker_repo(ref_without_digest: str) -> str:
    """Normalize an OCI repo name so Docker Hub short names match ``RepoDigests``."""
    repo = _strip_oci_tag(ref_without_digest)
    if "/" not in repo:
        return f"docker.io/library/{repo}"
    first, rest = repo.split("/", 1)
    if "." not in first and ":" not in first and first != "localhost":
        return f"docker.io/{repo}"
    if first in ("docker.io", "index.docker.io", "registry-1.docker.io"):
        if "/" not in rest:
            return f"docker.io/library/{rest}"
        return f"docker.io/{rest}"
    return repo


def resolve_image_digest(
    image_ref: str,
    *,
    registry_auth: RegistryAuth | None = None,
    pull: bool = True,
    timeout_seconds: float | None = None,
) -> str:
    """Pull an unpinned OCI tag and resolve it to an immutable ``<repo>@sha256:...`` ref."""
    validated_ref = validate_inspect_image_ref(image_ref)
    if "@" in validated_ref:
        return validate_pinned_image_ref(validated_ref)

    effective_timeout = (
        timeout_seconds
        if timeout_seconds is not None
        else derive_container_limits().timeout_seconds
    )
    inspect_timeout = min(effective_timeout, 30.0)
    default_stage: InspectionStageId = (
        "resolve_digest" if registry_auth is None else "verify_access"
    )

    def _pull_and_inspect(env: Mapping[str, str] | None = None) -> str:
        if pull:
            pull_rc, pull_out, pull_err, _resolved_platform = (
                _docker_pull_with_platform_fallback(
                    validated_ref,
                    timeout_seconds=effective_timeout,
                    env=env,
                    stage=default_stage,
                    registry_auth=registry_auth,
                )
            )
            if pull_rc != 0:
                raw_detail = (pull_err or pull_out or "").strip()
                code, stage = _classify_registry_failure(
                    raw_detail, default_stage=default_stage
                )
                detail = f"docker pull failed ({pull_rc}): {raw_detail}"
                raise ContainerImageError(
                    code,
                    detail,
                    failed_stage=stage,
                    stages=build_failed_stages(stage, detail),
                )

        rc, stdout, stderr = _run_capped_subprocess(
            ["docker", "image", "inspect", validated_ref],
            timeout_seconds=inspect_timeout,
            max_stdout_bytes=_DEFAULT_MAX_OUTPUT_BYTES,
            label="docker image inspect",
            env=env,
            stage="resolve_digest",
            registry_auth=registry_auth,
        )
        if rc != 0:
            raw_detail = (stderr or stdout or "").strip()
            code, stage = _classify_registry_failure(
                raw_detail, default_stage="resolve_digest"
            )
            detail = f"docker image inspect failed ({rc}): {raw_detail}"
            raise ContainerImageError(
                code,
                detail,
                failed_stage=stage,
                stages=build_failed_stages(stage, detail),
            )
        try:
            inspected = json.loads(stdout)
        except (ValueError, RecursionError) as exc:
            detail = f"docker image inspect returned invalid JSON: {exc}"
            raise ContainerImageError(
                "image_probe_failed",
                detail,
                failed_stage="resolve_digest",
                stages=build_failed_stages("resolve_digest", detail),
            ) from exc
        if (
            not isinstance(inspected, list)
            or len(inspected) != 1
            or not isinstance(inspected[0], dict)
        ):
            detail = "docker image inspect returned unexpected payload shape"
            raise ContainerImageError(
                "image_probe_failed",
                detail,
                failed_stage="resolve_digest",
                stages=build_failed_stages("resolve_digest", detail),
            )

        expected_repo = _normalize_docker_repo(validated_ref)
        repo_digests = inspected[0].get("RepoDigests") or []
        for entry in repo_digests:
            if not isinstance(entry, str) or "@" not in entry:
                continue
            entry_repo, entry_digest = entry.split("@", 1)
            if _normalize_docker_repo(entry_repo) == expected_repo:
                return validate_pinned_image_ref(f"{entry_repo}@{entry_digest}")

        detail = (
            f"resolved RepoDigests {repo_digests!r} do not match repository "
            f"for {validated_ref!r}"
        )
        raise ContainerImageError(
            "image_digest_mismatch",
            detail,
            failed_stage="resolve_digest",
            stages=build_failed_stages("resolve_digest", detail),
        )

    if registry_auth is None:
        return _pull_and_inspect()

    with _ephemeral_docker_config(validated_ref, registry_auth) as cfg_dir:
        auth_env = {**os.environ, "DOCKER_CONFIG": str(cfg_dir)}
        return _pull_and_inspect(env=auth_env)


def verify_docker_image_digest(
    image_ref: str,
    *,
    timeout_seconds: float | None = None,
    env: Mapping[str, str] | None = None,
    registry_auth: RegistryAuth | None = None,
) -> str:
    """Verify via ``docker image inspect`` that a local/pulled image matches its pinned digest."""
    validated_ref = validate_pinned_image_ref(image_ref)
    expected_digest = validated_ref.split("@", 1)[1]
    effective_timeout = (
        timeout_seconds
        if timeout_seconds is not None
        else min(derive_container_limits().timeout_seconds, 30.0)
    )
    cmd = ["docker", "image", "inspect", validated_ref]
    returncode, stdout, stderr = _run_capped_subprocess(
        cmd,
        timeout_seconds=effective_timeout,
        max_stdout_bytes=_DEFAULT_MAX_OUTPUT_BYTES,
        label="docker image inspect",
        env=env,
        stage="resolve_digest",
        registry_auth=registry_auth,
    )

    if returncode != 0:
        raw_detail = (stderr or stdout or "").strip()
        code, stage = _classify_registry_failure(
            raw_detail, default_stage="resolve_digest"
        )
        detail = f"docker image inspect failed ({returncode}): {raw_detail}"
        raise ContainerImageError(
            code,
            detail,
            failed_stage=stage,
            stages=build_failed_stages(stage, detail),
        )
    try:
        inspected = json.loads(stdout)
    except (ValueError, RecursionError) as exc:
        detail = f"docker image inspect returned invalid JSON: {exc}"
        raise ContainerImageError(
            "image_probe_failed",
            detail,
            failed_stage="resolve_digest",
            stages=build_failed_stages("resolve_digest", detail),
        ) from exc
    if (
        not isinstance(inspected, list)
        or len(inspected) != 1
        or not isinstance(inspected[0], dict)
    ):
        detail = "docker image inspect returned unexpected payload shape"
        raise ContainerImageError(
            "image_probe_failed",
            detail,
            failed_stage="resolve_digest",
            stages=build_failed_stages("resolve_digest", detail),
        )

    repo_digests = inspected[0].get("RepoDigests") or []
    for entry in repo_digests:
        if isinstance(entry, str) and entry.endswith(f"@{expected_digest}"):
            return entry
    detail = f"resolved RepoDigests {repo_digests!r} do not match pinned digest {expected_digest}"
    raise ContainerImageError(
        "image_digest_mismatch",
        detail,
        failed_stage="resolve_digest",
        stages=build_failed_stages("resolve_digest", detail),
    )


def _raise_structured_probe_errors(payload: Mapping[str, Any]) -> None:
    """Raise a structured ``ContainerImageError`` when in-container introspection reported errors."""
    raw_items = payload.get("error_items")
    if isinstance(raw_items, list) and raw_items:
        parsed_items: list[ProbeErrorItem] = []
        for entry in raw_items:
            if isinstance(entry, Mapping):
                try:
                    parsed_items.append(ProbeErrorItem.model_validate(entry))
                except Exception:
                    pass
        if parsed_items:
            first = parsed_items[0]
            joined = "; ".join(item.detail for item in parsed_items)
            detail = f"container inspection reported errors: {joined}"
            raise ContainerImageError(
                first.code,
                detail,
                failed_stage=first.stage,
                stages=build_failed_stages(first.stage, detail),
            )
    raw_errors = payload.get("errors")
    if isinstance(raw_errors, list) and raw_errors:
        joined = "; ".join(str(e) for e in raw_errors)
        lowered = joined.lower()
        code = (
            "network_refused"
            if any(pat in lowered for pat in _NETWORK_REFUSED_PATTERNS)
            else "image_probe_failed"
        )
        detail = f"container inspection reported errors: {joined}"
        raise ContainerImageError(
            code,
            detail,
            failed_stage="inspect_schema",
            stages=build_failed_stages("inspect_schema", detail),
        )


class ImageProbeRunner(Protocol):
    def probe(
        self, image_ref: str, runtime: str | ContainerRuntime
    ) -> ImageProbeOutput: ...


@dataclass(frozen=True)
class _ExportPlan:
    cp_targets: list[tuple[str, str]]
    copy_dirs: tuple[str, ...]
    search_roots: list[str]
    explicit_allow: frozenset[str]
    explicit_db: frozenset[str]


class _ExportProbeRunnerBase:
    """Shared export-planning and post-export sandboxed introspection base for Docker & OCI runners."""

    def __init__(
        self,
        *,
        db_path: str | None = None,
        ddl_path: str | None = None,
        openapi_path: str | None = None,
        mcp_tools_path: str | None = None,
        registry_auth: RegistryAuth | None = None,
        timeout_seconds: float | None = None,
        memory_mb: int | None = None,
        cpus: float | None = None,
        pids_limit: int | None = None,
        max_output_bytes: int = _DEFAULT_MAX_OUTPUT_BYTES,
        max_export_db_bytes: int = _MAX_EXPORT_DB_FILE_BYTES,
        max_export_text_bytes: int = _MAX_EXPORT_TEXT_FILE_BYTES,
        max_export_total_bytes: int = _MAX_EXPORT_TOTAL_BYTES,
        max_export_files: int = _MAX_EXPORT_FILES,
        skip_schema: bool = False,
        skip_openapi: bool = False,
        skip_mcp: bool = False,
    ) -> None:
        self.db_path = db_path
        self.ddl_path = ddl_path
        self.openapi_path = openapi_path
        self.mcp_tools_path = mcp_tools_path
        self.registry_auth = registry_auth
        self.limits = derive_container_limits(
            memory_mb=memory_mb,
            cpus=cpus,
            pids_limit=pids_limit,
            timeout_seconds=timeout_seconds,
        )
        self.timeout_seconds = self.limits.timeout_seconds
        self.max_output_bytes = max_output_bytes
        self.max_export_db_bytes = max_export_db_bytes
        self.max_export_text_bytes = max_export_text_bytes
        self.max_export_total_bytes = max_export_total_bytes
        self.max_export_files = max_export_files
        self.skip_schema = skip_schema
        self.skip_openapi = skip_openapi
        self.skip_mcp = skip_mcp

    def _compute_export_plan(self, working_dir: str | None) -> _ExportPlan:
        """Compute deduplicated directory export roots, ``docker cp`` targets, and explicit paths."""
        search_roots: list[str] = []
        if working_dir and working_dir not in search_roots:
            search_roots.append(working_dir)
        for root in ddl_introspect.DEFAULT_CONTAINER_SEARCH_ROOTS:
            normalized = _normalize_image_path(root, allow_root=False)
            if normalized and normalized not in search_roots:
                search_roots.append(normalized)

        explicit_allow: set[str] = set()
        explicit_db: set[str] = set()
        explicit_dir_roots: list[str] = []
        explicit_root_files: list[str] = []

        for raw_path, is_db_flag in (
            (self.db_path, True),
            (self.ddl_path, False),
            (self.openapi_path, False),
            (self.mcp_tools_path, False),
        ):
            if not raw_path:
                continue
            normalized = _normalize_image_path(raw_path, allow_root=False)
            if normalized is None:
                detail = f"disallowed or invalid explicit container path: {raw_path!r}"
                raise ContainerImageError(
                    "image_export_failed",
                    detail,
                    failed_stage="inspect_schema",
                    stages=build_failed_stages("inspect_schema", detail),
                )
            explicit_allow.add(normalized)
            if is_db_flag:
                explicit_db.add(normalized)
            parent = str(PurePosixPath(normalized).parent)
            if parent == "/":
                if normalized not in explicit_root_files:
                    explicit_root_files.append(normalized)
            elif not _is_denylisted_image_path(parent):
                if parent not in explicit_dir_roots:
                    explicit_dir_roots.append(parent)
            else:
                detail = f"explicit path targets denylisted directory: {raw_path!r}"
                raise ContainerImageError(
                    "image_export_failed",
                    detail,
                    failed_stage="inspect_schema",
                    stages=build_failed_stages("inspect_schema", detail),
                )

        # Deduplicate directory copy targets: skip a root if a shallower ancestor is already copied.
        all_dir_roots: list[str] = []
        for root in [*search_roots, *explicit_dir_roots]:
            if root not in all_dir_roots:
                all_dir_roots.append(root)

        def _is_covered_by_ancestor(candidate: str, chosen: Sequence[str]) -> bool:
            return any(
                candidate == existing or candidate.startswith(existing + "/")
                for existing in chosen
            )

        sorted_by_depth = sorted(
            all_dir_roots, key=lambda r: (len(PurePosixPath(r).parts), r)
        )
        copy_dirs: list[str] = []
        for root in sorted_by_depth:
            if not _is_covered_by_ancestor(root, copy_dirs):
                copy_dirs.append(root)

        # Copy each directory WITHOUT trailing "/." so symlinked directories (e.g.
        # /data -> /var/lib/postgresql/data) emit a SYMTYPE tar entry that is skipped
        # instead of dereferencing into denylisted database data folders.
        cp_targets: list[tuple[str, str]] = [
            (d, str(PurePosixPath(d).parent)) for d in copy_dirs
        ]
        for root_file in explicit_root_files:
            cp_targets.append((root_file, "/"))

        return _ExportPlan(
            cp_targets=cp_targets,
            copy_dirs=tuple(copy_dirs),
            search_roots=search_roots,
            explicit_allow=frozenset(explicit_allow),
            explicit_db=frozenset(explicit_db),
        )

    def _build_export_plan(
        self, working_dir: str | None
    ) -> tuple[list[tuple[str, str]], list[str], frozenset[str], frozenset[str]]:
        """Compute deduplicated ``docker cp`` targets and ordered search roots."""
        plan = self._compute_export_plan(working_dir)
        return (
            plan.cp_targets,
            plan.search_roots,
            plan.explicit_allow,
            plan.explicit_db,
        )

    def _introspect_exported_dir(
        self,
        export_dir: Path,
        *,
        runtime_token: str,
        search_roots: Sequence[str],
        label_runtime: str | None,
        probe_source: ProbeSource,
        resolved_digest: str,
        deadline: float,
        image_config: Mapping[str, Any] | None = None,
    ) -> ImageProbeOutput:
        """Run sandboxed stdlib introspection against exported container files."""
        rebased_config: dict[str, Any] = {
            "runtime": runtime_token,
            "search_roots": [
                _rebase_image_path(export_dir, root) for root in search_roots
            ],
        }
        if label_runtime:
            rebased_config["label_runtime"] = label_runtime
        if self.db_path:
            rebased_config["db_path"] = _rebase_image_path(export_dir, self.db_path)
        if self.ddl_path:
            rebased_config["ddl_path"] = _rebase_image_path(export_dir, self.ddl_path)
        if self.openapi_path:
            rebased_config["openapi_path"] = _rebase_image_path(
                export_dir, self.openapi_path
            )
        if self.mcp_tools_path:
            rebased_config["mcp_tools_path"] = _rebase_image_path(
                export_dir, self.mcp_tools_path
            )
        if self.skip_schema:
            rebased_config["skip_schema"] = True
        if self.skip_openapi:
            rebased_config["skip_openapi"] = True
        if self.skip_mcp:
            rebased_config["skip_mcp"] = True

        parse_timeout = max(5.0, deadline - time.monotonic())
        returncode, stdout, stderr = _run_capped_subprocess(
            [
                sys.executable,
                "-I",
                "-c",
                _INTROSPECT_SOURCE,
                json.dumps(rebased_config),
            ],
            timeout_seconds=parse_timeout,
            max_stdout_bytes=self.max_output_bytes,
            label="sandboxed schema introspection",
            env={},
            cwd=export_dir,
            preexec_fn=_make_child_rlimit_preexec(self.limits.memory_mb, parse_timeout),
            stage="inspect_schema",
            registry_auth=self.registry_auth,
        )

        parsed_payload: dict[str, Any] | None = None
        if stdout.strip():
            try:
                loaded = json.loads(stdout)
                if isinstance(loaded, dict):
                    parsed_payload = loaded
            except (ValueError, RecursionError):
                parsed_payload = None

        if parsed_payload is not None and (
            parsed_payload.get("error_items") or parsed_payload.get("errors")
        ):
            rewritten_payload = dict(parsed_payload)
            if isinstance(parsed_payload.get("errors"), list):
                rewritten_payload["errors"] = [
                    _rewrite_export_paths(str(err), export_dir)
                    for err in parsed_payload["errors"]
                ]
            if isinstance(parsed_payload.get("error_items"), list):
                rewritten_items: list[Any] = []
                for item in parsed_payload["error_items"]:
                    if isinstance(item, Mapping):
                        updated = dict(item)
                        if "detail" in updated:
                            updated["detail"] = _rewrite_export_paths(
                                str(updated["detail"]), export_dir
                            )
                        rewritten_items.append(updated)
                    else:
                        rewritten_items.append(item)
                rewritten_payload["error_items"] = rewritten_items
            _raise_structured_probe_errors(rewritten_payload)

        if returncode != 0:
            raw_detail = _rewrite_export_paths(
                (stderr or stdout or "").strip(), export_dir
            )
            detail = (
                f"sandboxed schema introspection failed ({returncode}): {raw_detail}"
            )
            raise ContainerImageError(
                "image_probe_failed",
                detail,
                failed_stage="inspect_schema",
                stages=build_failed_stages("inspect_schema", detail),
            )

        if parsed_payload is None:
            detail = "container inspection did not emit a valid JSON object"
            raise ContainerImageError(
                "image_probe_failed",
                detail,
                failed_stage="inspect_schema",
                stages=build_failed_stages("inspect_schema", detail),
            )

        try:
            tables, row_counts = _raw_tables_to_source_tables(
                parsed_payload.get("tables") or (),
                parsed_payload.get("relationships") or (),
            )
            raw_engine = parsed_payload.get("detected_engine")
            detected_engine: Literal["sqlite", "postgres", "mysql", "sql"] | None = (
                raw_engine
                if raw_engine in ("sqlite", "postgres", "mysql", "sql")
                else None
            )
            raw_schema_src = parsed_payload.get("detected_schema_source")
            raw_openapi_src = parsed_payload.get("detected_openapi_source")
            raw_mcp_src = parsed_payload.get("detected_mcp_source")
            runtime_info = _load_exported_runtime_info(export_dir, search_roots)
            exported_files = _list_exported_files(export_dir)
            sanitized_image_cfg = (
                _sanitize_image_config(image_config)
                if isinstance(image_config, Mapping)
                else None
            )
            return ImageProbeOutput(
                tables=tables,
                table_row_counts=row_counts,
                schema_sql=str(parsed_payload.get("schema_sql") or ""),
                openapi_spec=parsed_payload.get("openapi_spec"),
                mcp_tools=parsed_payload.get("mcp_tools"),
                declared_runtime=parsed_payload.get("declared_runtime"),
                detected_engine=detected_engine,
                detected_schema_source=(
                    _rewrite_export_paths(str(raw_schema_src), export_dir)
                    if raw_schema_src
                    else None
                ),
                detected_openapi_source=(
                    _rewrite_export_paths(str(raw_openapi_src), export_dir)
                    if raw_openapi_src
                    else None
                ),
                detected_mcp_source=(
                    _rewrite_export_paths(str(raw_mcp_src), export_dir)
                    if raw_mcp_src
                    else None
                ),
                probe_source=probe_source,
                resolved_image_digest=resolved_digest,
                image_config=sanitized_image_cfg,
                runtime_info=runtime_info,
                exported_files=exported_files,
            )
        except Exception as exc:
            detail = _rewrite_export_paths(
                f"container inspection output failed schema validation: {exc}",
                export_dir,
            )
            raise ContainerImageError(
                "image_probe_failed",
                detail,
                failed_stage="inspect_schema",
                stages=build_failed_stages("inspect_schema", detail),
            ) from exc


class DockerImageProbeRunner(_ExportProbeRunnerBase):
    """Probe runner that exports allowlisted files via ``docker create`` + ``docker cp`` without ever starting the image."""

    def __init__(
        self,
        *,
        db_path: str | None = None,
        ddl_path: str | None = None,
        openapi_path: str | None = None,
        mcp_tools_path: str | None = None,
        registry_auth: RegistryAuth | None = None,
        pull: bool = True,
        timeout_seconds: float | None = None,
        memory_mb: int | None = None,
        cpus: float | None = None,
        pids_limit: int | None = None,
        max_output_bytes: int = _DEFAULT_MAX_OUTPUT_BYTES,
        max_export_db_bytes: int = _MAX_EXPORT_DB_FILE_BYTES,
        max_export_text_bytes: int = _MAX_EXPORT_TEXT_FILE_BYTES,
        max_export_total_bytes: int = _MAX_EXPORT_TOTAL_BYTES,
        max_export_files: int = _MAX_EXPORT_FILES,
        skip_schema: bool = False,
        skip_openapi: bool = False,
        skip_mcp: bool = False,
    ) -> None:
        super().__init__(
            db_path=db_path,
            ddl_path=ddl_path,
            openapi_path=openapi_path,
            mcp_tools_path=mcp_tools_path,
            registry_auth=registry_auth,
            timeout_seconds=timeout_seconds,
            memory_mb=memory_mb,
            cpus=cpus,
            pids_limit=pids_limit,
            max_output_bytes=max_output_bytes,
            max_export_db_bytes=max_export_db_bytes,
            max_export_text_bytes=max_export_text_bytes,
            max_export_total_bytes=max_export_total_bytes,
            max_export_files=max_export_files,
            skip_schema=skip_schema,
            skip_openapi=skip_openapi,
            skip_mcp=skip_mcp,
        )
        self.pull = pull
        self._last_image_config: dict[str, Any] | None = None

    def _run_docker_pull(
        self, validated_ref: str, *, env: Mapping[str, str] | None = None
    ) -> str | None:
        default_stage: InspectionStageId = (
            "resolve_digest" if self.registry_auth is None else "verify_access"
        )
        pull_rc, pull_out, pull_err, resolved_platform = (
            _docker_pull_with_platform_fallback(
                validated_ref,
                timeout_seconds=self.timeout_seconds,
                env=env,
                stage=default_stage,
                registry_auth=self.registry_auth,
            )
        )
        if pull_rc != 0:
            raw_detail = (pull_err or pull_out or "").strip()
            code, stage = _classify_registry_failure(
                raw_detail, default_stage=default_stage
            )
            detail = f"docker pull failed ({pull_rc}): {raw_detail}"
            raise ContainerImageError(
                code,
                detail,
                failed_stage=stage,
                stages=build_failed_stages(stage, detail),
            )
        return resolved_platform

    def _pull_and_verify_digest(self, validated_ref: str) -> tuple[str, str | None]:
        inspect_timeout = min(self.timeout_seconds, 30.0)
        resolved_platform: str | None = None
        if self.registry_auth is None:
            if self.pull:
                resolved_platform = self._run_docker_pull(validated_ref)
            digest = verify_docker_image_digest(
                validated_ref, timeout_seconds=inspect_timeout
            )
            return digest, resolved_platform

        with _ephemeral_docker_config(validated_ref, self.registry_auth) as cfg_dir:
            auth_env = {**os.environ, "DOCKER_CONFIG": str(cfg_dir)}
            if self.pull:
                resolved_platform = self._run_docker_pull(validated_ref, env=auth_env)
            digest = verify_docker_image_digest(
                validated_ref,
                timeout_seconds=inspect_timeout,
                env=auth_env,
                registry_auth=self.registry_auth,
            )
            return digest, resolved_platform

    def _inspect_image_config(
        self, validated_ref: str
    ) -> tuple[str | None, str | None]:
        """Read ``Config.WorkingDir`` and ``Config.Labels`` from image metadata."""
        inspect_timeout = min(self.timeout_seconds, 30.0)
        rc, stdout, stderr = _run_capped_subprocess(
            [
                "docker",
                "image",
                "inspect",
                "--format",
                "{{json .Config}}",
                validated_ref,
            ],
            timeout_seconds=inspect_timeout,
            max_stdout_bytes=_DEFAULT_MAX_OUTPUT_BYTES,
            label="docker image inspect config",
            stage="inspect_schema",
            registry_auth=self.registry_auth,
        )
        if rc != 0:
            raw_detail = (stderr or stdout or "").strip()
            detail = f"docker image inspect config failed ({rc}): {raw_detail}"
            raise ContainerImageError(
                "image_export_failed",
                detail,
                failed_stage="inspect_schema",
                stages=build_failed_stages("inspect_schema", detail),
            )
        try:
            cfg = json.loads(stdout.strip() or "{}")
        except (ValueError, RecursionError) as exc:
            detail = f"docker image inspect config returned invalid JSON: {exc}"
            raise ContainerImageError(
                "image_export_failed",
                detail,
                failed_stage="inspect_schema",
                stages=build_failed_stages("inspect_schema", detail),
            ) from exc
        if not isinstance(cfg, dict):
            detail = "docker image inspect config returned unexpected payload shape"
            raise ContainerImageError(
                "image_export_failed",
                detail,
                failed_stage="inspect_schema",
                stages=build_failed_stages("inspect_schema", detail),
            )
        working_dir = _normalize_image_path(cfg.get("WorkingDir"), allow_root=False)
        labels = cfg.get("Labels")
        label_runtime: str | None = None
        if isinstance(labels, Mapping):
            raw_rt = labels.get(_RUNTIME_LABEL_KEY)
            if isinstance(raw_rt, str) and raw_rt.strip():
                label_runtime = raw_rt.strip()
        self._last_image_config = _sanitize_image_config(cfg)
        return working_dir, label_runtime

    def _copy_target_into_export(
        self,
        container_name: str,
        cp_source: str,
        image_root: str,
        export_dir: Path,
        *,
        extra_allow: frozenset[str],
        extra_db: frozenset[str],
        budget: _ExportBudget,
        deadline: float,
    ) -> None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            detail = f"container export timed out after {self.timeout_seconds}s"
            raise ContainerImageError(
                "inspection_timeout",
                detail,
                retryable=True,
                failed_stage="inspect_schema",
                stages=build_failed_stages("inspect_schema", detail),
            )

        cmd = ["docker", "cp", f"{container_name}:{cp_source}", "-"]
        try:
            proc = subprocess.Popen(  # nosec B603 - strict list-args only
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except FileNotFoundError as exc:
            detail = "docker CLI is not available on PATH"
            raise ContainerImageError(
                "image_probe_failed",
                detail,
                failed_stage="inspect_schema",
                stages=build_failed_stages("inspect_schema", detail),
            ) from exc

        stderr_buf = bytearray()
        timed_out = threading.Event()

        def _drain_stderr(stream: IO[bytes] | None) -> None:
            if stream is None:
                return
            try:
                while True:
                    chunk = stream.read(_READ_CHUNK_BYTES)
                    if not chunk:
                        break
                    rem = _MAX_STDERR_BYTES - len(stderr_buf)
                    if rem > 0:
                        stderr_buf.extend(chunk[:rem])
            finally:
                stream.close()

        def _on_timeout() -> None:
            timed_out.set()
            try:
                proc.kill()
            except OSError:
                pass

        t_err = threading.Thread(target=_drain_stderr, args=(proc.stderr,), daemon=True)
        t_err.start()
        timer = threading.Timer(remaining, _on_timeout)
        timer.daemon = True
        timer.start()

        tar_error: Exception | None = None
        extracted_count = 0
        try:
            if proc.stdout is not None:
                try:
                    extracted_paths = _extract_allowlisted(
                        proc.stdout,
                        export_dir,
                        image_root=image_root,
                        extra_allow_image_paths=extra_allow,
                        extra_db_image_paths=extra_db,
                        budget=budget,
                        max_db_file_bytes=self.max_export_db_bytes,
                        max_text_file_bytes=self.max_export_text_bytes,
                        max_total_bytes=self.max_export_total_bytes,
                        max_files=self.max_export_files,
                    )
                    extracted_count = len(extracted_paths)
                except ContainerImageError:
                    proc.kill()
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        pass
                    raise
                except (tarfile.TarError, OSError) as exc:
                    tar_error = exc
                finally:
                    proc.stdout.close()
            try:
                returncode = proc.wait(timeout=max(1.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                timed_out.set()
                proc.kill()
                proc.wait()
                returncode = -1
        finally:
            timer.cancel()
            t_err.join(timeout=2.0)

        if timed_out.is_set():
            detail = f"docker cp export timed out after {self.timeout_seconds}s"
            raise ContainerImageError(
                "inspection_timeout",
                detail,
                retryable=True,
                failed_stage="inspect_schema",
                stages=build_failed_stages("inspect_schema", detail),
            )

        err_text = _rewrite_export_paths(
            _scrub_secret(
                stderr_buf.decode("utf-8", errors="replace").strip(),
                self.registry_auth,
            ),
            export_dir,
        )
        if returncode != 0:
            lowered = err_text.lower()
            if extracted_count == 0 and any(
                pat in lowered for pat in _CP_NOT_FOUND_PATTERNS
            ):
                return
            detail = f"docker cp failed ({returncode}): {err_text}"
            raise ContainerImageError(
                "image_export_failed",
                detail,
                failed_stage="inspect_schema",
                stages=build_failed_stages("inspect_schema", detail),
            )
        if tar_error is not None:
            safe_err = _rewrite_export_paths(str(tar_error), export_dir)
            detail = f"failed reading exported container tar stream: {safe_err}"
            raise ContainerImageError(
                "image_export_failed",
                detail,
                failed_stage="inspect_schema",
                stages=build_failed_stages("inspect_schema", detail),
            )

    def probe(
        self, image_ref: str, runtime: str | ContainerRuntime
    ) -> ImageProbeOutput:
        validated_ref = validate_pinned_image_ref(image_ref)
        requested_runtime = validate_inspect_runtime(runtime)
        runtime_token = (
            requested_runtime.value if requested_runtime is not None else AUTO_RUNTIME
        )

        self._last_image_config = None
        resolved_digest, resolved_platform = self._pull_and_verify_digest(validated_ref)
        working_dir, label_runtime = self._inspect_image_config(validated_ref)
        cp_targets, search_roots, explicit_allow, explicit_db = self._build_export_plan(
            working_dir
        )

        container_name = f"alk-inspect-{uuid.uuid4().hex[:16]}"
        deadline = time.monotonic() + self.timeout_seconds

        with tempfile.TemporaryDirectory(prefix="alk-export-") as tmp_dir:
            export_dir = Path(tmp_dir)
            try:
                create_timeout = max(1.0, deadline - time.monotonic())
                create_cmd = ["docker", "create"]
                if resolved_platform:
                    create_cmd.extend(["--platform", resolved_platform])
                create_cmd.extend(
                    [
                        "--network=none",
                        "--entrypoint",
                        "/alk-never-runs",
                        "--name",
                        container_name,
                        validated_ref,
                    ]
                )
                create_rc, create_out, create_err = _run_capped_subprocess(
                    create_cmd,
                    timeout_seconds=create_timeout,
                    max_stdout_bytes=_DEFAULT_MAX_OUTPUT_BYTES,
                    label="docker create",
                    stage="inspect_schema",
                    registry_auth=self.registry_auth,
                )
                if create_rc != 0:
                    raw_detail = (create_err or create_out or "").strip()
                    detail = f"docker create failed ({create_rc}): {raw_detail}"
                    raise ContainerImageError(
                        "image_export_failed",
                        detail,
                        failed_stage="inspect_schema",
                        stages=build_failed_stages("inspect_schema", detail),
                    )

                budget = _ExportBudget()
                for cp_source, image_root in cp_targets:
                    self._copy_target_into_export(
                        container_name,
                        cp_source,
                        image_root,
                        export_dir,
                        extra_allow=explicit_allow,
                        extra_db=explicit_db,
                        budget=budget,
                        deadline=deadline,
                    )
            finally:
                _force_remove_container(container_name)

            return self._introspect_exported_dir(
                export_dir,
                runtime_token=runtime_token,
                search_roots=search_roots,
                label_runtime=label_runtime,
                probe_source="docker",
                resolved_digest=resolved_digest,
                deadline=deadline,
                image_config=self._last_image_config,
            )


class OciRegistryProbeRunner(_ExportProbeRunnerBase):
    """Daemonless probe runner that pulls OCI manifests/layers over HTTPS directly into allowlisted extraction."""

    def __init__(
        self,
        *,
        db_path: str | None = None,
        ddl_path: str | None = None,
        openapi_path: str | None = None,
        mcp_tools_path: str | None = None,
        registry_auth: RegistryAuth | None = None,
        deadline_seconds: float | None = None,
        timeout_seconds: float | None = None,
        memory_mb: int | None = None,
        cpus: float | None = None,
        pids_limit: int | None = None,
        max_output_bytes: int = _DEFAULT_MAX_OUTPUT_BYTES,
        max_export_db_bytes: int = _MAX_EXPORT_DB_FILE_BYTES,
        max_export_text_bytes: int = _MAX_EXPORT_TEXT_FILE_BYTES,
        max_export_total_bytes: int = _MAX_EXPORT_TOTAL_BYTES,
        max_export_files: int = _MAX_EXPORT_FILES,
        max_manifest_bytes: int = MAX_MANIFEST_BYTES,
        max_layers: int = MAX_LAYERS,
        max_compressed_bytes: int = MAX_COMPRESSED_BYTES,
        max_scanned_entries: int = _OCI_MAX_SCANNED_ENTRIES,
        max_scanned_bytes: int = _OCI_MAX_SCANNED_BYTES,
        ssl_context: ssl.SSLContext | None = None,
        connector: Callable[..., socket.socket] | None = None,
        skip_schema: bool = False,
        skip_openapi: bool = False,
        skip_mcp: bool = False,
    ) -> None:
        effective_deadline = (
            deadline_seconds
            if deadline_seconds is not None
            else (
                timeout_seconds
                if timeout_seconds is not None
                else DEFAULT_OCI_DEADLINE_SECONDS
            )
        )
        super().__init__(
            db_path=db_path,
            ddl_path=ddl_path,
            openapi_path=openapi_path,
            mcp_tools_path=mcp_tools_path,
            registry_auth=registry_auth,
            timeout_seconds=effective_deadline,
            memory_mb=memory_mb,
            cpus=cpus,
            pids_limit=pids_limit,
            max_output_bytes=max_output_bytes,
            max_export_db_bytes=max_export_db_bytes,
            max_export_text_bytes=max_export_text_bytes,
            max_export_total_bytes=max_export_total_bytes,
            max_export_files=max_export_files,
            skip_schema=skip_schema,
            skip_openapi=skip_openapi,
            skip_mcp=skip_mcp,
        )
        self.max_manifest_bytes = max_manifest_bytes
        self.max_layers = max_layers
        self.max_compressed_bytes = max_compressed_bytes
        self.max_scanned_entries = max_scanned_entries
        self.max_scanned_bytes = max_scanned_bytes
        self.ssl_context = ssl_context
        self.connector = connector

    def probe(
        self, image_ref: str, runtime: str | ContainerRuntime
    ) -> ImageProbeOutput:
        validated_ref = validate_inspect_image_ref(image_ref)
        requested_runtime = validate_inspect_runtime(runtime)
        runtime_token = (
            requested_runtime.value if requested_runtime is not None else AUTO_RUNTIME
        )

        deadline = time.monotonic() + self.timeout_seconds
        client = OciRegistryClient(
            registry_auth=self.registry_auth,
            deadline=deadline,
            max_manifest_bytes=self.max_manifest_bytes,
            max_layers=self.max_layers,
            max_compressed_bytes=self.max_compressed_bytes,
            ssl_context=self.ssl_context,
            connector=self.connector,
        )
        resolved = client.resolve_image(validated_ref)
        working_dir = _normalize_image_path(resolved.working_dir_raw, allow_root=False)
        raw_label_runtime = resolved.labels.get(_RUNTIME_LABEL_KEY)
        label_runtime = (
            raw_label_runtime.strip()
            if isinstance(raw_label_runtime, str) and raw_label_runtime.strip()
            else None
        )
        plan = self._compute_export_plan(working_dir)

        with tempfile.TemporaryDirectory(prefix="alk-oci-export-") as tmp_dir:
            export_dir = Path(tmp_dir)
            budget = _ExportBudget()

            def _extract_layer(tar_stream: IO[bytes]) -> None:
                _extract_allowlisted(
                    tar_stream,
                    export_dir,
                    image_root="/",
                    extra_allow_image_paths=plan.explicit_allow,
                    extra_db_image_paths=plan.explicit_db,
                    allowed_dir_prefixes=plan.copy_dirs,
                    apply_whiteouts=True,
                    budget=budget,
                    max_db_file_bytes=self.max_export_db_bytes,
                    max_text_file_bytes=self.max_export_text_bytes,
                    max_total_bytes=self.max_export_total_bytes,
                    max_files=self.max_export_files,
                    max_scanned_entries=self.max_scanned_entries,
                    max_scanned_bytes=self.max_scanned_bytes,
                )

            for layer in resolved.layers:
                client.stream_layer(resolved, layer, _extract_layer)

            return self._introspect_exported_dir(
                export_dir,
                runtime_token=runtime_token,
                search_roots=plan.search_roots,
                label_runtime=label_runtime,
                probe_source="oci_registry",
                resolved_digest=resolved.pinned_ref,
                deadline=deadline,
            )


class LocalFixtureProbeRunner:
    """Injectable probe runner backed by local SQLite/DDL/OpenAPI/MCP fixture files."""

    def __init__(
        self,
        *,
        sqlite_path: Path | None = None,
        ddl_path: Path | Sequence[Path] | None = None,
        ddl_sql: str | None = None,
        row_counts: Mapping[str, int] | None = None,
        openapi_spec: Mapping[str, Any] | None = None,
        mcp_tools: Sequence[Mapping[str, Any]] | None = None,
        schema_sql: str = "",
        declared_runtime: str | None = None,
        image_config: Mapping[str, Any] | None = None,
        runtime_info: Mapping[str, Any] | None = None,
        exported_files: Sequence[str] | None = None,
    ) -> None:
        self.sqlite_path = Path(sqlite_path) if sqlite_path is not None else None
        if ddl_path is None:
            self.ddl_path: Path | list[Path] | None = None
        elif isinstance(ddl_path, (str, Path)):
            self.ddl_path = Path(ddl_path)
        else:
            self.ddl_path = [Path(p) for p in ddl_path]
        self.ddl_sql = ddl_sql
        self.row_counts = dict(row_counts) if row_counts is not None else None
        self.openapi_spec = dict(openapi_spec) if openapi_spec is not None else None
        self.mcp_tools = (
            [dict(item) for item in mcp_tools] if mcp_tools is not None else None
        )
        self.schema_sql = schema_sql
        self.declared_runtime = declared_runtime
        self.image_config = (
            _sanitize_image_config(image_config)
            if isinstance(image_config, Mapping)
            else None
        )
        self.runtime_info = (
            dict(strip_example_values(dict(runtime_info)))
            if isinstance(runtime_info, Mapping)
            else None
        )
        self.exported_files = (
            [str(p) for p in exported_files] if exported_files is not None else []
        )

    def probe(
        self, image_ref: str, runtime: str | ContainerRuntime
    ) -> ImageProbeOutput:
        validate_pinned_image_ref(image_ref)
        validate_inspect_runtime(runtime)
        tables: list[SourceTable] = []
        row_counts: dict[str, int] = {}
        schema_sql = self.schema_sql
        detected_engine: Literal["sqlite", "postgres", "mysql", "sql"] | None = None
        detected_schema_source: str | None = None
        if self.sqlite_path is not None:
            tables, row_counts, schema_sql = extract_sqlite_schema(self.sqlite_path)
            detected_engine = "sqlite"
            detected_schema_source = str(self.sqlite_path)
        elif self.ddl_path is not None or self.ddl_sql is not None:
            tables, row_counts, schema_sql = extract_ddl_schema(
                ddl_path=self.ddl_path,
                ddl_sql=self.ddl_sql,
                explicit_row_counts=self.row_counts,
            )
            raw_sql = self.ddl_sql or ""
            if self.ddl_path is not None:
                paths = (
                    [self.ddl_path]
                    if isinstance(self.ddl_path, Path)
                    else list(self.ddl_path)
                )
                chunks: list[str] = []
                for p in paths:
                    if p.is_dir():
                        for sub in ddl_introspect.discover_ddl_files([p]):
                            chunks.append(sub.read_text(encoding="utf-8"))
                    elif p.is_file():
                        chunks.append(p.read_text(encoding="utf-8"))
                raw_sql = "\n".join(chunks)
                if paths:
                    detected_schema_source = str(paths[0])
            inferred = sqlite_introspect._detect_ddl_engine(raw_sql)
            detected_engine = (
                inferred if inferred in ("mysql", "postgres", "sql") else "sql"
            )
        return ImageProbeOutput(
            tables=tables,
            table_row_counts=row_counts,
            schema_sql=schema_sql,
            openapi_spec=self.openapi_spec,
            mcp_tools=self.mcp_tools,
            declared_runtime=self.declared_runtime,
            detected_engine=detected_engine,
            detected_schema_source=detected_schema_source,
            detected_openapi_source=(
                "openapi" if self.openapi_spec is not None else None
            ),
            detected_mcp_source="mcp_tools" if self.mcp_tools is not None else None,
            probe_source="fixture",
            resolved_image_digest=None,
            image_config=self.image_config,
            runtime_info=self.runtime_info,
            exported_files=list(self.exported_files),
        )


def _check_surface_artifacts(
    runtime: ContainerRuntime, output: ImageProbeOutput
) -> None:
    """Verify the selected runtime's API surface artifact is present."""
    if runtime.surface == "rest":
        if output.openapi_spec is None and not output.tools:
            hint = (
                "found MCP tools without a REST OpenAPI spec"
                if output.mcp_tools
                else "no REST OpenAPI/Swagger specification (openapi.json/yaml or swagger.json/yaml) found"
            )
            detail = (
                f"runtime {runtime.value!r} mismatch ({hint}); "
                f"supported: {SUPPORTED_RUNTIMES_TEXT}"
            )
            raise ContainerImageError(
                "runtime_unsupported",
                detail,
                failed_stage="detect_runtime",
                stages=build_failed_stages("detect_runtime", detail),
            )
    elif runtime.surface == "mcp":
        if output.mcp_tools is None and not output.tools:
            hint = (
                "found REST OpenAPI spec without MCP tools (use a *_rest runtime or 'auto')"
                if output.openapi_spec is not None
                else "no MCP tool specification (mcp_tools.json) found"
            )
            detail = (
                f"runtime {runtime.value!r} mismatch ({hint}); "
                f"supported: {SUPPORTED_RUNTIMES_TEXT}"
            )
            raise ContainerImageError(
                "runtime_unsupported",
                detail,
                failed_stage="detect_runtime",
                stages=build_failed_stages("detect_runtime", detail),
            )


def _check_engine_artifacts(
    runtime: ContainerRuntime, output: ImageProbeOutput
) -> None:
    """Verify discovered database engine does not contradict ``runtime.source_engine``."""
    detected = output.detected_engine
    if detected is None:
        return
    expected = runtime.source_engine
    if expected == "sqlite" and detected != "sqlite":
        detail = f"runtime {runtime.value!r} expects SQLite schema, but discovered {detected} DDL"
        raise ContainerImageError(
            "runtime_unsupported",
            detail,
            failed_stage="detect_runtime",
            stages=build_failed_stages("detect_runtime", detail),
        )
    if expected in ("postgres", "mysql") and detected == "sqlite":
        detail = f"runtime {runtime.value!r} expects {expected} DDL, but discovered a SQLite database"
        raise ContainerImageError(
            "runtime_unsupported",
            detail,
            failed_stage="detect_runtime",
            stages=build_failed_stages("detect_runtime", detail),
        )
    if expected == "postgres" and detected == "mysql":
        detail = f"runtime {runtime.value!r} expects postgres DDL, but discovered MySQL-dialect DDL"
        raise ContainerImageError(
            "runtime_unsupported",
            detail,
            failed_stage="detect_runtime",
            stages=build_failed_stages("detect_runtime", detail),
        )
    if expected == "mysql" and detected == "postgres":
        detail = f"runtime {runtime.value!r} expects mysql DDL, but discovered Postgres-specific DDL"
        raise ContainerImageError(
            "runtime_unsupported",
            detail,
            failed_stage="detect_runtime",
            stages=build_failed_stages("detect_runtime", detail),
        )


def _resolve_and_verify_runtime(
    requested_runtime: ContainerRuntime | None,
    output: ImageProbeOutput,
) -> tuple[ContainerRuntime, str]:
    """Resolve ``auto`` or verify an explicit runtime against discovered artifacts."""
    if requested_runtime is not None:
        if output.declared_runtime is not None and (
            output.declared_runtime.strip() != requested_runtime.value
        ):
            detail = (
                f"image declares runtime {output.declared_runtime!r} "
                f"(requested {requested_runtime.value!r}); supported: {SUPPORTED_RUNTIMES_TEXT}"
            )
            raise ContainerImageError(
                "runtime_unsupported",
                detail,
                failed_stage="detect_runtime",
                stages=build_failed_stages("detect_runtime", detail),
            )
        _check_engine_artifacts(requested_runtime, output)
        _check_surface_artifacts(requested_runtime, output)
        return requested_runtime, f"detected {requested_runtime.value}"

    # Auto-detection: declared runtime marker/label wins when present.
    if output.declared_runtime is not None and output.declared_runtime.strip():
        declared = validate_runtime(output.declared_runtime.strip())
        _check_engine_artifacts(declared, output)
        _check_surface_artifacts(declared, output)
        return declared, f"auto-detected {declared.value} from declared runtime marker"

    engine: Literal["sqlite", "postgres", "mysql"] | None = (
        "postgres" if output.detected_engine == "sql" else output.detected_engine
    )

    surface: Literal["rest", "mcp"] | None = None
    surface_src: str | None = None
    if output.openapi_spec is not None:
        surface = "rest"
        surface_src = output.detected_openapi_source or "openapi spec"
    elif output.mcp_tools is not None:
        surface = "mcp"
        surface_src = output.detected_mcp_source or "mcp_tools.json"
    elif output.tools:
        if output.actions and all(
            a.implementation_kind == "mcp" for a in output.actions
        ):
            surface = "mcp"
            surface_src = "mcp tools"
        else:
            surface = "rest"
            surface_src = "rest tools"

    if engine is None or surface is None:
        found_parts: list[str] = []
        if engine is not None:
            found_parts.append(f"{engine} schema")
        if surface is not None:
            found_parts.append(f"{surface} tool spec")
        found_desc = ", ".join(found_parts) if found_parts else "no schema or tool spec"
        detail = (
            f"could not auto-detect runtime ({found_desc} found); "
            f"supported: {SUPPORTED_RUNTIMES_TEXT}"
        )
        raise ContainerImageError(
            "runtime_unsupported",
            detail,
            failed_stage="detect_runtime",
            stages=build_failed_stages("detect_runtime", detail),
        )

    resolved = ContainerRuntime(f"{engine}_{surface}")
    schema_src = output.detected_schema_source or f"{engine} schema"
    return resolved, f"auto-detected {resolved.value} from {schema_src} + {surface_src}"


_SUPPLIED_SPEC_TIMEOUT_SECONDS = 20.0
_SUPPLIED_SPEC_MEMORY_MB = 2048
_SUPPLIED_SPEC_PARSER_SCRIPT = """
import json, sys
from pathlib import Path

_EXAMPLE_KEYS = frozenset({"example", "examples"})
_MAX_DEPTH = 64

def _strip(value, depth=0):
    if depth > _MAX_DEPTH:
        raise ValueError(f"nested specification exceeds maximum depth of {_MAX_DEPTH}")
    if isinstance(value, dict):
        return {k: _strip(v, depth + 1) for k, v in value.items() if k not in _EXAMPLE_KEYS}
    if isinstance(value, list):
        return [_strip(v, depth + 1) for v in value]
    return value

def _load_yaml_no_aliases(raw_text):
    import yaml

    loader_cls = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
    for event in yaml.parse(raw_text, Loader=loader_cls):
        if isinstance(event, yaml.AliasEvent):
            raise ValueError("YAML aliases are not allowed in OpenAPI specs")
    return yaml.load(raw_text, Loader=loader_cls)

mode = sys.argv[1]
raw_text = Path(sys.argv[2]).read_text(encoding="utf-8")
try:
    try:
        parsed = json.loads(raw_text)
    except ValueError:
        if mode != "openapi":
            raise
        parsed = _load_yaml_no_aliases(raw_text)
    if mode == "openapi":
        if not isinstance(parsed, dict):
            raise ValueError("supplied openapi_spec must parse to a JSON/YAML object")
        sanitized = _strip(parsed)
    else:
        if isinstance(parsed, dict) and isinstance(parsed.get("tools"), list):
            items = parsed["tools"]
        elif isinstance(parsed, list):
            items = parsed
        else:
            raise ValueError("supplied mcp_tools must be a JSON list or an object with a 'tools' list")
        if not all(isinstance(entry, dict) for entry in items):
            raise ValueError("supplied mcp_tools entries must be JSON objects")
        sanitized = [_strip(entry) for entry in items]
    sys.stdout.write(json.dumps(sanitized, separators=(",", ":")))
except Exception as exc:
    sys.stderr.write(f"{type(exc).__name__}: {exc}\\n")
    sys.exit(2)
"""


def _run_sandboxed_supplied_parser(
    raw_text: str,
    *,
    mode: Literal["openapi", "mcp"],
    error_code: str,
    label: str,
) -> Any:
    """Parse untrusted customer-supplied OpenAPI/MCP text inside an isolated child process."""
    if len(raw_text.encode("utf-8")) > _MAX_EXPORT_TEXT_FILE_BYTES:
        detail = f"supplied {label} exceeds {_MAX_EXPORT_TEXT_FILE_BYTES} bytes"
        raise ContainerImageError(
            "image_export_too_large",
            detail,
            failed_stage="inspect_schema",
            stages=build_failed_stages("inspect_schema", detail),
        )
    with tempfile.TemporaryDirectory(prefix="alk-supplied-") as tmp_dir:
        tmp_path = Path(tmp_dir)
        spec_file = tmp_path / "spec.txt"
        spec_file.write_text(raw_text, encoding="utf-8")
        try:
            rc, stdout, stderr = _run_capped_subprocess(
                [
                    sys.executable,
                    "-I",
                    "-c",
                    _SUPPLIED_SPEC_PARSER_SCRIPT,
                    mode,
                    str(spec_file),
                ],
                timeout_seconds=_SUPPLIED_SPEC_TIMEOUT_SECONDS,
                max_stdout_bytes=_MAX_EXPORT_TEXT_FILE_BYTES * 2,
                label=f"sandboxed supplied {label} parser",
                env={},
                cwd=tmp_path,
                preexec_fn=_make_child_rlimit_preexec(
                    _SUPPLIED_SPEC_MEMORY_MB, _SUPPLIED_SPEC_TIMEOUT_SECONDS
                ),
                stage="inspect_schema",
            )
        except ContainerImageError as exc:
            if exc.code == "image_output_too_large":
                detail = f"supplied {label} expanded beyond {_MAX_EXPORT_TEXT_FILE_BYTES} bytes"
                raise ContainerImageError(
                    "image_export_too_large",
                    detail,
                    failed_stage="inspect_schema",
                    stages=build_failed_stages("inspect_schema", detail),
                ) from exc
            if exc.code == "inspection_timeout":
                detail = (
                    f"failed to parse supplied {label}: parser timed out after "
                    f"{_SUPPLIED_SPEC_TIMEOUT_SECONDS}s"
                )
                raise ContainerImageError(
                    error_code,
                    detail,
                    failed_stage="inspect_schema",
                    stages=build_failed_stages("inspect_schema", detail),
                ) from exc
            raise
        if rc != 0:
            err_msg = (stderr or "").strip() or f"parser exited with code {rc}"
            detail = f"failed to parse supplied {label}: {err_msg}"
            raise ContainerImageError(
                error_code,
                detail,
                failed_stage="inspect_schema",
                stages=build_failed_stages("inspect_schema", detail),
            )
        try:
            return json.loads(stdout)
        except (ValueError, RecursionError) as exc:
            detail = f"failed to parse supplied {label}: {exc}"
            raise ContainerImageError(
                error_code,
                detail,
                failed_stage="inspect_schema",
                stages=build_failed_stages("inspect_schema", detail),
            ) from exc


def _parse_supplied_openapi(raw: Mapping[str, Any] | str) -> dict[str, Any]:
    """Validate and sanitize a customer-supplied OpenAPI spec (dict, JSON, or YAML string)."""
    if isinstance(raw, str):
        parsed = _run_sandboxed_supplied_parser(
            raw,
            mode="openapi",
            error_code="openapi_parse_failed",
            label="openapi_spec",
        )
        if not isinstance(parsed, dict):
            detail = "supplied openapi_spec must parse to a JSON/YAML object"
            raise ContainerImageError(
                "openapi_parse_failed",
                detail,
                failed_stage="inspect_schema",
                stages=build_failed_stages("inspect_schema", detail),
            )
        return parsed
    if isinstance(raw, Mapping):
        try:
            sanitized = strip_example_values(dict(raw))
            encoded = json.dumps(sanitized).encode("utf-8")
        except (TypeError, ValueError, RecursionError) as exc:
            detail = f"failed to parse supplied OpenAPI spec: {exc}"
            raise ContainerImageError(
                "openapi_parse_failed",
                detail,
                failed_stage="inspect_schema",
                stages=build_failed_stages("inspect_schema", detail),
            ) from exc
        if len(encoded) > _MAX_EXPORT_TEXT_FILE_BYTES:
            detail = (
                f"supplied openapi_spec exceeds {_MAX_EXPORT_TEXT_FILE_BYTES} bytes"
            )
            raise ContainerImageError(
                "image_export_too_large",
                detail,
                failed_stage="inspect_schema",
                stages=build_failed_stages("inspect_schema", detail),
            )
        return dict(sanitized)
    detail = "supplied openapi_spec must be a JSON/YAML object"
    raise ContainerImageError(
        "openapi_parse_failed",
        detail,
        failed_stage="inspect_schema",
        stages=build_failed_stages("inspect_schema", detail),
    )


def _parse_supplied_mcp_tools(
    raw: Sequence[Mapping[str, Any]] | Mapping[str, Any] | str,
) -> list[dict[str, Any]]:
    """Validate and sanitize customer-supplied MCP tool definitions."""
    if isinstance(raw, str):
        parsed = _run_sandboxed_supplied_parser(
            raw,
            mode="mcp",
            error_code="mcp_tools_parse_failed",
            label="mcp_tools",
        )
        if not isinstance(parsed, list) or not all(
            isinstance(entry, dict) for entry in parsed
        ):
            detail = "supplied mcp_tools entries must be JSON objects"
            raise ContainerImageError(
                "mcp_tools_parse_failed",
                detail,
                failed_stage="inspect_schema",
                stages=build_failed_stages("inspect_schema", detail),
            )
        return parsed
    if isinstance(raw, Mapping) and isinstance(raw.get("tools"), list):
        items = raw["tools"]
    elif isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        items = list(raw)
    else:
        detail = (
            "supplied mcp_tools must be a JSON list or an object with a 'tools' list"
        )
        raise ContainerImageError(
            "mcp_tools_parse_failed",
            detail,
            failed_stage="inspect_schema",
            stages=build_failed_stages("inspect_schema", detail),
        )
    if not all(isinstance(entry, Mapping) for entry in items):
        detail = "supplied mcp_tools entries must be JSON objects"
        raise ContainerImageError(
            "mcp_tools_parse_failed",
            detail,
            failed_stage="inspect_schema",
            stages=build_failed_stages("inspect_schema", detail),
        )
    try:
        sanitized = [dict(strip_example_values(dict(entry))) for entry in items]
        encoded = json.dumps(sanitized).encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        detail = f"failed to parse supplied MCP tools: {exc}"
        raise ContainerImageError(
            "mcp_tools_parse_failed",
            detail,
            failed_stage="inspect_schema",
            stages=build_failed_stages("inspect_schema", detail),
        ) from exc
    if len(encoded) > _MAX_EXPORT_TEXT_FILE_BYTES:
        detail = f"supplied mcp_tools exceeds {_MAX_EXPORT_TEXT_FILE_BYTES} bytes"
        raise ContainerImageError(
            "image_export_too_large",
            detail,
            failed_stage="inspect_schema",
            stages=build_failed_stages("inspect_schema", detail),
        )
    return sanitized


def _parse_supplied_schema_sql(
    raw: str,
) -> tuple[
    list[SourceTable],
    dict[str, int],
    str,
    Literal["postgres", "mysql", "sql"],
]:
    """Parse a customer-supplied SQL DDL dump without keeping any row values."""
    if not isinstance(raw, str) or not raw.strip():
        detail = "supplied schema_sql must be a non-empty SQL DDL string"
        raise ContainerImageError(
            "image_schema_invalid",
            detail,
            failed_stage="inspect_schema",
            stages=build_failed_stages("inspect_schema", detail),
        )
    if len(raw.encode("utf-8")) > _MAX_EXPORT_TEXT_FILE_BYTES:
        detail = f"supplied schema_sql exceeds {_MAX_EXPORT_TEXT_FILE_BYTES} bytes"
        raise ContainerImageError(
            "image_export_too_large",
            detail,
            failed_stage="inspect_schema",
            stages=build_failed_stages("inspect_schema", detail),
        )
    tables, row_counts, schema_sql = extract_ddl_schema(ddl_sql=raw)
    inferred = sqlite_introspect._detect_ddl_engine(raw)
    engine: Literal["postgres", "mysql", "sql"] = (
        inferred if inferred in ("mysql", "postgres", "sql") else "sql"
    )
    return tables, row_counts, schema_sql, engine


_ALK_MEDIA_PLACEHOLDER = "{ALK_MEDIA_PATH}"
_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")

_MULTIPART_MEDIA_FIELD_PRIORITY: tuple[str, ...] = (
    "file",
    "image",
    "audio",
    "document",
    "media",
    "upload",
    "content",
    "pdf",
    "recording",
    "voice",
    "screenshot",
    "chart",
    "input_file",
)

_JSON_MEDIA_FIELDS_HIGH: tuple[str, ...] = (
    "audio",
    "audio_base64",
    "audio_url",
    "image",
    "image_base64",
    "image_url",
    "document",
    "file",
    "media",
)
_JSON_MEDIA_FIELDS_GENERIC: tuple[str, ...] = (
    "content",
    "prompt",
    "messages",
)
_JSON_ALL_CONTRACT_FIELDS: tuple[str, ...] = (
    *_JSON_MEDIA_FIELDS_HIGH,
    *_JSON_MEDIA_FIELDS_GENERIC,
)
_INFERENCE_PATH_TOKENS = frozenset(
    {
        "predict",
        "infer",
        "inference",
        "chat",
        "complete",
        "completions",
        "generate",
        "ask",
        "extract",
        "transcribe",
        "analyze",
        "ocr",
        "asr",
        "vqa",
        "run",
        "invoke",
    }
)

_SPEECH_ASR_TOKENS = frozenset(
    {
        "audio",
        "wav",
        "mp3",
        "flac",
        "ogg",
        "m4a",
        "pcm",
        "transcribe",
        "transcription",
        "asr",
        "stt",
        "speech",
        "whisper",
        "voice",
        "diarize",
        "diarization",
    }
)
_MULTIMODAL_VQA_TOKENS = frozenset(
    {
        "vqa",
        "chart",
        "charts",
        "screenshot",
        "screenshots",
        "diagram",
        "plot",
        "visualqa",
        "multimodal",
    }
)
_OCR_DOCUMENT_STRONG_TOKENS = frozenset(
    {
        "ocr",
        "invoice",
        "invoices",
        "receipt",
        "receipts",
        "pdf",
        "document",
        "documents",
        "scan",
        "scanned",
        "form",
        "forms",
        "extract",
        "extraction",
        "tesseract",
        "paddleocr",
        "handwriting",
    }
)
_OCR_DOCUMENT_WEAK_TOKENS = frozenset(
    {
        "image",
        "png",
        "jpg",
        "jpeg",
        "tiff",
        "webp",
        "page",
    }
)
_PROCEDURAL_SIM_TOKENS = frozenset(
    {
        "procedural",
        "simulation",
        "simulator",
        "gym",
        "episode",
        "rollout",
    }
)
_TEXT_TOKENS = frozenset(
    {
        "messages",
        "prompt",
        "chat",
        "text",
        "query",
        "completion",
        "completions",
        "invoke",
    }
)

_WEB_SERVER_BINARIES = frozenset(
    {
        "uvicorn",
        "gunicorn",
        "gunicorn3",
        "hypercorn",
        "daphne",
        "granian",
        "waitress",
        "waitress-serve",
        "flask",
        "fastapi",
        "nginx",
        "caddy",
        "httpd",
        "apache2",
        "sanic",
        "streamlit",
        "gradio",
    }
)
_WEB_SERVER_MODULES = frozenset(
    {
        "uvicorn",
        "gunicorn",
        "hypercorn",
        "daphne",
        "flask",
        "fastapi",
        "http.server",
        "aiohttp.web",
        "sanic",
        "streamlit",
        "gradio",
    }
)
_CLI_INTERPRETERS = frozenset(
    {
        "python",
        "python3",
        "node",
        "deno",
        "bun",
        "bash",
        "sh",
        "ruby",
        "perl",
        "php",
        "java",
        "go",
    }
)
_CLI_SCRIPT_SUFFIXES = (".py", ".sh", ".js", ".mjs", ".cjs", ".ts", ".rb", ".pl", ".jar")


def _unwrap_image_config(cfg: Mapping[str, Any] | None) -> Mapping[str, Any]:
    if not isinstance(cfg, Mapping):
        return {}
    nested = cfg.get("config") or cfg.get("Config")
    if isinstance(nested, Mapping):
        return nested
    return cfg


def _sanitize_image_config(cfg: Mapping[str, Any]) -> dict[str, Any]:
    """Extract only non-sensitive structural Docker/OCI config fields (never Env)."""
    inner = _unwrap_image_config(cfg)
    sanitized: dict[str, Any] = {}
    for key in ("ExposedPorts", "Entrypoint", "Cmd", "WorkingDir"):
        if key in inner and inner[key] is not None:
            sanitized[key] = copy.deepcopy(inner[key])
    return sanitized


def _load_exported_runtime_info(
    export_dir: Path, search_roots: Sequence[str]
) -> dict[str, Any] | None:
    """Read ``alk_runtime.json`` or ``runtime.json`` from exported container files if present."""
    candidate_roots: list[Path] = []
    for root in search_roots:
        norm = _normalize_image_path(root, allow_root=False)
        if norm:
            candidate_roots.append(export_dir / norm.lstrip("/"))
    if export_dir not in candidate_roots:
        candidate_roots.append(export_dir)

    for root in candidate_roots:
        if not root.is_dir():
            continue
        for marker_name in ("alk_runtime.json", "runtime.json"):
            for path in sorted(root.rglob(marker_name)):
                if not path.is_file() or path.is_symlink():
                    continue
                try:
                    if path.stat().st_size > _MAX_EXPORT_TEXT_FILE_BYTES:
                        continue
                    loaded = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if isinstance(loaded, dict):
                    return dict(strip_example_values(loaded))
    return None


def _list_exported_files(export_dir: Path) -> list[str]:
    """Return sorted container-relative POSIX paths of exported regular files."""
    if not export_dir.is_dir():
        return []
    files: list[str] = []
    for path in export_dir.rglob("*"):
        if path.is_file() and not path.is_symlink():
            files.append(_rewrite_export_paths(str(path), export_dir))
    files.sort()
    return files


def _parse_port(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 1 <= value <= 65535 else None
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        port_part = raw.split("/", 1)[0].strip()
        if port_part.isdigit():
            port = int(port_part)
            return port if 1 <= port <= 65535 else None
    return None


def _parse_url_port(raw_url: Any) -> int | None:
    if not isinstance(raw_url, str) or not raw_url.strip():
        return None
    text = raw_url.strip()
    if "://" not in text:
        text = f"http://{text}"
    try:
        parsed = urlparse(text)
        port = parsed.port
    except ValueError:
        return None
    if isinstance(port, int) and 1 <= port <= 65535:
        return port
    return None


def _extract_exposed_port(
    image_config: Mapping[str, Any] | None,
) -> tuple[int | None, str | None]:
    inner = _unwrap_image_config(image_config)
    exposed = inner.get("ExposedPorts")
    if exposed is None:
        return None, None
    if isinstance(exposed, Mapping):
        raw_specs = list(exposed.keys())
    elif isinstance(exposed, Sequence) and not isinstance(exposed, (str, bytes)):
        raw_specs = list(exposed)
    else:
        raw_specs = [exposed]

    tcp_match: tuple[int, str] | None = None
    fallback_match: tuple[int, str] | None = None
    for spec in raw_specs:
        port = _parse_port(spec)
        if port is None:
            continue
        label = str(spec).strip()
        proto = label.split("/", 1)[1].lower() if "/" in label else "tcp"
        if proto == "tcp" and tcp_match is None:
            tcp_match = (port, f"ExposedPorts: {label}")
            break
        if fallback_match is None:
            fallback_match = (port, f"ExposedPorts: {label}")
    if tcp_match is not None:
        return tcp_match
    if fallback_match is not None:
        return fallback_match
    return None, None


def _extract_runtime_port(
    runtime_info: Mapping[str, Any] | None,
) -> tuple[int | None, str | None]:
    if not isinstance(runtime_info, Mapping):
        return None, None
    for key in ("port", "http_port", "server_port", "listen_port"):
        port = _parse_port(runtime_info.get(key))
        if port is not None:
            return port, f"runtime.json {key}: {port}"
    for nested_key in ("server", "http"):
        nested = runtime_info.get(nested_key)
        if isinstance(nested, Mapping):
            port = _parse_port(nested.get("port"))
            if port is not None:
                return port, f"runtime.json {nested_key}.port: {port}"
    for url_key in ("url", "base_url", "endpoint"):
        port = _parse_url_port(runtime_info.get(url_key))
        if port is not None:
            return port, f"runtime.json {url_key} port: {port}"
    return None, None


def _extract_openapi_port(
    spec: Mapping[str, Any],
) -> tuple[int | None, str | None]:
    servers = spec.get("servers")
    if isinstance(servers, Sequence) and not isinstance(servers, (str, bytes)):
        for server in servers:
            if not isinstance(server, Mapping):
                continue
            raw_url = server.get("url")
            if not isinstance(raw_url, str) or not raw_url.strip():
                continue
            url = raw_url.strip()
            variables = server.get("variables")
            if isinstance(variables, Mapping):
                for var_name, var_def in variables.items():
                    if isinstance(var_def, Mapping) and var_def.get("default") is not None:
                        url = url.replace(f"{{{var_name}}}", str(var_def["default"]))
            port = _parse_url_port(url)
            if port is not None:
                return port, f"OpenAPI server URL: {url}"
    host = spec.get("host")
    if isinstance(host, str) and ":" in host:
        port = _parse_url_port(host)
        if port is not None:
            return port, f"Swagger host: {host}"
    return None, None


def _extract_schema_properties(
    schema: Any,
    root: Mapping[str, Any],
    seen: frozenset[str] = frozenset(),
    depth: int = 0,
) -> dict[str, dict[str, Any]]:
    if depth > 6 or not isinstance(schema, Mapping):
        return {}
    resolved, active_seen = _resolve_ref(schema, root, seen)
    props: dict[str, dict[str, Any]] = {}
    for combinator in ("allOf", "anyOf", "oneOf"):
        branches = resolved.get(combinator)
        if isinstance(branches, list):
            for branch in branches:
                branch_props = _extract_schema_properties(
                    branch, root, active_seen, depth + 1
                )
                for k, v in branch_props.items():
                    props.setdefault(k, v)
    raw_props = resolved.get("properties")
    if isinstance(raw_props, Mapping):
        for prop_name, prop_schema in raw_props.items():
            if not isinstance(prop_name, str):
                continue
            prop_resolved, _ = _resolve_ref(prop_schema, root, active_seen)
            props[prop_name] = prop_resolved
    return props


def _is_binary_schema(prop_schema: Mapping[str, Any]) -> bool:
    schema_type = str(prop_schema.get("type") or "").lower()
    schema_format = str(prop_schema.get("format") or "").lower()
    content_encoding = str(prop_schema.get("contentEncoding") or "").lower()
    content_media = str(prop_schema.get("contentMediaType") or "").lower()
    return (
        schema_type == "file"
        or schema_format in ("binary", "byte")
        or content_encoding in ("binary", "base64")
        or bool(content_media)
    )


def _tokenize_hints(texts: Sequence[str]) -> list[str]:
    tokens: list[str] = []
    for text in texts:
        if not text:
            continue
        for tok in _TOKEN_SPLIT_RE.split(text.lower()):
            if tok:
                tokens.append(tok)
    return tokens


def _infer_input_modality(
    *,
    field_name: str | None = None,
    field_schema: Mapping[str, Any] | None = None,
    all_field_names: Sequence[str] = (),
    path: str | None = None,
    operation: Mapping[str, Any] | None = None,
    spec: Mapping[str, Any] | None = None,
    command: Sequence[str] = (),
    runtime_info: Mapping[str, Any] | None = None,
    exported_files: Sequence[str] | None = None,
    default_if_none: str | None = None,
) -> str | None:
    """Infer canonical input modality from endpoint, schema, command, and metadata hints."""
    texts: list[str] = []
    if field_name:
        texts.append(field_name)
    texts.extend(all_field_names)
    if path:
        texts.append(path)
    if isinstance(field_schema, Mapping):
        for k in ("description", "title", "contentMediaType"):
            val = field_schema.get(k)
            if isinstance(val, str):
                texts.append(val)
    if isinstance(operation, Mapping):
        for k in ("operationId", "summary", "description"):
            val = operation.get(k)
            if isinstance(val, str):
                texts.append(val)
        tags = operation.get("tags")
        if isinstance(tags, Sequence) and not isinstance(tags, (str, bytes)):
            texts.extend(str(t) for t in tags if isinstance(t, str))
    if isinstance(spec, Mapping):
        info = spec.get("info")
        if isinstance(info, Mapping):
            for k in ("title", "description"):
                val = info.get(k)
                if isinstance(val, str):
                    texts.append(val)
    if command:
        texts.extend(command)
    if isinstance(runtime_info, Mapping):
        for k in ("modality", "input_modality", "task", "description"):
            val = runtime_info.get(k)
            if isinstance(val, str):
                texts.append(val)
    if exported_files:
        texts.extend(PurePosixPath(p).name for p in exported_files)

    tokens = _tokenize_hints(texts)
    token_set = set(tokens)

    scores: dict[str, int] = {
        "speech_asr": 0,
        "multimodal_vqa": 0,
        "ocr_document": 0,
        "procedural_sim": 0,
        "text": 0,
    }

    content_media = (
        str(field_schema.get("contentMediaType") or "").lower()
        if isinstance(field_schema, Mapping)
        else ""
    )
    if content_media.startswith("audio/"):
        scores["speech_asr"] += 4
    elif content_media == "application/pdf":
        scores["ocr_document"] += 4
    elif content_media.startswith("image/"):
        scores["ocr_document"] += 1

    for tok in tokens:
        if tok in _SPEECH_ASR_TOKENS:
            scores["speech_asr"] += 3
        if tok in _MULTIMODAL_VQA_TOKENS:
            scores["multimodal_vqa"] += 3
        if tok in _OCR_DOCUMENT_STRONG_TOKENS:
            scores["ocr_document"] += 3
        elif tok in _OCR_DOCUMENT_WEAK_TOKENS:
            scores["ocr_document"] += 1
        if tok in _PROCEDURAL_SIM_TOKENS:
            scores["procedural_sim"] += 3
        if tok in _TEXT_TOKENS:
            scores["text"] += 1

    # Combined signals: image + question/prompt (without strong OCR keywords) -> multimodal_vqa
    has_image_token = bool(token_set & _OCR_DOCUMENT_WEAK_TOKENS)
    has_question_token = bool(token_set & {"question", "prompt", "query"})
    has_strong_ocr = bool(token_set & _OCR_DOCUMENT_STRONG_TOKENS)
    if has_image_token and has_question_token and not has_strong_ocr:
        scores["multimodal_vqa"] += 3

    # Combined signal: step + observation/action -> procedural_sim
    if "step" in token_set and bool(token_set & {"observation", "action", "reward"}):
        scores["procedural_sim"] += 4

    best_modality: str | None = None
    best_score = 0
    for modality in (
        "speech_asr",
        "multimodal_vqa",
        "ocr_document",
        "procedural_sim",
        "text",
    ):
        if scores[modality] > best_score:
            best_score = scores[modality]
            best_modality = modality

    if best_modality is not None:
        return best_modality
    return default_if_none


def _normalize_cmd_tokens(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return []
        try:
            return [tok for tok in shlex.split(stripped) if tok]
        except ValueError:
            return [tok for tok in stripped.split() if tok]
    if isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
        return [str(tok).strip() for tok in raw if str(tok).strip()]
    return []


def _looks_like_web_server(tokens: Sequence[str]) -> bool:
    if not tokens:
        return False
    first_base = PurePosixPath(tokens[0]).name.lower()
    if first_base in _WEB_SERVER_BINARIES:
        return True
    lowered = [t.lower() for t in tokens]
    for idx, tok in enumerate(lowered):
        if tok == "-m" and idx + 1 < len(lowered):
            if lowered[idx + 1] in _WEB_SERVER_MODULES:
                return True
        base = PurePosixPath(tok).name
        if base in _WEB_SERVER_BINARIES:
            return True
    return False


def _looks_like_cli_script(tokens: Sequence[str]) -> bool:
    if not tokens or _looks_like_web_server(tokens):
        return False
    first_base = PurePosixPath(tokens[0]).name.lower()
    if first_base in _CLI_INTERPRETERS:
        if len(tokens) < 2:
            return False
        for idx, tok in enumerate(tokens[1:], start=1):
            if tok == "-m" and idx + 1 < len(tokens):
                return tokens[idx + 1].lower() not in _WEB_SERVER_MODULES
            if tok.startswith("-"):
                continue
            return tok.lower().endswith(_CLI_SCRIPT_SUFFIXES) or "/" in tok or "." in tok
        return False
    # Standalone compiled or wrapper CLI binary (excluding bare shells)
    return first_base not in ("sh", "bash", "zsh", "dash", "ash")


def _select_multipart_field(
    props: Mapping[str, dict[str, Any]],
) -> tuple[str | None, dict[str, Any] | None, bool]:
    if not props:
        return None, None, False
    lower_to_orig = {k.lower(): k for k in props}
    # 1. Binary/file field with a recognized media field name
    for preferred in _MULTIPART_MEDIA_FIELD_PRIORITY:
        orig = lower_to_orig.get(preferred)
        if orig is not None and _is_binary_schema(props[orig]):
            return orig, props[orig], True
    # 2. Any binary/file field
    for orig, schema in props.items():
        if _is_binary_schema(schema):
            return orig, schema, True
    # 3. Recognized media field name even without format: binary
    for preferred in _MULTIPART_MEDIA_FIELD_PRIORITY:
        orig = lower_to_orig.get(preferred)
        if orig is not None:
            return orig, props[orig], False
    # 4. Fallback to first declared property
    first_key = next(iter(props))
    return first_key, props[first_key], False


def _select_json_contract_field(
    props: Mapping[str, dict[str, Any]],
) -> tuple[str | None, dict[str, Any] | None, bool]:
    if not props:
        return None, None, False
    lower_to_orig = {k.lower(): k for k in props}
    for name in _JSON_MEDIA_FIELDS_HIGH:
        orig = lower_to_orig.get(name)
        if orig is not None:
            return orig, props[orig], True
    for name in _JSON_MEDIA_FIELDS_GENERIC:
        orig = lower_to_orig.get(name)
        if orig is not None:
            return orig, props[orig], False
    return None, None, False


def detect_agent_contract_candidates(
    openapi_specs: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
    runtime_info: Mapping[str, Any] | None = None,
    image_config: Mapping[str, Any] | None = None,
    *,
    exported_files: Sequence[str] | None = None,
) -> list[AgentContractCandidate]:
    """Detect candidate agent invocation contracts from OpenAPI specs, runtime.json, and image config.

    Scans exported OpenAPI/Swagger specs for:
    - ``POST /invoke`` matching the ``fi.alk`` chat shape (``messages`` / ``thread_id``) → ``http_alk_invoke``
    - ``POST`` with ``multipart/form-data`` → ``http_multipart``
    - ``POST`` with ``application/json`` carrying recognized media/chat input fields → ``http_json``

    Also inspects ``image_config`` (``ExposedPorts``, ``Entrypoint``, ``Cmd``) and ``runtime_info``
    to extract HTTP ports and emit ``cli_subprocess`` candidates with ``{ALK_MEDIA_PATH}`` when
    no HTTP endpoint is found or when ``Entrypoint``/``Cmd`` looks like a CLI script.
    """
    specs: list[Mapping[str, Any]] = []
    if isinstance(openapi_specs, Mapping):
        specs.append(openapi_specs)
    elif isinstance(openapi_specs, Sequence) and not isinstance(
        openapi_specs, (str, bytes)
    ):
        for item in openapi_specs:
            if isinstance(item, Mapping):
                specs.append(item)

    exposed_port, exposed_port_ev = _extract_exposed_port(image_config)
    runtime_port, runtime_port_ev = _extract_runtime_port(runtime_info)

    candidates: list[AgentContractCandidate] = []
    seen_keys: set[tuple[Any, ...]] = set()

    def _add(candidate: AgentContractCandidate) -> None:
        key = (
            candidate.protocol,
            candidate.method,
            candidate.path,
            candidate.port,
            candidate.field_name,
            candidate.content_type,
            tuple(candidate.command),
        )
        if key not in seen_keys:
            seen_keys.add(key)
            candidates.append(candidate)

    for spec in specs:
        paths = spec.get("paths")
        if not isinstance(paths, Mapping):
            continue
        spec_port, spec_port_ev = _extract_openapi_port(spec)
        if exposed_port is not None:
            effective_port, port_ev = exposed_port, exposed_port_ev
        elif runtime_port is not None:
            effective_port, port_ev = runtime_port, runtime_port_ev
        else:
            effective_port, port_ev = spec_port, spec_port_ev

        top_consumes = (
            [str(c).lower() for c in spec["consumes"] if isinstance(c, str)]
            if isinstance(spec.get("consumes"), list)
            else []
        )

        for raw_path in sorted(str(p) for p in paths):
            path_item = paths.get(raw_path)
            if not isinstance(path_item, Mapping):
                continue
            methods_upper = {str(k).upper(): v for k, v in path_item.items()}
            operation = methods_upper.get("POST")
            if not isinstance(operation, Mapping):
                continue

            # Gather request body representations across OpenAPI 3.x and Swagger 2.0.
            multipart_props: dict[str, dict[str, Any]] | None = None
            json_props: dict[str, dict[str, Any]] | None = None

            raw_rb = operation.get("requestBody")
            if isinstance(raw_rb, Mapping):
                rb, rb_seen = _resolve_ref(raw_rb, spec)
                content = rb.get("content")
                if isinstance(content, Mapping):
                    for raw_ct, media_obj in content.items():
                        if not isinstance(raw_ct, str) or not isinstance(
                            media_obj, Mapping
                        ):
                            continue
                        base_ct = raw_ct.split(";", 1)[0].strip().lower()
                        media_schema = media_obj.get("schema")
                        if base_ct == "multipart/form-data":
                            multipart_props = _extract_schema_properties(
                                media_schema, spec, rb_seen
                            )
                        elif base_ct == "application/json" or base_ct.endswith("+json"):
                            json_props = _extract_schema_properties(
                                media_schema, spec, rb_seen
                            )

            # Swagger 2.0 fallback (`consumes` + `parameters` with in=formData / in=body).
            op_consumes = (
                [str(c).lower() for c in operation["consumes"] if isinstance(c, str)]
                if isinstance(operation.get("consumes"), list)
                else top_consumes
            )
            op_params = (
                operation.get("parameters")
                if isinstance(operation.get("parameters"), list)
                else []
            )
            if multipart_props is None:
                form_props: dict[str, dict[str, Any]] = {}
                has_form_file = False
                for raw_param in op_params:
                    param, _ = _resolve_ref(raw_param, spec)
                    if str(param.get("in") or "") == "formData":
                        pname = str(param.get("name") or "").strip()
                        if pname:
                            form_props[pname] = dict(param)
                            if str(param.get("type") or "").lower() == "file":
                                has_form_file = True
                if form_props and (
                    has_form_file
                    or any("multipart/form-data" in c for c in op_consumes)
                ):
                    multipart_props = form_props

            if json_props is None:
                for raw_param in op_params:
                    param, p_seen = _resolve_ref(raw_param, spec)
                    if str(param.get("in") or "") == "body" and isinstance(
                        param.get("schema"), Mapping
                    ):
                        json_props = _extract_schema_properties(
                            param["schema"], spec, p_seen
                        )
                        break

            normalized_path = raw_path.rstrip("/") or "/"
            matched_alk_invoke = False

            # 1. fi.alk `/invoke` chat contract
            if json_props is not None and (
                normalized_path == "/invoke" or normalized_path.endswith("/invoke")
            ):
                lower_keys = {k.lower(): k for k in json_props}
                if "messages" in lower_keys or "thread_id" in lower_keys:
                    matched_alk_invoke = True
                    field_name = lower_keys.get("messages") or lower_keys.get(
                        "thread_id"
                    )
                    both = "messages" in lower_keys and "thread_id" in lower_keys
                    confidence = (
                        0.98
                        if (normalized_path == "/invoke" and both)
                        else 0.95
                    )
                    modality = _infer_input_modality(
                        field_name=field_name,
                        field_schema=(
                            json_props.get(field_name) if field_name else None
                        ),
                        all_field_names=list(json_props.keys()),
                        path=raw_path,
                        operation=operation,
                        spec=spec,
                        runtime_info=runtime_info,
                        exported_files=exported_files,
                        default_if_none="text",
                    )
                    ev = [
                        f"POST {raw_path} application/json matches fi.alk /invoke shape "
                        f"({', '.join(sorted(json_props.keys()))})"
                    ]
                    if port_ev:
                        ev.append(port_ev)
                    _add(
                        AgentContractCandidate(
                            protocol="http_alk_invoke",
                            method="POST",
                            path=raw_path,
                            port=effective_port,
                            field_name=field_name,
                            content_type="application/json",
                            detected_input_modality=modality,
                            confidence=confidence,
                            evidence=ev,
                        )
                    )

            # 2. HTTP multipart/form-data upload contract
            if multipart_props is not None:
                field_name, field_schema, is_binary = _select_multipart_field(
                    multipart_props
                )
                modality = _infer_input_modality(
                    field_name=field_name,
                    field_schema=field_schema,
                    all_field_names=list(multipart_props.keys()),
                    path=raw_path,
                    operation=operation,
                    spec=spec,
                    runtime_info=runtime_info,
                    exported_files=exported_files,
                    default_if_none="ocr_document",
                )
                confidence = 0.90 if is_binary else 0.85
                if effective_port is not None:
                    confidence = min(0.94, round(confidence + 0.02, 2))
                ev = [
                    f"POST {raw_path} accepts multipart/form-data"
                    + (f" field {field_name!r}" if field_name else "")
                ]
                if port_ev:
                    ev.append(port_ev)
                _add(
                    AgentContractCandidate(
                        protocol="http_multipart",
                        method="POST",
                        path=raw_path,
                        port=effective_port,
                        field_name=field_name,
                        content_type="multipart/form-data",
                        detected_input_modality=modality,
                        confidence=confidence,
                        evidence=ev,
                    )
                )

            # 3. HTTP application/json contract with recognized input field
            if json_props is not None and not matched_alk_invoke:
                field_name, field_schema, is_media_field = _select_json_contract_field(
                    json_props
                )
                if field_name is not None:
                    default_mod = (
                        "text"
                        if field_name.lower() in ("prompt", "messages", "content")
                        else None
                    )
                    modality = _infer_input_modality(
                        field_name=field_name,
                        field_schema=field_schema,
                        all_field_names=list(json_props.keys()),
                        path=raw_path,
                        operation=operation,
                        spec=spec,
                        runtime_info=runtime_info,
                        exported_files=exported_files,
                        default_if_none=default_mod,
                    )
                    path_tokens = set(_tokenize_hints([raw_path]))
                    if is_media_field:
                        confidence = 0.87 if effective_port is not None else 0.85
                    elif path_tokens & _INFERENCE_PATH_TOKENS:
                        confidence = 0.80
                    else:
                        confidence = 0.72
                    ev = [
                        f"POST {raw_path} application/json schema defines input field {field_name!r}"
                    ]
                    if port_ev:
                        ev.append(port_ev)
                    _add(
                        AgentContractCandidate(
                            protocol="http_json",
                            method="POST",
                            path=raw_path,
                            port=effective_port,
                            field_name=field_name,
                            content_type="application/json",
                            detected_input_modality=modality,
                            confidence=confidence,
                            evidence=ev,
                        )
                    )

    # 4. CLI subprocess candidate from image Entrypoint / Cmd (or runtime_info fallback)
    inner_cfg = _unwrap_image_config(image_config)
    entrypoint_tokens = _normalize_cmd_tokens(inner_cfg.get("Entrypoint"))
    cmd_tokens = _normalize_cmd_tokens(inner_cfg.get("Cmd"))
    if not entrypoint_tokens and not cmd_tokens and isinstance(runtime_info, Mapping):
        entrypoint_tokens = _normalize_cmd_tokens(runtime_info.get("entrypoint"))
        cmd_tokens = _normalize_cmd_tokens(runtime_info.get("command"))
    base_cmd = [*entrypoint_tokens, *cmd_tokens]

    has_http_candidates = bool(candidates)
    is_cli_script = _looks_like_cli_script(base_cmd)
    if base_cmd and (not has_http_candidates or is_cli_script):
        command = list(base_cmd)
        if _ALK_MEDIA_PLACEHOLDER not in command:
            command.append(_ALK_MEDIA_PLACEHOLDER)
        modality = _infer_input_modality(
            command=base_cmd,
            runtime_info=runtime_info,
            exported_files=exported_files,
            default_if_none=None,
        )
        if not has_http_candidates and is_cli_script and exposed_port is None:
            confidence = 0.80
        elif not has_http_candidates and is_cli_script:
            confidence = 0.68
        elif not has_http_candidates:
            confidence = 0.50
        else:
            confidence = 0.40
        ev = [f"container command: {' '.join(base_cmd)}"]
        if exposed_port is None:
            ev.append("no ExposedPorts declared")
        _add(
            AgentContractCandidate(
                protocol="cli_subprocess",
                method="",
                path=None,
                port=None,
                field_name=None,
                content_type=None,
                detected_input_modality=modality,
                command=command,
                confidence=confidence,
                evidence=ev,
            )
        )

    candidates.sort(
        key=lambda c: (
            -c.confidence,
            c.protocol,
            c.path or "",
            c.field_name or "",
            tuple(c.command),
        )
    )
    return candidates


def inspect_container_image(
    image_ref: str,
    runtime: str | ContainerRuntime = AUTO_RUNTIME,
    *,
    purpose: ContainerImagePurpose = "world",
    runner: ImageProbeRunner | None = None,
    backend: Literal["docker", "oci"] = "docker",
    deadline_seconds: float | None = None,
    db_path: str | None = None,
    ddl_path: str | None = None,
    openapi_path: str | None = None,
    mcp_tools_path: str | None = None,
    supplied_openapi_spec: Mapping[str, Any] | str | None = None,
    supplied_mcp_tools: Sequence[Mapping[str, Any]]
    | Mapping[str, Any]
    | str
    | None = None,
    supplied_schema_sql: str | None = None,
    registry_auth: RegistryAuth | Mapping[str, str] | None = None,
    timeout_seconds: float | None = None,
    memory_mb: int | None = None,
    cpus: float | None = None,
    pids_limit: int | None = None,
) -> ContainerImageInspection:
    """Validate and inspect a container image (pinning tags to digest) into a canonical ``SourceModel``."""
    if purpose not in ("world", "agent"):
        detail = (
            f"unsupported inspection purpose {purpose!r}; expected 'world' or 'agent'"
        )
        raise ContainerImageError(
            "probe_config_invalid",
            detail,
            failed_stage="resolve_digest",
            stages=build_failed_stages("resolve_digest", detail),
        )
    if backend not in ("docker", "oci"):
        detail = (
            f"unsupported inspection backend {backend!r}; expected 'docker' or 'oci'"
        )
        raise ContainerImageError(
            "probe_config_invalid",
            detail,
            failed_stage="resolve_digest",
            stages=build_failed_stages("resolve_digest", detail),
        )
    validated_input_ref = validate_inspect_image_ref(image_ref)
    requested_runtime = validate_inspect_runtime(runtime)
    runtime_arg: str | ContainerRuntime = (
        requested_runtime if requested_runtime is not None else AUTO_RUNTIME
    )
    resolved_auth: RegistryAuth | None
    if registry_auth is None or isinstance(registry_auth, RegistryAuth):
        resolved_auth = registry_auth
    else:
        resolved_auth = RegistryAuth.model_validate(dict(registry_auth))

    parsed_supplied_openapi = (
        _parse_supplied_openapi(supplied_openapi_spec)
        if supplied_openapi_spec is not None
        else None
    )
    parsed_supplied_mcp = (
        _parse_supplied_mcp_tools(supplied_mcp_tools)
        if supplied_mcp_tools is not None
        else None
    )
    parsed_supplied_schema = (
        _parse_supplied_schema_sql(supplied_schema_sql)
        if supplied_schema_sql is not None
        else None
    )

    skip_schema = parsed_supplied_schema is not None
    skip_openapi = (
        parsed_supplied_openapi is not None or parsed_supplied_mcp is not None
    )
    skip_mcp = parsed_supplied_mcp is not None or parsed_supplied_openapi is not None

    use_oci = isinstance(runner, OciRegistryProbeRunner) or (
        runner is None and backend == "oci"
    )

    original_tag_ref: str | None = None
    if use_oci:
        if "@" not in validated_input_ref:
            original_tag_ref = validated_input_ref
        if runner is not None:
            if isinstance(runner, _ExportProbeRunnerBase) and (
                skip_schema or skip_openapi or skip_mcp
            ):
                runner_copy = copy.copy(runner)
                runner_copy.skip_schema = runner.skip_schema or skip_schema
                runner_copy.skip_openapi = runner.skip_openapi or skip_openapi
                runner_copy.skip_mcp = runner.skip_mcp or skip_mcp
                probe_runner: ImageProbeRunner = runner_copy
            else:
                probe_runner = runner
        else:
            probe_runner = OciRegistryProbeRunner(
                db_path=db_path,
                ddl_path=ddl_path,
                openapi_path=openapi_path,
                mcp_tools_path=mcp_tools_path,
                registry_auth=resolved_auth,
                deadline_seconds=deadline_seconds,
                timeout_seconds=timeout_seconds,
                memory_mb=memory_mb,
                cpus=cpus,
                pids_limit=pids_limit,
                skip_schema=skip_schema,
                skip_openapi=skip_openapi,
                skip_mcp=skip_mcp,
            )
        output = probe_runner.probe(validated_input_ref, runtime_arg)
        if original_tag_ref is not None:
            validated_ref = validate_pinned_image_ref(
                output.resolved_image_digest or ""
            )
        else:
            input_pinned = validate_pinned_image_ref(validated_input_ref)
            if output.resolved_image_digest:
                validated_ref = validate_pinned_image_ref(output.resolved_image_digest)
            else:
                validated_ref = input_pinned
    else:
        effective_docker_timeout = (
            timeout_seconds if timeout_seconds is not None else deadline_seconds
        )
        if "@" not in validated_input_ref:
            if runner is not None and not isinstance(runner, DockerImageProbeRunner):
                validate_pinned_image_ref(validated_input_ref)
            resolve_pull = (
                runner.pull if isinstance(runner, DockerImageProbeRunner) else True
            )
            resolve_timeout = (
                runner.timeout_seconds
                if isinstance(runner, DockerImageProbeRunner)
                else effective_docker_timeout
            )
            validated_ref = resolve_image_digest(
                validated_input_ref,
                registry_auth=resolved_auth,
                pull=resolve_pull,
                timeout_seconds=resolve_timeout,
            )
            original_tag_ref = validated_input_ref
        else:
            validated_ref = validate_pinned_image_ref(validated_input_ref)

        if runner is not None:
            if isinstance(runner, _ExportProbeRunnerBase) and (
                skip_schema or skip_openapi or skip_mcp
            ):
                runner_copy = copy.copy(runner)
                runner_copy.skip_schema = runner.skip_schema or skip_schema
                runner_copy.skip_openapi = runner.skip_openapi or skip_openapi
                runner_copy.skip_mcp = runner.skip_mcp or skip_mcp
                probe_runner = runner_copy
            else:
                probe_runner = runner
        else:
            probe_runner = DockerImageProbeRunner(
                db_path=db_path,
                ddl_path=ddl_path,
                openapi_path=openapi_path,
                mcp_tools_path=mcp_tools_path,
                registry_auth=resolved_auth,
                pull=original_tag_ref is None,
                timeout_seconds=effective_docker_timeout,
                memory_mb=memory_mb,
                cpus=cpus,
                pids_limit=pids_limit,
                skip_schema=skip_schema,
                skip_openapi=skip_openapi,
                skip_mcp=skip_mcp,
            )
        output = probe_runner.probe(validated_ref, runtime_arg)

    artifact_sources: dict[ArtifactSourceKey, ArtifactOrigin] = (
        default_artifact_sources()
    )
    overlay_updates: dict[str, Any] = {}
    if parsed_supplied_schema is not None:
        sup_tables, sup_counts, sup_sql, sup_engine = parsed_supplied_schema
        overlay_updates["tables"] = sup_tables
        overlay_updates["table_row_counts"] = sup_counts
        overlay_updates["schema_sql"] = sup_sql
        overlay_updates["detected_engine"] = sup_engine
        overlay_updates["detected_schema_source"] = "supplied schema_sql"
        artifact_sources["tables"] = "supplied"
    if parsed_supplied_openapi is not None:
        overlay_updates["openapi_spec"] = parsed_supplied_openapi
        overlay_updates["detected_openapi_source"] = "supplied openapi_spec"
        overlay_updates["tools"] = []
        overlay_updates["actions"] = []
        if parsed_supplied_mcp is None:
            overlay_updates["mcp_tools"] = None
            overlay_updates["detected_mcp_source"] = None
        artifact_sources["tools"] = "supplied"
    if parsed_supplied_mcp is not None:
        overlay_updates["mcp_tools"] = parsed_supplied_mcp
        overlay_updates["detected_mcp_source"] = "supplied mcp_tools"
        overlay_updates["tools"] = []
        overlay_updates["actions"] = []
        if parsed_supplied_openapi is None:
            overlay_updates["openapi_spec"] = None
            overlay_updates["detected_openapi_source"] = None
        artifact_sources["tools"] = "supplied"

    effective_output = (
        output.model_copy(update=overlay_updates) if overlay_updates else output
    )
    agent_contract_candidates = detect_agent_contract_candidates(
        effective_output.openapi_spec,
        effective_output.runtime_info,
        effective_output.image_config,
        exported_files=effective_output.exported_files,
    )

    if purpose == "agent":
        try:
            resolved_runtime, detect_detail = _resolve_and_verify_runtime(
                requested_runtime, effective_output
            )
        except ContainerImageError as exc:
            if exc.code != "runtime_unsupported":
                raise
            resolved_runtime = requested_runtime or (
                ContainerRuntime.SQLITE_MCP
                if effective_output.mcp_tools is not None
                else ContainerRuntime.SQLITE_REST
            )
            detect_detail = (
                f"agent container image ({len(agent_contract_candidates)} contract "
                f"candidate{'s' if len(agent_contract_candidates) != 1 else ''} detected)"
            )
    else:
        resolved_runtime, detect_detail = _resolve_and_verify_runtime(
            requested_runtime, effective_output
        )

    openapi_pair: tuple[list[ToolDefinition], list[SourceAction]] = (
        parse_openapi_tools(effective_output.openapi_spec)
        if effective_output.openapi_spec is not None
        else ([], [])
    )
    mcp_pair: tuple[list[ToolDefinition], list[SourceAction]] = (
        parse_mcp_tools(effective_output.mcp_tools)
        if effective_output.mcp_tools is not None
        else ([], [])
    )
    tools, actions = merge_discovered_tools(
        (effective_output.tools, effective_output.actions),
        openapi_pair,
        mcp_pair,
    )

    if purpose == "world" and (not effective_output.tables or not tools):
        missing = [
            label
            for label, items in (("tables", effective_output.tables), ("tools", tools))
            if not items
        ]
        detail = f"container inspection discovered no {' or '.join(missing)}; cannot build an empty world"
        raise ContainerImageError(
            "container_world_empty",
            detail,
            failed_stage="inspect_schema",
            stages=build_failed_stages("inspect_schema", detail),
        )

    pinned_digest = validated_ref.split("@", 1)[1]
    source_model = SourceModel.create(
        source_digest=pinned_digest,
        engine=resolved_runtime.source_engine,
        tables=tuple(effective_output.tables),
        actions=tuple(actions),
    )
    personal_data = detect_personal_data(source_model.tables)
    resolve_detail = (
        f"resolved {original_tag_ref} \u2192 {pinned_digest}"
        if original_tag_ref is not None
        else (effective_output.resolved_image_digest or pinned_digest)
    )
    supplied_parts = [k for k, v in artifact_sources.items() if v == "supplied"]
    if purpose == "agent":
        schema_stage_detail = (
            f"{len(agent_contract_candidates)} agent contract candidates, "
            f"{len(tools)} tools, {len(source_model.tables)} tables"
        )
    else:
        schema_stage_detail = (
            f"{len(source_model.tables)} tables, {len(tools)} tools, "
            f"{len(personal_data)} personal data columns"
        )
    if supplied_parts:
        schema_stage_detail += f" (supplied: {', '.join(supplied_parts)})"
    stages = build_completed_stages(
        {
            "resolve_digest": resolve_detail,
            "verify_access": (
                "registry credentials verified"
                if registry_auth is not None
                else f"{effective_output.probe_source} access verified"
            ),
            "detect_runtime": detect_detail,
            "inspect_schema": schema_stage_detail,
        }
    )
    inspection = ContainerImageInspection(
        image_ref=validated_ref,
        runtime=resolved_runtime,
        probe_source=effective_output.probe_source,
        resolved_image_digest=effective_output.resolved_image_digest,
        source_model=source_model,
        table_row_counts=dict(effective_output.table_row_counts),
        tool_definitions=tools,
        personal_data=personal_data,
        schema_sql=effective_output.schema_sql,
        stages=stages,
        not_read=default_not_read_items(),
        artifact_sources=artifact_sources,
        purpose=purpose,
        agent_contract_candidates=agent_contract_candidates,
    )
    if (
        effective_output.probe_source in TRUSTED_PROBE_SOURCES
        and effective_output.resolved_image_digest
    ):
        inspection.mark_docker_verified(effective_output.resolved_image_digest)
    return inspection
