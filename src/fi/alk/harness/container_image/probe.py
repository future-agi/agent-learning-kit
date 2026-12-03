"""Isolated container image probing and local fixture probing."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import threading
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, IO, Protocol

from . import ddl_introspect, sqlite_introspect
from .models import (
    SUPPORTED_RUNTIMES_TEXT,
    ColumnInfo,
    ContainerImageError,
    ContainerImageInspection,
    ContainerRuntime,
    ImageProbeOutput,
    InspectionStageId,
    RegistryAuth,
    RelationshipInfo,
    TableInfo,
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

_AUTH_ERROR_PATTERNS = (
    "unauthorized",
    "authentication required",
    "pull access denied",
    "denied: requested access",
    "no basic auth credentials",
    "access denied",
    "credentials required",
)
_NOT_FOUND_ERROR_PATTERNS = (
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


def _classify_docker_failure(
    detail: str,
    *,
    default_stage: InspectionStageId,
    default_code: str = "image_probe_failed",
) -> tuple[str, InspectionStageId]:
    """Classify Docker CLI / sandbox stderr into structured contract error codes."""
    lowered = detail.lower()
    if any(pat in lowered for pat in _AUTH_ERROR_PATTERNS):
        return "private_registry_auth_required", "verify_access"
    if any(pat in lowered for pat in _NOT_FOUND_ERROR_PATTERNS):
        return "image_not_found", "resolve_digest"
    if any(pat in lowered for pat in _NETWORK_REFUSED_PATTERNS):
        return "network_refused", "inspect_schema"
    return default_code, default_stage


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
) -> tuple[int, str, str]:
    """Run ``cmd`` via ``Popen`` with streaming byte caps on stdout and stderr."""
    popen_kwargs: dict[str, Any] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
    }
    if env is not None:
        popen_kwargs["env"] = dict(env)

    try:
        proc = subprocess.Popen(  # nosec B603 — strict list-args only, never shell=True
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


def extract_sqlite_schema(
    db_path: Path,
) -> tuple[list[TableInfo], list[RelationshipInfo], str]:
    """Read SQLite table metadata, FKs, and parent-first DDL read-only with ``immutable=1``.

    Delegates directly to the shared stdlib-only ``sqlite_introspect`` module.
    """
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

    tables = [
        TableInfo(
            name=item["name"],
            columns=[ColumnInfo.model_validate(col) for col in item["columns"]],
            row_count=item["row_count"],
        )
        for item in raw["tables"]
    ]
    relationships = [
        RelationshipInfo.model_validate(rel) for rel in raw["relationships"]
    ]
    return tables, relationships, str(raw["schema_sql"])


def extract_ddl_schema(
    *,
    ddl_path: Path | Sequence[Path] | None = None,
    ddl_sql: str | None = None,
    explicit_row_counts: Mapping[str, int] | None = None,
) -> tuple[list[TableInfo], list[RelationshipInfo], str]:
    """Parse Postgres/MySQL DDL files or SQL text without reading raw row values."""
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

    tables = [
        TableInfo(
            name=item["name"],
            columns=[ColumnInfo.model_validate(col) for col in item["columns"]],
            row_count=item["row_count"],
        )
        for item in raw["tables"]
    ]
    relationships = [
        RelationshipInfo.model_validate(rel) for rel in raw["relationships"]
    ]
    return tables, relationships, str(raw["schema_sql"])


def build_isolated_docker_args(
    image_ref: str,
    *,
    entrypoint_cmd: Sequence[str],
    user: str = "65534:65534",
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
    return [
        "docker",
        "run",
        "--rm",
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--pids-limit=128",
        "--memory=512m",
        "--cpus=1",
        "--user",
        user,
        "--entrypoint",
        entrypoint_cmd[0],
        validated_ref,
        *entrypoint_cmd[1:],
    ]


def verify_docker_image_digest(
    image_ref: str,
    *,
    timeout_seconds: float = 30.0,
    env: Mapping[str, str] | None = None,
    registry_auth: RegistryAuth | None = None,
) -> str:
    """Verify via ``docker image inspect`` that a local/pulled image matches its pinned digest."""
    validated_ref = validate_pinned_image_ref(image_ref)
    expected_digest = validated_ref.split("@", 1)[1]
    cmd = ["docker", "image", "inspect", validated_ref]
    returncode, stdout, stderr = _run_capped_subprocess(
        cmd,
        timeout_seconds=timeout_seconds,
        max_stdout_bytes=_DEFAULT_MAX_OUTPUT_BYTES,
        label="docker image inspect",
        env=env,
        stage="resolve_digest",
        registry_auth=registry_auth,
    )

    if returncode != 0:
        raw_detail = (stderr or stdout or "").strip()
        code, stage = _classify_docker_failure(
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


class ImageProbeRunner(Protocol):
    def probe(self, image_ref: str, runtime: ContainerRuntime) -> ImageProbeOutput: ...


class DockerImageProbeRunner:
    """Default probe runner invoking Docker with strict isolation flags."""

    def __init__(
        self,
        *,
        db_path: str | None = None,
        ddl_path: str | None = None,
        openapi_path: str | None = None,
        mcp_tools_path: str | None = None,
        registry_auth: RegistryAuth | None = None,
        pull: bool = True,
        timeout_seconds: float = 60.0,
        max_output_bytes: int = _DEFAULT_MAX_OUTPUT_BYTES,
        user: str = "65534:65534",
    ) -> None:
        self.db_path = db_path
        self.ddl_path = ddl_path
        self.openapi_path = openapi_path
        self.mcp_tools_path = mcp_tools_path
        self.registry_auth = registry_auth
        self.pull = pull
        self.timeout_seconds = timeout_seconds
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
            code, stage = _classify_docker_failure(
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

        args = build_isolated_docker_args(
            validated_ref,
            entrypoint_cmd=[
                "python3",
                "-I",
                "-c",
                _INTROSPECT_SOURCE,
                json.dumps(config),
            ],
            user=self.user,
        )
        returncode, stdout, stderr = _run_capped_subprocess(
            args,
            timeout_seconds=self.timeout_seconds,
            max_stdout_bytes=self.max_output_bytes,
            label="container inspection",
            stage="inspect_schema",
            registry_auth=self.registry_auth,
        )

        if returncode != 0:
            raw_detail = (stderr or stdout or "").strip()
            code, stage = _classify_docker_failure(
                raw_detail, default_stage="inspect_schema"
            )
            detail = f"isolated container inspection failed ({returncode}): {raw_detail}"
            raise ContainerImageError(
                code,
                detail,
                failed_stage=stage,
                stages=build_failed_stages(stage, detail),
            )
        try:
            payload = json.loads(stdout)
        except (ValueError, RecursionError) as exc:
            detail = f"container inspection emitted invalid JSON: {exc}"
            raise ContainerImageError(
                "image_probe_failed",
                detail,
                failed_stage="inspect_schema",
                stages=build_failed_stages("inspect_schema", detail),
            ) from exc
        if not isinstance(payload, dict):
            detail = "container inspection output must be a JSON object"
            raise ContainerImageError(
                "image_probe_failed",
                detail,
                failed_stage="inspect_schema",
                stages=build_failed_stages("inspect_schema", detail),
            )
        if payload.get("errors"):
            joined = "; ".join(str(e) for e in payload["errors"])
            code, stage = _classify_docker_failure(
                joined, default_stage="inspect_schema"
            )
            detail = f"container inspection reported errors: {joined}"
            raise ContainerImageError(
                code,
                detail,
                failed_stage=stage,
                stages=build_failed_stages(stage, detail),
            )

        try:
            return ImageProbeOutput.model_validate(
                {
                    **payload,
                    "probe_source": "docker",
                    "resolved_image_digest": resolved_digest,
                }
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
        tables: list[TableInfo] = []
        relationships: list[RelationshipInfo] = []
        schema_sql = self.schema_sql
        if self.sqlite_path is not None:
            tables, relationships, schema_sql = extract_sqlite_schema(self.sqlite_path)
        elif self.ddl_path is not None or self.ddl_sql is not None:
            tables, relationships, schema_sql = extract_ddl_schema(
                ddl_path=self.ddl_path,
                ddl_sql=self.ddl_sql,
                explicit_row_counts=self.row_counts,
            )
        return ImageProbeOutput(
            tables=tables,
            relationships=relationships,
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
) -> ContainerImageInspection:
    """Validate and inspect a pinned container image without reading raw data rows."""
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
    )
    output = probe_runner.probe(validated_ref, validated_runtime)
    _verify_detected_runtime(validated_runtime, output)

    openapi_tools = (
        parse_openapi_tools(output.openapi_spec)
        if output.openapi_spec is not None
        else []
    )
    mcp_tools = (
        parse_mcp_tools(output.mcp_tools)
        if output.mcp_tools is not None
        and validated_runtime is ContainerRuntime.SQLITE_MCP
        else []
    )
    tools = merge_discovered_tools(output.tools, openapi_tools, mcp_tools)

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

    personal_data = detect_personal_data(output.tables)
    stages = build_completed_stages(
        {
            "resolve_digest": output.resolved_image_digest
            or validated_ref.split("@", 1)[1],
            "verify_access": (
                "registry credentials verified"
                if registry_auth is not None
                else f"{output.probe_source} access verified"
            ),
            "detect_runtime": f"detected {validated_runtime.value}",
            "inspect_schema": (
                f"{len(output.tables)} tables, {len(tools)} tools, "
                f"{len(personal_data)} personal data columns"
            ),
        }
    )
    return ContainerImageInspection(
        image_ref=validated_ref,
        runtime=validated_runtime,
        probe_source=output.probe_source,
        resolved_image_digest=output.resolved_image_digest,
        tables=list(output.tables),
        tools=tools,
        personal_data=personal_data,
        relationships=list(output.relationships),
        schema_sql=output.schema_sql,
        stages=stages,
        not_read=default_not_read_items(),
    )
