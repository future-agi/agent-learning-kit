"""A nudge turn: one builder turn that brings an environment or its suite up to a new agent.

The platform briefs the turn; the turn changes the piece incrementally with a reduced tool set,
then ``report_update`` runs a static gate for its stage and writes the result the platform lands.
The chat sandbox runs no world and holds no agent credentials, so every check here is static
or runs against the frozen world on disk.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from . import dropped as drops
from .amend import _persist, drop_tool_references
from .backends import FILE_TOOLS, SessionSpec, ToolServer, ToolSpec, tool, tool_server
from .builder import _err, _ok, scenario_problems
from .catalogue import (
    Catalogue,
    load_catalogue,
    save_catalogue,
    unused_sub_goals,
    validate_sub_goal,
)
from .contract import validate_contract
from .failure_file import write_retryable_timeout_failure
from .folder import read_all
from .outbound import _redact_validation_error
from .proofs import load_proofs, record_proof, record_unprovable
from .progress import (
    AsyncProgressBridge,
    StepAbandonedError,
    StepGuard,
    report_progress,
    run_blocking_with_progress,
    suite_budget_seconds,
    tool_error_result,
    with_tool_timeout,
)
from .prove import (
    KEPT_THROUGH_REBUILD,
    NO_NEGATIVE_CONTROL,
    BlockedReason,
    distinctive_goals,
    prepared,
    prove,
    refuses_keeping,
)
from .scenario import Scenario, scenario_slug
from .scenario_tools import load_scenarios, write_scenarios
from .seed_rows import missing_seed_rows
from .source_data_invariants import (
    ARTIFACT,
    source_files,
    sqlite_dialect,
    sqlite_regexp,
    validate_evidence,
)
from .source_folder import saved_folder
from .tools import schema
from .understand import load as load_contract
from .world.snapshot import (
    DATABASE,
    HANDLERS,
    MANIFEST,
    STATE,
    WORLD_MODULE,
    read_manifest,
    restore,
)
from .world.stores import SAVED
from .world.stores.inprocess import InProcessStore

NUDGE_RESULT = ".futureagi-nudge-result.json"
NUDGE_SERVER = "nudge"
ENVIRONMENT = "environment"
SUITE = "suite"
ENVIRONMENT_TOOLS = frozenset(
    {
        "amend_contract",
        "add_rule",
        "drop_rule",
        "fix_tool",
        "declare_tool",
        "add_sub_goal",
        "retire_sub_goal",
        "impact_of",
        "check_health",
        "add_world_check",
        "revise_invariant",
        "create_schema",
        "seed",
        "change_data",
        "adopt_tool",
        "adopt_state",
        "write_simulator_prompt",
        "set_modality",
        "write_store_ops",
        "save_world",
        "read_skill",
        "offered_values",
        "read_build_log",
        "report_update",
        *FILE_TOOLS,
    }
)
SUITE_TOOLS = frozenset(
    {
        "aim_for",
        "submit_scenario",
        "drop_scenario",
        "drop_scenarios",
        "retire_sub_goal",
        "prove_scenarios",
        "find_scenarios",
        "inspect_scenario",
        "check_health",
        "impact_of",
        "read_skill",
        "offered_values",
        "report_update",
        *FILE_TOOLS,
    }
)
# World tools whose changes stand only once save_world has written them out.
WORLD_WRITES = frozenset(
    {
        "create_schema",
        "seed",
        "change_data",
        "adopt_tool",
        "adopt_state",
        "write_store_ops",
        "add_world_check",
    }
)
# How far past the suite a rebuild's aim_for may set the target at one time.
REBUILD_ADDS_AT_MOST = 5
# What a nudge turn can call without changing the workspace; anything else may change it.
READ_ONLY_TOOLS = frozenset(
    {
        "impact_of",
        "check_health",
        "prove_scenarios",
        "find_scenarios",
        "inspect_scenario",
        "read_skill",
        "offered_values",
        "read_build_log",
        "report_update",
        *FILE_TOOLS,
    }
)
_WORLD_JSON = (MANIFEST, STATE, SAVED, InProcessStore.FILE, "environment.json")
# The platform's PROBLEM_TEXT_MAX (500) plus the longest credential it accepts (65,536): it
# masks whole values, then cuts, so a value cut short here could not be masked there.
_TEXT_MAX = 500 + 65_536
# The platform strips these before masking (its ``_normalize_log_text``); stripping them
# before the cut too keeps padding from pushing a value past it.
_ANSI_ESCAPE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
_CONTROL_CHARACTERS = {
    code: None
    for code in range(128)
    if (code < 32 and code not in {9, 10, 13}) or code == 127
}
# The same for notes: the platform's NOTES_MAX (4000) plus the longest credential.
_NOTES_MAX = 4000 + 65_536
# The platform reads this many of each list (PROBLEMS_MAX); the rest only grows the file.
_LISTED_MAX = 50
# The platform drops a result file over 4 MiB (its RESULT_FILE_MAX) whole; items past this
# many UTF-8 bytes are left out instead.
_RESULT_BUDGET = 3 * 1024 * 1024


def _cut(text: str, bound: int = _TEXT_MAX) -> str:
    """``text`` normalised as the platform normalises it, then cut to what it can mask."""
    return _ANSI_ESCAPE.sub("", text).translate(_CONTROL_CHARACTERS)[:bound]


def _size(value: Any) -> int:
    # Indentation adds a little per line; the budget leaves room for it.
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8", "replace"))


def _problem(item: str, kind: str, message: str) -> dict[str, str]:
    return {"item": item, "kind": kind, "message": _cut(message)}


def _failed(exc: BaseException) -> str:
    if isinstance(exc, ValidationError):
        return _cut(f"invalid: {_redact_validation_error(exc)}")
    return _cut(f"{type(exc).__name__}: {exc}")


def filtered_spec(spec: SessionSpec, allowed: frozenset[str]) -> SessionSpec:
    """The same session with only the tools a nudge stage may use; no workers, no Delegate."""
    servers = {}
    for name, server in spec.servers.items():
        kept = [one for one in server.tools if one.name in allowed]
        if kept:
            servers[name] = tool_server(
                name=server.name, version=server.version, tools=kept
            )
    builtins = tuple(one for one in spec.builtins if one in allowed)
    return replace(spec, servers=servers, builtins=builtins, workers={})


def retire_sub_goal(
    workspace: Path,
    name: str,
    why: str,
    *,
    stage: str,
    catalogue: Catalogue | None = None,
    kept: list[Scenario] | None = None,
) -> str:
    """Retire a sub-goal: the catalogue entry (environment) or the scenarios' use of it (suite).

    ``catalogue`` and ``kept`` are the session's live objects, changed in place so the session's
    later writes keep the retirement; without them both are read from disk.
    """
    name = (name or "").strip()
    if not name or not (why or "").strip():
        return "Not retired: name the sub-goal and say why."
    catalogue = catalogue if catalogue is not None else load_catalogue(workspace)
    if stage == ENVIRONMENT:
        if catalogue.named(name) is None:
            return f"Not retired: {name} is not in the catalogue."
        catalogue.sub_goals[:] = [
            one for one in catalogue.sub_goals if one.name != name
        ]
        save_catalogue(catalogue, workspace)
        return f"{name} retired from the catalogue: {why}"
    if catalogue.named(name) is not None:
        return (
            f"Not retired: the environment still defines {name}. A suite rebuild only drops "
            "sub-goals the environment has already retired."
        )
    kept = kept if kept is not None else load_scenarios(workspace)
    touched = [one for one in kept if name in one.sub_goals]
    if not touched:
        return f"No scenario names {name}; nothing to retire."
    for one in touched:
        one.sub_goals = [goal for goal in one.sub_goals if goal != name]
        controls = []
        for control in one.negative_controls:
            if name in control.must_fail:
                control.must_fail = [goal for goal in control.must_fail if goal != name]
                if not control.must_fail:
                    continue
            controls.append(control)
        one.negative_controls = controls
    write_scenarios(kept, workspace, catalogue)
    empty = [one.name for one in touched if not one.sub_goals]
    return f"{name} dropped from {len(touched)} scenario(s): {why}" + (
        f". These now grade nothing; repair or drop them: {', '.join(empty)}"
        if empty
        else ""
    )


def _world_problems(workspace: Path) -> tuple[list[dict], list[str]]:
    problems: list[dict] = []
    for name in _WORLD_JSON:
        path = workspace / name
        if path.is_file():
            try:
                json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                problems.append(_problem(name, "world", _failed(exc)))
    for path in sorted(workspace.glob("*.sql")):
        try:
            path.read_text(encoding="utf-8")
        except (OSError, ValueError) as exc:
            problems.append(_problem(path.name, "world", _failed(exc)))
    if not (workspace / MANIFEST).is_file() or problems:
        return problems, []
    if str(read_manifest(workspace).get("store") or "sqlite") != "sqlite":
        return problems, ["world"]
    # A scratch copy in memory; the saved file is never written.
    try:
        scratch = sqlite3.connect(":memory:")
        try:
            origin = sqlite3.connect(f"file:{workspace / DATABASE}?mode=ro", uri=True)
            try:
                origin.backup(scratch)
            finally:
                origin.close()
            broken = scratch.execute("PRAGMA integrity_check").fetchone()[0]
            dangling = scratch.execute("PRAGMA foreign_key_check").fetchall()
        finally:
            scratch.close()
    except sqlite3.Error as exc:
        return [*problems, _problem(DATABASE, "world", _failed(exc))], []
    if broken != "ok":
        problems.append(_problem(DATABASE, "world", str(broken)))
    if dangling:
        problems.append(
            _problem(DATABASE, "world", f"{len(dangling)} rows break a foreign key")
        )
    return problems, []


def _contract_tools(workspace: Path) -> set[str]:
    try:
        contract = load_contract(workspace)
    except (OSError, ValueError):
        contract = None
    return contract.tool_names() if contract is not None else set()


def _untested_tools(added: set[str], catalogue: Catalogue) -> list[str]:
    """The added tools no sub-goal's check or criteria name. A sub-goal may check a tool by
    its effect alone, so this only prompts a look."""
    texts = [f"{one.check}\n{one.judged}" for one in catalogue.sub_goals]
    return sorted(
        name
        for name in added
        if not any(re.search(rf"\b{re.escape(name)}\b", text) for text in texts)
    )


def environment_gate(workspace: Path) -> tuple[list[dict], list[str]]:
    """Static checks of the environment piece: (problems, not_checked).

    A contract tool the saved world has no handler for is a problem.
    """
    workspace = Path(workspace)
    problems: list[dict] = []
    try:
        contract = load_contract(workspace)
    except (OSError, ValueError) as exc:
        contract = None
        problems.append(_problem("contract.json", "contract", _failed(exc)))
    else:
        if contract is None:
            problems.append(_problem("contract.json", "contract", "no contract"))
        else:
            problems.extend(
                _problem("contract.json", "contract", one)
                for one in validate_contract(contract)
            )

    world, not_checked = _world_problems(workspace)
    problems.extend(world)

    # Compiled, never imported: the agent's dependencies and credentials are not here.
    handlers = sorted((workspace / HANDLERS).glob("*.py"))
    for path in [workspace / WORLD_MODULE, *handlers]:
        if path.is_file():
            item = path.relative_to(workspace).as_posix()
            try:
                compile(path.read_text(encoding="utf-8"), item, "exec")
            except (SyntaxError, ValueError, OSError) as exc:
                problems.append(_problem(item, "handler", _failed(exc)))

    try:
        catalogue = load_catalogue(workspace)
    except (OSError, ValueError) as exc:
        return [
            *problems,
            _problem("sub_goals.json", "sub_goal", _failed(exc)),
        ], not_checked
    for one in catalogue.sub_goals:
        problems.extend(
            _problem(one.name, "sub_goal", said) for said in validate_sub_goal(one)
        )
        if one.deterministic():
            try:
                compile(one.check, f"sub_goals/{one.name}", "exec")
            except (SyntaxError, ValueError) as exc:
                problems.append(_problem(one.name, "sub_goal", _failed(exc)))
    manifest = (
        read_manifest(workspace)
        if (workspace / MANIFEST).is_file() and not world
        else {}
    )
    if contract is not None and (manifest.get("tables") or manifest.get("tools")):
        covered = {
            *(manifest.get("tools") or []),
            *(manifest.get("runtime_tools") or []),
        }
        problems.extend(
            _problem(
                name,
                "world",
                "contract tool has no handler; save_world has not saved a world with it",
            )
            for name in sorted(contract.tool_names() - covered)
        )
    return problems, not_checked


def unproved_without_control(workspace: Path) -> list[str]:
    """The note for the suite's cases kept as written because they have no negative control, or none that makes their
    own goal fail: written before those rules, they still run."""
    proofs = load_proofs(workspace)
    keys = sorted(
        one.scenario_key
        for one in load_scenarios(workspace)
        if (proofs.get(one.scenario_key) or {}).get("blocked_reason") == NO_NEGATIVE_CONTROL
    )
    missing = sorted(
        one.scenario_key
        for one in load_scenarios(workspace)
        if (proofs.get(one.scenario_key) or {}).get("blocked_reason") == BlockedReason.CONTROL_MISSES_CASE_GOAL
    )
    said = (
        ["kept as written: no control makes the case's own goal fail, so nothing shows their checks catch it: "
         + ", ".join(missing)]
        if missing
        else []
    )
    if not keys:
        return said
    return said + [
        "kept as written: no negative control, so nothing shows their checks fail a wrong behaviour: "
        + ", ".join(keys)
        + ". Add a wrong behaviour written for each task (the wrong record, the action done twice, or the forbidden "
        "change) that its checks must fail."
    ]


def suite_gate(
    workspace: Path,
    user_draft_keys: set[str],
    *,
    started_with: set[str] | None = None,
    new_sub_goals: list[str] | None = None,
) -> tuple[list[dict], list[str], list[dict]]:
    """Prove every scenario into proofs.json: (problems, not_checked, left_out).

    ``started_with`` is the suite's keys when the turn began; without it the keys proofs.json
    held before this proving stand in for them. ``new_sub_goals`` are the sub-goals the
    environment rebuild added; each one the catalogue defines must be named by a scenario.
    """
    workspace = Path(workspace)
    earlier = load_proofs(workspace)
    catalogue = load_catalogue(workspace)
    tools = _contract_tools(workspace)
    unreadable: list[str] = []
    scenarios = read_all(workspace, unreadable=unreadable)
    if unreadable:
        # Settle which keys left the suite only after every folder can be identified.
        return [
            _problem(name, "scenario_folder", "could not load the saved scenario")
            for name in unreadable
        ], [], []
    present = {one.scenario_key for one in scenarios}
    before = set(earlier) if started_with is None else set(started_with)
    left_out = [
        {
            "key": key,
            "why": _cut(str((earlier.get(key) or {}).get("why") or "dropped")),
        }
        for key in sorted(before - present)
    ]
    problems: list[dict] = []
    not_checked: list[str] = []
    total = len(scenarios)
    for index, scenario in enumerate(scenarios, start=1):
        report_progress(f"checking {index} of {total}")
        key = scenario.scenario_key
        # prove() skips names the catalogue lacks, so it would hold on what is left.
        said = scenario_problems(scenario, catalogue.names(), tools)
        if not scenario.sub_goals:
            said.append("no sub_goals: nothing would be graded")
        if said:
            why = "; ".join(said)
            record_unprovable(workspace, key, why)
            if key in user_draft_keys:
                not_checked.append(key)
            else:
                problems.append(_problem(key, "scenario", why))
            continue
        try:
            # A case written or edited this turn was judged by its submit; here each is proved as it stands.
            proof = prove(
                scenario, catalogue, workspace, case_goals=distinctive_goals(scenario, scenarios), as_written=True
            )
        except Exception as exc:  # noqa: BLE001 - a scenario that cannot be proved is the finding
            record_unprovable(workspace, key, type(exc).__name__)
            holds, why = False, type(exc).__name__
        else:
            record_proof(workspace, key, proof, solution_steps=len(scenario.solution))
            # The rule a submit keeps a case by: a case the rebuild keeps with a proof a submit would refuse (a
            # control its checks pass, a leaked answer) is a problem, however it held before. One written before a
            # rule existed (no control at all, or a control that misses its own goal) stays and runs, kept as written
            # with a note (`unproved_without_control`), so an older suite still rebuilds and runs.
            refused = refuses_keeping(proof) and proof.blocked_reason() not in KEPT_THROUGH_REBUILD
            if proof.deferred and not proof.broken and not refused:
                # Only the live runtime can prove it; that is not a failure.
                not_checked.append(key)
                continue
            holds, why = not refused, ("" if not refused else proof.why())
        if holds:
            continue
        if key in user_draft_keys:
            not_checked.append(key)
        else:
            problems.append(_problem(key, "scenario", why))
    unnamed = set(unused_sub_goals(catalogue, scenarios))
    problems.extend(
        _problem(
            name, "sub_goal", "added by the environment rebuild; no scenario names it"
        )
        for name in new_sub_goals or []
        if name in catalogue.names() and name in unnamed
    )
    return problems, not_checked, left_out


def source_review_stale(source: Path, workspace: Path) -> list[str]:
    """Warnings for source-review evidence the agent's source no longer contains."""
    try:
        review = json.loads((Path(workspace) / ARTIFACT).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    checks = review.get("checks") if isinstance(review, dict) else None
    if not isinstance(checks, list) or not checks:
        return []
    if not Path(source).is_dir():
        return ["source not available; source review not re-checked"]
    files = source_files(Path(source))
    warnings = []
    for check in checks:
        try:
            validate_evidence(check, files)
        except (ValueError, AttributeError, TypeError):
            # Names only: a quote is source text and stays out of the result.
            paths = sorted(
                {str(one.get("path", "")) for one in check.get("evidence") or []}
            )
            warnings.append(
                f"source review is out of date: {check.get('name') or 'a check'} quotes "
                f"{', '.join(paths) or 'a file'}, which no longer holds the quoted line"
            )
    return warnings


def _invariant_world(workspace: Path, scenario: Scenario | None) -> Any:
    """The saved world, after ``scenario``'s setup when there is one; None if it cannot open."""
    try:
        if scenario is None:
            world = restore(workspace)
        else:
            world, applied, _ = prepared(scenario, workspace)
            if not applied.ok:
                world.close()
                return None
        world.connection.create_function("regexp", 2, sqlite_regexp)
    except Exception:  # noqa: BLE001 - a world that cannot open leaves the check unrun
        return None
    return world


def invariant_problems(
    workspace: Path, source: Path | None, *, stage: str = ENVIRONMENT
) -> tuple[list[dict], list[str]]:
    """Saved source-data invariants the saved world breaks: (problems, not_checked).

    As certify runs them: checks quoting a line the source no longer has are skipped (certify
    drops them). Unscoped checks run on the saved world and after every scenario's setup;
    scoped checks run only after the named scenarios' setups.
    Their Postgres is rewritten for SQLite; what SQLite still cannot run is not checked.
    """
    workspace = Path(workspace)
    try:
        review = json.loads((workspace / ARTIFACT).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], []
    checks = review.get("checks") if isinstance(review, dict) else None
    if not isinstance(checks, list) or not (workspace / MANIFEST).is_file():
        return [], []
    files = source_files(Path(source)) if source and Path(source).is_dir() else None
    scenarios = {one.scenario_key: one for one in load_scenarios(workspace)}
    pending = []
    for check in checks:
        if files is not None:
            try:
                validate_evidence(check, files)
            except (ValueError, AttributeError, TypeError):
                continue
        pending.append(check)

    problems: list[dict] = []
    unrun: list[str] = []
    for key, scenario in [(None, None), *scenarios.items()]:
        applicable = [
            check for check in pending if not check.get("scenarios") or key in check["scenarios"]
        ]
        if not applicable:
            continue
        world = _invariant_world(workspace, scenario)
        try:
            for check in applicable:
                name = str(check.get("name") or "a check")
                if world is None:
                    unrun.append(name)
                    continue
                try:
                    sql = sqlite_dialect(str(check["violations_sql"]))
                    rows = world.store.query(sql, ())
                except Exception:  # noqa: BLE001 - SQL SQLite cannot run is not checked
                    unrun.append(name)
                    continue
                if rows:
                    after = f" after {key}'s setup" if key is not None else ""
                    if key is not None:
                        remedy = (
                            f"Change {key}'s setup so the world meets this invariant. "
                            "If the invariant is out of date, revise it in an environment "
                            "update with revise_invariant."
                        )
                    elif stage == SUITE:
                        remedy = (
                            "The saved world needs an environment update: fix the data or, "
                            "if the invariant is out of date, revise it with revise_invariant."
                        )
                    else:
                        remedy = (
                            "Fix the data, or if it pins the agent's old seed, "
                            "revise or drop it with revise_invariant."
                        )
                    problems.append(
                        _problem(
                            name,
                            "invariant",
                            "the saved world breaks this source-data invariant "
                            f"({len(rows)} violating rows{after}). {remedy}",
                        )
                    )
                    pending.remove(check)
        finally:
            if world is not None:
                world.close()
    if not unrun:
        return problems, []
    said = "source-data invariants SQLite cannot run: " + ", ".join(
        dict.fromkeys(unrun)
    )
    return problems, [_cut(said)]


def seed_row_problems(workspace: Path, source: Path | None) -> list[dict]:
    """Rows the agent's current seed inserts that the saved SQLite world lacks.

    Each names the world checks and source invariants that read the table, since one that keeps
    it empty pins an older seed and has to be rewritten with the rows.
    """
    workspace = Path(workspace)
    database = workspace / DATABASE
    if source is None or not Path(source).is_dir() or not database.is_file():
        return []
    manifest = read_manifest(workspace) if (workspace / MANIFEST).is_file() else {}
    if str(manifest.get("store") or "sqlite") != "sqlite":
        return []
    try:
        connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
        try:
            missing = missing_seed_rows(
                connection, Path(source), saved_folder(workspace)
            )
        finally:
            connection.close()
    except sqlite3.Error:
        return []
    checks = dict(manifest.get("world_checks") or {})
    try:
        review = json.loads((workspace / ARTIFACT).read_text(encoding="utf-8"))
        invariants = {
            str(one.get("name")): str(one.get("violations_sql") or "")
            for one in review.get("checks") or []
        }
    except (OSError, ValueError, AttributeError):
        invariants = {}

    def reading(codes: dict, table: str) -> str:
        return ", ".join(
            name
            for name, code in sorted(codes.items())
            if re.search(rf"\b{re.escape(table)}\b", str(code), re.IGNORECASE)
        )

    problems = []
    for table, (column, keys, files) in sorted(missing.items()):
        pins, held = reading(checks, table), reading(invariants, table)
        problems.append(
            _problem(
                table,
                "seed",
                f"the agent's seed ({', '.join(files)}) inserts {table} rows the saved world "
                f"lacks: {f'{column} ' if column else ''}{', '.join(keys[:5])}. Seed them as "
                "the seed has them, even if the facts do not list them as changed."
                + (
                    " Rewrite a world check that keeps them out with add_world_check, citing "
                    f"the seed; these read {table}: {pins}."
                    if pins
                    else ""
                )
                + (
                    " Revise a source invariant that forbids them with revise_invariant; "
                    f"these read {table}: {held}."
                    if held
                    else ""
                ),
            )
        )
    return problems


def drop_stale_tool_references(workspace: Path) -> list[str]:
    """Drop the contract's references to tools it no longer has, and say which went."""
    try:
        contract = load_contract(workspace)
    except (OSError, ValueError):
        return []
    dropped = drop_tool_references(contract) if contract is not None else []
    if not dropped:
        return []
    _persist(contract, Path(workspace))
    return ["contract named tools it no longer has; dropped: " + ", ".join(dropped)]


def write_result(
    workspace: Path,
    *,
    nudge_id: str,
    stage: str,
    changed: bool,
    notes: str,
    problems: list[dict],
    warnings: list[str],
    not_checked: list[str],
    left_out: list[dict],
    restored: list[dict] | None = None,
    restore_failed: list[dict] | None = None,
) -> None:
    """Write the result the platform lands; the last write wins.

    ``restored`` are the dropped scenarios this rebuild put back and proved; ``restore_failed``
    those it could not, each with why.
    """
    notes = _cut(notes, _NOTES_MAX)
    used = _size(notes) + 1024
    listed: dict[str, list[Any]] = {}
    dropped = 0
    for name, items in (
        ("problems", problems),
        ("warnings", warnings),
        ("not_checked", not_checked),
        ("left_out", left_out),
        ("restored", restored or []),
        ("restore_failed", restore_failed or []),
    ):
        listed[name] = []
        for item in items[:_LISTED_MAX]:
            size = _size(item) + 64
            if used + size > _RESULT_BUDGET:
                dropped += 1
                continue
            used += size
            listed[name].append(item)
    if dropped:
        # First, as the platform keeps only the start of the notes.
        notes = f"({dropped} check items left out: the result file is full.)\n\n{notes}"
    body = {
        "nudge_id": nudge_id,
        "stage": stage,
        "changed": bool(changed),
        "notes": notes,
        "checks": {
            "passed": not problems,
            "problems": listed["problems"],
            "warnings": listed["warnings"],
            "not_checked": listed["not_checked"],
        },
        "left_out": listed["left_out"],
        "restored": listed["restored"],
        "restore_failed": listed["restore_failed"],
    }
    target = Path(workspace) / NUDGE_RESULT
    temporary = target.with_name(target.name + ".tmp")
    temporary.write_text(
        json.dumps(body, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    temporary.replace(target)


def report_update(
    workspace: Path,
    *,
    nudge: dict[str, Any],
    changed: bool,
    notes: str,
    source: Path | None = None,
    started_with: set[str] | None = None,
    world: Mapping[str, Any] | None = None,
    invariants: Mapping[str, str] | None = None,
    before: Mapping[str, Mapping[str, Any]] | None = None,
    restored: Mapping[str, Mapping[str, Any]] | None = None,
    unrestorable: list[str] | None = None,
) -> dict[str, Any]:
    """Run the stage gate and write the result file. ``nudge`` is the command payload.

    ``before`` is each scenario's content when a suite turn began: one it no longer holds because a
    capability it needs is gone is recorded as dropped. ``restored`` are the dropped scenarios the
    turn put back, settled here; ``unrestorable`` those it could not put back.

    ``world`` is the turn's world tracking: world changes not yet saved fail the gate.
    ``started_with`` is what the piece held when the turn began: its scenario keys (suite) or
    its contract's tools (environment).
    ``invariants`` are the source-data invariants this turn changed, each with how.
    """
    # A gate that raises leaves no result rather than an earlier one.
    (Path(workspace) / NUDGE_RESULT).unlink(missing_ok=True)
    stage = str(nudge.get("stage") or "")
    warnings: list[str] = []
    left_out: list[dict] = []
    restored_rows: list[dict] = []
    restore_failed: list[dict] = []
    if stage == ENVIRONMENT:
        problems, not_checked = environment_gate(workspace)
        if "world" not in not_checked:
            broken, unrun = invariant_problems(workspace, source)
            problems += broken
            not_checked += unrun
        if world and world.get("unsaved"):
            problems.append(
                _problem(
                    "world",
                    "world",
                    "world changes are not saved: save_world has not succeeded since "
                    "they were made",
                )
            )
        if source is not None:
            warnings = source_review_stale(source, workspace)
            problems.extend(seed_row_problems(workspace, source))
        warnings.extend(drop_stale_tool_references(workspace))
        if started_with is not None:
            try:
                catalogue = load_catalogue(workspace)
            except (OSError, ValueError):
                catalogue = Catalogue()  # environment_gate reports it
            warnings.extend(
                f"tool {name} was added and no sub-goal names it: check one covers it"
                for name in _untested_tools(
                    _contract_tools(workspace) - started_with, catalogue
                )
            )
        if world and world.get("checks"):
            warnings.append(
                "world checks changed: "
                + ", ".join(
                    f"{name} (cites {path})" if path else f"{name} (uncited: no source)"
                    for name, path in sorted(world["checks"].items())
                )
            )
        if invariants:
            warnings.append(
                "source-data invariants changed: "
                + ", ".join(
                    f"{name} ({how})" for name, how in sorted(invariants.items())
                )
            )
    else:
        problems, not_checked, left_out = suite_gate(
            workspace,
            set(nudge.get("user_draft_keys") or []),
            started_with=started_with,
            new_sub_goals=list(nudge.get("new_sub_goals") or []),
        )
        if not any(one["kind"] == "scenario_folder" for one in problems):
            problems, left_out, restored_rows, restore_failed = _settle_drops(
                workspace,
                nudge,
                problems,
                left_out,
                before=before,
                restored=restored or {},
                unrestorable=unrestorable or [],
            )
            broken, unrun = invariant_problems(workspace, source, stage=SUITE)
            problems += broken
            not_checked += unrun
            warnings.extend(unproved_without_control(workspace))
    write_result(
        workspace,
        nudge_id=str(nudge.get("nudge_id") or ""),
        stage=stage,
        changed=changed,
        notes=notes,
        problems=problems,
        warnings=warnings,
        not_checked=not_checked,
        left_out=left_out,
        restored=restored_rows,
        restore_failed=restore_failed,
    )
    return {
        "passed": not problems,
        "problems": problems,
        "warnings": warnings,
        "not_checked": not_checked,
        "left_out": left_out,
        "restored": restored_rows,
        "restore_failed": restore_failed,
    }


def _settle_drops(
    workspace: Path,
    nudge: Mapping[str, Any],
    problems: list[dict],
    left_out: list[dict],
    *,
    before: Mapping[str, Mapping[str, Any]] | None,
    restored: Mapping[str, Mapping[str, Any]],
    unrestorable: list[str],
) -> tuple[list[dict], list[dict], list[dict], list[dict]]:
    """Settle a suite turn's restores and record its drops for a missing capability:
    (problems, left_out, restored, restore_failed).

    A restored scenario that did not prove leaves the suite again; its problem becomes a failed
    restore rather than failing the rebuild.
    """
    present = {one.scenario_key for one in load_scenarios(workspace)}
    done: list[dict] = []
    failed: list[dict] = []
    if restored:
        done, failed, problems = drops.finish_restore(
            workspace, restored, problems, present, load_proofs(workspace)
        )
        out = {one["key"] for one in failed}
        if out & present:
            catalogue = load_catalogue(workspace)
            write_scenarios(
                [one for one in load_scenarios(workspace) if one.scenario_key not in out],
                workspace,
                catalogue,
            )
            present -= out
    failed += drops.failed_restores(workspace, unrestorable)
    if before is not None:
        labels = nudge.get("base_labels") or {}
        recorded = drops.record_drops(
            workspace,
            before,
            present,
            tools=_contract_tools(workspace),
            sub_goals=load_catalogue(workspace).names(),
            agent_version=str(nudge.get("agent_label") or ""),
            suite_version=str(labels.get("suite") or "") if isinstance(labels, Mapping) else "",
        )
        left_out = [
            {**one, "why": _cut(recorded[one["key"]]["reason"])}
            if one.get("key") in recorded
            else one
            for one in left_out
        ]
    failed = [{"key": one["key"], "why": _cut(one["why"])} for one in failed]
    return problems, left_out, done, failed


def rename_refusal(workspace: Path, payload: dict[str, Any]) -> str:
    """Why a submitted scenario renames one already in the suite, or "" when it does not."""
    name = str(payload.get("name") or "").strip()
    key = str(payload.get("scenario_key") or "").strip() or scenario_slug(name)
    for one in load_scenarios(workspace):
        if one.scenario_key == key and one.name != name:
            return f"Not kept: {name} would rename {one.name}. A rebuild never renames a scenario."
        if one.name == name and one.scenario_key != key:
            return f"Not kept: {name} would change its key. A rebuild never renames a scenario."
    return ""


def aim_refusal(args: dict[str, Any], floor: int, suite: int) -> str:
    """Why this aim_for would loosen the suite's limits in a rebuild, or ""."""
    if any(value for key, value in args.items() if key != "count"):
        return "Not set: a rebuild only raises the count with aim_for."
    count = int(args.get("count") or 0)
    if count < floor or count > suite + REBUILD_ADDS_AT_MOST:
        return (
            f"Not set: aim between {floor} and {suite + REBUILD_ADDS_AT_MOST}, "
            "the suite plus what this turn adds."
        )
    return ""


def guard_renames(server: ToolServer, workspace: Path) -> ToolServer:
    """The same server, with ``submit_scenario`` refusing renames and ``aim_for`` only
    raising the count (suite nudge turns)."""
    floor = max(len(load_scenarios(workspace)), 1)
    tools = []
    for one in server.tools:
        if one.name == "aim_for":
            aim = one.handler

            async def aimed(args: dict[str, Any], _aim=aim) -> dict[str, Any]:
                said = aim_refusal(args, floor, len(load_scenarios(workspace)))
                if said:
                    return _err(said)
                return await _aim(args)

            one = replace(one, handler=aimed)
        if one.name == "submit_scenario":
            submit = one.handler

            async def guarded(args: dict[str, Any], _submit=submit) -> dict[str, Any]:
                said = rename_refusal(workspace, args) or drops.submit_refusal(
                    workspace,
                    args,
                    {one.scenario_key for one in load_scenarios(workspace)},
                )
                if said:
                    return _err(said)
                return await _submit(args)

            one = replace(one, handler=guarded)
        tools.append(one)
    return tool_server(name=server.name, version=server.version, tools=tools)


def citation_refusal(
    args: dict[str, Any], source: Path | None, folder: str = ""
) -> str:
    """Why this world check edit does not cite the agent's source, or ""."""
    if source is None or not Path(source).is_dir():
        return "Not changed: the agent's source is not here to cite."
    try:
        validate_evidence(
            {
                "name": str(args.get("name") or ""),
                "violations_sql": str(args.get("code") or ""),
                "evidence": [
                    {
                        "path": str(args.get("source_path") or ""),
                        "quote": str(args.get("source_quote") or ""),
                    }
                ],
            },
            source_files(Path(source), folder),
        )
    except ValueError as exc:
        return f"Not changed: {exc}. Cite the agent's changed source, such as its seed."
    return ""


def cite_world_checks(
    one: ToolSpec, held: dict[str, Any], source: Path | None, folder: str = ""
) -> ToolSpec:
    """``add_world_check`` that refuses an edit not citing the agent's source, and records the
    cited file in ``held["checks"]`` (environment nudge turns). An agent with no source here
    (a provider or remote agent) has nothing to cite: its edits are kept uncited."""
    add = one.handler

    async def cited(args: dict[str, Any]) -> dict[str, Any]:
        # A provider or remote agent's sandbox holds an empty source folder.
        citable = source is not None and any(
            path.is_file() for path in Path(source).rglob("*")
        )
        said = citation_refusal(args, source, folder) if citable else ""
        if said:
            return _err(said)
        result = await add(args)
        if not result.get("is_error"):
            held.setdefault("checks", {})[str(args.get("name") or "")] = (
                str(args.get("source_path") or "") if citable else ""
            )
        return result

    return replace(
        one,
        handler=cited,
        description=one.description
        + " In a rebuild, only to follow the agent's changed source: `source_path` is the "
        "file, `source_quote` a line of it (20+ characters), such as the new seed row. "
        "Without the agent's source here, leave both out.",
        input_schema=schema(
            {
                "name": str,
                "code": str,
                "what": str,
                "source_path": str,
                "source_quote": str,
            },
            ["name", "code"],
        ),
    )


def revise_invariant(workspace: Path, args: dict[str, Any], source: Path | None) -> str:
    """Revise or drop one saved source-data invariant, citing the agent's source: what was
    done, or why not."""
    path = Path(workspace) / ARTIFACT
    try:
        review = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "Not changed: this environment has no source-data invariants."
    checks = review.get("checks") if isinstance(review, dict) else None
    name = str(args.get("name") or "").strip()
    held = next(
        (
            one
            for one in checks or []
            if isinstance(one, dict) and one.get("name") == name
        ),
        None,
    )
    if held is None:
        return f"Not changed: no source-data invariant is named {name!r}."
    sql = str(args.get("violations_sql") or "").strip() or str(
        held.get("violations_sql") or ""
    )
    folder = saved_folder(workspace)
    said = citation_refusal({**args, "code": sql}, source, folder)
    if said:
        return said
    cites = str(args.get("source_path") or "")
    if args.get("drop"):
        if len(checks) == 1:
            return (
                "Not changed: certify needs one invariant at least; revise it instead."
            )
        kept = [one for one in checks if one is not held]
        done = f"dropped, cites {cites}"
    else:
        revised = validate_evidence(
            {
                "name": name,
                "violations_sql": sql,
                "evidence": [
                    {"path": cites, "quote": str(args.get("source_quote") or "")}
                ],
                "scenarios": held.get("scenarios") or [],
            },
            # The citation was checked against the folder above; this only records the file.
            {cites: Path(source).resolve() / cites},
        )
        kept = [revised if one is held else one for one in checks]
        done = f"revised, cites {cites}"
    path.write_text(
        json.dumps({**review, "checks": kept}, indent=2) + "\n", encoding="utf-8"
    )
    return done


def track_world(
    server: ToolServer,
    held: dict[str, Any],
    source: Path | None = None,
    folder: str = "",
) -> ToolServer:
    """The same world server, recording in ``held["unsaved"]`` whether a world change has been
    made since the last successful save_world (environment nudge turns). A world check edit
    has to cite ``source``, the agent's source, when it holds any file; with a ``folder``,
    only a file of that agent or of the folders above it."""
    tools = []
    for one in server.tools:
        if one.name == "add_world_check":
            one = cite_world_checks(one, held, source, folder)
        if one.name in WORLD_WRITES or one.name == "save_world":
            call = one.handler

            async def tracked(
                args: dict[str, Any], _call=call, _name=one.name
            ) -> dict[str, Any]:
                result = await _call(args)
                if not result.get("is_error"):
                    held["unsaved"] = _name != "save_world"
                return result

            one = replace(one, handler=tracked)
        tools.append(one)
    return tool_server(name=server.name, version=server.version, tools=tools)


def nudge_server(
    workspace: Path,
    nudge: dict[str, Any],
    *,
    source: Path | None = None,
    catalogue: Catalogue | None = None,
    kept: list[Scenario] | None = None,
    reported: dict[str, Any] | None = None,
    world: dict[str, Any] | None = None,
    progress_factory: Callable[[], AsyncProgressBridge] | None = None,
    report_guard: StepGuard | None = None,
) -> ToolServer:
    """``retire_sub_goal`` and ``report_update`` for one nudge turn.

    ``catalogue`` and ``kept`` are the ones the session's scenario server holds. ``kept`` must be
    its whole list: saving it removes every scenario folder it does not name. ``reported``
    receives each report_update's arguments, so the turn can run the gate again at its end.
    ``world`` is the dict ``track_world`` keeps for this turn.
    """
    workspace = Path(workspace)
    stage = str(nudge.get("stage") or "")
    invariants: dict[str, str] = {}
    started_with = (
        {
            one.scenario_key
            for one in (kept if kept is not None else load_scenarios(workspace))
        }
        if stage == SUITE
        else _contract_tools(workspace)
        if stage == ENVIRONMENT
        else None
    )
    before: dict[str, dict[str, Any]] | None = None
    restored: dict[str, dict[str, Any]] = {}
    unrestorable: list[str] = []
    if stage == SUITE:
        suite = kept if kept is not None else load_scenarios(workspace)
        before = {one.scenario_key: one.model_dump(mode="json") for one in suite}
        held = catalogue if catalogue is not None else load_catalogue(workspace)
        restored, refused = drops.restore(
            workspace, suite, tools=_contract_tools(workspace), sub_goals=held.names()
        )
        unrestorable = sorted(refused)
        if restored:
            write_scenarios(suite, workspace, held)

    @tool(
        "retire_sub_goal",
        "Retire a sub-goal instead of renaming it. In the environment stage it leaves the "
        "catalogue; in the suite stage it is dropped from every scenario naming it, once the "
        "environment no longer defines it. Say why.",
        schema({"name": str, "why": str}, ["name", "why"]),
    )
    async def retire(args: dict[str, Any]) -> dict[str, Any]:
        said = retire_sub_goal(
            workspace,
            str(args.get("name") or ""),
            str(args.get("why") or ""),
            stage=stage,
            catalogue=catalogue,
            kept=kept,
        )
        return _err(said) if said.startswith("Not retired") else _ok(said)

    guard = report_guard if report_guard is not None else StepGuard("suite update check")

    @tool(
        "report_update",
        "End the update with this. Runs this stage's checks and records what changed; fix what "
        "it reports and call it again. `changed` is false when nothing needed to change.",
        schema({"changed": bool, "notes": str}, ["changed", "notes"]),
    )
    @with_tool_timeout(
        "Checking updated suite",
        hint="Fix or drop any scenario that hangs and call report_update again.",
    )
    async def report(args: dict[str, Any]) -> dict[str, Any]:
        done = {
            "changed": bool(args.get("changed")),
            "notes": str(args.get("notes") or ""),
            "source": source,
            "started_with": started_with,
            "world": world,
            "invariants": invariants,
            "before": before,
            "restored": restored,
            "unrestorable": unrestorable,
        }
        suite_count = len(kept) if kept is not None else len(before or {})
        try:
            result = await run_blocking_with_progress(
                report_update,
                workspace,
                nudge=nudge,
                max_duration_seconds=suite_budget_seconds(suite_count),
                progress_factory=progress_factory,
                keepalive_message="checking updated suite",
                guard=guard,
                **done,
            )
        except StepAbandonedError as exc:
            write_retryable_timeout_failure(workspace, code="step_abandoned", message=str(exc))
            return tool_error_result(str(exc))
        if kept is not None and result["restore_failed"]:
            # Saving the session's list again must not bring a failed restore back.
            out = {one["key"] for one in result["restore_failed"]}
            kept[:] = [one for one in kept if one.scenario_key not in out]
        if reported is not None:
            reported.update(done)
        said = json.dumps(result, indent=1)
        return _ok(said) if result["passed"] else _err(said)

    @tool(
        "revise_invariant",
        "Revise or drop a source-data invariant (source-data-invariants.json: SQL that certify "
        "runs on the seeded world) that pins the agent's old seed. `violations_sql` replaces "
        "its SELECT (empty keeps it); `drop` removes it. Only to follow the agent's changed "
        "source: `source_path` is the file, `source_quote` a line of it (20+ characters), such "
        "as the new seed row.",
        schema(
            {
                "name": str,
                "violations_sql": str,
                "drop": bool,
                "source_path": str,
                "source_quote": str,
            },
            ["name", "source_path", "source_quote"],
        ),
    )
    async def revise(args: dict[str, Any]) -> dict[str, Any]:
        said = revise_invariant(workspace, args, source)
        if said.startswith("Not changed"):
            return _err(said)
        invariants[str(args.get("name") or "").strip()] = said
        return _ok(f"{args.get('name')} {said}")

    tools = [retire, report]
    if stage == ENVIRONMENT:
        tools.append(revise)
    return tool_server(name=NUDGE_SERVER, tools=tools)


_USAGE_TOTALS = ("tokens_in", "tokens_out", "tokens_cached")


def usage_delta(before: dict, after: dict) -> dict:
    """What one turn spent, from two ``spend.snapshot()`` readings."""

    def by_stage(reading: dict) -> dict[str, dict]:
        return {str(one.get("stage")): one for one in reading.get("stages") or []}

    earlier, later = by_stage(before), by_stage(after)
    delta: dict[str, Any] = {
        field: sum(
            max(
                0, int(one.get(field) or 0) - int(earlier.get(name, {}).get(field) or 0)
            )
            for name, one in later.items()
        )
        for field in _USAGE_TOTALS
    }
    delta["usd"] = round(
        max(
            0.0,
            float(after.get("total_usd") or 0) - float(before.get("total_usd") or 0),
        ),
        6,
    )
    delta["unpriced_turns"] = max(
        0,
        int(after.get("unpriced_turns") or 0) - int(before.get("unpriced_turns") or 0),
    )
    # Only the models this turn called: each one whose count rose since ``before``.
    delta["models"] = sorted(
        {
            model
            for name, one in later.items()
            for model, count in (one.get("model_turns") or {}).items()
            if int(count or 0)
            > int((earlier.get(name, {}).get("model_turns") or {}).get(model) or 0)
        }
    )
    return delta
