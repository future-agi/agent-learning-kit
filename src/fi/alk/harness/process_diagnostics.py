from __future__ import annotations

import json
import os
import re
import stat
import sys
import uuid
from collections import deque
from collections.abc import Iterable, Iterator, Mapping
from itertools import chain
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit, urlunsplit

from fi._diagnostics import (
    filter_diagnostic_redaction_values,
    is_non_secret_target_config,
    sanitize_diagnostic,
)

from .backends.files import _SKIP_DIRS, secret_text

# A string shorter than this is never masked. The files on the secret list also hold plain
# settings (PORT=8080, DEBUG=true, HOST=localhost, region names, 127.0.0.1), and masking those
# would shred every log that mentions them without hiding anything. Generated tokens, API keys
# and passwords are longer than 10; "localhost", "127.0.0.1", "postgres" and "us-east-1" are not.
# The cost is that a 9-character-or-shorter password in a listed file is not masked in a log.
MIN_MASKED_LENGTH = 10
_MAX_MASKED_FILE_BYTES = 64 * 1024  # a credential file is small; a state file is not
_MAX_MASKED_TOTAL_BYTES = 1024 * 1024  # all listed files together
_MAX_PUBLIC_FILE_BYTES = 16 * 1024 * 1024  # read to tell a large CA bundle from a key file
# Listed by a broad glob (*token*.json) but public: a model's tokenizer files.
_PUBLIC_TOKENIZER_NAMES = frozenset(
    {"tokenizer.json", "tokenizer_config.json", "special_tokens_map.json"}
)
# Claude Code documentation/skill subtrees inside repositories. Files here are still scanned
# for private keys, secret-shaped settings, and inline tokens; secret-named files inside them
# (e.g. `.claude/skills/foo/.env`) and `.claude/` settings/credentials remain masked whole.
_PUBLIC_CLAUDE_SUBDIRS = frozenset({"skills", "commands", "agents", "docs", "rules"})
_PRIVATE_KEY_HEADER = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
_INLINE_SECRET_TOKEN = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9_]{16,}|github_pat_[A-Za-z0-9_]{20,}"
    r"|glpat-[A-Za-z0-9_-]{16,}|xox[baprs]-[A-Za-z0-9-]{12,}|AKIA[0-9A-Z]{16}"
    r"|AIza[0-9A-Za-z_-]{30,})\b"
    r"|(?i:\bBearer\s+(?P<bearer>[A-Za-z0-9._~+/=-]{16,}))"
    r"|[A-Za-z][A-Za-z0-9+.-]*://[^\s\"'<>`]+@[^\s\"'<>`]+"
)
_URL_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s\"'<>`]+")
_MAX_WALKED_ENTRIES = 50_000  # directory entries visited, so a huge tree cannot stall a run
_ENV_LINE = re.compile(
    # The value runs to the end of the line and is stripped in code: a lazy value followed by
    # \s*$ backtracks quadratically on a long run of spaces.
    r"^\s*(?:export\s+)?(?P<name>[A-Za-z_][A-Za-z0-9_.-]*)\s*[=:]\s*(?P<value>.*)$"
)
_PLACEHOLDER = "<redacted>"
# Committed placeholders, not secrets: no masks are built from them.
_TEMPLATE_SUFFIXES = (".example", ".sample", ".template", ".dist")
# A settings name that holds one of these parts has its value masked whatever the value looks like.
_SECRET_NAME_PARTS = (
    "KEY", "TOKEN", "SECRET", "PASS", "PWD", "AUTH", "CREDENTIAL", "DSN", "WEBHOOK",
)
_ENV_FILE_NAME = re.compile(r"(^|\.)env($|\.)", re.IGNORECASE)
_LONG_RUN = re.compile(r"[A-Za-z0-9+/=_-]{32,}")
_HEX_RUN = re.compile(r"[0-9a-fA-F]{32,}")
_PADDED_BASE64 = re.compile(r"[A-Za-z0-9+/]{8,}={1,3}")


def _is_template(name: str) -> bool:
    return name.casefold().endswith(_TEMPLATE_SUFFIXES)


def _is_env_file(name: str) -> bool:
    return bool(_ENV_FILE_NAME.search(name))


def _secret_name(name: str) -> bool:
    upper = name.upper()
    return any(part in upper for part in _SECRET_NAME_PARTS)


def filter_harness_diagnostic_redactions(
    values: Mapping[str, str] | None,
    *,
    purposes: Mapping[str, Any] | None = None,
    target_only: bool = False,
) -> dict[str, str] | None:
    """Filter diagnostic redaction maps with harness secret-name awareness."""
    return filter_diagnostic_redaction_values(
        values,
        purposes=purposes,
        target_only=target_only,
        extra_sensitive_check=_secret_name,
    )


def _looks_like_secret(value: str) -> bool:
    """Whether a value, whatever its setting is called, has the shape of a secret: a URL with
    userinfo (user:pw@host), a query string or a token-like path segment (a webhook), or a
    token-like string. Plain words, model names and URLs with none of these
    (https://api.openai.com/v1) do not."""
    if not value or any(char.isspace() for char in value):
        return False
    if "://" in value:
        try:
            parts = urlsplit(value)
        except ValueError:
            return True
        return (
            "@" in parts.netloc
            or bool(parts.query)
            or "=" in parts.fragment
            or _webhook_tail(parts) is not None
            or any(_token_segment(segment) for segment in parts.path.split("/"))
        )
    if len(value) >= 16 and any(c.isalpha() for c in value) and any(c.isdigit() for c in value):
        return True
    if _HEX_RUN.fullmatch(value):
        return True
    return bool(
        _LONG_RUN.fullmatch(value)
        and sum(
            (any(c.islower() for c in value), any(c.isupper() for c in value),
             any(c.isdigit() for c in value))
        )
        >= 2
    )


_WEBHOOK_SEGMENTS = frozenset({"hook", "hooks", "webhook", "webhooks"})


def _webhook_tail(parts) -> str | None:
    """The path after a webhook's marker (a hooks.* host, or a hook/hooks/webhook(s) segment),
    which holds its token, perhaps split over short segments; None for any other URL."""
    segments = [segment for segment in parts.path.split("/")]
    host = (parts.hostname or "").lower()
    for index, segment in enumerate(segments):
        if segment.lower() in _WEBHOOK_SEGMENTS:
            tail = "/".join(segments[index + 1 :]).strip("/")
            return tail or None
    if host.split(".", 1)[0] in _WEBHOOK_SEGMENTS:
        tail = parts.path.strip("/")
        return tail or None
    return None


def _token_segment(segment: str) -> bool:
    """Whether one segment of a URL's path is a token, as a webhook's is. Stricter than a whole
    value's rule, so a model or project name in a path (gpt-4o-mini-2024-07-18,
    Llama-3.1-8B-Instruct, my-project-123456, claude-sonnet-4-20250514) is left for the repair
    to read: a token has one long piece between its separators, a model id has many short ones.
    A webhook's token, whatever its pieces, is caught by its marker (_webhook_tail)."""
    if _HEX_RUN.fullmatch(segment):
        return True
    if max(len(piece) for piece in re.split(r"[-_.]", segment)) < 16:
        return False
    if _LONG_RUN.fullmatch(segment):
        return True
    if len(segment) < 24 or "." in segment:
        return False
    has_digit = any(c.isdigit() for c in segment)
    has_letter = any(c.isalpha() for c in segment)
    mixed_case = any(c.islower() for c in segment) and any(c.isupper() for c in segment)
    return has_letter and (has_digit or (mixed_case and "-" not in segment))


def _line_values(line: str, *, only_secrets: bool = False) -> set[str]:
    """The values a NAME=value, export NAME=value or NAME: value line holds: as written, with
    quotes stripped, and without a trailing comment. With ``only_secrets``, none unless the
    setting's name or the value's shape says it is one."""
    match = _ENV_LINE.match(line)
    if not match:
        return set()
    raw = match.group("value").strip()
    values = {raw}
    parsed_scalar: str | None = None
    if raw[:1] in {'"', "'"}:
        quote = raw[0]
        # The closing quote is the first one not escaped by a backslash: K="ab\"<v>" holds ab"<v>.
        end = 1
        while end < len(raw) and raw[end] != quote:
            end += 2 if raw[end] == "\\" else 1
        inner = raw[1:end] if end < len(raw) else raw[1:]
        values.add(inner)
        unescaped = inner.replace("\\" + quote, quote).replace("\\\\", "\\")
        values.add(unescaped)
        values.update(inner.split("\\" + quote))
        if raw.find(quote, 1) > 0:
            values.add(raw[1 : raw.find(quote, 1)])  # a backslash before a closing quote
        trailing = raw[end + 1 :] if end < len(raw) else ""
        if (
            end < len(raw)
            and ("\\" + quote) not in inner
            and (not trailing or bool(re.fullmatch(r"[ \t]+#.*", trailing)))
        ):
            parsed_scalar = unescaped
    else:
        # A trailing comment starts at the first space or tab before a #; found in one pass.
        comment = re.search(r"[ \t]#", raw)
        parsed_scalar = (raw[: comment.start()] if comment else raw).strip()
        values.add(parsed_scalar)
    values = {value.strip() for value in values}
    name = match.group("name")
    if (
        only_secrets
        and parsed_scalar is not None
        and not _secret_name(name)
        and is_non_secret_target_config(name, parsed_scalar)
    ):
        return set()
    if only_secrets and not (
        _secret_name(name)
        or any(_looks_like_secret(value) for value in values)
    ):
        return set()
    # A value written on one line with \n escapes (a PEM) is logged expanded once dotenv reads it.
    for value in tuple(values):
        if any(escape in value for escape in ("\\n", "\\r", "\\t")):
            expanded = (
                value.replace("\\r\\n", "\n").replace("\\n", "\n")
                .replace("\\r", "\r").replace("\\t", "\t")
            )
            values.add(expanded)
            values.update(line.strip() for line in expanded.splitlines())
    # A secret URL's parts, since a log can print it in pieces or in its canonical form.
    named = not only_secrets or _secret_name(match.group("name"))
    for value in tuple(values):
        if "://" in value:
            values |= _url_masks(value, named=named)
    return values


_DEFAULT_PORTS = {"http": 80, "https": 443, "ws": 80, "wss": 443}


def _url_masks(value: str, *, named: bool = False) -> set[str]:
    """The parts of a URL a log may print apart from it: its token-shaped path segments (and the
    path from the first of them), its query and fragment values, its userinfo password, and the
    URL with the host lowercased and a default port dropped (as httpx logs it). With ``named``
    (the setting's name says secret), every long path segment counts as a token."""
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return set()
    masks: set[str] = set()
    tail = _webhook_tail(parts)
    if tail is not None:
        # The whole tail, with and without its slashes around it, however the log cuts it.
        masks.update({tail, tail + "/", "/" + tail})
    segments = parts.path.split("/")
    for index, segment in enumerate(segments):
        if _token_segment(segment) or (named and len(segment) >= 16):
            masks.add(segment)
            masks.add("/".join(segments[index:]))
    for field in (parts.query, parts.fragment):
        # A value on its own only when it has a secret's shape or its name says secret, so an
        # ordinary word (production, verify-full) stays readable; decoded, and percent-encoded
        # as a log prints it (an Azure SAS sig ends in %3D). The whole field is masked anyway.
        for pair in field.split("&"):
            name, _, raw = pair.partition("=")
            decoded = unquote(raw.replace("+", " "))
            if raw and (
                _secret_name(name) or _looks_like_secret(decoded) or _looks_like_secret(raw)
            ):
                masks.update({raw, decoded})
        if field:
            masks.add(field)
    if parts.query:
        masks.add(parts.path + "?" + parts.query)
    if parts.password and len(parts.password) >= MIN_MASKED_LENGTH:
        masks.update({parts.password, unquote(parts.password)})
    # A username only when it is a token (ghp_...), not an ordinary account name.
    if parts.username and _looks_like_secret(unquote(parts.username)):
        masks.update({parts.username, unquote(parts.username)})
    host = (parts.hostname or "").lower()
    if host:
        netloc = host if port in (None, _DEFAULT_PORTS.get(parts.scheme.lower())) else f"{host}:{port}"
        if "@" in parts.netloc:
            netloc = parts.netloc.rsplit("@", 1)[0] + "@" + netloc
        masks.add(urlunsplit((parts.scheme.lower(), netloc, parts.path, parts.query, parts.fragment)))
    return masks


def _json_strings(value) -> set[str]:
    if isinstance(value, str):
        return {value, *(line.strip() for line in value.splitlines())}
    items = value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
    return set().union(*(_json_strings(item) for item in items)) if items else set()


def _field_masks(text: str, name: str) -> set[str]:
    """The fields of a credentials file that is not NAME=value, since a field is printed alone:
    .pgpass (host:port:db:user:password), .netrc (whitespace-separated words) and .git-credentials
    (a URL per line, whose userinfo holds the password)."""
    kind = name.casefold().lstrip("_.")
    fields: set[str] = set()
    for line in text.splitlines():
        line = line.strip()
        if kind == "pgpass":
            fields.update(part.strip() for part in line.split(":"))
        elif kind == "netrc":
            fields.update(line.split())
        elif kind == "git-credentials":
            try:
                parts = urlsplit(line)
                fields.update(
                    unquote(field) for field in (parts.password, parts.username) if field
                )
                fields.update(field for field in (parts.password, parts.username) if field)
            except ValueError:
                pass
    return fields


def _masks_of(text: str, *, env: bool = False, names: tuple[str, ...] = ()) -> set[str]:
    """The strings to mask for one listed file. A non-env file (PEM, JSON key, credentials) is
    masked whole, by line and by value. A settings (.env) file is masked whole, and per setting
    only where the name or the value's shape says secret; a line that is not a setting is masked
    like a line of a non-env file."""
    masks = {text, text.strip()}
    for name in names:
        masks |= _field_masks(text, name)
    if not env:
        try:
            # A JSON key file: each string in it, since one is printed without its field name.
            masks |= _json_strings(json.loads(text))
        except (ValueError, RecursionError):
            pass
    for line in text.splitlines():
        if not env:
            masks.add(line.strip())
            masks |= _line_values(line)
            continue
        match = _ENV_LINE.match(line)
        if match and not _PADDED_BASE64.fullmatch(line.strip()):
            masks |= _line_values(line, only_secrets=True)
        else:
            # Not a setting (a PEM line inside a quoted value, a padded base64 line, a comment).
            masks.add(line.strip())
    return masks


def source_secret_masks(root: Path) -> frozenset[str]:
    """The contents of the files on the secret list in the source, as strings to mask in a log.

    Bounded (file size, total size, entries visited), follows no link out of the root, and judges
    each path by its own name and by where it resolves, relative to the root. Strings under
    MIN_MASKED_LENGTH are dropped. It never returns a partial set: a folder it cannot scan, a
    listed file it cannot read or that is over a bound, or a walk past the entry bound raises
    OSError, and the callers then withhold the evidence."""
    root = root.resolve()
    masks: set[str] = set()
    total = 0
    visited = 0
    stack = [root]
    while stack:
        folder = stack.pop()
        with os.scandir(folder) as entries:  # an unreadable folder raises OSError
            listing = sorted(entries, key=lambda entry: entry.name)
        for entry in listing:
            visited += 1
            if visited > _MAX_WALKED_ENTRIES:
                raise OSError("too many entries to mask the source's listed files")
            if entry.is_dir(follow_symlinks=False):
                if entry.name not in _SKIP_DIRS:
                    stack.append(Path(entry.path))
                continue
            own = Path(entry.path).relative_to(root).as_posix()
            try:
                resolved = Path(os.path.realpath(entry.path))
                if not resolved.is_relative_to(root):
                    continue
                resolved_rel = resolved.relative_to(root).as_posix()
                if not (secret_text(own) or secret_text(resolved_rel)):
                    continue
            except ValueError:
                continue
            if _is_template(entry.name) or _is_template(resolved.name):
                continue
            try:
                fd = os.open(resolved, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            except FileNotFoundError:
                continue  # a dangling link: nothing to read
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                os.close(fd)
                if stat.S_ISDIR(info.st_mode):
                    # Walk through the link's path so files inside a listed folder name (e.g. .aws -> config/aws) stay masked.
                    stack.append(Path(entry.path))
                continue  # a folder link, FIFO, or device
            with os.fdopen(fd, "rb") as stream:
                rest = _public_listed_file(
                    entry.name,
                    resolved.name,
                    stream,
                    info.st_size,
                    own=own,
                    resolved_rel=resolved_rel,
                )
                if rest is not None:
                    # Only what isn't public is masked, and only it counts against the bounds.
                    size = len(rest.encode())
                    if size > _MAX_MASKED_FILE_BYTES or total + size > _MAX_MASKED_TOTAL_BYTES:
                        raise OSError("a listed file is too large to mask")
                    total += size
                    if rest.strip():
                        masks |= _masks_of(rest, names=(entry.name, resolved.name))
                    continue
                if (
                    info.st_size > _MAX_MASKED_FILE_BYTES
                    or total + info.st_size > _MAX_MASKED_TOTAL_BYTES
                ):
                    raise OSError("a listed file is too large to mask")
                total += info.st_size
                text = stream.read(_MAX_MASKED_FILE_BYTES + 1).decode("utf-8", errors="replace")
            masks |= _masks_of(
                text,
                env=_is_env_file(entry.name) or _is_env_file(resolved.name),
                names=(entry.name, resolved.name),
            )
    return frozenset(mask for mask in masks if len(mask) >= MIN_MASKED_LENGTH)


def _claude_path_is_public(rel: str) -> tuple[bool, bool]:
    """Return ``(has_claude, safe)`` for a POSIX path relative to the source root."""
    parts = [part for part in rel.split("/") if part and part != "."]
    indices = [idx for idx, part in enumerate(parts) if part.casefold() == ".claude"]
    if not indices:
        return False, not secret_text(rel)
    for idx in indices:
        if idx + 2 >= len(parts):
            return True, False
        if parts[idx + 1].casefold() not in _PUBLIC_CLAUDE_SUBDIRS:
            return True, False
    stripped = "/".join(part for part in parts if part.casefold() != ".claude")
    return True, bool(stripped) and not secret_text(stripped)


def _is_public_claude_file(own: str, resolved_rel: str) -> bool:
    """Whether a file is listed only because it lives under a `.claude/` docs/skills subtree."""
    if not own and not resolved_rel:
        return False
    own_has, own_safe = _claude_path_is_public(own)
    res_has, res_safe = _claude_path_is_public(resolved_rel)
    return (own_has or res_has) and own_safe and res_safe


_MD_LINE_PREFIX = re.compile(r"^(?:\s*(?:[>*+-]|\d+[.)])\s+)+")
_QUOTED_KV = re.compile(
    r"""(?:"(?P<dname>[A-Za-z_][A-Za-z0-9_.-]*)"|'(?P<sname>[A-Za-z_][A-Za-z0-9_.-]*)')\s*[:=]\s*"""
    r"""(?:"(?P<dval>(?:\\.|[^"\\\r\n])+)"|'(?P<sval>(?:\\.|[^'\\\r\n])+)')"""
)


def _unwrap_md_inline(text: str) -> str:
    """Strip balanced inline Markdown code/emphasis delimiters (`` `...` ``, `` **...** ``)."""
    s = text.strip()
    while len(s) >= 2:
        if s[0] == "`" and s[-1] == "`":
            s = s[1:-1].strip()
        elif s.startswith("**") and s.endswith("**") and len(s) >= 4:
            s = s[2:-2].strip()
        else:
            break
    return s


def _claude_doc_secret_extract(stream, size: int) -> str | None:
    """Extract secret-shaped lines/tokens from a `.claude/` docs/skills file.

    Returns ``None`` (fail closed) if the file exceeds ``_MAX_PUBLIC_FILE_BYTES`` or contains a
    PEM private key block; otherwise returns only the lines/tokens that need masking so large
    public skill docs do not exhaust the byte budget while any embedded secret still gets masked.
    """
    if size > _MAX_PUBLIC_FILE_BYTES:
        return None
    text = stream.read(_MAX_PUBLIC_FILE_BYTES + 1).decode("utf-8", errors="replace")
    stream.seek(0)
    if len(text.encode("utf-8")) > _MAX_PUBLIC_FILE_BYTES:
        return None
    if _PRIVATE_KEY_HEADER.search(text):
        return None
    kept: list[str] = []
    for line in text.splitlines():
        candidate = _unwrap_md_inline(_MD_LINE_PREFIX.sub("", line))
        candidates = [line]
        if candidate != line:
            candidates.append(candidate)
        for item in candidates:
            env_match = _ENV_LINE.match(item)
            if not env_match:
                continue
            if _line_values(item, only_secrets=True):
                kept.append(item)
            raw_val = env_match.group("value").strip()
            comment = re.search(r"[ \t]#", raw_val)
            base_val = (raw_val[: comment.start()] if comment else raw_val).strip()
            unwrapped_val = _unwrap_md_inline(base_val)
            if unwrapped_val != raw_val:
                normalized = f"{env_match.group('name')}={unwrapped_val}"
                if _line_values(normalized, only_secrets=True):
                    kept.append(normalized)
        for kv_match in _QUOTED_KV.finditer(line):
            kv_name = kv_match.group("dname") or kv_match.group("sname")
            raw_kv_val = kv_match.group("dval")
            quote_char = '"'
            if raw_kv_val is None:
                raw_kv_val = kv_match.group("sval")
                quote_char = "'"
            kv_val = raw_kv_val.strip()
            unescaped_kv_val = (
                kv_val.replace(f"\\{quote_char}", quote_char).replace("\\\\", "\\")
            )
            if kv_val and (
                _secret_name(kv_name)
                or _looks_like_secret(kv_val)
                or _looks_like_secret(unescaped_kv_val)
            ):
                kept.append(f"{kv_name}={kv_val}")
                if unescaped_kv_val != kv_val:
                    kept.append(f"{kv_name}={unescaped_kv_val}")
        for match in _INLINE_SECRET_TOKEN.finditer(line):
            token = match.group("bearer") or match.group(0)
            kept.append(token)
        if "://" in line:
            for url_match in _URL_TOKEN.finditer(line):
                url = url_match.group(0).rstrip(".,);:]")
                try:
                    parts = urlsplit(url)
                except ValueError:
                    continue
                if _webhook_tail(parts) is not None or "@" in parts.netloc:
                    kept.extend(_url_masks(url, named=False))
                    kept.append(url)
    return "\n".join(kept)


def _public_listed_file(
    name: str,
    resolved_name: str,
    stream,
    size: int,
    *,
    own: str = "",
    resolved_rel: str = "",
) -> str | None:
    """What of a listed file needs masks, when part of it is public: "" for a model's tokenizer
    file, secret-shaped extracts from a `.claude/{skills,commands,agents,docs,rules}` doc file,
    or the text outside the certificates of a PEM file of certificates only (a CA bundle,
    whose comments stay masked). None for any other file, a PEM holding a key above all."""
    if _is_public_claude_file(own, resolved_rel):
        return _claude_doc_secret_extract(stream, size)
    names = {name.casefold(), resolved_name.casefold()}
    if names & _PUBLIC_TOKENIZER_NAMES:
        return ""
    if not any(n.endswith((".pem", ".crt", ".cer")) for n in names):
        return None
    if size > _MAX_PUBLIC_FILE_BYTES:
        return None
    text = stream.read(_MAX_PUBLIC_FILE_BYTES + 1).decode("utf-8", errors="replace")
    stream.seek(0)
    kinds = set(re.findall(r"-----BEGIN ([A-Z0-9 ]+)-----", text))
    if kinds != {"CERTIFICATE"}:
        return None
    return re.sub(
        r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", "", text, flags=re.DOTALL
    )


def mask_source_secrets(text: str, masks: Iterable[str]) -> str:
    """Replace each mask string with the sanitizer's placeholder, longest first, so a whole key
    is masked before its lines."""
    for mask in sorted(masks, key=len, reverse=True):
        text = text.replace(mask, _PLACEHOLDER)
    return text


# Only parts that are clearly volatile are ignored when comparing two records: times and durations,
# memory addresses, uuids and hex ids, long letter-and-digit ids and long numbers. Short numbers
# (404, 500, a line number) and names (gpt-4) are compared as written, so two different errors
# never count as copies.
_VOLATILE = re.compile(
    r"\d{4}-\d{2}-\d{2}(?:[T ]\d{1,2}:\d{2}(?::\d{2})?(?:[.,]\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?"
    r"|\b\d{1,2}:\d{2}:\d{2}(?:[.,]\d+)?\b"
    r"|\b0x[0-9a-fA-F]+\b"
    r"|\b\d{5,}\b"
    r"|\b\d+(?:\.\d+)?\s?(?:ms|s)\b"
)
# Opaque ids: hex runs that carry a digit (uuids, hashes), and letter-and-digit runs of twelve or more (job, request
# and sandbox ids). Each alternative starts only where a run starts, so a long run is scanned once, not once per
# position: the log is written by the tested agent and must not make this slow.
_OPAQUE_ID = re.compile(
    r"(?<![0-9A-Za-z-])(?=[0-9a-fA-F-]*\d)[0-9a-fA-F][0-9a-fA-F-]{7,}\b"
    r"|(?<![A-Za-z0-9])(?=[A-Za-z0-9]*\d)(?=[A-Za-z0-9]*[A-Za-z])[A-Za-z0-9]{12,}(?![A-Za-z0-9])"
)


_CHAINED = (
    "During handling of the above exception",
    "The above exception was the direct cause",
)


def _records(lines: Iterable[str]) -> list[list[str]]:
    """Split log lines into records (see ``_iter_records``)."""
    return list(_iter_records(lines))


def _iter_records(lines: Iterable[str]) -> Iterator[list[str]]:
    """Split log lines into records, one at a time: a line with its indented continuation lines, and a Python
    traceback kept whole from its header to its exception line, chained tracebacks included."""

    record: list[str] | None = None
    in_traceback = False
    # The record's last non-blank line, kept as lines arrive rather than searched for at each header.
    last_said = ""
    for line in lines:
        indented = line[:1] in (" ", "\t")
        started = False
        if line.startswith("Traceback (most recent call last)"):
            # Python prints a blank line between "...direct cause..." and the next traceback.
            if record is not None and last_said.strip().startswith(_CHAINED):
                record.append(line)
            else:
                if record is not None:
                    yield record
                record = [line]
                started = True
            in_traceback = True
        elif record is not None and (indented or not line.strip()):
            record.append(line)
        elif record is not None and line.startswith(_CHAINED):
            record.append(line)
        elif record is not None and in_traceback:
            # The exception line closes the traceback.
            record.append(line)
            in_traceback = False
        else:
            if record is not None:
                yield record
            record = [line]
            started = True
            in_traceback = False
        if line.strip():
            last_said = line
        elif started:
            last_said = ""
    if record is not None:
        yield record


def _shape(record: list[str]) -> str:
    """A record with its clearly volatile parts (times, durations, addresses, ids, long numbers) replaced, so only
    real copies share a shape."""

    # Line endings are not part of a record: the log's last line has none, and CRLF and LF are the same line.
    text = "\n".join(one.rstrip("\r\n") for one in record)
    return _OPAQUE_ID.sub("#", _VOLATILE.sub("#", text))


def _collapse_repeated_lines(text: str) -> str:
    """Collapse a record repeated back to back into its last copy, with the count of the copies before it
    above it.

    A healthy process can repeat one line many times in a row (a stream notice, a poll, a retry); left in,
    the copies push the line that explains a failure out of the retained tail. A record is a line with its
    indented continuation, and a Python traceback stays whole. Only consecutive copies collapse, with
    nothing in between: a record is never collapsed across another record, and no line is moved, so every
    record stays next to what it was written with, in any language's log format. Two records are copies when
    they differ only in clearly volatile parts: times and durations, memory addresses, uuids and hex ids,
    long ids and numbers of five or more digits. Short numbers and names are compared as written. The kept copy is the
    last one, so its time is the latest. A run collapses only when its note and kept copy are shorter than the
    run, so collapsing never makes the text longer.
    """

    return "".join(_collapsed(_iter_records(text.splitlines(keepends=True))))


# Longer than any omission note, so a run longer than its last copy and this is sure to shrink when collapsed.
_NOTE_ROOM = 96


def _collapsed(records: Iterable[list[str]]) -> Iterator[str]:
    """``_collapse_repeated_lines`` over a stream of records, holding one run's copies only while they are
    short enough that collapsing them might not pay."""

    shape: str | None = None
    count = size = 0
    last: list[str] = []
    held: list[list[str]] | None = []
    for record in chain(records, (None,)):
        # A record written again as it was is its last copy's shape, with no need to read it again.
        current = (shape if record == last else _shape(record)) if record is not None else None
        if record is not None and count and current == shape:
            count += 1
            last = record
            size += sum(map(len, record))
            if held is not None:
                held.append(record)
                if size > sum(map(len, record)) + _NOTE_ROOM:
                    held = None
            continue
        if count:
            what = "line" if len(last) == 1 else f"{len(last)} lines"
            note = f"[earlier copies of the next {what} omitted: {count - 1}]\n"
            if held is not None and len(note) + sum(map(len, last)) >= size:
                for copy in held:
                    yield from copy
            else:
                yield note
                yield from last
        if record is None:
            return
        shape, count, last = current, 1, record
        held, size = [record], sum(map(len, record))


# How far back a log is read, and how much collapsed text is kept for the retained 8 KB tail.
_SCANNED_BYTES = 16 * 1024 * 1024
_KEPT_CHARS = 64 * 1024
_BACK_CHUNK = 64 * 1024
# How far before the window a repeated record is followed back; past it the plain window is read.
_MAX_BACK_SCAN_BYTES = 256 * 1024 * 1024


def _lines_before(stream, position: int, floor: int = 0) -> Iterator[tuple[str, int]]:
    """The log's lines that end at byte ``position`` (exclusive) and start at or after ``floor``, last first, each
    with where it starts; read back in chunks, a line split across two chunks carried to the next."""
    carry = b""
    while position > floor:
        size = min(_BACK_CHUNK, position - floor)
        position -= size
        stream.seek(position)
        buffer = stream.read(size) + carry
        pieces = buffer.split(b"\n")
        # The first piece may begin in an earlier chunk.
        carry = pieces[0]
        end = position + len(buffer)
        for piece in reversed(pieces[1:]):
            begins = end - len(piece)
            yield piece.decode("utf-8", errors="replace"), begins
            end = begins - 1
    if carry and position == 0:
        yield carry.decode("utf-8", errors="replace"), 0


def _continues(line: str) -> bool:
    """A line that belongs to the record before it rather than starting one (see ``_iter_records``)."""
    return line[:1] in (" ", "\t") or not line.strip() or line.startswith(_CHAINED)


def _one_record(lines: list[str]) -> bool:
    return sum(1 for _ in _iter_records(lines)) == 1


def _scan_start(stream, size: int) -> int:
    """Where to start reading: the last _SCANNED_BYTES, moved back past any run of one record that reaches into it
    (it collapses to one note, so whatever came before it, the error that started it say, is kept). Records are
    told apart as ``_iter_records`` does, so a repeated record of several lines extends the scan like one line."""
    offset = max(0, size - _SCANNED_BYTES)
    if not offset:
        return 0
    stream.seek(offset)
    stream.readline()
    # The first record that starts inside the window: skip the continuation lines of one that began before it.
    while True:
        start = stream.tell()
        raw = stream.readline()
        if not raw:
            return offset
        header = raw.decode("utf-8", errors="replace")
        if not _continues(header):
            break
    first = [header]
    while True:
        mark = stream.tell()
        raw = stream.readline()
        line = raw.decode("utf-8", errors="replace")
        if not raw or not _continues(line):
            stream.seek(mark)
            break
        first.append(line)
    if not _one_record(first):
        return max(0, start - _KEPT_CHARS)
    shape = _shape(first)
    # Back from it, a record at a time: continuation lines gather until the line that starts their record.
    floor = max(0, offset - _MAX_BACK_SCAN_BYTES)
    pending: list[str] = []
    for line, begins in _lines_before(stream, start - 1, floor):
        text = line + "\n"
        if _continues(text):
            pending.append(text)
            continue
        record = [text, *reversed(pending)]
        pending = []
        if _shape(record) != shape or not _one_record(record):
            break
        start = begins
    else:
        if floor:
            # The run reaches back further than is followed: read the plain window.
            return offset
    return max(0, start - _KEPT_CHARS)


def retain_process_log(
    path: Path, *, work: Path, destination: Path, secrets: Mapping[str, str] | None
) -> None:
    relative = path.relative_to(work)
    fd = os.open(work, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in relative.parts[:-1]:
            child = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd
            )
            os.close(fd)
            fd = child
        log_fd = os.open(
            relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd
        )
        with os.fdopen(log_fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                return
            offset = _scan_start(stream, info.st_size)
            stream.seek(offset)
            if offset:
                # Drop the incomplete first record, including any split credential.
                stream.readline()
            # Collapse as the log streams by, before redacting (a redacted value can split lines that differ
            # only in digits), keeping the last _KEPT_CHARS of the collapsed text in whole records: a root
            # error followed by any amount of one repeated line survives, in bounded memory.
            kept: deque[str] = deque()
            held = 0
            lines = (
                piece
                for raw in stream
                for piece in raw.decode("utf-8", "replace").splitlines(True)
            )
            for piece in _collapsed(_iter_records(lines)):
                kept.append(piece)
                held += len(piece)
                while held > _KEPT_CHARS and len(kept) > 1:
                    held -= len(kept.popleft())
        # All of the kept text is redacted before its tail is taken.
        text = sanitize_diagnostic("".join(kept), secrets, limit=sys.maxsize)[-8192:]
        if not text:
            return
        destination.mkdir(parents=True, exist_ok=True, mode=0o700)
        destination_fd = os.open(
            destination, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        )
        try:
            try:
                os.mkdir("process-logs", mode=0o700, dir_fd=destination_fd)
            except FileExistsError:
                pass
            root_fd = os.open(
                "process-logs",
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                dir_fd=destination_fd,
            )
            try:
                name = "-".join(relative.parts[:-1])
                target = f"{name}-{uuid.uuid4().hex}.log"
                out = os.open(
                    target,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=root_fd,
                )
                with os.fdopen(out, "w") as stream:
                    stream.write(text)
            finally:
                os.close(root_fd)
        finally:
            os.close(destination_fd)
    finally:
        os.close(fd)


async def upload_process_logs(root: Path, adapter, **kwargs) -> None:
    from .outbound import ArtifactKind

    directory = root / "process-logs"
    if not directory.is_dir() or directory.is_symlink():
        return
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for name in sorted(os.listdir(fd)):
            if not name.endswith(".log"):
                continue
            log_fd = os.open(
                name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd
            )
            with os.fdopen(log_fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size > 32768:
                    continue
                body = stream.read(32768)
            await adapter.upload_artifact(
                name.encode() + b"\n" + body, kind=ArtifactKind.LOG, **kwargs
            )
    finally:
        os.close(fd)


def retained_process_evidence(
    directory: Path,
    before: set[Path],
    secrets,
    *,
    process_name: str | None = None,
    masks: Iterable[str] = (),
) -> str:
    """Read only bounded, sanitized logs retained by the current validation attempt."""
    if not directory.is_dir() or directory.is_symlink():
        return ""
    pieces = []
    remaining = 12000
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for name in sorted(os.listdir(fd)):
            if not name.endswith(".log") or directory / name in before:
                continue
            if process_name is not None and not re.fullmatch(
                rf"worlds-w\d+-{re.escape(process_name)}-[0-9a-f]{{32}}\.log", name
            ):
                continue
            try:
                log_fd = os.open(
                    name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd
                )
            except OSError:
                continue
            with os.fdopen(log_fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size > 32768:
                    continue
                text = mask_source_secrets(
                    sanitize_diagnostic(
                        stream.read(32768).decode("utf-8", errors="replace"),
                        secrets,
                        limit=32768,
                    ),
                    masks,
                )
            piece = (
                mask_source_secrets(sanitize_diagnostic(name, secrets), masks) + "\n" + text
            )[:remaining]
            pieces.append(piece)
            remaining -= len(piece)
            if not remaining:
                break
    finally:
        os.close(fd)
    return "\n".join(pieces)[:12000]
