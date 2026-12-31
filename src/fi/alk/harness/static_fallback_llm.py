from __future__ import annotations

import ast
import contextlib
import copy
import inspect
import json
import logging
import os
import posixpath
import re
import shlex
import time
from collections import deque
from pathlib import Path
from typing import Any

try:
    import anthropic
except ImportError:
    anthropic = None

from .backends.files import secret_text
from .static_env_runtime import (
    EXAMPLE_DIRS,
    LLM_PROVIDER_KEYS,
    MAX_ENV_NAMES,
    OBSERVABILITY_OPTIONAL_VARS,
    PLATFORM_DEFAULT_OPTIONAL_VARS,
    SKIP_DIRS,
    TELEPHONY_PROVIDER_KEYS,
    TEST_DOC_DIRS,
    VOICE_PROVIDER_KEYS,
    _clean_env_name,
    _is_observability_var,
    _is_safe_env_template,
    _is_test_filename,
    _is_within,
    _norm_rel,
    _safe_read_text,
    analyze_env_and_runtime,
)

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "claude-sonnet-5-5"

MODEL_PRICING_PER_MTOK: dict[str, tuple[float, float]] = {
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-4-6": (3.00, 15.00),
    "claude-sonnet-4-5": (3.00, 15.00),
    "claude-haiku-4-5": (1.00, 5.00),
    "claude-haiku-4-5-20251001": (1.00, 5.00),
    "claude-3-5-haiku-latest": (0.80, 4.00),
    "claude-3-5-haiku-20241022": (0.80, 4.00),
}

_CACHE_PRICING_PER_MTOK: dict[str, tuple[float, float]] = {
    "claude-sonnet-5-5": (2.50, 0.10),
    "claude-haiku-5-5": (0.125, 0.01),
    "claude-sonnet-4-6": (3.75, 0.30),
    "claude-sonnet-4-5": (3.75, 0.30),
    "claude-haiku-4-5": (1.25, 0.10),
    "claude-haiku-4-5-20251001": (1.25, 0.10),
    "claude-3-5-haiku-latest": (1.00, 0.08),
    "claude-3-5-haiku-20241022": (1.00, 0.08),
}

MAX_DOSSIER_CHARS = 48_000
MAX_OUTPUT_TOKENS = 2400
MAX_PROMPT_TEXT_CHARS = 38_000

CANONICAL_FRAMEWORKS = (
    "langchain",
    "langgraph",
    "crewai",
    "autogen",
    "openai_agents",
    "anthropic_sdk",
    "llamaindex",
    "pydantic_ai",
    "google_adk",
    "vercel_ai",
    "mastra",
    "livekit",
    "pipecat",
    "custom_loop",
    "other",
    "none",
)
VALID_FRAMEWORKS = frozenset(CANONICAL_FRAMEWORKS)

CORE_NAMED_FRAMEWORKS = frozenset(
    {
        "langchain",
        "langgraph",
        "crewai",
        "autogen",
        "openai_agents",
        "anthropic_sdk",
        "llamaindex",
        "pydantic_ai",
        "google_adk",
        "vercel_ai",
        "mastra",
        "livekit",
        "pipecat",
    }
)

FRAMEWORK_NORMALIZATION_MAP: dict[str, str] = {
    "langchain": "langchain",
    "langchain_js": "langchain",
    "langchain_ts": "langchain",
    "langchain_core": "langchain",
    "langgraph": "langgraph",
    "langgraph_js": "langgraph",
    "langgraph_ts": "langgraph",
    "crewai": "crewai",
    "crew_ai": "crewai",
    "autogen": "autogen",
    "ag2": "autogen",
    "autogen_agentchat": "autogen",
    "pyautogen": "autogen",
    "openai_agents": "openai_agents",
    "openai_agents_sdk": "openai_agents",
    "openai_agents_js": "openai_agents",
    "openai_agent": "openai_agents",
    "anthropic_sdk": "anthropic_sdk",
    "anthropic": "anthropic_sdk",
    "claude_sdk": "anthropic_sdk",
    "claude_agent_sdk": "anthropic_sdk",
    "claude_code_sdk": "anthropic_sdk",
    "llamaindex": "llamaindex",
    "llama_index": "llamaindex",
    "llamaindex_ts": "llamaindex",
    "pydantic_ai": "pydantic_ai",
    "pydanticai": "pydantic_ai",
    "google_adk": "google_adk",
    "adk": "google_adk",
    "vercel_ai": "vercel_ai",
    "vercel_ai_sdk": "vercel_ai",
    "ai_sdk": "vercel_ai",
    "mastra": "mastra",
    "mastra_ai": "mastra",
    "livekit": "livekit",
    "livekit_agents": "livekit",
    "pipecat": "pipecat",
    "pipecat_ai": "pipecat",
    "custom_loop": "custom_loop",
    "plain_sdk": "custom_loop",
    "custom": "custom_loop",
    "openai_sdk": "custom_loop",
    "other": "other",
    "vapi": "other",
    "retell": "other",
    "agno": "other",
    "phidata": "other",
    "strands": "other",
    "smolagents": "other",
    "dspy": "other",
    "browser_use": "other",
    "semantic_kernel": "other",
    "haystack": "other",
    "genkit": "other",
    "none": "none",
    "negative": "none",
}

FRAMEWORK_CORROBORATION_TOKENS: dict[str, tuple[str, ...]] = {
    "langchain": ("langchain", "@langchain"),
    "langgraph": ("langgraph", "stategraph", "messagegraph"),
    "crewai": ("crewai",),
    "autogen": ("autogen", "ag2"),
    "openai_agents": (
        "openai-agents",
        "@openai/agents",
        "from agents",
        "import agents",
        "openai_agents",
        "runner.run",
    ),
    "anthropic_sdk": (
        "anthropic",
        "claude_agent_sdk",
        "claude_code_sdk",
        "claude-agent-sdk",
        "@anthropic-ai",
    ),
    "llamaindex": (
        "llama_index",
        "llama-index",
        "llamaindex",
        "@llamaindex",
        "llama_agents",
    ),
    "pydantic_ai": ("pydantic_ai", "pydantic-ai"),
    "google_adk": ("google.adk", "google-adk", "@google/adk", "root_agent", "adk"),
    "vercel_ai": (
        "@ai-sdk",
        "from 'ai'",
        'from "ai"',
        '"ai":',
        "streamtext",
        "generatetext",
        "vercel",
    ),
    "mastra": ("mastra", "@mastra"),
    "livekit": ("livekit", "@livekit"),
    "pipecat": ("pipecat",),
}

VALID_RUN_MODES = frozenset({"http_server", "cli", "library", "compose", "none"})
VALID_INSTALL_FAMILIES = frozenset(
    {"uv", "poetry", "pip", "pipenv", "npm", "pnpm", "yarn", "bun", "docker", "none"}
)
VALID_CONFIDENCES = frozenset({"high", "medium", "low"})

CLEAR_STRUCTURAL_NEG_REASONS = frozenset(
    {
        "published_library_sdk",
        "pure_mcp_server",
        "docs_or_collection_root",
        "tutorial_or_course",
        "web_app_no_agent",
    }
)

ALL_VALID_NEG_REASONS = CLEAR_STRUCTURAL_NEG_REASONS | frozenset(
    {
        "single_shot_utility",
        "mock_or_test",
        "non_ai",
    }
)

CODE_EXTS = frozenset({".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"})
ENTRYPOINT_ALLOWED_BASENAMES = frozenset({"root_agent.yaml", "root_agent.yml"})
PROMPT_ALLOWED_EXTS = frozenset(
    {
        ".py",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".mjs",
        ".cjs",
        ".md",
        ".txt",
        ".j2",
        ".jinja",
        ".jinja2",
        ".prompt",
        ".yaml",
        ".yml",
        ".json",
        ".toml",
    }
)
DEDICATED_PROMPT_EXTS = frozenset(
    {".md", ".txt", ".j2", ".jinja", ".jinja2", ".prompt", ".yaml", ".yml"}
)
BINARY_ASSET_EXTS = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".ico",
        ".svg",
        ".bmp",
        ".tiff",
        ".pdf",
        ".zip",
        ".tar",
        ".gz",
        ".bz2",
        ".xz",
        ".7z",
        ".rar",
        ".whl",
        ".mp3",
        ".mp4",
        ".wav",
        ".ogg",
        ".mov",
        ".avi",
        ".webm",
        ".flac",
        ".woff",
        ".woff2",
        ".ttf",
        ".eot",
        ".otf",
        ".pyc",
        ".pyo",
        ".so",
        ".dylib",
        ".dll",
        ".exe",
        ".bin",
        ".db",
        ".sqlite",
        ".sqlite3",
        ".parquet",
        ".pt",
        ".pth",
        ".onnx",
        ".pkl",
        ".lockb",
        ".map",
        ".css",
        ".scss",
        ".less",
    }
)

DISALLOWED_PROMPT_BASENAMES = frozenset(
    {
        "readme.md",
        "readme.rst",
        "readme.txt",
        "changelog.md",
        "changes.md",
        "license",
        "license.md",
        "contributing.md",
        "code_of_conduct.md",
        "security.md",
    }
)
CI_META_DIRS = frozenset({".github", ".gitlab", ".circleci", ".husky", ".devcontainer"})

PRIORITY_BFS_DIRS = frozenset(
    {
        "src",
        "app",
        "apps",
        "agent",
        "agents",
        "backend",
        "server",
        "api",
        "core",
        "lib",
        "packages",
        "tools",
        "prompts",
        "config",
        "configs",
        "workflows",
        "graphs",
        "crews",
        "chains",
        "python",
        "bot",
        "cli",
        "services",
        "integrations",
    }
)

LOW_PRIORITY_BFS_DIRS = frozenset(
    {
        "assets",
        "static",
        "public",
        "images",
        "img",
        "media",
        "icons",
        "fonts",
        "styles",
        "css",
        "components",
        "migrations",
        "alembic",
        "locales",
        "i18n",
        "www",
        "website",
        "landing",
    }
)

FACTORY_TOOL_NAMES = frozenset(
    {
        "tool",
        "basetool",
        "basetoolset",
        "structuredtool",
        "functiontool",
        "queryenginetool",
        "subquestionqueryengine",
        "subquestionqueryenginetool",
        "toolspec",
        "functiontoolspec",
        "dynamictool",
        "dynamicstructuredtool",
        "createretrievertool",
        "create_retriever_tool",
        "agenttool",
        "createtool",
        "definetool",
        "mcpclient",
        "mcpserver",
        "codeagent",
        "agent",
        "client",
        "server",
        "runner",
        "manager",
        "handler",
        "engine",
        "service",
        "config",
        "registry",
        "router",
        "orchestrator",
        "llm",
        "model",
        "main",
        "run",
        "init",
        "not_given",
        "none",
    }
)

TOOL_REG_CONTEXT_RE = re.compile(
    r"(?:@(?:[a-zA-Z0-9_.]+\.)?(?:tool|function_tool|tool_plain|beta_tool|beta_async_tool|ai_callable|llm_tool|mcp_tool)\b|"
    r"\b(?:BaseTool|StructuredTool|FunctionTool|QueryEngineTool|FlowsFunctionSchema|FunctionSchema|ToolSchema|"
    r"create_retriever_tool|register_function|bind_tools|defineTool|createTool|asTool|tool_choice|"
    r"function_declarations|input_schema|inputSchema|Tool\s*\(|tools\s*[:=]|functions\s*[:=]|tool\s*(?:<[^>]+>)?\s*\())",
    re.IGNORECASE,
)

_PEM_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)"
)

SECRET_VALUE_REDACT_RE = re.compile(
    r"(?:sk-(?:ant-|proj-|live_|test_)?[a-zA-Z0-9_-]{16,}|"
    r"[rp]k_(?:live|test)_[a-zA-Z0-9]{16,}|"
    r"AIza[0-9A-Za-z_-]{20,}|"
    r"gh[pousr]_[A-Za-z0-9]{20,}|"
    r"github_pat_[A-Za-z0-9_]{20,}|"
    r"xox[baprs]-[a-zA-Z0-9-]{16,}|"
    r"(?:AKIA|ASIA)[0-9A-Z]{16}|"
    r"hf_[a-zA-Z0-9]{20,}|"
    r"gsk_[a-zA-Z0-9]{20,}|"
    r"pplx-[a-zA-Z0-9]{20,}|"
    r"r8_[a-zA-Z0-9]{20,}|"
    r"tvly-[a-zA-Z0-9_-]{16,}|"
    r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}|"
    r"(?<=Bearer\s)[A-Za-z0-9._-]{20,})"
)

PROMPT_WINDOW_RE = re.compile(
    r"""(?:\bChatPromptTemplate\b|\bSystemMessage\b|['"]role['"]\s*:\s*['"]system['"]|\brole\s*[:=]\s*['"]system['"]|"""
    r"""\bsystem_prompt\b|\bsystem_message\b|\bsystemPrompt\b|\bsystemMessage\b|\bsystem_instruction\b|"""
    r"""\bSYSTEM_PROMPT\b|\bSYSTEM\s*=|\binstructions\s*[:=]|\binstruction\s*[:=]|\bbackstory\s*[:=]|"""
    r"""@agent\.(?:instructions|system_prompt)\b)""",
    re.IGNORECASE,
)

TOOL_HINT_PY_RE = re.compile(
    r"""(?:@(?:[a-zA-Z0-9_.]+\.)?(?:tool|function_tool|tool_plain|beta_tool|beta_async_tool|ai_callable|llm_tool|mcp_tool)\b[^\n]*\n\s*(?:async\s+)?def\s+([a-zA-Z_][a-zA-Z0-9_]*))"""
    r"""|(?:class\s+([A-Z][a-zA-Z0-9_]*)\s*\([^)]*(?:BaseTool|StructuredTool|DynamicTool|CoreTool|AgentTool)[^)]*\))"""
    r"""|(?:\b(?:Tool|StructuredTool|FunctionTool|QueryEngineTool|FlowsFunctionSchema)\s*\([^)]{0,180}?\bname\s*=\s*['"]([^'"\n]{2,72})['"])""",
)

TOOL_HINT_JS_RE = re.compile(
    r"""(?:(?:defineTool|createTool|DynamicTool|DynamicStructuredTool)\s*\(\s*\{[^}]{0,220}?\b(?:id|name)\s*:\s*['"`]([^'"`\n]{2,72})['"`])"""
    r"""|(?:\b([a-zA-Z_][a-zA-Z0-9_]{1,48})\s*:\s*tool\s*(?:<[^>]+>)?\s*\(\s*\{)"""
    r"""|(?:\.asTool\s*\(\s*\{[^}]{0,160}?\btoolName\s*:\s*['"`]([^'"`\n]{2,72})['"`])""",
)

LLM_CODE_SIGNAL_RE = re.compile(
    r"""(?:\b(?:openai|anthropic|langchain|langgraph|crewai|autogen|ag2|llamaindex|llama_index|pydantic_ai|"""
    r"""google\.adk|google\.genai|generativeai|livekit|pipecat|mastra|litellm|groq|mistralai|cohere|"""
    r"""agno|phidata|strands|smolagents|dspy|browser_use|semantic_kernel|haystack|voltagent|lazyllm|omagent|"""
    r"""@ai-sdk|@anthropic-ai|@openai/agents|@google/genai|@mastra|@livekit|"""
    r"""chat\.completions|messages\.create|responses\.create|generateText|streamText|"""
    r"""StateGraph|AgentExecutor|create_react_agent|create_agent|LlmAgent|AssistantAgent|"""
    r"""ChatOpenAI|ChatAnthropic|AsyncOpenAI|AsyncAnthropic|GenerativeModel|root_agent|vllm|ollama)\b)""",
    re.IGNORECASE,
)

SDK_ENV_CORROBORATION: dict[str, tuple[str, ...]] = {
    "OPENAI_API_KEY": (
        "import openai",
        "from openai",
        "langchain_openai",
        "chatopenai",
        "asyncopenai",
        "@ai-sdk/openai",
        "@openai/agents",
        "from agents",
    ),
    "ANTHROPIC_API_KEY": (
        "import anthropic",
        "from anthropic",
        "langchain_anthropic",
        "chatanthropic",
        "asyncanthropic",
        "@anthropic-ai",
        "claude_agent_sdk",
        "claude_code_sdk",
    ),
    "GOOGLE_API_KEY": (
        "google.genai",
        "google.adk",
        "google.generativeai",
        "langchain_google",
        "chatgooglegenerativeai",
        "@google/genai",
        "@google/adk",
    ),
    "GEMINI_API_KEY": (
        "google.genai",
        "google.generativeai",
        "langchain_google",
        "@google/genai",
    ),
    "GOOGLE_GENERATIVE_AI_API_KEY": ("@ai-sdk/google",),
    "GROQ_API_KEY": (
        "import groq",
        "from groq",
        "langchain_groq",
        "chatgroq",
        "@ai-sdk/groq",
    ),
    "MISTRAL_API_KEY": ("mistralai", "langchain_mistralai", "@ai-sdk/mistral"),
    "COHERE_API_KEY": (
        "import cohere",
        "from cohere",
        "langchain_cohere",
        "@ai-sdk/cohere",
    ),
    "OPENROUTER_API_KEY": ("openrouter",),
    "TOGETHER_API_KEY": ("together",),
    "FIREWORKS_API_KEY": ("fireworks",),
    "DEEPSEEK_API_KEY": ("deepseek",),
    "XAI_API_KEY": ("xai_sdk", "langchain_xai", "@ai-sdk/xai", "api.x.ai"),
    "CEREBRAS_API_KEY": ("cerebras",),
    "AZURE_OPENAI_API_KEY": (
        "azureopenai",
        "azurechatopenai",
        "langchain_openai",
        "@ai-sdk/azure",
    ),
    "AZURE_OPENAI_ENDPOINT": ("azureopenai", "azurechatopenai", "@ai-sdk/azure"),
    "PERPLEXITY_API_KEY": ("perplexity",),
    "DEEPGRAM_API_KEY": ("deepgram",),
    "CARTESIA_API_KEY": ("cartesia",),
    "ELEVENLABS_API_KEY": ("elevenlabs", "eleven_labs"),
    "ASSEMBLYAI_API_KEY": ("assemblyai",),
    "RIME_API_KEY": ("rime",),
    "LIVEKIT_URL": ("livekit",),
    "LIVEKIT_API_KEY": ("livekit",),
    "LIVEKIT_API_SECRET": ("livekit",),
    "TAVILY_API_KEY": ("tavily",),
    "EXA_API_KEY": ("exa_py", "exa-js", "exa("),
    "SERPER_API_KEY": ("serper",),
    "SERPAPI_API_KEY": ("serpapi",),
    "FIRECRAWL_API_KEY": ("firecrawl",),
    "COMPOSIO_API_KEY": ("composio",),
    "VAPI_API_KEY": ("vapi",),
    "RETELL_API_KEY": ("retell",),
    "NEBIUS_API_KEY": ("nebius",),
    "DASHSCOPE_API_KEY": ("dashscope",),
    "NVIDIA_API_KEY": ("langchain_nvidia", "nvidia_ai_endpoints"),
    "MOONSHOT_API_KEY": ("moonshot",),
    "ZHIPUAI_API_KEY": ("zhipuai",),
    "ZAI_API_KEY": ("zhipuai", "api.z.ai"),
    "AI_GATEWAY_API_KEY": ("ai-gateway", "gateway"),
    "VERCEL_AI_GATEWAY_API_KEY": ("ai-gateway", "vercel"),
    "GOOGLE_CLOUD_PROJECT": ("vertexai", "google.cloud", "google.adk", "aiplatform"),
}

ALL_LLM_PROVIDER_KEYS = LLM_PROVIDER_KEYS | frozenset(
    {
        "NEBIUS_API_KEY",
        "DASHSCOPE_API_KEY",
        "NVIDIA_API_KEY",
        "NOVITA_API_KEY",
        "MOONSHOT_API_KEY",
        "ZHIPUAI_API_KEY",
        "ZAI_API_KEY",
        "AI_GATEWAY_API_KEY",
        "VERCEL_AI_GATEWAY_API_KEY",
        "MINIMAX_API_KEY",
        "SILICONFLOW_API_KEY",
        "ARK_API_KEY",
        "BAILIAN_API_KEY",
        "SAMBANOVA_API_KEY",
        "BEDROCK_API_KEY",
    }
)

KNOWN_PROVIDER_ENV_KEYS = (
    ALL_LLM_PROVIDER_KEYS
    | VOICE_PROVIDER_KEYS
    | TELEPHONY_PROVIDER_KEYS
    | frozenset(
        {
            "LIVEKIT_URL",
            "LIVEKIT_API_KEY",
            "LIVEKIT_API_SECRET",
            "AZURE_OPENAI_ENDPOINT",
            "AZURE_OPENAI_DEPLOYMENT_NAME",
            "GOOGLE_CLOUD_PROJECT",
            "TAVILY_API_KEY",
            "EXA_API_KEY",
            "SERPER_API_KEY",
            "SERPAPI_API_KEY",
            "FIRECRAWL_API_KEY",
            "COMPOSIO_API_KEY",
            "VAPI_API_KEY",
            "RETELL_API_KEY",
        }
    )
)

HARD_STATIC_EVIDENCE_TAGS = (
    ":environ_subscript",
    ":strict_read",
    ":guard_raise",
    ":inline_guard",
    ":assert",
    ":ts_requireEnv",
    ":ts_non_null",
    ":ts_schema_req",
    ":ts_guard_throw",
    ":ts_var_guard",
    ":ts_registry_req",
    ":envalid_req",
    ":effect_config_req",
)

DIRECT_RUN_CMD_PREFIXES = (
    "uvicorn ",
    "gunicorn ",
    "hypercorn ",
    "fastapi ",
    "streamlit ",
    "chainlit ",
    "gradio ",
    "langgraph ",
    "adk ",
    "mastra ",
    "crewai ",
    "npx ",
    "next ",
    "python ",
    "python3 ",
    "uv run ",
    "poetry run ",
    "bun run ",
    "node ",
    "flask ",
)

LOCKFILE_INSTALL_FAMILIES = frozenset({"uv", "poetry", "pipenv", "pnpm", "bun", "yarn"})

ROOT_FRAMEWORK_RUNNER_RE = re.compile(
    r"^(?:npx\s+(?:next|vite|astro|nuxt|nest|wrangler|tsx)|bun\s+run\s+\S+\.tsx?|uvicorn|gunicorn|hypercorn|fastapi|flask\s+run|mastra\s+(?:dev|start)|langgraph\s+dev|adk\s+(?:web|api_server)|crewai\s+run|streamlit\s+run|chainlit\s+run|gradio)\b",
    re.IGNORECASE,
)
HTTP_SERVER_CMD_RE = re.compile(
    r"^(?:(?:uv|poetry)\s+run\s+)?(?:uvicorn|gunicorn|hypercorn|fastapi|flask\s+run|streamlit\s+run|chainlit\s+run|gradio|mastra\s+(?:dev|start)|langgraph\s+dev|adk\s+(?:web|api_server)|npx\s+(?:next|vite|astro|nuxt|nest))\b",
    re.IGNORECASE,
)
CONCRETE_RUNNER_TOKENS = frozenset(
    {
        "python",
        "python3",
        "uvicorn",
        "gunicorn",
        "hypercorn",
        "fastapi",
        "flask",
        "streamlit",
        "chainlit",
        "gradio",
        "langgraph",
        "crewai",
        "adk",
        "mastra",
        "pipecat",
        "livekit",
        "next",
        "vite",
        "nuxt",
        "astro",
        "node",
        "tsx",
        "npx",
        "deno",
        "docker",
    }
)
GENERIC_PM_WRAPPER_RE = re.compile(
    r"^(?:npm|pnpm|yarn|bun)(?:\s+run)?\s+(?:dev|start|serve)$",
    re.IGNORECASE,
)
RUNNABLE_APP_BASENAMES = frozenset(
    {
        "main.py",
        "__main__.py",
        "app.py",
        "server.py",
        "manage.py",
        "cli.py",
        "bot.py",
        "run.py",
        "server.ts",
        "server.js",
    }
)

HOLISTIC_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "agent_found",
        "agent_confidence",
        "non_agent_reason",
        "entrypoints",
        "framework",
        "tools",
        "has_prompt",
        "prompt_files",
        "prompt_excerpt",
        "required_env_vars",
        "optional_env_vars",
        "either_or_env_groups",
        "run_mode",
        "install_family",
        "install_command",
        "start_command",
    ],
    "properties": {
        "agent_found": {"type": "boolean"},
        "agent_confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        "non_agent_reason": {
            "type": "string",
            "enum": [
                "none",
                "published_library_sdk",
                "pure_mcp_server",
                "single_shot_utility",
                "docs_or_collection_root",
                "tutorial_or_course",
                "web_app_no_agent",
                "mock_or_test",
                "non_ai",
            ],
        },
        "entrypoints": {"type": "array", "items": {"type": "string"}},
        "framework": {"type": "string", "enum": list(CANONICAL_FRAMEWORKS)},
        "tools": {"type": "array", "items": {"type": "string"}},
        "has_prompt": {"type": "boolean"},
        "prompt_files": {"type": "array", "items": {"type": "string"}},
        "prompt_excerpt": {"type": "string"},
        "required_env_vars": {"type": "array", "items": {"type": "string"}},
        "optional_env_vars": {"type": "array", "items": {"type": "string"}},
        "either_or_env_groups": {
            "type": "array",
            "items": {"type": "array", "items": {"type": "string"}},
        },
        "run_mode": {
            "type": "string",
            "enum": ["http_server", "cli", "library", "compose", "none"],
        },
        "install_family": {
            "type": "string",
            "enum": [
                "uv",
                "poetry",
                "pip",
                "pipenv",
                "npm",
                "pnpm",
                "yarn",
                "bun",
                "docker",
                "none",
            ],
        },
        "install_command": {"type": "string"},
        "start_command": {"type": "string"},
    },
}

SYSTEM_PROMPT = (
    "You are an independent, neutral static code auditor analyzing a repository dossier to produce exact ground-truth "
    "values for ALL 6 detection fields. Base every answer strictly on the actual manifests, file tree, AST evidence, "
    "and source excerpts shown. Never invent file paths, tools, env vars, or prompts.\n\n"
    "1. agent_found, agent_confidence, non_agent_reason, entrypoints:\n"
    "- Judge objectively from the code whether this target is a real AI agent or a non-agent:\n"
    "- agent_found=true ONLY when this target contains real runnable or importable AI agent code (an LLM agent, "
    "graph, crew, workflow, voice agent, or custom LLM tool/chat loop — including a runnable single-agent starter, "
    "template, cookbook demo, or single-framework runnable agent suite).\n"
    "- agent_found=false for:\n"
    "  * published_library_sdk: a published SDK, framework, library, guard, plugin, or provider-adapter package/monorepo "
    "(e.g., packages/*-sdk, packages/*-provider, SDK handler modules, library pyproject.toml/package.json with no "
    "standalone runnable agent app) EVEN IF it includes an examples/ folder! (Do NOT mark an application or browser-"
    "extension agent monorepo like packages/core + packages/extension or packages/app with real agent tools and system "
    "prompts as published_library_sdk — those ARE real agents with agent_found=true!)\n"
    "  * pure_mcp_server: an MCP tool server exposing @mcp.tool / FastMCP / McpServer endpoints to external clients "
    "with ZERO internal LLM/agent loop of its own.\n"
    "  * single_shot_utility: a plain non-agentic single-shot LLM wrapper, prompt utility, or UI kit with no agent loop.\n"
    "  * docs_or_collection_root: a docs site, awesome-list, or multi-project workshop/tutorial collection root "
    "containing unrelated sub-projects in sibling folders with NO unified root app/launcher (unless the target itself "
    "is one of those subfolders).\n"
    "  * tutorial_or_course: notebooks-only (.ipynb) or prose course with ZERO runnable .py/.ts/.js agent files.\n"
    "  * web_app_no_agent, mock_or_test, or non_ai. (Note: a LiveKit/Pipecat voice-agent starter app with livekit-client "
    "or @livekit/components-react and a token/connection route IS a real agent with agent_found=true, framework='livekit'!)\n"
    "- Set agent_confidence='high' whenever the shown evidence makes agent_found clear (either true or false); use "
    "'medium' only when genuinely uncertain.\n"
    "- entrypoints: 1-4 exact relative file paths from FILE_TREE to the primary runnable launcher(s) and/or main "
    "agent/graph/crew definition file(s). NEVER include tests (tests/, test_*.py, *.test.ts), docs, .github/, or "
    "secondary helper/simulator/MCP-tool scripts when a primary launcher exists. NEVER pick examples/ on a published "
    "library/SDK root. Must be [] when agent_found=false.\n\n"
    "2. framework (exact canonical value):\n"
    "- Choose ONE of: langchain, langgraph, crewai, autogen, openai_agents, anthropic_sdk, llamaindex, pydantic_ai, "
    "google_adk, vercel_ai, mastra, livekit, pipecat, custom_loop, other, none.\n"
    "- Precedence: langgraph supersedes langchain; openai_agents supersedes custom_loop; claude-agent-sdk / "
    "@anthropic-ai/claude-agent-sdk / anthropic client loops -> anthropic_sdk; plain OpenAI/Google GenAI/LiteLLM/Groq/"
    "Bedrock custom loops -> custom_loop; named non-core agent frameworks (agno, phidata, strands, smolagents, dspy, "
    "browser_use, vapi, retell, semantic_kernel, haystack, genkit, swarms, atomic_agents, camel, metagpt, praisonai, "
    "griptape, letta, pocketflow, lazyllm, voltagent) -> other; agent_found=false -> none. In multi-example repos, "
    "pick the dominant framework used by the majority of agent folders/entrypoints.\n\n"
    "3. tools:\n"
    "- Return exact names of ALL real tools explicitly registered/exposed to the agent across the repo (@tool, "
    "@function_tool, @agent.tool, @beta_tool, @llm.ai_callable, BaseTool subclasses, Tool/StructuredTool/FunctionTool/"
    "QueryEngineTool, FlowsFunctionSchema, register_function, functions passed to tools=[...]/bind_tools(...), Vercel "
    "AI tool({...}) keys, defineTool/createTool, .asTool, OpenAI/Anthropic JSON tool schemas, or MCP tools explicitly "
    "wired into the agent).\n"
    "- Use the explicit name/id/toolName string (preserving spaces/punctuation if defined as e.g. Tool(name='Search "
    "the internet')) and keep exact class/symbol names (e.g. FirecrawlTools, NOT shortened to Firecrawl). NEVER emit "
    "factory/class names (StructuredTool, FunctionTool, QueryEngineTool, BaseTool, createTool, defineTool). For Claude "
    "Agent SDK apps, include built-in allowed_tools (Read, Write, Edit, Glob, Grep, WebSearch, WebFetch, Bash) when the "
    "agent configures allowed_tools with no custom tool functions, but when a repo defines custom @tool/tool functions "
    "list those custom tools instead of replacing them with Claude SDK built-in permission names.\n"
    "- IMPORTANT: ast_unverified_tool_candidates often contains noisy helper functions, HTTP routes, CLI commands, or "
    "unused subpackage symbols — verify carefully against the source and DROP all non-tools! However, when "
    "ast_unverified_tool_candidates shows explicit tool declarations (createTool, @tool, @function_tool, BaseTool, "
    "StructuredTool, FunctionTool, vercel_tool) in non-test agent packages outside the top source excerpts, keep those "
    "real tools! Return [] for chat-only agents with no agent tools or when agent_found=false.\n\n"
    "4. has_prompt, prompt_files, prompt_excerpt:\n"
    "- has_prompt=true if the agent defines a system prompt, agent instructions, CrewAI role/goal/backstory, or system "
    "message (inline, constant, YAML, .md, .txt, .j2).\n"
    "- prompt_files: exact relative paths from FILE_TREE containing the system prompt(s) (prefer dedicated *prompt* / "
    "agents.yaml / tasks.yaml / instructions / System*.md files when present). NEVER pick .github/, README*, "
    "CHANGELOG*, docs/, tests/, or React UI component files.\n"
    "- prompt_excerpt: 80-400 chars copied VERBATIM from the actual system prompt text inside prompt_files. "
    "Empty string and [] when has_prompt=false or agent_found=false.\n\n"
    "5. required_env_vars, optional_env_vars, either_or_env_groups:\n"
    "- UPPERCASE POSIX env var names ONLY, mutually disjoint across all three fields. Exclude OS noise (PATH, HOME, "
    "USER, NODE_ENV, PYTHONPATH). Return empty arrays when agent_found=false.\n"
    "- required_env_vars: ONLY vars strictly needed to boot and run the core agent under its default config (hard code "
    "reads os.environ['X'] / guarded raises / required BaseSettings or Zod fields, single default cloud LLM key such as "
    "OPENAI_API_KEY/ANTHROPIC_API_KEY/GOOGLE_API_KEY/NEBIUS_API_KEY/GROQ_API_KEY/DEEPSEEK_API_KEY/OPENROUTER_API_KEY, "
    "default voice STT/TTS keys DEEPGRAM_API_KEY/CARTESIA_API_KEY/ELEVENLABS_API_KEY/ASSEMBLYAI_API_KEY, LiveKit triad "
    "LIVEKIT_URL/LIVEKIT_API_KEY/LIVEKIT_API_SECRET, core DB/auth keys DATABASE_URL/POSTGRES_URL/AUTH_SECRET/"
    "JWT_SECRET_KEY/GOOGLE_CLOUD_PROJECT, or hardcoded default tool keys like TAVILY_API_KEY/FIRECRAWL_API_KEY). "
    "In voice+LLM pipelines (Pipecat/LiveKit), keep BOTH the LLM provider key AND separate STT/TTS provider keys in "
    "required_env_vars when different providers are used together. A cloud-LLM agent almost ALWAYS needs at least one "
    "LLM credential in required_env_vars or either_or_env_groups — do NOT demote the sole cloud LLM API key (e.g. "
    "OPENAI_API_KEY, ANTHROPIC_API_KEY, NEBIUS_API_KEY) to optional_env_vars just because .env.example or process.env "
    "reads it without throwing immediately, or because Ollama is an optional fallback. Return BOTH required_env_vars=[] "
    "AND either_or_env_groups=[] ONLY when the agent runs 100% locally, loads credentials exclusively from a config "
    "file (e.g. AutoGen OAI_CONFIG_LIST JSON with zero env var reads), or genuinely needs zero env vars.\n"
    "- either_or_env_groups: groups of 2+ genuinely interchangeable multi-provider LLM API keys where ONLY ONE key is "
    "needed (e.g. [['ANTHROPIC_API_KEY', 'OPENAI_API_KEY']]). Do NOT put ['GOOGLE_API_KEY', 'GOOGLE_CLOUD_PROJECT'] in "
    "either_or_env_groups — put whichever mode the repo actually configures (GOOGLE_API_KEY for Gemini API key repos, "
    "or GOOGLE_CLOUD_PROJECT for Vertex AI repos) directly in required_env_vars. Do not dump interchangeable "
    "multi-provider keys into required, and do not turn a single required default key into an either_or_group.\n"
    "- optional_env_vars: up to 25 vars with real code defaults, docker-compose defaulted/hardcoded infra vars (only "
    "when actually defaulted in compose), observability/tracing (LANGSMITH_*, LANGCHAIN_TRACING*, LANGFUSE_*, OTEL_*, "
    "SENTRY_DSN), tuning knobs (PORT, HOST, LOG_LEVEL, DEBUG, MODEL_NAME), and optional tools.\n\n"
    "6. run_mode, install_family, install_command, start_command:\n"
    "- run_mode: http_server (FastAPI/Flask/Express/Hono/Next.js/Streamlit/Gradio/Chainlit/LangGraph server/ADK web/"
    "Mastra dev/A2A server), cli (terminal script/CLI/Click/Typer/LiveKit worker/CrewAI run/bot), library (exports agent "
    "with no HTTP server and no CLI launcher), compose (multi-service docker-compose.yml is primary), or none.\n"
    "- install_family: respect lockfiles (uv.lock/[tool.uv]->uv, poetry.lock/[tool.poetry]->poetry, Pipfile->pipenv, "
    "requirements*.txt/pyproject.toml/setup.py->pip, pnpm-lock.yaml->pnpm, bun.lock*->bun, yarn.lock->yarn, "
    "package-lock.json/package.json->npm, Dockerfile-only->docker, else none). Check nested and parent manifests for "
    "subfolders; return 'none' if genuinely no dependency manifest or Dockerfile exists.\n"
    "- start_command: concrete primary launcher command derived from manifests, README, and source code. ALWAYS prefer "
    "explicit runners (uvicorn, gunicorn, fastapi, streamlit run, chainlit run, langgraph dev, adk web, crewai run, "
    "mastra dev, npx next dev, npx vite, npx astro dev, npx tsx <file>.ts, bun run <file>.ts, uv run python <main>.py, "
    "python <main>.py) over opaque [project.scripts] console-script aliases (uv run <pkg-script>) or generic "
    "npm/pnpm/yarn/bun run dev/start wrappers whenever an explicit HTTP server or runnable Python/TS launcher exists! "
    "Use paths relative to the target subfolder (never prepend parent repo subfolder prefixes). Only emit "
    "'npm run dev'/'pnpm run dev' for workspace/composite dev orchestrators. NEVER emit 'node <file>.ts', 'node "
    "<file>.tsx', or './foo.sh' shell wrappers when a Python/Node/TS/CLI runner exists. Deprioritize helper/simulation/"
    "exercise/MCP-tool scripts (simulate.py, exercise.py, *_mcp.py, packages/mcp/*). Only emit 'docker compose up' "
    "when run_mode='compose'."
)


def _resolve_anthropic_api_key() -> str:
    return os.environ.get("ANTHROPIC_API_KEY", "").strip()


def _estimate_cost_usd(
    model_id: str,
    input_tokens: int,
    output_tokens: int,
    cache_write_tokens: int = 0,
    cache_read_tokens: int = 0,
) -> float:
    low = (model_id or "").lower()
    in_rate, out_rate = (2.00, 10.00)
    cw_rate, cr_rate = (2.50, 0.10)
    for key, rates in MODEL_PRICING_PER_MTOK.items():
        if low == key or low.startswith(key):
            in_rate, out_rate = rates
            cw_rate, cr_rate = _CACHE_PRICING_PER_MTOK.get(
                key, (in_rate * 1.25, in_rate * 0.1)
            )
            break
    else:
        if "haiku-5-5" in low or "haiku-5.5" in low:
            in_rate, out_rate, cw_rate, cr_rate = (0.10, 0.50, 0.125, 0.01)
        elif "haiku-4-5" in low or "haiku-4.5" in low:
            in_rate, out_rate, cw_rate, cr_rate = (1.00, 5.00, 1.25, 0.10)
        elif "3-5-haiku" in low:
            in_rate, out_rate, cw_rate, cr_rate = (0.80, 4.00, 1.00, 0.08)
        elif "sonnet-5-5" in low or "sonnet-5.5" in low:
            in_rate, out_rate, cw_rate, cr_rate = (2.00, 10.00, 2.50, 0.10)
        elif "sonnet" in low:
            in_rate, out_rate, cw_rate, cr_rate = (3.00, 15.00, 3.75, 0.30)
    cost = (
        input_tokens * in_rate
        + output_tokens * out_rate
        + cache_write_tokens * cw_rate
        + cache_read_tokens * cr_rate
    ) / 1_000_000.0
    return round(cost, 8)


def _should_trigger_llm(
    target_dir: Path, static_result: dict[str, Any]
) -> tuple[bool, list[str], str]:
    del target_dir
    agent_found = bool(static_result.get("agent_found"))
    agent_conf = str(static_result.get("agent_confidence") or "high").lower()
    has_llm_signals = bool(static_result.get("has_llm_or_agent_signals"))
    struct_neg = str(static_result.get("structural_negative_reason") or "").strip()
    borderline = bool(static_result.get("borderline_agent"))
    entrypoints = static_result.get("entrypoints") or []

    raw_fw = static_result.get("framework")
    if isinstance(raw_fw, dict):
        fw = str(raw_fw.get("primary") or raw_fw.get("name") or "none").lower()
        fw_conf = str(
            raw_fw.get("confidence")
            or static_result.get("framework_confidence")
            or "high"
        ).lower()
    else:
        fw = str(raw_fw or "none").lower()
        fw_conf = str(static_result.get("framework_confidence") or "high").lower()

    if not agent_found:
        if not has_llm_signals:
            return False, [], "clear_negative_no_signals"
        if struct_neg and agent_conf == "high" and not borderline:
            return False, [], "clear_structural_negative"
        return True, ["borderline_negative_agent"], ""

    tools_conf = str(static_result.get("tools_confidence") or "high").lower()
    prompt_conf = str(
        (static_result.get("prompt") or {}).get("confidence") or "high"
    ).lower()
    env_conf = str(
        (static_result.get("env_vars") or {}).get("confidence") or "high"
    ).lower()
    rm_conf = str(
        (static_result.get("run_mode") or {}).get("confidence") or "high"
    ).lower()
    is_lib_manifest = bool(
        (static_result.get("walk_meta") or {}).get("is_library_like_manifest")
    )

    reasons: list[str] = []
    if borderline or agent_conf != "high":
        reasons.append("borderline_agent")
    if fw in ("custom_loop", "other", "unknown", "none", ""):
        reasons.append("custom_or_other_fw")
    if fw_conf != "high":
        reasons.append("fw_non_high")
    if len(entrypoints) != 1:
        reasons.append("multi_or_empty_entrypoint")
    if tools_conf != "high":
        reasons.append("tools_non_high")
    if prompt_conf != "high":
        reasons.append("prompt_non_high")
    if env_conf != "high":
        reasons.append("env_non_high")
    if rm_conf != "high":
        reasons.append("run_mode_non_high")
    if is_lib_manifest:
        reasons.append("library_like_manifest")

    if not reasons:
        return False, [], "simple_high_confidence_agent"

    return True, reasons, ""


def _redact_text(text: str) -> str:
    cleaned = _PEM_PRIVATE_KEY_RE.sub("<REDACTED_PRIVATE_KEY>", text)
    return SECRET_VALUE_REDACT_RE.sub("<REDACTED>", cleaned)


def _strip_rel_prefix(raw: str) -> str:
    clean = str(raw or "").strip().replace("\\", "/")
    while clean.startswith("./"):
        clean = clean[2:]
    return clean.lstrip("/")


def _is_secret_rel(rel_posix: str, path: Path | None = None) -> bool:
    clean = _strip_rel_prefix(rel_posix)
    if not clean:
        return False
    target_path = path if path is not None else Path(clean)
    if _is_safe_env_template(target_path):
        return False
    return secret_text(clean, env_allowed=False)


def _has_symlink_component(root: Path, rel_posix: str) -> bool:
    cur = root
    for part in rel_posix.split("/"):
        if not part or part == ".":
            continue
        cur = cur / part
        try:
            if cur.is_symlink():
                return True
        except OSError:
            return True
    return False


def _resolve_confined_file(
    raw_rel: str,
    target_dir: Path,
    valid_map: dict[str, Path] | None = None,
) -> tuple[Path, str] | None:
    clean = _strip_rel_prefix(raw_rel)
    if not clean or ".." in clean.split("/"):
        return None
    if _is_secret_rel(clean):
        return None
    if _has_symlink_component(target_dir, clean):
        return None
    cand = valid_map.get(clean) if valid_map is not None else None
    if cand is None:
        cand = target_dir / clean
    try:
        if cand.is_symlink() or not cand.is_file():
            return None
        resolved = cand.resolve()
    except OSError:
        return None
    if not resolved.is_relative_to(target_dir):
        return None
    norm_rel = _norm_rel(resolved, target_dir)
    if not norm_rel or ".." in norm_rel.split("/") or _is_secret_rel(norm_rel, cand):
        return None
    return cand, norm_rel


def _is_ci_or_meta_rel(rel_posix: str) -> bool:
    low = rel_posix.lower().strip("/")
    parts = low.split("/")
    if parts and parts[0] in CI_META_DIRS:
        return True
    if any(p in TEST_DOC_DIRS for p in parts[:-1]):
        return True
    fname = parts[-1] if parts else ""
    if fname in DISALLOWED_PROMPT_BASENAMES:
        return True
    return _is_test_filename(fname)


def _is_example_rel(rel_posix: str) -> bool:
    parts = rel_posix.lower().strip("/").split("/")
    return any(p in EXAMPLE_DIRS for p in parts[:-1])


def _list_repo_files_fast(
    target_dir: Path, max_files: int = 1200
) -> tuple[list[tuple[Path, str]], dict[str, Path], dict[str, str]]:
    found: list[tuple[Path, str]] = []
    valid_map: dict[str, Path] = {}
    lower_map: dict[str, str] = {}
    tier0: deque[tuple[str, str]] = deque([(str(target_dir), "")])
    tier1: deque[tuple[str, str]] = deque()
    tier2: deque[tuple[str, str]] = deque()
    visited = 0
    while (tier0 or tier1 or tier2) and len(found) < max_files and visited < 2000:
        if tier0:
            cur_str, rel_dir = tier0.popleft()
        elif tier1:
            cur_str, rel_dir = tier1.popleft()
        else:
            cur_str, rel_dir = tier2.popleft()
        visited += 1
        try:
            with os.scandir(cur_str) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            continue
        for ent in entries:
            if ent.is_symlink():
                continue
            name = ent.name
            low = name.lower()
            if ent.is_dir(follow_symlinks=False):
                if (
                    name in SKIP_DIRS
                    or low in SKIP_DIRS
                    or low in TEST_DOC_DIRS
                    or low in CI_META_DIRS
                ):
                    continue
                child_rel = f"{rel_dir}/{name}" if rel_dir else name
                if secret_text(child_rel, env_allowed=False):
                    continue
                if low in PRIORITY_BFS_DIRS:
                    tier0.append((ent.path, child_rel))
                elif low in LOW_PRIORITY_BFS_DIRS:
                    tier2.append((ent.path, child_rel))
                else:
                    tier1.append((ent.path, child_rel))
            elif ent.is_file(follow_symlinks=False):
                dot = low.rfind(".")
                ext = low[dot:] if dot != -1 else ""
                if ext in BINARY_ASSET_EXTS:
                    continue
                p = Path(ent.path)
                rel = f"{rel_dir}/{name}" if rel_dir else name
                if _is_secret_rel(rel, p):
                    continue
                if _is_test_filename(name):
                    continue
                found.append((p, rel))
                valid_map[rel] = p
                lower_map[rel.lower()] = rel
                if len(found) >= max_files:
                    break
    return found, valid_map, lower_map


def _compact_package_json(raw_text: str) -> str:
    try:
        doc = json.loads(raw_text)
    except ValueError:
        return raw_text[:1500]
    if not isinstance(doc, dict):
        return raw_text[:1500]
    slim: dict[str, Any] = {}
    for key in (
        "name",
        "version",
        "type",
        "main",
        "module",
        "bin",
        "exports",
        "packageManager",
        "workspaces",
        "scripts",
        "dependencies",
        "devDependencies",
        "peerDependencies",
        "engines",
    ):
        if key in doc:
            slim[key] = doc[key]
    return json.dumps(slim, separators=(",", ":"))[:2200]


def _extract_focused_readme(raw_text: str, max_chars: int = 3500) -> str:
    cleaned = _redact_text(raw_text).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    head = cleaned[:1300]
    sections = re.split(r"(?m)(?=^#{1,3}\s+)", cleaned[1300:])
    useful_re = re.compile(
        r"^#{1,3}\s+[^\n]*(?:install|setup|quick|start|usage|run|env|config|deploy|get(?:ting)?\s+started|development|api|requirement|command)",
        re.IGNORECASE,
    )
    picked = [head]
    used = len(head)
    for sec in sections:
        if useful_re.match(sec.lstrip()):
            take = sec[: min(1100, max_chars - used)]
            if take:
                picked.append(take)
                used += len(take)
            if used >= max_chars - 100:
                break
    return "\n...\n".join(picked)[:max_chars]


def _extract_prompt_windows_and_tool_hints(
    files: list[tuple[Path, str]],
    max_code_scan: int = 300,
) -> tuple[list[str], list[str]]:
    prompt_windows: list[str] = []
    tool_hints: list[str] = []
    seen_tools: set[str] = set()
    scanned = 0
    for fpath, rel in files:
        if scanned >= max_code_scan:
            break
        suf = fpath.suffix.lower()
        if suf not in CODE_EXTS:
            continue
        if _is_ci_or_meta_rel(rel):
            continue
        scanned += 1
        txt = _safe_read_text(fpath, max_bytes=98_304)
        if not txt:
            continue
        if len(prompt_windows) < 16:
            lines = txt.splitlines()
            last_end = -1
            per_file = 0
            for idx, line in enumerate(lines):
                if idx <= last_end or len(line) > 500:
                    continue
                if PROMPT_WINDOW_RE.search(line):
                    start = max(0, idx - 2)
                    end = min(len(lines), idx + 10)
                    snip = "\n".join(lines[start:end]).strip()
                    if len(snip) >= 28 and any(q in snip for q in ('"', "'", "`")):
                        prompt_windows.append(
                            f"[{rel}:{idx + 1}]\n{_redact_text(snip[:380])}"
                        )
                        last_end = end - 1
                        per_file += 1
                        if per_file >= 2 or len(prompt_windows) >= 16:
                            break
        if len(tool_hints) < 70:
            if suf == ".py":
                for m in TOOL_HINT_PY_RE.finditer(txt):
                    nm = (m.group(1) or m.group(2) or m.group(3) or "").strip()
                    if nm and nm.lower() not in seen_tools:
                        seen_tools.add(nm.lower())
                        tool_hints.append(f"{nm}@{rel}")
                        if len(tool_hints) >= 70:
                            break
            else:
                for m in TOOL_HINT_JS_RE.finditer(txt):
                    nm = (m.group(1) or m.group(2) or m.group(3) or "").strip()
                    if nm and nm.lower() not in seen_tools:
                        seen_tools.add(nm.lower())
                        tool_hints.append(f"{nm}@{rel}")
                        if len(tool_hints) >= 70:
                            break
    return prompt_windows, tool_hints


def _collect_lockfiles(
    target_dir: Path, effective_root: Path
) -> tuple[list[str], list[str]]:
    lock_names = (
        "uv.lock",
        "poetry.lock",
        "Pipfile",
        "Pipfile.lock",
        "pnpm-lock.yaml",
        "pnpm-workspace.yaml",
        "bun.lock",
        "bun.lockb",
        "yarn.lock",
        "package-lock.json",
        "pyproject.toml",
        "requirements.txt",
        "setup.py",
        "package.json",
    )
    local_found = [n for n in lock_names if (target_dir / n).is_file()]
    parent_found: list[str] = []
    if target_dir != effective_root:
        cur = target_dir.parent
        while _is_within(cur, effective_root):
            rel_d = _norm_rel(cur, effective_root) or "."
            for n in lock_names:
                if (cur / n).is_file():
                    parent_found.append(f"{rel_d}/{n}" if rel_d != "." else n)
            if cur == effective_root:
                break
            cur = cur.parent
    return local_found, parent_found


def _tree_sort_key(item: tuple[Path, str]) -> tuple[int, int, str]:
    fpath, rel = item
    low_name = fpath.name.lower()
    suf = fpath.suffix.lower()
    is_manifest = low_name in (
        "pyproject.toml",
        "package.json",
        "requirements.txt",
        "langgraph.json",
        "dockerfile",
        "docker-compose.yml",
        "docker-compose.yaml",
        "compose.yml",
        "compose.yaml",
        "root_agent.yaml",
        "root_agent.yml",
    ) or _is_safe_env_template(fpath)
    is_code_or_prompt = suf in CODE_EXTS or (
        suf in DEDICATED_PROMPT_EXTS
        and any(
            t in rel.lower()
            for t in ("prompt", "agent", "task", "system", "instruction")
        )
    )
    tier = 0 if is_manifest else (1 if is_code_or_prompt else 2)
    return (tier, rel.count("/"), rel)


def _build_holistic_dossier(
    target_dir: Path,
    effective_root: Path,
    static_result: dict[str, Any],
    files: list[tuple[Path, str]],
    valid_map: dict[str, Path],
) -> tuple[str, list[str]]:
    ranked_files = sorted(files, key=_tree_sort_key)
    rel_tree = [rel for _, rel in ranked_files[:250]]
    local_locks, parent_locks = _collect_lockfiles(target_dir, effective_root)

    manifest_basenames = frozenset(
        {
            "pyproject.toml",
            "package.json",
            "requirements.txt",
            "langgraph.json",
            "dockerfile",
            "docker-compose.yml",
            "docker-compose.yaml",
            "compose.yml",
            "compose.yaml",
            "makefile",
            "procfile",
            "root_agent.yaml",
            "root_agent.yml",
            "setup.py",
        }
    )
    nested_manifests = [
        rel
        for fpath, rel in ranked_files
        if (fpath.name.lower() in manifest_basenames or _is_safe_env_template(fpath))
    ][:25]

    prompt_windows, tool_hints = _extract_prompt_windows_and_tool_hints(ranked_files)

    unverified_tool_cands: list[str] = []
    seen_tc: set[str] = set()
    for t in (static_result.get("tools") or [])[:65]:
        if isinstance(t, dict) and t.get("name"):
            nm = str(t["name"])
            tf = str(t.get("file") or "")
            tl = int(t.get("line") or 0)
            tk = str(t.get("kind") or "")
            loc = f"{tf}:{tl}" if tf and tl else tf
            entry = f"{nm}({tk}@{loc})" if loc else nm
            if nm.lower() not in seen_tc:
                seen_tc.add(nm.lower())
                unverified_tool_cands.append(entry)
    for th in tool_hints:
        nm = th.split("@", 1)[0].strip()
        if nm and nm.lower() not in seen_tc and len(unverified_tool_cands) < 85:
            seen_tc.add(nm.lower())
            unverified_tool_cands.append(th)

    prompt_obj = (
        static_result.get("prompt")
        if isinstance(static_result.get("prompt"), dict)
        else {}
    )
    env_obj = (
        static_result.get("env_vars")
        if isinstance(static_result.get("env_vars"), dict)
        else {}
    )
    rm_obj = (
        static_result.get("run_mode")
        if isinstance(static_result.get("run_mode"), dict)
        else {}
    )
    walk_meta = (
        static_result.get("walk_meta")
        if isinstance(static_result.get("walk_meta"), dict)
        else {}
    )

    cand_files: list[str] = []
    for ep in list(static_result.get("entrypoints") or []) + list(
        static_result.get("candidate_entrypoints") or []
    ):
        ep_clean = str(ep).strip().replace("\\", "/").lstrip("./")
        if ep_clean and ep_clean not in cand_files:
            cand_files.append(ep_clean)

    prompt_asset_rels: list[str] = []
    for fpath, rel in ranked_files:
        if len(prompt_asset_rels) >= 14:
            break
        if _is_ci_or_meta_rel(rel) or fpath.suffix.lower() in (".tsx", ".jsx"):
            continue
        low = rel.lower()
        if fpath.suffix.lower() in PROMPT_ALLOWED_EXTS and any(
            tok in low
            for tok in (
                "prompt",
                "instruction",
                "system",
                "agents.yaml",
                "tasks.yaml",
                "persona",
                "playbook",
            )
        ):
            prompt_asset_rels.append(rel)

    raw_fw_ev = [
        f"{ev.get('file', '')}:{ev.get('line', 0)} {ev.get('snippet', '')}".strip()
        for ev in (static_result.get("evidence") or [])[:10]
        if isinstance(ev, dict)
    ]

    raw_env_sites = {
        k: v[:3] for k, v in list((env_obj.get("evidence") or {}).items())[:55]
    }

    ast_evidence: dict[str, Any] = {
        "repo_context": {
            "is_subfolder": target_dir != effective_root,
            "subfolder_rel": _norm_rel(target_dir, effective_root)
            if target_dir != effective_root
            else "",
            "is_library_like_manifest": bool(walk_meta.get("is_library_like_manifest")),
            "has_dockerfile": bool(rm_obj.get("has_dockerfile")),
            "has_compose": bool(rm_obj.get("has_compose")),
            "language": rm_obj.get("language") or "",
            "local_manifests_and_locks": local_locks,
            "parent_manifests_and_locks": parent_locks[:12],
            "all_manifest_paths": nested_manifests,
        },
        "ast_framework_signals": raw_fw_ev,
        "candidate_agent_or_launcher_files": cand_files[:14],
        "ast_unverified_tool_candidates": unverified_tool_cands,
        "ast_prompt_asset_files": prompt_asset_rels,
        "ast_raw_env_read_sites": raw_env_sites,
    }

    chunks: list[str] = [
        "STATIC_AST_EVIDENCE:\n" + json.dumps(ast_evidence, separators=(",", ":")),
        "FILE_TREE:\n" + "\n".join(rel_tree),
    ]

    if prompt_windows:
        pw_block = _redact_text("\n".join(prompt_windows))[:5500]
        chunks.append("INLINE_PROMPT_WINDOWS:\n" + pw_block)

    total_budget = MAX_DOSSIER_CHARS - sum(len(c) for c in chunks)
    added_rels: set[str] = set()

    def _add_excerpt(
        path: Path,
        rel: str,
        max_chars: int,
        sub_budget: int,
        *,
        compact_pkg: bool = False,
        readme_mode: bool = False,
    ) -> int:
        nonlocal total_budget
        if rel in added_rels or total_budget <= 240 or sub_budget <= 200:
            return 0
        if _is_secret_rel(rel, path) or path.is_symlink():
            return 0
        try:
            if not path.resolve().is_relative_to(target_dir):
                return 0
        except OSError:
            return 0
        txt = _safe_read_text(path, max_bytes=131_072)
        if not txt:
            return 0
        cap = min(max_chars, total_budget - 80, sub_budget - 40)
        if cap <= 120:
            return 0
        if compact_pkg:
            snippet = _redact_text(_compact_package_json(txt))[:cap]
        elif readme_mode:
            snippet = _redact_text(_extract_focused_readme(txt, max_chars=cap))[:cap]
        else:
            snippet = _redact_text(txt)[:cap]
        if not snippet:
            return 0
        block = f"\n--- FILE: {rel} ---\n{snippet}"
        chunks.append(block)
        used = len(block)
        total_budget -= used
        added_rels.add(rel)
        return used

    manifest_budget = min(9500, max(3500, total_budget // 3))
    for fpath, rel in ranked_files:
        if manifest_budget <= 250:
            break
        depth = rel.count("/") + 1
        low_name = fpath.name.lower()
        if low_name in manifest_basenames and depth <= 3:
            manifest_budget -= _add_excerpt(
                fpath,
                rel,
                2000,
                manifest_budget,
                compact_pkg=(low_name == "package.json"),
            )
        elif _is_safe_env_template(fpath) and depth <= 3:
            manifest_budget -= _add_excerpt(fpath, rel, 1500, manifest_budget)

    for fpath, rel in ranked_files:
        if (
            fpath.name.lower() in ("readme.md", "readme.rst", "readme.txt")
            and "/" not in rel
        ):
            _add_excerpt(fpath, rel, 3500, 3600, readme_mode=True)
            break

    prompt_file_budget = min(5500, max(2000, total_budget // 4))
    for pf in list(prompt_obj.get("prompt_files") or [])[:2] + prompt_asset_rels[:4]:
        if prompt_file_budget <= 300:
            break
        resolved_pf = _resolve_confined_file(str(pf), target_dir, valid_map)
        if resolved_pf is None:
            continue
        cand, pf_clean = resolved_pf
        if not _is_ci_or_meta_rel(pf_clean):
            prompt_file_budget -= _add_excerpt(cand, pf_clean, 2000, prompt_file_budget)

    source_budget = total_budget
    if not bool(static_result.get("agent_found")):
        llm_cands: list[tuple[int, int, Path, str]] = []
        for fpath, rel in ranked_files:
            if (
                rel in added_rels
                or fpath.suffix.lower() not in CODE_EXTS
                or _is_ci_or_meta_rel(rel)
            ):
                continue
            txt = _safe_read_text(fpath, max_bytes=65_536)
            if txt and LLM_CODE_SIGNAL_RE.search(txt):
                low = rel.lower()
                prio = (
                    0
                    if any(
                        tok in low
                        for tok in (
                            "agent",
                            "llm",
                            "rag",
                            "chat",
                            "runner",
                            "analysis",
                            "graph",
                            "crew",
                            "workflow",
                            "main",
                            "app",
                            "server",
                        )
                    )
                    else 1
                )
                llm_cands.append((prio, rel.count("/"), fpath, rel))
        llm_cands.sort(key=lambda x: (x[0], x[1], x[3]))
        added_llm = 0
        for _, _, fpath, rel in llm_cands:
            if added_llm >= 6 or source_budget <= 1200:
                break
            used = _add_excerpt(fpath, rel, 2800, source_budget)
            if used:
                source_budget -= used
                added_llm += 1

    for ep_clean in cand_files[:6]:
        if source_budget <= 1000:
            break
        resolved_ep = _resolve_confined_file(ep_clean, target_dir, valid_map)
        if resolved_ep is not None:
            cand, safe_ep = resolved_ep
            source_budget -= _add_excerpt(cand, safe_ep, 3400, source_budget)

    launcher_names = frozenset(
        {
            "main.py",
            "__main__.py",
            "app.py",
            "server.py",
            "api.py",
            "agent.py",
            "run.py",
            "cli.py",
            "bot.py",
            "graph.py",
            "crew.py",
            "runner.py",
            "index.ts",
            "server.ts",
            "main.ts",
            "index.js",
            "server.js",
            "route.ts",
        }
    )
    launcher_added = 0
    for fpath, rel in ranked_files:
        if launcher_added >= 5 or source_budget <= 800:
            break
        if (
            fpath.name.lower() in launcher_names
            and rel.count("/") <= 3
            and not _is_ci_or_meta_rel(rel)
        ):
            used = _add_excerpt(fpath, rel, 2400, source_budget)
            if used:
                source_budget -= used
                launcher_added += 1

    aux_added = 0
    for fpath, rel in ranked_files:
        if aux_added >= 5 or source_budget <= 600:
            break
        low = rel.lower()
        if (
            rel in added_rels
            or fpath.suffix.lower() not in CODE_EXTS
            or _is_ci_or_meta_rel(rel)
        ):
            continue
        if any(
            tok in low
            for tok in (
                "tool",
                "config",
                "setting",
                "env",
                "llm",
                "model",
                "client",
                "agent",
                "graph",
                "crew",
            )
        ):
            used = _add_excerpt(fpath, rel, 2000, source_budget)
            if used:
                source_budget -= used
                aux_added += 1

    return "\n".join(chunks)[:MAX_DOSSIER_CHARS], tool_hints


def _verify_repo_path(
    raw_path: str,
    target_dir: Path,
    effective_root: Path,
    valid_map: dict[str, Path],
    lower_map: dict[str, str],
) -> str | None:
    clean = _strip_rel_prefix(raw_path)
    if not clean or ".." in clean.split("/"):
        return None
    if _is_ci_or_meta_rel(clean) or _is_secret_rel(clean):
        return None
    parts_low = [p.lower() for p in clean.split("/")]
    if any(
        p in SKIP_DIRS or p in TEST_DOC_DIRS or p in CI_META_DIRS
        for p in parts_low[:-1]
    ):
        return None
    if target_dir != effective_root:
        sub_prefix = _norm_rel(target_dir, effective_root).strip("/")
        if sub_prefix and clean.startswith(sub_prefix + "/"):
            clean = clean[len(sub_prefix) + 1 :]
            if not clean or ".." in clean.split("/") or _is_secret_rel(clean):
                return None
    if clean in valid_map:
        resolved_hit = _resolve_confined_file(clean, target_dir, valid_map)
        return resolved_hit[1] if resolved_hit is not None else None
    if clean.lower() in lower_map:
        mapped = lower_map[clean.lower()]
        resolved_hit = _resolve_confined_file(mapped, target_dir, valid_map)
        return resolved_hit[1] if resolved_hit is not None else None
    resolved_cand = _resolve_confined_file(clean, target_dir)
    if resolved_cand is not None:
        return resolved_cand[1]
    return None


def _is_valid_entrypoint_path(
    rel: str,
    *,
    allow_examples: bool,
) -> bool:
    if _is_ci_or_meta_rel(rel):
        return False
    if not allow_examples and _is_example_rel(rel):
        return False
    base = posixpath.basename(rel).lower()
    if base in ENTRYPOINT_ALLOWED_BASENAMES:
        return True
    dot = base.rfind(".")
    return dot != -1 and base[dot:] in CODE_EXTS


def _entrypoints_directly_have_llm_signal(
    verified_eps: list[str],
    target_dir: Path,
    effective_root: Path,
    files: list[tuple[Path, str]],
) -> bool:
    ep_dirs: set[str] = set()
    ep_roots: set[str] = set()
    for ep in verified_eps[:6]:
        ep_dirs.add(posixpath.dirname(ep))
        if "/" in ep:
            ep_roots.add(ep.split("/", 1)[0])
        cand = target_dir / ep
        if not cand.is_file() and effective_root != target_dir:
            cand = effective_root / ep
        txt = _safe_read_text(cand, max_bytes=131_072)
        if txt and LLM_CODE_SIGNAL_RE.search(txt):
            return True
    checked = 0
    for fpath, rel in files:
        if checked >= 40:
            break
        if fpath.suffix.lower() not in CODE_EXTS or _is_ci_or_meta_rel(rel):
            continue
        fdir = posixpath.dirname(rel)
        froot = rel.split("/", 1)[0] if "/" in rel else ""
        in_ep_dir = any(
            fdir == ed or (ed and fdir.startswith(ed + "/")) for ed in ep_dirs
        )
        in_ep_root = bool(froot and froot in ep_roots)
        if in_ep_dir or in_ep_root:
            checked += 1
            txt = _safe_read_text(fpath, max_bytes=65_536)
            if txt and LLM_CODE_SIGNAL_RE.search(txt):
                return True
    return False


def _canonicalize_framework(raw: str, agent_found: bool) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", str(raw or "").strip().lower()).strip("_")
    if not agent_found:
        return "none"
    if s in FRAMEWORK_NORMALIZATION_MAP:
        mapped = FRAMEWORK_NORMALIZATION_MAP[s]
        return mapped if mapped != "none" else "custom_loop"
    if s in VALID_FRAMEWORKS and s != "none":
        return s
    return "other" if s else "custom_loop"


def _framework_corroborated(fw: str, corpus_lower: str) -> bool:
    if fw in ("custom_loop", "other", "none"):
        return True
    tokens = FRAMEWORK_CORROBORATION_TOKENS.get(fw)
    if not tokens:
        return True
    return any(tok in corpus_lower for tok in tokens)


def _clean_tool_name(raw: str) -> str:
    s = re.sub(r"[ \t]+", " ", str(raw or "").strip())
    if not s or len(s) < 2 or len(s) > 80:
        return ""
    if "\n" in s or "\r" in s or "`" in s:
        return ""
    words = s.split(" ")
    if len(words) > 8 or (len(words) > 5 and s.endswith(".")):
        return ""
    if not any(ch.isalpha() for ch in s):
        return ""
    norm = re.sub(r"[^a-z0-9]+", "", s.lower())
    if not norm or norm in FACTORY_TOOL_NAMES:
        return ""
    return s


def _norm_tool_key(name: str) -> str:
    s = name.split(".")[-1] if ("." in name and " " not in name) else name
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s)
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", s)
    return re.sub(r"[^a-zA-Z0-9\u4e00-\u9fff]+", "_", s).strip("_").lower()


def _build_repo_corpora(
    files: list[tuple[Path, str]], dossier: str
) -> tuple[str, str, set[str]]:
    all_chunks: list[str] = [dossier]
    code_chunks: list[str] = []
    total_all = len(dossier)
    total_code = 0
    doc_config_exts = frozenset(
        {".yaml", ".yml", ".json", ".toml", ".md", ".txt", ".j2", ".prompt"}
    )
    for fpath, rel in files:
        if total_all >= 2_000_000:
            break
        suf = fpath.suffix.lower()
        is_code = suf in CODE_EXTS
        is_cfg = suf in (".yaml", ".yml", ".json", ".toml")
        is_special = _is_safe_env_template(fpath) or fpath.name.lower() in (
            "dockerfile",
            "makefile",
            "procfile",
        )
        if not (is_code or suf in doc_config_exts or is_special):
            continue
        txt = _safe_read_text(fpath, max_bytes=65_536)
        if not txt:
            continue
        all_chunks.append(txt)
        total_all += len(txt)
        if (
            (is_code or is_cfg)
            and not _is_ci_or_meta_rel(rel)
            and total_code < 1_600_000
        ):
            code_chunks.append(txt)
            total_code += len(txt)
    full_corpus = "\n".join(all_chunks)
    code_corpus = "\n".join(code_chunks)
    env_tokens = set(re.findall(r"\b[A-Z][A-Z0-9_]{2,80}\b", full_corpus))
    return full_corpus, code_corpus, env_tokens


def _normalize_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip().lower()


def _ast_const_str(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for val in node.values:
            if isinstance(val, ast.Constant) and isinstance(val.value, str):
                parts.append(val.value)
            else:
                parts.append("{expr}")
        return "".join(parts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _ast_const_str(node.left)
        right = _ast_const_str(node.right)
        if left is not None and right is not None:
            return left + right
    return None


def _extract_code_file_prompt_content(rel: str, txt: str, per_file_budget: int) -> str:
    suf = posixpath.splitext(rel)[1].lower()
    if suf in DEDICATED_PROMPT_EXTS:
        return txt[:per_file_budget]
    pieces: list[str] = []
    if suf == ".py":
        try:
            tree = ast.parse(txt)
            lits: list[str] = []
            seen_lits: set[str] = set()
            for node in ast.walk(tree):
                s = _ast_const_str(node)
                if s and len(s.strip()) >= 20:
                    st = s.strip()
                    if st not in seen_lits:
                        seen_lits.add(st)
                        lits.append(st)
            if lits:
                pieces.append("\n\n".join(lits))
        except SyntaxError:
            pass
    elif suf in CODE_EXTS:
        folded = re.sub(r"""['"`]\s*\+\s*['"`]""", "", txt)
        if folded != txt:
            pieces.append(folded)
    if len(txt) <= per_file_budget:
        pieces.append(txt)
    else:
        lines = txt.splitlines()
        wins: list[str] = []
        last_end = -1
        for idx, line in enumerate(lines):
            if idx <= last_end:
                continue
            if PROMPT_WINDOW_RE.search(line):
                start = max(0, idx - 2)
                end = min(len(lines), idx + 40)
                wins.append("\n".join(lines[start:end]))
                last_end = end - 1
        if wins:
            pieces.append("\n\n".join(wins))
        else:
            pieces.append(txt[:per_file_budget])
    return "\n\n".join(pieces)[:per_file_budget]


def _extract_grounded_prompt(
    vfiles: list[str],
    llm_excerpt: str,
    target_dir: Path,
    effective_root: Path,
    files: list[tuple[Path, str]],
) -> tuple[str, list[str]]:
    del effective_root
    used_files = list(vfiles[:4])
    file_contents: dict[str, str] = {}
    file_norms: dict[str, str] = {}

    def _load_file(vf: str) -> None:
        if vf in file_contents:
            return
        resolved_vf = _resolve_confined_file(vf, target_dir)
        if resolved_vf is None:
            return
        cand, _ = resolved_vf
        txt = _safe_read_text(cand, max_bytes=131_072)
        if txt:
            file_contents[vf] = txt
            norm_chunks = [_normalize_ws(txt)]
            if vf.endswith(".py"):
                norm_chunks.append(
                    _normalize_ws(_extract_code_file_prompt_content(vf, txt, 24_000))
                )
            elif posixpath.splitext(vf)[1].lower() in CODE_EXTS:
                norm_chunks.append(
                    _normalize_ws(re.sub(r"""['"`]\s*\+\s*['"`]""", "", txt))
                )
            file_norms[vf] = "\n".join(norm_chunks)

    for vf in used_files:
        _load_file(vf)

    clean_excerpt = _redact_text(llm_excerpt.strip())[:1200]
    norm_ex = _normalize_ws(clean_excerpt)
    excerpt_verified = False

    def _matches_norm(needle: str, haystack: str) -> bool:
        if len(needle) < 15:
            return False
        if needle in haystack:
            return True
        probe_len = min(24, len(needle))
        step = max(1, (len(needle) - probe_len) // 6)
        for start in range(0, len(needle) - probe_len + 1, step):
            if needle[start : start + probe_len] in haystack:
                return True
        return False

    verified_files: list[str] = []
    if len(norm_ex) >= 15:
        for vf in used_files:
            fnorm = file_norms.get(vf)
            if fnorm and _matches_norm(norm_ex, fnorm):
                verified_files.append(vf)
        if verified_files:
            excerpt_verified = True
        else:
            checked = set(used_files)
            scanned = 0
            for fpath, rel in files:
                if scanned >= 200:
                    break
                if (
                    rel in checked
                    or _is_ci_or_meta_rel(rel)
                    or _is_secret_rel(rel, fpath)
                ):
                    continue
                if fpath.suffix.lower() not in PROMPT_ALLOWED_EXTS:
                    continue
                if fpath.is_symlink():
                    continue
                try:
                    if not fpath.resolve().is_relative_to(target_dir):
                        continue
                except OSError:
                    continue
                scanned += 1
                txt = _safe_read_text(fpath, max_bytes=98_304)
                if not txt:
                    continue
                fnorm = _normalize_ws(txt)
                if _matches_norm(norm_ex, fnorm):
                    verified_files.append(rel)
                    file_contents[rel] = txt
                    file_norms[rel] = fnorm
                    excerpt_verified = True
                    break

    if not excerpt_verified or not verified_files:
        return "", []

    per_file_budget = max(
        4500, (MAX_PROMPT_TEXT_CHARS - 1500) // max(1, len(verified_files))
    )
    parts: list[str] = []
    if clean_excerpt:
        parts.append(clean_excerpt)
    for vf in verified_files:
        raw_txt = file_contents.get(vf)
        if not raw_txt:
            continue
        extracted = _redact_text(
            _extract_code_file_prompt_content(vf, raw_txt, per_file_budget)
        ).strip()
        if extracted:
            parts.append(extracted)
    combined = "\n\n".join(parts)[:MAX_PROMPT_TEXT_CHARS]
    return combined, verified_files


def _sanitize_start_command(
    start_cmd: str,
    install_family: str,
    target_dir: Path | None = None,
    effective_root: Path | None = None,
    valid_map: dict[str, Path] | None = None,
) -> str:
    s = str(start_cmd or "").strip()
    if not s:
        return ""
    if (
        target_dir is not None
        and effective_root is not None
        and target_dir != effective_root
        and valid_map
    ):
        sub_prefix = _norm_rel(target_dir, effective_root).strip("/")
        if sub_prefix:
            toks = s.split()
            changed = False
            for idx, tok in enumerate(toks):
                clean = tok.strip("\"'").lstrip("./")
                if clean.startswith(sub_prefix + "/"):
                    stripped = clean[len(sub_prefix) + 1 :]
                    if stripped in valid_map:
                        toks[idx] = tok.replace(sub_prefix + "/", "", 1)
                        changed = True
            if changed:
                s = " ".join(toks)
    m_node_ts = re.match(r"^node\s+(?:--[^\s]+\s+)*(\S+\.tsx?)(.*)$", s, re.IGNORECASE)
    if m_node_ts:
        ts_runner = "bun run" if install_family == "bun" else "npx tsx"
        return f"{ts_runner} {m_node_ts.group(1)}{m_node_ts.group(2)}"
    m_uv_py = re.match(r"^uv\s+run\s+(\S+\.py)(\s.*)?$", s, re.IGNORECASE)
    if m_uv_py:
        return f"uv run python {m_uv_py.group(1)}{m_uv_py.group(2) or ''}"
    return s


def _is_opaque_pkg_script_cmd(cmd: str) -> bool:
    s = cmd.strip()
    if not s:
        return False
    toks = s.split()
    head_idx = 0
    if (
        len(toks) >= 3
        and toks[0].lower() in ("uv", "poetry", "pipenv")
        and toks[1].lower() == "run"
    ):
        head_idx = 2
    elif len(toks) == 1:
        head_idx = 0
    else:
        return False
    if head_idx >= len(toks):
        return False
    target = toks[head_idx].lower()
    if target in CONCRETE_RUNNER_TOKENS or target.startswith("-"):
        return False
    if any(
        target.endswith(ext) for ext in (".py", ".ts", ".tsx", ".js", ".mjs", ".cjs")
    ):
        return False
    return "/" not in target and ":" not in target


def _is_concrete_verified_cmd(cmd: str) -> bool:
    s = cmd.strip()
    if not s:
        return False
    if ROOT_FRAMEWORK_RUNNER_RE.search(s) or HTTP_SERVER_CMD_RE.search(s):
        return True
    return bool(
        re.match(
            r"^(?:(?:uv|poetry)\s+run\s+)?(?:python3?\s+(?:-m\s+\S+|\S+\.py)|npx\s+tsx\s+\S+\.tsx?|bun\s+run\s+\S+\.tsx?|node\s+\S+\.[mc]?js)\b",
            s,
            re.IGNORECASE,
        )
    )


_SHELL_METACHARS_RE = re.compile(r"(?:&&|\|\||[;|`><\n\r\x00]|\$\()")


def _is_safe_shell_command(cmd: str) -> bool:
    s = str(cmd or "").strip()
    if not s or _SHELL_METACHARS_RE.search(s):
        return False
    try:
        toks = shlex.split(s)
    except ValueError:
        return False
    if not toks:
        return False
    for tok in toks:
        norm_tok = tok.replace("\\", "/")
        if ".." in norm_tok.split("/"):
            return False
    return True


def _start_cmd_path_verified(
    start_cmd: str,
    target_dir: Path,
    effective_root: Path,
    valid_map: dict[str, Path],
    lower_map: dict[str, str],
) -> bool:
    s = start_cmd.strip()
    if not _is_safe_shell_command(s):
        return False
    try:
        toks = shlex.split(s)
    except ValueError:
        return False
    for tok in toks:
        clean = _strip_rel_prefix(tok.strip("\"'"))
        if (
            any(
                clean.endswith(ext)
                for ext in (".py", ".ts", ".tsx", ".js", ".mjs", ".cjs")
            )
            and _verify_repo_path(
                clean, target_dir, effective_root, valid_map, lower_map
            )
            is None
        ):
            return False
    return True


def _tool_verified_in_code(
    tool_name: str,
    code_corpus: str,
    code_corpus_norm: str,
    existing_norms: set[str],
    tool_hint_norms: set[str],
    *,
    strict_registration: bool,
) -> bool:
    tkey = _norm_tool_key(tool_name)
    if tkey in existing_norms or tkey in tool_hint_norms:
        return True
    if len(tool_name) < 3:
        return False

    if " " in tool_name:
        pat = re.compile(rf"['\"`]{re.escape(tool_name)}['\"`]", re.IGNORECASE)
    else:
        pat = re.compile(
            rf"(?<![A-Za-z0-9_]){re.escape(tool_name)}(?![A-Za-z0-9_])", re.IGNORECASE
        )

    if not strict_registration:
        if pat.search(code_corpus):
            return True
        if " " not in tool_name:
            alt = tool_name.replace("-", "_").lower()
            if alt != tool_name.lower() and re.search(
                rf"(?<![a-z0-9_]){re.escape(alt)}(?![a-z0-9_])", code_corpus_norm
            ):
                return True
        return False

    for m in pat.finditer(code_corpus):
        start = max(0, m.start() - 320)
        end = min(len(code_corpus), m.end() + 320)
        if TOOL_REG_CONTEXT_RE.search(code_corpus[start:end]):
            return True
    return False


def _has_manifest_for_family(
    target_dir: Path,
    effective_root: Path,
    files: list[tuple[Path, str]],
    family: str,
) -> bool:
    py_names = frozenset(
        {"pyproject.toml", "setup.py", "setup.cfg", "pipfile", "uv.lock", "poetry.lock"}
    )
    js_names = frozenset(
        {
            "package.json",
            "pnpm-lock.yaml",
            "yarn.lock",
            "bun.lock",
            "bun.lockb",
            "package-lock.json",
        }
    )
    if family in ("pip", "uv", "poetry", "pipenv"):
        for fpath, _ in files:
            low = fpath.name.lower()
            if low in py_names or (
                low.startswith("requirements") and low.endswith(".txt")
            ):
                return True
        if target_dir != effective_root:
            cur = target_dir.parent
            while _is_within(cur, effective_root):
                if any(
                    (cur / n).is_file()
                    for n in (
                        "pyproject.toml",
                        "requirements.txt",
                        "uv.lock",
                        "poetry.lock",
                        "Pipfile",
                    )
                ):
                    return True
                if cur == effective_root:
                    break
                cur = cur.parent
        return False
    if family in ("npm", "pnpm", "yarn", "bun"):
        for fpath, _ in files:
            if fpath.name.lower() in js_names:
                return True
        if target_dir != effective_root:
            cur = target_dir.parent
            while _is_within(cur, effective_root):
                if any(
                    (cur / n).is_file()
                    for n in (
                        "package.json",
                        "pnpm-lock.yaml",
                        "yarn.lock",
                        "bun.lock",
                        "bun.lockb",
                    )
                ):
                    return True
                if cur == effective_root:
                    break
                cur = cur.parent
        return False
    return True


def _callable_supports_param(fn: Any, param: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return param in sig.parameters or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )


def _extract_response_payload(resp: Any) -> dict[str, Any] | str:
    content = getattr(resp, "content", None) or []
    for block in content:
        if getattr(block, "type", "") == "tool_use":
            inp = getattr(block, "input", None)
            if isinstance(inp, dict):
                return inp
    text = ""
    for block in content:
        if getattr(block, "type", "") == "text":
            text += str(getattr(block, "text", "") or "")
    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if len(lines) >= 2 and lines[-1].strip().startswith("```"):
            stripped = "\n".join(lines[1:-1]).strip()
    return stripped


def _call_anthropic_model(
    api_key: str,
    dossier: str,
    preferred_model: str | None,
) -> tuple[dict[str, Any] | None, str, int, int, int, int, str | None]:
    if anthropic is None:
        return None, "", 0, 0, 0, 0, "anthropic_package_missing"

    client_kwargs: dict[str, Any] = {"api_key": api_key, "timeout": 75.0}
    if _callable_supports_param(anthropic.Anthropic, "max_retries"):
        client_kwargs["max_retries"] = 0

    env_model = os.environ.get("ALK_STATIC_FALLBACK_MODEL", "").strip()
    model_id = preferred_model or env_model or DEFAULT_MODEL
    is_sonnet = "sonnet" in model_id.lower()

    user_msg = (
        "Independently audit this repository dossier and return accurate, grounded values for ALL 6 fields.\n\n"
        f"{dossier}"
    )

    api_error_cls = getattr(anthropic, "APIError", None)
    caught_errors: tuple[type[BaseException], ...] = (
        (api_error_cls, ValueError, TypeError, KeyError, OSError)
        if isinstance(api_error_cls, type) and issubclass(api_error_cls, BaseException)
        else (ValueError, TypeError, KeyError, OSError)
    )
    last_err: str | None = None
    last_model = model_id
    resp: Any = None

    with contextlib.ExitStack() as stack:
        client = anthropic.Anthropic(**client_kwargs)
        if hasattr(client, "__enter__") and hasattr(client, "__exit__"):
            client = stack.enter_context(client)

        create_fn = client.messages.create
        supports_output_config = _callable_supports_param(create_fn, "output_config")
        supports_thinking = _callable_supports_param(create_fn, "thinking")
        supports_tools = _callable_supports_param(create_fn, "tools")

        kwargs: dict[str, Any] = {
            "model": model_id,
            "max_tokens": MAX_OUTPUT_TOKENS,
            "system": [
                {
                    "type": "text",
                    "text": SYSTEM_PROMPT,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            "messages": [{"role": "user", "content": user_msg}],
        }
        if supports_output_config:
            if is_sonnet:
                kwargs["output_config"] = {
                    "effort": "low",
                    "format": {"type": "json_schema", "schema": HOLISTIC_JSON_SCHEMA},
                }
            else:
                if supports_thinking:
                    kwargs["thinking"] = {"type": "disabled"}
                kwargs["output_config"] = {
                    "format": {"type": "json_schema", "schema": HOLISTIC_JSON_SCHEMA},
                }
        elif supports_tools:
            kwargs["tools"] = [
                {
                    "name": "submit_audit",
                    "description": "Submit the structured static repository audit result.",
                    "input_schema": HOLISTIC_JSON_SCHEMA,
                }
            ]
            kwargs["tool_choice"] = {"type": "tool", "name": "submit_audit"}
        else:
            kwargs["messages"] = [
                {
                    "role": "user",
                    "content": (
                        f"{user_msg}\n\n"
                        "Return ONLY a valid JSON object matching the required audit schema."
                    ),
                }
            ]

        for attempt in range(2):
            try:
                resp = create_fn(**kwargs)
                break
            except caught_errors as exc:
                last_err = f"{type(exc).__name__}: {str(exc)[:180]}"
                logger.warning(
                    "Anthropic static fallback call failed (attempt %d, model=%s): %s",
                    attempt + 1,
                    model_id,
                    last_err,
                    exc_info=True,
                )
                status = getattr(exc, "status_code", None)
                if attempt == 0 and (
                    status in (429, 500, 502, 503, 529) or "timeout" in last_err.lower()
                ):
                    time.sleep(1.5)
                    continue
                return None, last_model, 0, 0, 0, 0, last_err

    if resp is None:
        return None, last_model, 0, 0, 0, 0, last_err

    last_model = getattr(resp, "model", model_id) or model_id
    usage = getattr(resp, "usage", None)
    in_tok = int(getattr(usage, "input_tokens", 0) or 0)
    out_tok = int(getattr(usage, "output_tokens", 0) or 0)
    cw_tok = int(getattr(usage, "cache_creation_input_tokens", 0) or 0)
    cr_tok = int(getattr(usage, "cache_read_input_tokens", 0) or 0)

    payload = _extract_response_payload(resp)
    if isinstance(payload, dict):
        return payload, last_model, in_tok, out_tok, cw_tok, cr_tok, None

    try:
        parsed = json.loads(payload)
    except (ValueError, TypeError) as exc:
        parse_err = f"{type(exc).__name__}: {str(exc)[:180]}"
        logger.warning(
            "Anthropic static fallback returned invalid JSON (model=%s): %s",
            last_model,
            parse_err,
            exc_info=True,
        )
        return None, last_model, in_tok, out_tok, cw_tok, cr_tok, parse_err

    if not isinstance(parsed, dict):
        return (
            None,
            last_model,
            in_tok,
            out_tok,
            cw_tok,
            cr_tok,
            "non_dict_json",
        )
    return parsed, last_model, in_tok, out_tok, cw_tok, cr_tok, None


def _recompute_overall_confidence(result: dict[str, Any]) -> None:
    prompt_obj = result.get("prompt") if isinstance(result.get("prompt"), dict) else {}
    env_obj = result.get("env_vars") if isinstance(result.get("env_vars"), dict) else {}
    rm_obj = result.get("run_mode") if isinstance(result.get("run_mode"), dict) else {}
    conf_levels = [
        str(result.get("agent_confidence") or "high").lower(),
        str(result.get("framework_confidence") or "high").lower(),
        str(result.get("tools_confidence") or "high").lower(),
        str(prompt_obj.get("confidence") or "high").lower(),
        str(env_obj.get("confidence") or "high").lower(),
        str(rm_obj.get("confidence") or "high").lower(),
    ]
    if "low" in conf_levels:
        result["confidence"] = "low"
    elif "medium" in conf_levels:
        result["confidence"] = "medium"
    else:
        result["confidence"] = "high"


def _clear_negative_result(result: dict[str, Any], confidence: str) -> None:
    result["agent_found"] = False
    result["agent_confidence"] = confidence
    result["borderline_agent"] = confidence != "high"
    result["entrypoints"] = []
    result["framework"] = "none"
    result["framework_version"] = None
    result["framework_label"] = None
    result["framework_confidence"] = confidence
    result["secondary_frameworks"] = []
    if isinstance(result.get("framework_legacy"), dict):
        result["framework_legacy"]["name"] = "none"
        result["framework_legacy"]["version"] = None
        result["framework_legacy"]["label"] = None
    result["tools"] = []
    result["tool_names"] = []
    result["tools_confidence"] = "high"
    if isinstance(result.get("prompt"), dict):
        result["prompt"]["has_prompt"] = False
        result["prompt"]["prompt_text"] = ""
        result["prompt"]["prompt_files"] = []
        result["prompt"]["prompt_source"] = ""
        result["prompt"]["confidence"] = "high"
    if isinstance(result.get("env_vars"), dict):
        result["env_vars"]["required"] = []
        result["env_vars"]["optional"] = []
        result["env_vars"]["either_or_groups"] = []
        result["env_vars"]["all_names"] = []
        result["env_vars"]["confidence"] = "high"
    if isinstance(result.get("run_mode"), dict):
        result["run_mode"]["mode"] = "none"
        result["run_mode"]["install_family"] = "none"
        result["run_mode"]["install_command"] = ""
        result["run_mode"]["start_command"] = ""
        result["run_mode"]["confidence"] = "high"
    result["install_family"] = "none"
    result["install_command"] = ""
    result["start_command"] = ""
    _recompute_overall_confidence(result)


def _merge_holistic_refinement(
    result: dict[str, Any],
    llm_data: dict[str, Any],
    target_dir: Path,
    effective_root: Path,
    files: list[tuple[Path, str]],
    valid_map: dict[str, Path],
    lower_map: dict[str, str],
    full_corpus: str,
    code_corpus: str,
    corpus_env_tokens: set[str],
    tool_hints: list[str],
) -> list[str]:
    refined_fields: list[str] = []
    was_agent_found = bool(result.get("agent_found"))
    static_agent_conf = str(result.get("agent_confidence") or "medium").lower()
    has_llm_signals = bool(result.get("has_llm_or_agent_signals"))
    struct_neg = str(result.get("structural_negative_reason") or "").strip()
    is_lib_manifest = bool(
        (result.get("walk_meta") or {}).get("is_library_like_manifest")
    )
    static_eps = list(result.get("entrypoints") or [])

    target_sub_rel = (
        _norm_rel(target_dir, effective_root) if target_dir != effective_root else ""
    )
    target_in_examples = any(
        p.lower() in EXAMPLE_DIRS for p in target_sub_rel.split("/") if p
    )
    static_has_non_example_ep = any(not _is_example_rel(ep) for ep in static_eps)

    llm_found = bool(llm_data.get("agent_found"))
    llm_conf = str(llm_data.get("agent_confidence") or "medium").strip().lower()
    if llm_conf not in VALID_CONFIDENCES:
        llm_conf = "medium"
    non_agent_reason = str(llm_data.get("non_agent_reason") or "none").strip().lower()
    result["llm_negative_reason"] = non_agent_reason

    allow_example_eps = target_in_examples or (
        was_agent_found and not is_lib_manifest and not static_has_non_example_ep
    )
    verified_eps: list[str] = []
    for raw_ep in llm_data.get("entrypoints") or []:
        vp = _verify_repo_path(
            str(raw_ep), target_dir, effective_root, valid_map, lower_map
        )
        if (
            vp
            and _is_valid_entrypoint_path(vp, allow_examples=allow_example_eps)
            and vp not in verified_eps
        ):
            verified_eps.append(vp)

    corpus_lower = full_corpus.lower()
    llm_fw = _canonicalize_framework(
        str(llm_data.get("framework") or ""), agent_found=llm_found
    )
    if llm_found and not _framework_corroborated(llm_fw, corpus_lower):
        old_fw_check = str(result.get("framework") or "custom_loop").lower()
        llm_fw = (
            old_fw_check
            if old_fw_check in VALID_FRAMEWORKS and old_fw_check != "none"
            else "custom_loop"
        )

    if not llm_found:
        clear_struct = non_agent_reason in CLEAR_STRUCTURAL_NEG_REASONS
        has_runnable_app_file = any(
            posixpath.basename(rel).lower() in RUNNABLE_APP_BASENAMES
            and rel.count("/") <= 2
            and not _is_example_rel(rel)
            for _, rel in files
        )
        if not was_agent_found:
            allow_high_neg = (
                clear_struct
                and llm_conf == "high"
                and not (
                    non_agent_reason == "published_library_sdk"
                    and (has_runnable_app_file or not is_lib_manifest)
                )
            )
            if has_llm_signals and not struct_neg and not allow_high_neg:
                result["agent_confidence"] = "medium"
            else:
                result["agent_confidence"] = llm_conf
            result["borderline_agent"] = result["agent_confidence"] != "high"
            _recompute_overall_confidence(result)
            refined_fields.append("agent_confidence")
            return refined_fields

        valid_neg = non_agent_reason in ALL_VALID_NEG_REASONS
        static_tool_cnt = len(result.get("tool_names") or [])
        static_prompt_len = len(
            str((result.get("prompt") or {}).get("prompt_text") or "").strip()
        )
        strong_non_lib_agent = (
            non_agent_reason == "published_library_sdk"
            and not is_lib_manifest
            and static_has_non_example_ep
            and static_tool_cnt >= 2
            and static_prompt_len >= 200
        )
        old_fw_pre = str(result.get("framework") or "none").strip().lower()
        strong_voice_starter = (
            non_agent_reason == "web_app_no_agent"
            and static_agent_conf == "high"
            and old_fw_pre in ("livekit", "pipecat")
            and _framework_corroborated(old_fw_pre, corpus_lower)
        )
        allow_flip_neg = (
            valid_neg
            and not strong_non_lib_agent
            and not strong_voice_starter
            and (llm_conf == "high" or static_agent_conf == "low")
        )
        if allow_flip_neg:
            final_neg_conf = (
                "medium" if (has_llm_signals and not struct_neg) else llm_conf
            )
            _clear_negative_result(result, final_neg_conf)
            refined_fields.extend(
                [
                    "agent_found",
                    "entrypoints",
                    "framework",
                    "tools",
                    "prompt",
                    "env_vars",
                    "run_mode",
                ]
            )
            return refined_fields
    else:
        if not was_agent_found:
            rescue_eps = list(verified_eps)
            if not rescue_eps and not is_lib_manifest:
                for raw_ep in llm_data.get("entrypoints") or []:
                    vp = _verify_repo_path(
                        str(raw_ep), target_dir, effective_root, valid_map, lower_map
                    )
                    if (
                        vp
                        and _is_valid_entrypoint_path(vp, allow_examples=True)
                        and vp not in rescue_eps
                    ):
                        rescue_eps.append(vp)
            has_ep_llm = _entrypoints_directly_have_llm_signal(
                rescue_eps, target_dir, effective_root, files
            )
            has_repo_fw_llm = (
                has_llm_signals
                and not struct_neg
                and not is_lib_manifest
                and llm_fw != "none"
                and _framework_corroborated(llm_fw, corpus_lower)
            )
            if (
                llm_conf in ("high", "medium")
                and non_agent_reason == "none"
                and rescue_eps
                and (has_ep_llm or has_repo_fw_llm)
            ):
                result["agent_found"] = True
                result["agent_confidence"] = llm_conf
                result["borderline_agent"] = llm_conf != "high"
                result["entrypoints"] = rescue_eps[:6]
                result["framework"] = llm_fw if llm_fw != "none" else "custom_loop"
                result["framework_version"] = None
                result["framework_label"] = None
                result["framework_confidence"] = llm_conf
                if isinstance(result.get("framework_legacy"), dict):
                    result["framework_legacy"]["name"] = result["framework"]
                    result["framework_legacy"]["version"] = None
                    result["framework_legacy"]["label"] = None
                er = analyze_env_and_runtime(
                    target_dir,
                    result["entrypoints"],
                    str(result["framework"]),
                    repo_root=effective_root,
                    existing_env=None,
                )
                result["env_vars"] = er["env_vars"]
                result["run_mode"] = er["run_mode"]
                try:
                    from .static_tools_prompts import extract_tools_and_prompts

                    tp = extract_tools_and_prompts(
                        target_dir,
                        result["entrypoints"],
                        str(result["framework"]),
                        repo_root=effective_root,
                    )
                    if isinstance(tp, dict):
                        result["tools"] = tp.get("tools") or []
                        result["tool_names"] = tp.get("tool_names") or []
                        result["tools_confidence"] = (
                            tp.get("tools_confidence") or "medium"
                        )
                        if isinstance(tp.get("prompt"), dict):
                            result["prompt"] = tp["prompt"]
                except (ImportError, OSError, ValueError, RuntimeError):
                    logger.warning(
                        "static_tools_prompts rescue failed for %s",
                        target_dir,
                        exc_info=True,
                    )
                refined_fields.extend(["agent_found", "entrypoints", "framework"])
            else:
                if has_llm_signals and not struct_neg:
                    result["agent_confidence"] = "medium"
                    result["borderline_agent"] = True
                    _recompute_overall_confidence(result)
                return refined_fields
        else:
            if llm_conf in ("high", "medium") and non_agent_reason == "none":
                result["agent_confidence"] = llm_conf
                result["borderline_agent"] = llm_conf != "high"
                if "agent_confidence" not in refined_fields:
                    refined_fields.append("agent_confidence")
            if (
                verified_eps
                and llm_conf in ("high", "medium")
                and verified_eps[:6] != static_eps
            ):
                result["entrypoints"] = verified_eps[:6]
                refined_fields.append("entrypoints")

    if not bool(result.get("agent_found")):
        return refined_fields

    old_fw = str(result.get("framework") or "none").strip().lower()
    if llm_fw in VALID_FRAMEWORKS and llm_fw != "none" and llm_fw != old_fw:
        blocked_downgrade = (
            old_fw in CORE_NAMED_FRAMEWORKS
            and llm_fw in ("other", "custom_loop")
            and _framework_corroborated(old_fw, corpus_lower)
        )
        if not blocked_downgrade:
            result["framework"] = llm_fw
            result["framework_confidence"] = llm_conf
            result["framework_version"] = None
            result["framework_label"] = None
            if isinstance(result.get("framework_legacy"), dict):
                result["framework_legacy"]["name"] = llm_fw
                result["framework_legacy"]["version"] = None
                result["framework_legacy"]["label"] = None
            if "framework" not in refined_fields:
                refined_fields.append("framework")

    if isinstance(llm_data.get("tools"), list):
        existing_names = list(result.get("tool_names") or [])
        existing_tools = list(result.get("tools") or [])
        by_norm: dict[str, dict[str, Any]] = {}
        for t in existing_tools:
            if isinstance(t, dict) and t.get("name"):
                nk = _norm_tool_key(str(t["name"]))
                if nk and nk not in by_norm:
                    by_norm[nk] = t
        existing_norms = set(by_norm.keys()) | {
            _norm_tool_key(n) for n in existing_names if n
        }
        tool_hint_norms = {_norm_tool_key(h.split("@", 1)[0]) for h in tool_hints if h}
        code_corpus_norm = code_corpus.replace("-", "_").lower()
        strict_reg = len(existing_names) == 0

        verified_names: list[str] = []
        verified_objs: list[dict[str, Any]] = []
        seen_norms: set[str] = set()
        for raw_t in llm_data["tools"][:60]:
            cleaned = _clean_tool_name(str(raw_t))
            if not cleaned:
                continue
            nk = _norm_tool_key(cleaned)
            if not nk:
                continue
            if nk not in by_norm and f"{nk}_tools" in by_norm:
                cleaned = str(by_norm[f"{nk}_tools"]["name"])
                nk = f"{nk}_tools"
            elif nk not in by_norm and f"{nk}_tool" in by_norm:
                cleaned = str(by_norm[f"{nk}_tool"]["name"])
                nk = f"{nk}_tool"
            if nk in seen_norms:
                continue
            if _tool_verified_in_code(
                cleaned,
                code_corpus,
                code_corpus_norm,
                existing_norms,
                tool_hint_norms,
                strict_registration=strict_reg,
            ):
                seen_norms.add(nk)
                verified_names.append(cleaned)
                if nk in by_norm:
                    obj = dict(by_norm[nk])
                    obj["name"] = cleaned
                    verified_objs.append(obj)
                else:
                    verified_objs.append(
                        {
                            "name": cleaned,
                            "file": (result.get("entrypoints") or [""])[0],
                            "line": 0,
                            "kind": "llm_refined",
                            "description": "",
                            "parameters": {},
                        }
                    )

        static_tools_conf = str(result.get("tools_confidence") or "high").lower()
        claude_builtin_set = frozenset(
            {
                "bash",
                "read",
                "write",
                "edit",
                "glob",
                "grep",
                "web_search",
                "web_fetch",
                "task",
                "notebook_edit",
            }
        )
        existing_all_claude_builtins = bool(existing_names) and all(
            _norm_tool_key(n) in claude_builtin_set for n in existing_names
        )
        if verified_names:
            if verified_names != existing_names:
                result["tool_names"] = verified_names
                result["tools"] = verified_objs
                result["tools_confidence"] = "high" if llm_conf == "high" else "medium"
                refined_fields.append("tools")
        elif len(llm_data["tools"]) == 0 and existing_names:
            preserve_claude_builtins = (
                existing_all_claude_builtins
                and str(result.get("framework") or "").lower() == "anthropic_sdk"
                and static_tools_conf == "high"
            )
            if not preserve_claude_builtins:
                result["tool_names"] = []
                result["tools"] = []
                result["tools_confidence"] = "medium"
                refined_fields.append("tools")

    p_obj = result.setdefault(
        "prompt",
        {
            "has_prompt": False,
            "prompt_text": "",
            "prompt_files": [],
            "prompt_source": "",
            "evidence": [],
            "confidence": "low",
        },
    )
    if isinstance(p_obj, dict):
        llm_has_prompt = bool(llm_data.get("has_prompt"))
        llm_excerpt = str(llm_data.get("prompt_excerpt") or "").strip()
        vfiles: list[str] = []
        for raw_pf in llm_data.get("prompt_files") or []:
            vp = _verify_repo_path(
                str(raw_pf), target_dir, effective_root, valid_map, lower_map
            )
            if (
                vp
                and posixpath.splitext(vp)[1].lower() in PROMPT_ALLOWED_EXTS
                and posixpath.basename(vp).lower() not in DISALLOWED_PROMPT_BASENAMES
                and vp not in vfiles
            ):
                vfiles.append(vp)
        if llm_has_prompt:
            static_has_valid_prompt = (
                bool(p_obj.get("has_prompt"))
                and len(str(p_obj.get("prompt_text") or "").strip()) >= 100
                and bool(p_obj.get("prompt_files"))
                and not all(
                    _is_ci_or_meta_rel(str(pf))
                    for pf in (p_obj.get("prompt_files") or [])
                )
            )
            static_p_conf = str(p_obj.get("confidence") or "high").lower()
            static_prev_text = str(p_obj.get("prompt_text") or "").strip()
            static_prev_files = [
                svp
                for spf in (p_obj.get("prompt_files") or [])
                if (
                    svp := _verify_repo_path(
                        str(spf), target_dir, effective_root, valid_map, lower_map
                    )
                )
            ]
            if static_p_conf == "high":
                for svp in static_prev_files[:4]:
                    if (
                        svp not in vfiles
                        and len(vfiles) < 4
                        and any(
                            tok in svp.lower()
                            for tok in (
                                "prompt",
                                "agents.yaml",
                                "tasks.yaml",
                                "instruction",
                                "system",
                            )
                        )
                    ):
                        vfiles.append(svp)
            combined_text, final_pfiles = _extract_grounded_prompt(
                vfiles, llm_excerpt, target_dir, effective_root, files
            )
            if final_pfiles and combined_text:
                if static_has_valid_prompt and len(static_prev_files) > len(
                    final_pfiles
                ):
                    merged_files = list(final_pfiles)
                    for svp in static_prev_files:
                        if svp not in merged_files:
                            merged_files.append(svp)
                    llm_head_budget = max(
                        6000, MAX_PROMPT_TEXT_CHARS - len(static_prev_text) - 4
                    )
                    merged_text = (
                        combined_text[:llm_head_budget] + "\n\n" + static_prev_text
                    )[:MAX_PROMPT_TEXT_CHARS]
                    p_obj["prompt_text"] = merged_text
                    p_obj["prompt_files"] = merged_files[:12]
                else:
                    p_obj["prompt_text"] = combined_text
                    p_obj["prompt_files"] = final_pfiles
                p_obj["has_prompt"] = True
                p_obj["prompt_source"] = p_obj["prompt_files"][0]
                p_obj["confidence"] = "high" if llm_conf == "high" else "medium"
                refined_fields.append("prompt")
        else:
            static_p_conf = str(p_obj.get("confidence") or "high").lower()
            static_pfiles = list(p_obj.get("prompt_files") or [])
            static_ptxt_len = len(str(p_obj.get("prompt_text") or "").strip())
            static_pfiles_invalid = bool(static_pfiles) and all(
                _is_ci_or_meta_rel(pf) for pf in static_pfiles
            )
            strong_static_prompt = (
                static_p_conf == "high"
                and static_ptxt_len >= 150
                and not static_pfiles_invalid
            )
            if not strong_static_prompt and (
                not p_obj.get("prompt_text")
                or static_p_conf != "high"
                or static_pfiles_invalid
                or llm_conf == "high"
            ):
                p_obj["has_prompt"] = False
                p_obj["prompt_text"] = ""
                p_obj["prompt_files"] = []
                p_obj["prompt_source"] = ""
                p_obj["confidence"] = "medium"
                refined_fields.append("prompt")

    e_obj = result.setdefault(
        "env_vars",
        {
            "required": [],
            "optional": [],
            "either_or_groups": [],
            "all_names": [],
            "evidence": {},
            "confidence": "low",
        },
    )
    if isinstance(e_obj, dict):
        static_req = [
            c for x in (e_obj.get("required") or []) if (c := _clean_env_name(str(x)))
        ]
        static_grps = e_obj.get("either_or_groups") or []
        static_opt = {
            c for x in (e_obj.get("optional") or []) if (c := _clean_env_name(str(x)))
        }
        ev_map = e_obj.setdefault("evidence", {})

        code_lower = code_corpus.lower()
        implicit_sdk_keys: set[str] = set()
        for k, needles in SDK_ENV_CORROBORATION.items():
            if k in ev_map or any(n in code_lower for n in needles):
                implicit_sdk_keys.add(k)

        allowed_pool = (
            set(static_req)
            | static_opt
            | {k for g in static_grps for k in g}
            | set(ev_map.keys())
            | corpus_env_tokens
            | implicit_sdk_keys
        )

        active_ep_set = {
            str(ep).strip().replace("\\", "/").lstrip("./")
            for ep in (result.get("entrypoints") or [])
            if ep
        }
        core_cfg_tokens = (
            "config",
            "settings",
            "env",
            "main",
            "app",
            "server",
            "index",
            "runtime",
            "agent",
            "bot",
            "cli",
        )

        def _has_hard_static(k: str) -> bool:
            srcs = ev_map.get(k) or []
            return any(
                any(tag in str(s) for tag in HARD_STATIC_EVIDENCE_TAGS) for s in srcs
            )

        def _has_hard_static_core(k: str) -> bool:
            srcs = ev_map.get(k) or []
            for s in srcs:
                ss = str(s)
                if not any(tag in ss for tag in HARD_STATIC_EVIDENCE_TAGS):
                    continue
                if ":ts_var_guard" not in ss:
                    return True
                src_file = ss.split(":", 1)[0].replace("\\", "/").lstrip("./")
                base_low = posixpath.basename(src_file).lower()
                if src_file in active_ep_set or any(
                    tok in base_low for tok in core_cfg_tokens
                ):
                    return True
            return False

        compose_defaulted_vars: set[str] = set()
        for k, srcs in ev_map.items():
            if _has_hard_static(k):
                continue
            if any(
                (":compose_literal" in str(s) or ":compose_default" in str(s))
                for s in (srcs or [])
            ):
                compose_defaulted_vars.add(k)

        def _can_be_required(k: str) -> bool:
            if not k or k not in allowed_pool:
                return False
            if k in compose_defaulted_vars:
                return False
            return not (
                (_is_observability_var(k) or k in OBSERVABILITY_OPTIONAL_VARS)
                and not _has_hard_static(k)
            )

        demoted_to_opt: set[str] = set()
        req_set: set[str] = set()
        for raw_k in llm_data.get("required_env_vars") or []:
            ck = _clean_env_name(str(raw_k))
            if not ck:
                continue
            if _can_be_required(ck):
                req_set.add(ck)
            elif ck in allowed_pool:
                demoted_to_opt.add(ck)

        groups: list[list[str]] = []
        for grp in llm_data.get("either_or_env_groups") or []:
            if not isinstance(grp, list):
                continue
            gc = sorted(
                {
                    ck
                    for x in grp
                    if (ck := _clean_env_name(str(x)))
                    and _can_be_required(ck)
                    and ck not in req_set
                }
            )
            if len(gc) >= 2:
                gc_set = set(gc)
                if "GOOGLE_CLOUD_PROJECT" in gc_set and gc_set <= {
                    "GOOGLE_API_KEY",
                    "GEMINI_API_KEY",
                    "GOOGLE_CLOUD_PROJECT",
                    "GOOGLE_GENAI_USE_VERTEXAI",
                }:
                    static_has_gcp = "GOOGLE_CLOUD_PROJECT" in static_req
                    static_has_gkey = (
                        "GOOGLE_API_KEY" in static_req or "GEMINI_API_KEY" in static_req
                    )
                    vertex_primary = (
                        "STAGING_BUCKET" in req_set
                        or "STAGING_BUCKET" in static_req
                        or "google_genai_use_vertexai=true" in corpus_lower
                        or "google_genai_use_vertexai=1" in corpus_lower
                        or (static_has_gcp and not static_has_gkey)
                    )
                    if vertex_primary and _can_be_required("GOOGLE_CLOUD_PROJECT"):
                        req_set.add("GOOGLE_CLOUD_PROJECT")
                    else:
                        gkey = (
                            "GOOGLE_API_KEY"
                            if "GOOGLE_API_KEY" in gc_set
                            else (
                                "GEMINI_API_KEY"
                                if "GEMINI_API_KEY" in gc_set
                                else "GOOGLE_CLOUD_PROJECT"
                            )
                        )
                        if _can_be_required(gkey):
                            req_set.add(gkey)
                    continue
                groups.append(gc)

        opt_set = {
            ck
            for x in (llm_data.get("optional_env_vars") or [])
            if (ck := _clean_env_name(str(x))) and ck in allowed_pool
        }

        grp_union_pre = {k for g in groups for k in g}
        if len(static_req) <= 8:
            for sk in static_req:
                if (
                    sk not in req_set
                    and sk not in grp_union_pre
                    and sk not in compose_defaulted_vars
                    and sk not in PLATFORM_DEFAULT_OPTIONAL_VARS
                    and not _is_observability_var(sk)
                    and sk not in OBSERVABILITY_OPTIONAL_VARS
                    and _has_hard_static_core(sk)
                ):
                    req_set.add(sk)

        if str(result.get("framework") or "").lower() == "livekit":
            lk_triad = ("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET")
            if any(k in req_set or k in static_req for k in lk_triad):
                for lk in lk_triad:
                    if lk in allowed_pool and lk in ev_map:
                        req_set.add(lk)

        grounded_tags = (
            ":call_arg",
            ":sdk:",
            ":getenv",
            ":ts_env",
            ":env_template_blank",
            "framework_default:",
        )
        grounded_static_req = [
            k
            for k in static_req
            if _can_be_required(k)
            and (
                _has_hard_static(k)
                or any(
                    tag in str(s)
                    for s in (ev_map.get(k) or [])
                    for tag in grounded_tags
                )
            )
        ]
        has_non_ollama_cloud_key = any(
            k in KNOWN_PROVIDER_ENV_KEYS
            or k.endswith(("_API_KEY", "_TOKEN", "_SECRET"))
            for k in grounded_static_req
        ) or any(k in ALL_LLM_PROVIDER_KEYS for sg in static_grps for k in sg)
        is_pure_local = (
            any(
                tok in code_corpus.lower()
                for tok in ("chatollama", "ollama(", "llama_cpp", "mlx_lm")
            )
            and not has_non_ollama_cloud_key
        )
        if not is_pure_local:
            if not req_set and not groups and (static_req or static_grps):
                if 1 <= len(grounded_static_req) <= 3 and has_non_ollama_cloud_key:
                    req_set = set(grounded_static_req)
                elif len(grounded_static_req) > 3:
                    llm_only = [
                        k for k in grounded_static_req if k in ALL_LLM_PROVIDER_KEYS
                    ]
                    if len(llm_only) == 1:
                        req_set = {llm_only[0]}
                    elif len(llm_only) >= 2:
                        groups.append(sorted(llm_only))
                elif not grounded_static_req and static_grps:
                    for sg in static_grps:
                        sgc = sorted(
                            {
                                ck
                                for x in sg
                                if (ck := _clean_env_name(str(x)))
                                and _can_be_required(ck)
                            }
                        )
                        if len(sgc) >= 2:
                            groups.append(sgc)
            else:
                grp_union_mid = {k for g in groups for k in g}
                has_any_llm_cred = any(
                    k in ALL_LLM_PROVIDER_KEYS
                    or k in ("GOOGLE_CLOUD_PROJECT", "AWS_ACCESS_KEY_ID", "AWS_REGION")
                    for k in (req_set | grp_union_mid)
                )
                if not has_any_llm_cred:
                    static_llm_grps = [
                        sorted(
                            {
                                ck
                                for x in sg
                                if (ck := _clean_env_name(str(x)))
                                and ck in ALL_LLM_PROVIDER_KEYS
                                and _can_be_required(ck)
                            }
                        )
                        for sg in static_grps
                    ]
                    static_llm_grps = [g for g in static_llm_grps if len(g) >= 2]
                    if static_llm_grps:
                        groups.append(static_llm_grps[0])
                    else:
                        real_ev_tags = (
                            ":call_arg",
                            ":sdk:",
                            ":getenv",
                            ":ts_env",
                            ":env_template_blank",
                        )
                        static_llm_keys = [
                            k
                            for k in grounded_static_req
                            if k in ALL_LLM_PROVIDER_KEYS
                            and (
                                _has_hard_static(k)
                                or any(
                                    tag in str(s)
                                    for s in (ev_map.get(k) or [])
                                    for tag in real_ev_tags
                                )
                            )
                        ]
                        if len(static_llm_keys) == 1:
                            req_set.add(static_llm_keys[0])
                        elif len(static_llm_keys) >= 2:
                            groups.append(sorted(static_llm_keys))

        grp_union = {k for g in groups for k in g}
        req_set -= grp_union
        opt_set = (opt_set | static_opt | demoted_to_opt) - req_set - grp_union

        ordered = (sorted(req_set) + sorted(grp_union) + sorted(opt_set))[
            :MAX_ENV_NAMES
        ]
        kept = set(ordered)
        e_obj["required"] = [k for k in sorted(req_set) if k in kept]
        e_obj["either_or_groups"] = [
            [k for k in g if k in kept]
            for g in groups
            if len([k for k in g if k in kept]) >= 2
        ]
        e_obj["optional"] = [k for k in sorted(opt_set) if k in kept]
        e_obj["all_names"] = ordered
        for k in e_obj["required"] + [x for g in e_obj["either_or_groups"] for x in g]:
            if k not in ev_map:
                ev_map[k] = ["llm_refined"]
        e_obj["confidence"] = "high" if llm_conf == "high" else "medium"
        refined_fields.append("env_vars")

    r_obj = result.setdefault("run_mode", {})
    if isinstance(r_obj, dict):
        cur_mode = str(r_obj.get("mode") or "none").strip().lower()
        cur_fam = str(r_obj.get("install_family") or "none").strip().lower()
        cur_start = str(r_obj.get("start_command") or "").strip()
        has_compose = bool(r_obj.get("has_compose"))
        has_docker = has_compose or bool(r_obj.get("has_dockerfile"))

        lmode = str(llm_data.get("run_mode") or "").strip().lower()
        lfam = str(llm_data.get("install_family") or "").strip().lower()
        linst = str(llm_data.get("install_command") or "").strip()
        lstart = str(llm_data.get("start_command") or "").strip()

        cur_is_direct_http = (
            cur_mode == "http_server"
            and bool(HTTP_SERVER_CMD_RE.search(cur_start))
            and cur_fam != "docker"
        )
        if (
            lmode in VALID_RUN_MODES
            and lmode != "none"
            and (lmode != "compose" or (has_compose and not cur_is_direct_http))
        ):
            r_obj["mode"] = lmode

        eff_mode = str(r_obj.get("mode") or cur_mode)
        manifest_root = (
            target_dir
            if (cur_fam in ("none", "") and eff_mode == "library")
            else effective_root
        )
        fam_has_manifest = (
            has_docker
            if lfam == "docker"
            else _has_manifest_for_family(target_dir, manifest_root, files, lfam)
        )
        if (
            lfam in VALID_INSTALL_FAMILIES
            and lfam != "none"
            and fam_has_manifest
            and (cur_fam in ("none", "") or lfam != "docker" or eff_mode == "compose")
            and not (
                cur_fam in LOCKFILE_INSTALL_FAMILIES
                and lfam == "pip"
                and cur_fam in ("uv", "poetry")
            )
        ):
            r_obj["install_family"] = lfam
            if linst and _is_safe_shell_command(linst):
                r_obj["install_command"] = linst
        elif (
            lfam == "none"
            and cur_fam not in LOCKFILE_INSTALL_FAMILIES
            and cur_fam not in ("pip", "npm")
        ):
            r_obj["install_family"] = "none"
            r_obj["install_command"] = ""

        eff_fam = str(r_obj.get("install_family") or cur_fam)
        lstart_clean = _sanitize_start_command(
            lstart, eff_fam, target_dir, effective_root, valid_map
        )
        cur_is_direct = any(
            cur_start.lower().startswith(p) for p in DIRECT_RUN_CMD_PREFIXES
        )
        cur_has_root_runner = bool(ROOT_FRAMEWORK_RUNNER_RE.search(cur_start))
        cur_is_concrete = _is_concrete_verified_cmd(cur_start)
        llm_is_generic_wrapper = bool(GENERIC_PM_WRAPPER_RE.fullmatch(lstart_clean))
        llm_is_opaque_script = _is_opaque_pkg_script_cmd(lstart_clean)
        llm_is_compose_cmd = "compose" in lstart_clean.lower()
        llm_is_shell_script = bool(lstart_clean) and lstart_clean.split()[
            0
        ].lower().endswith(".sh")

        if eff_mode == "library":
            if not lstart_clean or _is_safe_shell_command(lstart_clean):
                r_obj["start_command"] = lstart_clean
        elif lstart_clean and _start_cmd_path_verified(
            lstart_clean, target_dir, effective_root, valid_map, lower_map
        ):
            blocked_compose_overwrite = llm_is_compose_cmd and (
                eff_mode != "compose" or (cur_is_direct and not has_compose)
            )
            blocked_wrapper_downgrade = llm_is_generic_wrapper and cur_has_root_runner
            blocked_script_downgrade = llm_is_opaque_script and cur_is_concrete
            blocked_shell = llm_is_shell_script and bool(cur_start)
            if (
                not blocked_compose_overwrite
                and not blocked_wrapper_downgrade
                and not blocked_script_downgrade
                and not blocked_shell
            ):
                r_obj["start_command"] = lstart_clean

        final_start = _sanitize_start_command(
            str(r_obj.get("start_command") or ""),
            eff_fam,
            target_dir,
            effective_root,
            valid_map,
        )
        r_obj["start_command"] = final_start
        if str(r_obj.get("mode") or "") == "cli" and HTTP_SERVER_CMD_RE.search(
            final_start
        ):
            r_obj["mode"] = "http_server"
        r_obj["confidence"] = "high" if llm_conf == "high" else "medium"
        result["install_family"] = str(r_obj.get("install_family") or "none")
        result["install_command"] = str(r_obj.get("install_command") or "")
        result["start_command"] = str(r_obj.get("start_command") or "")
        refined_fields.append("run_mode")

    result["borderline_agent"] = (
        bool(result.get("agent_found"))
        and str(result.get("agent_confidence") or "").lower() != "high"
    )
    _recompute_overall_confidence(result)
    return refined_fields


def maybe_refine_with_llm(
    target_dir: Path,
    static_result: dict,
    *,
    repo_root: Path | None = None,
    enabled: bool = False,
    allow_llm: bool | None = None,
    model: str | None = None,
) -> tuple[dict, dict]:
    refined = copy.deepcopy(static_result)
    meta: dict[str, Any] = {
        "triggered": False,
        "static_agent_found": bool(static_result.get("agent_found")),
        "reasons": [],
        "model": "",
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 0,
        "total_tokens": 0,
        "cost_usd": 0.0,
        "fields_refined": [],
        "non_agent_reason": "none",
        "negative_reason": "none",
        "skipped_reason": "",
        "error": None,
    }

    is_enabled = bool(allow_llm) if allow_llm is not None else bool(enabled)
    if not is_enabled:
        meta["skipped_reason"] = "disabled"
        return refined, meta

    target = Path(target_dir).expanduser().resolve()
    if (
        static_result.get("error")
        or static_result.get("target_unreadable")
        or not target.is_dir()
    ):
        meta["skipped_reason"] = "target_unreadable"
        return refined, meta

    effective_root = (
        Path(repo_root).expanduser().resolve() if repo_root is not None else target
    )
    if not _is_within(target, effective_root):
        effective_root = target

    should_trigger, reasons, skipped_reason = _should_trigger_llm(target, static_result)
    meta["reasons"] = reasons
    if not should_trigger:
        meta["skipped_reason"] = skipped_reason
        return refined, meta

    api_key = _resolve_anthropic_api_key()
    if not api_key:
        meta["skipped_reason"] = "missing_anthropic_api_key"
        return refined, meta

    files, valid_map, lower_map = _list_repo_files_fast(target)
    dossier, tool_hints = _build_holistic_dossier(
        target, effective_root, static_result, files, valid_map
    )
    meta["triggered"] = True

    llm_data, resolved_model, in_tok, out_tok, cw_tok, cr_tok, err = (
        _call_anthropic_model(api_key, dossier, model)
    )
    if err == "anthropic_package_missing":
        meta["triggered"] = False
        meta["skipped_reason"] = "anthropic_package_missing"
    meta["model"] = resolved_model
    meta["input_tokens"] = in_tok
    meta["output_tokens"] = out_tok
    meta["cache_creation_input_tokens"] = cw_tok
    meta["cache_read_input_tokens"] = cr_tok
    meta["total_tokens"] = in_tok + out_tok + cw_tok + cr_tok
    meta["cost_usd"] = _estimate_cost_usd(
        resolved_model, in_tok, out_tok, cw_tok, cr_tok
    )
    meta["error"] = err

    if llm_data is None:
        return refined, meta

    nar = str(llm_data.get("non_agent_reason") or "none").strip().lower()
    meta["non_agent_reason"] = nar
    meta["negative_reason"] = nar

    full_corpus, code_corpus, corpus_env_tokens = _build_repo_corpora(files, dossier)
    meta["fields_refined"] = _merge_holistic_refinement(
        refined,
        llm_data,
        target,
        effective_root,
        files,
        valid_map,
        lower_map,
        full_corpus,
        code_corpus,
        corpus_env_tokens,
        tool_hints,
    )
    return refined, meta


__all__ = [
    "DEFAULT_MODEL",
    "MODEL_PRICING_PER_MTOK",
    "maybe_refine_with_llm",
]
