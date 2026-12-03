"""Isolated container image probing and local fixture probing."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, IO, Protocol

from . import sqlite_introspect
from .models import (
    ColumnInfo,
    ContainerImageError,
    ContainerImageInspection,
    ContainerRuntime,
    ImageProbeOutput,
    RelationshipInfo,
    TableInfo,
    validate_pinned_image_ref,
    validate_runtime,
)
from .parsers import merge_discovered_tools, parse_mcp_tools, parse_openapi_tools
from .pii import detect_personal_data

_DEFAULT_MAX_OUTPUT_BYTES = 10 * 1024 * 1024  # 10 MiB
_MAX_STDERR_BYTES = 65_536
_READ_CHUNK_BYTES = 16_384
_INTROSPECT_SOURCE = Path(sqlite_introspect.__file__).read_text(encoding="utf-8")


def _run_capped_subprocess(
    cmd: list[str],
    *,
    timeout_seconds: float,
    max_stdout_bytes: int,
    max_stderr_bytes: int = _MAX_STDERR_BYTES,
    label: str = "container inspection",
) -> tuple[int, str, str]:
    """Run ``cmd`` via ``Popen`` with streaming byte caps on stdout and stderr."""
    try:
        proc = subprocess.Popen(  # nosec B603 — strict list-args only, never shell=True
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise ContainerImageError(
            "image_probe_failed", "docker CLI is not available on PATH"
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
        raise ContainerImageError(
            "image_probe_failed",
            f"{label} timed out after {timeout_seconds}s",
            retryable=True,
        ) from exc

    t_out.join(timeout=5.0)
    t_err.join(timeout=5.0)

    if overflow.is_set():
        raise ContainerImageError(
            "image_probe_failed",
            f"{label} stdout exceeded cap (> {max_stdout_bytes} bytes)",
        )

    return (
        returncode,
        stdout_buf.decode("utf-8", errors="replace"),
        stderr_buf.decode("utf-8", errors="replace"),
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
        raise ContainerImageError(
            "image_schema_invalid",
            f"failed reading SQLite schema from {db_path}: {exc}",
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
        )
    if not isinstance(user, str) or not user.strip() or "\x00" in user:
        raise ContainerImageError(
            "image_probe_failed", "user must be a non-empty uid:gid specification"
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
        "--user",
        user,
        "--entrypoint",
        entrypoint_cmd[0],
        validated_ref,
        *entrypoint_cmd[1:],
    ]


def verify_docker_image_digest(image_ref: str, *, timeout_seconds: float = 30.0) -> str:
    """Verify via ``docker image inspect`` that a local/pulled image matches its pinned digest."""
    validated_ref = validate_pinned_image_ref(image_ref)
    expected_digest = validated_ref.split("@", 1)[1]
    cmd = ["docker", "image", "inspect", validated_ref]
    returncode, stdout, stderr = _run_capped_subprocess(
        cmd,
        timeout_seconds=timeout_seconds,
        max_stdout_bytes=_DEFAULT_MAX_OUTPUT_BYTES,
        label="docker image inspect",
    )

    if returncode != 0:
        detail = (stderr or stdout or "").strip()
        raise ContainerImageError(
            "image_probe_failed",
            f"docker image inspect failed ({returncode}): {detail}",
        )
    try:
        inspected = json.loads(stdout)
    except (ValueError, RecursionError) as exc:
        raise ContainerImageError(
            "image_probe_failed",
            f"docker image inspect returned invalid JSON: {exc}",
        ) from exc
    if (
        not isinstance(inspected, list)
        or len(inspected) != 1
        or not isinstance(inspected[0], dict)
    ):
        raise ContainerImageError(
            "image_probe_failed",
            "docker image inspect returned unexpected payload shape",
        )

    repo_digests = inspected[0].get("RepoDigests") or []
    for entry in repo_digests:
        if isinstance(entry, str) and entry.endswith(f"@{expected_digest}"):
            return entry
    raise ContainerImageError(
        "image_digest_mismatch",
        f"resolved RepoDigests {repo_digests!r} do not match pinned digest {expected_digest}",
    )


class ImageProbeRunner(Protocol):
    def probe(self, image_ref: str, runtime: ContainerRuntime) -> ImageProbeOutput: ...


class DockerImageProbeRunner:
    """Default probe runner invoking Docker with strict isolation flags."""

    def __init__(
        self,
        *,
        db_path: str | None = None,
        openapi_path: str | None = None,
        mcp_tools_path: str | None = None,
        timeout_seconds: float = 60.0,
        max_output_bytes: int = _DEFAULT_MAX_OUTPUT_BYTES,
        user: str = "65534:65534",
    ) -> None:
        self.db_path = db_path
        self.openapi_path = openapi_path
        self.mcp_tools_path = mcp_tools_path
        self.timeout_seconds = timeout_seconds
        self.max_output_bytes = max_output_bytes
        self.user = user

    def probe(self, image_ref: str, runtime: ContainerRuntime) -> ImageProbeOutput:
        validated_ref = validate_pinned_image_ref(image_ref)
        validate_runtime(runtime)

        resolved_digest = verify_docker_image_digest(
            validated_ref, timeout_seconds=min(self.timeout_seconds, 30.0)
        )
        config: dict[str, Any] = {}
        if self.db_path:
            config["db_path"] = self.db_path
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
        )

        if returncode != 0:
            detail = (stderr or stdout or "").strip()
            raise ContainerImageError(
                "image_probe_failed",
                f"isolated container inspection failed ({returncode}): {detail}",
            )
        try:
            payload = json.loads(stdout)
        except (ValueError, RecursionError) as exc:
            raise ContainerImageError(
                "image_probe_failed",
                f"container inspection emitted invalid JSON: {exc}",
            ) from exc
        if not isinstance(payload, dict):
            raise ContainerImageError(
                "image_probe_failed",
                "container inspection output must be a JSON object",
            )
        if payload.get("errors"):
            raise ContainerImageError(
                "image_probe_failed",
                f"container inspection reported errors: {'; '.join(str(e) for e in payload['errors'])}",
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
            raise ContainerImageError(
                "image_probe_failed",
                f"container inspection output failed schema validation: {exc}",
            ) from exc


class LocalFixtureProbeRunner:
    """Injectable probe runner backed by local SQLite/OpenAPI/MCP fixture files."""

    def __init__(
        self,
        *,
        sqlite_path: Path | None = None,
        openapi_spec: Mapping[str, Any] | None = None,
        mcp_tools: Sequence[Mapping[str, Any]] | None = None,
        schema_sql: str = "",
    ) -> None:
        self.sqlite_path = Path(sqlite_path) if sqlite_path is not None else None
        self.openapi_spec = dict(openapi_spec) if openapi_spec is not None else None
        self.mcp_tools = (
            [dict(item) for item in mcp_tools] if mcp_tools is not None else None
        )
        self.schema_sql = schema_sql

    def probe(self, image_ref: str, runtime: ContainerRuntime) -> ImageProbeOutput:
        validate_pinned_image_ref(image_ref)
        validate_runtime(runtime)
        tables: list[TableInfo] = []
        relationships: list[RelationshipInfo] = []
        schema_sql = self.schema_sql
        if self.sqlite_path is not None:
            tables, relationships, schema_sql = extract_sqlite_schema(self.sqlite_path)
        return ImageProbeOutput(
            tables=tables,
            relationships=relationships,
            schema_sql=schema_sql,
            openapi_spec=self.openapi_spec,
            mcp_tools=self.mcp_tools,
            probe_source="fixture",
            resolved_image_digest=None,
        )


def inspect_container_image(
    image_ref: str,
    runtime: str | ContainerRuntime,
    *,
    runner: ImageProbeRunner | None = None,
    db_path: str | None = None,
    openapi_path: str | None = None,
    mcp_tools_path: str | None = None,
) -> ContainerImageInspection:
    """Validate and inspect a pinned container image without reading raw data rows."""
    validated_ref = validate_pinned_image_ref(image_ref)
    validated_runtime = validate_runtime(runtime)
    probe_runner = runner or DockerImageProbeRunner(
        db_path=db_path,
        openapi_path=openapi_path,
        mcp_tools_path=mcp_tools_path,
    )
    output = probe_runner.probe(validated_ref, validated_runtime)

    openapi_tools = (
        parse_openapi_tools(output.openapi_spec)
        if output.openapi_spec is not None
        else []
    )
    mcp_tools = (
        parse_mcp_tools(output.mcp_tools) if output.mcp_tools is not None else []
    )
    tools = merge_discovered_tools(output.tools, openapi_tools, mcp_tools)

    if not output.tables or not tools:
        missing = [
            label
            for label, items in (("tables", output.tables), ("tools", tools))
            if not items
        ]
        raise ContainerImageError(
            "container_world_empty",
            f"container inspection discovered no {' or '.join(missing)}; cannot build an empty world",
        )

    personal_data = detect_personal_data(output.tables)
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
    )
