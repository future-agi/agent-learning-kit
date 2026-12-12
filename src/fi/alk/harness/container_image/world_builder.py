"""Schema preparation and harness-authored workspace bridging for container image worlds.

Instead of synthesizing CRUD handlers or seed rows from tool/column name word lists,
container image worlds feed the inspected canonical ``SourceModel`` and ``ToolDefinition``
schemas into ALK's existing harness authoring pipeline (``fi.alk.harness.design``), where
the harness authors synthetic non-PII seed data, tool handlers (validated by
``design.handlers``), scenarios, and coded sub-goals.
"""

from __future__ import annotations

import json
import re
import sqlite3
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from ..design.contract import write_contract
from ..design.handlers import source_problems
from ..design.proof import ViewProof
from ..design.schema import unseeded_schema
from ..design.session import open_for_designing, unfinished
from ..design.tools import Approve
from ..design.workspace import (
    Design,
    load_design,
    save_design,
)
from ..releases import POLICY, POLICY_TABLE, TOOLS
from ..source_model import (
    LogicalType,
    SourceModel,
    SourceTable,
)
from ..world.runtime import GeneratedWorld
from ..world.snapshot import (
    HANDLERS,
    MANIFEST,
    restore as restore_world_snapshot,
    saved as world_saved,
    world_state_digest,
)
from .ddl_introspect import render_sqlite_schema_sql
from .models import ContainerImageError, ContainerImageInspection, validate_release_name
from .sqlite_introspect import quote_sql_identifier, require_sql_identifier

SOURCE_MODEL_FILE = "source_model.json"
IMAGE_INSPECTION_FILE = "image_inspection.json"


class _ReadOnlyStateView:
    """Thin adapter letting ``snapshot.world_state_digest`` read a ``GeneratedWorld``."""

    def __init__(self, world: GeneratedWorld) -> None:
        self._world = world

    def read_only(self) -> GeneratedWorld:
        return self._world


def compute_world_state_digest(world: GeneratedWorld) -> str:
    """Canonical state digest delegated strictly to ``fi.alk.harness.world.snapshot``."""
    return world_state_digest(_ReadOnlyStateView(world))


def _safe_ident(name: str, *, label: str) -> str:
    try:
        return require_sql_identifier(name, label=label)
    except ValueError as exc:
        raise ContainerImageError("image_schema_invalid", str(exc)) from exc


def primary_key_columns(table: SourceTable) -> tuple[str, ...]:
    """Return declared primary key columns, falling back to the first column if none declared."""
    if table.primary_key:
        return table.primary_key
    if table.columns:
        return (table.columns[0].name,)
    return ()


def _verify_world_schema_clean(
    world: GeneratedWorld, expected_tables: set[str]
) -> None:
    """Verify untrusted schema_sql created ONLY expected empty tables."""
    allowed_tables = expected_tables | {POLICY_TABLE, "sqlite_sequence"}
    master_rows = world.store.query(
        "SELECT type, name FROM sqlite_master ORDER BY type, name"
    )
    found_tables: set[str] = set()
    for entry in master_rows:
        obj_type = str(entry["type"])
        obj_name = str(entry["name"])
        if obj_type == "table" and obj_name in allowed_tables:
            found_tables.add(obj_name)
            continue
        if obj_type == "index" and obj_name.startswith("sqlite_autoindex_"):
            continue
        raise ContainerImageError(
            "image_schema_invalid",
            f"disallowed SQLite object created by schema_sql: {obj_type} {obj_name!r}",
        )
    temp_rows = world.store.query(
        "SELECT type, name FROM sqlite_temp_master ORDER BY type, name"
    )
    for entry in temp_rows:
        obj_type = str(entry["type"])
        obj_name = str(entry["name"])
        raise ContainerImageError(
            "image_schema_invalid",
            f"disallowed temporary SQLite object created by schema_sql: {obj_type} {obj_name!r}",
        )
    tables_to_verify_empty = (
        expected_tables | {POLICY_TABLE} | (found_tables & {"sqlite_sequence"})
    )
    for table_name in sorted(tables_to_verify_empty):
        quoted_check = quote_sql_identifier(_safe_ident(table_name, label="table name"))
        count_row = world.store.query(f"SELECT COUNT(*) AS cnt FROM {quoted_check}")
        existing_count = int(count_row[0]["cnt"]) if count_row else 0
        if existing_count != 0:
            raise ContainerImageError(
                "image_schema_invalid",
                f"schema_sql must not pre-populate table {table_name!r} (found {existing_count} rows)",
            )


def _source_model_to_sqlite_ddl(source_model: SourceModel) -> str:
    """Render canonical SQLite DDL from a ``SourceModel`` without re-regexing SQL."""
    raw_tables: list[dict[str, Any]] = []
    raw_rels: list[dict[str, str]] = []
    check_enums: dict[tuple[str, str], list[str]] = {}
    for table in source_model.tables:
        pk_set = set(table.primary_key)
        cols: list[dict[str, Any]] = []
        for col in table.columns:
            sql_type = col.native_type.strip() if col.native_type.strip() else "TEXT"
            cols.append(
                {
                    "name": col.name,
                    "type": sql_type,
                    "nullable": col.nullable,
                    "primary_key": col.name in pk_set,
                    "default": col.default_expression,
                }
            )
            if col.logical_type is LogicalType.ENUM and col.enum_values:
                check_enums[(table.name, col.name)] = list(col.enum_values)
        raw_tables.append({"name": table.name, "columns": cols})
        for fk in table.foreign_keys:
            for from_col, to_col in zip(fk.columns, fk.referenced_columns, strict=True):
                raw_rels.append(
                    {
                        "from_table": table.name,
                        "from_column": from_col,
                        "to_table": fk.referenced_table,
                        "to_column": to_col,
                    }
                )
    return render_sqlite_schema_sql(raw_tables, raw_rels, check_enums)


def effective_source_model_and_schema(
    inspection: ContainerImageInspection,
) -> tuple[SourceModel, str]:
    """Apply ``drop_column`` PII choices on ``SourceModel``, refusing PK/FK drops.

    Primary key checks run before foreign key checks so a primary key that is also
    referenced by a child table reports ``cannot drop primary key column``.
    """
    dropped: set[tuple[str, str]] = {
        (item.table, item.column)
        for item in inspection.personal_data
        if item.action == "drop_column"
    }
    if not dropped:
        return inspection.source_model, inspection.schema_sql

    tables_by_name = {table.name: table for table in inspection.source_model.tables}
    fk_columns: set[tuple[str, str]] = set()
    for table in inspection.source_model.tables:
        for fk in table.foreign_keys:
            for col in fk.columns:
                fk_columns.add((table.name, col))
            for ref_col in fk.referenced_columns:
                fk_columns.add((fk.referenced_table, ref_col))

    for table_name, col_name in sorted(dropped):
        table = tables_by_name.get(table_name)
        if table is not None and table.columns:
            col_obj = next((c for c in table.columns if c.name == col_name), None)
            if col_obj is not None:
                pk_cols = set(primary_key_columns(table))
                if col_name in pk_cols or len(table.columns) <= 1:
                    raise ContainerImageError(
                        "image_schema_invalid",
                        f"cannot drop primary key column {table_name}.{col_name}",
                    )
        if (table_name, col_name) in fk_columns:
            raise ContainerImageError(
                "image_schema_invalid",
                f"cannot drop foreign key column {table_name}.{col_name}",
            )

    rebuilt_tables: list[SourceTable] = []
    for table in inspection.source_model.tables:
        kept_columns = tuple(
            col for col in table.columns if (table.name, col.name) not in dropped
        )
        kept_names = {col.name for col in kept_columns}
        kept_unique = tuple(
            key for key in table.unique_keys if all(c in kept_names for c in key)
        )
        kept_fks = tuple(
            fk for fk in table.foreign_keys if all(c in kept_names for c in fk.columns)
        )
        kept_checks = tuple(
            ck
            for ck in table.check_constraints
            if not any(
                f'"{col}"' in ck.expression
                or ck.name == f"ck_{table.name}_{col}_in"
                or re.search(
                    rf"(?<![A-Za-z0-9_]){re.escape(col)}(?![A-Za-z0-9_])",
                    re.sub(r"'(?:[^']|'')*'", "''", ck.expression),
                )
                is not None
                for tbl, col in dropped
                if tbl == table.name
            )
        )
        rebuilt_tables.append(
            SourceTable(
                name=table.name,
                columns=kept_columns,
                primary_key=tuple(c for c in table.primary_key if c in kept_names),
                unique_keys=kept_unique,
                foreign_keys=kept_fks,
                check_constraints=kept_checks,
            )
        )

    effective_model = SourceModel.create(
        source_digest=inspection.source_model.source_digest,
        engine=inspection.source_model.engine,
        engine_version=inspection.source_model.engine_version,
        tables=tuple(rebuilt_tables),
        processes=inspection.source_model.processes,
        interfaces=inspection.source_model.interfaces,
        actions=inspection.source_model.actions,
        configuration_names=inspection.source_model.configuration_names,
        migrations=inspection.source_model.migrations,
        seeds=inspection.source_model.seeds,
        evidence=inspection.source_model.evidence,
        unsupported=inspection.source_model.unsupported,
    )
    rebuilt_sql = _source_model_to_sqlite_ddl(effective_model)
    return effective_model, rebuilt_sql


def validate_inspection_schema(
    inspection: ContainerImageInspection,
) -> tuple[SourceModel, str]:
    """Validate raw and effective ``schema_sql`` under the SQLite store authorizer."""
    effective_model, effective_schema_sql = effective_source_model_and_schema(
        inspection
    )
    expected_tables = {table.name for table in effective_model.tables}

    schemas_to_check: list[str] = []
    if inspection.schema_sql.strip():
        schemas_to_check.append(inspection.schema_sql.strip())
    if (
        effective_schema_sql.strip()
        and effective_schema_sql.strip() != inspection.schema_sql.strip()
    ):
        schemas_to_check.append(effective_schema_sql.strip())

    for sql in schemas_to_check:
        check_world = GeneratedWorld(":memory:", kind="sqlite")
        try:
            check_world.store.apply(
                sql + "\n\n" + f'CREATE TABLE IF NOT EXISTS "{POLICY_TABLE}" '
                "(name TEXT PRIMARY KEY, value TEXT NOT NULL);"
            )
            _verify_world_schema_clean(check_world, expected_tables)
        except sqlite3.Error as exc:
            raise ContainerImageError(
                "container_world_unmaterializable",
                f"failed to validate SQLite schema from container image: {exc}",
            ) from exc
        finally:
            check_world.close()

    return effective_model, effective_schema_sql


def build_authoring_brief(
    inspection: ContainerImageInspection,
    effective_model: SourceModel,
    *,
    effective_schema_sql: str,
    scenario_count: int = 10,
) -> str:
    """Build a structured harness authoring brief from the canonical ``SourceModel``."""
    target_scenarios = max(1, int(scenario_count))
    lines: list[str] = [
        f"Container image world derived from pinned image {inspection.image_ref} "
        f"(runtime: {inspection.runtime.value}, engine: {effective_model.engine}).",
        "",
        "The person has already inspected and reviewed the tables, tools, personal data, "
        "and relationships below. Do not run an interview — call `propose_design` directly "
        "so they can approve the proposed use cases.",
        "- Agent type (modality) is `chat`. Leave `dependencies` empty (never list the "
        "container image, database, or service under `dependencies`).",
        "- Propose 3–6 realistic use cases covering every mutating tool, plus at least one "
        "refusal or abstention case (either an `outcome='no_change'` abstention scenario "
        "whose negative controls attempt the forbidden change and fail the checks, or a "
        "scenario whose reference solution exercises a clean tool refusal with no mutation).",
        f"- Starter suite size: author and prove {target_scenarios} distinct scenarios "
        "covering all proposed use cases (adding realistic branches/variations per use case "
        "to reach the full target count) before calling `finish_design`.",
        "- Once approved, author synthetic non-PII seed data honoring every `personal_data` "
        "action below (never copy or assume raw production rows).",
        "- `tools.json` is already pre-populated with the image's tools: keep every tool's "
        "name, `parameters` schema, and `mutates_state` intact, and attach each tool's "
        "handler with `change_tool`. Never call `define_tool` or `drop_tool` on image tools.",
        "- PostgreSQL hosted runs do not enforce the image's inherited foreign keys, CHECK "
        "constraints, or enum constraints, so the tool handlers themselves must validate "
        "inputs and cleanly refuse any call that violates those constraints.",
        "",
        "Tables:",
    ]
    for table in effective_model.tables:
        col_desc = ", ".join(
            f"{col.name}:{col.logical_type.value}"
            + (f" enum={list(col.enum_values)}" if col.enum_values else "")
            + (" PK" if col.name in table.primary_key else "")
            + (" NOT NULL" if not col.nullable else "")
            for col in table.columns
        )
        scale = inspection.table_row_counts.get(table.name, 0)
        lines.append(f"- {table.name} (source rows: {scale}): {col_desc}")
        for fk in table.foreign_keys:
            lines.append(
                f"  FK ({', '.join(fk.columns)}) -> "
                f"{fk.referenced_table}({', '.join(fk.referenced_columns)})"
            )
        for ck in table.check_constraints:
            lines.append(f"  CHECK {ck.name}: {ck.expression}")

    lines.append("")
    lines.append("Tools:")
    actions_by_name = {action.name: action for action in effective_model.actions}
    for tool in inspection.tool_definitions:
        action = actions_by_name.get(tool.name)
        ref = (
            f" [{action.implementation_kind}: {action.implementation_ref}]"
            if action
            else ""
        )
        mode = "mutating" if tool.mutates_state else "read_only"
        lines.append(f"- {tool.name}{ref} ({mode}): {tool.description}")

    if inspection.personal_data:
        lines.append("")
        lines.append("Personal data handling:")
        for pii in inspection.personal_data:
            lines.append(f"- {pii.table}.{pii.column} ({pii.kind}): {pii.action}")

    if effective_schema_sql.strip():
        lines.append("")
        lines.append("Reference SQLite DDL:")
        lines.append(effective_schema_sql.strip())

    return "\n".join(lines)


def prepare_container_image_workspace(
    inspection: ContainerImageInspection,
    workspace: Path,
    *,
    name: str,
    modality: Literal["chat", "voice"] = "chat",
    scenario_count: int = 4,
) -> Path:
    """Prepare a standard ALK design workspace from a container image's ``SourceModel``.

    Writes ``source_model.json``, ``image_inspection.json``, ``tools.json``, ``policy.json``,
    ``design.json`` (in ``stage="interview"``, pending caller approval), and ``contract.json``
    so ALK's harness sub-agents can propose the design and, once approved, author the world
    handlers, synthetic seed data, and starter suite.
    """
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
            f"cannot prepare empty container world workspace (missing {' and '.join(missing)})",
        )

    effective_model, effective_schema_sql = validate_inspection_schema(inspection)
    root = Path(workspace)
    root.mkdir(parents=True, exist_ok=True)

    (root / SOURCE_MODEL_FILE).write_text(
        effective_model.model_dump_json(indent=2) + "\n",
        encoding="utf-8",
    )
    (root / IMAGE_INSPECTION_FILE).write_text(
        json.dumps(
            {
                "image_ref": inspection.image_ref,
                "resolved_image_digest": inspection.resolved_image_digest,
                "runtime": inspection.runtime.value,
                "probe_source": inspection.probe_source,
                "inspected_at": inspection.inspected_at,
                "table_row_counts": dict(inspection.table_row_counts),
                "personal_data": [
                    item.model_dump(mode="json") for item in inspection.personal_data
                ],
                "not_read": [
                    item.model_dump(mode="json") for item in inspection.not_read
                ],
                "schema_sql": effective_schema_sql,
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    (root / TOOLS).write_text(
        json.dumps(
            [
                tool.model_dump(mode="json", exclude_none=True)
                for tool in inspection.tool_definitions
            ],
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (root / POLICY).write_text(
        json.dumps({"rules": []}, indent=2) + "\n", encoding="utf-8"
    )

    requirements = build_authoring_brief(
        inspection,
        effective_model,
        effective_schema_sql=effective_schema_sql,
        scenario_count=scenario_count,
    )
    inherited_schema: list[str] = []
    if effective_schema_sql.strip():
        with tempfile.TemporaryDirectory(prefix="alk-image-schema-") as tmp_dir:
            schema_db = Path(tmp_dir) / "schema.sqlite"
            probe_world = GeneratedWorld(str(schema_db), kind="sqlite")
            try:
                probe_world.store.apply(effective_schema_sql)
            finally:
                probe_world.close()
            inherited_schema = unseeded_schema(schema_db)
    # Start in stage="interview" with proposal=None so the person reviews and approves
    # the design before the harness authors the world and starter suite.
    design = Design(
        name=validated_name,
        requirements=requirements,
        modality=modality,
        inherited_schema=inherited_schema,
        proposal=None,
        stage="interview",
        scenario_count=max(1, scenario_count),
    )
    save_design(root, design)
    write_contract(root, design)
    return root


async def author_container_image_workspace(
    inspection: ContainerImageInspection,
    workspace: Path,
    output: Path,
    *,
    name: str,
    approve: Approve,
    postgres_dsn: Callable[[], str],
    ask: Callable[..., Any] | None = None,
    on_event: Callable[[Any], None] | None = None,
    modality: Literal["chat", "voice"] = "chat",
    scenario_count: int = 4,
    max_reopens: int = 6,
    max_nudges: int = 8,
) -> Path:
    """Author a container image world and starter suite using ALK's design harness sub-agents.

    Requires an explicit caller-supplied ``approve`` callback (never auto-approves on the
    person's behalf) so the person approves the design proposal before world and suite
    authoring proceeds.
    """
    if not callable(approve):
        raise ContainerImageError(
            "approval_callback_required",
            "author_container_image_workspace requires an explicit approve callback",
        )

    root = prepare_container_image_workspace(
        inspection,
        workspace,
        name=name,
        modality=modality,
        scenario_count=scenario_count,
    )
    out = Path(output)
    out.mkdir(parents=True, exist_ok=True)

    view_proof = ViewProof(root, postgres_dsn)
    try:
        prompt = (
            "The container image schema and tool inventory have been inspected into "
            f"{SOURCE_MODEL_FILE} and {TOOLS}. Review them and call propose_design directly "
            "(with modality='chat' and empty dependencies) so the person can approve the "
            "environment design. Once approved, author the schema, varied realistic non-PII "
            "baseline data honoring every personal_data action, each pre-populated tool "
            "handler using change_tool (keeping name, parameters, and mutates_state intact), "
            "the simulator prompt, coded sub-goals, and grounded scenarios (including at "
            "least one refusal or abstention scenario with failing negative controls), then "
            "run save_world and finish_design."
        )
        for _ in range(max_reopens):
            stage, tools = open_for_designing(
                root,
                approve=approve,
                postgres_dsn=postgres_dsn,
                output=out,
                view_proof=view_proof,
                ask=ask,
                container_image=inspection,
            )
            async with stage:
                await stage.say(prompt, on_event=on_event)
                for _ in range(max_nudges):
                    if tools.done or tools.reopen:
                        break
                    await stage.say(
                        unfinished(load_design(root).stage), on_event=on_event
                    )
            if tools.done:
                return root
            if not tools.reopen:
                break
            prompt = (
                "[You were opened again with the tools for what you saved: "
                "carry on where you were.]"
            )
    finally:
        view_proof.close()

    raise ContainerImageError(
        "container_authoring_incomplete",
        "harness authoring session ended before finishing world and starter suite",
    )


def validate_authored_world_snapshot(
    inspection: ContainerImageInspection,
    world_dir: Path,
) -> tuple[SourceModel, list[str]]:
    """Validate an authored world snapshot against the image's effective ``SourceModel``.

    Verifies that:
    - the snapshot exists and restores cleanly;
    - all expected tables exist and dropped PII columns are absent;
    - every discovered tool has a handler on disk; and
    - every handler passes ``fi.alk.harness.design.handlers.source_problems`` AST checks.
    """
    effective_model, _ = effective_source_model_and_schema(inspection)
    root = Path(world_dir)
    if not world_saved(root) or not (root / MANIFEST).is_file():
        raise ContainerImageError(
            "authored_world_missing",
            f"no authored world snapshot found at {root}; author the world with the harness first",
        )

    dropped_by_table: dict[str, set[str]] = {}
    for item in inspection.personal_data:
        if item.action == "drop_column":
            dropped_by_table.setdefault(item.table, set()).add(item.column)

    world = restore_world_snapshot(root)
    try:
        state = world.state()
        missing_tables = sorted(
            table.name for table in effective_model.tables if table.name not in state
        )
        if missing_tables:
            raise ContainerImageError(
                "authored_world_invalid",
                f"authored world is missing expected tables: {', '.join(missing_tables)}",
            )

        for table in effective_model.tables:
            dropped_cols = dropped_by_table.get(table.name)
            if not dropped_cols:
                continue
            quoted = quote_sql_identifier(_safe_ident(table.name, label="table name"))
            actual_cols = {
                str(row["name"])
                for row in world.store.query(f"PRAGMA table_info({quoted})")
            }
            leaked = sorted(actual_cols & dropped_cols)
            if leaked:
                raise ContainerImageError(
                    "authored_world_invalid",
                    f"authored world table {table.name!r} still contains dropped personal data columns: {', '.join(leaked)}",
                )

        expected_tools = {tool.name for tool in inspection.tool_definitions}
        missing_handlers = sorted(expected_tools - set(world.handlers))
        if missing_handlers:
            raise ContainerImageError(
                "authored_world_invalid",
                f"authored world is missing handlers for tools: {', '.join(missing_handlers)}",
            )

        handler_issues: list[str] = []
        for tool_name in sorted(expected_tools):
            handler_path = root / HANDLERS / f"{tool_name}.py"
            source = (
                handler_path.read_text(encoding="utf-8")
                if handler_path.is_file()
                else world.handlers.get(tool_name, "")
            )
            problems = source_problems(source)
            if problems:
                handler_issues.append(f"{tool_name}: {'; '.join(problems)}")
        if handler_issues:
            raise ContainerImageError(
                "authored_world_invalid",
                "authored handlers failed safety/contract checks: "
                + "; ".join(handler_issues),
            )

        return effective_model, sorted(expected_tools)
    finally:
        world.close()


__all__ = [
    "IMAGE_INSPECTION_FILE",
    "SOURCE_MODEL_FILE",
    "author_container_image_workspace",
    "build_authoring_brief",
    "compute_world_state_digest",
    "effective_source_model_and_schema",
    "prepare_container_image_workspace",
    "primary_key_columns",
    "validate_authored_world_snapshot",
    "validate_inspection_schema",
]
