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
from collections.abc import Mapping
from typing import Any

from .releases import SITE_KEY_HEADER, validate_site_host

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


def _build_index_html(
    *,
    display_name: str,
    handler_specs: list[tuple[str, list[str], str]],
    collections: dict[str, list[str]],
) -> str:
    esc_name = html.escape(display_name)
    nav_links = ['<a href="/" data-nav="/">Overview</a>']
    for table in collections:
        esc_table = html.escape(table)
        route = f"/{table}"
        nav_links.append(
            f'<a href="{html.escape(route)}" data-nav="{html.escape(route)}">{esc_table}</a>'
        )
    nav_html = "\n        ".join(nav_links)

    collection_sections: list[str] = []
    for table, cols in collections.items():
        esc_table = html.escape(table)
        headers = "".join(f"<th>{html.escape(col)}</th>" for col in (cols or ["value"]))
        collection_sections.append(
            f'      <section class="panel" data-collection="{esc_table}">\n'
            f"        <h2>{esc_table}</h2>\n"
            f'        <table class="data-table">\n'
            f"          <thead><tr>{headers}</tr></thead>\n"
            f'          <tbody data-collection-body="{esc_table}"></tbody>\n'
            f"        </table>\n"
            f"      </section>"
        )

    form_sections: list[str] = []
    for tool_name, args, description in handler_specs:
        esc_tool = html.escape(tool_name)
        desc_html = (
            f'<p class="muted">{html.escape(description)}</p>\n' if description else ""
        )
        inputs = []
        for arg in args:
            esc_arg = html.escape(arg)
            input_id = f"tool-{esc_tool}-{esc_arg}"
            inputs.append(
                f'          <label for="{input_id}">{esc_arg}</label>\n'
                f'          <input id="{input_id}" name="{esc_arg}" type="text">'
            )
        inputs_html = "\n".join(inputs)
        form_sections.append(
            f'      <section class="panel">\n'
            f"        <h3>{esc_tool}</h3>\n"
            f"        {desc_html}"
            f'        <form class="tool-form" data-tool="{esc_tool}">\n'
            f"{inputs_html}\n"
            f'          <button type="submit">Run {esc_tool}</button>\n'
            f"        </form>\n"
            f'        <pre class="tool-output" data-tool-output="{esc_tool}"></pre>\n'
            f"      </section>"
        )

    collections_block = (
        "\n".join(collection_sections)
        or '      <p class="muted">No collections declared.</p>'
    )
    forms_block = (
        "\n".join(form_sections) or '      <p class="muted">No actions declared.</p>'
    )

    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '  <meta charset="utf-8">\n'
        '  <meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"  <title>{esc_name}</title>\n"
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
        '      <div class="collections">\n'
        f"{collections_block}\n"
        "      </div>\n"
        '      <div class="actions">\n'
        f"{forms_block}\n"
        "      </div>\n"
        "    </main>\n"
        "  </div>\n"
        '  <script src="/app.js"></script>\n'
        "</body>\n"
        "</html>\n"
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
        f"  const COLLECTIONS = {collections_json};\n\n"
        "  function readSiteKey() {\n"
        "    const meta = document.querySelector('meta[name=\"alk-site-key\"]');\n"
        '    return meta ? (meta.getAttribute("content") || "") : "";\n'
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
        '  document.addEventListener("DOMContentLoaded", wireForms);\n'
        "})();\n"
    )


_STYLES_CSS = """body { font-family: system-ui, sans-serif; margin: 0; background: #f8fafc; color: #0f172a; }
.shell { max-width: 1120px; margin: 0 auto; padding: 16px; }
.topbar { display: flex; justify-content: space-between; align-items: center; padding: 12px 0; border-bottom: 1px solid #cbd5e1; }
.brand { font-weight: 700; text-decoration: none; color: inherit; }
.nav a { margin-left: 12px; text-decoration: none; color: #2563eb; }
.panel { background: #ffffff; border: 1px solid #e2e8f0; border-radius: 6px; padding: 16px; margin-top: 16px; }
.tool-form { display: grid; gap: 8px; max-width: 480px; }
.tool-form input { padding: 6px 8px; border: 1px solid #cbd5e1; border-radius: 4px; }
.tool-form button { padding: 8px 12px; background: #2563eb; color: #fff; border: 0; border-radius: 4px; cursor: pointer; }
.data-table { width: 100%; border-collapse: collapse; }
.data-table th, .data-table td { text-align: left; padding: 6px 8px; border-bottom: 1px solid #e2e8f0; }
.banner { padding: 10px 12px; border-radius: 4px; margin-top: 12px; background: #fee2e2; color: #991b1b; }
.hidden { display: none; }
.muted { color: #64748b; }
"""


def scaffold_site(
    handlers: Mapping[str, Any],
    schema: Mapping[str, Any],
    *,
    host: str,
    name: str,
) -> dict[str, str]:
    """Deterministically scaffold CSP-safe starting files for a simulated site.

    Returns ``{"index.html": ..., "app.js": ..., "styles.css": ..., "site.json": ...}``.
    Every ``/api/<tool>`` endpoint referenced in ``app.js`` corresponds to an entry in ``handlers``.
    """
    normalized_host = validate_site_host(host)
    display_name = str(name or "").strip()
    if not display_name:
        raise ValueError("site name must be non-empty")

    handler_specs: list[tuple[str, list[str], str]] = []
    for raw_name in sorted(handlers):
        tool_name = str(raw_name or "").strip()
        if not _TOOL_NAME_RE.fullmatch(tool_name):
            raise ValueError(f"invalid handler tool name: {raw_name!r}")
        args, desc = _extract_handler_info(tool_name, handlers[raw_name])
        handler_specs.append((tool_name, args, desc))

    collections = _extract_schema_columns(schema)
    pages = ["/"] + [f"/{table}" for table in collections]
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
    return {
        "index.html": _build_index_html(
            display_name=display_name,
            handler_specs=handler_specs,
            collections=collections,
        ),
        "app.js": _build_app_js(
            handler_names=[tool_name for tool_name, _, _ in handler_specs],
            collections=collections,
        ),
        "styles.css": _STYLES_CSS,
        "site.json": json.dumps(manifest, indent=2, sort_keys=True) + "\n",
    }
