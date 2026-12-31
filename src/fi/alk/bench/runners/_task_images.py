"""Digest-pinned image reference parsing and sealed E2B template map resolution (C7).

All image-backed Harbor tasks resolve to pre-built, certified E2B templates via a
seal-time ``environment/image_map.json`` (``futureagi.task-image-map.v1``). No
container daemon or image build is ever invoked at serve time (INV-6).
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .._errors import BenchError

TASK_IMAGE_MAP_SCHEMA = "futureagi.task-image-map.v1"

# Strict digest-pinned OCI image reference: optional registry[:port]/path + repo@sha256:<64hex>.
# Moving tags (e.g. ``python:3.12-slim``, ``repo:latest``) never match.
IMAGE_REF_RE = re.compile(
    r"^(?P<repo>(?:[a-z0-9](?:[a-z0-9._-]*[a-z0-9])?(?::[0-9]+)?/)*"
    r"[a-z0-9._-]+(?:/[a-z0-9._-]+)*)@sha256:(?P<digest>[0-9a-f]{64})$"
)

_FROM_RE = re.compile(
    r"^\s*FROM\s+(?:--platform=\S+\s+)?(\S+)", re.IGNORECASE | re.MULTILINE
)


@dataclass(frozen=True)
class TaskImage:
    """A digest-pinned image reference resolved to a certified E2B template build."""

    reference: str          # repo@sha256:<64hex> — digest-pinned, always
    template_name: str      # the E2B template that provides it
    template_build_id: str  # the build that was certified
    provenance: str         # "task_toml" | "dockerfile_from" | "image_map"


def is_pinned_image_ref(reference: str) -> bool:
    """Return True iff ``reference`` is a digest-pinned ``repo@sha256:<64hex>`` ref."""
    if not isinstance(reference, str):
        return False
    return IMAGE_REF_RE.match(reference.strip()) is not None


def validate_pinned_image_ref(reference: str, *, context: str = "") -> str:
    """Validate that ``reference`` is digest-pinned, else raise ``BenchError``."""
    cleaned = str(reference or "").strip()
    if not is_pinned_image_ref(cleaned):
        ctx = f" ({context})" if context else ""
        raise BenchError(
            f"harbor_image_not_pinned: image reference {cleaned!r}{ctx} must be pinned "
            "by immutable @sha256:<64hex> digest (moving tags are refused)"
        )
    return cleaned


def _parse_dockerfile_from_text(text: str) -> str | None:
    match = _FROM_RE.search(text)
    if match is None:
        return None
    image = match.group(1).strip()
    return image or None


def parse_required_image(
    task_dir: Path,
    toml_doc: Mapping[str, Any],
    *,
    allow_unpinned_dockerfile: bool = False,
) -> str | None:
    """Parse a Harbor task's required image reference.

    Checks ``[environment].docker_image`` first (F-2), then falls back to
    ``environment/Dockerfile`` ``FROM``.

    ``[environment].docker_image`` is ALWAYS required to be digest-pinned
    (``@sha256:<64hex>``); any tag-only reference raises
    ``BenchError("harbor_image_not_pinned: ...")``.

    By default ``environment/Dockerfile`` ``FROM`` is also required to be
    digest-pinned. Callers loading legacy ``setup.tar.gz``-backed or
    unserved-detection-only Harbor fixtures may pass
    ``allow_unpinned_dockerfile=True``; even then, :func:`resolve_task_image`
    and :func:`build_image_map_payload` still strictly refuse any unpinned
    reference so moving tags can never be served as image-backed tasks.
    """
    env_section = toml_doc.get("environment")
    if isinstance(env_section, Mapping):
        raw_toml_img = env_section.get("docker_image")
        if raw_toml_img is not None:
            if not isinstance(raw_toml_img, str) or not raw_toml_img.strip():
                raise BenchError(
                    "harbor_image_not_pinned: [environment].docker_image must be a "
                    "non-empty digest-pinned image reference"
                )
            return validate_pinned_image_ref(
                raw_toml_img, context="[environment].docker_image"
            )

    dockerfile_path = Path(task_dir) / "environment" / "Dockerfile"
    if dockerfile_path.is_file() and not dockerfile_path.is_symlink():
        raw_from = _parse_dockerfile_from_text(
            dockerfile_path.read_text(encoding="utf-8", errors="replace")
        )
        if raw_from is None:
            return None
        if allow_unpinned_dockerfile:
            return raw_from
        return validate_pinned_image_ref(raw_from, context="environment/Dockerfile FROM")

    return None


def _extract_image_entries(image_map: Mapping[str, Any]) -> Mapping[str, Any]:
    """Return the ``{reference: entry}`` mapping from a raw map or envelope."""
    if not image_map:
        return {}
    if "images" in image_map and isinstance(image_map["images"], Mapping):
        schema = image_map.get("schema_version")
        if schema is not None and schema != TASK_IMAGE_MAP_SCHEMA:
            raise BenchError(
                f"unsupported task image map schema_version {schema!r}; "
                f"expected {TASK_IMAGE_MAP_SCHEMA!r}"
            )
        return image_map["images"]
    return image_map


def resolve_task_image(
    reference: str,
    image_map: Mapping[str, Any] | None,
    *,
    provenance: str = "image_map",
) -> TaskImage | None:
    """Resolve a digest-pinned ``reference`` via ``image_map``, or return ``None``.

    Returns ``None`` whenever ``image_map`` is empty, ``reference`` is not
    digest-pinned, or ``reference`` has no valid entry — caller reports
    ``bench_image_required`` (INV-5).
    """
    if not reference or not image_map:
        return None
    cleaned = str(reference).strip()
    if not is_pinned_image_ref(cleaned):
        return None

    entries = _extract_image_entries(image_map)
    raw_entry = entries.get(cleaned)
    if raw_entry is None:
        return None
    if isinstance(raw_entry, TaskImage):
        if not is_pinned_image_ref(raw_entry.reference):
            return None
        return raw_entry
    if not isinstance(raw_entry, Mapping):
        return None

    template_name = str(raw_entry.get("template_name") or "").strip()
    template_build_id = str(raw_entry.get("template_build_id") or "").strip()
    if not template_name or not template_build_id:
        return None
    entry_prov = str(raw_entry.get("provenance") or provenance).strip() or provenance
    return TaskImage(
        reference=cleaned,
        template_name=template_name,
        template_build_id=template_build_id,
        provenance=entry_prov,
    )


def build_image_map_payload(
    entries: Mapping[str, TaskImage | Mapping[str, Any]],
    *,
    alk_commit: str = "",
    certified_at: str | None = None,
) -> dict[str, Any]:
    """Build a canonical ``futureagi.task-image-map.v1`` JSON payload for sealing.

    Refuses any unpinned image reference or incomplete template metadata.
    """
    ts = certified_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    images: dict[str, dict[str, str]] = {}
    for raw_ref in sorted(entries.keys()):
        ref = validate_pinned_image_ref(raw_ref, context="image_map")
        raw_val = entries[raw_ref]
        if isinstance(raw_val, TaskImage):
            t_name = raw_val.template_name.strip()
            t_build = raw_val.template_build_id.strip()
            entry_ts = ts
            entry_commit = alk_commit
        elif isinstance(raw_val, Mapping):
            t_name = str(raw_val.get("template_name") or "").strip()
            t_build = str(raw_val.get("template_build_id") or "").strip()
            entry_ts = str(raw_val.get("certified_at") or ts).strip() or ts
            entry_commit = str(raw_val.get("alk_commit") or alk_commit).strip()
        else:
            raise BenchError(f"invalid image_map entry for {ref!r}")
        if not t_name or not t_build:
            raise BenchError(
                f"image_map entry for {ref!r} must specify non-empty "
                "template_name and template_build_id"
            )
        images[ref] = {
            "template_name": t_name,
            "template_build_id": t_build,
            "certified_at": entry_ts,
            "alk_commit": entry_commit,
        }
    return {
        "schema_version": TASK_IMAGE_MAP_SCHEMA,
        "images": images,
    }


def load_image_map(source: Path | str | Mapping[str, Any]) -> dict[str, TaskImage]:
    """Load and validate a ``futureagi.task-image-map.v1`` file or mapping."""
    if isinstance(source, (str, Path)):
        path = Path(source)
        try:
            raw_payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise BenchError(f"failed to load task image map {path}: {exc}") from exc
    elif isinstance(source, Mapping):
        raw_payload = source
    else:
        raise BenchError(
            f"image_map must be a path or mapping, got {type(source).__name__!r}"
        )

    if not isinstance(raw_payload, Mapping):
        raise BenchError("task image map payload must be a JSON object")

    schema = raw_payload.get("schema_version")
    if schema != TASK_IMAGE_MAP_SCHEMA:
        raise BenchError(
            f"unsupported task image map schema_version {schema!r}; "
            f"expected {TASK_IMAGE_MAP_SCHEMA!r}"
        )
    raw_images = raw_payload.get("images")
    if not isinstance(raw_images, Mapping):
        raise BenchError("task image map 'images' field must be an object")

    resolved: dict[str, TaskImage] = {}
    for raw_ref, entry in raw_images.items():
        ref = validate_pinned_image_ref(str(raw_ref), context="image_map.json")
        if not isinstance(entry, Mapping):
            raise BenchError(f"invalid image_map entry for {ref!r}")
        t_name = str(entry.get("template_name") or "").strip()
        t_build = str(entry.get("template_build_id") or "").strip()
        if not t_name or not t_build:
            raise BenchError(
                f"image_map entry for {ref!r} missing template_name or template_build_id"
            )
        resolved[ref] = TaskImage(
            reference=ref,
            template_name=t_name,
            template_build_id=t_build,
            provenance="image_map",
        )
    return resolved


__all__ = [
    "IMAGE_REF_RE",
    "TASK_IMAGE_MAP_SCHEMA",
    "TaskImage",
    "build_image_map_payload",
    "is_pinned_image_ref",
    "load_image_map",
    "parse_required_image",
    "resolve_task_image",
    "validate_pinned_image_ref",
]
