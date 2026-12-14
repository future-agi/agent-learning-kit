from __future__ import annotations

import inspect
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness import static_analyzer as sa
from fi.alk.harness import static_fallback_llm as sfl
from fi.alk.harness.ts_ast import (
    _strip_jsonc,
    load_tsconfig_paths,
    resolve_ts_import,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _write_files(root: Path, files: dict[str, str]) -> Path:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


def test_missing_target_returns_low_confidence_warn_not_block(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist"
    result = sa.analyze_target(missing)

    assert result["agent_found"] is False
    assert result["agent_confidence"] == "low"
    assert result["confidence"] == "low"
    assert result["framework_confidence"] == "low"
    assert result["tools_confidence"] == "low"
    assert result["prompt"]["confidence"] == "low"
    assert result["env_vars"]["confidence"] == "low"
    assert result["run_mode"]["confidence"] == "low"
    assert result["verdict"] == "warn"
    assert result["target_unreadable"] is True
    assert result["_analyzer_unavailable"] is True
    assert isinstance(result["error"], str)
    assert result["error"].startswith("target_not_found:")
    assert result["llm_fallback"]["triggered"] is False
    assert result["llm_fallback"]["skipped_reason"] == "target_unreadable"


def test_file_path_target_returns_low_confidence_warn_not_block(
    tmp_path: Path,
) -> None:
    file_target = tmp_path / "agent.py"
    file_target.write_text("print('hello')\n", encoding="utf-8")

    result = sa.analyze_target(file_target)

    assert result["agent_found"] is False
    assert result["agent_confidence"] == "low"
    assert result["confidence"] == "low"
    assert result["verdict"] == "warn"
    assert result["target_unreadable"] is True
    assert result["_analyzer_unavailable"] is True
    assert isinstance(result["error"], str)
    assert result["error"].startswith("target_not_directory:")


def test_missing_subfolder_returns_low_confidence_warn_not_block(
    tmp_path: Path,
) -> None:
    _write_files(tmp_path, {"README.md": "# Repo\n"})

    result = sa.analyze_target(tmp_path, subfolder="missing_agent")

    assert result["agent_found"] is False
    assert result["confidence"] == "low"
    assert result["verdict"] == "warn"
    assert result["target_unreadable"] is True
    assert isinstance(result["error"], str)
    assert result["error"].startswith("target_not_found:")


def test_subfolder_traversal_returns_low_confidence_warn_not_block(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    result = sa.analyze_target(repo, subfolder="../escape")

    assert result["agent_found"] is False
    assert result["confidence"] == "low"
    assert result["verdict"] == "warn"
    assert result["target_unreadable"] is True
    assert isinstance(result["error"], str)
    assert result["error"].startswith("target_unreadable:")


def test_pre_resolved_subfolder_target_scans_cleanly(tmp_path: Path) -> None:
    _write_files(
        tmp_path,
        {
            "agents/bot/requirements.txt": "langgraph>=0.2\nlangchain-openai>=0.2\nfastapi>=0.115\nuvicorn>=0.30\n",
            "agents/bot/app.py": (
                "import os\n"
                "from fastapi import FastAPI\n"
                "from langchain_core.tools import tool\n"
                "from langchain_openai import ChatOpenAI\n"
                "from langgraph.graph import StateGraph\n\n"
                'SYSTEM_PROMPT = "You are a helpful support assistant."\n'
                'OPENAI_API_KEY = os.environ["OPENAI_API_KEY"]\n\n'
                "@tool\n"
                "def lookup_order(order_id: str) -> str:\n"
                '    """Look up an order status."""\n'
                "    return order_id\n\n"
                "llm = ChatOpenAI(model='gpt-4o-mini', api_key=OPENAI_API_KEY).bind_tools([lookup_order])\n"
                "graph = StateGraph(dict).compile()\n"
                "app = FastAPI()\n"
            ),
        },
    )

    result = sa.analyze_target(
        tmp_path / "agents" / "bot",
        repo_root=tmp_path,
        subfolder="agents/bot",
    )

    assert result["error"] is None
    assert result["target_unreadable"] is False
    assert result["agent_found"] is True
    assert result["entrypoints"] == ["app.py"]
    assert result["framework"] == "langgraph"


def test_strip_jsonc_preserves_nextjs_aliases_urls_and_escapes() -> None:
    raw = """{
      // Top-level schema URL with // inside a string literal
      "$schema": "https://json.schemastore.org/tsconfig",
      /* Multi-line block comment
         mentioning "@/*" and http://example.com
      */
      "compilerOptions": {
        "baseUrl": ".",
        "paths": {
          "@/*": ["./src/*"], // Next.js root alias with /* inside string
          "@components/*": ["./src/components/*"], /* inline block comment */
        },
        "customNote": "keep \\" // /* inside string, }",
      },
    }"""

    parsed = json.loads(_strip_jsonc(raw))

    assert parsed["$schema"] == "https://json.schemastore.org/tsconfig"
    assert parsed["compilerOptions"]["paths"]["@/*"] == ["./src/*"]
    assert parsed["compilerOptions"]["paths"]["@components/*"] == ["./src/components/*"]
    assert parsed["compilerOptions"]["customNote"] == 'keep " // /* inside string, }'


def test_load_tsconfig_paths_nextjs_alias_and_import_resolution(
    tmp_path: Path,
) -> None:
    _write_files(
        tmp_path,
        {
            "tsconfig.json": """{
  // Next.js TypeScript config
  "$schema": "https://json.schemastore.org/tsconfig",
  "compilerOptions": {
    "target": "ES2022",
    /* Path aliases using Next.js @/* syntax */
    "baseUrl": ".",
    "paths": {
      "@/*": ["./src/*"],
      "@lib/*": ["./src/lib/*"], // trailing comma
    },
  },
}
""",
        },
    )

    base_url, paths_map = load_tsconfig_paths(tmp_path)

    assert base_url == "."
    assert paths_map == {
        "@/*": ("./src/*",),
        "@lib/*": ("./src/lib/*",),
    }

    known_files = {
        "src/app/api/chat/route.ts",
        "src/lib/agent.ts",
        "src/lib/tools.ts",
    }
    assert (
        resolve_ts_import(
            "src/app/api/chat/route.ts",
            "@/lib/agent",
            known_files,
            base_url=base_url,
            paths_map=paths_map,
        )
        == "src/lib/agent.ts"
    )
    assert (
        resolve_ts_import(
            "src/app/api/chat/route.ts",
            "@lib/tools",
            known_files,
            base_url=base_url,
            paths_map=paths_map,
        )
        == "src/lib/tools.ts"
    )


def test_analyze_target_nextjs_ts_agent_with_at_alias_tsconfig(
    tmp_path: Path,
) -> None:
    _write_files(
        tmp_path,
        {
            "package.json": json.dumps(
                {
                    "name": "nextjs-support-agent",
                    "private": True,
                    "scripts": {"dev": "next dev", "start": "next start"},
                    "dependencies": {
                        "next": "15.1.0",
                        "react": "19.0.0",
                        "ai": "^4.1.0",
                        "@ai-sdk/openai": "^1.1.0",
                        "zod": "^3.24.0",
                    },
                }
            ),
            "tsconfig.json": """{
  // Next.js compiler options
  "$schema": "https://json.schemastore.org/tsconfig",
  "compilerOptions": {
    "baseUrl": ".",
    /* Preserve @/* glob strings */
    "paths": {
      "@/*": ["./src/*"],
    },
  },
}
""",
            "src/lib/tools.ts": (
                "import { tool } from 'ai';\n"
                "import { z } from 'zod';\n\n"
                "export const weatherTool = tool({\n"
                "  description: 'Fetch weather forecast for a city',\n"
                "  parameters: z.object({ city: z.string() }),\n"
                "  execute: async ({ city }) => ({ city, tempC: 22 }),\n"
                "});\n"
            ),
            "src/app/api/chat/route.ts": (
                "import { streamText } from 'ai';\n"
                "import { openai } from '@ai-sdk/openai';\n"
                "import { weatherTool } from '@/lib/tools';\n\n"
                "export const SYSTEM_PROMPT = 'You are a helpful Next.js weather assistant.';\n\n"
                "export async function POST(req: Request) {\n"
                "  const { messages } = await req.json();\n"
                "  const result = await streamText({\n"
                "    model: openai('gpt-4o-mini'),\n"
                "    system: SYSTEM_PROMPT,\n"
                "    messages,\n"
                "    tools: { getWeather: weatherTool },\n"
                "    maxSteps: 5,\n"
                "  });\n"
                "  return result.toDataStreamResponse();\n"
                "}\n"
            ),
        },
    )

    result = sa.analyze_target(tmp_path)

    assert result["error"] is None
    assert result["target_unreadable"] is False
    assert result["agent_found"] is True
    assert result["framework"] == "vercel_ai"
    assert "src/app/api/chat/route.ts" in result["entrypoints"]
    assert result["run_mode"]["mode"] == "http_server"
    assert result["llm_fallback"]["triggered"] is False
    assert result["llm_fallback"]["skipped_reason"] == "disabled"


def test_real_python_langgraph_http_agent_passes(tmp_path: Path) -> None:
    _write_files(
        tmp_path,
        {
            "pyproject.toml": (
                '[project]\nname = "support-agent"\nversion = "0.1.0"\n'
                'dependencies = ["langgraph>=0.2", "langchain-openai>=0.2", "fastapi>=0.115", "uvicorn>=0.30"]\n'
            ),
            "uv.lock": "version = 1\n",
            "app.py": (
                "import os\n"
                "from fastapi import FastAPI\n"
                "import uvicorn\n"
                "from langchain_core.tools import tool\n"
                "from langchain_openai import ChatOpenAI\n"
                "from langgraph.graph import StateGraph\n\n"
                'SYSTEM_PROMPT = "You are a customer support agent who resolves billing tickets."\n\n'
                "@tool\n"
                "def check_invoice(invoice_id: str) -> str:\n"
                '    """Look up an invoice."""\n'
                "    return invoice_id\n\n"
                'api_key = os.environ["OPENAI_API_KEY"]\n'
                "model = ChatOpenAI(model='gpt-4o-mini', api_key=api_key).bind_tools([check_invoice])\n"
                "builder = StateGraph(dict)\n"
                "graph = builder.compile()\n"
                "app = FastAPI()\n\n"
                "@app.post('/chat')\n"
                "def chat(payload: dict) -> dict:\n"
                "    return graph.invoke(payload)\n\n"
                'if __name__ == "__main__":\n'
                '    uvicorn.run(app, host="0.0.0.0", port=8000)\n'
            ),
        },
    )

    result = sa.analyze_target(tmp_path)

    assert result["error"] is None
    assert result["target_unreadable"] is False
    assert result["agent_found"] is True
    assert result["entrypoints"] == ["app.py"]
    assert result["framework"] == "langgraph"
    assert result["run_mode"]["mode"] == "http_server"
    assert "check_invoice" in result["tool_names"]
    assert result["prompt"]["has_prompt"] is True
    assert "OPENAI_API_KEY" in result["env_vars"]["required"]
    assert result["verdict"] == "pass"
    assert result["llm_fallback"]["triggered"] is False
    assert result["llm_fallback"]["skipped_reason"] == "disabled"


def test_real_python_openai_agents_cli_detects_cli_mode(tmp_path: Path) -> None:
    _write_files(
        tmp_path,
        {
            "requirements.txt": "openai-agents>=0.0.15\n",
            "main.py": (
                "import asyncio\n"
                "import os\n"
                "from agents import Agent, Runner, function_tool\n\n"
                "@function_tool\n"
                "def search_kb(query: str) -> str:\n"
                '    """Search internal knowledge base."""\n'
                "    return query\n\n"
                "agent = Agent(\n"
                '    name="SupportBot",\n'
                '    instructions="You answer user product questions accurately.",\n'
                "    tools=[search_kb],\n"
                ")\n\n"
                "async def main() -> None:\n"
                '    _ = os.environ["OPENAI_API_KEY"]\n'
                '    await Runner.run(agent, "Hello")\n\n'
                'if __name__ == "__main__":\n'
                "    asyncio.run(main())\n"
            ),
        },
    )

    result = sa.analyze_target(tmp_path)

    assert result["error"] is None
    assert result["agent_found"] is True
    assert result["entrypoints"] == ["main.py"]
    assert result["framework"] == "openai_agents"
    assert result["run_mode"]["mode"] == "cli"
    assert "search_kb" in result["tool_names"]
    assert result["verdict"] == "pass"


def test_non_agent_plain_python_library_blocks(tmp_path: Path) -> None:
    _write_files(
        tmp_path,
        {
            "pyproject.toml": (
                '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
                '[project]\nname = "math-utils"\nversion = "1.0.0"\ndependencies = []\n'
            ),
            "src/math_utils/__init__.py": "from .calc import add\n__all__ = ['add']\n",
            "src/math_utils/calc.py": "def add(a: int, b: int) -> int:\n    return a + b\n",
        },
    )

    result = sa.analyze_target(tmp_path)

    assert result["error"] is None
    assert result["target_unreadable"] is False
    assert result["agent_found"] is False
    assert result["agent_confidence"] == "high"
    assert result["framework"] == "none"
    assert result["entrypoints"] == []
    assert result["verdict"] == "block"


def test_non_agent_pure_mcp_server_blocks(tmp_path: Path) -> None:
    _write_files(
        tmp_path,
        {
            "pyproject.toml": (
                '[project]\nname = "notes-mcp"\nversion = "0.1.0"\ndependencies = ["mcp>=1.2"]\n'
            ),
            "server.py": (
                "from mcp.server.fastmcp import FastMCP\n\n"
                'mcp = FastMCP("notes")\n\n'
                "@mcp.tool()\n"
                "def list_notes() -> list[str]:\n"
                '    return ["note-1"]\n\n'
                'if __name__ == "__main__":\n'
                "    mcp.run()\n"
            ),
        },
    )

    result = sa.analyze_target(tmp_path)

    assert result["error"] is None
    assert result["agent_found"] is False
    assert result["verdict"] == "block"


def test_prebuild_verdict_warn_on_borderline_llm_signals_without_agent(
    tmp_path: Path,
) -> None:
    _write_files(
        tmp_path,
        {
            "requirements.txt": "openai>=1.50.0\n",
            "helper.py": (
                "import openai\n\n"
                "def format_prompt(text: str) -> str:\n"
                "    return f'{openai.__name__}: {text}'\n"
            ),
        },
    )

    result = sa.analyze_target(tmp_path)

    assert result["error"] is None
    assert result["agent_found"] is False
    assert result["has_llm_or_agent_signals"] is True
    assert result["agent_confidence"] == "low"
    assert result["verdict"] == "warn"


def test_prebuild_verdict_warn_on_library_mode_agent(tmp_path: Path) -> None:
    _write_files(
        tmp_path,
        {
            "pkg/__init__.py": (
                "from langchain_openai import ChatOpenAI\n"
                "from langgraph.graph import StateGraph\n\n"
                "llm = ChatOpenAI(model='gpt-4o-mini')\n"
                "builder = StateGraph(dict)\n"
                "builder.add_node('chat', lambda s: {'reply': llm.invoke(s['q'])})\n"
                "agent = builder.compile()\n"
            ),
        },
    )

    result = sa.analyze_target(tmp_path)

    assert result["error"] is None
    assert result["agent_found"] is True
    assert result["run_mode"]["mode"] == "library"
    assert result["verdict"] == "warn"


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (
            {
                "agent_found": True,
                "agent_confidence": "high",
                "framework": "langgraph",
                "framework_confidence": "high",
                "borderline_agent": False,
                "truncated": False,
                "run_mode": {
                    "mode": "http_server",
                    "confidence": "high",
                    "runtime_warnings": [{"code": "missing_lockfile"}],
                    "runtime_blocks": [],
                },
            },
            "pass",
        ),
        (
            {
                "agent_found": False,
                "agent_confidence": "low",
                "error": "target_not_found: /nope",
                "target_unreadable": True,
                "has_llm_or_agent_signals": False,
                "run_mode": {
                    "mode": "none",
                    "runtime_warnings": [],
                    "runtime_blocks": [],
                },
            },
            "warn",
        ),
        (
            {
                "agent_found": True,
                "agent_confidence": "high",
                "framework": "langgraph",
                "framework_confidence": "high",
                "borderline_agent": False,
                "truncated": False,
                "run_mode": {
                    "mode": "http_server",
                    "confidence": "high",
                    "runtime_warnings": [{"code": "gpu_cuda_required"}],
                    "runtime_blocks": [],
                },
            },
            "warn",
        ),
        (
            {
                "agent_found": False,
                "agent_confidence": "high",
                "has_llm_or_agent_signals": False,
                "structural_negative_reason": "",
                "run_mode": {
                    "mode": "none",
                    "runtime_warnings": [],
                    "runtime_blocks": [],
                },
            },
            "block",
        ),
        (
            {
                "agent_found": False,
                "agent_confidence": "high",
                "has_llm_or_agent_signals": True,
                "structural_negative_reason": "published_library_sdk",
                "run_mode": {
                    "mode": "none",
                    "runtime_warnings": [],
                    "runtime_blocks": [],
                },
            },
            "block",
        ),
        (
            {
                "agent_found": False,
                "agent_confidence": "high",
                "has_llm_or_agent_signals": True,
                "structural_negative_reason": "",
                "llm_fallback": {
                    "triggered": True,
                    "error": None,
                    "non_agent_reason": "single_shot_utility",
                },
                "run_mode": {
                    "mode": "none",
                    "runtime_warnings": [],
                    "runtime_blocks": [],
                },
            },
            "block",
        ),
        (
            {
                "agent_found": False,
                "agent_confidence": "low",
                "has_llm_or_agent_signals": True,
                "structural_negative_reason": "",
                "run_mode": {
                    "mode": "none",
                    "runtime_warnings": [],
                    "runtime_blocks": [],
                },
            },
            "warn",
        ),
    ],
)
def test_compute_prebuild_verdict_matrix(
    payload: dict[str, Any], expected: str
) -> None:
    assert sa._compute_prebuild_verdict(payload) == expected


def test_analyze_target_defaults_llm_fallback_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sig = inspect.signature(sa.analyze_target)
    assert sig.parameters["use_llm_fallback"].default is False
    assert sig.parameters["allow_llm"].default is None

    _write_files(
        tmp_path,
        {
            "requirements.txt": "openai>=1.50\n",
            "helper.py": "import openai\n",
        },
    )
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-should-not-be-used")

    called = False

    def _boom(*args: Any, **kwargs: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        nonlocal called
        called = True
        raise AssertionError("LLM fallback must stay OFF by default")

    monkeypatch.setattr(sfl, "maybe_refine_with_llm", _boom)

    result = sa.analyze_target(tmp_path)

    assert called is False
    assert result["llm_fallback"]["triggered"] is False
    assert result["llm_fallback"]["skipped_reason"] == "disabled"


def test_analyze_target_opt_in_flags_invoke_llm_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_files(
        tmp_path,
        {
            "requirements.txt": "openai>=1.50\n",
            "helper.py": "import openai\n",
        },
    )
    calls: list[dict[str, Any]] = []

    def _fake_refine(
        target_dir: Path,
        static_result: dict[str, Any],
        *,
        repo_root: Path | None = None,
        enabled: bool = False,
        model: str | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        calls.append({"enabled": enabled, "model": model})
        return static_result, {
            "triggered": True,
            "reasons": ["borderline_negative_agent"],
            "model": model or "claude-haiku-5-5",
            "input_tokens": 100,
            "output_tokens": 50,
            "total_tokens": 150,
            "cost_usd": 0.0001,
            "fields_refined": [],
            "skipped_reason": "",
            "error": None,
        }

    monkeypatch.setattr(sfl, "maybe_refine_with_llm", _fake_refine)

    res_a = sa.analyze_target(
        tmp_path, use_llm_fallback=True, llm_model="claude-haiku-5-5"
    )
    res_b = sa.analyze_target(tmp_path, allow_llm=True)

    assert len(calls) == 2
    assert calls[0] == {"enabled": True, "model": "claude-haiku-5-5"}
    assert calls[1] == {"enabled": True, "model": None}
    assert res_a["llm_fallback"]["triggered"] is True
    assert res_b["llm_fallback"]["triggered"] is True


def test_pyproject_declares_scan_static_and_scan_llm_extras() -> None:
    tomllib = pytest.importorskip("tomllib")
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    extras = data["project"]["optional-dependencies"]

    assert "scan-static" in extras
    assert "scan-llm" in extras

    static_names = {
        req.split(";")[0]
        .split(">=")[0]
        .split("==")[0]
        .split("<")[0]
        .split("[")[0]
        .strip()
        .lower()
        for req in extras["scan-static"]
    }
    expected_static = {
        "tree-sitter",
        "tree-sitter-python",
        "tree-sitter-javascript",
        "tree-sitter-typescript",
        "dockerfile-parse",
        "pip-requirements-parser",
        "python-dotenv",
        "pyyaml",
    }
    assert expected_static <= static_names

    llm_names = {
        req.split(";")[0]
        .split(">=")[0]
        .split("==")[0]
        .split("<")[0]
        .split("[")[0]
        .strip()
        .lower()
        for req in extras["scan-llm"]
    }
    assert "anthropic" in llm_names

    for existing_extra in (
        "all",
        "livekit",
        "langchain",
        "harness-ui",
        "harness-stores",
        "documents",
    ):
        assert existing_extra in extras


def test_cold_import_without_optional_scan_packages(tmp_path: Path) -> None:
    _write_files(
        tmp_path,
        {
            "requirements.txt": "langgraph>=0.2\n",
            "app.py": (
                "from langgraph.graph import StateGraph\n"
                "graph = StateGraph(dict).compile()\n"
            ),
        },
    )
    script = (
        "import sys\n"
        "from pathlib import Path\n"
        "BLOCKED = {'tree_sitter', 'tree_sitter_python', 'tree_sitter_javascript', "
        "'tree_sitter_typescript', 'dockerfile_parse', 'anthropic'}\n"
        "class _Blocker:\n"
        "    def find_spec(self, fullname, path, target=None):\n"
        "        if fullname.split('.')[0] in BLOCKED:\n"
        "            raise ImportError(f'blocked {fullname}')\n"
        "        return None\n"
        "sys.meta_path.insert(0, _Blocker())\n"
        "from fi.alk.harness import static_analyzer, static_fallback_llm, ts_ast\n"
        "assert static_fallback_llm.anthropic is None\n"
        f"missing = static_analyzer.analyze_target(Path({str(tmp_path / 'nope')!r}))\n"
        "assert missing['verdict'] == 'warn' and missing['confidence'] == 'low'\n"
        f"ok = static_analyzer.analyze_target(Path({str(tmp_path)!r}))\n"
        "assert ok['agent_found'] is True\n"
        "assert ok['llm_fallback']['triggered'] is False\n"
    )
    env = {
        **os.environ,
        "PYTHONPATH": str(REPO_ROOT / "src"),
    }
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
