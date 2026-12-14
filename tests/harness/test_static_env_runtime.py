from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from fi.alk.harness import static_env_runtime as ser
from fi.alk.harness.scan_walk import walk_repo
from fi.alk.harness.static_env_runtime import analyze_env_and_runtime, analyze_env_vars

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
            "def connect():\n"
            "    try:\n"
            "        return connect_db(host=os.environ['DB_HOST'])\n"
            "    except Exception:\n"
            "        return None\n",
            ("DB_HOST",),
        ),
        (
            "try:\n"
            "    x = os.environ['OPT_KEY']\n"
            "except KeyError:\n"
            "    x = 'fallback'\n",
            (),
        ),
        (
            "def read_opt():\n"
            "    try:\n"
            "        return os.environ['OPT_KEY']\n"
            "    except KeyError:\n"
            "        return 'fallback'\n",
            (),
        ),
        (
            "try:\n    x = os.environ['OPT_KEY']\nexcept:\n    x = 'default'\n",
            (),
        ),
        (
            "from os import environ\n"
            "GROQ_API_KEY = environ.get('GROQ_API_KEY')\n"
            "GROQ_BASE_URL = environ.get('GROQ_BASE_URL')\n"
            "def make_llm():\n"
            "    return Client(api_key=GROQ_API_KEY, base_url=GROQ_BASE_URL)\n",
            ("GROQ_API_KEY", "GROQ_BASE_URL"),
        ),
        (
            "port = int(os.environ.get('DB_PORT', 3306))\n"
            "flag = os.environ.get('SHOW_ERROR_TRACEBACKS', '').lower() in {'1', 'true'}\n",
            (),
        ),
        (
            "token = os.getenv('API_TOKEN')\n"
            "if not token:\n"
            "    raise ValueError('missing')\n",
            ("API_TOKEN",),
        ),
        (
            "token = os.getenv('OPT_TOKEN')\nif token:\n    use(token)\n",
            (),
        ),
        (
            "if os.environ.get('LIVEKIT_WS_URL') and not os.environ.get('LIVEKIT_URL'):\n"
            "    os.environ['LIVEKIT_URL'] = os.environ['LIVEKIT_WS_URL']\n",
            (),
        ),
        (
            "def f(api_key=None):\n"
            "    return api_key or os.getenv('DIRECT_API_KEY', 'EMPTY')\n",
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
