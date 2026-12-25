"""Unit tests for the bounded linear-time TypeScript/JavaScript scanner."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from fi.alk.harness import framework_detection, js_scan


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
            "import { createDeepAgent } from 'deepagents';\n"
            "export const agent = createDeepAgent({ model });\n",
            (("deepagents", 2),),
        ),
        (
            "import { query } from '@anthropic-ai/claude-agent-sdk';\n"
            "export const run = () => query({ prompt: 'hi' });\n",
            (("claude_agent_sdk", 2),),
        ),
        (
            "import { defineAgent } from '@livekit/agents';\n"
            "export default defineAgent({ entry: async () => {} });\n",
            (("livekit", 2),),
        ),
        (
            "import { LlmAgent } from '@google/adk';\n"
            "export const root = new LlmAgent({ name: 'desk' });\n",
            (("google_adk", 2),),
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
        "deepagents_create_deep_agent",
        "claude_agent_sdk_query",
        "livekit_define_agent",
        "google_adk_llm_agent",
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

    # Subfolder prefix, dict bin entries, and traversal/absolute path rejection.
    sub_pkg = tmp_path / "sub_pkg.json"
    sub_pkg.write_text(
        json.dumps(
            {
                "main": "../escape.js",
                "module": "/abs/path.js",
                "bin": {"cli": "./bin/run.js", "bad": "../../etc/passwd"},
                "scripts": {"start": "node dist/main.js"},
            }
        ),
        encoding="utf-8",
    )
    sub_entries = js_scan.parse_package_json_entries(str(sub_pkg), "apps/bot")
    assert "apps/bot/bin/run.js" in sub_entries
    assert "apps/bot/src/main.ts" in sub_entries
    assert all(not entry.startswith(("../", "/")) for entry in sub_entries)
    assert not any("escape.js" in entry or "passwd" in entry for entry in sub_entries)


def test_semicolon_free_import_meta_and_property_do_not_swallow_trailing_imports() -> (
    None
):
    code = (
        "import { fileURLToPath } from 'node:url'\n"
        "const __dirname = dirname(fileURLToPath(import.meta.url))\n"
        "const cfg = { import: true }\n"
        "export async function initTracing() {\n"
        "  const { LangChainInstrumentation } = await import('@traceai/langchain')\n"
        "  const { register } = require('@traceai/fi-core')\n"
        "  return [__dirname, cfg, LangChainInstrumentation, register]\n"
        "}\n"
    )
    raw = code.encode("utf-8")
    result = js_scan.scan_js_file(raw, "src/tracing.ts")
    assert "@traceai/langchain" in result.instrumentation_packages
    assert "@traceai/fi-core" in result.instrumentation_packages
    assert js_scan.scan_js_instrumentation_imports(raw) == (
        "@traceai/langchain",
        "@traceai/fi-core",
    )


def test_ts_multi_arg_generic_param_types_preserve_positional_slots() -> None:
    code = (
        "export function initApp(\n"
        "  opts: Record<string, Map<string, number>>,\n"
        "  env: Record<string, string | undefined>,\n"
        ") {\n"
        "  return env.AFTER_GENERIC_KEY;\n"
        "}\n"
        "initApp({}, process.env);\n"
    )
    result = js_scan.scan_js_file(code.encode("utf-8"), "src/app.ts")
    assert ("initApp", 1, "AFTER_GENERIC_KEY", "unclear", 5) in result.env_param_reads
    assert ("initApp", 1) in result.env_call_sites


def test_deeply_nested_calls_and_functions_stay_linear_and_bounded() -> None:
    depth = 10_000
    nested = ("f(\n" * depth + "process.env.DEEP_KEY\n" + ")\n" * depth).encode("utf-8")
    started = time.monotonic()
    result = js_scan.scan_js_file(nested, "src/nested.ts")
    elapsed = time.monotonic() - started
    assert elapsed < 5.0, f"expected linear-time scan, took {elapsed:.2f}s"
    assert ("DEEP_KEY", "unclear", depth + 1) in result.env_reads
    assert js_scan.scan_js_instrumentation_imports(nested) == ()

    # Tight `_Work` budget trips `_OverBudget` inside nested function scope scanning.
    nested_fns = (
        "".join(f"function f{i}(a) {{\n" for i in range(200))
        + "return a.KEY;\n"
        + "}\n" * 200
    ).encode("utf-8")
    with pytest.raises(framework_detection._OverBudget):
        js_scan.scan_js_file(
            nested_fns, "src/deep_fns.ts", work=framework_detection._Work(5_000)
        )


def test_is_js_test_and_built_or_config_path() -> None:
    assert js_scan.is_js_test_path("src/tools.test.ts") is True
    assert js_scan.is_js_test_path("src/tools.spec.tsx") is True
    assert js_scan.is_js_test_path("src/__tests__/helper.ts") is True
    assert js_scan.is_js_test_path("src/main.ts") is False

    assert js_scan.is_js_built_or_config_path("web/dist/main.js") is True
    assert js_scan.is_js_built_or_config_path("types/env.d.ts") is True
    assert js_scan.is_js_built_or_config_path("vitest.config.ts") is True
    assert js_scan.is_js_built_or_config_path("src/main.ts") is False


@pytest.mark.parametrize(
    ("code", "expected_builds"),
    [
        (
            "import { createSupervisor } from '@langchain/langgraph-supervisor';\n"
            "export const sup = createSupervisor({ agents: [], llm });\n",
            (("langgraph", 2),),
        ),
        (
            "import { createSwarm } from '@langchain/langgraph-swarm';\n"
            "export const sw = createSwarm({ agents: [], defaultActiveAgent: 'a' });\n",
            (("langgraph", 2),),
        ),
        (
            "import { createSupervisor } from '@langchain/langgraph-supervisor/prebuilt';\n"
            "export const sup = createSupervisor({ agents: [], llm });\n",
            (("langgraph", 2),),
        ),
    ],
    ids=["langgraph_supervisor", "langgraph_swarm", "langgraph_supervisor_subpath"],
)
def test_langgraph_supervisor_and_swarm_packages_build_langgraph(
    code: str, expected_builds: tuple[tuple[str, int], ...]
) -> None:
    result = js_scan.scan_js_file(code.encode("utf-8"), "src/agent.ts")
    assert result.builds == expected_builds
    assert ("langgraph", 1) in result.imports_found


def test_regex_scan_stays_linear_charges_work_and_preserves_inner_regex() -> None:
    # Inner valid regex after an unclosed outer `/` with `[` must still tokenize as REG.
    tokens = js_scan._tokenize_js("/[/foo/ ]")
    assert any(kind == "REG" for kind, _, _ in tokens)

    long_prefix_tokens = js_scan._tokenize_js("/[" + "a" * 80 + " /[/foo/ ]")
    assert any(kind == "REG" for kind, _, _ in long_prefix_tokens)

    # Crafted failed regex lines must charge the work budget and trip tight limits.
    for small_payload in (
        "/[" * 2_000,
        "/[" * 2_000 + "]",
        "/[+/]" * 1_000 + "[",
        "/" + "[+/]" * 1_000 + "[",
        "/[" * 2_000 + "\\\n",
    ):
        with pytest.raises(framework_detection._OverBudget):
            js_scan._tokenize_js(
                small_payload,
                work=framework_detection._Work(len(small_payload) + 100),
            )

    # Doubling input size must scale charged work linearly, including 64 KiB adversarial shapes.
    w1 = framework_detection._Work(10_000_000)
    w2 = framework_detection._Work(10_000_000)
    js_scan._tokenize_js("/[" * 4_000, work=w1)
    js_scan._tokenize_js("/[" * 8_000, work=w2)
    assert w1.spent > 8_000
    assert w2.spent / w1.spent < 2.5

    for full_payload in (
        "/[" * 32_000,
        "/[" * 32_000 + "]",
        "/[+/]" * 13_000 + "[",
        "/" + "[+/]" * 13_000 + "[",
    ):
        work = framework_detection._Work(20_000_000)
        js_scan._tokenize_js(full_payload, work=work)
        assert work.spent <= 20 * len(full_payload)


def test_unbalanced_brackets_and_inline_object_loops_stay_linear_and_charged() -> None:
    # Unmatched inner opener must clamp tail slice rather than leaking close_paren to callers.
    malformed_tokens = js_scan._tokenize_js("f(a, (b, c")
    malformed_matches = js_scan._match_brackets(malformed_tokens)
    slices = js_scan._split_top_level_args(
        malformed_tokens, 1, len(malformed_tokens) - 1, malformed_matches
    )
    assert all(end <= 4 for _, end in slices)

    # Helper loop itself charges work and trips a tight budget.
    wide_call = "f(" + ",".join(["a"] * 200) + ")"
    wide_tokens = js_scan._tokenize_js(wide_call)
    wide_matches = js_scan._match_brackets(wide_tokens)
    with pytest.raises(framework_detection._OverBudget):
        js_scan._split_top_level_args(
            wide_tokens,
            1,
            wide_matches[1],
            wide_matches,
            work=framework_detection._Work(50),
        )

    shapes = [
        lambda n: (
            "import { StateGraph as f } from '@langchain/langgraph';\n" + "f(1, " * n
        ),
        lambda n: (
            "import { createReactAgent } from '@langchain/langgraph/prebuilt';\n"
            + "createReactAgent({ a: " * n
        ),
        lambda n: (
            "import { StructuredTool } from '@langchain/core/tools';\n"
            + "class T extends StructuredTool { a = { " * n
        ),
        lambda n: "const { a = " + "(" * n + " } = process.env;\n",
        lambda n: "const env = process.env;\n" + "callee({ a: " * n,
    ]
    for make_payload in shapes:
        p1 = make_payload(250).encode("utf-8")
        p2 = make_payload(500).encode("utf-8")
        w1 = framework_detection._Work(10_000_000)
        w2 = framework_detection._Work(10_000_000)
        js_scan.scan_js_file(p1, "src/bad.ts", work=w1)
        js_scan.scan_js_file(p2, "src/bad.ts", work=w2)
        assert w2.spent / w1.spent < 2.5
        assert w2.spent <= 200 * len(p2)


def test_type_annotation_alias_scan_stays_linear_and_charged() -> None:
    def obj_lt(n: int) -> str:
        return "const o = { " + ", ".join(f"k{i}: x < y" for i in range(n)) + " };\n"

    def open_type(n: int) -> str:
        return "".join(f"a{i}: ( " for i in range(n))

    tokens = js_scan._tokenize_js(obj_lt(300))
    matches = js_scan._match_brackets(tokens)
    with pytest.raises(framework_detection._OverBudget):
        js_scan._collect_env_aliases(
            tokens, matches, work=framework_detection._Work(200)
        )

    for make_payload in (obj_lt, open_type):
        p1 = make_payload(250).encode("utf-8")
        p2 = make_payload(500).encode("utf-8")
        w1 = framework_detection._Work(10_000_000)
        w2 = framework_detection._Work(10_000_000)
        js_scan.scan_js_file(p1, "src/types.ts", work=w1)
        js_scan.scan_js_file(p2, "src/types.ts", work=w2)
        assert w2.spent / w1.spent < 2.5
        assert w2.spent <= 200 * len(p2)


def test_chained_arrows_and_nested_functions_stay_linear_and_framework_skips_scopes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def empty_arrows(n: int) -> bytes:
        return (" = () => ".join(f"a{i}" for i in range(n)) + " = () => 1").encode(
            "utf-8"
        )

    def param_arrows(n: int) -> bytes:
        return (" = (e) => ".join(f"a{i}" for i in range(n)) + " = (e) => e.K").encode(
            "utf-8"
        )

    def nested_fns(n: int) -> bytes:
        return ("".join("function f(e) { " for _ in range(n)) + "return e.K;").encode(
            "utf-8"
        )

    for make_payload in (empty_arrows, param_arrows, nested_fns):
        p1 = make_payload(400)
        p2 = make_payload(800)
        w1 = framework_detection._Work(50_000_000)
        w2 = framework_detection._Work(50_000_000)
        js_scan.scan_js_file(p1, "src/arrows.ts", work=w1)
        js_scan.scan_js_file(p2, "src/arrows.ts", work=w2)
        assert w2.spent / w1.spent < 2.5

    # Tight budget trips cleanly on chained parameterized arrows.
    with pytest.raises(framework_detection._OverBudget):
        js_scan.scan_js_file(
            param_arrows(400), "src/arrows.ts", work=framework_detection._Work(2_000)
        )

    # 25k nested unclosed functions stay linearly bounded.
    big_nested = nested_fns(25_000)
    w_big = framework_detection._Work(50_000_000)
    js_scan.scan_js_file(big_nested, "src/deep.ts", work=w_big)
    assert w_big.spent <= 80 * len(big_nested)

    # Framework-only scanning skips function scope extraction entirely.
    def _must_not_run(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("framework scan must skip function scope scanning")

    monkeypatch.setattr(js_scan, "_scan_function_scopes", _must_not_run)
    found = js_scan.scan_js_framework(
        b"import { StateGraph } from '@langchain/langgraph';\nnew StateGraph(x);\n"
    )
    assert ("langgraph", "builds") in found


@pytest.mark.parametrize(
    ("source", "expected_builds"),
    [
        (
            "import { Mastra } from '@mastra/core';\nexport const m = new Mastra({});\n",
            (("mastra", 2),),
        ),
        (
            "import { Agent } from '@mastra/core/agent';\nexport const a = new Agent({});\n",
            (("mastra", 2),),
        ),
        (
            "import { VoltAgent } from '@voltagent/core';\nexport const v = new VoltAgent({});\n",
            (("voltagent", 2),),
        ),
        (
            "import { ToolLoopAgent } from 'ai';\nexport const a = new ToolLoopAgent({ model });\n",
            (("vercel_ai", 2),),
        ),
        (
            "import { Experimental_Agent } from 'ai';\nexport const a = new Experimental_Agent({ model });\n",
            (("vercel_ai", 2),),
        ),
        (
            "import { generateText } from 'ai';\nexport const r = generateText({ model, prompt: 'x', maxSteps: 5 });\n",
            (("vercel_ai", 2),),
        ),
        (
            "import { streamText } from 'ai';\nexport const r = streamText({ model, prompt: 'x', tools: { search } });\n",
            (("vercel_ai", 2),),
        ),
        (
            "import { generateText } from 'ai';\nexport const r = generateText({ model, prompt: 'x' });\n",
            (),
        ),
        (
            "import { generateText } from 'ai';\nexport const r = generateText({ ...opts });\n",
            (),
        ),
        (
            "import { Agent } from '@openai/agents-core';\nexport const a = Agent.create({ name: 'triage' });\n",
            (("openai_agents", 2),),
        ),
        (
            "import { ClaudeSDKClient } from '@anthropic-ai/claude-agent-sdk';\nexport const c = new ClaudeSDKClient();\n",
            (("claude_agent_sdk", 2),),
        ),
        (
            "import { VoicePipelineAgent } from '@livekit/agents';\nexport const v = new VoicePipelineAgent({});\n",
            (("livekit", 2),),
        ),
        (
            "import { cli } from '@livekit/agents';\ncli.runApp(opts);\n",
            (("livekit", 2),),
        ),
        (
            "import { llm } from '@livekit/agents';\nexport const a = new llm.Agent({});\n",
            (("livekit", 2),),
        ),
        (
            "import * as lk from '@livekit/agents';\nlk.cli.runApp(opts);\n",
            (("livekit", 2),),
        ),
        (
            "import { createReactAgent } from '@langchain/core';\nexport const a = createReactAgent({ llm });\n",
            (("langchain", 2),),
        ),
    ],
    ids=[
        "mastra",
        "mastra_subpath",
        "voltagent",
        "vercel_tool_loop",
        "vercel_experimental_agent",
        "vercel_generate_text_max_steps",
        "vercel_stream_text_tools",
        "vercel_plain_generate_text_ignored",
        "vercel_spread_generate_text_ignored",
        "openai_agents_core_static_create",
        "claude_sdk_client",
        "livekit_voice_pipeline",
        "livekit_cli_run_app",
        "livekit_llm_agent",
        "livekit_namespace_static_member",
        "langchain_core_react_agent",
    ],
)
def test_unified_multi_framework_and_static_member_builds(
    source: str, expected_builds: tuple[tuple[str, int], ...]
) -> None:
    result = js_scan.scan_js_file(source.encode("utf-8"), "src/agent.ts")
    assert result.builds == expected_builds


def test_unified_sdk_implied_keys_default_subpath_and_ai_sdk_factories() -> None:
    renamed_default = (
        "import MyOpenAI from 'openai';\nexport const c = new MyOpenAI();\n"
    )
    named_helper = "import { toFile } from 'openai';\nexport const f = toFile(buf);\n"
    cjs_member = (
        "const OpenAI = require('openai');\nexport const f = OpenAI.toFile(buf);\n"
    )
    subpath_client = (
        "import { ChatOpenAI } from '@langchain/openai/chat_models';\n"
        "export const llm = new ChatOpenAI({ model: 'gpt-4o' });\n"
    )
    google_default = (
        "import { GoogleGenAI } from '@google/genai';\n"
        "export const g = new GoogleGenAI({});\n"
    )
    google_vertex = (
        "import { GoogleGenAI } from '@google/genai';\n"
        "export const g = new GoogleGenAI({ vertexai: true });\n"
    )
    ai_sdk_default = (
        "import { openai } from '@ai-sdk/openai';\nexport const m = openai('gpt-4o');\n"
    )
    ai_sdk_keyed = (
        "import { createOpenAI } from '@ai-sdk/openai';\n"
        "const apiKey = process.env.GW_KEY ?? '';\n"
        "const openai = createOpenAI({ apiKey });\n"
        "export const m = openai('gpt-4o');\n"
    )
    second_unkeyed = (
        "import OpenAI from 'openai';\n"
        "const a = new OpenAI({ apiKey: process.env.K });\n"
        "const b = new OpenAI();\n"
    )

    assert js_scan.scan_js_file(renamed_default.encode()).keys == ("OPENAI_API_KEY",)
    assert js_scan.scan_js_file(named_helper.encode()).keys == ()
    assert js_scan.scan_js_file(cjs_member.encode()).keys == ()
    assert js_scan.scan_js_file(subpath_client.encode()).keys == ("OPENAI_API_KEY",)
    assert js_scan.scan_js_file(google_default.encode()).keys == (
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
    )
    assert js_scan.scan_js_file(google_vertex.encode()).keys == ()
    assert js_scan.scan_js_file(ai_sdk_default.encode()).keys == ("OPENAI_API_KEY",)
    assert js_scan.scan_js_file(ai_sdk_keyed.encode()).keys == ()
    assert js_scan.scan_js_file(second_unkeyed.encode()).keys == ("OPENAI_API_KEY",)


def test_unified_env_objects_lowercase_aliases_template_block_stack_and_guards() -> (
    None
):
    source = """
    const host = "example.com";
    const url = `https://${host}/api`;
    const g1 = globalThis.process.env.GLOBAL_ONE;
    const g2 = global.process.env.GLOBAL_TWO;
    const viteKey = import.meta.env.VITE_KEY;
    const bunKey = Bun.env.BUN_KEY;
    const denoKey = Deno.env.get("DENO_KEY");
    const { DEST_META } = import.meta.env;
    const { DEST_BUN = "x" } = Bun.env;
    loadFromBun(Bun.env);
    const envRef = process.env;
    const lower = envRef.api_key;
    const { mixedKey } = envRef;
    const reg = process.env.REGION ? process.env.REGION : "us";
    if (process.env.DEBUG_MODE) console.log("on");
    if (!process.env.LOGGED_KEY) {
      console.error("missing")
      process.exit(1)
    }
    if (process.env.UNDEF_KEY === undefined) {
      throw new Error("missing");
    }
    const k1: string | undefined = process.env.BOUND_LOG_ASI;
    if (!k1) {
      logger.error("missing")
      throw new Error("missing")
    }
    const k2 = process.env.BOUND_OR_TRIM;
    if (!k2 || !k2.trim()) {
      process.exit(1);
    }
    const k3 = process.env.BOUND_UNDEF;
    if (k3 === undefined) {
      throw new Error("missing");
    }
    if (!process.env.COMPOUND_DIRECT && process.env.MODE === "prod") {
      throw new Error("missing");
    }
    const c2 = process.env.COMPOUND_BOUND;
    if (!c2 && !other) {
      throw new Error("missing");
    }
    """
    result = js_scan.scan_js_file(source.encode("utf-8"), "src/env.ts")
    kinds = {name: kind for name, kind, _ in result.env_reads}
    assert kinds["GLOBAL_ONE"] == "unclear"
    assert kinds["GLOBAL_TWO"] == "unclear"
    assert kinds["VITE_KEY"] == "unclear"
    assert kinds["BUN_KEY"] == "unclear"
    assert kinds["DENO_KEY"] == "unclear"
    assert kinds["DEST_META"] == "unclear"
    assert kinds["DEST_BUN"] == "optional"
    assert ("loadFromBun", 0) in result.env_call_sites
    assert kinds["api_key"] == "unclear"
    assert kinds["mixedKey"] == "unclear"
    assert kinds["REGION"] == "optional"
    assert kinds["DEBUG_MODE"] == "optional"
    assert kinds["LOGGED_KEY"] == "required"
    assert kinds["UNDEF_KEY"] == "required"
    assert kinds["BOUND_LOG_ASI"] == "required"
    assert kinds["BOUND_OR_TRIM"] == "required"
    assert kinds["BOUND_UNDEF"] == "required"
    assert kinds["COMPOUND_DIRECT"] != "required"
    assert kinds["COMPOUND_BOUND"] != "required"

    # Unbalanced closing brace + template interpolation inside function never crash or break scope.
    malformed = """
    }
    function init() {
      const tag = `svc-${name}`;
      const k = process.env.AFTER_TPL;
      if (!k) throw new Error("missing");
    }
    """
    malformed_res = js_scan.scan_js_file(malformed.encode("utf-8"), "src/malformed.ts")
    assert {n: k for n, k, _ in malformed_res.env_reads}["AFTER_TPL"] == "required"


def test_unified_zod_and_create_env_schemas() -> None:
    zod_src = """
    import { z } from "zod";
    const envSchema: ZodType = z.object({
      API_URL: z.string().describe("API URL :)"),
      LOG_LEVEL: z
        .string()
        .optional(),
      SECRET_KEY: z.string(),
    });
    envSchema.strict().parse(process.env);
    z.object({ INLINE_KEY: z.string() }).passthrough().safeParse(process.env);
    const toolParams = z.object({
      CITY_NAME: z.string(),
    });
    """
    zod_res = js_scan.scan_js_file(zod_src.encode("utf-8"), "src/zod.ts")
    zod_kinds = {name: kind for name, kind, _ in zod_res.env_reads}
    assert zod_kinds == {
        "API_URL": "required",
        "INLINE_KEY": "required",
        "LOG_LEVEL": "optional",
        "SECRET_KEY": "required",
    }

    create_env_src = """
    import { createEnv } from "@t3-oss/env-nextjs";
    import { z } from "zod";
    export const env = createEnv({
      server: {
        DATABASE_URL: z.string().min(1),
        OPTIONAL_FLAG: z.string().optional(),
      },
      runtimeEnv: {
        DATABASE_URL: process.env.DATABASE_URL,
        OPTIONAL_FLAG: process.env.OPTIONAL_FLAG,
      },
      runtimeEnvStrict: {
        STRICT_SKIP: z.string(),
      },
      experimental__runtimeEnv: {
        EXP_SKIP: z.string(),
      },
    });
    """
    ce_res = js_scan.scan_js_file(create_env_src.encode("utf-8"), "src/t3.ts")
    ce_kinds = {name: kind for name, kind, _ in ce_res.env_reads}
    assert ce_kinds == {
        "DATABASE_URL": "required",
        "OPTIONAL_FLAG": "optional",
    }


def test_parse_package_json_entries_bytes_and_guarded_reads_linear_scaling() -> None:
    bom_pkg = ("\ufeff" + json.dumps({"main": "dist/main.js"})).encode("utf-8")
    entries = js_scan.parse_package_json_entries_bytes(bom_pkg, "apps/web")
    assert "apps/web/dist/main.js" in entries
    assert "apps/web/src/main.ts" in entries
    assert (
        js_scan.parse_package_json_entries_bytes(b"[" * 3_000 + b"]" * 3_000, "") == ()
    )
    assert js_scan.parse_package_json_entries_bytes(b" " * (70 * 1024), "") == ()

    def make_guards(count: int) -> bytes:
        body = (
            "const key = process.env.SERVICE_KEY;\n"
            "if (!key) {\n  throw new Error('x');\n}\n"
            + "".join(
                f"const k{index} = process.env.OTHER_KEY;\n" for index in range(count)
            )
        )
        return body.encode("utf-8")

    p1 = make_guards(1_000)
    p2 = make_guards(2_000)
    w1 = framework_detection._Work(50_000_000)
    w2 = framework_detection._Work(50_000_000)
    r1 = js_scan.scan_js_file(p1, "src/guards.ts", work=w1)
    r2 = js_scan.scan_js_file(p2, "src/guards.ts", work=w2)
    assert {n: k for n, k, _ in r2.env_reads} == {
        "OTHER_KEY": "unclear",
        "SERVICE_KEY": "required",
    }
    assert w1.spent <= 40 * len(p1)
    assert w2.spent / w1.spent < 2.5
    assert r1.env_reads == r2.env_reads


def test_env_alias_method_calls_and_object_prototype_props_are_not_env_reads() -> None:
    src = """
    export function apply(env = process.env) {
      const a = env.AGENTCC_API_KEY?.trim();
      const b = env.custom_lower_key;
      const c = env['PORT'] ?? '8080';
      const d = env.hasOwnProperty('X');
      const e = env.toString();
      const f = env.constructor;
      return [a, b, c, d, e, f];
    }
    """
    res = js_scan.scan_js_file(src.encode("utf-8"), "src/alias_methods.ts")
    kinds = {name: kind for name, kind, _ in res.env_reads}
    assert kinds == {
        "AGENTCC_API_KEY": "unclear",
        "custom_lower_key": "unclear",
        "PORT": "optional",
    }


def test_if_guard_throws_stays_bounded_and_charges_work() -> None:
    class CountingTokens(list):
        def __init__(self, items: list[tuple[str, str, int]]) -> None:
            super().__init__(items)
            self.reads = 0

        def __getitem__(self, index: int):  # type: ignore[override]
            self.reads += 1
            return super().__getitem__(index)

    unmatched_if = "if (!process.env.K" + " || a" * 1_000
    toks_unmatched = CountingTokens(js_scan._tokenize_js(unmatched_if))
    matches_unmatched = js_scan._match_brackets(toks_unmatched)
    toks_unmatched.reads = 0
    assert js_scan._if_guard_throws(toks_unmatched, 1, matches_unmatched) is False
    assert toks_unmatched.reads <= 16

    unmatched_body = "if (!process.env.K) { console.log(1); throw new Error('x');"
    toks_body = CountingTokens(js_scan._tokenize_js(unmatched_body))
    matches_body = js_scan._match_brackets(toks_body)
    assert js_scan._if_guard_throws(toks_body, 1, matches_body) is False

    unmatched_helper = "if (!process.env.K) { console.log(" + "a, " * 500 + " }"
    toks_helper = CountingTokens(js_scan._tokenize_js(unmatched_helper))
    matches_helper = js_scan._match_brackets(toks_helper)
    toks_helper.reads = 0
    assert js_scan._if_guard_throws(toks_helper, 1, matches_helper) is False
    assert toks_helper.reads <= 32

    long_flat = "if (!process.env.K" + " || a" * 400 + ") { throw new Error('x'); }"
    toks_flat = CountingTokens(js_scan._tokenize_js(long_flat))
    matches_flat = js_scan._match_brackets(toks_flat)
    toks_flat.reads = 0
    assert js_scan._if_guard_throws(toks_flat, 1, matches_flat) is False
    assert toks_flat.reads <= 300

    nested_call = (
        "if (!process.env.K || fn("
        + ", ".join(["x"] * 500)
        + ")) { throw new Error('x'); }"
    )
    toks_nested = CountingTokens(js_scan._tokenize_js(nested_call))
    matches_nested = js_scan._match_brackets(toks_nested)
    toks_nested.reads = 0
    assert js_scan._if_guard_throws(toks_nested, 1, matches_nested) is True
    assert toks_nested.reads <= 40

    clauses = " || ".join(["a"] * 50)
    with_guards = "".join(
        f"const k{idx} = process.env.K;\nif (!k{idx} || {clauses}) {{ throw new Error('x'); }}\n"
        for idx in range(20)
    ).encode("utf-8")
    without_guards = "".join(
        f"const k{idx} = process.env.K;\nif ( k{idx} || {clauses}) {{ throw new Error('x'); }}\n"
        for idx in range(20)
    ).encode("utf-8")
    w_guard = framework_detection._Work(50_000_000)
    w_no_guard = framework_detection._Work(50_000_000)
    js_scan.scan_js_file(with_guards, "src/guard_charge.ts", work=w_guard)
    js_scan.scan_js_file(without_guards, "src/guard_charge.ts", work=w_no_guard)
    assert w_guard.spent - w_no_guard.spent >= 1_500


def test_advance_block_stack_stays_bounded_on_mismatched_closing_braces() -> None:
    class CountingStack(list):
        def __init__(self, items: list[tuple[int, int]]) -> None:
            super().__init__(items)
            self.reads = 0

        def __getitem__(self, index: int):  # type: ignore[override]
            self.reads += 1
            return super().__getitem__(index)

    stack = CountingStack([(-1, 0), *((idx, idx + 1) for idx in range(1_000))])
    mismatched = {2_000 + j: -99 for j in range(200)}
    for j in range(200):
        js_scan._advance_block_stack(stack, 1_000, 2_000 + j, "OP", "}", mismatched)
    assert stack.reads <= 200 * 300

    # With companion block_opens set, mismatched `}` is O(1) and deep unwind charges work.
    opens = set(range(1_000))
    stack_fast = CountingStack([(-1, 0), *((idx, idx + 1) for idx in range(1_000))])
    w_stack = framework_detection._Work(50_000_000)
    for j in range(200):
        js_scan._advance_block_stack(
            stack_fast,
            1_000,
            2_000 + j,
            "OP",
            "}",
            mismatched,
            block_opens=opens,
            work=w_stack,
        )
    assert stack_fast.reads == 200
    assert len(stack_fast) == 1_001
    assert w_stack.spent == 0
    js_scan._advance_block_stack(
        stack_fast,
        1_000,
        3_000,
        "OP",
        "}",
        {3_000: 10},
        block_opens=opens,
        work=w_stack,
    )
    assert len(stack_fast) == 11
    assert 10 not in opens
    assert w_stack.spent == 990


def test_google_sdk_implied_keys_match_each_package_default_env_var() -> None:
    lc_google = (
        "import { ChatGoogleGenerativeAI } from '@langchain/google-genai';\n"
        "export const m = new ChatGoogleGenerativeAI({ model: 'gemini-2.0-flash' });\n"
    )
    ai_sdk_google = (
        "import { google } from '@ai-sdk/google';\n"
        "export const m = google('gemini-2.0-flash');\n"
    )
    ai_sdk_factory = (
        "import { createGoogleGenerativeAI } from '@ai-sdk/google';\n"
        "export const p = createGoogleGenerativeAI({});\n"
    )
    ai_sdk_keyed = (
        "import { createGoogleGenerativeAI } from '@ai-sdk/google';\n"
        "const google = createGoogleGenerativeAI({ apiKey: process.env.CUSTOM_G });\n"
        "export const m = google('gemini-2.0-flash');\n"
    )
    genai_sdk = (
        "import { GoogleGenAI } from '@google/genai';\n"
        "export const g = new GoogleGenAI({});\n"
    )
    generative_ai_sdk = (
        "import { GoogleGenerativeAI } from '@google/generative-ai';\n"
        "export const g = new GoogleGenerativeAI();\n"
    )

    assert js_scan.scan_js_file(lc_google.encode()).keys == ("GOOGLE_API_KEY",)
    assert js_scan.scan_js_file(ai_sdk_google.encode()).keys == (
        "GOOGLE_GENERATIVE_AI_API_KEY",
    )
    assert js_scan.scan_js_file(ai_sdk_factory.encode()).keys == (
        "GOOGLE_GENERATIVE_AI_API_KEY",
    )
    assert js_scan.scan_js_file(ai_sdk_keyed.encode()).keys == ()
    assert js_scan.scan_js_file(genai_sdk.encode()).keys == (
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
    )
    assert js_scan.scan_js_file(generative_ai_sdk.encode()).keys == (
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
    )


def test_omega_runtime_framework_and_define_tool_detection() -> None:
    src = (
        "import { agent, defineTool } from '@future-agi/omega-runtime';\n"
        "const getItem = defineTool({ name: 'get_item', description: 'Fetch item' });\n"
        "const submitDrafts = defineTool('submit_drafts', async () => {});\n"
        "const getDrafts = defineTool({ name: 'get_drafts' });\n"
        "const skipItem = defineTool({ name: 'skip_item' });\n"
        "const recall = defineTool({ name: 'recall' });\n"
        "export const bot = agent({\n"
        "  tools: [getItem, submitDrafts, getDrafts, skipItem, recall],\n"
        "});\n"
    )
    parsed = js_scan.scan_js_file(src.encode())
    assert ("omega", 7) in parsed.builds
    assert parsed.tools == (
        "get_drafts",
        "get_item",
        "recall",
        "skip_item",
        "submit_drafts",
    )
    fw_hits = js_scan.scan_js_framework(src.encode())
    assert ("omega", "builds") in fw_hits


def test_omega_runtime_agent_tools_array_and_object_fallback() -> None:
    arr_src = (
        "import { agent } from '@future-agi/omega-runtime';\n"
        "export const bot = agent({ tools: [get_item, submit_drafts] });\n"
    )
    obj_src = (
        "import { createAgent } from '@future-agi/omega-runtime';\n"
        "export const bot = createAgent({ tools: { get_item, submit_drafts: fn } });\n"
    )
    arr_parsed = js_scan.scan_js_file(arr_src.encode())
    assert ("omega", 2) in arr_parsed.builds
    assert arr_parsed.fallback_tools == ("get_item", "submit_drafts")

    obj_parsed = js_scan.scan_js_file(obj_src.encode())
    assert ("omega", 2) in obj_parsed.builds
    assert obj_parsed.fallback_tools == ("get_item", "submit_drafts")


def test_omega_runtime_package_json_framework_detection_and_document_title(
    tmp_path,
) -> None:
    import json

    from fi.alk.harness import framework_detection, scan_document

    agent_dir = tmp_path / "agents" / "social-post"
    agent_dir.mkdir(parents=True)
    (agent_dir / "package.json").write_text(
        json.dumps(
            {
                "name": "social-post-agent",
                "dependencies": {"@future-agi/omega-runtime": "^1.0.0"},
            }
        ),
        encoding="utf-8",
    )
    assert framework_detection._js_framework_from_package(agent_dir, tmp_path) == (
        "other",
        "omega",
    )

    sdk_dir = tmp_path / "omega-sdk"
    sdk_dir.mkdir()
    (sdk_dir / "package.json").write_text(
        json.dumps(
            {
                "name": "@future-agi/omega-runtime",
                "dependencies": {"@future-agi/omega-runtime": "^1.0.0"},
            }
        ),
        encoding="utf-8",
    )
    assert framework_detection._js_framework_from_package(sdk_dir, tmp_path) is None
    assert scan_document._FRAMEWORK_TITLES["omega"] == "Omega"


def test_omega_runtime_object_tools_ignores_spread_entries() -> None:
    spread_src = (
        "import { agent } from '@future-agi/omega-runtime';\n"
        "export const bot = agent({ tools: { ...sharedTools, get_item } });\n"
    )
    parsed = js_scan.scan_js_file(spread_src.encode())
    assert ("omega", 2) in parsed.builds
    assert parsed.fallback_tools == ("get_item",)


def test_omega_runtime_ts_ast_and_end_to_end_walk_and_framework_detection(
    tmp_path,
) -> None:
    import json
    import time

    from fi.alk.harness import framework_detection, scan_walk, ts_ast

    agent_dir = tmp_path / "agents" / "social-post"
    agent_dir.mkdir(parents=True)
    (agent_dir / "package.json").write_text(
        json.dumps(
            {
                "name": "social-post-agent",
                "dependencies": {
                    "@future-agi/omega-runtime": "^1.0.0",
                    "langchain": "^0.3.0",
                },
            }
        ),
        encoding="utf-8",
    )
    server_src = (
        "import { agent, defineTool } from '@future-agi/omega-runtime';\n"
        "import { createAgent } from 'langchain';\n"
        "const getItem = defineTool({ name: 'get_item' });\n"
        "const submitDrafts = defineTool('submit_drafts', async () => {});\n"
        "const getDrafts = defineTool({ name: 'get_drafts' });\n"
        "const skipItem = defineTool({ name: 'skip_item' });\n"
        "const recall = defineTool({ name: 'recall' });\n"
        "export const helper = createAgent({ model: 'gpt-4o' });\n"
        "export const bot = agent({\n"
        "  tools: [getItem, submitDrafts, getDrafts, skipItem, recall],\n"
        "});\n"
    )
    (agent_dir / "server.mjs").write_text(server_src, encoding="utf-8")

    # 1. Strict-static TS AST registers other:omega (and parses when tree-sitter is installed)
    assert any(
        fw == "other:omega"
        and "@future-agi/omega-runtime" in pkgs
        and "agent" in builders
        and "defineTool" in invokers
        for fw, pkgs, builders, invokers in ts_ast._TS_FRAMEWORK_BUILDERS
    )
    ts_res = ts_ast.analyze_ts_file(server_src.encode(), "agents/social-post/server.mjs")
    if ts_res.parsed_ok:
        assert any(fw == "other:omega" for fw, _ in ts_res.builds)
        folder_fws = ts_ast.scan_ts_folder_frameworks(agent_dir)
        assert "other:omega" in folder_fws

    # 2. End-to-end walk_repo finds the Omega agent and counts all 5 tools
    walk = scan_walk.walk_repo(tmp_path, deadline=time.monotonic() + 30.0)
    entries = {a.entry: a for a in walk.agents}
    assert "agents/social-post/server.mjs" in entries
    assert entries["agents/social-post/server.mjs"].tools == 5

    # 3. detect_framework_rich resolves omega superseding langchain
    rich = framework_detection.detect_framework_rich(agent_dir, repo_root=tmp_path)
    assert rich["framework"] == "omega" or rich["framework_label"] == "omega"
    assert rich["legacy"]["name"] == "other"
    assert rich["legacy"]["label"] == "omega"
    assert "langchain" in framework_detection._SUPERCEDES["omega"]
    assert "omega" in framework_detection._SPECIFICITY_ORDER
    assert framework_detection._FRAMEWORK_PACKAGES["omega"] == (
        "@future-agi/omega-runtime",
    )
