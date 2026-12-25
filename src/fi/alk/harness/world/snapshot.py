"""Freezing a world, and starting every scenario from the same frozen copy.

The database is built once and snapshotted; that snapshot is the base state. A scenario restores
its own copy and layers on whatever it additionally needs, so scenarios cannot inherit each
other's leftovers and a run is repeatable a week later.

Which is why the overlay exists: a scenario that needs a customer with three open orders adds
those rows to a restored copy rather than editing the snapshot. The base world stays the shared
starting point instead of drifting toward whichever scenario was written last.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import sqlite3
from pathlib import Path
from typing import Any, Mapping, Sequence

from ..source_model import is_harness_table
from .runtime import GeneratedWorld

DATABASE = "world.sqlite"
HANDLERS = "handlers"
MANIFEST = "manifest.json"
STATE = "state.json"
UNTESTABLE_RULES = "untestable_rules.json"


def load_untestable_rules(root: str | Path) -> list[dict[str, str]]:
    """Rules recorded as untestable on this agent's channel/tools, from `untestable_rules.json` or `manifest.json`."""
    base = Path(root)
    path = base / UNTESTABLE_RULES
    raw: Any = None
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = None
    if raw is None and (base / MANIFEST).is_file():
        try:
            manifest = json.loads((base / MANIFEST).read_text(encoding="utf-8"))
            if isinstance(manifest, dict):
                raw = manifest.get("untestable_rules")
        except (OSError, ValueError):
            raw = None
    if not isinstance(raw, list):
        return []
    entries: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        rid = str(item.get("rule_id") or "").strip()
        rule = str(item.get("rule") or "").strip()
        reason = str(item.get("reason") or "").strip()
        if (rid or rule) and reason:
            entries.append({"rule_id": rid, "rule": rule, "reason": reason})
    return entries


def save_untestable_rules(root: str | Path, entries: Sequence[Mapping[str, str]]) -> Path:
    """Persist untestable rule records atomically to `untestable_rules.json`."""
    from ..json_file import write_json_atomic

    cleaned = [
        {
            "rule_id": str(item.get("rule_id") or "").strip(),
            "rule": str(item.get("rule") or "").strip(),
            "reason": str(item.get("reason") or "").strip(),
        }
        for item in entries
        if str(item.get("reason") or "").strip()
        and (str(item.get("rule_id") or "").strip() or str(item.get("rule") or "").strip())
    ]
    target = Path(root) / UNTESTABLE_RULES
    write_json_atomic(target, cleaned)
    return target


def clear_covered_untestable_rules(root: str | Path, covered_rule_ids: Sequence[str]) -> list[dict[str, str]]:
    """Remove any `covered_rule_ids` from `untestable_rules.json` when a sub-goal now covers them."""
    covered = {str(rid).strip() for rid in covered_rule_ids if str(rid).strip()}
    if not covered:
        return load_untestable_rules(root)
    existing = load_untestable_rules(root)
    remaining = [
        entry
        for entry in existing
        if entry.get("rule_id") not in covered and entry.get("rule") not in covered
    ]
    if len(remaining) != len(existing):
        save_untestable_rules(root, remaining)
    return remaining


def _provenance_from_job(source_root: Path) -> dict[str, str]:
    """Source provenance read from the job record beside a checkout that has no `.git`."""
    for candidate in (source_root.parent / "job.json", source_root / "job.json"):
        try:
            body = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        named = body.get("source") if isinstance(body, dict) else None
        if not isinstance(named, dict):
            continue
        found = {
            key: str(named.get(source) or "")
            for key, source in (
                ("commit", "commit_sha"),
                ("remote", "repository"),
                ("ref", "ref"),
            )
        }
        return {key: value for key, value in found.items() if value}
    return {}


def source_provenance(source_root: str) -> dict[str, str]:
    """Which commit of which repository this world's tools came from; remote userinfo stripped."""
    import subprocess

    root = Path(source_root or "")
    if not source_root or not root.is_dir():
        return {}
    if not (root / ".git").exists():
        return _provenance_from_job(root)
    found: dict[str, str] = {}
    for key, argv in (
        ("commit", ["rev-parse", "HEAD"]),
        ("remote", ["remote", "get-url", "origin"]),
        ("ref", ["rev-parse", "--abbrev-ref", "HEAD"]),
    ):
        try:
            said = subprocess.run(
                ["git", "-C", str(root), *argv],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        value = (said.stdout or "").strip()
        if said.returncode == 0 and value:
            found[key] = value
    if "remote" in found:
        found["remote"] = re.sub(r"://[^/@]*@", "://", found["remote"])
    return found


def saved(path: str | Path | None) -> bool:
    """Whether a world has been written here.

    One function, because this question gets asked from six places: the build stage, the
    conversation, the session listing, the CLI and the UI. Asked as "is there a world.sqlite"
    each of those was really asking "is this a SQLite world", so an agent whose state lives in
    services and files saved a world that scored 1.00 and was then invisible to all of them.
    """
    return bool(path) and (Path(path) / MANIFEST).exists()


WORLD_MODULE = "world.py"

_MODULE = '''"""Generated world for {agent}. Do not edit by hand; regenerate instead.

{notes}
"""

from pathlib import Path

from fi.alk.harness.world.runtime import GeneratedWorld

_HERE = Path(__file__).parent

TOOLS = {tools}


class World(GeneratedWorld):
    name = {agent!r}
    tools = TOOLS
    handlers = {{
        name: (_HERE / "handlers" / f"{{name}}.py").read_text(encoding="utf-8")
        for name in {handler_names}
    }}


def load(database=None):
    """This world, restored from the snapshot beside this file.

    Through `restore` rather than by opening a database directly, because not every world has
    one: an agent whose state lives in services and files keeps its records in the snapshot, and
    naming a SQLite file would hand back an empty world instead of this one.
    """
    from fi.alk.harness.world.snapshot import restore

    return restore(_HERE, into=database) if database else restore(_HERE)
'''


def save(
    world: GeneratedWorld,
    path: str | Path,
    *,
    notes: str = "",
    sequences: list[dict[str, Any]] | None = None,
    world_checks: Mapping[str, str] | None = None,
    implementation: str | None = None,
    untestable_rules: Sequence[Mapping[str, str]] | None = None,
) -> Path:
    """Write the world out: the snapshot, the handlers, the module, and a manifest."""
    root = Path(path)
    (root / HANDLERS).mkdir(parents=True, exist_ok=True)

    # Through the store, so a world whose records live somewhere other than a SQLite file, or
    # nowhere at all, freezes by its own means rather than by one assumed here.
    world.store.save_to(root)

    for name, source in world.handlers.items():
        (root / HANDLERS / f"{name}.py").write_text(source, encoding="utf-8")

    (root / WORLD_MODULE).write_text(
        _MODULE.format(
            agent=world.name,
            notes=notes or "Generated from the agent's contract.",
            tools=json.dumps(world.tools, indent=4),
            handler_names=json.dumps(sorted(world.handlers)),
        ),
        encoding="utf-8",
    )

    # The agent's own in-memory state, where its tools keep what they act on there rather
    # than in the database. Frozen as JSON so restoring is the exact reverse, and so a
    # person can read what the world starts from.
    if world.state_object is not None:
        # Round-tripped rather than only written. Every scenario restores from this file, so state
        # that does not survive the trip would come back subtly different and every check after
        # it would be grading something else. Better to fail here than to be wrong quietly.
        frozen = json.dumps(world.state_object, indent=2, default=str)
        if json.loads(frozen) != world.state_object:
            raise ValueError(
                "the agent's state does not survive being frozen as JSON, so restoring it would "
                "not give back what was saved. Every scenario starts from that restore, so this "
                "world cannot be trusted. What is in the state that is not plain JSON?"
            )
        (root / STATE).write_text(frozen, encoding="utf-8")

    state = world.state()
    (root / MANIFEST).write_text(
        json.dumps(
            {
                "agent": world.name,
                # Which store this world used, so restoring it opens the same one rather
                # than assuming a database that may never have existed.
                "store": getattr(world.store, "key", "sqlite"),
                "tools": sorted(world.handlers),
                # Written because restore reads it. Without it a restored world publishes no
                # tool descriptions at all, and every later stage has to reconstruct them.
                "tool_specs": list(world.tools),
                # Source-owned in-memory collections are not necessarily tabular. A flag,
                # counter, or singleton object is still valid observable state and must not
                # crash authoring merely because it has no ``len``.
                "tables": {
                    name: (
                        len(rows)
                        if isinstance(rows, (dict, list, tuple, set, str, bytes))
                        else int(rows is not None)
                    )
                    for name, rows in state.items()
                },
                # Kept because they are judgement about this agent, not something a schema
                # implies. A world picked up again can be re-verified without redeclaring them.
                "sequences": list(sequences or []),
                # The world's own checks are judgement about this agent, so a world picked
                # up again keeps them rather than having them rewritten from scratch.
                "world_checks": dict(world_checks or {}),
                # Where the agent's own code lives. Kept because a restored world has to
                # be able to import the tools it was bound to, and a scenario run happens
                # long after the build stage that found the path.
                "source_root": world.source_root,
                **(
                    {"source_subfolder": world.source_subfolder}
                    if getattr(world, "source_subfolder", "")
                    else {}
                ),
                "source_provenance": source_provenance(world.source_root),
                # A run refuses legacy/demo worlds whose handlers were authored by the harness.
                # New worlds can only acquire handlers through adopt_tool, and a source root is
                # required for that import to work. A released prebuilt environment says
                # "environment" instead: its handlers are the environment by design.
                "tool_implementation": implementation
                or ("source" if world.source_root else "synthetic"),
                "runtime_tools": sorted(getattr(world, "runtime_tools", set())),
                "external_runtime": bool(getattr(world, "external_runtime", False)),
                "native_runtime": bool(getattr(world, "native_runtime", False)),
                # How this agent says no in a returned value. Without it a restored world
                # cannot tell a refusal from a success, so every run records "Error: no such
                # order" as if the call worked, and a check asking whether the agent was
                # refused is answered wrongly rather than reported as unanswerable.
                "refusal_signature": world.refusal_signature,
                **(
                    {"untestable_rules": [dict(one) for one in untestable_rules]}
                    if untestable_rules
                    else {}
                ),
                "notes": notes,
            },
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return root


def restore(
    path: str | Path,
    *,
    into: str | Path | None = None,
    isolate_source: bool | None = None,
) -> GeneratedWorld:
    """A fresh, independent copy of the frozen world.

    In memory by default, because a scenario should not be able to write back into the snapshot
    every later scenario depends on.
    """
    root = Path(path)
    source = root / DATABASE
    if not (root / MANIFEST).exists():
        raise FileNotFoundError(f"no world snapshot at {root}")

    # Lazy import: world.__init__ imports snapshot while handler_child imports world.runtime.
    from ..handler_child import source_isolation_active

    use_isolation = source_isolation_active() if isolate_source is None else bool(isolate_source)
    manifest = read_manifest(root)
    environment = None
    provisioned_http = False
    if (root / "environment.json").exists():
        from ..provision import ProvisionedEnvironment

        environment = ProvisionedEnvironment.load(root)
        provisioned_http = bool(
            environment
            and any(
                value.startswith(("http://", "https://"))
                for value in environment.overrides.values()
            )
        )
    if provisioned_http:
        if into is not None:
            raise ValueError(
                "a source-provisioned world restores into its submitted service, not a database "
                "file path"
            )
        from ..understand import load as load_contract
        from .provisioned import open_provisioned_world

        contract = load_contract(root)
        if contract is None:
            raise FileNotFoundError(f"no contract beside source environment at {root}")
        world = open_provisioned_world(
            root,
            contract,
            source_root=str(manifest.get("source_root") or ""),
        )
        world.store.load_from(root)
        world.tools = manifest.get("tool_specs", [])
        world.refusal_signature = str(manifest.get("refusal_signature") or "")
        if use_isolation:
            world.enable_source_isolation()
        return world
    handlers = {
        name: (root / HANDLERS / f"{name}.py").read_text(encoding="utf-8")
        for name in manifest.get("tools", [])
        if (root / HANDLERS / f"{name}.py").exists()
    }

    named = str(manifest.get("store") or "sqlite")
    if into is None:
        attached_postgres = bool(
            named == "postgres"
            and not (root / "schema.sql").exists()
            and environment is not None
            and environment.running
            and (
                any("postgres" in service.lower() for service in environment.services)
                or any(
                    str(endpoint.get("kind") or "").lower() == "postgres"
                    for endpoint in environment.service_endpoints
                )
            )
        )
        if attached_postgres:
            from ..provision import attached_postgres_store

            world = GeneratedWorld(store=attached_postgres_store(root), kind=named)
        else:
            world = GeneratedWorld(":memory:", kind=named)
        # Only where there is one. A world whose records the agent's own code keeps has no
        # database file, and demanding one would make it unrestorable.
        if source.exists() and getattr(world.store, "connection", None) is not None:
            origin = sqlite3.connect(source)
            with world.connection:
                origin.backup(world.connection)
            origin.close()
        else:
            # A store that keeps its records somewhere other than a SQLite file loads them its own
            # way. Without this the world comes back with an empty store, and everything a check
            # reads is whatever happened to land in the agent's state instead.
            world.store.load_from(root)
    else:
        target = Path(into)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        world = GeneratedWorld(target, kind=named)

    world.name = manifest.get("agent", "generated")
    world.handlers = handlers
    world.runtime_tools = set(manifest.get("runtime_tools") or [])
    world.external_runtime = bool(manifest.get("external_runtime", False))
    world.native_runtime = bool(manifest.get("native_runtime", False))
    world.tools = manifest.get("tool_specs", [])
    world.refusal_signature = str(manifest.get("refusal_signature") or "")
    # The environment's own handlers (a design or a release), not bindings to an agent's code.
    world.isolated = manifest.get("tool_implementation") == "environment"
    world.refusals = record_refusals(root)
    # A world whose handlers bind to the agent's own code cannot run them unless that code
    # is importable again, and the frozen state is what those tools act on.
    if use_isolation:
        world.enable_source_isolation()
    reached = str(manifest.get("source_root") or "")
    if reached:
        world.reach(reached, str(manifest.get("source_subfolder") or ""))
    frozen_state = root / STATE
    if frozen_state.exists():
        world.state_object = json.loads(frozen_state.read_text(encoding="utf-8"))
    return world


def record_refusals(root: Path) -> dict[str, list[dict[str, Any]]]:
    """The record refusals the contract beside this world declares, by tool; none when it has no readable contract.
    Read from the contract rather than frozen with the world, so a refusal corrected after the world was saved holds."""
    from ..understand import load as load_contract

    try:
        contract = load_contract(root)
    except (OSError, ValueError):
        return {}
    if contract is None:
        return {}
    return {
        tool.name: [refusal.model_dump() for refusal in tool.refusals] for tool in contract.tools if tool.refusals
    }


def read_manifest(path: str | Path) -> dict[str, Any]:
    return json.loads((Path(path) / MANIFEST).read_text(encoding="utf-8"))


def require_source_implementation(path: str | Path) -> None:
    """Refuse worlds that do not prove where their tools came from.

    `source`: bound to the submitted agent's code. `environment`: a sealed environment release,
    whose handlers are the environment by design and were proved when it was sealed.
    """
    manifest = read_manifest(path)
    if manifest.get("tool_implementation") not in {"source", "environment"}:
        raise RuntimeError(
            "This environment has no source-implementation provenance. It was created by an "
            "older/synthetic harness path and may contain reimplemented handlers. Rebuild it "
            "from the agent repository; it cannot be used for a test run."
        )


def _overlay_identifier(name: str) -> str:
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,62}", name):
        raise ValueError("invalid scenario overlay identifier")
    return f'"{name}"'


def apply_overlay(world: GeneratedWorld, overlay: Mapping[str, Any] | None) -> int:
    """Layer one scenario's own rows onto a restored world.

    ``{"table": [{"column": value}, ...]}``. The only sanctioned way a scenario adds data, so the
    base world stays the shared starting point rather than drifting per scenario.
    """
    written = 0
    for table, rows in (overlay or {}).items():
        quoted_table = _overlay_identifier(table)
        for row in rows or []:
            if not isinstance(row, Mapping) or not row:
                continue
            columns = ", ".join(_overlay_identifier(column) for column in row)
            marks = ", ".join("?" for _ in row)
            world.connection.execute(
                f"INSERT INTO {quoted_table} ({columns}) VALUES ({marks})", list(row.values())
            )
            written += 1
    world.connection.commit()
    return written


def source_state(state: Mapping[str, Any]) -> dict[str, Any]:
    """A world's state without the harness's own tables: the call log and the door's tables change on every call, a
    read included, so they never show whether the world itself changed."""
    return {table: rows for table, rows in state.items() if not is_harness_table(table)}


def world_state_digest(world, *, source_only: bool = False) -> str:
    """Return a value-level baseline fingerprint without persisting world contents. ``source_only`` leaves out the
    harness's own tables (`source_state`), both for asking whether something changed the world and for reset checks
    after restarting an agent that writes harness trace rows on startup."""

    reader = world.read_only()
    # The rows the database holds, where the world has them apart from the shapes scenario code reads: a carried
    # collection keyed by id would otherwise be fingerprinted by its keys alone.
    rows_of = getattr(reader, "_table_state", None)
    state = rows_of() if rows_of is not None else reader.state()
    if source_only:
        state = source_state(state)
    canonical = {
        table: sorted(
            rows,
            key=lambda row: json.dumps(
                row,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
                default=str,
            ),
        )
        for table, rows in sorted(state.items())
    }
    workspace_snapshot = getattr(world, "_workspace_snapshot", None)
    if workspace_snapshot is not None:
        workspaces = workspace_snapshot()
        if workspaces:
            canonical = {
                "database": canonical,
                "workspaces": {
                    name: {
                        path: {
                            "mode": entry.mode,
                            "digest": hashlib.sha256(entry.data).hexdigest()
                            if entry.data is not None
                            else None,
                        }
                        for path, entry in sorted(entries.items())
                    }
                    for name, entries in sorted(workspaces.items())
                },
            }
    encoded = json.dumps(
        canonical,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()
