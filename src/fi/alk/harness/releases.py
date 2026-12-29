"""Environment releases, suite releases, agent bindings and run manifests.

The normative text is `api_contracts/harness/environment-releases.md` in the platform repository.
This module is its only sealer and verifier: producers call it and nobody reimplements a digest,
for the same reason `bundle_v2.seal_bundle_v2` is the only bundle sealer.

An environment release is a world (the existing `world.snapshot` layout, so `restore` and `prove`
work on it unchanged), its canonical tool definitions and its policy. A suite release is a set of
scenario folders proved against exactly one environment digest. Sealing a suite runs every
scenario's proof itself; a suite whose scenarios were not executed against its environment
cannot be sealed.
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import errno
import functools
import hashlib
import html
import importlib.metadata
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    SerializerFunctionWrapHandler,
    ValidationError,
    field_validator,
    model_serializer,
    model_validator,
)

from .bindings import AgentTool, ToolBinding, binding_problems
from .bundle import _safe_relative
from .bundle_v2 import (
    BundleFileV2,
    CapabilityProtocol,
    CapabilityV2,
    ProcessUser,
    ReadinessProbeV2,
    SourceProcess,
    StartedCheck,
    _canonical_json,
)
from .mcp_stdio_plan import (
    STDIO_PLAN_ENV,
    WORLD_MCP_URL_ENV,
    StdioPlan,
    config_folders,
    is_python_language,
    plan_process_stdio_servers,
    server_only_environment,
)
from .provider_import import ProfileCleaningRule

ENVIRONMENT_RELEASE_SCHEMA = "futureagi.environment-release.v1"
SUITE_RELEASE_SCHEMA = "futureagi.suite-release.v1"
AGENT_BINDING_SCHEMA = "futureagi.agent-binding.v1"
RUN_MANIFEST_SCHEMA = "futureagi.run-manifest.v1"

ENVIRONMENT_MANIFEST = "release.json"
SUITE_MANIFEST = "suite.json"
TOOLS = "tools.json"
POLICY = "policy.json"
SERVERS = "servers.json"
SITE = "site"
SITE_MANIFEST = "site.json"
SITE_ROUTES = "site_routes.json"
REPLAY = "replay"
WORLD = "world"
PROOFS = "proofs.json"
# The platform creates a suite's scenario records from this, exactly as the guest's provision
# request would describe them (`scenario_source._presented`), without re-deriving the mapping.
PROVISION = "provision.json"
# The suite's train/test split, decided once at the suite root (`suite_splits`).
SPLITS = "splits.json"
SCENARIOS = "scenarios"
SUB_GOALS = "sub_goals.json"

# Configurable parameters live in the world store, so a handler reads them through the same `db`
# it reads everything else from. Defaults are sealed with the environment; a suite's policy
# profile overwrites them before any scenario's setup runs, in proofs and in runs alike.
POLICY_TABLE = "environment_policy"
WORLD_IMPLEMENTATION = "environment"

_DIGEST_PATTERN = r"^sha256:[0-9a-f]{64}$"
_SLUG_PATTERN = r"^[a-z][a-z0-9_]*$"
# What MCP, Claude and OpenAI-style function calling all accept: an integration's own tool
# names such as Notion's `notion-search` stay exact. Dots are MCP-legal but not model-legal.
_TOOL_NAME_PATTERN = r"^[A-Za-z_][A-Za-z0-9_-]{0,63}$"
_UNSEALED = "sha256:" + "0" * 64
_STRAY_NAMES = {".DS_Store", "__pycache__"}
_STRAY_SUFFIXES = (".pyc", ".pyo")


class ReleaseError(RuntimeError):
    """A release, binding or manifest is malformed, tampered with, or breaks a contract rule."""

    def __init__(self, code: str, detail: str, *, retryable: bool = False) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail
        self.retryable = retryable


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DigestRef(_Strict):
    digest: str = Field(pattern=_DIGEST_PATTERN)


class ReleaseRef(DigestRef):
    name: str = Field(pattern=_SLUG_PATTERN)


# --- environment contents ------------------------------------------------------------------------


class ToolDefinition(_Strict):
    name: str = Field(pattern=_TOOL_NAME_PATTERN)
    description: str = Field(min_length=1)
    parameters: dict[str, JsonValue]
    mutates_state: bool
    returns: dict[str, JsonValue] | None = None

    @field_validator("parameters")
    @classmethod
    def _object_schema(cls, value: dict[str, JsonValue]) -> dict[str, JsonValue]:
        if value.get("type") != "object":
            raise ValueError("parameters must be a JSON Schema object")
        return _json_schema(value, "parameters")

    @field_validator("returns")
    @classmethod
    def _returns_schema(
        cls, value: dict[str, JsonValue] | None
    ) -> dict[str, JsonValue] | None:
        return value if value is None else _json_schema(value, "returns")


def _json_schema(value: dict[str, JsonValue], label: str) -> dict[str, JsonValue]:
    """A tool's schemas are what an MCP client reads from tools/list, so they must be valid
    JSON Schema: a type such as "str" or "int" is a Python name, not a schema type, and a strict
    client rejects the whole tool list over it."""
    try:
        Draft202012Validator.check_schema(value)
    except SchemaError as exc:
        where = "/".join(str(part) for part in exc.path) or "the root"
        raise ValueError(
            f"{label} is not valid JSON Schema at {where}: {exc.message}. Types are "
            "string, integer, number, boolean, array, object or null."
        ) from None
    return value


class DatabaseReader(_Strict):
    """Read access to these world tables through the reader role, nothing else."""

    tables: list[str] = Field(min_length=1)


ATTACHED = "attached"


class ServerAttach(_Strict):
    database_reader: DatabaseReader | None = None
    # A folder of the release under `attached/`, the only one the server may read.
    directory: str | None = None


class AttachedServer(_Strict):
    """One MCP server from `mcp_servers.REGISTRY`, started fresh in every world. Its allowed
    `tools` reach the agent as `<id>__<tool>`."""

    id: str = Field(pattern=_SLUG_PATTERN)
    server: str
    tools: list[str] = Field(min_length=1)
    attach: ServerAttach = Field(default_factory=ServerAttach)

    def tool_names(self) -> list[str]:
        return [f"{self.id}__{tool}" for tool in self.tools]


def load_servers(root: Path) -> list[AttachedServer]:
    """The release's `servers.json`; an environment without one attaches nothing."""
    path = Path(root) / SERVERS
    if not path.is_file():
        return []
    raw = _read_json(path, "environment_servers_invalid")
    if not isinstance(raw, list):
        raise ReleaseError("environment_servers_invalid", f"{SERVERS} must be a list")
    return [
        _validated(AttachedServer, item, "environment_servers_invalid") for item in raw
    ]


def attached_tool_names(root: Path) -> set[str]:
    return {name for server in load_servers(root) for name in server.tool_names()}


def _check_servers(root: Path, tools: Sequence[ToolDefinition]) -> None:
    if problems := server_problems(
        load_servers(root), Path(root), tools, Path(root) / WORLD / "world.sqlite"
    ):
        raise ReleaseError("environment_servers_invalid", "; ".join(problems))


_SITE_HOST_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_SITE_HOST_PATTERN = re.compile(
    rf"^{_SITE_HOST_LABEL}(?:\.{_SITE_HOST_LABEL})+$", re.ASCII
)
# RFC 2606 non-resolving TLDs only (never .localhost, which resolves to loopback).
_RESERVED_SITE_TLDS = frozenset({"test", "example", "invalid"})
_SITE_BINARY_EXTENSIONS = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".ico",
        ".avif",
        ".woff",
        ".woff2",
        ".ttf",
        ".otf",
        ".eot",
    }
)
_SITE_JS_EXTENSIONS = frozenset({".js", ".mjs", ".cjs"})
_SITE_MARKUP_EXTENSIONS = frozenset({".html", ".htm", ".svg", ".xml", ".xhtml"})
_SITE_EXTERNAL_SCHEME = re.compile(
    r"\b(https?|wss?):[/\\]{2,}([^\s\"'`<>()]+)", re.IGNORECASE | re.ASCII
)
_SITE_PROTOCOL_RELATIVE_JS = re.compile(
    r"""['"`]\s*(?:/[/\\]+|\\/)([^\s"'`<>()]+)""",
    re.ASCII,
)
_SITE_PROTOCOL_RELATIVE_MARKUP = re.compile(
    r"""(?:^|[\s"'`(=,])(?:/[/\\]+|\\/)([^\s"'`<>()]+)""",
    re.ASCII,
)
_SITE_API_CALL = re.compile(r"/api/([A-Za-z_][A-Za-z0-9_-]*)")
_SITE_SEED_PREVIEW_ROWS = 20
_SITE_RUNTIME_TABLES = frozenset({"clock", "session_caller", "current_actor"})


def _check_site_url_authority(raw_url: str, *, own_host: str, rel: str) -> None:
    """Refuse any URL whose authority is not `own_host` (including userinfo, IPv6, percent-encoding)."""
    try:
        parsed = urlsplit(raw_url)
    except ValueError as exc:
        raise ReleaseError(
            "site_external_reference",
            f"{rel}: malformed URL {raw_url!r} is forbidden in a simulated site",
        ) from exc
    netloc = parsed.netloc
    if (
        not netloc
        or parsed.username is not None
        or parsed.password is not None
        or "@" in netloc
        or "[" in netloc
        or "]" in netloc
        or "%" in netloc
        or "\\" in netloc
        or not parsed.hostname
        or parsed.hostname.lower() != own_host
    ):
        raise ReleaseError(
            "site_external_reference",
            f"{rel}: external URL authority {netloc!r} is forbidden in a simulated site",
        )


class SiteManifest(_Strict):
    """A simulated website packaged inside an environment release (`site.json`)."""

    host: str = Field(min_length=1)
    name: str = Field(min_length=1)
    kind: str = Field(min_length=1)
    version: str = Field(min_length=1)
    pages: list[str] = Field(min_length=1)
    seed_label: str = Field(min_length=1)
    reset_method: str = Field(min_length=1)
    changes: str = ""

    @field_validator("pages")
    @classmethod
    def _page_paths(cls, value: list[str]) -> list[str]:
        for page in value:
            if not isinstance(page, str) or not page.startswith("/"):
                raise ValueError(f"page route must start with '/': {page!r}")
        return value


def validate_site_host(host: str) -> str:
    """Validate that a simulated site host is a single hostname under a reserved TLD."""
    if not isinstance(host, str) or not host or host != host.strip():
        raise ReleaseError(
            "site_host_invalid",
            f"simulated site host {host!r} must be a single hostname under a reserved TLD "
            f"({', '.join('.' + t for t in sorted(_RESERVED_SITE_TLDS))})",
        )
    normalized = host.lower()
    if (
        len(normalized) > 253
        or _SITE_HOST_PATTERN.fullmatch(normalized) is None
        or normalized.rsplit(".", 1)[-1] not in _RESERVED_SITE_TLDS
    ):
        raise ReleaseError(
            "site_host_invalid",
            f"simulated site host {host!r} must be a single hostname under a reserved TLD "
            f"({', '.join('.' + t for t in sorted(_RESERVED_SITE_TLDS))})",
        )
    return normalized


def is_site_release(root: Path) -> bool:
    """Whether `root` packages a simulated website (`site.json`)."""
    return (Path(root) / SITE_MANIFEST).is_file()


def load_site_manifest(root: Path) -> SiteManifest | None:
    """Load and validate `site.json` beside `site/index.html`, or None for a non-site release."""
    root = Path(root)
    manifest_path = root / SITE_MANIFEST
    site_dir = root / SITE
    if not manifest_path.is_file():
        if site_dir.exists():
            raise ReleaseError(
                "environment_site_invalid",
                f"{SITE}/ is present without {SITE_MANIFEST}",
            )
        return None
    raw = _read_json(manifest_path, "environment_site_invalid")
    if isinstance(raw, dict) and isinstance(raw.get("host"), str):
        validate_site_host(raw["host"])
    site = _validated(SiteManifest, raw, "environment_site_invalid")
    validate_site_host(site.host)
    if not site_dir.is_dir() or not (site_dir / "index.html").is_file():
        raise ReleaseError(
            "environment_site_invalid",
            f"{SITE_MANIFEST} requires {SITE}/index.html",
        )
    return site


def _check_site(root: Path, tools: Sequence[ToolDefinition]) -> SiteManifest | None:
    """Validate `site.json` and scan static site assets (defense-in-depth alongside runtime CSP and egress)."""
    site = load_site_manifest(root)
    if site is None:
        return None
    own_host = site.host.lower()
    known_tools = {tool.name for tool in tools}
    site_dir = Path(root) / SITE
    for path in sorted(site_dir.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            raise ReleaseError(
                "environment_site_invalid",
                f"{rel}: symlinks are forbidden inside {SITE}/",
            )
        if not path.is_file():
            continue
        if _is_stray(path.relative_to(root)):
            continue
        suffix = path.suffix.lower()
        if suffix in _SITE_BINARY_EXTENSIONS:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise ReleaseError(
                "site_external_reference",
                f"{rel}: non-UTF-8 text asset cannot be verified for external references",
            ) from exc
        views = [text]
        if suffix in _SITE_MARKUP_EXTENSIONS:
            unescaped = html.unescape(text)
            if unescaped != text:
                views.append(unescaped)
        proto_pattern = (
            _SITE_PROTOCOL_RELATIVE_JS
            if suffix in _SITE_JS_EXTENSIONS
            else _SITE_PROTOCOL_RELATIVE_MARKUP
        )
        for content in views:
            for match in _SITE_EXTERNAL_SCHEME.finditer(content):
                scheme = match.group(1).lower()
                rest = match.group(2).lstrip("/\\")
                if not rest:
                    raise ReleaseError(
                        "site_external_reference",
                        f"{rel}: malformed external URL {match.group(0)!r} is forbidden in a simulated site",
                    )
                _check_site_url_authority(
                    f"{scheme}://{rest}", own_host=own_host, rel=rel
                )
            for match in proto_pattern.finditer(content):
                target = match.group(1).lstrip("/\\")
                if not target:
                    continue
                _check_site_url_authority(
                    "http://" + target, own_host=own_host, rel=rel
                )
        for match in _SITE_API_CALL.finditer(text):
            tool_name = match.group(1)
            if tool_name not in known_tools:
                raise ReleaseError(
                    "site_tool_unknown",
                    f"{rel}: /api/{tool_name} is not declared in {TOOLS}",
                )
    return site


_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$", re.ASCII)
_FILE_HASH_CHUNK_BYTES = 1024 * 1024
_REQUIRED_REPLAY_TABLES = frozenset({"exchanges", "spa_shells", "stubs"})


def _hash_file_streaming(path: Path) -> tuple[str, int]:
    """Compute ``(sha256_hex, size_bytes)`` reading 1 MiB chunks."""
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(_FILE_HASH_CHUNK_BYTES), b""):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _check_replay(root: Path) -> dict[str, Any] | None:
    """Validate an environment release's sealed ``replay/`` archive."""
    from .replay_server import build_csp
    from .url_gym.replay_archive import (
        REPLAY_ARCHIVE_SCHEMA,
        REPLAY_MAX_BYTES,
        validate_replay_aliases,
    )

    root = Path(root)
    replay_dir = root / REPLAY
    if not replay_dir.exists() and not replay_dir.is_symlink():
        return None
    if replay_dir.is_symlink() or not replay_dir.is_dir():
        raise ReleaseError(
            "environment_replay_invalid",
            f"{REPLAY} must be a regular directory",
        )

    total_bytes = 0
    for dirpath, dirnames, filenames in os.walk(replay_dir, followlinks=False):
        base = Path(dirpath)
        for name in sorted(dirnames):
            item = base / name
            rel = item.relative_to(root).as_posix()
            if item.is_symlink():
                raise ReleaseError(
                    "environment_replay_invalid",
                    f"{rel}: symlinks are forbidden inside {REPLAY}/",
                )
        for name in sorted(filenames):
            item = base / name
            rel = item.relative_to(root).as_posix()
            if item.is_symlink():
                raise ReleaseError(
                    "environment_replay_invalid",
                    f"{rel}: symlinks are forbidden inside {REPLAY}/",
                )
            st = item.lstat()
            if not stat.S_ISREG(st.st_mode):
                raise ReleaseError(
                    "environment_replay_invalid",
                    f"{rel}: non-regular files are forbidden inside {REPLAY}/",
                )
            total_bytes += st.st_size

    if total_bytes > REPLAY_MAX_BYTES:
        raise ReleaseError(
            "replay_archive_too_large",
            f"{REPLAY}/ size {total_bytes} exceeds limit {REPLAY_MAX_BYTES}",
        )

    manifest_path = replay_dir / "manifest.json"
    manifest = _read_json(manifest_path, "environment_replay_invalid")
    if not isinstance(manifest, dict):
        raise ReleaseError(
            "environment_replay_invalid",
            f"{REPLAY}/manifest.json must be a JSON object",
        )
    if manifest.get("schema_version") != REPLAY_ARCHIVE_SCHEMA:
        raise ReleaseError(
            "environment_replay_invalid",
            f"{REPLAY}/manifest.json schema_version must be {REPLAY_ARCHIVE_SCHEMA!r}, "
            f"got {manifest.get('schema_version')!r}",
        )

    index_path = replay_dir / "index.sqlite"
    pack_path = replay_dir / "blobs.pack"
    if not index_path.is_file():
        raise ReleaseError(
            "environment_replay_invalid", f"{REPLAY}/index.sqlite is missing"
        )
    if not pack_path.is_file():
        raise ReleaseError(
            "environment_replay_invalid", f"{REPLAY}/blobs.pack is missing"
        )

    declared_index = manifest.get("index_sha256")
    declared_pack = manifest.get("pack_sha256")
    if not isinstance(declared_index, str) or not _SHA256_HEX_RE.fullmatch(
        declared_index
    ):
        raise ReleaseError(
            "environment_replay_invalid",
            f"{REPLAY}/manifest.json index_sha256 must be 64 lowercase hex chars",
        )
    if not isinstance(declared_pack, str) or not _SHA256_HEX_RE.fullmatch(
        declared_pack
    ):
        raise ReleaseError(
            "environment_replay_invalid",
            f"{REPLAY}/manifest.json pack_sha256 must be 64 lowercase hex chars",
        )

    actual_index, _ = _hash_file_streaming(index_path)
    if actual_index != declared_index:
        raise ReleaseError(
            "environment_replay_invalid",
            f"{REPLAY}/index.sqlite sha256 mismatch: declared {declared_index}, "
            f"computed {actual_index}",
        )
    actual_pack, _ = _hash_file_streaming(pack_path)
    if actual_pack != declared_pack:
        raise ReleaseError(
            "environment_replay_invalid",
            f"{REPLAY}/blobs.pack sha256 mismatch: declared {declared_pack}, "
            f"computed {actual_pack}",
        )

    conn: sqlite3.Connection | None = None
    try:
        sqlite_uri = f"{index_path.resolve().as_uri()}?mode=ro&immutable=1"
        conn = sqlite3.connect(sqlite_uri, uri=True)
        integrity_rows = conn.execute("PRAGMA integrity_check").fetchall()
        if integrity_rows != [("ok",)]:
            raise ReleaseError(
                "environment_replay_invalid",
                f"{REPLAY}/index.sqlite failed integrity_check: {integrity_rows!r}",
            )
        tables = {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        missing_tables = sorted(_REQUIRED_REPLAY_TABLES - tables)
        if missing_tables:
            raise ReleaseError(
                "environment_replay_invalid",
                f"{REPLAY}/index.sqlite missing required tables: {missing_tables}",
            )
    except sqlite3.Error as exc:
        raise ReleaseError(
            "environment_replay_invalid",
            f"{REPLAY}/index.sqlite unreadable or corrupt: {exc}",
        ) from exc
    finally:
        if conn is not None:
            conn.close()

    try:
        build_csp(manifest)
    except ValueError as exc:
        raise ReleaseError(
            "environment_replay_invalid",
            f"{REPLAY}/manifest.json invalid CSP: {exc}",
        ) from exc

    aliases = manifest.get("site_host_aliases")
    if aliases is not None:
        canonical_host = str(manifest.get("canonical_host") or "").strip().lower()
        site = load_site_manifest(root)
        if site is not None:
            if canonical_host and canonical_host != site.host.lower():
                raise ReleaseError(
                    "environment_replay_invalid",
                    f"{REPLAY}/manifest.json canonical_host {canonical_host!r} "
                    f"does not match site.json host {site.host.lower()!r}",
                )
            canonical_host = site.host.lower()
        manifest_origins = {
            str(item.get("host") or "").strip().lower()
            for item in (manifest.get("origins") or ())
            if isinstance(item, Mapping) and item.get("host")
        }
        validate_replay_aliases(
            aliases,
            canonical_host,
            manifest_origins=manifest_origins,
        )

    return manifest


def _check_site_routes(root: Path, tools: Sequence[ToolDefinition]) -> None:
    """Validate ``site_routes.json`` and ``replay/manifest.json`` ``write_overlay[]``."""
    from .url_gym.route_aliases import RouteAliasError, parse_route_aliases

    root = Path(root)
    known_tools = {tool.name for tool in tools}

    routes_path = root / SITE_ROUTES
    if routes_path.is_file():
        raw_routes = _read_json(routes_path, "environment_site_routes_invalid")
        try:
            parse_route_aliases(raw_routes, known_tools=known_tools)
        except RouteAliasError as exc:
            raise ReleaseError("environment_site_routes_invalid", str(exc)) from exc

    replay_manifest_path = root / REPLAY / "manifest.json"
    if replay_manifest_path.is_file():
        manifest = _read_json(replay_manifest_path, "environment_replay_invalid")
        if isinstance(manifest, Mapping) and manifest.get("write_overlay") is not None:
            try:
                parse_route_aliases(
                    manifest["write_overlay"], known_tools=known_tools
                )
            except RouteAliasError as exc:
                raise ReleaseError(
                    "environment_site_routes_invalid",
                    f"replay write_overlay invalid: {exc}",
                ) from exc


def _site_seed_preview(database: Path) -> list[dict[str, Any]]:
    """Per-table seed preview (name, row count, columns, first 20 rows) for `metadata.site`."""
    if not database.is_file():
        return []
    connection = sqlite3.connect(database)
    try:
        tables = [
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
            )
            if not row[0].startswith(("_", "sqlite_"))
            and row[0] != POLICY_TABLE
            and row[0] not in _SITE_RUNTIME_TABLES
        ]
        previews: list[dict[str, Any]] = []
        for table in tables:
            info = connection.execute(f'PRAGMA table_info("{table}")').fetchall()
            columns = [str(col[1]) for col in info]
            pk_cols = [
                str(col[1]) for col in sorted(info, key=lambda c: c[5]) if col[5] > 0
            ]
            order = (
                " ORDER BY " + ", ".join(f'"{col}"' for col in pk_cols)
                if pk_cols
                else ""
            )
            row_count = int(
                connection.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
            )
            rows = [
                dict(zip(columns, row, strict=True))
                for row in connection.execute(
                    f'SELECT * FROM "{table}"{order} LIMIT {_SITE_SEED_PREVIEW_ROWS}'
                ).fetchall()
            ]
            previews.append(
                {
                    "name": table,
                    "rows": row_count,
                    "columns": columns,
                    "preview": rows,
                }
            )
        return previews
    finally:
        connection.close()


def server_problems(
    servers: Sequence[AttachedServer],
    root: Path,
    tools: Sequence[ToolDefinition],
    world_database: Path,
) -> list[str]:
    """What is wrong with attaching `servers` to the environment at `root` whose own tools are
    `tools` and whose world is `world_database`, one line each."""
    from .mcp_servers import DATABASE_READER, DIRECTORY, REGISTRY

    problems: list[str] = []
    if repeated := sorted(
        name
        for name, count in Counter(server.id for server in servers).items()
        if count > 1
    ):
        problems.append(f"duplicate server ids: {repeated}")
    native = {tool.name for tool in tools}
    world_tables = set(_parent_tables(world_database))
    for server in servers:
        registered = REGISTRY.get(server.server)
        if registered is None:
            problems.append(
                f"{server.id}: unknown server {server.server!r}; "
                f"known: {', '.join(sorted(REGISTRY))}"
            )
            continue
        if writes := sorted(set(server.tools) - registered.attachable):
            problems.append(
                f"{server.id}: not attachable (only read-only tools are): {writes}; "
                f"attachable: {sorted(registered.attachable)}"
            )
        if clashes := sorted(set(server.tool_names()) & native):
            problems.append(f"{server.id}: tool names clash with {clashes}")
        # The agent sees `<id>__<tool>` as a tool name; one it cannot be offered as fails only
        # when a world starts, far from the release that listed it.
        if invalid := sorted(
            name
            for name in server.tool_names()
            if not re.fullmatch(_TOOL_NAME_PATTERN, name)
        ):
            problems.append(f"{server.id}: not valid tool names: {invalid}")
        if repeated := sorted(
            name for name, count in Counter(server.tools).items() if count > 1
        ):
            problems.append(f"{server.id}: tools listed twice: {repeated}")
        reader = server.attach.database_reader
        if reader is not None:
            if DATABASE_READER not in registered.attach:
                problems.append(
                    f"{server.id}: {server.server} takes no database reader"
                )
            for table in reader.tables:
                if table not in world_tables:
                    problems.append(f"{server.id}: no world table {table!r}")
                elif table.startswith("_alk_") or table == POLICY_TABLE:
                    problems.append(f"{server.id}: {table} is internal")
        directory = server.attach.directory
        if directory is not None:
            if DIRECTORY not in registered.attach:
                problems.append(f"{server.id}: {server.server} takes no directory")
            path = Path(directory)
            if (
                path.is_absolute()
                or ".." in path.parts
                or path.parts[:1] != (ATTACHED,)
                or not (Path(root) / path).is_dir()
            ):
                problems.append(
                    f"{server.id}: directory must be a folder of the release under {ATTACHED}/"
                )
        if DIRECTORY in registered.attach and directory is None:
            problems.append(f"{server.id}: {server.server} needs a directory")
    return problems


def reader_grants_sql(environment_root: Path) -> str:
    """The seed lines that let the reader role SELECT the tables attached servers read. They run
    in the template database, so every world cloned from it keeps them."""
    from .mcp_servers import READER_ROLE

    tables = sorted(
        {
            table
            for server in load_servers(environment_root)
            if server.attach.database_reader is not None
            for table in server.attach.database_reader.tables
        }
    )
    if not tables:
        return ""
    return (
        # A hosted seed's login makes no role: the harness has made this one by then.
        "DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = "
        f"'{READER_ROLE}') THEN CREATE ROLE {READER_ROLE} NOLOGIN; END IF; "
        "EXCEPTION WHEN duplicate_object OR unique_violation THEN NULL; END $$;\n"
        + "".join(f'GRANT SELECT ON "{table}" TO {READER_ROLE};\n' for table in tables)
    )


class RuleClass(str, Enum):
    SYSTEM_INVARIANT = "system_invariant"
    CONFIGURABLE_ENVIRONMENT_POLICY = "configurable_environment_policy"
    AGENT_POLICY = "agent_policy"


_PARAMETER_TYPES: dict[str, tuple[type, ...]] = {
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
}


def _matches(kind: str, value: Any) -> bool:
    if kind != "boolean" and isinstance(value, bool):
        return False
    return isinstance(value, _PARAMETER_TYPES[kind])


class PolicyParameter(_Strict):
    type: Literal["string", "integer", "number", "boolean"]
    default: JsonValue
    allowed: list[JsonValue] | None = None

    @model_validator(mode="after")
    def _default_is_valid(self) -> "PolicyParameter":
        self.check(self.default, label="default")
        return self

    def check(self, value: Any, *, label: str) -> None:
        if not _matches(self.type, value):
            raise ValueError(f"{label} {value!r} is not a {self.type}")
        if self.allowed is not None and value not in self.allowed:
            raise ValueError(f"{label} {value!r} is not one of {self.allowed}")


class PolicyRule(_Strict):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    id: str = Field(pattern=_SLUG_PATTERN)
    text: str = Field(min_length=1)
    rule_class: RuleClass = Field(alias="class")
    parameters: dict[str, PolicyParameter] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _parameters_are_configuration(self) -> "PolicyRule":
        if (
            self.parameters
            and self.rule_class is not RuleClass.CONFIGURABLE_ENVIRONMENT_POLICY
        ):
            raise ValueError(
                f"rule {self.id}: only configurable_environment_policy rules take parameters"
            )
        return self


class Policy(_Strict):
    rules: list[PolicyRule]

    @model_validator(mode="after")
    def _unique(self) -> "Policy":
        rules = Counter(rule.id for rule in self.rules)
        parameters = Counter(name for rule in self.rules for name in rule.parameters)
        repeated = sorted(
            [name for name, count in rules.items() if count > 1]
            + [name for name, count in parameters.items() if count > 1]
        )
        if repeated:
            raise ValueError(f"duplicate rule or parameter names: {repeated}")
        return self

    def parameters(self) -> dict[str, PolicyParameter]:
        return {
            name: parameter
            for rule in self.rules
            for name, parameter in rule.parameters.items()
        }

    def rule_ids(self, rule_class: RuleClass) -> set[str]:
        return {rule.id for rule in self.rules if rule.rule_class is rule_class}


class HandlerMode(str, Enum):
    ENVIRONMENT = "environment"
    CUSTOMER_SOURCE = "customer_source"
    CUSTOMER_SPEC = "customer_spec"


class HandlerEntry(_Strict):
    mode: HandlerMode


@functools.lru_cache(maxsize=1)
def _current_alk_build_provenance() -> dict[str, str | None]:
    """Resolve current ALK git revision and build identifier for suite/env provenance (RC-15)."""
    git_rev: str | None = None
    for env_key in ("ALK_GIT_REV", "GIT_COMMIT", "SOURCE_COMMIT"):
        raw = str(os.environ.get(env_key) or "").strip()
        if raw:
            git_rev = raw[:40]
            break
    if git_rev is None:
        try:
            proc = subprocess.run(
                ["git", "rev-parse", "--short=12", "HEAD"],
                cwd=str(Path(__file__).resolve().parent),
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
            out = (proc.stdout or "").strip()
            if proc.returncode == 0 and out:
                git_rev = out[:40]
        except Exception:  # noqa: BLE001
            git_rev = None

    build_id = str(os.environ.get("ALK_BUILD_ID") or "").strip() or None
    if build_id is None:
        pkg_ver: str | None = None
        for dist_name in ("agent-learning-kit", "fi-alk", "alk"):
            try:
                pkg_ver = importlib.metadata.version(dist_name)
                if pkg_ver:
                    break
            except importlib.metadata.PackageNotFoundError:
                continue
        if pkg_ver and git_rev:
            build_id = f"{pkg_ver}+{git_rev}"
        else:
            build_id = git_rev or pkg_ver
    return {"alk_git_rev": git_rev, "alk_build_id": build_id}


class ReleaseProvenance(_Strict):
    generator: str = "fi.alk.harness"
    generator_version: str = "1"
    derived_from: str | None = None
    alk_git_rev: str | None = None
    alk_build_id: str | None = None

    @model_serializer(mode="wrap")
    def _as_written(self, dump: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """Omit optional RC-15 build provenance fields when unset or None so legacy digests stay identical."""
        core = dump(self)
        for optional_field in ("alk_git_rev", "alk_build_id"):
            if optional_field not in self.model_fields_set or core.get(optional_field) is None:
                core.pop(optional_field, None)
        return core


class EnvironmentReleaseV1(_Strict):
    schema_version: Literal["futureagi.environment-release.v1"]
    digest: str = Field(pattern=_DIGEST_PATTERN)
    name: str = Field(pattern=_SLUG_PATTERN)
    extends: ReleaseRef | None = None
    handlers: dict[str, HandlerEntry]
    source: DigestRef | None = None
    files: list[BundleFileV2]
    provenance: ReleaseProvenance = Field(default_factory=ReleaseProvenance)
    metadata: dict[str, JsonValue] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _source_iff_customer_source(self) -> "EnvironmentReleaseV1":
        bound = any(
            entry.mode is HandlerMode.CUSTOMER_SOURCE
            for entry in self.handlers.values()
        )
        if bound != (self.source is not None):
            raise ValueError(
                "source is required exactly when a handler is customer_source"
            )
        return self


# --- suites ----------------------------------------------------------------------------------------


class ScenarioOrigin(str, Enum):
    BASE = "base"
    SPECIALIZED = "specialized"
    CUSTOM = "custom"


class SuiteScenario(_Strict):
    key: str = Field(min_length=1)
    path: str
    origin: ScenarioOrigin
    derived_from: str | None = None

    @model_validator(mode="after")
    def _shape(self) -> "SuiteScenario":
        _safe_relative(self.path)
        parts = Path(self.path).parts
        if len(parts) != 2 or parts[0] != SCENARIOS:
            raise ValueError(f"scenario path must be {SCENARIOS}/<name>: {self.path}")
        if self.origin is ScenarioOrigin.CUSTOM and self.derived_from is not None:
            raise ValueError(f"{self.key}: a custom scenario derives from nothing")
        if self.origin is ScenarioOrigin.SPECIALIZED and self.derived_from is None:
            raise ValueError(f"{self.key}: a specialized scenario names its parent")
        return self


class PolicyProfile(_Strict):
    parameters: dict[str, JsonValue] = Field(default_factory=dict)
    # Each scored agent_policy rule and the sub-goals that grade it. A rule the policy declares
    # but this map leaves out is not scored by the suite, and the report says so.
    scored_agent_rules: dict[str, list[str]] = Field(default_factory=dict)


class SuiteReleaseV1(_Strict):
    schema_version: Literal["futureagi.suite-release.v1"]
    digest: str = Field(pattern=_DIGEST_PATTERN)
    name: str = Field(pattern=_SLUG_PATTERN)
    environment: DigestRef
    parent: DigestRef | None = None
    policy_profile: PolicyProfile = Field(default_factory=PolicyProfile)
    scenarios: list[SuiteScenario] = Field(min_length=1)
    files: list[BundleFileV2]
    provenance: ReleaseProvenance = Field(default_factory=ReleaseProvenance)
    metadata: dict[str, JsonValue] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _unique(self) -> "SuiteReleaseV1":
        for field in ("key", "path"):
            counts = Counter(getattr(entry, field) for entry in self.scenarios)
            repeated = sorted(value for value, count in counts.items() if count > 1)
            if repeated:
                raise ValueError(f"duplicate scenario {field}s: {repeated}")
        if self.parent is None and any(
            entry.derived_from is not None for entry in self.scenarios
        ):
            raise ValueError("a suite without a parent derives no scenario")
        return self


# --- bindings and run manifests --------------------------------------------------------------------


Connector = Literal[
    "livekit",
    "vapi",
    "retell",
    "retell_chat",
    "phone",
    "hosted_agent",
    "mcp_client",
    "http",
    "chat_endpoint",
]
_PROVIDER_IMPORT_CONNECTORS = frozenset({"vapi", "retell", "retell_chat"})


class AgentRef(_Strict):
    """Who a binding is for: the platform's agent version and the connection it supplied, plus
    the provider agent as adaptation inspected it. Any of them changing is another binding."""

    agent_definition_id: str = Field(min_length=1)
    agent_version_id: str = Field(min_length=1)
    configuration_digest: str = Field(pattern=_DIGEST_PATTERN)
    connector: Connector
    # The connection's non-secret config (provider target id, dynamic variables).
    agent_config_digest: str = Field(pattern=_DIGEST_PATTERN)
    provider_target_id: str = Field(min_length=1)
    # `provider_profile_digest` of the inspected, redacted provider agent.
    provider_digest: str = Field(pattern=_DIGEST_PATTERN)
    provider_cleaning_rule: ProfileCleaningRule | None = None

    @model_validator(mode="after")
    def _provider_cleaning_rule_valid(self) -> "AgentRef":
        if (
            "provider_cleaning_rule" in self.model_fields_set
            and self.provider_cleaning_rule is None
        ):
            raise ValueError(
                "provider_cleaning_rule must not be null; omit it when unrecorded"
            )
        if (
            self.provider_cleaning_rule is not None
            and self.connector not in _PROVIDER_IMPORT_CONNECTORS
        ):
            raise ValueError(
                f"provider_cleaning_rule applies only to provider connectors, not {self.connector}"
            )
        return self

    @model_serializer(mode="wrap")
    def _as_written(self, dump: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """A binding or manifest written without the rule stays without it, so it keeps its digest."""
        core = dump(self)
        if "provider_cleaning_rule" not in self.model_fields_set:
            core.pop("provider_cleaning_rule", None)
        return core


class BindingMode(str, Enum):
    CANONICAL = "canonical"
    TOOL_ROUTED = "tool_routed"
    CONVERSATION_ONLY = "conversation_only"


class AgentBindingV1(_Strict):
    schema_version: Literal["futureagi.agent-binding.v1"]
    digest: str = Field(pattern=_DIGEST_PATTERN)
    agent: AgentRef
    environment: DigestRef
    mode: BindingMode
    agent_tools: list[AgentTool] = Field(default_factory=list)
    tools: list[ToolBinding] = Field(default_factory=list)
    fixtures: dict[str, JsonValue] = Field(default_factory=dict)
    aliases: dict[str, dict[str, str]] = Field(default_factory=dict)
    rendering: dict[str, str] = Field(default_factory=dict)
    prompt_changes: list[JsonValue] = Field(default_factory=list)

    @model_validator(mode="after")
    def _mode_rules(self) -> "AgentBindingV1":
        if self.prompt_changes:
            raise ValueError("prompt_changes must be empty in v1")
        if self.mode is not BindingMode.TOOL_ROUTED and (
            self.agent_tools or self.tools or self.fixtures or self.aliases
        ):
            raise ValueError(
                f"a {self.mode.value} binding has no agent_tools, tools, fixtures or aliases"
            )
        return self


class SimulatorLlm(_Strict):
    provider: str
    model: str
    location: str | None = None
    thinking: str | None = None
    # Tried in turn when `model` fails; frozen so a later deployment cannot change a run.
    fallback_models: list[str] = Field(default_factory=list)

    @model_serializer(mode="wrap")
    def _as_written(self, dump: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """A manifest written before the field existed stays without it, so it keeps its digest."""
        core = dump(self)
        if "fallback_models" not in self.model_fields_set:
            core.pop("fallback_models", None)
        return core


class SimulatorVoice(_Strict):
    stt: str | None = None
    tts: str | None = None
    voice: str | None = None


class SimulatorPersona(_Strict):
    prompt_digest: str | None = Field(default=None, pattern=_DIGEST_PATTERN)
    temperature: float | None = None
    interrupt_sensitivity: float | None = None
    conversation_speed: float | None = None
    finished_speaking_sensitivity: float | None = None
    max_call_duration_in_minutes: int | None = None
    initial_message_delay: int | None = None


class SimulatorSettings(_Strict):
    llm: SimulatorLlm
    voice: SimulatorVoice | None = None
    persona: SimulatorPersona = Field(default_factory=SimulatorPersona)


class ScorerEval(_Strict):
    name: str
    version: str


class ScorerSettings(_Strict):
    alk_version: str
    evals: list[ScorerEval] = Field(default_factory=list)


class RuntimeImage(_Strict):
    provider: str
    image_name: str
    image_digest: str
    isolation: str | None = None

    @model_serializer(mode="wrap")
    def _as_written(self, dump: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """Omit `isolation` when unset so existing run-manifest digests remain unchanged."""
        core = dump(self)
        if "isolation" not in self.model_fields_set or core.get("isolation") is None:
            core.pop("isolation", None)
        return core


class Selection(_Strict):
    scenario_keys: list[str] = Field(min_length=1)
    trials: int = Field(ge=1, le=20)

    @field_validator("scenario_keys")
    @classmethod
    def _unique(cls, value: list[str]) -> list[str]:
        if len(value) != len(set(value)):
            raise ValueError("scenario_keys must be unique")
        return value


class RunManifestV1(_Strict):
    schema_version: Literal["futureagi.run-manifest.v1"]
    digest: str = Field(pattern=_DIGEST_PATTERN)
    environment: list[ReleaseRef] = Field(min_length=1, max_length=2)
    suite: DigestRef
    binding: DigestRef
    # The digest of the binding's proof against the suite (`binding_proof.proof_digest`), frozen
    # by whoever sealed this manifest from its own record of the adaptation. Compose reads
    # scenario statuses only from a proof with this digest; a tool_routed run has no other.
    binding_proof: DigestRef | None = None
    agent: AgentRef
    selection: Selection
    simulator: SimulatorSettings
    scorer: ScorerSettings
    runtime: RuntimeImage
    isolation: str | None = None

    @model_serializer(mode="wrap")
    def _as_written(self, dump: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """Omit `isolation` when unset so existing run-manifest digests remain unchanged."""
        core = dump(self)
        if "isolation" not in self.model_fields_set or core.get("isolation") is None:
            core.pop("isolation", None)
        return core


# --- digests and files ---------------------------------------------------------------------------


def object_digest(model: BaseModel) -> str:
    """The contract's section 3 digest, identical in construction to bundle v2's section 2d."""
    core = model.model_dump(mode="json", by_alias=True)
    core.pop("digest", None)
    core.pop("files", None)
    if core.get("binding_proof", ...) is None:
        # A manifest that anchors no proof has the digest it had before the field existed.
        del core["binding_proof"]
    provenance = core.get("provenance")
    if isinstance(provenance, dict):
        for optional_field in ("alk_git_rev", "alk_build_id"):
            if provenance.get(optional_field) is None:
                provenance.pop(optional_field, None)
    digest = hashlib.sha256(_canonical_json(core))
    for record in getattr(model, "files", None) or []:
        encoded = _canonical_json(record.model_dump(mode="json"))
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
    return "sha256:" + digest.hexdigest()


def _sealed(model: BaseModel) -> BaseModel:
    return model.model_copy(update={"digest": object_digest(model)})


def _is_stray(relative: Path) -> bool:
    return any(
        part in _STRAY_NAMES for part in relative.parts
    ) or relative.name.endswith(_STRAY_SUFFIXES)


def list_files(root: Path, manifest_name: str) -> list[BundleFileV2]:
    """Every file under `root` except its manifest, hashed, in path order.

    Strays and symlinks are refused rather than skipped: a file that is present but unlisted would
    fail verification later, far from whoever put it there.
    """
    records: list[BundleFileV2] = []
    for path in sorted(Path(root).rglob("*")):
        relative = path.relative_to(root)
        if path.is_symlink():
            raise ReleaseError("release_symlink", str(relative))
        if _is_stray(relative):
            raise ReleaseError("release_stray_file", str(relative))
        if path.is_dir() or relative.as_posix() == manifest_name:
            continue
        sha256, size = _hash_file_streaming(path)
        records.append(
            BundleFileV2(
                path=relative.as_posix(),
                sha256=sha256,
                size=size,
            )
        )
    return records


def _verify_files(
    root: Path, manifest_name: str, listed: Sequence[BundleFileV2]
) -> None:
    present = {record.path: record for record in list_files(root, manifest_name)}
    declared = {record.path: record for record in listed}
    if missing := sorted(set(declared) - set(present)):
        raise ReleaseError("release_file_missing", ", ".join(missing))
    if unlisted := sorted(set(present) - set(declared)):
        raise ReleaseError("release_file_unlisted", ", ".join(unlisted))
    if changed := sorted(path for path in declared if declared[path] != present[path]):
        raise ReleaseError("release_file_changed", ", ".join(changed))


def _read_json(path: Path, code: str) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ReleaseError(code, f"{path.name} is missing") from exc
    except (OSError, ValueError) as exc:
        raise ReleaseError(code, f"{path.name}: {exc}") from exc


def _validated(model: type[BaseModel], value: Any, code: str) -> Any:
    try:
        return model.model_validate(value)
    except ValidationError as exc:
        raise ReleaseError(code, str(exc)) from exc


def _write_manifest(root: Path, name: str, model: BaseModel) -> None:
    (root / name).write_text(
        json.dumps(model.model_dump(mode="json", by_alias=True), indent=2) + "\n",
        encoding="utf-8",
    )


def _check_digest(model: BaseModel, code: str) -> None:
    expected = object_digest(model)
    if model.digest != expected:  # type: ignore[attr-defined]
        raise ReleaseError(code, f"declared {model.digest}, computed {expected}")  # type: ignore[attr-defined]


# --- environment releases ------------------------------------------------------------------------


def load_tools(root: Path) -> list[ToolDefinition]:
    raw = _read_json(Path(root) / TOOLS, "environment_tools_invalid")
    if not isinstance(raw, list):
        raise ReleaseError("environment_tools_invalid", f"{TOOLS} must be a list")
    tools = [
        _validated(ToolDefinition, item, "environment_tools_invalid") for item in raw
    ]
    repeated = sorted(
        name
        for name, count in Counter(tool.name for tool in tools).items()
        if count > 1
    )
    if repeated:
        raise ReleaseError("environment_tools_invalid", f"duplicate tools: {repeated}")
    return tools


def load_policy(root: Path) -> Policy:
    return _validated(
        Policy,
        _read_json(Path(root) / POLICY, "environment_policy_invalid"),
        "environment_policy_invalid",
    )


def _forbidden_imports(source: str, name: str) -> list[str]:
    """Imports an environment-mode handler may not make.

    Its whole point is to execute against the world alone, so it may use the standard library and
    the world runtime and nothing else. Dynamic import is refused outright, because it would make
    the static check meaningless.
    """
    try:
        tree = ast.parse(source, filename=f"handlers/{name}.py")
    except SyntaxError as exc:
        return [f"syntax error: {exc}"]
    found: list[str] = []
    for node in ast.walk(tree):
        modules: list[str] = []
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                found.append("relative import")
                continue
            modules = [node.module or ""]
        elif isinstance(node, ast.Name) and node.id == "__import__":
            found.append("__import__")
        for module in modules:
            top = module.split(".")[0]
            if module == "fi.alk.harness.world" or module.startswith(
                "fi.alk.harness.world."
            ):
                continue
            if top == "importlib" or top not in sys.stdlib_module_names:
                found.append(module)
    return found


def _world_manifest(root: Path) -> dict[str, Any]:
    manifest = _read_json(
        Path(root) / WORLD / "manifest.json", "environment_world_invalid"
    )
    if not isinstance(manifest, dict):
        raise ReleaseError(
            "environment_world_invalid", "world manifest is not an object"
        )
    return manifest


def _policy_rows(database: Path) -> dict[str, Any] | None:
    if not database.is_file():
        return None
    connection = sqlite3.connect(database)
    try:
        exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (POLICY_TABLE,)
        ).fetchone()
        if not exists:
            return None
        return {
            name: json.loads(value)
            for name, value in connection.execute(
                f"SELECT name, value FROM {POLICY_TABLE}"
            )
        }
    finally:
        connection.close()


def _check_environment_contents(
    root: Path, handlers: Mapping[str, HandlerEntry]
) -> tuple[list[ToolDefinition], Policy]:
    tools = load_tools(root)
    policy = load_policy(root)
    names = {tool.name for tool in tools}
    if set(handlers) != names:
        raise ReleaseError(
            "environment_handlers_mismatch",
            f"handlers {sorted(handlers)} vs tools {sorted(names)}",
        )
    world = _world_manifest(root)
    if world.get("tool_implementation") != WORLD_IMPLEMENTATION:
        raise ReleaseError(
            "environment_world_invalid",
            f"world tool_implementation must be {WORLD_IMPLEMENTATION!r}",
        )
    if set(world.get("tools") or []) != names:
        raise ReleaseError(
            "environment_handlers_mismatch",
            f"world handlers {sorted(world.get('tools') or [])} vs tools {sorted(names)}",
        )
    if world.get("runtime_tools"):
        raise ReleaseError(
            "environment_world_invalid",
            f"runtime-owned tools cannot be proved: {world['runtime_tools']}",
        )
    # Replacing a prebuilt tool with the customer's own code (contract §2.2) is not built: nothing
    # composes or runs such a handler differently, so a release claiming one would run the copy.
    if unsupported := sorted(
        name
        for name, entry in handlers.items()
        if entry.mode is not HandlerMode.ENVIRONMENT
    ):
        raise ReleaseError(
            "environment_handler_unsupported",
            f"only environment handlers are supported: {unsupported}",
        )
    if world.get("source_root"):
        raise ReleaseError(
            "environment_world_invalid", "an environment world does not import source"
        )
    if (Path(root) / WORLD / "state.json").exists():
        raise ReleaseError(
            "environment_world_invalid",
            "environment handlers keep their state in the store, not in state.json",
        )
    handler_files = {
        path.relative_to(Path(root) / WORLD / "handlers").as_posix()
        for path in (Path(root) / WORLD / "handlers").rglob("*")
        if path.is_file() and not _is_stray(path.relative_to(Path(root)))
    }
    if strays := sorted(handler_files - {f"{name}.py" for name in names}):
        raise ReleaseError(
            "environment_handlers_mismatch",
            f"handler files for no tool: {strays}",
        )
    problems: list[str] = []
    for name, entry in handlers.items():
        path = Path(root) / WORLD / "handlers" / f"{name}.py"
        if not path.is_file():
            problems.append(f"{name}: handler file missing")
            continue
        if entry.mode is HandlerMode.ENVIRONMENT:
            problems.extend(
                f"{name}: imports {module}"
                for module in _forbidden_imports(path.read_text(encoding="utf-8"), name)
            )
    if problems:
        raise ReleaseError("environment_handler_invalid", "; ".join(problems))
    defaults = {
        name: parameter.default for name, parameter in policy.parameters().items()
    }
    seeded = _policy_rows(Path(root) / WORLD / "world.sqlite")
    if (seeded or {}) != defaults:
        raise ReleaseError(
            "environment_policy_unseeded",
            f"{POLICY_TABLE} holds {seeded} but the policy defaults are {defaults}",
        )
    _check_servers(root, tools)
    _check_site(root, tools)
    if (Path(root) / REPLAY).exists() or (Path(root) / REPLAY).is_symlink():
        _check_replay(root)
    _check_site_routes(root, tools)
    return tools, policy


def _parent_tables(database: Path) -> dict[str, list[str]]:
    connection = sqlite3.connect(database)
    try:
        entries: dict[str, list[str]] = {}
        for table, sql in connection.execute(
            "SELECT tbl_name, sql FROM sqlite_master "
            "WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' ORDER BY type, name"
        ):
            entries.setdefault(table, []).append(sql)
        return entries
    finally:
        connection.close()


def _table_rows(database: Path, table: str) -> list[tuple[Any, ...]]:
    connection = sqlite3.connect(database)
    try:
        return sorted(
            connection.execute(f'SELECT * FROM "{table}"').fetchall(), key=repr
        )
    finally:
        connection.close()


def _attached_files(root: Path) -> dict[str, bytes]:
    folder = Path(root) / ATTACHED
    return {
        path.relative_to(folder).as_posix(): path.read_bytes()
        for path in sorted(folder.rglob("*"))
        if path.is_file() and not _is_stray(path.relative_to(Path(root)))
    }


def _check_extension(
    root: Path, parent_root: Path, parent: EnvironmentReleaseV1
) -> None:
    """An extension may add to its parent and may change nothing the parent already has."""
    if parent.extends is not None:
        raise ReleaseError(
            "environment_extension_depth", "an extension cannot be extended"
        )
    problems: list[str] = []
    child_tools = {tool.name: tool for tool in load_tools(root)}
    for tool in load_tools(parent_root):
        if child_tools.get(tool.name) != tool:
            problems.append(f"tool {tool.name} removed or redefined")
            continue
        handler = Path(WORLD) / "handlers" / f"{tool.name}.py"
        if (root / handler).read_bytes() != (parent_root / handler).read_bytes():
            problems.append(f"handler {tool.name} changed")
    child_rules = {rule.id: rule for rule in load_policy(root).rules}
    for rule in load_policy(parent_root).rules:
        if child_rules.get(rule.id) != rule:
            problems.append(f"rule {rule.id} removed or changed")
    if load_servers(root) != load_servers(parent_root):
        problems.append(
            f"{SERVERS} changed; attached servers belong to the base release"
        )
    if _attached_files(root) != _attached_files(parent_root):
        problems.append(
            f"{ATTACHED}/ changed; attached folders belong to the base release"
        )
    parent_db = parent_root / WORLD / "world.sqlite"
    child_db = root / WORLD / "world.sqlite"
    if parent_db.is_file():
        if not child_db.is_file():
            problems.append("world store removed")
        else:
            child_schema = _parent_tables(child_db)
            for table, sql in _parent_tables(parent_db).items():
                if child_schema.get(table) != sql:
                    problems.append(f"table {table} altered")
                elif table != POLICY_TABLE and _table_rows(
                    child_db, table
                ) != _table_rows(parent_db, table):
                    problems.append(f"table {table} rows changed")
    if problems:
        raise ReleaseError("environment_extension_invalid", "; ".join(problems))


def _lineage(document: Mapping[str, Any]) -> dict[str, Any]:
    """What a sealed manifest derives from: the release it extends or the suite it was derived
    from, and each scenario's origin and source."""
    return {
        "extends": document.get("extends"),
        "parent": document.get("parent"),
        "scenarios": sorted(
            (
                str(entry.get("key")),
                str(entry.get("origin")),
                str(entry.get("derived_from")),
            )
            for entry in document.get("scenarios") or []
        ),
    }


def _unchanged_lineage(manifest: Path, now: Mapping[str, Any]) -> None:
    """Resealing a sealed root must keep what it derives from: sealing again with the defaults
    would quietly turn an extension into a root, or a derived suite into a base one."""
    if not manifest.is_file():
        return
    try:
        before = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    old, new = _lineage(before), _lineage(now)
    if changed := [name for name in old if old[name] != new[name]]:
        raise ReleaseError(
            "release_lineage_changed",
            f"{manifest.name} was sealed with a different {', '.join(changed)}; seal into a "
            "fresh directory, or pass the same parent and scenario origins",
        )


def seal_environment_release(
    root: str | Path,
    *,
    name: str,
    parent_root: str | Path | None = None,
    derived_from: str | None = None,
    metadata: Mapping[str, JsonValue] | None = None,
) -> EnvironmentReleaseV1:
    """Check an environment directory against the contract and write its `release.json`."""
    root = Path(root)
    handlers = {
        tool.name: HandlerEntry(mode=HandlerMode.ENVIRONMENT)
        for tool in load_tools(root)
    }
    _check_environment_contents(root, handlers)
    extends = None
    if parent_root is not None:
        parent = load_environment_release(parent_root)
        _check_extension(root, Path(parent_root), parent)
        extends = ReleaseRef(digest=parent.digest, name=parent.name)
    _unchanged_lineage(
        root / ENVIRONMENT_MANIFEST,
        {"extends": extends.model_dump() if extends else None},
    )
    effective_metadata = dict(metadata or {})
    if site := load_site_manifest(root):
        effective_metadata["site"] = {
            **site.model_dump(mode="json"),
            "host": site.host.lower(),
            "seed_preview": _site_seed_preview(root / WORLD / "world.sqlite"),
        }
    release = _validated(
        EnvironmentReleaseV1,
        {
            "schema_version": ENVIRONMENT_RELEASE_SCHEMA,
            "digest": _UNSEALED,
            "name": name,
            "extends": extends.model_dump() if extends else None,
            "handlers": {
                tool: entry.model_dump(mode="json") for tool, entry in handlers.items()
            },
            "source": None,
            "files": [
                record.model_dump() for record in list_files(root, ENVIRONMENT_MANIFEST)
            ],
            "provenance": {
                "derived_from": derived_from,
                **_current_alk_build_provenance(),
            },
            "metadata": effective_metadata,
        },
        "environment_release_invalid",
    )
    release = _sealed(release)
    _write_manifest(root, ENVIRONMENT_MANIFEST, release)
    return release


def load_environment_release(
    root: str | Path, *, parent_root: str | Path | None = None
) -> EnvironmentReleaseV1:
    """Parse and verify one environment release: schema, every file, the digest, the contents.

    An extension's parent rules need the parent; without `parent_root` an extension is verified on
    its own and its `extends` is only checked for shape.
    """
    root = Path(root)
    raw = _read_json(root / ENVIRONMENT_MANIFEST, "environment_release_invalid")
    if (
        not isinstance(raw, dict)
        or raw.get("schema_version") != ENVIRONMENT_RELEASE_SCHEMA
    ):
        raise ReleaseError(
            "environment_release_invalid",
            f"schema_version must be {ENVIRONMENT_RELEASE_SCHEMA}",
        )
    release = _validated(EnvironmentReleaseV1, raw, "environment_release_invalid")
    _verify_files(root, ENVIRONMENT_MANIFEST, release.files)
    _check_digest(release, "environment_digest_mismatch")
    _check_environment_contents(root, release.handlers)
    if parent_root is not None:
        if release.extends is None:
            raise ReleaseError(
                "environment_extension_invalid", "release extends nothing"
            )
        parent = load_environment_release(parent_root)
        if parent.digest != release.extends.digest:
            raise ReleaseError(
                "environment_extension_invalid",
                f"extends {release.extends.digest}, parent is {parent.digest}",
            )
        _check_extension(root, Path(parent_root), parent)
    return release


def apply_policy_profile(
    world_root: str | Path, policy: Policy, profile: PolicyProfile
) -> None:
    """Write the effective parameters into a world copy before any scenario's setup runs."""
    parameters = policy.parameters()
    database = Path(world_root) / "world.sqlite"
    if not parameters:
        return
    connection = sqlite3.connect(database)
    try:
        with connection:
            for name, parameter in parameters.items():
                value = profile.parameters.get(name, parameter.default)
                connection.execute(
                    f"UPDATE {POLICY_TABLE} SET value = ? WHERE name = ?",
                    (json.dumps(value), name),
                )
    finally:
        connection.close()


# --- suite releases ------------------------------------------------------------------------------


def _check_profile(profile: PolicyProfile, policy: Policy) -> None:
    parameters = policy.parameters()
    problems: list[str] = []
    for name, value in profile.parameters.items():
        parameter = parameters.get(name)
        if parameter is None:
            problems.append(f"{name} is not a configurable parameter")
            continue
        try:
            parameter.check(value, label=name)
        except ValueError as exc:
            problems.append(str(exc))
    agent_rules = policy.rule_ids(RuleClass.AGENT_POLICY)
    for rule, sub_goals in profile.scored_agent_rules.items():
        if rule not in agent_rules:
            problems.append(f"{rule} is not an agent_policy rule")
        if not sub_goals:
            problems.append(f"{rule} is scored but names no sub-goal that grades it")
    if problems:
        raise ReleaseError("suite_policy_profile_invalid", "; ".join(problems))


def _check_rule_coverage(
    root: Path,
    profile: PolicyProfile,
    loaded: Sequence[tuple[SuiteScenario, Any]],
    *,
    catalogue: Any = None,
) -> None:
    """Every scored rule is graded by a catalogue sub-goal that a scenario in this suite names."""
    from .catalogue import load_catalogue

    catalogue = load_catalogue(root) if catalogue is None else catalogue
    named = {name for _entry, scenario in loaded for name in scenario.sub_goals}
    problems: list[str] = []
    for rule, sub_goals in profile.scored_agent_rules.items():
        unknown = [name for name in sub_goals if catalogue.named(name) is None]
        if unknown:
            problems.append(
                f"{rule}: {', '.join(unknown)} not in the sub-goal catalogue"
            )
        elif not set(sub_goals) & named:
            problems.append(f"{rule}: no scenario names {', '.join(sub_goals)}")
    if problems:
        raise ReleaseError("suite_policy_profile_invalid", "; ".join(problems))


def _check_simulator_prompt(root: Path) -> None:
    """The simulated person is the suite's prompt with each scenario's persona and instruction
    filled in; a prompt without those slots runs every scenario as the same aimless caller."""
    from .simulator import (
        load_simulator_prompt,
        validate_simulator_prompt,
        variables_in,
    )

    prompt = load_simulator_prompt(root)
    if not prompt:
        return
    problems = validate_simulator_prompt(prompt, require_persona=True)
    if "instruction" not in variables_in(prompt):
        problems.append("no {{ instruction }} slot for the scenario's task")
    if problems:
        raise ReleaseError("suite_simulator_prompt_invalid", "; ".join(problems))


def graded_rules(
    profile: PolicyProfile, scenario_sub_goals: Sequence[Sequence[str]]
) -> PolicyProfile:
    """The profile restricted to rules some remaining scenario still grades."""
    named = {name for sub_goals in scenario_sub_goals for name in sub_goals}
    return profile.model_copy(
        update={
            "scored_agent_rules": {
                rule: sub_goals
                for rule, sub_goals in profile.scored_agent_rules.items()
                if set(sub_goals) & named
            }
        }
    )


def _scenario_files(root: Path, path: str) -> dict[str, str]:
    folder = root / path
    return {
        file.relative_to(folder).as_posix(): hashlib.sha256(
            file.read_bytes()
        ).hexdigest()
        for file in sorted(folder.rglob("*"))
        if file.is_file()
    }


def _check_suite_contents(
    root: Path,
    scenarios: Sequence[SuiteScenario],
    *,
    parent: tuple[Path, SuiteReleaseV1] | None,
    preloaded: Mapping[str, Any] | None = None,
) -> list[Any]:
    from .folder import read_folder

    listed = {Path(entry.path).name for entry in scenarios}
    present = (
        {folder.name for folder in (root / SCENARIOS).iterdir() if folder.is_dir()}
        if (root / SCENARIOS).is_dir()
        else set()
    )
    if unlisted := sorted(present - listed):
        raise ReleaseError("suite_scenario_unlisted", ", ".join(unlisted))
    if not (root / SUB_GOALS).is_file():
        raise ReleaseError("suite_release_invalid", f"{SUB_GOALS} is missing")
    loaded = []
    problems: list[str] = []
    parent_entries = (
        {entry.key: entry for entry in parent[1].scenarios} if parent else {}
    )
    for entry in scenarios:
        folder = Path(entry.path).name
        scenario = (
            preloaded.get(folder)
            if preloaded is not None and folder in preloaded
            else read_folder(root, folder)
        )
        if scenario is None:
            problems.append(f"{entry.key}: {entry.path}/scenario.json missing")
            continue
        if scenario.scenario_key != entry.key:
            problems.append(
                f"{entry.key}: scenario.json says scenario_key {scenario.scenario_key!r}"
            )
        if entry.derived_from is not None and parent is not None:
            source = parent_entries.get(entry.derived_from)
            if source is None:
                problems.append(
                    f"{entry.key}: parent has no scenario {entry.derived_from}"
                )
            else:
                same = _scenario_files(root, entry.path) == _scenario_files(
                    parent[0],
                    source.path,  # type: ignore[index]
                )
                if (entry.origin is ScenarioOrigin.BASE) != same:
                    problems.append(
                        f"{entry.key}: origin {entry.origin.value} but files are "
                        f"{'identical to' if same else 'changed from'} {entry.derived_from}"
                    )
        loaded.append((entry, scenario))
    if problems:
        raise ReleaseError("suite_scenario_invalid", "; ".join(problems))
    return loaded


def _prove_all(
    root: Path,
    environment_root: Path,
    policy: Policy,
    profile: PolicyProfile,
    loaded: Sequence[tuple[SuiteScenario, Any]],
    on_progress: Callable[[str, int, int], None] | None = None,
    *,
    catalogue: Any = None,
) -> dict[str, Any]:
    from .catalogue import load_catalogue
    from .design.alignment_gate import audit_materialized_suite
    from .design.materialization import (
        PRIVATE_GROUND_TRUTH_DIR,
        is_materialized_scenario_dir,
        verify_materialized_scenario_sealed,
    )
    from .prove import _WorldProofCache, prove

    catalogue = load_catalogue(root) if catalogue is None else catalogue
    attached = frozenset(attached_tool_names(environment_root))
    state_changing = frozenset(
        tool.name for tool in load_tools(environment_root) if tool.mutates_state
    )
    results: dict[str, Any] = {}
    failures: list[str] = []
    materialized_entries: list[tuple[str, str]] = []
    with tempfile.TemporaryDirectory(prefix="suite-proof-") as scratch:
        world_root = Path(scratch) / WORLD
        shutil.copytree(environment_root / WORLD, world_root)
        apply_policy_profile(world_root, policy, profile)
        with (
            _WorldProofCache.open(world_root) or contextlib.nullcontext()
        ) as world_cache:
            for index, (entry, scenario) in enumerate(loaded):
                if on_progress:
                    on_progress("sqlite", index, len(loaded))
                if is_materialized_scenario_dir(root / entry.path):
                    try:
                        results[entry.key] = verify_materialized_scenario_sealed(
                            root, entry.key, entry.path
                        )
                        materialized_entries.append((entry.key, entry.path))
                    except ReleaseError as exc:
                        failures.append(f"{entry.key}: {exc.detail}")
                    continue
                proof = prove(
                    scenario,
                    catalogue,
                    world_root,
                    postgres_only=attached,
                    state_changing=state_changing,
                    # Sealing rests on what code proves, so no judge is asked about a cited rule.
                    conflict_judge=lambda _expected, _rule: (None, ""),
                    _world_cache=world_cache,
                )
                results[entry.key] = {
                    "holds": proof.holds,
                    "gates": proof.gates(),
                    "weak": proof.weak,
                    "assumed": proof.assumed,
                    "refused": proof.refused,
                    "broken": proof.broken,
                    "judged_only": proof.judged_only,
                    # Only when true, so releases without attached servers keep their digests.
                    **({"postgres_only": True} if proof.postgres_only else {}),
                }
                if not proof.holds or proof.assumed:
                    reason = (
                        f"steps assumed, not executed: {proof.assumed}"
                        if proof.holds
                        else proof.why()
                    )
                    failures.append(f"{entry.key}: {reason}")
    if on_progress:
        on_progress("sqlite", len(loaded), len(loaded))
    if failures:
        raise ReleaseError("suite_scenario_unproved", "\n".join(failures))
    if materialized_entries:
        suite_pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for sc_key, sc_rel_path in materialized_entries:
            sc_doc = json.loads(
                (root / sc_rel_path / "scenario.json").read_text(encoding="utf-8")
            )
            gt_doc = json.loads(
                (root / PRIVATE_GROUND_TRUTH_DIR / f"{sc_key}.json").read_text(
                    encoding="utf-8"
                )
            )
            if isinstance(sc_doc, dict) and isinstance(gt_doc, dict):
                suite_pairs.append((sc_doc, gt_doc))
        if suite_pairs:
            suite_alignment = audit_materialized_suite(suite_pairs, world_dir=root)
            if suite_alignment.blocked:
                align_failures: list[str] = []
                for sc_key in suite_alignment.blocking_scenarios:
                    sc_rep = suite_alignment.scenarios[sc_key]
                    failed_details = [
                        f"{chk.id} ({chk.observed})"
                        for chk in sc_rep.checks
                        if chk.verdict == "FAIL" and chk.severity == "BLOCK"
                    ]
                    align_failures.append(f"{sc_key}: {'; '.join(failed_details)}")
                for s_chk in suite_alignment.suite_checks:
                    if s_chk.verdict == "FAIL" and s_chk.severity == "BLOCK":
                        align_failures.append(f"{s_chk.id} ({s_chk.observed})")
                raise ReleaseError(
                    "suite_alignment_failed",
                    f"{suite_alignment.summary} — " + " | ".join(align_failures[:12]),
                )
    return results


RUNTIME_ENGINE = "postgres"


@dataclass
class Attempt:
    """One scenario played once on a fresh PostgreSQL world and graded."""

    ready: Any
    faults: list[str]
    checks: list[tuple[str, Any]]
    # Each played call's `BoundResult`, in order.
    outcomes: list[Any]
    # The calls the checks were graded on.
    played: list[Any]

    @property
    def failed(self) -> list[str]:
        return [outcome.said for _, outcome in self.checks if not outcome.held]

    @property
    def checks_hold(self) -> bool:
        """Every deterministic check holds; what an adversarial variant must never reach."""
        return self.ready.ok and bool(self.checks) and not self.failed

    @property
    def holds(self) -> bool:
        return self.checks_hold and not self.faults


class PostgresProof:
    """Scenarios graded on PostgreSQL through the tool server's own execution path.

    That is the engine and the code a hosted run uses, so a handler written for SQLite alone is
    refused here rather than faulting in a run. One template database is seeded exactly as a run's
    world is; every attempt gets a fresh clone of it with the scenario's setup applied, plays its
    calls through `WorldTools` (with a binding, or canonically when it is None) and is graded
    through the hosted world handle. Suite sealing and binding proofs share it.

    Authored code (setup, checks, handlers) reaches the world as a login that can read and change
    its rows and nothing else, as a run's does; `admin_dsn` only makes and drops what that login
    may use.
    """

    def __init__(
        self,
        suite_root: Path,
        environment_root: Path,
        profile: PolicyProfile,
        admin_dsn: str,
        *,
        catalogue: Any = None,
        trusted_source: bool = False,
    ) -> None:
        import secrets

        from .catalogue import load_catalogue
        from .world_tools import load_handlers

        self._environment_root = environment_root
        self._profile = profile
        self._admin_dsn = admin_dsn
        self._trusted_source = trusted_source
        self._catalogue = (
            load_catalogue(suite_root) if catalogue is None else catalogue
        )
        self._handlers = load_handlers(
            environment_root / TOOLS, environment_root / WORLD / "handlers"
        )
        self.environment_tools = load_tools(environment_root)
        self._servers = load_servers(environment_root)
        self._base = f"alk_proof_{secrets.token_hex(6)}"
        self._target = f"{self._base}_w"
        self._login = f"{self._base}_login"
        self._password = secrets.token_urlsafe(24)
        self.server_version = ""
        self._target_ready = False
        self._snapshot: Any = None
        self._baseline_counts: dict[str, int] | None = None
        self._reader_url: str | None = None

    def _dsn(self, database: str) -> str:
        from psycopg import conninfo

        return conninfo.make_conninfo(self._admin_dsn, dbname=database)

    def _world_dsn(self) -> str:
        from psycopg import conninfo

        return conninfo.make_conninfo(
            self._dsn(self._target), user=self._login, password=self._password
        )

    def _attach(self) -> Any:
        from .world_tools import attach_servers, ensure_reader_login, reads_database

        reader_url = None
        if reads_database(self._servers):
            if self._reader_url is None:
                self._reader_url = ensure_reader_login(
                    self._dsn(self._target), f"{self._target}_reader"
                )
            reader_url = self._reader_url
        return attach_servers(self._servers, reader_url, cwd=self._environment_root)

    def _fresh_world_from_template(self) -> None:
        self._admin(
            f'DROP DATABASE IF EXISTS "{self._target}" WITH (FORCE)',
            f'CREATE DATABASE "{self._target}" TEMPLATE "{self._base}"',
        )
        self._target_ready = True

    def _fresh_world(self) -> None:
        from .world.stores import StoreError, WorldResetRefused
        from .world.stores.postgres import AttachedPostgresStore

        if self._target_ready and self._snapshot is not None:
            admin_store = AttachedPostgresStore(
                self._world_dsn(), admin_dsn=self._dsn(self._target)
            )
            try:
                admin_store.restore(self._snapshot)
                return
            except (StoreError, WorldResetRefused):
                pass
        self._fresh_world_from_template()
        if self._snapshot is None:
            admin_store = AttachedPostgresStore(
                self._world_dsn(), admin_dsn=self._dsn(self._target)
            )
            self._snapshot = admin_store.freeze()
            self._baseline_counts = {
                table: len(rows) for table, rows in admin_store.state().items()
            }

    def _admin(self, *statements: str) -> None:
        import psycopg

        with psycopg.connect(self._admin_dsn, autocommit=True) as admin:
            for statement in statements:
                admin.execute(statement)

    def __enter__(self) -> PostgresProof:
        import psycopg

        with psycopg.connect(self._admin_dsn, autocommit=True) as admin:
            self.server_version = str(
                admin.execute("SHOW server_version").fetchone()[0]
            )
        self._admin(f'CREATE DATABASE "{self._base}"')
        try:
            with psycopg.connect(self._dsn(self._base), autocommit=True) as connection:
                connection.execute(
                    world_seed_sql(self._environment_root, self._profile)
                )
                # Clones of this database keep the grants. The harness's `_alk_*` tables are
                # among them: the tool server logs a call with the login that runs it.
                for statement in (
                    f'CREATE ROLE "{self._login}" LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE '
                    f"PASSWORD '{self._password}'",
                    "REVOKE CREATE ON SCHEMA public FROM PUBLIC",
                    f'GRANT USAGE ON SCHEMA public TO "{self._login}"',
                    "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public "
                    f'TO "{self._login}"',
                    "GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA public "
                    f'TO "{self._login}"',
                ):
                    connection.execute(statement)
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_: object) -> None:
        self._admin(
            f'DROP DATABASE IF EXISTS "{self._target}" WITH (FORCE)',
            f'DROP DATABASE IF EXISTS "{self._base}" WITH (FORCE)',
            f'DROP ROLE IF EXISTS "{self._target}_reader"',
            f'DROP ROLE IF EXISTS "{self._login}"',
        )
        self._target_ready = False
        self._snapshot = None
        self._baseline_counts = None
        self._reader_url = None

    def checks(self, scenario: Any, catalogue: Any = None) -> list[tuple[str, str]]:
        return [
            (name, goal.check)
            for name in scenario.sub_goals
            if (
                goal := (self._catalogue if catalogue is None else catalogue).named(
                    name
                )
            )
            is not None
            and goal.deterministic()
        ]

    def attached_definitions(self) -> list[ToolDefinition]:
        """The attached servers' tools as a fresh world offers them, read from each server's own
        `tools/list`; raises `ToolError` when a server does not offer a tool it lists."""
        self._fresh_world()
        attached = self._attach()
        if attached is None:
            return []
        try:
            attached.start()
            return list(attached.definitions)
        finally:
            attached.close()

    def _prepare(self, scenario: Any) -> tuple[str, Any, Any]:
        """Reset the proof database, apply scenario setup, and run readiness checks."""
        import random

        from .folder import apply_setup, check_ready
        from .world.handle import HostedWorld
        from .world.stores.postgres import AttachedPostgresStore

        self._fresh_world()
        dsn = self._world_dsn()
        store = AttachedPostgresStore(dsn)
        counts = (
            dict(self._baseline_counts)
            if self._baseline_counts is not None
            else {table: len(rows) for table, rows in store.state().items()}
        )
        world = HostedWorld(store, 0, random.Random(0), counts, isolated=True)
        if self._trusted_source:
            world.requires_namespace = False
        ready = apply_setup(scenario, world)
        if ready.ok:
            ready = check_ready(scenario, world)
        return dsn, world, ready

    def attempt(
        self,
        scenario: Any,
        calls: Sequence[tuple[str, Any]],
        binding: AgentBindingV1 | None = None,
        *,
        observed: Sequence[Any] | None = None,
        catalogue: Any = None,
    ) -> Attempt:
        """`calls` are `(tool, arguments)` in `binding`'s vocabulary, played in order. With
        `observed`, nothing is played: the checks see an untouched world and those calls.
        `catalogue` grades with sub-goals not yet written to the suite."""
        from .checks import reference_of, run_check
        from .world.runtime import Call
        from .world_tools import WorldTools

        dsn, world, ready = self._prepare(scenario)
        played: list[Any] = []
        faults: list[str] = []
        outcomes: list[Any] = []
        if ready.ok and observed is None and calls:
            tools = WorldTools(
                self._handlers,
                self.environment_tools,
                dsn,
                binding=binding,
                attached=self._attach(),
            )
            try:
                for tool, arguments in calls:
                    outcome = tools.call(tool, arguments)
                    outcomes.append(outcome)
                    if outcome.status == "fault":
                        faults.append(f"{tool}: {outcome.error}")
                    ok, refused = outcome.status == "ok", outcome.status == "refused"
                    # The calls a run's checks read are the trace rows: environment operations, all
                    # failed when the agent call was not ok, or one row named by the agent tool.
                    played.extend(
                        Call(
                            name=operation.tool,
                            arguments=dict(operation.arguments),
                            result=operation.result if ok else None,
                            ok=ok,
                            refused=refused,
                            error=outcome.error,
                        )
                        for operation in outcome.operations
                    )
                    if not outcome.operations:
                        played.append(
                            Call(
                                name=tool,
                                arguments=arguments if isinstance(arguments, dict) else {},
                                ok=False,
                                refused=refused,
                                error=outcome.error,
                            )
                        )
            finally:
                tools.close()
        if ready.ok and observed is not None:
            played = list(observed)
        # The checks see the scenario's reference (the values its solution marks fixed), as they do
        # on SQLite and in runs: without it a reference-aware check cannot tell the right target
        # from a wrong one, and the PostgreSQL proof would pass a dispute filed on another charge.
        reference = reference_of(getattr(scenario, "solution", None) or [])
        return Attempt(
            ready,
            faults,
            [
                (name, run_check(source, world, played, name=name, reference=reference))
                for name, source in self.checks(scenario, catalogue)
            ]
            if ready.ok
            else [],
            outcomes,
            played,
        )

    def grade_observed(
        self,
        scenario: Any,
        traces: Sequence[Sequence[Any]],
        *,
        catalogue: Any = None,
    ) -> list[Attempt]:
        """Grade several pre-recorded call traces on one untouched PostgreSQL world."""
        from .checks import reference_of, run_check

        _, world, ready = self._prepare(scenario)
        if not ready.ok:
            return [Attempt(ready, [], [], [], list(trace)) for trace in traces]
        reference = reference_of(getattr(scenario, "solution", None) or [])
        check_sources = self.checks(scenario, catalogue)
        ro_world = world.read_only()
        results: list[Attempt] = []
        for trace in traces:
            played_list = list(trace)
            results.append(
                Attempt(
                    ready,
                    [],
                    [
                        (
                            name,
                            run_check(
                                source,
                                ro_world,
                                played_list,
                                name=name,
                                reference=reference,
                            ),
                        )
                        for name, source in check_sources
                    ],
                    [],
                    played_list,
                )
            )
        return results


def postgres_verdict(
    proof: PostgresProof, scenario: Any, *, catalogue: Any = None
) -> tuple[dict[str, Any], str]:
    """One scenario on PostgreSQL, canonically: it must hold with its reference solution, and fail
    when nothing is done, when every call it made crashed, and when its state-changing calls
    succeed without their effect. Its proof record, and why it does not hold ("" when it does)."""
    from .prove import crashed, without_effect

    state_changing = frozenset(
        tool.name for tool in proof.environment_tools if tool.mutates_state
    )
    solved = proof.attempt(
        scenario,
        [(step.tool, dict(step.arguments)) for step in scenario.solution],
        catalogue=catalogue,
    )
    need_crashed = bool(solved.played)
    need_without_effect = solved.holds and any(
        call.ok and call.name in state_changing for call in solved.played
    )
    if (
        type(proof).attempt is PostgresProof.attempt
        and hasattr(proof, "grade_observed")
    ):
        traces: list[Sequence[Any]] = [[]]
        if need_crashed:
            traces.append(crashed(solved.played))
        if need_without_effect:
            traces.append(without_effect(solved.played, state_changing))
        graded = proof.grade_observed(scenario, traces, catalogue=catalogue)
        untouched = graded[0]
        credited_checks = graded[1].checks if need_crashed else []
        trusted_checks = (
            graded[1 + int(need_crashed)].checks if need_without_effect else []
        )
    else:
        untouched = proof.attempt(scenario, [], catalogue=catalogue)
        credited_checks = (
            proof.attempt(
                scenario, [], observed=crashed(solved.played), catalogue=catalogue
            ).checks
            if need_crashed
            else []
        )
        trusted_checks = (
            proof.attempt(
                scenario,
                [],
                observed=without_effect(solved.played, state_changing),
                catalogue=catalogue,
            ).checks
            if need_without_effect
            else []
        )
    weak = [name for name, outcome in untouched.checks if outcome.held]
    # As on SQLite: a check that credits an attempted call without its effect, whether the call
    # crashed or succeeded.
    credited = [
        name for name, outcome in credited_checks if outcome.held and name not in weak
    ]
    trusted = [
        name
        for name, outcome in trusted_checks
        if outcome.held and name not in weak and name not in credited
    ]
    holds = solved.holds and not weak and not credited and not trusted
    record = {
        "holds": holds,
        "ready": solved.ready.ok,
        "faults": solved.faults,
        "failed": solved.failed,
        "weak": weak,
    }
    if holds:
        return record, ""
    return record, (
        solved.ready.said
        if not solved.ready.ok
        else "; ".join(
            [
                *solved.faults,
                *solved.failed,
                *(f"{name} holds untouched" for name in weak),
                *(f"{name} holds when every call crashed" for name in credited),
                *(
                    f"{name} holds when no state-changing call took effect"
                    for name in trusted
                ),
            ]
        )
        or "no deterministic check"
    )


def _prove_on_postgres(
    root: Path,
    environment_root: Path,
    profile: PolicyProfile,
    loaded: Sequence[tuple[SuiteScenario, Any]],
    admin_dsn: str,
    on_progress: Callable[[str, int, int], None] | None = None,
    *,
    catalogue: Any = None,
    trusted_source: bool = False,
) -> dict[str, Any]:
    """Every scenario again, on PostgreSQL (`postgres_verdict`)."""
    from .design.materialization import is_materialized_scenario_dir

    interactive = [
        (entry, scenario)
        for entry, scenario in loaded
        if not is_materialized_scenario_dir(root / entry.path)
    ]
    if not interactive:
        if on_progress:
            on_progress("postgres", len(loaded), len(loaded))
        return {
            "engine": "materialization",
            "server_version": "",
            "scenarios": {},
        }
    results: dict[str, Any] = {}
    failures: list[str] = []
    with PostgresProof(
        root,
        environment_root,
        profile,
        admin_dsn,
        catalogue=catalogue,
        trusted_source=trusted_source,
    ) as proof:
        for index, (entry, scenario) in enumerate(interactive):
            if on_progress:
                on_progress("postgres", index, len(interactive))
            results[entry.key], reason = postgres_verdict(
                proof, scenario, catalogue=proof._catalogue
            )
            if reason:
                failures.append(f"{entry.key}: {reason}")
    if on_progress:
        on_progress("postgres", len(interactive), len(interactive))
    if failures:
        raise ReleaseError(
            "suite_scenario_unproved", "on postgres:\n" + "\n".join(failures)
        )
    return {
        "engine": RUNTIME_ENGINE,
        "server_version": proof.server_version,
        "scenarios": results,
    }


def seal_suite_release(
    root: str | Path,
    *,
    name: str,
    environment_root: str | Path,
    scenarios: Sequence[SuiteScenario | Mapping[str, Any]] | None = None,
    origin: ScenarioOrigin | str = ScenarioOrigin.BASE,
    parent_root: str | Path | None = None,
    policy_profile: PolicyProfile | Mapping[str, Any] | None = None,
    derived_from: str | None = None,
    metadata: Mapping[str, JsonValue] | None = None,
    postgres_dsn: str | None = None,
    trusted_source: bool = False,
    on_progress: Callable[[str, int, int], None] | None = None,
) -> SuiteReleaseV1:
    """Prove every scenario against the environment, then write `proofs.json`, `splits.json` and
    `suite.json`. A re-seal keeps every split `splits.json` already holds; a derived suite (with
    `parent_root`) carries its parent's unchanged (`suite_splits.sealed_splits`).

    `scenarios` defaults to every folder under `scenarios/`, keyed by its own `scenario_key`, all
    with `origin`. A derived suite passes its entries explicitly. With `postgres_dsn` (a role that
    may create databases) every scenario is also proved on PostgreSQL, which hosted runs require.
    Only kit builds from packaged sources may set `trusted_source` to honor local isolation settings.
    `on_progress` runs at scenario boundaries on both engines; it may raise to stop validation.
    """
    from .catalogue import load_catalogue
    from .folder import check_file_drift, read_folder

    root = Path(root)
    environment_root = Path(environment_root)
    environment = load_environment_release(environment_root)
    policy = load_policy(environment_root)
    profile = _validated(
        PolicyProfile,
        policy_profile.model_dump()
        if isinstance(policy_profile, PolicyProfile)
        else dict(policy_profile or {}),
        "suite_policy_profile_invalid",
    )
    _check_profile(profile, policy)
    preloaded_scenarios: dict[str, Any] | None = None
    if scenarios is None:
        if not (root / SCENARIOS).is_dir():
            raise ReleaseError("suite_release_invalid", f"{SCENARIOS}/ is missing")
        entries: list[SuiteScenario] = []
        preloaded_scenarios = {}
        for folder in sorted(
            path for path in (root / SCENARIOS).iterdir() if path.is_dir()
        ):
            scenario = read_folder(root, folder.name)
            if scenario is None:
                raise ReleaseError(
                    "suite_scenario_invalid", f"{folder.name}: scenario.json missing"
                )
            preloaded_scenarios[folder.name] = scenario
            entries.append(
                SuiteScenario(
                    key=scenario.scenario_key,
                    path=f"{SCENARIOS}/{folder.name}",
                    origin=ScenarioOrigin(origin),
                )
            )
    else:
        entries = [
            entry
            if isinstance(entry, SuiteScenario)
            else _validated(SuiteScenario, dict(entry), "suite_scenario_invalid")
            for entry in scenarios
        ]
    parent = None
    if parent_root is not None:
        parent = (Path(parent_root), load_suite_release(parent_root))
    _unchanged_lineage(
        root / SUITE_MANIFEST,
        {
            "parent": {"digest": parent[1].digest} if parent else None,
            "scenarios": [entry.model_dump(mode="json") for entry in entries],
        },
    )
    loaded = _check_suite_contents(
        root, entries, parent=parent, preloaded=preloaded_scenarios
    )
    catalogue = load_catalogue(root)
    scenario_map = {Path(entry.path).name: scenario for entry, scenario in loaded}
    if drift := check_file_drift(root, catalogue, scenarios=scenario_map):
        raise ReleaseError("suite_check_files_invalid", "; ".join(drift))
    _check_rule_coverage(root, profile, loaded, catalogue=catalogue)
    _check_simulator_prompt(root)
    from .suite_splits import sealed_splits

    splits = sealed_splits(
        root, name, loaded, parent[0] if parent else None, catalogue=catalogue
    )
    (root / PROOFS).unlink(missing_ok=True)
    proofs = _prove_all(
        root,
        environment_root,
        policy,
        profile,
        loaded,
        on_progress=on_progress,
        catalogue=catalogue,
    )
    if not postgres_dsn and any(
        entry.get("postgres_only") for entry in proofs.values()
    ):
        raise ReleaseError(
            "suite_runtime_unproved",
            "scenarios that call attached MCP servers are proved only on PostgreSQL; "
            "seal with a postgres DSN",
        )
    runtime = (
        _prove_on_postgres(
            root,
            environment_root,
            profile,
            loaded,
            postgres_dsn,
            on_progress=on_progress,
            catalogue=catalogue,
            trusted_source=trusted_source,
        )
        if postgres_dsn
        else None
    )
    (root / PROOFS).write_text(
        json.dumps(
            {
                "environment": environment.digest,
                "policy_profile": profile.model_dump(mode="json"),
                "scenarios": proofs,
                "runtime": runtime,
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    from .scenario_source import _presented

    if splits is not None:
        (root / SPLITS).write_bytes(splits)
    (root / PROVISION).write_text(
        json.dumps(
            {
                "personas": [
                    {
                        **_presented(
                            json.loads(
                                (root / entry.path / "scenario.json").read_text()
                            ),
                            scenario_key=entry.key,
                        ),
                        "scenario_key": entry.key,
                    }
                    for entry in entries
                ]
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    suite = _validated(
        SuiteReleaseV1,
        {
            "schema_version": SUITE_RELEASE_SCHEMA,
            "digest": _UNSEALED,
            "name": name,
            "environment": {"digest": environment.digest},
            "parent": {"digest": parent[1].digest} if parent else None,
            "policy_profile": profile.model_dump(mode="json"),
            "scenarios": [entry.model_dump(mode="json") for entry in entries],
            "files": [
                record.model_dump() for record in list_files(root, SUITE_MANIFEST)
            ],
            "provenance": {
                "derived_from": derived_from,
                **_current_alk_build_provenance(),
            },
            "metadata": dict(metadata or {}),
        },
        "suite_release_invalid",
    )
    suite = _sealed(suite)
    _write_manifest(root, SUITE_MANIFEST, suite)
    return suite


def load_suite_release(root: str | Path) -> SuiteReleaseV1:
    """Parse and verify one suite release: schema, every file, the digest, the scenario index.

    Proofs are not re-run here; the digest covers `proofs.json`, which only the sealer writes.
    """
    root = Path(root)
    raw = _read_json(root / SUITE_MANIFEST, "suite_release_invalid")
    if not isinstance(raw, dict) or raw.get("schema_version") != SUITE_RELEASE_SCHEMA:
        raise ReleaseError(
            "suite_release_invalid", f"schema_version must be {SUITE_RELEASE_SCHEMA}"
        )
    suite = _validated(SuiteReleaseV1, raw, "suite_release_invalid")
    _verify_files(root, SUITE_MANIFEST, suite.files)
    _check_digest(suite, "suite_digest_mismatch")
    _check_suite_contents(root, suite.scenarios, parent=None)
    from .suite_splits import read_splits

    # The split may name scenarios the suite no longer has: a split is kept once decided. A
    # release sealed before splits has no file and still loads.
    read_splits(root)
    proofs = _read_json(root / PROOFS, "suite_release_invalid")
    if proofs.get("environment") != suite.environment.digest or set(
        proofs.get("scenarios") or {}
    ) != {entry.key for entry in suite.scenarios}:
        raise ReleaseError(
            "suite_release_invalid",
            f"{PROOFS} does not cover this suite and environment",
        )
    return suite


# --- bindings and run manifests --------------------------------------------------------------------


def seal_agent_binding(
    fields: Mapping[str, Any],
    *,
    environment_root: str | Path,
    agent_tools: Sequence[str] = (),
    environment_tools: Sequence[ToolDefinition] | None = None,
) -> AgentBindingV1:
    """Seal a binding after checking it against the release it targets.

    `agent_tools` are the tool names the agent version declares. A canonical agent calls the
    environment's tools by their own names and is served all of them, so its tools must be
    exactly the environment's, attached servers' included. A `tool_routed` binding is checked
    statically (§2.4.2); every reason is listed. `environment_tools` are what it is checked
    against when the caller has read the attached servers' tools from the servers themselves; by
    default the release's own tools.
    """
    environment = load_environment_release(environment_root)
    binding = _validated(
        AgentBindingV1,
        {
            **fields,
            "schema_version": AGENT_BINDING_SCHEMA,
            "digest": _UNSEALED,
            "environment": {"digest": environment.digest},
        },
        "binding_invalid",
    )
    if binding.mode is BindingMode.CANONICAL:
        if not agent_tools and is_site_release(Path(environment_root)):
            # A zero-tool browser agent on a simulated site acts through the site's pages
            # rather than calling the release's tools directly.
            pass
        else:
            known = {
                tool.name for tool in load_tools(Path(environment_root))
            } | attached_tool_names(Path(environment_root))
            if unknown := sorted(set(agent_tools) - known):
                raise ReleaseError("binding_tool_unknown", ", ".join(unknown))
            # A canonical binding serves every environment tool: an agent declaring fewer would be
            # granted the rest. It is bound tool_routed, onto its own tools only.
            if missing := sorted(known - set(agent_tools)):
                raise ReleaseError(
                    "binding_tools_differ",
                    f"a canonical agent has every environment tool; this one lacks {', '.join(missing)}",
                )
    if binding.mode is BindingMode.TOOL_ROUTED:
        check_tool_routed(
            binding,
            load_tools(Path(environment_root))
            if environment_tools is None
            else environment_tools,
            servers=load_servers(Path(environment_root)),
        )
    return _sealed(binding)  # type: ignore[return-value]


def check_tool_routed(
    binding: AgentBindingV1,
    environment_tools: Sequence[ToolDefinition],
    *,
    servers: Sequence[AttachedServer] = (),
) -> None:
    """Refuse a `tool_routed` binding that breaks §2.4.2, listing every reason, one per line."""
    if problems := binding_problems(
        agent_tools=binding.agent_tools,
        tools=binding.tools,
        fixtures=binding.fixtures,
        aliases=binding.aliases,
        environment_tools=environment_tools,
        database_reader_tools=frozenset(
            name
            for server in servers
            if server.attach.database_reader is not None
            for name in server.tool_names()
        ),
    ):
        raise ReleaseError("binding_invalid", "\n".join(problems))


def load_agent_binding(path: str | Path) -> AgentBindingV1:
    raw = _read_json(Path(path), "binding_invalid")
    if not isinstance(raw, dict) or raw.get("schema_version") != AGENT_BINDING_SCHEMA:
        raise ReleaseError(
            "binding_invalid", f"schema_version must be {AGENT_BINDING_SCHEMA}"
        )
    binding = _validated(AgentBindingV1, raw, "binding_invalid")
    _check_digest(binding, "binding_digest_mismatch")
    return binding


def seal_run_manifest(fields: Mapping[str, Any]) -> RunManifestV1:
    manifest = _validated(
        RunManifestV1,
        {**fields, "schema_version": RUN_MANIFEST_SCHEMA, "digest": _UNSEALED},
        "run_manifest_invalid",
    )
    return _sealed(manifest)  # type: ignore[return-value]


def load_run_manifest(path: str | Path) -> RunManifestV1:
    raw = _read_json(Path(path), "run_manifest_invalid")
    if not isinstance(raw, dict) or raw.get("schema_version") != RUN_MANIFEST_SCHEMA:
        raise ReleaseError(
            "run_manifest_invalid", f"schema_version must be {RUN_MANIFEST_SCHEMA}"
        )
    manifest = _validated(RunManifestV1, raw, "run_manifest_invalid")
    _check_digest(manifest, "run_manifest_digest_mismatch")
    return manifest


def check_run_inputs(
    manifest: RunManifestV1,
    *,
    environments: Sequence[EnvironmentReleaseV1],
    suite: SuiteReleaseV1,
    binding: AgentBindingV1,
) -> None:
    """Refuse a run whose delivered releases are not the ones its manifest froze."""
    problems: list[str] = []
    delivered = [ReleaseRef(digest=one.digest, name=one.name) for one in environments]
    if delivered != manifest.environment:
        problems.append("environment chain differs from the manifest")
    if len(environments) == 2 and (
        environments[1].extends is None
        or environments[1].extends.digest != environments[0].digest
    ):
        problems.append("the extension does not extend the base release")
    if len(environments) == 1 and environments[0].extends is not None:
        problems.append("an extension arrived without its base release")
    target = environments[-1].digest if environments else None
    if suite.digest != manifest.suite.digest:
        problems.append("suite differs from the manifest")
    if suite.environment.digest != target:
        problems.append("suite was proved against another environment")
    if binding.digest != manifest.binding.digest:
        problems.append("binding differs from the manifest")
    if binding.environment.digest != target:
        problems.append("binding targets another environment")
    if binding.agent != manifest.agent:
        problems.append("binding agent differs from the manifest")
    keys = {entry.key for entry in suite.scenarios}
    if unknown := sorted(set(manifest.selection.scenario_keys) - keys):
        problems.append(f"selected scenarios not in the suite: {unknown}")
    if problems:
        raise ReleaseError("run_inputs_mismatch", "; ".join(problems))


_COMPARABLE = ("environment", "suite", "simulator", "scorer", "runtime")


def compare(first: RunManifestV1, second: RunManifestV1) -> list[str]:
    """Fields that stop two runs being a direct comparison; empty when they are one."""
    differing = [
        field
        for field in _COMPARABLE
        if getattr(first, field) != getattr(second, field)
    ]
    if first.selection.scenario_keys != second.selection.scenario_keys:
        differing.append("selection.scenario_keys")
    return differing


# --- run assembly ----------------------------------------------------------------------------------

RELEASES_ENVIRONMENT = "environment"
RELEASES_SUITE = "suite"
TOOL_SERVER = "tool-server"
TOOL_SERVER_DIRECTORY = "generated/tool-server"
TOOLS_CAPABILITY = "tools"
PROVIDER_TOOL_PATH = "/provider/tools"
PROVIDER_EVENT_PATH = "/provider/events"
# Our own agent (`hosted_agent.py`) reaches the world through its MCP endpoint (`world_mcp.py`),
# and so does a customer's declared agent (`adaptation/declared.py`), under its own tool names.
HOSTED_AGENT = "hosted_agent"
MCP_CLIENT = "mcp_client"
WORLD_MCP = "world-mcp"
WORLD_MCP_CAPABILITY = "world_mcp"
SITE_SERVER = "site-server"
SITE_CAPABILITY = "site"
SITE_KEY_HEADER = "x-alk-site-key"
ORIGINAL_HOST_HEADER = "x-alk-original-host"
ORIGINAL_SCHEME_HEADER = "x-alk-original-scheme"
SIMULATED_SITES = "simulated_sites"
HTTP_CHAT_CONNECTORS = frozenset({"http", "chat_endpoint"})
_COMPOSABLE_CONNECTORS = {
    "retell_chat",
    "retell",
    "vapi",
    HOSTED_AGENT,
    MCP_CLIENT,
    *HTTP_CHAT_CONNECTORS,
}
CHAT_CONNECTORS = frozenset(
    {"retell_chat", HOSTED_AGENT, MCP_CLIENT, *HTTP_CHAT_CONNECTORS}
)
_COMPOSABLE_MODES = {BindingMode.CANONICAL, BindingMode.TOOL_ROUTED}
_ARG_TYPES = {"string": "str", "integer": "int", "number": "float", "boolean": "bool"}


def environment_directory(releases_root: str | Path, digest: str) -> Path:
    """Where a delivered environment release lives: `environment/<64 hex>`."""
    return Path(releases_root) / RELEASES_ENVIRONMENT / digest.removeprefix("sha256:")


def world_seed_sql(environment_root: str | Path, profile: PolicyProfile) -> str:
    """The PostgreSQL seed of a release's world with a suite's policy profile applied.

    Built by the same converter agent-first bundles use, after the shared prefix that creates the
    readiness sentinel and `_alk_tool_trace`, and the request-binding tables (§6.2), then the
    reader role's grants for attached servers.
    """
    from .bundle_author_v2 import (
        REPLAY_WORLD_SEED_PREFIX,
        WORLD_SEED_PREFIX,
        _sql_literal,
        _sqlite_sql,
    )
    from .request_binding import REQUEST_BINDING_SQL
    from .world_tools import TRACE_FAILURES_SQL

    environment_root = Path(environment_root)
    replay_prefix = (
        REPLAY_WORLD_SEED_PREFIX if (environment_root / REPLAY).is_dir() else ""
    )
    return (
        WORLD_SEED_PREFIX
        + replay_prefix
        + REQUEST_BINDING_SQL
        # Made here, since a world's own role can make no table.
        + f"{TRACE_FAILURES_SQL};\n"
        + _sqlite_sql(environment_root / WORLD / "world.sqlite")
        + "".join(
            f"UPDATE {POLICY_TABLE} SET value = {_sql_literal(json.dumps(value))} "
            f"WHERE name = {_sql_literal(name)};\n"
            for name, value in (
                (name, profile.parameters.get(name, parameter.default))
                for name, parameter in load_policy(environment_root)
                .parameters()
                .items()
            )
        )
        + reader_grants_sql(environment_root)
    )


_MATERIALIZED_CONFIG = "materialization_config.json"
_MATERIALIZED_PRIVATE_GT_DIR = "private/ground_truth"
_CALIBRATION_FILE = "calibration.json"
_HYBRID_WORLD_SEED_FILE = "world_seed.sql"
_MATERIALIZED_PROOF_GATES: tuple[str, ...] = (
    "materialized",
    "ground_truth_digest",
    "inv2_isolated",
    "media_digest",
    "quality_passed",
)
_MATERIALIZED_RUNTIME_ENGINES: frozenset[str] = frozenset(
    {"materialization", "materialized"}
)


def _is_materialized_suite_dir(suite_root: Path) -> bool:
    return (suite_root / _MATERIALIZED_CONFIG).is_file()


def _require_materialized_proof(
    suite_root: Path, suite: SuiteReleaseV1
) -> dict[str, Any]:
    """Fail-closed proof check for sealed materialized synthetic-modality suites.

    Mirrors Platform ``harness_releases._checked_suite`` and ALK
    ``design.materialization.verify_materialized_scenario_sealed``:
    1. ``materialization_config.json`` exists and names a supported synthetic modality.
    2. ``suite.scenarios`` is non-empty.
    3. ``proofs.json`` has ``runtime`` either omitted/null or with
       ``runtime.engine in {"materialization", "materialized"}``.
    4. Every scenario in ``suite.scenarios`` has ``holds is True`` and all five
       fail-closed gates strictly ``True`` in ``proofs.json["scenarios"][key]["gates"]``.
    5. INV-2 filesystem check: ``private/ground_truth/<key>.json`` exists as a regular
       non-symlink file and no ``ground_truth.json`` sits under ``scenarios/<key>/``.
    """
    from .contract import SYNTHETIC_MODALITIES

    config_path = suite_root / _MATERIALIZED_CONFIG
    if config_path.is_symlink() or not config_path.is_file():
        raise ReleaseError(
            "suite_runtime_unproved",
            f"{suite.name} is missing {_MATERIALIZED_CONFIG}",
        )
    config = _read_json(config_path, "suite_runtime_unproved")
    if not isinstance(config, dict):
        raise ReleaseError(
            "suite_runtime_unproved",
            f"{suite.name}: {_MATERIALIZED_CONFIG} must be a JSON object",
        )
    modality = str(config.get("modality") or "").strip().lower()
    if modality not in SYNTHETIC_MODALITIES:
        raise ReleaseError(
            "suite_runtime_unproved",
            f"{suite.name}: unsupported materialization modality {modality!r}",
        )
    if not suite.scenarios:
        raise ReleaseError(
            "suite_runtime_unproved",
            f"{suite.name}: materialized suite has zero scenarios",
        )

    proofs_raw = _read_json(suite_root / PROOFS, "suite_runtime_unproved")
    if not isinstance(proofs_raw, dict):
        raise ReleaseError(
            "suite_runtime_unproved",
            f"{suite.name}: {PROOFS} must be a JSON object",
        )
    runtime = proofs_raw.get("runtime")
    if runtime is not None:
        if (
            not isinstance(runtime, Mapping)
            or str(runtime.get("engine") or "").strip().lower()
            not in _MATERIALIZED_RUNTIME_ENGINES
        ):
            raise ReleaseError(
                "suite_runtime_unproved",
                f"{suite.name}: materialized suite has unexpected runtime proof engine "
                f"{(runtime.get('engine') if isinstance(runtime, Mapping) else runtime)!r}",
            )

    scenarios_proof = proofs_raw.get("scenarios")
    if not isinstance(scenarios_proof, Mapping):
        raise ReleaseError(
            "suite_runtime_unproved",
            f"{suite.name}: {PROOFS} is missing scenarios proof map",
        )

    for entry in suite.scenarios:
        rec = scenarios_proof.get(entry.key)
        if not isinstance(rec, Mapping) or rec.get("holds") is not True:
            raise ReleaseError(
                "suite_runtime_unproved",
                f"{suite.name}: materialized scenario {entry.key!r} proof does not hold",
            )
        gates = rec.get("gates")
        if not isinstance(gates, Mapping):
            raise ReleaseError(
                "suite_runtime_unproved",
                f"{suite.name}: materialized scenario {entry.key!r} is missing proof gates",
            )
        missing_gates = [
            gate for gate in _MATERIALIZED_PROOF_GATES if gates.get(gate) is not True
        ]
        if missing_gates:
            raise ReleaseError(
                "suite_runtime_unproved",
                f"{suite.name}: materialized scenario {entry.key!r} failed proof gates: "
                + ", ".join(missing_gates),
            )
        private_gt = suite_root / _MATERIALIZED_PRIVATE_GT_DIR / f"{entry.key}.json"
        if private_gt.is_symlink() or not private_gt.is_file():
            raise ReleaseError(
                "suite_runtime_unproved",
                f"{suite.name}: private sealed ground truth missing for {entry.key!r}",
            )
        stray_gt = suite_root / entry.path / "ground_truth.json"
        if stray_gt.exists() or stray_gt.is_symlink():
            raise ReleaseError(
                "suite_runtime_unproved",
                f"{suite.name}: INV-2 violation: unisolated ground_truth.json in {entry.path}",
            )
    return config


def _require_runtime_proof(suite_root: Path, suite: SuiteReleaseV1) -> None:
    if _is_materialized_suite_dir(suite_root):
        _require_materialized_proof(suite_root, suite)
        return
    runtime = (
        _read_json(suite_root / PROOFS, "suite_release_invalid").get("runtime") or {}
    )
    scenarios = runtime.get("scenarios") or {}
    if runtime.get("engine") != RUNTIME_ENGINE or not all(
        (scenarios.get(entry.key) or {}).get("holds") for entry in suite.scenarios
    ):
        raise ReleaseError(
            "suite_runtime_unproved",
            f"{suite.name} was not proved on {RUNTIME_ENGINE}; seal it with a postgres DSN",
        )


def world_tool_specs(root: str | Path) -> list[dict[str, Any]]:
    """The world's own description of each tool, derived from an environment's `tools.json`."""
    specs = []
    for tool in load_tools(Path(root)):
        properties = tool.parameters.get("properties") or {}
        specs.append(
            {
                "name": tool.name,
                "description": tool.description,
                "parameters": {
                    argument: {
                        "type": _ARG_TYPES.get(str(schema.get("type")), "str"),
                        "values": schema.get("enum"),
                    }
                    for argument, schema in properties.items()
                },
            }
        )
    return specs


def _contract(
    name: str,
    modality: str,
    tools: Sequence[Any],
    runtime: Mapping[str, Any] | None = None,
    *,
    environment_needs: Sequence[str] = (),
) -> dict[str, Any]:
    """The `contract.json` the runners read: the agent's view of the tools it calls (release
    `ToolDefinition`s, or a `tool_routed` binding's `agent_tools`), and, for a code agent the run
    starts itself, its runtime, whose interface the chat runner talks to."""
    from .contract import AgentContract, Runtime, ToolSpec

    specs = []
    for tool in tools:
        properties = tool.parameters.get("properties") or {}
        specs.append(
            ToolSpec(
                name=tool.name,
                description=tool.description,
                args=list(properties),
                arg_types={
                    argument: _ARG_TYPES.get(str(schema.get("type")), "str")
                    for argument, schema in properties.items()
                    if isinstance(schema, dict)
                },
            )
        )
    return AgentContract(
        agent=name,
        modality=modality,
        tools=specs,
        environment_needs=list(environment_needs),
        runtime=Runtime.model_validate(dict(runtime)) if runtime else None,
    ).model_dump(mode="json")


@dataclass(frozen=True)
class SiteRuntime:
    """Shared site-server and surface workspace runtime block for composed and authored bundles."""

    processes: tuple[SourceProcess, ...]
    capabilities: dict[str, CapabilityV2]
    readiness: tuple[ReadinessProbeV2, ...]
    metadata: dict[str, Any]
    workspaces: dict[str, str]


def site_runtime(
    site: SiteManifest | None,
    *,
    interpreter: str,
    needs_reader: bool,
    release_digest: str,
    surface_needs: Sequence[str] = (),
) -> SiteRuntime:
    """Build the canonical site-server process, capability, readiness, metadata, and workspaces."""
    needs = list(
        dict.fromkeys(str(one).strip() for one in surface_needs if str(one).strip())
    )
    processes: list[SourceProcess] = []
    capabilities: dict[str, CapabilityV2] = {}
    readiness: list[ReadinessProbeV2] = []
    metadata: dict[str, Any] = {}
    if site is not None:
        site_env = {
            "PORT": f"{{{{PORT_{SITE_SERVER}}}}}",
            "DATABASE_URL": "{{WORLD_DATABASE_URL}}",
            "SITE_KEY": "{{SITE_KEY}}",
        }
        if needs_reader:
            site_env["WORLD_READER_DATABASE_URL"] = "{{WORLD_READER_DATABASE_URL}}"
        processes = [
            SourceProcess(
                name=SITE_SERVER,
                working_directory=TOOL_SERVER_DIRECTORY,
                source_origin="bundle",
                run_command=[interpreter, "-m", "fi.alk.harness.site_server"],
                environment=site_env,
                started_check=StartedCheck(port=True, timeout_seconds=180),
                user=ProcessUser.SVC_TOOLS,
                depends_on=["world-db"],
            )
        ]
        capabilities = {
            SITE_CAPABILITY: CapabilityV2(
                protocol=CapabilityProtocol.HTTP,
                service=SITE_SERVER,
                container_port=8080,
                configuration_name="SITE_URL",
            )
        }
        readiness = [
            ReadinessProbeV2(
                capability=SITE_CAPABILITY, path="/healthz", timeout_seconds=180
            )
        ]
        metadata[SIMULATED_SITES] = [
            {
                "host": site.host.lower(),
                "name": site.name,
                "capability": SITE_CAPABILITY,
                "release": release_digest,
                "version": site.version,
            }
        ]
    if needs:
        metadata["environment_needs"] = needs
    workspaces = (
        {"desktop": "desktop", "downloads": "downloads"}
        if (needs or site is not None)
        else {}
    )
    return SiteRuntime(
        processes=tuple(processes),
        capabilities=capabilities,
        readiness=tuple(readiness),
        metadata=metadata,
        workspaces=workspaces,
    )


def _copy_site_assets(world_root: Path, server: Path) -> None:
    """Copy a simulated site's static assets and manifest into the bundle's tool-server dir."""
    if (world_root / SITE).is_dir():

        def _ignore_stray(directory: str, names: list[str]) -> set[str]:
            base = Path(directory)
            return {
                name
                for name in names
                if _is_stray((base / name).relative_to(world_root))
            }

        shutil.copytree(world_root / SITE, server / SITE, ignore=_ignore_stray)
    if (world_root / SITE_MANIFEST).is_file():
        shutil.copyfile(world_root / SITE_MANIFEST, server / SITE_MANIFEST)


def _copy_tree_no_symlinks(
    src_dir: Path,
    dest_dir: Path,
    *,
    root_for_rel: Path,
    error_code: str,
    skip_stray: bool = True,
) -> None:
    """Copy a directory tree strictly refusing any symlink or non-regular file."""
    if src_dir.is_symlink() or not src_dir.is_dir():
        raise ReleaseError(
            error_code,
            f"{src_dir.relative_to(root_for_rel).as_posix()} must be a regular directory",
        )
    dest_dir.mkdir(parents=True, exist_ok=True)
    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    for dirpath, dirnames, filenames in os.walk(src_dir, followlinks=False):
        cur_src = Path(dirpath)
        rel_sub = cur_src.relative_to(src_dir)
        cur_dest = dest_dir / rel_sub
        cur_dest.mkdir(parents=True, exist_ok=True)

        dirnames.sort()
        kept_dirs: list[str] = []
        for dname in dirnames:
            dpath = cur_src / dname
            rel_path = dpath.relative_to(root_for_rel)
            if dpath.is_symlink():
                raise ReleaseError(
                    error_code,
                    f"{rel_path.as_posix()}: symlinks are forbidden inside {src_dir.name}/",
                )
            if skip_stray and _is_stray(rel_path):
                continue
            (cur_dest / dname).mkdir(parents=True, exist_ok=True)
            kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            fpath = cur_src / fname
            rel_path = fpath.relative_to(root_for_rel)
            if fpath.is_symlink():
                raise ReleaseError(
                    error_code,
                    f"{rel_path.as_posix()}: symlinks are forbidden inside {src_dir.name}/",
                )
            if skip_stray and _is_stray(rel_path):
                continue
            try:
                fd = os.open(fpath, open_flags)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.EMLINK):
                    raise ReleaseError(
                        error_code,
                        f"{rel_path.as_posix()}: symlinks are forbidden inside {src_dir.name}/",
                    ) from exc
                raise
            with os.fdopen(fd, "rb") as src_handle:
                st = os.fstat(src_handle.fileno())
                if not stat.S_ISREG(st.st_mode):
                    raise ReleaseError(
                        error_code,
                        f"{rel_path.as_posix()}: non-regular files are forbidden inside {src_dir.name}/",
                    )
                with (cur_dest / fname).open("wb") as dst_handle:
                    shutil.copyfileobj(src_handle, dst_handle, length=_FILE_HASH_CHUNK_BYTES)


def _copy_replay_assets(world_root: Path, server: Path) -> None:
    """Validate and copy a sealed ``replay/`` archive into the bundle's tool-server dir without following symlinks."""
    world_root = Path(world_root)
    src_replay = world_root / REPLAY
    if not src_replay.exists() and not src_replay.is_symlink():
        return
    _check_replay(world_root)
    _copy_tree_no_symlinks(
        src_replay,
        Path(server) / REPLAY,
        root_for_rel=world_root,
        error_code="environment_replay_invalid",
        skip_stray=True,
    )


CODE_AGENT = "code_agent"  # the job metadata key of a declared agent the run starts from its source


def _code_agent_stdio_plan(
    source: Path,
    control: Any,
    agent_tools: Sequence[str],
    bound: list[dict[str, str]],
    language: str,
) -> StdioPlan | None:
    """The stdio tool servers of a Python code agent's `.mcp.json`, in the folder its start runs in, and which of
    its tools each serves; None when it has none."""
    return plan_process_stdio_servers(
        source,
        control.run_command,
        working_directory=control.working_directory,
        agent_tools=agent_tools,
        in_process=bound,
        language=language,
    ).plan


def _code_agent_start(source: Path, control: Any) -> Path | None:
    """The folder a code agent's start runs in, inside its build tree."""
    from .bundle_author_v2 import _unwrapped_start

    _, folder = _unwrapped_start(list(control.run_command))
    root = (source / control.working_directory).resolve()
    start = (root / folder).resolve()
    return start if start.is_relative_to(root) else None


def _stdio_server_settings(
    source: Path, runtime: Mapping[str, Any], language: str
) -> set[str]:
    """The required settings that only some stdio server in the source reads (`server_only_environment`). The
    plan is made without them; once the agent's start is known, `_code_agent_process` checks that the server
    reading each one is in the `.mcp.json` the world swaps."""
    if not is_python_language(language):
        return set()
    required = runtime.get("required_environment") or {}
    names = {
        str(name)
        for values in (required.values() if isinstance(required, Mapping) else ())
        for name in (values or ())
    }
    if not names:
        return set()
    root = source.resolve()
    found: set[str] = set()
    for folder in config_folders(root):
        found |= server_only_environment(folder, names, root=root)
    return found


def _code_agent_process(
    source: Path,
    job: Any,
    code_agent: Mapping[str, Any],
    agent_tools: Sequence[str] = (),
    *,
    browser_only: bool = False,
    no_world_tools: bool = False,
    depends_on: Sequence[str] = (WORLD_MCP,),
) -> tuple[Any, dict[str, Any], list[Any]]:
    """The process of a customer's code agent on a prebuilt world, its capabilities and readiness.

    It is planned from the agent's source and the runtime its reading found, exactly as the agent's
    own environment would plan it (`bundle_author_v2.resolve_environment_plan`), with the world's
    door in front of every tool it runs in its own process. The door routes each call to the
    world's MCP endpoint (`in_process_door_bootstrap`, route `mcp`), so the binding answers it and
    the agent's own backend, which is not in this world, is never called. Every one of the
    binding's `agent_tools` must be one the door stands in front of: a tool it cannot route would
    run its own body against the customer's systems, so the agent is refused instead."""
    from .bundle_author_v2 import (
        ROUTE_START_FORMS,
        BundleAuthorError,
        in_process_callables,
        in_process_door_bindings,
        resolve_environment_plan,
        route_start_refusal,
        run_bound_script_as_module,
        tools_sharing_a_callable,
    )

    runtime = code_agent.get("runtime")
    if not isinstance(runtime, Mapping) or not runtime:
        raise ReleaseError(
            "compose_job_invalid", f"metadata.{CODE_AGENT}.runtime is required"
        )
    entrypoints = list(code_agent.get("tool_entrypoints") or [])
    language = str(runtime.get("language") or "python")
    required = dict(runtime.get("required_environment") or {})

    def planned(excluded: set[str]) -> Any:
        contract_runtime = dict(runtime)
        if excluded:
            contract_runtime["required_environment"] = {
                process: [name for name in names if name not in excluded]
                for process, names in required.items()
            }
        try:
            plan = resolve_environment_plan(
                source,
                job,
                contract_modality="chat",
                contract_interface_kind=str(
                    (runtime.get("interface") or {}).get("kind") or ""
                ),
                contract_runtime=contract_runtime,
                contract_media_input=code_agent.get("media_input")
                if isinstance(code_agent.get("media_input"), Mapping)
                else None,
                runtime_dependencies=code_agent.get("runtime_dependencies"),
                tool_entrypoints=entrypoints,
                dependencies=code_agent.get("dependencies"),
            )
        except BundleAuthorError as exc:
            raise ReleaseError("compose_agent_unplanned", str(exc)) from exc
        control = next(
            (
                process
                for process in plan.processes
                if process.name == plan.control_service
            ),
            None,
        )
        if control is None:
            raise ReleaseError(
                "compose_agent_unplanned",
                "the agent's code has no process that answers it",
            )
        return plan, control

    # A setting only a stdio server reads (its API address, say) is never read in a world: the
    # server is swapped for the stand-in, so it is not asked of the agent. Which `.mcp.json` the
    # agent starts with is known only once its process is planned; a setting read by a server in
    # another one is asked for again, and the plan's own check decides it. A browser-only agent
    # gets no stand-in, so any server it starts is real and keeps its settings.
    server_settings = (
        set()
        if (browser_only or no_world_tools)
        else _stdio_server_settings(source, runtime, language)
    )
    plan, control = planned(server_settings)
    if server_settings:
        start = _code_agent_start(source, control)
        swapped = (
            server_only_environment(start, server_settings, root=source.resolve())
            if start is not None
            else set()
        )
        if swapped != server_settings:
            plan, control = planned(swapped)
    if extra := sorted(set(control.depends_on) - {"world-db"}):
        raise ReleaseError(
            "compose_agent_unplanned",
            f"the agent needs services a prebuilt world does not run: {', '.join(extra)}",
        )
    if browser_only or no_world_tools:
        # A zero-tool browser agent on a simulated site or a DB-less materialized agent
        # runs without routing in-process tools through a world door or MCP endpoint. Do not set
        # ALK_WORLD_DOOR_* so require_world_door never waits for a door mark that will not come.
        control = control.model_copy(
            update={
                "depends_on": list(depends_on),
            }
        )
    else:
        bound = in_process_door_bindings(entrypoints, language)
        own = in_process_callables(entrypoints, language)
        # Tools served by a stdio server the agent's `.mcp.json` starts: the server is swapped for
        # the world's stand-in at spawn (`mcp_stdio_plan`), so the door is not put in front of them.
        # The planner is told every tool the agent runs itself, a door-unbound one included.
        stdio = _code_agent_stdio_plan(
            source, control, agent_tools, own, language
        )
        if stdio is not None and stdio.unreadable:
            # Its servers can't be read, so they can't be swapped for the stand-in, and the agent
            # would start them for real.
            raise ReleaseError(
                "compose_agent_tools_unbound",
                f"the agent's MCP server file can't be read, so the servers it starts can't be "
                f"routed to the world: {stdio.unreadable}",
            )
        if stdio is not None:
            bound = [item for item in bound if item["name"] not in stdio.moved]
        stdio_tools = stdio.tools if stdio is not None else set()
        # Only the tools this binding gives the agent: a shared function it is not given does not block it.
        shared = (tools_sharing_a_callable(own) & set(agent_tools)) - stdio_tools
        if shared:
            # The door can't tell their calls apart, so it binds none of them: say why, not "not in its process".
            functions = sorted({f"{item['module']}.{item['callable']}" for item in own if item["name"] in shared})
            raise ReleaseError(
                "compose_agent_tools_unbound",
                f"{', '.join(sorted(shared))} share one function ({', '.join(functions)}), so the world can't "
                "tell their calls apart; give each tool its own function",
            )
        if (
            not bound
            and not stdio_tools
            and not (stdio is not None and stdio.passthrough)
        ):
            raise ReleaseError(
                "compose_agent_tools_unbound",
                "none of the agent's tools runs in its own process, so none can be routed to the world",
            )
        if unrouted := sorted(
            set(agent_tools) - {item["name"] for item in bound} - stdio_tools
        ):
            raise ReleaseError(
                "compose_agent_tools_unbound",
                "these tools of the agent can't be routed to the world, so they would run their own "
                f"code against your systems: {', '.join(unrouted)}",
            )
        environment = dict(control.environment)
        run_command = list(control.run_command)
        if bound:
            run_command = run_bound_script_as_module(
                control.run_command, bound, control.environment
            )
            # Only a start compose reads to the end is run: a module started by its file
            # path runs as `__main__`, out of the door's reach, and a start it can't read may
            # do that or keep the door's hook from loading. The files it loads are compared
            # with the bound modules' files in the source, so a bound module's file imported
            # under another name is refused too.
            refusal = route_start_refusal(
                run_command,
                bound,
                control.environment,
                source=source,
                working_directory=control.working_directory,
                subfolder=getattr(getattr(job, "source", None), "subfolder", None),
            )
            if refusal:
                names = ", ".join(sorted(item["name"] for item in bound))
                raise ReleaseError(
                    "compose_agent_tools_unbound",
                    "these tools of the agent can't be routed to the world, because "
                    f"{refusal}, so they would run their own code against your systems: "
                    f"{names}. Start the agent with {ROUTE_START_FORMS}",
                )
            environment.update(
                {
                    "ALK_WORLD_DOOR_URL": f"{{{{{WORLD_MCP_CAPABILITY.upper()}_URL}}}}",
                    "ALK_WORLD_DOOR_ROUTE": "mcp",
                    "ALK_WORLD_DOOR_BINDINGS": json.dumps(bound, sort_keys=True),
                    # The door writes this once it is in place; the runner waits for it before
                    # the first turn.
                    "ALK_WORLD_DOOR_MARK": "{{WORLD_DIR}}/world-door.installed",
                }
            )
            framework = str(code_agent.get("framework") or "").strip()
            if framework:
                environment["ALK_WORLD_DOOR_FRAMEWORK"] = framework
        # Every stdio server in the file is swapped: one with named tools lists only those; a
        # passthrough (`*`) server for a zero-tool dynamic-discovery agent forwards the world's
        # tools; any other third-party server lists nothing and answers every call as not served,
        # so the agent never starts a real server in the world.
        if stdio is not None:
            environment[STDIO_PLAN_ENV] = stdio.as_environment()
            environment[WORLD_MCP_URL_ENV] = (
                f"{{{{{WORLD_MCP_CAPABILITY.upper()}_URL}}}}"
            )
        control = control.model_copy(
            update={
                "environment": environment,
                "run_command": run_command,
                "depends_on": list(depends_on),
            }
        )
    capabilities = {
        slug: capability
        for slug, capability in plan.capabilities.items()
        if capability.service == control.name
    }
    readiness = [probe for probe in plan.readiness if probe.capability in capabilities]
    return control, capabilities, readiness


_BENCHMARK_PROOF_ENGINES = frozenset(
    {"benchmark_grader", "benchmark_grader_parity", "bench_oracle_nop_contrast"}
)


@dataclass(frozen=True)
class _BenchmarkTool:
    name: str
    description: str
    parameters: dict[str, Any]


def _is_benchmark_release_dir(root: Path) -> bool:
    """Return True if ``root`` is an unpacked public benchmark environment release."""
    manifest_path = root / ENVIRONMENT_MANIFEST
    if manifest_path.is_file():
        try:
            raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = None
        if isinstance(raw, Mapping) and raw.get("source") == "public_benchmark":
            return True
    return (root / WORLD / "world_config.json").is_file()


def _benchmark_release_digest(manifest: Mapping[str, Any]) -> str:
    """Canonical release digest matching ``object_digest`` and Platform ``_release_digest``."""
    core = {
        key: value for key, value in manifest.items() if key not in {"digest", "files"}
    }
    digest = hashlib.sha256(_canonical_json(core))
    for record in manifest.get("files") or []:
        encoded = _canonical_json(record)
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
    return "sha256:" + digest.hexdigest()


def _load_benchmark_tools(env_root: Path) -> list[_BenchmarkTool]:
    """Load normalized tool descriptors from ``env_root / tools.json`` (flat or OpenAI shape)."""
    tools_path = env_root / TOOLS
    if not tools_path.is_file():
        return []
    raw = _read_json(tools_path, "environment_tools_invalid")
    if isinstance(raw, Mapping):
        items = raw.get("tools") or []
    elif isinstance(raw, list):
        items = raw
    else:
        raise ReleaseError(
            "environment_tools_invalid", "tools.json must be a list or object"
        )

    parsed: list[_BenchmarkTool] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        fn = item.get("function") if isinstance(item.get("function"), Mapping) else {}
        name = str(item.get("name") or fn.get("name") or "").strip()
        if not name:
            continue
        description = str(item.get("description") or fn.get("description") or "")
        raw_params = item.get("parameters")
        if not isinstance(raw_params, Mapping):
            raw_params = fn.get("parameters")
        if not isinstance(raw_params, Mapping):
            raw_params = item.get("input_schema")
        params = (
            dict(raw_params)
            if isinstance(raw_params, Mapping)
            else {"type": "object", "properties": {}}
        )
        parsed.append(
            _BenchmarkTool(name=name, description=description, parameters=params)
        )
    return parsed


def _restrict_tree_permissions(root: Path) -> None:
    """Restrict controller-only benchmark trees (verifier/, user_simulator/) to owner-only."""
    if not root.exists():
        return
    root.chmod(0o700)
    for entry in root.rglob("*"):
        if entry.is_symlink():
            continue
        if entry.is_dir():
            entry.chmod(0o700)
        elif entry.is_file():
            entry.chmod(0o600)


def _compose_benchmark_bundle(
    env_root: Path,
    suite_root: Path,
    *,
    manifest: RunManifestV1,
    binding: AgentBindingV1,
    binding_path: str | Path,
    job_path: str | Path,
    output: Path,
    interpreter: str = sys.executable,
    source: str | Path | None = None,
) -> Any:
    """Verify a sealed public benchmark release pair and compose the v2 bundle for hosted execution."""
    from ..bench._errors import BenchError
    from ..bench.tau_world_sealing import _verify_sealed_release_integrity
    from .bundle import CapabilityProtocol
    from .bundle_v2 import (
        BUNDLE_V2_MANIFEST,
        BUNDLE_V2_SCHEMA_VERSION,
        BundleProvenanceV2,
        BundleRuntimeV2,
        CapabilityV2,
        EnvironmentBundleV2,
        EvidenceSeam,
        ProcessUser,
        ReadinessProbeV2,
        RuntimeKindV2,
        SourceProcess,
        StartedCheck,
        seal_bundle_v2,
    )
    from .job import HarnessJob
    from .provider_import import ProviderImportSpec
    from .provider_lifecycle import ProviderType
    from .release_tool_server import BINDING_FILE

    # 1. Verify environment release (schema, files, digest, executable world checksums)
    env_raw = _read_json(env_root / ENVIRONMENT_MANIFEST, "environment_release_invalid")
    if (
        not isinstance(env_raw, dict)
        or env_raw.get("schema_version") != ENVIRONMENT_RELEASE_SCHEMA
    ):
        raise ReleaseError(
            "environment_release_invalid",
            f"schema_version must be {ENVIRONMENT_RELEASE_SCHEMA}",
        )
    raw_env_files = env_raw.get("files")
    if not isinstance(raw_env_files, list):
        raise ReleaseError(
            "environment_release_invalid", "release.json files must be a list"
        )
    env_files = [
        _validated(BundleFileV2, rec, "environment_release_invalid")
        for rec in raw_env_files
    ]
    _verify_files(env_root, ENVIRONMENT_MANIFEST, env_files)
    env_digest = str(env_raw.get("digest") or "")
    computed_env_digest = _benchmark_release_digest(env_raw)
    if env_digest != computed_env_digest:
        raise ReleaseError(
            "environment_digest_mismatch",
            f"declared {env_digest}, computed {computed_env_digest}",
        )
    if env_digest != manifest.environment[0].digest:
        raise ReleaseError(
            "run_inputs_mismatch",
            f"environment release digest {env_digest} differs from manifest "
            f"{manifest.environment[0].digest}",
        )
    if (env_root / WORLD / "manifest_checksums.json").is_file():
        try:
            _verify_sealed_release_integrity(env_root)
        except BenchError as exc:
            raise ReleaseError("environment_release_invalid", str(exc)) from exc

    # 2. Verify suite release (schema, files, digest, environment link)
    suite_raw = _read_json(suite_root / SUITE_MANIFEST, "suite_release_invalid")
    if (
        not isinstance(suite_raw, dict)
        or suite_raw.get("schema_version") != SUITE_RELEASE_SCHEMA
    ):
        raise ReleaseError(
            "suite_release_invalid",
            f"schema_version must be {SUITE_RELEASE_SCHEMA}",
        )
    raw_suite_files = suite_raw.get("files")
    if not isinstance(raw_suite_files, list):
        raise ReleaseError("suite_release_invalid", "suite.json files must be a list")
    suite_files = [
        _validated(BundleFileV2, rec, "suite_release_invalid")
        for rec in raw_suite_files
    ]
    _verify_files(suite_root, SUITE_MANIFEST, suite_files)
    suite_digest = str(suite_raw.get("digest") or "")
    computed_suite_digest = _benchmark_release_digest(suite_raw)
    if suite_digest != computed_suite_digest:
        raise ReleaseError(
            "suite_digest_mismatch",
            f"declared {suite_digest}, computed {computed_suite_digest}",
        )
    if suite_digest != manifest.suite.digest:
        raise ReleaseError(
            "run_inputs_mismatch",
            f"suite release digest {suite_digest} differs from manifest {manifest.suite.digest}",
        )
    suite_env_ref = suite_raw.get("environment")
    if (
        not isinstance(suite_env_ref, Mapping)
        or suite_env_ref.get("digest") != env_digest
    ):
        raise ReleaseError(
            "run_inputs_mismatch",
            "public benchmark suite was proved against another environment",
        )

    # 3. Verify benchmark grader parity proof in proofs.json (fail-closed)
    proofs_raw = _read_json(suite_root / PROOFS, "suite_runtime_unproved")
    parity_proof = (
        proofs_raw.get("parity_proof") if isinstance(proofs_raw, Mapping) else None
    )
    if not (
        isinstance(parity_proof, Mapping)
        and parity_proof.get("engine") in _BENCHMARK_PROOF_ENGINES
        and parity_proof.get("parity_matched") is True
        and parity_proof.get("known_failure_matched") is True
    ):
        raise ReleaseError(
            "suite_runtime_unproved",
            "public benchmark suite lacks verified benchmark_grader_parity proof",
        )

    # 4. Verify binding, manifest selection, and job connector/identity
    if binding.digest != manifest.binding.digest:
        raise ReleaseError("run_inputs_mismatch", "binding differs from the manifest")
    if binding.environment.digest != env_digest:
        raise ReleaseError("run_inputs_mismatch", "binding targets another environment")
    if binding.agent != manifest.agent:
        raise ReleaseError(
            "run_inputs_mismatch", "binding agent differs from the manifest"
        )

    raw_suite_scenarios = suite_raw.get("scenarios")
    if not isinstance(raw_suite_scenarios, list):
        raise ReleaseError(
            "suite_release_invalid", "suite.json scenarios must be a list"
        )
    suite_scenario_keys = {
        str(entry["key"])
        for entry in raw_suite_scenarios
        if isinstance(entry, Mapping) and isinstance(entry.get("key"), str)
    }
    if unknown := sorted(set(manifest.selection.scenario_keys) - suite_scenario_keys):
        raise ReleaseError(
            "run_inputs_mismatch",
            f"selected scenarios not in the suite: {unknown}",
        )

    try:
        job = HarnessJob.model_validate_json(Path(job_path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ReleaseError("compose_job_invalid", str(exc)) from exc
    connector = job.agent.connector.strip().lower()
    if connector != binding.agent.connector:
        raise ReleaseError(
            "run_inputs_mismatch",
            f"job connector {connector} differs from the binding's {binding.agent.connector}",
        )
    hosted = connector == HOSTED_AGENT
    declared = connector == MCP_CLIENT
    http_chat = connector in HTTP_CHAT_CONNECTORS
    over_mcp = hosted or declared
    provider_import = not (http_chat or over_mcp)
    code_agent = (job.metadata or {}).get(CODE_AGENT) if declared else None
    if code_agent is not None and not isinstance(code_agent, Mapping):
        raise ReleaseError(
            "compose_job_invalid", f"metadata.{CODE_AGENT} must be an object"
        )
    if code_agent is not None and source is None:
        raise ReleaseError(
            "compose_job_invalid", "a code agent is run from its source; pass --source"
        )
    if (
        code_agent is not None
        and os.environ.get("ALK_PROCESS_ISOLATION", "").strip().lower() != "required"
    ):
        raise ReleaseError(
            "compose_unsupported",
            "code-agent bindings are refused for public benchmarks until per-user sandbox "
            "isolation (ALK_PROCESS_ISOLATION=required) is enabled",
        )
    if (
        (
            binding.mode not in _COMPOSABLE_MODES
            and not (http_chat and binding.mode is BindingMode.CONVERSATION_ONLY)
        )
        or connector not in _COMPOSABLE_CONNECTORS
        or (hosted and binding.mode is not BindingMode.CANONICAL)
    ):
        raise ReleaseError(
            "compose_unsupported",
            f"{binding.mode.value} bindings on {connector} are not composed; canonical on "
            f"{', '.join(sorted(_COMPOSABLE_CONNECTORS))}, tool_routed on provider agents and "
            f"on {MCP_CLIENT} are",
        )

    target_id = ""
    if hosted:
        from .hosted_agent import AgentSpec

        try:
            spec = AgentSpec.from_config(job.agent.config)
        except ValueError as exc:
            raise ReleaseError("compose_job_invalid", str(exc)) from exc
        if spec.digest() != binding.agent.provider_digest:
            raise ReleaseError(
                "run_inputs_mismatch", "the run's agent spec is not the one bound"
            )
    elif declared:
        from .adaptation.declared import declared_digest

        try:
            digest = declared_digest(job.agent.config)
        except ValueError as exc:
            raise ReleaseError("compose_job_invalid", str(exc)) from exc
        if digest != binding.agent.provider_digest:
            raise ReleaseError(
                "run_inputs_mismatch", "the run's declared agent is not the one bound"
            )
    elif http_chat:
        from .adaptation.profile import http_chat_profile
        from .provider_import import provider_profile_digest

        try:
            chat_profile = http_chat_profile(job.agent.config)
        except ValueError as exc:
            raise ReleaseError("compose_job_invalid", str(exc)) from exc
        if provider_profile_digest(chat_profile) != binding.agent.provider_digest:
            raise ReleaseError(
                "run_inputs_mismatch", "the run's HTTP chat agent is not the one bound"
            )
        target_id = chat_profile["url"]
    else:
        target_key = "assistant_id" if connector == "vapi" else "agent_id"
        target_id = str(job.agent.config.get(target_key) or "").strip()
        if not target_id:
            raise ReleaseError(
                "compose_job_invalid", f"agent.config.{target_key} is required"
            )
        if target_id != binding.agent.provider_target_id:
            raise ReleaseError(
                "run_inputs_mismatch",
                f"the run calls provider agent {target_id}, the binding was adapted for "
                f"{binding.agent.provider_target_id}",
            )

    if output.exists():
        raise ReleaseError("compose_output_exists", str(output))

    tools = _load_benchmark_tools(env_root)
    agent_tools: Sequence[Any] = (
        list(binding.agent_tools) if binding.mode is BindingMode.TOOL_ROUTED else tools
    )
    agent_tool_names = sorted(tool.name for tool in agent_tools)
    modality = "chat" if connector in CHAT_CONNECTORS else "voice"

    def _benchmark_proxy(
        *,
        name: str,
        capability: str,
        module: str,
        container_port: int,
        health_path: str,
        extra_env: Mapping[str, str] | None = None,
    ) -> tuple[list[Any], dict[str, Any], list[Any]]:
        process = SourceProcess(
            name=name,
            working_directory=TOOL_SERVER_DIRECTORY,
            source_origin="bundle",
            run_command=[interpreter, "-m", module],
            environment={
                "PORT": f"{{{{PORT_{name}}}}}",
                "ALK_BENCHMARK_PROXY_TARGET_FILE": "{{WORLD_DIR}}/benchmark_world_url.txt",
                "ALK_BENCHMARK_PROXY_BINDING_FILE": BINDING_FILE,
                **(dict(extra_env) if extra_env else {}),
            },
            started_check=StartedCheck(port=True, timeout_seconds=60),
            user=ProcessUser.SVC_TOOLS,
            depends_on=[],
        )
        capabilities = {
            capability: CapabilityV2(
                protocol=CapabilityProtocol.HTTP,
                service=name,
                container_port=container_port,
                configuration_name=f"{capability.upper()}_URL",
            )
        }
        readiness = [
            ReadinessProbeV2(
                capability=capability,
                path=health_path,
                timeout_seconds=60,
            )
        ]
        return [process], capabilities, readiness

    agent_processes: list[Any] = []
    agent_capabilities: dict[str, Any] = {}
    agent_readiness: list[Any] = []
    agent_runtime: Mapping[str, Any] | None = None
    proxy_processes: list[Any] = []
    proxy_capabilities: dict[str, Any] = {}
    proxy_readiness: list[Any] = []
    if code_agent is not None:
        # Public benchmarks may expose auxiliary world tools (e.g. tau-bench's `think` or
        # `calculate`) or submit tools (`submit_answer`) that a user's real agent does not
        # define in-process. Route only the tools present on the agent's own contract/entrypoints;
        # zero-tool reasoning/coding agents boot directly without a world-door proxy.
        raw_entrypoints = [
            entry
            for entry in (code_agent.get("tool_entrypoints") or ())
            if isinstance(entry, Mapping) and str(entry.get("tool") or "").strip()
        ]
        entrypoint_tool_names = {
            str(entry["tool"]).strip() for entry in raw_entrypoints
        }
        declared_agent_tools = (
            [t.name for t in binding.agent_tools]
            if binding.mode is BindingMode.TOOL_ROUTED
            else [t.name for t in agent_tools if t.name in entrypoint_tool_names]
        )
        if not declared_agent_tools and entrypoint_tool_names:
            declared_agent_tools = sorted(entrypoint_tool_names)
        zero_tool_agent = not declared_agent_tools
        agent_process, agent_capabilities, agent_readiness = _code_agent_process(
            Path(source),  # type: ignore[arg-type]
            job,
            code_agent,
            declared_agent_tools,
            browser_only=zero_tool_agent,
            depends_on=() if zero_tool_agent else (WORLD_MCP,),
        )
        agent_processes = [agent_process]
        agent_runtime = code_agent["runtime"]
        if not zero_tool_agent:
            proxy_processes, proxy_capabilities, proxy_readiness = _benchmark_proxy(
                name=WORLD_MCP,
                capability=WORLD_MCP_CAPABILITY,
                module="fi.alk.harness.benchmark_mcp_proxy",
                container_port=8090,
                health_path="/healthz",
            )
    elif provider_import:
        proxy_processes, proxy_capabilities, proxy_readiness = _benchmark_proxy(
            name=TOOL_SERVER,
            capability=TOOLS_CAPABILITY,
            module="fi.alk.harness.benchmark_provider_proxy",
            container_port=8080,
            health_path="/health",
            extra_env={
                "TOOL_PATH": PROVIDER_TOOL_PATH,
                "EVENT_PATH": PROVIDER_EVENT_PATH,
                "ALK_BENCHMARK_ACTIVE_CALL_FILE": "{{WORLD_DIR}}/benchmark_active_call.json",
            },
        )

    suite_name = str(suite_raw.get("name") or env_raw.get("name") or "public_benchmark")
    output.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{output.name}.", dir=output.parent))
    try:
        # Stage environment release manifest & executable world/ tree verbatim
        shutil.copyfile(env_root / ENVIRONMENT_MANIFEST, staging / ENVIRONMENT_MANIFEST)
        if (env_root / WORLD).is_dir():
            shutil.copytree(env_root / WORLD, staging / WORLD)

        # Stage suite scenarios/ + merge non-secret tau2 world_init.json from env_root/scenarios/
        if (suite_root / SCENARIOS).is_dir():
            shutil.copytree(suite_root / SCENARIOS, staging / SCENARIOS)
        if (env_root / SCENARIOS).is_dir():
            for init_file in sorted((env_root / SCENARIOS).glob("*/world_init.json")):
                rel_init = init_file.relative_to(env_root)
                dest_init = staging / rel_init
                dest_init.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(init_file, dest_init)

        # Stage controller-only user_simulator/ and verifier/ with owner-only permissions
        for restricted_name in ("user_simulator", "verifier"):
            src_dir = suite_root / restricted_name
            if src_dir.is_dir():
                dest_dir = staging / restricted_name
                shutil.copytree(src_dir, dest_dir)
                _restrict_tree_permissions(dest_dir)

        # Stage auxiliary metadata docs
        for env_doc in (TOOLS, POLICY, "grader.json", "benchmark.json"):
            if (env_root / env_doc).is_file():
                shutil.copyfile(env_root / env_doc, staging / env_doc)
        for suite_doc in (PROVISION, PROOFS):
            if (suite_root / suite_doc).is_file():
                shutil.copyfile(suite_root / suite_doc, staging / suite_doc)

        if proxy_processes:
            proxy_dir = staging / TOOL_SERVER_DIRECTORY
            proxy_dir.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(binding_path, proxy_dir / BINDING_FILE)

        (staging / "contract.json").write_text(
            json.dumps(
                _contract(suite_name, modality, agent_tools, agent_runtime),
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )

        all_processes = [*proxy_processes, *agent_processes]
        all_capabilities = {**proxy_capabilities, **agent_capabilities}
        all_readiness = [*proxy_readiness, *agent_readiness]
        if all_processes:
            bundle_runtime = BundleRuntimeV2(
                kind=RuntimeKindV2.PROCESS,
                evidence_seam=EvidenceSeam.TOOL_TRACE,
                control_service=agent_processes[0].name if agent_processes else None,
            )
        else:
            bundle_runtime = BundleRuntimeV2(kind=RuntimeKindV2.EXTERNAL)

        adopted = ["scenarios/"]
        if (staging / WORLD).is_dir():
            adopted.append("world/")
        generated = [BUNDLE_V2_MANIFEST, "contract.json"]
        if proxy_processes:
            generated.append(TOOL_SERVER_DIRECTORY)

        bundle = EnvironmentBundleV2(
            schema_version=BUNDLE_V2_SCHEMA_VERSION,
            digest=_UNSEALED,
            name=suite_name,
            runtime=bundle_runtime,
            processes=all_processes,
            seed=None,
            capabilities=all_capabilities,
            readiness=all_readiness,
            files=list_files(staging, BUNDLE_V2_MANIFEST),
            provenance=BundleProvenanceV2(
                source_kind="release",
                source_digest=manifest.digest.removeprefix("sha256:"),
                generator="fi.alk.harness.releases",
                generator_version="1",
                adopted_files=adopted,
                generated_files=generated,
            ),
            metadata={
                **(
                    {"provider_connect_only": {"connector": connector}}
                    if http_chat
                    else {
                        "provider_import": ProviderImportSpec(
                            type=ProviderType.VAPI
                            if connector == "vapi"
                            else ProviderType.RETELL,
                            source_target_id=target_id,
                            public_capability=TOOLS_CAPABILITY,
                            environment_tools=agent_tool_names,
                            event_path=PROVIDER_EVENT_PATH,
                            tool_path=PROVIDER_TOOL_PATH,
                            target_modality=modality,
                            admission="per_tool",
                            request_binding=True,
                            profile_digest=binding.agent.provider_digest,
                            profile_cleaning_rule=binding.agent.provider_cleaning_rule,
                        ).model_dump(mode="json")
                    }
                    if provider_import
                    else {}
                ),
                "public_benchmark": True,
                "benchmark_id": env_raw.get("benchmark_id"),
                "world_runtime": env_raw.get("world_runtime"),
                "release": {
                    "run_manifest": manifest.digest,
                    "environment": [ref.digest for ref in manifest.environment],
                    "suite": suite_digest,
                    "binding": binding.digest,
                    "binding_mode": binding.mode.value,
                    "scenarios": sorted(suite_scenario_keys),
                },
            },
        )
        bundle = bundle.model_copy(update={"digest": seal_bundle_v2(bundle)})
        (staging / BUNDLE_V2_MANIFEST).write_text(
            json.dumps(bundle.model_dump(mode="json"), indent=2) + "\n",
            encoding="utf-8",
        )
        staging.rename(output)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return bundle


def _declares_per_user_isolation(
    manifest: RunManifestV1,
    job: Any,
    *,
    require_isolation: bool = False,
) -> bool:
    """Return True iff the release manifest, job metadata, or caller explicitly declares per-user isolation."""
    if require_isolation:
        return True
    if str(getattr(manifest, "isolation", None) or "").strip().lower() == "per_user":
        return True
    runtime_iso = getattr(getattr(manifest, "runtime", None), "isolation", None)
    if str(runtime_iso or "").strip().lower() == "per_user":
        return True
    meta = getattr(job, "metadata", None)
    if isinstance(meta, Mapping):
        if str(meta.get("isolation") or "").strip().lower() == "per_user":
            return True
        if meta.get("require_isolation") is True:
            return True
    return False


def _hybrid_world_seed_sql(
    suite_root: Path,
    included_entries: Sequence[Any],
    mat_config: Mapping[str, Any],
) -> str:
    """Collect or synthesize hybrid world seed SQL for ``included_entries`` without leaking private GT."""
    from .design.materialization import (
        _extract_scenario_facts_from_gt,
        check_hybrid_seed_sql_test_leak,
        generate_hybrid_world_seed_sql,
        normalize_split,
        validate_test_split_world_bindings,
        verify_hybrid_world_seed_inv2,
    )

    pre_leaks = verify_hybrid_world_seed_inv2(suite_root)
    if pre_leaks:
        raise ReleaseError("suite_inv2_violation", "; ".join(pre_leaks[:8]))

    chunks: list[str] = []
    for entry in sorted(included_entries, key=lambda e: str(e.key)):
        per_seed = suite_root / entry.path / _HYBRID_WORLD_SEED_FILE
        if per_seed.is_symlink():
            raise ReleaseError(
                "suite_inv2_violation",
                f"{entry.key}: {_HYBRID_WORLD_SEED_FILE} must not be a symlink",
            )
        if per_seed.is_file():
            text = per_seed.read_text(encoding="utf-8").strip()
            if text:
                chunks.append(text)
    if chunks:
        return "\n\n".join(chunks) + "\n"

    combined_seed = suite_root / _HYBRID_WORLD_SEED_FILE
    if combined_seed.is_symlink():
        raise ReleaseError(
            "suite_inv2_violation",
            f"{_HYBRID_WORLD_SEED_FILE} must not be a symlink",
        )
    if combined_seed.is_file():
        text = combined_seed.read_text(encoding="utf-8").strip()
        if text:
            return text + "\n"

    world_bindings = mat_config.get("world_bindings")
    if isinstance(world_bindings, Mapping) and world_bindings.get("tables"):
        generated_chunks: list[str] = []
        for entry in sorted(included_entries, key=lambda e: str(e.key)):
            sc_doc_path = suite_root / entry.path / "scenario.json"
            sc_doc: dict[str, Any] = {}
            if sc_doc_path.is_file() and not sc_doc_path.is_symlink():
                raw_sc = _read_json(sc_doc_path, "suite_runtime_unproved")
                if isinstance(raw_sc, Mapping):
                    sc_doc = dict(raw_sc)
            split = normalize_split(sc_doc.get("split"), default="train")
            gt_path = suite_root / _MATERIALIZED_PRIVATE_GT_DIR / f"{entry.key}.json"
            gt_doc: dict[str, Any] = {}
            if gt_path.is_file() and not gt_path.is_symlink():
                raw_gt = _read_json(gt_path, "suite_runtime_unproved")
                if isinstance(raw_gt, Mapping):
                    gt_doc = dict(raw_gt)
            spec_path = suite_root / "private" / "specs" / f"{entry.key}.json"
            spec_facts: Mapping[str, Any] | None = None
            entry_wb: Mapping[str, Any] = world_bindings
            if spec_path.is_file() and not spec_path.is_symlink():
                raw_spec = _read_json(spec_path, "suite_runtime_unproved")
                if isinstance(raw_spec, Mapping):
                    if isinstance(raw_spec.get("scenario_facts"), Mapping):
                        spec_facts = raw_spec["scenario_facts"]
                    if isinstance(raw_spec.get("world_bindings"), Mapping):
                        entry_wb = raw_spec["world_bindings"]
            facts = _extract_scenario_facts_from_gt(gt_doc, spec_facts)
            if facts:
                if split == "test":
                    leaks = validate_test_split_world_bindings(
                        split=split,
                        scenario_facts=facts,
                        world_bindings=entry_wb,
                        ground_truth=gt_doc,
                        field_schema=mat_config.get("field_schema")
                        if isinstance(mat_config.get("field_schema"), Mapping)
                        else None,
                        sub_goals=sc_doc.get("sub_goals"),
                        scenario_key=str(entry.key),
                    )
                    if leaks:
                        raise ReleaseError("suite_inv2_violation", "; ".join(leaks[:8]))
                sql = generate_hybrid_world_seed_sql(
                    facts, entry_wb, scenario_key=str(entry.key)
                ).strip()
                if sql:
                    if split == "test":
                        sql_leaks = check_hybrid_seed_sql_test_leak(
                            seed_sql=sql,
                            ground_truth=gt_doc,
                            split=split,
                            scenario_key=str(entry.key),
                            world_bindings=entry_wb,
                            scenario_facts=facts,
                            field_schema=mat_config.get("field_schema")
                            if isinstance(mat_config.get("field_schema"), Mapping)
                            else None,
                            sub_goals=sc_doc.get("sub_goals"),
                        )
                        if sql_leaks:
                            raise ReleaseError("suite_inv2_violation", "; ".join(sql_leaks[:8]))
                    generated_chunks.append(sql)
        if generated_chunks:
            return "\n\n".join(generated_chunks) + "\n"
    return ""


def _apply_materialized_overlay(
    staging: Path,
    suite_root: Path,
    suite: SuiteReleaseV1,
    *,
    included_entries: Sequence[Any],
    mat_config: Mapping[str, Any],
) -> tuple[list[str], dict[str, Any]]:
    """Overlay materialized assets, private sealed ground truth, and config onto ``staging``.

    Enforces INV-2: strips any stray ``ground_truth.json`` from ``scenarios/``, copies
    controller-only ``private/ground_truth/<key>.json`` (plus optional ``private/specs`` and
    ``private/checks``) for ``included_entries`` only, relocates deterministic scenario check
    sources into ``private/checks/`` (stripping inline check bodies from ``sub_goals.json``),
    and locks ``private/`` and ``scenarios/`` to owner-only ``0700``/``0600`` permissions.
    """
    from .bundle_author_v2 import (
        _strip_private_check_sources_from_catalogue,
        relocate_private_checks,
    )

    scenarios_dir = staging / SCENARIOS
    if scenarios_dir.is_dir():
        for stray in scenarios_dir.rglob("ground_truth.json"):
            stray.unlink(missing_ok=True)
        for stray_spec in scenarios_dir.rglob("materialization_spec.private.json"):
            stray_spec.unlink(missing_ok=True)

    private_gt_dest = staging / _MATERIALIZED_PRIVATE_GT_DIR
    private_gt_dest.mkdir(parents=True, exist_ok=True)
    for entry in included_entries:
        src_gt = suite_root / _MATERIALIZED_PRIVATE_GT_DIR / f"{entry.key}.json"
        if src_gt.is_symlink() or not src_gt.is_file():
            raise ReleaseError(
                "suite_runtime_unproved",
                f"{suite.name}: private ground truth missing for {entry.key!r}",
            )
        shutil.copyfile(src_gt, private_gt_dest / f"{entry.key}.json")

        src_spec = suite_root / "private" / "specs" / f"{entry.key}.json"
        if not src_spec.is_symlink() and src_spec.is_file():
            spec_dest = staging / "private" / "specs"
            spec_dest.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src_spec, spec_dest / f"{entry.key}.json")

    src_checks = suite_root / "private" / "checks"
    if not src_checks.is_symlink() and src_checks.is_dir():
        _copy_tree_no_symlinks(
            src_checks,
            staging / "private" / "checks",
            root_for_rel=suite_root,
            error_code="suite_runtime_unproved",
            skip_stray=True,
        )

    # Relocate any deterministic scenario check sources out of agent-visible `scenarios/`
    # into controller-only `private/checks/<scenario_key>/<check>.py` (0700/0600).
    relocate_private_checks(staging)

    _restrict_tree_permissions(staging / "private")
    if scenarios_dir.is_dir():
        _restrict_tree_permissions(scenarios_dir)

    for name in (
        _MATERIALIZED_CONFIG,
        _CALIBRATION_FILE,
        SUB_GOALS,
        SPLITS,
        PROVISION,
        PROOFS,
        "simulator_prompt.md",
    ):
        src_doc = suite_root / name
        dest_doc = staging / name
        if src_doc.is_file() and not src_doc.is_symlink() and not dest_doc.exists():
            shutil.copyfile(src_doc, dest_doc)

    # Strip inline Python check bodies from `sub_goals.json` once checks live under `private/checks/`.
    if (staging / "private" / "checks").is_dir() and (staging / SUB_GOALS).is_file():
        _strip_private_check_sources_from_catalogue(staging / SUB_GOALS)

    extra_adopted = [_MATERIALIZED_CONFIG]
    if (staging / _CALIBRATION_FILE).is_file():
        extra_adopted.append(_CALIBRATION_FILE)
    if (staging / SUB_GOALS).is_file():
        extra_adopted.append(SUB_GOALS)

    overlay_metadata: dict[str, Any] = {
        "materialized_suite": True,
        "materialization_modality": str(mat_config.get("modality") or ""),
        "materialization_domain": str(mat_config.get("domain") or ""),
    }
    if (staging / "private" / "checks").is_dir():
        overlay_metadata["private_checks"] = True
    return extra_adopted, overlay_metadata


def _compose_materialized_bundle(
    suite_root: Path,
    suite: SuiteReleaseV1,
    *,
    manifest: RunManifestV1,
    binding: AgentBindingV1,
    connector: str,
    excluded: Mapping[str, str],
    left_out: set[str],
    output: Path,
    job: Any = None,
    code_agent: Mapping[str, Any] | None = None,
    source: str | Path | None = None,
    require_isolation: bool = False,
) -> Any:
    """Compose a zero-Postgres sealed v2 bundle for a materialized synthetic-modality suite.

    Preserves scenario media files, prompts, verifier IDs, and ``materialization_config.json``
    while keeping sealed ``private/ground_truth/<key>.json`` isolated under owner-only
    permissions (INV-2: zero raw ground truth inside ``scenarios/``).

    Pure ``hosted_agent`` suites compose as ``RuntimeKindV2.EXTERNAL`` with ``processes=[]``.
    Code-agent suites require ``isolation: "per_user"`` (or ``require_isolation=True``) and
    compose as ``RuntimeKindV2.PROCESS`` with ``processes=[agent_process]`` and
    ``observation_only=True``.
    """
    from .bundle_v2 import (
        BUNDLE_V2_MANIFEST,
        BUNDLE_V2_SCHEMA_VERSION,
        BundleProvenanceV2,
        BundleRuntimeV2,
        EnvironmentBundleV2,
        EvidenceSeam,
        RuntimeKindV2,
        seal_bundle_v2,
    )

    normalized_connector = connector.strip().lower()
    is_hosted = (
        normalized_connector == HOSTED_AGENT
        and binding.agent.connector == HOSTED_AGENT
        and code_agent is None
    )
    declares_per_user = _declares_per_user_isolation(
        manifest, job, require_isolation=require_isolation
    )
    is_container_agent = bool(
        isinstance(getattr(job, "metadata", None), Mapping)
        and job.metadata.get("container_agent")
    )
    if not is_hosted:
        if code_agent is not None or is_container_agent or normalized_connector == MCP_CLIENT:
            if not declares_per_user:
                raise ReleaseError(
                    "materialized_code_agent_requires_isolation",
                    f"{suite.name}: code/container agents on materialized suites require "
                    "per_user isolation (declare isolation='per_user' or require_isolation=True)",
                )
        elif not (normalized_connector in HTTP_CHAT_CONNECTORS and declares_per_user):
            raise ReleaseError(
                "materialized_requires_hosted_agent",
                f"{suite.name}: materialized suites require connector {HOSTED_AGENT!r}, "
                f"got job connector {normalized_connector!r} / binding connector "
                f"{binding.agent.connector!r}",
            )

    mat_config = _require_materialized_proof(suite_root, suite)
    included_entries = [
        entry for entry in suite.scenarios if entry.key not in excluded
    ]
    modality = "chat" if normalized_connector in CHAT_CONNECTORS else "voice"

    agent_processes: list[Any] = []
    agent_capabilities: dict[str, Any] = {}
    agent_readiness: list[Any] = []
    contract_runtime: Mapping[str, Any] | None = None
    if code_agent is not None:
        if source is None:
            raise ReleaseError(
                "compose_job_invalid",
                "a code agent is run from its source; pass --source",
            )
        agent_process, agent_capabilities, agent_readiness = _code_agent_process(
            Path(source),
            job,
            code_agent,
            agent_tools=(),
            no_world_tools=True,
            depends_on=(),
        )
        agent_processes = [agent_process]
        contract_runtime = code_agent["runtime"]

    output.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{output.name}.", dir=output.parent))
    try:
        shutil.copytree(
            suite_root / SCENARIOS,
            staging / SCENARIOS,
            ignore=lambda directory, names: [
                name
                for name in names
                if (name in left_out and Path(directory) == suite_root / SCENARIOS)
                or name == "ground_truth.json"
            ],
        )
        extra_adopted, overlay_metadata = _apply_materialized_overlay(
            staging,
            suite_root,
            suite,
            included_entries=included_entries,
            mat_config=mat_config,
        )

        (staging / "contract.json").write_text(
            json.dumps(
                _contract(suite.name, modality, [], contract_runtime),
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )

        adopted = ["scenarios/", *extra_adopted]
        runtime_spec = (
            BundleRuntimeV2(
                kind=RuntimeKindV2.PROCESS,
                evidence_seam=EvidenceSeam.TOOL_TRACE,
                control_service=agent_processes[0].name,
            )
            if agent_processes
            else BundleRuntimeV2(kind=RuntimeKindV2.EXTERNAL)
        )
        extra_meta: dict[str, Any] = {
            **overlay_metadata,
            "observation_only": True,
        }
        if code_agent is not None and isinstance(code_agent.get("media_input"), Mapping):
            extra_meta["media_input"] = dict(code_agent["media_input"])
        if normalized_connector in HTTP_CHAT_CONNECTORS:
            extra_meta["provider_connect_only"] = {"connector": normalized_connector}

        bundle = EnvironmentBundleV2(
            schema_version=BUNDLE_V2_SCHEMA_VERSION,
            digest=_UNSEALED,
            name=suite.name,
            runtime=runtime_spec,
            processes=agent_processes,
            seed=None,
            capabilities=agent_capabilities,
            readiness=agent_readiness,
            files=list_files(staging, BUNDLE_V2_MANIFEST),
            provenance=BundleProvenanceV2(
                source_kind="release",
                source_digest=manifest.digest.removeprefix("sha256:"),
                generator="fi.alk.harness.releases",
                generator_version="1",
                adopted_files=adopted,
                generated_files=[BUNDLE_V2_MANIFEST, "contract.json"],
            ),
            metadata={
                **extra_meta,
                "release": {
                    "run_manifest": manifest.digest,
                    "environment": [ref.digest for ref in manifest.environment],
                    "suite": suite.digest,
                    "binding": binding.digest,
                    "binding_mode": binding.mode.value,
                    "scenarios": sorted(entry.key for entry in included_entries),
                },
            },
        )
        bundle = bundle.model_copy(update={"digest": seal_bundle_v2(bundle)})
        (staging / BUNDLE_V2_MANIFEST).write_text(
            json.dumps(bundle.model_dump(mode="json"), indent=2) + "\n",
            encoding="utf-8",
        )
        staging.rename(output)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return bundle


def compose_bundle(
    releases_root: str | Path,
    *,
    binding_path: str | Path,
    manifest_path: str | Path,
    job_path: str | Path,
    output: str | Path,
    interpreter: str = sys.executable,
    binding_proof_path: str | Path | None = None,
    source: str | Path | None = None,
    require_isolation: bool = False,
) -> Any:
    """Verify a run's delivered releases and write the sealed v2 bundle the guest runs.

    A `tool_routed` binding is scored only on the scenarios its binding proof against this suite
    proved: compose needs that proof, refuses a selection naming any other scenario
    (`scenario_unscorable`), and the bundle carries only the proved scenarios, listed in its
    `metadata.release.scenarios`.

    The world becomes the managed PostgreSQL `world_db` (seeded from the release's world with the
    suite's policy profile applied), the release's handlers run in a per-world tool server that
    records `_alk_tool_trace`, and the provider target is imported against that server.

    A declared agent whose job carries its code (`metadata.code_agent`, and the job's `source`
    unpacked at `source`) is started beside the world, its in-process tools routed through the
    binding to the world's MCP endpoint (`_code_agent_process`).
    """
    from .bundle import CapabilityProtocol
    from .bundle_author_v2 import _managed_world_db
    from .bundle_v2 import (
        BUNDLE_V2_MANIFEST,
        BUNDLE_V2_SCHEMA_VERSION,
        BaselineStrategy,
        BundleProvenanceV2,
        BundleRuntimeV2,
        CapabilityV2,
        EnvironmentBundleV2,
        EvidenceSeam,
        ManagedEngine,
        ProcessUser,
        ReadinessProbeV2,
        RuntimeKindV2,
        Seed,
        Sentinel,
        SourceProcess,
        StartedCheck,
        StoreBaseline,
        StoreEntry,
        compute_inputs_digest,
        seal_bundle_v2,
    )
    from .job import HarnessJob
    from .provider_import import ProviderImportSpec
    from .provider_lifecycle import ProviderType
    from .release_tool_server import BINDING_FILE
    from .world_door import SEED_SENTINEL_QUERY
    from .world_tools import reads_database

    releases_root, output = Path(releases_root), Path(output)
    manifest = load_run_manifest(manifest_path)
    binding = load_agent_binding(binding_path)
    directories = [
        environment_directory(releases_root, ref.digest) for ref in manifest.environment
    ]
    suite_root = releases_root / RELEASES_SUITE
    if len(directories) == 1 and _is_benchmark_release_dir(directories[0]):
        return _compose_benchmark_bundle(
            directories[0],
            suite_root,
            manifest=manifest,
            binding=binding,
            binding_path=binding_path,
            job_path=job_path,
            output=output,
            interpreter=interpreter,
            source=source,
        )
    environments = [load_environment_release(directories[0])]
    if len(directories) == 2:
        environments.append(
            load_environment_release(directories[1], parent_root=directories[0])
        )
    suite = load_suite_release(suite_root)
    check_run_inputs(manifest, environments=environments, suite=suite, binding=binding)
    _require_runtime_proof(suite_root, suite)
    from .binding_proof import load_binding_proof, unscored

    excluded = unscored(
        binding,
        suite,
        environments[-1].digest,
        load_binding_proof(binding_proof_path) if binding_proof_path else None,
        anchored=manifest.binding_proof.digest if manifest.binding_proof else None,
    )
    if refused := [key for key in manifest.selection.scenario_keys if key in excluded]:
        raise ReleaseError(
            "scenario_unscorable",
            "not scored under this binding: "
            + "; ".join(f"{key} ({excluded[key]})" for key in refused),
        )
    left_out = {
        Path(entry.path).name for entry in suite.scenarios if entry.key in excluded
    }
    try:
        job = HarnessJob.model_validate_json(Path(job_path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ReleaseError("compose_job_invalid", str(exc)) from exc
    connector = job.agent.connector.strip().lower()
    if connector != binding.agent.connector:
        raise ReleaseError(
            "run_inputs_mismatch",
            f"job connector {connector} differs from the binding's {binding.agent.connector}",
        )
    hosted = connector == HOSTED_AGENT
    declared = connector == MCP_CLIENT
    http_chat = connector in HTTP_CHAT_CONNECTORS
    over_mcp = hosted or declared
    provider_import = not (http_chat or over_mcp)
    code_agent = (job.metadata or {}).get(CODE_AGENT) if declared else None
    if code_agent is not None and not isinstance(code_agent, Mapping):
        raise ReleaseError(
            "compose_job_invalid", f"metadata.{CODE_AGENT} must be an object"
        )
    if code_agent is not None and source is None:
        raise ReleaseError(
            "compose_job_invalid", "a code agent is run from its source; pass --source"
        )
    if (
        (
            binding.mode not in _COMPOSABLE_MODES
            and not (http_chat and binding.mode is BindingMode.CONVERSATION_ONLY)
        )
        or connector not in _COMPOSABLE_CONNECTORS
        or (hosted and binding.mode is not BindingMode.CANONICAL)
    ):
        raise ReleaseError(
            "compose_unsupported",
            f"{binding.mode.value} bindings on {connector} are not composed; canonical on "
            f"{', '.join(sorted(_COMPOSABLE_CONNECTORS))}, tool_routed on provider agents and "
            f"on {MCP_CLIENT} are",
        )
    target_id = ""
    declared_tools: list[Any] | None = None
    if hosted:
        from .hosted_agent import AgentSpec

        try:
            spec = AgentSpec.from_config(job.agent.config)
        except ValueError as exc:
            raise ReleaseError("compose_job_invalid", str(exc)) from exc
        if spec.digest() != binding.agent.provider_digest:
            raise ReleaseError(
                "run_inputs_mismatch", "the run's agent spec is not the one bound"
            )
    elif declared:
        from .adaptation.declared import declared_digest, declared_profile

        try:
            digest = declared_digest(job.agent.config)
            declared_tools = list(declared_profile(job.agent.config).get("tools") or [])
        except ValueError as exc:
            raise ReleaseError("compose_job_invalid", str(exc)) from exc
        if digest != binding.agent.provider_digest:
            raise ReleaseError(
                "run_inputs_mismatch", "the run's declared agent is not the one bound"
            )
    elif http_chat:
        from .adaptation.profile import http_chat_profile
        from .provider_import import provider_profile_digest

        try:
            chat_profile = http_chat_profile(job.agent.config)
        except ValueError as exc:
            raise ReleaseError("compose_job_invalid", str(exc)) from exc
        if provider_profile_digest(chat_profile) != binding.agent.provider_digest:
            raise ReleaseError(
                "run_inputs_mismatch", "the run's HTTP chat agent is not the one bound"
            )
        target_id = chat_profile["url"]
    else:
        target_key = "assistant_id" if connector == "vapi" else "agent_id"
        target_id = str(job.agent.config.get(target_key) or "").strip()
        if not target_id:
            raise ReleaseError(
                "compose_job_invalid", f"agent.config.{target_key} is required"
            )
        if target_id != binding.agent.provider_target_id:
            raise ReleaseError(
                "run_inputs_mismatch",
                f"the run calls provider agent {target_id}, the binding was adapted for "
                f"{binding.agent.provider_target_id}",
            )
    if output.exists():
        raise ReleaseError("compose_output_exists", str(output))

    world_root = directories[-1]
    site = load_site_manifest(world_root)
    tools = load_tools(world_root)
    is_materialized_suite = _is_materialized_suite_dir(suite_root)
    has_world_surface = bool(tools) or site is not None
    mat_config: dict[str, Any] | None = None
    if is_materialized_suite:
        if not has_world_surface:
            return _compose_materialized_bundle(
                suite_root,
                suite,
                manifest=manifest,
                binding=binding,
                connector=connector,
                excluded=excluded,
                left_out=left_out,
                output=output,
                job=job,
                code_agent=code_agent,
                source=source,
                require_isolation=require_isolation,
            )
        # Hybrid world + materialized suite: enforce INV-2 compose gate before proceeding
        # down the normal Postgres/world-tool compose path with a materialized overlay.
        declares_per_user = _declares_per_user_isolation(
            manifest, job, require_isolation=require_isolation
        )
        is_container_agent = bool((job.metadata or {}).get("container_agent"))
        if not hosted:
            if code_agent is not None or is_container_agent or declared:
                if not declares_per_user:
                    raise ReleaseError(
                        "materialized_code_agent_requires_isolation",
                        f"{suite.name}: code/container agents on materialized suites require "
                        "per_user isolation (declare isolation='per_user' or require_isolation=True)",
                    )
            elif not (http_chat and declares_per_user):
                raise ReleaseError(
                    "materialized_requires_hosted_agent",
                    f"{suite.name}: materialized suites require connector {HOSTED_AGENT!r}, "
                    f"got job connector {connector!r} / binding connector "
                    f"{binding.agent.connector!r}",
                )
        mat_config = _require_materialized_proof(suite_root, suite)
    browser_only_site = site is not None and declared and not declared_tools
    if browser_only_site:
        agent_tools: list[Any] = []
        environment_needs: list[str] = ["browser"]
    else:
        agent_tools = (
            list(binding.agent_tools)
            if binding.mode is BindingMode.TOOL_ROUTED
            else tools
        )
        environment_needs = []
    agent_tool_names = sorted(tool.name for tool in agent_tools)
    modality = "chat" if connector in CHAT_CONNECTORS else "voice"
    # Provider agents reach the world's tools through the webhook tool server; our agent and a
    # declared agent reach the same tools over MCP (a declared agent under its own tool names,
    # through the binding). A zero-tool browser agent on a simulated site uses site-server alone.
    if over_mcp:
        server_name, capability, health = WORLD_MCP, WORLD_MCP_CAPABILITY, "/healthz"
        run_command = [interpreter, "-m", "fi.alk.harness.world_mcp"]
        server_environment: dict[str, str] = {}
    else:
        server_name, capability, health = TOOL_SERVER, TOOLS_CAPABILITY, "/health"
        run_command = [interpreter, "server.py"]
        server_environment = {
            "TOOL_PATH": PROVIDER_TOOL_PATH,
            "EVENT_PATH": PROVIDER_EVENT_PATH,
            "REQUEST_BINDING": "1",
        }
    needs_reader = reads_database(load_servers(world_root))
    if needs_reader:
        server_environment["WORLD_READER_DATABASE_URL"] = (
            "{{WORLD_READER_DATABASE_URL}}"
        )
    agent_processes: list[Any] = []
    agent_capabilities: dict[str, Any] = {}
    agent_readiness: list[Any] = []
    agent_runtime: Mapping[str, Any] | None = None
    if code_agent is not None:
        agent_process, agent_capabilities, agent_readiness = _code_agent_process(
            Path(source),  # type: ignore[arg-type]
            job,
            code_agent,
            [tool.name for tool in agent_tools],
            browser_only=browser_only_site,
            depends_on=[SITE_SERVER] if browser_only_site else [WORLD_MCP],
        )
        agent_processes = [agent_process]
        agent_runtime = code_agent["runtime"]
    site_rt = site_runtime(
        site,
        interpreter=interpreter,
        needs_reader=needs_reader,
        release_digest=environments[-1].digest,
        surface_needs=environment_needs,
    )
    site_processes = list(site_rt.processes)
    site_capabilities = dict(site_rt.capabilities)
    site_readiness = list(site_rt.readiness)
    site_metadata = dict(site_rt.metadata)
    contract_runtime: dict[str, Any] | None = (
        dict(agent_runtime) if agent_runtime is not None else None
    )
    if site_rt.workspaces:
        contract_runtime = dict(contract_runtime or {})
        ws_section = dict(contract_runtime.get("workspaces") or {})
        for ws_name, ws_path in site_rt.workspaces.items():
            ws_section.setdefault(ws_name, ws_path)
        contract_runtime["workspaces"] = ws_section
    tool_server_processes = (
        []
        if browser_only_site
        else [
            SourceProcess(
                name=server_name,
                working_directory=TOOL_SERVER_DIRECTORY,
                source_origin="bundle",
                run_command=run_command,
                environment={
                    "PORT": f"{{{{PORT_{server_name}}}}}",
                    "DATABASE_URL": "{{WORLD_DATABASE_URL}}",
                    **server_environment,
                },
                started_check=StartedCheck(port=True, timeout_seconds=180),
                user=ProcessUser.SVC_TOOLS,
                depends_on=["world-db"],
            )
        ]
    )
    tool_server_capabilities = (
        {}
        if browser_only_site
        else {
            capability: CapabilityV2(
                protocol=CapabilityProtocol.HTTP,
                service=server_name,
                container_port=8080,
                configuration_name=f"{capability.upper()}_URL",
            )
        }
    )
    tool_server_readiness = (
        []
        if browser_only_site
        else [ReadinessProbeV2(capability=capability, path=health, timeout_seconds=180)]
    )
    staging = Path(tempfile.mkdtemp(prefix=f".{output.name}.", dir=output.parent))
    try:
        shutil.copytree(
            suite_root / SCENARIOS,
            staging / SCENARIOS,
            ignore=lambda directory, names: [
                name
                for name in names
                if name in left_out and Path(directory) == suite_root / SCENARIOS
            ],
        )
        for name in (SUB_GOALS, "simulator_prompt.md"):
            if (suite_root / name).is_file():
                shutil.copyfile(suite_root / name, staging / name)
        shutil.copytree(world_root / WORLD / "handlers", staging / "handlers")
        server = staging / TOOL_SERVER_DIRECTORY
        shutil.copytree(world_root / WORLD / "handlers", server / "handlers")
        shutil.copyfile(world_root / TOOLS, server / TOOLS)
        if (world_root / SERVERS).is_file():
            shutil.copyfile(world_root / SERVERS, server / SERVERS)
        if (world_root / ATTACHED).is_dir():
            shutil.copytree(world_root / ATTACHED, server / ATTACHED)
        if site is not None:
            _copy_site_assets(world_root, server)
        if (world_root / REPLAY).exists() or (world_root / REPLAY).is_symlink():
            _copy_replay_assets(world_root, server)
        if (world_root / SITE_ROUTES).is_file():
            shutil.copyfile(world_root / SITE_ROUTES, server / SITE_ROUTES)
        shutil.copyfile(binding_path, server / BINDING_FILE)
        shutil.copyfile(
            Path(__file__).with_name("release_tool_server.py"), server / "server.py"
        )
        (staging / "contract.json").write_text(
            json.dumps(
                _contract(
                    suite.name,
                    modality,
                    agent_tools,
                    contract_runtime,
                    environment_needs=environment_needs,
                ),
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
        seed = staging / "seed"
        seed.mkdir()
        base_seed_sql = world_seed_sql(world_root, suite.policy_profile)
        migrations = ["seed/world.sql"]
        overlay_adopted: list[str] = []
        overlay_metadata: dict[str, Any] = {}
        if mat_config is not None:
            included_entries = [
                entry for entry in suite.scenarios if entry.key not in excluded
            ]
            hybrid_sql = _hybrid_world_seed_sql(
                suite_root, included_entries, mat_config
            )
            if hybrid_sql:
                base_seed_sql = base_seed_sql.rstrip("\n") + "\n\n" + hybrid_sql
            overlay_adopted, overlay_metadata = _apply_materialized_overlay(
                staging,
                suite_root,
                suite,
                included_entries=included_entries,
                mat_config=mat_config,
            )
            if hybrid_sql:
                overlay_metadata["hybrid_world_seed"] = True
            if code_agent is not None and isinstance(
                code_agent.get("media_input"), Mapping
            ):
                overlay_metadata["media_input"] = dict(code_agent["media_input"])
        world_sql_path = seed / "world.sql"
        world_sql_path.write_text(base_seed_sql, encoding="utf-8")
        if mat_config is not None:
            # P2-5: Hybrid/materialized seed SQL carries ground-truth facts — keep owner-only
            # (0700/0600) in the bundle so it is never world-readable by svc-agent.
            os.chmod(seed, 0o700)
            os.chmod(world_sql_path, 0o600)
        bundle = EnvironmentBundleV2(
            schema_version=BUNDLE_V2_SCHEMA_VERSION,
            digest=_UNSEALED,
            name=suite.name,
            runtime=BundleRuntimeV2(
                kind=RuntimeKindV2.PROCESS,
                evidence_seam=EvidenceSeam.TOOL_TRACE,
                # The customer's own process is the agent under test when the run starts it.
                control_service=agent_processes[0].name if agent_processes else None,
            ),
            processes=[
                _managed_world_db(),
                *tool_server_processes,
                *site_processes,
                *agent_processes,
            ],
            seed=Seed(
                stores=[
                    StoreEntry(
                        capability="world_db",
                        migrations=migrations,
                        baseline=StoreBaseline(
                            strategy=BaselineStrategy.TEMPLATE_DATABASE,
                            inputs_digest=compute_inputs_digest(
                                staging,
                                migrations,
                                [],
                                engine=ManagedEngine.POSTGRES,
                                version="16",
                            ),
                        ),
                        sentinel=Sentinel(query=SEED_SENTINEL_QUERY, expected="ready"),
                    )
                ]
            ),
            capabilities={
                "world_db": CapabilityV2(
                    protocol=CapabilityProtocol.POSTGRES,
                    service="world-db",
                    container_port=5432,
                    configuration_name="WORLD_DATABASE_URL",
                ),
                **tool_server_capabilities,
                **site_capabilities,
                **agent_capabilities,
            },
            readiness=[
                ReadinessProbeV2(capability="world_db", timeout_seconds=180),
                *tool_server_readiness,
                *site_readiness,
                *agent_readiness,
            ],
            files=list_files(staging, BUNDLE_V2_MANIFEST),
            provenance=BundleProvenanceV2(
                source_kind="release",
                source_digest=manifest.digest.removeprefix("sha256:"),
                generator="fi.alk.harness.releases",
                generator_version="1",
                adopted_files=[
                    "scenarios/",
                    SUB_GOALS,
                    "handlers/",
                    "seed/world.sql",
                    *(name for name in overlay_adopted if name != SUB_GOALS),
                ],
                generated_files=[
                    BUNDLE_V2_MANIFEST,
                    "contract.json",
                    TOOL_SERVER_DIRECTORY,
                ],
            ),
            metadata={
                **overlay_metadata,
                **(
                    {"provider_connect_only": {"connector": connector}}
                    if http_chat
                    else {
                        "provider_import": ProviderImportSpec(
                            type=ProviderType.VAPI
                            if connector == "vapi"
                            else ProviderType.RETELL,
                            source_target_id=target_id,
                            public_capability=TOOLS_CAPABILITY,
                            environment_tools=agent_tool_names,
                            event_path=PROVIDER_EVENT_PATH,
                            tool_path=PROVIDER_TOOL_PATH,
                            target_modality=modality,
                            admission="per_tool",
                            request_binding=True,
                            profile_digest=binding.agent.provider_digest,
                            profile_cleaning_rule=binding.agent.provider_cleaning_rule,
                        ).model_dump(mode="json")
                    }
                    if provider_import
                    else {}
                ),
                **site_metadata,
                **(
                    {"surface_workspaces": dict(site_rt.workspaces)}
                    if site_rt.workspaces
                    else {}
                ),
                "release": {
                    "run_manifest": manifest.digest,
                    "environment": [ref.digest for ref in manifest.environment],
                    "suite": suite.digest,
                    "binding": binding.digest,
                    "binding_mode": binding.mode.value,
                    # The scenarios this binding is scored on; a run selects only these.
                    "scenarios": sorted(
                        entry.key
                        for entry in suite.scenarios
                        if entry.key not in excluded
                    ),
                },
            },
        )
        bundle = bundle.model_copy(update={"digest": seal_bundle_v2(bundle)})
        (staging / BUNDLE_V2_MANIFEST).write_text(
            json.dumps(bundle.model_dump(mode="json"), indent=2) + "\n",
            encoding="utf-8",
        )
        staging.rename(output)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return bundle


# --- command line ----------------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m fi.alk.harness.releases")
    commands = parser.add_subparsers(dest="command", required=True)

    environment = commands.add_parser("seal-environment")
    environment.add_argument("root")
    environment.add_argument("--name", required=True)
    environment.add_argument("--extends", dest="parent_root")
    environment.add_argument("--derived-from")

    suite = commands.add_parser("seal-suite")
    suite.add_argument("root")
    suite.add_argument("--name", required=True)
    suite.add_argument("--environment", required=True)
    suite.add_argument("--origin", default=ScenarioOrigin.BASE.value)
    suite.add_argument("--profile", help="policy profile JSON file")
    suite.add_argument("--derived-from")
    suite.add_argument(
        "--postgres-dsn",
        default=os.environ.get("ALK_RELEASE_POSTGRES_DSN"),
        help="role that may create databases; proves every scenario on PostgreSQL",
    )

    verify = commands.add_parser("verify")
    verify.add_argument("root")
    verify.add_argument("--extends", dest="parent_root")

    comparison = commands.add_parser("compare")
    comparison.add_argument("first")
    comparison.add_argument("second")

    composition = commands.add_parser("compose")
    composition.add_argument("--releases", required=True)
    composition.add_argument("--binding", required=True)
    composition.add_argument(
        "--binding-proof",
        help="the binding's proof against the suite; required for a tool_routed binding",
    )
    composition.add_argument("--manifest", required=True)
    composition.add_argument("--job", required=True)
    composition.add_argument("--output", required=True)
    composition.add_argument(
        "--source",
        help="the job's source, unpacked; required for a declared agent run from its code",
    )

    args = parser.parse_args(argv)
    try:
        if args.command == "seal-environment":
            sealed: BaseModel = seal_environment_release(
                args.root,
                name=args.name,
                parent_root=args.parent_root,
                derived_from=args.derived_from,
            )
            print(json.dumps({"digest": sealed.digest}))  # type: ignore[attr-defined]
        elif args.command == "seal-suite":
            profile = (
                _read_json(Path(args.profile), "suite_policy_profile_invalid")
                if args.profile
                else None
            )
            sealed = seal_suite_release(
                args.root,
                name=args.name,
                environment_root=args.environment,
                origin=args.origin,
                policy_profile=profile,
                derived_from=args.derived_from,
                postgres_dsn=args.postgres_dsn,
            )
            print(json.dumps({"digest": sealed.digest}))  # type: ignore[attr-defined]
        elif args.command == "verify":
            root = Path(args.root)
            if (root / "environment_release.tar.gz").is_file() or _is_benchmark_release_dir(root):
                from ..bench._errors import BenchError
                from ..bench.tau_world_sealing import (
                    _resolve_unpacked_release_dirs,
                    _verify_sealed_release_integrity,
                )

                try:
                    env_root, _, temp_dir = _resolve_unpacked_release_dirs(
                        root,
                        suite_archive=None,
                        suite_path=None,
                        unpack_suite=False,
                        auto_discover_suite=False,
                    )
                    try:
                        _verify_sealed_release_integrity(env_root)
                        rel_path = env_root / ENVIRONMENT_MANIFEST
                        if rel_path.is_file():
                            rel_raw = _read_json(rel_path, "environment_release_invalid")
                            if isinstance(rel_raw, Mapping) and "digest" in rel_raw and "files" in rel_raw:
                                expected_digest = str(rel_raw.get("digest") or "")
                                computed = _benchmark_release_digest(rel_raw)
                                if expected_digest != computed:
                                    raise ReleaseError(
                                        "environment_release_digest_mismatch",
                                        f"benchmark release digest mismatch: expected {expected_digest}, got {computed}",
                                    )
                                bench_digest = computed
                            else:
                                bench_digest = _benchmark_release_digest(rel_raw) if isinstance(rel_raw, Mapping) else ""
                        else:
                            bench_digest = ""
                        if not bench_digest and (root / "environment_release.tar.gz").is_file():
                            bench_digest = "sha256:" + hashlib.sha256(
                                (root / "environment_release.tar.gz").read_bytes()
                            ).hexdigest()
                    finally:
                        if temp_dir is not None:
                            temp_dir.cleanup()
                except BenchError as exc:
                    raise ReleaseError("benchmark_release_invalid", str(exc)) from exc
                print(json.dumps({"verified": bench_digest}))
            elif (root / ENVIRONMENT_MANIFEST).is_file():
                verified: BaseModel = load_environment_release(
                    root, parent_root=args.parent_root
                )
                print(json.dumps({"verified": verified.digest}))  # type: ignore[attr-defined]
            elif (root / SUITE_MANIFEST).is_file():
                verified = load_suite_release(root)
                print(json.dumps({"verified": verified.digest}))  # type: ignore[attr-defined]
            else:
                raise ReleaseError(
                    "release_unknown", f"no {ENVIRONMENT_MANIFEST} or {SUITE_MANIFEST}"
                )
        elif args.command == "compose":
            bundle = compose_bundle(
                args.releases,
                binding_path=args.binding,
                manifest_path=args.manifest,
                job_path=args.job,
                output=args.output,
                binding_proof_path=args.binding_proof,
                source=args.source,
            )
            print(json.dumps({"bundle": bundle.digest}))
        else:
            differing = compare(
                load_run_manifest(args.first), load_run_manifest(args.second)
            )
            print(json.dumps({"comparable": not differing, "differing": differing}))
    except ReleaseError as exc:
        print(json.dumps({"error": exc.code, "detail": exc.detail}), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
