"""In-process tools for native Node/TypeScript/JavaScript/Bun runtimes certify from JS/TS source evidence.

Unlike Python runtimes, Node/Bun runtimes never compile Python tool handlers or bind Python tracers, so
certified JS/TS tools are always ``RUNTIME_ONLY`` (and stay blocked for external RL drivers). Every tool
still requires positive source evidence inside the submitted JS/TS source: a column-0 callable declaration
outside comments AND the tool name referenced outside comments in the same module.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from fi.alk.harness.contract import AgentContract
from fi.alk.harness.tool_certification import (
    ToolAvailability,
    ToolProbeMode,
    certify_tool_inventory,
    drivable_tools,
)


def _contract(
    tools: list[str] | str,
    *,
    language: str = "node",
    command: list[str] | None = None,
    workdir: str = "",
    source_subfolder: str = "",
    module: str = "agent.tools",
    callable_: str = "createHermasTools",
    mode: str = "unreachable",
) -> AgentContract:
    names = [tools] if isinstance(tools, str) else list(tools)
    runtime: dict[str, object] = {"language": language}
    if command is not None:
        runtime["command"] = command
    if workdir:
        runtime["workdir"] = workdir
    if source_subfolder:
        runtime["source_subfolder"] = source_subfolder
    return AgentContract.model_validate(
        {
            "agent": "mindgenius",
            "real_use_cases": ["mindmap authoring"],
            "runtime": runtime,
            "tools": [{"name": name, "args": ["topic"]} for name in names],
            "tool_entrypoints": [
                {
                    "tool": name,
                    "mode": mode,
                    "module": module,
                    "callable": callable_,
                    "notes": "Closure tools created inside JS/TS factory",
                }
                for name in names
            ],
        }
    )


def _write(source: Path, relative: str, content: str) -> Path:
    path = source / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def test_mindgenius_monorepo_closure_tools_certify_as_runtime_only_and_stay_rl_blocked(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    _write(
        source,
        "apps/server/src/agent/tools.ts",
        """import { tool } from "ai";

export function createHermasTools(ctx: any) {
  return {
    mindmap_generate: tool({ description: "Generate mindmap" }),
    node_expand: tool({ description: "Expand node" }),
    mindmap_edit: tool({ description: "Edit mindmap" }),
    rag_query: tool({ description: "Query uploaded docs" }),
  };
}
""",
    )
    tools = ["mindmap_generate", "node_expand", "mindmap_edit", "rag_query"]
    contract = _contract(
        tools,
        language="node",
        workdir="apps/server",
        module="agent.tools",
        callable_="createHermasTools",
        mode="unreachable",
    )

    report = certify_tool_inventory(
        contract, tmp_path / "bundle", external_provider=False, source=source
    )

    assert len(report.tools) == 4
    assert all(item.availability is ToolAvailability.RUNTIME_ONLY for item in report.tools)
    assert all(item.probe_mode is ToolProbeMode.RUNTIME_ONLY for item in report.tools)
    assert all(item.implementation_validated is False for item in report.tools)
    assert all("JavaScript agent" in item.reason for item in report.tools)
    assert all("inside createHermasTools()" in item.reason for item in report.tools)
    assert len(report.external_driver_blockers) == 4
    assert report.serves_external_driver is False
    verdicts = drivable_tools(contract, report, {})
    assert set(verdicts) == set(tools)
    assert all(verdicts[name] is not None for name in tools)


@pytest.mark.parametrize(
    ("source_subfolder", "workdir", "relative", "module"),
    [
        ("", "apps/server", "apps/server/src/agent/tools.ts", "agent.tools"),
        ("", "apps/server", "apps/server/src/agent/tools.ts", "src.agent.tools"),
        ("", "", "apps/server/src/agent/tools.ts", "apps.server.src.agent.tools"),
        ("", "apps/server", "apps/server/src/agent/tools.ts", "src/agent/tools.ts"),
        ("", "apps/server", "apps/server/src/agent/tools.ts", "src/agent/tools"),
        ("", "apps/server", "apps/server/src/agent/tools.ts", "./src/agent/tools.js"),
        ("", "apps/server", "apps/server/src/agent/index.ts", "agent"),
        # Dotted file stems (e.g. weather.tool.ts), bare and with a slash prefix
        ("", "apps/server", "apps/server/src/weather.tool.ts", "weather.tool"),
        ("", "apps/server", "apps/server/src/agent/weather.tool.ts", "agent/weather.tool"),
        # Production path: validate_once passes the agent's source_subfolder as source
        ("apps/web", "apps/web", "apps/web/src/agent/tools.ts", "agent.tools"),
        ("apps/web", "apps/web/server", "apps/web/server/src/agent/tools.ts", "agent.tools"),
        ("apps/web", "apps/web/server", "apps/web/src/shared/tools.ts", "shared.tools"),
    ],
)
def test_javascript_module_forms_resolve(
    tmp_path: Path,
    source_subfolder: str,
    workdir: str,
    relative: str,
    module: str,
) -> None:
    repo = tmp_path / "source"
    _write(
        repo,
        relative,
        "export function buildTools() {\n  return { lookup_item: () => {} };\n}\n",
    )
    contract = _contract(
        "lookup_item",
        workdir=workdir,
        source_subfolder=source_subfolder,
        module=module,
        callable_="buildTools",
    )
    scoped_source = repo / source_subfolder if source_subfolder else repo
    report = certify_tool_inventory(
        contract, tmp_path / "bundle", external_provider=False, source=scoped_source
    )
    assert [item.availability for item in report.tools] == [ToolAvailability.RUNTIME_ONLY]


@pytest.mark.parametrize(
    "suffix",
    [".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs"],
)
def test_all_eight_javascript_suffixes_supported(tmp_path: Path, suffix: str) -> None:
    source = tmp_path / "source"
    _write(
        source,
        f"src/tools{suffix}",
        "export function lookup_item() { return 1; }\n",
    )
    contract = _contract("lookup_item", module="tools", callable_="lookup_item")
    report = certify_tool_inventory(
        contract, tmp_path / "bundle", external_provider=False, source=source
    )
    assert [item.availability for item in report.tools] == [ToolAvailability.RUNTIME_ONLY]


@pytest.mark.parametrize(
    "body",
    [
        "export function makeTools() { return { lookup_item: 1 }; }\n",
        "export default async function makeTools() { return { lookup_item: 1 }; }\n",
        "export function* makeTools() { yield 'lookup_item'; }\n",
        "function makeTools() { return { lookup_item: 1 }; }\n",
        "export const makeTools = () => ({ lookup_item: 1 });\n",
        "const makeTools: () => any = () => ({ lookup_item: 1 });\n",
        "export let makeTools = () => ({ lookup_item: 1 });\n",
        "var makeTools = function() { return { lookup_item: 1 }; };\n",
        "export class makeTools { run() { return 'lookup_item'; } }\n",
        "class makeTools { run() { return 'lookup_item'; } }\n",
        "const _impl = () => ({ lookup_item: 1 });\nexport { _impl as makeTools };\n",
        "exports.makeTools = () => ({ lookup_item: 1 });\n",
        "module.exports.makeTools = () => ({ lookup_item: 1 });\n",
        "const _impl = () => ({ lookup_item: 1 });\nmodule.exports = { makeTools: _impl };\n",
    ],
)
def test_javascript_top_level_declaration_forms_accepted(
    tmp_path: Path, body: str
) -> None:
    source = tmp_path / "source"
    _write(source, "src/tools.ts", body)
    contract = _contract("lookup_item", module="tools", callable_="makeTools")
    report = certify_tool_inventory(
        contract, tmp_path / "bundle", external_provider=False, source=source
    )
    assert [item.availability for item in report.tools] == [ToolAvailability.RUNTIME_ONLY]


def test_double_slash_inside_string_does_not_hide_later_declaration(tmp_path: Path) -> None:
    source = tmp_path / "source"
    _write(
        source,
        "src/tools.ts",
        'const ENDPOINT = "https://example.invalid/api";\n'
        "const t = typeof'x//y';\n"
        "export function makeTools() { return { lookup_item: ENDPOINT + t }; }\n",
    )
    contract = _contract("lookup_item", module="tools", callable_="makeTools")
    report = certify_tool_inventory(
        contract, tmp_path / "bundle", external_provider=False, source=source
    )
    assert [item.availability for item in report.tools] == [ToolAvailability.RUNTIME_ONLY]


@pytest.mark.parametrize(
    ("relative", "body", "module", "callable_", "tool"),
    [
        # Callable not defined
        ("src/tools.ts", "export function other() { return 'lookup_item'; }\n", "tools", "makeTools", "lookup_item"),
        # Indented / nested callable
        ("src/tools.ts", "function outer() {\n  function makeTools() { return 'lookup_item'; }\n}\n", "tools", "makeTools", "lookup_item"),
        # Callable only in // comment
        ("src/tools.ts", "// export function makeTools() { return 'lookup_item'; }\n", "tools", "makeTools", "lookup_item"),
        # Callable only in /* */ comment
        ("src/tools.ts", "/* export function makeTools() { return 'lookup_item'; } */\n", "tools", "makeTools", "lookup_item"),
        # Stray apostrophe in JSX text followed by commented-out declaration (next line, same line, and quote inside comment)
        ("src/tools.tsx", "const X = () => <p>Don't</p>;\n/*\nexport function makeTools() {}\nlookup_item\n*/\n", "tools", "makeTools", "lookup_item"),
        ("src/tools.tsx", "const X = () => <p>Don't</p>; /*\nexport function makeTools() {}\nlookup_item\n*/\n", "tools", "makeTools", "lookup_item"),
        ("src/tools.tsx", "const X = () => <p>Don't</p>; /* don't use\nexport function makeTools() {}\nlookup_item\n*/\n", "tools", "makeTools", "lookup_item"),
        # Quote inside regex literal followed by commented-out declaration (next line, same line, quote inside comment, and after keyword)
        ("src/tools.ts", 'const re = /"/;\n/*\nexport function makeTools() {}\nlookup_item\n*/\n', "tools", "makeTools", "lookup_item"),
        ("src/tools.ts", 'const re = /"/; /*\nexport function makeTools() {}\nlookup_item\n*/\n', "tools", "makeTools", "lookup_item"),
        ("src/tools.ts", 'const re = /"/; /* see "x"\nexport function makeTools() {}\nlookup_item\n*/\n', "tools", "makeTools", "lookup_item"),
        ("src/tools.ts", 'function f(x){ return /"/.test(x) } /* see "x"\nexport function makeTools() {}\nlookup_item\n*/\n', "tools", "makeTools", "lookup_item"),
        # Quote directly after expression keyword (typeof/return) cannot forge via continuation or flipped backtick
        ("src/tools.ts", 'const t = typeof"\\\nexport function makeTools() {} lookup_item";\n', "tools", "makeTools", "lookup_item"),
        ("src/tools.ts", 'function f(){ return"\\\nexport function makeTools() {} lookup_item" }\n', "tools", "makeTools", "lookup_item"),
        ("src/tools.ts", 'const a = typeof"`"; const s = `\nexport function makeTools() {}\nlookup_item`;\n', "tools", "makeTools", "lookup_item"),
        # Property access named like a keyword (cfg.do / cfg.in) is division, not a regex opener
        ("src/tools.ts", "const z = cfg.do / 2 /*\nexport function makeTools() {}\nlookup_item\n*/\n", "tools", "makeTools", "lookup_item"),
        ("src/tools.ts", "const z = cfg.in / 2 /*\nexport function makeTools() {}\nlookup_item\n*/\n", "tools", "makeTools", "lookup_item"),
        # Backslash-newline outside strings (LF and CRLF) cannot place a forged declaration at column 0
        ("src/tools.ts", "const x = 1 \\\nexport function makeTools() {} lookup_item\n", "tools", "makeTools", "lookup_item"),
        ("src/tools.ts", "const x = 1 \\\r\nexport function makeTools() {} lookup_item\n", "tools", "makeTools", "lookup_item"),
        # Fake declaration inside a multiline template literal or LF/CRLF escaped string continuations
        ("src/tools.ts", "const s = `\nexport function makeTools() {}\nlookup_item`;\n", "tools", "makeTools", "lookup_item"),
        ("src/tools.ts", 'const s = "\\\nexport function makeTools() {} lookup_item";\n', "tools", "makeTools", "lookup_item"),
        ("src/tools.ts", 'const s = "\\\r\nexport function makeTools() {} lookup_item";\n', "tools", "makeTools", "lookup_item"),
        ("src/tools.ts", "const s = '\\\nexport function makeTools() {} lookup_item';\n", "tools", "makeTools", "lookup_item"),
        ("src/tools.ts", "const s = '\\\r\nexport function makeTools() {} lookup_item';\n", "tools", "makeTools", "lookup_item"),
        ("src/tools.ts", "const s = `\\\nexport function makeTools() {} lookup_item`;\n", "tools", "makeTools", "lookup_item"),
        ("src/tools.ts", "const s = `\\\r\nexport function makeTools() {} lookup_item`;\n", "tools", "makeTools", "lookup_item"),
        # Anti-fabrication: tool name absent from module
        ("src/tools.ts", "export function makeTools() { return { real_tool: 1 }; }\n", "tools", "makeTools", "invented_tool"),
        # Anti-fabrication: tool name only in a comment
        ("src/tools.ts", "export function makeTools() { /* invented_tool */ return {}; }\n", "tools", "makeTools", "invented_tool"),
        # Missing module
        ("src/other.ts", "export function makeTools() { return 'lookup_item'; }\n", "tools", "makeTools", "lookup_item"),
        # Only a .d.ts declaration file (bare stem, dotted stem, and explicit suffix)
        ("src/tools.d.ts", "export function makeTools(): { lookup_item: any };\n", "tools", "makeTools", "lookup_item"),
        ("src/tools.d.ts", "export function makeTools(): { lookup_item: any };\n", "tools.d", "makeTools", "lookup_item"),
        ("src/tools.d.ts", "export function makeTools(): { lookup_item: any };\n", "tools.d.ts", "makeTools", "lookup_item"),
        # Traversal, absolute path, backslash
        ("src/tools.ts", "export function makeTools() { return 'lookup_item'; }\n", "../tools", "makeTools", "lookup_item"),
        ("src/tools.ts", "export function makeTools() { return 'lookup_item'; }\n", "/src/tools.ts", "makeTools", "lookup_item"),
        ("src/tools.ts", "export function makeTools() { return 'lookup_item'; }\n", r"src\tools.ts", "makeTools", "lookup_item"),
        # File inside node_modules
        ("node_modules/pkg/tools.js", "export function makeTools() { return 'lookup_item'; }\n", "node_modules/pkg/tools.js", "makeTools", "lookup_item"),
        # Empty callable and dotted callable
        ("src/tools.ts", "export function makeTools() { return 'lookup_item'; }\n", "tools", "", "lookup_item"),
        ("src/tools.ts", "export function makeTools() { return 'lookup_item'; }\n", "tools", "obj.makeTools", "lookup_item"),
    ],
)
def test_javascript_invalid_or_ungrounded_entries_stay_rejected(
    tmp_path: Path,
    relative: str,
    body: str,
    module: str,
    callable_: str,
    tool: str,
) -> None:
    source = tmp_path / "source"
    _write(source, relative, body)
    contract = _contract(tool, module=module, callable_=callable_)
    report = certify_tool_inventory(
        contract, tmp_path / "bundle", external_provider=False, source=source
    )
    assert [item.availability for item in report.tools] == [ToolAvailability.REJECTED]


def test_javascript_symlink_escaping_source_root_is_rejected(tmp_path: Path) -> None:
    outside = tmp_path / "outside.ts"
    outside.write_text("export function makeTools() { return 'lookup_item'; }\n", encoding="utf-8")
    source = tmp_path / "source"
    (source / "src").mkdir(parents=True)
    (source / "src" / "tools.ts").symlink_to(outside)

    contract = _contract("lookup_item", module="tools", callable_="makeTools")
    report = certify_tool_inventory(
        contract, tmp_path / "bundle", external_provider=False, source=source
    )
    assert [item.availability for item in report.tools] == [ToolAvailability.REJECTED]


def test_javascript_without_source_is_rejected(tmp_path: Path) -> None:
    contract = _contract("lookup_item", module="tools", callable_="makeTools")
    report = certify_tool_inventory(
        contract, tmp_path / "bundle", external_provider=False, source=None
    )
    assert [item.availability for item in report.tools] == [ToolAvailability.REJECTED]


def test_no_language_crossover_between_python_and_javascript(tmp_path: Path) -> None:
    ts_only = tmp_path / "ts_only"
    _write(ts_only, "src/tools.ts", "export function makeTools() { return 'lookup_item'; }\n")
    py_contract = _contract("lookup_item", language="python", module="tools", callable_="makeTools")
    assert [
        item.availability
        for item in certify_tool_inventory(
            py_contract, tmp_path / "b1", external_provider=False, source=ts_only
        ).tools
    ] == [ToolAvailability.REJECTED]

    py_only = tmp_path / "py_only"
    _write(py_only, "src/tools.py", "def makeTools():\n    return 'lookup_item'\n")
    js_contract = _contract("lookup_item", language="node", module="tools", callable_="makeTools")
    assert [
        item.availability
        for item in certify_tool_inventory(
            js_contract, tmp_path / "b2", external_provider=False, source=py_only
        ).tools
    ] == [ToolAvailability.REJECTED]

    ambiguous_contract = _contract(
        "lookup_item", language="", command=["pnpm", "start"], module="tools", callable_="makeTools"
    )
    assert [
        item.availability
        for item in certify_tool_inventory(
            ambiguous_contract, tmp_path / "b3", external_provider=False, source=ts_only
        ).tools
    ] == [ToolAvailability.REJECTED]


def test_javascript_import_mode_without_handler_certifies_runtime_only_while_python_stays_rejected(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    _write(source, "src/tools.ts", "export function lookup_item() { return 1; }\n")
    _write(source, "src/tools.py", "def lookup_item():\n    return 1\n")

    js_contract = _contract(
        "lookup_item", language="node", module="tools", callable_="lookup_item", mode="import"
    )
    js_report = certify_tool_inventory(
        js_contract, tmp_path / "bundle_empty", external_provider=False, source=source
    )
    assert [item.availability for item in js_report.tools] == [ToolAvailability.RUNTIME_ONLY]
    assert js_report.serves_external_driver is False

    # If a compiled handler IS present, existing CERTIFIED behavior stays unchanged.
    bundle_with_handler = tmp_path / "bundle_handler"
    (bundle_with_handler / "handlers").mkdir(parents=True)
    (bundle_with_handler / "handlers" / "lookup_item.py").write_text("def handle(): pass\n")
    js_certified = certify_tool_inventory(
        js_contract, bundle_with_handler, external_provider=False, source=source
    )
    assert [item.availability for item in js_certified.tools] == [ToolAvailability.CERTIFIED]

    # Python import without handler stays REJECTED.
    py_contract = _contract(
        "lookup_item", language="python", module="tools", callable_="lookup_item", mode="import"
    )
    py_report = certify_tool_inventory(
        py_contract, tmp_path / "bundle_empty", external_provider=False, source=source
    )
    assert [item.availability for item in py_report.tools] == [ToolAvailability.REJECTED]


def test_bun_runtime_uses_javascript_certification(tmp_path: Path) -> None:
    source = tmp_path / "source"
    _write(source, "src/tools.ts", "export const lookup_item = () => 'ok';\n")
    contract = _contract("lookup_item", language="bun", module="tools", callable_="lookup_item")
    report = certify_tool_inventory(
        contract, tmp_path / "bundle", external_provider=False, source=source
    )
    assert [item.availability for item in report.tools] == [ToolAvailability.RUNTIME_ONLY]
