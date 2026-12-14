"""Finds the files in a repository that look like agents, from its files alone.

One walk reads each file once and runs nothing. Python files go through the framework
check's own per-file reader, so "builds an agent" means what it means to a build, and a
token pass of the scan's own adds what that reader doesn't keep: the repository files a
file imports, provider clients, setting names and tool registrations.

A candidate imported by another, directly or through files that aren't candidates, is
part of the importer's agent when the importer's sign is as strong or stronger, unless
the importer sits in a side folder and the imported file doesn't. Candidates that import
each other are one agent. A test file is read for what it imports but is never a candidate.
"""

from __future__ import annotations

import ast
import codecs
import json
import keyword
import logging
import math
import os
import posixpath
import re
import time
import tokenize
import warnings
from bisect import bisect_left
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Iterable, Iterator, Literal

from .bundle_author_v2 import _IGNORED_ARTIFACT_PARTS as _BUILD_IGNORED
from .credentials import (
    _CONNECTOR_REQUIREMENTS,
    _LIVEKIT_PROVIDER_CREDENTIALS,
    _OS_ENVIRONMENT,
)
from .framework_detection import (
    _ALWAYS_SKIPPED,
    _DECLARES_LLAMA_INDEX,
    _JS_SDK_SELF_PACKAGES,
    _LLAMA_INDEX_MANIFESTS,
    _TOP_ONLY_SKIPS,
    _bare_workflows,
    _FileScan,
    _has_long_line,
    _is_side_file,
    _is_side_part,
    _is_test_file,
    _local_agents_shadows_sdk,
    _OverBudget,
    _own_modules,
    _read_file,
    _scan_file,
    _visible_tokens,
    _Work,
)
from .reading_entry import MaskSecrets
from .secrets import agent_value_name_reserved, runner_name_reserved
from .source_folder import _FOLDER_FORM, _FOLDER_MAX

try:
    import tomllib as _tomllib
except ModuleNotFoundError:
    try:
        import tomli as _tomllib  # type: ignore[no-redef]
    except ModuleNotFoundError:
        _tomllib = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)
logger.addFilter(MaskSecrets())

Sign = Literal["framework", "graph", "custom_agent", "agent_py", "client", "model"]
Hazard = Literal["", "graphs", "agent_py"]

_FILE_BYTES = 1_048_576
# A hundredth of a folder check's allowance: the crafted files that use a whole one
# take seconds, so one file now costs about a second at most.
_FILE_WORK = 1_000_000_000
# What the walk and its join keep grows with the names the files hold, not with their bytes or
# their number: a crafted 51 KB file of 200 imports of unique dotted names keeps 671 KB, so
# 5,100 of them, inside the byte cap, kept 3.3 GiB (measured 10 Nov). So everything kept is
# charged, where it is kept, at `_block`'s estimate of the allocator's blocks, and the walk
# stops past this many bytes: about 1.9 GB for the scan's process with its baseline, which the
# folder check's child, started after the walk, shares in a 4,096 MB sandbox.
_MAX_HELD = 1_610_612_736
# The files the join works on: Python files that import something or carry their own sign. The
# join's time grows with them; files that do neither don't count, so a repository of many
# small files isn't cut by their number.
_MAX_JOINED = 40_000
_CONFIG_DEPTH = 3
_CONFIG_FILES = 256
_MAX_BYTES = 268_435_456
_NAMES_PER_FILE = 200
_IMPORT_DEPTH = 10
_MAX_AGENTS = 50
_DESCRIBE_FILES = 2_000
_DESCRIBE_BYTES = 33_554_432
_ENV_NAME_MAX = 128
_MAX_PARTS = 64
# The prompt count is an estimate, and every file walked is listed, read or not: past this
# many a tree of prompt files costs memory and adds nothing a person would act on.
_MAX_PROMPT_PATHS = 20_000
# How many folder entries one look for a build's hazard visits, and how many bytes of subfolder
# paths it lists (what `os.walk` holds for the folders it has yet to enter, counted without
# refunds since its stack can't be seen). The hazard is advice, so a tree too big to look
# through gives none rather than the walk's time or memory.
_HAZARD_ENTRIES = 200_000
_HAZARD_PATH_BYTES = 67_108_864
# The most setting names a row keeps: all the answer file writes.
ENV_NAMES_KEPT = 50
# File-based credential aliases are collected through a separate file upload control, never as
# text env vars.
_CREDENTIAL_FILE_ENVS = frozenset(
    {
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GOOGLE_APPLICATION_CREDENTIALS_JSON",
    }
)
# No file system the scan runs on has a path this long, so no file can match.
_MODULE_PATH_MAX = 4_096

_STRENGTH = {
    "framework": 4,
    "graph": 3,
    "custom_agent": 2,
    "agent_py": 1,
    "client": 0,
    "model": 0,
}
# A file that only shows ambiguous model/chat usage: kept only to trigger AI verification
# when no stronger agent exists in the repository.
_WEAKEST = frozenset({"client", "model"})
_RESERVED_ENV_PREFIXES = ("SIMULATOR_", "ALK_")
_RESERVED_ENV_NAMES = frozenset({"HARNESS_WEBHOOK_URL"})
# Bounded AST parse size per file for script-vs-agent classification.
_MAX_AST_BYTES = 256 * 1024
# Raw HTTP/API hints for Python files that talk to an LLM without importing a known SDK.
_RAW_LLM_ENDPOINT_BYTES = (
    b"api.openai.com",
    b"api.anthropic.com",
    b"generativelanguage.googleapis.com",
    b"/chat/completions",
    b"/v1/messages",
    b"/v1/responses",
    b"openrouter.ai",
    b"bedrock-runtime",
)
_PYPROJECT = "pyproject.toml"
_PYPROJECT_NAME = re.compile(
    r"(?ms)^\[(?:project|tool\.poetry)\][^\[]*?^[ \t]*name[ \t]*=[ \t]*[\"']([^\"'\r\n]{1,214})[\"']"
)
_PROJECT_FILES = (_PYPROJECT, "requirements.txt", "setup.py")
# The largest pyproject.toml inspected to tell a project manifest from a tool-only config
# (for example `[tool.pyright]` or `[tool.ruff]` at a monorepo root), and the most bytes of
# pyproject.toml files inspected in one walk. Past either cap, a pyproject.toml still counts.
_PYPROJECT_BYTES = 256 * 1024
_PYPROJECTS_BYTES = 4 * 1024 * 1024
_PYPROJECT_PROJECT_KEYS = ("project", "build-system")
_PYPROJECT_PROJECT_TOOLS = frozenset(
    {
        "flit",
        "hatch",
        "maturin",
        "meson-python",
        "pdm",
        "pixi",
        "poetry",
        "rye",
        "scikit-build",
        "setuptools",
    }
)
_PACKAGE_FILE = "package.json"
_TEMPLATES = (".env.example", ".env.sample", ".env.template")
# The setting names an SDK reads for itself when the code passes no value, so the customer's
# code never names them. These are the only names a template adds to a row (`_env_names`).
# The LiveKit names and the per-provider keys of its plugins come from `credentials.py`, which
# says what a LiveKit agent needs.
# Left out on purpose:
# - `GOOGLE_APPLICATION_CREDENTIALS`: a key file, which the platform takes through its
#   credential-file control, not a text field;
# - `OTEL_EXPORTER_OTLP_ENDPOINT` and `OTEL_EXPORTER_OTLP_HEADERS`: on hosted runs the platform
#   owns trace export, and a filled headers value would be merged into exports sent to its
#   collector;
# - LiteLLM's provider names and the provider keys of LiveKit's OpenAI plugin (`with_cerebras`,
#   `with_x_ai`, ...), too many to list;
# - `FI_API_KEY`, `FI_SECRET_KEY` and `FI_BASE_URL`: omitted from `.env.example` auto-prompting
#   because hosted simulation trace export uses platform ingest keys and setting `FI_BASE_URL`
#   disables traceai simulation export; explicit code reads and manual entries remain accepted;
# - the platform's own `ALK_*` names.
_SDK_SETTINGS: frozenset[str] = frozenset(
    {
        # OpenAI and Azure OpenAI (`openai`): installed, its reading grepped.
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "OPENAI_ORG_ID",
        "OPENAI_PROJECT_ID",
        "OPENAI_API_VERSION",
        "AZURE_OPENAI_API_KEY",
        "AZURE_OPENAI_ENDPOINT",
        "AZURE_OPENAI_AD_TOKEN",
        # Google GenAI (`google-genai` 2.25.0) and Google auth: installed, grepped.
        # `GOOGLE_GENAI_USE_ENTERPRISE` is the name google-adk prefers to `..._USE_VERTEXAI`.
        "GOOGLE_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_GENAI_USE_VERTEXAI",
        "GOOGLE_GENAI_USE_ENTERPRISE",
        "GOOGLE_GEMINI_BASE_URL",
        "GOOGLE_VERTEX_BASE_URL",
        "GOOGLE_CLOUD_PROJECT",
        "GOOGLE_CLOUD_LOCATION",
        # LiveKit's ElevenLabs plugin reads `ELEVEN_API_KEY`, where `credentials.py` names
        # `ELEVENLABS_API_KEY`, the name ElevenLabs' own SDK reads (below): installed, grepped.
        "ELEVEN_API_KEY",
        # Future AGI's tracing (`fi_instrumentation`): installed, grepped. The account names are
        # left out (above).
        "FI_PROJECT_NAME",
        # OpenTelemetry's SDK (`opentelemetry.sdk.environment_variables`): installed, grepped.
        "OTEL_SERVICE_NAME",
        # Hugging Face Hub (`huggingface_hub.utils._auth`): installed, grepped.
        "HF_TOKEN",
        "HUGGING_FACE_HUB_TOKEN",
        # Anthropic: from its SDK's documentation.
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        # Mistral, Cohere and Groq: from each SDK's documentation.
        "MISTRAL_API_KEY",
        "CO_API_KEY",
        "GROQ_API_KEY",
        # ElevenLabs' own SDK: from its documentation.
        "ELEVENLABS_API_KEY",
        # LangSmith, and LangChain's older names for the same settings: from the documentation.
        "LANGSMITH_API_KEY",
        "LANGSMITH_TRACING",
        "LANGSMITH_PROJECT",
        "LANGSMITH_ENDPOINT",
        "LANGCHAIN_API_KEY",
        "LANGCHAIN_TRACING_V2",
        "LANGCHAIN_PROJECT",
        "LANGCHAIN_ENDPOINT",
        # AWS, through boto3, which `strands` uses for Bedrock: from boto3's documentation.
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_REGION",
        "AWS_DEFAULT_REGION",
        # Tavily's search tool, as LangChain's agents use it: `TavilySearch()` reads its key
        # for itself (`langchain_community` 0.3.31's `TavilySearchAPIWrapper` reads the same).
        "TAVILY_API_KEY",
    }
    | frozenset(_CONNECTOR_REQUIREMENTS["livekit"])
    | frozenset(name for names in _LIVEKIT_PROVIDER_CREDENTIALS.values() for name in names)
)
_LANGGRAPH = "langgraph.json"
_SCRIPT_SUFFIXES = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")
_SOURCE_SUFFIXES = (".py", ".ipynb", *_SCRIPT_SUFFIXES)
# Script files nobody writes an agent in: build output, vendored copies, type stubs and tool
# settings. A Python helper beside only these is no reason to pay for the model.
_BUILT_FOLDERS = frozenset({"dist", "build", "static", "vendor", "node_modules"})
_BUILT_ENDINGS = (".min.js", ".d.ts", ".d.mts", ".d.cts")
_CONFIG_ENDINGS = tuple(".config" + suffix for suffix in _SCRIPT_SUFFIXES)

# Each client's provider, and the key it reads for itself when the code passes no `api_key=`.
# LiteLLM's key depends on the model, and Azure's client also needs an endpoint and a version,
# so neither has one here.
_CLIENTS: dict[tuple[str, ...], tuple[str, tuple[str, ...]]] = {
    ("OpenAI",): ("openai", ("OPENAI_API_KEY",)),
    ("AsyncOpenAI",): ("openai", ("OPENAI_API_KEY",)),
    ("AzureOpenAI",): ("openai", ()),
    ("Anthropic",): ("anthropic", ("ANTHROPIC_API_KEY",)),
    ("AsyncAnthropic",): ("anthropic", ("ANTHROPIC_API_KEY",)),
    # Either name: the credential check offers the two as one choice.
    ("genai", "Client"): ("google_genai", ("GEMINI_API_KEY", "GOOGLE_API_KEY")),
    ("Mistral",): ("mistral", ("MISTRAL_API_KEY",)),
    ("cohere", "Client"): ("cohere", ("CO_API_KEY",)),
    ("cohere", "ClientV2"): ("cohere", ("CO_API_KEY",)),
    ("Groq",): ("groq", ("GROQ_API_KEY",)),
    ("litellm", "completion"): ("litellm", ()),
    ("litellm", "acompletion"): ("litellm", ()),
}
_MODEL_KEYS: dict[tuple[str, ...], tuple[str, ...]] = {
    ("ChatOpenAI",): ("OPENAI_API_KEY",),
    ("AzureChatOpenAI",): ("AZURE_OPENAI_API_KEY",),
    ("OpenAIChat",): ("OPENAI_API_KEY",),
    ("OpenAIServerModel",): ("OPENAI_API_KEY",),
    ("ChatAnthropic",): ("ANTHROPIC_API_KEY",),
    ("ChatGoogleGenerativeAI",): ("GOOGLE_API_KEY",),
    ("GoogleGenerativeAI",): ("GOOGLE_API_KEY",),
    ("ChatGroq",): ("GROQ_API_KEY",),
    ("ChatMistralAI",): ("MISTRAL_API_KEY",),
    ("ChatCohere",): ("CO_API_KEY",),
}
_PY_SDK_SELF_PACKAGES = frozenset(
    {
        "openai",
        "anthropic",
        "google-genai",
        "google-generativeai",
        "mistralai",
        "groq",
        "cohere",
        "tiktoken",
        "instructor",
        "outlines",
        "litellm",
    }
)
_DATA_MODEL_FOLDERS = frozenset(
    {
        "models",
        "model",
        "schemas",
        "schema",
        "types",
        "dto",
        "entities",
        "generated",
        "pb",
    }
)
# A client given its key, or put in Vertex AI mode, in its call reads no key for itself.
_KEY_ARGUMENTS = (
    ["api_key"],
    ["vertexai"],
    ["openai_api_key"],
    ["anthropic_api_key"],
    ["google_api_key"],
    ["groq_api_key"],
    ["mistral_api_key"],
    ["cohere_api_key"],
)
# Either flag, in a template or the code, puts google-genai in Vertex AI mode, where it uses the
# cloud's credentials and no key.
_VERTEX_FLAGS = frozenset({"GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_GENAI_USE_ENTERPRISE"})
_GOOGLE_KEYS = frozenset({"GEMINI_API_KEY", "GOOGLE_API_KEY"})
# The key a framework's SDK reads for itself with its default model.
_FRAMEWORK_KEYS = {
    "openai_agents": ("OPENAI_API_KEY",),
    "claude_agent_sdk": ("ANTHROPIC_API_KEY",),
    "livekit": _CONNECTOR_REQUIREMENTS["livekit"],
}
EnvKind = Literal["required", "optional", "unclear"]
_KIND_RANK: dict[str, int] = {"optional": 0, "unclear": 1, "required": 2}
_SIMPLE_STATEMENTS = (ast.Expr, ast.Assign, ast.AnnAssign, ast.AugAssign, ast.Return)
_SECRET_ARGUMENTS = frozenset(
    {
        "api_key",
        "api_secret",
        "api_token",
        "access_token",
        "auth_token",
        "client_secret",
        "password",
        "secret",
        "secret_key",
        "token",
    }
)
_EXIT_CALLS = frozenset({"sys.exit", "exit", "quit", "os._exit"})
_MISSING_ERRORS = frozenset({"KeyError", "LookupError", "Exception", "BaseException"})
_SCOPES = (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
_PROVIDER_MODULES = (
    ("openai",),
    ("anthropic",),
    ("google", "genai"),
    ("mistralai",),
    ("cohere",),
    ("groq",),
    ("litellm",),
)
_TOOL_DECORATORS = frozenset({"tool", "function_tool"})
# A `tools=[...]` argument, or a module's own `tools` or `TOOLS` list, names its tools.
_TOOL_LISTS = (["tools"], ["TOOLS"])
# A row's distinct tool names are counted up to this many, far past any one agent's.
_TOOLS_COUNTED = 1_000
_OPENERS = frozenset("([{")
_CLOSERS = frozenset(")]}")
_SETTING_CALLS = (["os", "getenv"], ["os", "environ", "get"], ["os", "environ", "pop"])
# Test files, and every file in a test folder: read for what they import, never an agent.
_TEST_FOLDERS = frozenset(
    {
        "tests",
        "test",
        "__tests__",
        "unit_tests",
        "unit_test",
        "integration_tests",
        "integration_test",
        "e2e",
        "e2e_tests",
        "e2e_test",
        "testdata",
        "test_data",
        "fixtures",
        "spec",
        "specs",
    }
)
# Folders that hold utility scripts, evals, benchmarks, docs, vendored code, or ops tooling:
# never returned as runnable agents. (examples/samples/demos stay side-folder fallbacks only.)
_NON_AGENT_FOLDERS = _TEST_FOLDERS | frozenset(
    {
        "scripts",
        "script",
        "bin",
        "hack",
        "ops",
        "ci",
        "infra",
        "deploy",
        "deployment",
        "migrations",
        "migration",
        "seeds",
        "seed",
        "cron",
        "notebooks",
        "notebook",
        "evals",
        "eval",
        "evaluations",
        "evaluation",
        "benchmarks",
        "benchmark",
        "bench",
        "experiments",
        "experiment",
        "docs",
        "doc",
        "vendor",
        "vendored",
        "third_party",
        "external",
        "archive",
        "archived",
        "legacy",
        "deprecated",
    }
)
_NON_AGENT_FILES = frozenset(
    {
        "setup.py",
        "manage.py",
        "noxfile.py",
        "fabfile.py",
        "conftest.py",
    }
)
_MCP_MODULES = frozenset({"mcp", "fastmcp", "langchain_mcp_adapters"})
_MCP_CALLS = frozenset(
    {
        "ClientSession",
        "stdio_client",
        "sse_client",
        "streamablehttp_client",
        "MultiServerMCPClient",
    }
)
_SERVER_MODULES = frozenset(
    {
        "fastapi",
        "flask",
        "starlette",
        "aiohttp",
        "tornado",
        "quart",
        "sanic",
        "litestar",
        "websockets",
        "socketio",
        "grpc",
        "gradio",
        "streamlit",
        "chainlit",
        "a2a",
        "uvicorn",
        "hypercorn",
    }
)
_SERVER_SIGNALS = frozenset(
    {
        "FastAPI",
        "APIRouter",
        "Flask",
        "Blueprint",
        "Starlette",
        "ChatInterface",
        "on_message",
        "chat_input",
        "websocket",
        "route",
        "post",
        "get",
        "run",
        "add_api_route",
        "add_websocket_route",
    }
)
_CLI_MODULES = frozenset({"argparse", "click", "typer", "fire", "optparse"})
_TOOL_DISPATCH_ATTRS = frozenset({"tool_calls", "function_call", "tool_use", "call_tool"})
_TOOL_DISPATCH_STRINGS = frozenset(
    {"tool_calls", "tool_use", "function_call", "tool_call_id", "tool_result"}
)
_SYSTEM_PROMPT_KEYWORDS = frozenset({"system", "system_instruction", "instructions"})
_NON_AGENT_API_CHAINS = (
    ("embeddings", "create"),
    ("audio", "transcriptions", "create"),
    ("audio", "translations", "create"),
    ("audio", "speech", "create"),
    ("images", "generate"),
    ("images", "edit"),
    ("images", "create_variation"),
    ("moderations", "create"),
    ("files", "create"),
    ("batches", "create"),
    ("fine_tuning", "jobs", "create"),
    ("models", "embed_content"),
    ("models", "count_tokens"),
    ("messages", "count_tokens"),
)
_NON_AGENT_API_METHODS = frozenset(
    {
        "embed",
        "embed_content",
        "embed_documents",
        "embed_query",
        "embedding",
        "aembedding",
        "rerank",
        "count_tokens",
    }
)
_CHAT_API_CHAINS = (
    ("chat", "completions", "create"),
    ("chat", "completions", "parse"),
    ("chat", "completions", "stream"),
    ("completions", "create"),
    ("responses", "create"),
    ("responses", "stream"),
    ("responses", "parse"),
    ("messages", "create"),
    ("messages", "stream"),
    ("models", "generate_content"),
    ("models", "generate_content_stream"),
    ("chats", "create"),
)
_CHAT_API_METHODS = frozenset(
    {
        "generate_content",
        "generate_content_stream",
        "send_message",
        "send_message_stream",
        "chat_stream",
        "completion",
        "acompletion",
    }
)
_MODEL_INVOKE_METHODS = frozenset({"invoke", "ainvoke", "stream", "astream", "bind_tools"})
# Subfolders that hold child/sub-agents belonging to a parent coordinator in the same project.
_SUB_AGENT_FOLDERS = frozenset(
    {
        "sub_agents",
        "subagents",
        "workers",
        "crews",
        "sub_crews",
        "specialists",
        "child_agents",
        "participants",
        "members",
    }
)
_DELEGATION_CALLS = frozenset(
    {
        "create_supervisor",
        "create_swarm",
        "create_handoff_tool",
        "handoff",
        "as_tool",
        "AgentTool",
        "AsyncSubAgent",
        "CompiledSubAgent",
        "SequentialAgent",
        "ParallelAgent",
        "LoopAgent",
        "Crew",
        "GroupChat",
        "GroupChatManager",
        "RoundRobinGroupChat",
        "SelectorGroupChat",
        "MagenticOneGroupChat",
        "GraphFlow",
        "DiGraphBuilder",
        "MagenticOne",
        "Swarm",
        "AgentGroupChat",
        "MagenticOrchestration",
        "SequentialOrchestration",
        "ConcurrentOrchestration",
        "HandoffOrchestration",
        "GroupChatOrchestration",
        "GraphBuilder",
        "AgentGraph",
        "HandoffTool",
        "FlowManager",
    }
)
_DELEGATION_ARGUMENTS = frozenset(
    {"handoffs", "sub_agents", "subagents", "async_subagents", "managed_agents"}
)
_DELEGATION_CALL_ARGUMENTS = {
    "Team": "members",
    "AgentWorkflow": "agents",
    "ClaudeAgentOptions": "agents",
    "AgentGroupChat": "agents",
    "SequentialOrchestration": "members",
    "ConcurrentOrchestration": "members",
    "HandoffOrchestration": "members",
    "GroupChatOrchestration": "members",
    "MagenticOrchestration": "members",
    "RoundRobinGroupChat": "participants",
    "SelectorGroupChat": "participants",
    "MagenticOneGroupChat": "participants",
    "Swarm": "participants",
    "Graph": "nodes",
}
_TRANSFER_PREFIX = "transfer_to_"
_GENERIC_ENTRY_NAMES = frozenset({"main.py", "app.py", "server.py", "run.py"})
# Plain coordinator/entrypoint filenames that can unite multiple same-project child agents.
_COORDINATOR_NAMES = frozenset(
    {
        "main.py",
        "app.py",
        "server.py",
        "run.py",
        "orchestrator.py",
        "supervisor.py",
        "coordinator.py",
        "router.py",
        "workflow.py",
        "flow.py",
        "team.py",
        "crew.py",
        "swarm.py",
        "graph.py",
        "pipeline.py",
        "manager.py",
    }
)
_STRING_PREFIXES = frozenset({"", "r", "u"})

_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# Only the name is captured: the rest of the line holds a value and is never kept. A second
# `=` straight after the first is base64 padding, the last line of a pasted key, not a setting.
_TEMPLATE_LINE = re.compile(r"[ \t]*(?:export[ \t]+)?([^\s=]+)[ \t]*=(?!=)")
_ENCODED_LENGTH = 16
# An unquoted value this long in base64's alphabets is a pasted key, which may wrap onto the
# lines below it.
_ENCODED_VALUE = re.compile(r"[A-Za-z0-9+/_-]{40,}={0,2}")
_KEY_BEGIN = "-----BEGIN"
_KEY_END = "-----END"
_DOUBLE_QUOTE_CLOSE = re.compile(r'(?<!\\)"')
_BACKTICK_CLOSE = re.compile(r"(?<!\\)`")
_PROCESS_ENV = re.compile(
    r"(?<![\w$.])(?:(?:globalThis|global)\.)?process\.env(?:\.([A-Za-z_$][\w$]*)"
    r"|\[\s*(?:\"([^\"\\\r\n]*)\"|'([^'\\\r\n]*)')\s*\])"
)
_SCRIPT_FALLBACK = re.compile(r"\s*(?:\?\?|\|\|)")
_SCRIPT_ASSERTED = re.compile(r"!(?!=)")
_SCRIPT_NEGATED = re.compile(r"!\s*\Z")
_SCRIPT_STOP = (
    r"\)\s*(?:\{\s*(?:[A-Za-z_$][\w$.]{0,60}\s*\([^;{}]{0,200}\)\s*;\s*)?)?"
    r"(?:throw\b|process\.exit\s*\()"
)
_SCRIPT_THROWS = re.compile(r"[^;{}]{0,400}?" + _SCRIPT_STOP)
_SCRIPT_DESTRUCTURED = re.compile(
    r"(?<![\w$])(?:const|let|var)\s*\{([^{}]{1,4000})\}\s*=\s*process\.env(?![\w$.\[?])"
)
_SCRIPT_DESTRUCTURED_NAME = re.compile(
    r"\s*([A-Za-z_$][\w$]*)\s*(?::\s*[A-Za-z_$][\w$]*\s*)?(=)?"
)
_SCRIPT_ENV_ALIAS = re.compile(
    r"(?<![\w$.])([A-Za-z_$][\w$]*)\s*=\s*(?:process\.env|import\.meta\.env|Bun\.env)(?![\w$.\[?])"
)
_SCRIPT_EXTRA_ENV = re.compile(
    r"(?<![\w$.])(?:import\.meta\.env|Bun\.env)(?:\.([A-Za-z_$][\w$]*)"
    r"|\[\s*(?:\"([^\"\\\r\n]*)\"|'([^'\\\r\n]*)')\s*\])"
    r"|(?<![\w$.])Deno\.env\.get\(\s*(?:\"([^\"\\\r\n]*)\"|'([^'\\\r\n]*)')\s*\)"
)
_SCRIPT_TERNARY = re.compile(r"\s*\?(?!\?|\.)")
_SCRIPT_THROW_GUARD = re.compile(
    r"\bif\s*\(\s*!\s*([A-Za-z_$][\w$]*)(?![\w$])(?:(?!&&)[^;{}]){0,120}" + _SCRIPT_STOP
)
_SCRIPT_BRACE = re.compile(r"[{}]")
_SCRIPT_MISSING_TEST = re.compile(r"\s*={2,3}\s*(?:undefined|null|\"\"|'')(?![\w$])")
_SCRIPT_PRESENCE_END = re.compile(r"\s*(?:\)|&&|!==?\s*(?:undefined|null)(?![\w$]))")
_SCRIPT_GUARD_REACH = 600
_SCRIPT_IF_PRESENCE = re.compile(r"(?:^|[;\n{])\s*(?:else\s+)?if\s*\(\s*!?\s*\Z")
_SCRIPT_VAR_BIND = re.compile(
    r"(?<![\w$])(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*"
    r"(?::\s*[A-Za-z_$][\w$]*(?:\s*\|\s*[A-Za-z_$][\w$]*){0,4}\s*)?=\s*\Z"
)
_SCRIPT_ZOD_FIELD = re.compile(
    r"(?m)^[ \t]*([A-Z][A-Z0-9_]{2,})[ \t]*:[ \t]*z(?=\s*\.)[^\n]{0,160}"
)
_SCRIPT_ZOD_CHAIN = re.compile(r"\n[ \t]*\.[^\n]{0,160}")
_SCRIPT_ZOD_CHAIN_LINES = 8
_SCRIPT_ZOD_OPTIONAL = re.compile(r"\.(?:optional|default|nullish)\s*\(")
_SCRIPT_ZOD_OBJECT = re.compile(
    r"(?P<create>(?<![\w$.])createEnv\s*\()"
    r"|(?:(?<![\w$.])(?P<name>[A-Za-z_$][\w$]*)\s*=\s*)?(?<![\w$.])z\s*\.\s*object\s*\("
)
_SCRIPT_ENV_PARSE = r"\.\s*(?:safeParse|parse)\s*\(\s*process\.env(?![\w$.\[])"
_SCRIPT_PARSED_SCHEMA = re.compile(
    r"(?<![\w$.])([A-Za-z_$][\w$]*)\s*" + _SCRIPT_ENV_PARSE
)
_SCRIPT_PARSED_INLINE = re.compile(r"\)\s*" + _SCRIPT_ENV_PARSE)
_SCRIPT_PARSES_ENV = re.compile(r"\s*" + _SCRIPT_ENV_PARSE)
_SCRIPT_STRING = r"\"(?:[^\"\\\n]|\\.)*\"?|'(?:[^'\\\n]|\\.)*'?|`(?:[^`\\]|\\.)*`?"
_SCRIPT_PAREN = re.compile(_SCRIPT_STRING + r"|[()]")
_SCRIPT_CODE_SPANS = re.compile(
    "(" + _SCRIPT_STRING + r")|//[^\n]*|/\*(?:[^*]|\*(?!/))*(?:\*/)?"
)
_SCRIPT_TYPE_IMPORT = re.compile(
    r"\b(?:import|export)\s+type\b[^;'\"`]{0,400}[\"'][^\"'\n]{0,200}[\"']"
)
_SCRIPT_NOT_NEWLINE = re.compile(r"[^\n]")
_SCRIPT_ARGUMENTS_REACH = 2_000
_SCRIPT_CALLS = 16
_SCRIPT_ALIASES = 32
_SCRIPT_SCHEMA_REACH = 20_000
_SCRIPT_SCHEMAS = 16
_SCRIPT_IMPORT_SPEC = re.compile(
    r"""(?:\bfrom\s*|\bimport\s*(?:\(\s*)?|\brequire\s*\(\s*)["']([^"'\n]{1,200})["']"""
)
_JS_AGENT_RULES: tuple[tuple[str, tuple[str, ...], re.Pattern[str]], ...] = (
    (
        "langgraph",
        ("@langchain/langgraph",),
        re.compile(r"\b(?:StateGraph|MessageGraph|createReactAgent|entrypoint)\b"),
    ),
    (
        "langchain",
        ("langchain", "@langchain/core"),
        re.compile(
            r"\b(?:createReactAgent|createToolCallingAgent|createOpenAIToolsAgent|"
            r"createStructuredChatAgent|AgentExecutor|createAgent)\b"
        ),
    ),
    (
        "openai_agents",
        ("@openai/agents", "@openai/agents-core"),
        re.compile(
            r"\b(?:new\s+Agent|Agent\.create|new\s+RealtimeAgent|RealtimeAgent)\b"
        ),
    ),
    (
        "livekit",
        ("@livekit/agents",),
        re.compile(
            r"\b(?:defineAgent|AgentSession|VoicePipelineAgent|cli\.runApp|llm\.Agent)\b"
        ),
    ),
    (
        "claude_agent_sdk",
        ("@anthropic-ai/claude-agent-sdk", "@anthropic-ai/claude-code"),
        re.compile(r"\bquery\s*\(|\bClaudeSDKClient\b"),
    ),
    (
        "google_adk",
        ("@google/adk",),
        re.compile(
            r"\b(?:LlmAgent|SequentialAgent|ParallelAgent|LoopAgent|new\s+Agent)\b"
        ),
    ),
    (
        "mastra",
        ("@mastra/core",),
        re.compile(r"\b(?:new\s+Mastra|new\s+Agent)\b"),
    ),
    (
        "voltagent",
        ("@voltagent/core",),
        re.compile(r"\b(?:new\s+VoltAgent|new\s+Agent)\b"),
    ),
    (
        "vercel_ai",
        ("ai",),
        re.compile(
            r"\b(?:new\s+ToolLoopAgent|ToolLoopAgent|experimental_createMCPClient)\b"
        ),
    ),
)
_JS_VERCEL_STREAM_CALL = re.compile(r"\b(?:streamText|generateText)\s*\(")
_JS_VERCEL_AGENT_SIGNAL = re.compile(r"\b(?:tools|maxSteps|stopWhen)\s*:")
_JS_VERCEL_IMPORTS = re.compile(r"\bimport\s*\{([^}]{0,800})\}\s*from\s*[\"']ai[\"']")
_JS_VERCEL_AGENT_CLASS = re.compile(r"\b(?:Experimental_Agent|Agent)\b")
_JS_VERCEL_AGENT_NEW = re.compile(r"\bnew\s+(?:Experimental_Agent|Agent)\s*\(")
_JS_SDK_IMPLIED: tuple[
    tuple[re.Pattern[str], tuple[str, ...], tuple[str, ...]], ...
] = (
    (
        re.compile(r"\b(?:new\s+OpenAI|new\s+ChatOpenAI|createOpenAI)\s*\("),
        ("openai", "@langchain/openai", "@ai-sdk/openai", "@openai/agents"),
        ("OPENAI_API_KEY",),
    ),
    (
        re.compile(r"\b(?:new\s+Anthropic|new\s+ChatAnthropic|createAnthropic)\s*\("),
        ("@anthropic-ai/sdk", "@langchain/anthropic", "@ai-sdk/anthropic"),
        ("ANTHROPIC_API_KEY",),
    ),
    (
        re.compile(
            r"\b(?:new\s+GoogleGenAI|new\s+GoogleGenerativeAI|createGoogleGenerativeAI)\s*\("
        ),
        (
            "@google/genai",
            "@google/generative-ai",
            "@ai-sdk/google",
            "@langchain/google-genai",
        ),
        ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    ),
    (
        re.compile(r"\b(?:new\s+Groq|createGroq|new\s+ChatGroq)\s*\("),
        ("groq-sdk", "@ai-sdk/groq", "@langchain/groq"),
        ("GROQ_API_KEY",),
    ),
    (
        re.compile(r"\b(?:new\s+Mistral|createMistral|new\s+ChatMistralAI)\s*\("),
        ("@mistralai/mistralai", "@ai-sdk/mistral", "@langchain/mistralai"),
        ("MISTRAL_API_KEY",),
    ),
)
_JS_AI_SDK_PROVIDER_CALLS: tuple[
    tuple[str, str, re.Pattern[str], tuple[str, ...]], ...
] = (
    ("@ai-sdk/openai", "openai", re.compile(r"\bopenai\s*\("), ("OPENAI_API_KEY",)),
    (
        "@ai-sdk/anthropic",
        "anthropic",
        re.compile(r"\banthropic\s*\("),
        ("ANTHROPIC_API_KEY",),
    ),
    (
        "@ai-sdk/google",
        "google",
        re.compile(r"\bgoogle\s*\("),
        ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    ),
    ("@ai-sdk/groq", "groq", re.compile(r"\bgroq\s*\("), ("GROQ_API_KEY",)),
    ("@ai-sdk/mistral", "mistral", re.compile(r"\bmistral\s*\("), ("MISTRAL_API_KEY",)),
)
_JS_API_KEY_OPTION = re.compile(r"\b(?:apiKey|api_key|vertexai)\s*[:,}]|\.\.\.")
_JS_PROVIDER_FACTORY = re.compile(
    r"(?<![\w$.])([A-Za-z_$][\w$]*)\s*=\s*"
    r"create(?:OpenAI|Anthropic|GoogleGenerativeAI|Groq|Mistral)\s*\("
)


def _alias_reads(aliases: set[str]) -> re.Pattern[str]:
    bound = "|".join(re.escape(alias) for alias in sorted(aliases)[:_SCRIPT_ALIASES])
    return re.compile(
        rf"(?<![\w$.])(?:{bound})(?:\?\.|\.)([A-Z_][A-Z0-9_]*)(?![\w$])"
        rf"|(?<![\w$.])(?:{bound})(?:\?\.)?\[\s*(?:\"([A-Z_][A-Z0-9_]*)\"|'([A-Z_][A-Z0-9_]*)')\s*\]"
    )


@dataclass(frozen=True)
class Candidate:
    entry: str
    subfolder: str
    sign: Sign
    side: bool
    builds: tuple[str, ...]
    build_may_stop: Hazard
    partial: bool
    env_names: tuple[str, ...]
    tools: int
    prompt_files: int
    evidence: tuple[tuple[str, str, int], ...]
    env_reads: tuple[tuple[str, EnvKind, str, int], ...] = ()

    @property
    def required_env(self) -> tuple[str, ...]:
        return tuple(name for name, kind, _, _ in self.env_reads if kind == "required")

    @property
    def unclear_env(self) -> tuple[str, ...]:
        return tuple(name for name, kind, _, _ in self.env_reads if kind == "unclear")


@dataclass(frozen=True)
class WalkResult:
    agents: tuple[Candidate, ...]
    more_than_fifty: bool
    stopped: Literal["", "limit", "clock", "memory"]
    unread_files: int
    source_outside_side: bool
    candidate_outside_side: bool
    # A TypeScript or JavaScript file outside side folders. The walk never makes one a
    # candidate, so an agent written in one is only the model's to find.
    script_outside_side: bool
    # Candidates outside side folders, every one of them only calling a model.
    only_weak_outside_side: bool
    paths_left_out: int
    upload_others: int
    # Of `upload_others`, those inside side folders.
    upload_others_side: int


@dataclass(frozen=True)
class _AstSignals:
    """Structural agent-vs-script signals from a bounded AST pass on LLM/agent files."""

    has_chat_call: bool = False
    has_non_agent_api: bool = False
    has_agent_loop: bool = False
    has_tools_or_mcp: bool = False
    has_tool_dispatch: bool = False
    has_server_or_chat_ui: bool = False
    has_system_prompt: bool = False
    is_cli_script: bool = False
    only_factory_client: bool = False


_NO_AST = _AstSignals()


@dataclass(frozen=True)
class _Facts:
    """What one Python or script file showed: small tuples, never its tokens."""

    builds: tuple[tuple[str, int], ...]
    # A chat model on its own, which the framework check already counts as its framework.
    models: tuple[tuple[str, int], ...]
    found_any: bool
    openai_agents: int
    provider: bool
    clients: tuple[tuple[str, int], ...]
    env: tuple[str, ...]
    # Distinct tool names: decorated, or listed in a `tools=` argument or a module's `TOOLS`.
    tools: tuple[str, ...]
    # The keys its clients read for themselves (`_CLIENTS`); its frameworks' come from `_file_keys`.
    keys: tuple[str, ...]
    imports: tuple[tuple[int, tuple[str, ...]], ...]
    # `graph_id` references (e.g. DeepAgents AsyncSubAgent specs) to sibling langgraph.json graphs.
    graph_refs: tuple[str, ...] = ()
    delegates: bool = False
    invokes: tuple[tuple[str, int], ...] = ()
    ast: _AstSignals = _NO_AST
    raw_llm_hint: bool = False
    only_openai_agents: bool = False
    env_reads: tuple[tuple[str, EnvKind, int], ...] = ()
    key_line: int = 0
    bare_workflows: bool = False


@dataclass(frozen=True)
class _Owned:
    names: list[str]
    tools: int
    keys: dict[str, tuple[str, int]]
    reads: dict[str, tuple[EnvKind, str, int]]


@dataclass(frozen=True)
class _Agent:
    entry: str
    sign: Sign
    side: bool
    subfolder: str
    absorbed_builds: tuple[tuple[str, str, int], ...] = ()


class _Unread(Exception):
    pass


# CPython's sizes on a 64-bit build, as asked of the allocator, measured on 3.12, the Python the
# hosted image builds the kit's venv with (`_SIZES_MEASURED_ON`): a str (`_text`, which uses
# 3.11's 49-byte header, so on 3.12 and 3.13, at 41, it is 8 bytes high), a tuple
# (`_TUPLE` and a slot per item), a set's own object, one dict or set entry with its share of
# the table, a facts object, and the join's share for a file that could be an agent (its sign,
# its component bookkeeping, its row) beside three path strings `_project_of` and
# `_subfolder` make. Each is then charged at the block the allocator gives it (`_block`).
_SIZES_MEASURED_ON = (3, 12)
_TUPLE = 40
_SLOT = 8
_SET = 216
_ENTRY = 112
_FACTS = 512
_JOIN_SHARE = 768
# What the join holds for every kept file however it's joined: its place in the sorted list of
# paths and in one search's set of files seen. Held by
# `test_a_fan_out_join_is_charged_without_its_base`, which fails with this at 0.
_JOIN_PER_FILE = 64
# What the join holds whatever was kept: its result, and up to `_MAX_AGENTS` rows with their
# names and evidence. Charged once, when the walk starts. A build hazard's own look is
# bounded on its own (`_HAZARD_PATH_BYTES`).
_JOIN_BASE = 262_144
# An int above 256 is an object of its own.
_SMALL_INT = 256
_INT = 48


def _block(size: int) -> int:
    """The block the allocator gives ``size`` bytes: pymalloc's 16-byte classes up to 512,
    then glibc's malloc, whose header and alignment this rounds above (the sandbox is Linux)."""
    if size <= 512:
        return (size + 15) // 16 * 16
    return (size + 16 + 15) // 16 * 16


def _text(name: str) -> int:
    """A str's block: 49 + one byte a character when ASCII, 80 + four bytes otherwise."""
    return _block(49 + len(name) if name.isascii() else 80 + 4 * len(name))


def _tuple(items: int) -> int:
    return _block(_TUPLE + _SLOT * items)


def _held_names(names: Iterable[str]) -> int:
    """Names kept in a set or a dict, each with its entry."""
    return sum(_ENTRY + _text(name) for name in names)


def _held_package_dirs(folder: str, found: tuple[tuple[tuple[str, ...], str], ...]) -> int:
    return (
        _ENTRY
        + _text(folder)
        + _tuple(len(found))
        + sum(
            _tuple(2) + _tuple(len(prefix)) + sum(map(_text, prefix)) + _text(target)
            for prefix, target in found
        )
    )


def _package_dirs(data: bytes) -> tuple[tuple[tuple[str, ...], str], ...]:
    from ._toml import tomllib

    if tomllib is None:  # Python 3.10 without tomli: the caller skips the file
        raise ImportError("tomllib")
    document = tomllib.loads(data.decode("utf-8-sig"))
    tool = document.get("tool")
    setuptools = tool.get("setuptools") if isinstance(tool, dict) else None
    mapping = setuptools.get("package-dir") if isinstance(setuptools, dict) else None
    if not isinstance(mapping, dict):
        return ()
    found: list[tuple[tuple[str, ...], str]] = []
    for name, folder in list(mapping.items())[:_NAMES_PER_FILE]:
        if not isinstance(name, str) or not isinstance(folder, str) or folder.startswith("/"):
            continue
        target = posixpath.normpath(folder) if folder else "."
        if target == ".." or target.startswith("../"):
            continue
        found.append((tuple(name.split(".")) if name else (), "" if target == "." else target))
    return tuple(sorted(found, key=lambda pair: -len(pair[0])))


def _pyproject_name(data: bytes) -> str | None:
    text = data.decode("utf-8-sig")
    if _tomllib is None:
        found = _PYPROJECT_NAME.search(text)
        name = found.group(1) if found else None
    else:
        document = _tomllib.loads(text)
        tool = document.get("tool")
        name = None
        for table in (
            document.get("project"),
            tool.get("poetry") if isinstance(tool, dict) else None,
        ):
            if isinstance(table, dict) and isinstance(table.get("name"), str):
                name = table["name"]
                break
    return re.sub(r"[-_.]+", "-", name.strip()).lower() if name else None


def _package_name(data: bytes) -> str:
    document = json.loads(data.decode("utf-8"))
    name = document.get("name") if isinstance(document, dict) else None
    return name.strip().lower() if isinstance(name, str) else ""


def _joined(path: str, facts: _Facts) -> bool:
    """Whether the file counts against `_MAX_JOINED`: it imports something or carries its own
    sign. A graph target isn't known yet when its facts are kept, so it doesn't count."""
    return bool(facts.imports) or bool(facts.graph_refs) or _sign(path, facts, {}) is not None


def _join_share(path: str) -> int:
    return _JOIN_SHARE + 3 * _text(path)


def _held_for_join(path: str, facts: _Facts) -> int:
    """What the join will hold for one kept file: its import list, its place in the sorted
    paths and one search's seen set, and, for a file with its own sign, its share."""
    size = _ENTRY + _tuple(len(facts.imports) + len(facts.graph_refs)) + _JOIN_PER_FILE
    if _sign(path, facts, {}) is not None:
        size += _join_share(path)
    return size


def _held_facts(path: str, facts: _Facts) -> int:
    """At least what keeping one Python file's facts holds, in the walk and in the join after
    it: the facts and every name in them, the path and its two dict entries (the facts and the
    canonical key), and what the join will hold for it. No name is taken as shared, so it is
    high where Python shares one."""
    size = _FACTS + _text(path) + 2 * _ENTRY + _held_for_join(path, facts)
    size += _tuple(len(facts.imports))
    for level, parts in facts.imports:
        size += (
            _block(_TUPLE + 2 * _SLOT)
            + _tuple(len(parts))
            + sum(_text(part) for part in parts)
        )
        if level > _SMALL_INT:
            size += _INT
    for names in (facts.env, facts.tools, facts.keys, facts.graph_refs):
        size += _tuple(len(names)) + sum(_text(name) for name in names)
    size += _tuple(len(facts.env_reads))
    for name, kind, line in facts.env_reads:
        size += (
            _tuple(3)
            + _text(name)
            + _text(kind)
            + (_INT if line > _SMALL_INT else 0)
        )
    if facts.key_line > _SMALL_INT:
        size += _INT
    for pairs in (facts.builds, facts.models, facts.clients):
        size += _tuple(len(pairs))
        for name, line in pairs:
            size += (
                _block(_TUPLE + 2 * _SLOT)
                + _text(name)
                + (_INT if line > _SMALL_INT else 0)
            )
    return size


class _CapReached(Exception):
    """A reading reached one of its caps and stops here. It is never one file's problem, so it
    isn't in `_FILE_ERRORS`, and every caller catches it before those and before its own
    `except Exception`."""


class _CappedReader:
    """The one capped reader behind the walk and the description. It counts reads, and the
    bytes read, against its caps, and, with ``held``, what is kept (`charge`); what a cap means
    is the caller's: the walk stops, and the description marks its row partial."""

    def __init__(
        self, *, files: int | None, total_bytes: int, held: int | None = None
    ) -> None:
        self._files = files
        self._total_bytes = total_bytes
        self._held = held
        self.files_read = 0
        self.bytes_read = 0
        self.held = 0

    def charge(self, size: int) -> None:
        """Count ``size`` bytes about to be kept. Past the cap, `_CapReached`, and the caller
        keeps none of it."""
        if self._held is None:
            return
        self.held += size
        if self.held > self._held:
            raise _CapReached()

    def read(self, path: str) -> bytes:
        """The file's bytes, in the order every stop point relies on: the read count is checked
        before reading (`_CapReached`); the system's own error for a file that can't be read
        passes out uncounted; the read is counted; past the bytes cap, `_CapReached`, and the
        file isn't used; and a file over the size one file is read at raises `_Unread`."""
        if self._files is not None and self.files_read >= self._files:
            raise _CapReached()
        data = _read_file(path, _FILE_BYTES + 1)
        self.files_read += 1
        self.bytes_read += len(data)
        if self.bytes_read > self._total_bytes:
            raise _CapReached()
        if len(data) > _FILE_BYTES:
            raise _Unread()
        return data


class _ResultOutOfTime(Exception):
    """The step after the walk (joining files into agents) passed its deadline."""


class _ResultTooBig(Exception):
    """The step after the walk found more candidate-to-candidate imports than it holds."""


# Candidates that reach each other hold one entry each per pair, which grows with the square of
# the candidates. About 17.5 bytes an entry, so this is ~90 MB.
_MAX_EDGES = 5_000_000

# The step after the walk may run this long past the walk's own deadline. It stays well inside
# the helper's margin before the hard stop (600 s), so a slow join ends in the scan's own file.
_RESULT_GRACE = 120.0


_APPLEDOUBLE_MAGIC = b"\x00\x05\x16\x07"

# What reading or parsing one file can raise: that file's problem, never the walk's. Anything
# else is a fault in the kit and reaches the scan's crash path.
_FILE_ERRORS = (
    OSError,
    ValueError,  # UnicodeError and json's decode errors too
    SyntaxError,
    RecursionError,
    tokenize.TokenError,
    _OverBudget,
    _Unread,
)


def fits_path_rule(path: str) -> bool:
    """Whether the platform can carry a non-empty path. The root, ``""``, isn't one."""
    return (
        bool(path)
        and len(path) <= _FOLDER_MAX
        and _FOLDER_FORM.fullmatch(path) is not None
    )


def _good_env_name(name: str) -> bool:
    return len(name) <= _ENV_NAME_MAX and _ENV_NAME.fullmatch(name) is not None


def _is_reserved_env(name: str) -> bool:
    key = name.upper()
    return (
        runner_name_reserved(key)
        or key in _RESERVED_ENV_NAMES
        or key.startswith(_RESERVED_ENV_PREFIXES)
        or agent_value_name_reserved(key)
    )


def _empty_default(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and node.value in ("", None)


def _empty_fallback(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    given = node.args[1:2] or [kw.value for kw in node.keywords if kw.arg == "default"]
    return any(isinstance(value, ast.Constant) and value.value == "" for value in given)


def _keep_read(
    reads: dict[str, tuple[EnvKind, int]], name: str, kind: EnvKind, line: int
) -> None:
    held = reads.get(name)
    if held is None or _KIND_RANK[kind] > _KIND_RANK[held[0]]:
        reads[name] = (kind, line)


def _is_unasked_env(name: str) -> bool:
    return (
        _is_reserved_env(name)
        or name in _OS_ENVIRONMENT
        or name in _CREDENTIAL_FILE_ENVS
    )


def sanitize_required_env_names(raw: object) -> tuple[str, ...]:
    """Keep only valid, non-reserved, non-OS, non-credential-file environment variable names."""
    if not isinstance(raw, (list, tuple)):
        return ()
    cleaned: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        name = item.strip()
        if not _good_env_name(name) or _is_unasked_env(name) or name in cleaned:
            continue
        cleaned.append(name)
        if len(cleaned) >= ENV_NAMES_KEPT:
            break
    return tuple(cleaned)


def _join(*parts: str) -> str:
    return "/".join(part for part in parts if part)


def _under(path: str, folder: str) -> bool:
    return not folder or path.startswith(folder + "/")


def _below(path: str, folder: str) -> str:
    return path[len(folder) + 1 :] if folder else path


def _is_side_path(path: str) -> bool:
    parts = path.split("/")
    return any(_is_side_part(part) for part in parts[:-1]) or _is_side_file(parts[-1])


def _is_test_path(path: str) -> bool:
    parts = path.split("/")
    return any(part.lower() in _TEST_FOLDERS for part in parts[:-1]) or _is_test_file(
        parts[-1]
    )


def _is_never_agent_path(path: str) -> bool:
    """Test files, build/packaging files, and any file under a test, script, eval, notebook,
    benchmark, docs or vendored folder: never runnable agents."""
    parts = path.split("/")
    if any(part.lower() in _NON_AGENT_FOLDERS for part in parts[:-1]):
        return True
    name = parts[-1]
    lowered = name.lower()
    return (
        _is_test_file(name)
        or lowered in _NON_AGENT_FILES
        or ".test." in lowered
        or ".spec." in lowered
    )


def _in_sub_agent_folder(path: str) -> bool:
    return any(part.lower() in _SUB_AGENT_FOLDERS for part in path.split("/")[:-1])


def _is_written_script(path: str) -> bool:
    """A TypeScript or JavaScript file someone wrote, so one an agent may be written in."""
    if _is_never_agent_path(path):
        return False
    parts = path.split("/")
    name = parts[-1]
    return (
        name.endswith(_SCRIPT_SUFFIXES)
        and not any(part in _BUILT_FOLDERS for part in parts[:-1])
        and not name.endswith(_BUILT_ENDINGS)
        and not name.endswith(_CONFIG_ENDINGS)
    )


def _has_link(top: str, folder: str) -> bool:
    """Whether reaching ``folder`` passes through a link, or it isn't a real folder."""
    current = top
    for part in folder.split("/") if folder else ():
        current = os.path.join(current, part)
        if os.path.islink(current):
            return True
    return not os.path.isdir(current)


def _folders_to_enter(directory: str, names: list[str], *, at_top: bool) -> list[str]:
    return [
        name
        for name in names
        if name not in _ALWAYS_SKIPPED
        and not (at_top and name in _TOP_ONLY_SKIPS)
        and not os.path.islink(os.path.join(directory, name))
    ]


def _chain(
    token: tokenize.TokenInfo | None, tokens: Iterator[tokenize.TokenInfo]
) -> tuple[list[str], tokenize.TokenInfo | None]:
    """Reads `n(.n)*` from `token` on; returns its parts and the token after it."""
    parts: list[str] = []
    while token is not None and token.type == tokenize.NAME:
        if len(parts) < _MAX_PARTS:
            parts.append(token.string)
        token = next(tokens, None)
        if token is None or token.string != ".":
            break
        token = next(tokens, None)
    return parts, token


def _string_value(text: str) -> str | None:
    """The value of one plain string literal; None for an f-string, bytes, or anything
    too long to be a setting's name."""
    if len(text) > _ENV_NAME_MAX + 8:
        return None
    body = text.lstrip("rRuUbBfFtT")
    if text[: len(text) - len(body)].lower() not in _STRING_PREFIXES:
        return None
    try:
        value = ast.literal_eval(text)
    except (ValueError, SyntaxError):
        return None
    return value if isinstance(value, str) else None


def _fstring_delegates(text: str, work: _Work) -> bool:
    body = text.lstrip("rRbBuUfF")
    if "f" not in text[: len(text) - len(body)].lower() or "{" not in body:
        return False
    work.charge(len(text))
    try:
        fields = [
            ast.unparse(node.value)
            for node in ast.walk(ast.parse(text, mode="eval"))
            if isinstance(node, ast.FormattedValue)
        ]
    except (SyntaxError, ValueError, RecursionError):
        return False
    for field in fields:
        reader = _OwnReader(work)
        reader.read(_visible_tokens(field.encode(), work, fstrings=True))
        if reader.delegates:
            return True
    return False


class _OwnReader:
    """The scan's pass over one file's tokens, for what the framework reader drops."""

    def __init__(self, work: _Work) -> None:
        self._work = work
        self.imports: dict[tuple[int, tuple[str, ...]], None] = {}
        self.provider = False
        self.clients: dict[str, int] = {}
        self.env: dict[str, tuple[EnvKind, int]] = {}
        self.tools: set[str] = set()
        self.keys: set[str] = set()
        self._depth = 0
        self._indent = 0
        # The client calls still open, innermost last: the depth inside each one's brackets and
        # the keys it reads for itself, unless the depths in `_keyed` passed a key argument.
        self._calls: list[tuple[int, tuple[str, ...]]] = []
        self._keyed: set[int] = set()
        self._client_keys: tuple[str, ...] | None = None
        # The depth inside a tool list being read, or 0.
        self._tool_list = 0
        self._decorated = False
        self.graph_refs: dict[str, None] = {}
        self.delegates = False
        self._signatures: list[tuple[int, int, bool]] = []
        self._named_call: str | None = None
        self._named_calls: list[tuple[int, str]] = []

    def read(self, tokens: Iterator[tokenize.TokenInfo]) -> None:
        prev = ""
        at_start = True
        token = next(tokens, None)
        while token is not None:
            text = token.string
            if token.type == tokenize.NAME and prev != ".":
                if text == "import":
                    token, prev, at_start = self._plain_import(tokens), "", False
                    continue
                if text == "from":
                    token, prev, at_start = self._from_import(tokens), "", False
                    continue
                if prev not in ("def", "class"):
                    if text in ("def", "lambda"):
                        self._signatures.append(
                            (self._depth, self._depth + (text == "def"), False)
                        )
                    line = token.start[0]
                    listed = self._tool_list == self._depth != 0 and prev in (
                        "[",
                        "(",
                        ",",
                    )
                    parts, token = _chain(token, tokens)
                    token = self._call(
                        parts, token, tokens, line, at_start=at_start, listed=listed
                    )
                    prev, at_start = parts[-1], False
                    continue
                if self._decorated:
                    self._tool(text)
                    self._decorated = False
            if (
                token.type == tokenize.STRING
                and not self.delegates
                and not self._in_signature()
                and _fstring_delegates(text, self._work)
            ):
                self.delegates = True
            if token.type == tokenize.STRING and _string_value(text) == "graph_id":
                nxt = next(tokens, None)
                while nxt is not None and nxt.type == tokenize.NL:
                    nxt = next(tokens, None)
                if nxt is not None and nxt.string == ":":
                    val = next(tokens, None)
                    while val is not None and val.type == tokenize.NL:
                        val = next(tokens, None)
                    if val is not None and val.type == tokenize.STRING:
                        ref = _string_value(val.string)
                        if ref and len(self.graph_refs) < _NAMES_PER_FILE:
                            self.graph_refs[ref] = None
                    token, prev, at_start = next(tokens, None), "", False
                    continue
                token, prev, at_start = nxt, ":", False
                continue
            if text == "@" and at_start:
                parts, token = _chain(next(tokens, None), tokens)
                if parts and parts[-1] in _TOOL_DECORATORS:
                    self._decorated = True
                prev, at_start = (parts[-1] if parts else "@"), False
                continue
            if token.type == tokenize.NEWLINE:
                self._end_line()
                prev, at_start = "", True
            elif token.type == tokenize.INDENT:
                self._indent += 1
            elif token.type == tokenize.DEDENT:
                self._indent = max(self._indent - 1, 0)
            else:
                if (
                    text == "**"
                    and prev in ("(", ",")
                    and self._calls
                    and self._calls[-1][0] == self._depth
                ):
                    self._keyed.add(self._depth)
                self._signature_mark(text)
                self._bracket(text)
                prev, at_start = text, text == ";"
            token = next(tokens, None)

    def _tool(self, name: str) -> None:
        if len(self.tools) < _NAMES_PER_FILE:
            self.tools.add(name)

    def _in_signature(self) -> bool:
        return bool(self._signatures) and not self._signatures[-1][2]

    def _signature_mark(self, text: str) -> None:
        if not self._signatures:
            return
        start, params, default = self._signatures[-1]
        if text == ":" and start == self._depth:
            self._signatures.pop()
        elif params == self._depth and (
            (text == "=" and not default) or (text in (",", *_CLOSERS) and default)
        ):
            self._signatures[-1] = (start, params, not default)

    def _bracket(self, text: str) -> None:
        if text in _OPENERS:
            self._depth += 1
            if self._client_keys is not None and text == "(":
                self._calls.append((self._depth, self._client_keys))
            self._client_keys = None
            if self._named_call is not None and text == "(":
                self._named_calls.append((self._depth, self._named_call))
            self._named_call = None
        elif text in _CLOSERS:
            if self._calls and self._calls[-1][0] == self._depth:
                self._close_call()
            if self._named_calls and self._named_calls[-1][0] == self._depth:
                self._named_calls.pop()
            if self._tool_list == self._depth:
                self._tool_list = 0
            self._depth = max(self._depth - 1, 0)

    def _close_call(self) -> None:
        depth, keys = self._calls.pop()
        if depth in self._keyed:
            self._keyed.discard(depth)
        else:
            self.keys.update(keys)

    def _end_line(self) -> None:
        # Brackets never stay open past a statement's end; a call left open is read as
        # passing no key.
        while self._calls:
            self._close_call()
        self._keyed.clear()
        self._client_keys = self._named_call = None
        self._signatures.clear()
        self._named_calls.clear()
        self._depth = self._tool_list = 0

    def _delegation(self, parts: list[str], following: str) -> bool:
        if self._in_signature():
            return False
        if following == "(" and parts[-1] in _DELEGATION_CALLS:
            return True
        if following == "=" and self._depth and len(parts) == 1:
            return parts[0] in _DELEGATION_ARGUMENTS or (
                self._named_calls[-1:] == [(self._depth, parts[0])]
            )
        return parts[-1].startswith(_TRANSFER_PREFIX) and following in ("(", ",", "]", ")")

    def _call(
        self,
        parts: list[str],
        token: tokenize.TokenInfo | None,
        tokens: Iterator[tokenize.TokenInfo],
        line: int,
        *,
        at_start: bool,
        listed: bool,
    ) -> tokenize.TokenInfo | None:
        following = token.string if token is not None else ""
        if not self.delegates and self._delegation(parts, following):
            self.delegates = True
        if following == "=":
            self._signature_mark(following)
        if (
            listed
            and len(parts) == 1
            and following in (",", "]", ")")
            and not keyword.iskeyword(parts[0])
        ):
            self._tool(parts[0])
        if following == "(":
            self._named_call = _DELEGATION_CALL_ARGUMENTS.get(parts[-1])
            client = _CLIENTS.get(tuple(parts[-2:])) or _CLIENTS.get(tuple(parts[-1:]))
            if client is not None:
                sdk, self._client_keys = client
                if len(self.clients) < _NAMES_PER_FILE:
                    self.clients.setdefault(sdk, line)
            else:
                self._client_keys = _MODEL_KEYS.get(
                    tuple(parts[-2:])
                ) or _MODEL_KEYS.get(tuple(parts[-1:]))
            if parts in _SETTING_CALLS:
                # `_setting` takes the bracket, so it is counted here.
                self._depth += 1
                return self._setting(tokens, (",", ")"))
        elif following == "[" and parts == ["os", "environ"]:
            self._depth += 1
            return self._setting(tokens, ("]",))
        elif following == "=" and parts == ["graph_id"]:
            val = next(tokens, None)
            while val is not None and val.type == tokenize.NL:
                val = next(tokens, None)
            if val is not None and val.type == tokenize.STRING:
                ref = _string_value(val.string)
                if ref and len(self.graph_refs) < _NAMES_PER_FILE:
                    self.graph_refs[ref] = None
            return val
        elif following == "=" and parts in _KEY_ARGUMENTS:
            if self._calls and self._calls[-1][0] == self._depth:
                value = next(tokens, None)
                while value is not None and value.type == tokenize.NL:
                    value = next(tokens, None)
                if parts == ["api_key"]:
                    if value is None or value.string not in ("None", '""', "''"):
                        self._keyed.add(self._depth)
                elif value is not None and value.string not in (
                    "False",
                    "None",
                    "0",
                    '""',
                    "''",
                ):
                    self._keyed.add(self._depth)
                return value
        elif (
            following == "="
            and parts in _TOOL_LISTS
            and (
                (self._depth and parts == ["tools"])
                or (at_start and not self._depth and not self._indent)
            )
        ):
            opener = next(tokens, None)
            if opener is not None and opener.string in ("[", "("):
                self._tool_list = self._depth + 1
            return opener
        return token

    def _setting(
        self, tokens: Iterator[tokenize.TokenInfo], closers: tuple[str, ...]
    ) -> tokenize.TokenInfo | None:
        # Called just past the bracket. Only a lone literal is a name: what follows a
        # comma is a default, which may be a real value, so it is never looked at.
        literal = next(tokens, None)
        if literal is None or literal.type != tokenize.STRING:
            return literal
        after = next(tokens, None)
        if after is not None and after.string in closers:
            name = _string_value(literal.string)
            if (
                name is not None
                and _good_env_name(name)
                and name not in _OS_ENVIRONMENT
                and not _is_reserved_env(name)
                and (name in self.env or len(self.env) < _NAMES_PER_FILE)
            ):
                kind: EnvKind = "optional" if after.string == "," else "unclear"
                _keep_read(self.env, name, kind, literal.start[0])
        return after

    def _plain_import(
        self, tokens: Iterator[tokenize.TokenInfo]
    ) -> tokenize.TokenInfo | None:
        while True:
            parts, token = _chain(next(tokens, None), tokens)
            if parts:
                self._import(0, parts)
            if token is not None and token.string == "as":
                next(tokens, None)
                token = next(tokens, None)
            if token is None or token.string != ",":
                return token

    def _from_import(
        self, tokens: Iterator[tokenize.TokenInfo]
    ) -> tokenize.TokenInfo | None:
        level = 0
        token = next(tokens, None)
        while token is not None and token.string in (".", "..."):
            level += len(token.string)
            token = next(tokens, None)
        module: list[str] = []
        # `import` is a NAME token too, and `from . import x` has no module before it.
        if token is not None and token.string != "import":
            module, token = _chain(token, tokens)
        # `yield from` and `raise ... from` have no `import` after them.
        if token is None or token.string != "import" or not (module or level):
            return token
        token = next(tokens, None)
        if token is not None and token.string == "(":
            token = next(tokens, None)
        while token is not None:
            if token.string == "*":
                token = next(tokens, None)
            elif token.type == tokenize.NAME:
                # The name may be a module of its own, or something the module defines.
                self._import(level, [*module, token.string])
                token = next(tokens, None)
                if token is not None and token.string == "as":
                    next(tokens, None)
                    token = next(tokens, None)
            else:
                break
            if token is None or token.string != ",":
                break
            token = next(tokens, None)
        self._import(level, module)
        return token

    def _import(self, level: int, parts: list[str]) -> None:
        key = (level, tuple(parts[:_MAX_PARTS]))
        if level == 0 and any(
            key[1][: len(module)] == module for module in _PROVIDER_MODULES
        ):
            self.provider = True
        if (
            len(self.imports) < _NAMES_PER_FILE
            and sum(len(part) + 1 for part in key[1]) <= _MODULE_PATH_MAX
        ):
            self.imports[key] = None


def _attr_chain(node: ast.AST) -> tuple[str, ...]:
    """Dotted attribute names of ``node`` (e.g. ``client.chat.completions.create``)."""
    parts: list[str] = []
    current: ast.AST | None = node
    while isinstance(current, ast.Attribute) and len(parts) < _MAX_PARTS:
        parts.append(current.attr)
        current = current.value
    if isinstance(current, ast.Name):
        parts.append(current.id)
    parts.reverse()
    return tuple(parts)


def _is_chat_call(
    node: ast.Call, *, has_provider: bool, has_models: bool
) -> bool:
    chain = _attr_chain(node.func)
    if not chain:
        return False
    for suffix in _CHAT_API_CHAINS:
        if len(chain) >= len(suffix) and chain[-len(suffix) :] == suffix:
            return True
    last = chain[-1]
    if last in ("completion", "acompletion"):
        return _has_nonempty_kwarg(node, frozenset({"messages"}))
    if last in _CHAT_API_METHODS:
        return True
    if has_provider and isinstance(node.func, ast.Attribute) and node.func.attr == "chat":
        return True
    if has_models and isinstance(node.func, ast.Attribute) and node.func.attr in _MODEL_INVOKE_METHODS:
        return True
    return False


def _is_non_agent_call(node: ast.Call) -> bool:
    chain = _attr_chain(node.func)
    if not chain:
        return False
    for suffix in _NON_AGENT_API_CHAINS:
        if len(chain) >= len(suffix) and chain[-len(suffix) :] == suffix:
            return True
    return chain[-1] in _NON_AGENT_API_METHODS


def _has_nonempty_kwarg(node: ast.Call, names: frozenset[str]) -> bool:
    for kw in node.keywords:
        if kw.arg not in names:
            continue
        val = kw.value
        if isinstance(val, ast.Constant) and val.value in (None, False, ""):
            continue
        if isinstance(val, (ast.List, ast.Tuple, ast.Set, ast.Dict)) and not (
            val.keys if isinstance(val, ast.Dict) else val.elts
        ):
            continue
        return True
    return False


def _is_range_loop(node: ast.For) -> bool:
    return (
        isinstance(node.iter, ast.Call)
        and isinstance(node.iter.func, ast.Name)
        and node.iter.func.id == "range"
    )


def _dict_has_role(node: ast.Dict, roles: frozenset[str]) -> bool:
    for key, value in zip(node.keys, node.values):
        if (
            isinstance(key, ast.Constant)
            and key.value == "role"
            and isinstance(value, ast.Constant)
            and isinstance(value.value, str)
            and value.value.lower() in roles
        ):
            return True
    return False


def _inspect_python_ast(
    data: bytes, *, has_provider: bool, has_models: bool, has_tools: bool
) -> _AstSignals:
    """Bounded AST pass distinguishing runnable agents from one-shot / utility scripts."""
    if len(data) > _MAX_AST_BYTES:
        return _NO_AST
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = ast.parse(data)
    except (SyntaxError, ValueError, RecursionError):
        return _NO_AST

    has_chat_call = False
    has_non_agent_api = False
    has_agent_loop = False
    has_tools_or_mcp = has_tools
    has_tool_dispatch = False
    has_server_import = False
    has_server_signal = False
    has_interactive_input = False
    has_system_prompt = False
    has_cli_signal = False
    has_top_level_client = False
    has_nested_client = False
    client_names = {parts[-1] for parts in _CLIENTS} | {parts[-1] for parts in _MODEL_KEYS}

    def walk(
        node: ast.AST,
        *,
        in_while: bool = False,
        in_range_for: bool = False,
        fn_name: str = "",
        fn_has_chat: list[bool] | None = None,
        loop_flags: list[bool] | None = None,
    ) -> None:
        nonlocal has_chat_call, has_non_agent_api, has_agent_loop
        nonlocal has_tools_or_mcp, has_tool_dispatch
        nonlocal has_server_import, has_server_signal, has_interactive_input
        nonlocal has_system_prompt, has_cli_signal
        nonlocal has_top_level_client, has_nested_client

        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".", 1)[0]
                if top in _MCP_MODULES:
                    has_tools_or_mcp = True
                if top in _SERVER_MODULES:
                    has_server_import = True
                if top in _CLI_MODULES:
                    has_cli_signal = True
            return
        if isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                top = node.module.split(".", 1)[0]
                if top in _MCP_MODULES:
                    has_tools_or_mcp = True
                if top in _SERVER_MODULES:
                    has_server_import = True
                if top in _CLI_MODULES:
                    has_cli_signal = True
            return

        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                chain = _attr_chain(dec.func if isinstance(dec, ast.Call) else dec)
                if chain and chain[-1] in _SERVER_SIGNALS:
                    has_server_signal = True
            local_chat = [False]
            for child in ast.iter_child_nodes(node):
                if child in node.decorator_list:
                    continue
                walk(
                    child,
                    in_while=False,
                    in_range_for=False,
                    fn_name=node.name,
                    fn_has_chat=local_chat,
                    loop_flags=None,
                )
            return

        if isinstance(node, ast.While):
            # [saw_chat, saw_dispatch, saw_break_or_return, saw_input]
            flags = [False, False, False, False]
            for child in ast.iter_child_nodes(node):
                walk(
                    child,
                    in_while=True,
                    in_range_for=in_range_for,
                    fn_name=fn_name,
                    fn_has_chat=fn_has_chat,
                    loop_flags=flags,
                )
            if flags[0] or flags[1]:
                has_agent_loop = True
            if flags[0] and flags[3]:
                has_interactive_input = True
            if loop_flags is not None:
                for i in range(4):
                    loop_flags[i] = loop_flags[i] or flags[i]
            return

        if isinstance(node, ast.For):
            is_range = _is_range_loop(node)
            flags = [False, False, False, False] if is_range else loop_flags
            for child in ast.iter_child_nodes(node):
                walk(
                    child,
                    in_while=in_while,
                    in_range_for=in_range_for or is_range,
                    fn_name=fn_name,
                    fn_has_chat=fn_has_chat,
                    loop_flags=flags,
                )
            if is_range and flags is not None and flags[0] and (flags[1] or flags[2]):
                has_agent_loop = True
            if is_range and flags is not None and loop_flags is not None:
                for i in range(4):
                    loop_flags[i] = loop_flags[i] or flags[i]
            return

        if isinstance(node, (ast.Break, ast.Return)):
            if loop_flags is not None:
                loop_flags[2] = True
        elif isinstance(node, ast.Attribute):
            if node.attr in _TOOL_DISPATCH_ATTRS:
                has_tool_dispatch = True
                if loop_flags is not None:
                    loop_flags[1] = True
            elif (
                node.attr == "argv"
                and isinstance(node.value, ast.Name)
                and node.value.id == "sys"
            ):
                has_cli_signal = True
        elif isinstance(node, ast.Dict):
            if _dict_has_role(node, frozenset({"system", "developer"})):
                has_system_prompt = True
            if _dict_has_role(node, frozenset({"tool", "function"})):
                has_tool_dispatch = True
                if loop_flags is not None:
                    loop_flags[1] = True
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value in _TOOL_DISPATCH_STRINGS:
                has_tool_dispatch = True
                if loop_flags is not None:
                    loop_flags[1] = True
        elif isinstance(node, ast.Call):
            chain = _attr_chain(node.func)
            last = chain[-1] if chain else ""
            if last in client_names:
                if fn_name:
                    has_nested_client = True
                else:
                    has_top_level_client = True
            if _is_chat_call(node, has_provider=has_provider, has_models=has_models):
                has_chat_call = True
                if fn_has_chat is not None:
                    fn_has_chat[0] = True
                if loop_flags is not None:
                    loop_flags[0] = True
            elif _is_non_agent_call(node):
                has_non_agent_api = True
            if last in _MCP_CALLS or last == "bind_tools":
                has_tools_or_mcp = True
            if _has_nonempty_kwarg(
                node, frozenset({"tools", "functions", "tool_choice", "function_call"})
            ):
                has_tools_or_mcp = True
            if _has_nonempty_kwarg(node, _SYSTEM_PROMPT_KEYWORDS) or last == "SystemMessage":
                has_system_prompt = True
            if last == "ToolMessage" or last == "call_tool":
                has_tool_dispatch = True
                if loop_flags is not None:
                    loop_flags[1] = True
            if last in _SERVER_SIGNALS:
                has_server_signal = True
            if last == "input" and len(chain) == 1 and loop_flags is not None:
                loop_flags[3] = True
            if (
                fn_name
                and last == fn_name
                and fn_has_chat is not None
                and fn_has_chat[0]
            ):
                has_agent_loop = True

        for child in ast.iter_child_nodes(node):
            walk(
                child,
                in_while=in_while,
                in_range_for=in_range_for,
                fn_name=fn_name,
                fn_has_chat=fn_has_chat,
                loop_flags=loop_flags,
            )

    try:
        walk(tree)
    except RecursionError:
        return _NO_AST
    has_server_or_chat_ui = (has_server_import and has_server_signal) or has_interactive_input
    is_cli_script = (
        has_cli_signal
        and not has_server_or_chat_ui
        and not (has_agent_loop and has_tools_or_mcp)
    )
    only_factory_client = (
        has_nested_client
        and not has_top_level_client
        and not has_chat_call
        and not has_tools_or_mcp
        and not has_agent_loop
        and not has_tool_dispatch
        and not has_server_or_chat_ui
    )
    return _AstSignals(
        has_chat_call=has_chat_call,
        has_non_agent_api=has_non_agent_api,
        has_agent_loop=has_agent_loop,
        has_tools_or_mcp=has_tools_or_mcp,
        has_tool_dispatch=has_tool_dispatch,
        has_server_or_chat_ui=has_server_or_chat_ui,
        has_system_prompt=has_system_prompt,
        is_cli_script=is_cli_script,
        only_factory_client=only_factory_client,
    )


_TRIES = (ast.Try, getattr(ast, "TryStar", ast.Try))
_BRANCHES = (ast.ExceptHandler, ast.For, ast.AsyncFor, ast.comprehension, ast.match_case)


def _dotted(node: ast.AST) -> str:
    parts: list[str] = []
    while isinstance(node, ast.Attribute) and len(parts) < _MAX_PARTS:
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return ""
    parts.append(node.id)
    return ".".join(reversed(parts))


def _leaves(statement: ast.AST) -> bool:
    return any(
        isinstance(part, (ast.Return, ast.Break, ast.Continue))
        for part in ast.walk(statement)
    )


def _tests_name(statement: ast.AST, name: str) -> bool:
    for part in ast.walk(statement):
        tested: list[ast.AST] = []
        if isinstance(part, (ast.If, ast.IfExp, ast.While)):
            tested = [part.test]
        elif isinstance(part, ast.BoolOp):
            tested = part.values[:-1]
        if any(
            isinstance(found, ast.Name) and found.id == name
            for test in tested
            for found in ast.walk(test)
        ):
            return True
    return False


def _is_field(node: ast.AST | None) -> bool:
    return isinstance(node, ast.Call) and _call_name(node) == "Field"


def _is_class_var(annotation: ast.AST) -> bool:
    head = annotation.value if isinstance(annotation, ast.Subscript) else annotation
    return (isinstance(head, ast.Name) and head.id == "ClassVar") or (
        isinstance(head, ast.Attribute) and head.attr == "ClassVar"
    )


def _annotated_field(annotation: ast.AST) -> ast.AST | None:
    if not isinstance(annotation, ast.Subscript):
        return None
    head = annotation.value
    if not (
        (isinstance(head, ast.Name) and head.id == "Annotated")
        or (isinstance(head, ast.Attribute) and head.attr == "Annotated")
    ):
        return None
    parts = annotation.slice.elts if isinstance(annotation.slice, ast.Tuple) else []
    return next((part for part in parts[1:] if _is_field(part)), None)


def _call_name(node: ast.Call) -> str:
    if isinstance(node.func, ast.Name):
        return node.func.id
    return node.func.attr if isinstance(node.func, ast.Attribute) else ""


def _literal(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _stops(body: list[ast.stmt]) -> bool:
    return any(
        isinstance(statement, ast.Raise)
        or (
            isinstance(statement, ast.Expr)
            and isinstance(statement.value, ast.Call)
            and _dotted(statement.value.func) in _EXIT_CALLS
        )
        for statement in body
    )


def _present_test(test: ast.AST, variable: str) -> bool:
    return (isinstance(test, ast.Name) and test.id == variable) or (
        isinstance(test, ast.Compare)
        and isinstance(test.left, ast.Name)
        and test.left.id == variable
        and _present_compare(test)
    )


def _present_compare(test: ast.Compare) -> bool:
    return (
        len(test.ops) == 1
        and isinstance(test.ops[0], (ast.IsNot, ast.NotEq))
        and isinstance(test.comparators[0], ast.Constant)
        and test.comparators[0].value in (None, "")
    )


def _missing_test(test: ast.AST, variable: str) -> bool:
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        return isinstance(test.operand, ast.Name) and test.operand.id == variable
    return (
        isinstance(test, ast.Compare)
        and isinstance(test.left, ast.Name)
        and test.left.id == variable
        and len(test.ops) == 1
        and isinstance(test.ops[0], (ast.Is, ast.Eq))
        and isinstance(test.comparators[0], ast.Constant)
        and test.comparators[0].value in (None, "")
    )


def _catches_missing(handler: ast.ExceptHandler) -> bool:
    if handler.type is None:
        return True
    caught = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return any(_dotted(error) in _MISSING_ERRORS for error in caught)


class _EnvReads:
    """The setting names one parsed Python file reads, through `os.environ`, `os.getenv` or a
    name bound to the environment, each with its read kind and the line that decides it. A
    direct `os.environ` or `os.getenv` read counts only for a name the token pass took, so
    both passes agree on which literals are names."""

    def __init__(self, tree: ast.Module, taken: Iterable[str], work: _Work) -> None:
        names = frozenset(taken)
        self.work = work
        self.parents: dict[ast.AST, ast.AST] = {}
        self.blocks: dict[ast.AST, tuple[list[ast.AST], int]] = {}
        self.from_os: dict[str, str] = {}
        self.bindings: dict[tuple[ast.AST, str], bool] = {}
        self.first_return: dict[ast.AST, int] = {}
        self.literals: dict[ast.AST, frozenset[str]] = {}
        self.first_mention: dict[ast.AST, dict[str, int]] = {}
        self.found: dict[str, tuple[EnvKind, int]] = {}
        self.settings_prefixes: dict[str, str | None] = {}
        self.local_classes: set[str] = set()
        for node in ast.walk(tree):
            work.charge(1)
            for _, value in ast.iter_fields(node):
                if isinstance(value, ast.AST):
                    self.parents[value] = node
                elif isinstance(value, list):
                    for at, child in enumerate(value):
                        if isinstance(child, ast.AST):
                            self.parents[child] = node
                            self.blocks[child] = (value, at)
            if isinstance(node, ast.ImportFrom) and node.module == "os" and not node.level:
                for alias in node.names:
                    if alias.name in ("environ", "getenv"):
                        self.from_os[alias.asname or alias.name] = alias.name
            if isinstance(node, ast.ClassDef):
                self.local_classes.add(node.name)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                self._bind_parameters(node)
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    self._bind(target, node.value)
            elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
                self._bind(node.target, node.value)
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                self._collect_base_settings(node)
            read = self._read(node)
            if read is None:
                continue
            name, subscript, default, direct = read
            held = self.found.get(name)
            if (
                (direct and name not in names)
                or (held is not None and held[0] == "required")
                or not _good_env_name(name)
                or name in _OS_ENVIRONMENT
                or _is_reserved_env(name)
                or (held is None and len(self.found) >= _NAMES_PER_FILE)
            ):
                continue
            kind = self._kind(node, name, subscript=subscript, default=default)
            _keep_read(self.found, name, kind, getattr(node, "lineno", 0))

    def _collect_base_settings(self, cls: ast.ClassDef) -> None:
        """Extract env variable reads declared on pydantic_settings.BaseSettings subclasses."""
        base_names = []
        for base in cls.bases:
            if isinstance(base, ast.Name):
                base_names.append(base.id)
            elif isinstance(base, ast.Attribute):
                base_names.append(base.attr)
        parent = next((b for b in base_names if b in self.settings_prefixes), None)
        if parent is None and not (
            "BaseSettings" in base_names
            or (
                "Settings" in cls.name
                and any(
                    b.endswith("Settings") and b not in self.local_classes
                    for b in base_names
                )
            )
        ):
            return
        env_prefix = "" if parent is None else self.settings_prefixes[parent]
        for stmt in cls.body:
            config: ast.AST | None = None
            if (
                isinstance(stmt, ast.Assign)
                and any(
                    isinstance(target, ast.Name) and target.id == "model_config"
                    for target in stmt.targets
                )
            ) or (
                isinstance(stmt, ast.AnnAssign)
                and isinstance(stmt.target, ast.Name)
                and stmt.target.id == "model_config"
            ):
                config = stmt.value
            elif isinstance(stmt, ast.ClassDef) and stmt.name == "Config":
                for cstmt in stmt.body:
                    if isinstance(cstmt, ast.Assign):
                        for target in cstmt.targets:
                            if (
                                isinstance(target, ast.Name)
                                and target.id == "env_prefix"
                            ):
                                env_prefix = _literal(cstmt.value)
            if config is not None:
                given, found = self._extract_env_prefix(config)
                if given:
                    env_prefix = found
        self.settings_prefixes.setdefault(cls.name, env_prefix)
        for stmt in cls.body:
            if not isinstance(stmt, ast.AnnAssign) or not isinstance(
                stmt.target, ast.Name
            ):
                continue
            field_name = stmt.target.id
            if (
                field_name.startswith("_")
                or field_name == "model_config"
                or _is_class_var(stmt.annotation)
            ):
                continue
            field = stmt.value
            described = field if _is_field(field) else _annotated_field(stmt.annotation)
            skip, alias_name = self._field_alias(described)
            if skip or (alias_name is None and env_prefix is None):
                continue
            env_name = (alias_name or (env_prefix or "") + field_name).upper()
            if (
                not _good_env_name(env_name)
                or env_name in _OS_ENVIRONMENT
                or _is_reserved_env(env_name)
            ):
                continue
            held = self.found.get(env_name)
            if held is None and len(self.found) >= _NAMES_PER_FILE:
                continue
            is_optional_ann = self._annotation_allows_none(stmt.annotation)
            required_field = (
                self._field_is_required(field if field is not None else described)
                and not is_optional_ann
            )
            kind: EnvKind = "required" if required_field else "optional"
            _keep_read(self.found, env_name, kind, getattr(stmt, "lineno", 0))

    @staticmethod
    def _extract_env_prefix(node: ast.AST) -> tuple[bool, str | None]:
        if isinstance(node, ast.Call):
            for kw in node.keywords:
                if kw.arg == "env_prefix":
                    return True, _literal(kw.value)
        elif isinstance(node, ast.Dict):
            for k, v in zip(node.keys, node.values):
                if k is not None and _literal(k) == "env_prefix":
                    return True, _literal(v)
        return False, None

    @staticmethod
    def _field_alias(value: ast.AST | None) -> tuple[bool, str | None]:
        if not isinstance(value, ast.Call) or not _is_field(value):
            return False, None
        named = {
            kw.arg: kw.value
            for kw in value.keywords
            if kw.arg in ("env", "validation_alias", "alias")
        }
        alias = next(
            (
                named[arg]
                for arg in ("env", "validation_alias", "alias")
                if arg in named
            ),
            None,
        )
        if alias is None:
            return False, None
        if isinstance(alias, (ast.List, ast.Tuple, ast.Set)) or (
            isinstance(alias, ast.Call) and _call_name(alias) == "AliasChoices"
        ):
            return True, None
        return False, _literal(alias)

    @staticmethod
    def _annotation_allows_none(ann: ast.AST) -> bool:
        for part in ast.walk(ann):
            if isinstance(part, ast.Constant) and part.value is None:
                return True
            if isinstance(part, ast.Name) and part.id in ("Optional", "None"):
                return True
        return False

    @staticmethod
    def _field_is_required(value: ast.AST | None) -> bool:
        if value is None:
            return True
        if isinstance(value, ast.Constant) and value.value is Ellipsis:
            return True
        if isinstance(value, ast.Call) and _is_field(value):
            if value.args:
                return (
                    isinstance(value.args[0], ast.Constant)
                    and value.args[0].value is Ellipsis
                )
            for kw in value.keywords:
                if kw.arg in ("default", "default_factory"):
                    return (
                        kw.arg == "default"
                        and isinstance(kw.value, ast.Constant)
                        and kw.value.value is Ellipsis
                    )
            return True
        return False

    def _scope(self, node: ast.AST) -> ast.AST | None:
        current = self.parents.get(node)
        while current is not None and not isinstance(current, _SCOPES):
            current = self.parents.get(current)
        return current

    def _bind(self, target: ast.AST, value: ast.AST) -> None:
        if isinstance(target, ast.Name):
            key = (self._scope(target), target.id)
            self.bindings[key] = self.bindings.get(key, False) or self._environ(value)

    def _bind_parameters(
        self, function: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda
    ) -> None:
        args = function.args
        positional = [*args.posonlyargs, *args.args]
        defaults: list[ast.expr | None] = [None] * (len(positional) - len(args.defaults))
        defaults += args.defaults
        for arg, default in [*zip(positional, defaults), *zip(args.kwonlyargs, args.kw_defaults)]:
            key = (function, arg.arg)
            self.bindings[key] = self.bindings.get(key, False) or (
                default is not None and self._environ(default)
            )
        for extra in (args.vararg, args.kwarg):
            if extra is not None:
                self.bindings.setdefault((function, extra.arg), False)

    def _environ(self, node: ast.AST) -> bool:
        if isinstance(node, ast.Attribute):
            return _dotted(node) == "os.environ"
        if isinstance(node, ast.Name):
            return self.from_os.get(node.id) == "environ"
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name) and func.id == "dict":
                return len(node.args) == 1 and not node.keywords and self._environ(node.args[0])
            if isinstance(func, ast.Attribute) and func.attr == "copy":
                return not node.args and not node.keywords and self._environ(func.value)
            return False
        if isinstance(node, ast.IfExp):
            return self._environ(node.body) or self._environ(node.orelse)
        if isinstance(node, ast.BoolOp):
            return any(self._environ(value) for value in node.values)
        if isinstance(node, ast.Dict):
            return any(
                key is None and self._environ(value)
                for key, value in zip(node.keys, node.values)
            )
        return False

    def _aliased(self, node: ast.AST) -> bool:
        if self._environ(node):
            return True
        if not isinstance(node, ast.Name):
            return False
        scope = self._scope(node)
        while scope is not None:
            bound = self.bindings.get((scope, node.id))
            if bound is not None:
                return bound
            scope = self._scope(scope)
        return False

    def _read(self, node: ast.AST) -> tuple[str, bool, bool, bool] | None:
        if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load):
            name = _literal(node.slice)
            if name is not None and self._aliased(node.value):
                return name, True, False, _dotted(node.value) == "os.environ"
            return None
        if not isinstance(node, ast.Call) or not node.args:
            return None
        name = _literal(node.args[0])
        if name is None:
            return None
        func = node.func
        getenv = _dotted(func) == "os.getenv" or (
            isinstance(func, ast.Name) and self.from_os.get(func.id) == "getenv"
        )
        if getenv or (
            isinstance(func, ast.Attribute)
            and func.attr in ("get", "pop")
            and self._aliased(func.value)
        ):
            given = node.args[1:2] or [kw.value for kw in node.keywords if kw.arg == "default"]
            default = any(not _empty_default(value) for value in given)
            direct = _dotted(func) == "os.getenv" or (
                isinstance(func, ast.Attribute) and _dotted(func.value) == "os.environ"
            )
            is_pop_required = (
                isinstance(func, ast.Attribute) and func.attr == "pop" and not given
            )
            return name, is_pop_required, default, direct
        return None

    def _kind(self, node: ast.AST, name: str, *, subscript: bool, default: bool) -> EnvKind:
        if subscript:
            state = self._condition(node, name)
            if state == "guarded":
                return "optional"
            return "unclear" if state == "conditional" else "required"
        if default:
            return "optional"
        parent = self.parents.get(node)
        if (
            isinstance(parent, ast.BoolOp)
            and isinstance(parent.op, ast.Or)
            and parent.values[-1] is not node
        ):
            return "optional"
        if self._missing_check(node, parent):
            check, holder = parent, self.parents.get(parent)
            while isinstance(holder, ast.BoolOp) and isinstance(holder.op, ast.Or):
                check, holder = holder, self.parents.get(holder)
            if isinstance(holder, ast.If) and holder.test is check and _stops(holder.body):
                return self._when_reached(holder)
        top, above = node, parent
        while (isinstance(above, ast.BoolOp) and isinstance(above.op, ast.And)) or (
            isinstance(above, ast.Compare)
            and above.left is top
            and _present_compare(above)
        ):
            top, above = above, self.parents.get(above)
        if isinstance(above, ast.Assert) and above.test is top:
            return self._when_reached(above)
        top, above = node, parent
        while isinstance(above, (ast.BoolOp, ast.UnaryOp, ast.Compare)):
            top, above = above, self.parents.get(above)
        if isinstance(parent, ast.Compare) or (
            isinstance(above, (ast.If, ast.IfExp, ast.While)) and above.test is top
        ):
            return "optional"
        if isinstance(above, ast.comprehension) and any(test is top for test in above.ifs):
            return "optional"
        if isinstance(parent, ast.keyword) and parent.arg in _SECRET_ARGUMENTS:
            return self._when_reached(parent)
        if isinstance(parent, (ast.Assign, ast.AnnAssign)) and parent.value is node:
            checked = self._checked_next(parent)
            if checked == "passed" and _empty_fallback(node):
                return "optional"
            if checked:
                return self._when_reached(parent)
        return "unclear"

    @staticmethod
    def _missing_check(node: ast.AST, parent: ast.AST | None) -> bool:
        if isinstance(parent, ast.UnaryOp) and isinstance(parent.op, ast.Not):
            return True
        return (
            isinstance(parent, ast.Compare)
            and parent.left is node
            and len(parent.ops) == 1
            and isinstance(parent.ops[0], (ast.Is, ast.Eq))
            and isinstance(parent.comparators[0], ast.Constant)
            and parent.comparators[0].value in (None, "")
        )

    def _checked_next(
        self, statement: ast.Assign | ast.AnnAssign
    ) -> Literal["", "guarded", "passed"]:
        if isinstance(statement, ast.Assign):
            if len(statement.targets) != 1:
                return ""
            target = statement.targets[0]
        else:
            target = statement.target
        if not isinstance(target, ast.Name):
            return ""
        place = self.blocks.get(statement)
        if place is None:
            return ""
        block, at = place
        var_name = target.id
        for following in block[at + 1 : at + 9]:
            if isinstance(following, ast.Assert) and _present_test(
                following.test, var_name
            ):
                return "guarded"
            if (
                isinstance(following, ast.If)
                and _stops(following.body)
                and _missing_test(following.test, var_name)
            ):
                return "guarded"
            if _tests_name(following, var_name) or (
                not isinstance(following, _SIMPLE_STATEMENTS) and _leaves(following)
            ):
                break
            if isinstance(following, _SIMPLE_STATEMENTS) and any(
                isinstance(part, ast.keyword)
                and part.arg in _SECRET_ARGUMENTS
                and isinstance(part.value, ast.Name)
                and part.value.id == var_name
                for part in ast.walk(following)
            ):
                return "passed"
            if isinstance(following, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == var_name for t in following.targets
            ):
                break
            if (
                isinstance(following, ast.AnnAssign)
                and isinstance(following.target, ast.Name)
                and following.target.id == var_name
            ):
                break
        return ""

    def _literals_in(self, node: ast.AST) -> frozenset[str]:
        cached = self.literals.get(node)
        if cached is None:
            found: set[str] = set()
            for part in ast.walk(node):
                self.work.charge(1)
                literal = _literal(part)
                if literal is not None:
                    found.add(literal)
            cached = frozenset(found)
            self.literals[node] = cached
        return cached

    def _mentioned_before(self, boolop: ast.BoolOp, name: str, at: int) -> bool:
        firsts = self.first_mention.get(boolop)
        if firsts is None:
            firsts = {}
            for index, value in enumerate(boolop.values):
                for literal in self._literals_in(value):
                    firsts.setdefault(literal, index)
            self.first_mention[boolop] = firsts
        return firsts.get(name, at) < at

    def _when_reached(self, node: ast.AST) -> EnvKind:
        return "required" if self._condition(node, None) == "plain" else "unclear"

    def _condition(self, node: ast.AST, name: str | None) -> str:
        conditional = False
        current = node
        parent = self.parents.get(current)
        while parent is not None and not isinstance(parent, _SCOPES):
            self.work.charge(1)
            if isinstance(parent, (ast.If, ast.IfExp, ast.While)):
                if current is not parent.test:
                    if name is not None and name in self._literals_in(parent.test):
                        return "guarded"
                    conditional = True
            elif isinstance(parent, ast.BoolOp):
                at = self.blocks[current][1]
                if at:
                    if name is not None and self._mentioned_before(parent, name, at):
                        return "guarded"
                    conditional = True
            elif isinstance(parent, _TRIES):
                if parent.handlers and any(item is current for item in parent.body):
                    if name is not None and any(map(_catches_missing, parent.handlers)):
                        return "guarded"
                    conditional = True
            elif isinstance(parent, _BRANCHES):
                if current is not getattr(parent, "iter", None) and current is not getattr(
                    parent, "target", None
                ):
                    conditional = True
            current, parent = parent, self.parents.get(parent)
        if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)):
            place = self.blocks.get(current)
            at = place[1] if place is not None and place[0] is parent.body else -1
            if at > self._first_return(parent):
                conditional = True
        return "conditional" if conditional else "plain"

    def _first_return(self, function: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
        cached = self.first_return.get(function)
        if cached is not None:
            return cached
        found = len(function.body)
        for at, statement in enumerate(function.body):
            pending: list[ast.AST] = [statement]
            while pending:
                item = pending.pop()
                if isinstance(item, ast.Return):
                    found = at
                    break
                if not isinstance(item, (*_SCOPES, ast.ClassDef)):
                    pending.extend(ast.iter_child_nodes(item))
            if found == at:
                break
        self.first_return[function] = found
        return found


def _python_env_reads(
    data: bytes, taken: Iterable[str] = (), work: _Work | None = None
) -> dict[str, tuple[EnvKind, int]] | None:
    """None when the file isn't parsed, so the token pass's reads stand."""
    if b"environ" not in data and b"getenv" not in data and b"Settings" not in data:
        return {}
    if len(data) > _MAX_AST_BYTES:
        return None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = ast.parse(data)
        return _EnvReads(tree, taken, work or _Work(_FILE_WORK)).found
    except (SyntaxError, ValueError, RecursionError):
        return None


def _file_env_reads(
    token_reads: dict[str, tuple[EnvKind, int]], parsed: dict[str, tuple[EnvKind, int]] | None
) -> dict[str, tuple[EnvKind, int]]:
    if parsed is None:
        return dict(token_reads)
    reads: dict[str, tuple[EnvKind, int]] = {
        name: ("optional", line) for name, (_, line) in token_reads.items()
    }
    for name, read in parsed.items():
        if name in reads or len(reads) < _NAMES_PER_FILE:
            reads[name] = read
    return reads


def _python_facts(data: bytes, shadowed: frozenset[str], path: str = "") -> _Facts:
    """Raises for a file that has to count as unread."""
    if _has_long_line(data):
        raise _Unread()
    work = _Work(_FILE_WORK)
    scan = _FileScan(shadowed, frozenset(), work)
    parts = path.split("/")
    if _is_test_file(parts[-1]) or not {"test", "tests"}.isdisjoint(parts[:-1]):
        # A test can define an agent, but running a fixture does not define one.
        scan.ignored_builders = frozenset(
            {"Runner", "InMemoryRunner", "RealtimeRunner"}
        )
    if _scan_file(data, scan, read_uses=True):
        raise _Unread()
    own = _OwnReader(work)
    with warnings.catch_warnings():
        # On 3.12 `tokenize` and `literal_eval` warn once per `\{`, which floods stderr.
        warnings.simplefilter("ignore")
        own.read(_visible_tokens(data, work, fstrings=True))
    builds = sorted(
        (framework, line)
        for (framework, strength), line in scan.found.items()
        if strength == "builds"
    )
    invokes = sorted(
        (framework, line)
        for (framework, strength), line in scan.found.items()
        if strength == "invokes"
    )
    models = sorted(
        (framework, line)
        for (framework, strength), line in scan.found.items()
        if strength == "model"
    )
    openai_agents = min(
        (
            line
            for (framework, _), line in scan.found.items()
            if framework == "openai_agents"
        ),
        default=0,
    )
    clients = tuple(sorted(own.clients.items(), key=lambda item: (item[1], item[0])))
    raw_llm_hint = any(marker in data for marker in _RAW_LLM_ENDPOINT_BYTES)
    needs_ast = (
        not builds or all(framework == "openai_agents" for framework, _ in builds)
    ) and (
        own.provider
        or bool(clients)
        or bool(models)
        or bool(scan.found)
        or bool(own.tools)
        or raw_llm_hint
    )
    ast_signals = (
        _inspect_python_ast(
            data,
            has_provider=own.provider,
            has_models=bool(models),
            has_tools=bool(own.tools),
        )
        if needs_ast
        else _NO_AST
    )
    keys = own.keys if (own.provider or scan.found) else set()
    framework_keys = any(_FRAMEWORK_KEYS.get(framework) for framework, _ in builds)
    only_openai_agents = bool(scan.found) and all(
        framework == "openai_agents" for framework, _ in scan.found
    )
    reads = _file_env_reads(own.env, _python_env_reads(data, own.env, work))
    key_line = (
        min((line for _, line in (*builds, *clients, *models)), default=0)
        if keys or framework_keys
        else 0
    )
    return _Facts(
        builds=tuple(builds),
        models=tuple(models),
        found_any=bool(scan.found),
        openai_agents=openai_agents,
        provider=own.provider,
        clients=clients,
        env=tuple(sorted(reads)),
        env_reads=tuple((name, kind, line) for name, (kind, line) in sorted(reads.items())),
        key_line=key_line,
        tools=tuple(sorted(own.tools)),
        keys=tuple(sorted(keys)),
        imports=tuple(own.imports),
        graph_refs=tuple(own.graph_refs) if own.delegates else (),
        delegates=own.delegates,
        invokes=tuple(invokes),
        ast=ast_signals,
        raw_llm_hint=raw_llm_hint,
        only_openai_agents=only_openai_agents,
        bare_workflows=_bare_workflows(scan.llama_roots),
    )


def _closes(text: str, quote: str) -> bool:
    if quote == '"':
        # `\\` is a backslash, not an escape, so a quote right after one still closes.
        return _DOUBLE_QUOTE_CLOSE.search(text.replace("\\\\", "")) is not None
    if quote == "`":
        # Node's `.env` reader holds a backtick value open over lines, and closes it as it
        # closes a double-quoted one.
        return _BACKTICK_CLOSE.search(text.replace("\\\\", "")) is not None
    return quote in text


def _looks_encoded(name: str) -> bool:
    # A key wrapped over lines with no quotes and no block markers can leave a line looking
    # like `<text>=`. Setting names are words: short, or one case, or split by `_`. Encoded
    # text has a long run mixing two of lower case, upper case and digits; base64url puts `_`
    # inside it, and base32 has no lower case, so each run between `_` is judged alone.
    for part in name.split("_"):
        kinds = (
            any(char.islower() for char in part)
            + any(char.isupper() for char in part)
            + any(char.isdigit() for char in part)
        )
        if len(part) >= _ENCODED_LENGTH and kinds >= 2:
            return True
    return False


def _continues(value: str) -> bool:
    # An odd run of backslashes at the end: the last one joins the next line to the value,
    # as a shell reads it.
    return (len(value) - len(value.rstrip("\\"))) % 2 == 1


def _template_text(data: bytes) -> str:
    # `utf-8-sig`, so a byte-order mark isn't read as part of the first name. Names are ASCII,
    # so a template saved in another encoding still gives them: UTF-16 says so with its
    # byte-order mark, and Latin-1 reads any bytes at all.
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
            return data.decode("utf-16")
        return data.decode("latin-1")


def _template_names(data: bytes) -> set[str]:
    """The setting names in a settings template.

    A line inside a value that spans lines is that value's text and never a name: a quoted
    value left open, a pasted key's block, a line joined by a trailing backslash, or a key
    wrapped over bare lines. A value never closed takes the rest of the file: names lost are
    better than a value kept. So is a name that looks like encoded text.
    """
    names: set[str] = set()
    open_quote = ""
    in_key = False
    continued = False
    # Whether the line above may wrap onto this one: a bare line, which is no setting, or a
    # setting whose unquoted value is a long run of encoded text.
    wraps = False
    # Only `\n` ends a line: no `.env` reader splits on the other breaks `splitlines` knows,
    # such as U+2028 or a form feed.
    for line in _template_text(data).split("\n"):
        line = line.rstrip("\r")
        if continued:
            continued = _continues(line)
            wraps = True
            continue
        if open_quote or in_key:
            if in_key and _KEY_END in line:
                in_key = False
            if open_quote and _closes(line, open_quote):
                open_quote = ""
            continue
        if not line.strip() or line.lstrip().startswith("#"):
            wraps = False
            continue
        # A comment may mention a key's marker; only one before it opens a block.
        begin = line.split(" #", 1)[0].find(_KEY_BEGIN)
        if begin >= 0 and _KEY_END not in line[begin:]:
            in_key = True
        match = _TEMPLATE_LINE.match(line)
        if match is None:
            wraps = True
            continue
        value = line[match.end() :].lstrip(" \t")
        follows_wrap = wraps
        # A pasted key's first line can carry trailing blanks or a note after it.
        wraps = _ENCODED_VALUE.fullmatch(value.split(" #", 1)[0].rstrip(" \t")) is not None
        quoted = value[:1] in ("'", '"', "`")
        if quoted and not _closes(value[1:], value[0]):
            open_quote = value[0]
        continued = not quoted and _continues(value)
        if follows_wrap and not value.strip():
            # `<text>=` straight below a wrapped value is that value's last line, its padding
            # read as a setting with no value.
            continue
        name = match.group(1)
        if name in _VERTEX_FLAGS and value.split(" #", 1)[0].strip().strip(
            "'\""
        ).lower() in {"false", "0", "no", "off"}:
            continue
        if (
            _good_env_name(name)
            and not _looks_encoded(name)
            and len(names) < _NAMES_PER_FILE
        ):
            names.add(name)
    return names


def _script_reads(data: bytes) -> dict[str, tuple[EnvKind, int]]:
    reads: dict[str, tuple[EnvKind, int]] = {}
    text = _script_code(data.decode("utf-8", errors="ignore"))

    def keep(name: str, kind: EnvKind, line: int) -> None:
        if (
            _good_env_name(name)
            and name not in _OS_ENVIRONMENT
            and not _is_reserved_env(name)
            and (name in reads or len(reads) < _NAMES_PER_FILE)
        ):
            _keep_read(reads, name, kind, line)

    guards: dict[str, list[int]] = {}
    guards_found = False

    def thrown_later(var_name: str, after: int) -> bool:
        nonlocal guards_found
        if not guards_found:
            guards_found = True
            for guard in _SCRIPT_THROW_GUARD.finditer(text):
                guards.setdefault(guard.group(1), []).append(guard.start())
        starts = guards.get(var_name, [])
        at = bisect_left(starts, after)
        return (
            at < len(starts)
            and starts[at] < after + _SCRIPT_GUARD_REACH
            and _same_block(text, after, starts[at])
        )

    def direct(reads_of: re.Pattern[str]) -> None:
        counted = 0
        line = 1
        for match in reads_of.finditer(text):
            line += text.count("\n", counted, match.start())
            counted = match.start()
            name = next(group for group in match.groups() if group is not None)
            kind: EnvKind = "unclear"
            before = text[max(0, match.start() - 60) : match.start()]
            if _SCRIPT_NEGATED.search(text, max(0, match.start() - 8), match.start()):
                stop = _SCRIPT_THROWS.match(text, match.end())
                if stop is not None and not _either_missing(before, stop.group()):
                    kind = "required"
            elif (
                _SCRIPT_FALLBACK.match(text, match.end())
                or _SCRIPT_TERNARY.match(text, match.end())
                or _ternary_branch(before, name)
            ):
                kind = "optional"
            elif _SCRIPT_ASSERTED.match(text, match.end()):
                kind = "required"
            elif _SCRIPT_IF_PRESENCE.search(before):
                if _SCRIPT_MISSING_TEST.match(text, match.end()):
                    stop = _SCRIPT_THROWS.match(text, match.end())
                    if stop is not None and not _either_missing(before, stop.group()):
                        kind = "required"
                elif _SCRIPT_PRESENCE_END.match(text, match.end()):
                    kind = "optional"
            else:
                var_m = _SCRIPT_VAR_BIND.search(before)
                if var_m is not None and thrown_later(var_m.group(1), match.end()):
                    kind = "required"
            keep(name, kind, line)

    direct(_PROCESS_ENV)
    if "import.meta.env" in text or "Deno.env" in text or "Bun.env" in text:
        direct(_SCRIPT_EXTRA_ENV)
    aliases = {match.group(1) for match in _SCRIPT_ENV_ALIAS.finditer(text)} - {"process"}
    if aliases:
        direct(_alias_reads(aliases))
    counted = 0
    line = 1
    for match in _SCRIPT_DESTRUCTURED.finditer(text):
        start = match.start(1)
        for item in match.group(1).split(","):
            found = _SCRIPT_DESTRUCTURED_NAME.match(item)
            if found is not None:
                here = start + found.start(1)
                line += text.count("\n", counted, here)
                counted = here
                keep(found.group(1), "optional" if found.group(2) else "unclear", line)
            start += len(item) + 1
    if "z." in text and ("process.env" in text or "createEnv" in text):
        counted = 0
        line = 1
        for start, end in _zod_env_spans(text):
            for match in _SCRIPT_ZOD_FIELD.finditer(text, start, end):
                line += text.count("\n", counted, match.start())
                counted = match.start()
                chain = _zod_chain(text, match)
                z_kind: EnvKind = (
                    "optional" if _SCRIPT_ZOD_OPTIONAL.search(chain) else "required"
                )
                held = reads.get(match.group(1))
                if held is not None and held[0] == "unclear":
                    reads[match.group(1)] = (z_kind, line)
                else:
                    keep(match.group(1), z_kind, line)
    return reads


def _same_block(text: str, start: int, end: int) -> bool:
    depth = 0
    for brace in _SCRIPT_BRACE.finditer(text, start, end):
        depth += 1 if brace.group() == "{" else -1
        if depth < 0:
            return False
    return True


def _either_missing(before: str, after: str) -> bool:
    opened = before.rfind("if")
    return "&&" in after or (opened >= 0 and "&&" in before[opened:])


def _closing_paren(text: str, start: int, reach: int = _SCRIPT_SCHEMA_REACH) -> int:
    depth = 1
    for paren in _SCRIPT_PAREN.finditer(text, start, start + reach):
        if paren.group() == "(":
            depth += 1
        elif paren.group() == ")":
            depth -= 1
            if depth == 0:
                return paren.start()
    return -1


def _zod_env_spans(text: str) -> list[tuple[int, int]]:
    parsed = {match.group(1) for match in _SCRIPT_PARSED_SCHEMA.finditer(text)}
    inline = _SCRIPT_PARSED_INLINE.search(text) is not None
    spans: list[tuple[int, int]] = []
    searched = 0
    for opened in _SCRIPT_ZOD_OBJECT.finditer(text):
        if searched >= _SCRIPT_SCHEMAS:
            break
        name = opened.group("name")
        known = opened.group("create") is not None or name in parsed
        if not known and not inline:
            continue
        if spans and opened.end() < spans[-1][1]:
            continue
        searched += 1
        end = _closing_paren(text, opened.end())
        if end < 0:
            continue
        if known or _SCRIPT_PARSES_ENV.match(text, end + 1):
            spans.append((opened.end(), end))
    return spans


def _zod_chain(text: str, field: re.Match[str]) -> str:
    end = field.end()
    for _ in range(_SCRIPT_ZOD_CHAIN_LINES):
        following = _SCRIPT_ZOD_CHAIN.match(text, end)
        if following is None:
            break
        end = following.end()
    return text[field.start() : end]


def _ternary_branch(before: str, name: str) -> bool:
    head = before.rstrip()
    if not head.endswith("?") or head.endswith("??"):
        return False
    test = head[:-1].rstrip()
    prior = test[: len(test) - len(name)][-1:]
    return test.endswith(name) and not (
        prior.isalnum() or (prior != "" and prior in "_$")
    )


def _script_code(text: str) -> str:
    def blank(span: re.Match[str]) -> str:
        if span.group(1) is not None:
            return span.group()
        return _SCRIPT_NOT_NEWLINE.sub(" ", span.group())

    code = _SCRIPT_CODE_SPANS.sub(blank, text)
    return _SCRIPT_TYPE_IMPORT.sub(
        lambda span: _SCRIPT_NOT_NEWLINE.sub(" ", span.group()), code
    )


def _script_imports(text: str) -> set[str]:
    return {m.group(1) for m in _SCRIPT_IMPORT_SPEC.finditer(text)}


def _imports_any(imports: set[str], packages: Iterable[str]) -> bool:
    return any(imp == p or imp.startswith(p + "/") for imp in imports for p in packages)


def _call_arguments(text: str, start: int) -> str:
    end = _closing_paren(text, start, _SCRIPT_ARGUMENTS_REACH)
    return text[start : end if end >= 0 else start + _SCRIPT_ARGUMENTS_REACH]


def _passes_key(arguments: str) -> bool:
    head = arguments.lstrip()
    if not head:
        return False
    return not head.startswith("{") or _JS_API_KEY_OPTION.search(arguments) is not None


def _script_implied_keys(text: str, imports: set[str]) -> tuple[set[str], int]:
    """SDK model keys a JS/TS file reads implicitly: any of its first calls of an SDK's
    client that passes no key of its own."""
    keys: set[str] = set()
    first_line = 0
    for pattern, pkgs, implied in _JS_SDK_IMPLIED:
        if not _imports_any(imports, pkgs):
            continue
        for at, m in enumerate(pattern.finditer(text)):
            if at >= _SCRIPT_CALLS:
                break
            if not _passes_key(_call_arguments(text, m.end())):
                keys.update(implied)
                if not first_line:
                    first_line = text.count("\n", 0, m.start()) + 1
                break
    keyed = {
        factory.group(1)
        for at, factory in enumerate(_JS_PROVIDER_FACTORY.finditer(text))
        if at < _SCRIPT_CALLS and _passes_key(_call_arguments(text, factory.end()))
    }
    for pkg, instance, pattern, implied in _JS_AI_SDK_PROVIDER_CALLS:
        if instance in keyed or not _imports_any(imports, (pkg,)):
            continue
        m = pattern.search(text)
        if m is not None:
            keys.update(implied)
            if not first_line:
                first_line = text.count("\n", 0, m.start()) + 1
    return keys, first_line


_NO_SCRIPT_FACTS = _Facts(
    builds=(),
    models=(),
    found_any=False,
    openai_agents=0,
    provider=False,
    clients=(),
    env=(),
    tools=(),
    keys=(),
    imports=(),
)


def _script_facts(data: bytes) -> _Facts:
    """Bounded static facts for a JS/TS file: agent framework builds, env reads, and implied keys."""
    if _has_long_line(data):
        raise _Unread()
    text = _script_code(data.decode("utf-8", errors="ignore"))
    imports = _script_imports(text)
    reads = _script_reads(data)
    builds: list[tuple[str, int]] = []
    for fw_name, pkgs, builder_re in _JS_AGENT_RULES:
        if _imports_any(imports, pkgs):
            m = builder_re.search(text)
            if m is not None:
                builds.append((fw_name, text.count("\n", 0, m.start()) + 1))
    if not any(fw == "vercel_ai" for fw, _ in builds) and _imports_any(
        imports, ("ai",)
    ):
        agent_class = any(
            _JS_VERCEL_AGENT_CLASS.search(named.group(1))
            for named in _JS_VERCEL_IMPORTS.finditer(text)
        )
        made = _JS_VERCEL_AGENT_NEW.search(text) if agent_class else None
        m = made or _JS_VERCEL_STREAM_CALL.search(text)
        if m is not None and (
            made is not None or agent_class or _JS_VERCEL_AGENT_SIGNAL.search(text)
        ):
            builds.append(("vercel_ai", text.count("\n", 0, m.start()) + 1))
    implied_keys, key_line = _script_implied_keys(text, imports)
    if builds and not key_line:
        key_line = builds[0][1]
    return _Facts(
        builds=tuple(builds),
        models=(),
        found_any=bool(builds),
        openai_agents=0,
        provider=bool(implied_keys),
        clients=(),
        env=tuple(sorted(reads)),
        env_reads=tuple(
            (name, kind, line) for name, (kind, line) in sorted(reads.items())
        ),
        key_line=key_line,
        tools=(),
        keys=tuple(sorted(implied_keys)),
        imports=(),
    )


def _is_project_pyproject(data: bytes) -> bool:
    """Whether ``data`` from a ``pyproject.toml`` declares a Python project rather than only
    repo-wide tool settings (such as ``[tool.pyright]``, ``[tool.ruff]``, ``[tool.pytest]``, or
    a ``[tool.uv.workspace]`` root with no ``[project]``). Empty or unreadable files still count
    as projects so a broken or stub manifest never drops a project's folder."""
    if not data.strip():
        return True
    from ._toml import tomllib

    if tomllib is None:
        return True
    try:
        document = tomllib.loads(data.decode("utf-8-sig"))
    except (ValueError, RecursionError):
        return True
    if not isinstance(document, dict) or not document:
        return True
    if any(isinstance(document.get(key), dict) for key in _PYPROJECT_PROJECT_KEYS):
        return True
    tool = document.get("tool")
    return isinstance(tool, dict) and any(key in _PYPROJECT_PROJECT_TOOLS for key in tool)


class _Projects:
    """Which folders hold a project file, and each folder's nearest project, looked up once per
    folder. ``charge`` counts each entry before it is kept."""

    def __init__(
        self, top: str, names: tuple[str, ...], charge: Callable[[int], None] | None = None
    ) -> None:
        self._top = top
        self._names = names
        self._charge = charge
        self._file: dict[str, str | None] = {}
        self._nearest: dict[str, str | None] = {}
        self._pyproject_bytes = 0

    def _pyproject_is_project(self, path: str) -> bool:
        if self._pyproject_bytes >= _PYPROJECTS_BYTES:
            return True
        try:
            data = _read_file(path, _PYPROJECT_BYTES + 1)
        except OSError:
            return True
        self._pyproject_bytes += len(data)
        if len(data) > _PYPROJECT_BYTES:
            return True
        return _is_project_pyproject(data)

    def file_in(self, folder: str) -> str | None:
        if folder not in self._file:
            found = None
            for name in self._names:
                path = os.path.join(self._top, folder, name)
                if os.path.isfile(path) and not os.path.islink(path):
                    if name == _PYPROJECT and not self._pyproject_is_project(path):
                        continue
                    found = name
                    break
            if self._charge is not None:
                self._charge(_ENTRY + _text(folder))
            self._file[folder] = found
        return self._file[folder]

    def nearest(self, folder: str) -> str | None:
        """The nearest folder at or above ``folder`` with a project file. The first look at a
        folder looks at every ancestor not yet looked at, so each is looked at once and later
        looks follow the kept links."""
        if folder in self._nearest:
            return self._nearest[folder]
        chain = []
        current: str | None = folder
        while current is not None and current not in self._nearest:
            chain.append(current)
            current = posixpath.dirname(current) if current else None
        above = self._nearest[current] if current is not None else None
        for here in reversed(chain):
            if self.file_in(here) is not None:
                above = here
            if self._charge is not None:
                self._charge(_ENTRY)
            self._nearest[here] = above
        return above


def _effective_builds(
    facts: _Facts, *, shadowed_openai: bool
) -> tuple[tuple[str, int], ...]:
    if not shadowed_openai:
        return facts.builds
    return tuple((name, line) for name, line in facts.builds if name != "openai_agents")


def _file_keys(facts: _Facts, *, shadowed_openai: bool) -> tuple[str, ...]:
    keys = set(facts.keys)
    for name, _ in _effective_builds(facts, shadowed_openai=shadowed_openai):
        keys.update(_FRAMEWORK_KEYS.get(name, ()))
    return tuple(sorted(keys))


def _local_agents_package(top: str, project: str, folder: str) -> bool:
    bases: list[str] = [top, os.path.join(top, "src")]
    if project:
        bases.append(os.path.join(top, project))
        bases.append(os.path.join(top, project, "src"))
    if folder and folder != project:
        bases.append(os.path.join(top, folder))
    return any(_local_agents_shadows_sdk(Path(base)) for base in bases)


def _sign(
    path: str,
    facts: _Facts,
    graph_files: dict[str, str],
    *,
    shadowed_openai: bool = False,
    imported: bool = False,
) -> Sign | None:
    if _is_never_agent_path(path):
        return None
    if _effective_builds(facts, shadowed_openai=shadowed_openai):
        return "framework"
    if path in graph_files:
        return "graph"
    ast_sig = facts.ast
    if ast_sig.has_non_agent_api and not ast_sig.has_chat_call:
        return None
    if ast_sig.is_cli_script and not imported:
        return None
    is_one_shot_chat = (
        not facts.models
        and ast_sig.has_chat_call
        and not (imported and ast_sig.has_system_prompt)
        and not (
            ast_sig.has_tools_or_mcp
            or ast_sig.has_agent_loop
            or ast_sig.has_tool_dispatch
            or ast_sig.has_server_or_chat_ui
        )
    )
    named_agent_py = posixpath.basename(path) == "agent.py" and not (
        any(part.lower() in _DATA_MODEL_FOLDERS for part in path.split("/")[:-1])
        and not ast_sig.has_chat_call
    )
    if not named_agent_py and (
        is_one_shot_chat or (not facts.models and ast_sig.only_factory_client)
    ):
        return None
    if (
        not facts.models
        and ast_sig.has_chat_call
        and ast_sig.has_tools_or_mcp
        and (ast_sig.has_agent_loop or ast_sig.has_tool_dispatch)
    ):
        return "custom_agent"
    if named_agent_py and (
        facts.provider
        or (facts.found_any and not (facts.only_openai_agents and shadowed_openai))
    ):
        return "agent_py"
    if facts.models:
        return "model"
    if facts.clients:
        return "client"
    return None


def _evidence(
    entry: str,
    facts: _Facts | None,
    *,
    graph: str | None,
    agent_py: bool,
    project: tuple[str, str] | None,
    model: bool = False,
    custom_agent: bool = False,
    shadowed_openai: bool = False,
    absorbed_builds: tuple[tuple[str, str, int], ...] = (),
) -> tuple[tuple[str, str, int], ...]:
    found: list[tuple[str, str, int]] = []
    if facts is not None:
        builds = _effective_builds(facts, shadowed_openai=shadowed_openai)
        found += [(f"builds {name}", entry, line) for name, line in builds]
    if not found and absorbed_builds:
        found += [(f"builds {name}", path, line) for name, path, line in absorbed_builds[:3]]
    if graph is not None:
        found.append(("graph", graph, 0))
    if custom_agent and facts is not None:
        if facts.clients:
            sdk, line = facts.clients[0]
            found.append((f"custom_agent {sdk}", entry, line))
        elif facts.models:
            name, line = facts.models[0]
            found.append((f"custom_agent {name}", entry, line))
        else:
            found.append(("custom_agent", entry, 0))
    if agent_py:
        found.append(("agent_py", entry, 0))
    if model and facts is not None:
        found += [(f"model {name}", entry, line) for name, line in facts.models]
    if facts is not None and not custom_agent:
        found += [(f"client {sdk}", entry, line) for sdk, line in facts.clients]
    if project is not None:
        found.append((f"project {project[1]}", _join(project[0], project[1]), 0))
    if facts is not None and facts.openai_agents and not shadowed_openai:
        found.append(("openai_agents_set_aside", entry, facts.openai_agents))
    return tuple(found)


def _components(nodes: list[str], edges: dict[str, list[str]]) -> list[list[str]]:
    """Strongly connected components, by Tarjan's method without recursion."""
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    components: list[list[str]] = []
    for root in nodes:
        if root in index:
            continue
        work = [(root, 0)]
        while work:
            node, position = work.pop()
            if position == 0:
                index[node] = low[node] = len(index)
                stack.append(node)
                on_stack.add(node)
            children = edges.get(node, [])
            descended = False
            for at in range(position, len(children)):
                child = children[at]
                if child not in index:
                    work.append((node, at + 1))
                    work.append((child, 0))
                    descended = True
                    break
                if child in on_stack:
                    low[node] = min(low[node], index[child])
            if descended:
                continue
            if low[node] == index[node]:
                component = []
                while True:
                    member = stack.pop()
                    on_stack.discard(member)
                    component.append(member)
                    if member == node:
                        break
                components.append(component)
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])
    return components


def _source_files(
    top: str,
    start: str,
    *,
    side: bool | None = None,
    charge: Callable[[int], None] | None = None,
) -> Iterator[tuple[str, str, str]]:
    """Every file below ``start`` the scan may read, as (directory, folder relative to
    ``top``, name), in sorted order so that a walk stopped by a limit stops at the same file.
    Installed trees and the folders a build skips are never entered. ``side`` False gives only
    files outside test, example and other side folders; True gives only the files in them.
    ``charge`` counts each folder kept to enter, at its full path, which is what `os.walk`
    holds until it enters it, and each folder's own listing, its subfolder and file names, which
    `os.walk` holds while the walk is in that folder. With ``side`` True, the second pass, only
    folders the first pass never entered are counted: side folders, and folders below one."""
    for directory, directories, files in os.walk(start, followlinks=False):
        directories.sort()
        files.sort()
        relative = directory[len(top) :].split(os.sep)[1:]
        first_pass = side is not True or any(_is_side_part(part) for part in relative)
        if charge is not None and first_pass:
            # Summed list by list: one tuple of every name would itself hold a slot a name.
            charge(
                sum(_SLOT + _text(name) for name in directories)
                + sum(_SLOT + _text(name) for name in files)
            )
        if relative and any(name.endswith(".dist-info") for name in directories):
            # An installed tree, not the customer's code.
            directories[:] = []
            continue
        directories[:] = _folders_to_enter(directory, directories, at_top=not relative)
        if side is False:
            directories[:] = [name for name in directories if not _is_side_part(name)]
        if charge is not None and directories:
            new = directories
            if not first_pass:
                new = [name for name in directories if _is_side_part(name)]
            charge(sum(2 * _SLOT + _text(os.path.join(directory, name)) for name in new))
        folder = "/".join(relative)
        for name in files:
            if side is None or _read_with_side_files(_join(folder, name)) is side:
                yield directory, folder, name


def _read_with_side_files(path: str) -> bool:
    """Which pass reads ``path``. A settings template (``.env.example``) starts with a dot, which
    makes it a side file by name; it belongs to its folder's pass, so a big tests folder can't
    keep it from being read."""
    parts = path.split("/")
    if parts[-1] in _TEMPLATES:
        return any(_is_side_part(part) for part in parts[:-1])
    return _is_side_path(path)


class _ShadowedNames:
    """Each project's own module names, read once per project, so an import of the
    customer's own ``agents`` package isn't read as a framework."""

    def __init__(
        self, top: str, projects: _Projects, charge: Callable[[int], None] | None = None
    ) -> None:
        self._top = top
        self._projects = projects
        self._charge = charge
        self._by_project: dict[str, frozenset[str]] = {}

    def for_folder(self, folder: str) -> frozenset[str]:
        # An agent in a side folder is listed at its own folder (`_subfolder`), and a build of
        # that folder reads only the names in it: an example that imports the project's own
        # package, as a framework's own repository does, builds with the installed one.
        if folder and any(_is_side_part(part) for part in folder.split("/")):
            project = folder
        else:
            project = self._projects.nearest(folder) or ""
        if project not in self._by_project:
            names = _own_modules(Path(self._top, project) if project else Path(self._top), set())
            if self._charge is not None:
                self._charge(_ENTRY + _block(_SET) + _held_names(names))
            self._by_project[project] = names
        return self._by_project[project]


class _Walk:
    """One walk of the source. Holds every file's facts until the agents are decided."""

    def __init__(
        self,
        source: Path,
        *,
        deadline: float,
        clock: Callable[[], float],
        hazards: dict[str, Hazard] | None = None,
    ) -> None:
        self.source = Path(source)
        self.top = os.fspath(source)
        self.deadline = deadline
        self.clock = clock
        self.hazards: dict[str, Hazard] = {} if hazards is None else hazards
        self.facts: dict[str, _Facts] = {}
        self.graphs: dict[str, str] = {}
        self.graph_by_id: dict[tuple[str, str], str] = {}
        self.templates: dict[str, set[str]] = {}
        self.template_files: dict[str, str] = {}
        self.prompt_paths: list[str] = []
        self.unread = 0
        # Unread files whose reader raised a kind not foreseen (a kit fault, not the file's).
        self.faults = 0
        # When the step after the walk must give up: see _RESULT_GRACE.
        self.result_deadline = deadline + _RESULT_GRACE
        # Everything the walk and its join keep is charged here before it is kept (`_MAX_HELD`).
        self.reader = _CappedReader(files=None, total_bytes=_MAX_BYTES, held=_MAX_HELD)
        self.reader.charge(_JOIN_BASE)
        # Files the join works on (`_MAX_JOINED`).
        self.joined = 0
        self.stopped: Literal["", "limit", "clock", "memory"] = ""
        self.source_outside_side = False
        self.script_outside_side = False
        self.projects = _Projects(self.top, _PROJECT_FILES, self.reader.charge)
        self.script_projects = _Projects(
            self.top, (*_PROJECT_FILES, _PACKAGE_FILE), self.reader.charge
        )
        self._sdk_self_packages: dict[str, bool] = {}
        self._py_sdk_self_projects: set[str] = set()
        self._llama_index_declared: dict[str, bool] = {}
        self.shadowed = _ShadowedNames(self.top, self.projects, self.reader.charge)
        # Cached per project folder: whether a local `agents/` or `agents.py` shadows openai-agents.
        self._openai_shadowed: dict[str, bool] = {}
        # Each kept path, so a resolved import holds the walk's own string, not a copy.
        self._keys: dict[str, str] = {}
        self._edges: dict[str, tuple[str, ...]] = {}
        self.package_dirs: dict[str, tuple[tuple[tuple[str, ...], str], ...]] = {}
        # For the rows: the kept paths in order, and each row folder's names and tools.
        self._sorted: list[str] | None = None
        self._owned_by: dict[str, _Owned] = {}

    def run(self) -> None:
        # The customer's own code first, then side folders, so tests and examples can't use
        # up the caps before the agent is reached.
        try:
            for side in (False, True):
                for directory, folder, name in _source_files(
                    self.top, self.top, side=side, charge=self.reader.charge
                ):
                    if self.clock() > self.deadline:
                        self.stopped = "clock"
                        return
                    self._take(directory, folder, name)
                    if self.stopped:
                        return
        except _CapReached:
            # A charge made outside one file's read: a folder's listing or a prompt path.
            self.stopped = "limit"

    def _take(self, directory: str, folder: str, name: str) -> None:
        path = _join(folder, name)
        full = os.path.join(directory, name)
        outside_side = not _is_side_path(path)
        if (name.endswith(_SOURCE_SUFFIXES) or name == "root_agent.yaml") and outside_side:
            self.source_outside_side = True
        if (_is_written_script(path) or name == "root_agent.yaml") and outside_side:
            self.script_outside_side = True
        if (
            "prompt" in path.lower()
            and len(self.prompt_paths) < _MAX_PROMPT_PATHS
            and not os.path.islink(full)
        ):
            self.reader.charge(2 * _SLOT + _text(path))
            self.prompt_paths.append(path)
        if name == _PYPROJECT:
            self._keep_package_dirs(folder, full)
            return
        is_script = _is_written_script(path) and not _is_never_agent_path(path)
        if not (
            name.endswith(".py")
            or is_script
            or name == _LANGGRAPH
            or name in _TEMPLATES
        ):
            return
        # Every read of one file sits in this one `try`: a file the tokenizer, the JSON
        # reader or the decoder rejects is that file's problem, never the walk's. What is kept
        # is charged first, so at a cap the walk stops with none of the file kept.
        try:
            data = self.reader.read(full)
            if name.startswith("._") and data.startswith(_APPLEDOUBLE_MAGIC):
                return
            if name.endswith(".py"):
                shadowed = self.shadowed.for_folder(folder)
                facts = _python_facts(data, shadowed, path)
                if facts.bare_workflows and not self._declares_llama_index(folder):
                    facts = _python_facts(data, shadowed | {"workflows"}, path)
                self._keep_facts(path, facts)
            elif is_script:
                facts = _script_facts(data)
                if facts.builds and self._is_js_sdk_self_folder(folder):
                    facts = replace(facts, builds=(), found_any=False)
                if facts.builds or facts.env or facts.keys or path in self.graphs:
                    self._keep_facts(path, facts)
            elif name == _LANGGRAPH:
                self._keep_graphs(path, self._graph_targets(folder, data))
            else:
                self._keep_template(folder, name, _template_names(data))
        except _CapReached:
            self.stopped = "limit"
        except _FILE_ERRORS:
            self.unread += 1
        except MemoryError:
            raise
        except Exception:
            # A reader fault of a kind not foreseen is still this file's problem, never the
            # walk's: the file is unread. The first trace is logged, with only the platform's
            # secret values masked; the rest are counted, so a fault that hits every file can't
            # flood the log.
            if not self.faults:
                logger.warning("agent walk: a file's reader failed", exc_info=True)
            self.faults += 1
            self.unread += 1

    def _manifest(self, path: str) -> bytes | None:
        if not os.path.isfile(path) or os.path.islink(path):
            return None
        try:
            return self.reader.read(path)
        except _FILE_ERRORS:
            return None

    def _declares_llama_index(self, folder: str) -> bool:
        declared = self._llama_index_declared.get(folder)
        if declared is None:
            self.reader.charge(_ENTRY + _text(folder))
            project = self.projects.nearest(folder) or ""
            declared = any(
                data is not None and _DECLARES_LLAMA_INDEX.search(data) is not None
                for base in dict.fromkeys(("", project, folder))
                for data in (
                    self._manifest(os.path.join(self.top, base, name))
                    for name in _LLAMA_INDEX_MANIFESTS
                )
            )
            self._llama_index_declared[folder] = declared
        return declared

    def _is_py_sdk_self_project(self, entry: str) -> bool:
        if entry.endswith(_SCRIPT_SUFFIXES):
            return False
        project = self.projects.nearest(posixpath.dirname(entry)) or ""
        return project in self._py_sdk_self_projects

    def _is_js_sdk_self_folder(self, folder: str) -> bool:
        project = self.script_projects.nearest(folder) or ""
        cached = self._sdk_self_packages.get(project)
        if cached is None:
            self.reader.charge(_ENTRY + _text(project))
            data = self._manifest(os.path.join(self.top, project, _PACKAGE_FILE))
            try:
                name = "" if data is None else _package_name(data)
            except _FILE_ERRORS:
                name = ""
            cached = name in _JS_SDK_SELF_PACKAGES
            self._sdk_self_packages[project] = cached
        return cached

    def _keep_facts(self, path: str, facts: _Facts) -> None:
        joined = _joined(path, facts)
        if joined and self.joined >= _MAX_JOINED:
            raise _CapReached()
        self.reader.charge(_held_facts(path, facts))
        self.facts[path] = facts
        self._keys[path] = path
        self.joined += joined

    def _keep_graphs(self, path: str, entries: list[tuple[str, str]]) -> None:
        targets = [target for _, target in entries]
        new = [target for target in dict.fromkeys(targets) if target not in self.graphs]
        folder = posixpath.dirname(path)
        new_ids = [
            (graph_id, target)
            for graph_id, target in entries
            if graph_id and (folder, graph_id) not in self.graph_by_id
        ]
        self.reader.charge(
            sum(_ENTRY + _text(target) + _join_share(target) for target in new)
            + sum(_ENTRY + _text(graph_id) + _text(folder) for graph_id, _ in new_ids)
        )
        for target in new:
            self.graphs[target] = path
        for graph_id, target in new_ids:
            self.graph_by_id.setdefault((folder, graph_id), target)

    def _graph_named(self, path: str, graph_id: str) -> str | None:
        folder = posixpath.dirname(path)
        while True:
            target = self.graph_by_id.get((folder, graph_id))
            if target is not None or not folder:
                return target
            folder = posixpath.dirname(folder)

    def _keep_package_dirs(self, folder: str, full: str) -> None:
        try:
            data = self.reader.read(full)
            if _pyproject_name(data) in _PY_SDK_SELF_PACKAGES:
                self.reader.charge(_ENTRY + _text(folder))
                self._py_sdk_self_projects.add(folder)
            found = _package_dirs(data)
            if found:
                self.reader.charge(_held_package_dirs(folder, found))
                self.package_dirs[folder] = found
        except _CapReached:
            self.stopped = "limit"
        except (*_FILE_ERRORS, ImportError) as error:
            logger.info("agent walk: package-dir not read, error=%s", type(error).__name__)

    def _keep_template(self, folder: str, name: str, names: set[str]) -> None:
        size = _held_names(names)
        if folder not in self.templates:
            size += 2 * _ENTRY + _text(folder) + _block(_SET) + _text(_join(folder, name))
        self.reader.charge(size)
        self.templates.setdefault(folder, set()).update(names)
        self.template_files.setdefault(folder, _join(folder, name))

    @staticmethod
    def _graph_targets(folder: str, data: bytes) -> list[tuple[str, str]]:
        """The (graph_id, file_path) pairs a langgraph.json in ``folder`` declares."""
        document = json.loads(data.decode("utf-8"))
        graphs = document.get("graphs") if isinstance(document, dict) else None
        if not isinstance(graphs, dict):
            return []
        targets: list[tuple[str, str]] = []
        for graph_id, declaration in list(graphs.items())[:_NAMES_PER_FILE]:
            if not isinstance(declaration, str) or ":" not in declaration:
                continue
            file_name = declaration.rsplit(":", 1)[0]
            while file_name.startswith("./"):
                file_name = file_name[2:]
            target = posixpath.normpath(_join(folder, file_name))
            if target not in (".", "..") and not target.startswith(("../", "/")):
                targets.append((str(graph_id), target))
        return targets

    def _import_roots(self, folder: str) -> list[tuple[tuple[str, ...], str]]:
        """Where an absolute import from ``folder`` is looked for, nearest first, each with the
        package prefix it stands for: each project at or above it, its setuptools
        `package-dir` folders, itself and its `src`, then the root's, and finally ``folder``
        itself (as Python's `sys.path[0]` when a subfolder agent runs without its own project
        manifest). Worked out from the kept links to the nearest project, not kept itself."""
        roots: list[tuple[tuple[str, ...], str]] = []
        current = self.projects.nearest(folder)
        while current:
            roots += [*self._mapped_roots(current), ((), current), ((), _join(current, "src"))]
            current = self.projects.nearest(posixpath.dirname(current))
        roots += [*self._mapped_roots(""), ((), ""), ((), "src")]
        if folder and ((), folder) not in roots:
            roots += [((), folder), ((), _join(folder, "src"))]
        return roots

    def _mapped_roots(self, project: str) -> list[tuple[tuple[str, ...], str]]:
        return [
            (prefix, _join(project, target))
            for prefix, target in self.package_dirs.get(project, ())
        ]

    def _module_file(self, base: str, parts: tuple[str, ...]) -> str | None:
        stem = _join(base, *parts)
        for path in (f"{stem}.py" if parts else "", _join(stem, "__init__.py")):
            if path and path in self.facts:
                return self._keys[path]
        return None

    def _imported(self, path: str) -> tuple[str, ...]:
        """The read files ``path`` imports. An import that matches none is ignored."""
        if path not in self._edges:
            folder = posixpath.dirname(path)
            found: dict[str, None] = {}
            roots: list[tuple[tuple[str, ...], str]] | None = None
            for level, parts in self.facts[path].imports:
                target = None
                if level == 0:
                    if parts:
                        if roots is None:
                            roots = self._import_roots(folder)
                        for prefix, root in roots:
                            if parts[: len(prefix)] != prefix:
                                continue
                            target = self._module_file(root, parts[len(prefix) :])
                            if target is not None:
                                break
                else:
                    base: str | None = folder
                    for _ in range(level - 1):
                        base = posixpath.dirname(base) if base else None
                        if base is None:
                            break
                    if base is not None:
                        target = self._module_file(base, parts)
                if target is not None and target != path:
                    found[target] = None
            for graph_id in self.facts[path].graph_refs:
                target = self._graph_named(path, graph_id)
                if target is not None and target != path and target in self.facts:
                    found[self._keys[target]] = None
            self._edges[path] = tuple(found)
        return self._edges[path]

    def _in_time(self) -> None:
        if self.clock() > self.result_deadline:
            raise _ResultOutOfTime()

    def _serves(self, path: str) -> bool:
        facts = self.facts.get(path)
        return facts is not None and facts.ast.has_server_or_chat_ui

    def _reached(self, start: str, candidates: dict[str, Sign]) -> list[str]:
        """The candidates ``start`` imports, through files that aren't candidates."""
        reached: list[str] = []
        seen = {start}
        frontier = [start]
        for _ in range(_IMPORT_DEPTH):
            following: list[str] = []
            for path in frontier:
                self._in_time()
                for target in self._imported(path):
                    if target in seen:
                        continue
                    seen.add(target)
                    if target in candidates:
                        reached.append(target)
                    else:
                        following.append(target)
            frontier = following
            if not frontier:
                break
        return sorted(reached)

    def _absorbs(
        self,
        importer: str,
        imported: str,
        signs: dict[str, Sign],
        *,
        coordinators: set[str] | None = None,
        project_of: Callable[[str], str] | None = None,
    ) -> bool:
        if _is_side_path(importer) and not _is_side_path(imported):
            return False
        if _STRENGTH[signs[importer]] >= _STRENGTH[signs[imported]]:
            return True
        if signs[importer] == "graph":
            return True
        if (
            coordinators
            and importer in coordinators
            and not _is_side_path(imported)
            and (project_of or self._project_of)(importer)
            == (project_of or self._project_of)(imported)
        ):
            return True
        return False

    def _absorbed_builds(
        self, entry: str, edges: dict[str, list[str]]
    ) -> tuple[tuple[str, str, int], ...]:
        facts = self.facts.get(entry)
        if facts is not None and _effective_builds(
            facts, shadowed_openai=self._shadows_openai(entry, facts)
        ):
            return ()
        seen: set[str] = {entry}
        frontier = list(edges.get(entry, ()))
        builds: list[tuple[str, str, int]] = []
        seen_names: set[str] = set()
        while frontier and len(builds) < 5:
            next_frontier: list[str] = []
            for target in frontier:
                if target in seen:
                    continue
                seen.add(target)
                target_facts = self.facts.get(target)
                if target_facts is not None:
                    for name, line in _effective_builds(
                        target_facts,
                        shadowed_openai=self._shadows_openai(target, target_facts),
                    ):
                        if name not in seen_names:
                            seen_names.add(name)
                            builds.append((name, target, line))
                next_frontier.extend(edges.get(target, ()))
            frontier = next_frontier
        return tuple(builds)

    def agents(self, signs: dict[str, Sign]) -> list[_Agent]:
        work_signs = dict(signs)
        coordinators: set[str] = set()
        side_cache: dict[str, bool] = {}
        project_cache: dict[str, str] = {}

        def is_side(path: str) -> bool:
            cached = side_cache.get(path)
            if cached is None:
                cached = _is_side_path(path)
                side_cache[path] = cached
            return cached

        def project_of(path: str) -> str:
            cached = project_cache.get(path)
            if cached is None:
                cached = self._project_of(path)
                project_cache[path] = cached
            return cached

        non_side_strong_per_project: dict[str, int] = {}
        for path, sign in work_signs.items():
            if sign not in _WEAKEST and not is_side(path):
                proj = project_of(path)
                non_side_strong_per_project[proj] = (
                    non_side_strong_per_project.get(proj, 0) + 1
                )

        # Promote plain Python coordinator entrypoints (e.g. main.py, orchestrator.py)
        # that unite 2+ non-side agents within the same project.
        multi_projects = {
            proj for proj, count in non_side_strong_per_project.items() if count >= 2
        }
        if multi_projects:
            for path in sorted(self.facts):
                if (
                    path in work_signs
                    or posixpath.basename(path) not in _COORDINATOR_NAMES
                    or _is_never_agent_path(path)
                    or is_side(path)
                ):
                    continue
                facts = self.facts[path]
                if not facts.imports or facts.ast.is_cli_script:
                    continue
                proj = project_of(path)
                if proj not in multi_projects:
                    continue
                reached = self._reached(path, work_signs)
                same_strong = [
                    target
                    for target in reached
                    if not is_side(target)
                    and project_of(target) == proj
                    and work_signs[target] not in _WEAKEST
                ]
                if len(same_strong) >= 2 and (
                    posixpath.basename(path) not in _GENERIC_ENTRY_NAMES
                    or facts.delegates
                    or any(_in_sub_agent_folder(target) for target in same_strong)
                ):
                    work_signs[path] = "agent_py"
                    coordinators.add(path)

        nodes = sorted(work_signs)
        for node in nodes:
            if work_signs[node] not in ("agent_py", "client", "model") or is_side(node):
                continue
            facts = self.facts.get(node)
            if facts is not None and facts.ast.is_cli_script:
                continue
            reached = self._reached(node, work_signs)
            if reached:
                proj = project_of(node)
                same_strong = [
                    target
                    for target in reached
                    if not is_side(target)
                    and _STRENGTH[work_signs[target]] > _STRENGTH[work_signs[node]]
                    and project_of(target) == proj
                ]
                # Plain `client`/`model` files (e.g. an eval/judge script comparing 2 agents)
                # only become a coordinator when they explicitly delegate or coordinate a
                # dedicated sub-agents folder.
                delegates = facts is not None and facts.delegates
                has_sub_agent = any(_in_sub_agent_folder(target) for target in same_strong)
                if (
                    (work_signs[node] == "agent_py" and len(same_strong) >= 1)
                    or (len(same_strong) >= 2 and (delegates or has_sub_agent))
                    or has_sub_agent
                ):
                    coordinators.add(node)

        edges: dict[str, list[str]] = {}
        held = 0
        for node in nodes:
            edges[node] = [
                target
                for target in self._reached(node, work_signs)
                if self._absorbs(
                    node,
                    target,
                    work_signs,
                    coordinators=coordinators,
                    project_of=project_of,
                )
            ]
            held += len(edges[node])
            if held > _MAX_EDGES:
                raise _ResultTooBig()
        component_of: dict[str, int] = {}
        components = _components(nodes, edges)
        for number, members in enumerate(components):
            for member in members:
                component_of[member] = number
        taken = {
            component_of[target]
            for node in nodes
            for target in edges[node]
            if component_of[target] != component_of[node]
        }
        entries = [
            min(
                members,
                key=lambda path: (
                    path not in coordinators,
                    -_STRENGTH[work_signs[path]],
                    not self._serves(path),
                    len(path),
                    path,
                ),
            )
            for number, members in enumerate(components)
            if number not in taken
        ]
        def lane(path: str) -> tuple[bool, str]:
            return path.endswith(_SCRIPT_SUFFIXES), project_of(path)

        stronger_any: set[tuple[bool, str]] = set()
        stronger_own: set[tuple[bool, str]] = set()
        for path, sign in work_signs.items():
            if sign not in _WEAKEST:
                project = lane(path)
                stronger_any.add(project)
                if not is_side(path):
                    stronger_own.add(project)
        outside_projects = {lane(path) for path in signs if not is_side(path)}
        kept = []
        for entry in sorted(entries):
            self._in_time()
            side = is_side(entry)
            if self._is_py_sdk_self_project(entry):
                continue
            if work_signs[entry] in _WEAKEST and entry not in coordinators:
                project = lane(entry)
                if side and project in outside_projects:
                    continue
                if project in (stronger_any if side else stronger_own):
                    continue
            kept.append((entry, side))
        sharing: dict[str, int] = {}
        for other, other_side in kept:
            if not other_side:
                key = project_of(other)
                sharing[key] = sharing.get(key, 0) + 1
        agents = []
        for entry, side in kept:
            self._in_time()
            agents.append(
                _Agent(
                    entry,
                    work_signs[entry],
                    side,
                    self._subfolder(entry, side, sharing),
                    self._absorbed_builds(entry, edges),
                )
            )
        return agents

    def _projects_for(self, path: str) -> _Projects:
        return (
            self.script_projects if path.endswith(_SCRIPT_SUFFIXES) else self.projects
        )

    def _project_of(self, path: str) -> str:
        return self._projects_for(path).nearest(posixpath.dirname(path)) or ""

    def _subfolder(self, entry: str, side: bool, sharing: dict[str, int]) -> str:
        folder = posixpath.dirname(entry)
        if side:
            return folder
        project = self._projects_for(entry).nearest(folder)
        if project is None:
            return folder
        # Only agents of this same project count: one in a deeper project of its own
        # doesn't move this agent's folder.
        return project if sharing.get(project, 0) == 1 else folder

    def _openai_agents_shadowed(self, path: str) -> bool:
        """Mirror ``framework_detection._agents_rule``: when a local ``agents/`` package (one
        with ``__init__.py``) or ``agents.py`` sits at the repo root, the file's project (or its
        ``src/``), or the file's own directory, ``from agents import ...`` targets local code
        rather than the ``openai-agents`` SDK. An ``agents/`` folder without ``__init__.py`` is
        only a namespace portion, which an installed SDK outranks. Unrelated sibling folders
        never shadow each other."""
        folder = posixpath.dirname(path)
        project = self._project_of(path)
        key = f"{project}\0{folder}"
        cached = self._openai_shadowed.get(key)
        if cached is not None:
            return cached
        shadowed = _local_agents_package(self.top, project, folder)
        self._openai_shadowed[key] = shadowed
        return shadowed

    def _shadows_openai(self, path: str, facts: _Facts) -> bool:
        return bool(facts.openai_agents) and self._openai_agents_shadowed(path)

    def candidate(
        self, agent: _Agent, listed: list[_Agent], *, upload: bool
    ) -> Candidate:
        subfolder = "" if upload else agent.subfolder
        deeper: list[str] = []
        if not upload:
            # An upload lists one agent, so nothing else claims a folder under the root.
            deeper = [
                other.subfolder
                for other in listed
                if other.subfolder != subfolder and _under(other.subfolder, subfolder)
            ]
        owned = self._owned(subfolder, deeper)
        names, tools = owned.names, owned.tools
        keys = dict(owned.keys)
        reads = dict(owned.reads)
        facts = self.facts.get(agent.entry)
        shadowed_openai = facts is not None and self._shadows_openai(agent.entry, facts)
        if facts is not None and not (
            _under(agent.entry, subfolder)
            and not any(_under(agent.entry, folder) for folder in deeper)
            and not _is_side_path(_below(agent.entry, subfolder))
        ):
            # The entry is always its own row's, even where the folder rule leaves it out.
            names = _first_names((names, facts.env), _file_rank(reads, facts))
            tools += len(facts.tools)
            _keep_file_reads(reads, agent.entry, facts, names)
            for key in _file_keys(facts, shadowed_openai=shadowed_openai):
                keys.setdefault(key, (agent.entry, facts.key_line))
        if subfolder and agent.entry in self.facts:
            for dep in self._config_modules(agent.entry, subfolder):
                dep_facts = self.facts[dep]
                if dep_facts.env:
                    names = _first_names(
                        (names, dep_facts.env), _file_rank(reads, dep_facts)
                    )
                    _keep_file_reads(reads, dep, dep_facts, names)
                for key in _file_keys(
                    dep_facts, shadowed_openai=self._shadows_openai(dep, dep_facts)
                ):
                    keys.setdefault(key, (dep, dep_facts.key_line))
        templates: dict[str, str] = {}
        for folder in dict.fromkeys((subfolder, "")):
            for name in sorted(self.templates.get(folder, ())):
                templates.setdefault(name, self.template_files[folder])
        env_names = _env_names(names, set(templates), keys, reads)
        project_file = self._projects_for(agent.entry).file_in(subfolder)
        effective_builds = (
            _effective_builds(facts, shadowed_openai=shadowed_openai)
            if facts is not None
            else ()
        )
        return Candidate(
            entry=agent.entry,
            subfolder=subfolder,
            sign=agent.sign,
            # The subfolder is always the entry's folder or one above it, so the
            # entry's path holds every part of it.
            side=agent.side,
            builds=(
                tuple(name for name, _ in effective_builds)
                if effective_builds
                else tuple(name for name, _, _ in agent.absorbed_builds)
            ),
            build_may_stop=build_hazard(
                self.source,
                subfolder,
                deadline=self.deadline,
                clock=self.clock,
                hazards=self.hazards,
            ),
            partial=False,
            env_names=env_names,
            env_reads=_row_env_reads(env_names, reads, keys, templates),
            tools=tools,
            prompt_files=_prompt_count(self.prompt_paths, subfolder),
            evidence=_evidence(
                agent.entry,
                facts,
                graph=self.graphs.get(agent.entry),
                agent_py=agent.sign == "agent_py"
                and posixpath.basename(agent.entry) == "agent.py",
                model=agent.sign == "model",
                custom_agent=agent.sign == "custom_agent",
                shadowed_openai=shadowed_openai,
                project=(subfolder, project_file) if project_file else None,
                absorbed_builds=agent.absorbed_builds,
            ),
        )

    def _config_modules(self, entry: str, subfolder: str) -> list[str]:
        project = self._project_of(entry)
        seen = {entry}
        level = [entry]
        found: list[str] = []
        for _ in range(_CONFIG_DEPTH):
            following: list[str] = []
            for path in level:
                self._in_time()
                for dep in self._imported(path):
                    if (
                        dep in seen
                        or dep not in self.facts
                        or _is_never_agent_path(dep)
                        or _is_side_path(dep)
                        or self._project_of(dep) != project
                    ):
                        continue
                    if len(seen) >= _CONFIG_FILES:
                        return found
                    seen.add(dep)
                    following.append(dep)
                    if not _under(dep, subfolder):
                        found.append(dep)
            level = following
        return found

    def _owned(self, subfolder: str, deeper: list[str]) -> _Owned:
        """The first setting names, the distinct tool names' count and the keys clients read for
        themselves, of the kept files a row at ``subfolder`` owns: under it, under none of the
        ``deeper`` listed folders, and not in a side folder below it. Rows of one folder share
        one pass over its range of the sorted paths. The tool names are let go once counted."""
        if subfolder in self._owned_by:
            return self._owned_by[subfolder]
        if self._sorted is None:
            self._sorted = sorted(self.facts)
        paths = self._sorted
        start, end = _range(paths, subfolder)
        names: list[str] = []
        tools: set[str] = set()
        keys: dict[str, tuple[str, int]] = {}
        reads: dict[str, tuple[EnvKind, str, int]] = {}
        at = start
        checked = 0
        for skip_start, skip_end in [*sorted(_range(paths, folder) for folder in deeper), (end, end)]:
            while at < min(skip_start, end):
                path = paths[at]
                at += 1
                checked += 1
                if not checked % 4_096:
                    self._in_time()
                if not _is_side_path(_below(path, subfolder)):
                    facts = self.facts[path]
                    if facts.env:
                        names = _first_names(
                            (names, facts.env), _file_rank(reads, facts)
                        )
                        _keep_file_reads(reads, path, facts, names)
                    if len(tools) < _TOOLS_COUNTED:
                        tools.update(facts.tools)
                    for key in _file_keys(
                        facts, shadowed_openai=self._shadows_openai(path, facts)
                    ):
                        keys.setdefault(key, (path, facts.key_line))
            at = max(at, skip_end)
        owned = _Owned(names, min(len(tools), _TOOLS_COUNTED), keys, reads)
        self._owned_by[subfolder] = owned
        return owned

    def _imported_in_project(self) -> frozenset[str]:
        rescuable = {
            path
            for path, facts in self.facts.items()
            if (
                facts.ast.is_cli_script
                or (facts.ast.has_chat_call and facts.ast.has_system_prompt)
            )
            and not _is_never_agent_path(path)
        }
        if not rescuable:
            return frozenset()
        imported: set[str] = set()
        for checked, importer in enumerate(self.facts, start=1):
            if not checked % 4_096:
                self._in_time()
            if _is_never_agent_path(importer):
                continue
            project = self._project_of(importer)
            for target in self._imported(importer):
                if target in rescuable and self._project_of(target) == project:
                    imported.add(target)
        return frozenset(imported)

    def result(self, *, upload: bool) -> WalkResult:
        for graph_path in list(self.graphs):
            if (
                graph_path in self.facts
                or not _is_written_script(graph_path)
                or _has_link(self.top, posixpath.dirname(graph_path))
            ):
                continue
            full = os.path.join(self.top, graph_path)
            if os.path.isfile(full) and not os.path.islink(full):
                self.facts[graph_path] = _NO_SCRIPT_FACTS
                self._keys[graph_path] = graph_path
        signs: dict[str, Sign] = {}
        imported = self._imported_in_project()
        for path, facts in self.facts.items():
            sign = _sign(
                path,
                facts,
                self.graphs,
                shadowed_openai=self._shadows_openai(path, facts),
                imported=path in imported,
            )
            if sign is not None:
                signs[path] = sign
        left_out = 0
        agents = []
        for agent in self.agents(signs):
            if fits_path_rule(agent.entry) and (
                not agent.subfolder or fits_path_rule(agent.subfolder)
            ):
                agents.append(agent)
            else:
                left_out += 1
        agents.sort(
            key=lambda a: (a.side, -_STRENGTH[a.sign], a.subfolder, a.entry)
        )
        listed = agents[:1] if upload else agents[:_MAX_AGENTS]
        outside = {sign for path, sign in signs.items() if not _is_side_path(path)}
        rows = []
        for agent in listed:
            self._in_time()
            rows.append(self.candidate(agent, listed, upload=upload))
        return WalkResult(
            agents=tuple(rows),
            more_than_fifty=not upload and len(agents) > _MAX_AGENTS,
            stopped=self.stopped,
            unread_files=self.unread,
            source_outside_side=self.source_outside_side,
            candidate_outside_side=any(not _is_side_path(path) for path in signs),
            script_outside_side=self.script_outside_side,
            only_weak_outside_side=bool(outside) and outside <= _WEAKEST,
            paths_left_out=left_out,
            upload_others=len(agents) - len(listed) if upload else 0,
            upload_others_side=sum(agent.side for agent in agents[len(listed) :])
            if upload
            else 0,
        )


def _range(paths: list[str], folder: str) -> tuple[int, int]:
    """Where the sorted ``paths`` under ``folder`` are: those that start with ``folder/``,
    which sort between it and the same folder ending in the next character, `0`."""
    if not folder:
        return 0, len(paths)
    return bisect_left(paths, folder + "/"), bisect_left(paths, folder + "0")


def _kept_by_rank(names: list[str], rank: Callable[[str], int]) -> list[str]:
    if len(names) <= ENV_NAMES_KEPT:
        return names
    order = sorted(range(len(names)), key=lambda at: (rank(names[at]), at))
    chosen = set(order[:ENV_NAMES_KEPT])
    return [name for at, name in enumerate(names) if at in chosen]


def _read_rank(kind: EnvKind) -> int:
    return _KIND_RANK["required"] - _KIND_RANK[kind]


def _file_rank(
    reads: dict[str, tuple[EnvKind, str, int]], facts: _Facts
) -> Callable[[str], int]:
    kinds = {name: kind for name, kind, _ in facts.env_reads}

    def rank(name: str) -> int:
        held = reads.get(name)
        best = _read_rank(kinds.get(name, "optional"))
        return best if held is None else min(best, _read_rank(held[0]))

    return rank


def _first_names(
    groups: Iterable[Iterable[str]], rank: Callable[[str], int] | None = None
) -> list[str]:
    """The first `ENV_NAMES_KEPT` distinct names in order, from groups each already in order.
    One group stops at its first name past the last kept, so no more than that is held. With
    ``rank``, the names kept past the cap are the best ranked, still listed in order."""
    if rank is not None:
        return _kept_by_rank(sorted({name for names in groups for name in names}), rank)
    kept: list[str] = []
    for names in groups:
        for name in names:
            if len(kept) >= ENV_NAMES_KEPT and name >= kept[-1]:
                break
            at = bisect_left(kept, name)
            if at < len(kept) and kept[at] == name:
                continue
            kept.insert(at, name)
            if len(kept) > ENV_NAMES_KEPT:
                kept.pop()
    return kept


def _env_names(
    code: list[str],
    templates: set[str],
    implied: Iterable[str] = (),
    reads: dict[str, tuple[EnvKind, str, int]] | None = None,
) -> tuple[str, ...]:
    """A row's setting names: the code's first, then the names in `_SDK_SETTINGS` the code
    doesn't read that a template lists or ``implied`` holds, up to `ENV_NAMES_KEPT`, the most
    the answer file writes. ``code`` is the code's first names (`_first_names`): when it is
    short, it is all of them. ``implied`` is the keys the row's clients and frameworks read for
    themselves when the code passes none (`_Facts.keys`), so a key no file names is still asked
    for, and one the code or a template names is listed once. A Vertex AI flag
    (`_VERTEX_FLAGS`) in either means google-genai reads no key.

    A template adds only SDK names, because a template is free text that can hold pasted
    values, and a name the code reads is listed from the code. Past the cap, required names
    are kept first, then unclear, then optional, then a template's. Both the walk and
    `describe_entry` build their rows' names here."""
    clean_code = [name for name in code if not _is_reserved_env(name)]
    keys = _implied_keys(clean_code, templates, implied)
    required = _required_keys(keys)
    sdk = {name for name in ((templates | keys) & _SDK_SETTINGS) if not _is_reserved_env(name)}
    in_code = set(clean_code)
    held = reads or {}

    def rank(name: str) -> int:
        if name in required:
            return 0
        read = held.get(name)
        if read is not None:
            return _read_rank(read[0])
        return _read_rank("optional") if name in in_code else _read_rank("optional") + 1

    return tuple(_kept_by_rank([*clean_code, *sorted(sdk - in_code)], rank))


def _implied_keys(
    code: Iterable[str], templates: set[str], implied: Iterable[str]
) -> set[str]:
    keys = set(implied)
    if _VERTEX_FLAGS & (templates | set(code)):
        keys -= _GOOGLE_KEYS
    return keys


def _required_keys(keys: set[str]) -> set[str]:
    if "GEMINI_API_KEY" in keys:
        return keys - {"GOOGLE_API_KEY"}
    return keys


def _keep_file_reads(
    reads: dict[str, tuple[EnvKind, str, int]],
    path: str,
    facts: _Facts,
    kept: list[str],
) -> None:
    """Folds one file's reads into a row's, for the names ``kept`` holds: a name past them is
    never kept again (`_first_names`), so its reads are let go."""
    names = set(kept)
    for name, kind, line in facts.env_reads:
        held = reads.get(name)
        if name in names and (held is None or _KIND_RANK[kind] > _KIND_RANK[held[0]]):
            reads[name] = (kind, path, line)
    for name in [name for name in reads if name not in names]:
        del reads[name]


def _row_env_reads(
    env_names: Iterable[str],
    reads: dict[str, tuple[EnvKind, str, int]],
    implied: dict[str, tuple[str, int]],
    templates: dict[str, str],
) -> tuple[tuple[str, EnvKind, str, int], ...]:
    """Each of a row's names with its read kind and where that was decided. A key a client or
    framework reads for itself, when the code passes none, is required; a name only a template
    lists is optional."""
    names = list(env_names)
    keys = _implied_keys(names, set(templates), implied)
    required = _required_keys(keys)
    rows: list[tuple[str, EnvKind, str, int]] = []
    for name in names:
        read = reads.get(name)
        if name in required and (read is None or read[0] != "required"):
            rows.append((name, "required", *implied[name]))
        elif read is not None:
            rows.append((name, *read))
        elif name in keys:
            rows.append((name, "optional", *implied[name]))
        else:
            rows.append((name, "optional", templates.get(name, ""), 0))
    return tuple(rows)


def _tool_count(groups: Iterable[tuple[str, ...]]) -> int:
    """The distinct tool names in ``groups``, counted up to `_TOOLS_COUNTED`."""
    seen: set[str] = set()
    for names in groups:
        if len(seen) >= _TOOLS_COUNTED:
            break
        seen.update(names)
    return min(len(seen), _TOOLS_COUNTED)


def _prompt_count(paths: list[str], subfolder: str) -> int:
    return sum(
        1
        for path in paths
        if _under(path, subfolder) and "prompt" in _below(path, subfolder).lower()
    )


def _empty_result(walk: _Walk, stopped: Literal["limit", "memory", "clock"]) -> WalkResult:
    return WalkResult(
        agents=(),
        more_than_fifty=False,
        stopped=stopped,
        unread_files=walk.unread,
        source_outside_side=walk.source_outside_side,
        candidate_outside_side=False,
        script_outside_side=False,
        only_weak_outside_side=False,
        paths_left_out=0,
        upload_others=0,
        upload_others_side=0,
    )


def walk_repo(
    source: Path,
    *,
    deadline: float,
    upload: bool = False,
    clock: Callable[[], float] = time.monotonic,
    hazards: dict[str, Hazard] | None = None,
) -> WalkResult:
    """``hazards`` is one scan's answers from ``build_hazard``, shared with ``describe_entry``."""
    walk = _Walk(source, deadline=deadline, clock=clock, hazards=hazards)
    try:
        walk.run()
    except MemoryError:
        # Only finished rows survive a memory error, and the walk has none yet.
        walk.facts.clear()
        walk.graphs.clear()
        walk.graph_by_id.clear()
        walk.templates.clear()
        walk.prompt_paths.clear()
        logger.warning("agent walk: stopped=memory unread=%d", walk.unread)
        return _empty_result(walk, "memory")
    # Any other fault here is the kit's, not the repository's: it goes to the scan's crash
    # path, never to "the repository is larger than the scan reads".
    try:
        result = walk.result(upload=upload)
    except _ResultOutOfTime:
        # Joining a huge import graph into agents ran past its deadline: the scan ends in its
        # own file (scan_timed_out), never at the helper's hard stop.
        logger.warning("agent walk: joining files into agents ran out of time")
        walk.facts.clear()
        return _empty_result(walk, "clock")
    except _ResultTooBig:
        # Too many candidates reach each other to hold: the same end as the walk's other caps.
        logger.warning("agent walk: joining files into agents passed its edge budget")
        walk.facts.clear()
        return _empty_result(walk, "limit")
    except _CapReached:
        # The join's lookups all meet folders the walk already charged, so none charges again;
        # if one ever did, past a held stop, it ends here rather than in the crash path. The
        # rows found so far are dropped with the facts, unlike a stop during the walk.
        logger.warning("agent walk: joining files into agents passed its memory budget")
        walk.facts.clear()
        return _empty_result(walk, "limit")
    logger.info(
        "agent walk: files_read=%d unread=%d reader_faults=%d agents=%d left_out=%d stopped=%s",
        walk.reader.files_read,
        result.unread_files,
        walk.faults,
        len(result.agents),
        result.paths_left_out,
        result.stopped or "no",
    )
    return result


def build_hazard(
    source: Path,
    subfolder: str,
    *,
    deadline: float = math.inf,
    clock: Callable[[], float] = time.monotonic,
    hazards: dict[str, Hazard] | None = None,
) -> Hazard:
    """Why a build of the folder may stop on its own fallback, or ``""``.

    ``hazards`` holds one scan's answers by folder, so a folder many agents share is looked
    through once. The look takes folders depth first in name order. It stops, with ``""``, at the
    deadline, after ``_HAZARD_ENTRIES`` entries, or past ``_HAZARD_PATH_BYTES`` of listed folder
    paths: it walks folders the scan skips, which the walk's own clock never saw.
    """
    if hazards is not None and subfolder in hazards:
        return hazards[subfolder]
    hazard = _hazard(source, subfolder, deadline=deadline, clock=clock)
    if hazards is not None:
        hazards[subfolder] = hazard
    return hazard


def _hazard(
    source: Path, subfolder: str, *, deadline: float, clock: Callable[[], float]
) -> Hazard:
    top = os.fspath(source)
    if _has_link(top, subfolder):
        return ""
    folder = os.path.join(top, subfolder) if subfolder else top
    try:
        data = _read_file(os.path.join(folder, _LANGGRAPH), _FILE_BYTES + 1)
        document = json.loads(data.decode("utf-8"))
        graphs = document.get("graphs") if isinstance(document, dict) else None
        if isinstance(graphs, dict) and len(graphs) > 1:
            return "graphs"
    except (OSError, ValueError, RecursionError):
        # No readable langgraph.json, so it declares no second graph; the agent.py count follows.
        logger.debug("hazard: langgraph.json not read", exc_info=True)
    # The build counts every `agent.py` below, side folders and the scan's skipped
    # folders included, ignoring only its own short list.
    found = 0
    entries = 0
    listed = 0
    # os.walk reports no listing errors unless asked, so nothing here is expected to raise.
    for index, (here, directories, files) in enumerate(os.walk(folder, followlinks=False)):
        # The folder's own listing is one read and always looked at; the clock bounds the
        # folders below it.
        if index and clock() > deadline:
            return ""
        # Folders sorted, so that a look stopped by a cap stops at the same folder on every file
        # system. Files need no order: only their count and `agent.py`'s are used.
        directories.sort()
        directories[:] = [name for name in directories if name not in _BUILD_IGNORED]
        found += files.count("agent.py")
        if found > 1:
            return "agent_py"
        entries += len(directories) + len(files)
        # What os.walk holds for the folders it has yet to enter: each one's full path, counted in
        # characters (a path of wide characters holds up to four bytes for each).
        listed += sum(len(here) + 1 + len(name) for name in directories)
        if entries > _HAZARD_ENTRIES or listed > _HAZARD_PATH_BYTES:
            return ""
    return ""


class _Description:
    """The reads behind one AI-found agent, bounded by its own caps and the clock."""

    def __init__(
        self,
        top: str,
        entry: str,
        subfolder: str,
        *,
        deadline: float,
        clock: Callable[[], float],
    ) -> None:
        self.top = top
        self.entry = entry
        self.subfolder = subfolder
        self.deadline = deadline
        self.clock = clock
        self.projects = _Projects(top, _PROJECT_FILES)
        self.facts: dict[str, _Facts] = {}
        self.script_env: dict[str, tuple[str, EnvKind, int]] = {}
        self.script_keys: dict[str, tuple[str, int]] = {}
        self.llama_index_declared: dict[str, bool] = {}
        self.templates: dict[str, str] = {}
        self.prompt_files = 0
        self.reader = _CappedReader(files=_DESCRIBE_FILES, total_bytes=_DESCRIBE_BYTES)
        # A cap or the clock: the reading stops here.
        self.partial = False
        # One file that couldn't be read or parsed: the counts are short, but the reading
        # goes on, as the walk goes on past an unread file.
        self.short = False
        # Reader faults of a kind not foreseen; only the first one's trace is logged.
        self.faults = 0
        self.shadowed = _ShadowedNames(top, self.projects)

    def run(self) -> None:
        if _has_link(self.top, self.subfolder):
            # Nothing under it is read, so its counts are short.
            self.partial = True
            return
        for folder in dict.fromkeys((self.subfolder, "")):
            for name in _TEMPLATES:
                if self._out_of_time():
                    return
                data = self._read(os.path.join(self.top, folder, name))
                if self.partial:
                    return
                if data is not None:
                    try:
                        for found in sorted(_template_names(data)):
                            self.templates.setdefault(found, _join(folder, name))
                    except _FILE_ERRORS:
                        # Its names are missing, so the row's settings are short.
                        self.short = True
                    except MemoryError:
                        raise
                    except Exception:
                        self._fault("a template's reader failed")
        start = os.path.join(self.top, self.subfolder) if self.subfolder else self.top
        for directory, folder, name in _source_files(self.top, start):
            if self._out_of_time():
                return
            self._take(directory, folder, name)
            if self.partial:
                return

    def shadows_openai(self, path: str, facts: _Facts) -> bool:
        folder = posixpath.dirname(path)
        return bool(facts.openai_agents) and _local_agents_package(
            self.top, self.projects.nearest(folder) or "", folder
        )

    def _fault(self, what: str) -> None:
        # A fault in the kit that hits every file logs one trace, not one per file.
        if not self.faults:
            logger.warning("agent description: %s", what, exc_info=True)
        self.faults += 1
        self.short = True

    def _out_of_time(self) -> bool:
        if self.clock() > self.deadline:
            self.partial = True
        return self.partial

    def _take(self, directory: str, folder: str, name: str) -> None:
        path = _join(folder, name)
        full = os.path.join(directory, name)
        below = _below(path, self.subfolder)
        if "prompt" in below.lower() and not os.path.islink(full):
            self.prompt_files += 1
        if path != self.entry and _is_side_path(below):
            return
        if not name.endswith((".py", *_SCRIPT_SUFFIXES)):
            return
        data = self._read(full)
        if data is None:
            return
        try:
            if name.endswith(".py"):
                shadowed = self.shadowed.for_folder(folder)
                facts = _python_facts(data, shadowed, path)
                if facts.bare_workflows and not self._declares_llama_index(folder):
                    facts = _python_facts(data, shadowed | {"workflows"}, path)
                self.facts[path] = facts
            else:
                script = _script_facts(data)
                for found, kind, line in script.env_reads:
                    held = self.script_env.get(found)
                    if held is None or _KIND_RANK[kind] > _KIND_RANK[held[1]]:
                        self.script_env[found] = (path, kind, line)
                for key in _file_keys(script, shadowed_openai=False):
                    self.script_keys.setdefault(key, (path, script.key_line))
        except _FILE_ERRORS:
            # Its facts are missing, so the row's counts are short.
            self.short = True
        except MemoryError:
            raise
        except Exception:
            self._fault("a file's reader failed")

    def _declares_llama_index(self, folder: str) -> bool:
        declared = self.llama_index_declared.get(folder)
        if declared is None:
            project = self.projects.nearest(folder) or ""
            declared = False
            for base in dict.fromkeys(("", project, folder)):
                for name in _LLAMA_INDEX_MANIFESTS:
                    path = os.path.join(self.top, base, name)
                    if not os.path.isfile(path) or os.path.islink(path):
                        continue
                    data = self._read(path)
                    if data is not None and _DECLARES_LLAMA_INDEX.search(data):
                        declared = True
                        break
                if declared or self.partial:
                    break
            self.llama_index_declared[folder] = declared
        return declared

    def _read(self, path: str) -> bytes | None:
        """The file's bytes, or None for a file that can't or mustn't be read. Both read sites
        (the templates and the source files) come here, outside any parse `try`: a cap sets
        ``partial``; a missing file of any kind is nothing; anything else unread is short."""
        try:
            return self.reader.read(path)
        except _CapReached:
            self.partial = True
        except FileNotFoundError:
            # A settings template that isn't there is the usual case, not a short count.
            pass
        except (OSError, ValueError, _Unread):
            # Unreadable, a link, a name the system can't open, or over the size a file is
            # read at: not read, so the counts are short.
            self.short = True
        return None


def describe_entry(
    source: Path,
    entry: str,
    folder: str,
    *,
    deadline: float,
    upload: bool = False,
    clock: Callable[[], float] = time.monotonic,
    hazards: dict[str, Hazard] | None = None,
) -> Candidate | None:
    """The row for one file the AI step kept; None only when its path is refused."""
    if not fits_path_rule(entry):
        return None
    top = os.fspath(source)
    entry_folder = posixpath.dirname(entry)
    projects = _Projects(top, (*_PROJECT_FILES, _PACKAGE_FILE))
    if upload:
        subfolder = ""
    elif (not folder or fits_path_rule(folder)) and _under(entry, folder):
        subfolder = folder
    else:
        nearest = projects.nearest(entry_folder)
        subfolder = entry_folder if nearest is None else nearest
    reading = _Description(top, entry, subfolder, deadline=deadline, clock=clock)
    try:
        reading.run()
    except MemoryError:
        raise
    except Exception:
        # Runs after the model was paid for, so a fault in the kit keeps what was read and
        # marks the row partial rather than ending in a paid retry. The trace is logged, with only
        # the platform's secret values masked.
        logger.warning("agent description stopped", exc_info=True)
        reading.partial = True
    facts = reading.facts.get(entry)
    reads: dict[str, tuple[EnvKind, str, int]] = {
        name: (kind, path, line) for name, (path, kind, line) in reading.script_env.items()
    }
    keys: dict[str, tuple[str, int]] = dict(reading.script_keys)
    for path in sorted(reading.facts):
        found = reading.facts[path]
        for name, kind, line in found.env_reads:
            held = reads.get(name)
            if held is None or _KIND_RANK[kind] > _KIND_RANK[held[0]]:
                reads[name] = (kind, path, line)
        shadowed = reading.shadows_openai(path, found)
        for key in _file_keys(found, shadowed_openai=shadowed):
            keys.setdefault(key, (path, found.key_line))
    code = sorted(reads)
    env_names = _env_names(code, set(reading.templates), keys, reads)
    entry_shadowed = facts is not None and reading.shadows_openai(entry, facts)
    project_file = projects.file_in(subfolder)
    partial = reading.partial or reading.short
    if not partial:
        logger.info("agent description: files_read=%d", reading.reader.files_read)
    else:
        logger.info("agent description: files_read=%d partial=yes", reading.reader.files_read)
    return Candidate(
        entry=entry,
        subfolder=subfolder,
        sign="client",
        side=_is_side_path(entry),
        builds=tuple(
            name for name, _ in _effective_builds(facts, shadowed_openai=entry_shadowed)
        )
        if facts
        else (),
        build_may_stop=build_hazard(
            source, subfolder, deadline=deadline, clock=clock, hazards=hazards
        ),
        partial=partial,
        env_names=env_names,
        env_reads=_row_env_reads(env_names, reads, keys, reading.templates),
        tools=_tool_count(found.tools for found in reading.facts.values()),
        prompt_files=reading.prompt_files,
        evidence=_evidence(
            entry,
            facts,
            graph=None,
            agent_py=False,
            shadowed_openai=entry_shadowed,
            project=(subfolder, project_file) if project_file else None,
        ),
    )
