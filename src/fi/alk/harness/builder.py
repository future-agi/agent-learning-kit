"""One agent for a built environment, with every tool and every skill, and no stages.

The staged conversation opens one stage at a time and hands a request between them as a string, so
a question about runs met a session that could not see scenarios and an edit met one that never
saw the proposal. Here one session holds the whole environment: it reads the contract, the world,
the agent's own source, every scenario and every run, picks the method it needs as a skill, and
changes the environment only through the tools that prove each change.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from .backends import (
    ASK_TOOL,
    DELEGATE_TOOL,
    FILE_TOOLS,
    SessionSpec,
    ToolServer,
    tool,
    tool_server,
)
from .actors import SEED_RECORDS_CONTEXT_ONLY, knowledge_roles, seed_records_loaded
from .catalogue import Catalogue
from .config import SKILLS_ROOT, chosen_model, discovered_skills, load_skill
from .contract import SYNTHETIC_MODALITIES, AgentContract
from .scenario import Scenario, voicemail_enabled
from .scenario_tools import (
    MATERIALIZATION_SERVER,
    SCENARIO_SERVER,
    attached_tools,
    load_scenarios,
    materialization_tool_server,
    materialized_helper_server,
    scenario_tools,
    world_summary,
)
from .source_folder import contract_folder
from .scenarios import (
    contract_flags,
    materialized_authoring_protocol,
    synthetic_modality_of,
    writer_worker,
)
from .session import Stage
from .tools import TOOL_ENTRY_SCHEMA, module_problems, schema
from .proofs import load_shown_proofs, proof_key, record_proof, status_lines, utc_stamp
from .progress import (
    AsyncProgressBridge,
    active_progress,
    report_progress,
    run_blocking_with_progress,
    suite_budget_seconds,
    with_tool_timeout,
)

if TYPE_CHECKING:
    from .reviewed_build import ReviewedBuild

BUILDER = "builder"
BIND_AGENT = "bind-agent"
# A design session's own skill: its system prompt in place of the builder's (`fi.alk.harness.design`).
DESIGNER = "design-environment"
KNOWLEDGE_SERVER = "knowledge"
BUILDER_TURNS = 200

# A session's own skill is its system prompt; every other skill is loaded when needed.
_NOT_LOADABLE = {BUILDER, DESIGNER}


def _description(path: Path) -> str:
    head = path.read_text(encoding="utf-8").split("---")
    if len(head) > 2:
        for line in head[1].splitlines():
            if line.strip().lower().startswith("description:"):
                return line.split(":", 1)[1].strip()
    return ""


def skill_index() -> dict[str, str]:
    """Every loadable skill and knowledge topic by name, with its own description."""
    found: dict[str, str] = {}
    for path in sorted(SKILLS_ROOT.glob("*/SKILL.md")):
        if path.parent.name not in _NOT_LOADABLE:
            found[path.parent.name] = _description(path)
        for topic in sorted((path.parent / "topics").glob("*.md")):
            found[f"{path.parent.name}/{topic.stem}"] = _description(topic)
    return found


def _skill_text(name: str) -> str:
    if "/" in name:
        folder, topic = name.split("/", 1)
        return (SKILLS_ROOT / folder / "topics" / f"{topic}.md").read_text(encoding="utf-8")
    return load_skill(name, preamble=False)


def _ok(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def _err(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "is_error": True}


def knowledge_server(contract: AgentContract | None, destination: Path) -> ToolServer:
    """Skills, the platform's offered values, and how this environment was built."""
    index = skill_index()

    @tool(
        "read_skill",
        "Load one skill or knowledge topic by name. Load the method a task needs before doing it, "
        "and the topic a question is about before answering it. Names are listed in your "
        "instructions under 'What you know'.",
        schema({"name": str}, ["name"]),
    )
    async def read_skill(args: dict[str, Any]) -> dict[str, Any]:
        name = str(args.get("name") or "").strip()
        if name not in index:
            return _err(f"no skill called {name!r}. Available: {', '.join(index)}")
        text = _skill_text(name)
        if name in {"write-scenarios", "plan-suite"} and contract is not None:
            text += discovered_skills(
                modality=synthetic_modality_of(contract) or contract.modality,
                voicemail="on" if voicemail_enabled() else "off",
                conversational="yes" if contract.conversational else "no",
                **contract_flags(contract),
            )
        return _ok(text)

    @tool(
        "offered_values",
        "The values the platform actually offers for a caller: accents, languages, genders, age "
        "groups, personalities, communication styles, locations, occupations, and the background "
        "noise places. A value not listed here does not exist on the platform; say so rather than "
        "promising it.",
        schema({}, []),
    )
    async def offered_values(_args: dict[str, Any]) -> dict[str, Any]:
        from .background_noise import places
        from .persona_guides import vocabulary

        return _ok(
            json.dumps(
                {"persona": vocabulary(), "background_noise_places": sorted(places())},
                indent=1,
                sort_keys=True,
            )
        )

    @tool(
        "read_build_log",
        "How this environment was built: the events its build recorded, oldest first, one page at "
        "a time. Use it to answer how something was decided or why a step failed or was repaired.",
        schema({"page": int, "contains": str}, []),
    )
    async def read_build_log(args: dict[str, Any]) -> dict[str, Any]:
        path = destination / "harness-events.jsonl"
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return _ok("This environment kept no build log.")
        wanted = str(args.get("contains") or "").strip().lower()
        events = []
        for line in lines:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            said = json.dumps(event.get("payload") or {}, sort_keys=True)[:400]
            kind = event.get("type") or event.get("event_type")
            entry = f"{kind}: {said}"
            if not wanted or wanted in entry.lower():
                events.append(entry)
        size = 60
        page = max(1, int(args.get("page") or 1))
        shown = events[(page - 1) * size : page * size]
        pages = -(-len(events) // size)
        return _ok(f"{len(events)} events, page {page} of {max(pages, 1)}\n" + "\n".join(shown))

    return tool_server(
        name=KNOWLEDGE_SERVER, tools=[read_skill, offered_values, read_build_log]
    )


def tab_lines(tab: dict[str, Any]) -> list[str]:
    """The Scenarios tab's counts and each row's state with its reason, as the platform sent them; nothing when it
    sent none."""
    lines = []
    counts = tab.get("counts")
    if isinstance(counts, dict):
        lines.append(
            "On the Scenarios tab: "
            + ", ".join(
                f"{int(counts.get(key) or 0)} {label}"
                for key, label in (("proved", "proved"), ("kept_as_written", "kept as written"), ("not_proved", "not proved"))
            )
            + "."
        )
    for row in tab.get("rows") or []:
        life = row.get("lifecycle") if isinstance(row, dict) else None
        if not isinstance(life, dict):
            continue
        reason = str(life.get("reason_text") or "").strip()
        lines.append(f"#{row.get('number')} {row.get('name')}: {life.get('state')}" + (f" ({reason})" if reason else ""))
    return lines


def suite_server(
    out: Path,
    kept: list,
    contract: AgentContract | None = None,
    source_root: Path | None = None,
    sealed: bool = True,
    postgres_proof: Callable[[Any, Any], str] | None = None,
    tab_status: Callable[[list[str]], Awaitable[dict[str, Any]]] | None = None,
    progress_factory: Callable[[], AsyncProgressBridge] | None = None,
    require_tool_entrypoints: bool = False,
    include_chat_suite_tools: bool = True,
) -> ToolServer:
    """Whole-suite operations the single-scenario tools would take one call per scenario to do. ``tab_status`` reads
    the Scenarios tab's own states where the platform can be asked: its counts, and the rows of the scenarios
    named (all of the first page when none are), each with its `lifecycle`. ``postgres_proof`` proves the scenarios
    that call attached servers' tools, as submitting does."""
    # Proofs made from here on are this chat's own; older ones may not be what the Scenarios tab shows.
    opened_at = utc_stamp()
    from .catalogue import load_catalogue
    from .prove import prove
    from .scenario_tools import write_scenarios


    @tool(
        "drop_scenarios",
        "Remove several scenarios at once, by exact name. Resolve numbers or a description to names "
        "with find_scenarios first. Says which names were removed and which were not found.",
        schema({"names": {"type": "array", "items": {"type": "string"}}}, ["names"]),
    )
    async def drop_scenarios(args: dict[str, Any]) -> dict[str, Any]:
        wanted = {str(one).strip() for one in args.get("names") or [] if str(one).strip()}
        present = {one.name for one in kept}
        gone = sorted(wanted & present)
        missing = sorted(wanted - present)
        if not gone:
            return _err(f"none of these is in the suite: {', '.join(missing)}")
        if len(gone) == len(kept):
            return _err("that would remove every scenario; an environment keeps at least one")
        keys = {one.name: one.scenario_key for one in kept if one.name in wanted}
        kept[:] = [one for one in kept if one.name not in wanted]
        write_scenarios(kept, out, load_catalogue(out))
        return _ok(
            f"dropped {len(gone)}: {', '.join(f'{name} (scenario_key {keys[name]})' for name in gone)}. "
            f"{len(kept)} left"
            + (f". Not found: {', '.join(missing)}" if missing else "")
            + '. To restore one as it was, submit it with its scenario_key and restored_from {"key": its scenario_key}:'
            " it takes that key back, and its history with it"
        )

    @tool(
        "prove_scenarios",
        "Run the three gates (ready, solvable, not vacuous) again on existing scenarios by name, "
        "without changing them, and report each one's result.",
        schema({"names": {"type": "array", "items": {"type": "string"}}}, ["names"]),
    )
    @with_tool_timeout(
        "Proving scenarios",
        hint="Prove fewer scenarios at a time or simplify the one that hangs.",
    )
    async def prove_scenarios(args: dict[str, Any]) -> dict[str, Any]:
        wanted = [str(one).strip() for one in args.get("names") or [] if str(one).strip()]
        by_name = {one.name: one for one in kept}
        catalogue = load_catalogue(out)
        lines = []
        total = len(wanted)
        async with active_progress(progress_factory=progress_factory) as reporter:
            for index, name in enumerate(wanted, start=1):
                scenario = by_name.get(name)
                if scenario is None:
                    lines.append(f"{name}: not in the suite")
                    continue
                message = f"proving {index} of {total}"
                report_progress(message, on_progress=reporter)
                proof = await run_blocking_with_progress(
                    prove,
                    scenario,
                    catalogue,
                    out,
                    postgres_only=attached_tools(out),
                    as_written=True,
                    max_duration_seconds=600.0,
                    on_progress=reporter,
                    keepalive_message=message,
                )
                await asyncio.to_thread(
                    record_proof, out, proof_key(scenario), proof, solution_steps=len(scenario.solution)
                )
                if proof.postgres_only and proof.holds:
                    said = (
                        await run_blocking_with_progress(
                            postgres_proof,
                            scenario,
                            catalogue,
                            max_duration_seconds=600.0,
                            on_progress=reporter,
                            keepalive_message=f"{message} on PostgreSQL",
                        )
                        if postgres_proof is not None
                        else "no PostgreSQL proof in this session"
                    )
                    lines.append(
                        f"{name}: {'holds on PostgreSQL' if not said else 'does not hold on PostgreSQL. ' + said}"
                    )
                    continue
                gates = ", ".join(f"{gate} {'yes' if held else 'no'}" for gate, held in proof.gates().items())
                lines.append(
                    f"{name}: {'holds' if proof.holds else 'does not hold'} ({gates})"
                    + ("" if proof.holds else f". {proof.why()}")
                    + (
                        " Judged-only: nothing observable to check."
                        + ("" if proof.controls_failed else f" {proof.why()}")
                        if proof.judged_only
                        else ""
                    )
                )
        return _ok("\n".join(lines) or "name at least one scenario")

    @tool(
        "scenario_status",
        "Each scenario's state and its reason as the Scenarios tab shows them, with the tab's counts, and each proof "
        "made in this chat with its reason. Call it before you say how many scenarios are proved or held, or why one "
        "is in its state, and quote it: the tab's state and reason are what the person sees. Passing is "
        "a run's result, never a proof's: read it with read_runs. `names` narrows to some scenarios, `state` to one "
        "of proved, kept as written, not proved.",
        schema(
            {
                "names": {"type": "array", "items": {"type": "string"}},
                "state": {"type": "string", "enum": ["proved", "kept as written", "not proved"]},
            },
            [],
        ),
    )
    async def scenario_status(args: dict[str, Any]) -> dict[str, Any]:
        names = [str(one) for one in args.get("names") or []]
        tab = await tab_status(names) if tab_status is not None else {}
        lines = tab_lines(tab)
        lines += status_lines(
            load_shown_proofs(out),
            kept,
            names=[str(one) for one in args.get("names") or []],
            state=str(args.get("state") or ""),
            since=opened_at,
        )
        return _ok("\n".join(lines))

    @tool(
        "check_health",
        "Check the whole environment for anything broken: scenarios naming sub-goals the "
        "catalogue lacks, solutions calling tools the contract lacks, the index or the sealed "
        "bundle out of step with the scenario folders, and (with `prove`) any scenario whose "
        "proof no longer holds. Run it when the conversation opens and after every change, and "
        "repair what it finds.",
        schema({"prove": bool}, []),
    )
    @with_tool_timeout(
        "Checking suite health",
        hint="Prove fewer scenarios at a time or fix or drop the one that hangs.",
    )
    async def check_health(args: dict[str, Any]) -> dict[str, Any]:
        current = contract_of(out)
        prove_all = bool(args.get("prove"))
        if synthetic_modality_of(current or contract) is not None:
            snapshot = load_scenarios(out)
        else:
            snapshot = list(kept)
        problems = await run_blocking_with_progress(
            suite_health,
            current,
            out,
            snapshot,
            prove_all=prove_all,
            sealed=sealed,
            max_duration_seconds=suite_budget_seconds(len(snapshot)) if prove_all else 300.0,
            progress_factory=progress_factory,
            keepalive_message="checking suite health" if prove_all else None,
        )
        return _ok("Healthy: nothing broken found." if not problems else "\n".join(problems))

    @tool(
        "impact_of",
        "Before changing the world, a tool, the contract or a sub-goal, find everything that "
        "depends on it: the scenarios whose setup, ready check, solution, checks or sub-goals "
        "mention it, and the sub-goals whose checks do. `name` is a table, column, tool, "
        "argument, value or sub-goal name.",
        schema({"name": str}, ["name"]),
    )
    async def impact_of(args: dict[str, Any]) -> dict[str, Any]:
        name = str(args.get("name") or "").strip()
        if not name:
            return _err("name what is about to change")
        return _ok(dependents(out, kept, name))

    @tool(
        "change_world",
        "Change the world's data with one INSERT, UPDATE or DELETE statement, the way the world "
        "is seeded for every scenario and every run. Run impact_of on the tables and values first "
        "and confirm the blast radius with the person; afterwards re-prove the affected scenarios "
        "and save_changes, which carries the new data into the sealed seed. Returns the rows "
        "changed and each table's count.",
        schema({"sql": str}, ["sql"]),
    )
    async def change_world(args: dict[str, Any]) -> dict[str, Any]:
        return _ok(
            world_change(
                out,
                str(args.get("sql") or ""),
                source_root=source_root,
                contract=contract,
            )
        ) if (out / "world.sqlite").is_file() else _err(
            "This environment keeps no world data the chat can change: its agent's data lives "
            "where the agent runs, or its world is described in a form only a new build changes."
        )

    declare_tool_entry_schema: dict[str, Any] = {
        **TOOL_ENTRY_SCHEMA,
        "properties": {
            key: value
            for key, value in TOOL_ENTRY_SCHEMA["properties"].items()
            if key != "tool"
        },
    }

    @tool(
        "declare_tool",
        "Add a tool the agent really has to the contract, when the contract lacks it (the agent "
        "gained a tool, or the contract lost one). `evidence` names a file in the agent's source "
        "and quotes the line that defines the tool; it is checked before anything changes. When "
        "the agent's own code runs the tool, pass `tool_entrypoint` (mode, module, callable, ...) "
        "as in submit_contract's tool_entrypoints; the build refuses a tool without one. The "
        "addition is recorded on the contract as an amendment with `why`.",
        schema(
            {
                "name": str,
                "description": str,
                "args": {"type": "array", "items": {"type": "string"}},
                "arg_types": {"type": "object"},
                "arg_values": {"type": "object"},
                "arg_units": {
                    "type": "object",
                    "description": "The unit or format of a field whose name does not say it: "
                    "<an amount field> -> <its minor unit and currency>; timeout -> milliseconds; "
                    "due -> ISO 8601 date.",
                },
                "arg_required": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": 'Arguments the tool cannot be called without, from the code (a parameter with no default) or the provider\'s schema (its `required` list): ["order_id"]. Leave out an argument that has a default.',
                },
                "arg_bounds": {"type": "object", "description": 'The lowest and highest value a number argument accepts, where the code or the provider\'s schema states one (a check, `ge`/`le`, `minimum`/`maximum`): {"quantity": {"min": 1, "max": 10}}. Only the sides that are stated.'},
                "returns": {
                    "type": "object",
                    "description": "Each field the tool hands back, with its type and unit: "
                    "<an id field> -> string; <an amount field> -> integer, <its minor unit and currency>.",
                },
                "tool_entrypoint": declare_tool_entry_schema,
                "evidence_file": str,
                "evidence_quote": str,
                "why": str,
            },
            ["name", "description", "evidence_file", "evidence_quote", "why"],
        ),
    )
    async def declare_tool(args: dict[str, Any]) -> dict[str, Any]:
        from contextlib import suppress

        from pydantic import ValidationError

        from .amend import _persist
        from .backends.files import secret_text
        from .contract import (
            AmendmentRecord,
            ToolEntry,
            ToolSpec,
            validate_contract,
            saved_contract,
        )
        from .runtime_selection import PathLookupsSpent, path_lookup_budget
        from .source_folder import agent_scope, in_agent_scope
        from .tool_certification import unseamed_tool_problems
        from .tools import _modules_as_the_process_imports_them

        if contract is None:
            return _err("there is no contract loaded to add a tool to")
        name = str(args.get("name") or "").strip()
        if name in contract.tool_names():
            return _err(f"{name} is already in the contract; use fix_tool to correct it")
        quote = str(args.get("evidence_quote") or "").strip()
        root = source_root or Path("/nonexistent")
        target = (root / str(args.get("evidence_file") or "")).resolve()
        if source_root is None or root.resolve() not in target.parents:
            return _err("evidence_file must be a file inside the agent's source")
        if secret_text(target.relative_to(root.resolve()).as_posix()):
            # Judged where it resolves, before the file is opened: a listed file, a link to one
            # and one that is missing get this same answer, and a guess is never checked.
            return _err(
                f"{args.get('evidence_file')} is kept out of this session because it holds "
                "credentials; name a file in the agent's code or configuration"
            )
        if not target.is_file():
            return _err("evidence_file must be a file inside the agent's source")
        folder = contract_folder(contract)
        scope = agent_scope(root, folder)
        if scope is not None and not in_agent_scope(
            PurePosixPath(target.relative_to(root.resolve()).as_posix()), scope
        ):
            return _err(
                f"evidence_file must be in the agent's folder {folder} or in a folder above it, "
                "not in another agent's"
            )
        if not quote or quote not in target.read_text(encoding="utf-8", errors="replace"):
            return _err(f"the quoted line is not in {args.get('evidence_file')}; quote it exactly")
        if not str(args.get("why") or "").strip():
            return _err("say why: an unexplained change to the contract is indistinguishable from a guess")
        spec = ToolSpec.model_validate(
            {
                "name": name,
                "description": str(args.get("description") or ""),
                "args": list(args.get("args") or []),
                "arg_types": dict(args.get("arg_types") or {}),
                "arg_values": dict(args.get("arg_values") or {}),
                "arg_units": {str(k): str(v) for k, v in dict(args.get("arg_units") or {}).items()},
                "arg_required": [str(one) for one in args.get("arg_required") or []],
                "arg_bounds": dict(args.get("arg_bounds") or {}),
                "returns": {str(k): str(v) for k, v in dict(args.get("returns") or {}).items()},
            }
        )
        raw_entry = args.get("tool_entrypoint")
        entries = (
            [e for e in contract.tool_entrypoints if e.tool != name]
            if raw_entry is not None
            else list(contract.tool_entrypoints)
        )
        if raw_entry is not None:
            if not isinstance(raw_entry, dict):
                return _err("tool_entrypoint must be an object matching submit_contract's tool_entrypoints item")
            cleaned_entry = {k: v for k, v in raw_entry.items() if v is not None}
            cleaned_entry["tool"] = name
            try:
                entry = ToolEntry.model_validate(cleaned_entry)
            except ValidationError as invalid:
                return _err(f"invalid tool_entrypoint: {invalid}")
            if bad := module_problems([entry]):
                return _err("; ".join(bad))
            if folder:
                try:
                    with path_lookup_budget():
                        if rooted := _modules_as_the_process_imports_them(
                            [entry],
                            source_root,
                            contract.runtime.workdir if contract.runtime else "",
                            folder,
                        ):
                            entry = rooted[0]
                except PathLookupsSpent as spent:
                    return _err(str(spent))
            entries.append(entry)
        if require_tool_entrypoints:
            with suppress(PathLookupsSpent), path_lookup_budget():
                candidate = contract.model_copy(
                    update={
                        "tools": [spec],
                        "tool_entrypoints": [e for e in entries if e.tool == name],
                    }
                )
                if seam_problems := unseamed_tool_problems(candidate, source_root):
                    formatted = [
                        f"{msg} Pass that entry as declare_tool's tool_entrypoint."
                        if ":no-entrypoint" in msg
                        else msg
                        for msg in seam_problems
                    ]
                    return _err("; ".join(formatted))
        old_entries = contract.tool_entrypoints
        contract.tools.append(spec)
        contract.tool_entrypoints = entries
        contract.amendments.append(
            f"{name} added from {args['evidence_file']}: {args['why']}"
        )
        problems = validate_contract(contract, saved=saved_contract(out))
        if problems:
            contract.tools.pop()
            contract.tool_entrypoints = old_entries
            contract.amendments.pop()
            return _err("the contract would not be valid: " + "; ".join(problems))
        contract.amendment_records.append(
            AmendmentRecord(kind="tool", key=name, action="added")
        )
        _persist(contract, out)
        return _ok(
            f"{name} added to the contract. Re-prove the scenarios that use it, then save_changes."
        )

    suite_tools = [
        scenario_status,
        check_health,
        impact_of,
        change_world,
        declare_tool,
    ]
    if include_chat_suite_tools:
        suite_tools = [drop_scenarios, prove_scenarios, *suite_tools]
    return tool_server(
        name="suite",
        tools=suite_tools,
    )


def world_change(
    out: Path,
    statement: str,
    *,
    source_root: Path | None = None,
    contract: AgentContract | None = None,
) -> str:
    """Apply one data statement to the authoring world, all or nothing, foreign keys enforced,
    refusing a value the seed import would refuse in a column the agent's schema types JSON."""
    import sqlite3

    verb = statement.strip().split(None, 1)[0].upper() if statement.strip() else ""
    if verb not in ("INSERT", "UPDATE", "DELETE") or ";" in statement.strip().rstrip(";"):
        return "Not changed: give exactly one INSERT, UPDATE or DELETE statement."
    from collections import Counter

    from .bundle_author_v2 import declared_json_columns
    from .world_import.sqlite import unreadable_json_values

    json_columns = declared_json_columns(
        source_root, contract=contract.model_dump() if contract is not None else None
    )
    connection = sqlite3.connect(out / "world.sqlite")
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        before = unreadable_json_values(connection, json_columns)
        with connection:
            changed = connection.execute(statement).rowcount
            # Checked before the commit, so a refused value never reaches the world. A column
            # breaks when some refused value is held by more cells than before: a world that
            # already held one can be repaired a cell at a time, but never given another.
            broke = [
                column
                for column, refused in unreadable_json_values(connection, json_columns).items()
                if refused - before.get(column, Counter())
            ]
            if broke:
                raise _NotJson(broke)
        tables = [row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )]
        counts = ", ".join(
            "{}: {}".format(name, connection.execute('SELECT COUNT(*) FROM "%s"' % name).fetchone()[0])
            for name in tables
        )
    except _NotJson as refused:
        return (
            "Not changed: these JSON columns would hold values that are not JSON: "
            + ", ".join(refused.columns)
            + ". A JSON column holds JSON text: an object such as '{\"a\": 1}', a list such "
            "as '[]', or a string in quotes such as '\"2026-06-03\"'."
        )
    except sqlite3.Error as failed:
        return f"Not changed, the world refused it: {failed}"
    finally:
        connection.close()
    return f"{changed} rows changed. The world now holds {counts}. Re-prove what depends on it, then save_changes."


class _NotJson(Exception):
    """A change that would leave a JSON column holding what the seed import refuses."""

    def __init__(self, columns: list[str]) -> None:
        super().__init__(", ".join(columns))
        self.columns = columns


def contract_of(out: Path) -> AgentContract | None:
    from .understand import load

    return load(out)


def dependents(out: Path, kept: list, name: str) -> str:
    """Which scenarios and sub-goals mention one name, and where."""
    from .catalogue import load_catalogue

    needle = name.lower()
    hits: list[str] = []
    for scenario in kept:
        where = []
        if needle in scenario.setup_code.lower():
            where.append("setup")
        if needle in scenario.ready_code.lower():
            where.append("ready check")
        if any(needle in (step.tool + json.dumps(step.arguments, default=str)).lower() for step in scenario.solution):
            where.append("solution")
        if any(needle == goal.lower() for goal in scenario.sub_goals):
            where.append("names the sub-goal")
        if needle in (scenario.instruction or "").lower():
            where.append("situation")
        if where:
            hits.append(f"{scenario.name}: {', '.join(where)}")
    goals = [
        one.name
        for one in load_catalogue(out).sub_goals
        if needle in (one.check or "").lower() or needle in (one.judged or "").lower()
    ]
    using = {
        scenario.name for scenario in kept if set(scenario.sub_goals) & set(goals)
    }
    return (
        f"{len(hits)} scenarios mention {name!r} directly"
        + (":\n  " + "\n  ".join(hits) if hits else "")
        + f"\n{len(goals)} sub-goals mention it: {', '.join(goals) or 'none'}"
        + (
            f"\n{len(using)} scenarios name those sub-goals, so their grading depends on it too: "
            + ", ".join(sorted(using))
            if using
            else ""
        )
    )


def scenario_problems(scenario: Scenario, defined: set[str], tools: set[str]) -> list[str]:
    """What one scenario names that the catalogue or the contract lacks."""
    problems: list[str] = []
    is_materialized = isinstance(getattr(scenario, "materialization_spec", None), dict) and bool(
        scenario.materialization_spec
    )
    if not is_materialized:
        missing = [goal for goal in scenario.sub_goals if goal not in defined]
        if missing:
            problems.append(f"names sub-goals the catalogue lacks: {', '.join(missing)}")
    unknown = sorted(
        {step.tool for step in scenario.solution if tools and step.tool not in tools}
    )
    if unknown:
        problems.append(
            f"its solution calls tools the contract lacks: {', '.join(unknown)}"
        )
    return problems


def suite_health(
    contract: AgentContract | None,
    out: Path,
    kept: list,
    *,
    prove_all: bool = False,
    sealed: bool = True,
    on_progress: Callable[[str], None] | None = None,
) -> list[str]:
    """Everything broken in the suite, one line each, or nothing."""
    from .catalogue import load_catalogue
    from .folder import _scenario_folder_name

    problems: list[str] = []
    catalogue = load_catalogue(out)
    defined = {one.name for one in catalogue.sub_goals}
    attached = attached_tools(out)
    tools = (contract.tool_names() | attached) if contract is not None else set()
    for scenario in kept:
        problems.extend(
            f"{scenario.name}: {one}"
            for one in scenario_problems(scenario, defined, tools)
        )
    folders = {path.name for path in (out / "scenarios").iterdir() if path.is_dir()} if (out / "scenarios").is_dir() else set()
    names = {scenario.name for scenario in kept}
    expected_folders = {_scenario_folder_name(out, scenario) for scenario in kept}
    if folders != expected_folders:
        problems.append(
            "scenario folders and the loaded suite differ: "
            + ", ".join(sorted(folders ^ expected_folders)[:20])
        )
    try:
        index = json.loads((out / "scenarios.json").read_text(encoding="utf-8"))
        indexed = {str(one.get("name")) for one in index if isinstance(one, dict)}
        if indexed != names:
            problems.append(
                "the index (scenarios.json) does not list the same scenarios: "
                + ", ".join(sorted(indexed ^ names)[:20])
            )
    except (OSError, ValueError):
        problems.append("the index (scenarios.json) is missing or unreadable")
    bundle = out / "environment-bundle"
    if sealed and (bundle / "manifest.json").is_file():
        sealed_folders = {path.name for path in (bundle / "scenarios").iterdir() if path.is_dir()} if (bundle / "scenarios").is_dir() else set()
        if sealed_folders != expected_folders:
            problems.append(
                f"the sealed bundle runs play is out of step with the suite ({len(sealed_folders - expected_folders)} "
                f"sealed scenarios no longer in it, {len(expected_folders - sealed_folders)} in it but not sealed): "
                "runs would not play what the suite says; save_changes with force reseals it"
            )
        else:
            from .bundle_v2 import load_bundle_v2
            from .process_preflight import PreflightError, _verify_digest

            try:
                _verify_digest(bundle, load_bundle_v2(bundle))
            except (PreflightError, Exception) as failed:  # noqa: BLE001 - reported, not raised
                problems.append(f"the sealed bundle does not verify: {failed}; save_changes with force reseals it")
    synth_modality = synthetic_modality_of(contract)
    if prove_all:
        from .design.materialization import (
            is_materialized_scenario_dir,
            materialized_suite_ready,
            verify_materialized_scenario_sealed,
        )
        from .prove import prove
        from .releases import ReleaseError

        if synth_modality is not None:
            ready, mat_problems = materialized_suite_ready(
                out, modality=synth_modality, wanted=max(len(kept), 1)
            )
            if not ready:
                problems.extend(mat_problems)

        total = len(kept)
        for index, scenario in enumerate(kept, start=1):
            report_progress(f"proving {index} of {total}", on_progress=on_progress)
            folder_name = _scenario_folder_name(out, scenario)
            scenario_dir = out / "scenarios" / folder_name
            if is_materialized_scenario_dir(scenario_dir):
                key = str(getattr(scenario, "scenario_key", "") or folder_name)
                try:
                    verify_materialized_scenario_sealed(
                        out, key, f"scenarios/{folder_name}"
                    )
                except (ReleaseError, ValueError) as exc:
                    problems.append(f"{scenario.name}: {exc}"[:600])
                continue
            if synth_modality is not None:
                # Already reported by materialized_suite_ready above; do not run chat prove().
                continue
            proof = prove(scenario, catalogue, out, postgres_only=attached)
            if not proof.holds:
                problems.append(f"{scenario.name}: proof no longer holds. {proof.why()}"[:600])
    return problems



def attached_files_brief(contract: AgentContract, out: Path) -> list[str]:
    """The attached files and their roles, each seed_records file marked context only where the agent's tools serve
    their own data (`actors.seed_records_loaded`)."""
    roles = knowledge_roles(out)
    if not roles:
        return []
    loaded = seed_records_loaded(contract.model_dump(mode="json"))
    lines = ["- Attached files:"]
    for path, role in sorted(roles.items()):
        note = f"; {SEED_RECORDS_CONTEXT_ONLY}" if role == "seed_records" and not loaded else ""
        lines.append(f"  - {path} ({role}{note})")
    if not loaded:
        lines.append(
            "  Ground each scenario only on records the agent's tools serve; read them through the tools, never from "
            "an attached seed file."
        )
    return lines


def environment_brief(contract: AgentContract, out: Path, overview: dict[str, Any] | None) -> str:
    """What the builder knows about this environment before the first question, all derived."""
    from .catalogue import load_catalogue

    lines = ["## This environment, in brief", ""]
    if overview:
        env = overview.get("environment") or {}
        lines.append(
            f"- Environment `{env.get('id')}` ({env.get('name') or 'unnamed'}), state "
            f"{env.get('state')}; agent connected by {env.get('connector') or 'unknown'}"
            + (f", mode {env.get('mode')}" if env.get("mode") else "")
            + (f", source {env.get('source_kind')}" if env.get("source_kind") else "")
        )
    input_mod = str(getattr(contract, "input_modality", "") or "").strip()
    lines.append(
        f"- Modality {contract.modality}"
        + (f" (input_modality {input_mod})" if input_mod else "")
        + f"; {len(contract.tools)} tools: "
        + (", ".join(tool.name for tool in contract.tools) or "none (judged from the conversation)")
    )
    lines.extend(attached_files_brief(contract, out))
    if contract.amendments:
        lines.append("- Contract amendments made after the agent was read:")
        lines.extend(f"  - {one}" for one in contract.amendments[-10:])
    catalogue = load_catalogue(out)
    checked = [one.name for one in catalogue.sub_goals if one.check]
    judged = [one.name for one in catalogue.sub_goals if not one.check]
    lines.append(
        f"- Sub-goal catalogue: {len(catalogue.sub_goals)} ({len(checked)} checked in code, "
        f"{len(judged)} judged). Checked: {', '.join(checked[:30]) or 'none'}"
        + (f"; judged: {', '.join(judged[:30])}" if judged else "")
    )
    events = out / "harness-events.jsonl"
    if events.is_file():
        lines.append(
            f"- The build recorded {sum(1 for _ in events.open(encoding='utf-8'))} events; "
            "`read_build_log` has them"
        )
    if overview:
        lines.append(f"- {overview.get('scenario_count')} scenarios. By use case (tab numbers):")
        for one in overview.get("use_cases") or []:
            shown = one.get("names") or one.get("examples") or []
            lines.append(
                f"  - {one['use_case']} ({one['count']}): {one['numbers']}"
                + (f". {'Names' if one.get('names') else 'For example'}: {'; '.join(shown)}" if shown else "")
            )
        coverage = overview.get("coverage") or {}
        lines.append(
            f"- Coverage: {coverage.get('axes_varied')} of 8 axes varied; forced situations present: "
            f"{', '.join(coverage.get('forced_present') or []) or 'none'}; missing: "
            f"{', '.join(coverage.get('forced_missing') or []) or 'none'}"
        )
        for axis in coverage.get("axes") or []:
            counts = ", ".join(f"{level} {n}" for level, n in list(axis["counts"].items())[:8])
            lines.append(f"  - {axis['axis']} ({axis['levels']} levels): {counts}")
        runs = overview.get("recent_runs") or []
        lines.append(
            "- Recent runs: "
            + (
                "; ".join(
                    f"{run['run_id'][:8]} {run['state']} ({run['completed']} done, "
                    f"{run['failed']} failed of {run['calls']} calls)"
                    # The reason code comes from the run's failure, else from the failure the
                    # platform shows its audience; a value with no code adds nothing.
                    + next(
                        (
                            f", {reason['code']}"
                            for reason in (run.get("failure"), run.get("public_failure"))
                            if isinstance(reason, dict) and reason.get("code")
                        ),
                        "",
                    )
                    for run in runs
                )
                or "none yet"
            )
        )
    else:
        lines.append(f"- {len(load_scenarios(out))} scenarios on disk (tab numbers unavailable)")
    changes = (overview or {}).get("build_changes") or []
    if changes:
        lines.append("- Changes the person asked for while the environment was being built:")
        lines.extend(
            f"  - [{one.get('target_stage')}, {one.get('status')}] {one.get('instruction')}" for one in changes
        )
        lines.append(
            "  Check that each one is reflected in what exists now; finish any that is not, on your own."
        )
    earlier = (overview or {}).get("earlier_messages") or []
    if earlier:
        lines.append("- The conversation so far (most recent last):")
        lines.extend(f"  - {one.get('role')}: {one.get('text')}" for one in earlier)
    lines.append(
        "\nThis is a summary taken when the conversation opened. For any detail, read the real "
        "value with a tool and quote it."
    )
    return "\n".join(lines)


def open_for_building(
    contract: AgentContract | None,
    *,
    out: Path,
    source: Any,
    job: Any = None,
    platform: ToolServer | None = None,
    ask: Callable[..., Any] | None = None,
    hosted_prompt: str = "",
    reviewed: ReviewedBuild | None = None,
) -> Stage:
    """The same harness before its environment has a contract or a world: it has the tools for
    what can be done next, and gains the rest when it is opened again after saving."""
    if contract is None:
        from .understand import open_stage as understand_stage, reading_settings

        # The conversation seals a generated bundle, so it reads the agent the way an unattended reading does.
        work, _ = understand_stage(source, out=out, **reading_settings(job))
    else:
        from .build import open_stage as build_stage

        work, _ = build_stage(
            contract,
            out=out,
            source_root=str(source.workdir() if source is not None else ""),
            deferred_runtime=True,
            external_runtime=getattr(source, "kind", "") == "provider",
            isolate_source=True,
        )
    servers: dict[str, ToolServer] = {
        **work.spec.servers,
        KNOWLEDGE_SERVER: knowledge_server(contract, out),
    }
    if platform is not None:
        servers[platform.name] = platform
    if reviewed is not None:
        servers.update(reviewed.tool_servers())
    read_root: str | tuple[str, ...] | None = None
    if contract is None:
        inherited = (
            work.spec.read_root
            if isinstance(work.spec.read_root, tuple)
            else (work.spec.read_root,)
            if work.spec.read_root
            else ()
        )
        roots = tuple(dict.fromkeys((*inherited, str(out))))
        read_root = roots[0] if len(roots) == 1 else (roots or None)
    spec = SessionSpec(
        system_prompt=(
            load_skill(BUILDER)
            + "\n\n## What you know\n\nLoad any of these with `read_skill` before you answer a "
            "question it covers or do work it governs.\n\n"
            + "\n".join(f"- `{name}`: {about}" for name, about in skill_index().items())
            + "\n\n## The work in front of you now\n\n"
            + work.spec.system_prompt
            + f"\n\nThe environment is being built in {out}."
            + hosted_prompt
            + (reviewed.brief() if reviewed is not None else "")
        ),
        servers=servers,
        builtins=tuple(dict.fromkeys((*work.spec.builtins, *FILE_TOOLS, ASK_TOOL))),
        workers=dict(work.spec.workers),
        cwd=str(out),
        max_turns=BUILDER_TURNS,
        model=chosen_model(),
        ask=ask,
        read_root=read_root,
    )
    return Stage(spec, name=BUILDER)


def open_for_adapting(
    workbench: Any,
    *,
    approve: Callable[[str, list[str]], Awaitable[str]],
    ask: Callable[..., Any] | None = None,
    hosted_prompt: str = "",
) -> Stage:
    """The same harness on a prebuilt environment it does not own, binding the person's agent to
    it. The environment and its suite are sealed: the binding tools are the only way to change
    anything, and they, not the session, decide whether the binding is proved and sealed."""
    from .adaptation.workbench import binding_server

    adaptation = binding_server(workbench, approve)
    spec = SessionSpec(
        system_prompt=(
            load_skill(BUILDER)
            + "\n\n## What you know\n\nLoad any of these with `read_skill` before you answer a "
            "question it covers or do work it governs.\n\n"
            + "\n".join(f"- `{name}`: {about}" for name, about in skill_index().items())
            + "\n\n## The work in front of you now\n\n"
            + load_skill(BIND_AGENT, preamble=False)
            + "\n\n## This adaptation\n\n"
            + workbench.brief(full_scenarios=False)
            + hosted_prompt
        ),
        servers={
            adaptation.name: adaptation,
            KNOWLEDGE_SERVER: knowledge_server(None, workbench.output),
        },
        builtins=(ASK_TOOL,) if ask is not None else (),
        cwd=str(workbench.output),
        max_turns=BUILDER_TURNS,
        model=chosen_model(),
        ask=ask,
    )
    return Stage(spec, name=BUILDER, idle_retries=0)


def open_for_composition(
    composition: Any,
    *,
    platform: ToolServer | None = None,
    ask: Callable[..., Any] | None = None,
    hosted_prompt: str = "",
    postgres_proof: Callable[[Any, Any], str] | None = None,
    progress_factory: Callable[[], AsyncProgressBridge] | None = None,
) -> Stage:
    """The same harness on a composition: a prebuilt environment it does not own, bound to the
    person's agent. Only the suite changes, so the tools that change the world or the contract
    are left out; saving seals a child suite and re-proves the binding (`composition_edit`)."""
    from .composition_edit import FIXED_ENVIRONMENT_TOOLS, trajectory_server

    return open_builder(
        composition.contract,
        out=composition.workspace,
        source_root=None,
        platform=platform,
        ask=ask,
        hosted_prompt=hosted_prompt,
        brief=composition.brief(),
        sealed=False,
        more_servers=(
            {"composition": trajectory_server(composition)} if composition.routed else None
        ),
        files_note=composition.files_note(),
        without=FIXED_ENVIRONMENT_TOOLS,
        postgres_proof=postgres_proof,
        progress_factory=progress_factory,
    )


def open_builder(
    contract: AgentContract,
    *,
    out: Path,
    source_root: Path | None,
    platform: ToolServer | None = None,
    ask: Callable[..., Any] | None = None,
    hosted_prompt: str = "",
    brief: str = "",
    sealed: bool = True,
    more_servers: dict[str, ToolServer] | None = None,
    files_note: str = "",
    without: frozenset[str] = frozenset(),
    skill: str = BUILDER,
    postgres_proof: Callable[[Any, Any], str] | None = None,
    scenario_problem: Callable[[dict[str, Any]], str] | None = None,
    catalogue: Catalogue | None = None,
    reviewed: ReviewedBuild | None = None,
    removed_lookup: Callable[[str], Awaitable[list[dict[str, Any]]]] | None = None,
    tab_status: Callable[[list[str]], Awaitable[dict[str, Any]]] | None = None,
    progress_factory: Callable[[], AsyncProgressBridge] | None = None,
    require_tool_entrypoints: bool = False,
    wanted: int | None = None,
) -> Stage:
    """The one session that owns an environment once it has a world: every tool, every skill.
    ``sealed`` is False while the environment is still being built and has no sealed bundle yet.
    ``without`` names tools this session must not have; ``files_note`` replaces the file listing;
    ``skill`` is the session's own method (a design's, in place of the builder's);
    ``postgres_proof`` proves scenarios that call attached servers' tools; ``catalogue`` is shared
    with the caller's servers; the stage's ``kept`` is the suite list."""
    from .design.tools import DESIGN_SERVER

    existing = load_scenarios(out)
    input_modality = str(getattr(contract, "input_modality", "") or "").strip()
    is_design_session = DESIGN_SERVER in (more_servers or {})
    synth_modality = (
        input_modality
        if input_modality in SYNTHETIC_MODALITIES and not is_design_session
        else None
    )
    is_synthetic = synth_modality is not None
    if is_synthetic:
        target_wanted = (
            wanted
            if wanted and wanted > 0
            else (
                reviewed.evidence.get("scenario_count", len(reviewed.cases))
                if reviewed is not None
                else max(len(existing), 10)
            )
        )
        mat_server = materialization_tool_server(contract, out)
        if mat_server is None:
            raise ValueError(
                f"open_builder could not construct materialization_tool_server for synthetic modality {synth_modality!r}"
            )
        server = materialized_helper_server(
            contract,
            out,
            out,
            wanted=target_wanted,
            catalogue=catalogue,
            reviewed=reviewed,
        )
        kept = list(existing)
        servers: dict[str, ToolServer] = {
            MATERIALIZATION_SERVER: mat_server,
            SCENARIO_SERVER: server,
            KNOWLEDGE_SERVER: knowledge_server(contract, out),
            "suite": suite_server(
                out,
                kept,
                contract,
                source_root,
                sealed=sealed,
                postgres_proof=postgres_proof,
                tab_status=tab_status,
                progress_factory=progress_factory,
                require_tool_entrypoints=require_tool_entrypoints,
                include_chat_suite_tools=False,
            ),
        }
    else:
        target_wanted = (
            reviewed.evidence.get("scenario_count", len(reviewed.cases))
            if reviewed is not None
            else max(len(existing), 1)
        )
        server, kept = scenario_tools(
            contract,
            out,
            out,
            wanted=target_wanted,
            can_grow=reviewed is None,
            scenario_problem=scenario_problem,
            catalogue=catalogue,
            postgres_proof=postgres_proof,
            reviewed=reviewed,
            removed_lookup=removed_lookup,
            progress_factory=progress_factory,
        )
        servers = {
            SCENARIO_SERVER: server,
            KNOWLEDGE_SERVER: knowledge_server(contract, out),
            "suite": suite_server(
                out,
                kept,
                contract,
                source_root,
                sealed=sealed,
                postgres_proof=postgres_proof,
                tab_status=tab_status,
                progress_factory=progress_factory,
                require_tool_entrypoints=require_tool_entrypoints,
            ),
        }
    if platform is not None:
        servers[platform.name] = platform
    if reviewed is not None:
        servers.update(reviewed.tool_servers())
    servers.update(more_servers or {})
    if without:
        servers = {
            name: replace(one, tools=[spec for spec in one.tools if spec.name not in without])
            for name, one in servers.items()
        }
    health = suite_health(contract, out, kept, sealed=sealed) if kept else []
    health_note = (
        "\n\n## Health when this conversation opened\n\n"
        + (
            "Nothing broken was found."
            if not health
            else "These are broken. Repair them first, on your own, before anything else, then "
            "tell the person what you found and fixed:\n- " + "\n- ".join(health[:40])
        )
    )
    folder = contract_folder(contract)
    where = files_note or (
        f"\n\nThe environment's files are in {out}: contract.json, sub_goals.json, coverage.json, "
        "simulator_prompt.md, scenarios/ and the sealed environment-bundle/."
        + (f" The agent's own source is in {source_root}." if source_root else "")
        + (
            f" The agent lives in its folder {folder}; other folders there belong to other "
            "agents."
            if source_root and folder
            else ""
        )
    )
    has_finish_build = bool(
        platform is not None and any(t.name == "finish_build" for t in platform.tools)
    )
    synth_protocol = (
        materialized_authoring_protocol(
            contract,
            out,
            wanted=target_wanted,
            include_finish_build=has_finish_build,
        )
        if is_synthetic
        else ""
    )
    spec = SessionSpec(
        system_prompt=(
            load_skill(skill)
            + "\n\n## What you know\n\nLoad any of these with `read_skill` before you answer a "
            "question it covers or do work it governs. Answer internals from them, never from "
            "general knowledge.\n\n"
            + "\n".join(f"- `{name}`: {about}" for name, about in skill_index().items())
            + f"\n\n## This agent\n\n{contract.brief(with_data=True, sample_rows=3)}"
            + f"\n\n## Its world\n\n{world_summary(out)}"
            + where
            + (f"\n\n{brief}" if brief else "")
            + synth_protocol
            + health_note
            + hosted_prompt
            + (reviewed.brief() if reviewed is not None else "")
        ),
        servers=servers,
        builtins=(*FILE_TOOLS, ASK_TOOL) if is_synthetic else (*FILE_TOOLS, ASK_TOOL, DELEGATE_TOOL),
        workers={} if is_synthetic else writer_worker(contract, out, server, BUILDER_TURNS, reviewed=reviewed),
        cwd=str(out),
        max_turns=BUILDER_TURNS,
        model=chosen_model(),
        ask=ask,
    )
    stage = Stage(spec, name=BUILDER)
    stage.health_at_open = health
    stage.kept = kept
    return stage
