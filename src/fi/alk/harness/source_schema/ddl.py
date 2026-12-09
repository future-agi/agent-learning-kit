"""Shared DDL statement filtering for repository-owned SQL."""

from __future__ import annotations

import re

DOCUMENTED_DDL = re.compile(
    r"^(?:CREATE\s+(?:UNIQUE\s+)?(?:EXTENSION|INDEX|SEQUENCE|TABLE|TYPE)|ALTER\s+TABLE)\b",
    re.IGNORECASE,
)


def documented_ddl_statements(sql: str) -> list[str]:
    """Extract source schema DDL from a documented SQL block.

    The hosted world owns its database and rows. Setup blocks and migrations may define schema
    objects, but database creation, psql commands, and fixture mutations stay out of the adopted
    schema.
    """

    source = "\n".join(
        line for line in sql.splitlines() if not line.lstrip().startswith("\\")
    )
    cleaned_chars: list[str] = []
    quote: str | None = None
    index = 0
    while index < len(source):
        char = source[index]
        if quote is not None:
            cleaned_chars.append(char)
            if char == quote:
                if index + 1 < len(source) and source[index + 1] == quote:
                    index += 1
                    cleaned_chars.append(source[index])
                else:
                    quote = None
        elif char in {"'", '"'}:
            quote = char
            cleaned_chars.append(char)
        elif char == "-" and index + 1 < len(source) and source[index + 1] == "-":
            index = source.find("\n", index)
            if index == -1:
                break
            cleaned_chars.append("\n")
        else:
            cleaned_chars.append(char)
        index += 1
    cleaned = "".join(cleaned_chars)
    statements: list[str] = []
    start = 0
    quote = None
    index = 0
    while index < len(cleaned):
        char = cleaned[index]
        if quote is not None:
            if char == quote:
                if index + 1 < len(cleaned) and cleaned[index + 1] == quote:
                    index += 1
                else:
                    quote = None
        elif char in {"'", '"'}:
            quote = char
        elif char == ";":
            statement = cleaned[start : index + 1].strip()
            if DOCUMENTED_DDL.match(statement):
                statements.append(statement + "\n")
            start = index + 1
        index += 1
    tail = cleaned[start:].strip()
    if tail and DOCUMENTED_DDL.match(tail):
        statements.append(tail + ";\n")
    return statements
