"""Builder, strict validator, and atomic I/O for ``upstream.lock.json`` sidecars."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any

import jsonschema

import fi.alk

from .contracts import (
    PIN_SCHEMA_ID,
    PIN_SCHEMA_PATH,
    UPSTREAM_LOCK_FILENAME,
    Ecosystem,
    ImportErrorCode,
    SourceKind,
    StorageTier,
    UpstreamImportError,
    UpstreamRef,
)

__all__ = [
    "build_pin_sidecar",
    "read_pin_sidecar",
    "validate_pin_sidecar",
    "write_pin_sidecar",
]


@lru_cache(maxsize=1)
def _load_pin_schema() -> dict[str, Any]:
    return json.loads(PIN_SCHEMA_PATH.read_text(encoding="utf-8"))


def _default_alk_version() -> str:
    raw = str(getattr(fi.alk, "__version__", "") or "0.0.0+unknown").strip()
    return raw[:64] if raw else "0.0.0+unknown"


def _utc_now_rfc3339() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _validate_iso8601_datetime(raw: str) -> None:
    candidate = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError as exc:
        raise UpstreamImportError(
            ImportErrorCode.INTEGRITY_MISMATCH,
            f"Invalid imported_at RFC 3339 timestamp {raw!r}: {exc}",
            "Use an ISO-8601 / RFC 3339 UTC timestamp such as '2026-12-28T08:00:00Z'.",
            exit_code=2,
        ) from exc
    if parsed.tzinfo is None:
        raise UpstreamImportError(
            ImportErrorCode.INTEGRITY_MISMATCH,
            f"imported_at timestamp {raw!r} must include a timezone offset or 'Z'.",
            "Use a UTC RFC 3339 timestamp such as '2026-12-28T08:00:00Z'.",
            exit_code=2,
        )


def _error_code_for_schema_error(exc: jsonschema.ValidationError) -> ImportErrorCode:
    path_parts = [str(part) for part in exc.absolute_path]
    if path_parts and path_parts[0] == "revision":
        return ImportErrorCode.FLOATING_REF
    if path_parts and path_parts[0] == "oci_digests":
        return ImportErrorCode.DIGEST_REQUIRED
    if path_parts and path_parts[0] in ("repo", "subpath"):
        return ImportErrorCode.PATH_UNSAFE
    return ImportErrorCode.INTEGRITY_MISMATCH


def validate_pin_sidecar(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Validate a ``futureagi.env-upstream-pin.v1`` payload against schema and pin invariants.

    Checks:
    1. Full JSON Schema validation against ``PIN_SCHEMA_PATH`` (no extra fields).
    2. Fail-closed ``UpstreamRef`` validation (40-hex SHA, safe subpath, pinned OCI digests).
    3. ``revision`` appears inside ``upstream_url``.
    4. ``revision`` appears inside ``license["source_url"]``.
    5. ``imported_at`` is a valid timezone-aware RFC 3339 timestamp.
    """
    if not isinstance(payload, Mapping):
        raise UpstreamImportError(
            ImportErrorCode.INTEGRITY_MISMATCH,
            f"{UPSTREAM_LOCK_FILENAME} must be a JSON object.",
            "Re-import the upstream environment to regenerate a valid upstream.lock.json.",
            exit_code=2,
        )

    normalized: dict[str, Any] = dict(payload)
    if isinstance(normalized.get("oci_digests"), Mapping):
        normalized["oci_digests"] = dict(normalized["oci_digests"])
    if isinstance(normalized.get("license"), Mapping):
        normalized["license"] = dict(normalized["license"])

    schema = _load_pin_schema()
    validator = jsonschema.Draft202012Validator(
        schema,
        format_checker=jsonschema.FormatChecker(),
    )
    try:
        validator.validate(normalized)
    except jsonschema.ValidationError as exc:
        code = _error_code_for_schema_error(exc)
        loc = ".".join(str(part) for part in exc.absolute_path) or "<root>"
        raise UpstreamImportError(
            code,
            f"Invalid {UPSTREAM_LOCK_FILENAME} at {loc}: {exc.message}",
            "Re-import from a strictly pinned upstream reference to regenerate upstream.lock.json.",
            exit_code=2,
        ) from exc

    # Re-validate via UpstreamRef to enforce safe subpath traversal and OCI invariants.
    ref = UpstreamRef(
        ecosystem=Ecosystem(normalized["ecosystem"]),
        source_kind=SourceKind(normalized["source_kind"]),
        repo=normalized["repo"],
        revision=normalized["revision"],
        subpath=normalized["subpath"],
        oci_digests=normalized["oci_digests"],
    )

    upstream_url = str(normalized["upstream_url"])
    license_source_url = str(normalized["license"]["source_url"])
    if ref.revision not in upstream_url:
        raise UpstreamImportError(
            ImportErrorCode.INTEGRITY_MISMATCH,
            f"{UPSTREAM_LOCK_FILENAME} upstream_url {upstream_url!r} does not contain pinned revision {ref.revision!r}.",
            "Pin upstream_url to the exact 40-char commit SHA revision.",
            exit_code=2,
        )
    if ref.revision not in license_source_url:
        raise UpstreamImportError(
            ImportErrorCode.INTEGRITY_MISMATCH,
            f"{UPSTREAM_LOCK_FILENAME} license.source_url {license_source_url!r} does not contain pinned revision {ref.revision!r}.",
            "Pin license.source_url to the exact 40-char commit SHA revision.",
            exit_code=2,
        )

    _validate_iso8601_datetime(str(normalized["imported_at"]))
    return normalized


def build_pin_sidecar(
    ref: UpstreamRef,
    *,
    license_spdx: str,
    tier: StorageTier,
    alk_version: str | None = None,
    imported_at: str | None = None,
    license_source_url: str | None = None,
) -> dict[str, Any]:
    """Construct and validate a ``futureagi.env-upstream-pin.v1`` sidecar payload."""
    resolved_version = _default_alk_version() if alk_version is None else alk_version
    resolved_imported_at = _utc_now_rfc3339() if imported_at is None else imported_at
    resolved_license_url = (
        ref.upstream_url if license_source_url is None else license_source_url
    )

    payload: dict[str, Any] = {
        "schema": PIN_SCHEMA_ID,
        "ecosystem": ref.ecosystem.value,
        "source_kind": ref.source_kind.value,
        "repo": ref.repo,
        "revision": ref.revision,
        "subpath": ref.subpath,
        "oci_digests": dict(ref.oci_digests),
        "upstream_url": ref.upstream_url,
        "license": {
            "spdx": license_spdx,
            "source_url": resolved_license_url,
        },
        "tier": int(StorageTier(tier)),
        "imported_at": resolved_imported_at,
        "alk_version": resolved_version,
    }
    return validate_pin_sidecar(payload)


def _resolve_sidecar_path(path: Path) -> Path:
    resolved = Path(path)
    if resolved.name == UPSTREAM_LOCK_FILENAME:
        return resolved
    return resolved / UPSTREAM_LOCK_FILENAME


def write_pin_sidecar(dest: Path, payload: Mapping[str, Any]) -> Path:
    """Validate and atomically write ``upstream.lock.json`` into ``dest``."""
    validated = validate_pin_sidecar(payload)
    target = _resolve_sidecar_path(dest)
    if target.is_symlink():
        raise UpstreamImportError(
            ImportErrorCode.PATH_UNSAFE,
            f"Refusing to overwrite symlink sidecar path: {target}",
            "Remove the symlink and write upstream.lock.json as a regular file.",
            exit_code=2,
        )
    target.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(validated, indent=2, sort_keys=True) + "\n"

    fd, tmp_name = tempfile.mkstemp(
        prefix=".upstream-lock-",
        suffix=".tmp",
        dir=str(target.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    return target


def read_pin_sidecar(pkg_dir: Path) -> dict[str, Any]:
    """Read and strictly validate ``upstream.lock.json`` from ``pkg_dir``."""
    target = _resolve_sidecar_path(pkg_dir)
    if target.is_symlink():
        raise UpstreamImportError(
            ImportErrorCode.PATH_UNSAFE,
            f"Refusing symlink sidecar file: {target}",
            "Replace the symlink with a regular upstream.lock.json file.",
            exit_code=2,
        )
    if not target.is_file():
        raise UpstreamImportError(
            ImportErrorCode.INTEGRITY_MISMATCH,
            f"Sidecar file {UPSTREAM_LOCK_FILENAME} not found in {pkg_dir}.",
            "Re-import the environment to produce upstream.lock.json.",
            exit_code=2,
        )

    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise UpstreamImportError(
            ImportErrorCode.INTEGRITY_MISMATCH,
            f"Could not parse {UPSTREAM_LOCK_FILENAME}: {exc}",
            "Re-import the environment to regenerate a valid upstream.lock.json.",
            exit_code=2,
        ) from exc

    return validate_pin_sidecar(raw)
