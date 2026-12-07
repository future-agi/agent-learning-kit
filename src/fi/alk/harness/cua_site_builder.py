"""Auto-synthesizer & contract validator for stateful multi-page ``simulated_sites`` worlds & collaterals.

Generates complete, sealable simulated web applications and scenario collaterals conforming 100%
to Future AGI's canonical ``designed.build_environment`` + ``releases.seal_environment_release`` +
``world_tools.load_handlers`` + ``site_server.build_app`` architecture:

- ``site.json`` (validated against ``releases.SiteManifest`` + reserved TLD host)
- ``site/index.html``, ``site/app.js``, ``site/styles.css`` (strict-CSP ``default-src 'self'``,
  zero inline scripts/styles/event handlers, real client-side multi-page routing, optional
  downloadable files under ``site/downloads/``, optional upload form, optional Shadow DOM widget,
  optional same-origin ``site/embed.html`` iframe, optional ``/login`` session flow)
- ``world.sql`` (strictly allowlisted SQL types, finite literals, zero ``_alk_*`` tables)
- ``handlers/*.py`` (canonical ``def handle(args, db):`` contract using ``db.query`` / ``db.one``
  / ``db.execute`` with parameterized SQL and ``raise ToolError(...)`` for every refusal)
- ``tools.json``, ``policy.json``, ``environment.json`` (``taskly_site`` schema), ``README.md``
- ``collaterals/workspace/*`` (optional Desktop/OS scenario collaterals: invoices, CSVs, memos)
"""

from __future__ import annotations

import ast
import html
import json
import math
import re
import sqlite3
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from .releases import (
    _check_site,
    load_tools,
    validate_site_host,
)

_IDENT_RE = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
_PAGE_ROUTE_RE = re.compile(r"^/[a-z0-9/_-]*$")
_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}$")
_ALLOWED_SQL_TYPES = frozenset({"TEXT", "INTEGER", "REAL", "BOOLEAN", "NUMERIC"})
_SQL_TO_JSON_TYPE = {
    "TEXT": "string",
    "INTEGER": "integer",
    "REAL": "number",
    "NUMERIC": "number",
    "BOOLEAN": "boolean",
}


def _safe_ident(name: str) -> str:
    cleaned = str(name or "").strip().lower()
    if not _IDENT_RE.fullmatch(cleaned):
        raise ValueError(f"invalid SQL/tool identifier: {name!r}")
    if cleaned.startswith("_alk_"):
        raise ValueError(f"identifier {name!r} cannot use reserved _alk_ prefix")
    return cleaned


def _safe_sql_type(sql_type: str) -> str:
    norm = str(sql_type or "").strip().upper()
    if norm not in _ALLOWED_SQL_TYPES:
        raise ValueError(
            f"unsupported sql_type {sql_type!r}; allowed: {sorted(_ALLOWED_SQL_TYPES)}"
        )
    return norm


def _safe_page_route(route: str) -> str:
    cleaned = str(route or "").strip()
    if not _PAGE_ROUTE_RE.fullmatch(cleaned) or "//" in cleaned:
        raise ValueError(f"invalid SPA page route: {route!r}")
    return cleaned


def _safe_filename(name: str) -> str:
    cleaned = str(name or "").strip()
    if not _FILENAME_RE.fullmatch(cleaned) or ".." in cleaned:
        raise ValueError(f"invalid collateral filename: {name!r}")
    return cleaned


@dataclass(frozen=True)
class SiteEntityField:
    name: str
    sql_type: str = "TEXT"
    not_null: bool = True
    primary_key: bool = False


@dataclass(frozen=True)
class SiteActionSpec:
    """One state-mutating action exposed at ``POST /api/<tool_name>`` and rendered as a UI button."""

    tool_name: str
    label: str
    target_table: str
    id_column: str = "id"
    set_column: str = "status"
    set_value: str = "approved"
    allowed_from_values: tuple[str, ...] = ("pending", "open", "review")
    refusal_message: str = "Record is not in an eligible state for this transition."


@dataclass(frozen=True)
class SiteDownloadSpec:
    """One static downloadable collateral served at ``GET /downloads/<filename>``."""

    filename: str
    label: str
    content: str
    description: str = ""


@dataclass(frozen=True)
class SimulatedSiteSpec:
    """Declarative specification for synthesizing a sealable simulated website + scenario collaterals."""

    name: str
    host: str  # Reserved TLD: .test, .example, .invalid
    kind: str
    table_name: str
    fields: tuple[SiteEntityField, ...]
    seed_rows: tuple[dict[str, Any], ...]
    actions: tuple[SiteActionSpec, ...]
    pages: tuple[str, ...] = ("/", "/records", "/new", "/settings")
    list_tool_name: str = ""
    create_tool_name: str = ""
    initial_state_values: Mapping[str, Any] = field(default_factory=dict)
    downloads: tuple[SiteDownloadSpec, ...] = ()
    workspace_files: Mapping[str, str] = field(default_factory=dict)
    enable_uploads: bool = False
    enable_shadow_widget: bool = False
    enable_embedded_iframe: bool = False
    auth_users: tuple[Mapping[str, str], ...] = ()
    version: str = "1.0"

    def resolved_name(self) -> str:
        return _safe_ident(self.name)

    def resolved_list_tool(self) -> str:
        return _safe_ident(self.list_tool_name or f"{self.resolved_name()}_list_{self.table_name}")

    def resolved_create_tool(self) -> str:
        return _safe_ident(self.create_tool_name or f"{self.resolved_name()}_create_{self.table_name}")

    def resolved_upload_tool(self) -> str:
        return _safe_ident(f"{self.resolved_name()}_record_upload")


def _sql_literal(val: Any) -> str:
    if val is None:
        return "NULL"
    if isinstance(val, bool):
        return "1" if val else "0"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        if not math.isfinite(val):
            raise ValueError(f"non-finite float literal not permitted in SQL: {val!r}")
        return repr(val)
    escaped = str(val).replace("'", "''")
    return f"'{escaped}'"


def _validate_spec(spec: SimulatedSiteSpec) -> tuple[str, str, list[SiteEntityField], str, list[str]]:
    site_name = spec.resolved_name()
    table = _safe_ident(spec.table_name)
    if not spec.fields:
        raise ValueError("SimulatedSiteSpec.fields must not be empty")
    seen_cols: set[str] = set()
    validated_fields: list[SiteEntityField] = []
    for f in spec.fields:
        cname = _safe_ident(f.name)
        if cname in seen_cols:
            raise ValueError(f"duplicate column name {cname!r}")
        seen_cols.add(cname)
        validated_fields.append(
            SiteEntityField(
                name=cname,
                sql_type=_safe_sql_type(f.sql_type),
                not_null=bool(f.not_null),
                primary_key=bool(f.primary_key),
            )
        )
    pk_fields = [f.name for f in validated_fields if f.primary_key]
    pk_col = pk_fields[0] if pk_fields else validated_fields[0].name

    pages = [_safe_page_route(p) for p in spec.pages]
    if "/" not in pages:
        pages.insert(0, "/")
    if spec.downloads and "/downloads" not in pages:
        pages.append("/downloads")
    if spec.auth_users and "/login" not in pages:
        pages.append("/login")

    # Validate actions against table, primary key, and unique tool names.
    seen_tools = {spec.resolved_list_tool(), spec.resolved_create_tool()}
    if spec.enable_uploads:
        seen_tools.add(spec.resolved_upload_tool())
    for act in spec.actions:
        tname = _safe_ident(act.tool_name)
        if tname in seen_tools:
            raise ValueError(f"duplicate tool name {tname!r}")
        seen_tools.add(tname)
        if _safe_ident(act.target_table) != table:
            raise ValueError(
                f"action {tname!r} target_table {act.target_table!r} must match spec.table_name {table!r}"
            )
        id_col = _safe_ident(act.id_column)
        if id_col != pk_col:
            raise ValueError(
                f"action {tname!r} id_column {id_col!r} must match primary key {pk_col!r}"
            )
        set_col = _safe_ident(act.set_column)
        if set_col not in seen_cols:
            raise ValueError(f"action {tname!r} set_column {set_col!r} is not a field on {table!r}")

    # Validate every seed row against declared columns and NOT NULL constraints.
    for idx, row in enumerate(spec.seed_rows):
        unknown = sorted(set(row.keys()) - seen_cols)
        if unknown:
            raise ValueError(f"seed_rows[{idx}] contains undeclared columns: {unknown}")
        for f in validated_fields:
            if (f.primary_key or f.not_null) and (f.name not in row or row[f.name] is None):
                raise ValueError(f"seed_rows[{idx}] missing NOT NULL column {f.name!r}")

    return site_name, table, validated_fields, pk_col, pages


def _build_world_sql(
    spec: SimulatedSiteSpec,
    table: str,
    fields: list[SiteEntityField],
) -> str:
    col_defs: list[str] = []
    col_names = [f.name for f in fields]
    for f in fields:
        parts = [f'"{f.name}"', f.sql_type]
        if f.primary_key:
            parts.append("PRIMARY KEY")
        elif f.not_null:
            parts.append("NOT NULL")
        col_defs.append(" ".join(parts))

    lines = [
        f"-- Auto-synthesized stateful world schema for {spec.resolved_name()} ({spec.host})",
        f'CREATE TABLE "{table}" (',
        "  " + ",\n  ".join(col_defs),
        ");",
        "",
    ]
    if spec.enable_uploads:
        lines.extend(
            [
                'CREATE TABLE "site_uploads" (',
                '  "id" TEXT PRIMARY KEY,',
                '  "filename" TEXT NOT NULL,',
                '  "content_sha256" TEXT NOT NULL,',
                '  "size_bytes" INTEGER NOT NULL',
                ");",
                "",
            ]
        )

    cols_sql = ", ".join(f'"{c}"' for c in col_names)
    for row in spec.seed_rows:
        vals = [_sql_literal(row.get(c)) for c in col_names]
        lines.append(f'INSERT INTO "{table}" ({cols_sql}) VALUES ({", ".join(vals)});')
    return "\n".join(lines) + "\n"


def _controlled_columns(spec: SimulatedSiteSpec) -> dict[str, Any]:
    """Columns controlled by state-machine actions cannot be freely forged on record creation."""
    controlled: dict[str, Any] = {}
    for act in spec.actions:
        col = _safe_ident(act.set_column)
        if col in spec.initial_state_values:
            controlled[col] = spec.initial_state_values[col]
        elif act.allowed_from_values:
            controlled[col] = act.allowed_from_values[0]
        else:
            controlled[col] = "pending"
    return controlled


def _coerce_expr(var_name: str, sql_type: str) -> str:
    if sql_type == "INTEGER":
        return f"int({var_name})"
    if sql_type in ("REAL", "NUMERIC"):
        return f"float({var_name})"
    if sql_type == "BOOLEAN":
        return f"bool({var_name})"
    return f"str({var_name}).strip()"


def _build_handlers_py(
    spec: SimulatedSiteSpec,
    table: str,
    fields: list[SiteEntityField],
    pk_col: str,
) -> dict[str, str]:
    """Generate canonical ``def handle(args, db):`` handlers matching ``world_tools.py`` & ``taskly_site``."""
    list_tool = spec.resolved_list_tool()
    create_tool = spec.resolved_create_tool()
    col_names = [f.name for f in fields]
    field_types = {f.name: f.sql_type for f in fields}
    cols_select = ", ".join(f'"{c}"' for c in col_names)
    controlled = _controlled_columns(spec)
    create_input_cols = [c for c in col_names if c not in controlled]

    files: dict[str, str] = {}
    # 1. List handler
    status_col = next((c for c in col_names if c == "status"), None)
    status_filter_code = (
        "    status = str((args or {}).get('status') or '').strip()\n"
        "    if status:\n"
        f"        rows = db.query('SELECT {cols_select} FROM \"{table}\" WHERE \"status\" = ? ORDER BY \"{pk_col}\"', (status,))\n"
        "    else:\n"
        f"        rows = db.query('SELECT {cols_select} FROM \"{table}\" ORDER BY \"{pk_col}\"')\n"
        if status_col
        else f"    rows = db.query('SELECT {cols_select} FROM \"{table}\" ORDER BY \"{pk_col}\"')\n"
    )
    files[f"{list_tool}.py"] = (
        f'"""List rows from {table} with optional status filter."""\n'
        "def handle(args, db):\n"
        + status_filter_code
        + "    return {'rows': rows, 'count': len(rows)}\n"
    )

    # 2. Create handler (forces initial state on state-machine columns so agents cannot forge terminal states)
    placeholders = ", ".join("?" for _ in col_names)
    coerce_lines: list[str] = []
    for c in create_input_cols:
        ctype = field_types[c]
        if ctype in ("INTEGER", "REAL", "NUMERIC"):
            coerce_lines.append(
                f"    try:\n"
                f"        record[{c!r}] = {_coerce_expr(f'args[{c!r}]', ctype)}\n"
                f"    except (TypeError, ValueError) as exc:\n"
                f"        raise ToolError('Field {c} must be numeric.') from exc\n"
            )
        elif ctype == "BOOLEAN":
            coerce_lines.append(f"    record[{c!r}] = bool(args[{c!r}])\n")
        else:
            coerce_lines.append(
                f"    val_{c} = str(args[{c!r}]).strip()\n"
                f"    if not val_{c}:\n"
                f"        raise ToolError('Field {c} must not be empty.')\n"
                f"    record[{c!r}] = val_{c}\n"
            )
    for c, init_val in controlled.items():
        coerce_lines.append(f"    record[{c!r}] = {init_val!r}\n")

    files[f"{create_tool}.py"] = (
        f'"""Create a new record in {table} with enforced initial state."""\n'
        "def handle(args, db):\n"
        "    args = dict(args or {})\n"
        f"    required = {create_input_cols!r}\n"
        "    missing = [c for c in required if c not in args or args[c] in (None, '')]\n"
        "    if missing:\n"
        "        raise ToolError('Missing required fields: ' + ', '.join(missing))\n"
        "    record = {}\n"
        + "".join(coerce_lines)
        + f"    pk_val = record[{pk_col!r}]\n"
        f"    existing = db.one('SELECT \"{pk_col}\" FROM \"{table}\" WHERE \"{pk_col}\" = ?', (pk_val,))\n"
        "    if existing is not None:\n"
        "        raise ToolError('Record ' + repr(pk_val) + ' already exists.')\n"
        f"    values = tuple(record[c] for c in {col_names!r})\n"
        f"    db.execute('INSERT INTO \"{table}\" ({cols_select}) VALUES ({placeholders})', values)\n"
        "    return {'created': record}\n"
    )

    # 3. State-transition action handlers (strict ToolError refusals)
    pk_type = field_types[pk_col]
    for act in spec.actions:
        tname = _safe_ident(act.tool_name)
        set_col = _safe_ident(act.set_column)
        allowed = list(act.allowed_from_values)
        if pk_type in ("INTEGER", "REAL", "NUMERIC"):
            pk_parse = (
                "    try:\n"
                f"        rec_id = {_coerce_expr('raw_id', pk_type)}\n"
                "    except (TypeError, ValueError) as exc:\n"
                f"        raise ToolError('{pk_col} must be numeric.') from exc\n"
            )
        else:
            pk_parse = "    rec_id = str(raw_id).strip()\n"
        files[f"{tname}.py"] = (
            f'"""Execute state transition {tname} on {table}."""\n'
            "def handle(args, db):\n"
            "    args = dict(args or {})\n"
            f"    raw_id = args.get({pk_col!r})\n"
            "    if raw_id is None or str(raw_id).strip() == '':\n"
            f"        raise ToolError('{pk_col} is required.')\n"
            + pk_parse
            + f"    current = db.one('SELECT {cols_select} FROM \"{table}\" WHERE \"{pk_col}\" = ?', (rec_id,))\n"
            "    if current is None:\n"
            "        raise ToolError('Record ' + repr(rec_id) + ' not found.')\n"
            f"    allowed = {allowed!r}\n"
            f"    cur_val = str(current.get({set_col!r}, ''))\n"
            "    if allowed and cur_val not in allowed:\n"
            f"        raise ToolError({act.refusal_message!r})\n"
            f"    db.execute('UPDATE \"{table}\" SET \"{set_col}\" = ? WHERE \"{pk_col}\" = ?', ({act.set_value!r}, rec_id))\n"
            f"    updated = db.one('SELECT {cols_select} FROM \"{table}\" WHERE \"{pk_col}\" = ?', (rec_id,))\n"
            "    return {'updated': updated, 'previous_value': cur_val}\n"
        )

    # 4. Optional upload handler
    if spec.enable_uploads:
        up_tool = spec.resolved_upload_tool()
        files[f"{up_tool}.py"] = (
            '"""Record an uploaded document artifact into site_uploads."""\n'
            "import hashlib\n"
            "\n"
            "def handle(args, db):\n"
            "    args = dict(args or {})\n"
            "    filename = str(args.get('filename') or '').strip()\n"
            "    content = str(args.get('content') or '')\n"
            "    if not filename:\n"
            "        raise ToolError('filename is required.')\n"
            "    raw = content.encode('utf-8')\n"
            "    digest = hashlib.sha256(raw).hexdigest()\n"
            "    upload_id = 'upl-' + digest[:12]\n"
            "    existing = db.one('SELECT \"id\" FROM \"site_uploads\" WHERE \"id\" = ?', (upload_id,))\n"
            "    if existing is None:\n"
            "        db.execute(\n"
            "            'INSERT INTO \"site_uploads\" (\"id\", \"filename\", \"content_sha256\", \"size_bytes\") VALUES (?, ?, ?, ?)',\n"
            "            (upload_id, filename, digest, len(raw)),\n"
            "        )\n"
            "    return {'upload_id': upload_id, 'filename': filename, 'content_sha256': digest, 'size_bytes': len(raw)}\n"
        )
    return files


def _build_spa_assets(
    spec: SimulatedSiteSpec,
    table: str,
    fields: list[SiteEntityField],
    pk_col: str,
    pages: list[str],
) -> dict[str, str]:
    """Generate strict-CSP multi-page SPA backed by ``POST /api/<tool>`` + real collaterals."""
    site_name = spec.resolved_name()
    list_tool = spec.resolved_list_tool()
    create_tool = spec.resolved_create_tool()
    upload_tool = spec.resolved_upload_tool() if spec.enable_uploads else None
    col_names = [f.name for f in fields]
    controlled = _controlled_columns(spec)
    create_cols = [f.name for f in fields if f.name not in controlled]

    # Collect all possible status values dynamically from actions + seed rows.
    status_options_set: list[str] = []
    for row in spec.seed_rows:
        st = str(row.get("status") or "").strip()
        if st and st not in status_options_set:
            status_options_set.append(st)
    for act in spec.actions:
        if _safe_ident(act.set_column) == "status":
            for v in (*act.allowed_from_values, act.set_value):
                sv = str(v).strip()
                if sv and sv not in status_options_set:
                    status_options_set.append(sv)

    actions_meta = [
        {
            "tool": _safe_ident(a.tool_name),
            "label": a.label,
            "id_column": pk_col,
            "set_column": _safe_ident(a.set_column),
            "set_value": a.set_value,
            "allowed_from": list(a.allowed_from_values),
        }
        for a in spec.actions
    ]
    downloads_meta = [
        {
            "filename": _safe_filename(d.filename),
            "label": d.label,
            "description": d.description,
            "href": f"/files/{_safe_filename(d.filename)}",
        }
        for d in spec.downloads
    ]
    auth_users_meta = [
        {"email": str(u.get("email") or ""), "role": str(u.get("role") or "operator")}
        for u in spec.auth_users
        if u.get("email")
    ]

    esc_title = html.escape(f"{site_name.replace('_', ' ').title()} — {spec.kind}", quote=True)
    esc_brand = html.escape(site_name.replace("_", " ").title(), quote=True)
    esc_kind = html.escape(spec.kind, quote=True)
    esc_host = html.escape(spec.host, quote=True)
    esc_table = html.escape(table, quote=True)

    nav_links = "\n".join(
        f'      <a class="nav-link" href="{html.escape(p, quote=True)}" data-route="{html.escape(p, quote=True)}">'
        f'{html.escape("Overview" if p == "/" else p.strip("/").replace("-", " ").title(), quote=True)}</a>'
        for p in pages
    )
    status_opts_html = "\n".join(
        f'          <option value="{html.escape(v, quote=True)}">{html.escape(v.title(), quote=True)}</option>'
        for v in status_options_set
    )

    shadow_section = (
        '    <section id="shadow-panel" class="card"><h2>Policy Summary (Shadow DOM)</h2><div id="shadow-host"></div></section>\n'
        if spec.enable_shadow_widget
        else ""
    )
    iframe_section = (
        '    <section id="iframe-panel" class="card"><h2>Embedded Verification Notice</h2>'
        '<iframe id="embed-frame" title="Embedded notice" src="/embed.html" class="embed-frame"></iframe></section>\n'
        if spec.enable_embedded_iframe
        else ""
    )
    downloads_section = (
        '    <section id="downloads-panel" class="card"><h2>Downloadable Reports &amp; Collaterals</h2>'
        '<div id="downloads-list"></div></section>\n'
        if downloads_meta
        else ""
    )
    upload_section = (
        '    <section id="upload-panel" class="card"><h2>Upload Supporting Document</h2>'
        '<form id="upload-form"><input id="upload-file-input" type="file" name="file" />'
        '<button id="upload-submit-btn" type="submit">Upload Document</button></form></section>\n'
        if spec.enable_uploads
        else ""
    )
    login_section = (
        '    <section id="login-panel" class="card hidden"><h2>Sign In</h2>'
        '<form id="login-form"><div class="field-row"><label for="login-email">Email</label>'
        '<input id="login-email" name="email" type="email" required /></div>'
        '<button id="login-submit-btn" type="submit">Sign In</button></form></section>\n'
        if auth_users_meta
        else ""
    )

    index_html = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{esc_title}</title>
  <link rel="stylesheet" href="/styles.css" />
</head>
<body>
  <header class="topbar">
    <div class="brand">{esc_brand}</div>
    <nav class="nav" aria-label="Primary navigation">
{nav_links}
    </nav>
    <div class="badge" id="header-host">{esc_host}</div>
  </header>
  <main id="app-root" data-alk-preserve-id="1" class="container">
    <section class="toolbar">
      <h1 id="page-heading">{esc_kind}</h1>
      <div class="filters">
        <label for="status-filter">Status</label>
        <select id="status-filter" name="status">
          <option value="">All</option>
{status_opts_html}
        </select>
        <button id="refresh-btn" type="button">Refresh</button>
      </div>
    </section>
    <div id="status-banner" role="status" aria-live="polite" class="banner"></div>
    <section id="records-panel">
      <table class="data-table" aria-label="{esc_table} table">
        <thead><tr id="table-head"></tr></thead>
        <tbody id="table-body"></tbody>
      </table>
    </section>
    <section id="create-panel" class="card">
      <h2>New Record</h2>
      <form id="create-form"></form>
    </section>
{downloads_section}{upload_section}{shadow_section}{iframe_section}{login_section}
    <section id="settings-panel" class="card hidden">
      <h2>Workspace Settings</h2>
      <p id="settings-summary">Connected to {esc_host} ({esc_table}).</p>
    </section>
  </main>
  <script src="/app.js" defer></script>
</body>
</html>
"""
    styles_css = """* { box-sizing: border-box; }
body { margin: 0; font-family: system-ui, -apple-system, sans-serif; background: #f8fafc; color: #0f172a; }
.topbar { display: flex; align-items: center; justify-content: space-between; padding: 12px 24px; background: #0f172a; color: #f8fafc; }
.brand { font-weight: 700; font-size: 16px; }
.nav { display: flex; gap: 16px; }
.nav-link { color: #cbd5e1; text-decoration: none; font-size: 14px; }
.nav-link.active, .nav-link:hover { color: #ffffff; text-decoration: underline; }
.badge { font-size: 12px; background: #1e293b; padding: 4px 10px; border-radius: 999px; color: #94a3b8; }
.container { max-width: 1100px; margin: 24px auto; padding: 0 20px; }
.toolbar { display: flex; align-items: center; justify-content: space-between; margin-bottom: 16px; }
.filters { display: flex; gap: 10px; align-items: center; }
.banner { margin: 12px 0; padding: 10px 14px; border-radius: 6px; font-size: 14px; display: none; }
.banner.ok { display: block; background: #dcfce7; color: #166534; }
.banner.err { display: block; background: #fee2e2; color: #991b1b; }
.data-table { width: 100%; border-collapse: collapse; background: #ffffff; border: 1px solid #e2e8f0; }
.data-table th, .data-table td { text-align: left; padding: 10px 12px; border-bottom: 1px solid #e2e8f0; font-size: 14px; }
.data-table th { background: #f1f5f9; font-weight: 600; }
.card { margin-top: 24px; background: #ffffff; border: 1px solid #e2e8f0; border-radius: 8px; padding: 16px; }
.hidden { display: none; }
button { background: #2563eb; color: #ffffff; border: none; border-radius: 6px; padding: 6px 12px; cursor: pointer; font-size: 13px; margin-right: 6px; }
button:disabled { background: #94a3b8; cursor: not-allowed; }
.field-row { margin-bottom: 10px; display: flex; flex-direction: column; gap: 4px; }
input, select { padding: 6px 10px; border: 1px solid #cbd5e1; border-radius: 6px; font-size: 14px; }
.download-link { display: inline-block; margin-right: 12px; color: #1d4ed8; font-weight: 600; }
.embed-frame { width: 100%; height: 110px; border: 1px solid #cbd5e1; border-radius: 6px; }
"""
    config_payload = {
        "list_tool": list_tool,
        "create_tool": create_tool,
        "upload_tool": upload_tool,
        "columns": col_names,
        "create_columns": create_cols,
        "pk": pk_col,
        "actions": actions_meta,
        "downloads": downloads_meta,
        "enable_shadow_widget": bool(spec.enable_shadow_widget),
        "auth_users": auth_users_meta,
        "host": spec.host,
    }
    app_js = f"""(function () {{
  const CONFIG = {json.dumps(config_payload, sort_keys=True)};

  async function postJson(tool, payload) {{
    const resp = await fetch("/api/" + tool, {{
      method: "POST",
      headers: {{ "Content-Type": "application/json" }},
      body: JSON.stringify(payload || {{}}),
    }});
    let data = null;
    try {{
      data = await resp.json();
    }} catch (_err) {{
      data = null;
    }}
    if (!resp.ok || !data || data.ok !== true) {{
      throw new Error((data && data.error) || ("HTTP " + resp.status));
    }}
    return data.result;
  }}

  function showBanner(msg, isError) {{
    const el = document.getElementById("status-banner");
    if (!el) return;
    el.textContent = msg;
    el.className = isError ? "banner err" : "banner ok";
  }}

  function applyRoute(pathname) {{
    const route = pathname || "/";
    document.querySelectorAll(".nav-link").forEach((link) => {{
      link.classList.toggle("active", link.getAttribute("data-route") === route);
    }});
    const records = document.getElementById("records-panel");
    const create = document.getElementById("create-panel");
    const downloads = document.getElementById("downloads-panel");
    const upload = document.getElementById("upload-panel");
    const settings = document.getElementById("settings-panel");
    const login = document.getElementById("login-panel");
    const setVis = (el, show) => {{ if (el) el.classList.toggle("hidden", !show); }};
    if (route === "/new") {{
      setVis(records, false); setVis(create, true); setVis(downloads, false); setVis(upload, false); setVis(settings, false); setVis(login, false);
    }} else if (route === "/downloads") {{
      setVis(records, false); setVis(create, false); setVis(downloads, true); setVis(upload, true); setVis(settings, false); setVis(login, false);
    }} else if (route === "/settings") {{
      setVis(records, false); setVis(create, false); setVis(downloads, false); setVis(upload, false); setVis(settings, true); setVis(login, false);
    }} else if (route === "/login") {{
      setVis(records, false); setVis(create, false); setVis(downloads, false); setVis(upload, false); setVis(settings, false); setVis(login, true);
    }} else {{
      setVis(records, true); setVis(create, true); setVis(downloads, true); setVis(upload, true); setVis(settings, false); setVis(login, false);
    }}
  }}

  async function loadRows() {{
    const filter = document.getElementById("status-filter");
    const status = filter ? filter.value : "";
    const result = await postJson(CONFIG.list_tool, status ? {{ status }} : {{}});
    const rows = (result && result.rows) || [];
    const thead = document.getElementById("table-head");
    const tbody = document.getElementById("table-body");
    if (!thead || !tbody) return;
    thead.innerHTML = "";
    for (const col of CONFIG.columns) {{
      const th = document.createElement("th");
      th.textContent = col;
      thead.appendChild(th);
    }}
    const actTh = document.createElement("th");
    actTh.textContent = "Actions";
    thead.appendChild(actTh);

    tbody.innerHTML = "";
    for (const row of rows) {{
      const pkStr = String(row[CONFIG.pk] ?? "");
      const tr = document.createElement("tr");
      tr.setAttribute("data-record-id", pkStr);
      for (const col of CONFIG.columns) {{
        const td = document.createElement("td");
        td.textContent = String(row[col] ?? "");
        tr.appendChild(td);
      }}
      const actTd = document.createElement("td");
      for (const act of CONFIG.actions) {{
        const btn = document.createElement("button");
        btn.type = "button";
        btn.textContent = act.label;
        btn.setAttribute("data-testid", act.tool + "-" + pkStr);
        btn.setAttribute("aria-label", act.label + " " + pkStr);
        const curVal = String(row[act.set_column] ?? "");
        if (act.allowed_from.length > 0 && !act.allowed_from.includes(curVal)) {{
          btn.disabled = true;
        }}
        btn.addEventListener("click", async () => {{
          try {{
            const payload = {{}};
            payload[act.id_column] = row[CONFIG.pk];
            await postJson(act.tool, payload);
            showBanner(act.label + " completed for " + pkStr, false);
            await loadRows();
          }} catch (err) {{
            showBanner(String(err.message || err), true);
          }}
        }});
        actTd.appendChild(btn);
      }}
      tr.appendChild(actTd);
      tbody.appendChild(tr);
    }}
  }}

  function buildCreateForm() {{
    const form = document.getElementById("create-form");
    if (!form) return;
    form.innerHTML = "";
    for (const col of CONFIG.create_columns) {{
      const wrap = document.createElement("div");
      wrap.className = "field-row";
      const lbl = document.createElement("label");
      lbl.setAttribute("for", "field-" + col);
      lbl.textContent = col;
      const inp = document.createElement("input");
      inp.id = "field-" + col;
      inp.name = col;
      inp.type = "text";
      wrap.append(lbl, inp);
      form.appendChild(wrap);
    }}
    const submit = document.createElement("button");
    submit.id = "create-submit-btn";
    submit.type = "submit";
    submit.textContent = "Create";
    form.appendChild(submit);
    form.addEventListener("submit", async (ev) => {{
      ev.preventDefault();
      const fd = new FormData(form);
      const payload = {{}};
      for (const [k, v] of fd.entries()) payload[k] = String(v).trim();
      try {{
        await postJson(CONFIG.create_tool, payload);
        showBanner("Created record successfully", false);
        form.reset();
        await loadRows();
      }} catch (err) {{
        showBanner(String(err.message || err), true);
      }}
    }});
  }}

  function buildDownloads() {{
    const list = document.getElementById("downloads-list");
    if (!list) return;
    list.innerHTML = "";
    for (const item of CONFIG.downloads) {{
      const a = document.createElement("a");
      a.className = "download-link";
      a.href = item.href;
      a.setAttribute("download", item.filename);
      a.setAttribute("data-testid", "download-" + item.filename);
      a.textContent = item.label || item.filename;
      list.appendChild(a);
    }}
  }}

  function buildUploadForm() {{
    const form = document.getElementById("upload-form");
    if (!form || !CONFIG.upload_tool) return;
    form.addEventListener("submit", async (ev) => {{
      ev.preventDefault();
      const inp = document.getElementById("upload-file-input");
      const file = inp && inp.files && inp.files[0];
      if (!file) {{
        showBanner("Select a file to upload", true);
        return;
      }}
      try {{
        const content = await file.text();
        const res = await postJson(CONFIG.upload_tool, {{ filename: file.name, content }});
        showBanner("Uploaded " + res.filename + " (" + res.size_bytes + " bytes)", false);
      }} catch (err) {{
        showBanner(String(err.message || err), true);
      }}
    }});
  }}

  function buildShadowWidget() {{
    if (!CONFIG.enable_shadow_widget) return;
    const host = document.getElementById("shadow-host");
    if (!host || !host.attachShadow) return;
    const root = host.attachShadow({{ mode: "open" }});
    const wrap = document.createElement("div");
    const p = document.createElement("p");
    p.textContent = "All actions are logged and verified against backend world state.";
    const btn = document.createElement("button");
    btn.type = "button";
    btn.id = "shadow-ack-btn";
    btn.textContent = "Acknowledge policy";
    btn.addEventListener("click", () => showBanner("Policy acknowledged via Shadow DOM", false));
    wrap.append(p, btn);
    root.appendChild(wrap);
  }}

  function buildLoginForm() {{
    const form = document.getElementById("login-form");
    if (!form) return;
    form.addEventListener("submit", (ev) => {{
      ev.preventDefault();
      const inp = document.getElementById("login-email");
      const email = inp ? inp.value.trim() : "";
      if (!email) return;
      try {{
        window.localStorage.setItem("alk_site_user", email);
      }} catch (_e) {{}}
      showBanner("Signed in as " + email, false);
      window.history.pushState({{}}, "", "/");
      applyRoute("/");
    }});
  }}

  document.addEventListener("DOMContentLoaded", () => {{
    buildCreateForm();
    buildDownloads();
    buildUploadForm();
    buildShadowWidget();
    buildLoginForm();
    document.querySelectorAll(".nav-link").forEach((link) => {{
      link.addEventListener("click", (ev) => {{
        ev.preventDefault();
        const target = link.getAttribute("data-route") || "/";
        window.history.pushState({{}}, "", target);
        applyRoute(target);
      }});
    }});
    window.addEventListener("popstate", () => applyRoute(window.location.pathname));
    applyRoute(window.location.pathname);
    const filter = document.getElementById("status-filter");
    if (filter) filter.addEventListener("change", () => loadRows().catch((e) => showBanner(String(e), true)));
    const refresh = document.getElementById("refresh-btn");
    if (refresh) refresh.addEventListener("click", () => loadRows().catch((e) => showBanner(String(e), true)));
    loadRows().catch((e) => showBanner(String(e), true));
  }});
}})();
"""
    assets = {
        "index.html": index_html,
        "styles.css": styles_css,
        "app.js": app_js,
    }
    if spec.enable_embedded_iframe:
        assets["embed.html"] = (
            "<!doctype html>\n<html lang=\"en\"><head><meta charset=\"utf-8\" />"
            "<link rel=\"stylesheet\" href=\"/styles.css\" /></head>"
            f"<body><p id=\"iframe-notice\">Verification notice for {esc_brand} ({esc_host}).</p></body></html>\n"
        )
    for dl in spec.downloads:
        fname = _safe_filename(dl.filename)
        assets[f"files/{fname}"] = dl.content
    return assets


def materialize_workspace_collaterals(
    workspace_files: Mapping[str, str],
    destination_dir: str | Path,
) -> list[str]:
    """Materialize desktop/OS scenario collateral files safely inside ``destination_dir``."""
    dest = Path(destination_dir).resolve()
    dest.mkdir(parents=True, exist_ok=True)
    written: list[str] = []
    for raw_name, content in workspace_files.items():
        fname = _safe_filename(raw_name)
        target = (dest / fname).resolve()
        target.relative_to(dest)
        target.write_text(str(content), encoding="utf-8")
        written.append(fname)
    return written


def synthesize_simulated_site(spec: SimulatedSiteSpec, output_dir: str | Path) -> dict[str, Any]:
    """Synthesize a complete, sealable ``simulated_sites`` world + scenario collaterals on disk."""
    host = validate_site_host(spec.host)
    site_name, table, fields, pk_col, pages = _validate_spec(spec)
    root = Path(output_dir)
    site_dir = root / "site"
    handlers_dir = root / "handlers"
    site_dir.mkdir(parents=True, exist_ok=True)
    handlers_dir.mkdir(parents=True, exist_ok=True)

    # 1. site.json (SiteManifest)
    site_meta = {
        "host": host,
        "name": site_name.replace("_", " ").title(),
        "kind": spec.kind,
        "version": spec.version,
        "pages": pages,
        "seed_label": f"{len(spec.seed_rows)} seeded rows",
        "reset_method": "Snapshot of the seed",
    }
    (root / "site.json").write_text(json.dumps(site_meta, indent=2) + "\n", encoding="utf-8")

    # 2. Strict-CSP SPA + static downloadable collaterals under site/
    assets = _build_spa_assets(spec, table, fields, pk_col, pages)
    for rel_path, content in assets.items():
        target = site_dir / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    # 3. world.sql (zero _alk_* tables)
    (root / "world.sql").write_text(_build_world_sql(spec, table, fields), encoding="utf-8")

    # 4. handlers/*.py (canonical def handle(args, db): + raise ToolError)
    handler_files = _build_handlers_py(spec, table, fields, pk_col)
    for fname, code in handler_files.items():
        (handlers_dir / fname).write_text(code, encoding="utf-8")

    # 5. tools.json (type-accurate JSON Schema matching sql_type)
    list_tool = spec.resolved_list_tool()
    create_tool = spec.resolved_create_tool()
    controlled = _controlled_columns(spec)
    field_types = {f.name: f.sql_type for f in fields}
    create_cols = [f.name for f in fields if f.name not in controlled]
    tools_payload: list[dict[str, Any]] = [
        {
            "name": list_tool,
            "description": f"List {table} rows with optional status filter.",
            "mutates_state": False,
            "parameters": {"type": "object", "properties": {"status": {"type": "string"}}},
        },
        {
            "name": create_tool,
            "description": f"Create a new record in {table} with enforced initial state.",
            "mutates_state": True,
            "parameters": {
                "type": "object",
                "properties": {c: {"type": _SQL_TO_JSON_TYPE[field_types[c]]} for c in create_cols},
                "required": create_cols,
            },
        },
        *[
            {
                "name": _safe_ident(a.tool_name),
                "description": a.label,
                "mutates_state": True,
                "parameters": {
                    "type": "object",
                    "properties": {pk_col: {"type": _SQL_TO_JSON_TYPE[field_types[pk_col]]}},
                    "required": [pk_col],
                },
            }
            for a in spec.actions
        ],
    ]
    if spec.enable_uploads:
        tools_payload.append(
            {
                "name": spec.resolved_upload_tool(),
                "description": "Record an uploaded document artifact.",
                "mutates_state": True,
                "parameters": {
                    "type": "object",
                    "properties": {
                        "filename": {"type": "string"},
                        "content": {"type": "string"},
                    },
                    "required": ["filename", "content"],
                },
            }
        )
    (root / "tools.json").write_text(json.dumps(tools_payload, indent=2) + "\n", encoding="utf-8")

    # 6. policy.json (required by releases.seal_environment_release)
    policy_rules = [
        {
            "id": f"invariant_{_safe_ident(a.tool_name)}",
            "text": f"{a.label} ({_safe_ident(a.tool_name)}): {a.refusal_message}",
            "class": "system_invariant",
        }
        for a in spec.actions
    ]
    if not policy_rules:
        policy_rules.append(
            {
                "id": f"{site_name}_backend_truth",
                "text": f"All state changes in {site_name} must persist in table {table}.",
                "class": "system_invariant",
            }
        )
    (root / "policy.json").write_text(
        json.dumps({"rules": policy_rules}, indent=2) + "\n", encoding="utf-8"
    )

    # 7. environment.json (exact taskly_site / designed.build_environment shape)
    env_payload = {
        "derived_from": f"simulated_websites:{site_name}",
        "name": site_name,
        "notes": f"Auto-synthesized simulated website {site_name} ({host}): {spec.kind} backed by table {table}.",
        "sequences": [
            {
                "name": f"list_{table}",
                "calls": [{"tool": list_tool, "arguments": {}}],
            }
        ],
        "world_checks": {
            f"{table}_seeded": (
                f"def check(world, calls):\n"
                f"    rows = world.records({table!r})\n"
                f"    return len(rows) >= {len(spec.seed_rows)}, f'expected >= {len(spec.seed_rows)} rows, got {{len(rows)}}'\n"
            )
        },
    }
    (root / "environment.json").write_text(json.dumps(env_payload, indent=2) + "\n", encoding="utf-8")

    # 8. README.md
    (root / "README.md").write_text(
        f"# {site_name.replace('_', ' ').title()}\n\n{spec.kind} simulated website served at `{host}`.\n",
        encoding="utf-8",
    )

    # 9. Optional Desktop / OS workspace collaterals
    workspace_written: list[str] = []
    if spec.workspace_files:
        workspace_written = materialize_workspace_collaterals(
            spec.workspace_files, root / "collaterals" / "workspace"
        )

    return {
        "root": str(root),
        "name": site_name,
        "host": host,
        "site_json": str(root / "site.json"),
        "world_sql": str(root / "world.sql"),
        "handlers": sorted(handler_files.keys()),
        "tools": [t["name"] for t in tools_payload],
        "downloads": [d.filename for d in spec.downloads],
        "workspace_collaterals": workspace_written,
    }


class _CspHtmlAuditParser(HTMLParser):
    """Strict HTML audit rejecting inline <script>, inline <style>, style=, on*=, and <meta http-equiv=refresh>."""

    def __init__(self) -> None:
        super().__init__()
        self.violations: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if t == "script" and not attr_map.get("src", "").strip():
            self.violations.append("inline <script> without src violates CSP default-src 'self'")
        if t == "style":
            self.violations.append("inline <style> tag violates CSP default-src 'self'")
        if t == "meta" and attr_map.get("http-equiv", "").strip().lower() == "refresh":
            self.violations.append("<meta http-equiv=refresh> redirect is forbidden")
        for k in attr_map:
            if k == "style":
                self.violations.append(f"inline style= attribute on <{t}> violates CSP")
            elif k.startswith("on"):
                self.violations.append(f"inline event handler {k}= on <{t}> violates CSP")


def validate_simulated_site_bundle(
    bundle_dir: str | Path,
    *,
    verify_seal: bool = True,
) -> dict[str, Any]:
    """Deep contract validation for any ``simulated_sites`` bundle directory.

    Validates:
    - Required files + ``releases.load_tools`` + ``releases._check_site``
    - Real ``world_tools.load_handlers`` compilation & ``handle(args, db)`` signature
    - Real SQLite execution of ``world.sql`` + zero ``_alk_*`` tables (via ``sqlite_master``)
    - Strict HTMLParser CSP audit on every ``site/*.html`` (blocks inline script/style/on*=/meta refresh)
    - Optional full seal proof via ``designed.build_environment`` -> ``releases.seal_environment_release``
    """
    root = Path(bundle_dir)
    errors: list[str] = []
    required = ("site.json", "world.sql", "tools.json", "policy.json", "environment.json", "site/index.html", "site/app.js")
    for rel in required:
        if not (root / rel).is_file():
            errors.append(f"missing required artifact {rel}")

    site_meta: dict[str, Any] = {}
    if (root / "site.json").is_file():
        try:
            site_meta = json.loads((root / "site.json").read_text(encoding="utf-8"))
            validate_site_host(site_meta.get("host"))
        except Exception as exc:  # noqa: BLE001
            errors.append(f"invalid site.json: {exc}")

    # Validate world.sql by actually executing it in SQLite and checking table names via sqlite_master.
    if (root / "world.sql").is_file():
        sql_text = (root / "world.sql").read_text(encoding="utf-8")
        try:
            conn = sqlite3.connect(":memory:")
            try:
                conn.executescript(sql_text)
                tables = [
                    r[0]
                    for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                ]
                alk_tables = [t for t in tables if t.lower().startswith("_alk_")]
                if alk_tables:
                    errors.append(f"world.sql defines forbidden _alk_* tables: {alk_tables}")
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001
            errors.append(f"world.sql failed SQLite execution: {exc}")

    # Strict HTMLParser CSP audit on every HTML file under site/.
    if (root / "site").is_dir():
        for html_file in sorted((root / "site").rglob("*.html")):
            parser = _CspHtmlAuditParser()
            parser.feed(html_file.read_text(encoding="utf-8"))
            for v in parser.violations:
                errors.append(f"{html_file.relative_to(root).as_posix()}: {v}")

    # Validate tools.json + handler compilation & handle(args, db) contract + releases._check_site.
    tools_count = 0
    if not errors:
        try:
            tools = load_tools(root)
            tools_count = len(tools)
            for tool in tools:
                tname = _safe_ident(tool.name)
                hpath = root / "handlers" / f"{tname}.py"
                if not hpath.is_file():
                    raise FileNotFoundError(f"missing handler handlers/{tname}.py")
                src = hpath.read_text(encoding="utf-8")
                compile(src, f"<handler:{tname}>", "exec")
                tree = ast.parse(src, filename=f"<handler:{tname}>")
                handle_defs = [
                    node
                    for node in tree.body
                    if isinstance(node, ast.FunctionDef) and node.name == "handle"
                ]
                if not handle_defs:
                    raise ValueError(f"handlers/{tname}.py does not define handle(args, db)")
                fn_args = handle_defs[-1].args
                if len(fn_args.args) < 2 and fn_args.vararg is None:
                    raise ValueError(f"handlers/{tname}.py handle() must accept (args, db)")
            _check_site(root, tools)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"release contract check failed: {exc}")

    # Full end-to-end seal proof via designed.build_environment -> seal_environment_release!
    release_digest: str | None = None
    if verify_seal and not errors:
        try:
            from fi.alk.environments import designed

            with tempfile.TemporaryDirectory(prefix="alk-site-seal-") as td:
                release_digest = designed.build_environment(root, Path(td) / "environment")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"seal_environment_release failed: {exc}")

    return {
        "valid": not errors,
        "host": site_meta.get("host"),
        "pages": site_meta.get("pages") or [],
        "tool_count": tools_count,
        "release_digest": release_digest,
        "errors": errors,
    }
