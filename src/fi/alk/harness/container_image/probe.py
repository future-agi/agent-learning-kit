"""Isolated container image probing, canonical SourceModel extraction, and local fixture probing."""

from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import uuid
from collections import defaultdict
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, IO, Protocol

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
    SUPPORTED_RUNTIMES_TEXT,
    ContainerImageError,
    ContainerImageInspection,
    ContainerResourceLimits,
    ContainerRuntime,
    ImageProbeOutput,
    InspectionStageId,
    ProbeErrorItem,
    RegistryAuth,
    build_completed_stages,
    build_failed_stages,
    default_not_read_items,
    validate_pinned_image_ref,
    validate_runtime,
)
from .parsers import merge_discovered_tools, parse_mcp_tools, parse_openapi_tools
from .pii import detect_personal_data

_DEFAULT_MAX_OUTPUT_BYTES = 10 * 1024 * 1024  # 10 MiB
_MAX_STDERR_BYTES = 65_536
_READ_CHUNK_BYTES = 16_384
_CONTAINER_CLEANUP_TIMEOUT_SECONDS = 10.0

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
_PYTHON_MISSING_PATTERNS = (
    "executable file not found",
    "no such file or directory",
    "not found in $path",
    "not found",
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


def _classify_container_exec_failure(
    detail: str,
    *,
    returncode: int,
) -> tuple[str, InspectionStageId, str]:
    """Classify ``docker run`` stderr AFTER the image has already been pulled and verified.

    Never reports ``image_not_found`` at ``resolve_digest`` for in-container runtime failures.
    """
    lowered = detail.lower()
    if any(pat in lowered for pat in _NETWORK_REFUSED_PATTERNS):
        return (
            "network_refused",
            "inspect_schema",
            f"isolated container inspection failed ({returncode}): {detail}",
        )
    if (
        "python3" in lowered and any(pat in lowered for pat in _PYTHON_MISSING_PATTERNS)
    ) or (returncode == 127 and "python3" in lowered):
        return (
            "image_python_required",
            "detect_runtime",
            (
                "isolated container inspection requires python3 inside the image "
                "(images without Python 3, such as Node, Go, or distroless images, "
                f"cannot be inspected directly): {detail}"
            ),
        )
    return (
        "image_probe_failed",
        "inspect_schema",
        f"isolated container inspection failed ({returncode}): {detail}",
    )


def _force_remove_container(container_name: str) -> None:
    """Stop and remove a named container, logging failures so surviving containers stay visible."""
    try:
        result = subprocess.run(  # nosec B603 - strict list-args only
            ["docker", "rm", "-f", container_name],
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
                "docker rm -f %s exited %d: %s",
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

    try:
        proc = subprocess.Popen(  # nosec B603 - strict list-args only, never shell=True
            cmd,
            **popen_kwargs,
        )
    except FileNotFoundError as exc:
        detail = "docker CLI is not available on PATH"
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


def build_isolated_docker_args(
    image_ref: str,
    *,
    entrypoint_cmd: Sequence[str],
    user: str = "65534:65534",
    container_name: str | None = None,
    limits: ContainerResourceLimits | None = None,
) -> list[str]:
    """Build strict list-arg ``docker run`` command for read-only, network-isolated inspection."""
    validated_ref = validate_pinned_image_ref(image_ref)
    if not entrypoint_cmd or not all(
        isinstance(part, str) and part and "\x00" not in part for part in entrypoint_cmd
    ):
        raise ContainerImageError(
            "image_probe_failed",
            "entrypoint_cmd must be a non-empty sequence of non-empty strings",
            failed_stage="inspect_schema",
            stages=build_failed_stages(
                "inspect_schema",
                "entrypoint_cmd must be a non-empty sequence of non-empty strings",
            ),
        )
    if not isinstance(user, str) or not user.strip() or "\x00" in user:
        raise ContainerImageError(
            "image_probe_failed",
            "user must be a non-empty uid:gid specification",
            failed_stage="inspect_schema",
            stages=build_failed_stages(
                "inspect_schema", "user must be a non-empty uid:gid specification"
            ),
        )

    resolved_limits = limits or derive_container_limits()
    cpus_str = (
        str(int(resolved_limits.cpus))
        if float(resolved_limits.cpus).is_integer()
        else f"{resolved_limits.cpus:g}"
    )

    cmd = ["docker", "run", "--rm"]
    if container_name:
        cmd.extend(["--name", container_name])
    cmd.extend(
        [
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            f"--pids-limit={resolved_limits.pids_limit}",
            f"--memory={resolved_limits.memory_mb}m",
            f"--cpus={cpus_str}",
            "--user",
            user,
            "--entrypoint",
            entrypoint_cmd[0],
            validated_ref,
            *entrypoint_cmd[1:],
        ]
    )
    return cmd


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
    def probe(self, image_ref: str, runtime: ContainerRuntime) -> ImageProbeOutput: ...


class DockerImageProbeRunner:
    """Default probe runner invoking Docker with strict isolation, host-derived limits, and cleanup."""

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
        user: str = "65534:65534",
    ) -> None:
        self.db_path = db_path
        self.ddl_path = ddl_path
        self.openapi_path = openapi_path
        self.mcp_tools_path = mcp_tools_path
        self.registry_auth = registry_auth
        self.pull = pull
        self.limits = derive_container_limits(
            memory_mb=memory_mb,
            cpus=cpus,
            pids_limit=pids_limit,
            timeout_seconds=timeout_seconds,
        )
        self.timeout_seconds = self.limits.timeout_seconds
        self.max_output_bytes = max_output_bytes
        self.user = user

    def _run_docker_pull(
        self, validated_ref: str, *, env: Mapping[str, str] | None = None
    ) -> None:
        default_stage: InspectionStageId = (
            "resolve_digest" if self.registry_auth is None else "verify_access"
        )
        pull_rc, pull_out, pull_err = _run_capped_subprocess(
            ["docker", "pull", validated_ref],
            timeout_seconds=self.timeout_seconds,
            max_stdout_bytes=_DEFAULT_MAX_OUTPUT_BYTES,
            label="docker pull",
            env=env,
            stage=default_stage,
            registry_auth=self.registry_auth,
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

    def _pull_and_verify_digest(self, validated_ref: str) -> str:
        inspect_timeout = min(self.timeout_seconds, 30.0)
        if self.registry_auth is None:
            if self.pull:
                self._run_docker_pull(validated_ref)
            return verify_docker_image_digest(
                validated_ref, timeout_seconds=inspect_timeout
            )

        with _ephemeral_docker_config(validated_ref, self.registry_auth) as cfg_dir:
            auth_env = {**os.environ, "DOCKER_CONFIG": str(cfg_dir)}
            if self.pull:
                self._run_docker_pull(validated_ref, env=auth_env)
            return verify_docker_image_digest(
                validated_ref,
                timeout_seconds=inspect_timeout,
                env=auth_env,
                registry_auth=self.registry_auth,
            )

    def _build_entrypoint_cmd(self, config: Mapping[str, Any]) -> list[str]:
        return [
            "python3",
            "-I",
            "-c",
            _INTROSPECT_SOURCE,
            json.dumps(config),
        ]

    def probe(self, image_ref: str, runtime: ContainerRuntime) -> ImageProbeOutput:
        validated_ref = validate_pinned_image_ref(image_ref)
        validated_runtime = validate_runtime(runtime)

        resolved_digest = self._pull_and_verify_digest(validated_ref)
        config: dict[str, Any] = {"runtime": validated_runtime.value}
        if self.db_path:
            config["db_path"] = self.db_path
        if self.ddl_path:
            config["ddl_path"] = self.ddl_path
        if self.openapi_path:
            config["openapi_path"] = self.openapi_path
        if self.mcp_tools_path:
            config["mcp_tools_path"] = self.mcp_tools_path

        container_name = f"alk-inspect-{uuid.uuid4().hex[:16]}"
        args = build_isolated_docker_args(
            validated_ref,
            entrypoint_cmd=self._build_entrypoint_cmd(config),
            user=self.user,
            container_name=container_name,
            limits=self.limits,
        )
        returncode, stdout, stderr = _run_capped_subprocess(
            args,
            timeout_seconds=self.timeout_seconds,
            max_stdout_bytes=self.max_output_bytes,
            label="container inspection",
            stage="inspect_schema",
            registry_auth=self.registry_auth,
            on_cleanup=lambda: _force_remove_container(container_name),
        )

        # Parse structured JSON output first even when the script exits 1 so in-image
        # errors (such as missing explicit --db-path) keep their exact structured code.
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
            _raise_structured_probe_errors(parsed_payload)

        if returncode != 0:
            raw_detail = (stderr or stdout or "").strip()
            code, stage, detail = _classify_container_exec_failure(
                raw_detail, returncode=returncode
            )
            raise ContainerImageError(
                code,
                detail,
                failed_stage=stage,
                stages=build_failed_stages(stage, detail),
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
            return ImageProbeOutput(
                tables=tables,
                table_row_counts=row_counts,
                schema_sql=str(parsed_payload.get("schema_sql") or ""),
                openapi_spec=parsed_payload.get("openapi_spec"),
                mcp_tools=parsed_payload.get("mcp_tools"),
                declared_runtime=parsed_payload.get("declared_runtime"),
                probe_source="docker",
                resolved_image_digest=resolved_digest,
            )
        except Exception as exc:
            detail = f"container inspection output failed schema validation: {exc}"
            raise ContainerImageError(
                "image_probe_failed",
                detail,
                failed_stage="inspect_schema",
                stages=build_failed_stages("inspect_schema", detail),
            ) from exc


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

    def probe(self, image_ref: str, runtime: ContainerRuntime) -> ImageProbeOutput:
        validate_pinned_image_ref(image_ref)
        validate_runtime(runtime)
        tables: list[SourceTable] = []
        row_counts: dict[str, int] = {}
        schema_sql = self.schema_sql
        if self.sqlite_path is not None:
            tables, row_counts, schema_sql = extract_sqlite_schema(self.sqlite_path)
        elif self.ddl_path is not None or self.ddl_sql is not None:
            tables, row_counts, schema_sql = extract_ddl_schema(
                ddl_path=self.ddl_path,
                ddl_sql=self.ddl_sql,
                explicit_row_counts=self.row_counts,
            )
        return ImageProbeOutput(
            tables=tables,
            table_row_counts=row_counts,
            schema_sql=schema_sql,
            openapi_spec=self.openapi_spec,
            mcp_tools=self.mcp_tools,
            declared_runtime=self.declared_runtime,
            probe_source="fixture",
            resolved_image_digest=None,
        )


def _verify_detected_runtime(
    runtime: ContainerRuntime, output: ImageProbeOutput
) -> None:
    """Ensure the image's declared runtime & discovered artifacts match ``runtime``."""
    if output.declared_runtime is not None and (
        output.declared_runtime.strip() != runtime.value
    ):
        detail = (
            f"image declares runtime {output.declared_runtime!r} "
            f"(requested {runtime.value!r}); supported: {SUPPORTED_RUNTIMES_TEXT}"
        )
        raise ContainerImageError(
            "runtime_unsupported",
            detail,
            failed_stage="detect_runtime",
            stages=build_failed_stages("detect_runtime", detail),
        )

    if runtime in (ContainerRuntime.POSTGRES_REST, ContainerRuntime.MYSQL_REST):
        if output.openapi_spec is None and not output.tools:
            hint = (
                "found MCP tools without a REST OpenAPI spec"
                if output.mcp_tools
                else "no REST OpenAPI/Swagger specification (openapi.json/swagger.json) found"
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


def inspect_container_image(
    image_ref: str,
    runtime: str | ContainerRuntime,
    *,
    runner: ImageProbeRunner | None = None,
    db_path: str | None = None,
    ddl_path: str | None = None,
    openapi_path: str | None = None,
    mcp_tools_path: str | None = None,
    registry_auth: RegistryAuth | Mapping[str, str] | None = None,
    timeout_seconds: float | None = None,
    memory_mb: int | None = None,
    cpus: float | None = None,
    pids_limit: int | None = None,
) -> ContainerImageInspection:
    """Validate and inspect a pinned container image into a canonical ``SourceModel``."""
    validated_ref = validate_pinned_image_ref(image_ref)
    validated_runtime = validate_runtime(runtime)
    resolved_auth: RegistryAuth | None
    if registry_auth is None or isinstance(registry_auth, RegistryAuth):
        resolved_auth = registry_auth
    else:
        resolved_auth = RegistryAuth.model_validate(dict(registry_auth))
    probe_runner = runner or DockerImageProbeRunner(
        db_path=db_path,
        ddl_path=ddl_path,
        openapi_path=openapi_path,
        mcp_tools_path=mcp_tools_path,
        registry_auth=resolved_auth,
        timeout_seconds=timeout_seconds,
        memory_mb=memory_mb,
        cpus=cpus,
        pids_limit=pids_limit,
    )
    output = probe_runner.probe(validated_ref, validated_runtime)
    _verify_detected_runtime(validated_runtime, output)

    openapi_pair: tuple[list[ToolDefinition], list[SourceAction]] = (
        parse_openapi_tools(output.openapi_spec)
        if output.openapi_spec is not None
        else ([], [])
    )
    mcp_pair: tuple[list[ToolDefinition], list[SourceAction]] = (
        parse_mcp_tools(output.mcp_tools)
        if output.mcp_tools is not None
        and validated_runtime is ContainerRuntime.SQLITE_MCP
        else ([], [])
    )
    tools, actions = merge_discovered_tools(
        (output.tools, output.actions),
        openapi_pair,
        mcp_pair,
    )

    if not output.tables or not tools:
        missing = [
            label
            for label, items in (("tables", output.tables), ("tools", tools))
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
        engine=validated_runtime.source_engine,
        tables=tuple(output.tables),
        actions=tuple(actions),
    )
    personal_data = detect_personal_data(source_model.tables)
    stages = build_completed_stages(
        {
            "resolve_digest": output.resolved_image_digest or pinned_digest,
            "verify_access": (
                "registry credentials verified"
                if registry_auth is not None
                else f"{output.probe_source} access verified"
            ),
            "detect_runtime": f"detected {validated_runtime.value}",
            "inspect_schema": (
                f"{len(source_model.tables)} tables, {len(tools)} tools, "
                f"{len(personal_data)} personal data columns"
            ),
        }
    )
    inspection = ContainerImageInspection(
        image_ref=validated_ref,
        runtime=validated_runtime,
        probe_source=output.probe_source,
        resolved_image_digest=output.resolved_image_digest,
        source_model=source_model,
        table_row_counts=dict(output.table_row_counts),
        tool_definitions=tools,
        personal_data=personal_data,
        schema_sql=output.schema_sql,
        stages=stages,
        not_read=default_not_read_items(),
    )
    if output.probe_source == "docker" and output.resolved_image_digest:
        inspection.mark_docker_verified(output.resolved_image_digest)
    return inspection
