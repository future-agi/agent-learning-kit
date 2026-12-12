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
            "import { StateGraph as f } from '@langchain/langgraph';\n"
            + "f(1, " * n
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
