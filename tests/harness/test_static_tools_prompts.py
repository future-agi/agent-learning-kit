from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from fi.alk.harness import static_tools_prompts as stp
from fi.alk.harness.static_tools_prompts import (
    _load_tsconfig_paths,
    _strip_jsonc_comments,
    extract_tools_and_prompts,
)


def _write(root: Path, files: dict[str, str]) -> Path:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


def test_multifile_langgraph_nine_tools_deduped_and_excludes_tests_docs(
    tmp_path: Path,
) -> None:
    tool_defs = "\n\n".join(
        f"@tool\ndef payroll_tool_{i}(emp_id: str) -> str:\n"
        f'    """Payroll tool {i}."""\n'
        f'    return f"{i}:{{emp_id}}"\n'
        for i in range(1, 10)
    )
    repo = _write(
        tmp_path,
        {
            "agent.py": (
                "from langgraph.prebuilt import create_react_agent\n"
                "from langchain_openai import ChatOpenAI\n"
                "from src.tools.payroll import (\n"
                "    payroll_tool_1, payroll_tool_2, payroll_tool_3,\n"
                "    payroll_tool_4, payroll_tool_5, payroll_tool_6,\n"
                "    payroll_tool_7, payroll_tool_8, payroll_tool_9,\n"
                ")\n"
                "TOOLS = [\n"
                "    payroll_tool_1, payroll_tool_2, payroll_tool_3,\n"
                "    payroll_tool_4, payroll_tool_5, payroll_tool_6,\n"
                "    payroll_tool_7, payroll_tool_8, payroll_tool_9,\n"
                "]\n"
                'graph = create_react_agent(ChatOpenAI(), TOOLS, prompt="You are an HR payroll assistant.")\n'
            ),
            "src/tools/payroll.py": "from langchain_core.tools import tool\n\n"
            + tool_defs,
            "tests/test_tools.py": (
                "from langchain_core.tools import tool\n"
                "@tool\n"
                "def fake_test_tool(x: str) -> str:\n"
                "    return x\n"
            ),
            "fixtures/sample_tools.py": (
                "from langchain_core.tools import tool\n"
                "@tool\n"
                "def fake_fixture_tool(x: str) -> str:\n"
                "    return x\n"
            ),
            "docs/snippet.py": (
                "from langchain_core.tools import tool\n"
                "@tool\n"
                "def fake_doc_tool(x: str) -> str:\n"
                "    return x\n"
            ),
        },
    )

    result = extract_tools_and_prompts(repo, ["agent.py"], "langgraph", repo_root=repo)

    assert sorted(result["tool_names"]) == [f"payroll_tool_{i}" for i in range(1, 10)]
    assert len(result["tools"]) == 9
    assert result["prompt"]["has_prompt"] is True


def test_python_tool_patterns_decorators_classes_schemas_and_toolnode(
    tmp_path: Path,
) -> None:
    repo = _write(
        tmp_path,
        {
            "agent.py": (
                "from agents import Agent, function_tool\n"
                "from langchain_core.tools import BaseTool, StructuredTool\n"
                "from langgraph.prebuilt import ToolNode\n"
                "from pydantic import Field\n"
                "from tools_mod import lookup_invoice, plain_search\n\n"
                "@function_tool\n"
                "def check_status(order_id: str) -> str:\n"
                '    """Check status."""\n'
                "    return order_id\n\n"
                "@my_agent.tool\n"
                "def refund_payment(payment_id: str) -> str:\n"
                '    """Refund payment."""\n'
                "    return payment_id\n\n"
                "class CatalogSearchTool(BaseTool):\n"
                '    name: str = Field(default="catalog_search")\n'
                '    description: str = Field(default="Search catalog")\n'
                "    def _run(self, q: str) -> str:\n"
                "        return q\n\n"
                "async def async_notify(msg: str) -> str:\n"
                "    return msg\n\n"
                "notify_tool = StructuredTool.from_function(coroutine=async_notify)\n"
                "TOOL_MAP = {'search': plain_search, 'invoice': lookup_invoice}\n"
                "node = ToolNode(list(TOOL_MAP.values()))\n"
                'OPENAI_SCHEMAS = [{"type": "function", "function": {"name": "fetch_weather", "description": "Get weather", "parameters": {"type": "object"}}}]\n'
            ),
            "tools_mod.py": (
                "def lookup_invoice(inv_id: str) -> str:\n"
                "    return inv_id\n\n"
                "def plain_search(query: str) -> str:\n"
                "    return query\n"
            ),
            "tools.json": (
                '[{"type": "function", "function": {"name": "get_exchange_rate", "description": "FX rate"}}]'
            ),
        },
    )

    result = extract_tools_and_prompts(repo, ["agent.py"], "langgraph", repo_root=repo)
    names = set(result["tool_names"])

    assert {
        "check_status",
        "refund_payment",
        "catalog_search",
        "async_notify",
        "lookup_invoice",
        "plain_search",
        "fetch_weather",
        "get_exchange_rate",
    } <= names


def test_python_handoff_tools_supervisor_swarm_and_openai_handoffs(
    tmp_path: Path,
) -> None:
    repo = _write(
        tmp_path,
        {
            "supervisor_app.py": (
                "from langchain_core.tools import tool\n"
                "from langgraph.prebuilt import create_react_agent\n"
                "from langgraph_supervisor import create_supervisor\n"
                "from langgraph_swarm import create_handoff_tool\n"
                "from agents import Agent, handoff\n\n"
                "@tool\n"
                "def lookup_ticket(tid: str) -> str:\n"
                "    return tid\n\n"
                "def transfer_to_escalations(reason: str) -> str:\n"
                "    return reason\n\n"
                'handoff_shipping = create_handoff_tool(agent_name="shipping_desk")\n'
                'custom_handoff = create_handoff_tool(agent_name="returns", name="route_to_returns")\n'
                'billing_agent = create_react_agent(llm, [lookup_ticket], name="billing")\n'
                'tech_agent = create_react_agent(llm, [], name="tech_support")\n'
                "workflow = create_supervisor(agents=[billing_agent, tech_agent], model=llm)\n"
                'refund_agent = Agent(name="Refund Specialist")\n'
                'triage = Agent(name="Triage", handoffs=[refund_agent, handoff(tech_agent, tool_name_override="handoff_tech_override")])\n'
            ),
        },
    )

    result = extract_tools_and_prompts(
        repo, ["supervisor_app.py"], "langgraph", repo_root=repo
    )
    names = set(result["tool_names"])

    assert {
        "lookup_ticket",
        "transfer_to_escalations",
        "transfer_to_shipping_desk",
        "route_to_returns",
        "transfer_to_billing",
        "transfer_to_tech_support",
        "transfer_to_refund_specialist",
        "handoff_tech_override",
    } <= names


def test_python_create_swarm_fallback_and_explicit_dedupe(tmp_path: Path) -> None:
    bare_repo = _write(
        tmp_path / "bare",
        {
            "swarm.py": (
                "from langgraph.prebuilt import create_react_agent\n"
                "from langgraph_swarm import create_swarm\n"
                'alice = create_react_agent(llm, [], name="alice")\n'
                'bob = create_react_agent(llm, [], name="bob")\n'
                "app = create_swarm([alice, bob], default_active_agent='alice')\n"
            ),
        },
    )
    bare_res = extract_tools_and_prompts(
        bare_repo, ["swarm.py"], "langgraph", repo_root=bare_repo
    )
    assert set(bare_res["tool_names"]) == {"transfer_to_alice", "transfer_to_bob"}

    explicit_repo = _write(
        tmp_path / "explicit",
        {
            "swarm.py": (
                "from langgraph.prebuilt import create_react_agent\n"
                "from langgraph_swarm import create_handoff_tool, create_swarm\n"
                'to_bob = create_handoff_tool(agent_name="bob")\n'
                'alice = create_react_agent(llm, [to_bob], name="alice")\n'
                'bob = create_react_agent(llm, [], name="bob")\n'
                "app = create_swarm([alice, bob], default_active_agent='alice')\n"
            ),
        },
    )
    exp_res = extract_tools_and_prompts(
        explicit_repo, ["swarm.py"], "langgraph", repo_root=explicit_repo
    )
    assert exp_res["tool_names"] == ["transfer_to_bob"]


@pytest.mark.parametrize(
    "disable_ts", [False, True], ids=["with-tree-sitter", "no-tree-sitter"]
)
def test_js_tools_omega_and_handoffs_with_and_without_tree_sitter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, disable_ts: bool
) -> None:
    if disable_ts:
        monkeypatch.setattr(stp, "_get_ts_parser", lambda _ext: None)

    repo = _write(
        tmp_path,
        {
            "src/agent.ts": (
                "import { tool } from '@langchain/core/tools';\n"
                "import { DynamicStructuredTool } from '@langchain/core/tools';\n"
                "import { createSupervisor } from '@langchain/langgraph-supervisor';\n"
                "import { createHandoffTool } from '@langchain/langgraph-swarm';\n"
                "import { Agent, handoff } from '@openai/agents';\n\n"
                "const getWeather = tool(async ({ city }) => city, {\n"
                '  name: "get_weather",\n'
                '  description: "Fetch weather",\n'
                "});\n\n"
                "const calcTax = new DynamicStructuredTool({\n"
                '  name: "calculate_tax",\n'
                '  description: "Calculate sales tax",\n'
                "  func: async () => '0',\n"
                "});\n\n"
                "const omegaLookup = defineOmegaTool({\n"
                '  name: "omega_order_lookup",\n'
                '  description: "Lookup order in Omega",\n'
                "});\n\n"
                "const omegaObj = {\n"
                '  name: "omega_inventory_check",\n'
                '  description: "Check stock",\n'
                "  parameters: { type: 'object' },\n"
                "  handler: async () => ({}),\n"
                "};\n\n"
                'const toBilling = createHandoffTool({ agentName: "billing" });\n'
                'const salesAgent = new Agent({ name: "Sales Desk" });\n'
                "const sup = createSupervisor({ agents: [salesAgent] });\n"
                'const supportAgent = new Agent({ name: "Support Desk" });\n'
                "const triage = new Agent({ name: 'Triage', handoffs: [supportAgent] });\n"
            ),
        },
    )

    result = extract_tools_and_prompts(
        repo, ["src/agent.ts"], "langchain", repo_root=repo
    )
    names = set(result["tool_names"])

    assert {
        "get_weather",
        "calculate_tax",
        "omega_order_lookup",
        "omega_inventory_check",
        "transfer_to_billing",
        "transfer_to_sales_desk",
        "transfer_to_support_desk",
    } <= names
    assert "Sales Desk" not in names
    assert "Support Desk" not in names
    assert "Triage" not in names


def test_tsconfig_jsonc_preserves_nextjs_at_star_alias_and_urls(tmp_path: Path) -> None:
    tsconfig_raw = """{
  // Next.js path alias config
  "compilerOptions": {
    "baseUrl": ".",
    /* Block comment before paths */
    "paths": {
      "@/*": ["./src/*"], // inline comment after alias
      "~/*": ["./lib/*"],
    },
    "customUrl": "https://example.com/schema/*keep*/",
  },
}
"""
    cleaned = _strip_jsonc_comments(tsconfig_raw)
    assert '"@/*": ["./src/*"]' in cleaned
    assert '"https://example.com/schema/*keep*/"' in cleaned
    assert "Block comment" not in cleaned
    assert "inline comment" not in cleaned

    repo = _write(tmp_path, {"tsconfig.json": tsconfig_raw})
    aliases = _load_tsconfig_paths(repo.resolve(), repo.resolve())
    assert ("@/", ["src"]) in aliases
    assert ("~/", ["lib"]) in aliases


def test_exclude_subfolders_prevents_monorepo_tool_leakage(tmp_path: Path) -> None:
    repo = _write(
        tmp_path,
        {
            "main.py": (
                "from langchain_core.tools import tool\n"
                "@tool\n"
                "def root_tool(x: str) -> str:\n"
                "    return x\n"
            ),
            "sub_agent/agent.py": (
                "from langchain_core.tools import tool\n"
                "@tool\n"
                "def child_only_tool(x: str) -> str:\n"
                "    return x\n"
            ),
        },
    )

    result = extract_tools_and_prompts(
        repo,
        ["main.py"],
        "langgraph",
        repo_root=repo,
        exclude_subfolders=("sub_agent",),
    )

    assert result["tool_names"] == ["root_tool"]


def test_prompt_extraction_never_leaks_dotenv_or_symlinks(tmp_path: Path) -> None:
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_secret = outside_dir / "secret.txt"
    outside_secret.write_text(
        "OUTSIDE_SECRET_VALUE=top-secret-outside-prompt-text-12345",
        encoding="utf-8",
    )

    repo = _write(
        tmp_path / "repo",
        {
            ".env": "OPENAI_API_KEY=sk-live-secret-dotenv-value-99999\nDB_PASSWORD=supersecret\n",
            "prompts/real.md": "You are a real prompt loaded safely from disk for customers.",
            "agent.py": (
                "from langchain_openai import ChatOpenAI\n"
                "def build_system_prompt():\n"
                '    with open(".env") as f:\n'
                "        _ = f.read()\n"
                '    return "You are a helpful support assistant for billing inquiries."\n'
                "def load_env_directly():\n"
                '    with open(".env") as f:\n'
                "        return f.read()\n"
                "def load_real_prompt():\n"
                '    with open("prompts/real.md") as f:\n'
                "        return f.read()\n"
                "llm = ChatOpenAI()\n"
                "llm.invoke([\n"
                '    {"role": "system", "content": build_system_prompt()},\n'
                '    {"role": "system", "content": load_env_directly()},\n'
                '    {"role": "system", "content": load_real_prompt()},\n'
                "])\n"
            ),
        },
    )
    os.symlink("../.env", repo / "prompts" / "system.txt")
    os.symlink(str(outside_secret), repo / "prompts" / "outside.md")

    result = extract_tools_and_prompts(repo, ["agent.py"], "langchain", repo_root=repo)
    prompt = result["prompt"]

    assert prompt["has_prompt"] is True
    assert "helpful support assistant" in prompt["prompt_text"]
    assert "real prompt loaded safely" in prompt["prompt_text"]
    assert "sk-live-secret-dotenv-value" not in prompt["prompt_text"]
    assert "supersecret" not in prompt["prompt_text"]
    assert "OUTSIDE_SECRET_VALUE" not in prompt["prompt_text"]
    assert all(".env" not in pf for pf in prompt["prompt_files"])
    assert "prompts/system.txt" not in prompt["prompt_files"]
    assert "prompts/outside.md" not in prompt["prompt_files"]


def test_exclude_subfolders_blocks_candidate_entrypoints(tmp_path: Path) -> None:
    repo = _write(
        tmp_path,
        {
            "main.py": (
                "from langchain_core.tools import tool\n"
                "@tool\n"
                "def root_tool(x: str) -> str:\n"
                "    return x\n"
            ),
            "child_agent/agent.py": (
                "from langchain_core.tools import tool\n"
                "@tool\n"
                "def leaked_child_tool(x: str) -> str:\n"
                "    return x\n"
            ),
        },
    )

    result = extract_tools_and_prompts(
        repo,
        ["main.py"],
        "langgraph",
        repo_root=repo,
        candidate_entrypoints=["child_agent/agent.py"],
        exclude_subfolders=("child_agent",),
    )

    assert result["tool_names"] == ["root_tool"]


def test_js_ts_default_install_prompts_without_tree_sitter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(stp, "tree_sitter", None)
    monkeypatch.setattr(stp, "_TS_LANGUAGES", {})

    inline_repo = _write(
        tmp_path / "inline_app",
        {
            "app/api/chat/route.ts": (
                "import { streamText } from 'ai';\n"
                "export async function POST(req: Request) {\n"
                "  return streamText({\n"
                "    model,\n"
                "    system: `You are a thorough research assistant who cites every source accurately.`,\n"
                "    messages: [],\n"
                "  });\n"
                "}\n"
            ),
        },
    )
    inline_res = extract_tools_and_prompts(
        inline_repo, ["app/api/chat/route.ts"], "vercel_ai", repo_root=inline_repo
    )
    assert inline_res["prompt"]["has_prompt"] is True
    assert "thorough research assistant" in inline_res["prompt"]["prompt_text"]

    dynamic_repo = _write(
        tmp_path / "dynamic_app",
        {
            "app/api/chat/route.ts": (
                "import { streamText } from 'ai';\n"
                "export async function POST(req: Request) {\n"
                "  return streamText({\n"
                "    model,\n"
                "    system: buildDynamicPrompt(req),\n"
                "    messages: [],\n"
                "  });\n"
                "}\n"
            ),
        },
    )
    dynamic_res = extract_tools_and_prompts(
        dynamic_repo, ["app/api/chat/route.ts"], "vercel_ai", repo_root=dynamic_repo
    )
    assert not (
        dynamic_res["prompt"]["has_prompt"] is False
        and dynamic_res["prompt"]["confidence"] == "high"
    )


def test_linear_regexes_deep_ast_and_fresh_ts_parsers(tmp_path: Path) -> None:
    t0 = time.monotonic()
    assert stp._STRONG_PERSONA_RE.search("\n" * 6000 + ". " * 6000 + "end") is None
    assert len(stp._PLACEHOLDER_STRIP_RE.sub("", "{" * 6000)) == 6000
    assert stp._strip_jsonc_comments("/*" + "*" * 6000) == ""
    assert stp._strip_js_comments_keep_lines("/*" + "*" * 6000) == ""
    assert time.monotonic() - t0 < 0.5

    deep_expr = " + ".join('"a"' for _ in range(400))
    repo = _write(
        tmp_path,
        {
            "agent.py": (
                "from langchain_openai import ChatOpenAI\n"
                f"SYSTEM_PROMPT = {deep_expr}\n"
                "llm = ChatOpenAI()\n"
            ),
        },
    )
    res = extract_tools_and_prompts(repo, ["agent.py"], "langchain", repo_root=repo)
    assert isinstance(res["tools"], list)

    if stp.tree_sitter is not None:
        p1 = stp._get_ts_parser(".ts")
        p2 = stp._get_ts_parser(".ts")
        assert p1 is not None and p2 is not None
        assert p1 is not p2


def test_budget_expiry_marks_budget_expired_and_low_confidence(
    tmp_path: Path,
) -> None:
    repo = _write(
        tmp_path,
        {
            "agent.py": (
                "from langchain_core.tools import tool\n"
                "from langgraph.graph import StateGraph\n"
                "@tool\n"
                "def lookup(q: str) -> str:\n"
                "    return q\n"
                "graph = StateGraph(dict).compile()\n"
            ),
        },
    )

    res = extract_tools_and_prompts(
        repo, ["agent.py"], "langgraph", repo_root=repo, budget_seconds=0.0
    )

    assert res["budget_expired"] is True
    assert res["tools"] == []
    assert res["tools_confidence"] == "low"
