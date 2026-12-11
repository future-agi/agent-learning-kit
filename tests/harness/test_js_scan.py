"""Unit tests for the bounded linear-time TypeScript/JavaScript scanner."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fi.alk.harness import js_scan


def test_lexer_handles_regexes_template_nesting_generics_and_comments() -> None:
    code = (
        "// import { StateGraph } from '@langchain/langgraph';\n"
        "/* new StateGraph(x); process.env.COMMENTED_KEY */\n"
        "import { StateGraph } from '@langchain/langgraph';\n"
        "import { tool } from '@langchain/core/tools';\n"
        "const fake = 'process.env.STRING_ONLY';\n"
        "const clean = input.replace(/[\"'`]/g, '').replace(/\\/\\//g, '/').replace(/\\(/g, '');\n"
        "const url = `${process.env.AGENTCC_BASE_URL}/v1/${fn({ k: process.env?.['INNER_KEY'] })}`;\n"
        "const graph = new StateGraph<Record<string, Array<number>>>(Annotation);\n"
        "const t = tool(async () => ({ ok: true }), { name: 'lookup' });\n"
    )

    result = js_scan.scan_js_file(code.encode("utf-8"), "src/graph.ts")

    assert result.builds == (("langgraph", 8),)
    assert result.tools == ("lookup",)
    env_map = {name: kind for name, kind, _ in result.env_reads}
    assert env_map == {"AGENTCC_BASE_URL": "unclear", "INNER_KEY": "unclear"}
    assert "COMMENTED_KEY" not in env_map
    assert "STRING_ONLY" not in env_map


@pytest.mark.parametrize(
    ("code", "expected_builds"),
    [
        (
            "import { StateGraph } from '@langchain/langgraph';\n"
            "const g = new StateGraph<MyState>(schema);\n",
            (("langgraph", 2),),
        ),
        (
            "import { createReactAgent } from '@langchain/langgraph/prebuilt';\n"
            "export const agent = createReactAgent({ llm, tools });\n",
            (("langgraph", 2),),
        ),
        (
            "const { StateGraph } = require('@langchain/langgraph');\n"
            "const g = new StateGraph(schema);\n",
            (("langgraph", 2),),
        ),
        (
            "import * as lg from '@langchain/langgraph';\n"
            "const g = new lg.StateGraph(schema);\n",
            (("langgraph", 2),),
        ),
        (
            "import { createAgent } from 'langchain';\n"
            "export const agent = createAgent({ model, tools });\n",
            (("langchain", 2),),
        ),
        (
            "import { AgentExecutor } from 'langchain/agents';\n"
            "const exec = new AgentExecutor({ agent, tools });\n",
            (("langchain", 2),),
        ),
        (
            "import { ChatOpenAI } from '@langchain/openai';\n"
            "const llm = new ChatOpenAI({ model: 'gpt-4o' }).bindTools([lookup]);\n",
            (("langchain", 2),),
        ),
        (
            "import { ChatOpenAI } from '@langchain/openai';\n"
            "import { tool } from '@langchain/core/tools';\n"
            "const t = tool(async () => 'ok', { name: 'ping' });\n"
            "const llm = new ChatOpenAI({ model: 'gpt-4o' });\n",
            (("langchain", 4),),
        ),
        (
            "import { ChatOpenAI } from '@langchain/openai';\n"
            "const llm = new ChatOpenAI({ model: 'gpt-4o' });\n"
            "await llm.invoke('hi');\n",
            (),
        ),
        (
            "import type { StateGraph } from '@langchain/langgraph';\n"
            "export type AppGraph = StateGraph<unknown>;\n",
            (),
        ),
    ],
    ids=[
        "langgraph_state_graph_generic",
        "langgraph_create_react_agent",
        "langgraph_cjs_require",
        "langgraph_namespace_import",
        "langchain_create_agent",
        "langchain_agent_executor",
        "langchain_chat_model_bind_tools",
        "langchain_chat_model_with_tool",
        "bare_chat_model_not_an_agent",
        "import_type_ignored",
    ],
)
def test_framework_builds_detection(
    code: str, expected_builds: tuple[tuple[str, int], ...]
) -> None:
    result = js_scan.scan_js_file(code.encode("utf-8"), "src/agent.ts")
    assert result.builds == expected_builds


def test_implied_client_key_suppressed_when_api_key_or_opaque_opts_passed() -> None:
    explicit_key = (
        "import { ChatOpenAI } from '@langchain/openai';\n"
        "const llm = new ChatOpenAI({\n"
        "  model: cfg.model,\n"
        "  apiKey: cfg.apiKey,\n"
        "  configuration: { baseURL: cfg.baseUrl },\n"
        "});\n"
    )
    shorthand_key = (
        "import { ChatOpenAI } from '@langchain/openai';\n"
        "const llm = new ChatOpenAI({ model, apiKey });\n"
    )
    opaque_opts = (
        "import { ChatOpenAI } from '@langchain/openai';\n"
        "const llm = new ChatOpenAI(clientOptions);\n"
    )
    spread_opts = (
        "import { ChatOpenAI } from '@langchain/openai';\n"
        "const llm = new ChatOpenAI({ ...baseOpts, model: 'gpt-4o' });\n"
    )
    default_key = (
        "import { ChatOpenAI } from '@langchain/openai';\n"
        "const llm = new ChatOpenAI({ model: 'gpt-4o' });\n"
    )

    assert js_scan.scan_js_file(explicit_key.encode()).keys == ()
    assert js_scan.scan_js_file(shorthand_key.encode()).keys == ()
    assert js_scan.scan_js_file(opaque_opts.encode()).keys == ()
    assert js_scan.scan_js_file(spread_opts.encode()).keys == ()
    assert js_scan.scan_js_file(default_key.encode()).keys == ("OPENAI_API_KEY",)


def test_tool_extraction_explicit_and_fallback() -> None:
    code = (
        "import { tool as makeTool, DynamicStructuredTool, DynamicTool, StructuredTool } "
        "from '@langchain/core/tools';\n"
        "import { ToolNode } from '@langchain/langgraph/prebuilt';\n"
        "import { z } from 'zod';\n"
        "export const searchTool = makeTool(\n"
        "  async ({ query }) => {\n"
        "    if (!query) return { items: [] };\n"
        "    return { items: [query] };\n"
        "  },\n"
        "  {\n"
        "    description: 'Search candidates',\n"
        "    name: 'search_candidates',\n"
        "    schema: z.object({ query: z.string() }),\n"
        "  },\n"
        ");\n"
        "export const dynNameTool = makeTool(async () => 'ok', { name: dynamicName });\n"
        "const dynStruct = new DynamicStructuredTool({ name: 'score_resume', func: async () => '' });\n"
        "const dynPlain = new DynamicTool({ name: 'fetch_notes', func: async () => '' });\n"
        "class CalendarTool extends StructuredTool {\n"
        "  name = 'schedule_interview';\n"
        "  async _call() { return 'done'; }\n"
        "}\n"
        "const node = new ToolNode([searchTool, dynNameTool, dynStruct]);\n"
    )

    result = js_scan.scan_js_file(code.encode("utf-8"), "src/tools.ts")

    assert result.tools == (
        "dynNameTool",
        "fetch_notes",
        "schedule_interview",
        "score_resume",
        "search_candidates",
    )
    assert result.fallback_tools == ("dynNameTool", "dynStruct", "searchTool")


def test_env_aliases_typed_fallbacks_and_function_scopes() -> None:
    code = (
        "export function loadConfig(\n"
        "  env: Record<string, string | undefined>,\n"
        "): { model: string; apiKey: string } {\n"
        "  const model = env.AGENTCC_MODEL?.trim() || 'gpt-4o-mini';\n"
        "  if (!env.AGENTCC_API_KEY) {\n"
        "    throw new Error('Missing AGENTCC_API_KEY');\n"
        "  }\n"
        "  const baseUrl = env['AGENTCC_BASE_URL'] ?? '';\n"
        "  return { model, apiKey: env.AGENTCC_API_KEY };\n"
        "}\n"
        "export function fromTyped(src: NodeJS.ProcessEnv) {\n"
        "  return src.TYPED_KEY;\n"
        "}\n"
        "export function fromFallback(opts?: { env?: Record<string, string> }) {\n"
        "  const bag = opts?.env ?? process.env;\n"
        "  return bag.FALLBACK_KEY;\n"
        "}\n"
        "export const fromArrow = ({ ENV_ONE = 'a', ENV_TWO }: Record<string, string>) => ENV_ONE;\n"
        "loadConfig(process.env);\n"
        "const envBag = process.env;\n"
        "helper({ envBag });\n"
        "other({ bag: process.env });\n"
    )

    result = js_scan.scan_js_file(code.encode("utf-8"), "src/config.ts")

    env_map = {name: kind for name, kind, _ in result.env_reads}
    assert env_map == {"FALLBACK_KEY": "unclear", "TYPED_KEY": "unclear"}
    assert ("loadConfig", 0, "AGENTCC_MODEL", "optional", 4) in result.env_param_reads
    assert ("loadConfig", 0, "AGENTCC_API_KEY", "required", 5) in result.env_param_reads
    assert (
        "loadConfig",
        0,
        "AGENTCC_BASE_URL",
        "optional",
        8,
    ) in result.env_param_reads
    assert ("fromArrow", 0, "ENV_ONE", "optional", 18) in result.env_param_reads
    assert ("fromArrow", 0, "ENV_TWO", "unclear", 18) in result.env_param_reads
    assert ("loadConfig", 0) in result.env_call_sites
    assert ("helper", "envBag") in result.env_call_sites
    assert ("other", "bag") in result.env_call_sites


def test_parse_package_json_entries_maps_dist_and_enforces_safety(
    tmp_path: Path,
) -> None:
    pkg = tmp_path / "package.json"
    pkg.write_text(
        json.dumps(
            {
                "main": "dist/main.js",
                "scripts": {"start": "node ./dist/main.js", "dev": "tsx src/server.ts"},
            }
        ),
        encoding="utf-8",
    )
    entries = js_scan.parse_package_json_entries(str(pkg), "")
    assert "dist/main.js" in entries
    assert "src/main.ts" in entries
    assert "src/server.ts" in entries

    # Symlink, oversized (>64 KiB), and invalid JSON all fail closed to ().
    link = tmp_path / "link.json"
    link.symlink_to(pkg)
    assert js_scan.parse_package_json_entries(str(link), "") == ()

    huge = tmp_path / "huge.json"
    huge.write_text(
        '{"main":"src/a.ts","pad":"' + "x" * 70_000 + '"}', encoding="utf-8"
    )
    assert js_scan.parse_package_json_entries(str(huge), "") == ()

    broken = tmp_path / "broken.json"
    broken.write_text("{not-json", encoding="utf-8")
    assert js_scan.parse_package_json_entries(str(broken), "") == ()


def test_is_js_test_and_built_or_config_path() -> None:
    assert js_scan.is_js_test_path("src/tools.test.ts") is True
    assert js_scan.is_js_test_path("src/tools.spec.tsx") is True
    assert js_scan.is_js_test_path("src/__tests__/helper.ts") is True
    assert js_scan.is_js_test_path("src/main.ts") is False

    assert js_scan.is_js_built_or_config_path("web/dist/main.js") is True
    assert js_scan.is_js_built_or_config_path("types/env.d.ts") is True
    assert js_scan.is_js_built_or_config_path("vitest.config.ts") is True
    assert js_scan.is_js_built_or_config_path("src/main.ts") is False
