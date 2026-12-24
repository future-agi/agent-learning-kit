"""Sandboxed SQL result-set verifier (``sqlfix_result.v1``) for procedural SQLFix tasks.

Executes submitted SQL queries inside a fresh, in-memory, strictly read-only SQLite
database seeded with the task's DDL/seed SQL, using both:
- ``sqlite3.Connection.set_authorizer`` denying all writes, DDL, ``ATTACH``, ``PRAGMA``,
  transactions, and extension-loading functions;
- ``sqlite3.Connection.set_progress_handler`` enforcing a wall-clock timeout so runaway
  CTEs or Cartesian products terminate safely.

Strict INV-2 isolation: failure reasons and provenance details NEVER leak oracle SQL,
expected column names, expected row counts, or expected result rows.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
import time
from collections.abc import Mapping, Sequence
from typing import Any

from ..terminal_verdict import Decision, Status, scored_decision
from .verdict import PredictionRecord

DEFAULT_SQL_TIMEOUT_SECONDS: float = 2.0
DEFAULT_SQL_MAX_ROWS: int = 10_000
DEFAULT_SQL_MAX_LENGTH: int = 1_000_000
DEFAULT_SQL_FLOAT_TOL: float = 1e-4

_ALLOWED_AUTHORIZER_ACTIONS: frozenset[int] = frozenset(
    code
    for code in (
        sqlite3.SQLITE_SELECT,
        sqlite3.SQLITE_READ,
        sqlite3.SQLITE_FUNCTION,
        getattr(sqlite3, "SQLITE_RECURSIVE", None),
    )
    if isinstance(code, int)
)

_BLOCKED_SQL_FUNCTIONS: frozenset[str] = frozenset(
    {
        "load_extension",
        "fts3_tokenizer",
        "edit",
        "readfile",
        "writefile",
        "sqlite_source_id",
        "sqlite_compileoption_get",
        "sqlite_compileoption_used",
    }
)

_SQL_FENCE_RE = re.compile(r"```(?:sql|sqlite|sqlite3)\s*(.*?)```", re.DOTALL | re.IGNORECASE)
_GENERIC_FENCE_RE = re.compile(r"```(?:[a-zA-Z0-9_-]*)\s*(.*?)```", re.DOTALL)
_SQL_TAG_RE = re.compile(r"<(?:sql|answer)>(.*?)</(?:sql|answer)>", re.DOTALL | re.IGNORECASE)
_LINE_COMMENT_RE = re.compile(r"--[^\n]*")
_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)


class SqlSandboxError(RuntimeError):
    """Structured error raised during sandboxed SQL execution."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _readonly_authorizer(
    action: int,
    arg1: str | None,
    arg2: str | None,
    db_name: str | None,
    trigger_name: str | None,
) -> int:
    _ = arg1, db_name, trigger_name
    if action not in _ALLOWED_AUTHORIZER_ACTIONS:
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_FUNCTION and arg2 is not None:
        if str(arg2).strip().lower() in _BLOCKED_SQL_FUNCTIONS:
            return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def _strip_sql_comments(sql: str) -> str:
    no_block = _BLOCK_COMMENT_RE.sub(" ", sql)
    return _LINE_COMMENT_RE.sub(" ", no_block)


def _has_multiple_statements(sql: str) -> bool:
    """Return True if ``sql`` contains a semicolon outside quoted literals before EOF."""
    cleaned = _strip_sql_comments(sql).strip()
    if cleaned.endswith(";"):
        cleaned = cleaned[:-1].rstrip()
    in_single = False
    in_double = False
    i = 0
    n = len(cleaned)
    while i < n:
        ch = cleaned[i]
        if ch == "'" and not in_double:
            if in_single and i + 1 < n and cleaned[i + 1] == "'":
                i += 2
                continue
            in_single = not in_single
        elif ch == '"' and not in_single:
            if in_double and i + 1 < n and cleaned[i + 1] == '"':
                i += 2
                continue
            in_double = not in_double
        elif ch == ";" and not in_single and not in_double:
            return True
        i += 1
    return False


def execute_readonly_sqlite(
    ddl_sql: str,
    seed_sql: str,
    query_sql: str,
    *,
    timeout_seconds: float = DEFAULT_SQL_TIMEOUT_SECONDS,
    max_rows: int = DEFAULT_SQL_MAX_ROWS,
    max_length: int = DEFAULT_SQL_MAX_LENGTH,
) -> tuple[list[str], list[list[Any]]]:
    """Execute ``query_sql`` on a fresh, seeded, strictly read-only in-memory SQLite DB."""
    raw_query = str(query_sql or "").strip()
    if not raw_query:
        raise SqlSandboxError("empty_submission", "SQL query is empty")
    if _has_multiple_statements(raw_query):
        raise SqlSandboxError(
            "sql_multiple_statements",
            "Only a single read-only SELECT/WITH statement is permitted",
        )
    leading = _strip_sql_comments(raw_query).lstrip().split(None, 1)
    first_kw = leading[0].upper() if leading else ""
    if first_kw not in ("SELECT", "WITH", "VALUES"):
        raise SqlSandboxError(
            "sql_blocked_readonly",
            f"Statement starting with {first_kw or '<empty>'!r} is not permitted in read-only mode",
        )

    conn = sqlite3.connect(":memory:")
    try:
        if ddl_sql and ddl_sql.strip():
            conn.executescript(ddl_sql)
        if seed_sql and seed_sql.strip():
            conn.executescript(seed_sql)

        conn.set_authorizer(_readonly_authorizer)
        limit_len = getattr(sqlite3, "SQLITE_LIMIT_LENGTH", None)
        setlimit_fn = getattr(conn, "setlimit", None)
        if callable(setlimit_fn) and isinstance(limit_len, int) and int(max_length) > 0:
            setlimit_fn(limit_len, int(max_length))
        deadline = time.monotonic() + max(0.05, float(timeout_seconds))
        timed_out = {"flag": False}

        def _progress_handler() -> int:
            if time.monotonic() > deadline:
                timed_out["flag"] = True
                return 1
            return 0

        conn.set_progress_handler(_progress_handler, 1000)
        cur = conn.cursor()
        try:
            cur.execute(raw_query)
            cols = [str(desc[0]) for desc in (cur.description or ())]
            fetched = cur.fetchmany(int(max_rows) + 1)
        except sqlite3.DataError as exc:
            raise SqlSandboxError(
                "sql_limit_exceeded", "SQL query exceeded maximum value length"
            ) from exc
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if timed_out["flag"] or "interrupted" in msg:
                raise SqlSandboxError("sql_timeout", "SQL query exceeded execution time limit") from exc
            if "not authorized" in msg or "prohibited" in msg:
                raise SqlSandboxError(
                    "sql_blocked_readonly", "SQL operation blocked by read-only authorizer"
                ) from exc
            if "too big" in msg:
                raise SqlSandboxError(
                    "sql_limit_exceeded", "SQL query exceeded maximum value length"
                ) from exc
            raise SqlSandboxError("sql_syntax_error", "SQL execution error") from exc
        except sqlite3.DatabaseError as exc:
            msg = str(exc).lower()
            if "not authorized" in msg:
                raise SqlSandboxError(
                    "sql_blocked_readonly", "SQL operation blocked by read-only authorizer"
                ) from exc
            if "too big" in msg:
                raise SqlSandboxError(
                    "sql_limit_exceeded", "SQL query exceeded maximum value length"
                ) from exc
            raise SqlSandboxError("sql_syntax_error", "SQL database error") from exc

        if len(fetched) > int(max_rows):
            raise SqlSandboxError("sql_row_limit_exceeded", "SQL query exceeded maximum row limit")
        rows = [list(r) for r in fetched]
        return cols, rows
    finally:
        conn.close()


def _parse_json_rows_payload(text: str) -> tuple[list[str], list[list[Any]]] | None:
    """Parse JSON ``{"columns": [...], "rows": [...]}`` or ``[{col: val}, ...]``."""
    try:
        obj = json.loads(text)
    except ValueError:
        return None
    if isinstance(obj, Mapping) and "rows" in obj:
        raw_rows = obj.get("rows")
        if not isinstance(raw_rows, list):
            return None
        raw_cols = obj.get("columns")
        if isinstance(raw_cols, list) and all(isinstance(c, str) for c in raw_cols):
            cols = [str(c) for c in raw_cols]
            rows = [list(r) if isinstance(r, (list, tuple)) else [r] for r in raw_rows]
            return cols, rows
        if raw_rows and all(isinstance(r, Mapping) for r in raw_rows):
            cols = [str(k) for k in raw_rows[0].keys()]
            rows = [[r.get(c) for c in cols] for r in raw_rows]
            return cols, rows
        return None
    if isinstance(obj, list) and obj and all(isinstance(r, Mapping) for r in obj):
        cols = [str(k) for k in obj[0].keys()]
        rows = [[r.get(c) for c in cols] for r in obj]
        return cols, rows
    return None


def extract_sql_or_rows(
    raw_answer: str, *, accept_json_rows: bool = False
) -> tuple[str, Any]:
    """Extract either ``("sql", sql_str)`` or ``("json_rows", (cols, rows))`` from ``raw_answer``."""
    text = str(raw_answer or "").strip()
    if not text:
        return "empty", ""

    sql_fences = _SQL_FENCE_RE.findall(text)
    if sql_fences:
        cand = sql_fences[-1].strip()
        if cand:
            return "sql", cand

    tag_matches = _SQL_TAG_RE.findall(text)
    if tag_matches:
        cand = tag_matches[-1].strip()
        if cand:
            if accept_json_rows and cand.startswith(("{", "[")):
                parsed = _parse_json_rows_payload(cand)
                if parsed is not None:
                    return "json_rows", parsed
            return "sql", cand

    generic_fences = _GENERIC_FENCE_RE.findall(text)
    if generic_fences:
        cand = generic_fences[-1].strip()
        if cand:
            if accept_json_rows and cand.startswith(("{", "[")):
                parsed = _parse_json_rows_payload(cand)
                if parsed is not None:
                    return "json_rows", parsed
            return "sql", cand

    if accept_json_rows and text.startswith(("{", "[")):
        parsed = _parse_json_rows_payload(text)
        if parsed is not None:
            return "json_rows", parsed

    return "sql", text


def _is_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def _cells_equal(a: Any, b: Any, float_tol: float) -> bool:
    if a is None and b is None:
        return True
    if a is None or b is None:
        return False
    if isinstance(a, (bytes, bytearray, memoryview)) or isinstance(b, (bytes, bytearray, memoryview)):
        if isinstance(a, (bytes, bytearray, memoryview)) and isinstance(b, (bytes, bytearray, memoryview)):
            return bytes(a) == bytes(b)
        return False
    if _is_number(a) and _is_number(b):
        fa, fb = float(a), float(b)
        if not (math.isfinite(fa) and math.isfinite(fb)):
            return False
        return abs(fa - fb) <= max(float_tol, float_tol * abs(fb))
    if isinstance(a, bool) or isinstance(b, bool):
        return bool(a) is bool(b)
    return str(a) == str(b)


def _rows_equal(ra: Sequence[Any], rb: Sequence[Any], float_tol: float) -> bool:
    if len(ra) != len(rb):
        return False
    return all(_cells_equal(a, b, float_tol) for a, b in zip(ra, rb, strict=True))


def _quantized_cell_key(val: Any, float_tol: float) -> tuple[str, Any]:
    if val is None:
        return ("null", None)
    if isinstance(val, (bytes, bytearray, memoryview)):
        return ("bytes", bytes(val).hex())
    if _is_number(val):
        f = float(val)
        if not math.isfinite(f):
            return ("nan", str(f))
        # Quantize to 1e-3 for fast exact-bucket pre-matching when tol=1e-4
        scale = max(1, int(round(1.0 / max(float_tol * 10.0, 1e-9))))
        return ("num", round(f * scale))
    if isinstance(val, bool):
        return ("bool", val)
    return ("str", str(val))


def compare_result_sets(
    actual_cols: Sequence[str],
    actual_rows: Sequence[Sequence[Any]],
    expected_cols: Sequence[str],
    expected_rows: Sequence[Sequence[Any]],
    *,
    order_sensitive: bool = False,
    float_tol: float = DEFAULT_SQL_FLOAT_TOL,
) -> tuple[bool, float, str]:
    """Compare SQL result sets with optional order-insensitivity and float tolerance.

    Returns ``(exact_match, score_in_0_1, status_code)``.
    """
    norm_actual_cols = [str(c).strip().lower() for c in actual_cols]
    norm_expected_cols = [str(c).strip().lower() for c in expected_cols]

    if len(norm_actual_cols) != len(norm_expected_cols):
        return False, 0.0, "column_count_mismatch"
    if norm_actual_cols != norm_expected_cols:
        return False, 0.0, "column_names_mismatch"

    n_act = len(actual_rows)
    n_exp = len(expected_rows)
    if n_act == 0 and n_exp == 0:
        return True, 1.0, "matched"
    if n_act == 0 or n_exp == 0:
        return False, 0.0, "row_count_mismatch"

    if order_sensitive:
        min_len = min(n_act, n_exp)
        matched = sum(
            1
            for i in range(min_len)
            if _rows_equal(actual_rows[i], expected_rows[i], float_tol)
        )
        if n_act == n_exp and matched == n_exp:
            return True, 1.0, "matched"
        score = round(min(0.999, matched / float(max(n_act, n_exp))), 6)
        code = "row_count_mismatch" if n_act != n_exp else "row_values_mismatch"
        return False, score, code

    # Order-insensitive multiset matching with float tolerance.
    used_exp: list[bool] = [False] * n_exp
    buckets: dict[tuple[tuple[str, Any], ...], list[int]] = {}
    for idx, erow in enumerate(expected_rows):
        key = tuple(_quantized_cell_key(v, float_tol) for v in erow)
        buckets.setdefault(key, []).append(idx)

    matched = 0
    unmatched_actual: list[Sequence[Any]] = []
    for arow in actual_rows:
        key = tuple(_quantized_cell_key(v, float_tol) for v in arow)
        hit = False
        for e_idx in buckets.get(key, ()):
            if not used_exp[e_idx] and _rows_equal(arow, expected_rows[e_idx], float_tol):
                used_exp[e_idx] = True
                matched += 1
                hit = True
                break
        if not hit:
            unmatched_actual.append(arow)

    # Boundary-tolerance fallback for floats straddling a quantization boundary.
    if unmatched_actual and matched < n_exp:
        remaining_exp = [idx for idx, used in enumerate(used_exp) if not used]
        for arow in unmatched_actual:
            for e_idx in remaining_exp:
                if not used_exp[e_idx] and _rows_equal(arow, expected_rows[e_idx], float_tol):
                    used_exp[e_idx] = True
                    matched += 1
                    break

    if n_act == n_exp and matched == n_exp:
        return True, 1.0, "matched"
    f1 = (2.0 * matched) / float(n_act + n_exp)
    score = round(min(0.999, max(0.0, f1)), 6)
    code = "row_count_mismatch" if n_act != n_exp else "row_values_mismatch"
    return False, score, code


def sqlfix_result_verifier(record: PredictionRecord, **kwargs: Any) -> Decision:
    """Sandboxed SQLFix result-set verifier (``sqlfix_result.v1``).

    Executes the agent's submitted SQL query inside a read-only in-memory SQLite DB
    seeded with the task's DDL/seed SQL (or parses submitted JSON rows when allowed)
    and compares against the hidden oracle result set without leaking oracle details.
    """
    ref = record.reference
    if not isinstance(ref, Mapping):
        return Decision(
            status=Status.ERRORED,
            failure_code="verifier_failed",
            failure_detail="the corpus verifier failed",
        )

    ddl_sql = str(ref.get("ddl_sql") or "")
    seed_sql = str(ref.get("seed_sql") or "")
    expected_cols = ref.get("expected_columns", ref.get("columns"))
    expected_rows = ref.get("expected_rows", ref.get("rows"))
    if not isinstance(expected_cols, Sequence) or isinstance(expected_cols, (str, bytes)):
        return Decision(
            status=Status.ERRORED,
            failure_code="verifier_failed",
            failure_detail="the corpus verifier failed",
        )
    if not isinstance(expected_rows, Sequence) or isinstance(expected_rows, (str, bytes)):
        return Decision(
            status=Status.ERRORED,
            failure_code="verifier_failed",
            failure_detail="the corpus verifier failed",
        )

    meta = record.metadata if isinstance(record.metadata, Mapping) else {}
    order_sensitive = bool(
        kwargs.get(
            "order_sensitive",
            ref.get("order_sensitive", meta.get("order_sensitive", False)),
        )
    )
    float_tol = float(
        kwargs.get(
            "float_tol",
            ref.get("float_tol", meta.get("float_tol", DEFAULT_SQL_FLOAT_TOL)),
        )
    )
    accept_json_rows = bool(
        kwargs.get(
            "accept_json_rows",
            ref.get("accept_json_rows", meta.get("accept_json_rows", False)),
        )
    )
    timeout_seconds = float(
        kwargs.get("timeout_seconds", DEFAULT_SQL_TIMEOUT_SECONDS)
    )
    hidden_seed_sql = ref.get("hidden_seed_sql")
    hidden_expected_rows = ref.get("hidden_expected_rows")
    hidden_expected_cols = ref.get("hidden_expected_columns", expected_cols)
    has_hidden_seed = (
        isinstance(hidden_seed_sql, str)
        and bool(hidden_seed_sql.strip())
        and isinstance(hidden_expected_rows, Sequence)
        and not isinstance(hidden_expected_rows, (str, bytes))
        and isinstance(hidden_expected_cols, Sequence)
        and not isinstance(hidden_expected_cols, (str, bytes))
    )

    mode, extracted = extract_sql_or_rows(
        str(record.answer or ""), accept_json_rows=accept_json_rows
    )
    if mode == "empty":
        return scored_decision(
            passed=False,
            score=0.0,
            verifier="sqlfix_result.v1",
            provenance={
                "details": {
                    "status_code": "empty_submission",
                    "submission_mode": "empty",
                    "actual_row_count": None,
                    "actual_column_count": None,
                    "order_sensitive": order_sensitive,
                }
            },
        )

    if mode == "json_rows":
        actual_cols, actual_rows = extracted
    else:
        try:
            actual_cols, actual_rows = execute_readonly_sqlite(
                ddl_sql,
                seed_sql,
                str(extracted),
                timeout_seconds=timeout_seconds,
            )
        except SqlSandboxError as exc:
            return scored_decision(
                passed=False,
                score=0.0,
                verifier="sqlfix_result.v1",
                provenance={
                    "details": {
                        "status_code": exc.code,
                        "submission_mode": "sql",
                        "actual_row_count": None,
                        "actual_column_count": None,
                        "order_sensitive": order_sensitive,
                    }
                },
            )

    matched, score, status_code = compare_result_sets(
        actual_cols,
        actual_rows,
        expected_cols,
        expected_rows,
        order_sensitive=order_sensitive,
        float_tol=float_tol,
    )
    hidden_checked = False
    if mode == "sql" and has_hidden_seed:
        hidden_checked = True
        try:
            h_cols, h_rows = execute_readonly_sqlite(
                ddl_sql,
                str(hidden_seed_sql),
                str(extracted),
                timeout_seconds=timeout_seconds,
            )
        except SqlSandboxError as exc:
            return scored_decision(
                passed=False,
                score=0.0,
                verifier="sqlfix_result.v1",
                provenance={
                    "details": {
                        "status_code": exc.code,
                        "submission_mode": "sql",
                        "actual_row_count": len(actual_rows),
                        "actual_column_count": len(actual_cols),
                        "order_sensitive": order_sensitive,
                        "hidden_seed_checked": True,
                    }
                },
            )
        h_matched, h_score, _h_code = compare_result_sets(
            h_cols,
            h_rows,
            hidden_expected_cols,
            hidden_expected_rows,
            order_sensitive=order_sensitive,
            float_tol=float_tol,
        )
        if not h_matched:
            if matched:
                # Hardcoded/overfitted query matched visible seed but failed hidden seed -> 0.0.
                matched = False
                score = 0.0
                status_code = "hidden_seed_mismatch"
            else:
                matched = False
                score = round(min(score, h_score), 6)

    details_out: dict[str, Any] = {
        "status_code": status_code,
        "submission_mode": mode,
        "actual_row_count": len(actual_rows),
        "actual_column_count": len(actual_cols),
        "order_sensitive": order_sensitive,
    }
    if hidden_checked:
        details_out["hidden_seed_checked"] = True
    return scored_decision(
        passed=matched,
        score=score,
        verifier="sqlfix_result.v1",
        provenance={"details": details_out},
    )


sqlfix_result_verifier.verifier_id = "sqlfix_result.v1"  # type: ignore[attr-defined]

__all__ = [
    "DEFAULT_SQL_FLOAT_TOL",
    "DEFAULT_SQL_MAX_LENGTH",
    "DEFAULT_SQL_MAX_ROWS",
    "DEFAULT_SQL_TIMEOUT_SECONDS",
    "SqlSandboxError",
    "compare_result_sets",
    "execute_readonly_sqlite",
    "extract_sql_or_rows",
    "sqlfix_result_verifier",
]
