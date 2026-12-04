"""Honest 4-check reset-and-grade proof for harness-authored container image worlds."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

from ..folder import read_all as read_scenarios
from ..releases import WORLD
from ..scenario import Step
from ..source_model import SourceModel, SourceTable
from ..world.runtime import GeneratedWorld
from ..world.snapshot import MANIFEST, restore as restore_world_snapshot
from .models import (
    ContainerImageError,
    ContainerImageInspection,
    ContainerProofReport,
    ProofCheck,
    _Strict,
    validate_pinned_image_ref,
    validate_runtime,
)
from .probe import verify_docker_image_digest
from .world_builder import (
    compute_world_state_digest,
    primary_key_columns,
    validate_authored_world_snapshot,
)


class RowExpectation(_Strict):
    """Row-keyed post-state expectation so update grading targets the mutated row, not any row."""

    kind: Literal["inserted", "deleted", "updated", "baseline_count"]
    table: str
    key: dict[str, Any] = {}
    expected: dict[str, Any] = {}
    expected_count: int | None = None


def _row_key(row: Mapping[str, Any], pk_cols: tuple[str, ...]) -> tuple[Any, ...]:
    return tuple(row.get(col) for col in pk_cols)


def _index_rows(
    rows: Sequence[Mapping[str, Any]], pk_cols: tuple[str, ...]
) -> dict[tuple[Any, ...], Mapping[str, Any]]:
    indexed: dict[tuple[Any, ...], Mapping[str, Any]] = {}
    for row in rows:
        indexed[_row_key(row, pk_cols)] = row
    return indexed


def diff_row_expectations(
    pre_state: Mapping[str, Sequence[Mapping[str, Any]]],
    post_state: Mapping[str, Sequence[Mapping[str, Any]]],
    source_model: SourceModel,
) -> list[RowExpectation]:
    """Derive exact PK-keyed expectations for every inserted, deleted, or updated row."""
    expectations: list[RowExpectation] = []
    for table in source_model.tables:
        pk_cols = primary_key_columns(table)
        if not pk_cols:
            continue
        before_rows = list(pre_state.get(table.name) or ())
        after_rows = list(post_state.get(table.name) or ())
        before_idx = _index_rows(before_rows, pk_cols)
        after_idx = _index_rows(after_rows, pk_cols)

        for key_tuple, after_row in after_idx.items():
            key_dict = dict(zip(pk_cols, key_tuple, strict=True))
            if key_tuple not in before_idx:
                expectations.append(
                    RowExpectation(
                        kind="inserted",
                        table=table.name,
                        key=key_dict,
                        expected_count=len(after_rows),
                    )
                )
            else:
                before_row = before_idx[key_tuple]
                changed = {
                    col: after_row[col]
                    for col in after_row
                    if col not in pk_cols and after_row.get(col) != before_row.get(col)
                }
                if changed:
                    expectations.append(
                        RowExpectation(
                            kind="updated",
                            table=table.name,
                            key=key_dict,
                            expected=changed,
                        )
                    )

        for key_tuple in before_idx:
            if key_tuple not in after_idx:
                key_dict = dict(zip(pk_cols, key_tuple, strict=True))
                expectations.append(
                    RowExpectation(
                        kind="deleted",
                        table=table.name,
                        key=key_dict,
                        expected_count=len(after_rows),
                    )
                )

    return expectations


def check_row_expectations(
    state: Mapping[str, Sequence[Mapping[str, Any]]],
    expectations: Sequence[RowExpectation],
) -> list[str]:
    """Grade ``state`` against exact PK-keyed row expectations."""
    failures: list[str] = []
    for exp in expectations:
        rows = list(state.get(exp.table) or ())
        if exp.kind == "baseline_count":
            if exp.expected_count is not None and len(rows) != exp.expected_count:
                failures.append(
                    f"{exp.table}.count: {len(rows)} rows, expected {exp.expected_count}"
                )
            continue

        matched = [
            row for row in rows if all(row.get(k) == v for k, v in exp.key.items())
        ]
        if exp.kind == "inserted":
            if not matched:
                failures.append(
                    f"{exp.table}{exp.key}: expected inserted row is absent"
                )
            if exp.expected_count is not None and len(rows) != exp.expected_count:
                failures.append(
                    f"{exp.table}.count: {len(rows)} rows, expected {exp.expected_count}"
                )
        elif exp.kind == "deleted":
            if matched:
                failures.append(
                    f"{exp.table}{exp.key}: expected deleted row still exists"
                )
            if exp.expected_count is not None and len(rows) != exp.expected_count:
                failures.append(
                    f"{exp.table}.count: {len(rows)} rows, expected {exp.expected_count}"
                )
        elif exp.kind == "updated":
            if not matched:
                failures.append(f"{exp.table}{exp.key}: target row not found")
                continue
            row = matched[0]
            for col, want in exp.expected.items():
                actual = row.get(col)
                if actual != want:
                    failures.append(
                        f"{exp.table}{exp.key}.{col}: found {actual!r}, expected {want!r}"
                    )
    return failures


def _require_non_empty(inspection: ContainerImageInspection) -> None:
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
            f"cannot prove empty container world (missing {' and '.join(missing)})",
        )


def _resolve_snapshot_dir(world_dir: Path) -> Path:
    root = Path(world_dir)
    if (root / MANIFEST).is_file():
        return root
    nested = root / WORLD
    if (nested / MANIFEST).is_file():
        return nested
    return root


def _coerce_steps(
    raw_steps: Sequence[Step | Mapping[str, Any]] | None,
) -> list[Step]:
    if not raw_steps:
        return []
    steps: list[Step] = []
    for item in raw_steps:
        if isinstance(item, Step):
            steps.append(item)
        else:
            steps.append(
                Step(
                    tool=str(item["tool"]),
                    arguments=dict(item.get("arguments") or {}),
                )
            )
    return steps


def _discover_workspace_steps(world_dir: Path) -> list[Step]:
    """Extract reference steps from harness-authored scenarios in a workspace if present."""
    root = Path(world_dir)
    candidates = [root]
    if root.name == WORLD:
        candidates.append(root.parent)
    for base in candidates:
        if not (base / "scenarios").is_dir():
            continue
        try:
            scenarios = read_scenarios(base)
        except Exception:
            continue
        collected: list[Step] = []
        for scenario in scenarios:
            for step in scenario.solution:
                collected.append(step)
        if collected:
            return collected
    return []


def _check_pinned_image(
    inspection: ContainerImageInspection,
    *,
    verify_digest: Callable[[str], str] | None = None,
) -> ProofCheck:
    """Verify the inspection came from a real pinned Docker image.

    Fixture probes ALWAYS fail this check. Deserialized inspections that claim
    ``probe_source="docker"`` without in-process attestation are re-verified live
    via ``verify_docker_image_digest`` so caller-set fields are never trusted blindly.
    """
    try:
        validated_ref = validate_pinned_image_ref(inspection.image_ref)
        validate_runtime(inspection.runtime)
    except ContainerImageError as exc:
        return ProofCheck(
            name="starts_from_pinned_image", passed=False, detail=str(exc)
        )

    if inspection.probe_source != "docker":
        return ProofCheck(
            name="starts_from_pinned_image",
            passed=False,
            detail="fixture probe did not start a pinned Docker image",
        )

    pinned_digest = validated_ref.split("@", 1)[1]
    if inspection.is_docker_verified_in_process:
        resolved = inspection.resolved_image_digest or ""
        if resolved.endswith(f"@{pinned_digest}"):
            return ProofCheck(
                name="starts_from_pinned_image",
                passed=True,
                detail=f"verified pinned Docker RepoDigest {resolved}",
            )
        return ProofCheck(
            name="starts_from_pinned_image",
            passed=False,
            detail=f"Docker image digest {resolved!r} does not match pinned {pinned_digest}",
        )

    verifier = verify_digest or verify_docker_image_digest
    try:
        live_digest = verifier(validated_ref)
    except ContainerImageError as exc:
        return ProofCheck(
            name="starts_from_pinned_image",
            passed=False,
            detail=f"live Docker digest verification failed: {exc.detail}",
        )
    if not isinstance(live_digest, str) or not live_digest.endswith(
        f"@{pinned_digest}"
    ):
        return ProofCheck(
            name="starts_from_pinned_image",
            passed=False,
            detail=f"live Docker RepoDigest {live_digest!r} does not match pinned {pinned_digest}",
        )
    return ProofCheck(
        name="starts_from_pinned_image",
        passed=True,
        detail=f"live-verified pinned Docker RepoDigest {live_digest}",
    )


def _check_double_reset(
    snapshot_dir: Path,
    inspection: ContainerImageInspection,
    reference_steps: Sequence[Step],
) -> tuple[ProofCheck, str, list[str]]:
    """Prove in-place live mutation -> revert -> reset twice on the same world instance.

    Never falls back to writing ``_alk_policy``: mutating worlds must actually mutate
    through their authored tool handlers and return identically to baseline twice.
    """
    mutating_tool_names = {
        tool.name for tool in inspection.tool_definitions if tool.mutates_state
    }
    mutating_steps = [
        step for step in reference_steps if step.tool in mutating_tool_names
    ]

    live = restore_world_snapshot(snapshot_dir)
    reset_digests: list[str] = []
    try:
        baseline_digest = compute_world_state_digest(live)
        baseline_cp = live.checkpoint()
        reset_notes: list[str] = []
        reset_ok = True

        if mutating_tool_names:
            if not mutating_steps:
                return (
                    ProofCheck(
                        name="resets_to_same_state_twice",
                        passed=False,
                        detail="no mutating reference steps provided to prove live reset",
                    ),
                    baseline_digest,
                    reset_digests,
                )

            mutation_digests: list[str] = []
            for attempt in (1, 2):
                for step in mutating_steps:
                    call = live.call(step.tool, dict(step.arguments))
                    if not call.ok:
                        reset_ok = False
                        reset_notes.append(
                            f"attempt {attempt} mutating step {step.tool} failed: {call.error}"
                        )
                        break
                mutated_digest = compute_world_state_digest(live)
                mutation_digests.append(mutated_digest)
                if mutated_digest == baseline_digest:
                    reset_ok = False
                    reset_notes.append(
                        f"attempt {attempt} mutating steps did not change world state"
                    )

                live.revert(baseline_cp)
                live.reset()
                after_digest = compute_world_state_digest(live)
                reset_digests.append(after_digest)
                if after_digest != baseline_digest:
                    reset_ok = False
                    reset_notes.append(
                        f"attempt {attempt} reset digest {after_digest} != baseline {baseline_digest}"
                    )
                if live.calls:
                    reset_ok = False
                    reset_notes.append(
                        f"attempt {attempt} reset did not clear recorded calls"
                    )

            if (
                len(mutation_digests) == 2
                and mutation_digests[0] != mutation_digests[1]
            ):
                reset_ok = False
                reset_notes.append(
                    f"mutated state diverged across identical reset runs: "
                    f"{mutation_digests[0]} != {mutation_digests[1]}"
                )
        else:
            if not reference_steps:
                return (
                    ProofCheck(
                        name="resets_to_same_state_twice",
                        passed=False,
                        detail="no reference steps provided to exercise read-only world reset",
                    ),
                    baseline_digest,
                    reset_digests,
                )
            for attempt in (1, 2):
                for step in reference_steps:
                    call = live.call(step.tool, dict(step.arguments))
                    if not call.ok:
                        reset_ok = False
                        reset_notes.append(
                            f"attempt {attempt} read step {step.tool} failed: {call.error}"
                        )
                        break
                live.revert(baseline_cp)
                live.reset()
                after_digest = compute_world_state_digest(live)
                reset_digests.append(after_digest)
                if after_digest != baseline_digest:
                    reset_ok = False
                    reset_notes.append(
                        f"attempt {attempt} reset digest {after_digest} != baseline {baseline_digest}"
                    )
                if live.calls:
                    reset_ok = False
                    reset_notes.append(
                        f"attempt {attempt} reset did not clear recorded calls"
                    )

        # Also verify a fresh restore from disk reproduces the exact same baseline.
        fresh = restore_world_snapshot(snapshot_dir)
        try:
            fresh_digest = compute_world_state_digest(fresh)
        finally:
            fresh.close()
        if fresh_digest != baseline_digest:
            reset_ok = False
            reset_notes.append(
                f"fresh snapshot restore digest {fresh_digest} != live baseline {baseline_digest}"
            )

        return (
            ProofCheck(
                name="resets_to_same_state_twice",
                passed=reset_ok,
                detail=(
                    f"live mutate-revert-reset proved deterministic baseline {baseline_digest} twice"
                    if reset_ok
                    else "; ".join(reset_notes)
                ),
            ),
            baseline_digest,
            reset_digests,
        )
    finally:
        live.close()


def _run_reference_solution(
    world: GeneratedWorld,
    inspection: ContainerImageInspection,
    effective_model: SourceModel,
    reference_steps: Sequence[Step],
) -> tuple[bool, str, list[RowExpectation]]:
    """Execute authored reference steps and compute row-keyed post-state expectations."""
    if not reference_steps:
        return False, "no reference solution steps provided for authored world", []

    pre_state = world.state()
    pre_digest = compute_world_state_digest(world)
    mutating_tool_names = {
        tool.name for tool in inspection.tool_definitions if tool.mutates_state
    }
    executed = 0
    ran_mutating = False

    for step in reference_steps:
        call = world.call(step.tool, dict(step.arguments))
        if not call.ok:
            return (
                False,
                f"reference call {step.tool} failed: {call.error}",
                [],
            )
        executed += 1
        if step.tool in mutating_tool_names:
            ran_mutating = True

    post_state = world.state()
    post_digest = compute_world_state_digest(world)

    if mutating_tool_names:
        if not ran_mutating:
            return (
                False,
                "reference solution did not execute any mutating tool",
                [],
            )
        if post_digest == pre_digest:
            return (
                False,
                "reference solution did not change world state",
                [],
            )
        expectations = diff_row_expectations(pre_state, post_state, effective_model)
        if not expectations:
            return (
                False,
                "reference solution changed state without any observable table row delta",
                [],
            )
        failures = check_row_expectations(post_state, expectations)
        if failures:
            return False, "; ".join(failures), expectations
        return (
            True,
            f"reference solution passed ({executed} calls, {len(expectations)} row-keyed expectations verified)",
            expectations,
        )

    # Read-only world: verify seeded baseline table has rows and count holds.
    first_table: SourceTable = effective_model.tables[0]
    seeded_rows = pre_state.get(first_table.name) or []
    if not seeded_rows:
        return (
            False,
            f"authored table {first_table.name!r} has no seeded rows",
            [],
        )
    expectations = [
        RowExpectation(
            kind="baseline_count",
            table=first_table.name,
            expected_count=len(seeded_rows),
        )
    ]
    return (
        True,
        f"read-only reference solution passed ({executed} tool calls verified)",
        expectations,
    )


def _default_refusal_step(inspection: ContainerImageInspection) -> Step:
    """Pick an invalid-ID call on an ID-accepting tool, or an unknown tool call."""
    for tool in inspection.tool_definitions:
        props = tool.parameters.get("properties")
        if not isinstance(props, Mapping):
            continue
        for key, schema in props.items():
            if key == "id" or key.endswith("_id"):
                schema_type = (
                    str(schema.get("type") or "string")
                    if isinstance(schema, Mapping)
                    else "string"
                )
                absent: Any = (
                    999999999 if schema_type == "integer" else "__absent_record_id__"
                )
                return Step(tool=tool.name, arguments={key: absent})
    return Step(tool="__nonexistent_wrong_tool__", arguments={})


def _check_wrong_answer(
    world: GeneratedWorld,
    inspection: ContainerImageInspection,
    effective_model: SourceModel,
    reference_expectations: Sequence[RowExpectation],
    refusal_step: Step | None = None,
) -> ProofCheck:
    """Verify bad input is refused without mutating state AND unmutated state fails grading."""
    before_digest = compute_world_state_digest(world)
    probe_step = refusal_step or _default_refusal_step(inspection)
    bad_call = world.call(probe_step.tool, dict(probe_step.arguments))
    if bad_call.ok or not bad_call.refused:
        return ProofCheck(
            name="wrong_answer_fails",
            passed=False,
            detail=f"tool {probe_step.tool} did not refuse invalid input {dict(probe_step.arguments)!r}",
        )
    if compute_world_state_digest(world) != before_digest:
        return ProofCheck(
            name="wrong_answer_fails",
            passed=False,
            detail=f"refused call {probe_step.tool} mutated world state",
        )

    pre_state = world.state()
    mutating_expectations = [
        exp for exp in reference_expectations if exp.kind != "baseline_count"
    ]
    if mutating_expectations:
        wrong_failures = check_row_expectations(pre_state, mutating_expectations)
        if not wrong_failures:
            return ProofCheck(
                name="wrong_answer_fails",
                passed=False,
                detail="grader vacuously passed unmutated pre-change state for row-keyed expectations",
            )
        return ProofCheck(
            name="wrong_answer_fails",
            passed=True,
            detail=f"unmutated world rejected by row-keyed grader ({wrong_failures[0]})",
        )

    # Read-only world: verify off-by-one row count is rejected.
    first_table = effective_model.tables[0]
    actual_count = len(pre_state.get(first_table.name) or ())
    wrong_failures = check_row_expectations(
        pre_state,
        [
            RowExpectation(
                kind="baseline_count",
                table=first_table.name,
                expected_count=actual_count + 1,
            )
        ],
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
    inspection: ContainerImageInspection,
    snapshot_dir: Path,
    *,
    reference_steps: Sequence[Step | Mapping[str, Any]] | None = None,
    refusal_step: Step | Mapping[str, Any] | None = None,
    verify_digest: Callable[[str], str] | None = None,
) -> ContainerProofReport:
    """Run all 4 mandatory checks against a harness-authored world snapshot."""
    _require_non_empty(inspection)
    resolved_dir = _resolve_snapshot_dir(Path(snapshot_dir))
    effective_model, _ = validate_authored_world_snapshot(inspection, resolved_dir)

    steps = _coerce_steps(reference_steps) or _discover_workspace_steps(
        Path(snapshot_dir)
    )
    coerced_refusal = (
        _coerce_steps([refusal_step])[0] if refusal_step is not None else None
    )

    checks: list[ProofCheck] = [
        _check_pinned_image(inspection, verify_digest=verify_digest)
    ]

    reset_check, baseline_digest, reset_digests = _check_double_reset(
        resolved_dir, inspection, steps
    )
    checks.append(reset_check)

    ref_world = restore_world_snapshot(resolved_dir)
    try:
        ref_ok, ref_detail, row_expectations = _run_reference_solution(
            ref_world, inspection, effective_model, steps
        )
    finally:
        ref_world.close()
    checks.append(
        ProofCheck(name="reference_solution_passes", passed=ref_ok, detail=ref_detail)
    )

    wrong_world = restore_world_snapshot(resolved_dir)
    try:
        checks.append(
            _check_wrong_answer(
                wrong_world,
                inspection,
                effective_model,
                row_expectations,
                refusal_step=coerced_refusal,
            )
        )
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
    world_dir: Path,
    *,
    reference_steps: Sequence[Step | Mapping[str, Any]] | None = None,
    refusal_step: Step | Mapping[str, Any] | None = None,
    verify_digest: Callable[[str], str] | None = None,
) -> ContainerProofReport:
    """Run all 4 mandatory proof checks on a harness-authored container world."""
    return prove_snapshot(
        inspection,
        Path(world_dir),
        reference_steps=reference_steps,
        refusal_step=refusal_step,
        verify_digest=verify_digest,
    )


__all__ = [
    "RowExpectation",
    "check_row_expectations",
    "diff_row_expectations",
    "prove_container_world",
    "prove_snapshot",
]
