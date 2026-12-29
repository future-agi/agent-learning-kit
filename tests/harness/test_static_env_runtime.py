from __future__ import annotations

import json
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from fi.alk.harness import static_env_runtime as ser
from fi.alk.harness.scan_walk import walk_repo
from fi.alk.harness.static_env_runtime import (
    analyze_env_and_runtime,
    analyze_env_vars,
)

GRAPH = "from langgraph.graph import StateGraph\nStateGraph(dict)\n"


def _write(folder: Path, files: dict[str, str]) -> None:
    for relative, content in files.items():
        path = folder / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


@pytest.mark.parametrize(
    ("code", "expected_required"),
    [
        ("x = os.getenv('STRIPE_API_KEY')\n", ()),
        ("x = os.getenv('MAYBE_KEY')\n", ()),
        ("x = os.environ['DB_HOST']\n", ("DB_HOST",)),
        (
            (
                "def connect():\n"
                "    try:\n"
                "        return connect_db(host=os.environ['DB_HOST'])\n"
                "    except Exception:\n"
                "        return None\n"
            ),
            ("DB_HOST",),
        ),
        (
            (
                "try:\n"
                "    x = os.environ['OPT_KEY']\n"
                "except KeyError:\n"
                "    x = 'fallback'\n"
            ),
            (),
        ),
        (
            (
                "try:\n"
                "    x = os.environ['OPT_EXC_KEY']\n"
                "except Exception:\n"
                "    x = 'default'\n"
            ),
            (),
        ),
        (
            (
                "def read_opt():\n"
                "    try:\n"
                "        return os.environ['OPT_KEY']\n"
                "    except KeyError:\n"
                "        return 'fallback'\n"
            ),
            (),
        ),
        (
            "try:\n    x = os.environ['OPT_KEY']\nexcept:\n    x = 'default'\n",
            (),
        ),
        (
            (
                "from os import environ\n"
                "GROQ_API_KEY = environ.get('GROQ_API_KEY')\n"
                "GROQ_BASE_URL = environ.get('GROQ_BASE_URL')\n"
                "def make_llm():\n"
                "    return ChatOpenAI(api_key=GROQ_API_KEY, base_url=GROQ_BASE_URL)\n"
            ),
            ("GROQ_API_KEY", "GROQ_BASE_URL"),
        ),
        (
            "lf = Langfuse(host=os.getenv('LANGFUSE_HOST'))\n",
            (),
        ),
        (
            (
                "port = int(os.environ.get('DB_PORT', 3306))\n"
                "flag = os.environ.get('SHOW_ERROR_TRACEBACKS', '').lower() in {'1', 'true'}\n"
            ),
            (),
        ),
        (
            (
                "token = os.getenv('API_TOKEN')\n"
                "if not token:\n"
                "    raise ValueError('missing')\n"
            ),
            ("API_TOKEN",),
        ),
        (
            "token = os.getenv('OPT_TOKEN')\nif token:\n    use(token)\n",
            (),
        ),
        (
            (
                "if os.environ.get('LIVEKIT_WS_URL') and not os.environ.get('LIVEKIT_URL'):\n"
                "    os.environ['LIVEKIT_URL'] = os.environ['LIVEKIT_WS_URL']\n"
            ),
            (),
        ),
        (
            (
                "def f(api_key=None):\n"
                "    return api_key or os.getenv('DIRECT_API_KEY', 'EMPTY')\n"
            ),
            (),
        ),
    ],
)
def test_scan_walk_and_static_env_runtime_share_single_python_authority(
    tmp_path: Path, code: str, expected_required: tuple[str, ...]
) -> None:
    _write(tmp_path, {"agent.py": GRAPH + "import os\n" + code})

    [agent] = walk_repo(tmp_path, deadline=float("inf")).agents
    er = analyze_env_and_runtime(tmp_path, ["agent.py"], "langgraph")
    ev_only = analyze_env_vars(tmp_path, ["agent.py"], "langgraph")

    assert sorted(agent.required_env) == sorted(expected_required)
    assert er["env_vars"]["required"] == sorted(expected_required)
    assert ev_only["required"] == sorted(expected_required)


def test_th_14937_ecommerce_repro_required_and_optional_parity(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "src/__init__.py": "",
            "src/db_connection.py": (
                "import os\n"
                "import openai\n"
                "import pymysql\n"
                "from pymysql import Error\n"
                "from qdrant_client import QdrantClient\n"
                "\n"
                "def create_connection():\n"
                "    try:\n"
                "        return pymysql.connect(\n"
                "            host=os.environ['DB_HOST'],\n"
                "            port=int(os.environ.get('DB_PORT', 3306)),\n"
                "            user=os.environ['DB_USER'],\n"
                "            password=os.environ['DB_PASSWORD'],\n"
                "            database=os.environ['DB_NAME'],\n"
                "        )\n"
                "    except Error:\n"
                "        pass\n"
                "    except Exception:\n"
                "        pass\n"
                "    return None\n"
                "\n"
                "def create_qdrant_connection():\n"
                "    if QdrantClient is None:\n"
                "        return None\n"
                "    try:\n"
                "        qdrant_url = os.environ['QDRANT_BASE_URL']\n"
                "        qdrant_api_key = os.environ['QDRANT_API_KEY']\n"
                "        return QdrantClient(url=qdrant_url, api_key=qdrant_api_key)\n"
                "    except Exception:\n"
                "        return None\n"
                "\n"
                "NIM_API_KEY = os.environ['NIM_API_KEY']\n"
                "NIM_BASE_URL = os.environ['NIM_BASE_URL']\n"
                "emb_client = openai.OpenAI(base_url=NIM_BASE_URL, api_key=NIM_API_KEY)\n"
            ),
            "src/tools.py": (
                "import os\n"
                "from src.db_connection import create_connection, create_qdrant_connection\n"
                "URL = os.environ['NIM_BASE_URL']\n"
            ),
            "src/agent.py": (
                "import os\n"
                "from os import environ\n"
                "from langchain_openai import ChatOpenAI\n"
                "from langgraph.graph import StateGraph\n"
                "from src.tools import URL\n"
                "\n"
                "GROQ_API_KEY = environ.get('GROQ_API_KEY')\n"
                "GROQ_BASE_URL = environ.get('GROQ_BASE_URL')\n"
                "SHOW_ERROR_TRACEBACKS = environ.get('SHOW_ERROR_TRACEBACKS', '').lower() in {'1', 'true'}\n"
                "print(environ.get('LANGFUSE_PUBLIC_KEY'))\n"
                "\n"
                "def _build_langchain_model(model: str):\n"
                "    return ChatOpenAI(model=model, api_key=GROQ_API_KEY, base_url=GROQ_BASE_URL)\n"
                "\n"
                "async def run_agent():\n"
                "    try:\n"
                "        print(os.environ['LANGFUSE_PUBLIC_KEY'])\n"
                "        print(bool(os.environ['LANGFUSE_SECRET_KEY']))\n"
                "        print(os.environ['LANGFUSE_BASE_URL'])\n"
                "        return StateGraph(dict)\n"
                "    except Exception:\n"
                "        return None\n"
            ),
        },
    )

    expected_req = [
        "DB_HOST",
        "DB_NAME",
        "DB_PASSWORD",
        "DB_USER",
        "GROQ_API_KEY",
        "GROQ_BASE_URL",
        "LANGFUSE_BASE_URL",
        "LANGFUSE_PUBLIC_KEY",
        "LANGFUSE_SECRET_KEY",
        "NIM_API_KEY",
        "NIM_BASE_URL",
        "QDRANT_API_KEY",
        "QDRANT_BASE_URL",
    ]
    expected_opt = ["DB_PORT", "SHOW_ERROR_TRACEBACKS"]

    [agent] = walk_repo(tmp_path, deadline=float("inf")).agents
    assert sorted(agent.required_env) == expected_req
    assert (
        sorted(n for n, k, _, _ in agent.env_reads if k == "optional") == expected_opt
    )

    er = analyze_env_and_runtime(tmp_path, ["src/agent.py"], "langgraph")
    assert er["env_vars"]["required"] == expected_req
    assert er["env_vars"]["optional"] == expected_opt
    assert er["env_vars"]["either_or_groups"] == []


def test_no_tree_sitter_js_ts_fallback_classifies_optional_vs_required(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ser, "tree_sitter", None)
    monkeypatch.setattr(ser, "tree_sitter_javascript", None)
    monkeypatch.setattr(ser, "tree_sitter_typescript", None)

    _write(
        tmp_path,
        {
            "package.json": '{"name": "demo", "dependencies": {"openai": "^4.0.0"}}\n',
            "src/agent.ts": (
                "import OpenAI from 'openai';\n"
                "const client = new OpenAI();\n"
                "const port = process.env.PORT || '8080';\n"
                "const host = process.env.CUSTOM_BASE_URL ?? 'https://api.example.com';\n"
                "const mode = process.env.FEATURE_FLAG ? 'on' : 'off';\n"
                "if (process.env.ENABLE_CACHE) { console.log('cache'); }\n"
                "const isProd = process.env.APP_STAGE === 'prod';\n"
                "const { OPT_VAR = 'abc' } = process.env;\n"
                "const unused = process.env.UNUSED_SECRET_KEY;\n"
                "const strictKey = process.env.STRICT_SERVICE_KEY!;\n"
                "const dbUrl = process.env.DATABASE_URL?.trim() || undefined;\n"
                "if (!dbUrl) {\n"
                "  throw new Error('DATABASE_URL is required');\n"
                "}\n"
                "const lkKey = process.env.LIVEKIT_API_KEY;\n"
                "if (lkKey === undefined) {\n"
                "  throw new Error('LIVEKIT_API_KEY missing');\n"
                "}\n"
                "const reqHelper = requireEnv('REQUIRED_HELPER_TOKEN');\n"
                "export { client, port, host, mode, isProd, OPT_VAR, unused, strictKey, dbUrl, lkKey, reqHelper };\n"
            ),
        },
    )

    ev = analyze_env_vars(tmp_path, ["src/agent.ts"], "openai_agents")
    assert set(ev["required"]) == {
        "DATABASE_URL",
        "LIVEKIT_API_KEY",
        "OPENAI_API_KEY",
        "REQUIRED_HELPER_TOKEN",
        "STRICT_SERVICE_KEY",
    }
    for opt_name in (
        "APP_STAGE",
        "CUSTOM_BASE_URL",
        "ENABLE_CACHE",
        "FEATURE_FLAG",
        "OPT_VAR",
        "PORT",
        "UNUSED_SECRET_KEY",
    ):
        assert opt_name not in ev["required"]
        assert opt_name in ev["optional"]


def test_precision_trimming_templates_siblings_and_exclude_subfolders(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        {
            "app-a/package.json": '{"name": "app-a"}\n',
            "app-a/src/agent.ts": (
                "import Anthropic from '@anthropic-ai/sdk';\n"
                "export const c = new Anthropic();\n"
            ),
            "app-a/.env.example": (
                "ANTHROPIC_API_KEY=\n"
                "UNUSED_SECRET_KEY=\n"
                "# Daily WebRTC (leave unset for local mode)\n"
                "DAILY_API_KEY=your_daily_key_here\n"
            ),
            "app-a/.env": "LEAKED_SECRET_KEY=supersecret\n",
            "app-b/package.json": '{"name": "app-b"}\n',
            "app-b/src/agent.ts": "const x = process.env.SIBLING_ONLY_KEY!;\n",
            "app-b/.env.example": "SIBLING_ONLY_KEY=\n",
        },
    )

    ev = analyze_env_vars(tmp_path, ["app-a/src/agent.ts"], "anthropic_sdk")
    assert ev["required"] == ["ANTHROPIC_API_KEY"]
    assert "UNUSED_SECRET_KEY" not in ev["required"]
    assert "DAILY_API_KEY" not in ev["required"]
    assert "SIBLING_ONLY_KEY" not in ev["required"]
    assert "LEAKED_SECRET_KEY" not in ev["all_names"]

    ev_excluded = analyze_env_vars(
        tmp_path,
        ["app-a/src/agent.ts"],
        "anthropic_sdk",
        exclude_subfolders=["app-b"],
    )
    assert ev_excluded["required"] == ["ANTHROPIC_API_KEY"]
    assert "SIBLING_ONLY_KEY" not in ev_excluded["all_names"]


def test_base_settings_multiple_required_llm_keys_stay_required(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "config.py": (
                "from pydantic_settings import BaseSettings\n"
                "class Settings(BaseSettings):\n"
                "    GROQ_API_KEY: str\n"
                "    OPENAI_API_KEY: str\n"
                "    DEBUG: bool = False\n"
            ),
            "agent.py": GRAPH + "from config import Settings\n",
        },
    )

    ev = analyze_env_vars(tmp_path, ["agent.py"], "langgraph")
    assert ev["required"] == ["GROQ_API_KEY", "OPENAI_API_KEY"]
    assert ev["either_or_groups"] == []


def test_vendor_alias_suppresses_import_only_duplicate_key(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "services.ts": (
                "import Exa from 'exa-js';\n"
                "const apiKey = process.env.EXA_SEARCH_API_KEY;\n"
                "if (!apiKey) {\n"
                "  throw new Error('missing');\n"
                "}\n"
                "export const exa = new Exa(apiKey);\n"
            ),
        },
    )

    ev = analyze_env_vars(tmp_path, ["services.ts"], "vercel_ai")
    assert ev["required"] == ["EXA_SEARCH_API_KEY"]
    assert "EXA_API_KEY" not in ev["required"]


def test_github_actions_runner_outputs_are_filtered_as_noise(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "agent.py": (
                GRAPH + "import os\n"
                "repo = os.environ['GH_REPO']\n"
                "out = os.environ['GITHUB_OUTPUT']\n"
            ),
        },
    )

    ev = analyze_env_vars(tmp_path, ["agent.py"], "langgraph")
    assert ev["required"] == ["GH_REPO"]
    assert "GITHUB_OUTPUT" not in ev["all_names"]


def test_cold_import_without_optional_dependencies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(
        tmp_path,
        {
            "docker-compose.yml": "services:\n  app:\n    environment:\n      - SECRET_TOKEN=${SECRET_TOKEN:?required}\n",
            "agent.py": GRAPH + "import os\nx = os.environ['DB_HOST']\n",
        },
    )
    src_root = Path(__file__).resolve().parents[2] / "src"
    code = (
        "import builtins\n"
        "from pathlib import Path\n"
        "blocked = {'tree_sitter', 'tree_sitter_javascript', 'tree_sitter_typescript', 'dotenv', 'dockerfile_parse'}\n"
        "orig = builtins.__import__\n"
        "def guard(name, *args, **kwargs):\n"
        "    if name.split('.')[0] in blocked:\n"
        "        raise ImportError(name)\n"
        "    return orig(name, *args, **kwargs)\n"
        "builtins.__import__ = guard\n"
        "from fi.alk.harness.static_env_runtime import analyze_env_and_runtime, analyze_env_vars\n"
        f"res = analyze_env_and_runtime(Path({str(tmp_path)!r}), ['agent.py'], 'langgraph')\n"
        f"ev = analyze_env_vars(Path({str(tmp_path)!r}), ['agent.py'], 'langgraph')\n"
        "assert res['env_vars']['required'] == ['DB_HOST', 'SECRET_TOKEN'], res['env_vars']\n"
        "assert ev['required'] == ['DB_HOST', 'SECRET_TOKEN'], ev\n"
    )
    env = {"PYTHONPATH": str(src_root)}
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    monkeypatch.setattr(ser, "yaml", None)
    res_no_yaml = ser.analyze_env_and_runtime(tmp_path, ["agent.py"], "langgraph")
    assert res_no_yaml["env_vars"]["required"] == ["DB_HOST", "SECRET_TOKEN"]


def test_js_runner_script_extraction_is_linear_and_immune_to_redos() -> None:
    payload = "node " + "--import --! " * 25 + "nope"
    t0 = time.perf_counter()
    hit = ser._find_js_runner_target(payload)
    script_hit = ser._extract_concrete_js_script(
        payload, "npm", {}, [], "unknown", False, False
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert hit is None
    assert script_hit is None
    assert elapsed_ms < 50.0
    assert ser._find_js_runner_target("node --import tsx src/server.ts") == (
        "node",
        "src/server.ts",
    )


def test_symlink_confinement_rejects_outside_backend_and_entrypoints(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside"
    repo = tmp_path / "repo"
    _write(
        outside,
        {
            "requirements.txt": "torch==2.5.0\ncuda-python==12.0\n",
            "secret.py": "import os\nOUTSIDE_LEAK = os.environ['OUTSIDE_LEAK']\n",
        },
    )
    _write(
        repo,
        {
            "agent.py": GRAPH + "import os\nAPP_KEY = os.environ['APP_KEY']\n",
        },
    )
    (repo / "backend").symlink_to(outside, target_is_directory=True)
    (repo / "linked_ep.py").symlink_to(outside / "secret.py")

    res = analyze_env_and_runtime(
        repo,
        ["agent.py", "linked_ep.py", "../outside/secret.py"],
        "langgraph",
    )
    assert res["env_vars"]["required"] == ["APP_KEY"]
    assert "OUTSIDE_LEAK" not in res["env_vars"]["all_names"]
    assert res["run_mode"]["install_command"] == ""
    assert not any(
        w["code"] == "gpu_cuda_required" for w in res["run_mode"]["runtime_warnings"]
    )


def test_pyproject_toml_date_value_does_not_crash_runtime_analysis(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        {
            "pyproject.toml": (
                "[project]\nname = 'date-agent'\nversion = '0.1.0'\n"
                "dependencies = ['langgraph']\n"
                "[tool.release]\nreleased = 2026-01-15\n"
            ),
            "agent.py": GRAPH + "import os\nK = os.environ['MY_KEY']\n",
        },
    )

    res = analyze_env_and_runtime(tmp_path, ["agent.py"], "langgraph")
    assert res["env_vars"]["required"] == ["MY_KEY"]
    assert res["run_mode"]["language"] == "python"


def test_exclude_subfolders_isolates_runtime_manifests_and_package_json(
    tmp_path: Path,
) -> None:
    py_repo = tmp_path / "py_repo"
    _write(
        py_repo,
        {
            "agent.py": (GRAPH + "from fastapi import FastAPI\napp = FastAPI()\n"),
            "requirements.txt": "langgraph\nfastapi\nuvicorn\n",
            "child_agent/package.json": json.dumps(
                {
                    "name": "child-web",
                    "scripts": {"dev": "next dev"},
                    "dependencies": {"next": "15.0.0"},
                }
            ),
            "child_agent/app/route.ts": (
                "export const k = process.env.CHILD_SECRET!;\n"
            ),
        },
    )

    res = analyze_env_and_runtime(
        py_repo,
        ["agent.py"],
        "langgraph",
        exclude_subfolders=("child_agent",),
    )
    assert "CHILD_SECRET" not in res["env_vars"]["all_names"]
    assert res["run_mode"]["language"] == "python"
    assert res["run_mode"]["mode"] == "http_server"
    assert "next" not in res["run_mode"]["start_command"]

    ts_repo = tmp_path / "ts_repo"
    _write(
        ts_repo,
        {
            "index.ts": (
                "import { Agent } from '@openai/agents';\n"
                "export const a = new Agent({ name: 'root' });\n"
            ),
            "apps/child_agent/package.json": json.dumps(
                {
                    "name": "child-app",
                    "scripts": {"dev": "next dev"},
                    "dependencies": {"next": "15.0.0"},
                }
            ),
            "child_agent/package.json": json.dumps(
                {
                    "name": "child-pkg",
                    "scripts": {"start": "node child.js"},
                    "dependencies": {"express": "4.19.0"},
                }
            ),
        },
    )
    ts_res = analyze_env_and_runtime(
        ts_repo,
        ["index.ts"],
        "openai_agents",
        exclude_subfolders=("child_agent", "apps/child_agent"),
    )
    assert "next" not in ts_res["run_mode"]["start_command"]
    assert "child.js" not in ts_res["run_mode"]["start_command"]
    assert ts_res["run_mode"]["install_command"] == ""


def test_run_mode_overrides_port_bool_and_env_override_subtraction(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        {
            "futureagi.json": json.dumps(
                {
                    "mode": "http_server",
                    "start_command": "uvicorn app:app --port 8080",
                    "port": True,
                    "env_vars": {"required": ["OPT_PROMOTED"]},
                }
            ),
            ".hidden/agent.py": (
                GRAPH + "import os\nv = os.getenv('OPT_PROMOTED', 'default')\n"
            ),
        },
    )

    res = analyze_env_and_runtime(tmp_path, ["./.hidden/agent.py"], "langgraph")
    assert res["env_vars"]["required"] == ["OPT_PROMOTED"]
    assert "OPT_PROMOTED" not in res["env_vars"]["optional"]
    assert res["run_mode"]["mode"] == "http_server"
    assert res["run_mode"]["port"] is not True


def test_get_ts_parser_creates_distinct_parsers_for_thread_safety() -> None:
    if ser.tree_sitter is None:
        assert ser._get_ts_parser(".ts") is None
        return

    def _grab(_: int) -> int:
        p = ser._get_ts_parser(".ts")
        assert p is not None
        return id(p)

    p1 = ser._get_ts_parser(".ts")
    p2 = ser._get_ts_parser(".ts")
    assert p1 is not None and p2 is not None
    assert p1 is not p2
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(_grab, range(8)))
    assert len(results) == 8


def test_ts_object_url_host_baseurl_and_sentry_dsn_stay_optional(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        {
            "package.json": json.dumps(
                {"name": "ts-app", "dependencies": {"ai": "^4.0.0"}}
            ),
            "src/agent.ts": (
                "import { generateText } from 'ai';\n"
                "export const cfg = {\n"
                "  url: process.env.SERVICE_URL,\n"
                "  host: process.env.SERVICE_HOST,\n"
                "  baseURL: process.env.SERVICE_BASE_URL,\n"
                "  dsn: process.env.SENTRY_DSN,\n"
                "  secretKey: process.env.LANGFUSE_SECRET_KEY,\n"
                "};\n"
                "export async function run() {\n"
                "  return generateText({ model: 'gpt-4o', prompt: 'hi' });\n"
                "}\n"
            ),
        },
    )

    res = analyze_env_and_runtime(tmp_path, ["src/agent.ts"], "vercel_ai")
    req = set(res["env_vars"]["required"])

    assert "SERVICE_URL" not in req
    assert "SERVICE_HOST" not in req
    assert "SERVICE_BASE_URL" not in req
    assert "SENTRY_DSN" not in req
    assert "LANGFUSE_SECRET_KEY" not in req


def test_provider_branch_sdk_switch_emits_either_or_choice_across_scan_and_preflight(
    tmp_path: Path,
) -> None:
    import time

    from fi.alk.harness.agent_scan import _merge_env_runtime_into_row
    from fi.alk.harness.scan_document import Row, finish
    from fi.alk.harness.scan_walk import walk_repo
    from fi.alk.harness.static_analyzer import analyze_target

    _write(
        tmp_path,
        {
            "agent.py": (
                "import os\n"
                "from langgraph.graph import StateGraph\n"
                "from openai import OpenAI\n"
                'PROVIDER_NAME = os.environ.get("APP_PROVIDER", "") or (\n'
                '    "anthropic" if os.environ.get("ANTHROPIC_API_KEY") else "openai"\n'
                ")\n"
                "_CLIENT = None\n"
                "def _client():\n"
                "    global _CLIENT\n"
                "    if _CLIENT is None:\n"
                '        if PROVIDER_NAME == "anthropic":\n'
                "            import anthropic\n"
                "            _CLIENT = anthropic.Anthropic()\n"
                "        else:\n"
                "            _CLIENT = OpenAI()\n"
                "    return _CLIENT\n"
                "GRAPH = StateGraph(dict).compile()\n"
            ),
        },
    )

    er = analyze_env_and_runtime(tmp_path, ["agent.py"], "langgraph")
    assert er["env_vars"]["required"] == []
    assert er["env_vars"]["either_or_groups"] == [
        ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"]
    ]

    sa = analyze_target(tmp_path, use_llm_fallback=False)
    assert sa["env_vars"]["required"] == []
    assert sa["env_vars"]["either_or_groups"] == [
        ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"]
    ]

    walked = walk_repo(tmp_path, deadline=time.monotonic() + 30, upload=True)
    assert len(walked.agents) == 1
    cand = walked.agents[0]
    row = Row(
        candidate=cand,
        framework={"name": "langgraph", "version": None, "label": None},
        finished=True,
        found_by_ai=False,
    )
    standalone_body, _ = finish(
        rows=[row], commit_sha=None, truncated=False, root_name="source", error=None
    )
    standalone_agent = json.loads(standalone_body)["agents"][0]
    assert standalone_agent["required_env_names"] == []
    assert standalone_agent["required_env_choices"] == [
        ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"]
    ]

    merged_row = _merge_env_runtime_into_row(row, er)
    merged_body, _ = finish(
        rows=[merged_row],
        commit_sha=None,
        truncated=False,
        root_name="source",
        error=None,
    )
    merged_agent = json.loads(merged_body)["agents"][0]
    assert merged_agent["required_env_names"] == []
    assert merged_agent["required_env_choices"] == [
        ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"]
    ]


def test_generic_if_and_match_sdk_switches_emit_either_or_while_single_lazy_init_stays_required(
    tmp_path: Path,
) -> None:
    import time

    from fi.alk.harness.scan_document import Row, finish
    from fi.alk.harness.scan_walk import walk_repo

    if_dir = tmp_path / "if_switch"
    _write(
        if_dir,
        {
            "agent.py": (
                "from langchain_anthropic import ChatAnthropic\n"
                "from langchain_openai import ChatOpenAI\n"
                "from langgraph.graph import StateGraph\n"
                "def build_llm(use_claude: bool):\n"
                "    if use_claude:\n"
                "        return ChatAnthropic()\n"
                "    else:\n"
                "        return ChatOpenAI()\n"
                "GRAPH = StateGraph(dict).compile()\n"
            ),
        },
    )
    er_if = analyze_env_and_runtime(if_dir, ["agent.py"], "langgraph")
    assert er_if["env_vars"]["required"] == []
    assert er_if["env_vars"]["either_or_groups"] == [
        ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"]
    ]

    match_dir = tmp_path / "match_switch"
    _write(
        match_dir,
        {
            "agent.py": (
                "from anthropic import Anthropic\n"
                "from langgraph.graph import StateGraph\n"
                "from openai import OpenAI\n"
                "def pick(kind: str):\n"
                "    match kind:\n"
                '        case "a":\n'
                "            return Anthropic()\n"
                "        case _:\n"
                "            return OpenAI()\n"
                "GRAPH = StateGraph(dict).compile()\n"
            ),
        },
    )
    er_match = analyze_env_and_runtime(match_dir, ["agent.py"], "langgraph")
    assert er_match["env_vars"]["required"] == []
    assert er_match["env_vars"]["either_or_groups"] == [
        ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"]
    ]

    singleton_dir = tmp_path / "singleton"
    _write(
        singleton_dir,
        {
            "agent.py": (
                "from langgraph.graph import StateGraph\n"
                "from openai import OpenAI\n"
                "_CLIENT = None\n"
                "def _client():\n"
                "    global _CLIENT\n"
                "    if _CLIENT is None:\n"
                "        _CLIENT = OpenAI()\n"
                "    return _CLIENT\n"
                "GRAPH = StateGraph(dict).compile()\n"
            ),
        },
    )
    walked_single = walk_repo(
        singleton_dir, deadline=time.monotonic() + 30, upload=True
    )
    row_single = Row(
        candidate=walked_single.agents[0],
        framework={"name": "langgraph", "version": None, "label": None},
        finished=True,
        found_by_ai=False,
    )
    body_single, _ = finish(
        rows=[row_single],
        commit_sha=None,
        truncated=False,
        root_name="singleton",
        error=None,
    )
    assert json.loads(body_single)["agents"][0]["required_env_names"] == [
        "OPENAI_API_KEY"
    ]

    both_dir = tmp_path / "both_unconditional"
    _write(
        both_dir,
        {
            "agent.py": (
                "from anthropic import Anthropic\n"
                "from langgraph.graph import StateGraph\n"
                "from openai import OpenAI\n"
                "chat = Anthropic()\n"
                "embedder = OpenAI()\n"
                "GRAPH = StateGraph(dict).compile()\n"
            ),
        },
    )
    walked_both = walk_repo(both_dir, deadline=time.monotonic() + 30, upload=True)
    row_both = Row(
        candidate=walked_both.agents[0],
        framework={"name": "langgraph", "version": None, "label": None},
        finished=True,
        found_by_ai=False,
    )
    body_both, _ = finish(
        rows=[row_both], commit_sha=None, truncated=False, root_name="both", error=None
    )
    assert json.loads(body_both)["agents"][0]["required_env_names"] == [
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
    ]


@pytest.mark.parametrize("use_fallback", [False, True])
def test_ts_explicit_api_key_is_scoped_to_openai_constructors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, use_fallback: bool
) -> None:
    if use_fallback:
        monkeypatch.setattr(ser, "_get_ts_parser", lambda _suffix: None)

    other_client = tmp_path / "other_client"
    _write(
        other_client,
        {
            "package.json": json.dumps(
                {
                    "name": "other-client",
                    "dependencies": {
                        "@langchain/openai": "^0.5.0",
                        "@pinecone-database/pinecone": "^3.0.0",
                    },
                }
            ),
            "src/agent.ts": (
                "import { ChatOpenAI } from '@langchain/openai';\n"
                "import { Pinecone } from '@pinecone-database/pinecone';\n"
                "const pc = new Pinecone({ apiKey: process.env.PINECONE_API_KEY! });\n"
                "export const llm = new ChatOpenAI({ model: 'gpt-4o-mini' });\n"
            ),
        },
    )
    res_other = analyze_env_and_runtime(other_client, ["src/agent.ts"], "langchain")
    assert "OPENAI_API_KEY" in res_other["env_vars"]["required"]

    explicit_openai = tmp_path / "explicit_openai"
    _write(
        explicit_openai,
        {
            "package.json": json.dumps(
                {
                    "name": "explicit-openai",
                    "dependencies": {"@langchain/openai": "^0.5.0"},
                }
            ),
            "src/agent.ts": (
                "import { ChatOpenAI } from '@langchain/openai';\n"
                "export function build(cfg: { apiKey: string }) {\n"
                "  return new ChatOpenAI({ model: 'gpt-4o-mini', apiKey: cfg.apiKey });\n"
                "}\n"
            ),
        },
    )
    res_explicit = analyze_env_and_runtime(
        explicit_openai, ["src/agent.ts"], "langchain"
    )
    assert "OPENAI_API_KEY" not in res_explicit["env_vars"]["required"]

    mixed_openai = tmp_path / "mixed_openai"
    _write(
        mixed_openai,
        {
            "package.json": json.dumps(
                {
                    "name": "mixed-openai",
                    "dependencies": {"@langchain/openai": "^0.5.0", "openai": "^4.0.0"},
                }
            ),
            "src/agent.ts": (
                "import { ChatOpenAI } from '@langchain/openai';\n"
                "import OpenAI from 'openai';\n"
                "export const custom = new ChatOpenAI({ model: 'gpt-4o-mini', apiKey: 'k' });\n"
                "export const fallback = new OpenAI();\n"
            ),
        },
    )
    res_mixed = analyze_env_and_runtime(mixed_openai, ["src/agent.ts"], "langchain")
    assert "OPENAI_API_KEY" in res_mixed["env_vars"]["required"]


@pytest.mark.parametrize("use_fallback", [False, True])
def test_ts_create_openai_and_options_variable_patterns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, use_fallback: bool
) -> None:
    if use_fallback:
        monkeypatch.setattr(ser, "_get_ts_parser", lambda _suffix: None)

    ai_sdk_custom = tmp_path / "ai_sdk_custom"
    _write(
        ai_sdk_custom,
        {
            "package.json": json.dumps(
                {
                    "name": "ai-sdk-custom",
                    "dependencies": {"ai": "^4.0.0", "@ai-sdk/openai": "^1.0.0"},
                }
            ),
            "src/agent.ts": (
                "import { generateText } from 'ai';\n"
                "import { createOpenAI } from '@ai-sdk/openai';\n"
                "const openai = createOpenAI({ apiKey: process.env.OTHER_KEY });\n"
                "export async function run() {\n"
                "  return generateText({ model: openai('gpt-4o'), prompt: 'hi' });\n"
                "}\n"
            ),
        },
    )
    res_ai_custom = analyze_env_and_runtime(
        ai_sdk_custom, ["src/agent.ts"], "vercel_ai"
    )
    assert "OPENAI_API_KEY" not in res_ai_custom["env_vars"]["required"]
    assert "OTHER_KEY" in res_ai_custom["env_vars"]["required"]

    ai_sdk_unkeyed = tmp_path / "ai_sdk_unkeyed"
    _write(
        ai_sdk_unkeyed,
        {
            "package.json": json.dumps(
                {
                    "name": "ai-sdk-unkeyed",
                    "dependencies": {"ai": "^4.0.0", "@ai-sdk/openai": "^1.0.0"},
                }
            ),
            "src/agent.ts": (
                "import { generateText } from 'ai';\n"
                "import { createOpenAI } from '@ai-sdk/openai';\n"
                "const openai = createOpenAI({ baseURL: 'https://proxy.example.com/v1' });\n"
                "export async function run() {\n"
                "  return generateText({ model: openai('gpt-4o'), prompt: 'hi' });\n"
                "}\n"
            ),
        },
    )
    res_ai_unkeyed = analyze_env_and_runtime(
        ai_sdk_unkeyed, ["src/agent.ts"], "vercel_ai"
    )
    assert "OPENAI_API_KEY" in res_ai_unkeyed["env_vars"]["required"]

    ai_sdk_default = tmp_path / "ai_sdk_default"
    _write(
        ai_sdk_default,
        {
            "package.json": json.dumps(
                {
                    "name": "ai-sdk-default",
                    "dependencies": {"ai": "^4.0.0", "@ai-sdk/openai": "^1.0.0"},
                }
            ),
            "src/agent.ts": (
                "import { generateText } from 'ai';\n"
                "import { openai } from '@ai-sdk/openai';\n"
                "export async function run() {\n"
                "  return generateText({ model: openai('gpt-4o'), prompt: 'hi' });\n"
                "}\n"
            ),
        },
    )
    res_ai_default = analyze_env_and_runtime(
        ai_sdk_default, ["src/agent.ts"], "vercel_ai"
    )
    assert "OPENAI_API_KEY" in res_ai_default["env_vars"]["required"]

    var_config_keyed = tmp_path / "var_config_keyed"
    _write(
        var_config_keyed,
        {
            "package.json": json.dumps(
                {"name": "var-config-keyed", "dependencies": {"openai": "^4.0.0"}}
            ),
            "src/agent.ts": (
                "import OpenAI from 'openai';\n"
                "const config = { apiKey: process.env.GATEWAY_KEY!, baseURL: 'https://gw.example.com' };\n"
                "export const client = new OpenAI(config);\n"
            ),
        },
    )
    res_var_keyed = analyze_env_and_runtime(
        var_config_keyed, ["src/agent.ts"], "custom_loop"
    )
    assert "OPENAI_API_KEY" not in res_var_keyed["env_vars"]["required"]
    assert "GATEWAY_KEY" in res_var_keyed["env_vars"]["required"]

    prop_assign_cases = {
        "cfg.apiKey = process.env.K;\n": False,
        "if (process.env.K) cfg.apiKey = process.env.K;\n": True,
        "if (process.env.K) {\n  cfg.apiKey = process.env.K;\n}\n": True,
        "process.env.K && (cfg.apiKey = process.env.K);\n": True,
        "// cfg.apiKey = process.env.K;\n": True,
        "function setKey() {\n  cfg.apiKey = process.env.K;\n}\n": True,
        "onReady(() => {\n  cfg.apiKey = process.env.K;\n});\n": True,
    }
    for idx, (assign, needs_default_key) in enumerate(prop_assign_cases.items()):
        prop_assign = tmp_path / f"prop_assign_{idx}"
        _write(
            prop_assign,
            {
                "package.json": json.dumps(
                    {"name": "prop-assign", "dependencies": {"openai": "^4.0.0"}}
                ),
                "src/agent.ts": (
                    "import OpenAI from 'openai';\n"
                    "const cfg: any = { baseURL: 'https://x.example.com' };\n"
                    f"{assign}"
                    "export const c = new OpenAI(cfg);\n"
                ),
            },
        )
        res_prop = analyze_env_and_runtime(prop_assign, ["src/agent.ts"], "custom_loop")
        required_prop = res_prop["env_vars"]["required"]
        assert ("OPENAI_API_KEY" in required_prop) is needs_default_key, assign

    var_config_unkeyed = tmp_path / "var_config_unkeyed"
    _write(
        var_config_unkeyed,
        {
            "package.json": json.dumps(
                {
                    "name": "var-config-unkeyed",
                    "dependencies": {"@langchain/openai": "^0.5.0"},
                }
            ),
            "src/agent.ts": (
                "import { ChatOpenAI } from '@langchain/openai';\n"
                "const config = { model: 'gpt-4o-mini', temperature: 0 };\n"
                "export const llm = new ChatOpenAI(config);\n"
            ),
        },
    )
    res_var_unkeyed = analyze_env_and_runtime(
        var_config_unkeyed, ["src/agent.ts"], "langchain"
    )
    assert "OPENAI_API_KEY" in res_var_unkeyed["env_vars"]["required"]

    spread_config = tmp_path / "spread_config"
    _write(
        spread_config,
        {
            "package.json": json.dumps(
                {
                    "name": "spread-config",
                    "dependencies": {"@langchain/openai": "^0.5.0"},
                }
            ),
            "src/agent.ts": (
                "import { ChatOpenAI } from '@langchain/openai';\n"
                "const auth = { apiKey: process.env.CUSTOM_KEY! };\n"
                "export const llm = new ChatOpenAI({ ...auth, model: 'gpt-4o-mini' });\n"
            ),
        },
    )
    res_spread = analyze_env_and_runtime(spread_config, ["src/agent.ts"], "langchain")
    assert "OPENAI_API_KEY" not in res_spread["env_vars"]["required"]
    assert "CUSTOM_KEY" in res_spread["env_vars"]["required"]

    typed_param = tmp_path / "typed_param"
    _write(
        typed_param,
        {
            "package.json": json.dumps(
                {"name": "typed-param", "dependencies": {"openai": "^4.0.0"}}
            ),
            "src/agent.ts": (
                "import OpenAI from 'openai';\n"
                "export function build(config: { apiKey: string; baseURL?: string }) {\n"
                "  return new OpenAI(config);\n"
                "}\n"
            ),
        },
    )
    res_typed = analyze_env_and_runtime(typed_param, ["src/agent.ts"], "custom_loop")
    assert "OPENAI_API_KEY" not in res_typed["env_vars"]["required"]

    nested_not_param = tmp_path / "nested_not_param"
    _write(
        nested_not_param,
        {
            "package.json": json.dumps(
                {"name": "nested-not-param", "dependencies": {"openai": "^4.0.0"}}
            ),
            "src/agent.ts": (
                "import OpenAI from 'openai';\n"
                "const other = { config: { apiKey: 'other-service' } };\n"
                "const config = { baseURL: 'https://proxy.example.com' };\n"
                "export const client = new OpenAI(config);\n"
                "export const meta = other;\n"
            ),
        },
    )
    res_nested = analyze_env_and_runtime(
        nested_not_param, ["src/agent.ts"], "custom_loop"
    )
    assert "OPENAI_API_KEY" in res_nested["env_vars"]["required"]

    nested_string_call = tmp_path / "nested_string_call"
    _write(
        nested_string_call,
        {
            "package.json": json.dumps(
                {"name": "nested-string-call", "dependencies": {"openai": "^4.0.0"}}
            ),
            "src/agent.ts": (
                "import OpenAI from 'openai';\n"
                "const meta = { config: { apiKey: String(process.env.OTHER) } };\n"
                "const config = { baseURL: 'https://proxy.example.com' };\n"
                "if (config.apiKey === '') { console.log(meta); }\n"
                "export const client = new OpenAI(config);\n"
            ),
        },
    )
    res_string_call = analyze_env_and_runtime(
        nested_string_call, ["src/agent.ts"], "custom_loop"
    )
    assert "OPENAI_API_KEY" in res_string_call["env_vars"]["required"]

    local_plus_default = tmp_path / "local_plus_default"
    _write(
        local_plus_default,
        {
            "package.json": json.dumps(
                {
                    "name": "local-plus-default",
                    "dependencies": {"ai": "^4.0.0", "@ai-sdk/openai": "^1.0.0"},
                }
            ),
            "src/agent.ts": (
                "import { generateText } from 'ai';\n"
                "import { openai, createOpenAI } from '@ai-sdk/openai';\n"
                "const local = createOpenAI({ baseURL: 'http://localhost:11434/v1' });\n"
                "export async function run(useLocal: boolean) {\n"
                "  return generateText({ model: useLocal ? local('llama3') : openai('gpt-4o'), prompt: 'hi' });\n"
                "}\n"
            ),
        },
    )
    res_local_default = analyze_env_and_runtime(
        local_plus_default, ["src/agent.ts"], "vercel_ai"
    )
    assert "OPENAI_API_KEY" in res_local_default["env_vars"]["required"]

    scoped_opts = tmp_path / "scoped_opts"
    _write(
        scoped_opts,
        {
            "package.json": json.dumps(
                {
                    "name": "scoped-opts",
                    "dependencies": {
                        "openai": "^4.0.0",
                        "@langchain/openai": "^0.5.0",
                    },
                }
            ),
            "src/agent.ts": (
                "import OpenAI from 'openai';\n"
                "import { ChatOpenAI } from '@langchain/openai';\n"
                "export function withKey(opts: { apiKey: string }) {\n"
                "  return new OpenAI(opts);\n"
                "}\n"
                "export function withoutKey() {\n"
                "  const opts = { model: 'gpt-4o-mini' };\n"
                "  return new ChatOpenAI(opts);\n"
                "}\n"
            ),
        },
    )
    res_scoped = analyze_env_and_runtime(scoped_opts, ["src/agent.ts"], "langchain")
    assert "OPENAI_API_KEY" in res_scoped["env_vars"]["required"]


_AI_SDK_DEPS = {"ai": "^4.0.0", "@ai-sdk/openai": "^1.0.0"}
_MASTRA_DEPS = {
    "@mastra/core": "^0.10.0",
    "openai": "^4.0.0",
    "@ai-sdk/openai": "^1.0.0",
}


@pytest.mark.parametrize("use_fallback", [False, True])
@pytest.mark.parametrize(
    ("deps", "framework", "source", "required", "not_required"),
    [
        pytest.param(
            _AI_SDK_DEPS,
            "vercel_ai",
            "import { generateText } from 'ai';\n"
            "// const openai = createOpenAI({ apiKey: process.env.X })\n"
            "import { openai } from '@ai-sdk/openai';\n"
            "export async function run() {\n"
            "  return generateText({ model: openai('gpt-4o'), prompt: 'hi' });\n"
            "}\n",
            {"OPENAI_API_KEY"},
            set(),
            id="commented-out-binding",
        ),
        pytest.param(
            _AI_SDK_DEPS,
            "vercel_ai",
            "import { generateText } from 'ai';\n"
            "import { openai } from '@ai-sdk/openai';\n"
            "export const example = `\n"
            "const openai = createOpenAI({ apiKey: process.env.X })\n"
            "`;\n"
            "export async function run() {\n"
            "  return generateText({ model: openai('gpt-4o'), prompt: 'hi' });\n"
            "}\n",
            {"OPENAI_API_KEY"},
            set(),
            id="binding-inside-template-string",
        ),
        pytest.param(
            _AI_SDK_DEPS,
            "vercel_ai",
            "import { generateText } from 'ai';\n"
            "import { openai, createOpenAI } from '@ai-sdk/openai';\n"
            "export async function viaGateway() {\n"
            "  const openai = createOpenAI({ apiKey: process.env.GW_KEY });\n"
            "  return generateText({ model: openai('gpt-4o'), prompt: 'hi' });\n"
            "}\n"
            "export async function viaDefault() {\n"
            "  return generateText({ model: openai('gpt-4o'), prompt: 'hi' });\n"
            "}\n",
            {"OPENAI_API_KEY", "GW_KEY"},
            set(),
            id="local-keyed-binding-plus-default-import",
        ),
        pytest.param(
            _AI_SDK_DEPS,
            "vercel_ai",
            "import { generateText } from 'ai';\n"
            "import { openai as def, createOpenAI } from '@ai-sdk/openai';\n"
            "const a = () => {\n"
            "  const openai = createOpenAI({ apiKey: process.env.K });\n"
            "  return openai('gpt-4o');\n"
            "};\n"
            "export const r = () => generateText({ model: def('gpt-4o'), prompt: 'hi' });\n",
            {"OPENAI_API_KEY"},
            set(),
            id="aliased-default-import-beside-local-keyed-binding",
        ),
        pytest.param(
            _AI_SDK_DEPS,
            "vercel_ai",
            "import { generateText } from 'ai';\n"
            "import { openai as oai, createOpenAI } from '@ai-sdk/openai';\n"
            "const openai = createOpenAI({ apiKey: process.env.K });\n"
            "export const a = () => generateText({ model: openai('gpt-4o'), prompt: 'hi' });\n"
            "export const b = () => generateText({ model: oai('gpt-4o'), prompt: 'hi' });\n",
            {"OPENAI_API_KEY"},
            set(),
            id="aliased-default-import-beside-module-keyed-binding",
        ),
        pytest.param(
            _AI_SDK_DEPS,
            "vercel_ai",
            "const { generateText } = require('ai');\n"
            "const { openai: def, createOpenAI } = require('@ai-sdk/openai');\n"
            "const a = () => {\n"
            "  const openai = createOpenAI({ apiKey: process.env.K });\n"
            "  return openai('gpt-4o');\n"
            "};\n"
            "module.exports = () => generateText({ model: def('gpt-4o'), prompt: 'hi' });\n",
            {"OPENAI_API_KEY"},
            set(),
            id="commonjs-aliased-default-beside-local-keyed-binding",
        ),
        pytest.param(
            _AI_SDK_DEPS,
            "vercel_ai",
            "import { generateText } from 'ai';\n"
            "import { createOpenAI } from '@ai-sdk/openai';\n"
            "import { openai } from './providers';\n"
            "export function a() {\n"
            "  const openai = createOpenAI({ apiKey: process.env.K });\n"
            "  return generateText({ model: openai('gpt-4o'), prompt: 'a' });\n"
            "}\n"
            "export function b() {\n"
            "  return generateText({ model: openai('gpt-4o'), prompt: 'b' });\n"
            "}\n",
            {"OPENAI_API_KEY"},
            set(),
            id="local-keyed-binding-beside-imported-name",
        ),
        pytest.param(
            _AI_SDK_DEPS,
            "vercel_ai",
            "import { generateText } from 'ai';\n"
            "import { createOpenAI } from '@ai-sdk/openai';\n"
            "const openai = createOpenAI({ apiKey: process.env.K });\n"
            "export const a = () => generateText({ model: openai('gpt-4o'), prompt: 'a' });\n"
            "export const run = (openai: any) =>\n"
            "  generateText({ model: openai('gpt-4o'), prompt: 'b' });\n",
            {"OPENAI_API_KEY"},
            set(),
            id="module-keyed-binding-beside-parameter",
        ),
        pytest.param(
            _MASTRA_DEPS,
            "mastra",
            "import OpenAI from 'openai';\n"
            "import { Agent } from '@mastra/core/agent';\n"
            "export const embedder = new OpenAI({ apiKey: process.env.EMBED_KEY });\n"
            "export const agent = new Agent({\n"
            "  name: 'support',\n"
            "  instructions: 'help',\n"
            "  model: 'openai/gpt-4o',\n"
            "});\n",
            {"EMBED_KEY", "OPENAI_API_KEY"},
            set(),
            id="keyed-client-plus-agent-model-string",
        ),
        pytest.param(
            _MASTRA_DEPS,
            "mastra",
            "import { createOpenAI } from '@ai-sdk/openai';\n"
            "import { Agent } from '@mastra/core/agent';\n"
            "const gw = createOpenAI({ apiKey: process.env.GW });\n"
            "export const gatewayAgent = new Agent({\n"
            "  name: 'gw',\n"
            "  instructions: 'help',\n"
            "  model: gw('gpt-4o'),\n"
            "});\n"
            "export const defaultAgent = new Agent({\n"
            "  name: 'default',\n"
            "  instructions: 'help',\n"
            "  model: 'openai/gpt-4o-mini',\n"
            "});\n",
            {"GW", "OPENAI_API_KEY"},
            set(),
            id="keyed-factory-agent-plus-model-string-agent",
        ),
        pytest.param(
            _MASTRA_DEPS,
            "mastra",
            "import { createOpenAI } from '@ai-sdk/openai';\n"
            "import { Agent } from '@mastra/core/agent';\n"
            "const gw = createOpenAI({ apiKey: process.env.GW });\n"
            "export const gatewayAgent = new Agent({\n"
            "  name: 'gw',\n"
            "  instructions: 'help',\n"
            "  model: gw('gpt-4o'),\n"
            "});\n",
            {"GW"},
            {"OPENAI_API_KEY"},
            id="keyed-factory-agent-only",
        ),
        pytest.param(
            _AI_SDK_DEPS,
            "vercel_ai",
            "import { generateText } from 'ai';\n"
            "import { createOpenAI } from '@ai-sdk/openai';\n"
            "import { base } from './providers';\n"
            "let openai = base;\n"
            "if (process.env.GW) {\n"
            "  openai = createOpenAI({ apiKey: process.env.GW });\n"
            "}\n"
            "export async function run() {\n"
            "  return generateText({ model: openai('gpt-4o'), prompt: 'hi' });\n"
            "}\n",
            {"OPENAI_API_KEY"},
            set(),
            id="conditional-reassignment",
        ),
        pytest.param(
            _AI_SDK_DEPS,
            "vercel_ai",
            "import { generateText } from 'ai';\n"
            "import { createOpenAI } from '@ai-sdk/openai';\n"
            "let openai = createOpenAI({ apiKey: process.env.A_KEY });\n"
            "if (process.env.B_KEY) {\n"
            "  openai = createOpenAI({ apiKey: process.env.B_KEY });\n"
            "}\n"
            "export async function run() {\n"
            "  return generateText({ model: openai('gpt-4o'), prompt: 'hi' });\n"
            "}\n",
            {"A_KEY"},
            {"OPENAI_API_KEY"},
            id="every-assignment-keyed",
        ),
        pytest.param(
            _AI_SDK_DEPS,
            "vercel_ai",
            "import { generateText } from 'ai';\n"
            "import { createOpenAI } from '@ai-sdk/openai';\n"
            "let openai: any;\n"
            "if (process.env.GW) openai = createOpenAI({ apiKey: process.env.GW });\n"
            "export async function run() {\n"
            "  return generateText({ model: openai('gpt-4o'), prompt: 'hi' });\n"
            "}\n",
            {"OPENAI_API_KEY"},
            set(),
            id="uninitialized-binding-conditional-assignment",
        ),
        pytest.param(
            _AI_SDK_DEPS,
            "vercel_ai",
            "import { generateText } from 'ai';\n"
            "import { createOpenAI } from '@ai-sdk/openai';\n"
            "let openai: any;\n"
            "openai = createOpenAI({ apiKey: process.env.GW });\n"
            "export const answer = generateText({ model: openai('gpt-4o'), prompt: 'hi' });\n",
            {"GW"},
            {"OPENAI_API_KEY"},
            id="uninitialized-binding-unconditional-assignment",
        ),
        pytest.param(
            _AI_SDK_DEPS,
            "vercel_ai",
            "import { generateText } from 'ai';\n"
            "import { createOpenAI } from '@ai-sdk/openai';\n"
            "let openai: any;\n"
            "export const answer = run();\n"
            "openai = createOpenAI({ apiKey: process.env.GW });\n"
            "function run() {\n"
            "  return generateText({ model: openai('gpt-4o'), prompt: 'hi' });\n"
            "}\n",
            {"OPENAI_API_KEY"},
            set(),
            id="uninitialized-binding-used-by-hoisted-function",
        ),
        pytest.param(
            {"@langchain/openai": "^0.5.0"},
            "langchain",
            "import { ChatOpenAI } from '@langchain/openai';\n"
            "export function build(flag: boolean) {\n"
            "  let opts: any;\n"
            "  if (flag) {\n"
            "    opts = { apiKey: process.env.K };\n"
            "  }\n"
            "  return new ChatOpenAI(opts);\n"
            "}\n",
            {"OPENAI_API_KEY"},
            set(),
            id="chat-uninitialized-options-conditional-assignment",
        ),
    ],
)
def test_ts_keyed_factory_skip_applies_only_to_keyed_calls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    use_fallback: bool,
    deps: dict[str, str],
    framework: str,
    source: str,
    required: set[str],
    not_required: set[str],
) -> None:
    if use_fallback:
        monkeypatch.setattr(ser, "_get_ts_parser", lambda _suffix: None)
    _write(
        tmp_path,
        {
            "package.json": json.dumps({"name": "keyed-factory", "dependencies": deps}),
            "src/agent.ts": source,
        },
    )
    res = analyze_env_and_runtime(tmp_path, ["src/agent.ts"], framework)
    req = set(res["env_vars"]["required"])
    assert required <= req
    assert not (not_required & req)


@pytest.mark.parametrize("use_fallback", [False, True])
@pytest.mark.parametrize(
    ("helpers", "needs_default_key"),
    [
        pytest.param(
            "export function a() {\n"
            "  const opts = { apiKey: process.env.K };\n"
            "  return new OpenAI(opts);\n"
            "}\n"
            "export function b(opts: any) {\n"
            "  return new OpenAI(opts);\n"
            "}\n",
            True,
            id="keyed-local-beside-untyped-parameter",
        ),
        pytest.param(
            "export function a() {\n"
            "  const cfg: any = {};\n"
            "  cfg.apiKey = process.env.K;\n"
            "  return new OpenAI(cfg);\n"
            "}\n"
            "export function b(cfg: any) {\n"
            "  return new OpenAI(cfg);\n"
            "}\n",
            True,
            id="property-keyed-local-beside-parameter",
        ),
        pytest.param(
            "export function a(o: { apiKey: string }) {\n"
            "  return new OpenAI(o);\n"
            "}\n"
            "export function b(o: any) {\n"
            "  return new OpenAI(o);\n"
            "}\n",
            True,
            id="typed-parameter-beside-untyped-parameter",
        ),
        pytest.param(
            "const defaults = { apiKey: process.env.K };\n"
            "export function b(defaults: any) {\n"
            "  return new OpenAI({ ...defaults });\n"
            "}\n",
            True,
            id="module-keyed-beside-spread-parameter",
        ),
        pytest.param(
            "// const opts = { apiKey: process.env.K };\n"
            "export const doc = 'const opts = { apiKey: process.env.K }';\n"
            "export function b(opts: any) {\n"
            "  return new OpenAI(opts);\n"
            "}\n",
            True,
            id="keyed-options-only-in-comment-or-string",
        ),
        pytest.param(
            "export function mk(o: { creds: { apiKey: string } }) {\n"
            "  return new OpenAI(o);\n"
            "}\n",
            True,
            id="nested-api-key-in-parameter-type",
        ),
        pytest.param(
            "export function build(cfg: any): OpenAI {\n"
            "  cfg.apiKey = process.env.K;\n"
            "  return new OpenAI(cfg);\n"
            "}\n",
            False,
            id="property-keyed-parameter-in-own-body",
        ),
        pytest.param(
            "const opts = { apiKey: process.env.K };\n"
            "export function build() {\n"
            "  return new OpenAI(opts);\n"
            "}\n",
            False,
            id="module-keyed-options-used-in-function",
        ),
        pytest.param(
            "let opts: any;\n"
            "if (flag) { opts = { apiKey: process.env.K }; }\n"
            "export const c = new OpenAI(opts);\n",
            True,
            id="uninitialized-options-conditional-assignment",
        ),
        pytest.param(
            "export function build(flag: boolean) {\n"
            "  let opts: any;\n"
            "  if (flag) opts = { apiKey: process.env.K };\n"
            "  return new OpenAI(opts);\n"
            "}\n",
            True,
            id="uninitialized-options-conditional-assignment-in-function",
        ),
        pytest.param(
            "let opts: any;\n"
            "opts = { apiKey: process.env.K };\n"
            "export const c = new OpenAI(opts);\n",
            False,
            id="uninitialized-options-unconditional-assignment",
        ),
        pytest.param(
            "let opts: any;\n"
            "export const c = new OpenAI(opts);\n"
            "opts = { apiKey: process.env.K };\n",
            True,
            id="uninitialized-options-assigned-after-construction",
        ),
        pytest.param(
            "const cfg: any = {};\n"
            "export const c = new OpenAI(cfg);\n"
            "cfg.apiKey = process.env.K;\n",
            True,
            id="property-assigned-after-construction",
        ),
        pytest.param(
            "export function build() {\n"
            "  const cfg: any = {};\n"
            "  const c = new OpenAI(cfg);\n"
            "  cfg.apiKey = process.env.K;\n"
            "  return c;\n"
            "}\n",
            True,
            id="property-assigned-after-construction-in-function",
        ),
        pytest.param(
            "export function build(flag: boolean) {\n"
            "  const cfg: any = {};\n"
            "  if (flag) return new OpenAI(cfg);\n"
            "  cfg.apiKey = process.env.K;\n"
            "  return new OpenAI(cfg);\n"
            "}\n",
            True,
            id="property-assigned-after-early-return",
        ),
        pytest.param(
            "const cfg: any = {};\n"
            "cfg.apiKey = process.env.K;\n"
            "export const c = new OpenAI(cfg);\n",
            False,
            id="property-assigned-before-construction",
        ),
        pytest.param(
            "const cfg: any = {};\n"
            "export const client = makeClient();\n"
            "cfg.apiKey = process.env.K;\n"
            "function makeClient() {\n"
            "  return new OpenAI(cfg);\n"
            "}\n",
            True,
            id="property-assigned-after-hoisted-function-call",
        ),
        pytest.param(
            "let opts: any;\n"
            "export const client = makeClient();\n"
            "opts = { apiKey: process.env.K };\n"
            "function makeClient() {\n"
            "  return new OpenAI(opts);\n"
            "}\n",
            True,
            id="uninitialized-options-assigned-after-hoisted-function-call",
        ),
        pytest.param(
            "const cfg: any = {};\n"
            "{\n"
            "  cfg.apiKey = process.env.K;\n"
            "}\n"
            "export const c = new OpenAI(cfg);\n",
            False,
            id="property-assigned-in-plain-block",
        ),
        pytest.param(
            "let opts: any, b = 2;\n"
            "opts = { apiKey: process.env.K };\n"
            "export const c = new OpenAI(opts);\n",
            False,
            id="uninitialized-options-in-declaration-list",
        ),
        pytest.param(
            "let a = 1, opts: any;\n"
            "if (a) opts = { apiKey: process.env.K };\n"
            "export const c = new OpenAI(opts);\n",
            True,
            id="uninitialized-options-in-declaration-list-conditional",
        ),
    ],
)
def test_ts_option_variable_counts_as_keyed_only_when_every_binding_is_keyed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    use_fallback: bool,
    helpers: str,
    needs_default_key: bool,
) -> None:
    if use_fallback:
        monkeypatch.setattr(ser, "_get_ts_parser", lambda _suffix: None)
    _write(
        tmp_path,
        {
            "package.json": json.dumps(
                {"name": "option-bindings", "dependencies": {"openai": "^4.0.0"}}
            ),
            "src/agent.ts": "import OpenAI from 'openai';\n" + helpers,
        },
    )
    res = analyze_env_and_runtime(tmp_path, ["src/agent.ts"], "custom_loop")
    required = res["env_vars"]["required"]
    assert ("OPENAI_API_KEY" in required) is needs_default_key


def test_ts_text_openai_explicit_key_scan_is_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_scan = ser._ts_scan_balanced
    scanned: list[int] = []

    def _counting_scan(
        content: str, start: int, open_ch: str, close_ch: str, max_len: int = 4096
    ) -> int | None:
        end = real_scan(content, start, open_ch, close_ch, max_len)
        stop = end if end is not None else min(len(content), start + max_len)
        scanned.append(stop - start)
        return end

    monkeypatch.setattr(ser, "_ts_scan_balanced", _counting_scan)

    no_openai = "const cfg = { a: 1, b: { c: 2 } };\n" * 5_000
    assert ser._ts_text_openai_key_scan(no_openai)[0] is False
    assert scanned == []

    adversarial = "x: {\n" * 200_000 + "const k = { apiKey: 'v' }; new OpenAI(x)\n"
    assert ser._ts_text_openai_key_scan(adversarial)[0] is False
    assert sum(scanned) <= ser._TS_TEXT_SCAN_BUDGET + 4096


def test_js_ts_runner_prefers_declared_ts_node_over_uninstalled_tsx(
    tmp_path: Path,
) -> None:
    """Static TS runtime detection must prefer declared ts-node over uninstalled tsx."""
    _write(
        tmp_path,
        {
            "package.json": json.dumps(
                {
                    "name": "express-ts-agent",
                    "dependencies": {"express": "^4.21.0"},
                    "devDependencies": {"ts-node": "^10.9.2", "typescript": "^5.7.0"},
                }
            ),
            "src/index.ts": (
                "import express from 'express';\n"
                "const app = express();\n"
                "app.get('/chat', (req, res) => res.send('ok'));\n"
                "app.listen(3000);\n"
            ),
        },
    )
    res = analyze_env_and_runtime(tmp_path, ["src/index.ts"], "custom_loop")
    assert res["run_mode"]["start_command"] == "npx ts-node src/index.ts"
