"""Atomic proving and sealing of container image worlds via ``releases.seal_environment_release``."""

from __future__ import annotations

import json
import shutil
import tempfile
from pathlib import Path
from typing import Any

from ..releases import (
    POLICY,
    TOOLS,
    WORLD,
    WORLD_IMPLEMENTATION,
    seal_environment_release,
    world_tool_specs,
)
from ..world.snapshot import restore as restore_world_snapshot
from ..world.snapshot import save as save_world_snapshot
from .models import (
    ContainerImageError,
    ContainerImageInspection,
    validate_release_name,
)
from .proof import prove_snapshot
from .world_builder import compute_world_state_digest, materialize_synthetic_world


def seal_container_world(
    inspection: ContainerImageInspection,
    destination: Path,
    *,
    name: str,
) -> dict[str, Any]:
    """Build, prove, and atomically seal a container world release in one pass.

    Never accepts an external proof: builds the synthetic world once in a sibling
    staging directory, runs all 4 proof checks on that exact snapshot, verifies the
    sealed snapshot matches the proved baseline state digest, delegates sealing
    strictly to ``fi.alk.harness.releases.seal_environment_release``, and atomically
    moves the staged directory into ``destination``.

    Trust boundary: ``inspection.probe_source`` and ``inspection.resolved_image_digest``
    are trusted as produced in-process by ``inspect_container_image`` from the caller;
    untrusted callers must go through ``inspect_container_image`` directly rather than
    deserializing arbitrary ``ContainerImageInspection`` payloads.
    """
    validated_name = validate_release_name(name)
    if not inspection.tables or not inspection.tools:
        missing = [
            label
            for label, items in (
                ("tables", inspection.tables),
                ("tools", inspection.tools),
            )
            if not items
        ]
        raise ContainerImageError(
            "container_world_empty",
            f"cannot seal empty container world (missing {' and '.join(missing)})",
        )

    dest = Path(destination)
    if dest.exists():
        if not dest.is_dir() or any(dest.iterdir()):
            raise ContainerImageError(
                "destination_not_empty",
                f"release destination {dest} already exists and is not empty",
            )

    dest.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{dest.name}.", dir=dest.parent))
    try:
        tool_defs = [
            tool.to_tool_definition().model_dump(mode="json", exclude_none=True)
            for tool in inspection.tools
        ]
        (staging / TOOLS).write_text(
            json.dumps(tool_defs, indent=2) + "\n", encoding="utf-8"
        )
        (staging / POLICY).write_text(
            json.dumps({"rules": []}, indent=2) + "\n", encoding="utf-8"
        )

        world = materialize_synthetic_world(inspection, world_name=validated_name)
        try:
            world.tools = world_tool_specs(staging)
            save_world_snapshot(
                world,
                staging / WORLD,
                notes=f"Materialized from container image {inspection.image_ref}",
                implementation=WORLD_IMPLEMENTATION,
            )
        finally:
            world.close()

        proof = prove_snapshot(inspection, staging / WORLD)
        if not proof.all_passed:
            failed = [check.name for check in proof.checks if not check.passed]
            raise ContainerImageError(
                "container_world_unproved",
                f"refusing to seal unproved container world; failed checks: {', '.join(failed) or 'incomplete'}",
            )

        # Verify the snapshot being sealed matches the proved baseline state digest exactly.
        verify_world = restore_world_snapshot(staging / WORLD)
        try:
            sealed_baseline = compute_world_state_digest(verify_world)
        finally:
            verify_world.close()
        if sealed_baseline != proof.baseline_state_digest:
            raise ContainerImageError(
                "container_world_unproved",
                f"sealed snapshot digest {sealed_baseline} != proved baseline {proof.baseline_state_digest}",
            )

        release = seal_environment_release(
            staging,
            name=validated_name,
            metadata={
                "source_kind": "container_image",
                "image_ref": inspection.image_ref,
                "runtime": inspection.runtime.value,
                "probe": inspection.probe_source,
                "proof": proof.model_dump(mode="json"),
            },
        )

        if dest.exists():
            dest.rmdir()
        staging.rename(dest)
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)

    return {
        "digest": release.digest,
        "name": release.name,
        "release_path": str(dest),
        "tools_count": len(inspection.tools),
        "tables_count": len(inspection.tables),
        "probe_source": inspection.probe_source,
        "proof": proof.model_dump(mode="json"),
    }
