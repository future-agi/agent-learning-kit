"""Decode PostgreSQL failures from SQLSTATE and structured diagnostic fields."""

from __future__ import annotations

import ast
import io
import json
import re
import tokenize
from collections.abc import Iterable, Mapping
from typing import Any

from ..compile.postgres import PostgresApplyError
from ..diagnostics import DiagnosticLocation, HarnessDiagnostic
from ..job import HarnessStage

_SQLSTATE_CODES = {
    "23502": "explicit_null_not_allowed",
    "23503": "foreign_key_missing",
    "23505": "unique_key_duplicate",
    "23514": "constraint_value_invalid",
    # The column's type cannot parse the authored text (a uuid, inet or enum value, say):
    # the value has to be authored again, recompiling the same value cannot fix it.
    "22P02": "value_shape_mismatch",
    "42804": "schema_type_mismatch",
    "42P01": "generated_setup_invalid",
    "42703": "generated_setup_invalid",
    "42601": "generated_setup_invalid",
}
AGENT_SQLSTATE_CLASSES: frozenset[str] = frozenset({"42", "3F"})
AGENT_SQLSTATE_CODES: frozenset[str] = frozenset({"22023"})


def is_agent_sqlstate(code: Any) -> bool:
    """True only for 5-char PostgreSQL SQLSTATE codes caused by the agent's query or role."""
    if not isinstance(code, str):
        return False
    trimmed = code.strip().upper()
    return len(trimmed) == 5 and (
        trimmed[:2] in AGENT_SQLSTATE_CLASSES or trimmed in AGENT_SQLSTATE_CODES
    )


_SQLSTATE_TOKEN_RE = re.compile(
    r"\bsqlstate\s*[\[:(=]?\s*['\"]?([0-9A-Z]{5})['\"]?"
    r"|\bpgcode\s*[:=]\s*['\"]?([0-9A-Z]{5})['\"]?",
    re.IGNORECASE,
)

# Machine-emitted PostgreSQL server errmsg templates from PostgreSQL's C source (not natural-language
# model or user prose), mapped to their 5-character SQLSTATE so is_agent_sqlstate stays the sole
# classification function.
# guc.c (check_role) / rolecmds.c: SET [LOCAL] ROLE against a missing role (22023; GRANT/ALTER is 42704).
_MISSING_ROLE_TEMPLATE = re.compile(r'\brole\s+"([^"]+)"\s+does not exist\b', re.IGNORECASE)


def missing_role_name(text: Any) -> str | None:
    """The role PostgreSQL's ``role "<name>" does not exist`` message names in ``text``, else ``None``."""
    named = _MISSING_ROLE_TEMPLATE.search(text) if isinstance(text, str) else None
    return named.group(1) if named else None


_AGENT_PG_ERROR_TEMPLATES: tuple[tuple[re.Pattern[str], str], ...] = (
    (_MISSING_ROLE_TEMPLATE, "22023"),
    # guc.c: SET [LOCAL] ROLE GUC validation error naming the role parameter.
    (re.compile(r'\binvalid value for parameter\s+"role":', re.IGNORECASE), "22023"),
    # parse_relation.c: double-quoted relation identifier missing from search_path.
    (re.compile(r'\brelation\s+"[^"]+"\s+does not exist\b', re.IGNORECASE), "42P01"),
    # parse_relation.c: double-quoted column identifier missing on target relation (unquoted omitted).
    (re.compile(r'\bcolumn\s+"[^"]+"\s+does not exist\b', re.IGNORECASE), "42703"),
    # namespace.c: double-quoted schema identifier missing from catalog.
    (re.compile(r'\bschema\s+"[^"]+"\s+does not exist\b', re.IGNORECASE), "3F000"),
    # parse_func.c: function lookup requiring an argument list "(...)" (bare names omitted).
    (
        re.compile(r"\bfunction\s+[^\s(]+\([^)]*\)\s+does not exist\b", re.IGNORECASE),
        "42883",
    ),
    # aclchk.c: object-type-qualified PostgreSQL privilege error.
    (
        re.compile(
            r"\bpermission denied for "
            r"(?:table|view|materialized view|relation|schema|sequence|function|database)\s+\S",
            re.IGNORECASE,
        ),
        "42501",
    ),
    # guc.c / rolecmds.c: role-switch privilege refusal naming a double-quoted role.
    (
        re.compile(
            r'\b(?:permission denied to set role|must be member of role)\s+"[^"]+"',
            re.IGNORECASE,
        ),
        "42501",
    ),
    # scan.l / gram.y: PostgreSQL SQL parser syntax error format.
    (
        re.compile(
            r'\bsyntax error at (?:or near\s+"[^"]+"|end of input\b)',
            re.IGNORECASE,
        ),
        "42601",
    ),
)


def extract_sqlstates(text: Any) -> tuple[str, ...]:
    """Return every 5-character SQLSTATE token found in ``text`` (uppercase).

    Matches ``SQLSTATE <code>``, ``SQLSTATE[<code>]``, ``sqlstate='<code>'``,
    ``pgcode=<code>``, and ``pgcode: <code>`` case-insensitively.
    """
    if not isinstance(text, str) or not text:
        return ()
    return tuple(
        (match.group(1) or match.group(2)).upper()
        for match in _SQLSTATE_TOKEN_RE.finditer(text)
    )


def _structured_error_texts(
    mapping: Mapping[str, Any] | None,
    *,
    is_error: bool,
    error_text: str,
) -> tuple[str, ...]:
    """Extract text only from error-bearing fields of a structured error envelope."""
    texts: list[str] = []
    if mapping is not None:
        for key in ("error", "message", "detail"):
            value = mapping.get(key)
            if isinstance(value, str) and value.strip():
                texts.append(value)
        content = mapping.get("content")
        if isinstance(content, list):
            for item in content:
                if isinstance(item, Mapping):
                    part = item.get("text")
                    if isinstance(part, str) and part.strip():
                        texts.append(part)
    if is_error and isinstance(error_text, str) and error_text.strip():
        texts.append(error_text)
    return tuple(texts)


def parse_framework_message_content(written: str) -> str | None:
    """Extract the unescaped string literal from a LangChain ``ToolMessage`` repr
    (``content='...'`` / ``content="..."``, optionally followed by `` <field>=...``).

    Uses Python's own tokenizer and literal reader so single-quoted, double-quoted, and
    nested-escaped payloads decode identically across call builders and span matching.
    """
    if not isinstance(written, str) or not written.startswith("content="):
        return None
    content = written.removeprefix("content=")
    try:
        first = next(tokenize.generate_tokens(io.StringIO(content).readline))
        rest = content[len(first.string) :]
        if first.type != tokenize.STRING or (
            rest and not re.match(r" [A-Za-z_]+=", rest)
        ):
            return None
        value = ast.literal_eval(first.string)
        return value if isinstance(value, str) else None
    except (SyntaxError, ValueError, RecursionError, tokenize.TokenError):
        return None


def _unwrap_result_for_db_error(result: Any) -> Any:
    """Unwrap JSON object strings, single-key ``{"output": ...}`` wrappers, and
    LangChain ``ToolMessage`` repr strings (``content='...'`` / ``content="..."``)
    in bounded steps before checking for a structured error envelope."""
    current = result
    for _ in range(4):
        if isinstance(current, Mapping) and set(current) == {"output"}:
            current = current["output"]
            continue
        if isinstance(current, str):
            stripped = current.strip()
            if stripped.startswith("content="):
                extracted = parse_framework_message_content(stripped)
                if extracted is not None:
                    current = extracted
                    continue
            if stripped.startswith("{"):
                try:
                    parsed = json.loads(stripped)
                except (ValueError, RecursionError):
                    parsed = None
                if isinstance(parsed, Mapping):
                    current = parsed
                    continue
        break
    return current


def db_error_reason(result: Any, sqlstate: str = "") -> str:
    """Derive a concise non-empty error reason from an agent-class DB error result or SQLSTATE."""
    unwrapped = _unwrap_result_for_db_error(result)
    mapping = unwrapped if isinstance(unwrapped, Mapping) else None
    texts = _structured_error_texts(mapping, is_error=False, error_text="")
    if texts:
        return texts[0].strip()[:500]
    code = sqlstate.strip().upper() if isinstance(sqlstate, str) else ""
    if not code and mapping is not None:
        for key in ("sqlstate", "pgcode"):
            raw = mapping.get(key)
            if isinstance(raw, str) and raw.strip():
                code = raw.strip().upper()
                break
    return f"database error (SQLSTATE {code})" if code else "database error"


def is_agent_db_error_result(
    result: Any,
    *,
    is_error: bool = False,
    error_text: str = "",
    refused: bool = False,
    refusal_code: str = "",
) -> bool:
    """Return True only when a tool result carries a structured PostgreSQL agent-side DB error.

    A call refused by a world rule (``refused=True`` or non-empty ``refusal_code``) always
    returns ``False`` so world-rule refusals whose detail happens to echo PostgreSQL wording
    remain eligible for ``answered()``.

    Two-part rule:
    1. Structured error envelope: protocol/span ``is_error is True``, OR ``result`` (after
       unwrapping JSON object strings, single-key ``{"output": ...}`` wrappers, and LangChain
       ``ToolMessage`` ``content='...'`` / ``content="..."`` reprs) is a mapping with
       ``ok is False`` (strict bool), ``is_error is True``, ``isError is True``, or
       ``status == "error"`` (case-insensitive). Normal payloads that merely contain an
       ``"error"`` field fail Part 1.
    2. PostgreSQL SQLSTATE resolution, decided solely by ``is_agent_sqlstate(code)``:
       checks structured ``sqlstate``/``pgcode`` fields, explicit SQLSTATE tokens via
       ``extract_sqlstates``, or exact machine-emitted PostgreSQL server ``errmsg`` templates
       from PostgreSQL's C source (not natural-language model or user prose):
       - ``role "<name>" does not exist`` (``22023``, ``guc.c``)
       - ``invalid value for parameter "role":`` (``22023``, ``guc.c``)
       - ``relation "<name>" does not exist`` (``42P01``, ``parse_relation.c``)
       - ``column "<name>" does not exist`` (``42703``, ``parse_relation.c``; double-quoted only)
       - ``schema "<name>" does not exist`` (``3F000``, ``namespace.c``)
       - ``function <name>(...) does not exist`` (``42883``, ``parse_func.c``; requires ``(``)
       - ``permission denied for <pg-object> <name>`` (``42501``, ``aclchk.c``)
       - ``permission denied to set role "<name>"`` / ``must be member of role "<name>"``
         (``42501``, ``guc.c``/``rolecmds.c``)
       - ``syntax error at or near "<tok>"`` / ``syntax error at end of input``
         (``42601``, ``scan.l``/``gram.y``)

    Fail-open contract: other database drivers (MySQL, SQLite), non-English ``lc_messages``,
    and application wrappers that strip PostgreSQL's message stay fail-open (same as dev).
    ``_AGENT_PG_ERROR_TEMPLATES`` must not be extended with ad-hoc phrases.
    """
    if refused or bool(refusal_code):
        return False
    result = _unwrap_result_for_db_error(result)

    mapping = result if isinstance(result, Mapping) else None
    has_envelope = bool(is_error)
    if not has_envelope and mapping is not None:
        status = mapping.get("status")
        has_envelope = (
            mapping.get("ok") is False
            or mapping.get("is_error") is True
            or mapping.get("isError") is True
            or (isinstance(status, str) and status.strip().lower() == "error")
        )
    if not has_envelope:
        return False

    if mapping is not None:
        for key in ("sqlstate", "pgcode"):
            if is_agent_sqlstate(mapping.get(key)):
                return True

    for text in _structured_error_texts(
        mapping, is_error=bool(is_error), error_text=error_text
    ):
        if any(is_agent_sqlstate(code) for code in extract_sqlstates(text)):
            return True
        for pattern, sqlstate in _AGENT_PG_ERROR_TEMPLATES:
            if pattern.search(text) and is_agent_sqlstate(sqlstate):
                return True
    return False


# A data exception's message quotes the authored value, which may hold quotes of its own:
# the type is read only from PostgreSQL's text around the value, and the diagnostic's
# message is a fixed sentence, never a copy of PostgreSQL's.
_INPUT_TYPE = re.compile(r"for type ([A-Za-z_][A-Za-z0-9_ ]*?)\s*(?::|$)")
_VALUE_REFUSED = "an authored value does not fit its column"
_ARRAY_REFUSED = "an authored value is not a valid array literal"


def _type_named(message: str) -> str | None:
    """The type PostgreSQL names before the quoted value or after it."""
    for part in (
        message.split('"', 1)[0],
        message.rsplit('"', 1)[1] if '"' in message else "",
    ):
        named = _INPUT_TYPE.search(part)
        if named:
            return named.group(1).strip()
    return None


def _text(value: Any) -> str | None:
    if value is None:
        return None
    rendered = str(value).strip()
    return rendered or None


def diagnose_postgres_error(
    error: BaseException,
    *,
    stage: HarnessStage,
    component: str = "postgres",
    secret_values: Iterable[str] = (),
    evidence_refs: Iterable[str] = (),
) -> HarnessDiagnostic:
    """Produce a persistable diagnosis without retaining the raw exception."""

    written_table = written_row = None
    if isinstance(error, PostgresApplyError):
        written_table, written_row, error = error.table, error.row_identity, error.error
    sqlstate = _text(getattr(error, "sqlstate", None))
    diag = getattr(error, "diag", None)
    datatype = _text(getattr(diag, "datatype_name", None)) if diag else None
    primary = _text(getattr(diag, "message_primary", None)) if diag else None
    message = primary or _text(error) or "PostgreSQL operation failed"
    code = _SQLSTATE_CODES.get(sqlstate or "", "unsupported_source_construct")
    if (sqlstate or "").startswith("22"):
        # PostgreSQL sends no datatype for 22P02; its message names the type.
        datatype = datatype or _type_named(message)
        array = message.startswith("malformed array literal") or bool(
            datatype and (datatype.startswith("_") or datatype.endswith("[]"))
        )
        if sqlstate == "22P02" and array:
            code = "array_shape_mismatch"
        message = _ARRAY_REFUSED if array else _VALUE_REFUSED
        if datatype:
            message += f" (type {datatype})"
    elif (sqlstate or "").startswith("23") and written_row:
        # PostgreSQL names the table and the constraint, never the row.
        message += f" (world row {written_row})"
    return HarnessDiagnostic.create(
        stage=stage,
        component=component,
        code=code,
        message=f"PostgreSQL {sqlstate or 'unknown SQLSTATE'}: {message}",
        location=DiagnosticLocation(
            table=(_text(getattr(diag, "table_name", None)) if diag else None)
            or _text(written_table),
            column=_text(getattr(diag, "column_name", None)) if diag else None,
            constraint=_text(getattr(diag, "constraint_name", None)) if diag else None,
            datatype=datatype,
        ),
        secret_values=secret_values,
        evidence_refs=evidence_refs,
    )


__all__ = [
    "AGENT_SQLSTATE_CLASSES",
    "AGENT_SQLSTATE_CODES",
    "db_error_reason",
    "diagnose_postgres_error",
    "extract_sqlstates",
    "is_agent_db_error_result",
    "is_agent_sqlstate",
    "missing_role_name",
    "parse_framework_message_content",
]
