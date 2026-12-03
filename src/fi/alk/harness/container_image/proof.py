"""Non-vacuous 4-check reset-and-grade proof for container image worlds."""

from __future__ import annotations

import json
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..releases import POLICY_TABLE, WORLD, WORLD_IMPLEMENTATION
from ..world.expectations import check_state
from ..world.runtime import GeneratedWorld
from ..world.snapshot import restore as restore_world_snapshot
from ..world.snapshot import save as save_world_snapshot
from .models import (
    ContainerImageError,
    ContainerImageInspection,
    ContainerProofReport,
    DiscoveredTool,
    ProofCheck,
    validate_pinned_image_ref,
    validate_runtime,
)
from .world_builder import (
    compute_world_state_digest,
    match_tool_table,
    materialize_synthetic_world,
    primary_key_column,
    tool_action_kind,
)


def _require_non_empty(inspection: ContainerImageInspection) -> None:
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
            f"cannot prove empty container world (missing {' and '.join(missing)})",
        )


def _valid_args_for_tool(
    world: GeneratedWorld,
    tool: DiscoveredTool,
    inspection: ContainerImageInspection,
) -> dict[str, Any]:
    table = match_tool_table(tool, inspection.tables)
    if table is None or not table.columns:
        return {}
    pk = primary_key_column(table)
    rows = world.state().get(table.name) or []
    first_id = rows[0].get(pk.name) if rows else None
    action = tool_action_kind(tool)
    props = tool.parameters.get("properties")
    prop_names = list(props.keys()) if isinstance(props, Mapping) else []

    args: dict[str, Any] = {}
    if action in ("read", "update", "delete") and first_id is not None:
        for key in (pk.name, "id", f"{table.name.rstrip('s')}_id"):
            if key in prop_names:
                args[key] = first_id
                break
        if action in ("update", "delete") and not args:
            args[pk.name] = first_id
    return args


def _check_pinned_image(inspection: ContainerImageInspection) -> ProofCheck:
    try:
        validated_ref = validate_pinned_image_ref(inspection.image_ref)
        validate_runtime(inspection.runtime)
    except ContainerImageError as exc:
        return ProofCheck(
            name="starts_from_pinned_image", passed=False, detail=str(exc)
        )

    pinned_digest = validated_ref.split("@", 1)[1]
    if inspection.probe_source == "docker":
        resolved = inspection.resolved_image_digest or ""
        if not resolved.endswith(f"@{pinned_digest}"):
            return ProofCheck(
                name="starts_from_pinned_image",
                passed=False,
                detail=(
                    f"Docker image digest {resolved!r} does not match pinned {pinned_digest}"
                ),
            )
        return ProofCheck(
            name="starts_from_pinned_image",
            passed=True,
            detail=f"verified Docker RepoDigest {resolved}",
        )

    return ProofCheck(
        name="starts_from_pinned_image",
        passed=True,
        detail=f"fixture mode: pinned digest format {pinned_digest} validated (Docker image not started)",
    )


def _apply_mutation(
    world: GeneratedWorld,
    inspection: ContainerImageInspection,
    *,
    attempt: int,
) -> tuple[bool, str]:
    mutating_tools = [tool for tool in inspection.tools if tool.mutates_state]
    for tool in mutating_tools:
        args = _valid_args_for_tool(world, tool, inspection)
        call = world.call(tool.name, args)
        if call.ok:
            return True, f"mutated via tool {tool.name} (attempt {attempt})"

    world.store.execute(
        f'INSERT OR REPLACE INTO "{POLICY_TABLE}" (name, value) VALUES (?, ?)',
        (f"_proof_mutation_{attempt}", json.dumps(attempt)),
    )
    return True, f"mutated policy scratch row (attempt {attempt})"


def _run_reference_solution(
    world: GeneratedWorld, inspection: ContainerImageInspection
) -> tuple[bool, str, dict[str, Any]]:
    """Run real read/write tools and grade concrete post-state expectations."""
    pre_state = world.state()
    pre_digest = compute_world_state_digest(world)
    executed = 0

    # 1. Exercise every read-only tool with valid seeded arguments.
    for tool in inspection.tools:
        if tool.mutates_state:
            continue
        args = _valid_args_for_tool(world, tool, inspection)
        call = world.call(tool.name, args)
        if not call.ok:
            return False, f"reference read call {tool.name} failed: {call.error}", {}
        executed += 1

    # 2. Pick a concrete state-changing tool if available (prefer create > update > delete).
    mutating = [tool for tool in inspection.tools if tool.mutates_state]
    priority = {"create": 0, "update": 1, "delete": 2}
    mutating.sort(key=lambda t: priority.get(tool_action_kind(t), 9))

    post_expectation: dict[str, Any] = {}
    if mutating:
        chosen = mutating[0]
        table = match_tool_table(chosen, inspection.tables)
        if table is None:
            return False, f"mutating tool {chosen.name} matched no table", {}
        pk = primary_key_column(table)
        action = tool_action_kind(chosen)
        before_rows = list(pre_state.get(table.name) or [])
        args = _valid_args_for_tool(world, chosen, inspection)
        call = world.call(chosen.name, args)
        if not call.ok:
            return (
                False,
                f"reference mutating call {chosen.name} failed: {call.error}",
                {},
            )
        executed += 1

        post_state = world.state()
        post_digest = compute_world_state_digest(world)
        if post_digest == pre_digest:
            return (
                False,
                f"reference mutating call {chosen.name} did not change world state",
                {},
            )

        if action == "create":
            created_pk = (
                call.result.get(pk.name) if isinstance(call.result, Mapping) else None
            )
            post_expectation = {f"{table.name}.count": len(before_rows) + 1}
            if created_pk is not None:
                post_expectation[f"{table.name}.{pk.name}"] = created_pk
        elif action == "delete":
            post_expectation = {f"{table.name}.count": max(0, len(before_rows) - 1)}
        else:  # update
            target_id = args.get(pk.name) or (
                before_rows[0].get(pk.name) if before_rows else None
            )
            old_row = next(
                (r for r in before_rows if r.get(pk.name) == target_id),
                before_rows[0] if before_rows else {},
            )
            new_rows = post_state.get(table.name) or []
            new_row = next(
                (r for r in new_rows if r.get(pk.name) == target_id),
                new_rows[0] if new_rows else {},
            )
            changed = [
                (col, new_row[col])
                for col in new_row
                if col != pk.name and new_row.get(col) != old_row.get(col)
            ]
            if not changed:
                return (
                    False,
                    f"reference update call {chosen.name} changed no column values",
                    {},
                )
            col_name, new_val = changed[0]
            post_expectation = {f"{table.name}.{col_name}": new_val}

        failures = check_state(post_state, post_expectation)
        if failures:
            return False, "; ".join(failures), post_expectation
    else:
        # Read-only world: require at least one executed read tool and concrete seeded baseline row.
        if executed < 1:
            return False, "reference solution executed zero tools", {}
        first_table = inspection.tables[0]
        pk = primary_key_column(first_table)
        seeded_rows = pre_state.get(first_table.name) or []
        if not seeded_rows:
            return (
                False,
                f"seeded table {first_table.name!r} has no synthetic rows",
                {},
            )
        baseline_expectation = {
            f"{first_table.name}.count": len(seeded_rows),
            f"{first_table.name}.{pk.name}": seeded_rows[0][pk.name],
        }
        failures = check_state(world.state(), baseline_expectation)
        if failures:
            return False, "; ".join(failures), {}

    if executed < 1:
        return False, "reference solution executed zero tools", post_expectation
    return (
        True,
        f"reference solution passed ({executed} tool calls verified against post-state)",
        post_expectation,
    )


def _check_wrong_answer(
    world: GeneratedWorld,
    inspection: ContainerImageInspection,
    reference_post_expectation: Mapping[str, Any],
) -> ProofCheck:
    """Verify the unmutated pre-change world fails the reference post-state grader + bad-ID refusal."""
    # 1. Verify a bad identifier or unknown tool is refused (never silently succeeds).
    read_with_id = next(
        (
            t
            for t in inspection.tools
            if not t.mutates_state
            and any(
                k == "id" or k.endswith("_id")
                for k in (t.parameters.get("properties") or {})
            )
        ),
        None,
    )
    if read_with_id is not None:
        id_key = next(
            k
            for k in (read_with_id.parameters.get("properties") or {})
            if k == "id" or k.endswith("_id")
        )
        bad_call = world.call(read_with_id.name, {id_key: "__absent_record_id__"})
        if bad_call.ok or not bad_call.refused:
            return ProofCheck(
                name="wrong_answer_fails",
                passed=False,
                detail=f"tool {read_with_id.name} did not refuse absent id",
            )
    else:
        unknown_call = world.call("__nonexistent_wrong_tool__", {})
        if unknown_call.ok or not unknown_call.refused:
            return ProofCheck(
                name="wrong_answer_fails",
                passed=False,
                detail="unknown tool call was not refused",
            )

    # 2. Grade the unmutated (pre-change) world against the reference post-change expectation.
    pre_state = world.state()
    if reference_post_expectation:
        wrong_failures = check_state(pre_state, reference_post_expectation)
        if not wrong_failures:
            return ProofCheck(
                name="wrong_answer_fails",
                passed=False,
                detail=(
                    f"grader vacuously passed unmutated pre-change state for {dict(reference_post_expectation)}"
                ),
            )
        return ProofCheck(
            name="wrong_answer_fails",
            passed=True,
            detail=f"unmutated world rejected by post-state grader ({wrong_failures[0]})",
        )

    # Read-only fallback: verify a concrete off-by-one table count expectation is rejected.
    first_table = inspection.tables[0]
    actual_count = len(pre_state.get(first_table.name) or [])
    wrong_failures = check_state(
        pre_state, {f"{first_table.name}.count": actual_count + 1}
    )
    if not wrong_failures:
        return ProofCheck(
            name="wrong_answer_fails",
            passed=False,
            detail="grader vacuously passed off-by-one row count expectation",
        )
    return ProofCheck(
        name="wrong_answer_fails",
        passed=True,
        detail=f"wrong count rejected by grader ({wrong_failures[0]})",
    )


def prove_snapshot(
    inspection: ContainerImageInspection, snapshot_dir: Path
) -> ContainerProofReport:
    """Run all 4 mandatory checks directly against an already-saved world snapshot."""
    _require_non_empty(inspection)
    checks: list[ProofCheck] = [_check_pinned_image(inspection)]

    baseline_world = restore_world_snapshot(snapshot_dir)
    try:
        baseline_digest = compute_world_state_digest(baseline_world)
    finally:
        baseline_world.close()

    # Check 2: resets_to_same_state_twice (mutate -> reset -> mutate -> reset)
    reset_ok = True
    reset_notes: list[str] = []
    reset_digests: list[str] = []
    for attempt in (1, 2):
        working = restore_world_snapshot(snapshot_dir)
        try:
            pre_digest = compute_world_state_digest(working)
            mut_ok, mut_detail = _apply_mutation(working, inspection, attempt=attempt)
            mutated_digest = compute_world_state_digest(working)
        finally:
            working.close()

        if not mut_ok:
            reset_ok = False
            reset_notes.append(f"attempt {attempt} mutation failed: {mut_detail}")
        elif mutated_digest == pre_digest:
            reset_ok = False
            reset_notes.append(f"attempt {attempt} mutation did not change world state")

        restored = restore_world_snapshot(snapshot_dir)
        try:
            after_digest = compute_world_state_digest(restored)
            reset_digests.append(after_digest)
        finally:
            restored.close()

        if after_digest != baseline_digest:
            reset_ok = False
            reset_notes.append(
                f"attempt {attempt} reset digest {after_digest} != baseline {baseline_digest}"
            )

    if len(reset_digests) == 2 and reset_digests[0] != reset_digests[1]:
        reset_ok = False
        reset_notes.append(
            f"reset digests diverged: {reset_digests[0]} != {reset_digests[1]}"
        )

    checks.append(
        ProofCheck(
            name="resets_to_same_state_twice",
            passed=reset_ok,
            detail=(
                f"deterministic baseline {baseline_digest} restored twice"
                if reset_ok
                else "; ".join(reset_notes)
            ),
        )
    )

    # Check 3: reference_solution_passes
    ref_world = restore_world_snapshot(snapshot_dir)
    try:
        ref_ok, ref_detail, post_expectation = _run_reference_solution(
            ref_world, inspection
        )
    finally:
        ref_world.close()
    checks.append(
        ProofCheck(name="reference_solution_passes", passed=ref_ok, detail=ref_detail)
    )

    # Check 4: wrong_answer_fails (grades pre-change world against post-change expectation)
    wrong_world = restore_world_snapshot(snapshot_dir)
    try:
        checks.append(_check_wrong_answer(wrong_world, inspection, post_expectation))
    finally:
        wrong_world.close()

    return ContainerProofReport(
        image_ref=inspection.image_ref,
        runtime=inspection.runtime,
        probe_source=inspection.probe_source,
        checks=checks,
        baseline_state_digest=baseline_digest,
        reset_state_digests=reset_digests,
    )


def prove_container_world(
    inspection: ContainerImageInspection,
) -> ContainerProofReport:
    """Materialize a synthetic snapshot and run the 4 mandatory reset-and-grade checks."""
    _require_non_empty(inspection)
    with tempfile.TemporaryDirectory(prefix="alk-container-proof-") as scratch:
        snapshot_dir = Path(scratch) / WORLD
        world = materialize_synthetic_world(inspection, world_name="container_proof")
        try:
            save_world_snapshot(
                world,
                snapshot_dir,
                notes=f"Proof snapshot for {inspection.image_ref}",
                implementation=WORLD_IMPLEMENTATION,
            )
        finally:
            world.close()
        return prove_snapshot(inspection, snapshot_dir)
