"""Staged container-image inspection loading for hosted design sandboxes."""

from __future__ import annotations

import hashlib
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..releases import ReleaseError
from .models import TRUSTED_PROBE_SOURCES, ContainerImageInspection

CONTAINER_IMAGE = "container-image.json"


def container_image_file(workspace: Path) -> Path:
    """Path of the controller-staged inspection beside ``ready_marker`` (``/work/container-image.json``)."""
    return workspace.parent / CONTAINER_IMAGE


class ContainerImageRef(BaseModel):
    """Compact integrity reference carried in ``metadata.design.container_image``."""

    model_config = ConfigDict(extra="ignore")

    inspection_id: str = Field(min_length=1)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    image_ref: str = Field(min_length=1)
    resolved_image_digest: str = Field(min_length=1)


def load_hosted_container_image(
    workspace: Path,
    ref: ContainerImageRef,
) -> ContainerImageInspection:
    """Load and verify the controller-staged inspection file against ``ref``.

    Never trusts workspace copies (the builder has file tools in the world stage).
    Raises ``ReleaseError`` on every failure so ``run_hosted`` records ``result.json`` cleanly.
    """
    path = container_image_file(workspace)
    try:
        body = path.read_bytes()
    except OSError as exc:
        raise ReleaseError(
            "container_image_invalid",
            f"cannot read staged container image inspection {path}: {exc}",
        ) from exc

    actual_sha = hashlib.sha256(body).hexdigest()
    if actual_sha != ref.sha256:
        raise ReleaseError(
            "container_image_invalid",
            "staged inspection does not match the job",
        )

    try:
        inspection = ContainerImageInspection.model_validate_json(body)
    except ValidationError as exc:
        raise ReleaseError(
            "container_image_invalid",
            f"staged container image inspection is invalid: {exc}",
        ) from exc

    if inspection.probe_source not in TRUSTED_PROBE_SOURCES:
        raise ReleaseError(
            "fixture_seal_refused",
            "refusing to build from a fixture probe; real container image inspection is required",
        )

    if (
        inspection.image_ref != ref.image_ref
        or inspection.resolved_image_digest != ref.resolved_image_digest
    ):
        raise ReleaseError(
            "container_image_invalid",
            "staged inspection image reference or digest does not match the job",
        )

    # Attested: the platform inspected the image live via Docker or OCI registry and bound
    # the staged file's sha256 into the controller-written job payload.
    inspection.mark_docker_verified(inspection.resolved_image_digest)
    return inspection


__all__ = [
    "CONTAINER_IMAGE",
    "ContainerImageRef",
    "container_image_file",
    "load_hosted_container_image",
]
