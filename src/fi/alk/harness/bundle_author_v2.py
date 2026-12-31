"""Deterministic producer for hosted ``EnvironmentBundleV2`` directories.

This module is deliberately a compiler, not a second execution engine.  It converts the
packaging already present in a submitted repository into the process vocabulary consumed by the
Daytona guest, adds the harness-owned world database, adopts frozen scenario artifacts, seals the
result, and runs the guest's exact preflight before publishing it.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import inspect
import json
import logging
import os
import re
import shlex
import shutil
import sqlite3
import stat
from contextlib import closing
import sys
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Iterable, Iterator, Mapping, Sequence
from urllib.parse import urlsplit

import yaml
from packaging.specifiers import InvalidSpecifier, SpecifierSet

from ._toml import tomllib
from .actors import (
    ACTOR_RULES_FILE,
    ACTORS_FILE,
    actors_seed,
    knowledge_roles,
    load_actors,
    write_actor_rules,
)
from .bundle import BUNDLE_SCHEMA_VERSION, CapabilityProtocol
from .call_runner import write_worker_limits
from .callback_http_adapter import (
    HAYHOOKS_API_METHODS,
    HAYHOOKS_CHAT_METHODS,
    HAYHOOKS_RUN_METHODS,
    PROBE_PAYLOAD,
    is_stub_hayhooks_method,
    plan_hayhooks_call,
)
from .catalogue import CATALOGUE
from .scenario_tools import normalize_ip_or_host
from .input_requests import env_read_patterns_for, strip_comments_preserving_lines
from .source_model import LogicalType
from .compose_discovery import (
    COMPOSE_WALK_MAX_DIRS as _JS_MANIFEST_WALK_MAX_DIRS,
    COMPOSE_WALK_SKIP_DIRS as _COMPOSE_WALK_SKIP_DIRS,
    COMPOSE_YAML_MAX_TOTAL_BYTES as _JS_MANIFEST_YAML_MAX_TOTAL_BYTES,
    WalkTruncated,
    ancestor_dirs_within as _ancestor_dirs_within,
    contained_compose_files as _contained_compose_files,
    has_compose_file,
    iter_contained_files as _iter_contained_files,
)
from .source_schema.alembic import AlembicSchemaError, alembic_revision_ddl
from .source_schema.ddl import (
    documented_ddl_statements as _documented_ddl_statements,
    safe_schema_name,
)
from .source_schema.postgres import _logical_scalar
from .agent_postgres_roles import (
    agent_postgres_roles_ddl,
    discover_agent_postgres_roles,
    find_role_definition_sql_files,
    sql_created_roles,
)
from .world_roles import (
    KIT_SWITCHES,
    SPLIT_DATABASE_NAMES,
    SPLIT_DATABASE_SETTINGS,
    WORLD_DATABASE_PARTS,
    database_variable_kept,
)
from .browser_environment import remote_cua_surface
from .bundle_v2 import (
    BUNDLE_V2_MANIFEST,
    BUNDLE_V2_SCHEMA_VERSION,
    REMOTE_CUA_PACKAGING,
    BaselineStrategy,
    BundleFileV2,
    BundleProvenanceV2,
    BundleRuntimeV2,
    CapabilityV2,
    EnvironmentBundleV2,
    EvidenceSeam,
    ManagedEngine,
    ManagedProcess,
    ProcessUser,
    ReadinessProbeV2,
    RuntimeKindV2,
    SecretPurpose,
    Seed,
    Sentinel,
    SCENARIO_INVARIANT_FAILURES,
    SourceProcess,
    StartedCheck,
    StoreBaseline,
    StoreEntry,
    compute_inputs_digest,
    load_bundle_v2,
    readiness_probe_path,
    seal_bundle_v2,
)
from .contract import (
    _CHANNEL_WORKER_ID,
    COMMAND_INPUT_FILE_PLACEHOLDER,
    COMMAND_MESSAGE_PLACEHOLDER,
    EMBEDDED_STORE_MARKERS,
    AgentContract,
    CommandInput,
    CommandInputMode,
    DataStore,
    Runtime,
    RuntimeConfigFile,
    RuntimeToolService,
    ToolEntry,
    configured_variable,
    dependency_needs_connection_seam,
    runtime_public_environment,
)
from .source_tool_evidence import contract_search_bases, module_attribute_writes, python_module_never_binds
from .tool_binding import Binding, tool_bindings
from .framework_servers import (
    NODE_CALLABLE_REFUSAL,
    adk_cli_chat_problem,
    server_app,
    server_command,
    server_interface_rewritten,
    server_runtime,
    server_start_folder,
    server_start_seconds,
    serves_port_option,
)
from .process_runtime import NODE_TOOLCHAIN_PROBE as _NODE_TOOLCHAIN_PROBE
from .process_runtime import HARNESS_PYTHON
from .generated_runtime import (
    GeneratedRuntimeError,
    _NATIVE_PYTHONS,
    _minor_in_specifier,
    _python_install,
    _uv_environment_filter,
    filter_declared_python_extras,
    framework_instrumentation_command,
    is_hosted_sandbox_execution,
    repo_admits_shipped_python,
    uv_run_project,
    _python_language_version,
    select_python_extras,
    python_requirements_root,
    python_workspace_root,
    _pyproject_document,
    _pyproject_is_installable,
    _pyproject_is_poetry_only,
    _pyproject_supports_uv_sync,
    select_python_requirements,
    supplemental_requirements_command,
    validate_local_install_extras,
)
from .input_requests import InputPolicy, active_input_policy, use_input_policy
from .credentials import assess_configuration, discover_credentials
from .secrets import (
    CONTROLLER_CONNECTION_NAMES,
    controller_name_reserved,
    process_secret_environment_names,
)
from .source_discovery import parse_schema_from_entries
from .runtime_selection import (
    COMPOSE_FILE_NAMES,
    COMPOSE_MAX_BYTES,
    ComposeSelection,
    bounded_yaml_load,
    select_runtime,
)
from .agent_type_check import EXIT_REFUSED, is_python_manifest
from .source_folder import (
    SubfolderNotFound,
    agent_folder,
    bind_runtime,
    in_agent_scope,
    recorded_folder,
    recorded_root,
    refuse_unusable_folder,
    saved_runtime,
)
from .job import HarnessJob
from .job import HarnessStage, ProviderExecutionMode, SourceKind
from .process_preflight import preflight_bundle
from .provision import source_fingerprint
from .provider_lifecycle import ProviderRepositoryManifest, load_provider_manifest
from .provider_import import ProviderImportSpec
from .reviewed_build import PIN_FILE, load_review_pin
from .world.tools import _binding
from .world_door import (
    DOOR_CAPABILITIES,
    DOOR_FILE,
    HARNESS_TABLES_DDL,
    HARNESS_TABLES_COMPLETE,
    HARNESS_TABLES_KEY,
    SEED_SENTINEL_QUERY,
    method_action,
    world_action,
)
from .node_workspace_compile import (
    NodeWorkspaceCompileError,
    discover_node_workspace_packages,
    plan_node_package_compile,
    plan_node_workspace_compile,
)
from .diagnostics import DiagnosticLocation, HarnessDiagnostic, RepairOwner
from .failure_reasons import (
    FailureReason,
    ReasonCode,
    find_pyproject_line,
    normalize_unsupported_language,
    portable_candidates,
    refusal_of,
    specifier_admits_minor,
)
from .scenario_source import declared_tool_names, deterministic_names, load_one
from .source_schema import live

if TYPE_CHECKING:
    from .credentials import EnvironmentObligation


class BundleAuthorError(RuntimeError):
    """A source cannot be compiled into an honest hosted process bundle."""

    def __init__(
        self,
        message: str,
        *,
        missing_inputs: Sequence[EnvironmentObligation | str] = (),
        reason_code: str = "",
        reason: FailureReason | None = None,
        diagnostics: Sequence[HarnessDiagnostic] = (),
    ) -> None:
        super().__init__(message)
        self.missing_inputs: tuple[EnvironmentObligation | str, ...] = tuple(
            missing_inputs
        )
        self.reason_code: str = reason_code
        self.reason: FailureReason | None = reason
        self.diagnostics: tuple[HarnessDiagnostic, ...] = tuple(diagnostics)


class SealedScenarioRefused(BundleAuthorError):
    """A scenario's replayed text holds a key or a credential URL, so the suite is not sealed."""


class AlembicSchemaUnsupported(BundleAuthorError):
    """Static Alembic AST translation encountered an unsupported construct."""


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class EnvironmentPlanV2:
    packaging: str
    control_service: str | None
    processes: tuple[ManagedProcess | SourceProcess, ...]
    capabilities: dict[str, CapabilityV2]
    readiness: tuple[ReadinessProbeV2, ...]
    deferred_agent_settings: tuple[str, ...] = ()
    deferred_agent_model: tuple[str, str] | None = None
    target_runtime_unavailable: str = ""
    langgraph_postgres_checkpointer: bool = False
    langgraph_checkpoint_schemas: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        names = [process.name for process in self.processes]
        if len(names) != len(set(names)):
            raise BundleAuthorError("environment_plan_process_names_not_unique")
        if self.control_service is not None and self.control_service not in names:
            raise BundleAuthorError("environment_plan_control_service_missing")
        known = set(names)
        for process in self.processes:
            missing = sorted(set(process.depends_on) - known)
            if missing:
                raise BundleAuthorError(
                    f"environment_plan_dependency_missing: {process.name}: {', '.join(missing)}"
                )
        for slug, capability in self.capabilities.items():
            if capability.service not in known:
                raise BundleAuthorError(
                    f"environment_plan_capability_service_missing: {slug}: {capability.service}"
                )
        missing_probes = sorted(
            {
                probe.capability
                for probe in self.readiness
                if probe.capability not in self.capabilities
            }
        )
        if missing_probes:
            raise BundleAuthorError(
                "environment_plan_readiness_capability_missing: "
                + ", ".join(missing_probes)
            )


_IGNORED_ARTIFACT_PARTS = {".git", ".venv", "__pycache__", "node_modules"}
_CERTIFIED_BUNDLE_DIRECTORY = "certified-bundle"
# The world's action log: every action the door saw, who took it and what came of it.
_TOOL_TRACE_DDL = (
    "CREATE TABLE IF NOT EXISTS public._alk_tool_trace ("
    "id bigserial PRIMARY KEY, name text NOT NULL, arguments jsonb NOT NULL, "
    "result jsonb, ok boolean NOT NULL, error text, at double precision NOT NULL, "
    "action_id text NOT NULL DEFAULT md5(random()::text || clock_timestamp()::text), "
    "actor_id text NOT NULL DEFAULT 'agent', worker_id text, parent_event_id text, "
    # No default: a row that does not say what came of it is read by `logged_outcome`, never assumed committed.
    "outcome text, refusal text, refusal_code text, "
    "on_behalf_of text, idempotency_key text, action text);\n"
    # The columns a prebuilt world's own tool server writes, so one row carries both sets; `action` (the world action in
    # full) for a table made before it was recorded.
    "ALTER TABLE public._alk_tool_trace ADD COLUMN IF NOT EXISTS action text, ADD COLUMN IF NOT EXISTS agent_tool text, "
    "ADD COLUMN IF NOT EXISTS provider_call_id text, ADD COLUMN IF NOT EXISTS tool_call_id text, "
    "ADD COLUMN IF NOT EXISTS status text, ADD COLUMN IF NOT EXISTS effect text, ADD COLUMN IF NOT EXISTS attribution text, "
    # How each call was made and the scenario's fault the door applied on it.
    "ADD COLUMN IF NOT EXISTS method text, ADD COLUMN IF NOT EXISTS fault jsonb, "
    # The HTTP path a call through the tool proxy went to, and the active call execution identifier.
    "ADD COLUMN IF NOT EXISTS endpoint text, ADD COLUMN IF NOT EXISTS call_execution_id text;\n"
    # Each trial's own tables, made here so they are in the sealed template, owned by the harness, and the rights on
    # them are set before any world is cloned; a role that owns no table cannot make one later.
    + "".join(f"{statement};\n" for statement in HARNESS_TABLES_DDL)
)


def _action_log_seed(authoring: Path) -> str:
    """The world's full action log, and who may do what in it, so World changes can be shown on every trial. An older
    bundle keeps the table it was seeded with; the door writes either shape."""
    return _TOOL_TRACE_DDL + actors_seed(load_actors(authoring))


def _catalog_image(image: str) -> tuple[str, str]:
    repository = image.rsplit("/", 1)[-1].split("@", 1)[0]
    name, separator, tag = repository.partition(":")
    return name.lower(), tag if separator else ""


# Every hosted world store starts with these: the readiness sentinel and the action log the
# `tool_trace` evidence seam reads. A release's own tool server (`releases.world_seed_sql`) writes
# the same table, so one row shape carries both.
WORLD_SEED_PREFIX = (
    "CREATE TABLE IF NOT EXISTS public.harness_seed_sentinel (id text PRIMARY KEY);\n"
    "INSERT INTO public.harness_seed_sentinel(id) VALUES ('ready') ON CONFLICT DO NOTHING;\n"
    + _TOOL_TRACE_DDL
)

# Replay-world runtime tables created at seed time so they sit inside `world_state_digest`
# and reset cleanly on template-database restore without lazy DDL.
REPLAY_WORLD_SEED_PREFIX = (
    "CREATE TABLE IF NOT EXISTS public._alk_replay_cursors ("
    "key text PRIMARY KEY, n integer NOT NULL);\n"
    "CREATE TABLE IF NOT EXISTS public._alk_replay_misses ("
    "id bigserial PRIMARY KEY, "
    "at double precision NOT NULL, "
    "method text NOT NULL, "
    "origin text NOT NULL, "
    "path text NOT NULL, "
    "canonical_key text NOT NULL, "
    "tier_reached integer NOT NULL, "
    "kind text NOT NULL);\n"
)


def _compute_authoring_world_digest(authoring_root: Path) -> str:
    """Compute the SHA-256 digest of a site/surface authoring directory.

    Includes ``replay/manifest.json`` (which pins ``index_sha256`` and ``pack_sha256``)
    and ``site_routes.json`` when present so certified-bundle reuse invalidates
    whenever the replay archive or route aliases change.
    """
    world_digest_hash = hashlib.sha256()
    for candidate in (
        authoring_root / "site.json",
        authoring_root / "world.json",
        authoring_root / "contract.json",
        authoring_root / "replay" / "manifest.json",
        authoring_root / "site_routes.json",
    ):
        if candidate.is_file():
            world_digest_hash.update(candidate.read_bytes())
    site_dir_src = authoring_root / "site"
    if site_dir_src.is_dir():
        for asset in sorted(p for p in site_dir_src.rglob("*") if p.is_file()):
            world_digest_hash.update(
                asset.relative_to(authoring_root).as_posix().encode("utf-8")
            )
            world_digest_hash.update(asset.read_bytes())
    return "sha256:" + world_digest_hash.hexdigest()


def _reuse_certified_bundle(
    *, source: Path, job: HarnessJob, authoring: Path, output: Path
) -> EnvironmentBundleV2 | None:
    """Publish the exact generic bundle that passed runtime validation.

    The authoring and execution sandboxes are separate.  Recompiling between them creates a
    time-of-check/time-of-use gap and can produce a different digest even when the submitted
    source fingerprint is unchanged.  A frozen bundle is accepted only when its certificate,
    source, contract, scenarios and canonical world still match the current job inputs.
    """

    artifact_root = authoring / "generic-harness"
    frozen = artifact_root / _CERTIFIED_BUNDLE_DIRECTORY
    certificate_path = authoring / "runtime-validation.json"
    if not frozen.is_dir() or not certificate_path.is_file():
        return None

    from .authoring_runtime_validation import _artifact_digest
    from .compose_integration import enabled as compose_enabled
    from .certification import (
        CheckStatus,
        GenericHarnessArtifactStore,
        verify_runtime_certification,
        requires_chat_ingress,
    )

    manifest = load_bundle_v2(frozen)
    if (
        manifest.provenance.public_material_admissions != job.public_material_admissions
        or manifest.provenance.public_test_fixture_admissions
        != job.public_test_fixture_admissions
    ):
        raise BundleAuthorError("public_material_admission_policy_changed")
    source_digest = source_fingerprint(source)
    # A certificate the gate refuses raises its own CertificationGateError, whose code (certification_mismatch,
    # certification_incomplete, ...) the hosted entrypoint reports as the build's failure code.
    certificate = verify_runtime_certification(
        certificate_path,
        bundle_digest=manifest.digest,
        source_digest=source_digest,
        chat_ingress_required=requires_chat_ingress(job, frozen),
    )
    store = GenericHarnessArtifactStore(artifact_root)
    scenarios = authoring / "scenarios"
    if not scenarios.is_dir():
        scenarios = authoring / "scenario"
    expected = {
        "contract": _artifact_digest(authoring / "contract.json"),
        "scenarios": _artifact_digest(scenarios),
    }
    actual = {
        "contract": certificate.authoring.contract_hash,
        "scenarios": certificate.authoring.scenario_set_hash,
    }
    # Hosted/black-box agents deliberately have no harness-owned source schema or world to
    # compare. Runtime validation records those checks as not applicable and explains why in the
    # certificate. Keep the tamper checks for every artifact that does exist, without comparing
    # model-authored placeholder state to an intentionally synthetic external-state fingerprint.
    if certificate.checks.schema_and_seed is not CheckStatus.NOT_APPLICABLE:
        expected["world"] = store.read_world_ir().fingerprint
        actual["world"] = certificate.authoring.world_ir_hash
        expected["source_schema"] = store.read_source_model().fingerprint
        actual["source_schema"] = certificate.source.schema_hash
    mismatched = sorted(name for name in expected if expected[name] != actual[name])
    world, seed = authoring / "world.sqlite", frozen / "seed"
    if world.is_file() and (
        (seed / "world.sqlite").is_file()
        and (seed / "world.sqlite").read_bytes() != world.read_bytes()
        or (seed / "world-ir.json").is_file()
        and not _imports_to(world, seed / "source-model.json", seed / "world-ir.json")
    ):
        # The frozen bundle must seed the world.sqlite the environment is known by.
        mismatched.append("world.sqlite")
    replay_manifest = authoring / "replay" / "manifest.json"
    frozen_replay_manifest = (
        frozen / "generated" / "tool-server" / "replay" / "manifest.json"
    )
    if replay_manifest.is_file() and (
        not frozen_replay_manifest.is_file()
        or frozen_replay_manifest.read_bytes() != replay_manifest.read_bytes()
    ):
        mismatched.append("replay/manifest.json")
    if mismatched:
        raise BundleAuthorError(
            "certified_bundle_inputs_changed: " + ", ".join(mismatched)
        )
    scenario_total = sum(
        1 for path in (frozen / "scenarios").iterdir() if path.is_dir()
    )
    if scenario_total != job.scenario_count:
        raise BundleAuthorError(
            "certified_bundle_scenario_count_mismatch: "
            f"expected {job.scenario_count}, found {scenario_total}"
        )
    preflight_bundle(
        frozen,
        manifest,
        parallelism=job.runtime.parallelism,
        secret_refs={
            alias: reference.purpose
            for alias, reference in job.agent.secret_refs.items()
        },
        allow_compose=compose_enabled(),
    )

    temporary = Path(tempfile.mkdtemp(prefix=f".{output.name}.", dir=output.parent))
    shutil.rmtree(temporary)
    shutil.copytree(
        frozen, temporary, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo")
    )
    if output.exists():
        backup = output.with_name(output.name + ".previous")
        if backup.exists():
            shutil.rmtree(backup)
        output.rename(backup)
        temporary.rename(output)
        shutil.rmtree(backup)
    else:
        temporary.rename(output)
    shutil.copy2(certificate_path, output.parent / "runtime-validation.json")
    return load_bundle_v2(output)


def _sql_literal(value: Any) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (dict, list)):
        value = json.dumps(value, sort_keys=True)
    return "'" + str(value).replace("'", "''") + "'"


def _identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def _json_type(values: list[Any]) -> str:
    present = [value for value in values if value is not None]
    if present and all(isinstance(value, bool) for value in present):
        return "boolean"
    if present and all(
        isinstance(value, int) and not isinstance(value, bool) for value in present
    ):
        return "bigint"
    if present and all(
        isinstance(value, (int, float)) and not isinstance(value, bool)
        for value in present
    ):
        return "double precision"
    if present and all(isinstance(value, (dict, list)) for value in present):
        return "jsonb"
    return "text"


def _constraint_checked_seed_sql(statements: list[str]) -> str:
    """Load generated rows in dependency order without disabling source constraints.

    Retry only foreign-key failures after other rows have been inserted. Each failed
    insert rolls back in its PL/pgSQL subtransaction. A pass with no progress rejects
    missing references/cycles instead of silently producing an invalid world.
    """
    if not statements:
        return ""
    commands = ",\n".join(_sql_literal(statement) for statement in statements)
    body = (
        "DECLARE\n"
        f" pending text[] := ARRAY[{commands}];\n"
        " remaining text[]; command text; progress boolean; failure_detail text;\n"
        "BEGIN\n"
        " WHILE cardinality(pending) > 0 LOOP\n"
        "  remaining := ARRAY[]::text[]; progress := false;\n"
        "  FOREACH command IN ARRAY pending LOOP\n"
        "   BEGIN\n"
        "    EXECUTE command; progress := true;\n"
        "   EXCEPTION WHEN foreign_key_violation THEN\n"
        "    GET STACKED DIAGNOSTICS failure_detail = MESSAGE_TEXT;\n"
        "    remaining := array_append(remaining, command);\n"
        "   END;\n"
        "  END LOOP;\n"
        "  IF cardinality(remaining) > 0 AND NOT progress THEN\n"
        "   RAISE EXCEPTION 'seed_dependency_unresolved: % statements; %', "
        "cardinality(remaining), failure_detail USING ERRCODE = '23503';\n"
        "  END IF;\n"
        "  pending := remaining;\n"
        " END LOOP;\n"
        "END"
    )
    return "DO " + _sql_literal(body) + ";\n"


def _collections_sql(path: Path, *, include_schema: bool = True) -> str:
    body = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(body, dict):
        raise BundleAuthorError("collections_invalid: expected an object")
    statements: list[str] = []
    for table, raw_rows in body.items():
        rows = raw_rows if isinstance(raw_rows, list) else []
        records = [row for row in rows if isinstance(row, dict)]
        columns = sorted({str(column) for row in records for column in row})
        if not columns:
            columns = ["id"]
        definitions = [
            f"{_identifier(column)} {_json_type([row.get(column) for row in records])}"
            for column in columns
        ]
        if include_schema:
            statements.append(
                f"CREATE TABLE IF NOT EXISTS {_identifier(str(table))} "
                f"({', '.join(definitions)});"
            )
        for row in records:
            values = ", ".join(_sql_literal(row.get(column)) for column in columns)
            names = ", ".join(_identifier(column) for column in columns)
            statements.append(
                f"INSERT INTO {_identifier(str(table))} ({names}) VALUES ({values});"
            )
    if not include_schema:
        return _constraint_checked_seed_sql(statements)
    return "\n".join(statements) + "\n"


def _sqlite_type(declared: str) -> str:
    normalized = declared.upper()
    if "BOOL" in normalized:
        return "boolean"
    if "INT" in normalized:
        return "bigint"
    if any(mark in normalized for mark in ("REAL", "FLOA", "DOUB")):
        return "double precision"
    if any(mark in normalized for mark in ("NUMERIC", "DECIMAL")):
        return "numeric"
    if "BLOB" in normalized:
        return "bytea"
    return "text"


def _sqlite_json_type(values: list[Any], sql_type: str) -> str:
    """Preserve structured SQLite TEXT values when moving a world to Postgres.

    SQLite has no native JSON/array storage class, so generated worlds store lists and
    objects as JSON text.  Treating those columns as Postgres ``text`` changes the tool
    contract (``[]`` becomes the string ``"[]"``).  Only promote a column when every
    non-null value is a JSON object or array; ordinary strings remain text.
    """
    if sql_type != "text":
        return sql_type
    present = [value for value in values if value is not None]
    if not present or not all(isinstance(value, str) for value in present):
        return sql_type
    try:
        decoded = [json.loads(value) for value in present]
    except (TypeError, ValueError, json.JSONDecodeError):
        return sql_type
    return (
        "jsonb"
        if all(isinstance(value, (dict, list)) for value in decoded)
        else sql_type
    )


def _postgres_text_array_literal(value: Any) -> str:
    decoded = json.loads(value) if isinstance(value, str) else value
    if not isinstance(decoded, list) or any(
        isinstance(item, (dict, list)) for item in decoded
    ):
        raise BundleAuthorError("sqlite_text_array_invalid: expected scalar JSON array")
    escaped = [
        '"' + str(item).replace("\\", "\\\\").replace('"', '\\"') + '"'
        for item in decoded
    ]
    return "{" + ",".join(escaped) + "}"


def _sqlite_value(value: Any, sql_type: str, *, column_ref: str = "") -> Any:
    if value is not None and sql_type == "boolean":
        return bool(value)
    if value is not None and sql_type == "jsonb" and isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError as exc:
            location = f" ({column_ref})" if column_ref else ""
            raise BundleAuthorError(
                f"sqlite_json_value_invalid{location}: expected valid JSON"
            ) from exc
    if value is not None and sql_type == "text[]":
        return _postgres_text_array_literal(value)
    return value


_COLUMN_DESCRIPTOR_KEYS = frozenset(
    {
        "type",
        "nullable",
        "default",
        "description",
        "enum",
        "values",
        "required",
        "primary_key",
        "unique",
        "example",
        "examples",
        "format",
        "items",
    }
)


def _contract_column_declarations(
    contract: dict[str, Any],
) -> dict[tuple[str, str], str]:
    """Return authored SQL declarations keyed by table and column.

    SQLite affinity erases semantic types (notably BOOLEAN -> INTEGER and
    TIMESTAMPTZ -> TEXT). The contract is the authoritative schema description,
    so retain its safe type/default hints while still deriving keys and indexes
    from the executable SQLite world. Structured dict/list column schemas
    represent JSON objects/arrays and map to ``jsonb`` rather than being
    stringified and matched against nested field type names; JSON-Schema-style
    descriptors such as ``{"type": "boolean"}`` preserve their declared type.
    """

    schema = contract.get("data_schema")
    if not isinstance(schema, dict):
        return {}
    declarations: dict[tuple[str, str], str] = {}
    for table, raw_columns in schema.items():
        if not isinstance(raw_columns, dict):
            continue
        for column, declaration in raw_columns.items():
            if isinstance(declaration, dict):
                declared_type = declaration.get("type")
                if (
                    isinstance(declared_type, str)
                    and declared_type.strip()
                    and set(declaration) <= _COLUMN_DESCRIPTOR_KEYS
                ):
                    declarations[(str(table), str(column))] = declared_type.strip()
                else:
                    declarations[(str(table), str(column))] = "jsonb"
                continue
            if isinstance(declaration, list):
                declarations[(str(table), str(column))] = json.dumps(declaration)
                continue
            text = str(declaration).strip()
            if text:
                declarations[(str(table), str(column))] = text
    return declarations


def _contract_sql_type(declaration: str) -> str | None:
    normalized = declaration.strip().upper()
    if normalized.startswith(("{", "[")):
        return "jsonb"
    tokens = set(re.findall(r"[A-Z][A-Z0-9_]*", normalized))
    language_type = "|" in normalized or normalized.startswith(
        ("UNION[", "OPTIONAL[", "LIST[", "DICT[", "MAPPING[", "TUPLE[", "SET[")
    )
    if language_type:
        # Preserve the outer value shape before considering words that describe
        # members.  Human-readable contracts commonly say things such as
        # ``list of dicts with qty (int), cost_basis (float)``; classifying that
        # declaration as a number destroys the authored JSON value.
        if tokens & {"DICT", "MAPPING", "OBJECT", "JSON", "ANY"}:
            return "jsonb"
        if tokens & {"LIST", "ARRAY", "TUPLE", "SET"}:
            return "jsonb"
        if tokens & {"FLOAT", "NUMBER", "DECIMAL", "DOUBLE"}:
            return "double precision"
        if tokens & {"INT", "INTEGER"}:
            return "bigint"
        if tokens & {"BOOL", "BOOLEAN"}:
            return "boolean"
        if tokens & {"STR", "STRING"}:
            return "text"
    patterns = (
        (r"^(?:BOOL|BOOLEAN)\b", "boolean"),
        (r"^(?:BIGINT|INTEGER|INT|SMALLINT)\b", "bigint"),
        (r"^(?:DOUBLE PRECISION|REAL|FLOAT)\b", "double precision"),
        (
            r"^(?:NUMERIC|DECIMAL)(?:\s*\(\s*\d+\s*(?:,\s*\d+\s*)?\))?\b",
            "numeric",
        ),
        (r"^TIMESTAMPTZ\b", "timestamptz"),
        (r"^TIMESTAMP\b", "timestamp"),
        (r"^JSONB?\b", "jsonb"),
        (r"^TEXT\s*\[\s*\]", "text[]"),
        (r"^(?:TEXT|VARCHAR|CHAR)\b", "text"),
    )
    for pattern, sql_type in patterns:
        if re.match(pattern, normalized):
            return sql_type

    # Application contracts often use language-level unions instead of SQL
    # declarations. Interpret the whole declaration as a type set, with the wider
    # compatible representation winning independently of token order.
    if re.match(r"^(?:DICT|MAPPING|OBJECT|JSON|ANY)\b", normalized):
        return "jsonb"
    if re.match(r"^(?:LIST|ARRAY|TUPLE|SET)\b", normalized):
        # Without a proven homogeneous leaf type, JSONB preserves the value shape.
        return "jsonb"
    if tokens & {"FLOAT", "NUMBER", "DECIMAL", "DOUBLE"}:
        return "double precision"
    if tokens & {"INT", "INTEGER"}:
        return "bigint"
    if tokens & {"BOOL", "BOOLEAN"}:
        return "boolean"
    if tokens & {"STR", "STRING"}:
        return "text"
    return None


def _safe_sql_default(raw: Any, *, sql_type: str) -> str | None:
    """Translate a small, non-executable default grammar to PostgreSQL."""

    if raw is None:
        return None
    value = str(raw).strip()
    while len(value) >= 2 and value[0] == "(" and value[-1] == ")":
        value = value[1:-1].strip()
    upper = value.upper()
    if sql_type == "text[]" and re.fullmatch(r"'(?:[^']|'')*'", value):
        inner = value[1:-1].replace("''", "'")
        if inner.startswith("["):
            return _sql_literal(_postgres_text_array_literal(inner))
    if sql_type == "boolean" and upper in {"TRUE", "FALSE", "1", "0"}:
        return "TRUE" if upper in {"TRUE", "1"} else "FALSE"
    if upper in {"CURRENT_TIMESTAMP", "NOW()"}:
        return "now()"
    if re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)", value):
        return value
    if re.fullmatch(r"'(?:[^']|'')*'", value):
        return value
    return None


def _contract_default(declaration: str, *, sql_type: str) -> str | None:
    match = re.search(
        r"\bDEFAULT\s+(NOW\(\)|CURRENT_TIMESTAMP|TRUE|FALSE|"
        r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)|'(?:[^']|'')*')",
        declaration,
        flags=re.IGNORECASE,
    )
    return _safe_sql_default(match.group(1), sql_type=sql_type) if match else None


def _sqlite_sql(
    path: Path,
    *,
    contract_declarations: dict[tuple[str, str], str] | None = None,
    include_schema: bool = True,
    include_rows: bool = True,
) -> str:
    statements: list[str] = []
    contract_declarations = contract_declarations or {}
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        tables = [
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        for table in tables:
            info = list(connection.execute(f"PRAGMA table_info({_identifier(table)})"))
            selected = connection.execute(
                f"SELECT * FROM {_identifier(table)}"
            ).fetchall()
            definitions: list[str] = []
            columns: list[str] = []
            column_types: list[str] = []
            primary_key_columns = [
                str(row[1])
                for row in sorted(info, key=lambda item: int(item[5] or 0))
                if int(row[5] or 0)
            ]
            for row in info:
                name = str(row[1])
                declaration = contract_declarations.get((table, name), "")
                sqlite_declared = str(row[2] or "")
                column_values = [record[name] for record in selected]
                inferred_type = _sqlite_json_type(
                    column_values,
                    _sqlite_type(sqlite_declared),
                )
                contract_type = _contract_sql_type(declaration)
                if contract_type == "jsonb":
                    if any(value is not None for value in column_values):
                        if _sqlite_json_type(column_values, "text") != "jsonb":
                            contract_type = None
                    elif (
                        declaration.strip().startswith("[")
                        and "JSON" not in sqlite_declared.upper()
                    ):
                        contract_type = None
                sql_type = contract_type or inferred_type
                # SQLite reports the ordinal of every column in a composite key.  Marking each
                # such column as an inline PostgreSQL primary key creates multiple conflicting
                # constraints.  Only a single-column key is emitted inline; composite keys are
                # emitted once as a table constraint below.
                suffix = (
                    " PRIMARY KEY"
                    if int(row[5] or 0) and len(primary_key_columns) == 1
                    else ""
                )
                if int(row[3] or 0) and not int(row[5] or 0):
                    suffix += " NOT NULL"
                default = _safe_sql_default(row[4], sql_type=sql_type)
                if default is None and declaration:
                    default = _contract_default(declaration, sql_type=sql_type)
                if default is not None:
                    suffix += f" DEFAULT {default}"
                definitions.append(f"{_identifier(name)} {sql_type}{suffix}")
                columns.append(name)
                column_types.append(sql_type)
            if len(primary_key_columns) > 1:
                definitions.append(
                    "PRIMARY KEY ("
                    + ", ".join(_identifier(column) for column in primary_key_columns)
                    + ")"
                )
            # ``PRAGMA table_info`` exposes primary keys but not UNIQUE constraints.  Dropping
            # those constraints during the SQLite -> Postgres compilation changes executable
            # tool semantics: a source statement such as ``ON CONFLICT (phone)`` becomes invalid
            # even though it worked against the authored world.  Preserve every concrete,
            # non-partial unique index except the primary-key index already represented above.
            for index in connection.execute(f"PRAGMA index_list({_identifier(table)})"):
                unique = bool(index[2])
                origin = str(index[3] or "")
                partial = bool(index[4])
                if not unique or origin == "pk" or partial:
                    continue
                index_name = str(index[1])
                index_columns = [
                    str(column[2])
                    for column in connection.execute(
                        f"PRAGMA index_info({_identifier(index_name)})"
                    )
                    if column[2] is not None
                ]
                if index_columns:
                    definitions.append(
                        "UNIQUE ("
                        + ", ".join(_identifier(column) for column in index_columns)
                        + ")"
                    )
            if include_schema:
                statements.append(
                    f"CREATE TABLE IF NOT EXISTS {_identifier(table)} "
                    f"({', '.join(definitions)});"
                )
            for record in selected if include_rows else ():
                # An authored SQLite world cannot retain the distinction between an
                # omitted source column and an explicitly stored NULL: every row is
                # read back with every column present.  When the real source schema is
                # adopted below, sending those NULLs explicitly suppresses PostgreSQL
                # defaults and can violate source NOT NULL constraints.  Treat NULL in
                # the generated world as "unspecified" and omit it from this row.  On
                # PostgreSQL that produces exactly the source-schema behaviour: its
                # default is applied when one exists, otherwise the value remains NULL.
                populated = [
                    (column, sql_type)
                    for column, sql_type in zip(columns, column_types, strict=True)
                    if record[column] is not None
                ]
                if not populated:
                    statements.append(
                        f"INSERT INTO {_identifier(table)} DEFAULT VALUES;"
                    )
                    continue
                names = ", ".join(
                    _identifier(column) for column, _sql_type in populated
                )
                values = ", ".join(
                    _sql_literal(
                        _sqlite_value(
                            record[column],
                            sql_type,
                            column_ref=f"{table}.{column}",
                        )
                    )
                    for column, sql_type in populated
                )
                statements.append(
                    f"INSERT INTO {_identifier(table)} ({names}) VALUES ({values});"
                )
    finally:
        connection.close()
    if not include_schema:
        return _constraint_checked_seed_sql(statements)
    return "\n".join(statements) + "\n"


def _store_json_seed_sql(path: Path) -> str:
    """Restore rows exported by the existing ALK world store into adopted PostgreSQL tables.

    ``schema.sql`` is deliberately schema-only in several established authoring outputs.  The
    matching ``store.json`` carries the frozen rows under ``rows``.  PostgreSQL's
    ``jsonb_populate_recordset`` performs the type-aware conversion (including arrays, numerics,
    timestamps and JSON) against the adopted table definition instead of guessing SQL types.
    """
    body = json.loads(path.read_text(encoding="utf-8"))
    rows = body.get("rows") if isinstance(body, dict) else None
    if not isinstance(rows, dict):
        raise BundleAuthorError("store_invalid: expected an object with a rows object")
    statements: list[str] = []
    for table in sorted(rows):
        raw_rows = rows[table]
        if not isinstance(raw_rows, list):
            raise BundleAuthorError(f"store_invalid: rows.{table} must be an array")
        records = [row for row in raw_rows if isinstance(row, dict)]
        if len(records) != len(raw_rows):
            raise BundleAuthorError(
                f"store_invalid: rows.{table} contains a non-object row"
            )
        if not records:
            continue
        payload = json.dumps(records, sort_keys=True, separators=(",", ":"))
        statements.append(
            f"INSERT INTO public.{_identifier(str(table))} "
            f"SELECT * FROM jsonb_populate_recordset(NULL::public.{_identifier(str(table))}, "
            f"{_sql_literal(payload)}::jsonb);"
        )
    if not statements:
        return ""
    return _constraint_checked_seed_sql(statements)


def _contained_source_path(source: Path, raw_path: str) -> Path | None:
    """Resolve a submitted path without ever following it outside the checkout."""

    try:
        candidate = (source / raw_path).resolve()
        root = source.resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    if not candidate.is_relative_to(root) or not candidate.exists():
        return None
    return candidate


def _schema_like(path: Path) -> bool:
    name = path.name.lower()
    return path.suffix.lower() == ".sql" and any(
        marker in name for marker in ("schema", "migration", "migrate", "ddl")
    )


@dataclass(frozen=True)
class _SourceSchemaArtifact:
    """Executable DDL plus its immutable repository evidence location."""

    relative_path: str
    sql: str
    is_postgres_ddl: bool = (
        False  # already PostgreSQL DDL; never re-read through SQLite
    )


_CREATED_TABLE = re.compile(
    r"^CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?"
    r"(?:(?:\"?[A-Za-z_]\w*\"?)\.)?(\"?[A-Za-z_]\w*\"?)\b",
    re.IGNORECASE,
)


def _documented_source_schemas(
    source: Path, folder: str = ""
) -> list[_SourceSchemaArtifact]:
    """Use the first README's SQL fences without adopting duplicate alternatives.

    This is source-owned executable evidence, not model-authored schema. The first declaration
    of each table wins. This supports one fence per table without combining
    alternative local and cloud recipes that redeclare the same table.
    """

    for readme in sorted((source / folder if folder else source).glob("README*.md")):
        text = readme.read_text(encoding="utf-8", errors="replace")
        artifacts: list[_SourceSchemaArtifact] = []
        declared_tables: set[str] = set()
        for number, match in enumerate(
            re.finditer(r"```(?:sql|postgres(?:ql)?)\s*\n(.*?)```", text, re.I | re.S),
            start=1,
        ):
            statements = _documented_ddl_statements(match.group(1))
            tables = {
                table_match.group(1).strip('"').lower()
                for statement in statements
                if (table_match := _CREATED_TABLE.match(statement))
            }
            if tables and tables <= declared_tables:
                continue
            accepted: list[str] = []
            for statement in statements:
                table_match = _CREATED_TABLE.match(statement)
                if table_match:
                    table = table_match.group(1).strip('"').lower()
                    if table in declared_tables:
                        continue
                    declared_tables.add(table)
                accepted.append(statement)
            if accepted:
                artifacts.append(
                    _SourceSchemaArtifact(
                        relative_path=f"{readme.relative_to(source).as_posix()}#sql-{number}",
                        sql="\n".join(accepted),
                    )
                )
        if artifacts:
            return artifacts
    return []


def _compose_source_schema_paths(
    source: Path, runtime: dict[str, Any] | None = None
) -> list[Path]:
    """Discover repository-owned DDL mounted into a database init directory.

    Compose is only evidence here; it is never executed by the hosted guest. Restricting this
    to schema/migration-named SQL files avoids adopting fixture/seed data, which must come from
    the freshly authored scenario world instead.
    """

    try:
        selected = select_runtime(
            source,
            runtime or {},
            public_environment=_declared_runtime_environment(
                recorded_root(source, runtime)
            ),
        )
    except ValueError as exc:
        raise BundleAuthorError(str(exc)) from exc
    if not isinstance(selected, ComposeSelection):
        return []
    compose_path = selected.compose_file
    discovered: list[Path] = []
    for service in selected.services.values():
        if not isinstance(service, dict):
            continue
        for volume in service.get("volumes") or []:
            raw_source = ""
            target = ""
            if isinstance(volume, str):
                pieces = volume.split(":")
                if len(pieces) >= 2:
                    raw_source, target = pieces[0], pieces[1]
            elif isinstance(volume, dict):
                raw_source = str(volume.get("source") or "")
                target = str(volume.get("target") or "")
            if "docker-entrypoint-initdb.d" not in target or not raw_source:
                continue
            path = _contained_source_path(
                source, str((compose_path.parent / raw_source).resolve())
            )
            if path is None:
                continue
            if path.is_file() and _schema_like(path):
                discovered.append(path)
            elif path.is_dir():
                discovered.extend(
                    candidate
                    for candidate in sorted(path.rglob("*.sql"))
                    if candidate.is_file() and _schema_like(candidate)
                )
    return discovered


def _unselected_compose_schema_paths(
    source: Path, contract: dict[str, Any]
) -> list[Path]:
    """The schema a Compose file of the source mounts, for a contract whose own runtime mounts none."""
    folder = recorded_folder(contract.get("runtime"))
    for name in _contained_compose_files(source):
        if folder and not in_agent_scope(PurePosixPath(name), PurePosixPath(folder)):
            continue
        try:
            paths = _compose_source_schema_paths(
                source, {"compose_file": name, "source_subfolder": folder}
            )
        except BundleAuthorError:
            continue
        if paths:
            return paths
    return []


def _source_schema_required(
    detail: str, *, source: Path, authoring: Path, contract: dict[str, Any]
) -> BundleAuthorError:
    """The missing-schema refusal, marked repairable when selecting Compose would supply a schema.

    A contract that never declared the store behind ``world.sqlite`` is left unmarked: declaring
    the store comes first.
    """
    message = f"generic_pipeline_source_schema_required: {detail}"
    undeclared_store = (
        contract.get("data_store") is None and (authoring / "world.sqlite").is_file()
    )
    paths = (
        [] if undeclared_store else _unselected_compose_schema_paths(source, contract)
    )
    if not paths:
        return BundleAuthorError(message)
    root = source.resolve()
    mounted = ", ".join(path.relative_to(root).as_posix() for path in paths)
    return BundleAuthorError(
        message,
        diagnostics=(
            HarnessDiagnostic.create(
                stage=HarnessStage.BUILDING_ENVIRONMENT,
                component="runtime_validation",
                code="generated_runtime_plan_invalid",
                message=(
                    f"{message}; the selected runtime leaves out the Compose database that "
                    f"mounts {mounted}"
                ),
            ),
        ),
    )


def _source_schema_paths(
    source: Path, *, contract: dict[str, Any] | None = None
) -> list[Path]:
    """Return deterministic source-owned schema artifacts in precedence order.

    Executable repository evidence is authoritative. The generated contract may point at that
    evidence, but it cannot replace or truncate it. This is intentionally independent of model
    output so two fresh authoring runs compile the same source schema.
    """

    candidates = _compose_source_schema_paths(source, (contract or {}).get("runtime"))
    folder = recorded_folder((contract or {}).get("runtime"))
    for conventional in ("db/schema.sql", "schema.sql"):
        path = _contained_source_path(
            source, f"{folder}/{conventional}" if folder else conventional
        )
        if path is not None and path.is_file():
            candidates.append(path)

    store = (contract or {}).get("data_store")
    raw_declared = store.get("schema_from") if isinstance(store, dict) else ""
    try:
        declared_entries = parse_schema_from_entries(raw_declared)
    except ValueError as exc:
        if isinstance(raw_declared, str) and candidates:
            declared_entries = [raw_declared.strip()] if raw_declared.strip() else []
        else:
            raise BundleAuthorError(str(exc)) from exc
    declared_paths: list[Path] = []
    for declared in declared_entries:
        path = _contained_source_path(source, declared)
        if path is not None:
            if path.is_file() and path.suffix.lower() == ".sql":
                declared_paths.append(path)
            elif path.is_dir():
                declared_paths.extend(
                    candidate
                    for candidate in sorted(path.rglob("*.sql"))
                    if candidate.is_file() and _schema_like(candidate)
                )
        elif declared.lower().endswith((".sql", ".py")) and not candidates:
            raise BundleAuthorError(f"source_schema_missing: {declared}")

    candidate_map: dict[str, Path] = {}
    for path in candidates:
        relative = path.relative_to(source.resolve()).as_posix()
        candidate_map.setdefault(relative, path)
    is_ordered_multi = isinstance(raw_declared, (list, tuple)) or (
        isinstance(raw_declared, str) and "\n" in raw_declared.strip()
    )
    if is_ordered_multi:
        declared_map: dict[str, Path] = {}
        for path in declared_paths:
            relative = path.relative_to(source.resolve()).as_posix()
            declared_map.setdefault(relative, path)
        ordered = [
            candidate_map[key]
            for key in sorted(candidate_map)
            if key not in declared_map
        ]
        ordered.extend(declared_map.values())
    else:
        for path in declared_paths:
            relative = path.relative_to(source.resolve()).as_posix()
            candidate_map.setdefault(relative, path)
        ordered = [candidate_map[key] for key in sorted(candidate_map)]

    if not _store_is_sqlite_only(_store_kind(contract)):
        scan_root = (_contained_source_path(source, folder) if folder else None) or source
        discovery = discover_agent_postgres_roles(scan_root)
        if discovery.roles:
            created: set[str] = set()
            for existing in ordered:
                try:
                    created.update(
                        sql_created_roles(existing.read_text(encoding="utf-8", errors="replace"))
                    )
                except OSError:
                    continue
            missing = [role for role in discovery.roles if role not in created]
            if missing:
                role_files = find_role_definition_sql_files(
                    scan_root, missing, already_included=ordered
                )
                if role_files:
                    resolved_root = source.resolve()
                    merged: dict[str, Path] = {}
                    for path in (*ordered, *role_files):
                        rel = path.resolve().relative_to(resolved_root).as_posix()
                        merged.setdefault(rel, path)
                    ordered = [merged[key] for key in sorted(merged)]
    return ordered


_ALEMBIC_VERSION_DIRS = ("alembic/versions", "migrations/versions")


def _alembic_versions_candidates(
    source: Path, contract: dict[str, Any] | None = None
) -> list[Path]:
    candidates: list[Path] = []
    store = (contract or {}).get("data_store")
    raw_declared = store.get("schema_from") if isinstance(store, dict) else ""
    try:
        declared_entries = parse_schema_from_entries(raw_declared)
    except ValueError as exc:
        if isinstance(raw_declared, str):
            declared_entries = [raw_declared.strip()] if raw_declared.strip() else []
        else:
            raise BundleAuthorError(str(exc)) from exc
    for declared in declared_entries:
        path = _contained_source_path(source, declared)
        if path is not None:
            if path.is_file() and path.suffix.lower() == ".py":
                nested = path.parent / "versions"
                if nested.is_dir() and not nested.is_symlink():
                    candidates.append(nested)
                candidates.append(path.parent)
            elif path.is_dir():
                nested = path / "versions"
                if nested.is_dir() and not nested.is_symlink():
                    candidates.append(nested)
                candidates.append(path)
    folder = recorded_folder((contract or {}).get("runtime"))
    for conventional in _ALEMBIC_VERSION_DIRS:
        rel = f"{folder}/{conventional}" if folder else conventional
        path = _contained_source_path(source, rel)
        if path is not None and path.is_dir():
            candidates.append(path)
    unique: list[Path] = []
    seen: set[Path] = set()
    for candidate in candidates:
        resolved = candidate.resolve()
        if resolved not in seen:
            seen.add(resolved)
            unique.append(candidate)
    return unique


_POSTGRES_STORE_MARKERS = (
    "postgres",
    "psycopg",
    "asyncpg",
    "pgsql",
    "postgis",
    "pgvector",
)


def _store_kind(contract: dict[str, Any] | None) -> str:
    store = (contract or {}).get("data_store")
    return str(store.get("kind") or "") if isinstance(store, dict) else ""


def _store_is_sqlite_only(kind: str) -> bool:
    """Return True when the store kind mentions SQLite without mentioning PostgreSQL."""
    lower = kind.lower()
    if "sqlite" not in lower:
        return False
    if any(marker in lower for marker in _POSTGRES_STORE_MARKERS):
        return False
    return re.search(r"\bpg\b", lower) is None


def _alembic_source_schemas(
    source: Path, contract: dict[str, Any] | None = None
) -> list[_SourceSchemaArtifact]:
    sqlite_only = _store_is_sqlite_only(_store_kind(contract))
    first_error: AlembicSchemaError | None = None
    for versions in _alembic_versions_candidates(source, contract):
        try:
            translated = alembic_revision_ddl(versions, root=source)
        except AlembicSchemaError as exc:
            first_error = first_error or exc
            continue
        if translated:
            if sqlite_only and any(item.has_unguarded_raw_sql for item in translated):
                # Pure-SQLite migrations with unguarded verbatim SQL (op.execute,
                # server_default text/func, or check constraints) may contain SQLite-only
                # syntax such as AUTOINCREMENT or datetime(); fall back to README /
                # world.sqlite instead of forwarding unvalidated SQLite SQL to PostgreSQL.
                return []
            return [
                _SourceSchemaArtifact(
                    relative_path=item.relative_path,
                    sql=item.sql,
                    is_postgres_ddl=True,
                )
                for item in translated
            ]
    if first_error is not None:
        if sqlite_only:
            return []
        raise AlembicSchemaUnsupported(
            f"source_schema_alembic_unsupported: {first_error}"
        ) from first_error
    return []


def _source_schema_artifacts(
    source: Path, *, contract: dict[str, Any] | None = None
) -> list[_SourceSchemaArtifact]:
    paths = _source_schema_paths(source, contract=contract)
    if paths:
        resolved_source = source.resolve()
        artifacts: list[_SourceSchemaArtifact] = []
        for path in paths:
            relative = path.relative_to(resolved_source).as_posix()
            try:
                sql_text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise BundleAuthorError(
                    f"source_schema_unreadable: {relative}: {exc}"
                ) from exc
            artifacts.append(
                _SourceSchemaArtifact(relative_path=relative, sql=sql_text)
            )
        return artifacts
    alembic_schemas = _alembic_source_schemas(source, contract=contract)
    if alembic_schemas:
        return alembic_schemas
    return _documented_source_schemas(
        source, recorded_folder((contract or {}).get("runtime"))
    )


def _only_this_database(action: int, *_args: object) -> int:
    """SQLite authorizer for repository SQL: it may not open another database file, so
    ``ATTACH`` and ``VACUUM INTO`` cannot create or write files outside the scratch one."""
    if action in (sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH):
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def _postgres_schema_sql(
    source_schemas: list[_SourceSchemaArtifact], *, contract: dict[str, Any] | None
) -> str:
    """The source schema as DDL the PostgreSQL world can run.

    A SQLite store's raw SQL schema is in SQLite's dialect (``AUTOINCREMENT``, for example),
    which PostgreSQL rejects. Load it into SQLite and emit PostgreSQL DDL the same way an
    authored ``world.sqlite`` is compiled. Artifacts already translated to PostgreSQL DDL
    (such as Alembic revisions) and every non-SQLite store's schema are adopted as written.
    """
    schema_sql = "\n".join(artifact.sql for artifact in source_schemas)
    kind = _store_kind(contract)
    if (
        source_schemas and all(artifact.is_postgres_ddl for artifact in source_schemas)
    ) or ("sqlite" not in kind.lower()):
        return schema_sql
    with tempfile.TemporaryDirectory() as scratch:
        database = Path(scratch) / "source-schema.sqlite"
        with closing(sqlite3.connect(database)) as connection:
            connection.set_authorizer(_only_this_database)
            try:
                connection.executescript(schema_sql)
            except sqlite3.Error as exc:
                raise BundleAuthorError(
                    f"source_schema_not_sqlite: the SQLite store's schema did not load: {exc}"
                ) from exc
        return _sqlite_sql(
            database,
            contract_declarations=_contract_column_declarations(contract or {}),
            include_rows=False,
        )


def _adopted_seed_sql(
    authoring: Path,
    *,
    source: Path | None = None,
    contract: dict[str, Any] | None = None,
    job: HarnessJob | None = None,
) -> tuple[str, list[str]]:
    if source is not None:
        try:
            source_schemas = _source_schema_artifacts(source, contract=contract)
        except AlembicSchemaUnsupported:
            source_schemas = live.captured(authoring, source, job=job)
            if not source_schemas:
                raise
    else:
        source_schemas = []
    if source_schemas:
        schema_sql = _postgres_schema_sql(source_schemas, contract=contract)
        adopted = [f"source/{artifact.relative_path}" for artifact in source_schemas]
        store = authoring / "store.json"
        if store.is_file():
            return (
                schema_sql + "\n" + _store_json_seed_sql(store),
                adopted + ["store.json"],
            )
        sqlite = authoring / "world.sqlite"
        if sqlite.is_file():
            rows = _sqlite_sql(
                sqlite,
                contract_declarations=_contract_column_declarations(contract or {}),
                include_schema=False,
            )
            return schema_sql + "\n" + rows, adopted + ["world.sqlite"]
        collections = authoring / "collections.json"
        if collections.is_file():
            rows = _collections_sql(collections, include_schema=False)
            return schema_sql + "\n" + rows, adopted + ["collections.json"]
        return schema_sql, adopted

    schema = authoring / "schema.sql"
    if schema.is_file():
        sql = schema.read_text(encoding="utf-8")
        adopted = ["schema.sql"]
        store = authoring / "store.json"
        if store.is_file():
            sql += "\n" + _store_json_seed_sql(store)
            adopted.append("store.json")
        return sql, adopted
    sqlite = authoring / "world.sqlite"
    if sqlite.is_file():
        return _sqlite_sql(
            sqlite,
            contract_declarations=_contract_column_declarations(contract or {}),
        ), ["world.sqlite"]
    collections = authoring / "collections.json"
    if collections.is_file():
        return _collections_sql(collections), ["collections.json"]
    return "", []


def _source_provenance(job: HarnessJob) -> dict[str, Any]:
    """Where the source came from; a re-certified upload keeps what its bundle sealed."""
    sealed = job.metadata.get("sealed_provenance")
    if job.metadata.get("provided_bundle") is True and isinstance(sealed, dict):
        return {key: sealed.get(key) for key in ("source_kind", "repository", "commit")}
    return {
        "source_kind": job.source.kind.value,
        "repository": job.source.repository,
        "commit": job.source.commit_sha,
    }


# Written only when certify-only re-certifies an uploaded bundle (authoring_entrypoint).
PROVIDED_SOURCE_SCHEMA = "generic-harness/provided-source-schema.sql"


def _generic_postgres_seed_artifacts(
    authoring: Path,
    staging: Path,
    *,
    source: Path,
    contract: dict[str, Any],
    prefix: str,
    suffix: str = "",
    allow_harness_owned_schema: bool = False,
    job: HarnessJob | None = None,
    required_roles: Sequence[str] = (),
) -> tuple[list[str], list[str], list[str]]:
    """Package source schema and semantic rows separately for runtime catalogue inspection."""

    try:
        source_schemas = _source_schema_artifacts(source, contract=contract)
    except AlembicSchemaUnsupported:
        source_schemas = live.captured(authoring, source, job=job)
        if not source_schemas:
            raise
    canonical_world = authoring / "generic-harness" / "world-ir.json"
    legacy_world = authoring / "world.sqlite"
    store_kind = _store_kind(contract).strip().lower()
    normalized_store_kind = store_kind.replace("-", "_").replace(" ", "_")
    embedded_store = any(
        marker in normalized_store_kind for marker in EMBEDDED_STORE_MARKERS
    )
    declared_tools = contract.get("tools")
    explicitly_tool_free = isinstance(declared_tools, list) and not declared_tools
    if (
        not source_schemas
        and not embedded_store
        and not explicitly_tool_free
        and not allow_harness_owned_schema
    ):
        source_schemas = live.captured(authoring, source, job=job)
        if not source_schemas:
            raise _source_schema_required(
                "no source-owned PostgreSQL schema found",
                source=source,
                authoring=authoring,
                contract=contract,
            )
    if not canonical_world.is_file() and not legacy_world.is_file():
        raise BundleAuthorError(
            "generic_pipeline_world_ir_required: expected generic-harness/world-ir.json "
            "or compatibility world.sqlite"
        )
    seed = staging / "seed"
    schema_path = seed / "source-schema.sql"
    provided_schema = authoring / PROVIDED_SOURCE_SCHEMA
    if source_schemas:
        schema_sql = _postgres_schema_sql(source_schemas, contract=contract)
    elif not legacy_world.is_file() and provided_schema.is_file():
        # Re-certifying an uploaded bundle: its sealed table definitions, already prefixed.
        schema_sql = None
    else:
        # A data-free/in-process source has no repository-owned database schema to adopt.
        # During the compatibility window SQLite may carry that harness-owned schema. Canonical
        # World IR deliberately contains logical values only and cannot invent native DDL.
        if not legacy_world.is_file():
            if rows := live.captured(authoring, source, job=job):
                source_schemas = rows
                schema_sql = _postgres_schema_sql(rows, contract=contract)
            else:
                raise _source_schema_required(
                    "canonical World IR requires source-owned schema metadata",
                    source=source,
                    authoring=authoring,
                    contract=contract,
                )
        else:
            schema_sql = _sqlite_sql(
                legacy_world,
                contract_declarations=_contract_column_declarations(contract),
                include_rows=False,
            )
    effective_schema_sql = (
        provided_schema.read_text(encoding="utf-8")
        if schema_sql is None
        else schema_sql
    )
    role_ddl = ""
    if required_roles:
        created_in_schema = sql_created_roles(effective_schema_sql)
        missing_roles = tuple(
            role for role in required_roles if role not in created_in_schema
        )
        if missing_roles:
            if not effective_schema_sql.strip():
                raise BundleAuthorError(
                    "agent_postgres_role_unseedable: agent switches to PostgreSQL role(s) "
                    + ", ".join(missing_roles)
                    + " with SET ROLE, but no schema DDL was found to seed grants against"
                )
            role_ddl = agent_postgres_roles_ddl(missing_roles)
    schema_path.write_text(
        # An uploaded bundle's sealed schema already carries its prefix and suffix.
        (effective_schema_sql + role_ddl)
        if schema_sql is None
        else prefix + schema_sql + suffix + role_ddl,
        encoding="utf-8",
    )
    if canonical_world.is_file() and (
        not legacy_world.is_file() or world_ir_is_imported(authoring)
    ):
        world_path = seed / "world-ir.json"
        shutil.copy2(canonical_world, world_path)
        adopted_world = "generic-harness/world-ir.json"
    else:
        world_path = seed / "world.sqlite"
        shutil.copy2(legacy_world, world_path)
        adopted_world = "world.sqlite"
    adopted_contracts: list[str] = []
    # Runtime seed compilation must see the same code/action facts as validation.
    # Keep them inside the hashed bundle: the execution sandbox has no authoring
    # artifact-store dependency and PostgreSQL inspection only recovers state facts.
    source_model = authoring / "generic-harness" / "source-model.json"
    if source_model.is_file():
        shutil.copy2(source_model, seed / "source-model.json")
        adopted_contracts.append("generic-harness/source-model.json")
    contracts = staging / "contracts"
    for name in ("source-model.schema.json", "world-ir.schema.json"):
        schema = authoring / "generic-harness" / name
        if schema.is_file():
            contracts.mkdir(exist_ok=True)
            shutil.copy2(schema, contracts / name)
            adopted_contracts.append(f"generic-harness/{name}")
    adopted = [f"source/{artifact.relative_path}" for artifact in source_schemas] + [
        adopted_world,
        *adopted_contracts,
    ]
    return ["seed/source-schema.sql"], [f"seed/{world_path.name}"], adopted


_RUNTIME_ENVIRONMENT_NAME = re.compile(r"[A-Z_][A-Z0-9_]*")
_SECRET_ENVIRONMENT_NAME = re.compile(
    r"(?:API_?KEY|SECRET|TOKEN|PASSWORD|CREDENTIAL|PRIVATE_?KEY)", re.IGNORECASE
)


_LARGEST_RUNTIME_MANIFEST = 1024 * 1024


SURFACE_RUNTIME_ENV_PLACEHOLDERS: frozenset[str] = frozenset(
    {
        "ALK_BROWSER_CDP_URL",
        "BROWSER_USE_CDP_URL",
        "CDP_URL",
        "BROWSER_FIRST_PAGE",
        "DISPLAY",
        "ALK_DESKTOP_URL",
        "ALK_DESKTOP_TOKEN",
        "ALK_DESKTOP_DISPLAY",
        "WIDTH",
        "HEIGHT",
        "DISPLAY_NUM",
    }
)
_SURFACE_ENV_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?:(:?[-?])([^}]*))?\}")
_SELF_REFERENTIAL_RUNTIME_PATH_VARS: frozenset[str] = frozenset({"PATH", "PYTHONPATH"})


def _only_surface_env_placeholders(value: str) -> bool:
    """Whether every ``${...}`` interpolation in ``value`` references a runtime surface env var."""
    if "${" not in value or "{{" in value:
        return False
    matches = list(_SURFACE_ENV_REF.finditer(value))
    if not matches:
        return False
    if any(match.group(1) not in SURFACE_RUNTIME_ENV_PLACEHOLDERS for match in matches):
        return False
    remainder = _SURFACE_ENV_REF.sub("", value)
    return "${" not in remainder


def _is_self_referential_runtime_path(name: str, value: str) -> bool:
    """Whether ``value`` only interpolates ``name`` itself for ``PATH``/``PYTHONPATH``."""
    if (
        name not in _SELF_REFERENTIAL_RUNTIME_PATH_VARS
        or "${" not in value
        or "{{" in value
    ):
        return False
    matches = list(_SURFACE_ENV_REF.finditer(value))
    if not matches:
        return False
    if any(match.group(1) != name for match in matches):
        return False
    return "${" not in _SURFACE_ENV_REF.sub("", value)


def _declared_runtime_environment(source: Path) -> dict[str, str]:
    """Load public, non-secret process defaults declared by the repository.

    Bundle V2 processes do not execute a Docker image and therefore cannot inherit image-level
    ``ENV`` values. Repositories that need deterministic runtime knobs can declare them in
    ``alk.yaml`` under ``runtime.environment``. Values are sealed into the bundle manifest, so
    credential-shaped names and shell-style interpolation are rejected; secrets must continue
    to travel through purpose-scoped refs.
    """
    path = source / "alk.yaml"
    if not path.is_file():
        return {}
    try:
        # Read, not stat: a link to a file such as /proc/self/pagemap has size 0 and no end.
        with path.open("rb") as manifest:
            raw = manifest.read(_LARGEST_RUNTIME_MANIFEST + 1)
        if len(raw) > _LARGEST_RUNTIME_MANIFEST:
            raise BundleAuthorError(
                "runtime_manifest_invalid: alk.yaml is larger than 1 MiB"
            )
        body = bounded_yaml_load(raw.decode("utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise BundleAuthorError(f"runtime_manifest_invalid: {exc}") from exc
    if not isinstance(body, dict):
        raise BundleAuthorError("runtime_manifest_invalid: root must be an object")
    runtime = body.get("runtime") or {}
    if not isinstance(runtime, dict):
        raise BundleAuthorError("runtime_manifest_invalid: runtime must be an object")
    raw_environment = runtime.get("environment") or {}
    if not isinstance(raw_environment, dict):
        raise BundleAuthorError(
            "runtime_manifest_invalid: runtime.environment must be an object"
        )
    environment: dict[str, str] = {}
    for raw_name, raw_value in raw_environment.items():
        name = str(raw_name)
        if not _RUNTIME_ENVIRONMENT_NAME.fullmatch(name):
            raise BundleAuthorError(f"runtime_environment_name_invalid: {name}")
        if _SECRET_ENVIRONMENT_NAME.search(name):
            raise BundleAuthorError(f"runtime_environment_secret_forbidden: {name}")
        if not isinstance(raw_value, (str, int, float, bool)):
            raise BundleAuthorError(f"runtime_environment_value_invalid: {name}")
        value = str(raw_value)
        if "{{" in value or (
            "${" in value and not _only_surface_env_placeholders(value)
        ):
            raise BundleAuthorError(
                f"runtime_environment_interpolation_forbidden: {name}"
            )
        environment[name] = value
    return environment


def _python_process(
    *,
    name: str,
    working_directory: str,
    entry: str | None,
    control: bool,
    needs_secrets: bool,
    port: int | None = None,
    environment: dict[str, str] | None = None,
    depends_on: list[str] | None = None,
) -> SourceProcess:
    # The build tree is writable; the submitted source remains read-only.  ``uv sync`` creates a
    # project-local venv for pyproject repositories, while requirements/stdlib sources get the
    # same explicit venv boundary.  No dependency is installed into the immutable snapshot.
    build: list[list[str]]
    run: list[str]
    relative_root = Path(working_directory)
    # Discovery happens at the caller's source root; these placeholders are resolved below by
    # `_plan_python`, which replaces this conservative default where necessary.
    build = [["python3.12", "-m", "venv", ".venv"]]
    run = [".venv/bin/python", *([entry] if entry is not None else [])]
    del relative_root
    return SourceProcess(
        name=name,
        working_directory=working_directory,
        build_commands=build,
        run_command=run,
        # Match the established Compose harness lane: submitted processes may adapt
        # deterministic test-only provider seams without receiving an extra credential or
        # control-plane capability.
        environment={"HARNESS_MODE": "1", **(environment or {})},
        fixed_port=port,
        started_check=StartedCheck(port=True, timeout_seconds=180) if port else None,
        secret_purposes=[SecretPurpose.TARGET_PROVIDER] if needs_secrets else [],
        user=ProcessUser.SVC_AGENT if control else ProcessUser.SVC_TOOLS,
        depends_on=depends_on or [],
    )


def _compose_command(value: Any) -> list[str] | None:
    if value is None:
        return None
    if isinstance(value, str):
        return shlex.split(value)
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return value
    raise BundleAuthorError("compose_command_invalid")


def _poetry_root_is_installable(root: Path) -> bool:
    doc = _pyproject_document(root / "pyproject.toml")
    tool = doc.get("tool")
    poetry_cfg = tool.get("poetry") if isinstance(tool, dict) else None
    if not isinstance(poetry_cfg, dict):
        return False
    if poetry_cfg.get("package-mode") is False:
        return False
    packages = poetry_cfg.get("packages")
    if isinstance(packages, list) and bool(packages):
        return True
    raw_name = poetry_cfg.get("name")
    if not isinstance(raw_name, str) or not raw_name.strip():
        return False
    normalized = re.sub(r"[-.\s]+", "_", raw_name.strip()).lower()
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", normalized):
        return False
    return any(
        candidate.exists()
        for candidate in (
            root / normalized,
            root / f"{normalized}.py",
            root / "src" / normalized,
            root / "src" / f"{normalized}.py",
        )
    )


_PYTHON_MANIFEST_NAMES: tuple[str, ...] = (
    "pyproject.toml",
    "requirements.txt",
    "setup.py",
    "setup.cfg",
    "Pipfile",
    "Pipfile.lock",
    "poetry.lock",
    "uv.lock",
)
_PYTHON_LAUNCHERS: frozenset[str] = frozenset(
    {
        "python",
        "python3",
        "uv",
        "poetry",
        "pipenv",
        "uvicorn",
        "gunicorn",
        "fastapi",
        "flask",
        "celery",
        "pytest",
    }
)
_UNSUPPORTED_PROCESS_LAUNCHERS: dict[str, str] = {
    "java": "Java",
    "javac": "Java",
    "mvn": "Java",
    "mvnw": "Java",
    "gradle": "Java",
    "gradlew": "Java",
    "go": "Go",
    "cargo": "Rust",
    "rustc": "Rust",
    "ruby": "Ruby",
    "bundle": "Ruby",
    "rails": "Ruby",
    "php": "PHP",
    "composer": "PHP",
    "dotnet": "C#",
    "swift": "Swift",
    "kotlinc": "Kotlin",
    "elixir": "Elixir",
    "mix": "Elixir",
    "scala": "Scala",
    "sbt": "Scala",
    "dart": "Dart",
    "zig": "Zig",
}
_UNSUPPORTED_MANIFEST_FILES: tuple[tuple[str, str], ...] = (
    ("go.mod", "Go"),
    ("pom.xml", "Java"),
    ("build.gradle", "Java"),
    ("build.gradle.kts", "Java"),
    ("Cargo.toml", "Rust"),
    ("Gemfile", "Ruby"),
    ("composer.json", "PHP"),
    ("Package.swift", "Swift"),
    ("mix.exs", "Elixir"),
    ("build.sbt", "Scala"),
    ("pubspec.yaml", "Dart"),
    ("build.zig", "Zig"),
)
_UNSUPPORTED_DOCKER_IMAGES: tuple[tuple[str, str], ...] = (
    ("golang", "Go"),
    ("openjdk", "Java"),
    ("eclipse-temurin", "Java"),
    ("temurin", "Java"),
    ("amazoncorretto", "Java"),
    ("maven", "Java"),
    ("gradle", "Java"),
    ("zulu-openjdk", "Java"),
    ("sapmachine", "Java"),
    ("rust", "Rust"),
    ("ruby", "Ruby"),
    ("php", "PHP"),
    ("composer", "PHP"),
    ("dotnet", "C#"),
    ("aspnet", "C#"),
    ("swift", "Swift"),
    ("elixir", "Elixir"),
    ("dart", "Dart"),
)


def _command_executable(argv: Sequence[str] | None) -> str:
    if not argv:
        return ""
    idx = 0
    first = Path(argv[0]).name.lower()
    if first == "env":
        idx = 1
        while idx < len(argv):
            token = argv[idx]
            if token.startswith("-") or "=" in token:
                idx += 1
                continue
            return Path(token).name.lower()
        return ""
    return first


def _unsupported_non_python_language(
    root: Path,
    run_override: Sequence[str] | None,
    *,
    excluded_names: set[str],
    language: str = "",
    requirements_files: Sequence[str] | None = None,
    entry: str | None = None,
    run_folder: Path | None = None,
    source_root: Path | None = None,
) -> str | None:
    """Identify an unsupported non-Python/Node/Bun runtime on a service routed to ``_plan_python``."""
    if language.strip().lower() in {"python", "py"}:
        return None
    exe = _command_executable(run_override)
    if exe in _UNSUPPORTED_PROCESS_LAUNCHERS:
        return _UNSUPPORTED_PROCESS_LAUNCHERS[exe]
    if (
        exe in _PYTHON_LAUNCHERS
        or exe in {"node", "npm", "pnpm", "yarn", "bun", "deno"}
        or exe.startswith("python3.")
    ):
        return None

    has_python_manifest = any(
        (root / manifest).is_file() and manifest not in excluded_names
        for manifest in _PYTHON_MANIFEST_NAMES
    )
    has_requirements_files = bool(
        requirements_files and any(str(req).strip() for req in requirements_files)
    )
    has_python_entry = bool(
        entry
        and entry.endswith(".py")
        and ((run_folder or root) / entry).is_file()
    )
    if has_python_manifest or has_requirements_files or has_python_entry:
        return None

    dockerfile = root / "Dockerfile"
    if "Dockerfile" not in excluded_names:
        text = _read_regular_dockerfile(dockerfile, root=source_root or root) or ""
        from_images = re.findall(
            r"(?mi)^FROM\s+(?:--platform=\S+\s+)?([^\s]+)", text
        )
        normalized_repos: list[tuple[str, str]] = []
        for raw_img in from_images:
            no_digest = raw_img.split("@", 1)[0]
            no_tag = no_digest.split(":", 1)[0].lower()
            repo_name = no_tag.rsplit("/", 1)[-1]
            if repo_name.startswith("python") or repo_name in {
                "uv",
                "node",
                "bun",
                "deno",
            }:
                return None
            normalized_repos.append((no_tag, repo_name))
        for full_path, repo_name in reversed(normalized_repos):
            for prefix, canonical in _UNSUPPORTED_DOCKER_IMAGES:
                if (
                    repo_name == prefix
                    or repo_name.startswith(f"{prefix}-")
                    or f"/{prefix}/" in full_path
                ):
                    return canonical

    for manifest, canonical in _UNSUPPORTED_MANIFEST_FILES:
        if manifest not in excluded_names and (root / manifest).is_file():
            return canonical
    try:
        if any(
            p.is_file() and p.name not in excluded_names
            for p in root.glob("*.csproj")
        ):
            return "C#"
    except OSError:
        pass
    return None


def _plan_python(
    source: Path,
    *,
    name: str,
    root: Path,
    entry: str | None,
    control: bool,
    needs_secrets: bool,
    port: int | None = None,
    environment: dict[str, str] | None = None,
    depends_on: list[str] | None = None,
    livekit_download: bool = False,
    run_override: list[str] | None = None,
    extras: list[str] | None = None,
    install: str = "",
    version: str = "",
    requirements_files: list[str] | None = None,
    context_excludes: tuple[str, ...] = (),
    run_folder: Path | None = None,
    python_version_override: str | None = None,
    python_extras_override: Sequence[str] | None = None,
    language: str = "",
) -> SourceProcess:
    excluded_names = {Path(p).name for p in context_excludes}
    unsupported_lang = _unsupported_non_python_language(
        root,
        run_override,
        excluded_names=excluded_names,
        language=language,
        requirements_files=requirements_files,
        entry=entry,
        run_folder=run_folder,
        source_root=source,
    )
    if unsupported_lang is not None:
        raise BundleAuthorError(
            f"runtime_language_unsupported: {name} uses unsupported runtime language ({unsupported_lang})",
            reason=FailureReason(
                code=ReasonCode.RUNTIME_LANGUAGE_UNSUPPORTED,
                owner=RepairOwner.UNSUPPORTED,
                candidates=(unsupported_lang,),
            ),
        )
    if (
        run_override
        and Path(run_override[0]).name in {"node", "npm", "pnpm", "yarn", "bun", "deno"}
    ) or (
        (root / "package.json").is_file()
        and "package.json" not in excluded_names
        and not any(
            (root / name).is_file() for name in ("pyproject.toml", "requirements.txt")
        )
        and not any(root.glob("*.py"))
    ):
        raise BundleAuthorError(
            f"runtime_language_unsupported: {name} requires a non-Python installer",
            reason=FailureReason(
                code=ReasonCode.RUNTIME_LANGUAGE_UNSUPPORTED,
                owner=RepairOwner.UNSUPPORTED,
            ),
        )
    if (
        not run_override
        and entry is not None
        and not ((run_folder or root) / entry).is_file()
    ):
        raise BundleAuthorError(f"runtime_entrypoint_missing: {name}:{entry}")
    source, component = source.resolve(), root.resolve()
    root = python_workspace_root(source, component)
    context = root
    if (
        root == component
        and not _pyproject_is_installable(root / "pyproject.toml")
        and (root / "requirements.txt").is_file()
    ):
        try:
            context = python_requirements_root(source, component)
        except GeneratedRuntimeError as exc:
            raise BundleAuthorError(str(exc), reason=exc.reason) from exc
    member = component.relative_to(root)
    workspace_excludes = tuple((member / path).as_posix() for path in context_excludes)
    relative = context.relative_to(source).as_posix() or "."
    version_file = root / ".python-version"
    if not version:
        try:
            if version_file.is_file() and version_file.resolve().is_relative_to(source):
                declared = version_file.read_text(encoding="utf-8").strip()
                if re.fullmatch(r"3\.\d+(?:\.\d+)?", declared):
                    version = declared
        except (OSError, RuntimeError, UnicodeDecodeError):
            pass
    process = _python_process(
        name=name,
        working_directory=relative,
        entry=entry,
        control=control,
        needs_secrets=needs_secrets,
        port=port,
        environment=environment,
        depends_on=depends_on,
    )
    try:
        if version or python_version_override:
            python = _python_language_version(
                root,
                version,
                interpreter_selector=True,
                override=python_version_override,
                source_root=source,
            )
            if not any(marker in python for marker in "<>=!~,*"):
                python = f"python{python}"
        else:
            python = _docker_python(root, source_root=source)
        effective_extras = list(extras or [])
        if python_extras_override:
            allowed_overrides = filter_declared_python_extras(
                root,
                tuple(python_extras_override),
                context_excludes=workspace_excludes,
            )
            effective_extras = list(
                dict.fromkeys([*effective_extras, *allowed_overrides])
            )
        validate_local_install_extras(
            component, install, effective_extras, context_excludes=context_excludes
        )
        selection = select_python_extras(
            root,
            effective_extras,
            target=component,
            context_excludes=workspace_excludes,
        )
        requirements = select_python_requirements(
            component, requirements_files or [], context_excludes=context_excludes
        )
        requirements = tuple((member / path).as_posix() for path in requirements)
    except GeneratedRuntimeError as exc:
        raise BundleAuthorError(str(exc), reason=exc.reason) from exc
    if (
        (root / "poetry.lock").is_file()
        and _pyproject_is_poetry_only(root / "pyproject.toml")
        and not (root / "uv.lock").is_file()
    ):
        commands = [
            ["uv", "--no-config", "venv", "--allow-existing", "--python", python, ".venv"],
            [
                "uvx",
                "--no-config",
                "--from",
                "poetry==2.1.3",
                "--with",
                "poetry-plugin-export==1.9.0",
                "poetry",
                "export",
                "--only",
                "main",
                "--without-hashes",
                *(["--extras", " ".join(effective_extras)] if effective_extras else []),
                "-f",
                "requirements.txt",
                "-o",
                ".alk-runtime/poetry-requirements.txt",
            ],
            [
                "uv",
                "--no-config",
                "pip",
                "install",
                "--no-cache",
                "--python",
                ".venv/bin/python",
                "-r",
                ".alk-runtime/poetry-requirements.txt",
            ],
        ]
        if _poetry_root_is_installable(root):
            commands.append(
                [
                    "uv",
                    "--no-config",
                    "pip",
                    "install",
                    "--no-cache",
                    "--no-deps",
                    "--python",
                    ".venv/bin/python",
                    ".",
                ]
            )
        if component != root:
            commands.append(
                [
                    "ln",
                    "-s",
                    "../" * len(member.parts) + ".venv",
                    (member / ".venv").as_posix(),
                ]
            )
        run = [".venv/bin/python", *([entry] if entry is not None else [])]
    elif _pyproject_supports_uv_sync(root / "pyproject.toml"):
        arguments = selection.uv_arguments
        if component != root and not selection.all_packages:
            package = (
                _pyproject_document(component / "pyproject.toml")
                .get("project", {})
                .get("name")
            )
            if not package:
                raise BundleAuthorError(
                    "generated_runtime_workspace_member_name_missing"
                )
            arguments = [*arguments, "--package", package]
        commands = [_uv_sync_build_command(root, python, extra_arguments=arguments)]
        if component != root:
            commands.append(
                [
                    "ln",
                    "-s",
                    "../" * len(member.parts) + ".venv",
                    (member / ".venv").as_posix(),
                ]
            )
        if livekit_download:
            commands.append(
                [
                    "uv",
                    "run",
                    "--no-sync",
                    "python",
                    "-m",
                    "livekit.agents",
                    "download-files",
                ]
            )
        if (root / "pyproject.toml").is_file():
            doc = _pyproject_document(component / "pyproject.toml")
            proj = doc.get("project", {}) if isinstance(doc, dict) else {}
            dep_entries: list[str] = [
                str(d) for d in (proj.get("dependencies") or []) if isinstance(d, str)
            ]
            opt_deps = proj.get("optional-dependencies") or {}
            if isinstance(opt_deps, dict):
                selected_groups = set(effective_extras)
                for grp, items in opt_deps.items():
                    if grp in selected_groups and isinstance(items, list):
                        dep_entries.extend(str(d) for d in items if isinstance(d, str))
            if any(
                re.match(
                    r"^qwen[-_]agent(?:\s|\[|[<>=!~@;]|$)", dep.strip(), re.IGNORECASE
                )
                for dep in dep_entries
            ):
                commands.append(
                    [
                        *(
                            ["uv", "pip"]
                            if version
                            else [".venv/bin/python", "-m", "pip"]
                        ),
                        "install",
                        *(["--python", ".venv/bin/python"] if version else []),
                        "soundfile",
                    ]
                )
        run = [
            "uv",
            "run",
            "--no-sync",
            "python",
            *([entry] if entry is not None else []),
        ]
    elif (root / "requirements.txt").is_file():
        commands = [
            ["uv", "venv", "--python", python, ".venv"]
            if version
            else [python, "-m", "venv", ".venv"],
            [
                *(["uv", "pip"] if version else [".venv/bin/python", "-m", "pip"]),
                "install",
                *(["--python", ".venv/bin/python"] if version else []),
                "--requirement",
                "requirements.txt",
            ],
        ]
        if (root / "setup.py").is_file() or (root / "setup.cfg").is_file():
            commands.append(
                [
                    *(["uv", "pip"] if version else [".venv/bin/python", "-m", "pip"]),
                    "install",
                    *(["--python", ".venv/bin/python"] if version else []),
                    "-e",
                    ".",
                ]
            )
        run = [".venv/bin/python", *([entry] if entry is not None else [])]
    elif (
        (root / "setup.py").is_file()
        or (root / "setup.cfg").is_file()
        or _pyproject_is_installable(root / "pyproject.toml")
    ):
        commands = [
            ["uv", "venv", "--python", python, ".venv"]
            if version
            else [python, "-m", "venv", ".venv"],
            [
                *(["uv", "pip"] if version else [".venv/bin/python", "-m", "pip"]),
                "install",
                *(["--python", ".venv/bin/python"] if version else []),
                "-e",
                ".",
            ],
        ]
        run = [".venv/bin/python", *([entry] if entry is not None else [])]
    elif not requirements and (
        (root / "Pipfile").is_file() or (root / "Pipfile.lock").is_file()
    ):
        manifest = "Pipfile" if (root / "Pipfile").is_file() else "Pipfile.lock"
        raise BundleAuthorError(
            f"python_dependency_manifest_unsupported: {name} declares dependencies with {manifest}, "
            "which is not supported; export a requirements.txt or PEP 621 pyproject.toml",
            reason=FailureReason(
                code=ReasonCode.RUNTIME_LANGUAGE_UNSUPPORTED,
                owner=RepairOwner.UNSUPPORTED,
            ),
        )
    else:
        commands = [
            ["uv", "venv", "--python", python, ".venv"]
            if version
            else [python, "-m", "venv", ".venv"]
        ]
        run = [".venv/bin/python", *([entry] if entry is not None else [])]
    if requirements:
        if not commands:
            commands.append([python, "-m", "venv", ".venv"])
            run = [".venv/bin/python", *([entry] if entry is not None else [])]
        commands.append(
            supplemental_requirements_command(".venv/bin/python", requirements)
        )
        commands.append(["uv", "pip", "check", "--python", ".venv/bin/python"])
    run = run_override or run
    env_update: dict[str, str] | None = None
    if len(run) >= 2 and Path(run[0]).name == "uv" and run[1] == "run":
        env_update = dict(process.environment)
        env_update.setdefault("UV_OFFLINE", "1")
        env_update.setdefault("UV_NO_SYNC", "1")
        env_update["UV_PYTHON_DOWNLOADS"] = "never"
    run_component = member
    if run_folder is not None:
        run_component = run_folder.resolve().relative_to(root)
        # The run command starts in this folder, which has no environment of its own; the
        # workspace root's is linked in unless that is where it already starts. Only a build
        # command creates that environment.
        if commands and run_component not in {Path("."), member}:
            commands.append(
                [
                    "ln",
                    "-s",
                    "../" * len(run_component.parts) + ".venv",
                    (run_component / ".venv").as_posix(),
                ]
            )
    if context != root:
        lift = component.relative_to(context)
        commands = [
            [*_SOURCE_PROCESS_WRAPPER, lift.as_posix(), *command]
            for command in commands
        ]
        # The process runtime puts the build directory's .venv/bin on PATH (process_runtime.py),
        # so expose the subfolder environment at the widened build root.
        commands.append(["ln", "-s", f"{lift.as_posix()}/.venv", ".venv"])
        run_component = lift / run_component
    updates: dict[str, Any] = {
        "build_commands": commands,
        "run_command": run,
        "source_component": run_component.as_posix(),
        "requirements_widened": context != root,
    }
    if env_update is not None:
        updates["environment"] = env_update
    return process.model_copy(update=updates)


# Starts a process's command in a folder below its build root: the folder, then the command.
_SOURCE_PROCESS_WRAPPER = (
    "sh",
    "-c",
    'cd "./$1" && shift && exec "$@"',
    "alk-source-process",
)


def _python_component_command(
    *, source: Path, component: Path, process: SourceProcess
) -> SourceProcess:
    build_root = (source / process.working_directory).resolve()
    relative = component.resolve().relative_to(build_root).as_posix()
    if relative == ".":
        return process
    return process.model_copy(
        update={
            "run_command": [
                *_SOURCE_PROCESS_WRAPPER,
                relative,
                *process.run_command,
            ]
        }
    )


_NODE_LANGUAGES = {"node", "nodejs"}
# Corepack runs the exact package manager the source pins (or the image's bundled known-good version
# when unpinned). COREPACK_ENV_FILE=0 keeps a source .corepack.env from choosing the registry or
# integrity keys; it is argv, so no declared environment value overrides it.
_COREPACK_ENV = (
    "env",
    "COREPACK_ENV_FILE=0",
    "COREPACK_ENABLE_AUTO_PIN=0",
    "COREPACK_DEFAULT_TO_LATEST=0",
)
# Pinned npm keeps the byte-identical v1 argv so already-sealed bundles stay recognized.
_NPM_INSTALL = [
    "env",
    "COREPACK_ENV_FILE=0",
    "corepack",
    "npm",
    "ci",
    "--ignore-scripts",
]
_NPM_INSTALL_UNPINNED = [*_COREPACK_ENV, "corepack", "npm", "ci", "--ignore-scripts"]
_NPM_INSTALL_UNLOCKED = [
    *_COREPACK_ENV,
    "corepack",
    "npm",
    "install",
    "--ignore-scripts",
    "--no-audit",
    "--no-fund",
    "--no-package-lock",
]
_NPM_INSTALL_PINNED_UNLOCKED = [
    "env",
    "COREPACK_ENV_FILE=0",
    "corepack",
    "npm",
    "install",
    "--ignore-scripts",
    "--no-audit",
    "--no-fund",
    "--no-package-lock",
]
# Unpinned pnpm installs use the image's bundled Corepack pnpm version; repos with older lockfile
# formats (e.g. pnpm 8 lockfile v6) should pin an exact packageManager in package.json.
_PNPM_INSTALL = [
    *_COREPACK_ENV,
    "corepack",
    "pnpm",
    "install",
    "--frozen-lockfile",
    "--ignore-scripts",
    "--ignore-pnpmfile",
]
_YARN1_INSTALL = [
    *_COREPACK_ENV,
    "YARN_IGNORE_PATH=1",
    "corepack",
    "yarn",
    "install",
    "--frozen-lockfile",
    "--ignore-scripts",
    "--non-interactive",
]
_YARN_BERRY_INSTALL = [
    *_COREPACK_ENV,
    "YARN_IGNORE_PATH=1",
    "YARN_ENABLE_SCRIPTS=0",
    "YARN_ENABLE_CONSTRAINTS_CHECKS=0",
    "YARN_NODE_LINKER=node-modules",
    "corepack",
    "yarn",
    "install",
    "--immutable",
    "--mode=skip-build",
]
_NPM_INSTALL_PINNED_UNLOCKED_LEGACY_PEERS = [
    *_NPM_INSTALL_PINNED_UNLOCKED,
    "--legacy-peer-deps",
]
_NPM_INSTALL_UNLOCKED_LEGACY_PEERS = [
    *_NPM_INSTALL_UNLOCKED,
    "--legacy-peer-deps",
]
_PNPM_INSTALL_UNFROZEN = [
    "--no-frozen-lockfile" if token == "--frozen-lockfile" else token
    for token in _PNPM_INSTALL
]
_YARN1_INSTALL_UNFROZEN = [
    token for token in _YARN1_INSTALL if token != "--frozen-lockfile"
]
_YARN_BERRY_INSTALL_MUTABLE = [
    token for token in _YARN_BERRY_INSTALL if token != "--immutable"
]
_NODE_INSTALLS: dict[tuple[str, ...], str] = {
    tuple(_NPM_INSTALL): "package-lock.json",
    tuple(_NPM_INSTALL_UNPINNED): "package-lock.json",
    tuple(_NPM_INSTALL_UNLOCKED): "package.json",
    tuple(_NPM_INSTALL_PINNED_UNLOCKED): "package.json",
    tuple(_NPM_INSTALL_PINNED_UNLOCKED_LEGACY_PEERS): "package.json",
    tuple(_NPM_INSTALL_UNLOCKED_LEGACY_PEERS): "package.json",
    tuple(_PNPM_INSTALL): "pnpm-lock.yaml",
    tuple(_PNPM_INSTALL_UNFROZEN): "pnpm-lock.yaml",
    tuple(_YARN1_INSTALL): "yarn.lock",
    tuple(_YARN1_INSTALL_UNFROZEN): "yarn.lock",
    tuple(_YARN_BERRY_INSTALL): "yarn.lock",
    tuple(_YARN_BERRY_INSTALL_MUTABLE): "yarn.lock",
}
_NODE_TIER0_INSTALL_COMMANDS = (
    _NPM_INSTALL,
    _NPM_INSTALL_UNPINNED,
    _NPM_INSTALL_UNLOCKED,
    _NPM_INSTALL_PINNED_UNLOCKED,
    _PNPM_INSTALL,
    _YARN1_INSTALL,
    _YARN_BERRY_INSTALL,
)
_NODE_INSTALL_COMMANDS = (
    *_NODE_TIER0_INSTALL_COMMANDS,
    _NPM_INSTALL_PINNED_UNLOCKED_LEGACY_PEERS,
    _NPM_INSTALL_UNLOCKED_LEGACY_PEERS,
    _PNPM_INSTALL_UNFROZEN,
    _YARN1_INSTALL_UNFROZEN,
    _YARN_BERRY_INSTALL_MUTABLE,
)
_NODE_LAYOUT_UNSUPPORTED = (
    "runtime_node_layout_unsupported: run a listed workspace member from the workspace root's "
    "single lockfile; nested workspaces, nested lockfiles, and unlisted folders are not supported."
)
_NODE_WORKSPACE_BIN = (
    "sh",
    "-c",
    'r="$1"; b="$2"; shift 2; '
    'if [ -x "./node_modules/.bin/$b" ]; then exec "./node_modules/.bin/$b" "$@"; fi; '
    'exec "$r/node_modules/.bin/$b" "$@"',
    "alk-node-bin",
)
_BUN_LOCK_FILES = ("bun.lock", "bun.lockb")
_NODE_ALL_LOCKS = (
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "npm-shrinkwrap.json",
    *_BUN_LOCK_FILES,
)
_NODE_SUPPORTED_LOCK_MANAGERS = {
    "package-lock.json": "npm",
    "pnpm-lock.yaml": "pnpm",
    "yarn.lock": "yarn",
}
_NODE_PARENT_LOCKS = (*_NODE_ALL_LOCKS, "pnpm-workspace.yaml")
_NODE_BIN_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
NODE_BIN_PREFIX = "./node_modules/.bin/"
# Reject shells, interpreters, and package-manager/downloader wrappers early at plan time so
# non-bin commands fail with runtime_node_command_required instead of rewriting to .bin/<name>.
_NODE_BIN_DENYLIST = frozenset(
    {
        "node",
        "npm",
        "pnpm",
        "yarn",
        "npx",
        "corepack",
        "env",
        "sh",
        "bash",
        "dlx",
        "bunx",
    }
)
_NODE_LAUNCHER_HEADS = frozenset({"node", "npm", "pnpm", "yarn", "npx"})
_NODE_PIN_RE = re.compile(
    r"^(npm|pnpm|yarn)@([0-9]+)\.[0-9]+\.[0-9]+(?:\+sha(?:1|224|256|384|512)\.[0-9a-f]+)?$"
)
_BUN_PIN_RE = re.compile(r"^bun@[0-9]+\.[0-9]+\.[0-9]+$")
_JS_MANIFEST_REFUSAL_CODES = frozenset(
    {
        "runtime_bun_package_manager_missing",
        "runtime_bun_package_manager_unpinned",
        "runtime_bun_lock_required",
        "runtime_node_lock_required",
        "runtime_node_package_manager_unpinned",
        "runtime_node_package_manager_mismatch",
    }
)


@dataclass(frozen=True)
class _NodePackageManifest:
    ws_root: Path
    ws_manifest_path: Path
    member_manifest_path: Path
    ws_manifest: dict[str, Any]
    member_manifest: dict[str, Any]
    ws_pnpm_doc: dict[str, Any] | None
    is_workspace: bool
    pinned: bool
    pinned_manager: str
    lock_name: str | None
    lock_manager: str
    lock_path: Path | None
    yarn_berry: bool


@dataclass(frozen=True)
class _BunPackageManifest:
    package_root: Path
    version: str
    locks: tuple[Path, ...]


def _error_code(exc: BaseException) -> str:
    return str(exc).partition(":")[0].strip()


def _nearest_package_dir(source: Path, member: Path) -> Path | None:
    """Walk from ``member`` up to ``source`` for the nearest directory holding ``package.json``."""
    cur = member
    while cur.is_relative_to(source):
        if (cur / "package.json").is_file():
            return cur
        if cur == source:
            break
        cur = cur.parent
    return None


def _validate_js_manifest_lane(
    source: Path,
    member: Path,
    lane: str,
    *,
    expected_bun_version: str = "",
) -> _NodePackageManifest | _BunPackageManifest:
    """Validate packageManager and lockfile rules for one native JS lane (``"node"`` or ``"bun"``)."""
    source, member = source.resolve(), member.resolve()
    if lane == "bun":
        if not member.is_relative_to(source):
            raise BundleAuthorError("runtime_bun_workdir_outside_source")
        package_root = member
        manifest: dict[str, Any] = {}
        while True:
            path = package_root / "package.json"
            if path.is_file():
                if path.is_symlink():
                    raise BundleAuthorError("runtime_bun_manifest_unsafe")
                try:
                    manifest = json.loads(path.read_text())
                except (ValueError, UnicodeError) as exc:
                    raise BundleAuthorError("runtime_bun_manifest_invalid") from exc
                if not isinstance(manifest, dict):
                    raise BundleAuthorError("runtime_bun_manifest_invalid")
                if "packageManager" in manifest:
                    break
            if package_root == source:
                raise BundleAuthorError("runtime_bun_package_manager_missing")
            package_root = package_root.parent
        manager = manifest.get("packageManager")
        if not isinstance(manager, str) or not _BUN_PIN_RE.fullmatch(manager):
            raise BundleAuthorError("runtime_bun_package_manager_unpinned")
        version = manager.removeprefix("bun@")
        if expected_bun_version and expected_bun_version != version:
            raise BundleAuthorError("runtime_bun_version_mismatch")
        locks = tuple(
            package_root / name
            for name in _BUN_LOCK_FILES
            if (package_root / name).is_file()
        )
        if len(locks) != 1:
            raise BundleAuthorError(
                "runtime_bun_lock_required: expected exactly one source lockfile"
            )
        for path in (package_root / "package.json", *locks):
            if path.is_symlink() or not path.resolve().is_relative_to(source):
                raise BundleAuthorError("runtime_bun_manifest_unsafe")
        return _BunPackageManifest(
            package_root=package_root,
            version=version,
            locks=locks,
        )

    if not member.is_relative_to(source):
        raise BundleAuthorError("runtime_node_workdir_outside_source")
    member_manifest_path = member / "package.json"
    if not member_manifest_path.is_file():
        raise BundleAuthorError(
            "runtime_node_package_manager_missing: no package.json in the launch folder"
        )
    member_manifest = _node_manifest(member_manifest_path)

    ws_root, ws_manifest, ws_pnpm_doc, is_workspace = _node_workspace_root(
        source, member, member_manifest
    )
    ws_manifest_path = ws_root / "package.json"

    # Validate packageManager format first when declared so non-Node pins (e.g. bun@1.3.14) still
    # surface package_manager_unpinned before lockfile checks.
    pinned = False
    pinned_manager = ""
    pinned_major = 0
    if "packageManager" in ws_manifest:
        raw_manager = ws_manifest.get("packageManager")
        manager_str = raw_manager if isinstance(raw_manager, str) else ""
        pin_match = _NODE_PIN_RE.fullmatch(manager_str)
        if not pin_match:
            raise BundleAuthorError("runtime_node_package_manager_unpinned")
        pinned = True
        pinned_manager, pinned_major = pin_match.group(1), int(pin_match.group(2))
    if (
        member != ws_root
        and "packageManager" in member_manifest
        and member_manifest.get("packageManager") != ws_manifest.get("packageManager")
    ):
        raise BundleAuthorError(
            "runtime_node_package_manager_mismatch: member packageManager does not match workspace root"
        )

    node_locks = [name for name in _NODE_ALL_LOCKS if (ws_root / name).is_file()]
    if len(node_locks) > 1 or (
        len(node_locks) == 1 and node_locks[0] not in _NODE_SUPPORTED_LOCK_MANAGERS
    ):
        raise BundleAuthorError(
            "runtime_node_lock_required: expected exactly one lockfile "
            "(package-lock.json, pnpm-lock.yaml, or yarn.lock)"
        )

    pnpm_ws = ws_root / "pnpm-workspace.yaml"
    lock_name: str | None = node_locks[0] if node_locks else None
    if lock_name is not None:
        lock_manager = _NODE_SUPPORTED_LOCK_MANAGERS[lock_name]
        lock_path: Path | None = ws_root / lock_name
    else:
        if any((ws_root / name).is_symlink() for name in _NODE_ALL_LOCKS):
            raise BundleAuthorError("runtime_node_manifest_unsafe")
        if any((ws_root / name).exists() for name in _NODE_ALL_LOCKS):
            raise BundleAuthorError(
                "runtime_node_lock_required: expected exactly one lockfile "
                "(package-lock.json, pnpm-lock.yaml, or yarn.lock)"
            )
        if pinned and pinned_manager != "npm":
            raise BundleAuthorError(
                f"runtime_node_lock_required: packageManager pins {pinned_manager}, "
                "which requires a lockfile"
            )
        if pnpm_ws.exists() or pnpm_ws.is_symlink():
            raise BundleAuthorError(_NODE_LAYOUT_UNSUPPORTED)
        lock_manager = "npm"
        lock_path = None

    yarn_berry = False
    if pinned:
        if pinned_manager != lock_manager:
            raise BundleAuthorError(
                f"runtime_node_lock_required: packageManager pins {pinned_manager}, "
                f"which does not match {lock_name}"
            )
        yarn_berry = pinned_manager == "yarn" and pinned_major >= 2
    elif lock_manager == "yarn" and lock_path is not None:
        if lock_path.is_symlink() or not lock_path.resolve().is_relative_to(source):
            raise BundleAuthorError("runtime_node_manifest_unsafe")
        if _yarn_lock_is_berry(lock_path):
            raise BundleAuthorError(
                "runtime_node_package_manager_unpinned: Yarn 2+ lockfile requires an exact packageManager pin"
            )
        yarn_berry = False

    return _NodePackageManifest(
        ws_root=ws_root,
        ws_manifest_path=ws_manifest_path,
        member_manifest_path=member_manifest_path,
        ws_manifest=ws_manifest,
        member_manifest=member_manifest,
        ws_pnpm_doc=ws_pnpm_doc,
        is_workspace=is_workspace,
        pinned=pinned,
        pinned_manager=pinned_manager,
        lock_name=lock_name,
        lock_manager=lock_manager,
        lock_path=lock_path,
        yarn_berry=yarn_berry,
    )


_JS_MANIFEST_WALK_SKIP_DIRS = _COMPOSE_WALK_SKIP_DIRS | frozenset(
    {"out", "target", "coverage"}
)
_OTHER_RUNNABLE_MANIFEST_NAMES = frozenset(
    {
        "setup.cfg",
        "Pipfile",
        "Pipfile.lock",
        "poetry.lock",
        "uv.lock",
        "langgraph.json",
    }
)


def _is_other_runnable_manifest(path: Path) -> bool:
    return (
        path.name in _OTHER_RUNNABLE_MANIFEST_NAMES
        or is_python_manifest(path)
        or path.name.lower().endswith(".py")
    )


def _workspace_member_spec(
    ws_root: Path,
    member: Path,
    ws_manifest: dict[str, Any],
    ws_pnpm_doc: Mapping[str, Any] | None,
    *,
    lock_manager: str | None = None,
) -> dict[str, Any] | None:
    """Return the active workspace spec when ``member`` belongs to ``ws_root``, else None.

    When ``lock_manager`` is provided, enforces that pnpm uses ``pnpm-workspace.yaml``
    (``packages``) and npm/yarn use ``package.json`` (``workspaces``). When ``lock_manager``
    is None (manifest-refusal checks where no lockfile matched), accepts either declaration.
    """
    from .instrumentation_evidence import names_workspace_member

    specs: list[dict[str, Any]] = []
    if lock_manager == "pnpm":
        if ws_pnpm_doc is not None and isinstance(ws_pnpm_doc.get("packages"), list):
            specs.append({"workspaces": ws_pnpm_doc["packages"]})
    elif lock_manager is not None:
        if "workspaces" in ws_manifest:
            specs.append(ws_manifest)
    else:
        if ws_pnpm_doc is not None and isinstance(ws_pnpm_doc.get("packages"), list):
            specs.append({"workspaces": ws_pnpm_doc["packages"]})
        if "workspaces" in ws_manifest:
            specs.append(ws_manifest)

    if not specs:
        return None
    if member == ws_root:
        return specs[0]
    member_rel = member.relative_to(ws_root).as_posix()
    for spec in specs:
        if names_workspace_member(spec, member_rel):
            return spec
    return None


def _checked_js_package_dirs(
    source_root: Path, member_root: Path, pkg_dir: Path
) -> tuple[frozenset[Path], Path]:
    """Return all package dirs belonging to this JS manifest check and the primary manifest dir."""
    checked: set[Path] = {member_root, pkg_dir}
    manifest_dir = pkg_dir
    pkg_json = pkg_dir / "package.json"
    if pkg_json.is_file() and not pkg_json.is_symlink():
        try:
            member_manifest = _node_manifest(pkg_json)
            ws_root, ws_manifest, ws_pnpm_doc, is_workspace = _node_workspace_root(
                source_root, pkg_dir, member_manifest
            )
        except BundleAuthorError:
            is_workspace = False
            ws_root = pkg_dir
            ws_manifest = {}
            ws_pnpm_doc = None
        if (
            is_workspace
            and _workspace_member_spec(ws_root, pkg_dir, ws_manifest, ws_pnpm_doc)
            is not None
        ):
            checked.add(ws_root)
            manifest_dir = ws_root
    return frozenset(checked), manifest_dir


def _has_other_runnable_target(
    source_root: Path, checked_pkg_dirs: frozenset[Path]
) -> bool:
    """Return True when ``source_root`` has a Compose file, Python file/manifest, or another ``package.json``."""
    if not source_root.is_dir() or source_root.is_symlink():
        return True
    try:
        resolved_root = source_root.resolve()
    except OSError:
        return True
    checked_resolved = frozenset(path.resolve() for path in checked_pkg_dirs)
    keep_dirs = _ancestor_dirs_within(resolved_root, checked_resolved)
    if has_compose_file(
        source_root,
        keep_dirs=keep_dirs,
        yaml_skip_dirs=_JS_MANIFEST_WALK_SKIP_DIRS,
        max_dirs=_JS_MANIFEST_WALK_MAX_DIRS,
        max_yaml_bytes=_JS_MANIFEST_YAML_MAX_TOTAL_BYTES,
        max_file_bytes=COMPOSE_MAX_BYTES,
    ):
        return True
    try:
        for candidate, _ in _iter_contained_files(
            source_root,
            match=lambda path: (
                path.name == "package.json" or _is_other_runnable_manifest(path)
            ),
            skip_dirs=_JS_MANIFEST_WALK_SKIP_DIRS,
            keep_dirs=keep_dirs,
            skip_hidden=True,
            allow_file_symlinks=True,
            max_dirs=_JS_MANIFEST_WALK_MAX_DIRS,
        ):
            if candidate.name == "package.json":
                if candidate.parent.resolve() not in checked_resolved:
                    return True
            else:
                return True
    except WalkTruncated:
        return True
    return False


def _js_manifest_fix_guidance(code: str, *, found_bun_lock: bool) -> str:
    if code in {
        "runtime_bun_package_manager_missing",
        "runtime_bun_package_manager_unpinned",
    }:
        return (
            "set packageManager to an exact bun@X.Y.Z with a single Bun lockfile "
            "(bun.lock or bun.lockb), or use a single Node lockfile "
            "(package-lock.json, pnpm-lock.yaml, or yarn.lock)"
        )
    if code == "runtime_bun_lock_required":
        return (
            "commit or keep a single Bun lockfile (bun.lock or bun.lockb) "
            "matching packageManager"
        )
    if code == "runtime_node_lock_required":
        if found_bun_lock:
            return (
                "set packageManager to an exact bun@X.Y.Z for Bun, or add/keep a "
                "single Node lockfile (package-lock.json, pnpm-lock.yaml, or "
                "yarn.lock) matching packageManager"
            )
        return (
            "add or keep a single Node lockfile (package-lock.json, pnpm-lock.yaml, "
            "or yarn.lock) matching packageManager"
        )
    if code == "runtime_node_package_manager_unpinned":
        if found_bun_lock:
            return (
                "set packageManager to an exact bun@X.Y.Z for Bun, or an exact "
                "npm@X.Y.Z, pnpm@X.Y.Z, or yarn@X.Y.Z matching a single Node lockfile"
            )
        return (
            "set packageManager to an exact npm@X.Y.Z, pnpm@X.Y.Z, or yarn@X.Y.Z "
            "matching your lockfile"
        )
    if code == "runtime_node_package_manager_mismatch":
        return (
            "align the workspace member packageManager with the workspace root "
            "package.json (or remove the member override)"
        )
    return (
        "set packageManager to an exact bun@X.Y.Z for Bun, or commit a single "
        "Node lockfile matching packageManager"
    )


def _js_manifest_refusal_message(
    primary_message: str,
    *,
    source_root: Path,
    display_dir: Path,
    lock_dir: Path,
) -> str:
    """Attach portable manifest path, lockfile names, and fix guidance to a terminal JS refusal."""
    rel_display = display_dir.relative_to(source_root).as_posix()
    manifest_rel = (
        "package.json" if rel_display == "." else f"{rel_display}/package.json"
    )
    rel_lock = lock_dir.relative_to(source_root).as_posix()
    found_locks = [
        name if rel_lock == "." else f"{rel_lock}/{name}"
        for name in _NODE_ALL_LOCKS
        if (lock_dir / name).exists()
    ]
    found_bun_lock = any((lock_dir / name).exists() for name in _BUN_LOCK_FILES)
    lock_detail = (
        f"found {', '.join(found_locks)}" if found_locks else "no lockfile found"
    )
    context = f"{manifest_rel}; {lock_detail}"
    code = primary_message.partition(":")[0].strip()
    guidance = _js_manifest_fix_guidance(code, found_bun_lock=found_bun_lock)
    if ": " in primary_message:
        return f"{primary_message} ({context}); {guidance}"
    return f"{primary_message}: {context}; {guidance}"


def _check_js_manifest(
    source: Path,
    member: Path,
    lane: str,
    *,
    expected_bun_version: str = "",
    control: bool = True,
) -> _NodePackageManifest | _BunPackageManifest:
    """Validate packageManager and lockfile rules for ``lane``, shared by planner and preflight.

    Attaches ``ReasonCode.JS_MANIFEST_INVALID`` (``RepairOwner.SOURCE``) only when validating
    the control agent, neither the Bun nor the Node lane accepts the package, and the
    repository contains no other runnable target (Compose file, Python manifest, or other
    ``package.json``).
    """
    source_root, member_root = source.resolve(), member.resolve()
    try:
        return _validate_js_manifest_lane(
            source_root,
            member_root,
            lane,
            expected_bun_version=expected_bun_version,
        )
    except BundleAuthorError as primary:
        if not control:
            raise
        code = _error_code(primary)
        if code not in _JS_MANIFEST_REFUSAL_CODES:
            raise
        pkg_dir = _nearest_package_dir(source_root, member_root)
        if pkg_dir is None:
            raise
        other_lane = "node" if lane == "bun" else "bun"
        other_member = pkg_dir if other_lane == "node" else member_root
        try:
            _validate_js_manifest_lane(source_root, other_member, other_lane)
        except BundleAuthorError:
            checked_dirs, manifest_dir = _checked_js_package_dirs(
                source_root, member_root, pkg_dir
            )
            if not _has_other_runnable_target(source_root, checked_dirs):
                display_dir = (
                    member_root
                    if code == "runtime_node_package_manager_mismatch"
                    else manifest_dir
                )
                message = _js_manifest_refusal_message(
                    str(primary),
                    source_root=source_root,
                    display_dir=display_dir,
                    lock_dir=manifest_dir,
                )
                raise BundleAuthorError(
                    message,
                    reason=FailureReason(
                        code=ReasonCode.JS_MANIFEST_INVALID,
                        owner=RepairOwner.SOURCE,
                    ),
                ) from None
        raise


def native_js_lockfile_refusal(
    source: Path, contract: Any, *, subfolder: str = ""
) -> Any | None:
    """Return a non-retryable agent failure when a native JS contract fails both Node and Bun manifest rules."""
    from .job import FailureDomain, HarnessFailure, HarnessStage

    if not source.is_dir():
        return None
    runtime = getattr(contract, "runtime", None)
    if runtime is None:
        return None
    execution = str(getattr(runtime, "execution", "") or "auto").strip().lower()
    if (
        execution == "compose"
        or getattr(runtime, "compose_file", "")
        or getattr(runtime, "service", "")
        or getattr(runtime, "compose_image_services", None)
        or getattr(runtime, "dockerfile", "")
    ):
        return None

    language = str(getattr(runtime, "language", "") or "").strip().lower()
    command = [str(part) for part in (getattr(runtime, "command", None) or ())]
    is_node = _is_node(language, command)
    is_bun = not is_node and (
        language == "bun" or (not language and bool(command) and command[0] == "bun")
    )
    if not (is_bun or is_node):
        return None

    source_root = source.resolve()
    agent_root = source_root
    cleaned_subfolder = (subfolder or "").strip()
    if cleaned_subfolder and cleaned_subfolder not in {".", "/"}:
        candidate = (source_root / cleaned_subfolder).resolve()
        if not candidate.is_relative_to(source_root) or not candidate.is_dir():
            return None
        agent_root = candidate

    raw_workdir = str(getattr(runtime, "workdir", "") or "").strip()
    if raw_workdir and raw_workdir not in {".", "/"}:
        member = (source_root / raw_workdir).resolve()
        if not member.is_relative_to(agent_root) or not member.is_dir():
            member = (agent_root / raw_workdir).resolve()
            if not member.is_relative_to(source_root) or not member.is_dir():
                return None
    else:
        member = agent_root

    lane = "node" if is_node else "bun"
    try:
        _check_js_manifest(source_root, member, lane, control=True)
    except BundleAuthorError as exc:
        refusal = refusal_of(exc)
        if refusal is None:
            return None
        return HarnessFailure(
            domain=FailureDomain.AGENT,
            stage=HarnessStage.UNDERSTANDING_AGENT,
            code=refusal.code.value,
            message=str(exc),
            retryable=False,
        )
    return None


def refuse_saved_native_js_lockfile(
    folder: Path, source: Path, *, subfolder: str = ""
) -> str | None:
    """``native_js_lockfile_refusal`` for the contract saved in ``folder``, written for the build."""
    from .failure_file import refuse_saved_contract_with

    return refuse_saved_contract_with(
        folder,
        lambda contract: native_js_lockfile_refusal(
            source, contract, subfolder=subfolder
        ),
    )
# The only Node options v1 runs, from Node 22.11 `node --help` (V8's for the three `joined` ones), by how
# each takes its value: `flag` none, `value` the next argument or `=`, `joined` only `=`, `preload` a module
# loaded before the entry script. A relative or absolute preload is a file in the package that sealing
# keeps; a bare one (`dotenv/config`) is a dependency `npm ci` installs. Every other option is refused: it
# reads or writes a file at start (--env-file, --snapshot-blob, --experimental-config-file, ...), changes
# how the entry script resolves, or starts something other than the script.
_NODE_OPTIONS: dict[str, str] = {
    **dict.fromkeys(
        ("-r", "--require", "--import", "--loader", "--experimental-loader"), "preload"
    ),
    **dict.fromkeys(
        (
            "--title",
            "--disable-warning",
            "--dns-result-order",
            "--unhandled-rejections",
            "--max-http-header-size",
            "--network-family-autoselection-attempt-timeout",
            "--tls-cipher-list",
            "--experimental-default-type",
            "--v8-pool-size",
            "--disable-proto",
            "--use-largepages",
        ),
        "value",
    ),
    **dict.fromkeys(
        ("--max-old-space-size", "--max-semi-space-size", "--stack-trace-limit"),
        "joined",
    ),
    **dict.fromkeys(
        (
            "--enable-source-maps",
            "--no-warnings",
            "--no-deprecation",
            "--throw-deprecation",
            "--trace-deprecation",
            "--pending-deprecation",
            "--trace-warnings",
            "--trace-uncaught",
            "--trace-exit",
            "--trace-sigint",
            "--trace-sync-io",
            "--expose-gc",
            "--frozen-intrinsics",
            "--disallow-code-generation-from-strings",
            "--jitless",
            "--zero-fill-buffers",
            "--no-addons",
            "--force-context-aware",
            "--insecure-http-parser",
            "--experimental-vm-modules",
            "--experimental-eventsource",
            "--experimental-import-meta-resolve",
            "--no-experimental-fetch",
            "--no-experimental-global-navigator",
            "--no-experimental-websocket",
            "--no-experimental-global-customevent",
            "--no-experimental-global-webcrypto",
            "--no-experimental-detect-module",
            "--no-extra-info-on-fatal-exception",
            "--no-force-async-hooks-checks",
            "--no-global-search-paths",
            "--enable-network-family-autoselection",
            "--no-network-family-autoselection",
            "--use-bundled-ca",
            "--tls-min-v1.0",
            "--tls-min-v1.1",
            "--tls-min-v1.2",
            "--tls-min-v1.3",
            "--tls-max-v1.2",
            "--tls-max-v1.3",
        ),
        "flag",
    ),
}
_NODE_OPTION_NAME = re.compile(r"--?[A-Za-z0-9][A-Za-z0-9._-]*")
_NODE_OPTION_HINT = "v1 runs only the Node options that read no file at start, besides --require, --import and --loader"
_NODE_EXTENSIONS = (
    "",
    ".js",
    ".mjs",
    ".cjs",
    ".ts",
    ".tsx",
    ".mts",
    ".cts",
    ".json",
    ".node",
)


def _is_node_install_process(process: Any) -> bool:
    return isinstance(process, SourceProcess) and any(
        cmd in process.build_commands for cmd in _NODE_INSTALL_COMMANDS
    )


def _offline_uv_run_command(command: Sequence[str]) -> list[str]:
    """Ensure explicit ``uv run`` commands never contact PyPI inside egress-locked sandboxes."""
    tokens = [str(item) for item in command]
    if len(tokens) < 2 or Path(tokens[0]).name != "uv" or tokens[1] != "run":
        return tokens
    flags: set[str] = set()
    idx = 2
    while idx < len(tokens) and tokens[idx].startswith("-") and tokens[idx] != "--":
        flag = tokens[idx].partition("=")[0]
        flags.add(flag)
        if "=" not in tokens[idx] and flag in {
            "--python",
            "-p",
            "--project",
            "--directory",
            "--with",
            "--extra",
            "--group",
            "--package",
            "--env-file",
        }:
            idx += 2
        else:
            idx += 1
    if "--no-sync" in flags:
        return tokens
    inserted: list[str] = []
    if "--offline" not in flags:
        inserted.append("--offline")
    inserted.append("--no-sync")
    return [tokens[0], tokens[1], *inserted, *tokens[2:]]


def _offline_npx_command(command: Sequence[str]) -> list[str]:
    """Ensure ``npx`` commands never fetch from registry.npmjs.org inside egress-locked sandboxes."""
    tokens = [str(item) for item in command]
    if not tokens or Path(tokens[0]).name != "npx":
        return tokens
    idx = 1
    while idx < len(tokens) and tokens[idx].startswith("-") and tokens[idx] != "--":
        flag = tokens[idx].partition("=")[0]
        if flag in {"--no-install", "--no"}:
            return tokens
        idx += 1
    return [tokens[0], "--no-install", *tokens[1:]]


def _node_command_body(command: Sequence[str]) -> tuple[str, int] | None:
    """Return ``(runner_kind, first_operand_index)`` for supported Node/tsx commands."""
    tokens = list(command)
    if not tokens:
        return None
    if tokens[0] == "node":
        return ("node", 1)
    if Path(tokens[0]).name == "npx":
        if tokens[1:2] == ["tsx"]:
            return ("tsx", 2)
        if (
            len(tokens) >= 3
            and tokens[1] in {"--no-install", "--no"}
            and tokens[2] == "tsx"
        ):
            return ("tsx", 3)
    if tokens[:3] == ["pnpm", "exec", "tsx"]:
        return ("tsx", 3)
    if tokens[:4] == ["corepack", "pnpm", "exec", "tsx"]:
        return ("tsx", 4)
    return None


def _is_node_command(command: Sequence[str]) -> bool:
    return _node_command_body(command) is not None


_FILE_RUNNERS = frozenset(
    {
        "node",
        "uv",
        "poetry",
        "pipenv",
        "tsx",
        "ts-node",
        "ts-node-esm",
        "bun",
        "deno",
        "npx",
    }
)
_PYTHON_RUNNER = re.compile(r"python(?:\d+(?:\.\d+)?)?")
_INLINE_CODE_OPTIONS = frozenset({"-m", "-c", "-e", "--eval", "-p", "--print"})
_STARTED_FAMILIES = {
    **dict.fromkeys((".py",), "python"),
    **dict.fromkeys((".ts", ".tsx", ".mts", ".cts"), "typescript"),
    **dict.fromkeys((".js", ".jsx", ".mjs", ".cjs"), "javascript"),
}


def _started_operand(command: Sequence[str]) -> int | None:
    if not command:
        return None
    if _is_node_command(command):
        try:
            operands = _node_startup_operands(command)
        except BundleAuthorError:
            operands = None
        if operands is not None:
            return next(
                (index for index, role, _ in operands if role == "entry script"), None
            )
    head = Path(command[0]).name
    if head not in _FILE_RUNNERS and not _PYTHON_RUNNER.fullmatch(head):
        return None
    for index in range(1, len(command)):
        token = command[index]
        if token in _INLINE_CODE_OPTIONS:
            return None
        if not token.startswith("-") and Path(token).suffix in _STARTED_FAMILIES:
            return index
    return None


def _job_entry(root: Path, job: HarnessJob) -> Path | None:
    entry = getattr(job.source, "entry", None)
    return root / entry if entry else None


def _starting_entry(command: list[str], folder: Path, entry: Path | None) -> list[str]:
    index = _started_operand(command)
    if entry is None or index is None:
        return command
    try:
        folder = folder.resolve()
        wanted = entry.resolve()
        started = (folder / command[index]).resolve()
    except (OSError, RuntimeError):
        return command
    family = _STARTED_FAMILIES.get(wanted.suffix)
    if (
        family is None
        or family != _STARTED_FAMILIES.get(started.suffix)
        or wanted == started
        or not wanted.is_relative_to(folder)
        or not started.is_relative_to(folder)
        or not wanted.is_file()
        or not started.is_file()
    ):
        return command
    return [
        *command[:index],
        wanted.relative_to(folder).as_posix(),
        *command[index + 1 :],
    ]


def _python_entry(folder: Path, entry: Path | None) -> str | None:
    if entry is None or entry.suffix != ".py":
        return None
    try:
        folder = folder.resolve()
        wanted = entry.resolve()
    except (OSError, RuntimeError):
        return None
    if not wanted.is_relative_to(folder) or not wanted.is_file():
        return None
    return wanted.relative_to(folder).as_posix()


def _node_install_step_info(process: Any) -> tuple[str, str] | None:
    """Return ``(lockfile, install_folder)`` when ``process`` carries an admitted Node install step."""
    if not isinstance(process, SourceProcess):
        return None
    for step in process.build_commands:
        lockfile = _NODE_INSTALLS.get(tuple(step))
        if lockfile is not None:
            return lockfile, "."
        unwrapped, folder = _unwrapped_start(step)
        lockfile = _NODE_INSTALLS.get(tuple(unwrapped))
        if lockfile is not None:
            return lockfile, folder
    return None


def _node_install_step(process: Any) -> str | None:
    """Lockfile name (or ``package.json`` when unlocked) for an admitted Node install step."""
    info = _node_install_step_info(process)
    return info[0] if info is not None else None


def _is_node(language: str, command: Sequence[str]) -> bool:
    """Whether a native process declares Node: by its language, or with none by a Node launcher."""
    language = language.lower()
    return language in _NODE_LANGUAGES or (
        not language
        and (
            (
                bool(command)
                and (
                    command[0] in _NODE_LAUNCHER_HEADS or Path(command[0]).name == "npx"
                )
            )
            or _is_node_command(command)
        )
    )


def _node_manifest(path: Path) -> dict[str, Any]:
    if path.is_symlink():
        raise BundleAuthorError("runtime_node_manifest_unsafe")
    try:
        manifest = json.loads(path.read_text())
    except (ValueError, UnicodeError) as exc:
        raise BundleAuthorError("runtime_node_manifest_invalid") from exc
    if not isinstance(manifest, dict):
        raise BundleAuthorError("runtime_node_manifest_invalid")
    return manifest


def _node_option_unsupported(
    where: str, token: str, hint: str = ""
) -> BundleAuthorError:
    # The option's name only: its value, or a token that is no option name, may be a path or a secret.
    name = token.partition("=")[0]
    named = f" ({name})" if _NODE_OPTION_NAME.fullmatch(name) else ""
    return BundleAuthorError(
        f"runtime_node_option_unsupported: {where}{named}; "
        + (hint or _NODE_OPTION_HINT)
    )


def _is_node_file_operand(value: str) -> bool:
    return value in (".", "..") or value.startswith(("./", "../", "/", "file:"))


def _node_startup_operands(
    command: Sequence[str], where: str = "argv"
) -> list[tuple[int, str, str]]:
    """The operands Node opens as files to start ``command``: path-valued preloads, then the entry script."""
    return [
        operand
        for operand in _node_operands(command, where)
        if operand[1] == "entry script" or _is_node_file_operand(operand[2])
    ]


def _node_operands(
    command: Sequence[str], where: str = "argv"
) -> list[tuple[int, str, str]]:
    """What Node loads to start ``command``, as (argv index, role, value): its preloads, then the entry
    script. Arguments after the entry script belong to the application.

    An option outside ``_NODE_OPTIONS`` is refused, so no other startup file can be left out of the bundle.
    """
    operands: list[tuple[int, str, str]] = []
    parsed = _node_command_body(command)
    runner_kind, index = parsed if parsed is not None else ("node", 1)
    while index < len(command):
        token = command[index]
        if token == "--":
            index += 1
            break
        if token == "-" or not token.startswith("-"):
            break
        # Node splits `=` only off a long option, and reads `_` in a long name as `-`.
        name, joined, value = (
            token.partition("=") if token.startswith("--") else (token, "", "")
        )
        normalized = (
            "--" + name[2:].replace("_", "-") if name.startswith("--") else name
        )
        if runner_kind == "tsx" and normalized == "--tsconfig":
            arity: str | None = "preload"
        else:
            arity = _NODE_OPTIONS.get(normalized)
        if arity is None:
            hint = (
                "the harness supplies the environment: declare it in runtime.config_files, whose values "
                "reach the process environment"
                if name.replace("_", "-").startswith("--env-file")
                else ""
            )
            raise _node_option_unsupported(f"{where}[{index}]", token, hint)
        if arity in ("value", "preload") and not joined:
            # Node exits when a separated value is missing or starts with `-`.
            if index + 1 == len(command) or command[index + 1].startswith("-"):
                raise _node_option_unsupported(
                    f"{where}[{index}]", token, "the option needs a value"
                )
            index += 1
            value = command[index]
        elif arity == "joined" and not joined:
            raise _node_option_unsupported(
                f"{where}[{index}]", token, "write the option's value after `=`"
            )
        if arity == "preload":
            operands.append((index, f"{name} preload", value))
        index += 1
    if index < len(command) and command[index] != "-":
        operands.append((index, "entry script", command[index]))
    return operands


def _check_node_options_environment(process: SourceProcess) -> None:
    """Node reads NODE_OPTIONS at start as more options, and npm copies npm_config_node_options into
    NODE_OPTIONS for scripts; the process environment carries the agent's value (alk.yaml
    runtime.environment, a config file's values) to the spawn: both get the argv check. A path
    preload or a quote is refused too, since sealing keeps only the files the command names."""

    def _is_node_options_key(name: str) -> bool:
        return (
            name == "NODE_OPTIONS"
            or name.lower().replace("-", "_") == "npm_config_node_options"
        )

    for resource in process.config_files.values():
        for key in resource.secret_aliases:
            if _is_node_options_key(key):
                raise _node_option_unsupported(
                    f"{key} (secret)", "", "a secret's value cannot be checked at seal"
                )
    entries: list[tuple[str, str]] = [
        (key, value)
        for key, value in process.environment.items()
        if _is_node_options_key(key) and value
    ]
    for resource in process.config_files.values():
        entries.extend(
            (key, value)
            for key, value in resource.values.items()
            if _is_node_options_key(key) and value
        )
    for key, value in entries:
        if any(char in value for char in "\"'\\"):
            # Node's NODE_OPTIONS quoting differs from a shell's: refuse it rather than guess the split.
            raise _node_option_unsupported(
                f"{key} (quoting)", "", "use plain space-separated options"
            )
        tokens = value.split()
        for index, role, _value in _node_startup_operands(["node", *tokens], key):
            raise _node_option_unsupported(
                f"{key}[{index}]",
                role.removesuffix(" preload") if role.endswith(" preload") else "",
                f"{key} may name no file: put a preload in the command",
            )


def _node_resolve(target: Path) -> list[Path]:
    """The files Node's CommonJS loader reads for ``target``: the file, the file with an extension, then a
    folder's package.json ``main`` (with that package.json) or its index file."""
    for candidate in (target.with_name(target.name + ext) for ext in _NODE_EXTENSIONS):
        if candidate.is_file():
            return [candidate]
    if not target.is_dir():
        return []
    manifest = target / "package.json"
    try:
        main = (
            json.loads(manifest.read_text()).get("main") if manifest.is_file() else None
        )
    except (ValueError, UnicodeError, AttributeError):
        main = None
    if isinstance(main, str) and main:
        main_path = Path(os.path.normpath(target / main))
        for candidate in (
            *(main_path.with_name(main_path.name + ext) for ext in _NODE_EXTENSIONS),
            *(main_path / f"index{ext}" for ext in _NODE_EXTENSIONS[1:]),
        ):
            if candidate.is_file():
                return [manifest, candidate]
    for candidate in (target / f"index{ext}" for ext in _NODE_EXTENSIONS[1:]):
        if candidate.is_file():
            return [*([manifest] if manifest.is_file() else []), candidate]
    return []


def _node_startup_files(root: Path, command: Sequence[str]) -> list[str]:
    """The files under ``root`` that Node loads to start ``command`` there. Admission and sealing both use it.

    v1 seals one npm package at the launch folder, so an operand that resolves outside it is refused. A
    missing file is not listed: Node reports it at start.
    """
    root, files = root.resolve(), []
    for index, role, value in _node_startup_operands(command):
        target = Path(os.path.normpath(root / value))
        found = [] if value.startswith("file:") else _node_resolve(target)
        if value.startswith("file:") or not all(
            path.is_relative_to(root) and path.resolve().is_relative_to(root)
            for path in (target, *found)
        ):
            raise BundleAuthorError(
                f"runtime_node_entrypoint_outside_workdir: argv[{index}] ({role}) is outside "
                "runtime.workdir; v1 runs one npm package, so its entry script and preloads must be inside it"
            )
        files.extend(path.relative_to(root).as_posix() for path in found)
    return files


def _is_valid_node_bin(token: str) -> bool:
    return (
        bool(_NODE_BIN_NAME.fullmatch(token))
        and token not in _NODE_BIN_DENYLIST
        and not token.startswith("python")
    )


def _node_local_bin_argv(command: Sequence[str]) -> list[str]:
    """Pin local package binaries to ./node_modules/.bin/<bin> so nothing resolves from system PATH."""
    return [f"{NODE_BIN_PREFIX}{command[0]}", *command[1:]]


def _node_script_run_argv(
    manager: str, script: str, rest: Sequence[str], *, yarn_berry: bool
) -> list[str]:
    yarn_env: tuple[str, ...] = ()
    if manager == "yarn":
        yarn_env = (
            ("YARN_IGNORE_PATH=1", "YARN_NODE_LINKER=node-modules")
            if yarn_berry
            else ("YARN_IGNORE_PATH=1",)
        )
    return [
        *_COREPACK_ENV,
        "COREPACK_ENABLE_NETWORK=0",
        *yarn_env,
        "corepack",
        manager,
        "run",
        script,
        *rest,
    ]


def _is_admitted_node_run_command(
    command: Sequence[str], *, member_depth: int = 0
) -> bool:
    """Whether ``command`` is a rewritten script launcher, a workspace bin resolver, or a pinned ./node_modules/.bin binary."""
    if not command:
        return False
    if command[0].startswith(NODE_BIN_PREFIX) and _is_valid_node_bin(
        command[0].removeprefix(NODE_BIN_PREFIX)
    ):
        return True
    ws_len = len(_NODE_WORKSPACE_BIN)
    if member_depth > 0 and tuple(command[:ws_len]) == _NODE_WORKSPACE_BIN:
        expected_root = "/".join([".."] * member_depth)
        return (
            len(command) >= ws_len + 2
            and command[ws_len] == expected_root
            and _is_valid_node_bin(command[ws_len + 1])
        )
    prefix_len = len(_COREPACK_ENV)
    if tuple(command[:prefix_len]) != _COREPACK_ENV:
        return False
    index = prefix_len
    if index >= len(command) or command[index] != "COREPACK_ENABLE_NETWORK=0":
        return False
    index += 1
    while index < len(command) and command[index] in {
        "YARN_IGNORE_PATH=1",
        "YARN_NODE_LINKER=node-modules",
    }:
        index += 1
    return (
        index + 3 < len(command)
        and command[index] == "corepack"
        and command[index + 1] in {"npm", "pnpm", "yarn"}
        and command[index + 2] == "run"
        and bool(command[index + 3])
    )


_NODE_DEPENDENCY_SECTIONS = (
    "dependencies",
    "devDependencies",
    "optionalDependencies",
    "peerDependencies",
)


def node_preload_packages(command: Sequence[str]) -> list[str]:
    """The packages a ``node`` command preloads by name, such as ``tsx`` in ``node --import tsx``."""
    if not command or Path(command[0]).name.casefold() != "node":
        return []
    raw_values: list[str] = []
    try:
        operands = _node_operands(command)
    except BundleAuthorError:
        index = 1
        while index < len(command):
            token = command[index]
            if token == "--" or token == "-" or not token.startswith("-"):
                break
            name, joined, value = (
                token.partition("=") if token.startswith("--") else (token, "", "")
            )
            normalized = (
                "--" + name[2:].replace("_", "-") if name.startswith("--") else name
            )
            arity = _NODE_OPTIONS.get(normalized)
            if arity == "preload":
                if not joined:
                    if index + 1 >= len(command) or command[index + 1].startswith("-"):
                        index += 1
                        continue
                    index += 1
                    value = command[index]
                raw_values.append(value)
            elif (
                arity == "value" or normalized in {"--env-file", "--env-file-if-exists"}
            ) and not joined:
                index += 1
            index += 1
    else:
        raw_values = [
            value for _index, role, value in operands if role != "entry script"
        ]
    names = [
        value
        for value in raw_values
        if value
        and not _is_node_file_operand(value)
        and not value.startswith("#")
        and ":" not in value
    ]
    return list(
        dict.fromkeys(
            "/".join(name.split("/")[: 2 if name.startswith("@") else 1])
            for name in names
        )
    )


def _node_launches_ts_node(command: Sequence[str], manifest: Mapping[str, Any]) -> bool:
    """Whether ``command``, or the package.json script it runs, starts through ts-node."""
    script, scripts = _node_script_launch_name(command), manifest.get("scripts")
    bodies = (
        [scripts.get(f"{prefix}{script}") for prefix in ("pre", "")]
        if script and isinstance(scripts, dict)
        else []
    )
    launch = " ".join([*command, *(body for body in bodies if isinstance(body, str))])
    return (
        re.search(
            r"(?<![\w-])ts-node(?:-(?:esm|dev|transpile-only|script))?(?![\w-])",
            launch,
        )
        is not None
    )


def _manifest_uses_workspace_protocol(manifest: dict[str, Any]) -> bool:
    """Whether ``manifest`` declares any pnpm/yarn ``workspace:`` dependency specifier."""
    for section in _NODE_DEPENDENCY_SECTIONS:
        mapping = manifest.get(section)
        if not isinstance(mapping, dict):
            continue
        for raw_spec in mapping.values():
            if isinstance(raw_spec, str) and raw_spec.strip().startswith("workspace:"):
                return True
    return False


def _node_run_command(
    command: list[str],
    manager: str,
    manifest: dict[str, Any],
    *,
    yarn_berry: bool,
    unlocked: bool = False,
) -> list[str]:
    """Validate and normalize a Node process command.

    - ``node ...`` stays as-is (caller checks ``_node_startup_files``).
    - ``npm|pnpm|yarn`` script launchers normalize to a fixed Corepack ``run`` argv with network disabled.
    - ``npx`` / ``<pm> exec`` / bare local bins normalize to ``["./node_modules/.bin/<bin>", *args]`` so
      only lockfile-installed binaries can run and nothing falls through to system PATH or downloads on miss.
    """
    hint = "expected node argv, a package.json script (npm/pnpm/yarn run|start), or a local package bin"
    if not command:
        raise BundleAuthorError(f"runtime_node_command_required: {hint}")
    head = command[0]
    if head == "node":
        return command

    scripts = manifest.get("scripts")
    scripts_map = scripts if isinstance(scripts, dict) else {}

    if head in {"npm", "pnpm", "yarn"}:
        if len(command) < 2:
            raise BundleAuthorError(f"runtime_node_command_required: {hint}")
        sub = command[1]
        if sub.startswith("-"):
            raise BundleAuthorError(
                f"runtime_node_command_required: options before the subcommand ({sub}) are not supported"
            )
        if sub == "dlx":
            raise BundleAuthorError(
                "runtime_node_command_required: dlx downloads packages at run time; install it as a dependency"
            )
        if head != manager:
            if unlocked and head in {"pnpm", "yarn"}:
                expected_lock = "pnpm-lock.yaml" if head == "pnpm" else "yarn.lock"
                raise BundleAuthorError(
                    f"runtime_node_lock_required: command uses {head}, so commit {expected_lock} "
                    "(only npm installs without a lockfile)"
                )
            raise BundleAuthorError(
                f"runtime_node_launcher_mismatch: package uses {manager}, not {head}"
            )
        if sub == "exec":
            rest = command[2:]
            if rest[:1] == ["--"]:
                rest = rest[1:]
            if not rest or rest[0].startswith("-") or not _is_valid_node_bin(rest[0]):
                raise BundleAuthorError(f"runtime_node_command_required: {hint}")
            return _node_local_bin_argv(rest)
        if sub == "start":
            script = "start"
            rest = command[2:]
        elif sub in {"run", "run-script"}:
            if len(command) < 3 or command[2].startswith("-"):
                raise BundleAuthorError(f"runtime_node_command_required: {hint}")
            script = command[2]
            rest = command[3:]
        elif head in {"pnpm", "yarn"}:
            script = sub
            rest = command[2:]
        else:
            raise BundleAuthorError(f"runtime_node_command_required: {hint}")
        if script not in scripts_map or not isinstance(scripts_map.get(script), str):
            raise BundleAuthorError(
                f"runtime_node_script_missing: script {script!r} is not defined in package.json"
            )
        if head == "npm" and rest and rest[0] != "--":
            raise BundleAuthorError(
                "runtime_node_command_required: pass extra npm script arguments after '--'"
            )
        return _node_script_run_argv(manager, script, rest, yarn_berry=yarn_berry)

    if head == "npx":
        rest = command[1:]
        if not rest or rest[0].startswith("-") or not _is_valid_node_bin(rest[0]):
            raise BundleAuthorError(
                "runtime_node_command_required: npx only runs an installed local binary without flags or package specs"
            )
        return _node_local_bin_argv(rest)

    if head.startswith(NODE_BIN_PREFIX) and _is_valid_node_bin(
        head.removeprefix(NODE_BIN_PREFIX)
    ):
        return list(command)

    # node_modules/.bin is populated during the install build step (lockfiles do not carry full bin
    # maps), so bare lowercase names are pinned strictly to ./node_modules/.bin/<name>: they can
    # never resolve a system PATH binary, and a mistyped or absent binary fails at spawn.
    if _is_valid_node_bin(head):
        return _node_local_bin_argv(command)

    raise BundleAuthorError(f"runtime_node_command_required: {hint}")


def _load_node_yaml_mapping(path: Path) -> dict[str, Any]:
    """Parse a repository Node YAML config (.yarnrc.yml / pnpm-workspace.yaml) as a YAML mapping."""
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise BundleAuthorError("runtime_node_manifest_invalid") from exc
    if len(raw) > _LARGEST_RUNTIME_MANIFEST:
        raise BundleAuthorError("runtime_node_manifest_invalid")
    try:
        text = raw.decode("utf-8").lstrip("\ufeff")
        data = bounded_yaml_load(text)
    except (UnicodeError, ValueError, yaml.YAMLError) as exc:
        raise BundleAuthorError("runtime_node_manifest_invalid") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise BundleAuthorError("runtime_node_manifest_invalid")
    return data


def _check_yarnrc_plugins(root: Path, source: Path) -> None:
    """Reject .yarnrc.yml plugins/injectEnvironmentFiles, .env.yarn, or symlinks in launch folder or parents."""
    for folder in (root, *root.parents):
        if not folder.is_relative_to(source):
            break
        yarnrc = folder / ".yarnrc.yml"
        if yarnrc.exists() or yarnrc.is_symlink():
            if yarnrc.is_symlink() or not yarnrc.resolve().is_relative_to(source):
                raise BundleAuthorError("runtime_node_manifest_unsafe")
            if yarnrc.is_file():
                doc = _load_node_yaml_mapping(yarnrc)
                if "plugins" in doc:
                    raise BundleAuthorError(
                        "runtime_node_yarn_plugins_unsupported: .yarnrc.yml plugins execute code at install time"
                    )
                if (
                    "injectEnvironmentFiles" in doc
                    and doc.get("injectEnvironmentFiles") != []
                ):
                    raise BundleAuthorError(
                        "runtime_node_yarn_env_files_unsupported: .yarnrc.yml injectEnvironmentFiles injects unchecked environment variables"
                    )
        env_yarn = folder / ".env.yarn"
        if env_yarn.exists() or env_yarn.is_symlink():
            if env_yarn.is_symlink() or not env_yarn.resolve().is_relative_to(source):
                raise BundleAuthorError("runtime_node_manifest_unsafe")
            raise BundleAuthorError(
                "runtime_node_yarn_env_files_unsupported: .env.yarn injects unchecked environment variables into Yarn"
            )


def _check_pnpm_node_version(
    root: Path,
    source: Path,
    ws_manifest: dict[str, Any],
    member_manifest: dict[str, Any],
    ws_doc: dict[str, Any] | None,
) -> None:
    """Reject pnpm Node-version switching (.npmrc use-node-version, pnpm-workspace.yaml useNodeVersion, package.json executionEnv.nodeVersion)."""
    err = (
        "runtime_node_pnpm_node_version_unsupported: pnpm Node version switching is not supported; "
        "native Node runs on the image's Node 22"
    )
    if ws_doc is not None:
        for key in ("useNodeVersion", "use-node-version"):
            val = ws_doc.get(key)
            if val not in (None, False, "") and str(val).strip():
                raise BundleAuthorError(err)
        exec_env = ws_doc.get("executionEnv")
        if isinstance(exec_env, dict):
            node_ver = exec_env.get("nodeVersion")
            if node_ver not in (None, False, "") and str(node_ver).strip():
                raise BundleAuthorError(err)
    for manifest in (ws_manifest, member_manifest):
        for container in (manifest, manifest.get("pnpm")):
            if not isinstance(container, dict):
                continue
            exec_env = container.get("executionEnv")
            if isinstance(exec_env, dict):
                node_ver = exec_env.get("nodeVersion")
                if node_ver not in (None, False, "") and str(node_ver).strip():
                    raise BundleAuthorError(err)
    for folder in (root, *root.parents):
        if not folder.is_relative_to(source):
            break
        npmrc = folder / ".npmrc"
        if npmrc.exists() or npmrc.is_symlink():
            if npmrc.is_symlink() or not npmrc.resolve().is_relative_to(source):
                raise BundleAuthorError("runtime_node_manifest_unsafe")
            if npmrc.is_file():
                try:
                    raw = npmrc.read_bytes()
                except OSError as exc:
                    raise BundleAuthorError("runtime_node_manifest_invalid") from exc
                if len(raw) > _LARGEST_RUNTIME_MANIFEST:
                    raise BundleAuthorError("runtime_node_manifest_invalid")
                try:
                    text = raw.decode("utf-8").lstrip("\ufeff")
                except UnicodeError as exc:
                    raise BundleAuthorError("runtime_node_manifest_invalid") from exc
                for line in text.splitlines():
                    stripped = line.strip()
                    if (
                        not stripped
                        or stripped.startswith(("#", ";"))
                        or "=" not in stripped
                    ):
                        continue
                    key, val = stripped.split("=", 1)
                    if key.strip().lower() in {
                        "use-node-version",
                        "usenodeversion",
                    } and val.strip().strip("\"'"):
                        raise BundleAuthorError(err)


def _yarn_lock_is_berry(lock_path: Path) -> bool:
    try:
        head = lock_path.read_text(encoding="utf-8", errors="replace")[:4096]
    except OSError as exc:
        raise BundleAuthorError("runtime_node_manifest_invalid") from exc
    if "# yarn lockfile v1" in head:
        return False
    return "__metadata:" in head


def _node_workspace_root(
    source: Path, member: Path, member_manifest: dict[str, Any]
) -> tuple[Path, dict[str, Any], dict[str, Any] | None, bool]:
    """Resolve the owning workspace root for ``member``, or ``member`` itself for a single package.

    Returns ``(ws_root, ws_manifest, ws_pnpm_yaml_doc, is_workspace)``.
    Refuses nested workspaces, nested lockfiles, and parent-owned layouts outside the workspace.
    """
    candidates: list[tuple[Path, dict[str, Any] | None, dict[str, Any] | None]] = []
    for folder in (member, *member.parents):
        if not folder.is_relative_to(source):
            break
        pkg_path = folder / "package.json"
        pkg_doc: dict[str, Any] | None = None
        if folder == member:
            pkg_doc = member_manifest
        elif pkg_path.exists() or pkg_path.is_symlink():
            if pkg_path.is_symlink() or not pkg_path.resolve().is_relative_to(source):
                raise BundleAuthorError("runtime_node_manifest_unsafe")
            if pkg_path.is_file():
                pkg_doc = _node_manifest(pkg_path)

        pnpm_ws = folder / "pnpm-workspace.yaml"
        pnpm_doc: dict[str, Any] | None = None
        has_pnpm_packages = False
        if pnpm_ws.exists() or pnpm_ws.is_symlink():
            if pnpm_ws.is_symlink() or not pnpm_ws.resolve().is_relative_to(source):
                raise BundleAuthorError("runtime_node_manifest_unsafe")
            if pnpm_ws.is_file():
                pnpm_doc = _load_node_yaml_mapping(pnpm_ws)
                if "packages" in pnpm_doc:
                    raw_pkgs = pnpm_doc["packages"]
                    if not isinstance(raw_pkgs, list) or not all(
                        isinstance(item, str) for item in raw_pkgs
                    ):
                        raise BundleAuthorError("runtime_node_manifest_invalid")
                    has_pnpm_packages = True

        has_pkg_workspaces = pkg_doc is not None and "workspaces" in pkg_doc
        if has_pkg_workspaces or has_pnpm_packages:
            candidates.append((folder, pkg_doc, pnpm_doc))

    if len(candidates) > 1:
        raise BundleAuthorError(_NODE_LAYOUT_UNSUPPORTED)

    if len(candidates) == 1:
        ws_root, ws_pkg, ws_pnpm = candidates[0]
        # Check strictly between member (inclusive) and ws_root (exclusive): no nested lockfiles or workspace yamls.
        cur = member
        while cur != ws_root:
            if (cur / "pnpm-workspace.yaml").exists() or (
                cur / "pnpm-workspace.yaml"
            ).is_symlink():
                raise BundleAuthorError(_NODE_LAYOUT_UNSUPPORTED)
            if any(
                (cur / name).exists() or (cur / name).is_symlink()
                for name in _NODE_ALL_LOCKS
            ):
                raise BundleAuthorError(_NODE_LAYOUT_UNSUPPORTED)
            cur = cur.parent
        ws_manifest_path = ws_root / "package.json"
        if (
            ws_manifest_path.is_symlink()
            or not ws_manifest_path.resolve().is_relative_to(source)
        ):
            raise BundleAuthorError("runtime_node_manifest_unsafe")
        if ws_pkg is None:
            raise BundleAuthorError(
                "runtime_node_package_manager_missing: no package.json at the workspace root"
            )
        # Check strictly above ws_root up to source: no ancestor workspace config or parent-owned lockfile.
        ws_has_supported_lock = any(
            (ws_root / name).is_file() for name in _NODE_SUPPORTED_LOCK_MANAGERS
        )
        for parent in ws_root.parents:
            if not parent.is_relative_to(source):
                break
            if (
                (parent / "pnpm-workspace.yaml").exists()
                or (parent / "pnpm-workspace.yaml").is_symlink()
                or (
                    not ws_has_supported_lock
                    and any((parent / name).exists() for name in _NODE_PARENT_LOCKS)
                )
            ):
                raise BundleAuthorError(_NODE_LAYOUT_UNSUPPORTED)
            if (parent / "package.json").is_file() and "workspaces" in _node_manifest(
                parent / "package.json"
            ):
                raise BundleAuthorError(_NODE_LAYOUT_UNSUPPORTED)
        return ws_root, ws_pkg, ws_pnpm, True

    # Single package: keep parent-layout refusals above member.
    has_supported_lock = any(
        (member / name).is_file() for name in _NODE_SUPPORTED_LOCK_MANAGERS
    )
    for parent in member.parents:
        if not parent.is_relative_to(source):
            break
        if (
            (parent / "pnpm-workspace.yaml").exists()
            or (parent / "pnpm-workspace.yaml").is_symlink()
            or (
                not has_supported_lock
                and any((parent / name).exists() for name in _NODE_PARENT_LOCKS)
            )
        ):
            raise BundleAuthorError(_NODE_LAYOUT_UNSUPPORTED)
        if (parent / "package.json").is_file() and "workspaces" in _node_manifest(
            parent / "package.json"
        ):
            raise BundleAuthorError(_NODE_LAYOUT_UNSUPPORTED)
    return member, member_manifest, None, False


def _reject_node_workdir_symlinks(root: Path, configured_workdir: str) -> None:
    """Refuse symlinks, '..' segments, or absolute paths in a Node workdir before _runtime_component resolves it."""
    configured = configured_workdir.strip()
    if configured in {"", ".", "/"}:
        return
    path = Path(configured)
    if path.is_absolute():
        raise BundleAuthorError(f"runtime_workdir_invalid: {configured_workdir}")
    current = root
    for part in path.parts:
        if part in {"", "."}:
            continue
        if part == "..":
            raise BundleAuthorError(f"runtime_workdir_invalid: {configured_workdir}")
        current = current / part
        if current.is_symlink():
            raise BundleAuthorError("runtime_node_manifest_unsafe")


def _node_script_launch_name(command: Sequence[str]) -> str | None:
    """Extract the package.json script name from a package-manager launch command."""
    if len(command) < 2 or command[0] not in {"npm", "pnpm", "yarn"}:
        return None
    head, sub = command[0], command[1]
    if sub.startswith("-") or sub in {"exec", "dlx"}:
        return None
    if sub == "start":
        return "start"
    if sub in {"run", "run-script"}:
        return (
            command[2]
            if len(command) >= 3 and not command[2].startswith("-")
            else None
        )
    if head in {"pnpm", "yarn"}:
        return sub
    return None


def _node_folder_main_target(
    target: Path,
    member_resolved: Path,
    member_manifest: dict[str, Any],
) -> Path | None:
    """Resolve a directory's ``package.json`` ``main`` entry inside ``member_resolved``."""
    if target == member_resolved:
        pkg_doc: Any = member_manifest
    else:
        pkg_path = target / "package.json"
        if (
            pkg_path.is_symlink()
            or not pkg_path.is_file()
            or not pkg_path.resolve().is_relative_to(member_resolved)
        ):
            return None
        try:
            pkg_doc = json.loads(pkg_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeError):
            return None
    if not isinstance(pkg_doc, dict):
        return None
    main = pkg_doc.get("main")
    if not isinstance(main, str) or not main.strip():
        return None
    main_path = Path(os.path.normpath(target / main.strip()))
    if not main_path.is_relative_to(member_resolved):
        return None
    return main_path


def _node_missing_startup_targets(
    member: Path,
    command: Sequence[str],
    run_command: Sequence[str],
    manifest: dict[str, Any],
) -> list[str]:
    """Return missing in-package Node startup targets referenced by ``command``."""
    scripts = manifest.get("scripts")
    script_name = _node_script_launch_name(command)
    if script_name and isinstance(scripts, dict):
        pre_hook = scripts.get(f"pre{script_name}")
        if isinstance(pre_hook, str) and pre_hook.strip():
            # Package-manager launches with a pre<script> hook (e.g. prestart)
            # already run their own build step at launch; preserve dev behaviour.
            return []

    node_argv: Sequence[str] | None = None
    if run_command[:1] == ["node"]:
        node_argv = run_command
    else:
        raw_script = (
            scripts.get(script_name)
            if script_name and isinstance(scripts, dict)
            else None
        )
        if isinstance(raw_script, str) and raw_script.strip():
            try:
                tokens = shlex.split(raw_script)
            except ValueError:
                tokens = []
            if tokens[:1] == ["node"]:
                node_argv = tokens
    if not node_argv:
        return []
    try:
        operands = _node_startup_operands(node_argv)
    except BundleAuthorError:
        return []
    member_resolved = member.resolve()
    missing: list[str] = []
    for _index, _role, value in operands:
        if value.startswith("file:"):
            continue
        target = Path(os.path.normpath(member_resolved / value))
        if not target.is_relative_to(member_resolved):
            continue
        if "node_modules" in target.relative_to(member_resolved).parts:
            continue
        if not _node_resolve(target):
            probe_target = target
            if target.is_dir():
                main_target = _node_folder_main_target(
                    target, member_resolved, manifest
                )
                if main_target is not None:
                    probe_target = main_target
            rel = probe_target.relative_to(member_resolved).as_posix()
            if rel not in missing:
                missing.append(rel)
    return missing


_NODE_LTS_MAJORS: dict[str, int] = {
    "erbium": 12,
    "fermium": 14,
    "gallium": 16,
    "hydrogen": 18,
    "iron": 20,
    "jod": 22,
    "krypton": 24,
}
_NODE_COMPARATOR_RE = re.compile(
    r"^(>=|<=|>|<|=|\^|~)?v?(\d+)(?:\.(\d+|x|X|\*))?(?:\.(\d+|x|X|\*))?(?:[-+][0-9A-Za-z.-]+)?$"
)
_NODE_HYPHEN_RE = re.compile(r"^(.+?)\s+-\s+(.+)$")


def _parse_node_version_parts(token: str) -> tuple[int, int | None, int | None] | None:
    match = _NODE_COMPARATOR_RE.fullmatch(token.strip())
    if not match or match.group(1):
        return None
    major = int(match.group(2))
    minor_raw = match.group(3)
    patch_raw = match.group(4)
    minor = int(minor_raw) if minor_raw is not None and minor_raw.isdigit() else None
    patch = int(patch_raw) if patch_raw is not None and patch_raw.isdigit() else None
    return major, minor, patch


def _node_comparator_matches(token: str, candidate: int) -> bool | None:
    """Return True/False whether ``candidate`` major satisfies comparator ``token``, or None if unparseable."""
    if token in {"*", "x", "X"}:
        return True
    match = _NODE_COMPARATOR_RE.fullmatch(token)
    if not match:
        return None
    op = match.group(1) or ""
    major = int(match.group(2))
    minor_raw = match.group(3)
    patch_raw = match.group(4)
    minor = int(minor_raw) if minor_raw is not None and minor_raw.isdigit() else None
    patch = int(patch_raw) if patch_raw is not None and patch_raw.isdigit() else None
    if op in {"", "=", "^", "~"}:
        return candidate == major
    if op == ">=":
        return candidate >= major
    if op == ">":
        return candidate > major if minor is None else candidate >= major
    if op == "<=":
        return candidate <= major
    if op == "<":
        if (minor is None or minor == 0) and (patch is None or patch == 0):
            return candidate < major
        return candidate <= major
    return None


def _node_branch_matches(branch: str, candidate: int) -> bool | None:
    hyphen = _NODE_HYPHEN_RE.fullmatch(branch)
    if hyphen:
        low = _parse_node_version_parts(hyphen.group(1))
        high = _parse_node_version_parts(hyphen.group(2))
        if low is None or high is None:
            return None
        return low[0] <= candidate <= high[0]
    normalized = re.sub(r"([<>]=?|=|\^|~)\s+", r"\1", branch)
    tokens = normalized.split()
    if not tokens:
        return None
    for token in tokens:
        matched = _node_comparator_matches(token, candidate)
        if matched is None:
            return None
        if not matched:
            return False
    return True


def _match_node_major_range(spec: str, shipped_majors: Sequence[int]) -> int | None:
    """Select the highest shipped Node major satisfying ``spec``, or None when unsatisfiable.

    Raises ``ValueError`` if ``spec`` cannot be parsed.
    """
    cleaned = spec.split("#", 1)[0].strip()
    if not cleaned:
        raise ValueError("empty")
    lowered = cleaned.lower()
    if lowered in {"lts/*", "lts", "node", "stable"}:
        return max(shipped_majors) if shipped_majors else None
    if lowered.startswith("lts/"):
        codename = lowered.removeprefix("lts/").strip()
        if codename in _NODE_LTS_MAJORS:
            target = _NODE_LTS_MAJORS[codename]
            return target if target in shipped_majors else None
        raise ValueError("unknown_lts_alias")

    branches = [part.strip() for part in cleaned.split("||")]
    branches = [part for part in branches if part]
    if not branches:
        raise ValueError("empty")
    any_parseable = False
    matching: list[int] = []
    for candidate in shipped_majors:
        candidate_ok = False
        for branch in branches:
            result = _node_branch_matches(branch, candidate)
            if result is not None:
                any_parseable = True
                if result:
                    candidate_ok = True
        if candidate_ok:
            matching.append(candidate)
    if not any_parseable:
        raise ValueError("unparseable")
    return max(matching) if matching else None


def _read_nvmrc(folder: Path, source: Path) -> str | None:
    nvmrc = folder / ".nvmrc"
    if nvmrc.is_symlink():
        raise BundleAuthorError("runtime_node_manifest_unsafe")
    if not nvmrc.is_file():
        return None
    if not nvmrc.resolve().is_relative_to(source):
        raise BundleAuthorError("runtime_node_manifest_unsafe")
    try:
        raw = nvmrc.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return None
    for line in raw.splitlines():
        cleaned = line.split("#", 1)[0].strip()
        if cleaned:
            return cleaned
    return None


def _declared_node_version_spec(
    source: Path,
    ws_root: Path,
    member: Path,
    ws_manifest: Mapping[str, Any],
    member_manifest: Mapping[str, Any],
) -> tuple[str, str] | None:
    """Return ``(spec, source_label)`` from ``engines.node`` or ``.nvmrc``, or None if undeclared."""
    for manifest, label in (
        (member_manifest, "package.json engines.node"),
        *(([(ws_manifest, "workspace package.json engines.node")]) if member != ws_root else []),
    ):
        engines = manifest.get("engines")
        if isinstance(engines, Mapping):
            raw_node = engines.get("node")
            if isinstance(raw_node, str) and raw_node.strip():
                return raw_node.strip(), label
    for folder, label in (
        (member, ".nvmrc"),
        *(([(ws_root, "workspace .nvmrc")]) if member != ws_root else []),
    ):
        nvmrc_spec = _read_nvmrc(folder, source)
        if nvmrc_spec:
            return nvmrc_spec, label
    return None


def _select_node_major(
    source: Path,
    ws_root: Path,
    member: Path,
    ws_manifest: Mapping[str, Any],
    member_manifest: Mapping[str, Any],
) -> str | None:
    """Resolve declared ``engines.node`` / ``.nvmrc`` against shipped Node majors from the catalog."""
    declared = _declared_node_version_spec(
        source, ws_root, member, ws_manifest, member_manifest
    )
    if declared is None:
        return None
    spec, source_label = declared
    from .hosted_snapshot_catalog import supported_runtime_versions

    _, catalog_node_versions = supported_runtime_versions()
    shipped_majors = sorted(
        int(v) for v in catalog_node_versions if str(v).isdigit()
    )
    try:
        selected = _match_node_major_range(spec, shipped_majors)
    except ValueError as exc:
        raise BundleAuthorError(
            f"runtime_node_version_unsupported: declared Node version {spec!r} "
            f"(from {source_label}) could not be parsed; hosted image ships Node "
            f"{', '.join(str(m) for m in shipped_majors)}",
            reason="runtime_unsupported",
        ) from exc
    if selected is None:
        raise BundleAuthorError(
            f"runtime_node_version_unsupported: declared Node version {spec!r} "
            f"(from {source_label}) is not satisfied by the hosted image "
            f"(ships Node {', '.join(str(m) for m in shipped_majors)})",
            reason="runtime_unsupported",
        )
    return str(selected)


def _plan_node_process(source: Path, **kwargs: Any) -> SourceProcess:
    """Native Node: single package or listed npm/pnpm/yarn workspace member installed from its root lockfile or unlocked npm manifest."""
    command = list(kwargs.get("run_override") or [])
    if (
        kwargs.get("extras")
        or kwargs.get("requirements_files")
        or kwargs.get("livekit_download")
    ):
        raise BundleAuthorError("runtime_node_python_options_invalid")
    source, member = source.resolve(), kwargs["root"].resolve()
    manifest_info = _check_js_manifest(
        source, member, "node", control=bool(kwargs.get("control", False))
    )
    assert isinstance(manifest_info, _NodePackageManifest)
    member_manifest_path = manifest_info.member_manifest_path
    member_manifest = manifest_info.member_manifest
    ws_root = manifest_info.ws_root
    ws_manifest_path = manifest_info.ws_manifest_path
    ws_manifest = manifest_info.ws_manifest
    ws_pnpm_doc = manifest_info.ws_pnpm_doc
    is_workspace = manifest_info.is_workspace
    pinned = manifest_info.pinned
    lock_name = manifest_info.lock_name
    lock_manager = manifest_info.lock_manager
    lock_path = manifest_info.lock_path
    yarn_berry = manifest_info.yarn_berry
    pnpm_ws = ws_root / "pnpm-workspace.yaml"

    # Validate pnpm-workspace.yaml and ensure workspace declaration matches the active package manager.
    if pnpm_ws.exists() or pnpm_ws.is_symlink():
        if lock_manager != "pnpm":
            raise BundleAuthorError(_NODE_LAYOUT_UNSUPPORTED)
        if pnpm_ws.is_symlink() or not pnpm_ws.resolve().is_relative_to(source):
            raise BundleAuthorError("runtime_node_manifest_unsafe")
        ws_doc = (
            ws_pnpm_doc if ws_pnpm_doc is not None else _load_node_yaml_mapping(pnpm_ws)
        )
        if "configDependencies" in ws_doc:
            raise BundleAuthorError(
                "runtime_node_pnpm_config_dependencies_unsupported: pnpm configDependencies can run install-time code"
            )
    else:
        ws_doc = None

    if is_workspace:
        ws_spec = _workspace_member_spec(
            ws_root,
            member,
            ws_manifest,
            ws_doc,
            lock_manager=lock_manager,
        )
        if ws_spec is None:
            raise BundleAuthorError(_NODE_LAYOUT_UNSUPPORTED)

    if lock_name is None:
        manifests_to_check = [ws_manifest]
        if member != ws_root:
            manifests_to_check.append(member_manifest)
        if is_workspace:
            _, discovered = discover_node_workspace_packages(
                source, ws_root, ws_spec, load_manifest=_node_manifest
            )
            manifests_to_check.extend(
                pkg_manifest for _, pkg_manifest in discovered.values()
            )
        if any(_manifest_uses_workspace_protocol(doc) for doc in manifests_to_check):
            raise BundleAuthorError(
                "runtime_node_lock_required: workspace: protocol is not supported by npm; "
                "commit pnpm-lock.yaml or yarn.lock"
            )

    if lock_manager == "yarn":
        _check_yarnrc_plugins(member, source)
    elif lock_manager == "pnpm":
        _check_pnpm_node_version(member, source, ws_manifest, member_manifest, ws_doc)

    manifest_paths = [ws_manifest_path, member_manifest_path]
    if lock_path is not None:
        manifest_paths.append(lock_path)
    for path in manifest_paths:
        if path.is_symlink() or not path.resolve().is_relative_to(source):
            raise BundleAuthorError("runtime_node_manifest_unsafe")

    selected_node_major = _select_node_major(
        source, ws_root, member, ws_manifest, member_manifest
    )

    node_lockfile = kwargs.get("node_lockfile")
    ignore_npm_lockfile = (
        lock_manager == "npm"
        and lock_path is not None
        and node_lockfile == "ignore_and_resolve"
    )
    from .node_native_addons import NodeNativeAddonError, ensure_no_node_native_addons

    try:
        ensure_no_node_native_addons(
            [ws_manifest, member_manifest],
            lock_path=None if ignore_npm_lockfile else lock_path,
            lock_manager=lock_manager,
            source=source,
            member_rel=member.relative_to(ws_root).as_posix(),
        )
    except NodeNativeAddonError as exc:
        raise BundleAuthorError(str(exc)) from exc
    run_command = _node_run_command(
        command,
        lock_manager,
        member_manifest,
        yarn_berry=yarn_berry,
        unlocked=(lock_name is None or ignore_npm_lockfile) and not pinned,
    )
    if run_command[:1] == ["node"]:
        _node_startup_files(member, run_command)
    elif (
        member != ws_root
        and run_command
        and run_command[0].startswith(NODE_BIN_PREFIX)
    ):
        member_depth = len(member.relative_to(ws_root).parts)
        bin_name = run_command[0].removeprefix(NODE_BIN_PREFIX)
        run_command = [
            *_NODE_WORKSPACE_BIN,
            "/".join([".."] * member_depth),
            bin_name,
            *run_command[1:],
        ]

    if lock_manager == "npm":
        if lock_path is not None and not ignore_npm_lockfile:
            install_cmd = list(_NPM_INSTALL if pinned else _NPM_INSTALL_UNPINNED)
        else:
            install_cmd = list(
                _NPM_INSTALL_PINNED_UNLOCKED if pinned else _NPM_INSTALL_UNLOCKED
            )
    elif lock_manager == "pnpm":
        install_cmd = list(_PNPM_INSTALL)
    else:
        install_cmd = list(_YARN_BERRY_INSTALL if yarn_berry else _YARN1_INSTALL)

    node_env = dict(kwargs.get("environment") or {})
    if command and Path(command[0]).name == "npx":
        node_env.setdefault("npm_config_offline", "true")
    if _node_launches_ts_node(command, member_manifest):
        node_env.setdefault("TS_NODE_LOG_ERROR", "1")
    if lock_manager == "pnpm":
        node_env.setdefault("npm_config_manage_package_manager_versions", "false")
        node_env.setdefault("pnpm_config_manage_package_manager_versions", "false")
        node_env.setdefault("pnpm_config_verify_deps_before_run", "false")
        node_env.setdefault("npm_config_verify_deps_before_run", "false")
        node_env.setdefault("COREPACK_ENABLE_STRICT", "0")
        node_env.setdefault("COREPACK_ENABLE_DOWNLOAD_PROMPT", "0")
    workspace_build_steps: list[list[str]] = []
    workspace_required_files: list[str] = []
    if is_workspace:
        try:
            workspace_build_steps, workspace_required_files = (
                plan_node_workspace_compile(
                    source,
                    ws_root,
                    ws_manifest,
                    ws_spec,
                    member,
                    member_manifest,
                    load_manifest=_node_manifest,
                    source_process_wrapper=_SOURCE_PROCESS_WRAPPER,
                    node_workspace_bin=_NODE_WORKSPACE_BIN,
                )
            )
        except NodeWorkspaceCompileError as exc:
            raise BundleAuthorError(str(exc)) from exc
    else:
        missing_targets = _node_missing_startup_targets(
            member, command, run_command, member_manifest
        )
        scripts = member_manifest.get("scripts")
        raw_build = scripts.get("build") if isinstance(scripts, dict) else None
        if missing_targets and isinstance(raw_build, str) and raw_build.strip():
            try:
                workspace_build_steps, workspace_required_files = (
                    plan_node_package_compile(
                        member,
                        member_manifest,
                        missing_targets,
                        node_workspace_bin=_NODE_WORKSPACE_BIN,
                    )
                )
            except NodeWorkspaceCompileError as exc:
                raise BundleAuthorError(str(exc)) from exc

    process = _python_process(
        name=kwargs["name"],
        working_directory=ws_root.relative_to(source).as_posix(),
        entry=None,
        control=kwargs["control"],
        needs_secrets=kwargs["needs_secrets"],
        port=kwargs.get("port"),
        environment=node_env,
        depends_on=kwargs.get("depends_on"),
    )
    return process.model_copy(
        update={
            "build_commands": [
                ["python3", "-I", "-c", _NODE_TOOLCHAIN_PROBE],
                install_cmd,
                *workspace_build_steps,
            ],
            "run_command": run_command,
            "node_version": selected_node_major,
            "source_component": member.relative_to(ws_root).as_posix(),
            "workspace_required_files": tuple(workspace_required_files),
        }
    )


def _plan_source_process(
    source: Path, *, language: str = "", **kwargs: Any
) -> SourceProcess:
    root = kwargs["root"]
    command = kwargs.get("run_override") or []
    if _is_node(language, command):
        node_kwargs = {
            k: v
            for k, v in kwargs.items()
            if k not in {"python_version_override", "python_extras_override"}
        }
        return _plan_node_process(source, **node_kwargs)
    is_bun = language.lower() == "bun" or (
        not language and command and command[0] == "bun"
    )
    if not is_bun:
        python_kwargs = {k: v for k, v in kwargs.items() if k != "node_lockfile"}
        return _plan_python(source, language=language, **python_kwargs)
    if not command or command[0] != "bun":
        raise BundleAuthorError("runtime_bun_command_required: expected bun argv")
    if (
        kwargs.get("extras")
        or kwargs.get("requirements_files")
        or kwargs.get("livekit_download")
    ):
        raise BundleAuthorError("runtime_bun_python_options_invalid")
    source, root = source.resolve(), root.resolve()
    bun_info = _check_js_manifest(
        source,
        root,
        "bun",
        expected_bun_version=str(kwargs.get("version") or ""),
        control=bool(kwargs.get("control", False)),
    )
    assert isinstance(bun_info, _BunPackageManifest)
    package_root = bun_info.package_root
    version = bun_info.version
    child = root.relative_to(package_root).as_posix()
    run = (
        command
        if child == "."
        else [
            "sh",
            "-c",
            'cd "./$1" && shift && exec "$@"',
            "alk-source-process",
            child,
            *command,
        ]
    )
    verify = (
        "import shutil,subprocess,sys; "
        "binary=shutil.which('bun'); "
        "binary or sys.exit('runtime_bun_toolchain_missing: provision pinned Bun in the certified image'); "
        "actual=subprocess.check_output([binary,'--version'],text=True).strip(); "
        "print('Bun toolchain '+actual,flush=True); "
        "actual==sys.argv[1] or sys.exit('runtime_bun_toolchain_version_mismatch: '+actual)"
    )
    process = _python_process(
        name=kwargs["name"],
        working_directory=package_root.relative_to(source).as_posix(),
        entry=None,
        control=kwargs["control"],
        needs_secrets=kwargs["needs_secrets"],
        port=kwargs.get("port"),
        environment=kwargs.get("environment"),
        depends_on=kwargs.get("depends_on"),
    )
    return process.model_copy(
        update={
            "build_commands": [
                ["python3", "-I", "-c", verify, version],
                ["bun", "install", "--frozen-lockfile"],
            ],
            "run_command": run,
            "source_component": child,
        }
    )


_UV_SYNC_LOCKED_PATTERNS: tuple[str, ...] = (
    "needs to be updated",
    "Unable to find lockfile",
)


def _uv_sync_retry_command(
    first: list[str],
    patterns: tuple[str, ...],
    then_lines: list[str],
    *,
    inline_first: bool = False,
) -> list[str]:
    """Run ``first``; on failure whose wrapped stderr matches ``patterns``, run ``then_lines``."""

    grep_cmd = shlex.join(
        ["grep", "-Fq", *(item for pattern in patterns for item in ("-e", pattern))]
    )
    run_first = shlex.join(first) if inline_first else '"$@"'
    body = "\n".join(f"  {line}" for line in then_lines)
    script = "\n".join(
        [
            "set -u",
            'log="$(mktemp)"',
            'rc="$(mktemp)"',
            'trap \'rm -f "$log" "$rc"\' EXIT',
            "set +e",
            f'{{ {run_first} 2>&1; echo $? >"$rc"; }} | tee "$log" >&2',
            'status="$(cat "$rc")"',
            'status="${status:-1}"',
            "set -e",
            'if [ "$status" -eq 0 ]; then exit 0; fi',
            f'if tr "\\n" " " < "$log" | tr -s " " | {grep_cmd}; then',
            '  rm -f "$log" "$rc"',
            "  trap - EXIT",
            body,
            "fi",
            'exit "$status"',
        ]
    )
    return ["sh", "-c", script] if inline_first else ["sh", "-c", script, "sh", *first]


def _uv_default_group_arguments(doc: dict[str, Any], uv_cfg: Any) -> list[str]:
    """Return ``--group <name>`` arguments for non-dev ``[tool.uv].default-groups``."""

    raw = uv_cfg.get("default-groups") if isinstance(uv_cfg, dict) else None
    if raw == "all":
        dep_groups = doc.get("dependency-groups")
        groups = list(dep_groups.keys()) if isinstance(dep_groups, dict) else []
    elif isinstance(raw, list):
        groups = raw
    else:
        groups = []
    return [
        arg
        for group in groups
        if isinstance(group, str)
        and group.strip()
        and not group.startswith("-")
        and group.strip().lower() != "dev"
        for arg in ("--group", group)
    ]


def _uv_sync_build_command(
    root: Path, python: str, *, extra_arguments: list[str] | None = None
) -> list[str]:
    """Install runtime dependencies while preserving valid source lockfiles.

    Submitted source is copied into a writable build tree before this runs. A valid lock remains
    mandatory and reproducible. If uv specifically reports that the repository's own lock is
    stale relative to ``pyproject.toml``, resolve only the runtime dependencies in that isolated
    copy; never mutate the submitted checkout and never reinterpret unrelated install failures as
    a stale lock. For unlocked non-workspace projects, if ``uv sync`` fails solely because
    universal lock resolution cannot satisfy *other* Python versions in ``requires-python``, fall
    back to installing for the selected interpreter into ``.venv``.
    """

    extras_args = list(extra_arguments or [])
    base = [
        "uv",
        "sync",
        "--no-cache",
        "--python",
        python,
        "--no-dev",
        *extras_args,
    ]
    if not (root / "uv.lock").is_file():
        doc = _pyproject_document(root / "pyproject.toml")
        tool = doc.get("tool")
        uv_cfg = tool.get("uv", {}) if isinstance(tool, dict) else {}
        if (isinstance(uv_cfg, dict) and "workspace" in uv_cfg) or any(
            arg == "--package"
            or arg.startswith("--package=")
            or arg == "--all-packages"
            for arg in extras_args
        ):
            return base
        uv_package = uv_cfg.get("package") if isinstance(uv_cfg, dict) else None
        is_package = (
            uv_package if isinstance(uv_package, bool) else ("build-system" in doc)
        )
        group_args = _uv_default_group_arguments(doc, uv_cfg)
        venv_cmd = shlex.join(
            ["uv", "venv", "--allow-existing", "--python", python, ".venv"]
        )
        pip_cmd = shlex.join(
            [
                "uv",
                "pip",
                "install",
                "--no-cache",
                "--python",
                ".venv/bin/python",
                "-r",
                "pyproject.toml",
                *extras_args,
                *group_args,
                *(["-e", "."] if is_package else []),
            ]
        )
        return _uv_sync_retry_command(
            base,
            (
                "the resolution failed for other Python versions",
                "includes Python versions that are not supported by your dependencies",
            ),
            [
                'echo "uv sync: universal Python resolution failed; retrying for the selected interpreter only" >&2',
                venv_cmd,
                f"exec {pip_cmd}",
            ],
        )
    return _uv_sync_retry_command(
        [*base, "--locked"],
        _UV_SYNC_LOCKED_PATTERNS,
        [f"exec {shlex.join(base)}"],
        inline_first=True,
    )


_UNBOUNDED_DOCKERFILE_MAX_BYTES = 1024 * 1024


def _read_regular_dockerfile(dockerfile: Path, *, root: Path) -> str | None:
    """Read a Dockerfile inside ``root``, following in-root symlinks and failing closed on escapes, loops, or oversized files."""
    if not dockerfile.exists() and not dockerfile.is_symlink():
        return None
    root_resolved = root.resolve()
    try:
        resolved = dockerfile.resolve()
    except (OSError, RuntimeError) as exc:
        raise BundleAuthorError(f"dockerfile_unread: {dockerfile}: {exc}") from exc
    if not resolved.is_relative_to(root_resolved):
        raise BundleAuthorError(f"dockerfile_escape: {dockerfile}")
    if not resolved.is_file():
        return None
    try:
        return _bounded_dockerfile(resolved, _UNBOUNDED_DOCKERFILE_MAX_BYTES)
    except DockerfileUnread as exc:
        raise BundleAuthorError(str(exc)) from exc


def _docker_python(root: Path, *, source_root: Path | None = None) -> str:
    dockerfile = root / "Dockerfile"
    candidate = "3.12"
    text = _read_regular_dockerfile(dockerfile, root=source_root or root)
    if text is not None:
        argument = re.search(
            r"(?mi)^ARG\s+PYTHON_VERSION\s*=\s*([0-9]+\.[0-9]+)\s*$", text
        )
        direct = re.search(
            r"(?mi)^FROM\s+(?:[^/\s]+/)*(?:uv:)?python([0-9]+\.[0-9]+)(?:[-:]|$)",
            text,
        ) or re.search(r"(?mi)^FROM\s+(?:[^/\s]+/)*python:([0-9]+\.[0-9]+)", text)
        if argument:
            candidate = argument.group(1)
        elif direct:
            candidate = direct.group(1)

    doc = {} if tomllib is None else _pyproject_document(root / "pyproject.toml")
    project_table = doc.get("project")
    requires = (
        str(project_table.get("requires-python") or "").strip()
        if isinstance(project_table, dict)
        else ""
    )
    try:
        specifier = SpecifierSet(requires)
    except InvalidSpecifier:
        specifier = SpecifierSet("")
    environments, supported = _uv_environment_filter(doc)

    def admitted(version: str) -> bool:
        return _minor_in_specifier(version, specifier) and supported(version)

    if not (candidate in _NATIVE_PYTHONS and admitted(candidate)):
        admitted_native = next((v for v in _NATIVE_PYTHONS if admitted(v)), None)
        if admitted_native is None and is_hosted_sandbox_execution():
            if not any(
                specifier_admits_minor(v, specifier) and supported(v)
                for v in _NATIVE_PYTHONS
            ):
                reason: FailureReason | None = None
                if (
                    repo_admits_shipped_python(
                        source_root if source_root is not None else root, root
                    )
                    is False
                ):
                    evidence: tuple[DiagnosticLocation, ...] = ()
                    pyproject_path = root / "pyproject.toml"
                    if pyproject_path.is_file() and (requires or environments):
                        token = "requires-python" if requires else "environments"
                        line = find_pyproject_line(pyproject_path, token) or 1
                        evidence = (
                            DiagnosticLocation(
                                source_path="pyproject.toml", line=line
                            ),
                        )
                    reason = FailureReason(
                        code=ReasonCode.PYTHON_VERSION_UNSUPPORTED,
                        owner=RepairOwner.SOURCE,
                        evidence=evidence,
                        evaluated_python_refusal=True,
                    )
                raise GeneratedRuntimeError(
                    f"generated_runtime_python_version_unsupported: {requires or candidate}"
                    f" (project requires-python: {requires or 'unspecified'}; uv environments: {environments})",
                    reason=reason,
                )
        if admitted_native is not None:
            candidate = admitted_native
    return f"python{candidate}"


class DockerfileUnread(ValueError):
    """A Dockerfile the save leaves unread (a link to a file, or one past its byte budget or
    unreadable, or a link or pipe put at the path after it was checked). Bundling may read it and
    start its CMD, so the command is not known. Not a BundleAuthorError, so a caller that passes
    over a refused CMD does not pass over this."""


def _bounded_dockerfile(dockerfile: Path, largest: int) -> str | None:
    """The Dockerfile's text when it is a regular file, not a link, of at most ``largest`` bytes;
    None when no regular file is there: none at all, a folder, or a link that leads to no regular
    file (dangling, looping or to a folder). Bundling reads none of them. A link to a file, or a
    file past ``largest`` or unreadable, raises DockerfileUnread. A larger one is not cut short,
    since its last CMD could lie past the cut. A link, a pipe or a device put at the path after
    the checks raises it too: the open does not follow the link or wait on the pipe."""
    try:
        # The followed type first: a link to no regular file passes on like a missing one.
        if not dockerfile.is_file():
            return None
        if dockerfile.is_symlink():
            raise DockerfileUnread(f"dockerfile_unread: {dockerfile} is a link")
        # Read what is opened, not the path again. A link put at the path since the checks isn't
        # followed (ELOOP, an OSError, so unread as a link is); a pipe or a device put there is
        # opened without waiting on it, then refused as no regular file.
        descriptor = os.open(dockerfile, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            status = os.fstat(descriptor)
            if not stat.S_ISREG(status.st_mode):
                raise DockerfileUnread(
                    f"dockerfile_unread: {dockerfile} is not a regular file"
                )
            if status.st_size > largest:
                raise DockerfileUnread(f"dockerfile_unread: {dockerfile} is too large")
            chunks: list[bytes] = []
            held = 0
            # A read can return less than asked for; what counts is largest + 1 or the end.
            while held <= largest:
                chunk = os.read(descriptor, largest + 1 - held)
                if not chunk:
                    break
                chunks.append(chunk)
                held += len(chunk)
        finally:
            os.close(descriptor)
    except OSError as exc:
        raise DockerfileUnread(f"dockerfile_unread: {dockerfile}") from exc
    # The file can grow after its size was read, so what was read is measured too.
    raw = b"".join(chunks)
    if len(raw) > largest:
        raise DockerfileUnread(f"dockerfile_unread: {dockerfile} is too large")
    return raw.decode("utf-8", errors="replace")


@dataclass(frozen=True)
class _DockerfileSpec:
    command: list[str] | None
    env: dict[str, str]
    workdir: str | None = None
    unapplied_runs: tuple[str, ...] = ()


_DOCKER_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _dockerfile_logical_lines(text: str) -> list[str]:
    lines: list[str] = []
    current = ""
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not current and (not stripped or stripped.startswith("#")):
            continue
        if stripped.startswith("#"):
            continue
        if stripped.endswith("\\"):
            current = f"{current} {stripped[:-1].rstrip()}".strip()
        else:
            combined = f"{current} {stripped}".strip() if current else stripped
            if combined:
                lines.append(combined)
            current = ""
    if current:
        lines.append(current)
    return lines


def _parse_dockerfile_command_arg(
    raw: str, dockerfile: Path
) -> tuple[bool, list[str], str]:
    raw = raw.strip()
    if not raw:
        raise BundleAuthorError(f"dockerfile_command_invalid: {dockerfile}")
    if raw.startswith("["):
        try:
            argv = json.loads(raw)
        except ValueError as exc:
            raise BundleAuthorError(
                f"dockerfile_command_invalid: {dockerfile}"
            ) from exc
        if (
            not isinstance(argv, list)
            or not argv
            or not all(isinstance(item, str) for item in argv)
        ):
            raise BundleAuthorError(f"dockerfile_command_invalid: {dockerfile}")
        return True, argv, raw
    return False, ["sh", "-c", raw], raw


# Container-managed / host-owned runtime variables from a Dockerfile ENV must not
# be imported into a non-Docker Bundle V2 process: they either reference container
# paths (e.g. /app/.venv/bin) that clobber the sandbox's real PATH/venv/PYTHONPATH
# or contain Docker build-time interpolations like ${PATH}.
_DOCKERFILE_IGNORED_ENV_NAMES: frozenset[str] = frozenset(
    {
        "PATH",
        "PYTHONPATH",
        "PYTHONHOME",
        "VIRTUAL_ENV",
        "UV_PROJECT_ENVIRONMENT",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "PWD",
        "TMPDIR",
        "TMP",
        "TEMP",
        "LD_LIBRARY_PATH",
        "LD_PRELOAD",
        "DYLD_LIBRARY_PATH",
        "DYLD_INSERT_LIBRARIES",
    }
)


_DOCKERFILE_ENV_VAR_REF = re.compile(r"(?<!\\)\$(?:\{|[A-Za-z_][A-Za-z0-9_]*)")


def _dockerfile_runtime_env(raw_env: Mapping[str, str]) -> dict[str, str]:
    """Filter Dockerfile ENV entries down to safe, static process defaults for Bundle V2."""
    return {
        key: value
        for key, value in raw_env.items()
        if key not in _DOCKERFILE_IGNORED_ENV_NAMES
        and not _DOCKERFILE_ENV_VAR_REF.search(value)
        and "{{" not in value
    }


def _parse_dockerfile_env(rest: str, target: dict[str, str]) -> None:
    rest = rest.strip()
    if not rest:
        return
    try:
        tokens = shlex.split(rest)
    except ValueError:
        tokens = rest.split()
    if not tokens:
        return
    if "=" in tokens[0]:
        for token in tokens:
            if "=" not in token:
                continue
            key, value = token.split("=", 1)
            if _DOCKER_ENV_KEY_RE.match(key):
                target[key] = value
    else:
        parts = rest.split(None, 1)
        if len(parts) == 2 and _DOCKER_ENV_KEY_RE.match(parts[0]):
            val = parts[1].strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in {'"', "'"}:
                val = val[1:-1]
            target[parts[0]] = val


def _resolve_dockerfile_workdir(
    root: Path, current: Path, raw_dir: str
) -> Path | None:
    cleaned = raw_dir.strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in {'"', "'"}:
        cleaned = cleaned[1:-1].strip()
    if not cleaned:
        return None
    root_resolved = root.resolve()
    if cleaned.startswith("/"):
        rel = cleaned.lstrip("/")
        candidate = (root_resolved / rel).resolve() if rel else root_resolved
    else:
        candidate = (current / cleaned).resolve()
    if not candidate.is_relative_to(root_resolved) or not candidate.is_dir():
        return None
    return candidate


_DOCKERFILE_BARE_SHELLS_AND_INTERPRETERS = frozenset(
    {
        "sh",
        "bash",
        "dash",
        "ash",
        "zsh",
        "ksh",
        "csh",
        "tcsh",
        "fish",
        "node",
        "nodejs",
        "bun",
        "deno",
        "python",
        "python3",
        "pypy",
        "pypy3",
        "ruby",
        "perl",
        "php",
    }
)
_DOCKERFILE_PYTHON_BIN_RE = re.compile(r"^python\d*(?:\.\d+)*$")
_DOCKERFILE_SH_WRAPPERS = frozenset({"sh", "bash", "dash", "ash", "zsh"})


def _is_bare_shell_or_interpreter_name(token: str) -> bool:
    name = PurePosixPath(token).name.casefold()
    return name in _DOCKERFILE_BARE_SHELLS_AND_INTERPRETERS or bool(
        _DOCKERFILE_PYTHON_BIN_RE.fullmatch(name)
    )


def _is_bare_shell_or_interpreter_command(argv: Sequence[str]) -> bool:
    """Whether ``argv`` launches only an interactive shell or interpreter with no arguments."""
    if not argv:
        return False
    if len(argv) == 1:
        return _is_bare_shell_or_interpreter_name(argv[0])
    if (
        len(argv) == 3
        and PurePosixPath(argv[0]).name.casefold() in _DOCKERFILE_SH_WRAPPERS
        and argv[1] == "-c"
    ):
        try:
            inner = shlex.split(argv[2])
        except ValueError:
            inner = argv[2].split()
        return len(inner) == 1 and _is_bare_shell_or_interpreter_name(inner[0])
    return False


def _parse_dockerfile_from(rest: str) -> tuple[str, str | None]:
    """Return ``(base_name, stage_alias)`` (both casefolded) from a Dockerfile ``FROM`` clause."""
    tokens = rest.split()
    idx = 0
    while idx < len(tokens) and tokens[idx].startswith("--"):
        idx += 1
    if idx >= len(tokens):
        return "", None
    base = tokens[idx].casefold()
    stage: str | None = None
    if idx + 2 < len(tokens) and tokens[idx + 1].upper() == "AS":
        stage = tokens[idx + 2].casefold()
    return base, stage


def _parse_dockerfile_spec(
    root: Path,
    project: Path | None = None,
    entry: Path | None = None,
    *,
    largest: int | None = None,
    dockerfile_path: Path | None = None,
    source_root: Path | None = None,
) -> _DockerfileSpec:
    # ``project`` is where dependencies are installed when that isn't the folder holding the
    # Dockerfile, because the launcher differs between a requirements file and a uv project.
    # With ``largest`` (the save's reading), a Dockerfile that is a link to a file, larger than
    # that many bytes or unreadable raises DockerfileUnread: the CMD it may name is not known.
    project = project or root
    dockerfile = dockerfile_path if dockerfile_path is not None else root / "Dockerfile"
    if largest is not None:
        text = _bounded_dockerfile(dockerfile, largest)
    else:
        text = _read_regular_dockerfile(dockerfile, root=source_root or root)
    if text is None:
        return _DockerfileSpec(command=None, env={})

    root_resolved = root.resolve()
    stages: dict[
        str,
        tuple[
            tuple[bool, list[str], str] | None,
            tuple[bool, list[str], str] | None,
            dict[str, str],
            Path,
            bool,
            bool,
        ],
    ] = {}
    current_stage: str | None = None
    entrypoint: tuple[bool, list[str], str] | None = None
    cmd: tuple[bool, list[str], str] | None = None
    command_inherited = False
    env: dict[str, str] = {}
    workdir_path: Path = root_resolved
    workdir_set = False
    workdir_valid = True
    unapplied_runs: list[str] = []

    for line in _dockerfile_logical_lines(text):
        parts = line.split(None, 1)
        if len(parts) < 2:
            continue
        instr, rest = parts[0].upper(), parts[1].strip()
        if instr == "FROM":
            if current_stage is not None:
                stages[current_stage] = (
                    entrypoint,
                    cmd,
                    dict(env),
                    workdir_path,
                    workdir_set,
                    workdir_valid,
                )
            base_stage, current_stage = _parse_dockerfile_from(rest)
            inherited = stages.get(base_stage)
            if inherited is not None:
                (
                    entrypoint,
                    cmd,
                    inherited_env,
                    workdir_path,
                    workdir_set,
                    workdir_valid,
                ) = inherited
                env = dict(inherited_env)
                command_inherited = True
            else:
                entrypoint = None
                cmd = None
                command_inherited = False
                env = {}
                workdir_path = root_resolved
                workdir_set = False
                workdir_valid = True
            unapplied_runs = []
        elif instr == "ENTRYPOINT":
            entrypoint = _parse_dockerfile_command_arg(rest, dockerfile)
            cmd = None
            command_inherited = False
        elif instr == "CMD":
            cmd = _parse_dockerfile_command_arg(rest, dockerfile)
            command_inherited = False
        elif instr == "ENV":
            _parse_dockerfile_env(rest, env)
        elif instr == "WORKDIR":
            resolved = _resolve_dockerfile_workdir(root_resolved, workdir_path, rest)
            if resolved is not None:
                workdir_path = resolved
                workdir_set = True
                workdir_valid = True
            else:
                workdir_valid = False
        elif instr == "RUN" and rest:
            unapplied_runs.append(rest[:160])

    argv: list[str] | None = None
    is_shell_wrapper = False
    if entrypoint is not None:
        ep_exec, ep_argv, _ = entrypoint
        if ep_exec:
            if cmd is not None:
                cmd_exec, cmd_argv, cmd_raw = cmd
                if cmd_exec:
                    argv = [*ep_argv, *cmd_argv]
                else:
                    try:
                        extra = shlex.split(cmd_raw)
                    except ValueError:
                        extra = [cmd_raw]
                    argv = [*ep_argv, *extra]
            else:
                argv = list(ep_argv)
        else:
            argv = list(ep_argv)
            is_shell_wrapper = True
    elif cmd is not None:
        cmd_exec, cmd_argv, _ = cmd
        argv = list(cmd_argv)
        is_shell_wrapper = not cmd_exec

    if (
        command_inherited
        and argv is not None
        and _is_bare_shell_or_interpreter_command(argv)
    ):
        argv = None

    if argv is not None and not is_shell_wrapper:
        argv = _starting_entry(argv, root, entry)
        if argv[0] == "python":
            argv[0] = (
                ".venv/bin/python" if (project / "requirements.txt").is_file() else "uv"
            )
            if argv[0] == "uv":
                argv[1:1] = ["run", "--no-sync", "python"]
        elif (
            argv[0] in {"uvicorn", "gunicorn", "flask"}
            and (project / "requirements.txt").is_file()
        ):
            argv[0] = f".venv/bin/{argv[0]}"

    workdir_rel: str | None = None
    if workdir_set and workdir_valid and workdir_path != root_resolved:
        workdir_rel = workdir_path.relative_to(root_resolved).as_posix()

    return _DockerfileSpec(
        command=argv,
        env=env,
        workdir=workdir_rel,
        unapplied_runs=tuple(unapplied_runs),
    )


def dockerfile_run(
    root: Path,
    project: Path | None = None,
    entry: Path | None = None,
    *,
    largest: int | None = None,
    dockerfile_path: Path | None = None,
    source_root: Path | None = None,
) -> list[str] | None:
    """Return the final-stage launch command from a Dockerfile, or None when absent."""
    return _parse_dockerfile_spec(
        root,
        project=project,
        entry=entry,
        largest=largest,
        dockerfile_path=dockerfile_path,
        source_root=source_root,
    ).command


def _undeclared_node_dockerfile_run(
    root: Path, workdir: str, entry: Path | None = None
) -> list[str] | None:
    """The Node launcher CMD of the Dockerfile in runtime.workdir, for a process that declares no language.

    That CMD can be the only sign of a Node agent. It is read only when the root Dockerfile has no
    CMD; any other CMD, or one that does not parse, is not read.
    """
    folder = (root / workdir.strip()).resolve()
    if folder == root or not folder.is_relative_to(root) or not folder.is_dir():
        return None
    try:
        command = dockerfile_run(folder, entry=entry, source_root=root)
    except BundleAuthorError:
        # Not proven Node: the plan goes on with no command, as before the Node lane.
        return None
    return command if command and _is_node("", command) else None


# LiveKit's CLI needs a subcommand: `agent.py` alone prints usage and exits without registering.
_LIVEKIT_WORKER_SUBCOMMANDS = frozenset({"start", "dev", "connect", "console"})


def _livekit_cli_fixed_health_port(
    command: list[str], environment: dict[str, str], *roots: Path
) -> int | None:
    """Describe LiveKit's production CLI port so the runtime can avoid contention.

    ``start`` binds its health server to 8081 and does not expose a ``--port``
    CLI option. Declaring that fixed port makes the existing port planner
    safely degrade a multi-world sandbox to one world. ``dev`` already asks the
    OS for an ephemeral port and needs no declaration, and neither does a worker
    the isolation shim moves off that port.
    """
    if "start" not in command:
        return None
    if "FI_WORKER_HEALTH_PORT" in environment and _livekit_isolatable(*roots):
        return None
    return 8081


def _livekit_isolatable(*roots: Path) -> bool:
    """Whether the pinned livekit-agents has the ``AgentServer`` the isolation shim drives (1.3+)."""
    for root in roots:
        for name in ("uv.lock", "poetry.lock", "requirements.txt", "pyproject.toml"):
            path = root / name
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            found = re.search(
                r'name = "livekit-agents"\s*\nversion = "(\d+)\.(\d+)', text
            ) or re.search(
                r"livekit-agents(?:\[[^\]]*\])?\s*(?:==|>=|~=)\s*(\d+)\.(\d+)", text
            )
            if found:
                return (int(found[1]), int(found[2])) >= (1, 3)
    return False


def _hands_off_to_livekit_cli(root: Path, entry: str) -> bool:
    """Whether the entry delegates to LiveKit's CLI. An agent that runs its own worker must not."""
    path = root / entry
    if not path.is_file():
        return False
    return "cli.run_app" in path.read_text(encoding="utf-8", errors="replace")


_PORT_ENVIRONMENT_READ = re.compile(
    r"""(?:environ(?:\.get\(\s*|\[\s*)|getenv\(\s*)["']PORT["']|(?:process|Bun)\.env\.PORT\b"""
)
_SOURCE_SUFFIXES = {".py", ".js", ".mjs", ".cjs", ".ts", ".tsx"}


def _reads_port_from_environment(root: Path) -> bool:
    """Whether the source reads ``PORT``. Without that read its port may be hard-coded."""
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        if path.suffix not in _SOURCE_SUFFIXES:
            continue
        if any(part in _IGNORED_ARTIFACT_PARTS for part in relative.parts):
            continue
        try:
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
        except (OSError, RuntimeError):
            continue
        if _PORT_ENVIRONMENT_READ.search(text):
            return True
    return False


def _port_env_patterns(name: str) -> tuple[re.Pattern[str], ...]:
    escaped = re.escape(name)
    bun = re.compile(
        rf"""\bBun\.env(?:\.{escaped}\b|\[\s*["'`]{escaped}["'`]\s*\])"""
    )
    return (*env_read_patterns_for(name), bun)


def _read_env_vars(root: Path, names: Sequence[str]) -> set[str]:
    """Return which variables in ``names`` are read by any non-comment source line under ``root``."""
    patterns = {name: _port_env_patterns(name) for name in dict.fromkeys(names)}
    remaining = set(patterns)
    found: set[str] = set()
    if not remaining:
        return found
    for path in sorted(root.rglob("*")):
        if path.suffix not in _SOURCE_SUFFIXES:
            continue
        relative = path.relative_to(root)
        if any(part in _IGNORED_ARTIFACT_PARTS for part in relative.parts):
            continue
        try:
            if not path.is_file():
                continue
            raw_text = path.read_text(encoding="utf-8", errors="replace")
        except (OSError, RuntimeError):
            continue
        text = strip_comments_preserving_lines(path.name, raw_text)
        matched = {
            name
            for name in remaining
            if any(pat.search(text) for pat in patterns[name])
        }
        if matched:
            found.update(matched)
            remaining -= matched
            if not remaining:
                break
    return found


def _has_remote_service_peer(environment: Mapping[str, str], port_var: str) -> bool:
    """Whether ``<X>_HOST`` or ``<X>_URL`` for ``<X>_PORT`` names a remote or malformed peer."""
    prefix = port_var[:-4]
    host = environment.get(f"{prefix}HOST")
    if host is not None and host.strip() and not normalize_ip_or_host(host)[1]:
        return True
    raw_url = environment.get(f"{prefix}URL")
    if raw_url is not None and raw_url.strip():
        stripped = raw_url.strip()
        candidate = stripped if "://" in stripped else f"//{stripped}"
        try:
            hostname = urlsplit(candidate).hostname
        except ValueError:
            return True
        if not hostname or not normalize_ip_or_host(hostname)[1]:
            return True
    return False


_MODULE_LEVEL_CALLBACK = re.compile(
    r"^(?:async[ \t]+)?def[ \t]+agent_callback\b", re.MULTILINE
)


def _discover_callback_entrypoint(
    root: Path, *, input_policy: InputPolicy | None = None
) -> str | None:
    """Return the repository's unique module-level ``agent_callback``, if present.

    Callback support is a source property, not an LLM-authored contract property.  Contract
    authoring can legitimately omit ``runtime.interface`` even when the repository exports the
    canonical callback.  Treating that omission as authoritative used to compile such agents as
    ``python agent.py`` HTTP services, which can never pass the generated port readiness probe.
    """
    from .python_source import TokenBudget, newer_syntax

    candidates: list[str] = []
    # Found by a line search in modules written for a newer Python than the kit's (newer_syntax
    # names the whole failure): used only when no module that parses defines the callback. A
    # file that doesn't parse on any Python, a leftover from Python 2, is never the callback.
    searched: list[str] = []
    naming = TokenBudget()
    for path in sorted(root.rglob("*.py")):
        relative = path.relative_to(root)
        if any(part in _IGNORED_ARTIFACT_PARTS for part in relative.parts):
            continue
        try:
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
        except (OSError, RuntimeError):
            continue
        module = ".".join(relative.with_suffix("").parts)
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError) as error:
            # A ``def`` at the start of a line is a module-level one.
            if (
                isinstance(error, SyntaxError)
                and _MODULE_LEVEL_CALLBACK.search(text) is not None
                and newer_syntax(text, budget=naming, line=error.lineno) is not None
            ):
                searched.append(f"{module}:agent_callback")
            continue
        if any(
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == "agent_callback"
            for node in tree.body
        ):
            candidates.append(f"{module}:agent_callback")
    if not candidates:
        candidates = searched
    if not candidates:
        return None
    if len(candidates) != 1:
        policy = active_input_policy(input_policy)
        chosen = policy.entrypoint_choice() if policy is not None else None
        if chosen and chosen in candidates:
            return chosen
        raise BundleAuthorError(
            "callback_entrypoint_ambiguous: " + ", ".join(candidates),
            reason=FailureReason(
                code=ReasonCode.CALLBACK_ENTRYPOINT_AMBIGUOUS,
                owner=RepairOwner.SOURCE,
                candidates=portable_candidates(candidates),
            ),
        )
    return candidates[0]


def _is_type_checking_guard(test: ast.expr) -> bool:
    if isinstance(test, ast.Constant) and test.value is False:
        return True
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    if isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING":
        return True
    return False


def iter_callable_scope_stmts(stmts: Sequence[ast.stmt]) -> Iterator[ast.stmt]:
    """Yield module-scope statements descending into runtime control-flow blocks, never defs/classes."""
    try_star = getattr(ast, "TryStar", ())
    for stmt in stmts:
        yield stmt
        if isinstance(stmt, ast.If):
            if not _is_type_checking_guard(stmt.test):
                yield from iter_callable_scope_stmts(stmt.body)
            yield from iter_callable_scope_stmts(stmt.orelse)
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            yield from iter_callable_scope_stmts(stmt.body)
        elif isinstance(stmt, ast.Try) or (try_star and isinstance(stmt, try_star)):
            yield from iter_callable_scope_stmts(stmt.body)
            for handler in stmt.handlers:
                yield from iter_callable_scope_stmts(handler.body)
            yield from iter_callable_scope_stmts(stmt.orelse)
            yield from iter_callable_scope_stmts(stmt.finalbody)


def assigned_names(target: ast.expr) -> Iterator[str]:
    if isinstance(target, ast.Name):
        yield target.id
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            yield from assigned_names(elt)
    elif isinstance(target, ast.Starred):
        yield from assigned_names(target.value)


def callable_import_roots(run_folder: Path, root: Path) -> list[Path]:
    resolved_root = root.resolve()
    resolved_folder = run_folder.resolve()
    if not resolved_folder.is_relative_to(resolved_root) or not resolved_folder.is_dir():
        return []
    roots: list[Path] = [resolved_folder]
    pyproject = resolved_folder / "pyproject.toml"
    if pyproject.is_file() and pyproject.stat().st_size <= 1_000_000:
        try:
            if sys.version_info >= (3, 11):
                import tomllib
            else:
                from ._toml import tomllib
            if tomllib is not None:
                project = tomllib.loads(pyproject.read_text(encoding="utf-8"))
                pkg_dir = (
                    ((project.get("tool") or {}).get("setuptools") or {}).get(
                        "package-dir"
                    )
                    if isinstance(project, dict)
                    else None
                )
                if isinstance(pkg_dir, dict) and isinstance(pkg_dir.get(""), str):
                    candidate = (resolved_folder / pkg_dir[""]).resolve()
                    if (
                        candidate.is_relative_to(resolved_root)
                        and candidate.is_dir()
                        and candidate not in roots
                    ):
                        roots.append(candidate)
        except (OSError, ValueError, AttributeError):
            pass
    src_dir = (resolved_folder / "src").resolve()
    if (
        src_dir.is_relative_to(resolved_root)
        and src_dir.is_dir()
        and src_dir not in roots
    ):
        roots.append(src_dir)
    return roots


def _dotted_ast_name(expr: ast.expr) -> str | None:
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        parent = _dotted_ast_name(expr.value)
        if parent:
            return f"{parent}.{expr.attr}"
    return None


def _hayhooks_wrapper_mros(
    tree: ast.Module,
) -> dict[str, list[ast.ClassDef | None]]:
    """Return ``{hayhooks_class_name: mro}``; ``None`` in an MRO is the Hayhooks base."""
    hayhooks_base_aliases: set[str] = set()
    hayhooks_module_aliases: set[str] = set()
    classes_by_name: dict[str, ast.ClassDef] = {}
    direct_stmts = set(tree.body)

    for stmt in iter_callable_scope_stmts(tree.body):
        is_direct = stmt in direct_stmts
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                local = alias.asname or alias.name.split(".", 1)[0]
                if alias.name.partition(".")[0] == "hayhooks":
                    hayhooks_module_aliases.add(local)
                    hayhooks_base_aliases.discard(local)
                    if is_direct:
                        classes_by_name.pop(local, None)
                elif is_direct:
                    hayhooks_base_aliases.discard(local)
                    hayhooks_module_aliases.discard(local)
        elif isinstance(stmt, ast.ImportFrom):
            is_hayhooks_mod = (
                stmt.level == 0
                and (stmt.module or "").partition(".")[0] == "hayhooks"
            )
            for alias in stmt.names:
                if alias.name == "*":
                    if is_hayhooks_mod:
                        hayhooks_base_aliases.add("BasePipelineWrapper")
                        hayhooks_module_aliases.discard("BasePipelineWrapper")
                        if is_direct:
                            classes_by_name.pop("BasePipelineWrapper", None)
                    continue
                local = alias.asname or alias.name
                if is_hayhooks_mod:
                    if alias.name == "BasePipelineWrapper":
                        hayhooks_base_aliases.add(local)
                        hayhooks_module_aliases.discard(local)
                    else:
                        hayhooks_module_aliases.add(local)
                        hayhooks_base_aliases.discard(local)
                    if is_direct:
                        classes_by_name.pop(local, None)
                elif is_direct:
                    hayhooks_base_aliases.discard(local)
                    hayhooks_module_aliases.discard(local)
        elif isinstance(stmt, ast.ClassDef):
            if is_direct or stmt.name not in hayhooks_base_aliases:
                classes_by_name[stmt.name] = stmt
            if is_direct:
                hayhooks_base_aliases.discard(stmt.name)
                hayhooks_module_aliases.discard(stmt.name)
        elif is_direct:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                hayhooks_base_aliases.discard(stmt.name)
                hayhooks_module_aliases.discard(stmt.name)
            elif isinstance(stmt, ast.Assign):
                for target in stmt.targets:
                    for name in assigned_names(target):
                        hayhooks_base_aliases.discard(name)
                        hayhooks_module_aliases.discard(name)
            elif isinstance(stmt, ast.AnnAssign):
                for name in assigned_names(stmt.target):
                    hayhooks_base_aliases.discard(name)
                    hayhooks_module_aliases.discard(name)

    def _is_hayhooks_base(dotted: str) -> bool:
        return dotted in hayhooks_base_aliases or (
            dotted.endswith(".BasePipelineWrapper")
            and dotted.split(".", 1)[0] in hayhooks_module_aliases
        )

    hayhooks_base = type("BasePipelineWrapper", (), {})
    stand_ins: dict[str, type] = {}
    class_defs: dict[type, ast.ClassDef | None] = {hayhooks_base: None}

    def _stand_in(name: str, visiting: frozenset[str]) -> type:
        if name in stand_ins:
            return stand_ins[name]
        bases: list[type] = []
        for base in classes_by_name[name].bases:
            dotted = _dotted_ast_name(base)
            if not dotted:
                continue
            if _is_hayhooks_base(dotted):
                bases.append(hayhooks_base)
            elif dotted in classes_by_name and dotted not in visiting:
                bases.append(_stand_in(dotted, visiting | {dotted}))
        try:
            stand_in = type(name, tuple(bases), {})
        except TypeError:
            stand_in = type(name, (), {})
        stand_ins[name] = stand_in
        class_defs[stand_in] = classes_by_name[name]
        return stand_in

    return {
        name: [class_defs[cls] for cls in mro if cls in class_defs]
        for name in classes_by_name
        if hayhooks_base in (mro := _stand_in(name, frozenset({name})).__mro__)
    }


def _find_class_method(
    mro: Sequence[ast.ClassDef | None], method_name: str
) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    """Return the run-method def that overrides the Hayhooks base in a local MRO, or None."""
    for cls in mro:
        if cls is None:
            return None
        for item in reversed(cls.body):
            if (
                isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                and item.name == method_name
            ):
                return item
            if isinstance(item, ast.Assign) and any(
                name == method_name
                for target in item.targets
                for name in assigned_names(target)
            ):
                return None
            if isinstance(item, ast.AnnAssign) and any(
                name == method_name for name in assigned_names(item.target)
            ):
                return None
    return None


def _has_class_attr(mro: Sequence[ast.ClassDef | None], attr_name: str) -> bool:
    for cls in mro:
        if cls is None:
            if attr_name in HAYHOOKS_RUN_METHODS:
                return False
            continue
        for item in cls.body:
            if (
                isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                and item.name == attr_name
            ):
                return True
            if isinstance(item, ast.Assign) and any(
                name == attr_name
                for target in item.targets
                for name in assigned_names(target)
            ):
                return True
            if isinstance(item, ast.AnnAssign) and any(
                name == attr_name for name in assigned_names(item.target)
            ):
                return True
    return False


def _is_plain_self_method(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """True for an undecorated instance method whose first parameter is named ``self``."""
    if fn.decorator_list:
        return False
    all_pos = list(fn.args.posonlyargs) + list(fn.args.args)
    return bool(all_pos) and all_pos[0].arg == "self"


def _hayhooks_method_tier(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> str | None:
    """The callback adapter's planner tier for an instance method, or None when unfillable."""
    args = fn.args
    positional = [
        *((arg, inspect.Parameter.POSITIONAL_ONLY) for arg in args.posonlyargs),
        *((arg, inspect.Parameter.POSITIONAL_OR_KEYWORD) for arg in args.args),
    ]
    if not positional and args.vararg is None:
        return None
    no_default = [None] * (len(positional) - len(args.defaults))

    def _parameter(
        arg: ast.arg, kind: Any, default: ast.expr | None
    ) -> inspect.Parameter:
        value: Any = inspect.Parameter.empty
        if default is not None:
            value = default.value if isinstance(default, ast.Constant) else default
        annotation: Any = inspect.Parameter.empty
        if arg.annotation is not None:
            annotation = ast.unparse(arg.annotation)
        return inspect.Parameter(arg.arg, kind, default=value, annotation=annotation)

    parameters = [
        _parameter(arg, kind, default)
        for (arg, kind), default in zip(positional, [*no_default, *args.defaults])
    ][1:]
    if args.vararg is not None:
        parameters.append(
            _parameter(args.vararg, inspect.Parameter.VAR_POSITIONAL, None)
        )
    parameters.extend(
        _parameter(arg, inspect.Parameter.KEYWORD_ONLY, default)
        for arg, default in zip(args.kwonlyargs, args.kw_defaults)
    )
    if args.kwarg is not None:
        parameters.append(_parameter(args.kwarg, inspect.Parameter.VAR_KEYWORD, None))

    def _probe() -> None:
        return None

    try:
        signature = inspect.Signature(parameters)
    except ValueError:
        return None
    _probe.__signature__ = signature  # type: ignore[attr-defined]
    plan = plan_hayhooks_call(_probe, PROBE_PAYLOAD, fn.name, probe=True)
    return plan[2] if plan is not None else None


def _hayhooks_loader_rank(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    """Where ``fn`` falls in the order the callback adapter tries a wrapper's run methods."""
    tier = _hayhooks_method_tier(fn)
    if tier is None:
        return 2 if fn.name in HAYHOOKS_API_METHODS else 4
    return {"message": 0, "guess": 1, "none": 3}[tier]


def _is_fillable_hayhooks_chat_method(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
) -> bool:
    """True when an undecorated Hayhooks ``run_chat_completion*`` instance method accepts ``messages``."""
    if fn.decorator_list or is_stub_hayhooks_method(fn):
        return False
    named = [*fn.args.posonlyargs, *fn.args.args][1:] + fn.args.kwonlyargs
    return (
        any(arg.arg == "messages" for arg in named)
        and _hayhooks_method_tier(fn) == "message"
    )


def hayhooks_class_candidates_from_tree(
    tree: ast.Module,
) -> tuple[set[str], list[tuple[str, str]]]:
    """Return ``(wrapper_class_names, candidates)`` for Hayhooks wrappers defined in ``tree``.

    A candidate is ``(entrypoint attribute, run method it calls)``.
    """
    mros = _hayhooks_wrapper_mros(tree)
    wrappers = [
        stmt
        for stmt in tree.body
        if isinstance(stmt, ast.ClassDef)
        and not stmt.name.startswith("_")
        and stmt.name in mros
    ]
    subclassed = {base for stmt in wrappers for base in mros[stmt.name][1:]}
    handled: set[str] = set()
    candidates: list[tuple[str, str]] = []
    for stmt in wrappers:
        if stmt in subclassed:
            handled.add(stmt.name)
            continue
        mro = mros[stmt.name]
        run_defs = sorted(
            (
                (name, fn)
                for name in HAYHOOKS_RUN_METHODS
                if (fn := _find_class_method(mro, name)) is not None
                and not is_stub_hayhooks_method(fn)
                and not fn.decorator_list
            ),
            key=lambda item: _hayhooks_loader_rank(item[1]),
        )
        if not run_defs:
            inherited = next(
                (name for name in HAYHOOKS_RUN_METHODS if _has_class_attr(mro, name)),
                None,
            )
            if inherited and any(mro[1:]):
                handled.add(stmt.name)
                candidates.append((stmt.name, inherited))
            continue
        fillable_chats = [
            (name, fn)
            for name, fn in run_defs
            if name in HAYHOOKS_CHAT_METHODS and _is_fillable_hayhooks_chat_method(fn)
        ]
        api_runs = [(name, fn) for name, fn in run_defs if name in HAYHOOKS_API_METHODS]
        target_name, target_fn = (fillable_chats or run_defs)[0]
        target_is_chat = bool(fillable_chats)
        rivals = HAYHOOKS_RUN_METHODS
        if _hayhooks_loader_rank(target_fn) == 0:
            rivals = rivals[: rivals.index(target_name)]
        class_unsafe = False
        for rival in rivals:
            if rival == target_name or not _has_class_attr(mro, rival):
                continue
            if target_is_chat and rival in HAYHOOKS_CHAT_METHODS:
                class_unsafe = True
                break
            rival_fn = _find_class_method(mro, rival)
            if (
                rival_fn is None
                or is_stub_hayhooks_method(rival_fn)
                or bool(rival_fn.decorator_list)
            ):
                class_unsafe = True
                break
        if not _has_class_attr(mro, "__call__") and not class_unsafe:
            handled.add(stmt.name)
            candidates.append((stmt.name, target_name))
            continue
        class_candidates: list[tuple[str, str]] = []
        for name, fn in fillable_chats:
            if _is_plain_self_method(fn):
                class_candidates.append((f"{stmt.name}.{name}", name))
        for name, fn in api_runs:
            if _is_plain_self_method(fn):
                class_candidates.append((f"{stmt.name}.{name}", name))
        if class_candidates:
            handled.add(stmt.name)
            candidates.extend(class_candidates)
    return handled, candidates


def verify_callable_entrypoint(
    run_folder: Path,
    entrypoint: str,
    *,
    root: Path,
) -> tuple[Path | None, str | None]:
    """Statically verify ``module:attr`` resolves to an in-repo Python module exporting ``attr``."""
    raw = (entrypoint or "").strip()
    if ":" not in raw:
        return (
            None,
            f"callable-entrypoint-invalid: interface.entrypoint {raw!r} must use 'module:callable' format.",
        )
    module_part, attr_part = raw.split(":", 1)
    module_parts = module_part.split(".")
    attr_parts = attr_part.split(".")
    if (
        not module_part
        or not attr_part
        or not all(part.isidentifier() for part in module_parts)
        or not all(part.isidentifier() for part in attr_parts)
    ):
        return (
            None,
            f"callable-entrypoint-invalid: interface.entrypoint {raw!r} must use valid Python identifiers ('module:callable').",
        )
    resolved_root = root.resolve()
    import_roots = callable_import_roots(run_folder, resolved_root)
    resolved_path: Path | None = None
    for base in import_roots:
        for candidate in (
            base.joinpath(*module_parts).with_suffix(".py"),
            base.joinpath(*module_parts, "__init__.py"),
        ):
            try:
                resolved = candidate.resolve()
            except OSError:
                continue
            if resolved.is_relative_to(resolved_root) and resolved.is_file():
                resolved_path = resolved
                break
        if resolved_path is not None:
            break
    if resolved_path is None:
        return (
            None,
            f"callable-entrypoint-invalid: module {module_part!r} for interface.entrypoint {raw!r} was not found.",
        )
    try:
        if resolved_path.stat().st_size > 1_000_000:
            return (
                None,
                f"callable-entrypoint-invalid: module {module_part!r} exceeds static verification size limit.",
            )
        text = resolved_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return (
            None,
            f"callable-entrypoint-invalid: module {module_part!r} could not be read.",
        )
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        from .python_source import TokenBudget, newer_syntax

        if newer_syntax(text, budget=TokenBudget(), line=exc.lineno) is not None:
            return resolved_path, None
        return (
            None,
            f"callable-entrypoint-invalid: module {module_part!r} has a Python syntax error.",
        )
    except ValueError:
        return (
            None,
            f"callable-entrypoint-invalid: module {module_part!r} could not be parsed.",
        )

    target_name = attr_parts[0]
    found_non_class = False
    found_classes: list[ast.ClassDef] = []
    for stmt in iter_callable_scope_stmts(tree.body):
        if isinstance(stmt, ast.ImportFrom) and any(
            alias.name == "*" for alias in stmt.names
        ):
            return resolved_path, None
        if (
            isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
            and stmt.name == "__getattr__"
        ):
            return resolved_path, None
        if (
            isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
            and stmt.name == target_name
        ):
            found_non_class = True
        elif isinstance(stmt, ast.ClassDef) and stmt.name == target_name:
            found_classes.append(stmt)
        elif isinstance(stmt, ast.Assign):
            if any(
                name == target_name
                for target in stmt.targets
                for name in assigned_names(target)
            ):
                found_non_class = True
        elif isinstance(stmt, ast.AnnAssign):
            if any(name == target_name for name in assigned_names(stmt.target)):
                found_non_class = True
        elif isinstance(stmt, ast.Import):
            if any(
                (alias.asname or alias.name.split(".", 1)[0]) == target_name
                for alias in stmt.names
            ):
                found_non_class = True
        elif isinstance(stmt, ast.ImportFrom):
            if any(
                (alias.asname or alias.name) == target_name for alias in stmt.names
            ):
                found_non_class = True

    if len(attr_parts) == 1:
        if found_non_class or found_classes:
            return resolved_path, None
        return (
            None,
            f"callable-entrypoint-invalid: symbol {attr_part!r} is not defined in module {module_part!r}.",
        )

    if found_non_class:
        return resolved_path, None
    member_name = attr_parts[1]
    for cls in found_classes:
        if cls.bases:
            return resolved_path, None
        for item in cls.body:
            if (
                isinstance(
                    item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
                )
                and item.name == member_name
            ):
                return resolved_path, None
            if isinstance(item, ast.Assign) and any(
                name == member_name
                for target in item.targets
                for name in assigned_names(target)
            ):
                return resolved_path, None
            if isinstance(item, ast.AnnAssign) and any(
                name == member_name for name in assigned_names(item.target)
            ):
                return resolved_path, None
    return (
        None,
        f"callable-entrypoint-invalid: symbol {attr_part!r} is not defined in module {module_part!r}.",
    )


def _callback_entrypoint(root: Path, *, input_policy: InputPolicy | None = None) -> str:
    """Find the callback promised by an explicitly callable runtime contract."""
    candidate = _discover_callback_entrypoint(root, input_policy=input_policy)
    if candidate is None:
        raise BundleAuthorError(
            "callback_entrypoint_missing: callable runtime requires one module-level "
            "agent_callback"
        )
    return candidate


_JS_GRAPH_SUFFIXES = frozenset(
    {".js", ".cjs", ".mjs", ".jsx", ".ts", ".cts", ".mts", ".tsx"}
)


def _graphs_are_langgraphjs(graphs: Any) -> bool:
    return (
        isinstance(graphs, dict)
        and bool(graphs)
        and all(
            isinstance(value, str)
            and Path(value.rsplit(":", 1)[0]).suffix in _JS_GRAPH_SUFFIXES
            for value in graphs.values()
        )
    )


def _is_langgraphjs_config(root: Path) -> bool:
    """Return True when ``root/langgraph.json`` declares only JavaScript/TypeScript graphs."""
    path = root / "langgraph.json"
    try:
        resolved = path.resolve()
        if (
            not resolved.is_relative_to(root.resolve())
            or not resolved.is_file()
            or resolved.stat().st_size > _LANGGRAPH_JSON_LARGEST
        ):
            return False
        document = json.loads(resolved.read_text(encoding="utf-8"))
    except (OSError, RuntimeError, ValueError):
        return False
    graphs = document.get("graphs") if isinstance(document, dict) else None
    return _graphs_are_langgraphjs(graphs)


def _langgraph_entrypoint(root: Path) -> str | None:
    """Read a source-declared Python LangGraph graph without guessing an agent script."""

    path = root / "langgraph.json"
    try:
        if not path.is_file():
            return None
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, RuntimeError, ValueError) as exc:
        raise BundleAuthorError(f"langgraph_config_invalid: {exc}") from exc
    graphs = document.get("graphs") if isinstance(document, dict) else None
    if _graphs_are_langgraphjs(graphs):
        # A LangGraph.js graph has no Python callable: its own JS dev server serves it (`server_runtime`).
        return None
    if not isinstance(graphs, dict) or not graphs:
        raise BundleAuthorError(
            "langgraph_graph_ambiguous: expected exactly one declared graph"
        )
    if len(graphs) == 1:
        declaration = next(iter(graphs.values()))
    else:
        policy = active_input_policy()
        chosen = policy.entrypoint_choice() if policy is not None else None
        matched = (
            next(
                (
                    val
                    for val in graphs.values()
                    if isinstance(val, str)
                    and val.strip().removeprefix("./") == chosen
                ),
                None,
            )
            if chosen
            else None
        )
        if matched is None:
            raise BundleAuthorError(
                "langgraph_graph_ambiguous: expected exactly one declared graph"
            )
        declaration = matched
    if not isinstance(declaration, str) or ":" not in declaration:
        raise BundleAuthorError("langgraph_graph_invalid: expected path:attribute")
    file_name, attribute = declaration.rsplit(":", 1)
    graph_path = (root / file_name).resolve()
    if (
        not graph_path.is_relative_to(root)
        or not graph_path.is_file()
        or not graph_path.suffix == ".py"
    ):
        raise BundleAuthorError(
            "langgraph_graph_invalid: graph source must be a Python file in the repository"
        )
    if not attribute.isidentifier():
        raise BundleAuthorError("langgraph_graph_invalid: graph attribute is invalid")
    return f"{graph_path.relative_to(root).as_posix()}:{attribute}"


def _callback_adapter_source() -> str:
    return (
        Path(__file__).with_name("callback_http_adapter.py").read_text(encoding="utf-8")
    )


def _langgraph_adapter_source() -> str:
    return (
        Path(__file__)
        .with_name("langgraph_http_adapter.py")
        .read_text(encoding="utf-8")
    )


def _subprocess_adapter_source() -> str:
    """Return the generic command-to-HTTP bridge embedded in a Bundle V2 process."""

    return (
        Path(__file__)
        .with_name("subprocess_http_adapter.py")
        .read_text(encoding="utf-8")
    )


def _mcp_adapter_source() -> str:
    """Return the MCP stdio-to-HTTP bridge embedded in a Bundle V2 process."""

    return Path(__file__).with_name("mcp_stdio_adapter.py").read_text(encoding="utf-8")


def _asgi_adapter_source() -> str:
    """Return the ASGI class/factory launcher embedded in a Bundle V2 process."""

    return Path(__file__).with_name("asgi_http_adapter.py").read_text(encoding="utf-8")


def _streamlit_adapter_source() -> str:
    """Return the Streamlit-to-HTTP bridge embedded in a Bundle V2 process."""

    return (
        Path(__file__)
        .with_name("streamlit_http_adapter.py")
        .read_text(encoding="utf-8")
    )


_UVICORN_VALUE_OPTIONS = frozenset(
    {
        "--host",
        "--port",
        "--uds",
        "--fd",
        "--loop",
        "--http",
        "--ws",
        "--ws-max-size",
        "--ws-max-queue",
        "--ws-ping-interval",
        "--ws-ping-timeout",
        "--ws-per-message-deflate",
        "--lifespan",
        "--interface",
        "--reload-dir",
        "--reload-include",
        "--reload-exclude",
        "--reload-delay",
        "--workers",
        "--env-file",
        "--log-config",
        "--log-level",
        "--root-path",
        "--limit-concurrency",
        "--backlog",
        "--limit-max-requests",
        "--timeout-keep-alive",
        "--timeout-graceful-shutdown",
        "--ssl-keyfile",
        "--ssl-certfile",
        "--ssl-keyfile-password",
        "--ssl-version",
        "--ssl-cert-reqs",
        "--ssl-ca-certs",
        "--ssl-ciphers",
        "--header",
        "--app-dir",
        "--forwarded-allow-ips",
    }
)
_ASGI_TARGET_PATTERN = re.compile(r"^[A-Za-z_][\w.]*:[A-Za-z_][\w.]*$")


def _unwrap_runner_prefix(command: Sequence[str]) -> list[str]:
    tokens = [str(item) for item in command]
    if not tokens:
        return []
    head = Path(tokens[0]).name
    if head == "uv" and len(tokens) >= 2 and tokens[1] == "run":
        idx = 2
        while idx < len(tokens) and tokens[idx].startswith("-"):
            flag = tokens[idx].partition("=")[0]
            if "=" not in tokens[idx] and flag in {
                "--python",
                "-p",
                "--project",
                "--directory",
                "--with",
                "--extra",
                "--group",
                "--package",
                "--env-file",
            }:
                idx += 2
            else:
                idx += 1
        return tokens[idx:]
    if head == "poetry" and len(tokens) >= 2 and tokens[1] == "run":
        return tokens[2:]
    return tokens


def _is_streamlit_command(command: Sequence[str]) -> bool:
    """Return whether ``command`` launches ``streamlit run <script>``."""

    tokens = _unwrap_runner_prefix(command)
    if len(tokens) < 2:
        return False
    launcher = Path(tokens[0]).name
    if launcher == "streamlit" and tokens[1] == "run":
        return True
    if _INTERPRETER.fullmatch(launcher):
        idx = 1
        while idx < len(tokens) and tokens[idx].startswith("-") and tokens[idx] != "-m":
            idx += 1
        if (
            idx + 2 < len(tokens)
            and tokens[idx] == "-m"
            and tokens[idx + 1] == "streamlit"
            and tokens[idx + 2] == "run"
        ):
            return True
    return False


def _extract_asgi_adapter_target(
    command: Sequence[str],
) -> tuple[str, list[str]] | None:
    """Return ``(target, uvicorn_args)`` when ``command`` runs ``uvicorn`` on a class,
    dotted attribute (``module:Class.app``), or ``--factory`` target; otherwise ``None``."""

    tokens = _unwrap_runner_prefix(command)
    if not tokens:
        return None
    launcher = Path(tokens[0]).name
    rest: list[str] | None = None
    if launcher == "uvicorn":
        rest = tokens[1:]
    elif _INTERPRETER.fullmatch(launcher):
        idx = 1
        while idx < len(tokens) and tokens[idx].startswith("-") and tokens[idx] != "-m":
            idx += 1
        if (
            idx + 1 < len(tokens)
            and tokens[idx] == "-m"
            and tokens[idx + 1] == "uvicorn"
        ):
            rest = tokens[idx + 2 :]
    if not rest:
        return None

    target: str | None = None
    target_idx = -1
    idx = 0
    while idx < len(rest):
        token = rest[idx]
        if token.startswith("-"):
            flag, has_eq, _ = token.partition("=")
            if not has_eq and flag in _UVICORN_VALUE_OPTIONS:
                idx += 2
            else:
                idx += 1
            continue
        if _ASGI_TARGET_PATTERN.fullmatch(token):
            target = token
            target_idx = idx
        break
    if target is None:
        return None

    extra_args = [arg for pos, arg in enumerate(rest) if pos != target_idx]
    _, _, attr = target.partition(":")
    needs_adapter = (
        "." in attr or (bool(attr) and attr[0].isupper()) or "--factory" in extra_args
    )
    if not needs_adapter:
        return None

    # Strip fixed --port flags so the embedded ASGI adapter binds ALK's dynamic $PORT.
    cleaned_args: list[str] = []
    idx = 0
    while idx < len(extra_args):
        token = extra_args[idx]
        flag, has_eq, _ = token.partition("=")
        if flag == "--port":
            idx += 1 if has_eq else 2
            continue
        cleaned_args.append(token)
        idx += 1
    return target, cleaned_args


_LIVEKIT_PRIMARY_SYMBOLS: frozenset[str] = frozenset({"AgentServer", "WorkerOptions"})
_LIVEKIT_FALLBACK_SYMBOLS: frozenset[str] = frozenset({"AgentSession"})
_LIVEKIT_SKIP_NAMES: frozenset[str] = frozenset({"conftest.py", "setup.py"})
_LIVEKIT_SKIP_DIRS: frozenset[str] = frozenset({"test", "tests"})


def _livekit_file_tier(path: Path) -> int:
    """Rank a LiveKit Python entrypoint: 3=CLI runner, 2=AgentServer/WorkerOptions, 1=AgentSession, 0=none."""
    import ast

    from .python_source import parsed, read_module

    text = read_module(path)
    if not text or "livekit" not in text:
        return 0
    tree = parsed(text)
    if tree is None:
        return 0
    imports_livekit = False
    imported_run_app_names: set[str] = set()
    has_cli_runner = False
    has_server_or_worker = False
    has_session = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(
                alias.name == "livekit" or alias.name.startswith("livekit.")
                for alias in node.names
            ):
                imports_livekit = True
        elif isinstance(node, ast.ImportFrom):
            if node.module and (
                node.module == "livekit" or node.module.startswith("livekit.")
            ):
                imports_livekit = True
                for alias in node.names:
                    if alias.name == "run_app":
                        imported_run_app_names.add(alias.asname or alias.name)
        elif isinstance(node, ast.Name):
            if node.id in _LIVEKIT_PRIMARY_SYMBOLS:
                has_server_or_worker = True
            elif node.id in _LIVEKIT_FALLBACK_SYMBOLS:
                has_session = True
        elif isinstance(node, ast.Call):
            callee = node.func
            if (
                isinstance(callee, ast.Attribute)
                and callee.attr == "run_app"
                and (
                    (isinstance(callee.value, ast.Name) and callee.value.id == "cli")
                    or (
                        isinstance(callee.value, ast.Attribute)
                        and callee.value.attr == "cli"
                    )
                )
            ):
                has_cli_runner = True
        elif isinstance(node, ast.Attribute):
            if node.attr in _LIVEKIT_PRIMARY_SYMBOLS:
                has_server_or_worker = True
            elif node.attr in _LIVEKIT_FALLBACK_SYMBOLS:
                has_session = True
    if not imports_livekit:
        return 0
    if not has_cli_runner and imported_run_app_names:
        has_cli_runner = any(
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in imported_run_app_names
            for node in ast.walk(tree)
        )
    if has_cli_runner:
        return 3
    if has_server_or_worker:
        return 2
    if has_session:
        return 1
    return 0


def _livekit_entrypoint_candidates(root: Path, base: Path) -> list[Path]:
    """Find LiveKit Python worker entrypoints under ``base`` when ``agent.py`` is absent."""
    resolved_root = root.resolve()
    by_tier: dict[int, list[Path]] = {3: [], 2: [], 1: []}
    for path in sorted(base.glob("**/*.py")):
        rel = path.relative_to(base)
        if any(
            part in _IGNORED_ARTIFACT_PARTS
            or part.startswith(".")
            or part.lower() in _LIVEKIT_SKIP_DIRS
            for part in rel.parts[:-1]
        ):
            continue
        if (
            path.name in _LIVEKIT_SKIP_NAMES
            or path.name.startswith("test_")
            or path.name.endswith("_test.py")
        ):
            continue
        try:
            resolved = path.resolve()
        except (OSError, RuntimeError):
            continue
        if not resolved.is_relative_to(resolved_root) or not path.is_file():
            continue
        tier = _livekit_file_tier(path)
        if tier in by_tier:
            by_tier[tier].append(path)
    for tier in (3, 2, 1):
        if by_tier[tier]:
            return by_tier[tier]
    return []


def _discovered_python_component(
    root: Path, search: Path | None = None, *, livekit: bool = False
) -> tuple[Path, str]:
    """The project holding the one ``agent.py`` under ``search`` (default ``root``) and the
    entry. Under a folder named for the agent, the entry is relative to that folder.

    For LiveKit workers without ``agent.py``, falls back to Python files carrying LiveKit
    worker entrypoint signals (e.g. ``cli.run_app``, ``AgentServer``, ``WorkerOptions``).
    """
    base = search or root
    candidates = sorted(
        path
        for path in base.glob("**/agent.py")
        if not any(
            part in _IGNORED_ARTIFACT_PARTS
            for part in path.relative_to(base).parts[:-1]
        )
    )
    livekit_fallback = False
    if not candidates and livekit:
        candidates = _livekit_entrypoint_candidates(root, base)
        livekit_fallback = bool(candidates)
    if len(candidates) != 1:
        policy = active_input_policy()
        chosen = policy.entrypoint_choice() if policy is not None else None
        resolved_root = root.resolve()
        matched = (
            [
                path
                for path in candidates
                if path.resolve().is_relative_to(resolved_root)
                and (
                    path.resolve().relative_to(resolved_root).as_posix() == chosen
                    or path.relative_to(base).as_posix() == chosen
                )
            ]
            if chosen and len(candidates) > 1
            else []
        )
        if len(matched) == 1:
            candidates = matched
        elif livekit_fallback and not chosen and len(candidates) > 1:
            main_candidates = [path for path in candidates if path.name == "main.py"]
            if len(main_candidates) == 1:
                candidates = main_candidates
            else:
                raise BundleAuthorError(
                    "component_ambiguous: expected exactly one agent.py"
                )
        else:
            raise BundleAuthorError(
                "component_ambiguous: expected exactly one agent.py"
            )
    if search is not None:
        return _install_root_for(root, search, candidates[0])
    component = candidates[0].parent
    # An entrypoint directory is not necessarily its Python project root. Preserve
    # the nearest enclosing manifest and its sibling packages instead of flattening
    # src/ and silently running without the repository's dependencies.
    for parent in (component, *component.parents):
        if not parent.is_relative_to(root):
            break
        if any(
            (parent / name).is_file() for name in ("pyproject.toml", "requirements.txt")
        ):
            component = parent
            break
    return component, candidates[0].relative_to(component).as_posix()


def _install_root_for(root: Path, run_folder: Path, found: Path) -> tuple[Path, str]:
    """Where a file found under the run folder installs from, and the file relative to the folder.

    A process can't start above its own project, so a project below the run folder is refused.
    """
    for parent in found.parents:
        if not parent.is_relative_to(root):
            break
        if any(
            (parent / name).is_file() for name in ("pyproject.toml", "requirements.txt")
        ):
            if parent != run_folder and parent.is_relative_to(run_folder):
                where = parent.relative_to(root).as_posix()
                raise BundleAuthorError(
                    f"runtime_workdir_nested_project: {found.relative_to(root).as_posix()} has "
                    f"its own project at {where}; set runtime.workdir to {where}"
                )
            return parent, found.relative_to(run_folder).as_posix()
    return run_folder, found.relative_to(run_folder).as_posix()


def _python_server_run_folder(
    component: Path, selected: Path, command: Sequence[str]
) -> Path:
    """A package-qualified Python module or Uvicorn app uses its proven import root.

    Selecting ``hrdesk`` selects the agent's source, not a different import name:
    ``hrdesk.app:app`` and ``python -m hrdesk.cli`` still need the containing project
    on sys.path. Only move when that exact module exists inside the selected package;
    explicit app-dir and already resolvable targets retain their meaning.
    """
    tokens = _unwrap_runner_prefix(command)
    if not tokens or not (selected / "__init__.py").is_file():
        return selected
    if Path(tokens[0]).name == "uvicorn":
        arguments = tokens[1:]
        modules = []
    elif (
        _INTERPRETER.fullmatch(Path(tokens[0]).name)
        and len(tokens) >= 3
        and tokens[1] == "-m"
    ):
        arguments = tokens[3:]
        modules = [] if tokens[2] == "uvicorn" else [tokens[2]]
    else:
        return selected
    if any(item.partition("=")[0] in _IMPORT_FOLDER_OPTIONS for item in arguments):
        return selected
    if not modules:
        modules = [
            target[1]
            for item in arguments
            if (target := re.fullmatch(r"([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*):[\w.]+", item))
        ]
    for name in modules:
        if not re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", name):
            continue
        module = Path(*name.split("."))
        for suffix in (module.with_suffix(".py"), module / "__init__.py"):
            if (selected / suffix).exists():
                return selected
            app = (component / suffix).resolve()
            if app.is_relative_to(selected.resolve()) and app.is_file():
                return component
    return selected


def _runtime_component(
    root: Path, configured_workdir: str, *, python_project: bool = True
) -> Path:
    """Resolve a source-declared workdir to its nearest installable project root.

    A Node process installs in the workdir itself, so it keeps it.
    """

    configured = configured_workdir.strip()
    component = (
        (root / configured).resolve() if configured not in {"", ".", "/"} else root
    )
    if not component.is_relative_to(root) or not component.is_dir():
        raise BundleAuthorError(f"runtime_workdir_invalid: {configured_workdir or '.'}")
    if not python_project:
        return component
    for candidate in (component, *component.parents):
        if not candidate.is_relative_to(root):
            break
        if any(
            (candidate / name).is_file()
            for name in ("pyproject.toml", "requirements.txt", "setup.py")
        ):
            return candidate
    return component


_LANGGRAPH_JSON_LARGEST = 64 * 1024
_REQUIREMENT_INCLUDE = re.compile(
    r"^(?:-r|--requirement|-c|--constraint)(?:\s|=|[^\s-]|$)"
)
# A requirement that installs from a path, a URL or a VCS: the package may depend on the CLI
# unseen. (`-e`, `--editable`, `./lib`, `/abs/lib`, `lib @ file:./lib`, `git+https://...`.)
_UNSEEN_INSTALL = re.compile(r"^(?:-e\b|--editable\b|\.|/|[^#]*(?:\s@\s|://|git\+))")
_LANGGRAPH_CLI = re.compile(r"^langgraph[-_.]cli(?:\s|\[|[<>=!~@;]|$)", re.IGNORECASE)


def _langgraph_command_cannot_run(
    source_root: Path, run_folder: Path, runtime: dict[str, Any]
) -> bool:
    """Whether a chat agent's ``langgraph dev``/``up`` command can't start because nothing the
    build installs declares ``langgraph-cli``, and its source is one graph the kit can serve.

    Every one of these must hold, and any doubt keeps today's route (the command run as written):
    no ``agent_callback``; the command is exactly ``langgraph dev`` or ``langgraph up``; no
    requirement or project dependency names ``langgraph-cli``; ``langgraph.json`` is at most
    64 KB, has no ``http`` or ``auth`` key (custom routes or auth make the app more than its
    graph), and declares one graph; no requirements line is an include (``-r``, ``-c``) and no
    uv dependency group or dev dependency is declared, since either may install the CLI unseen;
    the install strategy the build picks is not a poetry or ``setup.py`` one (their dependencies
    are not read), and ``requirements.txt`` is read whenever that strategy installs it; no editable, path
    or URL requirement and no Dockerfile (for the same reason); and no Compose
    selection: a Compose service builds its own
    image, which this can't see, and a ``callable`` interface is refused on a Compose selection.
    """
    if (
        runtime.get("execution") == "compose"
        or runtime.get("compose_file")
        or runtime.get("service")
    ):
        return False
    lookup = (
        source_root / runtime["source_subfolder"]
        if runtime.get("source_subfolder")
        else source_root
    )
    if any((lookup / name).is_file() for name in COMPOSE_FILE_NAMES):
        # `auto`, which a native reading becomes on the graph route, would select this file.
        return False
    if (run_folder / "Dockerfile").is_file() or runtime.get("dockerfile"):
        # The app's own image may install the CLI, which this can't see.
        return False
    command = runtime.get("command")
    if (
        not isinstance(command, list)
        or len(command) < 2
        or command[0] != "langgraph"
        or command[1] not in {"dev", "up"}
    ):
        return False
    try:
        if _discover_callback_entrypoint(run_folder) is not None:
            return False
        parsed = Runtime.model_validate(runtime)
        component = _runtime_component(source_root, parsed.workdir)
        strategy = _install_strategy(component, parsed)
        requirements = _declared_requirements(source_root, parsed)
        if strategy == "pip-requirements" and (component / "pyproject.toml").is_file():
            # pip-requirements wins over a pyproject: the build installs `requirements.txt` too.
            requirements.extend(
                (component / "requirements.txt")
                .read_text(encoding="utf-8")
                .splitlines()
            )
        if any(
            _LANGGRAPH_CLI.match(requirement.strip())
            or _REQUIREMENT_INCLUDE.match(requirement.strip())
            or _UNSEEN_INSTALL.match(requirement.strip())
            for requirement in requirements
            if isinstance(requirement, str)
        ):
            # An include or a constraint file is not followed, so the CLI may be in it.
            return False
        pyproject = _pyproject_document(
            _runtime_component(source_root, parsed.workdir) / "pyproject.toml"
        )
        uv_settings = pyproject.get("tool", {}).get("uv", {}) or {}
        if "dependency-groups" in pyproject or {
            "default-groups",
            "dev-dependencies",
        } & set(uv_settings):
            # `uv sync` installs the default groups and the dev dependencies, which are not read here.
            return False
        if strategy in {None, "poetry-locked", "pip-setup-project-unlocked"}:
            # The build installs from a poetry project or a `setup.py`, which are not read here;
            # an install strategy the build can't pick at all is a doubt too.
            return False
        if strategy == "pip-project":
            # `pip install .` installs whatever the build backend declares. Only a `[project]`
            # table with static `dependencies` is read here; a poetry-core or setuptools
            # (`setup.cfg`) pyproject, or `dynamic = ["dependencies"]`, may install the CLI unseen.
            project = pyproject.get("project")
            if not isinstance(project, dict) or "dependencies" in (
                project.get("dynamic") or []
            ):
                return False
        path = run_folder / "langgraph.json"
        if not path.is_file() or path.stat().st_size > _LANGGRAPH_JSON_LARGEST:
            return False
        document = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(document, dict) or {"http", "auth"} & set(document):
            return False
        return _langgraph_entrypoint(run_folder) is not None
    except Exception:  # noqa: BLE001 - any doubt keeps the command as the reading wrote it
        return False


def _callable_graph_without_callback(
    source_root: Path,
    run_folder: Path,
    runtime: dict[str, Any],
    *,
    input_policy: InputPolicy | None = None,
) -> str | None:
    """The one graph ``langgraph.json`` declares, when a chat reading wrote a ``callable``
    interface with a command but the source exports no ``agent_callback`` to call.

    A command can't establish a callable interface, so that contract is refused as written; the
    graph is what the kit serves for it, as with no command. Every one of these must hold, and
    any doubt returns None, which keeps the refusal: the interface is ``callable`` with
    ``fi.alk``; the command is not empty; it is not a framework server the kit already describes;
    no Compose selection and no Dockerfile; ``langgraph.json`` is at most 64 KB, has no ``http``
    or ``auth`` key, and declares one valid graph; no explicit ``interface.entrypoint``
    names the callable; and no module-level ``agent_callback`` is found (more than one keeps its
    own error).
    """
    graph = _callable_graph_route(source_root, run_folder, runtime)
    try:
        if (
            graph is None
            or _discover_callback_entrypoint(run_folder, input_policy=input_policy)
            is not None
        ):
            return None
    except (OSError, RuntimeError, ValueError):
        # BundleAuthorError is a RuntimeError: two callbacks keep their own error.
        return None
    return graph


def _callable_graph_route(
    source_root: Path, run_folder: Path, runtime: dict[str, Any]
) -> str | None:
    """The graph a ``callable`` interface with a command is served as, when it has no
    ``agent_callback``: every condition of ``_callable_graph_without_callback`` but the search
    for a callback."""
    interface = runtime.get("interface")
    if (
        not isinstance(interface, dict)
        or str(interface.get("kind") or "").strip().lower() != "callable"
        or str(interface.get("protocol") or "fi.alk") != "fi.alk"
        or not runtime.get("command")
        # An explicit module:callable entrypoint is what the build calls; no graph replaces it.
        or str(interface.get("entrypoint") or "").strip()
    ):
        return None
    if runtime.get("execution") == "compose" or runtime.get("compose_file") or runtime.get("service"):
        return None
    lookup = (
        source_root / runtime["source_subfolder"]
        if runtime.get("source_subfolder")
        else source_root
    )
    if any((lookup / name).is_file() for name in COMPOSE_FILE_NAMES):
        return None
    if (run_folder / "Dockerfile").is_file() or runtime.get("dockerfile"):
        return None
    if server_runtime(source_root, runtime) is not None:
        return None
    path = run_folder / "langgraph.json"
    try:
        if not path.is_file() or path.stat().st_size > _LANGGRAPH_JSON_LARGEST:
            return None
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, RecursionError, ValueError):
        return None
    if not isinstance(document, dict) or {"http", "auth"} & set(document):
        return None
    try:
        return _langgraph_entrypoint(run_folder)
    except (OSError, RuntimeError, ValueError):
        # BundleAuthorError is a RuntimeError: two graphs or an invalid one.
        return None


def _submitted_command(process: SourceProcess, command: list[str]) -> list[str]:
    """Run a contract argv inside the dependency environment selected for the source."""

    if not command:
        return list(process.run_command)
    normalized = _offline_uv_run_command(
        _offline_npx_command(server_command([str(item) for item in command]))
    )
    if normalized[0] in {"python", "python3", "python3.11", "python3.12", "python3.13"}:
        if process.run_command[:3] == ["uv", "run", "--no-sync"]:
            return [*process.run_command[:4], *normalized[1:]]
        return [process.run_command[0], *normalized[1:]]
    if (
        process.run_command[:3] == ["uv", "run", "--no-sync"]
        and Path(normalized[0]).name != "uv"
    ):
        return ["uv", "run", "--no-sync", *normalized]
    return normalized


def _persistent_adapter_environment(interface: Mapping[str, Any] | None) -> dict[str, str]:
    """The adapter settings of a ``mode='persistent'`` command: one process per conversation."""
    interface = interface or {}
    if interface.get("mode") != "persistent":
        return {}
    environment = {"ALK_SUBPROCESS_MODE": "persistent"}
    if interface.get("end_marker"):
        environment["ALK_SUBPROCESS_END_MARKER"] = str(interface["end_marker"])
    if interface.get("frames"):
        environment["ALK_SUBPROCESS_FRAMES"] = json.dumps(
            interface["frames"], separators=(",", ":"), sort_keys=True
        )
    return environment


def _subprocess_adapter_environment(
    command: list[str],
    command_input: CommandInput | None,
    interface: Mapping[str, Any] | None = None,
) -> dict[str, str]:
    """Compile sealed command argv and input spec without leaving ``{{...}}`` tokens in env."""
    if command_input is None or command_input.mode is CommandInputMode.STDIN_JSON:
        return {
            "ALK_SUBPROCESS_COMMAND": json.dumps(command),
            **_persistent_adapter_environment(interface),
        }
    if (interface or {}).get("mode") == "persistent":
        raise BundleAuthorError("runtime_persistent_mode_requires_stdin_json")
    if command_input.mode is CommandInputMode.STDIN_TEXT:
        return {
            "ALK_SUBPROCESS_COMMAND": json.dumps(command),
            "ALK_SUBPROCESS_INPUT": json.dumps(
                {"mode": CommandInputMode.STDIN_TEXT.value}
            ),
        }
    placeholder = (
        COMMAND_INPUT_FILE_PLACEHOLDER
        if command_input.mode is CommandInputMode.TEMP_FILE
        else COMMAND_MESSAGE_PLACEHOLDER
    )
    matched_indices = [
        index for index, token in enumerate(command) if token == placeholder
    ]
    if len(matched_indices) != 1 or matched_indices[0] < 1:
        raise BundleAuthorError(
            f"runtime_command_input_placeholder_invalid: expected one non-launcher {placeholder}"
        )
    arg_index = matched_indices[0]
    base_command = [*command[:arg_index], *command[arg_index + 1 :]]
    input_spec: dict[str, Any] = {
        "mode": command_input.mode.value,
        "arg_index": arg_index,
    }
    if command_input.mode is CommandInputMode.TEMP_FILE:
        input_spec["filename"] = command_input.resolved_filename
    return {
        "ALK_SUBPROCESS_COMMAND": json.dumps(base_command),
        "ALK_SUBPROCESS_INPUT": json.dumps(input_spec),
    }


def _managed_world_db() -> ManagedProcess:
    return ManagedProcess(
        name="world-db",
        engine=ManagedEngine.POSTGRES,
        version="16",
        user=ProcessUser.SVC_DATA,
    )


def declared_read_actions(tool_entrypoints: list[dict[str, Any]] | None) -> list[str]:
    """The world actions the contract declares read-only, named as the sealed routes are (`GET <resource>.{id}`):
    what the tool proxy logs as reads."""
    return sorted(
        {
            method_action(str(entry.get("method") or "POST"), world_action(endpoint))
            for entry in tool_entrypoints or []
            if isinstance(entry, dict)
            and entry.get("effect") == "read"
            and (endpoint := str(entry.get("endpoint") or "").strip("/"))
        }
    )


def _tool_proxy_process(read_actions: list[str] | None = None) -> SourceProcess:
    environment = {
        "PORT": "{{PORT_tool-proxy}}",
        "UPSTREAM_URL": "{{TOOLS_UPSTREAM_URL}}",
        "DATABASE_URL": "{{WORLD_DOOR_DATABASE_URL}}",
        "WORLD_RECORDS_DATABASE_URL": "{{WORLD_DATABASE_URL}}",
        # This world's worker channels, {token: worker id}, written by the runner.
        "WORKER_CHANNELS_FILE": "{{WORLD_DIR}}/worker-channels.json",
    }
    if read_actions:
        environment["READ_ACTIONS"] = ",".join(read_actions)
    return SourceProcess(
        name="tool-proxy",
        working_directory="generated/tool-proxy",
        source_origin="bundle",
        # The ALK interpreter carries the proxy's dependencies in both local and
        # hosted runtimes; its path is not necessarily /opt/alk-venv.
        run_command=[HARNESS_PYTHON, "proxy.py"],
        environment=environment,
        started_check=StartedCheck(port=True, timeout_seconds=180),
        user=ProcessUser.SVC_DOOR,
        depends_on=["tools-api", "world-db"],
    )


def _behind_tool_proxy(
    processes: list[ManagedProcess | SourceProcess],
    capabilities: dict[str, CapabilityV2],
    readiness: list[ReadinessProbeV2],
    control_name: str,
    read_actions: list[str] | None = None,
) -> list[ManagedProcess | SourceProcess]:
    """Put the evidence proxy in front of the `tools-api` process, so the agent reaches its tools through it."""
    processes = [*processes, _tool_proxy_process(read_actions)]
    # The target must not become eligible to start until the evidence proxy is ready.
    # Depending only on the upstream tools process leaves a race where the agent starts
    # with TOOLS_API_URL pointing at a port that has not been bound yet.
    rewritten: list[ManagedProcess | SourceProcess] = []
    for process in processes:
        if isinstance(process, SourceProcess) and process.name == control_name:
            dependencies = [
                "tool-proxy" if item == "tools-api" else item
                for item in process.depends_on
            ]
            if "tool-proxy" not in dependencies:
                dependencies.append("tool-proxy")
            process = process.model_copy(update={"depends_on": dependencies})
        rewritten.append(process)
    capabilities["tool_proxy"] = CapabilityV2(
        protocol=CapabilityProtocol.HTTP,
        service="tool-proxy",
        container_port=8080,
        configuration_name="TOOLS_API_URL",
    )
    readiness.append(
        ReadinessProbeV2(capability="tool_proxy", path="/health", timeout_seconds=180)
    )
    return rewritten


def _tool_service_process(source: Path, service: RuntimeToolService) -> SourceProcess:
    """The source's own tools server as the `tools-api` process, listening on its world's port where its command
    names one."""
    if _is_node("", list(service.command)):
        _reject_node_workdir_symlinks(source, service.workdir)
    component = _runtime_component(source, service.workdir)
    process = _plan_source_process(
        source,
        name="tools-api",
        root=component,
        entry=None,
        control=False,
        needs_secrets=False,
        port=service.port,
        environment={},
        run_override=list(service.command),
    )
    process = _consumable_source_process(process, _FI_TOOLS_PORT, "{{PORT_tools-api}}")
    return _python_component_command(
        source=source, component=component, process=process
    )


def _tool_actions(contract_body: dict[str, Any] | None) -> dict[str, str]:
    """Each service-backed tool's world action, as the tool proxy names it (the route it calls, dotted), mapped to the
    tool's own name: a route is often named otherwise (`<tool>` -> `<resource>/get`)."""
    return dict(_tool_routes(contract_body))


def _tool_routes(contract_body: dict[str, Any] | None) -> list[tuple[str, str]]:
    """Each service-backed tool entry's world action and the tool's own name, as the proxy names world actions."""
    contract = AgentContract.model_validate(contract_body or {})
    return [
        (method_action(entry.method, world_action(entry.endpoint)), entry.tool)
        for entry in contract.tool_entrypoints
        if entry.endpoint.strip()
    ]


def _worker_permissions(
    contract_body: dict[str, Any] | None,
) -> dict[str, dict[str, list[str]]]:
    """Each declared worker's allow-list, as the tool proxy names world actions: the method and the path its tool calls, dotted."""
    contract = AgentContract.model_validate(contract_body or {})
    routes = {tool: action for action, tool in _tool_routes(contract_body)}
    return {
        f"worker:{worker.id}": {
            "allow": sorted(
                {
                    routes.get(tool, tool)
                    for tool in worker.allowed_tools or worker.tools
                }
            )
        }
        for worker in contract.workers
    }


def _seal_tool_proxy(generated: Path, contract_body: dict[str, Any] | None) -> None:
    """The tool proxy as this bundle ships it: the proxy and the world's door it imports, the tool each route is, each
    declared worker's allow-list, and what this door enforces, so a runner never assumes more than it sealed."""
    generated.mkdir(parents=True)
    shutil.copy2(
        Path(__file__).with_name("tool_trace_proxy.py"), generated / "proxy.py"
    )
    shutil.copy2(Path(__file__).with_name("world_door.py"), generated / "world_door.py")
    # The tool each route is, so the log keeps the agent's own tool name beside the route.
    actions = _tool_actions(contract_body)
    if actions:
        (generated / "actions.json").write_text(
            json.dumps(actions, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
    # Only with declared workers, so a bundle without them seals exactly as before.
    permissions = _worker_permissions(contract_body)
    if permissions:
        (generated / "permissions.json").write_text(
            json.dumps(permissions, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
    (generated / DOOR_FILE).write_text(
        json.dumps(DOOR_CAPABILITIES, sort_keys=True) + "\n", encoding="utf-8"
    )


def door_outcome(
    plan: EnvironmentPlanV2, contract_body: dict[str, Any] | None
) -> dict[str, Any]:
    """Whether this build's world has a door in front of the agent's tools, and if not why, decided from the plan and
    the contract's tools (never a service's name): what the platform reads instead of working it out again."""
    names = {process.name for process in plan.processes}
    if "tool-proxy" in names:
        return {"present": True, "surface": "tool_proxy", **DOOR_CAPABILITIES}
    if WORLD_DOOR_PROCESS in names:
        # The workers the door stops at their deadline, as `with_in_process_workers` told it.
        told = next(
            (
                process.environment.get("ALK_WORLD_DOOR_WORKERS")
                for process in plan.processes
                if isinstance(process, SourceProcess)
                and process.name == plan.control_service
            ),
            None,
        )
        return {
            "present": True,
            "surface": "in_process",
            "workers": sorted(json.loads(told or "{}").values()),
        }
    # Only the tools' modes decide this: the rest of the contract is not checked here.
    modes = {
        ToolEntry.model_validate(one).mode
        for one in (contract_body or {}).get("tool_entrypoints") or []
        if isinstance(one, dict)
    }
    if "service" in modes:
        return {"present": False, "reason": "tool_service_not_fronted"}
    if modes & {"import", "construct"}:
        return {"present": False, "reason": "in_process_unbound"}
    return {"present": False, "reason": "no_tool_service"}


def _tools_behind_the_proxy(
    plan: EnvironmentPlanV2, contract_body: dict[str, Any]
) -> dict[str, Any]:
    """The contract as the trial reads it: a tool whose code calls a route of the shipped tool service runs, once that
    service is fronted, through the proxy, so it is the service's tool; one calling any other host stays the agent's.
    The same for a tool recorded `unreachable` (an object the kit cannot call, such as the OpenAI Agents SDK's
    `@function_tool`): what it does is the service route it calls, which the proxy fronts."""
    if not any(process.name == "tool-proxy" for process in plan.processes):
        return contract_body
    entries = contract_body.get("tool_entrypoints") or []
    elsewhere = _tools_on_another_service(contract_body)
    fronted = [
        # The proxy holds it: nothing the in-process door could not reach stays on it.
        {
            **{key: value for key, value in entry.items() if key != "door_unreached"},
            "mode": "service",
            "service": "tools-api",
        }
        if isinstance(entry, dict)
        and entry.get("mode") in ("import", "construct", "unreachable")
        and _calls_the_tool_service(str(entry.get("endpoint") or ""))
        and entry.get("tool") not in elsewhere
        else entry
        for entry in entries
    ]
    return (
        contract_body
        if fronted == entries
        else {**contract_body, "tool_entrypoints": fronted}
    )


def _tools_on_another_service(contract_body: dict[str, Any]) -> set[str]:
    """The tools the contract says call a service other than the shipped tool service: those a dependency lists in
    `used_by` that is reached through another address than the tool service's own (`runtime.tool_service`'s
    `url_environment`, or a worker's `address_env`). A bare route of theirs is that service's, never the proxy's."""
    runtime = (
        contract_body.get("runtime")
        if isinstance(contract_body.get("runtime"), dict)
        else {}
    )
    service = (
        runtime.get("tool_service")
        if isinstance(runtime.get("tool_service"), dict)
        else None
    )
    if not service or not service.get("url_environment"):
        return set()
    own = {str(service["url_environment"])} | {
        str(worker.get("address_env"))
        for worker in contract_body.get("workers") or []
        if isinstance(worker, dict) and worker.get("address_env")
    }
    return {
        str(tool)
        for listed in ("dependencies", "runtime_dependencies")
        for dependency in contract_body.get(listed) or []
        if isinstance(dependency, dict)
        and str(((dependency.get("reached") or {}).get("dsn_env")) or "")
        not in own | {""}
        for tool in dependency.get("used_by") or []
    }


def _calls_the_tool_service(endpoint: str) -> bool:
    """Whether an entry's endpoint is a route of the shipped tool service: a bare path, or an address on `tools-api`."""
    endpoint = endpoint.strip()
    if "://" in endpoint:
        return urlsplit(endpoint).hostname == "tools-api"
    return bool(endpoint)


def _with_worker_channels(
    plan: EnvironmentPlanV2, contract_body: dict[str, Any] | None
) -> EnvironmentPlanV2:
    """Point each separately wired worker's tool address at its own channel on the tool proxy, in the app's process and
    in the worker's own process when it has one, so the world attributes each worker's calls to it and applies its
    allow-list and deadline. Attributed, not isolated: a worker can still read the shared address or another channel."""
    if not any(process.name == "tool-proxy" for process in plan.processes):
        return plan
    contract = AgentContract.model_validate(contract_body or {})
    workers = contract.workers
    tool_service = (
        contract.runtime.tool_service if contract.runtime is not None else None
    )
    separate = [
        one for one in workers if one.binding == "separate" and one.address_env.strip()
    ]
    addresses = [one.address_env for one in separate]
    # Only a worker the world can name and tell apart gets a channel: one address read by two workers, or an id no
    # channel placeholder can carry, would hand one worker's calls to another (validation returns both to authoring).
    channelled = [
        one
        for one in separate
        if addresses.count(one.address_env) == 1
        and _CHANNEL_WORKER_ID.fullmatch(one.id)
    ]
    if not channelled:
        return plan

    def channel(one: Any) -> dict[str, str]:
        suffix = (
            tool_service.url_path
            if tool_service is not None
            and one.address_env == tool_service.url_environment
            else ""
        )
        return {
            one.address_env: f"{{{{TOOLS_API_URL}}}}/w/{{{{WORKER_CHANNEL_{one.id}}}}}{suffix}"
        }

    shared = {key: value for one in channelled for key, value in channel(one).items()}
    own = {
        one.process.strip(): channel(one) for one in channelled if one.process.strip()
    }
    processes = tuple(
        process.model_copy(
            update={
                "environment": {
                    **process.environment,
                    **(shared if process.name == plan.control_service else {}),
                    **own.get(process.name, {}),
                }
            }
        )
        if isinstance(process, SourceProcess)
        and (process.name == plan.control_service or process.name in own)
        else process
        for process in plan.processes
    )
    return replace(plan, processes=processes)


# The world's door for tools the agent runs in its own process (`in_process_door.py`).
WORLD_DOOR_PROCESS = "world-door"


def in_process_door_bindings(
    tool_entrypoints: list[dict[str, Any]] | None,
    language: str = "python",
    modes: Iterable[str] = ("import", "construct"),
) -> list[dict[str, str]]:
    """The contract tools a Python agent runs in its own process that the world's door can stand in front of: a
    module-level callable (`import`) or a method on an object the agent builds (`construct`). A tool in a tools
    service already has the proxy; one with no runnable seam has nothing to wrap. Tools that name one callable
    between them are left out (`tools_sharing_a_callable`)."""
    # Sharing is read across every in-process tool, whichever modes are asked for: the door binds them all.
    shared = tools_sharing_a_callable(in_process_callables(tool_entrypoints, language))
    return [item for item in in_process_callables(tool_entrypoints, language, modes) if item["name"] not in shared]


DOOR_UNREACHED_SHARED = "it names the same callable as another tool, so the world's door cannot tell their calls apart"


def tools_sharing_a_callable(named: list[dict[str, str]]) -> set[str]:
    """The tools whose entry names a callable another tool's entry names too (a factory that builds them both, say).
    The door holds a callable under one tool's name, so it would record that callable's calls as one of them and
    never record the other: none of them is bound."""
    tools: dict[tuple[str, str], set[str]] = {}
    for item in named:
        tools.setdefault((item["module"], item["callable"]), set()).add(item["name"])
    return {name for names in tools.values() if len(names) > 1 for name in names}


def in_process_callables(
    tool_entrypoints: list[dict[str, Any]] | None,
    language: str = "python",
    modes: Iterable[str] = ("import", "construct"),
) -> list[dict[str, str]]:
    """Each in-process tool of a Python agent (of `modes`) with the module and callable its entry names."""
    if str(language or "python").strip().lower() not in {"", "python", "py"}:
        return []
    bound = []
    for raw in tool_entrypoints or []:
        if not isinstance(raw, dict):
            continue
        try:
            entry = ToolEntry.model_validate(raw)
        except ValueError:
            continue
        if entry.mode in set(modes) and entry.module and entry.callable:
            bound.append(
                {"name": entry.tool, "module": entry.module, "callable": entry.callable}
            )
    return bound


_SCRIPT_RUN = r"(?<![^\s'\"])((?:\S*/)?python[0-9.]*)\s+({stem})\.py(?=[\s'\"]|$)"


def _runs_shell_command(command: Sequence[str]) -> bool:
    """`sh -c "..."` or `bash -lc "..."`: a shell given its command as the next arg,
    by `-c` alone or in a cluster of short options."""
    if len(command) < 3 or Path(command[0]).name not in {"sh", "bash"}:
        return False
    flag = command[1]
    return flag.startswith("-") and not flag.startswith("--") and "c" in flag[1:]


def run_bound_script_as_module(
    command: list[str],
    bound: list[dict[str, str]],
    environment: dict[str, str] | None = None,
) -> list[str]:
    """`python agent.py` as `python -m agent` when `agent` holds bound tools, so the door's import hook reaches them.
    Only where the two start the same; any other command is returned as it is."""
    if (environment or {}).get("PYTHONSAFEPATH"):
        return list(command)
    # `test` ships with Python though the list leaves it out.
    reserved = set(sys.stdlib_module_names) | set(sys.builtin_module_names) | {"test"}
    stems = {
        item["module"]
        for item in bound
        if item["module"].isidentifier() and item["module"] not in reserved
    }
    command = list(command)
    # Behind the harness's folder wrapper, the command it starts is the one rewritten.
    parts, _ = _unwrapped_start(command)
    head = command[: len(command) - len(parts)]
    for index, part in enumerate(parts[:-1]):
        script = parts[index + 1]
        if (
            Path(part).name.startswith("python")
            and script.endswith(".py")
            and script[:-3] in stems
        ):
            return [*head, *parts[: index + 1], "-m", script[:-3], *parts[index + 2 :]]
    if _runs_shell_command(parts):
        for stem in sorted(stems):
            pattern = _SCRIPT_RUN.format(stem=re.escape(stem))
            shelled = re.sub(pattern, rf"\1 -m {stem}", parts[2])
            if shelled != parts[2]:
                return [*head, *parts[:2], shelled, *parts[3:]]
    return command


DOOR_UNREACHED_SCRIPT = "the agent is started as a script, so the world's door cannot reach the tools it defines"
DOOR_UNREACHED_FACTORY = "it is created inside a function, so the world's door cannot reach it"
DOOR_SCRIPT_LAUNCHER = "in_process_door_bootstrap"


def _launcher_wrapped_script_index(parts: Sequence[str]) -> int | None:
    """Index of the ``.py`` script argument passed to ``-m in_process_door_bootstrap``."""
    for index in range(len(parts) - 2):
        if (
            parts[index] == "-m"
            and parts[index + 1] == DOOR_SCRIPT_LAUNCHER
            and parts[index + 2].endswith(".py")
        ):
            return index + 2
    return None


ENV_ASSIGN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*")


def _python_flag_cursor(tokens: Sequence[str], start: int = 1) -> int | None:
    """Index of the first script or ``-m`` operand after Python interpreter flags."""
    cursor = start
    while cursor < len(tokens):
        token = tokens[cursor]
        if token in {"-c", "--"}:
            return None
        if token == "-m" or (token.startswith("-m") and len(token) > 2):
            return cursor
        if token in _PYTHON_VALUE_FLAGS:
            cursor += 2
            continue
        if any(
            token.startswith(flag) and len(token) > len(flag)
            for flag in _PYTHON_VALUE_FLAGS
        ):
            cursor += 1
            continue
        if (
            token.startswith("-")
            and len(token) > 1
            and all(ch in _PYTHON_FLAGS for ch in token[1:])
        ):
            cursor += 1
            continue
        return cursor
    return None


def _python_bound_script_index(
    parts: Sequence[str], bound: list[dict[str, str]], folder: str
) -> int | None:
    """Index of a bound ``.py`` script started directly by a Python interpreter
    with no unknown command or environment-clearing wrapper running before it."""
    if len(parts) < 2:
        return None
    cursor = 0
    if Path(parts[0]).name == "env":
        cursor = 1
        while cursor < len(parts) and ENV_ASSIGN_RE.fullmatch(parts[cursor]):
            if parts[cursor].split("=", 1)[0] == "PYTHONPATH":
                return None
            cursor += 1
    if (
        cursor + 1 < len(parts)
        and Path(parts[cursor]).name == "uv"
        and parts[cursor + 1] == "run"
    ):
        cursor += 2
        while cursor < len(parts) and parts[cursor] in _UV_RUN_FLAGS:
            cursor += 1
    if cursor >= len(parts) - 1 or not _INTERPRETER.fullmatch(Path(parts[cursor]).name):
        return None
    cursor = _python_flag_cursor(parts, cursor + 1)
    if cursor is None:
        return None
    token = parts[cursor]
    if token == "-m" or token.startswith("-m"):
        return None
    if token.endswith(".py") and _bound_files([token], bound, folder):
        return cursor
    return None


_DOOR_SHELL_ENV_CLEAR_RE = re.compile(
    r"(?:^|[;&|(\n])\s*(?:\S*/)?env(?:\s+(?:--[a-z-]+(?:=\S+)?|-[A-Za-z0-9]+|-|[A-Za-z_][A-Za-z0-9_]*=\S+))*"
)
_DOOR_SHELL_SCRIPT_RE = re.compile(
    r"(?P<prefix>(?:\S*/)?python[0-9.]*(?:\s+(?:-[BObPdqsuv]+|-[WX]\s+\S+))*)\s+(?P<script>[^\s'\"#;&|)]+\.py)(?=[\s'\"#;&|)]|$)"
)
_SHELL_SAFE_ASSIGN_RE = re.compile(
    r"[A-Za-z_][A-Za-z0-9_]*=(?:'[^']*'|\"(?:[^\"\\$`]|\\.)*\"|[^\s'\"#;&|()$`<>]+)"
)
_SHELL_SAFE_CD_RE = re.compile(
    r"cd\s+(?:'[^']*'|\"(?:[^\"\\$`]|\\.)*\"|[^\s'\"#;&|()$`<>]+)\s*(?=&&|;|\n)"
)
_SHELL_SAFE_EXPORT_RE = re.compile(
    r"export(?:\s+[A-Za-z_][A-Za-z0-9_]*=(?:'[^']*'|\"(?:[^\"\\$`]|\\.)*\"|[^\s'\"#;&|()$`<>]+))+\s*(?=&&|;|\n)"
)
_SHELL_SAFE_ECHO_RE = re.compile(
    r"echo(?:\s+(?:'[^']*'|\"(?:[^\"\\$`]|\\.)*\"|[^\s'\"#;&|()$`<>]+))*\s*(?=&&|;|\n)"
)
_SHELL_SAFE_BARE_ASSIGNS_RE = re.compile(
    rf"{_SHELL_SAFE_ASSIGN_RE.pattern}(?:\s+{_SHELL_SAFE_ASSIGN_RE.pattern})*\s*(?=&&|;|\n)"
)


def _shell_clears_environment(shell_cmd: str) -> bool:
    """True when a shell command invokes ``env`` with ``-i``, ``--ignore-environment``, or ``-``."""
    for match in _DOOR_SHELL_ENV_CLEAR_RE.finditer(shell_cmd):
        tokens = match.group(0).lstrip(";&|(\n ").split()
        for token in tokens[1:]:
            if token in {"-i", "--ignore-environment", "-"} or (
                token.startswith("-") and not token.startswith("--") and "i" in token[1:]
            ):
                return True
    return False


def _consume_safe_heredoc_cat(shell_cmd: str, start: int) -> int | None:
    """Consume a literal ``cat <<EOF\\n...\\nEOF`` statement if present at ``start``."""
    match = re.match(
        r"cat\s+<<-?\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?[ \t]*\n",
        shell_cmd[start:],
    )
    if not match:
        return None
    delim = match.group(1)
    pos = start + match.end()
    length = len(shell_cmd)
    while pos < length:
        nl = shell_cmd.find("\n", pos)
        line_end = length if nl == -1 else nl
        if shell_cmd[pos:line_end].strip() == delim:
            return line_end + 1 if nl != -1 else length
        if "$(" in shell_cmd[pos:line_end] or "`" in shell_cmd[pos:line_end]:
            return None
        pos = line_end + 1 if nl != -1 else length
    return None


def _shell_command_script_insert_offset(
    shell_cmd: str, bound: list[dict[str, str]], folder: str
) -> int | None:
    """Return the character offset of the bound ``.py`` script inside ``shell_cmd``
    only when nothing unknown runs before Python (fail closed to unwrapped)."""
    length = len(shell_cmd)
    i = 0
    while i < length:
        # Skip whitespace and comments between statements.
        while i < length and shell_cmd[i] in " \t\r\n":
            i += 1
        if i >= length:
            return None
        if shell_cmd[i] == "#":
            nl = shell_cmd.find("\n", i)
            if nl == -1:
                return None
            i = nl + 1
            continue

        # Check for a safe direct python invocation with optional exec/command/env/VAR=VAL prefixes.
        probe = i
        while probe < length:
            lead = shell_cmd[probe:]
            exec_match = re.match(r"(?:exec|command)\s+", lead)
            if exec_match:
                probe += exec_match.end()
                continue
            env_match = re.match(r"(?:\S*/)?env(?:\s+|$)", lead)
            if env_match:
                after_env = probe + env_match.end()
                while after_env < length:
                    assign = _SHELL_SAFE_ASSIGN_RE.match(shell_cmd[after_env:])
                    if not assign:
                        break
                    after_env += assign.end()
                    while after_env < length and shell_cmd[after_env] in " \t":
                        after_env += 1
                # Any flag to env (-i, -u, --unset, -) stays at after_env and fails _DOOR_SHELL_SCRIPT_RE.
                probe = after_env
                continue
            assign_match = _SHELL_SAFE_ASSIGN_RE.match(lead)
            if assign_match and probe + assign_match.end() < length and shell_cmd[probe + assign_match.end()] in " \t":
                probe += assign_match.end()
                while probe < length and shell_cmd[probe] in " \t":
                    probe += 1
                continue
            uv_match = re.match(r"(?:\S*/)?uv\s+run\s+", lead)
            if uv_match:
                after_uv = probe + uv_match.end()
                while after_uv < length:
                    flag_match = re.match(r"--[a-z-]+(?=\s)", shell_cmd[after_uv:])
                    if not flag_match or flag_match.group(0) not in _UV_RUN_FLAGS:
                        break
                    after_uv += flag_match.end()
                    while after_uv < length and shell_cmd[after_uv] in " \t":
                        after_uv += 1
                probe = after_uv
                continue
            break

        py_match = _DOOR_SHELL_SCRIPT_RE.match(shell_cmd[probe:])
        if py_match:
            script_tok = py_match.group("script")
            if _bound_files([script_tok], bound, folder):
                return probe + py_match.start("script")
            return None

        # Otherwise allow only strictly known harmless statements before Python.
        cat_next = _consume_safe_heredoc_cat(shell_cmd, i)
        if cat_next is not None:
            i = cat_next
            continue

        advanced = None
        for safe_re in (_SHELL_SAFE_CD_RE, _SHELL_SAFE_EXPORT_RE, _SHELL_SAFE_ECHO_RE):
            m = safe_re.match(shell_cmd[i:])
            if m:
                advanced = i + m.end()
                break
        if advanced is None:
            # Bare assignment statement: VAR=VAL; or VAR=VAL &&
            bare = _SHELL_SAFE_BARE_ASSIGNS_RE.match(shell_cmd[i:])
            if bare:
                advanced = i + bare.end()
        if advanced is None:
            # Unknown command (`.`, `source`, `eval`, `set`, `./entry.sh`, `env -i`, etc.):
            # stop wrapping so the agent starts normally as on dev.
            return None

        i = advanced
        if shell_cmd[i : i + 2] == "&&":
            i += 2
        elif i < length and shell_cmd[i] in ";\n":
            i += 1
        else:
            return None
    return None


def wrap_bound_script_for_door(
    command: list[str],
    bound: list[dict[str, str]],
    environment: dict[str, str] | None = None,
) -> list[str]:
    """Wrap a script-started bound agent with ``-m in_process_door_bootstrap``
    so the world door decorates bound tools while preserving ``__main__``."""
    _ = environment
    command = list(command)
    if not bound:
        return command
    parts, folder = _unwrapped_start(command)
    head = command[: len(command) - len(parts)]
    if _launcher_wrapped_script_index(parts) is not None:
        return command
    script_idx = _python_bound_script_index(parts, bound, folder)
    if script_idx is not None:
        return [
            *head,
            *parts[:script_idx],
            "-m",
            DOOR_SCRIPT_LAUNCHER,
            *parts[script_idx:],
        ]
    if _runs_shell_command(parts):
        shell_cmd = parts[2]
        if f"-m {DOOR_SCRIPT_LAUNCHER}" in shell_cmd:
            return command
        if "PYTHONPATH" in shell_cmd or _shell_clears_environment(shell_cmd):
            return command
        insert_at = _shell_command_script_insert_offset(shell_cmd, bound, folder)
        if insert_at is not None:
            rewritten = (
                shell_cmd[:insert_at]
                + f"-m {DOOR_SCRIPT_LAUNCHER} "
                + shell_cmd[insert_at:]
            )
            return [*head, *parts[:2], rewritten, *parts[3:]]
    return command


def _unwrapped_start(command: Sequence[str]) -> tuple[list[str], str]:
    """The command the source-process wrapper starts, and the folder it starts it
    in; any other command as it is, in its own folder (`.`)."""
    head = len(_SOURCE_PROCESS_WRAPPER)
    if tuple(command[:head]) == _SOURCE_PROCESS_WRAPPER and len(command) > head + 1:
        return list(command[head + 1 :]), str(command[head])
    return list(command), "."


def _bound_files(
    tokens: Sequence[str], bound: list[dict[str, str]], folder: str = "."
) -> set[str]:
    """The bound modules whose file is one of `tokens`: named from where the command
    starts and, for a command started in a folder below the build root, from that
    root too."""
    prefix = "" if folder in {"", "."} else folder.strip("/").replace("/", ".") + "."
    started = set()
    for token in tokens:
        if not token.endswith(".py"):
            continue
        dotted = token[:-3].lstrip("./").replace("/", ".")
        for name in {dotted, prefix + dotted}:
            started.update(
                item["module"]
                for item in bound
                if name == item["module"] or name.endswith("." + item["module"])
            )
    return started


@dataclass(frozen=True)
class _StartTree:
    """Where compose finds the files a start under route mode loads: the agent's
    source root, the folder the start runs in, and the folders the source check
    names a tool's module from (`named_from`: the job's agent folder, when it names
    one, and the source root, each with its `src`), all resolved."""

    source: Path
    start: Path
    named_from: tuple[Path, ...] = ()

    @property
    def roots(self) -> tuple[Path, ...]:
        """The folders the source check names a tool's module from, in its order."""
        return self.named_from or (self.source, self.source / "src")

    def below(self, folder: str) -> _StartTree:
        """The tree of a command the harness's wrapper starts in `folder`."""
        if folder in {"", "."}:
            return self
        return replace(self, start=(self.start / folder).resolve())


def _module_files(module: str, base: Path) -> set[Path]:
    """The files `module` names under `base`, resolved: its own `.py` file or its
    package's `__init__.py`."""
    parts = module.split(".")
    if not all(part.isidentifier() for part in parts):
        return set()
    named = base.joinpath(*parts)
    found: set[Path] = set()
    for candidate in (named.with_suffix(".py"), named / "__init__.py"):
        try:
            if candidate.is_file():
                found.add(candidate.resolve())
        except (OSError, RuntimeError, ValueError):
            continue
    return found


def _bound_module_files(
    bound: list[dict[str, str]],
    tree: _StartTree,
    later: tuple[Path, ...] = (),
) -> dict[Path, set[str]]:
    """The bound modules by their files: each taken only from the first folder that
    has a file for it, of the start folder (as Python finds it there) and the
    folders the source check reads (`tree.roots`, in its order), as the door's hook
    stops at the nearest folder where the name is a file. Each folder in `later` (a
    folder a server's options put first on `sys.path`) adds its own file for the
    name as well, since the server's process imports the bound name from there."""
    files: dict[Path, set[str]] = {}
    for item in bound:
        module = item["module"]
        for base in (tree.start, *tree.roots):
            found = _module_files(module, base)
            for file in found:
                files.setdefault(file, set()).add(module)
            if found:
                break
        for base in later:
            for file in _module_files(module, base):
                files.setdefault(file, set()).add(module)
    return files


def _is_bound_file(
    script: str, bound: list[dict[str, str]], tree: _StartTree | None
) -> bool:
    """Whether `script`, found from the start folder, is a bound module's file."""
    if tree is None:
        return False
    try:
        started = (tree.start / script).resolve()
    except (OSError, RuntimeError):
        return False
    return started in _bound_module_files(bound, tree)


def _misnamed_bound_import(
    module: str,
    bound: list[dict[str, str]],
    tree: _StartTree,
    start: Path | None = None,
) -> str:
    """Why importing `module` from the start folder, or from `start` (a folder a
    server's options name), loads a bound module's file under a name the door is
    not bound to; empty when it doesn't. The bound modules' files are read from the
    start folder as given, which the door's hook fixes when it is installed, before
    a server changes into another; `start`'s own file for each bound name is added
    to them, as the server's process imports the bound name from there."""
    later: tuple[Path, ...] = () if start is None else (start,)
    files = _bound_module_files(bound, tree, later)
    for file in sorted(_module_files(module, start or tree.start)):
        others = files.get(file, set()) - {module}
        if others:
            return (
                f"it imports the file of bound module {min(others)} as {module}, a "
                "name the door is not bound to"
            )
    return ""


def _named_above_start(bound: list[dict[str, str]], tree: _StartTree) -> str:
    """Why a bound module named from a folder above the one the agent starts in is
    imported there under another name; empty when none is."""
    above = [
        base
        for base in tree.roots
        if base != tree.start and tree.start.is_relative_to(base)
    ]
    for item in bound:
        module = item["module"]
        if not above or _module_files(module, tree.start):
            continue
        for base in above:
            files = _module_files(module, base)
            if any(file.is_relative_to(tree.start) for file in files):
                return (
                    f"bound module {module} is named from a folder above the one the "
                    "agent starts in, where Python imports its file under another name"
                )
    return ""


_APP_MODULE = re.compile(r"([A-Za-z_][\w.]*):")
# Server options that move the folder a server imports `module:app` from: gunicorn
# changes into `--chdir` and puts it and each of `--pythonpath` (comma-separated) on
# `sys.path`; uvicorn puts `--app-dir` there.
_IMPORT_FOLDER_OPTIONS = ("--chdir", "--app-dir", "--pythonpath")
# The servers those options are read for when started as `python -m <server>`
# (uvicorn and gunicorn also as their own programs): any other module's arguments
# are its own.
_APP_SERVERS = frozenset({"gunicorn", "uvicorn", "hypercorn"})


def _import_folders(arguments: Sequence[str]) -> tuple[list[str], str]:
    """The folders, below the start folder, a server given `arguments` imports
    `module:app` from (the start folder first), and why compose can't place one of
    them; empty when it can."""
    folders = ["."]
    index = 0
    while index < len(arguments):
        option, joined, value = arguments[index].partition("=")
        index += 1
        if option not in _IMPORT_FOLDER_OPTIONS:
            continue
        if not joined:
            value = arguments[index] if index < len(arguments) else ""
            index += 1
        named = value.split(",") if option == "--pythonpath" else [value]
        for folder in named:
            if not folder or folder.startswith("/") or ".." in folder.split("/"):
                return [], (
                    f"it gives {option} {folder or 'no folder'}, a folder compose "
                    "can't place in the agent's source"
                )
            folders.append(folder)
    return folders, ""


def _app_module_refusal(
    arguments: Sequence[str],
    bound: list[dict[str, str]],
    tree: _StartTree,
    *,
    server: bool = True,
) -> str:
    """`_misnamed_bound_import` for each `module:app` a start is given, from each
    folder it imports the app from: for a `server`, the folders its options name;
    for any other start, the start folder only. The bound modules' files stay those
    of the start folder, where the door's hook reads them first, and each option
    folder adds its own file for a bound name."""
    folders, refusal = _import_folders(arguments) if server else (["."], "")
    if refusal:
        return refusal
    for argument in arguments:
        named = _APP_MODULE.match(argument)
        if not named:
            continue
        for folder in folders:
            moved = tree.below(folder)
            if folder != "." and not moved.start.is_relative_to(tree.source):
                return (
                    f"it imports the app from {folder}, a folder compose can't place "
                    "in the agent's source"
                )
            start = None if folder == "." else moved.start
            if refusal := _misnamed_bound_import(named[1], bound, tree, start):
                return refusal
    return ""


def _fastapi_refusal(arguments: Sequence[str], tree: _StartTree | None) -> str:
    """`route_start_refusal` for `fastapi` given `arguments`: `run` or `dev` with a
    file in the start folder, imported by the file's name."""
    command = arguments[0] if arguments else ""
    if command not in {"run", "dev"}:
        return "compose can't tell how fastapi starts the agent"
    path = arguments[1] if len(arguments) > 1 else ""
    if not re.fullmatch(r"(?:\./)?\w+\.py", path):
        return (
            f"it gives fastapi {command} {path or 'no file'}; give it a file in the "
            "start folder"
        )
    # fastapi-cli walks up from the file through each folder with an `__init__.py`
    # and imports it under the package-qualified name, which the door is not bound
    # to; a file in a folder without one is imported by its own name.
    package = tree is not None and (tree.start / "__init__.py").is_file()
    if package or Path(path).stem == "__init__":
        return (
            f"it gives fastapi {command} a file in a package, which fastapi imports "
            "under a package-qualified name the door is not bound to"
        )
    return ""


def _modules_started_as_scripts(
    command: Sequence[str], bound: list[dict[str, str]]
) -> set[str]:
    """The bound modules the command starts by their file path: run as `__main__`, never imported, out of the door's
    reach."""
    parts, folder = _unwrapped_start(command)
    if _runs_shell_command(parts):
        try:
            split = shlex.split(parts[2])
        except ValueError:
            split = parts[2].split()
        # The shell's own arguments follow its command string: `"$@"` runs them.
        parts = [*parts[:2], *split, *parts[3:]]
    wrapped = _launcher_wrapped_script_index(parts)
    if wrapped is not None:
        parts = [*parts[:wrapped], *parts[wrapped + 1 :]]
    return _bound_files(parts, bound, folder)


# The start commands compose reads to the end under route mode.
ROUTE_START_FORMS = (
    "python -m <module>, python <script>.py, uv run python ..., "
    "uvicorn <module>:<app>, gunicorn <module>:<app> or fastapi run <file>.py, "
    "optionally after exec or env NAME=value, alone or as the one command of "
    "sh -c or bash -lc"
)
_INTERPRETER = re.compile(r"python[0-9.]*")
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
# Python options that change neither where its hook is found nor what runs first.
_PYTHON_FLAGS = frozenset("BObPdqsuv")
# Python options that take a value, given next or joined.
_PYTHON_VALUE_FLAGS = ("-W", "-X")
# Shell text that runs another command, or substitutes one into this one.
_SHELL_PUNCTUATION = (";", "&", "|", "$(", "`", "\n")
# Modules that run a file they are given as `__main__`.
_SCRIPT_RUNNERS = frozenset(
    {"runpy", "pdb", "cProfile", "profile", "trace", "coverage"}
)
# Modules that start another command, or import the app under a name compose can't
# see, as `python -m <module>`: refused as their own commands are.
_LAUNCHER_MODULES = (
    "chainlit",
    "dotenv",
    "flask",
    "google.adk",
    "hatch",
    "pdm",
    "pipenv",
    "poetry",
    "streamlit",
    "uv",
)
_UV_RUN_FLAGS = frozenset({"--no-sync", "--frozen", "--locked", "--offline"})
_SCRIPT_PATH = re.compile(r"[\w./-]+\.py")
_PASSES_BOUND_FILE = "it passes a bound module's file on, to run outside the door"


def _assignment_refusal(token: str) -> str:
    variable = token.partition("=")[0]
    if variable == "PYTHONPATH" or variable.startswith("ALK_"):
        return f"it sets {variable} itself, which can keep the door's hook from loading"
    return ""


def _adapter_refusal(
    code: str | None,
    bound: list[dict[str, str]],
    environment: dict[str, str] | None,
    folder: str = ".",
    tree: _StartTree | None = None,
) -> str:
    """`python -c` is read only when it is one of the kit's own adapters, each of
    which imports the agent by its module name or starts the command it is given, in
    the folder the adapter runs in (`folder` below the build root, `tree`)."""
    if code in (_callback_adapter_source(), _langgraph_adapter_source()):
        return ""
    if code == _asgi_adapter_source():
        target = (environment or {}).get("ALK_ASGI_TARGET", "")
        try:
            extra_args = json.loads((environment or {}).get("ALK_ASGI_ARGS", "[]"))
        except ValueError:
            extra_args = []
        if not isinstance(extra_args, list):
            extra_args = []
        if tree is None or not target:
            return ""
        return _app_module_refusal([target, *map(str, extra_args)], bound, tree)
    if code == _mcp_adapter_source():
        env_key = "ALK_MCP_COMMAND"
    elif code == _subprocess_adapter_source():
        env_key = "ALK_SUBPROCESS_COMMAND"
    elif code == _streamlit_adapter_source():
        env_key = "ALK_STREAMLIT_COMMAND"
    else:
        return "it runs python -c code, which compose can't read"
    try:
        started = json.loads((environment or {}).get(env_key, ""))
    except ValueError:
        started = None
    if not isinstance(started, list) or not all(
        isinstance(part, str) for part in started
    ):
        return "the command its adapter starts can't be read"
    # Its command is read without the environment, so a command that starts this
    # adapter again is refused rather than read again.
    return _start_refusal(started, bound, None, folder, tree)


def _python_start_refusal(
    arguments: Sequence[str],
    bound: list[dict[str, str]],
    folder: str,
    environment: dict[str, str] | None,
    tree: _StartTree | None = None,
) -> str:
    """`route_start_refusal` for the arguments a Python interpreter is given."""
    index = 0
    while index < len(arguments) and arguments[index] not in {"", "-"}:
        flag = arguments[index]
        if not flag.startswith("-"):
            break
        if flag == "-m":
            module = arguments[index + 1] if index + 1 < len(arguments) else ""
            if not all(part.isidentifier() for part in module.split(".")):
                return "it gives python -m no module name compose can read"
            if module.split(".")[0] in _SCRIPT_RUNNERS:
                return f"python -m {module} runs a file it is given as __main__"
            rest = arguments[index + 2 :]
            if module in {"fastapi", "fastapi_cli"}:
                return _fastapi_refusal(rest, tree)
            if any(
                module == one or module.startswith(one + ".")
                for one in _LAUNCHER_MODULES
            ):
                return f"compose can't tell how python -m {module} starts the agent"
            if _bound_files(rest, bound, folder):
                return _PASSES_BOUND_FILE
            if tree is None:
                return ""
            if refusal := _misnamed_bound_import(module, bound, tree):
                return refusal
            server = module.split(".")[0] in _APP_SERVERS
            return _app_module_refusal(rest, bound, tree, server=server)
        if flag == "-c":
            if index + 2 == len(arguments):
                return _adapter_refusal(
                    arguments[index + 1], bound, environment, folder, tree
                )
            if (
                index + 3 == len(arguments)
                and arguments[index + 1] == _callback_adapter_source()
                and arguments[index + 2] == _langgraph_adapter_source()
            ):
                return ""
            return "it runs python -c code, which compose can't read"
        if flag in _PYTHON_VALUE_FLAGS:
            index += 2
            continue
        if flag[:2] in _PYTHON_VALUE_FLAGS:
            index += 1
            continue
        if flag.startswith("--") or not set(flag[1:]) <= _PYTHON_FLAGS:
            if set(flag[1:]) & set("EIS"):
                return (
                    f"it gives python {flag}, which starts Python without the "
                    "door's hook"
                )
            return f"it gives python the option {flag}, which compose can't read"
        index += 1
    if index >= len(arguments):
        return "it starts python without a module or a script"
    script = arguments[index]
    if (
        not _SCRIPT_PATH.fullmatch(script)
        or script.startswith("/")
        or ".." in script.split("/")
    ):
        return f"it starts python on {script}, which compose can't map to a module"
    if _bound_files([script], bound, folder) or _is_bound_file(script, bound, tree):
        return (
            "it starts a bound module from its file, where the door never reaches "
            "its tools"
        )
    if _bound_files(arguments[index + 1 :], bound, folder):
        return _PASSES_BOUND_FILE
    return ""


def route_start_refusal(
    command: Sequence[str],
    bound: list[dict[str, str]],
    environment: dict[str, str] | None = None,
    *,
    source: Path | None = None,
    working_directory: str = ".",
    subfolder: str | None = None,
) -> str:
    """Why compose can't show that the world's door reaches the bound tools from
    `command`, an agent's start under route mode; empty when it can.

    Only a start read to the end is accepted: one Python interpreter or one launcher
    that imports the app by its module name (`ROUTE_START_FORMS`). Anything else
    (another shell, a wrapper script, more than one shell command, `python -c` code)
    may run a bound module from its file or start Python without the door's hook, so
    it is refused. The source-process wrapper is seen through first.

    Given the agent's `source` and the folder below it the command starts in
    (`working_directory`), the files the start loads are compared with the bound
    modules' files as well as by name: a bound module's file started as a script, or
    imported under a name the door is not bound to, is refused. A job's agent
    `subfolder` is read as the source check reads it: a module is named from that
    folder first."""
    tree: _StartTree | None = None
    if source is not None:
        root = Path(source).resolve()
        named_from: tuple[Path, ...] = ()
        if isinstance(subfolder, str) and subfolder:
            try:
                folder = agent_folder(root, subfolder)
            except (SubfolderNotFound, OSError):
                pass  # The folder check reports this.
            else:
                named_from = (folder, folder / "src")
        tree = _StartTree(
            root,
            (root / working_directory).resolve(),
            (*named_from, root, root / "src"),
        )
    return _start_refusal(command, bound, environment, ".", tree)


def _start_refusal(
    command: Sequence[str],
    bound: list[dict[str, str]],
    environment: dict[str, str] | None,
    folder: str,
    tree: _StartTree | None,
) -> str:
    """`route_start_refusal` for `command` started in `folder` below the build root,
    and in `tree`'s start folder when compose has the source."""
    argv, inner = _unwrapped_start(command)
    folder = (Path(folder) / inner).as_posix()
    if tree is not None:
        tree = tree.below(inner)
        if refusal := _named_above_start(bound, tree):
            return refusal
    shelled = False
    while argv:
        name = Path(argv[0]).name
        if name in {"sh", "bash"} and not shelled:
            # One shell, given one command string and nothing after it.
            if len(argv) != 3 or argv[1] not in {"-c", "-lc"}:
                return (
                    "it starts a shell with options or arguments besides one -c command"
                )
            if any(mark in argv[2] for mark in _SHELL_PUNCTUATION):
                return "its shell command runs or substitutes more than one command"
            try:
                argv = shlex.split(argv[2])
            except ValueError:
                return "its shell command can't be split into arguments"
            shelled = True
        elif shelled and argv[0] == "exec":
            argv = argv[1:]
        elif name == "env":
            if len(argv) > 1 and argv[1].startswith("-"):
                return (
                    f"it gives env the option {argv[1]}, which can clear the "
                    "door's environment"
                )
            argv = argv[1:]
            while argv and _ASSIGNMENT.match(argv[0]):
                if refusal := _assignment_refusal(argv[0]):
                    return refusal
                argv = argv[1:]
        elif shelled and _ASSIGNMENT.match(argv[0]):
            if refusal := _assignment_refusal(argv[0]):
                return refusal
            argv = argv[1:]
        elif name == "uv" and argv[1:2] == ["run"]:
            argv = argv[2:]
            while argv and argv[0].startswith("-"):
                if argv[0] not in _UV_RUN_FLAGS:
                    return (
                        f"it gives uv run the option {argv[0]}, which compose "
                        "can't read"
                    )
                argv = argv[1:]
        else:
            break
    if not argv:
        return "it runs nothing compose can read"
    program = Path(argv[0]).name
    if _INTERPRETER.fullmatch(program):
        return _python_start_refusal(argv[1:], bound, folder, environment, tree)
    if program in {"uvicorn", "gunicorn"}:
        # Each imports the app by its module name, through the door's import hook.
        if _bound_files(argv[1:], bound, folder):
            return (
                f"it passes a bound module's file to {program}, which takes a "
                "module name"
            )
        return "" if tree is None else _app_module_refusal(argv[1:], bound, tree)
    if program == "fastapi":
        # It imports a file in the start folder by the file's name, through the door's
        # import hook, unless that folder is a package; a file in a folder below is
        # imported under a name that depends on the packages around it.
        return _fastapi_refusal(argv[1:], tree)
    return f"compose can't tell how {program} starts the agent"


def _entry_key(entry: Mapping[str, Any]) -> tuple[str, str, str]:
    return (str(entry.get("tool") or ""), str(entry.get("module") or ""), str(entry.get("callable") or ""))


def _carried_factory_unreached(
    sealed: Mapping[str, Any],
    tool_entrypoints: list[dict[str, Any]] | None,
) -> set[str]:
    """Sealed factory-created tools that still name the same module and callable on reseal."""
    prior = {
        _entry_key(entry)
        for entry in sealed.get("tool_entrypoints") or []
        if isinstance(entry, Mapping) and entry.get("door_unreached") == DOOR_UNREACHED_FACTORY
    }
    return {
        str(entry["tool"])
        for entry in tool_entrypoints or []
        if isinstance(entry, Mapping) and _entry_key(entry) in prior
    }


def factory_unreached_tools(contract_body: Mapping[str, Any], source: Path | None) -> list[str]:
    """The tools the source proves are only ever made inside a function, so no import of their module gives the door
    the object the agent calls. A tool is named only when its module provably never binds the callable's name when it
    runs: where it may, the door may find that binding by attribute and hold it, whatever a same-named nested ``def``
    suggests, and the tool is left unmarked as before. The mark is a build-time estimate that errs towards no mark.
    Empty with no source."""
    if source is None or not source.is_dir():
        return []
    contract = AgentContract.model_validate(contract_body)
    factory = {
        name for name, verdict in tool_bindings(contract, source).items() if verdict.code is Binding.FACTORY_CREATED
    }
    if not factory:
        return []
    bases = contract_search_bases(contract, source)
    written = module_attribute_writes(source)
    may_be_held = {
        entry.tool
        for entry in contract.tool_entrypoints
        if entry.tool in factory
        and not python_module_never_binds(
            source, bases, entry.module, entry.callable.strip().partition(".")[0], written
        )
    }
    return sorted(factory - may_be_held)


def door_unreached_tools(
    processes: Sequence[Any],
    control_service: str,
    tool_entrypoints: list[dict[str, Any]] | None,
    language: str,
    *,
    factory: Iterable[str] = (),
) -> dict[str, str]:
    """The in-process tools the world's door is bound to but cannot reach, by tool name, with why. Empty when the
    bundle has no door."""
    if not any(
        getattr(process, "name", None) == WORLD_DOOR_PROCESS for process in processes
    ):
        return {}
    bound = in_process_door_bindings(tool_entrypoints, language)
    bound_names = {item["name"] for item in bound}
    unreached = {
        **dict.fromkeys(sorted(set(factory) & bound_names), DOOR_UNREACHED_FACTORY),
        **dict.fromkeys(
            sorted(tools_sharing_a_callable(in_process_callables(tool_entrypoints, language))),
            DOOR_UNREACHED_SHARED,
        ),
    }
    for process in processes:
        if isinstance(process, SourceProcess) and process.name == control_service:
            scripts = _modules_started_as_scripts(process.run_command, bound)
            return {
                **unreached,
                **{item["name"]: DOOR_UNREACHED_SCRIPT for item in bound if item["module"] in scripts},
            }
    return unreached


def with_door_unreached(
    contract: dict[str, Any], unreached: dict[str, str]
) -> dict[str, Any]:
    """The contract with each tool entry saying whether the door is bound to it but out of reach (`door_unreached`)."""
    entries = []
    for entry in contract.get("tool_entrypoints") or []:
        if isinstance(entry, dict):
            entry = {
                key: value for key, value in entry.items() if key != "door_unreached"
            }
            if unreached.get(str(entry.get("tool") or "")):
                entry["door_unreached"] = unreached[str(entry["tool"])]
        entries.append(entry)
    return (
        {**contract, "tool_entrypoints": entries}
        if "tool_entrypoints" in contract
        else dict(contract)
    )


def declared_read_tools(tool_entrypoints: list[dict[str, Any]] | None) -> list[str]:
    """The tools the contract declares read-only, by name: what the in-process door logs as reads."""
    return sorted(
        {
            str(entry.get("tool"))
            for entry in tool_entrypoints or []
            if isinstance(entry, dict)
            and entry.get("effect") == "read"
            and entry.get("tool")
        }
    )


def _world_door_process(read_tools: list[str]) -> SourceProcess:
    environment = {
        "PORT": "{{PORT_world-door}}",
        "DATABASE_URL": "{{WORLD_DOOR_DATABASE_URL}}",
        "WORLD_RECORDS_DATABASE_URL": "{{WORLD_DATABASE_URL}}",
    }
    if read_tools:
        environment["READ_ACTIONS"] = ",".join(read_tools)
    return SourceProcess(
        name=WORLD_DOOR_PROCESS,
        working_directory="generated/world-door",
        source_origin="bundle",
        run_command=[HARNESS_PYTHON, "server.py"],
        environment=environment,
        started_check=StartedCheck(port=True, timeout_seconds=180),
        user=ProcessUser.SVC_DOOR,
        depends_on=["world-db"],
    )


def with_in_process_door(
    plan: EnvironmentPlanV2,
    tool_entrypoints: list[dict[str, Any]] | None,
    language: str = "python",
    environment_needs: Sequence[str] = (),
) -> EnvironmentPlanV2:
    """The plan with the world's door in front of the tools the agent runs in its own process: a door process on the
    world's database, its address and the bound tools in the agent's environment, and the agent started after it. A
    plan whose tools sit behind the tool proxy, with no world database, a desktop surface, or nothing to bind, is
    returned as it is."""
    if any(
        str(need).strip().lower() == "desktop" for need in (environment_needs or ())
    ):
        return plan
    names = {process.name for process in plan.processes}
    bound = in_process_door_bindings(tool_entrypoints, language)
    if (
        not bound
        or not plan.control_service
        or "tool-proxy" in names
        or WORLD_DOOR_PROCESS in names
        or "world-db" not in names
    ):
        return plan
    processes: list[ManagedProcess | SourceProcess] = []
    for process in plan.processes:
        if isinstance(process, SourceProcess) and process.name == plan.control_service:
            environment = {
                **process.environment,
                "ALK_WORLD_DOOR_URL": "{{ALK_WORLD_DOOR_URL}}",
            }
            # Its own list: the tool trace's bindings also turn on its call records, which this process may not keep.
            environment["ALK_WORLD_DOOR_BINDINGS"] = json.dumps(bound, sort_keys=True)
            depends = [
                *process.depends_on,
                *(
                    []
                    if WORLD_DOOR_PROCESS in process.depends_on
                    else [WORLD_DOOR_PROCESS]
                ),
            ]
            run = run_bound_script_as_module(
                process.run_command, bound, process.environment
            )
            if run == list(process.run_command):
                run = wrap_bound_script_for_door(
                    run, bound, process.environment
                )
            process = process.model_copy(
                update={
                    "environment": environment,
                    "depends_on": depends,
                    "run_command": run,
                }
            )
        processes.append(process)
    processes.append(_world_door_process(declared_read_tools(tool_entrypoints)))
    return replace(
        plan,
        processes=tuple(processes),
        capabilities={
            **plan.capabilities,
            "world_door": CapabilityV2(
                protocol=CapabilityProtocol.HTTP,
                service=WORLD_DOOR_PROCESS,
                container_port=8080,
                configuration_name="ALK_WORLD_DOOR_URL",
            ),
        },
        readiness=(
            *plan.readiness,
            ReadinessProbeV2(
                capability="world_door", path="/health", timeout_seconds=180
            ),
        ),
    )


def with_in_process_workers(
    plan: EnvironmentPlanV2, contract_body: dict[str, Any] | None
) -> EnvironmentPlanV2:
    """The plan with the in-process door told which of the agent's workers run in its own process, by the name its
    framework gives each, so it can stop one at its deadline. A plan with no such door is returned as it is."""
    if not any(process.name == WORLD_DOOR_PROCESS for process in plan.processes):
        return plan
    named = {
        worker.name: worker.id
        for worker in AgentContract.model_validate(contract_body or {}).workers
        if worker.name.strip() and not worker.process.strip()
    }
    if not named:
        return plan
    processes = tuple(
        process.model_copy(
            update={
                "environment": {
                    **process.environment,
                    "ALK_WORLD_DOOR_WORKERS": json.dumps(named, sort_keys=True),
                }
            }
        )
        if isinstance(process, SourceProcess) and process.name == plan.control_service
        else process
        for process in plan.processes
    )
    return replace(plan, processes=processes)


def _world_served_tools(authoring: Path | None) -> set[str]:
    """Tool names that `world-mcp` will serve for this bundle: the world's authored tools and handlers."""
    served: set[str] = set()
    if authoring is None:
        return served
    from .releases import TOOLS as RELEASE_TOOLS_FILE

    tools_file = authoring / RELEASE_TOOLS_FILE
    if tools_file.is_file():
        try:
            raw_tools = json.loads(tools_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw_tools = []
        if isinstance(raw_tools, list):
            for entry in raw_tools:
                if isinstance(entry, Mapping):
                    name = str(entry.get("name") or "").strip()
                    if name:
                        served.add(name)
    for candidate in (authoring / "world" / "handlers", authoring / "handlers"):
        if candidate.is_dir():
            served.update(
                path.stem for path in candidate.glob("*.py") if path.is_file()
            )
            break
    return served


def unstartable_stdio_servers(
    source: Path,
    run_command: Sequence[str],
    working_directory: str,
    contract: Mapping[str, Any],
    language: str,
    *,
    browser_only: bool = False,
) -> tuple[Any, dict[str, dict[str, str]], list[dict[str, str]]]:
    """The stdio servers of the agent's `.mcp.json` the sandbox can't start (`sandbox_cannot_start`), each with the
    contract tools it serves (the name the agent sees -> the contract's), with the plan they come from and the
    agent's door bindings. The plan is None, and nothing is listed, when there is no file to plan or it can't be
    read. The one reading for authoring the bundle and for deciding which tools stay the agent's own."""
    from .mcp_stdio_plan import (
        adopted_stdio_tools,
        is_browser_only,
        mcp_dependency_tools,
        plan_process_stdio_servers,
        unstartable_servers,
    )

    agent_tools = [
        str(tool.get("name") or "").strip()
        for tool in (contract.get("tools") or [])
        if isinstance(tool, Mapping) and str(tool.get("name") or "").strip()
    ]
    bound = in_process_door_bindings(contract.get("tool_entrypoints"), language)
    # Every tool the agent runs in its own process, door-bound or not: one left off the door for sharing a callable
    # is still the agent's own, and must not be planned onto a stdio server as well.
    own = in_process_callables(contract.get("tool_entrypoints"), language)
    result = plan_process_stdio_servers(
        source,
        run_command,
        working_directory=working_directory,
        agent_tools=agent_tools,
        in_process=own,
        language=language,
        browser_only=browser_only
        or is_browser_only(contract.get("environment_needs") or (), agent_tools, own),
        mcp_tools=mcp_dependency_tools(contract.get("dependencies")),
        adopted=adopted_stdio_tools(contract.get("tool_entrypoints")),
    )
    if result.plan is None or result.plan.unreadable:
        return None, {}, bound
    return (
        result.plan,
        {name: dict(result.plan.servers[name]) for name in unstartable_servers(result)},
        bound,
    )


def _stood_in_tool(tool: Mapping[str, Any], binding: Mapping[str, str]) -> dict[str, Any]:
    """What the stand-in is told of a tool a function of the agent's own serves: where the function is, the name
    the world knows the tool by, and the description and arguments the contract declares for it."""
    from .source_discovery import _json_type

    arguments = [str(one) for one in tool.get("args") or []]
    types = tool.get("arg_types") or {}
    return {
        "module": binding["module"],
        "callable": binding["callable"],
        "tool": binding["name"],
        "description": str(tool.get("description") or ""),
        "parameters": {
            "type": "object",
            "properties": {one: _json_type(str(types.get(one, ""))) for one in arguments},
            "required": [one for one in tool.get("arg_required") or [] if one in arguments],
        },
    }


def with_stdio_mcp(
    plan: EnvironmentPlanV2,
    source: Path,
    contract_body: dict[str, Any] | None,
    *,
    language: str = "python",
    browser_only: bool = False,
    authoring: Path | None = None,
) -> EnvironmentPlanV2:
    """The plan with every `.mcp.json` stdio server the sandbox can't start (`sandbox_cannot_start`: Node
    launchers) swapped for the world's stand-in, so the agent never starts it. Each of its tools is served by a
    function of the agent's own code where the contract binds it to one (a module-level `import` entrypoint, called
    by the stand-in behind the world's door), by `world-mcp` where the world has a handler for it, and otherwise is
    not listed. A server the sandbox can run (a python script, uvx, a binary) is left exactly as on dev."""
    if not plan.control_service:
        return plan
    from .mcp_stdio_plan import STDIO_PLAN_ENV, WORLD_MCP_URL_ENV
    from .releases import TOOL_SERVER_DIRECTORY, WORLD_MCP, WORLD_MCP_CAPABILITY

    control = next(
        (
            process
            for process in plan.processes
            if isinstance(process, SourceProcess) and process.name == plan.control_service
        ),
        None,
    )
    if control is None or STDIO_PLAN_ENV in control.environment:
        return plan
    contract = contract_body or {}
    stdio, unstartable, bound = unstartable_stdio_servers(
        source,
        control.run_command,
        control.working_directory,
        contract,
        language,
        browser_only=browser_only,
    )
    if stdio is None or not unstartable:
        return plan
    names = {process.name for process in plan.processes}
    beside_door = WORLD_DOOR_PROCESS in names
    # What world-mcp can serve: the world's authored tools, in a bundle with a database. A tool the agent runs in
    # its own process (door-bound) has no handler world-mcp can run: its handler calls the agent's code, which
    # never runs in a world process.
    world_tools = (
        _world_served_tools(authoring) - {item["name"] for item in bound} if "world-db" in names else set()
    )
    declared = {
        str(tool.get("name")): tool for tool in contract.get("tools") or [] if isinstance(tool, Mapping)
    }
    # A module-level function of the agent's (`import`), and only behind the door: a call of it that nothing
    # records is not served.
    functions = {
        item["name"]: _stood_in_tool(declared.get(item["name"], {}), item)
        for item in in_process_door_bindings(contract.get("tool_entrypoints"), language, modes=("import",))
        if beside_door
    }
    swapped_servers: dict[str, dict[str, str]] = {}
    served_locally: dict[str, dict[str, dict[str, Any]]] = {}
    for server_name, mapped in unstartable.items():
        swapped_servers[server_name] = {
            shown: tool for shown, tool in mapped.items() if tool in world_tools
        }
        here = {shown: functions[tool] for shown, tool in mapped.items() if tool in functions}
        if here:
            served_locally[server_name] = here
        if unserved := sorted(set(mapped.values()) - set(swapped_servers[server_name].values()) - set(functions)):
            # The server is swapped all the same, so the agent starts; these tools are just not offered to it.
            logger.warning(
                "stdio MCP server %s can't start in the sandbox and nothing serves these tools of it: %s",
                server_name,
                ", ".join(unserved),
            )
    # A passthrough server (the agent declares no tools, so world-mcp forwards the world's) stays one only when
    # the world serves tools at all.
    swapped_passthrough = (stdio.passthrough & set(unstartable)) if world_tools else frozenset()
    filtered_plan = replace(
        stdio,
        servers=swapped_servers,
        passthrough=frozenset(swapped_passthrough),
        local=served_locally,
    )
    # world-mcp runs only when a swapped server has a tool it serves.
    needs_world = bool(swapped_passthrough) or any(swapped_servers.values())
    processes: list[ManagedProcess | SourceProcess] = []
    for process in plan.processes:
        if isinstance(process, SourceProcess) and process.name == plan.control_service:
            environment = {**process.environment, STDIO_PLAN_ENV: filtered_plan.as_environment()}
            depends = list(process.depends_on)
            if needs_world:
                environment[WORLD_MCP_URL_ENV] = f"{{{{{WORLD_MCP_CAPABILITY.upper()}_URL}}}}"
                if WORLD_MCP not in depends:
                    depends.append(WORLD_MCP)
            process = process.model_copy(update={"environment": environment, "depends_on": depends})
        processes.append(process)
    capabilities = dict(plan.capabilities)
    readiness = list(plan.readiness)
    if needs_world and WORLD_MCP not in names:
        # As in a prebuilt world: the tools user, with the world's own role. Beside a door that role can't write the
        # call log (`DOOR_TABLE_RIGHTS`), so world-mcp is given the door's address and the door records each call
        # it serves, as it does for a tool the agent runs itself (`world_mcp`).
        processes.append(
            SourceProcess(
                name=WORLD_MCP,
                working_directory=TOOL_SERVER_DIRECTORY,
                source_origin="bundle",
                run_command=[HARNESS_PYTHON, "-m", "fi.alk.harness.world_mcp"],
                environment={
                    "PORT": f"{{{{PORT_{WORLD_MCP}}}}}",
                    "DATABASE_URL": "{{WORLD_DATABASE_URL}}",
                    **({"ALK_WORLD_DOOR_URL": "{{ALK_WORLD_DOOR_URL}}"} if beside_door else {}),
                },
                started_check=StartedCheck(port=True, timeout_seconds=180),
                user=ProcessUser.SVC_TOOLS,
                depends_on=["world-db", *([WORLD_DOOR_PROCESS] if beside_door else [])],
            )
        )
        capabilities[WORLD_MCP_CAPABILITY] = CapabilityV2(
            protocol=CapabilityProtocol.HTTP,
            service=WORLD_MCP,
            container_port=8080,
            configuration_name=f"{WORLD_MCP_CAPABILITY.upper()}_URL",
        )
        readiness.append(
            ReadinessProbeV2(
                capability=WORLD_MCP_CAPABILITY,
                path="/healthz",
                timeout_seconds=180,
            )
        )
    return replace(
        plan,
        processes=tuple(processes),
        capabilities=capabilities,
        readiness=tuple(readiness),
    )


def _mcp_toolbox_definition(root: Path) -> tuple[Path, dict[str, Any]] | None:
    """Find one source-owned MCP Toolbox SQL configuration.

    ``ToolboxSyncClient`` loads its tools over HTTP at import time. A repository may ship the
    declarative ``tools.yaml`` without the large Toolbox executable. Preserve that declaration
    and host it against the harness-owned world database instead of silently starting the agent
    with an empty tool list.
    """

    source_mentions_toolbox = False
    for path in root.rglob("*.py"):
        if any(
            part in _IGNORED_ARTIFACT_PARTS for part in path.relative_to(root).parts
        ):
            continue
        try:
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
        except (OSError, RuntimeError):
            continue
        if "ToolboxSyncClient" in text:
            source_mentions_toolbox = True
            break
    if not source_mentions_toolbox:
        return None
    candidates: list[tuple[Path, dict[str, Any]]] = []
    for path in root.rglob("tools.y*ml"):
        if any(
            part in _IGNORED_ARTIFACT_PARTS for part in path.relative_to(root).parts
        ):
            continue
        try:
            if not path.is_file():
                continue
            body = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (OSError, RuntimeError, UnicodeDecodeError, yaml.YAMLError):
            continue
        if not isinstance(body, dict):
            continue
        tools = body.get("tools")
        toolsets = body.get("toolsets")
        if not isinstance(tools, dict) or not isinstance(toolsets, dict):
            continue
        if not any(
            isinstance(spec, dict) and str(spec.get("kind") or "").endswith("-sql")
            for spec in tools.values()
        ):
            continue
        candidates.append((path, body))
    return candidates[0] if len(candidates) == 1 else None


def _mcp_toolbox_process() -> SourceProcess:
    return SourceProcess(
        name="mcp-toolbox",
        working_directory="generated/mcp-toolbox",
        source_origin="bundle",
        run_command=[HARNESS_PYTHON, "server.py"],
        environment={
            "PORT": "{{PORT_mcp-toolbox}}",
            "DATABASE_URL": "{{WORLD_DOOR_DATABASE_URL}}",
            "WORLD_RECORDS_DATABASE_URL": "{{WORLD_DATABASE_URL}}",
            "HARNESS_TOOL_TRACE": "{{WORLD_DIR}}/agent-tool-calls.jsonl",
        },
        started_check=StartedCheck(port=True, timeout_seconds=180),
        user=ProcessUser.SVC_DOOR,
        depends_on=["world-db"],
    )


# --- C1 (world-port-model v1.3) authoring seams ----------------------------------------------

# The env var the rewritten tools-api command reads its per-world port from (C1 §1, checklist 2).
_FI_TOOLS_PORT = "FI_TOOLS_PORT"

# C1 §4 worker knob — the port livekit-agents 1.7.1 exposes ONLY as a WorkerOptions constructor
# arg (no env/CLI override), so the harness delivers it as an env var and consumes it itself (see
# `_worker_knob_env` below) rather than requiring the agent under test to read it.


def _shell_port_command(argv: list[str], port: str, env_key: str) -> str | None:
    """Render ``argv`` as a single ``sh -c`` string with the literal ``--port <port>`` replaced by
    an unquoted ``$env_key`` reference, or ``None`` if the command declares no such port.

    C1 §1: ``run_command`` is exec'd verbatim and never template-rendered, so a ``{{PORT_<self>}}``
    token in argv would reach the process as literal bytes. The ONLY valid consumability wiring is
    a ``{{PORT_<self>}}``-bearing environment value referenced by ``$KEY`` inside ``sh -c``. Every
    other token is shell-quoted; only the ``$KEY`` reference is left unquoted so the shell expands
    it. Returning ``None`` (no ``--port`` literal to rewrite) means the process cannot be wired
    honestly and MUST NOT be flagged consumable (that is the ``fixed_port_consumable_unwired`` lie).
    """
    ref = f"${env_key}"
    rendered: list[str] = []
    replaced = False
    index = 0
    while index < len(argv):
        token = argv[index]
        if token == "--port" and index + 1 < len(argv) and argv[index + 1] == port:
            rendered.append(shlex.quote(token))
            rendered.append(ref)
            index += 2
            replaced = True
            continue
        if token == f"--port={port}":
            rendered.append(f"--port={ref}")
            index += 1
            replaced = True
            continue
        rendered.append(shlex.quote(token))
        index += 1
    if not replaced:
        return None
    return " ".join(rendered)


def _wire_port_placeholder_command(process: SourceProcess) -> SourceProcess:
    """Wire a ``{{PORT_<self>}}`` placeholder inside ``run_command`` through ``sh -c`` + ``$PORT``.

    C1 §1 forbids literal ``{{PORT_<self>}}`` tokens in a verbatim-exec'd argv; wiring through
    ``environment["PORT"]`` and ``sh -c`` satisfies ``_verify_fixed_port_consumable_wiring``.
    """
    port_token = f"{{{{PORT_{process.name}}}}}"
    if not any(port_token in token for token in process.run_command):
        return process
    rendered: list[str] = []
    for token in process.run_command:
        if token == port_token:
            rendered.append("$PORT")
        elif port_token in token:
            parts = token.split(port_token)
            rendered.append(
                "${PORT}".join(shlex.quote(part) if part else "" for part in parts)
            )
        else:
            rendered.append(shlex.quote(token))
    environment = dict(process.environment)
    environment["PORT"] = port_token
    updates: dict[str, Any] = {
        "run_command": ["sh", "-c", " ".join(rendered)],
        "environment": environment,
    }
    if process.fixed_port is not None:
        updates["fixed_port_consumable"] = True
    return process.model_copy(update=updates)


def _consumable_source_process(
    process: SourceProcess, env_key: str, port_token: str
) -> SourceProcess:
    """Opt a fixed-port source process into env-consumable parallelism, or leave it code-fixed.

    Rewrites ``run_command`` to the ``sh -c`` + ``$KEY`` form, adds ``env_key: port_token`` to the
    environment, and sets ``fixed_port_consumable=True`` — but ONLY when the command carries a
    rewritable ``--port <fixed_port>`` literal. When it does not, the process is returned unchanged
    (code-fixed, honestly degrading at W>1) rather than flagged with a wiring that does not exist.
    """
    if process.fixed_port is None:
        return process
    shelled = _shell_port_command(
        list(process.run_command), str(process.fixed_port), env_key
    )
    if shelled is None:
        return process
    environment = dict(process.environment)
    environment[env_key] = port_token
    return process.model_copy(
        update={
            "run_command": ["sh", "-c", shelled],
            "environment": environment,
            "fixed_port_consumable": True,
        }
    )


def _worker_knob_env(process_name: str) -> dict[str, str]:
    """C1 §4: the FI_* worker knob for one LiveKit-worker process, fed its OWN token.

    ``FI_WORKER_HEALTH_PORT``'s presence IS the knob-bearing mark (both authoring and runtime key
    on it). It is not read by the agent under test: the harness's own ``sitecustomize`` shim
    (``livekit_tool_trace_bootstrap.py``) consumes it at worker start, flipping the worker into
    livekit-agents' own side-by-side mode -- the agent under test is never modified. Absent, the
    shim is a no-op and the worker stays on library defaults.

    NOTE: ``FI_HOSTED_DISPATCH_ACK`` (D32 / C3 §4.5) is deliberately NOT authored here. The
    dispatch-ack ladder in ``engines/livekit.py`` runs in the GUEST MAIN PROCESS (under
    ``hosted_entrypoint`` -> ``call_runner``), not in this spawned agent-under-test child, so the
    engine reads the flag from the guest main process's own ``os.environ`` -- ``hosted_entrypoint``
    arms it there. Putting it on this worker env would leave the ladder dormant (wrong process).
    """
    return {
        "FI_WORKER_HEALTH_PORT": f"{{{{PORT_{process_name}}}}}",
    }


def _rewrite_managed_dependency_environment(
    environment: dict[str, str],
    *,
    managed_services: set[str],
    capabilities: dict[str, CapabilityV2],
) -> dict[str, str]:
    """Translate Compose service URLs to runtime-owned capability addresses.

    Source containers normally address dependencies through Compose DNS names. Hosted Bundle V2
    processes share a sandbox host instead, with ports allocated per world. The translation is
    derived only from declared service/capability metadata; it does not know an agent, framework,
    environment-variable name, or repository layout.
    """

    by_service = {
        service: [
            (slug, capability)
            for slug, capability in capabilities.items()
            if capability.service == ("world-db" if service == "postgres" else service)
            and capability.configuration_name
        ]
        for service in managed_services
    }
    rewritten: dict[str, str] = {}
    for name, value in environment.items():
        parsed = urlsplit(value)
        service = parsed.hostname or ""
        candidates = by_service.get(service, [])
        if parsed.scheme and candidates:
            if len(candidates) != 1:
                raise BundleAuthorError(
                    f"managed_dependency_capability_ambiguous: {service}: "
                    + ", ".join(slug for slug, _ in candidates)
                )
            _, capability = candidates[0]
            replacement = f"{{{{{capability.configuration_name}}}}}"
            if capability.protocol is CapabilityProtocol.REDIS:
                # Redis DB selectors and query options are source semantics and remain valid on
                # the harness-owned endpoint. PostgreSQL database names do not: the runtime must
                # select its isolated wN database, already encoded in the capability address.
                if parsed.path and parsed.path != "/":
                    replacement += parsed.path
                if parsed.query:
                    replacement += "?" + parsed.query
            rewritten[name] = replacement
            continue
        if value in managed_services:
            rewritten[name] = f"{{{{HOST_{value}}}}}"
            continue
        rewritten[name] = value
    return rewritten


def _compose_environment(service: dict[str, Any]) -> dict[str, str]:
    raw = service.get("environment") or {}
    if isinstance(raw, dict):
        return {
            str(name): str(value) for name, value in raw.items() if value is not None
        }
    if isinstance(raw, list):
        return {
            name: value
            for item in raw
            if isinstance(item, str)
            for name, separator, value in [item.partition("=")]
            if separator
        }
    return {}


def _compose_service_running(
    root: Path, folder: Path, command: list[str]
) -> dict[str, str]:
    """The agent folder's one Compose file, repository-relative, and its one source-built service that runs exactly
    `command`, else nothing; a file that publishes no ports names its agent this way only."""
    found = [
        path
        for name in (
            "compose.yaml",
            "compose.yml",
            "docker-compose.yaml",
            "docker-compose.yml",
        )
        if (path := folder / name).is_file()
    ]
    if len(found) != 1 or not command:
        return {}
    try:
        services = (yaml.safe_load(found[0].read_text(encoding="utf-8")) or {}).get(
            "services"
        ) or {}
        matches = [
            name
            for name, service in services.items()
            if isinstance(service, dict)
            and service.get("build")
            and _compose_command(service.get("command")) == command
        ]
    except (yaml.YAMLError, AttributeError, BundleAuthorError, OSError):
        return {}
    if len(matches) != 1:
        return {}
    return {
        "compose_file": found[0].resolve().relative_to(root.resolve()).as_posix(),
        "service": matches[0],
    }


def _agent_scope(
    root: Path, subfolder: str | None, runtime: dict[str, Any] | None
) -> tuple[dict[str, Any] | None, Path, Path]:
    """The runtime bound to the agent's folder, the folder, and where the process starts.

    With no subfolder nothing is bound and both folders are the repository root.
    """
    if not subfolder:
        return runtime, root, root
    try:
        bound = dict(bind_runtime(runtime, root, subfolder) or {})
        return bound, agent_folder(root, subfolder), (root / bound["workdir"]).resolve()
    except (ValueError, SubfolderNotFound) as exc:
        raise BundleAuthorError(str(exc)) from exc


_WORLD_DATABASE, _KIT_SWITCHES = ("{{WORLD_DATABASE_URL}}", KIT_SWITCHES)
_WORLD_DATABASE_PART_TOKENS: tuple[str, str, str, str, str] = tuple(
    f"{{{{{part}}}}}" for part in WORLD_DATABASE_PARTS
)


def _reading_is_postgres(data_store: Any) -> bool:
    store = data_store if isinstance(data_store, dict) else {}
    kind = str(store.get("kind") or "").strip().lower()
    return re.split("[^a-z]", kind)[0] in {"postgres", "postgresql"}


def _reading_database_variable(data_store: Any, kept: set[str]) -> str:
    """The variable the reading names for the agent's own Postgres, "" where there is none or it is not ours to set."""
    store = data_store if isinstance(data_store, dict) else {}
    # The structured configuration names the variable exactly; configured_by counts only as a bare name.
    name = configured_variable(store) or store.get("configured_by")
    if not _reading_is_postgres(store):
        return ""
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        return ""
    if name in SPLIT_DATABASE_NAMES:
        return ""
    if database_variable_kept(name, kept):
        logger.warning(
            "plan: %s is not set to the environment's database: the name is kept for another use",
            name,
        )
        return ""
    return name


def _split_database_families(
    data_store: Any, kept: set[str], *, compose_has_postgres: bool = False
) -> tuple[tuple[str, str, str, str, str], ...]:
    """Candidate split PostgreSQL setting families when the reading or Compose topology uses Postgres."""
    if not _reading_is_postgres(data_store) and not compose_has_postgres:
        return ()
    reserved = CONTROLLER_CONNECTION_NAMES | kept | _KIT_SWITCHES
    eligible: list[tuple[str, str, str, str, str]] = []
    for family in SPLIT_DATABASE_SETTINGS:
        conflict = next(
            (
                name
                for name in family
                if controller_name_reserved(name) or name in reserved
            ),
            None,
        )
        if conflict is not None:
            logger.warning(
                "plan: %s is not set to the environment's database: the name is kept for another use",
                conflict,
            )
            continue
        eligible.append(family)
    return tuple(eligible)


def _named_split_families(
    data_store: Any, families: tuple[tuple[str, str, str, str, str], ...]
) -> tuple[tuple[str, str, str, str, str], ...]:
    """Split families explicitly named by the reading's configuration, configured_by or password_from."""
    store = data_store if isinstance(data_store, dict) else {}
    tokens: set[str] = {configured_variable(store)}
    for field in ("configured_by", "password_from"):
        raw = store.get(field)
        if isinstance(raw, str):
            tokens.update(part for part in re.split(r"[,\s]+", raw.strip()) if part)
    return tuple(family for family in families if tokens & set(family))


def _process_reads_any(
    process: SourceProcess,
    members: set[str],
    required_env: Iterable[str],
    compose_env: Iterable[Any],
) -> bool:
    """True when a source process declares or reads any variable in ``members``."""
    if members & set(required_env) or members & set(process.environment):
        return True
    if members & {str(item).partition("=")[0] for item in compose_env}:
        return True
    return any(
        bool(
            members
            & {*file.values, *file.secret_aliases, *file.secret_aliases.values()}
        )
        for file in process.config_files.values()
    )


def _config_file_on_the_world(
    resource: RuntimeConfigFile, name: str, token: str = _WORLD_DATABASE
) -> RuntimeConfigFile:
    """The config file with the world's database token under the key of that name, and under each key its value fills."""
    keys = {name} & {*resource.values} | {
        k for k, alias in resource.secret_aliases.items() if name in (k, alias)
    }
    return RuntimeConfigFile(
        values={**resource.values, **dict.fromkeys(keys, token)},
        secret_aliases={
            k: alias for k, alias in resource.secret_aliases.items() if k not in keys
        },
    )


def _split_on_the_world(
    process: SourceProcess, family: tuple[str, str, str, str, str]
) -> SourceProcess:
    """Wire all five members of a split PostgreSQL family to the world's part tokens and world-db."""
    files = dict(process.config_files)
    env = dict(process.environment)
    for member, token in zip(family, _WORLD_DATABASE_PART_TOKENS, strict=True):
        existing = env.get(member, "")
        if "{{WORLD_DATABASE_" in existing:
            continue
        files = {
            path: _config_file_on_the_world(file, member, token=token)
            for path, file in files.items()
        }
        names = {
            member,
            *(
                key
                for file in files.values()
                for key, value in file.values.items()
                if value == token
            ),
        }
        for name in names:
            if "{{WORLD_DATABASE_" not in env.get(name, ""):
                env[name] = token
    return process.model_copy(
        update={
            "config_files": files,
            "environment": env,
            "depends_on": [
                *process.depends_on,
                *({"world-db"} - {*process.depends_on}),
            ],
        }
    )


def _explicit_split_config_on_the_world(
    process: SourceProcess, kept: set[str]
) -> SourceProcess:
    """Propagate explicit {{WORLD_DATABASE_*}} part tokens declared in config_files to process env and world-db."""
    token_set = set(_WORLD_DATABASE_PART_TOKENS)
    reserved = CONTROLLER_CONNECTION_NAMES | kept | _KIT_SWITCHES
    pairs = {
        key: value
        for file in process.config_files.values()
        for key, value in file.values.items()
        if value in token_set
        and not controller_name_reserved(key)
        and key not in reserved
    }
    if not pairs:
        return process
    env = dict(process.environment)
    for key, token in pairs.items():
        if "{{WORLD_DATABASE_" not in env.get(key, ""):
            env[key] = token
    return process.model_copy(
        update={
            "environment": env,
            "depends_on": [
                *process.depends_on,
                *({"world-db"} - {*process.depends_on}),
            ],
        }
    )


def _on_the_world(process: SourceProcess, name: str) -> SourceProcess:
    """The process with the name, and each key its config files fill from it, set to the world's database. A value the
    plan already filled stays, and so do the config files then."""
    if "{{" in process.environment.get(name, ""):
        return process
    files = {
        path: _config_file_on_the_world(file, name)
        for path, file in process.config_files.items()
    }
    names = {
        name,
        *(
            key
            for file in files.values()
            for key, value in file.values.items()
            if value == _WORLD_DATABASE
        ),
    }
    return process.model_copy(
        update={
            "config_files": files,
            "environment": {
                **process.environment,
                **dict.fromkeys(names, _WORLD_DATABASE),
            },
            "depends_on": [
                *process.depends_on,
                *({"world-db"} - {*process.depends_on}),
            ],
        }
    )


def _unwired_environment_message(topology: Any, required: dict[str, list[str]]) -> str:
    """Which required settings each Compose service is not given, and where to add them. Names only."""
    compose = topology.compose_file.name
    parts = []
    for process, names in required.items():
        given = _compose_environment(topology.services.get(process, {}))
        missing = [name for name in names if name not in given]
        if missing:
            entries = ", ".join(f"{name}: ${{{name}}}" for name in missing)
            parts.append(
                f"add {entries} under services.{process}.environment in {compose}"
            )
    return (
        "runtime_environment_unwired: the selected Dockerfile runs only through "
        f"{compose}, whose services are not given the settings the agent requires; "
        + "; ".join(parts)
    )


_LANGGRAPH_CHECKPOINT_MIGRATION_TEMPLATES: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS {schema}.checkpoint_migrations (
    v INTEGER PRIMARY KEY
);""",
    """CREATE TABLE IF NOT EXISTS {schema}.checkpoints (
    thread_id TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL DEFAULT '',
    checkpoint_id TEXT NOT NULL,
    parent_checkpoint_id TEXT,
    type TEXT,
    checkpoint JSONB NOT NULL,
    metadata JSONB NOT NULL DEFAULT '{{}}',
    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
);""",
    """CREATE TABLE IF NOT EXISTS {schema}.checkpoint_blobs (
    thread_id TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL DEFAULT '',
    channel TEXT NOT NULL,
    version TEXT NOT NULL,
    type TEXT NOT NULL,
    blob BYTEA,
    PRIMARY KEY (thread_id, checkpoint_ns, channel, version)
);""",
    """CREATE TABLE IF NOT EXISTS {schema}.checkpoint_writes (
    thread_id TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL DEFAULT '',
    checkpoint_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    idx INTEGER NOT NULL,
    channel TEXT NOT NULL,
    type TEXT,
    blob BYTEA NOT NULL,
    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
);""",
    "ALTER TABLE {schema}.checkpoint_blobs ALTER COLUMN blob DROP not null;",
    "SELECT 1;",
    "CREATE INDEX IF NOT EXISTS checkpoints_thread_id_idx ON {schema}.checkpoints(thread_id);",
    "CREATE INDEX IF NOT EXISTS checkpoint_blobs_thread_id_idx ON {schema}.checkpoint_blobs(thread_id);",
    "CREATE INDEX IF NOT EXISTS checkpoint_writes_thread_id_idx ON {schema}.checkpoint_writes(thread_id);",
    "ALTER TABLE {schema}.checkpoint_writes ADD COLUMN IF NOT EXISTS task_path TEXT NOT NULL DEFAULT '';",
)
LANGGRAPH_CHECKPOINT_MIGRATIONS: tuple[str, ...] = tuple(
    stmt.format(schema="public") for stmt in _LANGGRAPH_CHECKPOINT_MIGRATION_TEMPLATES
)


def langgraph_checkpoint_ddl(schema: str = "public") -> str:
    """Pre-seed SQL for ``langgraph-checkpoint-postgres`` in ``schema``.

    For custom schemas, prepends ``CREATE SCHEMA IF NOT EXISTS "<schema>"`` (executed at build
    time by the migrator; ``_NO_CREATE_IN_WORLD`` strips ``CREATE`` afterwards so world roles
    remain DML-only). ``public`` stays unquoted to preserve byte-identity with
    ``LANGGRAPH_CHECKPOINT_DDL``; custom names are lowercased and double-quoted for defense in
    depth against PostgreSQL reserved keywords.
    """
    if schema != "public" and not safe_schema_name(schema):
        raise ValueError(f"unsafe_langgraph_checkpoint_schema: {schema!r}")
    target = "public" if schema == "public" else f'"{schema.lower()}"'
    head = "" if schema == "public" else f"\nCREATE SCHEMA IF NOT EXISTS {target};"
    migrations = "\n".join(
        stmt.format(schema=target) for stmt in _LANGGRAPH_CHECKPOINT_MIGRATION_TEMPLATES
    )
    return (
        f"{head}\n"
        + migrations
        + f"\nINSERT INTO {target}.checkpoint_migrations (v) SELECT pg_catalog.generate_series(0, {len(_LANGGRAPH_CHECKPOINT_MIGRATION_TEMPLATES) - 1}) ON CONFLICT DO NOTHING;\n"
    )


LANGGRAPH_CHECKPOINT_DDL = langgraph_checkpoint_ddl()


def resolve_environment_plan(
    source: str | Path,
    job: HarnessJob,
    *,
    scenario_build: bool = False,
    contract_modality: str | None = None,
    contract_interface_kind: str | None = None,
    contract_runtime: dict[str, Any] | None = None,
    contract_model: Any = None,
    runtime_dependencies: list[dict[str, Any]] | None = None,
    tool_entrypoints: list[dict[str, Any]] | None = None,
    dependencies: list[dict[str, Any]] | None = None,
    data_store: Any = None,
    environment_needs: Sequence[str] | None = None,
) -> EnvironmentPlanV2:
    """Resolve packaging once.  Authoring and provisioning consume this same immutable plan. ``dependencies`` are the
    contract's own, read beside ``runtime_dependencies`` for a service the agent's tools call."""
    input_policy = active_input_policy() or InputPolicy.from_job(job)
    root = Path(source).resolve()
    if not root.is_dir():
        raise BundleAuthorError(f"source_unavailable: {root}")
    subfolder = job.source.subfolder
    contract_runtime, agent_root, run_folder = _agent_scope(
        root, subfolder, contract_runtime
    )
    from .instrumentation_evidence import (
        langgraph_checkpoint_schemas,
        uses_langchain_chat_models,
        uses_langgraph_postgres_checkpointer,
    )

    langgraph_postgres_checkpointer = uses_langgraph_postgres_checkpointer(agent_root)
    langchain_gateway_model = uses_langchain_chat_models(agent_root) and (
        job.routes_target_model_through_gateway()
        or bool(
            job.available_target_environment_names()
            & {"OPENAI_BASE_URL", "OPENAI_API_BASE"}
        )
    )
    checkpoint_schemas = (
        langgraph_checkpoint_schemas(agent_root)
        if langgraph_postgres_checkpointer
        else ()
    )
    connector = job.agent.connector.lower()
    if job.agent.mode is ProviderExecutionMode.ENVIRONMENT_BACKED:
        declaration = load_provider_manifest(
            root, str(job.agent.config.get("lifecycle_manifest") or "alk.yaml")
        )
        if declaration.provider.type.value != connector:
            raise BundleAuthorError(
                "provider_lifecycle_connector_mismatch: "
                f"job={connector}, manifest={declaration.provider.type.value}"
            )
    # Hosted repository submissions normally arrive as ``connector=auto``.  In the unified
    # Daytona lane the contract is authored *after* dispatch, so the control plane cannot rewrite
    # that field before this compiler runs.  The frozen contract is therefore the authoritative
    # late-bound modality signal.  Voice is routed through LiveKit because that is the hosted
    # repository voice connector implemented by the guest; explicit vapi/retell values never
    # enter this path.
    is_livekit = connector == "livekit" or (
        connector == "auto" and (contract_modality or "").strip().lower() == "voice"
    )
    # Compiler-layer backstop: validate_once is the primary hosted refusal site, but direct
    # callers of resolve_environment_plan must still never emit a LiveKit plan for a non-LiveKit
    # auto-connector voice repository.
    if (
        connector == "auto"
        and (contract_modality or "").strip().lower() == "voice"
        and not (
            job.source.kind is SourceKind.PROVIDER
            and job.agent.mode is ProviderExecutionMode.CONNECT_ONLY
        )
    ):
        from .voice_transport import (
            UNSUPPORTED_VOICE_TRANSPORT_CODE,
            detect_unsupported_voice_transport,
        )

        voice_refusal = detect_unsupported_voice_transport(
            root,
            {"modality": "voice", "runtime": contract_runtime or {}},
            connector=connector,
            subfolder=subfolder,
            agent_root=agent_root,
        )
        if voice_refusal is not None:
            raise BundleAuthorError(
                f"{UNSUPPORTED_VOICE_TRANSPORT_CODE}: {voice_refusal.reason}",
                reason=FailureReason(
                    code=ReasonCode.VOICE_TRANSPORT_UNSUPPORTED,
                    owner=RepairOwner.UNSUPPORTED,
                    evidence=tuple(
                        DiagnosticLocation(source_path=path, line=1)
                        for path in voice_refusal.evidence_paths
                    ),
                ),
            )
    needs_target_secrets = any(
        reference.purpose == SecretPurpose.TARGET_PROVIDER.value
        for reference in job.agent.secret_refs.values()
    )
    declared_runtime_environment = _declared_runtime_environment(agent_root)
    try:
        runtime_model = Runtime.model_validate(
            {
                key: value
                for key, value in (contract_runtime or {}).items()
                if key != "interface"
            }
        )
        declared_runtime_environment.update(
            runtime_public_environment(contract_runtime or {})
        )
        selected = select_runtime(
            root,
            contract_runtime or {},
            public_environment=declared_runtime_environment,
        )
        # A tool service the agent calls over HTTP, which the source's own Compose file may ship as `tools-api`: a
        # dependency that says so, under either list, or tools the contract routes to a service or to a route of one.
        calls_tool_service = any(
            isinstance(dependency, dict)
            and str(dependency.get("kind") or "").lower() == "service"
            and "http" in str(dependency.get("engine") or "").lower()
            and dependency.get("used_by")
            for dependency in [*(runtime_dependencies or []), *(dependencies or [])]
        ) or any(
            isinstance(entry, dict)
            and (
                (entry.get("mode") == "service" and entry.get("service"))
                or (
                    entry.get("mode") in ("import", "construct")
                    and _calls_the_tool_service(str(entry.get("endpoint") or ""))
                )
            )
            for entry in (tool_entrypoints or [])
        )
        if (
            not isinstance(selected, ComposeSelection)
            and runtime_model.execution == "native"
            and (
                # A process named with an empty list needs nothing; only a listed name moves
                # the agent to a topology that can supply it.
                any(runtime_model.required_environment.values())
                or calls_tool_service
                or any(
                    dependency.get("kind", "").lower()
                    in {"datastore", "database", "file", "queue"}
                    or (dependency.get("reached") or {}).get("database")
                    for dependency in [
                        *(runtime_dependencies or []),
                        *(dependencies or []),
                    ]
                    if isinstance(dependency, dict)
                )
            )
        ):
            topology_runtime = {
                **(contract_runtime or {}),
                "execution": "auto",
                "compose_file": "",
                "service": "",
                **(
                    _compose_service_running(root, agent_root, runtime_model.command)
                    if calls_tool_service
                    else {}
                ),
            }
            try:
                topology = select_runtime(
                    root,
                    topology_runtime,
                    public_environment=declared_runtime_environment,
                )
            except ValueError:
                topology = None
            # Only a tool service shipped as `tools-api` puts the world's door in front of the tools; for any other
            # name the native choice stands.
            if isinstance(topology, ComposeSelection) and (
                any(runtime_model.required_environment.values())
                or "tools-api" in topology.services
                or not calls_tool_service
            ):
                required = runtime_model.required_environment
                requirements_are_wired = all(
                    all(
                        name in _compose_environment(topology.services.get(process, {}))
                        for name in names
                    )
                    for process, names in required.items()
                )
                if requirements_are_wired:
                    selected = topology
                elif runtime_model.dockerfile:
                    # The process lane cannot run the selected Dockerfile, so Compose is the only lane:
                    # name the settings its service misses rather than the lane it cannot fall back to.
                    raise BundleAuthorError(
                        _unwired_environment_message(topology, required)
                    )
    except ValueError as exc:
        raise BundleAuthorError(str(exc)) from exc
    compose = selected.compose_file if isinstance(selected, ComposeSelection) else None
    if runtime_model.compose_image_services:
        raise BundleAuthorError("runtime_compose_image_requires_container_runtime")
    from .contract import RuntimeInterface

    raw_interface = (contract_runtime or {}).get("interface") or {}
    local_auth = (
        RuntimeInterface.model_validate(raw_interface).local_auth
        if raw_interface.get("local_auth")
        else None
    )
    if local_auth:
        if compose:
            raise BundleAuthorError("runtime_local_auth_requires_native_process")
        try:
            local_auth.reject_collisions(
                job.available_target_environment_names() | set(job.agent.secret_refs)
            )
        except ValueError as exc:
            raise BundleAuthorError(str(exc)) from exc
    kept_database_names = set(local_auth.kept_names) if local_auth else set()
    database = _reading_database_variable(data_store, kept_database_names)
    provider_connect_only = (
        job.source.kind is SourceKind.PROVIDER
        and job.agent.mode is ProviderExecutionMode.CONNECT_ONLY
    )
    is_remote_cua = remote_cua_surface(job) is not None
    if not (provider_connect_only or is_remote_cua):
        if not compose and runtime_model.dockerfile:
            raise BundleAuthorError(
                "runtime_dockerfile_unsupported: process lane cannot execute a selected Dockerfile"
            )
        if runtime_model.language.lower() not in {
            "",
            "python",
            "py",
            "bun",
            *_NODE_LANGUAGES,
        }:
            lang = normalize_unsupported_language(runtime_model.language)
            raise BundleAuthorError(
                "runtime_language_unsupported: process lane supports Python, pinned Bun or pinned Node source",
                reason=FailureReason(
                    code=ReasonCode.RUNTIME_LANGUAGE_UNSUPPORTED,
                    owner=RepairOwner.UNSUPPORTED,
                    candidates=(lang,) if lang else (),
                ),
            )
    if compose is None and runtime_dependencies and not provider_connect_only:
        for dependency in runtime_dependencies:
            reached = dependency.get("reached") or {}
            if dependency.get("kind", "").lower() in {
                "datastore",
                "database",
                "file",
                "queue",
            } or reached.get("database"):
                raise BundleAuthorError(
                    f"runtime_dependency_unsupported: {dependency.get('name')} ({dependency.get('engine') or 'undeclared engine'}) requires a local engine declaration"
                )
            if dependency_needs_connection_seam(dependency):
                raise BundleAuthorError(
                    f"runtime_dependency_unsupported: {dependency.get('name')} has no configured connection seam"
                )
    processes: list[ManagedProcess | SourceProcess] = [_managed_world_db()]
    capabilities: dict[str, CapabilityV2] = {
        "world_db": CapabilityV2(
            protocol=CapabilityProtocol.POSTGRES,
            service="world-db",
            container_port=5432,
            configuration_name="WORLD_DATABASE_URL",
        )
    }
    readiness = [ReadinessProbeV2(capability="world_db", timeout_seconds=180)]
    contract_runtime = contract_runtime if isinstance(contract_runtime, dict) else {}
    runtime_command = [str(item) for item in (contract_runtime.get("command") or [])]
    is_bun_runtime = runtime_model.language.lower() == "bun" or bool(
        runtime_command and runtime_command[0] == "bun"
    )
    runtime_workdir = str(contract_runtime.get("workdir") or "")
    interface = contract_runtime.get("interface")
    interface = interface if isinstance(interface, dict) else {}
    # A generated contract may correctly identify the HTTP seam but omit its start command.
    # The repository's exec-form Dockerfile CMD is an explicit source-owned declaration; use it
    # before falling back to a guessed agent.py entrypoint. This works for any HTTP framework.
    named_entry = _job_entry(root, job)
    if not runtime_command and interface.get("kind") == "http" and not compose:
        language = runtime_model.language.lower()
        if subfolder:
            runtime_command = (
                dockerfile_run(
                    run_folder,
                    project=_runtime_component(root, runtime_workdir),
                    entry=named_entry,
                    source_root=root,
                )
                or []
            )
        elif language in _NODE_LANGUAGES:
            # A declared Node process launches in runtime.workdir, so that Dockerfile is the one.
            runtime_command = (
                dockerfile_run(
                    _runtime_component(root, runtime_workdir, python_project=False),
                    entry=named_entry,
                    source_root=root,
                )
                or []
            )
        else:
            # The root Dockerfile first, as before the Node lane; a workdir `node` CMD only fills its gap.
            runtime_command = (
                dockerfile_run(run_folder, entry=named_entry, source_root=root)
                or (
                    not language
                    and _undeclared_node_dockerfile_run(
                        root, runtime_workdir, entry=named_entry
                    )
                )
                or []
            )
    # Node is read after the Dockerfile CMD fill: that CMD can be the only sign of a Node agent.
    js_runtime = (
        "bun"
        if is_bun_runtime
        else "node"
        if _is_node(runtime_model.language, runtime_command)
        else ""
    )
    interface_port = interface.get("port")
    interface_health_path = readiness_probe_path(interface.get("health_path"))

    # A connect-only provider target is hosted by Vapi/Retell and is addressed by the
    # provider ID in the job.  When no repository was submitted there is deliberately no
    # customer process to discover or launch; the local runtime only owns the isolated world.
    # Keep repository-backed connect-only jobs on the normal path so uploaded tool/backend
    # implementations are still compiled and exercised.
    if provider_connect_only:
        return EnvironmentPlanV2(
            packaging="provider_connect_only",
            control_service=None,
            processes=tuple(processes),
            capabilities=capabilities,
            readiness=tuple(readiness),
        )

    if is_remote_cua:
        # The harness drives the surface itself; there is no customer process to discover or launch.
        return EnvironmentPlanV2(
            packaging=REMOTE_CUA_PACKAGING,
            control_service=None,
            processes=tuple(processes),
            capabilities=capabilities,
            readiness=tuple(readiness),
        )

    is_callback = is_graph = False
    if compose is not None:
        services = selected.services
        declared_control = selected.control_service or None
        # Compile the submitted topology.  Supported managed services become snapshot engines;
        # source services remain source processes.  Unknown image-only dependencies are rejected
        # explicitly instead of being silently emulated.
        managed_names: set[str] = set()
        compose_has_postgres = False
        for service_name, raw in services.items():
            service = raw if isinstance(raw, dict) else {}
            image = str(service.get("image") or "")
            image_name, image_tag = _catalog_image(image)
            if service.get("entrypoint") is not None:
                raise BundleAuthorError(
                    f"compose_entrypoint_unsupported: {service_name} declares an entrypoint; "
                    "the process compiler cannot preserve its container launch semantics"
                )
            unsupported = [
                key
                for key in ("privileged", "extends", "links", "volumes_from")
                if service.get(key)
            ]
            unsupported.extend(
                key
                for key in ("network_mode", "pid", "ipc")
                if service.get(key) == "host"
            )
            if unsupported:
                raise BundleAuthorError(
                    f"compose_capability_unsupported: {service_name} uses {', '.join(unsupported)}"
                )
            if not image and not service.get("build"):
                raise BundleAuthorError(
                    f"source_service_unsupported: {service_name} has no local build context"
                )
            if image_name == "postgres" and not service.get("build"):
                if service_name != "postgres":
                    raise BundleAuthorError(
                        f"managed_name_unsupported: postgres service must be named postgres, got {service_name}; "
                        f"rename the Compose service {service_name!r} to 'postgres' and point what reaches it "
                        "(depends_on, database host) at postgres"
                    )
                managed_names.add(service_name)
                compose_has_postgres = True
                continue
            if image_name == "redis" and not service.get("build"):
                processes.append(
                    ManagedProcess(
                        name=service_name,
                        engine=ManagedEngine.REDIS,
                        version=image_tag.split("-", 1)[0] or "7",
                        user=ProcessUser.SVC_DATA,
                    )
                )
                managed_names.add(service_name)
                capabilities[f"{service_name}_redis"] = CapabilityV2(
                    protocol=CapabilityProtocol.REDIS,
                    service=service_name,
                    container_port=6379,
                    configuration_name=f"{service_name.upper().replace('-', '_')}_URL",
                )
                readiness.append(ReadinessProbeV2(capability=f"{service_name}_redis"))
                continue
            if image and not service.get("build"):
                message = (
                    f"engine_unsupported: image-only service {service_name!r} "
                    f"({image!r}) is not in the snapshot catalog"
                )
                if scenario_build:
                    return EnvironmentPlanV2(
                        packaging="scenarios_only",
                        control_service=None,
                        processes=(_managed_world_db(),),
                        capabilities={"world_db": capabilities["world_db"]},
                        readiness=(
                            ReadinessProbeV2(
                                capability="world_db", timeout_seconds=180
                            ),
                        ),
                        target_runtime_unavailable=message,
                    )
                raise BundleAuthorError(message)

        source_services = [name for name in services if name not in managed_names]
        control_name = declared_control or (
            "agent"
            if "agent" in source_services
            else (
                "api"
                if "api" in source_services
                else source_services[-1]
                if source_services
                else ""
            )
        )
        if not control_name:
            raise BundleAuthorError(
                "control_service_missing: compose has no source-built service"
            )
        for service_name in source_services:
            service = services[service_name]
            build = service.get("build", ".")
            if isinstance(build, dict):
                context = str(build.get("context") or ".")
            else:
                context = str(build)
            service_root = (compose.parent / context).resolve()
            if not service_root.is_relative_to(root):
                raise BundleAuthorError(f"build_context_escape: {service_name}")
            environment = _compose_environment(service)
            depends = (
                list((service.get("depends_on") or {}).keys())
                if isinstance(service.get("depends_on"), dict)
                else list(service.get("depends_on") or [])
            )
            environment = _rewrite_managed_dependency_environment(
                environment,
                managed_services=managed_names,
                capabilities=capabilities,
            )
            depends = ["world-db" if item == "postgres" else item for item in depends]
            if service_name == "tools-api" and "postgres" in managed_names:
                # The target DB is intentionally a distinct per-world logical DB on the same
                # harness-owned Postgres engine. This preserves reset/isolation without another
                # daemon per call.
                environment.setdefault("DATABASE_URL", "{{WORLD_DATABASE_URL}}")
            if service_name == control_name and "tools-api" in source_services:
                environment["TOOLS_API_URL"] = "{{TOOLS_API_URL}}"
            if service_name == control_name:
                environment = {**declared_runtime_environment, **environment}
                if job.routes_target_model_through_gateway():
                    # Read at start-up by the shared sitecustomize hook.
                    environment["ALK_OPENAI_AGENTS_CHAT_COMPLETIONS"] = "1"
                    # Off until the hook has kept the SDK's export local; it then turns it on.
                    _sdk_tracing_off_until_the_hook(environment)
            if langgraph_postgres_checkpointer:
                environment["ALK_LANGGRAPH_POSTGRES_SETUP"] = "1"
            if langchain_gateway_model:
                environment["ALK_LANGCHAIN_GATEWAY_MODEL"] = "1"
            if is_livekit and service_name == control_name:
                environment.setdefault(
                    "LIVEKIT_AGENT_NAME",
                    "voice-booking-{{JOB_ID}}-w{{WORLD_INDEX}}",
                )
                environment.setdefault(
                    "HARNESS_TOOL_TRACE",
                    "{{WORLD_DIR}}/agent-tool-calls.jsonl",
                )
                # C1 §4: author the worker knob UNCONDITIONALLY into the LiveKit worker,
                # fed its own `{{PORT_<name>}}`. This IS what marks it knob-bearing.
                environment.update(_worker_knob_env(service_name))
            entry = (
                "agent/agent.py"
                if (service_root / "agent" / "agent.py").is_file()
                else "agent.py"
            )
            port = (
                8080
                if service_name in {"api", "tools-api"}
                or (service_name == control_name and not is_livekit)
                else None
            )
            declared_runtime = service_name == declared_control
            if declared_runtime:
                port = int(interface_port) if interface_port else port
            service_language = runtime_model.language if declared_runtime else ""
            dockerfile_rel = (
                str(build.get("dockerfile") or "").strip()
                if isinstance(build, dict)
                else ""
            )
            dockerfile_path: Path | None = None
            if dockerfile_rel:
                raw_df = service_root / dockerfile_rel
                resolved_df = raw_df.resolve()
                if not resolved_df.is_relative_to(root):
                    raise BundleAuthorError(f"build_dockerfile_escape: {service_name}")
                rel_anchor = (
                    service_root if raw_df.is_relative_to(service_root) else root
                )
                probe = rel_anchor
                for part in raw_df.relative_to(rel_anchor).parts:
                    probe = probe / part
                    if probe.is_symlink():
                        raise BundleAuthorError(
                            f"dockerfile_unread: {raw_df} is a link"
                        )
                if not raw_df.exists():
                    raise BundleAuthorError(
                        f"build_dockerfile_missing: {service_name}:{dockerfile_rel}"
                    )
                if not raw_df.is_file():
                    raise BundleAuthorError(
                        f"dockerfile_unread: {raw_df} is not a regular file"
                    )
                dockerfile_path = raw_df
            try:
                service_df = _parse_dockerfile_spec(
                    service_root,
                    dockerfile_path=dockerfile_path,
                    source_root=root,
                    largest=(
                        _LARGEST_RUNTIME_MANIFEST
                        if dockerfile_path is not None
                        else None
                    ),
                )
            except DockerfileUnread as exc:
                raise BundleAuthorError(str(exc)) from exc
            if service_df.unapplied_runs:
                logger.warning(
                    "dockerfile_unapplied_run",
                    extra={
                        "service": service_name,
                        "count": len(service_df.unapplied_runs),
                        "sample": service_df.unapplied_runs[0],
                    },
                )
            service_df_env = _dockerfile_runtime_env(service_df.env)
            service_env = (
                {**service_df_env, **environment} if service_df_env else environment
            )
            service_command = (
                (
                    runtime_command
                    or _compose_command(service.get("command"))
                    or service_df.command
                )
                if declared_runtime
                else (_compose_command(service.get("command")) or service_df.command)
            )
            service_node = _is_node(service_language, service_command or [])
            if (
                service_node
                and service_name == control_name
                and contract_interface_kind not in {"http", "command", "mcp"}
            ):
                # Only HTTP, command (subprocess bridge), or MCP stdio routes reach a Node control service.
                raise BundleAuthorError("runtime_node_http_interface_required")
            # A Node control service, declared or inferred, starts in runtime.workdir when that folder
            # is inside its build context; else in the context, as every Compose service does on dev.
            if (
                service_node
                and service_name == control_name
                and runtime_workdir.strip()
            ):
                _reject_node_workdir_symlinks(root, runtime_workdir)
            start = (
                _runtime_component(root, runtime_workdir, python_project=False)
                if service_node
                and service_name == control_name
                and runtime_workdir.strip()
                else service_root
            )
            node_planning_root = (
                start if start.is_relative_to(service_root) else service_root
            )
            process = _plan_source_process(
                root,
                language=service_language,
                version=(
                    runtime_model.version
                    if declared_runtime and runtime_model.language.lower() == "bun"
                    else ""
                ),
                name=service_name,
                root=node_planning_root,
                entry=entry,
                control=service_name == control_name,
                needs_secrets=needs_target_secrets and service_name == control_name,
                port=port,
                environment=service_env,
                depends_on=[item for item in depends if item != "postgres"],
                livekit_download=is_livekit and service_name == control_name,
                extras=runtime_model.extras if service_name == control_name else [],
                install=runtime_model.install if service_name == control_name else "",
                requirements_files=runtime_model.requirements_files
                if service_name == control_name
                else [],
                context_excludes=tuple(runtime_model.context_excludes)
                if service_name == control_name
                else (),
                run_override=service_command,
                python_version_override=(
                    input_policy.python_version_override()
                    if service_name == control_name
                    else None
                ),
                python_extras_override=(
                    input_policy.python_extras_override()
                    if service_name == control_name
                    else None
                ),
                node_lockfile=(
                    input_policy.node_lockfile_override()
                    if service_name == control_name
                    else None
                ),
            )
            if (
                port
                and service_name in {"api", "tools-api"}
                and not (is_livekit and service_name == control_name)
            ):
                # C1 §1 / checklist 2: the tools-api/api server pins its port in a Dockerfile CMD
                # copied verbatim into run_command. Rewrite it to consume its per-world allocated
                # port through the one valid wiring ($FI_TOOLS_PORT in `sh -c`) so it parallelizes
                # at W>1 instead of forcing a degrade to W=1.
                #
                # Track A′ D37 LIMITATION: a single process that is BOTH the knob-bearing LiveKit
                # control worker AND a consumable HTTP server runs W=1 only. It is excluded here so
                # it does NOT receive FI_TOOLS_PORT alongside FI_WORKER_HEALTH_PORT — both would
                # carry the SAME `{{PORT_<name>}}` token, colliding the worker health server and the
                # HTTP server on one port at any W. It stays a plain fixed_port (non-consumable) and
                # degrades to W=1 honestly (at W=1 the default health port does not collide). The
                # normal topology (control=agent + a separate tools-api) is unaffected.
                process = _consumable_source_process(
                    process, _FI_TOOLS_PORT, f"{{{{PORT_{service_name}}}}}"
                )
            # Compose commonly publishes a fixed host port for developer convenience while the
            # application itself already accepts its listen port through an environment value.
            # Keeping that published port as ``fixed_port`` unnecessarily collapses a generic
            # runtime to one world and prevents the isolation canary from being exercised.  When
            # the repository has an explicit, unambiguous port seam, bind each world to the
            # provisioner's allocated port instead.  This is framework- and modality-neutral:
            # services that truly hard-code their port retain the safe single-world fallback.
            if port and not (is_livekit and service_name == control_name):
                configurable_port_names = (
                    "PORT",
                    "HTTP_PORT",
                    "SERVER_PORT",
                    "UVICORN_PORT",
                )
                configured_port = next(
                    (
                        name
                        for name in configurable_port_names
                        if process.environment.get(name) == str(port)
                    ),
                    None,
                )
                if configured_port is not None:
                    process = process.model_copy(
                        update={
                            "environment": {
                                **process.environment,
                                configured_port: f"{{{{PORT_{service_name}}}}}",
                            },
                            "fixed_port": None,
                        }
                    )
            if is_livekit and service_name == control_name:
                # The LiveKit worker opens its HTTP health port before it has registered with
                # the dispatch service.  Treating the port as readiness creates a race where a
                # named dispatch is submitted in that gap; self-hosted LiveKit leaves that
                # dispatch unassigned even after the worker subsequently registers.  The worker
                # log is the first observable signal that it can actually accept the call.
                process = process.model_copy(
                    update={
                        "fixed_port": _livekit_cli_fixed_health_port(
                            process.run_command, process.environment, service_root, root
                        )
                        or process.fixed_port,
                        "started_check": StartedCheck(
                            log_marker="registered worker", timeout_seconds=180
                        ),
                    }
                )
            if service_node and not (
                root / process.working_directory
            ).resolve().is_relative_to(service_root.resolve()):
                raise BundleAuthorError(_NODE_LAYOUT_UNSUPPORTED)
            # Declared Bun starts from its own package folder; Python and Node workspace members wrap cd.
            if not (declared_runtime and runtime_model.language.lower() == "bun"):
                process = _python_component_command(
                    source=root,
                    component=node_planning_root if service_node else service_root,
                    process=process,
                )
            processes.append(process)
            if port:
                slug = "target_http" if service_name == control_name else "tools_api"
                config = (
                    "TARGET_HTTP_URL"
                    if service_name == control_name
                    else "TOOLS_UPSTREAM_URL"
                )
                capabilities[slug] = CapabilityV2(
                    protocol=CapabilityProtocol.HTTP,
                    service=service_name,
                    container_port=port,
                    configuration_name=config,
                )
                readiness.append(
                    ReadinessProbeV2(
                        capability=slug,
                        path=(
                            interface_health_path
                            if slug == "target_http" and declared_runtime and interface
                            else "/health"
                        ),
                        timeout_seconds=180,
                    )
                )
        if "tools-api" in source_services:
            processes = _behind_tool_proxy(
                processes,
                capabilities,
                readiness,
                control_name,
                declared_read_actions(tool_entrypoints),
            )
        packaging = "compose"
        split_families = _split_database_families(
            data_store, kept_database_names, compose_has_postgres=compose_has_postgres
        )
    else:
        contract_is_callback = (contract_interface_kind or "").strip().lower().replace(
            "-", "_"
        ) == "callable"
        contract_interface_entrypoint = str(interface.get("entrypoint") or "").strip()
        discovered_callback = (
            None
            # A Python example's callback is not a declared Node server's entry point.
            if is_livekit
            or js_runtime == "node"
            or (contract_is_callback and contract_interface_entrypoint)
            or (runtime_model.execution == "native" and runtime_command)
            else _discover_callback_entrypoint(run_folder, input_policy=input_policy)
        )
        graph_entrypoint = (
            _langgraph_entrypoint(run_folder)
            if not is_livekit
            and contract_modality == "chat"
            and not runtime_command
            and not (contract_is_callback and contract_interface_entrypoint)
            else None
        )
        is_graph = graph_entrypoint is not None and not discovered_callback
        is_callback = (
            not is_livekit
            and not is_graph
            and (contract_is_callback or discovered_callback is not None)
        )
        contract_interface_protocol = (
            str(interface.get("protocol") or "").strip().lower()
        )
        if (
            not is_livekit
            and not is_callback
            and contract_modality == "chat"
            and runtime_command
        ):
            if adk_problem := adk_cli_chat_problem(runtime_command):
                raise BundleAuthorError(adk_problem)
        is_streamlit_adapter = bool(
            not is_livekit
            and not is_callback
            and contract_modality == "chat"
            and runtime_command
            and _is_streamlit_command(runtime_command)
            and (
                contract_interface_kind == "command"
                or (
                    contract_interface_kind == "http"
                    and contract_interface_protocol == "fi.alk"
                )
            )
        )
        is_command_adapter = bool(
            not is_livekit
            and not is_callback
            and not is_streamlit_adapter
            and contract_modality == "chat"
            and runtime_command
            and contract_interface_kind == "command"
        )
        is_mcp_adapter = bool(
            not is_livekit
            and not is_callback
            and contract_modality == "chat"
            and runtime_command
            and contract_interface_kind == "mcp"
        )
        is_http_runtime = bool(
            not is_livekit
            and not is_callback
            and not is_streamlit_adapter
            and contract_modality == "chat"
            and runtime_command
            and contract_interface_kind == "http"
        )
        asgi_adapter_spec = (
            _extract_asgi_adapter_target(runtime_command)
            if is_http_runtime and not js_runtime and runtime_command
            else None
        )
        is_asgi_adapter = asgi_adapter_spec is not None
        is_declared_runtime = (
            is_command_adapter
            or is_mcp_adapter
            or is_streamlit_adapter
            or is_http_runtime
            or bool(runtime_model.execution == "native" and runtime_command)
        )
        entry = "agent.py"
        if not (run_folder / entry).is_file():
            entry = _python_entry(run_folder, named_entry) or entry
        if is_declared_runtime or is_graph:
            if js_runtime == "node" and runtime_workdir.strip():
                _reject_node_workdir_symlinks(root, runtime_workdir)
            component = server_start_folder(
                root,
                contract_runtime,
                _runtime_component(
                    root, runtime_workdir, python_project=js_runtime != "node"
                ),
            )
            entry = next(
                (
                    item
                    for item in runtime_command
                    if item.endswith(".py")
                    and ((run_folder if subfolder else component) / item).is_file()
                ),
                "agent.py",
            )
        elif (
            not is_callback
            and not is_livekit
            and not runtime_command
            and contract_interface_kind == "http"
            and runtime_workdir.strip()
            # The folder the agent is named for is the default workdir, not a chosen one.
            and not (subfolder and run_folder == agent_root)
        ):
            raise BundleAuthorError(
                "runtime_http_command_missing: set runtime.command to the source-declared "
                "native HTTP server command and runtime.workdir to its working directory; "
                "an internal agent.py is not evidence of an HTTP server"
            )
        elif not is_callback and not (run_folder / entry).is_file():
            component, entry = _discovered_python_component(
                root, search=run_folder if subfolder else None, livekit=is_livekit
            )
        else:
            component = _runtime_component(root, runtime_workdir) if subfolder else root
        control_name = "agent"
        port = None if is_livekit else int(interface_port or 8080)
        environment = (
            {
                **declared_runtime_environment,
                "LIVEKIT_AGENT_NAME": (
                    root.name.replace("_", "-") + "-{{JOB_ID}}-w{{WORLD_INDEX}}"
                ),
                "HARNESS_TOOL_TRACE": "{{WORLD_DIR}}/agent-tool-calls.jsonl",
                # C1 §4: the single LiveKit worker carries the worker knob, fed its own token.
                **_worker_knob_env(control_name),
            }
            if is_livekit
            else dict(declared_runtime_environment)
        )
        if port is not None:
            environment["PORT"] = f"{{{{PORT_{control_name}}}}}"
        if job.routes_target_model_through_gateway():
            # Read at start-up by the shared sitecustomize hook.
            # The SDK's tracing is off until the kit's hook has kept its export from reaching
            # OpenAI; the hook then turns it back on, so the kit's span observation runs. A
            # process the hook never reaches (python -I, a shell around it) keeps it off.
            environment["ALK_OPENAI_AGENTS_CHAT_COMPLETIONS"] = "1"
            _sdk_tracing_off_until_the_hook(environment)
        if langgraph_postgres_checkpointer:
            environment["ALK_LANGGRAPH_POSTGRES_SETUP"] = "1"
        if langchain_gateway_model:
            environment["ALK_LANGCHAIN_GATEWAY_MODEL"] = "1"
        if js_runtime and not (
            is_http_runtime
            or is_command_adapter
            or is_mcp_adapter
            or is_streamlit_adapter
        ):
            raise BundleAuthorError(f"runtime_{js_runtime}_http_interface_required")
        callback_entrypoint = (
            (
                contract_interface_entrypoint
                or discovered_callback
                or _callback_entrypoint(run_folder, input_policy=input_policy)
            )
            if is_callback
            else None
        )
        if subfolder and callback_entrypoint:
            module = callback_entrypoint.partition(":")[0].replace(".", "/")
            module_file = run_folder / f"{module}.py"
            if module_file.is_file():
                _install_root_for(root, run_folder, module_file)
        callback_carries_langgraph = bool(
            is_callback
            and contract_is_callback
            and contract_interface_entrypoint
            and contract_modality == "chat"
        )
        if is_command_adapter or is_graph or callback_carries_langgraph:
            from .chat_call_runner import (
                _chat_target_timeout_seconds,
                agent_chat_timeout_seconds,
            )

            deadline = agent_chat_timeout_seconds(job) or _chat_target_timeout_seconds()
            key = (
                "ALK_LANGGRAPH_TIMEOUT_SECONDS"
                if (is_graph or callback_carries_langgraph)
                else "ALK_SUBPROCESS_TIMEOUT_SECONDS"
            )
            # Leave time for the bridge to send its response before the caller's deadline.
            environment[key] = str(deadline - min(1.0, deadline / 10))
        if is_graph:
            environment.update(
                {
                    "PORT": "{{PORT_agent}}",
                    "ALK_LANGGRAPH_ENTRYPOINT": graph_entrypoint,
                }
            )
        if callback_entrypoint:
            environment.update(
                {
                    "PORT": "{{PORT_agent}}",
                    "ALK_CALLBACK_ENTRYPOINT": callback_entrypoint,
                }
            )
        single_df = _parse_dockerfile_spec(
            run_folder if subfolder else component,
            project=component,
            entry=named_entry,
            source_root=root,
        )
        if single_df.unapplied_runs:
            logger.warning(
                "dockerfile_unapplied_run",
                extra={
                    "service": "agent",
                    "count": len(single_df.unapplied_runs),
                    "sample": single_df.unapplied_runs[0],
                },
            )
        single_df_env = _dockerfile_runtime_env(single_df.env)
        single_env = {**single_df_env, **environment} if single_df_env else environment
        df_run_folder = (
            (component / single_df.workdir).resolve()
            if single_df.workdir and not subfolder and not js_runtime
            else None
        )
        process = _plan_source_process(
            root,
            language=runtime_model.language,
            name=control_name,
            # Bun walks up to its package root from the run folder; Node's package is that folder.
            root=(
                (run_folder if js_runtime else component)
                if subfolder
                else root
                if is_callback
                else component
            ),
            entry=(
                None
                if is_callback
                or is_command_adapter
                or is_mcp_adapter
                or is_streamlit_adapter
                or is_asgi_adapter
                or is_graph
                else entry
            ),
            control=True,
            needs_secrets=needs_target_secrets,
            port=port,
            environment=single_env,
            livekit_download=is_livekit,
            extras=runtime_model.extras,
            install=runtime_model.install,
            version=runtime_model.version,
            requirements_files=runtime_model.requirements_files,
            context_excludes=tuple(runtime_model.context_excludes),
            run_override=(
                None
                if is_callback
                or (is_command_adapter and not js_runtime)
                or (is_mcp_adapter and not js_runtime)
                or (is_streamlit_adapter and not js_runtime)
                or is_asgi_adapter
                or is_graph
                # A framework server runs as the sandbox needs it (`langgraph dev` without its file watcher).
                else server_command(runtime_command) or single_df.command
            ),
            run_folder=(
                _python_server_run_folder(component, run_folder, runtime_command)
                if is_http_runtime and subfolder and not js_runtime
                else run_folder
                if subfolder and not js_runtime
                else df_run_folder
            ),
            python_version_override=input_policy.python_version_override(),
            python_extras_override=input_policy.python_extras_override(),
            node_lockfile=input_policy.node_lockfile_override(),
        )
        if is_graph:
            python_command = process.run_command
            process = process.model_copy(
                update={
                    "run_command": python_command + ["-c", _langgraph_adapter_source()],
                    "started_check": StartedCheck(port=True, timeout_seconds=180),
                }
            )
        if is_callback:
            python_command = process.run_command
            adapter_args = (
                ["-c", _callback_adapter_source(), _langgraph_adapter_source()]
                if callback_carries_langgraph
                else ["-c", _callback_adapter_source()]
            )
            process = process.model_copy(
                update={
                    "run_command": python_command + adapter_args,
                    "started_check": StartedCheck(port=True, timeout_seconds=180),
                }
            )
        if is_command_adapter:
            raw_command_input = interface.get("command_input")
            try:
                command_input = (
                    CommandInput.model_validate(raw_command_input)
                    if raw_command_input is not None
                    else None
                )
            except ValueError as exc:
                raise BundleAuthorError(str(exc)) from exc
            if runtime_command and runtime_command[0] in {
                COMMAND_INPUT_FILE_PLACEHOLDER,
                COMMAND_MESSAGE_PLACEHOLDER,
            }:
                raise BundleAuthorError(
                    "runtime_command_template_launcher_forbidden: input placeholder cannot be command[0]"
                )
            command = (
                process.run_command
                if js_runtime
                else _submitted_command(process, runtime_command)
            )
            python_command = ["python3"] if js_runtime else process.run_command
            adapter_env = {
                **process.environment,
                "PORT": "{{PORT_agent}}",
                **_subprocess_adapter_environment(command, command_input, interface),
            }
            if (
                environment_needs
                and "ALK_SUBPROCESS_TIMEOUT_SECONDS" not in adapter_env
            ):
                adapter_env["ALK_SUBPROCESS_TIMEOUT_SECONDS"] = "540"
            process = process.model_copy(
                update={
                    "run_command": python_command
                    + ["-c", _subprocess_adapter_source()],
                    "environment": adapter_env,
                    "started_check": StartedCheck(port=True, timeout_seconds=180),
                }
            )
        if is_mcp_adapter:
            mcp_command = (
                process.run_command
                if js_runtime
                else _submitted_command(process, runtime_command)
            )
            python_command = ["python3"] if js_runtime else process.run_command
            mcp_env = {
                **process.environment,
                "PORT": "{{PORT_agent}}",
                "ALK_MCP_COMMAND": json.dumps(mcp_command),
            }
            mcp_tool = str(interface.get("mcp_tool") or "").strip()
            mcp_arg_name = str(interface.get("mcp_arg_name") or "").strip()
            if mcp_tool:
                mcp_env["ALK_MCP_TOOL"] = mcp_tool
            if mcp_arg_name:
                mcp_env["ALK_MCP_ARG_NAME"] = mcp_arg_name
            if environment_needs and "ALK_MCP_TIMEOUT_SECONDS" not in mcp_env:
                mcp_env["ALK_MCP_TIMEOUT_SECONDS"] = "600"
            process = process.model_copy(
                update={
                    "run_command": python_command + ["-c", _mcp_adapter_source()],
                    "environment": mcp_env,
                    "started_check": StartedCheck(port=True, timeout_seconds=180),
                }
            )
        if is_streamlit_adapter:
            streamlit_command = (
                process.run_command
                if js_runtime
                else _submitted_command(process, runtime_command)
            )
            python_command = ["python3"] if js_runtime else process.run_command
            streamlit_env = {
                **process.environment,
                "PORT": "{{PORT_agent}}",
                "ALK_STREAMLIT_COMMAND": json.dumps(streamlit_command),
            }
            if (
                environment_needs
                and "ALK_STREAMLIT_TIMEOUT_SECONDS" not in streamlit_env
            ):
                streamlit_env["ALK_STREAMLIT_TIMEOUT_SECONDS"] = "540"
            process = process.model_copy(
                update={
                    "run_command": python_command + ["-c", _streamlit_adapter_source()],
                    "environment": streamlit_env,
                    "started_check": StartedCheck(port=True, timeout_seconds=180),
                }
            )
        if is_asgi_adapter and asgi_adapter_spec is not None:
            asgi_target, asgi_args = asgi_adapter_spec
            python_command = process.run_command
            asgi_env = {
                **process.environment,
                "PORT": f"{{{{PORT_{control_name}}}}}",
                "ALK_ASGI_TARGET": asgi_target,
                "ALK_ASGI_ARGS": json.dumps(asgi_args),
            }
            process = process.model_copy(
                update={
                    "run_command": python_command + ["-c", _asgi_adapter_source()],
                    "environment": asgi_env,
                    "started_check": StartedCheck(port=True, timeout_seconds=180),
                }
            )
        if (
            process.started_check is not None
            and server_start_seconds(runtime_command, 0) > 0
        ):
            process = process.model_copy(
                update={
                    "started_check": process.started_check.model_copy(
                        update={
                            "timeout_seconds": server_start_seconds(
                                runtime_command, process.started_check.timeout_seconds
                            )
                        }
                    )
                }
            )
        if (
            is_http_runtime
            and not is_asgi_adapter
            and serves_port_option(
                root, {**contract_runtime, "command": runtime_command}
            )
        ):
            # A framework server's ``--port`` seam is wired to the world's allocated port so a multi-world chat run
            # does not collapse to serial execution or collide on 8080.
            process = _consumable_source_process(
                process, "PORT", f"{{{{PORT_{control_name}}}}}"
            )
        from . import features

        if features.enabled("observe_launch", job):
            process = _wire_port_placeholder_command(process)
        reads_port_env = False
        if port is not None:
            placeholder = f"{{{{PORT_{control_name}}}}}"
            # Limit candidates to *PORT variables equal to the contract port that have no remote
            # or malformed *HOST / *URL peer (e.g. TOOLS_HOST=tools, SVC_URL=svc:8080) and are
            # read by source; loopback/unspecified peers (via normalize_ip_or_host) stay local.
            target_port = str(port)
            port_candidates = [
                name
                for name, value in sorted(process.environment.items())
                if name != "PORT"
                and name.endswith("_PORT")
                and value.strip() == target_port
                and not _has_remote_service_peer(process.environment, name)
            ]
            matched_port_vars = (
                sorted(_read_env_vars(component, port_candidates))
                if port_candidates
                else []
            )
            reads_port_env = bool(matched_port_vars) or _reads_port_from_environment(
                component
            )
            if matched_port_vars:
                updated_env = dict(process.environment)
                for name in matched_port_vars:
                    updated_env[name] = placeholder
                process = process.model_copy(update={"environment": updated_env})
        if (
            port is not None
            and not process.fixed_port_consumable
            and (
                is_graph
                or is_callback
                or is_command_adapter
                or is_mcp_adapter
                or is_streamlit_adapter
                or is_asgi_adapter
                or reads_port_env
            )
        ):
            # ``PORT`` already carries this world's port and the listener reads it: our adapter
            # or the agent's own source. Kept as ``fixed_port``, the contract's port would force
            # one world. Source with no such read keeps it, because it may hard-code that port.
            process = process.model_copy(update={"fixed_port": None})
        if is_livekit:
            update: dict[str, Any] = {
                "started_check": StartedCheck(
                    log_marker="registered worker", timeout_seconds=180
                )
            }
            # Only a Dockerfile CMD carries the subcommand today, so a repository without one
            # starts `agent.py` bare and never reaches the registration this check waits for.
            if _hands_off_to_livekit_cli(
                run_folder if subfolder else component, entry
            ) and not (set(process.run_command) & _LIVEKIT_WORKER_SUBCOMMANDS):
                update["run_command"] = [*process.run_command, "start"]
            final_run_command = update.get("run_command", process.run_command)
            update["fixed_port"] = _livekit_cli_fixed_health_port(
                final_run_command, process.environment, component, root
            )
            process = process.model_copy(update=update)
        if js_runtime != "bun":
            process = _python_component_command(
                source=root,
                component=(
                    _python_server_run_folder(component, run_folder, runtime_command)
                    if is_http_runtime and subfolder and not js_runtime
                    else run_folder if subfolder else root if is_callback else component
                ),
                process=process,
            )
        resources = {}
        directories = []
        target_names = process_secret_environment_names(
            alias
            for alias, reference in job.agent.secret_refs.items()
            if reference.purpose == "target_provider"
        )
        split_families = _split_database_families(
            data_store, kept_database_names, compose_has_postgres=False
        )
        native_split_names = {name for family in split_families for name in family}
        for path, resource in runtime_model.config_files.items():
            try:
                relative = Path(path).relative_to(process.working_directory).as_posix()
            except ValueError as exc:
                raise BundleAuthorError(
                    f"runtime_config_outside_process_source: {path} is outside process "
                    f"working_directory {process.working_directory!s}; declare config_files "
                    "paths under runtime.workdir"
                ) from exc
            for key, alias in resource.secret_aliases.items():
                if (
                    alias not in target_names
                    and database not in (key, alias)
                    and key not in native_split_names
                    and alias not in native_split_names
                ):
                    raise BundleAuthorError("runtime_config_target_reference_required")
            resources[relative] = resource
        needs_root_widening = False
        for path in runtime_model.directories:
            try:
                Path(path).relative_to(process.working_directory)
            except ValueError as exc:
                candidate = (root / path).resolve()
                if (
                    process.working_directory != "."
                    and not Path(path).is_absolute()
                    and ".." not in Path(path).parts
                    and candidate.is_relative_to(root.resolve())
                ):
                    needs_root_widening = True
                else:
                    raise BundleAuthorError(
                        f"runtime_directory_outside_process_source: {path} is outside process "
                        f"working_directory {process.working_directory!s}; declare directories "
                        "paths under runtime.workdir"
                    ) from exc
        if needs_root_widening:
            old_wd = process.working_directory
            old_wd_path = Path(old_wd)
            resources = {
                (old_wd_path / rel).as_posix(): resource
                for rel, resource in resources.items()
            }
            wrapped_builds = [
                [*_SOURCE_PROCESS_WRAPPER, old_wd, *cmd]
                for cmd in process.build_commands
            ]
            wrapped_run = [*_SOURCE_PROCESS_WRAPPER, old_wd, *process.run_command]
            process = process.model_copy(
                update={
                    "working_directory": ".",
                    "build_commands": wrapped_builds,
                    "run_command": wrapped_run,
                }
            )
        for path in runtime_model.directories:
            try:
                directories.append(
                    Path(path).relative_to(process.working_directory).as_posix()
                )
            except ValueError as exc:
                raise BundleAuthorError(
                    f"runtime_directory_outside_process_source: {path} is outside process "
                    f"working_directory {process.working_directory!s}; declare directories "
                    "paths under runtime.workdir"
                ) from exc
        process = process.model_copy(
            update={
                "config_files": resources,
                "directories": directories,
                "local_auth": local_auth,
            }
        )
        if local_auth:
            local_auth.reject_collisions(
                set(process.environment) | set(process.build_environment or {})
            )
        processes.append(process)
        if port:
            capabilities["target_http"] = CapabilityV2(
                protocol=CapabilityProtocol.HTTP,
                service=control_name,
                container_port=port,
                configuration_name="TARGET_HTTP_URL",
            )
            readiness.append(
                ReadinessProbeV2(
                    capability="target_http",
                    path=(
                        "/health"
                        if is_command_adapter
                        or is_callback
                        or is_graph
                        or is_mcp_adapter
                        or is_streamlit_adapter
                        else (interface_health_path if interface else "/health")
                    ),
                    timeout_seconds=server_start_seconds(runtime_command, 180),
                )
            )
        if runtime_model.tool_service is not None:
            # The source's own tools server, which only its developer starts beside the agent.
            processes.append(_tool_service_process(root, runtime_model.tool_service))
            capabilities["tools_api"] = CapabilityV2(
                protocol=CapabilityProtocol.HTTP,
                service="tools-api",
                container_port=runtime_model.tool_service.port,
                configuration_name="TOOLS_UPSTREAM_URL",
            )
            processes = [
                candidate.model_copy(
                    update={
                        "environment": {
                            **candidate.environment,
                            runtime_model.tool_service.url_environment: (
                                "{{TOOLS_API_URL}}"
                                + runtime_model.tool_service.url_path
                            ),
                        }
                    }
                )
                if isinstance(candidate, SourceProcess)
                and candidate.name == control_name
                else candidate
                for candidate in processes
            ]
            processes = _behind_tool_proxy(
                processes,
                capabilities,
                readiness,
                control_name,
                declared_read_actions(tool_entrypoints),
            )
        packaging = (
            "dockerfile"
            if (run_folder / "Dockerfile").is_file()
            else f"generated_{js_runtime}"
            if js_runtime
            else "generated_python"
        )

    toolbox = _mcp_toolbox_definition(agent_root)
    if toolbox is not None and control_name:
        processes.append(_mcp_toolbox_process())
        rewritten: list[ManagedProcess | SourceProcess] = []
        for candidate in processes:
            if isinstance(candidate, SourceProcess) and candidate.name == control_name:
                dependencies = [*candidate.depends_on]
                if "mcp-toolbox" not in dependencies:
                    dependencies.append("mcp-toolbox")
                candidate = candidate.model_copy(
                    update={
                        "depends_on": dependencies,
                        "environment": {
                            **candidate.environment,
                            "MCP_TOOLBOX_URL": "{{MCP_TOOLBOX_URL}}",
                        },
                    }
                )
            rewritten.append(candidate)
        processes = rewritten
        capabilities["mcp_toolbox"] = CapabilityV2(
            protocol=CapabilityProtocol.HTTP,
            service="mcp-toolbox",
            container_port=5000,
            configuration_name="MCP_TOOLBOX_URL",
        )
        readiness.append(
            ReadinessProbeV2(
                capability="mcp_toolbox", path="/health", timeout_seconds=180
            )
        )

    if database:
        services = selected.services if isinstance(selected, ComposeSelection) else {}
        listed = {
            process.name
            for process in processes
            if isinstance(process, SourceProcess)
            and process.source_origin != "bundle"
            and (
                database in runtime_model.required_environment.get(process.name, ())
                or database
                in {
                    str(item).partition("=")[0]
                    for item in services.get(process.name, {}).get("environment") or ()
                }
                or "{{" not in process.environment.get(database, "{{")
                or any(
                    database
                    in {*f.values, *f.secret_aliases, *f.secret_aliases.values()}
                    for f in process.config_files.values()
                )
            )
        } or {control_name}
        processes = [
            _on_the_world(process, database)
            if isinstance(process, SourceProcess) and process.name in listed
            else process
            for process in processes
        ]
        if database in job.agent.secret_refs and any(
            _WORLD_DATABASE == getattr(p, "environment", {}).get(database)
            for p in processes
        ):
            logger.warning(
                "plan: the saved value of %s is not used: the environment sets it to its own database",
                database,
            )
    if split_families:
        services = selected.services if isinstance(selected, ComposeSelection) else {}
        named_families = set(_named_split_families(data_store, split_families))
        wired_split_names: set[str] = set()
        for family in split_families:
            members = set(family)
            listed = {
                process.name
                for process in processes
                if isinstance(process, SourceProcess)
                and process.source_origin != "bundle"
                and _process_reads_any(
                    process,
                    members,
                    runtime_model.required_environment.get(process.name, ()),
                    services.get(process.name, {}).get("environment") or (),
                )
            }
            if not listed and family in named_families and control_name:
                listed = {control_name}
            if not listed:
                continue
            wired_split_names.update(family)
            processes = [
                _split_on_the_world(process, family)
                if isinstance(process, SourceProcess) and process.name in listed
                else process
                for process in processes
            ]
        for member in sorted(wired_split_names & set(job.agent.secret_refs)):
            if any(
                "{{WORLD_DATABASE_" in getattr(p, "environment", {}).get(member, "")
                for p in processes
            ):
                logger.warning(
                    "plan: the saved value of %s is not used: the environment sets it to its own database",
                    member,
                )
    processes = [
        _explicit_split_config_on_the_world(process, kept_database_names)
        if isinstance(process, SourceProcess) and process.source_origin != "bundle"
        else process
        for process in processes
    ]
    bindings: dict[str, set[str]] = {}
    customer_bindings: dict[str, set[str]] = {}
    normalized_processes: list[ManagedProcess | SourceProcess] = []
    for process in processes:
        if not isinstance(process, SourceProcess):
            bindings[process.name] = set()
            customer_bindings[process.name] = set()
            normalized_processes.append(process)
            continue
        purposes = {purpose.value for purpose in process.secret_purposes}
        secret_names = process_secret_environment_names(
            {
                alias
                for alias, reference in job.agent.secret_refs.items()
                if reference.purpose in purposes
                and reference.purpose not in {"source_checkout", "simulator_provider"}
            }
        )
        environment: dict[str, str] = {}
        for name, value in process.environment.items():
            if "${" not in value or name == "ALK_SUBPROCESS_COMMAND":
                environment[name] = value
                continue
            match = re.fullmatch(
                r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?:(:?[-?])(.*))?\}", value
            )
            if not match:
                if _only_surface_env_placeholders(value):
                    environment[name] = value
                    continue
                if _is_self_referential_runtime_path(name, value):
                    continue
                raise BundleAuthorError(
                    f"compose_interpolation_unsupported: {process.name}.{name}"
                )
            variable, operator, default = match.groups()
            if (
                variable == name
                and name in _SELF_REFERENTIAL_RUNTIME_PATH_VARS
                and variable not in secret_names
                and variable not in declared_runtime_environment
            ):
                continue
            if (
                variable in SURFACE_RUNTIME_ENV_PLACEHOLDERS
                and variable not in secret_names
                and variable not in declared_runtime_environment
            ):
                # Preserve surface-runtime placeholders so process_runtime.py resolves
                # them once per-world browser/desktop surfaces spin up.
                environment[name] = value
                continue
            if variable != name and operator in {"?", ":?"}:
                raise BundleAuthorError(
                    f"compose_interpolation_unsupported: {process.name}.{name} aliases {variable}"
                )
            if variable in secret_names or variable in declared_runtime_environment:
                if variable != name:
                    raise BundleAuthorError(
                        f"compose_interpolation_unsupported: {process.name}.{name} aliases {variable}"
                    )
                if (
                    variable in declared_runtime_environment
                    and variable not in secret_names
                ):
                    environment[name] = declared_runtime_environment[variable]
                continue
            environment[name] = default if operator in {"-", ":-"} else ""
        configured_secret_names = {
            name
            for resource in process.config_files.values()
            for name, alias in resource.secret_aliases.items()
            if alias in secret_names
        }
        customer_bindings[process.name] = secret_names | configured_secret_names
        bindings[process.name] = (
            {name for name, value in environment.items() if value}
            | customer_bindings[process.name]
        )
        if process.local_auth:
            bindings[process.name].add(process.local_auth.server_environment)
        if process.name == control_name and environment_needs:
            needs_set = {str(n).strip().lower() for n in environment_needs}
            if "browser" in needs_set or "desktop" in needs_set:
                bindings[process.name].update(
                    {
                        "ALK_BROWSER_CDP_URL",
                        "BROWSER_USE_CDP_URL",
                        "CDP_URL",
                        "BROWSER_FIRST_PAGE",
                    }
                )
            if "desktop" in needs_set:
                bindings[process.name].update(
                    {
                        "ALK_DESKTOP_URL",
                        "ALK_DESKTOP_TOKEN",
                        "ALK_DESKTOP_DISPLAY",
                        "DISPLAY",
                        "WIDTH",
                        "HEIGHT",
                        "DISPLAY_NUM",
                    }
                )
        normalized_processes.append(
            process.model_copy(update={"environment": environment})
        )
    model_setting = ""
    model_provider = ""
    if isinstance(contract_model, Mapping):
        raw_setting = contract_model.get("setting")
        raw_provider = contract_model.get("provider")
        model_setting = raw_setting if isinstance(raw_setting, str) else ""
        model_provider = raw_provider if isinstance(raw_provider, str) else ""
    try:
        admission = assess_configuration(
            runtime=runtime_model,
            selected=selected,
            supplied_by_process=bindings,
            customer_supplied_by_process=customer_bindings,
            model_setting=model_setting,
            model_provider=model_provider,
        )
        deferred_agent_settings = ()
        deferred_agent_model: tuple[str, str] | None = None
        if scenario_build and not isinstance(selected, ComposeSelection):
            # Only the target agent is idle during reviewed scenario generation.
            deferred_agent_settings = tuple(
                sorted(
                    {
                        item.environment_name
                        for item in admission.missing
                        if item.process == control_name
                        and item.origin == "runtime_declaration"
                    }
                )
            )
            if (
                deferred_agent_settings
                and model_setting.strip()
                and model_provider.strip()
            ):
                deferred_agent_model = (model_setting.strip(), model_provider.strip())
            admission = admission.model_copy(
                update={
                    "missing": [
                        item
                        for item in admission.missing
                        if item.process != control_name
                    ]
                }
            )
        admission.require_no_missing_declarations()
    except ValueError as exc:
        from .credentials import MissingConfigurationError

        if isinstance(exc, MissingConfigurationError):
            raise BundleAuthorError(
                str(exc),
                missing_inputs=exc.missing,
                reason_code="target_runtime_configuration_missing",
            ) from exc
        raise BundleAuthorError(str(exc)) from exc
    processes = [
        process.model_copy(
            update={
                "workspaces": {
                    name: (Path(process.source_component) / path).as_posix()
                    for name, path in runtime_model.workspaces.items()
                }
            }
        )
        if isinstance(process, SourceProcess) and process.name == control_name
        else process
        for process in normalized_processes
    ]

    # The build's own marker reaches a process from the build alone: a Compose service's environment or a
    # configuration file's public values that name it are refused, as alk.yaml's are.
    for process in processes:
        if _SPANS_NEWLY_ON in (getattr(process, "environment", None) or {}):
            raise BundleAuthorError(
                f"runtime_environment_reserved_name: {_SPANS_NEWLY_ON}"
            )
        if _node_install_step(process) is not None:
            _check_node_options_environment(process)

    # A Compose agent, selected or authored, gets the framework observation too, but not import-mode tool bindings.
    compose = (
        isinstance(selected, ComposeSelection) or runtime_model.execution == "compose"
    )
    voice = str(contract_modality or "").strip().lower() == "voice"
    trace_environment: dict[str, str] = {}
    # Read from the planned control process: a Compose command or Dockerfile CMD can be all that makes it Node.
    node_control = _node_control(processes, control_name)
    if node_control and not voice:
        processes = [
            process.model_copy(
                update={"environment": {**process.environment, **_NODE_TOOL_TRACE_ENVIRONMENT}}
            )
            if isinstance(process, SourceProcess) and process.name == control_name
            else process
            for process in processes
        ]
    elif (runtime_model.command or compose) and not voice:
        trace_environment = _source_tool_trace_environment(
            root,
            runtime_model,
            (tool_entrypoints or [])
            if contract_interface_kind == "command"
            and not isinstance(selected, ComposeSelection)
            else [
                entry for entry in (tool_entrypoints or [])
                if entry.get("mode") == "unreachable"
                and not isinstance(selected, ComposeSelection)
            ],
        )
    elif (
        voice
        and runtime_model.language.lower() in {"", "python", "py"}
        and any(
            isinstance(process, SourceProcess)
            and process.name == control_name
            and "HARNESS_TOOL_TRACE" in process.environment
            for process in processes
        )
    ):
        # A voice agent's tool calls are traced by its LiveKit worker, which writes the trace file; its framework's
        # spans are read too, in every job process the worker starts, for the hand-offs between its agents. A tool call
        # both report is counted once (`collect_seam_calls`).
        trace_environment = {"ALK_OBSERVE_FRAMEWORKS": "1"}
    elif (
        (is_callback or is_graph)
        and not voice
        and runtime_model.language.lower() in {"", "python", "py"}
    ):
        # A callback or `langgraph.json` agent with no runtime command: its framework spans are switched on here. The
        # marker tells the reader that a span is a call only where no other source recorded one, and keeps the
        # tracer's bindings.
        trace_environment = dict(_CALLBACK_SPAN_ENVIRONMENT)
    if trace_environment:
        processes = [
            process.model_copy(
                update={
                    "environment": {**process.environment, **trace_environment},
                    "build_commands": [
                        *process.build_commands,
                        framework_instrumentation_command(
                            uv_run_project(process.run_command)
                        ),
                    ],
                }
            )
            if isinstance(process, SourceProcess) and process.name == control_name
            else process
            for process in processes
        ]

    return EnvironmentPlanV2(
        deferred_agent_settings=deferred_agent_settings,
        deferred_agent_model=deferred_agent_model,
        packaging=packaging,
        control_service=control_name,
        processes=tuple(processes),
        capabilities=capabilities,
        readiness=tuple(readiness),
        langgraph_postgres_checkpointer=langgraph_postgres_checkpointer,
        langgraph_checkpoint_schemas=checkpoint_schemas,
    )


def _install_strategy(component: Path, runtime: Runtime) -> str | None:
    """The install strategy the generated runtime's build picks for this component, or ``None``
    when it picks none."""
    try:
        return _python_install(component, runtime, list(runtime.command or []))[1]
    except GeneratedRuntimeError:
        return None


def _declared_requirements(source: Path, runtime: Runtime) -> list[Any]:
    """What the build installs, as the project's dependencies, the chosen extras, the requirement
    files the runtime names, and ``requirements.txt`` when there is no ``pyproject.toml``."""
    component = _runtime_component(source, runtime.workdir)
    project = _pyproject_document(component / "pyproject.toml").get("project", {})
    requirements = list(project.get("dependencies", []))
    for extra in runtime.extras:
        requirements.extend(project.get("optional-dependencies", {}).get(extra, []))
    requirement_files = list(runtime.requirements_files)
    if not (component / "pyproject.toml").is_file():
        requirement_files.append("requirements.txt")
    for name in requirement_files:
        try:
            path = (component / name).resolve()
            if path.is_relative_to(source) and path.is_file():
                requirements.extend(path.read_text(encoding="utf-8").splitlines())
        except (OSError, RuntimeError, UnicodeDecodeError):
            continue
    return requirements


def _sdk_tracing_off_until_the_hook(environment: dict[str, str]) -> None:
    """Turn the Agents SDK's tracing off for a gateway-routed process. The marker tells the kit's
    hook the switch is the kit's to turn back on once the SDK's export is local; a customer's own
    switch, already on, stays theirs."""
    # The SDK reads "1" and "true" (any case) as off.
    if str(
        environment.get("OPENAI_AGENTS_DISABLE_TRACING", "")
    ).strip().lower() not in {
        "1",
        "true",
    }:
        environment["ALK_SDK_TRACING_OFF_BY_KIT"] = "1"
    environment["OPENAI_AGENTS_DISABLE_TRACING"] = "1"


def _source_tool_trace_environment(
    source: Path, runtime: Runtime, entries: list[dict[str, Any]]
) -> dict[str, str]:
    if runtime.language.lower() not in {"", "python", "py"}:
        return {}
    from .tool_certification import traced_framework_tool_bindings

    declared = []
    for raw in entries:
        entry = ToolEntry.model_validate(raw)
        if entry.mode in {"import", "construct"} and entry.module and entry.callable:
            declared.append(
                {
                    "name": entry.tool,
                    "module": entry.module,
                    "callable": entry.callable,
                }
            )
        elif entry.mode == "unreachable":
            declared.extend(traced_framework_tool_bindings(entry, source))
    # Every Python agent's framework spans are read for its tool calls and the agent that made
    # each, so any multi-agent source is observed without changes to it.
    environment = {
        "HARNESS_TOOL_TRACE": "{{WORLD_DIR}}/agent-tool-calls.jsonl",
        "ALK_OBSERVE_FRAMEWORKS": "1",
    }
    if declared:
        environment["ALK_TOOL_TRACE_BINDINGS"] = json.dumps(declared, sort_keys=True)
    requirements = _declared_requirements(source, runtime)
    if any(
        re.match(r"^crewai(?:\s|\[|[<>=!~@;]|$)", requirement.strip(), re.IGNORECASE)
        for requirement in requirements
        if isinstance(requirement, str)
    ):
        environment["ALK_CREWAI_TOOL_TRACE"] = "1"
        environment.setdefault("CREWAI_DISABLE_TELEMETRY", "true")
        environment.setdefault("OTEL_SDK_DISABLED", "true")
    return environment


_SOURCE_TOOL_TRACE_VERSION = 2

# Spans switched on where kit dev had them off; the reader adds a span as a call only to an empty list.
_SPANS_NEWLY_ON = "ALK_TOOL_SPANS_JOIN"
_CALLBACK_SPAN_ENVIRONMENT = {
    "HARNESS_TOOL_TRACE": "{{WORLD_DIR}}/agent-tool-calls.jsonl",
    "ALK_OBSERVE_FRAMEWORKS": "1",
    _SPANS_NEWLY_ON: "empty_list_only",
}


_NODE_TOOL_TRACE_ENVIRONMENT = {
    "HARNESS_TOOL_TRACE": "{{WORLD_DIR}}/agent-tool-calls.jsonl",
    "ALK_NODE_TOOL_TRACE": "1",
}


def _uses_source_tool_trace(processes: Sequence[Any]) -> bool:
    """Whether ALK traces the source's tools or its framework spans; LiveKit's own trace alone does not count."""
    return any(
        {"ALK_TOOL_TRACE_BINDINGS", "ALK_OBSERVE_FRAMEWORKS"}
        & set(getattr(process, "environment", None) or {})
        for process in processes
    )


def _node_control(processes: Sequence[Any], control_service: str) -> bool:
    """Whether the control process is a Node one (its build runs an admitted Node package manager
    install). The Python tool tracer and the in-process door never reach it, whatever language the
    contract names."""
    return any(
        isinstance(process, SourceProcess)
        and process.name == control_service
        and _node_install_step(process) is not None
        for process in processes
    )


def _binds_source_tools(processes: Sequence[Any]) -> bool:
    return any(
        "ALK_TOOL_TRACE_BINDINGS" in (getattr(process, "environment", None) or {})
        for process in processes
    )


def _python_required_command_tokens(
    selected_runtime: Any | None, process: Any
) -> list[str]:
    """Command tokens whose script paths must not be excluded by context_excludes."""
    if selected_runtime and selected_runtime.command:
        required = list(selected_runtime.command)
    elif "ALK_STREAMLIT_COMMAND" in process.environment:
        required = list(json.loads(process.environment["ALK_STREAMLIT_COMMAND"]))
    elif "ALK_SUBPROCESS_COMMAND" in process.environment:
        required = list(json.loads(process.environment["ALK_SUBPROCESS_COMMAND"]))
    elif "ALK_MCP_COMMAND" in process.environment:
        required = list(json.loads(process.environment["ALK_MCP_COMMAND"]))
    else:
        required = list(process.run_command)
    if required[:2] == ["sh", "-c"] and len(required) == 3:
        try:
            required = shlex.split(required[2])
        except ValueError:
            required = required[2].split()
    if "ALK_STREAMLIT_COMMAND" in process.environment:
        for token in json.loads(process.environment["ALK_STREAMLIT_COMMAND"]):
            if token not in required:
                required.append(token)
    if selected_runtime is not None:
        required.extend(selected_runtime.requirements_files)
    return required


def _package_process_sources(
    source: Path,
    staging: Path,
    plan: EnvironmentPlanV2,
    runtime: Runtime,
) -> EnvironmentPlanV2:
    from .generated_runtime import (
        _context_excludes,
        _copy_sanitized_context,
        _required_context_paths,
    )

    processes = []
    for process in plan.processes:
        if not isinstance(process, SourceProcess) or process.source_origin == "bundle":
            processes.append(process)
            continue
        component = (source / process.working_directory).resolve()
        if not component.is_relative_to(source.resolve()) or not component.is_dir():
            raise GeneratedRuntimeError(
                f"generated_runtime_component_invalid: {process.working_directory}"
            )
        selected_runtime = runtime if process.name == plan.control_service else None
        root_required: list[str] = []
        node_info = _node_install_step_info(process)
        node_lockfile = node_info[0] if node_info is not None else None
        node_install_folder = node_info[1] if node_info is not None else "."
        node_root = (component / node_install_folder).resolve()
        if not node_root.is_relative_to(component) or not node_root.is_dir():
            raise GeneratedRuntimeError("generated_runtime_context_component_mismatch")
        declared_component = (node_root / process.source_component).resolve()
        if not declared_component.is_relative_to(node_root):
            raise GeneratedRuntimeError("generated_runtime_context_component_mismatch")
        prefix = declared_component.relative_to(component)
        if node_lockfile is not None:
            # Node installs need the lockfile and manifest admission checked, plus the entry script
            # and preloads for node/tsx commands (also from a Dockerfile CMD, adapter, or workspace wrapper).
            command, folder = _unwrapped_start(process.run_command)
            if node_install_folder != ".":
                if folder != node_install_folder:
                    raise GeneratedRuntimeError(
                        "generated_runtime_context_component_mismatch"
                    )
                command, folder = _unwrapped_start(command)
            adapter_command = False
            if (
                command[:2] == ["python3", "-c"]
                and len(command) == 3
                and command[2] == _mcp_adapter_source()
                and "ALK_MCP_COMMAND" in process.environment
            ):
                command = json.loads(process.environment["ALK_MCP_COMMAND"])
                adapter_command = True
            elif (
                command[:2] == ["python3", "-c"]
                and len(command) == 3
                and command[2] == _subprocess_adapter_source()
                and "ALK_SUBPROCESS_COMMAND" in process.environment
            ):
                command = json.loads(process.environment["ALK_SUBPROCESS_COMMAND"])
                adapter_command = True
            elif (
                command[:2] == ["python3", "-c"]
                and len(command) == 3
                and command[2] == _streamlit_adapter_source()
                and "ALK_STREAMLIT_COMMAND" in process.environment
            ):
                command = json.loads(process.environment["ALK_STREAMLIT_COMMAND"])
                adapter_command = True
            if adapter_command and folder == ".":
                command, folder = _unwrapped_start(command)
            if folder != process.source_component:
                raise GeneratedRuntimeError(
                    "generated_runtime_context_component_mismatch"
                )
            if command[:2] == ["sh", "-c"] and len(command) == 3:
                command = shlex.split(
                    command[2]
                )  # a listen port rewritten by _consumable_source_process
            member_rel_path = declared_component.relative_to(node_root)
            member_depth = (
                0 if member_rel_path == Path(".") else len(member_rel_path.parts)
            )
            if _is_node_command(command):
                startup_files = _node_startup_files(declared_component, command)
            elif _is_admitted_node_run_command(command, member_depth=member_depth):
                startup_files = []
            else:
                raise GeneratedRuntimeError("generated_runtime_node_command_unparsed")
            node_prefix = node_root.relative_to(component)

            def _at_node_root(rel_name: str) -> str:
                return (node_prefix / rel_name).as_posix()

            required = ["package.json", *startup_files]
            root_required = list(
                dict.fromkeys(
                    [_at_node_root(node_lockfile), _at_node_root("package.json")]
                )
            )
            pnpm_ws_path = node_root / "pnpm-workspace.yaml"
            if pnpm_ws_path.exists():
                root_required.append(_at_node_root("pnpm-workspace.yaml"))
            for req_path in process.workspace_required_files:
                prefixed = _at_node_root(req_path)
                if prefixed not in root_required:
                    root_required.append(prefixed)
        else:
            required = _python_required_command_tokens(selected_runtime, process)
        exclusion_runtime = selected_runtime or Runtime()
        runtime_excludes = tuple(exclusion_runtime.context_excludes)

        def exists_from(root: Path, path: str) -> bool:
            matches = root.glob(path) if "*" in path else (root / path,)
            return any(match.exists() or match.is_symlink() for match in matches)

        if process.requirements_widened:
            # Prefer the declared subfolder for plain colliding names (e.g. `data` or `src`)
            # when the build root widened for requirements.txt; route glob patterns to both
            # levels when matched so `*.secret` / `**/*.secret` still filters the widened tree.
            # Existing uv/Node workspace layouts keep repository-root-first precedence below.
            component_excludes = tuple(
                path
                for path in runtime_excludes
                if exists_from(declared_component, path)
            )
            workspace_excludes = tuple(
                path
                for path in runtime_excludes
                if path not in component_excludes
                or ("*" in path and exists_from(component, path))
            )
        else:
            workspace_excludes = tuple(
                path for path in runtime_excludes if exists_from(component, path)
            )
            component_excludes = tuple(
                path for path in runtime_excludes if path not in workspace_excludes
            )
        workspace_runtime = exclusion_runtime.model_copy(
            update={"context_excludes": list(workspace_excludes)}
        )
        component_runtime = exclusion_runtime.model_copy(
            update={"context_excludes": list(component_excludes)}
        )
        workspace_required = [
            *root_required,
            *((prefix / path).as_posix() for path in map(Path, required)),
        ]
        if exclusion_runtime.source_subfolder:
            # The prefix is the run folder, not the folder the dependencies install from.
            workspace_required.append("requirements.txt")
        exclusions = _context_excludes(
            component,
            workspace_runtime,
            (prefix / "requirements.txt").as_posix(),
            workspace_required,
        )
        exclusions += tuple(
            (prefix / path).as_posix()
            for path in _context_excludes(
                declared_component,
                component_runtime,
                "requirements.txt",
                required,
            )
        )
        relative = Path("generated/source") / process.name
        context = staging / relative
        context.mkdir(parents=True)
        try:
            _copy_sanitized_context(
                component,
                context,
                exclusions,
                {
                    *_required_context_paths(
                        component,
                        (prefix / "requirements.txt").as_posix(),
                        workspace_required,
                    ),
                    *(
                        prefix / path
                        for path in _required_context_paths(
                            declared_component, "requirements.txt", required
                        )
                    ),
                },
            )
        except GeneratedRuntimeError as exc:
            raise GeneratedRuntimeError(
                f"{exc}; process={process.name}; component={process.working_directory}",
                reason=exc.reason,
            ) from exc
        processes.append(
            process.model_copy(
                update={
                    "source_origin": "bundle",
                    "working_directory": relative.as_posix(),
                }
            )
        )
    return replace(plan, processes=tuple(processes))


def _folder_key(folder: Path) -> str:
    try:
        body = json.loads((folder / "scenario.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return folder.name
    return (
        str(body.get("scenario_key") or body.get("name") or folder.name)
        if isinstance(body, dict)
        else folder.name
    )


def _copy_scenarios(
    authoring: Path,
    staging: Path,
    *,
    count: int,
    skip: frozenset[str] = frozenset(),
    sealed: Path | None = None,
) -> None:
    """Copy the authoring scenarios into `staging`. A folder whose key is in `skip` keeps the copy
    already sealed in `sealed` (its last good version), or is left out when it was never sealed."""
    source = authoring / "scenarios"
    if not source.is_dir():
        raise BundleAuthorError(f"scenario_artifacts_missing: {source}")
    target = staging / "scenarios"
    target.mkdir()
    folders = sorted(path for path in source.iterdir() if path.is_dir())
    if len(folders) < count:
        raise BundleAuthorError(
            f"scenario_artifacts_insufficient: requested {count}, found {len(folders)}"
        )
    held = (
        {
            _folder_key(path): path
            for path in (sealed / "scenarios").iterdir()
            if path.is_dir()
        }
        if skip and sealed is not None and (sealed / "scenarios").is_dir()
        else {}
    )
    # A held copy never takes a folder name a case being written now uses; it is left out instead.
    written = {path.name for path in folders[:count] if _folder_key(path) not in skip}
    for source_folder in folders[:count]:
        key = _folder_key(source_folder)
        if key in skip:
            if key in held and held[key].name not in written:
                shutil.copytree(
                    held[key],
                    target / held[key].name,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
                )
            continue
        shutil.copytree(
            source_folder,
            target / source_folder.name,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
        )
    for folder in sorted(path for path in target.iterdir() if path.is_dir()):
        document = folder / "scenario.json"
        if not document.is_file():
            continue
        body = json.loads(document.read_text(encoding="utf-8"))
        body["scenario_key"] = str(
            body.get("scenario_key") or body.get("name") or folder.name
        )
        body["scenario_id"] = str(body.get("scenario_id") or "")
        from .folder import (
            ScenarioCredentialRefused,
            clean_scenario_document,
            refuse_rewriting_replayed_text,
        )

        try:
            refuse_rewriting_replayed_text(body, folder.name)
        except ScenarioCredentialRefused as refused:
            raise SealedScenarioRefused(str(refused)) from None
        document.write_text(
            json.dumps(clean_scenario_document(body), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )


def _copy_sub_goal_catalogue(authoring: Path, staging: Path) -> list[str]:
    """Put the sub-goal catalogue beside the scenarios that name its entries.

    Scenarios reference sub-goals by name only, so without the catalogue a description, a judged
    sub-goal's claim and `deterministic_names` all come back empty, each silently. A warning
    rather than an error, since failing the run is worse than the degraded reporting.
    """
    catalogue = authoring / CATALOGUE
    if not catalogue.is_file():
        logger.warning(
            "no %s in %s: sub-goals will reach the platform without their descriptions or claims",
            CATALOGUE,
            authoring,
        )
        return []
    shutil.copy2(catalogue, staging / CATALOGUE)
    return [CATALOGUE]


def _copy_chat_authoring(
    authoring: Path, staging: Path, *, include_simulator: bool = True
) -> list[str]:
    """Adopt the frozen target/tool contract needed by response-carried HTTP tools.

    These are authoring outputs, not repository inference performed by the hosted consumer. The
    producer validates and seals them exactly like scenario code. Voice bundles legitimately have
    none; HTTP chat bundles require a contract at pre-dial time and fail there with a typed error.
    """
    adopted: list[str] = []
    contract = authoring / "contract.json"
    if contract.is_file():
        shutil.copy2(contract, staging / "contract.json")
        adopted.append("contract.json")
    handlers = authoring / "handlers"
    if handlers.is_dir():
        shutil.copytree(
            handlers,
            staging / "handlers",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
        )
        adopted.append("handlers/")
    prompt = authoring / "simulator_prompt.md"
    if include_simulator and prompt.is_file():
        shutil.copy2(prompt, staging / "simulator_prompt.md")
        adopted.append("simulator_prompt.md")
    return adopted


def _compile_source_tool_handlers(contract: dict[str, Any], staging: Path) -> list[str]:
    """Seal bindings for caller-executed tools that live in the submitted source.

    HTTP/chat agents can return a tool request for the harness caller to execute.  Contract
    discovery already records the repository's real import/construct entrypoint; hosted bundle
    authoring must carry that binding into the guest just as local world authoring does.  This
    compiles only recorded source entrypoints and never supplies a replacement implementation.
    Explicit authoring handlers win, which preserves bindings that needed custom invocation code.
    """
    raw_entries = contract.get("tool_entrypoints")
    if not isinstance(raw_entries, list):
        return []
    handlers = staging / "handlers"
    written: list[str] = []
    for raw in raw_entries:
        if not isinstance(raw, dict):
            continue
        try:
            entry = ToolEntry.model_validate(raw)
        except ValueError as exc:
            raise BundleAuthorError(f"contract_tool_entry_invalid: {exc}") from exc
        if entry.mode not in {"import", "construct"}:
            continue
        if not entry.module or not entry.callable:
            raise BundleAuthorError(
                f"contract_tool_entry_incomplete: {entry.tool}: "
                f"{entry.mode} requires module and callable"
            )
        # Provider/framework tool names are display names, not Python identifiers (CrewAI,
        # for example, permits spaces). The handler is loaded by exact filename, not imported
        # as a module. Reject path/control characters while preserving that exact display name.
        if not re.fullmatch(
            r"[A-Za-z0-9_][A-Za-z0-9_. -]{0,127}", entry.tool
        ) or entry.tool in {".", ".."}:
            raise BundleAuthorError(f"contract_tool_name_unsafe: {entry.tool!r}")
        handlers.mkdir(parents=True, exist_ok=True)
        destination = handlers / f"{entry.tool}.py"
        if destination.exists():
            continue
        destination.write_text(
            _binding(
                module=entry.module,
                called=entry.callable,
                style="method" if entry.mode == "construct" else "function",
                first_arg=entry.first_arg,
                factory=entry.factory,
            ),
            encoding="utf-8",
        )
        written.append(f"handlers/{entry.tool}.py")
    return written


def _environment_tools(contract: dict[str, Any]) -> list[str]:
    return sorted(
        {
            str(tool.get("name") or "").strip()
            for tool in contract.get("tools", [])
            if isinstance(tool, dict) and str(tool.get("name") or "").strip()
        }
    )


def _observed_by_frameworks(processes: Sequence[Any]) -> bool:
    """Whether a process already records its tool calls: it runs the framework span observer
    (the command route's), or carries the LiveKit tool-trace hook (``FI_WORKER_HEALTH_PORT``,
    which only a LiveKit worker is given)."""
    return any(
        {"ALK_OBSERVE_FRAMEWORKS", "FI_WORKER_HEALTH_PORT"}
        & set(getattr(process, "environment", None) or {})
        # Where spans were switched on with the callback rule they add no call to a list another
        # source started, so the tracer keeps watching what it watched before.
        and _SPANS_NEWLY_ON not in (getattr(process, "environment", None) or {})
        for process in processes
    )


def _source_tool_trace_bindings(
    contract: dict[str, Any], *, watch_unreachable: bool = True
) -> list[dict[str, str]]:
    bindings = []
    for raw in contract.get("tool_entrypoints", []):
        if not isinstance(raw, dict):
            continue
        try:
            entry = ToolEntry.model_validate(raw)
        except ValueError as exc:
            raise BundleAuthorError(f"contract_tool_entry_invalid: {exc}") from exc
        # An `unreachable` entry that says where the function is is watched, not called: no
        # handler is compiled for it, and a name that never runs records nothing. (The command
        # route binds `import` and `construct` only: its framework observer already sees these
        # calls, and a second binding there could record one call twice.)
        modes = {"import", "unreachable"} if watch_unreachable else {"import"}
        if entry.mode in modes and entry.module and entry.callable:
            binding = {
                "name": entry.tool,
                "module": entry.module,
                "callable": entry.callable,
            }
            if entry.mode == "unreachable":
                # Nothing checks an `unreachable` entry, so the tracer matches the whole
                # callable: two methods called `_run` are two tools, and a function that calls
                # a same-named method is one call.
                binding["qualname"] = entry.callable
            bindings.append(binding)
    return bindings


def _with_door_bindings(
    processes: list[Any] | tuple[Any, ...],
    *,
    control_service: str,
    tool_entrypoints: list[dict[str, Any]] | None,
    language: str,
) -> list[Any]:
    """A resealed plan's door kept in step with the contract: the agent's bound tools and the door's read tools. A
    plan with no world door is returned as it is."""
    if not any(
        getattr(process, "name", None) == WORLD_DOOR_PROCESS for process in processes
    ):
        return list(processes)
    bound = in_process_door_bindings(tool_entrypoints, language)
    read_tools = declared_read_tools(tool_entrypoints)
    updated = []
    for process in processes:
        if isinstance(process, SourceProcess) and process.name == control_service:
            environment = {
                key: value
                for key, value in process.environment.items()
                if key != "ALK_WORLD_DOOR_BINDINGS"
            }
            if bound:
                environment["ALK_WORLD_DOOR_BINDINGS"] = json.dumps(
                    bound, sort_keys=True
                )
            run = run_bound_script_as_module(
                process.run_command, bound, process.environment
            )
            process = process.model_copy(
                update={"environment": environment, "run_command": run}
            )
        elif isinstance(process, SourceProcess) and process.name == WORLD_DOOR_PROCESS:
            environment = {
                key: value
                for key, value in process.environment.items()
                if key != "READ_ACTIONS"
            }
            if read_tools:
                environment["READ_ACTIONS"] = ",".join(read_tools)
            process = process.model_copy(update={"environment": environment})
        updated.append(process)
    return updated


def _with_source_tool_trace(
    processes: list[Any] | tuple[Any, ...],
    *,
    control_service: str,
    bindings: list[dict[str, str]],
) -> tuple[Any, ...]:
    updated = []
    for process in processes:
        if not isinstance(process, SourceProcess) or process.name != control_service:
            updated.append(process)
            continue
        environment = {
            key: value
            for key, value in process.environment.items()
            if key not in {"HARNESS_TOOL_TRACE", "ALK_TOOL_TRACE_BINDINGS"}
        }
        if bindings:
            environment["ALK_TOOL_TRACE_BINDINGS"] = json.dumps(bindings)
        if bindings or {"ALK_OBSERVE_FRAMEWORKS", "ALK_NODE_TOOL_TRACE"} & environment.keys():
            environment["HARNESS_TOOL_TRACE"] = "{{WORLD_DIR}}/agent-tool-calls.jsonl"
        updated.append(process.model_copy(update={"environment": environment}))
    return tuple(updated)


def _prune_bytecode_artifacts(root: Path) -> None:
    """Remove non-symlink `__pycache__` directories and generated/handler `.pyc`/`.pyo` files.

    Symlinks (and `__pycache__` directories containing symlinks) are preserved so
    symlink enforcement in `_files()` and `preflight_bundle()` remains fail-closed.
    Standalone `.pyc`/`.pyo` files outside `__pycache__`, `generated/`, and `handlers/`
    are left intact so repositories shipping compiled bytecode modules are not stripped.
    """
    for path in sorted(root.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        if path.is_symlink() or not path.exists():
            continue
        rel_parts = path.relative_to(root).parts
        if path.is_file() and path.suffix in (".pyc", ".pyo"):
            if (
                "__pycache__" in rel_parts
                or (rel_parts and rel_parts[0] in ("generated", "handlers"))
            ):
                path.unlink()
        elif path.is_dir() and path.name == "__pycache__":
            if not any(child.is_symlink() for child in path.rglob("*")):
                shutil.rmtree(path)


def _files(root: Path) -> list[BundleFileV2]:
    _prune_bytecode_artifacts(root)
    records: list[BundleFileV2] = []
    for path in sorted(root.rglob("*")):
        if path.is_dir() or path == root / BUNDLE_V2_MANIFEST:
            continue
        if path.is_symlink():
            raise BundleAuthorError(
                f"bundle_symlink_forbidden: {path.relative_to(root)}"
            )
        relative = path.relative_to(root)
        if any(part in _IGNORED_ARTIFACT_PARTS for part in relative.parts):
            continue
        content = path.read_bytes()
        records.append(
            BundleFileV2(
                path=relative.as_posix(),
                sha256=hashlib.sha256(content).hexdigest(),
                size=len(content),
            )
        )
    return records


def author_bundle_v2(
    *,
    source: str | Path,
    job: HarnessJob,
    authoring: str | Path,
    output: str | Path,
    include_scenarios: bool = True,
    reviewed_scenarios_only: bool = False,
) -> EnvironmentBundleV2:
    with use_input_policy(
        active_input_policy()
        or InputPolicy.from_job(job, authoring=Path(authoring).resolve())
    ):
        return _author_bundle_v2_impl(
            source=source,
            job=job,
            authoring=authoring,
            output=output,
            include_scenarios=include_scenarios,
            reviewed_scenarios_only=reviewed_scenarios_only,
        )


def _author_bundle_v2_impl(
    *,
    source: str | Path,
    job: HarnessJob,
    authoring: str | Path,
    output: str | Path,
    include_scenarios: bool = True,
    reviewed_scenarios_only: bool = False,
) -> EnvironmentBundleV2:
    source_root = Path(source).resolve()
    authoring_root = Path(authoring).resolve()
    output_root = Path(output).resolve()
    output_root.parent.mkdir(parents=True, exist_ok=True)
    reviewed_source = load_review_pin(authoring_root)
    if reviewed_scenarios_only and (reviewed_source is None or not include_scenarios):
        raise BundleAuthorError("reviewed_scenarios_only_requires_source_pin")
    if (
        include_scenarios
        and reviewed_source is None
        and job.metadata.get("generic_harness_v1") is True
    ):
        certified = _reuse_certified_bundle(
            source=source_root,
            job=job,
            authoring=authoring_root,
            output=output_root,
        )
        if certified is not None:
            return certified
    contract_modality: str | None = None
    contract_interface_kind: str | None = None
    contract_body: dict[str, Any] = {}
    runtime: dict[str, Any] = {}
    subfolder = job.source.subfolder
    agent_root = run_folder = source_root
    contract_path = authoring_root / "contract.json"
    if contract_path.is_file():
        try:
            contract_body = json.loads(contract_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise BundleAuthorError(
                f"contract_invalid: cannot read {contract_path}: {exc}"
            ) from exc
        if not isinstance(contract_body, dict):
            raise BundleAuthorError("contract_invalid: contract.json must be an object")
        contract_modality = str(contract_body.get("modality") or "").strip().lower()
        runtime = contract_body.get("runtime")
        runtime = runtime if isinstance(runtime, dict) else {}
        if subfolder:
            runtime, agent_root, run_folder = _agent_scope(
                source_root, subfolder, runtime
            )
            contract_body = {**contract_body, "runtime": runtime}
        interface = runtime.get("interface") if isinstance(runtime, dict) else None
        if contract_modality == "chat" and _langgraph_command_cannot_run(
            source_root, run_folder, runtime
        ):
            # The reading wrote `langgraph dev`, and nothing installs the CLI: serve the graph
            # as `langgraph.json` declares it, as with no command. A native run needs a command
            # (`runtime_native_command_missing`), so it becomes `auto`.
            runtime = {
                **runtime,
                "command": [],
                **(
                    {"execution": "auto"}
                    if runtime.get("execution") == "native"
                    else {}
                ),
                "interface": {
                    "kind": "callable",
                    "protocol": "fi.alk",
                    "path": "",
                    "health_path": "",
                    "include_tools": False,
                },
            }
            contract_body = {**contract_body, "runtime": runtime}
            interface = runtime["interface"]
        graph = (
            _callable_graph_without_callback(
                source_root,
                run_folder,
                runtime,
                input_policy=active_input_policy()
                or InputPolicy.from_job(job, authoring=authoring_root),
            )
            if contract_modality == "chat"
            else None
        )
        if graph is not None:
            # A callable interface with a command and no `agent_callback` can't run as written:
            # serve the graph `langgraph.json` declares, as with no command. A native run needs
            # a command (`runtime_native_command_missing`), so it becomes `auto`.
            logger.info(
                "runtime.command %.200s replaced: callable interface has no agent_callback; "
                "serving langgraph.json graph %s",
                runtime.get("command"),
                graph,
            )
            runtime = {
                **runtime,
                "command": [],
                **({"execution": "auto"} if runtime.get("execution") == "native" else {}),
                "interface": {
                    "kind": "callable",
                    "protocol": "fi.alk",
                    "path": "",
                    "health_path": "",
                    "include_tools": False,
                },
            }
            contract_body = {**contract_body, "runtime": runtime}
            interface = runtime["interface"]
        if isinstance(interface, dict):
            contract_interface_kind = str(interface.get("kind") or "").strip().lower()
            native_runtime = server_runtime(source_root, runtime)
            if (
                contract_modality == "chat"
                and native_runtime is not None
                and contract_interface_kind in {"", "http"}
            ):
                # A source-owned framework server's API is deterministic; do not retain stale
                # model-authored request shapes (an OpenAI chat route for ``langgraph dev``).
                # Preserve only explicit selector/failure-rule overrides on the matching path.
                native_interface = dict(native_runtime["interface"])
                if (
                    interface.get("protocol") == "json_template"
                    and interface.get("path") == native_interface.get("path")
                ):
                    if (
                        isinstance(interface.get("response_path"), str)
                        and interface["response_path"].strip()
                    ):
                        native_interface["response_path"] = interface["response_path"]
                    if (
                        isinstance(interface.get("refusal_path"), str)
                        and interface["refusal_path"].strip()
                    ):
                        native_interface["refusal_path"] = interface["refusal_path"]
                    if interface.get("failure_rule") is not None:
                        native_interface["failure_rule"] = interface["failure_rule"]
                runtime = {**native_runtime, "interface": native_interface}
                contract_body = {**contract_body, "runtime": runtime}
                contract_interface_kind = "http"
        elif (
            contract_modality == "chat"
            and _discover_callback_entrypoint(
                run_folder,
                input_policy=active_input_policy()
                or InputPolicy.from_job(job, authoring=authoring_root),
            )
            is not None
        ):
            # The callback is a deterministic source property.  Do not let a stochastic
            # authoring omission make the compiled adapter unreachable at call time: the
            # environment plan already discovers and exposes this same callback, so seal the
            # matching interface into the bundle's contract as part of compilation.
            runtime = dict(runtime) if isinstance(runtime, dict) else {}
            runtime["interface"] = {
                "kind": "callable",
                "protocol": "fi.alk",
                "path": "",
                "health_path": "",
                "include_tools": True,
            }
            contract_body = {**contract_body, "runtime": runtime}
            contract_interface_kind = "callable"
        elif (
            contract_modality == "chat"
            and not isinstance(interface, dict)
            and not runtime.get("command")
            and _langgraph_entrypoint(run_folder) is not None
        ):
            runtime = dict(runtime)
            runtime["interface"] = {
                "kind": "callable",
                "protocol": "fi.alk",
                "path": "",
                "health_path": "",
                "include_tools": False,
            }
            contract_body = {**contract_body, "runtime": runtime}
            contract_interface_kind = "callable"
        elif (
            contract_modality == "chat"
            and not isinstance(interface, dict)
            and runtime.get("command")
        ):
            native_runtime = server_runtime(source_root, runtime)
            if native_runtime is not None:
                # A framework's own HTTP server runs as it is, with its API described: inside the subprocess bridge
                # both would bind the same port.
                runtime = native_runtime
                contract_interface_kind = "http"
            elif _is_streamlit_command(runtime.get("command") or []):
                runtime = {
                    **runtime,
                    "interface": {
                        "kind": "command",
                        "protocol": "fi.alk",
                        "path": "",
                        "health_path": "",
                        "include_tools": False,
                    },
                }
                contract_interface_kind = "command"
            else:
                raise BundleAuthorError(
                    "generated_runtime_entrypoint_ambiguous: runtime.command requires an "
                    "explicit chat interface. Inspect the source and declare its native "
                    "chat transport, or kind=command if the command accepts a chat request "
                    "(via stdin, ALK_USER_MESSAGE, or a {{user_message}} argv placeholder) "
                    "or launches a Streamlit chat app (`streamlit run <script>.py`). A "
                    "terminal REPL cannot serve a hosted chat; use the framework's web or "
                    "API server command instead.",
                    reason=FailureReason(
                        code=ReasonCode.GENERATED_RUNTIME_ENTRYPOINT_AMBIGUOUS,
                        owner=RepairOwner.SOURCE,
                    ),
                )
            contract_body = {**contract_body, "runtime": runtime}
        if (
            contract_modality == "chat"
            and contract_interface_kind == "callable"
            and isinstance(runtime, dict)
        ):
            raw_lang = str(runtime.get("language") or "").strip().lower()
            raw_cmd = [str(item) for item in (runtime.get("command") or [])]
            if _is_node(raw_lang, raw_cmd):
                raise BundleAuthorError(NODE_CALLABLE_REFUSAL)
        if (
            contract_modality == "chat"
            and contract_interface_kind == "callable"
            and runtime.get("command")
            and not str(
                (interface.get("entrypoint") if isinstance(interface, dict) else "")
                or ""
            ).strip()
            and _discover_callback_entrypoint(
                run_folder,
                input_policy=active_input_policy()
                or InputPolicy.from_job(job, authoring=authoring_root),
            )
            is None
        ):
            raise BundleAuthorError(
                "generated_runtime_entrypoint_ambiguous: callable interface requires a "
                "source-exported module-level agent_callback (or interface.entrypoint); "
                "runtime.command alone does not establish a one-shot chat interface. "
                "For a graph that a langgraph.json declares (exactly one graph), keep "
                "kind=callable, leave runtime.command empty and set execution to auto. "
                "Otherwise inspect the source and declare its native chat transport, or "
                "kind=command "
                "if the command accepts a chat request (stdin / {{user_message}} argv "
                "placeholder) or launches `streamlit run <script>.py`.",
                reason=FailureReason(
                    code=ReasonCode.GENERATED_RUNTIME_ENTRYPOINT_AMBIGUOUS,
                    owner=RepairOwner.SOURCE,
                ),
            )
    from .compose_integration import enabled as compose_enabled, compile_bundle

    if compose_enabled():
        composed = compile_bundle(
            source=source_root,
            job=job,
            authoring=authoring_root,
            output=output_root,
            contract=contract_body,
            include_scenarios=include_scenarios,
        )
        if composed is not None:
            return composed
    if job.public_material_admissions or job.public_test_fixture_admissions:
        raise BundleAuthorError("public_material_admission_requires_native_compose")
    plan = resolve_environment_plan(
        source_root,
        job,
        scenario_build=reviewed_scenarios_only,
        contract_modality=contract_modality,
        contract_interface_kind=contract_interface_kind,
        contract_runtime=(runtime if isinstance(runtime, dict) else None),
        contract_model=contract_body.get("model"),
        runtime_dependencies=contract_body.get("runtime_dependencies"),
        tool_entrypoints=contract_body.get("tool_entrypoints"),
        dependencies=contract_body.get("dependencies"),
        data_store=contract_body.get("data_store"),
        environment_needs=contract_body.get("environment_needs"),
    )
    from . import install_ladder, observe

    plan = install_ladder.promote(plan, authoring_root)
    plan = observe.promote(plan, authoring_root)
    node_control = _node_control(plan.processes, plan.control_service or "")
    trace_bindings = (
        _source_tool_trace_bindings(
            contract_body, watch_unreachable=not _observed_by_frameworks(plan.processes)
        )
        if contract_modality == "chat" and not node_control
        else []
    )
    if trace_bindings and not _binds_source_tools(plan.processes):
        plan = replace(
            plan,
            processes=_with_source_tool_trace(
                plan.processes,
                control_service=plan.control_service or "",
                bindings=trace_bindings,
            ),
        )
    agent_language = (
        "node"
        if node_control
        else str(
            (runtime if isinstance(runtime, dict) else {}).get("language") or "python"
        )
    )
    plan = with_in_process_door(
        plan,
        contract_body.get("tool_entrypoints"),
        agent_language,
        environment_needs=contract_body.get("environment_needs") or (),
    )
    plan = with_in_process_workers(plan, contract_body)
    plan = with_stdio_mcp(
        plan,
        source_root,
        contract_body,
        language=agent_language,
        authoring=authoring_root,
    )
    if contract_body:
        # Only a plan with the door has anything to mark: the source is not read for a build without one.
        has_door = any(process.name == WORLD_DOOR_PROCESS for process in plan.processes)
        factory_tools = factory_unreached_tools(contract_body, source_root) if has_door else []
        contract_body = with_door_unreached(
            contract_body,
            door_unreached_tools(
                plan.processes,
                plan.control_service or "",
                contract_body.get("tool_entrypoints"),
                str(
                    (runtime if isinstance(runtime, dict) else {}).get("language")
                    or "python"
                ),
                factory=factory_tools,
            ),
        )
    provided_environment = {
        str(name).upper()
        for name in (job.metadata.get("environment_value_names", []) or [])
    }
    provided_environment.update(_declared_runtime_environment(agent_root))
    for process in plan.processes:
        provided_environment.update(
            str(name).upper() for name in (getattr(process, "environment", None) or {})
        )
    credential_manifest = discover_credentials(
        source_root,
        secret_refs=job.agent.secret_refs,
        provided_environment=provided_environment,
        # What ships: each process's working directory, as with no folder (a uv workspace member
        # ships from the workspace root, with the shared code it imports), and with a folder its
        # install root too. agent_subfolder still says which keys are the agent's own.
        scan_paths={
            *(
                str(getattr(process, "working_directory", ".") or ".")
                for process in plan.processes
                if isinstance(process, SourceProcess)
            ),
            *(
                (
                    _runtime_component(source_root, subfolder)
                    .relative_to(source_root)
                    .as_posix(),
                )
                if subfolder
                else ()
            ),
        },
        # Match preflight: a template documents possible integrations, not every
        # credential needed by the selected generic-runtime path.
        template_secrets_required=job.metadata.get("generic_harness_v1") is not True,
        agent_subfolder=subfolder or None,
        agent_compose_file=str(runtime.get("compose_file") or "") or None,
    )
    output_root.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(
        tempfile.mkdtemp(prefix=f".{output_root.name}.", dir=output_root.parent)
    )
    try:
        plan = _package_process_sources(
            source_root,
            temporary,
            plan,
            Runtime.model_validate(runtime or {}),
        )
        plan = _with_worker_channels(plan, contract_body)
        (temporary / "credentials.json").write_text(
            credential_manifest.model_dump_json(indent=2) + "\n", encoding="utf-8"
        )
        adopted_catalogue = []
        if include_scenarios:
            _copy_scenarios(authoring_root, temporary, count=job.scenario_count)
            adopted_catalogue = _copy_sub_goal_catalogue(authoring_root, temporary)
            if (authoring_root / ACTORS_FILE).is_file():
                shutil.copy2(authoring_root / ACTORS_FILE, temporary / ACTORS_FILE)
                adopted_catalogue.append(ACTORS_FILE)
            # Only with actors or attached files that carry a role, so a bundle with neither seals exactly as before.
            # The rules name the evaluator-only files, which the platform keeps from the agent and every actor, and
            # whether attached seed records can reach the agent's tools.
            if (authoring_root / ACTORS_FILE).is_file() or knowledge_roles(
                authoring_root
            ):
                write_actor_rules(
                    temporary, config=job.agent.config, roles_root=authoring_root
                )
                adopted_catalogue.append(ACTOR_RULES_FILE)
        adopted_chat_files = _copy_chat_authoring(
            authoring_root, temporary, include_simulator=include_scenarios
        )
        if reviewed_source is not None:
            (temporary / PIN_FILE).write_text(
                json.dumps(reviewed_source, sort_keys=True, separators=(",", ":"))
                + "\n",
                encoding="utf-8",
            )
            adopted_chat_files.append(PIN_FILE)
        if "contract.json" in adopted_chat_files and contract_body:
            (temporary / "contract.json").write_text(
                json.dumps(
                    _tools_behind_the_proxy(plan, contract_body),
                    indent=2,
                    sort_keys=True,
                )
                + "\n",
                encoding="utf-8",
            )
        from .releases import (
            REPLAY as RELEASE_REPLAY_DIR,
            SITE_ROUTES as RELEASE_SITE_ROUTES_FILE,
            TOOL_SERVER_DIRECTORY,
            TOOLS as RELEASE_TOOLS_FILE,
            WORLD_MCP,
            ToolDefinition,
            _copy_replay_assets,
            _copy_site_assets,
            load_site_manifest,
            site_runtime,
        )

        def _stage_tool_server(site_server_dir: Path, *, copy_site: bool) -> None:
            site_server_dir.mkdir(parents=True, exist_ok=True)
            if copy_site:
                _copy_site_assets(authoring_root, site_server_dir)
                if (authoring_root / RELEASE_REPLAY_DIR).exists() or (
                    authoring_root / RELEASE_REPLAY_DIR
                ).is_symlink():
                    _copy_replay_assets(authoring_root, site_server_dir)
                if (authoring_root / RELEASE_SITE_ROUTES_FILE).is_file():
                    shutil.copyfile(
                        authoring_root / RELEASE_SITE_ROUTES_FILE,
                        site_server_dir / RELEASE_SITE_ROUTES_FILE,
                    )
            handlers_dest = site_server_dir / "handlers"
            handlers_src = authoring_root / "world" / "handlers"
            if not handlers_src.is_dir():
                handlers_src = authoring_root / "handlers"
            if handlers_src.is_dir():
                shutil.copytree(
                    handlers_src,
                    handlers_dest,
                    dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
                )
            else:
                handlers_dest.mkdir(parents=True, exist_ok=True)
            tools_src = authoring_root / RELEASE_TOOLS_FILE
            if tools_src.is_file():
                shutil.copyfile(tools_src, site_server_dir / RELEASE_TOOLS_FILE)
            else:
                handler_files = {
                    p.stem for p in handlers_dest.glob("*.py") if p.is_file()
                }
                raw_tools = contract_body.get("tools") or []
                tool_defs: list[dict[str, Any]] = []
                seen_names: set[str] = set()
                for t in raw_tools:
                    if not isinstance(t, dict):
                        continue
                    tname = str(t.get("name") or "").strip()
                    if not tname or tname not in handler_files:
                        continue
                    seen_names.add(tname)
                    tool_defs.append(
                        ToolDefinition(
                            name=tname,
                            description=str(t.get("description") or "").strip() or tname,
                            mutates_state=bool(t.get("mutates_state", True)),
                            parameters={
                                "type": "object",
                                "properties": {
                                    str(a): {"type": "string"}
                                    for a in (t.get("args") or [])
                                },
                            },
                        ).model_dump(mode="json", exclude_none=True)
                    )
                for hname in sorted(handler_files - seen_names):
                    tool_defs.append(
                        ToolDefinition(
                            name=hname,
                            description=hname,
                            mutates_state=True,
                            parameters={"type": "object", "properties": {}},
                        ).model_dump(mode="json", exclude_none=True)
                    )
                (site_server_dir / RELEASE_TOOLS_FILE).write_text(
                    json.dumps(tool_defs, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8",
                )

        authoring_site = load_site_manifest(authoring_root)
        surface_needs = [
            str(one).strip()
            for one in (contract_body.get("environment_needs") or [])
            if str(one).strip()
        ]
        site_rt = None
        if authoring_site is not None or surface_needs:
            authoring_world_digest = _compute_authoring_world_digest(authoring_root)
            site_rt = site_runtime(
                authoring_site,
                interpreter=sys.executable,
                needs_reader=False,
                release_digest=authoring_world_digest,
                surface_needs=surface_needs,
            )
            if authoring_site is not None:
                _stage_tool_server(temporary / TOOL_SERVER_DIRECTORY, copy_site=True)
            if (
                site_rt.workspaces
                and "contract.json" in adopted_chat_files
                and contract_body
            ):
                updated_contract = _tools_behind_the_proxy(plan, contract_body)
                rt_section = dict(updated_contract.get("runtime") or {})
                ws_section = dict(rt_section.get("workspaces") or {})
                for ws_name, ws_path in site_rt.workspaces.items():
                    ws_section.setdefault(ws_name, ws_path)
                rt_section["workspaces"] = ws_section
                updated_contract["runtime"] = rt_section
                (temporary / "contract.json").write_text(
                    json.dumps(updated_contract, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8",
                )
        adopted_chat_files.extend(
            _compile_source_tool_handlers(contract_body, temporary)
        )
        if any(process.name == WORLD_MCP for process in plan.processes) and not (
            temporary / TOOL_SERVER_DIRECTORY / RELEASE_TOOLS_FILE
        ).is_file():
            _stage_tool_server(temporary / TOOL_SERVER_DIRECTORY, copy_site=False)
        if any(process.name == "tool-proxy" for process in plan.processes):
            _seal_tool_proxy(temporary / "generated" / "tool-proxy", contract_body)
        (temporary / DOOR_FILE).write_text(
            json.dumps(door_outcome(plan, contract_body), sort_keys=True) + "\n",
            encoding="utf-8",
        )
        if include_scenarios:
            # After the door's seals: each scenario's sealed hold reads them.
            write_worker_limits(temporary)
        if any(process.name == WORLD_DOOR_PROCESS for process in plan.processes):
            generated = temporary / "generated" / WORLD_DOOR_PROCESS
            generated.mkdir(parents=True)
            shutil.copy2(
                Path(__file__).with_name("in_process_door.py"), generated / "server.py"
            )
            # The door's rules, and the trial faults the tool proxy reads, beside it.
            shutil.copy2(
                Path(__file__).with_name("world_door.py"), generated / "world_door.py"
            )
            shutil.copy2(
                Path(__file__).with_name("tool_trace_proxy.py"),
                generated / "tool_trace_proxy.py",
            )
        if any(process.name == "mcp-toolbox" for process in plan.processes):
            toolbox = _mcp_toolbox_definition(agent_root)
            if toolbox is None:
                raise BundleAuthorError("mcp_toolbox_definition_missing")
            _, definition = toolbox
            generated = temporary / "generated" / "mcp-toolbox"
            generated.mkdir(parents=True)
            shutil.copy2(
                Path(__file__).with_name("mcp_toolbox_adapter.py"),
                generated / "server.py",
            )
            (generated / "toolbox.json").write_text(
                json.dumps(definition, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
        seed_dir = temporary / "seed"
        seed_dir.mkdir()
        prefix = (
            "CREATE TABLE IF NOT EXISTS public.harness_seed_sentinel (id text PRIMARY KEY);\n"
            "INSERT INTO public.harness_seed_sentinel(id) VALUES ('ready') ON CONFLICT DO NOTHING;\n"
            + _action_log_seed(authoring_root)
            + (
                REPLAY_WORLD_SEED_PREFIX
                if (authoring_root / "replay").is_dir()
                and not (authoring_root / "replay").is_symlink()
                else ""
            )
        )
        suffix = (
            "".join(
                langgraph_checkpoint_ddl(schema)
                for schema in ("public", *plan.langgraph_checkpoint_schemas)
            )
            if plan.langgraph_postgres_checkpointer
            else ""
        )
        required_roles: tuple[str, ...] = ()
        if not _store_is_sqlite_only(_store_kind(contract_body)):
            role_discovery = discover_agent_postgres_roles(agent_root)
            if role_discovery.unseedable:
                details = "; ".join(
                    f"{role} (in {rel}): {reason}"
                    for role, rel, reason in role_discovery.unseedable
                )
                raise BundleAuthorError(
                    f"agent_postgres_role_unseedable: cannot seed PostgreSQL role(s) referenced by SET ROLE: {details}"
                )
            required_roles = role_discovery.roles
        generic_pipeline = job.metadata.get("generic_harness_v1") is True
        if generic_pipeline:
            migrations, seed_files, adopted_seed = _generic_postgres_seed_artifacts(
                authoring_root,
                temporary,
                source=source_root,
                contract=contract_body,
                prefix=prefix,
                suffix=suffix,
                allow_harness_owned_schema=(
                    job.agent.mode
                    in {
                        ProviderExecutionMode.CONNECT_ONLY,
                        ProviderExecutionMode.ENVIRONMENT_BACKED,
                        ProviderExecutionMode.PROVIDER_IMPORT,
                    }
                ),
                job=job,
                required_roles=required_roles,
            )
        else:
            seed_path = seed_dir / "world.sql"
            schema, adopted_seed = _adopted_seed_sql(
                authoring_root,
                source=source_root,
                contract=contract_body,
                job=job,
            )
            role_ddl = ""
            if required_roles:
                created_in_schema = sql_created_roles(schema)
                missing_roles = tuple(
                    role for role in required_roles if role not in created_in_schema
                )
                if missing_roles:
                    if not schema.strip():
                        raise BundleAuthorError(
                            "agent_postgres_role_unseedable: agent switches to PostgreSQL role(s) "
                            + ", ".join(missing_roles)
                            + " with SET ROLE, but no schema DDL was found to seed grants against"
                        )
                    role_ddl = agent_postgres_roles_ddl(missing_roles)
            seed_path.write_text(prefix + schema + suffix + role_ddl, encoding="utf-8")
            migrations = ["seed/world.sql"]
            seed_files = []
        store = StoreEntry(
            capability="world_db",
            migrations=migrations,
            seed_files=seed_files,
            baseline=StoreBaseline(
                strategy=BaselineStrategy.TEMPLATE_DATABASE,
                inputs_digest=compute_inputs_digest(
                    temporary,
                    migrations,
                    seed_files,
                    engine=ManagedEngine.POSTGRES,
                    version="16",
                ),
            ),
            sentinel=Sentinel(query=SEED_SENTINEL_QUERY, expected="ready"),
        )
        provider_manifest: ProviderRepositoryManifest | None = None
        provider_import: ProviderImportSpec | None = None
        if job.agent.mode is ProviderExecutionMode.ENVIRONMENT_BACKED:
            provider_manifest = load_provider_manifest(
                source_root,
                str(job.agent.config.get("lifecycle_manifest") or "alk.yaml"),
            )
            declared = set(provider_manifest.provider.required_secrets)
            supplied = set(job.agent.secret_refs)
            missing = sorted(declared - supplied)
            if missing:
                raise BundleAuthorError(
                    "provider_lifecycle_secrets_missing: " + ", ".join(missing),
                    missing_inputs=missing,
                    reason_code="provider_lifecycle_secrets_missing",
                )
        elif job.agent.mode is ProviderExecutionMode.PROVIDER_IMPORT:
            connector = job.agent.connector.strip().lower()
            provider = "retell" if connector == "retell_chat" else connector
            secret_name = "VAPI_API_KEY" if provider == "vapi" else "RETELL_API_KEY"
            if secret_name not in job.agent.secret_refs:
                raise BundleAuthorError(
                    f"provider_import_secret_missing: {secret_name}",
                    missing_inputs=(secret_name,),
                    reason_code="provider_import_secret_missing",
                )
            configured_capability = str(
                job.agent.config.get("public_capability") or ""
            ).strip()
            http_capabilities = sorted(
                name
                for name, capability in plan.capabilities.items()
                if capability.protocol.value == "http"
            )
            if configured_capability:
                if configured_capability not in http_capabilities:
                    raise BundleAuthorError(
                        "provider_import_public_capability_invalid: "
                        f"{configured_capability!r} is not an HTTP capability"
                    )
                public_capability = configured_capability
            elif len(http_capabilities) == 1:
                public_capability = http_capabilities[0]
            else:
                raise BundleAuthorError(
                    "provider_import_public_capability_ambiguous: configure public_capability; "
                    f"found {http_capabilities}"
                )
            target_key = "assistant_id" if provider == "vapi" else "agent_id"
            provider_import = ProviderImportSpec(
                type=provider,
                source_target_id=str(job.agent.config[target_key]),
                public_capability=public_capability,
                environment_tools=_environment_tools(contract_body),
                event_path=str(
                    job.agent.config.get("event_path") or "/provider/events"
                ),
                tool_path=str(job.agent.config.get("tool_path") or "/provider/tools"),
                api_base_url=str(job.agent.config.get("provider_api_base_url") or "")
                or None,
                target_modality="chat" if connector == "retell_chat" else "voice",
            )

        bundle_processes = [
            *plan.processes,
            *(site_rt.processes if site_rt is not None else ()),
        ]
        bundle_capabilities = {
            **plan.capabilities,
            **(site_rt.capabilities if site_rt is not None else {}),
        }
        bundle_readiness = [
            *plan.readiness,
            *(site_rt.readiness if site_rt is not None else ()),
        ]
        manifest = EnvironmentBundleV2(
            schema_version=BUNDLE_V2_SCHEMA_VERSION,
            digest="sha256:" + "0" * 64,
            name=str(job.metadata.get("name") or source_root.name),
            runtime=BundleRuntimeV2(
                kind=RuntimeKindV2.SCENARIOS_ONLY
                if plan.target_runtime_unavailable
                else RuntimeKindV2.PROCESS,
                control_service=plan.control_service,
                evidence_seam=None
                if plan.target_runtime_unavailable
                else EvidenceSeam.TOOL_TRACE,
            ),
            processes=bundle_processes,
            seed=Seed(stores=[store]),
            capabilities=bundle_capabilities,
            readiness=bundle_readiness,
            files=_files(temporary),
            provenance=BundleProvenanceV2(
                public_material_admissions=[],
                public_test_fixture_admissions=[],
                **_source_provenance(job),
                source_digest=source_fingerprint(source_root),
                generator="fi.alk.harness.bundle_author_v2",
                generator_version="2",
                adopted_files=(["scenarios/"] if include_scenarios else [])
                + adopted_catalogue
                + adopted_seed
                + adopted_chat_files
                + [
                    p.working_directory + "/"
                    for p in plan.processes
                    if isinstance(p, SourceProcess)
                    and p.working_directory.startswith("generated/source/")
                ],
                generated_files=["manifest.json"]
                + (
                    [*migrations, *seed_files]
                    if generic_pipeline
                    else ["seed/world.sql"]
                ),
            ),
            metadata={
                "packaging": plan.packaging,
                **(
                    {"target_runtime_unavailable": plan.target_runtime_unavailable}
                    if plan.target_runtime_unavailable
                    else {}
                ),
                **(site_rt.metadata if site_rt is not None else {}),
                **(
                    {"surface_workspaces": dict(site_rt.workspaces)}
                    if site_rt is not None and site_rt.workspaces
                    else {}
                ),
                "environment_plan_version": "2",
                # A build's seal, told apart from a chat's reseal, which stamps the tree it sealed from instead.
                "sealed_from": BUILD_SEAL,
                # Its migration makes every harness table with every column: the build requires each of them.
                HARNESS_TABLES_KEY: HARNESS_TABLES_COMPLETE,
                **(
                    {"source_tool_trace_version": _SOURCE_TOOL_TRACE_VERSION}
                    if _uses_source_tool_trace(plan.processes)
                    else {}
                ),
                **server_app(source_root, contract_body),
                **({"generic_harness": "v1"} if generic_pipeline else {}),
                **(
                    {"deferred_agent_settings": list(plan.deferred_agent_settings)}
                    if plan.deferred_agent_settings
                    else {}
                ),
                **(
                    {
                        "deferred_agent_model": {
                            "setting": plan.deferred_agent_model[0],
                            "provider": plan.deferred_agent_model[1],
                        }
                    }
                    if plan.deferred_agent_settings and plan.deferred_agent_model
                    else {}
                ),
                **(
                    {"reviewed_source": reviewed_source}
                    if reviewed_source is not None
                    else {}
                ),
                **(
                    {
                        "provider_connect_only": {
                            "connector": job.agent.connector.strip().lower()
                        }
                    }
                    if job.agent.mode is ProviderExecutionMode.CONNECT_ONLY
                    and job.source.kind is SourceKind.PROVIDER
                    else {}
                ),
                **(
                    {
                        "provider_lifecycle": provider_manifest.provider.model_dump(
                            mode="json"
                        )
                    }
                    if provider_manifest is not None
                    else {}
                ),
                **(
                    {"provider_import": provider_import.model_dump(mode="json")}
                    if provider_import is not None
                    else {}
                ),
                "environment_plan_hash": hashlib.sha256(
                    json.dumps(
                        {
                            "packaging": plan.packaging,
                            "control_service": plan.control_service,
                            "processes": [
                                item.model_dump(mode="json") for item in plan.processes
                            ],
                            "capabilities": {
                                key: value.model_dump(mode="json")
                                for key, value in plan.capabilities.items()
                            },
                        },
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode()
                ).hexdigest(),
            },
        )
        manifest = manifest.model_copy(update={"digest": seal_bundle_v2(manifest)})
        (temporary / BUNDLE_V2_MANIFEST).write_text(
            json.dumps(manifest.model_dump(mode="json"), indent=2, sort_keys=True)
            + "\n",
            encoding="utf-8",
        )
        loaded = load_bundle_v2(temporary)
        preflight_bundle(
            temporary,
            loaded,
            for_authoring=reviewed_scenarios_only,
            parallelism=job.runtime.parallelism,
            secret_refs={
                alias: reference.purpose
                for alias, reference in job.agent.secret_refs.items()
            },
        )
        if output_root.exists():
            backup = output_root.with_name(output_root.name + ".previous")
            if backup.exists():
                shutil.rmtree(backup)
            output_root.rename(backup)
            temporary.rename(output_root)
            shutil.rmtree(backup)
        else:
            temporary.rename(output_root)
        # The certificate binds to the sealed bundle digest, so it must remain a control-plane
        # sidecar rather than becoming a manifest-listed file (which would create a digest cycle).
        # Production compilation receives this file in the frozen authoring archive and places it
        # beside /work/bundle for the hosted entrypoint's mandatory pre-call gate.
        certificate = authoring_root / "runtime-validation.json"
        if generic_pipeline and certificate.is_file() and not certificate.is_symlink():
            shutil.copy2(certificate, output_root.parent / "runtime-validation.json")
        return loaded
    except Exception:
        shutil.rmtree(temporary, ignore_errors=True)
        raise


def scenario_seal_problems(authoring: str | Path) -> dict[str, str]:
    """Each scenario folder a run could not load, by key, with the first line of why. Loaded one
    folder at a time, the way a run loads them, so one broken case does not hide the rest."""
    root = Path(authoring)
    folders = (
        sorted(path for path in (root / "scenarios").iterdir() if path.is_dir())
        if (root / "scenarios").is_dir()
        else []
    )
    if not folders:
        return {}
    settled_in_code = deterministic_names(root)
    declared_tools = declared_tool_names(root)
    problems: dict[str, str] = {}
    for folder in folders:
        try:
            load_one(
                folder,
                settled_in_code=settled_in_code,
                declared_tools=declared_tools,
                defer_execution=True,
            )
        except Exception as exc:  # noqa: BLE001 - every reason a run would refuse this folder
            problems[_folder_key(folder)] = (
                str(exc).strip().splitlines() or [type(exc).__name__]
            )[0][:300]
    return problems



def _manifest_schema_version(manifest_file: Path) -> str | None:
    """Return ``schema_version`` from a bundle manifest, or ``None`` if unreadable."""
    try:
        raw = json.loads(manifest_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    version = raw.get("schema_version")
    return version if isinstance(version, str) else None


def reseal_scenarios(
    authoring: str | Path,
    *,
    skip: Iterable[str] = (),
    reviewed_source_pin: dict[str, str | None] | None = None,
) -> str | None:
    """Carry an edited scenario set into the sealed bundle and seal it again.

    Runs replay the bundle, never the authoring folders, so a scenario added or rewritten after
    the build would otherwise be unknown to every Run. Only the scenario-owned files move; the
    runtime, seed and processes stay exactly what was built and validated. A generic harness's
    certificate binds the bundle digest, so it is reissued for the new set with the edit recorded
    as a limitation: those scenarios were proved against the authoring world, not the runtime.
    Returns the new digest, or None when there is no sealed bundle to update. A scenario whose key
    is in `skip` keeps its last sealed version (or stays out if it was never sealed).
    """
    skip = frozenset(skip)
    authoring_root = Path(authoring)
    bundle = authoring_root / "environment-bundle"
    manifest_file = bundle / BUNDLE_V2_MANIFEST
    if not manifest_file.is_file():
        return None
    is_v1 = _manifest_schema_version(manifest_file) == BUNDLE_SCHEMA_VERSION
    if is_v1:
        from .bundle import load_bundle, seal_bundle

        manifest: Any = load_bundle(bundle, verify=False)
    else:
        manifest = load_bundle_v2(bundle)
    reviewed_source = load_review_pin(authoring_root)
    if reviewed_source_pin is None and reviewed_source != (manifest.metadata or {}).get(
        "reviewed_source"
    ):
        raise BundleAuthorError(
            "source_snapshot_changed: the approved source pin changed"
        )
    scenarios_dir = authoring_root / "scenarios"
    count = (
        sum(1 for path in scenarios_dir.iterdir() if path.is_dir())
        if scenarios_dir.is_dir()
        else 0
    )
    staging = Path(tempfile.mkdtemp(prefix=".environment-bundle.", dir=authoring_root))
    world_changed = False
    try:
        shutil.rmtree(staging)
        shutil.copytree(
            bundle,
            staging,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
        )
        (staging / BUNDLE_V2_MANIFEST).unlink()
        shutil.rmtree(staging / "scenarios", ignore_errors=True)
        _copy_scenarios(authoring_root, staging, count=count, skip=skip, sealed=bundle)
        if (authoring_root / CATALOGUE).is_file():
            shutil.copy2(authoring_root / CATALOGUE, staging / CATALOGUE)
        if reviewed_source_pin is not None:
            (staging / PIN_FILE).write_text(
                json.dumps(
                    reviewed_source_pin, sort_keys=True, separators=(",", ":")
                ),
                encoding="utf-8",
            )
        if is_v1:
            metadata = dict(manifest.metadata or {})
            if reviewed_source_pin is not None:
                metadata["reviewed_source"] = reviewed_source_pin
            resealed: Any = seal_bundle(
                staging, manifest.model_copy(update={"metadata": metadata})
            )
            load_bundle(staging, verify=True)
        else:
            compiled, processes, metadata = _carry_contract(
                authoring_root, staging, manifest
            )
            seed = _reseeded(manifest, authoring_root, staging)
            world_changed = seed is not manifest.seed
            metadata = {
                key: value
                for key, value in metadata.items()
                # Runtime holds describe the prior setup, seed and checks, not this reseal.
                if key not in {"sealed_from", "contract_compiled", SCENARIO_INVARIANT_FAILURES}
            }
            if reviewed_source_pin is not None:
                metadata["reviewed_source"] = reviewed_source_pin
            if compiled and _carries_world(authoring_root, staging):
                # Unstamped, the platform never replays this bundle for an edit.
                metadata["sealed_from"] = sealed_from(authoring_root)
                contract = authoring_root / "contract.json"
                if contract.is_file():
                    # Tells the platform this reseal compiled what the contract derives.
                    metadata["contract_compiled"] = hashlib.sha256(
                        contract.read_bytes()
                    ).hexdigest()
            resealed = manifest.model_copy(
                update={
                    "files": _files(staging),
                    "seed": seed,
                    "metadata": metadata,
                    "processes": processes,
                }
            )
            resealed = resealed.model_copy(update={"digest": seal_bundle_v2(resealed)})
            (staging / BUNDLE_V2_MANIFEST).write_text(
                json.dumps(resealed.model_dump(mode="json"), indent=2, sort_keys=True)
                + "\n",
                encoding="utf-8",
            )
            load_bundle_v2(staging)
        previous = bundle.with_name(bundle.name + ".previous")
        shutil.rmtree(previous, ignore_errors=True)
        from .authoring_entrypoint import RL_SERVE_FILE

        bundle.rename(previous)
        staging.rename(bundle)
        (authoring_root / RL_SERVE_FILE).unlink(missing_ok=True)
        shutil.rmtree(previous)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    if not is_v1 and (resealed.metadata or {}).get("generic_harness") == "v1":
        _recertify_scenarios(
            authoring_root,
            bundle_digest=resealed.digest,
            count=count,
            world_changed=world_changed,
        )
    return resealed.digest


def _built_from(contract: dict[str, Any]) -> tuple[Any, ...]:
    """What a build derives from a contract other than its tools' handlers."""
    runtime = Runtime.model_validate(contract.get("runtime") or {})
    store = contract.get("data_store")
    tools = contract.get("tools")
    return (
        str(contract.get("modality") or "").strip().lower(),
        runtime.model_dump(mode="json", exclude={"interface"}),
        DataStore.model_validate(store).model_dump(mode="json")
        if isinstance(store, dict)
        else store,
        contract.get("data_schema") or None,
        isinstance(tools, list) and not tools,
        contract.get("runtime_dependencies") or None,
    )


# What an older build sealed as the interface of a command it bridged.
_COMMAND_BRIDGE_INTERFACE = {
    "kind": "callable",
    "protocol": "fi.alk",
    "path": "",
    "health_path": "",
    "include_tools": False,
}


def _interface(contract: dict[str, Any]) -> Any:
    return Runtime.model_validate(contract.get("runtime") or {}).model_dump(
        mode="json"
    )["interface"]


def _interface_edited(authored: dict[str, Any], sealed: dict[str, Any]) -> bool:
    """Whether the authored contract names an interface the build did not seal: one only
    a build applies. A build replaces an omitted one."""
    named = (authored.get("runtime") or {}).get("interface")
    return isinstance(named, dict) and _interface(authored) != _interface(sealed)


def _built_by_older_alk(
    sealed: dict[str, Any], processes: list[Any], metadata: dict[str, Any]
) -> bool:
    """Whether an older build compiled this bundle: one that bridged a ``callable`` command,
    traced tool callables, or kept a written HTTP interface for ``adk web``, none of which a
    build does now."""
    environments = [
        getattr(process, "environment", None) or {} for process in processes
    ]
    bridged = _interface({"runtime": {"interface": _COMMAND_BRIDGE_INTERFACE}})
    return (
        (
            any("ALK_TOOL_TRACE_BINDINGS" in env for env in environments)
            and metadata.get("source_tool_trace_version") != _SOURCE_TOOL_TRACE_VERSION
        )
        or (
            _interface(sealed) == bridged
            and any("ALK_SUBPROCESS_COMMAND" in env for env in environments)
        )
        or server_interface_rewritten(sealed, metadata)
    )


def _carry_contract(
    authoring: Path, staging: Path, manifest: EnvironmentBundleV2
) -> tuple[bool, list[Any], dict[str, Any]]:
    """Carry an edited contract.json into the staged bundle with what a build compiles from
    it: the runtime interface the build sealed, the tool handlers and a provider import's
    tools. Returns whether the bundle now runs the contract, with the manifest's processes
    and metadata to seal. An edit to anything else a build derives from the contract, or
    any edit to a bundle an older build compiled, is carried as written and left for a build.
    """
    processes, metadata = list(manifest.processes), dict(manifest.metadata)
    authored_path, sealed_path = authoring / "contract.json", staging / "contract.json"
    if not authored_path.is_file() or not sealed_path.is_file():
        # A contract added after a build reaches the bundle only through a build.
        return not authored_path.is_file(), processes, metadata
    try:
        authored = json.loads(authored_path.read_text(encoding="utf-8"))
        sealed = json.loads(sealed_path.read_text(encoding="utf-8"))
        compiles = (
            # A contract an earlier reseal copied is not what the bundle was built from.
            not metadata.get("contract_copied")
            and isinstance(authored, dict)
            and isinstance(sealed, dict)
            and _built_from(authored) == _built_from(sealed)
            and not _interface_edited(authored, sealed)
            and not _built_by_older_alk(sealed, processes, metadata)
        )
    except ValueError:
        compiles = False
    if not compiles:
        shutil.copy2(authored_path, sealed_path)
        # Until a build, whose metadata drops this, no reseal stamps the bundle again.
        metadata["contract_copied"] = True
        return False, processes, metadata
    # The build may choose the runtime's interface from the source; a reseal keeps its choice.
    body = authored
    built = (sealed.get("runtime") or {}).get("interface")
    if built is not None and _interface(authored) != _interface(sealed):
        body = {
            **authored,
            "runtime": {**(authored.get("runtime") or {}), "interface": built},
        }
    runtime = body.get("runtime") if isinstance(body.get("runtime"), dict) else {}
    language = str(runtime.get("language") or "python")
    control_service = manifest.runtime.control_service or ""
    door_bound = _with_door_bindings(
        processes,
        control_service=control_service,
        tool_entrypoints=body.get("tool_entrypoints"),
        language=language,
    )
    body = with_door_unreached(
        body,
        door_unreached_tools(
            door_bound,
            control_service,
            body.get("tool_entrypoints"),
            language,
            factory=_carried_factory_unreached(sealed, body.get("tool_entrypoints")),
        ),
    )
    sealed_path.write_text(
        json.dumps(body, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    if body == sealed:
        return True, processes, metadata
    # As a build makes them: the authoring handlers, then one for each source tool entry.
    shutil.rmtree(staging / "handlers", ignore_errors=True)
    if (authoring / "handlers").is_dir():
        shutil.copytree(
            authoring / "handlers",
            staging / "handlers",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
        )
    _compile_source_tool_handlers(body, staging)
    if isinstance(metadata.get("provider_import"), dict):
        metadata["provider_import"] = {
            **metadata["provider_import"],
            "environment_tools": _environment_tools(body),
        }
    runtime = body.get("runtime") or {}
    interface = runtime.get("interface") or {}
    traced_command = (
        isinstance(interface, dict)
        and str(interface.get("kind") or "").strip().lower() == "command"
        and _binds_source_tools(processes)
    )
    node_control = _node_control(processes, manifest.runtime.control_service or "")
    if str(body.get("modality") or "").strip().lower() == "chat" and not traced_command:
        bindings = (
            []
            if node_control
            else _source_tool_trace_bindings(
                body, watch_unreachable=not _observed_by_frameworks(processes)
            )
        )
        processes = list(
            _with_source_tool_trace(
                processes,
                control_service=manifest.runtime.control_service or "",
                bindings=bindings,
            )
        )
        if bindings:
            metadata["source_tool_trace_version"] = _SOURCE_TOOL_TRACE_VERSION
        else:
            metadata.pop("source_tool_trace_version", None)
    processes = _with_door_bindings(
        processes,
        control_service=manifest.runtime.control_service or "",
        tool_entrypoints=body.get("tool_entrypoints"),
        language="node"
        if node_control
        else str(
            (runtime if isinstance(runtime, dict) else {}).get("language") or "python"
        ),
    )
    return True, processes, metadata


# What a reseal carries from the authoring folders into the bundle.
RESEAL_INPUTS = ("contract.json", CATALOGUE, "world.sqlite", PIN_FILE)


# What a build stamps as `sealed_from`; a reseal stamps the digest of the tree it sealed from.
BUILD_SEAL = "build"


def sealed_from(authoring: Path) -> str:
    """A digest of the authoring files a reseal carries, as the platform reads them from a
    checkpoint of the same folder, so it can tell which content a bundle was sealed from."""
    from .hosted_conversation import _canonical_digest

    held: dict[str, str] = {}
    for path in [
        *(authoring / "scenarios").rglob("*"),
        *(authoring / n for n in RESEAL_INPUTS),
    ]:
        relative = path.relative_to(authoring)
        if path.is_symlink() or not path.is_file():
            continue
        if any(
            part in {"__pycache__", "outbound-spool", "telemetry"}
            for part in relative.parts
        ):
            continue
        held[relative.as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return _canonical_digest(held)


def _carries_world(authoring: Path, staging: Path) -> bool:
    """Whether a reseal can carry the authoring world.sqlite into this bundle's seed."""
    seed = staging / "seed"
    return (
        not (authoring / "world.sqlite").is_file()
        or (seed / "world.sqlite").is_file()
        or (
            (seed / "world-ir.json").is_file()
            and (seed / "source-model.json").is_file()
        )
    )


def _reseeded(manifest: EnvironmentBundleV2, authoring: Path, staging: Path) -> Seed:
    """The seed with a changed authoring world carried in, or the sealed seed unchanged.

    The authoring SQLite file is the world the chat changes. It reaches the runtime database
    either as the sealed SQLite seed itself or through the World IR imported from it.
    """
    changed = _carried_world(authoring, staging)
    if not changed:
        return manifest.seed
    engines = {
        process.name: process
        for process in manifest.processes
        if isinstance(process, ManagedProcess)
    }
    stores = []
    for store in manifest.seed.stores:
        if not changed.intersection(store.seed_files):
            stores.append(store)
            continue
        managed = engines.get("world-db") or next(iter(engines.values()), None)
        digest = compute_inputs_digest(
            staging,
            store.migrations,
            store.seed_files,
            engine=managed.engine if managed is not None else ManagedEngine.POSTGRES,
            version=managed.version if managed is not None else "16",
        )
        stores.append(
            store.model_copy(
                update={
                    "baseline": store.baseline.model_copy(
                        update={"inputs_digest": digest}
                    )
                }
            )
        )
    return manifest.seed.model_copy(update={"stores": stores})


def _imports_to(world: Path, source_model: Path, ir: Path) -> bool:
    """Whether a SQLite world imports, under a source model, exactly to a World IR."""
    from .source_model import SourceModel
    from .world_import.sqlite import import_sqlite_world

    try:
        source = SourceModel.model_validate_json(
            source_model.read_text(encoding="utf-8")
        )
        with closing(sqlite3.connect(f"file:{world}?mode=ro", uri=True)) as connection:
            imported = import_sqlite_world(connection, source, validate=False).world
        held = json.loads(ir.read_text(encoding="utf-8"))
    except (OSError, ValueError, sqlite3.Error):
        return False
    return imported.model_dump(mode="json") == held


def world_ir_is_imported(authoring: Path) -> bool:
    """Whether the canonical World IR is exactly what authoring world.sqlite imports to.

    world.sqlite is what world edits write and what an environment is known by; any
    other IR, or one beside a world.sqlite that does not import, seeds another world.
    """
    root = authoring / "generic-harness"
    return _imports_to(
        authoring / "world.sqlite", root / "source-model.json", root / "world-ir.json"
    )


def _carried_world(authoring: Path, staging: Path) -> set[str]:
    """Write a changed authoring world into the staged seed; the seed files it changed."""
    world = authoring / "world.sqlite"
    if not world.is_file():
        return set()
    sealed = staging / "seed" / "world.sqlite"
    if sealed.is_file():
        if world.read_bytes() == sealed.read_bytes():
            return set()
        shutil.copy2(world, sealed)
        return {"seed/world.sqlite"}
    ir = staging / "seed" / "world-ir.json"
    source = staging / "seed" / "source-model.json"
    if not ir.is_file() or not source.is_file():
        return set()
    from .source_model import SourceModel
    from .world_import.sqlite import import_sqlite_world

    with closing(sqlite3.connect(f"file:{world}?mode=ro", uri=True)) as connection:
        imported = import_sqlite_world(
            connection,
            SourceModel.model_validate_json(source.read_text(encoding="utf-8")),
            validate=False,
        ).world.model_dump(mode="json")
    if imported == json.loads(ir.read_text(encoding="utf-8")):
        return set()
    body = json.dumps(imported, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
    ir.write_text(body, encoding="utf-8")
    canonical = authoring / "generic-harness" / "world-ir.json"
    if canonical.is_file():
        canonical.write_text(body, encoding="utf-8")
    return {"seed/world-ir.json"}


def _recertify_scenarios(
    authoring: Path, *, bundle_digest: str, count: int, world_changed: bool = False
) -> None:
    from .authoring_runtime_validation import _artifact_digest
    from .certification import GenericHarnessArtifactStore, HarnessCertification

    path = authoring / "runtime-validation.json"
    if not path.is_file():
        return
    held = HarnessCertification.model_validate_json(path.read_text(encoding="utf-8"))
    update = {"scenario_set_hash": _artifact_digest(authoring / "scenarios")}
    artifacts = GenericHarnessArtifactStore(authoring / "generic-harness")
    if world_changed and (artifacts.root / "world-ir.json").is_file():
        # A world edit rewrote the canonical IR along with the seed.
        update["world_ir_hash"] = artifacts.read_world_ir().fingerprint
    note = (
        "scenarios changed after runtime validation were proved against the authoring world, "
        "not the runtime"
    )
    certificate = HarnessCertification.create(
        status=held.status,
        source=held.source,
        authoring=held.authoring.model_copy(update=update),
        compiler=held.compiler.model_copy(update={"bundle_digest": bundle_digest}),
        runtime=held.runtime,
        checks=held.checks.model_copy(
            update={"scenario_setup_ready": f"{count}/{count}"}
        ),
        repairs=held.repairs,
        diagnostics=held.diagnostics,
        limitations=(
            *held.limitations,
            note,
            *(
                (
                    "world data changed after runtime validation was carried into the seed; the "
                    "affected scenarios were re-proved against the authoring world",
                )
                if world_changed
                else ()
            ),
        ),
    )
    path.write_text(certificate.model_dump_json(indent=2) + "\n", encoding="utf-8")
    store = authoring / "generic-harness"
    if store.is_dir():
        GenericHarnessArtifactStore(store).write_certification(certificate)
        frozen = store / _CERTIFIED_BUNDLE_DIRECTORY
        if frozen.is_dir():
            shutil.rmtree(frozen)
            shutil.copytree(
                authoring / "environment-bundle",
                frozen,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
            )


def _load_job(path: Path) -> HarnessJob:
    return HarnessJob.model_validate_json(path.read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="alk-bundle-author-v2")
    parser.add_argument("--job", type=Path, required=True)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--authoring", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--reviewed-scenarios-only", action="store_true")
    args = parser.parse_args(argv)
    from .grounding import publish_source_root

    # A `file:` source may cite the agent's own source: every proof this process runs reads it from here.
    publish_source_root(args.source)
    job = _load_job(args.job)
    if refuse_unusable_folder(
        args.source.resolve(),
        job.source.subfolder,
        args.authoring.resolve(),
        saved_runtime(args.authoring),
    ):
        return EXIT_REFUSED
    try:
        author_bundle_v2(
            source=args.source,
            job=job,
            authoring=args.authoring,
            output=args.output,
            reviewed_scenarios_only=args.reviewed_scenarios_only,
        )
    except (BundleAuthorError, GeneratedRuntimeError) as exc:
        if isinstance(exc, BundleAuthorError):
            from .input_needed import (
                EXIT_NEEDS_INPUT,
                missing_inputs_from_exception,
                write_input_needed,
            )

            input_request = missing_inputs_from_exception(
                exc,
                failed_stage="validating_environment",
                resume_stage="checks",
            )
            if input_request is not None:
                write_input_needed(input_request, args.authoring.resolve())
                print(
                    f"input_needed: {input_request.summary}",
                    file=sys.stderr,
                    flush=True,
                )
                return EXIT_NEEDS_INPUT
        from .failure_file import write_failure_file
        from .job import FailureDomain, HarnessFailure, HarnessStage
        from .outbound import redact_outbound_text

        raw_message = redact_outbound_text(str(exc)).strip() or type(exc).__name__
        head = raw_message.split(":", 1)[0].strip()
        code = (
            head
            if head and len(head) <= 64 and re.fullmatch(r"[a-z][a-z0-9_]*", head)
            else "bundle_author_failed"
        )
        failure = HarnessFailure(
            domain=FailureDomain.AGENT,
            stage=HarnessStage.GENERATING_ENVIRONMENT,
            code=code,
            message=raw_message[:2000],
            retryable=False,
        )
        write_failure_file(failure, args.authoring.resolve())
        print(f"{failure.code}: {failure.message}", file=sys.stderr, flush=True)
        return EXIT_REFUSED
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())


# A table as a schema names it: bare or quoted, with an optional bare or quoted schema.
_SQL_TABLE = (
    r'(?:(?P<schema>"[A-Za-z_]\w*"|[A-Za-z_]\w*)\s*\.\s*)?"?(?P<table>[A-Za-z_]\w*)"?'
)
# Where a column's type ends in its definition: at its first default or constraint.
_COLUMN_TYPE_END = re.compile(
    r"\s(?:DEFAULT|NOT|NULL|PRIMARY|REFERENCES|CHECK|UNIQUE|CONSTRAINT|COLLATE|GENERATED)\b",
    re.IGNORECASE,
)
# Table-level clauses that sit among the column definitions.
_NOT_COLUMNS = ("PRIMARY", "FOREIGN", "UNIQUE", "CHECK", "CONSTRAINT")


def _sql_code(text: str) -> str:
    """``text`` without its comments, and with each string literal emptied to ``''``, so a
    quote, comma, parenthesis or ``--`` inside a default never reads as SQL."""
    out: list[str] = []
    at = 0
    while at < len(text):
        if text[at] == "'":
            end = at + 1
            while end < len(text) and not (
                text[end] == "'" and text[end + 1 : end + 2] != "'"
            ):
                end += 2 if text[end : end + 2] == "''" else 1
            out.append("''")
            at = end + 1
        elif text.startswith("--", at):
            end = text.find("\n", at)
            at = len(text) if end < 0 else end
        elif text.startswith("/*", at):
            end = text.find("*/", at + 2)
            out.append(" ")
            at = len(text) if end < 0 else end + 2
        else:
            out.append(text[at])
            at += 1
    return "".join(out)


def _column_kind(definition: str) -> str | None:
    """What a column definition declares, as the gates read it: ``boolean``, an array
    with its element type such as ``int[]`` or ``uuid[]`` (``text[]`` when it names
    none), ``jsonb`` or ``json``. Read off the type alone, never its default or
    constraints, so ``jsonb DEFAULT '[]'`` is JSON and ``jsonb[]`` and ``boolean[]`` are
    arrays."""
    kind = (
        _COLUMN_TYPE_END.split(" " + definition.strip(), maxsplit=1)[0].strip().upper()
    )
    if "[" in kind or kind.startswith("ARRAY") or kind.endswith(" ARRAY"):
        element = re.split(r"\[|\bARRAY\b", kind, maxsplit=1)[0]
        return " ".join(element.lower().split() or ["text"]) + "[]"
    if kind.startswith("BOOL"):
        return "boolean"
    if kind.startswith("JSONB"):
        return "jsonb"
    if kind.startswith("JSON"):
        return "json"
    return None


def _schema_column_types(sql_blocks: Sequence[str]) -> dict[tuple[str, str], str]:
    """Apply public-table column declarations in schema file and statement order."""
    declared: dict[tuple[str, str], str | None] = {}
    created: set[str] = set()
    column = r'"?(?P<column>[A-Za-z_]\w*)"?\s+'
    for sql_text in sql_blocks:
        for statement in _sql_code(sql_text).split(";"):
            found = re.search(
                rf"(?:\b(?P<create>CREATE)\s+TABLE\s+(?P<conditional>IF\s+NOT\s+EXISTS\s+)?|"
                rf"\bALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?){_SQL_TABLE}(?=\s|\()",
                statement,
                re.IGNORECASE,
            )
            if not found:
                continue
            schema = found["schema"]
            if schema and schema != '"public"' and schema.lower() != "public":
                continue
            body = statement[found.end() :].strip()
            table = found["table"].lower()
            if found["create"]:
                if found["conditional"] and table in created:
                    continue
                created.add(table)
                if not body.startswith("("):
                    continue
                depth, at = 1, 1
                while at < len(body) and depth:
                    depth += (body[at] == "(") - (body[at] == ")")
                    at += 1
                body = body[1 : at - 1]
            for part in re.split(r",(?![^()]*\))", body):
                definition = part.strip()
                if found["create"]:
                    pattern = column + r"(?P<type>.+)"
                elif re.match(r"DROP\b", definition, re.I):
                    drop = re.fullmatch(
                        r'DROP\s+(?:COLUMN\s+)?(?:IF\s+EXISTS\s+)?"?([A-Za-z_]\w*)"?'
                        r"(?:\s+(?:CASCADE|RESTRICT))?",
                        definition,
                        re.I,
                    )
                    if drop:
                        declared.pop((table, drop[1].lower()), None)
                    continue
                elif re.match(r"ALTER\b", definition, re.I):
                    pattern = (
                        r"ALTER\s+(?:COLUMN\s+)?"
                        + column
                        + r"(?:SET\s+DATA\s+)?TYPE\s+(?P<type>.+)"
                    )
                else:
                    pattern = (
                        r"ADD\s+(?:COLUMN\s+)?(?P<conditional>IF\s+NOT\s+EXISTS\s+)?"
                        + column
                        + r"(?P<type>.+)"
                    )
                match = re.match(pattern, definition, re.IGNORECASE | re.DOTALL)
                if not match or match["column"].upper() in _NOT_COLUMNS:
                    continue
                key = table, match["column"].lower()
                if match.groupdict().get("conditional") and key in declared:
                    continue
                definition = re.split(
                    r"\s+USING\b", match["type"], maxsplit=1, flags=re.I
                )[0]
                declared[key] = _column_kind(definition)
    return {key: kind for key, kind in declared.items() if kind is not None}


def declared_json_columns(
    source: Path | str | None, *, contract: dict[str, Any] | None = None
) -> set[tuple[str, str]]:
    """The ``(table, column)`` pairs the agent's own schema declares JSON or JSONB.

    These are the types the validation seed imports against (``inspect_postgres`` on the same
    schema), known here before any database exists, so a world can be checked where it is
    written. Empty when the source exposes no parseable SQL, Alembic migration, or documented
    README schema, for example when its tables exist only in ORM model classes.
    """
    if not source:
        return set()
    try:
        artifacts = _source_schema_artifacts(Path(source), contract=contract)
        declared = _schema_column_types([artifact.sql for artifact in artifacts])
    except (OSError, ValueError, BundleAuthorError):
        # A missing or unreadable schema is reported where the bundle is compiled.
        return set()
    return {key for key, kind in declared.items() if kind in ("json", "jsonb")}


# PostgreSQL's catalogue names for the types a schema may spell another way.
_CATALOGUE_TYPE_NAMES = {
    "smallint": "int2",
    "int": "int4",
    "integer": "int4",
    "bigint": "int8",
    "real": "float4",
    "float": "float8",
    "double precision": "float8",
    "boolean": "bool",
    "character varying": "varchar",
    "character": "bpchar",
    "timestamp without time zone": "timestamp",
    "timestamp with time zone": "timestamptz",
}


def _array_element(kind: str) -> LogicalType:
    """The element type of an array ``kind`` such as ``int[]``, as ``inspect_postgres``
    reads it off the running database: a type it has no scalar for, such as an enum, is
    text."""
    element = re.sub(r"\([^)]*\)", "", kind.removesuffix("[]"))
    element = " ".join(element.strip('" ').split())
    return (
        _logical_scalar(_CATALOGUE_TYPE_NAMES.get(element, element))
        or LogicalType.STRING
    )


def declared_array_columns(
    source: Path | str | None, *, contract: dict[str, Any] | None = None
) -> dict[tuple[str, str], LogicalType]:
    """The ``(table, column)`` pairs the agent's own schema declares as arrays, each
    with its element type, read as `declared_json_columns` reads JSON columns.

    The seed import converts an array cell by its element type, so a Postgres literal
    such as ``{1,2}`` is a list of text in a ``text[]`` column and refused in an
    ``int[]`` one. Empty when the source exposes no schema this can read.
    """
    if not source:
        return {}
    try:
        artifacts = _source_schema_artifacts(Path(source), contract=contract)
        declared = _schema_column_types([artifact.sql for artifact in artifacts])
    except (OSError, ValueError, BundleAuthorError):
        # A missing or unreadable schema is reported where the bundle is compiled.
        return {}
    return {
        key: _array_element(kind)
        for key, kind in declared.items()
        if kind.endswith("[]")
    }
