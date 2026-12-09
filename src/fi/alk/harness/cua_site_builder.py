"""Deterministic CSP-safe site scaffolder from a built world's handlers and schema.

Generates starting static files (``index.html``, ``app.js``, ``styles.css``, ``site.json``) that
conform to ``site_server.build_app`` and pass ``releases._check_site``:

- Strict CSP ``default-src 'self'`` (zero inline scripts, styles, or event-handler attributes).
- One form per world handler calling ``POST /api/<tool>`` with ``Content-Type: application/json``
  (and ``X-ALK-Site-Key`` when provided via meta tag; in hosted worlds the browser proxy injects it).
- One list view section per domain collection in ``schema``.
- Every ``/api/<tool>`` URL emitted exists in ``handlers``.
"""

from __future__ import annotations

import html
import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from .releases import SITE_KEY_HEADER, validate_site_host

SCAFFOLD_TEMPLATES: tuple[str, ...] = ("upload", "login", "download")
_TEMPLATE_DEFAULT_TOOLS: dict[str, str] = {
    "upload": "upload_file",
    "login": "login",
    "download": "download_file",
}
_TEMPLATE_ROUTES: dict[str, tuple[str, str, str]] = {
    "upload": ("/upload", "upload.html", "Upload"),
    "login": ("/login", "login.html", "Login"),
    "download": ("/download", "download.html", "Downloads"),
}

_TOOL_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]{0,63}$")
_ARG_ACCESS_RE = re.compile(
    r"""args(?:\.get\(\s*|\[\s*)['"]([A-Za-z_][A-Za-z0-9_]*)['"]"""
)
_INTERNAL_PREFIXES = ("_alk_", "sqlite_")


def _extract_handler_info(name: str, spec: Any) -> tuple[list[str], str]:
    """Extract parameter names and description from a HandlerSpec, ToolSpec, ToolDefinition, mapping, or source."""
    if spec is None:
        return [], ""
    if isinstance(spec, str):
        seen: list[str] = []
        for match in _ARG_ACCESS_RE.finditer(spec):
            arg = match.group(1)
            if arg not in seen:
                seen.append(arg)
        return seen, ""
    if isinstance(spec, Mapping):
        desc = str(spec.get("description") or "")
        raw_args = spec.get("args")
        if isinstance(raw_args, (list, tuple)):
            return [str(a) for a in raw_args if str(a).strip()], desc
        params = spec.get("parameters")
        if isinstance(params, Mapping):
            props = params.get("properties")
            if isinstance(props, Mapping):
                return [str(k) for k in props], desc
            return [str(k) for k in params], desc
        return [], desc
    desc = str(getattr(spec, "description", "") or "")
    raw_args = getattr(spec, "args", None)
    if isinstance(raw_args, (list, tuple)):
        return [str(a) for a in raw_args if str(a).strip()], desc
    params = getattr(spec, "parameters", None)
    if isinstance(params, Mapping):
        props = params.get("properties")
        if isinstance(props, Mapping):
            return [str(k) for k in props], desc
        return [str(k) for k in params], desc
    return [], desc


def _extract_handler_arg_types(spec: Any) -> dict[str, str]:
    """Extract parameter schema types (e.g. ``integer``, ``number``) from a handler/tool spec."""
    params: Any = None
    if isinstance(spec, Mapping):
        params = spec.get("parameters")
    elif spec is not None and not isinstance(spec, str):
        params = getattr(spec, "parameters", None)
    if not isinstance(params, Mapping):
        return {}
    props = params.get("properties")
    if not isinstance(props, Mapping):
        return {}
    out: dict[str, str] = {}
    for key, prop in props.items():
        if not isinstance(prop, Mapping):
            continue
        raw_type = prop.get("type")
        types: list[str] = []
        if isinstance(raw_type, str):
            types.append(raw_type)
        elif isinstance(raw_type, (list, tuple)):
            types.extend(str(item) for item in raw_type if isinstance(item, str))
        non_null = [t for t in types if t != "null"]
        if len(non_null) == 1 and non_null[0] in ("integer", "number"):
            out[str(key)] = non_null[0]
    return out


def _extract_schema_columns(schema: Mapping[str, Any]) -> dict[str, list[str]]:
    """Normalize schema mapping (table -> columns dict / list / sample rows) into table -> column names."""
    collections: dict[str, list[str]] = {}
    for raw_table, definition in schema.items():
        table = str(raw_table or "").strip()
        if not table or table.startswith(_INTERNAL_PREFIXES):
            continue
        cols: list[str] = []
        if isinstance(definition, Mapping):
            fields = (
                definition.get("fields")
                or definition.get("columns")
                or definition.get("properties")
            )
            if isinstance(fields, Mapping):
                cols = [str(k) for k in fields]
            elif isinstance(fields, (list, tuple)):
                cols = [str(c) for c in fields if str(c).strip()]
            else:
                cols = [str(k) for k in definition]
        elif isinstance(definition, (list, tuple)):
            if definition and isinstance(definition[0], Mapping):
                seen: list[str] = []
                for row in definition:
                    if isinstance(row, Mapping):
                        for k in row:
                            ks = str(k)
                            if ks not in seen:
                                seen.append(ks)
                cols = seen
            else:
                cols = [str(c) for c in definition if str(c).strip()]
        collections[table] = cols
    return collections


_MAX_INITIAL_ROWS = 25
_STATUS_BADGE_CLASSES: dict[str, str] = {
    "approved": "badge badge-success",
    "accepted": "badge badge-success",
    "completed": "badge badge-success",
    "delivered": "badge badge-success",
    "active": "badge badge-success",
    "paid": "badge badge-success",
    "published": "badge badge-success",
    "open": "badge badge-info",
    "ordered": "badge badge-info",
    "in_progress": "badge badge-info",
    "scheduled": "badge badge-info",
    "pending": "badge badge-warning",
    "review": "badge badge-warning",
    "draft": "badge badge-warning",
    "rejected": "badge badge-danger",
    "cancelled": "badge badge-danger",
    "canceled": "badge badge-danger",
    "failed": "badge badge-danger",
    "closed": "badge badge-neutral",
}


def _extract_schema_rows(schema: Mapping[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Extract initial seeded rows (up to ``_MAX_INITIAL_ROWS`` per collection) when present."""
    rows_by_table: dict[str, list[dict[str, Any]]] = {}
    for raw_table, definition in schema.items():
        table = str(raw_table or "").strip()
        if not table or table.startswith(_INTERNAL_PREFIXES):
            continue
        if isinstance(definition, (list, tuple)):
            rows = [dict(r) for r in definition[:_MAX_INITIAL_ROWS] if isinstance(r, Mapping)]
            if rows:
                rows_by_table[table] = rows
    return rows_by_table


def _format_cell_html(col: str, value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        text = json.dumps(value, ensure_ascii=False)
    else:
        text = str(value)
    if len(text) > 120:
        text = text[:117] + "..."
    esc = html.escape(text)
    if col.lower() in {"status", "state", "priority", "severity", "role"}:
        cls = _STATUS_BADGE_CLASSES.get(text.strip().lower(), "badge badge-neutral")
        return f'<span class="{cls}">{esc}</span>'
    return esc


def _render_page_shell(
    *,
    display_name: str,
    page_title: str,
    nav_links: Sequence[tuple[str, str]],
    main_html: str,
) -> str:
    esc_name = html.escape(display_name)
    esc_title = html.escape(page_title)
    nav_html = "\n        ".join(
        f'<a href="{html.escape(href)}" data-nav="{html.escape(href)}">{html.escape(label)}</a>'
        for href, label in nav_links
    )
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '  <meta charset="utf-8">\n'
        '  <meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"  <title>{esc_title}</title>\n"
        '  <link rel="stylesheet" href="/styles.css">\n'
        "</head>\n"
        "<body>\n"
        '  <div class="shell">\n'
        '    <header class="topbar">\n'
        f'      <a href="/" class="brand">{esc_name}</a>\n'
        '      <nav class="nav" aria-label="Primary navigation">\n'
        f"        {nav_html}\n"
        "      </nav>\n"
        "    </header>\n"
        '    <div id="banner" class="banner hidden" role="alert"></div>\n'
        '    <main id="app" class="main">\n'
        f"{main_html}\n"
        "    </main>\n"
        "  </div>\n"
        '  <script src="/app.js"></script>\n'
        "</body>\n"
        "</html>\n"
    )


def site_handler_template(
    kind: str,
    *,
    tool_name: str | None = None,
    table: str | None = None,
) -> dict[str, Any]:
    """Return a ready-to-register ``write_site_handler`` template for ``upload``, ``login``, or ``download``.

    Each template defines a clean ``def handle(args, db):`` function backed by the world database
    and compatible with ``POST /api/<tool_name>``.
    """
    norm = str(kind or "").strip().lower()
    if norm not in SCAFFOLD_TEMPLATES:
        raise ValueError(
            f"unknown scaffold template {kind!r}; expected one of {SCAFFOLD_TEMPLATES}"
        )
    resolved_tool = str(tool_name or _TEMPLATE_DEFAULT_TOOLS[norm]).strip()
    if not _TOOL_NAME_RE.fullmatch(resolved_tool):
        raise ValueError(f"invalid handler tool name: {resolved_tool!r}")

    if norm == "upload":
        tbl = str(table or "uploads").strip()
        if not _TOOL_NAME_RE.fullmatch(tbl):
            raise ValueError(f"invalid table name: {tbl!r}")
        code = (
            "import base64\n"
            "import uuid\n\n"
            "def handle(args, db):\n"
            "    filename = str(args.get('filename') or '').strip()\n"
            "    content_b64 = str(args.get('content_base64') or '').strip()\n"
            "    content_type = str(args.get('content_type') or 'application/octet-stream').strip()\n"
            "    category = str(args.get('category') or 'general').strip()\n"
            "    if not filename:\n"
            "        raise ToolError('filename is required')\n"
            "    if not content_b64:\n"
            "        raise ToolError('content_base64 is required')\n"
            "    try:\n"
            "        raw = base64.b64decode(content_b64)\n"
            "    except Exception as exc:\n"
            "        raise ToolError(f'invalid base64 payload: {exc}')\n"
            "    upload_id = f'upl_{uuid.uuid4().hex[:8]}'\n"
            f"    db.execute(\n"
            f"        'INSERT INTO {tbl} (id, filename, content_type, category, size, content_base64) '\n"
            "        'VALUES (?, ?, ?, ?, ?, ?)',\n"
            "        (upload_id, filename, content_type, category, len(raw), content_b64),\n"
            "    )\n"
            "    return {\n"
            "        'upload_id': upload_id,\n"
            "        'filename': filename,\n"
            "        'content_type': content_type,\n"
            "        'category': category,\n"
            "        'size': len(raw),\n"
            "    }\n"
        )
        return {
            "name": resolved_tool,
            "description": "Upload a file payload and store it in the world database.",
            "args": ["filename", "content_base64", "content_type", "category"],
            "mutates_state": True,
            "table": tbl,
            "code": code,
        }

    if norm == "login":
        tbl = str(table or "users").strip()
        if not _TOOL_NAME_RE.fullmatch(tbl):
            raise ValueError(f"invalid table name: {tbl!r}")
        code = (
            "import hashlib\n\n"
            "def handle(args, db):\n"
            "    username = str(args.get('username') or '').strip()\n"
            "    password = str(args.get('password') or '')\n"
            "    if not username or not password:\n"
            "        raise ToolError('username and password are required')\n"
            f"    rows = db.query('SELECT * FROM {tbl} WHERE username = ?', (username,))\n"
            "    if not rows:\n"
            "        raise ToolError('Invalid username or password')\n"
            "    user = dict(rows[0])\n"
            "    expected = str(user.get('password') or '')\n"
            "    if expected != password:\n"
            "        raise ToolError('Invalid username or password')\n"
            "    token = hashlib.sha256(f'{username}:{expected}'.encode('utf-8')).hexdigest()[:24]\n"
            "    return {\n"
            "        'authenticated': True,\n"
            "        'username': username,\n"
            "        'role': str(user.get('role') or 'user'),\n"
            "        'session_token': token,\n"
            "    }\n"
        )
        return {
            "name": resolved_tool,
            "description": "Authenticate a user and establish a portal session.",
            "args": ["username", "password"],
            "mutates_state": False,
            "table": tbl,
            "code": code,
        }

    # download
    tbl = str(table or "documents").strip()
    if not _TOOL_NAME_RE.fullmatch(tbl):
        raise ValueError(f"invalid table name: {tbl!r}")
    code = (
        "import base64\n\n"
        "def handle(args, db):\n"
        "    file_id = str(args.get('file_id') or '').strip()\n"
        "    filename = str(args.get('filename') or '').strip()\n"
        "    if not file_id and not filename:\n"
        "        raise ToolError('file_id or filename is required')\n"
        "    if file_id:\n"
        f"        rows = db.query('SELECT * FROM {tbl} WHERE id = ?', (file_id,))\n"
        "    else:\n"
        f"        rows = db.query('SELECT * FROM {tbl} WHERE filename = ?', (filename,))\n"
        "    if not rows:\n"
        "        raise ToolError('File not found')\n"
        "    doc = dict(rows[0])\n"
        "    content_b64 = str(doc.get('content_base64') or '')\n"
        "    if not content_b64 and doc.get('content') is not None:\n"
        "        content_b64 = base64.b64encode(str(doc['content']).encode('utf-8')).decode('ascii')\n"
        "    return {\n"
        "        'file_id': str(doc.get('id') or file_id),\n"
        "        'filename': str(doc.get('filename') or filename or 'download.bin'),\n"
        "        'content_type': str(doc.get('content_type') or 'application/octet-stream'),\n"
        "        'content_base64': content_b64,\n"
        "    }\n"
    )
    return {
        "name": resolved_tool,
        "description": "Fetch a document from the world database for browser file download.",
        "args": ["file_id", "filename"],
        "mutates_state": False,
        "table": tbl,
        "code": code,
    }


def build_upload_page(
    *,
    display_name: str,
    tool_name: str,
    nav_links: Sequence[tuple[str, str]] = (("/", "Overview"), ("/upload", "Upload")),
    accept: str = "",
    extra_fields: Sequence[str] = ("category",),
) -> str:
    """Build a CSP-safe file upload page wired to ``POST /api/<tool_name>``."""
    esc_tool = html.escape(tool_name)
    accept_attr = f' accept="{html.escape(accept)}"' if accept else ""
    extra_inputs = "\n".join(
        f'          <label for="upload-{esc_tool}-{html.escape(field)}">{html.escape(field)}</label>\n'
        f'          <input id="upload-{esc_tool}-{html.escape(field)}" name="{html.escape(field)}" type="text">'
        for field in extra_fields
        if str(field).strip()
    )
    main_html = (
        '      <section class="panel">\n'
        "        <h2>Upload File</h2>\n"
        f'        <form class="upload-form" data-upload-tool="{esc_tool}">\n'
        f'          <label for="upload-file-input">Choose file</label>\n'
        f'          <input id="upload-file-input" name="file" type="file"{accept_attr} required>\n'
        f"{extra_inputs}\n"
        '          <button type="submit">Upload</button>\n'
        "        </form>\n"
        f'        <pre class="tool-output" data-upload-output="{esc_tool}"></pre>\n'
        "      </section>"
    )
    return _render_page_shell(
        display_name=display_name,
        page_title=f"{display_name} — Upload",
        nav_links=nav_links,
        main_html=main_html,
    )


def build_login_page(
    *,
    display_name: str,
    tool_name: str,
    logout_tool: str | None = None,
    nav_links: Sequence[tuple[str, str]] = (("/", "Overview"), ("/login", "Login")),
) -> str:
    """Build a CSP-safe login / session auth page wired to ``POST /api/<tool_name>``."""
    esc_tool = html.escape(tool_name)
    logout_attr = (
        f' data-logout-tool="{html.escape(logout_tool)}"' if logout_tool else ""
    )
    main_html = (
        '      <section class="panel">\n'
        "        <h2>Sign In</h2>\n"
        '        <div id="auth-status" class="auth-status" data-auth-status="signed_out">Signed out</div>\n'
        f'        <form class="login-form" data-login-tool="{esc_tool}">\n'
        '          <label for="login-username">Username</label>\n'
        '          <input id="login-username" name="username" type="text" autocomplete="username" required>\n'
        '          <label for="login-password">Password</label>\n'
        '          <input id="login-password" name="password" type="password" autocomplete="current-password" required>\n'
        '          <button type="submit">Sign In</button>\n'
        "        </form>\n"
        f'        <button type="button" id="logout-button" class="secondary-button hidden"{logout_attr}>Sign Out</button>\n'
        f'        <pre class="tool-output" data-login-output="{esc_tool}"></pre>\n'
        "      </section>"
    )
    return _render_page_shell(
        display_name=display_name,
        page_title=f"{display_name} — Sign In",
        nav_links=nav_links,
        main_html=main_html,
    )


def build_download_page(
    *,
    display_name: str,
    tool_name: str,
    nav_links: Sequence[tuple[str, str]] = (
        ("/", "Overview"),
        ("/download", "Downloads"),
    ),
) -> str:
    """Build a CSP-safe file download page wired to ``POST /api/<tool_name>``."""
    esc_tool = html.escape(tool_name)
    main_html = (
        '      <section class="panel">\n'
        "        <h2>Download File</h2>\n"
        f'        <form class="download-form" data-download-tool="{esc_tool}">\n'
        '          <label for="download-file-id">File ID</label>\n'
        '          <input id="download-file-id" name="file_id" type="text">\n'
        '          <label for="download-filename">Filename</label>\n'
        '          <input id="download-filename" name="filename" type="text">\n'
        '          <button type="submit">Download</button>\n'
        "        </form>\n"
        f'        <pre class="tool-output" data-download-output="{esc_tool}"></pre>\n'
        "      </section>"
    )
    return _render_page_shell(
        display_name=display_name,
        page_title=f"{display_name} — Downloads",
        nav_links=nav_links,
        main_html=main_html,
    )


EMPTY_COLLECTIONS_PLACEHOLDER = "No collections declared."
EMPTY_ACTIONS_PLACEHOLDER = "No actions declared."


def _build_index_html(
    *,
    display_name: str,
    handler_specs: list[tuple[str, list[str], str]],
    collections: dict[str, list[str]],
    initial_rows: Mapping[str, list[dict[str, Any]]] | None = None,
    extra_nav_links: Sequence[tuple[str, str]] = (),
    handler_arg_types: Mapping[str, Mapping[str, str]] | None = None,
) -> str:
    nav_items: list[tuple[str, str]] = [("/", "Overview")]
    for table in collections:
        nav_items.append((f"/{table}", table.replace("_", " ").title()))
    for href, label in extra_nav_links:
        if (href, label) not in nav_items:
            nav_items.append((href, label))

    rows_map = initial_rows or {}
    stat_cards: list[str] = []
    for table in collections:
        row_count = len(rows_map.get(table) or ())
        esc_label = html.escape(table.replace("_", " ").title())
        stat_cards.append(
            f'        <div class="stat-card" data-stat-collection="{html.escape(table)}">\n'
            f'          <div class="stat-label">{esc_label}</div>\n'
            f'          <div class="stat-value">{row_count}</div>\n'
            "        </div>"
        )
    if handler_specs:
        stat_cards.append(
            '        <div class="stat-card">\n'
            '          <div class="stat-label">Available Actions</div>\n'
            f'          <div class="stat-value">{len(handler_specs)}</div>\n'
            "        </div>"
        )
    stats_block = (
        '      <section class="stats-grid" aria-label="Workspace summary">\n'
        + "\n".join(stat_cards)
        + "\n      </section>\n"
        if stat_cards
        else ""
    )

    collection_sections: list[str] = []
    for table, cols in collections.items():
        esc_table = html.escape(table)
        esc_title = html.escape(table.replace("_", " ").title())
        display_cols = cols or ["value"]
        headers = "".join(f"<th>{html.escape(col)}</th>" for col in display_cols)
        seeded = rows_map.get(table) or []
        rendered_rows: list[str] = []
        for row in seeded:
            cells = "".join(
                f"<td>{_format_cell_html(col, row.get(col))}</td>"
                for col in display_cols
            )
            rendered_rows.append(f"            <tr>{cells}</tr>")
        tbody_html = "\n".join(rendered_rows)
        collection_sections.append(
            f'      <section class="panel collection-panel" data-collection="{esc_table}">\n'
            '        <div class="panel-header">\n'
            f'          <h2>{esc_title} <span class="count-pill">{len(seeded)}</span></h2>\n'
            f'          <input type="search" class="table-filter" data-filter-table="{esc_table}" '
            f'placeholder="Filter {esc_title.lower()}..." aria-label="Filter {esc_title}">\n'
            "        </div>\n"
            '        <div class="table-wrap">\n'
            '          <table class="data-table">\n'
            f"            <thead><tr>{headers}</tr></thead>\n"
            f'            <tbody data-collection-body="{esc_table}">\n{tbody_html}\n            </tbody>\n'
            "          </table>\n"
            "        </div>\n"
            "      </section>"
        )

    form_sections: list[str] = []
    for tool_name, args, description in handler_specs:
        esc_tool = html.escape(tool_name)
        esc_label = html.escape(tool_name.replace("_", " ").title())
        desc_html = (
            f'        <p class="muted">{html.escape(description)}</p>\n' if description else ""
        )
        inputs = []
        arg_types = (handler_arg_types or {}).get(tool_name, {})
        for arg in args:
            esc_arg = html.escape(arg)
            input_id = f"tool-{esc_tool}-{esc_arg}"
            arg_schema_type = arg_types.get(arg)
            if arg_schema_type == "integer":
                type_attr = 'type="number" step="1"'
            elif arg_schema_type == "number":
                type_attr = 'type="number" step="any"'
            else:
                type_attr = 'type="text"'
            inputs.append(
                f'          <label for="{input_id}">{esc_arg}</label>\n'
                f'          <input id="{input_id}" name="{esc_arg}" {type_attr}>'
            )
        inputs_html = "\n".join(inputs)
        form_sections.append(
            f'      <section class="panel action-panel">\n'
            f"        <h3>{esc_label}</h3>\n"
            f"{desc_html}"
            f'        <form class="tool-form" data-tool="{esc_tool}">\n'
            f"{inputs_html}\n"
            f'          <button type="submit">Run {esc_tool}</button>\n'
            "        </form>\n"
            f'        <pre class="tool-output" data-tool-output="{esc_tool}"></pre>\n'
            "      </section>"
        )

    collections_block = (
        "\n".join(collection_sections)
        or f'      <p class="muted">{EMPTY_COLLECTIONS_PLACEHOLDER}</p>'
    )
    forms_block = (
        '      <div class="actions-grid">\n'
        + "\n".join(form_sections)
        + "\n      </div>"
        if form_sections
        else f'      <p class="muted">{EMPTY_ACTIONS_PLACEHOLDER}</p>'
    )

    main_html = (
        f"{stats_block}"
        '      <div class="collections">\n'
        f"{collections_block}\n"
        "      </div>\n"
        '      <div class="actions">\n'
        f"{forms_block}\n"
        "      </div>"
    )
    return _render_page_shell(
        display_name=display_name,
        page_title=display_name,
        nav_links=nav_items,
        main_html=main_html,
    )


def _build_app_js(
    *,
    handler_names: list[str],
    collections: dict[str, list[str]],
) -> str:
    endpoints = {tool: f"/api/{tool}" for tool in handler_names}
    endpoints_json = json.dumps(endpoints, indent=2, sort_keys=True)
    collections_json = json.dumps(list(collections), sort_keys=True)
    header_json = json.dumps(SITE_KEY_HEADER)
    return (
        "(function () {\n"
        '  "use strict";\n\n'
        f"  const SITE_KEY_HEADER = {header_json};\n"
        f"  const TOOL_ENDPOINTS = {endpoints_json};\n"
        f"  const COLLECTIONS = {collections_json};\n"
        '  const SESSION_STORAGE_KEY = "alk_portal_session";\n\n'
        "  function readSiteKey() {\n"
        "    const meta = document.querySelector('meta[name=\"alk-site-key\"]');\n"
        '    return meta ? (meta.getAttribute("content") || "") : "";\n'
        "  }\n\n"
        "  function readSession() {\n"
        "    try {\n"
        "      const raw = window.sessionStorage.getItem(SESSION_STORAGE_KEY);\n"
        "      return raw ? JSON.parse(raw) : null;\n"
        "    } catch (_err) {\n"
        "      return null;\n"
        "    }\n"
        "  }\n\n"
        "  function writeSession(session) {\n"
        "    try {\n"
        "      if (!session) {\n"
        "        window.sessionStorage.removeItem(SESSION_STORAGE_KEY);\n"
        "      } else {\n"
        "        window.sessionStorage.setItem(SESSION_STORAGE_KEY, JSON.stringify(session));\n"
        "      }\n"
        "    } catch (_err) {\n"
        "      // ignore storage failures in restricted contexts\n"
        "    }\n"
        "  }\n\n"
        "  function showBanner(message, kind) {\n"
        '    const banner = document.getElementById("banner");\n'
        "    if (!banner) return;\n"
        "    if (!message) {\n"
        '      banner.className = "banner hidden";\n'
        '      banner.textContent = "";\n'
        "      return;\n"
        "    }\n"
        '    banner.className = "banner " + (kind || "error");\n'
        "    banner.textContent = String(message);\n"
        "  }\n\n"
        "  async function invokeTool(toolName, payload) {\n"
        "    const endpoint = TOOL_ENDPOINTS[toolName];\n"
        "    if (!endpoint) {\n"
        '      throw new Error("Unknown tool: " + toolName);\n'
        "    }\n"
        '    const headers = { "Content-Type": "application/json" };\n'
        "    const siteKey = readSiteKey();\n"
        "    if (siteKey) {\n"
        "      headers[SITE_KEY_HEADER] = siteKey;\n"
        "    }\n"
        "    const session = readSession();\n"
        "    if (session && session.session_token) {\n"
        '      headers["X-Portal-Session"] = String(session.session_token);\n'
        "    }\n"
        "    const response = await fetch(endpoint, {\n"
        '      method: "POST",\n'
        "      headers: headers,\n"
        "      body: JSON.stringify(payload || {}),\n"
        "    });\n"
        "    let data = null;\n"
        "    try {\n"
        "      data = await response.json();\n"
        "    } catch (_err) {\n"
        "      data = null;\n"
        "    }\n"
        "    if (!response.ok || !data || data.ok !== true) {\n"
        '      throw new Error((data && data.error) || "Request failed");\n'
        "    }\n"
        "    return data.result;\n"
        "  }\n\n"
        "  function renderRows(tableName, rows) {\n"
        "    const tbody = document.querySelector('[data-collection-body=\"' + tableName + '\"]');\n"
        "    if (!tbody || !Array.isArray(rows)) return;\n"
        '    tbody.textContent = "";\n'
        "    for (const row of rows) {\n"
        '      const tr = document.createElement("tr");\n'
        '      const values = row && typeof row === "object" ? Object.values(row) : [row];\n'
        "      for (const value of values) {\n"
        '        const td = document.createElement("td");\n'
        '        td.textContent = value === null || value === undefined ? "" : String(value);\n'
        "        tr.appendChild(td);\n"
        "      }\n"
        "      tbody.appendChild(tr);\n"
        "    }\n"
        "  }\n\n"
        "  function fileToBase64(file) {\n"
        "    return new Promise(function (resolve, reject) {\n"
        "      const reader = new FileReader();\n"
        "      reader.onload = function () {\n"
        '        const text = String(reader.result || "");\n'
        '        const comma = text.indexOf(",");\n'
        "        resolve(comma >= 0 ? text.slice(comma + 1) : text);\n"
        "      };\n"
        "      reader.onerror = function () {\n"
        '        reject(new Error("Could not read file"));\n'
        "      };\n"
        "      reader.readAsDataURL(file);\n"
        "    });\n"
        "  }\n\n"
        "  function triggerBlobDownload(filename, contentType, contentBase64, plainText) {\n"
        "    let bytes;\n"
        "    if (contentBase64) {\n"
        "      const binary = window.atob(String(contentBase64));\n"
        "      bytes = new Uint8Array(binary.length);\n"
        "      for (let i = 0; i < binary.length; i += 1) {\n"
        "        bytes[i] = binary.charCodeAt(i);\n"
        "      }\n"
        "    } else {\n"
        '      bytes = new TextEncoder().encode(String(plainText || ""));\n'
        "    }\n"
        '    const blob = new Blob([bytes], { type: contentType || "application/octet-stream" });\n'
        "    const objectUrl = URL.createObjectURL(blob);\n"
        '    const anchor = document.createElement("a");\n'
        "    anchor.href = objectUrl;\n"
        '    anchor.download = filename || "download.bin";\n'
        "    document.body.appendChild(anchor);\n"
        "    anchor.click();\n"
        "    anchor.remove();\n"
        "    window.setTimeout(function () {\n"
        "      URL.revokeObjectURL(objectUrl);\n"
        "    }, 1000);\n"
        "  }\n\n"
        "  function wireForms() {\n"
        '    const forms = document.querySelectorAll("form.tool-form");\n'
        "    for (const form of forms) {\n"
        '      form.addEventListener("submit", async function (event) {\n'
        "        event.preventDefault();\n"
        '        const toolName = form.getAttribute("data-tool") || "";\n'
        "        const payload = {};\n"
        "        const formData = new FormData(form);\n"
        "        for (const [key, value] of formData.entries()) {\n"
        '          if (String(value) !== "") {\n'
        "            payload[key] = value;\n"
        "          }\n"
        "        }\n"
        "        const output = document.querySelector('[data-tool-output=\"' + toolName + '\"]');\n"
        "        try {\n"
        "          const result = await invokeTool(toolName, payload);\n"
        '          showBanner("", "");\n'
        "          if (output) {\n"
        "            output.textContent = JSON.stringify(result, null, 2);\n"
        "          }\n"
        '          if (result && typeof result === "object") {\n'
        "            for (const table of COLLECTIONS) {\n"
        "              if (Array.isArray(result[table])) {\n"
        "                renderRows(table, result[table]);\n"
        "              }\n"
        "            }\n"
        "          }\n"
        "        } catch (err) {\n"
        '          const msg = err && err.message ? err.message : "Request failed";\n'
        '          showBanner(msg, "error");\n'
        "          if (output) {\n"
        "            output.textContent = msg;\n"
        "          }\n"
        "        }\n"
        "      });\n"
        "    }\n"
        "  }\n\n"
        "  function wireUploadForms() {\n"
        '    const forms = document.querySelectorAll("form.upload-form");\n'
        "    for (const form of forms) {\n"
        '      form.addEventListener("submit", async function (event) {\n'
        "        event.preventDefault();\n"
        '        const toolName = form.getAttribute("data-upload-tool") || "";\n'
        "        const fileInput = form.querySelector('input[type=\"file\"]');\n"
        "        const file = fileInput && fileInput.files ? fileInput.files[0] : null;\n"
        "        const output = document.querySelector('[data-upload-output=\"' + toolName + '\"]');\n"
        "        if (!file) {\n"
        '          showBanner("Select a file to upload.", "error");\n'
        "          return;\n"
        "        }\n"
        "        try {\n"
        "          const contentBase64 = await fileToBase64(file);\n"
        "          const payload = {\n"
        "            filename: file.name,\n"
        '            content_type: file.type || "application/octet-stream",\n'
        "            content_base64: contentBase64,\n"
        "          };\n"
        "          const formData = new FormData(form);\n"
        "          for (const [key, value] of formData.entries()) {\n"
        '            if (key !== "file" && String(value) !== "") {\n'
        "              payload[key] = value;\n"
        "            }\n"
        "          }\n"
        "          const result = await invokeTool(toolName, payload);\n"
        '          showBanner("Uploaded " + file.name, "success");\n'
        "          if (output) {\n"
        "            output.textContent = JSON.stringify(result, null, 2);\n"
        "          }\n"
        "        } catch (err) {\n"
        '          const msg = err && err.message ? err.message : "Upload failed";\n'
        '          showBanner(msg, "error");\n'
        "          if (output) {\n"
        "            output.textContent = msg;\n"
        "          }\n"
        "        }\n"
        "      });\n"
        "    }\n"
        "  }\n\n"
        "  function renderAuthStatus() {\n"
        '    const badge = document.getElementById("auth-status");\n'
        '    const logoutBtn = document.getElementById("logout-button");\n'
        "    const session = readSession();\n"
        "    if (badge) {\n"
        "      if (session && session.authenticated) {\n"
        '        badge.setAttribute("data-auth-status", "signed_in");\n'
        '        badge.textContent = "Signed in as " + String(session.username || "user");\n'
        "      } else {\n"
        '        badge.setAttribute("data-auth-status", "signed_out");\n'
        '        badge.textContent = "Signed out";\n'
        "      }\n"
        "    }\n"
        "    if (logoutBtn) {\n"
        "      if (session && session.authenticated) {\n"
        '        logoutBtn.classList.remove("hidden");\n'
        "      } else {\n"
        '        logoutBtn.classList.add("hidden");\n'
        "      }\n"
        "    }\n"
        "  }\n\n"
        "  function wireLoginForms() {\n"
        "    renderAuthStatus();\n"
        '    const forms = document.querySelectorAll("form.login-form");\n'
        "    for (const form of forms) {\n"
        '      form.addEventListener("submit", async function (event) {\n'
        "        event.preventDefault();\n"
        '        const toolName = form.getAttribute("data-login-tool") || "";\n'
        "        const payload = {};\n"
        "        const formData = new FormData(form);\n"
        "        for (const [key, value] of formData.entries()) {\n"
        "          payload[key] = String(value);\n"
        "        }\n"
        "        const output = document.querySelector('[data-login-output=\"' + toolName + '\"]');\n"
        "        try {\n"
        "          const result = await invokeTool(toolName, payload);\n"
        "          writeSession(result);\n"
        "          renderAuthStatus();\n"
        '          showBanner("Signed in", "success");\n'
        "          if (output) {\n"
        "            output.textContent = JSON.stringify(result, null, 2);\n"
        "          }\n"
        "        } catch (err) {\n"
        '          const msg = err && err.message ? err.message : "Sign in failed";\n'
        '          showBanner(msg, "error");\n'
        "          if (output) {\n"
        "            output.textContent = msg;\n"
        "          }\n"
        "        }\n"
        "      });\n"
        "    }\n"
        '    const logoutBtn = document.getElementById("logout-button");\n'
        "    if (logoutBtn) {\n"
        '      logoutBtn.addEventListener("click", async function () {\n'
        '        const logoutTool = logoutBtn.getAttribute("data-logout-tool") || "";\n'
        "        if (logoutTool && TOOL_ENDPOINTS[logoutTool]) {\n"
        "          try {\n"
        "            await invokeTool(logoutTool, {});\n"
        "          } catch (_err) {\n"
        "            // clear local session regardless\n"
        "          }\n"
        "        }\n"
        "        writeSession(null);\n"
        "        renderAuthStatus();\n"
        '        showBanner("Signed out", "success");\n'
        "      });\n"
        "    }\n"
        "  }\n\n"
        "  function wireDownloadForms() {\n"
        '    const forms = document.querySelectorAll("form.download-form");\n'
        "    for (const form of forms) {\n"
        '      form.addEventListener("submit", async function (event) {\n'
        "        event.preventDefault();\n"
        '        const toolName = form.getAttribute("data-download-tool") || "";\n'
        "        const payload = {};\n"
        "        const formData = new FormData(form);\n"
        "        for (const [key, value] of formData.entries()) {\n"
        '          if (String(value) !== "") {\n'
        "            payload[key] = value;\n"
        "          }\n"
        "        }\n"
        "        const output = document.querySelector('[data-download-output=\"' + toolName + '\"]');\n"
        "        try {\n"
        "          const result = await invokeTool(toolName, payload);\n"
        '          if (result && typeof result === "object") {\n'
        "            triggerBlobDownload(\n"
        "              result.filename,\n"
        "              result.content_type,\n"
        "              result.content_base64,\n"
        "              result.content\n"
        "            );\n"
        "          }\n"
        '          showBanner("Download started", "success");\n'
        "          if (output) {\n"
        "            output.textContent = JSON.stringify(result, null, 2);\n"
        "          }\n"
        "        } catch (err) {\n"
        '          const msg = err && err.message ? err.message : "Download failed";\n'
        '          showBanner(msg, "error");\n'
        "          if (output) {\n"
        "            output.textContent = msg;\n"
        "          }\n"
        "        }\n"
        "      });\n"
        "    }\n"
        "  }\n\n"
        "  function wireTableFilters() {\n"
        '    const inputs = document.querySelectorAll("input.table-filter");\n'
        "    for (const input of inputs) {\n"
        '      input.addEventListener("input", function () {\n'
        '        const tableName = input.getAttribute("data-filter-table") || "";\n'
        '        const q = String(input.value || "").trim().toLowerCase();\n'
        '        const tbody = document.querySelector(\'[data-collection-body="\' + tableName + \'"]\');\n'
        "        if (!tbody) return;\n"
        '        for (const tr of tbody.querySelectorAll("tr")) {\n'
        '          const match = !q || (tr.textContent || "").toLowerCase().indexOf(q) !== -1;\n'
        '          tr.classList.toggle("hidden", !match);\n'
        "        }\n"
        "      });\n"
        "    }\n"
        "  }\n\n"
        "  function applyCollectionRoute() {\n"
        '    const path = (window.location.pathname || "/").replace(/\\/+$/, "") || "/";\n'
        '    const activeCollection = path.startsWith("/") ? path.slice(1) : "";\n'
        "    const isKnown = COLLECTIONS.indexOf(activeCollection) !== -1;\n"
        '    for (const panel of document.querySelectorAll(".collection-panel")) {\n'
        '      const col = panel.getAttribute("data-collection") || "";\n'
        '      panel.classList.toggle("hidden", isKnown && col !== activeCollection);\n'
        "    }\n"
        '    for (const link of document.querySelectorAll(".nav a[data-nav]")) {\n'
        '      const href = link.getAttribute("data-nav") || "";\n'
        '      link.classList.toggle("active", href === path || (path === "/" && href === "/"));\n'
        "    }\n"
        "  }\n\n"
        '  document.addEventListener("DOMContentLoaded", function () {\n'
        "    wireForms();\n"
        "    wireUploadForms();\n"
        "    wireLoginForms();\n"
        "    wireDownloadForms();\n"
        "    wireTableFilters();\n"
        "    applyCollectionRoute();\n"
        "  });\n"
        "})();\n"
    )


_STYLES_CSS = """* { box-sizing: border-box; }
body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; margin: 0; background: #f1f5f9; color: #0f172a; line-height: 1.5; }
.shell { max-width: 1200px; margin: 0 auto; padding: 0 20px 32px; }
.topbar { display: flex; justify-content: space-between; align-items: center; padding: 14px 20px; margin: 0 -20px 20px; background: #0f172a; color: #f8fafc; box-shadow: 0 1px 3px rgba(15, 23, 42, 0.16); }
.brand { font-weight: 700; font-size: 1.05rem; letter-spacing: -0.01em; text-decoration: none; color: #ffffff; }
.nav { display: flex; gap: 6px; flex-wrap: wrap; }
.nav a { padding: 6px 12px; border-radius: 6px; text-decoration: none; color: #cbd5e1; font-size: 0.875rem; font-weight: 500; }
.nav a:hover, .nav a.active { background: #1e293b; color: #ffffff; }
.stats-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); gap: 12px; margin-bottom: 16px; }
.stat-card { background: #ffffff; border: 1px solid #e2e8f0; border-radius: 8px; padding: 14px 16px; box-shadow: 0 1px 2px rgba(15, 23, 42, 0.04); }
.stat-label { font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.04em; color: #64748b; font-weight: 600; }
.stat-value { font-size: 1.5rem; font-weight: 700; color: #0f172a; margin-top: 4px; }
.panel { background: #ffffff; border: 1px solid #e2e8f0; border-radius: 8px; padding: 18px 20px; margin-top: 16px; box-shadow: 0 1px 2px rgba(15, 23, 42, 0.04); }
.panel-header { display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; margin-bottom: 12px; }
.panel-header h2 { margin: 0; font-size: 1.05rem; display: flex; align-items: center; gap: 8px; }
.count-pill { font-size: 0.75rem; font-weight: 600; padding: 2px 8px; border-radius: 999px; background: #e2e8f0; color: #334155; }
.table-filter { padding: 6px 10px; border: 1px solid #cbd5e1; border-radius: 6px; font-size: 0.85rem; min-width: 220px; }
.table-wrap { overflow-x: auto; }
.actions-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 16px; }
.action-panel { margin-top: 0; }
.action-panel h3 { margin: 0 0 6px; font-size: 0.98rem; color: #0f172a; }
.tool-form, .upload-form, .login-form, .download-form { display: grid; gap: 8px; }
.tool-form label, .upload-form label, .login-form label, .download-form label { font-size: 0.82rem; font-weight: 600; color: #334155; }
.tool-form input, .upload-form input, .login-form input, .download-form input { padding: 7px 10px; border: 1px solid #cbd5e1; border-radius: 6px; font-size: 0.88rem; }
.tool-form button, .upload-form button, .login-form button, .download-form button { padding: 8px 14px; background: #2563eb; color: #ffffff; border: 0; border-radius: 6px; cursor: pointer; font-weight: 600; font-size: 0.88rem; margin-top: 4px; }
.tool-form button:hover, .upload-form button:hover, .login-form button:hover, .download-form button:hover { background: #1d4ed8; }
.secondary-button { margin-top: 8px; padding: 8px 12px; background: #475569; color: #ffffff; border: 0; border-radius: 6px; cursor: pointer; }
.auth-status { padding: 8px 12px; border-radius: 6px; background: #f1f5f9; margin-bottom: 12px; font-weight: 600; }
.data-table { width: 100%; border-collapse: collapse; font-size: 0.86rem; }
.data-table th { text-align: left; padding: 8px 10px; border-bottom: 2px solid #e2e8f0; background: #f8fafc; color: #475569; font-weight: 600; white-space: nowrap; }
.data-table td { text-align: left; padding: 8px 10px; border-bottom: 1px solid #f1f5f9; color: #1e293b; max-width: 320px; overflow: hidden; text-overflow: ellipsis; }
.data-table tbody tr:hover { background: #f8fafc; }
.badge { display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 0.75rem; font-weight: 600; text-transform: capitalize; }
.badge-success { background: #dcfce7; color: #166534; }
.badge-warning { background: #fef3c7; color: #92400e; }
.badge-danger { background: #fee2e2; color: #991b1b; }
.badge-info { background: #dbeafe; color: #1e40af; }
.badge-neutral { background: #e2e8f0; color: #334155; }
.tool-output { background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 6px; padding: 8px 10px; font-size: 0.78rem; overflow-x: auto; max-height: 220px; margin: 10px 0 0; }
.tool-output:empty { display: none; }
.banner { padding: 10px 14px; border-radius: 6px; margin-bottom: 12px; background: #fee2e2; color: #991b1b; font-weight: 500; }
.banner.success { background: #dcfce7; color: #166534; }
.hidden { display: none; }
.muted { color: #64748b; font-size: 0.86rem; }
"""


def _normalize_templates(
    templates: Sequence[str] | Mapping[str, Mapping[str, Any]] | None,
    known_handlers: set[str],
) -> list[tuple[str, dict[str, Any]]]:
    if not templates:
        return []
    entries: list[tuple[str, dict[str, Any]]] = []
    if isinstance(templates, Mapping):
        raw_items = list(templates.items())
    else:
        raw_items = [(kind, {}) for kind in templates]
    seen: set[str] = set()
    for raw_kind, raw_cfg in raw_items:
        kind = str(raw_kind or "").strip().lower()
        if kind not in SCAFFOLD_TEMPLATES:
            raise ValueError(
                f"unknown scaffold template {raw_kind!r}; expected one of {SCAFFOLD_TEMPLATES}"
            )
        if kind in seen:
            continue
        seen.add(kind)
        cfg = dict(raw_cfg) if isinstance(raw_cfg, Mapping) else {}
        tool = str(cfg.get("tool") or _TEMPLATE_DEFAULT_TOOLS[kind]).strip()
        if tool not in known_handlers:
            raise ValueError(
                f"scaffold template {kind!r} references undeclared handler {tool!r}; "
                "register it via write_site_handler or pass an existing handler name"
            )
        logout_tool = cfg.get("logout_tool")
        if logout_tool is not None:
            logout_tool = str(logout_tool).strip()
            if logout_tool and logout_tool not in known_handlers:
                raise ValueError(
                    f"scaffold template 'login' references undeclared logout handler {logout_tool!r}"
                )
        cfg["tool"] = tool
        if logout_tool is not None:
            cfg["logout_tool"] = logout_tool or None
        entries.append((kind, cfg))
    return entries


def scaffold_site(
    handlers: Mapping[str, Any],
    schema: Mapping[str, Any],
    *,
    host: str,
    name: str,
    templates: Sequence[str] | Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, str]:
    """Deterministically scaffold CSP-safe starting files for a simulated site.

    Returns ``{"index.html": ..., "app.js": ..., "styles.css": ..., "site.json": ...}`` plus any
    requested template pages (``upload.html``, ``login.html``, ``download.html``).
    Every ``/api/<tool>`` endpoint referenced in ``app.js`` corresponds to an entry in ``handlers``.
    """
    normalized_host = validate_site_host(host)
    display_name = str(name or "").strip()
    if not display_name:
        raise ValueError("site name must be non-empty")

    handler_specs: list[tuple[str, list[str], str]] = []
    handler_arg_types: dict[str, dict[str, str]] = {}
    for raw_name in sorted(handlers):
        tool_name = str(raw_name or "").strip()
        if not _TOOL_NAME_RE.fullmatch(tool_name):
            raise ValueError(f"invalid handler tool name: {raw_name!r}")
        args, desc = _extract_handler_info(tool_name, handlers[raw_name])
        handler_specs.append((tool_name, args, desc))
        arg_types = _extract_handler_arg_types(handlers[raw_name])
        if arg_types:
            handler_arg_types[tool_name] = arg_types

    known_handlers = {tool_name for tool_name, _, _ in handler_specs}
    resolved_templates = _normalize_templates(templates, known_handlers)

    collections = _extract_schema_columns(schema)
    initial_rows = _extract_schema_rows(schema)
    pages = ["/"] + [f"/{table}" for table in collections]
    extra_nav_links: list[tuple[str, str]] = []
    for kind, _cfg in resolved_templates:
        route, _filename, label = _TEMPLATE_ROUTES[kind]
        if route not in pages:
            pages.append(route)
        extra_nav_links.append((route, label))

    nav_items: list[tuple[str, str]] = [("/", "Overview")]
    for table in collections:
        nav_items.append((f"/{table}", table.replace("_", " ").title()))
    for href, label in extra_nav_links:
        if (href, label) not in nav_items:
            nav_items.append((href, label))

    manifest = {
        "host": normalized_host,
        "name": display_name,
        "kind": "Simulated app",
        "version": "1.0",
        "pages": pages,
        "seed_label": f"{len(collections)} collection(s)",
        "reset_method": "Snapshot of the seed",
        "changes": "",
    }
    files: dict[str, str] = {
        "index.html": _build_index_html(
            display_name=display_name,
            handler_specs=handler_specs,
            collections=collections,
            initial_rows=initial_rows,
            extra_nav_links=extra_nav_links,
            handler_arg_types=handler_arg_types,
        ),
        "app.js": _build_app_js(
            handler_names=[tool_name for tool_name, _, _ in handler_specs],
            collections=collections,
        ),
        "styles.css": _STYLES_CSS,
        "site.json": json.dumps(manifest, indent=2, sort_keys=True) + "\n",
    }
    for kind, cfg in resolved_templates:
        _, filename, _ = _TEMPLATE_ROUTES[kind]
        if kind == "upload":
            files[filename] = build_upload_page(
                display_name=display_name,
                tool_name=cfg["tool"],
                nav_links=nav_items,
                accept=str(cfg.get("accept") or ""),
                extra_fields=cfg.get("extra_fields", ("category",)),
            )
        elif kind == "login":
            files[filename] = build_login_page(
                display_name=display_name,
                tool_name=cfg["tool"],
                logout_tool=cfg.get("logout_tool"),
                nav_links=nav_items,
            )
        elif kind == "download":
            files[filename] = build_download_page(
                display_name=display_name,
                tool_name=cfg["tool"],
                nav_links=nav_items,
            )
    return files
