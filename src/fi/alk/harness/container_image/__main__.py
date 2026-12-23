"""CLI entry point for running container-image inspection and staged validation in a helper sandbox.

Usage:
    python -m fi.alk.harness.container_image --request <path> --output <path>

Reads the JSON request file and immediately unlinks it before executing any network
or inspection logic so ephemeral registry credentials never linger on disk. Writes a
versioned JSON response atomically to ``--output`` and never prints credentials to
stdout or stderr.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from .models import (
    AUTO_RUNTIME,
    ContainerImageError,
    ContainerImageInspection,
    RegistryAuth,
)
from .oci import DEFAULT_OCI_DEADLINE_SECONDS, redact_secrets
from .probe import inspect_container_image
from .world_builder import validate_inspection_schema

REQUEST_VERSION = "container-image.request.v1"
RESPONSE_VERSION = "container-image.response.v1"
_MAX_REQUEST_BYTES = 20 * 1024 * 1024  # 20 MiB


def _extract_raw_secrets(payload: Any) -> list[str]:
    """Collect any raw credential strings from the request dict for redaction."""
    secrets: list[str] = []
    if not isinstance(payload, Mapping):
        return secrets
    raw_auth = payload.get("registry_auth")
    if isinstance(raw_auth, Mapping):
        username = raw_auth.get("username")
        token = raw_auth.get("token")
        if isinstance(token, str) and token:
            secrets.append(token)
            if isinstance(username, str):
                b64 = base64.b64encode(f"{username}:{token}".encode()).decode("ascii")
                secrets.append(b64)
        if isinstance(username, str) and len(username) >= 3:
            secrets.append(username)
    return secrets


def _redact_value(
    value: Any,
    *,
    registry_auth: RegistryAuth | None = None,
    extra_secrets: Sequence[str] = (),
) -> Any:
    if isinstance(value, str):
        return redact_secrets(value, registry_auth, extra_secrets)
    if isinstance(value, list):
        return [
            _redact_value(
                item, registry_auth=registry_auth, extra_secrets=extra_secrets
            )
            for item in value
        ]
    if isinstance(value, dict):
        return {
            str(k): _redact_value(
                v, registry_auth=registry_auth, extra_secrets=extra_secrets
            )
            for k, v in value.items()
        }
    return value


def _error_envelope(
    *,
    operation: str | None,
    code: str,
    message: str,
    stage: str | None = None,
    retryable: bool = False,
    stages: Sequence[Mapping[str, Any]] = (),
    details: Mapping[str, Any] | None = None,
    registry_auth: RegistryAuth | None = None,
    extra_secrets: Sequence[str] = (),
) -> dict[str, Any]:
    return {
        "version": RESPONSE_VERSION,
        "operation": operation,
        "ok": False,
        "error": {
            "code": code,
            "message": redact_secrets(message, registry_auth, extra_secrets),
            "stage": stage,
            "retryable": bool(retryable),
            "stages": _redact_value(
                list(stages),
                registry_auth=registry_auth,
                extra_secrets=extra_secrets,
            ),
            "details": _redact_value(
                dict(details or {}),
                registry_auth=registry_auth,
                extra_secrets=extra_secrets,
            ),
        },
    }


def _atomic_write_json(output_path: Path, payload: Mapping[str, Any]) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    encoded = (
        json.dumps(payload, separators=(",", ":"), sort_keys=False) + "\n"
    ).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{output_path.name}.",
        suffix=".tmp",
        dir=str(output_path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        try:
            os.write(fd, encoded)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp_path, output_path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def execute_request(
    raw_bytes: bytes,
    *,
    purpose: str | None = None,
) -> dict[str, Any]:
    """Parse and execute a ``container-image.request.v1`` JSON payload."""
    if len(raw_bytes) > _MAX_REQUEST_BYTES:
        return _error_envelope(
            operation=None,
            code="invalid_request",
            message=f"request payload exceeds maximum size ({_MAX_REQUEST_BYTES} bytes)",
        )
    try:
        req = json.loads(raw_bytes.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError):
        return _error_envelope(
            operation=None,
            code="invalid_request",
            message="request payload is not valid UTF-8 JSON",
        )

    if not isinstance(req, dict):
        return _error_envelope(
            operation=None,
            code="invalid_request",
            message="request payload must be a JSON object",
        )

    extra_secrets = _extract_raw_secrets(req)
    operation = req.get("operation") if isinstance(req.get("operation"), str) else None

    if req.get("version") != REQUEST_VERSION:
        return _error_envelope(
            operation=operation,
            code="invalid_request",
            message=f"unsupported request version {req.get('version')!r}; expected {REQUEST_VERSION!r}",
            extra_secrets=extra_secrets,
        )

    if operation not in ("inspect", "validate_staged"):
        return _error_envelope(
            operation=operation,
            code="invalid_request",
            message=f"unsupported operation {operation!r}; expected 'inspect' or 'validate_staged'",
            extra_secrets=extra_secrets,
        )

    registry_auth: RegistryAuth | None = None
    try:
        if operation == "inspect":
            raw_image_ref = req.get("image_ref")
            if not isinstance(raw_image_ref, str) or not raw_image_ref.strip():
                return _error_envelope(
                    operation=operation,
                    code="image_ref_invalid",
                    message="image_ref must be a non-empty string",
                    stage="resolve_digest",
                    extra_secrets=extra_secrets,
                )
            raw_auth = req.get("registry_auth")
            if raw_auth is not None:
                if not isinstance(raw_auth, Mapping):
                    return _error_envelope(
                        operation=operation,
                        code="invalid_request",
                        message="registry_auth must be an object when provided",
                        stage="verify_access",
                        extra_secrets=extra_secrets,
                    )
                try:
                    registry_auth = RegistryAuth.model_validate(dict(raw_auth))
                except ValidationError:
                    return _error_envelope(
                        operation=operation,
                        code="invalid_request",
                        message="registry credentials contain invalid or disallowed characters",
                        stage="verify_access",
                        extra_secrets=extra_secrets,
                    )

            backend = req.get("backend", "oci")
            if backend not in ("docker", "oci"):
                return _error_envelope(
                    operation=operation,
                    code="invalid_request",
                    message=f"unsupported backend {backend!r}; expected 'oci' or 'docker'",
                    stage="resolve_digest",
                    registry_auth=registry_auth,
                    extra_secrets=extra_secrets,
                )

            raw_deadline = req.get("deadline_seconds", DEFAULT_OCI_DEADLINE_SECONDS)
            if isinstance(raw_deadline, bool) or not isinstance(
                raw_deadline, (int, float)
            ):
                return _error_envelope(
                    operation=operation,
                    code="invalid_request",
                    message="deadline_seconds must be a positive number",
                    stage="resolve_digest",
                    registry_auth=registry_auth,
                    extra_secrets=extra_secrets,
                )
            deadline_seconds = float(raw_deadline)
            if deadline_seconds <= 0:
                return _error_envelope(
                    operation=operation,
                    code="invalid_request",
                    message="deadline_seconds must be greater than 0",
                    stage="resolve_digest",
                    registry_auth=registry_auth,
                    extra_secrets=extra_secrets,
                )

            runtime = req.get("runtime", AUTO_RUNTIME)
            resolved_purpose = (
                purpose if purpose is not None else req.get("purpose", "world")
            )
            if resolved_purpose not in ("world", "agent"):
                return _error_envelope(
                    operation=operation,
                    code="invalid_request",
                    message=(
                        f"unsupported purpose {resolved_purpose!r}; "
                        "expected 'world' or 'agent'"
                    ),
                    stage="resolve_digest",
                    registry_auth=registry_auth,
                    extra_secrets=extra_secrets,
                )
            inspection = inspect_container_image(
                image_ref=raw_image_ref,
                runtime=runtime,
                purpose=resolved_purpose,
                registry_auth=registry_auth,
                supplied_openapi_spec=req.get("supplied_openapi_spec"),
                supplied_mcp_tools=req.get("supplied_mcp_tools"),
                supplied_schema_sql=req.get("supplied_schema_sql"),
                db_path=req.get("db_path"),
                ddl_path=req.get("ddl_path"),
                openapi_path=req.get("openapi_path"),
                mcp_tools_path=req.get("mcp_tools_path"),
                backend=backend,
                deadline_seconds=deadline_seconds,
            )
            return {
                "version": RESPONSE_VERSION,
                "operation": operation,
                "ok": True,
                "result": inspection.model_dump(mode="json"),
            }

        # operation == "validate_staged"
        raw_staged = req.get("staged_inspection")
        if raw_staged is None:
            return _error_envelope(
                operation=operation,
                code="invalid_request",
                message="staged_inspection is required for validate_staged",
                extra_secrets=extra_secrets,
            )
        if isinstance(raw_staged, str):
            staged = ContainerImageInspection.model_validate_json(raw_staged)
        elif isinstance(raw_staged, Mapping):
            staged = ContainerImageInspection.model_validate(dict(raw_staged))
        else:
            return _error_envelope(
                operation=operation,
                code="invalid_request",
                message="staged_inspection must be a JSON object or JSON string",
                extra_secrets=extra_secrets,
            )
        effective_model, _ = validate_inspection_schema(staged)
        return {
            "version": RESPONSE_VERSION,
            "operation": operation,
            "ok": True,
            "result": {"fingerprint": str(effective_model.fingerprint)},
        }

    except ContainerImageError as exc:
        return _error_envelope(
            operation=operation,
            code=exc.code,
            message=exc.detail,
            stage=exc.failed_stage,
            retryable=exc.retryable,
            stages=[s.model_dump(mode="json") for s in exc.stages],
            registry_auth=registry_auth,
            extra_secrets=extra_secrets,
        )
    except ValidationError as exc:
        code = (
            "container_image_invalid"
            if operation == "validate_staged"
            else "invalid_request"
        )
        return _error_envelope(
            operation=operation,
            code=code,
            message=str(exc),
            stage="inspect_schema" if operation == "validate_staged" else None,
            registry_auth=registry_auth,
            extra_secrets=extra_secrets,
        )
    except Exception as exc:  # noqa: BLE001 - top-level CLI envelope boundary
        return _error_envelope(
            operation=operation,
            code="image_probe_failed",
            message=f"{type(exc).__name__}: {exc}",
            stage="inspect_schema",
            registry_auth=registry_auth,
            extra_secrets=extra_secrets,
        )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m fi.alk.harness.container_image",
        description="Run daemonless container-image inspection or staged validation.",
    )
    parser.add_argument(
        "--request",
        required=True,
        help="Path to container-image.request.v1 JSON file (deleted immediately on read).",
    )
    parser.add_argument(
        "--output",
        required=True,
        help="Path where container-image.response.v1 JSON will be atomically written.",
    )
    parser.add_argument(
        "--purpose",
        choices=("world", "agent"),
        default="world",
        help="Container image inspection purpose ('world' or 'agent', default 'world').",
    )
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    purpose_explicit = any(
        arg == "--purpose" or arg.startswith("--purpose=") for arg in raw_argv
    )
    args = parser.parse_args(raw_argv)

    request_path = Path(args.request)
    output_path = Path(args.output)

    raw_bytes: bytes | None = None
    read_error: str | None = None
    try:
        with request_path.open("rb") as fh:
            raw_bytes = fh.read(_MAX_REQUEST_BYTES + 1)
    except OSError as exc:
        read_error = f"failed reading request file: {exc}"
    finally:
        try:
            request_path.unlink(missing_ok=True)
        except OSError:
            pass

    if read_error is not None or raw_bytes is None:
        response = _error_envelope(
            operation=None,
            code="invalid_request",
            message=read_error or "failed reading request file",
        )
    else:
        response = execute_request(
            raw_bytes,
            purpose=args.purpose if purpose_explicit else None,
        )

    _atomic_write_json(output_path, response)
    return 0 if response.get("ok") is True else 1


if __name__ == "__main__":
    raise SystemExit(main())
