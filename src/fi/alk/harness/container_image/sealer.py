"""Atomic proving and sealing of harness-authored container image worlds and suites."""

from __future__ import annotations

import json
import shutil
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from ..catalogue import CATALOGUE, load_catalogue
from ..folder import check_file_drift, read_all, write_folder
from ..releases import (
    POLICY,
    TOOLS,
    WORLD,
    WORLD_IMPLEMENTATION,
    ReleaseError,
    seal_environment_release,
    seal_suite_release,
    world_tool_specs,
)
from ..scenario import Step
from ..world.snapshot import (
    MANIFEST,
    restore as restore_world_snapshot,
    save as save_world_snapshot,
)
from .models import (
    ContainerImageError,
    ContainerImageInspection,
    validate_release_name,
)
from .proof import prove_snapshot
from .world_builder import (
    compute_world_state_digest,
    validate_authored_world_snapshot,
    validate_inspection_schema,
)

SIMULATOR_PROMPT = "simulator_prompt.md"


def _require_docker_probe(inspection: ContainerImageInspection, *, action: str) -> None:
    if inspection.probe_source != "docker":
        raise ContainerImageError(
            "fixture_seal_refused",
            f"refusing to {action} from a fixture probe; real Docker container image inspection is required",
        )


def _catalogue_metadata(
    inspection: ContainerImageInspection,
    *,
    validated_name: str,
) -> dict[str, Any]:
    title = validated_name.replace("_", " ").title()
    summary = (
        f"Harness-authored world built from pinned {inspection.runtime.value} "
        f"container image ({len(inspection.source_model.tables)} tables, "
        f"{len(inspection.tool_definitions)} tools)."
    )
    return {
        "title": title,
        "summary": summary,
        "channel": "chat",
        "records": dict(inspection.table_row_counts),
        "apps": [],
        "example_requests": [],
    }


def _resolve_authored_world_dir(world_dir: Path) -> Path:
    root = Path(world_dir)
    if (root / MANIFEST).is_file():
        return root
    nested = root / WORLD
    if (nested / MANIFEST).is_file():
        return nested
    return root


def seal_container_world(
    inspection: ContainerImageInspection,
    world_dir: Path,
    destination: Path,
    *,
    name: str,
    reference_steps: Sequence[Step | Mapping[str, Any]] | None = None,
    refusal_step: Step | Mapping[str, Any] | None = None,
    verify_digest: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Prove and atomically seal a harness-authored container world release in one pass.

    Refuses fixture probes in the Python API (not only the CLI), validates the authored
    world snapshot and handler safety, runs all 4 proof checks on the exact staged snapshot,
    verifies the sealed snapshot matches the proved baseline state digest, delegates sealing
    strictly to ``fi.alk.harness.releases.seal_environment_release``, and atomically moves
    the staged directory into ``destination``.
    """
    _require_docker_probe(inspection, action="seal container world")
    validated_name = validate_release_name(name)
    if not inspection.source_model.tables or not inspection.tool_definitions:
        missing = [
            label
            for label, items in (
                ("tables", inspection.source_model.tables),
                ("tools", inspection.tool_definitions),
            )
            if not items
        ]
        raise ContainerImageError(
            "container_world_empty",
            f"cannot seal empty container world (missing {' and '.join(missing)})",
        )

    effective_model, _ = validate_inspection_schema(inspection)
    source_world_dir = _resolve_authored_world_dir(Path(world_dir))
    validate_authored_world_snapshot(inspection, source_world_dir)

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
            tool.model_dump(mode="json", exclude_none=True)
            for tool in inspection.tool_definitions
        ]
        (staging / TOOLS).write_text(
            json.dumps(tool_defs, indent=2) + "\n", encoding="utf-8"
        )

        # Preserve authored policy.json if present alongside the authored world.
        policy_candidates = (Path(world_dir) / POLICY, source_world_dir.parent / POLICY)
        authored_policy = next((p for p in policy_candidates if p.is_file()), None)
        if authored_policy is not None:
            shutil.copyfile(authored_policy, staging / POLICY)
        else:
            (staging / POLICY).write_text(
                json.dumps({"rules": []}, indent=2) + "\n", encoding="utf-8"
            )

        world = restore_world_snapshot(source_world_dir)
        try:
            world.name = validated_name
            world.tools = world_tool_specs(staging)
            save_world_snapshot(
                world,
                staging / WORLD,
                notes=f"Harness-authored from container image {inspection.image_ref}",
                implementation=WORLD_IMPLEMENTATION,
            )
        finally:
            world.close()

        # If caller did not pass reference_steps explicitly, try discovering authored scenarios
        # from the source workspace before proving the staged world.
        resolved_steps = reference_steps
        if resolved_steps is None:
            from .proof import _discover_workspace_steps

            discovered = _discover_workspace_steps(Path(world_dir))
            if discovered:
                resolved_steps = discovered

        proof = prove_snapshot(
            inspection,
            staging / WORLD,
            reference_steps=resolved_steps,
            refusal_step=refusal_step,
            verify_digest=verify_digest,
        )
        if not proof.all_passed:
            failed = [
                f"{check.name} ({check.detail})" if check.detail else check.name
                for check in proof.checks
                if not check.passed
            ]
            raise ContainerImageError(
                "container_world_unproved",
                f"refusing to seal unproved container world; failed checks: {', '.join(failed) or 'incomplete'}",
            )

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
                "resolved_image_digest": inspection.resolved_image_digest,
                "source_model_fingerprint": effective_model.fingerprint,
                "runtime": inspection.runtime.value,
                "probe": inspection.probe_source,
                "inspected_at": inspection.inspected_at,
                "not_read": [
                    item.model_dump(mode="json") for item in inspection.not_read
                ],
                "proof": proof.model_dump(mode="json"),
                "catalogue": _catalogue_metadata(
                    inspection, validated_name=validated_name
                ),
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
        "tools_count": len(inspection.tool_definitions),
        "tables_count": len(effective_model.tables),
        "probe_source": inspection.probe_source,
        "source_model_fingerprint": effective_model.fingerprint,
        "proof": proof.model_dump(mode="json"),
    }


def seal_container_suite(
    inspection: ContainerImageInspection,
    environment_dir: Path,
    suite_source_dir: Path,
    destination: Path,
    *,
    name: str,
    postgres_dsn: str | None = None,
) -> dict[str, Any]:
    """Validate and seal a harness-authored starter suite as a ``SuiteReleaseV1``.

    Never generates templated scenarios: consumes scenarios and coded sub-goals authored
    by ALK's harness sub-agents in ``suite_source_dir`` and delegates proving and sealing
    strictly to ``fi.alk.harness.releases.seal_suite_release``.
    """
    _require_docker_probe(inspection, action="seal container suite")
    validated_name = validate_release_name(name)
    if not inspection.source_model.tables or not inspection.tool_definitions:
        missing = [
            label
            for label, items in (
                ("tables", inspection.source_model.tables),
                ("tools", inspection.tool_definitions),
            )
            if not items
        ]
        raise ContainerImageError(
            "container_world_empty",
            f"cannot seal suite for empty container world (missing {' and '.join(missing)})",
        )

    env_root = Path(environment_dir)
    src_root = Path(suite_source_dir)
    dest = Path(destination)
    if dest.exists():
        if not dest.is_dir() or any(dest.iterdir()):
            raise ContainerImageError(
                "destination_not_empty",
                f"suite destination {dest} already exists and is not empty",
            )

    if not (src_root / CATALOGUE).is_file():
        raise ContainerImageError(
            "authored_suite_missing",
            f"authored suite directory {src_root} is missing {CATALOGUE}",
        )
    catalogue = load_catalogue(src_root)
    scenarios = read_all(src_root)
    if not scenarios:
        raise ContainerImageError(
            "authored_suite_empty",
            f"authored suite directory {src_root} contains no scenarios",
        )
    if drift := check_file_drift(src_root, catalogue):
        raise ContainerImageError(
            "authored_suite_invalid",
            "authored suite check files drifted from catalogue: " + "; ".join(drift),
        )

    dest.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{dest.name}.", dir=dest.parent))
    try:
        (staging / CATALOGUE).write_text(
            json.dumps(catalogue.model_dump(mode="json"), indent=2) + "\n",
            encoding="utf-8",
        )
        prompt_path = src_root / SIMULATOR_PROMPT
        if prompt_path.is_file():
            shutil.copyfile(prompt_path, staging / SIMULATOR_PROMPT)
        for scenario in scenarios:
            write_folder(scenario, catalogue, staging)

        try:
            suite = seal_suite_release(
                staging,
                name=validated_name,
                environment_root=env_root,
                postgres_dsn=postgres_dsn,
                metadata={
                    "source_kind": "container_image_authored_suite",
                    "image_ref": inspection.image_ref,
                    "source_model_fingerprint": inspection.source_model.fingerprint,
                    "runtime": inspection.runtime.value,
                    "inspected_at": inspection.inspected_at,
                },
            )
        except ReleaseError as exc:
            raise ContainerImageError(
                exc.code,
                exc.detail,
            ) from exc

        if dest.exists():
            dest.rmdir()
        staging.rename(dest)
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)

    return {
        "digest": suite.digest,
        "name": suite.name,
        "environment_digest": suite.environment.digest,
        "suite_path": str(dest),
        "scenarios_count": len(suite.scenarios),
        "scenario_keys": [entry.key for entry in suite.scenarios],
    }


__all__ = [
    "seal_container_suite",
    "seal_container_world",
]
