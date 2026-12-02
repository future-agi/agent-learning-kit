"""Tool content masked before it leaves the sandbox (stub: masks nothing yet)."""

from __future__ import annotations

from typing import Any

from .outbound import ArtifactKind

MASKING: dict[ArtifactKind, str] = {}


def named_secret(key: str, value: str) -> bool:
    return False


def mask_call_content(value: Any, secret_values: tuple[str, ...] = ()) -> Any:
    return value


def mask_artifact(
    data: bytes, kind: ArtifactKind, secret_values: tuple[str, ...] = ()
) -> bytes:
    return data
