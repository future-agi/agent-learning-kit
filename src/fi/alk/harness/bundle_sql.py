"""A bundle's own SQL files, read into statements the way psql reads them and run through the driver as the
restricted login: nothing in them is a client command, so a file can run SQL as that login and nothing else."""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Iterator
from dataclasses import dataclass
from pathlib import Path

# A bundle's own SQL files run as the restricted login in this process (psycopg), never through psql: nothing in them
# is a client command, so a file can run SQL as that login and nothing else. The file is read into statements the way
# psql reads it (strings, E'' strings, quoted names, dollar quotes, comments, parentheses, BEGIN ATOMIC bodies) and
# each runs on its own, as psql runs it; a `COPY ... FROM STDIN` statement takes the data that follows it up to `\.`.
# pg_dump's own restriction lines are skipped, and a psql command (a backslash where a statement would start) fails
# the build. A misread can only fail the build: whatever reaches the server is SQL, as the same login.
_PG_DUMP_RESTRICT = re.compile(r"\\(?:un)?restrict [A-Za-z0-9]+[ \t]*$")
_COPY_FROM_STDIN = re.compile(r"^\s*COPY\b.*\bFROM\s+STDIN\b", re.IGNORECASE | re.DOTALL)
# As psql reads them: a byte past ASCII is part of a name, and a dollar-quote tag is a name without a `$`.
_DOLLAR = re.compile(r"\$(?:[A-Za-z_\u0080-\U0010ffff][A-Za-z0-9_\u0080-\U0010ffff]*)?\$")
_WORD = re.compile(r"[A-Za-z_]\w*")


def _in_name(char: str) -> bool:
    return char.isascii() and (char.isalnum() or char in "_$") or ord(char) >= 0x80


def bundle_statements(
    text: str, backslash_escapes: Callable[[], bool] = lambda: False
) -> Iterator[tuple[str, str, str, int]]:
    """A bundle SQL file as psql reads it: ("sql", statement, "", line), ("copy", statement, data, line), or
    ("command", text, "", line) for a backslash where a statement would start (pg_dump's restriction lines are left
    out). ``backslash_escapes``: whether the server now reads '' strings with backslash escapes
    (standard_conforming_strings off), asked at each string as psql asks the server's own report, so every way a file
    may change it is followed. Raises ValueError for a COPY with no end-of-data line."""
    i, n, line = 0, len(text), 1
    start, start_line = 0, 1
    started = False  # anything but whitespace and comments since the last statement
    state: str | None = None
    parens = 0
    atomic = 0
    while i < n:
        char = text[i]
        if state is None:
            if char == "\n":
                line += 1
                i += 1
                continue
            if text.startswith("--", i):
                end = text.find("\n", i)
                i = n if end < 0 else end
                continue
            if text.startswith("/*", i):
                state, i = "/*1", i + 2
                continue
            if not started:
                if char.isspace():
                    i += 1
                    continue
                if char == "\\":
                    end = text.find("\n", i)
                    end = n if end < 0 else end
                    command = text[i:end]
                    if not _PG_DUMP_RESTRICT.fullmatch(command):
                        yield "command", command, "", line
                    i = end
                    start = i
                    continue
                started, start, start_line = True, i, line
            if char == "'":
                before = text[i - 1] if i else " "
                earlier = text[i - 2] if i > 1 else " "
                prefixed = before in "eE" and not _in_name(earlier)
                state, i = ("E'" if prefixed or backslash_escapes() else "'"), i + 1
                continue
            if char == '"':
                state, i = '"', i + 1
                continue
            if char == "$":
                tag = _DOLLAR.match(text, i)
                before = text[i - 1] if i else " "
                if tag and not _in_name(before):
                    state, i = tag.group(), tag.end()
                    continue
            if char == "(":
                parens += 1
            elif char == ")":
                parens = max(0, parens - 1)
            elif char.isalpha() or char == "_":
                word = _WORD.match(text, i)
                token = word.group().upper()
                if token == "ATOMIC" and re.search(r"\bBEGIN\s*$", text[start:i], re.IGNORECASE):
                    atomic += 1
                elif atomic and token == "CASE":
                    atomic += 1
                elif atomic and token == "END":
                    atomic -= 1
                i = word.end()
                continue
            elif char == ";" and parens == 0 and atomic == 0:
                statement = text[start : i + 1]
                i += 1
                started = False
                if _COPY_FROM_STDIN.match(statement):
                    newline = text.find("\n", i)
                    data_start = n if newline < 0 else newline + 1
                    line += text.count("\n", i, data_start)
                    data_lines: list[str] = []
                    position = data_start
                    while True:
                        if position >= n:
                            raise ValueError(f"line {start_line}: a COPY ... FROM STDIN has no \\. line to end its data")
                        end = text.find("\n", position)
                        end = n if end < 0 else end
                        row = text[position:end]
                        line += 1
                        position = end + 1
                        if row == "\\.":
                            break
                        data_lines.append(row + "\n")
                    yield "copy", statement[:-1], "".join(data_lines), start_line
                    i, start = position, position
                else:
                    yield "sql", statement, "", start_line
                    start = i
                continue
            i += 1
        elif state == "E'":
            if char == "\\":
                if i + 1 < n and text[i + 1] == "\n":
                    line += 1
                i += 2
            elif char == "'":
                if text.startswith("''", i):
                    i += 2
                else:
                    state, i = None, i + 1
            else:
                line += char == "\n"
                i += 1
        elif state in ("'", '"'):
            closing = text.find(state, i)
            if closing < 0:
                line += text.count("\n", i)
                i = n
                break
            line += text.count("\n", i, closing)
            if text.startswith(state * 2, closing):
                i = closing + 2
                continue
            state, i = None, closing + 1
        elif state.startswith("/*"):
            depth = int(state[2:])
            opening, closing = text.find("/*", i), text.find("*/", i)
            if closing < 0:
                line += text.count("\n", i)
                i = n
                break
            if 0 <= opening < closing:
                line += text.count("\n", i, opening)
                state, i = f"/*{depth + 1}", opening + 2
            else:
                line += text.count("\n", i, closing)
                state, i = (f"/*{depth - 1}" if depth > 1 else None), closing + 2
        else:
            closing = text.find(state, i)
            if closing < 0:
                line += text.count("\n", i)
                i = n
                break
            line += text.count("\n", i, closing)
            i, state = closing + len(state), None
    rest = text[start:]
    if rest.strip() and started:
        yield "sql", rest, "", start_line


class BundleSqlRefused(Exception):
    """What Postgres, or the reader, refused in a bundle's SQL file: the line and what was said."""


_SAFE_CREATE_ROLE_ATTRS = frozenset(
    {
        "nologin",
        "nosuperuser",
        "nocreatedb",
        "nocreaterole",
        "nobypassrls",
        "noreplication",
    }
)
_SAFE_ALTER_ROLE_SETTINGS = frozenset(
    {
        "search_path",
        "statement_timeout",
        "idle_in_transaction_session_timeout",
        "default_transaction_read_only",
        "lock_timeout",
        "work_mem",
    }
)


@dataclass(frozen=True)
class RoleStatement:
    """A single top-level role DDL/grant/setting statement classified from a bundle SQL chunk."""

    kind: str  # "create_role" | "grant_self" | "alter_role"
    role_name: str
    setting: str | None = None


def _tokenize_role_statement(statement: str) -> list[tuple[str, str]] | None:
    """Tokenize a single SQL chunk for structural role classification.

    Returns `None` if the chunk contains anything outside simple role DDL/grant/setting syntax
    (such as `U&"..."`, dollar-quoted bodies, parentheses, or unclosed quotes/comments), so the
    caller sends the chunk to the restricted login unchanged.
    """
    tokens: list[tuple[str, str]] = []
    i, n = 0, len(statement)
    while i < n:
        ch = statement[i]
        if ch.isspace():
            i += 1
            continue
        if statement.startswith("--", i):
            end = statement.find("\n", i)
            i = n if end < 0 else end + 1
            continue
        if statement.startswith("/*", i):
            depth = 1
            i += 2
            while i < n and depth > 0:
                if statement.startswith("/*", i):
                    depth += 1
                    i += 2
                elif statement.startswith("*/", i):
                    depth -= 1
                    i += 2
                else:
                    i += 1
            if depth != 0:
                return None
            continue
        if ch == '"':
            i += 1
            chars: list[str] = []
            closed = False
            while i < n:
                if statement[i] == '"':
                    if i + 1 < n and statement[i + 1] == '"':
                        chars.append('"')
                        i += 2
                    else:
                        i += 1
                        closed = True
                        break
                else:
                    chars.append(statement[i])
                    i += 1
            if not closed or not chars:
                return None
            tokens.append(("ident", "".join(chars)))
            continue
        if ch == "'":
            i += 1
            chars = []
            closed = False
            while i < n:
                if statement[i] == "'":
                    if i + 1 < n and statement[i + 1] == "'":
                        chars.append("'")
                        i += 2
                    else:
                        i += 1
                        closed = True
                        break
                else:
                    chars.append(statement[i])
                    i += 1
            if not closed:
                return None
            tokens.append(("string", "".join(chars)))
            continue
        if ch.isalpha() or ch == "_":
            start = i
            i += 1
            while i < n and (statement[i].isalnum() or statement[i] in "_$"):
                i += 1
            # Reject U&"...", E'...', B'...', X'...', N'...' prefixed literals/identifiers.
            if i < n and statement[i] in ("&", "'"):
                return None
            tokens.append(("word", statement[start:i].lower()))
            continue
        if ch.isdigit():
            start = i
            i += 1
            while i < n and (statement[i].isalnum() or statement[i] in "_."):
                i += 1
            tokens.append(("num", statement[start:i]))
            continue
        if ch in (";", "=", ",", "-"):
            tokens.append(("punct", ch))
            i += 1
            continue
        return None
    return tokens


def _role_ident(token: tuple[str, str]) -> str | None:
    kind, value = token
    if kind in ("word", "ident") and value:
        return value
    return None


def _is_valid_alter_value(tokens: list[tuple[str, str]]) -> bool:
    if not tokens:
        return False
    if len(tokens) == 2 and tokens[0] == ("punct", "-") and tokens[1][0] == "num":
        return True
    expect_item = True
    for kind, _val in tokens:
        if expect_item:
            if kind not in ("string", "word", "ident", "num"):
                return False
            expect_item = False
        else:
            if (kind, _val) != ("punct", ","):
                return False
            expect_item = True
    return not expect_item


def classify_role_statement(
    statement: str,
    *,
    declared_roles: Collection[str] = (),
    is_forbidden_role: Callable[[str], bool] = lambda _name: False,
) -> RoleStatement | None:
    """Classify a single SQL statement chunk if its entire token stream is one allowed role statement.

    Any multi-statement chunk, `U&` identifier, unknown option, or non-declared role returns `None`
    so it runs as the restricted login and Postgres refuses what the login may not do.
    """
    tokens = _tokenize_role_statement(statement)
    if not tokens:
        return None
    if any(tok == ("punct", ";") for tok in tokens[:-1]):
        return None
    if tokens[-1] == ("punct", ";"):
        tokens = tokens[:-1]
    if len(tokens) < 3:
        return None

    if tokens[0] == ("word", "create") and tokens[1] == ("word", "role"):
        role_name = _role_ident(tokens[2])
        if role_name is None or is_forbidden_role(role_name):
            return None
        rest = tokens[3:]
        if rest and rest[0] == ("word", "with"):
            rest = rest[1:]
        if any(kind != "word" or val not in _SAFE_CREATE_ROLE_ATTRS for kind, val in rest):
            return None
        return RoleStatement("create_role", role_name)

    if tokens[0] == ("word", "grant"):
        if len(tokens) != 4 or tokens[2] != ("word", "to") or tokens[3] != ("word", "current_user"):
            return None
        role_name = _role_ident(tokens[1])
        if role_name is None or is_forbidden_role(role_name) or role_name not in declared_roles:
            return None
        return RoleStatement("grant_self", role_name)

    if tokens[0] == ("word", "alter") and tokens[1] == ("word", "role"):
        if len(tokens) < 5:
            return None
        role_name = _role_ident(tokens[2])
        if role_name is None or is_forbidden_role(role_name) or role_name not in declared_roles:
            return None
        action = tokens[3]
        setting_kind, setting_name = tokens[4]
        if setting_kind != "word" or setting_name not in _SAFE_ALTER_ROLE_SETTINGS:
            return None
        if action == ("word", "reset"):
            if len(tokens) != 5:
                return None
            return RoleStatement("alter_role", role_name, setting_name)
        if action == ("word", "set"):
            rest = tokens[5:]
            if rest == [("word", "from"), ("word", "current")]:
                return RoleStatement("alter_role", role_name, setting_name)
            if rest and (rest[0] == ("punct", "=") or rest[0] == ("word", "to")):
                if _is_valid_alter_value(rest[1:]):
                    return RoleStatement("alter_role", role_name, setting_name)
        return None

    return None


def run_bundle_sql(
    file: Path,
    *,
    port: int,
    dbname: str,
    user: str,
    password: str,
    declared_roles: Collection[str] = (),
    is_forbidden_role: Callable[[str], bool] = lambda _name: False,
    on_skipped_role_statement: Callable[[RoleStatement, str, int], None] | None = None,
) -> None:
    """Run one of a bundle's SQL files as ``user``, statement by statement as psql runs it (autocommit, no
    parameters), each COPY FROM STDIN through the driver. Raises `BundleSqlRefused`."""
    import psycopg

    text = file.read_text(encoding="utf-8-sig")
    with psycopg.connect(
        host="localhost", port=port, user=user, password=password, dbname=dbname, autocommit=True
    ) as connection:

        def reads_escapes() -> bool:
            return connection.info.parameter_status("standard_conforming_strings") == "off"

        at = 0
        try:
            for kind, statement, data, at in bundle_statements(text, reads_escapes):
                if kind == "command":
                    raise BundleSqlRefused(
                        f"line {at}: {statement.split()[0]} is a psql command, not SQL; psql commands are not run. "
                        "Inline a file's rows as COPY ... FROM STDIN, and list another SQL file in the store's "
                        "migrations or seed files instead of \\i"
                    )
                if kind == "copy":
                    with connection.cursor().copy(statement.encode("utf-8")) as copy:
                        copy.write(data.encode("utf-8"))
                else:
                    role_stmt = (
                        classify_role_statement(
                            statement,
                            declared_roles=declared_roles,
                            is_forbidden_role=is_forbidden_role,
                        )
                        if declared_roles
                        else None
                    )
                    if role_stmt is not None:
                        if on_skipped_role_statement is not None:
                            on_skipped_role_statement(role_stmt, statement, at)
                        continue
                    connection.execute(statement.encode("utf-8"))
        except ValueError as error:
            raise BundleSqlRefused(str(error)) from error
        except psycopg.Error as error:
            said = getattr(getattr(error, "diag", None), "message_primary", None) or str(error)
            raise BundleSqlRefused(f"line {at}: {said}" if at else said) from error
