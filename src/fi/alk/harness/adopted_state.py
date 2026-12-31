"""Scenarios a world that keeps its data in the agent's own state cannot be graded on yet.

A builder that adopts the agent's in-memory state freezes it as ``state.json`` beside the world. A
hosted run reads the world back from its database as rows; the build carries each collection as one
row per record or value (``KEY_COLUMN``, ``ORDER_COLUMN``, ``DOC_COLUMN``) and seals how it was shaped
(``SHAPES_FILE``), so a hosted world hands setup and ready the same mappings keyed by id, in the same
order, the authoring world does. Carried collections are read-only on a hosted world. Until checks
can be proved on the hosted world, a scenario with any code check, or whose setup writes a carried
collection, is left out of the validated set and says so; scenarios judged on the call itself are
unaffected.

Kept free of heavy imports: the scenario index, the hosted run and the build all read it.
"""

from __future__ import annotations

import ast
import json
import logging
import re
import sqlite3
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Collection, Iterable, Mapping, Sequence

# What the agent's own state is frozen as, in an authoring folder.
STATE_FILE = "state.json"
# The scenarios left out, in a built bundle (sealed with it) and, beside the generic-harness
# artifacts, in the authoring folder the scenario index is written from.
EXCLUDED_FILE = "excluded-scenarios.json"
# How each collection the frozen state carried into the hosted seed reads back, in the bundle's
# ``seed`` folder beside the seed it describes. A file of the bundle, so the bundle's digest covers
# it: which tables a hosted world gives back keyed by id cannot change without changing the bundle.
# Version 3 is the one-row-per-record encoding below, each record held as the JSON text it was
# written as; a record of any other version is refused (version 2 held it as jsonb, which reads a
# float such as 1e+16 back as an integer).
SHAPES_FILE = "adopted-state-shapes.json"
SHAPES_VERSION = 3
# A carried table's columns: the key of a keyed collection's record (`InProcessStore.ID`), the
# position the record or value was written at, and the record or value itself, as JSON text
# exactly as written: a text column, never jsonb, so the database cannot rewrite a number.
KEY_COLUMN = "_id"
ORDER_COLUMN = "_ord"
DOC_COLUMN = "doc"
# A collection's shape: records keyed by id, plain values keyed by id, a list of records, a list of
# plain values, or one plain value.
KEYED = "keyed"
KEYED_VALUES = "keyed_values"
ROWS = "rows"
VALUES = "values"
SCALAR = "scalar"
KINDS = frozenset({KEYED, KEYED_VALUES, ROWS, VALUES, SCALAR})

CHECK_UNSUPPORTED = "adopted_state_check_unsupported"
WRITE_UNSUPPORTED = "adopted_state_write_unsupported"
NOT_HOSTED = "adopted_state_not_hosted"
INVALID = "adopted_state_invalid"
# The codes a scenario left out of the validated set is noticed with.
EXCLUSION_CODES = frozenset({CHECK_UNSUPPORTED, WRITE_UNSUPPORTED})

UNSUPPORTED_TEXT = "code-checked scenarios are not supported on adopted-state worlds yet"
WRITE_TEXT = "carried collections are read-only on hosted worlds"

# The largest frozen state a build will carry into the hosted seed, and the most it will hold.
MAX_STATE_BYTES = 4 * 1024 * 1024
MAX_STATE_ROWS = 100_000
MAX_COLLECTIONS = 256
MAX_COLUMNS = 128
# A hosted world's bare state() leaves out any table over its row cap (world/handle.py STATE_ROW_CAP),
# so a carried collection past it would read in authoring and be missing on hosted. Kept equal to that cap.
MAX_COLLECTION_ROWS = 5000
MAX_DEPTH = 64
# The longest key of a keyed collection, in UTF-8 bytes. The key is the carried table's primary key, and a
# PostgreSQL btree index entry past about 2.7kB fails the hosted seed; refused at build well short of that.
MAX_KEY_BYTES = 1024

# The world handle's verbs that write a collection, named first by setup code.
_WRITE_VERBS = frozenset({"put", "change", "drop"})
# World handle attributes that expose only the recorded tool-call log (never world state).
_CALL_ONLY_WORLD_ATTRS = frozenset({"calls", "events"})
# Dynamic introspection/execution builtins that defeat static classification.
_FORBIDDEN_DYNAMIC_NAMES = frozenset(
    {
        "getattr",
        "setattr",
        "delattr",
        "hasattr",
        "vars",
        "dir",
        "eval",
        "exec",
        "globals",
        "locals",
        "breakpoint",
        "__import__",
        "open",
        "type",
        "object",
        "super",
        "builtins",
        "__builtins__",
        "inspect",
        "sys",
    }
)

_log = logging.getLogger(__name__)


class AdoptedStateError(ValueError):
    """Frozen state or the scenario set cannot be carried honestly; ``code`` is the typed reason."""

    def __init__(self, message: str, code: str = INVALID) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Exclusion:
    """One scenario left out of the validated set: the code checks, and the carried collections its setup writes,
    that put it there."""

    scenario_key: str
    name: str
    checks: tuple[str, ...]
    writes: tuple[str, ...] = ()

    @property
    def code(self) -> str:
        return CHECK_UNSUPPORTED if self.checks else WRITE_UNSUPPORTED

    @property
    def message(self) -> str:
        reasons = []
        if self.checks:
            reasons.append(f"its checks ({', '.join(self.checks)}) read the world's state; {UNSUPPORTED_TEXT}")
        if self.writes:
            reasons.append(f"its setup writes {', '.join(self.writes)}; {WRITE_TEXT}")
        return f"{self.scenario_key} is excluded: " + "; ".join(reasons)

    @property
    def limitation(self) -> str:
        return f"{self.code}: {self.message}"

    def notice(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "scenario": self.scenario_key,
            "checks": list(self.checks),
            **({"writes": list(self.writes)} if self.writes else {}),
            "message": self.message,
        }

    def document(self) -> dict[str, Any]:
        return {
            "scenario_key": self.scenario_key,
            "name": self.name,
            "checks": list(self.checks),
            **({"writes": list(self.writes)} if self.writes else {}),
            "code": self.code,
            "message": self.message,
        }


def is_adopted(authoring: Path) -> bool:
    """Whether this world's data lives in the agent's own state rather than in its database."""
    return (Path(authoring) / STATE_FILE).is_file()


def carried_collections(authoring: Path) -> frozenset[str]:
    """The collections of ``authoring``'s frozen state a hosted seed carries as tables of their own: every one but
    those a table of the authoring ``world.sqlite`` already holds, which wins, as the build has it. Empty when there
    is no frozen state, or none that can be read: the build refuses that on its own."""
    authoring = Path(authoring)
    path = authoring / STATE_FILE
    try:
        if not path.is_file() or path.stat().st_size > MAX_STATE_BYTES:
            return frozenset()
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return frozenset()
    # A state that is not a mapping is the one collection ``state``, as the build carries it.
    names = {str(name) for name in state} if isinstance(state, dict) else (set() if state is None else {"state"})
    world = authoring / "world.sqlite"
    if names and world.is_file():
        try:
            with closing(sqlite3.connect(f"file:{world}?mode=ro", uri=True)) as connection:
                names -= {
                    str(name) for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
                }
        except sqlite3.Error:
            # A world that cannot be read shadows nothing: every collection counts as carried.
            pass
    return frozenset(names)


def setup_writes(source: str, carried: Collection[str]) -> tuple[str, ...]:
    """The carried collections ``source`` writes by name: each ``put``, ``change`` or ``drop`` call whose collection
    is a string naming one. A call whose collection is computed cannot be told here; a hosted world refuses it when it
    runs (`WRITE_UNSUPPORTED`). Source that does not parse names none: loading it fails on its own."""
    if not carried or not source:
        return ()
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return ()
    found: set[str] = set()
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in _WRITE_VERBS
        ):
            continue
        named = node.args[0] if node.args else next(
            (keyword.value for keyword in node.keywords if keyword.arg == "collection"), None
        )
        if isinstance(named, ast.Constant) and isinstance(named.value, str) and named.value in carried:
            found.add(named.value)
    return tuple(sorted(found))


def collections_used(source: str, collections: Collection[str], hosted: Collection[str] = ()) -> tuple[str, ...]:
    """The ``collections``, none of them a ``hosted`` table, that setup or ready ``source`` cannot do without.

    Repair is told to take these out, so only what the code says outright counts: a collection it looks up by name in
    ``world.state()``, or writes (`setup_writes`). When the source names a hosted table too, the failure may be that
    table's, so a lookup that allows for a missing collection (``get``, ``in``) or may not run does not count.

    A world with no hosted tables cannot answer ``world.state()`` at all. There, when the state is handed on or looked
    up by a computed key, a collection named by any string in ``source`` counts, and code that goes through the whole
    state and looks up nothing by name depends on them all.
    """
    if not collections or not source:
        return ()
    try:
        nodes = list(ast.walk(ast.parse(source)))
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return ()

    def unwrapped(node: ast.AST | None) -> ast.AST | None:
        """``world.state()`` in ``world.state() or {}``."""
        return node.values[0] if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or) else node

    def is_state_call(node: ast.AST | None) -> bool:
        return isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "state"

    bindings = [
        (target.id, unwrapped(node.value))
        for node in nodes
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) and is_state_call(unwrapped(node.value))
        for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
        if isinstance(target, ast.Name)
    ]
    bound = Counter(name for name, _ in bindings)
    # A name that is also given another value, anywhere in the source, may hold that value where it is read.
    assigned = Counter(
        node.arg if isinstance(node, ast.arg) else node.id
        for node in nodes
        if isinstance(node, ast.arg) or (isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load))
    )
    aliases = {name for name, count in bound.items() if assigned[name] == count}

    def is_state(node: ast.AST | None) -> bool:
        return is_state_call(node) or (
            isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in aliases
        )

    # Code that need not run, or may fail and be caught: a lookup there is no proof the collection is needed.
    branches: list[ast.AST] = []
    for node in nodes:
        if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
            branches += node.values[1:]
        elif isinstance(node, ast.IfExp):
            branches += [node.body, node.orelse]
        elif isinstance(node, ast.If):
            branches += [*node.body, *node.orelse]
        elif isinstance(node, ast.Try):
            branches += [*node.body, *node.handlers]
        elif isinstance(node, ast.match_case):
            branches += node.body
    skippable = {node for branch in branches for node in ast.walk(branch)}

    required: set[Any] = set()
    optional: set[Any] = set()
    followed: set[ast.AST | None] = {value for name, value in bindings if name in aliases}
    iterated = False
    for node in nodes:
        state: ast.AST | None = None
        key: ast.AST | None = None
        named = required
        if isinstance(node, ast.Subscript):
            state, key = node.value, node.slice
        elif isinstance(node, ast.Compare) and isinstance(node.ops[0], (ast.In, ast.NotIn)):
            state, key, named = node.comparators[0], node.left, optional
        elif isinstance(node, (ast.For, ast.comprehension)):
            state = node.iter
        elif is_state_call(node) and node.args:  # world.state("orders")
            state, key = node, node.args[0]
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == "get" and node.args:
                state, key, named = node.func.value, node.args[0], optional
            elif node.func.attr in ("items", "keys", "values"):
                state = node.func.value
        state = unwrapped(state)
        if not is_state(state):
            continue
        if isinstance(key, ast.Constant):
            (optional if node in skippable else named).add(key.value)
            followed.add(state)
        elif key is None:
            iterated = True
            followed.add(state)
    strings = {node.value for node in nodes if isinstance(node, ast.Constant) and isinstance(node.value, str)}
    used = required | optional
    if hosted:
        if _names_any(strings, hosted):
            used = required - optional
    elif iterated and not used:
        return tuple(sorted(collections))
    elif any(is_state(node) and node not in followed for node in nodes):
        used |= strings
    return tuple(sorted((used & set(collections)).union(setup_writes(source, collections))))


def _names_any(strings: Iterable[str], tables: Iterable[str]) -> bool:
    """Whether one of ``strings`` has one of ``tables`` in it as a word, as a lookup or a SQL query does."""
    text = "\n".join(strings)
    return any(re.search(rf"(?<!\w){re.escape(table)}(?!\w)", text, re.IGNORECASE) for table in tables)


def not_carried_message(names: Sequence[str]) -> str:
    """Why a scenario that depends on ``names`` fails on a hosted world and what to change, for repair and the user."""
    listed = ", ".join(name[:40] for name in names[:10])
    if len(names) > 10:
        listed += f" and {len(names) - 10} more"
    return (
        f"{NOT_HOSTED}: the scenario uses {listed}, which the agent keeps in its own state and not in the world's "
        "database. A hosted world holds only the database. Write the scenario's setup and ready code without that "
        "data, or keep the data in database tables."
    )


def is_call_only_check(source: str, *, entry: str = "check") -> bool:
    """Conservatively classify whether check ``source`` reads only tool calls and never world state.

    Returns ``True`` only when AST analysis proves that:
    - ``source`` parses cleanly and contains only an optional leading module docstring, optional
      ``from __future__ import annotations``, and a single undecorated top-level ``entry``
      function taking 1 or 2 positional parameters (no ``*args``, ``**kwargs``, or keyword-only
      parameters);
    - no imports appear inside the function, no dynamic introspection/runtime names appear
      anywhere in the module, and no dunder attribute access (``__...``) appears anywhere;
    - every reference to the first parameter (``world``) is a read-only ``Load`` attribute access
      of an allowed call-log accessor (``world.calls`` or ``world.events``), never ``world.state()``,
      ``world.get``, record/row readers, ``world.read_only()``, mutation/deletion, aliasing,
      exception-handler rebinding, or passing ``world`` to a helper; and
    - the check actually reads the ``calls`` parameter or ``world.calls`` / ``world.events``.

    Any doubt fails closed and returns ``False`` (treated as a world-state check).
    """
    if not isinstance(source, str) or not source.strip():
        return False
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return False

    function: ast.FunctionDef | ast.AsyncFunctionDef | None = None
    for idx, stmt in enumerate(tree.body):
        if (
            idx == 0
            and isinstance(stmt, ast.Expr)
            and isinstance(stmt.value, ast.Constant)
            and isinstance(stmt.value.value, str)
        ):
            continue
        if (
            isinstance(stmt, ast.ImportFrom)
            and stmt.module == "__future__"
            and stmt.level == 0
            and stmt.names
            and all(alias.name == "annotations" and alias.asname is None for alias in stmt.names)
        ):
            continue
        if (
            isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
            and stmt.name == entry
            and function is None
        ):
            function = stmt
            continue
        return False

    if function is None or function.decorator_list:
        return False
    if (
        function.args.vararg is not None
        or function.args.kwarg is not None
        or function.args.kwonlyargs
    ):
        return False
    params = [arg.arg for arg in (*function.args.posonlyargs, *function.args.args)]
    if not (1 <= len(params) <= 2):
        return False
    world_param = params[0]
    calls_param = params[1] if len(params) == 2 else ""

    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in _FORBIDDEN_DYNAMIC_NAMES:
            return False
        if isinstance(node, ast.Attribute) and node.attr.startswith("__"):
            return False

    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(function):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent

    reads_calls = False
    for node in ast.walk(function):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            return False
        if isinstance(node, ast.ExceptHandler) and node.name == world_param:
            return False
        if node is not function and isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
        ):
            nested_args = [
                arg.arg
                for arg in (
                    *node.args.posonlyargs,
                    *node.args.args,
                    *node.args.kwonlyargs,
                )
            ]
            if node.args.vararg is not None:
                nested_args.append(node.args.vararg.arg)
            if node.args.kwarg is not None:
                nested_args.append(node.args.kwarg.arg)
            if world_param in nested_args:
                return False

        if not isinstance(node, ast.Name):
            continue
        if node.id == world_param:
            if not isinstance(node.ctx, ast.Load):
                return False
            parent = parents.get(node)
            if not (
                isinstance(parent, ast.Attribute)
                and parent.value is node
                and isinstance(parent.ctx, ast.Load)
                and parent.attr in _CALL_ONLY_WORLD_ATTRS
            ):
                return False
            reads_calls = True
        elif calls_param and node.id == calls_param and isinstance(node.ctx, ast.Load):
            reads_calls = True

    return reads_calls


def excluded_scenarios(root: Path, carried: Collection[str] = ()) -> list[Exclusion]:
    """Every scenario under ``root`` with a world-state code check, or whose setup writes one of
    the ``carried`` collections (`setup_writes`), in folder order.

    A scenario that is judged-only (`prove.judged_only`) or whose code checks are all
    conservatively classified as call-only (`is_call_only_check`) stays in the hosted suite
    unless its setup writes a carried collection. Any doubt in static classification counts as a
    world-state check. Fails closed: a scenario that cannot be read, a missing catalogue, or a
    stray unlisted check file raises ``AdoptedStateError``.
    """
    from .catalogue import CATALOGUE, load_catalogue
    from .folder import SCENARIOS, read_folder
    from .prove import checks_for, judged_only

    root = Path(root)
    folders = root / SCENARIOS
    named = sorted(path for path in folders.iterdir() if path.is_dir()) if folders.is_dir() else []
    if not named:
        return []
    if not (root / CATALOGUE).is_file():
        raise AdoptedStateError(f"{CATALOGUE} is missing, so no scenario's checks can be told")
    try:
        catalogue = load_catalogue(root)
    except (OSError, ValueError) as exc:
        raise AdoptedStateError(f"{CATALOGUE} cannot be read: {type(exc).__name__}") from exc
    found: list[Exclusion] = []
    for folder in named:
        try:
            scenario = read_folder(root, folder.name)
        except Exception as exc:  # noqa: BLE001 - every reason a scenario cannot be read
            raise AdoptedStateError(f"scenario {folder.name} cannot be read: {type(exc).__name__}") from exc
        if scenario is None:
            raise AdoptedStateError(f"scenario {folder.name} has no scenario.json")
        writes = setup_writes(scenario.setup_code, carried)
        if judged_only(scenario, catalogue):
            # A run grades every `checks/<goal>.py` it finds, whatever the catalogue says: a check file the catalogue
            # does not settle in code would be graded on a scenario counted as judged-only.
            stray = sorted(
                name for name in scenario.sub_goals if (folder / "checks" / f"{name}.py").is_file()
            )
            if stray:
                raise AdoptedStateError(
                    f"scenario {folder.name} has check files the catalogue does not settle in code "
                    f"({', '.join(stray)}); save the scenario again"
                )
            if not writes:
                continue
            checks: tuple[str, ...] = ()
        else:
            code_checks = checks_for(scenario, catalogue)
            known = {name for name, _source in code_checks}
            stray = sorted(
                name
                for name in scenario.sub_goals
                if name not in known and (folder / "checks" / f"{name}.py").is_file()
            )
            if stray:
                raise AdoptedStateError(
                    f"scenario {folder.name} has check files the catalogue does not settle in code "
                    f"({', '.join(stray)}); save the scenario again"
                )
            checks = tuple(
                name for name, source in code_checks if not is_call_only_check(source)
            )
            if not checks and not writes:
                continue
        found.append(
            Exclusion(
                scenario_key=scenario.scenario_key or folder.name,
                name=scenario.name,
                checks=checks,
                writes=writes,
            )
        )
    return found


def write_excluded(root: Path, items: Sequence[Exclusion]) -> Path:
    # Whole or not at all: the scenario index reads it while other writers run beside it.
    from .json_file import write_json_atomic

    path = Path(root) / EXCLUDED_FILE
    write_json_atomic(path, {"scenarios": [item.document() for item in items]})
    return path


def read_excluded(root: Path, *, required: bool = False) -> list[Exclusion]:
    """The scenarios left out, from ``root``'s exclusions file. Absent means none, unless ``required``."""
    path = Path(root) / EXCLUDED_FILE
    if not path.is_file():
        if required:
            raise AdoptedStateError(f"{EXCLUDED_FILE} is missing from the adopted-state bundle")
        return []
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
        items = body["scenarios"]
        return [
            Exclusion(
                scenario_key=str(item["scenario_key"]),
                name=str(item.get("name") or ""),
                checks=tuple(str(check) for check in item["checks"]),
                writes=tuple(str(written) for written in item.get("writes") or ()),
            )
            for item in items
        ]
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise AdoptedStateError(f"{EXCLUDED_FILE} cannot be read: {type(exc).__name__}") from exc


def exclusion_markers(root: Path) -> dict[str, dict[str, Any]]:
    """What the scenario index adds to an excluded scenario's entry, by scenario key only: a name can be given to
    another scenario after a rename. Empty when ``root`` holds no exclusions, so an index for any other world is
    unchanged."""
    try:
        items = read_excluded(Path(root) / "generic-harness")
    except AdoptedStateError as exc:
        # Every index writer calls this, so the index is still written; the sealed record still refuses the runs.
        _log.warning("scenario index written without exclusion markers: %s", exc)
        return {}
    return {
        item.scenario_key: {
            "excluded": True,
            "excluded_reason": item.code,
            "excluded_checks": list(item.checks),
            **({"excluded_writes": list(item.writes)} if item.writes else {}),
            "notice": item.message,
        }
        for item in items
    }


def key_of(scenario: Any) -> str:
    """The key a hosted run's manifest names a scenario by."""
    return str(getattr(scenario, "source_scenario_key", None) or scenario.scenario_key)


def split(scenarios: Iterable[Any], excluded: Sequence[Exclusion]) -> tuple[list[Any], list[Any]]:
    """``(active, left_out)``. An exclusion naming no scenario is an error: nothing may drop out
    of the set without being named, and nothing named may be graded."""
    held = {item.scenario_key for item in excluded}
    scenarios = list(scenarios)
    unknown = sorted(held - {key_of(one) for one in scenarios})
    if unknown:
        raise AdoptedStateError("excluded scenarios not in the bundle: " + ", ".join(unknown))
    return (
        [one for one in scenarios if key_of(one) not in held],
        [one for one in scenarios if key_of(one) in held],
    )


def refusal(selected: Mapping[str, Exclusion]) -> str:
    """Why a run that asks for these scenarios is refused."""
    codes = sorted({item.code for item in selected.values()})
    return (
        ", ".join(codes)
        + ": "
        + "; ".join(item.message for _key, item in sorted(selected.items()))
        + ". Select scenarios judged on the call itself"
        + (" whose setup writes no carried collection" if WRITE_UNSUPPORTED in codes else "")
        + "."
    )


def shape_of(group: Any) -> dict[str, str]:
    """How one collection of the frozen state reads back.

    Per collection, never per record: changed records leave it as it was. An empty collection reads back
    as records (``{}`` keyed, ``[]`` a list). A collection that mixes records with plain values, or a keyed
    record that carries its own ``_id`` field (the name the authoring world gives its key in a record's row),
    has no one shape to read back in, so it is refused rather than guessed at."""
    if isinstance(group, dict):
        records = [value for value in group.values() if isinstance(value, dict)]
        if records and len(records) != len(group):
            raise AdoptedStateError(
                "mixes records with plain values under its keys, so it cannot be read back in that shape"
            )
        if any(KEY_COLUMN in record for record in records):
            raise AdoptedStateError(
                f"has a record with its own {KEY_COLUMN} field, the name its key is given in its row"
            )
        return {"kind": KEYED if records or not group else KEYED_VALUES}
    if isinstance(group, list):
        records = [item for item in group if isinstance(item, dict)]
        if records and len(records) != len(group):
            raise AdoptedStateError("mixes records with plain values, so it cannot be read back in that shape")
        return {"kind": ROWS if records or not group else VALUES}
    return {"kind": SCALAR}


def write_shapes(seed: Path, shapes: Mapping[str, Mapping[str, str]]) -> Path:
    """Write how each carried collection reads back beside the seed, the same bytes for the same shapes."""
    path = Path(seed) / SHAPES_FILE
    body = {"version": SHAPES_VERSION, "collections": {name: dict(shape) for name, shape in shapes.items()}}
    path.write_text(json.dumps(body, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    return path


def read_shapes(seed: Path) -> dict[str, dict[str, str]] | None:
    """How each carried collection reads back, from the record sealed in ``seed``; None when there is none,
    which is every world that does not keep its data in the agent's own state. A record that cannot be read
    is an error, never a world read back as plain tables."""
    path = Path(seed) / SHAPES_FILE
    if not path.is_file():
        return None
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
        if body["version"] != SHAPES_VERSION:
            raise ValueError(f"version {body['version']!r}")
        shapes = {str(name): {"kind": str(shape["kind"])} for name, shape in body["collections"].items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise AdoptedStateError(f"{SHAPES_FILE} cannot be read: {type(exc).__name__}") from exc
    unknown = sorted(name for name, shape in shapes.items() if shape["kind"] not in KINDS)
    if unknown:
        raise AdoptedStateError(f"{SHAPES_FILE} names a shape it does not know for {unknown[0][:40]!r}")
    return shapes


def declared_table(shape: Mapping[str, str]) -> tuple[dict[str, str], tuple[str, ...]]:
    """The table a build declares for a carried collection of ``shape``, as the hosted database inspects it once
    migrated: each column's native type (``format_type``), and the primary key. A keyed collection is keyed by
    ``KEY_COLUMN``, any other by ``ORDER_COLUMN``; the record is text in both, never jsonb."""
    if shape["kind"] in (KEYED, KEYED_VALUES):
        return {KEY_COLUMN: "text", ORDER_COLUMN: "bigint", DOC_COLUMN: "text"}, (KEY_COLUMN,)
    return {ORDER_COLUMN: "bigint", DOC_COLUMN: "text"}, (ORDER_COLUMN,)


def read_back(table: str, rows: Sequence[Mapping[str, Any]], shape: Mapping[str, str]) -> Any:
    """One carried collection as the authoring world gives it, from the rows the hosted database holds.

    Each row holds one record or value in ``DOC_COLUMN``, as the JSON text it was written as, at its position in
    ``ORDER_COLUMN``; the rows are read in that order, whatever order the database gives them in. A keyed
    collection is ``{key: record}`` with the key from ``KEY_COLUMN``, a list is its records or values, and one
    value is that value. A row with no key, position or record, a record that is not JSON text, or two rows under
    one key or at one position, is an error rather than one of them silently winning; so is more than one row for
    one value."""
    kind = shape["kind"]
    keyed = kind in (KEYED, KEYED_VALUES)
    keys: set[Any] = set()
    placed: dict[int, tuple[Mapping[str, Any], Any]] = {}
    for row in rows:
        if keyed:
            key = row.get(KEY_COLUMN)
            if key is None:
                raise AdoptedStateError(f"{table[:40]!r} is keyed by {KEY_COLUMN}, but a row has none")
            if key in keys:
                raise AdoptedStateError(
                    f"{table[:40]!r} is keyed by {KEY_COLUMN}, but more than one row has the same one"
                )
            keys.add(key)
        position = row.get(ORDER_COLUMN)
        if not isinstance(position, int) or isinstance(position, bool):
            raise AdoptedStateError(f"{table[:40]!r} is ordered by {ORDER_COLUMN}, but a row has none")
        if position in placed:
            raise AdoptedStateError(
                f"{table[:40]!r} is ordered by {ORDER_COLUMN}, but more than one row has the same one"
            )
        if DOC_COLUMN not in row:
            raise AdoptedStateError(f"{table[:40]!r} holds each record in {DOC_COLUMN}, but a row has none")
        placed[position] = (row, _decoded(table, row[DOC_COLUMN]))
    ordered = [placed[position] for position in sorted(placed)]
    if kind == SCALAR:
        if len(ordered) > 1:
            raise AdoptedStateError(
                f"{table[:40]!r} holds one value, but the database holds {len(ordered)} rows for it"
            )
        return ordered[0][1] if ordered else None
    if keyed:
        return {row[KEY_COLUMN]: value for row, value in ordered}
    return [value for _row, value in ordered]


def _no_constant(name: str) -> Any:
    raise ValueError(f"non-finite number {name}")


def _decoded(table: str, doc: Any) -> Any:
    """One carried record or value from the JSON text its ``DOC_COLUMN`` cell holds, exactly as written: a float
    stays a float and a string that reads as a number stays a string. Anything else in the cell is an error."""
    if not isinstance(doc, str):
        raise AdoptedStateError(
            f"{table[:40]!r} holds each record in {DOC_COLUMN} as JSON text, but a row holds {type(doc).__name__}"
        )
    try:
        return json.loads(doc, parse_constant=_no_constant)
    except (ValueError, RecursionError) as exc:
        raise AdoptedStateError(
            f"{table[:40]!r} holds each record in {DOC_COLUMN} as JSON text, but a row's cannot be read "
            f"({type(exc).__name__})"
        ) from None


def not_hosted_message(excluded: Sequence[Exclusion]) -> str:
    """The one line a build with nothing left to validate fails with, keys first."""
    keys = ", ".join(item.scenario_key for item in excluded)
    reasons = [
        *([UNSUPPORTED_TEXT] if any(item.checks for item in excluded) else []),
        *([WRITE_TEXT] if any(item.writes for item in excluded) else []),
    ]
    details = "".join(
        f". {label}: " + "; ".join(f"{item.scenario_key}: {', '.join(getattr(item, field))}" for item in held)
        for label, field in (("Checks", "checks"), ("Writes", "writes"))
        if (held := [item for item in excluded if getattr(item, field)])
    )
    return (
        f"validating_environment/{NOT_HOSTED}: all {len(excluded)} scenarios are excluded ({keys}); "
        + "; ".join(reasons)
        + details
    )
