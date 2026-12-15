"""Whether what the agent or the simulated people see gives a scenario's answer away.

Structural, with no phrase list. Grader-only text (what the checks and judges expect) is compared
with the text each audience is given: an 8-word span repeated, a literal a check compares against
that the world does not hold, or a sub-goal's multi-word name. Whether the agent's process can
*open* the grader files is a separate question, answered by the runtime boundary, not here.
"""

from __future__ import annotations

import ast
import functools
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .actors import evaluator_only_paths
from .catalogue import Catalogue
from .contract import AgentContract
from .proof_records import LeakRecord
from .scenario import Scenario

SHINGLE = 8
INSTRUCTION_SHINGLE = 20
INSTRUCTION_OVERLAP_RATIO = 0.5
EXCERPT = 120


@dataclass
class Leak:
    who: str
    field: str
    grader_field: str
    excerpt: str

    def as_dict(self) -> LeakRecord:
        return LeakRecord(who=self.who, field=self.field, grader_field=self.grader_field, excerpt=self.excerpt)


def normalise(text: str) -> str:
    text = str(text or "").casefold().replace("_", " ").replace("-", " ")
    text = re.sub(r"[^\w\s.]", " ", text)
    # A decimal point inside a number is kept; any other full stop is punctuation.
    text = re.sub(r"(?<!\d)\.|\.(?!\d)", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _tokens(text: str) -> list[str]:
    return normalise(text).split()


def _contains(haystack: list[str], needle: list[str]) -> int:
    """Index of `needle` as a contiguous token run in `haystack`, or -1."""
    if not needle or len(needle) > len(haystack):
        return -1
    for at in range(len(haystack) - len(needle) + 1):
        if haystack[at : at + len(needle)] == needle:
            return at
    return -1


def _excerpt(tokens: list[str]) -> str:
    return " ".join(tokens)[:EXCERPT]


def _returned(value: ast.expr) -> list[ast.expr]:
    """The expressions a return can hand back, looking through conditional expressions."""
    if isinstance(value, ast.IfExp):
        return _returned(value.body) + _returned(value.orelse)
    if isinstance(value, ast.BoolOp):
        return [leaf for one in value.values for leaf in _returned(one)]
    return [value]


@functools.lru_cache(maxsize=4096)
def _check_literals_cached(source: str) -> frozenset[str]:
    """String literals with a digit or 3+ tokens, and decimal numbers, from comparison and argument
    positions of a check. Never from a return, a raise or an f-string: a check returns a sentence
    saying what was wrong, and that sentence is ordinary instruction text."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return frozenset()
    excluded: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Raise, ast.JoinedStr)):
            excluded.update(id(inner) for inner in ast.walk(node))
        elif isinstance(node, ast.Return) and node.value is not None:
            # `return None if world... == 42.5 else "wrong"`: the condition is a comparison and
            # its literals count; only what the check can hand back is a sentence.
            for value in _returned(node.value):
                excluded.update(id(inner) for inner in ast.walk(value))
    positions: list[ast.AST] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare):
            positions.append(node.left)
            positions.extend(node.comparators)
        elif isinstance(node, ast.Call):
            positions.extend(node.args)
            positions.extend(keyword.value for keyword in node.keywords)
        elif isinstance(node, ast.Subscript):
            positions.append(node.slice)
    found: set[str] = set()
    for position in positions:
        for inner in ast.walk(position):
            if id(inner) in excluded or not isinstance(inner, ast.Constant):
                continue
            value = inner.value
            if isinstance(value, bool):
                continue
            if isinstance(value, str):
                if any(ch.isdigit() for ch in value) or len(_tokens(value)) >= 3:
                    found.add(value)
            elif isinstance(value, float):
                found.add(f"{value:.2f}" if round(value, 2) == value else repr(value))
    return frozenset(found)


def _check_literals(source: str) -> set[str]:
    return set(_check_literals_cached(source))


def _solution_literals(scenario: Scenario) -> set[str]:
    """Argument values of the reference steps the simulated person would not know: strings with a digit or 3+
    tokens, and decimal numbers. Values the simulated person already holds are dropped by the reader."""
    found: set[str] = set()

    def visit(value: Any) -> None:
        if isinstance(value, bool):
            return
        if isinstance(value, dict):
            for item in value.values():
                visit(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                visit(item)
        elif isinstance(value, str) and not value.startswith("$"):
            if any(ch.isdigit() for ch in value) or len(_tokens(value)) >= 3:
                found.add(value)
        elif isinstance(value, float):
            # As a person would write it: 37.5 and 37.50 are the same answer.
            found.add(repr(value))
            if round(value, 2) == value:
                found.add(f"{value:.2f}")

    for step in getattr(scenario, "solution", None) or []:
        visit(dict(getattr(step, "arguments", None) or {}))
    return found


def _strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from _strings(item)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            yield from _strings(item)
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        yield str(value)


class TextIndex:
    """Pre-tokenized inverted index over immutable text strings (e.g. a world's base state)."""

    def __init__(self, texts: Iterable[str]) -> None:
        self._entries: list[list[str]] = []
        self._posting: dict[str, list[int]] = {}
        seen: set[str] = set()
        for raw in texts:
            if not raw or raw in seen:
                continue
            seen.add(raw)
            tokens = _tokens(raw)
            if not tokens:
                continue
            idx = len(self._entries)
            self._entries.append(tokens)
            for token in set(tokens):
                self._posting.setdefault(token, []).append(idx)

    @classmethod
    def from_world_state(cls, world_state: Mapping[str, Any] | None) -> "TextIndex | None":
        if world_state is None:
            return None
        return cls(_strings(world_state))

    def contains_tokens(self, needle: list[str]) -> bool:
        if not needle:
            return False
        posting = self._posting
        if len(needle) == 1:
            return needle[0] in posting
        lists = [posting.get(token) for token in needle]
        if any(bucket is None for bucket in lists):
            return False
        candidates = min((bucket for bucket in lists if bucket is not None), key=len)
        entries = self._entries
        return any(_contains(entries[idx], needle) >= 0 for idx in candidates)


def _contains_in_tokens(needle: list[str], tokenized_texts: Sequence[list[str]]) -> bool:
    return bool(needle) and any(_contains(tokens, needle) >= 0 for tokens in tokenized_texts)


def _evaluator_only_texts(world_root: Path | None) -> list[tuple[str, str]]:
    """The text of each attached file only the evaluator may read (`knowledge/roles.json`), as grader material."""
    if world_root is None:
        return []

    texts = []
    for path in evaluator_only_paths(Path(world_root)):
        try:
            texts.append((f"evaluator_only:{path}", (Path(world_root) / path).read_text(encoding="utf-8")))
        except (OSError, UnicodeDecodeError):
            continue
    return texts


def _takes_part(scenario: Scenario, actor: Mapping[str, Any]) -> bool:
    actor_id = actor.get("id")
    start = getattr(scenario, "starts_with", None)
    if isinstance(start, dict) and start.get("actor") == actor_id:
        return True
    return any(isinstance(one, dict) and one.get("id") == actor_id for one in getattr(scenario, "actors", None) or [])



_KV_LINE = re.compile(r"^\s*(?:[-*]\s*)?([A-Za-z][A-Za-z0-9 _/-]{1,40})\s*:\s*(.+)$", re.MULTILINE)
_NUM_RE = re.compile(r"(?<![a-z0-9])-?\d+(?:\.\d+)?(?![a-z0-9])", re.IGNORECASE)


def _world_rows(world_state: Mapping[str, Any]) -> Iterable[tuple[str, Mapping[str, Any]]]:
    for table, rows in world_state.items():
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, Mapping):
                    yield str(table), row
        elif isinstance(rows, Mapping):
            for row in rows.values():
                if isinstance(row, Mapping):
                    yield str(table), row


def _world_lookup_field_leaks(
    instruction: str,
    scenario: Any,
    world_state: Mapping[str, Any] | None,
) -> list[Leak]:
    """Flag numeric/lookup attributes from matched world rows copied into caller Key: Value details."""
    if not world_state or not instruction.strip():
        return []
    kv_pairs = [(m.group(1).strip(), m.group(2).strip()) for m in _KV_LINE.finditer(instruction)]
    if not kv_pairs:
        return []

    sent_by_col: dict[str, set[float]] = {}
    solution_text_parts: list[str] = []
    for step in getattr(scenario, "solution", None) or []:
        args = getattr(step, "arguments", None) or {}
        if isinstance(args, Mapping):
            for k, v in args.items():
                solution_text_parts.extend(_strings(v))
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    for tok in _tokens(str(k)):
                        sent_by_col.setdefault(tok, set()).add(float(v))

    context_norm = normalise(instruction + " " + " ".join(solution_text_parts))
    found: list[Leak] = []
    seen: set[str] = set()

    for table, row in _world_rows(world_state):
        row_anchors = [
            normalise(v)
            for v in row.values()
            if isinstance(v, str) and len(normalise(v)) >= 3
        ]
        if not any(anchor and anchor in context_norm for anchor in row_anchors):
            continue
        for col, val in row.items():
            if not isinstance(val, (int, float)) or isinstance(val, bool):
                continue
            col_tokens = set(_tokens(str(col)))
            if not col_tokens or col_tokens <= {"id"}:
                continue
            fval = float(val)
            if any(fval in sent_by_col.get(tok, set()) for tok in col_tokens):
                continue
            grader_field = f"world:{table}.{col}"
            if grader_field in seen:
                continue
            for label, rhs in kv_pairs:
                label_tokens = set(_tokens(label))
                if not (col_tokens <= label_tokens):
                    continue
                nums = [float(n) for n in _NUM_RE.findall(rhs)]
                if any(abs(n - fval) < 1e-9 for n in nums):
                    seen.add(grader_field)
                    found.append(
                        Leak(
                            "simulated person",
                            "instruction",
                            grader_field,
                            f"{label}: {rhs}"[:EXCERPT],
                        )
                    )
                    break
    return found


def leaks(
    scenario: Scenario,
    catalogue: Catalogue,
    contract: AgentContract | None = None,
    world_state: Mapping[str, Any] | None = None,
    actors: Sequence[Mapping[str, Any]] | None = None,
    *,
    world_root: Path | None = None,
    world_index: TextIndex | None = None,
) -> list[Leak]:
    """Every place a visible field repeats grader-only material. `world_state` None skips rule (b)."""
    grader: list[tuple[str, str]] = []
    literals: set[str] = set()
    names: list[str] = []
    for name in getattr(scenario, "sub_goals", None) or []:
        sub_goal = catalogue.named(name)
        if sub_goal is None:
            continue
        names.append(name)
        for field_name in ("what", "judged", "reference", "verifier", "comparison"):
            text = getattr(sub_goal, field_name, "") or ""
            if text.strip():
                grader.append((f"sub_goal:{name}.{field_name}", text))
        if sub_goal.check:
            literals |= _check_literals_cached(sub_goal.check)
    if str(getattr(scenario, "tests", "") or "").strip():
        grader.append(("tests", scenario.tests))
    for control in getattr(scenario, "negative_controls", None) or []:
        grader.append((f"negative_control:{control.name}.why", control.why))
    grader.extend(_evaluator_only_texts(world_root))

    rule_b = world_state is not None
    setup_tokens: list[str] = []
    if rule_b:
        if world_index is None:
            world_index = TextIndex.from_world_state(world_state)
        setup_tokens = _tokens(str(getattr(scenario, "setup_code", "") or ""))

    def _in_world_state(needle: list[str]) -> bool:
        return bool(rule_b and needle) and (
            (world_index is not None and world_index.contains_tokens(needle))
            or _contains(setup_tokens, needle) >= 0
        )

    tool_names: set[str] = set()
    if contract is not None and callable(getattr(contract, "tool_names", None)):
        tool_names.update(str(name) for name in contract.tool_names() if name)
    for step in getattr(scenario, "solution", None) or []:
        step_tool = getattr(step, "tool", None)
        if step_tool:
            tool_names.add(str(step_tool))

    if rule_b:
        literals = {
            one
            for one in literals
            if one not in tool_names and not _in_world_state(_tokens(one))
        }

    persona = getattr(scenario, "persona", None)
    persona_values = persona.model_dump() if hasattr(persona, "model_dump") else (persona or {})
    variables = getattr(scenario, "variables", None) or {}
    instruction = str(getattr(scenario, "instruction", "") or "")
    initial = str((persona_values or {}).get("initial_message") or "")
    # The simulated person's own facts (their variables, persona, instruction and the records the world holds)
    # are theirs to say; any other value the reference sends is the answer.
    person_only_text = [instruction, *_strings(variables)]
    person_only_text += [
        text for key, value in (persona_values or {}).items() if key != "initial_message" for text in _strings(value)
    ]
    person_only_tokens = [_tokens(text) for text in dict.fromkeys(person_only_text) if text]

    def _in_person_or_world(literal: str) -> bool:
        needle = _tokens(literal)
        if not needle:
            return False
        return _contains_in_tokens(needle, person_only_tokens) or _in_world_state(needle)

    answers = {one for one in _solution_literals(scenario) if not _in_person_or_world(one)}
    visible: list[tuple[str, str, str]] = [("simulated person", "instruction", instruction)]
    visible += [("simulated person", f"variables.{key}", text) for key, value in variables.items() for text in _strings(value)]
    visible += [
        ("simulated person", f"persona.{key}", text)
        for key, value in (persona_values or {}).items()
        for text in _strings(value)
    ]
    conversational = getattr(contract, "conversational", True) if contract is not None else True
    interface = str((getattr(scenario, "coverage", None) or {}).get("interface") or "").strip().lower()
    agent_fields = [("persona.initial_message", initial)]
    agent_fields += [(f"variables.{key}", text) for key, value in variables.items() for text in _strings(value)]
    if not conversational:
        agent_fields.append(("instruction", instruction))
    visible += [("tested agent", field_name, text) for field_name, text in agent_fields]
    for actor in actors or []:
        if not isinstance(actor, dict) or not _takes_part(scenario, actor):
            continue
        label = str(actor.get("name") or actor.get("id") or "actor")
        for key in ("instructions", "instruction", "brief", "knowledge"):
            for text in _strings(actor.get(key)):
                visible.append(("actor", f"{label}.{key}", text))

    found: list[Leak] = []
    seen: set[tuple[str, str, str]] = set()

    def add(who: str, field_name: str, grader_field: str, excerpt: str) -> None:
        if (who, field_name, grader_field) not in seen:
            seen.add((who, field_name, grader_field))
            found.append(Leak(who, field_name, grader_field, excerpt))

    grader_tokenized = [(grader_field, _tokens(grader_text)) for grader_field, grader_text in grader]
    instruction_tokens = _tokens(instruction) if conversational else []
    literal_needles = [_tokens(literal) for literal in sorted(literals)] if rule_b else []
    answer_needles = [_tokens(answer) for answer in sorted(answers)]
    name_needles = [(name, needle) for name in names if len(needle := _tokens(name)) >= 2]

    for who, field_name, text in visible:
        tokens = _tokens(text)
        if not tokens:
            continue
        sources = grader_tokenized
        if len(tokens) >= SHINGLE:
            visible_shingles = {tuple(tokens[i : i + SHINGLE]) for i in range(len(tokens) - SHINGLE + 1)}
            for grader_field, grader_tokens in sources:
                for at in range(len(grader_tokens) - SHINGLE + 1):
                    span = grader_tokens[at : at + SHINGLE]
                    if tuple(span) in visible_shingles:
                        add(who, field_name, grader_field, _excerpt(span))
                        break
            if (
                who == "tested agent"
                and conversational
                and field_name == "persona.initial_message"
                and interface != "pasted_blob"
                and len(instruction_tokens) >= SHINGLE
            ):
                # On a conversational agent the caller naturally opens with their request, so an 8-word
                # phrase shared with instruction is expected. Flag only a long verbatim paste or when
                # matching shingles cover at least half of the hidden instruction.
                long_excerpt: str | None = None
                if len(tokens) >= INSTRUCTION_SHINGLE and len(instruction_tokens) >= INSTRUCTION_SHINGLE:
                    long_shingles = {
                        tuple(tokens[i : i + INSTRUCTION_SHINGLE])
                        for i in range(len(tokens) - INSTRUCTION_SHINGLE + 1)
                    }
                    for at in range(len(instruction_tokens) - INSTRUCTION_SHINGLE + 1):
                        span = instruction_tokens[at : at + INSTRUCTION_SHINGLE]
                        if tuple(span) in long_shingles:
                            long_excerpt = _excerpt(span[:SHINGLE])
                            break
                if long_excerpt is not None:
                    add(who, field_name, "instruction", long_excerpt)
                else:
                    covered = bytearray(len(instruction_tokens))
                    first_span: list[str] | None = None
                    for at in range(len(instruction_tokens) - SHINGLE + 1):
                        span = instruction_tokens[at : at + SHINGLE]
                        if tuple(span) in visible_shingles:
                            if first_span is None:
                                first_span = span
                            covered[at : at + SHINGLE] = b"\x01" * SHINGLE
                    if first_span is not None and (sum(covered) / len(instruction_tokens)) >= INSTRUCTION_OVERLAP_RATIO:
                        add(who, field_name, "instruction", _excerpt(first_span))
        for needle in literal_needles:
            if _contains(tokens, needle) >= 0:
                add(who, field_name, "check literal", _excerpt(needle))
        for needle in answer_needles:
            if _contains(tokens, needle) >= 0:
                add(who, field_name, "scenario.solution", _excerpt(needle))
        for name, needle in name_needles:
            if _contains(tokens, needle) >= 0:
                add(who, field_name, f"sub_goal:{name}.name", _excerpt(needle))
    if rule_b:
        for wleak in _world_lookup_field_leaks(instruction, scenario, world_state):
            add(wleak.who, wleak.field, wleak.grader_field, wleak.excerpt)
    return found
