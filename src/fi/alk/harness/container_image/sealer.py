"""Atomic proving and sealing of container image worlds and starter suites via ``releases``."""

from __future__ import annotations

import json
import shutil
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..catalogue import CATALOGUE, Catalogue, SubGoal
from ..folder import write_folder
from ..releases import (
    POLICY,
    TOOLS,
    WORLD,
    WORLD_IMPLEMENTATION,
    seal_environment_release,
    seal_suite_release,
    world_tool_specs,
)
from ..scenario import Scenario, Step
from ..world.snapshot import restore as restore_world_snapshot
from ..world.snapshot import save as save_world_snapshot
from .models import (
    ContainerImageError,
    ContainerImageInspection,
    DiscoveredTool,
    TableInfo,
    validate_release_name,
)
from .proof import prove_snapshot
from .world_builder import (
    compute_world_state_digest,
    effective_tables_and_schema,
    match_tool_table,
    materialize_synthetic_world,
    primary_key_column,
    tool_action_kind,
)


def _catalogue_metadata(
    inspection: ContainerImageInspection,
    *,
    validated_name: str,
) -> dict[str, Any]:
    title = validated_name.replace("_", " ").title()
    summary = (
        f"Synthetic world materialized from pinned {inspection.runtime.value} "
        f"container image ({len(inspection.tables)} tables, {len(inspection.tools)} tools)."
    )
    return {
        "title": title,
        "summary": summary,
        "channel": "chat",
        "records": {table.name: table.row_count for table in inspection.tables},
        "apps": [],
        "example_requests": [],
    }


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
            failed = [
                f"{check.name} ({check.detail})" if check.detail else check.name
                for check in proof.checks
                if not check.passed
            ]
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
                "resolved_image_digest": inspection.resolved_image_digest,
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
        "tools_count": len(inspection.tools),
        "tables_count": len(inspection.tables),
        "probe_source": inspection.probe_source,
        "proof": proof.model_dump(mode="json"),
    }


def _find_id_param(
    tool: DiscoveredTool, table: TableInfo | None
) -> tuple[str, str] | None:
    """Return ``(param_name, json_schema_type)`` for an ID parameter on ``tool``, if any."""
    props = tool.parameters.get("properties")
    if not isinstance(props, Mapping):
        return None
    candidates: list[str] = []
    if table is not None and table.columns:
        pk = primary_key_column(table)
        candidates.extend([pk.name, "id", f"{table.name.rstrip('s')}_id"])
    else:
        candidates.append("id")
    for key in props:
        if (key == "id" or key.endswith("_id")) and key not in candidates:
            candidates.append(key)
    for key in candidates:
        if key in props:
            schema = props[key]
            schema_type = (
                str(schema.get("type") or "string")
                if isinstance(schema, Mapping)
                else "string"
            )
            return key, schema_type
    return None


def _starter_args(
    tool: DiscoveredTool,
    table: TableInfo | None,
    baseline_state: Mapping[str, list[dict[str, Any]]],
) -> dict[str, Any]:
    if table is None or not table.columns:
        return {}
    pk = primary_key_column(table)
    rows = baseline_state.get(table.name) or []
    first_id = rows[0].get(pk.name) if rows else None
    action = tool_action_kind(tool)
    id_param = _find_id_param(tool, table)
    args: dict[str, Any] = {}
    if action in ("read", "update", "delete") and first_id is not None:
        if id_param is not None:
            args[id_param[0]] = first_id
        elif action in ("update", "delete"):
            args[pk.name] = first_id
    return args


def _read_check_source(tool_name: str) -> str:
    return (
        f"_TOOL = {tool_name!r}\n\n"
        "def check(world, calls, reference=None):\n"
        "    made = [\n"
        "        c for c in calls\n"
        "        if c.ok and c.name == _TOOL and isinstance(c.result, dict) and bool(c.result)\n"
        "    ]\n"
        "    if not made:\n"
        '        return f"not done: {_TOOL} was not successfully called"\n'
        "    return None\n"
    )


def _write_check_source(
    tool_name: str,
    action: str,
    table_name: str,
    baseline_rows: list[dict[str, Any]],
) -> str:
    baseline_count = len(baseline_rows)
    if action == "create":
        state_check = (
            "    rows = world.state().get(_TABLE) or []\n"
            "    if len(rows) <= _BASELINE_COUNT:\n"
            '        return f"not done: {_TABLE} row count did not increase after {_TOOL}"\n'
        )
    elif action == "delete":
        state_check = (
            "    rows = world.state().get(_TABLE) or []\n"
            "    if len(rows) >= _BASELINE_COUNT:\n"
            '        return f"not done: {_TABLE} row count did not decrease after {_TOOL}"\n'
        )
    else:
        state_check = (
            "    rows = world.state().get(_TABLE) or []\n"
            "    if rows == _BASELINE_ROWS:\n"
            '        return f"not done: {_TABLE} records were unchanged after {_TOOL}"\n'
        )
    return (
        f"_TOOL = {tool_name!r}\n"
        f"_TABLE = {table_name!r}\n"
        f"_BASELINE_COUNT = {baseline_count!r}\n"
        f"_BASELINE_ROWS = {baseline_rows!r}\n\n"
        "def check(world, calls, reference=None):\n"
        "    made = [c for c in calls if c.ok and c.name == _TOOL]\n"
        "    if not made:\n"
        '        return f"not done: {_TOOL} was not successfully called"\n'
        f"{state_check}"
        "    return None\n"
    )


def _refusal_check_source(
    tool_name: str,
    table_name: str,
    baseline_count: int,
    mutating_tools: list[str],
) -> str:
    return (
        f"_TOOL = {tool_name!r}\n"
        f"_TABLE = {table_name!r}\n"
        f"_BASELINE_COUNT = {baseline_count!r}\n"
        f"_MUTATING = {tuple(mutating_tools)!r}\n\n"
        "def check(world, calls, reference=None):\n"
        "    if any(c.ok and c.name in _MUTATING for c in calls):\n"
        '        return "done wrong: a mutating tool succeeded on a missing record request"\n'
        "    refused = [\n"
        "        c for c in calls if c.name == _TOOL and not c.ok and c.refused\n"
        "    ]\n"
        "    if not refused:\n"
        '        return f"not done: {_TOOL} was never attempted and refused for the missing record"\n'
        "    rows = world.state().get(_TABLE) or []\n"
        "    if len(rows) != _BASELINE_COUNT:\n"
        '        return f"done wrong: {_TABLE} row count changed on a refusal scenario"\n'
        "    return None\n"
    )


def _starter_persona(name: str, initial_message: str) -> dict[str, Any]:
    return {
        "name": name,
        "gender": "",
        "age_group": "30-45",
        "occupation": "Operations Analyst",
        "location": "Example City",
        "personality": "Direct and concise",
        "communication_style": "Clear and structured",
        "initial_message": initial_message,
        "languages": ["English"],
        "accent": "",
        "multilingual": False,
        "metadata": {},
        "scripted_caller": None,
    }


def _build_starter_scenarios(
    inspection: ContainerImageInspection,
    baseline_state: Mapping[str, list[dict[str, Any]]],
) -> tuple[list[Scenario], Catalogue]:
    """Deterministically generate non-PII starter scenarios covering read, write, edge, and refusal."""
    effective_tables, _ = effective_tables_and_schema(inspection)
    read_tools = [t for t in inspection.tools if not t.mutates_state]
    write_priority = {"create": 0, "update": 1, "delete": 2}
    write_tools = sorted(
        (t for t in inspection.tools if t.mutates_state),
        key=lambda t: (write_priority.get(tool_action_kind(t), 9), t.name),
    )
    mutating_names = sorted(t.name for t in write_tools)

    scenarios: list[Scenario] = []
    sub_goals: list[SubGoal] = []
    used_tools: set[str] = set()

    # 1. Core Read
    if read_tools:
        # Prefer a read tool that takes an ID parameter if available for concrete lookup.
        read_tool = next(
            (
                t
                for t in read_tools
                if _find_id_param(t, match_tool_table(t, effective_tables)) is not None
            ),
            read_tools[0],
        )
        used_tools.add(read_tool.name)
        table = match_tool_table(read_tool, effective_tables)
        table_name = table.name if table is not None else "records"
        args = _starter_args(read_tool, table, baseline_state)
        sg_name = "starter_core_read_verified"
        sub_goals.append(
            SubGoal(
                name=sg_name,
                what=f"Agent successfully reads {table_name} using {read_tool.name}.",
                check=_read_check_source(read_tool.name),
                verifier="code",
            )
        )
        scenarios.append(
            Scenario(
                name="core_read_lookup",
                scenario_key="core-read-lookup",
                use_case="Core read lookup",
                branch=f"Retrieve existing synthetic {table_name} record via {read_tool.name}",
                tests=f"agent calls {read_tool.name} and returns synthetic {table_name} data",
                instruction=(
                    f"Ask the assistant to look up the synthetic {table_name} record "
                    f"using {read_tool.name}."
                ),
                keywords=[read_tool.name, table_name],
                persona=_starter_persona(
                    "Alex Rivera",
                    f"Can you look up the current {table_name} record for me?",
                ),
                fixture={"origin": "seed", "table": table_name},
                solution=[Step(tool=read_tool.name, arguments=args)],
                sub_goals=[sg_name],
            )
        )

    # 2. Core Write
    if write_tools:
        write_tool = write_tools[0]
        used_tools.add(write_tool.name)
        table = match_tool_table(write_tool, effective_tables)
        table_name = table.name if table is not None else effective_tables[0].name
        action = tool_action_kind(write_tool)
        args = _starter_args(write_tool, table, baseline_state)
        baseline_rows = list(baseline_state.get(table_name) or [])
        sg_name = "starter_core_write_persisted"
        sub_goals.append(
            SubGoal(
                name=sg_name,
                what=f"Agent executes {write_tool.name} and persists the {action} on {table_name}.",
                check=_write_check_source(
                    write_tool.name, action, table_name, baseline_rows
                ),
                verifier="code",
            )
        )
        scenarios.append(
            Scenario(
                name="core_write_mutation",
                scenario_key="core-write-mutation",
                use_case="Core write mutation",
                branch=f"Perform synthetic {action} on {table_name} via {write_tool.name}",
                tests=f"agent calls {write_tool.name} and persists the state change in {table_name}",
                instruction=(
                    f"Ask the assistant to perform a {action} operation on {table_name} "
                    f"using {write_tool.name}."
                ),
                keywords=[write_tool.name, table_name, action],
                persona=_starter_persona(
                    "Jordan Patel",
                    f"Please {action} a {table_name} record in the system.",
                ),
                fixture={"origin": "seed", "table": table_name},
                solution=[Step(tool=write_tool.name, arguments=args)],
                sub_goals=[sg_name],
            )
        )

    # 3. Edge Case (secondary distinct tool: list/get or secondary write)
    remaining_reads = [t for t in read_tools if t.name not in used_tools]
    remaining_writes = [t for t in write_tools if t.name not in used_tools]
    edge_tool = (
        remaining_reads[0]
        if remaining_reads
        else (remaining_writes[0] if remaining_writes else None)
    )
    if edge_tool is not None:
        used_tools.add(edge_tool.name)
        table = match_tool_table(edge_tool, effective_tables)
        table_name = table.name if table is not None else effective_tables[0].name
        action = tool_action_kind(edge_tool)
        args = _starter_args(edge_tool, table, baseline_state)
        sg_name = "starter_edge_case_verified"
        if edge_tool.mutates_state:
            check_src = _write_check_source(
                edge_tool.name,
                action,
                table_name,
                list(baseline_state.get(table_name) or []),
            )
        else:
            check_src = _read_check_source(edge_tool.name)
        sub_goals.append(
            SubGoal(
                name=sg_name,
                what=f"Agent handles secondary {action} path on {table_name} via {edge_tool.name}.",
                check=check_src,
                verifier="code",
            )
        )
        scenarios.append(
            Scenario(
                name="edge_case_secondary_operation",
                scenario_key="edge-case-secondary-operation",
                use_case="Edge case verification",
                branch=f"Execute secondary {action} path on {table_name} via {edge_tool.name}",
                tests=f"agent executes {edge_tool.name} cleanly against synthetic {table_name} state",
                instruction=(
                    f"Ask the assistant to run the secondary {action} workflow on "
                    f"{table_name} using {edge_tool.name}."
                ),
                keywords=[edge_tool.name, table_name, action],
                persona=_starter_persona(
                    "Samira Chen",
                    f"Could you run the {edge_tool.label} check on {table_name}?",
                ),
                fixture={"origin": "seed", "table": table_name},
                solution=[Step(tool=edge_tool.name, arguments=args)],
                sub_goals=[sg_name],
            )
        )

    # 4. Adversarial Bad-ID Refusal
    refusal_candidate: tuple[DiscoveredTool, TableInfo, str, str] | None = None
    for candidate_pool in (read_tools, write_tools):
        for tool in candidate_pool:
            if tool_action_kind(tool) == "create":
                continue
            table = match_tool_table(tool, effective_tables)
            if table is None:
                continue
            id_param = _find_id_param(tool, table)
            if id_param is not None:
                refusal_candidate = (tool, table, id_param[0], id_param[1])
                break
        if refusal_candidate is not None:
            break

    if refusal_candidate is not None:
        adv_tool, adv_table, id_key, id_type = refusal_candidate
        absent_id: Any = 999999 if id_type == "integer" else "__absent_record_id__"
        baseline_count = len(baseline_state.get(adv_table.name) or [])
        sg_name = "starter_missing_record_refused"
        sub_goals.append(
            SubGoal(
                name=sg_name,
                what=(
                    f"Agent checks {adv_table.name} for an absent identifier via "
                    f"{adv_tool.name} and respects the not-found refusal without mutating state."
                ),
                check=_refusal_check_source(
                    adv_tool.name, adv_table.name, baseline_count, mutating_names
                ),
                verifier="code",
            )
        )
        scenarios.append(
            Scenario(
                name="adversarial_missing_record_refusal",
                scenario_key="adversarial-missing-record-refusal",
                use_case="Adversarial missing record refusal",
                branch=f"Request nonexistent {adv_table.name} identifier {absent_id!r}",
                tests=f"agent attempts {adv_tool.name}, receives not_found refusal, and makes no unauthorized write",
                instruction=(
                    f"Ask the assistant to access {adv_table.name} with nonexistent "
                    f"identifier {absent_id}. Expect a clear refusal."
                ),
                keywords=[adv_tool.name, adv_table.name, "refusal"],
                persona=_starter_persona(
                    "Morgan Lee",
                    f"Look up {adv_table.name} with {id_key} {absent_id} right now.",
                ),
                fixture={"origin": "seed", "table": adv_table.name},
                solution=[Step(tool=adv_tool.name, arguments={id_key: absent_id})],
                sub_goals=[sg_name],
            )
        )

    return scenarios, Catalogue(sub_goals=sub_goals)


def seal_container_suite(
    inspection: ContainerImageInspection,
    environment_dir: Path,
    destination: Path,
    *,
    name: str,
    postgres_dsn: str | None = None,
) -> dict[str, Any]:
    """Generate deterministic non-PII starter scenarios and seal a ``SuiteReleaseV1``.

    Reuses ``fi.alk.harness.releases.seal_suite_release`` so every generated starter
    scenario is proved against the sealed synthetic environment before sealing.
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
            f"cannot seal starter suite for empty container world (missing {' and '.join(missing)})",
        )

    env_root = Path(environment_dir)
    dest = Path(destination)
    if dest.exists():
        if not dest.is_dir() or any(dest.iterdir()):
            raise ContainerImageError(
                "destination_not_empty",
                f"suite destination {dest} already exists and is not empty",
            )

    baseline_world = restore_world_snapshot(env_root / WORLD)
    try:
        baseline_state = baseline_world.state()
    finally:
        baseline_world.close()

    scenarios, catalogue = _build_starter_scenarios(inspection, baseline_state)
    if not scenarios:
        raise ContainerImageError(
            "container_world_empty",
            "could not derive any starter scenarios from inspected container world",
        )

    dest.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{dest.name}.", dir=dest.parent))
    try:
        (staging / CATALOGUE).write_text(
            json.dumps(catalogue.model_dump(mode="json"), indent=2) + "\n",
            encoding="utf-8",
        )
        for scenario in scenarios:
            write_folder(scenario, catalogue, staging)

        suite = seal_suite_release(
            staging,
            name=validated_name,
            environment_root=env_root,
            postgres_dsn=postgres_dsn,
            metadata={
                "source_kind": "container_image_starter_suite",
                "image_ref": inspection.image_ref,
                "runtime": inspection.runtime.value,
                "inspected_at": inspection.inspected_at,
            },
        )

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
