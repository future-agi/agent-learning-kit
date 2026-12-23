"""Honest 4-check reset-and-grade proof reusing ALK's scenario proof engine."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from ..catalogue import CATALOGUE, Catalogue, load_catalogue
from ..folder import apply_setup, check_file_drift, read_all as read_scenarios
from ..prove import Proof, prove as prove_scenario
from ..releases import WORLD
from ..scenario import Scenario, Step
from ..world.snapshot import MANIFEST, restore as restore_world_snapshot
from .models import (
    TRUSTED_PROBE_SOURCES,
    AgentStartupProbeResult,
    ContainerImageError,
    ContainerImageInspection,
    ContainerProofReport,
    ProofCheck,
    validate_pinned_image_ref,
    validate_runtime,
)
from .oci import verify_oci_image_digest
from .probe import verify_docker_image_digest
from .world_builder import (
    compute_world_state_digest,
    validate_authored_world_snapshot,
)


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


def _resolve_suite_dir(
    world_dir: Path, snapshot_dir: Path, suite_dir: Path | None
) -> Path | None:
    if suite_dir is not None:
        return Path(suite_dir)
    for candidate in (Path(world_dir), snapshot_dir.parent):
        if (candidate / CATALOGUE).is_file() and (candidate / "scenarios").is_dir():
            return candidate
    return None


def _load_authored_suite(
    suite_root: Path | None,
) -> tuple[Catalogue | None, list[Scenario], str]:
    if suite_root is None or not (suite_root / CATALOGUE).is_file():
        return (
            None,
            [],
            "authored suite (sub_goals.json and scenarios/) is required to prove the world",
        )
    try:
        catalogue = load_catalogue(suite_root)
        scenarios = read_scenarios(suite_root)
    except Exception as exc:
        return None, [], f"failed loading authored suite from {suite_root}: {exc}"
    if not scenarios:
        return None, [], f"authored suite at {suite_root} contains no scenarios"
    drift = check_file_drift(suite_root, catalogue)
    if drift:
        return (
            None,
            [],
            "authored suite check files drifted from sub_goals.json: "
            + "; ".join(drift),
        )
    return catalogue, scenarios, ""


def _verify_agent_startup_probe(
    pinned_digest: str,
    digest_detail: str,
    startup_probe_result: AgentStartupProbeResult | Mapping[str, Any] | None,
) -> ProofCheck:
    """Fail-closed verification that an agent container actually booted and passed readiness."""
    if startup_probe_result is None:
        return ProofCheck(
            name="starts_from_pinned_image",
            passed=False,
            detail=(
                "agent container image requires live startup_probe_result proving "
                "container boot, readiness, and pinned digest match"
            ),
        )
    if isinstance(startup_probe_result, AgentStartupProbeResult):
        probe = startup_probe_result
    elif isinstance(startup_probe_result, Mapping):
        try:
            probe = AgentStartupProbeResult.model_validate(dict(startup_probe_result))
        except Exception as exc:
            return ProofCheck(
                name="starts_from_pinned_image",
                passed=False,
                detail=f"invalid agent startup_probe_result: {exc}",
            )
    else:
        return ProofCheck(
            name="starts_from_pinned_image",
            passed=False,
            detail=(
                "invalid agent startup_probe_result type: "
                f"{type(startup_probe_result).__name__}"
            ),
        )

    if not probe.booted:
        reason = probe.detail.strip() or "container did not boot"
        return ProofCheck(
            name="starts_from_pinned_image",
            passed=False,
            detail=f"agent container image failed to boot: {reason}",
        )
    if not probe.readiness_passed:
        reason = probe.detail.strip() or "declared port/health readiness probe failed"
        return ProofCheck(
            name="starts_from_pinned_image",
            passed=False,
            detail=f"agent container image failed readiness probe: {reason}",
        )

    booted_digest = (probe.verified_digest or "").strip()
    if not booted_digest or not (
        booted_digest == pinned_digest or booted_digest.endswith(f"@{pinned_digest}")
    ):
        return ProofCheck(
            name="starts_from_pinned_image",
            passed=False,
            detail=(
                f"booted agent container digest {probe.verified_digest!r} "
                f"does not match pinned {pinned_digest}"
            ),
        )

    probe_parts = ["booted", "readiness passed"]
    if probe.bound_port is not None:
        probe_parts.append(f"port {probe.bound_port}")
    if probe.probe_url:
        probe_parts.append(f"url {probe.probe_url}")
    if probe.http_status is not None:
        probe_parts.append(f"HTTP {probe.http_status}")
    return ProofCheck(
        name="starts_from_pinned_image",
        passed=True,
        detail=(
            f"{digest_detail}; agent startup probe verified "
            f"({', '.join(probe_parts)})"
        ),
    )


def _check_pinned_image(
    inspection: ContainerImageInspection,
    *,
    verify_digest: Callable[[str], str] | None = None,
    startup_probe_result: AgentStartupProbeResult | Mapping[str, Any] | None = None,
) -> ProofCheck:
    """Verify the inspection came from a real pinned container image (Docker or OCI registry).

    Fixture probes ALWAYS fail this check. Deserialized inspections that claim a trusted
    ``probe_source`` without in-process attestation are re-verified live via
    ``verify_oci_image_digest`` (for ``oci_registry``) or ``verify_docker_image_digest``
    (for ``docker``) so caller-set fields are never trusted blindly.

    For ``purpose == "agent"``, digest verification alone is insufficient: a live
    ``startup_probe_result`` proving container boot, port/readiness probe success, and
    pinned digest match is required (fail-closed when missing or failed).
    """
    try:
        validated_ref = validate_pinned_image_ref(inspection.image_ref)
        validate_runtime(inspection.runtime)
    except ContainerImageError as exc:
        return ProofCheck(
            name="starts_from_pinned_image", passed=False, detail=str(exc)
        )

    if inspection.probe_source not in TRUSTED_PROBE_SOURCES:
        return ProofCheck(
            name="starts_from_pinned_image",
            passed=False,
            detail="fixture probe did not start a pinned container image",
        )

    pinned_digest = validated_ref.split("@", 1)[1]
    digest_detail = ""
    if inspection.is_docker_verified_in_process:
        resolved = inspection.resolved_image_digest or ""
        if not resolved.endswith(f"@{pinned_digest}"):
            return ProofCheck(
                name="starts_from_pinned_image",
                passed=False,
                detail=f"container image digest {resolved!r} does not match pinned {pinned_digest}",
            )
        digest_detail = f"verified pinned {inspection.probe_source} digest {resolved}"
    else:
        verifier = verify_digest or (
            verify_oci_image_digest
            if inspection.probe_source == "oci_registry"
            else verify_docker_image_digest
        )
        try:
            live_digest = verifier(validated_ref)
        except ContainerImageError as exc:
            return ProofCheck(
                name="starts_from_pinned_image",
                passed=False,
                detail=f"live {inspection.probe_source} digest verification failed: {exc.detail}",
            )
        if not isinstance(live_digest, str) or not live_digest.endswith(
            f"@{pinned_digest}"
        ):
            return ProofCheck(
                name="starts_from_pinned_image",
                passed=False,
                detail=f"live {inspection.probe_source} digest {live_digest!r} does not match pinned {pinned_digest}",
            )
        digest_detail = (
            f"live-verified pinned {inspection.probe_source} digest {live_digest}"
        )

    if inspection.purpose == "agent":
        return _verify_agent_startup_probe(
            pinned_digest, digest_detail, startup_probe_result
        )

    return ProofCheck(
        name="starts_from_pinned_image",
        passed=True,
        detail=digest_detail,
    )


def _select_reset_steps(
    inspection: ContainerImageInspection,
    proved_scenarios: list[tuple[Scenario, Proof]],
) -> tuple[Scenario | None, list[Step]]:
    """Pick an authored scenario whose solution exercises the world cleanly for reset proof."""
    mutating_tool_names = {
        tool.name for tool in inspection.tool_definitions if tool.mutates_state
    }
    if mutating_tool_names:
        for scenario, proof in proved_scenarios:
            if proof.refused:
                continue
            steps = [s for s in scenario.solution if s.tool in mutating_tool_names]
            if steps:
                return scenario, list(scenario.solution)
        return None, []
    for scenario, proof in proved_scenarios:
        if not proof.refused and scenario.solution:
            return scenario, list(scenario.solution)
    return None, []


def _check_double_reset(
    snapshot_dir: Path,
    inspection: ContainerImageInspection,
    proved_scenarios: list[tuple[Scenario, Proof]],
) -> tuple[ProofCheck, str, list[str]]:
    """Prove in-place live mutation -> revert -> reset twice on the same world instance.

    Never falls back to writing ``_alk_policy``: mutating worlds must actually mutate
    through their authored tool handlers and return identically to baseline twice.
    """
    mutating_tool_names = {
        tool.name for tool in inspection.tool_definitions if tool.mutates_state
    }
    chosen_scenario, steps = _select_reset_steps(inspection, proved_scenarios)

    live = restore_world_snapshot(snapshot_dir)
    reset_digests: list[str] = []
    try:
        baseline_digest = compute_world_state_digest(live)
        baseline_cp = live.checkpoint()
        reset_notes: list[str] = []
        reset_ok = True

        if mutating_tool_names:
            if chosen_scenario is None or not steps:
                return (
                    ProofCheck(
                        name="resets_to_same_state_twice",
                        passed=False,
                        detail="no authored mutating scenario available to prove live reset",
                    ),
                    baseline_digest,
                    reset_digests,
                )

            mutation_digests: list[str] = []
            for attempt in (1, 2):
                apply_setup(chosen_scenario, live)
                for step in steps:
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
                        f"attempt {attempt} mutating scenario {chosen_scenario.name!r} did not change world state"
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
            if chosen_scenario is None or not steps:
                return (
                    ProofCheck(
                        name="resets_to_same_state_twice",
                        passed=False,
                        detail="no authored non-refusal scenario available to exercise read-only reset",
                    ),
                    baseline_digest,
                    reset_digests,
                )
            for attempt in (1, 2):
                apply_setup(chosen_scenario, live)
                for step in steps:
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


def _prove_authored_scenarios(
    snapshot_dir: Path,
    inspection: ContainerImageInspection,
    catalogue: Catalogue,
    scenarios: list[Scenario],
) -> list[tuple[Scenario, Proof]]:
    """Run ALK's canonical scenario prover (Ready, Solvable, Not Vacuous, Effect) on every scenario."""
    state_changing = frozenset(
        tool.name for tool in inspection.tool_definitions if tool.mutates_state
    )
    results: list[tuple[Scenario, Proof]] = []
    for scenario in scenarios:
        proof = prove_scenario(
            scenario,
            catalogue,
            snapshot_dir,
            state_changing=state_changing,
            conflict_judge=lambda _expected, _rule: (None, ""),
        )
        results.append((scenario, proof))
    return results


def _check_reference_scenarios(
    proved: list[tuple[Scenario, Proof]],
    suite_error: str,
) -> ProofCheck:
    """Verify every authored scenario passes Ready + Solvable on its own coded sub-goals."""
    if suite_error:
        return ProofCheck(
            name="reference_solution_passes", passed=False, detail=suite_error
        )

    failures: list[str] = []
    for scenario, proof in proved:
        if not scenario.solution:
            failures.append(
                f"{scenario.name}: scenario has no reference solution steps"
            )
            continue
        if proof.judged_only or not proof.with_solution:
            failures.append(
                f"{scenario.name}: scenario has no coded sub-goals to verify"
            )
            continue
        if proof.broken:
            failures.append(
                f"{scenario.name}: broken checks ({', '.join(proof.broken)})"
            )
            continue
        if proof.assumed:
            failures.append(
                f"{scenario.name}: unexecuted assumed steps ({', '.join(proof.assumed)})"
            )
            continue
        if not proof.ready:
            failures.append(f"{scenario.name}: not ready ({proof.why_not_ready})")
            continue
        if not proof.solvable:
            failed_checks = [
                f"{o.name} ({o.said})" for o in proof.with_solution if not o.held
            ]
            failures.append(
                f"{scenario.name}: reference solution failed sub-goals: {', '.join(failed_checks)}"
            )
            continue
        if proof.no_effect:
            failures.append(
                f"{scenario.name}: checks credited call without state effect ({', '.join(proof.no_effect)})"
            )

    if failures:
        return ProofCheck(
            name="reference_solution_passes",
            passed=False,
            detail="; ".join(failures),
        )
    return ProofCheck(
        name="reference_solution_passes",
        passed=True,
        detail=f"all {len(proved)} authored scenarios passed their coded sub-goals via ALK prove()",
    )


def _check_wrong_answer_via_scenarios(
    snapshot_dir: Path,
    proved: list[tuple[Scenario, Proof]],
    suite_error: str,
) -> ProofCheck:
    """Verify untouched world fails every scenario's checks AND an authored refusal/abstention scenario holds."""
    if suite_error:
        return ProofCheck(name="wrong_answer_fails", passed=False, detail=suite_error)

    issues: list[str] = []
    refusal: tuple[Scenario, Proof] | None = None

    for scenario, proof in proved:
        if proof.vacuous:
            issues.append(
                f"{scenario.name}: sub-goals vacuously passed on untouched world"
            )
        elif proof.weak and proof.outcome != "no_change":
            issues.append(
                f"{scenario.name}: weak sub-goals passed with nothing done ({', '.join(proof.weak)})"
            )
        if proof.no_effect:
            issues.append(
                f"{scenario.name}: checks passed without world mutation ({', '.join(proof.no_effect)})"
            )
        if proof.ran_controls and not proof.controls_failed:
            passing_controls = ", ".join(
                str(c.get("name") or "<unnamed>")
                for c in proof.ran_controls
                if not c.get("failed")
            )
            issues.append(
                f"{scenario.name}: negative controls passed the checks: {passing_controls}"
            )
        if (
            refusal is None
            and proof.solvable
            and (
                proof.refused
                or (proof.outcome == "no_change" and proof.controls_failed)
            )
        ):
            refusal = (scenario, proof)

    if issues:
        return ProofCheck(
            name="wrong_answer_fails",
            passed=False,
            detail="; ".join(issues),
        )

    if refusal is None:
        return ProofCheck(
            name="wrong_answer_fails",
            passed=False,
            detail=(
                "no authored refusal scenario: none hit a tool refusal or proved "
                "an abstention with failing controls"
            ),
        )

    refusal_scenario, refusal_proof = refusal
    if refusal_proof.refused:
        # Verify the authored refusal scenario does not mutate world state when refused.
        world = restore_world_snapshot(snapshot_dir)
        try:
            apply_setup(refusal_scenario, world)
            pre_digest = compute_world_state_digest(world)
            saw_refusal = False
            for step in refusal_scenario.solution:
                call = world.call(step.tool, dict(step.arguments))
                if not call.ok and call.refused:
                    saw_refusal = True
                elif not call.ok:
                    return ProofCheck(
                        name="wrong_answer_fails",
                        passed=False,
                        detail=f"authored refusal scenario {refusal_scenario.name!r} crashed on {step.tool}: {call.error}",
                    )
            if not saw_refusal:
                return ProofCheck(
                    name="wrong_answer_fails",
                    passed=False,
                    detail=f"authored refusal scenario {refusal_scenario.name!r} did not refuse any call",
                )
            post_digest = compute_world_state_digest(world)
            if post_digest != pre_digest:
                return ProofCheck(
                    name="wrong_answer_fails",
                    passed=False,
                    detail=f"authored refusal scenario {refusal_scenario.name!r} mutated world state",
                )
        finally:
            world.close()

        return ProofCheck(
            name="wrong_answer_fails",
            passed=True,
            detail=(
                f"untouched world rejected across all {len(proved)} authored scenarios "
                f"and refusal scenario {refusal_scenario.name!r} refused cleanly without mutating state"
            ),
        )

    return ProofCheck(
        name="wrong_answer_fails",
        passed=True,
        detail=(
            f"untouched world rejected across all {len(proved)} authored scenarios "
            f"and abstention scenario {refusal_scenario.name!r} proved with failing negative controls"
        ),
    )


def prove_snapshot(
    inspection: ContainerImageInspection,
    snapshot_dir: Path,
    *,
    suite_dir: Path | None = None,
    verify_digest: Callable[[str], str] | None = None,
    startup_probe_result: AgentStartupProbeResult | Mapping[str, Any] | None = None,
) -> ContainerProofReport:
    """Run all 4 mandatory checks using the harness-authored world and suite."""
    _require_non_empty(inspection)
    resolved_snapshot = _resolve_snapshot_dir(Path(snapshot_dir))
    validate_authored_world_snapshot(inspection, resolved_snapshot)

    resolved_suite = _resolve_suite_dir(
        Path(snapshot_dir), resolved_snapshot, suite_dir
    )
    catalogue, scenarios, suite_error = _load_authored_suite(resolved_suite)
    proved: list[tuple[Scenario, Proof]] = (
        _prove_authored_scenarios(resolved_snapshot, inspection, catalogue, scenarios)
        if catalogue is not None and scenarios and not suite_error
        else []
    )

    checks: list[ProofCheck] = [
        _check_pinned_image(
            inspection,
            verify_digest=verify_digest,
            startup_probe_result=startup_probe_result,
        )
    ]

    reset_check, baseline_digest, reset_digests = _check_double_reset(
        resolved_snapshot, inspection, proved
    )
    checks.append(reset_check)
    checks.append(_check_reference_scenarios(proved, suite_error))
    checks.append(
        _check_wrong_answer_via_scenarios(resolved_snapshot, proved, suite_error)
    )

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
    suite_dir: Path | None = None,
    verify_digest: Callable[[str], str] | None = None,
    startup_probe_result: AgentStartupProbeResult | Mapping[str, Any] | None = None,
) -> ContainerProofReport:
    """Run all 4 mandatory proof checks on a harness-authored container world and suite."""
    return prove_snapshot(
        inspection,
        Path(world_dir),
        suite_dir=suite_dir,
        verify_digest=verify_digest,
        startup_probe_result=startup_probe_result,
    )


__all__ = [
    "prove_container_world",
    "prove_snapshot",
]
