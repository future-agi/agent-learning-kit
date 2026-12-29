from __future__ import annotations

import ast
import json
import logging
import re
import textwrap
from collections.abc import Mapping, Sequence
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from . import secret_shapes
from .setup_hash import compute_setup_hash

logger = logging.getLogger(__name__)

AGENT_SCHEMA_VERSION = "1.0"
MAIN_UNIT_ID = "main"

_REDACTION_MARKERS = secret_shapes.REDACTION_MARKERS
_REDACTED = "[redacted]"
_DIRECTION_ORDER = ("inbound", "outbound")
_AUTHORED_TYPES = ("voice", "chat", "browser")
_AUTHORED_TOOL_KINDS = {"service": "http", "import": "builtin", "construct": "builtin"}
_NAME_MAX = 255

Direction = Literal["inbound", "outbound"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ProviderRef(_Strict):
    provider: str
    id: str = Field(min_length=1, max_length=255)
    version: str | None = None


class ModelConfig(_Strict):
    provider: str | None = None
    name: str
    temperature: float | None = None
    max_tokens: int | None = None


class VoiceConfig(_Strict):
    provider: str | None = None
    voice_id: str
    language: str | None = None
    speed: float | None = None


class Endpoint(_Strict):
    url: str


class Tool(_Strict):
    name: str
    description: str | None = None
    kind: Literal["builtin", "http", "mcp", "unknown"]
    parameters: dict[str, Any] | None = None
    endpoint: Endpoint | None = None


class BehaviourUnit(_Strict):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_.:-]{0,127}$")
    shape: Literal["single_prompt", "state", "flow_node", "external"]
    instructions: str | None = None
    tools: list[str] = []
    transitions: list[str] = []


class Telephony(_Strict):
    number: str
    provider: str | None = None
    direction_supported: list[Direction] = []


class Agent(_Strict):
    schema_version: Literal["1.0"]
    type: Literal["voice", "chat", "coding", "cua", "browser", "crawler"]
    kind: Literal["hosted", "source", "endpoint"]
    name: str
    provider_ref: ProviderRef | None
    behaviour: list[BehaviourUnit] = Field(min_length=1)
    tools: list[Tool]
    model: ModelConfig | None
    voice: VoiceConfig | None
    telephony: list[Telephony]
    supports: list[Direction]
    direction_answer: Direction | None
    gaps: list[
        Literal["states_not_described", "flow_not_described", "engine_not_readable"]
    ]
    instrumentation: Literal["traceai", "opentelemetry", "none"]
    extension: dict[str, Any]
    setup_hash: str

    @model_validator(mode="after")
    def _consistent(self) -> Agent:
        if self.kind == "hosted" and self.provider_ref is None:
            raise ValueError("provider_ref_required")
        if self.kind != "hosted" and self.provider_ref is not None:
            raise ValueError("provider_ref_not_allowed")
        unit_ids = [unit.id for unit in self.behaviour]
        if len(unit_ids) != len(set(unit_ids)):
            raise ValueError("unit_id_repeated")
        tool_names = {tool.name for tool in self.tools}
        if any(
            name not in tool_names for unit in self.behaviour for name in unit.tools
        ):
            raise ValueError("unit_tool_unknown")
        directions = [
            self.supports,
            *(entry.direction_supported for entry in self.telephony),
        ]
        if any(not _sorted_directions(listed) for listed in directions):
            raise ValueError("direction_list_unsorted")
        if self.setup_hash != compute_setup_hash(self.model_dump(mode="json")):
            raise ValueError("setup_hash_mismatch")
        return self


_CLOSED_BUILD_DETAIL_TOKENS = frozenset(
    {
        "subfolder_mismatch",
        "modality",
        "provider_ref_required",
        "provider_ref_not_allowed",
        "unit_id_repeated",
        "unit_tool_unknown",
        "direction_list_unsorted",
        "setup_hash_mismatch",
    }
)
_CLOSED_AGENT_FIELD_SEGMENTS = frozenset().union(
    *(
        model.model_fields.keys()
        for model in (
            Agent,
            BehaviourUnit,
            Tool,
            ModelConfig,
            VoiceConfig,
            Telephony,
            ProviderRef,
            Endpoint,
        )
    )
)


def safe_agent_build_detail(detail: str) -> str:
    """Return ``detail`` iff it is a closed validator token or a path of declared Agent schema fields.

    Every segment of a path must be either an ASCII integer list index or a field name declared on
    ``Agent`` or its nested strict models, so customer keys or contract values can never pass.
    """
    cleaned = detail.strip()
    if not cleaned or len(cleaned) > 120:
        return ""
    if cleaned in _CLOSED_BUILD_DETAIL_TOKENS:
        return cleaned
    parts = cleaned.split("/")
    if all(
        (part.isascii() and part.isdigit()) or part in _CLOSED_AGENT_FIELD_SEGMENTS
        for part in parts
    ):
        return cleaned
    return ""


class AgentBuildError(ValueError):
    def __init__(
        self,
        code: Literal[
            "provider_unsupported",
            "document_missing",
            "retell_response_engine_unsupported",
            "agent_invalid",
        ],
        detail: str = "",
    ) -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail


def build_authored_agent(
    document: Mapping[str, Any],
    *,
    subfolder: str | None = None,
    framework: Mapping[str, Any] | None = None,
    source_note: Mapping[str, Any] | None = None,
    tool_binding: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The agent document for a contract. ``source_note`` is what the document says about the
    agent's source (the unparsed files), and ``tool_binding`` carries static per-tool binding
    verdicts; both are set before the hash so the hash covers them."""
    contract = _redact(
        {key: value for key, value in document.items() if key != "base_environment"}
    )
    modality = contract.get("modality")
    if modality not in _AUTHORED_TYPES:
        raise AgentBuildError("agent_invalid", "modality")
    tool_specs = contract.get("tools") or []
    tools = [
        _authored_tool(spec, contract.get("tool_entrypoints") or [])
        for spec in tool_specs
    ]
    behaviour, gaps = _authored_behaviour(contract, tools)
    agent = {
        "schema_version": AGENT_SCHEMA_VERSION,
        "type": modality,
        "kind": "source",
        "name": str(contract.get("agent") or "").strip()[:_NAME_MAX],
        "provider_ref": None,
        "behaviour": behaviour,
        "tools": tools,
        "model": _authored_model(contract.get("model")),
        "voice": None,
        "telephony": [],
        "supports": [],
        "direction_answer": None,
        "gaps": gaps,
        "instrumentation": contract.get("instrumentation") or "none",
        "extension": {
            "contract": contract,
            **({"framework": dict(framework)} if framework is not None else {}),
        },
    }
    if subfolder:
        # The platform compares this to what it sent, so it is never trimmed or normalised.
        agent["extension"]["source"] = {"subfolder": subfolder}
    if source_note:
        agent["extension"].setdefault("source", {}).update(source_note)
    model_source = _authored_model_source(contract.get("model"))
    if model_source is not None:
        agent["extension"]["model_source"] = model_source
    if tool_binding is not None:
        agent["extension"]["tool_binding"] = dict(tool_binding)
    agent["setup_hash"] = compute_setup_hash(agent)
    try:
        return Agent.model_validate(agent).model_dump(mode="json")
    except ValidationError as error:
        raise AgentBuildError("agent_invalid", _error_path(error)) from None


_UNIT_ID_CLEAN = re.compile(r"[^a-z0-9_.:-]+")
_OPEN_TRIPLE_ASSIGN = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*(?:\s*:\s*[^=\n]+)?\s*=\s*"
    r"(?:[rRbBuUfF]{0,2})(\"\"\"|''')(?:\\\r?\n|\r?\n)?"
)
_ASSIGN_PREFIX = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*(?:\s*:\s*[^=\n]+)?\s*=(?!=)\s*"
)
_YAML_BLOCK = re.compile(r"^[A-Za-z_][\w.-]*[ \t]*:[ \t]*([|>])[+-]?[ \t]*\r?\n")
_YAML_QUOTED = re.compile(r"^[A-Za-z_][\w.-]*[ \t]*:[ \t]*([\"'])(.*)\1[ \t]*$", re.S)
_STRIP_METHODS = frozenset({"strip", "lstrip", "rstrip"})
_DEDENT_CALLS = frozenset({"dedent", "cleandoc"})
_SKILL_LOADER_RE = re.compile(r"(?:^|_)load_skills?$", re.IGNORECASE)
_MAX_EVAL_DEPTH = 64
_LARGEST_PARSED_PROMPT = 256 * 1024
_UNPARSEABLE = (SyntaxError, ValueError, MemoryError, RecursionError)


def _flatten_add(node: ast.AST) -> list[ast.AST]:
    """Iteratively flatten a chain or tree of ``+`` operations in left-to-right order."""
    operands: list[ast.AST] = []
    waiting: list[ast.AST] = [node]
    while waiting:
        one = waiting.pop()
        while isinstance(one, ast.Tuple) and len(one.elts) == 1:
            one = one.elts[0]
        if isinstance(one, ast.BinOp) and isinstance(one.op, ast.Add):
            waiting.extend((one.right, one.left))
        else:
            operands.append(one)
    return operands


def _dotted_name(node: ast.AST) -> list[str] | None:
    """Return dotted identifier/subscript segments for a simple reference chain."""
    parts: list[str] = []
    cur: ast.AST = node
    for _ in range(_MAX_EVAL_DEPTH):
        if isinstance(cur, ast.Name):
            parts.append(cur.id)
            return list(reversed(parts))
        if isinstance(cur, ast.Attribute):
            parts.append(cur.attr)
            cur = cur.value
            continue
        if isinstance(cur, ast.Subscript):
            if isinstance(cur.slice, ast.Constant) and isinstance(cur.slice.value, str):
                parts.append(cur.slice.value)
            cur = cur.value
            continue
        return None
    return None


def _static_str_arg(
    node: ast.AST,
    resolver: Any = None,
) -> str | None:
    """Evaluate a pure static string argument (literal, resolved constant, or ``+`` of them)."""
    operands = _flatten_add(node)
    pieces: list[str] = []
    for operand in operands:
        if isinstance(operand, ast.Constant) and isinstance(operand.value, str):
            pieces.append(operand.value)
        elif isinstance(operand, ast.Name) and resolver is not None:
            resolved = resolver(operand.id)
            if resolved is None:
                return None
            pieces.append(resolved)
        else:
            return None
    return "".join(pieces)


def _format_dynamic_piece(
    node: ast.AST,
    resolver: Any = None,
) -> tuple[str, bool] | None:
    """Format a dynamic call or reference operand inside a prompt concatenation.

    Returns ``(placeholder_text, is_skill_loader)`` or ``None`` for unsupported nodes.
    """
    if isinstance(node, ast.Call):
        callee_path = _dotted_name(node.func)
        if callee_path:
            leaf = callee_path[-1]
            label = ".".join(callee_path)
        else:
            if isinstance(node.func, ast.Attribute):
                leaf = node.func.attr
            elif isinstance(node.func, ast.Name):
                leaf = node.func.id
            else:
                leaf = ""
            try:
                label = ast.unparse(node.func)
            except _UNPARSEABLE:
                label = leaf or "call"
        string_args: list[str] = []
        for arg in node.args:
            val = _static_str_arg(arg, resolver)
            if val is not None and val.strip():
                string_args.append(val.strip())
        for kw in node.keywords:
            val = _static_str_arg(kw.value, resolver)
            if val is not None and val.strip():
                string_args.append(val.strip())
        is_skill_loader = bool(leaf and _SKILL_LOADER_RE.search(leaf))
        if is_skill_loader:
            if string_args:
                return f"[Skill: {', '.join(string_args)}]", True
            if len(node.args) == 1:
                arg_path = _dotted_name(node.args[0])
                if arg_path:
                    arg_label = ".".join(arg_path)
                else:
                    try:
                        arg_label = ast.unparse(node.args[0])
                    except _UNPARSEABLE:
                        arg_label = "skill"
                return f"[Skill: {arg_label}]", True
            return f"[Dynamic: {label}]", True
        if string_args:
            return f"[Dynamic: {label}({', '.join(string_args)})]", False
        return f"[Dynamic: {label}]", False
    if isinstance(node, (ast.Name, ast.Attribute, ast.Subscript)):
        path = _dotted_name(node)
        if path:
            label = ".".join(path)
        else:
            try:
                label = ast.unparse(node)
            except _UNPARSEABLE:
                return None
        return f"[Dynamic: {label}]", False
    return None


def _join_prompt_pieces(pieces: Sequence[tuple[str, bool]]) -> str:
    """Join ``(text, is_dynamic)`` prompt pieces, inserting one space only when a dynamic
    placeholder directly abuts non-whitespace text."""
    out: list[str] = []
    prev_text = ""
    prev_dynamic = False
    for text, is_dynamic in pieces:
        if not text:
            continue
        if out:
            needs_gap = (prev_dynamic and not text[0].isspace()) or (
                is_dynamic and not prev_text[-1].isspace()
            )
            if needs_gap:
                out.append(" ")
        out.append(text)
        prev_text = text
        prev_dynamic = is_dynamic
    return "".join(out)


def _is_string_transform_call(node: ast.Call) -> bool:
    if node.keywords:
        return False
    func = node.func
    if (
        isinstance(func, ast.Attribute)
        and func.attr in _STRIP_METHODS
        and not node.args
    ):
        return True
    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
    if name in _DEDENT_CALLS and len(node.args) == 1:
        return True
    if (
        isinstance(func, ast.Attribute)
        and func.attr == "join"
        and isinstance(func.value, ast.Constant)
        and isinstance(func.value.value, str)
        and len(node.args) == 1
        and isinstance(node.args[0], (ast.List, ast.Tuple))
    ):
        return True
    return False


def _eval_prompt_expr(
    node: ast.AST | None,
    *,
    resolver: Any = None,
    depth: int = 0,
    allow_dynamic: bool = False,
) -> tuple[list[tuple[str, bool]], bool, bool] | None:
    """Evaluate a Python prompt expression AST into ``(pieces, has_literal, has_skill_loader)``.

    Flattens ``+`` chains iteratively so arbitrarily long concatenations never hit Python's
    recursion limit. Returns ``None`` for non-string or unsupported expressions.
    """
    if node is None or depth > _MAX_EVAL_DEPTH:
        return None
    while isinstance(node, ast.Tuple) and len(node.elts) == 1:
        node = node.elts[0]
    if isinstance(node, ast.Constant):
        if isinstance(node.value, str):
            return ([(node.value, False)], True, False)
        return None
    if isinstance(node, ast.JoinedStr):
        pieces: list[tuple[str, bool]] = []
        has_skill_loader = False
        for part in node.values:
            if isinstance(part, ast.Constant) and isinstance(part.value, str):
                pieces.append((part.value, False))
            elif isinstance(part, ast.FormattedValue):
                if (
                    resolver is not None
                    and part.conversion == -1
                    and part.format_spec is None
                    and isinstance(part.value, ast.Name)
                ):
                    resolved = resolver(part.value.id)
                    if resolved is not None:
                        pieces.append((resolved, False))
                        continue
                if (
                    part.conversion == -1
                    and part.format_spec is None
                    and isinstance(part.value, ast.Call)
                ):
                    dyn = _format_dynamic_piece(part.value, resolver)
                    if dyn is not None and dyn[1]:
                        pieces.append((dyn[0], True))
                        has_skill_loader = True
                        continue
                try:
                    formatted = "{" + ast.unparse(part.value) + "}"
                except _UNPARSEABLE:
                    return None
                pieces.append((formatted, False))
        return (pieces, True, has_skill_loader)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        operands = _flatten_add(node)
        pieces = []
        has_literal = False
        has_skill_loader = False
        for operand in operands:
            if isinstance(operand, (ast.Constant, ast.JoinedStr)) or (
                isinstance(operand, ast.Call) and _is_string_transform_call(operand)
            ):
                sub = _eval_prompt_expr(
                    operand, resolver=resolver, depth=depth + 1, allow_dynamic=True
                )
                if sub is None:
                    return None
                sub_pieces, sub_lit, sub_skill = sub
                pieces.extend(sub_pieces)
                has_literal = has_literal or sub_lit
                has_skill_loader = has_skill_loader or sub_skill
            elif isinstance(operand, ast.Name) and resolver is not None:
                resolved = resolver(operand.id)
                if resolved is not None:
                    pieces.append((resolved, False))
                    has_literal = True
                else:
                    dyn = _format_dynamic_piece(operand, resolver)
                    if dyn is None:
                        return None
                    pieces.append((dyn[0], True))
            else:
                dyn = _format_dynamic_piece(operand, resolver)
                if dyn is None:
                    return None
                pieces.append((dyn[0], True))
                has_skill_loader = has_skill_loader or dyn[1]
        if not has_literal and not has_skill_loader and not allow_dynamic:
            return None
        return (pieces, has_literal, has_skill_loader)
    if isinstance(node, ast.Call):
        if not node.keywords:
            func = node.func
            if (
                isinstance(func, ast.Attribute)
                and func.attr in _STRIP_METHODS
                and not node.args
            ):
                sub = _eval_prompt_expr(
                    func.value,
                    resolver=resolver,
                    depth=depth + 1,
                    allow_dynamic=allow_dynamic,
                )
                if sub is None:
                    return None
                single_dynamic = len(sub[0]) == 1 and sub[0][0][1]
                joined = getattr(_join_prompt_pieces(sub[0]), func.attr)()
                return ([(joined, single_dynamic)], sub[1], sub[2])
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if name in _DEDENT_CALLS and len(node.args) == 1:
                sub = _eval_prompt_expr(
                    node.args[0],
                    resolver=resolver,
                    depth=depth + 1,
                    allow_dynamic=allow_dynamic,
                )
                if sub is None:
                    return None
                single_dynamic = len(sub[0]) == 1 and sub[0][0][1]
                joined = textwrap.dedent(_join_prompt_pieces(sub[0]))
                return ([(joined, single_dynamic)], sub[1], sub[2])
            if (
                isinstance(func, ast.Attribute)
                and func.attr == "join"
                and isinstance(func.value, ast.Constant)
                and isinstance(func.value.value, str)
                and len(node.args) == 1
                and isinstance(node.args[0], (ast.List, ast.Tuple))
                and node.args[0].elts
            ):
                sep = func.value.value
                pieces = []
                has_literal = False
                has_skill_loader = False
                for idx, elt in enumerate(node.args[0].elts):
                    if idx > 0 and sep:
                        pieces.append((sep, False))
                    while isinstance(elt, ast.Tuple) and len(elt.elts) == 1:
                        elt = elt.elts[0]
                    if isinstance(elt, (ast.Constant, ast.JoinedStr, ast.BinOp)) or (
                        isinstance(elt, ast.Call) and _is_string_transform_call(elt)
                    ):
                        sub = _eval_prompt_expr(
                            elt, resolver=resolver, depth=depth + 1, allow_dynamic=True
                        )
                        if sub is None:
                            return None
                        sub_pieces, sub_lit, sub_skill = sub
                        pieces.extend(sub_pieces)
                        has_literal = has_literal or sub_lit
                        has_skill_loader = has_skill_loader or sub_skill
                    elif isinstance(elt, ast.Name) and resolver is not None:
                        resolved = resolver(elt.id)
                        if resolved is not None:
                            pieces.append((resolved, False))
                            has_literal = True
                        else:
                            dyn = _format_dynamic_piece(elt, resolver)
                            if dyn is None:
                                return None
                            pieces.append((dyn[0], True))
                    else:
                        dyn = _format_dynamic_piece(elt, resolver)
                        if dyn is None:
                            return None
                        pieces.append((dyn[0], True))
                        has_skill_loader = has_skill_loader or dyn[1]
                if not has_literal and not has_skill_loader and not allow_dynamic:
                    return None
                return (pieces, has_literal, has_skill_loader)
        dyn = _format_dynamic_piece(node, resolver)
        if dyn is not None and (dyn[1] or allow_dynamic):
            return ([(dyn[0], True)], False, dyn[1])
        return None
    if isinstance(node, ast.Name) and resolver is not None:
        resolved = resolver(node.id)
        if resolved is not None:
            return ([(resolved, False)], True, False)
    if allow_dynamic:
        dyn = _format_dynamic_piece(node, resolver)
        if dyn is not None:
            return ([(dyn[0], True)], False, dyn[1])
    return None


def _string_value(node: ast.AST | None, *, resolver: Any = None) -> str | None:
    evaluated = _eval_prompt_expr(node, resolver=resolver)
    if evaluated is None:
        return None
    pieces, has_literal, has_skill_loader = evaluated
    if not has_literal and not has_skill_loader:
        return None
    return _join_prompt_pieces(pieces)


def _yaml_scalar(text: str) -> str | None:
    block = _YAML_BLOCK.match(text)
    if block is not None:
        body = textwrap.dedent(text[block.end() :]).strip("\n")
        if block.group(1) == ">":
            body = "\n".join(
                " ".join(line.strip() for line in paragraph.splitlines())
                for paragraph in re.split(r"\n[ \t]*\n", body)
            )
        return body.strip() or None
    quoted = _YAML_QUOTED.match(text)
    if quoted is None or "\n" in quoted.group(2):
        return None
    inner = quoted.group(2)
    if quoted.group(1) == "'":
        return inner.replace("''", "'").strip() or None
    try:
        value = json.loads(f'"{inner}"')
    except ValueError:
        return inner.strip() or None
    return value.strip() if isinstance(value, str) and value.strip() else None


def _prompt_text(raw: Any, is_text: bool) -> str | None:
    """The prompt's text in ``raw``: as it is when the save read it as text (a name or a key at
    its front is part of it), and otherwise with the lines' own wrapper taken off."""
    if is_text:
        return raw.strip() or None if isinstance(raw, str) else None
    return _clean_prompt_text(raw)


def _extract_stmt_value(tree: ast.Module) -> ast.AST | None:
    if len(tree.body) != 1:
        return None
    stmt = tree.body[0]
    if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
        return stmt.value
    if isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
        return stmt.value
    if isinstance(stmt, ast.Expr):
        return stmt.value
    return None


def _parse_multiline_prompt_expr(stripped: str) -> ast.AST | None:
    """Parse multiline unparenthesized Python string concatenation snippets (for example lines
    copied from inside ``(...)`` without their enclosing parentheses), while refusing leading
    ``+`` bullet lines and blank-line-separated quoted prose paragraphs."""
    if "\n" not in stripped:
        return None
    assign = _ASSIGN_PREFIX.match(stripped)
    candidate = stripped[assign.end() :].strip() if assign is not None else stripped
    if not candidate or candidate.startswith("+"):
        return None
    try:
        wrapped = ast.parse(f"(\n{candidate}\n)")
    except _UNPARSEABLE:
        return None
    if len(wrapped.body) != 1 or not isinstance(wrapped.body[0], ast.Expr):
        return None
    expr = wrapped.body[0].value
    inner: ast.AST = expr
    while isinstance(inner, ast.Tuple) and len(inner.elts) == 1:
        inner = inner.elts[0]
    if (
        assign is None
        and isinstance(inner, ast.Constant)
        and isinstance(inner.value, str)
        and re.search(r"\n[ \t]*\n", candidate)
    ):
        return None
    return expr


def _clean_prompt_text(raw: Any) -> str | None:
    """Strip Python string-assignment wrapper syntax (e.g. ``SYSTEM_PROMPT = \"\"\"...\"\"\"``)
    or a YAML ``key: value`` wrapper when copied directly from source lines, leaving plain
    prose untouched."""
    if not isinstance(raw, str):
        return None
    if not raw.strip():
        return None
    stripped = textwrap.dedent(raw).strip()
    from_yaml = _yaml_scalar(stripped)
    if from_yaml is not None:
        return from_yaml
    if len(stripped) > _LARGEST_PARSED_PROMPT:
        return raw
    value: ast.AST | None = None
    try:
        tree = ast.parse(stripped)
    except _UNPARSEABLE:
        value = _parse_multiline_prompt_expr(stripped)
        if value is None:
            match = _OPEN_TRIPLE_ASSIGN.match(stripped)
            if match is not None and match.group(1) not in stripped[match.end() :]:
                cleaned = textwrap.dedent(stripped[match.end() :]).strip()
                return cleaned or None
            return raw
    else:
        value = _extract_stmt_value(tree)
        if value is None:
            value = _parse_multiline_prompt_expr(stripped)
    if value is None:
        return raw
    try:
        extracted = _string_value(value)
    except RecursionError:
        return raw
    if extracted is not None:
        cleaned = textwrap.dedent(extracted).strip()
        return cleaned or None
    return raw


class _UnitIds:
    def __init__(self, *taken: str) -> None:
        self.taken: set[str] = set(taken)
        self._next: dict[str, int] = {}

    def take(self, raw: str, fallback: str = "step") -> str:
        base = _UNIT_ID_CLEAN.sub("_", str(raw or "").strip().lower()).strip("_.:-")
        if not base or not base[0].isalnum():
            base = fallback
        base = base[:128]
        candidate = base
        suffix = self._next.get(base, 2)
        while candidate in self.taken:
            tag = f"_{suffix}"
            candidate = f"{base[: 128 - len(tag)]}{tag}"
            suffix += 1
        self._next[base] = suffix
        self.taken.add(candidate)
        return candidate


def _resolve_unit(raw: Any, id_map: Mapping[str, str], name_to_id: Mapping[str, str]) -> str | None:
    key = str(raw or "").strip()
    if key == MAIN_UNIT_ID:
        return MAIN_UNIT_ID
    return id_map.get(key) or name_to_id.get(key)


def _worker_parents(
    workers: list[Mapping[str, Any]], id_map: Mapping[str, str], name_to_id: Mapping[str, str]
) -> dict[str, str]:
    parent_of: dict[str, str] = {}
    for worker in workers:
        unit_id = id_map[str(worker["id"]).strip()]
        parent = _resolve_unit(worker.get("parent"), id_map, name_to_id)
        if parent and parent not in (unit_id, MAIN_UNIT_ID):
            parent_of[unit_id] = parent
    for start in list(parent_of):
        path: list[str] = []
        node: str | None = start
        while node in parent_of and node not in path:
            path.append(node)
            node = parent_of[node]
        if node in path:
            for member in path[path.index(node) :]:
                parent_of.pop(member, None)
    return parent_of


def _norm_prompt(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


def _span_covered_by_workers(
    part: Mapping[str, Any], worker_spans: Mapping[str, list[tuple[int, int]]]
) -> bool:
    path = str(part.get("path") or "").strip()
    start = part.get("start_line")
    end = part.get("end_line")
    if (
        not path
        or not isinstance(start, int)
        or not isinstance(end, int)
        or isinstance(start, bool)
        or isinstance(end, bool)
    ):
        return False
    spans = worker_spans.get(path)
    if not spans:
        return False
    return any(ws <= start and end <= we for ws, we in spans)


def _text_covered_by_workers(text: str, worker_norms: Sequence[str]) -> bool:
    norm = _norm_prompt(text)
    if not norm or not worker_norms:
        return False
    if any(norm == wn or (len(norm) >= 16 and norm in wn) for wn in worker_norms):
        return True
    rem = norm
    matched_any = False
    for wn in sorted(worker_norms, key=len, reverse=True):
        if len(wn) >= 16 and wn in rem:
            rem = rem.replace(wn, " ")
            matched_any = True
    return matched_any and len(re.sub(r"[^a-z0-9]+", "", rem)) < 20


def _reachable(start: str, edges: Mapping[str, Sequence[str]]) -> set[str]:
    visited = {start}
    stack = [start]
    while stack:
        current = stack.pop()
        for target in edges.get(current, ()):
            if target not in visited:
                visited.add(target)
                stack.append(target)
    return visited


def _router_entry_targets(
    top_level: Sequence[str],
    worker_edges: Mapping[str, Sequence[str]],
    in_degree: Mapping[str, int],
) -> list[str]:
    """Entry workers for a synthesized promptless/toolless root router: every top-level worker
    with no incoming worker-to-worker edge, plus one seed per unreachable cycle component."""
    targets: list[str] = []
    covered: set[str] = set()
    for uid in top_level:
        if in_degree.get(uid, 0) == 0:
            targets.append(uid)
            covered.update(_reachable(uid, worker_edges))
    for uid in top_level:
        if uid not in covered:
            targets.append(uid)
            covered.update(_reachable(uid, worker_edges))
    return targets


def _worker_units(
    contract: Mapping[str, Any],
    workers: list[Mapping[str, Any]],
    prompt_parts: list[Mapping[str, Any]],
    tool_names: list[str],
) -> tuple[list[dict[str, Any]], list[str]]:
    tool_set = set(tool_names)
    is_text = bool(contract.get("system_prompt_is_text"))
    ids = _UnitIds(MAIN_UNIT_ID)
    id_map: dict[str, str] = {}
    name_to_id: dict[str, str] = {}
    worker_spans: dict[str, list[tuple[int, int]]] = {}
    for index, worker in enumerate(workers, 1):
        raw_id = str(worker["id"]).strip()
        unit_id = ids.take(raw_id, fallback=f"worker_{index}")
        id_map[raw_id] = unit_id
        worker_name = str(worker.get("name") or "").strip()
        if worker_name:
            name_to_id[worker_name] = unit_id
        for pf in worker.get("prompt_from") or ():
            if not isinstance(pf, Mapping):
                continue
            p_path = str(pf.get("path") or "").strip()
            p_start = pf.get("start_line")
            p_end = pf.get("end_line")
            if (
                p_path
                and isinstance(p_start, int)
                and isinstance(p_end, int)
                and not isinstance(p_start, bool)
                and not isinstance(p_end, bool)
            ):
                worker_spans.setdefault(p_path, []).append((p_start, p_end))

    worker_prompt_parts: dict[str, list[str]] = {}
    untagged_parts: list[tuple[Mapping[str, Any], str]] = []
    for part in prompt_parts:
        cleaned_part = _prompt_text(part.get("text"), is_text)
        if not cleaned_part:
            continue
        resolved_worker = _resolve_unit(part.get("worker_id"), id_map, name_to_id)
        if resolved_worker and resolved_worker != MAIN_UNIT_ID:
            worker_prompt_parts.setdefault(resolved_worker, []).append(cleaned_part)
        else:
            untagged_parts.append((part, cleaned_part))

    worker_instructions_by_id: dict[str, str | None] = {}
    worker_norms: list[str] = []
    for worker in workers:
        unit_id = id_map[str(worker["id"]).strip()]
        w_instructions = _clean_prompt_text(worker.get("instructions"))
        if not w_instructions and unit_id in worker_prompt_parts:
            w_instructions = "\n\n".join(worker_prompt_parts[unit_id])
        worker_instructions_by_id[unit_id] = w_instructions
        if w_instructions:
            worker_norms.append(_norm_prompt(w_instructions))

    coord_parts = [
        cleaned_part
        for part, cleaned_part in untagged_parts
        if not _span_covered_by_workers(part, worker_spans)
        and not _text_covered_by_workers(cleaned_part, worker_norms)
    ]

    raw_prompt_from = [
        one for one in (contract.get("system_prompt_from") or []) if isinstance(one, Mapping)
    ]
    all_prompt_from_covered = bool(raw_prompt_from) and all(
        bool(
            (resolved := _resolve_unit(part.get("worker_id"), id_map, name_to_id))
            and resolved != MAIN_UNIT_ID
        )
        or _span_covered_by_workers(part, worker_spans)
        or (
            isinstance(part.get("text"), str)
            and bool(cleaned := _prompt_text(part.get("text"), is_text))
            and _text_covered_by_workers(cleaned, worker_norms)
        )
        for part in raw_prompt_from
    )

    excerpt = _prompt_text(contract.get("system_prompt_excerpt"), is_text)
    had_root_prompt = bool(raw_prompt_from or excerpt)
    if coord_parts:
        coord_instructions: str | None = "\n\n".join(coord_parts)
    elif all_prompt_from_covered:
        coord_instructions = None
    else:
        coord_instructions = (
            None if excerpt and _text_covered_by_workers(excerpt, worker_norms) else excerpt
        )

    worker_owned_tools = {
        name for worker in workers for name in (worker.get("tools") or ()) if name in tool_set
    }
    coord_tools = [name for name in tool_names if name not in worker_owned_tools]
    parent_of = _worker_parents(workers, id_map, name_to_id)
    children_by_parent: dict[str, list[str]] = {}
    top_level: list[str] = []
    worker_ids: list[str] = []
    for worker in workers:
        unit_id = id_map[str(worker["id"]).strip()]
        worker_ids.append(unit_id)
        if unit_id in parent_of:
            children_by_parent.setdefault(parent_of[unit_id], []).append(unit_id)
        else:
            top_level.append(unit_id)

    agent_root_name = str(contract.get("agent") or "").strip()
    root_aliases = {MAIN_UNIT_ID}
    if agent_root_name:
        root_aliases.add(agent_root_name)

    worker_edges: dict[str, list[str]] = {}
    in_degree: dict[str, int] = {uid: 0 for uid in worker_ids}
    transitions_to_main = False
    for worker in workers:
        unit_id = id_map[str(worker["id"]).strip()]
        peer_targets: list[str] = []
        for raw_target in worker.get("transitions") or ():
            resolved = _resolve_unit(raw_target, id_map, name_to_id)
            if resolved == MAIN_UNIT_ID or (
                resolved is None and str(raw_target or "").strip() in root_aliases
            ):
                transitions_to_main = True
            elif resolved and resolved != unit_id:
                peer_targets.append(resolved)
        combined = list(
            dict.fromkeys([*children_by_parent.get(unit_id, ()), *peer_targets])
        )
        worker_edges[unit_id] = combined
        for target in combined:
            if target in in_degree:
                in_degree[target] += 1

    sources = [uid for uid in worker_ids if in_degree[uid] == 0]
    if len(worker_ids) <= 1:
        sole_spanning_source = worker_ids[0] if worker_ids else None
        has_spanning_root = True
    elif len(sources) == 1:
        sole_spanning_source = (
            sources[0]
            if len(_reachable(sources[0], worker_edges)) == len(worker_ids)
            else None
        )
        has_spanning_root = sole_spanning_source is not None
    elif len(sources) > 1:
        sole_spanning_source = None
        has_spanning_root = False
    else:
        sole_spanning_source = None
        has_spanning_root = any(
            len(_reachable(uid, worker_edges)) == len(worker_ids) for uid in worker_ids
        )

    had_any_prompt = had_root_prompt or any(worker_instructions_by_id.values())
    has_worker_edges = any(worker_edges.values())
    emit_main = (
        bool(coord_instructions or coord_tools)
        or transitions_to_main
        or not has_spanning_root
        or not (had_any_prompt or has_worker_edges)
    )

    declared = bool(parent_of)
    units: list[dict[str, Any]] = []
    if emit_main:
        main_transitions = (
            top_level
            if (coord_instructions or coord_tools)
            else _router_entry_targets(top_level, worker_edges, in_degree)
        )
        units.append(
            {
                "id": MAIN_UNIT_ID,
                "shape": "flow_node",
                "instructions": coord_instructions,
                "tools": coord_tools,
                "transitions": main_transitions,
            }
        )
    ordered_workers = workers
    if not emit_main and sole_spanning_source is not None and len(workers) > 1:
        ordered_workers = [
            *(w for w in workers if id_map[str(w["id"]).strip()] == sole_spanning_source),
            *(w for w in workers if id_map[str(w["id"]).strip()] != sole_spanning_source),
        ]
    for worker in ordered_workers:
        unit_id = id_map[str(worker["id"]).strip()]
        w_instructions = worker_instructions_by_id[unit_id]
        explicit: list[str | None] = []
        for raw_target in worker.get("transitions") or ():
            resolved = _resolve_unit(raw_target, id_map, name_to_id)
            if (
                resolved is None
                and emit_main
                and str(raw_target or "").strip() in root_aliases
            ):
                resolved = MAIN_UNIT_ID
            if resolved == MAIN_UNIT_ID and not emit_main:
                resolved = None
            explicit.append(resolved)
        w_transitions = [
            target
            for target in dict.fromkeys([*children_by_parent.get(unit_id, ()), *explicit])
            if target and target != unit_id
        ]
        declared = declared or any(target and target != unit_id for target in explicit)
        units.append(
            {
                "id": unit_id,
                "shape": "flow_node",
                "instructions": w_instructions,
                "tools": [
                    name for name in dict.fromkeys(worker.get("tools") or ()) if name in tool_set
                ],
                "transitions": w_transitions,
            }
        )
    return units, ([] if declared else ["flow_not_described"])


def _prompt_chain_units(
    prompt_parts: list[Mapping[str, Any]], tool_names: list[str], is_text: bool = False
) -> list[dict[str, Any]]:
    ids = _UnitIds()
    part_ids: list[str] = []
    for index, part in enumerate(prompt_parts):
        label = str(part.get("label") or "").strip()
        default_id = MAIN_UNIT_ID if index == 0 else f"prompt_{index + 1}"
        part_ids.append(ids.take(label or default_id, fallback=default_id))
    return [
        {
            "id": part_ids[index],
            "shape": "flow_node",
            "instructions": _prompt_text(part.get("text"), is_text),
            "tools": tool_names if index == 0 else [],
            "transitions": [part_ids[index + 1]] if index + 1 < len(part_ids) else [],
        }
        for index, part in enumerate(prompt_parts)
    ]


def _authored_behaviour(
    contract: Mapping[str, Any], tools: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[str]]:
    tool_names = [tool["name"] for tool in tools]
    workers = [
        one
        for one in (contract.get("workers") or [])
        if isinstance(one, Mapping) and str(one.get("id") or "").strip()
    ]
    prompt_parts = [
        one
        for one in (contract.get("system_prompt_from") or [])
        if isinstance(one, Mapping) and isinstance(one.get("text"), str) and one.get("text").strip()
    ]
    if workers:
        return _worker_units(contract, workers, prompt_parts, tool_names)
    if len(prompt_parts) > 1 and any(str(part.get("label") or "").strip() for part in prompt_parts):
        return (
            _prompt_chain_units(
                prompt_parts, tool_names, bool(contract.get("system_prompt_is_text"))
            ),
            [],
        )
    return (
        [
            {
                "id": MAIN_UNIT_ID,
                "shape": "external",
                "instructions": _prompt_text(
                    contract.get("system_prompt_excerpt"),
                    bool(contract.get("system_prompt_is_text")),
                ),
                "tools": tool_names,
                "transitions": [],
            }
        ],
        ["flow_not_described"],
    )


def _parameter(values: Any, bound: Any) -> dict[str, Any]:
    parameter: dict[str, Any] = {}
    if isinstance(values, list):
        parameter["enum"] = values
    if isinstance(bound, Mapping):
        if "min" in bound:
            parameter["minimum"] = bound["min"]
        if "max" in bound:
            parameter["maximum"] = bound["max"]
    return parameter


def _authored_tool(
    spec: Mapping[str, Any], entrypoints: list[Mapping[str, Any]]
) -> dict[str, Any]:
    name = spec["name"]
    mode = next(
        (entry.get("mode") for entry in entrypoints if entry.get("tool") == name), ""
    )
    args = spec.get("args") or []
    arg_values = spec.get("arg_values") or {}
    arg_bounds = spec.get("arg_bounds") or {}
    required = [arg for arg in spec.get("arg_required") or [] if arg in args]
    parameters = None
    if args:
        parameters = {
            "type": "object",
            "properties": {
                arg: _parameter(arg_values.get(arg), arg_bounds.get(arg)) for arg in args
            },
            # Empty or missing arg_required means none are required (matches chat_call_runner._tools).
            "required": required,
        }
    return {
        "name": name,
        "description": spec.get("description") or None,
        "kind": _AUTHORED_TOOL_KINDS.get(str(mode), "unknown"),
        "parameters": parameters,
        "endpoint": None,
    }


def _authored_model(value: Any) -> dict[str, Any] | None:
    """The document's model: the contract's provider and name, or None when it has no name."""
    if not isinstance(value, Mapping):
        return None
    name = str(value.get("name") or "").strip()[:_NAME_MAX]
    if not name:
        return None
    provider = str(value.get("provider") or "").strip()[:_NAME_MAX] or None
    return {"provider": provider, "name": name, "temperature": None, "max_tokens": None}


# The setting a model is read from, as a contract records it: an environment variable's name in
# capitals, digits and _, not starting with a digit, at most LONGEST_SETTING characters. The
# contract save (harness.model_citation) checks a setting with is_a_setting_name and the document
# writes only a setting that passes it, so the two can't drift.
LONGEST_SETTING = 255
_SETTING = re.compile(r"[A-Z_][A-Z0-9_]*")


def is_a_setting_name(setting: str) -> bool:
    """Whether ``setting`` is written as the name of an environment variable a model is read
    from."""
    return len(setting) <= LONGEST_SETTING and _SETTING.fullmatch(setting) is not None


def _authored_model_source(value: Any) -> dict[str, Any] | None:
    """Where the model is set, when the code reads it from an environment variable: the
    setting's name and the line that reads it, or None when the contract's model has no
    setting. This is a projection of ``extension.contract.model`` (its setting, path and line),
    written beside the contract so the platform need not read the contract. The document's model
    is unchanged (the default, when the line gives one): the platform reads this beside it, so it
    can say where the model comes from rather than show the default as the model a run uses.
    Read from the redacted contract, so a setting the cleaner changed is not an environment name
    any more and is left out."""
    if not isinstance(value, Mapping):
        return None
    setting = str(value.get("setting") or "").strip()
    if not is_a_setting_name(setting):
        return None
    line = value.get("line")
    return {
        "setting": setting,
        "path": str(value.get("path") or ""),
        "line": line if isinstance(line, int) and not isinstance(line, bool) else 0,
    }


def _redact(
    value: Any,
    key: str = "",
    hits: list[str] | None = None,
    *,
    keep_scalars: bool = False,
) -> Any:
    """`value` cleaned, with one log line when anything was masked. `hits` are kinds the caller
    already masked in `value` before handing it here (chat's line-start mask, `_line_starts_joined`),
    so they go on the same line.

    With `keep_scalars`, a number is kept under a key ending in "tokens" (any case) and anywhere
    inside a "usage" or "modelUsage" dict, so token counts survive the key mask. Any other number
    under a credential name (password, a numeric api_key, a 2FA token) is still masked."""
    refused: list[str] = []
    found = list(hits or ())
    redacted = _redact_in(value, key, refused, found, keep_scalars)
    if (refused or found) and (redacted != value or hits):
        # Once per call, not per string: a crafted contract can hold half a million of them.
        _log_redacted(refused, found)
    return redacted


def _log_redacted(refused: list[str], hits: list[str]) -> None:
    """The cleaner's one line: the URL class it refused and the kinds of secret it masked, never
    the text."""
    parts = [f"url={refused[0]}"] if refused else []
    if hits:
        parts.append("kinds=" + ",".join(sorted(set(hits))))
    logger.warning("secrets redacted: %s", "; ".join(parts))


def redact_strings(value: Any) -> Any:
    """`value` with every string leaf cleaned by the text rule, and no key ever masking a value.

    For prose (messages, notes, instructions) under keys the caller doesn't choose. A dict under
    a "password" key keeps its key and has its strings cleaned by what they say. Numbers,
    booleans and None pass through. Logs the cleaner's one line, once, like `_redact`."""
    refused: list[str] = []
    found: list[str] = []
    redacted = _redact_strings_in(value, refused, found)
    if (refused or found) and redacted != value:
        _log_redacted(refused, found)
    return redacted


def _redact_strings_in(value: Any, refused: list[str], hits: list[str]) -> Any:
    if isinstance(value, Mapping):
        return {
            item_key: _redact_strings_in(item, refused, hits)
            for item_key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_strings_in(item, refused, hits) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_strings_in(item, refused, hits) for item in value)
    if isinstance(value, str):
        return _redact_text(value, refused, hits)
    return value


_USAGE_KEYS = ("usage", "modelusage")


def _is_count(value: Any, lowered: str, in_usage: bool) -> bool:
    """A number the key mask may keep: a token count, by its key or by sitting in usage."""
    number = isinstance(value, (int, float)) and not isinstance(value, bool)
    return number and (in_usage or lowered.endswith("tokens"))


def _redact_in(
    value: Any,
    key: str,
    refused: list[str],
    hits: list[str],
    keep_scalars: bool = False,
    in_usage: bool = False,
) -> Any:
    lowered = key.lower()
    if any(marker in lowered for marker in _REDACTION_MARKERS):
        if keep_scalars and _is_count(value, lowered, in_usage):
            return value
        return _REDACTED
    if lowered == "headers":
        if isinstance(value, Mapping):
            return {str(item_key): _REDACTED for item_key in value}
        return _REDACTED
    # A usage dict's descendants are all counts.
    in_usage = in_usage or (keep_scalars and lowered in _USAGE_KEYS)
    if isinstance(value, Mapping):
        return {
            str(item_key): _redact_in(
                item, str(item_key), refused, hits, keep_scalars, in_usage
            )
            for item_key, item in value.items()
        }
    if isinstance(value, list):
        return [
            _redact_in(item, key, refused, hits, keep_scalars, in_usage)
            for item in value
        ]
    if isinstance(value, str):
        return _redact_text(value, refused, hits)
    return value


# Every :// starts a URL. Each match is one run of scheme characters before a ://, and the
# lookbehind means a start inside such a run is never tried, which keeps the scan linear.
_START = re.compile(r"(?<![A-Za-z0-9+.\-])[A-Za-z0-9+.\-]*://")
_LETTER = re.compile(r"[A-Za-z]")
# A value that is one URL begins with a letter scheme and ://, checked before anything is removed.
_LEADING_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*://")
# urlsplit itself removes these inside a URL.
_URL_BREAKS = str.maketrans("", "", "\t\r\n")
_SPACE = re.compile(r"(\s+)")
_QUERY_OR_FRAGMENT = re.compile(r"[?#]")


def _redact_text(value: str, refused: list[str], hits: list[str] | None = None) -> str:
    """Clean one string in three steps (TH-9500), and keep the rest of the text as written.

    1. The leftover rules, on the raw value: a password broken by whitespace, ?, # or /, a
       userinfo holding an @ before the password's / (rule 1b), and a query after a break
       (`secret_shapes.leftovers`). A value that is one URL is joined first (`_one_url`).
    2. TH-9491's URL step: drop every URL's userinfo, query and fragment. A URL runs from its
       scheme to the next whitespace. Within one whitespace-free token, a later :// that starts
       before the current URL's own ? or # begins a new URL; once a URL has a ? or #, the rest
       of the token is its query or fragment. A key in a URL's host makes the whole URL
       [redacted], matched before urlsplit lowers the host.
    3. The key patterns, on step 2's output (`secret_shapes.find`).

    The kinds masked are added to `hits`; the caller logs them, so this logs nothing.
    """
    # Both 600-character tests are made on the raw value: step 2 can shorten it (r1 M1).
    cut = secret_shapes.is_cut(value)
    joined = _one_url(value, hits)
    if joined is not None:
        # A value that is one URL runs step 1 on its joined token, as chat's `_clean` does, so
        # the whole text agrees with the stream and rule 1b runs once (addendum M3, M-A): on the
        # raw value, rule 1 would take a password broken by a line break up to its first @.
        value = secret_shapes.leftovers(joined, hits)
        value = _redact_token(value, refused, hits, secret_shapes.may_hold_key(value))
        return secret_shapes.mask(value, secret_shapes.find(value, cut), hits)
    value = secret_shapes.leftovers(value, hits)
    if "://" in value:
        value = _redact_urls(value, refused, hits, secret_shapes.may_hold_key(value))
    return secret_shapes.mask(value, secret_shapes.find(value, cut), hits)


def _one_url(value: str, hits: list[str] | None) -> str | None:
    """The one token a field that is one URL, perhaps broken by a tab or a line break, is
    cleaned as; None when it is not one URL."""
    if not _LEADING_SCHEME.match(value):
        return None
    if _SPACE.search(value.translate(_URL_BREAKS)):
        return None
    return _line_starts_joined(value, hits)


def _line_starts_joined(value: str, hits: list[str] | None) -> str:
    """`value` with its tabs and line breaks removed, as a URL joins, after the keys and named
    values that begin a line or follow a tab are masked. Once joined, such a key would follow the
    URL's last character, where no pattern starts (r2 M1). Chat's text before prose is joined here
    too, so its stream masks what the whole text masks (change review r2, cr2 H1)."""
    starts = secret_shapes.line_starts(value)
    if starts:
        # A line's first word is never inside a URL's host.
        value = secret_shapes.mask(value, starts, hits, widen=False)
    return value.translate(_URL_BREAKS)


def _redact_urls(
    value: str, refused: list[str], hits: list[str] | None, keys: bool
) -> str:
    # Step 1 can leave one URL where the raw value had a space: rule 1's password broken by one.
    joined = _one_url(value, hits)
    if joined is not None:
        return _redact_token(joined, refused, hits, keys)
    return "".join(
        part if not part or part.isspace() else _redact_token(part, refused, hits, keys)
        for part in _SPACE.split(value)
    )


def _redact_token(
    token: str, refused: list[str], hits: list[str] | None = None, keys: bool = False
) -> str:
    starts: list[tuple[int, bool]] = []
    for match in _START.finditer(token):
        # The scheme is the run from its first letter; the text before that letter stays.
        letter = _LETTER.search(token, match.start(), match.end() - 3)
        starts.append((letter.start() if letter else match.end() - 3, letter is None))
    if not starts:
        return token
    out = [token[: starts[0][0]]]
    # The first ? or # from the first start, searched for once. If it comes before the next
    # start, the query owns the rest of the token and the loop ends; if not, it is also the
    # first ? or # from every later start up to it. Searching from each start instead would
    # make the scan quadratic.
    query_at = -1
    for index, (start, schemeless) in enumerate(starts):
        if query_at < start:
            found = _QUERY_OR_FRAGMENT.search(token, start)
            query_at = found.start() if found else len(token)
        following = starts[index + 1][0] if index + 1 < len(starts) else len(token)
        end = len(token) if query_at < following else following
        piece = token[start:end]
        kind = secret_shapes.host_key(piece) if keys else None
        if kind is not None:
            # A key in the host: the whole URL goes, so step 3 never writes inside a host and a
            # second pass changes nothing (r2 L3).
            out.append(_REDACTED)
            if hits is not None:
                hits.append(kind)
        elif schemeless:
            # "${SCHEME}://user:pw@host": parsed with a stand-in scheme, written back without it.
            cleaned = _redact_url("x" + piece, refused)
            out.append(cleaned[1:] if cleaned.startswith("x://") else cleaned)
        else:
            out.append(_redact_url(piece, refused))
        if end == len(token):
            break
    return "".join(out)


def _redact_url(url: str, refused: list[str]) -> str:
    try:
        parsed = urlsplit(url)
    except ValueError as error:
        # A netloc urlsplit refuses may still hold credentials, so none of it is kept, and
        # only the error's class is logged: its text repeats the netloc.
        if not refused:
            refused.append(type(error).__name__)
        return _REDACTED
    if not parsed.scheme:
        return url
    # Built by hand in both branches: urlunsplit drops the // for a scheme urllib does not
    # know, so sqlite:///./app.db would come back as sqlite:/./app.db.
    if not parsed.netloc:
        # file:///x?token=... has no host, but its query and fragment still go.
        return f"{parsed.scheme}://{parsed.path}"
    hostname = parsed.hostname or ""
    if ":" in hostname:
        # IPv6 keeps its brackets, so cleaning it a second time changes nothing.
        hostname = f"[{hostname}]"
    try:
        port = f":{parsed.port}" if parsed.port else ""
    except ValueError:
        # A template such as http://{HOST}:{PORT} has no numeric port;
        # keep the host rather than failing the whole document.
        port = ""
    return f"{parsed.scheme}://{hostname}{port}{parsed.path}"


def _sorted_directions(listed: Sequence[str]) -> bool:
    positions = [_DIRECTION_ORDER.index(direction) for direction in listed]
    return positions == sorted(set(positions))


def _error_path(error: ValidationError) -> str:
    first = error.errors()[0]
    path = "/".join(str(part) for part in first["loc"])
    if path:
        return path
    ctx_err = str((first.get("ctx") or {}).get("error") or "").strip()
    if ctx_err in _CLOSED_BUILD_DETAIL_TOKENS:
        return ctx_err
    return ""
