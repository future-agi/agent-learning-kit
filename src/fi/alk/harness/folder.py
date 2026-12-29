"""A scenario as a folder of files, and running the code inside it.

A scenario used to be a row in one big JSON file, and its setup was a list of rows to insert.
That was enough while every world was a database. It stopped being enough the moment a world
could hold a service as well as a table: "the weather service starts returning errors" is not
expressible as rows, and neither is "the file is missing" or "the queue is backed up".

So a scenario owns a folder, and the parts that are logic are files:

    scenarios/<name>/
        scenario.json     what it is: instruction, solution, which sub-goals
        setup.py          def setup(world)  — the changes this scenario makes
        ready.py          def ready(world)  — is the world ready for this scenario
        checks/<goal>.py  def check(world, calls) — one per deterministic sub-goal

The files are the artifact, not a rendering of one. Each is executable on its own, so a check
can be run by hand against what a run left behind and answer exactly what it answers inside the
harness. That is the whole point of them being files: something you can open, read and run is
something you can argue with.
"""

from __future__ import annotations

import ast
import json
import re
import textwrap
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..providers.agent import redact_strings
from ..providers.secret_shapes import credential_in
from .catalogue import Catalogue, SubGoal
from .json_file import write_json_atomic
from .python_source import KIT_PYTHON
from .scenario import Scenario
from .world.handler_child import evaluate_authored
from .world.runtime import GeneratedWorld

SCENARIOS = "scenarios"
INDEX = "scenarios.json"
EMPTY_SETUP = 'def setup(world):\n    """This scenario runs on the base world unchanged."""\n'
EMPTY_READY = 'def ready(world):\n    """Nothing beyond the base world is presumed."""\n'

# Appended to every check file the harness writes. The model writes only ``check(world, calls)``;
# this is what makes that same file runnable by a person, so nobody has to keep two versions of
# one truth in step.
_RUNNABLE = """

if __name__ == "__main__":
    # Run this check by hand against what a run left behind. The first argument is anything
    # inside the saved world's folder, because not every world has a database to name:
    #     python <this file> <world folder>/manifest.json [calls.json]
    import json as _json
    import sys as _sys
    from pathlib import Path as _Path

    from fi.alk.harness.world.runtime import Call as _Call
    from fi.alk.harness.world.snapshot import restore as _restore

    _world = _restore(_Path(_sys.argv[1]).parent) if len(_sys.argv) > 1 else None
    _calls = []
    if len(_sys.argv) > 2:
        _calls = [_Call(**_one) for _one in _json.loads(_Path(_sys.argv[2]).read_text())]
    _said = check(_world, _calls)
    _held = _said is None or _said is True or (isinstance(_said, str) and not _said.strip())
    # Only the verdict: a failure names the records it read, so it is not written to the console.
    print("held" if _held else "FAILED")
    raise SystemExit(0 if _held else 1)
"""


@dataclass
class Outcome:
    """What one piece of a scenario's own code did."""

    ok: bool
    said: str = ""
    broken: bool = False


def _run(source: str, name: str, entry: str, *args: Any) -> Outcome:
    """Execute one function out of a scenario's own code.

    A file that will not compile, or that raises, is **broken** rather than failing: it is our
    mistake, and scoring it as though the world were wrong would send somebody looking in the
    wrong place.
    """
    world = args[0] if args else None
    from .world.handler_host import execution_mode, run_authored

    if mode := execution_mode(world):
        result = run_authored(source, world, kind=entry, name=name, mode=mode)
    else:
        result = evaluate_authored(source, world, kind=entry, name=name)
    return Outcome(result.ok, result.said, result.broken)


def apply_setup(scenario: Scenario, world: GeneratedWorld) -> Outcome:
    """Make this scenario's changes to the world."""
    return _run(scenario.setup_code, f"{scenario.name}/setup.py", "setup", world)


def check_ready(scenario: Scenario, world: GeneratedWorld) -> Outcome:
    """Whether the world now holds what this scenario presumes."""
    return _run(scenario.ready_code, f"{scenario.name}/ready.py", "ready", world)


def plain_name(name: str) -> bool:
    """Whether a name is one path part. Scenario and sub-goal names become file names, and a name
    such as `../composition-change/x` would write outside the suite."""
    return name not in ("", ".", "..") and not set(name) & set("/\\\0")


def folder_for(destination: Path, name: str) -> Path:
    return Path(destination) / SCENARIOS / name


def document_for(scenario: Scenario) -> dict:
    """One scenario as JSON: everything about it except the code, which lives in its own files."""
    body = scenario.model_dump()
    if scenario.limits is not None:
        body["limits"] = scenario.limits.model_dump(exclude_unset=True)
    body.pop("setup_code", None)
    body.pop("ready_code", None)
    # Written only when set, so a suite saved before must_pass existed reads as unchanged.
    if not body.get("must_pass"):
        body.pop("must_pass", None)
    if not body.get("call_actors"):
        body.pop("call_actors", None)
    if not body.get("actors"):
        # A scenario without actors is written exactly as before they existed.
        body.pop("actors", None)
    if body.get("worker_budget_seconds") is None:
        body.pop("worker_budget_seconds", None)
    if not body.get("restored_from"):
        body.pop("restored_from", None)
    if body.get("surface_task") is None:
        body.pop("surface_task", None)
    for mat_field in (
        "brief",
        "description",
        "tags",
        "split",
        "materialization_spec",
        "media_artifact_id",
        "media_kind",
        "media_mime",
        "media_path",
        "media_pages",
        "ground_truth_digest",
        "verifier_id",
    ):
        if body.get(mat_field) is None:
            body.pop(mat_field, None)
    return body


# Kept exactly as written: the world replays these and the caller reads them as facts, so a masked
# value fails a correct agent. A credential in one is refused at submission instead
# (`scenario.validate_scenario`). Every string field not listed here is prose and is cleaned.
KEPT_SCENARIO_FIELDS = (
    "solution",
    "alternatives",
    "fixed",
    "variables",
    "fixture",
    "surface_task",
    "materialization_spec",
    "media_artifact_id",
    "media_path",
    "media_pages",
    "ground_truth_digest",
    "verifier_id",
)
KEPT_PERSONA_FIELDS = ("metadata", "scripted_caller")


def _clean_except(document: dict[str, Any], kept: tuple[str, ...]) -> dict[str, Any]:
    prose = redact_strings(
        {key: value for key, value in document.items() if key not in kept}
    )
    return {key: document[key] if key in kept else prose[key] for key in document}


# Structured fields inside the scenario's lists are kept exactly too, for the same reason: the world
# replays an actor's scheduled arguments and a pre-run thread's arguments as written, and a fault
# holds a call until its arguments include `approved_when`.
def _clean_entries(entries: Any, kept: tuple[str, ...]) -> Any:
    if not isinstance(entries, list):
        return redact_strings(entries)
    return [
        _clean_except(entry, kept) if isinstance(entry, dict) else redact_strings(entry)
        for entry in entries
    ]


def _clean_trigger(trigger: Any) -> Any:
    # `where` is matched against the world's records and `args_match` against a tool's arguments,
    # so both are kept exactly (and refused when they hold a credential, in
    # scenario._credentials_in_kept_fields).
    if not isinstance(trigger, dict):
        return redact_strings(trigger)
    return _clean_except(trigger, ("where", "args_match"))


def _clean_scheduled(entry: Any) -> Any:
    if not isinstance(entry, dict):
        return redact_strings(entry)
    cleaned = _clean_except(entry, ("arguments", "trigger"))
    if "trigger" in entry:
        cleaned["trigger"] = _clean_trigger(entry["trigger"])
    return cleaned


def _clean_actor(entry: Any) -> Any:
    if not isinstance(entry, dict):
        return redact_strings(entry)
    cleaned = _clean_except(entry, ("actions", "trigger"))
    if "trigger" in entry:
        cleaned["trigger"] = _clean_trigger(entry["trigger"])
    if "actions" in entry:
        actions = entry["actions"]
        cleaned["actions"] = (
            [_clean_scheduled(one) for one in actions]
            if isinstance(actions, list)
            else redact_strings(actions)
        )
    return cleaned


def _clean_pre_run(entry: Any) -> Any:
    if not isinstance(entry, dict):
        return redact_strings(entry)
    cleaned = _clean_except(entry, ("thread", "where"))
    if "thread" in entry:
        cleaned["thread"] = _clean_entries(entry["thread"], ("arguments",))
    return cleaned


def _clean_control(entry: Any) -> Any:
    # A wrong trajectory is played like the solution, so its steps are kept exactly.
    if not isinstance(entry, dict):
        return redact_strings(entry)
    return _clean_except(entry, ("steps",))


def _replayed(document: dict[str, Any]):
    """(field, holder, key) of each text the run replays from the saved copy."""
    yield "instruction", document, "instruction"
    persona = document.get("persona")
    if isinstance(persona, dict):
        for key in persona:
            if key not in {*KEPT_PERSONA_FIELDS, "multilingual"}:
                yield f"persona.{key}", persona, key
    starts_with = document.get("starts_with")
    if isinstance(starts_with, dict):
        yield "starts_with.text", starts_with, "text"
    for name, keys in (
        ("faults", ("message",)),
        ("actors", ("instruction", "knowledge")),
    ):
        entries = document.get(name)
        for index, entry in enumerate(entries if isinstance(entries, list) else []):
            if isinstance(entry, dict):
                for key in keys:
                    yield f"{name}[{index}].{key}", entry, key


class ScenarioCredentialRefused(ValueError):
    """A replayed text holds a key or a credential URL, so the scenario is not written."""


def refuse_rewriting_replayed_text(document: dict[str, Any], scenario: str) -> None:
    """Stop before a save that would have to mask what the run replays, and name the fields.

    Masking it would change the case the checks were proved against. The value is never echoed."""
    fields = [
        field
        for field, holder, key in _replayed(document)
        if key in holder and credential_in(holder[key], named=False)
    ]
    if fields:
        raise ScenarioCredentialRefused(
            f"scenario {redact_strings(scenario)!r}: {', '.join(fields)} holds a key or a "
            "credential URL. The run replays it as saved, so it is not masked; take the value "
            "out and save again"
        )


def clean_scenario_document(document: dict[str, Any]) -> dict[str, Any]:
    """A scenario document with its prose cleaned and its kept-exactly fields untouched.

    Works on a whole document or on part of one, and cleaning twice changes nothing more."""
    nested = {"actors", "pre_run", "faults", "negative_controls"}
    cleaned = _clean_except(
        {
            k: v
            for k, v in document.items()
            if (k != "persona" or not isinstance(v, dict)) and k not in nested
        },
        KEPT_SCENARIO_FIELDS,
    )
    if "actors" in document:
        actors = document["actors"]
        cleaned["actors"] = (
            [_clean_actor(one) for one in actors]
            if isinstance(actors, list)
            else redact_strings(actors)
        )
    if "pre_run" in document:
        sessions = document["pre_run"]
        cleaned["pre_run"] = (
            [_clean_pre_run(one) for one in sessions]
            if isinstance(sessions, list)
            else redact_strings(sessions)
        )
    if "faults" in document:
        cleaned["faults"] = _clean_entries(document["faults"], ("approved_when",))
    if "negative_controls" in document:
        controls = document["negative_controls"]
        cleaned["negative_controls"] = (
            [_clean_control(one) for one in controls]
            if isinstance(controls, list)
            else redact_strings(controls)
        )
    persona = document.get("persona")
    if isinstance(persona, dict):
        cleaned["persona"] = _clean_except(persona, KEPT_PERSONA_FIELDS)
    # What the run replays stays as written unless it holds a key or a credential URL; a copy
    # sent out is masked then, and a save to disk is refused (refuse_rewriting_replayed_text).
    for (_, source, key), (_, target, _key) in zip(
        _replayed(document), _replayed(cleaned)
    ):
        if key in source and not credential_in(source[key], named=False):
            target[key] = source[key]
    return {key: cleaned[key] for key in document}


def is_empty_setup_source(source: str | None) -> bool:
    """Return True when ``setup.py`` source is blank, ``EMPTY_SETUP``, or an AST no-op."""
    text = (source or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if text in ("", EMPTY_SETUP.strip()):
        return True
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return False
    setup_fns = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "setup"
    ]
    if len(setup_fns) != 1 or len(tree.body) != 1:
        return False
    for stmt in setup_fns[0].body:
        if isinstance(stmt, ast.Pass):
            continue
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant):
            if stmt.value.value is Ellipsis or isinstance(stmt.value.value, str):
                continue
            return False
        if isinstance(stmt, ast.Return) and (
            stmt.value is None
            or (isinstance(stmt.value, ast.Constant) and stmt.value.value is None)
        ):
            continue
        return False
    return True


def has_setup(scenario: Scenario) -> bool:
    """Whether a case changes the world before it runs: setup code that is neither blank nor the no-op this writer puts
    in its place (`EMPTY_SETUP`), whatever newlines it was written with."""
    text = (scenario.setup_code or "").replace("\r\n", "\n").replace("\r", "\n")
    return text.strip() not in ("", EMPTY_SETUP.strip())


def saved_document(scenario: Scenario) -> dict:
    """One scenario as its folder and the suite index save it.

    A case with setup (`has_setup`), whose unchanged starting rows a proof binds to this very document, is saved as
    reading its folder back reads it (`read_folder`): whatever reading settles (a persona's accent for a language the
    offered accents do not describe) is already settled, and saving a case that was read back writes the same document
    again. A case without setup has no such rows, so it is saved as it is held (`document_for`). A case that
    would not read back is also saved as held. Either way its prose is cleaned (`clean_scenario_document`)."""
    body = document_for(scenario)
    if not has_setup(scenario):
        return clean_scenario_document(body)
    try:
        payload = json.loads(json.dumps(body, ensure_ascii=False))
        payload["setup_code"] = setup_document(scenario)
        payload["ready_code"] = ready_document(scenario)
        body = document_for(Scenario.model_validate(payload))
    except (TypeError, ValueError):
        pass
    # Cleaned here, so what a proof binds is what the folder and the index hold.
    return clean_scenario_document(body)


def setup_document(scenario: Scenario) -> str:
    return scenario.setup_code or EMPTY_SETUP


def ready_document(scenario: Scenario) -> str:
    return scenario.ready_code or EMPTY_READY


def check_file(sub_goal: SubGoal) -> str:
    """What `checks/<name>.py` holds for a deterministic sub-goal."""
    return sub_goal.check.rstrip() + "\n" + _RUNNABLE


def write_folder(scenario: Scenario, catalogue: Catalogue, destination: Path) -> Path:
    """Write one scenario out as its own folder of files."""
    if unplain := [
        one for one in (scenario.name, *scenario.sub_goals) if not plain_name(one)
    ]:
        raise ValueError(f"not a plain file name: {', '.join(map(repr, unplain))}")
    refuse_rewriting_replayed_text(document_for(scenario), scenario.name)
    root = folder_for(destination, scenario.name)
    (root / "checks").mkdir(parents=True, exist_ok=True)

    body = saved_document(scenario)
    (root / "scenario.json").write_text(
        json.dumps(body, indent=2, ensure_ascii=False), encoding="utf-8"
    )

    (root / "setup.py").write_text(setup_document(scenario), encoding="utf-8")
    (root / "ready.py").write_text(ready_document(scenario), encoding="utf-8")

    for name in scenario.sub_goals:
        sub_goal = catalogue.named(name)
        if sub_goal is None or not sub_goal.deterministic():
            continue
        (root / "checks" / f"{name}.py").write_text(check_file(sub_goal), encoding="utf-8")

    # Drop checks for sub-goals a rewrite removed or turned judged, while preserving
    # existing check files whose sub-goal is absent from the provided catalogue.
    wanted = {
        f"{name}.py"
        for name in scenario.sub_goals
        if (sub_goal := catalogue.named(name)) is None or sub_goal.deterministic()
    }
    for stale in (root / "checks").glob("*.py"):
        if stale.name not in wanted:
            stale.unlink()
    return root


def refresh_check(destination: Path, sub_goal: SubGoal) -> list[str]:
    """Bring every folder that names this sub-goal into step with its new definition."""
    root = Path(destination) / SCENARIOS
    if not root.is_dir():
        return []
    touched: list[str] = []
    for folder in sorted(one for one in root.iterdir() if one.is_dir()):
        body = folder / "scenario.json"
        if not body.is_file():
            continue
        try:
            named = json.loads(body.read_text(encoding="utf-8")).get("sub_goals") or []
        except (OSError, ValueError):
            continue
        if sub_goal.name not in named:
            continue
        path = folder / "checks" / f"{sub_goal.name}.py"
        if sub_goal.deterministic():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(check_file(sub_goal), encoding="utf-8")
        elif path.is_file():
            path.unlink()
        else:
            continue
        touched.append(folder.name)
    return touched


def read_folder(destination: Path, name: str) -> Scenario | None:
    """One scenario, reassembled from its folder."""
    root = folder_for(destination, name)
    body = root / "scenario.json"
    if not body.exists():
        return None
    payload = json.loads(body.read_text(encoding="utf-8"))
    if not payload.get("scenario_key") and payload.get("key"):
        payload["scenario_key"] = str(payload["key"])
    for field, filename in (("setup_code", "setup.py"), ("ready_code", "ready.py")):
        path = root / filename
        payload[field] = path.read_text(encoding="utf-8") if path.exists() else ""
    return Scenario.model_validate(payload)


def _scenario_folder_name(destination: Path, scenario: Scenario) -> str:
    """Actual directory name under ``scenarios/``: ``scenario_key`` when present on disk, else ``name``."""
    key = str(getattr(scenario, "scenario_key", "") or "").strip()
    if key and plain_name(key) and (destination / SCENARIOS / key).is_dir():
        return key
    return scenario.name


def write_index(scenarios: list[Scenario], destination: Path) -> Path:
    """The whole suite, over the folders.

    Regenerated from the folders rather than maintained alongside them, so it can never disagree
    with what is actually on disk.
    """
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    path = destination / INDEX
    # Whole or not at all: writers submit side by side and a reader never sees half an index.
    write_json_atomic(
        path,
        [
            {
                **saved_document(one),
                "steps": len(one.solution),
                "folder": f"{SCENARIOS}/{_scenario_folder_name(destination, one)}",
            }
            for one in scenarios
        ],
        sort_keys=False,
    )
    return path


def read_all(destination: Path, *, unreadable: list[str] | None = None) -> list[Scenario]:
    """Read the suite and optionally collect the folder names that could not be loaded."""
    root = Path(destination) / SCENARIOS
    if not root.exists():
        return []
    found: list[Scenario] = []
    for folder in sorted(root.iterdir()):
        if not folder.is_dir():
            continue
        try:
            scenario = read_folder(destination, folder.name)
        except Exception:
            scenario = None
        if scenario is not None:
            found.append(scenario)
        elif unreadable is not None:
            unreadable.append(folder.name)
    return found


def _tools_selected(body: str) -> set[str] | None:
    """Every tool name this check narrows the calls to, or None for a check the kit's own Python
    can't parse: that is not a check that selects no tool."""
    try:
        tree = ast.parse(textwrap.dedent(body))
    except SyntaxError:
        return None
    found: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Compare) or not node.ops:
            continue
        if not isinstance(node.ops[0], ast.Eq):
            continue
        left, right = node.left, node.comparators[0]
        if isinstance(right, ast.Attribute) and right.attr == "name":
            left, right = right, left
        if not (isinstance(left, ast.Attribute) and left.attr == "name"):
            continue
        if isinstance(right, ast.Constant) and isinstance(right.value, str):
            found.add(right.value)
    return found


def unchecked_sub_goals(folder: Path, catalogue: Catalogue) -> list[str]:
    """Scenarios naming a sub-goal the catalogue settles in code with no check file to settle it."""
    settled = {one.name for one in catalogue.sub_goals if one.deterministic()}
    if not settled:
        return []
    problems: list[str] = []
    for scenario_dir in sorted(
        one for one in (Path(folder) / SCENARIOS).glob("*") if one.is_dir()
    ):
        body = scenario_dir / "scenario.json"
        if not body.is_file():
            continue
        try:
            named = json.loads(body.read_text(encoding="utf-8")).get("sub_goals") or []
        except (OSError, ValueError):
            continue
        missing = [
            name
            for name in named
            if name in settled
            and not (scenario_dir / "checks" / f"{name}.py").is_file()
        ]
        if missing:
            problems.append(
                f"{scenario_dir.name}: {', '.join(sorted(missing))} settled in code by the "
                "catalogue but no check file was written, so nothing would measure it. Define "
                "it again with add_sub_goal and save"
            )
    return problems


def check_file_drift(
    folder: Path,
    catalogue: Catalogue,
    *,
    scenarios: Mapping[str, Scenario] | None = None,
) -> list[str]:
    """Check files that are not exactly what the catalogue would write.

    Runs execute `checks/*.py`, but sealing proves the catalogue, so a file edited, added or left
    behind would grade something nothing proved."""
    problems: list[str] = []
    for scenario_dir in sorted(
        one for one in (Path(folder) / SCENARIOS).glob("*") if one.is_dir()
    ):
        scenario = (
            scenarios[scenario_dir.name]
            if scenarios is not None and scenario_dir.name in scenarios
            else read_folder(Path(folder), scenario_dir.name)
        )
        if scenario is None:
            continue
        wanted = {
            f"{name}.py": check_file(sub_goal)
            for name in scenario.sub_goals
            if (sub_goal := catalogue.named(name)) is not None and sub_goal.deterministic()
        }
        checks = scenario_dir / "checks"
        present = {
            path.relative_to(checks).as_posix(): path
            for path in sorted(checks.rglob("*"))
            if path.is_file()
        }
        missing = sorted(set(wanted) - set(present))
        stray = sorted(set(present) - set(wanted))
        drifted = sorted(
            name
            for name in set(wanted) & set(present)
            if present[name].read_bytes() != wanted[name].encode("utf-8")
        )
        for label, names in (("missing", missing), ("stray", stray), ("changed", drifted)):
            if names:
                problems.append(f"{scenario_dir.name}: {label} check files {', '.join(names)}")
    return problems


def unasserted_behaviour(scenarios: list[Scenario], folder: Path) -> list[str]:
    """The claimed last call of a reference solution that no check for that scenario reads."""
    problems: list[str] = []
    for scenario in scenarios:
        used = [step.tool for step in (scenario.solution or []) if step.tool]
        if not used:
            continue
        checks = folder_for(folder, scenario.name) / "checks"
        if not checks.is_dir():
            continue
        asserted = ""
        for check in sorted(checks.glob("*.py")):
            asserted += check.read_text(encoding="utf-8", errors="replace").split("if __name__")[0]
        outcome = used[-1]
        claimed = f"{scenario.name} {scenario.tests or ''}".lower()
        spoken = [word for word in re.split(r"[^a-z]+", outcome.lower()) if len(word) > 3]
        # Adjacent words only: matching them separately flagged unrelated tests lines.
        together = re.search(r"\W+".join(spoken), claimed) if spoken else None
        if outcome not in asserted and together:
            problems.append(
                f"{scenario.name}: it says it tests {outcome}, its reference solution ends there, "
                "and no check mentions it, so an agent that stops short of it passes anyway"
            )
    return problems


def check_problems(folder: Path) -> list[str]:
    """Checks that touch neither world nor arguments, or that read the same tool call twice."""
    problems: list[str] = []
    plumbing = 0
    for scenario_dir in sorted(one for one in (folder / SCENARIOS).glob("*") if one.is_dir()):
        by_tool: dict[str, list[str]] = defaultdict(list)
        for check in sorted(scenario_dir.glob("checks/*.py")):
            body = check.read_text(encoding="utf-8").split("if __name__")[0]
            inside = body.replace("def check(world, calls):", "")
            reads_world = "world" in inside
            reads_arguments = "arguments" in inside
            if not reads_world and not reads_arguments:
                plumbing += 1
            if not reads_world:
                selected = _tools_selected(inside)
                if selected is None:
                    problems.append(
                        f"{scenario_dir.name}: {check.stem} doesn't parse on Python "
                        f"{KIT_PYTHON}, so it was not compared with the scenario's other checks"
                    )
                    continue
                for tool in selected:
                    by_tool[tool].append(check.stem)
        for tool, names in sorted(by_tool.items()):
            if len(names) > 1:
                problems.append(
                    f"{scenario_dir.name}: {', '.join(sorted(names))} all read the same {tool} call "
                    "and none of them reads the world, so they are one claim written more than once"
                )
    if plumbing:
        problems.append(
            f"{plumbing} checks assert only that a tool was called, touching neither its arguments "
            "nor the world. Every agent that reaches the tool passes them."
        )
    return problems
