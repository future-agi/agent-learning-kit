"""Static AST translator from Alembic Python migrations to PostgreSQL DDL.

Reads migration files strictly as Python ASTs (via ``python_source.read_module`` and
``python_source.parsed``) and never imports, compiles, or executes repository code.
"""

from __future__ import annotations

import ast
import heapq
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..python_source import LARGEST_PARSED_MODULE, parsed, read_module
from .ddl import documented_ddl_statements

_MAX_REVISION_FILES = 1000
_MAX_LOOP_STEPS_PER_REVISION = 5000
_MAX_EVAL_DEPTH = 32
_INDEX_USING_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_DOLLAR_QUOTE_RE = re.compile(r"\$[A-Za-z0-9_]*\$")
_INDEX_PG_KWARGS = frozenset({"postgresql_where", "postgresql_using", "postgresql_include"})
_INDEX_IGNORED_DIALECT_KWARGS = frozenset(
    {
        "postgresql_concurrently",
        "sqlite_where",
        "mysql_length",
        "mysql_prefix",
        "mysql_using",
        "mysql_with_parser",
        "mariadb_length",
        "mariadb_prefix",
        "mariadb_using",
        "mariadb_with_parser",
        "mssql_clustered",
        "mssql_include",
        "mssql_where",
        "mssql_columnstore",
        "oracle_bitmap",
        "oracle_compress",
    }
)
_SERIAL_TYPES = {
    "INTEGER": "SERIAL",
    "BIGINT": "BIGSERIAL",
    "SMALLINT": "SMALLSERIAL",
}
_COLUMN_IGNORED_KWARGS = frozenset({"comment", "info", "quote", "doc", "autoincrement", "key", "system"})
_ALLOWED_FK_ACTIONS = frozenset({"CASCADE", "SET NULL", "SET DEFAULT", "RESTRICT", "NO ACTION"})
_ANSI_NO_PAREN_FUNCS = frozenset(
    {
        "current_timestamp",
        "current_date",
        "current_time",
        "localtime",
        "localtimestamp",
        "current_user",
        "session_user",
        "user",
    }
)
_PORTABLE_SERVER_DEFAULT_FUNCS = _ANSI_NO_PAREN_FUNCS | frozenset({"now"})
_PORTABLE_SERVER_DEFAULT_TEXT = _ANSI_NO_PAREN_FUNCS | frozenset({"now()"})


def _is_portable_server_default_text(sql: str) -> bool:
    """Return True for ANSI/PostgreSQL-safe server_default text expressions."""
    text = sql.strip()
    if text.startswith("(") and text.endswith(")"):
        text = text[1:-1].strip()
    return text.lower() in _PORTABLE_SERVER_DEFAULT_TEXT


class AlembicSchemaError(ValueError):
    """Raised when an Alembic migration chain cannot be safely translated to PostgreSQL DDL."""


@dataclass(frozen=True)
class _Revision:
    revision: str
    parents: tuple[str, ...]
    relpath: str
    tree: ast.Module


def _quote_ident(name: str, *, where: str) -> str:
    if not isinstance(name, str) or not name or "\x00" in name:
        raise AlembicSchemaError(f"{where}: invalid SQL identifier {name!r}")
    return '"' + name.replace('"', '""') + '"'


def _quote_string(value: str, *, where: str) -> str:
    if "\x00" in value:
        raise AlembicSchemaError(f"{where}: NUL byte in SQL string literal")
    return "'" + value.replace("'", "''") + "'"


def _sql_fragment(text: str, label: str, *, where: str) -> str:
    if "\x00" in text:
        raise AlembicSchemaError(f"{where}: NUL byte in {label}")
    if _DOLLAR_QUOTE_RE.search(text):
        raise AlembicSchemaError(f"{where}: unsafe SQL token in {label}")
    quote: str | None = None
    escape_string = False
    index = 0
    while index < len(text):
        ch = text[index]
        if quote is not None:
            if escape_string and ch == "\\":
                index += 1
            elif ch == quote:
                if index + 1 < len(text) and text[index + 1] == quote:
                    index += 1
                else:
                    quote = None
                    escape_string = False
        elif (
            ch in {"e", "E"}
            and index + 1 < len(text)
            and text[index + 1] == "'"
            and (index == 0 or not (text[index - 1].isalnum() or text[index - 1] in {"_", "$"}))
        ):
            quote = "'"
            escape_string = True
            index += 1
        elif ch in {"'", '"'}:
            quote = ch
        elif (
            ch == ";"
            or (ch == "-" and index + 1 < len(text) and text[index + 1] == "-")
            or (ch == "/" and index + 1 < len(text) and text[index + 1] == "*")
        ):
            raise AlembicSchemaError(f"{where}: unsafe SQL token in {label}")
        index += 1
    if quote is not None:
        raise AlembicSchemaError(f"{where}: unbalanced quote in {label}")
    return text


def _check_schema(schema: Any, *, where: str) -> None:
    if schema is None:
        return
    if not isinstance(schema, str) or schema.lower() != "public":
        raise AlembicSchemaError(f"{where}: unsupported non-public schema {schema!r}")


def _check_allowed_kwargs(
    kwargs: dict[str, ast.AST], allowed: set[str] | frozenset[str], label: str, *, where: str
) -> None:
    unknown = sorted(set(kwargs) - allowed)
    if unknown:
        raise AlembicSchemaError(f"{where}: unsupported {label} keyword(s): {', '.join(unknown)}")


def _call_tail(node: ast.AST) -> str | None:
    if not isinstance(node, ast.Call):
        return None
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return None


def _resolve_var(node: ast.AST, env: dict[str, ast.AST]) -> ast.AST:
    seen: set[str] = set()
    current = node
    while isinstance(current, ast.Name) and current.id in env and current.id not in seen:
        seen.add(current.id)
        current = env[current.id]
    return current


def _unwrap_op_f(node: ast.AST, env: dict[str, ast.AST], *, where: str) -> ast.AST:
    current = _resolve_var(node, env)
    if (
        isinstance(current, ast.Call)
        and isinstance(current.func, ast.Attribute)
        and current.func.attr == "f"
        and isinstance(current.func.value, ast.Name)
        and current.func.value.id == "op"
        and len(current.args) == 1
        and not current.keywords
    ):
        return _resolve_var(current.args[0], env)
    return current


def _snapshot_expr(node: ast.AST, env: dict[str, ast.AST], *, depth: int = 0) -> ast.AST:
    if depth > _MAX_EVAL_DEPTH:
        return node
    if isinstance(node, ast.Name):
        return _resolve_var(node, env) if node.id in env else node
    if isinstance(node, ast.JoinedStr):
        snapped = ast.copy_location(
            ast.JoinedStr(
                values=[_snapshot_expr(v, env, depth=depth + 1) for v in node.values]
            ),
            node,
        )
        try:
            folded = _eval_str(snapped, env, where="<snapshot>")
        except AlembicSchemaError:
            return snapped
        return ast.copy_location(ast.Constant(value=folded), node)
    if isinstance(node, ast.FormattedValue):
        return ast.copy_location(
            ast.FormattedValue(
                value=_snapshot_expr(node.value, env, depth=depth + 1),
                conversion=node.conversion,
                format_spec=(
                    _snapshot_expr(node.format_spec, env, depth=depth + 1)
                    if node.format_spec is not None
                    else None
                ),
            ),
            node,
        )
    if isinstance(node, (ast.List, ast.Tuple)):
        return ast.copy_location(
            type(node)(
                elts=[_snapshot_expr(e, env, depth=depth + 1) for e in node.elts],
                ctx=node.ctx,
            ),
            node,
        )
    if isinstance(node, ast.Set):
        return ast.copy_location(
            ast.Set(elts=[_snapshot_expr(e, env, depth=depth + 1) for e in node.elts]),
            node,
        )
    if isinstance(node, ast.Attribute):
        return ast.copy_location(
            ast.Attribute(
                value=_snapshot_expr(node.value, env, depth=depth + 1),
                attr=node.attr,
                ctx=node.ctx,
            ),
            node,
        )
    if isinstance(node, ast.Compare):
        return ast.copy_location(
            ast.Compare(
                left=_snapshot_expr(node.left, env, depth=depth + 1),
                ops=node.ops,
                comparators=[
                    _snapshot_expr(c, env, depth=depth + 1) for c in node.comparators
                ],
            ),
            node,
        )
    if isinstance(node, ast.Call):
        return ast.copy_location(
            ast.Call(
                func=_snapshot_expr(node.func, env, depth=depth + 1),
                args=[_snapshot_expr(a, env, depth=depth + 1) for a in node.args],
                keywords=[
                    ast.copy_location(
                        ast.keyword(
                            arg=kw.arg,
                            value=_snapshot_expr(kw.value, env, depth=depth + 1),
                        ),
                        kw,
                    )
                    for kw in node.keywords
                ],
            ),
            node,
        )
    return node


def _eval_literal(node: ast.AST, env: dict[str, ast.AST], *, where: str, _depth: int = 0) -> Any:
    if _depth > _MAX_EVAL_DEPTH:
        raise AlembicSchemaError(f"{where}: expression nesting exceeds limit")
    resolved = _unwrap_op_f(node, env, where=where)
    if isinstance(resolved, (ast.List, ast.Tuple)):
        items = [_eval_literal(elt, env, where=where, _depth=_depth + 1) for elt in resolved.elts]
        return tuple(items) if isinstance(resolved, ast.Tuple) else items
    try:
        return ast.literal_eval(resolved)
    except (ValueError, TypeError, RecursionError) as exc:
        raise AlembicSchemaError(f"{where}: expected a literal value") from exc


def _eval_str(node: ast.AST, env: dict[str, ast.AST], *, where: str) -> str:
    resolved = _unwrap_op_f(node, env, where=where)
    if isinstance(resolved, ast.JoinedStr):
        parts: list[str] = []
        for part in resolved.values:
            if isinstance(part, ast.Constant) and isinstance(part.value, str):
                parts.append(part.value)
            elif isinstance(part, ast.FormattedValue):
                if part.conversion != -1 or part.format_spec is not None:
                    raise AlembicSchemaError(f"{where}: expected a string literal")
                val = _eval_literal(part.value, env, where=where)
                if isinstance(val, bool) or not isinstance(val, (str, int)):
                    raise AlembicSchemaError(f"{where}: expected a string literal")
                parts.append(str(val))
            else:
                raise AlembicSchemaError(f"{where}: expected a string literal")
        return "".join(parts)
    value = _eval_literal(resolved, env, where=where)
    if not isinstance(value, str):
        raise AlembicSchemaError(f"{where}: expected a string literal")
    return value


def _eval_bool(node: ast.AST, env: dict[str, ast.AST], label: str, *, where: str) -> bool:
    value = _eval_literal(node, env, where=where)
    if not isinstance(value, bool):
        raise AlembicSchemaError(f"{where}: {label} must be bool")
    return value


def _eval_str_list(node: ast.AST, env: dict[str, ast.AST], *, where: str) -> list[str]:
    resolved = _unwrap_op_f(node, env, where=where)
    if isinstance(resolved, (ast.List, ast.Tuple)):
        return [_eval_str(elt, env, where=where) for elt in resolved.elts]
    value = _eval_literal(resolved, env, where=where)
    if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) for item in value):
        raise AlembicSchemaError(f"{where}: expected a list of string literals")
    return list(value)


def _kw_map(call: ast.Call, *, where: str) -> dict[str, ast.AST]:
    result: dict[str, ast.AST] = {}
    for kw in call.keywords:
        if kw.arg is None:
            raise AlembicSchemaError(f"{where}: **kwargs unpacking is not supported")
        result[kw.arg] = kw.value
    return result


def _parse_parents(value: Any, *, where: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,) if value else ()
    if isinstance(value, (tuple, list)) and all(isinstance(item, str) and item for item in value):
        return tuple(value)
    raise AlembicSchemaError(f"{where}: invalid revision parent value {value!r}")


def _parse_revision_file(path: Path, relpath: str) -> _Revision | None:
    raw = read_module(path, LARGEST_PARSED_MODULE)
    if raw is None:
        raise AlembicSchemaError(f"{relpath}: file exceeds {LARGEST_PARSED_MODULE} bytes or cannot be read")
    tree = parsed(raw)
    if tree is None:
        raise AlembicSchemaError(f"{relpath}: cannot parse migration file as Python")

    revision_node: ast.AST | None = None
    down_node: ast.AST | None = None
    depends_node: ast.AST | None = None
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    if target.id == "revision":
                        revision_node = stmt.value
                    elif target.id == "down_revision":
                        down_node = stmt.value
                    elif target.id == "depends_on":
                        depends_node = stmt.value
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
            if stmt.target.id == "revision":
                revision_node = stmt.value
            elif stmt.target.id == "down_revision":
                down_node = stmt.value
            elif stmt.target.id == "depends_on":
                depends_node = stmt.value

    if revision_node is None:
        return None
    where = f"{relpath}:{getattr(revision_node, 'lineno', 1)}"
    try:
        rev_value = ast.literal_eval(revision_node)
    except (ValueError, TypeError) as exc:
        raise AlembicSchemaError(f"{where}: non-literal revision identifier") from exc
    if not isinstance(rev_value, str) or not rev_value:
        raise AlembicSchemaError(f"{where}: revision must be a non-empty string literal")

    parents: list[str] = []
    for label, node in (("down_revision", down_node), ("depends_on", depends_node)):
        if node is None:
            continue
        node_where = f"{relpath}:{getattr(node, 'lineno', 1)}"
        try:
            evaluated = ast.literal_eval(node)
        except (ValueError, TypeError) as exc:
            raise AlembicSchemaError(f"{node_where}: non-literal {label}") from exc
        parents.extend(_parse_parents(evaluated, where=node_where))

    return _Revision(
        revision=rev_value,
        parents=tuple(dict.fromkeys(parents)),
        relpath=relpath,
        tree=tree,
    )


def _order_revisions(revisions: list[_Revision]) -> list[_Revision]:
    by_id: dict[str, _Revision] = {}
    for rev in revisions:
        if rev.revision in by_id:
            raise AlembicSchemaError(f"{rev.relpath}: duplicate revision {rev.revision!r}")
        by_id[rev.revision] = rev

    indegree: dict[str, int] = {rev_id: 0 for rev_id in by_id}
    children: dict[str, list[str]] = {rev_id: [] for rev_id in by_id}
    for rev in revisions:
        for parent in rev.parents:
            if parent not in by_id:
                raise AlembicSchemaError(
                    f"{rev.relpath}: unknown parent revision {parent!r} for {rev.revision!r}"
                )
            children[parent].append(rev.revision)
            indegree[rev.revision] += 1

    ready = [rev_id for rev_id, deg in indegree.items() if deg == 0]
    if not ready:
        first = min(revisions, key=lambda item: item.relpath)
        raise AlembicSchemaError(f"{first.relpath}: migration cycle or missing base revision")
    heapq.heapify(ready)

    ordered: list[_Revision] = []
    while ready:
        current = heapq.heappop(ready)
        ordered.append(by_id[current])
        for child in children[current]:
            indegree[child] -= 1
            if indegree[child] == 0:
                heapq.heappush(ready, child)

    if len(ordered) != len(by_id):
        remaining = sorted(rev_id for rev_id, deg in indegree.items() if deg > 0)
        raise AlembicSchemaError(
            f"{by_id[remaining[0]].relpath}: revision cycle involving {remaining[0]!r}"
        )
    return ordered


def _format_fk_ref(ref: str, *, where: str) -> tuple[str, str]:
    parts = ref.split(".")
    if len(parts) == 2:
        table, column = parts
    elif len(parts) == 3:
        schema, table, column = parts
        _check_schema(schema, where=where)
    else:
        raise AlembicSchemaError(f"{where}: invalid foreign key target {ref!r}")
    return _quote_ident(table, where=where), _quote_ident(column, where=where)


def _format_fk_actions(kwargs: dict[str, ast.AST], env: dict[str, ast.AST], *, where: str) -> str:
    clauses: list[str] = []
    for kw_name, sql_kw in (("ondelete", "ON DELETE"), ("onupdate", "ON UPDATE")):
        if kw_name not in kwargs:
            continue
        raw = _eval_literal(kwargs[kw_name], env, where=where)
        if raw is None:
            continue
        if not isinstance(raw, str) or raw.upper() not in _ALLOWED_FK_ACTIONS:
            raise AlembicSchemaError(f"{where}: unsupported foreign key {kw_name}={raw!r}")
        clauses.append(f"{sql_kw} {raw.upper()}")
    return (" " + " ".join(clauses)) if clauses else ""


class _RevisionTranslator:
    def __init__(self, relpath: str, created_enums: set[str]) -> None:
        self.relpath = relpath
        self.created_enums = created_enums
        self.statements: list[str] = []
        self.has_unguarded_raw_sql: bool = False
        self._non_sqlite_dialect_depth = 0
        self._loop_steps = 0

    def _mark_unguarded_raw_sql(self) -> None:
        if self._non_sqlite_dialect_depth == 0:
            self.has_unguarded_raw_sql = True

    def _where(self, node: ast.AST) -> str:
        return f"{self.relpath}:{getattr(node, 'lineno', 1)}"

    def _emit_enum(self, name: str, values: list[str], *, create_type: bool, where: str) -> str:
        quoted = _quote_ident(name, where=where)
        if create_type and name not in self.created_enums:
            self.created_enums.add(name)
            members = ", ".join(_quote_string(value, where=where) for value in values)
            self.statements.append(f"CREATE TYPE {quoted} AS ENUM ({members});")
        return quoted

    def _parse_enum_call(self, call: ast.Call, env: dict[str, ast.AST]) -> tuple[str, list[str], bool, bool]:
        where = self._where(call)
        kwargs = _kw_map(call, where=where)
        _check_allowed_kwargs(
            kwargs, {"name", "native_enum", "create_type", "schema"}, "Enum", where=where
        )
        native_enum = (
            _eval_bool(kwargs["native_enum"], env, "Enum native_enum", where=where)
            if "native_enum" in kwargs
            else True
        )
        create_type = (
            _eval_bool(kwargs["create_type"], env, "Enum create_type", where=where)
            if "create_type" in kwargs
            else True
        )
        if "schema" in kwargs:
            _check_schema(_eval_literal(kwargs["schema"], env, where=where), where=where)
        values: list[str] = []
        for arg in call.args:
            val = _eval_literal(arg, env, where=where)
            if not isinstance(val, str):
                raise AlembicSchemaError(f"{where}: Enum values must be string literals")
            values.append(val)
        if not values:
            raise AlembicSchemaError(f"{where}: Enum requires explicit string values")
        if not native_enum:
            return "", values, False, create_type
        if "name" not in kwargs:
            raise AlembicSchemaError(f"{where}: PostgreSQL Enum requires a string name=")
        enum_name = _eval_str(kwargs["name"], env, where=where)
        return enum_name, values, True, create_type

    def _translate_type(self, node: ast.AST, env: dict[str, ast.AST]) -> str:
        resolved = _resolve_var(node, env)
        where = self._where(resolved)
        if isinstance(resolved, ast.Name):
            type_name = resolved.id
            args: list[ast.AST] = []
            kwargs: dict[str, ast.AST] = {}
        elif isinstance(resolved, ast.Attribute):
            type_name = resolved.attr
            args = []
            kwargs = {}
        elif isinstance(resolved, ast.Call):
            tail = _call_tail(resolved)
            if not tail:
                raise AlembicSchemaError(f"{where}: unsupported column type expression")
            type_name = tail
            args = list(resolved.args)
            kwargs = _kw_map(resolved, where=where)
        else:
            raise AlembicSchemaError(f"{where}: unsupported column type expression")

        if type_name in {"Integer", "INTEGER", "Int"}:
            _check_allowed_kwargs(kwargs, set(), type_name, where=where)
            if args:
                raise AlembicSchemaError(f"{where}: unsupported positional args for {type_name}")
            return "INTEGER"
        if type_name in {"BigInteger", "BIGINT"}:
            _check_allowed_kwargs(kwargs, set(), type_name, where=where)
            if args:
                raise AlembicSchemaError(f"{where}: unsupported positional args for {type_name}")
            return "BIGINT"
        if type_name in {"SmallInteger", "SMALLINT"}:
            _check_allowed_kwargs(kwargs, set(), type_name, where=where)
            if args:
                raise AlembicSchemaError(f"{where}: unsupported positional args for {type_name}")
            return "SMALLINT"
        if type_name in {"String", "VARCHAR", "Unicode", "AutoString"}:
            _check_allowed_kwargs(kwargs, {"length"}, type_name, where=where)
            if len(args) > 1:
                raise AlembicSchemaError(f"{where}: too many positional args for {type_name}")
            length_node = args[0] if args else kwargs.get("length")
            if length_node is not None:
                length = _eval_literal(length_node, env, where=where)
                if isinstance(length, int) and not isinstance(length, bool) and length > 0:
                    return f"VARCHAR({length})"
                if length is not None:
                    raise AlembicSchemaError(f"{where}: invalid {type_name} length {length!r}")
            return "VARCHAR"
        if type_name in {"CHAR", "NCHAR"}:
            _check_allowed_kwargs(kwargs, {"length"}, type_name, where=where)
            if len(args) > 1:
                raise AlembicSchemaError(f"{where}: too many positional args for {type_name}")
            length_node = args[0] if args else kwargs.get("length")
            if length_node is not None:
                length = _eval_literal(length_node, env, where=where)
                if isinstance(length, int) and not isinstance(length, bool) and length > 0:
                    return f"CHAR({length})"
                if length is not None:
                    raise AlembicSchemaError(f"{where}: invalid {type_name} length {length!r}")
            return "CHAR"
        if type_name in {"Text", "TEXT", "UnicodeText"}:
            _check_allowed_kwargs(kwargs, set(), type_name, where=where)
            if args:
                raise AlembicSchemaError(f"{where}: unsupported positional args for {type_name}")
            return "TEXT"
        if type_name in {"Boolean", "BOOLEAN"}:
            _check_allowed_kwargs(kwargs, {"create_constraint", "name"}, type_name, where=where)
            if args:
                raise AlembicSchemaError(f"{where}: unsupported positional args for {type_name}")
            return "BOOLEAN"
        if type_name in {"Float", "FLOAT"}:
            _check_allowed_kwargs(kwargs, {"precision", "asdecimal", "decimal_return_scale"}, type_name, where=where)
            if len(args) > 1:
                raise AlembicSchemaError(f"{where}: too many positional args for {type_name}")
            precision_node = args[0] if args else kwargs.get("precision")
            if precision_node is not None:
                precision = _eval_literal(precision_node, env, where=where)
                if isinstance(precision, int) and not isinstance(precision, bool) and precision > 0:
                    return f"FLOAT({precision})"
                if precision is not None:
                    raise AlembicSchemaError(f"{where}: invalid Float precision {precision!r}")
            return "FLOAT"
        if type_name in {"Double", "DOUBLE", "DOUBLE_PRECISION"}:
            _check_allowed_kwargs(kwargs, {"precision", "asdecimal"}, type_name, where=where)
            return "DOUBLE PRECISION"
        if type_name in {"REAL", "Real"}:
            _check_allowed_kwargs(kwargs, {"precision", "asdecimal"}, type_name, where=where)
            return "REAL"
        if type_name in {"Numeric", "NUMERIC", "DECIMAL", "Decimal"}:
            _check_allowed_kwargs(
                kwargs, {"precision", "scale", "asdecimal", "decimal_return_scale"}, type_name, where=where
            )
            if len(args) > 2:
                raise AlembicSchemaError(f"{where}: too many positional args for {type_name}")
            precision_node = args[0] if len(args) >= 1 else kwargs.get("precision")
            scale_node = args[1] if len(args) >= 2 else kwargs.get("scale")
            precision = _eval_literal(precision_node, env, where=where) if precision_node is not None else None
            scale = _eval_literal(scale_node, env, where=where) if scale_node is not None else None
            if precision is not None:
                if not isinstance(precision, int) or isinstance(precision, bool) or precision <= 0:
                    raise AlembicSchemaError(f"{where}: invalid Numeric precision {precision!r}")
                if scale is not None:
                    if not isinstance(scale, int) or isinstance(scale, bool) or scale < 0:
                        raise AlembicSchemaError(f"{where}: invalid Numeric scale {scale!r}")
                    return f"NUMERIC({precision}, {scale})"
                return f"NUMERIC({precision})"
            return "NUMERIC"
        if type_name in {"DateTime", "TIMESTAMP"}:
            _check_allowed_kwargs(kwargs, {"timezone"}, type_name, where=where)
            if args:
                raise AlembicSchemaError(f"{where}: unsupported positional args for {type_name}")
            tz = (
                _eval_bool(kwargs["timezone"], env, f"{type_name} timezone", where=where)
                if "timezone" in kwargs
                else False
            )
            return "TIMESTAMP WITH TIME ZONE" if tz else "TIMESTAMP WITHOUT TIME ZONE"
        if type_name in {"Date", "DATE"}:
            _check_allowed_kwargs(kwargs, set(), type_name, where=where)
            if args:
                raise AlembicSchemaError(f"{where}: unsupported positional args for {type_name}")
            return "DATE"
        if type_name in {"Time", "TIME"}:
            _check_allowed_kwargs(kwargs, {"timezone"}, type_name, where=where)
            if args:
                raise AlembicSchemaError(f"{where}: unsupported positional args for {type_name}")
            tz = (
                _eval_bool(kwargs["timezone"], env, f"{type_name} timezone", where=where)
                if "timezone" in kwargs
                else False
            )
            return "TIME WITH TIME ZONE" if tz else "TIME WITHOUT TIME ZONE"
        if type_name in {"Interval", "INTERVAL"}:
            _check_allowed_kwargs(kwargs, {"native", "second_precision", "day_precision"}, type_name, where=where)
            return "INTERVAL"
        if type_name in {"LargeBinary", "BYTEA"}:
            _check_allowed_kwargs(kwargs, {"length"}, type_name, where=where)
            return "BYTEA"
        if type_name in {"UUID", "Uuid"}:
            _check_allowed_kwargs(kwargs, {"as_uuid", "native_uuid"}, type_name, where=where)
            return "UUID"
        if type_name == "JSON":
            _check_allowed_kwargs(kwargs, {"astext_type", "none_as_null"}, type_name, where=where)
            return "JSON"
        if type_name == "JSONB":
            _check_allowed_kwargs(kwargs, {"astext_type", "none_as_null"}, type_name, where=where)
            return "JSONB"
        if type_name == "ARRAY":
            _check_allowed_kwargs(kwargs, {"item_type", "as_tuple", "dimensions", "zero_indexes"}, type_name, where=where)
            item_node = args[0] if args else kwargs.get("item_type")
            if item_node is None:
                raise AlembicSchemaError(f"{where}: ARRAY requires an inner type")
            inner = self._translate_type(item_node, env)
            return f"{inner}[]"
        if type_name in {"INET", "CIDR", "TSVECTOR"}:
            _check_allowed_kwargs(kwargs, set(), type_name, where=where)
            if args:
                raise AlembicSchemaError(f"{where}: unsupported positional args for {type_name}")
            return type_name
        if type_name in {"Enum", "ENUM"}:
            if not isinstance(resolved, ast.Call):
                raise AlembicSchemaError(f"{where}: Enum type must be called with values")
            enum_name, values, native_enum, create_type = self._parse_enum_call(resolved, env)
            if not native_enum:
                return "VARCHAR"
            return self._emit_enum(enum_name, values, create_type=create_type, where=where)
        raise AlembicSchemaError(f"{where}: unsupported column type {type_name!r}")

    def _translate_server_default(self, node: ast.AST, env: dict[str, ast.AST]) -> str:
        resolved = _resolve_var(node, env)
        where = self._where(resolved)
        if isinstance(resolved, ast.Constant) and isinstance(resolved.value, str):
            return _quote_string(resolved.value, where=where)
        if isinstance(resolved, ast.Call):
            tail = _call_tail(resolved)
            if tail == "text" and len(resolved.args) == 1 and not resolved.keywords:
                sql = _eval_str(resolved.args[0], env, where=where)
                fragment = _sql_fragment(sql, "server_default text", where=where)
                if not _is_portable_server_default_text(fragment):
                    self._mark_unguarded_raw_sql()
                return fragment
            if (
                isinstance(resolved.func, ast.Attribute)
                and not resolved.args
                and not resolved.keywords
            ):
                base = resolved.func.value
                is_func = (isinstance(base, ast.Name) and base.id == "func") or (
                    isinstance(base, ast.Attribute) and base.attr == "func"
                )
                if is_func:
                    fn_name = resolved.func.attr
                    if fn_name.isidentifier():
                        lower_fn = fn_name.lower()
                        if lower_fn not in _PORTABLE_SERVER_DEFAULT_FUNCS:
                            self._mark_unguarded_raw_sql()
                        if lower_fn in _ANSI_NO_PAREN_FUNCS:
                            return fn_name.upper()
                        return f"{fn_name}()"
        raise AlembicSchemaError(f"{where}: unsupported server_default expression")

    def _parse_column(
        self,
        call: ast.Call,
        env: dict[str, ast.AST],
        *,
        table_pk_cols: set[str],
        table_fk_cols: set[str],
        allow_primary_key: bool,
    ) -> tuple[str, str, bool, bool]:
        """Return (column_name, column_sql, has_inline_index, unique_index)."""
        where = self._where(call)
        if len(call.args) < 2:
            raise AlembicSchemaError(f"{where}: Column requires at least name and type")
        col_name = _eval_str(call.args[0], env, where=where)
        col_type = self._translate_type(call.args[1], env)
        kwargs = _kw_map(call, where=where)

        allowed = {
            "nullable",
            "primary_key",
            "unique",
            "index",
            "default",
            "server_default",
            *_COLUMN_IGNORED_KWARGS,
        }
        _check_allowed_kwargs(kwargs, allowed, "Column", where=where)

        primary_key = (
            _eval_bool(kwargs["primary_key"], env, "Column primary_key", where=where)
            if "primary_key" in kwargs
            else False
        )
        if primary_key and not allow_primary_key:
            raise AlembicSchemaError(f"{where}: primary_key=True is not supported in add_column")

        nullable: bool | None = (
            _eval_bool(kwargs["nullable"], env, "Column nullable", where=where)
            if "nullable" in kwargs
            else None
        )
        unique = (
            _eval_bool(kwargs["unique"], env, "Column unique", where=where)
            if "unique" in kwargs
            else False
        )
        has_index = (
            _eval_bool(kwargs["index"], env, "Column index", where=where)
            if "index" in kwargs
            else False
        )

        autoincrement: Any = "auto"
        if "autoincrement" in kwargs:
            autoincrement = _eval_literal(kwargs["autoincrement"], env, where=where)

        server_default_sql: str | None = None
        if "server_default" in kwargs:
            raw_sd = _resolve_var(kwargs["server_default"], env)
            if not (isinstance(raw_sd, ast.Constant) and raw_sd.value is None):
                server_default_sql = self._translate_server_default(raw_sd, env)

        inline_fk_clauses: list[str] = []
        identity_clause: str | None = None
        for extra in call.args[2:]:
            extra_node = _resolve_var(extra, env)
            extra_where = self._where(extra_node)
            tail = _call_tail(extra_node)
            if tail == "ForeignKey" and isinstance(extra_node, ast.Call):
                if not extra_node.args:
                    raise AlembicSchemaError(f"{extra_where}: ForeignKey requires a target column")
                ref = _eval_str(extra_node.args[0], env, where=extra_where)
                ref_table, ref_col = _format_fk_ref(ref, where=extra_where)
                fk_kw = _kw_map(extra_node, where=extra_where)
                _check_allowed_kwargs(fk_kw, {"ondelete", "onupdate", "name"}, "ForeignKey", where=extra_where)
                fk_name = (
                    _eval_str(fk_kw["name"], env, where=extra_where)
                    if "name" in fk_kw
                    and not (isinstance(fk_kw["name"], ast.Constant) and fk_kw["name"].value is None)
                    else None
                )
                actions = _format_fk_actions(fk_kw, env, where=extra_where)
                prefix = f"CONSTRAINT {_quote_ident(fk_name, where=extra_where)} " if fk_name else ""
                inline_fk_clauses.append(f"{prefix}REFERENCES {ref_table} ({ref_col}){actions}")
            elif tail == "Identity" and isinstance(extra_node, ast.Call):
                id_kw = _kw_map(extra_node, where=extra_where)
                _check_allowed_kwargs(id_kw, {"always"}, "Identity", where=extra_where)
                always = (
                    _eval_bool(id_kw["always"], env, "Identity always", where=extra_where)
                    if "always" in id_kw
                    else False
                )
                identity_clause = (
                    "GENERATED ALWAYS AS IDENTITY" if always else "GENERATED BY DEFAULT AS IDENTITY"
                )
            else:
                raise AlembicSchemaError(f"{extra_where}: unsupported Column positional argument {tail!r}")

        is_lone_pk = len(table_pk_cols) == 1 and col_name in table_pk_cols
        has_fk = bool(inline_fk_clauses) or col_name in table_fk_cols
        if (
            is_lone_pk
            and col_type in _SERIAL_TYPES
            and server_default_sql is None
            and identity_clause is None
            and autoincrement is not False
            and not has_fk
        ):
            col_type = _SERIAL_TYPES[col_type]

        parts = [_quote_ident(col_name, where=where), col_type]
        if identity_clause is not None:
            parts.append(identity_clause)
        if server_default_sql is not None:
            parts.append(f"DEFAULT {server_default_sql}")
        if nullable is False or primary_key or col_name in table_pk_cols:
            parts.append("NOT NULL")
        # SQLAlchemy renders Column(index=True, unique=True) as one UNIQUE index rather than UNIQUE + plain index.
        if unique and not has_index:
            parts.append("UNIQUE")
        parts.extend(inline_fk_clauses)
        return col_name, " ".join(parts), has_index, unique

    def _translate_create_table(self, call: ast.Call, env: dict[str, ast.AST]) -> None:
        where = self._where(call)
        if not call.args:
            raise AlembicSchemaError(f"{where}: create_table requires a table name")
        table_name = _eval_str(call.args[0], env, where=where)
        kwargs = _kw_map(call, where=where)
        _check_allowed_kwargs(kwargs, {"if_not_exists", "schema", "comment", "info"}, "create_table", where=where)
        if "schema" in kwargs:
            _check_schema(_eval_literal(kwargs["schema"], env, where=where), where=where)
        if_not_exists = (
            _eval_bool(kwargs["if_not_exists"], env, "create_table if_not_exists", where=where)
            if "if_not_exists" in kwargs
            else False
        )

        items = [_resolve_var(arg, env) for arg in call.args[1:]]
        column_calls: list[ast.Call] = []
        constraint_calls: list[ast.Call] = []
        index_calls: list[ast.Call] = []

        table_pk_cols: list[str] = []
        table_fk_cols: set[str] = set()
        has_explicit_pk_constraint = False

        for item in items:
            item_where = self._where(item)
            tail = _call_tail(item)
            if not isinstance(item, ast.Call) or not tail:
                raise AlembicSchemaError(f"{item_where}: unsupported create_table item")
            if tail == "Column":
                column_calls.append(item)
                col_kw = _kw_map(item, where=item_where)
                if "primary_key" in col_kw and _eval_literal(col_kw["primary_key"], env, where=item_where) is True:
                    if item.args:
                        table_pk_cols.append(_eval_str(item.args[0], env, where=item_where))
            elif tail in {"PrimaryKeyConstraint", "UniqueConstraint", "ForeignKeyConstraint", "CheckConstraint"}:
                constraint_calls.append(item)
                if tail == "PrimaryKeyConstraint":
                    has_explicit_pk_constraint = True
                    for arg in item.args:
                        table_pk_cols.append(_eval_str(arg, env, where=item_where))
                elif tail == "ForeignKeyConstraint" and item.args:
                    table_fk_cols.update(_eval_str_list(item.args[0], env, where=item_where))
            elif tail == "Index":
                index_calls.append(item)
            else:
                raise AlembicSchemaError(f"{item_where}: unsupported create_table item {tail!r}")

        pk_set = set(table_pk_cols)
        table_defs: list[str] = []
        post_indexes: list[str] = []
        quoted_table = _quote_ident(table_name, where=where)

        for col_call in column_calls:
            col_name, col_sql, has_index, unique_index = self._parse_column(
                col_call,
                env,
                table_pk_cols=pk_set,
                table_fk_cols=table_fk_cols,
                allow_primary_key=True,
            )
            table_defs.append(col_sql)
            if has_index:
                idx_name = _quote_ident(f"ix_{table_name}_{col_name}", where=self._where(col_call))
                col_ident = _quote_ident(col_name, where=self._where(col_call))
                uniq_kw = "UNIQUE " if unique_index else ""
                post_indexes.append(f"CREATE {uniq_kw}INDEX {idx_name} ON {quoted_table} ({col_ident});")

        if table_pk_cols and not has_explicit_pk_constraint:
            pk_sql = ", ".join(_quote_ident(col, where=where) for col in dict.fromkeys(table_pk_cols))
            table_defs.append(f"PRIMARY KEY ({pk_sql})")

        for con_call in constraint_calls:
            con_where = self._where(con_call)
            tail = _call_tail(con_call)
            con_kw = _kw_map(con_call, where=con_where)
            if tail == "ForeignKeyConstraint":
                _check_allowed_kwargs(con_kw, {"name", "ondelete", "onupdate"}, tail, where=con_where)
            else:
                _check_allowed_kwargs(con_kw, {"name"}, tail or "constraint", where=con_where)
            con_name = (
                _eval_str(con_kw["name"], env, where=con_where)
                if "name" in con_kw and not (isinstance(con_kw["name"], ast.Constant) and con_kw["name"].value is None)
                else None
            )
            prefix = f"CONSTRAINT {_quote_ident(con_name, where=con_where)} " if con_name else ""
            if tail == "PrimaryKeyConstraint":
                cols = [_quote_ident(_eval_str(a, env, where=con_where), where=con_where) for a in con_call.args]
                if not cols:
                    raise AlembicSchemaError(f"{con_where}: PrimaryKeyConstraint requires columns")
                table_defs.append(f"{prefix}PRIMARY KEY ({', '.join(cols)})")
            elif tail == "UniqueConstraint":
                cols = [_quote_ident(_eval_str(a, env, where=con_where), where=con_where) for a in con_call.args]
                if not cols:
                    raise AlembicSchemaError(f"{con_where}: UniqueConstraint requires columns")
                table_defs.append(f"{prefix}UNIQUE ({', '.join(cols)})")
            elif tail == "ForeignKeyConstraint":
                if len(con_call.args) < 2:
                    raise AlembicSchemaError(f"{con_where}: ForeignKeyConstraint requires local and remote columns")
                local_cols = _eval_str_list(con_call.args[0], env, where=con_where)
                remote_refs = _eval_str_list(con_call.args[1], env, where=con_where)
                if not local_cols or len(local_cols) != len(remote_refs):
                    raise AlembicSchemaError(f"{con_where}: mismatched ForeignKeyConstraint columns")
                parsed_refs = [_format_fk_ref(ref, where=con_where) for ref in remote_refs]
                ref_tables = {tbl for tbl, _ in parsed_refs}
                if len(ref_tables) != 1:
                    raise AlembicSchemaError(f"{con_where}: ForeignKeyConstraint must reference one table")
                ref_table = next(iter(ref_tables))
                lcols_sql = ", ".join(_quote_ident(c, where=con_where) for c in local_cols)
                rcols_sql = ", ".join(col for _, col in parsed_refs)
                actions = _format_fk_actions(con_kw, env, where=con_where)
                table_defs.append(
                    f"{prefix}FOREIGN KEY ({lcols_sql}) REFERENCES {ref_table} ({rcols_sql}){actions}"
                )
            elif tail == "CheckConstraint":
                if not con_call.args:
                    raise AlembicSchemaError(f"{con_where}: CheckConstraint requires SQL text")
                expr_sql = _sql_fragment(
                    _eval_str(con_call.args[0], env, where=con_where),
                    "CheckConstraint",
                    where=con_where,
                )
                self._mark_unguarded_raw_sql()
                table_defs.append(f"{prefix}CHECK ({expr_sql})")

        for idx_call in index_calls:
            idx_where = self._where(idx_call)
            if len(idx_call.args) < 2:
                raise AlembicSchemaError(f"{idx_where}: Index requires a name and columns")
            idx_name = _eval_str(idx_call.args[0], env, where=idx_where)
            idx_cols = [_eval_str(arg, env, where=idx_where) for arg in idx_call.args[1:]]
            idx_kw = _kw_map(idx_call, where=idx_where)
            post_indexes.append(
                self._format_index_sql(
                    idx_name=idx_name,
                    table_name=table_name,
                    cols=idx_cols,
                    kwargs=idx_kw,
                    env=env,
                    allowed_base={"unique"},
                    label="Index",
                    where=idx_where,
                )
            )

        ine_sql = "IF NOT EXISTS " if if_not_exists else ""
        body = ",\n    ".join(table_defs)
        self.statements.append(f"CREATE TABLE {ine_sql}{quoted_table} (\n    {body}\n);")
        self.statements.extend(post_indexes)

    def _format_index_sql(
        self,
        *,
        idx_name: str,
        table_name: str,
        cols: list[str],
        kwargs: dict[str, ast.AST],
        env: dict[str, ast.AST],
        allowed_base: set[str] | frozenset[str],
        label: str,
        where: str,
    ) -> str:
        _check_allowed_kwargs(
            kwargs,
            set(allowed_base) | _INDEX_PG_KWARGS | _INDEX_IGNORED_DIALECT_KWARGS,
            label,
            where=where,
        )
        unique = (
            _eval_bool(kwargs["unique"], env, f"{label} unique", where=where)
            if "unique" in kwargs
            else False
        )
        ine = (
            _eval_bool(kwargs["if_not_exists"], env, f"{label} if_not_exists", where=where)
            if "if_not_exists" in kwargs
            else False
        )
        if "postgresql_concurrently" in kwargs:
            # Schema DDL runs inside a transaction where CONCURRENTLY is invalid; validate bool only.
            _eval_bool(
                kwargs["postgresql_concurrently"],
                env,
                f"{label} postgresql_concurrently",
                where=where,
            )

        using_sql = ""
        if "postgresql_using" in kwargs:
            using_node = _resolve_var(kwargs["postgresql_using"], env)
            if not (isinstance(using_node, ast.Constant) and using_node.value is None):
                using = _eval_str(using_node, env, where=where)
                if not _INDEX_USING_RE.fullmatch(using):
                    raise AlembicSchemaError(
                        f"{where}: invalid {label} postgresql_using method {using!r}"
                    )
                using_sql = f" USING {using.lower()}"

        include_sql = ""
        if "postgresql_include" in kwargs:
            inc_node = _resolve_var(kwargs["postgresql_include"], env)
            if not (isinstance(inc_node, ast.Constant) and inc_node.value is None):
                inc_cols = _eval_str_list(inc_node, env, where=where)
                if inc_cols:
                    quoted_inc = ", ".join(_quote_ident(c, where=where) for c in inc_cols)
                    include_sql = f" INCLUDE ({quoted_inc})"

        where_sql = ""
        if "postgresql_where" in kwargs:
            w_node = _resolve_var(kwargs["postgresql_where"], env)
            if not (isinstance(w_node, ast.Constant) and w_node.value is None):
                w_target = (
                    w_node.args[0]
                    if (
                        isinstance(w_node, ast.Call)
                        and _call_tail(w_node) == "text"
                        and len(w_node.args) == 1
                        and not w_node.keywords
                    )
                    else w_node
                )
                try:
                    w_expr = _eval_str(w_target, env, where=where)
                except AlembicSchemaError as exc:
                    raise AlembicSchemaError(
                        f"{where}: {label} postgresql_where only supports sa.text(...) or a string literal"
                    ) from exc
                w_expr = _sql_fragment(w_expr, f"{label} postgresql_where", where=where).strip()
                if not w_expr:
                    raise AlembicSchemaError(f"{where}: empty {label} postgresql_where")
                where_sql = f" WHERE ({w_expr})"

        uniq_sql = "UNIQUE " if unique else ""
        ine_sql = "IF NOT EXISTS " if ine else ""
        cols_sql = ", ".join(_quote_ident(col, where=where) for col in cols)
        return (
            f"CREATE {uniq_sql}INDEX {ine_sql}{_quote_ident(idx_name, where=where)} "
            f"ON {_quote_ident(table_name, where=where)}{using_sql} ({cols_sql}){include_sql}{where_sql};"
        )

    def _translate_op(
        self, op_name: str, call: ast.Call, env: dict[str, ast.AST], *, batch_table: str | None = None
    ) -> None:
        where = self._where(call)
        kwargs = _kw_map(call, where=where)
        if "schema" in kwargs:
            _check_schema(_eval_literal(kwargs["schema"], env, where=where), where=where)

        if op_name == "create_table" and batch_table is None:
            self._translate_create_table(call, env)
            return

        if op_name == "drop_table" and batch_table is None:
            _check_allowed_kwargs(kwargs, {"if_exists", "schema"}, "drop_table", where=where)
            if not call.args:
                raise AlembicSchemaError(f"{where}: drop_table requires a table name")
            table = _eval_str(call.args[0], env, where=where)
            if_exists = (
                _eval_bool(kwargs["if_exists"], env, "drop_table if_exists", where=where)
                if "if_exists" in kwargs
                else False
            )
            ie_sql = "IF EXISTS " if if_exists else ""
            self.statements.append(f"DROP TABLE {ie_sql}{_quote_ident(table, where=where)};")
            return

        if op_name == "rename_table" and batch_table is None:
            _check_allowed_kwargs(kwargs, {"schema"}, "rename_table", where=where)
            if len(call.args) < 2:
                raise AlembicSchemaError(f"{where}: rename_table requires old and new names")
            old = _eval_str(call.args[0], env, where=where)
            new = _eval_str(call.args[1], env, where=where)
            self.statements.append(
                f"ALTER TABLE {_quote_ident(old, where=where)} RENAME TO {_quote_ident(new, where=where)};"
            )
            return

        if op_name == "add_column":
            _check_allowed_kwargs(kwargs, {"schema", "if_not_exists"}, "add_column", where=where)
            if batch_table is not None:
                if not call.args:
                    raise AlembicSchemaError(f"{where}: batch add_column requires a Column")
                table_name = batch_table
                col_node = _resolve_var(call.args[0], env)
            else:
                if len(call.args) < 2:
                    raise AlembicSchemaError(f"{where}: add_column requires table and Column")
                table_name = _eval_str(call.args[0], env, where=where)
                col_node = _resolve_var(call.args[1], env)
            if not isinstance(col_node, ast.Call) or _call_tail(col_node) != "Column":
                raise AlembicSchemaError(f"{where}: add_column expects sa.Column(...)")
            if_not_exists = (
                _eval_bool(kwargs["if_not_exists"], env, "add_column if_not_exists", where=where)
                if "if_not_exists" in kwargs
                else False
            )
            col_name, col_sql, has_index, unique_index = self._parse_column(
                col_node,
                env,
                table_pk_cols=set(),
                table_fk_cols=set(),
                allow_primary_key=False,
            )
            quoted_table = _quote_ident(table_name, where=where)
            ine_sql = "IF NOT EXISTS " if if_not_exists else ""
            self.statements.append(f"ALTER TABLE {quoted_table} ADD COLUMN {ine_sql}{col_sql};")
            if has_index:
                idx_name = _quote_ident(f"ix_{table_name}_{col_name}", where=where)
                uniq_kw = "UNIQUE " if unique_index else ""
                self.statements.append(
                    f"CREATE {uniq_kw}INDEX {idx_name} ON {quoted_table} ({_quote_ident(col_name, where=where)});"
                )
            return

        if op_name == "drop_column":
            _check_allowed_kwargs(kwargs, {"schema", "if_exists"}, "drop_column", where=where)
            if batch_table is not None:
                if not call.args:
                    raise AlembicSchemaError(f"{where}: batch drop_column requires column name")
                table_name = batch_table
                col_name = _eval_str(call.args[0], env, where=where)
            else:
                if len(call.args) < 2:
                    raise AlembicSchemaError(f"{where}: drop_column requires table and column name")
                table_name = _eval_str(call.args[0], env, where=where)
                col_name = _eval_str(call.args[1], env, where=where)
            if_exists = (
                _eval_bool(kwargs["if_exists"], env, "drop_column if_exists", where=where)
                if "if_exists" in kwargs
                else False
            )
            ie_sql = "IF EXISTS " if if_exists else ""
            self.statements.append(
                f"ALTER TABLE {_quote_ident(table_name, where=where)} DROP COLUMN {ie_sql}{_quote_ident(col_name, where=where)};"
            )
            return

        if op_name == "alter_column":
            if batch_table is not None:
                if not call.args:
                    raise AlembicSchemaError(f"{where}: batch alter_column requires column name")
                table_name = batch_table
                col_name = _eval_str(call.args[0], env, where=where)
            else:
                if len(call.args) < 2:
                    raise AlembicSchemaError(f"{where}: alter_column requires table and column name")
                table_name = _eval_str(call.args[0], env, where=where)
                col_name = _eval_str(call.args[1], env, where=where)
            allowed = {
                "nullable",
                "type_",
                "server_default",
                "new_column_name",
                "postgresql_using",
                "schema",
                "comment",
            }
            unknown = sorted(k for k in kwargs if k not in allowed and not k.startswith("existing_"))
            if unknown:
                raise AlembicSchemaError(f"{where}: unsupported alter_column keyword(s): {', '.join(unknown)}")
            quoted_table = _quote_ident(table_name, where=where)
            quoted_col = _quote_ident(col_name, where=where)
            if "type_" in kwargs:
                new_type = self._translate_type(kwargs["type_"], env)
                using_sql = ""
                if "postgresql_using" in kwargs:
                    using = _sql_fragment(
                        _eval_str(kwargs["postgresql_using"], env, where=where),
                        "postgresql_using",
                        where=where,
                    )
                    using_sql = f" USING {using}"
                self.statements.append(
                    f"ALTER TABLE {quoted_table} ALTER COLUMN {quoted_col} TYPE {new_type}{using_sql};"
                )
            if "nullable" in kwargs:
                nullable = _eval_bool(kwargs["nullable"], env, "alter_column nullable", where=where)
                action = "DROP NOT NULL" if nullable else "SET NOT NULL"
                self.statements.append(f"ALTER TABLE {quoted_table} ALTER COLUMN {quoted_col} {action};")
            if "server_default" in kwargs:
                sd_node = _resolve_var(kwargs["server_default"], env)
                # In Alembic, server_default=False means "no change"; only None drops the default.
                if isinstance(sd_node, ast.Constant) and sd_node.value is False:
                    pass
                elif isinstance(sd_node, ast.Constant) and sd_node.value is None:
                    self.statements.append(
                        f"ALTER TABLE {quoted_table} ALTER COLUMN {quoted_col} DROP DEFAULT;"
                    )
                else:
                    sd_sql = self._translate_server_default(sd_node, env)
                    self.statements.append(
                        f"ALTER TABLE {quoted_table} ALTER COLUMN {quoted_col} SET DEFAULT {sd_sql};"
                    )
            if "new_column_name" in kwargs:
                new_name = _eval_str(kwargs["new_column_name"], env, where=where)
                self.statements.append(
                    f"ALTER TABLE {quoted_table} RENAME COLUMN {quoted_col} TO {_quote_ident(new_name, where=where)};"
                )
            return

        if op_name == "create_index":
            if batch_table is not None:
                if len(call.args) < 2:
                    raise AlembicSchemaError(f"{where}: batch create_index requires name and columns")
                idx_name = _eval_str(call.args[0], env, where=where)
                table_name = batch_table
                cols = _eval_str_list(call.args[1], env, where=where)
            else:
                if len(call.args) < 3:
                    raise AlembicSchemaError(f"{where}: create_index requires name, table, and columns")
                idx_name = _eval_str(call.args[0], env, where=where)
                table_name = _eval_str(call.args[1], env, where=where)
                cols = _eval_str_list(call.args[2], env, where=where)
            self.statements.append(
                self._format_index_sql(
                    idx_name=idx_name,
                    table_name=table_name,
                    cols=cols,
                    kwargs=kwargs,
                    env=env,
                    allowed_base={"unique", "if_not_exists", "schema"},
                    label="create_index",
                    where=where,
                )
            )
            return

        if op_name == "drop_index":
            _check_allowed_kwargs(kwargs, {"table_name", "if_exists", "schema"}, "drop_index", where=where)
            if not call.args:
                raise AlembicSchemaError(f"{where}: drop_index requires an index name")
            idx_name = _eval_str(call.args[0], env, where=where)
            ie = (
                _eval_bool(kwargs["if_exists"], env, "drop_index if_exists", where=where)
                if "if_exists" in kwargs
                else False
            )
            ie_sql = "IF EXISTS " if ie else ""
            self.statements.append(f"DROP INDEX {ie_sql}{_quote_ident(idx_name, where=where)};")
            return

        if op_name == "create_unique_constraint":
            _check_allowed_kwargs(kwargs, {"schema"}, "create_unique_constraint", where=where)
            if batch_table is not None:
                if len(call.args) < 2:
                    raise AlembicSchemaError(f"{where}: batch create_unique_constraint requires name and columns")
                cname = _eval_literal(call.args[0], env, where=where)
                table_name = batch_table
                cols = _eval_str_list(call.args[1], env, where=where)
            else:
                if len(call.args) < 3:
                    raise AlembicSchemaError(f"{where}: create_unique_constraint requires name, table, columns")
                cname = _eval_literal(call.args[0], env, where=where)
                table_name = _eval_str(call.args[1], env, where=where)
                cols = _eval_str_list(call.args[2], env, where=where)
            prefix = f"CONSTRAINT {_quote_ident(cname, where=where)} " if isinstance(cname, str) and cname else ""
            cols_sql = ", ".join(_quote_ident(c, where=where) for c in cols)
            self.statements.append(
                f"ALTER TABLE {_quote_ident(table_name, where=where)} ADD {prefix}UNIQUE ({cols_sql});"
            )
            return

        if op_name == "create_primary_key":
            _check_allowed_kwargs(kwargs, {"schema"}, "create_primary_key", where=where)
            if batch_table is not None:
                if len(call.args) < 2:
                    raise AlembicSchemaError(f"{where}: batch create_primary_key requires name and columns")
                cname = _eval_literal(call.args[0], env, where=where)
                table_name = batch_table
                cols = _eval_str_list(call.args[1], env, where=where)
            else:
                if len(call.args) < 3:
                    raise AlembicSchemaError(f"{where}: create_primary_key requires name, table, columns")
                cname = _eval_literal(call.args[0], env, where=where)
                table_name = _eval_str(call.args[1], env, where=where)
                cols = _eval_str_list(call.args[2], env, where=where)
            prefix = f"CONSTRAINT {_quote_ident(cname, where=where)} " if isinstance(cname, str) and cname else ""
            cols_sql = ", ".join(_quote_ident(c, where=where) for c in cols)
            self.statements.append(
                f"ALTER TABLE {_quote_ident(table_name, where=where)} ADD {prefix}PRIMARY KEY ({cols_sql});"
            )
            return

        if op_name == "create_foreign_key":
            _check_allowed_kwargs(
                kwargs,
                {"source_schema", "referent_schema", "ondelete", "onupdate"},
                "create_foreign_key",
                where=where,
            )
            if batch_table is not None:
                if len(call.args) < 4:
                    raise AlembicSchemaError(
                        f"{where}: batch create_foreign_key requires name, referent, local_cols, remote_cols"
                    )
                cname = _eval_literal(call.args[0], env, where=where)
                src_table = batch_table
                ref_table = _eval_str(call.args[1], env, where=where)
                lcols = _eval_str_list(call.args[2], env, where=where)
                rcols = _eval_str_list(call.args[3], env, where=where)
            else:
                if len(call.args) < 5:
                    raise AlembicSchemaError(
                        f"{where}: create_foreign_key requires name, source, referent, local_cols, remote_cols"
                    )
                cname = _eval_literal(call.args[0], env, where=where)
                src_table = _eval_str(call.args[1], env, where=where)
                ref_table = _eval_str(call.args[2], env, where=where)
                lcols = _eval_str_list(call.args[3], env, where=where)
                rcols = _eval_str_list(call.args[4], env, where=where)
            if "referent_schema" in kwargs:
                _check_schema(_eval_literal(kwargs["referent_schema"], env, where=where), where=where)
            if "source_schema" in kwargs:
                _check_schema(_eval_literal(kwargs["source_schema"], env, where=where), where=where)
            prefix = f"CONSTRAINT {_quote_ident(cname, where=where)} " if isinstance(cname, str) and cname else ""
            lcols_sql = ", ".join(_quote_ident(c, where=where) for c in lcols)
            rcols_sql = ", ".join(_quote_ident(c, where=where) for c in rcols)
            actions = _format_fk_actions(kwargs, env, where=where)
            self.statements.append(
                f"ALTER TABLE {_quote_ident(src_table, where=where)} ADD {prefix}"
                f"FOREIGN KEY ({lcols_sql}) REFERENCES {_quote_ident(ref_table, where=where)} ({rcols_sql}){actions};"
            )
            return

        if op_name == "create_check_constraint":
            _check_allowed_kwargs(kwargs, {"schema"}, "create_check_constraint", where=where)
            if batch_table is not None:
                if len(call.args) < 2:
                    raise AlembicSchemaError(f"{where}: batch create_check_constraint requires name and condition")
                cname = _eval_literal(call.args[0], env, where=where)
                table_name = batch_table
                cond = _eval_str(call.args[1], env, where=where)
            else:
                if len(call.args) < 3:
                    raise AlembicSchemaError(f"{where}: create_check_constraint requires name, table, condition")
                cname = _eval_literal(call.args[0], env, where=where)
                table_name = _eval_str(call.args[1], env, where=where)
                cond = _eval_str(call.args[2], env, where=where)
            cond = _sql_fragment(cond, "check constraint", where=where)
            self._mark_unguarded_raw_sql()
            prefix = f"CONSTRAINT {_quote_ident(cname, where=where)} " if isinstance(cname, str) and cname else ""
            self.statements.append(
                f"ALTER TABLE {_quote_ident(table_name, where=where)} ADD {prefix}CHECK ({cond});"
            )
            return

        if op_name == "drop_constraint":
            _check_allowed_kwargs(kwargs, {"type_", "schema", "if_exists"}, "drop_constraint", where=where)
            if batch_table is not None:
                if not call.args:
                    raise AlembicSchemaError(f"{where}: batch drop_constraint requires constraint name")
                cname = _eval_str(call.args[0], env, where=where)
                table_name = batch_table
            else:
                if len(call.args) < 2:
                    raise AlembicSchemaError(f"{where}: drop_constraint requires constraint name and table")
                cname = _eval_str(call.args[0], env, where=where)
                table_name = _eval_str(call.args[1], env, where=where)
            ie = (
                _eval_bool(kwargs["if_exists"], env, "drop_constraint if_exists", where=where)
                if "if_exists" in kwargs
                else False
            )
            ie_sql = "IF EXISTS " if ie else ""
            self.statements.append(
                f"ALTER TABLE {_quote_ident(table_name, where=where)} DROP CONSTRAINT {ie_sql}{_quote_ident(cname, where=where)};"
            )
            return

        if op_name == "execute" and batch_table is None:
            self._translate_execute(call, env, where=where, label="op.execute")
            return

        if op_name == "bulk_insert" and batch_table is None:
            return

        raise AlembicSchemaError(f"{where}: unsupported Alembic operation op.{op_name}")

    def _translate_execute(
        self, call: ast.Call, env: dict[str, ast.AST], *, where: str, label: str
    ) -> None:
        if not call.args or (label == "op.execute" and (len(call.args) != 1 or call.keywords)):
            raise AlembicSchemaError(f"{where}: {label} requires a single SQL literal argument")
        if label != "op.execute" and len(call.args) > 2:
            raise AlembicSchemaError(f"{where}: {label} supports at most SQL and bind parameters")
        arg = _resolve_var(call.args[0], env)
        if isinstance(arg, ast.Call) and _call_tail(arg) == "text" and len(arg.args) == 1 and not arg.keywords:
            sql_text = _eval_str(arg.args[0], env, where=where)
        else:
            sql_text = _eval_str(arg, env, where=where)
        ddl = [stmt.strip() for stmt in documented_ddl_statements(sql_text)]
        if ddl and (len(call.args) > 1 or call.keywords):
            raise AlembicSchemaError(f"{where}: {label} DDL with extra arguments is not supported")
        if ddl:
            self._mark_unguarded_raw_sql()
        self.statements.extend(ddl)

    def _is_op_get_bind(self, node: ast.AST, env: dict[str, ast.AST]) -> bool:
        target = _resolve_var(node, env)
        return (
            isinstance(target, ast.Call)
            and isinstance(target.func, ast.Attribute)
            and target.func.attr == "get_bind"
            and isinstance(target.func.value, ast.Name)
            and target.func.value.id == "op"
            and not target.args
            and not target.keywords
        )

    def _is_op_get_bind_or_context(self, node: ast.AST, env: dict[str, ast.AST]) -> bool:
        target = _resolve_var(node, env)
        return (
            isinstance(target, ast.Call)
            and isinstance(target.func, ast.Attribute)
            and target.func.attr in {"get_bind", "get_context"}
            and isinstance(target.func.value, ast.Name)
            and target.func.value.id == "op"
            and not target.args
            and not target.keywords
        )

    def _is_dialect_name_expr(self, node: ast.AST, env: dict[str, ast.AST]) -> bool:
        cur = _resolve_var(node, env)
        if not (isinstance(cur, ast.Attribute) and cur.attr == "name"):
            return False
        dialect_node = _resolve_var(cur.value, env)
        if not (isinstance(dialect_node, ast.Attribute) and dialect_node.attr == "dialect"):
            return False
        return self._is_op_get_bind_or_context(dialect_node.value, env)

    def _static_dialect_branch(self, test: ast.AST, env: dict[str, ast.AST]) -> tuple[bool, bool] | None:
        """Return ``(take_body, excludes_sqlite)`` for a static dialect check, or ``None``."""
        resolved = _resolve_var(test, env)
        if not (
            isinstance(resolved, ast.Compare)
            and len(resolved.ops) == 1
            and len(resolved.comparators) == 1
        ):
            return None
        op = resolved.ops[0]
        left = resolved.left
        right = resolved.comparators[0]
        where = self._where(resolved)

        if isinstance(op, (ast.Eq, ast.NotEq)):
            if self._is_dialect_name_expr(left, env):
                other = right
            elif self._is_dialect_name_expr(right, env):
                other = left
            else:
                return None
            try:
                dialect_val = _eval_str(other, env, where=where)
            except AlembicSchemaError:
                return None
            is_pg = dialect_val == "postgresql"
            take_body = is_pg if isinstance(op, ast.Eq) else not is_pg
            excludes_sqlite = dialect_val in {"postgresql", "sqlite"}
            return take_body, excludes_sqlite

        if isinstance(op, (ast.In, ast.NotIn)):
            if not self._is_dialect_name_expr(left, env):
                return None
            container = _resolve_var(right, env)
            if not isinstance(container, (ast.List, ast.Tuple, ast.Set)):
                return None
            items: list[str] = []
            for elt in container.elts:
                try:
                    items.append(_eval_str(elt, env, where=where))
                except AlembicSchemaError:
                    return None
            is_pg = "postgresql" in items
            take_body = is_pg if isinstance(op, ast.In) else not is_pg
            sqlite_in_body = ("sqlite" in items) if isinstance(op, ast.In) else ("sqlite" not in items)
            excludes_sqlite = (not sqlite_in_body) if take_body else sqlite_in_body
            return take_body, excludes_sqlite

        return None

    def _translate_stmt(
        self,
        stmt: ast.stmt,
        env: dict[str, ast.AST],
        *,
        batch_alias: str | None = None,
        batch_table: str | None = None,
    ) -> None:
        where = self._where(stmt)
        if isinstance(stmt, ast.Pass):
            return
        if isinstance(stmt, ast.Expr):
            if isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str):
                return
            if isinstance(stmt.value, ast.Call):
                call = stmt.value
                # <enum>.create(op.get_bind(), ...)
                if (
                    batch_alias is None
                    and isinstance(call.func, ast.Attribute)
                    and call.func.attr == "create"
                    and call.args
                    and self._is_op_get_bind(call.args[0], env)
                ):
                    target = _resolve_var(call.func.value, env)
                    if isinstance(target, ast.Call) and _call_tail(target) in {"Enum", "ENUM"}:
                        enum_name, values, native_enum, _ = self._parse_enum_call(target, env)
                        if native_enum:
                            self._emit_enum(enum_name, values, create_type=True, where=where)
                        return
                # op.get_bind().execute(<sql literal or sa.text(literal)>)
                if (
                    batch_alias is None
                    and isinstance(call.func, ast.Attribute)
                    and call.func.attr == "execute"
                    and self._is_op_get_bind(call.func.value, env)
                ):
                    self._translate_execute(call, env, where=where, label="op.get_bind().execute")
                    return
                target_obj = batch_alias or "op"
                if (
                    isinstance(call.func, ast.Attribute)
                    and isinstance(call.func.value, ast.Name)
                    and call.func.value.id == target_obj
                ):
                    self._translate_op(call.func.attr, call, env, batch_table=batch_table)
                    return
            raise AlembicSchemaError(f"{where}: unsupported expression in upgrade()")

        if isinstance(stmt, ast.Assign):
            if len(stmt.targets) != 1 or not isinstance(stmt.targets[0], ast.Name):
                raise AlembicSchemaError(f"{where}: only simple name assignments are supported in upgrade()")
            env[stmt.targets[0].id] = _snapshot_expr(stmt.value, env)
            return

        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
            env[stmt.target.id] = _snapshot_expr(stmt.value, env)
            return

        if isinstance(stmt, ast.If):
            dialect_branch = self._static_dialect_branch(stmt.test, env)
            if dialect_branch is not None:
                take_body, excludes_sqlite = dialect_branch
                branch = stmt.body if take_body else stmt.orelse
                if excludes_sqlite:
                    self._non_sqlite_dialect_depth += 1
                try:
                    for inner in branch:
                        self._translate_stmt(
                            inner, env, batch_alias=batch_alias, batch_table=batch_table
                        )
                finally:
                    if excludes_sqlite:
                        self._non_sqlite_dialect_depth -= 1
                return

        if (
            isinstance(stmt, ast.For)
            and isinstance(stmt.target, ast.Name)
            and not stmt.orelse
        ):
            iter_node = _resolve_var(stmt.iter, env)
            if isinstance(iter_node, (ast.List, ast.Tuple)):
                elts: list[ast.Constant] = []
                valid = True
                for elt in iter_node.elts:
                    try:
                        val = _eval_literal(elt, env, where=where)
                    except AlembicSchemaError:
                        valid = False
                        break
                    if isinstance(val, bool) or not isinstance(val, (str, int)):
                        valid = False
                        break
                    elts.append(ast.Constant(value=val))
                if valid:
                    for const_elt in elts:
                        self._loop_steps += 1
                        if self._loop_steps > _MAX_LOOP_STEPS_PER_REVISION:
                            raise AlembicSchemaError(
                                f"{where}: migration exceeds loop iteration limit ({_MAX_LOOP_STEPS_PER_REVISION})"
                            )
                        env[stmt.target.id] = const_elt
                        for inner in stmt.body:
                            self._translate_stmt(
                                inner, env, batch_alias=batch_alias, batch_table=batch_table
                            )
                    return

        if isinstance(stmt, ast.With) and batch_alias is None and len(stmt.items) == 1:
            item = stmt.items[0]
            ctx = item.context_expr
            if (
                isinstance(ctx, ast.Call)
                and isinstance(ctx.func, ast.Attribute)
                and isinstance(ctx.func.value, ast.Name)
                and ctx.func.value.id == "op"
                and ctx.func.attr == "batch_alter_table"
                and ctx.args
                and isinstance(item.optional_vars, ast.Name)
            ):
                ctx_kw = _kw_map(ctx, where=where)
                _check_allowed_kwargs(ctx_kw, {"schema"}, "batch_alter_table", where=where)
                if "schema" in ctx_kw:
                    _check_schema(_eval_literal(ctx_kw["schema"], env, where=where), where=where)
                table_name = _eval_str(ctx.args[0], env, where=where)
                alias = item.optional_vars.id
                for inner in stmt.body:
                    self._translate_stmt(inner, env, batch_alias=alias, batch_table=table_name)
                return

        raise AlembicSchemaError(f"{where}: unsupported statement {type(stmt).__name__} in upgrade()")

    def translate(self, tree: ast.Module) -> str:
        upgrade: ast.FunctionDef | None = None
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and node.name == "upgrade":
                upgrade = node
        if upgrade is None:
            raise AlembicSchemaError(f"{self.relpath}:1: missing upgrade() function")
        env: dict[str, ast.AST] = {}
        for stmt in upgrade.body:
            self._translate_stmt(stmt, env)
        return "\n".join(self.statements) + ("\n" if self.statements else "")


@dataclass(frozen=True)
class AlembicRevisionDDL:
    """Translated PostgreSQL DDL for a single Alembic revision."""

    relative_path: str
    sql: str
    has_unguarded_raw_sql: bool = False


def alembic_revision_ddl(versions: Path, *, root: Path) -> list[AlembicRevisionDDL]:
    """Return translated revisions with verbatim raw-SQL metadata, base revision first.

    Reads the migrations as syntax trees; never imports or runs them. Returns ``[]`` if
    ``versions`` holds no revision files.
    """
    resolved_root = root.resolve()
    if not versions.is_dir() or versions.is_symlink():
        return []
    resolved_versions = versions.resolve()
    if not resolved_versions.is_relative_to(resolved_root):
        return []

    py_files = sorted(versions.glob("*.py"))
    if len(py_files) > _MAX_REVISION_FILES:
        raise AlembicSchemaError(
            f"{resolved_versions.relative_to(resolved_root).as_posix()}: "
            f"too many migration files (>{_MAX_REVISION_FILES})"
        )

    revisions: list[_Revision] = []
    for path in py_files:
        if path.name == "__init__.py" or path.is_symlink():
            continue
        resolved = path.resolve()
        if not resolved.is_relative_to(resolved_root):
            continue
        relpath = resolved.relative_to(resolved_root).as_posix()
        parsed_rev = _parse_revision_file(path, relpath)
        if parsed_rev is not None:
            revisions.append(parsed_rev)

    if not revisions:
        return []

    ordered = _order_revisions(revisions)
    created_enums: set[str] = set()
    output: list[AlembicRevisionDDL] = []
    for rev in ordered:
        translator = _RevisionTranslator(rev.relpath, created_enums)
        sql = translator.translate(rev.tree)
        if sql:
            output.append(
                AlembicRevisionDDL(
                    relative_path=rev.relpath,
                    sql=sql,
                    has_unguarded_raw_sql=translator.has_unguarded_raw_sql,
                )
            )
    return output
