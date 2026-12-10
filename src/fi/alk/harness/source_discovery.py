"""Framework-neutral source discovery and composition.

Adapters translate repository facts into the canonical source model.  Nothing in this module
selects behavior by agent name, provider, modality, or framework; those concerns stop at the
adapter boundary.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, TypeVar

from .contract import AgentContract
from .packaging import inspect_packaging
from .source_folder import recorded_folder, recorded_root
from .source_model import (
    SourceAction,
    SourceEvidence,
    SourceInterface,
    SourceModel,
    SourceProcess,
)

_SCHEMA_SEED_EXTENSIONS = frozenset({".sql", ".py", ".json", ".yaml", ".yml", ".csv"})
_MIGRATION_DIRS = frozenset({"migrations", "migration"})
_SEED_DIRS = frozenset({"seed", "seeds"})
_IGNORED_SOURCE_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
    }
)
_SEED_NAME_TOKENS = ("seed", "fixture")
_INSERT_SQL_RE = re.compile(r"\bINSERT\s+(?:OR\s+\w+\s+)?INTO\b", re.IGNORECASE)
_CONVENTIONAL_SCHEMA_FILES = ("schema.sql", "db/schema.sql", "db/init.sql")
_CONVENTIONAL_SQL_DIRS = ("sql", "db/init")
_CONVENTIONAL_SEED_PREFIXES = ("", "db", "data")
_MULTI_PATH_SEPARATOR_RE = re.compile(r"\s+and\s+|[,;]")


def _looks_like_multi_path_string(value: str) -> bool:
    """Return True when a single schema_from string bundles multiple paths."""
    parts = [
        part.strip()
        for part in _MULTI_PATH_SEPARATOR_RE.split(value)
        if part.strip()
    ]
    if len(parts) < 2:
        return False
    path_like = sum(
        1
        for part in parts
        if "/" in part
        or "\\" in part
        or part.lower().endswith((".sql", ".py"))
    )
    return path_like >= 2


def parse_schema_from_entries(raw: object) -> list[str]:
    """Normalize data_store.schema_from into an ordered list of single path entries.

    Accepts a single string or a list/tuple of strings. Refuses a single string
    that joins multiple paths with ' and ', ',', or ';' with an actionable error.
    """
    if raw is None or raw == "":
        return []
    if isinstance(raw, (list, tuple)):
        entries: list[str] = []
        for item in raw:
            text = str(item or "").strip()
            if not text:
                continue
            if _looks_like_multi_path_string(text):
                raise ValueError(
                    f"source_schema_invalid: {text!r}: one path per entry; give a list"
                )
            entries.append(text)
        return entries
    text = str(raw).strip()
    if not text:
        return []
    if "\n" in text:
        entries = []
        for line in text.splitlines():
            part = line.strip()
            if not part:
                continue
            if _looks_like_multi_path_string(part):
                raise ValueError(
                    f"source_schema_invalid: {part!r}: one path per entry; give a list"
                )
            entries.append(part)
        return entries
    if _looks_like_multi_path_string(text):
        raise ValueError(
            f"source_schema_invalid: {text!r}: one path per entry; give a list"
        )
    return [text]


def _digest(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def _check_no_symlink_components(root: Path, path: Path) -> None:
    """Refuse symlinks anywhere on ``path`` or its parents inside ``root``."""
    if path.is_symlink():
        raise ValueError(f"source_schema_symlink: {path}")
    try:
        raw_rel = path.relative_to(root)
    except ValueError:
        raw_rel = None
    if raw_rel is not None and ".." not in raw_rel.parts:
        cursor = root
        for part in raw_rel.parts:
            cursor = cursor / part
            if cursor.is_symlink():
                raise ValueError(f"source_schema_symlink: {raw_rel.as_posix()}")


def _check_contained_file(root: Path, path: Path) -> tuple[str, Path]:
    """Resolve ``path`` inside ``root``, rejecting symlinks, escapes, and non-files."""
    _check_no_symlink_components(root, path)
    resolved = path.resolve()
    if not resolved.is_relative_to(root) or not resolved.is_file():
        raise ValueError(f"source_schema_invalid: {path}")
    rel = resolved.relative_to(root)
    cursor = root
    for part in rel.parts:
        cursor = cursor / part
        if cursor.is_symlink():
            raise ValueError(f"source_schema_symlink: {rel.as_posix()}")
    return rel.as_posix(), resolved


def _check_contained_dir(root: Path, path: Path) -> Path:
    """Resolve directory ``path`` inside ``root``, rejecting symlinks and escapes."""
    _check_no_symlink_components(root, path)
    resolved = path.resolve()
    if not resolved.is_relative_to(root) or not resolved.is_dir():
        raise ValueError(f"source_schema_dir_invalid: {path}")
    rel = resolved.relative_to(root)
    cursor = root
    for part in rel.parts:
        cursor = cursor / part
        if cursor.is_symlink():
            raise ValueError(f"source_schema_symlink: {rel.as_posix()}")
    return resolved


def _is_seed_like_name(rel_path: str) -> bool:
    pure = PurePosixPath(rel_path)
    name = pure.name.lower()
    parent_parts = {part.lower() for part in pure.parts[:-1]}
    return bool(parent_parts & _SEED_DIRS) or any(
        token in name for token in _SEED_NAME_TOKENS
    )


def _sql_contains_seed_inserts(path: Path) -> bool:
    text = path.read_text(encoding="utf-8", errors="replace")
    return bool(_INSERT_SQL_RE.search(text))


def _walk_contained_files(
    root: Path,
    directory: Path,
    *,
    extensions: frozenset[str] | None,
) -> list[tuple[str, Path]]:
    """Deterministically collect contained files under ``directory``; fail closed on symlinks."""
    resolved_dir = _check_contained_dir(root, directory)
    collected: list[tuple[str, Path]] = []

    def visit(current: Path) -> None:
        for entry in sorted(current.iterdir(), key=lambda item: item.name):
            if entry.name.startswith(".") or entry.name in _IGNORED_SOURCE_DIRS:
                continue
            if entry.is_symlink():
                raise ValueError(f"source_schema_symlink: {entry}")
            if entry.is_dir():
                visit(entry)
            elif entry.is_file():
                if extensions is None or entry.suffix.lower() in extensions:
                    collected.append(_check_contained_file(root, entry))

    visit(resolved_dir)
    return collected


def _loader_module_files(
    root: Path, search_bases: list[Path], loader_module: str
) -> list[tuple[str, Path]]:
    """Resolve Python module files for ``loader_module``; raise ValueError if invalid or missing."""
    parts = [part for part in loader_module.strip().split(".") if part]
    if not parts or not all(part.isidentifier() for part in parts):
        raise ValueError(f"source_loader_module_invalid: {loader_module}")
    found: list[tuple[str, Path]] = []
    for base in search_bases:
        stem = base.joinpath(*parts)
        for candidate in (stem.with_suffix(".py"), stem / "__init__.py"):
            if candidate.is_symlink() or candidate.exists():
                found.append(_check_contained_file(root, candidate))
        if found:
            break
    if not found:
        raise ValueError(f"source_loader_module_missing: {loader_module}")
    return found


def _compose_initdb_files(
    root: Path, runtime: dict[str, Any] | None
) -> list[tuple[str, Path]]:
    """Discover all files mounted into ``docker-entrypoint-initdb.d`` in Compose services."""
    from .bundle_author_v2 import BundleAuthorError, _declared_runtime_environment
    from .runtime_selection import ComposeSelection, select_runtime

    try:
        public_env = _declared_runtime_environment(recorded_root(root, runtime))
        selected = select_runtime(
            root,
            runtime or {},
            public_environment=public_env,
            validate_environment_dependencies=False,
        )
    except (BundleAuthorError, ValueError) as exc:
        raise ValueError(str(exc)) from exc
    if not isinstance(selected, ComposeSelection):
        return []

    discovered: list[tuple[str, Path]] = []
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
            raw_mount = selected.compose_file.parent / raw_source
            _check_no_symlink_components(root, raw_mount)
            resolved_mount = raw_mount.resolve()
            if not resolved_mount.is_relative_to(root):
                raise ValueError(f"compose_init_escape: {raw_source}")
            if resolved_mount.is_file():
                discovered.append(_check_contained_file(root, raw_mount))
            elif resolved_mount.is_dir():
                discovered.extend(
                    _walk_contained_files(root, raw_mount, extensions=None)
                )
            else:
                raise ValueError(f"compose_init_missing: {raw_source}")
    return discovered


def discover_source_schema_and_seed_evidence(
    root: Path,
    contract: AgentContract | dict[str, Any] | None,
) -> tuple[tuple[SourceEvidence, ...], tuple[SourceEvidence, ...]]:
    """Deterministically discover schema, migration, seed, and (when needed) loader files.

    Shared by both build-time ``discover_code_source_model`` and ``certify-only`` so candidate
    agent validation compares identical manifests without depending on LLM-selected citations.
    Raises ``ValueError`` or ``OSError`` on symlinks, path escapes, invalid Compose mounts, or
    missing declared schema/loader paths.
    """
    resolved_root = root.resolve()
    if not resolved_root.is_dir():
        raise ValueError("source_root_invalid")

    if isinstance(contract, AgentContract):
        contract_dict: dict[str, Any] = contract.model_dump(mode="json")
    elif isinstance(contract, dict):
        contract_dict = contract
    else:
        contract_dict = {}

    runtime = (
        contract_dict.get("runtime")
        if isinstance(contract_dict.get("runtime"), dict)
        else None
    )
    data_store = (
        contract_dict.get("data_store")
        if isinstance(contract_dict.get("data_store"), dict)
        else None
    )
    folder = recorded_folder(runtime)
    search_bases: list[Path] = []
    if folder:
        subfolder_path = resolved_root / folder
        if subfolder_path.is_symlink() or subfolder_path.exists():
            search_bases.append(_check_contained_dir(resolved_root, subfolder_path))
    search_bases.append(resolved_root)

    migrations_by_path: dict[str, SourceEvidence] = {}
    seeds_by_path: dict[str, SourceEvidence] = {}

    def record(rel: str, path: Path, *, bucket: str, kind: str) -> None:
        if rel in migrations_by_path or rel in seeds_by_path:
            return
        entry = SourceEvidence(path=rel, digest=_digest(path), kind=kind)
        if bucket == "seeds":
            seeds_by_path[rel] = entry
        else:
            migrations_by_path[rel] = entry

    # 1. Compose docker-entrypoint-initdb.d mounts (highest kind precedence so removing a
    #    Compose mount changes the manifest even if the file also sits at a conventional path).
    for rel, path in _compose_initdb_files(resolved_root, runtime):
        if _is_seed_like_name(rel):
            record(rel, path, bucket="seeds", kind="compose_init_seed")
        else:
            record(rel, path, bucket="migrations", kind="compose_init")

    # 2. Declared data_store.schema_from (file, directory, or ordered list of paths).
    raw_schema_from = (
        data_store.get("schema_from") if isinstance(data_store, dict) else ""
    )
    for schema_from in parse_schema_from_entries(raw_schema_from):
        raw_schema = resolved_root / schema_from
        if folder and not raw_schema.is_symlink() and not raw_schema.exists():
            alt = resolved_root / folder / schema_from
            if alt.is_symlink() or alt.exists():
                raw_schema = alt
        _check_no_symlink_components(resolved_root, raw_schema)
        resolved_schema = raw_schema.resolve()
        if not resolved_schema.is_relative_to(resolved_root):
            raise ValueError(f"source_schema_escape: {schema_from}")
        if resolved_schema.is_file():
            rel, path = _check_contained_file(resolved_root, raw_schema)
            if _is_seed_like_name(rel):
                record(rel, path, bucket="seeds", kind="seed")
            else:
                record(rel, path, bucket="migrations", kind="schema")
        elif resolved_schema.is_dir():
            for rel, path in _walk_contained_files(
                resolved_root, raw_schema, extensions=_SCHEMA_SEED_EXTENSIONS
            ):
                if _is_seed_like_name(rel):
                    record(rel, path, bucket="seeds", kind="seed")
                else:
                    record(rel, path, bucket="migrations", kind="schema")
        else:
            raise ValueError(f"source_schema_missing: {schema_from}")

    # 3. Conventional schema, init, sql/, and single-file seed paths.
    for base in search_bases:
        for conventional in _CONVENTIONAL_SCHEMA_FILES:
            candidate = base / conventional
            if candidate.is_symlink() or candidate.exists():
                rel, path = _check_contained_file(resolved_root, candidate)
                record(rel, path, bucket="migrations", kind="schema")
        for sql_dir_rel in _CONVENTIONAL_SQL_DIRS:
            sql_dir = base / sql_dir_rel
            if sql_dir.is_symlink():
                raise ValueError(f"source_schema_symlink: {sql_dir}")
            if sql_dir.is_dir():
                for rel, path in _walk_contained_files(
                    resolved_root, sql_dir, extensions=frozenset({".sql"})
                ):
                    if _is_seed_like_name(rel):
                        record(rel, path, bucket="seeds", kind="seed")
                    else:
                        record(rel, path, bucket="migrations", kind="schema")
        for prefix in _CONVENTIONAL_SEED_PREFIXES:
            for ext in sorted(_SCHEMA_SEED_EXTENSIONS):
                candidate = (
                    base / prefix / f"seed{ext}" if prefix else base / f"seed{ext}"
                )
                if candidate.is_symlink() or candidate.exists():
                    rel, path = _check_contained_file(resolved_root, candidate)
                    record(rel, path, bucket="seeds", kind="seed")

    # 4. Conventional migration and seed directories (migrations/, migration/,
    #    alembic/versions/, seed/, seeds/) with all schema/seed extensions.
    def visit_repo(current: Path, rel_parts: tuple[str, ...]) -> None:
        lower_parts = tuple(part.lower() for part in rel_parts)
        is_seed_dir = any(part in _SEED_DIRS for part in lower_parts)
        is_migration_dir = any(part in _MIGRATION_DIRS for part in lower_parts) or any(
            lower_parts[idx] == "alembic" and lower_parts[idx + 1] == "versions"
            for idx in range(len(lower_parts) - 1)
        )
        for entry in sorted(current.iterdir(), key=lambda item: item.name):
            if entry.name.startswith(".") or entry.name in _IGNORED_SOURCE_DIRS:
                continue
            name_lower = entry.name.lower()
            if entry.is_symlink():
                if (
                    is_seed_dir
                    or is_migration_dir
                    or name_lower in (_MIGRATION_DIRS | _SEED_DIRS | {"alembic"})
                    or (
                        bool(lower_parts)
                        and lower_parts[-1] == "alembic"
                        and name_lower == "versions"
                    )
                ):
                    raise ValueError(f"source_schema_symlink: {entry}")
                continue
            if entry.is_dir():
                visit_repo(entry, rel_parts + (entry.name,))
            elif (
                entry.is_file()
                and (is_seed_dir or is_migration_dir)
                and entry.suffix.lower() in _SCHEMA_SEED_EXTENSIONS
            ):
                rel, path = _check_contained_file(resolved_root, entry)
                if is_seed_dir:
                    record(rel, path, bucket="seeds", kind="seed")
                else:
                    record(rel, path, bucket="migrations", kind="migration")

    visit_repo(resolved_root, ())

    # 5. Python data_store.loader_module when no SQL/data seeds exist (catches Python-only
    #    seeders and DDL-plus-Python-seeder repos while letting SQL-seeded repos like
    #    schema_from="data/seed.sql" + loader_module="store" edit business logic freely).
    loader_module = (
        str(data_store.get("loader_module") or "").strip()
        if isinstance(data_store, dict)
        else ""
    )
    if loader_module:
        has_seed_files = bool(seeds_by_path) or any(
            rel.lower().endswith(".sql")
            and _sql_contains_seed_inserts(resolved_root / rel)
            for rel in migrations_by_path
        )
        if not has_seed_files:
            for rel, path in _loader_module_files(
                resolved_root, search_bases, loader_module
            ):
                record(rel, path, bucket="seeds", kind="loader")

    return (
        tuple(migrations_by_path[key] for key in sorted(migrations_by_path)),
        tuple(seeds_by_path[key] for key in sorted(seeds_by_path)),
    )


def _json_type(declared: str) -> dict[str, object]:
    normalized = declared.strip().lower()
    if "bool" in normalized:
        return {"type": "boolean"}
    # Preserve the widest accepted numeric shape for unions such as
    # ``int | float`` instead of narrowing according to token order.
    if any(token in normalized for token in ("float", "number", "decimal")):
        return {"type": "number"}
    if "int" in normalized:
        return {"type": "integer"}
    if any(token in normalized for token in ("list", "array", "tuple", "set")):
        return {"type": "array"}
    if any(token in normalized for token in ("dict", "mapping", "object", "json")):
        return {"type": "object"}
    return {"type": "string"}


def _action_schema(tool: Any) -> dict[str, object]:
    properties: dict[str, object] = {}
    for name in tool.args:
        property_schema = _json_type(str(tool.arg_types.get(name, "")))
        values = tool.arg_values.get(name)
        if isinstance(values, (list, tuple)) and values:
            usable = [value for value in values if value not in (None, "null", "")]
            if usable:
                # An observed set of allowed values is more precise than an
                # inferred textual type. Contracts can mislabel a string-valued
                # Literal as int; keeping both yields an impossible schema and
                # makes an unrelated action probe abort the whole run.
                property_schema = {"enum": usable}
        properties[name] = property_schema
    return {
        "type": "object",
        "properties": properties,
        "required": list(tool.args),
        "additionalProperties": False,
    }


def _configuration_names(contract: AgentContract) -> tuple[str, ...]:
    names: set[str] = set()
    for dependency in [*contract.dependencies, *contract.runtime_dependencies]:
        reached = dependency.reached
        names.update(
            value
            for value in (
                reached.dsn_env,
                reached.config_key,
                reached.password_from,
            )
            if value
        )
    return tuple(sorted(names))


def discover_code_source_model(
    root: Path,
    contract: AgentContract,
    *,
    source_digest: str,
) -> SourceModel:
    """Discover runtime, interface, and action facts without executing submitted code."""

    root = root.resolve()
    packaging = inspect_packaging(root)
    evidence: list[SourceEvidence] = []
    selected = packaging.selected_path
    if selected:
        selected_path = root / selected
        if selected_path.is_file() and not selected_path.is_symlink():
            evidence.append(
                SourceEvidence(
                    path=Path(selected).as_posix(),
                    digest=_digest(selected_path),
                    kind="runtime_packaging",
                )
            )

    runtime = contract.runtime
    configuration_names = _configuration_names(contract)
    processes: list[SourceProcess] = []
    interfaces: list[SourceInterface] = []
    if runtime is not None and (selected or runtime.command):
        process_evidence = tuple(evidence)
        processes.append(
            SourceProcess(
                name="agent-runtime",
                kind=(
                    packaging.selected_kind.value
                    if packaging.selected_kind is not None
                    else (runtime.language.strip().lower() or "process")
                ),
                working_directory=runtime.workdir or ".",
                entrypoint=selected,
                command=tuple(runtime.command),
                configuration_names=configuration_names,
                ports=(
                    (runtime.interface.port,)
                    if runtime.interface is not None
                    and runtime.interface.port is not None
                    else ()
                ),
                evidence=process_evidence,
            )
        )
    if runtime is not None and runtime.interface is not None:
        interface = runtime.interface
        interfaces.append(
            SourceInterface(
                name="primary",
                kind=interface.kind or "runtime",
                protocol=interface.protocol or "unknown",
                process="agent-runtime" if processes else None,
                endpoint=interface.path or None,
                port=interface.port,
                configuration_names=configuration_names,
            )
        )

    entries: dict[str, list[Any]] = {}
    for entry in contract.tool_entrypoints:
        entries.setdefault(entry.tool, []).append(entry)
    actions: list[SourceAction] = []
    for tool in contract.tools:
        matches = entries.get(tool.name, [])
        if len(matches) == 1:
            entry = matches[0]
            implementation_kind = entry.mode or "unknown"
            implementation_ref = (
                f"{entry.module}:{entry.callable}"
                if entry.module and entry.callable
                else entry.endpoint or entry.service or "runtime"
            )
        else:
            implementation_kind = "unknown" if not matches else "ambiguous"
            implementation_ref = "runtime"
        actions.append(
            SourceAction(
                name=tool.name,
                input_schema=_action_schema(tool),
                output_schema=None,
                implementation_kind=implementation_kind,
                implementation_ref=implementation_ref,
                interface="primary"
                if interfaces and implementation_kind == "service"
                else None,
                effect="unknown",
            )
        )

    try:
        migrations, seeds = discover_source_schema_and_seed_evidence(root, contract)
        schema_manifest_complete = True
    except (OSError, ValueError):
        migrations, seeds = (), ()
        schema_manifest_complete = False

    return SourceModel.create(
        source_digest=source_digest,
        engine="none",
        processes=tuple(processes),
        interfaces=tuple(interfaces),
        actions=tuple(actions),
        configuration_names=configuration_names,
        migrations=migrations,
        seeds=seeds,
        evidence=tuple(evidence),
        schema_manifest_complete=schema_manifest_complete,
    )


Item = TypeVar("Item")


def _merge_named(
    left: Iterable[Item], right: Iterable[Item], *, collection: str
) -> tuple[Item, ...]:
    merged: dict[str, Item] = {}
    for item in [*left, *right]:
        name = str(getattr(item, "name"))
        previous = merged.get(name)
        if previous is not None and previous != item:
            raise ValueError(f"source_model_{collection}_conflict: {name}")
        merged[name] = item
    return tuple(merged[name] for name in sorted(merged))


def compose_source_models(code: SourceModel, state: SourceModel) -> SourceModel:
    """Combine independently discovered code and state facts without guessing conflicts."""

    if code.source_digest != state.source_digest:
        raise ValueError("source_model_digest_conflict")
    engine = state.engine if state.engine != "none" else code.engine
    engine_version = state.engine_version or code.engine_version
    return SourceModel.create(
        source_digest=state.source_digest,
        engine=engine,
        engine_version=engine_version,
        tables=_merge_named(code.tables, state.tables, collection="tables"),
        processes=_merge_named(code.processes, state.processes, collection="processes"),
        interfaces=_merge_named(
            code.interfaces, state.interfaces, collection="interfaces"
        ),
        actions=_merge_named(code.actions, state.actions, collection="actions"),
        configuration_names=tuple(
            sorted(set(code.configuration_names) | set(state.configuration_names))
        ),
        migrations=tuple(
            sorted({*code.migrations, *state.migrations}, key=lambda item: item.path)
        ),
        seeds=tuple(sorted({*code.seeds, *state.seeds}, key=lambda item: item.path)),
        evidence=tuple(
            sorted({*code.evidence, *state.evidence}, key=lambda item: item.path)
        ),
        unsupported=tuple(
            sorted(
                {*code.unsupported, *state.unsupported},
                key=lambda item: (item.code, item.component, item.location or ""),
            )
        ),
        schema_manifest_complete=(
            code.schema_manifest_complete or state.schema_manifest_complete
        ),
    )


__all__ = [
    "compose_source_models",
    "discover_code_source_model",
    "discover_source_schema_and_seed_evidence",
]
